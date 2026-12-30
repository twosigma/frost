#    Copyright (c) 2026 John Goodacre.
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

"""Capability-wide debug access on an RVY build, through JTAG.

No debugger drives RVY's capability-wide abstract commands, so this bench
plays one against the frost toplevel built with FROST_RVY=1: it halts the
hart and, with abstract commands alone, reads and writes an integer register
as a capability, reads and rewrites dpc (the saved program counter
capability), and moves capabilities through dscratch0, drootc and mscratch,
checking the address, the metadata and the capability tag each time
(riscv-cheri debug-integration.adoc). A capability CSR is reached as the
specification describes: a capability-wide transfer of a temporary register
and csrrw in the program buffer.

In the hybrid build (FROST_RVY_HYBRID=1) Debug Mode runs in the pointer mode
of drootc's P bit, Integer Pointer Mode from reset, where the widened CSRs
(dpc, the scratch CSRs) are read and written at XLEN. The bench checks that
view, switches Debug Mode to Capability Pointer Mode with a YMODESW in the
program buffer, as a CHERI debugger does once, and then makes the checks of
the purecap build. It also checks that the mode persists across Debug Mode
entries, that Debug Mode entry saves ddc in dddc and DRET restores it, and
that an entry from Integer Pointer Mode (a halt at reset) saves a dpc with P
set.

The main test expects startup to clear write permission on the program
counter capability. Its program buffer uses CSR instructions and, in hybrid
builds, YMODESW. The postexec test halts at reset and also runs an illegal
instruction to check exception reporting.
"""

from __future__ import annotations

import os
from typing import Any

import cocotb

from config import RVY, RVY_HYBRID
from models.rvy_cap_model import ROOT_META as _ROOT_META

from cocotb_tests.debug.jtag_dtm import (
    CMDERR_EXCEPTION,
    CMDERR_NOT_SUPPORTED,
    CSR_DCSR,
    CSR_DDC,
    CSR_DDDC,
    CSR_DPC,
    CSR_DROOTC,
    CSR_DROOTCSEL,
    CSR_DSCRATCH0,
    CSR_MSCRATCH,
    DCSR_CAUSE_HALTREQ,
    DCSR_CAUSE_MASK,
    DCSR_CAUSE_SHIFT,
    DCSR_CAUSE_STEP,
    DCSR_STEP,
    DM_ABSTRACTAUTO,
    DM_DATA0,
    DM_DATA2,
    DM_DATA3,
    DM_DATA10,
    DM_HARTINFO,
    DM_PROGBUF0,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_NDMRESET,
    DM_DMCONTROL,
    DMSTATUS_ALLHALTED,
    DMSTATUS_ALLRUNNING,
    FROST_IDCODE,
    GPR_REGNO_BASE,
    INSN_EBREAK,
    INSN_YMODESWI,
    INSN_YMODESWY,
    DebugModule,
    Dtm,
    JtagDriver,
    csrr,
    csrw,
)
from cocotb_tests.debug.test_debug import _reset
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)

# The Infinite capability's metadata (riscv_pkg::YRootMeta, P set in the
# hybrid build), the same without the system-register permission (a strict
# subset of the root), and with a reserved bit set, which fails the integrity
# check.
ROOT_META = _ROOT_META
NO_ASR_META = ROOT_META & ~(1 << 49)
MALFORMED_META = ROOT_META | (1 << 53)
# The PCC a purecap program runs main under: the root without write permission,
# the capability its function pointers are made from (crt0_purecap.S).
# W is metadata bit 46, and SL (bit 52) needs it. In the hybrid build the
# start-up code enters capability pointer mode first, so P (bit 44) is clear;
# it is clear in the root of the purecap build too.
PROGRAM_PCC_META = ROOT_META & ~((1 << 46) | (1 << 52) | (1 << 44))
# The root in Capability Pointer Mode (P clear), which drootc exposes once
# Debug Mode has switched to that mode.
ROOT_CAP_META = ROOT_META & ~(1 << 44)
ADDR_A = 0x0000_0000_8000_1230
ADDR_B = 0x0000_0012_3456_7898
S0, S1 = DebugModule.S0, DebugModule.S1


