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

"""Check counter-enable writes, overflow requests and the retirements that cause them.

Every launch of the program enters an isolated S or U body by MRET, so the retired-branch and
retired-instruction counters can only advance by what the body retires. The checker runs its own
model of the two counters (event selection, mode filters, inhibit bits, carry into OF and the single
sticky pending bit) over the same ordered scenario and requires the recorded words and the retired
program counters to match it.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, replace
from typing import Any

from .rva23_common import Image, Layout, POISON
from .rva23_order import Trial, equal, flip, pack, reject, sites

NUMBER = 7
APP = "operand_retirement"
SLICE = int(os.environ.get("FROST_RVA23_SLICE", "0"))
assert SLICE == 0, f"unknown slice {SLICE}"
WATCHDOG = 300000
SNAP = 16  # words per launch snapshot

MASK = (1 << 64) - 1
OF, MINH, SINH, UINH = 1 << 63, 1 << 62, 1 << 61, 1 << 60
LCOFIP = 0x2000
IRQ13 = (1 << 63) | 13
FROZEN = 0x7FD
RUN = FROZEN & ~((1 << 3) | (1 << 10))
RUN10 = FROZEN & ~(1 << 10)
SEED3, SEED10 = 0x1234000000000003, 0x123400000000000A
EVENT_FIELD = (1 << 56) - 1

Pc = tuple[str, int]  # a label and a byte offset from it
Cell = (
    int | Pc
)  # a snapshot word: a value, or an address resolved from the linked image


# ISA field-table encoders, independent of the program's assembler.
def itype(opcode: int, rd: int, funct3: int, rs1: int, imm: int) -> int:
    """I-type word."""
    return (imm & 0xFFF) << 20 | rs1 << 15 | funct3 << 12 | rd << 7 | opcode


def csrr(rd: int, csr: int) -> int:
    """CSRRS rd, csr, x0."""
    return itype(0x73, rd, 2, 0, csr)


def csrw(csr: int, rs1: int) -> int:
    """CSRRW x0, csr, rs1."""
    return itype(0x73, 0, 1, rs1, csr)


def csrc(csr: int, rs1: int) -> int:
    """CSRRC x0, csr, rs1."""
    return itype(0x73, 0, 3, rs1, csr)


def csrsi(csr: int, imm: int) -> int:
    """CSRRSI x0, csr, imm."""
    return itype(0x73, 0, 6, imm, csr)


def addi(rd: int, rs1: int, imm: int) -> int:
    """ADDI."""
    return itype(0x13, rd, 0, rs1, imm)


def lui(rd: int, imm20: int) -> int:
    """LUI."""
    return imm20 << 12 | rd << 7 | 0x37


def and_(rd: int, rs1: int, rs2: int) -> int:
    """AND."""
    return rs2 << 20 | rs1 << 15 | 7 << 12 | rd << 7 | 0x33


def bne(rs1: int, rs2: int, off: int) -> int:
    """BNE with a signed even offset."""
    o = off & 0x1FFF
    return (
        (o >> 12 & 1) << 31
        | (o >> 5 & 0x3F) << 25
        | rs2 << 20
        | rs1 << 15
        | 1 << 12
        | (o >> 1 & 0xF) << 8
        | (o >> 11 & 1) << 7
        | 0x63
    )


ECALL = 0x00000073
SRET = 0x10200073
X0, T0, T1, A0, A1, A2, A3, A4, A5, A6 = 0, 5, 6, 10, 11, 12, 13, 14, 15, 16
HPMCOUNTER3, HPMCOUNTER10, HPMCOUNTER11 = 0xC03, 0xC0A, 0xC0B
SCOUNTOVF, SCOUNTEREN, SSTATUS, SCAUSE, SEPC, SIP = (
    0xDA0,
    0x106,
    0x100,
    0x142,
    0x141,
    0x144,
)

# Instruction words at the linked labels.
WORDS: dict[str, int] = {
    "site_w_addi": addi(A0, A0, -1),
    "site_w_bnez": bne(A0, X0, -4),
    "site_w_final": addi(A1, A1, 1),
    "site_w_ecall": ECALL,
    "site_o_csrr": csrr(A2, SCOUNTOVF),
    "site_o_ecall": ECALL,
    "site_c_lui": lui(T0, 2),
    "site_c_csrc": csrc(SIP, T0),
    "site_c_csrr": csrr(A2, SIP),
    "site_c_and": and_(A2, A2, T0),
    "site_c_ecall": ECALL,
    "site_n_li": addi(T0, X0, -1),
    "site_n_csrw": csrw(SCOUNTEREN, T0),
    "site_n_csrr": csrr(A2, SCOUNTEREN),
    "site_n_ecall": ECALL,
    "site_s_en": csrsi(SSTATUS, 2),
    "site_s_mark": addi(A1, A1, 1),
    "site_s_ecall": ECALL,
    "site_h0": csrr(A2, SCAUSE),
    "site_h1": csrr(A3, SEPC),
    "site_h2": csrr(A4, SIP),
    "site_h3": lui(T1, 2),
    "site_h4": and_(A4, A4, T1),
    "site_h5": csrr(A5, SCOUNTOVF),
    "site_h6": csrc(SIP, T1),
    "site_h7": csrr(A6, SIP),
    "site_h8": and_(A6, A6, T1),
    "site_h9": SRET,
}
NOPS = [("site_s_nop", 4 * i) for i in range(16)]
# Probes of case 710 live in the U text, so their words are bound by the shared site check.
USER_WORDS = {
    "site_c3": csrr(T1, HPMCOUNTER3),
    "site_c10": csrr(T1, HPMCOUNTER10),
    "site_c11": csrr(T1, HPMCOUNTER11),
    "site_ovf": csrr(T1, SCOUNTOVF),
}


def audit(image: Image) -> None:
    """Bind the linked probe words, the NOP sled and the body order."""
    sites(image, USER_WORDS)
    for label, word in WORDS.items():
        assert image.instruction(label) == word, (
            f"{label} {image.instruction(label):#x} != {word:#x}"
        )
    for label, offset in NOPS:
        assert image.read(image.pc[label] + offset, 4) == addi(X0, X0, 0).to_bytes(
            4, "little"
        ), f"{label}+{offset}"
    pc = image.pc
    assert pc["site_w_bnez"] == pc["site_w_addi"] + 4 == pc["site_w_final"] - 4
    assert pc["site_s_en"] == pc["site_s_nop"] + 64 == pc["site_s_mark"] - 4
    assert pc["site_h9"] == pc["site_h0"] + 36
    assert pc["q7_body_wrap"] == pc["site_w_addi"]
    assert all(
        pc["q7_body_wrap"] <= pc[k] < pc["site_h9"] + 4
        for k in ("site_o_csrr", "site_c_lui", "site_n_li", "site_s_en")
    )
    lo, hi = pc["q7_body_wrap"], pc["site_h9"] + 4
    assert not lo <= pc["q7_launch"] < hi and not lo <= pc["q7_mvec"] < hi


@dataclass(frozen=True)
class Rnd:
    """The machine-mode writes before one launch. Zero events and no seed leave a counter alone."""

    ev3: int = 0
    ev10: int = 0
    seed: tuple[int, int] | None = None
    clear: bool = False
    men: int = 0x7FF
    sen: int = 0x7FF
    inh: int = FROZEN
    body: str | None = None


WRAP = (
    Rnd(MINH | 3, MINH | 10, (-3, -7), True, inh=RUN, body="wrap"),
    Rnd(body="ovf"),
    Rnd(men=0x008, body="ovf"),
    Rnd(men=0x400, body="ovf"),
    Rnd(body="clr"),
    Rnd(seed=(-3, -7), clear=True, inh=RUN, body="wrap"),
    Rnd(ev3=MINH | 3, seed=(-3, -7), inh=RUN, body="wrap"),
    Rnd(MINH | 3, MINH | 10, (-3, -1000), True, inh=RUN, body="wrap"),
    Rnd(MINH | 3, MINH | 10, (-1000, -7), True, inh=RUN, body="wrap"),
    Rnd(MINH | 3, MINH | 10, (-3, -7), True, inh=RUN, body="wrap"),
    Rnd(MINH | 3, MINH | 10),
    Rnd(ev10=MINH | 10, seed=(-3, -7), clear=True, inh=RUN, body="wrap"),
    Rnd(MINH | 3, MINH | 10, (-3, -7), True, inh=RUN10, body="wrap"),
)
SERVICE = (
    Rnd(ev10=MINH | 10, seed=(0, -5), clear=True, inh=RUN10, body="svc"),
    Rnd(seed=(0, -5), clear=True, inh=RUN10, body="svc"),
    Rnd(ev10=MINH | 10, seed=(0, -5), clear=True, inh=RUN10, body="svc"),
)
ENABLES = (Rnd(sen=0, body="sen"), Rnd(sen=0, body="sen"))
# Case 710: privilege, probe, mcounteren, scounteren.
ACCESS = (
    ("U", "c3", 0x408, 0x408),
    ("U", "c10", 0x408, 0x008),
    ("U", "c10", 0x008, 0x408),
    ("U", "c10", 0x408, 0x408),
    ("U", "c3", 0x400, 0x7FF),
    ("U", "c11", 0x7FF, 0x7FF),
    ("U", "ovf", 0x7FF, 0x7FF),
    ("S", "c3", 0x008, 0x000),
    ("S", "c10", 0x008, 0x7FF),
    ("S", "c10", 0x400, 0x000),
    ("S", "c11", 0x7FF, 0x7FF),
    ("S", "ovf", 0x008, 0x000),
    ("S", "ovf", 0x400, 0x7FF),
    ("S", "ovf", 0x408, 0x408),
    ("S", "ovf", 0x000, 0x7FF),
)
COUNTER_OF_PROBE = {"c3": 3, "c10": 10}


class Hpm:
    """Counters 3 (retired branches) and 10 (retired instructions) with their event words."""

    def __init__(self) -> None:
        """Start from reset: no event selected, both OF bits and the pending bit clear."""
        self.ctr = {3: 0, 10: 0}
        self.select = {3: False, 10: False}
        self.flags = {3: 0, 10: 0}  # bits 63..60 of the event word, OF at the top
        self.pending = False

    def write_event(self, k: int, value: int) -> None:
        """Replace the selection, the filters and the OF bit as an mhpmevent write does."""
        self.select[k] = value & EVENT_FIELD == k
        self.flags[k] = value >> 60 & 0xF

    def event(self, k: int) -> int:
        """Return the mhpmevent readback."""
        return self.flags[k] << 60 | (k if self.select[k] else 0)

    @property
    def shadow(self) -> int:
        """Scountovf as machine mode reads it."""
        return sum(self.flags[k] >> 3 << k for k in (3, 10))

    def retire(self, mode: str, k: int, n: int, inhibit: int) -> bool:
        """Count n retirements in a mode; return whether an overflow request was raised."""
        filtered = self.flags[k] >> (1 if mode == "S" else 0) & 1
        if not self.select[k] or inhibit >> k & 1 or filtered or not n:
            return False
        total = self.ctr[k] + n
        self.ctr[k] = total & MASK
        if total >> 64:
            raised = not self.flags[k] >> 3
            self.flags[k] |= 8
            self.pending |= raised
            return raised
        return False


@dataclass
class Launch:
    """The expected snapshot, raw traps and lower-mode retirements of one round."""

    words: list[Cell]
    traps: list[tuple[int, Pc]] = field(default_factory=list)
    lower: list[Pc] = field(default_factory=list)


def ecall_cause(mode: str) -> int:
    """Environment call from U or S."""
    return 8 if mode == "U" else 9


def run_round(hpm: Hpm, r: Rnd, mode: str) -> Launch:
    """Apply the machine-mode writes, run the body and snapshot after the freeze."""
    if r.ev3:
        hpm.write_event(3, r.ev3)
    if r.ev10:
        hpm.write_event(10, r.ev10)
    if r.seed:
        hpm.ctr = {3: r.seed[0] & MASK, 10: r.seed[1] & MASK}
    if r.clear:
        hpm.pending = False
    cause, mtval = 0, 0
    mepc: Cell = 0
    regs: list[Cell] = [0, 0, 0, 0, 0, 0]
    traps: list[tuple[int, Pc]] = []
    lower: list[Pc] = []
    if r.body:
        regs = [0, POISON, POISON, POISON, POISON, POISON]
        denied = mode == "U"
        if r.body == "wrap":
            lower = [("site_w_addi", 0), ("site_w_bnez", 0)] * 3 + [("site_w_final", 0)]
            hpm.retire(mode, 3, 3, r.inh)
            hpm.retire(mode, 10, 7, r.inh)
            regs[0] = 1
            end = ("site_w_ecall", 0)
            cause = ecall_cause(mode)
        elif r.body == "ovf":
            end = ("site_o_ecall", 0)
            if denied:
                end, cause, mtval = ("site_o_csrr", 0), 2, WORDS["site_o_csrr"]
            else:
                lower = [("site_o_csrr", 0)]
                regs[1] = hpm.shadow & r.men
                cause = 9
        elif r.body == "clr":
            lower = [("site_c_lui", 0)]
            if denied:
                end, cause, mtval = ("site_c_csrc", 0), 2, WORDS["site_c_csrc"]
            else:
                lower += [("site_c_csrc", 0), ("site_c_csrr", 0), ("site_c_and", 0)]
                hpm.pending = False
                regs[1] = 0
                end, cause = ("site_c_ecall", 0), 9
        elif r.body == "sen":
            lower = [("site_n_li", 0)]
            if denied:
                end, cause, mtval = ("site_n_csrw", 0), 2, WORDS["site_n_csrw"]
            else:
                lower += [("site_n_csrw", 0), ("site_n_csrr", 0)]
                regs[1] = 0x7FF
                end, cause = ("site_n_ecall", 0), 9
        else:
            assert r.body == "svc" and not denied
            lower = list(NOPS) + [("site_s_en", 0)]
            raised = hpm.retire(mode, 10, 17, r.inh)
            end, cause = ("site_s_ecall", 0), 9
            if raised:
                # The overflow request reaches LCOFIP in the sled, so enabling SIE takes it before
                # the marker; the handler's 10 instructions count, with the SRET.
                regs[1:6] = [IRQ13, ("site_s_mark", 0), LCOFIP, 0, 0]
                regs[0] = 1
                handler = [(f"site_h{i}", 0) for i in range(10)]
                regs[4] = hpm.shadow & r.men
                lower += handler
                hpm.retire(mode, 10, 10, r.inh)
                hpm.pending = False
                traps.append((IRQ13, ("site_s_mark", 0)))
            lower.append(("site_s_mark", 0))
            hpm.retire(mode, 10, 1, r.inh)
            regs[0] = 1
        traps.append((cause, end))
        mepc = end
    row: list[Cell] = [
        FROZEN,
        hpm.ctr[3],
        hpm.ctr[10],
        hpm.event(3),
        hpm.event(10),
        hpm.shadow,
        LCOFIP if hpm.pending else 0,
        cause,
        mepc if r.body else 0,
        mtval,
        *regs,
    ]
    assert len(row) == SNAP
    return Launch(row, traps, lower)


def enable_words() -> list[int]:
    """Case 720, M part: per-bit writes of scounteren and mcounteren, then the masks."""
    words: list[int] = []
    for k in range(3, 11):
        words += [1 << k, 1 << k]
    return words + [0x7FF, 0x7FF, 0, 0, 2, 0x7FD]


def simulate() -> dict[str, list[Launch]]:
    """Replay the whole boot in program order and return each record's expected content."""
    hpm = Hpm()
    out: dict[str, list[Launch]] = {}
    out["720/0"] = [run_round(hpm, r, m) for r, m in zip(ENABLES, ("S", "U"))]
    for phase, mode in ((0, "S"), (1, "U")):
        launches = []
        for i, r in enumerate(WRAP):
            if i == 11:
                r = replace(r, ev3=MINH | (UINH if mode == "U" else SINH) | 3)
            launches.append(run_round(hpm, r, mode))
        out[f"700/{phase}"] = launches
    out["701/0"] = [run_round(hpm, r, "S") for r in SERVICE]
    return out


