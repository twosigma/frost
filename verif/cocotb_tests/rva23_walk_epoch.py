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

"""Check Sv39 root changes, NAPOT groups, Svade repair and nested supervisor/machine returns.

Slice 0 is the bounded ordinary-CI selection. Slice 1 changes roots under ASIDs 0, 511 and raw
ASIDs with bits above the implemented width, and loads at the canonical edges of Sv39 and through
1 GiB and 2 MiB leaves. Slice 2 repeats the 16-entry NAPOT change with every invalidation
instruction form (SFENCE.VMA, and the SFENCE.W.INVAL, SINVAL.VMA, SFENCE.INVAL.IR bracket, each
with no operand, an address, an ASID, or both). Slice 3 loads through leaves with every Svade,
leaf-bit 54 to 60 (under RVY with mstatus.YRGE clear, bit 58 is pte.y and leaves ordinary
access permissions unchanged while bits 54 to 57 and 59 to 60 still fault; with FROST_RVY=0,
all seven fault), RSW, PBMT, N and permission variant and with four more pointer-masking tags.

Every expectation comes from a little-endian Python image of the page tables and pads the program
builds, an independent Sv39 translation (with Svnapot, Svade and the build's RVY leaf-bit rule)
and an independent model of the privilege-stack updates. The words the program records are only
compared with that result, and the retirement order of every labeled probe site is checked in
program order.
"""

import copy
import os
import struct
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .rva23_common import POISON, Layout
from .rva23_order import Trial, equal, flip, pack, reject, sites

_TESTS_DIR = Path(__file__).resolve().parents[2] / "tests"
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from sim_rvy import resolve_rvy_args, rvy_enabled  # noqa: E402

NUMBER = 6
APP = "walk_epoch_cross"
SLICE = int(os.environ.get("FROST_RVA23_SLICE", "0"))
assert SLICE in (0, 1, 2, 3), f"unknown slice {SLICE}"
WATCHDOG = 450000

# Sv39 PTE bits 60:54. Under RVY with mstatus.YRGE clear, leaf bit 58 (pte.y)
# is defined and imposes no fault on ordinary integer accesses; bits 54..57 and
# 59..60 remain reserved on leaves, and all of bits 54..60 remain reserved on
# non-leaf PTEs and whenever RVY is disabled (FROST_RVY=0). Non-leaf PTEs also
# reserve N and PBMT (bits 63:61).
PTE_RESERVED_BITS = tuple(range(54, 61))
PTE_RESERVED_MASK = 0x7F
PTE_RVY_LEAF_Y_BIT = 58
PTE_RVY_LEAF_RESERVED_MASK = PTE_RESERVED_MASK & ~(1 << (PTE_RVY_LEAF_Y_BIT - 54))


