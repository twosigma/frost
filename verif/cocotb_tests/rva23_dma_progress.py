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

"""Check a DMA-to-CPU flag handoff, a restarted translated LR/SC and an interrupt rendezvous."""

import os
import struct
import sys
from dataclasses import replace

from .rva23_common import Image, Layout, POISON
from .rva23_order import Trial, equal, flip, pack, reject, sites

NUMBER = 5
APP = "rva23_dma_progress"
SLICE = int(os.environ.get("FROST_RVA23_SLICE", "0"))
assert SLICE in (0, 1, 2, 3), f"unknown slice {SLICE}"
WATCHDOG = 250000
CASE = 64  # case words after the 20 frame words
RECORD = 8 * (20 + CASE)

WINDOW = 0x40000000
FLGO, FLGN, PAY = 0x81104000, 0x81105000, 0x81106000
LRO, LRN, LRX = 0x81108000, 0x81109000, 0x8110A000
FLAG, NEIGHBOR, FILL, LRPOS = 0x38, 0x30, 0x100, 0x40
OLD_FLAG = 0x0123456789ABCDEF
NEW_FLAG = (0xFEEDFACE00000000, 0x00000000CAFEBEEF)
DIRTY = 0xD1D1D1D1D1D1D1D1
NEIGHBOR_INIT = 0x1111111111111111
STATUS = 0x80000001
STATUS_SX = 0xFFFFFFFF80000001
PATTERN = 0x11223340
MODE_STATUS, MODE_BURST, MODE_IRQ = 3, 11, 7
SO = 0xC7
SEI, STI, LCOFI = (1 << 63) | 9, (1 << 63) | 5, (1 << 63) | 13
MIP_ALL = 0x2220
CLAIM = 0x180018
LAST = 0x7777777777777777
GUARD = 0x5A5A5A5A
MARKERS = 8


def va(window: int) -> int:
    """Virtual base of one window page."""
    return WINDOW + 4096 * window


def leaf(pa: int, flags: int = SO) -> int:
    """Leaf entry for a page."""
    return ((pa >> 12) << 10) | flags


def groups(slice_id: int) -> list[tuple[int, int]]:
    """Return (case id, phase count) in the exact order the program runs them."""
    return {
        0: [(500, 2), (501, 2), (502, 2), (503, 2)],
        1: [(510, 4)],
        2: [(520, 2), (521, 2)],
        3: [(530, 3), (531, 1)],
    }[slice_id]


def layout(slice_id: int) -> list[Layout]:
    """One fixed-size record per phase."""
    return [Layout(g, p, RECORD) for g, n in groups(slice_id) for p in range(n)]


LAYOUT = layout(SLICE)
EXCLUSIONS: dict[int, str] = {}


# Independent instruction encoders, written from the ISA field tables rather than the program's.
def itype(op: int, funct3: int, rd: int, rs1: int, imm: int) -> int:
    """I-type instruction."""
    return op | rd << 7 | funct3 << 12 | rs1 << 15 | (imm & 0xFFF) << 20


def stype(funct3: int, rs1: int, rs2: int, imm: int = 0) -> int:
    """S-type store."""
    return (
        0x23 | (imm & 31) << 7 | funct3 << 12 | rs1 << 15 | rs2 << 20 | (imm >> 5) << 25
    )


def amo(funct5: int, aq: int, rl: int, funct3: int, rd: int, rs1: int, rs2: int) -> int:
    """Atomic memory operation, LR and SC."""
    return (
        0x2F
        | rd << 7
        | funct3 << 12
        | rs1 << 15
        | rs2 << 20
        | rl << 25
        | aq << 26
        | funct5 << 27
    )


