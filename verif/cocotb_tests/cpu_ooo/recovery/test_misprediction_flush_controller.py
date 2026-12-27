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

"""Unit tests for the CPU OOO misprediction flush controller."""

from collections.abc import Mapping
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import COMMIT_FIELDS
from cocotb_tests.cpu_structs import (
    MISPREDICT_COMMIT_FIELDS,
    CORRECT_BRANCH_COMMIT_FIELDS,
)
from utils.packed_structs import (
    pack_struct as _pack_struct,
    unpack_struct as _unpack_struct,
)


CLOCK_PERIOD_NS = 10
ROB_TAG_WIDTH = 5
CHECKPOINT_ID_WIDTH = 4
NUM_CHECKPOINTS = 12


def _pack_commit(fields: Mapping[str, int | bool]) -> int:
    """Pack a reorder_buffer_commit_t value."""
    return _pack_struct(COMMIT_FIELDS, fields)


def _read_mispredict_commit_q(dut: Any) -> dict[str, Any]:
    """Read and unpack the captured commit-time misprediction payload."""
    return _unpack_struct(
        MISPREDICT_COMMIT_FIELDS,
        int(dut.o_mispredict_commit_q.value),
    )


def _read_correct_branch_commit_q(dut: Any) -> dict[str, Any]:
    """Read and unpack the captured correct branch commit payload."""
    return _unpack_struct(
        CORRECT_BRANCH_COMMIT_FIELDS,
        int(dut.o_correct_branch_commit_q.value),
    )


def _read_correct_branch_commit_q_2(dut: Any) -> dict[str, Any]:
    """Read and unpack the captured slot-2 correct branch payload."""
    return _unpack_struct(
        CORRECT_BRANCH_COMMIT_FIELDS,
        int(dut.o_correct_branch_commit_q_2.value),
    )


def _pack_checkpoint_owner_tags(owner_tags: Mapping[int, int]) -> int:
    """Pack checkpoint ROB tags for a packed [NumCheckpoints-1:0][tag] port."""
    packed = 0
    for checkpoint_id, tag in owner_tags.items():
        assert 0 <= checkpoint_id < NUM_CHECKPOINTS
        packed |= (tag & ((1 << ROB_TAG_WIDTH) - 1)) << (checkpoint_id * ROB_TAG_WIDTH)
    return packed


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to their idle values."""
    dut.i_rob_commit_misprediction_raw.value = 0
    dut.i_rob_commit_correct_branch_raw.value = 0
    dut.i_rob_commit_comb.value = 0
    dut.i_rob_commit_correct_branch_2_raw.value = 0
    dut.i_rob_commit_comb_2.value = 0
    dut.i_early_mispredict_active.value = 0
    dut.i_early_mispredict_pending.value = 0
    dut.i_early_mispredict_fire.value = 0
    dut.i_early_backend_recovery_pending.value = 0
    dut.i_early_backend_recovery_pending_next.value = 0
    dut.i_head_tag.value = 0
    dut.i_early_mispredict_tag.value = 0
    dut.i_early_backend_flush_tag.value = 0
    dut.i_early_mispredict_checkpoint_id.value = 0
    dut.i_trap_taken.value = 0
    dut.i_mret_taken.value = 0
    dut.i_fence_class_flush_event.value = 0
    dut.i_trap_taken_reg.value = 0
    dut.i_mret_taken_reg.value = 0
    dut.i_flush_for_trap.value = 0
    dut.i_flush_for_mret.value = 0
    dut.i_fence_i_flush.value = 0
    dut.i_active_fence_i_flush.value = 0
    dut.i_fence_i_target_pc.value = 0
    dut.i_checkpoint_in_use.value = 0
    dut.i_checkpoint_younger_than_flush.value = 0
    dut.i_checkpoint_owner_tag.value = 0


async def _setup_test(dut: Any) -> None:
    """Start the clock, reset the controller, and clear all inputs."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _advance_cycle(dut: Any) -> None:
    """Advance one clock edge and let registered outputs settle."""
    await RisingEdge(dut.i_clk)
    await _settle()


def _drive_early_recovery(dut: Any, active: bool) -> None:
    """Drive the early-recovery redirect phase.

    The controller decodes its broadcasts from the registered pending flag,
    so the core's ``active`` (pending qualified by the full-flush sources)
    never appears without ``pending``.
    """
    dut.i_early_mispredict_pending.value = int(active)
    dut.i_early_mispredict_active.value = int(active)


