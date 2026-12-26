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

"""Unit tests for the CPU OOO from_ex_comb synthesizer."""

from collections.abc import Mapping
from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import MASK_XLEN
from cocotb_tests.cpu_structs import (
    FROM_EX_FIELDS,
    MISPREDICT_COMMIT_FIELDS,
    CORRECT_BRANCH_COMMIT_FIELDS,
)
from utils.packed_structs import (
    pack_struct as _pack_struct,
    unpack_struct as _unpack_struct,
)


ROB_TAG_WIDTH = 5
CHECKPOINT_ID_WIDTH = 4
RAS_PTR_BITS = 4


def _pack_mispredict_commit(fields: Mapping[str, int | bool]) -> int:
    """Pack a mispredict_commit_capture_t value."""
    return _pack_struct(MISPREDICT_COMMIT_FIELDS, fields)


def _pack_correct_branch_commit(fields: Mapping[str, int | bool]) -> int:
    """Pack a correct_branch_commit_capture_t value."""
    return _pack_struct(CORRECT_BRANCH_COMMIT_FIELDS, fields)


def _read_from_ex(dut: Any) -> dict[str, Any]:
    """Read and unpack the synthesized from_ex_comb_t output."""
    return _unpack_struct(FROM_EX_FIELDS, int(dut.o_from_ex_comb.value))


async def _settle(dut: Any) -> None:
    """Settle outputs, then sample the RTL consistency checks."""
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_clk.value = 1
    await Timer(1, unit="ns")


def _clear_inputs(dut: Any) -> None:
    """Drive all synthesizer inputs to zero."""
    dut.i_early_mispredict_active.value = 0
    dut.i_early_mispredict_redirect_pc.value = 0
    dut.i_early_mispredict_pc.value = 0
    dut.i_early_mispredict_branch_target.value = 0
    dut.i_early_mispredict_branch_taken.value = 0
    dut.i_early_mispredict_is_compressed.value = 0
    dut.i_early_mispredict_is_jalr.value = 0
    dut.i_early_mispredict_is_call.value = 0
    dut.i_early_mispredict_is_return.value = 0
    dut.i_early_mispredict_is_jal.value = 0
    dut.i_restored_ras_tos.value = 0
    dut.i_restored_ras_valid_count.value = 0
    dut.i_restored_ras_top.value = 0
    dut.i_mispredict_recovery_pending.value = 0
    dut.i_mispredict_commit_q.value = 0
    dut.i_correct_branch_commit_pending.value = 0
    dut.i_correct_branch_commit_q.value = 0
    dut.i_btb_s2_hold_valid.value = 0
    dut.i_btb_s2_hold_pc.value = 0
    dut.i_btb_s2_hold_branch_target.value = 0
    dut.i_btb_s2_hold_branch_taken.value = 0
    dut.i_btb_s2_hold_is_compressed.value = 0
    dut.i_btb_s2_hold_is_call.value = 0
    dut.i_btb_s2_hold_is_return.value = 0
    dut.i_btb_s2_hold_is_jal.value = 0
    dut.i_btb_s2_hold_is_jalr.value = 0
    dut.i_correct_branch_commit_pending_2_raw.value = 0
    dut.i_correct_branch_commit_q_2.value = 0


async def _setup_test(dut: Any) -> None:
    """Initialize the combinational DUT inputs."""
    _clear_inputs(dut)
    await _settle(dut)


