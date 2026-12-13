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
"""Exercise the RISC-V debug module while ``debug_target`` runs.

The cocotb debugger in cocotb_tests.debug.jtag_dtm drives frost's JTAG pins.
The program's PASS banner depends on observing the debugger's memory writes.

The 32-bit ebreak and halfword c.ebreak breakpoints in BRAM require the
Debug-Mode store mirror: it sends debugger stores to the programming port,
the only write path to the instruction copy.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.debug.jtag_dtm import (
    CMDERR_EXCEPTION,
    CMDERR_NOT_SUPPORTED,
    CSR_DCSR,
    CSR_DPC,
    CSR_DSCRATCH0,
    CSR_DSCRATCH1,
    CSR_MEPC,
    CSR_MISA,
    CSR_MSTATUS,
    CSR_MTVEC,
    DCSR_CAUSE_EBREAK,
    DCSR_CAUSE_HALTREQ,
    DCSR_CAUSE_MASK,
    DCSR_CAUSE_SHIFT,
    DCSR_CAUSE_STEP,
    DCSR_EBREAKM,
    DCSR_EBREAKS,
    DCSR_EBREAKU,
    DCSR_PRV_MASK,
    DM_ABSTRACTAUTO,
    DM_DATA0,
    DM_DATA1,
    DM_DMCONTROL,
    DM_HARTINFO,
    DM_SBCS,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HARTSELHI_MASK,
    DMCONTROL_HARTSELLO_MASK,
    DMCONTROL_HASEL,
    DMSTATUS_ALLHALTED,
    DMSTATUS_ALLHAVERESET,
    DMSTATUS_ALLRESUMEACK,
    DMSTATUS_ALLRUNNING,
    DMSTATUS_ALLUNAVAIL,
    DMSTATUS_AUTHENTICATED,
    DMSTATUS_IMPEBREAK,
    FROST_IDCODE,
    GPR_REGNO_BASE,
    INSN_C_EBREAK,
    INSN_EBREAK,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    csrr,
    csrw,
    load,
    store,
)
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    RESET_CYCLES,
    UartMonitor,
    cpu_clock,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
    wait_for_power_on_reset,
)
from encoders.instruction_encode import enc_b, enc_r

BANNER_START = "debug_target: start"
BANNER_PHASE_U = "debug_target: phase U"
BANNER_PASS = "debug_target: <<PASS>>"
MTIME_LO_ADDR = 0x4000_0010
# Scratch address far from the program image in both memory configurations.
# The DDR build places the whole program at 0x8000_0000 and up, so a scratch
# address near the image would corrupt it.
DDR_SCRATCH_ADDR = 0x8010_0000
PROGBUF_PC = 0x17C14


def _expected_misa() -> int:
    """Return the ISA register value selected by the simulation build."""
    return 0x8000_0000_0014_112F | (
        int(os.environ.get("FROST_EXPECT_MISA_V", "0")) << 21
    )


def _read_symbols() -> dict[str, int]:
    """Return the symbol table of the running program (tests/sw.mem -> <app>/sw.mem)."""
    sw_mem = Path("sw.mem")
    elf = (
        sw_mem.resolve().with_name("sw.elf")
        if sw_mem.is_symlink()
        else Path("../sw/apps/debug_target/sw.elf")
    )
    prefix = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
    out = subprocess.run(
        [f"{prefix}nm", str(elf)], check=True, capture_output=True, text=True
    ).stdout
    symbols: dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            symbols[parts[2]] = int(parts[0], 16)
    return symbols


async def _wait_text(
    monitor: UartMonitor, dut: Any, text: str, max_cycles: int = 400000
) -> None:
    for _ in range(max_cycles // 200):
        if monitor.contains(text):
            return
        await ClockCycles(dut.i_clk, 200)
    raise AssertionError(
        f"timeout waiting for UART text {text!r}; got {monitor.get_output()!r}"
    )


async def _reset(dut: Any) -> None:
    dut.i_instr_mem_en.value = 0
    dut.i_rst_n.value = 0
    dut.i_uart_rx.value = 1
    dut.i_external_interrupt.value = 0
    for _ in range(RESET_CYCLES):
        await RisingEdge(dut.i_clk)
    await wait_for_power_on_reset(dut)
    dut.i_rst_n.value = 1


def _cause(dcsr: int) -> int:
    return (dcsr & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT


async def _halted_debugger(dut: Any) -> DebugModule:
    """Start a fresh JTAG session and wait for the hart to park."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=5))
    await dm.activate()
    await dm.halt()
    assert int(dut.cpu_and_memory_subsystem.soc.u_debug_module.i_parked.value)
    assert await dm.dtm.read(DM_ABSTRACTAUTO) == 0
    return dm


@cocotb.test()
@takes_last_edge
async def test_gpr_roundtrip_first_idle(dut: Any) -> None:
    """Store each newly written GPR and sample its read result as busy clears."""
    dm = await _halted_debugger(dut)
    module = dut.cpu_and_memory_subsystem.soc.u_debug_module

    async def first_idle() -> int:
        await RisingEdge(module.cmd_busy)
        await FallingEdge(module.cmd_busy)
        await ReadOnly()
        return int(module.o_data.value)

    values = [0xA510_0000_5ACE_0000 + (n << 32) + n for n in range(32)]
    # Store x0 after a nonzero word. Borrow x30 for the last address.
    for n in [*range(1, 31), 0, 31]:
        base = 30 if n == 31 else 31
        await dm.write_gpr(base, DDR_SCRATCH_ADDR)
        await dm.write_gpr(n, values[n])
        assert int(module.o_data.value) == values[n], f"x{n} write changed data"
        await dm.exec_progbuf([store(n, base, 8)])
        expected = values[n] if n else 0
        # Make both halves distinguishable from the result before issuing the read.
        await dm.dtm.write(DM_DATA0, 0x11223344)
        await dm.dtm.write(DM_DATA1, 0x55667788)
        assert int(module.o_data.value) == 0x5566778811223344
        sample = cocotb.start_soon(first_idle())
        got = await dm.read_gpr(n)
        assert sample.done(), f"x{n} read did not pulse busy"
        assert sample.result() == got == expected, (n, sample.result(), got)
        await dm.exec_progbuf([load(base, base, 8)])
        assert await dm.read_gpr(base) == expected, f"sd x{n} readback"
    await dm.write_gpr(30, values[30])
    for n in range(1, 32):
        assert await dm.read_gpr(n) == values[n], f"x{n} changed"
    cocotb.log.info("All 32 GPR stores and first-idle results matched, x31=%#x", got)


async def _trace_commands(dut: Any, runs: list[list[tuple[int, int]]]) -> None:
    """Record both retirement slots from departure until the hart parks again."""
    module = dut.cpu_and_memory_subsystem.soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    while True:
        await FallingEdge(module.i_parked)
        run: list[tuple[int, int]] = []
        runs.append(run)
        while not int(module.i_parked.value):
            await RisingEdge(clock)
            assert int(cpu.csr_debug_mode.value), "hart left Debug Mode"
            if int(cpu.dbg_commit_valid.value):
                run.append(
                    (int(cpu.dbg_commit_pc.value), int(cpu.dbg_commit_value.value))
                )
            if int(cpu.dbg_commit_2_valid.value):
                run.append(
                    (int(cpu.dbg_commit_2_pc.value), int(cpu.dbg_commit_2_value.value))
                )


