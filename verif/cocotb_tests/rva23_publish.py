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

"""Check aligned parcel publication, PBMT changes, cache-block ownership and a RAM doorbell."""

import os
import struct
import sys
from dataclasses import replace

from .rva23_common import Image, Layout, POISON
from .rva23_order import Trial, equal, flip, pack, reject, sites
from .rva23_u_mem import watch  # noqa: F401  (samples the DMA engine for every selection)

NUMBER = 4
APP = "parcel_publish_16_32"
SLICE = int(os.environ.get("FROST_RVA23_SLICE", "0"))
assert SLICE in (0, 1, 2, 3), f"unknown slice {SLICE}"
WATCHDOG = 650000
RECORD = 576  # payload bytes: 20 frame words and 52 case words
CASE_WORDS = 52

PUBA, PUBB = 0x81100000, 0x83FFF000
XPAGE1, XPAGE2 = 0x81104000, 0x81105000
BLKPG, ATTRPG = 0x81106000, 0x81108000
DOORP, DOORF = 0x81109000, 0x8110A000
STAGE, VIEW = 0x81200000, 0x81201000
BIG2M = 0x81400000
WINDOW = 0x40000000
EXEC_VA, WRITE_VA = WINDOW + 0x2000, WINDOW + 0x4000
X1_VA, X2_VA = WINDOW + 0x6000, WINDOW + 0x7000
ATTR_VA = WINDOW + 0xA000
SEED = 0x5A00000000000000
MENV = 0xF0
PBMTE = 1 << 62
DIST = (128, 324, 520)
RESULT = (0x15, 0x0A, 0x1B)
CANARY = (0x1A1, 0x1A2, 0x1A3, 0x1A4, 0x1A5, 0x1A6)
ATTRIBUTE = (0, 1, 2, 0, 0, 2, 1, 0)
SITES = [
    (page, off, width)
    for page in (PUBA, PUBB)
    for off, width in ((30, 2), (4094, 2), (32, 4), (4092, 4))
]
OPS = ("clean", "flush", "inval", "zero")
OFFSETS = (0, 31, 32, 63)
DENIED = (("zero", 0x70), ("clean", 0xB0), ("inval", 0xC0))
HINTS = [
    f"site_hint_{kind}_{view}" for view in ("valid", "revoked") for kind in "irw"
] + ["site_hint_w_dirty"]


def groups(slice_id: int) -> list[tuple[int, int]]:
    """Return (case id, phase count) in the exact order the program runs them."""
    return {
        0: [(400, 8), (401, 2), (402, 8), (403, 8), (404, 4), (405, 3), (406, 1)],
        1: [(410, 32), (411, 9)],
        2: [(420, 16)],
        3: [(430, 4), (431, 4)],
    }[slice_id]


def layout(slice_id: int) -> list[Layout]:
    """One fixed-size record per phase."""
    return [Layout(g, p, RECORD) for g, n in groups(slice_id) for p in range(n)]


LAYOUT = layout(SLICE)
EXCLUSIONS: dict[int, str] = {}


# Independent instruction encoders, written from the ISA field tables rather than the program's.
def cj(off: int) -> int:
    """C.J with a signed even offset."""
    assert off % 2 == 0 and -2048 <= off < 2048
    o = off & 0xFFF
    fields = {12: 11, 11: 4, 10: 9, 9: 8, 8: 10, 7: 6, 6: 7, 5: 3, 4: 2, 3: 1, 2: 5}
    return 0xA001 | sum(((o >> src) & 1) << dst for dst, src in fields.items())


def jal(rd: int, off: int) -> int:
    """JAL with a signed even offset."""
    assert off % 2 == 0 and -(1 << 20) <= off < (1 << 20)
    o = off & 0x1FFFFF
    return (
        0x6F
        | rd << 7
        | ((o >> 12) & 0xFF) << 12
        | ((o >> 11) & 1) << 20
        | ((o >> 1) & 0x3FF) << 21
        | ((o >> 20) & 1) << 31
    )


def addi(rd: int, rs: int, imm: int) -> int:
    """ADDI with a 12-bit immediate."""
    return 0x13 | rd << 7 | rs << 15 | (imm & 0xFFF) << 20


