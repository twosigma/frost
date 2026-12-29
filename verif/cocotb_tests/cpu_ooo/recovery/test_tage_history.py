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

"""Unit tests for both predictor histories, saved lookups and retirement training."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.cpu_structs import (
    ROB_TAG_WIDTH,
    TAGE_FTQ_IDX_BITS,
    TAGE_LOOKUP_FIELDS,
)
from utils.packed_structs import pack_struct, unpack_struct


CLOCK_PERIOD_NS = 10
HIST_BITS = 64
HIST_MASK = (1 << HIST_BITS) - 1
PATH_BITS = 2
FTQ_MASK = (1 << TAGE_FTQ_IDX_BITS) - 1
TAGE_INDEX_BITS = 9
TAGE_TABLE_HIST_BITS = (6, 18, 54, 128)
SIM_TOP = getattr(cocotb, "top", None)
DUAL_HOLD = SIM_TOP is not None and bool(int(SIM_TOP.DUAL_HOLD.value))

# Bit positions in i_hist_restore_arm, which is indexed from arm 1.
ARM_TRAP = 0
ARM_FENCE = 1
ARM_RECOVERY = 2
ARM_PD_REDIRECT = 3

LOOKUP_A = {
    "index1": 0x055,
    "index2": 0x1AA,
    "tag1": 0x0F0,
    "tag2": 0x10F,
    "hit1": 1,
    "hit2": 0,
    "taken": 1,
}
LOOKUP_B = {
    "index1": 0x101,
    "index2": 0x022,
    "tag1": 0x033,
    "tag2": 0x144,
    "hit1": 1,
    "hit2": 1,
    "taken": 0,
    "alt_tagged": 1,
    "alt_tagged_taken": 1,
}


def _push(hist: int, bits: int) -> int:
    """Shift two target bits into the history."""
    return ((hist << PATH_BITS) | bits) & HIST_MASK


def _pair(values: tuple[int, int], width: int) -> int:
    """Pack a per-slot pair into a [1:0][width-1:0] vector (slot 1 low)."""
    return values[0] | (values[1] << width)


def _fold_dir_tables(hist: int) -> int:
    """Pack all four folded 9-bit direction indices (table 0 in the low bits)."""
    packed = 0
    for table, hist_len in enumerate(TAGE_TABLE_HIST_BITS):
        folded = 0
        for bit in range(hist_len):
            if (hist >> bit) & 1:
                folded ^= 1 << (bit % TAGE_INDEX_BITS)
        packed |= folded << (table * TAGE_INDEX_BITS)
    return packed


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to idle values."""
    dut.i_hist_push.value = 0
    dut.i_hist_restore_arm.value = 0
    dut.i_fetch_pc_path_bits.value = 0
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 0
    dut.i_pd_q_jalr.value = 0
    dut.i_pd_q_itt_eligible.value = 0
    dut.i_pd_q_cf.value = 0
    dut.i_pd_q_pred_taken.value = 0
    dut.i_itt_slot_lookup.value = 0
    dut.i_itt_slot_lookup_2.value = 0
    dut.i_tage_slot_valid.value = 0
    dut.i_tage_slot_lookup.value = 0
    dut.i_tage_slot_lookup_2.value = 0
    dut.i_tage_slot_bank.value = 0
    dut.i_base_taken.value = 0
    dut.i_tage_lookup_hist.value = 0
    dut.i_pd_redirect_taken.value = 0
    dut.i_early_active.value = 0
    dut.i_early_tag.value = 0
    dut.i_early_taken.value = 0
    dut.i_early_dir_bit.value = 0
    dut.i_flush_full.value = 0
    _clear_alloc(dut)
    _clear_commit(dut)


def _write_index(dut: Any) -> int:
    """Return the index the next accepted branch packet's entry takes."""
    return (int(dut.ftq_write_ptr.value) + int(dut.pd_entry_pending.value)) & FTQ_MASK


def _clear_alloc(dut: Any) -> None:
    """Drive no dispatch allocation."""
    dut.i_alloc_tag.value = 0
    dut.i_alloc_cond_branch.value = 0
    dut.i_alloc_jalr.value = 0
    dut.i_alloc_jal.value = 0
    dut.i_alloc_q.value = 0


def _clear_commit(dut: Any) -> None:
    """Drive an idle registered commit bus."""
    dut.i_commit_valid.value = 0
    dut.i_commit_tag.value = 0
    dut.i_commit_cond_branch.value = 0
    dut.i_commit_taken_cf.value = 0
    dut.i_commit_taken.value = 0
    dut.i_commit_mispredicted.value = 0
    dut.i_commit_target_bits.value = 0
    dut.i_commit_target.value = 0
    dut.i_commit_jalr.value = 0
    dut.i_commit_jal.value = 0
    dut.i_commit_cf.value = 0


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _step(dut: Any) -> None:
    """Clock one rising edge; return in the low phase with outputs settled."""
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)