@cocotb.test()
@takes_last_edge
async def test_autoexec_both_halves_stream(dut: Any) -> None:
    """Advance once per selected half and stop at the first unmapped element."""
    dm = await _halted_debugger(dut)
    dtm = dm.dtm
    end = 0x40000
    start = end - 5 * 8
    runs: list[list[tuple[int, int]]] = []
    observer = cocotb.start_soon(_trace_commands(dut, runs))
    for trigger in (0, 1):
        words = [
            0x9182_0000_A5B6_0000 + i * 0x1_0000_0011
            for i in range(1 + 5 * trigger, 6 + 5 * trigger)
        ]
        for write in (True, False):
            await dm.write_gpr(dm.S0, start)
            op = store if write else load
            program = [op(dm.S1, dm.S0, 8), addi(dm.S0, dm.S0, 8)]
            if write:
                await dm.write_progbuf([*program, INSN_EBREAK])
                await dtm.write(DM_DATA0, words[0] & 0xFFFFFFFF)
                await dtm.write(DM_DATA1, words[0] >> 32)
            else:
                # Prime s1. Each read transfers it before fetching the next word.
                await dm.exec_progbuf(program)
            await dm.command(
                dm.access_register(GPR_REGNO_BASE + dm.S1, write=write, postexec=True)
            )
            await dtm.write(DM_ABSTRACTAUTO, 1 << trigger)
            assert await dtm.read(DM_ABSTRACTAUTO) == 1 << trigger
            runs.clear()
            first = start + (8 if write else 16)
            for index, next_addr in enumerate(range(first, end + 1, 8)):
                halves = [0, 0]
                for half in (1 - trigger, trigger):
                    assert len(runs) == index, "other half ran the command"
                    if write:
                        value = words[index + 1] if next_addr < end else 0
                        await dtm.write(
                            DM_DATA0 + half, (value >> (32 * half)) & 0xFFFFFFFF
                        )
                    else:
                        halves[half] = await dtm.read(DM_DATA0 + half)
                if not write:
                    assert halves[0] | (halves[1] << 32) == words[index]
                fault = next_addr == end
                assert await dm.wait_command() == (CMDERR_EXCEPTION if fault else 0)
                assert len(runs) == index + 1
                advances = [v for pc, v in runs[-1] if pc == PROGBUF_PC + 4]
                assert advances == ([] if fault else [next_addr + 8]), runs[-1]

            count = len(runs)
            assert await dtm.read(DM_ABSTRACTAUTO) == 1 << trigger
            await dtm.read(DM_DATA0 + trigger)
            await dtm.write(DM_DATA0 + trigger, 0xA5A5A5A5)
            assert await dm.wait_command() == CMDERR_EXCEPTION
            await dtm.write(DM_ABSTRACTAUTO, 0)
            assert len(runs) == count, "hart ran again before W1C"
            await dm.clear_cmderr()
            assert await dm.read_gpr(dm.S0) == end
            if not write:
                assert await dm.read_gpr(dm.S1) == words[-1]
            cocotb.log.info(
                "data%d %s: %d advances then cmderr=3, no rerun before W1C",
                trigger,
                op.__name__,
                count - 1,
            )
    observer.cancel()


@cocotb.test()
@takes_last_edge
async def test_postexec_once_three_endings(dut: Any) -> None:
    """Transfer x5 before a single increment and stop at each kind of break."""
    dm = await _halted_debugger(dut)
    assert await dm.dmstatus() & DMSTATUS_IMPEBREAK
    assert (await dm.abstractcs() >> 24) & 31 == 8
    dpc, dcsr = await dm.read_dpc(), await dm.read_dcsr()
    marker = 0xA55A5AA5
    old, new = 0x1234_5678_0000_0007, 0x9ABC_DEF0_0000_002A
    await dm.write_mem(DDR_SCRATCH_ADDR, 4, marker, fence=False)
    assert await dm.read_mem(DDR_SCRATCH_ADDR, 4) == marker
    await dm.write_gpr(7, DDR_SCRATCH_ADDR)
    inc = addi(5, 5, 1)
    sw = store(5, 7, 4)
    programs = {
        "ebreak": [inc, INSN_EBREAK, sw, INSN_EBREAK],
        # Put the marker store immediately after the compressed instruction.
        "compressed ebreak": [
            inc,
            INSN_C_EBREAK | ((sw & 0xFFFF) << 16),
            (sw >> 16) | (INSN_C_EBREAK << 16),
        ],
        "implicit": [inc, *(addi(6, 6, 1 << i) for i in range(7))],
    }
    runs: list[list[tuple[int, int]]] = []
    observer = cocotb.start_soon(_trace_commands(dut, runs))
    for ending, program in programs.items():
        for write in (False, True):
            await dm.write_gpr(5, old)
            await dm.write_gpr(6, 0)
            await dm.write_progbuf(program)
            await dm.dtm.write(DM_DATA0, new & 0xFFFFFFFF)
            await dm.dtm.write(DM_DATA1, new >> 32)
            runs.clear()
            await dm.command(
                dm.access_register(GPR_REGNO_BASE + 5, write=write, postexec=True)
            )
            assert len(runs) == 1 and await dm.is_halted()
            count = 8 if ending == "implicit" else 1
            expected = [PROGBUF_PC + 4 * i for i in range(count)]
            assert [pc for pc, _ in runs[0] if pc in expected] == expected
            if not write:
                lo = await dm.dtm.read(DM_DATA0)
                hi = await dm.dtm.read(DM_DATA1)
                assert lo | (hi << 32) == old
            assert await dm.read_gpr(5) == (new if write else old) + 1
            assert await dm.read_gpr(6) == (127 if ending == "implicit" else 0)
            assert await dm.read_mem(DDR_SCRATCH_ADDR, 4) == marker
            assert (await dm.read_dpc(), await dm.read_dcsr()) == (dpc, dcsr)
        cocotb.log.info(
            "%s read and write each ran once, dpc=%#x dcsr=%#x", ending, dpc, dcsr
        )
    observer.cancel()


