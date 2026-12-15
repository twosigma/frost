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

"""Exercise precise demand-load faults at the platform's external DDR port."""

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    RESET_CYCLES,
    UartMonitor,
    UartRxDriver,
    _load_symbol_ranges,
    generate_divided_clock,
    hold_nic_without_mac_clocks,
    load_program_images,
    prepare_program_start,
    start_clocks,
    takes_last_edge,
    wait_for_power_on_reset,
)
from cocotb_tests.tomasulo.load_queue.lq_interface import unpack_fu_complete
from encoders.instruction_encode import (
    enc_csrrs,
    enc_csrrw,
    enc_fence,
    enc_i,
    enc_i_load,
    enc_j,
    enc_lui,
    enc_mret,
    enc_s,
)

DDR_BASE = 0x8000_0000
LINE_A = 0x8100_0000
LW_OFFSET = 4
MEMERR_BASE = 0x4002_1000
SENTINEL = 0x5A5
ERROR_WORD = 0x1122_3344
RETRY_WORD = 0x8000_002A
RETRY_X12 = 0xFFFF_FFFF_8000_002A
OKAY, SLVERR, DECERR = 0, 2, 3

TRAP_PC = 0x100
DEST_REGISTER = 12
DONE_REGISTER = 31
MSTATUS, MTVEC = 0x300, 0x305
MEPC, MCAUSE, MTVAL = 0x341, 0x342, 0x343
LOAD_ACCESS_FAULT = 5
STATUS, IRQ_EN, AXI_RD_ERRS, AXI_ERR = 0x04, 0x08, 0x18, 0x30
STATUS_AXI_RD = 1 << 2


def _retry_program() -> tuple[list[tuple[int, int]], int]:
    """Build two labelled BRAM blocks and leave the handler's reads in GPRs."""
    monitor, line = 10, 11
    prefix = [
        enc_csrrw(0, MSTATUS, 0),
        enc_i(TRAP_PC, 0, 0, 5),
        enc_csrrw(0, MTVEC, 5),
        enc_lui(monitor, MEMERR_BASE >> 12),
        enc_s(0, monitor, 2, IRQ_EN),
        enc_lui(line, LINE_A >> 16),
        enc_i(4, line, 1, line),  # slli forms the positive RV64 address.
        enc_i(SENTINEL, 0, 0, DEST_REGISTER),
        enc_fence(),
    ]
    load_pc = 4 * len(prefix)
    main = [
        *prefix,
        enc_i_load(LW_OFFSET, line, 2, DEST_REGISTER),  # faulting_lw: lw x12, 4(x11)
        enc_i_load(AXI_RD_ERRS, monitor, 6, 16),
        enc_i_load(IRQ_EN, monitor, 6, 17),
        enc_i(1, 0, 0, DONE_REGISTER),
        enc_j(0, 0),
    ]
    handler = [
        enc_i(0, DEST_REGISTER, 0, 13),  # Read x12 at entry.
        enc_csrrs(18, MCAUSE, 0),
        enc_csrrs(19, MEPC, 0),
        enc_csrrs(20, MTVAL, 0),
        enc_i_load(STATUS, monitor, 6, 21),
        enc_i_load(AXI_ERR, monitor, 6, 22),
        enc_i_load(AXI_RD_ERRS, monitor, 6, 23),
        enc_i(STATUS_AXI_RD, 0, 0, 24),
        enc_s(24, monitor, 2, STATUS),
        enc_fence(),
        enc_i_load(STATUS, monitor, 6, 25),
        enc_i_load(AXI_ERR, monitor, 6, 26),
        enc_i_load(AXI_RD_ERRS, monitor, 6, 27),
        enc_mret(),  # Leave mepc unchanged to retry the same LW.
    ]
    image = [(4 * index, word) for index, word in enumerate(main)]
    image.extend((TRAP_PC + 4 * index, word) for index, word in enumerate(handler))
    return image, load_pc


