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

"""Trap arbitration, delegation, counter overflow and committed-store drain checks."""

from itertools import combinations, product
from random import Random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.clock_start import start_clock_low
from config import RVY


MSTATUS_MIE = 1 << 3
MIE_MEIE = 1 << 11
MIE_MTIE = 1 << 7
MIE_SEIE = 1 << 9
MIE_STIE = 1 << 5
MIE_SSIE = 1 << 1
INTERRUPT_MTIP = 0b010
MCAUSE_MTI = (1 << 63) | 7
EXC_MEM_REPLAY = 24  # riscv_pkg::ExcMemReplay
PRIV_U = 0
PRIV_S = 1
PRIV_M = 3


def _drive_defaults(dut: Any) -> None:
    dut.i_pipeline_stall.value = 0
    dut.i_csr_irq_update.value = 0
    dut.i_sq_committed_empty.value = 1
    dut.i_mstatus.value = 0
    dut.i_mie.value = 0
    dut.i_mtvec.value = 0x1000
    dut.i_mepc.value = 0x2000
    dut.i_stvec.value = 0x5000
    dut.i_sepc.value = 0x6000
    dut.i_mstatus_mie_direct.value = 0
    dut.i_sstatus_sie_direct.value = 0
    dut.i_mideleg_s.value = 0
    dut.i_mideleg_lcof.value = 0
    dut.i_medeleg.value = 0
    dut.i_priv.value = PRIV_M
    dut.i_interrupts.value = 0
    dut.i_s_pending.value = 0
    dut.i_lcof_pending.value = 0
    dut.i_exception_valid.value = 0
    dut.i_exception_cause.value = 0
    if RVY:
        dut.i_exception_pcc_fault.value = 0
    dut.i_exception_tval.value = 0
    dut.i_exception_tval_pm_mode.value = 0
    dut.i_exception_tval_virt.value = 0
    dut.i_exception_assist.value = 0
    dut.i_exception_next_pc.value = 0
    dut.i_exception_pc.value = 0x3000
    dut.i_interrupt_pc.value = 0x4000
    dut.i_mret_start.value = 0
    dut.i_sret_start.value = 0
    dut.i_wfi_start.value = 0
    dut.i_amo_at_head.value = 0
    dut.i_device_read_at_head.value = 0
    # Debug Mode inputs: idle unless a test drives them.
    dut.i_debug_mode.value = 0
    dut.i_dbg_haltreq.value = 0
    dut.i_dbg_step_req.value = 0
    dut.i_dbg_step_armed.value = 0
    dut.i_dbg_go.value = 0
    dut.i_dbg_go_target.value = 0
    dut.i_dcsr_ebreak.value = 0
    dut.i_dpc.value = 0
    dut.i_dret_start.value = 0


async def _reset(dut: Any) -> None:
    _drive_defaults(dut)
    dut.i_rst.value = 1
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_mret_defers_registered_timer_interrupt(dut: Any) -> None:
    """A pending timer interrupt waits while MRET is in flight."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP

    # Latch a timer interrupt while the trap unit is stalled, so the pending
    # latch is already set when MRET reaches the trap unit.
    dut.i_pipeline_stall.value = 1
    await RisingEdge(dut.i_clk)

    dut.i_pipeline_stall.value = 0
    dut.i_mret_start.value = 1
    await Timer(1, unit="ns")

    assert int(dut.o_trap_taken.value) == 0
    assert int(dut.o_mret_taken.value) == 1
    assert int(dut.o_trap_target.value) == 0x2000

    await RisingEdge(dut.i_clk)
    dut.i_mret_start.value = 0
    dut.i_priv.value = PRIV_U
    dut.i_mstatus_mie_direct.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 0

    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    # The latch held the timer interrupt across the MRET inhibit, so it is
    # eligible as soon as the inhibit lifts, a cycle before a re-latch would
    # be (in U-mode a machine interrupt is enabled regardless of
    # mstatus.MIE). In the full core, cpu_ooo seeds interrupt_resume_pc with
    # the MRET target when the MRET is taken, so this take saves that target
    # as mepc. The eligible cycle arms the take and raises o_trap_drain_wait
    # to hold commit; the trap is taken one cycle later.
    assert int(dut.o_trap_taken.value) == 0
    assert int(dut.o_trap_drain_wait.value) == 1

    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    # Machine timer interrupt: interrupt bit at XLEN-1 (bit 63), code 7.
    assert int(dut.o_trap_cause.value) == (1 << 63) | 7


@cocotb.test()
async def test_timer_interrupt_still_traps_without_mret(dut: Any) -> None:
    """A latched timer interrupt traps when no MRET is in flight."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP

    dut.i_pipeline_stall.value = 1
    await RisingEdge(dut.i_clk)
    dut.i_pipeline_stall.value = 0
    await Timer(1, unit="ns")

    # First eligible cycle arms the take (and holds commit via
    # o_trap_drain_wait); the trap is taken the following cycle.
    assert int(dut.o_trap_taken.value) == 0
    assert int(dut.o_trap_drain_wait.value) == 1

    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    assert int(dut.o_mret_taken.value) == 0
    # Machine timer interrupt: interrupt bit at XLEN-1 (bit 63), code 7.
    assert int(dut.o_trap_cause.value) == (1 << 63) | 7
    assert int(dut.o_trap_target.value) == 0x1000


def _check_retry_hold(dut: Any) -> None:
    """Check that a retry holds retirement and blocks other traps and returns."""
    assert dut.o_trap_drain_wait.value, "commit would reopen"
    assert not dut.o_trap_taken.value
    assert not dut.o_trap_or_xret_taken.value
    assert not dut.o_mret_taken.value and not dut.o_sret_taken.value
    assert not dut.o_dret_taken.value
    assert not dut.o_trap_save_m.value and not dut.o_trap_save_s.value
    assert not dut.o_trap_enter_d.value and not dut.o_assist_start.value


async def _timer_cycle(dut: Any, meip: int) -> tuple[int, int, int, int] | None:
    """Keep MTIP high and sample the settled trap decision before its rising edge."""
    dut.i_interrupts.value = INTERRUPT_MTIP | (meip << 2)
    await FallingEdge(dut.i_clk)
    entry = None
    dut._log.info(
        "MEIP=%d MTIP=1 SSIP=%d selected_M=%d eligible_M=%d armed_M=%d armed_S=%d take=%d",
        meip,
        int(dut.i_s_pending.value),
        int(dut.m_int_sel.value),
        int(dut.m_int_eligible.value),
        int(dut.m_take_armed_q.value),
        int(dut.s_take_armed_q.value),
        int(dut.o_trap_taken.value),
    )
    if int(dut.o_trap_taken.value):
        entry = (
            int(dut.o_trap_save_m.value),
            int(dut.o_trap_save_s.value),
            int(dut.o_trap_cause.value),
            int(dut.o_trap_target.value),
        )
        dut._log.info("save_M=%d save_S=%d cause=%#x target=%#x", *entry)
    elif dut.i_mstatus_mie_direct.value:
        _check_retry_hold(dut)
    await RisingEdge(dut.i_clk)
    return entry


@cocotb.test()
async def test_alternating_meip_cannot_starve_mtip(dut: Any) -> None:
    """A continuously eligible M interrupt must make progress as MEIP changes."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    dut.i_mie.value = MIE_MEIE | MIE_MTIE
    for meip in (1, 0):
        assert await _timer_cycle(dut, meip) is None
    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    for cycle, meip in enumerate((1, 0) * 8):
        entry = await _timer_cycle(dut, meip)
        if entry is not None:
            assert cycle < 4
            assert entry == (1, 0, MCAUSE_MTI, 0x1000)
            return

    # Check the very same pending timer can trap once MEIP stops changing.
    for _ in range(4):
        entry = await _timer_cycle(dut, 0)
        if entry is not None:
            assert entry == (1, 0, MCAUSE_MTI, 0x1000)
            raise AssertionError("no trap in 16 cycles until MEIP stopped")
    raise AssertionError("MTIP failed even with MEIP held low")


@cocotb.test()
@cocotb.parametrize(steady=["STI", "SSI", "LCOFI"])
async def test_alternating_seip_cannot_starve_stip(dut: Any, steady: str) -> None:
    """A delegated timer, software or overflow interrupt survives toggling SEIP."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    dut.i_priv.value = PRIV_U
    # i_s_pending and i_mideleg_s pack SEI, STI, SSI. LCOFI has its own wires.
    cause, pending = {"STI": (5, 2), "SSI": (1, 1), "LCOFI": (13, 0)}[steady]
    dut.i_mie.value = MIE_SEIE | (1 << cause)
    dut.i_mideleg_s.value = 4 | pending
    dut.i_mideleg_lcof.value = int(steady == "LCOFI")
    dut.i_lcof_pending.value = int(steady == "LCOFI")

    # If progress stops, keep the steady source unchanged for four control
    # cycles with SEIP low. A late take distinguishes starvation from a bad setup.
    for cycle in range(20):
        seip = int(cycle < 16 and cycle % 2 == 0)
        dut.i_s_pending.value = (seip << 2) | pending
        await FallingEdge(dut.i_clk)
        if dut.o_trap_taken.value:
            saved = int(dut.o_trap_cause.value)
            dut._log.info(
                "%s sample=%d SEIP=%d scause=%#x", steady, cycle + 1, seip, saved
            )
            assert dut.o_trap_save_s.value and not dut.o_trap_save_m.value
            assert saved == (1 << 63) | cause
            assert int(dut.o_trap_target.value) == 0x5000
            assert cycle < 4, (
                f"{steady} delayed until sample {cycle + 1} with alternating SEIP"
            )
            return
        _check_retry_hold(dut)
        await RisingEdge(dut.i_clk)
    raise AssertionError(f"{steady} failed even with SEIP held low")