def simulation_rvy_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Report whether the selected Verilator build defines FROST_RVY."""
    if env is None:
        env = {
            name: value
            for name in ("FROST_RVY", "FROST_RVY_HYBRID")
            if (value := os.environ.get(name)) is not None
        }
        extra_args = os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "")
    else:
        extra_args = env.get("FROST_VERILATOR_EXTRA_ARGS", "")
    return rvy_enabled(resolve_rvy_args(extra_args, env))


RVY = simulation_rvy_enabled()

WINDOW = 0x40000000
SEED = 0x5A00000000000000
SENTINEL = 0x89ABCDEF01234567
GUARD = 0x1BADC0DE1BADC0DE
NEWVAL = 0x6E65772D70613031
PXVAL, PYVAL = 0x70782D6F6C643031, 0x70792D6E65773032
ADSTORE = 0x7E57DA7A7E57DA7A
STCE, PBMTE, ADUE = 1 << 63, 1 << 62, 1 << 61
MENV = 0xF0
VI, VD = 0x82000000, 0x82001000
MARKS = (0x11, 0x2A, 0x3B)
NB, NN = 0x401F0000, 0x40200000
NAPOT = {1: 0x81300000, 2: 0x81310000}
NEIGHBOR, NEIGHBOR_TABLE = 0x81320000, 0x81007000
OFF_DATA, OFF_VEC = 0x7F0, 0x7C0
LOAD_VA, SENT_VA = WINDOW + 0x8000, WINDOW + 0x5000
NEW_PA, SENT_PA = 0x81330000, 0x81331000
PMM_VA, PMM_PX, PMM_PY = WINDOW + 0x9000, 0x81340000, 0x81341000
XPAGE1, XPAGE2 = 0x81342000, 0x81343000
X1_VA, X2_VA = WINDOW + 0x6000, WINDOW + 0x7000
PRIVPG, RESULT = 0x81102000, 0x81113000
TAG = 0x5A << 57
YOUNG = 0xFEDCBA8B
RW, S_RWX = 0xD7, 0xCF


def rt(j: int) -> int:
    """Root j of the 64 KiB-stride table area."""
    return 0x81000000 + 0x10000 * j


def view_code(v: int) -> int:
    """Physical page of the stable instruction page seen by view v (0 is the Bare identity)."""
    return VI + 0x100000 * v


def view_data(v: int) -> int:
    """Physical page of the stable data page seen by view v."""
    return VD + 0x100000 * v


# Slice 1: a root whose slots 255, 256 and 511 lead through three levels to a marker page, slots 3
# and 5 are 1 GiB leaves, and slot 7 holds two 2 MiB leaves. The harness keeps the user-text alias in slot 4
# (BRAM) or 6 (DDR), so no edge uses those. Slice 3: leaf variants of one data page.
EDGE_ROOT = 6
ASIDS = (
    (0, 511, 0, 0),
    (511, 0, 511, 511),
    (0xFE01, 0x8002, 0xFE01, 1),
)  # ASIDs written at steps 1 to 3 and the ASID the step-3 SFENCE.VMA names
EDGE_VA = (
    0x3FFFFFFFF8,
    0xFFFFFFC000000000,
    0xFFFFFFFFFFFFFFF8,
    0x4000000000,
    0xFFFFFFBFFFFFFFF8,
    0x0,
    0xC2001000,
    0x140001000,
    0x1C0201000,
    0x1C0401000,
)
VAR_PA, VAR_MARK = 0x81350000, 0x76617269616E7430
VAR_FLAGS = (
    0xD7 | 1 << 8,
    0xD7 | 2 << 8,
    0xD7 | 3 << 8,
    0x97,
    0x57,
    0xD5,
    0xD9,
    0xC7,
    0xD6,
    *(0xD7 | 1 << bit for bit in PTE_RESERVED_BITS),
    0xD7 | 3 << 61,
    0xD7 | 1 << 63,
    0xDF,
    0xDB,
)


def ep(i: int) -> int:
    """Page i of the slice-1 table and data pool."""
    return rt(7) + 0x1000 * i


def edge_mark(n: int) -> int:
    """Marker doubleword of slice-1 chain n."""
    return SEED + 0x1000000 * (n + 1) + 0x33


def var_va(v: int) -> int:
    """Virtual page of slice-3 variant v."""
    return WINDOW + 0x1000 * (16 + v)


PAGES = (
    *(rt(j) + i * 4096 for j in range(6) for i in range(5)),
    rt(1) + 0x5000,
    rt(1) + 0x6000,
    rt(2) + 0x5000,
    rt(2) + 0x6000,
    NEIGHBOR_TABLE,
    PRIVPG,
    RESULT,
    *(p for v in range(3) for p in (view_code(v), view_data(v))),
    *(base + 4096 * i for base in NAPOT.values() for i in range(16)),
    NEIGHBOR,
    NEW_PA,
    SENT_PA,
    PMM_PX,
    PMM_PY,
    XPAGE1,
    XPAGE2,
    *(
        [rt(EDGE_ROOT) + i * 4096 for i in range(5)] + [ep(i) for i in range(10)]
        if SLICE == 1
        else [VAR_PA]
        if SLICE == 3
        else []
    ),
)


def groups(slice_id: int) -> dict[int, list[tuple[int, int]]]:
    """Case id -> [(phase, case words)] in the order the program runs them."""
    return {
        0: {
            600: [(0, 20), (1, 10), (2, 10)],
            601: [(0, 28), (1, 56), (2, 56)],
            602: [(0, 40), (1, 40)],
            603: [(0, 20), (1, 20), (2, 9)],
            604: [(0, 4), (1, 4)],
            605: [(0, 4), (1, 4)],
        },
        1: {
            610: [(p, 20) for p in range(3)],
            611: [(p, 4) for p in range(len(EDGE_VA))],
        },
        2: {620: [(p, 56) for p in range(16)], 621: [(0, 4)]},
        3: {
            630: [(p, 4) for p in range(len(VAR_FLAGS))],
            631: [(p, 4) for p in range(4)],
        },
    }[slice_id]


def layout(slice_id: int) -> list[Layout]:
    """One fixed-size record per phase of a slice."""
    return [
        Layout(g, p, 8 * (20 + n))
        for g, rows in groups(slice_id).items()
        for p, n in rows
    ]


GROUPS = groups(SLICE)
LAYOUT = layout(SLICE)
EXCLUSIONS: dict[int, str] = {}
SIZE = {f"{g}/{p}": n for g, rows in GROUPS.items() for p, n in rows}
INVAL_FORMS = 8
INVAL_PER_ADDRESS = (1, 3, 5, 7)  # forms that fence the sixteen subpages one by one


# ---------------------------------------------------------------------------------------------
# Independent memory image and Sv39 translation
# ---------------------------------------------------------------------------------------------
class Mem:
    """Sparse little-endian physical memory: every unwritten byte reads zero."""

    def __init__(self) -> None:
        """Start empty."""
        self.pages: dict[int, bytearray] = {}

    def put(self, pa: int, value: int, size: int = 8) -> None:
        """Store a little-endian value inside one page."""
        page = self.pages.setdefault(pa >> 12, bytearray(4096))
        off = pa & 4095
        assert off + size <= 4096, f"store {pa:#x} crosses a page"
        page[off : off + size] = (value & ((1 << (8 * size)) - 1)).to_bytes(
            size, "little"
        )

    def get(self, pa: int, size: int = 8) -> int:
        """Load a little-endian value from one page."""
        page = self.pages.get(pa >> 12)
        off = pa & 4095
        assert off + size <= 4096, f"load {pa:#x} crosses a page"
        return int.from_bytes(page[off : off + size], "little") if page else 0

    def clear(self, pa: int, pages: int = 1) -> None:
        """Zero whole pages."""
        for i in range(pages):
            self.pages[(pa >> 12) + i] = bytearray(4096)


def leaf(pa: int) -> int:
    """PPN field of a PTE for a 4 KiB-aligned physical address."""
    return (pa >> 12) << 10


def napot_pte(region: int, flags: int) -> int:
    """Svnapot leaf: N set and PPN[3:0] = 0b1000 over a 64 KiB-aligned region."""
    assert not region & 0xFFFF
    return (((region >> 12) | 8) << 10) | (1 << 63) | flags


def harness_tables(mem: Mem, root: int) -> int:
    """Five table pages of the shared harness without the user-text alias. Returns the leaf."""
    mid, lf = root + 0x1000, root + 0x2000
    mem.clear(root, 5)
    mem.put(root, S_RWX)
    mem.put(root + 16, leaf(0x80000000) | S_RWX)
    mem.put(root + 8, leaf(mid) | 1)
    mem.put(mid, leaf(lf) | 1)
    mem.put(lf, leaf(PRIVPG) | RW)
    mem.put(lf + 24, leaf(RESULT) | RW)
    return lf


def put_pad(mem: Mem, pa: int, mark: int) -> None:
    """Addi t3, zero, mark ; ret."""
    mem.put(pa, 0xE13 | mark << 20, 4)
    mem.put(pa + 4, 0x8067, 4)


def view_datum(v: int) -> int:
    """Marker doubleword of the data page of view v."""
    return SEED + 0x0101010100 * (v + 1) + 7


def napot_datum(v: int, i: int) -> int:
    """Doubleword inside subpage i of region v."""
    return SEED + 0x1000000 * v + 0x100 * i + 0x11


def napot_element(v: int, i: int, j: int) -> int:
    """Element j of the four-element vector inside subpage i of region v."""
    return 0xA0000000 | v << 20 | i << 8 | j


def image() -> Mem:
    """Every byte the program builds before its first case, in the order it builds them."""
    m = Mem()
    harness_tables(m, rt(0))
    for v in range(3):
        put_pad(m, view_code(v), MARKS[v])
        m.put(view_data(v), view_datum(v))
    for v, root in ((1, rt(1)), (2, rt(2))):
        harness_tables(m, root)
        mid2, l0 = root + 0x5000, root + 0x6000
        m.clear(mid2, 2)
        for k in range(512):
            m.put(mid2 + 8 * k, leaf(0x80000000 + k * 0x200000) | S_RWX)
        m.put(mid2 + 8 * ((VI >> 21) & 511), leaf(l0) | 1)
        m.put(l0 + 8 * ((VI >> 12) & 511), leaf(view_code(v)) | 0x4B)
        m.put(l0 + 8 * ((VD >> 12) & 511), leaf(view_data(v)) | 0xC7)
        m.put(root + 16, leaf(mid2) | 1)
    for v, base in NAPOT.items():
        for i in range(16):
            page = base + 4096 * i
            put_pad(m, page, 0x100 * v + i)
            m.put(page + OFF_DATA, napot_datum(v, i))
            for j in range(4):
                m.put(page + OFF_VEC + 4 * j, napot_element(v, i, j), 4)
    put_pad(m, NEIGHBOR, 0x7F1)
    m.put(NEIGHBOR + OFF_DATA, SEED + 0x77)
    for j in range(4):
        m.put(NEIGHBOR + OFF_VEC + 4 * j, 0xB0000000 | j, 4)
    m.clear(NEIGHBOR_TABLE)
    m.put(NEIGHBOR_TABLE, leaf(NEIGHBOR) | S_RWX)
    m.put(rt(0) + 0x1000 + 8, leaf(NEIGHBOR_TABLE) | 1)
    alt = harness_tables(m, rt(3))
    m.put(alt + 8 * 5, leaf(SENT_PA) | RW)
    m.put(alt + 8 * 8, leaf(NEW_PA) | RW)
    for j, pa in ((4, PMM_PX), (5, PMM_PY)):
        m.put(harness_tables(m, rt(j)) + 8 * 9, leaf(pa) | RW)
    m.put(PMM_PX, PXVAL)
    m.put(PMM_PY, PYVAL)
    return m


def image_of(slice_id: int) -> Mem:
    """Return the slice-0 image plus the pages one slice builds before its first case."""
    m = image()
    if slice_id == 1:
        harness_tables(m, rt(EDGE_ROOT))
        root = rt(EDGE_ROOT)
        for slot, n, j1, j0, off in (
            (255, 0, 511, 511, 0xFF8),
            (256, 1, 0, 0, 0),
            (511, 2, 511, 511, 0xFF8),
        ):
            l1, l0, data = ep(3 * n), ep(3 * n + 1), ep(3 * n + 2)
            m.clear(l1, 1)
            m.clear(l0, 1)
            m.clear(data, 1)
            m.put(root + 8 * slot, leaf(l1) | 1)
            m.put(l1 + 8 * j1, leaf(l0) | 1)
            m.put(l0 + 8 * j0, leaf(data) | RW)
            m.put(data + off, edge_mark(n))
        m.put(root + 8 * 3, leaf(0x80000000) | RW)
        m.put(root + 8 * 5, leaf(0x80200000) | RW)
        m.clear(ep(9), 1)
        m.put(root + 8 * 7, leaf(ep(9)) | 1)
        m.put(ep(9) + 8, leaf(0x82000000) | RW)
        m.put(ep(9) + 16, leaf(0x82001000) | RW)
    if slice_id == 2:
        m.put(rt(0) + 0x2000 + 8 * 5, leaf(SENT_PA) | RW)
        m.put(SENT_PA, SENTINEL)
    if slice_id == 3:
        for v, flags in enumerate(VAR_FLAGS):
            m.put(rt(0) + 0x2000 + 8 * (16 + v), leaf(VAR_PA) | flags)
        m.put(VAR_PA, VAR_MARK)
    return m


IMAGE = image_of(SLICE)


class FaultError(Exception):
    """A translation fault: the cause of the page fault for the access class."""

    def __init__(self, cause: int) -> None:
        """Remember the cause."""
        super().__init__(cause)
        self.cause = cause


FAULT = {"fetch": 12, "load": 13, "store": 15}


def satp_value(mode: int, asid: int, ppn: int) -> int:
    """Legal satp: nine implemented ASID bits and forty-four PPN bits."""
    return mode << 60 | (asid & 0x1FF) << 44 | (ppn & ((1 << 44) - 1))


def sat(root: int, asid: int) -> int:
    """Satp of an Sv39 root and an ASID."""
    return satp_value(8, asid, root >> 12)


def translate(
    mem: Mem,
    satp: int,
    va: int,
    access: str,
    priv: str = "S",
    sum_: bool = False,
    mxr: bool = False,
    *,
    rvy: bool = RVY,
) -> int:
    """Bare or Sv39 with Svnapot, Svade and RVY leaf bit 58 (YRGE clear).

    Returns the physical address, or raises FaultError for the access class.
    """
    mode = satp >> 60
    if mode == 0:
        return va
    assert mode == 8, "only Bare and Sv39 translate"
    cause = FAULT[access]
    if va >> 38 not in (0, (1 << 26) - 1):
        raise FaultError(cause)
    table = (satp & ((1 << 44) - 1)) << 12
    for level in (2, 1, 0):
        pte = mem.get(table + 8 * ((va >> (12 + 9 * level)) & 511))
        if not pte & 1 or pte & 6 == 4 or (pte >> 61) & 3 == 3:
            raise FaultError(cause)
        if not pte & 14:
            # Non-leaf PTEs reserve N and PBMT (bits 63:61), 60:54, D, A and U.
            if (pte >> 54) & PTE_RESERVED_MASK or pte & 0xC0 or pte & 0x10 or pte >> 61:
                raise FaultError(cause)
            table = ((pte >> 10) & ((1 << 44) - 1)) << 12
            continue
        reserved_mask = PTE_RVY_LEAF_RESERVED_MASK if rvy else PTE_RESERVED_MASK
        if (pte >> 54) & reserved_mask:
            raise FaultError(cause)
        ppn = (pte >> 10) & ((1 << 44) - 1)
        low = (1 << (9 * level)) - 1
        if ppn & low:
            raise FaultError(cause)
        if pte >> 63:
            if level or ppn & 0xF != 8:
                raise FaultError(cause)
            ppn = (ppn & ~0xF) | (va >> 12) & 0xF
        ppn = (ppn & ~low) | (va >> 12) & low
        user = bool(pte & 0x10)
        if priv == "U" and not user:
            raise FaultError(cause)
        if priv == "S" and user and (access == "fetch" or not sum_):
            raise FaultError(cause)
        need = {"fetch": 8, "store": 4}.get(access, 2)
        if not pte & need and not (access == "load" and mxr and pte & 8):
            raise FaultError(cause)
        if not pte & 0x40 or (access == "store" and not pte & 0x80):
            raise FaultError(cause)
        return ppn << 12 | va & 4095
    raise FaultError(cause)


def mark_at(mem: Mem, pa: int) -> int:
    """Return the immediate of the `addi t3, zero, imm` at the first word of a pad."""
    word = mem.get(pa, 4)
    assert word & 0xFFFFF == 0xE13 and mem.get(pa + 4, 4) == 0x8067, (
        f"no pad at {pa:#x}"
    )
    return word >> 20


def fetch_mark(mem: Mem, satp: int, va: int, *, rvy: bool = RVY) -> int:
    """Marker fetched and executed at a virtual address."""
    return mark_at(mem, translate(mem, satp, va, "fetch", rvy=rvy))


def load_dword(
    mem: Mem, satp: int, va: int, priv: str = "S", *, rvy: bool = RVY
) -> int:
    """Doubleword read by a load."""
    return mem.get(translate(mem, satp, va, "load", priv, rvy=rvy))


def load_vector(mem: Mem, satp: int, va: int, *, rvy: bool = RVY) -> tuple[int, int]:
    """Four 32-bit elements as the two doublewords the program stores."""
    pa = translate(mem, satp, va, "load", rvy=rvy)
    return mem.get(pa), mem.get(pa + 8)


def pmm_address(va: int, pmlen: int) -> int:
    """Effective address of a tagged pointer under Sv39: copy bit 63 - pmlen into the tag."""
    if not pmlen:
        return va
    top = ((1 << pmlen) - 1) << (64 - pmlen)
    return (va | top) if va >> (63 - pmlen) & 1 else va & ~top


# ---------------------------------------------------------------------------------------------
# Privilege-stack model
# ---------------------------------------------------------------------------------------------
SIE, MIE, SPIE, MPIE, SPP, MPRV = 1 << 1, 1 << 3, 1 << 5, 1 << 7, 1 << 8, 1 << 17
MPP_MASK, MPP_S = 3 << 11, 1 << 11
SSTATUS = 0x80000003000DE762
SWRITE = SIE | SPIE | SPP | 3 << 9 | 3 << 13 | 1 << 18 | 1 << 19
BASE_STATUS = (
    1 << 63 | 2 << 34 | 2 << 32 | 3 << 13 | 3 << 9
)  # SD, SXL=UXL=2, FS and VS Dirty


def mret(st: int) -> tuple[int, int]:
    """MRET: the new status and the privilege it returns to. MPRV clears below M."""
    target = st >> 11 & 3
    new = st & ~(MIE | MPIE | MPP_MASK)
    new |= (MIE if st & MPIE else 0) | MPIE
    return (new if target == 3 else new & ~MPRV), target


def sret(st: int) -> tuple[int, int]:
    """SRET: SPP is below M, so MPRV clears."""
    target = st >> 8 & 1
    new = st & ~(SIE | SPIE | SPP | MPRV)
    return new | (SIE if st & SPIE else 0) | SPIE, target


def trap_s(st: int, origin_s: bool) -> int:
    """Enter a delegated trap: SPIE <- SIE, SIE <- 0, SPP <- origin."""
    new = st & ~(SIE | SPIE | SPP)
    return new | (SPIE if st & SIE else 0) | (SPP if origin_s else 0)


def trap_m(st: int, origin: int) -> int:
    """Machine trap entry: MPIE <- MIE, MIE <- 0, MPP <- origin."""
    new = st & ~(MIE | MPIE | MPP_MASK)
    return new | (MPIE if st & MIE else 0) | origin << 11


def write_sstatus(st: int, value: int) -> int:
    """CSRW sstatus changes only the supervisor-writable bits."""
    return (st & ~SWRITE) | (value & SWRITE)


def stack(kind: str, p: int = 0) -> dict[str, int]:
    """Status words of a probe that enters from M, traps to S and returns to M.

    kind: "s" a supervisor probe, "s_retry" a supervisor probe that is repaired and resumed once,
    "u" a user probe, "nested" a user probe with an ECALL to M between two delegated traps.
    p presets SIE, SPIE and MPIE before the entry.
    """
    st = BASE_STATUS | MPP_S | ((SIE | SPIE | MPIE) if p else 0)
    out = {"m_before": st}
    st, _ = mret(st)
    out["s_before"] = st & SSTATUS
    if kind in ("u", "nested"):
        st, _ = sret(st)
    st = trap_s(st, kind in ("s", "s_retry"))
    out["first"] = st & SSTATUS
    if kind == "s_retry":
        st, _ = sret(write_sstatus(st, out["first"]))
        st = trap_s(st, True)
    if kind == "nested":
        st = trap_m(st, 1)
        out["hop_s"], out["hop_m"] = st & SSTATUS, st
        st, _ = mret(st | MPRV)
        st, _ = sret(write_sstatus(st, out["first"]))
        st = trap_s(st, False)
    out["last"] = st & SSTATUS
    out["m"] = trap_m(st, 1)
    return out


# ---------------------------------------------------------------------------------------------
# Cases: expected record words, ordered retirements and the raw trap path of every trial
# ---------------------------------------------------------------------------------------------
@dataclass
class Case:
    """One trial: record words, ordered sites, raw trap path and the status model."""

    words: list[int]
    items: list[tuple[Any, Any]] = field(default_factory=list)
    path: list[tuple[int, Any, Any, str]] = field(default_factory=list)
    tail: dict[int, Any] = field(default_factory=dict)
    retries: tuple[str, ...] = ()
    kind: str = "s"
    p: int = 0
    entries: int = 1


S_DONE = (3, "S:s_done", ("pc", "s_done"), "S")
# The commit port reports a placeholder for a CSR read: the value is checked where it is stored.
ANY = "any"


def link(label: str) -> tuple[str, str]:
    """Name the expected writeback of a JALR at a labeled site."""
    return ("link", label)


def case_roots(asids: tuple[int, int, int] = (1, 2, 1)) -> Case:
    """Bare, root A, root B, B under A's ASID after invalidation, Bare."""
    mem = IMAGE
    satps = [0, sat(rt(1), asids[0]), sat(rt(2), asids[1]), sat(rt(2), asids[2]), 0]
    words: list[int] = []
    items: list[tuple[Any, Any]] = []
    for n, s in enumerate(satps):
        if n:
            items += [(f"S:site_wsatp_{n}", None), (f"S:site_wsfence_{n}", None)]
            items += [(f"S:site_wfencei_{n}", None)]
        mark, data = fetch_mark(mem, s, VI), load_dword(mem, s, VD)
        items += [(f"S:site_rcall1_{n}", link(f"S:site_rcall1_{n}")), (VI, mark)]
        items += [(f"S:site_rback1_{n}", None), (f"S:site_rld_{n}", data)]
        items += [(f"S:site_rcall2_{n}", link(f"S:site_rcall2_{n}")), (VI, mark)]
        items += [(f"S:site_rback2_{n}", None), (f"S:site_rsatp_{n}", ANY)]
        words += [mark, data, mark, s]
    return Case(words, items, [S_DONE])