def _drive_mispredict_commit(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the commit-time misprediction path."""
    dut.i_mispredict_recovery_pending.value = 1
    dut.i_mispredict_commit_q.value = _pack_mispredict_commit(fields)


def _drive_correct_branch_commit(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the correctly-predicted branch commit path."""
    dut.i_correct_branch_commit_pending.value = 1
    dut.i_correct_branch_commit_q.value = _pack_correct_branch_commit(fields)


def _drive_btb_s2_hold(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the deferred slot-2 BTB-only hold path."""
    dut.i_btb_s2_hold_valid.value = 1
    dut.i_btb_s2_hold_pc.value = int(fields.get("pc", 0))
    dut.i_btb_s2_hold_branch_target.value = int(fields.get("branch_target", 0))
    dut.i_btb_s2_hold_branch_taken.value = int(bool(fields.get("branch_taken", False)))
    dut.i_btb_s2_hold_is_compressed.value = int(
        bool(fields.get("is_compressed", False))
    )
    dut.i_btb_s2_hold_is_call.value = int(bool(fields.get("is_call", False)))
    dut.i_btb_s2_hold_is_return.value = int(bool(fields.get("is_return", False)))
    dut.i_btb_s2_hold_is_jal.value = int(bool(fields.get("is_jal", False)))
    dut.i_btb_s2_hold_is_jalr.value = int(bool(fields.get("is_jalr", False)))


def _drive_correct_branch_commit_2(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the lower-priority slot-2 correct-branch commit path."""
    dut.i_correct_branch_commit_pending_2_raw.value = 1
    dut.i_correct_branch_commit_q_2.value = _pack_correct_branch_commit(fields)


def _assert_late_btb_candidate(
    dut: Any,
    *,
    pc: int,
    taken: bool,
) -> None:
    """Assert the late BTB counter-RMW candidate, which never depends on early recovery."""
    assert int(dut.o_btb_late_update_pc.value) == (pc & MASK_XLEN)
    assert bool(dut.o_btb_late_update_taken.value) is taken


def _assert_btb_update(
    output: Mapping[str, Any],
    *,
    pc: int,
    target: int,
    taken: bool,
    compressed: bool,
    call: bool = False,
    ret: bool = False,
    jump: bool = False,
) -> None:
    """Assert the BTB update payload fields; only a JAL or JALR is a jump."""
    assert output["btb_update"]
    assert output["btb_update_pc"] == (pc & MASK_XLEN)
    assert output["btb_update_target"] == (target & MASK_XLEN)
    assert output["btb_update_taken"] is taken
    assert output["btb_update_compressed"] is compressed
    assert output["btb_update_call"] is call
    assert output["btb_update_return"] is ret
    assert output["btb_update_jump"] is jump


@cocotb.test()
async def test_idle_output_is_zero(dut: Any) -> None:
    """With no recovery source pending, the synthesized bus is zero."""
    await _setup_test(dut)

    output = _read_from_ex(dut)

    assert all(value == 0 or value is False for value in output.values())
    _assert_late_btb_candidate(dut, pc=0, taken=False)


@cocotb.test()
async def test_early_jalr_trains_btb_and_replays_stack_operation(dut: Any) -> None:
    """A resolved indirect jump trains its class and replays its stack operation."""
    await _setup_test(dut)
    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_is_jalr.value = 1
    dut.i_early_mispredict_branch_taken.value = 1
    target = 0x0000_0002_8000_0140
    dut.i_early_mispredict_branch_target.value = target
    dut.i_early_mispredict_redirect_pc.value = target
    dut.i_restored_ras_tos.value = 14
    dut.i_restored_ras_valid_count.value = 16
    dut.i_restored_ras_top.value = 0x0000_0001_8000_0104

    for compressed, pc in ((False, 0x0000_0001_FFFF_FFFC), (True, MASK_XLEN - 1)):
        link = (pc + (2 if compressed else 4)) & MASK_XLEN
        dut.i_early_mispredict_pc.value = pc
        dut.i_early_mispredict_is_compressed.value = compressed
        for call, ret in ((False, False), (True, False), (False, True), (True, True)):
            dut.i_early_mispredict_is_call.value = call
            dut.i_early_mispredict_is_return.value = ret
            await _settle(dut)
            output = _read_from_ex(dut)
            assert output["branch_taken"] and output["branch_target_address"] == target
            _assert_btb_update(
                output,
                pc=pc,
                target=target,
                taken=True,
                compressed=compressed,
                call=call,
                ret=ret,
                jump=True,
            )
            assert output["ras_misprediction"]
            assert output["ras_restore_tos"] == 14
            assert output["ras_restore_valid_count"] == 16
            assert output["ras_restore_top"] == 0x0000_0001_8000_0104
            assert output["ras_pop_after_restore"] is ret
            assert output["ras_push_after_restore"] is call
            if call:
                assert output["ras_push_address_after_restore"] == link

    _clear_inputs(dut)
    dut.i_early_mispredict_active.value = 1
    await _settle(dut)
    output = _read_from_ex(dut)
    _assert_btb_update(output, pc=0, target=0, taken=False, compressed=False)
    assert not output["ras_pop_after_restore"]
    assert not output["ras_push_after_restore"]


@cocotb.test()
async def test_early_jal_trains_btb_and_replays_call_push(dut: Any) -> None:
    """An early direct jump trains the BTB as a jump and pushes only calls."""
    await _setup_test(dut)
    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_is_jal.value = 1
    dut.i_early_mispredict_branch_taken.value = 1
    target = 0x0000_0002_8000_0380
    dut.i_early_mispredict_branch_target.value = target
    dut.i_early_mispredict_redirect_pc.value = target
    dut.i_restored_ras_tos.value = 4
    dut.i_restored_ras_valid_count.value = 5
    dut.i_restored_ras_top.value = 0x0000_0001_8000_0204
    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0x11111111,
            "pc": 0x22222222,
            "branch_target": 0x33333333,
            "branch_taken": False,
            "is_branch": True,
        },
    )

    for compressed, pc in ((False, 0x0000_0001_FFFF_FFFC), (True, MASK_XLEN - 1)):
        link = (pc + (2 if compressed else 4)) & MASK_XLEN
        dut.i_early_mispredict_pc.value = pc
        dut.i_early_mispredict_is_compressed.value = compressed
        # A direct jump is never a return even if i_early_mispredict_is_return is high.
        for call, ret in ((False, False), (True, False), (False, True), (True, True)):
            dut.i_early_mispredict_is_call.value = call
            dut.i_early_mispredict_is_return.value = ret
            await _settle(dut)
            output = _read_from_ex(dut)
            assert output["branch_taken"] and output["branch_target_address"] == target
            _assert_btb_update(
                output,
                pc=pc,
                target=target,
                taken=True,
                compressed=compressed,
                call=call,
                ret=False,
                jump=True,
            )
            assert output["ras_misprediction"]
            assert output["ras_restore_tos"] == 4
            assert output["ras_restore_valid_count"] == 5
            assert output["ras_restore_top"] == 0x0000_0001_8000_0204
            assert not output["ras_pop_after_restore"]
            assert output["ras_push_after_restore"] is call
            if call:
                assert output["ras_push_address_after_restore"] == link
            _assert_late_btb_candidate(dut, pc=0x22222222, taken=False)


