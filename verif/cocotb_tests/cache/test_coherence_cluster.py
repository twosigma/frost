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

"""Exercise connected S/M endpoints with CPU-side and memory peers."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack


class Cluster:
    """Supply memory responses and a staged local invalidation handshake."""

    def __init__(self, dut: Any) -> None:
        """Record interface widths and independent transport queues."""
        self.dut = dut
        self.p = len(dut.i_address)
        self.line = len(dut.i_mem_resp_data) // 8
        self.cycle = 0
        self.memory: dict[int, int] = {}
        self.responses: list[tuple[int, int, int, int]] = []
        self.read_delay = 7
        self.cut_age = 0
        self.cut_admit_age = 0
        self.cut_admit_delay = 0
        self.cut_inval_delay = 3
        self.cut_lookup_overlap = 0
        self.cuts: list[int] = []
        self.sc_writes: list[int] = []
        self.probe_replies: list[tuple[int, ...]] = []
        self.store_acquisitions = 0
        self.memory_reads: list[int] = []
        self.speculative_requests: set[int] = set()
        self.perf: dict[str, list[int]] = {
            "l1d": [0] * 8,
            "l2": [0] * 8,
            "l2_write": [0] * 4,
            "l1d_combined": [0] * 2,
            "l2_combined": [0] * 2,
            "l1d_refills": [0] * 2,
            "l2_refills": [0] * 2,
        }

    def get(self, name: str) -> int:
        """Read an interface signal."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Set inputs and settle combinational logic."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    async def tick(self, count: int = 1) -> None:
        """Advance one clock without waiting on a demand-side resource."""
        for _ in range(count):
            response = next((r for r in self.responses if r[0] <= self.cycle), None)
            self.cut_age = self.cut_age + 1 if self.get("o_cut_inval_valid") else 0
            self.cut_admit_age = (
                self.cut_admit_age + 1 if self.get("o_cut_admit_valid") else 0
            )
            await self.set(
                i_clk=0,
                i_mem_resp_valid=int(response is not None),
                i_mem_resp_id=response[1] if response else 0,
                i_mem_resp_data=response[2] if response else 0,
                i_cut_admit_ready=int(self.cut_admit_age >= self.cut_admit_delay),
                i_cut_inval_done=int(self.cut_age >= self.cut_inval_delay),
            )
            if response:
                self.responses.remove(response)
                if response[1] & 16:
                    self.memory[response[3]] = response[2]
            if self.cut_age == self.cut_inval_delay:
                address = self.get("o_cut_address")
                self.cuts.append(address)
                if self.get("i_reservation_addr") & -32 == address:
                    await self.set(i_reservation_valid=0)
            if self.get("o_cut_hold"):
                # The L1D side of R: with link stages a reply may still sit in
                # the stage while the L1D holds a cut.
                assert not int(self.dut.l1d_r_valid.value)
                if int(self.dut.hart.phase_q.value) == 8:
                    self.cut_lookup_overlap += 1
            if int(self.dut.r_valid.value) and int(self.dut.r_ready.value):
                reply = unpack(
                    int(self.dut.reply.value),
                    (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1),
                )
                self.probe_replies.append(reply)
            if self.get("o_mem_req_valid") and self.get("i_mem_req_ready"):
                address = self.get("o_mem_req_addr")
                write = self.get("o_mem_req_write")
                if not write:
                    self.memory_reads.append(address)
                data = (
                    self.get("o_mem_req_data") if write else self.memory.get(address, 0)
                )
                self.responses.append(
                    (
                        self.cycle + (31 if write else self.read_delay),
                        self.get("o_mem_req_id"),
                        data,
                        address,
                    )
                )
            if not self.get("i_rst"):
                accepted = int(self.dut.hart_d_valid.value) & int(
                    self.dut.hart_d_ready.value
                )
                speculative = int(self.dut.hart.ld_prefetch_q.value)
                for ep in range(len(self.dut.hart_d_valid)):
                    if accepted >> ep & 1:
                        width = self.p + 312
                        bits = (int(self.dut.hart_d.value) >> (width * ep)) & (
                            (1 << width) - 1
                        )
                        fields = unpack(bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256))
                        self.store_acquisitions += fields[0] in (1, 10)
                        if speculative >> ep & 1:
                            assert fields[0] == 0
                            self.speculative_requests.add(fields[2])
            await self.set(i_clk=1)
            await self.set(i_clk=0)
            self.cycle += 1
            if not self.get("i_rst"):
                for name in ("l1d", "l2", "l2_write"):
                    events: list[int]
                    if name == "l2_write":
                        events = list(unpack(self.get("o_l2_write_perf"), (1, 5, 1, 1)))
                    else:
                        # The two refill fields, the two combining fields and
                        # the L1D hit path's two fields precede the tag-stage
                        # fields. A hit-path hit is an access and a hit, as
                        # the counters count it.
                        all_fields = unpack(
                            self.get(f"o_{name}_perf"),
                            (1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 5, 1, 1, 1),
                        )
                        refills = f"{name}_refills"
                        self.perf[refills] = [
                            a + b
                            for a, b in zip(
                                self.perf[refills], all_fields[:2], strict=True
                            )
                        ]
                        fields = all_fields[2:]
                        combined = f"{name}_combined"
                        self.perf[combined] = [
                            a + b
                            for a, b in zip(
                                self.perf[combined], fields[:2], strict=True
                            )
                        ]
                        path_hit, path_hit_under_miss = fields[2:4]
                        events = list(fields[4:])
                        events[0] += path_hit
                        events[1] += path_hit
                        events[5] += path_hit_under_miss
                    self.perf[name] = [
                        a + b for a, b in zip(self.perf[name], events, strict=True)
                    ]
            if self.get("o_sc_write_done"):
                self.sc_writes.append(self.get("o_sc_write_tag"))
            assert not self.get("o_fatal"), f"fatal at {self.get('o_fatal_addr'):x}"

    async def reset(self) -> None:
        """Reset the cluster and let both tag arrays initialize."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.set(i_rst=1)
        await self.tick(2)
        await self.set(i_rst=0, i_mem_req_ready=1, i_atomic_protected=1)
        await self.tick(30)

    async def wait(self, signal: str, value: int = 1, limit: int = 2000) -> None:
        """Bound every protocol wait."""
        for _ in range(limit):
            if self.get(signal) == value:
                return
            await self.tick()
        raise AssertionError(f"{signal} != {value} at cycle {self.cycle}")

    async def read(self, address: int, kind: int = 0, slot: int = 0) -> int:
        """Launch and consume a CPU read without merging its identity."""
        await self.set(
            i_address=address,
            i_read_id=slot,
            i_read_kind=kind,
            i_read_size=3,
            i_read_valid=1,
        )
        await self.tick()
        await self.set(i_read_valid=0)
        await self.wait("o_read_valid")
        assert self.get("o_read_id") == slot and not self.get("o_read_error")
        value = self.get("o_read_data")
        await self.set(i_read_ready=1)
        await self.tick()
        await self.set(i_read_ready=0)
        return value

    async def store(
        self, address: int, value: int, mask: int = 255, atomic: bool = False
    ) -> None:
        """Keep SQ ownership until the cache's completion pulse."""
        if not atomic:
            await self.wait("o_store_ready")
        await self.set(
            i_address=address,
            i_write_data=value,
            i_write_mask=mask,
            i_write_atomic=int(atomic),
            i_write_sc=int(atomic),
            i_write_tag=7,
        )
        await self.tick()
        await self.set(i_write_mask=0)
        await self.wait("o_write_done")
        await self.tick()

    async def dma(
        self, address: int, data: int | None = None, mask: int = 0xFFFFFFFF
    ) -> int:
        """Execute an opaque-ID agent request through completion and release."""
        q = pack((2, 2), (2, 3), (4, 13), (1, 0))
        request = pack(
            (4, 7 if data is None else 8),
            (9, q),
            (self.p, address),
            (5, 0),
            (3, 5),
            (32, 0 if data is None else mask),
            (1, 0),
            (1, 0),
            (1, 0),
            (256, data or 0),
        )
        await self.set(i_agent_valid=1, i_agent_d=request)
        await self.wait("o_agent_ready")
        await self.tick()
        await self.set(i_agent_valid=0)
        await self.wait("o_agent_g_valid")
        grant = unpack(self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1))
        assert grant[1] == q and not grant[5]
        await self.set(i_agent_g_ready=1)
        await self.tick()
        await self.set(
            i_agent_g_ready=0,
            i_agent_c_valid=1,
            i_agent_c=pack((9, q), (6, grant[2]), (self.p, address), (2, 0), (1, 0)),
        )
        await self.wait("o_agent_c_ready")
        await self.tick()
        await self.set(i_agent_c_valid=0)
        await self.wait("o_agent_u_valid")
        await self.set(i_agent_u_ready=1)
        await self.tick()
        await self.set(i_agent_u_ready=0)
        return grant[4]

    async def prefetch(self, address: int, slot: int = 0) -> None:
        """Run a Prefetch through the agent port as the prefetcher does."""
        q = pack((2, 3), (2, 3), (4, slot), (1, 0))
        request = pack(
            (4, 9),
            (9, q),
            (self.p, address),
            (5, 0),
            (3, 5),
            (32, 0),
            (1, 0),
            (1, 0),
            (1, 0),
            (256, 0),
        )
        await self.set(i_agent_valid=1, i_agent_d=request)
        await self.wait("o_agent_ready")
        await self.tick()
        await self.set(i_agent_valid=0)
        # The cluster takes a source-3 G on the cycle it is presented.
        await self.wait("o_agent_g_valid")
        grant = unpack(self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1))
        assert grant[0] == 4 and grant[1] == q and grant[4] == 0 and not grant[5]
        await self.tick()
        await self.set(
            i_agent_c_valid=1,
            i_agent_c=pack((9, q), (6, grant[2]), (self.p, address), (2, 0), (1, 0)),
        )
        await self.wait("o_agent_c_ready")
        await self.tick()
        await self.set(i_agent_c_valid=0)
        await self.wait("o_agent_u_valid")
        await self.set(i_agent_u_ready=1)
        await self.tick()
        await self.set(i_agent_u_ready=0)


