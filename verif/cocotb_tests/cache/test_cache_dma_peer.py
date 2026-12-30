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


"""Pair the component DMA sequencer with the real validation, load and SC units."""

from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge
from cocotb_tests.tomasulo.load_queue.lq_interface import (
    AMOADD_D,
    pack_lq_addr_update,
    pack_lq_alloc,
    unpack_fu_complete,
)
from cocotb_tests.tomasulo.load_queue.lq_model import MEM_SIZE_DOUBLE

A = 0x8000_0020
B = A + 32
OLD = 0x1234_5678_9ABC_DEF0
NEW = 0xDEAD_BEEF_8765_4321
MASK = 0b0101_0011
# A little-endian DMA updates selected bytes of the first and second dwords.
MERGED = int.from_bytes(
    bytes((NEW if MASK & (1 << i) else OLD) >> (8 * i) & 255 for i in range(8)),
    "little",
)


class Peer:
    """Drive on falling edges and check the entire contract on each active edge."""

    def __init__(self, dut: Any) -> None:
        """Keep distinct expected and observed histories for the CPU and DMA."""
        self.dut = dut
        self.lines: dict[int, int] = {}
        self.admitted: dict[int, int] = {}
        self.probes: list[int] = []
        self.invalidated: list[int] = []
        self.done: list[int] = []
        self.released: list[int] = []
        self.release_due: int | None = None
        self.responses: list[int] = []
        self.issued: list[int] = []
        self.observed: dict[int, int] = {}
        self.reads: list[tuple[int, int]] = []
        self.fills = self.hits = self.sc_requests = 0
        self.results: list[tuple[int, int]] = []
        self.sc_results: list[tuple[int, int]] = []
        self.busy = 0
        self.replays: list[int] = []

    async def reset(self) -> None:
        """Start with no memory responses, no probe grants and L2 stalled."""
        d = self.dut
        for name in (
            "alloc addr_update head_tag commit_valid commit_tag sc_valid sc_addr "
            "sc_commit sc_reply mem_read_valid mem_read_id mem_read_data amo_mem_write_done "
            "dma_req_valid dma_req_addr dma_req_id probe_req_ready probe_ack_valid "
            "probe_ack_id down_req_ready down_resp_valid down_resp_id"
        ).split():
            getattr(d, "i_" + name).value = 0
        d.i_dma_req_wdata.value = NEW | (NEW << 64)
        d.i_dma_req_wstrb.value = MASK | (MASK << 8)
        d.i_sq_committed_empty.value = 1
        d.i_rst.value = 1
        self.clock = Clock(d.i_clk, 10, unit="ns")
        self.clock.start()
        for _ in range(4):
            await FallingEdge(d.i_clk)
        d.i_rst.value = 0

    async def step(self) -> None:
        """Sample all pulses, even while waiting for a different channel."""
        d = self.dut
        await RisingEdge(d.i_clk)
        # In these scenarios every new request while a DMA owns its
        # line is atomic. Check all issue pulses, including release.
        if d.o_sc_request.value:
            assert int(d.i_sc_addr.value) & ~31 not in self.admitted.values()
        if d.o_amo_mem_write_en.value:
            assert int(d.o_amo_mem_write_addr.value) & ~31 not in self.admitted.values()
        if d.o_mem_read_en.value:
            assert int(d.o_mem_read_addr.value) & ~31 not in self.admitted.values()
            self.reads.append(
                (int(d.o_mem_read_addr.value), int(d.o_mem_read_id.value))
            )
        self.fills += int(d.o_l0_fill.value)
        self.hits += int(d.o_l0_hit.value)
        self.sc_requests += int(d.o_sc_request.value)
        for signal, results in (
            (d.o_fu_complete, self.results),
            (d.o_sc_fu_complete, self.sc_results),
        ):
            result = unpack_fu_complete(int(signal.value))
            if result.valid:
                assert not result.exception
                results.append((result.tag, result.value))
        if d.o_coh_observe_valid.value:
            tag = int(d.o_coh_observe_rob_tag.value)
            self.observed[tag] = int(d.o_coh_observe_addr.value) & ~31
        if d.i_commit_valid.value:
            self.observed.pop(int(d.i_commit_tag.value), None)
        if d.o_coh_query_busy.value:
            self.busy += 1

        assert int(d.o_lq_block_valid.value) == sum(1 << s for s in self.admitted)
        for slot, line in self.admitted.items():
            assert (int(d.o_lq_block_addr.value) >> (64 * slot)) & (
                (1 << 64) - 1
            ) == line
        assert bool(d.o_coh_release_valid.value) == (self.release_due is not None)
        assert bool(d.o_probe_release_valid.value) == (self.release_due is not None)
        if self.release_due is not None:
            slot = self.release_due
            assert int(d.o_coh_release_slot.value) == slot
            assert int(d.o_probe_release_id.value) == 8 + slot
            self.released.append(slot)
            self.admitted.pop(slot)
            self.release_due = None

        if d.i_dma_req_valid.value:
            assert d.o_dma_req_ready.value
        if d.o_coh_admit_valid.value:
            slot = int(d.o_coh_admit_slot.value)
            assert self.lines[slot] == int(d.o_coh_admit_addr.value)
            if d.o_admit_ready.value:
                assert d.o_lq_admit_pulse.value
                assert slot not in self.admitted
                self.admitted[slot] = self.lines[slot]
        if d.o_probe_req_valid.value:
            slot = int(d.o_probe_req_id.value) - 8
            assert self.admitted[slot] == int(d.o_probe_req_addr.value)
            assert d.o_probe_req_inval.value
            if d.i_probe_req_ready.value:
                self.probes.append(slot)
        if d.o_lq_inval_valid.value:
            slot = int(d.o_coh_inval_slot.value)
            assert d.o_coh_inval_valid.value and slot in self.probes
            assert int(d.o_lq_inval_addr.value) == self.admitted[slot]
            self.invalidated.append(slot)
        if d.o_inval_done.value:
            slot = int(d.o_coh_inval_slot.value)
            assert d.o_coh_inval_valid.value and slot in self.invalidated
            line = self.admitted[slot]
            expected = sum(1 << t for t, addr in self.observed.items() if addr == line)
            self.replays.append(int(d.o_replay_set_mask.value))
            assert self.replays[-1] == expected
            if d.o_reservation_valid.value:
                assert int(d.o_reservation_addr.value) & ~31 != line
            self.done.append(slot)
        else:
            assert not d.o_replay_set_mask.value
        if d.o_down_req_valid.value:
            slot = int(d.o_down_req_id.value) - 4
            assert slot in self.done and slot not in self.issued
            assert d.o_down_req_write.value
            assert int(d.o_down_req_addr.value) == self.admitted[slot]
            assert int(d.o_down_req_wdata.value) == NEW | (NEW << 64)
            assert int(d.o_down_req_wstrb.value) == MASK | (MASK << 8)
            if d.i_down_req_ready.value:
                self.issued.append(slot)
                self.release_due = slot
        if d.o_dma_resp_valid.value:
            slot = int(d.o_dma_resp_id.value) - 4
            assert slot in self.released and not d.o_dma_resp_error.value
            self.responses.append(slot)
        await FallingEdge(d.i_clk)

    async def wait(self, condition: Callable[[], bool]) -> None:
        """Bound even waits involving multiple peer stages."""
        for _ in range(40):
            if condition():
                return
            await self.step()
        raise AssertionError(f"peer timed out: {vars(self)}")

    async def cycles(self, count: int) -> None:
        """Keep scoring while holding the environment constant."""
        for _ in range(count):
            await self.step()

    async def dispatch(self, tag: int, addr: int, kind: str = "load") -> None:
        """Use the LQ fixture's type packers for a cached 64-bit operation."""
        d = self.dut
        d.i_head_tag.value = tag
        if kind == "sc":
            d.i_sc_valid.value = 1
            d.i_sc_addr.value = addr
            await self.step()
            d.i_sc_valid.value = 0
            return
        d.i_alloc.value = pack_lq_alloc(
            valid=True,
            rob_tag=tag,
            size=MEM_SIZE_DOUBLE,
            is_lr=kind == "lr",
            is_amo=kind == "amo",
            amo_op=AMOADD_D if kind == "amo" else 0,
        )
        await self.step()
        d.i_alloc.value = 0
        d.i_addr_update.value = pack_lq_addr_update(True, tag, addr, amo_rs2=3)
        await self.step()
        d.i_addr_update.value = 0

    async def reply(self, addr: int, data: int, *, fills: bool) -> None:
        """Answer one recorded cached read and check actual L0 fill permission."""
        d = self.dut
        await self.wait(lambda: bool(self.reads))
        actual, ident = self.reads.pop(0)
        assert actual == addr
        d.i_mem_read_id.value = ident
        d.i_mem_read_data.value = data
        d.i_mem_read_valid.value = 1
        before = self.fills
        await self.step()
        d.i_mem_read_valid.value = 0
        assert self.fills == before + int(fills)

    async def load(self, tag: int, addr: int, data: int, *, lr: bool = False) -> None:
        """Expect a miss with one result. Commit only LR, keeping loads observable."""
        await self.dispatch(tag, addr, "lr" if lr else "load")
        await self.reply(addr, data, fills=not lr)
        await self.wait(lambda: bool(self.results))
        assert self.results.pop(0) == (tag, data)
        assert self.observed[tag] == addr & ~31
        if lr:
            assert self.dut.o_reservation_valid.value
            assert int(self.dut.o_reservation_addr.value) == addr
            self.dut.i_commit_valid.value = 1
            self.dut.i_commit_tag.value = tag
            await self.step()
            self.dut.i_commit_valid.value = 0

    async def write(self, line: int) -> None:
        """Offer a new write on a distinct line, leaving the probe stalled."""
        d = self.dut
        slot = len(self.lines)
        self.lines[slot] = line
        d.i_dma_req_addr.value = line
        d.i_dma_req_id.value = slot + 4
        d.i_dma_req_valid.value = 1
        await self.step()
        d.i_dma_req_valid.value = 0

    async def probe(self, slot: int) -> None:
        """Return only a previously accepted probe, then check peer latency."""
        d = self.dut
        await self.wait(lambda: slot in self.admitted)
        d.i_probe_req_ready.value = 1
        await self.step()
        d.i_probe_req_ready.value = 0
        assert self.probes[-1] == slot
        d.i_probe_ack_valid.value = 1
        d.i_probe_ack_id.value = slot + 8
        await self.step()
        d.i_probe_ack_valid.value = 0
        await self.wait(lambda: bool(d.o_coh_inval_valid.value))
        for _ in range(3):
            assert d.o_coh_inval_valid.value and not d.o_inval_done.value
            assert int(d.o_coh_inval_slot.value) == slot
            await self.step()
        assert d.o_inval_done.value
        await self.step()
        await self.wait(lambda: bool(d.o_down_req_valid.value))

    async def release(self, slot: int) -> None:
        """Accept exactly one write and sample both releases on the next edge."""
        self.dut.i_down_req_ready.value = 1
        await self.step()
        self.dut.i_down_req_ready.value = 0
        assert self.release_due == slot
        await self.step()

    async def finish(self) -> None:
        """Return back-to-back acknowledgements in reverse order and drain."""
        d = self.dut
        slots = list(self.lines)
        for slot in reversed(slots):
            d.i_down_resp_id.value = slot + 4
            d.i_down_resp_valid.value = 1
            await self.step()
        d.i_down_resp_valid.value = 0
        await self.cycles(6)
        assert (
            self.probes
            == self.invalidated
            == self.done
            == self.issued
            == self.released
            == slots
        )
        assert self.responses == slots[::-1]
        assert (
            not self.admitted
            and not self.reads
            and not self.results
            and not self.sc_results
        )


