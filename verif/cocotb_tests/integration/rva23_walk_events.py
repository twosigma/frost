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

"""Pure fixtures and oracles for the physical page-table-entry extremes bench.

Nothing here imports cocotb, so tests/test_rva23_walk_events.py exercises every
oracle, including its rejection of deliberately broken observations. The bench
in test_rva23_walk_edges.py builds the memory image and the program from this
module, runs them on cpu_top and feeds the observed walker traffic, retirements
and memory words back into the checks.

Geometry. The walked table is one page of the walk, placed at the first or the
last page of the coherent DDR aperture, and the walked entry is its entry 0 or
entry 511. The first entry is at 0x80000000. The last is at 0xbf7ffff8 with
the internal tag table or 0xbffffff8 without the internal tag table. Level 2
makes that table the root, level 1 the middle table and level 0 the leaf table.
The other virtual page numbers come from (4, 6, 8), root slot 2 is a 1 GiB identity
leaf that carries the supervisor code, and slot 1 is a device identity leaf for
the completion write.

Two image kinds per level, end and client:

* publish. The hart warms the old walk through its client (instruction fetch,
  scalar load or a four-element vector load), then stores the new entry with one
  aligned dirty store, fences, executes SFENCE.VMA and uses the client again. No
  cache-block operation forces the store out, so the raw backing still holds the
  old entry while the walker reads the new one from the owning cache.
* discard. An instruction walk of the page behind an unresolved taken branch is
  launched down an old, cold table path and its fill is held. The root changes
  (same ASID, other root), SFENCE.VMA discards the walk, the held reply is
  released when SFENCE.VMA retires (or after a drain) and the client uses the same
  virtual page again, which must reach the new frame through a fresh walk of the
  extreme entry. check_discard bins every image by when the old-path reply came
  back: late_reply_across_discard, reply_after_root_write, drained_before_change
  or no_wrong_path_walk.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

from config import RVY_TAG_TABLE_BYTES
from testrig import atomics, cmo, mmu

BASE = 0x8000_0000
# The internal tag table reserves the top 8 MiB of DDR.
END = BASE + (1 << 30) - RVY_TAG_TABLE_BYTES
PAGE = 4096
LINE = 32  # bytes of one walker request
BLOCK = 64  # bytes of one cached fill
MASK64 = (1 << 64) - 1
FIRST_PAGE, LAST_PAGE = BASE, END - PAGE
FIRST_PTE, LAST_PTE = BASE, END - 8

LEVELS = (2, 1, 0)
ENDS = ("first", "last")
CLIENTS = ("I", "D", "V")

PTE_V, PTE_R, PTE_W, PTE_X, PTE_A, PTE_D = 1, 2, 4, 8, 64, 128
POINTER = PTE_V
# Supervisor-only read, write and execute leaf with A and D already set (Svade).
LEAF = PTE_V | PTE_R | PTE_W | PTE_X | PTE_A | PTE_D
DEVICE_LEAF = PTE_V | PTE_R | PTE_W | PTE_A | PTE_D
ASID = 1

BOOT = 0x8123_4000
S_ENTRY = BOOT + 0x200
RESULT = 0x8220_0000
VEC_SCRATCH = RESULT + 0x80
ROOT_MAIN = 0x8200_0000
T1_OLD, T1_NEW = 0x8200_1000, 0x8200_2000
T0_OLD, T0_NEW = 0x8200_3000, 0x8200_4000
T0_PRE = 0x8200_5000
ROOT_OLD = 0x8200_6000
FRAME_OLD, FRAME_NEW = 0x8210_0000, 0x8210_1000
CODE_X = 0x8230_0000
SLOW = (0x8240_0000, 0x8240_1000)
DEVICE = 0x4000_0000
OFF_DATA, OFF_VEC = 0x100, 0x200

MARK = {"old": 0x11, "new": 0x2A}
DATA = {"old": 0x0D0D_0D0D_0000_0011, "new": 0x4E4E_4E4E_0000_002A}
VECTOR = {"old": 0xA000_0000, "new": 0xB000_0000}

# Register roles of the supervisor program.
R_VA, R_PTE, R_NEW, R_RES, R_SATP = 4, 5, 6, 7, 10
R_TMP = 29


# ------------------------------------------------------------------ encodings


def nop() -> int:
    """Encode ADDI x0, x0, 0."""
    return atomics.alu_imm("addi", 0, 0, 0).word


def addi(rd: int, rs: int, imm: int) -> int:
    """Encode ADDI."""
    return atomics.alu_imm("addi", rd, rs, imm).word


def ld(rd: int, base: int, offset: int) -> int:
    """Encode LD."""
    return mmu.load("ld", rd, base, offset).word


def sd(rs: int, base: int, offset: int) -> int:
    """Encode SD."""
    return mmu.store("sd", rs, base, offset).word


def jalr(rd: int, base: int, offset: int = 0) -> int:
    """Encode JALR."""
    return atomics.jalr(rd, base, offset).word


def beq(a: int, b: int, offset: int) -> int:
    """Encode BEQ with a byte offset."""
    return atomics.branch("beq", a, b, offset).word


def li(rd: int, value: int) -> list[int]:
    """Load a 64-bit constant in exactly eight words, so program layouts do not depend on values."""
    scratch = 31 if rd != 31 else 30
    words = [i.word for i in mmu.load_u64(rd, value, scratch)]
    assert len(words) <= 8, (hex(value), len(words))
    return words + [nop()] * (8 - len(words))


def csrw(csr: str, rs: int) -> int:
    """Encode CSRRW x0, csr, rs."""
    return cmo.csrw_ext(csr, rs).word


VSETIVLI = (
    (3 << 30) | (0xD0 << 20) | (4 << 15) | (7 << 12) | 0x57
)  # 4 x e32, m1, ta, ma


def vle32(vd: int, base: int) -> int:
    """Encode VLE32.V vd, (base)."""
    return (1 << 25) | (base << 15) | (6 << 12) | (vd << 7) | 0x07


def vse32(vs: int, base: int) -> int:
    """Encode VSE32.V vs, (base)."""
    return (1 << 25) | (base << 15) | (6 << 12) | (vs << 7) | 0x27


FENCE = atomics.FENCE.word
SFENCE_ALL = mmu.sfence_vma().word
MRET = mmu.MRET.word


def cbo_flush(base: int) -> int:
    """Encode CBO.FLUSH (base)."""
    return cmo.cbo("cbo.flush", base).word


# ------------------------------------------------------------ geometry and cases


def pte(address: int, flags: int) -> int:
    """Pack a PTE that maps or points at a physical address."""
    return ((address >> 12) << 10) | flags


def satp_for(root: int) -> int:
    """Return the Sv39 satp value of a root, with the one ASID every image uses."""
    return mmu.make_satp(ASID, root)


def canonical(raw: int) -> int:
    """Sign-extend bit 38 of an Sv39 virtual address."""
    return (raw | (MASK64 ^ ((1 << 39) - 1))) if (raw >> 38) & 1 else raw


def vpns(level: int, end: str) -> tuple[int, int, int]:
    """VPN[2], VPN[1], VPN[0] with the walked level at 0 or 511 and the rest from (4, 6, 8)."""
    parts = {2: 4, 1: 6, 0: 8}
    parts[level] = 0 if end == "first" else 511
    return parts[2], parts[1], parts[0]


def va_of(v2: int, v1: int, v0: int) -> int:
    """Canonical virtual address of a page."""
    return canonical((v2 << 30) | (v1 << 21) | (v0 << 12))


@dataclass(frozen=True)
class Case:
    """One image: a level, an end of the aperture, a client and an image kind."""

    level: int
    end: str
    client: str
    kind: str = "publish"
    old_valid: bool = True
    extra: bool = False
    exchange: bool = False  # control: publish stores the entry at the other end
    change: bool = True  # control: discard omits the root change

    def __post_init__(self) -> None:
        """Reject a combination no image can build."""
        assert self.level in LEVELS and self.end in ENDS and self.client in CLIENTS
        assert self.kind in ("publish", "discard")

    @property
    def key(self) -> str:
        """A stable name for logs and failures."""
        tail = "".join(
            tag
            for tag, on in (
                (".extra", self.extra),
                (".oldinvalid", not self.old_valid),
                (".exchange", self.exchange),
                (".nochange", not self.change),
            )
            if on
        )
        return f"{self.kind}.L{self.level}.{self.end}.{self.client}{tail}"

    @property
    def index(self) -> int:
        """Entry index of the walked entry in its table."""
        return 0 if self.end == "first" else 511

    @property
    def table(self) -> int:
        """Physical page of the walked table."""
        return FIRST_PAGE if self.end == "first" else LAST_PAGE

    @property
    def pte(self) -> int:
        """Physical address of the walked entry."""
        return self.table + 8 * self.index

    @property
    def other_pte(self) -> int:
        """The entry address at the opposite end of the aperture."""
        return LAST_PTE if self.end == "first" else FIRST_PTE

    @property
    def vpn(self) -> tuple[int, int, int]:
        """The page numbers of the walked virtual page."""
        return vpns(self.level, self.end)

    @property
    def v0(self) -> int:
        """VPN[0] of the walked page."""
        return self.vpn[2]

    @property
    def old_leaf(self) -> int:
        """Physical address of the old path's leaf entry (discard images)."""
        return T0_OLD + 8 * self.v0

    @property
    def va(self) -> int:
        """Virtual address of the walked page."""
        return va_of(*self.vpn)

    @property
    def x_va(self) -> int:
        """The virtual page just before the walked page, which holds the unresolved branch."""
        v2, v1, v0 = self.vpn
        return va_of(v2, v1, v0 - 1) if v0 else va_of(v2, v1 - 1, 511)


