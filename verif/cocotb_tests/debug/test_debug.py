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
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.debug.jtag_dtm import (
    ABSTRACTCS_BUSY,
    ABSTRACTCS_CMDERR_MASK,
    CMDERR_EXCEPTION,
    CMDERR_NONE,
    CMDERR_NOT_SUPPORTED,
    CSR_DPC,
    CSR_DSCRATCH0,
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
    DCSR_STEP,
    DM_ABSTRACTAUTO,
    DM_COMMAND,
    DM_DATA0,
    DM_DATA1,
    DM_DMCONTROL,
    DM_HARTINFO,
    DM_PROGBUF0,
    DM_SBCS,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_HARTSELHI_MASK,
    DMCONTROL_HARTSELLO_MASK,
    DMCONTROL_HASEL,
    DMCONTROL_NDMRESET,
    DMCONTROL_RESUMEREQ,
    DMI_OP_NOP,
    DMI_OP_WRITE,
    DMI_STATUS_OK,
    DMSTATUS_ALLHALTED,
    DMSTATUS_ALLHAVERESET,
    DMSTATUS_ALLRESUMEACK,
    DMSTATUS_ALLRUNNING,
    DMSTATUS_ALLUNAVAIL,
    DMSTATUS_AUTHENTICATED,
    DMSTATUS_IMPEBREAK,
    FROST_IDCODE,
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
from cocotb_tests.sim_assertions import simulation_assertions_enabled
from config import RVY, RVY_HYBRID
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
    wait_for_uart_text,
)
from cocotb_tests.tomasulo.dispatch.dispatch_interface import (
    pack_instr_t,
    unpack_rob_alloc_req,
)

BANNER_START = "debug_target: start"
BANNER_PHASE_U = "debug_target: phase U"
BANNER_PASS = "debug_target: <<PASS>>"
MTIME_LO_ADDR = 0x4000_0010
# Scratch address far from the program image in both memory configurations.
# The DDR build places the whole program at 0x8000_0000 and up, so a scratch
# address near the image would corrupt it.
DDR_SCRATCH_ADDR = 0x8010_0000
TRIGGER_CSR_FIRST = 0x7A0
CSR_MEDELEG = 0x302
CSR_MIDELEG = 0x303
CSR_MIE = 0x304
CSR_MIP = 0x344
CSR_STVEC = 0x105
CSR_MCAUSE = 0x342
CSR_MTVAL = 0x343
CSR_SEPC = 0x141
CSR_SCAUSE = 0x142
CSR_STVAL = 0x143


def _expected_misa() -> int:
    """Return the ISA register value selected by the simulation build.

    RV64 IMAFD + B + S + U, V (bit 21) when the build advertises it, X
    (bit 23) with the profiling counters, and Y (bit 24) with RVY. Purecap
    excludes Zcd and clears C (bit 2). Zyhybrid retains the RV64C table.
    """
    return (
        0x8000_0000_0014_112B
        | (int(not RVY or RVY_HYBRID) << 2)
        | (int(os.environ.get("FROST_EXPECT_MISA_V", "0")) << 21)
        | (int(os.environ.get("FROST_EXPECT_MISA_X", "0")) << 23)
        | (int(RVY) << 24)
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


async def _watch_park(dut: Any, monitor: UartMonitor, pc: int) -> bool:
    """Observe a waiting WFI at the post-PASS halt request and again after DRET."""
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    while not monitor.contains(BANNER_PASS):
        await ClockCycles(clock, 32)

    def waiting() -> bool:
        return (
            bool(cpu.head_valid.value)
            and bool(cpu.rob_head_is_wfi.value)
            and int(cpu.rob_trap_pc.value) == pc
            and not int(cpu.rob_commit_valid_raw.value)
            and not int(cpu.interrupt_pending.value)
        )

    # Require a sustained wait right up to HALTREQ. A single cycle at the
    # head could be a WFI about to retire normally.
    cycles = 0
    while True:
        await FallingEdge(clock)
        if int(cpu.i_dbg_haltreq.value):
            break
        cycles = cycles + 1 if waiting() else 0
    if cycles < 2:
        return False
    await RisingEdge(cpu.csr_debug_mode)
    await FallingEdge(cpu.csr_debug_mode)
    cycles = 0
    while not int(cpu.i_rst.value):
        await FallingEdge(clock)
        cycles = cycles + 1 if waiting() else 0
        if cycles >= 2:
            return True
    return False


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


async def _halt_waiting_wfi(dut: Any, dm: DebugModule, pc: int) -> None:
    """Hold haltreq across entry and check that WFI completes exactly once."""
    clock = cpu_clock(dut)
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    pins = dut.cpu_and_memory_subsystem.soc.u_debug_module
    for _ in range(8):
        await FallingEdge(clock)
        assert int(cpu.wfi_resume_seed.value) and int(cpu.rob_trap_pc.value) == pc
        assert not int(cpu.interrupt_pending.value) and not int(
            cpu.csr_debug_mode.value
        )
        assert not int(cpu.dbg_commit_valid.value)

    async def observe() -> int:
        held = entries = 0
        was_halted = False
        for _ in range(4000):
            await FallingEdge(clock)
            halted = bool(int(cpu.csr_debug_mode.value))
            if not held:
                assert not halted and int(cpu.rob_trap_pc.value) == pc
                assert not int(cpu.interrupt_pending.value)
            entries += int(halted and not was_halted)
            was_halted = halted
            if entries:
                assert halted and int(pins.i_parked.value), "hart left park"
            if int(cpu.i_dbg_haltreq.value):
                held += 1
            elif held:
                assert entries == 1
                return held
        raise AssertionError("haltreq did not rise and fall")

    watcher = cocotb.start_soon(observe())
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
    # The two scans per write account for most of the requested interval.
    await ClockCycles(clock, 200)
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    held = await watcher
    assert held >= 900, f"haltreq lasted only {held} cycles"
    dcsr = await dm.read_dcsr()
    dpc = await dm.read_dpc()
    cocotb.log.info(
        "WFI pc=%#x held=%d entries=1 dpc=%#x dcsr=%#x", pc, held, dpc, dcsr
    )
    assert dpc == pc + 4 and _cause(dcsr) == DCSR_CAUSE_HALTREQ
    assert dcsr & DCSR_PRV_MASK == 3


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
        "park_forever",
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
    data_count = 11 if RVY else 2  # RVY: data2 to data10 move capabilities.
    assert (cs >> 24) & 0x1F == 8 and cs & 0xF == data_count, f"abstractcs {cs:#x}"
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
        # RVY: a 128-bit access moves the whole capability.
        expect=CMDERR_NONE if RVY else CMDERR_NOT_SUPPORTED,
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

    if not RVY or RVY_HYBRID:  # The purecap-only build has no pointer masking.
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
    park = syms["park_forever"]
    watch = cocotb.start_soon(_watch_park(dut, monitor, park))
    await dm.write_mem(syms["flag"], 8, 2)
    await dm.resume()
    await _wait_text(monitor, dut, BANNER_PASS)
    await ClockCycles(dut.i_clk, 500)
    await _halt_waiting_wfi(dut, dm, park)
    await dm.resume()
    assert watch.done() and watch.result(), (
        "expected waiting WFI at halt and after resume"
    )

    # ---- ndmreset / havereset ------------------------------------------------
    # Keep any failure emitted after PASS, but require a fresh start banner.
    reset_offset = len(monitor.get_output())
    await dm.ndmreset(True)
    await ClockCycles(dut.i_clk, 50)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLUNAVAIL, f"dmstatus during ndmreset {status:#x}"
    await dm.ndmreset(False)
    await wait_for_uart_text(dut, monitor, BANNER_START, 400000, reset_offset)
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


async def _halt_for_trigger_probe(dut: Any) -> DebugModule:
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=4)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()
    return dm


@cocotb.test()
@takes_last_edge
async def test_absent_trigger_abstract_access(dut: Any) -> None:
    """Each absent trigger CSR rejects an abstract 64-bit register transfer."""
    dm = await _halt_for_trigger_probe(dut)
    for csr in range(TRIGGER_CSR_FIRST, TRIGGER_CSR_FIRST + 5):
        await dm.command(
            dm.access_register(csr, write=False), expect=CMDERR_NOT_SUPPORTED
        )
        await dm.clear_cmderr()


@cocotb.test()
@takes_last_edge
async def test_absent_trigger_program_buffer(dut: Any) -> None:
    """The illegal CSR read ends the buffer and leaves the halted hart intact."""
    dm = await _halt_for_trigger_probe(dut)
    trap_csrs = (CSR_MEPC, CSR_MCAUSE, CSR_MTVAL, CSR_SEPC, CSR_SCAUSE, CSR_STVAL)
    for csr, seed in zip(trap_csrs, (0x100, 5, 0x180, 0x200, 13, 0x280), strict=True):
        await dm.write_csr(csr, seed)
    saved_trap = [await dm.read_csr(csr) for csr in trap_csrs]
    dpc = await dm.read_dpc()
    dcsr = await dm.read_dcsr()
    await dm.write_gpr(6, 0x5A5A)
    await dm.write_gpr(7, 0x23)

    marker = addi(7, 7, 1)
    await dm.exec_progbuf([csrr(6, TRIGGER_CSR_FIRST), marker], expect=CMDERR_EXCEPTION)
    assert await dm.is_halted(), "program-buffer exception released the hart"
    await dm.clear_cmderr()
    assert (await dm.read_gpr(6), await dm.read_gpr(7)) == (0x5A5A, 0x23)
    assert (await dm.read_dpc(), await dm.read_dcsr()) == (dpc, dcsr)
    for csr, expected in zip(trap_csrs, saved_trap, strict=True):
        actual = await dm.read_csr(csr)
        assert actual == expected, (
            f"CSR {csr:#x}: got {actual:#x}, expected {expected:#x}"
        )

    await dm.exec_progbuf([marker])
    assert await dm.read_gpr(7) == 0x24
    pc = 0x1E000
    await dm.write_mem(pc, 8, marker | (INSN_EBREAK << 32))
    await dm.write_dpc(pc)
    await dm.set_step(False)
    await dm.resume(wait_halted=True)
    assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_EBREAK
    assert (await dm.read_dpc(), await dm.read_gpr(7)) == (pc + 4, 0x25)


