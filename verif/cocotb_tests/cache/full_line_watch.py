#    Copyright (c) 2026 John Goodacre.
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

"""Count the full-line store events of a program, from the store queue to the L1D.

The watch samples the production store queue and L1D of a frost build on
every CPU cycle. It counts the store queue's hints as the L1D receives them
(i_write_more with a write, the next-same claim with and without a write and
a claim that ends without one), overlapped cached plain writes, the store
buffer's claimed credit at seven and eight records, the L1D's gather and pair
holds, full-pair acquisitions at the head and by look-ahead, data-twin
installs, and store-queue flushes (full or partial) while a gather or pair
window is open.

Track each GetMZero from admission on either home D port to its U. For
full_line_test, a waiting DMA witness needs its own ingress acceptance,
home admission during that pair, probe after Release, result and external
response. Check the tagged program image on the probe and read paths.
The local acquisition-to-install and 64-cycle proximity counts describe
traffic independently of this witness.
A program that names the events it must reach fails without them.
"""

from collections import Counter, deque
from dataclasses import dataclass
from typing import Any

from cocotb.triggers import FallingEdge

from cocotb_tests.cache.home_order import HomeOrder, Transaction
from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack

# coherence_l1d operation_t: StoreOp 1, LookaheadOp 8, TwinOp 9.
STORE_OP = 1
LOOKAHEAD_OP = 8
TWIN_OP = 9
PROBE_INVALIDATE = 1
# The events that full_line_test exists to reach.
FULL_LINE_TEST_EVENTS = (
    "write_more",
    "claim_gap",
    "claim_write",
    "claim_three",
    "merge_four",
    "sq_overlap",
    "hold_head",
    "hold_next",
    "pair_head",
    "pair_lookahead",
    "data_twin",
    "squash_in_window",
    "dma_in_window",
    "probe_after_window",
    "ordered_dma",
)
# Proximity is diagnostic only. It never qualifies an ordered follower.
AFTER_WINDOW = 64
# The program initializes all 32 lines, writes each three times per mixed
# round, then sweeps the first eight starting lines in both DMA modes.
DMA_R = 0x81300000
DMA_END = DMA_R + 32 * 64
MIXED_VERSION = 1 + 3 * 12
SWEEP_LINES = 8


@dataclass
class Dma:
    """Retain one accepted line operation through both response and Release."""

    edge: int
    ident: int
    address: int
    write: int
    mask: int
    data: int
    pair: Transaction | None = None
    request: Transaction | None = None
    expected: int | None = None
    first: bool = False
    modified: bool = False
    probe: int | None = None
    reply: int | None = None
    response: tuple[int, int, int] | None = None


def _bits(value: int, low: int, width: int) -> int:
    return (value >> low) & ((1 << width) - 1)


