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

"""Selection, counter model, ordered-log and negative-control checks for the retirement suite."""

import struct
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_rva23_u_state import linked
from cocotb_tests import rva23_common as wire, rva23_retirement as ret
from cocotb_tests.rva23_common import POISON
from cocotb_tests.rva23_order import ALIAS, Event, Trial, reject
from cocotb_tests.rva23_plan import PLANS, inputs, selection

ROOT = Path(__file__).resolve().parents[1]
APP = "operand_retirement"
TICK = 10_000
USER_LABELS = ("site_c3", "site_c10", "site_c11", "site_ovf")
KEYS = [f"{r.case}/{r.phase}" for r in ret.LAYOUT]
LAUNCHED = [k for k in KEYS if not k.startswith("710/")]
READS = [k for k in KEYS if k.startswith("710/")]


class Labels(dict[str, int]):
    """Hand out distinct word-aligned addresses: bodies below the user text, probes inside it."""

    def __init__(self) -> None:
        """Place the privileged vectors and the sled; the last handler word closes the body range."""
        super().__init__(
            u_begin=0x80001000,
            u_end=0x80002000,
            u_done=0x80001000,
            s_vector=0x80000400,
            m_vector=0x80000500,
            return_m=0x80000600,
            s_done=0x80000700,
            q7_body_wrap=0x80000800,
            site_s_nop=0x80000804,
            site_h9=0x80000BFC,
        )
        self.body, self.user = 0x80000804 + 64, 0x80001010

    def __missing__(self, label: str) -> int:
        """Assign the next address in the matching range."""
        if label in USER_LABELS:
            self[label] = self.user
            self.user += 8
        else:
            self[label] = self.body
            self.body += 4
        return self[label]


class Fixture:
    """A correct ordered log: only the events the checker consumes, in program order."""

    def __init__(self, row: wire.Layout) -> None:
        """Start an empty trial."""
        self.row = row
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

    def take(self, cause: int, address: int) -> None:
        """One raw take."""
        self.cycle += 3
        self.events.append(
            Event(self.cycle, self.cycle * TICK, 2, address, None, cause)
        )

    def trap(self, cause: int, label: str | int) -> None:
        """One raw take, followed by the vector the take must reach."""
        self.take(cause, self.va(label))
        self.retire("s_vector" if cause != 9 else "m_vector")


def launched(key: str) -> Trial:
    """Build the correct log of a launcher record from the model's launches in program order."""
    row = next(r for r in ret.LAYOUT if f"{r.case}/{r.phase}" == key)
    f = Fixture(row)
    probe = Trial(row, b"", [], f.pc, [])
    for launch in ret.SIM[key]:
        traps = list(launch.traps)
        for label, offset in launch.lower:
            if label == "site_h9":
                continue  # the SRET is counted but not on the commit ports
            f.retire(probe.addr(label) + offset)
            if traps and traps[0][0] == ret.IRQ13 and label == "site_s_en":
                cause, (name, off) = traps.pop(0)
                f.take(cause, probe.addr(name) + off)
        for cause, (name, off) in traps:
            f.take(cause, probe.addr(name) + off)
    words = ret.resolve(probe, ret.rows_for(key))
    return replace(probe, data=struct.pack(f"<{len(words)}Q", *words), events=f.events)


def read(phase: int) -> Trial:
    """Build the correct log of one counter read of case 710."""
    row = next(r for r in ret.LAYOUT if (r.case, r.phase) == (710, phase))
    f = Fixture(row)
    mode, probe, _, _ = ret.ACCESS[phase]
    allowed, _, case_words = ret.access_expect(phase)
    supervisor = mode == "S"
    site = ("S:" if supervisor else "") + "site_" + probe
    if allowed:
        f.retire(site, 0)
        cause, label, tval = (
            (3, "S:s_done", f.pc["s_done"]) if supervisor else (8, "u_done", 0)
        )
    else:
        cause, label, tval = 2, site, ret.USER_WORDS["site_" + probe]
    f.trap(cause, label)
    f.trap(9, "return_m")
    status = 0x100 * supervisor
    words = [cause, f.va(label), tval, status, POISON, *[POISON] * 5]
    words += [cause, f.va(label), tval, status]
    words += [9, f.va("return_m"), 0, 0x800, 1, 0]
    words += case_words
    return Trial(row, struct.pack(f"<{len(words)}Q", *words), f.events, f.pc, [])