@cocotb.test()
async def test_early_mispredict_has_priority_and_restores_ras(dut: Any) -> None:
    """Early recovery wins over commit paths and drives BTB/RAS restore."""
    await _setup_test(dut)

    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_redirect_pc.value = 0x80000100
    dut.i_early_mispredict_pc.value = 0x80000080
    dut.i_early_mispredict_branch_target.value = 0x80000200
    dut.i_early_mispredict_branch_taken.value = 0
    dut.i_early_mispredict_is_compressed.value = 1
    dut.i_restored_ras_tos.value = 3
    dut.i_restored_ras_valid_count.value = 5
    dut.i_restored_ras_top.value = 0x8000_0000_0000_0104
    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0x11111111,
            "pc": 0x22222222,
            "branch_target": 0x33333333,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    _drive_correct_branch_commit(
        dut,
        {
            "pc": 0x44444444,
            "branch_target": 0x55555555,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert output["branch_taken"]
    assert output["branch_target_address"] == 0x80000100
    _assert_btb_update(
        output,
        pc=0x80000080,
        target=0x80000200,
        taken=False,
        compressed=True,
    )
    assert output["ras_misprediction"]
    assert output["ras_restore_tos"] == 3
    assert output["ras_restore_valid_count"] == 5
    assert output["ras_restore_top"] == 0x8000_0000_0000_0104
    assert not output["ras_pop_after_restore"]
    assert not output["ras_push_after_restore"]
    # Early recovery selects the bus but does not qualify the late candidate.
    _assert_late_btb_candidate(dut, pc=0x22222222, taken=True)


@cocotb.test()
async def test_early_selected_bus_keeps_raw_slot2_as_late_candidate(dut: Any) -> None:
    """Early recovery drives the BTB write; a held slot-2 commit stays the late candidate."""
    await _setup_test(dut)

    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_redirect_pc.value = 0x80001000
    dut.i_early_mispredict_pc.value = 0x80001080
    dut.i_early_mispredict_branch_target.value = 0x80001100
    dut.i_early_mispredict_branch_taken.value = 0
    dut.i_early_mispredict_is_compressed.value = 1
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0x80002080,
            "branch_target": 0x80002100,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)
    assert output["branch_taken"]
    assert output["branch_target_address"] == 0x80001000
    _assert_btb_update(
        output,
        pc=0x80001080,
        target=0x80001100,
        taken=False,
        compressed=True,
    )
    _assert_late_btb_candidate(dut, pc=0x80002080, taken=True)


@cocotb.test()
async def test_commit_mispredict_branch_redirects_and_updates_btb(dut: Any) -> None:
    """Commit-time branch recovery redirects fetch and trains the BTB."""
    await _setup_test(dut)

    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0x100,
            "pc": 0x80,
            "branch_target": 0x180,
            "branch_taken": True,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert output["branch_taken"]
    assert output["branch_target_address"] == 0x100
    _assert_btb_update(output, pc=0x80, target=0x180, taken=True, compressed=True)
    assert not output["ras_misprediction"]
    _assert_late_btb_candidate(dut, pc=0x80, taken=True)


@cocotb.test()
async def test_commit_mispredict_jal_updates_btb(dut: Any) -> None:
    """Commit-time JAL recovery trains the BTB, typed as a call when it links."""
    await _setup_test(dut)

    for call in (False, True):
        _drive_mispredict_commit(
            dut,
            {
                "redirect_pc": 0x400,
                "pc": 0x300,
                "branch_target": 0x500,
                "branch_taken": True,
                "is_branch": True,
                "is_jal": True,
                "is_call": call,
            },
        )
        await _settle(dut)

        output = _read_from_ex(dut)

        assert output["branch_target_address"] == 0x400
        _assert_btb_update(
            output,
            pc=0x300,
            target=0x500,
            taken=True,
            compressed=False,
            call=call,
            jump=True,
        )
        _assert_late_btb_candidate(dut, pc=0x300, taken=True)


@cocotb.test()
async def test_commit_mispredict_jalr_updates_btb(dut: Any) -> None:
    """A JALR that is not a return trains the BTB with its target.

    That covers an indirect jump and an indirect call alike; the call is typed
    so that a later hit pushes the return address stack.
    """
    await _setup_test(dut)

    for call in (False, True):
        _drive_mispredict_commit(
            dut,
            {
                "redirect_pc": 0x700,
                "pc": 0x600,
                "branch_target": 0x710,
                "branch_taken": True,
                "is_branch": True,
                "is_jalr": True,
                "is_call": call,
            },
        )
        await _settle(dut)

        output = _read_from_ex(dut)

        assert output["branch_taken"]
        assert output["branch_target_address"] == 0x700
        _assert_btb_update(
            output,
            pc=0x600,
            target=0x710,
            taken=True,
            compressed=False,
            call=call,
            jump=True,
        )
        _assert_late_btb_candidate(dut, pc=0x600, taken=True)


@cocotb.test()
async def test_commit_mispredict_return_restores_and_pops_ras(dut: Any) -> None:
    """Mispredicted returns restore RAS state and request a pop."""
    await _setup_test(dut)

    dut.i_restored_ras_tos.value = 14
    dut.i_restored_ras_valid_count.value = 16
    dut.i_restored_ras_top.value = 0x904
    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0x900,
            "has_checkpoint": True,
            "checkpoint_id": 2,
            "pc": 0x880,
            "branch_target": 0x900,
            "branch_taken": True,
            "is_branch": True,
            "is_return": True,
            "is_jalr": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert output["ras_misprediction"]
    assert output["ras_restore_tos"] == 14
    assert output["ras_restore_valid_count"] == 16
    assert output["ras_restore_top"] == 0x904
    assert output["ras_pop_after_restore"]
    assert not output["ras_push_after_restore"]
    # The return trains its BTB entry as a return, with the target it took.
    _assert_btb_update(
        output,
        pc=0x880,
        target=0x900,
        taken=True,
        compressed=False,
        ret=True,
        jump=True,
    )


@cocotb.test()
async def test_commit_mispredict_call_restores_and_pushes_link(dut: Any) -> None:
    """Mispredicted calls restore RAS state and push the architectural link."""
    await _setup_test(dut)

    dut.i_restored_ras_tos.value = 1
    dut.i_restored_ras_valid_count.value = 2
    dut.i_restored_ras_top.value = 0xA04
    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0xA00,
            "has_checkpoint": True,
            "pc": 0xA80,
            "branch_target": 0xA00,
            "branch_taken": True,
            "is_branch": True,
            "is_call": True,
            "is_compressed": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert output["ras_misprediction"]
    assert output["ras_restore_tos"] == 1
    assert output["ras_restore_valid_count"] == 2
    assert output["ras_restore_top"] == 0xA04
    assert not output["ras_pop_after_restore"]
    assert output["ras_push_after_restore"]
    assert output["ras_push_address_after_restore"] == 0xA82


@cocotb.test()
async def test_commit_mispredict_coroutine_replays_pop_then_push(dut: Any) -> None:
    """With is_return and is_call set, recovery must replay both pop and push."""
    await _setup_test(dut)

    dut.i_restored_ras_tos.value = 2
    dut.i_restored_ras_valid_count.value = 2
    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0xB00,
            "has_checkpoint": True,
            "pc": 0xB80,
            "branch_target": 0xB00,
            "branch_taken": True,
            "is_branch": True,
            "is_call": True,
            "is_return": True,
            "is_jalr": True,
            "is_compressed": False,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert output["ras_misprediction"]
    assert output["ras_restore_tos"] == 2
    assert output["ras_restore_valid_count"] == 2
    # With both bits set, return_address_stack replaces the TOS instead of
    # deepening the stack. A push-only replay would leave the RAS one entry
    # too deep.
    assert output["ras_pop_after_restore"]
    assert output["ras_push_after_restore"]
    assert output["ras_push_address_after_restore"] == 0xB84
    _assert_btb_update(
        output,
        pc=0xB80,
        target=0xB00,
        taken=True,
        compressed=False,
        call=True,
        ret=True,
        jump=True,
    )


@cocotb.test()
async def test_correct_branch_commit_updates_btb_without_redirect(dut: Any) -> None:
    """Correct branch commit updates the BTB without redirect or RAS restore."""
    await _setup_test(dut)

    _drive_correct_branch_commit(
        dut,
        {
            "tag": 4,
            "checkpoint_id": 1,
            "pc": 0xB00,
            "branch_target": 0xB80,
            "branch_taken": False,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)

    assert not output["branch_taken"]
    assert output["branch_target_address"] == 0
    _assert_btb_update(output, pc=0xB00, target=0xB80, taken=False, compressed=True)
    assert not output["ras_misprediction"]
    _assert_late_btb_candidate(dut, pc=0xB00, taken=False)


@cocotb.test()
async def test_late_candidate_preserves_correct_commit_slot_priority(dut: Any) -> None:
    """Slot 1 beats slot 2, and slot 2 is selected when it is the only arm."""
    await _setup_test(dut)

    _drive_correct_branch_commit(
        dut,
        {
            "pc": 0xD00,
            "branch_target": 0xD80,
            "branch_taken": False,
            "is_branch": True,
        },
    )
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0xE00,
            "branch_target": 0xE80,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)
    _assert_btb_update(
        output,
        pc=0xD00,
        target=0xD80,
        taken=False,
        compressed=False,
    )
    _assert_late_btb_candidate(dut, pc=0xD00, taken=False)

    _clear_inputs(dut)
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0xE00,
            "branch_target": 0xE80,
            "branch_taken": True,
            "is_branch": True,
            "is_compressed": True,
        },
    )
    await _settle(dut)

    output = _read_from_ex(dut)
    _assert_btb_update(
        output,
        pc=0xE00,
        target=0xE80,
        taken=True,
        compressed=True,
    )
    _assert_late_btb_candidate(dut, pc=0xE00, taken=True)