class _DdrReads:
    """Answer a bounded, in-order sequence of single-beat DDR line reads."""

    def __init__(self, dut: Any, replies: Sequence[tuple[int, int, int]]) -> None:
        self.dut = dut
        self.replies = replies  # CPU physical line address, RRESP, line data
        self.accepted: list[tuple[int, int, int, int]] = []
        self.requests = 0

    async def run(self) -> None:
        dut = self.dut
        pending: tuple[int, int, int, int] | None = None
        while True:
            await FallingEdge(dut.i_clk)
            dut.i_ddr_axi_arready.value = int(pending is None)
            dut.i_ddr_axi_rvalid.value = int(pending is not None)
            if pending is not None:
                _, ident, resp, data = pending
                dut.i_ddr_axi_rid.value = ident
                dut.i_ddr_axi_rresp.value = resp
                dut.i_ddr_axi_rdata.value = data
                dut.i_ddr_axi_rlast.value = 1

            await RisingEdge(dut.i_clk)
            assert not int(dut.o_ddr_axi_awvalid.value)
            assert not int(dut.o_ddr_axi_wvalid.value)
            if pending is not None:
                if int(dut.o_ddr_axi_rready.value):
                    address, ident, resp, data = pending
                    self.accepted.append(pending)
                    dut._log.info(
                        "DDR R %#x id=%#x resp=%d data=%#x", address, ident, resp, data
                    )
                    pending = None
            elif int(dut.o_ddr_axi_arvalid.value):
                address = DDR_BASE + int(dut.o_ddr_axi_araddr.value)
                ident = int(dut.o_ddr_axi_arid.value)
                dut._log.info("DDR AR %#x id=%#x", address, ident)
                assert self.requests < len(self.replies), (
                    f"extra DDR AR at {address:#x}"
                )
                expected_address, resp, data = self.replies[self.requests]
                assert address == expected_address, (
                    f"DDR AR expected {expected_address:#x}"
                )
                assert int(dut.o_ddr_axi_arlen.value) == 0
                assert 1 << int(dut.o_ddr_axi_arsize.value) == len(dut.o_ddr_axi_wstrb)
                pending = (address, ident, resp, data)
                self.requests += 1


async def _start(
    dut: Any,
    replies: Sequence[tuple[int, int, int]],
    *,
    image: list[tuple[int, int]] | None = None,
) -> _DdrReads:
    """Boot from BRAM with the external DDR bus idle through reset."""
    await prepare_program_start(dut)
    platform = dut.cpu_and_memory_subsystem
    hold_nic_without_mac_clocks(dut, (platform.soc.nic_access_q,))
    dut.i_uart_rx.value = 1
    dut.i_external_interrupt.value = 0
    dut.i_ddr_axi_rst_n.value = 0
    for name in ("awready", "wready", "bvalid", "arready", "rvalid"):
        getattr(dut, f"i_ddr_axi_{name}").value = 0

    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    cocotb.start_soon(
        generate_divided_clock(
            dut, image_loader=load_program_images if image is None else lambda _: None
        )
    )
    for _ in range(RESET_CYCLES):
        await RisingEdge(dut.i_clk)
    await wait_for_power_on_reset(dut)
    if image is not None:
        await program_bram_image(dut, image)
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst_n.value = 1
    dut.i_rst_n.value = 1
    ddr = _DdrReads(dut, replies)
    cocotb.start_soon(ddr.run())
    return ddr


@cocotb.test()
@takes_last_edge
async def test_memerr_decerr_rd_preserved_retry(dut: Any) -> None:
    """DECERR preserves x12 until the retried LW receives OKAY and retires."""
    image, load_pc = _retry_program()
    ddr = await _start(
        dut,
        [
            (LINE_A, DECERR, ERROR_WORD << (8 * LW_OFFSET)),
            (LINE_A, OKAY, RETRY_WORD << (8 * LW_OFFSET)),
        ],
        image=image,
    )
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    rob, lq = cpu.u_tomasulo.u_rob, cpu.u_tomasulo.u_lq
    write_ports = (
        (cpu.port0_int_we, cpu.port0_int_addr, cpu.port0_int_data),
        (cpu.port1_int_we, cpu.port1_int_addr, cpu.port1_int_data),
    )
    writes: dict[int, list[int]] = defaultdict(list)
    load_retirements = 0
    trap_returns = 0
    failed_loads = 0
    for _ in range(20_000):
        await RisingEdge(dut.i_clk)
        if int(cpu.mret_taken.value):
            trap_returns += 1
            assert len(ddr.accepted) == ddr.requests == 1, "DDR AR before MRET"
            target = int(cpu.trap_target.value)
            assert target == load_pc, f"MRET target {target:#x}, expected {load_pc:#x}"
            dut._log.info("MRET redirects to %#x", target)

        for valid, pc in (
            (rob.o_commit_valid_raw, rob.head_pc),
            (rob.o_commit_2_valid_raw, rob.head_next_pc),
        ):
            if int(valid.value) and int(pc.value) == load_pc:
                load_retirements += 1
                assert len(ddr.accepted) == 2, "LW retired before the OKAY response"
                dut._log.info("LW retired at %#x", load_pc)

        if int(lq.i_result_accepted.value) and int(lq.o_fu_complete_bus_error.value):
            completion = unpack_fu_complete(int(lq.o_fu_complete.value))
            assert completion.valid and completion.exception and completion.value == 0
            assert completion.exc_cause == LOAD_ACCESS_FAULT
            assert int(rob.head_pc.value) == load_pc
            assert completion.tag == int(rob.head_idx.value)
            assert len(ddr.accepted) == 1
            failed_loads += 1
            dut._log.info(
                "LW pc=%#x ROB tag=%d exception=%d completion data=%#x",
                load_pc,
                completion.tag,
                completion.exc_cause,
                completion.value,
            )

        for we, rd, data in write_ports:
            if int(we.value):
                register = int(rd.value)
                if register == DEST_REGISTER and writes[register]:
                    assert len(ddr.accepted) == 2, (
                        "x12 written before the OKAY response"
                    )
                writes[register].append(int(data.value))
        if writes.get(DONE_REGISTER) == [1]:
            break
    else:
        raise AssertionError(f"Retry program timed out, GPR writes: {dict(writes)}")

    assert len(ddr.accepted) == ddr.requests == 2
    assert failed_loads == load_retirements == trap_returns == 1
    expected_record = (ddr.accepted[0][1] << 8) | (DECERR << 1)
    for reg, name, expected in (
        (DEST_REGISTER, "x12 writes", [SENTINEL, RETRY_X12]),
        (13, "x12 at trap entry", [SENTINEL]),
        (18, "mcause", [LOAD_ACCESS_FAULT]),
        (19, "mepc", [load_pc]),
        (20, "mtval", [LINE_A + LW_OFFSET]),
        (21, "STATUS before W1C", [STATUS_AXI_RD]),
        (22, "AXI_ERR before W1C", [expected_record]),
        (23, "AXI_RD_ERRS before W1C", [1]),
        (25, "STATUS after W1C", [0]),
        (26, "AXI_ERR after W1C", [expected_record]),
        (27, "AXI_RD_ERRS after W1C", [1]),
        (16, "AXI_RD_ERRS after retry", [1]),
        (17, "IRQ_EN", [0]),
    ):
        actual = writes.get(reg, [])
        dut._log.info("%s = %s", name, [hex(value) for value in actual])
        assert actual == expected, f"{name}: {actual} != {expected}"