SIM = simulate()
ROUNDS = {"720/0": 2, "700/0": 13, "700/1": 13, "701/0": 3}
LAYOUT = [
    Layout(720, 0, 8 * (22 + SNAP * 2)),
    *(Layout(700, p, 8 * SNAP * 13) for p in range(2)),
    Layout(701, 0, 8 * SNAP * 3),
    *(Layout(710, p, 8 * 28) for p in range(15)),
]
EXCLUSIONS: dict[int, str] = {}


def access_expect(p: int) -> tuple[bool, int, list[int]]:
    """Whether the read is allowed, its value, and the eight case words of case 710."""
    mode, probe, men, sen = ACCESS[p]
    shadow = 0x408
    if probe == "ovf":
        allowed, value = mode == "S", shadow & men
    elif probe in COUNTER_OF_PROBE:
        bit = COUNTER_OF_PROBE[probe]
        allowed = bool(men >> bit & 1) and (mode == "S" or bool(sen >> bit & 1))
        value = SEED3 if bit == 3 else SEED10
    else:
        allowed, value = False, 0
    words = [
        value if allowed else POISON,
        men & 0x7FF,
        sen & 0x7FF,
        SEED3,
        SEED10,
        shadow,
        OF | MINH | 3,
        OF | MINH | 10,
    ]
    return allowed, value, words