WORDS: dict[str, int] = {}
for _name, _relaxed in (("handoff", False), ("handoff_rx", True)):
    WORDS[f"site_warma_{_name}"] = itype(0x03, 2, 5, 9, 0)  # lw t0, 0(s1)
    WORDS[f"site_warmb_{_name}"] = itype(0x03, 2, 6, 18, 0)  # lw t1, 0(s2)
    WORDS[f"site_pte_{_name}"] = stype(3, 19, 20)  # sd s4, 0(s3)
    WORDS[f"site_sfence_{_name}"] = 0x12000073 | 9 << 15  # sfence.vma s1, zero
    WORDS[f"site_dirty_{_name}"] = stype(3, 23, 28)  # sd t3, 0(s7)
    WORDS[f"site_start_{_name}"] = stype(2, 22, 5)  # sw t0, 0(s6)
    WORDS[f"site_poll_{_name}"] = (
        itype(0x03, 2, 5, 9, 0) if _relaxed else amo(0x08, 1, 0, 2, 5, 9, 0)
    )  # lw t0, 0(s1) or amoor.w.aq t0, zero, (s1)
    for _i in range(16):
        WORDS[f"site_pl{_i}_{_name}"] = itype(0x03, 2, 6, 21, 4 * _i)  # lw t1, 4i(s5)
for _name, _w in (("w", True), ("d", False)):
    _funct3 = 2 if _w else 3
    WORDS[f"site_lr_{_name}"] = amo(2, 1, 0, _funct3, 5, 9, 0)  # lr.{w,d}.aq t0, (s1)
    WORDS[f"site_sc_{_name}"] = amo(
        3, 0, 1, _funct3, 7, 9, 6
    )  # sc.{w,d}.rl t2, t1, (s1)
WORDS.update(
    site_stimecmp=0x14D01073,  # csrw stimecmp, zero
    site_stopei=itype(0x73, 2, 6, 0, 0x15C),  # csrr t1, stopei
    site_sret=0x10200073,
    site_cs_ret=0x00008067,
    u_done=0x73,
)
for _k in range(MARKERS):
    for _pre in "su":
        WORDS[f"site_c{_pre}{_k}"] = itype(0x13, 0, 31, 31, 1)  # addi t6, t6, 1


def audit(image: Image) -> None:
    """Bind the linked probe words."""
    sites(image, WORDS)
    assert image.pc["site_cu_done"] == image.pc["site_cu7"] + 4
    assert image.pc["site_cs_ret"] == image.pc["site_cs7"] + 4
    assert not image.pc["vtab"] & 63


def u64s(b: bytes) -> tuple[int, ...]:
    """Little-endian doublewords."""
    return struct.unpack(f"<{len(b) // 8}Q", b)


def handoff_shape(g: int, p: int) -> tuple[int, int, bool]:
    """Return the status lane offset, the engine mode and whether the poll is relaxed."""
    if g == 500:
        return 4 * p, MODE_STATUS, False
    return 4 * (p & 1), MODE_BURST if p < 2 else MODE_STATUS, p >= 2