@cocotb.test()
@takes_last_edge
async def test_progbuf_fault_stops_younger(dut: Any) -> None:
    """Keep only the older increment on a program-buffer exception."""
    dm = await _halted_debugger(dut)
    assist = int(dut.MISALIGNED_HW.value)
    assert assist == int(os.environ.get("MISALIGNED_HW", "1"))
    csrs = (0x342, CSR_MEPC, 0x343, CSR_MSTATUS, CSR_DPC, CSR_DCSR)
    seeds = [11, 0x1A00, 0xBAD01234]  # mcause, mepc, mtval
    for csr, seed in zip(csrs, seeds):
        await dm.write_csr(csr, seed)

    async def snapshot() -> list[int]:
        await dm.exec_progbuf([csrr(10 + i, csr) for i, csr in enumerate(csrs)])
        return [await dm.read_gpr(10 + i) for i in range(len(csrs))]

    before = await snapshot()
    assert before[:3] == seeds
    base = DDR_SCRATCH_ADDR + 24
    guard = [0x1122334455667788, 0x99AABBCCDDEEFF00, 0xFACEB00C12345678]
    for i, word in enumerate(guard):
        await dm.write_mem(base + i * 8, 8, word, fence=False)
        assert await dm.read_mem(base + i * 8, 8) == word
    data = 0xFEEDCAFEDEADBEEF
    await dm.write_gpr(5, data)
    await dm.write_gpr(6, 40)
    await dm.write_gpr(7, base)
    await dm.write_gpr(8, 0x100000)
    assert await dm.read_gpr(8) == 0x100000
    assert await dm.read_gpr(7) == base
    # Offset 7 crosses a 32-byte sector boundary. Check both sides of the store.
    faults = {
        "illegal": 0xC0001073,  # unimp (write read-only cycle)
        "unmapped ld": load(5, 8, 8),
        "misaligned ld": load(5, 7, 8, 7),
        "misaligned sd": store(5, 7, 8, 7),
    }
    runs: list[list[tuple[int, int]]] = []
    observer = cocotb.start_soon(_trace_commands(dut, runs))
    for count, (name, op) in enumerate(faults.items(), 1):
        runs.clear()
        await dm.exec_progbuf(
            [addi(6, 6, 1), op, store(5, 7, 4, 16)], expect=CMDERR_EXCEPTION
        )
        assert await dm.is_halted() and int(
            dut.cpu_and_memory_subsystem.soc.u_debug_module.i_parked.value
        )
        assert len(runs) == 1
        assert [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_PC + 32] == [
            PROGBUF_PC
        ]
        await dm.clear_cmderr()
        assert await dm.read_gpr(6) == 40 + count
        assert await dm.read_gpr(5) == data
        assert await snapshot() == before
        for i, word in enumerate(guard):
            assert await dm.read_mem(base + i * 8, 8) == word, (name, i)
        cocotb.log.info(
            "%s parked with cmderr=3, x6=%d, CSRs and memory unchanged, assist=%d",
            name,
            40 + count,
            assist,
        )
    observer.cancel()


@cocotb.test()
@takes_last_edge
async def test_progbuf_csr_roundtrip(dut: Any) -> None:
    """Read and set dpc, round-trip both scratch CSRs and resume at the new PC."""
    dm = await _halted_debugger(dut)
    assert (await dm.dtm.read(DM_HARTINFO) >> 20) & 15 == 2
    saved = await dm.read_gpr(dm.S0)
    await dm.exec_progbuf([csrr(dm.S0, CSR_DPC)])
    original = await dm.read_gpr(dm.S0)
    pc = 0x1E000
    assert original != pc and original % 2 == 0
    await dm.exec_progbuf([addi(7, 0, 23)])
    assert await dm.read_gpr(7) == 23
    await dm.exec_progbuf([addi(7, 7, -23)])
    assert await dm.read_gpr(7) == 0
    # Resume into an observable instruction followed by a jump to itself.
    await dm.write_mem(pc, 8, addi(7, 0, 37) | (0x6F << 32))
    await dm.write_gpr(dm.S0, pc)
    assert await dm.read_dpc() == original
    await dm.exec_progbuf(
        [csrw(CSR_DPC, dm.S0), addi(dm.S0, 0, 0), csrr(dm.S0, CSR_DPC)]
    )
    assert await dm.read_gpr(dm.S0) == pc
    a, b = 0x12345678ABCDEF00, 0xFEDCBA9876543210
    await dm.write_gpr(5, a)
    await dm.write_gpr(6, b)
    await dm.exec_progbuf(
        [
            csrw(CSR_DSCRATCH0, 5),
            csrw(CSR_DSCRATCH1, 6),
            csrr(5, CSR_DSCRATCH1),
            csrr(6, CSR_DSCRATCH0),
        ]
    )
    assert (await dm.read_gpr(5), await dm.read_gpr(6)) == (b, a)
    assert await dm.read_dpc() == pc
    await dm.write_gpr(dm.S0, saved)
    assert await dm.read_gpr(dm.S0) == saved

    async def first_pc() -> int:
        cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        await FallingEdge(cpu.csr_debug_mode)
        while True:
            await RisingEdge(cpu_clock(dut))
            if int(cpu.dbg_commit_valid.value):
                return int(cpu.dbg_commit_pc.value)

    first = cocotb.start_soon(first_pc())
    await dm.resume()
    await dm.halt()
    assert first.done() and first.result() == pc
    assert await dm.read_gpr(7) == 37 and await dm.read_dpc() == pc + 4
    assert await dm.read_gpr(dm.S0) == saved
    cocotb.log.info(
        "dpc stayed at %#x until CSRW, first resumed PC=%#x", original, first.result()
    )


@cocotb.test()
@takes_last_edge
async def test_progbuf_wfi_pending_irq_mprv(dut: Any) -> None:
    """Run WFI, a wide shift and a translated load with an enabled timer pending."""
    dm = await _halted_debugger(dut)
    assert await dm.read_dcsr() & (1 << 4), "expected mprven=1"
    root, middle, leaf = DDR_SCRATCH_ADDR, 0x80101000, 0x80102000
    va, frame = 0x80200000, 0x80300000
    physical, translated = 0xAA55_0011_2233_4455, 0x55AA_FFEE_DDCC_BBAA
    # Map a supervisor page with VPN[2:0] = (2, 1, 0). Set A and D in advance.
    for addr, value in (
        (root + 2 * 8, (middle >> 2) | 1),
        (middle + 8, (leaf >> 2) | 1),
        (leaf, (frame >> 2) | 0xC7),
        (va, physical),
        (frame, translated),
    ):
        await dm.write_mem(addr, 8, value, fence=False)
        assert await dm.read_mem(addr, 8) == value
    satp = (8 << 60) | (root >> 12)
    await dm.write_csr(0x180, satp)
    assert await dm.read_csr(0x180) == satp
    await dm.exec_progbuf([0x12000073])  # sfence.vma

    handler = 0x1E000
    await dm.write_mem(handler, 8, addi(28, 28, 1) | (0x6F << 32))
    await dm.write_gpr(28, 0)
    await dm.write_csr(CSR_MTVEC, handler)
    assert await dm.read_csr(CSR_MTVEC) == handler
    await dm.write_mem(0x40000018, 8, 0, fence=False)  # mtimecmp
    await dm.write_csr(0x304, 1 << 7)  # mie.MTIE
    assert await dm.read_csr(0x304) & (1 << 7)
    await dm.write_gpr(7, va)
    status = await dm.read_csr(CSR_MSTATUS)
    mask = (1 << 17) | (3 << 11) | (1 << 3)
    runs: list[list[tuple[int, int]]] = []
    observer = cocotb.start_soon(_trace_commands(dut, runs))
    for mprv, expected in enumerate((physical, translated)):
        bits = (mprv << 17) | (1 << 11) | (1 << 3)  # MPP=S, MIE=1
        await dm.write_csr(CSR_MSTATUS, (status & ~mask) | bits)
        assert await dm.read_csr(CSR_MSTATUS) & mask == bits
        assert await dm.read_csr(0x344) & (1 << 7)  # mip.MTIP
        await dm.write_gpr(5, 0x1234)
        await dm.write_gpr(6, 0)
        runs.clear()
        # wfi, slli x5,x5,40, ld x6,0(x7)
        await dm.exec_progbuf([0x10500073, 0x02829293, load(6, 7, 8)])
        assert len(runs) == 1 and all(pc != handler for pc, _ in runs[0])
        assert [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_PC + 12] == [
            PROGBUF_PC,
            PROGBUF_PC + 4,
            PROGBUF_PC + 8,
        ]
        assert await dm.read_gpr(5) == 0x1234 << 40
        assert await dm.read_gpr(6) == expected
        assert await dm.read_gpr(28) == 0 and await dm.is_halted()
        assert await dm.read_csr(0x344) & (1 << 7)
        cocotb.log.info(
            "MTIP pending, MPRV=%d, shift=%#x load=%#x", mprv, 0x1234 << 40, expected
        )
    observer.cancel()


