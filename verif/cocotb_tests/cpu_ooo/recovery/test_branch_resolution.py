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

"""Unit tests for the CPU OOO branch resolution block."""

from collections.abc import Mapping
from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import Timer
from cocotb_tests.cpu_structs import (
    BRANCH_UPDATE_FIELDS,
    RS_ISSUE_FIELDS,
)
from utils.packed_structs import (
    pack_struct as _pack_struct,
    unpack_struct as _unpack_struct,
)

from config import RVY
from models.rvy_cap_model import ROOT_META


ROB_TAG_WIDTH = 5
CHECKPOINT_ID_WIDTH = 4
MEM_SIZE_WIDTH = 2
NUM_CHECKPOINTS = 12

OP_JAL = 21
OP_JALR = 22
OP_BEQ = 23
OP_BNE = 24


# branch_taken_op_e encodings (riscv_pkg)
BR_OP = {
    "BREQ": 0,
    "BRNE": 1,
    "BRLT": 2,
    "BRGE": 3,
    "BRLTU": 4,
    "BRGEU": 5,
    "JUMP": 6,
    "NULL": 7,
}

# instr_op_e -> the pre-decoded branch-class fields that rs_issue_t carries
# from dispatch. branch_resolution consumes these and does not decode the raw
# op.
_BRANCH_CLASS_BY_OP = {
    OP_JAL: {
        "is_branch_class": 1,
        "is_jal": 1,
        "is_jalr": 0,
        "branch_op": BR_OP["JUMP"],
    },
    OP_JALR: {
        "is_branch_class": 1,
        "is_jal": 0,
        "is_jalr": 1,
        "branch_op": BR_OP["JUMP"],
    },
    OP_BEQ: {
        "is_branch_class": 1,
        "is_jal": 0,
        "is_jalr": 0,
        "branch_op": BR_OP["BREQ"],
    },
    OP_BNE: {
        "is_branch_class": 1,
        "is_jal": 0,
        "is_jalr": 0,
        "branch_op": BR_OP["BRNE"],
    },
}


def _pack_rs_issue(fields: Mapping[str, int | bool]) -> int:
    """Pack an rs_issue_t value."""
    return _pack_struct(RS_ISSUE_FIELDS, fields)


def _read_branch_update(dut: Any) -> dict[str, Any]:
    """Read and unpack the branch update output."""
    return _unpack_struct(BRANCH_UPDATE_FIELDS, int(dut.o_branch_update.value))


def _read_branch_update_early(dut: Any) -> dict[str, Any]:
    """Read and unpack the update early recovery takes."""
    return _unpack_struct(BRANCH_UPDATE_FIELDS, int(dut.o_branch_update_early.value))


# RVY: the Infinite capability's metadata (riscv_pkg::YRootMeta, P set in the
# hybrid build). The bench leaves i_rvy_pcc at its default, the Infinite
# capability installed at 0.
Y_ROOT_META = ROOT_META
Y_META_CT = 27
# riscv_pkg::YPccRoot as {meta, derived fields (YDrvZero), capability tag}.
Y_DRV_ZERO = (52 << 19) | (0b01 << 17) | (0x3000 << 3) | (1 << 2) | (1 << 1)
Y_PCC_ROOT = (Y_ROOT_META << 26) | (Y_DRV_ZERO << 1) | 1


def _root_cap(address: int, meta: int = Y_ROOT_META, tag: bool = True) -> int:
    """Return a capability value (riscv_pkg::yval_t) with the root's derived fields."""
    return (int(tag) << 128) | (meta << 64) | address


def _pack_checkpoint_owner_tags(owner_tags: Mapping[int, int]) -> int:
    """Pack checkpoint ROB tags for a packed [NumCheckpoints-1:0][tag] port."""
    packed = 0
    for checkpoint_id, tag in owner_tags.items():
        assert 0 <= checkpoint_id < NUM_CHECKPOINTS
        packed |= (tag & ((1 << ROB_TAG_WIDTH) - 1)) << (checkpoint_id * ROB_TAG_WIDTH)
    return packed


