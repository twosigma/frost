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

"""Selection, encoder, ordered-log and negative-control checks for the parcel publication suite."""

import struct
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_rva23_u_state import linked
from cocotb_tests import rva23_common as wire, rva23_publish as pub
from cocotb_tests.rva23_common import POISON
from cocotb_tests.rva23_order import ALIAS, MASK, Event, Trial, reject
from cocotb_tests.rva23_plan import PLANS, inputs, selection

ROOT = Path(__file__).resolve().parents[1]
APP = "parcel_publish_16_32"
TICK = 10_000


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
        )
        self.next = 0x80001010

    def __missing__(self, label: str) -> int:
        """Assign the next address."""
        self[label] = self.next
        self.next += 8
        return self[label]


class Fixture:
    """A correct ordered log: only the events the checker consumes, in program order."""

    def __init__(self, case: int, phase: int) -> None:
        """Start an empty trial."""
        self.row = wire.Layout(case, phase, pub.RECORD)
        self.pc = Labels()
        self.events: list[Event] = []
        self.soc: list[Any] = []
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

    def trap(self, cause: int, label: str | int) -> None:
        """One raw take, followed by the vector the take must reach."""
        self.cycle += 3
        self.events.append(
            Event(self.cycle, self.cycle * TICK, 2, self.va(label), None, cause)
        )
        self.retire("s_vector" if cause != 9 else "m_vector")

    def dma(self, copies: list[tuple[int, int]]) -> None:
        """Coherent 64-byte copies in the order the engine reports them."""

        def add(kind: str, a: int | None, b: int) -> None:
            self.cycle += 1
            self.soc.append((self.cycle, self.cycle * TICK, kind, a, b))

        for src, dst in copies:
            for offset, data in (
                (8, src),
                (12, dst),
                (16, 64),
                (20, 0),
                (24, 0),
                (28, 0),
                (32, 0),
                (0, 1),
            ):
                add("reg", offset, data)
            add("ctrl", 1, 2)
            for n in (0, 32):
                add("R", src + n, 0)
                add("W", dst + n, 0)
                add("B", None, 0)
            add("ctrl", 2, 2)
            add("reg", 4, 1)
            add("ctrl", 0, 2)

    def finish(
        self,
        cause: int = 8,
        label: str | int = "u_done",
        tval: int = 0,
        supervisor: bool = False,
    ) -> Trial:
        """Close with the probe trap and the harness' return to machine mode."""
        self.trap(cause, label)
        self.trap(9, "return_m")
        first, status = self.va(label), 0x100 * supervisor
        words = [
            cause,
            first,
            tval,
            status,
            POISON,
            *[POISON] * 5,
            cause,
            first,
            tval,
            status,
        ]
        words += [9, self.va("return_m"), 0, 0x800, 1, 0]
        words += pub.expected_words(self.row.case, self.row.phase)
        return Trial(
            self.row,
            struct.pack(f"<{len(words)}Q", *words),
            self.events,
            self.pc,
            self.soc,
        )