ATTEMPTS = (
    (9 << 60 | 0x155 << 44 | 0x81020, 10 << 60 | 0x002 << 44 | 0x81030),
    (9 << 60 | 0x1FF << 44 | 0x81040, 10 << 60 | 0x0AA << 44 | 0x81050),
)


def case_mode(p: int) -> Case:
    """MODE 9 and 10 written from Bare and from Sv39: no exception, the old satp stays."""
    mem = IMAGE
    s = 0 if p == 0 else sat(rt(1), 1)
    mark, data = fetch_mark(mem, s, VI), load_dword(mem, s, VD)
    words: list[int] = []
    items: list[tuple[Any, Any]] = []
    for k, written in enumerate(ATTEMPTS[p]):
        words += [s, written, s, mark, data]
        items += [
            (f"S:site_mold_{k}", ANY),
            (f"S:site_mwr_{k}", None),
            (f"S:site_mnew_{k}", ANY),
            (f"S:site_mcall_{k}", link(f"S:site_mcall_{k}")),
            (VI, mark),
            (f"S:site_mld_{k}", data),
        ]
    return Case(words, items, [S_DONE])


def pte_addr(i: int) -> int:
    """Address of L0 entry 496 + i of the first root."""
    return rt(0) + 0x2000 + 8 * (496 + i)


