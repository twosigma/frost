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

"""Selection, encoder, ordered-log and negative-control checks for the DMA progress suite."""

import struct
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_rva23_u_state import linked
from cocotb_tests import rva23_common as wire, rva23_dma_progress as dma
from cocotb_tests.rva23_common import POISON
from cocotb_tests.rva23_order import ALIAS, MASK, Event, Trial, pack, reject
from cocotb_tests.rva23_plan import PLANS, inputs, selection

ROOT = Path(__file__).resolve().parents[1]
APP = "rva23_dma_progress"
TICK = 10_000
MIP_ALL = dma.MIP_ALL


def expected_projection(t: Trial) -> bytes:
    """Build the portable bytes for the fixture's case, regardless of active slice."""
    case, phase = t.row.case, t.row.phase
    return pack(*dma.masked(case, dma.expected_words(case, phase)))


class Labels(dict[str, int]):
    """Hand out distinct word-aligned addresses inside the user text on first use."""

    def __init__(self) -> None:
        """Place the privileged vectors outside the user text."""
        super().__init__(
            u_begin=0x80001000,
            u_end=0x80002000,
            u_done=0x80001000,
            s_vector=0x80000400,
            m_vector=0x80000500,
            return_m=0x80000600,
            s_done=0x80000700,
        )
        self.next = 0x80001010

    def __missing__(self, label: str) -> int:
        """Assign the next address; markers are consecutive words."""
        if label.startswith(("site_cs", "site_cu")) and label[7:].isdigit():
            base = label[:7]
            for k in range(dma.MARKERS):
                self[f"{base}{k}"] = self.next + 4 * k
            self.next += 4 * dma.MARKERS + 16
            return self[label]
        self[label] = self.next
        self.next += 8
        return self[label]


class Fixture:
    """A correct ordered log: only the events the checker consumes, in program order."""

    def __init__(self, case: int, phase: int) -> None:
        """Start an empty trial."""
        self.row = wire.Layout(case, phase, dma.RECORD)
        self.pc = Labels()
        self.events: list[Event] = []
        self.soc: list[Any] = []
        self.cycle = 10
        self.frames: list[tuple[int, int, int, int]] = []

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

    def trap(
        self, cause: int, label: str | int, tval: int = 0, status: int = 0
    ) -> None:
        """One raw take, followed by the vector the take must reach."""
        self.cycle += 3
        self.events.append(
            Event(self.cycle, self.cycle * TICK, 2, self.va(label), None, cause)
        )
        self.retire("m_vector" if cause == 9 else "s_vector")
        if cause != 9:
            self.frames.append((cause, self.va(label), tval, status))

    def add(self, kind: str, a: Any, b: Any, step: int = 1) -> None:
        """One sampled device event."""
        self.cycle += step
        self.soc.append((self.cycle, self.cycle * TICK, kind, a, b))

    def write(self, addr: int, strobe: int, data: int) -> None:
        """Record an accepted write request, its data and its response."""
        self.cycle += 1
        self.soc.append((self.cycle, self.cycle * TICK, "W", addr, 0))
        self.soc.append((self.cycle, self.cycle * TICK, "D", strobe, data))
        self.add("B", None, 0, 2)

    def engine(self, mode: int, status_pa: int, done: int, ack: bool = False) -> None:
        """Programming, start, a two-line fill, the status word and completion."""
        for offset, data in (
            (8, 0),
            (12, dma.PAY + dma.FILL),
            (16, 64),
            (20, mode),
            (24, dma.PATTERN),
            (28, status_pa),
            (32, dma.STATUS),
            (0, 1),
        ):
            self.add("reg", offset, data)
        self.add("ctrl", 1, 2)
        for n in (0, 1):
            word = sum((dma.PATTERN + 8 * n + i) << (32 * i) for i in range(8))
            self.write(dma.PAY + dma.FILL + 32 * n, 0xFFFFFFFF, word)
        lane = (status_pa >> 2) & 7
        self.write(status_pa & ~31, 0xF << (4 * lane), dma.STATUS << (32 * lane))
        self.add("ctrl", done, 2)

    def acknowledge(self) -> None:
        """Record the acknowledge register write and the status falling to idle."""
        self.add("reg", 4, 1)
        self.add("ctrl", 0, 2)

    def finish(self, supervisor: bool, user: bool = False) -> Trial:
        """Close with the probe's last trap and the harness' return to machine mode."""
        if user:
            self.trap(8, "u_done", 0, 0)
        else:
            self.trap(3, "S:s_done", self.pc["s_done"], 0x100)
        self.trap(9, "return_m")
        first, last = self.frames[0], self.frames[-1]
        words = [*first, *[POISON] * 6, *last, 9, self.va("return_m"), 0, 0x800]
        words += [len(self.frames), 0]
        case_words = dma.expected_words(self.row.case, self.row.phase)
        if self.row.case in (502, 503, 530, 531):
            for k in range(3):
                case_words[16 + 12 * k + 1] = self.frames[k][1]
        words += case_words
        return Trial(
            self.row,
            struct.pack(f"<{len(words)}Q", *words),
            self.events,
            self.pc,
            self.soc,
        )