def rows_for(key: str) -> list[Cell]:
    """Return the expected words of a launch record, addresses still symbolic."""
    out: list[Cell] = []
    if key == "720/0":
        out += enable_words()
    for launch in SIM[key]:
        out += launch.words
    return out


def case_words(g: int, p: int) -> list[Cell]:
    """Every expected case word of one record (the 20 frame words of case 710 excluded)."""
    if g == 710:
        return list(access_expect(p)[2])
    return rows_for(f"{g}/{p}")


def resolve(t: Trial, words: list[Cell]) -> tuple[int, ...]:
    """Replace symbolic addresses with the linked ones."""
    return tuple(
        t.addr(w[0]) + w[1] if isinstance(w, tuple) else w & MASK for w in words
    )


def portable(words: list[Cell]) -> list[int]:
    """Clear every address word of a record."""
    return [0 if isinstance(w, tuple) else w & MASK for w in words]


EXPECTED = {
    f"{r.case}/{r.phase}": pack(*portable(case_words(r.case, r.phase))) for r in LAYOUT
}


def project(t: Trial) -> bytes:
    """Every word of the record except the addresses of traps and returns."""
    start = 20 if t.row.case == 710 else 0
    expected = case_words(t.row.case, t.row.phase)
    words = list(t.words[start:])
    return pack(
        *(
            0 if isinstance(e, tuple) else w
            for e, w in zip(expected, words, strict=True)
        )
    )


