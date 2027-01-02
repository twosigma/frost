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

"""Selection, encoder, model, ordered-log and negative-control checks for the walk epoch suite."""

import os
import shutil
import struct
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests import rva23_common as wire, rva23_walk_epoch as walk
from cocotb_tests.rva23_common import POISON
from cocotb_tests.rva23_order import ALIAS, MASK, Event, Trial, reject
from cocotb_tests.rva23_plan import PLANS, inputs, selection

ROOT = Path(__file__).resolve().parents[1]
APP = "walk_epoch_cross"
TICK = 10_000
KEYS = list(walk.CASES)

# Items retired before each raw take (the probe's path, then the harness' return to M). A trial
# that is not listed retires all of its items before its first take.
BEFORE = {
    "602/0": (0, 1, 1),
    "602/1": (0, 1, 1),
    "603/0": (2, 2, 4, 4),
    "603/1": (2, 2, 4, 4),
    "604/1": (2, 2),
    "605/1": (0, 0),
}


class Labels(dict[str, int]):
    """Hand out distinct word-aligned addresses inside the user text on first use."""

    def __init__(self) -> None:
        """Place the privileged code outside the user text."""
        super().__init__(
            u_begin=0x80001000,
            u_end=0x80002000,
            u_done=0x80001000,
            s_vector=0x80000400,
            m_vector=0x80000500,
            walk_m_entry=0x80000480,
            return_m=0x80000600,
            hop_site=0x80000700,
            hop_resume=0x80000704,
            s_done=0x80000800,
        )
        self.next = 0x80001010

    def __missing__(self, label: str) -> int:
        """Assign the next address."""
        self[label] = self.next
        self.next += 8
        return self[label]


class Fixture:
    """A correct ordered log: only the events the checker consumes, in program order."""

    def __init__(self, key: str) -> None:
        """Start an empty trial."""
        case, phase = (int(part) for part in key.split("/"))
        self.row = wire.Layout(case, phase, 8 * (20 + walk.SIZE[key]))
        self.pc = Labels()
        self.events: list[Event] = []
        self.cycle = 10

    def va(self, label: str | int) -> int:
        """Resolve a label like the checker: user text is reached through the alias."""
        if isinstance(label, int):
            return label
        if label.startswith("S:"):
            return self.pc[label[2:]]
        pc = self.pc[label]
        return pc + ALIAS if self.pc["u_begin"] <= pc < self.pc["u_end"] else pc

    def retire(self, label: str | int, value: int | None = None, gap: int = 3) -> None:
        """One committed instruction."""
        self.cycle += gap
        self.events.append(
            Event(self.cycle, self.cycle * TICK, 0, self.va(label), value)
        )

    def take(self, cause: int, label: str | int) -> None:
        """One raw take."""
        self.cycle += 3
        self.events.append(
            Event(self.cycle, self.cycle * TICK, 2, self.va(label), None, cause)
        )


def good(key: str) -> Trial:
    """Build the correct log of one case from the program order the checker documents."""
    case, f = walk.CASES[key], Fixture(key)
    path = [*case.path, (9, "return_m", 0, "M")]
    before = BEFORE.get(key, (len(case.items),) * len(path))
    done, frames = 0, []
    for (cause, label, tval, how), upto in zip(path, before, strict=True):
        while done < upto:
            name, want = case.items[done]
            if isinstance(want, tuple) and want[0] == "link":
                want = f.va(want[1]) + 4
            f.retire(name, 0 if want == walk.ANY else want)
            done += 1
        f.take(cause, label)
        for vector in walk.VECTOR[how]:
            f.retire(vector)
        frames.append(
            (cause, f.va(label), f.pc[tval[1]] if isinstance(tval, tuple) else tval)
        )
    assert done == len(case.items)
    sv = walk.stack(case.kind, case.p)
    words = [*frames[0], sv["first"], 0, 0, 8, 0x10, 0, 32, *frames[-2], sv["last"]]
    words += [*frames[-1], sv["m"], case.entries, 3]
    assert len(words) == 20
    words += case.words
    for index, label in case.tail.items():
        words[20 + index] = f.va(label)
    return Trial(f.row, struct.pack(f"<{len(words)}Q", *words), f.events, f.pc, [])


def clone(t: Trial, **fields: Any) -> Trial:
    """Mutate a private copy."""
    return replace(t, **fields)


def table() -> tuple[walk.Mem, int, int]:
    """Build a root, a mid-level table and a leaf table that map VA 0x40001000."""
    mem = walk.Mem()
    root, mid, lf = 0x81000000, 0x81001000, 0x81002000
    mem.put(root + 8, walk.leaf(mid) | 1)
    mem.put(mid, walk.leaf(lf) | 1)
    mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF)
    return mem, walk.sat(root, 1), 0x40001000


