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

"""Unit tests for the tagged direction predictor (tage_predictor)."""

from collections import Counter
from collections.abc import Mapping
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.cpu_structs import (
    TAGE_INDEX_BITS,
    TAGE_LOOKUP_FIELDS,
    TAGE_MATCH_FIELDS,
    TAGE_TABLES,
    TAGE_TAG_BITS,
)
from cocotb_tests.scalar_tage import (
    CTR_WEAK_NOT_TAKEN,
    CTR_WEAK_TAKEN,
    LOOP_ENTRY_BITS,
    LOOP_ENTRY_MASK,
    TABLE_HIST_BITS,
    TABLES,
    USE_ALT_BITS,
    USE_ALT_IDX_MASK,
    WORD_BITS,
    WORD_MASK,
    LoopEntry,
    Lookup,
    Row,
    ScalarTage,
    loop_extract_set,
    loop_extract_tag,
    pc_word as _word,
    predictor_loop_reader,
    predictor_row_reader,
    predictor_use_alt_reader,
    word_keys as _expected_keys,
)
from utils.packed_structs import pack_struct, unpack_struct


CLOCK_PERIOD_NS = 10
HIST_BITS = 128
T1_HIST_BITS = TABLE_HIST_BITS[0]
HIST_MASK = (1 << HIST_BITS) - 1

PC_A = 0x80000100  # even word: bank 0
PC_B = 0x80000344  # odd word: bank 1


def _bank_word(lookup_word: int, bank: int) -> int:
    """Return the word bank `bank` reads for a lookup at lookup_word."""
    return lookup_word if (lookup_word & 1) == bank else (lookup_word + 1) & WORD_MASK


# Tables have no reset and may power up occupied. Tests that require empty
# allocation candidates prepare only their own rows; other entries stay arbitrary.
_used_entries: set[tuple[int, int, int]] = set()


def _fresh_hist(dut: Any, pc: int) -> int:
    """Reserve fresh rows and make their valid/useful bits empty for the case."""
    word = _word(pc)
    for seed in range(1, 1 << 16):
        hist = (seed * 0x9E37_79B9_7F4A_7C15) & HIST_MASK
        entries = set()
        for lookup_word in (word, (word + 1) & WORD_MASK):
            keys = _expected_keys(lookup_word, hist)
            for bank in (0, 1):
                for n in range(1, TAGE_TABLES + 1):
                    entries.add((n, bank, keys[f"index{n}"]))
        if entries.isdisjoint(_used_entries):
            _used_entries.update(entries)
            for table, bank, index in entries:
                storage = dut.gen_bank[bank].gen_table[table - 1]
                for copy in (storage.u_lookup_copy, storage.u_train_copy):
                    row = copy.ram[index]
                    payload_mask = ((1 << (len(row) - 1)) - 1) & ~3
                    row.value = int(row.value) & payload_mask
            if int(dut.LOOP_PRED_EN.value):
                for lookup_word in (word, (word + 1) & WORD_MASK):
                    lkeys = _expected_keys(lookup_word, hist)
                    lset = loop_extract_set(int(lkeys["index1"]), int(lkeys["tag1"]))
                    dut.gen_loop.u_loop_predictor.gen_bank[lookup_word & 1].set_ram[
                        lset
                    ].value = 0
            return hist
    raise AssertionError("no history reaches unused entries")


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to idle values."""
    dut.i_lookup_word.value = 0
    dut.i_lookup_hist.value = 0
    dut.i_lookup_capture.value = 0
    dut.i_train_valid.value = 0
    dut.i_train_lookup.value = 0
    dut.i_train_bank.value = 0
    dut.i_train_alt_taken.value = 0
    dut.i_train_taken.value = 0
    dut.i_train_mispredicted.value = 0


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _cycle(dut: Any) -> None:
    """Advance one clock edge and let registered state settle."""
    await RisingEdge(dut.i_clk)
    await _settle()


async def _setup_test(dut: Any) -> None:
    """Start the clock and let the idle training input reach its write stage."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    await FallingEdge(dut.i_clk)


def _bank(dut: Any, bank: int) -> dict[str, int | bool]:
    """Return one bank's registered lookup result."""
    signal = dut.o_bank1 if bank else dut.o_bank0
    return unpack_struct(TAGE_LOOKUP_FIELDS, int(signal.value))


async def _lookup(dut: Any, pc: int, hist: int) -> list[dict[str, int | bool]]:
    """Capture one lookup and return both banks' results."""
    dut.i_lookup_word.value = _word(pc)
    dut.i_lookup_hist.value = hist
    dut.i_lookup_capture.value = 1
    await _cycle(dut)
    dut.i_lookup_capture.value = 0
    await _settle()
    return [_bank(dut, 0), _bank(dut, 1)]


async def _lookup_word(dut: Any, pc: int, hist: int) -> dict[str, int | bool]:
    """Capture one lookup and return the result for the bank holding pc."""
    banks = await _lookup(dut, pc, hist)
    return banks[_word(pc) & 1]


def _drive_train(
    dut: Any,
    lookup: dict[str, int | bool],
    bank: int,
    *,
    taken: bool,
    mispredicted: bool,
    alt_taken: bool = False,
) -> None:
    """Drive one training request for a saved lookup."""
    dut.i_train_valid.value = 1
    dut.i_train_lookup.value = pack_struct(TAGE_LOOKUP_FIELDS, lookup)
    dut.i_train_bank.value = bank
    dut.i_train_alt_taken.value = int(alt_taken)
    dut.i_train_taken.value = int(taken)
    dut.i_train_mispredicted.value = int(mispredicted)


async def _train(
    dut: Any,
    lookup: dict[str, int | bool],
    bank: int,
    *,
    taken: bool,
    mispredicted: bool,
    alt_taken: bool = False,
) -> None:
    """Apply one training request; return once its write has landed."""
    _drive_train(
        dut, lookup, bank, taken=taken, mispredicted=mispredicted, alt_taken=alt_taken
    )
    await _cycle(dut)  # read stage
    dut.i_train_valid.value = 0
    await _cycle(dut)  # write stage


@cocotb.test()
async def test_empty_lookup_misses_and_reports_keys_for_both_words(dut: Any) -> None:
    """An empty table misses; each bank reports the hashed keys of its word."""
    await _setup_test(dut)

    for pc in (PC_A, PC_B):
        hist = _fresh_hist(dut, pc)
        banks = await _lookup(dut, pc, hist)
        word = _word(pc)
        assert int(dut.o_lookup_word.value) == word
        assert int(dut.o_lookup_word_next.value) == (word + 1) & WORD_MASK
        assert int(dut.o_lookup_hist.value) == hist
        for bank in (0, 1):
            result = banks[bank]
            for n in range(1, TAGE_TABLES + 1):
                assert not result[f"hit{n}"]
            assert not result["alt_tagged"]
            for key, value in _expected_keys(_bank_word(word, bank), hist).items():
                assert result[key] == value, (pc, bank, key)


@cocotb.test()
async def test_t1_hashes_only_the_newest_history_bits(dut: Any) -> None:
    """History above T1_HIST_BITS changes T2's keys but not T1's."""
    await _setup_test(dut)

    hist = _fresh_hist(dut, PC_A)
    base = await _lookup_word(dut, PC_A, hist)
    changed = await _lookup_word(dut, PC_A, hist ^ (1 << (T1_HIST_BITS + 3)))

    assert changed["index1"] == base["index1"]
    assert changed["tag1"] == base["tag1"]
    assert (changed["index2"], changed["tag2"]) != (base["index2"], base["tag2"])