@cocotb.test()
async def test_correct_jal_and_jalr_commits_do_not_update_btb(dut: Any) -> None:
    """Correct non-return JALRs never train at commit; JALs install only with COLD_RETURN.

    With COLD_RETURN clear, neither a correct JAL nor a correct non-return JALR
    updates the BTB from either commit slot. With COLD_RETURN set, a correct
    JAL in either slot emits a weak-install jump update (branch_taken=0,
    btb_update_taken=1, btb_update_jump=1, btb_update_return=0), while a
    correct non-return JALR still trains nothing.
    """
    await _setup_test(dut)
    cold_return = bool(int(dut.COLD_RETURN.value))

    for drive in (_drive_correct_branch_commit, _drive_correct_branch_commit_2):
        # Non-return JALRs (plain indirect jump and indirect call) never install.
        for call in (False, True):
            _clear_inputs(dut)
            drive(
                dut,
                {
                    "pc": 0xC00,
                    "branch_target": 0xD00,
                    "branch_taken": True,
                    "is_branch": True,
                    "is_jal": False,
                    "is_jalr": True,
                    "is_call": call,
                    "is_return": False,
                },
            )
            await _settle(dut)

            output = _read_from_ex(dut)
            assert not output["branch_taken"]
            assert not output["ras_misprediction"]
            assert not output["btb_update"]

        # Direct JALs install only when COLD_RETURN is set, and are never returns
        # even if is_return is asserted alongside is_jal.
        for compressed, call, bogus_ret in (
            (False, False, False),
            (True, False, False),
            (False, True, False),
            (True, True, True),
        ):
            _clear_inputs(dut)
            drive(
                dut,
                {
                    "pc": 0xC00,
                    "branch_target": 0xD00,
                    "branch_taken": True,
                    "is_branch": True,
                    "is_jal": True,
                    "is_jalr": False,
                    "is_call": call,
                    "is_return": bogus_ret,
                    "is_compressed": compressed,
                },
            )
            await _settle(dut)

            output = _read_from_ex(dut)
            assert not output["branch_taken"]
            assert not output["ras_misprediction"]
            if not cold_return:
                assert not output["btb_update"]
                continue
            _assert_btb_update(
                output,
                pc=0xC00,
                target=0xD00,
                taken=True,
                compressed=compressed,
                call=call,
                ret=False,
                jump=True,
            )
            _assert_late_btb_candidate(dut, pc=0xC00, taken=True)


