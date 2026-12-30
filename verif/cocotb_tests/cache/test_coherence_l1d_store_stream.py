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

"""Exercise independent store grants and ordered installation."""

from dataclasses import dataclass
from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.cache.test_coherence_l1d import (
    Private,
    collect_modified,
    put_ack,
    store,
)
from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


@dataclass
class Acquisition:
    """Own one endpoint and home tid from D through U."""

    demand: tuple[int, ...]
    tid: int
    expected_c: tuple[int, ...] | None = None
    completed: bool = False


class Stream(Private):
    """Record each endpoint's identity independently of reusable queue records."""

    def __init__(self, dut: Any) -> None:
        """Locate the interface and initialize the channel history."""
        super().__init__(dut)
        self.demands: list[tuple[int, tuple[int, ...]]] = []
        self.completions: list[tuple[int, tuple[int, ...]]] = []
        self.installs: list[int] = []
        self.accesses = 0
        self.hits = 0
        self.misses = 0
        self.combined = 0
        self.read_results: list[tuple[int, int, int]] = []
        self.active: dict[int, Acquisition] = {}
        self.next_tid = 19
        self.expected_errors: set[int] = set()

    async def tick(self, count: int = 1) -> None:
        """Capture accepted channels and head installations before each edge."""
        for _ in range(count):
            if self.get("o_read_valid") and self.get("i_read_ready"):
                slot = self.get("o_read_id")
                error = self.get("o_read_error")
                self.read_results.append((slot, self.get("o_read_data"), error))
                assert error == (slot in self.expected_errors), self.read_results[-1]
                self.expected_errors.discard(slot)
            events = self.get("o_perf_events")
            combined = (events >> 15) & 1
            path_hit = (events >> 13) & 1
            self.accesses += ((events >> 11) & 1) + combined + path_hit
            self.hits += ((events >> 10) & 1) + combined + path_hit
            self.misses += (events >> 9) & 1
            self.combined += combined
            for ep in range(len(self.dut.o_d_valid)):
                if (self.get("o_d_valid") & self.get("i_d_ready")) & (1 << ep):
                    d = (self.get("o_d") >> (ep * (self.p + 312 + CTAG_BITS))) & (
                        (1 << (self.p + 312 + CTAG_BITS)) - 1
                    )
                    demand = unpack(
                        d, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
                    )
                    assert demand[1] == ep << 1 and ep not in self.active
                    used = {a.tid for a in self.active.values()}
                    while self.next_tid in used:
                        self.next_tid = (self.next_tid + 1) % 20
                    self.active[ep] = Acquisition(demand, self.next_tid)
                    self.next_tid = (self.next_tid + 1) % 20
                    self.demands.append((ep, demand))
                if (self.get("o_c_valid") & self.get("i_c_ready")) & (1 << ep):
                    c = (self.get("o_c") >> (ep * (self.p + 18))) & (
                        (1 << (self.p + 18)) - 1
                    )
                    done = unpack(c, (9, 6, self.p, 2, 1))
                    assert ep in self.active, ("unsolicited C", ep, done)
                    owner = self.active[ep]
                    assert not owner.completed and done == owner.expected_c, (
                        done,
                        owner,
                    )
                    owner.completed = True
                    self.completions.append((ep, done))
            if self.get("store_pop"):
                self.installs.append(self.get("pending_addr_q"))
            await super().tick()

    async def reset(self) -> None:
        """Reset records and endpoints, then enable independent D and C service."""
        await super().reset()
        self.active.clear()
        self.expected_errors.clear()
        self.demands.clear()
        self.completions.clear()
        self.installs.clear()
        self.read_results.clear()
        self.accesses = self.hits = self.misses = self.combined = 0
        endpoints = (1 << len(self.dut.o_d_valid)) - 1
        await self.set(i_d_ready=endpoints, i_c_ready=endpoints, i_read_ready=1)

    async def issued(self, address: int) -> tuple[int, tuple]:
        """Wait for a request for the specified sector."""
        for _ in range(200):
            for ep, owner in self.active.items():
                if owner.demand[2] == address:
                    return ep, owner.demand
            await self.tick()
        raise AssertionError(f"no acquisition for {address:#x}: {self.demands}")

    async def grant(
        self,
        address: int,
        data: int = 0,
        error: bool = False,
        *,
        opcode: int = 1,
        shared: bool = False,
    ) -> None:
        """Grant exactly one live acquisition of the expected kind."""
        ep, demand = await self.issued(address)
        owner = self.active[ep]
        assert demand[0] == opcode and owner.expected_c is None, owner
        # Reads and LR can get Shared instead of Exclusive. A successful
        # home SC gets Modified and completes only after its tagged write.
        assert not shared or opcode in (0, 2)
        grant = 0 if shared else {0: 1, 1: 2, 2: 1, 4: 2, 10: 6}[opcode]
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, grant),
                (9, ep << 1),
                (6, owner.tid),
                (self.p, address),
                (256, data),
                (1, error),
                (CTAG_BITS, 0),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)
        owner.expected_c = (
            ep << 1,
            owner.tid,
            address,
            2 if error else 0,
            int(opcode in (1, 4, 10) and not error),
        )

    async def release(self, address: int, *, immediate: bool = False) -> None:
        """Require the bound generation's C and return its exact key on U."""
        ep, _ = await self.issued(address)
        owner = self.active[ep]
        for _ in range(200):
            if owner.completed:
                break
            assert not immediate
            await self.tick()
        else:
            raise AssertionError(f"no C for {address:#x}")
        await self.set(
            i_u_valid=1, i_u=pack((9, ep << 1), (6, owner.tid), (self.p, address))
        )
        if immediate:
            assert self.get("o_u_ready")
        await self.wait("o_u_ready")
        await self.tick()
        await self.set(i_u_valid=0)
        del self.active[ep]