async def _check_timer_at_withdrawal(
    dut: Any, supervisor: bool, contender: str
) -> None:
    """Drop the external level on the first armed edge with the timer still high."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    dut.i_priv.value = PRIV_U
    if supervisor:
        dut.i_mie.value = MIE_SEIE | MIE_STIE
        dut.i_mideleg_s.value = 0b110
        pending = dut.i_s_pending
        armed = dut.s_take_armed_q
        expected = (0, 1, (1 << 63) | 5, 0x5000)
    else:
        dut.i_mie.value = MIE_MEIE | MIE_MTIE | (MIE_SSIE if contender == "SSIP" else 0)
        dut.i_mideleg_s.value = int(contender == "SSIP")
        dut.i_s_pending.value = int(contender == "SSIP")
        pending = dut.i_interrupts
        armed = dut.m_take_armed_q
        expected = (1, 0, MCAUSE_MTI, 0x1000)

    # Register a head exception on the arming edge, so it competes with
    # the timer exactly when the higher-priority external level falls.
    exception = contender in ("exception", "pcc")
    dut.i_exception_cause.value = (
        2 if supervisor else 8
    )  # Illegal instruction or U ECALL.
    if contender == "pcc":
        dut.i_exception_cause.value = 12
        dut.i_exception_tval.value = 0x3002
        dut.i_exception_pcc_fault.value = 1
        dut.i_medeleg.value = 1 << 32
    pending.value = 0b110
    for cycle in range(2):
        dut.i_exception_valid.value = int(exception and cycle == 1)
        await FallingEdge(dut.i_clk)
        assert not dut.o_trap_taken.value
        # cpu_ooo registers this request for the following commit boundary.
        assert dut.o_trap_drain_wait.value
        await RisingEdge(dut.i_clk)

    pending.value = 0b010
    dut.i_exception_valid.value = 0
    await FallingEdge(dut.i_clk)
    assert armed.value
    assert int(dut.exception_pending.value) == int(exception)
    if contender == "SSIP":
        assert dut.s_take_armed_q.value
    _check_retry_hold(dut)
    if contender == "pcc":
        # Check the same boundary with each shield raised. The pending
        # PCC exception must win immediately, even on a timer retry.
        # Restore the inputs before the edge that records the new pick.
        for shield in (dut.i_amo_at_head, dut.i_device_read_at_head):
            shield.value = 1
            await Timer(1, unit="ns")
            assert dut.o_trap_taken.value and dut.o_trap_to_s.value
            assert dut.o_trap_save_s.value and not dut.o_trap_save_m.value
            assert not dut.o_trap_enter_d.value
            assert int(dut.o_trap_cause.value) == 32
            assert int(dut.o_trap_value.value) == 0
            assert int(dut.o_trap_pc.value) == 0x3000
            shield.value = 0
        await Timer(1, unit="ns")
        _check_retry_hold(dut)
    await FallingEdge(dut.i_clk)
    assert armed.value and dut.o_trap_taken.value
    assert int(dut.exception_pending.value) == int(exception)
    entry = (
        int(dut.o_trap_save_m.value),
        int(dut.o_trap_save_s.value),
        int(dut.o_trap_cause.value),
        int(dut.o_trap_target.value),
    )
    dut._log.info(
        "withdrawal supervisor=%s contender=%s take=%d wait=%d cause=%#x epc=%#x",
        supervisor,
        contender,
        int(dut.o_trap_taken.value),
        int(dut.o_trap_drain_wait.value),
        entry[2],
        int(dut.o_trap_pc.value),
    )
    assert entry == expected
    assert dut.o_trap_pc.value == dut.i_interrupt_pc.value


@cocotb.test()
@cocotb.parametrize(contender=["SSIP", "exception", "none"])
async def test_withdrawn_meip_preserves_mtip_priority_over_ssip(
    dut: Any, contender: str
) -> None:
    """MTI wins on retry over delegated SSI, a head ECALL or ordinary retirement."""
    await _check_timer_at_withdrawal(dut, supervisor=False, contender=contender)


@cocotb.test()
@cocotb.parametrize(contender=["exception", "none"])
async def test_withdrawn_seip_preserves_stip(dut: Any, contender: str) -> None:
    """STI wins on retry over a head exception or ordinary retirement."""
    await _check_timer_at_withdrawal(dut, supervisor=True, contender=contender)


@cocotb.test()
async def test_vectored_entry_after_simultaneous_withdrawals(dut: Any) -> None:
    """Withdraw every higher priority level together on the first armed edge."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for supervisor in (False, True):
        priority = (9, 1, 5, 13) if supervisor else (11, 3, 7, 9, 1, 5, 13)
        # Every offset carries out of the low four word-address bits.
        base = 0x5FFC if supervisor else 0x1FFC
        for rank, cause in enumerate(priority):
            await _reset(dut)
            dut.i_priv.value = PRIV_U
            dut.i_mie.value = sum(1 << bit for bit in priority)
            dut.i_mideleg_s.value = 0b111 if supervisor else 0
            dut.i_mideleg_lcof.value = int(supervisor)
            dut.i_mtvec.value = 0x1FFD
            dut.i_stvec.value = 0x5FFD
            dut.i_interrupts.value = 0 if supervisor else 0b111
            dut.i_s_pending.value = 0b111
            dut.i_lcof_pending.value = 1
            for _ in range(2):
                await FallingEdge(dut.i_clk)
                assert not dut.o_trap_taken.value and dut.o_trap_drain_wait.value
                await RisingEdge(dut.i_clk)

            live = priority[rank:]
            # Packed inputs are {MEI, MTI, MSI} and {SEI, STI, SSI}.
            dut.i_interrupts.value = (11 in live) * 4 + (7 in live) * 2 + (3 in live)
            dut.i_s_pending.value = (9 in live) * 4 + (5 in live) * 2 + (1 in live)
            await FallingEdge(dut.i_clk)
            if rank:
                _check_retry_hold(dut)
                await FallingEdge(dut.i_clk)
            assert dut.o_trap_taken.value, live
            assert int(dut.o_trap_to_s.value) == supervisor
            assert int(dut.o_trap_cause.value) == (1 << 63) | cause
            assert int(dut.o_trap_entry_target.value) == base + 4 * cause
            assert int(dut.o_trap_target.value) == base + 4 * cause
            await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_retry_after_last_source_withdraws(dut: Any) -> None:
    """When the retry set empties, only a previously sampled level can win."""
    start_clock_low(dut, 10)
    for supervisor in (False, True):
        await _reset(dut)
        dut.i_priv.value = PRIV_U
        dut.i_mie.value = sum(1 << i for i in (11, 3, 7, 9, 1, 5))
        dut.i_mideleg_s.value = 0b111 if supervisor else 0
        dut.i_mtvec.value = 0x103D
        dut.i_stvec.value = 0x503D
        pending = dut.i_s_pending if supervisor else dut.i_interrupts

        # Arm with external and software pending. Dropping external leaves
        # software in the retry set while the timer is sampled. Next drop
        # software and restore external on the very same edge.
        for levels in (0b101, 0b101, 0b011, 0b110):
            pending.value = levels
            await FallingEdge(dut.i_clk)
            _check_retry_hold(dut)
            await RisingEdge(dut.i_clk)

        # Both levels are still pending. Only the timer survived the sample.
        await FallingEdge(dut.i_clk)
        cause, base = (5, 0x503C) if supervisor else (7, 0x103C)
        assert dut.o_trap_taken.value
        assert int(dut.o_trap_save_s.value) == supervisor
        assert int(dut.o_trap_save_m.value) == (not supervisor)
        assert int(dut.o_trap_cause.value) == (1 << 63) | cause
        assert int(dut.o_trap_target.value) == base + 4 * cause
        await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_antiphase_interrupts_cannot_starve_a_steady_source(dut: Any) -> None:
    """Neither a single toggling pair nor two alternating pairs can restart a retry."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for supervisor, cause, phases in (
        # M timer under MEI and MSI, S timer under delegated SEI and SSI.
        (False, 7, ((0b110, 0), (0b011, 0))),
        (True, 5, ((0, 0b110), (0, 0b011))),
        # Undelegated SSI under MEI + MSI alternating with MTI + SEI.
        (False, 1, ((0b101, 0b001), (0b010, 0b101))),
    ):
        await _reset(dut)
        dut.i_priv.value = PRIV_U
        dut.i_mie.value = sum(1 << i for i in (11, 3, 7, 9, 1, 5))
        dut.i_mideleg_s.value = 0b111 if supervisor else 0
        for cycle in range(4):
            dut.i_interrupts.value, dut.i_s_pending.value = phases[cycle % 2]
            await FallingEdge(dut.i_clk)
            if cycle < 3:
                _check_retry_hold(dut)
            else:
                assert dut.o_trap_taken.value
                assert int(dut.o_trap_to_s.value) == supervisor
                assert int(dut.o_trap_cause.value) == (1 << 63) | cause
            await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_repeated_withdrawals_remove_previous_winners(dut: Any) -> None:
    """Returning levels stay out of a retry until the steady SSI enters."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    dut.i_priv.value = PRIV_U
    dut.i_mie.value = sum(1 << i for i in (11, 3, 7, 9, 1))
    # Start with all five pending. Withdraw MEI, MSI, MTI and SEI in
    # priority order and restore each on the next edge.
    for machine, supervisor in ((7, 5), (7, 5), (3, 5), (6, 5), (5, 5), (7, 1)):
        dut.i_interrupts.value = machine
        dut.i_s_pending.value = supervisor
        await FallingEdge(dut.i_clk)
        _check_retry_hold(dut)
        await RisingEdge(dut.i_clk)
    dut.i_s_pending.value = 5
    await FallingEdge(dut.i_clk)
    assert dut.o_trap_taken.value and dut.o_trap_save_m.value
    assert int(dut.o_trap_cause.value) == (1 << 63) | 1