def handoff(case: int, phase: int) -> Trial:
    """DMA to CPU handoff: warm, retarget, start, poll, check, 16 loads, status, readbacks."""
    f = Fixture(case, phase)
    q = dma.handoff_words(case, phase)
    lane, mode, relaxed = dma.handoff_shape(case, phase)
    name = "handoff_rx" if relaxed else "handoff"
    f.retire(f"S:site_warma_{name}", q[0])
    f.retire(f"S:site_warmb_{name}", q[1])
    for step in ("warmp0", "warmp1", "pte", "sfence", "dirty", "gold", "gnew", "start"):
        f.retire(f"S:site_{step}_{name}")
    f.retire(f"S:site_poll_{name}", 0)
    f.engine(mode, dma.FLGN + dma.FLAG + lane, 2)
    f.retire(f"S:site_poll_{name}", dma.STATUS_SX)
    if relaxed:
        f.retire(f"S:site_rfence_{name}")
    f.retire(f"S:site_check_{name}")
    for i in range(16):
        f.retire(f"S:site_pl{i}_{name}", dma.PATTERN + i)
    f.retire(f"S:site_ctrl_{name}", 2)
    f.acknowledge()
    f.retire(f"S:site_ack_{name}")
    f.retire(f"S:site_rb_old_{name}", q[6])
    f.retire(f"S:site_rb_new_{name}", q[7])
    f.retire(f"S:site_rb_nb_{name}", q[24])
    return f.finish(True)


def lrsc(case: int, phase: int) -> Trial:
    """Build a log where the first LR faults, the handler repairs the leaf and the pair retires once."""
    f = Fixture(case, phase)
    q = dma.lrsc_words(case, phase)
    name = "d" if phase else "w"
    f.trap(13, f"S:site_lr_{name}", dma.va(6) + dma.LRPOS, 0x100)
    if case == 520:
        f.trap(dma.STI, f"S:site_lr_{name}", 0, 0x120)
    f.retire(f"S:site_lr_{name}", q[0])
    f.retire(f"S:site_sc_{name}", q[2])
    return f.finish(True)


def rendezvous(
    case: int, phase: int, positions: tuple[int, int, int] = (0, 0, 0)
) -> Trial:
    """Build a log with a counted wrap, the engine, the timer, three pending sources and three takes."""
    f = Fixture(case, phase)
    user = case == 503 or (case == 530 and phase == 2)
    kind = "u" if user else "s"
    pre = "" if user else "S:"
    status = 0x20 if user else 0x120
    for i in range(9, -1, -1):
        f.retire("S:site_wrap", i)
        f.retire("S:site_wrap_b")
    f.retire("S:site_rstart")
    if (case, phase) != (530, 1):
        f.retire("S:site_stimecmp")
    f.engine(dma.MODE_IRQ, dma.FLGN + dma.FLAG, 10)
    f.retire("S:site_rpoll", 0)  # a retired CSR read carries no value in the trace
    f.retire("S:site_stopei", 0)
    marker = lambda k: f"{pre}site_c{kind}{k}"  # noqa: E731
    f.trap(dma.SEI, marker(positions[0]), 0, status)
    f.acknowledge()
    f.trap(dma.STI, marker(positions[1]), 0, status)
    f.trap(dma.LCOFI, marker(positions[2]), 0, status)
    for k in range(dma.MARKERS):
        f.retire(marker(k), k + 1)
    return f.finish(not user, user)


