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

"""Unit tests for the backing BTB: training, refresh, lookup positions and reset."""

from typing import Any

import cocotb

from config import MASK_XLEN
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer


CLOCK_PERIOD_NS = 10
ENTRIES = 1024
PC_A = 0x80000100
TARGET_A = 0x80001000
TARGET_B = 0x80002000
# Another 4 GiB region from PC_A.
TARGET_FAR = 0x1_8000_1000


def _ways(dut: Any) -> int:
    """Return the configured way count."""
    return int(dut.WAYS.value)


def _sets(dut: Any) -> int:
    """Return the set count."""
    return ENTRIES // _ways(dut)


def _index(dut: Any, pc: int) -> int:
    """Return the set index of a PC."""
    return (pc >> 2) & (_sets(dut) - 1)


def _same_set_pc(dut: Any, pc: int, k: int) -> int:
    """PC k set blocks above pc: the same set with a different tag."""
    return (pc + k * _sets(dut) * 4) & MASK_XLEN


def _target_bits(dut: Any) -> int:
    """Return the stored target width."""
    return len(dut.o_target) // 2


def _clear_inputs(dut: Any) -> None:
    """Drive every input idle."""
    dut.i_reset.value = 0
    dut.i_redirect.value = 0
    dut.i_lookup_index.value = 0
    dut.i_lookup_pc.value = 0
    dut.i_win_pc.value = 0
    dut.i_packet_pc.value = 0
    dut.i_packet_compressed.value = 0
    dut.i_update.value = 0
    dut.i_update_pc.value = 0
    dut.i_update_target.value = 0
    dut.i_update_compressed.value = 0
    dut.i_update_return.value = 0
    dut.i_refresh.value = 0
    dut.i_refresh_pc.value = 0


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _cycle(dut: Any, count: int = 1) -> None:
    """Advance count clock edges and settle."""
    for _ in range(count):
        await RisingEdge(dut.i_clk)
    await _settle()


async def _reset(dut: Any) -> None:
    """Pulse reset and wait for the sweep to clear every set."""
    dut.i_reset.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_reset.value = 0
    await _cycle(dut, _sets(dut) + 1)


async def _setup(dut: Any) -> None:
    """Start the clock and reset."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    await _reset(dut)


async def _update(
    dut: Any,
    pc: int,
    target: int,
    *,
    compressed: bool = False,
    ret: bool = False,
    settle_cycles: int = 4,
) -> None:
    """Apply one training update, then wait until every array holds it."""
    dut.i_update.value = 1
    dut.i_update_pc.value = pc & MASK_XLEN
    dut.i_update_target.value = target & MASK_XLEN
    dut.i_update_compressed.value = int(compressed)
    dut.i_update_return.value = int(ret)
    await _cycle(dut)
    dut.i_update.value = 0
    dut.i_update_return.value = 0
    await _cycle(dut, settle_cycles)


async def _refresh(dut: Any, pc: int, *, settle_cycles: int = 4) -> None:
    """Refresh the entry at pc, then wait until its set is written."""
    dut.i_refresh.value = 1
    dut.i_refresh_pc.value = pc & MASK_XLEN
    await _cycle(dut)
    dut.i_refresh.value = 0
    await _cycle(dut, settle_cycles)


async def _lookup(
    dut: Any, packet_pc: int, *, compressed: bool = False, index_pc: int | None = None
) -> tuple[list[bool], list[bool], list[int]]:
    """Read the set of index_pc (default packet_pc), then serve packet_pc."""
    dut.i_lookup_index.value = _index(dut, packet_pc if index_pc is None else index_pc)
    await _cycle(dut)
    dut.i_packet_pc.value = packet_pc & MASK_XLEN
    dut.i_packet_compressed.value = int(compressed)
    await _settle()
    hit = int(dut.o_hit.value)
    size = int(dut.o_compressed.value)
    bits = _target_bits(dut)
    raw = int(dut.o_target.value)
    targets = [((raw >> (slot * bits)) & ((1 << bits) - 1)) << 1 for slot in range(2)]
    return (
        [bool(hit & 1), bool(hit & 2)],
        [bool(size & 1), bool(size & 2)],
        targets,
    )


def _returns(dut: Any) -> list[bool]:
    """Return each slot's stored return type for the packet just served."""
    value = int(dut.o_return.value)
    return [bool(value & 1), bool(value & 2)]


