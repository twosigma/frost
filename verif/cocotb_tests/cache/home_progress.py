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

from cocotb_tests.cache.test_coherence_home import FILL_TID_BASE, Home, unpack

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
        self.p = len(home.i_d) - 312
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
        self.transfers: list[tuple[int, str, int]] = []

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
            op, q, addr, _, _, _, _, streaming, _, _ = unpack(
                int(packet.value), (4, 9, p, 5, 3, 32, 1, 1, 1, 256)
            )
            if addr == self.miss:
                assert op == DMA_READ and streaming
            tid = int(table.main_free_index.value)
            assert tid not in self.live and all(r.q != q for r in self.live.values())
            self.live[tid] = Request(op, q, tid, addr, cycle)
            self.history.append(self.live[tid])
            self.transfers.append((cycle, "D", int(packet.value)))
        if h.o_g_valid.value and h.i_g_ready.value:
            op, q, tid, addr, _, error = unpack(int(h.o_g.value), (3, 9, 6, p, 256, 1))
            r = self.live[tid]
            assert (q, addr, op, error) == (r.q, r.addr, GRANTS[r.op], 0)
            assert r.grant is None
            r.grant = cycle
            self.transfers.append((cycle, "G", int(h.o_g.value)))
        if h.i_c_valid.value and h.o_c_ready.value:
            q, tid, addr, status, _ = unpack(int(h.i_c.value), (9, 6, p, 2, 1))
            r = self.live[tid]
            assert (q, addr, status) == (r.q, r.addr, 0)
            assert r.grant is not None and r.done is None
            r.done = cycle
            self.transfers.append((cycle, "C", int(h.i_c.value)))
        if h.o_u_valid.value and h.i_u_ready.value:
            q, tid, addr = unpack(int(h.o_u.value), (9, 6, p))
            r = self.live.pop(tid)
            assert (q, addr) == (r.q, r.addr) and r.done is not None
            r.release = cycle
            self.transfers.append((cycle, "U", int(h.o_u.value)))

        if h.o_p_valid.value and h.i_p_ready.value:
            _, tid, epoch, addr, *_ = unpack(
                int(h.o_p.value), (2, 6, 1, p, 2, 2, 9, 5, 3)
            )
            assert tid not in self.probes
            self.probes[tid] = epoch, addr
            self.transfers.append((cycle, "P", int(h.o_p.value)))
        if h.i_r_valid.value and h.o_r_ready.value:
            reply = unpack(
                int(h.i_r.value), (2, 6, 1, 1, p, 2, 1, 1, 256, 1, 1, 1, 1, 1)
            )
            op, tid, epoch, hart, addr = reply[:5]
            absorbed, slot, put_epoch, _, error = reply[9:]
            assert not hart and not error and op in (0, 1)
            assert self.probes.pop(tid) == (epoch, addr)
            self.transfers.append((cycle, "R", int(h.i_r.value)))
            if absorbed:
                assert slot not in self.puts
                self.puts[slot] = put_epoch, addr, 1, tid
        if h.i_w_valid.value and h.o_w_ready.value:
            hart, slot, epoch, addr, _, _ = unpack(
                int(h.i_w.value), (1, 1, 1, p, 256, 1)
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

    def interval(self, start: int, end: int) -> tuple[Any, ...]:
        """Compare the exact packet schedule and retry decisions between turns."""
        return (
            [
                (c - start, name, packet)
                for c, name, packet in self.transfers
                if start <= c < end
            ],
            [
                (c - start, tid, mask, pins)
                for c, tid, mask, pins in self.retries
                if start <= c < end
            ],
        )


class StreamingWayZeroStarvationError(Exception):
    """Younger sector hits renew way zero's pins on every retry of a cold read."""


def registers(scope: Any, names: str) -> tuple[str, ...]:
    """Sample selected packed registers or unpacked arrays without walking RAMs."""
    return tuple(str(getattr(scope, name).value) for name in names.split())


def rotation_state(tier: Any) -> tuple[Any, ...]:
    """Compare control at the same input turn, including pending work and arbiters."""
    h = tier.home
    t = h.completions
    return (
        registers(tier.demands, "held_ports_q later_q payload_q fast_taken_q"),
        registers(
            t,
            "live issued_q handed_q parked_q ready_q pin_valid_q way_q predecessors_q "
            "work_valid work_selected_slots_q work_next_q work_buffer_q "
            "buffer_live_q buffer_ready_q buffer_index_q grant_next_q grant_selected_q "
            "grant_slot_q release_valid",
        ),
        registers(
            h,
            "engine_idle engine_tid engine_addr engine_result engine_accepted_q "
            "memory_next_q forward_later_q fill_live_q wb_valid_q "
            "i_d_valid o_p_valid i_p_ready i_r_valid o_g_valid i_c_valid o_u_valid",
        ),
        registers(
            h.array,
            "phase_q set_q tag_q count_q token_q read_turn_q read_valid_q "
            "read_open_q read_token_q write_valid_q plru_q o_resp_way o_resp_hit",
        ),
        tuple(
            registers(
                h.gen_engine[i].service,
                "phase_q probe_phase_q lookup_sent_q "
                "read_sent_q read_done_q result_taken_q quick_q",
            )
            for i in range(len(h.engine_idle))
        ),
        tuple(
            registers(arb, "next_q selected_ports_q payload_q")
            for arb in (
                h.tag_arbiter,
                h.read_arbiter,
                h.probe_arbiter,
                h.update_arbiter,
                h.ack_arbiter,
                t.release_arbiter,
                tier.completions,
            )
        ),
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

    turns: dict[tuple[Any, ...], list[tuple[int, int, int]]] = {}
    repeat = None
    deadline = target.start + bound
    while b.cycle < deadline and target.release is None:
        slot, old = pending[0]
        # A fresh offer takes up to three cycles through the ingress and D arbiter.
        if old.release is None or deadline - b.cycle < 3:
            await b.step()
            continue
        # The offered sector and ID repeat at this point. Include the other
        # pending IDs, the responder's remaining delays and the hardware state.
        if slot == 1 and len(log.allocations) == 1 and repeat is None:
            state = (
                tuple(
                    (
                        s,
                        r.addr,
                        r.q,
                        r.tid,
                        r.grant is not None,
                        r.done is not None,
                        r.release is not None,
                    )
                    for s, r in pending
                ),
                tuple(sorted(log.probes.items())),
                rotation_state(b.tier),
                b.responder_state(),
            )
            occurrences = turns.setdefault(state, [])
            occurrences.append((b.cycle, len(log.retries), len(log.history)))
            if len(occurrences) == 3:
                repeat = occurrences.copy()
                b.dut._log.info(
                    "same state at (cycle, retries, D count) %s live=%#x pins=%#x",
                    repeat,
                    int(log.home.completions.live.value),
                    int(log.home.completions.pin_valid_q.value),
                )
        pending.popleft()
        pending.append((slot, await b.submit(old.addr, slot)))

    elapsed = b.cycle - target.start
    assert elapsed <= bound
    stalled = target.release is None
    before_stop = len(log.allocations)
    retries = log.retries.copy()
    b.dut._log.info(
        "stream D cycle=%d tid=%d wait=%d/%d retries=%d allocations=%d "
        "(cycle, tid, mask, pins) %s ... %s",
        target.start,
        target.tid,
        elapsed,
        bound,
        len(retries),
        before_stop - 1,
        retries[:3],
        retries[-3:],
    )
    stop = b.cycle
    b.hold_latest = False
    await b.wait_for(log.drained, "drain with hits stopped")
    await b.step(8)
    assert log.drained() and target.release is not None
    assert [(addr, way) for _, addr, way in log.allocations] == [(base, 0), (miss, 0)]
    assert [addr for _, _, addr in log.returned] == [base, miss]
    assert all(
        r.release is not None and r.release - r.start < 128
        for r in log.history
        if r != target
    )
    b.dut._log.info(
        "stop=%d, miss allocation=%d G=%d C=%d U=%d, %d hits released",
        stop,
        log.allocations[-1][0],
        target.grant,
        target.done,
        target.release,
        len(log.history) - 2,
    )
    if stalled:
        # A timeout alone cannot establish starvation. Insist on two
        # identical intervals with fresh hit service and new failed retries.
        assert repeat is not None and before_stop == 1
        one, two, three = repeat
        assert all(z - y == y - x > 0 for x, y, z in zip(one, two, three, strict=True))
        assert log.interval(one[0], two[0]) == log.interval(two[0], three[0])
        assert all(
            tid == target.tid and mask == 0xF and pins for _, tid, mask, pins in retries
        )
        raise StreamingWayZeroStarvationError(
            f"no allocation in {elapsed} cycles, period {two[0] - one[0]}"
        )