@cocotb.test()
async def test_capture_low_holds_the_registered_lookup(dut: Any) -> None:
    """With i_lookup_capture low, new lookup inputs do not reach the outputs."""
    await _setup_test(dut)

    hist = _fresh_hist(dut, PC_A)
    held = await _lookup(dut, PC_A, hist)
    dut.i_lookup_word.value = _word(PC_B)
    dut.i_lookup_hist.value = hist ^ HIST_MASK
    await _cycle(dut)
    await _cycle(dut)

    assert int(dut.o_lookup_word.value) == _word(PC_A)
    assert int(dut.o_lookup_hist.value) == hist
    assert [_bank(dut, 0), _bank(dut, 1)] == held


@cocotb.test()
async def test_miss_allocates_weak_t1_and_t2_entries(dut: Any) -> None:
    """A cold misprediction allocates weak entries in T1 and T2."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)

    hit = await _lookup_word(dut, PC_A, hist)
    assert hit["hit1"] and hit["hit2"]
    assert not hit["hit3"] and not hit["hit4"]
    assert hit["taken"]
    assert hit["alt_tagged"] and hit["alt_tagged_taken"]

    # Weakly taken with zero usefulness: one not-taken outcome flips both
    # provider T2 and alternate T1.
    await _train(dut, hit, 0, taken=False, mispredicted=False)
    flipped = await _lookup_word(dut, PC_A, hist)
    assert flipped["hit1"] and flipped["hit2"]
    assert not flipped["taken"]
    assert flipped["alt_tagged"] and not flipped["alt_tagged_taken"]


@cocotb.test()
async def test_correct_prediction_without_provider_does_not_allocate(dut: Any) -> None:
    """Only a misprediction allocates."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=False)

    again = await _lookup_word(dut, PC_A, hist)
    assert not again["hit1"]
    assert not again["hit2"]


@cocotb.test()
async def test_t2_mispredict_allocates_t3_and_t4(dut: Any) -> None:
    """A T2 misprediction allocates in T3 and T4, with T4 then providing."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    first = await _lookup_word(dut, PC_A, hist)
    assert first["hit1"] and first["hit2"] and not first["hit3"] and first["taken"]

    # T2 provided taken with T1 as alternate; the branch went not-taken.
    # T3 and T4 allocate weakly not-taken while weak T2 and its alternate T1 flip.
    await _train(dut, first, 0, taken=False, mispredicted=True)
    both = await _lookup_word(dut, PC_A, hist)
    assert all(both[f"hit{n}"] for n in TABLES)
    assert not both["taken"]  # T4, weakly not-taken
    assert both["alt_tagged"]
    assert not both["alt_tagged_taken"]  # T3, weakly not-taken
    assert _peek_ctr(dut, 2, 0, int(first["index2"])) == CTR_WEAK_NOT_TAKEN
    assert _peek_ctr(dut, 1, 0, int(first["index1"])) == CTR_WEAK_NOT_TAKEN


@cocotb.test()
async def test_top_provider_mispredict_updates_counter_without_allocating(
    dut: Any,
) -> None:
    """Each misprediction allocates up to two tables higher; T4 updates itself and weak alt."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    lookup = await _lookup_word(dut, PC_A, hist)
    taken = True
    for expected_top in (2, 4):
        await _train(dut, lookup, 0, taken=taken, mispredicted=True)
        lookup = await _lookup_word(dut, PC_A, hist)
        assert all(lookup[f"hit{m}"] for m in range(1, expected_top + 1)), expected_top
        assert not any(
            lookup[f"hit{m}"] for m in range(expected_top + 1, TAGE_TABLES + 1)
        ), expected_top
        assert lookup["taken"] == taken, expected_top
        taken = not taken

    # T4 is weakly not-taken with zero usefulness, and T3 is weakly not-taken:
    # a taken misprediction flips both T4 and alternate T3 without allocating.
    top = lookup
    await _train(dut, top, 0, taken=taken, mispredicted=True)
    after = await _lookup_word(dut, PC_A, hist)
    assert all(after[f"hit{m}"] for m in TABLES)
    assert after["taken"] == taken
    assert after["alt_tagged"]
    assert after["alt_tagged_taken"] == taken

    # Strengthen T4 so it is no longer weak; a subsequent misprediction moves
    # only T4 and leaves T3 unchanged.
    await _train(dut, after, 0, taken=True, mispredicted=False)
    strong_top = await _lookup_word(dut, PC_A, hist)
    t3_ctr_before = _peek_ctr(dut, 3, 0, int(strong_top["index3"]))
    await _train(dut, strong_top, 0, taken=False, mispredicted=True)
    assert _peek_ctr(dut, 4, 0, int(strong_top["index4"])) == 4
    assert _peek_ctr(dut, 3, 0, int(strong_top["index3"])) == t3_ctr_before


@cocotb.test()
async def test_counters_saturate_in_both_directions(dut: Any) -> None:
    """Three-bit counters saturate; leaving saturation takes four updates."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    entry = await _lookup_word(dut, PC_A, hist)
    for _ in range(6):
        await _train(dut, entry, 0, taken=True, mispredicted=False)

    # 7 needs four not-taken outcomes to predict not-taken. Keep alt_taken
    # aligned with entry["taken"] during the downward sweep so usefulness stays
    # non-zero (isolating 3-bit counter saturation from weak-u0 use_alt_on_na).
    for step in range(4):
        await _train(dut, entry, 0, taken=False, mispredicted=False, alt_taken=True)
        result = await _lookup_word(dut, PC_A, hist)
        assert result["taken"] == (step < 3), step

    for _ in range(6):
        await _train(dut, entry, 0, taken=False, mispredicted=False, alt_taken=True)
    for step in range(4):
        await _train(dut, entry, 0, taken=True, mispredicted=False, alt_taken=False)
        result = await _lookup_word(dut, PC_A, hist)
        assert result["taken"] == (step == 3), step


@cocotb.test()
async def test_banks_follow_word_parity(dut: Any) -> None:
    """Bank b holds the window word whose PC[2] is b, and banks train separately."""
    await _setup_test(dut)

    odd_pc = PC_B
    even_pc = odd_pc + 4
    assert _word(odd_pc) & 1 and not _word(even_pc) & 1

    # A lookup at the odd word reads it in bank 1 and the next word in bank 0.
    hist = _fresh_hist(dut, odd_pc)
    banks = await _lookup(dut, odd_pc, hist)
    await _train(dut, banks[0], 0, taken=True, mispredicted=True)

    # The next word's own lookup finds the entries in bank 0 ...
    hit = await _lookup_word(dut, even_pc, hist)
    assert hit["hit1"] and hit["hit2"] and not hit["hit3"] and hit["taken"]
    # ... and allocating the same keys in bank 1 leaves bank 0 alone.
    await _train(dut, banks[0], 1, taken=False, mispredicted=True)
    hit_again = await _lookup_word(dut, even_pc, hist)
    assert hit_again["hit1"] and hit_again["hit2"] and hit_again["taken"]
    assert not hit_again["hit3"] and not hit_again["hit4"]


@cocotb.test()
async def test_provider_replaced_since_lookup_is_not_updated(dut: Any) -> None:
    """A provider entry whose tag changed after the lookup keeps its value."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    owner = await _lookup_word(dut, PC_A, hist)
    assert owner["hit1"] and owner["hit2"]

    # A saved lookup naming the same T2 provider with another branch's tag
    # updates neither T2 nor alternate T1.
    stranger = dict(owner)
    stranger["tag2"] = owner["tag2"] ^ 1
    for _ in range(2):
        await _train(dut, stranger, 0, taken=False, mispredicted=False)

    result = await _lookup_word(dut, PC_A, hist)
    assert result["hit1"] and result["hit2"]
    assert result["taken"] and result["alt_tagged_taken"]