def fill_region(mem: Mem, region: int, flags: int) -> None:
    """Map all sixteen entries to one 64 KiB region."""
    for i in range(16):
        mem.put(pte_addr(i), napot_pte(region, flags))


def visit(mem: Mem, satp: int, items: list, words: list[int]) -> None:
    """First, last and neighbor through the instruction, scalar and vector paths."""
    for va in (NB, NB + 15 * 4096, NN):
        mark = fetch_mark(mem, satp, va)
        data = load_dword(mem, satp, va + OFF_DATA)
        vec = load_vector(mem, satp, va + OFF_VEC)
        items += [
            ("S:site_ncall", link("S:site_ncall")),
            (va, mark),
            ("S:site_nback", None),
            ("S:site_nload", data),
            ("S:site_nvle", None),
            ("S:site_nvse", None),
        ]
        words += [mark, data, *vec]


def all16(mem: Mem, satp: int, items: list, words: list[int]) -> None:
    """Read the data doubleword of every subpage in ascending order."""
    for i in range(16):
        data = load_dword(mem, satp, NB + 4096 * i + OFF_DATA)
        items.append(("S:site_nall", data))
        words.append(data)


def case_napot_read() -> Case:
    """First, last and neighbor, then every subpage."""
    mem = copy.deepcopy(IMAGE)
    fill_region(mem, NAPOT[1], S_RWX)
    satp = sat(rt(0), 1)
    words: list[int] = []
    items: list[tuple[Any, Any]] = []
    visit(mem, satp, items, words)
    all16(mem, satp, items, words)
    return Case(words, items, [S_DONE])


def case_napot_change(local: int) -> Case:
    """Warm A, invalidate, install B, invalidate, consume B: global or VA and ASID scope."""
    mem = copy.deepcopy(IMAGE)
    fill_region(mem, NAPOT[1], S_RWX)
    satp = sat(rt(0), 1)
    words: list[int] = []
    items: list[tuple[Any, Any]] = []
    visit(mem, satp, items, words)
    for i in range(16):
        items.append((f"S:site_pinv_{local}", None))
        mem.put(pte_addr(i), 0)
    items.append((f"S:site_pfence1_{local}", None))
    items += [("S:site_plocal1", None)] * 16 if local else [("S:site_psfence1", None)]
    for i in range(16):
        items.append((f"S:site_pinst_{local}", None))
        mem.put(pte_addr(i), napot_pte(NAPOT[2], S_RWX))
    items.append((f"S:site_pfence2_{local}", None))
    items += [("S:site_plocal2", None)] * 16 if local else [("S:site_psfence2", None)]
    items.append((f"S:site_pfencei_{local}", None))
    visit(mem, satp, items, words)
    all16(mem, satp, items, words)
    words += [mem.get(pte_addr(i)) for i in range(16)]
    return Case(words, items, [S_DONE])