async def _wait_for_uart(dut: Any, uart: UartMonitor, marker: str) -> None:
    for _ in range(2048):
        output = uart.get_output()
        assert "<<FAIL>>" not in output, output
        if marker in output:
            return
        await ClockCycles(dut.i_clk, 128)
    raise AssertionError(f"UART timed out waiting for {marker!r}: {uart.get_output()}")


async def _ecc_poll(dut: Any, ue_address: int | None = None) -> None:
    """Supply one synthetic reader poll, optionally with the first UE report."""
    await FallingEdge(dut.i_clk)
    dut.i_ecc_present.value = 1
    dut.i_ecc_poll.value = 1
    dut.i_ecc_ue_valid.value = int(ue_address is not None)
    dut.i_ecc_ue_addr_valid.value = int(ue_address is not None)
    dut.i_ecc_ue_addr.value = ue_address or 0
    await FallingEdge(dut.i_clk)
    dut.i_ecc_poll.value = 0
    dut.i_ecc_ue_valid.value = 0
    dut.i_ecc_ue_addr_valid.value = 0


@cocotb.test()
@takes_last_edge
async def test_x3_ue_each_ddr_read(dut: Any) -> None:
    """Check the X3 firmware with synthetic AXI responses and reader reports."""
    line_b, line_c = 0x8101_0000, 0x8102_0000
    control_word = 0xA55A_A55A_A55A_A55A
    addresses = (LINE_A, line_b, line_c)
    ddr = await _start(
        dut,
        [
            (LINE_A, SLVERR, control_word ^ 3),
            (line_b, SLVERR, control_word ^ 3),
            (line_c, OKAY, control_word),
        ],
    )
    uart = UartMonitor(dut)
    rx = UartRxDriver(dut)
    await uart.start()

    await _wait_for_uart(dut, uart, "READY a\r\n")
    assert ddr.requests == 0
    await _ecc_poll(dut)
    await rx.send_byte(ord("a"))

    await _wait_for_uart(dut, uart, "READY b\r\n")
    assert ddr.requests == len(ddr.accepted) == 1
    await _ecc_poll(dut, LINE_A)
    await rx.send_byte(ord("b"))

    await _wait_for_uart(dut, uart, "READY c\r\n")
    assert ddr.requests == len(ddr.accepted) == 2
    await rx.send_byte(ord("c"))

    await _wait_for_uart(dut, uart, "<<PASS>>\r\n")
    assert ddr.requests == len(ddr.accepted) == 3
    output = uart.get_output().splitlines()
    labels = ("x3_ue_load_a", "x3_ue_load_b")
    symbols = _load_symbol_ranges(list(labels), "x3_ue_each_ddr_read")
    assert symbols.keys() == set(labels), symbols
    expected = ["READY a", "READY b", "READY c"]
    for index, phase in enumerate("AB"):
        pc = symbols[labels[index]][0]
        expected.append(
            f"{phase} mcause=5 mepc={pc:#x} mtval={addresses[index]:#x} "
            f"AXI_RD_ERRS={index + 1} ID={ddr.accepted[index][1]} RRESP=2"
        )
    expected.extend(
        [
            "UE reports=1 first=0x81000000",
            f"C data={control_word:#x} AXI_RD_ERRS=2",
            "<<PASS>>",
        ]
    )
    assert output == expected, output