async def _setup_test(dut: Any) -> None:
    """Start the clock, clear inputs, and apply reset."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    await _step(dut)
    await _step(dut)
    dut.i_rst.value = 0
    await _settle()


def _lookup_hist(dut: Any) -> int:
    return int(dut.o_lookup_hist.value)


async def _accept_branch(
    dut: Any,
    *,
    slot: int = 0,
    lookup: dict[str, int] | None = None,
    lookup_valid: bool = True,
    bank: int = 0,
    base_taken: bool = False,
    hist: int = 0,
    jalr: bool = False,
    jal: bool = False,
    cf: bool = False,
    pred_taken: bool = False,
) -> int:
    """Pass a conditional branch, JALR, or JAL in the selected slot and return its FTQ index."""
    idx = _write_index(dut)
    packed = pack_struct(TAGE_LOOKUP_FIELDS, lookup or {})
    dut.i_pd_accept.value = 1
    dut.i_tage_slot_valid.value = int(lookup_valid) << slot
    dut.i_tage_slot_bank.value = bank << slot
    dut.i_base_taken.value = int(base_taken) << slot
    if slot == 0:
        dut.i_tage_slot_lookup.value = packed
    else:
        dut.i_tage_slot_lookup_2.value = packed
    dut.i_tage_lookup_hist.value = hist
    await _step(dut)
    dut.i_pd_accept.value = 0
    dut.i_tage_slot_valid.value = 0
    dut.i_pd_q_cond_branch.value = int(not jalr and not jal) << slot
    dut.i_pd_q_jalr.value = int(jalr) << slot
    dut.i_pd_q_itt_eligible.value = 0
    dut.i_pd_q_cf.value = int(cf or jal) << slot
    dut.i_pd_q_pred_taken.value = int(pred_taken) << slot
    await _settle()
    return idx


async def _allocate(
    dut: Any,
    tag: int,
    idx: int | None = None,
    *,
    slot: int = 0,
    cond: bool = True,
    jalr: bool = False,
    jal: bool = False,
) -> None:
    """Dispatch one instruction; return once its index write has landed.

    The ROB reports the allocation the cycle after dispatch presents it. A
    conditional branch, JALR, or JAL takes dispatch's next index, which must
    be idx.
    """
    dut.i_alloc_tag.value = tag << (slot * ROB_TAG_WIDTH)
    dut.i_alloc_cond_branch.value = int(cond) << slot
    dut.i_alloc_jalr.value = int(jalr) << slot
    dut.i_alloc_jal.value = int(jal) << slot
    await _step(dut)
    _clear_alloc(dut)
    dut.i_alloc_q.value = 1 << slot
    await _settle()
    if (cond or jalr or jal) and idx is not None:
        assert int(dut.ftq_dispatch_ptr.value) == idx
    await _step(dut)
    dut.i_alloc_q.value = 0
    await _settle()


def _drive_commit(dut: Any, slots: list[dict[str, int] | None]) -> None:
    """Drive the registered commit bus for slot 1 and slot 2 (None = idle)."""
    fields = {
        "valid": "i_commit_valid",
        "jalr": "i_commit_jalr",
        "jal": "i_commit_jal",
        "cf": "i_commit_cf",
        "cond_branch": "i_commit_cond_branch",
        "taken_cf": "i_commit_taken_cf",
        "taken": "i_commit_taken",
        "mispredicted": "i_commit_mispredicted",
    }
    for key, name in fields.items():
        bits = [int(s.get(key, 0)) if s else 0 for s in slots]
        getattr(dut, name).value = _pair((bits[0], bits[1]), 1)
    tags = [int(s.get("tag", 0)) if s else 0 for s in slots]
    targets = [int(s.get("target_bits", 0)) if s else 0 for s in slots]
    dut.i_commit_tag.value = _pair((tags[0], tags[1]), ROB_TAG_WIDTH)
    dut.i_commit_target_bits.value = _pair((targets[0], targets[1]), PATH_BITS)
    target_words = [s.get("target", 0) if s else 0 for s in slots]
    dut.i_commit_target.value = _pair(
        (target_words[0], target_words[1]), len(dut.i_commit_target) // 2
    )


async def _commit(dut: Any, slots: list[dict[str, int] | None]) -> None:
    """Present one registered commit-bus cycle."""
    _drive_commit(dut, slots)
    await _step(dut)
    _clear_commit(dut)
    await _settle()


def _train(dut: Any) -> dict[str, Any]:
    """Return the registered training port."""
    return {
        "valid": bool(dut.o_train_valid.value),
        "lookup": unpack_struct(TAGE_LOOKUP_FIELDS, int(dut.o_train_lookup.value)),
        "bank": int(dut.o_train_bank.value),
        "alt_taken": bool(dut.o_train_alt_taken.value),
        "taken": bool(dut.o_train_taken.value),
        "mispredicted": bool(dut.o_train_mispredicted.value),
    }


@cocotb.test()
async def test_push_shifts_the_fetch_bits_into_the_lookup_history(dut: Any) -> None:
    """A registered push extends the history in its own cycle, then holds."""
    await _setup_test(dut)
    assert _lookup_hist(dut) == 0

    dut.i_hist_push.value = 1
    dut.i_fetch_pc_path_bits.value = 0b10
    await _settle()
    assert _lookup_hist(dut) == 0b10

    await _step(dut)
    dut.i_fetch_pc_path_bits.value = 0b01
    await _settle()
    assert _lookup_hist(dut) == 0b1001

    await _step(dut)
    dut.i_hist_push.value = 0
    dut.i_fetch_pc_path_bits.value = 0b11
    await _settle()
    assert _lookup_hist(dut) == 0b1001

    # The oldest bits shift out of the 64-bit history.
    dut.i_hist_push.value = 1
    for _ in range(HIST_BITS // PATH_BITS):
        await _step(dut)
    dut.i_hist_push.value = 0
    await _settle()
    assert _lookup_hist(dut) == HIST_MASK


@cocotb.test()
async def test_retired_taken_control_flow_builds_the_restore_history(dut: Any) -> None:
    """Trap, FENCE, and commit-recovery restores take the retirement history."""
    await _setup_test(dut)

    # Slot 1 then slot 2 in one cycle; a not-taken retirement adds nothing.
    await _commit(
        dut,
        [
            {"valid": 1, "taken_cf": 1, "target_bits": 0b01},
            {"valid": 1, "taken_cf": 1, "target_bits": 0b10},
        ],
    )
    await _commit(dut, [{"valid": 1, "cond_branch": 1}, None])
    await _commit(dut, [None, {"valid": 1, "taken_cf": 1, "target_bits": 0b11}])
    retired = 0b01_10_11

    # Speculative pushes that the restore discards.
    dut.i_hist_push.value = 1
    dut.i_fetch_pc_path_bits.value = 0b11
    await _step(dut)
    dut.i_hist_push.value = 0

    for arm in (ARM_TRAP, ARM_FENCE, ARM_RECOVERY):
        dut.i_hist_restore_arm.value = 1 << arm
        await _settle()
        assert _lookup_hist(dut) == retired, arm
        await _step(dut)
        dut.i_hist_restore_arm.value = 0
        await _settle()
        assert _lookup_hist(dut) == retired, arm
        dut.i_hist_push.value = 1
        await _step(dut)
        dut.i_hist_push.value = 0


@cocotb.test()
async def test_single_cycle_reset_during_traffic(dut: Any) -> None:
    """One reset cycle clears history, indices and training with events on its edge."""
    await _setup_test(dut)

    for tag, lookup in ((1, LOOKUP_A), (2, LOOKUP_B), (3, LOOKUP_A)):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag})
        await _allocate(dut, tag, idx)

    dut.i_hist_push.value = 1
    dut.i_fetch_pc_path_bits.value = 0b11
    await _step(dut)
    dut.i_hist_push.value = 0
    await _settle()
    assert _lookup_hist(dut) != 0

    # Both slots retire branches, so slot 1 trains and slot 2 waits in the hold.
    await _commit(
        dut,
        [
            {"valid": 1, "cond_branch": 1, "tag": 1, "taken_cf": 1, "target_bits": 1},
            {"valid": 1, "cond_branch": 1, "tag": 2},
        ],
    )
    assert _train(dut)["valid"]
    assert dut.held_valid.value

    dut.i_hist_push.value = 1
    dut.i_pd_accept.value = 1
    dut.i_pd_q_cond_branch.value = 1
    dut.i_tage_slot_valid.value = 1
    _drive_commit(
        dut,
        [
            {"valid": 1, "cond_branch": 1, "tag": 3, "taken_cf": 1, "target_bits": 2},
            None,
        ],
    )
    dut.i_rst.value = 1
    await _step(dut)
    dut.i_rst.value = 0
    _clear_inputs(dut)
    await _settle()

    assert _lookup_hist(dut) == 0
    assert not _train(dut)["valid"]
    assert not dut.held_valid.value
    assert not dut.pd_accept_q.value
    assert int(dut.ftq_write_ptr.value) == 0
    assert int(dut.ftq_dispatch_ptr.value) == 0
    assert int(dut.ftq_commit_ptr.value) == 0
    dut.i_hist_restore_arm.value = 1 << ARM_TRAP
    await _settle()
    assert _lookup_hist(dut) == 0
    dut.i_hist_restore_arm.value = 0
    await _settle()

    # The hold's old branch trains nothing, and a new branch starts at entry 0.
    await _step(dut)
    assert not _train(dut)["valid"]
    idx = await _accept_branch(dut, lookup=LOOKUP_B, bank=1)
    assert idx == 0
    await _allocate(dut, 7, idx)
    await _commit(dut, [{"valid": 1, "cond_branch": 1, "tag": 7}, None])
    train = _train(dut)
    assert train["valid"]
    assert {k: train["lookup"][k] for k in LOOKUP_B} == LOOKUP_B
    assert train["bank"] == 1


@cocotb.test()
async def test_pd_redirect_restores_the_branch_history_and_pushes_if_taken(
    dut: Any,
) -> None:
    """A PD redirect restores its branch's lookup history, plus a push when taken."""
    await _setup_test(dut)

    for taken in (True, False):
        hist = 0x0123_4567_89AB_CDEF if taken else 0x0FED_CBA9_8765_4321
        await _accept_branch(dut, lookup=LOOKUP_A, hist=hist)
        # The redirect cycle: PD's register holds the branch.
        dut.i_pd_redirect_taken.value = int(taken)
        dut.i_fetch_pc_path_bits.value = 0b10
        await _step(dut)
        dut.i_pd_redirect_taken.value = 0
        # The next cycle: fetch_pc_decoupled's registered arm.
        dut.i_hist_restore_arm.value = 1 << ARM_PD_REDIRECT
        await _settle()
        expected = _push(hist, 0b10) if taken else hist
        assert _lookup_hist(dut) == expected, taken
        await _step(dut)
        dut.i_hist_restore_arm.value = 0
        await _settle()
        assert _lookup_hist(dut) == expected, taken