@cocotb.test()
async def resident_word_passes_disjoint_stores(dut: Any) -> None:
    """Check one hit past two records and wait for all overlapping stores."""
    b = Stream(dut)
    await b.reset()
    hot, head, other = 0x80000020, 0x80000100, 0x80000140
    initial = 0x11223344_55667788
    await store(b, hot, initial)
    await b.grant(hot)
    await b.release(hot)
    await store(b, head, 1)
    await b.issued(head)
    # Delay the head grant to keep both hot records active. A single
    # written byte occupies its whole word. The last record must also
    # block the upper half of a doubleword read at hot + 8.
    await store(b, hot, 0xCC, mask=1)
    await store(b, other, 2)
    await store(b, hot + 8, 0xDD << 56, mask=0x80)
    await b.issued(other)
    # The missing head and three scattered successors stop new drains,
    # while the disjoint word can still hit beside the two hot records.
    assert b.get("store_count") == 4 and b.get("pending_miss_q")
    assert not b.get("o_store_ready")
    for slot, (offset, size) in enumerate(((1, 0), (0, 3), (8, 3), (4, 2))):
        await b.set(
            i_read_valid=1,
            i_read_kind=0,
            i_read_id=slot,
            i_read_size=size,
            i_address=hot + offset,
        )
        await b.tick()
    await b.set(i_read_valid=0)
    await b.tick(20)
    assert b.read_results == [(3, initial, 0)]
    assert not b.get("o_store_ready")
    await b.grant(head)
    await b.grant(other)
    await b.release(head)
    await b.release(other)
    await b.tick(80)
    assert b.installs == [hot, head, hot, other, hot]
    assert b.get("o_store_ready") and not b.get("o_pending_store")
    assert sorted(b.read_results[1:]) == [
        (0, 0x11223344_556677CC, 0),
        (1, 0x11223344_556677CC, 0),
        (2, 0xDD << 56, 0),
    ]


