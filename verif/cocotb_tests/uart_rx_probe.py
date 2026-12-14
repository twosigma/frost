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

"""Check serial RX recovery and the 16550 register reads in uart_echo."""

from typing import Any
import cocotb
from cocotb.triggers import RisingEdge

UART = 0x40001000
RBR, IER, IIR, LSR = 0, 4, 8, 20


class BreakRestartError(AssertionError):
    """A low stop bit started another frame without a fresh start bit."""


async def _read_fifo(dut: Any, bit_cycles: int, sending: Any) -> list[tuple[int, int]]:
    """Observe every SoC edge through the firmware's final IIR read."""
    soc = dut.cpu_and_memory_subsystem.soc
    reads = []
    levels = [0]
    first_read = None
    for cycle in range(48 * bit_cycles * 4):
        await RisingEdge(dut.i_clk)
        assert not int(soc.aplic_inst.i_rd_capture.value)
        assert int(soc.ns_ier.value) == 1 and not int(soc.ns_lcr.value) & 0x80
        valid = int(dut.uart_rx_data_valid_to_cpu.value)
        irq = int(soc.aplic_inst.i_src.value) & 1
        assert irq == valid
        assert int(soc.ns_iir.value) == (0xC4 if valid else 0xC1)
        if irq != levels[-1]:
            levels.append(irq)
            cocotb.log.info("RX FIFO valid=source1=%d at SoC +%d", irq, cycle)
        if int(soc.mmio_read_pulse.value):
            addr = int(soc.mmio_load_addr.value)
            assert sending.done(), f"Read {addr:#x} during the serial stimulus"
            if first_read is None:
                first_read = cycle
            assert cycle - first_read < 8192
            data = int(soc.mmio_read_data_comb.value) >> (8 * (addr & 7)) & 0xFF
            if addr == UART + RBR:
                assert valid and data == int(dut.uart_rx_data_to_cpu.value)
            reads.append((addr - UART, data))
            if addr == UART + IIR and len(reads) >= 4:
                assert levels == ([0, 1, 0] if len(reads) == 5 else [0])
                assert not valid
                return reads
    raise AssertionError("Missing 16550 readback within 48 bit times")


async def check_uart_receive(dut: Any, driver: Any, *, prolonged: bool) -> None:
    """Cover the synchronized input, stop samples, accepting edges and RX interrupt."""
    soc = dut.cpu_and_memory_subsystem.soc
    rx = dut.uart_receiver
    bit = driver.bit_cycles
    for _ in range(2_000_000):
        await RisingEdge(dut.i_clk)
        if (
            int(soc.data_memory_byte_write_enable_registered.value)
            and int(soc.data_memory_address_registered.value) == UART + IER
        ):
            assert int(soc.data_memory_write_data_registered.value) & 0xFF == 1
            break
    else:
        raise AssertionError("Missing registered UART IER write")
    await RisingEdge(dut.i_clk)
    assert int(soc.ns_ier.value) == 1 and int(soc.ns_lcr.value) == 3
    assert not int(dut.uart_rx_data_valid_to_cpu.value) and int(rx.i_ready.value)
    assert int(rx.current_state.value) == 0 and int(rx.uart_input_synchronized.value)
    assert not int(soc.aplic_inst.i_src.value) & 1

    sending = cocotb.start_soon(driver.send_rx_probe(prolonged))
    readback = cocotb.start_soon(_read_fifo(dut, bit, sending))
    falls: list[int] = []
    rises: list[int] = []
    starts = []
    stops = []
    transfers = []
    last = 1
    # Sample before the divided edge updates the state, prescaler and VALID.
    for cycle in range(48 * bit):
        await RisingEdge(dut.i_clk_div4)
        level = int(rx.uart_input_synchronized.value)
        if level != last:
            (rises if level else falls).append(cycle)
            last = level
        state = int(rx.current_state.value)
        if not int(rx.baud_rate_prescaler_counter.value):
            if state == 1:
                starts.append((cycle, level))
            if state == 3:
                stops.append((cycle, level))
        assert int(rx.i_ready.value), "RX FIFO backpressure"
        if int(rx.o_valid.value):
            transfers.append((cycle, int(rx.o_data.value)))
        if sending.done():
            break
    else:
        raise AssertionError("Serial stimulus exceeded 48 bit times")
    await sending
    assert falls and stops and stops[0][0] == falls[0] + 9 * bit + bit // 2
    assert starts and starts[0] == (falls[0] + bit // 2, 0)
    if prolonged:
        assert len(falls) == 1 and rises == [falls[0] + round(10.25 * bit)]
        assert stops[0][1] == 0, "First stop sample must be low"
    else:
        assert stops[0][1] == 1 and int(soc.aplic_inst.i_src.value) & 1
    reads = await readback
    cocotb.log.info(
        "RX T=%d falls=%s rises=%s starts=%s stops=%s transfers=%s MMIO=%s",
        bit,
        falls,
        rises,
        starts,
        stops,
        transfers,
        [(hex(offset), hex(data)) for offset, data in reads],
    )
    assert [offset for offset, _ in reads] == (
        [LSR, IIR, RBR, LSR, IIR] if transfers else [LSR, IIR, LSR, IIR]
    )
    assert reads[-2][1] & 1 == 0 and reads[-1][1] == 0xC1
    assert reads[0][1] & 1 == bool(transfers)
    assert reads[1][1] == (0xC4 if transfers else 0xC1)
    if transfers:
        assert len(transfers) == 1 and reads[2][1] == transfers[0][1]
    if not prolonged:
        assert transfers == [(stops[0][0] + 1, 0xA5)]
    elif transfers and reads[2][1] == 0xFF:
        assert len(starts) == 2 and stops[0][0] < starts[1][0] < rises[0]
        assert starts[1][1] == 0 and len(stops) == 2 and stops[1][1] == 1
        assert transfers[0][0] == stops[1][0] + 1
        assert not reads[0][1] & 0x18, "Framing or break error was reported"
        raise BreakRestartError(
            "One synchronized falling edge and a low stop produced RBR=0xff, "
            f"LSR={reads[0][1]:#04x}, IIR={reads[1][1]:#04x}, APLIC source 1 high"
        )
    else:
        assert not transfers, f"Unexpected byte after break: {transfers}"
