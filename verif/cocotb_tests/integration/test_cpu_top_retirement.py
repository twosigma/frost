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

"""Check precise debug entry and timer interrupt progress at retirement."""

from typing import Any, Literal

import cocotb
from cocotb_tests.integration.test_cpu_top import (
    System,
    _jal_x0,
    addi,
    csr,
    store,
    trap_program,
)


async def _check_boot_halt(
    dut: Any, trigger: Literal["reset", "release", "fetch"]
) -> None:
    """Halt before retirement and resume at the boot PC without editing DPC."""
    s = System(dut, boot=0x1000)
    cpu = dut.hart.cpu_inst
    # A self-loop at each possible target distinguishes a bad resume from a
    # fetch fault. Use the normal debug park and resume addresses.
    for pc in (0, s.boot, 0x17C00):
        s.program([_jal_x0(0)], pc)
    s.program([0x7B200073], 0x17C38)  # DRET
    await s.reset(haltreq=trigger == "reset")
    fetch_due = None
    if trigger == "fetch":
        for _ in range(100):
            assert not int(cpu.rob_commit_valid_raw.value)
            await s.step()
            if s.transactions:
                _, kind, addr, _, _, prot = s.transactions[0]
                assert kind == "read" and addr == s.boot and prot & 4
                fetch_due = s.reads[0][0]
                break
        else:
            raise AssertionError("boot fetch was not accepted")
    if trigger != "reset":
        dut.i_dbg_haltreq.value = 1
    for _ in range(100):
        assert not int(cpu.rob_commit_valid_raw.value)
        await s.step()
        if int(dut.o_dbg_parked.value):
            break
    else:
        raise AssertionError("halt did not park the hart")
    if fetch_due is not None:
        assert s.cycle < fetch_due, "boot fetch returned before the hart parked"

    dpc = int(cpu.csr_dpc.value)
    dut._log.info("Parked before retirement at cycle %d, DPC=%#x", s.cycle, dpc)
    dut.i_dbg_haltreq.value = 0
    dut.i_dbg_go_addr.value = 0x17C38
    dut.i_dbg_go.value = 1
    target = None
    for _ in range(1000):
        go_taken = int(dut.o_dbg_go_taken.value)
        if int(cpu.dret_taken.value):
            target = int(cpu.trap_target.value)
            dut._log.info("DRET at cycle %d, target=%#x", s.cycle + 1, target)
        await s.step()
        if go_taken:  # Hold GO through the acceptance edge.
            dut.i_dbg_go.value = 0
        assert not int(dut.o_dbg_cmd_err.value)
        if not int(dut.o_debug_mode.value) and int(dut.o_debug_commit_valid.value):
            pc = int(dut.o_debug_commit_pc.value)
            dut._log.info(
                "First resumed PC=%#x at cycle %d, boot=%#x", pc, s.cycle, s.boot
            )
            assert dpc == target == pc == s.boot
            return
    raise AssertionError("DRET did not resume execution")


@cocotb.test()
async def halt_before_first_retirement(dut: Any) -> None:
    """Request a halt on reset release, before the first instruction retires."""
    await _check_boot_halt(dut, "release")


@cocotb.test()
async def halt_during_reset(dut: Any) -> None:
    """Hold the halt request across reset and resume at the sampled boot PC."""
    await _check_boot_halt(dut, "reset")


@cocotb.test()
async def halt_during_boot_fetch(dut: Any) -> None:
    """Halt between acceptance of the first instruction read and its response."""
    await _check_boot_halt(dut, "fetch")