async def _settle(dut: Any) -> None:
    """Settle outputs, then sample the RTL consistency checks."""
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_clk.value = 1
    await Timer(1, unit="ns")


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to idle values."""
    dut.i_rs_issue_int.value = 0
    dut.i_branch_predicate_tag.value = 0
    dut.i_head_tag.value = 0
    dut.i_early_mispredict_tag.value = 0
    dut.i_early_mispredict_active.value = 0
    dut.i_early_backend_recovery_pending.value = 0
    dut.i_mispredict_recovery_pending.value = 0
    dut.i_flush_for_trap.value = 0
    dut.i_flush_for_mret.value = 0
    dut.i_fence_i_flush.value = 0
    dut.i_checkpoint_in_use.value = 0
    dut.i_checkpoint_owner_tag.value = 0


async def _setup_test(dut: Any) -> None:
    """Initialize combinational inputs."""
    dut.i_check_enable.value = Immediate(0)
    _clear_inputs(dut)
    if RVY:
        # A port default does not apply at the top level: drive the PCC, the
        # Infinite capability, and the address its bounds decode at.
        dut.i_rvy_pcc.value = Immediate(Y_PCC_ROOT)
        dut.i_rvy_pcc_addr.value = Immediate(0)
    await _settle(dut)
    dut.i_check_enable.value = 1
    await _settle(dut)


def _drive_issue(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive an INT reservation-station issue payload."""
    issue = {
        "valid": True,
        "rob_tag": 5,
        "op": OP_BEQ,
        "src1_value": 1,
        "src2_value": 1,
        # Conditional branches carry their precomputed target in imm and the
        # ID-computed one-bit target check in predicted_target_ok.
        "imm": 0x200,
        "predicted_taken": True,
        "predicted_target": 0x200,
        "predicted_target_ok": True,
    }
    issue.update(fields)
    # RVY: a JALR source given as an address is the root at that address, so
    # it leaves the PCC as it is (see _root_cap for other sources).
    if RVY and int(issue["op"]) == OP_JALR and int(issue["src1_value"]) < (1 << 64):
        issue["src1_value"] = _root_cap(int(issue["src1_value"]))
    # Derive the pre-decoded branch-class fields from op unless the caller set
    # them. The DUT consumes these fields, not op.
    derived = _BRANCH_CLASS_BY_OP.get(
        int(issue["op"]),
        {"is_branch_class": 0, "is_jal": 0, "is_jalr": 0, "branch_op": BR_OP["NULL"]},
    )
    for key, value in derived.items():
        issue.setdefault(key, value)
    if issue["is_jalr"]:
        # Dispatch puts JALR's link address in imm and the same word, with the
        # PC it was computed from, in the INT station's tag-indexed side RAM.
        # branch_resolution asserts that the row agrees with the packet, so
        # build a consistent row unless the caller supplied one.
        issue.setdefault("link_addr", int(issue["imm"]))
        issue.setdefault(
            "pc", int(issue["link_addr"]) - (2 if issue.get("is_compressed") else 4)
        )
    dut.i_rs_issue_int.value = _pack_rs_issue(issue)
    # The core duplicates the INT stage2 rob_tag with the same capture enable.
    dut.i_branch_predicate_tag.value = int(issue["rob_tag"])


