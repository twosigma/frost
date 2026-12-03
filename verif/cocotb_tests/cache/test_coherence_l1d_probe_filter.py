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

"""Answer probes to absent pages from the L1D page filter and keep every hazard on the full path.

The registry elaborates coherence_l1d with PROBE_FILTER 2 (active), 1
(observe) and 0 (removed); PROBE_FILTER_MODE names the elaborated mode and
PROBE_FILTER_COUNT_BITS the bucket count width. A reference of the filter's
bucket counts, saturation flags, live pages and defer register predicts each
captured probe's would_skip, skipped and forced pulses, which the tests compare
cycle by cycle with o_probe_filter_events, along with every reply.
"""

import os
from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.cache.test_coherence_l1d import Private, put_ack, store

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

MODE = int(os.environ.get("PROBE_FILTER_MODE", "2"))
# Only the saturation entry narrows the counts; the others never approach the
# default width's limit.
COUNT_BITS = int(os.environ.get("PROBE_FILTER_COUNT_BITS", "8"))
BASE = 0x80000000
PROBE_READ, PROBE_INVALIDATE, CHECK_SC, PROBE_SNAPSHOT = 0, 1, 2, 3
REASON_READ, REASON_WRITE, REASON_REPLACE = 0, 1, 2
SECTOR = 32
PAGE = 4096