@cocotb.test()
@takes_last_edge
async def test_progbuf_memory_lanes_resume(dut: Any) -> None:
    """Check each aligned store with all load widths and two resumed checksums."""
    dm = await _halted_debugger(dut)
    saved = {n: await dm.read_gpr(n) for n in range(5, 15)}
    bases = (0x30000, DDR_SCRATCH_ADDR)
    widths = (1, 2, 4, 8)
    lanes = [(size, lane) for size in widths for lane in range(0, 8, size)]
    loads = [(w, signed) for w in widths for signed in (True, False) if signed or w < 8]
    mask = (1 << 64) - 1
    sums = []
    guard = bytes.fromhex("1021324354657607")
    await dm.write_gpr(6, int.from_bytes(guard, "little"))

    async def data_access() -> None:
        bus = dut.cpu_and_memory_subsystem.cpu
        cpu = bus.hart.cpu_inst
        while True:
            await RisingEdge(cpu_clock(dut))
            if (
                int(bus.data_req_valid.value)
                or int(cpu.o_data_mem_cached_read_enable.value)
                or int(cpu.u_tomasulo.u_lq.o_l0_hit.value)
                or int(cpu.sq_count.value)
            ):
                return

    for index, base in enumerate(bases):
        await dm.write_gpr(5, base)
        payload = (0xFEDCBA9889ABCDEF - index * 0x0101010101010101).to_bytes(
            8, "little"
        )
        await dm.write_progbuf([store(6, 5, 8), load(8, 5, 8), INSN_EBREAK])
        access = cocotb.start_soon(data_access())
        await dm.write_gpr(7, int.from_bytes(payload, "little"))
        assert await dm.read_gpr(5) == base
        assert not access.done(), "transfer without postexec accessed memory"
        await dm.command(
            dm.access_register(0, write=False, transfer=False, postexec=True)
        )
        assert access.done() and await dm.read_gpr(8) == int.from_bytes(guard, "little")
        # Each case has its own doubleword so all effects survive until resume.
        for start in (1, 9):
            await dm.exec_progbuf(
                [
                    store(6, 5, 8, i * 8)
                    for i in range(start, min(start + 8, len(lanes)))
                ]
            )
        checksum = 0
        for i, (size, lane) in enumerate(lanes):
            row = bytearray(guard)
            row[lane : lane + size] = payload[:size]
            checksum += int.from_bytes(row, "little")
            program = [store(7, 5, size, i * 8 + lane)]
            expected = []
            for rd, (width, signed) in enumerate(loads, 8):
                offset = lane - lane % width
                program.append(load(rd, 5, width, i * 8 + offset, unsigned=not signed))
                expected.append(
                    int.from_bytes(
                        row[offset : offset + width], "little", signed=signed
                    )
                    & mask
                )
            await dm.exec_progbuf(program)
            got = [await dm.read_gpr(rd) for rd in range(8, 15)]
            assert got == expected, (base, size, lane, got, expected)
        sums.append(checksum & mask)

    # Sum the two arrays independently in ordinary execution, then halt at EBREAK.
    pc = 0x1E000
    loop = [
        load(25, 20, 8),
        load(26, 21, 8),
        enc_r(0, 25, 22, 0, 22),
        enc_r(0, 26, 23, 0, 23),
        addi(20, 20, 8),
        addi(21, 21, 8),
        addi(24, 24, -1),
        enc_b(0, 24, 1, -28),
        INSN_EBREAK,
    ]
    for i, word in enumerate(loop):
        await dm.write_mem(pc + i * 4, 4, word, fence=False)
    await dm.fence_i()
    for rd, value in enumerate((*bases, 0, 0, len(lanes)), 20):
        await dm.write_gpr(rd, value)
    await dm.set_step(False)
    await dm.write_dpc(pc)
    for rd, value in saved.items():
        await dm.write_gpr(rd, value)
    await dm.resume(wait_halted=True)
    assert await dm.read_dpc() == pc + 4 * (len(loop) - 1)
    assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_EBREAK
    assert await dm.read_gpr(24) == 0
    assert [await dm.read_gpr(rd) for rd in (22, 23)] == sums
    cocotb.log.info("15 lanes and 105 loads per region, resumed sums %#x %#x", *sums)