def _assert_no_branch_update(dut: Any) -> None:
    """Assert that branch resolution is suppressed."""
    update = _read_branch_update(dut)
    assert not update["valid"]
    assert not update["mispredicted"]
    assert not dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_correct_beq_branch_updates_rob_and_reports_correct(dut: Any) -> None:
    """A correctly predicted BEQ writes a resolved branch update and reports it correct."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 7,
            "op": OP_BEQ,
            "src1_value": 0x55,
            "src2_value": 0x55,
            "imm": 0x80000180,
            "predicted_taken": True,
            "predicted_target": 0x80000180,
            "predicted_target_ok": True,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert update["valid"]
    assert update["tag"] == 7
    assert update["taken"]
    assert update["target"] == 0x80000180
    assert not update["mispredicted"]
    assert dut.o_branch_resolved_correct.value
    assert not dut.o_is_jalr_issue.value
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000180


@cocotb.test()
async def test_direction_and_target_mispredictions_are_flagged(dut: Any) -> None:
    """Direction and taken-target mismatches set the misprediction flag."""
    await _setup_test(dut)

    cases = [
        {
            "op": OP_BNE,
            "src1_value": 0x10,
            "src2_value": 0x10,
            "imm": 0x300,
            "predicted_taken": True,
            "predicted_target": 0x300,
            "predicted_target_ok": True,
            "expected_taken": False,
            "expected_target": 0x300,
        },
        {
            "op": OP_BEQ,
            "src1_value": 0x20,
            "src2_value": 0x20,
            "imm": 0x500,
            "predicted_taken": True,
            "predicted_target": 0x504,
            "predicted_target_ok": False,
            "expected_taken": True,
            "expected_target": 0x500,
        },
    ]

    for index, case in enumerate(cases):
        _clear_inputs(dut)
        _drive_issue(dut, {"rob_tag": index + 1, **case})
        await _settle(dut)

        update = _read_branch_update(dut)
        assert update["valid"]
        assert update["tag"] == index + 1
        assert update["taken"] is case["expected_taken"]
        assert update["target"] == case["expected_target"]
        assert update["mispredicted"]
        assert not dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_jalr_resolves_computed_target_and_reports_issue(dut: Any) -> None:
    """JALR adds sign-extended jalr_imm to rs1, clears bit 0, and updates the ROB."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 9,
            "op": OP_JALR,
            "src1_value": 0x80000011,
            "jalr_imm": 0x13,
            "imm": 0x80000004,  # Link address; the target uses jalr_imm
            "predicted_taken": True,
            "predicted_target": 0x80000024,
            # JALR ignores the direct-branch bit: its target compare is live.
            "predicted_target_ok": False,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert dut.o_is_jalr_issue.value
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000024
    assert update["valid"]
    assert update["tag"] == 9
    assert update["taken"]
    assert update["target"] == 0x80000024
    assert not update["mispredicted"]
    assert dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_jal_resolves_target_without_branch_update(dut: Any) -> None:
    """Direct JAL is resolved but excluded from branch_update writes."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 10,
            "op": OP_JAL,
            "imm": 0x900,
            "predicted_taken": True,
            "predicted_target": 0x900,
            "predicted_target_ok": True,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    _assert_no_branch_update(dut)
    assert not update["mispredicted"]
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x900
    assert not dut.o_is_jalr_issue.value


@cocotb.test()
async def test_checkpoint_owner_validation_filters_stale_branches(dut: Any) -> None:
    """Checkpointed issues resolve only when the checkpoint's ROB tag still matches."""
    await _setup_test(dut)

    _drive_issue(dut, {"rob_tag": 11, "has_checkpoint": True, "checkpoint_id": 3})
    await _settle(dut)

    _assert_no_branch_update(dut)

    dut.i_checkpoint_in_use.value = 1 << 3
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({3: 10})
    await _settle(dut)

    _assert_no_branch_update(dut)

    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({3: 11})
    await _settle(dut)

    update = _read_branch_update(dut)
    assert update["valid"]
    assert update["tag"] == 11
    assert not update["mispredicted"]
    assert dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_checkpoint_qualification_is_late_to_raw_resolution(dut: Any) -> None:
    """A stale checkpoint masks the update and JALR flag, not the raw condition and target."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 13,
            "op": OP_JALR,
            "src1_value": 0x80000021,
            "jalr_imm": 0x15,
            "predicted_taken": True,
            "predicted_target": 0x80000036,
            "has_checkpoint": True,
            "checkpoint_id": 4,
        },
    )
    dut.i_checkpoint_in_use.value = 1 << 4
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({4: 12})
    await _settle(dut)

    # The raw JALR bit selects the target. A stale checkpoint ROB tag
    # suppresses only the qualified outputs.
    _assert_no_branch_update(dut)
    assert not dut.o_is_jalr_issue.value
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000036

    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({4: 13})
    await _settle(dut)

    update = _read_branch_update(dut)
    assert update["valid"]
    assert not update["mispredicted"]
    assert dut.o_is_jalr_issue.value
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000036


@cocotb.test()
async def test_prediction_wrong_is_masked_only_at_branch_update(dut: Any) -> None:
    """A stale checkpoint tag masks a direction mismatch only at the branch update."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 14,
            "op": OP_BEQ,
            "src1_value": 0x44,
            "src2_value": 0x44,
            "imm": 0x700,
            "predicted_taken": False,
            "has_checkpoint": True,
            "checkpoint_id": 2,
        },
    )
    dut.i_checkpoint_in_use.value = 1 << 2
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({2: 9})
    await _settle(dut)

    assert dut.o_branch_taken_resolved.value
    _assert_no_branch_update(dut)

    # Once the checkpoint tag matches, the computed mismatch becomes visible.
    # Neither the condition result nor the target changes.
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({2: 14})
    await _settle(dut)

    update = _read_branch_update(dut)
    assert update["valid"]
    assert update["mispredicted"]
    assert dut.o_branch_taken_resolved.value
    assert int(dut.o_branch_target_resolved.value) == 0x700