def faults(
    mem: walk.Mem, satp: int, va: int, access: str = "load", **where: Any
) -> int | None:
    """Return the fault cause, or None when the access translates."""
    try:
        walk.translate(mem, satp, va, access, **where)
    except walk.FaultError as fault:
        return fault.cause
    return None


def test_selection() -> None:
    """The plan, the layout, the wire budget and the slice selector agree."""
    number, routes, requirements, count, size, spike, htif, limit = PLANS[APP]
    if walk.SLICE == 0:
        assert (number, count, size, limit) == (
            walk.NUMBER,
            len(walk.LAYOUT),
            wire.total_bytes(walk.LAYOUT),
            walk.WATCHDOG,
        )
    else:
        assert (number, limit) == (walk.NUMBER, walk.WATCHDOG)
        assert wire.total_bytes(walk.LAYOUT) <= wire.CAPACITY
    assert (spike, htif, routes) == (0, 0, "4679")
    assert requirements.split() == [
        "Ss1p13",
        "Svbare",
        "Sv39",
        "Svade",
        "Ssccptr",
        "Sstvecd",
        "Sstvala",
        "Svinval",
        "Svnapot",
        "Ssnpm",
        "Ssu64xl",
        "C",
        "Zicsr",
        "V",
        "Supm",
    ]
    if walk.SLICE == 0:
        rows = selection(APP)["ordered_inputs"]
        assert rows == inputs(6)
        assert [(r.case, r.phase, r.size) for r in walk.LAYOUT] == [
            (r[0], r[1], r[6]) for r in rows
        ]
    assert (
        set(walk.EXPECTED) == {f"{r.case}/{r.phase}" for r in walk.LAYOUT} == set(KEYS)
    )
    assert all(len(v) == 8 * walk.PORTABLE[k] for k, v in walk.EXPECTED.items())
    assert wire.SLICES[APP] == ("0", "1", "2", "3")
    for good_slice in wire.SLICES[APP]:
        assert wire.select_suite(APP, APP, good_slice)
    for bad in ("4", "-1", "", "00", "x"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, APP, bad)
    for selector in (None, "rva23_u_mem", "unknown"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, selector, "0")
    assert wire.program(APP) is walk
    assert wire.SUITES[APP] == walk.NUMBER == 6
    keys = [(r.case, r.phase) for r in walk.LAYOUT]
    assert len(keys) == len(set(keys))


def test_page_pool() -> None:
    """Every scratch page is distinct, page aligned and inside the pool the wire map allows."""
    assert len(set(walk.PAGES)) == len(walk.PAGES)
    assert all(not p & 4095 and 0x81000000 <= p < 0x84000000 for p in walk.PAGES)
    # The NAPOT group is entries 496..511 of one L0 table and the next page opens another one.
    assert (walk.NB, walk.NN) == (0x401F0000, 0x40200000)
    assert [(walk.NB >> 12) & 511, (walk.NN >> 12) & 511] == [496, 0]
    assert (walk.NB >> 21) & 511 != (walk.NN >> 21) & 511


def test_encoders() -> None:
    """Independent encoders agree with the assembler's output for every site shape used."""
    assert walk.csr(1, "zero", 0x180, "t0") == 0x18029073
    assert walk.csr(2, "t5", 0x180, "zero") == 0x18002F73
    assert walk.csr(1, "sp", 0x340, "sp") == 0x34011173
    assert (walk.sfence(), walk.sfence("zero", "a2")) == (0x12000073, 0x12C00073)
    assert walk.sfence("t2", "a4") == 0x12E38073
    assert (walk.FENCE_I, walk.FENCE_RW) == (0x100F, 0x0330000F)
    assert (walk.jalr("ra", "s1"), walk.jalr("ra", "a1")) == (0x000480E7, 0x000580E7)
    assert (walk.load("t4", "s2"), walk.load("a4", "t0")) == (0x00093E83, 0x0002B703)
    assert walk.load("t4", "a1", 0x7F0) == 0x7F05BE83
    assert (walk.store("s3", "t3"), walk.store("s3", "t3", 32)) == (
        0x01C9B023,
        0x03C9B023,
    )
    assert walk.store("a1", "a2", 0x7F0) == 0x7EC5B823
    assert (walk.vector_memory(0x07, "t5"), walk.vector_memory(0x27, "t6")) == (
        0x020F6407,
        0x020FE427,
    )
    # Every labeled site has a word the encoders produce.
    # Slice 2 adds eight forms: 16 labeled invalidations, 16 bracket words and 5 sites each.
    assert len(walk.WORDS) == 85 + (72 if walk.SLICE == 2 else 0)
    assert all(0 < w < 1 << 32 for w in walk.WORDS.values())