def _poke(
    dut: Any, table: int, bank: int, index: int, *, tag: int, ctr: int, useful: int
) -> None:
    """Write one entry into both read copies: {valid, tag, ctr[2:0], useful[1:0]}."""
    storage = dut.gen_bank[bank].gen_table[table - 1]
    value = (1 << (TAGE_TAG_BITS + 5)) | (tag << 5) | (ctr << 2) | useful
    for copy in (storage.u_lookup_copy, storage.u_train_copy):
        copy.ram[index].value = value


def _peek_useful(dut: Any, table: int, bank: int, index: int) -> int:
    return (
        int(dut.gen_bank[bank].gen_table[table - 1].u_lookup_copy.ram[index].value) & 3
    )


def _peek_ctr(dut: Any, table: int, bank: int, index: int) -> int:
    return (
        int(dut.gen_bank[bank].gen_table[table - 1].u_lookup_copy.ram[index].value) >> 2
    ) & 7


@cocotb.test()
async def test_useful_entries_block_allocation_until_they_count_down(dut: Any) -> None:
    """Useful candidates are not replaced; each blocked allocation counts them down."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)

    # Another branch owns every table's entry, with usefulness 2 in T1 and 1 above.
    for n in range(1, TAGE_TABLES + 1):
        _poke(
            dut,
            n,
            0,
            keys[f"index{n}"],
            tag=keys[f"tag{n}"] ^ 1,
            ctr=4,
            useful=2 if n == 1 else 1,
        )
    cold = await _lookup_word(dut, PC_A, hist)
    assert not any(cold[f"hit{n}"] for n in range(1, TAGE_TABLES + 1))

    # The first misprediction finds no free candidate: every usefulness counts down.
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    assert [_peek_useful(dut, n, 0, keys[f"index{n}"]) for n in range(1, 5)] == [
        1,
        0,
        0,
        0,
    ]
    assert not (await _lookup_word(dut, PC_A, hist))["hit1"]

    # The next allocates in T2 and T3, the two shortest tables no longer useful;
    # T1 keeps its useful entry and T4 stays unallocated.
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    after = await _lookup_word(dut, PC_A, hist)
    assert not after["hit1"] and after["hit2"] and after["hit3"] and not after["hit4"]
    assert after["taken"]
    assert _peek_useful(dut, 1, 0, keys["index1"]) == 1


@cocotb.test()
async def test_dual_allocation_skips_useful_and_caps_at_alloc_max(dut: Any) -> None:
    """Allocation skips useful tables, caps at ALLOC_MAX, and only decays on zero allocs."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)

    # T2 is useful and owned by another branch; T1, T3, T4 are free.
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"] ^ 1, ctr=4, useful=2)
    cold = await _lookup_word(dut, PC_A, hist)
    assert not any(cold[f"hit{n}"] for n in TABLES)

    # Mispredict allocates T1 and T3 (skipping useful T2, leaving T4 free),
    # and does NOT decrement T2's usefulness because allocation succeeded.
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    after = await _lookup_word(dut, PC_A, hist)
    assert after["hit1"] and not after["hit2"] and after["hit3"] and not after["hit4"]
    assert after["taken"] and after["alt_tagged"] and after["alt_tagged_taken"]
    assert _peek_useful(dut, 2, 0, keys["index2"]) == 2

    # When only one candidate is free (T4), only T4 allocates and useful T1..T3 stay intact.
    hist2 = _fresh_hist(dut, PC_B)
    keys2 = _expected_keys(_word(PC_B), hist2)
    for n in (1, 2, 3):
        _poke(dut, n, 1, keys2[f"index{n}"], tag=keys2[f"tag{n}"] ^ 1, ctr=4, useful=1)
    cold2 = await _lookup_word(dut, PC_B, hist2)
    await _train(dut, cold2, 1, taken=False, mispredicted=True)
    after2 = await _lookup_word(dut, PC_B, hist2)
    assert not after2["hit1"] and not after2["hit2"] and not after2["hit3"]
    assert after2["hit4"] and not after2["taken"]
    assert [_peek_useful(dut, n, 1, keys2[f"index{n}"]) for n in (1, 2, 3)] == [1, 1, 1]


@cocotb.test()
async def test_weak_unuseful_provider_updates_owned_alt_counter_only(dut: Any) -> None:
    """Weak u=0 provider steps owned alternate counter without changing its usefulness."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)

    # Plant T1 (ctr=4, u=2), T2 (ctr=4, u=2), T3 (ctr=4, u=0). T3 provides, T2 is alt.
    _poke(dut, 1, 0, keys["index1"], tag=keys["tag1"], ctr=4, useful=2)
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=4, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=4, useful=0)
    saved = await _lookup_word(dut, PC_A, hist)
    assert saved["hit1"] and saved["hit2"] and saved["hit3"] and not saved["hit4"]

    # Weak u=0 provider T3 updates T3 and alternate T2 (not T1), keeping T2.useful=2.
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=True)
    assert _peek_ctr(dut, 3, 0, keys["index3"]) == 3
    assert _peek_ctr(dut, 2, 0, keys["index2"]) == 3
    assert _peek_useful(dut, 2, 0, keys["index2"]) == 2
    assert _peek_ctr(dut, 1, 0, keys["index1"]) == 4

    # If provider T3 has u>0 (even with weak ctr=3), alternate T2 is untouched.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=3, useful=1)
    await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    assert _peek_ctr(dut, 3, 0, keys["index3"]) == 4
    assert _peek_ctr(dut, 2, 0, keys["index2"]) == 3

    # If provider T3 has strong ctr=5 (even with u=0), alternate T2 is untouched.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=5, useful=0)
    await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    assert _peek_ctr(dut, 3, 0, keys["index3"]) == 6
    assert _peek_ctr(dut, 2, 0, keys["index2"]) == 3

    # If alternate T2 was evicted (tag mismatch), weak u=0 provider T3 does not corrupt T2.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=4, useful=0)
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"] ^ 1, ctr=6, useful=1)
    await _train(dut, saved, 0, taken=False, mispredicted=False, alt_taken=True)
    assert _peek_ctr(dut, 3, 0, keys["index3"]) == 3
    assert _peek_ctr(dut, 2, 0, keys["index2"]) == 6
    assert _peek_useful(dut, 2, 0, keys["index2"]) == 1


@cocotb.test()
async def test_usefulness_counts_two_bits(dut: Any) -> None:
    """A provider right where the alternate was wrong counts usefulness up to 3."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    entry = await _lookup_word(dut, PC_A, hist)
    assert entry["hit1"] and entry["hit2"]
    for expected in (1, 2, 3, 3):
        await _train(dut, entry, 0, taken=True, mispredicted=False, alt_taken=False)
        assert _peek_useful(dut, 2, 0, keys["index2"]) == expected
        assert _peek_useful(dut, 1, 0, keys["index1"]) == 0
    # Wrong where the alternate was right: one step down.
    await _train(dut, entry, 0, taken=False, mispredicted=True, alt_taken=False)
    assert _peek_useful(dut, 2, 0, keys["index2"]) == 2


@cocotb.test()
async def test_lookup_in_the_write_cycle_reads_the_old_entry(dut: Any) -> None:
    """A training writes the cycle after its request; a lookup then sees the old entry."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    _drive_train(dut, cold, 0, taken=True, mispredicted=True)
    await _cycle(dut)  # read stage
    dut.i_train_valid.value = 0
    dut.i_lookup_word.value = _word(PC_A)
    dut.i_lookup_hist.value = hist
    dut.i_lookup_capture.value = 1
    await _cycle(dut)  # write stage, with a lookup captured
    dut.i_lookup_capture.value = 0
    await _settle()
    assert not _bank(dut, 0)["hit1"]

    after = await _lookup_word(dut, PC_A, hist)
    assert after["hit1"]


@cocotb.test()
async def test_back_to_back_trainings_of_one_entry_see_each_other(dut: Any) -> None:
    """A read of the entry being written takes the written value."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    # The first allocates T1 and T2 weakly taken; the second, the next cycle,
    # finds the new T2 provider and T1 alternate and strengthens both via forwarding.
    _drive_train(dut, cold, 0, taken=True, mispredicted=True)
    await _cycle(dut)
    _drive_train(dut, {**cold, "hit1": 1, "hit2": 1}, 0, taken=True, mispredicted=False)
    await _cycle(dut)
    dut.i_train_valid.value = 0
    await _cycle(dut)

    # From 5, one not-taken outcome leaves the prediction taken.
    entry = await _lookup_word(dut, PC_A, hist)
    assert entry["hit1"] and entry["hit2"] and entry["taken"]
    await _train(dut, entry, 0, taken=False, mispredicted=False)
    after = await _lookup_word(dut, PC_A, hist)
    assert after["hit1"] and after["hit2"] and after["taken"]