@cocotb.test()
async def test_early_recovery_restores_the_saved_history(dut: Any) -> None:
    """Early recovery reads the branch's saved history by ROB tag."""
    await _setup_test(dut)

    for taken in (True, False):
        hist = 0x5555_0000_AAAA_1234 if taken else 0x1111_2222_3333_4444
        tag = 7 if taken else 21
        idx = await _accept_branch(dut, lookup=LOOKUP_A, hist=hist)
        await _allocate(dut, tag, idx)
        # Younger branches move the history and the write pointer on.
        await _accept_branch(dut, lookup=LOOKUP_B, hist=hist ^ HIST_MASK)
        dut.i_hist_push.value = 1
        await _step(dut)
        dut.i_hist_push.value = 0

        dut.i_early_active.value = 1
        dut.i_early_tag.value = tag
        dut.i_early_taken.value = int(taken)
        dut.i_early_dir_bit.value = int(taken)
        dut.i_fetch_pc_path_bits.value = 0b01
        await _step(dut)
        dut.i_early_active.value = 0
        dut.i_hist_restore_arm.value = 1 << ARM_RECOVERY
        await _settle()
        assert _lookup_hist(dut) == (_push(hist, 0b01) if taken else hist), taken
        assert _write_index(dut) == (idx + 1) & FTQ_MASK, taken
        assert int(dut.ftq_dispatch_ptr.value) == (idx + 1) & FTQ_MASK, taken
        await _step(dut)
        dut.i_hist_restore_arm.value = 0
        await _settle()


@cocotb.test()
async def test_indices_advance_per_branch_packet_and_rewind_on_recovery(
    dut: Any,
) -> None:
    """PD and dispatch count branches in the same order; flushes rewind both."""
    await _setup_test(dut)
    start = _write_index(dut)

    # Only an accepted packet with a branch takes an entry.
    dut.i_pd_q_cond_branch.value = 0b01
    await _step(dut)  # not accepted
    dut.i_pd_q_cond_branch.value = 0
    dut.i_pd_accept.value = 1
    await _step(dut)  # accepted, no branch
    dut.i_pd_accept.value = 0
    await _settle()
    assert _write_index(dut) == start

    first = await _accept_branch(dut, lookup=LOOKUP_A)
    second = await _accept_branch(dut, slot=1, lookup=LOOKUP_B)
    third = await _accept_branch(dut, lookup=LOOKUP_A)
    assert (first, second, third) == (
        start,
        (start + 1) & FTQ_MASK,
        (start + 2) & FTQ_MASK,
    )
    for tag, idx in ((3, first), (4, second), (5, third)):
        await _allocate(dut, tag, idx)
    # Other instructions take no index.
    await _allocate(dut, 6, cond=False)
    assert int(dut.ftq_dispatch_ptr.value) == (start + 3) & FTQ_MASK

    # The first branch retires; a full flush keeps only entries after it.
    await _commit(dut, [{"valid": 1, "cond_branch": 1, "tag": 3}, None])
    dut.i_flush_full.value = 1
    # A simultaneous early recovery loses to the full flush.
    dut.i_early_active.value = 1
    dut.i_early_tag.value = 5
    await _step(dut)
    dut.i_flush_full.value = 0
    dut.i_early_active.value = 0
    await _settle()
    assert _write_index(dut) == (first + 1) & FTQ_MASK
    assert int(dut.ftq_dispatch_ptr.value) == (first + 1) & FTQ_MASK

    # The pointer wraps.
    for _ in range(FTQ_MASK + 1):
        await _accept_branch(dut, lookup=LOOKUP_A)
    assert _write_index(dut) == (first + 1) & FTQ_MASK


