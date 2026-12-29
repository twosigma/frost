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

"""Atomic message passing across an alias change, and a repaired reservation under conflict.

Run ./scripts/frost.py cocotb rva23_atomic_edges. One test covers two properties of the cached
DDR profile on cpu_top with the integration bench's sparse AXI memory:

* Message passing through an AMO flag. A virtual alias is retargeted from a poisoned frame to the
  frame under test with an SFENCE.VMA, then a coherent peer and the hart pass a nonzero payload
  and a flag in both directions: the hart stores the payload and releases the flag with
  AMOXOR.{W,D}.RL while the peer reads the flag and then the payload, or the peer writes the
  payload and then the flag while the hart reads the flag with AMOOR.{W,D}.AQ and then the
  payload. The flag is the low word, the high word or the whole doubleword at the first or last
  aligned doubleword of coherent DDR, the payload is another object in a different page, and the
  peer either races the hart or follows its completion. Every observed (flag, payload) pair must
  be in the set of histories a Python enumeration of the two orders allows; a new flag with a
  stale payload fails.
* A reservation on a translated address. LR.W or LR.D acquires a doubleword through an alias that
  has been repaired to a new frame, the instruction line that holds the SC is held back, one
  overlapping byte is written by the peer before the first SC, and the retry must lose the first
  SC, see the new byte, succeed once, leave neighbouring bytes alone and finish within the
  recorded progress bound. A control without the peer write succeeds at once.

The default selection is bounded. FROST_RVA23_EDGES_FULL=1 adds the staggered peer start. The log
ends with the exact counts executed.
"""

from __future__ import annotations

import itertools
import os
from typing import Any

import cocotb

from testrig import atomics, mmu

from cocotb_tests.integration import rva23_memory as ref
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_rva23_memory import BOOT, DONE, Machine

FIRST, LAST = ref.BASE, ref.END - 8
PAYLOAD = 0x1122_3344_5566_7788
PROGRESS_BOUND = 16384
# Flag lane within the aligned doubleword, its width and the flag operand.
FLAGS = {
    "w_low": (0, 4, 0x8000_0003),
    "w_high": (4, 4, 0x8000_0003),
    "dword": (0, 8, 0x8000_0001_0000_0003),
}
SETTLE = 4
ROOT, MIDDLE, LEAVES = 0x8400_0000, 0x8400_1000, 0x8400_2000


def histories(ordering: int) -> set[tuple[int, int]]:
    """Enumerate (flag, payload) pairs, 1 meaning new, over every legal interleaving.

    The producer makes the payload new and then the flag new. The consumer reads the flag and then
    the payload. Ordering 1 forces the consumer to start after the producer finished.
    """
    seen: set[tuple[int, int]] = set()
    producer, consumer = ("payload", "flag"), ("read_flag", "read_payload")
    for slots in itertools.combinations(range(4), 2):
        events: list[str] = [""] * 4
        for i, name in zip(slots, producer):
            events[i] = name
        rest = iter(consumer)
        events = [e or next(rest) for e in events]
        if ordering and events[:2] != list(producer):
            continue
        state = {"payload": 0, "flag": 0}
        got: dict[str, int] = {}
        for event in events:
            if event in state:
                state[event] = 1
            else:
                got[event] = state[event.split("_")[1]]
        seen.add((got["read_flag"], got["read_payload"]))
    return seen


def check_history(pair: tuple[int, int], ordering: int) -> None:
    """Fail a pair that no interleaving of the two ordered pairs produces."""
    legal = histories(ordering)
    assert pair in legal, f"history {pair} not in {sorted(legal)}"


def challenge_history() -> None:
    """Check that a stale payload beside a new flag fails and the control histories pass."""
    assert histories(0) == {(0, 0), (0, 1), (1, 1)}
    assert histories(1) == {(1, 1)}
    for ordering in (0, 1):
        check_history((1, 1), ordering)
        try:
            check_history((1, 0), ordering)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"stale payload accepted at ordering {ordering}")
    try:
        check_history((0, 0), 1)
    except AssertionError:
        return
    raise AssertionError("an unfinished producer accepted after completion")


def frames(
    s: Machine, pa: int, width: int, previous: int, seed_flag: bool
) -> list[int]:
    """Seed the original alias and map the page-table page so the test can rewrite the alias while translation is active."""
    offset = pa % 4096
    s.seed(previous, ref.COLD[:width])
    for address, pte in (
        (ROOT, mmu.make_pte(MIDDLE, 1)),
        (MIDDLE + 8, mmu.make_pte(LEAVES, 1)),
        (LEAVES, mmu.make_pte(previous, 0xC7)),
        (LEAVES + 8, mmu.make_pte(pa, 0xC7)),
        (LEAVES + 16, mmu.make_pte(LEAVES, 0xC7)),
    ):
        s.seed(address, pte.to_bytes(8, "little"))
    return [0x200000 + offset, 0x200000 + 4096 + offset]