async def _raise_full_flush(
    dut: Any, *, trap: bool = False, mret: bool = False, fence_i: bool = False
) -> None:
    """Assert a full-flush source the way the core does.

    The source event (trap or MRET taken, or a FENCE-class retirement from the
    serializer) arrives one cycle before its registered copy. The controller
    registers that event into the full-flush kill, so the flush broadcasts
    appear with the registered inputs on the following cycle.
    """
    dut.i_trap_taken.value = int(trap)
    dut.i_mret_taken.value = int(mret)
    dut.i_fence_class_flush_event.value = int(fence_i)
    await _advance_cycle(dut)
    dut.i_trap_taken.value = 0
    dut.i_mret_taken.value = 0
    dut.i_fence_class_flush_event.value = 0
    dut.i_trap_taken_reg.value = int(trap)
    dut.i_mret_taken_reg.value = int(mret)
    dut.i_flush_for_trap.value = int(trap)
    dut.i_flush_for_mret.value = int(mret)
    dut.i_fence_i_flush.value = int(fence_i)
    await _settle()


async def _lower_full_flush(dut: Any) -> None:
    """Release a full-flush source after its broadcast cycle.

    The registered kill drops on the same edge as the registered inputs, so
    the inputs stay asserted across that edge and clear only afterwards.
    """
    await _advance_cycle(dut)
    dut.i_trap_taken_reg.value = 0
    dut.i_mret_taken_reg.value = 0
    dut.i_flush_for_trap.value = 0
    dut.i_flush_for_mret.value = 0
    dut.i_fence_i_flush.value = 0
    await _settle()


def _drive_commit(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the ROB commit input struct."""
    dut.i_rob_commit_comb.value = _pack_commit(fields)


def _drive_commit_2(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the slot-2 ROB commit input struct."""
    dut.i_rob_commit_comb_2.value = _pack_commit(fields)


@cocotb.test()
async def test_registered_fetch_flush(dut: Any) -> None:
    """Fetch changes only at the capture edge, including overlapping requests."""
    await _setup_test(dut)
    dut.i_head_tag.value = 1
    dut.i_early_mispredict_tag.value = 2
    full = False
    flush = False
    # Adjacent inputs cover isolated, simultaneous and consecutive recoveries,
    # a native fence, a translation flush without a native fence, and reset.
    stimuli = (0, 1, 2, 3, 4, 5, 8, 9, 16, 17, 32, 33, 64, 127)
    for first in stimuli:
        for second in stimuli:
            for bits in (first, second):
                early, late, trap, xret, native, translation, reset = (
                    bool(bits & (1 << bit)) for bit in range(7)
                )
                dut.i_early_mispredict_fire.value = early
                dut.i_rob_commit_misprediction_raw.value = late
                dut.i_trap_taken.value = trap
                dut.i_mret_taken.value = xret
                dut.i_fence_class_flush_event.value = native or translation
                dut.i_rst.value = reset
                await _settle()
                assert bool(dut.o_fetch_flush.value) == flush
                await _advance_cycle(dut)
                early_pending = early and not (reset or full)
                late_pending = late and not (reset or full)
                fence = (native or translation) and not reset
                full = not reset and (trap or xret or fence)
                flush = full or early_pending or late_pending
                dut.i_trap_taken_reg.value = dut.i_flush_for_trap.value = (
                    trap and not reset
                )
                dut.i_mret_taken_reg.value = dut.i_flush_for_mret.value = (
                    xret and not reset
                )
                dut.i_fence_i_flush.value = fence
                dut.i_active_fence_i_flush.value = native and not reset
                dut.i_early_mispredict_pending.value = early_pending
                dut.i_early_mispredict_active.value = early_pending and not (
                    late_pending or full
                )
                await _settle()
                assert bool(dut.o_fetch_flush.value) == flush
                assert bool(dut.o_frontend_state_flush.value) == flush
                assert bool(dut.o_flush_pipeline.value) == flush


@cocotb.test()
async def test_commit_mispredict_captures_and_flushes_after_head(dut: Any) -> None:
    """Commit-time misprediction captures payload and flushes after the head."""
    await _setup_test(dut)

    checkpoint_mask = 0b10110110
    dut.i_checkpoint_in_use.value = checkpoint_mask
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 6,
            "has_checkpoint": True,
            "checkpoint_id": 3,
            "redirect_pc": 0x80000100,
            "pc": 0x80000080,
            "branch_taken": True,
            "branch_target": 0x80000200,
            "is_branch": True,
            "is_call": True,
            "is_compressed": True,
        },
    )
    dut.i_rob_commit_misprediction_raw.value = 1

    await _advance_cycle(dut)

    capture = _read_mispredict_commit_q(dut)
    assert dut.o_mispredict_recovery_pending.value
    assert capture["tag"] == 6
    assert capture["has_checkpoint"]
    assert capture["checkpoint_id"] == 3
    assert capture["redirect_pc"] == 0x80000100
    assert capture["pc"] == 0x80000080
    assert capture["branch_target"] == 0x80000200
    assert capture["branch_taken"]
    assert capture["is_branch"]
    assert capture["is_call"]
    assert capture["is_compressed"]
    assert dut.o_flush_pipeline.value
    assert dut.o_dispatch_flush.value
    assert dut.o_frontend_state_flush.value
    assert dut.o_flush_en.value
    assert int(dut.o_flush_tag.value) == 6
    assert dut.o_commit_recovery_flush_after_head.value
    assert dut.o_flush_after_head.value
    assert dut.o_checkpoint_restore.value
    assert int(dut.o_checkpoint_restore_id.value) == 3
    assert dut.o_checkpoint_free.value
    assert int(dut.o_checkpoint_free_id.value) == 3
    assert int(dut.o_checkpoint_flush_free_mask.value) == 0

    dut.i_rob_commit_misprediction_raw.value = 0
    await _advance_cycle(dut)

    assert not dut.o_mispredict_recovery_pending.value
    assert not dut.o_flush_en.value
    assert int(dut.o_checkpoint_flush_free_mask.value) == checkpoint_mask

    await _advance_cycle(dut)

    assert int(dut.o_checkpoint_flush_free_mask.value) == 0