async def _check_branch_fallthrough_recovery(
    dut: Any, *, breakpoint_only: bool
) -> None:
    """Observe actual two-wide allocations, retirement, trap precision and debugger stops."""
    dm = await (_park(dut) if breakpoint_only else _halt_for_trigger_probe(dut))
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    data = 0x1F000
    handler = 0x1E800
    await dm.write_mem(handler, 4, INSN_EBREAK)
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_gpr(10, data)
    await dm.write_gpr(11, 0x35)

    async def observe(pc: int, successor: int) -> tuple[bool, bool, list[int]]:
        allocated = paired = predicted_taken = False
        retired: list[int] = []
        running = False
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            running |= not int(cpu.csr_debug_mode.value)
            if not running:
                continue
            first = unpack_rob_alloc_req(int(cpu.rob_alloc_req.value))
            if first["alloc_valid"] and first["pc"] == pc:
                assert not allocated, f"second allocation of {pc:#x}"
                allocated = True
                second = unpack_rob_alloc_req(int(cpu.rob_alloc_req_2.value))
                assert first["is_branch"] and not first["is_jal"]
                predicted_taken = bool(first["predicted_taken"])
                if second["alloc_valid"]:
                    assert not first["predicted_taken"] and not second["is_branch"]
                    assert second["pc"] == successor
                    paired = True
            if int(cpu.dbg_rob_commit_reg_valid.value):
                retired.append(int(cpu.dbg_rob_commit_reg_pc.value))
            if int(cpu.dbg_rob_commit_2_reg_valid.value):
                retired.append(int(cpu.dbg_rob_commit_2_reg_pc.value))
            if int(cpu.csr_debug_mode.value):
                return paired, predicted_taken, retired
        raise AssertionError(f"no debug re-entry at {pc:#x}")

    async def run_branch(pc: int, successor: int, kind: str, taken: bool) -> bool:
        """Run the branch once, check its effects and return whether it paired."""
        await dm.write_mem(data, 8, 0x42, fence=False)
        await dm.write_gpr(8, 0 if taken else 1)
        await dm.write_gpr(9, 0x10)
        # Clear x12 so that its check below sees only this run's target ADDI.
        await dm.write_gpr(12, 0)
        await dm.write_dpc(pc)
        trap_before = await dm.read_csr(CSR_MEPC)
        observer = cocotb.start_soon(observe(pc, successor))
        await dm.resume(wait_halted=True)
        paired, predicted_taken, retired = await observer
        trap = kind == "trap" and not taken
        breakpoint = kind == "breakpoint" and not taken
        executed = not (trap or breakpoint or taken or kind == "step")
        assert retired.count(pc) == 1 and retired.count(successor) == int(executed), (
            kind,
            taken,
            retired,
        )
        value = {"alu": 0x11, "load": 0x42}.get(kind, 0x10) if executed else 0x10
        assert await dm.read_gpr(9) == value
        assert await dm.read_mem(data, 8) == (
            0x35 if executed and kind == "store" else 0x42
        )
        if kind == "step":
            assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_STEP
            assert await dm.read_dpc() == (pc + 8 if taken else successor)
        else:
            assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_EBREAK
            if trap:
                assert await dm.read_dpc() == handler
                assert await dm.read_csr(CSR_MCAUSE) == 2
            elif breakpoint:
                assert await dm.read_dpc() == successor, (
                    f"C.EBREAK at {successor:#x} failed to enter Debug Mode"
                )
                assert await dm.read_gpr(12) == 0
            else:
                assert await dm.read_dpc() == pc + 12
                assert await dm.read_gpr(12) == value + 1
        assert await dm.read_csr(CSR_MEPC) == (successor if trap else trap_before)
        assert paired or predicted_taken, f"missing predicted-NT pair at {pc:#x}"
        return paired

    # BEQ x8, zero, +8 or C.BEQZ x8, +8. Fill to the common target with
    # C.NOPs. A dependent read there checks the restored mapping on a miss.
    cases: tuple[tuple[str, int, int, int], ...] = (
        ("alu", 2, 0x0485, 2),  # C.ADDI x9, 1
        ("load", 4, 0x6104, 2),  # C.LD x9, 0(x10)
        ("store", 2, store(11, 10, 8), 4),
        ("alu", 4, addi(9, 9, 1), 4),
        ("trap", 4, 0, 2),  # C.UNIMP
        ("step", 4, store(11, 10, 8), 4),
    )
    if breakpoint_only:
        cases = (("breakpoint", 4, INSN_C_EBREAK, 2),)
    for index, (kind, length, partner, width) in enumerate(cases):
        pc = 0x1E100 + 16 * index
        successor = pc + length
        branch = 0xC401 if length == 2 else 0x0004_0463
        pair = branch | (partner << (8 * length))
        for offset in range(length + width, 8, 2):
            pair |= 1 << (offset * 8)
        await dm.write_mem(pc, 8, pair, fence=False)
        await dm.write_mem(pc + 8, 8, addi(12, 9, 1) | (INSN_EBREAK << 32))
        await dm.set_step(kind == "step")

        # Predictor memories can start randomized. Bimodal counters and tagged
        # entries have a lookup copy that fetch reads and a training copy that
        # commit reads, and both copies take every write. Three fall-throughs
        # leave both bimodal copies strongly not taken from any start. A tagged
        # entry can predict taken even then. A commit writes the training
        # copy's entry over the provider. If that entry holds this branch, its
        # counter steps toward the outcome, so once it predicts taken, more
        # taken runs keep it there. Otherwise the write removes a match that
        # only the lookup copy held. So after a taken run that does not pair,
        # train with fall-throughs before the next one. A branch predicted not
        # taken must always dispatch paired.
        for _ in range(6):
            for fall_throughs in range(1, 13):
                paired = await run_branch(pc, successor, kind, taken=False)
                if paired and fall_throughs >= 3:
                    break
            else:
                raise AssertionError(f"no paired fall-through at {pc:#x}")
            if await run_branch(pc, successor, kind, taken=True):
                break
        else:
            raise AssertionError(f"no paired taken run at {pc:#x}")


@cocotb.test()
@takes_last_edge
async def test_branch_fallthrough_recovery(dut: Any) -> None:
    """Check branch pairs with arithmetic, load, store, trap and single step."""
    await _check_branch_fallthrough_recovery(dut, breakpoint_only=False)


@cocotb.test()
@takes_last_edge
async def test_paired_compressed_breakpoint(dut: Any) -> None:
    """Take the breakpoint on fall-through and discard it on a taken branch."""
    await _check_branch_fallthrough_recovery(dut, breakpoint_only=True)


@cocotb.test()
@takes_last_edge
async def test_absent_trigger_step(dut: Any) -> None:
    """Step to the probe, then take its illegal-instruction trap before halting."""
    dm = await _halt_for_trigger_probe(dut)
    pc = 0x1E000
    probe_pc = pc + 8
    handler = pc + 16
    probe = csrr(6, TRIGGER_CSR_FIRST)
    marker = addi(7, 7, 1)
    await dm.write_mem(pc, 8, 0x0080_006F | (marker << 32))  # jal zero, +8
    await dm.write_mem(probe_pc, 8, probe | (marker << 32))
    await dm.write_mem(handler, 8, marker | (INSN_EBREAK << 32))
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_gpr(6, 0x5A5A)
    await dm.write_gpr(7, 0x23)
    await dm.write_dpc(pc)
    await dm.set_step(True)
    trap_csrs = (CSR_MCAUSE, CSR_MEPC, CSR_MTVAL)
    saved_trap = [await dm.read_csr(csr) for csr in trap_csrs]

    assert await dm.step() == probe_pc
    assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_STEP
    assert [await dm.read_csr(csr) for csr in trap_csrs] == saved_trap
    assert await dm.read_gpr(7) == 0x23

    dpc = await dm.step()
    dcsr = await dm.read_dcsr()
    trap = [await dm.read_csr(csr) for csr in trap_csrs]
    assert (dpc, _cause(dcsr), dcsr & DCSR_PRV_MASK, trap) == (
        handler,
        DCSR_CAUSE_STEP,
        3,
        [2, probe_pc, probe],
    ), f"dpc={dpc:#x}, dcsr={dcsr:#x}, mcause/mepc/mtval={tuple(map(hex, trap))}"
    assert (await dm.read_gpr(6), await dm.read_gpr(7)) == (0x5A5A, 0x23)

    assert await dm.step() == handler + 4
    assert await dm.read_gpr(7) == 0x24


