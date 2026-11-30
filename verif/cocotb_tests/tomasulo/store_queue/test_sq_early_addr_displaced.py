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

"""Displaced store-address repair in sq_early_addr_pipeline.

A store that is the repair candidate for one cycle and is then replaced stays
in its slot's displaced register for one more cycle. When the done-repair
answer to its own base query (channel 1 for slot 1, channel 4 for slot 2)
reports the base done, its address goes to a displaced hold register, which
sends it after any fresh update and the repair hold. Each test drives a
schedule of inputs cycle by cycle, with each done-repair answer one cycle after
the dispatch that queries it, and compares every packet the slots send.
"""

from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import MASK_XLEN, XLEN

from cocotb_tests.tomasulo.reservation_station.rs_interface import pack_rs_dispatch
from cocotb_tests.tomasulo.store_queue.sq_interface import (
    pack_sq_addr_update,
    pack_sq_alloc,
)

BASE = 0x80004000
BASE_2 = 0x80008000
MMIO_BASE = 0x40001000
SOURCE = 9
SOURCE_2 = 10
VALID_BIT = pack_sq_addr_update(valid=True).bit_length() - 1


@dataclass
class Store:
    """One store dispatched on a slot."""

    tag: int
    imm: int
    source: int = SOURCE
    ready: bool = False
    base: int = 0


@dataclass
class Cycle:
    """Inputs of one cycle: stores per slot, done-repair answers, kills."""

    stores: dict[int, Store] = field(default_factory=dict)
    # Slot -> (source tag, base) answered on the slot's first channel.
    answers: dict[int, tuple[int, int]] = field(default_factory=dict)
    issue: int | None = None
    flush_all: bool = False
    flush_en: bool = False
    reset: bool = False
    translation: bool = False


def _slot(name: str, slot: int) -> str:
    return name + ("_2" if slot else "")


async def _tick(dut: Any) -> None:
    dut.i_clk.value = 0
    await Timer(5, unit="ns")
    dut.i_clk.value = 1
    await Timer(5, unit="ns")
    dut.i_clk.value = 0
    await Timer(1, unit="ns")


def _clear(dut: Any) -> None:
    for name in (
        "i_flush_all",
        "i_flush_en",
        "i_cdb",
        "i_cdb_2",
        "i_mem_rs_issue_valid",
        "i_mem_rs_issue_rob_tag",
        "i_mem_rs_dispatch",
        "i_mem_rs_dispatch_2",
        "i_sq_alloc_req",
        "i_sq_alloc_req_2",
        "i_sq_full",
        "i_sq_full_for_2",
        "i_translation_active",
    ):
        getattr(dut, name).value = 0
    for channel in range(1, 7):
        for prefix in ("i_done_repair_valid_", "i_bypass_tag_", "i_bypass_value_"):
            getattr(dut, prefix + str(channel)).value = 0


async def _reset(dut: Any) -> None:
    dut.i_clk.value = 0
    _clear(dut)
    dut.i_rst_n.value = 0
    await _tick(dut)
    dut.i_rst_n.value = 1


def _drive(dut: Any, cycle: Cycle) -> None:
    _clear(dut)
    dut.i_rst_n.value = 0 if cycle.reset else 1
    dut.i_flush_all.value = int(cycle.flush_all)
    dut.i_flush_en.value = int(cycle.flush_en)
    dut.i_translation_active.value = int(cycle.translation)
    if cycle.issue is not None:
        dut.i_mem_rs_issue_valid.value = 1
        dut.i_mem_rs_issue_rob_tag.value = cycle.issue
    for slot, store in cycle.stores.items():
        getattr(dut, _slot("i_sq_alloc_req", slot)).value = pack_sq_alloc(
            valid=True, rob_tag=store.tag
        )
        getattr(dut, _slot("i_mem_rs_dispatch", slot)).value = pack_rs_dispatch(
            valid=True,
            rob_tag=store.tag,
            src1_ready=store.ready,
            src1_tag=store.source,
            src1_value=store.base,
            imm=store.imm,
        )
    for slot, (source, base) in cycle.answers.items():
        channel = 1 if slot == 0 else 4
        getattr(dut, f"i_done_repair_valid_{channel}").value = 1
        getattr(dut, f"i_bypass_tag_{channel}").value = source
        getattr(dut, f"i_bypass_value_{channel}").value = base