def _entry(*, valid: bool, tag: int, ctr: int, useful: int) -> int:
    """Pack a table entry: valid, tag, 3-bit counter, 2-bit usefulness (most significant first)."""
    return (int(valid) << (TAGE_TAG_BITS + 5)) | (tag << 5) | (ctr << 2) | (useful & 3)


def _copies(dut: Any, table: int, bank: int, index: int) -> tuple[int, int]:
    """Return one entry's lookup-copy and training-copy values."""
    storage = dut.gen_bank[bank].gen_table[table - 1]
    return (
        int(storage.u_lookup_copy.ram[index].value),
        int(storage.u_train_copy.ram[index].value),
    )


@cocotb.test()
async def test_lookup_only_t2_entry_is_replaced_by_its_first_training(dut: Any) -> None:
    """A lookup-only higher entry stops providing after its first training.

    The copies power up with independent contents. Here the lookup copy alone
    holds a not-taken T4 entry matching the branch, which overrides the
    branch's taken T1/T2 entries. Training writes the training copy's entry
    back, so one misprediction later T2 provides and the copies agree.
    """
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    await _train(dut, cold, 0, taken=True, mispredicted=True)
    t12 = await _lookup_word(dut, PC_A, hist)
    assert t12["hit1"] and t12["hit2"] and t12["taken"] and not t12["hit4"]

    index4 = int(t12["index4"])
    dut.gen_bank[0].gen_table[3].u_lookup_copy.ram[index4].value = _entry(
        valid=True, tag=int(t12["tag4"]), ctr=CTR_WEAK_NOT_TAKEN - 1, useful=0
    )
    planted = await _lookup_word(dut, PC_A, hist)
    assert planted["hit1"] and planted["hit2"] and planted["hit4"]
    assert not planted["taken"]
    assert planted["alt_tagged_taken"]

    await _train(dut, planted, 0, taken=True, mispredicted=True)
    lookup_row, train_row = _copies(dut, 4, 0, index4)
    assert lookup_row == train_row
    after = await _lookup_word(dut, PC_A, hist)
    assert after["hit1"] and after["hit2"] and not after["hit4"] and after["taken"]


@cocotb.test()
async def test_lookup_only_t1_entry_is_replaced_and_t2_allocated(dut: Any) -> None:
    """A T1 entry that only the lookup copy holds is replaced by its training.

    The misprediction it causes allocates T2 and T3 in the same training, so
    the next lookup predicts the outcome, and the T1 copies agree.
    """
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)

    cold = await _lookup_word(dut, PC_A, hist)
    index1 = int(cold["index1"])
    dut.gen_bank[0].gen_table[0].u_lookup_copy.ram[index1].value = _entry(
        valid=True, tag=int(cold["tag1"]), ctr=CTR_WEAK_NOT_TAKEN, useful=0
    )
    planted = await _lookup_word(dut, PC_A, hist)
    assert planted["hit1"] and not planted["hit2"] and not planted["taken"]

    await _train(dut, planted, 0, taken=True, mispredicted=True)
    lookup_row, train_row = _copies(dut, 1, 0, index1)
    assert lookup_row == train_row
    after = await _lookup_word(dut, PC_A, hist)
    assert not after["hit1"] and after["hit2"] and after["hit3"] and after["taken"]


def _start_lookup(dut: Any, pc: int) -> Lookup:
    """Return the registered lookup of the start at pc, as fetch saves it."""
    bank = _word(pc) & 1
    saved = _bank(dut, bank)
    if pc & 2:
        upper = dut.o_bank1_upper if bank else dut.o_bank0_upper
        saved.update(unpack_struct(TAGE_MATCH_FIELDS, int(upper.value)))
        for n in TABLES:
            saved[f"tag{n}"] ^= int(dut.HALFWORD_KEY.value)
    return saved


def _scalar_model(dut: Any) -> ScalarTage:
    """Return a scalar predictor with this build's parameters and power-up tables."""
    return ScalarTage(
        bool(int(dut.HALFWORD_KEY.value)),
        predictor_row_reader(dut),
        alloc_max=int(dut.ALLOC_MAX.value),
        update_alt_on_weak=bool(int(dut.UPDATE_ALT_ON_WEAK.value)),
        use_alt_on_na=bool(int(dut.USE_ALT_ON_NA.value)),
        read_use_alt=predictor_use_alt_reader(dut),
        loop_pred_en=bool(int(dut.LOOP_PRED_EN.value)),
        read_loop_row=predictor_loop_reader(dut),
    )


def _peek_loop_ways(dut: Any, bank: int, lset: int) -> tuple[LoopEntry, LoopEntry]:
    """Return both ways of one loop_predictor set."""
    raw = predictor_loop_reader(dut)(bank, lset)
    return (
        LoopEntry.unpack(raw & LOOP_ENTRY_MASK),
        LoopEntry.unpack((raw >> LOOP_ENTRY_BITS) & LOOP_ENTRY_MASK),
    )


def _poke_loop_ways(
    dut: Any, bank: int, lset: int, w0: LoopEntry, w1: LoopEntry
) -> None:
    """Write both ways of one loop_predictor set directly."""
    dut.gen_loop.u_loop_predictor.gen_bank[bank].set_ram[lset].value = (
        w1.pack() << LOOP_ENTRY_BITS
    ) | w0.pack()


def _peek_use_alt(dut: Any, idx: int) -> int:
    """Return the signed 4-bit use_alt_on_na counter for idx."""
    raw = predictor_use_alt_reader(dut)(idx)
    return raw - (1 << USE_ALT_BITS) if raw >= (1 << (USE_ALT_BITS - 1)) else raw


async def _poke_use_alt_many(dut: Any, updates: Mapping[int, int]) -> None:
    """Atomically set signed 4-bit use_alt_on_na entries in one deposit and verify read-back."""
    mask = (1 << USE_ALT_BITS) - 1
    cur = int(dut.use_alt_on_na_q.value)
    for idx, signed_val in updates.items():
        shift = idx * USE_ALT_BITS
        cur = (cur & ~(mask << shift)) | ((signed_val & mask) << shift)
    dut.use_alt_on_na_q.value = cur
    await Timer(1, unit="ps")
    for idx, signed_val in updates.items():
        assert _peek_use_alt(dut, idx) == signed_val, (idx, signed_val)


