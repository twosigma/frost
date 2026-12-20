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

"""Race plain cached stores that update or allocate L0 dwords with DMA writes.

A committed plain store to cached DDR passes its byte strobes to the load
queue's L0 when it reaches the router port (tomasulo_wrapper
ENABLE_L0_CACHED_STORE_UPDATE): it updates a matching dword, or allocates a
full one, instead of clearing it. The sweep below starts a coherent DMA write
to the store's 32-byte sector at a range of cycle offsets from the store's
retirement (every offset in the CLI-only l0_cached_store_race entry), so the
write lands before the write-buffer drain, on the drain and its deferred L0
write, while the L1D store record waits for ownership, and after
installation. The queued variants put two older stores to cold lines ahead
of it, which hold both of the write buffer's drain slots until one
installs, so that its drain waits on the L1D while the DMA write arrives.
A write under a cut hold must pass no strobes. The hart spins on a device
flag that the bench sets once the DMA write has completed, loading the
stored dword and a neighbour on every pass. Each load must return, per
byte, its own store's value, and for the other bytes the old or the DMA
value with no return to old once new has been seen. Every load after the
flag (and a fence) must equal the sector as a coherent DMA read returns it
at the end. The controls check the same bytes overwritten by DMA after the
store installs or after cbo.clean or cbo.flush, cbo.zero, an AMO and an SC,
which still clears its dword.
"""

import os
from collections import Counter
from collections.abc import Callable
from typing import Any

import cocotb

from testrig import atomics, cmo

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_rva23_memory import BOOT, Machine

SECTOR = 0x8200_0040
COLD = SECTOR + 0x1000
FLAG = 0x4000_0100
READY = 0x4000_0108
FENCE_RW = 0x0330000F
FENCE_IORW = 0x0FF0000F
OLD = bytes(range(0x10, 0x30))
DMA = bytes(range(0xA0, 0xC0))
VALUE = 0x8877665544332211

# name: (dwords loaded before the store, store offset, store size log2,
# two older stores to cold lines queued ahead of it)
VARIANTS: dict[str, tuple[tuple[int, ...], int, int, bool]] = {
    # A byte store into a dword the L0 holds: an update.
    "partial_hit": ((0, 1, 2, 3), 2, 0, False),
    # A halfword store into a dword the L0 does not hold: no allocation.
    "partial_miss": ((0, 1, 3), 20, 1, False),
    # A full dword store into a dword the L0 does not hold: an allocation.
    "full_alloc": ((0,), 8, 3, False),
    # A full dword store into a dword the L0 holds.
    "full_hit": ((0, 1, 2, 3), 24, 3, False),
    # The update and the allocation drained behind a cold-line store.
    "partial_hit_queued": ((0, 1, 2, 3), 2, 0, True),
    "full_alloc_queued": ((0,), 8, 3, True),
}
# DMA start delays after the store retires. FROST_L0_STORE_RACE_FULL=1
# (l0_cached_store_race) runs each with and without the DMA strobe covering
# the store's bytes; the unit regression runs every fourth delay, alternating.
SWEEP: dict[str, range] = {
    "partial_hit": range(36),
    "partial_miss": range(0, 36, 3),
    "full_alloc": range(0, 36, 3),
    "full_hit": range(0, 36, 3),
    "partial_hit_queued": range(48),
    "full_alloc_queued": range(0, 48, 2),
}
FULL = os.environ.get("FROST_L0_STORE_RACE_FULL") == "1"


def schedule(variant: str) -> list[tuple[bool, int]]:
    """(DMA strobe covers the store's bytes, DMA delay) for each trial."""
    if FULL:
        return [(overlap, d) for overlap in (False, True) for d in SWEEP[variant]]
    return [(n % 2 == 1, d) for n, d in enumerate(SWEEP[variant][::4])]


def store_bytes(offset: int, size: int) -> dict[int, int]:
    """Sector byte index to the byte the store writes there."""
    return {offset + n: (VALUE >> (8 * n)) & 0xFF for n in range(1 << size)}


def dword(data: bytes | bytearray, index: int) -> int:
    """Little-endian dword of a sector image."""
    return int.from_bytes(data[8 * index : 8 * index + 8], "little")