def _low(dut: Any, target: int) -> int:
    """Return the target bits the table stores."""
    return target & ((1 << (_target_bits(dut) + 1)) - 1)


@cocotb.test()
async def test_trained_jump_hits_in_slot1(dut: Any) -> None:
    """A trained taken jump hits at its PC with its target and size."""
    await _setup(dut)
    hit, size, target = await _lookup(dut, PC_A)
    assert hit == [False, False]

    await _update(dut, PC_A, TARGET_A)
    hit, size, target = await _lookup(dut, PC_A)
    assert hit[0] and not size[0]
    assert target[0] == _low(dut, TARGET_A)


@cocotb.test()
async def test_slot2_positions_follow_slot1_size(dut: Any) -> None:
    """Slot 2 is the next halfword or word, in the packet's word or the next."""
    await _setup(dut)
    await _update(dut, PC_A + 2, TARGET_A, compressed=True)
    await _update(dut, PC_A + 4, TARGET_B)
    await _update(dut, PC_A + 6, TARGET_A + 0x40, compressed=True)

    # Compressed slot 1 at a word boundary: slot 2 at +2 in the same word.
    hit, size, target = await _lookup(dut, PC_A, compressed=True)
    assert not hit[0] and hit[1] and size[1]
    assert target[1] == _low(dut, TARGET_A)
    # Native slot 1: slot 2 at +4, the next word's lower halfword.
    hit, size, target = await _lookup(dut, PC_A, compressed=False)
    assert hit[1] and not size[1]
    assert target[1] == _low(dut, TARGET_B)
    # Slot 1 in the upper halfword: +2 and +4 land in the next word.
    hit, size, target = await _lookup(dut, PC_A + 2, compressed=True)
    assert hit[0] and size[0] and target[0] == _low(dut, TARGET_A)
    assert hit[1] and target[1] == _low(dut, TARGET_B)
    hit, size, target = await _lookup(dut, PC_A + 2, compressed=False)
    assert hit[1] and size[1] and target[1] == _low(dut, TARGET_A + 0x40)


@cocotb.test()
async def test_four_halfword_window(dut: Any) -> None:
    """Check both words of the fetch window, redirects and last-set wrap."""
    await _setup(dut)
    bits = _target_bits(dut)
    targets = [TARGET_A + 0x12 * h for h in range(4)]

    async def lookup(pc: int, *, redirect: bool = False) -> None:
        dut.i_lookup_index.value = _index(dut, pc)
        dut.i_lookup_pc.value = pc
        dut.i_redirect.value = int(redirect)
        await _cycle(dut)
        dut.i_redirect.value = 0
        dut.i_win_pc.value = pc
        await _settle()

    for half, target in enumerate(targets):
        await _update(
            dut, PC_A + 2 * half, target, compressed=half in (0, 3), ret=half in (0, 2)
        )
    await lookup(PC_A)
    assert int(dut.o_win_hit.value) == 0b1111
    assert int(dut.o_win_compressed.value) == 0b1001
    assert int(dut.o_win_return.value) == 0b0101
    assert int(dut.o_win_target.value) == sum(
        (_low(dut, target) >> 1) << (half * bits) for half, target in enumerate(targets)
    )
    await lookup(PC_A, redirect=True)
    assert not dut.o_win_hit.value
    await lookup(_same_set_pc(dut, PC_A, 1))
    assert not dut.o_win_hit.value

    # The next image wraps to set zero with a matching upper tag. It
    # belongs to a different window and must contribute no fields.
    first = PC_A - 4 * _index(dut, PC_A)
    last = first + 4 * (_sets(dut) - 1)
    await _update(dut, first, TARGET_A, compressed=True, ret=True)
    await _update(dut, last + 2, TARGET_B)
    await lookup(last)
    assert int(dut.o_win_hit.value) == 0b0010
    assert not dut.o_win_compressed.value and not dut.o_win_return.value
    assert int(dut.o_win_target.value) == (_low(dut, TARGET_B) >> 1) << bits