@cocotb.test()
async def test_predicate_anchor_is_local_to_qualification(dut: Any) -> None:
    """The predicate tag qualifies resolution; the issue's rob_tag goes to the ROB."""
    await _setup_test(dut)

    _drive_issue(dut, {"rob_tag": 7, "has_checkpoint": True, "checkpoint_id": 3})
    # Drive the two tag inputs apart to show which consumer each one feeds.
    # In the core, reservation_station asserts that the two copies are equal.
    dut.i_branch_predicate_tag.value = 11
    dut.i_checkpoint_in_use.value = 1 << 3
    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({3: 11})
    await _settle(dut)

    update = _read_branch_update(dut)
    assert update["valid"]
    assert update["tag"] == 7

    dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({3: 7})
    await _settle(dut)
    _assert_no_branch_update(dut)


@cocotb.test()
async def test_full_flush_sources_suppress_resolution(dut: Any) -> None:
    """Trap, MRET, and FENCE.I flushes suppress branch resolution."""
    await _setup_test(dut)

    for signal_name in ["i_flush_for_trap", "i_flush_for_mret", "i_fence_i_flush"]:
        _clear_inputs(dut)
        _drive_issue(dut, {"rob_tag": 12})
        getattr(dut, signal_name).value = 1
        await _settle(dut)

        _assert_no_branch_update(dut)


@cocotb.test()
async def test_partial_recovery_suppresses_only_flushed_entries(dut: Any) -> None:
    """Early recovery keeps older branches but suppresses flushed entries."""
    await _setup_test(dut)

    recovery_signals = [
        "i_early_mispredict_active",
        "i_early_backend_recovery_pending",
    ]
    for signal_name in recovery_signals:
        _clear_inputs(dut)
        dut.i_head_tag.value = 10
        dut.i_early_mispredict_tag.value = 14
        getattr(dut, signal_name).value = 1
        _drive_issue(dut, {"rob_tag": 13})
        await _settle(dut)

        assert _read_branch_update(dut)["valid"]

        _drive_issue(dut, {"rob_tag": 14})
        await _settle(dut)

        _assert_no_branch_update(dut)

        _drive_issue(dut, {"rob_tag": 15})
        await _settle(dut)

        _assert_no_branch_update(dut)


@cocotb.test()
async def test_older_jalr_resolves_during_either_recovery_phase(dut: Any) -> None:
    """A surviving JALR still reports its target and miss to the ROB."""
    await _setup_test(dut)
    for phase in (dut.i_early_mispredict_active, dut.i_early_backend_recovery_pending):
        _clear_inputs(dut)
        dut.i_head_tag.value = 29
        dut.i_early_mispredict_tag.value = 1
        dut.i_checkpoint_in_use.value = 1 << 4
        dut.i_checkpoint_owner_tag.value = _pack_checkpoint_owner_tags({4: 31})
        phase.value = 1
        _drive_issue(
            dut,
            {
                "op": OP_JALR,
                "rob_tag": 31,
                "has_checkpoint": True,
                "checkpoint_id": 4,
                "src1_value": 0x801,
                "jalr_imm": 4,
                "predicted_target": 0x800,
            },
        )
        await _settle(dut)
        update = _read_branch_update(dut)
        assert update["valid"] and update["mispredicted"] and update["taken"]
        assert update["tag"] == 31 and update["target"] == 0x804


