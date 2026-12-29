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

"""Control G/C/U around the real instruction cache, fetch provider and walker."""

from collections import deque
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from utils.packed_structs import assert_port_width, unpack_struct

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


class Readers:
    """Track reader responses separately from coherent identity ownership."""

    def __init__(self, dut: Any) -> None:
        """Initialize independent protocol and reader tracking."""
        assert_port_width(dut.o_translation, PTW_RESP_FIELDS)
        self.dut = dut
        self.cycle = 0
        self.demands: list[tuple[int, ...]] = []
        self.live: dict[int, dict[str, int]] = {}
        self.responses: list[tuple[int, int, int]] = []
        self.walks: list[dict[str, int | bool]] = []
        self.if_ids: list[int] = []
        self.if_debt: set[int] = set()
        self.early: tuple[int, int] | None = None
        self.expected_word: int | None = None
        self.memory: dict[int, int] = {}
        self.fetches: deque[tuple[int, int]] = deque()
        self.refills: dict[int, tuple[int, int, int]] = {}
        self.slots: dict[int, tuple[int, int, int]] = {}
        self.pte_reads: deque[int] = deque()
        self.translation: dict[str, int] | None = None
        self.next_tid = 19

    def get(self, name: str) -> int:
        """Read a signal after combinational settling."""
        return int(getattr(self.dut, name).value)

    def reserve(self, port: int, addr: int, ident: int, mshr: int = -1) -> None:
        """Bind the oldest accepted miss to the first idle slot of its class."""
        q = port << 5
        if q in self.slots:
            q += 2
        assert q not in self.slots and addr in self.memory, (q, addr)
        self.slots[q] = (addr, ident, mshr)

    def accept_readers(self, s: dict[str, int]) -> None:
        """Predict the addresses before any D can be issued."""
        if self.get("i_use_fetch"):
            if self.get("fetch_req") and s["req_ready"]:
                addr = self.get("i_pc") & -32
                assert self.get("fetch_addr") == addr
                self.fetches.append((addr, self.get("fetch_id")))
        elif self.get("i_req_valid") and s["req_ready"]:
            self.fetches.append((self.get("i_req_addr") & -32, self.get("i_req_id")))
        if s["if_accept"]:
            addr, ident = self.fetches.popleft()
            self.reserve(1, addr, ident, s["if_id"])
        if s["line_valid"]:
            assert self.pte_reads and self.get("line_addr") == self.pte_reads[0]
            if s["line_ready"]:
                self.reserve(2, self.pte_reads.popleft(), self.get("line_id"))
        if s["d_valid"]:
            d = unpack(s["d"], (4, 9, 32, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
            q = d[1]
            assert q in self.slots and q not in self.live, ("unowned D", d)
            addr, ident, mshr = self.slots[q]
            assert d == (5 if mshr >= 0 else 6, q, addr, 0, 0, 0, 0, 0, 0, 0, 0), d
            if self.get("i_d_ready"):
                used = {r["tid"] for r in self.live.values()}
                while self.next_tid in used:
                    self.next_tid = (self.next_tid + 7) % 20
                self.live[q] = dict(
                    addr=addr,
                    ident=ident,
                    mshr=mshr,
                    granted=0,
                    completed=0,
                    tid=self.next_tid,
                    error=0,
                    data=self.memory[addr],
                )
                self.next_tid = (self.next_tid + 7) % 20
                self.demands.append(d)

    async def step(self, **inputs: int) -> dict[str, int]:
        """Observe all handshakes before the active clock edge."""
        self.dut.i_clk.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        names = (
            "req_ready",
            "resp_valid",
            "resp_id",
            "resp_data",
            "resp_error",
            "fence_done",
            "walk_ready",
            "walk_valid",
            "translation",
            "line_valid",
            "line_ready",
            "line_resp",
            "line_error",
            "if_accept",
            "if_id",
            "if_response",
            "if_response_id",
            "d_valid",
            "d",
            "g_ready",
            "c_valid",
            "c",
            "u_ready",
            "instr_valid",
            "instr",
            "served_word",
        )
        s = {n: self.get("o_" + n) for n in names}
        if not self.get("i_rst"):
            if self.expected_word is not None and s["instr_valid"]:
                assert s["served_word"] == self.expected_word
                pc = self.expected_word << 2
                assert s["instr"] == (self.memory[pc & -32] >> (8 * (pc & 31))) & (
                    (1 << 64) - 1
                )
            if self.early is not None:
                q, error = self.early
                # Walker identities have class 2.
                if (q >> 5) & 3 == 2:
                    assert s["line_resp"] and s["line_error"] == error
                    assert not s["if_response"]
                    assert self.get("line_resp_id") == self.live[q]["ident"]
                    assert self.get("line_data") == self.live[q]["data"]
                else:
                    assert s["if_response"] and not s["line_resp"]
                    assert s["if_response_id"] == self.live[q]["mshr"]
            else:
                assert not s["if_response"] and not s["line_resp"]
            self.early = None
            if s["if_response"]:
                assert s["if_response_id"] in self.if_debt
                self.if_debt.remove(s["if_response_id"])
            if s["if_accept"]:
                assert s["if_id"] not in self.if_debt
                self.if_debt.add(s["if_id"])
                self.if_ids.append(s["if_id"])
            self.accept_readers(s)
            if self.get("i_g_valid") and s["g_ready"]:
                g = unpack(self.get("i_g"), (3, 9, 6, 32, 256, 1, CTAG_BITS))
                record = self.live[g[1]]
                assert not record["granted"] and record["addr"] == g[3]
                assert (g[0], g[2], g[4]) == (3, record["tid"], record["data"])
                record.update(granted=1, error=g[5])
                if record["mshr"] >= 0:
                    ident = record["ident"]
                    assert ident not in self.refills
                    self.refills[ident] = (ident, record["data"], g[5])
                self.early = g[1], g[5]
            if s["c_valid"] and self.get("i_c_ready"):
                c = unpack(s["c"], (9, 6, 32, 2, 1))
                record = self.live[c[0]]
                assert record["granted"] and not record["completed"]
                assert (c[1], c[2]) == (record["tid"], record["addr"])
                assert c[3:] == (2 if record["error"] else 0, 1)
                record["completed"] = 1
            if self.get("i_u_valid") and s["u_ready"]:
                u = unpack(self.get("i_u"), (9, 6, 32))
                assert self.live[u[0]]["completed"]
                assert u[1:] == (self.live[u[0]]["tid"], self.live[u[0]]["addr"])
                del self.slots[u[0]]
                del self.live[u[0]]
            if s["resp_valid"]:
                actual = (s["resp_id"], s["resp_data"], s["resp_error"])
                expected = self.refills.pop(actual[0], None)
                if expected is None:
                    # A hit responds directly to the accepted request.
                    assert self.fetches, ("untracked L1I response", actual)
                    addr, ident = self.fetches.popleft()
                    expected = (ident, self.memory[addr], 0)
                assert actual[2] == expected[2]
                if not actual[2]:
                    assert actual == expected
                self.responses.append(actual)
            if s["walk_valid"]:
                result = unpack_struct(PTW_RESP_FIELDS, s["translation"])
                assert self.translation is not None and not self.pte_reads
                for field, value in self.translation.items():
                    assert result[field] == value, (field, value, result)
                self.walks.append(result)
                self.translation = None
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")
        self.cycle += 1
        return s

    async def wait(self, predicate: Any, limit: int = 400) -> dict[str, int]:
        """Bound all waits on channels and cache maintenance."""
        for _ in range(limit):
            s = await self.step()
            if predicate(s):
                return s
        raise AssertionError(f"condition timed out at cycle {self.cycle}")

    async def reset(self) -> None:
        """Reset protocol state and initialize the real cache arrays."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        self.live.clear()
        self.fetches.clear()
        self.refills.clear()
        self.slots.clear()
        self.pte_reads.clear()
        self.memory.clear()
        self.translation = None
        self.demands.clear()
        self.responses.clear()
        self.walks.clear()
        self.if_ids.clear()
        self.if_debt.clear()
        self.early = None
        self.expected_word = None
        await self.step(rst=1)
        await self.step(rst=0, d_ready=1, c_ready=1, imem_done=1, root=0x80000)
        for _ in range(100):
            await self.step()

    async def request(self, addr: int, ident: int, word: int) -> None:
        """Offer one instruction line until the L1I accepts it."""
        self.memory[addr] = line(word)
        self.dut.i_req_valid.value = 1
        self.dut.i_req_addr.value = addr
        self.dut.i_req_id.value = ident
        await self.wait(lambda s: s["req_ready"])
        self.dut.i_req_valid.value = 0

    async def grant(self, q: int, error: int = 0, gap: bool = True) -> None:
        """Return final data and check the registered early pulse."""
        record = self.live[q]
        tid = record["tid"]
        data = record["data"]
        g = pack(
            (3, 3),
            (9, q),
            (6, tid),
            (32, record["addr"]),
            (256, data),
            (1, error),
            (CTAG_BITS, 0),
        )
        s = await self.step(g_valid=1, g=g)
        assert s["g_ready"]
        if gap:
            await self.step(g_valid=0)

    async def release(self, q: int) -> None:
        """Retire only a completed coherent identity."""
        await self.wait(lambda _: bool(self.live[q]["completed"]))
        record = self.live[q]
        u = pack((9, q), (6, record["tid"]), (32, record["addr"]))
        s = await self.step(u_valid=1, u=u)
        assert s["u_ready"]
        await self.step(u_valid=0)

    async def read_l1i(self, addr: int, ident: int, *, error: int = 0) -> int | None:
        """Finish one raw L1I read and return its allocated way, or None on a hit."""
        cache = self.dut.hart.l1i
        assert not self.live and not int(cache.mshr_valid.value)
        demand_count = len(self.demands)
        response_count = len(self.responses)
        way = None

        await self.request(addr, ident, addr)
        await self.wait(
            lambda _: (
                len(self.demands) > demand_count or len(self.responses) > response_count
            )
        )
        if len(self.demands) > demand_count:
            opcode, q, demand_addr = self.demands[demand_count][:3]
            assert opcode == 5 and demand_addr == addr, (
                f"expected ReadOnceIF for {addr:#010x}, got opcode {opcode} for {demand_addr:#010x}"
            )
            active = int(cache.mshr_valid.value)
            assert active.bit_count() == 1
            way = int(cache.mshr_way_q[active.bit_length() - 1].value)
            await self.grant(q, error=error)
            await self.wait(lambda _: len(self.responses) > response_count)
            await self.release(q)
        await self.wait(lambda _: not int(cache.mshr_valid.value))

        assert len(self.demands) == demand_count + int(way is not None)
        assert len(self.responses) == response_count + 1
        response_id, _, response_error = self.responses[-1]
        assert (response_id, response_error) == (ident, error)
        self.dut._log.info(
            "L1I addr=0x%08x req_id=%d resp_id=%d error=%d demand=%s way=%s",
            addr,
            ident,
            response_id,
            response_error,
            "ReadOnceIF" if way is not None else "none (hit)",
            way,
        )
        return way

    async def walk(
        self,
        vpn: int = 7,
        *,
        depth: int = 2,
        fault: bool = False,
        discard: bool = False,
    ) -> None:
        """Build a physical Sv39 path from the requested VPN and scripted table PPNs."""
        assert not self.pte_reads and self.translation is None
        root = 0x80000
        leaf = 0x80000 if not depth else 0x81235
        for index in range(depth + 1):
            level = 2 - index
            pte_addr = ((root + index) << 12) + 8 * ((vpn >> (9 * level)) & 511)
            sector = pte_addr & -32
            pte = (
                ((root + index + 1) << 10) | 1 if index < depth else (leaf << 10) | 0xCF
            )
            # Neighbours are distinct invalid entries. Only the selected
            # doubleword can advance this walk or yield its translation.
            self.memory[sector] = sum(
                (pte if sector + 8 * lane == pte_addr else (sector + 8 * lane) << 8)
                << (64 * lane)
                for lane in range(4)
            )
            self.pte_reads.append(sector)
        if not discard:
            self.translation = {"vpn": vpn, "fault_kind": 3 if fault else 0}
            if not fault:
                self.translation.update(
                    ppn=leaf,
                    level=2 - depth,
                    pbmt=0,
                    perm_r=1,
                    perm_w=1,
                    perm_x=1,
                    perm_u=0,
                    perm_d=1,
                    perm_g=0,
                )
        s = await self.step(walk_valid=1, vpn=vpn, root=root)
        assert s["walk_ready"]
        await self.step(walk_valid=0)


def line(word: int) -> int:
    """Place distinguishable instruction pairs in all four lanes."""
    return sum((word + (n << 20) + (n << 52)) << (64 * n) for n in range(4))


async def l1i_eviction_trial(
    b: Readers, *, accesses: int, failed_reads: int = 0
) -> int | None:
    """Read a cold set, then probe the target after the distinct accesses."""
    await b.reset()
    target = 0x80000000
    b.dut._log.info("L1I trial accesses=%d failed_reads=%d", accesses, failed_reads)
    target_way = await b.read_l1i(target, 0)
    assert target_way == 0
    assert await b.read_l1i(target, 1) is None

    demand_count = len(b.demands)
    ways = []
    for index in range(1, accesses + 1):
        # A 4 KiB stride preserves the set in the harness and default CPU L1I.
        way = await b.read_l1i(
            target + index * 4096, index + 1, error=int(index <= failed_reads)
        )
        assert way is not None, "a distinct cold line must issue ReadOnceIF"
        ways.append(way)
    refills = len(b.demands) - demand_count
    assert refills == accesses
    evicted_at = next((i for i, way in enumerate(ways, 1) if way == target_way), None)

    probe_way = await b.read_l1i(target, accesses + 2)
    assert (probe_way is None) == (evicted_at is None)
    b.dut._log.info(
        "L1I accepted=%d ReadOnceIF=%d ways=%s first_eviction=%s probe=%s",
        accesses,
        refills,
        ways,
        evicted_at,
        "hit" if probe_way is None else "miss",
    )
    return evicted_at


@cocotb.test()
async def l1i_five_distinct_two_read_errors(dut: Any) -> None:
    """Check that two failed refills delay L1I eviction to the sixth access."""
    b = Readers(dut)
    assert await l1i_eviction_trial(b, accesses=5) is not None, "all-success control"
    assert await l1i_eviction_trial(b, accesses=5, failed_reads=2) is None, (
        "A must still hit after five accesses with two failed refills"
    )
    # Replay from reset so the five-access probe cannot update the tree.
    assert await l1i_eviction_trial(b, accesses=6, failed_reads=2) == 6, (
        "the sixth access must evict A after two failed refills"
    )


@cocotb.test()
async def two_refills_fence_and_reversed_completion(dut: Any) -> None:
    """Drain two pre-fence fills before invalidation while U remains withheld."""
    b = Readers(dut)
    await b.reset()
    await b.step(c_ready=0)
    await b.request(0x80000000, 3, 0x1111)
    await b.request(0x80000020, 6, 0x2222)
    await b.wait(lambda _: len(b.demands) == 2)
    assert set(b.live) == {0x20, 0x22} and not b.responses
    for q, addr in ((0x24, 0x80000000), (0x40, 0x80000000)):
        g = pack((3, 0), (9, q), (6, 0), (32, addr), (256, 0), (1, 0), (CTAG_BITS, 0))
        assert not (await b.step(g_valid=1, g=g))["g_ready"]
    # Readiness matches the waiting q independently of the G address.
    for q in (0x20, 0x22):
        g = pack(
            (3, 0), (9, q), (6, 0), (32, 0x80000080), (256, 0), (1, 0), (CTAG_BITS, 0)
        )
        assert (await b.step(g_valid=0, g=g))["g_ready"]
    await b.step(g_valid=0)
    await b.step(fence=1)
    for _ in range(10):
        assert not (await b.step())["fence_done"]
    await b.grant(0x22, gap=False)
    await b.grant(0x20)
    await b.wait(lambda s: bool(s["fence_done"]))
    assert sorted(b.responses) == [(3, line(0x1111), 0), (6, line(0x2222), 0)]
    assert all(not r["completed"] for r in b.live.values())
    await b.step(c_ready=1, fence=0)
    await b.release(0x22)
    await b.release(0x20)
    await b.request(0x80000000, 9, 0x3333)
    await b.wait(lambda _: len(b.demands) == 3)
    await b.grant(0x20)
    await b.wait(lambda _: len(b.responses) == 3)
    assert b.responses[-1] == (9, line(0x3333), 0)
    await b.release(0x20)


@cocotb.test()
async def dropped_fence_needs_fresh_invalidation(dut: Any) -> None:
    """Require a fresh instruction sync when a fence is reissued."""
    b = Readers(dut)
    await b.reset()
    addr = 0x80000000
    assert await b.read_l1i(addr, 1) is not None
    await b.step(fence=1, imem_done=0)
    await b.wait(lambda _: bool(int(dut.hart.l1i_busy.value)))
    await b.wait(lambda _: not int(dut.hart.l1i_busy.value))

    # Withdraw the first request after its sweep. A refill after that
    # sweep must miss again once the second fence completes.
    assert not (await b.step(fence=0))["fence_done"]
    assert await b.read_l1i(addr, 2) is not None
    assert await b.read_l1i(addr, 3) is None
    assert not (await b.step(fence=1, imem_done=1))["fence_done"]
    assert not (await b.step(imem_done=0))["fence_done"], "stale acknowledgement"
    for _ in range(16):
        assert not (await b.step())["fence_done"]
        if int(dut.hart.l1i_busy.value):
            break
    else:
        raise AssertionError("no second invalidation")
    await b.wait(lambda _: not int(dut.hart.l1i_busy.value))
    assert not (await b.step(imem_done=1))["fence_done"]
    await b.wait(lambda s: s["fence_done"])
    assert (await b.step())["fence_done"]
    await b.step(fence=0)
    assert not (await b.step())["fence_done"]
    assert await b.read_l1i(addr, 4) is not None


@cocotb.test()
async def reused_mshr_error_and_held_identity(dut: Any) -> None:
    """Reuse an answered MSHR in the other slot and hold a third request for U."""
    b = Readers(dut)
    await b.reset()
    await b.request(0x80000000, 0, 0x1234)
    await b.wait(lambda _: len(b.demands) == 1)
    await b.grant(0x20, error=1)
    await b.wait(lambda _: len(b.responses) == 1)
    assert b.responses[0][2] == 1
    await b.request(0x80000020, 1, 0x5678)
    await b.wait(lambda _: len(b.demands) == 2)
    assert b.if_ids[0] == b.if_ids[1]
    await b.grant(0x22)
    await b.wait(lambda _: len(b.responses) == 2)
    await b.request(0x80000040, 2, 0x9ABC)
    for _ in range(15):
        await b.step()
        assert len(b.demands) == 2
    # Robustness only: an out-of-partition tid must be refused. Perturb
    # address and q independently, preserving the legal tid in each case.
    tid0 = b.live[0x20]["tid"]
    for q, tid, addr in (
        (0x20, 63, 0x80000000),
        (0x20, tid0, 0x80000080),
        (0x24, tid0, 0x80000000),
    ):
        s = await b.step(u_valid=1, u=pack((9, q), (6, tid), (32, addr)))
        assert not s["u_ready"]
    await b.step(u_valid=0)
    await b.release(0x20)
    await b.wait(lambda _: len(b.demands) == 3)
    await b.grant(0x20)
    await b.wait(lambda _: len(b.responses) == 3)
    await b.release(0x22)
    await b.release(0x20)
    assert len(b.responses) == 3 and not b.live


@cocotb.test()
async def walk_errors_discard_and_retry_with_release_held(dut: Any) -> None:
    """Classify root/interior errors and consume discarded grants exactly once."""
    b = Readers(dut)
    for depth in range(3):
        for discarded in (False, True):
            await b.reset()
            await b.walk(depth=depth, fault=True, discard=discarded)
            for level in range(depth + 1):
                await b.wait(lambda _, n=level + 1: len(b.demands) == n)
                # Each read takes an idle walker slot.
                q = b.demands[-1][1]
                assert q in (0x40, 0x42)
                g = pack(
                    (3, 0),
                    (9, q),
                    (6, 0),
                    (32, 0x80000080),
                    (256, 0),
                    (1, 0),
                    (CTAG_BITS, 0),
                )
                assert (await b.step(g_valid=0, g=g))["g_ready"]
                if level == depth:
                    await b.step(discard=int(discarded))
                    await b.grant(q, error=1)
                    await b.step(discard=0)
                else:
                    await b.grant(q)
                    await b.release(q)
            failed = b.demands[-1][1]
            await b.wait(lambda s: bool(s["walk_ready"]))
            if discarded:
                assert not b.walks
            else:
                assert len(b.walks) == 1 and b.walks[0]["fault_kind"] == 3
                assert b.walks[0]["vpn"] == 7
            # The next walk's read takes the other slot while the failed
            # read's slot waits for U.
            before = len(b.demands)
            await b.walk(vpn=11, depth=0)
            await b.wait(lambda _: len(b.demands) == before + 1)
            retry = b.demands[-1][1]
            assert retry != failed and failed in b.live
            await b.grant(retry)
            await b.wait(lambda s: bool(s["walk_ready"]))
            assert b.walks[-1]["fault_kind"] == 0
            assert b.walks[-1]["vpn"] == 11
            await b.release(failed)
            await b.release(retry)


@cocotb.test()
async def walk_reads_leave_before_the_previous_release(dut: Any) -> None:
    """Send each dependent PTE read on the idle slot while earlier U is withheld."""
    b = Readers(dut)
    await b.reset()
    await b.walk(vpn=5)
    await b.wait(lambda _: len(b.demands) == 1)
    first = b.demands[-1][1]
    await b.grant(first)
    await b.wait(lambda _: len(b.demands) == 2)
    second = b.demands[-1][1]
    assert (first, second) == (0x40, 0x42) and first in b.live
    await b.grant(second)
    # Both slots wait for U, so the leaf read waits for a release.
    await b.wait(lambda s: bool(s["line_valid"]))
    for _ in range(8):
        s = await b.step()
        assert s["line_valid"] and not s["line_ready"]
        assert len(b.demands) == 2
    await b.release(first)
    await b.wait(lambda _: len(b.demands) == 3)
    assert b.demands[-1][1] == first
    await b.grant(first)
    await b.wait(lambda s: bool(s["walk_ready"]))
    assert len(b.walks) == 1 and b.walks[0]["fault_kind"] == 0
    assert b.walks[0]["vpn"] == 5
    await b.release(second)
    await b.release(first)
    assert not b.live
    # A failed read on the second slot ends the walk with an access fault.
    b.walks.clear()
    await b.walk(vpn=9, depth=1, fault=True)
    await b.wait(lambda _: len(b.demands) == 4)
    assert b.demands[-1][1] == 0x40
    await b.grant(0x40)
    await b.wait(lambda _: len(b.demands) == 5)
    assert b.demands[-1][1] == 0x42 and 0x40 in b.live
    await b.grant(0x42, error=1)
    await b.wait(lambda s: bool(s["walk_ready"]))
    assert len(b.walks) == 1 and b.walks[0]["fault_kind"] == 3
    assert b.walks[0]["vpn"] == 9
    await b.release(0x42)
    await b.release(0x40)
    assert not b.live


@cocotb.test()
async def killed_fetch_and_fatal_tail(dut: Any) -> None:
    """Retarget an accepted fetch and preserve its response-free fatal tail."""
    b = Readers(dut)
    await b.reset()
    b.memory[0x80000000] = line(0x0010009300100093)
    b.memory[0x80000080] = line(0x0030009300200093)
    await b.step(use_fetch=1, fetch_valid=1, pc=0x80000000)
    await b.wait(lambda _: len(b.demands) == 1)
    await b.step(pc=0x80000080, retarget=1, invalidate=1)
    b.expected_word = 0x80000080 >> 2
    await b.step(retarget=0, invalidate=0)
    await b.grant(0x20)
    await b.wait(lambda _: len(b.demands) == 2)
    for _ in range(12):
        s = await b.step()
        assert not s["instr_valid"] or s["served_word"] == 0x80000080 >> 2
    await b.step(fatal_stop=1)
    await b.grant(0x22)
    served = await b.wait(lambda s: bool(s["instr_valid"]))
    assert served["served_word"] == 0x80000080 >> 2
    assert served["instr"] == 0x0030009300200093
    await b.release(0x22)
    await b.release(0x20)
    for _ in range(10):
        await b.step()
    assert not b.live and len(b.responses) == 2


@cocotb.test()
async def reset_during_each_protocol_phase(dut: Any) -> None:
    """Clear all coherent channels together at Demand, Grant, Complete and Release."""
    b = Readers(dut)
    for phase in range(4):
        await b.reset()
        await b.step(d_ready=int(phase != 0), c_ready=int(phase == 3))
        await b.request(0x80000000, 0, 0xCF)
        if phase == 0:
            await b.wait(lambda s: bool(s["d_valid"]))
        else:
            await b.wait(lambda _: len(b.demands) == 1)
        if phase >= 2:
            await b.grant(0x20)
        if phase == 3:
            await b.wait(lambda _: bool(b.live[0x20]["completed"]))
        await b.reset()
        assert not b.live and not b.responses and not b.walks