def _packet(tag: int, address: int) -> int:
    address &= MASK_XLEN
    return pack_sq_addr_update(
        valid=True,
        rob_tag=tag,
        address=address,
        is_mmio=0x40000000 <= address < 0x80000000,
    )


async def _run(
    dut: Any, schedule: dict[int, Cycle], cycles: int
) -> list[tuple[int, int, int]]:
    """Drive the schedule after a reset and return the packets sent.

    Each entry is (cycle, slot, packet); packets sent during a reset cycle are
    left out.
    """
    await _reset(dut)
    sent = []
    for index in range(cycles):
        cycle = schedule.get(index, Cycle())
        _drive(dut, cycle)
        await Timer(1, unit="ns")
        for slot in range(2):
            packet = int(getattr(dut, _slot("o_sq_early_addr_update", slot)).value)
            valid = (packet >> VALID_BIT) & 1
            capture = int(
                getattr(dut, _slot("o_sq_early_addr_capture_valid", slot)).value
            )
            assert capture == valid, (index, slot)
            if cycle.reset or not valid:
                continue
            address = (packet >> 1) & MASK_XLEN
            copies = tuple(
                (int(getattr(dut, name).value) >> (slot * XLEN)) & MASK_XLEN
                for name in ("o_sq_early_sq_address", "o_sq_early_sq_address_hi")
            )
            mmio = (int(dut.o_sq_early_sq_is_mmio.value) >> slot) & 1
            expected = (
                (0, 0, 0) if cycle.translation else (address, address, packet & 1)
            )
            assert (*copies, mmio) == expected, (index, slot)
            sent.append((index, slot, packet))
        await _tick(dut)
    _clear(dut)
    return sent


def _burst(
    slot: int,
    first_tag: int,
    count: int,
    source: int = SOURCE,
    base: int = BASE,
) -> dict[int, Cycle]:
    """Return a copy loop's unready stores on one slot from cycle 0.

    One store dispatches a cycle, all with one base tag, and each query is
    answered done on the cycle after its dispatch.
    """
    schedule: dict[int, Cycle] = {}
    for index in range(count):
        schedule.setdefault(index, Cycle()).stores[slot] = Store(
            tag=first_tag + index, imm=8 * index, source=source
        )
        schedule.setdefault(index + 1, Cycle()).answers[slot] = (source, base)
    return schedule


def _displaced_then(slot: int, base: int = BASE) -> dict[int, Cycle]:
    """Return a schedule that displaces store 3 on cycle 1.

    Store 3 is the candidate on cycle 1, when store 4 replaces it and store 3's
    own answer arrives. Store 4's source never answers.
    """
    return {
        0: Cycle(stores={slot: Store(tag=3, imm=0)}),
        1: Cycle(
            stores={slot: Store(tag=4, imm=8, source=12)},
            answers={slot: (SOURCE, base)},
        ),
    }


def _fresh(slot: int) -> Cycle:
    """Return a ready-base store, sent as a fresh update on the next cycle."""
    return Cycle(stores={slot: Store(tag=5, imm=16, ready=True, base=BASE)})


@cocotb.test()
async def test_consecutive_displacements_send_every_store(dut: Any) -> None:
    """Four back-to-back stores sharing a base each get an address.

    The first three are displaced and sent from the displaced hold, back to
    back. The last keeps its candidate, matches the answer to the previous
    store's query and is sent from the repair hold ahead of the third.
    """
    for slot in range(2):
        sent = await _run(dut, _burst(slot, 3, 4), 9)
        assert sent == [
            (3, slot, _packet(3, BASE)),
            (4, slot, _packet(4, BASE + 8)),
            (5, slot, _packet(6, BASE + 24)),
            (6, slot, _packet(5, BASE + 16)),
        ], sent


@cocotb.test()
async def test_each_slot_repairs_from_its_own_channel(dut: Any) -> None:
    """Each slot takes its displaced store's base from its own channel.

    Both slots displace on the same cycles, with different base tags and bases.
    """
    schedule = _burst(0, 3, 2)
    for index, cycle in _burst(1, 11, 2, source=SOURCE_2, base=BASE_2).items():
        schedule.setdefault(index, Cycle()).stores.update(cycle.stores)
        schedule[index].answers.update(cycle.answers)
    sent = await _run(dut, schedule, 7)
    assert sent == [
        (3, 0, _packet(4, BASE + 8)),
        (3, 1, _packet(12, BASE_2 + 8)),
        (4, 0, _packet(3, BASE)),
        (4, 1, _packet(11, BASE_2)),
    ], sent


