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

"""Exercise frost_cluster_memory's real D fast path, DMA, line client and prefetcher."""

from collections import deque
from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.axi.write_responses import WriteEdge, check_single_write
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.coherence_oracle import Demand, reply_keys, unpack

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

GET_S = 0
GET_M = 1
DMA_READ = 7
DMA_WRITE = 8
GRANT_S = 0
GRANT_DATA = 3
GRANT_ACK = 4


def merge_sector(base_sector: int, wdata: int, mask: int) -> int:
    """Apply a 32-byte write mask to a 256-bit sector."""
    result = base_sector
    for byte in range(32):
        if (mask >> byte) & 1:
            shift = 8 * byte
            result = (result & ~(0xFF << shift)) | ((wdata >> shift & 0xFF) << shift)
    return result


class ClusterMemoryBench:
    """Drive frost_cluster_memory's hart, line-client, DMA and AXI4 ports."""

    def __init__(self, dut: Any) -> None:
        """Initialize behavioral AXI memory and protocol queues."""
        self.dut = dut
        self.tier = dut.gen_coherent_tier
        self.p = len(dut.i_coherent_req_addr)
        self.line = len(dut.i_axi_rdata) // 8
        self.cycle = 0
        self.axi_read_delay = 3
        self.axi_write_delay = 3
        self.probe_delay = 1
        self.memory: dict[int, int] = {}
        self.requests: dict[int, Demand] = {}
        # A sector's expected bytes; None leaves them unchecked.
        self.image: dict[int, int | None] = {}
        self.dma_live: dict[int, tuple[int, int | None]] = {}
        self.axi_reads: list[tuple[int, int]] = []
        self.axi_writes: list[tuple[int, int]] = []
        self.axi_write_payloads: list[tuple[int, int, int, int]] = []
        self.write_trace: list[WriteEdge] = []
        self._r_queue: list[tuple[int, int, int]] = []
        self._b_queue: list[tuple[int, int, int]] = []
        # Lines whose writes the memory refuses, keeping its bytes, with SLVERR.
        self.refused_writes: set[int] = set()
        self.fatal_expected = False
        self._aw_pending: deque[tuple[int, int]] = deque()
        self._w_pending: deque[tuple[int, int]] = deque()
        self._r_replies: list[tuple[int, int]] = []
        self.hart_grants: deque[tuple[int, ...]] = deque()
        self.hart_releases: deque[tuple[int, ...]] = deque()
        self.line_grants: deque[tuple[int, ...]] = deque()
        self.line_releases: deque[tuple[int, ...]] = deque()
        self.dma_responses: deque[tuple[int, int, int]] = deque()
        self.fast_admits: list[tuple[int, int, int]] = []
        self.d_admits: list[tuple[int, int, int]] = []
        self.pf_offers: list[tuple[int, int]] = []
        self.hart_pops: list[int] = []
        self.auto_complete_hart = True
        self.auto_complete_line = True
        self._hart_c_queue: deque[int] = deque()
        self._line_c_queue: deque[int] = deque()
        self._c_start = 0
        self._c_held: tuple[int, int] | None = None
        self.c_transfers: list[int] = []
        self.before_edge: Callable[[], None] | None = None

    def initial_line(self, line_addr: int) -> int:
        """Return a deterministic 64-byte line image for any line address."""
        return int.from_bytes(
            bytes(
                (((line_addr >> 6) * 13 + i * 29 + 7) & 0xFF) for i in range(self.line)
            ),
            "little",
        )

    def expected_sector(self, addr: int) -> int:
        """Start from initial bytes, independent of subsequent AXI writebacks."""
        line_addr = addr & -(self.line)
        data = self.initial_line(line_addr)
        shift = 8 * (addr - line_addr)
        return (data >> shift) & ((1 << 256) - 1)

    def get(self, name: str) -> int:
        """Read a top-level port."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Drive top-level inputs and let combinational logic settle."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    def hart_d_packet(
        self,
        op: int,
        addr: int,
        slot: int = 0,
        mask: int = 0,
        wdata: int = 0,
    ) -> tuple[int, int]:
        """Build a legal hart demand packet (source 0, class 0, epoch 0)."""
        q = pack((2, 0), (2, 0), (4, slot), (1, 0))
        pkt = pack(
            (4, op),
            (9, q),
            (self.p, addr),
            (5, 0),
            (3, 3),
            (32, mask),
            (1, 0),
            (1, 0),
            (1, 0),
            (256, wdata),
            (CTAG_BITS, 0),
        )
        return q, pkt

    def line_d_packet(
        self,
        op: int,
        addr: int,
        slot: int = 0,
        mask: int = 0,
        wdata: int = 0,
    ) -> tuple[int, int]:
        """Build a hart line-client demand packet (source 0, class 3, id < 8)."""
        assert op in (DMA_READ, DMA_WRITE) and 0 <= slot < 8
        q = pack((2, 0), (2, 3), (4, slot), (1, 0))
        pkt = pack(
            (4, op),
            (9, q),
            (self.p, addr),
            (5, 0),
            (3, 5),
            (32, mask),
            (1, 0),
            (1, 0),
            (1, 0),
            (256, wdata),
            (CTAG_BITS, 0),
        )
        return q, pkt

    def check_completions(self) -> None:
        """Predict the registered C winner from the four offers before each edge."""
        tier = self.tier
        offers = (
            self.get("i_coherent_c") if self.get("i_coherent_c_valid") else None,
            int(tier.dma_c.value) if int(tier.dma_c_valid.value) else None,
            int(tier.pf_c.value) if int(tier.pf_c_valid.value) else None,
            self.get("i_line_c") if self.get("i_line_c_valid") else None,
        )
        ready = (
            self.get("o_coherent_c_ready"),
            int(tier.dma_c_ready.value),
            int(tier.pf_c_ready.value),
            self.get("o_line_c_ready"),
        )
        assert int(tier.home_c_valid.value) == (self._c_held is not None)
        if self._c_held is None:
            assert not any(ready)
            for offset in range(4):
                port = (self._c_start + offset) % 4
                payload = offers[port]
                if payload is not None:
                    self._c_held = port, payload
                    break
        else:
            port, packet = self._c_held
            assert offers[port] == packet, (self.cycle, port, offers)
            assert int(tier.home_c.value) == packet, (self.cycle, port, packet)
            accept = int(tier.home_c_ready.value)
            assert ready == tuple(accept if i == port else 0 for i in range(4))
            if accept:
                self.c_transfers.append(port)
                self._c_start = (port + 1) % 4
                self._c_held = None

    def check_requests(self) -> None:
        """Bind each grant to the accepted client request before generating C."""
        for client in ("coherent", "line"):
            if self.get(f"i_{client}_d_valid") and self.get(f"o_{client}_d_ready"):
                op = Demand.decode(self.get(f"i_{client}_d"), self.p)
                assert op.q not in self.requests
                assert (op.q >> 5) == (3 if client == "line" else 0)
                op.image = self.image.get(op.address, self.expected_sector(op.address))
                self.requests[op.q] = op
            if self.get(f"i_{client}_c_valid") and self.get(f"o_{client}_c_ready"):
                c = unpack(self.get(f"i_{client}_c"), (9, 6, self.p, 2, 1))
                req = self.requests[c[0]]
                req.complete(c, req.opcode in (GET_M, DMA_WRITE))
            for channel in ("g", "u"):
                if not self.get(f"o_{client}_{channel}_valid"):
                    continue
                if client == "coherent" and not self.get(f"i_coherent_{channel}_ready"):
                    continue
                packet = self.get(f"o_{client}_{channel}")
                if channel == "g":
                    grant = unpack(packet, (3, 9, 6, self.p, 256, 1, CTAG_BITS))
                    op = self.requests[grant[1]]
                    assert op.q >> 5 == (3 if client == "line" else 0)
                    op.check_grant(grant, self.line)
                    assert all(r.tid != grant[2] for r in self.requests.values())
                    op.tid = grant[2]
                    if op.opcode == DMA_WRITE:
                        assert op.image is not None
                        self.image[op.address] = merge_sector(
                            op.image, op.data, op.mask
                        )
                else:
                    u = unpack(packet, (9, 6, self.p))
                    assert u[0] >> 5 == (3 if client == "line" else 0)
                    self.requests.pop(u[0]).release(u)
        if self.get("o_coherent_resp_valid"):
            rid = self.get("o_coherent_resp_id")
            address, updated = self.dma_live.pop(rid)
            assert not self.get("o_coherent_resp_error")
            if updated is not None:
                self.image[address] = updated
            else:
                expected = self.image.get(address, self.expected_sector(address))
                assert expected in (None, self.get("o_coherent_resp_rdata"))
        if self.get("i_coherent_req_valid") and self.get("o_coherent_req_ready"):
            rid = self.get("i_coherent_req_id")
            addr = self.get("i_coherent_req_addr")
            assert rid not in self.dma_live
            updated = None
            if self.get("i_coherent_req_write"):
                current = self.image.get(addr, self.expected_sector(addr))
                assert current is not None
                updated = merge_sector(
                    current,
                    self.get("i_coherent_req_wdata"),
                    self.get("i_coherent_req_wstrb"),
                )
            self.dma_live[rid] = (addr, updated)

    def c_packet(self, grant: tuple[int, ...], written: bool = False) -> int:
        """Encode a C completion for a received grant."""
        return pack(
            (9, grant[1]),
            (6, grant[2]),
            (self.p, grant[3]),
            (2, 2 if grant[5] else 0),
            (1, int(written)),
        )

    async def reset(self) -> None:
        """Reset cluster memory and wait for L2 tag initialization."""
        for sig in self.dut:
            if sig._name.startswith("i_"):
                sig.value = 0
        await self.set(i_rst=1, i_axi_rst=1)
        await self.tick(4)
        await self.set(
            i_rst=0,
            i_axi_rst=0,
            i_axi_arready=1,
            i_axi_awready=1,
            i_axi_wready=1,
            i_coherent_p_ready=1,
            i_coherent_wa_ready=1,
            i_coherent_g_ready=1,
            i_coherent_u_ready=1,
        )
        # Wait for L2 tag initialization to complete.
        for _ in range(128):
            await self.tick()
            if int(self.tier.home.array_init_done.value):
                break
        assert int(self.tier.home.array_init_done.value)
        # RVY: the tag controller below the home sweeps its tag state after a
        # reset and accepts no home request until the sweep ends.
        if hasattr(self.dut, "gen_tag_controller"):
            controller = self.dut.gen_tag_controller.tag_controller
            for _ in range(4096):
                if int(controller.ready_q.value):
                    break
                await self.tick()
            assert int(controller.ready_q.value)

    def queue_read(self, arid: int, araddr: int) -> None:
        """Schedule the reply to an accepted read in flat memory."""
        data = self.memory.get(araddr, self.initial_line(araddr))
        self._r_queue.append((self.cycle + self.axi_read_delay, arid, data))

    async def tick(self, count: int = 1) -> None:
        """Advance clocks while answering AXI4, probes, and queued completions."""
        for _ in range(count):
            r_item = next((x for x in self._r_queue if x[0] <= self.cycle), None)
            b_item = next((x for x in self._b_queue if x[0] <= self.cycle), None)
            reply = next((x for x in self._r_replies if x[0] <= self.cycle), None)
            hart_c = self._hart_c_queue[0] if self._hart_c_queue else None
            line_c = self._line_c_queue[0] if self._line_c_queue else None
            await self.set(
                i_clk=0,
                i_axi_rvalid=int(r_item is not None),
                i_axi_rid=r_item[1] if r_item else 0,
                i_axi_rdata=r_item[2] if r_item else 0,
                i_axi_rresp=0,
                i_axi_rlast=int(r_item is not None),
                i_axi_bvalid=int(b_item is not None),
                i_axi_bid=b_item[1] if b_item else 0,
                i_axi_bresp=b_item[2] if b_item else 0,
                i_coherent_r_valid=int(reply is not None),
                i_coherent_r=reply[1] if reply else 0,
                i_coherent_r_key=reply_keys(
                    reply[1] if reply else 0, self.p, len(self.dut.i_coherent_r_key)
                ),
                i_coherent_c_valid=int(hart_c is not None),
                i_coherent_c=hart_c if hart_c is not None else 0,
                i_line_c_valid=int(line_c is not None),
                i_line_c=line_c if line_c is not None else 0,
            )

            # Sample handshakes before rising edge.
            if not self.get("i_rst"):
                self.check_completions()
                self.check_requests()
            if self.before_edge is not None:
                self.before_edge()
            if not self.get("i_axi_rst"):
                edge = WriteEdge.sample(self.dut, "o_axi_", "i_axi_")
                if edge.active:
                    self.write_trace.append(edge)
            if r_item is not None and self.get("o_axi_rready"):
                self._r_queue.remove(r_item)
            if b_item is not None and self.get("o_axi_bready"):
                self._b_queue.remove(b_item)
            if reply is not None and self.get("o_coherent_r_ready"):
                self._r_replies.remove(reply)
            if hart_c is not None and self.get("o_coherent_c_ready"):
                self._hart_c_queue.popleft()
            if line_c is not None and self.get("o_line_c_ready"):
                self._line_c_queue.popleft()

            if self.get("o_axi_arvalid") and self.get("i_axi_arready"):
                arid = self.get("o_axi_arid")
                araddr = self.get("o_axi_araddr")
                assert self.get("o_axi_arlen") == 0
                self.axi_reads.append((self.cycle, araddr))
                self.queue_read(arid, araddr)

            if self.get("o_axi_awvalid") and self.get("i_axi_awready"):
                assert self.get("o_axi_awlen") == 0
                self._aw_pending.append(
                    (self.get("o_axi_awid"), self.get("o_axi_awaddr"))
                )
            if self.get("o_axi_wvalid") and self.get("i_axi_wready"):
                assert self.get("o_axi_wlast") == 1
                self._w_pending.append(
                    (self.get("o_axi_wdata"), self.get("o_axi_wstrb"))
                )
            while self._aw_pending and self._w_pending:
                awid, awaddr = self._aw_pending.popleft()
                wdata, wstrb = self._w_pending.popleft()
                cur = self.memory.get(awaddr, self.initial_line(awaddr))
                for byte in range(self.line):
                    if (wstrb >> byte) & 1:
                        shift = 8 * byte
                        cur = (cur & ~(0xFF << shift)) | (
                            (wdata >> shift & 0xFF) << shift
                        )
                refused = awaddr in self.refused_writes
                if not refused:
                    self.memory[awaddr] = cur
                self.axi_writes.append((self.cycle, awaddr))
                self.axi_write_payloads.append((self.cycle, awaddr, wdata, wstrb))
                self._b_queue.append(
                    (self.cycle + self.axi_write_delay, awid, 2 if refused else 0)
                )

            if self.get("o_coherent_p_valid") and self.get("i_coherent_p_ready"):
                p_fields = unpack(
                    self.get("o_coherent_p"),
                    (2, 6, 1, self.p, 2, 2, 9, 5, 3),
                )
                resp = pack(
                    (2, 0),
                    (6, p_fields[1]),
                    (1, p_fields[2]),
                    (1, 0),
                    (self.p, p_fields[3]),
                    (2, 0),
                    (1, 1),
                    (1, 0),
                    (256, 0),
                    (1, 0),
                    (1, 0),
                    (1, 0),
                    (1, 0),
                    (1, 0),
                    (CTAG_BITS, 0),
                )
                self._r_replies.append((self.cycle + self.probe_delay, resp))

            if self.get("o_coherent_g_valid") and self.get("i_coherent_g_ready"):
                grant = unpack(
                    self.get("o_coherent_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS)
                )
                self.hart_grants.append(grant)
                if self.auto_complete_hart:
                    self._hart_c_queue.append(self.c_packet(grant))

            if self.get("o_coherent_u_valid") and self.get("i_coherent_u_ready"):
                rel = unpack(self.get("o_coherent_u"), (9, 6, self.p))
                self.hart_releases.append(rel)

            if not self.get("i_rst"):
                # The line client's G and U and the DMA response have no ready,
                # and their valids are arbitrary until the first reset edge.
                if self.get("o_line_g_valid"):
                    grant = unpack(
                        self.get("o_line_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS)
                    )
                    self.line_grants.append(grant)
                    if self.auto_complete_line:
                        self._line_c_queue.append(
                            self.c_packet(grant, written=grant[0] == GRANT_ACK)
                        )

                if self.get("o_line_u_valid"):
                    rel = unpack(self.get("o_line_u"), (9, 6, self.p))
                    self.line_releases.append(rel)

                if self.get("o_coherent_resp_valid"):
                    self.dma_responses.append(
                        (
                            self.get("o_coherent_resp_id"),
                            self.get("o_coherent_resp_rdata"),
                            self.get("o_coherent_resp_error"),
                        )
                    )

                if int(self.tier.home_fast_valid.value) and int(
                    self.tier.home_fast_ready.value
                ):
                    pkt = unpack(
                        int(self.tier.home_fast_d.value),
                        (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS),
                    )
                    self.fast_admits.append((self.cycle, pkt[0], pkt[2]))
                if int(self.tier.home_d_valid.value) and int(
                    self.tier.home_d_ready.value
                ):
                    pkt = unpack(
                        int(self.tier.home_d.value),
                        (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS),
                    )
                    self.d_admits.append((self.cycle, pkt[0], pkt[2]))
                if int(self.tier.pf_d_valid.value) and int(self.tier.pf_d_ready.value):
                    pkt = unpack(
                        int(self.tier.pf_d.value),
                        (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS),
                    )
                    self.pf_offers.append((self.cycle, pkt[2]))
                if self.get("i_coherent_d_valid") and self.get("o_coherent_d_ready"):
                    self.hart_pops.append(self.cycle)

            await self.set(i_clk=1)
            await self.set(i_clk=0)
            assert self.fatal_expected or not self.get("o_cache_fatal")
            self.cycle += 1

    async def hart_gets(
        self, addr: int, slot: int = 0, mask: int = 0, wdata: int = 0
    ) -> tuple[int, ...]:
        """Issue one hart GetS, hold until o_coherent_d_ready, and await G and U."""
        q, pkt = self.hart_d_packet(GET_S, addr, slot=slot, mask=mask, wdata=wdata)
        await self.set(i_coherent_d_valid=1, i_coherent_d=pkt)
        for _ in range(200):
            popped = bool(self.get("o_coherent_d_ready"))
            await self.tick()
            if popped:
                break
        else:
            raise AssertionError("hart GetS timed out waiting for o_coherent_d_ready")
        await self.set(i_coherent_d_valid=0)
        grant = None
        for _ in range(400):
            if self.hart_grants:
                cand = self.hart_grants.popleft()
                assert cand[1] == q and cand[3] == addr and cand[5] == 0
                grant = cand
                break
            await self.tick()
        assert grant is not None, f"hart GetS grant timed out for {addr:#x}"
        for _ in range(400):
            if self.hart_releases:
                rel = self.hart_releases.popleft()
                assert rel[0] == q and rel[2] == addr
                break
            await self.tick()
        else:
            raise AssertionError(f"hart GetS release timed out for {addr:#x}")
        return grant

    async def dma_read(self, addr: int, req_id: int = 0) -> int:
        """Submit one coherent DMA read and return its 32-byte sector."""
        await self.set(
            i_coherent_req_valid=1,
            i_coherent_req_write=0,
            i_coherent_req_addr=addr,
            i_coherent_req_wdata=0,
            i_coherent_req_wstrb=0,
            i_coherent_req_id=req_id,
            i_coherent_req_non_alloc=0,
        )
        for _ in range(200):
            accepted = bool(self.get("o_coherent_req_ready"))
            await self.tick()
            if accepted:
                break
        else:
            raise AssertionError("DMA read timed out waiting for ready")
        await self.set(i_coherent_req_valid=0)
        # RVY: a read issued straight after a reset also waits for the tag
        # controller's sweep.
        limit = 400 + (4096 if hasattr(self.dut, "gen_tag_controller") else 0)
        for _ in range(limit):
            if self.dma_responses:
                rid, rdata, err = self.dma_responses.popleft()
                assert rid == req_id and err == 0
                return rdata
            await self.tick()
        raise AssertionError(f"DMA read response timed out for {addr:#x}")

    async def wait_fills_idle(self) -> None:
        """Wait until every L2 fill slot is free."""
        for _ in range(300):
            if int(self.tier.home.fill_live_q.value) == 0:
                return
            await self.tick()
        raise AssertionError("L2 fills did not return to idle")


@cocotb.test()
async def reset_phase(dut: Any) -> None:
    """Check one warm reset edge at the home, tag controller and fabric."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    tags = getattr(dut, "gen_tag_controller", None)
    pulses = 0
    for request in (1, 0, 0):
        await b.set(i_clk=0, i_rst=request)
        reset = int(dut.memory_fabric.i_rst.value)
        pulses += reset
        assert int(b.tier.home.rst_leaf.value) & 1 == reset
        assert int(dut.link_down_req.i_rst.value) == reset
        assert int(dut.link_down_resp.i_rst.value) == reset
        if tags is not None:
            assert int(tags.tag_controller.i_rst.value) == reset
        await b.tick()
        if tags is not None and reset:
            assert not tags.tag_controller.o_ready.value and not tags.line_busy_q.value
    assert pulses == 1