@cocotb.test()
async def prefetch_fills_lines_beside_private_copies(dut: Any) -> None:
    """Prefetches fill absent lines and leave lines the L1D holds untouched."""
    b = Cluster(dut)
    await b.reset()
    absent, owned = 0x80001000, 0x80002000
    await b.prefetch(absent)
    await b.tick(40)
    assert b.memory_reads.count(absent) == 1
    assert await b.read(absent) == 0
    assert b.memory_reads.count(absent) == 1
    await b.store(owned, 0x0BADF00D)
    await b.wait("o_pending_store", 0)
    cuts = list(b.cuts)
    await b.prefetch(owned, slot=1)
    await b.prefetch(owned + 32, slot=2)
    assert b.cuts == cuts
    assert await b.read(owned) == 0x0BADF00D


@cocotb.test()
async def yielding_store_and_dma(dut: Any) -> None:
    """Check unrelated local reads while a store waits for GrantM."""
    b = Cluster(dut)
    await b.reset()
    a, other = 0x80000000, 0x80000040
    assert await b.read(a) == 0
    await b.store(other, 0x12345678)
    await b.wait("o_pending_store", 0)
    await b.set(i_hold_grant=1)
    await b.store(a, 0xDEADBEEF)
    assert b.get("o_pending_store")
    assert await b.read(other) == 0x12345678
    assert b.get("o_pending_store")
    await b.set(i_hold_grant=0)
    await b.wait("o_pending_store", 0)
    assert await b.dma(a) & ((1 << 64) - 1) == 0xDEADBEEF
    assert b.probe_replies[-1][5] == 3
    await b.dma(a, 0xA5, 1)
    assert b.probe_replies[-1][5] == 0
    assert a in b.cuts
    assert await b.read(a) == 0xDEADBEA5