@cocotb.test()
async def reverse_grants_combine_and_install_in_order(dut: Any) -> None:
    """Hold a younger grant while every accepted byte stays under a sector hold."""
    b = Stream(dut)
    await b.reset()
    a, c = 0x80000000, 0x80000040
    await store(b, a, 0x1234)
    await b.issued(a)
    for offset in range(0, 32, 8):
        await store(b, c + offset, 0x1111111111111111 * (offset // 8 + 1))
    ep_a, _ = await b.issued(a)
    ep_c, _ = await b.issued(c)
    assert ep_a == 0 and ep_c != 0
    assert b.get("store_count") == 2
    assert b.acknowledged == 5
    assert (b.accesses, b.hits, b.misses, b.combined) == (5, 3, 2, 3)
    await b.grant(c)
    await b.tick(20)
    assert b.installs == [] and b.completions == []
    assert b.get("o_block_valid").bit_count() == 2
    await b.grant(a)
    await b.wait("o_pending_store", 0)
    await b.tick(5)
    assert b.installs == [a, c]
    assert [entry[1][2] for entry in b.completions] == [a, c]
    assert b.acknowledged == 5
    # Keep endpoint 0's U delayed across circular record reuse on an M hit.
    await b.release(c)
    for index in range(24):
        await store(b, c + 8 * (index % 4), index + 1)
        await b.wait("o_pending_store", 0)
    assert b.get("live") & 1
    await b.release(a)
    expected = sum((21 + word) << (64 * word) for word in range(4))
    assert await collect_modified(b, c) == expected
    assert not b.get("o_fatal")


@cocotb.test()
async def cbo_zero_twin_preserves_buffered_load_grant(dut: Any) -> None:
    """Keep another endpoint's grant until both zero sectors have installed."""
    b = Stream(dut)
    await b.reset()
    block, load = 0x80000000, 0x80000040
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(
        i_address=block,
        i_write_mask=255,
        i_write_data=0,
        i_write_zero=1,
        i_write_tag=5,
    )
    await b.tick()
    await b.set(i_write_mask=0, i_write_zero=0)
    zero_ep, zero_demand = await b.issued(block)
    assert zero_demand[0] == 10, "The lower record must acquire with GetMZero"
    await b.set(i_address=load, i_read_valid=1, i_read_id=3)
    await b.tick()
    await b.set(i_read_valid=0)
    load_ep, _ = await b.issued(load)
    assert load_ep != zero_ep
    await b.grant(block, opcode=10)
    # Buffer the load grant during the lower sector's lookup. It is already
    # offered by its endpoint when Idle next selects the owed upper sector.
    value = 0x123456789ABCDEF0
    await b.grant(load, value, opcode=0)
    await b.wait("twin_fill_q")
    assert b.get("ep_grant_valid") & (1 << load_ep)
    assert not b.get("ep_grant_ready"), "An owed twin must hold every grant"
    await b.wait("o_pending_store", 0)
    await b.release(block)
    await b.release(load)
    await b.tick(5)
    assert b.installs == [block, block + 32]
    assert b.read_results == [(3, value, 0)], "The held grant must answer exactly once"
    assert not b.get("live") and not b.get("o_fatal")


@cocotb.test()
async def cbo_zero_twin_preserves_endpoint_zero_failure(dut: Any) -> None:
    """Hold an endpoint-zero LR error while a borrowed zero grant owes its twin."""
    b = Stream(dut)
    await b.reset()
    first, block, load = 0x80000000, 0x80000040, 0x80000080
    await store(b, first, 0x1234)
    await b.issued(first)
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(
        i_address=block,
        i_write_mask=255,
        i_write_data=0,
        i_write_zero=1,
        i_write_tag=5,
    )
    await b.tick()
    await b.set(i_write_mask=0, i_write_zero=0)
    zero_ep, zero_demand = await b.issued(block)
    assert zero_ep != 0 and zero_demand[0] == 10
    # Retire the older record and return its U, freeing endpoint zero for LR.
    # Keep the borrowed zero grant outstanding until that LR has acquired.
    await b.grant(first)
    await b.release(first)
    await b.set(
        i_address=load, i_read_valid=1, i_read_id=3, i_read_kind=1, i_read_size=3
    )
    await b.tick()
    await b.set(i_read_valid=0)
    load_ep, load_demand = await b.issued(load)
    assert load_ep == 0 and load_demand[0] == 2
    await b.grant(block, opcode=10)
    b.expected_errors.add(3)
    await b.grant(load, error=True, opcode=2)
    await b.wait("twin_fill_q")
    assert b.get("ep_grant_valid") & 1
    assert not b.get("zero_grant_failed"), (
        "Endpoint zero's failure must wait for the twin"
    )
    assert not b.get("done_q") and not b.get("ep_grant_ready")
    await b.wait("o_pending_store", 0)
    await b.release(block)
    await b.release(load)
    await b.tick(5)
    assert b.installs == [first, block, block + 32]
    assert b.read_results == [(3, 0, 1)]
    assert len([c for ep, c in b.completions if ep == 0 and c[2] == load]) == 1
    assert not b.get("live") and not b.get("o_fatal")


@cocotb.test()
async def same_sector_and_home_set_keep_older_records_first(dut: Any) -> None:
    """Exclude younger duplicate sectors and conflicting home rows."""
    # With two four-way home sets, bits 6 and 9 XOR: 0 and 0x240 collide.
    for younger in (0x80000000, 0x80000240):
        b = Stream(dut)
        await b.reset()
        a, c = 0x80000000, 0x80000040
        await store(b, a, 0xAA, 1)
        await b.issued(a)
        await store(b, c, 0xCC, 1)
        await b.issued(c)
        await store(b, younger + 8, 0xBB, 1)
        await b.tick(12)
        assert len(b.demands) == 2
        await b.grant(c)
        await b.grant(a)
        await b.release(c)
        await b.tick(12)
        if younger == a:
            await b.wait("o_pending_store", 0)
            assert len(b.demands) == 2
            await b.release(a)
            assert await collect_modified(b, a) == 0xAA | (0xBB << 64)
        else:
            assert len(b.demands) == 2
            await b.release(a)
            await b.issued(younger)
            await b.grant(younger)
            await b.release(younger)
            assert await collect_modified(b, younger) == 0xBB << 64
        assert b.installs == [a, c, younger]
        assert not b.get("o_fatal")


@cocotb.test()
async def queued_bytes_are_excluded_from_probe_replies(dut: Any) -> None:
    """Return installed bytes while a later store waits for permission."""
    b = Stream(dut)
    await b.reset()
    a, c = 0x80000000, 0x80000040
    await store(b, c, 0x1234)
    await b.grant(c)
    await b.release(c)
    assert await collect_modified(b, c) == 0x1234
    b.demands.clear()
    b.completions.clear()
    await store(b, a, 0x11)
    await b.issued(a)
    await store(b, c, 0x5678)
    await b.issued(c)
    await b.set(
        i_p_valid=1,
        i_p=pack(
            (2, 0), (6, 3), (1, 0), (b.p, c), (2, 2), (2, 0), (9, 0), (5, 0), (3, 0)
        ),
    )
    await b.wait("o_p_ready")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[0] == 0 and reply[7] == 0
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    await b.grant(c, 0x1234)
    await b.tick(8)
    assert b.installs == [c]
    await b.grant(a)
    await b.release(a)
    await b.release(c)
    assert await collect_modified(b, c) == 0x5678


@cocotb.test()
async def borrowed_store_error_has_no_read_or_completion(dut: Any) -> None:
    """Stop a failed committed store without read completion or error disposal."""
    b = Stream(dut)
    await b.reset()
    a, c = 0x80000000, 0x80000040
    await store(b, a, 1)
    await b.issued(a)
    await store(b, c, 2)
    await b.issued(c)
    await b.grant(c, error=True)
    await b.tick(8)
    assert not b.get("o_fatal")
    await b.grant(a)
    await b.wait("o_fatal")
    await b.tick(10)
    assert b.get("o_fatal_addr") == c
    assert not b.get("o_read_valid")
    assert b.installs == [a]
    assert all(entry[1][2] == a for entry in b.completions)


@cocotb.test()
async def lr_hits_and_atomics_wait_for_their_endpoints(dut: Any) -> None:
    """LR hits finish beside U waits; resident atomics wait for endpoint 0 only."""
    for sc, local in ((False, True), (True, True), (False, False), (True, False)):
        b = Stream(dut)
        await b.reset()
        a, c = 0x80000000, 0x80000040
        # A resident Modified target completes locally; another set misses.
        target = a if local else 0x80000080
        await store(b, a, 0x1234)
        await b.issued(a)
        await store(b, c, 0x5678)
        await b.issued(c)
        await b.grant(a)
        await b.grant(c)
        await b.wait("o_pending_store", 0)
        await b.set(
            i_read_valid=1, i_read_id=0, i_read_kind=1, i_address=a, i_read_ready=0
        )
        await b.tick()
        await b.set(i_read_valid=0)
        await b.wait("o_read_valid")
        assert b.get("o_read_data") == 0x1234 and len(b.demands) == 2
        await b.set(i_read_ready=1)
        await b.tick()
        if sc:
            await b.set(
                i_atomic_protected=1, i_sc_valid=1, i_sc_address=target, i_sc_size=3
            )
        else:
            await b.set(
                i_atomic_protected=1,
                i_read_valid=1,
                i_read_id=1,
                i_read_kind=2,
                i_address=target,
            )
            await b.tick()
            await b.set(i_read_valid=0)
        await b.tick(12)
        assert len(b.demands) == 2 and not b.get("o_sc_ready")
        assert not b.get("o_atomic_live")
        await b.release(a)
        if sc:
            await b.wait("o_sc_ready")
            await b.tick()
            await b.set(i_sc_valid=0)
        if local:
            # The borrowed endpoint still holds another sector.
            await b.wait("o_atomic_live")
            await b.tick(12)
            assert len(b.demands) == 2 and b.get("o_atomic_live")
            await b.release(c)
        else:
            await b.tick(12)
            assert len(b.demands) == 2
            await b.release(c)
            for _ in range(60):
                if len(b.demands) == 3:
                    break
                await b.tick()
            assert len(b.demands) == 3 and b.demands[2][1][2] == target
            assert b.get("o_atomic_live")
        assert not b.get("o_fatal")


@cocotb.test()
async def queued_predecessor_blocks_duplicate_lookahead(dut: Any) -> None:
    """Keep X2 behind unacquired X1 in H, X1, Y, X2 and preserve X1's bytes."""
    b = Stream(dut)
    await b.reset()
    h, x, y = 0x80000000, 0x80000040, 0x80000020
    await store(b, x, 0)
    await b.grant(x)
    await b.release(x)
    b.demands.clear()
    b.completions.clear()
    b.installs.clear()
    await store(b, h, 0x11, 1)
    await b.issued(h)
    records = len(dut.store_valid)
    await store(b, x, 0xAA, 1)
    x1 = (b.get("store_head_index") + 1) % records
    for _ in range(100):
        if b.get("store_checked_q") & (1 << x1):
            break
        await b.tick()
    else:
        raise AssertionError("X1 did not finish its resident lookahead")
    await store(b, y, 0xCC, 1)
    await store(b, x + 8, 0xBB, 1)
    await b.issued(y)
    assert b.get("store_count") == 4
    head = b.get("store_head_index")
    x1, x2 = (head + 1) % records, (head + 3) % records
    assert not b.get("store_acquired") & (1 << x1)
    assert b.get("look_blocked") & (1 << x2)
    assert [d[2] for _, d in b.demands] == [h, y]
    assert await collect_modified(b, x, invalidate=True) == 0
    await b.grant(y)
    await b.grant(h)
    await b.release(h)
    await b.issued(x)
    # The home image predates both partial stores to X.
    await b.grant(x, 0)
    await b.release(x)
    await b.release(y)
    await b.wait("o_pending_store", 0)
    assert b.installs == [h, x, y, x]
    assert len(b.demands) == 3
    assert await collect_modified(b, x) == 0xAA | (0xBB << 64)


@cocotb.test()
async def load_hits_allow_repeated_store_borrowing(dut: Any) -> None:
    """Issue another borrowed GetM while unrelated resident loads keep arriving."""
    b = Stream(dut)
    await b.reset()
    base = 0x80000000
    hot = base + 32
    await store(b, hot, 0xABC)
    await b.grant(hot)
    await b.release(hot)
    for address in (base, base + 64):
        await store(b, address, address)
        await b.issued(address)
    for address in (base, base + 64):
        await b.grant(address)
    for address in (base, base + 64):
        await b.release(address)
    head, tail = base + 256, base + 320
    await store(b, head, 1)
    await b.issued(head)
    active: set[int] = set()
    consumed = 0

    async def hit() -> None:
        nonlocal consumed
        free = next((slot for slot in range(8) if slot not in active), None)
        await b.set(
            i_address=hot,
            i_read_valid=int(free is not None),
            i_read_kind=0,
            i_read_id=free or 0,
            i_read_size=3,
        )
        if free is not None:
            active.add(free)
        await b.tick()
        for slot, value, error in b.read_results[consumed:]:
            assert slot in active and value == 0xABC and not error
            active.remove(slot)
        consumed = len(b.read_results)

    for _ in range(12):
        await hit()
    await b.set(i_read_valid=0)
    await store(b, tail, 2)
    for slot, value, error in b.read_results[consumed:]:
        assert slot in active and value == 0xABC and not error
        active.remove(slot)
    consumed = len(b.read_results)
    for _ in range(100):
        await hit()
    assert consumed > 10
    assert any(ep != 0 and demand[2] == tail for ep, demand in b.demands)
    assert sum(demand[0] == 0 for _, demand in b.demands) == 0
    await b.set(i_read_valid=0)
    await b.grant(tail)
    await b.grant(head)
    await b.release(head)
    await b.release(tail)
    await b.wait("o_pending_store", 0)


@cocotb.test()
async def waiting_load_miss_keeps_its_allocation_turn(dut: Any) -> None:
    """Keep a borrowed store behind a known miss while resident hits are served."""
    b = Stream(dut)
    await b.reset()
    base = 0x80000000
    hot, load, miss = base + 160, base + 128, base + 224
    await store(b, hot, 0xABC)
    await b.grant(hot)
    await b.release(hot)
    await b.set(
        i_read_valid=1, i_read_id=0, i_read_kind=0, i_read_size=3, i_address=load
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.issued(load)
    for address in (base, base + 64):
        await store(b, address, address)
        await b.issued(address)
    await b.set(i_read_valid=1, i_read_id=7, i_address=miss)
    await b.tick()
    await b.set(i_read_valid=0)
    for _ in range(100):
        if b.get("rd_miss_q") & 128:
            break
        await b.tick()
    assert b.get("rd_miss_q") & 128
    for address in (base + 32, base + 96):
        await store(b, address, address)
    await b.grant(base + 64)
    await b.grant(base)
    for _ in range(100):
        if b.installs[-2:] == [base, base + 64]:
            break
        await b.tick()
    assert b.installs[-2:] == [base, base + 64]
    active: set[int] = set()
    consumed = len(b.read_results)
    accepted_hits = 0

    async def hit() -> None:
        nonlocal consumed, accepted_hits
        free = next((slot for slot in range(1, 7) if slot not in active), None)
        await b.set(
            i_read_valid=int(free is not None), i_read_id=free or 1, i_address=hot
        )
        if free is not None:
            active.add(free)
            accepted_hits += 1
        await b.tick()
        for slot, value, error in b.read_results[consumed:]:
            assert slot in active and value == 0xABC and not error
            active.remove(slot)
        consumed = len(b.read_results)

    for _ in range(30):
        await hit()
    await b.set(i_read_valid=0)
    assert consumed > 0
    # Endpoint 0 and the other load keep their identities through this release.
    await b.release(base + 64)
    for _ in range(100):
        await hit()
        following = [d[2] for _, d in b.demands if d[2] in (miss, base + 96)]
        if following:
            assert following[0] == miss
            break
    else:
        raise AssertionError("the waiting load miss received no allocation")
    await b.set(i_read_valid=0)
    for address in (load, miss):
        await b.grant(address, opcode=0)
        await b.release(address)
    ep, _ = await b.issued(base + 96)
    assert ep != 0
    await b.release(base)
    for address in (base + 32, base + 96):
        await b.grant(address)
    for address in (base + 32, base + 96):
        await b.release(address)
    await b.wait("o_pending_store", 0)
    await b.wait("live", 0)
    await b.wait("rd_valid_q", 0)
    await b.tick(2)
    assert (b.accesses, b.hits, b.misses) == (7 + accepted_hits, accepted_hits, 7)
    assert not b.get("o_fatal")


@cocotb.test()
async def head_lookup_preserves_lookahead_allocation_turn(dut: Any) -> None:
    """Place a borrowed store between two misses across a head-store lookup."""
    b = Stream(dut)
    await b.reset()
    base = 0x80000000
    resident, first, second = base + 128, base + 224, base + 192
    await b.set(
        i_read_valid=1, i_read_id=0, i_read_kind=0, i_read_size=3, i_address=resident
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.issued(resident)
    for address in (base, base + 64):
        await store(b, address, address)
        await b.issued(address)
    for address in (resident, base, base + 64):
        await b.grant(address, opcode=0 if address == resident else 1)
    for _ in range(100):
        if len(b.completions) == 3:
            break
        await b.tick()
    assert len(b.completions) == 3
    for address in (base + 32, base + 96):
        await store(b, address, address)
    for slot, address in ((6, first), (7, second)):
        await b.set(i_read_valid=1, i_read_id=slot, i_address=address)
        await b.tick()
    await b.set(i_read_valid=0)
    for _ in range(100):
        if b.get("rd_miss_q") & 192 == 192 and b.get("pending_miss_q"):
            break
        await b.tick()
    assert b.get("rd_miss_q") & 192 == 192 and b.get("pending_miss_q")
    await b.release(base + 64)
    for _ in range(100):
        if b.get("operation_q") == 0 and b.get("phase_q") == 1:
            break
        await b.tick()
    assert b.get("selected_read_q") == 6
    await b.release(resident)
    for _ in range(100):
        if b.get("ep_request_valid"):
            break
        await b.tick()
    assert b.get("acq_ep_q") == 1 and b.get("selected_read_q") == 6
    await b.release(base, immediate=True)
    for _ in range(100):
        await b.tick()
        following = [d[2] for _, d in b.demands if d[2] in (second, base + 96)]
        if following:
            assert following[0] == base + 96
            break
    else:
        raise AssertionError("lookahead received no allocation after the load")
    await b.grant(base + 96)
    await b.grant(base + 32)
    for address in (base + 32, base + 96):
        await b.release(address)
    await b.grant(first, opcode=0)
    await b.release(first)
    await b.grant(second, opcode=0)
    await b.release(second)
    await b.wait("o_pending_store", 0)
    await b.wait("live", 0)
    assert b.installs == [base, base + 64, base + 32, base + 96]
    assert not b.get("o_fatal")


@cocotb.test()
async def store_hits_cannot_displace_a_yielded_miss(dut: Any) -> None:
    """Reserve lookahead service under replenishment and cancel it for drains."""
    for drain in ("read", "sc", "maintenance"):
        b = Stream(dut)
        await b.reset()
        a, c, miss = 0x80000000, 0x80000040, 0x80000080
        for address in (a, c):
            await store(b, address, 0xABC)
            await b.grant(address)
            await b.release(address)
        await b.set(
            i_p_valid=1,
            i_p=pack(
                (2, 0),
                (6, 3),
                (1, 0),
                (b.p, a + 384),
                (2, 0),
                (2, 0),
                (9, 0),
                (5, 0),
                (3, 0),
            ),
        )
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        await b.wait("o_r_valid")
        for address in (a, c):
            await store(b, address, 0xABC)
        await b.set(
            i_read_valid=1, i_read_kind=0, i_read_id=0, i_read_size=3, i_address=miss
        )
        await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(8)
        assert b.get("look_available") and not b.get("look_read_turn_q")
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0)
        offer, address, reserved = False, a, False
        for _ in range(400):
            if b.get("look_priority_q"):
                reserved = True
                if drain == "sc":
                    await b.set(
                        i_sc_valid=1, i_atomic_protected=1, i_sc_address=a, i_sc_size=3
                    )
                elif drain == "maintenance":
                    await b.set(i_maint_valid=1)
            await b.set(
                i_write_mask=255 if offer else 0, i_address=address, i_write_data=0xABC
            )
            launch = (
                drain == "read"
                and b.get("operation_q") == 1
                and b.get("phase_q") == 1
                and b.get("store_count") <= 2
                and bool(b.get("o_store_ready"))
            )
            await b.tick()
            if offer:
                address = c if address == a else a
            offer = launch
            if drain == "read" and any(d[2] == miss for _, d in b.demands):
                break
            if drain != "read" and reserved and not b.get("o_pending_store"):
                break
        else:
            raise AssertionError(f"{drain} made no progress through store hits")
        await b.set(i_write_mask=0)
        assert reserved and not b.get("look_priority_q")
        if drain == "read":
            await b.grant(miss, opcode=0)
            await b.release(miss)
            await b.wait("o_pending_store", 0)
            await b.wait("live", 0)
        elif drain == "sc":
            await b.wait("o_sc_ready")
        assert not b.get("o_fatal")


@cocotb.test()
async def completed_load_grant_supplies_the_read_turn(dut: Any) -> None:
    """Check load-grant read service between resident store installations."""
    for dirty in (False, True):
        b = Stream(dut)
        await b.reset()
        a, c, hot, miss = 0x80000000, 0x80000040, 0x80000060, 0x80000020
        warm = (a, c, hot, a + 160, a + 288, a + 416, a + 544) if dirty else (a, c, hot)
        for address in warm:
            await store(b, address, 0xABC)
            await b.grant(address)
            await b.release(address)
        await b.set(
            i_read_valid=1, i_read_id=0, i_read_kind=0, i_read_size=3, i_address=miss
        )
        await b.tick()
        await b.set(i_read_valid=0)
        await b.issued(miss)
        await b.set(
            i_p_valid=1,
            i_p=pack(
                (2, 0),
                (6, 3),
                (1, 0),
                (b.p, a + 384),
                (2, 0),
                (2, 0),
                (9, 0),
                (5, 0),
                (3, 0),
            ),
        )
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        await b.wait("o_r_valid")
        await store(b, a, 0x111)
        await store(b, c, 0x222)
        await b.set(
            i_read_valid=1, i_read_id=1, i_read_kind=0, i_read_size=3, i_address=hot
        )
        await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(4)
        assert b.get("rd_candidate") and not b.get("store_read_turn_q")
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0)
        for _ in range(200):
            if b.get("phase_q") == 1 and b.get("operation_q") == 1:
                break
            await b.tick()
        else:
            raise AssertionError("first resident store was not selected")
        assert b.get("lookup_addr_q") == a
        first_install = len(b.installs)
        await b.grant(miss, 0xBEEF, opcode=0)
        grant_selected = grant_completed = False
        next_store = last_store = hit_completed = froze = False
        for _ in range(200):
            # The grant answers its load in its first Lookup cycle, or in the
            # LookupWait cycle it launches into from Idle (GRANT_LAUNCH), which
            # discharges the read turn before the victim freezes.
            if b.get("phase_q") == 4 and b.get("operation_q") == 2:
                assert grant_completed
                froze = True
            if (
                b.get("phase_q") in (1, 2)
                and b.get("operation_q") == 2
                and not grant_selected
            ):
                assert b.get("read_owed_q") and b.get("rd_candidate")
                assert not b.get("selected_grant_store")
                grant_selected = True
            if b.get("operation_q") == 2 and grant_selected and not grant_completed:
                assert b.get("read_owed_q")
            fill = bool(b.get("read_fill"))
            if fill:
                assert grant_selected
                grant_completed = True
            if b.get("completed_read_selection") and b.get("operation_q") == 0:
                hit_completed = True
            # The waiting head can launch on the read fill's commit edge.
            if b.get("next_store_q") or (
                b.get("phase_q") == 1 and b.get("operation_q") == 1
            ):
                if not next_store:
                    assert (
                        grant_completed and not hit_completed and b.get("rd_candidate")
                    )
                    assert b.get("lookup_addr_q") == c
                    next_store = True
                    await store(b, a, 0x333)
                else:
                    assert hit_completed and b.get("lookup_addr_q") == a
                    last_store = True
            await b.tick()
            if fill:
                assert not b.get("read_owed_q")
            if last_store and len(b.read_results) == 2 and not b.get("o_pending_store"):
                break
        else:
            raise AssertionError("read grant, store and waiting hit did not finish")
        assert grant_selected and grant_completed and next_store and last_store
        assert froze == dirty
        assert b.installs[first_install:] == [a, c, a]
        assert sorted(b.read_results) == [(0, 0xBEEF, 0), (1, 0xABC, 0)]
        await b.release(miss)
        assert await collect_modified(b, a) == 0x333
        assert await collect_modified(b, c) == 0x222
        assert not b.get("o_fatal")


CREDIT_BASE = 0x80000000
# The credit-wait tests' head store misses in set 0; CREDIT_OTHER is in
# another set and another home set.
CREDIT_HEAD, CREDIT_OTHER = CREDIT_BASE + 6 * 128, CREDIT_BASE + 0x20


async def fill_write_back_slots(b: Stream) -> list[tuple]:
    """Leave both write-back slots live, unacknowledged, behind a full set 0."""
    # Six sectors compete for the four ways of set 0: the last two installs
    # evict dirty sectors, so both write-back slots are live until their acks.
    for index in range(6):
        address = CREDIT_BASE + index * 128
        await store(b, address, 0x1000 + index)
        await b.grant(address)
        await b.release(address)
    puts = []
    for _ in range(2):
        await b.wait("o_w_valid")
        puts.append(unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS)))
        await b.set(i_w_ready=1)
        await b.tick()
        await b.set(i_w_ready=0)
    assert b.get("wb_live") == 3
    return puts