def cases() -> list[Case]:
    """Return the 18 publish and 18 discard images, then six more instruction-client trials."""
    out = [
        Case(level, end, client, "publish")
        for level in LEVELS
        for end in ENDS
        for client in CLIENTS
    ]
    out += [
        Case(level, end, client, "discard")
        for level in LEVELS
        for end in ENDS
        for client in CLIENTS
    ]
    for level in LEVELS:
        out.append(Case(level, "first", "I", "discard", extra=True))
        out.append(Case(level, "last", "I", "discard", old_valid=False, extra=True))
    return out


def controls() -> list[Case]:
    """On-target counterexamples with a predictable different result."""
    return [
        Case(0, "first", "D", "publish", exchange=True),
        Case(2, "last", "I", "publish", exchange=True),
        Case(0, "last", "D", "discard", change=False),
        Case(1, "first", "I", "discard", change=False),
    ]


# ------------------------------------------------------------- memory images

Memory = dict[int, int]


def put(memory: Memory, address: int, value: int, width: int = 8) -> None:
    """Store a little-endian value byte by byte."""
    for i in range(width):
        memory[address + i] = (value >> (8 * i)) & 0xFF


def get(memory: Memory, address: int, width: int = 8) -> int:
    """Read a little-endian value from a sparse byte image."""
    return sum(memory.get(address + i, 0) << (8 * i) for i in range(width))