async def _reuse_dma_id(dut: Any, addr: int, req_id: int, data: int) -> None:
    """Reset, write different bytes with the same ID, then read them from a hart."""
    fresh = ClusterMemoryBench(dut)
    await fresh.reset()
    dma = fresh.tier.gen_dma_ingress.ingress
    slots = fresh.tier.home.completions
    assert not int(slots.live.value) and not int(dma.occupied_q.value)
    assert not int(dma.queued_q.value) and not fresh.dma_responses
    await fresh.set(
        i_coherent_req_valid=1,
        i_coherent_req_write=1,
        i_coherent_req_addr=addr,
        i_coherent_req_wdata=data,
        i_coherent_req_wstrb=(1 << 32) - 1,
        i_coherent_req_id=req_id,
    )
    assert fresh.get("o_coherent_req_ready")
    await fresh.tick()
    await fresh.set(i_coherent_req_valid=0)
    for _ in range(2048):
        await fresh.tick()
        if fresh.dma_responses:
            break
    assert len(fresh.dma_responses) == 1
    rid, _, error = fresh.dma_responses.popleft()
    assert rid == req_id and not error and not int(dma.occupied_q.value)
    assert [(op, a) for _, op, a in fresh.d_admits] == [(DMA_WRITE, addr)]
    assert (await fresh.hart_gets(addr))[4] == data
    await fresh.tick(64)
    assert not fresh.dma_responses and not int(slots.live.value)
    dut._log.info("reset ID %d reused once, hart readback matched", req_id)