@cocotb.test()
@cocotb.parametrize(head=(1, FTQ_MASK), jal=(False, True), new_bank=(0, 1))
async def test_commit_miss_rewinds_to_retiring_row(
    dut: Any, head: int, jal: bool, new_bank: int
) -> None:
    """Rewind to the retiring row and check training across ROB tag reuse."""
    await _setup_test(dut)
    tag_mask = (1 << ROB_TAG_WIDTH) - 1
    head_tag = head & tag_mask
    reuse_tag = (head + 1) & tag_mask
    next_row = (head + 1) & FTQ_MASK

    # Retire real owners up to the desired row. Only the last is taken,
    # leaving a 1 in each retired history to expose a missing or double push.
    for row in range(head):
        tag = row & tag_mask
        taken = int(row == head - 1)
        await _accept_branch(dut, lookup_valid=False, cf=True, pred_taken=bool(taken))
        await _allocate(dut, tag, row)
        older = dict(
            valid=1,
            tag=tag,
            cond_branch=1,
            cf=1,
            taken=taken,
            taken_cf=taken,
            target_bits=1,
        )
        await _commit(dut, [older, None])
    assert int(dut.ftq_commit_ptr.value) == head

    # From here on, every conditional has a lookup and retires alone.
    # Check even the idle edges inside the PD and allocation helpers.
    async def watch_training() -> None:
        while True:
            await RisingEdge(dut.i_clk)
            conditional = int(dut.i_commit_valid.value) & int(
                dut.i_commit_cond_branch.value
            )
            await FallingEdge(dut.i_clk)
            assert bool(dut.o_train_valid.value) == bool(conditional)
            assert not dut.o_itt_train_valid.value

    monitor = cocotb.start_soon(watch_training())
    # Both heads resolve to PC[3:2] = 0b10. The JAL predicted PC[2] high,
    # while the conditional predicted fall-through.
    idx = await _accept_branch(
        dut, lookup=LOOKUP_B, hist=1, jal=jal, cf=True, pred_taken=jal
    )
    assert idx == head
    await _allocate(dut, head_tag, idx, cond=not jal, jal=jal)
    younger = await _accept_branch(
        dut,
        lookup=LOOKUP_A,
        bank=1,
        hist=_push(1, 3) if jal else 1,
        cf=True,
        pred_taken=True,
    )
    assert younger == next_row
    await _allocate(dut, reuse_tag, younger)

    # The registered commit coincides with mispredict_recovery_pending.
    # This asserts i_flush_full in tage_history even though flush_all is low.
    miss = dict(
        valid=1,
        tag=head_tag,
        cf=1,
        jal=int(jal),
        cond_branch=int(not jal),
        taken=1,
        taken_cf=1,
        mispredicted=1,
        target_bits=2,
    )
    dut.i_flush_full.value = 1
    await _commit(dut, [miss, None])
    dut.i_flush_full.value = 0
    commit = int(dut.ftq_commit_ptr.value)
    write = int(dut.ftq_write_ptr.value)
    dispatch = int(dut.ftq_dispatch_ptr.value)
    assert commit == next_row
    if not jal:
        train = _train(dut)
        assert train["mispredicted"] and train["taken"]
        assert train["bank"] == 0 and train["alt_taken"]
        assert int(dut.o_train_lookup.value) == pack_struct(
            TAGE_LOOKUP_FIELDS, LOOKUP_B
        )

    # The registered redirect selects retired history on the following cycle.
    dut.i_hist_restore_arm.value = 1 << ARM_RECOVERY
    dut.i_fetch_pc_path_bits.value = 2
    await _settle()
    direction = 0b10 if jal else 0b11
    assert _lookup_hist(dut) == _push(1, 2)
    assert int(dut.o_lookup_dir_hist.value) == direction
    assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(direction)
    await _step(dut)
    dut.i_hist_restore_arm.value = 0
    await _settle()

    # Recycle the discarded ROB tag. Bank 1 models a lookup of the same word
    # with different history. Only the bank and lookup reach this module.
    fresh = dict(LOOKUP_A, index1=0x12, index2=0x34, tag1=0x56, tag2=0x78)
    first = await _accept_branch(
        dut,
        lookup=fresh,
        bank=new_bank,
        hist=_lookup_hist(dut),
        cf=True,
        pred_taken=True,
    )
    assert dut.pd_entry_pending.value and int(dut.ftq_write_ptr.value) == first
    await _allocate(dut, reuse_tag, first)
    live = dict(valid=1, tag=reuse_tag, cf=1, cond_branch=1, taken=1, taken_cf=1)
    _drive_commit(dut, [live, None])
    await _settle()
    trained_row = int(dut.train_read_idx.value)
    await _step(dut)
    _clear_commit(dut)
    await _settle()
    train = _train(dut)
    assert train["taken"] and not train["mispredicted"]
    assert train["bank"] == new_bank and not train["alt_taken"]
    assert int(dut.o_train_lookup.value) == pack_struct(TAGE_LOOKUP_FIELDS, fresh)
    assert int(dut.ftq_commit_ptr.value) == (trained_row + 1) & FTQ_MASK
    await _step(dut)
    await _settle()
    monitor.cancel()

    # Defer the position check until both training identities have been tested.
    dut._log.info(
        "commit/write/dispatch=%s first PD/train=%s",
        (commit, write, dispatch),
        (first, trained_row),
    )
    assert (write, dispatch) == (head, head)
    assert (first, trained_row) == (head, head)


@cocotb.test()
@cocotb.parametrize(slot=(0, 1), raw=(False, True))
async def test_ghr_alternate_survives_ftq(dut: Any, slot: int, raw: bool) -> None:
    """A correct lone provider disagrees with the saved base despite steering."""
    await _setup_test(dut)
    lookup = {**LOOKUP_A, "taken": int(not raw), "alt_tagged": 0}
    idx = await _accept_branch(
        dut,
        slot=slot,
        lookup=lookup,
        bank=slot,
        base_taken=raw,
        pred_taken=not raw,
        cf=True,
    )
    dut.i_base_taken.value = int(not raw) << slot
    await _allocate(dut, 9, idx, slot=slot)
    await _commit(
        dut, [{"valid": 1, "cond_branch": 1, "tag": 9, "taken": int(not raw)}, None]
    )
    train = _train(dut)
    assert train["valid"] and train["bank"] == slot
    assert {k: train["lookup"][k] for k in lookup} == lookup
    assert train["alt_taken"] == raw
    assert train["taken"] != raw and not train["mispredicted"]


@cocotb.test()
async def test_retired_branch_trains_from_its_saved_lookup(dut: Any) -> None:
    """Commit trains with the saved lookup, bank, alternate, and outcome."""
    await _setup_test(dut)

    idx = await _accept_branch(dut, lookup=LOOKUP_A, bank=1, base_taken=False)
    await _allocate(dut, 9, idx)
    idx_b = await _accept_branch(dut, slot=1, lookup=LOOKUP_B, bank=0, base_taken=False)
    await _allocate(dut, 10, idx_b, slot=1)

    await _commit(
        dut,
        [{"valid": 1, "cond_branch": 1, "tag": 9, "taken": 1, "mispredicted": 1}, None],
    )
    train = _train(dut)
    assert train["valid"]
    assert {k: train["lookup"][k] for k in LOOKUP_A} == LOOKUP_A
    assert train["bank"] == 1
    assert not train["alt_taken"]  # the base direction (no T1 alternate)
    assert train["taken"]
    assert train["mispredicted"]

    await _commit(dut, [None, {"valid": 1, "cond_branch": 1, "tag": 10, "taken": 0}])
    train = _train(dut)
    assert train["valid"]
    assert {k: train["lookup"][k] for k in LOOKUP_B} == LOOKUP_B
    assert train["bank"] == 0
    assert train["alt_taken"]  # T1's direction behind the T2 provider
    assert not train["taken"]
    assert not train["mispredicted"]

    await _step(dut)
    assert not _train(dut)["valid"]