async def _read_int_csr(dm: DebugModule, csr: int) -> int:
    """Read an integer CSR through s1, which the caller has saved."""
    await dm.exec_progbuf([csrr(S1, csr)])
    return await dm.read_gpr(S1)


async def _write_int_csr(dm: DebugModule, csr: int, value: int) -> None:
    await dm.write_gpr(S1, value)
    await dm.exec_progbuf([csrw(csr, S1)])


if RVY:

    @cocotb.test()
    @takes_last_edge
    async def test_debug_rvy_capability_access(dut: Any) -> None:
        """Read and write capabilities in registers and CSRs by abstract commands."""
        start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
        start_cpu_clock(dut)
        cocotb.start_soon(generate_divided_clock(dut))
        log = cocotb.log

        jtag = JtagDriver(dut, half_period=4)
        await _reset(dut)
        await jtag.reset()
        dtm = Dtm(jtag, idle_cycles=0)
        dtm.trace = os.environ.get("FROST_DMI_TRACE") == "1"
        assert await dtm.idcode() == FROST_IDCODE
        dm = DebugModule(dtm, log)
        await dm.activate()

        # ---- What the module advertises -------------------------------------
        abstractcs = await dm.abstractcs()
        assert abstractcs & 0xF == 11, f"datacount: abstractcs {abstractcs:#x}"
        assert (abstractcs >> 24) & 0x1F == 8, (
            f"progbufsize: abstractcs {abstractcs:#x}"
        )
        hartinfo = await dtm.read(DM_HARTINFO)
        assert hartinfo & 0xFFF == 0x7B4 and (hartinfo >> 16) & 1 == 0, (
            f"hartinfo {hartinfo:#x}"
        )
        assert (hartinfo >> 20) & 0xF >= 1 and (hartinfo >> 12) & 0xF >= 1

        # ---- Halt; save the temporaries whole --------------------------------
        await dm.halt()
        saved_s0 = await dm.read_cap_gpr(S0)
        saved_s1 = await dm.read_cap_gpr(S1)
        log.info(
            f"halted: s0 {saved_s0[0]:#x} meta {saved_s0[1]:#x} tag {saved_s0[2]}, "
            f"s1 {saved_s1[0]:#x} meta {saved_s1[1]:#x} tag {saved_s1[2]}"
        )

        # ---- An integer register as a capability -----------------------------
        # Full capability access: a tagged round trip.
        await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
        # A register write leaves the data registers as the debugger set them.
        assert await dtm.read(DM_DATA0) == ADDR_A & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA2) == ROOT_META & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA3) == ROOT_META >> 32
        assert await dtm.read(DM_DATA10) & 1 == 1
        assert await dm.read_cap_gpr(S0) == (ADDR_A, ROOT_META, 1)
        # A 128-bit read returns the same bits and leaves data10 unchanged;
        # smaller reads update only their own argument words. None changes the
        # register.
        assert await dm.read_cap_gpr(S0, tagged=False) == (ADDR_A, ROOT_META, 0)
        assert await dtm.read(DM_DATA10) & 1 == 1
        assert await dm.read_gpr(S0) == ADDR_A
        assert await dtm.read(DM_DATA2) == ROOT_META & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA3) == ROOT_META >> 32
        assert await dtm.read(DM_DATA10) & 1 == 1
        assert await dm.read_gpr(S0, size=32) == ADDR_A & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA2) == ROOT_META & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA3) == ROOT_META >> 32
        assert await dtm.read(DM_DATA10) & 1 == 1
        assert await dm.read_cap_gpr(S0) == (ADDR_A, ROOT_META, 1)
        # A strict subset of the root keeps its tag.
        await dm.write_cap_gpr(S0, ADDR_B, NO_ASR_META, 1)
        assert await dm.read_cap_gpr(S0) == (ADDR_B, NO_ASR_META, 1)
        # A value failing the integrity check is written without its tag.
        await dm.write_cap_gpr(S0, ADDR_A, MALFORMED_META, 1)
        assert await dm.read_cap_gpr(S0) == (ADDR_A, MALFORMED_META, 0)
        # A 128-bit write over a tagged register writes every bit and clears
        # the tag, whatever data10 holds.
        await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
        await dm.write_cap_gpr(S0, ADDR_B, ROOT_META, 1, tagged=False)
        assert await dm.read_cap_gpr(S0) == (ADDR_B, ROOT_META, 0)
        # A 64-bit write over a tagged register writes an integer.
        await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
        await dm.write_gpr(S0, ADDR_B)
        assert await dm.read_cap_gpr(S0) == (ADDR_B, 0, 0)
        # x0 reads as the NULL capability and ignores a capability write.
        await dm.write_cap_gpr(0, ADDR_A, ROOT_META, 1)
        assert await dm.read_cap_gpr(0) == (0, 0, 0)
        # Sizes with no meaning are refused.
        for aarsize in (5, 6):
            await dm.command(
                (aarsize << 20) | (1 << 17) | (GPR_REGNO_BASE + S0),
                CMDERR_NOT_SUPPORTED,
            )
            await dm.clear_cmderr()

        # ---- dpc: the program counter capability saved at entry ---------------
        if RVY_HYBRID:
            await _hybrid_debug_entry(dm)

        dcsr = await _read_int_csr(dm, CSR_DCSR)
        assert (dcsr & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT == DCSR_CAUSE_HALTREQ, (
            f"dcsr {dcsr:#x}"
        )
        dpc = await dm.read_cap_csr(CSR_DPC)
        log.info(f"dpc at halt: {dpc[0]:#x} meta {dpc[1]:#x} tag {dpc[2]}")
        assert dpc[0] & 1 == 0, f"dpc {dpc[0]:#x} is odd"
        # The program runs under the root without write permission (its start-up
        # code drops it), and the value saved from the PCC is not sealed.
        assert dpc[1] == PROGRAM_PCC_META and dpc[2] == 1, (
            f"dpc metadata {dpc[1]:#x} tag {dpc[2]}"
        )
        # The debugger rewrites it whole: bounds, permissions and tag.
        await dm.write_cap_csr(CSR_DPC, ADDR_A, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_DPC) == (ADDR_A, NO_ASR_META, 1)
        # An untagged value stays untagged.
        await dm.write_cap_csr(CSR_DPC, ADDR_B, ROOT_META, 0)
        assert await dm.read_cap_csr(CSR_DPC) == (ADDR_B, ROOT_META, 0)
        # An odd address cannot be stored: bit 0 reads zero and the tag is cleared.
        await dm.write_cap_csr(CSR_DPC, ADDR_A | 1, ROOT_META, 1)
        assert await dm.read_cap_csr(CSR_DPC) == (ADDR_A, ROOT_META, 0)
        # An integer written by csrrw is a whole write of an untagged value.
        await _write_int_csr(dm, CSR_DPC, ADDR_B)
        assert await dm.read_cap_csr(CSR_DPC) == (ADDR_B, 0, 0)
        await dm.write_cap_csr(CSR_DPC, *dpc)
        assert await dm.read_cap_csr(CSR_DPC) == dpc

        # ---- dscratch0, drootc and a capability CSR outside the debug set ------
        await dm.write_cap_csr(CSR_DSCRATCH0, ADDR_B, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_DSCRATCH0) == (ADDR_B, NO_ASR_META, 1)
        await dm.write_cap_csr(CSR_DSCRATCH0, ADDR_A, ROOT_META, 0)
        assert await dm.read_cap_csr(CSR_DSCRATCH0) == (ADDR_A, ROOT_META, 0)
        # drootc is the root of the debugger's authority; writes are ignored.
        # In the hybrid build Debug Mode now runs in Capability Pointer Mode,
        # so drootc's P is clear.
        droot_meta = ROOT_CAP_META if RVY_HYBRID else ROOT_META
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, droot_meta, 1)
        await dm.write_cap_csr(CSR_DROOTC, ADDR_A, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, droot_meta, 1)
        assert await _read_int_csr(dm, CSR_DROOTCSEL) == 0
        await _write_int_csr(dm, CSR_DROOTCSEL, 1)
        assert await _read_int_csr(dm, CSR_DROOTCSEL) == 0
        # mscratch, with the system-register permission implicit in Debug Mode.
        mscratch = await dm.read_cap_csr(CSR_MSCRATCH)
        await dm.write_cap_csr(CSR_MSCRATCH, ADDR_A, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_MSCRATCH) == (ADDR_A, NO_ASR_META, 1)
        await dm.write_cap_csr(CSR_MSCRATCH, *mscratch)

        # ---- The program buffer moves a capability through ddata ---------------
        # csrrw ddata, s0 with no transfer stores the whole register, and
        # csrrs s0, ddata reads it back with its tag.
        await dm.write_cap_gpr(S0, ADDR_B, NO_ASR_META, 1)
        await dm.exec_progbuf([csrw(0x7B4, S0)])
        assert await dtm.read(DM_DATA0) == ADDR_B & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA2) == NO_ASR_META & 0xFFFF_FFFF
        assert await dtm.read(DM_DATA3) == NO_ASR_META >> 32
        assert await dtm.read(DM_DATA10) & 1 == 1
        await dm.write_gpr(S0, 0)
        await dm.write_cap_gpr(S1, ADDR_B, NO_ASR_META, 1)  # refill the data registers
        await dm.exec_progbuf([csrr(S0, 0x7B4)])
        assert await dm.read_cap_gpr(S0) == (ADDR_B, NO_ASR_META, 1)

        # ---- Step and resume under the restored dpc ----------------------------
        await _write_int_csr(dm, CSR_DCSR, dcsr | DCSR_STEP)
        await dm.write_cap_gpr(S0, *saved_s0)
        await dm.write_cap_gpr(S1, *saved_s1)
        assert await dm.read_cap_gpr(S0) == saved_s0
        assert await dm.read_cap_gpr(S1) == saved_s1
        status = await dm.resume(wait_halted=True)
        assert status & DMSTATUS_ALLHALTED
        saved_s1 = await dm.read_cap_gpr(S1)
        dcsr_step = await _read_int_csr(dm, CSR_DCSR)
        assert (dcsr_step & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT == DCSR_CAUSE_STEP, (
            f"dcsr {dcsr_step:#x}"
        )
        stepped = await dm.read_cap_csr(CSR_DPC)
        log.info(
            f"dpc after a step: {stepped[0]:#x} meta {stepped[1]:#x} tag {stepped[2]}"
        )
        assert stepped[1] == PROGRAM_PCC_META and stepped[2] == 1, (
            f"dpc after a step: metadata {stepped[1]:#x} tag {stepped[2]}"
        )
        await _write_int_csr(dm, CSR_DCSR, dcsr & ~DCSR_STEP)
        await dm.write_cap_gpr(S1, *saved_s1)
        status = await dm.resume()
        assert status & DMSTATUS_ALLRUNNING and not status & DMSTATUS_ALLHALTED
        # Halt once more: Debug Mode is entered again and dpc is a capability.
        await dm.halt()
        again = await dm.read_cap_csr(CSR_DPC)
        log.info(
            f"dpc at the second halt: {again[0]:#x} meta {again[1]:#x} tag {again[2]}"
        )
        assert again[1] == PROGRAM_PCC_META and again[2] == 1
        assert (await dm.abstractcs()) & (7 << 8) == 0
        if RVY_HYBRID:
            await _hybrid_debug_exit_and_reset(dm, again)
        await dm.resume()

    async def _hybrid_debug_entry(dm: DebugModule) -> None:
        """At the first halt, check Integer Pointer Mode, then leave it."""
        log = cocotb.log
        # Debug Mode runs in Integer Pointer Mode from reset: drootc, which
        # Zyhybrid keeps a capability, has P set.
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, ROOT_META, 1)
        # dpc and dscratch0 are widened CSRs, read at XLEN: the address alone.
        dpc_int = await dm.read_cap_csr(CSR_DPC)
        assert dpc_int[1:] == (0, 0) and dpc_int[0] & 1 == 0, f"dpc {dpc_int}"
        # ddc and dddc are capabilities in both modes. Entry saved the
        # program's ddc (the reset root) in dddc and set ddc to the root at
        # the same address.
        assert await dm.read_cap_csr(CSR_DDDC) == (0, ROOT_META, 1)
        assert await dm.read_cap_csr(CSR_DDC) == (0, ROOT_META, 1)
        # A YMODESW in the program buffer switches Debug Mode, now and at
        # later entries.
        await dm.exec_progbuf([INSN_YMODESWY])
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, ROOT_CAP_META, 1)
        dpc = await dm.read_cap_csr(CSR_DPC)
        log.info(f"hybrid: dpc read whole: {dpc[0]:#x} meta {dpc[1]:#x} tag {dpc[2]}")
        assert dpc == (dpc_int[0], PROGRAM_PCC_META, 1), f"dpc {dpc}"

    async def _hybrid_debug_exit_and_reset(
        dm: DebugModule, dpc: tuple[int, int, int]
    ) -> None:
        """DRET restores ddc from dddc; the XLEN view; entry at reset."""
        log = cocotb.log
        # The debugger rewrites dddc; DRET gives it to ddc, and the next
        # entry saves it again and gives ddc the root at its address.
        saved_dddc = await dm.read_cap_csr(CSR_DDDC)
        await dm.write_cap_csr(CSR_DDDC, ADDR_B, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_DDDC) == (ADDR_B, NO_ASR_META, 1)
        await dm.resume()
        await dm.halt()
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, ROOT_CAP_META, 1)
        assert await dm.read_cap_csr(CSR_DDDC) == (ADDR_B, NO_ASR_META, 1)
        assert await dm.read_cap_csr(CSR_DDC) == (ADDR_B, ROOT_META, 1)
        await dm.write_cap_csr(CSR_DDDC, *saved_dddc)
        # Back to Integer Pointer Mode: an integer debugger's csrw of dpc sets
        # the address and keeps the metadata and tag of the saved PCC.
        here = await dm.read_cap_csr(CSR_DPC)
        assert here[1:] == (PROGRAM_PCC_META, 1), f"dpc {here}"
        await dm.exec_progbuf([INSN_YMODESWI])
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, ROOT_META, 1)
        assert await dm.read_cap_csr(CSR_DPC) == (here[0], 0, 0)
        await _write_int_csr(dm, CSR_DPC, here[0] + 4)
        assert await _read_int_csr(dm, CSR_DPC) == here[0] + 4
        await _write_int_csr(dm, CSR_DPC, here[0])
        await dm.exec_progbuf([INSN_YMODESWY])
        assert await dm.read_cap_csr(CSR_DPC) == here
        # Entry from Integer Pointer Mode: halt the hart at reset, where it
        # runs under the root with P set. The reset puts Debug Mode back in
        # Integer Pointer Mode; switched, it reads dpc whole, P included.
        await dm.dtm.write(
            DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ | DMCONTROL_NDMRESET
        )
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
        await dm.wait_status(DMSTATUS_ALLHALTED)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        await dm.ack_havereset()
        assert await dm.read_cap_csr(CSR_DROOTC) == (0, ROOT_META, 1)
        await dm.exec_progbuf([INSN_YMODESWY])
        reset_dpc = await dm.read_cap_csr(CSR_DPC)
        log.info(
            f"hybrid: dpc at a halt at reset: {reset_dpc[0]:#x} "
            f"meta {reset_dpc[1]:#x} tag {reset_dpc[2]}"
        )
        assert reset_dpc[1:] == (ROOT_META, 1), f"dpc {reset_dpc}"
        assert dpc[1] == PROGRAM_PCC_META

    async def _set_ddata(dm: DebugModule, addr: int, meta: int, tag: int) -> None:
        for idx, word in enumerate(
            (addr & 0xFFFF_FFFF, addr >> 32, meta & 0xFFFF_FFFF, meta >> 32)
        ):
            await dm.dtm.write(DM_DATA0 + idx, word)
        await dm.dtm.write(DM_DATA10, tag & 1)

    async def _get_ddata(dm: DebugModule) -> tuple[int, int, int]:
        words = [await dm.dtm.read(DM_DATA0 + idx) for idx in range(4)]
        tag = (await dm.dtm.read(DM_DATA10)) & 1
        return (words[0] | (words[1] << 32), words[2] | (words[3] << 32), tag)

    async def _check_postexec_full_ddata(dm: DebugModule) -> None:
        """Exercise transfer=1 + postexec=1 for aarsize 2/3/4, faults, and autoexec."""
        s2 = 18
        saved_s2 = await dm.read_cap_gpr(s2)
        try:
            await dm.write_cap_gpr(s2, ADDR_B, NO_ASR_META, 1)
            # write=1, postexec=1 (aarsize 3 and 4): a0 writes narrowed/untagged
            # value to S0; progbuf reads full capability from ddata into S1, then
            # writes full capability from s2 back into ddata.
            await dm.write_progbuf([csrr(S1, 0x7B4), csrw(0x7B4, s2), INSN_EBREAK])
            for aarsize, exp_s0 in (
                (3, (ADDR_A, 0, 0)),
                (4, (ADDR_A, ROOT_META, 0)),
            ):
                await dm.write_gpr(S0, 0)
                await dm.write_gpr(S1, 0)
                await _set_ddata(dm, ADDR_A, ROOT_META, 1)
                cmd = (
                    (aarsize << 20)
                    | (1 << 18)
                    | (1 << 17)
                    | (1 << 16)
                    | (GPR_REGNO_BASE + S0)
                )
                await dm.command(cmd)
                assert await _get_ddata(dm) == (ADDR_B, NO_ASR_META, 1), (
                    f"write=1 aarsize={aarsize} ddata"
                )
                assert await dm.read_cap_gpr(S0) == exp_s0, (
                    f"write=1 aarsize={aarsize} s0"
                )
                assert await dm.read_cap_gpr(S1) == (ADDR_A, ROOT_META, 1), (
                    f"write=1 aarsize={aarsize} s1"
                )

            # write=0 (aarsize 2, 3, and 4) with postexec=0 and read-only
            # postexec=1: a0 updates only arg0 and leaves the other words intact.
            before_hi = 0x1122_3344
            before_addr = (before_hi << 32) | 0x5566_7788
            narrow_addr = (before_hi << 32) | (ADDR_A & 0xFFFF_FFFF)
            wrap_meta = (
                (ROOT_META & ~((1 << 27) - 1))
                | (1 << 26)
                | (0x600 << 3)
                | 2
                | (1 << 14)
            )
            await dm.write_progbuf([csrr(S1, 0x7B4), INSN_EBREAK])
            for postexec in (False, True):
                for aarsize, exp_val in (
                    (2, (narrow_addr, NO_ASR_META, 1)),
                    (3, (ADDR_A, NO_ASR_META, 1)),
                    (4, (ADDR_A, ROOT_META, 1)),
                ):
                    await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
                    await dm.write_gpr(S1, 0)
                    await _set_ddata(dm, before_addr, NO_ASR_META, 1)
                    cmd = (
                        (aarsize << 20)
                        | (int(postexec) << 18)
                        | (1 << 17)
                        | (GPR_REGNO_BASE + S0)
                    )
                    await dm.command(cmd)
                    assert await _get_ddata(dm) == exp_val, (
                        f"write=0 postexec={postexec} aarsize={aarsize} ddata"
                    )
                    if postexec:
                        assert await dm.read_cap_gpr(S1) == exp_val, (
                            f"write=0 postexec=1 aarsize={aarsize} s1"
                        )
            # A size-4 helper read supplies tag 0 and leaves data10 unchanged.
            await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
            await _set_ddata(dm, before_addr, NO_ASR_META, 1)
            assert await dm.read_cap_gpr(S0, tagged=False) == (ADDR_A, ROOT_META, 0)
            assert await dm.dtm.read(DM_DATA10) & 1 == 1

            # Composite recheck after a partial register read: malformed or
            # above-root combinations keep data10=1 over DMI but offer tag 0.
            for aarsize, init_addr, init_meta, reg_cap, exp_addr, exp_meta in (
                (
                    2,
                    before_addr,
                    MALFORMED_META,
                    (ADDR_A, ROOT_META, 1),
                    narrow_addr,
                    MALFORMED_META,
                ),
                (
                    4,
                    before_addr,
                    NO_ASR_META,
                    (ADDR_A, MALFORMED_META, 0),
                    ADDR_A,
                    MALFORMED_META,
                ),
                (
                    2,
                    0xFFFF_FFFF_FFFF_3002,
                    wrap_meta,
                    (0x0000_0000_FFFF_F002, ROOT_META, 1),
                    0xFFFF_FFFF_FFFF_F002,
                    wrap_meta,
                ),
                (
                    3,
                    0x0000_0000_0000_3002,
                    wrap_meta,
                    (0xFFFF_FFFF_FFFF_F002, ROOT_META, 1),
                    0xFFFF_FFFF_FFFF_F002,
                    wrap_meta,
                ),
            ):
                await dm.write_cap_gpr(S0, *reg_cap)
                await dm.write_gpr(S1, 0)
                await _set_ddata(dm, init_addr, init_meta, 1)
                cmd = (aarsize << 20) | (1 << 18) | (1 << 17) | (GPR_REGNO_BASE + S0)
                await dm.command(cmd)
                assert await _get_ddata(dm) == (exp_addr, exp_meta, 1), (
                    f"composite aarsize={aarsize} ddata"
                )
                assert await dm.read_cap_gpr(S1) == (exp_addr, exp_meta, 0), (
                    f"composite aarsize={aarsize} s1"
                )

            # write=0, postexec=1 (aarsize 2, 3, and 4) with a program-buffer
            # read and full capability write.
            await dm.write_progbuf([csrr(S1, 0x7B4), csrw(0x7B4, s2), INSN_EBREAK])
            for aarsize, exp_s1 in (
                (2, (narrow_addr, NO_ASR_META, 1)),
                (3, (ADDR_A, NO_ASR_META, 1)),
                (4, (ADDR_A, ROOT_META, 1)),
            ):
                await dm.write_cap_gpr(S0, ADDR_A, ROOT_META, 1)
                await dm.write_gpr(S1, 0)
                await _set_ddata(dm, before_addr, NO_ASR_META, 1)
                cmd = (aarsize << 20) | (1 << 18) | (1 << 17) | (GPR_REGNO_BASE + S0)
                await dm.command(cmd)
                assert await _get_ddata(dm) == (ADDR_B, NO_ASR_META, 1), (
                    f"write=0 aarsize={aarsize} ddata"
                )
                assert await dm.read_cap_gpr(S1) == exp_s1, (
                    f"write=0 aarsize={aarsize} s1"
                )

            # Faulting postexec after aarsize=3, write=1: S1 still receives the
            # full capability before the illegal instruction traps with cmderr=3.
            await dm.write_gpr(S0, 0)
            await dm.write_gpr(S1, 0)
            await _set_ddata(dm, ADDR_A, ROOT_META, 1)
            await dm.write_progbuf([csrr(S1, 0x7B4), 0x0000_0000])
            cmd = (3 << 20) | (1 << 18) | (1 << 17) | (1 << 16) | (GPR_REGNO_BASE + S0)
            await dm.command(cmd, expect=CMDERR_EXCEPTION)
            await dm.clear_cmderr()
            assert await _get_ddata(dm) == (ADDR_A, ROOT_META, 1)
            assert await dm.read_cap_gpr(S0) == (ADDR_A, 0, 0)
            assert await dm.read_cap_gpr(S1) == (ADDR_A, ROOT_META, 1)

            # Autoexec on data0 with aarsize=3, write=1, postexec=1.
            # Keep command_q primed (no DM_COMMAND writes before the trigger).
            await dm.write_progbuf([csrr(S1, 0x7B4), csrw(0x7B4, s2), INSN_EBREAK])
            await _set_ddata(dm, ADDR_A, ROOT_META, 1)
            await dm.command(cmd)  # prime command_q
            addr_auto = ADDR_A + 0x100
            await _set_ddata(dm, addr_auto & ~0xFFFF_FFFF, ROOT_META, 1)
            await dm.dtm.write(DM_ABSTRACTAUTO, 1)
            await dm.dtm.write(DM_DATA0, addr_auto & 0xFFFF_FFFF)
            await dm.wait_command()
            await dm.dtm.write(DM_ABSTRACTAUTO, 0)
            assert await dm.cmderr() == 0
            assert await _get_ddata(dm) == (ADDR_B, NO_ASR_META, 1)
            assert await dm.read_cap_gpr(S0) == (addr_auto, 0, 0)
            assert await dm.read_cap_gpr(S1) == (addr_auto, ROOT_META, 1)

            # Autoexec on progbuf0 with aarsize=3, write=0, postexec=1.
            read_cmd = (3 << 20) | (1 << 18) | (1 << 17) | (GPR_REGNO_BASE + S0)
            await dm.write_cap_gpr(S0, addr_auto, ROOT_META, 1)
            await dm.write_progbuf([csrr(S1, 0x7B4), csrw(0x7B4, s2), INSN_EBREAK])
            await dm.command(read_cmd)  # prime command_q
            await _set_ddata(dm, 0, NO_ASR_META, 1)
            await dm.dtm.write(DM_ABSTRACTAUTO, 1 << 16)
            await dm.dtm.write(DM_PROGBUF0, csrr(S1, 0x7B4))
            await dm.wait_command()
            await dm.dtm.write(DM_ABSTRACTAUTO, 0)
            assert await dm.cmderr() == 0
            assert await _get_ddata(dm) == (ADDR_B, NO_ASR_META, 1)
            assert await dm.read_cap_gpr(S1) == (addr_auto, NO_ASR_META, 1)

            # Autoexec on progbuf0 with aarsize=4, write=1, postexec=1.
            write4_cmd = (
                (4 << 20) | (1 << 18) | (1 << 17) | (1 << 16) | (GPR_REGNO_BASE + S0)
            )
            await dm.write_progbuf([csrr(S1, 0x7B4), csrw(0x7B4, s2), INSN_EBREAK])
            for init_tag in (1, 0):
                await _set_ddata(dm, ADDR_A, ROOT_META, 1)
                await dm.command(write4_cmd)  # prime command_q
                await _set_ddata(dm, addr_auto, ROOT_META, init_tag)
                await dm.dtm.write(DM_ABSTRACTAUTO, 1 << 16)
                await dm.dtm.write(DM_PROGBUF0, csrr(S1, 0x7B4))
                await dm.wait_command()
                await dm.dtm.write(DM_ABSTRACTAUTO, 0)
                assert await dm.cmderr() == 0
                assert await _get_ddata(dm) == (ADDR_B, NO_ASR_META, 1)
                assert await dm.read_cap_gpr(S0) == (addr_auto, ROOT_META, 0)
                assert await dm.read_cap_gpr(S1) == (addr_auto, ROOT_META, init_tag)
        finally:
            await dm.dtm.write(DM_ABSTRACTAUTO, 0)
            await dm.write_cap_gpr(s2, *saved_s2)

    @cocotb.test()
    @takes_last_edge
    async def test_debug_rvy_postexec_full_ddata(dut: Any) -> None:
        """Full-hart JTAG check: transfer=1 + postexec=1 moves full capabilities in progbuf."""
        start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
        start_cpu_clock(dut)
        cocotb.start_soon(generate_divided_clock(dut))
        log = cocotb.log

        jtag = JtagDriver(dut, half_period=4)
        await _reset(dut)
        await jtag.reset()
        dtm = Dtm(jtag, idle_cycles=0)
        dtm.trace = os.environ.get("FROST_DMI_TRACE") == "1"
        assert await dtm.idcode() == FROST_IDCODE
        dm = DebugModule(dtm, log)
        await dm.activate()
        # Halt out of ndmreset so this check does not depend on the BRAM program.
        await dm.dtm.write(
            DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ | DMCONTROL_NDMRESET
        )
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
        await dm.wait_status(DMSTATUS_ALLHALTED)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        await dm.ack_havereset()

        # Check in the reset Debug Mode pointer mode (Capability Pointer Mode on
        # purecap, Integer Pointer Mode on hybrid), then also in Capability
        # Pointer Mode on hybrid.
        await _check_postexec_full_ddata(dm)
        if RVY_HYBRID:
            await dm.exec_progbuf([INSN_YMODESWY])
            await _check_postexec_full_ddata(dm)

else:

    @cocotb.test()
    async def test_debug_rvy_needs_an_rvy_build(dut: Any) -> None:
        """Without RVY there is nothing to test here; say so and pass."""
        cocotb.log.info(
            "FROST_RVY is not set: capability-wide debug access does not exist"
        )