def test_models() -> None:
    """Known answers of the independent translation, WARL and privilege-stack models."""
    assert walk.satp_value(8, 0x3FF, (1 << 44) | 5) == 0x801FF00000000005
    mem, satp, va = table()
    assert walk.translate(mem, satp, va + 0x123, "load") == 0x82000123
    assert walk.translate(mem, 0, va, "fetch") == va  # Bare is the identity
    # Permissions, Svade and the user/supervisor rules.
    lf, user = 0x81002000, 0xDF
    for flags, access, kwargs, cause in (
        (0xCF, "load", {"priv": "U"}, 13),  # U needs the U bit
        (user, "load", {}, 13),  # S needs SUM for a U page
        (user, "load", {"sum_": True}, None),
        (user, "fetch", {"sum_": True}, 12),  # S never fetches a U page
        (0x49, "load", {}, 13),  # execute-only page
        (0x49, "load", {"mxr": True}, None),  # MXR makes it readable
        (0xCB, "store", {}, 15),  # no W
        (0x8F, "load", {}, 13),  # A clear: Svade, no hardware update
        (0x4F, "store", {}, 15),  # D clear
        (0xC5, "load", {}, 13),  # W without R is reserved
        (0xCF | 1 << 54, "load", {}, 13),  # reserved high bit
        (0xCF | 3 << 61, "load", {}, 13),  # PBMT 3 is reserved
        (0xCF | 1 << 63, "load", {}, 13),  # N on a 4 KiB leaf needs nibble 8
    ):
        mem.put(lf + 8, walk.leaf(0x82000000) | flags)
        assert faults(mem, satp, va, access, **kwargs) == cause, (hex(flags), access)
    # Leaf bits 54..60 with YRGE=0: without RVY all seven fault; with RVY bit 58
    # (pte.y) leaves ordinary integer accesses unchanged while 54..57 and 59..60
    # still fault. Non-leaf PTEs reserve bits 54..60, PBMT (62:61) and N (63)
    # in both builds.
    for bit in range(54, 61):
        mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF | (1 << bit))
        for access, fault_cause in (("load", 13), ("store", 15), ("fetch", 12)):
            assert faults(mem, satp, va, access, rvy=False) == fault_cause, (
                bit,
                access,
            )
            want = None if bit == walk.PTE_RVY_LEAF_Y_BIT else fault_cause
            assert faults(mem, satp, va, access, rvy=True) == want, (bit, access)
    for other_bit in (54, 55, 56, 57, 59, 60):
        mem.put(
            lf + 8,
            walk.leaf(0x82000000)
            | 0xCF
            | (1 << walk.PTE_RVY_LEAF_Y_BIT)
            | (1 << other_bit),
        )
        assert faults(mem, satp, va, "load", rvy=True) == 13, other_bit
    mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF)
    mid = 0x81001000
    for bit in range(54, 61):
        mem.put(mid, walk.leaf(lf) | 1 | (1 << bit))
        assert faults(mem, satp, va, "load", rvy=True) == 13, bit
        assert faults(mem, satp, va, "load", rvy=False) == 13, bit
    mem.put(mid, walk.leaf(lf) | 1)
    # A level-0 NAPOT leaf substitutes the low four VPN bits for the PPN nibble.
    mem.put(lf + 8, walk.napot_pte(0x82010000, 0xCF))
    assert walk.translate(mem, satp, va, "load") == 0x82011000
    for low in (7, 9, 0):
        mem.put(lf + 8, walk.napot_pte(0x82010000, 0xCF) ^ (8 ^ low) << 10)
        assert faults(mem, satp, va) == 13, low
    # An N leaf above level 0, and a superpage with a misaligned PPN, fault.
    mem.put(mid, walk.leaf(0x82200000) | 0xCF | 1 << 63)
    assert faults(mem, satp, va) == 13
    mem.put(mid, walk.leaf(0x82001000) | 0xCF)
    assert faults(mem, satp, va) == 13
    mem.put(mid, walk.leaf(0x82200000) | 0xCF)
    assert walk.translate(mem, satp, va + 0x44, "load") == 0x82201044
    # Canonical addresses: bits 63:39 must copy bit 38 even when the slot is mapped.
    root = 0x81000000
    for slot, bad in ((256, 0x4000000000), (255, 0xFFFFFFBFFFFFFFFF), (0, 1 << 39)):
        mem.put(root + 8 * slot, walk.leaf(0x80000000) | 0xCF)
        assert faults(mem, satp, bad) == 13, hex(bad)
    mem.put(root + 8 * 511, walk.leaf(0x80000000) | 0xCF)
    assert walk.translate(mem, satp, 0xFFFFFFFFC0001234, "load") == 0x80001234
    # Pointer masking: copy bit 63 - PMLEN into the tag, only when the length is non-zero.
    assert walk.pmm_address(walk.TAG | walk.PMM_VA, 7) == walk.PMM_VA
    assert walk.pmm_address(walk.TAG | walk.PMM_VA, 0) == walk.TAG | walk.PMM_VA
    assert walk.pmm_address(0xFFFFFFC000000005, 7) == 0xFFFFFFC000000005
    assert walk.pmm_address(0x7E00000000000005, 7) == 5
    # Privilege stack of the hardware, trap by trap.
    sv = walk.stack("u")
    assert (sv["m_before"], sv["first"], sv["m"]) == (
        0x8000000A00006E00,
        0x8000000200006600,
        0x8000000A00006E00,
    )
    sv = walk.stack("s_retry")
    assert (sv["first"], sv["last"], sv["m"]) == (
        0x8000000200006700,
        0x8000000200006700,
        0x8000000A00006F00,
    )
    sv = walk.stack("nested", 1)
    assert sv == {
        "m_before": 0x8000000A00006EA2,
        "s_before": 0x8000000200006622,
        "first": 0x8000000200006620,
        "hop_s": 0x8000000200006620,
        "hop_m": 0x8000000A00006EA0,
        "last": 0x8000000200006620,
        "m": 0x8000000A00006EA0,
    }
    assert (
        walk.mret(walk.BASE_STATUS | walk.MPIE | walk.MPP_MASK | walk.MPRV)[0]
        & walk.MPRV
    )
    assert not walk.mret(walk.BASE_STATUS | walk.MPP_S | walk.MPRV)[0] & walk.MPRV
    assert not walk.sret(walk.BASE_STATUS | walk.MPRV)[0] & walk.MPRV