@cocotb.test()
async def test_dma_admit_inval_release_same_line(dut: Any) -> None:
    """Cancel LR, replay only matching observations and hold a real SC through L2."""
    p = Peer(dut)
    await p.reset()
    await p.load(0, A, OLD, lr=True)
    await p.load(1, A + 8, OLD)
    await p.load(2, B, NEW)
    await p.write(A)
    await p.probe(0)
    assert p.replays == [1 << 1]
    assert not dut.o_reservation_valid.value
    await p.dispatch(3, A, "sc")
    await p.cycles(12)
    assert dut.o_sc_head_addr_valid.value and dut.o_sc_hold.value
    assert not p.sc_results and not p.sc_requests
    await p.release(0)
    await p.wait(lambda: bool(p.sc_results))
    assert p.sc_results.pop() == (3, 1) and not p.sc_requests
    await p.finish()
    # B is still a hit. A must miss, even though it was filled just before DMA.
    hits = p.hits
    await p.dispatch(4, B)
    await p.wait(lambda: bool(p.results))
    assert p.results.pop() == (4, NEW) and p.hits == hits + 1 and not p.reads
    await p.load(5, A + 8, MERGED)


@cocotb.test()
async def test_dma_atomic_windows(dut: Any) -> None:
    """Hold an AMO write or successful SC open. Only a different line may enter."""
    for kind, commit_delay in (("amo", 0), ("sc", 0), ("sc", 6)):
        p = Peer(dut)
        await p.reset()
        if kind == "sc":
            await p.load(0, A, OLD, lr=True)
        await p.dispatch(1, A, kind)
        if kind == "amo":
            await p.reply(A, OLD, fills=False)
            await p.wait(lambda: bool(dut.o_amo_mem_write_en.value))
            assert int(dut.o_amo_mem_write_data.value) == OLD + 3
        else:
            await p.wait(lambda: bool(dut.o_sc_ready.value))
            assert p.sc_requests == 1
        await p.write(B)
        await p.wait(lambda: 0 in p.admitted)
        await p.write(A)
        await p.probe(0)
        await p.cycles(6)
        assert p.admitted == {0: B} and dut.o_coh_admit_valid.value
        assert int(dut.o_lq_query_addr.value) == A
        if kind == "amo":
            assert p.busy >= 6 and dut.o_amo_mem_write_en.value
            dut.i_amo_mem_write_done.value = 1
            await p.step()
            dut.i_amo_mem_write_done.value = 0
            await p.wait(lambda: bool(p.results))
            assert p.results.pop() == (1, OLD)
        else:
            assert dut.o_reservation_valid.value
            dut.i_sc_reply.value = 1
            await p.step()
            dut.i_sc_reply.value = 0
            assert p.sc_results.pop() == (1, 0)
            # An empty committed queue before the SC retires cannot
            # release its line. Exercise both immediate and late commit.
            await p.cycles(commit_delay)
            assert p.admitted == {0: B} and not dut.o_admit_ready.value
            dut.i_sq_committed_empty.value = 0
            dut.i_sc_commit.value = 1
            await p.step()
            dut.i_sc_commit.value = 0
            await p.cycles(6)
            assert p.admitted == {0: B} and not dut.o_admit_ready.value
            dut.i_sq_committed_empty.value = 1
        await p.wait(lambda: len(p.admitted) == 2)
        await p.release(0)
        await p.probe(1)
        await p.release(1)
        await p.finish()
        p.clock.stop()