@cocotb.test()
async def test_single_cycle_reset_during_recovery(dut: Any) -> None:
    """One reset cycle ends a recovery and keeps no tag from its own edge."""
    await _setup_test(dut)

    commit = {
        "valid": True,
        "tag": 6,
        "has_checkpoint": True,
        "checkpoint_id": 3,
        "redirect_pc": 0x80000100,
        "pc": 0x80000080,
        "is_branch": True,
    }
    dut.i_checkpoint_in_use.value = 0b1000
    _drive_commit(dut, commit)
    dut.i_rob_commit_misprediction_raw.value = 1
    await _advance_cycle(dut)
    assert dut.o_mispredict_recovery_pending.value
    assert dut.o_flush_en.value
    assert int(dut.o_flush_tag.value) == 6

    # A commit misprediction and an early recovery's launch share the reset edge.
    dut.i_early_backend_recovery_pending_next.value = 1
    dut.i_early_mispredict_tag.value = 9
    dut.i_rst.value = 1
    await _advance_cycle(dut)
    dut.i_rst.value = 0
    dut.i_early_backend_recovery_pending_next.value = 0
    dut.i_early_mispredict_tag.value = 0
    dut.i_rob_commit_misprediction_raw.value = 0
    await _settle()

    assert not dut.o_mispredict_recovery_pending.value
    assert not dut.o_flush_en.value
    assert int(dut.o_flush_tag.value) == 0
    assert not dut.o_flush_pipeline.value
    assert not dut.o_dispatch_flush.value
    assert not dut.o_commit_recovery_flush_after_head.value
    assert not dut.o_checkpoint_restore.value
    assert not dut.o_checkpoint_free.value
    assert int(dut.o_checkpoint_flush_free_mask.value) == 0

    # The next misprediction recovers as usual.
    _drive_commit(dut, {**commit, "tag": 11})
    dut.i_rob_commit_misprediction_raw.value = 1
    await _advance_cycle(dut)
    dut.i_rob_commit_misprediction_raw.value = 0
    assert dut.o_mispredict_recovery_pending.value
    assert dut.o_flush_en.value
    assert int(dut.o_flush_tag.value) == 11


@cocotb.test()
async def test_same_branch_early_recovery_suppresses_commit_mispredict(
    dut: Any,
) -> None:
    """Early recovery suppresses only the matching commit-time mispredict."""
    await _setup_test(dut)

    _drive_commit(dut, {"valid": True, "tag": 4, "has_checkpoint": True})
    dut.i_rob_commit_misprediction_raw.value = 1
    _drive_early_recovery(dut, True)
    dut.i_head_tag.value = 4
    dut.i_early_mispredict_tag.value = 4

    await _advance_cycle(dut)

    assert not dut.o_mispredict_recovery_pending.value

    _clear_inputs(dut)
    await _advance_cycle(dut)

    _drive_commit(dut, {"valid": True, "tag": 5, "has_checkpoint": True})
    dut.i_rob_commit_misprediction_raw.value = 1
    _drive_early_recovery(dut, True)
    dut.i_head_tag.value = 5
    dut.i_early_mispredict_tag.value = 4

    await _advance_cycle(dut)

    assert dut.o_mispredict_recovery_pending.value
    assert _read_mispredict_commit_q(dut)["tag"] == 5


@cocotb.test()
async def test_early_recovery_priority_and_checkpoint_free(dut: Any) -> None:
    """The early redirect phase restores the checkpoint; the backend phase frees it."""
    await _setup_test(dut)

    _drive_early_recovery(dut, True)
    dut.i_early_mispredict_checkpoint_id.value = 6
    await _settle()

    assert dut.o_flush_pipeline.value
    assert dut.o_frontend_state_flush.value
    assert not dut.o_flush_en.value
    assert dut.o_checkpoint_restore.value
    assert int(dut.o_checkpoint_restore_id.value) == 6
    assert not dut.o_checkpoint_free.value

    # The backend phase follows the redirect by one edge. While active, the
    # recovery unit's next state drives the controller's registered flush_en.
    # Both units capture i_early_mispredict_tag on that edge.
    dut.i_early_backend_recovery_pending_next.value = 1
    dut.i_early_mispredict_tag.value = 12
    await _advance_cycle(dut)
    dut.i_early_backend_recovery_pending_next.value = 0
    _drive_early_recovery(dut, False)
    dut.i_early_backend_recovery_pending.value = 1
    dut.i_early_backend_flush_tag.value = 12
    dut.i_checkpoint_younger_than_flush.value = 0b01010010
    await _settle()

    assert not dut.o_flush_pipeline.value
    assert dut.o_flush_en.value
    assert int(dut.o_flush_tag.value) == 12
    assert dut.o_checkpoint_free.value
    assert int(dut.o_checkpoint_free_id.value) == 6
    assert not dut.o_checkpoint_restore.value

    await _advance_cycle(dut)
    dut.i_early_backend_recovery_pending.value = 0

    assert int(dut.o_checkpoint_flush_free_mask.value) == 0b01010010