def case_ad(p: int) -> Case:
    """Svade: the fault leaves every entry alone, the repair covers all sixteen, one effect."""
    mem = copy.deepcopy(IMAGE)
    flags, access = (0x4F, "store") if p else (0x8F, "load")
    fill_region(mem, NAPOT[1], flags)
    satp = sat(rt(0), 1)
    va = NB + 5 * 4096 + OFF_DATA
    try:
        translate(mem, satp, va, access)
        raise AssertionError("the unrepaired entries must refuse the access")
    except FaultError as fault:
        cause = fault.cause
    assert cause == (15 if p else 13)
    old = napot_datum(1, 5)
    words = [STCE | PBMTE | ADUE | MENV, STCE | PBMTE | MENV]
    words += [napot_pte(NAPOT[1], flags)] * 16 + [old]
    repaired = flags | (0x80 if p else 0x40)
    fill_region(mem, NAPOT[1], repaired)
    assert translate(mem, satp, va, access) == NAPOT[1] + 5 * 4096 + OFF_DATA
    words += [napot_pte(NAPOT[1], repaired)] * 16
    words += [POISON if p else old, ADSTORE if p else old]
    label = "S:site_adstore" if p else "S:site_adload"
    return Case(
        words,
        [(label, None if p else old)],
        [(cause, label, va, "S"), S_DONE],
        retries=(label,),
        kind="s_retry",
        entries=2,
    )


def case_nested(p: int) -> Case:
    """U load page fault, a younger illegal instruction, an ECALL to M and the retry."""
    mem = copy.deepcopy(IMAGE)
    mem.put(rt(0) + 0x2000 + 8 * 5, leaf(SENT_PA) | RW)
    mem.put(rt(0) + 0x2000 + 8 * 8, 0)
    mem.put(SENT_PA, SENTINEL)
    mem.put(SENT_PA + 8, POISON)
    mem.put(NEW_PA, NEWVAL)
    mem.put(NEW_PA + 8, POISON)
    sv = stack("nested", p)
    first, second = sat(rt(0), 1), sat(rt(3), 1)
    try:
        translate(mem, first, LOAD_VA, "load", "U")
        raise AssertionError("the first root must refuse the load")
    except FaultError as fault:
        assert fault.cause == 13
    loaded = load_dword(mem, second, LOAD_VA, "U")
    sentinel = load_dword(mem, first, SENT_VA, "U")
    mem.put(translate(mem, first, SENT_VA + 8, "store", "U"), sentinel)
    words = [
        GUARD,
        loaded,
        sentinel,
        sentinel,
        mem.get(SENT_PA + 8),
        13,
        LOAD_VA,
        sv["hop_s"],
        9,
        0,
        sv["hop_m"],
        1,
        first,
        second,
        sv["m_before"],
        sv["s_before"],
        second,
        mem.get(NEW_PA + 8),
        POISON,
        POISON,
    ]
    items = [
        ("site_csent", sentinel),
        ("site_cwrite", None),
        ("hop_resume", None),
        ("site_cload", loaded),
    ]
    path = [
        (13, "site_cload", LOAD_VA, "S"),
        (9, "hop_site", 0, "hop"),
        (2, "site_cyoung", YOUNG, "S"),
    ]
    return Case(
        words,
        items,
        path,
        tail={18: "site_cload", 19: "hop_site"},
        retries=("site_cload",),
        kind="nested",
        p=p,
        entries=3,
    )


def case_split() -> Case:
    """Split a 32-bit instruction so its second parcel lies on a page without execute permission."""
    lo, hi = bytearray(32), bytearray(32)
    lo[28:30] = struct.pack("<H", 0x0001)
    lo[30:32] = struct.pack("<H", 0x0E13)
    hi[0:2] = struct.pack("<H", 0x0440)
    hi[2:4] = struct.pack("<H", 0x8082)
    words = [POISON, *struct.unpack("<4Q", bytes(lo)), *struct.unpack("<4Q", bytes(hi))]
    items = [("site_split_call", link("site_split_call")), (X1_VA + 4092, None)]
    return Case(words, items, [(12, X1_VA + 4094, X2_VA, "S")], kind="u")


def case_return() -> Case:
    """Model an MRET from M to M that keeps MPRV, then an ECALL from U ends the trial."""
    before = BASE_STATUS | MPIE
    after, _ = mret(before | MPP_MASK | MPRV)
    return Case([before, after, POISON, POISON], [], [(8, "u_done", 0, "S")], kind="u")


def case_deny() -> Case:
    """Read a good user page, then load a supervisor-only region from U: page fault, no data."""
    mem = copy.deepcopy(IMAGE)
    fill_region(mem, NAPOT[1], S_RWX)
    mem.put(rt(0) + 0x2000 + 8 * 5, leaf(SENT_PA) | RW)
    mem.put(SENT_PA, SENTINEL)
    satp = sat(rt(0), 1)
    bad = NB + 3 * 4096 + OFF_DATA
    assert load_dword(mem, satp, bad, "S") == napot_datum(
        1, 3
    )  # the supervisor sees the data
    try:
        translate(mem, satp, bad, "load", "U")
        raise AssertionError("user mode must not read a supervisor-only region")
    except FaultError as fault:
        assert fault.cause == 13
    good = load_dword(mem, satp, SENT_VA, "U")
    items = [("site_dgood", good), ("site_dstore", None)]
    return Case(
        [good, POISON, GUARD, good], items, [(13, "site_dbad", bad, "S")], kind="u"
    )


def case_pmm(p: int) -> Case:
    """Pointer masking right after a root change: PMLEN 7, or off and a fault."""
    env = MENV | (0 if p else 2 << 32)
    final = sat(rt(5), 4)
    tagged = TAG | PMM_VA
    ea = pmm_address(tagged, 0 if p else 7)
    try:
        value = load_dword(IMAGE, final, ea, "U")
    except FaultError as fault:
        assert p and fault.cause == 13
        words = [POISON, final, env, POISON]
        return Case(words, [], [(13, "site_tag_load", tagged, "S")], kind="u")
    assert (
        not p and value == PYVAL and load_dword(IMAGE, sat(rt(4), 3), ea, "U") == PXVAL
    )
    items = [("site_tag_load", value), ("site_tag_store", None)]
    return Case([value, final, env, POISON], items, [(8, "u_done", 0, "S")], kind="u")


def case_asid(p: int) -> Case:
    """Roots A and B under ASIDs 0 and 511, then raw ASIDs whose upper bits are not implemented."""
    a1, a2, a3, _ = ASIDS[p]
    case = case_roots((a1, a2, a3))
    assert case.words[7] == sat(rt(1), a1)
    return case


def case_edge(p: int) -> Case:
    """One user load at a canonical edge, in a gigapage or in a 2 MiB leaf."""
    mem, va = IMAGE, EDGE_VA[p]
    final = sat(rt(EDGE_ROOT), 1)
    try:
        value = load_dword(mem, final, va, "U")
    except FaultError as fault:
        assert fault.cause == 13
        return Case(
            [POISON, final, MENV, POISON],
            [],
            [(13, "site_tag_load", va, "S")],
            kind="u",
        )
    items = [("site_tag_load", value), ("site_tag_store", None)]
    return Case([value, final, MENV, POISON], items, [(8, "u_done", 0, "S")], kind="u")