@cocotb.test()
async def test_withdrawal_holds_xret_until_timer_entry(dut: Any) -> None:
    """A return cannot take or inhibit the survivor while the boundary is held."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for start in (dut.i_mret_start, dut.i_sret_start):
        await _reset(dut)
        dut.i_mstatus.value = MSTATUS_MIE
        dut.i_mstatus_mie_direct.value = 1
        dut.i_mie.value = MIE_MEIE | MIE_MTIE
        dut.i_interrupts.value = 0b110
        for _ in range(2):
            await RisingEdge(dut.i_clk)
        dut.i_interrupts.value = INTERRUPT_MTIP
        start.value = 1
        await FallingEdge(dut.i_clk)
        _check_retry_hold(dut)
        await FallingEdge(dut.i_clk)
        assert dut.o_trap_taken.value and dut.o_trap_save_m.value
        assert int(dut.o_trap_cause.value) == MCAUSE_MTI
        assert dut.o_trap_pc.value == dut.i_interrupt_pc.value
        await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_seip_vector_or_return_at_drain_release(dut: Any) -> None:
    """The last live SEIP check selects the whole vector or the whole xEPC."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for delegated, withdraw in product((False, True), repeat=2):
        await _reset(dut)
        dut.i_priv.value = PRIV_S if delegated else PRIV_M
        dut.i_mstatus_mie_direct.value = 1
        dut.i_sstatus_sie_direct.value = 1
        dut.i_mie.value = MIE_SEIE
        dut.i_mideleg_s.value = 4 if delegated else 0
        dut.i_mtvec.value = 0x1FFD
        dut.i_stvec.value = 0x9FFD
        dut.i_mepc.value = 0x4222
        dut.i_sepc.value = 0x6444
        dut.i_sq_committed_empty.value = 0
        dut.i_s_pending.value = 4
        for _ in range(3):
            await FallingEdge(dut.i_clk)
            assert not dut.o_trap_taken.value
        assert dut.o_int_take_armed.value
        vector = 0xA020 if delegated else 0x2020
        assert int(dut.o_trap_entry_target.value) == vector
        assert int(dut.o_trap_target.value) == vector

        dut.i_sq_committed_empty.value = 1
        dut.i_sret_start.value = int(delegated)
        dut.i_mret_start.value = int(not delegated)
        dut.i_s_pending.value = 0 if withdraw else 4
        await Timer(1, unit="ns")
        assert int(dut.o_trap_taken.value) == int(not withdraw)
        assert int(dut.o_trap_save_s.value) == int(delegated and not withdraw)
        assert int(dut.o_trap_save_m.value) == int(not delegated and not withdraw)
        assert int(dut.o_sret_taken.value) == int(delegated and withdraw)
        assert int(dut.o_mret_taken.value) == int(not delegated and withdraw)
        if withdraw:
            assert int(dut.o_trap_target.value) == (0x6444 if delegated else 0x4222)
        else:
            assert int(dut.o_trap_cause.value) == (1 << 63) | 9
            assert int(dut.o_trap_entry_target.value) == vector
            assert int(dut.o_trap_target.value) == vector
        await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_stip_and_ecall_at_machine_timer_arrival(dut: Any) -> None:
    """An already sampled MTI has priority. A new MTI leaves the armed STI first."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for arrival in (None, 2, 1):
        await _reset(dut)
        dut.i_priv.value = PRIV_U
        dut.i_mie.value = MIE_STIE | MIE_MTIE
        dut.i_mideleg_s.value = 0b010
        dut.i_s_pending.value = 0b010
        dut.i_exception_cause.value = 8
        for cycle in range(2):
            dut.i_exception_valid.value = int(cycle == 1)
            dut.i_interrupts.value = INTERRUPT_MTIP if arrival == cycle else 0
            await RisingEdge(dut.i_clk)
        dut.i_exception_valid.value = 0
        dut.i_interrupts.value = INTERRUPT_MTIP if arrival is not None else 0
        await FallingEdge(dut.i_clk)
        assert dut.s_take_armed_q.value and dut.exception_pending.value
        dut._log.info(
            "MTIP arrival=%s armed_STI=1 ECALL=1 take=%d cause=%#x epc=%#x",
            arrival,
            int(dut.o_trap_taken.value),
            int(dut.o_trap_cause.value),
            int(dut.o_trap_pc.value),
        )
        if arrival == 1:
            _check_retry_hold(dut)
            await FallingEdge(dut.i_clk)
        assert dut.o_trap_taken.value
        assert int(dut.o_trap_to_s.value) == (arrival != 1)
        assert int(dut.o_trap_cause.value) == (1 << 63) | (7 if arrival == 1 else 5)
        assert dut.o_trap_pc.value == dut.i_interrupt_pc.value
        entry_pc = int(dut.o_trap_entry_target.value)
        await RisingEdge(dut.i_clk)
        if arrival == 2:
            # STI entry clears SIE but leaves STIP asserted. MTIP must
            # preempt the handler before its first instruction retires.
            assert entry_pc == int(dut.i_stvec.value)
            dut.i_priv.value = PRIV_S
            dut.i_sstatus_sie_direct.value = 0
            dut.i_interrupt_pc.value = entry_pc
            await FallingEdge(dut.i_clk)  # T+1, re-entry inhibited
            assert not dut.o_trap_taken.value and not dut.o_trap_drain_wait.value
            for _ in range(2):  # T+2 and T+3, sample and arm MTI
                await FallingEdge(dut.i_clk)
                _check_retry_hold(dut)
            await FallingEdge(dut.i_clk)  # T+4
            assert dut.o_trap_taken.value and dut.o_trap_save_m.value
            assert not dut.o_trap_save_s.value
            assert int(dut.o_trap_cause.value) == MCAUSE_MTI
            assert dut.o_trap_pc.value == dut.i_interrupt_pc.value
            await RisingEdge(dut.i_clk)


@cocotb.test()
async def test_device_read_shield_defers_interrupt_until_released(dut: Any) -> None:
    """A device read at the ROB head defers an interrupt until the shield drops.

    A device read cannot be undone once the router accepts it, so no interrupt
    may be taken between that accept and the load's commit; the load would
    re-execute and repeat a destructive read. The deferral must not hold commit,
    or the load could never commit and the interrupt would never be taken.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP
    dut.i_device_read_at_head.value = 1

    dut.i_pipeline_stall.value = 1
    await RisingEdge(dut.i_clk)
    dut.i_pipeline_stall.value = 0
    await Timer(1, unit="ns")

    # The interrupt stays eligible and armed but is not taken while the device
    # read is at the head.
    for _ in range(8):
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        assert int(dut.o_trap_taken.value) == 0, (
            "interrupt escaped the device-read shield"
        )
        # Committed stores have drained and the take is armed, so
        # o_trap_drain_wait stays low.
        assert int(dut.o_trap_drain_wait.value) == 0, "shield window held commit"

    # Releasing the shield takes the still-pending interrupt immediately.
    dut.i_device_read_at_head.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    assert int(dut.o_trap_cause.value) == (1 << 63) | 7