@cocotb.test()
async def test_full_flush_sources_override_partial_recovery(dut: Any) -> None:
    """Trap, MRET, and FENCE-class flushes override partial recovery."""
    await _setup_test(dut)

    for source in ("trap", "mret", "fence"):
        _clear_inputs(dut)
        # The backend recovery stays pending across the flush edge, so its
        # next state is high on the edge before it and on that edge; the unit
        # loads its backend flush tag from i_early_mispredict_tag then.
        dut.i_early_backend_recovery_pending_next.value = 1
        dut.i_early_mispredict_tag.value = 8
        await _advance_cycle(dut)
        dut.i_early_backend_recovery_pending.value = 1
        dut.i_early_backend_flush_tag.value = 8
        dut.i_early_mispredict_checkpoint_id.value = 2
        await _raise_full_flush(
            dut,
            trap=source == "trap",
            mret=source == "mret",
            fence_i=source == "fence",
        )

        assert dut.o_flush_pipeline.value
        assert dut.o_frontend_state_flush.value
        assert dut.o_full_flush_side_effect_kill.value
        assert dut.o_flush_all.value
        assert not dut.o_flush_en.value
        assert not dut.o_checkpoint_restore.value
        assert not dut.o_checkpoint_free.value

        dut.i_early_backend_recovery_pending_next.value = 0
        await _lower_full_flush(dut)
        dut.i_early_backend_recovery_pending.value = 0


@cocotb.test()
async def test_fence_i_captures_fallthrough_and_flushes_frontend(dut: Any) -> None:
    """FENCE-class operations capture fallthrough and later request full flush."""
    await _setup_test(dut)

    _drive_commit(
        dut,
        {
            "valid": True,
            "pc": 0x4000,
            "is_fence_i": True,
            "is_compressed": False,
        },
    )
    dut.i_fence_i_target_pc.value = 0x4004
    await _advance_cycle(dut)

    assert int(dut.o_fence_i_target_pc.value) == 0x4004

    _drive_commit(
        dut,
        {
            "valid": True,
            "pc": 0x5000,
            "is_fence_i": True,
            "is_compressed": True,
        },
    )
    dut.i_fence_i_target_pc.value = 0x5002
    await _advance_cycle(dut)

    assert int(dut.o_fence_i_target_pc.value) == 0x5002

    # Translation-class CSR retirement uses the same precise refetch
    # target capture; ordinary CSR captures are harmless if no event follows.
    _drive_commit(
        dut,
        {
            "valid": True,
            "pc": 0x6000,
            "is_csr": True,
        },
    )
    dut.i_fence_i_target_pc.value = 0x6004
    await _advance_cycle(dut)

    assert int(dut.o_fence_i_target_pc.value) == 0x6004

    _clear_inputs(dut)
    dut.i_fence_class_flush_event.value = 1
    await _settle()
    assert not dut.o_full_flush_side_effect_kill.value
    assert not dut.o_flush_all.value

    await _raise_full_flush(dut, fence_i=True)

    assert dut.o_flush_pipeline.value
    assert dut.o_full_flush_side_effect_kill.value
    assert dut.o_frontend_state_flush.value
    assert dut.o_flush_all.value
    assert not dut.o_flush_en.value

    await _lower_full_flush(dut)