@cocotb.test()
async def test_branch_without_a_lookup_or_not_conditional_does_not_train(
    dut: Any,
) -> None:
    """Uncovered lookups and non-conditional retirements leave training idle."""
    await _setup_test(dut)

    idx = await _accept_branch(dut, lookup=LOOKUP_A, lookup_valid=False)
    await _allocate(dut, 12, idx)
    await _commit(dut, [{"valid": 1, "cond_branch": 1, "tag": 12, "taken": 1}, None])
    assert not _train(dut)["valid"]

    idx = await _accept_branch(dut, lookup=LOOKUP_A)
    await _allocate(dut, 13, idx)
    await _commit(dut, [{"valid": 1, "cond_branch": 0, "taken_cf": 1, "tag": 13}, None])
    assert not _train(dut)["valid"]


@cocotb.test()
async def test_slot2_training_respects_configured_hold_depth(dut: Any) -> None:
    """Slot 1 trains first; deferred slot-2 branches drain oldest-first up to FIFO depth."""
    await _setup_test(dut)
    dual_hold = bool(int(dut.DUAL_HOLD.value))

    # Each branch's saved lookup carries its tag in index1.
    for tag, lookup in (
        (1, LOOKUP_A),
        (2, LOOKUP_B),
        (3, LOOKUP_A),
        (4, LOOKUP_B),
        (5, LOOKUP_A),
        (6, LOOKUP_B),
    ):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag}, bank=tag & 1)
        await _allocate(dut, tag, idx)

    def _branch(tag: int) -> dict[str, int]:
        return {"valid": 1, "cond_branch": 1, "tag": tag}

    # Both slots retire branches: slot 1 trains, slot 2 waits.
    await _commit(dut, [_branch(1), _branch(2)])
    assert _train(dut)["lookup"]["index1"] == 1
    # Slot 1 trains again with a second slot-2 branch.
    await _commit(dut, [_branch(3), _branch(4)])
    assert _train(dut)["lookup"]["index1"] == 3
    if dual_hold:
        # 2-deep FIFO drains oldest-first: tag 2 then tag 4.
        await _commit(dut, [None, None])
        train = _train(dut)
        assert train["valid"]
        assert train["lookup"]["index1"] == 2
        await _commit(dut, [None, None])
        train = _train(dut)
        assert train["valid"]
        assert train["lookup"]["index1"] == 4
        await _step(dut)
        assert not _train(dut)["valid"]

        # Three consecutive dual-branch commits overflow the 2-deep FIFO:
        # oldest entry (2) stays in held while newer slot-2 (6) replaces held2 (4).
        await _commit(dut, [_branch(1), _branch(2)])
        assert _train(dut)["lookup"]["index1"] == 1
        await _commit(dut, [_branch(3), _branch(4)])
        assert _train(dut)["lookup"]["index1"] == 3
        await _commit(dut, [_branch(5), _branch(6)])
        assert _train(dut)["lookup"]["index1"] == 5
        await _commit(dut, [None, None])
        assert _train(dut)["valid"] and _train(dut)["lookup"]["index1"] == 2
        await _commit(dut, [None, None])
        assert _train(dut)["valid"] and _train(dut)["lookup"]["index1"] == 6
        await _step(dut)
        assert not _train(dut)["valid"]
    else:
        # 1-deep mode: newer slot-2 (4) replaced held (2).
        await _commit(dut, [None, None])
        train = _train(dut)
        assert train["valid"]
        assert train["lookup"]["index1"] == 4
        await _step(dut)
        assert not _train(dut)["valid"]

    # With nothing held, a lone slot-2 branch trains at once.
    await _commit(dut, [None, _branch(5)])
    train = _train(dut)
    assert train["valid"]
    assert train["lookup"]["index1"] == 5


@cocotb.test()
async def test_held_slot2_training_is_dropped_when_its_entry_is_reused(
    dut: Any,
) -> None:
    """Held slot-2 branches behind constant slot-1 training lose their entries on wrap."""
    await _setup_test(dut)
    dual_hold = bool(int(dut.DUAL_HOLD.value))

    for tag, lookup in (
        (1, LOOKUP_A),
        (2, LOOKUP_B),
        (3, LOOKUP_A),
        (4, LOOKUP_B),
    ):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag})
        await _allocate(dut, tag, idx)

    await _commit(
        dut,
        [
            {"valid": 1, "cond_branch": 1, "tag": 1},
            {"valid": 1, "cond_branch": 1, "tag": 2},
        ],
    )
    if dual_hold:
        await _commit(
            dut,
            [
                {"valid": 1, "cond_branch": 1, "tag": 3},
                {"valid": 1, "cond_branch": 1, "tag": 4},
            ],
        )

    # Slot 1 trains every cycle while new branch packets take every entry,
    # overwriting both held entries on wraparound.
    _drive_commit(dut, [{"valid": 1, "cond_branch": 1, "tag": 1}, None])
    dut.i_pd_accept.value = 1
    dut.i_pd_q_cond_branch.value = 0b01
    dut.i_tage_slot_valid.value = 0b01
    dut.i_tage_slot_lookup.value = pack_struct(
        TAGE_LOOKUP_FIELDS, {**LOOKUP_A, "index1": 3}
    )
    for _ in range(FTQ_MASK + 2):
        await _step(dut)
        assert _train(dut)["valid"]
    _clear_commit(dut)
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 0
    dut.i_tage_slot_valid.value = 0

    # The first cycle without slot-1 training would have drained the hold.
    await _step(dut)
    assert not _train(dut)["valid"]


@cocotb.skipif(not DUAL_HOLD, reason="requires a two-entry training hold")
@cocotb.test()
async def test_two_deep_hold_fifo_shifts_on_drain(dut: Any) -> None:
    """With DUAL_HOLD=1, draining held shifts held2->held while incoming slot-2 enters held2."""
    await _setup_test(dut)

    def _branch(tag: int) -> dict[str, int]:
        return {"valid": 1, "cond_branch": 1, "tag": tag}

    for tag, lookup in (
        (1, LOOKUP_A),
        (2, LOOKUP_B),
        (3, LOOKUP_A),
        (4, LOOKUP_B),
        (5, LOOKUP_A),
    ):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag})
        await _allocate(dut, tag, idx)

    await _commit(dut, [_branch(1), _branch(2)])
    assert _train(dut)["lookup"]["index1"] == 1
    await _commit(dut, [_branch(3), _branch(4)])
    assert _train(dut)["lookup"]["index1"] == 3
    # No slot-1 training: tag 2 drains from held while tag 4 shifts to held and tag 5 enters held2.
    await _commit(dut, [None, _branch(5)])
    assert _train(dut)["valid"] and _train(dut)["lookup"]["index1"] == 2
    await _commit(dut, [None, None])
    assert _train(dut)["valid"] and _train(dut)["lookup"]["index1"] == 4
    await _commit(dut, [None, None])
    assert _train(dut)["valid"] and _train(dut)["lookup"]["index1"] == 5
    await _step(dut)
    assert not _train(dut)["valid"]