def assert_unacquired(b: Stream, address: int, issued: int) -> None:
    """Check that a waiting store has neither a request nor a reserved slot."""
    assert not any(d[2] == address for _, d in b.demands[issued:]), b.demands[issued:]
    assert not b.get("wb_reserved_q")


async def enter_credit_wait(b: Stream, data: int) -> int:
    """Queue the head store and wait until it holds in Acquire without credit."""
    issued = len(b.demands)
    await store(b, CREDIT_HEAD, data)
    for _ in range(40):
        if b.get("ep0_credit_wait"):
            break
        await b.tick()
    else:
        raise AssertionError("the head store did not wait for write-back credit")
    assert b.get("phase_q") == 3 and b.get("operation_q") == 1
    # With nothing else to do, the wait holds without a request.
    for _ in range(8):
        assert b.get("ep0_credit_wait")
        assert_unacquired(b, CREDIT_HEAD, issued)
        await b.tick()
    return issued


async def acknowledge(b: Stream, put: tuple) -> None:
    """Return one write-back acknowledgement."""
    await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)


async def complete_head(b: Stream, data: int) -> None:
    """Grant the head store on endpoint 0 and check it installs its bytes."""
    ep, demand = await b.issued(CREDIT_HEAD)
    assert ep == 0 and demand[0] == 1
    completed = len(b.completions)
    await b.grant(CREDIT_HEAD)
    # The installation evicts a sector of set 0; acknowledge its put.
    for _ in range(200):
        if b.get("o_w_valid"):
            put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
            await b.set(i_w_ready=1)
            await b.tick()
            await b.set(i_w_ready=0)
            await acknowledge(b, put)
            continue
        if (
            any(c[0] == demand[1] for _, c in b.completions[completed:])
            and b.installs[-1] == CREDIT_HEAD
            and not b.get("wb_live")
        ):
            break
        await b.tick()
    else:
        raise AssertionError("the head store did not complete")
    await b.release(CREDIT_HEAD)
    await b.wait("o_pending_store", 0)
    assert await collect_modified(b, CREDIT_HEAD) == data
    assert not b.get("wb_live") and not b.get("o_fatal")