def test_nonleaf_reserved_pbmt_and_n() -> None:
    """Non-leaf PTEs at root and mid levels reject PBMT 1..3 and N for every access."""
    mem, satp, va = table()
    target = va + 0x128
    for access in ("load", "store", "fetch"):
        for rvy in (True, False):
            assert walk.translate(mem, satp, target, access, rvy=rvy) == 0x82000128
    # Leaves keep accepting PBMT 1 and 2 while still rejecting PBMT 3.
    lf = 0x81002000
    for pbmt in (1, 2):
        mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF | (pbmt << 61))
        for access in ("load", "store", "fetch"):
            assert walk.translate(mem, satp, target, access) == 0x82000128
    mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF | (3 << 61))
    assert faults(mem, satp, target, "load") == 13
    mem.put(lf + 8, walk.leaf(0x82000000) | 0xCF)
    for level_name, entry_addr, next_table in (
        ("root", 0x81000008, 0x81001000),
        ("mid", 0x81001000, 0x81002000),
    ):
        for enc_name, bits in (
            ("pbmt1", 1 << 61),
            ("pbmt2", 2 << 61),
            ("pbmt3", 3 << 61),
            ("n", 1 << 63),
        ):
            mem.put(entry_addr, walk.leaf(next_table) | 1 | bits)
            for access, cause in (("load", 13), ("store", 15), ("fetch", 12)):
                for rvy in (True, False):
                    assert faults(mem, satp, target, access, rvy=rvy) == cause, (
                        level_name,
                        enc_name,
                        access,
                        rvy,
                    )
        mem.put(entry_addr, walk.leaf(next_table) | 1)
        assert walk.translate(mem, satp, target, "load") == 0x82000128