@cocotb.skipif(not DUAL_HOLD, reason="requires a two-entry training hold")
@cocotb.test()
async def test_two_deep_hold_compacts_held2_when_held_entry_is_reused(dut: Any) -> None:
    """FTQ collision on held drops held and compacts surviving held2 into held."""
    await _setup_test(dut)

    def _branch(tag: int) -> dict[str, int]:
        return {"valid": 1, "cond_branch": 1, "tag": tag}

    for tag, lookup in (
        (1, LOOKUP_A),
        (2, LOOKUP_B),
        (3, LOOKUP_A),
        (4, LOOKUP_B),
    ):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag})
        await _allocate(dut, tag, idx)
    await _commit(dut, [_branch(1), _branch(2)])  # held = idx 1 (tag 2)
    await _commit(dut, [_branch(3), _branch(4)])  # held2 = idx 3 (tag 4)

    _drive_commit(dut, [_branch(1), None])
    dut.i_pd_accept.value = 1
    dut.i_pd_q_cond_branch.value = 0b01
    dut.i_tage_slot_valid.value = 0b01
    dut.i_tage_slot_lookup.value = pack_struct(
        TAGE_LOOKUP_FIELDS, {**LOOKUP_A, "index1": 9}
    )
    # Advance write pointer until it has overwritten idx 1 (leaving idx 3 untouched).
    for _ in range(FTQ_MASK + 2):
        await _step(dut)
        if int(dut.ftq_write_ptr.value) == 2:
            break
    assert int(dut.ftq_write_ptr.value) == 2
    _clear_commit(dut)
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 0
    dut.i_tage_slot_valid.value = 0
    await _step(dut)
    train = _train(dut)
    assert train["valid"] and train["lookup"]["index1"] == 4
    await _step(dut)
    assert not _train(dut)["valid"]


@cocotb.skipif(not DUAL_HOLD, reason="requires a two-entry training hold")
@cocotb.test()
async def test_two_deep_hold_drops_held2_when_held2_entry_is_reused(dut: Any) -> None:
    """FTQ collision on held2 drops held2 while surviving held still drains."""
    await _setup_test(dut)

    def _branch(tag: int) -> dict[str, int]:
        return {"valid": 1, "cond_branch": 1, "tag": tag}

    for tag, lookup in (
        (1, LOOKUP_A),
        (2, LOOKUP_B),
        (3, LOOKUP_A),
        (4, LOOKUP_B),
    ):
        idx = await _accept_branch(dut, lookup={**lookup, "index1": tag})
        await _allocate(dut, tag, idx)
    await _commit(dut, [_branch(1), _branch(4)])  # held = idx 3 (tag 4)
    await _commit(dut, [_branch(3), _branch(2)])  # held2 = idx 1 (tag 2)

    _drive_commit(dut, [_branch(1), None])
    dut.i_pd_accept.value = 1
    dut.i_pd_q_cond_branch.value = 0b01
    dut.i_tage_slot_valid.value = 0b01
    dut.i_tage_slot_lookup.value = pack_struct(
        TAGE_LOOKUP_FIELDS, {**LOOKUP_A, "index1": 9}
    )
    # Advance write pointer until it has overwritten idx 1 (held2) while idx 3 (held) stays intact.
    for _ in range(FTQ_MASK + 2):
        await _step(dut)
        if int(dut.ftq_write_ptr.value) == 2:
            break
    assert int(dut.ftq_write_ptr.value) == 2
    _clear_commit(dut)
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 0
    dut.i_tage_slot_valid.value = 0
    await _step(dut)
    train = _train(dut)
    assert train["valid"] and train["lookup"]["index1"] == 4
    await _step(dut)
    assert not _train(dut)["valid"]


@cocotb.test()
async def test_slot2_pd_veto_discards_fast_btb_push_without_pushing_fallthrough(
    dut: Any,
) -> None:
    """Arm 4 with taken=0 after a slot-2 fast-BTB push restores lookup history cleanly."""
    await _setup_test(dut)
    pre_branch_hist = 0x1357_9BDF_2468_ACE0
    dut.i_hist_push.value = 1
    for shift in range(HIST_BITS - PATH_BITS, -1, -PATH_BITS):
        dut.i_fetch_pc_path_bits.value = (pre_branch_hist >> shift) & 0b11
        await _step(dut)
    dut.i_hist_push.value = 0
    await _settle()
    assert _lookup_hist(dut) == pre_branch_hist

    # Cycle T: PD accepts a slot-2 conditional branch whose fast-BTB prediction
    # was taken (`base_taken=True`), while `i_hist_push` shifts the fast-BTB
    # target's path bits (0b11) into the live fetch history.
    idx = _write_index(dut)
    dut.i_pd_accept.value = 1
    dut.i_tage_slot_valid.value = 0b10
    dut.i_tage_slot_bank.value = 0b10
    dut.i_base_taken.value = 0b10
    dut.i_tage_slot_lookup_2.value = pack_struct(TAGE_LOOKUP_FIELDS, LOOKUP_A)
    dut.i_tage_lookup_hist.value = pre_branch_hist
    dut.i_hist_push.value = 1
    dut.i_fetch_pc_path_bits.value = 0b11
    await _step(dut)

    # Confirm the speculative fast-BTB push polluted hist_q before the PD veto.
    # Cycle T+1: PD presents the registered slot-2 branch decode on i_pd_q_*.
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 0b10
    dut.i_tage_slot_valid.value = 0
    dut.i_hist_push.value = 0
    await _settle()
    assert _lookup_hist(dut) == _push(pre_branch_hist, 0b11)

    # Cycle T+1 (PD redirect cycle): PD vetoes the slot-2 branch (`taken=0`).
    # Even if another speculative push occurs on this edge, pd_hist_q captures
    # `pre_branch_hist` and pd_taken_q captures 0.
    dut.i_pd_redirect_taken.value = 0
    dut.i_hist_push.value = 1
    dut.i_fetch_pc_path_bits.value = 0b01
    await _step(dut)
    dut.i_pd_q_cond_branch.value = 0
    dut.i_hist_push.value = 0

    # Cycle T+2: fetch_pc_decoupled asserts arm 4 (ARM_PD_REDIRECT) with fall-through
    # fetch PC path bits (0b10) on i_fetch_pc_path_bits. Because taken=0, arm 4
    # must restore `pre_branch_hist` and NOT push 0b10.
    dut.i_hist_restore_arm.value = 1 << ARM_PD_REDIRECT
    dut.i_fetch_pc_path_bits.value = 0b10
    await _settle()
    assert _lookup_hist(dut) == pre_branch_hist
    await _step(dut)
    dut.i_hist_restore_arm.value = 0
    await _settle()
    assert _lookup_hist(dut) == pre_branch_hist

    # Allocate and retire the vetoed slot-2 branch: its FTQ entry must still
    # carry base_taken[1] = True as alt_taken when no T1 alternate matched.
    await _allocate(dut, 14, idx, slot=1)
    await _commit(
        dut,
        [
            None,
            {"valid": 1, "cond_branch": 1, "tag": 14, "taken": 0, "mispredicted": 0},
        ],
    )
    train = _train(dut)
    assert train["valid"]
    assert train["bank"] == 1
    assert train["alt_taken"] is True
    assert train["taken"] is False
    assert train["mispredicted"] is False