@cocotb.test()
async def test_slot2_fields_for_each_slot1_size(dut: Any) -> None:
    """Slot 2's type and target for each slot-1 size are slot 2's at that size.

    They do not depend on the packet's size, which selects slot 2's outputs
    from them.
    """
    await _setup(dut)
    await _update(dut, PC_A + 2, TARGET_A, compressed=True, ret=True)
    await _update(dut, PC_A + 4, TARGET_B)
    await _update(dut, PC_A + 6, TARGET_A + 0x40, compressed=True, ret=True)
    bits = _target_bits(dut)
    for packet_pc in (PC_A, PC_A + 2):
        per_size_seen = []
        for compressed in (False, True):
            _, _, target = await _lookup(dut, packet_pc, compressed=compressed)
            returns = int(dut.o_slot2_return_by_size.value)
            targets = int(dut.o_slot2_target_by_size.value)
            per_size = [
                (
                    bool((returns >> size) & 1),
                    ((targets >> (size * bits)) & ((1 << bits) - 1)) << 1,
                )
                for size in range(2)
            ]
            assert per_size[int(compressed)] == (_returns(dut)[1], target[1])
            per_size_seen.append(per_size)
        assert per_size_seen[0] == per_size_seen[1]
        # The two sizes reach different trained entries.
        assert per_size_seen[0][0] != per_size_seen[0][1]


@cocotb.test()
async def test_halfword_tags_do_not_alias(dut: Any) -> None:
    """An entry at one halfword of a word never hits at the other."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    hit, _, _ = await _lookup(dut, PC_A + 2, compressed=True)
    assert not hit[0]
    hit, _, _ = await _lookup(dut, PC_A)
    assert hit[0]


@cocotb.test()
async def test_ways_fill_then_replace_the_older_way(dut: Any) -> None:
    """A set holds one jump per way; the next miss replaces the oldest write."""
    await _setup(dut)
    ways = _ways(dut)
    pcs = [_same_set_pc(dut, PC_A, k) for k in range(ways + 1)]
    for k in range(ways):
        await _update(dut, pcs[k], TARGET_A + 0x10 * k)
    for k in range(ways):
        hit, _, target = await _lookup(dut, pcs[k])
        assert hit[0] and target[0] == _low(dut, TARGET_A + 0x10 * k), k
    await _update(dut, pcs[ways], TARGET_B)
    hit, _, target = await _lookup(dut, pcs[ways])
    assert hit[0] and target[0] == _low(dut, TARGET_B)
    hit, _, _ = await _lookup(dut, pcs[0])
    assert not hit[0], "the first-written way is the victim"
    for k in range(1, ways):
        hit, _, _ = await _lookup(dut, pcs[k])
        assert hit[0], k


@cocotb.test()
async def test_close_updates_to_one_set(dut: Any) -> None:
    """Close updates to one set land, except the second of a consecutive pair."""
    await _setup(dut)
    other = _same_set_pc(dut, PC_A, 1)

    async def drive(pc: int, target: int) -> None:
        dut.i_update.value = 1
        dut.i_update_pc.value = pc
        dut.i_update_target.value = target
        await _cycle(dut)

    async def idle(count: int) -> None:
        dut.i_update.value = 0
        await _cycle(dut, count)

    # Two cycles apart: the second reads the set the first writes.
    await drive(PC_A, TARGET_A)
    await idle(1)
    await drive(other, TARGET_B)
    await idle(1)
    await drive(PC_A, TARGET_B + 0x20)
    await idle(4)
    hit, _, target = await _lookup(dut, PC_A)
    assert hit[0] and target[0] == _low(dut, TARGET_B + 0x20)
    hit, _, target = await _lookup(dut, other)
    assert hit[0] and target[0] == _low(dut, TARGET_B)

    # Consecutive: the second update is dropped and the third lands.
    third = _same_set_pc(dut, PC_A, 2)
    await drive(PC_A, TARGET_A)
    await drive(third, TARGET_A + 0x40)
    await drive(other, TARGET_A + 0x80)
    await idle(4)
    hit, _, target = await _lookup(dut, PC_A)
    assert hit[0] and target[0] == _low(dut, TARGET_A)
    hit, _, target = await _lookup(dut, other)
    assert hit[0] and target[0] == _low(dut, TARGET_A + 0x80)
    hit, _, _ = await _lookup(dut, third)
    assert not hit[0]


@cocotb.test()
async def test_retraining_replaces_a_stale_target(dut: Any) -> None:
    """A retrained jump returns its newest target, never the older one."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    await _update(dut, PC_A, TARGET_B)
    hit, _, target = await _lookup(dut, PC_A)
    assert hit[0] and target[0] == _low(dut, TARGET_B)


