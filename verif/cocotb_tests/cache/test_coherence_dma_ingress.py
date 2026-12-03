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

"""Check DMA queue ownership against independently delayed home responses."""

from collections import deque
from dataclasses import dataclass
import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


@dataclass
class Request:
    """Save one generation of an opaque ID, including its independent home result."""

    ident: int
    address: int
    write: bool
    non_alloc: int
    mask: int
    data: int
    tid: int
    result: int
    error: int = 0
    sent: bool = False
    grant: int | None = None
    completed: bool = False
    released: bool = False
    response: tuple[int, int, int] | None = None


class Ingress:
    """Step the line requester and home without sharing transaction identities."""

    def __init__(self, dut: Any) -> None:
        """Use high addresses and four-bit IDs on the elaborated interface."""
        self.dut = dut
        self.p = len(dut.i_req_addr)
        self.base = (1 << (self.p - 1)) + 0x100
        self.rng = random.Random(91837)
        self.edge = 0
        self.issue: deque[Request] = deque()
        self.live: dict[int, Request] = {}
        self.history: list[Request] = []
        self.responses: list[tuple[int, int, int]] = []
        self.completions: list[tuple[int, ...]] = []

    def get(self, name: str) -> int:
        """Read a signal after combinational settlement."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Drive inputs between rising edges."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    def sample(self) -> None:
        """Match every handshake and pulse to its live request, even during waits."""
        d_valid = self.get("o_d_valid")
        if not self.get("i_fatal_stop"):
            assert d_valid == bool(self.issue), self.issue
        if d_valid:
            assert self.issue, "demand with no queued owner"
            r = self.issue[0]
            expected = pack(
                (4, 8 if r.write else 7),
                (9, self.q(r.ident)),
                (self.p, r.address),
                (5, 0),
                (3, 5),
                (32, r.mask),
                (1, 0),
                (1, r.non_alloc),
                (1, 0),
                (256, r.data),
                (CTAG_BITS, 0),
            )
            assert self.get("o_d") == expected, r
            if self.get("i_d_ready"):
                self.issue.popleft()
                r.sent = True
        due = {i for i, r in self.live.items() if r.released}
        early = {
            i
            for i, r in self.live.items()
            if not r.write
            and r.grant is not None
            and self.edge >= r.grant + 2
            and r.response is None
        }
        assert self.get("o_resp_valid") == bool(due or early), (self.edge, due, early)
        if self.get("o_resp_valid"):
            ident = self.get("o_resp_id")
            assert ident in (due or early), (ident, due, early)
            r = self.live[ident]
            assert r.response is None
            data = self.get("o_resp_data")
            error = self.get("o_resp_error")
            assert error == r.error
            if not r.write and not r.error:
                assert data == r.result
            else:
                # Additional implementation property (coherence_dma_ingress):
                # even an ack or error forwards the G bits through the register.
                assert data == r.result, "G payload forwarding"
            r.response = (ident, data, error)
            self.responses.append(r.response)
            if r.released:
                del self.live[ident]
        if self.get("i_u_valid") and self.get("o_u_ready"):
            q, tid, address = unpack(self.get("i_u"), (9, 6, self.p))
            r = self.live[q >> 1 & 15]
            assert r.completed and not r.released
            assert (q, tid, address) == (self.q(r.ident), r.tid, r.address)
            r.released = True
            if r.response is not None:
                del self.live[r.ident]
        if self.get("o_c_valid"):
            c = unpack(self.get("o_c"), (9, 6, self.p, 2, 1))
            r = self.live[c[0] >> 1 & 15]
            assert r.grant is not None and not r.completed
            assert c == (self.q(r.ident), r.tid, r.address, 2 if r.error else 0, 1)
            if self.get("i_c_ready"):
                self.completions.append(c)
                r.completed = True
        if self.get("i_g_valid") and self.get("o_g_ready"):
            g = unpack(self.get("i_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
            r = self.live[g[1] >> 1 & 15]
            assert r.sent and r.grant is None
            assert g == (
                4 if r.write else 3,
                self.q(r.ident),
                r.tid,
                r.address,
                r.result,
                r.error,
                0,
            )
            r.grant = self.edge

    async def tick(self, count: int = 1) -> None:
        """Advance bounded clock edges."""
        for _ in range(count):
            await self.set(i_clk=0)
            if not self.get("i_rst"):
                self.sample()
            self.edge += 1
            await self.set(i_clk=1)
            await self.set(i_clk=0)

    async def reset(self, cycles: int = 2) -> None:
        """Discard both requester and home ownership in one reset epoch."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.set(i_rst=1)
        await self.tick(cycles)
        await self.set(i_rst=0)
        self.issue.clear()
        self.live.clear()
        self.responses.clear()
        self.completions.clear()

    async def wait(self, signal: str, limit: int = 100) -> None:
        """Bound every local protocol wait."""
        for _ in range(limit):
            if self.get(signal):
                return
            await self.tick()
        raise AssertionError(f"{signal} did not progress")

    def q(self, ident: int) -> int:
        """Keep source and class separate from the opaque ingress identity."""
        return pack((2, 2), (2, 3), (4, ident), (1, 0))

    async def enqueue(self, ident: int, write: bool, non_alloc: int = 0) -> None:
        """Vary payload, sector and main tid independently of the opaque ID."""
        busy = {r.tid for r in self.live.values()}
        tid = self.rng.choice([i for i in range(20) if i not in busy])
        # Adjacent requests share sectors. Reuse rotates to a different group.
        sector = len(self.history) // 2
        r = Request(
            ident,
            self.base + sector * 32,
            write,
            non_alloc,
            self.rng.randrange(1, 1 << 32),
            self.rng.getrandbits(256),
            tid,
            self.rng.getrandbits(256),
        )
        await self.set(
            i_req_valid=1,
            i_req_id=ident,
            i_req_addr=r.address,
            i_req_write=int(write),
            i_req_data=r.data,
            i_req_mask=r.mask,
            i_req_non_alloc=non_alloc,
        )
        assert ident not in self.live and self.get("o_req_ready")
        await self.tick()
        self.live[ident] = r
        self.history.append(r)
        self.issue.append(r)
        await self.set(i_req_valid=0)

    async def demand(self, ident: int) -> None:
        """Stall D, checking valid and the entire oldest payload through fire."""
        assert self.issue[0].ident == ident
        for _ in range(3):
            assert self.get("o_d_valid")
            assert not self.get("o_resp_valid")
            await self.tick()
        await self.set(i_d_ready=1)
        assert self.get("o_d_valid")
        await self.tick()
        await self.set(i_d_ready=0)
        assert self.live[ident].sent

    def grant_packet(self, ident: int, error: int = 0) -> int:
        """Build G for this generation only."""
        r = self.live[ident]
        r.error = error
        return pack(
            (3, 4 if r.write else 3),
            (9, self.q(ident)),
            (6, r.tid),
            (self.p, r.address),
            (256, r.result),
            (1, error),
            (CTAG_BITS, 0),
        )

    def release_packet(self, ident: int) -> int:
        """Use the same home identity through U."""
        r = self.live[ident]
        return pack((9, self.q(ident)), (6, r.tid), (self.p, r.address))

    async def grant(self, ident: int, error: int = 0) -> None:
        """Reject a wrong identity and preserve a delayed valid grant."""
        r = self.live[ident]
        grant = self.grant_packet(ident, error)
        # A wrong ID or epoch names no slot. G and U match by identity; the
        # address is the home's contract, checked by the RTL's assertion. The
        # q field sits above the trailing tag, error, data, address and tid.
        q_lsb = CTAG_BITS + 1 + 256 + self.p + 6
        for bit in (q_lsb + 1, q_lsb):
            await self.set(i_g_valid=1, i_g=grant ^ (1 << bit))
            assert not self.get("o_g_ready")
            await self.tick()
            assert not self.get("o_c_valid")
        await self.set(i_g=grant)
        assert self.get("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)
        # The slot offers C from the cycle after its G.
        assert not self.get("o_c_valid") and not self.get("o_resp_valid")
        await self.tick()
        assert self.get("o_c_valid")
        expected = (
            self.q(ident),
            r.tid,
            r.address,
            2 if error else 0,
            1,
        )
        for cycle in range(4):
            assert self.get("o_c_valid")
            assert unpack(self.get("o_c"), (9, 6, self.p, 2, 1)) == expected
            # A read responds once its G data is held; a write waits for U.
            early = cycle == 0 and not r.write
            assert self.get("o_resp_valid") == int(early)
            if early:
                self.check_response(ident, error)
            await self.tick()

    def check_response(self, ident: int, error: int) -> None:
        """Check status on every line response and data on successful reads."""
        assert self.get("o_resp_id") == ident
        r = self.live[ident]
        if not r.write and not error:
            assert self.get("o_resp_data") == r.result
        assert self.get("o_resp_error") == error

    async def complete(self, ident: int, error: int = 0) -> None:
        """Require matching release before a write's response and any ID reuse."""
        await self.set(i_c_ready=1)
        await self.tick()
        await self.set(i_c_ready=0)
        r = self.live[ident]
        release = self.release_packet(ident)
        for bit in (self.p, self.p + 6 + 1, self.p + 6):
            await self.set(i_u_valid=1, i_u=release ^ (1 << bit))
            assert not self.get("o_u_ready")
            await self.tick()
            assert not self.get("o_resp_valid")
        await self.set(i_u_valid=0, i_u=release, i_req_id=ident)
        await self.tick(4)
        assert not self.get("o_req_ready") and not self.get("o_resp_valid")
        await self.set(i_u_valid=1)
        assert self.get("o_u_ready")
        await self.tick()
        await self.set(i_u_valid=0)
        if not r.write:
            # The read has responded, so its U frees the slot and its ID.
            assert self.get("o_req_ready") and not self.get("o_resp_valid")
            return
        assert self.get("o_resp_valid")
        self.check_response(ident, error)
        assert not self.get("o_req_ready")
        await self.tick()
        assert self.get("o_req_ready") and not self.get("o_resp_valid")


@cocotb.test()
async def all_ids_and_completion_delay(dut: Any) -> None:
    """Every credit in use holds back the next ID across all sixteen identities."""
    b = Ingress(dut)
    await b.reset()
    slots = len(dut.c_valid)
    for write, non_alloc in ((False, 1), (True, 0), (False, 0), (True, 1)):
        ids = b.rng.sample(range(16), 16)
        for start in range(0, 16, slots):
            batch = ids[start : start + slots]
            for ident in batch:
                await b.enqueue(ident, write, non_alloc)
            await b.set(i_req_valid=1, i_req_id=ids[(start + slots) % 16])
            assert not b.get("o_req_ready")
            await b.tick(3)
            await b.set(i_req_valid=0)
            for ident in batch:
                await b.demand(ident)
                error = int((ident + non_alloc) % 3 == 0)
                await b.grant(ident, error=error)
                await b.complete(ident, error=error)
    assert not b.live and all(r.response is not None for r in b.history)
    assert not b.get("o_d_valid")


@cocotb.test()
async def fatal_stop_before_first_demand(dut: Any) -> None:
    """Keep D idle when stop follows admission before the first stalled edge."""
    b = Ingress(dut)
    await b.reset()
    await b.enqueue(15, write=True, non_alloc=1)
    # No clock edge between accepting the request and asserting stop.
    await b.set(i_fatal_stop=1, i_d_ready=1, i_req_valid=1, i_req_id=2)
    for _ in range(4):
        assert not b.get("o_req_ready") and not b.get("o_d_valid")
        assert not b.get("o_resp_valid")
        await b.tick()


@cocotb.test()
async def fatal_stop_holds_only_the_stalled_demand(dut: Any) -> None:
    """Check that only the stalled head can transfer during fatal stop."""
    b = Ingress(dut)
    await b.reset()
    await b.enqueue(15, write=True, non_alloc=1)
    assert b.get("o_d_valid") and not b.get("i_d_ready")
    await b.tick()  # Sample the stalled head before queueing the successor.
    await b.enqueue(8, write=False)
    await b.set(i_fatal_stop=1, i_req_valid=1, i_req_id=2)
    assert not b.get("o_req_ready")
    await b.demand(15)
    await b.set(i_d_ready=1)
    for _ in range(4):
        assert not b.get("o_req_ready") and not b.get("o_d_valid")
        assert not b.get("o_resp_valid")
        await b.tick()
    await b.reset()
    assert not b.get("o_d_valid")


@cocotb.test()
async def reset_at_each_home_stage(dut: Any) -> None:
    """Reset clears queued, granted and unreleased ownership without a response."""
    b = Ingress(dut)
    for stage, cycles in [(stage, cycles) for cycles in (2, 1) for stage in range(6)]:
        await b.reset()
        for ident in (15, 8, 0, 7):
            await b.enqueue(ident, ident in (15, 7), 1)
        if stage >= 1:
            await b.demand(15)
        if stage >= 2:
            await b.grant(15)
        if stage >= 3:
            await b.set(i_c_ready=1)
            await b.tick()
            await b.set(i_c_ready=0)
        if stage >= 4:
            await b.set(i_u_valid=1, i_u=b.release_packet(15))
            await b.wait("o_u_ready")
            await b.tick()
            await b.set(i_u_valid=0)
        if stage >= 5:
            await b.wait("o_resp_valid")
        await b.reset(cycles)
        assert not b.get("o_d_valid") and not b.get("o_resp_valid")
        await b.set(i_fatal_stop=1, i_req_valid=1, i_req_id=15)
        assert not b.get("o_req_ready")
        await b.tick(3)
        await b.set(i_fatal_stop=0, i_req_valid=0)
        await b.enqueue(15, True)
        await b.demand(15)
        await b.grant(15)
        await b.complete(15)


@cocotb.test()
async def issue_all_credits_and_complete_out_of_order(dut: Any) -> None:
    """Issue four requests before any grant and match reordered G/C/U by full identity.

    Reads respond after G and writes after U.
    """
    b = Ingress(dut)
    await b.reset()
    ids = (0, 1, 8, 15)
    for ident in ids:
        await b.enqueue(ident, ident in (1, 15), int(ident in (0, 15)))
    for ident in ids:
        await b.demand(ident)
    assert not b.get("o_d_valid") and not b.get("o_resp_valid")
    held = None
    for ident in (8, 1, 15, 0):
        grant = b.grant_packet(ident, int(ident == 15))
        await b.set(i_g_valid=1, i_g=grant)
        assert b.get("o_g_ready")
        await b.tick()
        await b.set(i_g_valid=0)
        await b.wait("o_c_valid")
        if held is None:
            held = b.get("o_c")
        assert b.get("o_c") == held
    await b.tick(10)
    assert b.get("o_c") == held and [r[0] for r in b.responses] == [8, 0]
    await b.set(i_c_ready=1)
    for _ in range(30):
        if len(b.completions) == 4:
            break
        await b.tick()
    await b.set(i_c_ready=0)
    assert len(b.completions) == 4
    assert {c[0] for c in b.completions} == {b.q(ident) for ident in ids}
    for q, tid, address, status, written in b.completions:
        ident = (q >> 1) & 15
        assert (tid, address, status, written) == (
            b.live[ident].tid,
            b.live[ident].address,
            2 if ident == 15 else 0,
            1,
        )
    assert [r[0] for r in b.responses] == [8, 0]
    for ident in (1, 0, 15, 8):
        await b.set(
            i_u_valid=1,
            i_u=b.release_packet(ident),
        )
        assert b.get("o_u_ready")
        await b.tick()
        assert b.get("o_resp_valid") == (ident in (1, 15))
        if ident in (1, 15):
            assert b.get("o_resp_id") == ident
        await b.set(i_u_valid=0)
    for _ in range(30):
        if len(b.responses) == 4:
            break
        await b.tick()
    assert len(b.responses) == 4
    assert {r[0] for r in b.responses} == set(ids)
    assert not b.live
    for ident in ids:
        await b.enqueue(ident, ident in (0, 8), int(ident in (1, 8)))
    for ident in ids:
        await b.demand(ident)
    for ident in (8, 15, 0, 1):
        # Bypass the wrong-ID stimulus while both neighbouring IDs are live.
        await b.set(i_g_valid=1, i_g=b.grant_packet(ident))
        assert b.get("o_g_ready")
        await b.tick()
        await b.set(i_g_valid=0)
        await b.wait("o_c_valid")
        await b.complete(ident)
    assert not b.live and len(b.responses) == 8


@cocotb.test()
async def younger_response_reuses_credit_before_oldest_grant(dut: Any) -> None:
    """Complete and reuse a younger ID while the oldest request waits for G."""
    b = Ingress(dut)
    await b.reset()
    for ident in (0, 4, 8, 12):
        await b.enqueue(ident, False, 1)
    for ident in (0, 4, 8, 12):
        await b.demand(ident)
    await b.grant(4, error=1)
    await b.complete(4, error=1)
    assert [response[0] for response in b.responses] == [4]
    await b.enqueue(4, True)
    await b.demand(4)
    await b.grant(4)
    await b.complete(4)
    assert [response[0] for response in b.responses] == [4, 4]
    for ident in (8, 12, 0):
        await b.grant(ident)
        await b.complete(ident)
    assert [response[0] for response in b.responses] == [4, 4, 8, 12, 0]


@cocotb.test()
@cocotb.parametrize(stop=[False, True])
async def read_responses_contend_with_releases(dut: Any, stop: bool) -> None:
    """Give U priority over a read, including error responses during stop."""
    b = Ingress(dut)

    def grant(ident: int) -> int:
        return b.grant_packet(ident, error=int(stop and ident in (1, 4)))

    release = b.release_packet

    await b.reset()
    for ident in (1, 3, 4):
        await b.enqueue(ident, ident != 4, 1)
    for ident in (1, 3, 4):
        await b.demand(ident)
    # Writes 1 and 3 reach WaitRelease.
    for ident in (1, 3):
        await b.set(i_g_valid=1, i_g=grant(ident))
        await b.tick()
        await b.set(i_g_valid=0)
        await b.wait("o_c_valid")
        await b.set(i_c_ready=1)
        await b.tick()
        await b.set(i_c_ready=0)
    assert not b.get("o_c_valid") and not b.responses
    # Read 4 holds its G data while the writes' U arrive: each U's slot wins.
    await b.set(i_g_valid=1, i_g=grant(4))
    await b.tick()
    await b.set(i_fatal_stop=int(stop), i_g_valid=0, i_u_valid=1, i_u=release(1))
    assert b.get("o_u_ready") and not b.get("o_resp_valid")
    await b.tick()
    await b.set(i_u=release(3), i_c_ready=1)
    assert b.get("o_u_ready") and b.get("o_c_valid")
    assert b.get("o_resp_valid")
    b.check_response(1, int(stop))
    await b.tick()
    # Read 4's own U arrives before it was picked, so it responds next.
    await b.set(i_c_ready=0, i_u=release(4))
    assert b.get("o_u_ready")
    assert b.get("o_resp_valid")
    b.check_response(3, 0)
    await b.tick()
    await b.set(i_u_valid=0)
    assert b.get("o_resp_valid")
    b.check_response(4, int(stop))
    await b.tick()
    assert not b.get("o_resp_valid")
    await b.tick(4)
    assert [r[0] for r in b.responses] == [1, 3, 4]
    # Reset with a read's response loaded, and again after it responded
    # while its C and U were outstanding.
    for wait in (0, 2):
        await b.reset()
        await b.enqueue(6, False)
        await b.demand(6)
        await b.set(i_g_valid=1, i_g=grant(6))
        await b.tick()
        await b.set(i_g_valid=0)
        await b.tick(1 + wait)
        assert bool(b.responses) == bool(wait)
        await b.reset()
        assert not b.get("o_resp_valid") and not b.get("o_c_valid")
        await b.tick(3)
        assert not b.responses
        await b.enqueue(6, False)
        await b.demand(6)
        await b.grant(6)
        await b.complete(6)