@cocotb.test()
async def credit_blocked_head_store_acquires_before_lookahead(dut: Any) -> None:
    """Keep a head store's miss while it waits for endpoint 0's write-back credit."""
    b = Stream(dut)
    await b.reset()
    puts = await fill_write_back_slots(b)
    # The head misses in set 0 without credit. The younger store is in
    # another set and another home set, so lookahead could acquire it.
    head, younger = CREDIT_HEAD, CREDIT_OTHER
    await store(b, head, 0x66)
    await store(b, younger, 0x77)
    issued = len(b.demands)
    await b.tick(40)
    assert len(b.demands) == issued, b.demands[issued:]
    # One acknowledgement returns the credit: the head acquires at once, on
    # endpoint 0 and ahead of the younger store, without a second lookup.
    await acknowledge(b, puts[0])
    for _ in range(4):
        if len(b.demands) > issued:
            break
        await b.tick()
    assert len(b.demands) == issued + 1, b.demands[issued:]
    assert b.demands[issued][0] == 0 and b.demands[issued][1][2] == head
    await b.issued(younger)
    assert b.demands[issued + 1][0] != 0
    await acknowledge(b, puts[1])
    await b.grant(head)
    await b.grant(younger)
    # The head's installation evicts a third dirty sector.
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(i_w_ready=0, i_wa_valid=1, i_wa=put_ack(b, put, False))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    await b.release(head)
    await b.release(younger)
    await b.wait("o_pending_store", 0)
    assert b.installs[-2:] == [head, younger]
    assert await collect_modified(b, head) == 0x66
    assert await collect_modified(b, younger) == 0x77
    assert not b.get("wb_live") and not b.get("o_fatal")