def handoff_words(g: int, p: int) -> list[int]:
    """Every case word of a DMA to CPU handoff."""
    lane, mode, relaxed = handoff_shape(g, p)
    old = OLD_FLAG & 0xFFFFFFFF if not lane else OLD_FLAG >> 32
    old = old | 0xFFFFFFFF00000000 if old & 0x80000000 else old
    init = NEW_FLAG[lane // 4]
    final = init | (STATUS << (32 * (lane // 4)))
    q = [POISON] * CASE
    q[0:2] = [old, old]
    q[2:4] = [OLD_FLAG, init]
    q[4] = STATUS_SX
    q[5] = 2
    q[6:8] = [OLD_FLAG, final]
    q[8:24] = [PATTERN + i for i in range(16)]
    q[24:29] = [DIRTY, POISON, POISON, final, OLD_FLAG]
    q[29:35] = [final, OLD_FLAG, DIRTY, POISON, (PATTERN + 1) << 32 | PATTERN, POISON]
    return q


def lrsc_words(g: int, p: int) -> list[int]:
    """Return the LR value, the SC data and result, and the final memory image of the repaired page."""
    q = [POISON] * CASE
    if p:
        q[0:4] = [0x8000000000000007, 0x8000000000000008, 0, 0x8000000000000008]
    else:
        q[0:4] = [0xFFFFFFFF80000007, 0xFFFFFFFF80000008, 0, (GUARD << 32) | 0x80000008]
    q[4:7] = [LAST, POISON, leaf(LRN)]
    return q


def round_take(k: int, user: bool, direct: bool) -> list[int]:
    """Return the twelve words of interrupt k: SEI, STI, LCOFI."""
    status = 0x20 if user else 0x120
    pend = (MIP_ALL, 0x2020, 0x2000)[k]
    after = (0x2020, 0x2000, 0)[k]
    q = [POISON] * 12
    q[0:6] = [(SEI, STI, LCOFI)[k], 0, 0, status, pend, 8]
    if k == 0:
        claim = 0x30001 if direct else CLAIM
        q[6:12] = [claim, 10, STATUS, PATTERN, after, 0]
    elif k == 1:
        q[10:12] = [after, (1 << 64) - 1]
    else:
        q[10:12] = [after, 8]
    return q


def round_words(g: int, p: int) -> list[int]:
    """Probe record, the three interrupt records and the machine-mode views."""
    direct = g == 531
    q = [POISON] * CASE
    q[0:6] = [MIP_ALL, 8, 0 if direct else CLAIM, 0, 0, MIP_ALL]
    for k in range(3):
        q[16 + 12 * k : 28 + 12 * k] = round_take(
            k, g == 503 or (g == 530 and p == 2), direct
        )
    final = NEW_FLAG[0] | STATUS
    q[6:10] = [
        final,
        (PATTERN + 1) << 32 | PATTERN,
        (PATTERN + 15) << 32 | PATTERN + 14,
        0,
    ]
    return q


def expected_words(g: int, p: int) -> list[int]:
    """Return the independent model of every case word."""
    if g in (500, 510):
        return handoff_words(g, p)
    if g in (501, 520, 521):
        return lrsc_words(g, p)
    return round_words(g, p)


def masked(g: int, words: list[int]) -> list[int]:
    """Replace the words whose value is a position, which the order checks bind instead."""
    out = list(words)
    if g in (502, 503, 530, 531):
        for k in range(3):
            out[16 + 12 * k + 1] = 0
    return out


EXPECTED = {
    f"{r.case}/{r.phase}": pack(*masked(r.case, expected_words(r.case, r.phase)))
    for r in LAYOUT
}


def project(t: Trial) -> bytes:
    """Every case word is portable once the marker positions are masked."""
    return pack(*masked(t.row.case, list(t.words[20:])))


async def watch(m) -> None:  # type: ignore[no-untyped-def]
    """Sample accepted coherent requests with their write data before SoC flops update."""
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
            write = bool(engine.o_dma_req_write.value)
            m.soc.append(
                (*stamp, "W" if write else "R", int(engine.o_dma_req_addr.value), 0)
            )
            if write:
                m.soc.append(
                    (
                        *stamp,
                        "D",
                        int(engine.o_dma_req_wstrb.value),
                        int(engine.o_dma_req_wdata.value),
                    )
                )
        if axi.i_dma_axi_bvalid.value and axi.o_dma_axi_bready.value:
            m.soc.append((*stamp, "B", None, int(axi.i_dma_axi_bresp.value)))
        if ctrl != previous:
            m.soc.append((*stamp, "ctrl", ctrl, int(engine.lines_q.value)))
            previous = ctrl


def fill_bytes(t: Trial, status_pa: int, mode: int) -> int:
    """Check the engine's fill, the single status word after it, and return the status write time."""
    events = t.soc
    equal(
        t.key + " DMA setup",
        [(x[3], x[4]) for x in events if x[2] == "reg"],
        [
            (8, 0),
            (12, PAY + FILL),
            (16, 64),
            (20, mode),
            (24, PATTERN),
            (28, status_pa),
            (32, STATUS),
            (0, 1),
            (4, 1),
        ],
    )
    writes = [x for x in events if x[2] == "W"]
    datas = [x for x in events if x[2] == "D"]
    assert len(writes) == len(datas) and all(
        a[0] == b[0] for a, b in zip(writes, datas)
    ), t.key + " write data pairing"
    assert not [x for x in events if x[2] == "R"], t.key + " DMA read in a fill"
    sector = status_pa & ~31
    lane = (status_pa >> 2) & 7
    status = [(w, d) for w, d in zip(writes, datas) if w[3] == sector]
    assert len(status) == 1, t.key + " status writes"
    (sw, sd) = status[0]
    equal(t.key + " status strobe", sd[3], 0xF << (4 * lane))
    equal(t.key + " status word", (sd[4] >> (32 * lane)) & 0xFFFFFFFF, STATUS)
    bytes_written: dict[int, int] = {}
    for w, d in zip(writes, datas):
        if w[3] == sector:
            continue
        for i in range(32):
            if (d[3] >> i) & 1:
                assert w[3] + i not in bytes_written, t.key + " byte written twice"
                bytes_written[w[3] + i] = (d[4] >> (8 * i)) & 0xFF
    want = {
        PAY + FILL + 4 * i + j: ((PATTERN + i) >> (8 * j)) & 0xFF
        for i in range(16)
        for j in range(4)
    }
    assert bytes_written == want, t.key + " fill bytes"
    moves = [x for x in events if x[2] in ("W", "B")]
    before = [x for x in moves if x[0] < sw[0]]
    equal(
        t.key + " responses before status",
        sum(x[2] == "B" for x in before),
        sum(x[2] == "W" for x in before),
    )
    assert all(x[4] == 0 for x in moves), t.key + " DMA response"
    assert moves[-1][2] == "B" and moves[-2] == sw, t.key + " status is last"
    assert all(a[0] < b[0] for a, b in zip(moves, moves[1:])), t.key + " DMA order"
    return sw[1]


def control(t: Trial, states: list[int]) -> list:
    """Return the control-register events and require the exact state sequence."""
    ctrl = [x for x in t.soc if x[2] == "ctrl"]
    equal(t.key + " DMA status", [x[3] for x in ctrl], states)
    return ctrl


def at(t: Trial, label: str) -> list:
    """Every retirement of one supervisor label."""
    pc = t.addr("S:" + label)
    return [e for e in t.events if e.cause is None and e.pc == pc]


def check_handoff(t: Trial) -> None:
    """Check that the flag observed through the new alias orders the payload loads after the fill."""
    g, p = t.row.case, t.row.phase
    lane, mode, relaxed = handoff_shape(g, p)
    name = "handoff_rx" if relaxed else "handoff"
    q = handoff_words(g, p)
    polls = at(t, f"site_poll_{name}")
    assert polls, t.key + " no poll retired"
    equal(
        t.key + " poll values",
        [e.value for e in polls],
        [0] * (len(polls) - 1) + [STATUS_SX],
    )
    ctrls = at(t, f"site_ctrl_{name}")
    assert ctrls, t.key + " no control read retired"
    t.chain(
        *(
            f"S:site_{s}_{name}"
            for s in ("warma", "warmb", "warmp0", "warmp1", "pte", "sfence")
        ),
        f"S:site_dirty_{name}",
        f"S:site_gold_{name}",
        f"S:site_gnew_{name}",
        f"S:site_start_{name}",
        *[f"S:site_poll_{name}"] * len(polls),
        *([f"S:site_rfence_{name}"] if relaxed else []),
        f"S:site_check_{name}",
        *(f"S:site_pl{i}_{name}" for i in range(16)),
        *[f"S:site_ctrl_{name}"] * len(ctrls),
        f"S:site_ack_{name}",
        f"S:site_rb_old_{name}",
        f"S:site_rb_new_{name}",
        f"S:site_rb_nb_{name}",
    )
    equal(t.key + " alias A old", t.values(f"S:site_warma_{name}"), [q[0]])
    equal(t.key + " alias B old", t.values(f"S:site_warmb_{name}"), [q[1]])
    for i in range(16):
        equal(t.key + " payload", t.values(f"S:site_pl{i}_{name}"), [PATTERN + i])
    equal(t.key + " old after", t.values(f"S:site_rb_old_{name}"), [q[6]])
    equal(t.key + " new after", t.values(f"S:site_rb_new_{name}"), [q[7]])
    equal(t.key + " neighbour", t.values(f"S:site_rb_nb_{name}"), [q[24]])
    equal(t.key + " final control", ctrls[-1].value & 3, 2)
    status_pa = FLGN + FLAG + lane
    written = fill_bytes(t, status_pa, mode)
    control(t, [1, 2, 0])
    # The flag cannot be observed before the engine accepted the status write, and the payload
    # loads follow the observation: the first nonzero poll and every load come after it.
    seen = polls[-1]
    assert written < seen.time, t.key + " flag observed before the status write"
    assert all(e.time > seen.time for e in at(t, f"site_pl0_{name}")), (
        t.key + " payload early"
    )
    ack = [x for x in t.soc if x[2] == "reg" and x[3] == 4][0]
    done = [x for x in t.soc if x[2] == "ctrl" and x[3] == 2][0]
    assert done[1] < ack[1], t.key + " acknowledge before done"
    t.ledger([(3, "S:s_done", t.pc["s_done"])], supervisor=True)


def check_lrsc(t: Trial) -> None:
    """Check that the first LR faults and never retires; the restarted LR and SC retire once each."""
    g, p = t.row.case, t.row.phase
    name = "d" if p else "w"
    q = lrsc_words(g, p)
    t.chain(f"S:site_lr_{name}", f"S:site_sc_{name}")
    equal(t.key + " LR", t.values(f"S:site_lr_{name}"), [q[0]])
    equal(t.key + " SC", t.values(f"S:site_sc_{name}"), [q[2]])
    path: list[tuple[int, str | int, int | None]] = [
        (13, f"S:site_lr_{name}", va(6) + LRPOS)
    ]
    if g == 520:
        path.append((STI, f"S:site_lr_{name}", 0))
    path.append((3, "S:s_done", t.pc["s_done"]))
    t.ledger(path, supervisor=True)
    fault = t.traps[0]
    assert all(e.cycle > fault.cycle for e in at(t, f"site_lr_{name}")), (
        t.key + " LR retired before the repair"
    )
    if g == 520:
        assert t.traps[1].cycle > fault.cycle, t.key + " timer before the fault"
    assert not t.soc, t.key + " stray DMA"


def round_path(t: Trial, user: bool) -> list[tuple[int, str | int, int | None]]:
    """Build the take path from the observed marker positions, requiring monotone markers."""
    pre = "" if user else "S:"
    kind = "u" if user else "s"
    base = t.addr(f"{pre}site_c{kind}0")
    assert t.addr(f"{pre}site_c{kind}7") == base + 4 * 7, t.key + " markers"
    assert len(t.traps) >= 3, t.key + " take count"
    taken = t.traps[:3]
    positions = [(e.pc - base) // 4 for e in taken]
    assert all(
        (e.pc - base) % 4 == 0 and 0 <= (e.pc - base) // 4 < MARKERS for e in taken
    ), t.key + " take outside the continuation"
    assert positions == sorted(positions), t.key + " markers not monotone"
    path: list[tuple[int, str | int, int | None]] = [
        (cause, e.pc, 0) for cause, e in zip((SEI, STI, LCOFI), taken)
    ]
    path.append((8, "u_done", 0) if user else (3, "S:s_done", t.pc["s_done"]))
    return path


def check_round(t: Trial) -> None:
    """All three sources pending with SIE clear, then taken in priority order at the SRET."""
    g, p = t.row.case, t.row.phase
    user = g == 503 or (g == 530 and p == 2)
    words = t.words[20:]
    for k in range(3):
        assert words[16 + 12 * k + 1] != POISON, t.key + " take record missing"
    wraps = at(t, "site_wrap")
    equal(t.key + " counted body", [e.value for e in wraps], list(range(9, -1, -1)))
    polls = at(t, "site_rpoll")
    assert polls, t.key + " no poll retired"
    t.chain(
        *["S:site_wrap", "S:site_wrap_b"] * 10,
        "S:site_rstart",
        # The late-timer trial leaves the first compare write out and arms the timer after its delay.
        *([] if (g, p) == (530, 1) else ["S:site_stimecmp"]),
        *["S:site_rpoll"] * len(polls),
        "S:site_stopei",
    )
    # A retired CSR read carries no value in the trace; the probe's stored words hold what it read.
    # The core does not report an SRET among the retired instructions. Every take is at a
    # continuation marker, which only the SRET reaches, so no take may precede the last probe
    # instruction that runs before it.
    last = at(t, "site_stopei")
    equal(t.key + " one stopei read", len(last), 1)
    assert len(t.traps) >= 3, t.key + " take count"
    assert t.traps[0].cycle > last[0].cycle, t.key + " delivery before the SRET"
    equal(t.key + " pending", words[0] & MIP_ALL, MIP_ALL)
    path = round_path(t, user)
    pre = "" if user else "S:"
    kind = "u" if user else "s"
    for k in range(MARKERS):
        equal(
            t.key + " marker",
            t.values(f"{pre}site_c{kind}{k}"),
            [k + 1],
        )
    t.ledger(path, supervisor=not user)
    for k in range(3):
        equal(f"{t.key} saved PC {k}", words[16 + 12 * k + 1], t.traps[k].pc)
    assert [e.cycle for e in t.traps[:3]] == sorted(e.cycle for e in t.traps[:3])
    mode = MODE_IRQ
    written = fill_bytes(t, FLGN + FLAG, mode)
    ctrl = control(t, [1, 10, 0])
    ack = [x for x in t.soc if x[2] == "reg" and x[3] == 4][0]
    first, second = t.traps[0], t.traps[1]
    assert written < ctrl[1][1] < first.time, (
        t.key + " interrupt before the engine finished"
    )
    assert first.time < ack[1] < second.time, (
        t.key + " acknowledge outside the SEI handler"
    )


def check(t: Trial) -> None:
    """Compare every word and the ordered evidence of one case."""
    g = t.row.case
    exp = masked(g, expected_words(g, t.row.phase))
    equal(t.key + " result", masked(g, list(t.words[20:])), exp)
    if g in (500, 510):
        check_handoff(t)
    elif g in (501, 520, 521):
        check_lrsc(t)
    else:
        check_round(t)


def challenge(t: Trial) -> None:
    """Corrupt live words and remove or alter ordered witnesses."""
    module = sys.modules[__name__]
    g = t.row.case
    reject(module, t, flip(t, 160 + 8 * 4))
    reject(module, t, flip(t, 160 + 8 * 0))
    if g in (500, 510):
        name = "handoff_rx" if handoff_shape(g, t.row.phase)[2] else "handoff"
        reject(module, t, flip(t, 160 + 8 * 9))
        reject(module, t, flip(t, 160 + 8 * 24))
        reject(module, t, replace(t, soc=[]))
        last = max(i for i, x in enumerate(t.soc) if x[2] == "B")
        reject(module, t, replace(t, soc=t.soc[:last] + t.soc[last + 1 :]))
        poll = t.addr(f"S:site_poll_{name}")
        reject(
            module,
            t,
            replace(t, events=[e for e in t.events if e.pc != poll or e.cause]),
        )
    if g in (501, 520, 521):
        reject(module, t, flip(t, 160 + 8 * 1))
        reject(module, t, flip(t, 160 + 8 * 3))
    if g in (502, 503, 530, 531):
        reject(module, t, flip(t, 160 + 8 * 16))
        reject(module, t, flip(t, 160 + 8 * (16 + 12 + 6)))
        for k in range(3):
            reject(module, t, flip(t, 160 + 8 * (16 + 12 * k + 1)), f"saved PC {k}")


def takes(trials: list[Trial]) -> int:
    """Raw takes: the probe's own entries, the interrupts, and the harness' return to M."""
    total = 0
    for t in trials:
        g = t.row.case
        total += {
            500: 2,
            510: 2,
            501: 3,
            521: 3,
            520: 4,
            502: 5,
            503: 5,
            530: 5,
            531: 5,
        }[g]
    return total