class Race(Machine):
    """Count the L0 events that the race is meant to reach."""

    def __init__(self, dut: Any, sector: int = SECTOR) -> None:
        """Watch the wrapper's L0 store port, the cut hold and the L1D record."""
        super().__init__(dut)
        self.sector = sector
        self.wrapper = self.cpu.u_tomasulo
        self.l0 = self.lq.u_l0_cache
        self.events: Counter[str] = Counter()
        self.fresh: set[int] = set()
        self.extra: Callable[[], None] | None = None
        self.watch = self.sample

    def in_sector(self, addr: int) -> bool:
        """Address within the raced sector."""
        return addr & ~31 == self.sector

    def sample(self) -> None:
        """Record store updates, gated launches, cuts and store-served L0 hits."""
        w, l0, lq, hart = self.wrapper, self.l0, self.lq, self.dut.hart
        port = int(l0.i_invalidate_addr.value)
        if int(w.l0_inv_valid.value) and self.in_sector(port):
            dw = port & ~7
            strb = int(l0.i_store_strb.value)
            sc = int(w.o_coherent_write_sc.value)
            zero = int(w.o_coherent_write_zero.value)
            cut = int(w.i_coherent_cut_hold.value)
            # SC, cbo.zero and any write under a cut hold clear the dword.
            assert not strb or not (sc or zero or cut), (hex(port), sc, zero, cut)
            if sc:
                self.events["sc_launch"] += 1
            if int(w.l0_inv_block.value):
                self.fresh -= {a for a in self.fresh if a & ~63 == port & ~63}
            elif strb:
                self.events["store_update_launch"] += 1
                self.fresh.add(dw)
            else:
                self.fresh.discard(dw)
                if int(w.o_sq_mem_write_is_cached.value) and cut and not sc:
                    self.events["cut_hold_gated_launch"] += 1
        if int(l0.i_invalidate2_valid.value):
            self.fresh.discard(int(l0.i_invalidate2_addr.value) & ~7)
        if int(lq.cache_fill_valid.value):
            self.fresh.discard(int(l0.i_fill_addr.value) & ~7)
        if int(l0.i_invalidate_line_valid.value) and self.in_sector(
            int(l0.i_invalidate_line_addr.value)
        ):
            self.events["line_invalidate"] += 1
            self.fresh.clear()
        if int(hart.coherent_cut_hold.value) and int(hart.coherent_store_pending.value):
            self.events["cut_during_store_record"] += 1
        if int(lq.o_l0_hit.value):
            addr = int(l0.i_lookup_addr.value) & ~7
            if addr in self.fresh:
                # Served by a store's own update, before any refill.
                self.events["store_served_l0_hit"] += 1
        if self.extra:
            self.extra()


def enabled(dut: Any) -> bool:
    """Whether the build passes plain cached store strobes to the L0."""
    wrapper = dut.hart.cpu_inst.u_tomasulo
    return bool(int(wrapper.ENABLE_L0_CACHED_STORE_UPDATE.value))


def program(variant: str) -> tuple[list[int], dict[str, int]]:
    """Warm, store, spin on the flag with two racing loads, then reload."""
    warm, offset, size, queued = VARIANTS[variant]
    other = 0 if offset // 8 != 0 else 3
    body = literal(10, SECTOR) + literal(11, FLAG) + literal(5, VALUE)
    body += literal(15, COLD)
    pcs = {"warm": BOOT + 4 * len(body)}
    body += [load(20 + d, 10, 8 * d, 3) for d in warm] + [FENCE_RW]
    if queued:
        body += [store(5, 15, 0, 3), store(5, 15, 0x100, 3)]
    pcs["store"] = BOOT + 4 * len(body)
    body.append(store(5, 10, offset, size))
    pcs["spin"] = BOOT + 4 * len(body)
    body += [
        load(12, 10, offset & ~7, 3),
        load(13, 10, 8 * other, 3),
        load(14, 11, 0, 2),
        atomics.branch("beq", 14, 0, -12).word,
        FENCE_IORW,
    ]
    pcs["after"] = BOOT + 4 * len(body)
    body += [load(24 + d, 10, 8 * d, 3) for d in range(4)] + [FENCE_RW]
    body += [load(24 + d, 10, 8 * d, 3) for d in range(4)]
    return body, pcs