async def _fatal_ingress(dut: Any, stop: str, write: bool) -> None:
    """Stop one otherwise idle DMA transaction at the selected protocol edge."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    tier = b.tier
    dma = tier.gen_dma_ingress.ingress
    slots = tier.home.completions
    assert int(tier.home.run.value) and int(slots.main_free.value)
    assert not int(slots.live.value) and not int(tier.demands.held_ports_q.value)
    addr, req_id = 0x80001260, 15
    q = pack((2, 2), (2, 3), (4, req_id), (1, 0))
    data = int.from_bytes(bytes(range(32)), "little")
    full = (1 << 32) - 1
    op = DMA_WRITE if write else DMA_READ
    edges: dict[str, int] = {}
    tid = arid = -1
    d_widths = (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)

    def record(event: str) -> None:
        assert event not in edges, (event, edges)
        edges[event] = b.cycle

    def sample() -> None:
        nonlocal tid, arid
        if b.get("i_fatal_error"):
            assert not b.get("o_coherent_req_ready")
            if stop != "held D" or b.cycle > edges["stop"]:
                assert not int(dma.o_d_valid.value) and not int(tier.home_d_valid.value)
                assert not int(tier.demands.held_ports_q.value)
            if stop not in ("after G", "on U"):
                assert not int(tier.home.array.update_fire.value)
        if b.get("i_coherent_req_valid") and b.get("o_coherent_req_ready"):
            record("request")
        if int(dma.o_d_valid.value):
            packet = unpack(int(dma.o_d.value), d_widths)
            assert packet[:3] == (op, q, addr)
            assert packet[5] == (full if write else 0)
            assert packet[9] == (data if write else 0)
            if int(dma.i_d_ready.value):
                record("DMA D")
        if int(tier.home_d_valid.value):
            assert unpack(int(tier.home_d.value), d_widths)[:3] == (op, q, addr)
            if int(tier.home_d_ready.value):
                record("home D")
        if b.get("o_axi_arvalid") and b.get("i_axi_arready"):
            assert b.get("o_axi_araddr") == addr & -b.line
            arid = b.get("o_axi_arid")
            record("AR")
        if b.get("i_axi_rvalid") and b.get("o_axi_rready"):
            assert b.get("i_axi_rid") == arid and not b.get("i_axi_rresp")
            record("AXI R")
        assert not b.get("o_axi_awvalid") and not b.get("o_axi_wvalid")
        if b.get("o_coherent_p_valid") and b.get("i_coherent_p_ready"):
            probe = unpack(b.get("o_coherent_p"), (2, 6, 1, b.p, 2, 2, 9, 5, 3))
            assert probe[0] == (1 if write else 3)
            assert probe[3] == addr and probe[6] == q
            tid = probe[1]
            record("P")
        if b.get("i_coherent_r_valid") and b.get("o_coherent_r_ready"):
            record("R")
        if int(dma.i_g_valid.value) and int(dma.o_g_ready.value):
            grant = unpack(int(dma.i_g.value), (3, 9, 6, b.p, 256, 1, CTAG_BITS))
            assert grant[0] == (GRANT_ACK if write else GRANT_DATA)
            assert grant[1:4] == (q, tid, addr) and not grant[5]
            assert write or grant[4] == b.expected_sector(addr)
            record("G")
        if int(dma.o_c_valid.value) and int(dma.i_c_ready.value):
            assert unpack(int(dma.o_c.value), (9, 6, b.p, 2, 1)) == (q, tid, addr, 0, 1)
            assert int(tier.home_c_valid.value) and int(tier.home_c_ready.value)
            assert int(tier.home_c.value) == int(dma.o_c.value)
            record("C")
        if int(dma.i_u_valid.value) and int(dma.o_u_ready.value):
            assert unpack(int(dma.i_u.value), (9, 6, b.p)) == (q, tid, addr)
            assert int(dma.occupied_q.value) == 1 << req_id
            record("U")
        if b.get("o_coherent_resp_valid"):
            assert int(dma.occupied_q.value) == 1 << req_id
            assert b.get("o_coherent_resp_id") == req_id and not b.get(
                "o_coherent_resp_error"
            )
            assert write or b.get("o_coherent_resp_rdata") == b.expected_sector(addr)
            assert edges["U" if write else "G"] < b.cycle
            record("response")

    b.before_edge = sample
    await b.set(
        i_coherent_req_write=int(write),
        i_coherent_req_addr=addr,
        i_coherent_req_wdata=data if write else 0,
        i_coherent_req_wstrb=full if write else 0,
        i_coherent_req_id=req_id,
    )
    assert b.get("o_coherent_req_ready")
    if stop == "before request":
        record("stop")
        await b.set(i_fatal_error=1)
        await b.tick()
        await b.set(i_coherent_req_valid=1)
    else:
        await b.set(i_coherent_req_valid=1)
        await b.tick()
        # Leave a free ID at a legal address so ready tests the stop gate.
        await b.set(i_coherent_req_valid=0, i_coherent_req_id=0)
        assert int(dma.queued_q.value) == 1 and int(dma.phase_q[0].value) == 1
        assert int(dma.occupied_q.value) == 1 << req_id
        if stop != "before selection":
            await b.tick()
            assert int(tier.demands.held_ports_q.value) == 2
            assert int(tier.home_d_ready.value) and int(dma.o_d_valid.value)
            assert not b.d_admits
            edges["selected"] = b.cycle - 1
        if stop in ("after D", "after G", "on U"):
            await b.tick()
            assert edges["DMA D"] == edges["home D"] == b.cycle - 1
            assert int(dma.phase_q[0].value) == 2 and not int(dma.queued_q.value)
        if stop in ("after G", "on U"):
            for _ in range(2048):
                if stop == "after G" and "G" in edges:
                    break
                if (
                    stop == "on U"
                    and int(dma.i_u_valid.value)
                    and int(dma.o_u_ready.value)
                ):
                    break
                await b.tick()
            else:
                raise AssertionError((stop, edges))
        record("stop")
        await b.set(i_fatal_error=1)

    assert not b.get("o_coherent_req_ready")
    assert not b.get("o_coherent_resp_valid")
    if stop in ("after G", "on U"):
        # Separate a previously accepted request's response from a new admission.
        assert int(dma.occupied_q.value) == 1 << req_id
        assert not int(dma.responded_q.value)
        assert int(dma.early_due.value if not write else dma.release_due.value) == 1
    held = int(tier.demands.held_ports_q.value)
    assert held == (2 if stop == "held D" else 0)
    if held:
        assert edges["stop"] == edges["selected"] + 1
        assert int(tier.home_d_valid.value) and int(tier.home_d_ready.value)
        assert int(dma.o_d_valid.value) and int(dma.i_d_ready.value)
        assert not int(slots.live.value)
        source = unpack(int(dma.o_d.value), d_widths)
        selected = unpack(int(tier.home_d.value), d_widths)
        assert source[:3] == selected[:3] == (op, q, addr)
        assert int(tier.demands.payload_q.value) == int(dma.o_d.value)
        dut._log.info(
            "stop edge %d op=%d held=%d DMA D v/r=%d/%d q=%#x home D v/r=%d/%d q=%#x",
            b.cycle,
            op,
            held,
            int(dma.o_d_valid.value),
            int(dma.i_d_ready.value),
            source[1],
            int(tier.home_d_valid.value),
            int(tier.home_d_ready.value),
            selected[1],
        )
    await b.tick()
    if held:
        assert edges["DMA D"] == edges["home D"] == edges["stop"]
        assert int(tier.home_accepted.value) and int(tier.home_accepted_q.value) == q
        assert int(tier.home_accepted_addr.value) == addr
        assert int(tier.home_accepted_opcode.value) == op
        assert not int(tier.home.run.value)
        assert int(slots.live.value) == 1 and int(slots.work_identity.value) & 511 == q
        assert not int(dma.queued_q.value) and int(dma.phase_q[0].value) == 2
        assert int(dma.occupied_q.value) == 1 << req_id
    await b.tick(63)
    if stop == "before request":
        assert not int(dma.count_q.value) and not int(dma.occupied_q.value)
        assert set(edges) == {"stop"}
    elif stop == "before selection":
        assert int(dma.queued_q.value) == 1 and not b.d_admits
        assert set(edges) == {"request", "stop"}
    elif stop == "after D":
        assert edges["stop"] == edges["home D"] + 1
        assert int(dma.phase_q[0].value) == 2
    elif stop == "after G":
        assert edges["stop"] == edges["G"] + 1
    elif stop == "on U":
        assert edges["stop"] == edges["U"] > edges["C"] > edges["G"]
    if stop in ("after G", "on U"):
        assert edges["AR"] < edges["AXI R"] < edges["G"]
        assert edges["P"] < edges["R"] < edges["G"] < edges["C"] < edges["U"]
        # The only live request was due on the stop edge. Its response
        # register must pulse once on the next edge, even while stopped.
        assert len(b.dma_responses) == 1
        assert edges["response"] == edges["stop"] + 1
        assert not int(dma.occupied_q.value) and not int(slots.live.value)
    else:
        assert not b.dma_responses and not b.axi_reads and not b.axi_writes
        assert not {"P", "R", "G", "C", "U"}.intersection(edges)
    dut._log.info("DMA op=%d stop=%s q=%#x tid=%d %s", op, stop, q, tid, edges)

    await _reuse_dma_id(dut, addr, req_id, data ^ ((1 << 256) - 1))


@cocotb.test()
async def fatal_ingress_controls(dut: Any) -> None:
    """Stop before request, one edge before the held transfer, and one after it."""
    for write in (False, True):
        for stop in ("before request", "before selection", "after D"):
            await _fatal_ingress(dut, stop, write)


@cocotb.test()
async def cluster_fatal_ingress_overlap(dut: Any) -> None:
    """Check that both sides transfer the selected DMA read on the first stop edge."""
    await _fatal_ingress(dut, "held D", False)


@cocotb.test()
async def dma_fatal_on_held_d(dut: Any) -> None:
    """Check that both sides transfer the selected DMA write on the first stop edge."""
    await _fatal_ingress(dut, "held D", True)


@cocotb.test()
async def fatal_ingress_after_read_grant(dut: Any) -> None:
    """Require one read response two cycles after G despite the intervening stop."""
    await _fatal_ingress(dut, "after G", False)


@cocotb.test()
async def fatal_ingress_on_write_release(dut: Any) -> None:
    """Require one write response one cycle after U coincides with fatal stop."""
    await _fatal_ingress(dut, "on U", True)


@cocotb.test()
async def alias_drain_holds_both_cached_hart_sources(dut: Any) -> None:
    """Service a late coherent read before either new hart demand can enter."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    target = 0x80000000
    alias = target | (1 << (30 if b.p == 32 else b.p - 1))
    await b.set(i_data_req_valid=1, i_data_req_addr=alias, i_data_req_prot=3)
    assert b.get("o_data_req_ready")
    await b.tick()
    await b.set(i_data_req_valid=0)
    await b.tick(2)
    # Replace the flat memory reply with one from the coherent ingress.
    assert [addr for _, addr in b.axi_reads] == [alias]
    assert b._r_queue.pop()[1] == 32
    await b.set(i_rst=1)
    await b.tick(2)
    hart_addr, line_addr = target + 0x400, target + 0x800
    _, hart = b.hart_d_packet(GET_S, hart_addr)
    _, line = b.line_d_packet(DMA_READ, line_addr)
    await b.set(
        i_rst=0,
        i_coherent_d_valid=1,
        i_coherent_d=hart,
        i_line_d_valid=1,
        i_line_d=line,
    )
    sector = await b.dma_read(target, req_id=8)
    assert sector == b.expected_sector(target)
    assert not b.fast_admits and not b.hart_pops
    assert [addr for _, _, addr in b.d_admits] == [target]
    assert not b.get("o_coherent_d_ready") and not b.get("o_line_d_ready")
    b._r_queue.append((b.cycle, 32, sector & 0xFF))
    await b.tick()
    assert not b.get("o_data_resp_valid")
    for _ in range(200):
        hart_ready, line_ready = b.get("o_coherent_d_ready"), b.get("o_line_d_ready")
        await b.tick()
        if hart_ready:
            await b.set(i_coherent_d_valid=0)
        if line_ready:
            await b.set(i_line_d_valid=0)
        if b.hart_releases and b.line_releases:
            break
    assert len(b.hart_grants) == len(b.line_grants) == 1
    assert b.hart_grants[0][4] == b.expected_sector(hart_addr)
    assert b.line_grants[0][4] == b.expected_sector(line_addr)
    assert len(b.hart_releases) == len(b.line_releases) == 1