def case_variant(v: int, *, rvy: bool = RVY, mem: Mem | None = None) -> Case:
    """One user load through the leaf of flag variant v for the selected build."""
    image_mem = IMAGE if mem is None else mem
    va = var_va(v)
    final = sat(rt(0), 1)
    try:
        value = load_dword(image_mem, final, va, "U", rvy=rvy)
    except FaultError as fault:
        assert fault.cause == 13
        return Case(
            [POISON, final, MENV, POISON],
            [],
            [(13, "site_tag_load", va, "S")],
            kind="u",
        )
    assert value == VAR_MARK
    items = [("site_tag_load", value), ("site_tag_store", None)]
    return Case([value, final, MENV, POISON], items, [(8, "u_done", 0, "S")], kind="u")


def case_tag(p: int, *, rvy: bool = RVY, mem: Mem | None = None) -> Case:
    """PMLEN 7 (p 0 and 1) and PMLEN 16 (p 2 and 3), tags all ones or alternating: the marker is read."""
    pmlen = 7 if p < 2 else 16
    env = MENV | (2 if p < 2 else 3) << 32
    tag = (0x7F << 57, 0x2A << 57, 0xA5C3 << 48, 0x5A5A << 48)[p]
    tagged = tag | var_va(0)
    ea = pmm_address(tagged, pmlen)
    value = load_dword(IMAGE if mem is None else mem, sat(rt(0), 1), ea, "U", rvy=rvy)
    assert ea == var_va(0) and value == VAR_MARK
    items = [("site_tag_load", value), ("site_tag_store", None)]
    return Case(
        [value, sat(rt(0), 1), env, POISON], items, [(8, "u_done", 0, "S")], kind="u"
    )


def case_user_load() -> Case:
    """Build the last trial of slice 2: a user load through the root the invalidations left in place."""
    final = sat(rt(0), 1)
    value = load_dword(IMAGE, final, SENT_VA, "U")
    assert value == SENTINEL
    items = [("site_tag_load", value), ("site_tag_store", None)]
    return Case([value, final, MENV, POISON], items, [(8, "u_done", 0, "S")], kind="u")


def inval_items(form: int, n: int) -> list[tuple[Any, Any]]:
    """Retirements of one invalidation of form 0 to 7 at its first (n = 1) or second (n = 2) place."""
    out: list[tuple[Any, Any]] = []
    if form >= 4:
        out.append((f"S:site_ia_{form}_{n}", None))
    out += [(f"S:site_ib_{form}_{n}", None)] * (16 if form in INVAL_PER_ADDRESS else 1)
    if form >= 4:
        out.append((f"S:site_ic_{form}_{n}", None))
    return out


def case_inval(form: int, back: int) -> Case:
    """Warm the first region, clear the sixteen entries, invalidate, install the second, invalidate."""
    first, second = (2, 1) if back else (1, 2)
    mem = copy.deepcopy(IMAGE)
    fill_region(mem, NAPOT[first], S_RWX)
    satp = sat(rt(0), 1)
    words: list[int] = []
    items: list[tuple[Any, Any]] = []
    visit(mem, satp, items, words)
    for i in range(16):
        items.append((f"S:site_qinv_{form}", None))
        mem.put(pte_addr(i), 0)
    items.append((f"S:site_qfence1_{form}", None))
    items += inval_items(form, 1)
    for i in range(16):
        items.append((f"S:site_qinst_{form}", None))
        mem.put(pte_addr(i), napot_pte(NAPOT[second], S_RWX))
    items.append((f"S:site_qfence2_{form}", None))
    items += inval_items(form, 2)
    items.append((f"S:site_qfencei_{form}", None))
    visit(mem, satp, items, words)
    all16(mem, satp, items, words)
    words += [mem.get(pte_addr(i)) for i in range(16)]
    return Case(words, items, [S_DONE])


def build_cases(slice_id: int = SLICE, *, rvy: bool = RVY) -> dict[str, Case]:
    """Every trial of one slice, with its words padded to the record size."""
    if slice_id == 1:
        cases = {f"610/{p}": case_asid(p) for p in range(len(ASIDS))}
        cases |= {f"611/{p}": case_edge(p) for p in range(len(EDGE_VA))}
    elif slice_id == 3:
        mem = IMAGE if slice_id == SLICE else image_of(slice_id)
        cases = {
            f"630/{v}": case_variant(v, rvy=rvy, mem=mem) for v in range(len(VAR_FLAGS))
        }
        cases |= {f"631/{p}": case_tag(p, rvy=rvy, mem=mem) for p in range(4)}
    elif slice_id == 2:
        cases = {
            f"620/{2 * form + back}": case_inval(form, back)
            for form in range(INVAL_FORMS)
            for back in range(2)
        }
        cases["621/0"] = case_user_load()
    else:
        cases = {
            "600/0": case_roots(),
            "600/1": case_mode(0),
            "600/2": case_mode(1),
            "601/0": case_napot_read(),
            "601/1": case_napot_change(0),
            "601/2": case_napot_change(1),
            "602/0": case_ad(0),
            "602/1": case_ad(1),
            "603/0": case_nested(0),
            "603/1": case_nested(1),
            "603/2": case_split(),
            "604/0": case_return(),
            "604/1": case_deny(),
            "605/0": case_pmm(0),
            "605/1": case_pmm(1),
        }
    size = {f"{g}/{p}": n for g, rows in groups(slice_id).items() for p, n in rows}
    for key, case in cases.items():
        assert len(case.words) <= size[key], key
        case.words += [POISON] * (size[key] - len(case.words))
    return cases


CASES = build_cases()
assert list(SIZE) == list(CASES), "record order"
PORTABLE = {k: len(c.words) - len(c.tail) for k, c in CASES.items()}
EXPECTED = {k: pack(*c.words[: PORTABLE[k]]) for k, c in CASES.items()}


# ---------------------------------------------------------------------------------------------
# Instruction words of every labeled site, from the ISA field tables
# ---------------------------------------------------------------------------------------------
REG = {
    "zero": 0, "ra": 1, "sp": 2, "t0": 5, "t1": 6, "t2": 7, "s1": 9, "a0": 10, "a1": 11, "a2": 12,
    "a4": 14, "a5": 15, "s2": 18, "s3": 19, "s4": 20, "s5": 21, "t3": 28, "t4": 29, "t5": 30,
    "t6": 31,
}  # fmt: skip


def load(rd: str, rs1: str, imm: int = 0) -> int:
    """LD rd, imm(rs1)."""
    return 0x03 | REG[rd] << 7 | 3 << 12 | REG[rs1] << 15 | (imm & 0xFFF) << 20


def store(rs1: str, rs2: str, imm: int = 0) -> int:
    """SD rs2, imm(rs1)."""
    return (
        0x23
        | (imm & 31) << 7
        | 3 << 12
        | REG[rs1] << 15
        | REG[rs2] << 20
        | (imm >> 5 & 0x7F) << 25
    )


def csr(op: int, rd: str, number: int, rs1: str) -> int:
    """CSRRW (op 1) or CSRRS (op 2) with a register source."""
    return 0x73 | REG[rd] << 7 | op << 12 | REG[rs1] << 15 | number << 20


def jalr(rd: str, rs1: str) -> int:
    """JALR with a zero offset."""
    return 0x67 | REG[rd] << 7 | REG[rs1] << 15


def sfence(rs1: str = "zero", rs2: str = "zero") -> int:
    """SFENCE.VMA rs1, rs2."""
    return 0x12000073 | REG[rs1] << 15 | REG[rs2] << 20