def good(case: int, phase: int) -> Trial:
    """Build the correct log of one case."""
    if case in (500, 510):
        return handoff(case, phase)
    if case in (501, 520, 521):
        return lrsc(case, phase)
    return rendezvous(case, phase)


ROWS = [(r.case, r.phase) for n in range(4) for r in dma.layout(n)]


def clone(t: Trial, **fields: Any) -> Trial:
    """Mutate a private copy."""
    return replace(t, **fields)


def test_selection() -> None:
    """The plan, the layout, the wire budget and the slice selector agree."""
    number, routes, requirements, count, size, spike, htif, limit = PLANS[APP]
    assert (number, count, size, limit) == (
        dma.NUMBER,
        len(dma.layout(0)),
        wire.total_bytes(dma.layout(0)),
        dma.WATCHDOG,
    )
    assert (spike, htif, routes) == (0, 0, "1468")
    assert requirements.split() == ["Sstc", "A", "Ziccamoa", "Ziccrse", "Zihpm"]
    rows = selection(APP)["ordered_inputs"]
    assert rows == inputs(5)
    assert [(r.case, r.phase, r.size) for r in dma.layout(0)] == [
        (r[0], r[1], r[6]) for r in rows
    ]
    assert set(dma.EXPECTED) == {f"{r.case}/{r.phase}" for r in dma.layout(dma.SLICE)}
    assert all(len(v) == 8 * dma.CASE for v in dma.EXPECTED.values())
    for slice_id in "0123":
        assert wire.select_suite(APP, APP, slice_id)
        assert wire.total_bytes(dma.layout(int(slice_id))) <= wire.CAPACITY
    for bad in ("4", "", "00", "x"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, APP, bad)
    for selector in (None, "rva23_u_mem", "unknown"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, selector, "0")
    assert wire.program(APP) is dma
    keys = [(r.case, r.phase) for s in range(4) for r in dma.layout(s)]
    assert len(keys) == len(set(keys))


def test_encoders() -> None:
    """Independent encoders agree with known encodings of the probe's atomics and loads."""
    assert dma.amo(8, 1, 0, 2, 5, 9, 0) == 0x4404A2AF  # amoor.w.aq t0, zero, (s1)
    assert dma.amo(2, 1, 0, 2, 5, 9, 0) == 0x1404A2AF  # lr.w.aq t0, (s1)
    assert dma.amo(2, 1, 0, 3, 5, 9, 0) == 0x1404B2AF  # lr.d.aq t0, (s1)
    assert dma.amo(3, 0, 1, 2, 7, 9, 6) == 0x1A64A3AF  # sc.w.rl t2, t1, (s1)
    assert dma.amo(3, 0, 1, 3, 7, 9, 6) == 0x1A64B3AF  # sc.d.rl t2, t1, (s1)
    assert dma.itype(0x03, 2, 6, 21, 60) == 0x03CAA303  # lw t1, 60(s5)
    assert dma.stype(2, 22, 5) == 0x005B2023  # sw t0, 0(s6)
    assert dma.stype(3, 19, 20) == 0x0149B023  # sd s4, 0(s3)
    assert dma.WORDS["site_sfence_handoff"] == 0x12048073  # sfence.vma s1, zero
    assert dma.WORDS["site_stimecmp"] == 0x14D01073
    assert dma.WORDS["site_stopei"] == 0x15C02373  # csrr t1, stopei
    assert dma.WORDS["site_sret"] == 0x10200073
    assert dma.WORDS["site_cs0"] == 0x001F8F93