@cocotb.test()
@cocotb.parametrize(shield=["device_read", "amo"])
async def test_head_shield_does_not_defer_exceptions(dut: Any, shield: str) -> None:
    """A synchronous access fault takes while either head shield is active."""
    cause = 5 if shield == "device_read" else 7  # load or store/AMO access fault
    await _check_head_shield_exception(dut, shield, cause)


async def _check_head_shield_exception(dut: Any, shield: str, cause: int) -> None:
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    getattr(dut, f"i_{shield}_at_head").value = 1
    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = cause
    # The pending exception takes the cycle after it is sampled.
    await RisingEdge(dut.i_clk)
    dut.i_exception_valid.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    assert int(dut.o_trap_cause.value) == cause


@cocotb.test()
async def test_registered_interrupt_requires_current_mie(dut: Any) -> None:
    """A held interrupt requires current MIE before it is taken."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP

    # Latch a pending timer interrupt, then model the Linux return path clearing
    # mstatus.MIE before that registered pending bit reaches take_trap.
    dut.i_pipeline_stall.value = 1
    await RisingEdge(dut.i_clk)

    dut.i_pipeline_stall.value = 0
    dut.i_mstatus.value = 0
    dut.i_mstatus_mie_direct.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 0

    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 0

    # The held interrupt is eligible when MIE is restored, one cycle before
    # re-latching would allow. The take still requires m_int_globally_enabled.
    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    await Timer(1, unit="ns")
    # The restore cycle arms the take; the trap is taken the cycle after.
    assert int(dut.o_trap_taken.value) == 0
    assert int(dut.o_trap_drain_wait.value) == 1

    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    # Machine timer interrupt: interrupt bit at XLEN-1 (bit 63), code 7.
    assert int(dut.o_trap_cause.value) == (1 << 63) | 7

    # Cleared on take (trap_taken_prev gates re-entry); does not re-fire next cycle.
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 0


@cocotb.test()
async def test_breakpoint_route_by_privilege(dut: Any) -> None:
    """Route a breakpoint by the current privilege's ebreak bit before delegation."""
    Clock(dut.i_clk, 10, unit="ns").start()
    pc = 0x8000_1002
    for priv, bit in ((PRIV_U, 0), (PRIV_S, 1), (PRIV_M, 2)):
        for mask in range(8):
            for delegated in (False, True):
                await _reset(dut)
                dut.i_priv.value = priv
                dut.i_dcsr_ebreak.value = mask
                dut.i_medeleg.value = int(delegated) << 3
                dut.i_exception_valid.value = 1
                dut.i_exception_cause.value = 3
                dut.i_exception_pc.value = pc
                await RisingEdge(dut.i_clk)
                dut.i_exception_valid.value = 0
                await Timer(1, unit="ns")

                debug = bool(mask & (1 << bit))
                supervisor = not debug and delegated and priv != PRIV_M
                case = (priv, mask, delegated)
                assert int(dut.o_trap_taken.value), case
                assert not int(dut.o_trap_no_csr.value), case
                assert int(dut.o_trap_pc.value) == pc, case
                assert bool(dut.o_trap_to_d.value) == debug, case
                assert bool(dut.o_trap_to_s.value) == supervisor, case
                assert bool(dut.o_trap_enter_d.value) == debug, case
                assert bool(dut.o_trap_save_s.value) == supervisor, case
                assert bool(dut.o_trap_save_m.value) == (
                    not debug and not supervisor
                ), case
                if debug:
                    assert int(dut.o_dbg_cause.value) == 1, case
                else:
                    assert int(dut.o_trap_cause.value) == 3, case
                    assert int(dut.o_trap_target.value) == (
                        0x5000 if supervisor else 0x1000
                    ), case


@cocotb.test()
async def test_exception_waits_for_committed_store_drain(dut: Any) -> None:
    """A load exception is not taken until the committed stores have drained."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_sq_committed_empty.value = 0
    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = 4
    dut.i_exception_tval.value = 0x4000_0002
    dut.i_exception_pc.value = 0x3000
    await RisingEdge(dut.i_clk)
    dut.i_exception_valid.value = 0
    await Timer(1, unit="ns")

    assert int(dut.o_trap_taken.value) == 0
    assert int(dut.o_trap_drain_wait.value) == 1

    for _ in range(2):
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        assert int(dut.o_trap_taken.value) == 0
        assert int(dut.o_trap_drain_wait.value) == 1

    dut.i_sq_committed_empty.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    assert int(dut.o_trap_cause.value) == 4
    assert int(dut.o_trap_value.value) == 0x4000_0002


@cocotb.test()
async def test_memory_replay_restarts_load_without_csr_effect(dut: Any) -> None:
    """A memory-order replay (cause 24) redirects to the load's own PC with no CSR effect."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = EXC_MEM_REPLAY
    dut.i_exception_pc.value = 0x3000
    await RisingEdge(dut.i_clk)
    dut.i_exception_valid.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value) == 1
    assert int(dut.o_trap_target.value) == 0x3000
    assert int(dut.o_trap_no_csr.value) == 1
    assert int(dut.o_trap_to_s.value) == 0
    assert int(dut.o_trap_to_d.value) == 0