def prologue(
    va: int, payload_pa: int, pa: int, operand: int, width: int, repaired: bool
) -> tuple[list[int], int]:
    """Warm the old translation, retarget the alias, fence, and leave translation on."""
    translated = mmu.csrw("mstatus", 9).word
    size = 2 if width == 4 else 3
    body = literal(4, va) + literal(5, payload_pa) + literal(6, PAYLOAD)
    body += literal(7, operand) + literal(9, mmu.MSTATUS_MPRV | mmu.MSTATUS_MPP_S)
    body += literal(10, mmu.make_satp(0, ROOT))
    body += literal(11, 0x202000) + literal(12, mmu.make_pte(pa, 0xC7))
    body += [mmu.csrw("satp", 10).word, mmu.sfence_vma().word, translated]
    body += [load(13, 4, 0, size), store(12, 11, 0, 3), mmu.sfence_vma(4).word]
    return body, size


async def message_passing(
    dut: Any, end: int, lane_name: str, direction: int, ordering: int, stagger: int
) -> tuple[int, int]:
    """One cell: alias change, then a producer and a consumer; returns (flag, payload) seen."""
    lane, width, operand = FLAGS[lane_name]
    pa = end + lane
    payload_pa = (FIRST + 0x2000) if end == FIRST else (LAST & ~0xFFF) - 0x1000
    sector, off = pa & -32, pa % 32
    s = Machine(dut)
    previous = ref.opposite_frame(pa)
    seed = bytearray(ref.DIRTY[:32])
    seed[off : off + width] = bytes(width)
    s.seed(sector, seed)
    s.seed(payload_pa & -32, bytes(32))
    va, _ = frames(s, pa, width, previous, True)
    body, size = prologue(va, payload_pa, pa, operand, width, True)
    physical = mmu.csrw("mstatus", 0).word
    translated = mmu.csrw("mstatus", 9).word
    gate = [0x40000937, load(17, 18, 0, 3)]
    if direction == 0:
        # The hart produces: payload store, then AMOXOR.RL on the flag.
        body += [physical, store(6, 5, 0, 3), translated]
        amo = BOOT + 4 * len(body)
        body += [
            atomics.amo("amoxor", 8, 7, 4, width, aq=0, rl=1).word,
            physical,
        ] + gate
    else:
        # The hart consumes: AMOOR.AQ with a zero operand on the flag, then the payload.
        if ordering:
            body += [physical, *gate, translated]
        body += [
            *[addi(0, 0, 0)] * stagger,
        ]
        amo = BOOT + 4 * len(body)
        body += [atomics.amo("amoor", 8, 0, 4, width, aq=1, rl=0).word, physical]
        reader = BOOT + 4 * len(body)
        body += [load(15, 5, 0, 3)]
        if not ordering:
            body += gate
    s.hold_read = DONE
    cache = s.cache

    def amo_read() -> bool:
        return bool(cache.i_read_valid.value) and int(cache.i_read_kind.value) == 2

    await s.start(body)
    if direction == 0:
        if ordering:
            await s.wait_for(lambda: bool(s.retired[amo]), 6000)
        else:
            await s.wait_for(amo_read, 6000)
        for _ in range(stagger):
            await s.step()
        flag_sector = await s.dma(sector)
        data_sector = await s.dma(payload_pa & -32)
        flag = int.from_bytes(
            flag_sector.to_bytes(32, "little")[off : off + width], "little"
        )
        data = int.from_bytes(data_sector.to_bytes(32, "little")[:8], "little")
        new_flag = operand % (1 << (8 * width))
        pair = (int(flag == new_flag), int(data == PAYLOAD))
        assert flag in (0, new_flag) and data in (0, PAYLOAD), (hex(flag), hex(data))
    else:
        new_flag = operand % (1 << (8 * width))
        if not ordering:
            await s.wait_for(lambda: bool(s.retired[amo - 4]), 6000)
        await s.dma(payload_pa & -32, PAYLOAD, strobe=0xFF)
        await s.dma(sector, new_flag << (8 * off), strobe=((1 << width) - 1) << off)
    await s.wait_for(lambda: s.held_read is not None, 6000)
    s.release()
    await s.finish()
    if direction == 1:
        old = s.result(amo, 8)
        expected_flag = ref.extend(new_flag, width)
        seen_flag = int(old == expected_flag)
        data = s.result(reader, 15)
        pair = (seen_flag, int(data == PAYLOAD))
        assert old in (0, expected_flag), hex(old)
        assert data in (0, PAYLOAD), hex(data)
    else:
        old = s.result(amo, 8)
        assert old == ref.extend(0, width), hex(old)
    check_history(pair, ordering)
    # The final memory image: the flag is new, the payload is new, the old frame is untouched.
    final = await s.readback(sector, 32)
    assert int.from_bytes(final[off : off + width], "little") == operand % (
        1 << (8 * width)
    )
    guard = bytearray(seed)
    guard[off : off + width] = final[off : off + width]
    assert final == guard, (final.hex(), guard.hex())
    assert (await s.readback(payload_pa & -32, 32))[:8] == PAYLOAD.to_bytes(8, "little")
    assert (await s.readback(previous & -32, 32))[
        previous % 32 : previous % 32 + width
    ] == ref.COLD[:width]
    return pair