@cocotb.test()
async def test_use_alt_on_na_overrides_weak_u0_provider_and_trains_raw_prov(
    dut: Any,
) -> None:
    """Weak u=0 provider uses alt_tagged when counter >= 0, while training raw provider."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    uidx = int(keys["tag1"]) & USE_ALT_IDX_MASK
    await _poke_use_alt_many(dut, {uidx: 0})

    # Plant T2 (alt, strongly taken ctr=6, u=2) and T3 (provider, weak not-taken ctr=3, u=0).
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=6, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)

    overridden = await _lookup_word(dut, PC_A, hist)
    assert overridden["hit2"] and overridden["hit3"] and overridden["alt_tagged"]
    assert overridden["alt_tagged_taken"]
    # Counter == 0 (>= 0): weak u=0 provider T3 (not-taken) is overridden by T2 (taken).
    assert overridden["taken"]

    # Weak taken (ctr=4, u=0) provider T3 is likewise overridden by not-taken T2 (ctr=1).
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=1, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_TAKEN, useful=0)
    overridden_nt = await _lookup_word(dut, PC_A, hist)
    assert overridden_nt["alt_tagged"] and not overridden_nt["alt_tagged_taken"]
    assert not overridden_nt["taken"]

    # Restore strongly taken T2 and check non-weak (ctr=2, u=0) provider T3 is NOT overridden.
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=6, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=2, useful=0)
    strong = await _lookup_word(dut, PC_A, hist)
    assert not strong["taken"]

    # Useful provider (ctr=3, u=1) is NOT overridden even with counter >= 0.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=1)
    useful_prov = await _lookup_word(dut, PC_A, hist)
    assert not useful_prov["taken"]

    # Restore weak u=0 provider (ctr=3, u=0), get overridden lookup (taken=True == alt_taken),
    # and train with outcome=False (raw provider T3 WAS right, alt T2 was wrong).
    # Reconstructed raw_prov_taken must increment T3.useful (0 -> 1), decrement T3.ctr (3 -> 2),
    # and decrement use_alt_on_na (0 -> -1).
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    saved = await _lookup_word(dut, PC_A, hist)
    assert saved["taken"] and saved["alt_tagged_taken"]
    await _train(dut, saved, 0, taken=False, mispredicted=False, alt_taken=True)
    assert _peek_ctr(dut, 3, 0, keys["index3"]) == 2
    assert _peek_useful(dut, 3, 0, keys["index3"]) == 1
    assert _peek_use_alt(dut, uidx) == -1

    # With counter == -1 (< 0), a weak u=0 provider is NO LONGER overridden.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    no_override = await _lookup_word(dut, PC_A, hist)
    assert no_override["hit2"] and no_override["hit3"] and not no_override["hit4"]
    assert not no_override["taken"]
    assert no_override["alt_tagged_taken"]


@cocotb.test()
async def test_use_alt_on_na_saturation_bounds_and_halfword_indexing(dut: Any) -> None:
    """use_alt_on_na saturates at [+7, -8] and indexes upper halfwords by tag0[0]^1."""
    await _setup_test(dut)
    halfword_key = bool(int(dut.HALFWORD_KEY.value))
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    uidx_lo = int(keys["tag1"]) & USE_ALT_IDX_MASK
    uidx_hi = uidx_lo ^ int(halfword_key)
    # Deliberately preload a negative (-8) lower counter before resetting the
    # pair in one packed deposit so the test is independent of random startup.
    await _poke_use_alt_many(dut, {uidx_lo: -8})
    await _poke_use_alt_many(dut, {uidx_lo: 0, uidx_hi: 0})

    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=6, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    saved = await _lookup_word(dut, PC_A, hist)

    # Ten alt-right trainings saturate at +7 (never wrap to -8).
    for _ in range(10):
        _poke(
            dut,
            3,
            0,
            keys["index3"],
            tag=keys["tag3"],
            ctr=CTR_WEAK_NOT_TAKEN,
            useful=0,
        )
        await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=True)
    assert _peek_use_alt(dut, uidx_lo) == 7
    if halfword_key:
        assert _peek_use_alt(dut, uidx_hi) == 0

    # Eight provider-right trainings move +7 -> -1 (disabling override on step 8).
    for step in range(8):
        _poke(
            dut,
            3,
            0,
            keys["index3"],
            tag=keys["tag3"],
            ctr=CTR_WEAK_NOT_TAKEN,
            useful=0,
        )
        await _train(dut, saved, 0, taken=False, mispredicted=False, alt_taken=True)
        assert _peek_use_alt(dut, uidx_lo) == 6 - step
    assert _peek_use_alt(dut, uidx_lo) == -1

    # Ten more provider-right trainings saturate at -8 (never wrap to +7).
    for _ in range(10):
        _poke(
            dut,
            3,
            0,
            keys["index3"],
            tag=keys["tag3"],
            ctr=CTR_WEAK_NOT_TAKEN,
            useful=0,
        )
        await _train(dut, saved, 0, taken=False, mispredicted=False, alt_taken=True)
    assert _peek_use_alt(dut, uidx_lo) == -8

    # Eight alt-right trainings move -8 -> 0 (re-enabling override).
    for _ in range(8):
        _poke(
            dut,
            3,
            0,
            keys["index3"],
            tag=keys["tag3"],
            ctr=CTR_WEAK_NOT_TAKEN,
            useful=0,
        )
        await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=True)
    assert _peek_use_alt(dut, uidx_lo) == 0
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    re_enabled = await _lookup_word(dut, PC_A, hist)
    assert re_enabled["hit2"] and re_enabled["hit3"] and not re_enabled["hit4"]
    assert re_enabled["taken"]

    # Check upper halfword uses uidx_hi independently when HALFWORD_KEY=1.
    if halfword_key:
        await _poke_use_alt_many(dut, {uidx_lo: -5, uidx_hi: 3})
        _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"] ^ 1, ctr=6, useful=2)
        _poke(
            dut,
            3,
            0,
            keys["index3"],
            tag=keys["tag3"] ^ 1,
            ctr=CTR_WEAK_NOT_TAKEN,
            useful=0,
        )
        await _lookup(dut, PC_A, hist)
        upper = _start_lookup(dut, PC_A + 2)
        assert upper["hit2"] and upper["hit3"] and not upper["hit4"]
        assert upper["taken"] and upper["alt_tagged"] and upper["alt_tagged_taken"]

        # Flip the signs: positive lower counter must not override upper when uidx_hi < 0.
        await _poke_use_alt_many(dut, {uidx_lo: 3, uidx_hi: -5})
        await _lookup(dut, PC_A, hist)
        upper_no_override = _start_lookup(dut, PC_A + 2)
        assert (
            upper_no_override["hit2"]
            and upper_no_override["hit3"]
            and not upper_no_override["hit4"]
        )
        assert not upper_no_override["taken"] and upper_no_override["alt_tagged_taken"]


@cocotb.test()
async def test_use_alt_on_na_capture_low_holds_override_decision(dut: Any) -> None:
    """Holding i_lookup_capture low freezes the override decision across trainings."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    uidx = int(keys["tag1"]) & USE_ALT_IDX_MASK
    await _poke_use_alt_many(dut, {uidx: 0})

    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=6, useful=2)
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    held = await _lookup_word(dut, PC_A, hist)
    assert held["hit2"] and held["hit3"] and not held["hit4"]
    assert held["taken"] and held["alt_tagged_taken"]

    # While capture is low, train counter 0 -> -1 (without allocating T4) and
    # confirm the held output stays overridden to taken.
    await _train(dut, held, 0, taken=False, mispredicted=False, alt_taken=True)
    assert _peek_use_alt(dut, uidx) == -1
    assert _bank(dut, 0) == held

    # Capturing a fresh lookup with weak u=0 provider now observes counter == -1.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=CTR_WEAK_NOT_TAKEN, useful=0)
    fresh = await _lookup_word(dut, PC_A, hist)
    assert fresh["hit2"] and fresh["hit3"] and not fresh["hit4"]
    assert not fresh["taken"] and fresh["alt_tagged_taken"]