def test_models() -> None:
    """Properties of the independent byte models that every handoff and round relies on."""
    for g, p in ((500, 0), (500, 1), (510, 0), (510, 1), (510, 2), (510, 3)):
        q = dma.handoff_words(g, p)
        lane, mode, relaxed = dma.handoff_shape(g, p)
        # The old page is never written; the status word lands in the polled half only.
        assert q[2] == q[6] == q[28] == q[30] == dma.OLD_FLAG
        assert q[3] ^ q[7] == dma.STATUS << (32 * (lane // 4))
        assert q[0] == q[1] and q[4] == dma.STATUS_SX
        assert q[7] == q[27] == q[29]
        assert q[8:24] == [dma.PATTERN + i for i in range(16)]
        assert q[24] == q[31] == dma.DIRTY
    assert dma.handoff_words(500, 0)[0] != dma.handoff_words(500, 1)[0]
    for p in (0, 1):
        q = dma.lrsc_words(501, p)
        assert q[1] == q[0] + 1 & MASK or p == 0
        assert q[2] == 0 and q[4] == dma.LAST
    assert dma.lrsc_words(501, 0)[3] >> 32 == dma.GUARD
    for g in (502, 503):
        q = dma.round_words(g, 0)
        assert [q[16 + 12 * k] for k in range(3)] == [dma.SEI, dma.STI, dma.LCOFI]
        assert [q[16 + 12 * k + 3] for k in range(3)] == [
            0x120 if g == 502 else 0x20
        ] * 3
        assert q[16 + 4] == MIP_ALL and q[0] == MIP_ALL
    assert dma.round_words(531, 0)[22] == 0x30001 and dma.round_words(531, 0)[2] == 0


@pytest.mark.parametrize("case,phase", ROWS)
def test_good_fixture(case: int, phase: int) -> None:
    """The correct log passes the check, the challenges and the projection."""
    t = good(case, phase)
    dma.check(t)
    dma.challenge(t)
    dma.check(t)
    projection = dma.project(t)
    assert projection == expected_projection(t)
    assert len(projection) == 8 * dma.CASE


# Retirements of an unbounded loop: dropping or repeating one leaves a legal log.
LOOPS = ("site_poll", "site_ctrl", "site_rpoll")


@pytest.mark.parametrize("case,phase", ROWS)
def test_each_event_matters(case: int, phase: int) -> None:
    """Dropping, repeating or altering any consumed event or case word is rejected."""
    t = good(case, phase)
    for i, e in enumerate(t.events):
        loop = any(
            e.pc == t.addr(f"S:{n}_{s}")
            for n in LOOPS
            for s in ("handoff", "handoff_rx", "")
        )
        loop = loop or e.pc == t.addr("S:site_rpoll")
        csr_read = (
            e.pc in (t.addr("S:site_rpoll"), t.addr("S:site_stopei"))
            if t.key[:3] in ("502", "503", "530", "531")
            else False
        )
        if not loop:
            reject(dma, t, clone(t, events=t.events[:i] + t.events[i + 1 :]))
            reject(dma, t, clone(t, events=t.events[: i + 1] + t.events[i:]))
        if (
            e.value is not None
            and e.cause is None
            and not csr_read
            and not (loop and e.value in (0, MIP_ALL))
        ):
            bent = replace(e, value=(e.value ^ 1) & MASK)
            reject(dma, t, clone(t, events=t.events[:i] + [bent] + t.events[i + 1 :]))
    # Every case word, including each saved interrupt PC, and the frame words the ledger reads.
    flips = {w: 0 for w in (0, 1, 2, 10, 11, 12, 14, 15, 16, 18)} | {3: 1, 13: 1, 17: 1}
    flips |= {w: 0 for w in range(20, len(t.words))}
    masks = {3: 0x100, 13: 0x100, 17: 0x800}
    for word in flips:
        data = bytearray(t.data)
        mask = masks.get(word, 1)
        data[8 * word + (mask >> 8 and 1)] ^= mask & 0xFF or mask >> 8
        reject(dma, t, clone(t, data=bytes(data)))
    dma.check(t)


DEVICE = (500, 510, 502, 503, 530, 531)


@pytest.mark.parametrize("case,phase", [r for r in ROWS if r[0] in DEVICE])
def test_each_device_event_matters(case: int, phase: int) -> None:
    """Every register write, accepted request, response and status edge is part of the contract."""
    t = good(case, phase)
    for i, x in enumerate(t.soc):
        reject(dma, t, clone(t, soc=t.soc[:i] + t.soc[i + 1 :]))
        if x[2] != "D":
            reject(dma, t, clone(t, soc=t.soc[: i + 1] + t.soc[i:]))
        fields = [3] if x[2] not in ("B",) else []
        fields += [4] if x[2] in ("reg", "W", "D", "B") or x[3] in (2, 10) else []
        for field in fields:
            if x[2] == "ctrl" and field == 4:
                continue
            flip = 1
            if x[2] == "D" and field == 4 and x[3] != 0xFFFFFFFF:
                flip = 1 << (8 * ((x[3] & -x[3]).bit_length() - 1))
            bent = x[:field] + (x[field] ^ flip,) + x[field + 1 :]
            reject(dma, t, clone(t, soc=t.soc[:i] + [bent] + t.soc[i + 1 :]))
    reject(dma, t, clone(t, soc=[]))


def test_stray_device_traffic() -> None:
    """A probe that must not start the engine rejects any coherent request in its window."""
    for case, phase in ((501, 0), (501, 1), (520, 0), (521, 1)):
        t = good(case, phase)
        reject(dma, t, clone(t, soc=[(5, 50_000, "R", 0x81000000, 0)]))


def move(t: Trial, label: str, delta: int, which: int = -1) -> Trial:
    """Shift the time of one retirement of a supervisor label."""
    pc = t.addr(label)
    hits = [i for i, e in enumerate(t.events) if e.pc == pc and e.cause is None]
    i = hits[which]
    moved = list(t.events)
    moved[i] = replace(moved[i], time=moved[i].time + delta)
    return clone(t, events=moved)


@pytest.mark.parametrize("case,phase", [(500, 0), (500, 1), (510, 2), (510, 3)])
def test_handoff_controls(case: int, phase: int) -> None:
    """The negative controls the flag-before-payload contract needs."""
    t = good(case, phase)
    name = "handoff_rx" if dma.handoff_shape(case, phase)[2] else "handoff"
    # A flag observation that precedes the engine's status write.
    reject(dma, t, move(t, f"S:site_poll_{name}", -(10**9)), "flag observed")
    # A payload load that precedes the observation of the flag.
    reject(dma, t, move(t, f"S:site_pl0_{name}", -(10**9)), "payload early")
    # Stale payload beside a fresh flag: any one word at its old value.
    for i in (0, 7, 15):
        words = list(t.words)
        words[20 + 8 + i] = POISON
        reject(dma, t, clone(t, data=struct.pack(f"<{len(words)}Q", *words)))
    # The flag lane is polled on the wrong side, a neighbour is clobbered, the old page changes.
    for index in (4, 6, 7, 24, 27, 28, 29, 30, 31):
        words = list(t.words)
        words[20 + index] ^= 0x100
        reject(dma, t, clone(t, data=struct.pack(f"<{len(words)}Q", *words)))
    # Two status writes, a status write with the wrong strobe, and a status that arrives first.
    status = next(x for x in t.soc if x[2] == "W" and x[3] == dma.FLGN + 0x20)
    index = t.soc.index(status)
    twice = t.soc[: index + 3] + t.soc[index : index + 3] + t.soc[index + 3 :]
    reject(dma, t, clone(t, soc=twice))
    strobe = t.soc[index + 1]
    wrong = (
        *strobe[:3],
        strobe[3] << 4 if strobe[3] < 1 << 28 else strobe[3] >> 4,
        strobe[4],
    )
    reject(dma, t, clone(t, soc=t.soc[: index + 1] + [wrong] + t.soc[index + 2 :]))
    early = t.soc[index : index + 3] + t.soc[:index] + t.soc[index + 3 :]
    reject(dma, t, clone(t, soc=early))
    # The engine acknowledged before it reported completion.
    ack = next(i for i, x in enumerate(t.soc) if x[2] == "reg" and x[3] == 4)
    done = next(i for i, x in enumerate(t.soc) if x[2] == "ctrl" and x[3] == 2)
    swapped = list(t.soc)
    swapped[ack], swapped[done] = (
        (t.soc[done][0], t.soc[done][1]) + t.soc[ack][2:],
        (t.soc[ack][0], t.soc[ack][1]) + t.soc[done][2:],
    )
    reject(dma, t, clone(t, soc=swapped))


@pytest.mark.parametrize("case,phase", [(501, 0), (501, 1), (520, 0), (521, 1)])
def test_restart_controls(case: int, phase: int) -> None:
    """The fault never retires the LR; the restart retires once, with the repaired value."""
    t = good(case, phase)
    name = "d" if phase else "w"
    lr = t.addr(f"S:site_lr_{name}")
    early = [
        replace(e, cycle=1, time=1) if e.pc == lr and e.cause is None else e
        for e in t.events
    ]
    reject(dma, t, clone(t, events=early))
    twice = [
        x
        for e in t.events
        for x in ((e, e) if e.pc == lr and e.cause is None else (e,))
    ]
    reject(dma, t, clone(t, events=twice))
    # The wrong page repaired, a failed SC, and a wrong fault address.
    for index in (0, 1, 2, 3, 4, 6):
        words = list(t.words)
        words[20 + index] ^= 1
        reject(dma, t, clone(t, data=struct.pack(f"<{len(words)}Q", *words)))
    words = list(t.words)
    words[2] = words[12] = 0 if case == 501 and False else words[2] ^ 8
    reject(dma, t, clone(t, data=struct.pack(f"<{len(words)}Q", *words)))


@pytest.mark.parametrize("case,phase", [(502, 0), (503, 1), (530, 2), (531, 0)])
def test_rendezvous_controls(case: int, phase: int) -> None:
    """Delivery before the SRET, a wrong order, a stale claim and an unowned acknowledge fail."""
    t = good(case, phase)
    user = case == 503 or (case == 530 and phase == 2)
    probe = t.addr("S:site_stopei")
    index = next(i for i, e in enumerate(t.events) if e.pc == probe)
    first = next(i for i, e in enumerate(t.events) if e.cause is not None)
    early = list(t.events)
    early[first] = replace(early[first], cycle=t.events[index].cycle - 1)
    reject(dma, t, clone(t, events=early), "delivery before the SRET")
    # The second and third marker position must not move backwards.
    back = good(case, phase)
    traps = [i for i, e in enumerate(back.events) if e.cause is not None]
    swapped = list(back.events)
    swapped[traps[0]] = replace(swapped[traps[0]], cause=dma.STI)
    swapped[traps[1]] = replace(swapped[traps[1]], cause=dma.SEI)
    reject(dma, back, clone(back, events=swapped), "raw")
    # An interrupt taken while the engine is still busy.
    done = next(i for i, x in enumerate(t.soc) if x[2] == "ctrl" and x[3] == 10)
    late = list(t.soc)
    late[done] = (t.soc[done][0], 10**12) + t.soc[done][2:]
    reject(dma, t, clone(t, soc=late), "interrupt before the engine finished")
    # The engine acknowledged outside the SEI handler.
    ack = next(i for i, x in enumerate(t.soc) if x[2] == "reg" and x[3] == 4)
    outside = list(t.soc)
    outside[ack] = (t.soc[ack][0], 10**12) + t.soc[ack][2:]
    reject(dma, t, clone(t, soc=outside), "acknowledge outside the SEI handler")
    # A continuation marker that retires twice, or never.
    marker = t.addr(("" if user else "S:") + "site_c%s3" % ("u" if user else "s"))
    hits = [i for i, e in enumerate(t.events) if e.pc == marker and e.cause is None]
    reject(dma, t, clone(t, events=t.events[: hits[0] + 1] + t.events[hits[0] :]))
    reject(dma, t, clone(t, events=t.events[: hits[0]] + t.events[hits[0] + 1 :]))


@pytest.mark.parametrize(
    "case,phase",
    [(502, 0), (502, 1), (503, 0), (503, 1), (530, 0), (530, 1), (530, 2), (531, 0)],
)
def test_rendezvous_saved_pc_oracle(case: int, phase: int) -> None:
    """Every saved interrupt PC must match its raw trap PC while preserving masked output."""
    user = case == 503 or (case == 530 and phase == 2)
    pre = "" if user else "S:"
    kind = "u" if user else "s"

    # Distinct and repeated legal positions pass and keep identical portable projections.
    t = rendezvous(case, phase, (1, 3, 5))
    dma.check(t)
    dma.challenge(t)
    assert dma.project(t) == expected_projection(t)

    repeated = rendezvous(case, phase, (2, 2, 5))
    dma.check(repeated)
    dma.challenge(repeated)
    assert dma.project(repeated) == dma.project(t)

    # Independently replace each saved PC (k=0, 1, 2) with a different legal continuation PC
    # while leaving the raw trace and header frames untouched.
    for k in range(3):
        other_pos = (1 + 2 * k + 1) % dma.MARKERS
        other_pc = t.addr(f"{pre}site_c{kind}{other_pos}")
        assert other_pc != t.traps[k].pc
        words = list(t.words)
        words[20 + 16 + 12 * k + 1] = other_pc
        reject(
            dma,
            t,
            clone(t, data=struct.pack(f"<{len(words)}Q", *words)),
            f"saved PC {k}",
        )

    # Poison in any saved PC slot fails as a missing take record.
    for k in range(3):
        words = list(t.words)
        words[20 + 16 + 12 * k + 1] = POISON
        reject(
            dma,
            t,
            clone(t, data=struct.pack(f"<{len(words)}Q", *words)),
            "take record missing",
        )

    # Mutating a raw trap PC to another legal monotone marker PC without matching the saved PC
    # is rejected (header frame or saved PC for k=0; saved PC for k=1, 2).
    trap_indices = [i for i, e in enumerate(t.events) if e.cause is not None]
    for k, alt_pos in ((0, 2), (1, 4), (2, 6)):
        alt_pc = t.addr(f"{pre}site_c{kind}{alt_pos}")
        events = list(t.events)
        events[trap_indices[k]] = replace(events[trap_indices[k]], pc=alt_pc)
        reject(dma, t, clone(t, events=events), "frame" if k == 0 else f"saved PC {k}")
        if k == 0:
            # Even if the primary header frame agrees with the altered raw trap PC,
            # the per-interrupt saved PC check still rejects the stale middle save.
            words = list(t.words)
            words[1] = alt_pc
            reject(
                dma,
                t,
                clone(t, data=struct.pack(f"<{len(words)}Q", *words), events=events),
                "saved PC 0",
            )

    # Out-of-range or unaligned marker PCs in the raw trace fail even if the save matches.
    base = t.addr(f"{pre}site_c{kind}0")
    for k in range(3):
        for bad_pc in (base - 4, base + 4 * dma.MARKERS, base + 2):
            events = list(t.events)
            events[trap_indices[k]] = replace(events[trap_indices[k]], pc=bad_pc)
            words = list(t.words)
            words[20 + 16 + 12 * k + 1] = bad_pc
            if k == 0:
                words[1] = bad_pc
            reject(
                dma,
                t,
                clone(t, data=struct.pack(f"<{len(words)}Q", *words), events=events),
                "take outside the continuation",
            )

    # Too few traps in the trace fail with an explicit take-count error.
    for keep in (0, 1, 2):
        drop = set(trap_indices[keep:])
        trimmed = [e for i, e in enumerate(t.events) if i not in drop]
        reject(dma, t, clone(t, events=trimmed), "take count")


@pytest.mark.parametrize("case,phase", [(502, 0), (503, 0), (530, 2), (531, 0)])
def test_markers_must_be_monotone(case: int, phase: int) -> None:
    """Takes at marker positions that do not advance are legal; a retreat is not."""
    for positions in ((0, 0, 0), (0, 0, 2), (0, 1, 2), (3, 3, 3), (2, 5, 5), (1, 2, 7)):
        ok = rendezvous(case, phase, positions)
        dma.check(ok)
        assert dma.project(ok) == expected_projection(ok)
    for positions in ((2, 1, 2), (0, 3, 2), (7, 0, 0)):
        with pytest.raises(
            AssertionError, match=f"{case}/{phase} markers not monotone"
        ):
            dma.check(rendezvous(case, phase, positions))


def test_slice_selector(tmp_path: Path) -> None:
    """The build rejects a missing, empty or out-of-range slice before compiling anything."""
    app = ROOT / "sw/apps" / APP
    for bad in ("4", "", "0 1", "x"):
        run = subprocess.run(
            ["make", "-s", "-n", "-C", str(app), "sw.elf", f"FROST_RVA23_SLICE={bad}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run.returncode and "FROST_RVA23_SLICE" in run.stderr, (bad, run.stderr)


def test_linked(tmp_path: Path) -> None:
    """Audit both linked layouts of the selected slice against the encoders."""
    linked(dma, tmp_path, slice_id=dma.SLICE)
