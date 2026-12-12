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

"""Drive RISC-V External Debug 0.13.2 checks through platform_top's JTAG TAP."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, Timer

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.debug.jtag_dtm import (
    ABSTRACTCS_BUSY,
    CMDERR_BUSY,
    CMDERR_HALT_RESUME,
    CMDERR_NONE,
    CMDERR_NOT_SUPPORTED,
    DCSR_CAUSE_HALTREQ,
    DCSR_CAUSE_MASK,
    DCSR_CAUSE_SHIFT,
    DM_ABSTRACTCS,
    DM_COMMAND,
    DM_DATA0,
    DM_DATA1,
    DM_DMCONTROL,
    DM_PROGBUF0,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_NDMRESET,
    DMCONTROL_RESUMEREQ,
    DMSTATUS_ALLHALTED,
    DMSTATUS_ALLHAVERESET,
    DMSTATUS_ALLRUNNING,
    DMSTATUS_ALLUNAVAIL,
    INSN_EBREAK,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
)
from encoders.instruction_encode import enc_b, enc_j

BOOT_ADDR = 0x1000
READ_X5 = 0x0032_1005
POSTEXEC_ONLY = 0x0004_0000


class KnownMismatchError(AssertionError):
    """Only the reproduced result satisfies a test's expect_error marker."""


def _check(field: str, actual: int, expected: int, *, known: int) -> None:
    message = f"{field}={actual:#x}, expected {expected:#x}"
    if actual == known:
        raise KnownMismatchError(message)
    assert actual == expected, message


async def _start(dut: Any, *, halt: bool = True) -> DebugModule:
    """Boot a marker instruction and a self-loop, then connect the debugger."""
    jtag = JtagDriver(dut, half_period=1)
    dut.i_instr_mem_en.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_external_interrupt.value = 0
    dut.i_uart_rx_valid.value = 0
    dut.i_rst.value = 1
    dut.i_power_on_rst.value = 1
    await Timer(1, unit="ps")
    Clock(dut.i_clk, 10, unit="ns").start()
    Clock(dut.i_clk_div4, 40, unit="ns").start()
    await ClockCycles(dut.i_clk_div4, 4)
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk_div4, 4)
    await program_bram_image(
        dut, [(BOOT_ADDR, addi(5, 0, 0x5A)), (BOOT_ADDR + 4, enc_j(0, 0))]
    )
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=3))
    dm.dtm.trace = os.environ.get("FROST_DMI_TRACE") == "1"
    await dm.activate()
    status = await dm.wait_status(DMSTATUS_ALLRUNNING)
    assert not status & (DMSTATUS_ALLHALTED | DMSTATUS_ALLUNAVAIL)
    if halt:
        await dm.halt()
    return dm


@cocotb.test(expect_error=KnownMismatchError)
async def test_l1_halt_overrides_resume(dut: Any) -> None:
    """L1 (§3.12.2) ignores resumereq when haltreq is also set."""
    dm = await _start(dut)
    before = await dm.dmstatus()
    ack = 0b11 << 16  # allresumeack and anyresumeack survive a quick re-halt
    assert before & DMSTATUS_ALLHALTED and not before & ack
    control = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ | DMCONTROL_RESUMEREQ
    await dm.dtm.write(DM_DMCONTROL, control)
    for _ in range(8):
        status = await dm.dmstatus()
        if status & ack:
            break
        assert status & DMSTATUS_ALLHALTED
    cocotb.log.info(
        f"L1 dmstatus={before:#010x} dmcontrol<={control:#010x} "
        f"dmstatus={status:#010x} resumeack={(status & ack) >> 16:#04b}"
    )
    _check("L1 resumeack", (status & ack) >> 16, 0, known=0b11)


@cocotb.test(expect_error=KnownMismatchError)
async def test_l2_narrow_read_preserves_data1(dut: Any) -> None:
    """L2 (§3.6 Table 3.1 and §3.6.1.1) limits a 32-bit read to data0."""
    dm = await _start(dut)
    await dm.write_gpr(5, 0x1122_3344_5566_7788)
    # A stale data0 from the write would also equal the expected result.
    await dm.dtm.write(DM_DATA0, 0)
    await dm.dtm.write(DM_DATA1, 0xDEAD_BEEF)
    assert await dm.dtm.read(DM_DATA1) == 0xDEAD_BEEF
    err = await dm.command(0x0022_1005)
    lo = await dm.dtm.read(DM_DATA0)
    hi = await dm.dtm.read(DM_DATA1)
    cocotb.log.info(
        f"L2 data1<=0xdeadbeef command<=0x00221005 cmderr={err} "
        f"data0={lo:#010x} data1={hi:#010x}"
    )
    assert lo == 0x5566_7788
    _check("L2 data1", hi, 0xDEAD_BEEF, known=0x1122_3344)


async def _start_countdown(dm: DebugModule) -> None:
    # Leave several complete DMI scans between starting the loop and ebreak.
    await dm.write_gpr(5, 1024)
    await dm.write_progbuf(
        [addi(5, 5, -1), enc_b(0, 5, 1, -4), INSN_EBREAK]  # bnez x5, -4
    )
    assert await dm.cmderr() == CMDERR_NONE
    await dm.dtm.write(DM_COMMAND, POSTEXEC_ONLY)
    cs = await dm.abstractcs()
    cocotb.log.info(
        f"command<={POSTEXEC_ONLY:#010x} before access abstractcs={cs:#010x}"
    )
    assert cs & ABSTRACTCS_BUSY, "countdown did not stay busy"