@cocotb.test()
async def test_correct_return_commit_installs_its_entry(dut: Any) -> None:
    """With COLD_RETURN set, a correct return in either slot installs its entry.

    The update is a jump without a recovery. With it clear, nothing is trained.
    """
    await _setup_test(dut)
    for drive in (_drive_correct_branch_commit, _drive_correct_branch_commit_2):
        for compressed, call in ((False, False), (True, False), (False, True)):
            _clear_inputs(dut)
            drive(
                dut,
                {
                    "pc": 0xC00,
                    "branch_target": 0xD00,
                    "branch_taken": True,
                    "is_branch": True,
                    "is_call": call,
                    "is_return": True,
                    "is_jalr": True,
                    "is_compressed": compressed,
                },
            )
            await _settle(dut)

            output = _read_from_ex(dut)
            assert not output["branch_taken"]
            assert not output["ras_misprediction"]
            if not int(dut.COLD_RETURN.value):
                assert not output["btb_update"]
                continue
            _assert_btb_update(
                output,
                pc=0xC00,
                target=0xD00,
                taken=True,
                compressed=compressed,
                call=call,
                ret=True,
                jump=True,
            )
            _assert_late_btb_candidate(dut, pc=0xC00, taken=True)


@cocotb.test()
async def test_return_install_yields_to_slot1_and_to_recovery(dut: Any) -> None:
    """A slot-2 return's install follows slot-1 training and every recovery."""
    await _setup_test(dut)
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0xE00,
            "branch_target": 0xE80,
            "branch_taken": True,
            "is_branch": True,
            "is_return": True,
            "is_jalr": True,
        },
    )
    _drive_correct_branch_commit(
        dut, {"pc": 0xD00, "branch_target": 0xD80, "is_branch": True}
    )
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0xD00, target=0xD80, taken=False, compressed=False
    )

    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0xF80,
            "pc": 0xF00,
            "branch_target": 0xF80,
            "branch_taken": True,
            "is_branch": True,
            "is_return": True,
            "is_jalr": True,
        },
    )
    await _settle(dut)
    output = _read_from_ex(dut)
    # A jump update with a recovery is ordinary training.
    assert output["branch_taken"]
    _assert_btb_update(
        output,
        pc=0xF00,
        target=0xF80,
        taken=True,
        compressed=False,
        ret=True,
        jump=True,
    )