class FullLineWatch:
    """Count full-line events across the store queue and the L1D."""

    def __init__(self, dut: Any, required: tuple[str, ...] = ()) -> None:
        """Locate the production store queue, L1D and its store buffer."""
        hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.clk = hart.i_clk
        self.rst = hart.rst_self
        self.l1d = hart.gen_coherent_tier.hart_cache.l1d
        self.buffer = self.l1d.store_buffer
        self.sq = hart.cpu_inst.u_tomasulo.u_sq
        self.addr_bits = len(self.l1d.i_address)
        memory = dut.cpu_and_memory_subsystem.cpu.cluster_memory
        self.ingress = memory.gen_coherent_tier.gen_dma_ingress.ingress
        self.home = memory.gen_coherent_tier.home
        self.required = required
        self.hits: Counter[str] = Counter()
        self.runs: list[dict[str, int]] = []
        self._reset_state()

    def _reset_state(self) -> None:
        self.prev_claim = 0
        self.prev_push = 0
        # 64-byte blocks of pairs acquired and not yet installed by their twin.
        self.pending: set[int] = set()
        # Cycle of each block's last data twin install.
        self.installed: dict[int, int] = {}
        self.cycle = 0
        self.order = HomeOrder(self.home, self.addr_bits)
        self.versions: Counter[int] = Counter()
        self.known: dict[int, int] = {}
        self.pairs: dict[int, Transaction] = {}
        # A sector's first ordered follower recalls private data. A snapshot
        # makes that version home-current, while a write removes the copy.
        self.snapshots: dict[int, bool] = {}
        self.dma: dict[int, Dma] = {}
        self.queued: deque[Dma] = deque()
        self.late: Dma | None = None
        self.finished: list[Dma] = []

    def _record_block(self, index: int) -> int:
        value = int(self.l1d.store_addr.value)
        return _bits(value, index * self.addr_bits, self.addr_bits) >> 6

    async def run(self) -> None:
        """Sample every CPU cycle; a reset starts the next run's counts."""
        while True:
            await FallingEdge(self.clk)
            if int(self.rst.value):
                if self.hits:
                    self.runs.append(dict(self.hits))
                    self.hits.clear()
                self._reset_state()
                continue
            self.sample()

    def _tagged(self, address: int) -> int:
        """Predict tagged(line, dw, version) from program-order scalar writes."""
        return (
            (self.versions[address] << 32)
            | (((address - DMA_R) // 64) << 8)
            | (address % 64 // 8)
        )

    def _sample_home(self) -> None:
        """Correlate a DMA follower with the exact pair that blocked its decision."""
        l1d, ingress, home = self.l1d, self.ingress, self.home
        edge = self.cycle
        if int(l1d.i_write_mask.value):
            addr = int(l1d.i_address.value)
            if DMA_R <= addr < DMA_END:
                assert addr % 8 == 0 and int(l1d.i_write_mask.value) == 255
                self.versions[addr] += 1
                assert int(l1d.i_write_data.value) == self._tagged(addr), (
                    edge,
                    hex(addr),
                    self.versions[addr],
                )
                self.known.pop(addr & -32, None)
        if int(ingress.i_req_valid.value) and int(ingress.o_req_ready.value):
            addr = int(ingress.i_req_addr.value)
            ident = int(ingress.i_req_id.value)
            assert ident not in self.dma
            op = Dma(
                edge,
                ident,
                addr,
                int(ingress.i_req_write.value),
                int(ingress.i_req_mask.value),
                int(ingress.i_req_data.value),
            )
            self.queued.append(op)
            self.dma[ident] = op
        if self.late is not None:
            # D_DATA_LATE carries the coh_d_t payload one cycle after D.
            # The capability tags occupy the least significant bits.
            bits = int(home.i_d.value)
            op = self.late
            if op.write:
                assert _bits(bits, 259 + CTAG_BITS, 32) == op.mask
                assert _bits(bits, CTAG_BITS, 256) == op.data
            self.late = None
        t = self.order.sample(edge)
        if t and t.opcode == 10 and DMA_R <= t.address < DMA_END:
            assert t.address % 64 == 0 and t.address not in self.pairs
            assert t.address >> 6 in self.pending, t
            self.pairs[t.address] = t
            for sector in (t.address, t.address + 32):
                self.snapshots.pop(sector, None)
                self.known[sector] = sum(
                    self._tagged(sector + 8 * i) << (64 * i) for i in range(4)
                )
        if t and t.q >> 7 == 2:
            op = self.queued.popleft()
            assert (t.q, t.address, t.opcode) == (
                0x160 | op.ident << 1,
                op.address,
                7 + op.write,
            )
            op.request = t
            self.late = op
            # Include requests that reached ingress before the pair when
            # predicting the first snapshot. Only later arrivals count as
            # the required ingress-to-response witness.
            pair = self.pairs.get(op.address & -64)
            op.pair = pair if pair and pair.u is None else None
            op.expected = self.known.get(op.address)
            if op.pair:
                assert op.expected is not None, (op, edge)
                op.first = op.address not in self.snapshots
                op.modified = not op.write and self.snapshots.get(op.address, True)
                self.snapshots[op.address] = op.modified
            if op.write and op.expected is not None:
                mask = sum(255 << (8 * i) for i in range(32) if op.mask >> i & 1)
                self.known[op.address] = (op.expected & ~mask) | (op.data & mask)
        for block, pair in tuple(self.pairs.items()):
            if pair.c == edge:
                assert (
                    pair.g is not None and pair.g < self.installed[block >> 6] < edge
                ), pair
            if pair.u == edge:
                del self.pairs[block]
        if not self.dma:
            assert not int(ingress.o_resp_valid.value), "unsolicited DMA response"
            return
        if int(home.o_p_valid.value) and int(home.i_p_ready.value):
            kind, tid, epoch, addr, src, reason, q, _, _ = unpack(
                int(home.o_p.value), (2, 6, 1, self.addr_bits, 2, 2, 9, 5, 3)
            )
            if src == 2 and tid < 20:
                op = self.dma[q >> 1 & 15]
                t = op.request
                assert t and (q, tid, addr, epoch) == (t.q, t.tid, op.address, 0)
                assert (kind, reason) == (1 if op.write else 3, op.write)
                assert op.probe is None
                op.probe = edge
        if int(home.i_r_valid.value) and int(home.o_r_ready.value):
            reply = unpack(
                int(home.i_r.value),
                (2, 6, 1, 1, self.addr_bits, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
            )
            for op in self.dma.values():
                t = op.request
                if t is not None and t.u is None and t.tid == reply[1]:
                    assert op.probe is not None and op.reply is None
                    assert reply[2:5] == (0, 0, op.address) and not reply[13]
                    if op.pair:
                        assert reply[5] == (3 if op.modified else 0), (op, reply)
                        assert reply[0] == reply[7] == int(op.first), (op, reply)
                        if op.first:
                            assert reply[8] == op.expected, (op, reply)
                        else:
                            self.hits["repeat_probe_ack"] += 1
                    op.reply = edge
        if int(ingress.o_resp_valid.value):
            ident = int(ingress.o_resp_id.value)
            op = self.dma[ident]
            t = op.request
            assert t is not None and t.g is not None and op.response is None
            assert not int(ingress.o_resp_error.value)
            data = int(ingress.o_resp_data.value)
            if op.write:
                assert t.u is not None and edge == t.u + 1
            else:
                assert edge >= t.g + 2
                if op.expected is not None:
                    assert data == op.expected and t.data == op.expected, op
            op.response = (edge, ident, data)
        for ident, op in tuple(self.dma.items()):
            t = op.request
            if not t or t.u is None:
                continue
            if op.response is None:
                assert edge == t.u, ("missing DMA response", op)
                continue
            if op.pair is not None:
                pair = op.pair
                assert (
                    pair.u is not None and pair.c is not None and t.decision is not None
                )
                assert op.edge <= t.d and pair.d < t.d < pair.u < t.decision, op
                assert op.probe is not None and op.reply is not None and t.g is not None
                assert t.decision < op.probe < op.reply < t.g, op
                if pair.d < op.edge:
                    self.hits["ordered_dma"] += 1
                    if self.versions[op.address] > MIXED_VERSION:
                        self.hits["sweep_dma"] += 1
                    self.hits["ordered_write" if op.write else "ordered_read"] += 1
            self.finished.append(op)
            del self.dma[ident]

    def sample(self) -> None:
        """Count this cycle's events."""
        l1d, sq, hits = self.l1d, self.sq, self.hits
        self.cycle += 1
        if self.required:
            self._sample_home()
        push = int(l1d.store_push.value)
        claim = int(l1d.merge_claim.value)
        count = int(l1d.store_count.value)
        if push:
            hits["writes"] += 1
            hits["write_more"] += int(l1d.i_write_more.value)
            hits["merge_four"] += int(count == len(l1d.store_zero))
        if claim:
            hits["claim_write" if push else "claim_gap"] += 1
        if self.prev_claim and not self.prev_push and not claim and not push:
            hits["claim_drop"] += 1
        self.prev_claim, self.prev_push = claim, push
        hits["claim_three"] += int(
            push
            and claim
            and count == len(l1d.store_zero) - 1
            and self.buffer.o_ready.value
        )
        if (
            int(sq.o_mem_write_en.value)
            and int(sq.o_mem_write_is_cached.value)
            and int(sq.write_inflight_cnt.value) != 0
            and int(sq.write_inflight_cached.value)
        ):
            hits["sq_overlap"] += 1
        hits["hold_head"] += int(l1d.gather_hold_head.value)
        hits["hold_next"] += int(l1d.gather_hold_next.value)
        window = int(l1d.gather_open.value) or int(l1d.pair_open.value)
        if window and int(sq.i_flush_all.value):
            hits["flush_all_in_window"] += 1
        if window and int(sq.i_flush_en.value):
            hits["flush_partial_in_window"] += 1
        if window and (int(sq.i_flush_all.value) or int(sq.i_flush_en.value)):
            hits["squash_in_window"] += 1
        operation = int(l1d.operation_q.value)
        if int(l1d.store_acquire.value) and int(l1d.pair_acquire_q.value):
            hits["pair_lookahead" if operation == LOOKAHEAD_OP else "pair_head"] += 1
            self.pending.add(self._record_block(int(l1d.store_selected_q.value)))
        if int(l1d.store_pop.value) and operation == TWIN_OP:
            head = int(l1d.store_head_index.value)
            if not (int(l1d.store_zero.value) >> head & 1):
                hits["data_twin"] += 1
                block = self._record_block(head)
                self.pending.discard(block)
                self.installed[block] = self.cycle
        ingress = self.ingress
        if int(ingress.i_req_valid.value) and int(ingress.o_req_ready.value):
            block = int(ingress.i_req_addr.value) >> 6
            kind = "write" if int(ingress.i_req_write.value) else "read"
            if block in self.pending:
                hits["dma_in_window"] += 1
                hits[f"dma_{kind}_in_window"] += 1
        if int(l1d.i_p_valid.value) and int(l1d.o_p_ready.value):
            probe = int(l1d.i_p.value)
            width = len(l1d.i_p)
            block = _bits(probe, 21, self.addr_bits) >> 6
            opcode = _bits(probe, width - 2, 2)
            if int(l1d.twin_fill_q.value):
                hits["probe_twin_owed"] += 1
            kind = "inval" if opcode == PROBE_INVALIDATE else "read"
            if block in self.pending:
                hits["probe_pair_window"] += 1
            done = self.installed.get(block)
            if done is not None and self.cycle - done <= AFTER_WINDOW:
                hits["probe_after_window"] += 1
                hits[f"probe_{kind}_after_window"] += 1

    def verify(self, log: Any) -> None:
        """Log the run's counts and require the named events."""
        if self.required:
            assert not self.dma and not self.pairs, (self.dma, self.pairs)
            for addr in range(DMA_R, DMA_END, 8):
                version = MIXED_VERSION
                if addr < DMA_R + SWEEP_LINES * 64:
                    version += 3 * 2 * SWEEP_LINES
                assert self.versions[addr] == version, (
                    hex(addr),
                    self.versions[addr],
                    version,
                )
            witnesses = [op for op in self.finished if op.pair and op.pair.d < op.edge]
            for direction in (0, 1):
                match = next((op for op in witnesses if op.write == direction), None)
                if match is not None:
                    log.info("Ordered DMA witness %s", match)
        counts = dict(self.hits)
        log.info(f"FULL_LINE_WATCH {sorted(counts.items())}")
        missing = [event for event in self.required if not counts.get(event)]
        assert not missing, f"full-line events missed {missing}: {counts}"