def good(case: int, phase: int) -> Trial:
    """Build the correct log of one case from its probe's program order."""
    f = Fixture(case, phase)
    q = pub.expected_words(case, phase)
    if case == 400:
        page, off, width = pub.SITES[phase]
        name = "pubh" if width == 2 else "pubw"
        for k in range(3):
            pad = pub.EXEC_VA + off + pub.direction(off) * pub.DIST[k]
            f.retire(f"site_call{k}_{name}")
            f.retire(pub.EXEC_VA + off - width)
            f.retire(pub.EXEC_VA + off, pub.EXEC_VA + off + 4 if width == 4 else None)
            f.retire(pad, pub.RESULT[k])
            f.retire(pad + width)
            f.retire(f"site_back{k}_{name}")
            if k == 0:
                for step in ("write", "fence1", "ifence1"):
                    f.retire(f"site_{step}_{name}")
            if k == 1:
                f.retire(f"site_start_{name}")
                f.dma([(pub.STAGE + 64 * phase, page + (off & ~63))])
                f.cycle += 5
                for step in ("fence2", "ifence2"):
                    f.retire(f"site_{step}_{name}")
        return f.finish()
    if case == 401:
        for label in ("lo", "hi", "fence", "ifence", "call"):
            f.retire(f"site_split_{label}")
        f.retire(pub.X1_VA + 4092)
        if phase == 0:
            return f.finish(12, pub.X1_VA + 4094, pub.X2_VA)
        f.retire(pub.X1_VA + 4094, 0x44)
        f.retire(pub.X2_VA + 2)
        f.retire("site_split_back")
        return f.finish()
    if case == 402:
        op = pub.OPS[phase & 3]
        for i in range(8):
            f.retire(f"site_ds{i}_{op}")
        f.retire(f"site_{op}")
        f.retire(f"site_fence_{op}")
        for i in range(8):
            f.retire(f"site_rb{i}_{op}", q[2 + i])
        for i in range(8):
            f.retire(f"site_mv{i}_{op}", q[10 + i])
        trial = f.finish()
        f.dma([(pub.BLKPG + (0xFC0 if phase >> 2 else 0x400), pub.VIEW)])
        return trial
    if case in (410, 411):
        supervisor = case == 411 and phase // 3 == 1 or case == 410 and phase >= 16
        pre = "S:" if supervisor else ""
        k = phase % 3
        op = pub.DENIED[k][0] if case == 411 else pub.OPS[phase & 3]
        for i in range(8):
            f.retire(f"{pre}site_ds{i}_{op}")
        if case == 411:
            f.retire(f"{pre}site_pre_{op}")
            word = pub.cbo({"zero": 4, "clean": 1, "inval": 0}[op], 12)
            trial = f.finish(2, f"{pre}site_{op}", word, supervisor)
            f.dma([(pub.BLKPG + 0x400, pub.VIEW)])
            return trial
        f.retire(f"{pre}site_{op}")
        f.retire(f"{pre}site_fence_{op}")
        for i in range(8):
            f.retire(f"{pre}site_rb{i}_{op}", q[2 + i])
        for i in range(8):
            f.retire(f"{pre}site_mv{i}_{op}", q[10 + i])
        trial = f.finish(
            3 if supervisor else 8,
            "S:s_done" if supervisor else "u_done",
            f.pc["s_done"] if supervisor else 0,
            supervisor,
        )
        f.dma([(pub.BLKPG + (0xFC0 if (phase >> 3) & 1 else 0x400), pub.VIEW)])
        return trial
    if case in (430, 431):
        supervisor = case == 430
        pre = "S:" if supervisor else ""
        name = ("dma_ow", "dma_ww", "dma_ww", "dma_full")[phase]
        for i in range(8):
            f.retire(f"{pre}site_ds{i}_{name}")
        f.retire(f"{pre}site_pre_{name}")
        f.retire(f"{pre}site_start_{name}")
        f.dma([(pub.BLKPG + 0x400, pub.VIEW)])
        f.cycle += 5
        f.retire(f"{pre}site_post_{name}")
        if supervisor:
            return f.finish(3, "S:s_done", f.pc["s_done"], True)
        return f.finish()
    if case in (403, 420):
        name = "attr" if pub.ATTRIBUTE[phase & 7] else "attr_flush"
        for i in range(8):
            f.retire(f"site_aold{i}_{name}", q[i])
        for i in range(8):
            f.retire(f"site_awr{i}_{name}")
        for i in range(8):
            f.retire(f"site_ard{i}_{name}", q[8 + i])
        if not pub.ATTRIBUTE[phase & 7]:
            f.retire(f"site_aflush_{name}")
        f.retire(f"site_afence_{name}")
        return f.finish()
    if case == 404:
        cause, label, _, _ = pub.FAULTS[phase]
        return f.finish(cause, label, pub.ATTR_VA)
    if case == 405:
        for i in range(8):
            f.retire(f"site_dp{i}")
        f.retire("site_fence_oo")
        f.retire("site_flag")
        trial = f.finish()
        f.dma([(pub.DOORP, pub.VIEW), (pub.DOORF, pub.VIEW + 64)])
        return trial
    for label in pub.HINTS:
        f.retire(label)
    return f.finish()


ROWS = [(r.case, r.phase) for n in range(4) for r in pub.layout(n)]


def clone(t: Trial, **fields: Any) -> Trial:
    """Mutate a private copy."""
    return replace(t, **fields)


def test_selection() -> None:
    """The plan, the layout, the wire budget and the slice selector agree."""
    number, routes, requirements, count, size, spike, htif, limit = PLANS[APP]
    assert (number, count, size, limit) == (
        pub.NUMBER,
        len(pub.layout(0)),
        wire.total_bytes(pub.layout(0)),
        pub.WATCHDOG,
    )
    assert (spike, htif, routes) == (0, 0, "14567")
    assert requirements.split() == [
        "Zifencei",
        "Svpbmt",
        "Ziccif",
        "Zic64b",
        "Zicbom",
        "Zicboz",
        "Zicbop",
    ]
    rows = selection(APP)["ordered_inputs"]
    assert rows == inputs(4)
    assert [(r.case, r.phase, r.size) for r in pub.layout(0)] == [
        (r[0], r[1], r[6]) for r in rows
    ]
    assert set(pub.EXPECTED) == {f"{r.case}/{r.phase}" for r in pub.layout(pub.SLICE)}
    assert all(len(v) == 8 * pub.CASE_WORDS for v in pub.EXPECTED.values())
    for slice_id in "0123":
        assert wire.select_suite(APP, APP, slice_id)
        assert wire.total_bytes(pub.layout(int(slice_id))) <= wire.CAPACITY
    for bad in ("4", "", "00", "x"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, APP, bad)
    for selector in (None, "rva23_u_mem", "unknown"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, selector, "0")
    assert wire.program(APP) is pub
    keys = [(r.case, r.phase) for s in range(4) for r in pub.layout(s)]
    assert len(keys) == len(set(keys))