@cocotb.test()
async def test_interrupt_over_pending_replay_enters_its_vector(dut: Any) -> None:
    """An interrupt taken over a pending replay enters mtvec with its own cause and CSR entry.

    The replay's own-PC redirect is only for a replay that is the trap being
    taken; an interrupt winning arbitration must not inherit it.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)

    # Latch a pending timer interrupt while takes are held off ...
    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP
    dut.i_pipeline_stall.value = 1
    await RisingEdge(dut.i_clk)
    # ... and register a replay for the load at the head behind it.
    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = EXC_MEM_REPLAY
    dut.i_exception_pc.value = 0x3000
    await RisingEdge(dut.i_clk)
    dut.i_exception_valid.value = 0
    await RisingEdge(dut.i_clk)
    dut.i_pipeline_stall.value = 0

    for _ in range(4):
        await Timer(1, unit="ns")
        if int(dut.o_trap_taken.value) == 1:
            break
        await RisingEdge(dut.i_clk)
    else:
        raise AssertionError("no trap taken")
    assert int(dut.o_trap_cause.value) == MCAUSE_MTI
    assert int(dut.o_trap_target.value) == 0x1000  # mtvec, direct mode
    assert int(dut.o_trap_no_csr.value) == 0


async def _raise_take(dut: Any, take: str) -> None:
    """Drive a take source and return in the cycle o_trap_taken is high."""
    if take == "interrupt":
        dut.i_mstatus.value = MSTATUS_MIE
        dut.i_mstatus_mie_direct.value = 1
        dut.i_mie.value = MIE_MTIE
        dut.i_interrupts.value = INTERRUPT_MTIP
    elif take == "exception":
        dut.i_exception_valid.value = 1
        dut.i_exception_cause.value = 2  # illegal instruction
    elif take == "halt":
        dut.i_dbg_haltreq.value = 1
    else:  # a Debug Mode go redirect
        dut.i_debug_mode.value = 1
        dut.i_dbg_go.value = 1
        dut.i_dbg_go_target.value = 0x800
    for _ in range(6):
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        if int(dut.o_trap_taken.value):
            return
    raise AssertionError(f"the {take} was never taken")


def _xret_taken(dut: Any) -> list[int]:
    return [
        int(dut.o_mret_taken.value),
        int(dut.o_sret_taken.value),
        int(dut.o_dret_taken.value),
    ]


@cocotb.test()
async def test_no_xret_taken_in_trap_flush_cycle(dut: Any) -> None:
    """An xRET start in the cycle after a trap take is not taken.

    The full flush that follows every take lands in that cycle and removes
    every ROB entry, but the commit hold does not cover it, so an xRET at the
    head then (one allocated in the take cycle, for example) must not return
    before the handler runs. The same start is taken one cycle later.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    starts = ["i_mret_start", "i_sret_start", "i_dret_start"]
    # DRET is legal only in Debug Mode, so it follows the go redirect.
    cases = [
        ("interrupt", "i_mret_start"),
        ("interrupt", "i_sret_start"),
        ("exception", "i_mret_start"),
        ("exception", "i_sret_start"),
        ("halt", "i_mret_start"),
        ("go", "i_dret_start"),
    ]
    for take, start in cases:
        await _reset(dut)
        await _raise_take(dut, take)
        await RisingEdge(dut.i_clk)
        # The flush cycle. What the core did on the take edge: the entry
        # cleared MIE, the ROB dropped its exception request, a halt entered
        # Debug Mode, and the debug module dropped go once it was taken.
        dut.i_mstatus.value = 0
        dut.i_mstatus_mie_direct.value = 0
        dut.i_exception_valid.value = 0
        dut.i_dbg_haltreq.value = 0
        dut.i_dbg_go.value = 0
        if take == "halt":
            dut.i_debug_mode.value = 1
        getattr(dut, start).value = 1
        await Timer(1, unit="ns")
        case = f"{start} after the {take} take"
        assert _xret_taken(dut) == [0, 0, 0], f"{case}: xRET taken in the flush cycle"
        assert int(dut.o_trap_taken.value) == 0, (
            f"{case}: second take in the flush cycle"
        )

        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        want = [int(s == start) for s in starts]
        assert _xret_taken(dut) == want, (
            f"{case}: xRET not taken one cycle later (taken {_xret_taken(dut)})"
        )
        getattr(dut, start).value = 0


@cocotb.test()
async def test_interrupt_replay_collision_at_accepting_edge(dut: Any) -> None:
    """Drain releases an armed interrupt and replay together; only the interrupt enters."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    await FallingEdge(dut.i_clk)
    dut.i_sq_committed_empty.value = 0
    dut.i_mstatus.value = MSTATUS_MIE
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mie.value = MIE_MTIE
    dut.i_interrupts.value = INTERRUPT_MTIP
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_trap_taken.value)
    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = EXC_MEM_REPLAY
    dut.i_exception_pc.value = 0x3000
    await FallingEdge(dut.i_clk)
    dut.i_exception_valid.value = 0
    dut.i_sq_committed_empty.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value)
    assert int(dut.o_trap_cause.value) == MCAUSE_MTI
    assert int(dut.o_trap_target.value) == 0x1000
    assert int(dut.o_trap_pc.value) == 0x4000
    assert int(dut.o_trap_no_csr.value) == 0
    assert int(dut.o_trap_save_m.value) == 1
    # Hold the collision through the edge that consumes the take.
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_interrupts.value = 0
    dut.i_mstatus_mie_direct.value = 0
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_trap_taken.value), "losing replay entered after interrupt"


@cocotb.test()
async def test_wfi_wakes_with_local_interrupts_disabled(dut: Any) -> None:
    """Each raw M/S/local source releases WFI without a trap when mie is zero."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    for port, sources in (
        (dut.i_interrupts, (1, 2, 4)),
        (dut.i_s_pending, (1, 2, 4)),
        (dut.i_lcof_pending, (1,)),
    ):
        for source in sources:
            await FallingEdge(dut.i_clk)
            dut.i_interrupts.value = 0
            dut.i_s_pending.value = 0
            dut.i_lcof_pending.value = 0
            dut.i_mie.value = 0
            dut.i_wfi_start.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_wfi_start.value = 0
            await FallingEdge(dut.i_clk)
            assert int(dut.o_stall_for_wfi.value)
            port.value = source
            # The pending source is sampled before the registered stall clears.
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_trap_taken.value)
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_stall_for_wfi.value)
            for _ in range(3):
                await FallingEdge(dut.i_clk)
                assert not int(dut.o_trap_taken.value)
            port.value = 0


async def _lcofi_waiting(
    dut: Any, priv: int, delegated: bool, vectored: bool = False
) -> None:
    """Hold LCOFI behind committed stores until its take has armed."""
    await _reset(dut)
    await FallingEdge(dut.i_clk)
    dut.i_priv.value = priv
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mstatus.value = MSTATUS_MIE | (1 << 1)
    dut.i_sstatus_sie_direct.value = 1
    dut.i_mie.value = 1 << 13
    dut.i_mideleg_lcof.value = int(delegated)
    dut.i_mtvec.value = 0x1000 | int(vectored)
    dut.i_stvec.value = 0x5000 | int(vectored)
    dut.i_sq_committed_empty.value = 0
    dut.i_lcof_pending.value = 1
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_trap_taken.value)
    assert int(dut.o_trap_drain_wait.value)


@cocotb.test()
async def test_lcofi_privilege_routing_and_vectors(dut: Any) -> None:
    """Cause 13 reaches M or S with direct/vectored targets after stores drain."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for priv, delegated in ((3, False), (1, False), (0, False), (1, True), (0, True)):
        for vectored in (False, True):
            await _lcofi_waiting(dut, priv, delegated, vectored)
            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            assert int(dut.o_trap_taken.value), (priv, delegated, vectored)
            assert int(dut.o_trap_to_s.value) == delegated
            assert int(dut.o_trap_cause.value) == (1 << 63) | 13
            expected = (0x5000 if delegated else 0x1000) + (52 if vectored else 0)
            assert int(dut.o_trap_target.value) == expected
            assert int(dut.o_trap_entry_target.value) == expected
            assert int(dut.o_trap_pc.value) == 0x4000
            assert int(dut.o_trap_save_s.value) == delegated
            assert int(dut.o_trap_save_m.value) == (not delegated)
            await FallingEdge(dut.i_clk)


@cocotb.test()
async def test_lcofi_delegated_request_waits_above_s(dut: Any) -> None:
    """An S-target LCOFI stays pending in M and becomes eligible on entering S."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)
    await FallingEdge(dut.i_clk)
    dut.i_priv.value = 3
    dut.i_mstatus.value = MSTATUS_MIE | (1 << 1)
    dut.i_sstatus_sie_direct.value = 1
    dut.i_mstatus_mie_direct.value = 1
    dut.i_mideleg_lcof.value = 1
    dut.i_mie.value = 1 << 13
    dut.i_lcof_pending.value = 1
    for _ in range(6):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_trap_taken.value)
    dut.i_priv.value = 1
    for _ in range(6):
        await FallingEdge(dut.i_clk)
        if int(dut.o_trap_taken.value):
            assert int(dut.o_trap_to_s.value)
            assert int(dut.o_trap_cause.value) == (1 << 63) | 13
            break
    else:
        raise AssertionError("delegated LCOFI did not become eligible in S")


