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

"""Run a fetched program against coherent DMA and destructive MMIO reads."""

import os
from collections import Counter
from random import Random
from typing import Any

import cocotb

from cocotb_tests.integration.dma_program import (
    FULL,
    INITIAL,
    POP,
    PUBLISH,
    SECTOR,
    TAGGED,
    History,
    Program,
    Write,
)
from cocotb_tests.integration.test_rva23_memory import Machine
from cocotb_tests.tomasulo.load_queue.lq_interface import unpack_lq_addr_update
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import unpack_commit
from config import RVY_HYBRID

HELD = 1 << 40
DIRECTED_ROUNDS = 24


class Traffic(Machine):
    """Own the clock, device register queue and coherent requester together."""

    def __init__(self, dut: Any, plan: Program, rng: Random) -> None:
        """Use independently sampled AXI ready signals and R and B delays."""
        super().__init__(dut)
        self.plan = plan
        self.rng = rng
        self.events: Counter[str] = Counter()
        self.wb = self.cpu.u_tomasulo.gen_store_wbuf.u_wbuf
        self.register_reads = 0
        self.released = 0
        self.channel_ready = self.ready
        self.read_delay = self.delay
        self.watch = self.sample
        self.windows: dict[int, tuple[int, int]] = {}
        self.history = History()
        self.expected = iter(plan.loads)
        self.deferred: list[tuple[int, int, int, int]] = []
        self.target = TAGGED
        self.publication_fence: int | None = None
        self.lookups: dict[int, int] = {}
        self.io_slots: dict[int, int] = {}
        self.staged: tuple[int, int] | None = None
        self.pending: tuple[int, int] | None = None
        self.writing: int | None = None
        self.launched = False
        self.seed(PUBLISH, INITIAL)

    def ready(self, channel: str) -> bool:
        """Stall the three channels independently even during cache writeback."""
        return self.rng.randrange(4) == 0

    def delay(self, address: int) -> int:
        """Pop at AR acceptance. Delay the reply until the matching DMA completes."""
        if address >> 28 == 4:
            n = self.register_reads
            assert n < len(self.plan.pops), ("extra device read", hex(address))
            pc, expected, _ = self.plan.pops[n]
            assert address == expected, (
                "device read",
                n,
                hex(pc),
                hex(address),
                hex(expected),
            )
            assert self.transactions[-1][3:5] == (3, 0)
            head = int(self.cpu.rob_trap_pc.value)
            assert int(self.cpu.head_valid.value) and head == pc, (
                "speculative device read",
                hex(address),
                hex(head),
                hex(pc),
            )
            self.register_reads += 1
            if self.released <= n:
                return HELD
        if address == self.target:
            return self.rng.randint(42, 90)
        return self.rng.randint(1, 30)

    def release_pop(self) -> None:
        """Allow the next reply, including one already queued before completion."""
        self.released += 1
        for i, (due, ident, value, status) in enumerate(self.reads):
            if due >= HELD:
                self.reads[i] = (
                    self.cycle + self.rng.randint(1, 30),
                    ident,
                    value,
                    status,
                )

    async def step(self, reset: bool = False) -> None:
        """Present the next value before a possible register read."""
        if self.register_reads < len(self.plan.pops):
            _, address, value = self.plan.pops[self.register_reads]
            self.seed(address, value.to_bytes(8, "little"))
        self.write_latency = self.rng.randint(2, 47)
        await super().step(reset)

    def sample(self) -> None:
        """Observe handshakes and both retirement lanes before each clock edge."""
        d = self.dut
        for channel in ("ar", "aw", "w"):
            if int(getattr(d, f"o_axi_{channel}valid").value) and not int(
                getattr(d, f"i_axi_{channel}ready").value
            ):
                self.events[channel + "_stall"] += 1
        if any(self.cycle < due < HELD for due, *_ in self.reads):
            self.events["r_delay"] += 1
        if self.replies and self.replies[0][0] > self.cycle:
            self.events["b_delay"] += 1
        core = self.cpu.u_tomasulo
        if int(core.sq_wr_en.value) and int(core.sq_wr_addr.value) & ~31 == PUBLISH:
            self.launched = True
        if (
            self.publication_fence is not None
            and int(self.cpu.head_valid.value)
            and int(self.cpu.rob_trap_pc.value) == self.publication_fence
            and not int(core.sq_committed_empty_rob.value)
        ):
            self.events["fence_wait"] += 1
            self.publication_fence = None
        self.observe_loads()
        self.observe_commits()

    def observe_loads(self) -> None:
        """Track a load by both queue index and ROB tag across recovery."""
        d, q, wb, cache = self.dut, self.lq, self.wb, self.cache.l1d
        valid_addr, io_tag, address = unpack_lq_addr_update(int(q.i_addr_update.value))
        if valid_addr and POP <= address < POP + 32 and int(q.lq_addr_update_we.value):
            self.io_slots[int(q.lq_addr_update_idx.value)] = io_tag
        if self.io_slots:
            killed = int(q.lq_valid.value) & ~int(q.lq_valid_unflushed.value)
            for entry, owner in tuple(self.io_slots.items()):
                if (
                    not int(q.lq_valid.value) >> entry & 1
                    or int(q.lq_rob_tag[entry].value) != owner
                ):
                    del self.io_slots[entry]
                elif killed >> entry & 1:
                    if int(q.i_early_recovery_flush.value):
                        self.events["cancelled_io"] += 1
                    del self.io_slots[entry]
        if int(q.sq_check_pending.value):
            tag = int(q.sq_check_rob_tag_q.value)
            self.lookups[tag] = self.cycle
            if int(q.sq_check_addr_q.value) & ~31 == self.target:
                self.staged = int(q.sq_check_idx.value), tag
        if self.writing is not None:
            if int(d.i_coherent_req_valid.value) and int(d.o_coherent_req_ready.value):
                valid = int(wb.v_q.value)
                if any(
                    valid >> i & 1 and int(wb.sec_q[i].value) == self.writing >> 5
                    for i in range(len(wb.v_q))
                ):
                    self.events["buffered"] += 1
                if self.writing == self.target and self.staged is not None:
                    idx, tag = self.staged
                    if (
                        int(q.lq_valid.value)
                        & int(q.lq_issued.value)
                        & ~int(q.lq_data_valid.value)
                        & (1 << idx)
                        and int(q.lq_rob_tag[idx].value) == tag
                    ):
                        self.events["in_flight"] += 1
                        self.pending = idx, tag
            # LookupWait, ProbeOp, Modified. Qualify the probed address,
            # not just a dirty copy somewhere in the cache.
            if (
                int(cache.phase_q.value) == 2
                and int(cache.operation_q.value) == 3
                and int(cache.array_valid.value)
                and int(cache.array_hit.value)
                and int(cache.array_state.value) == 3
                and int(cache.o_cut_address.value) == self.writing
            ):
                self.events["owned"] += 1
        if self.pending is not None:
            idx, tag = self.pending
            if (
                not int(q.lq_valid.value) >> idx & 1
                or int(q.lq_rob_tag[idx].value) != tag
            ):
                self.pending = None
            elif not int(q.lq_valid_unflushed.value) >> idx & 1:
                if int(q.i_early_recovery_flush.value):
                    self.events["cancelled"] += 1
                self.pending = None

    def observe_commits(self) -> None:
        """Only a load racing a pending write needs to wait for its timing bounds."""
        for slot in (self.cpu.rob_commit_comb, self.cpu.rob_commit_comb_2):
            commit = unpack_commit(int(slot.value))
            if not commit["valid"]:
                continue
            pc = commit["pc"]
            assert pc not in self.plan.skipped, ("wrong path retired", hex(pc))
            first = self.lookups.pop(commit["tag"], self.cycle)
            if pc in self.plan.loads:
                expected = next(self.expected, None)
                assert pc == expected, ("retired load order", hex(pc), expected)
                load = self.plan.loads[pc]
                assert commit["dest_valid"] and commit["dest_reg"] == load.rd, hex(pc)
                bits = 129 if load.capability else 64
                actual = commit["value"] & ((1 << bits) - 1)
                if load.race and load.race[0] not in self.windows:
                    self.deferred.append((pc, actual, first, self.cycle))
                else:
                    self.history.check(
                        pc, load, actual, first, self.cycle, self.windows
                    )
                self.events["capability" if load.capability else "scalar"] += 1
            if commit["is_fence"]:
                assert not int(self.wb.o_sq_store_pending.value), (
                    "early fence",
                    hex(pc),
                )

    async def write(self, transfer: Write) -> None:
        """Write the strobed sectors in address order. Racing loads use the first."""
        for offset in (0, 32):
            mask = (transfer.mask >> offset) & SECTOR
            if not mask:
                continue
            self.writing = transfer.address + offset
            data = int.from_bytes(transfer.data[offset : offset + 32], "little")
            await self.dma(self.writing, data, strobe=mask)
            if offset == 0:
                self.windows[self.released] = self.dma_accepts[-1], self.cycle
                for pc, value, first, retired in self.deferred:
                    self.history.check(
                        pc, self.plan.loads[pc], value, first, retired, self.windows
                    )
                self.deferred.clear()
            self.writing = None
            self.events["sectors_written"] += 1
        self.events["full" if transfer.mask == FULL else "partial"] += 1
        self.release_pop()

    async def run(self) -> None:
        """Launch each publication read immediately after fence retirement."""
        self.dut.i_coherent_req_non_alloc.value = 0
        await self.start(self.plan.words)
        for index, phase in enumerate(self.plan.rounds):
            self.target = phase.speculative.address
            self.publication_fence = phase.fence
            self.dut._log.info(
                "DMA round %d line=%#x fence=%#x taken=%s mask=%#x",
                index,
                self.target,
                phase.fence,
                phase.taken,
                phase.speculative.mask,
            )
            await self.wait_for(lambda: bool(self.retired[phase.fence]), 20000)
            assert self.retired[phase.fence][0][0] == self.cycle
            self.events["fences"] += 1
            observed = await self.readback(PUBLISH, 64)
            assert observed == phase.published, (
                "publication",
                hex(phase.fence),
                observed.hex(),
                phase.published.hex(),
            )
            self.staged = None
            self.release_pop()
            await self.wait_for(lambda: self.staged is not None)
            await self.write(phase.speculative)
            self.launched = False
            await self.wait_for(lambda: self.launched)
            await self.write(phase.buffered)
        await self.finish(20000)
        assert await self.readback(PUBLISH, 64) == self.plan.image
        assert (
            await self.readback(self.target, 64)
            == self.plan.rounds[-1].speculative.after
        )
        assert self.register_reads == self.released == len(self.plan.pops)
        requests = 2 * len(self.plan.rounds) + self.events["sectors_written"] + 4
        assert len(self.coherent_requests) == len(self.coherent_responses) == requests
        assert not self.deferred and next(self.expected, None) is None
        self.dut._log.info(
            "DMA coverage %s pops=%d cycles=%d",
            dict(self.events),
            self.register_reads,
            self.cycle,
        )
        # The short program fixes the instruction stream and the bus delay
        # seed. Initial predictor state can still change the overlap counts.
        fixed = len(self.plan.rounds) == DIRECTED_ROUNDS
        for name, minimum in (
            ("in_flight", 8),
            ("cancelled", 4),
            ("cancelled_io", 7),
            ("owned", 14),
            ("buffered", 8),
            ("fence_wait", 8),
            ("full", 1),
            ("partial", 1),
            ("ar_stall", 1),
            ("aw_stall", 1),
            ("w_stall", 1),
            ("r_delay", 1),
            ("b_delay", 1),
        ):
            required = minimum if fixed else 1
            assert self.events[name] >= required, (name, required, self.events)


@cocotb.test(skip=not RVY_HYBRID)
async def speculative_dma(dut: Any) -> None:
    """Check the fixed smoke program or a longer reproducible random program."""
    extended = os.environ.get("FROST_DMA_RANDOM") == "1"
    seed = int(os.environ.get("FROST_DMA_SEED", "0xC07E"), 0) if extended else 0xD1A
    rounds = 64 if extended else DIRECTED_ROUNDS
    dut._log.info("DMA seed=%#x rounds=%d", seed, rounds)
    await Traffic(dut, Program(seed, rounds), Random(seed ^ 0xA51)).run()