def c_li(rd: int, imm: int) -> int:
    """C.LI with a non-negative 5-bit immediate."""
    assert 0 <= imm < 32
    return 0x4001 | rd << 7 | imm << 2


def store(funct3: int, rs1: int, rs2: int, imm: int = 0) -> int:
    """S-type store."""
    return (
        0x23 | (imm & 31) << 7 | funct3 << 12 | rs1 << 15 | rs2 << 20 | (imm >> 5) << 25
    )


def cbo(kind: int, rs1: int) -> int:
    """Zicbom or Zicboz instruction, kind in {0: inval, 1: clean, 2: flush, 4: zero}."""
    return 0x0F | 2 << 12 | rs1 << 15 | kind << 20


def prefetch(rs1: int, kind: int, offset: int = 0) -> int:
    """ORI x0, rs1, offset|kind with a 32-byte aligned offset."""
    assert not offset & 31 and kind in (0, 1, 3)
    return 0x6013 | rs1 << 15 | (offset | kind) << 20


FENCE_RW, FENCE_I, FENCE_OO = 0x0330000F, 0x0000100F, 0x0440000F
JALR_S1 = 0x67 | 1 << 7 | 9 << 15
RET = 0x00008067
WORDS: dict[str, int] = {}
for _name, _funct in (("pubh", 1), ("pubw", 2)):
    WORDS[f"site_write_{_name}"] = store(_funct, 18, 19)
    WORDS[f"site_start_{_name}"] = store(2, 20, 11)
    for _i in (0, 1, 2):
        WORDS[f"site_call{_i}_{_name}"] = JALR_S1
    for _i in (1, 2):
        WORDS[f"site_fence{_i}_{_name}"] = FENCE_RW
        WORDS[f"site_ifence{_i}_{_name}"] = FENCE_I
for _op, _kind in zip(OPS, (1, 2, 0, 4)):
    WORDS[f"site_{_op}"] = cbo(_kind, 12)
    WORDS[f"site_fence_{_op}"] = FENCE_RW
WORDS.update(
    site_split_lo=store(1, 18, 20),
    site_split_hi=store(1, 19, 21),
    site_split_fence=FENCE_RW,
    site_split_ifence=FENCE_I,
    site_split_call=JALR_S1,
    site_aflush_attr_flush=cbo(2, 11),
    site_afence_attr=0x0FF0000F,
    site_afence_attr_flush=0x0FF0000F,
    site_fence_oo=FENCE_OO,
    site_flag=store(3, 12, 6),
    site_ncload=0x5B283,
    site_amo=0x0065B2AF,
    site_lr=0x1005B2AF,
    u_done=0x73,
)


def load(rd: int, rs1: int, imm: int = 0) -> int:
    """LD with a 12-bit immediate."""
    return 0x03 | rd << 7 | 3 << 12 | rs1 << 15 | (imm & 0xFFF) << 20


def fence(pred: str, succ: str) -> int:
    """FENCE with predecessor and successor sets written as letters."""
    bits = {"i": 8, "o": 4, "r": 2, "w": 1}
    value = lambda letters: sum(bits[c] for c in letters)  # noqa: E731
    return 0x0F | value(succ) << 20 | value(pred) << 24


# Every block, attribute and DMA-start site: the two sectors are touched at doubleword granularity.
for _op in OPS:
    WORDS[f"site_pre_{_op}"] = load(6, 11)
    for _i in range(8):
        WORDS[f"site_ds{_i}_{_op}"] = store(3, 11, 5, 8 * _i)
        WORDS[f"site_rb{_i}_{_op}"] = load(5, 11, 8 * _i)
        WORDS[f"site_mv{_i}_{_op}"] = load(5, 13, 8 * _i)
for _name in ("attr", "attr_flush"):
    for _i in range(8):
        WORDS[f"site_aold{_i}_{_name}"] = load(5, 11, 8 * _i)
        WORDS[f"site_awr{_i}_{_name}"] = store(3, 11, 5, 8 * _i)
        WORDS[f"site_ard{_i}_{_name}"] = load(5, 11, 8 * _i)