@cocotb.test()
async def test_cross_region_target_invalidates(dut: Any) -> None:
    """A target in another 4 GiB region invalidates a hit and never allocates."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    await _update(dut, PC_A, TARGET_FAR)
    hit, _, _ = await _lookup(dut, PC_A)
    assert not hit[0]
    await _update(dut, PC_A + 8, TARGET_FAR)
    hit, _, _ = await _lookup(dut, PC_A + 8)
    assert not hit[0]


@cocotb.test()
async def test_returns_hit_like_other_jumps_and_report_their_type(dut: Any) -> None:
    """Every trained entry hits; a return entry reports its type."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    hit, _, _ = await _lookup(dut, PC_A)
    assert hit[0] and _returns(dut) == [False, False]
    await _update(dut, PC_A + 12, TARGET_B, ret=True)
    hit, _, target = await _lookup(dut, PC_A + 12)
    assert hit[0] and target[0] == _low(dut, TARGET_B)
    assert _returns(dut)[0]
    # Retraining as a plain jump clears the type.
    await _update(dut, PC_A + 12, TARGET_B)
    hit, _, _ = await _lookup(dut, PC_A + 12)
    assert hit[0] and not _returns(dut)[0]


@cocotb.test()
async def test_slot2_return_type_in_both_images(dut: Any) -> None:
    """Slot 2 reports its own entry's return type, in its word or the next."""
    await _setup(dut)
    await _update(dut, PC_A + 2, TARGET_A, compressed=True, ret=True)
    await _update(dut, PC_A + 4, TARGET_B, ret=True)
    await _update(dut, PC_A, TARGET_B, compressed=True)
    # Slot 2 in the packet word, behind a compressed slot 1 with an entry.
    hit, _, _ = await _lookup(dut, PC_A, compressed=True)
    assert hit == [True, True] and _returns(dut) == [False, True]
    # Slot 2 in the next word.
    hit, _, target = await _lookup(dut, PC_A + 2, compressed=True)
    assert hit == [True, True] and _returns(dut) == [True, True]
    assert target[1] == _low(dut, TARGET_B)


@cocotb.test()
async def test_packet_outside_the_read_set_misses(dut: Any) -> None:
    """A packet whose set was not read gets no hit, and a wrapped next set misses."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    hit, _, _ = await _lookup(dut, PC_A, index_pc=PC_A + 4)
    assert hit == [False, False]
    # The word after the last set of a block is set 0 of the next block. A
    # slot 2 there gets no hit, from either block's entry in set 0.
    block = PC_A & ~((_sets(dut) << 2) - 1) & MASK_XLEN
    last = block + ((_sets(dut) - 1) << 2)
    await _update(dut, block, TARGET_A)
    await _update(dut, last + 4, TARGET_B)
    hit, _, _ = await _lookup(dut, last)
    assert not hit[1]
    hit, _, target = await _lookup(dut, last + 4)
    assert hit[0] and target[0] == _low(dut, TARGET_B)
    hit, _, target = await _lookup(dut, block)
    assert hit[0] and target[0] == _low(dut, TARGET_A)


@cocotb.test()
async def test_read_on_the_last_clearing_edge_misses(dut: Any) -> None:
    """A lookup that reads the last set on the edge that clears it gets no hit."""
    await _setup(dut)
    last_pc = (PC_A | ((_sets(dut) - 1) << 2)) & MASK_XLEN
    await _update(dut, last_pc, TARGET_A)
    hit, _, _ = await _lookup(dut, last_pc)
    assert hit[0]
    dut.i_lookup_index.value = _sets(dut) - 1
    dut.i_reset.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_reset.value = 0
    # The sweep clears set k on edge k after reset; serve the packet after
    # the edge that clears the last set, whose read returned the old set.
    await _cycle(dut, _sets(dut))
    dut.i_packet_pc.value = last_pc
    dut.i_packet_compressed.value = 0
    await _settle()
    assert not (int(dut.o_hit.value) & 1)
    hit, _, _ = await _lookup(dut, last_pc)
    assert not hit[0]


@cocotb.test()
async def test_reset_clears_entries_and_drops_updates_while_clearing(dut: Any) -> None:
    """Reset clears trained sets; updates during the clearing sweep are dropped."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A)
    dut.i_reset.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_reset.value = 0
    await _update(dut, PC_A + 16, TARGET_B)
    await _cycle(dut, _sets(dut))
    hit, _, _ = await _lookup(dut, PC_A)
    assert not hit[0]
    hit, _, _ = await _lookup(dut, PC_A + 16)
    assert not hit[0]
    await _update(dut, PC_A + 16, TARGET_B)
    hit, _, target = await _lookup(dut, PC_A + 16)
    assert hit[0] and target[0] == _low(dut, TARGET_B)