def vector_memory(opcode: int, base: str) -> int:
    """VLE32.V or VSE32.V of v8, unmasked, unit stride."""
    return opcode | 8 << 7 | 6 << 12 | REG[base] << 15 | 1 << 25


SATP = 0x180
FENCE_RW, FENCE_I, ECALL, JUMP_SELF = 0x0330000F, 0x0000100F, 0x73, 0x6F
WORDS: dict[str, int] = {}
for _n in range(5):
    WORDS[f"site_rcall1_{_n}"] = WORDS[f"site_rcall2_{_n}"] = jalr("ra", "s1")
    WORDS[f"site_rback1_{_n}"] = store("s3", "t3", 32 * _n)
    WORDS[f"site_rback2_{_n}"] = store("s3", "t3", 32 * _n + 16)
    WORDS[f"site_rld_{_n}"] = load("t4", "s2")
    WORDS[f"site_rsatp_{_n}"] = csr(2, "t5", SATP, "zero")
    if _n:
        WORDS[f"site_wsatp_{_n}"] = csr(1, "zero", SATP, "t0")
        WORDS[f"site_wsfence_{_n}"] = sfence("zero", "a2" if _n == 3 else "zero")
        WORDS[f"site_wfencei_{_n}"] = FENCE_I
for _k in range(2):
    WORDS[f"site_mold_{_k}"] = csr(2, "t0", SATP, "zero")
    WORDS[f"site_mwr_{_k}"] = csr(1, "zero", SATP, "t1")
    WORDS[f"site_mnew_{_k}"] = csr(2, "t2", SATP, "zero")
    WORDS[f"site_mcall_{_k}"] = jalr("ra", "s1")
    WORDS[f"site_mld_{_k}"] = load("t4", "s2")
WORDS.update(
    site_ncall=jalr("ra", "s1"),
    site_nback=store("s3", "t3"),
    site_nload=load("t4", "s1", OFF_DATA),
    site_nvle=vector_memory(0x07, "t5"),
    site_nvse=vector_memory(0x27, "t6"),
    site_nall=load("t4", "s5", OFF_DATA),
    site_plocal1=sfence("t2", "a4"),
    site_plocal2=sfence("t2", "a4"),
    site_psfence1=sfence(),
    site_psfence2=sfence(),
    site_adload=load("t4", "a1", OFF_DATA),
    site_adstore=store("a1", "a2", OFF_DATA),
    site_csent=load("s4", "a2"),
    site_cwrite=store("a2", "s4", 8),
    site_cload=load("a4", "a1"),
    site_cyoung=YOUNG,
    site_split_call=jalr("ra", "a1"),
    site_split_back=JUMP_SELF,
    site_tag_load=load("a4", "t0"),
    site_tag_store=store("a0", "a4"),
    site_dgood=load("a4", "a1"),
    site_dstore=store("a0", "a4"),
    site_dbad=load("a5", "a2"),
)
for _l in range(2):
    WORDS[f"site_pinv_{_l}"] = store("t2", "zero")
    WORDS[f"site_pinst_{_l}"] = store("t2", "t4")
    WORDS[f"site_pfence1_{_l}"] = WORDS[f"site_pfence2_{_l}"] = FENCE_RW
    WORDS[f"site_pfencei_{_l}"] = FENCE_I


if SLICE == 2:
    # Svinval encodings written from the field tables: funct7 0b0001011 SINVAL.VMA, 0b0001100 with
    # rs2 = 0 SFENCE.W.INVAL and rs2 = 1 SFENCE.INVAL.IR, all with the SYSTEM opcode and funct3 = 0.
    def sinval(rs1: str = "zero", rs2: str = "zero") -> int:
        """SINVAL.VMA rs1, rs2."""
        return 0x16000073 | REG[rs1] << 15 | REG[rs2] << 20

    SFENCE_W_INVAL, SFENCE_INVAL_IR = 0x18000073, 0x18100073
    OPERANDS = (("zero", "zero"), ("t2", "zero"), ("zero", "a4"), ("t2", "a4"))
    for _f in range(INVAL_FORMS):
        encode = sfence if _f < 4 else sinval
        for _n in (1, 2):
            WORDS[f"site_ib_{_f}_{_n}"] = encode(*OPERANDS[_f % 4])
            if _f >= 4:
                WORDS[f"site_ia_{_f}_{_n}"] = SFENCE_W_INVAL
                WORDS[f"site_ic_{_f}_{_n}"] = SFENCE_INVAL_IR
        WORDS[f"site_qinv_{_f}"] = store("t2", "zero")
        WORDS[f"site_qinst_{_f}"] = store("t2", "t4")
        WORDS[f"site_qfence1_{_f}"] = WORDS[f"site_qfence2_{_f}"] = FENCE_RW
        WORDS[f"site_qfencei_{_f}"] = FENCE_I


def audit(image_: Any) -> None:
    """Bind the linked probe words and the privileged landing points of the nested trial."""
    sites(image_, WORDS)
    pc = image_.pc
    assert pc["hop_resume"] == pc["hop_site"] + 4, "hop landing"
    assert image_.instruction("hop_site") == ECALL, "hop site"
    assert image_.instruction("walk_m_entry") == csr(1, "sp", 0x340, "sp"), (
        "machine entry"
    )
    assert pc["site_cyoung"] == pc["site_cload"] + 4, "younger site"
    assert pc["site_ncall"] + 4 == pc["site_nback"], "link site"
    assert pc["site_split_call"] + 4 == pc["site_split_back"], "split site"


# ---------------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------------
def project(t: Trial) -> bytes:
    """Return the portable case words: no address of the linked program and no timing."""
    return pack(*t.words[20 : 20 + PORTABLE[t.key]])


def resolve(t: Trial, want: Any) -> Any:
    """Resolve an expected value: None, a number, a link address, or a symbol's address."""
    if isinstance(want, tuple) and want[0] == "link":
        return t.addr(want[1]) + 4
    if isinstance(want, tuple) and want[0] == "pc":
        return t.pc[want[1]]
    return want


def ordered(t: Trial, items: list[tuple[Any, Any]]) -> None:
    """Require exactly these retirements, in this order, with these writebacks."""
    pcs = [t.addr(label) for label, _ in items]
    wanted = set(pcs)
    actual = [e for e in t.events if e.cause is None and e.pc in wanted]
    equal(t.key + " order", [e.pc for e in actual], pcs)
    for e, (label, want) in zip(actual, items, strict=True):
        if want != ANY:
            equal(t.key + f" value at {label}", e.value, resolve(t, want))


VECTOR = {
    "S": ("s_vector",),
    "hop": ("walk_m_entry",),
    "M": ("walk_m_entry", "m_vector"),
}