@cocotb.test()
async def test_jal_install_yields_to_slot1_and_to_recovery(dut: Any) -> None:
    """A slot-2 JAL's install follows slot-1 training and every recovery."""
    await _setup_test(dut)
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0xE00,
            "branch_target": 0xE80,
            "branch_taken": True,
            "is_branch": True,
            "is_jal": True,
            "is_call": True,
        },
    )
    _drive_correct_branch_commit(
        dut, {"pc": 0xD00, "branch_target": 0xD80, "is_branch": True}
    )
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0xD00, target=0xD80, taken=False, compressed=False
    )

    _clear_inputs(dut)
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0xE00,
            "branch_target": 0xE80,
            "branch_taken": True,
            "is_branch": True,
            "is_jal": True,
            "is_call": True,
        },
    )
    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_redirect_pc.value = 0x1000
    dut.i_early_mispredict_pc.value = 0xF40
    dut.i_early_mispredict_branch_target.value = 0x1000
    dut.i_early_mispredict_branch_taken.value = 1
    await _settle(dut)
    output = _read_from_ex(dut)
    assert output["branch_taken"]
    _assert_btb_update(output, pc=0xF40, target=0x1000, taken=True, compressed=False)
    if int(dut.COLD_RETURN.value):
        _assert_late_btb_candidate(dut, pc=0xE00, taken=True)
    else:
        _assert_late_btb_candidate(dut, pc=0, taken=False)