async def _first_way_survives(dut: Any, base: int, *, refresh: bool) -> list[bool]:
    """Fill a set, then allocate twice; report whether the first jump survives."""
    ways = _ways(dut)
    pcs = [_same_set_pc(dut, base, k) for k in range(ways + 2)]
    for k in range(ways):
        await _update(dut, pcs[k], TARGET_A + 0x10 * k)
    survived = []
    for k in (ways, ways + 1):
        if refresh:
            await _refresh(dut, pcs[0])
        await _update(dut, pcs[k], TARGET_B + 0x10 * k)
        hit, _, target = await _lookup(dut, pcs[k])
        assert hit[0] and target[0] == _low(dut, TARGET_B + 0x10 * k), k
        hit, _, target = await _lookup(dut, pcs[0])
        survived.append(hit[0] and target[0] == _low(dut, TARGET_A))
    return survived


@cocotb.test()
async def test_refreshed_jump_survives_allocations(dut: Any) -> None:
    """A jump refreshed before each allocation in its set is never the victim."""
    await _setup(dut)
    assert await _first_way_survives(dut, PC_A, refresh=True) == [True, True]
    # Without refreshes the first jump written is the first victim.
    assert await _first_way_survives(dut, PC_A + 0x40, refresh=False) == [False, False]


@cocotb.test()
async def test_refresh_miss_and_dropped_refresh_change_nothing(dut: Any) -> None:
    """A refresh that misses, or meets an update, leaves replacement alone."""
    await _setup(dut)
    ways = _ways(dut)
    pcs = [_same_set_pc(dut, PC_A, k) for k in range(ways + 2)]
    for k in range(ways):
        await _update(dut, pcs[k], TARGET_A + 0x10 * k)
    # A refresh of an absent PC in the set writes nothing and never hits.
    await _refresh(dut, pcs[ways + 1])
    hit, _, _ = await _lookup(dut, pcs[ways + 1])
    assert not hit[0]
    # A refresh in the same cycle as an update is dropped: the update takes
    # the victim way, pcs[0]'s, as with no refresh at all.
    dut.i_refresh.value = 1
    dut.i_refresh_pc.value = pcs[0]
    dut.i_update.value = 1
    dut.i_update_pc.value = pcs[ways]
    dut.i_update_target.value = TARGET_B
    await _cycle(dut)
    dut.i_refresh.value = 0
    dut.i_update.value = 0
    await _cycle(dut, 4)
    hit, _, target = await _lookup(dut, pcs[ways])
    assert hit[0] and target[0] == _low(dut, TARGET_B)
    hit, _, _ = await _lookup(dut, pcs[0])
    assert not hit[0]