@cocotb.test()
@cocotb.parametrize(lead=("aw", "wlast"))
async def test_write_response_ownership(dut: Any, lead: str) -> None:
    """Keep a Device write live across split transfers and delayed B."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    addr = 0x40000000
    data = 0x8877665544332211
    b.axi_write_delay = 7
    await b.set(
        i_data_req_valid=1,
        i_data_req_write=1,
        i_data_req_addr=addr,
        i_data_req_size=3,
        i_data_req_wdata=data,
        i_data_req_wstrb=0xFF,
        i_axi_awready=int(lead == "aw"),
        i_axi_wready=int(lead == "wlast"),
    )
    assert b.get("o_data_req_ready")
    await b.tick()
    await b.set(i_data_req_valid=0)
    for cycle in range(40):
        if cycle == 8:
            assert len(b.write_trace) == 1
            assert b.write_trace[0].aw == (32 if lead == "aw" else None)
            assert b.write_trace[0].wlast == (True if lead == "wlast" else None)
            await b.set(i_axi_awready=1, i_axi_wready=1)
        if b.get("o_data_resp_valid"):
            assert b.get("o_data_resp_ok") and b.get("o_data_resp_status") == 0
            break
        assert not b.get("o_axi_idle")
        await b.tick()
    else:
        raise AssertionError("no Device write response")
    check_single_write(b.write_trace)
    assert b.write_trace[-1].bid == 32
    assert len(b.axi_writes) == 1 and b.axi_writes[0][1] == addr
    assert b.memory[addr] & ((1 << 64) - 1) == data
    await b.tick()
    assert b.get("o_axi_idle") and not b.get("o_data_resp_valid")


@cocotb.test()
async def hart_fast_path_admits_on_presenting_cycle_and_pops_next_cycle(
    dut: Any,
) -> None:
    """Verify an idle cluster admits a hart L2 hit on the fast port in cycle 0 and pops in cycle 1."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    addr = 0x80000000
    # Warm the line in L2 and wait for fill installation to complete.
    first = await b.hart_gets(addr, slot=0)
    assert first[4] == b.expected_sector(addr)
    await b.wait_fills_idle()
    await b.tick(4)

    # Drive a resident GetS on the hart link while the cluster is idle.
    b.fast_admits.clear()
    b.d_admits.clear()
    b.hart_pops.clear()
    q, pkt = b.hart_d_packet(GET_S, addr, slot=1)
    present_cycle = b.cycle
    await b.set(i_coherent_d_valid=1, i_coherent_d=pkt)
    assert int(b.tier.home_fast_valid.value) == 1
    assert int(b.tier.home_fast_ready.value) == 1
    assert int(b.tier.home_d_valid.value) == 0
    assert b.get("o_coherent_d_ready") == 0
    await b.tick()
    # Next cycle: fast_taken_q pops the hart link and masks o_fast_valid.
    assert b.get("o_coherent_d_ready") == 1
    assert int(b.tier.home_fast_valid.value) == 0
    await b.tick()
    await b.set(i_coherent_d_valid=0)
    assert b.fast_admits == [(present_cycle, GET_S, addr)]
    assert b.d_admits == []
    assert b.hart_pops == [present_cycle + 1]

    # Measure grant arrival and verify exact data and release.
    grant = None
    grant_cycle = None
    for _ in range(50):
        if b.hart_grants:
            grant = b.hart_grants.popleft()
            grant_cycle = b.cycle - 1
            break
        await b.tick()
    assert grant is not None and grant_cycle is not None
    assert grant[0] == GRANT_S and grant[1] == q and grant[3] == addr and grant[5] == 0
    assert grant[4] == b.expected_sector(addr)
    # With HOME_FAST_TAG_LAUNCH=1 and FAST_D=1, an idle L2 hit grants in 9 cycles.
    assert grant_cycle - present_cycle == 9
    for _ in range(50):
        if b.hart_releases:
            rel = b.hart_releases.popleft()
            assert rel[0] == q and rel[2] == addr
            break
        await b.tick()
    else:
        raise AssertionError("release timed out")