@cocotb.test()
async def test_only_one_cycle_candidates_are_displaced(dut: Any) -> None:
    """A store that was the candidate for two cycles is not displaced.

    Replaced on the cycle it matches, its store gets its address at MEM_RS
    issue.
    """
    for slot in range(2):
        schedule = {
            0: Cycle(stores={slot: Store(tag=3, imm=0)}),
            1: Cycle(answers={slot: (SOURCE, BASE)}),
            2: Cycle(stores={slot: Store(tag=4, imm=8, source=12)}),
        }
        sent = await _run(dut, schedule, 6)
        assert sent == [], sent


@cocotb.test()
async def test_unanswered_or_other_source_is_not_repaired(dut: Any) -> None:
    """The displaced store needs a done answer carrying its own source tag."""
    for slot in range(2):
        for answer in (None, (SOURCE_2, BASE)):
            schedule = _displaced_then(slot)
            del schedule[1].answers[slot]
            if answer is not None:
                schedule[1].answers[slot] = answer
            sent = await _run(dut, schedule, 6)
            assert sent == [], (answer, sent)


@cocotb.test()
async def test_fresh_update_and_repair_hold_take_the_port_first(dut: Any) -> None:
    """A displaced hold waits for the slot's port, then is sent once.

    It waits behind a fresh update, and behind the repair hold as well when the
    new candidate matches. The device-quadrant base sets the MMIO flag.
    """
    for slot in range(2):
        for candidate_matches in (False, True):
            schedule = _displaced_then(slot, MMIO_BASE)
            if candidate_matches:
                schedule[1].stores[slot].source = SOURCE
            schedule[2] = _fresh(slot)
            sent = await _run(dut, schedule, 7)
            expected = [(3, slot, _packet(5, BASE + 16))]
            if candidate_matches:
                expected.append((4, slot, _packet(4, MMIO_BASE + 8)))
            expected.append((len(expected) + 3, slot, _packet(3, MMIO_BASE)))
            assert sent == expected, (candidate_matches, sent)


@cocotb.test()
async def test_issue_cancels_each_stage(dut: Any) -> None:
    """MEM_RS issue of the store cancels each displaced stage.

    Issue stops the displacement, the match, and a hold whose port is taken; a
    hold sent on the issue cycle is sent once.
    """
    for slot in range(2):
        for issue_cycle, blocked, expected in (
            (1, False, []),
            (2, False, []),
            (3, True, [(3, slot, _packet(5, BASE + 16))]),
            (3, False, [(3, slot, _packet(3, BASE))]),
        ):
            schedule = _displaced_then(slot)
            if blocked:
                schedule[2] = _fresh(slot)
            schedule.setdefault(issue_cycle, Cycle()).issue = 3
            sent = await _run(dut, schedule, 6)
            assert sent == expected, (issue_cycle, blocked, sent)


@cocotb.test()
async def test_flush_and_reset_clear_the_displaced_path(dut: Any) -> None:
    """A flush or reset clears the displaced path at every stage.

    A partial or full flush, or a reset, on the displacing edge, while the
    store is displaced, or while it is held behind a fresh update, clears it; a
    hold sent on the flush cycle is sent only then.
    """
    for slot in range(2):
        for kill_cycle in (1, 2, 3):
            for kind in ("flush_en", "flush_all", "reset"):
                for blocked in (False, True) if kill_cycle == 3 else (False,):
                    schedule = _displaced_then(slot)
                    if blocked:
                        schedule[2] = _fresh(slot)
                    setattr(schedule.setdefault(kill_cycle, Cycle()), kind, True)
                    sent = await _run(dut, schedule, 7)
                    expected = []
                    if kill_cycle == 3 and kind != "reset":
                        held = (5, BASE + 16) if blocked else (3, BASE)
                        expected = [(3, slot, _packet(*held))]
                    assert sent == expected, (kill_cycle, kind, blocked, sent)


@cocotb.test()
async def test_translation_zeroes_only_the_store_queue_copies(dut: Any) -> None:
    """Translation zeroes the store queue's copies, never the packet.

    The displaced address here carries into the upper half.
    """
    for slot in range(2):
        schedule = _displaced_then(slot, 0x140000000)
        schedule[0].stores[slot].imm = -8
        schedule[3] = Cycle(translation=True)
        sent = await _run(dut, schedule, 5)
        assert sent == [(3, slot, _packet(3, 0x140000000 - 8))], sent