@cocotb.test()
async def test_update_right_behind_a_refresh_lands(dut: Any) -> None:
    """An update one stage behind a refresh of its set is not dropped."""
    await _setup(dut)
    other = _same_set_pc(dut, PC_A, 1)
    await _update(dut, PC_A, TARGET_A)
    dut.i_refresh.value = 1
    dut.i_refresh_pc.value = PC_A
    await _cycle(dut)
    dut.i_refresh.value = 0
    await _update(dut, other, TARGET_B)
    hit, _, target = await _lookup(dut, other)
    assert hit[0] and target[0] == _low(dut, TARGET_B)
    hit, _, target = await _lookup(dut, PC_A)
    assert hit[0] and target[0] == _low(dut, TARGET_A)


@cocotb.test()
async def test_held_read_only_answers_its_fetch_path(dut: Any) -> None:
    """Both aligned and shifted results survive a stall and expire on a redirect."""
    await _setup(dut)
    await _update(dut, PC_A, TARGET_A, compressed=True)
    for source_pc in (PC_A, PC_A - 4):
        hit, _, target = await _lookup(dut, PC_A, compressed=True, index_pc=source_pc)
        assert hit[0] and target[0] == _low(dut, TARGET_A)
        hit, _, target = await _lookup(dut, PC_A, compressed=True, index_pc=PC_A + 16)
        assert hit[0] and target[0] == _low(dut, TARGET_A)
        dut.i_redirect.value = 1
        await _cycle(dut)
        assert int(dut.o_hit.value) == 0
        dut.i_redirect.value = 0
        await _cycle(dut)
        assert int(dut.o_hit.value) == 0


def _slot2_by_size(dut: Any) -> list[tuple[bool, int]]:
    """Return slot 2's (return, target) pair for native (0) and compressed (1) slot 1."""
    bits = _target_bits(dut)
    returns = int(dut.o_slot2_return_by_size.value)
    targets = int(dut.o_slot2_target_by_size.value)
    return [
        (
            bool((returns >> size) & 1),
            ((targets >> (size * bits)) & ((1 << bits) - 1)) << 1,
        )
        for size in range(2)
    ]


async def _redirect(dut: Any) -> None:
    """Pulse i_redirect for one cycle to discard outstanding and held reads."""
    dut.i_redirect.value = 1
    await _cycle(dut)
    dut.i_redirect.value = 0


@cocotb.test()
async def test_shifted_read_hits_slot1_and_same_word_slot2(dut: Any) -> None:
    """When the packet is in S+1, image 1 answers slot 1 and a same-word slot 2."""
    await _setup(dut)
    s0 = PC_A
    s1 = PC_A + 4
    # Native jump at S+1 lower halfword hits in slot 1 when S was read.
    await _update(dut, s1, TARGET_A)
    hit, size, target = await _lookup(dut, s1, index_pc=s0)
    assert hit == [True, False] and not size[0]
    assert target[0] == _low(dut, TARGET_A)
    assert _returns(dut) == [False, False]

    # Retrain S+1 lower halfword as compressed and add a compressed return at
    # S+1 upper halfword (+2): both slots lie in S+1 and hit via image 1.
    await _update(dut, s1, TARGET_A + 0x20, compressed=True)
    await _update(dut, s1 + 2, TARGET_B, compressed=True, ret=True)
    for lookup_pc in (s0, s0 + 16):
        # First pass is a live shifted read; second pass moves the lookup away
        # so the held shifted read answers both slots and by-size outputs.
        hit, size, target = await _lookup(dut, s1, compressed=True, index_pc=lookup_pc)
        assert hit == [True, True] and size == [True, True]
        assert _returns(dut) == [False, True]
        assert target[0] == _low(dut, TARGET_A + 0x20)
        assert target[1] == _low(dut, TARGET_B)
        assert _slot2_by_size(dut) == [(False, 0), (True, _low(dut, TARGET_B))]

    # Packet starting at the upper halfword of S+1: slot 1 hits S+1 upper.
    hit, size, target = await _lookup(dut, s1 + 2, compressed=True, index_pc=s0)
    assert hit == [True, False] and size[0]
    assert _returns(dut) == [True, False]
    assert target[0] == _low(dut, TARGET_B)