def take_range(t: Trial) -> tuple[int, int]:
    """Return the exact number of raw traps of a record."""
    n = len(expected_traps(t))
    return n, n


def expected_traps(t: Trial) -> list[tuple[int, int]]:
    """Raw takes in order. A launch gives its traps; a harness record gives its probe trap."""
    if t.row.case == 710:
        mode = ACCESS[t.row.phase][0]
        allowed = access_expect(t.row.phase)[0]
        probe = ("S:" if mode == "S" else "") + "site_" + ACCESS[t.row.phase][1]
        if allowed:
            first = (3, t.pc["s_done"]) if mode == "S" else (8, t.addr("u_done"))
        else:
            first = (2, t.addr(probe))
        return [first, (9, t.pc["return_m"])]
    key = t.key
    launches = SIM[key]
    return [(c, t.addr(p[0]) + p[1]) for launch in launches for c, p in launch.traps]


def takes(trials: list[Trial]) -> int:
    """Every raw trap of the boot."""
    return sum(len(expected_traps(t)) for t in trials)


def lower_events(t: Trial) -> list[tuple[int, int]]:
    """(raw takes before it, pc) of every retirement inside the S and U bodies and handler.

    The SRET that ends the handler is counted by counter 10 but does not appear on the commit ports,
    so a retirement at that address is neither required nor compared.
    """
    lo, hi = t.pc["q7_body_wrap"], t.pc["site_h9"] + 4
    seen, out = 0, []
    for e in t.events:
        if e.cause is not None:
            seen += 1
        elif lo <= e.pc < hi and e.pc != t.pc["site_h9"]:
            out.append((seen, e.pc))
    return out