def sentinel_pte(address: int) -> int:
    """Return an invalid entry (V clear) unique to its address, for the neighbors of the walked entry."""
    return 0x5E00_0000_0000_0000 | ((address & 0xFFFF_FFF8) << 4)


def canary(address: int) -> int:
    """Return a word unique to its address for the line at the opposite end."""
    return 0xCA7A_0000_0000_0000 | (address & 0xFFFF_FFFF)


def pad_words(mark: int) -> list[int]:
    """Return the landing pad of a frame: write a mark to x28, return."""
    return [addi(28, 0, mark), jalr(0, 1, 0)]


def fill_frame(memory: Memory, base: int, which: str) -> None:
    """Pad at +0, a data doubleword at +0x100 and four vector elements at +0x200."""
    for i, word in enumerate(pad_words(MARK[which])):
        put(memory, base + 4 * i, word, 4)
    put(memory, base + OFF_DATA, DATA[which])
    for j in range(4):
        put(memory, base + OFF_VEC + 4 * j, VECTOR[which] | j, 4)


def tail_offset(slot: int) -> int:
    """Offset of the slow load in the branch page, a few instructions below the page end.

    The wrong path then crosses into the walked page after only a few NOPs, so the front end
    reaches the page while the slow loads still block the branch. Images that share a branch page
    (same walked page) take consecutive slots, so every image has its own branch address.
    """
    assert 0 <= slot < 12, slot
    return 0xFE0 - 4 * slot


