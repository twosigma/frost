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

"""Physical-aperture edges for code publication, block ownership and a doorbell.

Run ./scripts/frost.py cocotb rva23_parcel_edges. One test covers three
properties at the first and last bytes of coherent DDR on cpu_top with the
integration bench's sparse AXI memory.

* A 16-bit (C.J) or 32-bit (JAL) parcel is replaced by one aligned coherent
  write while the hart refills the sector that holds it. The fetch may see the
  complete old or the complete new parcel and must run the matching landing
  pad. A hybrid parcel, a stale parcel after FENCE.I, a wrapped strobe or a
  guard parcel that changes is a failure. Races where the writer missed the
  fetch window are binned and reported separately. Every transaction must lie
  in the aperture or the device window and, except for a read of the line an
  earlier site called, in the site's neighbourhood, the boot page or the
  devices, so a wrapped address fails. Reset leaves the indirect-target
  predictor tables alone, so a site can still fetch a stale target before the
  real one resolves; those reads are counted and reported as stale_reads.
* CBO.INVAL, CLEAN, FLUSH and ZERO at byte offsets 0, 31, 32 and 63 of a
  64-byte block, with only the guard blocks that lie inside the aperture.
* A coherent RAM peer reading a flag then a payload, or publishing a payload
  then a flag, against the hart in both directions.

The default selection covers four pages and four blocks. With the internal
tag table, FROST_RVA23_EDGES_FULL=1 covers 26 pages and 32 blocks (676 parcel
races and 512 block operations). Without that table it covers 38 pages and
50 blocks (988 parcel races and 800 block operations). The log ends with
the exact counts executed.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Sequence
from typing import Any

import cocotb

from testrig import atomics, cmo

from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.integration import rva23_events as ev
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_rva23_memory import DONE, FENCE, Machine

BOOT = 0x8123_4000
SOURCE = 0x8200_1000
FENCE_WW = 0x0110000F
FENCE_RR = 0x0220000F
MASK64 = (1 << 64) - 1


class Edge(Machine):
    """The cached-DDR machine with its sparse boot away from every probed page."""

    def __init__(self, dut: Any) -> None:
        """Relocate the boot image so no probed page overlaps it."""
        super().__init__(dut)
        self.boot = BOOT

    async def finish(self, limit: int = 12000) -> None:
        """Check the ordered completion marker and the relocated boot fill."""
        assert await self.until_write(DONE, limit) == 0
        assert any(
            kind == "read" and pa == BOOT and size == 6 and cache == 15
            for _, kind, pa, size, cache, _ in self.transactions
        ), "boot line was not fetched through the cached path"


class Failures:
    """Collect every failed case so one run reports all of them."""

    def __init__(self) -> None:
        """Start empty."""
        self.items: list[tuple[str, str]] = []

    async def attempt(self, key: str, case: Awaitable[Any]) -> Any:
        """Run one case, recording an assertion instead of ending the sweep."""
        try:
            return await case
        except AssertionError as error:
            self.items.append((key, str(error).splitlines()[0][:400]))
            return None


# ------------------------------------------------------------ parcel publication


def site_body(site: ev.Site, count: int) -> list[int]:
    """Warm call, then count rounds of FENCE.I, raced call, device read, FENCE.I, call."""
    call = atomics.jalr(1, 4, 0).word
    body = literal(4, site.pc) + [0x40000937, call]  # x4 = site, x18 = device window
    for _ in range(count):
        body += [
            atomics.FENCE_I.word,
            call,
            load(17, 18, 0, 3),
            atomics.FENCE_I.word,
            call,
        ]
    return body


async def publish_site(
    dut: Any,
    site: ev.Site,
    index: int,
    bins: ev.RaceBins,
    groups: dict[Any, ev.RaceBins],
    history: Sequence[ev.Site],
) -> int:
    """Replace one parcel in both directions against the refill that fetches it."""
    ev.check_images(site)
    plan = ev.rounds(index)
    key = f"{site.pc:#x}/{site.width}"
    s = Edge(dut)
    s.memory.update(site.bytes_at("old"))
    cache, cpu = s.cache, s.cpu
    pending = ev.IdQueues()
    fills: list[ev.Fill] = []
    fences: list[int] = []
    sector, lane, width = site.sector, site.lane, site.width

    def request() -> bool:
        return (
            bool(cache.if_req_valid.value)
            and bool(cache.if_req_ready.value)
            and int(cache.if_req_addr.value) == sector
        )

    def watch() -> None:
        if request():
            pending.accept(int(cache.if_req_id.value), s.cycle, sector)
        if int(cache.if_resp_valid.value):
            ident = int(cache.if_resp_id.value)
            if pending.queues.get(ident):
                start, _ = pending.complete(ident)
                assert not int(cache.if_resp_error.value), f"{key} fetch error"
                data = int(cache.if_resp_data.value) >> (8 * lane)
                parcel = (data & ((1 << (8 * width)) - 1)).to_bytes(width, "little")
                fills.append(ev.Fill(start, s.cycle, parcel))
        if int(cpu.o_fence_i_flush.value):
            fences.append(s.cycle)

    s.watch = watch
    await s.start(site_body(site, len(plan)))
    completed: list[int] = []
    for i, rnd in enumerate(plan):
        await s.wait_for(lambda: len(s.retired[site.pc]) == 2 * i + 1, 6000)
        await s.wait_for(request, 6000)
        for _ in range(rnd.phase):
            await s.step()
        image = int.from_bytes(site.image(rnd.replacement), "little")
        await s.dma(sector, image << (8 * lane), strobe=site.strobe)
        completed.append(s.cycle)
    await s.finish()
    s.watch = None

    # The landing pad of each call, in order, from the retirement log.
    events = [(c, "old") for c, *_ in s.retired[site.old_pad]]
    events += [(c, "new") for c, *_ in s.retired[site.new_pad]]
    pads = [kind for _, kind in sorted(events)]
    ev.check_no_hybrid(site, fills)
    calls, extra = ev.assign_fills(fills, [c for c, *_ in s.retired[site.pc]])
    classes = ev.check_calls(site, calls, pads, plan, s.dma_accepts)
    for _, rd, value in s.retired[site.old_pad]:
        assert (rd, value) == ev.OLD_RESULT, f"{key} old pad result {rd}/{value:#x}"
    for _, rd, value in s.retired[site.new_pad]:
        assert (rd, value & MASK64) == (ev.NEW_RESULT[0], ev.NEW_RESULT[1] & MASK64), (
            f"{key} new pad result {rd}/{value:#x}"
        )
    assert len(s.retired[site.pc]) == len(classes), f"{key} site retirements"
    if width == 4:
        # The link register and value identify the JAL that actually executed.
        for kind, (_, rd, value) in zip(classes, s.retired[site.pc], strict=True):
            assert (rd, value) == (5 if kind == "old" else 6, site.pc + 4), (
                f"{key} {kind} link {rd}/{value:#x}"
            )
    # Order: each raced fill is before its call retired, and synchronized fills
    # start after completion of the write and its FENCE.I.
    assert len(fences) == 2 * len(plan), f"{key} fences {fences}"
    for i in range(len(plan)):
        assert completed[i] < fences[2 * i + 1] < calls[2 * i + 2].start, (
            f"{key} round {i} synchronization order"
        )
    accepted = s.dma_accepts
    assert len(accepted) == len(plan), f"{key} writes {accepted}"
    kinds: list[str] = []
    for i, rnd in enumerate(plan):
        fill = calls[2 * i + 1]
        kind = bins.record(
            f"{key}/{rnd.replacement}/p{rnd.phase}", fill.start, accepted[i], fill.end
        )
        kinds.append(kind)
        groups.setdefault((site.page, width), ev.RaceBins()).record(
            key, fill.start, accepted[i], fill.end
        )
        assert fill.start < fill.end
        # A write accepted before the fetch can only be seen whole.
        if kind == "writer_first":
            assert classes[2 * i + 1] == rnd.replacement, f"{key} stale after write"
    # Nothing outside the neighbourhood may be accessed, including a wrapped
    # address. The strobe is an exact lane mask for this width.
    ev.check_strobe(width, site.pc, site.strobe)
    # Every transaction stays inside the aperture or the device window, and
    # every write and every read near this site or the boot page is expected.
    # The only other read is the line an earlier site called: reset leaves the
    # indirect-target predictor tables alone, so the first fetches of a site
    # can follow a stale target before the real one resolves. Those reads are
    # counted and logged. The fetched code itself is checked above.
    stray: list[tuple[int, int]] = []
    for cycle, kind, address, *_ in s.transactions:
        assert ev.in_range(address), (
            f"{key} AXI {kind} {address:#x} outside the aperture"
        )
        if ev.allowed_axi(site, BOOT, address):
            continue
        assert kind == "read" and ev.stale_target(history, address), (
            f"{key} AXI {kind} {address:#x} at {cycle}, lines past the nearest "
            f"earlier call target: {ev.stale_distance(history, address)}"
        )
        stray.append((cycle, address))
        bins.reach = max(bins.reach, ev.stale_distance(history, address) or 0)
    if stray:
        bins.stray += len(stray)
        if bins.stray <= 3 * len(stray):
            dut._log.info(
                "parcel %s: %d reads at lines of earlier sites %s; first AXI %s",
                key,
                len(stray),
                [(c, hex(a)) for c, a in stray[:4]],
                [(c, k, hex(a)) for c, k, a, *_ in s.transactions[:4]],
            )
    final = plan[-1].replacement
    sectors = {a: await s.readback(a, ev.SECTOR) for a in site.sectors()}
    ev.check_sectors(site, final, sectors)
    dut._log.info(
        "parcel %s fetched=%s phases=%s races=%s extra_fetches=%d cycles=%d",
        key,
        classes,
        [r.phase for r in plan],
        kinds,
        extra,
        s.cycle,
    )
    return s.cycle


# -------------------------------------------------------- block ownership


async def block_case(dut: Any, b: int, kind: str, offset: int) -> int:
    """Dirty three blocks, operate on the middle one, and compare every view."""
    block = ev.block_address(b)
    lo, hi = ev.window(b)
    first = block - ev.BLOCK if lo else block
    last = block + (2 if hi else 1) * ev.BLOCK
    cold = (
        (ev.cold_block(b - 1) if lo else b"")
        + ev.cold_block(b)
        + (ev.cold_block(b + 1) if hi else b"")
    )
    # The source holds 192 bytes laid out as guard, block, guard. A missing
    # guard is never copied.
    source = (
        (ev.dirty_block(b - 1) if lo else bytes(64))
        + ev.dirty_block(b)
        + (ev.dirty_block(b + 1) if hi else bytes(64))
    )
    s = Edge(dut)
    s.seed(first, cold)
    s.seed(SOURCE, source)
    body = literal(4, block) + literal(5, SOURCE)
    for i in range(0 if lo else 64, 192 if hi else 128, 8):
        body += [load(6, 5, i, 3), store(6, 4, i - 64, 3)]
    body.append(FENCE)
    pre = BOOT + 4 * len(body)
    body += [load(8, 4, i, 3) for i in range(0, 64, 8)]
    body += [addi(7, 4, offset), FENCE, cmo.cbo("cbo." + kind, 7).word, FENCE]
    first_load = BOOT + 4 * len(body)
    rel = range(-64 if lo else 0, 128 if hi else 64, 8)
    body += [load(8, 4, i, 3) for i in rel]
    probes: list[tuple[int, int]] = []
    twins: list[int] = []
    l1d = s.cache.l1d

    def watch() -> None:
        if int(l1d.o_twin_push.value):
            twins.append(int(l1d.o_twin_push_addr.value))
        if int(l1d.i_p_valid.value) and int(l1d.o_p_ready.value):
            p = unpack(int(l1d.i_p.value), (2, 6, 1, len(l1d.i_address), 2, 2, 9, 5, 3))
            if block - 64 <= p[3] < block + 128:
                probes.append((p[0], p[3]))

    s.watch = watch
    await s.start(body)
    await s.finish()
    s.watch = None
    assert twins == ([block + 32] if kind == "zero" else []), f"twins {twins}"
    ev.check_transactions(kind, block, [pa for _, pa in s.completed_writes], probes)
    dirty = b"".join(s.result(pre + 4 * i, 8).to_bytes(8, "little") for i in range(8))
    assert dirty == ev.dirty_block(b), "dirty bytes were not visible before the CBO"
    loads = b"".join(
        s.result(first_load + 4 * i, 8).to_bytes(8, "little") for i in range(len(rel))
    )
    backing = bytes(s.memory[p] for p in range(first, last))
    ev.check_window(kind, b, loads, backing)
    assert await s.readback(first, last - first) == loads, (
        "DMA view differs from CPU view"
    )
    for _, _, address, *_ in s.transactions:
        assert ev.in_range(address), f"AXI access {address:#x} outside the aperture"
    return s.cycle


# ---------------------------------------------------------- doorbell order


def peer_lane(address: int, word: int, width: int) -> int:
    """Extract one aligned field from a 32-byte coherent response."""
    return (word >> (8 * (address & 31))) & ((1 << (8 * width)) - 1)


async def doorbell(
    dut: Any, direction: str, payload: int, flag: int
) -> list[tuple[int, int | None]]:
    """Order a payload and flag between the hart and the serialized coherent peer."""
    s = Edge(dut)
    s.memory.update(enumerate(ev.OLD_PAYLOAD.to_bytes(8, "little"), payload))
    s.memory.update(enumerate(ev.OLD_FLAG.to_bytes(4, "little"), flag))
    observed: list[tuple[int, int | None]] = []
    if direction == "cpu_to_peer":
        body = (
            literal(4, payload)
            + literal(5, flag)
            + literal(6, ev.NEW_PAYLOAD)
            + literal(7, ev.NEW_FLAG)
            + [store(6, 4, 0, 3), FENCE_WW, store(7, 5, 0, 2)]
        )
        await s.start(body)
        for _ in range(600):
            flag_word = await s.dma(flag & ~31)
            value = peer_lane(flag, flag_word, 4)
            if value != ev.NEW_FLAG:
                observed.append((value, None))
                continue
            payload_word = await s.dma(payload & ~31)
            observed.append((value, peer_lane(payload, payload_word, 8)))
            break
        await s.finish()
        # The peer's coherent reads must also see the committed final state.
        assert peer_lane(payload, await s.dma(payload & ~31), 8) == ev.NEW_PAYLOAD
    else:
        warm = BOOT + 4 * (len(literal(4, payload)) + len(literal(5, flag)))
        body = literal(4, payload) + literal(5, flag)
        body += [load(8, 4, 0, 3)]  # warm the old payload into the hart's cache
        poll = BOOT + 4 * len(body)
        body += [load(6, 5, 0, 2), atomics.branch("beq", 6, 0, -4).word]
        body += [FENCE_RR]
        consume = BOOT + 4 * len(body)
        body += [load(7, 4, 0, 3)]
        await s.start(body)
        await s.wait_for(lambda: len(s.retired[poll]) >= 3, 6000)
        await s.dma(
            payload & ~31,
            ev.NEW_PAYLOAD << (8 * (payload & 31)),
            strobe=ev.strobe(8, payload),
        )
        await s.dma(
            flag & ~31,
            ev.NEW_FLAG << (8 * (flag & 31)),
            strobe=ev.strobe(4, flag),
        )
        await s.finish()
        assert s.result(warm, 8) == ev.OLD_PAYLOAD, (
            "warm load did not see the old payload"
        )
        flags = [value for _, _, value in s.retired[poll]]
        assert len(flags) >= 3
        observed = [(f, None) for f in flags[:-1]]
        observed.append((flags[-1], s.result(consume, 7)))
    ev.check_doorbell(observed)
    return observed


# -------------------------------------------------------------------- test


@cocotb.test()
async def rva23_parcel_edges(dut: Any) -> None:
    """Replace parcels, operate on blocks and order a doorbell at both aperture ends."""
    full = ev.full_sweep()
    sel = ev.selection(full)
    started = time.monotonic()
    failures = Failures()
    bins = ev.RaceBins()
    groups: dict[Any, ev.RaceBins] = {}
    cycles = {"parcel": 0, "block": 0, "doorbell": 0}
    done = {"races": 0, "sites": 0, "blocks": 0, "doorbells": 0}

    for index, site in enumerate(sel["sites"]):
        key = f"parcel {site.pc:#x}/{site.width}"
        n = await failures.attempt(
            key, publish_site(dut, site, index, bins, groups, sel["sites"][:index])
        )
        if n is not None:
            done["sites"] += 1
            done["races"] += 2
            cycles["parcel"] += n
    parcel_time = time.monotonic() - started
    for b, kind, offset in sel["cbo"]:
        key = f"block {b:#x} cbo.{kind}+{offset}"
        n = await failures.attempt(key, block_case(dut, b, kind, offset))
        if n is not None:
            done["blocks"] += 1
            cycles["block"] += n
    block_time = time.monotonic() - started - parcel_time
    for direction, payload, flag in sel["doorbell"]:
        key = f"doorbell {direction} {payload:#x}/{flag:#x}"
        seen = await failures.attempt(key, doorbell(dut, direction, payload, flag))
        if seen is not None:
            done["doorbells"] += 1
            dut._log.info(
                "%s observations=%s",
                key,
                [(hex(f), p and hex(p)) for f, p in seen[-2:]],
            )

    # Every parcel group at an aperture edge needs a real overlap witness.
    for group, group_bins in sorted(groups.items()):
        try:
            ev.require_overlap(group_bins)
        except AssertionError as error:
            failures.items.append(
                (f"overlap page {group[0]:#x} width {group[1]}", str(error))
            )
    dut._log.info(
        "rva23_parcel_edges %s: parcel sites=%d races=%d (of %d) overlap=%s misses=%d "
        "stale_reads=%d (farthest %d lines after a call target); block operations=%d "
        "(of %d); doorbell cases=%d (of %d); wall %.0f s "
        "(parcel %.0f s, block %.0f s); cycles %s",
        "FULL" if full else "bounded",
        done["sites"],
        done["races"],
        sel["races"],
        dict(bins.counts),
        len(bins.misses),
        bins.stray,
        bins.reach,
        done["blocks"],
        len(sel["cbo"]),
        done["doorbells"],
        len(sel["doorbell"]),
        time.monotonic() - started,
        parcel_time,
        block_time,
        cycles,
    )
    for key, message in failures.items:
        dut._log.error("FAIL %s: %s", key, message)
    assert not failures.items, (
        f"{len(failures.items)} failed cases, first: {failures.items[0]}"
    )
    assert done["sites"] == len(sel["sites"]) and done["races"] == sel["races"]
    assert done["blocks"] == len(sel["cbo"]) and done["doorbells"] == len(
        sel["doorbell"]
    )