def good(key: str) -> Trial:
    """Build the correct log of any record."""
    return read(int(key.split("/")[1])) if key.startswith("710/") else launched(key)


def clone(t: Trial, **fields: Any) -> Trial:
    """Mutate a private copy."""
    return replace(t, **fields)


def patched(t: Trial, index: int, value: int) -> Trial:
    """Replace one payload word."""
    words = list(t.words)
    words[index] = value
    return clone(t, data=struct.pack(f"<{len(words)}Q", *words))


def test_selection() -> None:
    """The plan, the layout, the wire budget and the slice selector agree."""
    number, routes, requirements, count, size, spike, htif, limit = PLANS[APP]
    assert (number, count, size, limit) == (
        ret.NUMBER,
        len(ret.LAYOUT),
        wire.total_bytes(ret.LAYOUT),
        ret.WATCHDOG,
    )
    assert (spike, htif, routes) == (0, 0, "68")
    assert requirements.split() == [
        "Sscounterenw",
        "Sscofpmf",
        "Zicsr",
        "Zicntr",
        "Zihpm",
    ]
    rows = selection(APP)["ordered_inputs"]
    assert rows == inputs(7)
    assert [(r.case, r.phase, r.size) for r in ret.LAYOUT] == [
        (r[0], r[1], r[6]) for r in rows
    ]
    assert set(ret.EXPECTED) == set(KEYS) and len(set(KEYS)) == len(KEYS)
    assert wire.SUITES[APP] == ret.NUMBER == 7
    assert wire.select_suite(APP, APP, "0")
    for bad in ("1", "", "00", "x"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, APP, bad)
    for selector in (None, "rva23_u_mem", "unknown"):
        with pytest.raises(AssertionError):
            wire.select_suite(APP, selector, "0")
    assert wire.program(APP) is ret
    assert wire.total_bytes(ret.LAYOUT) <= wire.CAPACITY


def test_plan_causes_match_the_model() -> None:
    """The plan lists the causes from the stimulus; the model derives them from the counters."""
    rows = {f"{r[0]}/{r[1]}": r for r in inputs(7)}
    for key in KEYS:
        t = good(key)
        causes = [c for c, _ in ret.expected_traps(t)]
        assert rows[key][4] == causes, key
        assert rows[key][5] == causes, key
    assert sum(len(ret.expected_traps(good(k))) for k in KEYS) == 61


def test_encoders() -> None:
    """The independent encoders agree with the assembler's words for every probe instruction."""
    assert ret.csrr(10, 0xC03) == 0xC0302573 and ret.csrr(6, 0xDA0) == 0xDA002373
    assert ret.csrw(0x106, 5) == 0x10629073 and ret.csrc(0x144, 5) == 0x1442B073
    assert ret.csrsi(0x100, 2) == 0x10016073
    assert ret.addi(10, 10, -1) == 0xFFF50513 and ret.addi(5, 0, -1) == 0xFFF00293
    assert ret.addi(0, 0, 0) == 0x00000013
    assert ret.lui(5, 2) == 0x000022B7 and ret.and_(12, 12, 5) == 0x00567633
    assert ret.bne(10, 0, -4) == 0xFE051EE3
    assert (ret.ECALL, ret.SRET) == (0x00000073, 0x10200073)


def pending(h: ret.Hpm) -> bool:
    """Read the pending bit without the narrowing a preceding assignment gives."""
    return h.pending