@cocotb.test()
async def test_loop_predictor_learns_fixed_trip_overrides_and_trains_raw_prov(
    dut: Any,
) -> None:
    """Loop predictor learns a fixed trip count, overrides exit/body, and preserves TAGE raw_prov."""
    await _setup_test(dut)
    assert int(dut.LOOP_PRED_EN.value) == 1
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    lset = loop_extract_set(int(keys["index1"]), int(keys["tag1"]))
    ltag = loop_extract_tag(int(keys["index1"]), int(keys["tag1"]))

    # Plant strong taken TAGE top provider T4 (ctr=6, u=1) and not-taken alt T2 (ctr=1, u=2).
    _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"], ctr=1, useful=2)
    _poke(dut, 4, 0, keys["index4"], tag=keys["tag4"], ctr=6, useful=1)
    saved = await _lookup_word(dut, PC_A, hist)
    assert saved["hit2"] and saved["hit4"] and saved["taken"]

    # First TAGE-missed exit (taken=False) allocates loop entry with dir=1, cur=0, conf=0.
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.valid == 1 and w0.tag == ltag and w0.direction == 1
    assert w0.trip == 0 and w0.cur == 0 and w0.conf == 0 and w0.ov_en == 0

    # Complete trip=5 (5 taken body iterations + 1 TAGE-missed exit) -> trip=5, conf=1.
    for _ in range(5):
        await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert (
        w0.trip == 5
        and w0.cur == 0
        and w0.conf == 1
        and w0.ready == 0
        and w0.ov_en == 0
    )

    # Second matching TAGE-missed exit -> conf=2, ready=1, safe-body ov_en=1 at cur=0.
    for _ in range(5):
        await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert (
        w0.trip == 5
        and w0.cur == 0
        and w0.conf == 2
        and w0.ready == 1
        and w0.ov_en == 1
    )
    assert w0.pred_taken == 1

    # Walk cur=0..5 and verify safe-body override (cur 0..3), BODY_MARGIN=1 gap (cur=4),
    # and exit override (cur=5 predicts taken=False against strongly-taken TAGE ctr=7!).
    for cur_idx in range(4):
        _poke(dut, 4, 0, keys["index4"], tag=keys["tag4"], ctr=1, useful=1)
        lk = await _lookup_word(dut, PC_A, hist)
        assert lk["taken"], f"safe-body override expected at cur={cur_idx}"
        await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)

    # At cur=4 (trip - BODY_MARGIN == 4), ov_en=0 so TAGE's not-taken prediction stands.
    _poke(dut, 4, 0, keys["index4"], tag=keys["tag4"], ctr=1, useful=1)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.cur == 4 and w0.ov_en == 0
    lk_margin = await _lookup_word(dut, PC_A, hist)
    assert not lk_margin["taken"]

    # Advance to cur=5 (exit): restore strongly taken TAGE T4 (ctr=7, u=1), check override -> False.
    await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    _poke(dut, 4, 0, keys["index4"], tag=keys["tag4"], ctr=7, useful=1)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.cur == 5 and w0.ov_en == 1 and w0.pred_taken == 0
    lk_exit = await _lookup_word(dut, PC_A, hist)
    assert lk_exit["hit4"] and not lk_exit["taken"]

    # Train exit with lk_exit (taken=False == alt_taken=False), actual outcome=False, mp=False.
    # Reconstructed raw_prov_taken=True (from T4 ctr=7) != alt_taken=False and != outcome=False,
    # so T4.useful MUST decrement (1 -> 0) and loop conf increments (2 -> 3)!
    await _train(dut, lk_exit, 0, taken=False, mispredicted=False, alt_taken=False)
    assert _peek_useful(dut, 4, 0, keys["index4"]) == 0
    assert _peek_ctr(dut, 4, 0, keys["index4"]) == 6
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.conf == 3 and w0.cur == 0