class Filter(Private):
    """Drive coherence_l1d as its home and model the probe page filter."""

    def __init__(self, dut: Any) -> None:
        """Size the bucket hash from the elaborated set count."""
        super().__init__(dut)
        self.bucket_bits = min(8, len(dut.arr_tag_init_set))
        self.events = [0, 0, 0]
        self.expected = [0, 0, 0]
        self.defer = False
        self.counts: dict[int, int] = {}
        self.saturated: set[int] = set()
        self.resident: set[int] = set()
        self.live: set[int] = set()
        self.excluded = False
        self.next_free_page = BASE + 0x400000

    async def tick(self, count: int = 1) -> None:
        """Count the event pulses of each cycle before its edge."""
        for _ in range(count):
            if not self.get("i_rst"):
                events = self.get("o_probe_filter_events")
                # Pulses come only with a P handshake.
                if events:
                    assert self.get("i_p_valid") and self.get("o_p_ready"), events
                self.events[0] += events >> 2 & 1
                self.events[1] += events >> 1 & 1
                self.events[2] += events & 1
            await super().tick()

    async def reset(self) -> None:
        """Reset the cache, the counters and the reference."""
        await super().reset()
        self.events = [0, 0, 0]
        self.expected = [0, 0, 0]
        self.defer = False
        self.counts.clear()
        self.saturated.clear()
        self.resident.clear()
        self.live.clear()
        self.excluded = False

    # The reference.

    def bucket(self, address: int) -> int:
        """Fold the 4 KiB page number as coherence_l1d_page_filter does."""
        page = address >> 12
        value = 0
        for bit in range(self.p - 12):
            if page >> bit & 1:
                value ^= 1 << (bit % self.bucket_bits)
        return value

    def _settle_saturation(self) -> None:
        if not any(self.counts.values()) and not self.live:
            self.saturated.clear()

    def install(self, address: int) -> None:
        """Count a newly valid sector tag."""
        line = address & -SECTOR
        assert line not in self.resident
        self.resident.add(line)
        bucket = self.bucket(line)
        self.counts[bucket] = self.counts.get(bucket, 0) + 1
        if self.counts[bucket] >= 1 << COUNT_BITS:
            self.saturated.add(bucket)

    def evict(self, address: int) -> None:
        """Uncount a sector tag that became invalid."""
        line = address & -SECTOR
        self.resident.remove(line)
        self.counts[self.bucket(line)] -= 1
        self._settle_saturation()

    def begin_live(self, address: int) -> None:
        """Record a live endpoint, store record or write-back slot page."""
        self.live.add(address & -PAGE)

    def end_live(self, address: int) -> None:
        """Remove a live page and clear saturation if nothing remains."""
        self.live.discard(address & -PAGE)
        self._settle_saturation()

    def page_clear(self, address: int) -> bool:
        """Whether the filter clears a probe to this address."""
        bucket = self.bucket(address)
        return (
            not self.counts.get(bucket, 0)
            and bucket not in self.saturated
            and all(self.bucket(page) != bucket for page in self.live)
        )

    def clear_pages(self, count: int, avoid: set[int] | None = None) -> list[int]:
        """Return sector addresses of never-touched pages that the filter clears."""
        found: list[int] = []
        for _ in range((count + 64) << self.bucket_bits):
            if len(found) == count:
                return found
            page = self.next_free_page
            self.next_free_page += PAGE
            if self.page_clear(page) and (
                avoid is None or self.bucket(page) not in avoid
            ):
                found.append(page + SECTOR * (len(found) % 128))
        raise AssertionError(f"Only {len(found)} clear pages outside buckets {avoid}")

    def bucket_pages(self, bucket: int, count: int) -> list[int]:
        """Return never-touched pages of one bucket."""
        found: list[int] = []
        for _ in range((count + 64) << self.bucket_bits):
            if len(found) == count:
                return found
            page = self.next_free_page
            self.next_free_page += PAGE
            if self.bucket(page) == bucket:
                found.append(page)
        raise AssertionError(f"Only {len(found)} pages in bucket {bucket}")

    def collision_page(self, address: int) -> int:
        """Return a never-touched page whose bucket equals this address's bucket."""
        page = self.bucket_pages(self.bucket(address), 1)[0]
        assert page != address & -PAGE
        return page

    def predict(self, opcode: int, reason: int, address: int) -> bool:
        """Advance the reference for the probe captured this cycle; return whether the filter answers it.

        Called before the capture edge: the cycle's event pulses must equal
        the prediction exactly.
        """
        pulse = 0
        take = False
        if opcode in (PROBE_READ, PROBE_SNAPSHOT):
            eligible = (
                opcode == PROBE_SNAPSHOT or reason == REASON_REPLACE
            ) and not self.excluded
            verdict = MODE >= 1 and eligible and self.page_clear(address)
            take = MODE >= 2 and self.defer and verdict
            if MODE >= 1:
                self.expected[0] += int(verdict)
                self.expected[1] += int(take)
                self.expected[2] += int(not take)
                pulse = int(verdict) << 2 | int(take) << 1 | int(not take)
            self.defer = MODE >= 2 and verdict
        events = self.get("o_probe_filter_events")
        assert events == pulse, (hex(address), opcode, reason, events, pulse)
        return take

    def check_events(self, label: str) -> None:
        """Compare the counted pulses and the defer register with the reference."""
        assert self.events == self.expected, (
            f"{label}: (would_skip, skipped, forced) {self.events} != {self.expected}"
        )
        assert self.get("pf_defer_q") == int(self.defer), label

    # Channel helpers.

    def probe_bits(
        self, address: int, opcode: int, tid: int, reason: int | None = None
    ) -> tuple[int, int]:
        """Pack P as the home sends it: victim recalls from the home, others for a DMA."""
        if reason is None:
            reason = {
                PROBE_READ: REASON_REPLACE,
                PROBE_INVALIDATE: REASON_WRITE,
                PROBE_SNAPSHOT: REASON_READ,
            }[opcode]
        recall = opcode == PROBE_READ and reason == REASON_REPLACE
        bits = pack(
            (2, opcode),
            (6, tid),
            (1, 0),
            (self.p, address),
            (2, 0 if recall else 2),
            (2, reason),
            (9, 0 if recall else 0x160),
            (5, 0),
            (3, 0 if recall else 5),
        )
        return bits, reason

    def reply(self) -> tuple[int, ...]:
        """Decode the held R payload."""
        return unpack(
            self.get("o_r"),
            (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
        )

    async def probe(
        self,
        address: int,
        opcode: int = PROBE_SNAPSHOT,
        *,
        tid: int = 1,
        reason: int | None = None,
        hold: int = 0,
    ) -> tuple[tuple[int, ...], int, bool]:
        """Capture one probe and accept its reply; return the reply, latency and filter answer."""
        bits, reason = self.probe_bits(address, opcode, tid, reason)
        await self.set(i_p_valid=1, i_p=bits)
        await self.wait("o_p_ready")
        capture = self.cycles
        take = self.predict(opcode, reason, address)
        await self.tick()
        await self.set(i_p_valid=0)
        # A filter answer never owns the controller; every other probe does.
        assert self.get("probe_valid_q") == int(not take), (hex(address), take)
        for _ in range(200):
            if self.get("o_r_valid"):
                break
            assert not take
            await self.tick()
        else:
            raise AssertionError(f"No reply to probe {opcode} at {address:#x}")
        latency = self.cycles - capture
        if take:
            assert latency == 1 and not self.get("probe_valid_q")
        reply = self.reply()
        assert reply[1] == tid and reply[4] == address and not reply[13], reply
        for _ in range(hold):
            held = self.get("o_r")
            await self.tick()
            assert self.get("o_r_valid") and self.get("o_r") == held
        await self.set(i_r_ready=1)
        await self.tick()
        await self.set(i_r_ready=0)
        return reply, latency, take

    async def absent(
        self, address: int, opcode: int = PROBE_SNAPSHOT, **kw: Any
    ) -> int:
        """Probe a sector the L1D does not hold and check the ProbeAck, Invalid, no-data reply.

        The full path leaves the array's data in a reply without data; the
        filter's reply is all zero but for its identity.
        """
        reply, latency, take = await self.probe(address, opcode, **kw)
        assert (reply[0], reply[5], reply[7], reply[9]) == (0, 0, 0, 0), (
            hex(address),
            reply,
        )
        if take:
            assert reply[8] == 0 and reply[10:13] == (0, 0, 0), reply
        return latency

    async def warm(self) -> None:
        """Turn the defer mode on with two probes to clear pages."""
        for address in self.clear_pages(2):
            await self.absent(address)
        assert self.get("pf_defer_q") == int(MODE >= 2)

    @staticmethod
    def word(address: int) -> int:
        """Give each dword a distinct deterministic value."""
        return address ^ 0x13579BDF01234567

    def line_data(self, line: int) -> int:
        """Return the grant payload of a sector."""
        return sum(self.word(line + 8 * word) << (64 * word) for word in range(4))

    async def request_fill(self, address: int, slot: int = 0) -> tuple[int, ...]:
        """Issue a load miss and accept its GetS, leaving the endpoint live."""
        await self.set(
            i_read_valid=1,
            i_read_id=slot,
            i_read_kind=0,
            i_read_size=3,
            i_address=address,
        )
        await self.tick()
        await self.set(i_read_valid=0)
        demand = await self.accept_demand()
        assert demand[0] == 0 and demand[2] == address & -SECTOR, demand
        self.begin_live(address)
        return demand

    async def accept_demand(self) -> tuple[int, ...]:
        """Accept the lowest endpoint's D; its q names the endpoint."""
        for _ in range(200):
            valid = self.get("o_d_valid")
            if valid:
                break
            await self.tick()
        else:
            raise AssertionError("No D request")
        ep = (valid & -valid).bit_length() - 1
        width = self.p + 312 + CTAG_BITS
        demand = unpack(
            self.get("o_d") >> (width * ep) & ((1 << width) - 1),
            (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS),
        )
        assert demand[1] >> 1 == ep, (ep, demand)
        await self.set(i_d_ready=1 << ep)
        await self.tick()
        await self.set(i_d_ready=0)
        return demand

    def completion_of(self, demand: tuple[int, ...]) -> tuple[int, ...] | None:
        """Decode the C of a demand's endpoint when valid."""
        ep = demand[1] >> 1
        if not self.get("o_c_valid") >> ep & 1:
            return None
        width = self.p + 18
        return unpack(
            self.get("o_c") >> (width * ep) & ((1 << width) - 1), (9, 6, self.p, 2, 1)
        )

    async def complete(self, demand: tuple[int, ...], write_done: int) -> None:
        """Check and accept a demand's C, then return its U."""
        for _ in range(200):
            completion = self.completion_of(demand)
            if completion is not None:
                break
            await self.tick()
        else:
            raise AssertionError(f"No C for {demand[2]:#x}")
        assert completion == (demand[1], 0, demand[2], 0, write_done), completion
        await self.set(i_c_ready=1 << (demand[1] >> 1))
        await self.tick()
        await self.set(
            i_c_ready=0,
            i_u_valid=1,
            i_u=pack((9, demand[1]), (6, 0), (self.p, demand[2])),
        )
        await self.wait("o_u_ready")
        await self.tick()
        await self.set(i_u_valid=0)

    async def grant_fill(
        self, demand: tuple[int, ...], address: int, slot: int = 0
    ) -> None:
        """Grant S with data, then check the load answer, C and U."""
        line = demand[2]
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, 0),
                (9, demand[1]),
                (6, 0),
                (self.p, line),
                (256, self.line_data(line)),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0, i_read_ready=1)
        await self.wait("o_read_valid")
        assert self.get("o_read_id") == slot
        assert self.get("o_read_data") == self.word(address & -8)
        assert not self.get("o_read_error")
        await self.tick()
        await self.set(i_read_ready=0)
        await self.complete(demand, 0)
        self.install(line)
        self.end_live(line)

    async def fill(self, address: int, slot: int = 0) -> None:
        """Install one sector in a shared state through a load miss."""
        demand = await self.request_fill(address, slot)
        await self.grant_fill(demand, address, slot)

    async def accept_getm(self, address: int) -> tuple[int, ...]:
        """Accept the GetM of a store record."""
        demand = await self.accept_demand()
        assert demand[0] == 1 and demand[2] == address, demand
        return demand

    async def grant_getm(
        self, demand: tuple[int, ...], data: int, drain: bool = True
    ) -> None:
        """Grant M with data, finish C and U, and optionally wait for every store to install."""
        line = demand[2]
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, 2),
                (9, demand[1]),
                (6, 0),
                (self.p, line),
                (256, data),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)
        await self.complete(demand, 1)
        if drain:
            await self.wait("o_pending_store", 0)
        await self.tick(4)

    async def invalidate(self, address: int) -> tuple[int, ...]:
        """Invalidate a sector through ProbeInvalidate with a clean CPU cut."""
        await self.set(i_cut_admit_ready=1, i_cut_admit_clean=1)
        reply, _, take = await self.probe(address, PROBE_INVALIDATE, tid=5)
        assert not take and reply[5] == 0
        await self.set(i_cut_admit_ready=0, i_cut_admit_clean=0)
        await self.tick()
        if address & -SECTOR in self.resident:
            self.evict(address)
        return reply

    async def cut_trace(self, address: int, tid: int) -> list[tuple[int, ...]]:
        """Run a ProbeInvalidate with a held admission and CPU invalidation; return the outputs per cycle."""
        bits, _ = self.probe_bits(address, PROBE_INVALIDATE, tid)
        await self.set(
            i_p_valid=1,
            i_p=bits,
            i_cut_admit_ready=0,
            i_cut_admit_clean=0,
            i_cut_inval_done=0,
            i_r_ready=0,
        )
        await self.wait("o_p_ready")
        assert self.get("o_cut_hold") and self.get("o_cut_admit_valid")
        assert self.get("o_cut_address") == address
        assert not self.get("o_probe_filter_events")
        trace: list[tuple[int, ...]] = []
        replies: list[tuple[int, ...]] = []
        for cycle in range(28):
            await self.set(
                i_p_valid=int(cycle == 0),
                i_cut_admit_ready=int(cycle >= 5),
                i_cut_inval_done=int(cycle >= 12),
                i_r_ready=int(cycle >= 18),
            )
            trace.append(
                (
                    self.get("o_cut_hold"),
                    self.get("o_cut_admit_valid"),
                    self.get("o_cut_inval_valid"),
                    self.get("o_cut_release"),
                    self.get("o_r_valid"),
                    self.get("o_p_ready"),
                    self.get("probe_valid_q"),
                )
            )
            if self.get("o_r_valid") and self.get("i_r_ready"):
                replies.append(self.reply())
            await self.tick()
        await self.set(
            i_p_valid=0, i_cut_admit_ready=0, i_cut_inval_done=0, i_r_ready=0
        )
        await self.tick()
        assert len(replies) == 1, replies
        reply = replies[0]
        assert reply[1] == tid and reply[4] == address
        assert (reply[0], reply[5], reply[7], reply[13]) == (0, 0, 0, 0), reply
        return trace

    async def hit_window(
        self, cycles: int, lines: list[int], probes: list[int]
    ) -> tuple[int, list[int], list[int]]:
        """Offer a hit on every free read slot and a snapshot whenever P is free.

        Return the completed hits, the hit latencies and the probe latencies.
        """
        outstanding: dict[int, tuple[int, int]] = {}
        latencies: list[int] = []
        probe_latencies: list[int] = []
        pending = list(probes)
        offered: int | None = None
        captured: tuple[int, int, bool] | None = None
        hits = 0
        index = 0
        await self.set(i_read_ready=1, i_r_ready=1)
        for cycle in range(cycles + 400):
            issuing = cycle < cycles
            free = [slot for slot in range(8) if slot not in outstanding]
            slot = free[0] if free and issuing else None
            address = 0
            if slot is not None:
                line = lines[index % len(lines)]
                address = line + 8 * ((index // len(lines)) % 4)
                index += 1
                await self.set(
                    i_read_valid=1,
                    i_read_id=slot,
                    i_read_kind=0,
                    i_read_size=3,
                    i_address=address,
                )
            else:
                await self.set(i_read_valid=0)
            if offered is None and captured is None and pending and issuing:
                offered = pending.pop(0)
                bits, _ = self.probe_bits(offered, PROBE_SNAPSHOT, len(pending) % 64)
                await self.set(i_p_valid=1, i_p=bits)
            if self.get("o_read_valid"):
                done = self.get("o_read_id")
                done_address, start = outstanding.pop(done)
                assert self.get("o_read_data") == self.word(done_address), done
                assert not self.get("o_read_error")
                hits += 1
                latencies.append(self.cycles - start)
            if slot is not None:
                outstanding[slot] = (address, self.cycles)
            take_now = False
            if offered is not None and self.get("o_p_ready"):
                take = self.predict(PROBE_SNAPSHOT, REASON_READ, offered)
                captured = (offered, self.cycles, take)
                offered = None
                take_now = True
            if captured is not None and self.get("o_r_valid"):
                reply = self.reply()
                assert reply[4] == captured[0] and (reply[0], reply[5], reply[7]) == (
                    0,
                    0,
                    0,
                )
                probe_latencies.append(self.cycles - captured[1])
                if captured[2]:
                    assert probe_latencies[-1] == 1
                captured = None
            await self.tick()
            if take_now:
                await self.set(i_p_valid=0)
            if not issuing and not outstanding and offered is None and captured is None:
                break
        await self.set(i_read_valid=0, i_p_valid=0, i_read_ready=0, i_r_ready=0)
        assert not outstanding and offered is None and captured is None
        return hits, latencies, probe_latencies


def mean(values: list[int]) -> float:
    """Return the arithmetic mean of a non-empty list."""
    return sum(values) / len(values)


@cocotb.test()
async def absent_page_snapshot_stream(dut: Any) -> None:
    """Answer a stream of snapshots to untouched pages on the next cycle after the first."""
    b = Filter(dut)
    await b.reset()
    # Sequential sectors that cross two page boundaries.
    start = BASE + 0x10000 - 16 * SECTOR
    latencies = []
    replies = []
    for n in range(48):
        address = start + SECTOR * n
        reply, latency, _ = await b.probe(address, PROBE_SNAPSHOT, tid=n % 64)
        assert (reply[0], reply[5], reply[7], reply[8]) == (0, 0, 0, 0), reply
        latencies.append(latency)
        replies.append(reply[:1] + reply[2:4] + reply[5:])
    b.check_events("snapshot stream")
    full = latencies[0]
    rest = latencies[1:]
    dut._log.info(
        f"PROBE_FILTER={MODE} snapshot stream capture->R latencies: first={full} "
        f"rest mean={mean(rest):.2f} min={min(rest)} max={max(rest)} all={latencies}"
    )
    dut._log.info(
        f"PROBE_FILTER={MODE} snapshot stream events (would_skip, skipped, forced)={b.events}"
    )
    # The filter's reply equals the full path's for an absent sector, and the
    # full path answers an absent snapshot in three clocks.
    assert all(r == replies[0] for r in replies), replies
    assert full == 3
    if MODE >= 2:
        assert b.events == [48, 47, 1]
        assert all(x == 1 for x in rest), rest
        assert mean(rest) <= full - 2, (full, mean(rest))
    else:
        assert all(x == full for x in latencies), latencies
        assert b.events == ([48, 0, 48] if MODE == 1 else [0, 0, 0])
    # Victim recalls of absent sectors are eligible; a ProbeRead for a reader
    # is not, and turns the defer mode off.
    recalls = []
    for n in range(16):
        recalls.append(await b.absent(start + PAGE + SECTOR * n, PROBE_READ, tid=n))
    others = []
    for n in range(3):
        others.append(
            await b.absent(start + 2 * PAGE, PROBE_READ, tid=3 + n, reason=REASON_READ)
        )
    recalls.append(await b.absent(start + 2 * PAGE + SECTOR, PROBE_READ, tid=4))
    recalls.append(await b.absent(start + 2 * PAGE + 2 * SECTOR, PROBE_READ, tid=4))
    b.check_events("ProbeRead stream")
    dut._log.info(
        f"PROBE_FILTER={MODE} ProbeRead(Replace) latencies={recalls} "
        f"ProbeRead(Read) latencies={others} events={b.events}"
    )
    # A ProbeRead for a reader is never eligible; the first one after the
    # defer mode's answers launches its lookup a cycle late.
    assert others == [3 + int(MODE >= 2), 3, 3], others
    assert recalls == ([1] * 16 + [3, 1] if MODE >= 2 else [3] * 18), recalls
    assert not b.get("o_fatal")


@cocotb.test()
async def hits_continue_beside_absent_probes(dut: Any) -> None:
    """Keep back-to-back scalar hits flowing while snapshots to absent pages stream."""
    b = Filter(dut)
    await b.reset()
    lines = [BASE + SECTOR * k for k in range(4)]
    for slot, line in enumerate(lines):
        await b.fill(line, slot)
    avoid = {b.bucket(BASE)}
    await b.warm()
    b.check_events("hit setup")
    window = 160
    base_hits, base_latency, _ = await b.hit_window(window, lines, [])
    probes = b.clear_pages(200, avoid)
    hits, latency, probe_latency = await b.hit_window(window, lines, probes)
    b.check_events("hits beside probes")
    answered = len(probe_latency)
    dut._log.info(
        f"PROBE_FILTER={MODE} hits in {window} cycles: alone={base_hits} "
        f"(mean latency {mean(base_latency):.2f}) beside {answered} snapshots={hits} "
        f"(mean latency {mean(latency):.2f}, max {max(latency)}); "
        f"snapshot latency mean={mean(probe_latency):.2f}; events={b.events}"
    )
    if MODE >= 2:
        # Every snapshot is answered by the filter, and the hits lose nothing.
        assert set(probe_latency) == {1}, probe_latency
        assert hits >= base_hits, (hits, base_hits)
    else:
        assert hits <= base_hits
    assert not b.get("o_fatal")


@cocotb.test()
async def invalidate_cut_unchanged_in_defer_mode(dut: Any) -> None:
    """Run the full cut for a ProbeInvalidate of an absent page with and without the defer mode."""
    b = Filter(dut)
    await b.reset()
    first, second = b.clear_pages(2)
    cold = await b.cut_trace(first, tid=9)
    b.check_events("invalidate without defer")
    await b.warm()
    before = list(b.events)
    defer = b.get("pf_defer_q")
    warm = await b.cut_trace(second, tid=10)
    dut._log.info(f"PROBE_FILTER={MODE} ProbeInvalidate cut trace {warm}")
    # No pulse for an invalidation, and the defer mode is left as it was.
    assert b.events == before and b.get("pf_defer_q") == defer
    b.check_events("invalidate in defer mode")
    assert warm == cold, (cold, warm)
    # The cut admits, invalidates and releases around the reply.
    held = [row for row in warm if row[0]]
    assert held and warm[0][1] and any(row[2] for row in warm)
    release = [cycle for cycle, row in enumerate(warm) if row[3]]
    reply = [cycle for cycle, row in enumerate(warm) if row[4]]
    assert reply and min(reply) > 12 and release and min(release) > max(reply)
    assert not b.get("o_fatal")


@cocotb.test()
async def dirty_sector_takes_full_path(dut: Any) -> None:
    """Collect the dirty bytes of a Modified sector through snapshot and recall in defer mode."""
    b = Filter(dut)
    await b.reset()
    await b.warm()
    address = BASE + 0x3000 + 2 * SECTOR
    home = int.from_bytes(bytes(range(32)), "little")
    await store(b, address, 0x5A, mask=1)
    b.begin_live(address)
    demand = await b.accept_getm(address)
    await b.grant_getm(demand, home)
    b.end_live(address)
    b.install(address)
    expected = (home & ~255) | 0x5A
    skipped = b.events[1]
    await b.warm()
    snapshot, snapshot_latency, take = await b.probe(address, PROBE_SNAPSHOT)
    assert not take and (snapshot[0], snapshot[5], snapshot[7]) == (1, 3, 1), snapshot
    assert snapshot[8] == expected
    await b.warm()
    recall, recall_latency, take = await b.probe(address, PROBE_READ, hold=4)
    assert not take and (recall[0], recall[5], recall[7]) == (1, 2, 1), recall
    assert recall[8] == expected
    # Another sector of the same page is absent but shares the bucket.
    neighbor = await b.absent(address + SECTOR)
    b.check_events("dirty sector")
    # Six clocks on the full path; the defer mode launches the lookup a
    # cycle late.
    assert snapshot_latency == recall_latency == 6 + int(MODE >= 2)
    # Two warm probes in defer mode, then one after the forced snapshot.
    assert b.events[1] == skipped + (3 if MODE >= 2 else 0)
    dut._log.info(
        f"PROBE_FILTER={MODE} dirty sector in defer mode: snapshot {snapshot_latency} "
        f"cycles, recall {recall_latency} cycles, absent neighbor {neighbor} cycles"
    )
    assert not b.get("o_fatal")


@cocotb.test()
async def fill_in_flight_forces_its_page(dut: Any) -> None:
    """Keep the full path for a page whose GetS is outstanding, then complete the fill."""
    b = Filter(dut)
    await b.reset()
    await b.warm()
    address = BASE + 0x6000 + 3 * SECTOR + 8
    demand = await b.request_fill(address, slot=2)
    # Loads use the nonzero endpoints when there are several.
    assert b.get("live") and (demand[1] >> 1 != 0) == (len(dut.o_d_valid) > 1)
    await b.absent((address & -PAGE) + SECTOR)
    b.check_events("probe beside a live GetS")
    # Other buckets stay clear while the endpoint is live.
    for other in b.clear_pages(3, {b.bucket(address)}):
        await b.absent(other)
    b.check_events("other buckets beside a live GetS")
    await b.grant_fill(demand, address, slot=2)
    assert not b.get("live")
    await b.warm()
    await b.absent((address & -PAGE) + 5 * SECTOR)
    b.check_events("page with a resident sector")
    assert not b.get("o_fatal")


@cocotb.test()
async def store_record_forces_its_page(dut: Any) -> None:
    """Keep the full path for a page whose only presence is a waiting store record."""
    b = Filter(dut)
    await b.reset()
    await b.warm()
    first = BASE + 0x7000 + 4 * SECTOR
    await store(b, first, 0x1122334455667788)
    b.begin_live(first)
    first_demand = await b.accept_getm(first)
    # The only endpoint holds the first store's GetM, so the second record
    # waits without an endpoint.
    second = (b.clear_pages(1, {b.bucket(first)})[0] & -PAGE) + 2 * SECTOR
    await store(b, second, 0x99AABBCCDDEEFF00)
    b.begin_live(second)
    await b.tick(4)
    # With one endpoint the second record has none; with more it may borrow one.
    live = b.get("live")
    assert live == 1 if len(dut.o_d_valid) == 1 else live & 1, live
    assert bin(b.get("store_valid")).count("1") == 2
    await b.absent((second & -PAGE) + 5 * SECTOR)
    b.check_events("probe beside a waiting store record")
    await b.absent(first + SECTOR)
    b.check_events("probe beside a store acquisition")
    for other in b.clear_pages(3, {b.bucket(first), b.bucket(second)}):
        await b.absent(other)
    b.check_events("other buckets beside store records")
    await b.grant_getm(first_demand, 0, drain=False)
    b.install(first)
    b.end_live(first)
    second_demand = await b.accept_getm(second)
    await b.grant_getm(second_demand, 0)
    b.install(second)
    b.end_live(second)
    assert not b.get("store_valid")
    await b.warm()
    await b.absent(second + SECTOR)
    b.check_events("page with the installed store")
    assert not b.get("o_fatal")


@cocotb.test()
async def write_back_slot_forces_its_page(dut: Any) -> None:
    """Recall a dirty victim from its live put slot after its tag left the bucket."""
    b = Filter(dut)
    await b.reset()
    await b.warm()
    victim = BASE + 0xC000
    dirty = 0x0123456789ABCDEF
    await store(b, victim, dirty)
    b.begin_live(victim)
    demand = await b.accept_getm(victim)
    await b.grant_getm(demand, 0)
    b.end_live(victim)
    b.install(victim)
    # Clean sectors of the victim's set, from pages of one other bucket,
    # until the dirty victim leaves for a put slot. W stays unaccepted.
    put = None
    fill_bucket = b.bucket(b.clear_pages(1, {b.bucket(victim)})[0])
    for slot, page in enumerate(b.bucket_pages(fill_bucket, 8)):
        await b.fill(page, slot)
        if b.get("o_w_valid"):
            put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
            break
    assert put is not None and put[3] == victim and put[4] == dirty, put
    b.evict(victim)
    b.begin_live(victim)
    assert b.get("wb_live") and not b.counts.get(b.bucket(victim))
    await b.warm()
    # The page's only presence is the put slot.
    await b.absent(victim + SECTOR)
    b.check_events("absent sector beside a live put")
    await b.warm()
    reply, latency, take = await b.probe(victim, PROBE_READ, hold=2)
    assert not take and (reply[0], reply[7], reply[9]) == (1, 1, 1), reply
    assert reply[8] == dirty and reply[10] == put[1], reply
    b.check_events("recall of the put")
    dut._log.info(
        f"PROBE_FILTER={MODE} recall absorbed from a live put slot: {latency} cycles, "
        f"events={b.events}"
    )
    await b.set(i_wa_valid=1, i_wa=put_ack(b, put, True))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    await b.wait("wb_live", 0)
    assert not b.get("o_w_valid")
    b.end_live(victim)
    await b.warm()
    await b.absent(victim + 2 * SECTOR)
    b.check_events("page after the put retires")
    if MODE >= 2:
        assert b.get("pf_defer_q")
    assert not b.get("o_fatal")


@cocotb.test()
async def bucket_collision_forces_full_path(dut: Any) -> None:
    """Force a probe to an untouched page that shares a resident page's bucket."""
    b = Filter(dut)
    await b.reset()
    address = BASE + 0x9000
    await b.fill(address)
    colliding = b.collision_page(address)
    assert b.bucket(colliding) == b.bucket(address)
    await b.warm()
    latency = await b.absent(colliding + SECTOR)
    b.check_events("colliding bucket")
    others = [await b.absent(other) for other in b.clear_pages(3, {b.bucket(address)})]
    b.check_events("other buckets")
    dut._log.info(
        f"PROBE_FILTER={MODE} colliding page {colliding:#x} (bucket "
        f"{b.bucket(colliding)}) latency {latency}, other buckets {others}, "
        f"events={b.events}"
    )
    assert latency == 3 + int(MODE >= 2)
    assert others == ([3, 1, 1] if MODE >= 2 else [3, 3, 3]), others
    assert not b.get("o_fatal")


@cocotb.test()
async def saturated_bucket_waits_for_an_empty_cache(dut: Any) -> None:
    """Keep a saturated bucket forced until every L1D sector is invalid."""
    b = Filter(dut)
    await b.reset()
    page = BASE + 0xA000
    sectors = [page + SECTOR * k for k in range(4)]
    for slot, sector in enumerate(sectors):
        await b.fill(sector, slot)
    other = b.clear_pages(1, {b.bucket(page)})[0]
    await b.fill(other, 5)
    colliding = b.collision_page(page)
    saturated = COUNT_BITS <= 2
    assert (b.bucket(page) in b.saturated) == saturated
    probes = iter(range(colliding, colliding + PAGE, SECTOR))
    await b.warm()
    await b.absent(next(probes))
    b.check_events("bucket with four sectors")
    for index, sector in enumerate(sectors):
        await b.invalidate(sector)
        await b.warm()
        await b.absent(next(probes))
        b.check_events(f"bucket after {index + 1} invalidations")
    # The bucket's count is zero; a saturated bucket stays forced while
    # another sector is valid.
    assert b.page_clear(colliding) != saturated
    await b.invalidate(other)
    assert b.page_clear(colliding)
    await b.warm()
    for _ in range(3):
        await b.absent(next(probes))
    b.check_events("empty cache")
    dut._log.info(
        f"PROBE_FILTER={MODE} COUNT_BITS={COUNT_BITS} saturation events={b.events}"
    )
    if MODE >= 2:
        assert b.get("pf_defer_q")
    assert not b.get("o_fatal")


@cocotb.test()
async def exclusions_force_full_path(dut: Any) -> None:
    """Force snapshots to clear pages under an LR reservation, maintenance and an atomic."""
    b = Filter(dut)
    await b.reset()
    await b.set(i_atomic_protected=1)
    # An LR reservation.
    await b.warm()
    await b.set(
        i_reservation_valid=1, i_reservation_addr=BASE + 0x200, i_reservation_size=3
    )
    b.excluded = True
    await b.absent(b.clear_pages(1)[0])
    b.excluded = False
    await b.set(i_reservation_valid=0)
    b.check_events("reservation")
    # Line maintenance of an absent sector, held until done.
    await b.warm()
    await b.set(i_maint_valid=1, i_maint_line=1, i_maint_address=BASE + 0x20000)
    await b.wait("o_maint_done")
    b.excluded = True
    await b.absent(b.clear_pages(1)[0])
    b.excluded = False
    await b.set(i_maint_valid=0)
    await b.tick(2)
    b.check_events("maintenance")
    # An AMO acquisition in flight.
    await b.warm()
    address = BASE + 0x30000
    await b.set(
        i_read_valid=1,
        i_read_id=1,
        i_read_kind=2,
        i_read_size=3,
        i_read_tag=3,
        i_address=address,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    demand = await b.accept_demand()
    assert demand[0] == 3 and demand[2] == address, demand
    b.begin_live(address)
    assert b.get("atomic_q")
    b.excluded = True
    await b.absent(b.clear_pages(1, {b.bucket(address)})[0])
    b.excluded = False
    b.check_events("atomic")
    await b.set(
        i_g_valid=1,
        i_g=pack(
            (3, 2),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, b.line_data(address)),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0, i_read_ready=1)
    await b.wait("o_read_valid")
    assert b.get("o_read_data") == b.word(address) and not b.get("o_read_error")
    await b.tick()
    await b.set(
        i_read_ready=0,
        i_address=address,
        i_write_mask=255,
        i_write_data=0xFEDCBA9876543210,
        i_write_atomic=1,
        i_write_tag=3,
    )
    await b.tick()
    await b.set(i_write_mask=0, i_write_atomic=0, i_write_tag=0)
    await b.complete(demand, 1)
    await b.tick(4)
    assert not b.get("atomic_q")
    b.end_live(address)
    b.install(address)
    await b.warm()
    b.check_events("after the atomic")
    assert not b.get("o_fatal")