@cocotb.test()
async def snapshots_follow_installed_bytes(dut: Any) -> None:
    """Check two private versions, the home copy, and a partial DMA write."""
    b = Cluster(dut)
    await b.reset()
    address = 0x80001000
    row = bytes(range(b.line))
    b.memory[address] = int.from_bytes(row, "little")
    expected = bytearray(row[:32])
    await b.store(address, 0xF1, mask=1)
    expected[0] = 0xF1
    await b.wait("o_pending_store", 0)
    start = b.store_acquisitions
    assert start == 1
    for version in range(2):
        for has_data in (1, 0):
            assert await b.dma(address) == int.from_bytes(expected, "little")
            reply = b.probe_replies[-1]
            assert (reply[0], reply[4], reply[5], reply[7], reply[9]) == (
                has_data,
                address,
                3,
                has_data,
                0,
            )
            if has_data:
                assert reply[8] == int.from_bytes(expected, "little")
        if version == 0:
            await b.store(address + 24, 0xCE << 56, mask=128)
            await b.wait("o_pending_store", 0)
            expected[-1] = 0xCE
            assert b.store_acquisitions == start
    assert not b.cuts
    await b.dma(address, 0xAD << 8, mask=2)
    reply = b.probe_replies[-1]
    assert (reply[5], reply[7], reply[8]) == (0, 1, int.from_bytes(expected, "little"))
    expected[1] = 0xAD
    assert b.cuts == [address]
    assert await b.dma(address) == int.from_bytes(expected, "little")
    assert (b.probe_replies[-1][5], b.probe_replies[-1][7]) == (0, 0)
    if b.line == 64:
        assert await b.dma(address + 32) == int.from_bytes(row[32:], "little")


@cocotb.test()
async def cut_and_snapshot_overlap(dut: Any) -> None:
    """Snapshot data while admission and replay marking are backpressured."""
    b = Cluster(dut)
    await b.reset()
    a = 0x80000000
    await b.store(a, 0xFEDCBA9876543210)
    await b.wait("o_pending_store", 0)
    b.cut_admit_delay = 24
    b.cut_inval_delay = 19
    await b.set(i_reservation_valid=1, i_reservation_addr=a, i_reservation_size=3)
    await b.dma(a, 0xA5, 1)
    assert b.cut_lookup_overlap >= 20
    assert b.cuts == [a] and not b.get("i_reservation_valid")
    assert await b.read(a) == 0xFEDCBA98765432A5
    before = b.cut_lookup_overlap
    await b.dma(a + 32, 0x1234, 3)
    assert b.cut_lookup_overlap > before
    assert await b.read(a + 32) == 0x1234


@cocotb.test()
async def inclusion_and_maintenance(dut: Any) -> None:
    """Dirty private sectors survive L2 replacement and maintenance PutM."""
    b = Cluster(dut)
    await b.reset()
    addresses = [0x80000000 + 128 * index for index in range(7)]
    for index, address in enumerate(addresses):
        await b.store(address, 0xCAFE0000 + index)
        await b.wait("o_pending_store", 0)
    for index, address in enumerate(addresses):
        assert await b.read(address) == 0xCAFE0000 + index
        assert await b.dma(address) & ((1 << 64) - 1) == 0xCAFE0000 + index
    await b.store(addresses[0], 0x11223344)
    await b.wait("o_pending_store", 0)
    await b.set(i_maint_valid=1)
    await b.wait("o_maint_done")
    await b.set(i_maint_valid=0)
    assert await b.dma(addresses[0]) & ((1 << 64) - 1) == 0x11223344


@cocotb.test()
async def sc_local_ownership_and_exact_write(dut: Any) -> None:
    """Check selected SC's Modified ownership through its tagged write."""
    b = Cluster(dut)
    await b.reset()
    address = 0x80000000
    await b.store(address, 91)
    await b.wait("o_pending_store", 0)
    assert await b.read(address, kind=1) == 91
    await b.set(
        i_reservation_valid=1,
        i_reservation_addr=address,
        i_reservation_size=3,
        i_sc_address=address,
        i_sc_size=3,
        i_sc_tag=7,
        i_sc_valid=1,
    )
    await b.wait("o_sc_ready")
    await b.tick()
    await b.set(i_sc_valid=0)
    await b.wait("o_sc_result_valid")
    assert b.get("o_sc_success") and not b.get("o_sc_error")
    assert b.get("i_reservation_valid")
    for _ in range(20):
        assert b.get("o_sc_write_pending")
        assert b.get("o_atomic_live") and b.sc_writes == []
        await b.tick()
    await b.set(i_sc_result_ready=1)
    await b.tick()
    await b.set(i_sc_result_ready=0, i_sc_commit=1)
    await b.tick()
    await b.set(i_sc_commit=0)
    await b.tick(20)
    assert b.get("o_sc_write_pending") and b.get("o_block_valid") == 1
    await b.store(address, 92, atomic=True)
    await b.wait("o_sc_write_pending", 0)
    assert b.sc_writes == [7]
    assert await b.dma(address) & ((1 << 64) - 1) == 92
    await b.dma(address, 100, 255)
    assert not b.get("i_reservation_valid")
    await b.set(i_sc_valid=1)
    await b.wait("o_sc_ready")
    await b.tick()
    await b.set(i_sc_valid=0)
    await b.wait("o_sc_result_valid")
    assert not b.get("o_sc_success") and not b.get("o_sc_error")