async def _finish_countdown(dm: DebugModule) -> int:
    cs = await dm.abstractcs()
    assert cs & ABSTRACTCS_BUSY, "access missed the busy window"
    # Only the value once busy clears is defined (§3.12.6).
    err = await dm.wait_command()
    if err:
        await dm.clear_cmderr()
    count = await dm.read_gpr(5)
    cocotb.log.info(
        f"after access abstractcs={cs:#010x} completed cmderr={err} x5={count}"
    )
    assert count == 0, "program did not finish the countdown"
    return err


@cocotb.test()
async def test_countdown_controls(dut: Any) -> None:
    """The loop succeeds alone, and a data read during it reports busy."""
    dm = await _start(dut)
    await _start_countdown(dm)
    assert await _finish_countdown(dm) == CMDERR_NONE
    await _start_countdown(dm)
    await dm.dtm.read(DM_DATA0)
    assert await _finish_countdown(dm) == CMDERR_BUSY


@cocotb.test(expect_error=KnownMismatchError)
async def test_l3_abstractcs_write_while_busy(dut: Any) -> None:
    """L3 (§3.12.6) reports a busy error even for a write of zero."""
    dm = await _start(dut)
    await _start_countdown(dm)
    await dm.dtm.write(DM_ABSTRACTCS, 0)
    cocotb.log.info("L3 abstractcs<=0")
    _check("L3 cmderr", await _finish_countdown(dm), CMDERR_BUSY, known=CMDERR_NONE)


@cocotb.test(expect_error=KnownMismatchError)
async def test_l4_progbuf_read_while_busy(dut: Any) -> None:
    """L4 (§§3.12.6, 3.12.12) reports a busy error on program buffer reads."""
    dm = await _start(dut)
    await _start_countdown(dm)
    word = await dm.dtm.read(DM_PROGBUF0)
    cocotb.log.info(f"L4 progbuf0={word:#010x}")
    _check("L4 cmderr", await _finish_countdown(dm), CMDERR_BUSY, known=CMDERR_NONE)


@cocotb.test(expect_error=KnownMismatchError)
async def test_l5_command_reads_zero(dut: Any) -> None:
    """L5 (§3.12.7 and Table 1.2) reads both write-only fields as zero."""
    dm = await _start(dut)
    err = await dm.command(READ_X5)
    value = await dm.dtm.read(DM_COMMAND)
    cocotb.log.info(f"L5 command<={READ_X5:#010x} cmderr={err} command={value:#010x}")
    _check("L5 command", value, 0, known=READ_X5)


@cocotb.test(expect_error=KnownMismatchError)
async def test_l6_unsupported_option_while_running(dut: Any) -> None:
    """L6 (§§3.6, 3.12.6) reports an unsupported option in either hart state."""
    dm = await _start(dut, halt=False)
    postincrement = READ_X5 | (1 << 19)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLRUNNING and not status & DMSTATUS_ALLUNAVAIL
    await dm.dtm.write(DM_COMMAND, postincrement)
    running = await dm.wait_command()
    await dm.clear_cmderr()
    assert await dm.cmderr() == CMDERR_NONE
    plain = await dm.command(READ_X5, expect=CMDERR_HALT_RESUME)
    await dm.clear_cmderr()
    await dm.halt()
    halted = await dm.command(postincrement, expect=CMDERR_NOT_SUPPORTED)
    cocotb.log.info(
        f"L6 dmstatus={status:#010x} command<={postincrement:#010x} "
        f"running cmderr={running} plain running={plain} postincrement halted={halted}"
    )
    _check("L6 cmderr", running, CMDERR_NOT_SUPPORTED, known=CMDERR_HALT_RESUME)


@cocotb.test(expect_error=KnownMismatchError)
async def test_halt_out_of_reset_dpc(dut: Any) -> None:
    """Reset (§§3.2, 4.5, 4.8.2) must halt before executing at BOOT_ADDR."""
    dm = await _start(dut)
    # Verify the boot instruction ran and the ordinary halt saved the loop PC.
    loop_pc = await dm.read_dpc()
    assert loop_pc == BOOT_ADDR + 4
    assert await dm.read_gpr(5) == 0x5A
    await dm.resume()
    await dm.ack_havereset()
    assert not (await dm.dmstatus()) & DMSTATUS_ALLHAVERESET

    # Only dmcontrol accesses are defined while ndmreset is asserted.
    halt = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ
    await dm.ndmreset(True)
    await dm.dtm.write(DM_DMCONTROL, halt | DMCONTROL_NDMRESET)
    await dm.dtm.write(DM_DMCONTROL, halt)
    status = await dm.wait_status(DMSTATUS_ALLHALTED)
    assert status & DMSTATUS_ALLHAVERESET
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    dpc = await dm.read_dpc()
    cause = (await dm.read_dcsr() & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    cocotb.log.info(
        f"Reset BOOT_ADDR={BOOT_ADDR:#x} normal dpc={loop_pc:#x} "
        f"dmstatus={status:#010x} dcsr.cause={cause} dpc={dpc:#x}"
    )
    assert cause == DCSR_CAUSE_HALTREQ
    _check("reset dpc", dpc, BOOT_ADDR, known=0)