@pytest.mark.skipif(walk.SLICE != 0, reason="models of slice 0 keys")
def test_case_models() -> None:
    """The expected words come from the image, not from constants copied out of the program."""
    roots = walk.CASES["600/0"].words
    assert roots[0] == roots[2] and roots[3] == 0
    assert [roots[4 * n + 3] for n in range(5)] == [
        0,
        walk.sat(walk.rt(1), 1),
        walk.sat(walk.rt(2), 2),
        walk.sat(walk.rt(2), 1),
        0,
    ]
    # The three views disagree on the instruction marker and the data doubleword.
    assert (
        len({roots[4 * n] for n in (0, 1, 2)}) == 3
        and len({roots[4 * n + 1] for n in (0, 1, 2)}) == 3
    )
    # B under A's ASID after the invalidation sees B's page, not A's.
    assert roots[12] == roots[8] and roots[13] == roots[9]
    modes = walk.CASES["600/1"].words
    assert modes[1] >> 60 == 9 and modes[6] >> 60 == 10 and modes[0] == modes[2] == 0
    assert walk.CASES["600/2"].words[0] == walk.sat(walk.rt(1), 1)
    # Svnapot: every subpage of the region is distinct, nibble 8 is not reused.
    visit = walk.CASES["601/0"].words
    assert len({*visit[12:28]}) == 16 and visit[12 + 8] == walk.napot_datum(1, 8)
    change = walk.CASES["601/1"].words
    assert change[24 + 3] == walk.napot_datum(2, 3) != walk.napot_datum(1, 3)
    assert change[40:56] == [walk.napot_pte(walk.NAPOT[2], walk.S_RWX)] * 16
    # Svade: the unrepaired entries are reported unchanged, then repaired consistently.
    for key, bit in (("602/0", 0x40), ("602/1", 0x80)):
        w = walk.CASES[key].words
        assert w[1] == walk.STCE | walk.PBMTE | walk.MENV and w[0] & walk.ADUE
        assert (
            len(set(w[2:18])) == 1 and len(set(w[19:35])) == 1 and w[19] == w[2] | bit
        )
    # The nested trial sees two roots: the first refuses the load, the second serves the new page.
    nested = walk.CASES["603/0"].words
    assert (
        nested[0] == walk.GUARD
        and nested[1] == walk.NEWVAL
        and nested[2] == walk.SENTINEL
    )
    assert nested[5:7] == [13, walk.LOAD_VA] and nested[16] == nested[13]
    # Pointer masking after a root change: PMLEN 7 reads the second root's page, off faults.
    assert walk.CASES["605/0"].words[0] == walk.PYVAL
    assert (
        walk.CASES["605/1"].words[0] == POISON and walk.CASES["605/1"].path[0][0] == 13
    )
    assert nested[1] != nested[2] and nested[1] != walk.SENTINEL


@pytest.mark.parametrize("key", KEYS)
def test_good_fixture(key: str) -> None:
    """The correct log passes the check, the challenges and the projection."""
    t = good(key)
    walk.check(t)
    walk.challenge(t)
    walk.check(t)
    assert (
        walk.project(t)
        == walk.EXPECTED[key]
        == t.data[160 : 160 + 8 * walk.PORTABLE[key]]
    )
    assert walk.takes([t]) == len(t.traps)


@pytest.mark.parametrize("key", KEYS)
def test_each_event_matters(key: str) -> None:
    """Dropping, repeating or altering any consumed event, frame word or case word is rejected."""
    t, case = good(key), walk.CASES[key]
    unchecked = {t.addr(label) for label, want in case.items if want == walk.ANY}
    for i, e in enumerate(t.events):
        reject(walk, t, clone(t, events=t.events[:i] + t.events[i + 1 :]))
        reject(walk, t, clone(t, events=t.events[: i + 1] + t.events[i:]))
        if e.value is not None and e.cause is None and e.pc not in unchecked:
            bent = replace(e, value=(e.value ^ 1) & MASK)
            reject(walk, t, clone(t, events=t.events[:i] + [bent] + t.events[i + 1 :]))
    # The frames and status words the ledger reads, the entry and validity counts, every case word.
    words = {0, 1, 2, 3, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19}
    for word in sorted(words | set(range(20, 20 + len(case.words)))):
        reject(
            walk,
            t,
            clone(t, data=bytes(b ^ (n == 8 * word) for n, b in enumerate(t.data))),
        )
    walk.check(t)


def test_required_controls() -> None:
    """Every control failure the suite owes is raised by the trials that carry it."""
    walk.COVERED.clear()
    for key in KEYS:
        walk.challenge(good(key))
    if walk.SLICE != 0:
        owed = {"frame cause", "entry count", "case word"}
        if walk.SLICE == 2:
            owed |= {
                "nibble 8 for every subpage",
                "stale replica after change",
                "final entry not replaced",
                "second invalidation missing",
                "invalidation bracket not opened",
                "invalidation bracket not closed",
            }
        assert owed == walk.COVERED, sorted(owed ^ walk.COVERED)
        return
    owed = {
        "accept mode 9/10",
        "retained ASID altered",
        "hardware A/D update",
        "repair incomplete",
        "nibble 8 for every subpage",
        "stale replica after change",
        "final entry not replaced",
        "younger trap first",
        "wrong split address",
        "MPRV left set",
        "MPRV cleared by MRET to M",
        "sentinel truncated",
        "wrong permission accepted",
        "good page not read",
    }
    assert owed <= walk.COVERED, sorted(owed - walk.COVERED)
    assert {
        "stale ASID reuse",
        "old root page read",
        "tag not rejected",
    } <= walk.COVERED