@cocotb.test()
async def resident_atomic_serializes_agent_request(dut: Any) -> None:
    """Home readers and writers wait for the local owner's installed bytes."""
    for sc in (False, True):
        for write in (False, True):
            b = Cluster(dut)
            await b.reset()
            address = 0x80000000
            await b.store(address, 17)
            await b.wait("o_pending_store", 0)
            await b.set(i_read_tag=11)
            if sc:
                await b.set(
                    i_reservation_valid=1,
                    i_reservation_addr=address,
                    i_reservation_size=3,
                    i_sc_valid=1,
                    i_sc_address=address,
                    i_sc_size=3,
                    i_sc_tag=11,
                )
                await b.wait("o_sc_ready")
                await b.tick()
                await b.set(i_sc_valid=0)
                await b.wait("o_sc_result_valid")
                assert b.get("o_sc_success") and not b.get("o_sc_error")
                await b.set(i_sc_result_ready=1)
                await b.tick()
                await b.set(i_sc_result_ready=0)
            else:
                assert await b.read(address, kind=2) == 17
            assert int(dut.hart.atomic_local_q.value) and b.get("o_atomic_live")
            q = pack((2, 2), (2, 3), (4, 9), (1, 0))
            await b.set(
                i_agent_valid=1,
                i_agent_d=pack(
                    (4, 8 if write else 7),
                    (9, q),
                    (b.p, address),
                    (5, 0),
                    (3, 5),
                    (32, 2 if write else 0),
                    (1, 0),
                    (1, 0),
                    (1, 0),
                    (256, 0xAB00 if write else 0),
                ),
            )
            await b.wait("o_agent_ready")
            await b.tick()
            await b.set(i_agent_valid=0)
            offered = False
            for _ in range(60):
                offered |= bool(int(dut.hart.i_p_valid.value))
                assert not b.get("o_agent_g_valid")
                assert not b.get("o_cut_hold")
                assert not int(dut.hart.o_p_ready.value)
                await b.tick()
            assert offered, "home did not offer its conflicting probe"
            if sc:
                await b.set(i_sc_commit=1)
                await b.tick()
                await b.set(i_sc_commit=0)
            await b.set(
                i_write_atomic=1,
                i_write_sc=int(sc),
                i_write_tag=11,
                i_address=address,
                i_write_mask=255,
                i_write_data=18,
            )
            await b.tick()
            await b.set(i_write_mask=0)
            await b.wait("o_write_done")
            assert b.get("o_sc_write_done") == sc
            assert b.get("o_atomic_live") and not b.get("o_agent_g_valid")
            await b.wait("o_agent_g_valid")
            assert not b.get("o_atomic_live")
            grant = unpack(b.get("o_agent_g"), (3, 9, 6, b.p, 256, 1))
            assert grant[1] == q and not grant[5]
            if not write:
                assert grant[4] & ((1 << 64) - 1) == 18
            await b.set(i_agent_g_ready=1)
            await b.tick()
            await b.set(
                i_agent_g_ready=0,
                i_agent_c_valid=1,
                i_agent_c=pack((9, q), (6, grant[2]), (b.p, address), (2, 0), (1, 0)),
            )
            await b.wait("o_agent_c_ready")
            await b.tick()
            await b.set(i_agent_c_valid=0)
            await b.wait("o_agent_u_valid")
            await b.set(i_agent_u_ready=1)
            await b.tick()
            await b.set(i_agent_u_ready=0)
            if write:
                assert await b.dma(address) & ((1 << 64) - 1) == 0xAB12


@cocotb.test()
async def full_read_queue_yields_to_probe_and_responses_rotate(dut: Any) -> None:
    """Check dirty shared/invalidation replies with all CPU read IDs occupied."""
    for write in (False, True):
        b = Cluster(dut)
        await b.reset()
        address = 0x80000000
        await b.store(address, 0x1234)
        await b.wait("o_pending_store", 0)
        for slot in range(8):
            await b.set(
                i_read_valid=1,
                i_read_id=slot,
                i_read_kind=0,
                i_read_size=3,
                i_address=address,
            )
            await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(150)
        assert b.get("o_read_valid")
        if write:
            await b.dma(address, 0xCD, mask=1)
            assert address in b.cuts
        else:
            assert await b.dma(address) & ((1 << 64) - 1) == 0x1234
        seen = []
        for _ in range(8):
            await b.wait("o_read_valid")
            seen.append(b.get("o_read_id"))
            assert b.get("o_read_data") == 0x1234
            await b.set(i_read_ready=1)
            await b.tick()
            await b.set(i_read_ready=0)
            if seen[-1] < 2:
                await b.set(i_read_valid=1, i_read_id=seen[-1])
                await b.tick()
                await b.set(i_read_valid=0)
            await b.tick(17)
        assert sorted(seen) == list(range(8))
        if write:
            assert await b.dma(address) & ((1 << 64) - 1) == 0x12CD