@cocotb.test()
async def test_lcofi_cancellation_while_stores_drain(dut: Any) -> None:
    """Clearing pending, local enable or global enable cancels an armed LCOFI."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for delegated in (False, True):
        for cancel in ("pending", "local_enable", "global_enable"):
            await _lcofi_waiting(dut, 1 if delegated else 3, delegated)
            if cancel == "pending":
                dut.i_lcof_pending.value = 0
            elif cancel == "local_enable":
                dut.i_mie.value = 0
            elif delegated:
                dut.i_sstatus_sie_direct.value = 0
                dut.i_mstatus.value = MSTATUS_MIE
            else:
                dut.i_mstatus_mie_direct.value = 0
                dut.i_mstatus.value = 1 << 1
            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            assert not int(dut.o_trap_taken.value), (delegated, cancel)
            for _ in range(5):
                await FallingEdge(dut.i_clk)
                assert not int(dut.o_trap_taken.value), (delegated, cancel)
            dut.i_lcof_pending.value = 1
            dut.i_mie.value = 1 << 13
            dut.i_mstatus.value = MSTATUS_MIE | (1 << 1)
            dut.i_mstatus_mie_direct.value = 1
            dut.i_sstatus_sie_direct.value = 1
            for _ in range(7):
                await FallingEdge(dut.i_clk)
                if int(dut.o_trap_taken.value):
                    assert int(dut.o_trap_to_s.value) == delegated
                    assert int(dut.o_trap_cause.value) == (1 << 63) | 13
                    break
            else:
                raise AssertionError(("LCOFI failed to re-arm", delegated, cancel))
            await FallingEdge(dut.i_clk)


@cocotb.test()
async def test_lcofi_redelegation_cancels_old_target(dut: Any) -> None:
    """A held request follows the current delegation rather than its old class."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for old_delegation in (False, True):
        await _lcofi_waiting(dut, 1, old_delegation)
        dut.i_mideleg_lcof.value = int(not old_delegation)
        dut.i_sq_committed_empty.value = 1
        await Timer(1, unit="ns")
        assert not int(dut.o_trap_taken.value)
        for _ in range(7):
            await FallingEdge(dut.i_clk)
            if int(dut.o_trap_taken.value):
                assert int(dut.o_trap_to_s.value) == (not old_delegation)
                assert int(dut.o_trap_cause.value) == (1 << 63) | 13
                break
        else:
            raise AssertionError("redelegated LCOFI did not reach its new class")


@cocotb.test()
async def test_lcofi_priority_among_interrupts(dut: Any) -> None:
    """Standard sources outrank LCOFI within a class; M-target interrupts outrank S."""
    Clock(dut.i_clk, 10, unit="ns").start()
    # Source tuples: machine pending bits, supervisor pending bits, cause.
    sources = ((4, 0, 11), (1, 0, 3), (2, 0, 7), (0, 4, 9), (0, 1, 1), (0, 2, 5))
    for delegated in (False, True):
        for machine, supervisor, cause in sources:
            if delegated and machine:
                continue
            await _lcofi_waiting(dut, 1, delegated, True)
            dut.i_interrupts.value = machine
            dut.i_s_pending.value = supervisor
            dut.i_mideleg_s.value = 7 if delegated else 0
            dut.i_mie.value = (1 << 13) | (1 << cause)
            for _ in range(3):
                await FallingEdge(dut.i_clk)
            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            assert int(dut.o_trap_taken.value)
            assert int(dut.o_trap_to_s.value) == delegated
            assert int(dut.o_trap_cause.value) == (1 << 63) | cause
            assert (
                int(dut.o_trap_target.value)
                == (0x5000 if delegated else 0x1000) + 4 * cause
            )
    # A machine-target LCOFI outranks a supervisor-target external interrupt.
    await _lcofi_waiting(dut, 1, False, True)
    dut.i_mideleg_s.value = 4
    dut.i_s_pending.value = 4
    dut.i_mie.value = (1 << 13) | (1 << 9)
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_sq_committed_empty.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_trap_taken.value)
    assert not int(dut.o_trap_to_s.value)
    assert int(dut.o_trap_cause.value) == (1 << 63) | 13


@cocotb.test()
async def test_withdrawn_lcofi_cannot_borrow_another_pending_source(dut: Any) -> None:
    """A new source cannot keep a withdrawn LCOFI eligible."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for delegated in (False, True):
        await _lcofi_waiting(dut, 1, delegated, True)
        cause = 9 if delegated else 11
        dut.i_lcof_pending.value = 0
        dut.i_mie.value = (1 << 13) | (1 << cause)
        if delegated:
            dut.i_mideleg_s.value = 4
            dut.i_s_pending.value = 4
        else:
            dut.i_interrupts.value = 4
        dut.i_sq_committed_empty.value = 1
        await Timer(1, unit="ns")
        assert not int(dut.o_trap_taken.value)
        for _ in range(7):
            await FallingEdge(dut.i_clk)
            if int(dut.o_trap_taken.value):
                assert int(dut.o_trap_to_s.value) == delegated
                assert int(dut.o_trap_cause.value) == (1 << 63) | cause
                assert (
                    int(dut.o_trap_target.value)
                    == (0x5000 if delegated else 0x1000) + 4 * cause
                )
                break
        else:
            raise AssertionError("replacement interrupt did not become eligible")


@cocotb.test()
async def test_flickering_external_does_not_starve_timer(dut: Any) -> None:
    """A steady timer survives alternate external pulses in either target class."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for delegated in (False, True):
        for phase in (0, 1):
            await _reset(dut)
            await FallingEdge(dut.i_clk)
            dut.i_priv.value = PRIV_U
            # Cross a 64-byte boundary with the vectored offset.
            dut.i_mtvec.value = 0x103D
            dut.i_stvec.value = 0x503D
            cause = 5 if delegated else 7
            dut.i_mie.value = (1 << cause) | (1 << (9 if delegated else 11))
            dut.i_mideleg_s.value = 0b110 if delegated else 0
            pending = dut.i_s_pending if delegated else dut.i_interrupts
            for cycle in range(8):
                pending.value = 0b010 | (((phase + cycle) & 1) << 2)
                await Timer(1, unit="ns")
                if dut.o_trap_taken.value:
                    assert int(dut.o_trap_to_s.value) == delegated
                    assert int(dut.o_trap_cause.value) == (1 << 63) | cause
                    base = 0x503C if delegated else 0x103C
                    assert int(dut.o_trap_target.value) == base + 4 * cause
                    assert cycle < 4
                    break
                _check_retry_hold(dut)
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"timer starved with {delegated=} {phase=}")


@cocotb.test()
async def test_withdrawn_m_lcofi_allows_armed_s_interrupt(dut: Any) -> None:
    """The registered M block clears one edge after the last M level falls."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await _lcofi_waiting(dut, 1, False, True)
    dut.i_mideleg_s.value = 4
    dut.i_s_pending.value = 4
    dut.i_mie.value = (1 << 13) | (1 << 9)
    for _ in range(4):
        await FallingEdge(dut.i_clk)
    dut.i_lcof_pending.value = 0
    dut.i_sq_committed_empty.value = 1
    await Timer(1, unit="ns")
    _check_retry_hold(dut)
    await FallingEdge(dut.i_clk)
    assert int(dut.o_trap_taken.value)
    assert int(dut.o_trap_to_s.value)
    assert int(dut.o_trap_cause.value) == (1 << 63) | 9
    assert int(dut.o_trap_target.value) == 0x5000 + 36


@cocotb.test()
async def test_csr_refresh_updates_priority_and_preserves_commit_hold(dut: Any) -> None:
    """A write enabling SSI refreshes M/S cause and vector before the take."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for delegated in (False, True):
        for shield in (None, "i_amo_at_head", "i_device_read_at_head"):
            await _lcofi_waiting(dut, 1, delegated, True)
            # SSI is already pending, but its local enable is still clear.
            dut.i_s_pending.value = 1
            dut.i_mideleg_s.value = 1 if delegated else 0
            for _ in range(2):
                await FallingEdge(dut.i_clk)
            if shield:
                getattr(dut, shield).value = 1
            # Model the post-write interval: enables have changed while the
            # registered sample still contains only LCOFI.
            dut.i_mie.value = (1 << 13) | (1 << 1)
            dut.i_csr_irq_update.value = 1
            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            assert not int(dut.o_trap_taken.value)
            assert int(dut.o_trap_drain_wait.value)
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_trap_taken.value)
            assert int(dut.o_trap_drain_wait.value)
            dut.i_csr_irq_update.value = 0
            await Timer(1, unit="ns")
            if shield:
                # A protected operation must be allowed to commit once the
                # single refresh interval ends, before releasing its shield.
                assert not int(dut.o_trap_taken.value)
                assert not int(dut.o_trap_drain_wait.value)
                for _ in range(2):
                    await FallingEdge(dut.i_clk)
                    assert not int(dut.o_trap_drain_wait.value)
                getattr(dut, shield).value = 0
                await Timer(1, unit="ns")
            assert int(dut.o_trap_taken.value)
            assert int(dut.o_trap_to_s.value) == delegated
            assert int(dut.o_trap_cause.value) == (1 << 63) | 1
            assert int(dut.o_trap_target.value) == (0x5000 if delegated else 0x1000) + 4