def test_encoders() -> None:
    """Independent parcel encoders agree with the assembler's output for every distance used."""
    assert [pub.cj(d) for d in (128, 324, 520)] == [0xA041, 0xA291, 0xA421]
    assert [pub.cj(-d) for d in (128, 324, 520)] == [0xB741, 0xBD75, 0xBBE5]
    assert [pub.jal(5, d) for d in (128, 324, 520)] == [
        0x080002EF,
        0x144002EF,
        0x208002EF,
    ]
    assert [pub.jal(6, -d) for d in (128, 324, 520)] == [
        0xF81FF36F,
        0xEBDFF36F,
        0xDF9FF36F,
    ]
    # Extremes of the two immediate encodings, from the field tables.
    assert (pub.cj(2), pub.cj(-2), pub.cj(0x7FE), pub.cj(-2048)) == (
        0xA009,
        0xBFFD,
        0xAFFD,
        0xB001,
    )
    assert (pub.jal(1, 2), pub.jal(0, -2)) == (0x002000EF, 0xFFFFF06F)
    assert pub.addi(28, 0, 0x44) == 0x04400E13 and pub.c_li(28, 0x15) == 0x4E55
    assert pub.store(2, 20, 11) == 0x00BA2023 and pub.store(1, 18, 19) == 0x01391023
    assert [pub.cbo(k, 12) for k in (1, 2, 0, 4)] == [
        0x16200F,
        0x26200F,
        0x6200F,
        0x46200F,
    ]
    assert pub.prefetch(11, 3, 32) == 0x0235E013
    for bad in (1, 4096, -4098):
        with pytest.raises(AssertionError):
            pub.cj(bad)


def test_models() -> None:
    """Properties of the independent byte models that every published block relies on."""
    for page, off, width in pub.SITES:
        images = [pub.page_image(page, off, width, k) for k in range(3)]
        block = off & ~63
        for k in range(3):
            # The pad is far enough away that replacing the block cannot touch it.
            pad = off + pub.direction(off) * pub.DIST[k]
            assert pad & ~63 != block and 0 <= pad and pad + 2 * width <= 4096
        # The old, new and third parcel differ only in the parcel bytes themselves.
        for a, b in ((0, 1), (1, 2), (0, 2)):
            diff = [i for i in range(4096) if images[a][i] != images[b][i]]
            assert diff and all(off <= i < off + width for i in diff)
    for blk in (0, 1):
        views = {op: pub.own_expected(blk, op)[2:10] for op in pub.OPS}
        assert views["clean"] == views["flush"] != views["inval"] != views["zero"]
        assert views["zero"] == [0] * 8
        assert (
            pub.own_expected(blk, "zero")[34:42] != pub.own_expected(blk, "zero")[42:50]
        )
        # The non-cacheable alias read is coherent: it agrees with the views of every operation.
        memory = {op: pub.own_expected(blk, op)[10:18] for op in pub.OPS}
        assert all(memory[op] == views[op] for op in pub.OPS)
    chain = [pub.attr_expected(p, pub.ATTRIBUTE[p]) for p in range(8)]
    assert all(chain[p + 1][0:8] == chain[p][8:16] for p in range(7))
    assert {pub.ATTRIBUTE[p] for p in range(8)} == {0, 1, 2}
    assert [pub.door_expected(p)[0:2] for p in range(3)] == [
        [0xF0, 0xF1],
        [0xF0, 0xF0],
        [0xF1, 0xF0],
    ]


@pytest.mark.parametrize("case,phase", ROWS)
def test_good_fixture(case: int, phase: int) -> None:
    """The correct log passes the check, the challenges and the projection."""
    t = good(case, phase)
    pub.check(t)
    pub.challenge(t)
    pub.check(t)
    assert pub.project(t) == struct.pack(
        f"<{pub.CASE_WORDS}Q", *pub.expected_words(case, phase)
    )
    assert pub.EXPECTED.get(t.key, pub.project(t)) == pub.project(t)