@cocotb.test()
async def test_direction_snapshot_precedes_branch_and_rewinds_younger_packets(
    dut: Any,
) -> None:
    """Recover both full-width histories for branches, returns, and JALs in either slot."""
    await _setup_test(dut)
    width = len(dut.o_lookup_dir_hist)
    mask = (1 << width) - 1
    full_path = 0xD234_8901_BCDE_52A7
    for recovering_slot, taken, path_bits, jalr, jal, saved_path in (
        (1, 0, 3, False, False, 0xD234),
        (1, 1, 3, False, False, 0xD234),
        (0, 0, 3, False, False, full_path),
        (1, 1, 0, False, False, full_path),
        (0, 1, 2, True, False, full_path),
        (1, 1, 3, True, False, full_path),
        (0, 1, 2, False, True, full_path),
        (1, 1, 3, False, True, full_path),
    ):
        direction_bit = path_bits & 1 if (jalr or jal) else taken
        expected = int(dut.o_lookup_dir_hist.value)
        assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(expected)
        for n in range(width + 5):
            slot = n % 2
            bit = int(n % 5 in (0, 2))
            dut.i_pd_accept.value = 1
            dut.i_alloc_jal.value = 1 << slot
            await _step(dut)
            dut.i_pd_accept.value = 0
            dut.i_alloc_jal.value = 0
            dut.i_pd_q_cf.value = 1 << slot
            dut.i_pd_q_pred_taken.value = bit << slot
            dut.i_alloc_q.value = 1 << slot
            await _settle()
            expected = ((expected << 1) | bit) & mask
            assert int(dut.o_lookup_dir_hist.value) == expected
            assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(expected)
        # A return or JAL owns an FTQ entry without a predictor lookup.
        index = await _accept_branch(
            dut,
            slot=recovering_slot,
            hist=saved_path,
            jalr=jalr,
            jal=jal,
            cf=True,
            pred_taken=bool(1 - direction_bit),
        )
        dut.i_alloc_q.value = 0
        await _allocate(
            dut,
            7,
            index,
            slot=recovering_slot,
            cond=not (jalr or jal),
            jalr=jalr,
            jal=jal,
        )
        await _accept_branch(dut, hist=0x21, cf=True, pred_taken=True)
        dut.i_early_tag.value = 7
        dut.i_early_active.value = 1
        dut.i_early_taken.value = taken
        dut.i_early_dir_bit.value = direction_bit
        await _step(dut)
        dut.i_pd_q_cf.value = 0
        dut.i_pd_q_cond_branch.value = 0
        dut.i_pd_q_jalr.value = 0
        dut.i_early_active.value = 0
        dut.i_hist_restore_arm.value = 1 << ARM_RECOVERY
        dut.i_fetch_pc_path_bits.value = path_bits
        await _settle()
        restored = ((expected << 1) | direction_bit) & mask
        assert int(dut.o_lookup_dir_hist.value) == restored
        assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(restored)
        assert _lookup_hist(dut) == (
            _push(saved_path, path_bits) if taken else saved_path
        )
        assert _write_index(dut) == (index + 1) & FTQ_MASK
        assert int(dut.ftq_dispatch_ptr.value) == (index + 1) & FTQ_MASK
        await _step(dut)
        dut.i_hist_restore_arm.value = 0
        await _settle()


@cocotb.test()
async def test_full_recovery_uses_both_retirement_slots(dut: Any) -> None:
    """Branches push their outcome, jumps their target bit, and invalid slots push neither."""
    await _setup_test(dut)
    expected_dir = expected_path = 0
    mask = (1 << len(dut.o_lookup_dir_hist)) - 1
    for n in range(94):
        bundle: list[dict[str, int] | None] = []
        for slot in range(2):
            valid = int((n + slot) % 5 != 0)
            cond = int((n + slot) % 3 == 0)
            cf = int((n + slot) % 4 != 0)
            taken = int((n + slot) % 3 != 1) if cond else 1
            target = (n + 2 * slot) % 4
            bundle.append(
                dict(
                    valid=valid,
                    cond_branch=cond,
                    cf=cf,
                    taken=taken,
                    taken_cf=cf * taken,
                    target_bits=target,
                )
            )
            if valid and cf:
                expected_dir = (
                    (expected_dir << 1) | (taken if cond else target & 1)
                ) & mask
                if taken:
                    expected_path = _push(expected_path, target)
        await _commit(dut, bundle)
        # Vary pending speculative work while the restore owns the lookup.
        dut.i_pd_accept.value = 1
        dut.i_pd_q_cf.value = 2
        dut.i_pd_q_pred_taken.value = 2
        dut.i_hist_push.value = 1
        dut.i_hist_restore_arm.value = 1 << (ARM_TRAP, ARM_FENCE, ARM_RECOVERY)[n % 3]
        await _settle()
        assert int(dut.o_lookup_dir_hist.value) == expected_dir
        assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(expected_dir)
        assert _lookup_hist(dut) == expected_path


@cocotb.test()
async def test_indirect_training_uses_its_saved_slot_and_target(dut: Any) -> None:
    """Two retiring JALRs use their respective saved lookup, bank and resolved target."""
    await _setup_test(dut)
    markers = [0x4351A, 0xA62C1]
    for slot, tag in enumerate((8, 19)):
        index = _write_index(dut)
        dut.i_pd_accept.value = 1
        dut.i_tage_slot_valid.value = 1 << slot
        dut.i_tage_slot_bank.value = slot << slot
        dut.i_itt_slot_lookup.value = markers[0]
        dut.i_itt_slot_lookup_2.value = markers[1]
        await _step(dut)
        dut.i_pd_accept.value = 0
        dut.i_tage_slot_valid.value = 0
        dut.i_pd_q_jalr.value = 1 << slot
        dut.i_pd_q_itt_eligible.value = 1 << slot
        await _settle()
        await _allocate(dut, tag, index, slot=slot, cond=False, jalr=True)
        dut.i_pd_q_jalr.value = 0
        dut.i_pd_q_itt_eligible.value = 0
    targets = [0x2A_8000_0246 >> 1, 0x40_8000_0246 >> 1]
    await _commit(
        dut,
        [
            dict(valid=1, jalr=1, tag=8, target=targets[0]),
            dict(valid=1, jalr=1, tag=19, target=targets[1]),
        ],
    )
    for slot in range(2):
        assert dut.o_itt_train_valid.value and not dut.o_train_valid.value
        assert int(dut.o_itt_train_bank.value) == slot
        assert int(dut.o_itt_train_lookup.value) == markers[slot]
        assert int(dut.o_itt_train_target.value) == targets[slot]
        await _step(dut)
    assert not dut.o_itt_train_valid.value