@cocotb.test()
async def late_write_data_survives_fast_and_registered_d_transitions(dut: Any) -> None:
    """D_DATA_LATE delivers exact DMA write masks and bytes across fast<->D transitions."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    # Warm four disjoint lines in L2 so every operation below hits in L2.
    a0 = 0x80000100
    a1 = 0x80000200
    b0 = 0x80000300
    b1 = 0x80000400
    orig: dict[int, int] = {}
    for slot, addr in enumerate((a0, a1, b0, b1)):
        grant = await b.hart_gets(addr, slot=slot)
        orig[addr] = b.expected_sector(addr)
        assert grant[4] == orig[addr]
    await b.wait_fills_idle()
    await b.tick(4)

    # Prepare two distinct masked DMA writes with poison bytes on concurrent hart packets.
    wdata0 = int.from_bytes(bytes((0xA0 + i) & 0xFF for i in range(32)), "little")
    mask0 = 0x0F0F_A55A
    wdata1 = int.from_bytes(bytes((0x50 + i) & 0xFF for i in range(32)), "little")
    mask1 = 0xF0F0_5AA5
    poison_data = int.from_bytes(bytes([0xEE] * 32), "little")
    poison_mask = 0xFFFF_FFFF

    # Enqueue two DMA writes into coherence_dma_ingress so dma_d_valid presents
    # them back-to-back while hart fast-path demands interleave on adjacent cycles.
    pending_hart = deque(
        [
            b.hart_d_packet(GET_S, b0, slot=0, mask=poison_mask, wdata=poison_data),
            b.hart_d_packet(GET_S, b1, slot=1, mask=poison_mask, wdata=poison_data),
        ]
    )
    _, cur_pkt = pending_hart.popleft()
    await b.set(i_coherent_d_valid=1, i_coherent_d=cur_pkt)
    for req_id, (addr, wdata, mask) in enumerate(
        ((a0, wdata0, mask0), (a1, wdata1, mask1))
    ):
        await b.set(
            i_coherent_req_valid=1,
            i_coherent_req_write=1,
            i_coherent_req_addr=addr,
            i_coherent_req_wdata=wdata,
            i_coherent_req_wstrb=mask,
            i_coherent_req_id=req_id,
            i_coherent_req_non_alloc=0,
        )
        assert b.get("o_coherent_req_ready") == 1
        popped = bool(b.get("i_coherent_d_valid") and b.get("o_coherent_d_ready"))
        await b.tick()
        if popped:
            if pending_hart:
                _, next_pkt = pending_hart.popleft()
                await b.set(i_coherent_d_valid=1, i_coherent_d=next_pkt)
            else:
                await b.set(i_coherent_d_valid=0)
    await b.set(i_coherent_req_valid=0)

    # Finish presenting any remaining hart demand while the two DMA writes drain.
    waiting = {0: b0, 2: b1}
    releases = set()
    for _ in range(300):
        popped = bool(b.get("i_coherent_d_valid") and b.get("o_coherent_d_ready"))
        await b.tick()
        if popped:
            if pending_hart:
                _, next_pkt = pending_hart.popleft()
                await b.set(i_coherent_d_valid=1, i_coherent_d=next_pkt)
            else:
                await b.set(i_coherent_d_valid=0)
        while b.hart_grants:
            grant = b.hart_grants.popleft()
            expected_addr = waiting.pop(grant[1])
            assert (
                grant[3] == expected_addr
                and not grant[5]
                and grant[4] == orig[expected_addr]
            )
            releases.add((grant[1], grant[2], expected_addr))
        if not waiting and len(b.dma_responses) == 2 and len(b.hart_releases) == 2:
            break
    else:
        raise AssertionError(
            f"overlap timed out: {waiting=} {b.hart_releases=} {b.dma_responses=}"
        )
    assert not b.requests and not b.dma_live
    assert sorted((rid, err) for rid, _, err in b.dma_responses) == [(0, 0), (1, 0)]
    for _ in range(2):
        q, tid, addr = b.hart_releases.popleft()
        releases.remove((q, tid, addr))
        b.dma_responses.popleft()
    assert not releases

    # Verify both fast-path admissions and registered D DMAWrite admissions occurred.
    assert any(op == GET_S for _, op, _ in b.fast_admits)
    assert [addr for _, op, addr in b.d_admits if op == DMA_WRITE] == [a0, a1]

    # Read back both DMA-written sectors via DMA read and via hart GetS.
    expected0 = merge_sector(orig[a0], wdata0, mask0)
    expected1 = merge_sector(orig[a1], wdata1, mask1)
    assert await b.dma_read(a0, req_id=2) == expected0
    assert await b.dma_read(a1, req_id=3) == expected1
    assert (await b.hart_gets(a0, slot=2))[4] == expected0
    assert (await b.hart_gets(a1, slot=3))[4] == expected1
    assert 1 in b.c_transfers


@cocotb.test()
async def competing_c_packets(dut: Any) -> None:
    """Offer distinct hart and line completions together, then check both releases."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    b.auto_complete_hart = b.auto_complete_line = False
    _, hart = b.hart_d_packet(GET_S, 0x8000_1800, slot=3)
    _, line = b.line_d_packet(DMA_WRITE, 0x8000_18C0, slot=6, mask=1, wdata=0x5A)
    for client, packet in (("coherent", hart), ("line", line)):
        valid = f"i_{client}_d_valid"
        await b.set(**{valid: 1, f"i_{client}_d": packet})
        for _ in range(100):
            accepted = b.get(f"o_{client}_d_ready")
            await b.tick()
            if accepted:
                break
        else:
            raise AssertionError(f"{client} demand timed out")
        await b.set(**{valid: 0})

    for _ in range(300):
        if b.hart_grants and b.line_grants:
            break
        await b.tick()
    assert len(b.hart_grants) == len(b.line_grants) == 1
    assert not b.c_transfers
    b._hart_c_queue.append(b.c_packet(b.hart_grants[0]))
    b._line_c_queue.append(b.c_packet(b.line_grants[0], written=True))
    for _ in range(100):
        await b.tick()
        if b.hart_releases and b.line_releases:
            break
    assert b.c_transfers == [0, 3]
    assert len(b.hart_releases) == len(b.line_releases) == 1
    assert not b.requests