@cocotb.test()
async def test_csr_refresh_does_not_stall_other_control_takes(dut: Any) -> None:
    """The refresh holds only a live M/S request, leaving other control takes free."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for start, result, debug in (
        ("i_mret_start", "o_mret_taken", False),
        ("i_sret_start", "o_sret_taken", False),
        ("i_dret_start", "o_dret_taken", True),
    ):
        await _reset(dut)
        await FallingEdge(dut.i_clk)
        dut.i_csr_irq_update.value = 1
        dut.i_debug_mode.value = int(debug)
        await Timer(1, unit="ns")
        assert not int(dut.o_trap_drain_wait.value)
        getattr(dut, start).value = 1
        await Timer(1, unit="ns")
        assert int(getattr(dut, result).value)

    await _reset(dut)
    await FallingEdge(dut.i_clk)
    dut.i_csr_irq_update.value = 1
    dut.i_exception_valid.value = 1
    dut.i_exception_cause.value = 5
    await FallingEdge(dut.i_clk)
    assert int(dut.o_trap_taken.value)
    assert int(dut.o_trap_cause.value) == 5

    await _reset(dut)
    await FallingEdge(dut.i_clk)
    dut.i_csr_irq_update.value = 1
    dut.i_dbg_haltreq.value = 1
    for _ in range(5):
        await FallingEdge(dut.i_clk)
        if int(dut.o_trap_taken.value):
            assert int(dut.o_trap_to_d.value)
            break
    else:
        raise AssertionError("CSR refresh blocked debug entry")


@cocotb.test()
async def test_synchronous_delegation_by_cause(dut: Any) -> None:
    """Check each cause against its own delegation bit and all other bits.

    Stall entry until after the exception inputs have changed. Neither
    privilege nor delegation changes while a committed store drains.
    The ROB supplies the fault PC and value, including the second half
    of a straddling fetch and the instruction bits of an illegal opcode.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    pc = 0xFFFF_FFFF_8000_0FFE
    operand = 0xFFFF_FFFA_0123_4567
    causes = {
        1: pc + 2,
        2: 0xFEDC_BA8B,
        3: pc,
        4: operand,
        5: operand,
        6: operand,
        7: operand,
        8: 0,
        9: 0,
        11: 0,
        12: pc + 2,
        13: operand,
        15: operand,
    }
    m_base, s_base = 0xFFFF_FFFC, 0xFFFF_FFFF_F000_003C
    for mode in (PRIV_U, PRIV_S, PRIV_M):
        for cause, value in causes.items():
            if cause in (8, 9, 11) and cause != 8 + mode:
                continue
            if mode == PRIV_M and cause == 12:
                continue
            bit = 1 << cause
            for delegated in (0xB3FF & bit, 0xB3FF & ~bit):
                for vectored in (0, 1):
                    await _reset(dut)
                    dut.i_priv.value = mode
                    dut.i_mtvec.value = m_base | vectored
                    dut.i_stvec.value = s_base | vectored
                    dut.i_medeleg.value = delegated
                    dut.i_sq_committed_empty.value = 0
                    dut.i_exception_valid.value = 1
                    dut.i_exception_cause.value = cause
                    dut.i_exception_pc.value = pc
                    dut.i_exception_tval.value = value
                    await RisingEdge(dut.i_clk)
                    dut.i_exception_valid.value = 0
                    dut.i_exception_cause.value = 15 - cause
                    dut.i_exception_pc.value = 0
                    dut.i_exception_tval.value = value ^ ((1 << 64) - 1)
                    await FallingEdge(dut.i_clk)
                    case = (mode, cause, hex(delegated), vectored)
                    assert dut.o_trap_drain_wait.value, case
                    assert not dut.o_trap_taken.value, case
                    assert not dut.o_trap_save_m.value and not dut.o_trap_save_s.value
                    await RisingEdge(dut.i_clk)
                    dut.i_sq_committed_empty.value = 1
                    await FallingEdge(dut.i_clk)
                    supervisor = mode != PRIV_M and bool(delegated & bit)
                    assert dut.o_trap_taken.value, case
                    assert not dut.o_trap_no_csr.value and not dut.o_trap_to_d.value
                    assert bool(dut.o_trap_save_m.value) != supervisor, case
                    assert bool(dut.o_trap_save_s.value) == supervisor, case
                    assert bool(dut.o_trap_to_s.value) == supervisor, case
                    assert int(dut.o_trap_cause.value) == cause, case
                    assert int(dut.o_trap_pc.value) == pc, case
                    assert int(dut.o_trap_value.value) == value, case
                    target = s_base if supervisor else m_base
                    assert int(dut.o_trap_entry_target.value) == target, case
                    assert int(dut.o_trap_target.value) == target, case
                    await RisingEdge(dut.i_clk)


def _packed(mask: int, causes: tuple[int, ...]) -> int:
    return sum(((mask >> code) & 1) << i for i, code in enumerate(causes))