def probe_packet(b: Stream, address: int) -> int:
    """Pack an ordinary downgrade probe."""
    return pack(
        (2, 0), (6, 1), (1, 0), (b.p, address), (2, 0), (2, 2), (9, 0), (5, 0), (3, 0)
    )


async def probe_during_credit_wait(dut: Any, coincident: bool) -> None:
    """Offer a probe to a dirty sector while the head store waits for credit."""
    b = Stream(dut)
    await b.reset()
    puts = await fill_write_back_slots(b)
    issued = await enter_credit_wait(b, 0x66)
    resident = CREDIT_BASE + 5 * 128
    await b.set(
        i_p_valid=1,
        i_p=probe_packet(b, resident),
        i_cut_admit_ready=1,
        i_cut_admit_clean=1,
    )
    if coincident:
        # The first acknowledgement returns the credit on the probe's first
        # edge, while the head store still waits in Acquire.
        await b.set(i_wa_valid=1, i_wa=put_ack(b, puts.pop(0), False))
        assert b.get("ep0_credit_wait") and b.get("o_wa_ready")
        await b.tick()
        await b.set(i_wa_valid=0)
    for _ in range(20):
        if b.get("o_p_ready"):
            break
        assert_unacquired(b, CREDIT_HEAD, issued)
        await b.tick()
    else:
        raise AssertionError("the probe was not taken during the credit wait")
    # The probe is taken before the head store asks for anything.
    assert_unacquired(b, CREDIT_HEAD, issued)
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[4] == resident and reply[7] == 1 and reply[8] == 0x1005
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    if not coincident:
        # Without credit the head store waits again.
        await b.tick(8)
        assert_unacquired(b, CREDIT_HEAD, issued)
    for put in puts:
        await acknowledge(b, put)
    await complete_head(b, 0x66)


