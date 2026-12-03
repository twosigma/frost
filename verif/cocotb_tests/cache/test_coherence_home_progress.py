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

"""Bound home progress with two seated readers or rotating way-zero hits."""

from collections import deque
from typing import Any

import cocotb

from cocotb_tests.cache.home_progress import (
    BOUND,
    CLEAN_BLOCK,
    DMA_READ,
    GET_M,
    GET_S,
    HomeHistory,
    Request,
    rotating_way_zero_hits,
)
from cocotb_tests.cache.test_coherence_cluster_fill_cycle import FillCycle
from cocotb_tests.cache.test_coherence_cluster_stress import BASE
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import CTAG_BITS, Home, unpack

X, Y, A, B, EXTRA, V, Z = (BASE + n for n in (0, 64, 128, 192, 256, 1024, 1088))


class ProgressBench(FillCycle):
    """Keep the real L1D and CMO agent running beside independent DMA read IDs."""

    def __init__(self, dut: Any) -> None:
        """Use the home bench's packet layout and geometry without driving its ports."""
        super().__init__(dut)
        self.port = Home(dut.home)
        self.log = HomeHistory(dut.home)
        self.completions: deque[int] = deque()
        self.hold_latest = False
        self.loads: dict[int, int] = {}
        self.cmo_done: list[int] = []
        self.cmo_retries = 0
        self.evictions: list[tuple[int, int]] = []
        self.memory = {addr: addr for addr in (A, B, EXTRA, V, Z)}
        self.memory[BASE + self.port.conflict_stride] = 0xC01D
        self.port.memory = self.memory

    async def step(self, count: int = 1) -> None:
        """Keep G/U ready and offer C immediately unless rotating a held grant."""
        for _ in range(count):
            await self.drive_environment()
            offer = len(self.completions) > int(self.hold_latest)
            await self.set(
                i_agent_g_ready=1,
                i_agent_u_ready=1,
                i_agent_c_valid=int(offer),
                i_agent_c=self.completions[0] if self.completions else 0,
            )
            if offer and self.get("o_agent_c_ready"):
                self.completions.popleft()
            if self.get("o_agent_g_valid"):
                _, q, tid, addr, data, error, _ = unpack(
                    self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS)
                )
                assert not error and data == self.port.expected(addr)
                self.completions.append(
                    pack((9, q), (6, tid), (self.p, addr), (2, 0), (1, 0))
                )
            await self.edge()

    async def edge(self) -> None:
        """Check even edges stepped by the inherited reset and store drivers."""
        if not self.get("i_rst"):
            self.log.sample(self.cycle)
            h = self.dut.home
            if h.retry_valid.value and h.lookup_cmo_q.value and not h.retry_park.value:
                self.cmo_retries += 1
            if self.get("w_valid") and self.get("w_ready"):
                put = unpack(self.get("put"), (1, 1, 1, self.p, 256, 1, CTAG_BITS))
                self.evictions.append((put[3], put[4]))
                if put[3] == X:
                    assert h.put_busy.value and not h.put_issued.value
                    self.dut._log.info("cycle %d W(X) beside waiting CMO", self.cycle)
            if self.get("o_read_valid"):
                addr = self.loads.pop(self.get("o_read_id"))
                assert not self.get("o_read_error") and self.get("o_read_data") == addr
            if self.get("o_cmo_done"):
                self.cmo_done.append(self.cycle)
        await super().edge()

    async def submit(self, addr: int, slot: int, stream: bool = False) -> Request:
        """Hold a DMA request through admission and leave its completion independent."""
        q, packet = self.port.demand(DMA_READ, addr, slot=slot, non_alloc=int(stream))
        assert all(r.q != q for r in self.log.live.values())
        await self.set(i_agent_d=packet, i_agent_valid=1)
        await self.wait_for(lambda: self.get("o_agent_ready"), "agent D ready")
        await self.step()
        await self.set(i_agent_valid=0)
        request = self.log.history[-1]
        assert (request.q, request.addr) == (q, addr)
        return request

    async def load(self, addr: int, slot: int) -> Request:
        """Issue a single load, waiting only for its GetS to reach home."""
        assert slot not in self.loads
        self.loads[slot] = addr
        await self.set(i_read_valid=1, i_read_id=slot, i_read_size=3, i_address=addr)
        await self.step()
        await self.set(i_read_valid=0)
        await self.wait_for(lambda: self.log.history[-1].addr == addr, "GetS admission")
        request = self.log.history[-1]
        assert request.op == GET_S and request.q >> 1 != 0
        return request

    def seats(self) -> dict[int, int]:
        """Return the TID bitmap for each live fill, indexed by line address."""
        h = self.dut.home
        addresses = unpack(int(h.fill_addr_q.value), (self.p, self.p))
        return {
            addresses[1 - f]: int(h.fill_seats_q[f].value)
            for f in range(2)
            if int(h.fill_live_q.value) >> f & 1
        }