for _name, _before, _after in (
    ("dma_ow", ("w", "o"), ("i", "r")),
    ("dma_ww", ("w", "w"), ("r", "r")),
    ("dma_full", ("iorw", "iorw"), ("iorw", "iorw")),
):
    for _i in range(8):
        WORDS[f"site_ds{_i}_{_name}"] = store(3, 11, 5, 8 * _i)
    WORDS[f"site_pre_{_name}"] = fence(*_before)
    WORDS[f"site_start_{_name}"] = store(2, 9, 6)
    WORDS[f"site_post_{_name}"] = fence(*_after)
for _view, _reg in (("valid", 11), ("revoked", 9)):
    for _kind, _name in ((0, "i"), (1, "r"), (3, "w")):
        WORDS[f"site_hint_{_name}_{_view}"] = prefetch(_reg, _kind)
WORDS["site_hint_w_dirty"] = prefetch(11, 3, 32)
for _i in range(8):
    WORDS[f"site_dp{_i}"] = store(3, 11, 5, 8 * _i)


def audit(image: Image) -> None:
    """Bind the linked probe words and the assembler's own parcel encodings."""
    sites(image, WORDS)
    for d in DIST:
        for label, word in (
            (f"ref_cj_p{d}", cj(d)),
            (f"ref_cj_m{d}", cj(-d)),
        ):
            assert image.read(image.pc[label], 2) == struct.pack("<H", word), label
        for label, word in (
            (f"ref_jal5_p{d}", jal(5, d)),
            (f"ref_jal6_m{d}", jal(6, -d)),
        ):
            assert image.read(image.pc[label], 4) == struct.pack("<I", word), label
    for name in ("pubh", "pubw"):
        assert image.pc[f"site_back0_{name}"] == image.pc[f"site_call0_{name}"] + 4


def u64s(b: bytes) -> tuple[int, ...]:
    """Little-endian doublewords."""
    return struct.unpack(f"<{len(b) // 8}Q", b)


def direction(off: int) -> int:
    """Return -1 when the pads lie before the site (end of the page), else +1."""
    return -1 if off > 2048 else 1


def parcel(width: int, k: int, sign: int) -> bytes:
    """Image k (0 old, 1 new, 2 third) of the parcel under test."""
    if width == 2:
        return struct.pack("<H", cj(sign * DIST[k]))
    return struct.pack("<I", jal(5 + k, sign * DIST[k]))


def page_image(page: int, off: int, width: int, k: int = 0) -> bytes:
    """Return the whole code page with parcel image k installed."""
    img = bytearray(4096)
    sign = direction(off)
    entry = b"\x01\x00" if width == 2 else struct.pack("<I", 0x13)
    img[off - width : off] = entry
    for i in range(3):
        pad = off + sign * DIST[i]
        if width == 2:
            body = struct.pack("<HH", c_li(28 + i, RESULT[i]), 0x8082)
        else:
            body = struct.pack("<II", addi(28 + i, 0, RESULT[i]), RET)
        img[pad : pad + 2 * width] = body
    img[off : off + width] = parcel(width, k, sign)
    return bytes(img)


def pub_expected(p: int) -> list[int]:
    """Return the registers after each call, the final block, its guard and the staged image."""
    page, off, width = SITES[p]
    q = [POISON] * CASE_WORDS
    regs = list(CANARY)
    for k in range(3):
        if width == 2:
            regs[3 + k] = RESULT[k]
        else:
            regs[k] = EXEC_VA + off + 4
            regs[3 + k] = RESULT[k]
        q[6 * k : 6 * k + 6] = regs
    q[18] = 2
    img = page_image(page, off, width, 2)
    block = off & ~63
    guard = block + 64 if off < 2048 else block - 64
    q[20:28] = u64s(img[block : block + 64])
    q[28:36] = u64s(img[guard : guard + 64])
    q[36:44] = u64s(img[block : block + 64])
    return q


def split_expected(p: int) -> list[int]:
    """Return the halves of an instruction in two pages; the second page may have lost X."""
    q = [POISON] * CASE_WORDS
    q[0] = 0x44 if p else POISON
    tail = bytearray(32)
    tail[28:30] = b"\x01\x00"
    tail[30:32] = struct.pack("<H", addi(28, 0, 0x44) & 0xFFFF)
    head = bytearray(32)
    head[0:2] = struct.pack("<H", addi(28, 0, 0x44) >> 16)
    head[2:4] = b"\x82\x80"
    q[1:5] = u64s(bytes(tail))
    q[5:9] = u64s(bytes(head))
    return q


