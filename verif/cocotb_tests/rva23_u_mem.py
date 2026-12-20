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

"""Check split redirects, reservation outcomes, aliases and coherent DMA."""

import struct
import sys
from dataclasses import replace

from .rva23_common import Image, Layout, POISON
from .rva23_order import MASK, Trial, OrderedMonitor, equal, flip, pack, reject, sites

NUMBER = 2
WATCHDOG = 800000
LAYOUT = [
    Layout(group, p, 416)
    for group, n in enumerate((10, 18, 8, 12, 4), 200)
    for p in range(n)
]
EXCLUSIONS = {
    200: "vector or PMA and translation",
    202: "alignment, reservation synonym or WRS",
    203: "cache policy",
    204: "coherent DMA",
}
B = 0x40000080
P = 0x40001000
SRC, DST = 0x81120000, 0x81121000
RX, RW = 0x40002000, 0x40004000
FIXED = 0xFEDCBA9876543210
FIRST = 0x123456789ABCDEF0
OLD = 0xDEADBEEF80000002
AMO = "swap add xor and or min max minu maxu".split()
SPLIT = ("half", "word", "double", "double", "single")
CBO = ["zero"] * 4 + ["clean", "flush", "inval", "inval", "zero", "flush", "inval"]
ORDER = (
    "site_config",
    "site_seed",
    "site_mask",
    "site_vload",
    "site_extract",
    "site_byte",
)
WORDS = dict(
    site_half=0x5D283,
    site_word=0x5A283,
    site_double=0x5B283,
    site_single=0x5A007,
    store_half=0x659023,
    store_word=0x65A023,
    store_double=0x65B023,
    store_single=0x15A027,
    site_denied=0x65B023,
    site_config=0xC1047057,
    site_seed=0x42006057,
    site_mask=0x7E002057,
    site_vload=0x5E407,
    site_extract=0x420022D7,
    site_byte=0xFF2F293,
    site_vstore=0x5E427,
    site_badlr=0x1005B2AF,
    site_badsc=0x1865B2AF,
    site_badamo=0xC5B2AF,
    site_wait=0xD00073,
    site_alias_lr=0x1005B3AF,
    site_alias_sc=0x186632AF,
    site_second=0x19E5BFAF,
    site_zero=0x45A00F,
    site_clean=0x15A00F,
    site_flush=0x25A00F,
    site_inval=0x5A00F,
    site_release=0xA5323AF,
    site_acquire=0x4032E2F,
    site_return=0x662223,
    u_done=0x73,
)
for _p in range(18):
    _fun = (1, 0, 4, 12, 8, 16, 20, 24, 28)[_p // 2]
    WORDS["site_" + AMO[_p // 2] + "wd"[_p % 2]] = (
        (_fun << 27)
        | ((_p & 1) << 26)
        | ((_p >> 1 & 1) << 25)
        | 0x65A2AF
        | ((_p & 1) << 12)
    )
for _i in (1, 2):
    WORDS.update(
        {
            f"site_{label}{_i}": word
            for label, word in (
                ("write", 0x662023),
                ("fence", 0x330000F),
                ("ifence", 0x100F),
                ("call", 0x580E7),
            )
        }
    )
for _label in ("lrw", "lrd", "twice"):
    WORDS["site_lr_" + _label] = 0x1405A3AF + 4096 * (_label != "lrw")
    WORDS["site_sc_" + _label] = 0x1A65A2AF + 4096 * (_label != "lrw")
for _r in (1, 2):
    for _name, _imm in zip("irw", (0, 1, 3)):
        WORDS[f"site_prefetch_a{_r}_{_name}"] = (
            0x6013 + ((_r + 10) << 15) + (_imm << 20)
        )


def audit(image: Image) -> None:
    """Bind independent AMO order bits, templates and straight-line mask preparation."""
    sites(image, WORDS)
    assert image.read(image.pc[ORDER[0]], 24) == struct.pack(
        "<6I", *(WORDS[x] for x in ORDER)
    )
    for i in (1, 2):
        assert image.read(image.pc[f"template{i}"], 8) == code(i)
        assert image.pc[f"site_back{i}"] == image.pc[f"site_call{i}"] + 4


def code(n: int) -> bytes:
    """Construct ADDI x5,x0,n followed by RET."""
    return struct.pack("<II", (n << 20) | 0x293, 0x8067)


def memory(group: int, p: int) -> tuple[list[int], bytes]:
    """Predict all defined suffix words and every byte including side guards."""
    b = bytearray((59 + 29 * i) & 255 for i in range(192))
    q = [POISON] * 8
    q[7] = int.from_bytes(b[-8:], "little")
    if group == 200:
        if p < 5:
            i = (65, 93, 125, 61, 65)[p]
            n = (2, 4, 8, 8, 4)[p]
            if p == 1:
                b[i + 3] |= 128
            q[0] = int.from_bytes(b[i : i + n], "little", signed=p == 1) & MASK
            if p == 4:
                q[0] |= 0xFFFFFFFF00000000
                q[6] = 0
            q[1] = FIXED % (1 << (8 * n))
            b[i : i + n] = pack(FIXED)[:n]
        elif p == 5:
            q = list(struct.unpack_from("<8I", b, 93))
        elif p == 6:
            q[4:6] = [0xB5, 8]
            for i in range(8):
                if 0xB5 >> i & 1:
                    struct.pack_into("<I", b, 93 + 4 * i, 0x3C000000 + 17 * i)
    elif group == 201:
        n = 8 if p & 1 else 4
        a = OLD % (1 << (8 * n))
        arg = 0x7FFFFFFF
        signed = a - (1 << (8 * n))
        q[0] = signed & MASK
        q[1] = (
            arg,
            a + arg,
            a ^ arg,
            a & arg,
            a | arg,
            min(signed, arg),
            max(signed, arg),
            min(a, arg),
            max(a, arg),
        )[p // 2] % (1 << (8 * n))
        b[64:72] = pack(OLD)
        b[64 : 64 + n] = pack(q[1])[:n]
    elif group == 202:
        if p in (0, 1, 2, 7):
            n = 4 if not p else 8
            b[64 : 64 + n] = pack(FIXED)[:n]
            q[0] = 0
            q[1] = int.from_bytes(b[64 : 64 + n], "little")
        if p == 6:
            q[0] = 7
    elif group == 203:
        q[:3] = [0xB0 if p == 9 else 0xF0, {7: 0xD0, 8: 0x70, 10: 0xC0}.get(p, 0xF0), B]
        q[5], q[7] = q[7], POISON
        if p < 4:
            b[64:128] = bytes(64)
        if 4 <= p <= 7:
            if p != 6:
                b[64:72] = pack(51)
                b[96:104] = pack(52)
            q[3:5] = [int.from_bytes(b[x : x + 8], "little") for x in (64, 96)]
    elif p == 0:
        q[:4] = [B, B + 64, 64, 1]
        q[5:7] = [FIRST, FIXED]
        b[64:72] = pack(FIRST)
        b[96:104] = pack(FIXED)
        b[128:132] = (1).to_bytes(4, "little")
    elif p < 3:
        q[:5] = [SRC, DST, 64, p - 1, 2]
        if p == 1:
            b[:8] = pack(FIRST)
            b[32:40] = pack(FIXED)
            b[64:128] = b[:64]
        else:
            b[64:128] = struct.pack("<16I", *(0xA3000100 + i for i in range(16)))
    else:
        q[:3] = [RW, RX, 64]
        q[5:7] = [1, 2]
        b[64:128] = b[:64]
        b[:8] = code(1)
        b[64:72] = code(2)
    return q, bytes(b)


def portable(group: int, p: int, q: list[int], block: bytes) -> bytes:
    """Normalize SC status while preserving the installed bytes."""
    if group == 200:
        return pack(q[0]) + block
    if group == 201:
        return pack(*q[:2]) + block
    if group == 202:
        installed = int.from_bytes(block[64 : 68 if p == 0 else 72], "little")
        return (
            pack(int(q[0] == 0), int(q[1] == 0) if p == 2 else POISON, installed)
            + block
        )
    return pack(*q[5:7]) if p else pack(q[3], *q[5:7]) + block


EXPECTED = {
    f"{g}/{p}": portable(g, p, *memory(g, p))
    for g, phases in ((200, range(5)), (201, range(18)), (202, range(3)), (204, (0, 3)))
    for p in phases
}


def project(t: Trial) -> bytes:
    """Extract only observed comparable results."""
    return portable(t.row.case, t.row.phase, list(t.words[20:28]), t.data[224:])


async def watch(m: OrderedMonitor) -> None:
    """Sample accepted coherent requests before SoC flops update."""
    from cocotb.triggers import RisingEdge
    from cocotb.utils import get_sim_time

    axi = m.dut.cpu_and_memory_subsystem.soc.gen_cached_tier.dma_engine
    engine = axi.engine
    edge = 0
    previous = 0
    while not m.stop:
        await RisingEdge(m.dut.i_clk)
        edge += 1
        if int(axi.i_rst.value):
            m.soc.clear()
            previous = 0
            continue
        ctrl = int(engine.ctrl_rd.value)
        stamp = (edge, int(get_sim_time("ps")))
        if int(engine.i_wr_en.value):
            m.soc.append(
                (
                    *stamp,
                    "reg",
                    int(engine.i_wr_offset.value),
                    int(engine.i_wr_data.value),
                )
            )
        if engine.o_dma_req_valid.value and engine.i_dma_req_ready.value:
            m.soc.append(
                (
                    *stamp,
                    "W" if engine.o_dma_req_write.value else "R",
                    int(engine.o_dma_req_addr.value),
                    0,
                )
            )
        if axi.i_dma_axi_bvalid.value and axi.o_dma_axi_bready.value:
            m.soc.append((*stamp, "B", None, int(axi.i_dma_axi_bresp.value)))
        if ctrl != previous:
            m.soc.append((*stamp, "ctrl", ctrl, int(engine.lines_q.value)))
            previous = ctrl


def dma(t: Trial, fill: bool, block: bytes) -> None:
    """Keep COPY open through M readback and ACK, and FILL before U consumption."""
    events = t.soc
    regs = [(x[3], x[4]) for x in events if x[2] == "reg"]
    equal(
        t.key + " DMA setup",
        regs,
        [
            (8, SRC),
            (12, DST),
            (16, 64),
            (20, int(fill)),
            (24, 0xA3000100 if fill else 0),
            (28, 0),
            (32, 0),
            (0, 1),
            (4, 1),
        ],
    )
    expected: list[tuple[str, int | None]] = []
    for offset in (0, 32):
        if not fill:
            expected.append(("R", SRC + offset))
        expected.extend([("W", DST + offset), ("B", None)])
    moves = [x for x in events if x[2] in ("R", "W", "B")]
    equal(t.key + " DMA transfers", [(x[2], x[3]) for x in moves], expected)
    assert all(x[4] == 0 for x in moves) and all(
        a[0] < b[0] for a, b in zip(moves, moves[1:])
    ), t.key + " DMA order"
    ctrl = [x for x in events if x[2] == "ctrl"]
    equal(t.key + " DMA status", [x[3] for x in ctrl], [1, 2, 0])
    start, ack = [x for x in events if x[2] == "reg"][-2:]
    assert (
        start[0] < ctrl[0][0] <= moves[0][0]
        and moves[-1][0] <= ctrl[1][0] < ack[0] < ctrl[2][0]
    ), t.key + " DMA boundary"
    assert ctrl[1][4] == 2 and ctrl[1][0] - start[0] <= 16384, t.key + " DMA deadline"
    if fill:
        t.chain(*(f"site_fill{i}" for i in range(16)))
        for i in range(16):
            equal(t.key + " fill", t.values(f"site_fill{i}"), [0xA3000100 + i])
        assert ctrl[-1][1] < next(
            e.time for e in t.events if e.pc == t.addr("site_fill0")
        ), t.key + " early load"
    else:
        t.chain("site_first_copy", "site_second_copy", "site_fence_copy")
        assert start[1] > t.traps[-1].time and all(
            ctrl[1][1] < e.time < ack[1] for e in t.events if e.pc == t.pc["evidence"]
        ), t.key + " COPY ownership"
    equal(t.key + " readback", t.observed(), list(struct.unpack_from("<8Q", block, 64)))


def check(t: Trial) -> None:
    """Require the full trap ledger and data for each phase."""
    g, p = t.row.case, t.row.phase
    q, block = memory(g, p)
    w = t.words[20:28]
    path: list[tuple[int, str | int, int | None]] = [(8, "u_done", 0)]
    if g == 200:
        if p < 5:
            name = SPLIT[p]
            path[:0] = [(4, "site_" + name, None), (6, "store_" + name, None)]
            t.chain("next_" + name, "after_" + name)
            expected = [4, None, 6, None, 8, 9]
            equal(
                t.key + " successors",
                [
                    e.cause
                    for e in t.events
                    if e.cause is not None
                    or e.pc in (t.addr("next_" + name), t.addr("after_" + name))
                ],
                expected,
            )
        elif p == 5:
            t.chain(*ORDER, "site_length")
            equal(t.key + " mask", t.values("site_byte"), [255])
            equal(t.key + " length", t.values("site_length"), [8])
        elif p == 6:
            t.chain("site_vstore")
        else:
            site = "site_double" if p == 7 else "site_denied"
            path = [
                (4 if p == 7 else 6, site, None),
                ((4, 6, 15)[p - 7], site, P if p == 9 else 0x40006001),
            ]
            assert not t.values("next_double" if p == 7 else "next_denied"), (
                t.key + " successor"
            )
    elif g == 201:
        site = "site_" + AMO[p // 2] + "wd"[p % 2]
        equal(t.key + " AMO", t.values(site), [q[0]])
    elif g == 202:
        if p in (0, 1, 2, 7):
            if p == 7:
                t.chain("site_alias_lr", "site_alias_sc", "site_mid")
                sc, mid = t.observed()
                equal(t.key + " alias", t.values("site_alias_sc"), [sc])
                equal(t.key + " installed", t.values("site_mid"), [mid])
                equal(
                    t.key + " synonym",
                    mid,
                    FIRST
                    if not sc
                    else int.from_bytes(memory(202, 3)[1][64:72], "little"),
                )
            name = {0: "lrw", 2: "twice"}.get(p, "lrd")
            lr, sc_site = "site_lr_" + name, "site_sc_" + name
            n = w[2]
            assert 1 <= n <= 64, t.key + " attempts"
            q[2] = n
            t.chain(*([lr, sc_site] * n), *(["site_second"] if p == 2 else []))
            codes = t.values(sc_site)
            assert codes[-1] == 0 and all(codes[:-1]), t.key + " success"
            if p == 2:
                assert w[1] and t.values("site_second") == [w[1]], t.key + " second SC"
                q[1] = w[1]
        elif p == 6:
            t.chain("site_wait", "next_wait")
        else:
            path = [
                (
                    4 if p == 3 else 6,
                    ("site_badlr", "site_badsc", "site_badamo")[p - 3],
                    B + 1,
                )
            ]
            if p == 4:
                t.chain("site_goodlr")
    elif g == 203:
        if p == 11:
            t.chain(*(label for label in WORDS if label.startswith("site_prefetch")))
        else:
            site = "site_" + CBO[p]
            if p >= 8:
                path = [(2, site, WORDS[site])]
            else:
                t.chain(
                    site,
                    *([f"site_low_{CBO[p]}", f"site_high_{CBO[p]}"] if p >= 4 else []),
                )
    elif p == 0:
        t.chain(
            "site_first_publish",
            "site_second_publish",
            "site_fence_publish",
            "site_release",
            "site_acquire",
            "site_payload0",
            "site_payload1",
        )
        equal(t.key + " release", t.values("site_release"), [0])
        equal(t.key + " acquire", t.values("site_acquire"), [1])
    elif p in (1, 2):
        dma(t, p == 2, block)
    else:
        seq: list[str | int] = ["site_return"]
        for i in (1, 2):
            seq.extend(
                [
                    f"site_write{i}",
                    f"site_fence{i}",
                    f"site_ifence{i}",
                    f"site_call{i}",
                    RX,
                    RX + 4,
                    f"site_back{i}",
                    f"site_rx{i}",
                    f"site_rw{i}",
                ]
            )
            equal(t.key + " link", t.values(f"site_call{i}"), [t.addr(f"site_back{i}")])
            for alias in ("rx", "rw"):
                equal(
                    t.key + " alias",
                    t.values(f"site_{alias}{i}"),
                    [int.from_bytes(code(i), "little")],
                )
        t.chain(*seq)
        assert not any(RW <= e.pc < RW + 4096 for e in t.events), t.key + " NX"
        equal(t.key + " fetch", t.values(RX), [1, 2])
        equal(
            t.key + " publication",
            t.observed(),
            [
                (0x81112 << 10) | 0x5B,
                (0x81112 << 10) | 0xD7,
                *struct.unpack_from("<8Q", block, 64),
            ],
        )
    t.ledger(path)
    if g != 204 or p not in (1, 2):
        assert not t.soc, t.key + " stray DMA"
    equal(t.key + " result", w, tuple(q))
    equal(t.key + " memory", t.data[224:], block)


def challenge(t: Trial) -> None:
    """Corrupt live bytes and independently remove ordered witnesses."""
    module = sys.modules[__name__]
    for index in (0, 64, 96, 191):
        reject(module, t, flip(t, 224 + index))
    reject(module, t, flip(t, 160))
    if t.key == "200/1":
        reject(module, t, flip(t, 167, 128))
    if t.key == "200/2":
        reject(
            module,
            t,
            replace(t, events=[e for e in t.events if e.pc != t.addr("after_double")]),
        )
    if t.key == "200/6":
        reject(module, t, flip(t, 224 + 97))
    if t.key == "200/9":
        reject(module, t, flip(t, 224 + 61))
    if t.row.case == 201:
        reject(module, t, flip(t, 168))
        reject(module, t, flip(t, 224 + 68))
    if t.key == "202/2":
        reject(module, t, replace(t, data=t.data[:168] + bytes(8) + t.data[176:]))
    if t.key in ("204/1", "204/2"):
        last = max(i for i, x in enumerate(t.soc) if x[2] == "B")
        reject(module, t, replace(t, soc=t.soc[:last] + t.soc[last + 1 :]))
        reject(
            module, t, replace(t, soc=t.soc[:last] + [t.soc[last - 1]] + t.soc[last:])
        )
        reject(module, t, replace(t, soc=[]))
    if t.key == "204/3":
        reject(module, t, replace(t, data=t.data[:160] + pack(RX) + t.data[168:]))
        reject(
            module,
            t,
            replace(
                t, events=[replace(e, value=1) if e.pc == RX else e for e in t.events]
            ),
        )


def takes(trials: list[Trial]) -> int:
    """Count the 13 assists separately from the S frames."""
    return 117