@cocotb.test()
async def maintenance_yields_with_unprotected_amo_and_read_traffic(dut: Any) -> None:
    """Line maintenance completes beside a waiting AMO and continued read hits."""
    b = Cluster(dut)
    await b.reset()
    address, other = 0x80000000, 0x80000040
    await b.store(address, 73)
    await b.wait("o_pending_store", 0)
    assert await b.read(other) == 0
    await b.set(
        i_atomic_protected=0,
        i_read_valid=1,
        i_read_id=7,
        i_read_kind=2,
        i_address=other,
    )
    await b.tick()
    await b.set(
        i_read_valid=0, i_maint_valid=1, i_maint_line=1, i_maint_address=address
    )
    outstanding = False
    returned = 0
    for _ in range(400):
        if b.get("o_maint_done"):
            break
        if b.get("o_read_valid"):
            assert b.get("o_read_id") == 0
            await b.set(i_read_ready=1)
            await b.tick()
            await b.set(i_read_ready=0)
            outstanding = False
            returned += 1
        if not outstanding:
            await b.set(i_read_valid=1, i_read_id=0, i_read_kind=0, i_address=other)
            await b.tick()
            await b.set(i_read_valid=0)
            outstanding = True
        await b.tick()
    else:
        raise AssertionError("maintenance starved under read traffic")
    assert returned > 0
    await b.set(i_maint_valid=0)
    assert not b.get("o_atomic_live")
    assert await b.dma(address) & ((1 << 64) - 1) == 73


@cocotb.test()
async def sc_permissions_sizes_and_repeated_progress(dut: Any) -> None:
    """Check SC from I/S/M, exact reservation matching, and repeated writes."""
    for initial in (0, 2, 3):
        b = Cluster(dut)
        await b.reset()
        address = 0x80000000
        b.memory[address] = 91
        if initial == 2:
            assert await b.read(address, kind=1) == 91
        elif initial == 3:
            await b.store(address, 91)
            await b.wait("o_pending_store", 0)
        for iteration in range(3):
            await b.set(
                i_reservation_valid=1,
                i_reservation_addr=address,
                i_reservation_size=3,
                i_sc_address=address,
                i_sc_size=3,
                i_sc_tag=7,
                i_sc_valid=1,
            )
            await b.wait("o_sc_ready")
            await b.tick()
            await b.set(i_sc_valid=0)
            await b.wait("o_sc_result_valid")
            assert b.get("o_sc_success") and not b.get("o_sc_error")
            await b.set(i_sc_result_ready=1, i_sc_commit=1)
            await b.tick()
            await b.set(i_sc_result_ready=0, i_sc_commit=0)
            await b.store(address, 92 + iteration, atomic=True)
            await b.wait("o_atomic_live", 0)
            assert b.sc_writes == [7] * (iteration + 1)
        assert await b.dma(address) & ((1 << 64) - 1) == 94
        for reserved_address, reserved_size in ((address, 2), (address + 8, 3)):
            await b.set(
                i_reservation_valid=1,
                i_reservation_addr=reserved_address,
                i_reservation_size=reserved_size,
                i_sc_valid=1,
            )
            await b.wait("o_sc_ready")
            await b.tick()
            await b.set(i_sc_valid=0)
            await b.wait("o_sc_result_valid")
            assert not b.get("o_sc_success") and not b.get("o_sc_error")
            assert b.sc_writes == [7] * 3
            await b.set(i_sc_result_ready=1)
            await b.tick()
            await b.set(i_sc_result_ready=0)
            await b.wait("o_atomic_live", 0)


@cocotb.test()
async def registered_store_survives_maintenance_entry(dut: Any) -> None:
    """Check a registered SQ write after its launch credit meets a line clean."""
    b = Cluster(dut)
    await b.reset()
    address = 0x80000000
    await b.store(address, 55)
    await b.wait("o_pending_store", 0)
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(
        i_maint_valid=1,
        i_maint_line=1,
        i_maint_address=address,
        i_address=address,
        i_write_data=99,
        i_write_mask=255,
        i_write_atomic=0,
    )
    assert not b.get("o_store_ready")
    await b.tick()
    await b.set(i_write_mask=0)
    await b.wait("o_write_done")
    await b.wait("o_pending_store", 0)
    await b.wait("o_maint_done")
    await b.set(i_maint_valid=0)
    await b.tick()
    assert await b.dma(address) & ((1 << 64) - 1) == 99