async def reservation(dut: Any, width: int, conflict: bool) -> tuple[int, int]:
    """LR.aq, ADDI, SC.rl, BNE through a repaired alias, with or without an external byte write."""
    pa = FIRST + 0x2000 + (0 if width == 4 else 8)
    sector, lane = pa & -32, pa % 32
    s = Machine(dut)
    seed = bytearray(ref.DIRTY[:32])
    s.seed(sector, seed)
    previous = ref.opposite_frame(pa)
    va, _ = frames(s, pa, width, previous, False)
    body = literal(4, va) + literal(9, mmu.MSTATUS_MPRV | mmu.MSTATUS_MPP_S)
    body += literal(10, mmu.make_satp(0, ROOT))
    body += literal(11, 0x202000) + literal(12, mmu.make_pte(pa, 0xC7))
    body += [
        mmu.csrw("satp", 10).word,
        mmu.sfence_vma().word,
        mmu.csrw("mstatus", 9).word,
        load(13, 4, 0, 2 if width == 4 else 3),
        store(12, 11, 0, 3),
        mmu.sfence_vma(4).word,
    ]
    # LR and ADDI end one 64-byte line, SC starts the next, 192 bytes in.
    body += [addi(0, 0, 0)] * (46 - len(body))
    assert len(body) == 46, len(body)
    lr_pc, sc_pc = BOOT + 184, BOOT + 192
    body += [
        atomics.lr(5, 4, width, aq=1).word,
        addi(7, 5, 1),
        atomics.sc(6, 7, 4, width, rl=1).word,
        atomics.branch("bne", 6, 0, -12).word,
        mmu.csrw("mstatus", 0).word,
    ]
    s.hold_read = sc_pc
    await s.start(body)
    await s.wait_for(
        lambda: s.held_read is not None and bool(s.lq.o_reservation_valid.value), 6000
    )
    assert int(s.lq.o_reservation_addr.value) == pa
    if conflict:
        await s.dma(sector, 0x59 << (8 * lane), strobe=1 << lane)
        assert not int(s.lq.o_reservation_valid.value)
        assert not s.retired[sc_pc]
    stop = s.cycle
    s.release()
    await s.finish(PROGRESS_BOUND)
    before = int.from_bytes(seed[lane : lane + width], "little")
    if conflict:
        seed[lane] = 0x59
    after = int.from_bytes(seed[lane : lane + width], "little")
    lrs = [value for _, _, value in s.retired[lr_pc]]
    scs = [value for _, _, value in s.retired[sc_pc]]
    elapsed = s.retired[sc_pc][-1][0] - stop
    final = int.from_bytes(
        (await s.readback(sector, 32))[lane : lane + width], "little"
    )
    if conflict:
        assert len(lrs) == len(scs) == 2, (lrs, scs)
        assert lrs[0] == ref.extend(before, width) and lrs[1] == ref.extend(
            after, width
        )
        assert scs[0] != 0 and scs[1] == 0
    else:
        assert len(lrs) == len(scs) == 1 and scs == [0], (lrs, scs)
    assert 0 < elapsed <= PROGRESS_BOUND, elapsed
    assert final == (after + 1) % (1 << (8 * width)), hex(final)
    seed[lane : lane + width] = final.to_bytes(width, "little")
    assert await s.readback(sector, 32) == seed
    return len(scs), elapsed


@cocotb.test()
async def rva23_atomic_edges(dut: Any) -> None:
    """Run the message-passing matrix and the repaired-reservation cases, then log the counts."""
    challenge_history()
    staggers: tuple[int, ...] = (
        (0, SETTLE) if os.environ.get("FROST_RVA23_EDGES_FULL") else (0,)
    )
    cells = 0
    new_flag = {0: 0, 1: 0}
    failures: list[tuple[str, str]] = []
    for end, lane_name, direction, ordering, stagger in itertools.product(
        (FIRST, LAST), FLAGS, (0, 1), (0, 1), staggers
    ):
        key = f"{end:#x}/{lane_name}/dir{direction}/ord{ordering}/stagger{stagger}"
        try:
            pair = await message_passing(
                dut, end, lane_name, direction, ordering, stagger
            )
        except AssertionError as error:
            failures.append((key, str(error).splitlines()[0][:300]))
            continue
        cells += 1
        new_flag[direction] += pair[0]
        dut._log.info("%s flag=%d payload=%d", key, *pair)
    reservations = []
    for width in (4, 8):
        for conflict in (False, True):
            key = f"LR{width * 8}/conflict={conflict}"
            try:
                reservations.append((key, await reservation(dut, width, conflict)))
            except AssertionError as error:
                failures.append((key, str(error).splitlines()[0][:300]))
    for key, (attempts, elapsed) in reservations:
        dut._log.info("%s attempts=%d progress=%d cycles", key, attempts, elapsed)
    dut._log.info(
        "rva23_atomic_edges: %d message-passing cells, new flag observed in %d (CPU producer) and %d "
        "(peer producer) cells, %d reservation cases, %d failures",
        cells,
        new_flag[0],
        new_flag[1],
        len(reservations),
        len(failures),
    )
    assert not failures, failures
    assert new_flag[0] and new_flag[1], new_flag
