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

"""Check counter-enable writes, overflow requests, matched-timing twin chains and a revoked file.

Every launch of the program enters an isolated S or U body by MRET, so the retired-branch and
retired-instruction counters can only advance by what the body retires. The checker runs its own
model of the two counters (event selection, mode filters, inhibit bits, carry into OF and the single
sticky pending bit) over the same ordered scenario and requires the recorded words and the retired
program counters to match it.

Five dependent pairs also run as twelve windows each. A window is a marker, the producer, the
consumer and a trailing marker in the same aligned body, entered the same way every time; per data
pair two warm-up windows are followed by A, A, B and A. The checker derives every operand and result
by integer arithmetic, requires the pairs it compares to be eligible (equal public words, equal
operands for the calibration, different operands and results for the matches) and then requires the
retirement cycles of the two windows of each pair, counted from the marker that precedes the chain,
to be identical, slot by slot. A last case revokes the state-enable bit of the supervisor interrupt
file while an identity and an overflow request are pending.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, replace
from typing import Any

from .vector.vector_options import matrix_profile
from .rva23_common import Image, Layout, POISON
from .rva23_order import Event, Trial, equal, flip, pack, reject, sites

NUMBER = 7
APP = "operand_retirement"
SLICE = int(os.environ.get("FROST_RVA23_SLICE", "0"))
assert SLICE == 0, f"unknown slice {SLICE}"
WATCHDOG = 500000
SNAP = 16  # words per launch snapshot
WINW = 28  # words per timing window
WINDOWS = 12  # two data pairs of two warm-ups, A, A, B and A
ORDER = (0, 0, 0, 0, 1, 0)  # operand set of each window of a pair: 0 is A, 1 is B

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


def csrrw(rd: int, csr: int, rs1: int) -> int:
    """CSRRW rd, csr, rs1."""
    return itype(0x73, rd, 1, rs1, csr)


def rtype(funct7: int, rs2: int, rs1: int, funct3: int, rd: int) -> int:
    """OP-format integer word."""
    return funct7 << 25 | rs2 << 20 | rs1 << 15 | funct3 << 12 | rd << 7 | 0x33


def opv(funct6: int, vs2: int, vs1: int, funct3: int, vd: int) -> int:
    """Unmasked OP-V word."""
    return (
        funct6 << 26 | 1 << 25 | vs2 << 20 | vs1 << 15 | funct3 << 12 | vd << 7 | 0x57
    )


ECALL = 0x00000073
SRET = 0x10200073
X0, T0, T1, A0, A1, A2, A3, A4, A5, A6, T6 = 0, 5, 6, 10, 11, 12, 13, 14, 15, 16, 31
STOPEI = 0x15C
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
    "site_e_claim": csrrw(A2, STOPEI, X0),
    "site_e_read": csrr(A3, STOPEI),
    "site_e_ecall": ECALL,
}
# The five dependent pairs: marker, producer, consumer, trailing marker, ECALL.
CHAINS = ("xa", "mx", "va", "vm", "vs")
CHAIN_PAIRS = {
    "xa": (rtype(0, A4, A3, 4, A1), rtype(0, A5, A1, 0, A2)),
    "mx": (rtype(1, A4, A3, 0, A1), rtype(0, A5, A1, 4, A2)),
    "va": (opv(0b000000, 0, 1, 0, 2), opv(0b001011, 2, 1, 0, 3)),
    "vm": (opv(0b011011, 0, 1, 2, 2), opv(0b011010, 2, 1, 2, 3)),
    "vs": (opv(0b010000, 0, 0, 2, A1), rtype(0, A5, A1, 0, A2)),
}
TWIN_WORDS: dict[str, int] = {}
for _c, (_p, _k) in CHAIN_PAIRS.items():
    TWIN_WORDS |= {
        f"site_{_c}_m0": addi(A6, A6, 1),
        f"site_{_c}_p": _p,
        f"site_{_c}_c": _k,
        f"site_{_c}_m1": addi(T6, T6, 1),
        f"site_{_c}_ecall": ECALL,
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
    for label, word in (WORDS | TWIN_WORDS).items():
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
    assert pc["q7_body_topei"] == pc["site_e_claim"]
    assert pc["site_e_read"] == pc["site_e_claim"] + 4 == pc["site_e_ecall"] - 4
    assert all(
        pc["q7_body_wrap"] <= pc[k] < pc["site_h9"] + 4
        for k in ("site_o_csrr", "site_c_lui", "site_n_li", "site_s_en", "site_e_claim")
    )
    lo, hi = pc["q7_body_wrap"], pc["site_h9"] + 4
    assert not lo <= pc["q7_launch"] < hi and not lo <= pc["q7_mvec"] < hi
    # Each twin body is aligned to 64 bytes, five instructions long and in its own cache block.
    twin_lo, twin_hi = pc["q7a_xa"], pc["site_vs_ecall"] + 4
    previous = -1
    for c in CHAINS:
        start = pc[f"q7a_{c}"]
        assert start % 64 == 0 and start == pc[f"site_{c}_m0"] and start > previous
        assert [pc[f"site_{c}_{x}"] for x in ("p", "c", "m1", "ecall")] == [
            start + 4,
            start + 8,
            start + 12,
            start + 16,
        ]
        assert twin_lo <= start and pc[f"site_{c}_ecall"] < twin_hi
        previous = start
    for entry in ("q7a_launch", "q7a_collect"):
        assert not twin_lo <= pc[entry] < twin_hi and not lo <= pc[entry] < hi
    assert hi <= twin_lo or twin_hi <= lo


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


# ---- Case 730: matched-timing twin chains ---------------------------------------------------
ONES = MASK
J1, J2, J3, J4 = (
    0x0123456789ABCDEF,
    0xFEDCBA9876543210,
    0xDEADBEEFDEADBEEF,
    0x5555555555555555,
)
VT_E64_M1, VT_E8_M8, VT_E32_M1 = 0xD8, 0xC3, 0xD0  # tail and mask agnostic
ZERO4, ONES4 = (0,) * 4, (ONES,) * 4
LOW4, LOW4B = tuple(1 << i for i in range(4)), tuple(1 << i for i in range(4, 8))
HIGH4, HIGH4B = (
    tuple(1 << i for i in (63, 62, 61, 60)),
    tuple(1 << i for i in (59, 58, 57, 56)),
)
VECTOR_CHAINS = ("va", "vm", "vs")
ROLES = ("warm", "warm", "A/A first", "A/A second", "B", "A")


@dataclass(frozen=True)
class Operands:
    """The operand block of one window: scalar a3 to a5, vector length and type, lanes of v0 and v1."""

    a3: int = 0
    a4: int = 0
    a5: int = 0
    avl: int = 0
    vtype: int = 0
    v0: tuple[int, ...] = ZERO4
    v1: tuple[int, ...] = ZERO4


def lane_operands(
    vtype: int, avl: int, v0: tuple[int, ...], v1: tuple[int, ...], a5: int = 0
) -> Operands:
    """Build the operands of a vector window."""
    return Operands(0, 0, a5, avl, vtype, v0, v1)


# Per chain and data pair, operand set A then B: zero against all ones, then low against high one-hot.
TWIN_DATA: dict[str, tuple[tuple[Operands, Operands], ...]] = {
    "xa": (
        (Operands(0, 0, 0), Operands(ONES, 0, ONES)),
        (Operands(1, 2, 4), Operands(1 << 63, 1 << 62, 1 << 61)),
    ),
    "mx": (
        (Operands(0, 0, 0), Operands(ONES, ONES, ONES)),
        (Operands(1, 2, 4), Operands(1 << 63, 1, 1 << 61)),
    ),
    "va": (
        (
            lane_operands(VT_E64_M1, 4, ZERO4, ZERO4),
            lane_operands(VT_E64_M1, 4, ONES4, ONES4),
        ),
        (
            lane_operands(VT_E64_M1, 4, LOW4, LOW4B),
            lane_operands(VT_E64_M1, 4, HIGH4, HIGH4B),
        ),
    ),
    "vm": (
        (
            lane_operands(VT_E8_M8, 256, ZERO4, ZERO4),
            lane_operands(VT_E8_M8, 256, ONES4, ZERO4),
        ),
        (
            lane_operands(VT_E8_M8, 256, LOW4, LOW4B),
            lane_operands(VT_E8_M8, 256, HIGH4, HIGH4B),
        ),
    ),
    "vs": (
        (
            lane_operands(
                VT_E32_M1, 8, (0xCAFEF00D00000000, J1, J2, J3), (J3, J2, J1, J4), 0
            ),
            lane_operands(
                VT_E32_M1, 8, (0xCAFEF00DFFFFFFFF, J1, J2, J3), (J3, J2, J1, J4), ONES
            ),
        ),
        (
            lane_operands(
                VT_E32_M1, 8, (0xCAFEF00D00000001, J1, J2, J3), (J3, J2, J1, J4), 4
            ),
            lane_operands(
                VT_E32_M1,
                8,
                (0xCAFEF00D80000000, J1, J2, J3),
                (J3, J2, J1, J4),
                1 << 61,
            ),
        ),
    ),
}


def sext32(x: int) -> int:
    """Sign-extend the low word to 64 bits."""
    x &= 0xFFFFFFFF
    return (x - (x >> 31 << 32)) & MASK


def twin_words(chain: str, o: Operands) -> list[Cell]:
    """Return the expected 28-word record of one window, from integer arithmetic on the operands."""
    a1 = a2 = POISON
    v2: tuple[int, ...] = ZERO4
    v3: tuple[int, ...] = ZERO4
    if chain == "xa":
        a1 = o.a3 ^ o.a4
        a2 = (a1 + o.a5) & MASK
    elif chain == "mx":
        a1 = o.a3 * o.a4 & MASK
        a2 = a1 ^ o.a5
    elif chain == "va":
        v2 = tuple((x + y) & MASK for x, y in zip(o.v0, o.v1, strict=True))
        v3 = tuple(x ^ y for x, y in zip(v2, o.v1, strict=True))
    elif chain == "vm":
        v2 = tuple(x ^ y for x, y in zip(o.v0, o.v1, strict=True))
        v3 = tuple(x | y for x, y in zip(v2, o.v1, strict=True))
    else:
        a1 = sext32(o.v0[0])
        a2 = (a1 + o.a5) & MASK
    row: list[Cell] = [a1, a2, o.a3, o.a4, o.a5, 1, 9, (f"site_{chain}_ecall", 0), 0]
    row += (
        [*o.v0, *o.v1, *v2, *v3, o.avl, matrix_profile(256).expected_vtype(o.vtype)]
        if chain in VECTOR_CHAINS
        else [0] * 18
    )
    row.append(0)
    assert len(row) == WINW
    return row


def twin_launches(chain: str) -> list[Launch]:
    """Twelve windows: per data pair two warm-ups with set A, then A, A, B and A."""
    lower = [(f"site_{chain}_{x}", 0) for x in ("m0", "p", "c", "m1")]
    traps = [(9, (f"site_{chain}_ecall", 0))]
    return [
        Launch(
            twin_words(chain, TWIN_DATA[chain][pair][which]), list(traps), list(lower)
        )
        for pair in range(2)
        for which in ORDER
    ]


# ---- Case 740: the supervisor interrupt file revoked while an identity is pending ----------------
EID = 24
TOP24 = EID << 16 | EID
STATEEN_ALL = 0xDC00000000000000
STATEEN_IMSIC = 1 << 58
SEL_EIE0 = 0xC0
SEIP = 0x200
REVOKE_WORDS = 73


def file_row(top: int, pending: int, stateen: int, mip: int) -> list[int]:
    """Selector, top identity, pending, enable, threshold, delivery, state enable and pending bits."""
    return [SEL_EIE0, top, pending, 1 << EID, 0, 1, stateen, mip]


def revoke_launches(hpm: Hpm) -> list[Launch]:
    """Return the overflow wrap, the denied claim and the retried claim, with machine-mode reads."""
    wrap = run_round(
        hpm, Rnd(MINH | 3, MINH | 10, (-3, -7), True, inh=RUN, body="wrap"), "S"
    )
    overflow = [hpm.ctr[3], hpm.ctr[10], hpm.event(3), hpm.event(10), hpm.shadow]
    both = SEIP | LCOFIP
    denied: list[Cell] = [0, POISON, POISON, POISON, POISON, POISON, 2]
    denied += [("site_e_claim", 0), WORDS["site_e_claim"]]
    denied += [
        *file_row(TOP24, 1 << EID, STATEEN_ALL & ~STATEEN_IMSIC, both),
        *overflow,
    ]
    retried: list[Cell] = [
        0,
        TOP24,
        0,
        POISON,
        POISON,
        POISON,
        9,
        ("site_e_ecall", 0),
        0,
    ]
    retried += [*file_row(0, 0, STATEEN_ALL, LCOFIP), *overflow]
    before: list[Cell] = [*file_row(TOP24, 1 << EID, STATEEN_ALL, both), *overflow]
    launches = [
        Launch(wrap.words + before, wrap.traps, wrap.lower),
        Launch(denied, [(2, ("site_e_claim", 0))], []),
        Launch(
            retried,
            [(9, ("site_e_ecall", 0))],
            [("site_e_claim", 0), ("site_e_read", 0)],
        ),
    ]
    assert sum(len(x.words) for x in launches) == REVOKE_WORDS
    return launches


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
    for c, chain in enumerate(CHAINS):
        out[f"730/{c}"] = twin_launches(chain)
    for phase in range(2):
        out[f"740/{phase}"] = revoke_launches(hpm)
    return out


SIM = simulate()
ROUNDS = {
    "720/0": 2,
    "700/0": 13,
    "700/1": 13,
    "701/0": 3,
    **{f"730/{c}": WINDOWS for c in range(5)},
    **{f"740/{p}": 3 for p in range(2)},
}
LAYOUT = [
    Layout(720, 0, 8 * (22 + SNAP * 2)),
    *(Layout(700, p, 8 * SNAP * 13) for p in range(2)),
    Layout(701, 0, 8 * SNAP * 3),
    *(Layout(710, p, 8 * 28) for p in range(15)),
    *(Layout(730, c, 8 * WINW * WINDOWS) for c in range(5)),
    *(Layout(740, p, 8 * REVOKE_WORDS) for p in range(2)),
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
    seen, out = 0, []
    for e in t.events:
        if e.cause is not None:
            seen += 1
        elif in_body(t, e):
            out.append((seen, e.pc))
    return out


def in_body(t: Trial, e: Event) -> bool:
    """Whether a retirement is inside a counter body, the handler or a twin window."""
    lo, hi = t.pc["q7_body_wrap"], t.pc["site_h9"] + 4
    twin_lo, twin_hi = t.pc["q7a_xa"], t.pc["site_vs_ecall"] + 4
    return (
        e.cause is None
        and e.pc != t.pc["site_h9"]
        and (lo <= e.pc < hi or twin_lo <= e.pc < twin_hi)
    )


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


def twin_groups(t: Trial) -> list[list[Event]]:
    """Split the marked events of a twin record into its twelve windows of five events each."""
    c = CHAINS[t.row.phase]
    pcs = [t.addr(f"site_{c}_{x}") for x in ("m0", "p", "c", "m1")]
    ecall = t.addr(f"site_{c}_ecall")
    marked = [
        e
        for e in t.events
        if (e.cause is None and e.pc in pcs) or (e.cause is not None and e.pc == ecall)
    ]
    if len(marked) != 5 * WINDOWS:
        raise AssertionError(
            f"{t.key} warm: {len(marked)} window events, {5 * WINDOWS} expected "
            "(two warm-up windows, then A, A, B and A for each of two data pairs)"
        )
    groups = [marked[5 * i : 5 * i + 5] for i in range(WINDOWS)]
    for i, g in enumerate(groups):
        equal(f"{t.key} window {i} order", [e.pc for e in g], [*pcs, ecall])
        equal(f"{t.key} window {i} kind", [e.cause for e in g], [None] * 4 + [9])
    return groups


def twin_signature(g: list[Event]) -> tuple[tuple[int, int], ...]:
    """Commit slot and cycle of every event, counted from the marker that precedes the chain."""
    return tuple((e.slot, e.cycle - g[0].cycle) for e in g)


def twin_observed(t: Trial, i: int) -> dict[str, tuple[Any, ...]]:
    """Operands, the two result paths and the public words of window i, as recorded."""
    w = t.words[WINW * i : WINW * (i + 1)]
    ops: tuple[Any, ...]
    public: tuple[Any, ...]
    if CHAINS[t.row.phase] in VECTOR_CHAINS:
        ops = (*w[2:5], *w[9:17])
        public = (w[5], w[6], w[8], w[25], w[26])
    else:
        ops = tuple(w[2:5])
        public = (w[5], w[6], w[8])
    # Each path is the destination of one instruction: a scalar register or a vector register.
    if CHAINS[t.row.phase] in ("va", "vm"):
        paths = (tuple(w[17:21]), tuple(w[21:25]))
    else:
        paths = ((w[0],), (w[1],))
    return dict(ops=ops, paths=paths, public=public)


def check_twin(t: Trial) -> None:
    """Pair eligibility first, then identical retirement timing inside every eligible pair."""
    groups = twin_groups(t)
    pairs = []
    for pair in range(2):
        base = WINDOWS // 2 * pair
        pairs += [
            (pair, "A/A", base + 2, base + 3),
            (pair, "A/B", base + 3, base + 4),
            (pair, "B/A", base + 4, base + 5),
        ]
    for pair, name, i, j in pairs:
        left, right = twin_observed(t, i), twin_observed(t, j)
        where = f"{t.key} eligible {name} of data pair {pair}"
        if left["public"] != right["public"]:
            raise AssertionError(
                f"{where}: public words differ {left['public']} {right['public']}"
            )
        if name == "A/A":
            if left["ops"] != right["ops"]:
                raise AssertionError(
                    f"{where}: the calibration windows carry different operands"
                )
            continue
        if left["ops"] == right["ops"]:
            raise AssertionError(f"{where}: both windows carry the same operands")
        for path in range(2):
            if left["paths"][path] == right["paths"][path]:
                raise AssertionError(f"{where}: result path {path} is not distinct")
    for pair, name, i, j in pairs:
        equal(
            f"{t.key} timing {name} of data pair {pair}",
            twin_signature(groups[i]),
            twin_signature(groups[j]),
        )


def put(t: Trial, index: int, value: int) -> Trial:
    """Replace one payload word of a private copy."""
    words = list(t.words)
    words[index] = value
    return replace(t, data=pack(*words))


def delay(t: Trial, window: int, event: int, cycles: int = 1) -> Trial:
    """Move one event of one window later by whole cycles, leaving everything else alone."""
    groups = twin_groups(t)
    target = groups[window][event]
    index = next(i for i, e in enumerate(t.events) if e is target)
    moved = replace(target, cycle=target.cycle + cycles, time=target.time + cycles)
    return replace(t, events=[*t.events[:index], moved, *t.events[index + 1 :]])


def twin_controls(t: Trial) -> None:
    """Check the matched-timing controls: a one-cycle delta, a missing or unequal precondition."""
    module = sys.modules[__name__]
    groups = twin_groups(t)
    # An artificial delta in any event after cycle zero of a compared window must fail on timing.
    for window in (2, 3, 4, 5, 9):
        for event in (1, 2, 3, 4):
            reject(module, t, delay(t, window, event), "timing")
    reject(module, t, delay(t, 3, 0), "timing")
    # A calibration whose second window carries operand set B is not an A/A calibration.
    second = WINW * 3
    reject(
        module,
        t,
        replace(
            t,
            data=pack(
                *t.words[:second], *t.words[WINW * 4 : WINW * 5], *t.words[WINW * 4 :]
            ),
        ),
        "eligible",
    )
    # Substituting identical operands for B leaves no distinct result: the pair is not a match.
    same = pack(
        *t.words[: WINW * 4], *t.words[WINW * 3 : WINW * 4], *t.words[WINW * 5 :]
    )
    reject(module, t, replace(t, data=same), "eligible")
    # Unequal public words, here the marker count of one window and the vector configuration.
    reject(module, t, put(t, WINW * 4 + 5, 2), "eligible")
    if CHAINS[t.row.phase] in VECTOR_CHAINS:
        reject(module, t, put(t, WINW * 4 + 25, 1), "eligible")
        reject(module, t, put(t, WINW * 4 + 26, 0), "eligible")
    # Without the warm-up windows (or with a window missing) there is no warm control.
    reject(
        module,
        t,
        replace(t, events=[e for e in t.events if e not in groups[0]]),
        "warm",
    )
    reject(
        module,
        t,
        replace(t, events=[e for e in t.events if e not in groups[WINDOWS - 1]]),
        "warm",
    )


def revoke_controls(t: Trial) -> None:
    """Check that a denied claim leaves the file, the selector, the destination and the counters alone."""
    module = sys.modules[__name__]
    denied = 29  # first word of the denied launch
    after = denied + 9  # the file words read from machine mode after the denial
    reject(
        module, t, put(t, after + 2, 0), "snapshot"
    )  # the identity consumed by the denied claim
    reject(module, t, put(t, after + 1, 0), "snapshot")  # the top identity gone
    reject(
        module, t, put(t, after, 0x70), "snapshot"
    )  # the selector changed despite cause 2
    reject(module, t, put(t, after + 3, 0), "snapshot")  # the enable word changed
    reject(module, t, put(t, after + 4, 1), "snapshot")  # the threshold changed
    reject(
        module, t, put(t, after + 6, STATEEN_ALL), "snapshot"
    )  # the revoke not in effect
    reject(module, t, put(t, after + 8, 5), "snapshot")  # a counter changed
    reject(
        module, t, put(t, after + 10, 0), "snapshot"
    )  # an event word lost its OF bit
    reject(
        module, t, put(t, after + 12, 0), "snapshot"
    )  # an overflow indication changed
    reject(
        module, t, put(t, denied + 1, TOP24), "snapshot"
    )  # rd written by the denied access
    reject(
        module, t, put(t, denied + 6, 9), "snapshot"
    )  # the access did not trap with cause 2
    reject(
        module, t, put(t, denied + 8, 0), "snapshot"
    )  # tval is not the original instruction
    retry = after + 13
    reject(
        module, t, put(t, retry + 1, 0), "snapshot"
    )  # the retried claim did not return it
    reject(
        module, t, put(t, retry + 9 + 2, 1 << EID), "snapshot"
    )  # claimed twice or not at all
    # The denied instruction retired, or the claim retired twice.
    claim = t.addr("site_e_claim")
    trap = next(i for i, e in enumerate(t.events) if e.cause == 2)
    extra = Event(t.events[trap].cycle, t.events[trap].time, 0, claim, None)
    reject(
        module,
        t,
        replace(t, events=[*t.events[:trap], extra, *t.events[trap:]]),
        "retired",
    )
    again = next(i for i, e in enumerate(t.events) if e.pc == claim and e.cause is None)
    reject(
        module,
        t,
        replace(
            t, events=[*t.events[: again + 1], t.events[again], *t.events[again + 1 :]]
        ),
        "retired",
    )


def check(t: Trial) -> None:
    """Compare every word and the ordered evidence of one record."""
    if t.row.case == 710:
        check_access(t)
    else:
        if t.row.case == 730:
            check_twin(t)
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
    body = [i for i, e in enumerate(t.events) if in_body(t, e)]
    for pick in (body[0], body[len(body) // 2], body[-1]):
        reject(module, t, replace(t, events=t.events[:pick] + t.events[pick + 1 :]))
        reject(
            module,
            t,
            replace(t, events=t.events[: pick + 1] + t.events[pick:]),
        )
    if t.row.case == 730:
        twin_controls(t)
    if t.row.case == 740:
        revoke_controls(t)


def layout_summary() -> dict[str, Any]:
    """Count the records, rounds and traps that the fast tests and the manifest quote."""
    launches = [launch for key in ROUNDS for launch in SIM[key]]
    return dict(
        records=len(LAYOUT),
        rounds=len(launches),
        bodies=sum(1 for launch in launches if launch.traps),
        raw_traps_per_boot=sum(len(launch.traps) for launch in launches) + 2 * 15,
    )