@cocotb.test()
async def test_demand_counters_exclude_probe_and_maintenance(dut: Any) -> None:
    """Count one demand decision across retries and private dirty probes."""
    cluster = Cluster(dut)
    await cluster.reset()
    assert await cluster.read(0x8000) == 0
    await cluster.tick(10)
    assert cluster.perf["l1d"][:3] == [1, 0, 1]
    assert cluster.perf["l2"][:3] == [1, 0, 1]
    assert cluster.perf["l1d"][4] > 0 and cluster.perf["l2"][4] > 0
    # The L2's demand refill is the one line read memory accepted; the L1D
    # leaves its refill fields zero and this harness does not prefetch.
    assert cluster.perf["l2_refills"] == [1, 0] and len(cluster.memory_reads) == 1
    assert cluster.perf["l1d_refills"] == [0, 0]
    assert await cluster.read(0x8000) == 0
    await cluster.tick(10)
    assert cluster.perf["l1d"][:3] == [2, 1, 1]
    assert cluster.perf["l2"][:3] == [1, 0, 1]
    await cluster.store(0x8000, 0x12345678)
    await cluster.wait("o_pending_store", 0)
    await cluster.tick(10)
    assert cluster.perf["l1d"][:3] == [3, 1, 2]
    assert cluster.perf["l2"][:3] == [2, 1, 1]
    before = cluster.perf["l1d"][:4]
    assert (await cluster.dma(0x8000)) & ((1 << 64) - 1) == 0x12345678
    await cluster.tick(10)
    assert cluster.perf["l1d"][:4] == before
    assert cluster.perf["l2"][:3] == [3, 2, 1]
    await cluster.dma(0xA000, data=0xABCDEF, mask=255)
    await cluster.tick(10)
    assert cluster.perf["l2_write"][0] == 1
    assert cluster.perf["l2_write"][1] > 0
    assert cluster.perf["l1d"][:4] == before
    # The partial DMA write's fill reads its line: a second demand refill.
    assert cluster.perf["l2_refills"] == [2, 0] and len(cluster.memory_reads) == 2
    await cluster.store(0x8000, 0x98765432)
    await cluster.wait("o_pending_store", 0)
    await cluster.tick(10)
    before_l1d = cluster.perf["l1d"][:4]
    before_l2 = cluster.perf["l2"][:4]
    await cluster.set(i_maint_valid=1, i_maint_line=0)
    await cluster.wait("o_maint_done")
    await cluster.set(i_maint_valid=0)
    await cluster.tick(10)
    assert cluster.perf["l1d"][:4] == before_l1d
    assert cluster.perf["l2"][:4] == before_l2
    assert cluster.perf["l2_refills"] == [len(cluster.memory_reads), 0]
    assert cluster.perf["l1d_refills"] == [0, 0]


@cocotb.test()
async def stores_combine_behind_a_held_grant(dut: Any) -> None:
    """Count a combined scalar once as a buffer hit and keep both stores' bytes."""
    b = Cluster(dut)
    await b.reset()
    a, c = 0x80000000, 0x80000040
    await b.set(i_hold_grant=1)
    await b.store(a, 1)
    await b.store(c, 2)
    await b.store(c + 8, 3)
    await b.tick(4)
    await b.set(i_hold_grant=0)
    await b.wait("o_pending_store", 0)
    await b.tick(10)
    # Two record lookups miss; the third scalar combines before either miss.
    assert b.perf["l1d_combined"] == [1, 0]
    assert b.perf["l1d"][:3] == [2, 0, 2]
    assert b.perf["l2_combined"] == [0, 0]
    assert await b.dma(c) & ((1 << 128) - 1) == 2 | (3 << 64)
    assert await b.dma(a) & ((1 << 64) - 1) == 1


async def run_loads_in_flight(dut: Any, hold_grants: bool) -> int:
    """Return the peak live endpoint count over seven misses and a DMA write."""
    b = Cluster(dut)
    await b.reset()
    # A first request's grant comes from its fill soon after the memory
    # response, so misses overlap only behind a read of this length.
    b.read_delay = 31
    base = 0x80000000
    # Six sectors in distinct L2 lines, then one sharing the first one's line.
    sectors = [base + 0x40 * n for n in range(6)] + [base + 0x20]
    for n, sector in enumerate(sectors):
        line = sector & ~63
        b.memory[line] = b.memory.get(line, 0) | ((0x1000 + n) << (8 * (sector & 63)))
    reads = [*sectors, sectors[0]]
    await b.set(i_hold_grant=int(hold_grants))
    for slot, address in enumerate(reads):
        await b.set(
            i_read_valid=1,
            i_read_id=slot,
            i_read_kind=0,
            i_read_size=3,
            i_address=address,
        )
        await b.tick()
    await b.set(i_read_valid=0)
    peak = 0
    for _ in range(100 if hold_grants else 12):
        peak = max(peak, bin(int(dut.hart.live.value)).count("1"))
        await b.tick()
    await b.set(i_hold_grant=0)
    # A DMA write to an unread sector runs while the reads are in flight.
    await b.dma(base + 0x40 * 6, 0xAB, mask=1)
    expected = {
        slot: 0x1000 + sectors.index(address) for slot, address in enumerate(reads)
    }
    seen = {}
    for _ in range(len(reads)):
        for _ in range(2000):
            peak = max(peak, bin(int(dut.hart.live.value)).count("1"))
            if b.get("o_read_valid"):
                break
            await b.tick()
        assert b.get("o_read_valid") and not b.get("o_read_error")
        seen[b.get("o_read_id")] = b.get("o_read_data")
        await b.set(i_read_ready=1)
        await b.tick()
        await b.set(i_read_ready=0)
    assert seen == expected
    assert await b.dma(base + 0x40 * 6) & 0xFF == 0xAB
    return peak


@cocotb.test()
async def loads_in_flight_across_lines(dut: Any) -> None:
    """Check misses in flight under the home's own timing, a waiter and a DMA write."""
    peak = await run_loads_in_flight(dut, hold_grants=False)
    misses = len(dut.hart_d_valid)
    # With up to three endpoints, every load endpoint holds a miss before the
    # first grant returns. With more, early misses complete before the last
    # ones issue.
    if misses <= 3:
        assert peak == (1 if misses == 1 else misses - 1), peak
    else:
        assert peak >= 3, peak
    dut._log.info("peak live endpoints %d of %d", peak, misses)


@cocotb.test()
async def loads_in_flight_with_held_grants(dut: Any) -> None:
    """Hold grants until every load endpoint holds a miss, then drain them."""
    peak = await run_loads_in_flight(dut, hold_grants=True)
    misses = len(dut.hart_d_valid)
    assert peak == (1 if misses == 1 else misses - 1), peak