async def clean_with_waiters(dut: Any, both: bool, *, hold_write: bool = False) -> None:
    """Delay both memory reads through two evictions while CleanBlock retries."""
    b = ProgressBench(dut)
    await b.reset()
    h, log = dut.home, b.log
    full = len(h.completions.live) == 10
    assert len({b.port.set_index(addr) for addr in (X, Y, A, B, V, Z)}) == 6
    for addr in (V, Z):
        await b.submit(addr, 0)
        await b.wait_for(log.drained, "resident DMA line")
    for addr, value in ((X, 0x11), (Y, 0x22)):
        await b.store(addr, value)
        await b.wait_for(
            lambda: not b.get("o_pending_store") and log.drained(), "store U"
        )
        assert log.history[-1].op == GET_M and log.history[-1].addr == addr
    assert b.installed == b.acks == 2

    b.hold_reads = True
    primaries = [await b.load(A, 0), await b.load(B, 1)]
    await b.wait_for(lambda: set(log.memory.values()) == {A, B}, "both memory requests")
    seats = {r.addr: 1 << r.tid for r in primaries}
    waiters = []
    for slot, addr in enumerate((A, B) if both else (A,)):
        reader = await b.submit(addr, slot)
        waiters.append(reader)
        seats[addr] |= 1 << reader.tid
    await b.wait_for(lambda: b.seats() == seats, "primary and DMA seats")
    dut._log.info("cycle %d seats %s", b.cycle, seats)

    assert b.get("o_cmo_ready")
    await b.set(i_cmo_valid=1, i_cmo_addr=X, i_cmo_kind=1)
    await b.step()
    await b.set(i_cmo_valid=0)
    await b.wait_for(lambda: b.cmo_retries > 0, "CleanBlock retry")
    clean = log.history[-1]
    assert (clean.op, clean.addr) == (CLEAN_BLOCK, X)
    dut._log.info("cycle %d CleanBlock(X) D tid=%d", clean.start, clean.tid)

    # With no external W hold the first dirty slot can now drain while
    # the other load hits. Also reproduce both full slots by holding W
    # until both grants arrive, or until the control's recall absorbs X.
    if hold_write:
        await b.set(i_hold_write=1)
    for slot, addr in enumerate((V, Z), 2):
        hit = await b.load(addr, slot)
        await b.wait_for(lambda: hit.release is not None, "resident load release")
        assert addr not in log.memory.values()
        if hold_write:
            assert b.hget("wb_live").bit_count() == slot - 1
    if hold_write:
        frozen = unpack(b.hget("wb"), (b.p + 260 + CTAG_BITS, b.p + 260 + CTAG_BITS))
        assert {unpack(w, (1, 1, 1, b.p, 256, 1, CTAG_BITS))[3:5] for w in frozen} == {
            (X, 0x11),
            (Y, 0x22),
        }
    else:
        assert b.evictions[0] == (X, 0x11)
    if full and both:
        await b.submit(EXTRA, 2)
        assert not h.completions.main_free.value
    remaining = len(log.live)
    assert remaining == 3 + len(waiters) + int(full and both)
    assert b.seats() == seats and set(log.memory.values()) == {A, B}
    admissions = len(log.history)
    b.hold_reads = False
    await b.wait_for(
        lambda: not {A, B}.intersection(log.memory.values()), "both good replies"
    )
    start = b.cycle
    dut._log.info(
        "cycle %d A/B returned, live=%#x drain budget=%d",
        start,
        int(h.completions.live.value),
        BOUND,
    )
    retries = b.cmo_retries
    for elapsed in range(1, BOUND + 1):
        if hold_write and b.get("i_hold_write"):
            if both and all(r.grant is not None for r in primaries):
                assert b.hget("wb_live") == 3 and b.hget("ep_grant_valid")
                await b.set(i_hold_write=0)
            elif not both and (X, 1) in log.acks:
                await b.set(i_hold_write=0)
        await b.step()
        assert len(log.history) == admissions
        if log.drained() and b.cmo_done and not b.loads and not b.hget("wb_live"):
            await b.step(8)
            assert log.drained() and len(log.history) == admissions
            absorbed = hold_write and not both
            assert sorted(log.acks) == [(X, int(absorbed)), (Y, 0)]
            assert b.evictions == ([(Y, 0x22)] if absorbed else [(X, 0x11), (Y, 0x22)])
            assert not b.completions
            [(write_cycle, _, addr)] = [
                entry for entry in log.returned if entry[1] >= 16
            ]
            assert addr == X and b.memory[X] == 0x11
            assert clean.grant is not None and clean.release is not None
            assert write_cycle < clean.grant < clean.release and b.cmo_done == [
                clean.release + 1
            ]
            dut._log.info(
                "drained %d requests in %d/%d cycles, X B=%d CMO done=%d",
                remaining,
                elapsed,
                BOUND,
                write_cycle,
                b.cmo_done[0],
            )
            return
        if elapsed in (64, BOUND):
            dut._log.info(
                "cycle %d +%d CMO retries=%d wb=%#x ep_grants=%#x seats=%s memory=%s",
                b.cycle,
                elapsed,
                b.cmo_retries - retries,
                b.hget("wb_live"),
                b.hget("ep_grant_valid"),
                b.seats(),
                log.memory,
            )
    raise AssertionError(f"CleanBlock stalled after {BOUND} cycles: {log.live}")


