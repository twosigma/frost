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

"""Check progress with younger store grants and seated DMA readers."""

from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_cluster_stress import (
    BASE,
    CTAG_BITS,
    STALL_CYCLES,
    ClusterStress,
    DmaRequest,
    pack,
    unpack,
)


def _agent_q(agent_id: int) -> int:
    """Pack a legal DMA requester identity for the given agent id."""
    return pack((2, 2), (2, 3), (4, agent_id), (1, 0))


def take_response[Reply: tuple[int, ...]](
    responses: list[Reply],
    cycle: int,
    hold_reads: bool,
    address: int | None = None,
    *,
    is_write: Callable[[int], bool] | None = None,
    hold_writes: bool = False,
) -> Reply | None:
    """Return one due reply, bypassing responses that are held.

    Both cluster models queue (due cycle, ID, data, address) with an
    optional write mask. By default ID bit 4 selects a write response.
    A request scoreboard can supply its recorded direction instead.
    """
    for index, response in enumerate(responses):
        due, ident, _, addr = response[:4]
        write = bool(ident & 16) if is_write is None else is_write(ident)
        held = (
            hold_writes
            if write
            else hold_reads and (address is None or address == addr)
        )
        if due <= cycle and not held:
            return responses.pop(index)
    return None


class FillCycle(ClusterStress):
    """Gate memory responses and the release channel independently."""

    def __init__(self, dut: Any) -> None:
        """Start with all channels unheld and no active DMA requests."""
        super().__init__(dut, 0)
        self.hold_reads = False
        self.hold_writes = False
        self.hold_release = False
        self.dmas: dict[int, DmaRequest] = {}
        self.read_addresses: set[int] = set()

    async def drive_environment(self) -> None:
        """Deliver ready memory responses unless held by the test."""
        response = take_response(
            self.responses,
            self.cycle,
            self.hold_reads,
            is_write=lambda ident: self.mem.live[ident].write,
            hold_writes=self.hold_writes,
        )
        self.cut_age = self.cut_age + 1 if self.get("o_cut_inval_valid") else 0
        if self.get("o_mem_req_valid") and not self.get("o_mem_req_write"):
            self.read_addresses.add(self.get("o_mem_req_addr"))
        await self.set(
            i_mem_resp_valid=int(response is not None),
            i_mem_resp_id=response[1] if response else 0,
            i_mem_resp_data=response[2] if response else 0,
            i_cut_admit_ready=1,
            i_cut_inval_done=int(self.cut_age >= 3),
            i_hold_release=int(self.hold_release),
        )

    async def step_dmas(self) -> None:
        """Advance all active DMA read requests by one cycle."""
        for agent_id in [aid for aid, req in self.dmas.items() if req.phase >= 4]:
            del self.dmas[agent_id]
        for req in self.dmas.values():
            req.wait += 1
            if req.wait > STALL_CYCLES:
                self.fail(f"DMA stalled: {req}")

        # Snapshot per-channel candidates so a request advances at most one phase
        # per clock edge.
        send_id = next(
            (aid for aid, req in self.dmas.items() if req.phase == 0),
            None,
        )
        comp_id = next(
            (aid for aid, req in self.dmas.items() if req.phase == 2),
            None,
        )
        wait_grant = {
            _agent_q(aid): req for aid, req in self.dmas.items() if req.phase == 1
        }
        wait_release = {
            _agent_q(aid): req for aid, req in self.dmas.items() if req.phase == 3
        }

        d_valid = int(send_id is not None)
        d_payload = 0
        if send_id is not None:
            req = self.dmas[send_id]
            d_payload = pack(
                (4, 7),
                (9, _agent_q(send_id)),
                (self.p, req.sector),
                (5, 0),
                (3, 5),
                (32, 0),
                (1, 0),
                (1, 0),
                (1, 0),
                (256, 0),
                (CTAG_BITS, 0),
            )

        c_valid = int(comp_id is not None)
        c_payload = 0
        if comp_id is not None:
            req = self.dmas[comp_id]
            c_payload = pack(
                (9, _agent_q(comp_id)),
                (6, req.tid),
                (self.p, req.sector),
                (2, 0),
                (1, 0),
            )

        g_ready = 0
        grant_req: DmaRequest | None = None
        grant_data = 0
        grant_tid = 0
        if self.get("o_agent_g_valid"):
            grant = unpack(self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
            grant_req = wait_grant.get(grant[1])
            if grant_req is None or grant[5]:
                self.fail(f"bad DMA grant {grant}")
            g_ready = 1
            grant_tid = grant[2]
            grant_data = grant[4]

        u_ready = 0
        rel_req: DmaRequest | None = None
        if self.get("o_agent_u_valid"):
            rel = unpack(self.get("o_agent_u"), (9, 6, self.p))
            rel_req = wait_release.get(rel[0])
            if rel_req is None:
                self.fail(f"unexpected DMA release {rel}")
            u_ready = 1

        await self.set(
            i_agent_valid=d_valid,
            i_agent_d=d_payload,
            i_agent_g_ready=g_ready,
            i_agent_c_valid=c_valid,
            i_agent_c=c_payload,
            i_agent_u_ready=u_ready,
        )

        if send_id is not None and self.get("o_agent_ready"):
            req = self.dmas[send_id]
            req.phase = 1
            req.issue = self.installed
        if grant_req is not None:
            grant_req.tid = grant_tid
            grant_req.phase = 2
            self.check_dma_read(grant_req, grant_data)
        if comp_id is not None and self.get("o_agent_c_ready"):
            self.dmas[comp_id].phase = 3
        if rel_req is not None:
            rel_req.phase = 4

    async def step(self, count: int = 1) -> None:
        """Advance the cluster and all active DMA requests."""
        for _ in range(count):
            await self.drive_environment()
            await self.step_dmas()
            await self.edge()

    async def store(self, address: int, data: int) -> None:
        """Present an eight-byte store on the cycle after its credit."""
        await self.wait_for(lambda: self.get("o_store_ready"), "store credit")
        await self.step()
        await self.drive_environment()
        await self.step_dmas()
        await self.set(i_address=address, i_write_data=data, i_write_mask=0xFF)
        self.record_store(address, data, 0xFF)
        await self.edge()
        await self.set(i_write_mask=0)

    async def wait_for(self, condition: Callable[[], int | bool], name: str) -> None:
        """Require the named event before its cycle budget expires."""
        for _ in range(2000):
            if condition():
                return
            await self.step()
        self.fail(f"timed out waiting for {name}")

    def read(self, sector: int, agent_id: int = 13) -> None:
        """Start a DMA read that checks the sector's final data."""
        assert agent_id not in self.dmas
        self.dmas[agent_id] = DmaRequest(sector, final=True)


@cocotb.test()
async def seated_reader_holds_fill_behind_younger_store(dut: Any) -> None:
    """Drain the head store while a reader holds the younger store's fill."""
    b = FillCycle(dut)
    await b.reset()
    # With four or more endpoints a head store miss can borrow a free endpoint
    # while endpoint 0 holds an installed store. There the head shares the
    # resident store's home set (the eight-endpoint build has a 2 KiB home
    # with eight sets), which keeps it on endpoint 0.
    resident, younger = BASE + 128, BASE + 64
    head = BASE + 640 if len(dut.o_live_stores) >= 4 else BASE
    b.hold_release = True
    await b.store(resident, 0x11)
    await b.wait_for(lambda: not b.get("o_pending_store"), "resident store install")
    assert b.get("o_live_stores") == 1

    # The held release keeps endpoint 0 busy while the younger store takes
    # a fill through a borrowed endpoint. The reader then joins that fill.
    b.hold_reads = True
    await b.store(head, 0x22)
    await b.step(20)
    await b.store(younger, 0x33)
    await b.wait_for(lambda: younger in b.read_addresses, "younger store's memory read")
    assert head not in b.read_addresses
    mask = int(dut.home.fill_live_q.value)
    assert mask.bit_count() == 1
    fill = mask.bit_length() - 1
    seats = dut.home.fill_seat_count_q[fill]
    assert int(seats.value) == 1
    b.read(younger)
    await b.wait_for(
        lambda: int(seats.value) == 2, "DMA reader seated beside the younger store"
    )
    b.hold_reads = False
    await b.wait_for(lambda: b.hget("ep_grant_valid") & ~1, "held younger grant")
    assert 13 in b.dmas and b.dmas[13].phase == 1
    assert int(dut.home.fill_live_q.value) == mask
    dut._log.info("cycle %d: younger store grant held, fill %#x", b.cycle, mask)

    # The head takes a second fill while the younger grant and reader wait.
    b.hold_release = False
    await b.wait_for(lambda: head in b.read_addresses, "head store's memory read")
    assert int(dut.home.fill_live_q.value).bit_count() == 2
    assert 13 in b.dmas and b.dmas[13].phase == 1
    await b.wait_for(lambda: not b.get("o_pending_store"), "both stores drained")
    await b.wait_for(lambda: not b.dmas, "seated DMA read complete")
    assert b.installed == b.acks == b.pushed == 3
    dut._log.info("cycle %d: stores and seated reader drained", b.cycle)

    for sector in (resident, head):
        b.read(sector)
        await b.wait_for(lambda: not b.dmas, "final DMA read complete")


@cocotb.test()
async def seated_readers_hold_three_fills_behind_borrowed_stores(dut: Any) -> None:
    """Drain the head store on a fourth fill while three borrowed fills wait."""
    if len(dut.hart.live) < 6:
        return
    b = FillCycle(dut)
    await b.reset()
    resident = BASE + 256
    # The head shares the resident store's home set (a 2 KiB home with eight
    # sets), so it waits for endpoint 0 instead of borrowing a free endpoint.
    head = BASE + 768
    youngers = (BASE + 64, BASE + 128, BASE + 192)
    agent_ids = (13, 14, 15)

    b.hold_release = True
    await b.store(resident, 0x11)
    await b.wait_for(lambda: not b.get("o_pending_store"), "resident store install")
    assert b.get("o_live_stores") == 1

    # Endpoint 0 stays held on resident's release while three younger stores
    # each take a distinct home fill through the three borrowed endpoints.
    b.hold_reads = True
    await b.store(head, 0x22)
    await b.step(20)
    for idx, sector in enumerate(youngers):
        await b.store(sector, 0x33 + 0x11 * idx)
    await b.wait_for(
        lambda: all(sector in b.read_addresses for sector in youngers),
        "three younger stores' memory reads",
    )
    assert head not in b.read_addresses
    mask = int(dut.home.fill_live_q.value)
    assert mask.bit_count() == 3
    fills = [idx for idx in range(len(dut.home.fill_live_q)) if (mask >> idx) & 1]
    assert all(int(dut.home.fill_seat_count_q[idx].value) == 1 for idx in fills)

    for agent_id, sector in zip(agent_ids, youngers, strict=True):
        b.read(sector, agent_id=agent_id)
    await b.wait_for(
        lambda: all(int(dut.home.fill_seat_count_q[idx].value) == 2 for idx in fills),
        "three DMA readers seated beside the three younger stores",
    )

    b.hold_reads = False
    await b.wait_for(
        lambda: (b.hget("ep_grant_valid") & ~1).bit_count() == 3,
        "three held younger grants",
    )
    assert all(aid in b.dmas and b.dmas[aid].phase == 1 for aid in agent_ids)
    assert int(dut.home.fill_live_q.value) == mask
    dut._log.info("cycle %d: three younger grants held, fills %#x", b.cycle, mask)

    # The head store acquires on the fourth fill while all three borrowed
    # grants and their seated DMA readers remain pinned.
    b.hold_release = False
    await b.wait_for(lambda: head in b.read_addresses, "head store's memory read")
    assert int(dut.home.fill_live_q.value).bit_count() == 4
    assert all(aid in b.dmas and b.dmas[aid].phase == 1 for aid in agent_ids)
    await b.wait_for(lambda: not b.get("o_pending_store"), "all stores drained")
    await b.wait_for(lambda: not b.dmas, "all three seated DMA reads complete")
    assert b.installed == b.acks == b.pushed == 5
    dut._log.info("cycle %d: four-fill stores and seated readers drained", b.cycle)

    for sector in (resident, head):
        b.read(sector)
        await b.wait_for(lambda: not b.dmas, "final DMA read complete")
