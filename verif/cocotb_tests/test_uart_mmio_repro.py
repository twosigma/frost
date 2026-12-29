#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Exercise native and 16550 UART MMIO with serial input on the BRAM SoC."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer
from cocotb.utils import get_sim_time

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.test_real_program import (
    UartLineMonitor,
    UartRxDriver,
    generate_divided_clock,
    prepare_program_start,
)
from encoders.instruction_encode import enc_b, enc_i, enc_i_load, enc_j, enc_lui, enc_s

SOC_PERIOD_PS = 10_000
UART_PERIOD_PS = 4 * SOC_PERIOD_PS
UART_BASE = 0x40001000
NATIVE_UART_BASE = 0x40000000
NATIVE_RX = 4
NATIVE_RX_STATUS = 0x24
RBR = 0
IER = 4
IIR_FCR = 8
LCR = 12
MCR = 0x10
LSR = 0x14

# The probe programs use x5 for the UART base and x6 and x7 as scratch.
WAIT_FOR_RX = [enc_i_load(LSR, 5, 2, 7), enc_i(1, 7, 7, 7), enc_b(0, 7, 0, -8)]


async def _boot(dut: Any, words: list[int]) -> None:
    await prepare_program_start(dut)
    dut.i_uart_rx.value = 1
    Clock(dut.i_clk, SOC_PERIOD_PS, unit="ps").start()
    cocotb.start_soon(generate_divided_clock(dut, image_loader=lambda _: None))
    await ClockCycles(dut.i_clk_div4, 12)
    await program_bram_image(dut, [(i * 4, word) for i, word in enumerate(words)])
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1


def _soc(dut: Any) -> Any:
    return dut.cpu_and_memory_subsystem.soc