@cocotb.test()
async def clean_block_with_one_dma_waiter(dut: Any) -> None:
    """Run the one-waiter control with all channels free."""
    await clean_with_waiters(dut, both=False)


@cocotb.test()
async def clean_block_absorbs_a_held_put(dut: Any) -> None:
    """Without B's waiter the free fill can recall X even with W held."""
    await clean_with_waiters(dut, both=False, hold_write=True)


@cocotb.test()
async def clean_block_with_two_frozen_puts(dut: Any) -> None:
    """Release W with both grants and both write-back slots occupied."""
    await clean_with_waiters(dut, both=True, hold_write=True)


@cocotb.test()
async def cmo_waits_for_fills_held_by_blocked_load_grants(dut: Any) -> None:
    """Two DMA seats must allow CleanBlock and every predecessor to drain."""
    await clean_with_waiters(dut, both=True)


@cocotb.test()
async def streaming_miss_under_rotating_way0_hits(dut: Any) -> None:
    """Release each resident hit on the next sector's G with the real L1D."""
    b = ProgressBench(dut)
    await b.reset()
    b.memory[BASE] = (0xABCD << 256) | 0x1234
    await rotating_way_zero_hits(b, holders=2, hold_latest=True)


@cocotb.test()
async def streaming_miss_under_queued_hits(dut: Any) -> None:
    """Queue alternating hits with immediate C and the real L1D probe timing."""
    b = ProgressBench(dut)
    await b.reset()
    b.memory[BASE] = (0xABCD << 256) | 0x1234
    await rotating_way_zero_hits(b, holders=4)