def ledger(t: Trial, case: Case) -> None:
    """Raw takes, the vector each one reached, the saved frames and the status words."""
    path = [*case.path, (9, "return_m", 0, "M")]
    equal(
        t.key + " raw",
        [(e.cause, e.pc) for e in t.traps],
        [(cause, t.addr(label)) for cause, label, _, _ in path],
    )
    assert len(path) <= 5, t.key + " take budget"
    vectors = {t.pc[n] for n in ("s_vector", "m_vector", "walk_m_entry")}
    frames = []
    for i, ((cause, label, tval, how), raw) in enumerate(
        zip(path, t.traps, strict=True)
    ):
        after = t.traps[i + 1].cycle if i + 1 < len(path) else t.events[-1].cycle + 1
        seen = [
            e.pc
            for e in t.events
            if e.cause is None and raw.cycle < e.cycle <= after and e.pc in vectors
        ]
        equal(t.key + " vector", seen, [t.pc[n] for n in VECTOR[how]])
        assert not any(
            e.cause is None and e.pc == raw.pc and e.cycle == raw.cycle
            for e in t.events
        ), t.key + " denied retirement"
        if cause not in (8, 9) and label not in case.retries:
            assert not t.values(label), t.key + " denied retirement"
        frames.append((cause, t.addr(label), resolve(t, tval)))
    w = t.words
    for at, frame in ((0, frames[0]), (10, frames[-2]), (14, frames[-1])):
        equal(t.key + " frame", w[at : at + 3], frame)
    sv = stack(case.kind, case.p)
    equal(t.key + " status", (w[3], w[13], w[17]), (sv["first"], sv["last"], sv["m"]))
    equal(t.key + " count", w[18:20], (case.entries, 3))
    equal(t.key + " vlenb", w[9], 32)


def check(t: Trial) -> None:
    """Compare every word, the ordered retirements and the trap path of one trial."""
    case = CASES[t.key]
    port = PORTABLE[t.key]
    equal(t.key + " words", t.words[20 : 20 + port], tuple(case.words[:port]))
    for index, label in case.tail.items():
        equal(t.key + f" address word {index}", t.words[20 + index], t.addr(label))
    ordered(t, case.items)
    ledger(t, case)


# ---------------------------------------------------------------------------------------------
# Control failures: each mutation must be refused, in the category of its own check
# ---------------------------------------------------------------------------------------------
def words_with(t: Trial, **index: int) -> Trial:
    """Copy a trial with different case words: keyword w<i> is case word i."""
    data = bytearray(t.data)
    for name, value in index.items():
        struct.pack_into("<Q", data, 160 + 8 * int(name[1:]), value & ((1 << 64) - 1))
    return replace(t, data=bytes(data))


def frame_with(t: Trial, word: int, value: int) -> Trial:
    """Copy a trial with a different frame word."""
    data = bytearray(t.data)
    struct.pack_into("<Q", data, 8 * word, value & ((1 << 64) - 1))
    return replace(t, data=bytes(data))


def drop(t: Trial, label: Any, count: int = 1) -> Trial:
    """Remove the first retirements at a labeled site."""
    pc, events, left = t.addr(label), [], count
    for e in t.events:
        if e.cause is None and e.pc == pc and left:
            left -= 1
            continue
        events.append(e)
    assert left == 0, "drop: not enough retirements"
    return replace(t, events=events)


def younger_first(t: Trial) -> Trial:
    """Exchange the first two raw takes: the younger trap reported before the older fault."""
    first, second = [i for i, e in enumerate(t.events) if e.cause is not None][:2]
    events = list(t.events)
    events[first], events[second] = events[second], events[first]
    return replace(t, events=events)


def controls(t: Trial) -> list[tuple[str, Trial, str]]:
    """Every named control that applies to this trial: (name, broken trial, category)."""
    key, cw = t.key, t.words[20:]
    out = [
        ("frame cause", flip(t, 0), "frame"),
        ("entry count", flip(t, 8 * 18), "count"),
        ("case word", flip(t, 160), "words"),
    ]
    if key in ("600/1", "600/2"):
        out.append(("accept mode 9/10", words_with(t, w2=cw[1], w7=cw[6]), "words"))
        out.append(
            ("retained ASID altered", words_with(t, w2=cw[0] ^ (1 << 44)), "words")
        )
    if key == "600/0":
        out.append(
            ("stale ASID reuse", words_with(t, w12=MARKS[1], w14=MARKS[1]), "words")
        )
    if key in ("601/0", "601/1", "601/2"):
        start, region = (12, 1) if key == "601/0" else (24, 2)
        eight = napot_datum(region, 8)
        every = {f"w{start + i}": eight for i in range(16)}
        out.append(("nibble 8 for every subpage", words_with(t, **every), "words"))
    if key in ("601/1", "601/2"):
        out.append(
            (
                "stale replica after change",
                words_with(t, **{f"w{12 + i}": cw[i] for i in range(12)}),
                "words",
            )
        )
        out.append(
            (
                "final entry not replaced",
                words_with(t, w55=napot_pte(NAPOT[1], S_RWX)),
                "words",
            )
        )
        late = "S:site_plocal2" if key == "601/2" else "S:site_psfence2"
        out.append(
            (
                "second invalidation missing",
                drop(t, late, 16 if key == "601/2" else 1),
                "order",
            )
        )
    if key.startswith("620/"):
        form, back = divmod(int(key.split("/")[1]), 2)
        first, second = (2, 1) if back else (1, 2)
        out.append(
            (
                "nibble 8 for every subpage",
                words_with(
                    t, **{f"w{24 + i}": napot_datum(second, 8) for i in range(16)}
                ),
                "words",
            )
        )
        out.append(
            (
                "stale replica after change",
                words_with(t, **{f"w{12 + i}": cw[i] for i in range(12)}),
                "words",
            )
        )
        out.append(
            (
                "final entry not replaced",
                words_with(t, w55=napot_pte(NAPOT[first], S_RWX)),
                "words",
            )
        )
        per = 16 if form in INVAL_PER_ADDRESS else 1
        out.append(
            (
                "second invalidation missing",
                drop(t, f"S:site_ib_{form}_2", per),
                "order",
            )
        )
        if form >= 4:
            out.append(
                (
                    "invalidation bracket not opened",
                    drop(t, f"S:site_ia_{form}_2"),
                    "order",
                )
            )
            out.append(
                (
                    "invalidation bracket not closed",
                    drop(t, f"S:site_ic_{form}_2"),
                    "order",
                )
            )
    if key in ("602/0", "602/1"):
        out.append(("hardware A/D update", words_with(t, w2=cw[2] | 0xC0), "words"))
        out.append(("repair incomplete", words_with(t, w34=cw[2]), "words"))
    if key in ("603/0", "603/1"):
        out.append(("younger trap first", younger_first(t), "raw"))
        out.append(("MPRV left set", frame_with(t, 17, t.words[17] | MPRV), "status"))
        out.append(
            ("sentinel truncated", words_with(t, w2=SENTINEL & 0xFFFFFFFF), "words")
        )
        out.append(("old page read", words_with(t, w1=SENTINEL), "words"))
        out.append(("store lost", words_with(t, w4=0), "words"))
    if key == "603/2":
        out.append(("wrong split address", frame_with(t, 2, X1_VA + 4094), "frame"))
        out.append(("first page reported", frame_with(t, 1, X1_VA), "frame"))
    if key == "604/0":
        out.append(
            ("MPRV cleared by MRET to M", words_with(t, w1=cw[1] & ~MPRV), "words")
        )
    if key == "604/1":
        out.append(
            ("wrong permission accepted", words_with(t, w1=napot_datum(1, 3)), "words")
        )
        out.append(("good page not read", drop(t, "site_dgood"), "order"))
    if key == "605/0":
        out.append(("old root page read", words_with(t, w0=PXVAL), "words"))
    if key == "605/1":
        out.append(("tag not rejected", words_with(t, w0=PYVAL), "words"))
    return out


COVERED: set[str] = set()


def challenge(t: Trial) -> None:
    """Corrupt live words and retirements and require the intended check to fail first."""
    module = sys.modules[__name__]
    for name, broken, category in controls(t):
        reject(module, t, broken, category)
        COVERED.add(name)


def takes(trials: list[Trial]) -> int:
    """Raw takes of the boot: the probe path and the harness' return to M."""
    return sum(len(CASES[t.key].path) + 1 for t in trials)