@cocotb.test()
async def test_correct_branch_commit_frees_only_live_owned_checkpoint(
    dut: Any,
) -> None:
    """Correct branch commits free checkpoints only when their ROB tags match."""
    await _setup_test(dut)

    dut.i_checkpoint_in_use.value = 1 << 4
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({4: 7})
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 7,
            "checkpoint_id": 4,
            "pc": 0x7000,
            "branch_target": 0x7100,
            "branch_taken": False,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    dut.i_rob_commit_correct_branch_raw.value = 1

    await _advance_cycle(dut)

    capture = _read_correct_branch_commit_q(dut)
    assert dut.o_correct_branch_commit_pending.value
    assert capture["tag"] == 7
    assert capture["checkpoint_id"] == 4
    assert capture["pc"] == 0x7000
    assert capture["branch_target"] == 0x7100
    assert not capture["branch_taken"]
    assert capture["is_branch"]
    assert capture["is_compressed"]
    assert dut.o_checkpoint_free.value
    assert int(dut.o_checkpoint_free_id.value) == 4
    assert not dut.o_flush_pipeline.value
    assert not dut.o_flush_en.value

    _clear_inputs(dut)
    await _advance_cycle(dut)

    assert not dut.o_correct_branch_commit_pending.value
    assert not dut.o_checkpoint_free.value

    dut.i_checkpoint_in_use.value = 1 << 2
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({2: 8})
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 9,
            "checkpoint_id": 2,
            "pc": 0x7200,
            "branch_target": 0x7300,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    dut.i_rob_commit_correct_branch_raw.value = 1

    await _advance_cycle(dut)

    assert dut.o_correct_branch_commit_pending.value
    assert _read_correct_branch_commit_q(dut)["tag"] == 9
    assert not dut.o_checkpoint_free.value