@cocotb.test()
async def lr_store_jump_timer_progress(dut: Any) -> None:
    """Check that a warm LR.D, SD and JAL loop services a held MTIP."""
    s = System(dut, boot=0x80000000)
    cpu = dut.hart.cpu_inst
    trap = cpu.trap_unit_inst
    setup = [
        # trap_program leaves a0 pointing at mtvec (boot + 0x100).
        addi(10, 10, 0x100),  # a0 = boot + 0x200
        addi(11, 10, 64),  # different cached line
        addi(12, 0, 128),  # store data independent of LR
        csr(0, 12, 0x304),  # mie.MTIE
        csr(0, 8, 0x300, 6),  # csrsi mstatus, MIE
    ]
    loop = [
        0x100532AF,  # lr.d t0, (a0)
        store(12, 11, 0, 3),  # sd a2, 0(a1)
        _jal_x0(-8),  # jal x0, -8
    ]
    lr = trap_program(s, setup + loop) + 4 * len(setup)
    await s.reset()
    warm = 0
    for _ in range(5000):
        await s.step()
        assert not int(cpu.trap_taken.value)
        if int(cpu.head_valid.value) and int(cpu.rob_trap_pc.value) == lr:
            if warm >= 8 and int(cpu.trap_amo_shield.value):
                break
            warm += int(cpu.rob_commit_valid_raw.value)
    else:
        raise AssertionError("loop did not reach a warm shielded LR")

    dut.i_interrupts.value = 2  # MTIP
    # The protected LR may finish. The following SD and JAL must not
    # retire under its shield, even together on the very next cycle.
    armed_at = retired_at = None
    for _ in range(5000):
        await s.step()
        if not int(trap.m_take_armed_q.value):
            assert armed_at is None, "MTIP disarmed without a take"
            continue
        assert int(trap.m_int_eligible.value)
        if armed_at is None:
            armed_at = s.cycle
        if int(cpu.trap_taken.value):
            assert not int(cpu.rob_commit_valid_raw.value)
            assert retired_at is not None and s.cycle == retired_at + 1
            dut._log.info(
                "MTIP armed at %d, LR retired at %d, MTIP taken at %d",
                armed_at + 1,
                retired_at + 1,
                s.cycle + 1,
            )
            assert await s.until_write(0x40000010) == (1 << 63) | 7  # mcause
            assert await s.until_write(0x40000018) == lr + 4  # mepc points at SD
            return
        assert retired_at is None, "MTIP missed the boundary after LR"
        assert int(cpu.trap_amo_shield.value)
        if int(cpu.rob_commit_valid_raw.value):
            assert int(cpu.rob_trap_pc.value) == lr
            assert not int(cpu.rob_commit_2_valid_raw.value)
            assert int(cpu.sq_committed_empty_for_trap.value)
            retired_at = s.cycle
    raise AssertionError(f"MTIP timed out: {armed_at=} {retired_at=}")


async def _check_timer_before_wfi(dut: Any, op: Literal["SC.D", "AMOADD.D"]) -> None:
    """Observe one protected write and a precise interrupt in each memory region."""
    for boot in (0x80000000, 0x1000):
        s = System(dut, boot=boot)
        cpu = dut.hart.cpu_inst
        setup = [
            addi(10, 10, 0x100),  # a0 = boot + 0x200
            addi(12, 0, 128),
            csr(0, 12, 0x304),  # mie.MTIE
            csr(0, 8, 0x300, 6),  # csrsi mstatus, MIE
        ]
        if op == "SC.D":
            setup.append(0x100532AF)  # lr.d t0, (a0)
            atomic = 0x18C5332F  # sc.d t1, a2, (a0)
            expected = 128
        else:
            atomic = 0x00C5332F  # amoadd.d t1, a2, (a0)
            s.memory[boot + 0x200] = 7
            expected = 7 + 128
        pc = trap_program(s, setup + [atomic, 0x10500073]) + 4 * len(setup)
        await s.reset()
        for _ in range(5000):
            await s.step()
            if (
                int(cpu.head_valid.value)
                and int(cpu.rob_trap_pc.value) == pc
                and int(cpu.amo_at_head_shield_q.value)
            ):
                break
        else:
            raise AssertionError(f"{op} did not reach the protected head")

        dut.i_interrupts.value = 2
        retired = writes = 0
        for _ in range(5000):
            await s.step()
            if op == "SC.D":
                writes += int(dut.hart.coherent_sc_write_done.value)
            elif int(cpu.amo_mem_write_done.value):
                writes += 1
                assert int(cpu.amo_mem_write_data.value) == expected
            if int(cpu.rob_commit_valid_raw.value):
                assert int(cpu.rob_trap_pc.value) == pc
                assert not int(cpu.rob_commit_2_valid_raw.value)
                retired += 1
            if int(cpu.trap_taken.value):
                assert not int(cpu.rob_commit_valid_raw.value)
                break
        else:
            raise AssertionError(f"pending MTIP did not follow {op}")
        assert retired == 1
        if boot == 0x1000:
            assert [v for _, addr, v in s.effects if addr == boot + 0x200] == [expected]
        if boot == 0x80000000 or op == "AMOADD.D":
            assert writes == 1
        assert await s.until_write(0x40000010) == (1 << 63) | 7
        assert await s.until_write(0x40000018) == pc + 4


@cocotb.test()
async def timer_during_sc_before_wfi(dut: Any) -> None:
    """Allow one successful SC, then take MTIP before the following WFI."""
    await _check_timer_before_wfi(dut, "SC.D")


@cocotb.test()
async def timer_during_amoadd_before_wfi(dut: Any) -> None:
    """Complete AMOADD.D exactly once, then take MTIP at the following WFI."""
    await _check_timer_before_wfi(dut, "AMOADD.D")