def pattern(j: int) -> bytes:
    """Distinct bytes per block index, none of them 0x80-complement ambiguous."""
    return bytes(1 + ((37 * i + 53 * j) % 127) for i in range(64))


def dirty(block: bytes) -> bytes:
    """Return the block as the probe's stores leave it: every byte exclusive-ORed with 0x80."""
    return bytes(b ^ 0x80 for b in block)


def own_expected(
    blk: int, op: str, menv: int = MENV | PBMTE, senv: int = MENV
) -> list[int]:
    """Probe, memory, hart and coherent-peer views of a block after one operation."""
    base, d = pattern(blk), dirty(pattern(blk))
    after = {"clean": d, "flush": d, "inval": base, "zero": bytes(64)}[op]
    # A non-cacheable read of the DDR alias reaches the home through the coherent DMA ingress (see
    # the cache README), so it sees the same bytes as the coherent views: the dirty zeros of a
    # cbo.zero as well as the written-back bytes of a clean or flush.
    memory = after
    q = [POISON] * CASE_WORDS
    q[0], q[1] = u64s(d[:8])[0], u64s(d[32:40])[0]
    q[2:10] = u64s(after)
    q[10:18] = u64s(memory)
    q[18:26] = u64s(after)
    q[26:34] = u64s(after)
    q[34:42] = u64s(pattern(2 + blk))
    q[42:50] = u64s(pattern(4 + blk))
    q[50], q[51] = menv, senv
    return q


def leaf(pa: int, a: int) -> int:
    """Read/write user leaf with PBMT a."""
    return ((pa >> 12) << 10) | 0xD7 | a << 61


def attr_expected(p: int, a: int, entry_pa: int = ATTRPG) -> list[int]:
    """Old contents, new contents, the physical copy, the CSR and the leaf."""
    q = [POISON] * CASE_WORDS
    before = [
        SEED + i if p % 8 == 0 else SEED + 0x1000000 * (p % 8) + i for i in range(8)
    ]
    after = [SEED + 0x1000000 * (p % 8 + 1) + i for i in range(8)]
    q[0:8], q[8:16], q[16:24] = before, after, after
    q[24] = MENV | PBMTE
    q[25] = leaf(entry_pa, a)
    return q


FAULTS = (
    (13, "site_ncload", 1, 0),
    (13, "site_ncload", 3, PBMTE),
    (7, "site_amo", 1, PBMTE),
    (5, "site_lr", 2, PBMTE),
)


def fault_expected(p: int) -> list[int]:
    """Nothing retires and memory is unchanged."""
    q = [POISON] * CASE_WORDS
    q[0] = 0x1C0
    q[1] = MENV | FAULTS[p][3]
    q[2] = leaf(ATTRPG, FAULTS[p][2])
    q[3:11] = [SEED + i for i in range(8)]
    return q


def door_expected(p: int) -> list[int]:
    """Return the payload seen before the flag by the hart and by the coherent peer."""
    payload = [0x1122334455667788 + i for i in range(8)]
    q = [POISON] * CASE_WORDS
    q[0], q[1] = MENV | (p == 2), MENV | (p == 0)
    q[2:10] = payload
    q[10] = 1
    q[11:19] = payload
    q[19] = 1
    q[20], q[21] = 1, payload[7]
    return q


def hint_expected() -> list[int]:
    """Prefetch hints change nothing, even through a revoked mapping."""
    q = [POISON] * CASE_WORDS
    q[0:8] = q[8:16] = u64s(dirty(pattern(0)))
    q[16:24] = u64s(pattern(2))
    q[24:32] = u64s(pattern(4))
    return q


def denied_expected(p: int) -> list[int]:
    """Return the dirty block, neighbours and engine view left by a cleared grant."""
    k, group = p % 3, p // 3
    d = dirty(pattern(0))
    q = [POISON] * CASE_WORDS
    q[0], q[1] = u64s(d[:8])[0], u64s(d[32:40])[0]
    q[18:26] = q[26:34] = u64s(d)
    q[34:42] = u64s(pattern(2))
    q[42:50] = u64s(pattern(4))
    env = DENIED[k][1]
    q[50], q[51] = (env | PBMTE, MENV) if group else (MENV | PBMTE, env)
    return q


