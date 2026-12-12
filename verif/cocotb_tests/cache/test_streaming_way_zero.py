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

"""Drive a streaming miss through the production eight-credit DMA ingress."""

from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.home_progress import (
    HomeHistory,
    Request,
    StreamingWayZeroStarvationError,
    registers,
    rotating_way_zero_hits,
)
from cocotb_tests.cache.test_coherence_home import Home
from cocotb_tests.cache.test_frost_cluster_memory import ClusterMemoryBench
from cocotb_tests.integration.test_cpu_top import System


class IngressBench:
    """Use the same DMA port with a bounded probe responder or the actual hart."""

    def __init__(self, dut: Any) -> None:
        """Keep an independent record of external responses through ID reuse."""
        self.dut = dut
        self.cluster = (
            None if hasattr(dut, "cluster_memory") else ClusterMemoryBench(dut)
        )
        self.tier = (
            self.cluster.tier if self.cluster else dut.cluster_memory.gen_coherent_tier
        )
        self.log = HomeHistory(self.tier.home)
        self.system = System(dut, coherence=True)
        self.cycle = 0
        self.data = {
            0x80000000: 0x1234,
            0x80000020: 0xABCD,
            0x80000000 + Home(self.tier.home).conflict_stride: 0xC01D,
        }

    async def reset(self) -> None:
        """Initialize AXI memory and let the hart reach WFI when present."""
        if self.cluster:
            b = self.cluster
            b.probe_delay = 24
            for addr, data in self.data.items():
                base = addr & -64
                b.memory[base] = b.memory.get(base, 0) | data << (8 * (addr - base))
            await b.reset()
            b.before_edge = self.observe
            self.cycle = b.cycle
        else:
            s = self.system
            s.program([0x10500073, 0x0000006F])  # WFI, JAL x0, 0 in boot ROM
            for addr, data in self.data.items():
                s.program([data], addr)
            await s.reset()
            for _ in range(2000):
                await s.step()
                if self.dut.hart.cpu_inst.wfi_waiting_q.value:
                    break
            else:
                raise AssertionError("hart failed to park in 2000 cycles")
            s.before_edge = self.observe
            self.cycle = s.cycle

    def observe(self) -> None:
        """Match each external response once, independently of U."""
        d = self.dut
        self.log.sample(self.cycle)
        if d.o_coherent_resp_valid.value:
            slot = int(d.o_coherent_resp_id.value)
            addr = self.log.owed.pop(slot)
            request = next(
                r for r in reversed(self.log.history) if (r.q >> 1) & 15 == slot
            )
            assert request.addr == addr and request.grant is not None
            assert not d.o_coherent_resp_error.value
            assert int(d.o_coherent_resp_rdata.value) == self.data[addr]
            self.log.transfers.append((self.cycle, "response", slot))
            if addr == self.log.miss:
                d._log.info("cycle %d external response id=%d", self.cycle, slot)

    async def step(self, count: int = 1) -> None:
        """Service one probe at a time without delaying any G, C or U."""
        for _ in range(count):
            if self.cluster:
                self.dut.i_coherent_p_ready.value = int(not self.cluster._r_replies)
                await self.cluster.tick()
                assert len(self.cluster._r_replies) <= 1
            else:
                await self.system.step()
                assert self.dut.hart.cpu_inst.rob_head_is_wfi.value
            self.cycle += 1

    async def wait_for(self, condition: Callable[[], int | bool], name: str) -> None:
        """Bound setup, ID reuse and post-stream drain."""
        for _ in range(256):
            if condition():
                return
            await self.step()
        raise AssertionError(
            f"cycle {self.cycle} timed out after 256 cycles waiting for {name}"
        )

    async def submit(self, addr: int, slot: int, stream: bool = False) -> Request:
        """Use the external ID only after its previous response and release."""
        d = self.dut
        await self.wait_for(lambda: slot not in self.log.owed, "previous DMA response")
        assert all((r.q >> 1) & 15 != slot for r in self.log.live.values())
        d.i_coherent_req_valid.value = 1
        d.i_coherent_req_write.value = 0
        d.i_coherent_req_wstrb.value = 0
        d.i_coherent_req_addr.value = addr
        d.i_coherent_req_id.value = slot
        d.i_coherent_req_non_alloc.value = int(stream)
        await Timer(1, unit="ns")
        await self.wait_for(lambda: int(d.o_coherent_req_ready.value), "DMA ready")
        self.log.owed[slot] = addr
        prior = len(self.log.history)
        await self.step()
        d.i_coherent_req_valid.value = 0
        await self.wait_for(lambda: len(self.log.history) > prior, "DMA D")
        r = self.log.history[-1]
        assert r.addr == addr and (r.q >> 1) & 15 == slot
        return r

    def responder_state(self) -> tuple[Any, ...]:
        """Include ingress credits, arbitration, owed responses and probe timing."""
        ingress = self.tier.gen_dma_ingress.ingress
        hart: tuple[Any, ...]
        if self.cluster:
            b = self.cluster
            assert not (b._r_queue or b._b_queue)
            hart = tuple((due - b.cycle, packet) for due, packet in b._r_replies)
        else:
            # System.step pulses AR/AW/W ready every 5/7/3 clocks. Match
            # the phase of those inputs even while AXI has no work.
            s = self.system
            assert not (s.r or s.b or s.reads or s.replies or s.aw or s.w)
            hart = (
                s.cycle % 105,
                registers(
                    self.dut.hart.gen_coherent_tier.hart_cache.l1d,
                    "phase_q operation_q probe_valid_q probe_q reply_q "
                    "read_probe_count_q local_turn_q wb_live live",
                ),
            )
        return (
            registers(
                ingress,
                "phase_q packet_q tid_q responded_q occupied_q head_q tail_q "
                "queue_q count_q queued_q response_slot_q o_resp_valid o_resp_id",
            ),
            registers(ingress.completion_arbiter, "next_q selected_ports_q payload_q"),
            registers(self.tier.dma_pause, "outstanding_q quiet_q"),
            tuple(sorted(self.log.owed.items())),
            hart,
        )


@cocotb.test(expect_error=StreamingWayZeroStarvationError)
async def streaming_miss_with_dma_ingress(dut: Any) -> None:
    """Return one response per ID even with a continuous queue of resident hits."""
    b = IngressBench(dut)
    await b.reset()
    if b.cluster:
        # Allow two full rotations including the ingress FIFO pointers.
        await rotating_way_zero_hits(b, holders=2, bound=4096)
    else:
        # Include the longer period of the independent AXI ready schedule.
        await rotating_way_zero_hits(b, holders=4, bound=6144)