def check_launches(t: Trial) -> None:
    """Words, raw traps and the retired body of every launch of one record."""
    key = t.key
    launches = SIM[key]
    offset = 0
    if key == "720/0":
        words = tuple(enable_words())
        equal(key + " enables", t.words[: len(words)], words)
        offset = len(words)
    expected = [w for launch in launches for w in launch.words]
    equal(key + " snapshot", t.words[offset:], resolve(t, expected))
    equal(
        key + " raw",
        [(e.cause, e.pc) for e in t.traps],
        expected_traps(t),
    )
    seen = 0
    lowers = lower_events(t)
    for i, launch in enumerate(launches):
        n = len(launch.traps)
        got = [pc for k, pc in lowers if seen <= k < seen + n]
        want = [
            t.addr(label) + off for label, off in launch.lower if label != "site_h9"
        ]
        equal(f"{key} retired {i}", got, want)
        seen += n
    assert not [pc for k, pc in lowers if k >= seen], key + " late retirement"


def check_access(t: Trial) -> None:
    """One counter read from U or S under two masks, through the shared trap ledger."""
    p = t.row.phase
    mode, probe, _, _ = ACCESS[p]
    allowed, _, words = access_expect(p)
    site = ("S:" if mode == "S" else "") + "site_" + probe
    equal(t.key + " words", t.words[20:], tuple(words))
    equal(t.key + " retired", len(t.values(site)), 1 if allowed else 0)
    if allowed:
        path = [(3, "S:s_done", t.pc["s_done"])] if mode == "S" else [(8, "u_done", 0)]
    else:
        path = [(2, site, USER_WORDS["site_" + probe])]
    t.ledger(path, supervisor=mode == "S")