def test_counter_model() -> None:
    """Properties of the two-counter model that every expected snapshot relies on."""
    h = ret.Hpm()
    # Nothing counts until an event word selects the counter.
    assert not h.retire("S", 3, 5, 0) and h.ctr[3] == 0
    h.write_event(3, ret.MINH | 3)
    h.ctr[3] = (1 << 64) - 3
    assert not h.retire("S", 3, 2, 0) and not h.flags[3] & 8
    assert h.retire("S", 3, 1, 0) and h.flags[3] & 8 and pending(h) and h.ctr[3] == 0
    # With OF still set a second wrap raises nothing, and a rewrite of the event word re-arms.
    h.pending = False
    h.ctr[3] = (1 << 64) - 1
    assert not h.retire("S", 3, 1, 0) and not pending(h) and h.flags[3] & 8
    h.write_event(3, ret.MINH | 3)
    assert not h.flags[3] & 8 and h.shadow == 0
    h.ctr[3] = (1 << 64) - 1
    assert h.retire("U", 3, 1, 0) and pending(h)
    # Inhibit and mode filters freeze the counter without a carry.
    h.write_event(3, ret.MINH | ret.SINH | 3)
    h.ctr[3] = (1 << 64) - 1
    assert not h.retire("S", 3, 1, 0) and h.ctr[3] == (1 << 64) - 1
    assert not h.retire("U", 3, 1, 1 << 3) and h.ctr[3] == (1 << 64) - 1
    assert h.retire("U", 3, 1, 0)
    # The selector must name the counter, and an event word reads back with its flags.
    h.write_event(10, ret.MINH | 3)
    assert not h.select[10] and h.event(10) == ret.MINH
    h.write_event(10, ret.OF | ret.UINH | 10)
    assert h.event(10) == ret.OF | ret.UINH | 10 and h.shadow & 0x400


def test_enable_rules() -> None:
    """Counter reads need mcounteren, and from U also scounteren; scountovf is S-only."""
    for p, (mode, probe, men, sen) in enumerate(ret.ACCESS):
        allowed, value, words = ret.access_expect(p)
        bit = {"c3": 3, "c10": 10}.get(probe)
        if bit is not None:
            expect = bool(men >> bit & 1) and (mode == "S" or bool(sen >> bit & 1))
        else:
            expect = probe == "ovf" and mode == "S"
        assert allowed == expect, (p, mode, probe)
        assert words[0] == (value if allowed else POISON)
        assert words[1:3] == [men & 0x7FF, sen & 0x7FF]
    # S sees scountovf masked by mcounteren; the value is never masked by scounteren.
    masked = {
        (m, s): ret.access_expect(p)[1]
        for p, (md, pr, m, s) in enumerate(ret.ACCESS)
        if (md, pr) == ("S", "ovf")
    }
    assert masked == {
        (0x008, 0x000): 0x008,
        (0x400, 0x7FF): 0x400,
        (0x408, 0x408): 0x408,
        (0x000, 0x7FF): 0,
    }


def test_hpm_reset_reads() -> None:
    """The enable-write words follow the writable masks of the implemented counters."""
    words = ret.enable_words()
    assert words[:16] == [1 << k for k in range(3, 11) for _ in range(2)]
    assert words[16:] == [0x7FF, 0x7FF, 0, 0, 2, 0x7FD]
    first = ret.SIM["720/0"]
    assert [launch.traps[0][0] for launch in first] == [9, 2]
    assert first[0].words[10 + 1] == 0x7FF and first[1].words[10 + 1] == ret.POISON


@pytest.mark.parametrize("key", KEYS)
def test_good_fixture(key: str) -> None:
    """The correct log passes the check, the challenges and the projection."""
    t = good(key)
    ret.check(t)
    ret.challenge(t)
    ret.check(t)
    assert ret.project(t) == ret.EXPECTED[key]
    low, high = ret.take_range(t)
    assert low == high == len(t.traps)


def test_model_totals() -> None:
    """The model's launch and take totals are the numbers the manifest quotes."""
    assert ret.takes([good(k) for k in KEYS]) == 61
    assert ret.layout_summary() == dict(
        records=19, rounds=31, bodies=29, raw_traps_per_boot=61
    )