@cocotb.test()
async def test_indirect_target_drains_across_jal_recovery(dut: Any) -> None:
    """Train a deferred JALR in a different Sv39 region across a retiring JAL miss."""
    await _setup_test(dut)
    last = (1 << ROB_TAG_WIDTH) - 1
    marker = 0xA62C1
    target = 0x40_8000_024A
    # Separate dispatches can retire together. The second pair puts the
    # indirect jump behind a deferred conditional in the two-entry hold.
    for tag in (last - 3, last - 2, last - 1, last, 0):
        indirect = tag == last
        direct = tag == 0
        dut.i_itt_slot_lookup.value = marker if indirect else 0
        index = await _accept_branch(
            dut,
            lookup={**LOOKUP_B, "index1": tag},
            bank=int(indirect),
            jalr=indirect,
            jal=direct,
            cf=True,
            pred_taken=tag == last - 3,
        )
        dut.i_pd_q_itt_eligible.value = int(indirect)
        await _allocate(
            dut, tag, index, cond=not (indirect or direct), jalr=indirect, jal=direct
        )

    def branch(tag: int, taken: int = 0) -> dict[str, int]:
        return dict(
            valid=1,
            tag=tag,
            cf=1,
            cond_branch=1,
            taken=taken,
            taken_cf=taken,
            target_bits=1,
        )

    jump = dict(
        valid=1,
        tag=last,
        cf=1,
        jalr=1,
        taken=1,
        taken_cf=1,
        target=target >> 1,
        target_bits=2,
    )
    for tag, partner in ((last - 3, branch(last - 2)), (last - 1, jump)):
        await _commit(dut, [branch(tag, int(tag == last - 3)), partner])
        train = _train(dut)
        assert train["valid"] and train["lookup"]["index1"] == tag
        assert not dut.o_itt_train_valid.value

    # The JAL owns a history entry but no training slot. Its commit
    # rewinds speculative allocation and lets the oldest saved lookup drain.
    miss = dict(
        valid=1, tag=0, cf=1, jal=1, taken=1, taken_cf=1, mispredicted=1, target_bits=3
    )
    dut.i_flush_full.value = 1
    await _commit(dut, [miss, None])
    dut.i_flush_full.value = 0
    dut.i_hist_restore_arm.value = 1 << ARM_RECOVERY
    await _settle()
    assert _lookup_hist(dut) == 0b01_10_11
    assert int(dut.o_lookup_dir_hist.value) == 0b10001
    assert int(dut.o_lookup_dir_fold.value) == _fold_dir_tables(0b10001)
    if DUAL_HOLD:
        train = _train(dut)
        assert train["valid"] and train["lookup"]["index1"] == last - 2
        assert train["alt_taken"] and not train["taken"]
        assert not dut.o_itt_train_valid.value
        await _step(dut)
        dut.i_hist_restore_arm.value = 0
    assert dut.o_itt_train_valid.value and not dut.o_train_valid.value
    assert int(dut.o_itt_train_lookup.value) == marker
    assert int(dut.o_itt_train_bank.value) == 1
    assert int(dut.o_itt_train_target.value) == target >> 1
    assert not dut.o_itt_train_mispredicted.value
    await _step(dut)
    dut.i_hist_restore_arm.value = 0
    assert not dut.o_itt_train_valid.value and not dut.o_train_valid.value


@cocotb.test()
async def test_jal_entry_frees_on_commit_without_training(dut: Any) -> None:
    """A JAL takes a history-only FTQ entry that frees at commit without training."""
    await _setup_test(dut)

    first = await _accept_branch(dut, slot=0, lookup=LOOKUP_A, cf=True)
    await _allocate(dut, 4, first, slot=0)
    second = await _accept_branch(dut, slot=1, lookup=LOOKUP_B, jal=True, cf=True)
    dut.i_pd_q_itt_eligible.value = 0b10
    await _allocate(dut, 5, second, slot=1, cond=False, jal=True)
    dut.i_pd_q_itt_eligible.value = 0
    dut.i_pd_q_cf.value = 0
    third = await _accept_branch(dut, slot=0, lookup=LOOKUP_A, cf=True)
    await _allocate(dut, 6, third, slot=0)
    dut.i_pd_q_cond_branch.value = 0
    dut.i_pd_q_cf.value = 0

    # Retiring a conditional branch with a slot-2 JAL trains only the branch,
    # leaves the slot-2 hold empty, and frees both FTQ entries.
    await _commit(
        dut,
        [
            {"valid": 1, "cond_branch": 1, "tag": 4, "taken": 1},
            {"valid": 1, "jal": 1, "cf": 1, "taken_cf": 1, "tag": 5, "target_bits": 2},
        ],
    )
    train = _train(dut)
    assert train["valid"]
    assert {k: train["lookup"][k] for k in LOOKUP_A} == LOOKUP_A
    assert not dut.o_itt_train_valid.value
    assert not dut.held_valid.value
    assert int(dut.ftq_commit_ptr.value) == (second + 1) & FTQ_MASK

    await _step(dut)
    assert not _train(dut)["valid"]
    assert not dut.o_itt_train_valid.value

    dut.i_flush_full.value = 1
    await _step(dut)
    dut.i_flush_full.value = 0
    await _settle()
    assert _write_index(dut) == (second + 1) & FTQ_MASK
    assert int(dut.ftq_dispatch_ptr.value) == (second + 1) & FTQ_MASK

    # A lone slot-1 JAL frees its entry and produces neither training pulse.
    fourth = await _accept_branch(dut, slot=0, lookup=LOOKUP_B, jal=True, cf=True)
    dut.i_pd_q_itt_eligible.value = 0b01
    await _allocate(dut, 9, fourth, slot=0, cond=False, jal=True)
    dut.i_pd_q_itt_eligible.value = 0
    dut.i_pd_q_cf.value = 0
    await _commit(
        dut,
        [
            {"valid": 1, "jal": 1, "cf": 1, "taken_cf": 1, "tag": 9, "target_bits": 1},
            None,
        ],
    )
    assert not _train(dut)["valid"]
    assert not dut.o_itt_train_valid.value
    assert int(dut.ftq_commit_ptr.value) == (fourth + 1) & FTQ_MASK