@cocotb.test()
async def test_dma_late_reply(dut: Any) -> None:
    """Block a stale L0 fill and hold a new LR or AMO through release."""
    for kind in ("lr", "amo"):
        p = Peer(dut)
        await p.reset()
        await p.dispatch(1, A)
        await p.wait(lambda: bool(p.reads))
        assert p.observed[1] == A
        await p.write(A)
        await p.probe(0)
        assert p.replays == [1 << 1]
        await p.reply(A, OLD, fills=False)
        await p.wait(lambda: bool(p.results))
        assert p.results.pop() == (1, OLD)
        await p.dispatch(2, A, kind)
        await p.cycles(12)
        assert not p.reads and not dut.o_reservation_valid.value and p.busy
        await p.release(0)
        await p.reply(A, MERGED, fills=False)
        if kind == "amo":
            await p.wait(lambda: bool(dut.o_amo_mem_write_en.value))
            assert int(dut.o_amo_mem_write_addr.value) == A
            assert int(dut.o_amo_mem_write_data.value) == MERGED + 3
            dut.i_amo_mem_write_done.value = 1
            await p.step()
            dut.i_amo_mem_write_done.value = 0
        await p.wait(lambda: bool(p.results))
        assert p.results.pop() == (2, MERGED)
        assert bool(dut.o_reservation_valid.value) == (kind == "lr")
        await p.finish()
        await p.load(3, A, MERGED + (3 if kind == "amo" else 0))
        p.clock.stop()