def check_racing(
    values: list[int], index: int, mine: dict[int, int], overlap: bool
) -> None:
    """Per load: own-store bytes, then the rest, each old then new for good.

    Without a shared byte the store's bytes always read back. With one, the
    DMA write may follow the store in the home, so they may change to the
    DMA's bytes once, and never back.
    """
    phase = {"own": False, "rest": False}
    for value in values:
        raw = value.to_bytes(8, "little")
        for group in ("own", "rest"):
            lanes = [n for n in range(8) if (8 * index + n in mine) == (group == "own")]
            if not lanes:
                continue
            first = [
                mine[8 * index + n] if group == "own" else OLD[8 * index + n]
                for n in lanes
            ]
            new = [DMA[8 * index + n] for n in lanes]
            got = [raw[n] for n in lanes]
            assert got in (first, new), ("mixed dword", hex(value), index, group)
            if got == new and got != first:
                assert group == "rest" or overlap, ("store bytes lost", hex(value))
                phase[group] = True
            elif phase[group] and got != new:
                raise AssertionError(("old after new", hex(value), index, group))


async def trial(
    dut: Any, variant: str, overlap: bool, delay: int
) -> tuple[Counter[str], bytes]:
    """One DMA write started delay cycles after the store retires."""
    warm, offset, size, _ = VARIANTS[variant]
    mine = store_bytes(offset, size)
    body, pcs = program(variant)
    spin, after = pcs["spin"], pcs["after"]
    s = Race(dut)
    s.seed(SECTOR - 32, OLD + OLD + OLD)
    s.memory.update({FLAG + n: 0 for n in range(4)})
    await s.start(body)
    await s.wait_for(lambda: bool(s.retired[pcs["store"]]))
    for _ in range(delay):
        await s.step()
    strobe = (1 << 32) - 1
    if not overlap:
        for byte in mine:
            strobe &= ~(1 << byte)
    await s.dma(SECTOR, int.from_bytes(DMA, "little"), strobe=strobe)
    s.memory[FLAG] = 1
    await s.finish(8000)
    s.watch = None
    final = await s.readback(SECTOR, 32)
    # The DMA write and the store meet in the home in either order when they
    # share bytes; otherwise the result is fixed.
    dma_last = bytearray(DMA[i] if strobe >> i & 1 else OLD[i] for i in range(32))
    store_last = bytearray(dma_last)
    for byte, value in mine.items():
        store_last[byte] = value
    if overlap:
        assert final in (bytes(dma_last), bytes(store_last)), final.hex()
    else:
        assert final == bytes(store_last), final.hex()
    for d in range(4):
        loads = [value for _, _, value in s.retired[after + 4 * d]]
        loads += [value for _, _, value in s.retired[after + 4 * (d + 5)]]
        assert loads == [dword(final, d)] * 2, (variant, d, [hex(v) for v in loads])
    racing = [value for _, _, value in s.retired[spin]]
    neighbour = [value for _, _, value in s.retired[spin + 4]]
    assert racing and neighbour
    check_racing(racing, offset // 8, mine, overlap)
    check_racing(neighbour, 0 if offset // 8 != 0 else 3, {}, False)
    for n, d in enumerate(warm):
        assert s.result(pcs["warm"] + 4 * n, 20 + d) == dword(OLD, d)
    return s.events, final


@cocotb.test()
async def cached_store_dma_sweep(dut: Any) -> None:
    """Sweep a same-sector DMA write across each store's drain and install."""
    total: Counter[str] = Counter()
    for variant in SWEEP:
        per: Counter[str] = Counter()
        for overlap, delay in schedule(variant):
            events, _ = await trial(dut, variant, overlap, delay)
            per.update(events)
        dut._log.info("%s: %s", variant, dict(per))
        total.update(per)
    dut._log.info("all (full sweep %s): %s", FULL, dict(total))
    assert total["line_invalidate"] and total["cut_during_store_record"]
    if enabled(dut):
        assert total["store_update_launch"] and total["store_served_l0_hit"]
    else:
        assert not total["store_update_launch"] and not total["store_served_l0_hit"]


async def ordered(
    dut: Any, body: list[int], expect: list[tuple[int, int]], dma: bool = True
) -> Race:
    """Run straight-line code; optionally write DMA between READY and FLAG."""
    s = Race(dut)
    s.seed(SECTOR - 32, OLD + OLD + OLD)
    s.memory.update({FLAG + n: 0 for n in range(4)})
    await s.start(body)
    if dma:
        await s.wait_for(lambda: any(addr == READY for _, addr, _ in s.effects), 6000)
        await s.dma(SECTOR, int.from_bytes(DMA, "little"), strobe=(1 << 32) - 1)
        s.memory[FLAG] = 1
    await s.finish(8000)
    s.watch = None
    for pc, value in expect:
        got = [v for _, _, v in s.retired[pc]]
        assert got == [value], (hex(pc), [hex(v) for v in got], hex(value))
    return s


def flag_wait() -> list[int]:
    """Order earlier accesses, announce READY, spin until FLAG, order loads."""
    return [
        FENCE_IORW,
        store(0, 11, 8, 3),
        load(14, 11, 0, 2),
        atomics.branch("beq", 14, 0, -4).word,
        FENCE_IORW,
    ]


@cocotb.test()
async def cached_store_controls(dut: Any) -> None:
    """Store-updated L0 dwords lose to DMA, CMOs, an AMO; an SC clears."""
    head = literal(10, SECTOR) + literal(11, FLAG) + literal(5, VALUE)
    warm = [load(20 + d, 10, 8 * d, 3) for d in range(4)] + [FENCE_RW]

    # A full store allocates and a byte store updates; both install before the
    # DMA write of the whole sector, so the reloads must miss the L0.
    body = head + [load(20, 10, 0, 3), FENCE_RW]
    body += [store(5, 10, 8, 3), store(5, 10, 2, 0), FENCE_RW]
    hit = BOOT + 4 * len(body)
    body += [load(21, 10, 8, 3), load(22, 10, 0, 3)] + flag_wait()
    after = BOOT + 4 * len(body)
    body += [load(23, 10, 8, 3), load(24, 10, 0, 3)]
    first = bytearray(OLD)
    first[8:16] = VALUE.to_bytes(8, "little")
    first[2] = VALUE & 0xFF
    s = await ordered(
        dut,
        body,
        [
            (hit, dword(first, 1)),
            (hit + 4, dword(first, 0)),
            (after, dword(DMA, 1)),
            (after + 4, dword(DMA, 0)),
        ],
    )
    dut._log.info("store then DMA: %s", dict(s.events))
    assert s.events["line_invalidate"]
    if enabled(dut):
        assert s.events["store_served_l0_hit"] >= 2

    # cbo.zero clears the block's L0 dwords after a plain store updated one.
    body = head + [*warm, store(5, 10, 8, 3)]
    body += [cmo.cbo("cbo.zero", 10).word, FENCE_RW]
    after = BOOT + 4 * len(body)
    body += [load(23, 10, 8 * d, 3) for d in range(4)]
    s = await ordered(dut, body, [(after + 4 * d, 0) for d in range(4)], dma=False)
    dut._log.info("store then cbo.zero: %s", dict(s.events))

    # An AMO reads the dword a plain store updated and writes it through its
    # own port; the reload sees the AMO's result.
    body = head + [*warm, store(5, 10, 16, 3), addi(6, 0, 1), addi(16, 10, 16)]
    amo = BOOT + 4 * len(body)
    body += [atomics.amo("amoadd", 15, 6, 16, 8).word, FENCE_RW]
    after = BOOT + 4 * len(body)
    body += [load(23, 10, 16, 3)]
    s = await ordered(
        dut,
        body,
        [(amo, VALUE), (after, (VALUE + 1) & ((1 << 64) - 1))],
        dma=False,
    )
    dut._log.info("store then AMO: %s", dict(s.events))

    # An SC passes no strobes: it clears the warm dword it writes.
    body = head + [*warm, addi(16, 10, 16), atomics.lr(7, 16, 8).word]
    sc = BOOT + 4 * len(body)
    body += [atomics.sc(8, 5, 16, 8).word, FENCE_RW]
    after = BOOT + 4 * len(body)
    body += [load(23, 10, 16, 3)]
    s = await ordered(dut, body, [(sc, 0), (after, VALUE)], dma=False)
    dut._log.info("SC: %s", dict(s.events))
    assert s.events["sc_launch"]

    # cbo.clean keeps the line and cbo.flush gives it up. Either way the
    # dwords the stores wrote into the L0 must not outlive a later DMA write,
    # with no load in between to refill the line.
    for name in ("cbo.clean", "cbo.flush"):
        for gap in (0, 3):
            body = head + [*warm, store(5, 10, 8, 3), store(5, 10, 2, 0)]
            body += [addi(0, 0, 0)] * gap + [cmo.cbo(name, 10).word] + flag_wait()
            after = BOOT + 4 * len(body)
            body += [load(23, 10, 8 * d, 3) for d in range(4)]
            s = await ordered(
                dut, body, [(after + 4 * d, dword(DMA, d)) for d in range(4)]
            )
            dut._log.info("store then %s, gap %d: %s", name, gap, dict(s.events))
            if enabled(dut):
                assert s.events["store_update_launch"]