@cocotb.test()
async def credit_wait_ends_for_a_probe(dut: Any) -> None:
    """Serve a probe that arrives during a head store's credit wait."""
    await probe_during_credit_wait(dut, coincident=False)


@cocotb.test()
async def credit_wait_ends_for_a_probe_on_the_ack_edge(dut: Any) -> None:
    """Serve a probe first when it arrives on the edge that returns credit."""
    await probe_during_credit_wait(dut, coincident=True)


@cocotb.test()
async def credit_wait_ends_for_a_read_demand(dut: Any) -> None:
    """Let a load miss acquire its endpoint during a head store's credit wait."""
    b = Stream(dut)
    await b.reset()
    puts = await fill_write_back_slots(b)
    issued = await enter_credit_wait(b, 0x66)
    # With no probe or grant offered, only the registered read demand can
    # end the wait.
    await b.set(
        i_read_valid=1,
        i_read_id=2,
        i_read_kind=0,
        i_read_size=3,
        i_address=CREDIT_OTHER,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    for _ in range(40):
        if any(d[2] == CREDIT_OTHER for _, d in b.demands[issued:]):
            break
        assert_unacquired(b, CREDIT_HEAD, issued)
        await b.tick()
    else:
        raise AssertionError("the load miss was not served during the credit wait")
    ep, _ = await b.issued(CREDIT_OTHER)
    assert ep != 0
    await b.tick(8)
    assert_unacquired(b, CREDIT_HEAD, issued)
    # Both acknowledgements return before either grant, so the load grant
    # never needs the slot the head store reserves.
    for put in puts:
        await acknowledge(b, put)
    await b.issued(CREDIT_HEAD)
    await b.grant(CREDIT_OTHER, 0xBEEF, opcode=0)
    await b.release(CREDIT_OTHER)
    assert b.read_results == [(2, 0xBEEF, 0)]
    await complete_head(b, 0x66)


@cocotb.test()
async def credit_wait_ends_for_a_load_grant_on_the_ack_edge(dut: Any) -> None:
    """Install a waiting load grant first when an ack makes it selectable."""
    b = Stream(dut)
    await b.reset()
    puts = await fill_write_back_slots(b)
    await b.set(
        i_read_valid=1,
        i_read_id=2,
        i_read_kind=0,
        i_read_size=3,
        i_address=CREDIT_OTHER,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    ep, _ = await b.issued(CREDIT_OTHER)
    assert ep != 0
    issued = await enter_credit_wait(b, 0x66)
    # The load grant arrives during the wait. With both slots live it cannot
    # be selected; while it waits, a freed slot goes to it, not endpoint 0.
    await b.grant(CREDIT_OTHER, 0xBEEF, opcode=0)
    for _ in range(8):
        assert b.get("ep0_credit_wait") and not b.get("grant_valid")
        assert_unacquired(b, CREDIT_HEAD, issued)
        await b.tick()
    assert not b.read_results
    # One acknowledgement frees a slot on its edge: the grant becomes
    # selectable while endpoint 0 still lacks credit, so the grant (not the
    # registered read demand, one cycle later) ends the wait and installs
    # before the head store asks for anything.
    await acknowledge(b, puts[0])
    assert b.get("ep0_credit_wait") and b.get("grant_valid")
    assert not b.get("read_waiting_q")
    for _ in range(40):
        if not b.get("ep_grant_valid") & (1 << ep):
            break
        assert_unacquired(b, CREDIT_HEAD, issued)
        await b.tick()
    else:
        raise AssertionError("the selectable load grant did not end the credit wait")
    # The installation returns endpoint 0's credit; until then the head store
    # asked for nothing.
    assert_unacquired(b, CREDIT_HEAD, issued)
    await b.issued(CREDIT_HEAD)
    await b.release(CREDIT_OTHER)
    assert b.read_results == [(2, 0xBEEF, 0)]
    await acknowledge(b, puts[1])
    await complete_head(b, 0x66)


class CreditWatch(Stream):
    """Count credit-wait cycles and head lookups a waiting load grant left without credit."""

    def __init__(self, dut: Any) -> None:
        """Start both counts at zero."""
        super().__init__(dut)
        self.credit_waits = 0
        self.held_for_grant = 0

    async def tick(self, count: int = 1) -> None:
        """Sample the wait and the head's lookup outcome before each edge."""
        for _ in range(count):
            self.credit_waits += self.get("ep0_credit_wait")
            if (
                self.get("phase_q") == 2
                and self.get("operation_q") == 1
                and self.get("array_valid")
                and not self.get("ep0_wb_ok")
                and self.get("wb_free")
                and self.get("load_grant_waiting")
            ):
                self.held_for_grant += 1
            await super().tick()


@cocotb.test()
async def head_store_leaves_a_free_slot_to_a_waiting_load_grant(dut: Any) -> None:
    """Return a head store to Idle while a waiting load grant holds the free slot."""
    b = CreditWatch(dut)
    await b.reset()
    # Five sectors in set 0: the fifth install evicts a dirty sector, so one
    # write-back slot is live and the other is free.
    for index in range(5):
        address = CREDIT_BASE + index * 128
        await store(b, address, 0x1000 + index)
        await b.grant(address)
        await b.release(address)
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(i_w_ready=0)
    assert b.get("wb_live").bit_count() == 1 and b.get("wb_free")
    await b.set(
        i_read_valid=1,
        i_read_id=2,
        i_read_kind=0,
        i_read_size=3,
        i_address=CREDIT_OTHER,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    ep, _ = await b.issued(CREDIT_OTHER)
    assert ep != 0
    # The load grant arrives while the head store looks up, so the head's
    # miss finds the free slot held for that grant and no credit for
    # endpoint 0. The head returns to Idle instead of waiting in Acquire.
    await store(b, CREDIT_HEAD, 0x66)
    for _ in range(40):
        if b.get("phase_q") == 1 and b.get("operation_q") == 1:
            break
        await b.tick()
    else:
        raise AssertionError("the head store did not look up")
    await b.grant(CREDIT_OTHER, 0xBEEF, opcode=0)
    head_ep, _ = await b.issued(CREDIT_HEAD)
    assert head_ep == 0
    assert b.held_for_grant and not b.credit_waits
    # The load grant installed first and answered its read.
    assert b.read_results == [(2, 0xBEEF, 0)]
    await b.release(CREDIT_OTHER)
    await acknowledge(b, put)
    await complete_head(b, 0x66)
    assert not b.credit_waits