@cocotb.test()
async def test_late_priority_recovery_s1_hold_s2(dut: Any) -> None:
    """Late BTB priority follows recovery > s1 > hold > s2, with late candidate independent of early."""
    await _setup_test(dut)

    _drive_mispredict_commit(
        dut,
        {
            "redirect_pc": 0x1100,
            "pc": 0x1000,
            "branch_target": 0x1100,
            "branch_taken": True,
            "is_branch": True,
        },
    )
    _drive_correct_branch_commit(
        dut,
        {
            "pc": 0x2000,
            "branch_target": 0x2100,
            "branch_taken": False,
            "is_branch": True,
        },
    )
    _drive_btb_s2_hold(
        dut,
        {
            "pc": 0x3000,
            "branch_target": 0x3100,
            "branch_taken": True,
            "is_compressed": True,
        },
    )
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0x4000,
            "branch_target": 0x4100,
            "branch_taken": False,
            "is_branch": True,
        },
    )
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0x1000, target=0x1100, taken=True, compressed=False
    )
    _assert_late_btb_candidate(dut, pc=0x1000, taken=True)

    # Drop commit recovery: slot-1 wins over hold and slot-2.
    dut.i_mispredict_recovery_pending.value = 0
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0x2000, target=0x2100, taken=False, compressed=False
    )
    _assert_late_btb_candidate(dut, pc=0x2000, taken=False)

    # Drop slot-1: deferred hold wins over direct slot-2.
    dut.i_correct_branch_commit_pending.value = 0
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0x3000, target=0x3100, taken=True, compressed=True
    )
    _assert_late_btb_candidate(dut, pc=0x3000, taken=True)

    # Early recovery overrides the bus while hold remains the late candidate.
    dut.i_early_mispredict_active.value = 1
    dut.i_early_mispredict_redirect_pc.value = 0x5100
    dut.i_early_mispredict_pc.value = 0x5000
    dut.i_early_mispredict_branch_target.value = 0x5100
    dut.i_early_mispredict_branch_taken.value = 0
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0x5000, target=0x5100, taken=False, compressed=False
    )
    _assert_late_btb_candidate(dut, pc=0x3000, taken=True)

    # Drop early recovery and hold: direct slot-2 wins.
    dut.i_early_mispredict_active.value = 0
    dut.i_btb_s2_hold_valid.value = 0
    await _settle(dut)
    _assert_btb_update(
        _read_from_ex(dut), pc=0x4000, target=0x4100, taken=False, compressed=False
    )
    _assert_late_btb_candidate(dut, pc=0x4000, taken=False)