def dma_expected(p: int) -> list[int]:
    """DMA start from S or U mode: the engine copies the dirty bytes under every fence variant."""
    d = u64s(dirty(pattern(0)))
    q = [POISON] * CASE_WORDS
    q[0] = 2
    q[1:9] = q[9:17] = d
    q[17:25] = u64s(pattern(2))
    q[25:33] = u64s(pattern(4))
    q[33], q[34] = MENV | (p == 1), MENV | (p == 2)
    return q


def expected_words(g: int, p: int) -> list[int]:
    """Return the independent model of every case word."""
    if g == 400:
        return pub_expected(p)
    if g == 401:
        return split_expected(p)
    if g == 402:
        return own_expected(p >> 2, OPS[p & 3])
    if g == 403:
        return attr_expected(p, ATTRIBUTE[p])
    if g == 404:
        return fault_expected(p)
    if g == 405:
        return door_expected(p)
    if g == 406:
        return hint_expected()
    if g == 410:
        return own_expected((p >> 3) & 1, OPS[p & 3])
    if g == 411:
        return denied_expected(p)
    if g == 420:
        return attr_expected(p, ATTRIBUTE[p & 7], BIG2M if p < 8 else 0x80000000)
    return dma_expected(p)  # 430 from S, 431 from U


EXPECTED = {
    f"{r.case}/{r.phase}": pack(*expected_words(r.case, r.phase)) for r in LAYOUT
}


def project(t: Trial) -> bytes:
    """Every case word is portable: no timing and no virtual-address encoding."""
    return pack(*t.words[20:])


def dma(t: Trial, copies: list[tuple[int, int]]) -> None:
    """Match each 64-byte coherent copy: registers, line transfers, status and boundaries."""
    events = t.soc
    regs = [(x[3], x[4]) for x in events if x[2] == "reg"]
    want = []
    for src, dst in copies:
        want += [
            (8, src),
            (12, dst),
            (16, 64),
            (20, 0),
            (24, 0),
            (28, 0),
            (32, 0),
            (0, 1),
            (4, 1),
        ]
    equal(t.key + " DMA setup", regs, want)
    moves = [x for x in events if x[2] in ("R", "W", "B")]
    transfers: list[tuple[str, int | None]] = []
    for src, dst in copies:
        for offset in (0, 32):
            transfers += [("R", src + offset), ("W", dst + offset), ("B", None)]
    equal(t.key + " DMA transfers", [(x[2], x[3]) for x in moves], transfers)
    assert all(x[4] == 0 for x in moves) and all(
        a[0] < b[0] for a, b in zip(moves, moves[1:])
    ), t.key + " DMA order"
    ctrl = [x for x in events if x[2] == "ctrl"]
    equal(t.key + " DMA status", [x[3] for x in ctrl], [1, 2, 0] * len(copies))
    starts = [x for x in events if x[2] == "reg" and (x[3], x[4]) in ((0, 1), (4, 1))]
    for i in range(len(copies)):
        start, ack = starts[2 * i : 2 * i + 2]
        mine = moves[6 * i : 6 * i + 6]
        c = ctrl[3 * i : 3 * i + 3]
        assert (
            start[0] < c[0][0] <= mine[0][0]
            and mine[-1][0] <= c[1][0] < ack[0] < c[2][0]
        ), t.key + " DMA boundary"
        assert c[1][4] == 2 and c[1][0] - start[0] <= 16384, t.key + " DMA deadline"


def site_pcs(page_site: tuple[int, int, int], k: int) -> list[int]:
    """Entry, jump, pad and pad return of call k, as virtual addresses."""
    page, off, width = page_site
    pad = EXEC_VA + off + direction(off) * DIST[k]
    return [EXEC_VA + off - width, EXEC_VA + off, pad, pad + width]


def sequence(site: tuple[int, int, int], name: str) -> list[str | int]:
    """Exact retirement order of one publication probe, in program order."""
    seq: list[str | int] = []
    for k in range(3):
        seq += [f"site_call{k}_{name}", *site_pcs(site, k), f"site_back{k}_{name}"]
        if k == 0:
            seq += [f"site_write_{name}", f"site_fence1_{name}", f"site_ifence1_{name}"]
        if k == 1:
            seq += [f"site_start_{name}", f"site_fence2_{name}", f"site_ifence2_{name}"]
    return seq