@pytest.mark.skipif(walk.SLICE != 0, reason="models of slice 0 keys")
def test_wrong_permission_is_bracketed() -> None:
    """The deliberate wrong-permission trap follows a good access and is itself denied."""
    t, case = good("604/1"), walk.CASES["604/1"]
    assert [label for label, _ in case.items] == ["site_dgood", "site_dstore"]
    assert case.path == [(13, "site_dbad", walk.NB + 3 * 4096 + walk.OFF_DATA, "S")]
    assert [e.pc for e in t.events if e.cause is None][:2] == [
        t.addr("site_dgood"),
        t.addr("site_dstore"),
    ]
    # The denied load never retires: a retirement at its pc is a failure.
    bad = clone(
        t,
        events=[*t.events[:3], Event(99, 99 * TICK, 0, t.addr("site_dbad"), 5)]
        + t.events[3:],
    )
    reject(walk, t, bad)


def test_slice_selector() -> None:
    """The build rejects a missing, empty or out-of-range slice before compiling anything."""
    app = ROOT / "sw/apps" / APP

    def dry(value: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "make",
                "-s",
                "-n",
                "-C",
                str(app),
                "sw.elf",
                f"FROST_RVA23_SLICE={value}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

    for bad in ("4", "-1", "", "0 1", "x"):
        run = dry(bad)
        assert run.returncode and "FROST_RVA23_SLICE" in run.stderr, (bad, run.stderr)
    for slice_id in wire.SLICES[APP]:
        assert dry(slice_id).returncode == 0, slice_id


def test_linked(tmp_path: Path) -> None:
    """Audit the linked layouts of the selected slice, including the assembler-encoded probe words."""
    if not shutil.which("riscv64-linux-gcc") and not os.environ.get("CI"):
        pytest.skip("requires the pinned cross compiler")
    for folder in ("common", "lib"):
        (tmp_path / folder).symlink_to(ROOT / "sw" / folder)
    for key in wire.SUITES:
        shutil.copytree(
            ROOT / "sw/apps" / key,
            tmp_path / "apps" / key,
            ignore=shutil.ignore_patterns("sw.*", "build", "*.mem", ".frost*"),
        )
    app = tmp_path / "apps" / APP
    for tier in ("bram", "ddr"):
        subprocess.run(
            [
                "make",
                "-s",
                "sw.elf",
                "MEM_CONFIG=" + tier,
                f"FROST_RVA23_SLICE={walk.SLICE}",
            ],
            cwd=app,
            check=True,
            timeout=60,
        )
        image = wire.Image(app / "sw.elf")
        image.check_map(walk.NUMBER, walk.SLICE)
        walk.audit(image)
        image.pc["rva23_suite"] = 0
        with pytest.raises(AssertionError):
            image.check_map(walk.NUMBER, walk.SLICE)


# ---------------------------------------------------------------------------------------------
# Slices 1 to 3. Each positive slice is checked with this whole file again, selected through the
# environment exactly as a manual run selects it.
# ---------------------------------------------------------------------------------------------
@pytest.mark.skipif(walk.SLICE != 1, reason="slice 1 models")
def test_slice_one_models() -> None:
    """ASID readbacks keep nine bits; the canonical edges and leaf sizes follow the page image."""
    for p, (a1, a2, a3, _) in enumerate(walk.ASIDS):
        words = walk.CASES[f"610/{p}"].words
        assert [words[4 * n + 3] for n in range(5)] == [
            0,
            walk.sat(walk.rt(1), a1),
            walk.sat(walk.rt(2), a2),
            walk.sat(walk.rt(2), a3),
            0,
        ]
        assert words[4 * 3 + 1] == walk.view_datum(2)  # B after the ASID fence, never A
    # Only nine ASID bits exist: 0xfe01 and 0x8002 read back as 1 and 2.
    assert walk.CASES["610/2"].words[7] == walk.CASES["610/2"].words[7] & ~(0x7F << 53)
    assert walk.sat(walk.rt(1), 0xFE01) == walk.sat(walk.rt(1), 1)
    assert walk.sat(walk.rt(2), 0x8002) == walk.sat(walk.rt(2), 2)
    cases = {p: walk.CASES[f"611/{p}"] for p in range(len(walk.EDGE_VA))}
    ok = {p for p, c in cases.items() if c.path[0][0] == 8}
    assert ok == {0, 1, 2, 6, 8}
    assert [cases[p].words[0] for p in (0, 1, 2)] == [
        walk.edge_mark(n) for n in range(3)
    ]
    assert cases[6].words[0] == cases[8].words[0] == walk.view_datum(0)
    for p in set(cases) - ok:
        assert cases[p].words[0] == POISON and cases[p].path[0][2] == walk.EDGE_VA[p]
    satp = walk.sat(walk.rt(walk.EDGE_ROOT), 1)
    # The two non-canonical neighbors would translate if the sign extension were not checked.
    for bad, canonical in (
        (0x4000000000, 0xFFFFFFC000000000),
        (0xFFFFFFBFFFFFFFF8, 0x3FFFFFFFF8),
    ):
        assert faults(walk.IMAGE, satp, bad, "load", priv="U") == 13
        assert faults(walk.IMAGE, satp, canonical, "load", priv="U") is None
    for slot in (255, 256, 511, 3, 5, 7):
        assert walk.IMAGE.get(walk.rt(walk.EDGE_ROOT) + 8 * slot) & 1
    # The harness maps the user-text alias in root slot 4 (BRAM) or 6 (DDR): an edge must not reuse it.
    assert {(va >> 30) & 511 for va in walk.EDGE_VA}.isdisjoint({4, 6})
    assert all(
        walk.IMAGE.get(walk.rt(walk.EDGE_ROOT) + 8 * slot) == 0 for slot in (4, 6)
    )


@pytest.mark.skipif(walk.SLICE != 2, reason="slice 2 models")
def test_slice_two_models() -> None:
    """Every form fences as its own encoding says, on both sides of the replacement."""
    assert walk.SFENCE_W_INVAL == 0x18000073 and walk.SFENCE_INVAL_IR == 0x18100073
    assert walk.sinval("t2", "a4") == 0x16E38073 and walk.sinval() == 0x16000073
    assert walk.sinval("zero", "a4") == 0x16E00073 and walk.sinval("t2") == 0x16038073
    assert walk.sfence() == 0x12000073 and walk.sfence("t2", "a4") == 0x12E38073
    for form in range(walk.INVAL_FORMS):
        for back in range(2):
            case = walk.CASES[f"620/{2 * form + back}"]
            count = Counter(label for label, _ in case.items)
            per = 16 if form in walk.INVAL_PER_ADDRESS else 1
            for n in (1, 2):
                assert count[f"S:site_ib_{form}_{n}"] == per
                bracket = 1 if form >= 4 else 0
                assert count.get(f"S:site_ia_{form}_{n}", 0) == bracket
                assert count.get(f"S:site_ic_{form}_{n}", 0) == bracket
            first, second = (2, 1) if back else (1, 2)
            assert case.words[1] == walk.napot_datum(first, 0)  # before the change
            assert case.words[13] == walk.napot_datum(second, 0)  # after it
            assert case.words[24:40] == [walk.napot_datum(second, i) for i in range(16)]
            assert (
                case.words[40:56]
                == [walk.napot_pte(walk.NAPOT[second], walk.S_RWX)] * 16
            )
    assert len(walk.CASES) == 17 and walk.SIZE["620/15"] == 56
    last = walk.CASES["621/0"]
    assert last.kind == "u" and last.words[0] == walk.SENTINEL and last.path[0][0] == 8


def test_simulation_rvy_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The walk-epoch checker follows the same RVY build selection as Verilator."""
    assert walk.simulation_rvy_enabled({}) is True
    assert walk.simulation_rvy_enabled({"FROST_RVY": "1"}) is True
    assert walk.simulation_rvy_enabled({"FROST_RVY": "0"}) is False
    assert (
        walk.simulation_rvy_enabled(
            {
                "FROST_VERILATOR_EXTRA_ARGS": (
                    "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
                )
            }
        )
        is True
    )
    assert (
        walk.simulation_rvy_enabled(
            {"FROST_VERILATOR_EXTRA_ARGS": "-DFROST_RVY=1 -DFROST_RVY_HYBRID=1"}
        )
        is True
    )
    with pytest.raises(ValueError, match="conflicts"):
        walk.simulation_rvy_enabled(
            {
                "FROST_RVY": "0",
                "FROST_VERILATOR_EXTRA_ARGS": (
                    "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
                ),
            }
        )
    with pytest.raises(ValueError, match="FROST_RVY_HYBRID=1"):
        walk.simulation_rvy_enabled(
            {"FROST_VERILATOR_EXTRA_ARGS": "+define+FROST_RVY=1"}
        )
    with pytest.raises(ValueError, match="0 or 1"):
        walk.simulation_rvy_enabled({"FROST_RVY": "2"})
    with pytest.raises(ValueError, match="FROST_RVY=0 or 1"):
        walk.simulation_rvy_enabled({"FROST_RVY_HYBRID": "1"})
    for var in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(var, raising=False)
    assert walk.simulation_rvy_enabled() is True
    monkeypatch.setenv("FROST_RVY", "0")
    assert walk.simulation_rvy_enabled() is False
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS", "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
    )
    with pytest.raises(ValueError, match="conflicts"):
        walk.simulation_rvy_enabled()
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS")
    monkeypatch.setenv("FROST_RVY", "")
    with pytest.raises(ValueError, match="0 or 1"):
        walk.simulation_rvy_enabled()
    monkeypatch.delenv("FROST_RVY")
    monkeypatch.setenv("FROST_RVY_HYBRID", "1")
    with pytest.raises(ValueError, match="FROST_RVY=0 or 1"):
        walk.simulation_rvy_enabled()


def test_slice_three_rvy_leaf_bit_58_both_builds() -> None:
    """Slice 3 case 630/13 (leaf bit 58) tracks the RVY build while other bits still fault."""
    cases_rvy = walk.build_cases(3, rvy=True)
    cases_off = walk.build_cases(3, rvy=False)
    assert set(cases_rvy) == set(cases_off)
    # Only variant 13 (bit 58 = pte.y) differs between the two builds.
    for key in cases_rvy:
        if key == "630/13":
            assert cases_rvy[key].words == [
                walk.VAR_MARK,
                walk.sat(walk.rt(0), 1),
                walk.MENV,
                POISON,
            ]
            assert cases_rvy[key].items == [
                ("site_tag_load", walk.VAR_MARK),
                ("site_tag_store", None),
            ]
            assert cases_rvy[key].path == [(8, "u_done", 0, "S")]
            assert cases_off[key].words == [
                POISON,
                walk.sat(walk.rt(0), 1),
                walk.MENV,
                POISON,
            ]
            assert cases_off[key].items == []
            assert cases_off[key].path == [(13, "site_tag_load", walk.var_va(13), "S")]
        else:
            assert cases_rvy[key] == cases_off[key], key
    # Every other leaf bit 54..60 (variants 9..12, 14..15) still faults in both builds.
    for v in (9, 10, 11, 12, 14, 15):
        for cases in (cases_rvy, cases_off):
            case = cases[f"630/{v}"]
            assert case.words[0] == POISON
            assert case.path == [(13, "site_tag_load", walk.var_va(v), "S")]


@pytest.mark.skipif(walk.SLICE != 3, reason="slice 3 models")
def test_slice_three_models() -> None:
    """Exactly the variants the selected build accepts read the marker; every other one faults."""
    assert walk.RVY is walk.simulation_rvy_enabled()
    reads = {
        v for v in range(len(walk.VAR_FLAGS)) if walk.CASES[f"630/{v}"].path[0][0] == 8
    }
    expected_reads = {0, 1, 2, 4, 13, 18, 19} if walk.RVY else {0, 1, 2, 4, 18, 19}
    assert reads == expected_reads
    for v in set(range(len(walk.VAR_FLAGS))) - reads:
        case = walk.CASES[f"630/{v}"]
        assert case.words[0] == POISON and case.path == [
            (13, "site_tag_load", walk.var_va(v), "S")
        ]
    assert [walk.CASES[f"630/{v}"].words[0] for v in sorted(reads)] == [
        walk.VAR_MARK
    ] * len(reads)
    assert [f >> 54 & 0x7F for f in walk.VAR_FLAGS[9:16]] == [1 << i for i in range(7)]
    # Negative controls: the opposite build's outcome for 630/13 (bit 58) and a
    # succeeding 630/12 (bit 57) must both be rejected by the active checker.
    t58 = good("630/13")
    opposite_58 = walk.words_with(t58, w0=POISON if walk.RVY else walk.VAR_MARK)
    reject(walk, t58, opposite_58, "words")
    t57 = good("630/12")
    reject(walk, t57, walk.words_with(t57, w0=walk.VAR_MARK), "words")
    for p in range(4):
        words = walk.CASES[f"631/{p}"].words
        assert words[0] == walk.VAR_MARK
        assert words[2] == walk.MENV | (2 if p < 2 else 3) << 32


@pytest.mark.skipif(walk.SLICE != 0, reason="the child runs select their own slice")
@pytest.mark.parametrize(
    ("slice_id", "rvy_setting"),
    ((1, None), (2, None), (3, None), (3, "0")),
)
def test_each_positive_slice_passes_its_own_checks(
    slice_id: int, rvy_setting: str | None
) -> None:
    """Run this file again with each slice (and both RVY builds for slice 3) from the environment."""
    child_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_VERILATOR_EXTRA_ARGS")
    }
    child_env["FROST_RVA23_SLICE"] = str(slice_id)
    if rvy_setting is not None:
        child_env["FROST_RVY"] = rvy_setting
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-x",
            "-p",
            "no:cacheprovider",
            str(Path(__file__).resolve()),
            "-k",
            "not test_linked and not test_slice_selector",
        ],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=900,
        cwd=ROOT,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1500:]