@cocotb.test()
async def test_shifted_read_misses_slot2_in_s_plus_2(dut: Any) -> None:
    """A shifted packet in S+1 with slot 2 in S+2 reports no slot-2 hit."""
    await _setup(dut)
    s0 = PC_A
    s1 = PC_A + 4
    s2 = PC_A + 8
    # Train both halfwords of S+1 before S+2 so an unguarded shifted slot-2
    # match would alias S+1's own entries onto S+2.
    await _update(dut, s1, TARGET_A, compressed=False)
    await _update(dut, s1 + 2, TARGET_B, compressed=True, ret=True)

    # Native slot 1 at S+1 lower -> slot 2 is at S+2 lower (halfword 0).
    hit, _, target = await _lookup(dut, s1, compressed=False, index_pc=s0)
    assert hit == [True, False], f"false slot-2 hit from S+1 entry: {hit}"
    assert target[0] == _low(dut, TARGET_A)

    # Compressed slot 1 at S+1 upper -> slot 2 is at S+2 lower (halfword 0).
    hit, _, target = await _lookup(dut, s1 + 2, compressed=True, index_pc=s0)
    assert hit == [True, False], f"false slot-2 hit from S+1 entry: {hit}"
    assert target[0] == _low(dut, TARGET_B)

    # Native slot 1 at S+1 upper -> slot 2 is at S+2 upper (halfword 1), both
    # live shifted and held shifted.
    await _update(dut, s1 + 2, TARGET_B + 0x40, compressed=False)
    for lookup_pc in (s0, s0 + 16):
        hit, _, target = await _lookup(
            dut, s1 + 2, compressed=False, index_pc=lookup_pc
        )
        assert hit == [True, False], f"false slot-2 hit from S+1 upper entry: {hit}"
        assert target[0] == _low(dut, TARGET_B + 0x40)

    # With trained entries in S+2, reading S never serves S+2 in slot 2, and
    # packets at S+2 or S-1 (with held reads cleared) miss in both slots.
    await _update(dut, s2, TARGET_A + 0x80)
    await _update(dut, s2 + 2, TARGET_B + 0x80, compressed=True)
    hit, _, _ = await _lookup(dut, s1, compressed=False, index_pc=s0)
    assert hit == [True, False]
    hit, _, _ = await _lookup(dut, s1 + 2, compressed=True, index_pc=s0)
    assert hit == [True, False]
    hit, _, _ = await _lookup(dut, s2, index_pc=s0)
    assert hit == [False, False]
    await _redirect(dut)
    hit, _, _ = await _lookup(dut, s0, index_pc=s1)
    assert hit == [False, False]


@cocotb.test()
async def test_shifted_read_wraps_cleanly_across_last_set(dut: Any) -> None:
    """Reading the last set serves a shifted packet at set 0 of the next block."""
    await _setup(dut)
    block = PC_A & ~((_sets(dut) << 2) - 1) & MASK_XLEN
    last = block + ((_sets(dut) - 1) << 2)
    next_block = (last + 4) & MASK_XLEN

    # Entries in set 0 of the current block do not match next_block's upper PC.
    await _update(dut, block, TARGET_A, compressed=True)
    await _update(dut, block + 2, TARGET_A + 0x20, compressed=True)
    hit, _, _ = await _lookup(dut, next_block, compressed=True, index_pc=last)
    assert hit == [False, False]

    # Entries in set 0 of the next block live in image 1 at row last and hit in
    # both slots on live and held shifted reads.
    await _update(dut, next_block, TARGET_B, compressed=True)
    await _update(dut, next_block + 2, TARGET_B + 0x40, compressed=True, ret=True)
    for lookup_pc in (last, block + 16):
        hit, size, target = await _lookup(
            dut, next_block, compressed=True, index_pc=lookup_pc
        )
        assert hit == [True, True] and size == [True, True]
        assert _returns(dut) == [False, True]
        assert target[0] == _low(dut, TARGET_B)
        assert target[1] == _low(dut, TARGET_B + 0x40)

    # Native slot 1 at next_block puts slot 2 in S+2 (miss), and an aligned
    # lookup at last blocks a cross-block slot 2.
    hit, _, _ = await _lookup(dut, next_block, compressed=False, index_pc=last)
    assert hit == [True, False]
    hit, _, _ = await _lookup(dut, last, compressed=False, index_pc=last)
    assert hit == [False, False]