@pytest.mark.parametrize("case,phase", ROWS)
def test_each_event_matters(case: int, phase: int) -> None:
    """Dropping, repeating or altering any consumed event or case word is rejected."""
    t = good(case, phase)
    for i, e in enumerate(t.events):
        reject(pub, t, clone(t, events=t.events[:i] + t.events[i + 1 :]))
        reject(pub, t, clone(t, events=t.events[: i + 1] + t.events[i:]))
        if e.value is not None and e.cause is None:
            bent = replace(e, value=(e.value ^ 1) & MASK)
            reject(pub, t, clone(t, events=t.events[:i] + [bent] + t.events[i + 1 :]))
    # Every case word, and the frame words the ledger reads: causes, addresses, values, origins and count.
    flips = {w: 0 for w in (0, 1, 2, 10, 11, 12, 14, 15, 16, 18)} | {3: 1, 13: 1, 17: 1}
    flips |= {w: 0 for w in range(20, len(t.words))}
    masks = {3: 0x100, 13: 0x100, 17: 0x800}
    for word in flips:
        data = bytearray(t.data)
        mask = masks.get(word, 1)
        data[8 * word + (mask >> 8 and 1)] ^= mask & 0xFF or mask >> 8
        reject(pub, t, clone(t, data=bytes(data)))
    pub.check(t)


DEVICE = (400, 402, 405, 410, 411, 430, 431)


@pytest.mark.parametrize("case,phase", [r for r in ROWS if r[0] in DEVICE])
def test_each_device_event_matters(case: int, phase: int) -> None:
    """Every accepted coherent request, register write and status edge is part of the contract."""
    t = good(case, phase)
    for i, x in enumerate(t.soc):
        reject(pub, t, clone(t, soc=t.soc[:i] + t.soc[i + 1 :]))
        reject(pub, t, clone(t, soc=t.soc[: i + 1] + t.soc[i:]))
        # Offsets, addresses, statuses, data, response codes and the completed line count are read.
        fields = [3] if x[2] != "B" else []
        fields += [4] if x[2] in ("reg", "R", "W", "B") or x[3] == 2 else []
        for field in fields:
            bent = x[:field] + (x[field] ^ 1,) + x[field + 1 :]
            reject(pub, t, clone(t, soc=t.soc[:i] + [bent] + t.soc[i + 1 :]))
    reject(pub, t, clone(t, soc=[]))
    # Requests must keep their order: an acknowledgement before the engine completes is rejected.
    ack = max(i for i, x in enumerate(t.soc) if x[2] == "reg")
    early = [x for x in t.soc[:ack] if x[2] != "ctrl" or x[3] != 2] + [t.soc[ack]]
    assert len(early) < len(t.soc)
    reject(pub, t, clone(t, soc=early))
    # The same events with the acknowledgement stamped just before the last completion edge.
    done = max(i for i, x in enumerate(t.soc) if x[2] == "ctrl" and x[3] == 2)
    moved = list(t.soc)
    moved[ack] = (t.soc[done][0] - 1, t.soc[done][1] - 1) + t.soc[ack][2:]
    reject(pub, t, clone(t, soc=moved), "DMA boundary")


@pytest.mark.parametrize("case,phase", [r for r in ROWS if r[0] not in DEVICE])
def test_stray_device_traffic(case: int, phase: int) -> None:
    """A probe that must not start the engine rejects any coherent request in its window."""
    t = good(case, phase)
    reject(pub, t, clone(t, soc=[(5, 50_000, "R", 0x81000000, 0)]))


def test_stale_landing() -> None:
    """A call that still reaches the old pad, or one that retires before the engine is done, fails."""
    t = good(400, 2)
    page, off, width = pub.SITES[2]
    old = pub.EXEC_VA + off + pub.DIST[0]
    third = pub.EXEC_VA + off + pub.DIST[2]
    swapped = [replace(e, pc=old) if e.pc == third else e for e in t.events]
    reject(pub, t, clone(t, events=swapped))
    # Retiring the third call before the engine reports completion is a stale landing.
    start = next(i for i, e in enumerate(t.events) if e.pc == t.addr("site_start_pubw"))
    early = [
        replace(e, time=1, cycle=e.cycle) if e.pc == t.addr("site_call2_pubw") else e
        for e in t.events
    ]
    assert early[start] is t.events[start]
    reject(pub, t, clone(t, events=early))
    # The ordering fences after the copy must not retire before the engine completed either.
    for step in ("fence2", "ifence2"):
        label = t.addr(f"site_{step}_pubw")
        fenced = [replace(e, time=1) if e.pc == label else e for e in t.events]
        reject(pub, t, clone(t, events=fenced), "stale landing")


def test_split_fetch_value() -> None:
    """A wrong trap value for the second half, or a retire of the straddling word, is rejected."""
    t = good(401, 0)
    words = list(t.words)
    words[2] = words[12] = pub.X1_VA + 4094
    reject(pub, t, clone(t, data=struct.pack(f"<{len(words)}Q", *words)))
    kept = good(401, 1)
    bad = [e for e in kept.events if e.pc != pub.X1_VA + 4094]
    reject(pub, kept, clone(kept, events=bad))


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
    """Audit linked layouts and reference parcels for the selected slice."""
    linked(pub, tmp_path, slice_id=pub.SLICE)