def check(t: Trial) -> None:
    """Compare every word and the ordered evidence of one record."""
    if t.row.case == 710:
        check_access(t)
    else:
        check_launches(t)


def challenge(t: Trial) -> None:
    """Corrupt live words and remove or duplicate retired body instructions."""
    module = sys.modules[__name__]
    if t.row.case == 710:
        for index in (0, 10, 20, 21, 22, 23, 25, 27):
            reject(module, t, flip(t, 8 * index))
        return
    n = len(t.words)
    for index in sorted({0, 1, 2, 3, 5, 6, 7, n // 2, n - 2, n - 1}):
        reject(module, t, flip(t, 8 * index))
    lo, hi = t.pc["q7_body_wrap"], t.pc["site_h9"] + 4
    body = [
        i
        for i, e in enumerate(t.events)
        if e.cause is None and lo <= e.pc < hi and e.pc != t.pc["site_h9"]
    ]
    for pick in (body[0], body[len(body) // 2], body[-1]):
        reject(module, t, replace(t, events=t.events[:pick] + t.events[pick + 1 :]))
        reject(
            module,
            t,
            replace(t, events=t.events[: pick + 1] + t.events[pick:]),
        )


def layout_summary() -> dict[str, Any]:
    """Count the records, rounds and traps that the fast tests and the manifest quote."""
    launches = [launch for key in ROUNDS for launch in SIM[key]]
    return dict(
        records=len(LAYOUT),
        rounds=len(launches),
        bodies=sum(1 for launch in launches if launch.traps),
        raw_traps_per_boot=sum(len(launch.traps) for launch in launches) + 2 * 15,
    )