@cocotb.test()
async def speculative_fill_then_dma_write(dut: Any) -> None:
    """Order a DMA write after witnessed speculative GetS requests at the home."""
    if len(dut.hart_d_valid) < 8:
        return
    b = Cluster(dut)
    await b.reset()
    base = 0x80000000
    await b.set(i_hold_grant=1)
    for slot in range(3):
        await b.set(
            i_read_valid=1,
            i_read_id=slot,
            i_read_kind=0,
            i_read_size=3,
            i_address=base + 32 * slot,
        )
        await b.tick()
    await b.set(i_read_valid=0)
    target = base + 96
    for _ in range(300):
        if target in b.speculative_requests:
            break
        await b.tick()
    assert target in b.speculative_requests
    assert int(dut.hart.live.value) & int(dut.hart.ld_prefetch_q.value)
    await b.set(i_hold_grant=0)
    await b.dma(target, 0xABCDE123, mask=255)
    assert target in b.cuts
    responses = {}
    for _ in range(3):
        await b.wait("o_read_valid")
        assert not b.get("o_read_error")
        responses[b.get("o_read_id")] = b.get("o_read_data")
        await b.set(i_read_ready=1)
        await b.tick()
        await b.set(i_read_ready=0)
    assert responses == {0: 0, 1: 0, 2: 0}
    assert await b.read(target, slot=7) == 0xABCDE123


@cocotb.test()
async def dma_preserves_held_attached_grant_answers(dut: Any) -> None:
    """Keep attached grant snapshots through a DMA cut and reacquire its new bytes."""
    if len(dut.hart_d_valid) < 2:
        return

    class CheckedCluster(Cluster):
        """Check every accepted load against an independently ordered memory image."""

        def __init__(self, dut: Any) -> None:
            super().__init__(dut)
            self.expected: dict[int, int] = {}
            self.seen: list[int] = []
            self.demands: list[int] = []
            self.merged = self.answered = 0

        async def tick(self, count: int = 1) -> None:
            for _ in range(count):
                if not self.get("i_rst"):
                    if self.get("o_read_valid") and self.get("i_read_ready"):
                        slot = self.get("o_read_id")
                        assert slot in self.expected, (
                            f"Unexpected or duplicate load {slot}"
                        )
                        assert not self.get("o_read_error")
                        assert self.get("o_read_data") == self.expected.pop(slot)
                        self.seen.append(slot)
                    self.merged |= int(dut.hart.merge_attach_slots.value) | int(
                        dut.hart.path_attach_slots.value
                    )
                    self.answered |= int(dut.hart.grant_answer_slots.value)
                    accepted = int(dut.hart_d_valid.value) & int(dut.hart_d_ready.value)
                    width = self.p + 312
                    for ep in range(len(dut.hart_d_valid)):
                        if accepted >> ep & 1:
                            bits = (int(dut.hart_d.value) >> (width * ep)) & (
                                (1 << width) - 1
                            )
                            request = unpack(
                                bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256)
                            )
                            self.demands.append(request[2])
                await super().tick()

    b = CheckedCluster(dut)
    await b.reset()
    base = 0x8000F000
    model = bytearray(range(64))
    b.memory[base] = int.from_bytes(model, "little")

    async def issue(slot: int, offset: int) -> None:
        assert slot not in b.expected
        b.expected[slot] = int.from_bytes(model[offset : offset + 8], "little")
        await b.set(
            i_read_valid=1,
            i_read_id=slot,
            i_read_kind=0,
            i_read_size=3,
            i_address=base + offset,
        )
        await b.tick()
        await b.set(i_read_valid=0)

    await b.set(i_hold_grant=1)
    await issue(0, 0)
    for _ in range(200):
        if b.demands:
            break
        await b.tick()
    assert b.demands == [base]
    for slot in range(1, 4):
        await issue(slot, slot * 8)
    for _ in range(200):
        if int(dut.hart.rd_wait_q.value) & 14 == 14:
            break
        await b.tick()
    assert int(dut.hart.rd_wait_q.value) & 14 == 14 and b.merged & 14
    await b.set(i_hold_grant=0)
    for _ in range(500):
        if b.answered & 15 == 15 and not int(dut.hart.live.value):
            break
        await b.tick()
    assert b.answered & 15 == 15 and not int(dut.hart.live.value)
    assert b.get("o_read_valid") and not b.seen
    held = (b.get("o_read_id"), b.get("o_read_data"))
    replacement = bytes(range(64, 96))
    mask = 0xF0FF0F3C
    await b.dma(base, int.from_bytes(replacement, "little"), mask=mask)
    for offset, value in enumerate(replacement):
        if mask >> offset & 1:
            model[offset] = value
    assert base in b.cuts and not b.seen
    assert b.get("o_read_valid") and held == (b.get("o_read_id"), b.get("o_read_data"))
    await issue(4, 8)
    for _ in range(200):
        if len(b.demands) == 2:
            break
        await b.tick()
    assert b.demands == [base, base]
    await b.set(i_read_ready=1)
    for _ in range(500):
        if not b.expected:
            break
        await b.tick()
    assert not b.expected and sorted(b.seen) == list(range(5))
    await b.tick(40)
    assert not b.get("o_read_valid") and not int(dut.hart.rd_wait_q.value)