@pytest.mark.parametrize("key", KEYS)
def test_each_event_matters(key: str) -> None:
    """Dropping or repeating any consumed event is rejected."""
    t = good(key)
    for i in range(len(t.events)):
        reject(ret, t, clone(t, events=t.events[:i] + t.events[i + 1 :]))
        reject(ret, t, clone(t, events=t.events[: i + 1] + t.events[i:]))
    ret.check(t)


@pytest.mark.parametrize("key", KEYS)
def test_each_word_matters(key: str) -> None:
    """Every case word, and the frame words the ledger reads, is part of the contract."""
    t = good(key)
    if key.startswith("710/"):
        flips = {w: 0 for w in (0, 1, 2, 10, 11, 12, 14, 15, 16, 18)} | {
            3: 1,
            13: 1,
            17: 1,
        }
        flips |= {w: 0 for w in range(20, len(t.words))}
        masks = {3: 0x100, 13: 0x100, 17: 0x800}
        for word in flips:
            data = bytearray(t.data)
            mask = masks.get(word, 1)
            data[8 * word + (mask >> 8 and 1)] ^= mask & 0xFF or mask >> 8
            reject(ret, t, clone(t, data=bytes(data)))
    else:
        for word in range(len(t.words)):
            for bit in (0, 63):
                data = bytearray(t.data)
                data[8 * word + bit // 8] ^= 1 << (bit % 8)
                reject(ret, t, clone(t, data=bytes(data)))
    ret.check(t)


def test_controls_count_edges() -> None:
    """The ECALL, a denied instruction or a machine-mode instruction must not change a count."""
    t = good("700/0")
    probe = Trial(t.row, b"", [], t.pc, [])
    first = t.events.index(t.traps[0])
    ecall = Event(
        t.events[first].cycle, t.events[first].time, 0, probe.addr("site_w_ecall"), None
    )
    reject(ret, t, clone(t, events=t.events[:first] + [ecall] + t.events[first:]))
    # A counter that missed the last retirement of the body or took one more.
    for index in (1, 2):
        reject(ret, t, patched(t, index, t.words[index] + 1))
        reject(ret, t, patched(t, index, (t.words[index] - 1) & ret.MASK))
    # A denied U instruction is never retired, so its record has one retirement less in the chain.
    u = good("700/1")
    site = Trial(u.row, b"", [], u.pc, []).addr("site_o_csrr")
    extra = Event(1, 1, 0, site, None)
    where = next(i for i, e in enumerate(u.events) if e.cause == 2)
    reject(ret, u, clone(u, events=u.events[:where] + [extra] + u.events[where:]))


def test_controls_overflow() -> None:
    """The shadow mask, the single request and the re-arm rule are each part of the contract."""
    t = good("700/0")
    # Round 2 reads scountovf under mcounteren 0x008: a mask by scounteren would give 0x408.
    reg = ret.SNAP * 2 + 11
    assert t.words[reg] == 0x008
    reject(ret, t, patched(t, reg, 0x408))
    # Round 3 under mcounteren 0x400 must show only counter 10.
    assert t.words[ret.SNAP * 3 + 11] == 0x400
    # Round 5 wraps again with both OF bits still set: no new request after the earlier clear.
    pending = ret.SNAP * 5 + 6
    assert t.words[pending] == 0
    reject(ret, t, patched(t, pending, ret.LCOFIP))
    # Round 6 rewrites only counter 3's event word: its OF re-arms and requests, counter 10 does not.
    base = ret.SNAP * 6
    assert (t.words[base + 5], t.words[base + 6]) == (0x408, ret.LCOFIP)
    reject(ret, t, patched(t, base + 6, 0))
    reject(ret, t, patched(t, base + 5, 0x400))
    # Round 10 clears both OF bits while the pending bit is still set.
    base = ret.SNAP * 10
    assert (t.words[base + 5], t.words[base + 6]) == (0, ret.LCOFIP)
    reject(ret, t, patched(t, base + 6, 0))
    # Round 11 filters counter 3 in the mode of the body: it keeps its seed and never wraps.
    base = ret.SNAP * 11
    assert (t.words[base + 1], t.words[base + 5]) == ((1 << 64) - 3, 0x400)
    reject(ret, t, patched(t, base + 1, 0))
    reject(ret, t, patched(t, base + 5, 0x408))
    # Round 12 inhibits the selected and seeded counter 3 while counter 10 wraps.
    base = ret.SNAP * 12
    assert (t.words[base + 1], t.words[base + 2], t.words[base + 5]) == (
        (1 << 64) - 3,
        0,
        0x400,
    )
    reject(ret, t, patched(t, base + 1, 0))
    reject(ret, t, patched(t, base + 5, 0x408))


def test_controls_service() -> None:
    """One delivery per request: a silent wrap takes nothing and a re-armed one takes it again."""
    t = good("701/0")
    causes = [e.cause for e in t.traps]
    assert causes == [ret.IRQ13, 9, 9, ret.IRQ13, 9]
    irq = next(i for i, e in enumerate(t.events) if e.cause == ret.IRQ13)
    reject(ret, t, clone(t, events=t.events[: irq + 1] + t.events[irq:]))
    reject(ret, t, clone(t, events=t.events[:irq] + t.events[irq + 1 :]))
    # The saved sepc is the first instruction after the enable, and sip shows LCOFIP before the clear.
    base = 0
    assert t.words[base + 11] == ret.IRQ13
    assert t.words[base + 12] == t.pc["site_s_mark"]
    assert t.words[base + 13] == ret.LCOFIP and t.words[base + 15] == 0
    reject(ret, t, patched(t, base + 12, t.pc["site_s_mark"] - 4))
    reject(ret, t, patched(t, base + 13, 0))
    # Round 1 is silent: nothing in its snapshot says an interrupt was taken.
    silent = ret.SNAP
    assert t.words[silent + 11] == ret.POISON and t.words[silent + 6] == 0
    reject(ret, t, patched(t, silent + 6, ret.LCOFIP))


def test_sret_is_optional_on_the_commit_ports() -> None:
    """The SRET that ends the handler is counted but may or may not be traced."""
    t = good("701/0")
    probe = Trial(t.row, b"", [], t.pc, [])
    mark = probe.addr("site_s_mark")
    at = next(i for i, e in enumerate(t.events) if e.pc == mark)
    sret = Event(
        t.events[at].cycle - 1, t.events[at].time - 1, 0, probe.addr("site_h9"), None
    )
    ret.check(clone(t, events=t.events[:at] + [sret] + t.events[at:]))
    # The other handler instructions are required.
    last = Event(
        t.events[at].cycle - 1, t.events[at].time - 1, 0, probe.addr("site_h8"), None
    )
    reject(ret, t, clone(t, events=t.events[:at] + [last] + t.events[at:]))


def test_controls_enables() -> None:
    """A counter-enable bit that reads back wrong, or a U write that succeeds, is rejected."""
    t = good("720/0")
    assert list(t.words[:16]) == [1 << k for k in range(3, 11) for _ in range(2)]
    reject(ret, t, patched(t, 2, 0))
    reject(ret, t, patched(t, 21, 0x7FF))
    # The U launch must trap on the first CSR write and not read the register back.
    u = ret.SNAP + 22
    assert t.words[u + 7] == 2 and t.words[u + 11] == ret.POISON
    reject(ret, t, patched(t, u + 7, 9))


def test_slice_selector() -> None:
    """The build rejects a missing, empty or out-of-range slice before compiling anything."""
    app = ROOT / "sw/apps" / APP
    for bad in ("1", "", "0 1", "x"):
        run = subprocess.run(
            ["make", "-s", "-n", "-C", str(app), "sw.elf", f"FROST_RVA23_SLICE={bad}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run.returncode and "FROST_RVA23_SLICE" in run.stderr, (bad, run.stderr)


def test_linked(tmp_path: Path) -> None:
    """Audit both complete linked layouts, including the independently encoded probe words."""
    linked(ret, tmp_path)