@cocotb.test()
async def test_interrupt_priority_by_destination(dut: Any) -> None:
    """Check all pairs with each possible delegation of the live sources.

    U-mode with global enables clear makes both destinations eligible.
    Any M target wins over every S target. Within a destination the
    privileged architecture orders MEI, MSI, MTI, SEI, SSI, STI and LCOFI.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    priority = (11, 3, 7, 9, 1, 5, 13)
    supervisor_lines = (1, 5, 9)
    delegatable = (*supervisor_lines, 13)
    m_base, s_base = 0xFFFF_FFFC, 0xFFFF_FFFF_FFFF_FFFC
    for high, low in combinations(priority, 2):
        choices = [
            (False, True) if source in delegatable else (False,)
            for source in (high, low)
        ]
        for high_s, low_s in product(*choices):
            await _reset(dut)
            dut.i_priv.value = PRIV_U
            dut.i_mtvec.value = m_base | 1
            dut.i_stvec.value = s_base | 1
            dut.i_sq_committed_empty.value = 0
            bits = (1 << high) | (1 << low)
            delegated = (int(high_s) << high) | (int(low_s) << low)
            dut.i_mie.value = bits
            dut.i_interrupts.value = _packed(bits, (3, 7, 11))
            dut.i_s_pending.value = _packed(bits, supervisor_lines)
            dut.i_lcof_pending.value = bits >> 13
            dut.i_mideleg_s.value = _packed(delegated, supervisor_lines)
            dut.i_mideleg_lcof.value = delegated >> 13
            for _ in range(4):
                await FallingEdge(dut.i_clk)
                assert not dut.o_trap_taken.value
            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            cause = low if high_s and not low_s else high
            supervisor = high_s and low_s
            base = s_base if supervisor else m_base
            case = (high, low, hex(delegated))
            assert dut.o_trap_taken.value, case
            assert bool(dut.o_trap_to_s.value) == supervisor, case
            assert bool(dut.o_trap_save_m.value) != supervisor, case
            assert bool(dut.o_trap_save_s.value) == supervisor, case
            assert int(dut.o_trap_cause.value) == (1 << 63) | cause, case
            assert int(dut.o_trap_pc.value) == 0x4000, case
            assert int(dut.o_trap_value.value) == 0, case
            target = (base + 4 * cause) & ((1 << 64) - 1)
            assert int(dut.o_trap_entry_target.value) == target, case
            assert int(dut.o_trap_target.value) == target, case
            await RisingEdge(dut.i_clk)


def _pending_interrupt(
    priv: int, status: int, pending: int, enabled: int, delegated: int
) -> int | None:
    """Privileged ISA, mip/mie. Apply destination priority before source priority."""
    live = pending & enabled
    for level in (PRIV_M, PRIV_S):
        if priv > level or (priv == level and not (status & (1 << level))):
            continue
        eligible = live & (~delegated if level == PRIV_M else delegated)
        for cause in (11, 3, 7, 9, 1, 5, 13):
            if eligible & (1 << cause):
                return cause
    return None


@cocotb.test()
async def test_data_fault_at_interrupt_boundary(dut: Any) -> None:
    """Arbitrate sampled interrupts against a held data fault, then return.

    Keep the inputs stable until any eligible interrupt has armed. The
    core takes such an interrupt before the head instruction. Otherwise
    the exception must retain its own pointer mask and translation mode
    while older stores drain.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = Random(0xA11CE)
    mask = (1 << 64) - 1
    modes = (PRIV_U, PRIV_S, PRIV_M)
    faults = (4, 5, 6, 7, 13, 15)
    for priv, mie, sie, fault, pmlen in product(
        modes, (0, 1), (0, 1), faults, (0, 7, 16)
    ):
        # M-mode data accesses use MPRV with MPP=U. Ssnpm applies to
        # effective U-mode accesses only.
        if priv == PRIV_S and pmlen:
            continue
        status = (mie << 3) | (sie << 1) | (int(priv == PRIV_M) << 17)
        for trial in range(4):
            pending = rng.getrandbits(14) & 0x2AAA
            enabled = rng.getrandbits(14) & 0x2AAA
            ideleg = rng.getrandbits(14) & 0x2222
            edeleg = rng.getrandbits(16) & 0xB3FF
            irq = _pending_interrupt(priv, status, pending, enabled, ideleg)
            virtual = fault in (13, 15) or bool(trial & 1)
            address = rng.getrandbits(64) & ~7
            if fault in (4, 6):
                address |= 1
            # Pointer Masking, hardware CSR writes. Interpret the low
            # XLEN-PMLEN bits as signed only with address translation.
            width = 64 - pmlen
            value = address % (1 << width)
            if virtual and value >= 1 << (width - 1):
                value = (value - (1 << width)) & mask
            case = (
                f"{priv=} {status=:#x} {fault=} {pmlen=} {virtual=} {address=:#x} "
                f"{pending=:#x} {enabled=:#x} {ideleg=:#x} {edeleg=:#x} {irq=}"
            )
            await _reset(dut)
            dut.i_priv.value = priv
            dut.i_mstatus.value = status
            dut.i_mstatus_mie_direct.value = mie
            dut.i_sstatus_sie_direct.value = sie
            dut.i_mie.value = enabled
            dut.i_medeleg.value = edeleg
            dut.i_mideleg_s.value = _packed(ideleg, (1, 5, 9))
            dut.i_mideleg_lcof.value = ideleg >> 13
            dut.i_interrupts.value = _packed(pending, (3, 7, 11))
            dut.i_s_pending.value = _packed(pending, (1, 5, 9))
            dut.i_lcof_pending.value = pending >> 13
            dut.i_mtvec.value = 0x1FFD
            dut.i_stvec.value = 0x5FFD
            dut.i_sq_committed_empty.value = 0
            dut.i_exception_valid.value = 1
            dut.i_exception_cause.value = fault
            dut.i_exception_tval.value = address
            dut.i_exception_tval_pm_mode.value = {0: 0, 7: 2, 16: 3}[pmlen]
            dut.i_exception_tval_virt.value = int(virtual)
            await RisingEdge(dut.i_clk)
            dut.i_exception_valid.value = 0
            dut.i_exception_tval.value = address ^ mask
            dut.i_exception_tval_pm_mode.value = 0
            dut.i_exception_tval_virt.value = int(not virtual)
            for _ in range(rng.randint(3, 6)):
                await FallingEdge(dut.i_clk)
                _check_retry_hold(dut)
                if irq is None:
                    assert not dut.o_int_take_armed.value, case
            if irq is not None:
                for _ in range(8):
                    if dut.o_int_take_armed.value:
                        break
                    await FallingEdge(dut.i_clk)
                    _check_retry_hold(dut)
                else:
                    raise AssertionError(f"interrupt failed to arm, {case}")

            dut.i_sq_committed_empty.value = 1
            await Timer(1, unit="ns")
            assert dut.o_trap_taken.value and dut.o_trap_or_xret_taken.value, case
            if irq is None:
                supervisor = priv < PRIV_M and bool(edeleg & (1 << fault))
                cause, pc, offset = fault, 0x3000, 0
            else:
                supervisor = bool(ideleg & (1 << irq))
                cause, pc, offset = (1 << 63) | irq, 0x4000, 4 * irq
                value = 0
            assert bool(dut.o_trap_save_s.value) == supervisor, case
            assert bool(dut.o_trap_save_m.value) != supervisor, case
            assert int(dut.o_trap_cause.value) == cause, case
            assert int(dut.o_trap_pc.value) == pc, case
            assert int(dut.o_trap_value.value) == value, case
            target = (0x5FFC if supervisor else 0x1FFC) + offset
            assert int(dut.o_trap_target.value) == target, case
            assert int(dut.o_trap_entry_target.value) == target, case
            await RisingEdge(dut.i_clk)

            # The discarded head can signal its fault through the flush.
            # Clear all interrupt sources and return to the saved PC.
            _drive_defaults(dut)
            dut.i_priv.value = PRIV_S if supervisor else PRIV_M
            dut.i_exception_valid.value = 1
            dut.i_exception_cause.value = fault
            await FallingEdge(dut.i_clk)
            assert not dut.o_trap_or_xret_taken.value, case
            await RisingEdge(dut.i_clk)
            dut.i_exception_valid.value = 0
            if supervisor:
                dut.i_sepc.value = pc
                dut.i_sret_start.value = 1
            else:
                dut.i_mepc.value = pc
                dut.i_mret_start.value = 1
            await FallingEdge(dut.i_clk)
            assert not dut.o_trap_taken.value, case
            assert _xret_taken(dut) == [int(not supervisor), int(supervisor), 0], case
            assert int(dut.o_trap_target.value) == pc, case
            await RisingEdge(dut.i_clk)


if RVY:

    @cocotb.test()
    async def test_device_read_shield_does_not_defer_exceptions(dut: Any) -> None:
        """An illegal-instruction exception takes with the device shield active."""
        await _check_head_shield_exception(dut, "device_read", 2)

    @cocotb.test()
    async def test_pending_pcc_exception_loses_to_interrupt(dut: Any) -> None:
        """The armed machine timer wins over a registered delegated PCC exception."""
        await _check_timer_at_withdrawal(dut, supervisor=False, contender="pcc")

    @cocotb.test()
    async def test_pcc_fault_follows_registered_exception(dut: Any) -> None:
        """Override fetch faults alone and delegate by the final cause."""
        start_clock_low(dut, 10)
        for raw in (1, 12, 2, 4, 13, 33):
            for fault in (False, True):
                await _reset(dut)
                dut.i_priv.value = PRIV_U
                dut.i_medeleg.value = 1 << 32
                dut.i_exception_valid.value = 1
                dut.i_exception_cause.value = raw
                dut.i_exception_pcc_fault.value = fault
                dut.i_exception_tval.value = 0x3002
                await RisingEdge(dut.i_clk)
                dut.i_exception_valid.value = 0
                dut.i_exception_pcc_fault.value = not fault
                dut.i_exception_tval.value = 0xDEAD
                await Timer(1, unit="ns")
                override = fault and raw in (1, 12)
                assert dut.o_trap_taken.value
                assert int(dut.o_trap_to_s.value) == int(override)
                assert int(dut.o_trap_cause.value) == (32 if override else raw)
                assert int(dut.o_trap_value.value) == (0 if override else 0x3002)
                assert int(dut.o_trap_pc.value) == 0x3000

    @cocotb.test()
    async def test_rvy_cheri_causes_delegate_by_their_own_medeleg_bit(dut: Any) -> None:
        """Causes 32 to 36 delegate by medeleg bits 32 to 36, never by a low alias."""
        start_clock_low(dut, 10)
        for cause in range(32, 37):
            for medeleg, to_s in (
                (0, False),
                (1 << cause, True),
                # Every other bit set, including the low-bit aliases 0 to 4.
                (((1 << 37) - 1) & ~(1 << cause), False),
            ):
                await _reset(dut)
                dut.i_priv.value = PRIV_U
                dut.i_medeleg.value = medeleg
                dut.i_exception_cause.value = cause
                dut.i_exception_valid.value = 1
                await RisingEdge(dut.i_clk)
                dut.i_exception_valid.value = 0
                await Timer(1, unit="ns")
                assert int(dut.o_trap_taken.value) == 1, cause
                assert int(dut.o_trap_to_s.value) == int(to_s), (cause, hex(medeleg))
                assert int(dut.o_trap_cause.value) == cause
                assert int(dut.o_trap_target.value) == (0x5000 if to_s else 0x1000)

    @cocotb.test()
    async def test_rvy_cheri_causes_from_m_never_delegate(dut: Any) -> None:
        """A CHERI exception taken in M mode stays in M mode."""
        start_clock_low(dut, 10)
        for cause in range(32, 37):
            await _reset(dut)
            dut.i_priv.value = PRIV_M
            dut.i_medeleg.value = (1 << 37) - 1
            dut.i_exception_cause.value = cause
            dut.i_exception_valid.value = 1
            await RisingEdge(dut.i_clk)
            dut.i_exception_valid.value = 0
            await Timer(1, unit="ns")
            assert int(dut.o_trap_taken.value) == 1, cause
            assert int(dut.o_trap_to_s.value) == 0, cause
            assert int(dut.o_trap_cause.value) == cause