@cocotb.test()
async def test_loop_predictor_dir_flip_exceeded_trip_self_heal_and_age_evict(
    dut: Any,
) -> None:
    """Verify iter-0 direction flip, exceeded-trip reset, self-healing, and 2-way age eviction."""
    await _setup_test(dut)
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    lset = loop_extract_set(int(keys["index1"]), int(keys["tag1"]))
    ltag = loop_extract_tag(int(keys["index1"]), int(keys["tag1"]))
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=6, useful=2)
    saved = await _lookup_word(dut, PC_A, hist)

    # 1. Cold taken mispredict seeds dir=0; next taken at cur=0 flips dir -> 1, cur -> 1.
    await _train(dut, saved, 0, taken=True, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.valid == 1 and w0.direction == 0 and w0.cur == 0
    await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.direction == 1 and w0.cur == 1

    # 2. A correctly predicted body iteration beyond the learned trip clears both fields.
    ready_entry = LoopEntry(
        valid=1,
        ready=1,
        ov_en=1,
        pred_taken=0,
        body_ok=1,
        tag=ltag,
        trip=6,
        cur=6,
        conf=4,
        age=3,
        direction=1,
    )
    empty = LoopEntry(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    _poke_loop_ways(dut, 0, lset, ready_entry, empty)
    await _train(dut, saved, 0, taken=True, mispredicted=False, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.conf == 0 and w0.trip == 0 and w0.cur == 7 and w0.ov_en == 0

    # 3. A false exit takes priority on the same overrun. The retained
    # trip cannot override a prediction. One more body clears it.
    _poke_loop_ways(dut, 0, lset, ready_entry, empty)
    await _train(dut, saved, 0, taken=True, mispredicted=True)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert (w0.cur, w0.trip, w0.conf, w0.age) == (7, 6, 0, 2)
    assert not w0.ready and not w0.ov_en
    await _train(dut, saved, 0, taken=True, mispredicted=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert (w0.cur, w0.trip, w0.conf, w0.age) == (8, 0, 0, 1)
    assert not w0.ready and not w0.ov_en

    # A false exit before the expected trip also resets confidence.
    _poke_loop_ways(dut, 0, lset, ready_entry._replace(cur=2), empty)
    await _train(dut, saved, 0, taken=True, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.conf == 0 and w0.ready == 0 and w0.ov_en == 0

    # 4. Lagged exit mispredict (ready && cur==trip && taken!=dir && mispredicted)
    # clears body_ok=0 and backs off conf by 2.
    _poke_loop_ways(dut, 0, lset, ready_entry, empty)
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, 0, lset)
    assert w0.body_ok == 0 and w0.conf == 2 and w0.cur == 0 and w0.ov_en == 0

    # 5. Age-based 2-way eviction: both ways occupied with age=2 -> 2 misses age down,
    # 3rd miss evicts way 0 (age==0).
    other_a = ready_entry._replace(tag=ltag ^ 0x10, age=2)
    other_b = ready_entry._replace(tag=ltag ^ 0x20, age=2)
    _poke_loop_ways(dut, 0, lset, other_a, other_b)
    for expected_age in (1, 0):
        await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
        w0, w1 = _peek_loop_ways(dut, 0, lset)
        assert w0.tag == (ltag ^ 0x10) and w0.age == expected_age
        assert w1.tag == (ltag ^ 0x20) and w1.age == expected_age
    await _train(dut, saved, 0, taken=False, mispredicted=True, alt_taken=False)
    w0, w1 = _peek_loop_ways(dut, 0, lset)
    assert w0.tag == ltag and w0.age == 3 and w1.tag == (ltag ^ 0x20)


@cocotb.test()
async def test_loop_predictor_halfword_isolation_and_capture_low_hold(
    dut: Any,
) -> None:
    """Halfwords share a set with independent tag[0] under HALFWORD_KEY=1; capture=0 holds."""
    await _setup_test(dut)
    halfword_key = bool(int(dut.HALFWORD_KEY.value))
    hist = _fresh_hist(dut, PC_A)
    keys = _expected_keys(_word(PC_A), hist)
    lset = loop_extract_set(int(keys["index1"]), int(keys["tag1"]))
    ltag_lo = loop_extract_tag(int(keys["index1"]), int(keys["tag1"]))
    ltag_hi = ltag_lo ^ 1

    # Plant taken TAGE entries for lower and (if HALFWORD_KEY) upper halfwords.
    _poke(dut, 3, 0, keys["index3"], tag=keys["tag3"], ctr=6, useful=2)
    if halfword_key:
        _poke(dut, 2, 0, keys["index2"], tag=keys["tag2"] ^ 1, ctr=1, useful=2)

    # Lower halfword ready exit -> predicts not-taken; upper halfword ready exit -> taken.
    e_lo = LoopEntry(
        valid=1,
        ready=1,
        ov_en=1,
        pred_taken=0,
        body_ok=1,
        tag=ltag_lo,
        trip=5,
        cur=5,
        conf=3,
        age=3,
        direction=1,
    )
    e_hi = LoopEntry(
        valid=1,
        ready=1,
        ov_en=1,
        pred_taken=1,
        body_ok=1,
        tag=ltag_hi,
        trip=5,
        cur=5,
        conf=3,
        age=3,
        direction=0,
    )
    _poke_loop_ways(dut, 0, lset, e_lo, e_hi)

    await _lookup(dut, PC_A, hist)
    lo = _start_lookup(dut, PC_A)
    hi = _start_lookup(dut, PC_A + 2)
    assert not lo["taken"]
    if halfword_key:
        assert hi["taken"]
    else:
        assert hi["taken"] == lo["taken"]

    # Hold i_lookup_capture low and train lower exit so loop entry clears ov_en (cur=0, body_ok=0).
    # Held lookup outputs must remain frozen until the next capture.
    _poke_loop_ways(dut, 0, lset, e_lo._replace(body_ok=0), e_hi)
    await _train(dut, lo, 0, taken=False, mispredicted=False, alt_taken=False)
    assert _start_lookup(dut, PC_A)["taken"] == lo["taken"]

    # Capturing a fresh lookup now sees ov_en=0 -> TAGE's taken prediction (ctr=5) stands.
    fresh_lo = await _lookup_word(dut, PC_A, hist)
    assert fresh_lo["taken"]


@cocotb.test()
async def test_loop_predictor_delayed_train_after_conf_clear_and_eviction(
    dut: Any,
) -> None:
    """Owned-counter reconstruction preserves TAGE usefulness after loop conf clear or eviction."""
    await _setup_test(dut)
    pc = 0x140
    hist = 0x3F
    bank = _word(pc) & 1
    assert bank == 0
    keys = _expected_keys(_word(pc), hist)
    lset = loop_extract_set(int(keys["index1"]), int(keys["tag1"]))
    ltag = loop_extract_tag(int(keys["index1"]), int(keys["tag1"]))
    assert keys["index1"] == 0x017 and keys["tag1"] == 0x011
    assert lset == 4 and ltag == 0x002

    # Clear all 4 TAGE tables for (0x140, 0x3F) so T1 is the sole tagged provider
    # (no tagged alternate), and seed T1 with ctr=7, useful=1.
    for table in TABLES:
        storage = dut.gen_bank[bank].gen_table[table - 1]
        idx = int(keys[f"index{table}"])
        for copy in (storage.u_lookup_copy, storage.u_train_copy):
            copy.ram[idx].value = 0
    _poke(dut, 1, bank, int(keys["index1"]), tag=int(keys["tag1"]), ctr=7, useful=1)

    empty = LoopEntry(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    ready_exit = LoopEntry(
        valid=1,
        ready=1,
        ov_en=1,
        pred_taken=0,
        body_ok=1,
        tag=ltag,
        trip=8,
        cur=8,
        conf=2,
        age=3,
        direction=1,
    )
    _poke_loop_ways(dut, bank, lset, ready_exit, empty)

    # 1. Delayed training after an older mispredicted commit clears loop confidence:
    # both older and younger fetches receive the loop override (saved taken=False, alt_tagged=False).
    lk_older = await _lookup_word(dut, pc, hist)
    lk_younger = await _lookup_word(dut, pc, hist)
    for lk in (lk_older, lk_younger):
        assert lk["hit1"] and not lk["hit2"] and not lk["hit3"] and not lk["hit4"]
        assert not lk["alt_tagged"] and not lk["taken"]

    # Older occurrence resolves taken (mispredicted): clears loop conf -> 0 and
    # increments T1 usefulness 1 -> 2 (owned ctr=7 == taken != alt_taken=False).
    await _train(dut, lk_older, bank, taken=True, mispredicted=True, alt_taken=False)
    w0, _ = _peek_loop_ways(dut, bank, lset)
    assert w0.conf == 0 and w0.ov_en == 0
    assert _peek_ctr(dut, 1, bank, int(keys["index1"])) == 7
    assert _peek_useful(dut, 1, bank, int(keys["index1"])) == 2

    # Younger occurrence commits correct not-taken (saved=False, alt_taken=False, no tagged alt).
    # Even though loop conf is now 0, owned-counter reconstruction sees T1 ctr=7 (taken) != alt=0
    # and != actual=0, so T1 MUST decrement useful 2 -> 1 and ctr 7 -> 6.
    await _train(
        dut, lk_younger, bank, taken=False, mispredicted=False, alt_taken=False
    )
    assert _peek_useful(dut, 1, bank, int(keys["index1"])) == 1
    assert _peek_ctr(dut, 1, bank, int(keys["index1"])) == 6

    # 2. Delayed training after the loop entry is evicted completely before commit:
    # clear T2..T4 (allocated by lk_older's misprediction) so T1 is again the sole provider.
    for table in TABLES:
        storage = dut.gen_bank[bank].gen_table[table - 1]
        idx = int(keys[f"index{table}"])
        for copy in (storage.u_lookup_copy, storage.u_train_copy):
            copy.ram[idx].value = 0
    _poke(dut, 1, bank, int(keys["index1"]), tag=int(keys["tag1"]), ctr=7, useful=2)
    _poke_loop_ways(dut, bank, lset, ready_exit, empty)
    lk_evict = await _lookup_word(dut, pc, hist)
    assert lk_evict["hit1"] and not lk_evict["alt_tagged"] and not lk_evict["taken"]

    other_a = ready_exit._replace(tag=ltag ^ 0x10)
    other_b = ready_exit._replace(tag=ltag ^ 0x20)
    _poke_loop_ways(dut, bank, lset, other_a, other_b)

    await _train(dut, lk_evict, bank, taken=False, mispredicted=False, alt_taken=False)
    assert _peek_useful(dut, 1, bank, int(keys["index1"])) == 1
    assert _peek_ctr(dut, 1, bank, int(keys["index1"])) == 6


def _matches(lookup: Lookup) -> list[int]:
    """Return the matching tables, longest history first."""
    return [n for n in reversed(TABLES) if lookup[f"hit{n}"]]


@cocotb.test()
async def test_opposite_branches_of_one_word(dut: Any) -> None:
    """The halfword key keeps the entries of a word's two branches apart.

    The lower branch is taken and the upper one is not. Without the key, the
    entries the upper branch allocates also provide for the lower one.
    """
    await _setup_test(dut)
    halfword_key = bool(int(dut.HALFWORD_KEY.value))
    hist = _fresh_hist(dut, PC_A)
    lower_pc, upper_pc = PC_A, PC_A + 2

    # The lower branch allocates T1 and T2, and its T2 provider becomes useful.
    await _lookup(dut, PC_A, hist)
    await _train(dut, _start_lookup(dut, lower_pc), 0, taken=True, mispredicted=True)
    await _lookup(dut, PC_A, hist)
    lower = _start_lookup(dut, lower_pc)
    upper = _start_lookup(dut, upper_pc)
    assert _matches(lower) == [2, 1] and lower["taken"]
    assert _matches(upper) == ([] if halfword_key else [2, 1])
    await _train(dut, lower, 0, taken=True, mispredicted=False, alt_taken=False)

    # With HALFWORD_KEY=1, upper allocates T1 and T3 (skipping useful T2);
    # without it, upper shares T2 as provider and allocates T3 and T4.
    await _train(dut, upper, 0, taken=False, mispredicted=True, alt_taken=True)
    await _lookup(dut, PC_A, hist)
    lower = _start_lookup(dut, lower_pc)
    upper = _start_lookup(dut, upper_pc)
    assert _matches(upper) == ([3, 1] if halfword_key else [4, 3, 2, 1])
    assert not upper["taken"]
    assert _matches(lower) == ([2] if halfword_key else [4, 3, 2, 1])
    assert lower["taken"] == halfword_key


@cocotb.test()
async def test_each_start_matches_a_scalar_lookup(dut: Any) -> None:
    """Each start of both words gets the provider and alternate of its own lookup."""
    await _setup_test(dut)
    rng = random.Random(0x7A6E)
    model = _scalar_model(dut)
    selected: Counter[tuple[int, int, int, int]] = Counter()
    opposite = 0

    for _ in range(1500):
        pc = rng.getrandbits(WORD_BITS) << 2
        hist = rng.getrandbits(HIST_BITS)
        for word in (_word(pc), _word(pc + 4)):
            keys = _expected_keys(word, hist)
            for n in TABLES:
                # Either start's tag, or one that differs in some bit.
                flip = rng.choice((0, 1, 1 << rng.randrange(TAGE_TAG_BITS)))
                row = Row(
                    valid=int(rng.random() < 0.9),
                    tag=int(keys[f"tag{n}"]) ^ flip,
                    ctr=rng.randrange(8),
                    useful=rng.randrange(4),
                )
                index = int(keys[f"index{n}"])
                storage = dut.gen_bank[word & 1].gen_table[n - 1]
                for name in ("lookup", "train"):
                    getattr(storage, f"u_{name}_copy").ram[index].value = row.pack()
                    model.rows[name, n, word & 1, index] = row

        await _lookup(dut, pc, hist)
        starts = [pc + offset for offset in (0, 2, 4, 6)]
        lookups = [_start_lookup(dut, start) for start in starts]
        for start, lookup in zip(starts, lookups, strict=True):
            assert lookup == model.lookup(start, hist), (hex(start), hex(hist))
            tables = [*_matches(lookup), 0, 0]
            selected[_word(start) & 1, (start >> 1) & 1, tables[0], tables[1]] += 1
        for lower, upper in (lookups[:2], lookups[2:]):
            both = _matches(lower) and _matches(upper)
            opposite += bool(both and lower["taken"] != upper["taken"])

    # Every provider with every shorter alternate, for each start of each bank.
    for bank in (0, 1):
        for half in (0, 1):
            for provider in range(TAGE_TABLES + 1):
                for alternate in range(max(provider, 1)):
                    case = (bank, half, provider, alternate)
                    assert selected[case], case
    assert bool(opposite) == model.halfword_key


@cocotb.test()
async def test_training_matches_a_scalar_predictor(dut: Any) -> None:
    """Lookups and trainings of all starts follow a scalar predictor's tables.

    Two branches with opposite outcomes in each word, and two words for each
    row, keep allocating, using and taking over entries. Trainings wait like
    committing branches do, so an entry can change owner after its lookup.
    """
    await _setup_test(dut)
    rng = random.Random(0x5CA1)
    model = _scalar_model(dut)
    # The second pair of words reads the rows of the first, with other tags.
    first = _word(PC_A)
    same_row = (1 << 1) | (1 << (1 + TAGE_INDEX_BITS))
    words = [first, first + 1, first ^ same_row, (first + 1) ^ same_row]
    hists = [rng.getrandbits(HIST_BITS) for _ in range(3)]
    waiting: list[tuple[int, Lookup]] = []
    landing: tuple[int, Lookup, dict[int, Row]] | None = None
    allocated: dict[tuple[int, int, int], int] = {}
    seen: Counter[tuple[str, int]] = Counter()

    for _ in range(6000):
        pc = rng.choice(words) << 2
        hist = rng.choice(hists)
        dut.i_lookup_word.value = _word(pc)
        dut.i_lookup_hist.value = hist
        dut.i_lookup_capture.value = 1
        starts = [pc + offset for offset in (0, 2, 4, 6)]
        expected = []
        for start in starts:
            lk = model.lookup(start, hist)
            if model.last_used_alt:
                seen["use_alt override", (start >> 1) & 1] += 1
            expected.append(lk)
        model.land()

        request: tuple[int, Lookup, dict[int, Row]] | None = None
        dut.i_train_valid.value = 0
        if waiting and rng.random() < 0.6:
            start, saved = waiting.pop(0)
            bank = _word(start) & 1
            half = (start >> 1) & 1
            tables = _matches(saved)
            for n in tables[:1]:
                row = model.row("train", n, bank, int(saved[f"index{n}"]))
                if row.valid and row.tag != saved[f"tag{n}"]:
                    seen["lost provider", half] += 1
                    seen["lost to the other start", half] += (
                        row.tag == int(saved[f"tag{n}"]) ^ 1
                    )
            base = bool(start & 4)
            taken = bool((start >> 1) & 1) ^ bool(start & 8) ^ (rng.random() < 0.1)
            predicted = bool(saved["taken"]) if tables else base
            training = {
                "taken": taken,
                "mispredicted": predicted != taken,
                "alt_taken": (
                    bool(saved["alt_tagged_taken"]) if saved["alt_tagged"] else base
                ),
            }
            _drive_train(dut, saved, bank, **training)
            written = model.train(saved, bank, **training)
            request = (bank, saved, written)
            for n in model.allocated_tables:
                entry = (n, bank, int(saved[f"index{n}"]))
                allocated[entry] = start
                seen["allocated after a miss", half] += not tables
            if len(model.allocated_tables) >= 2:
                seen["dual allocation", half] += 1
            if len(tables) > 1 and tables[1] in written:
                seen["weak provider alt update", half] += 1

        await _cycle(dut)
        for start, lookup in zip(starts, expected, strict=True):
            assert _start_lookup(dut, start) == lookup, (hex(start), hex(hist))
            half = (start >> 1) & 1
            for n in _matches(lookup)[:1]:
                entry = (n, _word(start) & 1, int(lookup[f"index{n}"]))
                seen["provided by its own entry", half] += allocated.get(entry) == start
        for lower, upper in (expected[:2], expected[2:]):
            both = _matches(lower) and _matches(upper)
            seen["opposite", 0] += bool(both and lower["taken"] != upper["taken"])
        if landing is not None:
            bank, saved, written = landing
            for n, row in written.items():
                index = int(saved[f"index{n}"])
                assert _copies(dut, n, bank, index) == (row.pack(), row.pack())
        landing = request

        if len(waiting) < 12 and rng.random() < 0.7:
            slot = rng.randrange(4)
            waiting.append((starts[slot], expected[slot]))

    dut.i_train_valid.value = 0
    dut.i_lookup_capture.value = 0
    model.land()
    await _cycle(dut)
    await _cycle(dut)
    read_row = predictor_row_reader(dut)
    for key, row in model.rows.items():
        assert read_row(*key) == row.pack(), key
    if model.loop_pred_en:
        read_loop = predictor_loop_reader(dut)
        for (bank, lset), (w0, w1) in model.loop_sets.items():
            expected_raw = (w1.pack() << LOOP_ENTRY_BITS) | w0.pack()
            assert read_loop(bank, lset) == expected_raw, (bank, lset)

    dut._log.info("scenarios: %s", dict(seen))
    for half in (0, 1):
        for event in (
            "allocated after a miss",
            "dual allocation",
            "weak provider alt update",
            "use_alt override",
            "provided by its own entry",
            "lost provider",
        ):
            assert seen[event, half], (event, half)
        assert bool(seen["lost to the other start", half]) == model.halfword_key
    assert bool(seen["opposite", 0]) == model.halfword_key