@cocotb.test()
@takes_last_edge
async def test_absent_trigger_probe_order(dut: Any) -> None:
    """A probe waits for an older store, and a wrong-path probe is discarded."""
    dm = await _halt_for_trigger_probe(dut)
    pc = 0x1E000
    handler = pc + 0x40
    marker_addr = pc + 0x200
    data = 0x1234_5678_9ABC_DEF0
    probe = csrr(6, TRIGGER_CSR_FIRST)
    probe_pc = pc + 4
    branch_pc = pc + 20

    def divu(source: int) -> int:
        return pack_instr_t(1, 21, source, 5, 19, 0x33)

    program = [
        store(6, 5, 8),  # Cold cached DDR store, followed by the illegal read.
        probe,
        store(6, 8, 8),
        divu(20),
        divu(19),
        (22 << 20) | (19 << 15) | 0x463,  # beq x19, x22, +8
        probe,
        addi(9, 9, 1),  # Branch target.
        INSN_EBREAK,
        0x0000_0013,  # nop
    ]
    trap_program = [
        load(10, 5, 8),
        load(11, 8, 8),
        addi(7, 7, 1),  # Count handler entries.
        csrr(12, CSR_MEPC),
        addi(12, 12, 4),
        csrw(CSR_MEPC, 12),
        0x3020_0073,  # mret
        0x0000_0013,  # nop
    ]
    for address, words in ((pc, program), (handler, trap_program)):
        for n in range(0, len(words), 2):
            await dm.write_mem(
                address + n * 4, 8, words[n] | (words[n + 1] << 32), fence=False
            )
    await dm.fence_i()
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_mem(marker_addr, 8, 0)
    dividend = 0x6000_0000_0000_0000
    for reg, value in (
        (5, DDR_SCRATCH_ADDR),
        (6, data),
        (7, 0),
        (8, marker_addr),
        (9, 0),
        (20, dividend),
        (21, 3),
        (22, dividend // 9),
    ):
        await dm.write_gpr(reg, value)
    await dm.write_dpc(pc)
    await dm.set_step(False)

    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst

    async def observe_precision() -> None:
        wait_cycles = 0
        taken = False
        wrong_path_allocated = False
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(cpu.trap_pc_internal.value) == probe_pc:
                if int(cpu.trap_drain_wait.value) and not int(
                    cpu.sq_committed_empty.value
                ):
                    wait_cycles += 1
                if int(cpu.trap_save_m.value):
                    taken = True
            for signal in (cpu.rob_alloc_req, cpu.rob_alloc_req_2):
                req = unpack_rob_alloc_req(int(signal.value))
                wrong_path_allocated |= bool(
                    req["alloc_valid"] and req["pc"] == branch_pc + 4
                )
            if (
                int(cpu.early_mispredict_active.value)
                and int(cpu.early_mispredict_pc.value) == branch_pc
            ):
                assert taken and wait_cycles > 0, (
                    f"probe trap={taken}, store-drain wait={wait_cycles}"
                )
                assert wrong_path_allocated, (
                    "the wrong-path probe did not reach allocation"
                )
                return
        raise AssertionError("the branch did not squash the probe")

    observer = cocotb.start_soon(observe_precision())
    await dm.resume(wait_halted=True)
    await observer
    assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_EBREAK
    assert await dm.read_dpc() == pc + 32
    assert await dm.read_csr(CSR_MCAUSE) == 2
    assert await dm.read_csr(CSR_MEPC) == probe_pc + 4  # Handler advanced mepc.
    assert await dm.read_csr(CSR_MTVAL) == probe
    assert (await dm.read_gpr(7), await dm.read_gpr(9)) == (1, 1)
    assert (await dm.read_gpr(10), await dm.read_gpr(11)) == (data, 0)
    assert await dm.read_mem(marker_addr, 8) == data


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


PARK = 0x17C00
DRET = PARK + 0x38
CODE = 0x1E000
MPRV = 1 << 17
C_ADDI = 0x0285  # c.addi t0, 1
JUMP_HERE = 0x0000_006F
DRET_INSN = 0x7B20_0073
JR_T1 = 0x0003_0067  # jalr zero, 0(t1)


async def _start_debug(dut: Any) -> DebugModule:
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    return DebugModule(Dtm(jtag, idle_cycles=6))


async def _park(dut: Any) -> DebugModule:
    dm = await _start_debug(dut)
    await dm.activate()
    await dm.halt()
    pins = dut.cpu_and_memory_subsystem.soc.u_debug_module
    assert int(pins.i_parked.value) and int(pins.slice_clean.value)
    return dm


def _retired(cpu: Any) -> list[int]:
    pcs = []
    if int(cpu.dbg_commit_valid.value):
        pcs.append(int(cpu.dbg_commit_pc.value))
    if int(cpu.dbg_commit_2_valid.value):
        pcs.append(int(cpu.dbg_commit_2_pc.value))
    return pcs


async def _resume_to_halt(dut: Any, dm: DebugModule, prv: int) -> list[int]:
    """Sample ack before re-entry even if both bits are high by the first DMI poll."""
    pins = dut.cpu_and_memory_subsystem.soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst

    async def observe() -> list[int]:
        pcs = []
        ack = bool(int(pins.dmstatus.value) & DMSTATUS_ALLRESUMEACK)
        ack_cycle = -1
        acks = returns = 0
        running = False
        for cycle in range(4000):
            await FallingEdge(cpu_clock(dut))
            status = int(pins.dmstatus.value)
            new_ack = bool(status & DMSTATUS_ALLRESUMEACK)
            if new_ack and not ack:
                assert status & DMSTATUS_ALLRUNNING
                ack_cycle = cycle
                acks += 1
            ack = new_ack
            if int(cpu.dret_taken.value):
                assert bool(int(cpu.csr_mstatus.value) & MPRV) == (prv != 3)
                returns += 1
            commits = _retired(cpu)
            assert DRET + 4 not in commits
            assert not (
                int(cpu.trap_taken.value) and int(cpu.rob_trap_pc.value) == DRET + 4
            )
            if status & DMSTATUS_ALLRUNNING:
                running = True
                assert int(cpu.csr_priv.value) == prv
                assert not int(cpu.csr_mstatus.value) & MPRV
                pcs.extend(commits)
            elif running and status & DMSTATUS_ALLHALTED:
                assert ack and acks == returns == 1 and ack_cycle < cycle
                cocotb.log.info(
                    "DRET prv=%d ack@%d halted@%d retired=%s",
                    prv,
                    ack_cycle,
                    cycle,
                    [hex(pc) for pc in pcs],
                )
                return pcs
        raise AssertionError("no running to halted transition")

    watcher = cocotb.start_soon(observe())
    await dm.resume(wait_halted=True)
    return await watcher


@cocotb.test()
@takes_last_edge
async def test_resume_rewritten_pc_and_privilege(dut: Any) -> None:
    """Return below M to a halfword boundary and break after the first instruction."""
    dm = await _park(dut)
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    await dm.write_mem(CODE, 8, INSN_C_EBREAK | (C_ADDI << 16) | (INSN_C_EBREAK << 32))
    for prv in (1, 0):
        await dm.write_gpr(5, 40)
        await dm.write_dpc(CODE + 2)
        await dm.write_dcsr(DCSR_EBREAKS | DCSR_EBREAKU | prv)
        await dm.write_csr(CSR_MSTATUS, MPRV)
        assert int(cpu.csr_mstatus.value) & MPRV
        assert await dm.read_dpc() == CODE + 2
        assert (await dm.read_dcsr()) & DCSR_PRV_MASK == prv
        assert await _resume_to_halt(dut, dm, prv) == [CODE + 2]
        assert await dm.read_gpr(5) == 41
        assert await dm.read_dpc() == CODE + 4
        dcsr = await dm.read_dcsr()
        assert _cause(dcsr) == DCSR_CAUSE_EBREAK and dcsr & DCSR_PRV_MASK == prv
        assert not (await dm.read_csr(CSR_MSTATUS)) & MPRV


@cocotb.test()
@takes_last_edge
async def test_step_ebreak_by_privilege(dut: Any) -> None:
    """Select EBREAK entry by the issuing privilege, even when stepping.

    Delegate breakpoint to S. With the matching dcsr bit clear, step
    must stop before the first instruction of the trap handler. With it
    set, EBREAK takes precedence over step and saves the breakpoint PC.
    """
    dm = await _park(dut)
    machine, supervisor = CODE + 16, CODE + 32
    await dm.write_mem(CODE, 8, INSN_EBREAK | (INSN_C_EBREAK << 32))
    for handler in (machine, supervisor):
        await dm.write_mem(handler, 8, addi(7, 7, 1) | (INSN_EBREAK << 32))
    await dm.write_gpr(7, 0x23)
    await dm.write_csr(CSR_MTVEC, machine | 1)
    await dm.write_csr(CSR_STVEC, supervisor | 1)
    await dm.write_csr(CSR_MEDELEG, 1 << 3)
    m_trap = (CSR_MCAUSE, CSR_MEPC, CSR_MTVAL)
    s_trap = (CSR_SCAUSE, CSR_SEPC, CSR_STVAL)
    all_bits = DCSR_EBREAKM | DCSR_EBREAKS | DCSR_EBREAKU
    for prv, bit in ((0, DCSR_EBREAKU), (1, DCSR_EBREAKS), (3, DCSR_EBREAKM)):
        pc = CODE + (4 if prv == 1 else 0)
        bank = m_trap if prv == 3 else s_trap
        for enabled in (True, False):
            await dm.write_csr(CSR_MSTATUS, MPRV | 0xA)  # MIE and SIE
            await dm.write_csr(bank[0], 2)
            await dm.write_dpc(pc)
            await dm.write_dcsr(DCSR_STEP | prv | (bit if enabled else all_bits ^ bit))
            dpc = await dm.step()
            dcsr = await dm.read_dcsr()
            status = await dm.read_csr(CSR_MSTATUS)
            case = (prv, enabled, hex(dpc), hex(dcsr), hex(status))
            assert dcsr & DCSR_STEP, case
            # DRET clears MPRV only for a return below M. Neither the
            # breakpoint nor the subsequent debug entry should clear it.
            assert bool(status & MPRV) == (prv == 3), case
            if enabled:
                assert dpc == pc and _cause(dcsr) == DCSR_CAUSE_EBREAK, case
                assert dcsr & DCSR_PRV_MASK == prv, case
                assert await dm.read_csr(bank[0]) == 2, case
                assert status & 0x1AA == 0xA, case
            else:
                assert dpc == (machine if prv == 3 else supervisor), case
                assert _cause(dcsr) == DCSR_CAUSE_STEP, case
                assert dcsr & DCSR_PRV_MASK == (3 if prv == 3 else 1), case
                assert [await dm.read_csr(csr) for csr in bank] == [3, pc, pc], case
                # The trap stacks the old xIE and privilege before debug entry.
                expected = 0x1882 if prv == 3 else 0x28 | (prv << 8)
                assert status & 0x19AA == expected, case
            assert await dm.read_gpr(7) == 0x23, case


@cocotb.test()
@takes_last_edge
async def test_step_returns_with_pending_interrupt(dut: Any) -> None:
    """Stop after each xRET and keep a delegated interrupt pending until resume."""
    dm = await _park(dut)
    handler = CODE + 32
    mret, sret = 0x3020_0073, 0x1020_0073
    await dm.write_mem(CODE, 8, mret | (sret << 32))
    await dm.write_mem(CODE + 8, 8, addi(7, 7, 1) | (0x0000_006F << 32))  # jal x0, 0
    await dm.write_mem(handler, 8, INSN_EBREAK)
    await dm.write_gpr(7, 0)
    await dm.write_csr(CSR_STVEC, handler)
    await dm.write_csr(CSR_MEPC, CODE + 4)
    await dm.write_csr(CSR_SEPC, CODE + 8)
    await dm.write_csr(CSR_SCAUSE, 2)
    ssip = 1 << 1
    for csr in (CSR_MIDELEG, CSR_MIE, CSR_MIP):
        await dm.write_csr(csr, ssip)
    # MPP=S, SPP=U, MPIE=SPIE=1. DRET into M leaves MPRV for MRET to clear.
    await dm.write_csr(CSR_MSTATUS, MPRV | 0x8A0)
    await dm.write_dpc(CODE)
    await dm.write_dcsr(DCSR_EBREAKS | DCSR_STEP | 3)

    # With stepie=0 the interrupt must not displace the first U instruction.
    for offset, prv, expected in ((4, 1, 0xA8), (8, 0, 0xAA), (12, 0, 0xAA)):
        dpc = await dm.step()
        dcsr = await dm.read_dcsr()
        status = await dm.read_csr(CSR_MSTATUS)
        case = (offset, hex(dpc), hex(dcsr), hex(status))
        assert dpc == CODE + offset and _cause(dcsr) == DCSR_CAUSE_STEP, case
        assert dcsr & DCSR_PRV_MASK == prv, case
        assert status & (MPRV | 0x19AA) == expected, case
        assert await dm.read_gpr(7) == int(offset == 12), case
    assert await dm.read_csr(CSR_MIP) & ssip
    assert await dm.read_csr(CSR_SCAUSE) == 2

    # With step disabled the same pending source takes us to the S handler.
    await dm.set_step(False)
    await dm.resume(wait_halted=True)
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_EBREAK and dcsr & DCSR_PRV_MASK == 1
    assert await dm.read_dpc() == handler
    assert await dm.read_csr(CSR_SCAUSE) == (1 << 63) | 1
    assert await dm.read_csr(CSR_SEPC) == CODE + 12
    assert await dm.read_csr(CSR_STVAL) == 0


@cocotb.test()
@takes_last_edge
async def test_step_target_fetch_fault(dut: Any) -> None:
    """Retire JALR before reporting the next instruction's fetch fault."""
    dm = await _park(dut)
    target, handler = 0x4000_0002, CODE + 16
    await dm.write_mem(CODE, 8, JR_T1 | (INSN_EBREAK << 32))
    await dm.write_mem(handler, 8, addi(7, 7, 1) | (JUMP_HERE << 32))
    # The first gigapage is identity mapped for S. The next is invalid.
    await dm.write_mem(DDR_SCRATCH_ADDR, 8, 0xCF, fence=False)
    await dm.write_mem(DDR_SCRATCH_ADDR + 8, 8, 0, fence=False)
    await dm.write_csr(0x180, (8 << 60) | (DDR_SCRATCH_ADDR >> 12))
    await dm.exec_progbuf([0x1200_0073])  # SFENCE.VMA
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_csr(CSR_MEDELEG, 0)
    await dm.write_gpr(6, target | 1)
    await dm.write_gpr(7, 0x23)
    await dm.write_dpc(CODE)
    await dm.write_dcsr(DCSR_STEP | 1)  # S
    trap = (CSR_MCAUSE, CSR_MEPC, CSR_MTVAL)
    saved = [await dm.read_csr(csr) for csr in trap]

    assert await dm.step() == target
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_STEP and dcsr & DCSR_PRV_MASK == 1
    assert [await dm.read_csr(csr) for csr in trap] == saved
    assert await dm.step() == handler
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_STEP and dcsr & DCSR_PRV_MASK == 3
    assert [await dm.read_csr(csr) for csr in trap] == [12, target, target]
    assert await dm.read_gpr(7) == 0x23


@cocotb.test()
@takes_last_edge
async def test_step_tagged_fetch(dut: Any) -> None:
    """Keep tags in CSR writes, instruction PCs and delegated fetch faults."""
    dm = await _park(dut)
    target = (0xA55A << 48) | (CODE + 2)
    handler = (0x5AA5 << 48) | (CODE + 32)
    # The untagged PC would execute C.ADDI. Its tagged counterpart is
    # noncanonical even with PMLEN=16 in U, since fetch ignores PMM.
    await dm.write_mem(CODE, 8, (C_ADDI << 16) | (JUMP_HERE << 32))
    await dm.write_mem(DDR_SCRATCH_ADDR, 8, 0xDF, fence=False)  # U RWX
    await dm.write_csr(0x180, (8 << 60) | (DDR_SCRATCH_ADDR >> 12))
    await dm.exec_progbuf([0x1200_0073])  # SFENCE.VMA
    await dm.write_csr(CSR_MEDELEG, 1 << 12)
    await dm.write_csr(0x10A, 3 << 32)  # senvcfg.PMM
    await dm.write_csr(CSR_MSTATUS, MPRV)  # MPP=U, MXR=0
    await dm.write_csr(CSR_STVEC, handler | 1)
    await dm.write_csr(CSR_STVAL, handler)
    await dm.write_dpc(target)
    assert await dm.read_dpc() == target
    assert await dm.read_csr(CSR_STVAL) == handler
    assert await dm.read_csr(CSR_STVEC) == handler | 1
    await dm.write_gpr(5, 0x23)
    await dm.write_dcsr(DCSR_STEP)  # U
    assert await dm.step() == handler
    dcsr = await dm.read_dcsr()
    assert _cause(dcsr) == DCSR_CAUSE_STEP and dcsr & DCSR_PRV_MASK == 1
    assert await dm.read_csr(CSR_SCAUSE) == 12
    assert await dm.read_csr(CSR_SEPC) == target
    assert await dm.read_csr(CSR_STVAL) == target
    assert not (await dm.read_csr(CSR_MSTATUS)) & MPRV
    assert await dm.read_gpr(5) == 0x23


@cocotb.test()
@takes_last_edge
async def test_debug_counters_and_waits(dut: Any) -> None:
    """Check dcsr readback and count program-buffer waits as retired NOPs."""
    dm = await _park(dut)
    saved = await dm.read_dcsr()
    assert _cause(saved) == DCSR_CAUSE_HALTREQ
    # xdebugver=4, mprven=1. Cause is read-only. stepie, stopcount,
    # stoptime and nmip are zero. Reserved prv=2 selects U.
    fixed = 0x4000_0010 | (DCSR_CAUSE_HALTREQ << DCSR_CAUSE_SHIFT)
    await dm.write_dcsr(2)
    assert await dm.read_dcsr() == fixed
    writable = DCSR_EBREAKM | DCSR_EBREAKS | DCSR_EBREAKU | DCSR_STEP | 3
    await dm.write_dcsr((1 << 64) - 1)
    assert await dm.read_dcsr() == fixed | writable
    await dm.write_dcsr(saved)

    for inhibit in (0, 5):
        await dm.write_csr(0x320, inhibit)  # mcountinhibit.CY and IR
        await dm.exec_progbuf(
            [
                csrr(5, 0xB00),  # mcycle
                csrr(6, 0xB02),  # minstret
                0x1050_0073,  # WFI
                0x00D0_0073,  # WRS.NTO
                0x01D0_0073,  # WRS.STO
                csrr(7, 0xB02),
                csrr(28, 0xB00),
            ]
        )
        before, after = await dm.read_gpr(5), await dm.read_gpr(28)
        retired = await dm.read_gpr(7) - await dm.read_gpr(6)
        if inhibit:
            assert before == after and retired == 0
        else:
            # The first minstret read counts itself and the three waits.
            assert before < after and retired == 4
    await dm.write_csr(0x320, 0)
    assert await dm.read_dcsr() == saved

    # In ordinary execution the step must retire just one WRS and halt
    # at the following instruction, including for the no-timeout form.
    await dm.write_mem(CODE, 8, 0x01D0_0073_00D0_0073)
    await dm.write_csr(CSR_MSTATUS, 0)
    await dm.write_dpc(CODE)
    await dm.write_dcsr(DCSR_STEP | 3)
    for pc in (CODE, CODE + 4):
        assert await _resume_to_halt(dut, dm, 3) == [pc]
        assert await dm.read_dpc() == pc + 4
        assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_STEP


@cocotb.test()
@takes_last_edge
async def test_step_control_flow_and_fault(dut: Any) -> None:
    """Step a taken BEQ, compressed add, WFI and faulting LD up to trap entry."""
    dm = await _park(dut)
    bad = 0x0010_0000
    handler = CODE + 24
    marker = addi(7, 7, 1)
    for n, pair in enumerate(
        (
            (0x0000_0463, marker),  # beq zero, zero, +8
            (C_ADDI | (INSN_C_EBREAK << 16), 0x1050_0073),  # WFI
            (load(5, 6, 8), marker),
            (marker, JUMP_HERE),
        )
    ):
        await dm.write_mem(CODE + n * 8, 8, pair[0] | (pair[1] << 32), fence=False)
    await dm.fence_i()
    await dm.write_csr(CSR_MTVEC, handler)
    await dm.write_gpr(5, 0)
    await dm.write_gpr(6, bad)
    await dm.write_gpr(7, 0)
    await dm.set_step(True)
    assert (await dm.read_dcsr()) & DCSR_STEP
    for offset, expected in (
        (0, CODE + 8),
        (8, CODE + 10),
        (12, CODE + 16),
        (16, handler),
    ):
        await dm.write_dpc(CODE + offset)
        pcs = await _resume_to_halt(dut, dm, 3)
        dpc = await dm.read_dpc()
        dcsr = await dm.read_dcsr()
        cocotb.log.info(
            "step pc=%#x dpc=%#x cause=%d", CODE + offset, dpc, _cause(dcsr)
        )
        assert dpc == expected and _cause(dcsr) == DCSR_CAUSE_STEP
        assert pcs == ([] if expected == handler else [CODE + offset])
    trap = (
        await dm.read_csr(0x342),
        await dm.read_csr(CSR_MEPC),
        await dm.read_csr(0x343),
    )
    cocotb.log.info("mcause=%d mepc=%#x mtval=%#x", *trap)
    assert trap == (5, CODE + 16, bad)
    assert await dm.read_gpr(5) == 1 and await dm.read_gpr(7) == 0


@cocotb.test()
@takes_last_edge
async def test_reset_immediately_after_resume(dut: Any) -> None:
    """Check the resume acknowledgement across a reset in the next JTAG scan."""
    dm = await _park(dut)
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    assert not int(pins.dmstatus.value) & DMSTATUS_ALLRESUMEACK
    assert not int(soc.o_cpu_rst.value)

    async def observe() -> None:
        taken = dret = ack = -1
        for cycle in range(1000):
            await FallingEdge(cpu_clock(dut))
            if int(pins.i_go_taken.value):
                assert taken == -1 and int(pins.o_go_addr.value) == DRET
                taken = cycle
            if int(cpu.dret_taken.value):
                assert dret == -1
                dret = cycle
            status = int(pins.dmstatus.value)
            if status & DMSTATUS_ALLRESUMEACK and ack == -1:
                # The DM reports unavailable as soon as it requests reset,
                # before that reset can reach an independently clocked hart.
                reset_requested = bool(int(pins.o_ndmreset.value))
                expected = (
                    DMSTATUS_ALLUNAVAIL if reset_requested else DMSTATUS_ALLRUNNING
                )
                assert (
                    status & (DMSTATUS_ALLUNAVAIL | DMSTATUS_ALLRUNNING) == expected
                ), f"acknowledged resume has wrong reset status {status:#x}"
                ack = cycle
            if int(soc.o_cpu_rst.value):
                assert int(pins.o_ndmreset.value)
                cocotb.log.info(
                    "resume GO@%d DRET@%d ack@%d reset@%d", taken, dret, ack, cycle
                )
                assert 0 <= taken < dret < ack < cycle
                return
        raise AssertionError("ndmreset did not reach the core")

    watcher = cocotb.start_soon(observe())
    # Pipeline the two writes, capturing each reply in the following scan.
    for request in (DMCONTROL_RESUMEREQ, DMCONTROL_NDMRESET):
        reply = await dm.dtm.dmi_scan(
            DMI_OP_WRITE, DM_DMCONTROL, DMCONTROL_DMACTIVE | request
        )
        assert reply[0] == DMI_STATUS_OK
    assert (await dm.dtm.dmi_scan(DMI_OP_NOP, DM_DMCONTROL, 0))[0] == DMI_STATUS_OK
    await watcher
    await dm.ndmreset(False)
    status = await dm.wait_status(DMSTATUS_ALLRUNNING)
    assert status & DMSTATUS_ALLRESUMEACK and status & DMSTATUS_ALLHAVERESET
    assert not status & DMSTATUS_ALLUNAVAIL


@cocotb.test()
@takes_last_edge
async def test_deactivation_does_not_reset_core(dut: Any) -> None:
    """Follow the mixed deactivation write from the DM outputs to core reset."""
    dm = await _start_debug(dut)
    await dm.activate()
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    assert int(pins.dmactive_q.value) and int(pins.dmstatus.value) & DMSTATUS_ALLRUNNING
    assert not int(soc.o_cpu_rst.value)

    async def observe() -> None:
        inactive = False
        for _ in range(1600):
            await FallingEdge(cpu_clock(dut))
            assert not int(cpu.i_dbg_haltreq.value), "halt pulse during deactivation"
            assert not int(pins.o_ndmreset.value), "ndmreset pulse during deactivation"
            assert not int(pins.o_go.value)
            assert not int(soc.o_cpu_rst.value), "deactivation reset the running hart"
            if not int(pins.dmactive_q.value):
                inactive = True
            elif inactive:
                return
        raise AssertionError("missing dmactive transition")

    watcher = cocotb.start_soon(observe())
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_HALTREQ | DMCONTROL_NDMRESET)
    assert await dm.dtm.read(DM_DMCONTROL) == 0
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    await watcher
    assert await dm.dtm.read(DM_DMCONTROL) == DMCONTROL_DMACTIVE
    assert (await dm.dmstatus()) & DMSTATUS_ALLRUNNING
    assert not int(cpu.i_dbg_haltreq.value) and not int(pins.o_go.value)