def check_pub(t: Trial) -> None:
    """Three calls, two replacements, one real DMA copy and no stale landing."""
    p = t.row.phase
    site = SITES[p]
    page, off, width = site
    name = "pubh" if width == 2 else "pubw"
    t.chain(*sequence(site, name))
    for k in range(3):
        pcs = site_pcs(site, k)
        equal(t.key + f" pad{k}", t.values(pcs[2]), [RESULT[k]])
    if width == 4:
        equal(t.key + " link", t.values(EXEC_VA + off), [EXEC_VA + off + 4] * 3)
    block = off & ~63
    dma(t, [(STAGE + 64 * p, page + block)])
    done = next(x for x in t.soc if x[2] == "ctrl" and x[3] == 2)[1]
    fence, ifence, third = (
        next(e.time for e in t.events if e.pc == t.addr(f"site_{step}_{name}"))
        for step in ("fence2", "ifence2", "call2")
    )
    assert done < fence < ifence < third, t.key + " stale landing"
    t.ledger([(8, "u_done", 0)])


def check_split(t: Trial) -> None:
    """Check that the second half's page decides: cause 12 at the first page, or one success."""
    p = t.row.phase
    first = [
        "site_split_lo",
        "site_split_hi",
        "site_split_fence",
        "site_split_ifence",
        "site_split_call",
    ]
    if p == 0:
        t.chain(*first, X1_VA + 4092)
        t.ledger([(12, X1_VA + 4094, X2_VA)])
    else:
        t.chain(*first, X1_VA + 4092, X1_VA + 4094, X2_VA + 2, "site_split_back")
        equal(t.key + " split", t.values(X1_VA + 4094), [0x44])
        t.ledger([(8, "u_done", 0)])


def supervisor_exit(t: Trial) -> tuple[int, str, int]:
    """Supervisor probes return to an EBREAK whose trap value is its own address."""
    return (3, "S:s_done", t.pc["s_done"])


def check_own(t: Trial) -> None:
    """Dirty both sectors, one operation, then probe, hart and peer readbacks."""
    g, p = t.row.case, t.row.phase
    supervisor = g == 410 and p >= 16
    pre = "S:" if supervisor else ""
    op = OPS[p & 3]
    blk = (p >> 3) & 1 if g == 410 else p >> 2
    t.chain(
        *(f"{pre}site_ds{i}_{op}" for i in range(8)),
        f"{pre}site_{op}",
        f"{pre}site_fence_{op}",
        *(f"{pre}site_rb{i}_{op}" for i in range(8)),
        *(f"{pre}site_mv{i}_{op}" for i in range(8)),
    )
    dma(t, [(BLKPG + (0xFC0 if blk else 0x400), VIEW)])
    q = own_expected(blk, op)
    for i in range(8):
        equal(t.key + " readback", t.values(f"{pre}site_rb{i}_{op}"), [q[2 + i]])
        equal(t.key + " alias view", t.values(f"{pre}site_mv{i}_{op}"), [q[10 + i]])
    t.ledger(
        [supervisor_exit(t) if supervisor else (8, "u_done", 0)], supervisor=supervisor
    )


def check_denied(t: Trial) -> None:
    """Check that a cleared grant raises an illegal instruction and changes nothing."""
    p = t.row.phase
    k, supervisor = p % 3, p // 3 == 1
    op = DENIED[k][0]
    pre = "S:" if supervisor else ""
    t.chain(*(f"{pre}site_ds{i}_{op}" for i in range(8)), f"{pre}site_pre_{op}")
    dma(t, [(BLKPG + 0x400, VIEW)])
    word = cbo({"zero": 4, "clean": 1, "inval": 0}[op], 12)
    t.ledger([(2, f"{pre}site_{op}", word)], supervisor=bool(supervisor))