@cocotb.test()
@takes_last_edge
async def test_progbuf_fence_output_order(dut: Any) -> None:
    """Wait for both FIFO responses and count each effect once through resume."""
    dm = await _halted_debugger(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    module = soc.u_debug_module
    fifo, pc = 0x40000008, 0x1E000
    await dm.write_mem(pc, 8, addi(28, 28, 1) | (INSN_EBREAK << 32))
    await dm.set_step(False)
    await dm.write_gpr(28, 0)
    await dm.write_gpr(5, fifo)
    program = [load(6, 5, 4, unsigned=True), store(7, 5, 4), 0x0F40000F]  # fence iorw,o
    expected = ["pop", "read ack", "push", "write ack"]

    def fifo_response() -> bool:
        return (
            bool(int(soc.local_resp_valid.value))
            and int(soc.mmio_load_addr.value) == fifo
        )

    async def stall(write: int) -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if fifo_response() and int(soc.local_write.value) == write:
                break
        assert int(soc.bus_slave.o_local_resp_ready.value)
        soc.bus_slave.o_local_resp_ready.value = Force(0)
        for _ in range(256):
            await RisingEdge(dut.i_clk)
            assert fifo_response() and int(soc.local_write.value) == write
            assert not int(soc.bus_slave.o_local_resp_ready.value)
            assert int(module.cmd_busy.value), "idle during a stalled device response"
        await FallingEdge(dut.i_clk)
        soc.bus_slave.o_local_resp_ready.value = Release()

    async def observe(events: list[str]) -> None:
        await RisingEdge(module.cmd_busy)
        while True:
            await RisingEdge(dut.i_clk)
            if not int(module.cmd_busy.value):
                assert events == expected, events
            if int(soc.o_fifo0_rd_en.value):
                events.append("pop")
            if int(soc.o_fifo0_wr_en.value):
                events.append("push")
            if fifo_response() and int(soc.bus_slave.o_local_resp_ready.value):
                events.append("write ack" if int(soc.local_write.value) else "read ack")

    for write in (0, 1):
        old, new = 0xAABB0001 + write, 0xCCDD0003 + write
        assert int(soc.i_fifo0_empty.value)
        await dm.write_mem(fifo, 4, old, fence=False)
        assert not int(soc.i_fifo0_empty.value)
        await dm.write_gpr(7, new)
        await dm.write_dpc(pc)
        events: list[str] = []
        runs: list[list[tuple[int, int]]] = []
        observer = cocotb.start_soon(observe(events))
        delay = cocotb.start_soon(stall(write))
        trace = cocotb.start_soon(_trace_commands(dut, runs))
        await dm.exec_progbuf(program)
        trace.cancel()
        assert delay.done() and len(runs) == 1
        assert [addr for addr, _ in runs[0]].count(PROGBUF_PC + 8) == 1
        assert await dm.read_gpr(6) == old
        await dm.resume(wait_halted=True)
        assert await dm.read_dpc() == pc + 4
        assert await dm.read_gpr(28) == 1 + write
        observer.cancel()
        assert events == expected
        assert await dm.read_mem(fifo, 4) == new
        assert int(soc.i_fifo0_empty.value)
        cocotb.log.info(
            "%s response held 256 cycles, through resume %s",
            "write" if write else "read",
            events,
        )


async def _misaligned_steps(dm: DebugModule, patch_addr: int, resume_pc: int) -> None:
    """Step over a misaligned ld and sd to DDR, then try one in Debug Mode."""
    lo, mid, hi = 0x0123456789ABCDEF, 0x8877665544332211, 0xF0E0D0C0B0A09080
    for offset, value in ((0, lo), (8, mid), (16, hi)):
        await dm.write_mem(DDR_SCRATCH_ADDR + offset, 8, value)
    saved_regs = {n: await dm.read_gpr(n) for n in (5, 6, 7)}
    saved_patch = await dm.read_mem(patch_addr, 8)
    saved_dcsr = await dm.read_dcsr()
    stored = 0x1122334455667788
    # ld t1, 1(t0); sd t2, 9(t0), with t0 at the DDR scratch area.
    await dm.write_mem(
        patch_addr, 8, load(6, 5, 8, imm=1) | (store(7, 5, 8, imm=9) << 32)
    )
    await dm.write_gpr(5, DDR_SCRATCH_ADDR)
    await dm.write_gpr(6, 0)
    await dm.write_gpr(7, stored)
    await dm.write_dpc(patch_addr)
    await dm.set_step(True)
    for expected in (patch_addr + 4, patch_addr + 8):
        dpc = await dm.step()
        dcsr = await dm.read_dcsr()
        assert dpc == expected and _cause(dcsr) == DCSR_CAUSE_STEP, (
            f"misaligned step: dpc={dpc:#x} expected {expected:#x} dcsr={dcsr:#x}"
        )
    want = (lo >> 8) | ((mid & 0xFF) << 56)
    got = await dm.read_gpr(6)
    assert got == want, f"misaligned ld: {got:#x} expected {want:#x}"
    want_mid = (mid & 0xFF) | ((stored << 8) & 0xFFFF_FFFF_FFFF_FF00)
    want_hi = (hi & ~0xFF) | (stored >> 56)
    got_mid = await dm.read_mem(DDR_SCRATCH_ADDR + 8, 8)
    got_hi = await dm.read_mem(DDR_SCRATCH_ADDR + 16, 8)
    assert (got_mid, got_hi) == (want_mid, want_hi), (
        f"misaligned sd: {got_mid:#x} {got_hi:#x} expected {want_mid:#x} {want_hi:#x}"
    )
    await dm.write_dcsr(saved_dcsr)
    await dm.write_dpc(resume_pc)
    for n, value in saved_regs.items():
        await dm.write_gpr(n, value)
    await dm.write_mem(patch_addr, 8, saved_patch)
    # Debug Mode: the same misaligned load from the program buffer faults.
    await dm.read_mem(DDR_SCRATCH_ADDR + 1, 8, expect=CMDERR_EXCEPTION)
    assert (await dm.cmderr()) == 0


async def _pointer_mask_steps(dm: DebugModule, patch_addr: int, resume_pc: int) -> None:
    """DRET restores U masking; debug entry uses M, or MPRV with mprven set."""
    saved_csrs = {n: await dm.read_csr(n) for n in (0x300, 0x10A)}
    saved_regs = {n: await dm.read_gpr(n) for n in (5, 6, 7)}
    saved_patch = await dm.read_mem(patch_addr, 8)
    saved_dcsr = await dm.read_dcsr()
    await dm.write_csr(0x300, saved_csrs[0x300] & ~((1 << 17) | (1 << 19)))
    await dm.write_mem(patch_addr, 8, load(6, 5, 8) | (store(7, 5, 8, imm=8) << 32))
    for pmm, pmlen in ((2, 7), (3, 16)):
        tagged = DDR_SCRATCH_ADDR | (0x35 << (64 - pmlen))
        await dm.write_csr(0x10A, pmm << 32)
        await dm.write_mem(DDR_SCRATCH_ADDR, 8, 0x123456789ABCDEF0)
        await dm.write_gpr(5, tagged)
        await dm.write_gpr(7, 0xFEDCBA9876543210)
        await dm.write_dcsr(saved_dcsr & ~DCSR_PRV_MASK)
        await dm.set_step(True)
        await dm.write_dpc(patch_addr)
        assert (await dm.step()) == patch_addr + 4
        assert (await dm.read_gpr(6)) == 0x123456789ABCDEF0
        assert (await dm.read_dcsr()) & DCSR_PRV_MASK == 0
        # Debug entry executes at M privilege without MPRV.
        await dm.read_mem(tagged, 8, expect=CMDERR_EXCEPTION)
        assert (await dm.step()) == patch_addr + 8
        assert (await dm.read_mem(DDR_SCRATCH_ADDR + 8, 8)) == 0xFEDCBA9876543210
        # dcsr.mprven is one, so an explicit debug access can select U.
        await dm.write_csr(
            0x300, (saved_csrs[0x300] & ~((3 << 11) | (1 << 19))) | (1 << 17)
        )
        assert (await dm.read_mem(tagged, 8)) == 0x123456789ABCDEF0
        await dm.write_csr(0x300, saved_csrs[0x300])
    await dm.write_csr(0x10A, saved_csrs[0x10A])
    await dm.write_dcsr(saved_dcsr)
    await dm.write_dpc(resume_pc)
    for n, value in saved_regs.items():
        await dm.write_gpr(n, value)
    await dm.write_mem(patch_addr, 8, saved_patch)


@cocotb.test()
@takes_last_edge
async def test_debug(dut: Any) -> None:
    """Bit-bang a full debugger session against the frost toplevel."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    log = cocotb.log
    syms = _read_symbols()
    for name in (
        "counter",
        "flag",
        "ecall_count",
        "table",
        "bp_target",
        "bp_target_rvc",
        "u_loop",
        "u_ecall_site",
        "u_loop_end",
        "trap_entry",
        "trap_dispatch",
    ):
        if name not in syms:
            raise AssertionError(f"symbol {name} missing from debug_target")
    log.info(
        "symbols: "
        + ", ".join(
            f"{k}={syms[k]:#x}"
            for k in ("counter", "flag", "bp_target", "u_loop", "trap_entry")
        )
    )

    jtag = JtagDriver(dut, half_period=4)
    await _reset(dut)
    monitor = UartMonitor(dut)
    await monitor.start()

    # ---- DTM identification ------------------------------------------------
    await jtag.reset()
    dtm = Dtm(jtag, idle_cycles=0)
    dtm.trace = os.environ.get("FROST_DMI_TRACE") == "1"
    idcode = await dtm.idcode()
    assert idcode == FROST_IDCODE, f"IDCODE {idcode:#x}"
    dtmcs = await dtm.dtmcs_read()
    assert dtmcs & 0xF == 1, f"dtmcs version {dtmcs:#x}"
    assert (dtmcs >> 4) & 0x3F == 7, f"dtmcs abits {dtmcs:#x}"
    log.info(f"dtmcs={dtmcs:#x} idle hint={(dtmcs >> 12) & 7}")

    # ---- Debug module activation and OpenOCD's examine probes ---------------
    dm = DebugModule(dtm, log)
    await dm.activate()
    await dtm.write(
        DM_DMCONTROL,
        DMCONTROL_DMACTIVE
        | DMCONTROL_HASEL
        | DMCONTROL_HARTSELLO_MASK
        | DMCONTROL_HARTSELHI_MASK,
    )
    dmcontrol = await dtm.read(DM_DMCONTROL)
    assert dmcontrol & DMCONTROL_DMACTIVE
    assert (
        dmcontrol
        & (DMCONTROL_HASEL | DMCONTROL_HARTSELLO_MASK | DMCONTROL_HARTSELHI_MASK)
        == 0
    ), f"hartsel/hasel must be WARL 0: dmcontrol={dmcontrol:#x}"
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    hartinfo = await dtm.read(DM_HARTINFO)
    assert hartinfo & 0xFFF == 0x7B4 and (hartinfo >> 16) & 1 == 0, (
        f"hartinfo {hartinfo:#x}"
    )
    assert (await dtm.read(DM_SBCS)) == 0
    cs = await dm.abstractcs()
    assert (cs >> 24) & 0x1F == 8 and cs & 0xF == 2, f"abstractcs {cs:#x}"
    status = await dm.dmstatus()
    assert (
        status & 0xF == 2
        and status & DMSTATUS_AUTHENTICATED
        and status & DMSTATUS_IMPEBREAK
    ), f"dmstatus {status:#x}"
    if status & DMSTATUS_ALLHAVERESET:
        await dm.ack_havereset()
        assert not (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET

    await _wait_text(monitor, dut, BANNER_START)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLRUNNING and not status & DMSTATUS_ALLHALTED, (
        f"dmstatus {status:#x}"
    )

    # ---- Halt in M-mode ------------------------------------------------------
    await dm.halt()
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_HALTREQ, f"dcsr {dcsr:#x}"
    assert dcsr & DCSR_PRV_MASK == 3, f"dcsr.prv {dcsr:#x}"
    assert (dcsr >> 28) == 4, f"xdebugver {dcsr:#x}"
    dpc = await dm.read_dpc()
    log.info(f"halted: dcsr={dcsr:#x} dpc={dpc:#x}")
    counter_at_halt = await dm.read_mem(syms["counter"], 8)
    await ClockCycles(dut.i_clk, 200)
    assert (await dm.read_mem(syms["counter"], 8)) == counter_at_halt, (
        "counter moved while halted"
    )

    # ---- GPRs: both sizes, x0, unsupported forms ------------------------------
    assert (await dm.read_gpr(0)) == 0
    saved_t0 = await dm.read_gpr(5)
    await dm.write_gpr(5, 0x1122334455667788)
    assert (await dm.read_gpr(5)) == 0x1122334455667788
    assert (await dm.read_gpr(5, size=32)) == 0x55667788
    await dm.command(
        dm.access_register(0x1000 + 5, write=True, size=32), expect=CMDERR_NOT_SUPPORTED
    )
    await dm.clear_cmderr()
    await dm.command(
        dm.access_register(0x1000 + 5, write=False, size=128),
        expect=CMDERR_NOT_SUPPORTED,
    )
    await dm.clear_cmderr()
    await dm.command(
        dm.access_register(0x0300, write=False, size=64), expect=CMDERR_NOT_SUPPORTED
    )
    await dm.clear_cmderr()
    await dm.write_gpr(5, saved_t0)
    all_gprs = [await dm.read_gpr(i) for i in range(32)]
    log.info("gprs: " + " ".join(f"{v:x}" for v in all_gprs))

    # ---- CSRs through the program buffer -------------------------------------
    misa = await dm.read_csr(CSR_MISA)
    assert misa == _expected_misa(), f"misa {misa:#x}"
    assert (await dm.read_csr(CSR_MTVEC)) == syms["trap_entry"]
    await dm.write_csr(CSR_DSCRATCH0, 0xDEADBEEFCAFEF00D)
    assert (await dm.read_csr(CSR_DSCRATCH0)) == 0xDEADBEEFCAFEF00D
    assert (await dm.read_csr(CSR_DPC)) == dpc

    # A doubleword patch supplies two executable instruction words in BRAM.
    patch_addr = 0x1E000
    saved_patch = await dm.read_mem(patch_addr, 8)
    saved_next = await dm.read_mem(patch_addr + 8, 4)
    saved_dcsr = await dm.read_dcsr()
    await dm.write_mem(patch_addr + 8, 4, INSN_EBREAK)
    await dm.write_mem(patch_addr, 8, addi(5, 0, 17) | (addi(5, 5, 23) << 32))
    await dm.write_gpr(5, 0)
    await dm.write_dpc(patch_addr)
    await dm.set_step(True)
    assert (await dm.step()) == patch_addr + 4
    assert (await dm.read_gpr(5)) == 17, "lower instruction word was not mirrored"
    assert (await dm.step()) == patch_addr + 8
    assert (await dm.read_gpr(5)) == 40, "upper instruction word was not mirrored"
    await dm.write_dcsr(saved_dcsr)
    await dm.write_dpc(dpc)
    await dm.write_gpr(5, saved_t0)
    await dm.write_mem(patch_addr, 8, saved_patch)
    await dm.write_mem(patch_addr + 8, 4, saved_next)

    # ---- Memory: BRAM data, MMIO, DDR, sizes -------------------------------
    table = syms["table"]
    assert (await dm.read_mem(table, 8)) == 0x1000000000000001
    assert (await dm.read_mem(table + 8, 4)) == 0x00000002
    assert (await dm.read_mem(table + 8, 2)) == 0x0002
    assert (await dm.read_mem(table + 8, 1)) == 0x02
    await dm.write_mem(table + 16, 8, 0xA5A5A5A5A5A5A5A5)
    assert (await dm.read_mem(table + 16, 8)) == 0xA5A5A5A5A5A5A5A5
    await dm.write_mem(table + 16, 2, 0x1234)
    assert (await dm.read_mem(table + 16, 8)) == 0xA5A5A5A5A5A51234
    await dm.write_mem(table + 16, 1, 0x99)
    assert (await dm.read_mem(table + 16, 8)) == 0xA5A5A5A5A5A51299
    mtime_a = await dm.read_mem(MTIME_LO_ADDR, 4)
    mtime_b = await dm.read_mem(MTIME_LO_ADDR, 4)
    assert mtime_b > mtime_a, f"mtime did not advance: {mtime_a} {mtime_b}"
    await dm.write_mem(DDR_SCRATCH_ADDR, 8, 0x0123456789ABCDEF)
    await dm.write_mem(DDR_SCRATCH_ADDR + 8, 4, 0xFEEDFACE)
    assert (await dm.read_mem(DDR_SCRATCH_ADDR, 8)) == 0x0123456789ABCDEF
    assert (await dm.read_mem(DDR_SCRATCH_ADDR + 8, 4)) == 0xFEEDFACE

    # ---- Misaligned accesses: single steps, and none in Debug Mode -----------
    # With the misaligned-access engine (MISALIGNED_HW, the default), a step
    # over a misaligned load or store to DDR retires it as one instruction and
    # halts at the next. In Debug Mode the access keeps its exception, so a
    # program buffer's misaligned load reports cmderr 3.
    if os.environ.get("MISALIGNED_HW", "1") != "0":
        await _misaligned_steps(dm, patch_addr, dpc)

    await _pointer_mask_steps(dm, patch_addr, dpc)

    # ---- A progbuf exception: unmapped address -> cmderr 3 -------------------
    await dm.read_mem(0xDEAD_0000_0000, 8, expect=CMDERR_EXCEPTION)
    assert (await dm.cmderr()) == 0
    assert (await dm.read_gpr(0)) == 0

    # ---- abstractauto: OpenOCD's block read loop -----------------------------
    saved_s0 = await dm.read_gpr(dm.S0)
    saved_s1 = await dm.read_gpr(dm.S1)
    await dm.write_gpr(dm.S0, table)
    # This mirrors OpenOCD's block read: a progbuf-only run primes s1 with the
    # first element, then a transfer+postexec command moves it out while the
    # program loads the next. With autoexecdata set, every data0 read re-runs
    # that command.
    await dm.exec_progbuf([load(dm.S1, dm.S0, 8), addi(dm.S0, dm.S0, 8)])
    await dm.command(
        dm.access_register(0x1000 + dm.S1, write=False, size=64, postexec=True)
    )
    await dtm.write(DM_ABSTRACTAUTO, 1)
    words = []
    for _ in range(4):
        # OpenOCD's order for 64-bit block reads: data1 first (no autoexec),
        # then data0, whose read re-runs the command for the next element.
        hi = await dtm.read(DM_DATA1)
        lo = await dtm.read(DM_DATA0)
        await dm.wait_command()
        words.append(lo | (hi << 32))
    await dtm.write(DM_ABSTRACTAUTO, 0)
    await dm.wait_command()
    assert words[:3] == [
        0x1000000000000001,
        0x1000000000000002,
        0xA5A5A5A5A5A51299,
    ], f"autoexec block read: {[hex(w) for w in words]}"
    await dm.write_gpr(dm.S1, saved_s1)
    await dm.write_gpr(dm.S0, saved_s0)

    # ---- Software breakpoint in BRAM code (32-bit ebreak via the mirror) ----
    bp = syms["bp_target"]
    original = await dm.read_mem(bp, 4)
    await dm.write_mem(bp, 4, INSN_EBREAK)
    await dm.set_step(False, ebreak_bits=DCSR_EBREAKM | DCSR_EBREAKS | DCSR_EBREAKU)
    await dm.resume()
    await dm.wait_status(DMSTATUS_ALLHALTED)
    dcsr = await dm.read_dcsr()
    dpc = await dm.read_dpc()
    assert _cause(dcsr) == DCSR_CAUSE_EBREAK and dpc == bp, (
        f"breakpoint: dcsr={dcsr:#x} dpc={dpc:#x}"
    )
    await dm.write_mem(bp, 4, original)
    assert (await dm.read_mem(bp, 4)) == original

    # ---- Single steps: 32-bit, RVC, RVC, ret ---------------------------------
    await dm.set_step(True)
    ra = await dm.read_gpr(1)
    for expected in (bp + 4, bp + 6, bp + 8, ra):
        dpc = await dm.step()
        dcsr = await dm.read_dcsr()
        assert dpc == expected and _cause(dcsr) == DCSR_CAUSE_STEP, (
            f"step: dpc={dpc:#x} expected {expected:#x} dcsr={dcsr:#x}"
        )

    # ---- Single steps: a div into a wfi --------------------------------------
    # The wfi reaches the ROB head while the step's halt holds it there. It
    # runs as a nop while a step is armed, so the halt must save its own PC,
    # and the next step retires it.
    site = syms["step_wfi_site"]
    resume_pc = await dm.read_dpc()
    saved = {n: await dm.read_gpr(n) for n in (10, 11, 12)}
    await dm.write_gpr(11, 1000)
    await dm.write_gpr(12, 7)
    await dm.write_dpc(site)
    for expected in (site + 4, site + 8):
        dpc = await dm.step()
        dcsr = await dm.read_dcsr()
        assert dpc == expected and _cause(dcsr) == DCSR_CAUSE_STEP, (
            f"step over div/wfi: dpc={dpc:#x} expected {expected:#x} dcsr={dcsr:#x}"
        )
    assert (await dm.read_gpr(10)) == 1000 // 7
    for n, value in saved.items():
        await dm.write_gpr(n, value)
    await dm.write_dpc(resume_pc)
    await dm.set_step(False)

    # ---- Halfword c.ebreak breakpoint ----------------------------------------
    rvc = syms["bp_target_rvc"]
    original_half = await dm.read_mem(rvc, 2)
    await dm.write_mem(rvc, 2, INSN_C_EBREAK)
    await dm.resume()
    await dm.wait_status(DMSTATUS_ALLHALTED)
    dcsr = await dm.read_dcsr()
    dpc = await dm.read_dpc()
    assert _cause(dcsr) == DCSR_CAUSE_EBREAK and dpc == rvc, (
        f"c.ebreak: dcsr={dcsr:#x} dpc={dpc:#x}"
    )
    await dm.write_mem(rvc, 2, original_half)
    assert (await dm.read_mem(rvc, 2)) == original_half

    # ---- Phase U: the program observes the debugger's flag write -------------
    await dm.write_mem(syms["flag"], 8, 1)
    await dm.resume()
    await _wait_text(monitor, dut, BANNER_PHASE_U)
    # Retry halts in the M-mode handler until one lands in the U loop, which
    # ecalls every 64 iterations. Vary the wait by a prime stride to avoid
    # repeatedly sampling the same handler phase.
    for _attempt in range(8):
        await ClockCycles(dut.i_clk, 2000 + 97 * _attempt)
        await dm.halt()
        dcsr = await dm.read_dcsr()
        dpc = await dm.read_dpc()
        in_loop = syms["u_loop"] <= dpc < syms["u_loop_end"]
        # The M-mode handler is the asm trap_entry plus the C trap_dispatch it
        # calls. The two are not adjacent in the DDR build, so cover both
        # symbol windows. A halt anywhere on that path is valid and is retried
        # below.
        in_handler = (syms["trap_entry"] <= dpc < syms["trap_entry"] + 0x100) or (
            syms["trap_dispatch"] <= dpc < syms["trap_dispatch"] + 0x200
        )
        prv = dcsr & DCSR_PRV_MASK
        log.info(f"U-phase halt attempt {_attempt}: dcsr={dcsr:#x} dpc={dpc:#x}")
        assert (prv == 0 and in_loop) or (prv == 3 and in_handler), (
            f"U-phase halt: dcsr={dcsr:#x} dpc={dpc:#x}"
        )
        if prv == 0:
            break
        await dm.resume()
    else:
        raise AssertionError("never halted in U-mode")
    log.info(f"U-mode halt: dcsr={dcsr:#x} dpc={dpc:#x}")
    ecalls_before = await dm.read_mem(syms["ecall_count"], 8)
    # Step over an ecall from U: the hart must halt at the trap handler, in M.
    await dm.write_dpc(syms["u_ecall_site"])
    await dm.set_step(True)
    dpc = await dm.step()
    dcsr = await dm.read_dcsr()
    assert (
        dpc == syms["trap_entry"]
        and _cause(dcsr) == DCSR_CAUSE_STEP
        and dcsr & DCSR_PRV_MASK == 3
    ), f"step over ecall: dpc={dpc:#x} dcsr={dcsr:#x}"
    await dm.set_step(False)
    await dm.resume()
    await ClockCycles(dut.i_clk, 2000)
    await dm.halt()
    assert (await dm.read_mem(syms["ecall_count"], 8)) > ecalls_before
    # The handler mrets back to the U loop, so this halt may land in either mode.
    dcsr = await dm.read_dcsr()
    assert dcsr & DCSR_PRV_MASK in (0, 3), f"dcsr {dcsr:#x}"

    # ---- PASS gate: flag = 2, then a halt out of the wfi loop ----------------
    await dm.write_mem(syms["flag"], 8, 2)
    await dm.resume()
    await _wait_text(monitor, dut, BANNER_PASS)
    await ClockCycles(dut.i_clk, 500)
    await dm.halt()
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_HALTREQ and dcsr & DCSR_PRV_MASK == 3, (
        f"wfi halt dcsr={dcsr:#x}"
    )
    log.info(f"halted out of wfi at dpc={await dm.read_dpc():#x}")
    await dm.resume()

    # ---- ndmreset / havereset ------------------------------------------------
    monitor.clear()
    await dm.ndmreset(True)
    await ClockCycles(dut.i_clk, 50)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLUNAVAIL, f"dmstatus during ndmreset {status:#x}"
    await dm.ndmreset(False)
    await _wait_text(monitor, dut, BANNER_START)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLHAVERESET and status & DMSTATUS_ALLRUNNING, (
        f"after ndmreset {status:#x}"
    )
    await dm.ack_havereset()
    assert not (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET
    await dm.halt()
    assert (await dm.read_csr(CSR_MTVEC)) == syms["trap_entry"]
    await dm.resume()
    assert (await dm.dmstatus()) & DMSTATUS_ALLRESUMEACK

    log.info(
        f"DTM sticky-busy retries exercised: {dtm.busy_retries}, final idle={dtm.idle_cycles}"
    )
    assert dtm.busy_retries > 0, (
        "expected the sticky-busy protocol to be exercised at idle=0"
    )
    assert "<<FAIL>>" not in monitor.get_output()


@cocotb.test()
@takes_last_edge
async def test_return_stack_after_older_fault(dut: Any) -> None:
    """A delayed load fault discards an indirect call that has already resolved."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=4)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()

    pc = 0x1E000
    fault_address = 0x0010_0000
    handler = pc + 40
    jump_here = 0x0000_006F  # jal zero, 0

    # Two dependent divisions delay the load; the following call has a ready target.
    def divide(source: int) -> int:
        return (1 << 25) | (21 << 20) | (source << 15) | (5 << 12) | (6 << 7) | 0x33

    words = [
        0x0080_02EF,  # jal t0, +8: leaves pc + 4 at the top of the stack
        jump_here,
        divide(20),
        divide(6),
        load(11, 6, 8),
        (8 << 15) | (1 << 7) | 0x67,  # jalr ra, 0(s0)
        jump_here,
        jump_here,
        addi(7, 7, 1),  # squashed indirect target
        jump_here,
        jump_here,  # trap handler
        jump_here,
    ]
    for n in range(0, len(words), 2):
        await dm.write_mem(pc + n * 4, 8, words[n] | (words[n + 1] << 32), fence=False)
    await dm.fence_i()
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_gpr(20, fault_address * 9)
    await dm.write_gpr(21, 3)
    await dm.write_gpr(8, pc + 32)
    await dm.write_gpr(1, 0x987)
    await dm.write_gpr(7, 40)
    await dm.write_dpc(pc)

    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    front = cpu.if_stage_inst
    clock = cpu_clock(dut)

    async def check_squash() -> None:
        recovery = cpu.early_misprediction_recovery_inst
        early_admitted = None
        before_call = None
        for _ in range(60000):
            await RisingEdge(clock)
            await ReadOnly()
            if (
                int(recovery.i_is_jalr_issue.value)
                and int(recovery.i_branch_target_resolved.value) == pc + 32
            ):
                early_admitted = bool(int(recovery.jalr_admitted.value))
            if (
                int(cpu.early_mispredict_active.value)
                and int(cpu.early_mispredict_pc.value) == pc + 20
            ):
                before_call = (
                    int(cpu.restored_ras_tos.value),
                    int(cpu.restored_ras_valid_count.value),
                    int(cpu.restored_ras_top.value),
                )
            if int(cpu.trap_taken.value) and int(cpu.rob_trap_pc.value) == pc + 16:
                break
        else:
            raise AssertionError("the load did not trap")
        # The trap raises the registered full flush, then the existing RAS input
        # register delivers its restore to the stack on the following edge.
        await ClockCycles(clock, 3)
        await ReadOnly()
        after = (
            int(front.ras_tos.value),
            int(front.ras_valid_count.value),
            int(front.ras_top.value),
        )
        assert early_admitted is not None, "the younger indirect call did not issue"
        assert (before_call is not None) == early_admitted
        assert after[1] and after[2] == pc + 4, after
        if before_call is not None:
            assert after == before_call
        cocotb.log.info(
            "Return stack before the early call %s, after the fault %s",
            before_call,
            after,
        )

    observer = cocotb.start_soon(check_squash())
    await dm.resume()
    await observer
    await dm.halt()
    assert await dm.read_dpc() == handler
    assert await dm.read_csr(CSR_MEPC) == pc + 16
    assert await dm.read_csr(0x342) == 5  # mcause, load access fault
    assert await dm.read_csr(0x343) == fault_address  # mtval
    assert await dm.read_gpr(6) == fault_address
    assert await dm.read_gpr(1) == 0x987
    assert await dm.read_gpr(7) == 40