@cocotb.test()
async def test_held_slot2_free_is_one_shot_across_checkpoint_reuse(dut: Any) -> None:
    """Held slot-2 records free their checkpoints once, even if an ID returns at the same tag.

    C0: slot-1 X (tag 5, checkpoint 4) and slot-2 A (tag 6, checkpoint 0)
    retire as correct branches. C1: slot-1 B (tag 7, checkpoint 2) and slot-2
    A2 (tag 8, checkpoint 1) retire; A's free pulses once at C1 and A moves
    into btb_s2_hold while A2 enters pending_2. C2: slot-1 C (tag 9,
    checkpoint 3) retires so A stays in btb_s2_hold and A2 stays held in
    pending_2; A2's free pulses once at C2. C3: checkpoints 0 and 1 are
    reallocated at A and A2's recycled ROB tags while both records remain
    held; neither may free a reallocated live checkpoint. A later slot-2
    capture still gets its own free.
    """
    await _setup_test(dut)

    in_use = (1 << 4) | (1 << 0) | (1 << 2) | (1 << 1) | (1 << 3)
    owners = {4: 5, 0: 6, 2: 7, 1: 8, 3: 9}
    dut.i_checkpoint_in_use.value = in_use
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags(owners)
    _drive_commit(
        dut,
        {"valid": True, "tag": 5, "checkpoint_id": 4, "pc": 0x1000, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_raw.value = 1
    _drive_commit_2(
        dut,
        {"valid": True, "tag": 6, "checkpoint_id": 0, "pc": 0x1004, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)  # C1

    _drive_commit(
        dut,
        {"valid": True, "tag": 7, "checkpoint_id": 2, "pc": 0x1008, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_raw.value = 1
    _drive_commit_2(
        dut,
        {"valid": True, "tag": 8, "checkpoint_id": 1, "pc": 0x100C, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _settle()
    assert dut.o_checkpoint_free_2.value, "A's checkpoint must be freed once"
    assert int(dut.o_checkpoint_free_id_2.value) == 0
    await _advance_cycle(dut)  # C2

    # A is now in btb_s2_hold and A2 is in pending_2; keep slot 1 busy.
    in_use &= ~((1 << 4) | (1 << 0))
    dut.i_checkpoint_in_use.value = in_use
    _drive_commit(
        dut,
        {"valid": True, "tag": 9, "checkpoint_id": 3, "pc": 0x1010, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_raw.value = 1
    dut.i_rob_commit_correct_branch_2_raw.value = 0
    await _settle()
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0x1004
    assert dut.o_checkpoint_free_2.value, "A2's checkpoint must be freed once"
    assert int(dut.o_checkpoint_free_id_2.value) == 1
    await _advance_cycle(dut)  # C3

    # Reallocate both recycled checkpoints at the exact same tags while A is in
    # btb_s2_hold and A2 stays held in pending_2.
    in_use |= (1 << 0) | (1 << 1)
    owners[0] = 6
    owners[1] = 8
    dut.i_checkpoint_in_use.value = in_use
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags(owners)
    dut.i_rob_commit_correct_branch_raw.value = 0
    await _settle()
    assert dut.o_btb_s2_hold_valid.value, (
        "the scenario needs A held in btb_s2_hold at C3"
    )
    assert dut.o_correct_branch_commit_pending_2_raw.value, (
        "the scenario needs A2's record still held in pending_2 at C3"
    )
    assert not dut.o_checkpoint_free_2.value, (
        "the held record freed a reallocated live checkpoint"
    )

    # A new slot-2 capture of R (tag 6, checkpoint 0) gets its own free.
    _drive_commit_2(
        dut,
        {"valid": True, "tag": 6, "checkpoint_id": 0, "pc": 0x1020, "is_branch": True},
    )
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)
    dut.i_rob_commit_correct_branch_2_raw.value = 0
    await _settle()
    assert dut.o_checkpoint_free_2.value
    assert int(dut.o_checkpoint_free_id_2.value) == 0


@cocotb.test()
async def test_raw_slot2_training_pending_survives_early_recovery_until_service(
    dut: Any,
) -> None:
    """Early recovery neither hides nor consumes a deferred slot-2 late candidate."""
    await _setup_test(dut)

    _drive_commit_2(
        dut,
        {
            "valid": True,
            "tag": 11,
            "checkpoint_id": 3,
            "pc": 0x8400,
            "branch_target": 0x8500,
            "branch_taken": True,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)

    capture = _read_correct_branch_commit_q_2(dut)
    assert dut.o_correct_branch_commit_pending_2_raw.value
    assert not dut.o_btb_s2_hold_valid.value
    assert capture["tag"] == 11
    assert capture["pc"] == 0x8400
    assert capture["branch_target"] == 0x8500
    assert capture["branch_taken"]
    assert capture["is_branch"]
    assert capture["is_compressed"]

    # Early recovery blocks direct service on this cycle, so the capture stays
    # visible combinationally and transfers into btb_s2_hold on the edge.
    _clear_inputs(dut)
    _drive_early_recovery(dut, True)
    await _settle()
    assert dut.o_correct_branch_commit_pending_2_raw.value

    await _advance_cycle(dut)
    assert not dut.o_correct_branch_commit_pending_2_raw.value
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0x8400
    assert int(dut.o_btb_s2_hold_branch_target.value) == 0x8500
    assert dut.o_btb_s2_hold_branch_taken.value
    assert dut.o_btb_s2_hold_is_compressed.value

    # While early recovery stays active, btb_s2_hold retains the entry.
    await _advance_cycle(dut)
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0x8400

    # Once every higher-priority source is quiet, the hold entry drains on this edge.
    _drive_early_recovery(dut, False)
    await _settle()
    assert dut.o_btb_s2_hold_valid.value

    await _advance_cycle(dut)
    assert not dut.o_btb_s2_hold_valid.value
    assert not dut.o_correct_branch_commit_pending_2_raw.value


@cocotb.test()
async def test_correct_commits_capture_call_and_return_class(dut: Any) -> None:
    """Each slot's capture carries its own jump's call and return class."""
    await _setup_test(dut)
    jump = {
        "valid": True,
        "branch_target": 0x9100,
        "branch_taken": True,
        "is_branch": True,
        "is_jalr": True,
    }
    for call, ret in ((False, True), (True, False), (True, True), (False, False)):
        _drive_commit(
            dut, {**jump, "tag": 3, "pc": 0x9000, "is_call": call, "is_return": ret}
        )
        _drive_commit_2(
            dut, {**jump, "tag": 4, "pc": 0x9004, "is_call": ret, "is_return": call}
        )
        dut.i_rob_commit_correct_branch_raw.value = 1
        dut.i_rob_commit_correct_branch_2_raw.value = 1
        await _advance_cycle(dut)
        first = _read_correct_branch_commit_q(dut)
        second = _read_correct_branch_commit_q_2(dut)
        assert (first["pc"], first["is_call"], first["is_return"]) == (
            0x9000,
            call,
            ret,
        )
        assert (second["pc"], second["is_call"], second["is_return"]) == (
            0x9004,
            ret,
            call,
        )
        _clear_inputs(dut)
        for _ in range(2):
            await _advance_cycle(dut)
        assert not dut.o_correct_branch_commit_pending.value
        assert not dut.o_correct_branch_commit_pending_2_raw.value
        assert not dut.o_btb_s2_hold_valid.value


@cocotb.test()
async def test_two_consecutive_both_cond_commits_drain_both_slot2_entries(
    dut: Any,
) -> None:
    """Two consecutive dual-branch commits drain both slot-2 BTB updates without double-free."""
    await _setup_test(dut)

    in_use = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3)
    owners = {0: 1, 1: 2, 2: 3, 3: 4}
    dut.i_checkpoint_in_use.value = in_use
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags(owners)

    # C0: commit (A1, B1)
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 1,
            "checkpoint_id": 0,
            "pc": 0xA100,
            "branch_target": 0xA180,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    _drive_commit_2(
        dut,
        {
            "valid": True,
            "tag": 2,
            "checkpoint_id": 1,
            "pc": 0xB100,
            "branch_target": 0xB180,
            "branch_taken": False,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    dut.i_rob_commit_correct_branch_raw.value = 1
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)  # C1: A1 trains; B1 frees ckpt 1 from the capture

    assert dut.o_correct_branch_commit_pending.value
    assert _read_correct_branch_commit_q(dut)["pc"] == 0xA100
    assert dut.o_correct_branch_commit_pending_2_raw.value
    assert _read_correct_branch_commit_q_2(dut)["pc"] == 0xB100
    assert not dut.o_btb_s2_hold_valid.value
    assert dut.o_checkpoint_free.value and int(dut.o_checkpoint_free_id.value) == 0
    assert dut.o_checkpoint_free_2.value and int(dut.o_checkpoint_free_id_2.value) == 1

    # C1: commit (A2, B2) back-to-back
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 3,
            "checkpoint_id": 2,
            "pc": 0xA200,
            "branch_target": 0xA280,
            "branch_taken": False,
            "is_branch": True,
        },
    )
    _drive_commit_2(
        dut,
        {
            "valid": True,
            "tag": 4,
            "checkpoint_id": 3,
            "pc": 0xB200,
            "branch_target": 0xB280,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    await _advance_cycle(
        dut
    )  # C2: A2 trains; B1 in hold; B2 in pending_2 (frees ckpt 3)

    _clear_inputs(dut)
    dut.i_checkpoint_in_use.value = in_use
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags(owners)
    await _settle()
    assert dut.o_correct_branch_commit_pending.value
    assert _read_correct_branch_commit_q(dut)["pc"] == 0xA200
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0xB100
    assert int(dut.o_btb_s2_hold_branch_target.value) == 0xB180
    assert not dut.o_btb_s2_hold_branch_taken.value
    assert dut.o_btb_s2_hold_is_compressed.value
    assert dut.o_correct_branch_commit_pending_2_raw.value
    assert _read_correct_branch_commit_q_2(dut)["pc"] == 0xB200
    assert dut.o_checkpoint_free.value and int(dut.o_checkpoint_free_id.value) == 2
    assert dut.o_checkpoint_free_2.value and int(dut.o_checkpoint_free_id_2.value) == 3

    await _advance_cycle(dut)  # C3: B1 is selected; B2 remains in the capture
    assert not dut.o_correct_branch_commit_pending.value
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0xB100
    assert dut.o_correct_branch_commit_pending_2_raw.value
    assert _read_correct_branch_commit_q_2(dut)["pc"] == 0xB200
    assert not dut.o_checkpoint_free_2.value

    await _advance_cycle(dut)  # C4: B2 is selected from the hold; the capture is empty
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0xB200
    assert int(dut.o_btb_s2_hold_branch_target.value) == 0xB280
    assert dut.o_btb_s2_hold_branch_taken.value
    assert not dut.o_correct_branch_commit_pending_2_raw.value
    assert not dut.o_checkpoint_free_2.value

    await _advance_cycle(dut)  # C5: completely drained
    assert not dut.o_btb_s2_hold_valid.value
    assert not dut.o_correct_branch_commit_pending_2_raw.value
    assert not dut.o_checkpoint_free_2.value


@cocotb.test()
async def test_btb_s2_hold_survives_commit_recovery_and_clears_on_full_flush_and_reset(
    dut: Any,
) -> None:
    """btb_s2_hold survives commit recovery, drains afterwards, and clears on full flush/reset."""
    await _setup_test(dut)

    # Defer slot-2 branch behind a slot-1 branch.
    _drive_commit(dut, {"valid": True, "tag": 1, "pc": 0xC100, "is_branch": True})
    _drive_commit_2(
        dut,
        {
            "valid": True,
            "tag": 2,
            "pc": 0xC200,
            "branch_target": 0xC280,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    dut.i_rob_commit_correct_branch_raw.value = 1
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)  # C1: pending_1=C100, pending_2=C200

    # Launch commit-time misprediction for next cycle while C200 moves into hold.
    _clear_inputs(dut)
    _drive_commit(dut, {"valid": True, "tag": 3, "pc": 0xC300, "is_branch": True})
    dut.i_rob_commit_misprediction_raw.value = 1
    await _advance_cycle(dut)  # C2: mispredict_recovery_pending=1, hold=C200

    _clear_inputs(dut)
    await _settle()
    assert dut.o_mispredict_recovery_pending.value
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0xC200

    await _advance_cycle(dut)  # C3: recovery ends, hold still present to drain now
    assert not dut.o_mispredict_recovery_pending.value
    assert dut.o_btb_s2_hold_valid.value
    assert int(dut.o_btb_s2_hold_pc.value) == 0xC200

    await _advance_cycle(dut)  # C4: drained cleanly
    assert not dut.o_btb_s2_hold_valid.value

    # Verify full flush (FENCE.I / trap / xRET) clears btb_s2_hold cleanly.
    for flush_kind in ("trap", "mret", "fence"):
        _clear_inputs(dut)
        _drive_commit(dut, {"valid": True, "tag": 4, "pc": 0xD100, "is_branch": True})
        _drive_commit_2(dut, {"valid": True, "tag": 5, "pc": 0xD200, "is_branch": True})
        dut.i_rob_commit_correct_branch_raw.value = 1
        dut.i_rob_commit_correct_branch_2_raw.value = 1
        await _advance_cycle(dut)
        _clear_inputs(dut)
        await _raise_full_flush(
            dut,
            trap=flush_kind == "trap",
            mret=flush_kind == "mret",
            fence_i=flush_kind == "fence",
        )
        # During the full-flush cycle itself, hold was loaded at the edge before
        # flush_all asserted; the flush edge clears hold to 0.
        await _lower_full_flush(dut)
        assert not dut.o_btb_s2_hold_valid.value

    # Reset with a pending capture, then with both the hold and capture occupied.
    for fill_hold in (False, True):
        _clear_inputs(dut)
        _drive_commit(dut, {"valid": True, "tag": 6, "pc": 0xE100, "is_branch": True})
        _drive_commit_2(dut, {"valid": True, "tag": 7, "pc": 0xE200, "is_branch": True})
        dut.i_rob_commit_correct_branch_raw.value = 1
        dut.i_rob_commit_correct_branch_2_raw.value = 1
        await _advance_cycle(dut)
        assert dut.o_correct_branch_commit_pending_2_raw.value
        assert not dut.o_btb_s2_hold_valid.value
        _clear_inputs(dut)
        if fill_hold:
            _drive_commit_2(
                dut, {"valid": True, "tag": 8, "pc": 0xE300, "is_branch": True}
            )
            dut.i_rob_commit_correct_branch_2_raw.value = 1
            await _advance_cycle(dut)
            assert dut.o_btb_s2_hold_valid.value
            assert int(dut.o_btb_s2_hold_pc.value) == 0xE200
            assert dut.o_correct_branch_commit_pending_2_raw.value
            assert _read_correct_branch_commit_q_2(dut)["pc"] == 0xE300
            _clear_inputs(dut)

        dut.i_rst.value = 1
        await _advance_cycle(dut)
        dut.i_rst.value = 0
        await _settle()
        assert not dut.o_btb_s2_hold_valid.value
        assert not dut.o_correct_branch_commit_pending_2_raw.value


@cocotb.test()
async def test_btb_s2_hold_respects_cold_return_policy(dut: Any) -> None:
    """Non-training slot 1 does not trigger hold; JAL/return deferral matches COLD_RETURN."""
    await _setup_test(dut)
    cold_return = bool(int(dut.COLD_RETURN.value))

    # Non-return JALR in slot 1 alongside conditional slot 2: slot 2 serves
    # directly on C1 without ever populating btb_s2_hold.
    _drive_commit(
        dut,
        {
            "valid": True,
            "tag": 1,
            "pc": 0xF100,
            "is_branch": True,
            "is_jalr": True,
            "is_return": False,
        },
    )
    _drive_commit_2(dut, {"valid": True, "tag": 2, "pc": 0xF200, "is_branch": True})
    dut.i_rob_commit_correct_branch_raw.value = 1
    dut.i_rob_commit_correct_branch_2_raw.value = 1
    await _advance_cycle(dut)
    _clear_inputs(dut)
    await _advance_cycle(dut)
    assert not dut.o_btb_s2_hold_valid.value
    assert not dut.o_correct_branch_commit_pending_2_raw.value

    # A not-taken conditional takes the training port. The next instruction
    # can train on a later cycle only if it is a JAL or a return. Distinguish
    # both link classes on each path, including JALR x5,0(x1) (pop and push).
    for is_jal, is_call, is_ret, expect_hold in (
        (False, False, False, False),  # JALR x0,0(x2)
        (False, True, False, False),  # JALR x1,0(x2)
        (True, False, False, cold_return),  # JAL x0
        (True, True, False, cold_return),  # JAL x1
        (False, False, True, cold_return),  # JALR x0,0(x1)
        (False, True, True, cold_return),  # JALR x5,0(x1)
    ):
        _clear_inputs(dut)
        _drive_commit(dut, {"valid": True, "tag": 3, "pc": 0xF3FC, "is_branch": True})
        _drive_commit_2(
            dut,
            {
                "valid": True,
                "tag": 4,
                "pc": 0xF400,
                "branch_target": 0xF480,
                "branch_taken": True,
                "is_branch": True,
                "is_jal": is_jal,
                "is_jalr": not is_jal,
                "is_call": is_call,
                "is_return": is_ret,
            },
        )
        dut.i_rob_commit_correct_branch_raw.value = 1
        dut.i_rob_commit_correct_branch_2_raw.value = 1
        await _advance_cycle(dut)
        _clear_inputs(dut)
        await _advance_cycle(dut)
        assert bool(dut.o_btb_s2_hold_valid.value) is expect_hold
        if expect_hold:
            assert int(dut.o_btb_s2_hold_pc.value) == 0xF400
            assert int(dut.o_btb_s2_hold_branch_target.value) == 0xF480
            assert dut.o_btb_s2_hold_branch_taken.value
            assert not dut.o_btb_s2_hold_is_compressed.value
            assert bool(dut.o_btb_s2_hold_is_jal.value) is is_jal
            assert bool(dut.o_btb_s2_hold_is_jalr.value) is (not is_jal)
            assert bool(dut.o_btb_s2_hold_is_call.value) is is_call
            assert bool(dut.o_btb_s2_hold_is_return.value) is is_ret
            await _advance_cycle(dut)
            assert not dut.o_btb_s2_hold_valid.value