@cocotb.test()
@takes_last_edge
async def test_resume_with_core_reset(dut: Any) -> None:
    """Combine resume and ndmreset, then request an independent halt after boot."""
    dm = await _park(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    assert simulation_assertions_enabled()
    assert int(cpu.csr_debug_mode.value) and not int(pins.o_go.value)

    async def drive() -> None:
        await dm.dtm.write(
            DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_RESUMEREQ | DMCONTROL_NDMRESET
        )
        await ClockCycles(clock, 8)
        assert int(soc.o_cpu_rst.value) and not int(cpu.csr_debug_mode.value)
        await dm.ndmreset(False)
        assert not int(soc.o_cpu_rst.value)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
        await ClockCycles(clock, 128)

    writes = cocotb.start_soon(drive())
    events: dict[str, int] = {}
    for cycle in range(2000):
        await FallingEdge(clock)
        mode = int(cpu.csr_debug_mode.value)
        reset = int(soc.o_cpu_rst.value)
        go = int(pins.o_go.value)
        if go:
            assert int(pins.o_go_addr.value) == DRET
        for event, seen in (
            ("reset", reset),
            ("boot", "reset" in events and not reset),
            ("halt", "boot" in events and mode),
            ("taken", int(pins.i_go_taken.value)),
            ("dret", int(cpu.dret_taken.value)),
        ):
            if seen and event not in events:
                events[event] = cycle
                cocotb.log.info(
                    "%s@%d reset=%d mode=%d go=%d", event, cycle, reset, mode, go
                )
        assert not go or mode, f"GO outside Debug Mode at {cycle}"
        assert not int(pins.dmstatus.value) & DMSTATUS_ALLRESUMEACK
        if "boot" in events:
            assert not go, "GO survived reset"
        if writes.done():
            await writes
            break
    else:
        raise AssertionError("reset and re-halt sequence timed out")

    assert events["reset"] < events["boot"] < events["halt"]
    cocotb.log.info("reset and re-halt %s parked=%d", events, int(pins.i_parked.value))
    assert "taken" not in events and "dret" not in events
    assert int(pins.i_parked.value) and not int(pins.o_go.value)


@cocotb.test()
@takes_last_edge
async def test_program_dret_ends_a_pending_resume(dut: Any) -> None:
    """A program that a deactivation leaves running returns during a resume.

    A postexec program jumps out of the program buffer and counts down. The
    module is deactivated and reactivated with the programming port held, so
    the new slice stays unpublished and the next resumereq waits for it. The
    program's own dret then ends that request. The resume is acknowledged, no
    GO follows once the slice is published, and a later halt stays halted.
    """
    dm = await _park(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    spin = CODE + 16
    program = (
        0x0000_12B7,  # lui t0, 1
        addi(5, 5, -1),
        _blt(0, 5, -4),
        DRET_INSN,
        JUMP_HERE,  # spin, where the dret returns to
    )
    for index, insn in enumerate(program):
        await dm.write_mem(CODE + 4 * index, 4, insn, fence=False)
    await dm.fence_i()
    await dm.write_dpc(spin)
    await dm.write_gpr(6, CODE)
    await dm.write_progbuf([JR_T1])
    await dm.dtm.write(
        DM_COMMAND,
        dm.access_register(0, write=False, transfer=False, postexec=True),
    )
    for _ in range(2000):
        await FallingEdge(clock)
        if CODE + 4 in _retired(cpu):
            break
    else:
        raise AssertionError("the program did not leave the program buffer")

    events = {"dret": 0, "go": 0}

    async def observe() -> None:
        while True:
            await FallingEdge(clock)
            events["dret"] += int(cpu.dret_taken.value)
            events["go"] += int(pins.o_go.value)

    watcher = cocotb.start_soon(observe())
    await dm.dtm.write(DM_DMCONTROL, 0)
    dut.i_instr_mem_we.value = 0
    dut.i_instr_mem_en.value = 1
    try:
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_RESUMEREQ)
        # The program is running and the slice is unpublished, so no GO can follow.
        assert int(cpu.csr_debug_mode.value) and not int(pins.i_parked.value)
        assert not int(pins.slice_clean.value) and not events["dret"]
        for cycle in range(20000):
            await FallingEdge(clock)
            if not int(cpu.csr_debug_mode.value):
                cocotb.log.info("program dret %d cycles after resumereq", cycle)
                break
        else:
            raise AssertionError("the program did not return")
        status = await dm.dmstatus()
        assert status & DMSTATUS_ALLRUNNING and status & DMSTATUS_ALLRESUMEACK, (
            f"the dret did not acknowledge the resume: dmstatus {status:#x}"
        )
    finally:
        dut.i_instr_mem_en.value = 0

    for _ in range(200):
        await FallingEdge(clock)
    assert int(pins.slice_clean.value), "the slice was not published"
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    await dm.halt()
    for _ in range(200):
        await FallingEdge(clock)
        assert int(cpu.csr_debug_mode.value), "the halted hart resumed"
    watcher.cancel()
    assert events == {"dret": 1, "go": 0}, events
    assert int(pins.i_parked.value) and await dm.read_dpc() == spin
    status = await dm.resume()
    assert status & DMSTATUS_ALLRUNNING, f"dmstatus {status:#x}"


@cocotb.test()
@takes_last_edge
async def test_progbuf_sysreset_repark(dut: Any) -> None:
    """Finish a program-buffer SYSRESET command by halting the rebooted hart."""
    dm = await _park(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    await dm.ack_havereset()
    assert not (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET
    await dm.write_gpr(5, 0x4002_F000)
    await dm.write_gpr(6, 0x7777)
    program = [store(6, 5, 2), INSN_EBREAK] + [addi(0, 0, i) for i in range(2, 8)]
    await dm.write_progbuf(program)
    assert await dm.abstractcs() & ABSTRACTCS_BUSY == 0
    assert not int(soc.o_cpu_rst.value) and not int(soc.sysreset_q.value)

    async def execute() -> None:
        cmd = dm.access_register(0, write=False, transfer=False, postexec=True)
        await dm.dtm.write(DM_COMMAND, cmd)
        status = await dm.wait_status(DMSTATUS_ALLRUNNING)
        assert status & DMSTATUS_ALLHAVERESET
        assert await dm.dtm.read(DM_DMCONTROL) == DMCONTROL_DMACTIVE
        cs = await dm.abstractcs()
        busy = bool(cs & ABSTRACTCS_BUSY)
        assert not (cs & ABSTRACTCS_CMDERR_MASK), f"cmderr before re-park: {cs:#x}"
        assert busy, "SYSRESET command completed before re-park"
        await dm.halt()
        assert int(pins.i_parked.value)
        err = await dm.wait_command()
        assert err == 0, f"SYSRESET completed with cmderr={err}"
        assert [await dm.dtm.read(DM_PROGBUF0 + i) for i in range(8)] == program
        # Exercise W1C on a real error, separately from SYSRESET completion.
        await dm.command(
            dm.access_register(0x0300, write=False), expect=CMDERR_NOT_SUPPORTED
        )
        await dm.clear_cmderr()
        assert await dm.cmderr() == 0
        assert await dm.dtm.read(DM_DATA0) == 0x7777
        assert await dm.read_gpr(0) == 0
        assert (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET
        cocotb.log.info("SYSRESET busy on boot=%d parked=1 cmderr=%d x0=0", busy, err)

    command = cocotb.start_soon(execute())
    stores = resets = request_cycles = 0
    in_reset = False
    while not command.done():
        await FallingEdge(dut.i_clk)
        assert int(pins.dmactive_q.value) and not int(pins.o_ndmreset.value)
        if int(soc.sysreset_write.value):
            assert not in_reset and not int(pins.i_parked.value)
            stores += 1
        request_cycles += int(soc.sysreset_q.value)
        reset = bool(int(soc.o_cpu_rst.value))
        if reset and not in_reset:
            assert stores == 1 and request_cycles
            resets += 1
        if resets and not reset:
            assert int(pins.dmstatus.value) & DMSTATUS_ALLHAVERESET
        in_reset = reset
    await command
    cocotb.log.info(
        "SYSRESET stores=%d request=%d resets=%d", stores, request_cycles, resets
    )
    assert (stores, request_cycles, resets) == (1, 64, 1)
    await dm.ack_havereset()
    assert not (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET


@cocotb.test()
@takes_last_edge
async def test_first_halt_before_park_write(dut: Any) -> None:
    """Assert haltreq on first activation while the loader stalls the programming port."""
    dm = await _start_debug(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    pins = soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    for _ in range(2000):
        await FallingEdge(clock)
        if int(cpu.dbg_commit_valid.value):
            break
    else:
        raise AssertionError("hart did not retire before activation")
    assert not int(pins.dmactive_q.value) and not int(cpu.csr_debug_mode.value)
    assert not int(cpu.i_dbg_haltreq.value) and not int(pins.i_parked.value)

    dut.i_instr_mem_we.value = 0
    dut.i_instr_mem_en.value = 1
    await FallingEdge(clock)
    assert int(pins.slice_clean.value) and int(soc.slice_all_done.value)

    async def request_halt() -> None:
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)

    # Let both scans finish, then hold the port for another bounded interval.
    # Waiting for Debug Mode here would deadlock a correctly deferred halt.
    writes = cocotb.start_soon(request_halt())
    try:
        for _ in range(2000):
            await FallingEdge(clock)
            assert not int(cpu.i_dbg_haltreq.value) and not int(
                cpu.csr_debug_mode.value
            )
            if writes.done():
                await writes
                break
        else:
            raise AssertionError("initial halt write timed out")
        for _ in range(64):
            await FallingEdge(clock)
            assert int(pins.dmactive_q.value) and not int(soc.slice_all_done.value)
            assert not int(pins.slice_clean.value) and not int(pins.i_parked.value)
            assert not int(cpu.i_dbg_haltreq.value) and not int(
                cpu.csr_debug_mode.value
            )
    finally:
        dut.i_instr_mem_en.value = 0

    front = cpu.if_stage_inst
    published = halt = entry = fetch = decode = -1
    for cycle in range(200):
        await FallingEdge(clock)
        if int(soc.slice_all_done.value) and int(pins.slice_clean.value):
            if published < 0:
                published = cycle
        if int(cpu.i_dbg_haltreq.value) and halt < 0:
            assert published >= 0, "halt before park publication"
            halt = cycle
        if int(cpu.csr_debug_mode.value):
            assert halt >= 0
            if entry < 0:
                entry = cycle
            assert not int(cpu.trap_taken.value), (
                f"trap at {int(cpu.rob_trap_pc.value):#x} cause={int(cpu.rob_trap_cause.value)}"
            )
            assert all(pc == PARK for pc in _retired(cpu))
        if int(front.s1_valid.value) and int(front.s1_pc.value) == PARK and fetch < 0:
            assert entry >= 0 and int(front.s1_instr.value) == JUMP_HERE
            fetch = cycle
        if (
            int(cpu.dbg_id_valid.value)
            and int(cpu.dbg_id_pc.value) == PARK
            and decode < 0
        ):
            assert fetch >= 0 and int(cpu.dbg_id_instr.value) == JUMP_HERE
            decode = cycle
        assert not int(pins.o_go.value), "unexpected GO before the first command"
        if decode >= 0:
            break
    else:
        raise AssertionError(
            f"no park decode after release: {published=} {halt=} {entry=} {fetch=}"
        )
    assert 0 <= published <= halt <= entry <= fetch <= decode
    cocotb.log.info(
        "Park published@%d halt@%d entry@%d fetch@%d decode@%d",
        published,
        halt,
        entry,
        fetch,
        decode,
    )
    # Give the div4 FIFO drain and the trap-free interval separate budgets.
    for _ in range(64):
        await FallingEdge(clock)
        assert int(pins.i_parked.value) and int(soc.slice_all_done.value)
        assert not int(pins.o_go.value) and not int(cpu.trap_taken.value)
        assert all(pc == PARK for pc in _retired(cpu))
    await dm.wait_status(DMSTATUS_ALLHALTED)
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    await dm.write_gpr(5, 0x1234_5678_9ABC_DEF0)
    assert await dm.read_gpr(5) == 0x1234_5678_9ABC_DEF0
    assert await dm.read_gpr(0) == 0
    for _ in range(32):
        await FallingEdge(clock)
        assert not int(cpu.trap_taken.value), "park loop still trapped after command GO"


def _blt(rs1: int, rs2: int, offset: int) -> int:
    """Encode blt rs1, rs2, offset."""
    imm = offset & 0x1FFF
    return (
        (((imm >> 12) & 0x1) << 31)
        | (((imm >> 5) & 0x3F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (4 << 12)
        | (((imm >> 1) & 0xF) << 8)
        | (((imm >> 11) & 0x1) << 7)
        | 0x63
    )


def _amoadd_d(rd: int, rs2: int, rs1: int) -> int:
    """Encode amoadd.d rd, rs2, (rs1)."""
    return (rs2 << 20) | (rs1 << 15) | (3 << 12) | (rd << 7) | 0x2F


@cocotb.test()
@takes_last_edge
async def test_halt_precise_with_outstanding_memory(dut: Any) -> None:
    """Halt with delayed cold DDR store, AMO, or device read from M, S, and U."""
    dm = await _park(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    ddr_model = soc.gen_behavioral_ddr.ddr_model
    pins = soc.u_debug_module
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    cache = dut.cpu_and_memory_subsystem.cpu.hart.gen_coherent_tier.hart_cache.l1d
    clock = cpu_clock(dut)
    fifo0_addr = 0x4000_0008

    async def _run_case(kind: str, prv: int, slot: int) -> None:
        is_ddr = kind in ("sd", "amo")
        addr = (
            (0x8020_0000 if kind == "sd" else 0x8021_0000) + slot * 0x1000
            if is_ddr
            else fifo0_addr
        )
        first_fifo = 0x1010_0001 | (prv << 8)
        second_fifo = 0x2020_0002 | (prv << 8)
        value = 0xDEAD_BEEF_C001_0000 | prv
        delta = 0x1111_2222_3333_4400 | prv
        loop_bound = 5000

        if kind == "sd":
            insns = [
                store(6, 5, 8),
                addi(10, 10, 1),
                _blt(10, 28, -4),
                addi(11, 11, 1),
                INSN_EBREAK,
            ]
            ebreak_pc = CODE + 16
        elif kind == "amo":
            insns = [
                _amoadd_d(6, 7, 5),
                addi(10, 10, 1),
                addi(10, 10, 1),
                addi(10, 10, 1),
                addi(10, 10, 1),
                INSN_EBREAK,
            ]
            ebreak_pc = CODE + 20
        else:
            insns = [
                load(6, 5, 4),
                addi(10, 10, 1),
                addi(10, 10, 1),
                addi(10, 10, 1),
                addi(10, 10, 1),
                INSN_EBREAK,
            ]
            ebreak_pc = CODE + 20

        for idx in range(0, len(insns), 2):
            lo = insns[idx]
            hi = insns[idx + 1] if idx + 1 < len(insns) else 0x0000_0013
            await dm.write_mem(CODE + idx * 4, 8, lo | (hi << 32), fence=False)
        await dm.fence_i()
        if kind == "device_read":
            await dm.write_mem(fifo0_addr, 4, first_fifo, fence=False)
            await dm.write_mem(fifo0_addr, 4, second_fifo, fence=False)

        await dm.write_dcsr(DCSR_EBREAKM | DCSR_EBREAKS | DCSR_EBREAKU | prv)
        await dm.write_dpc(CODE)
        await dm.write_gpr(5, addr)
        await dm.write_gpr(6, value if kind == "sd" else 0xAAAA)
        await dm.write_gpr(7, delta)
        await dm.write_gpr(10, 0)
        await dm.write_gpr(11, 0)
        await dm.write_gpr(28, loop_bound)
        assert int(cpu.csr_debug_mode.value) and int(pins.i_parked.value)
        assert (await dm.read_dcsr()) & DCSR_PRV_MASK == prv
        assert not int(soc.axi_arvalid.value) and not int(soc.mmio_read_pulse.value)

        # One refill can serve multiple updates to the same line. Count both
        # the store input and installation through the second Debug Mode entry,
        # including the interval spent reading registers while parked.
        pushes = pops = launches = installs = 0
        sq = cpu.u_tomasulo.u_sq
        halt_cycle = -1

        async def watch_updates() -> None:
            nonlocal pushes, pops, launches, installs
            width = len(cache.i_address)
            while True:
                await FallingEdge(clock)
                if int(cache.store_push.value):
                    assert kind == "sd" and halt_cycle < 0
                    assert not int(cpu.csr_debug_mode.value)
                    assert int(cache.i_address.value) == addr
                    assert int(cache.i_write_mask.value) == 0xFF
                    pushes += 1
                if int(cache.store_pop.value):
                    # Sample the retiring head before its pointer advances.
                    head = int(cache.store_head_index.value)
                    addresses = int(cache.store_addr.value)
                    popped = (addresses >> (width * head)) & ((1 << width) - 1)
                    assert kind == "sd" and halt_cycle < 0
                    assert popped == (addr & ~0x1F), (hex(popped), hex(addr))
                    pops += 1
                    installs += 1
                if int(sq.o_mem_write_en.value) and int(sq.o_mem_write_is_cached.value):
                    assert kind == "sd" and halt_cycle < 0
                    launches += 1
                if int(cache.atomic_done_q.value):
                    assert kind == "amo" and halt_cycle < 0
                    assert int(cache.atomic_addr_q.value) == addr
                    assert not int(cache.atomic_sc_q.value)
                    installs += 1

        updates = cocotb.start_soon(watch_updates())
        latency = int(ddr_model.latency.value)
        if is_ddr:
            ddr_model.latency.value = 2400
        response_held = False
        try:
            op_seen = False
            op_done = False
            read_id = -1
            amo_old = 0
            halt_while_outstanding = False
            op_count = 0
            shield_at_halt = False
            sq_nonempty_at_halt = False
            sq_empty_at_entry = True
            release_at = -1
            halt_sent = False
            pre_halt_retired: list[int] = []
            parked_retired: list[int] = []
            running = False

            res_task = cocotb.start_soon(dm.resume())
            halt_task = None
            for cycle in range(10000):
                await FallingEdge(clock)
                mode = int(cpu.csr_debug_mode.value)
                commits = _retired(cpu)
                if not mode:
                    running = True
                    assert int(cpu.csr_priv.value) == prv
                    # rob_commit_comb is pre-flush; trap_taken raises flush_all on
                    # the next edge, cancelling commits on the trap-entry cycle in
                    # commit_bus_pipeline before commit_actions retires them.
                    if not int(cpu.trap_taken.value):
                        pre_halt_retired.extend(commits)
                if is_ddr:
                    if (
                        running
                        and int(soc.axi_arvalid.value)
                        and int(soc.axi_arready.value)
                        and int(soc.axi_araddr.value) == addr - 0x8000_0000
                    ):
                        read_id = int(soc.axi_arid.value)
                        op_seen = True
                        op_count += 1
                    if (
                        op_seen
                        and int(soc.axi_rvalid.value)
                        and int(soc.axi_rready.value)
                        and int(soc.axi_rid.value) == read_id
                    ):
                        assert int(soc.axi_rresp.value) == 0 and not op_done
                        op_done = bool(int(soc.axi_rlast.value))
                        if kind == "amo":
                            # The cold, line-aligned operand is the first dword
                            # of this refill. Random start also randomizes DDR.
                            assert op_done
                            amo_old = int(soc.axi_rdata.value) & ((1 << 64) - 1)
                            if not os.environ.get("FROST_RANDOM_START_SEED"):
                                assert amo_old == 0
                else:
                    if (
                        running
                        and int(soc.mmio_read_pulse.value)
                        and int(soc.mmio_load_addr.value) == fifo0_addr
                    ):
                        op_seen = True
                        op_count += 1
                    # Delay only the valid bit of the registered FIFO reply.
                    # Sample on falling edges, before the ready/valid handshake.
                    # The SoC retains the payload until we restore valid.
                    if response_held:
                        assert not int(soc.local_resp_valid.value)
                        assert (
                            int(soc.local_resp_data.value) & 0xFFFF_FFFF == first_fifo
                        )
                        if cycle == release_at:
                            assert int(soc.local_resp_ready.value)
                            soc.local_resp_valid.value = 1
                            response_held = False
                            op_done = True
                    elif op_seen and not op_done and int(soc.local_resp_valid.value):
                        assert (
                            int(soc.local_resp_data.value) & 0xFFFF_FFFF == first_fifo
                        )
                        soc.local_resp_valid.value = 0
                        response_held = True
                if (
                    not mode
                    and int(cpu.i_dbg_haltreq.value)
                    and not halt_while_outstanding
                ):
                    assert op_seen and not op_done and installs == 0
                    halt_while_outstanding = True
                    sq_nonempty_at_halt = not int(cpu.sq_committed_empty.value)
                    assert sq_nonempty_at_halt == (kind == "sd")
                    assert bool(cpu.trap_amo_shield.value) == (kind == "amo")
                    assert bool(cpu.device_read_shield_q.value) == (
                        kind == "device_read"
                    )
                    if kind == "sd":
                        assert sq_nonempty_at_halt and pushes == 1
                        assert int(cache.o_pending_store.value)
                    elif kind == "amo":
                        shield_at_halt = bool(int(cpu.trap_amo_shield.value))
                        assert shield_at_halt, "AMO unprotected at halt"
                        assert int(cache.o_atomic_live.value)
                    else:
                        shield_at_halt = bool(int(cpu.device_read_shield_q.value))
                        assert shield_at_halt and response_held, (
                            "device read unprotected at halt"
                        )
                        release_at = cycle + 16
                if not halt_sent and op_seen and res_task.done():
                    await res_task
                    halt_task = cocotb.start_soon(
                        dm.dtm.write(
                            DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ
                        )
                    )
                    halt_sent = True
                if running and mode:
                    if halt_cycle == -1:
                        halt_cycle = cycle
                        assert op_done and installs == int(is_ddr)
                        assert not int(cache.o_pending_store.value)
                        assert not int(cache.o_atomic_live.value)
                        assert not int(cpu.trap_amo_shield.value)
                        assert not int(cpu.device_read_shield_q.value)
                        assert (pushes, pops, launches) == (int(kind == "sd"),) * 3
                        sq_empty_at_entry = bool(int(cpu.sq_committed_empty.value))
                        parked_retired.extend(commits)
                    else:
                        parked_retired.extend(commits)
                        if (
                            cycle - halt_cycle >= 64
                            and halt_task is not None
                            and halt_task.done()
                        ):
                            await halt_task
                            break
            else:
                raise AssertionError(f"{kind} prv={prv}: timed out waiting for halt")

            await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
            await dm.wait_status(DMSTATUS_ALLHALTED)
            assert int(pins.i_parked.value)
            assert op_seen and halt_while_outstanding and op_done and op_count == 1, (
                f"{kind} prv={prv}: op_seen={op_seen} out={halt_while_outstanding} "
                f"done={op_done} cnt={op_count}"
            )
            assert sq_empty_at_entry, (
                f"{kind} prv={prv}: committed SQ not empty on Debug Mode entry"
            )
            parked_non_park = [pc for pc in parked_retired if pc != PARK]
            assert not parked_non_park, (
                f"{kind} prv={prv}: retired while parked "
                f"{[hex(pc) for pc in parked_non_park]}"
            )

            dcsr = await dm.read_dcsr()
            dpc = await dm.read_dpc()
            cocotb.log.info(
                "halt %s prv=%d cause=%d dcsr_prv=%d dpc=%#x op=%d out=%d "
                "done=%d cnt=%d tail=%s sq_ne=%d shield=%d",
                kind,
                prv,
                _cause(dcsr),
                dcsr & DCSR_PRV_MASK,
                dpc,
                int(op_seen),
                int(halt_while_outstanding),
                int(op_done),
                op_count,
                [hex(pc) for pc in pre_halt_retired[-4:]],
                int(sq_nonempty_at_halt),
                int(shield_at_halt),
            )
            assert _cause(dcsr) == DCSR_CAUSE_HALTREQ, f"dcsr={dcsr:#x}"
            assert (dcsr & DCSR_PRV_MASK) == prv, f"dcsr={dcsr:#x} expected prv={prv}"

            if kind == "sd":
                if not pre_halt_retired:
                    expected_dpc = CODE
                elif pre_halt_retired[-1] == CODE:
                    expected_dpc = CODE + 4
                elif pre_halt_retired[-1] == CODE + 4:
                    expected_dpc = CODE + 8
                elif pre_halt_retired[-1] == CODE + 8:
                    expected_dpc = (
                        CODE + 4
                        if pre_halt_retired.count(CODE + 4) < loop_bound
                        else CODE + 12
                    )
                else:
                    raise AssertionError(f"unexpected tail {pre_halt_retired[-4:]}")
                assert pre_halt_retired.count(CODE) <= 1
                assert await dm.read_gpr(10) == pre_halt_retired.count(CODE + 4)
                assert await dm.read_gpr(11) == 0
            else:
                expected_seq = [CODE + 4 * i for i in range(len(pre_halt_retired))]
                assert (
                    pre_halt_retired == expected_seq and len(pre_halt_retired) <= 4
                ), f"{kind} prv={prv}: unexpected retired={pre_halt_retired}"
                expected_dpc = CODE + 4 * len(pre_halt_retired)
                if pre_halt_retired:
                    expected_rd = amo_old if kind == "amo" else first_fifo
                    assert await dm.read_gpr(6) == expected_rd
                    assert await dm.read_gpr(10) == len(pre_halt_retired) - 1
            assert dpc == expected_dpc, (
                f"{kind} prv={prv}: dpc={dpc:#x} expected {expected_dpc:#x} retired={pre_halt_retired[-4:]}"
            )

            ddr_model.latency.value = latency
            resumed_pcs: list[int] = []
            mmio_post_count = 0

            async def watch_resume() -> None:
                nonlocal mmio_post_count
                in_run = False
                for _ in range(12000):
                    await FallingEdge(clock)
                    mode = int(cpu.csr_debug_mode.value)
                    status = int(pins.dmstatus.value)
                    if not mode:
                        in_run = True
                        assert int(cpu.csr_priv.value) == prv
                        if not int(cpu.trap_taken.value):
                            resumed_pcs.extend(_retired(cpu))
                        if (
                            kind == "device_read"
                            and int(soc.mmio_read_pulse.value)
                            and int(soc.mmio_load_addr.value) == fifo0_addr
                        ):
                            mmio_post_count += 1
                    elif in_run and mode and (status & DMSTATUS_ALLHALTED):
                        return
                raise AssertionError(f"{kind} prv={prv}: resume to ebreak timed out")

            rw = cocotb.start_soon(watch_resume())
            await dm.resume()
            await rw

            assert resumed_pcs and resumed_pcs[0] == expected_dpc, (
                f"{kind} prv={prv}: first resumed pc={resumed_pcs[:2]} expected {expected_dpc:#x}"
            )
            post_dcsr = await dm.read_dcsr()
            assert _cause(post_dcsr) == DCSR_CAUSE_EBREAK
            assert (post_dcsr & DCSR_PRV_MASK) == prv
            assert await dm.read_dpc() == ebreak_pc
            assert (pushes, pops, launches) == (int(kind == "sd"),) * 3
            assert (pushes, installs) == (int(kind == "sd"), int(is_ddr)), (
                f"{kind} prv={prv} accepted stores={pushes} cache updates={installs}"
            )
            if kind == "sd":
                assert await dm.read_gpr(10) == loop_bound
                assert await dm.read_gpr(11) == 1
                assert await dm.read_mem(addr, 8) == value
            elif kind == "amo":
                assert await dm.read_gpr(6) == amo_old
                assert await dm.read_gpr(10) == 4
                assert await dm.read_mem(addr, 8) == (amo_old + delta) & ((1 << 64) - 1)
            else:
                assert mmio_post_count == 0, (
                    f"second device pop on resume ({mmio_post_count})"
                )
                assert await dm.read_gpr(6) == first_fifo
                assert await dm.read_gpr(10) == 4
                assert await dm.read_mem(fifo0_addr, 4) == second_fifo

            cocotb.log.info(
                "%s prv=%d dpc=%#x tail=%s first_res=%#x sq_ne=%d shield=%d pushes=%d installs=%d",
                kind,
                prv,
                dpc,
                [hex(pc) for pc in pre_halt_retired[-3:]],
                resumed_pcs[0],
                int(sq_nonempty_at_halt),
                int(shield_at_halt),
                pushes,
                installs,
            )
        finally:
            updates.cancel()
            if response_held:
                soc.local_resp_valid.value = 1
            ddr_model.latency.value = latency

    slot = 0
    for kind in ("sd", "amo", "device_read"):
        for prv in (3, 1, 0):
            await _run_case(kind, prv, slot)
            slot += 1


@cocotb.test()
@takes_last_edge
async def test_haltreq_before_pending_ebreak(dut: Any) -> None:
    """A halt request beats an ebreak that waits for a store; the ebreak hits on resume.

    With dcsr.ebreakm set, both entries save the ebreak's address: the first
    reports haltreq, the second reports ebreak. No breakpoint is lost.
    """
    dm = await _park(dut)
    ddr_model = dut.cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    addr, value = 0x8023_0000, 0xDEAD_BEEF_C001_D00D
    await dm.write_mem(CODE, 8, store(6, 5, 8) | (INSN_EBREAK << 32))
    await dm.write_dcsr(DCSR_EBREAKM | 3)
    await dm.write_dpc(CODE)
    await dm.write_gpr(5, addr)
    await dm.write_gpr(6, value)

    async def observe() -> tuple[int, int]:
        """Count the cycles each cause waits for the store, up to Debug Mode."""
        ebreak = both = 0
        running = False
        for _ in range(8000):
            await FallingEdge(clock)
            if int(cpu.csr_debug_mode.value):
                if running:
                    return ebreak, both
                continue
            running = True
            if int(cpu.trap_pending.value) and not int(cpu.sq_committed_empty.value):
                assert int(cpu.rob_trap_cause.value) == 3  # breakpoint
                assert int(cpu.rob_trap_pc.value) == CODE + 4
                ebreak += 1
                both += int(cpu.i_dbg_haltreq.value)
        raise AssertionError("the hart did not re-enter Debug Mode")

    latency = int(ddr_model.latency.value)
    ddr_model.latency.value = 2400
    try:
        watcher = cocotb.start_soon(observe())
        await dm.resume()
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
        ebreak, both = await watcher
    finally:
        ddr_model.latency.value = latency
    cocotb.log.info("ebreak waited %d cycles, %d with haltreq", ebreak, both)
    assert ebreak > both >= 64
    await dm.wait_status(DMSTATUS_ALLHALTED)
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    first = _cause(await dm.read_dcsr()), await dm.read_dpc()
    assert first == (DCSR_CAUSE_HALTREQ, CODE + 4)
    assert await dm.read_mem(addr, 8) == value

    assert await _resume_to_halt(dut, dm, 3) == []
    second = _cause(await dm.read_dcsr()), await dm.read_dpc()
    assert second == (DCSR_CAUSE_EBREAK, CODE + 4)


@cocotb.test()
@takes_last_edge
async def test_halt_waits_for_stalled_device_read(dut: Any) -> None:
    """The hart reports running until a stalled device read returns, then halts.

    The read may have side effects, so the halt neither abandons nor repeats
    it. DMI accesses still complete while it is outstanding.
    """
    dm = await _park(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    fifo0_addr, first_fifo, second_fifo = 0x4000_0008, 0x1010_0001, 0x2020_0002
    await dm.write_mem(CODE, 8, load(6, 5, 4) | (JUMP_HERE << 32))
    await dm.write_mem(fifo0_addr, 4, first_fifo, fence=False)
    await dm.write_mem(fifo0_addr, 4, second_fifo, fence=False)
    await dm.write_dpc(CODE)
    await dm.write_gpr(5, fifo0_addr)
    await dm.write_gpr(6, 0)

    reads = held = 0

    async def observe() -> None:
        """Clear the first reply's valid bit, then count reads and held cycles."""
        nonlocal reads, held
        while True:
            await FallingEdge(clock)
            reads += int(
                bool(int(soc.mmio_read_pulse.value))
                and int(soc.mmio_load_addr.value) == fifo0_addr
            )
            if held:
                held += int(not int(soc.local_resp_valid.value))
            elif reads and int(soc.local_resp_valid.value):
                assert int(soc.local_resp_data.value) & 0xFFFF_FFFF == first_fifo
                soc.local_resp_valid.value = 0
                held = 1

    watcher = cocotb.start_soon(observe())
    await dm.resume()
    assert held and reads == 1
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
    for _ in range(6):
        status = await dm.dmstatus()
        assert int(cpu.i_dbg_haltreq.value) and int(cpu.device_read_shield_q.value)
        assert status & DMSTATUS_ALLRUNNING
        assert not status & (DMSTATUS_ALLHALTED | DMSTATUS_ALLUNAVAIL)
    await FallingEdge(clock)
    assert int(soc.local_resp_ready.value)
    soc.local_resp_valid.value = 1
    waited = held
    for delay in range(1, 65):
        await FallingEdge(clock)
        if int(cpu.csr_debug_mode.value):
            break
    else:
        raise AssertionError("no halt after the device read returned")
    cocotb.log.info("reply held %d cycles, halt %d cycles later", waited, delay)
    await dm.wait_status(DMSTATUS_ALLHALTED)
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    entry = _cause(await dm.read_dcsr()), await dm.read_dpc()
    assert entry == (DCSR_CAUSE_HALTREQ, CODE + 4)
    assert await dm.read_gpr(6) == first_fifo and reads == 1
    watcher.cancel()
    assert await dm.read_mem(fifo0_addr, 4) == second_fifo
