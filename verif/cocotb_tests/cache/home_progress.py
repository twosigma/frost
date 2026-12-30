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

"""Track the lifetime of each accepted home request across reuse of its TID."""

from collections import deque
from dataclasses import dataclass
from typing import Any

from cocotb_tests.cache.test_coherence_home import (
    CTAG_BITS,
    FILL_TID_BASE,
    Home,
    unpack,
)

GET_S, GET_M, DMA_READ, CLEAN_BLOCK = 0, 1, 7, 11
GRANTS = {GET_S: 0, GET_M: 2, DMA_READ: 3, CLEAN_BLOCK: 4}
BOUND = 1024


@dataclass
class Request:
    """One D transfer, followed by at most one G, C and U in that order."""

    op: int
    q: int
    tid: int
    addr: int
    start: int
    grant: int | None = None
    done: int | None = None
    release: int | None = None


class HomeHistory:
    """Sample transfers at the home, including the fast D admission port."""

    def __init__(self, home: Any) -> None:
        """Keep the transaction history and all outstanding reply obligations."""
        self.home = home
        self.p = len(home.i_d) - 312 - CTAG_BITS
        self.history: list[Request] = []
        self.live: dict[int, Request] = {}
        self.probes: dict[int, tuple[int, int]] = {}
        self.puts: dict[int, tuple[int, int, int, int]] = {}
        self.acks: list[tuple[int, int]] = []
        self.owed: dict[int, int] = {}
        self.memory: dict[int, int] = {}
        self.returned: list[tuple[int, int, int]] = []
        self.allocations: list[tuple[int, int, int]] = []
        self.miss: int | None = None
        self.retries: list[tuple[int, int, int, int]] = []

    def sample(self, cycle: int) -> None:
        """Check all channels just before the rising edge."""
        h, p = self.home, self.p
        if h.i_rst.value:
            return
        table = h.completions
        assert int(table.live.value) == sum(1 << tid for tid in self.live)
        fast = h.i_fast_valid.value and h.o_fast_ready.value
        if fast or (h.i_d_valid.value and h.o_d_ready.value):
            packet = h.i_fast_d if fast else h.i_d
            op, q, addr, _, _, _, _, streaming, _, _, _ = unpack(
                int(packet.value), (4, 9, p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
            )
            if addr == self.miss:
                assert op == DMA_READ and streaming
            tid = int(table.main_free_index.value)
            assert tid not in self.live and all(r.q != q for r in self.live.values())
            self.live[tid] = Request(op, q, tid, addr, cycle)
            self.history.append(self.live[tid])
        if h.o_g_valid.value and h.i_g_ready.value:
            op, q, tid, addr, _, error, _ = unpack(
                int(h.o_g.value), (3, 9, 6, p, 256, 1, CTAG_BITS)
            )
            r = self.live[tid]
            assert (q, addr, op, error) == (r.q, r.addr, GRANTS[r.op], 0)
            assert r.grant is None
            r.grant = cycle
        if h.i_c_valid.value and h.o_c_ready.value:
            q, tid, addr, status, _ = unpack(int(h.i_c.value), (9, 6, p, 2, 1))
            r = self.live[tid]
            assert (q, addr, status) == (r.q, r.addr, 0)
            assert r.grant is not None and r.done is None
            r.done = cycle
        if h.o_u_valid.value and h.i_u_ready.value:
            q, tid, addr = unpack(int(h.o_u.value), (9, 6, p))
            r = self.live.pop(tid)
            assert (q, addr) == (r.q, r.addr) and r.done is not None
            r.release = cycle

        if h.o_p_valid.value and h.i_p_ready.value:
            _, tid, epoch, addr, *_ = unpack(
                int(h.o_p.value), (2, 6, 1, p, 2, 2, 9, 5, 3)
            )
            assert tid not in self.probes
            self.probes[tid] = epoch, addr
        if h.i_r_valid.value and h.o_r_ready.value:
            reply = unpack(
                int(h.i_r.value),
                (2, 6, 1, 1, p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
            )
            op, tid, epoch, hart, addr = reply[:5]
            absorbed, slot, put_epoch, _, error = reply[9:14]
            assert not hart and not error and op in (0, 1)
            assert self.probes.pop(tid) == (epoch, addr)
            if absorbed:
                assert slot not in self.puts
                self.puts[slot] = put_epoch, addr, 1, tid
        if h.i_w_valid.value and h.o_w_ready.value:
            hart, slot, epoch, addr, _, _, _ = unpack(
                int(h.i_w.value), (1, 1, 1, p, 256, 1, CTAG_BITS)
            )
            assert not hart and slot not in self.puts
            self.puts[slot] = epoch, addr, 0, FILL_TID_BASE + len(h.fill_live_q) + slot
        if h.o_wa_valid.value and h.i_wa_ready.value:
            hart, slot, epoch, addr, absorbed, tid, error = unpack(
                int(h.o_wa.value), (1, 1, 1, p, 1, 6, 1)
            )
            assert not hart and not error
            assert self.puts.pop(slot) == (epoch, addr, absorbed, tid)
            self.acks.append((addr, absorbed))

        if h.array_response.value and h.decision_fill.value:
            self.allocations.append(
                (cycle, int(h.array_query.value), int(h.array_way.value))
            )
        if (
            h.retry_valid.value
            and not h.retry_park.value
            and int(h.array_query.value) == self.miss
        ):
            tid = int(h.decision_tid.value)
            assert self.live[tid].addr == self.miss and self.live[tid].grant is None
            self.retries.append(
                (cycle, tid, int(h.array_exclude.value), int(table.pin_valid_q.value))
            )
        if h.o_mem_req_valid.value and h.i_mem_req_ready.value:
            mid = int(h.o_mem_req_id.value)
            assert mid not in self.memory and mid >> 4 == int(h.o_mem_req_write.value)
            self.memory[mid] = int(h.o_mem_req_addr.value)
        if h.i_mem_resp_valid.value:
            mid = int(h.i_mem_resp_id.value)
            assert not h.i_mem_resp_error.value
            self.returned.append((cycle, mid, self.memory.pop(mid)))

    def drained(self) -> bool:
        """Include pending external service and installed fills in the drain."""
        return not (
            self.live
            or self.probes
            or self.puts
            or self.owed
            or self.memory
            or int(self.home.fill_live_q.value)
        )


async def rotating_way_zero_hits(
    b: Any, *, holders: int, hold_latest: bool = False, bound: int = BOUND
) -> None:
    """Keep alternating sectors in flight, then stop injection and check the tail."""
    log: HomeHistory = b.log
    geometry = Home(log.home)
    base = 0x80000000
    miss = base + geometry.conflict_stride
    assert geometry.set_index(base) == geometry.set_index(miss)
    log.miss = miss
    await b.submit(base, 0, stream=True)
    await b.wait_for(log.drained, "warm way zero")
    assert [(addr, way) for _, addr, way in log.allocations] == [(base, 0)]

    # In the held case delay C for the first G until the other sector's G.
    # With automatic C, issue the miss as soon as the first hit takes a pin.
    b.hold_latest = hold_latest
    first = await b.submit(base, 1)
    await b.wait_for(
        lambda: (
            first.grant is not None
            if hold_latest
            else int(log.home.completions.pin_valid_q.value) & (1 << first.tid)
        ),
        "first resident holder",
    )
    target = await b.submit(miss, 0, stream=True)
    pending = deque([(1, first)])
    for slot in range(2, holders + 1):
        addr = base + (32 if slot % 2 == 0 else 0)
        pending.append((slot, await b.submit(addr, slot)))

    deadline = target.start + bound
    while b.cycle < deadline and target.release is None:
        slot, old = pending[0]
        # A fresh offer takes up to three cycles through the ingress and D arbiter.
        if old.release is None or deadline - b.cycle < 3:
            await b.step()
            continue
        pending.popleft()
        pending.append((slot, await b.submit(old.addr, slot)))

    elapsed = b.cycle - target.start
    assert elapsed <= bound
    b.dut._log.info(
        "stream D cycle=%d tid=%d wait=%d/%d retries=%d first=%s allocations=%s",
        target.start,
        target.tid,
        elapsed,
        bound,
        len(log.retries),
        log.retries[:3],
        log.allocations,
    )
    # The initial miss must actually encounter a pinned way zero. A later
    # hit renews that pin, so this same TID must use a spare way and finish
    # while the alternating hits are still running.
    assert log.retries
    _, tid, mask, pins = log.retries[0]
    assert tid == target.tid and mask == 0xF and pins
    assert target.release is not None, "streaming miss starved under rotating pins"
    assert len(log.allocations) == 2
    allocated, addr, way = log.allocations[1]
    assert addr == miss and 0 < way < 4
    assert target.grant is not None and allocated < target.grant
    assert any(r.start > target.start and r.release is not None for r in log.history)
    b.hold_latest = False
    await b.wait_for(log.drained, "drain with hits stopped")
    await b.step(8)
    assert log.drained() and len(log.allocations) == 2
    assert [addr for _, _, addr in log.returned] == [base, miss]
    assert all(
        r.release is not None and r.release - r.start < 128
        for r in log.history
        if r != target
    )
    b.dut._log.info(
        "miss allocation=%d way=%d G=%d C=%d U=%d, %d hits released",
        allocated,
        way,
        target.grant,
        target.done,
        target.release,
        len(log.history) - 2,
    )