async def _read_capture(dut: Any, offset: int, *, base: int = UART_BASE) -> int:
    soc = _soc(dut)
    while True:
        await RisingEdge(soc.mmio_read_pulse)
        await ReadOnly()
        if int(soc.mmio_load_addr.value) == base + offset:
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            return (int(soc.mmio_read_data_reg.value) >> (8 * (offset & 7))) & 0xFF


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(base=[UART_BASE, NATIVE_UART_BASE])
async def l1_empty_read_preserves_arriving_byte(dut: Any, base: int) -> None:
    """Align an empty read at either RX address with the next FIFO output load."""
    offset = RBR if base == UART_BASE else NATIVE_RX
    await _boot(
        dut,
        [
            enc_lui(5, UART_BASE >> 12),
            enc_lui(8, base >> 12),
            enc_i(1, 0, 0, 6),
            enc_s(6, 5, 2, IER),
            *WAIT_FOR_RX,
            enc_i_load(offset, 8, 2, 7),
            enc_i_load(offset, 8, 2, 7),
            enc_j(0, -4),  # Probe RX repeatedly after the ordinary first read.
        ],
    )
    rx = UartRxDriver(dut)
    await FallingEdge(dut.reset_div4_synchronized)
    valid = dut.uart_rx_data_valid_to_cpu
    first, second = 0x41, 0x42
    sending = cocotb.start_soon(rx.send_byte(first))
    await FallingEdge(dut.i_uart_rx)
    start = int(get_sim_time(unit="ps"))
    await RisingEdge(valid)
    arrival_latency = int(get_sim_time(unit="ps")) - start
    assert await _read_capture(dut, offset, base=base) == first
    await sending
    await ClockCycles(dut.i_clk, 1024)  # Let the core settle into the RX read loop.

    # Measure the empty-read loop and the serial-to-FIFO latency so the second
    # frame arrives on a capture edge with both clocks running normally.
    captures = []
    for _ in range(3):
        await _read_capture(dut, offset, base=base)
        assert not int(valid.value)
        captures.append(int(get_sim_time(unit="ps")))
    period = captures[2] - captures[1]
    assert captures[1] - captures[0] == period, f"Unstable RX read cadence: {captures}"
    await FallingEdge(dut.i_clk_div4)
    now = int(get_sim_time(unit="ps"))
    for steps in range(1, period // SOC_PERIOD_PS + 1):
        capture = now + steps * UART_PERIOD_PS + arrival_latency
        if (capture - captures[-1]) % period == 0:
            break
    else:
        raise AssertionError(
            f"Cannot align RX read cadence {captures} with UART at {now}"
        )
    for _ in range(steps - 1):
        await FallingEdge(dut.i_clk_div4)
    cocotb.start_soon(rx.send_byte(second))

    dut._log.info(
        "UART RX read period=%d ps, RX latency=%d ps", period, arrival_latency
    )
    await Timer(capture - int(get_sim_time(unit="ps")) - SOC_PERIOD_PS // 2, unit="ps")
    await ReadOnly()
    soc = _soc(dut)
    assert not int(valid.value), "RX was already valid before the capture edge"
    assert (
        int(soc.mmio_read_pulse.value)
        and int(soc.mmio_load_addr.value) == base + offset
    )
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert (int(valid.value), int(dut.uart_rx_data_to_cpu.value)) == (1, second)
    assert int(soc.ns_irq_pending.value) == 1
    reply = (int(soc.mmio_read_data_reg.value) >> (8 * (offset & 7))) & 0xFF
    ready = int(dut.uart_rx_data_ready_from_cpu.value)
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    pending = int(valid.value)
    irq = int(soc.ns_irq_pending.value)
    assert (ready, pending, irq) == (0, 1, 1), (
        f"Empty RX read captured {reply:#04x} while RX loaded {second:#04x}. "
        f"Delayed ready={ready}, then RX valid={pending} and source 1={irq}"
    )
    assert await _read_capture(dut, offset, base=base) == second


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(fcr=[0x00, 0x03, 0x05, 0x07])
async def l3_fcr_clears_fifos_and_controls_iir(dut: Any, fcr: int) -> None:
    """Check selective clears, disabling FIFO mode, and post-clear transmission."""
    await _boot(
        dut,
        [
            enc_lui(5, UART_BASE >> 12),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_s(0, 5, 2, IIR_FCR),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i(1, 0, 0, 6),
            enc_s(6, 5, 2, IIR_FCR),
            enc_s(6, 5, 2, IER),
            *WAIT_FOR_RX,
            enc_i(2047, 0, 0, 9),  # Let a second frame reach the RX FIFO.
            enc_i(-1, 9, 0, 9),
            enc_b(0, 9, 1, -4),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i(0x55, 0, 0, 6),
            enc_s(6, 5, 2, RBR),
            enc_i(0x56, 0, 0, 6),
            enc_s(6, 5, 2, RBR),
            enc_i(0x57, 0, 0, 6),
            enc_s(6, 5, 2, RBR),
            enc_i(32, 0, 0, 7),  # Let TX load the first byte and queue the second.
            enc_i(-1, 7, 0, 7),
            enc_b(0, 7, 1, -4),
            enc_i(fcr, 0, 0, 6),
            enc_s(6, 5, 2, IIR_FCR),
            enc_i(0x58, 0, 0, 6),
            enc_s(6, 5, 2, RBR),
            enc_i_load(LSR, 5, 2, 7),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i_load(RBR, 5, 2, 7),
            enc_i_load(RBR, 5, 2, 7),
            enc_j(0, 0),
        ],
    )
    tx = UartLineMonitor(dut)
    rx = UartRxDriver(dut)
    await tx.start()
    reset_iir = await _read_capture(dut, IIR_FCR)
    disabled_iir = await _read_capture(dut, IIR_FCR)
    await rx.send_byte(0x41)
    await rx.send_byte(0x42)
    enabled_iir = await _read_capture(dut, IIR_FCR)
    soc = _soc(dut)
    assert (enabled_iir & 0x0F) == 4 and int(soc.ns_irq_pending.value)
    # Observe the queued bytes before the FCR store reaches the UART.
    while True:
        await FallingEdge(dut.i_clk)
        if (
            int(soc.data_memory_byte_write_enable.value)
            and int(soc.data_memory_address.value) == UART_BASE + IIR_FCR
        ):
            assert int(soc.data_memory_write_data.value) & 0xFF == fcr
            break
    assert not int(dut.uart_fifo_ready.value), "The first TX frame must be in flight"
    assert (int(dut.uart_fifo_valid.value), int(dut.uart_fifo_data.value)) == (1, 0x56)
    assert not int(dut.uart_fifo_empty.value), "The third TX byte must still be in RAM"
    cleared_lsr = await _read_capture(dut, LSR)
    cleared_iir = await _read_capture(dut, IIR_FCR)
    cleared_irq = int(soc.ns_irq_pending.value)
    after_rbr = (await _read_capture(dut, RBR), await _read_capture(dut, RBR))
    await ClockCycles(dut.i_clk_div4, 42 * tx.bit_cycles)
    tx.stop()
    assert tx.framing_errors == 0 and tx.decoded[:1] == b"U"

    actual = (
        reset_iir,
        disabled_iir,
        enabled_iir,
        cleared_lsr & 1,
        cleared_iir,
        cleared_irq,
        bytes(tx.decoded),
    )
    rx_remaining = int(fcr == 0x05)
    expected_iir = (0xC0 if fcr & 1 else 0) | (0x04 if rx_remaining else 0x01)
    expected_wire = b"UVWX" if fcr == 0x03 else b"UX"
    assert actual == (
        0x01,
        0x01,
        0xC4,
        rx_remaining,
        expected_iir,
        rx_remaining,
        expected_wire,
    ), (
        f"IIR was {reset_iir:#04x} at reset, {disabled_iir:#04x} with FCR=0, "
        f"and {enabled_iir:#04x} with RX pending. FCR={fcr:#04x} left LSR={cleared_lsr:#04x}, "
        f"IIR={cleared_iir:#04x}, source 1={cleared_irq}, and RBR={bytes(after_rbr).hex()}. "
        f"Wire TX={tx.decoded.hex()}"
    )
    if rx_remaining:
        assert after_rbr == (0x41, 0x42)
    assert not int(dut.uart_rx_data_valid_to_cpu.value)


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(ier=[4, 5, 7])
async def break_status_at_fifo_head(dut: Any, ier: int) -> None:
    """Check line status, RX and THRE priority across divisor accesses."""
    empty_irq = 0xC2 if ier & 2 else 0xC1
    data_irq = 0xC4 if ier & 1 else empty_irq
    reads = [
        (IIR_FCR, data_irq),
        (LSR, 0x61),
        (RBR, 0x41),
        (IIR_FCR, 0xC6),
        (MCR, 0),  # Reading the other word in the LSR beat cannot clear FE/BI.
        (LSR, 0x79),
        (IIR_FCR, data_irq),
        (LSR, 0x61),  # LSR cleared both flags but left the zero in the FIFO.
        (RBR, 0),
        (IIR_FCR, 0xC6),
        (LSR, 0x79),
        (RBR, 0),
        (LSR, 0x61),  # The last zero was a valid frame.
        (RBR, 0),
        (LSR, 0x60),
        (IIR_FCR, empty_irq),
    ]
    await _boot(
        dut,
        [
            enc_lui(5, UART_BASE >> 12),
            enc_i(1, 0, 0, 6),
            enc_s(6, 5, 2, IIR_FCR),
            enc_i(ier, 0, 0, 6),
            enc_s(6, 5, 2, IER),
            enc_i_load(IIR_FCR, 5, 2, 7),
            *WAIT_FOR_RX,
            enc_lui(9, 2),  # Wait 8192 iterations for the other three bytes.
            enc_i(-1, 9, 0, 9),
            enc_b(0, 9, 1, -4),
            # DLAB routes RBR and IER accesses to the divisor latches.
            # Reading DLL must preserve the first byte. Writing DLM must
            # leave the enabled interrupts visible through IIR.
            enc_i(0x80, 0, 0, 6),
            enc_s(6, 5, 2, LCR),
            enc_i(0x55, 0, 0, 6),
            enc_s(6, 5, 2, RBR),
            enc_i(0xA8, 0, 0, 6),
            enc_s(6, 5, 2, IER),
            enc_i_load(RBR, 5, 2, 7),
            enc_i_load(IER, 5, 2, 7),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_s(0, 5, 2, LCR),
            enc_i_load(IER, 5, 2, 7),
            *(enc_i_load(offset, 5, 2, 7) for offset, _ in reads),
            enc_j(0, 0),
        ],
    )
    rx = UartRxDriver(dut)
    assert await _read_capture(dut, IIR_FCR) == empty_irq
    await rx.send_byte(0x41)
    for _ in range(2):
        await rx.send_break(11, 1)
    await rx.send_byte(0)
    assert await _read_capture(dut, RBR) == 0x55  # DLL
    assert await _read_capture(dut, IER) == 0xA8  # DLM
    assert await _read_capture(dut, IIR_FCR) == data_irq
    assert await _read_capture(dut, IER) == ier
    for offset, expected in reads:
        value = await _read_capture(dut, offset)
        assert value == expected, (
            f"UART +{offset:#x}: {value:#x}, expected {expected:#x}"
        )
        if offset == IIR_FCR:
            assert int(_soc(dut).aplic_inst.i_src.value) & 1 == int(expected != 0xC1)


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(clear_with_fcr=[False, True])
async def held_break_ack_resets_on_rx_removal(dut: Any, clear_with_fcr: bool) -> None:
    """Remove an acknowledged break while RX is low, then report a fresh break."""
    # Poll native status so the first LSR read sees the break flags.
    wait_for_rx = [enc_i_load(NATIVE_RX_STATUS, 8, 2, 7), enc_b(0, 7, 0, -4)]
    if clear_with_fcr:
        # Clear only RX while keeping FIFO mode enabled.
        remove_break = [enc_i(0x03, 0, 0, 6), enc_s(6, 5, 2, IIR_FCR)]
    else:
        remove_break = [enc_i_load(NATIVE_RX, 8, 2, 7)]

    await _boot(
        dut,
        [
            enc_lui(5, UART_BASE >> 12),
            enc_lui(8, NATIVE_UART_BASE >> 12),
            enc_i(1, 0, 0, 6),
            enc_s(6, 5, 2, IIR_FCR),
            enc_i(5, 0, 0, 6),  # Enable line status and RX data interrupts.
            enc_s(6, 5, 2, IER),
            enc_i_load(IIR_FCR, 5, 2, 7),
            *wait_for_rx,
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i_load(LSR, 5, 2, 7),
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i_load(LSR, 5, 2, 7),
            *remove_break,
            enc_i_load(LSR, 5, 2, 7),
            enc_i_load(IIR_FCR, 5, 2, 7),
            *wait_for_rx,
            enc_i_load(IIR_FCR, 5, 2, 7),
            enc_i_load(LSR, 5, 2, 7),
            enc_j(0, 0),
        ],
    )
    rx = UartRxDriver(dut)
    valid = dut.uart_rx_data_valid_to_cpu
    assert await _read_capture(dut, IIR_FCR) == 0xC1
    await FallingEdge(dut.i_clk_div4)
    dut.i_uart_rx.value = 0

    assert await _read_capture(dut, IIR_FCR) == 0xC6
    assert await _read_capture(dut, LSR) == 0x79
    assert await _read_capture(dut, IIR_FCR) == 0xC4
    assert await _read_capture(dut, LSR) == 0x61

    if not clear_with_fcr:
        assert await _read_capture(dut, NATIVE_RX, base=NATIVE_UART_BASE) == 0
    await FallingEdge(valid)
    await ReadOnly()
    assert not int(_soc(dut).ns_break_ack.value), "RX removal must reset break ack"
    assert await _read_capture(dut, LSR) == 0x60
    assert await _read_capture(dut, IIR_FCR) == 0xC1

    # Keep RX low for two more character times after the removal.
    await ClockCycles(dut.i_clk_div4, 20 * rx.bit_cycles)
    await FallingEdge(dut.i_clk_div4)
    assert not int(valid.value), "Held break queued another byte"
    dut.i_uart_rx.value = 1
    await ClockCycles(dut.i_clk_div4, rx.bit_cycles)

    sending = cocotb.start_soon(rx.send_break(11, 1))
    assert await _read_capture(dut, IIR_FCR) == 0xC6
    assert await _read_capture(dut, LSR) == 0x79
    await sending