def fill_code_x(memory: Memory, slot: int) -> None:
    """Return at +0, then the slow-load chain, the taken branch and a NOP sled to the page end."""
    tail = tail_offset(slot)
    put(memory, CODE_X, jalr(0, 1, 0), 4)
    words = [
        ld(R_TMP, 19, 0),
        atomics.alu_reg("add", 30, 20, R_TMP).word,
        ld(R_TMP, 30, 0),
        beq(R_TMP, 0, -(tail + 12)),
    ]
    words += [nop()] * ((PAGE - tail - 4 * len(words)) // 4)
    for i, word in enumerate(words):
        put(memory, CODE_X + tail + 4 * i, word, 4)


def new_value(case: Case) -> int:
    """Return the entry the publish image stores."""
    if case.level == 0:
        return pte(FRAME_NEW, LEAF)
    return pte(T1_NEW if case.level == 2 else T0_NEW, POINTER)


def old_value(case: Case) -> int:
    """Return the entry the walked slot holds before the store."""
    if case.level == 0:
        return pte(FRAME_OLD, LEAF)
    return pte(T1_OLD if case.level == 2 else T0_OLD, POINTER)


def trampoline(memory: Memory, root: int) -> None:
    """Slot 2 is the identity 1 GiB code leaf, slot 1 the device leaf of the completion write."""
    put(memory, root + 8 * 2, pte(BASE, LEAF))
    put(memory, root + 8 * 1, pte(DEVICE, DEVICE_LEAF))


def seed_neighbors(memory: Memory, case: Case) -> None:
    """Sentinels in the other entries of the walked line, a canary line at the opposite end."""
    line = case.pte & ~(LINE - 1)
    for address in range(line, line + LINE, 8):
        if address != case.pte:
            put(memory, address, sentinel_pte(address))
    for address in range(
        case.other_pte & ~(LINE - 1), (case.other_pte & ~(LINE - 1)) + LINE, 8
    ):
        put(memory, address, canary(address))


def publish_image(case: Case) -> tuple[Memory, int]:
    """Tables, frames and sentinels of a publish image. Returns the memory and the root."""
    assert case.kind == "publish"
    m: Memory = {}
    v2, v1, v0 = case.vpn
    root = case.table if case.level == 2 else ROOT_MAIN
    seed_neighbors(m, case)
    trampoline(m, root)
    if case.level == 2:
        for t1, t0, frame in ((T1_OLD, T0_OLD, FRAME_OLD), (T1_NEW, T0_NEW, FRAME_NEW)):
            put(m, t1 + 8 * v1, pte(t0, POINTER))
            put(m, t0 + 8 * v0, pte(frame, LEAF))
    elif case.level == 1:
        put(m, root + 8 * v2, pte(case.table, POINTER))
        for t0, frame in ((T0_OLD, FRAME_OLD), (T0_NEW, FRAME_NEW)):
            put(m, t0 + 8 * v0, pte(frame, LEAF))
    else:
        put(m, root + 8 * v2, pte(T1_OLD, POINTER))
        put(m, T1_OLD + 8 * v1, pte(case.table, POINTER))
    put(m, case.pte, old_value(case))
    fill_frame(m, FRAME_OLD, "old")
    fill_frame(m, FRAME_NEW, "new")
    return m, root


def discard_image(case: Case, slot: int) -> tuple[Memory, int, int]:
    """Old cold path under ROOT_OLD, new path through the extreme entry. Returns memory, roots."""
    assert case.kind == "discard"
    m: Memory = {}
    v2, v1, v0 = case.vpn
    seed_neighbors(m, case)
    trampoline(m, ROOT_OLD)
    put(m, ROOT_OLD + 8 * v2, pte(T1_OLD, POINTER))
    put(m, T1_OLD + 8 * v1, pte(T0_OLD, POINTER))
    leaf = pte(FRAME_OLD, LEAF) if case.old_valid else pte(FRAME_OLD, 0)
    put(m, T0_OLD + 8 * v0, leaf)
    if v0:
        put(m, T0_OLD + 8 * (v0 - 1), pte(CODE_X, LEAF))
    else:
        put(m, T1_OLD + 8 * (v1 - 1), pte(T0_PRE, POINTER))
        put(m, T0_PRE + 8 * 511, pte(CODE_X, LEAF))
    # The new path.
    root = case.table if case.level == 2 else ROOT_MAIN
    trampoline(m, root)
    if case.level == 2:
        put(m, case.pte, pte(T1_NEW, POINTER))
        put(m, T1_NEW + 8 * v1, pte(T0_NEW, POINTER))
        put(m, T0_NEW + 8 * v0, pte(FRAME_NEW, LEAF))
    elif case.level == 1:
        put(m, root + 8 * v2, pte(case.table, POINTER))
        put(m, case.pte, pte(T0_NEW, POINTER))
        put(m, T0_NEW + 8 * v0, pte(FRAME_NEW, LEAF))
    else:
        put(m, root + 8 * v2, pte(T1_NEW, POINTER))
        put(m, T1_NEW + 8 * v1, pte(case.table, POINTER))
        put(m, case.pte, pte(FRAME_NEW, LEAF))
    fill_frame(m, FRAME_OLD, "old")
    fill_frame(m, FRAME_NEW, "new")
    fill_code_x(m, slot)
    return m, ROOT_OLD, root


def expected_value(case: Case, which: str) -> int:
    """Return the value a client reads from the old or the new frame."""
    if case.client == "I":
        return MARK[which]
    if case.client == "D":
        return DATA[which]
    return VECTOR[which] | ((VECTOR[which] | 1) << 32)


# ------------------------------------------------------------------- programs


@dataclass
class Program:
    """Words of a program, the PC of every named site and the PC the words start at."""

    base: int
    words: list[int] = field(default_factory=list)
    sites: dict[str, int] = field(default_factory=dict)

    def pc(self) -> int:
        """PC of the next word."""
        return self.base + 4 * len(self.words)

    def site(self, name: str, *words: int) -> None:
        """Emit words and name the PC of the first."""
        assert name not in self.sites, name
        self.sites[name] = self.pc()
        self.words.extend(words)

    def emit(self, *words: int | Sequence[int]) -> None:
        """Emit words or lists of words."""
        for word in words:
            if isinstance(word, int):
                self.words.append(word)
            else:
                self.words.extend(word)


def access(p: Program, client: str, tag: str, slot: int) -> None:
    """One use of the walked page through a client; the value lands at RESULT + 8 * slot."""
    if client == "I":
        p.site(f"{tag}_call", jalr(1, R_VA, 0))
        p.emit(sd(28, R_RES, 8 * slot))
    elif client == "D":
        p.site(f"{tag}_load", ld(R_TMP, R_VA, OFF_DATA))
        p.emit(sd(R_TMP, R_RES, 8 * slot))
    else:
        p.emit(VSETIVLI, addi(30, R_VA, OFF_VEC), addi(31, R_RES, 0x80))
        p.site(f"{tag}_vle", vle32(8, 30))
        p.emit(vse32(8, 31))
        p.site(f"{tag}_vld", ld(R_TMP, 31, 0))
        p.emit(sd(R_TMP, R_RES, 8 * slot))


def publish_program(case: Case) -> Program:
    """Warm, store the new entry, fence, SFENCE.VMA, use again, then fall into the completion stub."""
    p = Program(S_ENTRY)
    store_at = case.other_pte if case.exchange else case.pte
    p.emit(li(R_VA, case.va), li(R_PTE, store_at), li(R_NEW, new_value(case)))
    p.emit(li(R_RES, RESULT))
    access(p, case.client, "warm", 0)
    p.site("publish", sd(R_NEW, R_PTE, 0))
    p.site("fence", FENCE)
    p.site("sfence", SFENCE_ALL)
    access(p, case.client, "use", 1)
    return p


def discard_program(case: Case, slot: int) -> Program:
    """Warm the branch page, cool the old leaf line, branch, change root, discard, use again."""
    p = Program(S_ENTRY)
    tail = tail_offset(slot)
    p.emit(li(R_VA, case.va), li(R_RES, RESULT), li(19, SLOW[0]), li(20, SLOW[1]))
    p.emit(li(21, case.x_va), li(23, case.x_va + tail), li(22, case.old_leaf))
    p.emit(li(R_SATP, satp_for(case.table if case.level == 2 else ROOT_MAIN)))
    p.site("warm_x", jalr(1, 21, 0))
    p.site("flush", cbo_flush(22))
    p.site("fence_flush", FENCE)
    p.site("branch_call", jalr(1, 23, 0))
    if case.change:
        p.site("satp", csrw("satp", R_SATP))
    p.site("sfence", SFENCE_ALL)
    access(p, case.client, "use", 1)
    return p


def machine_code(first_root: int, program: Program) -> list[int]:
    """Machine-mode setup padded to 0x200 bytes, then the supervisor program."""
    m: list[int] = []
    m += li(R_SATP, satp_for(first_root))
    m += [csrw("satp", R_SATP), SFENCE_ALL]
    m += li(11, 0xF0) + [csrw("menvcfg", 11)]
    m += li(12, (1 << 11) | (1 << 9)) + [csrw("mstatus", 12)]
    m += li(13, S_ENTRY) + [csrw("mepc", 13), MRET]
    assert len(m) <= 0x200 // 4, len(m)
    m += [nop()] * (0x200 // 4 - len(m))
    return m + program.words


# ---------------------------------------------------------------- observations


@dataclass
class Walk:
    """A walker request paired with its response."""

    request: int
    line: int
    ident: int
    reply: int | None = None
    data: int | None = None
    error: int = 0
    raw: bytes = b""


@dataclass
class Observation:
    """Everything one image reports, as plain values."""

    values: dict[str, int] = field(default_factory=dict)  # tag -> value the client saw
    retired: dict[str, int] = field(default_factory=dict)  # site -> cycle of retirement
    walks: list[Walk] = field(default_factory=list)
    held: bool = False  # an old-path fill was held
    released: int | None = None  # cycle the held fill was released
    reason: str = ""  # why it was released: discard or drain
    axi_writes: list[tuple[int, int]] = field(
        default_factory=list
    )  # (cycle, 64-byte block)
    lines: dict[int, bytes] = field(
        default_factory=dict
    )  # final coherent 32-byte lines
    retirements: dict[str, int] = field(
        default_factory=dict
    )  # site -> retirement count


def dword(data: int, address: int) -> int:
    """Return the doubleword of a 256-bit walker line that holds a physical address."""
    return (data >> (64 * ((address >> 3) & 3))) & MASK64


def pair_walks(
    requests: Sequence[tuple[int, int, int]],
    replies: Sequence[tuple[int, int, int, int]],
    raws: Sequence[bytes] = (),
) -> list[Walk]:
    """Pair requests with replies of the same id in order. Requests are (cycle, line, id)."""
    walks = [Walk(c, line, ident) for c, line, ident in requests]
    pending: dict[int, list[tuple[int, int, int, bytes]]] = {}
    for i, (c, ident, data, error) in enumerate(replies):
        pending.setdefault(ident, []).append(
            (c, data, error, raws[i] if i < len(raws) else b"")
        )
    for walk in walks:
        queue = pending.get(walk.ident, [])
        while queue and queue[0][0] <= walk.request:
            queue.pop(0)  # a reply of an earlier request of this id that was not paired
        if queue:
            walk.reply, walk.data, walk.error, walk.raw = queue.pop(0)
    return walks


def first_walk(
    obs: Observation, line: int, after: int, before: int | None = None
) -> Walk | None:
    """Return the first request for a line issued after one cycle and before another."""
    for walk in obs.walks:
        if (
            walk.line == line
            and walk.request > after
            and (before is None or walk.request < before)
        ):
            return walk
    return None


def expect(condition: bool, message: str) -> None:
    """Raise an AssertionError that names the failed property."""
    if not condition:
        raise AssertionError(message)


def client_value(case: Case, obs: Observation, tag: str) -> int:
    """Return the value the client observed at a tag."""
    expect(tag in obs.values, f"{case.key}: no {tag} observation")
    return obs.values[tag]


def check_final_lines(case: Case, obs: Observation, published: bool) -> None:
    """Neighbors, trampoline and the opposite end stay as seeded; the walked word is as expected."""
    line = case.pte & ~(LINE - 1)
    want = bytearray()
    for address in range(line, line + LINE, 8):
        if address == case.pte:
            value = new_value(case) if published else old_value(case)
        elif case.level == 2 and case.end == "first" and address == case.table + 8 * 2:
            value = pte(BASE, LEAF)
        elif case.level == 2 and case.end == "first" and address == case.table + 8:
            value = pte(DEVICE, DEVICE_LEAF)
        else:
            value = sentinel_pte(address)
        want += value.to_bytes(8, "little")
    expect(line in obs.lines, f"{case.key}: walked line {line:#x} was not read back")
    expect(
        obs.lines[line] == bytes(want),
        f"{case.key}: walked line {obs.lines[line].hex()} != {bytes(want).hex()}",
    )
    other = case.other_pte & ~(LINE - 1)
    expect(
        other in obs.lines, f"{case.key}: opposite line {other:#x} was not read back"
    )
    canaries = b"".join(
        canary(a).to_bytes(8, "little") for a in range(other, other + LINE, 8)
    )
    expect(
        obs.lines[other] == canaries,
        f"{case.key}: opposite end {other:#x} changed to {obs.lines[other].hex()}",
    )


def check_publish(case: Case, obs: Observation) -> None:
    """Warm old, dirty store, fence, SFENCE.VMA, then a fresh walk that reads the new word."""
    expect(case.kind == "publish", f"{case.key}: not a publish image")
    expect(
        case.pte in (FIRST_PTE, LAST_PTE) and case.pte == case.table + 8 * case.index,
        f"{case.key}: walked entry {case.pte:#x} is not an extreme entry word",
    )
    expect(
        client_value(case, obs, "warm") == expected_value(case, "old"),
        f"{case.key}: warm access saw {obs.values.get('warm', -1):#x}, not the old frame",
    )
    publish, sfence = obs.retired.get("publish"), obs.retired.get("sfence")
    expect(
        publish is not None and sfence is not None,
        f"{case.key}: store or fence missing",
    )
    assert (
        publish is not None and sfence is not None
    )  # narrows the types for the checks below
    expect(publish < sfence, f"{case.key}: SFENCE.VMA retired before the entry store")
    line = case.pte & ~(LINE - 1)
    before = first_walk(obs, line, 0, publish)
    expect(
        before is not None and before.data is not None,
        f"{case.key}: no warm walk of the entry line {line:#x}",
    )
    assert before is not None and before.data is not None
    expect(
        dword(before.data, case.pte) == old_value(case),
        f"{case.key}: warm walk read {dword(before.data, case.pte):#x}, not the old entry",
    )
    walk = first_walk(obs, line, sfence)
    expect(
        walk is not None,
        f"{case.key}: no walker request for entry line {line:#x} after the invalidation",
    )
    assert walk is not None
    expect(
        walk.reply is not None and walk.data is not None,
        f"{case.key}: walk got no reply",
    )
    assert walk.reply is not None and walk.data is not None
    expect(not walk.error, f"{case.key}: walker reply carried an error")
    got = dword(walk.data, case.pte)
    expect(
        got == new_value(case),
        f"{case.key}: fresh walk read stale entry {got:#x}, not {new_value(case):#x}",
    )
    backing = int.from_bytes(walk.raw[(case.pte & (LINE - 1)) :][:8], "little")
    expect(
        len(walk.raw) == LINE and backing == old_value(case),
        f"{case.key}: raw backing at the reply held {backing:#x}, not the old entry",
    )
    block = case.pte & ~(BLOCK - 1)
    expect(
        not [w for w in obs.axi_writes if w[1] == block and w[0] <= walk.reply],
        f"{case.key}: the block was written back before the walk, so the owner did not supply it",
    )
    expect(
        client_value(case, obs, "use") == expected_value(case, "new"),
        f"{case.key}: use after the change saw {obs.values.get('use', -1):#x}, "
        f"not the new frame {expected_value(case, 'new'):#x}",
    )
    check_final_lines(case, obs, True)


def check_discard(case: Case, obs: Observation) -> str:
    """Old wrong-path walk, discard, late reply, fresh walk of the extreme entry. Returns the bin."""
    expect(case.kind == "discard", f"{case.key}: not a discard image")
    expect(
        case.pte in (FIRST_PTE, LAST_PTE) and case.pte == case.table + 8 * case.index,
        f"{case.key}: walked entry {case.pte:#x} is not an extreme entry word",
    )
    sfence = obs.retired.get("sfence")
    expect(sfence is not None, f"{case.key}: the invalidation never retired")
    assert sfence is not None
    after = obs.retired.get("fence_flush", 0)
    old = first_walk(obs, case.old_leaf & ~(LINE - 1), after, sfence)
    new_line = case.pte & ~(LINE - 1)
    if case.change:
        walk = first_walk(obs, new_line, sfence)
        expect(
            walk is not None,
            f"{case.key}: no walker request for entry line {new_line:#x} after the discard",
        )
        assert walk is not None
        expect(
            walk.reply is not None and walk.data is not None,
            f"{case.key}: fresh walk unanswered",
        )
        assert walk.reply is not None and walk.data is not None
        expect(not walk.error, f"{case.key}: fresh walk carried an error")
        if old is not None and old.reply is not None:
            expect(
                walk.reply != old.reply or walk.ident != old.ident,
                f"{case.key}: the discarded response was tagged as the fresh one",
            )
        got = dword(walk.data, case.pte)
        expect(
            got == new_value_discard(case),
            f"{case.key}: fresh walk read {got:#x}, a stale or wrong entry",
        )
    want = "new" if case.change else "old"
    expect(
        client_value(case, obs, "use") == expected_value(case, want),
        f"{case.key}: use saw {obs.values.get('use', -1):#x}, expected the {want} frame "
        f"{expected_value(case, want):#x}",
    )
    pad = 1 if case.client == "I" else 0
    expect(
        obs.retirements.get("v_pad", pad) == pad,
        f"{case.key}: the walked page's landing pad retired {obs.retirements.get('v_pad')} "
        f"times, not {pad}",
    )
    if old is None:
        return "no_wrong_path_walk"
    expect(
        old.reply is not None and old.data is not None,
        f"{case.key}: old walk unanswered",
    )
    assert old.reply is not None and old.data is not None
    want_old = pte(FRAME_OLD, LEAF if case.old_valid else 0)
    got_old = dword(old.data, case.old_leaf)
    expect(
        got_old == want_old,
        f"{case.key}: old walk read {got_old:#x}, not {want_old:#x}",
    )
    if not obs.held:
        return "not_held"
    if old.reply > sfence:
        return "late_reply_across_discard"
    satp = obs.retired.get("satp")
    if satp is not None and old.reply > satp:
        return "reply_after_root_write"
    return "drained_before_change"


def new_value_discard(case: Case) -> int:
    """Return the entry word of the walked slot on the new path."""
    if case.level == 0:
        return pte(FRAME_NEW, LEAF)
    return pte(T1_NEW if case.level == 2 else T0_NEW, POINTER)


# -------------------------------------------------------- negative-control mutators


def tag_discarded_as_fresh(obs: Observation, case: Case) -> Observation:
    """Relabel the discarded old-path reply as the answer to the fresh request."""
    old_line = (case.old_leaf) & ~(LINE - 1)
    sfence = obs.retired["sfence"]
    old = first_walk(obs, old_line, obs.retired.get("fence_flush", 0), sfence)
    fresh = first_walk(obs, case.pte & ~(LINE - 1), sfence)
    assert old is not None and fresh is not None
    walks = [
        replace(w, reply=old.reply, ident=old.ident, data=old.data, raw=old.raw)
        if w is fresh
        else w
        for w in obs.walks
    ]
    return replace(obs, walks=walks)


def exchange_entries(case: Case) -> Case:
    """Present an observation of one end as if the entry at the other end had been walked."""
    return replace(case, end="last" if case.end == "first" else "first")


def synthetic_publish(case: Case) -> Observation:
    """Build a valid-by-construction observation of a publish image, for the mutation controls."""
    line = case.pte & ~(LINE - 1)
    lanes = {a: sentinel_pte(a) for a in range(line, line + LINE, 8)}
    old = dict(lanes) | {case.pte: old_value(case)}
    new = dict(lanes) | {case.pte: new_value(case)}

    def data(words: dict[int, int]) -> int:
        return sum(v << (64 * ((a >> 3) & 3)) for a, v in words.items())

    raw = b"".join(old[a].to_bytes(8, "little") for a in sorted(old))
    walks = [
        Walk(10, line, 1, 14, data(old), 0, raw),
        Walk(100, line, 2, 104, data(new), 0, raw),
    ]
    other = case.other_pte & ~(LINE - 1)
    final = {
        line: b"".join(new[a].to_bytes(8, "little") for a in sorted(new)),
        other: b"".join(
            canary(a).to_bytes(8, "little") for a in range(other, other + LINE, 8)
        ),
    }
    if case.level == 2 and case.end == "first":
        fixed = dict(new)
        fixed[case.table + 8] = pte(DEVICE, DEVICE_LEAF)
        fixed[case.table + 16] = pte(BASE, LEAF)
        final[line] = b"".join(fixed[a].to_bytes(8, "little") for a in sorted(fixed))
    return Observation(
        values={
            "warm": expected_value(case, "old"),
            "use": expected_value(case, "new"),
        },
        retired={"publish": 50, "sfence": 60},
        walks=walks,
        lines=final,
    )


def synthetic_discard(case: Case) -> Observation:
    """Build a valid-by-construction late-reply observation of a discard image."""
    old_line = (case.old_leaf) & ~(LINE - 1)
    leaf = pte(FRAME_OLD, LEAF) if case.old_valid else pte(FRAME_OLD, 0)
    old_data = leaf << (64 * (((case.old_leaf) >> 3) & 3))
    line = case.pte & ~(LINE - 1)
    new_data = new_value_discard(case) << (64 * ((case.pte >> 3) & 3))
    walks = [Walk(40, old_line, 5, 120, old_data), Walk(130, line, 6, 140, new_data)]
    return Observation(
        values={"use": expected_value(case, "new" if case.change else "old")},
        retired={"fence_flush": 20, "sfence": 100},
        walks=walks,
        held=True,
        released=110,
        reason="discard",
        retirements={"v_pad": 1 if case.client == "I" else 0},
    )


def reject(check: Callable[[], object], reason: str) -> str:
    """Run a check that must fail with a message containing the reason."""
    try:
        check()
    except AssertionError as error:
        message = str(error)
        expect(
            reason in message,
            f"rejected for the wrong reason: {message} (wanted {reason})",
        )
        return message
    raise AssertionError(f"accepted a broken observation (wanted rejection: {reason})")


def challenge() -> int:
    """Mutate one field of a valid fixture per named negative and require the right rejection."""
    count = 0

    def check_reject(check: Callable[[], object], reason: str) -> str:
        nonlocal count
        message = reject(check, reason)
        count += 1
        return message

    for level in LEVELS:
        for end in ENDS:
            for client in CLIENTS:
                case = Case(level, end, client)
                good = synthetic_publish(case)
                check_publish(case, good)
                # Exchange the first and final entries.
                check_reject(
                    lambda: check_publish(exchange_entries(case), good), "entry line"
                )
                check_reject(
                    lambda: check_publish(case, replace(good, lines={})),
                    "was not read back",
                )
                # A stale reply, a stale use, a written-back block and a changed neighbor.
                stale = replace(
                    good,
                    walks=[
                        good.walks[0],
                        replace(good.walks[1], data=good.walks[0].data),
                    ],
                )
                check_reject(lambda: check_publish(case, stale), "stale entry")
                check_reject(
                    lambda: check_publish(
                        case,
                        replace(
                            good,
                            values={**good.values, "use": expected_value(case, "old")},
                        ),
                    ),
                    "not the new frame",
                )
                check_reject(
                    lambda: check_publish(
                        case, replace(good, axi_writes=[(50, case.pte & ~(BLOCK - 1))])
                    ),
                    "written back",
                )
                lines = dict(good.lines)
                other = case.other_pte & ~(LINE - 1)
                lines[other] = bytes(LINE)
                check_reject(
                    lambda: check_publish(case, replace(good, lines=lines)),
                    "opposite end",
                )
                dcase = Case(level, end, client, "discard")
                dgood = synthetic_discard(dcase)
                check_discard(dcase, dgood)
                # Tag a discarded response as the fresh one.
                tagged = tag_discarded_as_fresh(dgood, dcase)
                check_reject(
                    lambda: check_discard(dcase, tagged), "tagged as the fresh one"
                )
                check_reject(
                    lambda: check_discard(exchange_entries(dcase), dgood), "entry line"
                )
                # The fresh use reaches the old frame when the old reply is taken as fresh.
                check_reject(
                    lambda: check_discard(
                        dcase,
                        replace(dgood, values={"use": expected_value(dcase, "old")}),
                    ),
                    "expected the new frame",
                )
                # A fresh walk that read the old leaf.
                bad = replace(
                    dgood,
                    walks=[
                        dgood.walks[0],
                        replace(dgood.walks[1], data=dgood.walks[0].data),
                    ],
                )
                check_reject(lambda: check_discard(dcase, bad), "stale or wrong entry")
    return count