@cocotb.test()
async def test_commit_recovery_suppresses_all_branch_resolution(dut: Any) -> None:
    """Commit-time recovery suppresses every branch issue; its branch was the oldest."""
    await _setup_test(dut)

    _drive_issue(dut, {"rob_tag": 3})
    dut.i_mispredict_recovery_pending.value = 1
    await _settle(dut)

    _assert_no_branch_update(dut)


@cocotb.test()
async def test_jalr_target_check_ignores_direct_branch_bit(dut: Any) -> None:
    """JALR compares its computed target with predicted_target; the direct bit is unused."""
    await _setup_test(dut)

    # Computed target 0x80000024 differs from the prediction: mispredicted
    # even though the (irrelevant) direct-branch bit says the target matched.
    _drive_issue(
        dut,
        {
            "rob_tag": 15,
            "op": OP_JALR,
            "src1_value": 0x80000011,
            "jalr_imm": 0x13,
            "imm": 0x80000004,
            "predicted_taken": True,
            "predicted_target": 0x80000030,
            "predicted_target_ok": True,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert dut.o_is_jalr_issue.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000024
    assert update["valid"]
    assert update["mispredicted"]
    assert not dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_direct_branch_target_check_is_the_forwarded_bit(dut: Any) -> None:
    """A direct branch's taken-target check is the one-bit ID compare, not an XLEN compare here."""
    await _setup_test(dut)

    # The forwarded bit decides the target check. predicted_target changes
    # with it only because branch_resolution asserts that the two agree.
    for ok, mispredicted in ((True, False), (False, True)):
        _clear_inputs(dut)
        predicted = 0x80000180 if ok else 0x80000184
        _drive_issue(
            dut,
            {
                "rob_tag": 3 if ok else 4,
                "op": OP_BEQ,
                "src1_value": 0x55,
                "src2_value": 0x55,
                "imm": 0x80000180,
                "predicted_taken": True,
                "predicted_target": predicted,
                "predicted_target_ok": ok,
            },
        )
        await _settle(dut)

        update = _read_branch_update(dut)
        assert update["valid"]
        assert update["taken"]
        assert update["target"] == 0x80000180
        assert update["mispredicted"] is mispredicted
        assert bool(dut.o_branch_resolved_correct.value) is (not mispredicted)


@cocotb.test()
async def test_jalr_negative_offset_resolves_through_jalr_imm(dut: Any) -> None:
    """A negative 12-bit JALR offset sign-extends from jalr_imm into the target add."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 16,
            "op": OP_JALR,
            # RVY: an odd sum is a PCC change (riscv_pkg::yjalr_pcc_same), so
            # the source is even there; the target is the same.
            "src1_value": 0x80000024 if RVY else 0x80000025,
            "jalr_imm": 0xFF0,  # -16
            "imm": 0x80000104,  # Link address; the target uses jalr_imm
            "predicted_taken": True,
            "predicted_target": 0x80000014,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert dut.o_is_jalr_issue.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000014
    assert update["valid"]
    assert update["taken"]
    assert not update["mispredicted"]
    assert dut.o_branch_resolved_correct.value


@cocotb.test()
async def test_jalr_side_ram_row_agrees_with_the_packet(dut: Any) -> None:
    """A JALR's row link address matches imm and its own PC, mispredicted or not."""
    await _setup_test(dut)

    # Uncompressed JALR at 0x80000100 predicted to an unrelated target: the
    # target compare reports a misprediction and the row checks still hold. A
    # wrong JALR prediction is an ordinary misprediction, not a row mismatch.
    _drive_issue(
        dut,
        {
            "rob_tag": 17,
            "op": OP_JALR,
            "src1_value": 0x80000200,
            "jalr_imm": 0x8,
            "pc": 0x80000100,
            "link_addr": 0x80000104,
            "imm": 0x80000104,
            "predicted_taken": True,
            "predicted_target": 0x80000900,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert dut.o_is_jalr_issue.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000208
    assert update["valid"]
    assert update["mispredicted"]

    # C.JALR: the row's link address is two bytes past the PC, not four.
    _clear_inputs(dut)
    _drive_issue(
        dut,
        {
            "rob_tag": 18,
            "op": OP_JALR,
            "src1_value": 0x80000300,
            "jalr_imm": 0x0,
            "is_compressed": True,
            "pc": 0x80000180,
            "link_addr": 0x80000182,
            "imm": 0x80000182,
            "predicted_taken": True,
            "predicted_target": 0x80000300,
        },
    )
    await _settle(dut)

    update = _read_branch_update(dut)
    assert dut.o_is_jalr_issue.value
    assert int(dut.o_branch_target_resolved.value) == 0x80000300
    assert update["valid"]
    assert not update["mispredicted"]
    assert dut.o_branch_resolved_correct.value


@cocotb.test(skip=not RVY)
async def test_rvy_jalr_changing_pcc_recovers_at_commit(dut: Any) -> None:
    """Check that a JALR whose target capability is not the PCC recovers at commit.

    A correctly predicted JALR of that kind is a misprediction for the ROB, not
    for early recovery, and rvy_pcc gets it.
    """
    await _setup_test(dut)

    # An untagged target: the PCC would lose its tag.
    _drive_issue(
        dut,
        {
            "rob_tag": 7,
            "op": OP_JALR,
            "src1_value": _root_cap(0x80000011, tag=False),
            "jalr_imm": 0x13,
            "imm": 0x80000004,
            "predicted_taken": True,
            "predicted_target": 0x80000024,
        },
    )
    await _settle(dut)
    update = _read_branch_update(dut)
    early = _read_branch_update_early(dut)
    assert update["valid"] and update["mispredicted"]
    assert early["valid"] and not early["mispredicted"]
    assert not dut.o_branch_resolved_correct.value
    assert dut.o_rvy_jalr_wr.value and dut.o_rvy_jalr_change.value


@cocotb.test(skip=not RVY)
async def test_rvy_jalr_through_root_sentry_unseals_and_keeps_pcc(dut: Any) -> None:
    """Check that a sentry of the root with offset 0 unseals to the PCC itself.

    The PCC does not change, and a target misprediction still recovers early.
    """
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 8,
            "op": OP_JALR,
            "src1_value": _root_cap(0x80000020, meta=Y_ROOT_META | (1 << Y_META_CT)),
            "jalr_imm": 0,
            "imm": 0x80000004,
            "predicted_taken": True,
            "predicted_target": 0x80000040,
        },
    )
    await _settle(dut)
    update = _read_branch_update(dut)
    early = _read_branch_update_early(dut)
    assert update["mispredicted"] and early["mispredicted"]
    assert dut.o_rvy_jalr_wr.value and not dut.o_rvy_jalr_change.value
    cap = int(dut.o_rvy_jalr_cap.value)
    assert not (cap >> (64 + Y_META_CT)) & 1, "the sentry is unsealed"


@cocotb.test(skip=not RVY)
async def test_rvy_sealed_target_with_offset_changes_pcc(dut: Any) -> None:
    """A sentry with a nonzero offset stays sealed, so it changes the PCC."""
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 6,
            "op": OP_JALR,
            "src1_value": _root_cap(0x80000020, meta=Y_ROOT_META | (1 << Y_META_CT)),
            "jalr_imm": 4,
            "imm": 0x80000004,
            "predicted_taken": True,
            "predicted_target": 0x80000024,
        },
    )
    await _settle(dut)
    assert _read_branch_update(dut)["mispredicted"]
    assert not _read_branch_update_early(dut)["mispredicted"]
    assert dut.o_rvy_jalr_change.value


@cocotb.test(skip=not RVY)
async def test_rvy_jalr_odd_sum_recovers_at_commit(dut: Any) -> None:
    """Check that a JALR whose unaligned sum is cleared recovers at commit.

    Clearing the sum to the target is treated as changing the PCC, so the JALR
    recovers at commit even with its target predicted.
    """
    await _setup_test(dut)

    _drive_issue(
        dut,
        {
            "rob_tag": 17,
            "op": OP_JALR,
            "src1_value": 0x80000025,
            "jalr_imm": 0xFF0,
            "imm": 0x80000104,
            "predicted_taken": True,
            "predicted_target": 0x80000014,
        },
    )
    await _settle(dut)
    assert int(dut.o_branch_target_resolved.value) == 0x80000014
    assert _read_branch_update(dut)["mispredicted"]
    assert not _read_branch_update_early(dut)["mispredicted"]
    assert dut.o_rvy_jalr_change.value