@cocotb.test()
async def single_cycle_reset_during_traffic(dut: Any) -> None:
    """Reset for one cycle at each stage of a miss and a store, then run cleanly."""
    b = Cluster(dut)
    await b.reset()
    target = 0x80001000
    live_in_reset = 0
    for delay in range(48):
        await b.wait("o_store_ready")
        await b.set(
            i_address=target,
            i_read_id=0,
            i_read_kind=0,
            i_read_size=3,
            i_read_valid=1,
        )
        await b.tick()
        await b.set(
            i_read_valid=0,
            i_address=target + 0x40,
            i_write_data=delay,
            i_write_mask=255,
        )
        await b.tick()
        await b.set(i_write_mask=0)
        await b.tick(delay)
        await b.set(i_rst=1)
        # Outputs may stay live in this cycle; every receiver takes the reset.
        live_in_reset |= int(dut.hart_d_valid.value) | int(dut.hart_c_valid.value)
        await b.tick()
        await b.set(i_rst=0)
        assert not int(dut.hart_d_valid.value) and not int(dut.hart_c_valid.value)
        assert not b.get("o_read_valid") and not b.get("o_write_done")
        b.responses.clear()
        await b.tick(30)
        assert await b.read(target + 0x80, slot=delay % 8) == 0
    assert live_in_reset


@cocotb.test()
async def l1d_miss_l2_hit_round_trip_latency(dut: Any) -> None:
    """Measure L1D-miss to L2-hit round-trip cycles with HOME_FAST_TAG_LAUNCH off and on."""
    b = Cluster(dut)
    await b.reset()
    fast = bool(int(dut.HOME_FAST_TAG_LAUNCH.value))
    links = int(dut.LINK_STAGES.value)
    misses = len(dut.hart_d_valid)
    base = 0x80002000
    model = bytearray((i * 19 + 3) & 255 for i in range(b.line))
    b.memory[base] = int.from_bytes(model, "little")

    # Warm the 64-byte L2 line by reading its lower 32-byte sector. The upper
    # 32-byte sector (base + 32) is resident in L2 and absent from L1D.
    expected_lo = int.from_bytes(model[0:8], "little")
    expected_hi = int.from_bytes(model[32:40], "little")
    assert await b.read(base, slot=0) == expected_lo
    # Drain release U and let the home return fully idle.
    await b.tick(30)
    # coherence_home_array phase_t: Init=0, InitDrain=1, Idle=2.
    assert int(dut.home.array.phase_q.value) == 2
    assert int(dut.home.completions.work_selected_q.value) == 0
    reads_before = len(b.memory_reads)
    l2_hits_before = b.perf["l2"][1]
    l2_misses_before = b.perf["l2"][2]

    # Issue a directed read to the upper sector: L1D miss, L2 hit.
    target = base + 32 if b.line == 64 else base
    expected = expected_hi if b.line == 64 else expected_lo
    if b.line == 32:
        # Evict from L1D via line maintenance so target misses L1D and hits L2.
        await b.set(i_maint_valid=1, i_maint_line=1, i_maint_address=target)
        await b.tick()
        await b.set(i_maint_valid=0)
        await b.wait("o_maint_done")
        await b.tick(20)

    start_cycle = b.cycle
    d_accept_cycle = None
    tag_fire_cycle = None
    grant_cycle = None
    direct_d_seen = False
    direct_tag_seen = False

    await b.set(
        i_address=target,
        i_read_id=1,
        i_read_kind=0,
        i_read_size=3,
        i_read_valid=1,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    if not fast:
        assert not hasattr(dut.home.completions, "gen_fast_state")
    for _ in range(200):
        if fast and int(dut.home.completions.gen_fast_state.direct_d_select.value):
            direct_d_seen = True
        if int(dut.home.direct_tag_valid.value):
            direct_tag_seen = True
        if (
            d_accept_cycle is None
            and int(dut.home.i_d_valid.value)
            and int(dut.home.o_d_ready.value)
        ):
            d_accept_cycle = b.cycle
        if tag_fire_cycle is None and int(dut.home.array.request_fire.value):
            tag_fire_cycle = b.cycle
        if grant_cycle is None and int(dut.home.o_g_valid.value):
            grant_cycle = b.cycle
        if b.get("o_read_valid"):
            break
        await b.tick()
    else:
        raise AssertionError("L1D-miss/L2-hit read did not return")

    resp_cycle = b.cycle
    assert b.get("o_read_id") == 1 and not b.get("o_read_error")
    assert b.get("o_read_data") == expected
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    await b.tick(10)

    # Confirm it was a true L2 hit (zero memory reads, +1 L2 hit, +0 L2 miss).
    assert len(b.memory_reads) == reads_before
    assert b.perf["l2"][1] == l2_hits_before + 1
    assert b.perf["l2"][2] == l2_misses_before
    assert d_accept_cycle is not None
    assert tag_fire_cycle is not None
    assert grant_cycle is not None

    round_trip = resp_cycle - start_cycle
    home_d_to_tag = tag_fire_cycle - d_accept_cycle
    home_d_to_grant = grant_cycle - d_accept_cycle
    dut._log.info(
        f"cluster L1D-miss/L2-hit fast={int(fast)} links={links} misses={misses} "
        f"round_trip={round_trip} home_d_to_tag={home_d_to_tag} "
        f"home_d_to_grant={home_d_to_grant}"
    )
    assert direct_d_seen == fast
    assert direct_tag_seen == fast
    assert home_d_to_tag == (1 if fast else 3)
    assert home_d_to_grant == (10 if fast else 12)
    if links == 0 and misses == 1:
        # Endpoint 0 answers after L1D installation: 27 cycles off, 25 on (-2).
        assert round_trip == (25 if fast else 27)
    elif links == 0 and misses >= 2:
        # Nonzero load endpoints answer on the grant's first lookup cycle:
        # 22 cycles off, 20 on (-2).
        assert round_trip == (20 if fast else 22)