@cocotb.test()
async def test_hold_and_slot2_bypass_non_training_slot1_with_cold_return_parity(
    dut: Any,
) -> None:
    """Non-training slot-1 commits do not block hold or slot-2; hold honors COLD_RETURN."""
    await _setup_test(dut)
    cold_return = bool(int(dut.COLD_RETURN.value))

    # Non-return JALR in slot 1 never wants BTB, so deferred hold drains immediately.
    _drive_correct_branch_commit(
        dut,
        {
            "pc": 0x6000,
            "branch_target": 0x6100,
            "branch_taken": True,
            "is_branch": True,
            "is_jalr": True,
            "is_return": False,
        },
    )
    _drive_btb_s2_hold(
        dut,
        {
            "pc": 0x6200,
            "branch_target": 0x6300,
            "branch_taken": True,
            "is_compressed": True,
        },
    )
    await _settle(dut)
    output = _read_from_ex(dut)
    assert not output["branch_taken"]
    _assert_btb_update(output, pc=0x6200, target=0x6300, taken=True, compressed=True)
    _assert_late_btb_candidate(dut, pc=0x6200, taken=True)

    # With hold idle, non-training slot 1 lets slot 2 pass through directly.
    dut.i_btb_s2_hold_valid.value = 0
    _drive_correct_branch_commit_2(
        dut,
        {
            "pc": 0x6400,
            "branch_target": 0x6500,
            "branch_taken": False,
            "is_branch": True,
        },
    )
    await _settle(dut)
    output = _read_from_ex(dut)
    _assert_btb_update(output, pc=0x6400, target=0x6500, taken=False, compressed=False)

    # Held JAL / return obeys COLD_RETURN (and JAL is never marked return).
    for is_jal, is_jalr, is_ret, is_call, expect_ret in (
        (True, False, False, True, False),
        (True, False, True, False, False),
        (False, True, True, False, True),
        (False, True, False, True, False),
    ):
        _clear_inputs(dut)
        _drive_btb_s2_hold(
            dut,
            {
                "pc": 0x7000,
                "branch_target": 0x7100,
                "branch_taken": True,
                "is_compressed": True,
                "is_jal": is_jal,
                "is_jalr": is_jalr,
                "is_return": is_ret,
                "is_call": is_call,
            },
        )
        await _settle(dut)
        output = _read_from_ex(dut)
        assert not output["branch_taken"]
        wants_install = cold_return and (is_jal or is_ret)
        if not wants_install:
            assert not output["btb_update"]
            _assert_late_btb_candidate(dut, pc=0, taken=False)
        else:
            _assert_btb_update(
                output,
                pc=0x7000,
                target=0x7100,
                taken=True,
                compressed=True,
                call=is_call,
                ret=expect_ret,
                jump=True,
            )
            _assert_late_btb_candidate(dut, pc=0x7000, taken=True)