def check_dma_start(t: Trial) -> None:
    """Check that a start from S or U copies the dirty block under every fence variant."""
    supervisor = t.row.case == 430
    pre = "S:" if supervisor else ""
    name = ("dma_ow", "dma_ww", "dma_ww", "dma_full")[t.row.phase]
    t.chain(
        *(f"{pre}site_ds{i}_{name}" for i in range(8)),
        f"{pre}site_pre_{name}",
        f"{pre}site_start_{name}",
        f"{pre}site_post_{name}",
    )
    dma(t, [(BLKPG + 0x400, VIEW)])
    done = next(x for x in t.soc if x[2] == "ctrl" and x[3] == 2)[1]
    post = next(e.time for e in t.events if e.pc == t.addr(f"{pre}site_post_{name}"))
    assert done < post, t.key + " completion fence before the engine finished"
    t.ledger(
        [supervisor_exit(t) if supervisor else (8, "u_done", 0)], supervisor=supervisor
    )


def check_attr(t: Trial) -> None:
    """Old and new bytes retire through the live attribute."""
    g, p = t.row.case, t.row.phase
    flush = not ATTRIBUTE[p & 7]
    name = "attr_flush" if flush else "attr"
    labels = [f"site_{k}{i}_{name}" for k in ("aold", "awr", "ard") for i in range(8)]
    t.chain(*labels, *([f"site_aflush_{name}"] if flush else []), f"site_afence_{name}")
    q = expected_words(g, p)
    for i in range(8):
        equal(t.key + " old", t.values(f"site_aold{i}_{name}"), [q[i]])
        equal(t.key + " read", t.values(f"site_ard{i}_{name}"), [q[8 + i]])
    t.ledger([(8, "u_done", 0)])


def check_door(t: Trial) -> None:
    """Payload stores, the device-output fence and the flag retire in program order."""
    t.chain(*(f"site_dp{i}" for i in range(8)), "site_fence_oo", "site_flag")
    dma(t, [(DOORP, VIEW), (DOORF, VIEW + 64)])
    t.ledger([(8, "u_done", 0)])


def check_hints(t: Trial) -> None:
    """Every hint retires and none traps."""
    t.chain(*HINTS)
    t.ledger([(8, "u_done", 0)])


def check(t: Trial) -> None:
    """Compare every word and the ordered evidence of one case."""
    g, p = t.row.case, t.row.phase
    equal(t.key + " result", t.words[20:], tuple(expected_words(g, p)))
    if g == 400:
        check_pub(t)
    elif g == 401:
        check_split(t)
    elif g == 402:
        check_own(t)
    elif g in (403, 420):
        check_attr(t)
    elif g == 404:
        cause, label, _, _ = FAULTS[p]
        t.ledger([(cause, label, ATTR_VA)])
    elif g == 405:
        check_door(t)
    elif g == 406:
        check_hints(t)
    elif g == 410:
        check_own(t)
    elif g == 411:
        check_denied(t)
    else:
        check_dma_start(t)
    if g not in (400, 402, 405, 410, 411, 430, 431):
        assert not t.soc, t.key + " stray DMA"


def challenge(t: Trial) -> None:
    """Corrupt live words and remove or alter ordered witnesses."""
    module = sys.modules[__name__]
    g = t.row.case
    for word in (0, 18, 20, 36, 45):
        reject(module, t, flip(t, 160 + 8 * word))
    if g == 400:
        name = "pubh" if SITES[t.row.phase][2] == 2 else "pubw"
        reject(
            module,
            t,
            replace(
                t,
                events=[e for e in t.events if e.pc != t.addr(f"site_ifence2_{name}")],
            ),
        )
        pad = site_pcs(SITES[t.row.phase], 2)[2]
        reject(
            module,
            t,
            replace(
                t, events=[replace(e, value=1) if e.pc == pad else e for e in t.events]
            ),
        )
        last = max(i for i, x in enumerate(t.soc) if x[2] == "B")
        reject(module, t, replace(t, soc=t.soc[:last] + t.soc[last + 1 :]))
        reject(module, t, replace(t, soc=[]))
    if g in (403, 420):
        reject(module, t, flip(t, 160 + 8 * 24))
    if g == 404:
        reject(module, t, flip(t, 160 + 8 * 3))


def takes(trials: list[Trial]) -> int:
    """Every case has one probe trap and the harness' return to M."""
    return 2 * len(trials)