@cocotb.test()
async def line_client_write_and_hart_fast_path_interleave_and_route(dut: Any) -> None:
    """Line-client writes and reads share the D path, late data, and route to o_line_*."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    line_addr = 0x80000800
    hart_addr = 0x80000900
    orig_line = b.expected_sector(line_addr)
    orig_hart = b.expected_sector(hart_addr)
    assert (await b.hart_gets(line_addr, slot=0))[4] == orig_line
    assert (await b.hart_gets(hart_addr, slot=1))[4] == orig_hart
    await b.wait_fills_idle()
    await b.tick(4)

    # Simultaneously present a line-client masked DMAWrite and a hart GetS with
    # poison wdata/mask to verify D_DATA_LATE isolation and line-client G/U routing.
    wdata = int.from_bytes(bytes((0x30 + i * 3) & 0xFF for i in range(32)), "little")
    mask = 0xC3C3_3C3C
    poison_data = int.from_bytes(bytes([0xDD] * 32), "little")
    poison_mask = 0xFFFF_FFFF
    line_q, line_pkt = b.line_d_packet(
        DMA_WRITE, line_addr, slot=7, mask=mask, wdata=wdata
    )
    hart_q, hart_pkt = b.hart_d_packet(
        GET_S, hart_addr, slot=2, mask=poison_mask, wdata=poison_data
    )
    await b.set(
        i_line_d_valid=1,
        i_line_d=line_pkt,
        i_coherent_d_valid=1,
        i_coherent_d=hart_pkt,
    )
    line_popped = False
    hart_popped = False
    for _ in range(100):
        l_ready = bool(b.get("o_line_d_ready")) and not line_popped
        h_ready = bool(b.get("o_coherent_d_ready")) and not hart_popped
        await b.tick()
        if l_ready:
            line_popped = True
            await b.set(i_line_d_valid=0)
        if h_ready:
            hart_popped = True
            await b.set(i_coherent_d_valid=0)
        if line_popped and hart_popped:
            break
    assert line_popped and hart_popped

    for _ in range(200):
        if (
            len(b.line_grants) == 1
            and len(b.line_releases) == 1
            and len(b.hart_grants) == 1
            and len(b.hart_releases) == 1
        ):
            break
        await b.tick()
    assert len(b.line_grants) == 1 and len(b.line_releases) == 1
    assert len(b.hart_grants) == 1 and len(b.hart_releases) == 1
    lg = b.line_grants.popleft()
    lu = b.line_releases.popleft()
    hg = b.hart_grants.popleft()
    hu = b.hart_releases.popleft()
    assert lg[0] == GRANT_ACK and lg[1] == line_q and lg[3] == line_addr and lg[5] == 0
    assert lu[0] == line_q and lu[2] == line_addr
    assert hg[1] == hart_q and hg[3] == hart_addr and hg[4] == orig_hart
    assert hu[0] == hart_q and hu[2] == hart_addr

    # Read back through the line client (DMARead) and check merged data + routing.
    expected = merge_sector(orig_line, wdata, mask)
    for slot in range(8):
        rd_q, rd_pkt = b.line_d_packet(DMA_READ, line_addr, slot=slot)
        await b.set(i_line_d_valid=1, i_line_d=rd_pkt)
        for _ in range(100):
            popped = bool(b.get("o_line_d_ready"))
            await b.tick()
            if popped:
                break
        await b.set(i_line_d_valid=0)
        for _ in range(200):
            if b.line_grants and b.line_releases:
                break
            await b.tick()
        assert len(b.line_grants) == 1 and len(b.line_releases) == 1
        assert not b.hart_grants and not b.hart_releases
        rg = b.line_grants.popleft()
        ru = b.line_releases.popleft()
        assert (
            rg[0] == GRANT_DATA and rg[1] == rd_q and rg[3] == line_addr and rg[5] == 0
        )
        assert rg[4] == expected
        assert ru == (rd_q, rg[2], line_addr)


@cocotb.test()
async def prefetcher_trains_on_fast_path_demands_and_shares_d_path(dut: Any) -> None:
    """Fast-path hart misses train frost_cluster_memory's real prefetcher."""
    b = ClusterMemoryBench(dut)
    await b.reset()
    base = 0x80001000
    b.pf_offers.clear()
    b.fast_admits.clear()
    # Stream sequential 64-byte line misses through the hart fast path.
    for index in range(6):
        addr = base + index * b.line
        grant = await b.hart_gets(addr, slot=index % 4)
        assert grant[4] == b.expected_sector(addr)
    await b.tick(40)
    await b.wait_fills_idle()
    assert len(b.fast_admits) >= 6
    assert b.pf_offers, "real frost_cluster_memory prefetcher did not issue a prefetch"
    assert 2 in b.c_transfers
    prefetched_addr = b.pf_offers[-1][1]
    reads_before = len(b.axi_reads)
    grant = await b.hart_gets(prefetched_addr, slot=0)
    assert grant[4] == b.expected_sector(prefetched_addr)
    assert len(b.axi_reads) == reads_before
