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
"""Exercise abstract commands and program-buffer execution through JTAG."""

import os
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.debug.jtag_dtm import (
    CMDERR_EXCEPTION,
    CSR_DCSR,
    CSR_DDATA,
    CSR_DPC,
    CSR_DSCRATCH0,
    CSR_DSCRATCH1,
    CSR_MEPC,
    CSR_MSTATUS,
    CSR_MTVEC,
    DCSR_CAUSE_EBREAK,
    DM_ABSTRACTAUTO,
    DM_DATA0,
    DM_DATA1,
    DM_HARTINFO,
    DM_PROGBUF0,
    DMSTATUS_IMPEBREAK,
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
from cocotb_tests.debug.test_debug import DDR_SCRATCH_ADDR, _cause, _reset
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    cpu_clock,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)
from encoders.instruction_encode import (
    enc_b,
    enc_csrrc,
    enc_csrrci,
    enc_csrrs,
    enc_csrrsi,
    enc_csrrw,
    enc_csrrwi,
    enc_r,
)

PROGBUF_PC = 0x17C14
PROGBUF_END = PROGBUF_PC + 8 * 4
INSN_WFI = 0x10500073
MTIMECMP_ADDR = 0x4000_0018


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
async def test_autoexec_program_word(dut: Any) -> None:
    """Run the new instruction on a write, repeat on a read, stop on error."""
    dm = await _halted_debugger(dut)
    dtm = dm.dtm
    await dm.write_gpr(5, 0)
    await dm.exec_progbuf([addi(5, 5, 1), addi(5, 5, 0)])
    await dtm.write(DM_ABSTRACTAUTO, 1 << 16)
    # Word 1 changes without executing. Accesses to word 0 must now
    # execute both new instructions exactly once each.
    await dtm.write(DM_PROGBUF0 + 1, addi(5, 5, 2))
    replacement = addi(5, 5, 5)
    await dtm.write(DM_PROGBUF0, replacement)
    assert await dm.wait_command() == 0
    assert await dtm.read(DM_PROGBUF0) == replacement
    assert await dm.wait_command() == 0

    await dtm.write(DM_PROGBUF0, 0)  # Illegal compressed instruction.
    assert await dm.wait_command() == CMDERR_EXCEPTION
    await dtm.write(DM_PROGBUF0, addi(5, 5, 32))
    assert await dm.wait_command() == CMDERR_EXCEPTION
    await dtm.write(DM_ABSTRACTAUTO, 0)
    await dm.clear_cmderr()
    assert await dm.read_gpr(5) == 1 + 2 * (5 + 2)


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
            pcs = [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_END]
            assert pcs == expected, (ending, write, pcs)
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
        assert [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_END] == [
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
async def test_progbuf_wfi_no_pending_irq(dut: Any) -> None:
    """Retire WFI and the next instruction in Debug Mode with no wake interrupt."""
    dm = await _halted_debugger(dut)
    await dm.write_mem(MTIMECMP_ADDR, 8, (1 << 64) - 1, fence=False)
    await dm.set_step(False)
    await dm.write_gpr(5, 41)
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)

    async def check_wake_inputs() -> None:
        while True:
            await RisingEdge(clock)
            assert not int(cpu.interrupt_pending.value), "interrupt pending during WFI"
            assert not int(cpu.step_armed_q.value), "single step can wake WFI"

    runs: list[list[tuple[int, int]]] = []
    trace = cocotb.start_soon(_trace_commands(dut, runs))
    wake_inputs = cocotb.start_soon(check_wake_inputs())
    try:
        await dm.exec_progbuf([INSN_WFI, addi(5, 5, 1)])
    finally:
        trace.cancel()
        wake_inputs.cancel()
    assert len(runs) == 1
    assert [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_END] == [
        PROGBUF_PC,
        PROGBUF_PC + 4,
    ]
    assert await dm.is_halted() and await dm.read_gpr(5) == 42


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
    await dm.write_mem(MTIMECMP_ADDR, 8, 0, fence=False)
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
        await dm.exec_progbuf([INSN_WFI, 0x02829293, load(6, 7, 8)])
        assert len(runs) == 1 and all(pc != handler for pc, _ in runs[0])
        assert [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_END] == [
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
        ready = soc.bus_slave.o_local_resp_ready
        assert int(ready.value)
        try:
            ready.value = Force(0)
            for _ in range(256):
                await RisingEdge(dut.i_clk)
                assert fifo_response() and int(soc.local_write.value) == write
                assert not int(ready.value)
                assert int(module.cmd_busy.value), (
                    "idle during a stalled device response"
                )
            await FallingEdge(dut.i_clk)
        finally:
            ready.value = Release()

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
        try:
            await dm.exec_progbuf(program)
            assert delay.done() and len(runs) == 1
        finally:
            delay.cancel()
            trace.cancel()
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


@cocotb.test()
@takes_last_edge
async def test_progbuf_data_masks(dut: Any) -> None:
    """Modify both halves of ddata directly after a 32-bit GPR transfer."""
    dm = await _halted_debugger(dut)
    dtm = dm.dtm
    source = 0xDEAD_BEEF_AA55_C366
    high = 0x55AA_33CC
    set_mask = 0x8909_00A1_0101_0100
    clear_mask = 0x4410_2004_1001_0200
    replacement = 0x7654_3210_89AB_CDEF
    for reg, value in ((5, source), (6, set_mask), (7, clear_mask), (11, replacement)):
        await dm.write_gpr(reg, value)

    # Only the synthetic transfer is narrow. The first instruction must
    # see data1 intact and use all of x6 even though rd aliases rs1.
    await dtm.write(DM_DATA1, high)
    await dm.write_progbuf(
        [
            enc_csrrs(6, CSR_DDATA, 6),
            enc_csrrc(7, CSR_DDATA, 7),
            enc_csrrsi(8, CSR_DDATA, 0x11),
            enc_csrrci(9, CSR_DDATA, 4),
            csrr(10, CSR_DDATA),
            INSN_EBREAK,
        ]
    )
    await dm.command(
        dm.access_register(GPR_REGNO_BASE + 5, write=False, size=32, postexec=True)
    )
    first = (high << 32) | (source & 0xFFFF_FFFF)
    second = first | set_mask
    third = second & ~clear_mask
    fourth = third | 0x11
    result = fourth & ~4
    # Abstract GPR reads also use data0 and data1. Observe the words
    # through DMI and perform both swaps before issuing any such reads.
    assert await dtm.read(DM_DATA0) == result & 0xFFFF_FFFF
    assert await dtm.read(DM_DATA1) == result >> 32
    await dm.exec_progbuf(
        [
            enc_csrrw(11, CSR_DDATA, 11),
            enc_csrrwi(12, CSR_DDATA, 0x12),
            csrr(13, CSR_DDATA),
        ]
    )
    assert await dtm.read(DM_DATA0) == 0x12
    assert await dtm.read(DM_DATA1) == 0
    expected = (source, first, second, third, fourth, result, result, replacement, 0x12)
    for reg, want in enumerate(expected, 5):
        got = await dm.read_gpr(reg)
        assert got == want, (reg, hex(got), hex(want))
