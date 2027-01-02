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

"""Two FP instructions sharing lanes, snapshots, writeback and exact flags."""

import random
import struct
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product
from typing import Any, ClassVar

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from ..fp_boundaries import Format, boundary_rng
from .test_vec_engine import Model, start_clock_in_reset
from .test_vec_fcvt import fp_value
from .test_vec_fp_exec import (
    SPECS,
    UnorderedSumOracle,
    execute,
    geometry,
    has_sum_unit,
    op_beat_width,
    unordered_sum,
)


def vector_fp_stream(bits: int) -> bool:
    """Match vec_pkg::vector_fp_stream."""
    f6 = (bits >> 26) & 0x3F
    f3 = (bits >> 12) & 0x7
    if f3 != 5 and f6 in (1, 3, 5, 7, 0x31, 0x33):
        return False
    return not (0x18 <= f6 <= 0x1F) and f6 not in (0x10, 0x17, 0x0E, 0x0F)


def vector_fp_overlap(bits: int) -> bool:
    """Match vec_pkg::vector_fp_overlap."""
    f6 = (bits >> 26) & 0x3F
    vm = (bits >> 25) & 1
    vs1 = (bits >> 15) & 0x1F
    if f6 == 0x17 and vm:
        return True
    return (
        vector_fp_stream(bits)
        and f6 not in (0x20, 0x21)
        and not (f6 == 0x13 and vs1 != 16)
    )


@dataclass(frozen=True)
class Instruction:
    """Architectural operation and the predecoded register dependency masks."""

    name: str
    sew: int = 32
    vl: int = 2
    vd: int = 16
    vs2: int = 8
    vs1: int = 24
    vm: int = 1
    start: int = 0
    rm: int = 0
    scalar: int = 0xFFFFFFFF3F800000
    scalar_form: bool = False
    # Sums use their own unit. Same-width FP16 sums remain exclusive.
    sum_unit: ClassVar[bool] = False

    def detached(self) -> bool:
        """Whether this is a sum that leaves the executor once it has its elements."""
        _, dw, _, _ = geometry(self.name, self.sew)
        return self.sum_unit and self.name.endswith("sum") and dw >= 32

    def encoded(self, vlen: int) -> tuple[dict[str, int], bool]:
        """Encode one instruction and conservatively cover every operand group."""
        _, f6, f3, code = next(s for s in SPECS if s[0] == self.name)
        if self.name == "mv_v_f":
            assert self.vm == 1 and self.vs2 == 0, self
        if self.name == "mv_v_f" or self.scalar_form:
            f3 = 5
        aw, dw, _, red = geometry(self.name, self.sew)

        def group(base: int, width: int, length: int) -> int:
            count = max(1, (length * width + vlen - 1) // vlen)
            return ((1 << count) - 1) << base

        wr = group(self.vd, dw, 1 if red else self.vl)
        rw = wr
        if self.name != "mv_v_f":
            rw |= group(self.vs2, aw, self.vl)
            if code is None and f3 != 5:
                rw |= group(self.vs1, dw if red else self.sew, 1 if red else self.vl)
        if not self.vm:
            rw |= 1
        field = self.vs1 if code is None else code
        bits = (
            f6 << 26
            | self.vm << 25
            | self.vs2 << 20
            | field << 15
            | f3 << 12
            | self.vd << 7
            | 0x57
        )
        return dict(
            i_insn=bits,
            i_sew=self.sew.bit_length() - 4,
            i_vl=self.vl,
            i_vstart=self.start,
            i_frm=self.rm,
            i_scalar=self.scalar,
            i_rw_mask=rw,
            i_wr_mask=wr,
            i_overlap=int(vector_fp_overlap(bits) or self.detached()),
        ), f3 == 5

    def forwardable(self, vlen: int) -> bool:
        """Only complete same-width FP32/64 arithmetic can bypass the VRF."""
        return (
            self.name
            in {
                "add",
                "sub",
                "rsub",
                "mul",
                "macc",
                "nmacc",
                "msac",
                "nmsac",
                "madd",
                "nmadd",
                "msub",
                "nmsub",
            }
            and self.sew in (32, 64)
            and self.vm == 1
            and self.start == 0
            and 0 < self.vl <= vlen // self.sew
        )

    def takes_forward(self, vlen: int) -> bool:
        """Whether it can consume rounded beats, as a sum of one register also can."""
        return self.forwardable(vlen) or (
            self.detached()
            and self.name in {"redusum", "redosum"}
            and self.vm == 1
            and 0 < self.vl <= vlen // self.sew
        )


@dataclass
class Producer:
    """Expected writes still due from one accepted instruction."""

    owner: int
    op: Instruction
    writes: deque[tuple[int, int, int]]
    launches: int = 0

    @classmethod
    def from_result(
        cls, owner: int, op: Instruction, model: Model, mask: int, lanes: int = 2
    ) -> "Producer":
        """Pack active elements into dynamic-width beats or whole broadcast registers."""
        _, dw, _, reduction = geometry(op.name, op.sew)
        per_reg = model.vlen // dw
        group = per_reg if op.name == "mv_v_f" else op_beat_width(op.name, lanes)
        beats: dict[int, int] = {}
        for i in range(op.start, op.vl):
            if not reduction and not op.vm and not (mask >> i & 1):
                continue
            element = 0 if reduction else i
            byte = element % per_reg * (dw // 8)
            key = element // group
            beats[key] = beats.get(key, 0) | (((1 << (dw // 8)) - 1) << byte)
        writes: deque[tuple[int, int, int]] = deque()
        for beat, enable in beats.items():
            reg = op.vd + beat * group // per_reg
            writes.append((reg, enable, model.regs[reg]))
        return cls(owner, op, writes)


class OverlapBench:
    """Registered VRF model plus per-instruction SoftFloat completion queue."""

    def __init__(self, dut: Any) -> None:
        """Attach the VRF image and the ordered reference queue."""
        self.dut = dut
        self.vlen = len(dut.o_wdata)
        self.lanes = int(dut.LANES.value)
        self.registered = int(dut.VRF_REG_DATA.value)
        self.registered_hazard = int(dut.REGISTERED_HAZARD.value)
        self.sum_unit = has_sum_unit(dut)
        Instruction.sum_unit = self.sum_unit
        self.sums_passed = 0
        self.model = Model(self.vlen)
        self.memory = [0] * 32
        self.read_stage = 0
        self.expected: deque[tuple[int, Instruction]] = deque()
        self.producers: deque[Producer] = deque()
        self.allocate = 0
        self.prepared: Instruction | None = None
        self.visible = [0] * 32
        self.completed = 0
        self.overlapped = 0
        self.both = 0
        self.broadcast_conflicts = 0
        self.accepted_cycles: list[int] = []
        self.cycle = 0
        self.launches: list[tuple[int, int]] = []
        self.completion_cycles: list[int] = []
        self.forwarded_admissions = 0
        self.fast_admissions = 0
        self.fast_and_forwarded = 0
        self.fast_non_forwarded = 0
        self.next_a_edges = 0
        self.next_b_edges = 0
        self.forwarded_returns = 0
        self.measure_chain = False
        self.first_forward_cycle: int | None = None
        self.forward_delay = 0
        self.return_to_launch: list[int] = []
        self.observe = False
        self.observations: list[dict[str, int]] = []
        self.last = Instruction("add").encoded(self.vlen)[0]
        self.registered_head: Instruction | None = None
        self.pending_usums: deque[UnorderedSumOracle] = deque()
        self.active_usum: UnorderedSumOracle | None = None

    def score_write(self, addr: int, enable: int, data: int) -> None:
        """Match in-order arithmetic, allowing a disjoint broadcast to pass.

        A detached sum and the instruction beside it may write in either order.
        """
        candidates = [p for p in self.producers if p.writes]
        assert candidates, f"cycle {self.cycle}: unsolicited write v{addr}"
        producer = candidates[0]
        if producer.writes[0][0] != addr and len(candidates) == 2:
            assert any(p.op.detached() or p.op.name == "mv_v_f" for p in candidates), (
                f"cycle {self.cycle}: v{addr} written before v{producer.writes[0][0]}"
            )
            self.sums_passed += int(producer.op.detached())
            producer = candidates[1]
        reg, be, value = producer.writes.popleft()
        assert (addr, enable) == (reg, be), (
            self.cycle,
            producer.op,
            addr,
            enable,
            reg,
            be,
        )
        mask = sum(255 << (8 * i) for i in range(self.vlen // 8) if be >> i & 1)
        assert (data ^ value) & mask == 0, (
            f"cycle {self.cycle}: {producer.op} v{reg} be={be:#x} "
            f"got {data & mask:#x} expected {value & mask:#x}"
        )
        self.visible[reg] = (self.visible[reg] & ~mask) | (value & mask)
        if producer.op.name == "mv_v_f":
            assert int(self.dut.broadcast_context_q.value) == producer.owner
        elif producer.op.detached() or (
            self.sum_unit and producer.op.name.endswith("sum")
        ):
            assert int(self.dut.serial_context.value) == producer.owner
        elif "red" not in producer.op.name:
            assert int(self.dut.stream_context_q.value) == producer.owner

    def forwarding(self, op: Instruction, scalar: bool) -> tuple[int, int, int]:
        """Exclude the retiring head and derive the producer, source bits and mask."""
        mask = sources = 0
        owner = -1
        for index, p in enumerate(self.producers):
            if index == 0 and not p.writes:
                continue
            older = p.op
            assert p.owner != self.allocate, "reuse of live owner"
            if (
                self.prepared == op
                and op.takes_forward(self.vlen)
                and older.forwardable(self.vlen)
                and older.sew == op.sew
                and older.vl >= op.vl
                and p.launches
                == (older.vl + op_beat_width(older.name, self.lanes) - 1)
                // op_beat_width(older.name, self.lanes)
            ):
                mask |= 1 << older.vd
                owner = p.owner
                sources |= int(older.vd == op.vs2)
                sources |= int(not scalar and older.vd == op.vs1) << 1
                sources |= int(older.vd == op.vd) << 2
        return mask, sources, owner

    async def tick(
        self,
        insn: Instruction | None = None,
        reset: bool = False,
        prepare: bool = True,
        issue: bool = True,
        next_head: Instruction | None = None,
        next_a_insn: Instruction | None = None,
    ) -> bool:
        """Sample one write/admission and check the resulting completion pulse."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = reset
        dut.i_valid.value = 0
        dut.i_next_a.value = 0
        dut.i_next_a_rw_mask.value = 0
        dut.i_next_a_wr_mask.value = 0
        dut.i_next_b.value = 0
        dut.i_next_b_rw_mask.value = 0
        dut.i_next_b_wr_mask.value = 0
        dut.i_prepare.value = insn is not None and not reset and prepare
        if insn is not None:
            self.last, scalar_form = insn.encoded(self.vlen)
        for pin, val in self.last.items():
            getattr(dut, pin).value = val
        await Timer(1, unit="ns")
        accepted = (
            insn is not None and bool(int(dut.o_ready.value)) and not reset and issue
        )
        dut.i_valid.value = accepted
        if self.registered_hazard and not reset:
            if next_a_insn is not None:
                enc_a = next_a_insn.encoded(self.vlen)[0]
                dut.i_next_a.value = 1
                dut.i_next_a_rw_mask.value = enc_a["i_rw_mask"]
                dut.i_next_a_wr_mask.value = enc_a["i_wr_mask"]
                self.next_a_edges += 1
            elif accepted and next_head is not None:
                enc_b = next_head.encoded(self.vlen)[0]
                dut.i_next_b.value = 1
                dut.i_next_b_rw_mask.value = enc_b["i_rw_mask"]
                dut.i_next_b_wr_mask.value = enc_b["i_wr_mask"]
                self.next_b_edges += 1
        await Timer(1, unit="ns")
        we, addr = int(dut.o_we.value), int(dut.o_waddr.value)
        data, enable = int(dut.o_wdata.value), int(dut.o_wbe.value)
        sources = 0
        if reset:
            self.expected.clear()
            self.producers.clear()
            self.pending_usums.clear()
            self.active_usum = None
            self.allocate = 0
            self.first_forward_cycle = None
            self.registered_head = None
        else:
            if self.sum_unit:
                if int(dut.sum_open.value) and int(dut.f6.value) in (0x01, 0x31):
                    assert self.active_usum is None and self.pending_usums
                    self.active_usum = self.pending_usums.popleft()
                if int(dut.ordered_launch.value) and int(
                    dut.g_sum.u_sum.unordered_q.value
                ):
                    assert self.active_usum is not None
                    pair = (
                        int(dut.u_ordered_sum.i_a.value),
                        int(dut.u_ordered_sum.i_acc.value),
                    )
                    assert pair == self.active_usum.pairs[self.active_usum.launches], (
                        self.cycle,
                        self.active_usum.launches,
                        pair,
                        self.active_usum.pairs[self.active_usum.launches],
                    )
                    self.active_usum.launch(*pair)
                if int(dut.sum_take.value) and int(dut.g_sum.u_sum.unordered_q.value):
                    assert self.active_usum is not None
                    oracle = self.active_usum
                    self.active_usum = None
                    u_val, u_flags = oracle.finish()
                    self.model.set_elem(oracle.vd, 0, oracle.dw, u_val)
                    for idx, prod in enumerate(self.producers):
                        if prod.owner == oracle.owner and prod.writes:
                            reg, be, _ = prod.writes[0]
                            prod.writes[0] = (reg, be, self.model.regs[reg])
                            _, op_exp = self.expected[idx]
                            self.expected[idx] = (u_flags, op_exp)
                            break
            if not self.producers:
                self.visible = self.model.regs.copy()
            if we:
                self.score_write(addr, enable, data)
            if int(dut.stream_launch.value):
                producer = self.producers[-1]
                if producer.op.forwardable(self.vlen):
                    assert (
                        int(dut.idx_q.value)
                        == op_beat_width(producer.op.name, self.lanes)
                        * producer.launches
                    )
                    producer.launches += 1
        if accepted:
            assert insn is not None
            fwd_mask, sources, owner_id = self.forwarding(insn, scalar_form)
            assert int(dut.forward_mask.value) == fwd_mask, (
                self.cycle,
                insn,
                self.producers,
            )
            forwarded = bool(sources)
            fast = bool(int(dut.fast_accept.value))
            self.forwarded_admissions += forwarded
            self.fast_admissions += fast
            self.fast_and_forwarded += fast and forwarded
            self.fast_non_forwarded += fast and not forwarded
            self.overlapped += int(not int(dut.o_idle.value))
            self.accepted_cycles.append(self.cycle)
            mask_before = self.model.regs[0]
            if (
                self.sum_unit
                and insn.name in {"redusum", "wredusum"}
                and insn.vl > insn.start
            ):
                aw_u, dw_u, _, _ = geometry(insn.name, insn.sew)
                active_u = [
                    self.model.elem(insn.vs2, i, aw_u)
                    for i in range(insn.start, insn.vl)
                    if insn.vm or (mask_before >> i) & 1
                ]
                oracle = UnorderedSumOracle(
                    self.model.elem(insn.vs1, 0, dw_u),
                    active_u,
                    aw_u,
                    dw_u,
                    insn.rm,
                    vd=insn.vd,
                    owner=self.allocate,
                )
                # Forwarding and neighbouring work must preserve the tree.
                # Predict the pairs before the first addition can launch.
                assert insn.start == 0
                scratch = Model(self.vlen)
                scratch.regs = self.model.regs.copy()
                _, oracle.pairs, _ = unordered_sum(
                    scratch,
                    self.lanes,
                    int(dut.VRF_REG_DATA.value) == 1,
                    aw_u,
                    dw_u,
                    insn.vl,
                    insn.vm,
                    insn.vd,
                    insn.vs2,
                    insn.vs1,
                    insn.rm,
                )
                self.pending_usums.append(oracle)
            flags = execute(
                self.model,
                insn.name,
                insn.sew,
                insn.vl,
                insn.vm,
                insn.vd,
                insn.vs2,
                insn.vs1,
                insn.scalar,
                scalar_form,
                insn.rm,
                insn.start,
            )
            self.expected.append((flags, insn))
            self.producers.append(
                Producer.from_result(
                    self.allocate, insn, self.model, mask_before, self.lanes
                )
            )
            self.allocate ^= 1
        self.prepared = insn if prepare and not reset and not accepted else None
        self.both += int(len(self.expected) == 2)
        self.broadcast_conflicts += int(
            not reset
            and int(dut.broadcast_pending_q.value)
            and int(dut.stream_we_q.value)
            and any(p.op.name == "mv_v_f" and p.writes for p in self.producers)
        )
        if not reset and int(dut.stream_launch.value):
            self.launches.append((self.cycle, int(dut.idx_q.value)))
            if int(dut.idx_q.value) == 0 and self.first_forward_cycle is not None:
                lag = self.cycle - self.first_forward_cycle
                self.return_to_launch.append(lag)
                assert lag == self.forward_delay, (self.cycle, lag, self.forward_delay)
                self.first_forward_cycle = None
        if (
            not reset
            and int(dut.forward_sources_q.value)
            and int(dut.operands_ready.value)
            and int(dut.u_forward.returning.value)
            and int(dut.operand_idx.value) < int(dut.limit_q.value)
        ):
            self.forwarded_returns += 1
            if self.measure_chain and int(dut.operand_idx.value) == 0:
                self.first_forward_cycle = self.cycle
                # A return in PRE must survive PRE2 and SNAP. In SNAP or
                # EXTRACT it feeds the next registered launch directly.
                self.forward_delay = 3 if int(dut.state.value) == 1 else 1
        addresses = int(dut.o_raddr.value)
        reads = sum(
            self.memory[(addresses >> (5 * k)) & 31] << (self.vlen * k)
            for k in range(4)
        )
        if self.observe:
            self.observations.append(
                dict(
                    accepted=int(accepted),
                    launch_owner=int(dut.context_q.value),
                    lanes=int(dut.lane_launch.value),
                    index=int(dut.idx_q.value),
                    operand=int(dut.stream_a_q.value),
                    returned=int(dut.stream_result.value),
                    return_owner=int(dut.head_context_q.value),
                    return_byte=int(dut.head_byte_q.value),
                    return_flags=int(dut.beat_flags.value),
                    return_lanes=int(dut.lane_returns.value),
                    lane_zero=int(dut.lane_results.value) & ((1 << 64) - 1),
                    lane_zero_flags=int(dut.lane_exceptions.value) & 31,
                    write_be=enable,
                    flag_pulse=int(dut.o_flags_valid.value),
                    flags=int(dut.o_flags.value),
                    fast=int(bool(int(dut.fast_accept.value))),
                    age=int(dut.prefetch_age_q.value),
                    hazard=int(dut.prefetch_write_hazard.value),
                    forward_mask=int(dut.forward_mask.value),
                    write=we,
                    write_addr=addr,
                    write_owner=int(dut.stream_context_q.value),
                    live=int(dut.u_contexts.valid_q.value),
                    retiring=int(dut.u_contexts.retiring.value),
                    head=int(dut.u_contexts.head_q.value),
                    sources=int(dut.forward_sources_q.value),
                    forward_owner=int(dut.forward_owner_q.value),
                    operands_ready=int(dut.operands_ready.value),
                    state=int(dut.state.value),
                )
            )
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        if accepted and not reset:
            assert int(dut.context_q.value) == self.producers[-1].owner
            # Admission starts a fresh read or extracts prefetched operands.
            # The previous instruction cannot leave a stream step enabled.
            capture = fast and bool(int(dut.stream_q.value))
            expected = (1 << self.lanes) - 1 if capture else 0
            assert int(dut.stream_nonstream_en_q.value) == expected, (insn, fast)
            assert int(dut.stream_in_stream_q.value) == 0
            assert int(dut.forward_sources_q.value) == sources, (insn, sources)
            if sources:
                assert int(dut.forward_owner_q.value) == owner_id
        if self.registered_hazard and not reset:
            if next_a_insn is not None:
                self.registered_head = next_a_insn
            elif accepted:
                self.registered_head = next_head
        if self.observe:
            self.observations[-1]["state_after"] = int(dut.state.value)
        # The physical RAM is reset-free. A sampled write survives even
        # when reset discards the owner's outstanding logical operations.
        if we:
            for byte in range(self.vlen // 8):
                if enable >> byte & 1:
                    mask = 255 << (8 * byte)
                    self.memory[addr] = (self.memory[addr] & ~mask) | (data & mask)
        dut.i_rdata.value = self.read_stage if self.registered else reads
        self.read_stage = reads
        if reset:
            self.visible = self.memory.copy()
            self.model.regs = self.memory.copy()
        elif int(dut.context_done.value):
            assert self.expected, "unowned completion"
            flags, owner = self.expected.popleft()
            finished = self.producers.popleft()
            assert not finished.writes, (owner, finished.writes)
            if owner.forwardable(self.vlen):
                bw = op_beat_width(owner.name, self.lanes)
                assert finished.launches == (owner.vl + bw - 1) // bw
            assert int(dut.context_done_id.value) == finished.owner
            assert int(dut.o_flags_valid.value) == bool(flags), f"{owner}: flag pulse"
            assert int(dut.o_flags.value) == flags, f"{owner}: flags"
            self.completed += 1
            self.completion_cycles.append(self.cycle)
        else:
            assert not int(dut.o_flags_valid.value), (
                "flags without instruction completion"
            )
        if not reset and int(dut.o_idle.value):
            assert not self.expected
            assert self.memory == self.model.regs, [
                r for r in range(32) if self.memory[r] != self.model.regs[r]
            ]
        self.cycle += 1
        return accepted

    async def send(
        self, insn: Instruction, next_head: Instruction | None = None
    ) -> None:
        """Keep one candidate stable until its register dependencies clear."""
        if self.registered_hazard and self.registered_head != insn:
            await self.tick(insn=None, prepare=False, issue=False, next_a_insn=insn)
        for _ in range(4000):
            if await self.tick(insn, next_head=next_head):
                return
        raise AssertionError(f"admission timeout: {insn}")

    async def send_queue(self, insns: Sequence[Instruction]) -> None:
        """Present a queued sequence, advancing via i_next_b on each acceptance."""
        for index, insn in enumerate(insns):
            nxt = insns[index + 1] if index + 1 < len(insns) else None
            await self.send(insn, next_head=nxt)

    async def drain(self) -> None:
        """Wait for every write and ordered flag publication."""
        self.registered_head = None
        for _ in range(4000):
            await self.tick()
            if int(self.dut.o_idle.value):
                return
        raise AssertionError("drain timeout")

    def fill(self, seed: int) -> None:
        """Supply special values, distinct tails and a sparse active mask."""
        rng = random.Random(seed)
        for r in range(32):
            self.memory[r] = sum(
                fp_value(rng, 16) << (16 * k) for k in range(self.vlen // 16)
            )
        self.memory[0] = int("a5" * (self.vlen // 8), 16)
        self.model.regs = self.memory.copy()


@cocotb.test()
async def half_add_then_widen(dut: Any) -> None:
    """Only the instruction that consumed the signaling NaN may raise invalid."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    for invalid_add in (False, True):
        await _check_adjacent_returns(dut, invalid_add=invalid_add)


async def _check_adjacent_returns(dut: Any, *, invalid_add: bool) -> None:
    """Move the signaling NaN between the two instructions with no timing change."""
    b = OverlapBench(dut)
    b.memory[8] = 0x7C01 if invalid_add else 0x3C00
    b.memory[16] = 0x4000
    b.memory[10] = 0x3C00 if invalid_add else 0x7C01
    add_result, add_flags = (0x7E00, 0x10) if invalid_add else (0x4200, 0)
    wide_result, wide_flags = (0x3F800000, 0) if invalid_add else (0x7FC00000, 0x10)
    await b.tick(reset=True)
    await b.tick(reset=True)
    b.observe = True
    await b.send_queue(
        [
            Instruction("add", sew=16, vl=1, vd=24, vs2=8, vs1=16),
            Instruction("cvt12", sew=16, vl=1, vd=26, vs2=10),
        ]
    )
    await b.drain()
    await b.tick()
    # Label the first acceptance 2, independent of queue setup. Observations
    # sample pins before each rising edge, including the registered flag pulse.
    first = next(i for i, row in enumerate(b.observations) if row["accepted"])
    rows = list(enumerate(b.observations[first:], start=2))
    assert [t for t, r in rows if r["accepted"]] == [2, 7]
    # A launch at 11 would collide with the add at 15.
    assert [(t, r["lanes"]) for t, r in rows if r["lanes"]] == [(6, 1), (12, 1)]
    assert [
        (t, r["return_lanes"], r["lane_zero"], r["lane_zero_flags"])
        for t, r in rows
        if r["return_lanes"]
    ] == [(15, 1, add_result, add_flags), (16, 1, wide_result, wide_flags)]
    assert [(t, r["write_addr"], r["write_be"]) for t, r in rows if r["write"]] == [
        (16, 24, 0x03),
        (17, 26, 0x0F),
    ]
    assert b.memory[24] == add_result and b.memory[26] == wide_result
    invalid_clock = 17 if invalid_add else 18
    assert [(t, r["flags"]) for t, r in rows if r["flag_pulse"]] == [
        (invalid_clock, 0x10)
    ]


@cocotb.test()
async def read_ahead_after_order_stall(dut: Any) -> None:
    """One late add can cost one refill, even across eight younger rows."""
    if (
        len(dut.o_wdata) != 256
        or int(dut.LANES.value) != 4
        or not int(dut.VRF_REG_DATA.value)
        or not int(dut.FP_ROLLING.value)
    ):
        return
    assert int(dut.Rolling.value), "expected FP read-ahead after an order stall"
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    b.fill(781)
    for sew in (32, 64):
        for name in ("min", "max", "sgnj", "sgnjn", "sgnjx", "class"):
            first = len(b.launches)
            await b.send_queue(
                [
                    Instruction("add", sew=64, vl=4, vd=4, vs2=6, vs1=7),
                    Instruction(name, sew=sew, vl=2048 // sew),
                ]
            )
            await b.drain()
            # Count from the older add, so delaying the younger instruction
            # or its first row cannot shift the origin of the check. Two
            # FP32 beats occupy a row. FP64 takes a single beat and needs
            # four more clocks to refill after that first row.
            add, *younger = b.launches[first:]
            assert add[1] == 0
            offsets = [6, *range(11, 18)] if sew == 64 else list(range(6, 22))
            assert [(t - add[0], idx) for t, idx in younger] == [
                (offset, 4 * beat) for beat, offset in enumerate(offsets)
            ], (name, sew, add, younger)


@cocotb.test()
async def overlapping_instructions(dut: Any) -> None:
    """Check mixed returns, masks, all dependencies, broadcasts, and reset."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    b.fill(9137)
    n = b.vlen // 16
    # Long half arithmetic leaves a drain window for a disjoint broadcast.
    # Its exceptional values must not contribute to the broadcast's flags.
    for rm in range(5):
        await b.send(Instruction("macc", sew=16, vl=n, rm=rm, vm=0, start=1))
        await b.send(Instruction("mv_v_f", vd=4, vl=b.vlen // 32, vs2=0, rm=rm))
        await b.send(Instruction("cvt12", sew=16, vl=n, vd=20, vs2=12, rm=rm))
        await b.drain()
    assert b.overlapped >= 5 and b.both > 0

    # Place a multi-register broadcast across arithmetic writeback. It must
    # hold each formatted payload until the packed arithmetic port releases.
    for delay in range(32):
        await b.send(Instruction("macc", sew=16, vl=2))
        for _ in range(delay):
            await b.tick()
        await b.send(Instruction("mv_v_f", vd=4, vl=3 * b.vlen // 32, vs2=0))
        await b.drain()
    assert b.broadcast_conflicts > 0

    # Check RAW, WAW, WAR, masked v0 and a second widened destination register.
    # With the sum unit, a source or the mask is free once its reader has issued
    # its last beat; the reader's results show that it had the old values.
    for hazard in ("raw", "waw", "war", "mask", "wide"):
        old = Instruction("wmacc" if hazard == "wide" else "macc", sew=16, vl=n, vm=0)
        new = Instruction(
            "add", vd=4, vs2=16 if hazard == "raw" else 2, vs1=6, vl=2, sew=32
        )
        if hazard in {"waw", "war", "mask", "wide"}:
            new = Instruction(
                "mv_v_f", vd={"waw": 16, "war": 8, "mask": 0, "wide": 17}[hazard], vs2=0
            )
        await b.send(old, next_head=new)
        stalled = 0
        for _ in range(1000):
            older_live = bool(b.expected)
            before = b.completed
            if await b.tick(new):
                read_only = b.sum_unit and hazard in {"war", "mask"}
                assert not older_live or b.completed > before or read_only, (
                    f"{hazard} admitted before older completion"
                )
                break
            stalled += int(older_live)
        else:
            raise AssertionError(hazard)
        assert stalled > 0
        await b.drain()

    # Consecutive independent broadcasts admit at the final format edge.
    bcast_a = Instruction("mv_v_f", vd=4, vs2=0)
    bcast_b = Instruction("mv_v_f", vd=6, vs2=0)
    await b.send(bcast_a, next_head=bcast_b)
    first = b.accepted_cycles[-1]
    await b.send(bcast_b)
    assert b.accepted_cycles[-1] - first == 3 + b.registered
    await b.drain()

    rng = random.Random(6201 + b.vlen)
    families = ["macc", "wmacc", "min", "cvt12", "cvt20", "add", "mv_v_f"]
    broadcasts = 0
    for index in range(240):
        name = rng.choice(families)
        broadcasts += name == "mv_v_f"
        sew = 16 if name in {"wmacc", "cvt12"} else 32
        aw, dw, _, _ = geometry(name, sew)
        bank = index % 2
        vl = rng.choice((0, 1, b.vlen // max(aw, dw), 2 * b.vlen // max(aw, dw)))
        start = rng.choice((0, 0, 1, vl))
        await b.send(
            Instruction(
                name,
                sew=sew,
                vl=vl,
                vd=16 + 4 * bank,
                vs2=0 if name == "mv_v_f" else 8 + 4 * bank,
                vs1=24 + 4 * bank,
                vm=1 if name == "mv_v_f" else rng.randrange(2),
                start=start,
                rm=rng.randrange(5),
            )
        )
    await b.drain()

    assert broadcasts > 0

    # FP32/FP64 sums use the dedicated ordered adder. Without their own unit
    # they are exclusive: a sum admits only after independent older FP work
    # completes, and younger independent work waits for the sum. With the unit
    # both run beside the sum. SoftFloat checks the rounding of every addition.
    sums = 0
    for name, sew in (
        ("redosum", 32),
        ("redusum", 64),
        ("wredosum", 16),
        ("wredusum", 32),
    ):
        for rm in range(5):
            vl = rm * b.vlen // sew + 3
            await b.send(
                Instruction("macc", sew=sew, vl=b.vlen // sew, vd=16, vs2=17, vs1=18)
            )
            await b.send(
                Instruction(name, sew=sew, vl=vl, vd=5, vs2=8, vs1=3, vm=rm % 2, rm=rm)
            )
            assert [i.name for _, i in b.expected] == (
                ["macc", name] if b.sum_unit else [name]
            ), f"{name}: admission beside older FP work"
            await b.send(
                Instruction("add", vl=b.vlen // 32, vd=28, vs2=29, vs1=30, rm=rm)
            )
            assert [i.name for _, i in b.expected] == (
                [name, "add"] if b.sum_unit else ["add"]
            ), f"{name}: younger work beside the sum"
            sums += 1
        await b.drain()
    assert sums == 20

    # Clear two live instruction owners, their return metadata and pending writes.
    await b.send_queue(
        [
            Instruction("wmacc", sew=16, vl=n),
            Instruction("mv_v_f", vd=4, vl=2 * b.vlen // 32, vs2=0),
        ]
    )
    assert len(b.expected) == 2
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    await b.send(Instruction("mv_v_f", vd=6, vs2=0))
    await b.drain()
    assert b.completed > 250
    dut._log.info(
        "Overlap executor: %d completions, %d overlapping admissions, %d two-owner cycles, %d broadcast write conflicts",
        b.completed,
        b.overlapped,
        b.both,
        b.broadcast_conflicts,
    )


def random_sum_mix(rng: random.Random, vlen: int) -> Instruction:
    """One instruction over a few registers, so that neighbours often conflict."""
    name = rng.choice(
        (
            *("redosum", "redusum") * 4,
            *("wredosum", "wredusum", "macc", "add", "mul", "mv_v_f") * 2,
            *("wmacc", "min", "redmin", "cvt12"),
        )
    )
    if name in {"wredosum", "wredusum", "wmacc"}:
        sew = rng.choice((16, 32))
    elif name == "cvt12":
        sew = 16
    else:
        # Same-width FP16 sums still require exclusive issue.
        sew = rng.choice((32, 64, 32, 64, 16))
    aw, dw, _, red = geometry(name, sew)
    n = vlen // max(aw, dw)
    vl = rng.choice((0, 1, 2, 3, n, n, rng.randrange(2 * n + 1), 2 * n))
    # A widening instruction may not write into its own sources.
    vd, vs2, vs1 = rng.sample((8, 12, 16, 20), 3)
    if red:
        vd, vs1 = rng.choice(((5, 5), (5, 6), (6, 5), (vd, 5), (5, vs1)))
    elif dw == aw and rng.randrange(3) == 0:
        vd = vs2
    return Instruction(
        name,
        sew=sew,
        vl=vl,
        vd=vd,
        vs2=0 if name == "mv_v_f" else vs2,
        vs1=vs1,
        vm=1 if name == "mv_v_f" else int(rng.randrange(4) > 0),
        rm=rng.randrange(5),
        scalar=fp_value(rng, sew) | (((1 << 64) - 1) & ~((1 << sew) - 1)),
    )


@cocotb.test()
async def detached_sums(dut: Any) -> None:
    """Check sums beside other work: hazards, forwarding, shared ports and reset."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    if not b.sum_unit:
        dut._log.info("This build has no sum unit")
        return
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    b.fill(5179)

    # Nothing may read or replace a sum's result before its write. A source or
    # the mask is free once the sum has its elements, while it is still adding.
    for name, sew in (("redosum", 32), ("redusum", 64), ("wredosum", 16)):
        vl = 2 * b.vlen // sew
        old = Instruction(name, sew=sew, vl=vl, vd=5, vs2=8, vs1=3, vm=0)
        for hazard, new in (
            ("raw", Instruction("add", vd=16, vs2=5, vs1=20)),
            ("waw", Instruction("mv_v_f", vd=5, vs2=0)),
            ("seed", Instruction(name, sew=sew, vl=3, vd=6, vs2=12, vs1=5)),
            ("war", Instruction("mv_v_f", vd=9, vs2=0)),
            ("war", Instruction("mv_v_f", vd=3, vs2=0)),
            ("mask", Instruction("mv_v_f", vd=0, vs2=0)),
        ):
            await b.send(old, next_head=new)
            before = b.completed
            await b.send(new)
            beside = b.completed == before
            assert beside == (hazard in {"war", "mask"}), (name, sew, hazard)
            await b.drain()

    # A one-register sum takes its elements, its seed or both from the rounded
    # beats of a prepared producer. The producer may be longer than the sum.
    taken = b.forwarded_admissions
    for sew in (32, 64):
        n = b.vlen // sew
        for name in ("redosum", "redusum"):
            for rm in range(5):
                for vl in range(1, n + 1):
                    for vs2, vs1 in ((2, 3), (4, 2), (2, 2)):
                        await b.send_queue(
                            [
                                Instruction(
                                    "mul", sew=sew, vl=n, vd=2, vs2=8, vs1=12, rm=rm
                                ),
                                Instruction(
                                    name, sew=sew, vl=vl, vd=5, vs2=vs2, vs1=vs1, rm=rm
                                ),
                            ]
                        )
                await b.drain()
            # Consecutive sums, each seeded by the one before it.
            await b.send_queue(
                [
                    Instruction(name, sew=sew, vl=n, vd=5, vs2=8 + k, vs1=5)
                    for k in range(4)
                ]
            )
            await b.drain()
    assert b.forwarded_admissions - taken > 100

    # Move a sum's last addition across the returns of a stream and across the
    # register writes of a broadcast. Both use its write and flag ports first.
    waited = {"stream": 0, "broadcast": 0}
    for younger in (
        Instruction("macc", sew=16, vl=b.vlen // 8, vd=16),
        Instruction("mv_v_f", vl=b.vlen // 8, vd=16, vs2=0),
    ):
        kind = "broadcast" if younger.name == "mv_v_f" else "stream"
        for name, vl in product(("redosum", "redusum"), range(1, 17)):
            await b.send(
                Instruction(name, vl=vl, vd=5, vs2=8, vs1=5, rm=vl % 5),
                next_head=younger,
            )
            await b.send(younger)
            for _ in range(200):
                waited[kind] += int(dut.sum_done.value) and not int(dut.sum_take.value)
                if int(dut.o_idle.value):
                    break
                await b.tick()
            await b.drain()
    assert min(waited.values()) > 0, waited
    assert b.sums_passed > 0

    # Random mixes with frequent conflicts.
    rng = random.Random(8811 + b.vlen)
    overlapped = b.overlapped
    for _ in range(60):
        b.fill(rng.randrange(1 << 30))
        await b.send_queue([random_sum_mix(rng, b.vlen) for _ in range(12)])
        await b.drain()
    assert b.overlapped - overlapped > 100

    # Reset at every point of a multiply, its sum and a younger addition.
    for name, sew in (("redosum", 32), ("redusum", 64), ("wredusum", 32)):
        n = b.vlen // sew
        chain = [
            Instruction("mul", sew=sew, vl=n, vd=2, vs2=8, vs1=12),
            Instruction(name, sew=sew, vl=n, vd=5, vs2=2, vs1=3),
            Instruction("add", sew=sew, vl=n, vd=16, vs2=8, vs1=12),
        ]
        for delay in range(64):
            queue = list(chain)
            if b.registered_hazard:
                await b.tick(prepare=False, issue=False, next_a_insn=queue[0])
            for _ in range(delay):
                head = queue[0] if queue else None
                nxt = queue[1] if len(queue) > 1 else None
                if await b.tick(head, next_head=nxt):
                    queue.pop(0)
            await b.tick(reset=True)
            await b.tick(reset=True)
            for _ in range(24):
                await b.tick()
                assert int(dut.o_idle.value)
            await b.send(Instruction(name, sew=sew, vl=n, vd=6, vs2=8, vs1=3))
            await b.drain()

    # A reset of one clock in the longest FP32 sum, with another right behind
    # it. No addition of the first may follow into the second.
    n = b.vlen // 4
    for name in ("redosum", "redusum"):
        for delay in range(4, n + 40, 5):
            queue = [Instruction(name, vl=n, vd=5, vs2=8, vs1=3)]
            for _ in range(delay):
                if await b.tick(queue[0] if queue else None):
                    queue.pop(0)
            assert not queue
            await b.tick(reset=True)
            await b.send(Instruction(name, vl=n, vd=6, vs2=16, vs1=4))
            await b.drain()
    dut._log.info(
        "Detached sums: %d completions, %d overlapping admissions, %d writes past "
        "a sum, waits for the ports %s",
        b.completed,
        b.overlapped,
        b.sums_passed,
        waited,
    )


@cocotb.test()
async def switch_sum_order_while_busy(dut: Any) -> None:
    """Queue the other FP64 evaluation order, then overwrite its mask."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    if not b.sum_unit:
        return
    await b.tick(reset=True)
    await b.tick(reset=True)
    n = 8 * b.vlen // 64
    ordered = Instruction("wredosum", 32, 2 * n - 1, 4, 8, 2, vm=0, rm=3)
    unordered = Instruction("redusum", 64, n - 1, 5, 16, 3, vm=0)
    clear = Instruction(
        "mv_v_f", vl=b.vlen // 32, vd=0, vs2=0, scalar=0xFFFFFFFF00000000
    )
    for first, second in ((ordered, unordered), (unordered, ordered)):
        b.fill(317)
        # Both m8 inputs have a partial final beat. The widening fold
        # rounds upward from one and raises NX. The tree raises NV on
        # its last live element. Mask holes must contribute neither.
        mask = sum(1 << i for i in range(2 * n) if i % 4 != 1)
        b.model.regs[0] = mask
        b.model.set_elem(2, 0, 64, 0x3FF0000000000000)
        b.model.set_elem(3, 0, 64, 0)
        for i in range(2 * n):
            b.model.set_elem(8, i, 32, 1 if mask >> i & 1 else 0x7F800001)
        for i in range(n):
            b.model.set_elem(16, i, 64, 0x3FF0000000000000)
        b.model.set_elem(16, n - 2, 64, 0x7FF0000000000001)
        b.memory[:] = b.model.regs
        before = b.completed
        await b.send(first, next_head=second)
        await b.send(second, next_head=clear)
        assert b.completed == before and not int(dut.sum_free.value)
        # The second descriptor is already live while the adder still
        # belongs to the first. Only the first may select its return age.
        assert int(dut.sum_new_q.value) and not int(dut.operands_ready.value)
        await b.send(clear)
        assert b.completed == before + 1
        await b.drain()
        assert b.completed == before + 3
        assert b.memory[0] == 0
        increments = (mask & ((1 << ordered.vl) - 1)).bit_count()
        assert b.model.elem(4, 0, 64) == 0x3FF0000000000000 + increments
        assert b.model.elem(5, 0, 64) == 0x7FF8000000000000


@cocotb.test()
async def reset_half_sum_queue(dut: Any) -> None:
    """Cancel a queued LMUL=8 reduction, then reuse its destination and sources."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    if not b.sum_unit:
        dut._log.info("This build has no sum unit")
        return
    await b.tick(reset=True)
    await b.tick(reset=True)
    unit = dut.g_sum.u_sum
    vl = 8 * b.vlen // 16
    # The smaller profiles can only send 32 beats in one instruction.
    # The adder has already consumed part of the group by the last beat.
    fills = vl // b.lanes > 32
    for widen in (False, True):
        b.fill(1953)
        b.model.regs[0] = 1 << (vl - 2)
        b.model.regs[3] = 0x3C00 if widen else 0x3F800000
        for i in range(vl):
            b.model.set_elem(8, i, 16, 0x7C01)
        # The replay adds a half-ulp to one. All other inputs are signaling
        # NaNs, including the element in the tail of the replay.
        b.model.set_elem(8, vl - 2, 16, 0x1000 if widen else 1)
        b.memory[:] = b.model.regs
        before = b.memory.copy()
        old = "wredosum" if widen else "redosum"
        await b.send(Instruction(old, sew=16, vl=vl, vd=5, vs2=8, vs1=3, rm=2))
        for _ in range(512):
            if int(dut.sum_issue_q.value):
                blocked = not int(dut.sum_ready.value)
                if blocked or int(unit.i_last.value):
                    assert blocked == fills, (b.vlen, b.lanes, old)
                    count = int(unit.count_q.value)
                    assert count == 32 if fills else 0 < count < 32
                    break
            await b.tick()
        else:
            raise AssertionError(f"{old} never reached the reset point")
        assert int(unit.flags_q.value) & 0x10
        await b.tick(reset=True)
        assert int(dut.sum_free.value) and not int(dut.o_flags_valid.value)
        assert b.memory == before
        new = "redusum" if widen else "wredusum"
        await b.send(
            Instruction(new, sew=16, vl=vl - 1, vd=5, vs2=8, vs1=3, vm=0, rm=4)
        )
        await b.drain()
        assert b.model.elem(5, 0, 16 if widen else 32) == (
            0x3C01 if widen else 0x3F800001
        )
        dut._log.info(
            "%s reset with %d queued beats, %s replay passed", old, count, new
        )
    assert b.completed == 2


@cocotb.test()
async def dependent_rounded_beats(dut: Any) -> None:
    """Check dependent rounded operands, precise flags, owner reuse and fallback."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    rng = random.Random(7461 + b.vlen)
    gaps: dict[int, list[int]] = {32: [], 64: []}
    isolated: dict[int, int] = {}
    for sew in (32, 64):
        n = b.vlen // sew
        for rm in range(5):
            for length in sorted({1, max(1, n // 2), n}):
                for r in range(32):
                    b.memory[r] = sum(fp_value(rng, sew) << (sew * k) for k in range(n))
                b.model.regs = b.memory.copy()
                start = len(b.launches)
                start_returns = len(b.return_to_launch)
                b.measure_chain = True
                families = (
                    "macc",
                    "add",
                    "madd",
                    "sub",
                    "nmacc",
                    "mul",
                    "rsub",
                    "nmadd",
                    "msub",
                    "nmsub",
                    "msac",
                    "nmsac",
                )
                chain = [
                    Instruction(
                        families[link % len(families)],
                        sew=sew,
                        vl=length,
                        vd=16,
                        vs2=16 if link % 3 == 0 else 8,
                        vs1=16 if link % 3 == 1 else 24,
                        rm=rm,
                        scalar_form=link >= len(families),
                        scalar=fp_value(rng, sew)
                        | (((1 << 32) - 1) << 32 if sew == 32 else 0),
                    )
                    for link in range(24)
                ]
                await b.send_queue(chain)
                await b.drain()
                b.measure_chain = False
                firsts = [cycle for cycle, idx in b.launches[start:] if idx == 0]
                assert len(firsts) == 24
                intervals = [right - left for left, right in zip(firsts, firsts[1:])]
                gaps[sew].extend(intervals)
                # Native arithmetic returns at +9. The second instruction
                # can use a prepared read and launch one clock later. For
                # subsequent instructions, a write from the previous owner
                # of v16 invalidates the read. With eight beats there are
                # too few clocks to prepare it again before admission.
                # PRE, PRE2 and SNAP put launch at admission +4.
                beats = (length + b.lanes - 1) // b.lanes
                lane = 7 + 2
                ready_gap = lane + 1
                following = max(ready_gap, beats + 4)
                expected = [ready_gap] + [following] * (len(chain) - 2)
                assert intervals == expected, (sew, length, rm, intervals)
                assert b.return_to_launch[start_returns:] == [
                    gap - lane for gap in expected
                ]
        await b.send(Instruction("macc", sew=sew, vl=n))
        admitted = b.accepted_cycles[-1]
        await b.drain()
        isolated[sew] = b.completion_cycles[-1] - admitted
        assert isolated[sew] <= 18 + (n + b.lanes - 1) // b.lanes

        if sew == 32:
            # Malformed scalar boxes become quiet NaNs before arithmetic,
            # including a lower word that would otherwise signal invalid.
            for scalar in (0x3F800000, 0x7F800001):
                for r in (8, 16, 24):
                    b.memory[r] = sum(0x3F800000 << (32 * k) for k in range(n))
                b.model.regs = b.memory.copy()
                first = len(b.launches)
                await b.send_queue(
                    [
                        Instruction("macc", sew=sew, vl=n),
                        Instruction(
                            "macc", sew=sew, vl=n, scalar_form=True, scalar=scalar
                        ),
                    ]
                )
                assert len(b.expected) == 2
                assert b.expected[-1][0] == 0
                await b.drain()
                launches = [cycle for cycle, idx in b.launches[first:] if idx == 0]
                assert len(launches) == 2 and launches[1] - launches[0] == 10

        # A short producer cannot supply untouched tail elements to a longer
        # consumer. Masked and restarted consumers also retain the interlock.
        for old_length, vm, restart in ((1, 1, 0), (n, 0, 0), (n, 1, 1)):
            await b.send(Instruction("add", sew=sew, vl=old_length, vd=16))
            await b.send(
                Instruction("macc", sew=sew, vl=n, vd=16, vm=vm, start=restart)
            )
            assert len(b.expected) == 1, "unsupported forwarding geometry admitted"
            await b.drain()
        for vm, restart in ((0, 0), (1, 1)):
            await b.send(Instruction("add", sew=sew, vl=n, vd=16, vm=vm, start=restart))
            await b.send(Instruction("macc", sew=sew, vl=n, vd=16))
            assert len(b.expected) == 1, "incomplete producer forwarded"
            await b.drain()
        other_sew = 96 - sew
        await b.send(Instruction("add", sew=sew, vl=n, vd=16))
        await b.send(Instruction("macc", sew=other_sew, vl=b.vlen // other_sew, vd=16))
        assert len(b.expected) == 1, "different element widths forwarded"
        await b.drain()

        # A descriptor can change without changing its instruction bits. The
        # previously prepared length and width must not qualify its successor.
        for changed in (
            Instruction("macc", sew=sew, vl=n, vd=16),
            Instruction("macc", sew=other_sew, vl=1, vd=16),
            Instruction("macc", sew=sew, vl=1, vd=16, start=1),
        ):
            prepared = Instruction("macc", sew=sew, vl=1, vd=16)
            await b.send(prepared, next_head=prepared)
            for _ in range(6):
                await b.tick(prepared, issue=False)
            if b.registered_hazard:
                await b.tick(insn=None, prepare=False, issue=False, next_a_insn=changed)
            await b.send(changed)
            assert len(b.expected) == 1, "stale prepared geometry forwarded"
            await b.drain()

        # Reuse both tags repeatedly, including a destination that was an older
        # source. The older snapshot must survive those younger writes.
        await b.send_queue(
            [
                Instruction(
                    "macc",
                    sew=sew,
                    vl=n,
                    vd=8 if link & 1 else 16,
                    vs2=16 if link & 1 else 8,
                    vs1=24,
                    rm=link % 5,
                )
                for link in range(30)
            ]
        )
        await b.drain()
        # Replacing a prefetched queue candidate must restart its read. A
        # withdrawn preparation qualification likewise prevents using reads
        # from before an external register writer finished.
        for withdraw in (False, True):
            old = Instruction("macc", sew=sew, vl=n, vd=16, vs2=12)
            prepared = Instruction("macc", sew=sew, vl=n, vd=16, vs2=12)
            changed = Instruction("macc", sew=sew, vl=n, vd=16, vs2=8)
            await b.send(old, next_head=prepared)
            for _ in range(6):
                await b.tick(prepared, issue=False)
            if withdraw:
                await b.tick(
                    changed,
                    prepare=False,
                    issue=False,
                    next_a_insn=changed if b.registered_hazard else None,
                )
                b.memory[8] = sum(fp_value(rng, sew) << (sew * k) for k in range(n))
                b.model.regs[8] = b.memory[8]
            elif b.registered_hazard:
                await b.tick(insn=None, prepare=False, issue=False, next_a_insn=changed)
            await b.send(changed)
            await b.drain()
        for delay in range(12):
            await b.send_queue(
                [
                    Instruction("macc", sew=sew, vl=n, vd=16),
                    Instruction("macc", sew=sew, vl=n, vd=16),
                ]
            )
            for _ in range(delay):
                await b.tick()
            await b.tick(reset=True)
            await b.tick(reset=True)
            await b.tick()
            await b.send(Instruction("add", sew=sew, vl=n, vd=16))
            await b.drain()
    assert b.forwarded_admissions > 100
    assert b.forwarded_returns > 0
    assert 1 in b.return_to_launch
    assert b.return_to_launch.count(3) == (
        5 * (24 - 2) if b.vlen // 32 == 8 * b.lanes else 0
    )
    dut._log.info(
        "Dependent FP: %d completions, %d forwarded admissions, %d immediate returns; "
        "isolated %s; first-beat gaps %s; return-to-launch counts %s",
        b.completed,
        b.forwarded_admissions,
        b.forwarded_returns,
        isolated,
        {sew: (min(values), max(values)) for sew, values in gaps.items()},
        dict(Counter(b.return_to_launch)),
    )


@cocotb.test()
async def multi_producer_operands(dut: Any) -> None:
    """Check preserved producer tails and mixed VRF/forwarded source operands."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    for sew in (32, 64):
        n = b.vlen // sew

        def fill() -> None:
            for reg in range(32):
                b.memory[reg] = sum(
                    int.from_bytes(
                        struct.pack(
                            "<f" if sew == 32 else "<d", float(1 + reg + 3 * k)
                        ),
                        "little",
                    )
                    << (sew * k)
                    for k in range(n)
                )
            b.model.regs = b.memory.copy()

        # A shorter second writer leaves the first writer's upper elements.
        # The consumer exceeds the second writer's length, so it must read
        # that combined register image after both writers have drained.
        fill()
        short = min(2, n // 2)
        length = min(4, n)
        first_w = Instruction("add", sew=sew, vl=n, vd=16, vs2=8)
        second_w = Instruction("add", sew=sew, vl=short, vd=16, vs2=12)
        consumer_a = Instruction("add", sew=sew, vl=length, vd=20, vs2=16, vs1=28)
        await b.send(first_w, next_head=second_w)
        first_result = b.model.regs[16]
        await b.send(second_w, next_head=consumer_a)
        assert len(b.expected) == 2
        second_owner = b.producers[-1].owner
        low = (1 << (short * sew)) - 1
        assert b.model.regs[16] & ~low == first_result & ~low
        assert b.model.regs[16] & low != first_result & low
        b.observations.clear()
        b.observe = True
        await b.send(consumer_a)
        admission = b.observations[-1]
        assert admission["forward_mask"] == 0 and admission["state_after"] == 1
        assert not admission["live"] >> second_owner & 1 or (
            admission["retiring"] and admission["head"] == second_owner
        )
        assert any(
            row["hazard"]
            and row["write"]
            and row["write_addr"] == 16
            and row["write_owner"] == second_owner
            for row in b.observations
        ), "short writer never invalidated the prepared read"
        assert len(b.expected) == 1
        await b.drain()
        b.observe = False

        # The older destination must cross the VRF read registers while the
        # younger destination comes from its retained rounded beats.
        # Retain the extra 512-bit FP32 case with one fewer beat.
        # Only an eight-beat producer still launches on the cycle
        # when the older producer writes its final beat.
        for length in (n, n - b.lanes) if n == 16 else (n,):
            fill()
            prod_a = Instruction("add", sew=sew, vl=n, vd=8, vs2=4)
            prod_b = Instruction("add", sew=sew, vl=length, vd=16, vs2=12)
            consumer_b = Instruction("add", sew=sew, vl=length, vd=20, vs2=8, vs1=16)
            await b.send(prod_a, next_head=prod_b)
            await b.send(prod_b, next_head=consumer_b)
            assert len(b.expected) == 2
            second_owner = b.producers[-1].owner
            b.observations.clear()
            b.observe = True
            await b.send(consumer_b)
            admission = b.observations[-1]
            # The second producer can start two clocks after admission.
            # The first writes its last beat nine clocks after that
            # admission (native lane return plus registered write).
            if length == 8 * b.lanes:
                release = b.observations[-2]
                assert (
                    release["lanes"] == (1 << b.lanes) - 1
                    and release["index"] == length - b.lanes
                )
                assert not release["accepted"]
                assert admission["live"] == 1 << second_owner
                assert not admission["retiring"]
                # A registered query at age zero only latches the address.
                # Its first read sees the new value on the next clock.
                assert admission["age"] == int(
                    b.registered_hazard and not release["age"]
                )
            else:
                release = admission
            assert release["live"] == 3 and release["retiring"]
            assert release["write"] and release["write_addr"] == 8
            assert release["write_owner"] == 1 - second_owner
            assert release["hazard"] == (not b.registered_hazard or release["age"] != 0)
            assert admission["forward_mask"] == 1 << 16
            assert not admission["fast"] and admission["state_after"] == 1, (
                "older source bypassed its VRF refresh"
            )
            assert int(dut.forward_sources_q.value) == 2
            await b.drain()
            assert any(
                row["state"] in (8, 15)
                and row["sources"] == 2
                and row["forward_owner"] == second_owner
                and row["operands_ready"]
                for row in b.observations
            ), "younger producer did not supply the second source"
            b.observe = False
    assert b.completed == 12 + 3 * int(b.vlen == 512)
    dut._log.info("Multi-producer FP: directed cases matched at FP32 and FP64")


@cocotb.test()
async def registered_hazard_admissions(dut: Any) -> None:
    """Exercise fast and forwarded admissions through the i_next_a/i_next_b contract."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    rng = random.Random(8421 + b.vlen)
    for sew in (32, 64):
        n = b.vlen // sew
        for reg in range(32):
            b.memory[reg] = sum(fp_value(rng, sew) << (sew * k) for k in range(n))
        b.model.regs = b.memory.copy()

        # 1. Queued dependent chain via i_next_b: hits fast + forwarded admissions.
        dep_chain = [
            Instruction(
                "macc" if i % 2 == 0 else "add",
                sew=sew,
                vl=n,
                vd=16,
                vs2=16 if i % 2 == 0 else 8,
                vs1=24 if i % 2 == 0 else 16,
                rm=i % 5,
            )
            for i in range(8)
        ]
        await b.send_queue(dep_chain)
        await b.drain()

        # 2. Empty-queue push via i_next_a into a draining producer: hits fast + forwarded.
        prod = Instruction("macc", sew=sew, vl=n, vd=16, vs2=8, vs1=24)
        cons = Instruction("add", sew=sew, vl=n, vd=20, vs2=16, vs1=12)
        await b.send(prod)
        await b.send(cons)
        assert len(b.expected) == 2
        await b.drain()

        # 3. Queued independent streaming overlap via i_next_b: back-to-back
        # forwardable FP32/FP64 producers with disjoint registers let each
        # following instruction reach prefetch_age_q == 3 and take a fast
        # non-forwarded admission as soon as the pipeline can accept it.
        indep = [
            Instruction("macc", sew=sew, vl=n, vd=4, vs2=8, vs1=12),
            Instruction("add", sew=sew, vl=n, vd=16, vs2=20, vs1=24),
            Instruction("mul", sew=sew, vl=n, vd=6, vs2=10, vs1=14),
            Instruction("sub", sew=sew, vl=n, vd=18, vs2=22, vs1=26),
        ]
        await b.send_queue(indep)
        await b.drain()

        # 4. Temporary external i_prepare withdrawal without changing queued head.
        first_op = Instruction("macc", sew=sew, vl=n, vd=16, vs2=8, vs1=24)
        held_op = Instruction("add", sew=sew, vl=n, vd=16, vs2=16, vs1=12)
        await b.send(first_op, next_head=held_op)
        await b.tick(held_op, prepare=False, issue=False)
        await b.tick(held_op, prepare=False, issue=False)
        await b.send(held_op)
        await b.drain()

    assert b.fast_admissions > 0, "expected fast admissions"
    assert b.forwarded_admissions > 0, "expected forwarded admissions"
    assert b.fast_and_forwarded > 0, "expected combined fast+forwarded admissions"
    assert b.fast_non_forwarded > 0, "expected non-forwarded fast admissions"
    if b.registered_hazard:
        assert b.next_a_edges > 0, "expected i_next_a updates"
        assert b.next_b_edges > 0, "expected i_next_b updates"
    dut._log.info(
        "Registered-hazard admissions (REGISTERED_HAZARD=%d): %d completions, "
        "%d fast (%d forwarded, %d non-forwarded), %d forwarded total, "
        "%d i_next_a edges, %d i_next_b edges",
        b.registered_hazard,
        b.completed,
        b.fast_admissions,
        b.fast_and_forwarded,
        b.fast_non_forwarded,
        b.forwarded_admissions,
        b.next_a_edges,
        b.next_b_edges,
    )


@dataclass(frozen=True)
class FlagCase:
    """A single exceptional element in a pair of otherwise exact instructions."""

    width: int
    role: str
    flags: int
    last: bool
    rm: int
    action: str

    def prepare(self, b: OverlapBench) -> tuple[Instruction, Instruction]:
        """Build fresh sources at each EEW, with one exceptional first or last lane."""
        wide = Format(self.width)
        narrow = Format(self.width // 2)
        vl = b.vlen // self.width
        target = vl - 1 if self.last else 0
        masked = self.action == "masked"
        b.model = Model(b.vlen)
        b.model.regs[0] = ((1 << vl) - 1) ^ (1 << target)

        def fill(reg: int, fmt: Format, value: int, special: int) -> None:
            for i in range(vl):
                raw = special if i == target else value
                assert 0 <= raw < 1 << fmt.width
                b.model.set_elem(reg, i, fmt.width, raw)

        one = wide.one
        # The exact FMAs give 0*inf+1, 1.5 least subnormals (a tie
        # discriminating fused from separately rounded RNE), or 2*max.
        a, factor, addend = {
            0x10: (0, wide.inf, one),
            0x03: (1, one - wide.n, 1),
            0x05: (wide.maximum, one + wide.n, 0),
        }[self.flags]
        fill(12, wide, one, one)
        fill(20, wide, 0, 0)
        if self.role in ("producer", "consumer"):
            older = self.role == "producer"
            fill(8, wide, one, a)
            fill(24, wide, one, factor if older else one)
            fill(16, wide, one, addend if older else wide.sign | one)
            if not older:
                fill(12, wide, one, factor)
                fill(20, wide, one, addend)
            first = Instruction(
                "macc" if older else "mul",
                sew=self.width,
                vl=vl,
                rm=self.rm,
                vm=int(not (masked and older)),
            )
            second = Instruction(
                "mul" if older else "macc",
                sew=self.width,
                vl=vl,
                rm=self.rm,
                vd=20,
                vs2=16,
                vs1=12,
                vm=int(not (masked and not older)),
            )
        else:
            # Narrowing reads a wide vs2. Widening FMA reads two narrow
            # inputs and a wide accumulator. Neither may use forwarding.
            snan = wide.inf | (wide.n // 4)
            if self.role == "narrow":
                raw = {
                    0x10: snan,
                    0x03: wide.encode(narrow.value(1) / 2),
                    0x05: wide.encode(narrow.value(narrow.inf)),
                }[self.flags]
                fill(8, wide, one, raw)
                fill(16, narrow, narrow.one, narrow.one)
                name = "cvt20"
            else:
                fill(8, narrow, narrow.one, narrow.one)
                fill(24, narrow, narrow.one, narrow.one)
                fill(16, wide, one, snan)
                name = "wmacc"
            first = Instruction(
                name, sew=narrow.width, vl=vl, vm=int(not masked), rm=self.rm
            )
            fill(28, wide, one, one)
            second = Instruction("mul", sew=self.width, vl=vl, vd=20, vs2=28, vs1=12)
        b.memory = b.model.regs.copy()
        return first, second


async def check_flag_pair(b: OverlapBench, case: FlagCase) -> None:
    """Observe the actual forwarded launch, beat flags and both owner completions."""
    first, second = case.prepare(b)
    index = first.vl - 1 if case.last else 0
    bw_second = op_beat_width(second.name, b.lanes)
    beat_second = (index // bw_second) * bw_second
    masked = case.action == "masked"
    dependent = case.role in ("producer", "consumer")
    forward = dependent and not masked
    owner = b.allocate
    exceptional = owner ^ int(case.role == "consumer")
    before = b.completed
    b.observations.clear()
    await b.send(first, next_head=second)
    forwarded = b.model.elem(16, index, case.width)
    await b.send(second)
    assert len(b.expected) == (1 if dependent and masked else 2), case
    assert int(b.dut.forward_sources_q.value) == int(forward), case
    # Check the planned exception independently of the aggregate reference.
    for producer, (flags, _) in zip(b.producers, b.expected, strict=True):
        assert flags == (
            case.flags if not masked and producer.owner == exceptional else 0
        ), case

    if case.action == "flush":
        # Cancel just after the consumer uses the selected rounded beat.
        for _ in range(64):
            await b.tick()
            row = b.observations[-1]
            if (
                row["lanes"]
                and row["launch_owner"] != owner
                and row["index"] == beat_second
            ):
                break
        else:
            raise AssertionError(f"no forwarded launch for {case}")
        # The producer retires on the write edge that launches the consumer's
        # final forwarded beat. Both FP64 elements at VLEN 128 share that beat.
        retired = int(beat_second + bw_second >= first.vl)
        assert row["retiring"] == retired, case
        assert b.completed == before + retired and len(b.expected) == 2 - retired, case
        await b.tick(reset=True)
        assert not int(b.dut.o_flags_valid.value) and not int(b.dut.context_done.value)
        # Longer than the longest lane latency plus the return register.
        for _ in range(24):
            await b.tick()
            assert int(b.dut.o_idle.value), case
        assert b.completed == before + retired
    else:
        await b.drain()
        assert b.completed == before + 2, case
        expected = []
        for slot, insn in enumerate((first, second)):
            dw = geometry(insn.name, insn.sew)[1]
            bw = op_beat_width(insn.name, b.lanes)
            slot_beat = (index // bw) * bw
            for start in range(0, insn.vl, bw):
                flags = (
                    case.flags
                    if not masked and owner ^ slot == exceptional and start == slot_beat
                    else 0
                )
                expected.append((owner ^ slot, start * dw // 8, flags))
        actual = [
            (r["return_owner"], r["return_byte"], r["return_flags"])
            for r in b.observations
            if r["returned"]
        ]
        assert actual == expected, (case, actual, expected)

    for slot, insn in enumerate((first, second)):
        bw = op_beat_width(insn.name, b.lanes)
        slot_beat = (index // bw) * bw
        launches = [
            r
            for r in b.observations
            if r["lanes"]
            and r["launch_owner"] == owner ^ slot
            and r["index"] == slot_beat
        ]
        assert len(launches) == 1, (case, slot)
        row = launches[0]
        inactive = masked and owner ^ slot == exceptional
        full_mask = (1 << min(bw, insn.vl - slot_beat)) - 1
        assert row["lanes"] == (
            full_mask ^ (1 << (index % bw)) if inactive else full_mask
        ), case
        if slot == 1 and forward:
            assert row["sources"] == 1 and row["forward_owner"] == owner, case
            actual_a = (row["operand"] >> (64 * (index % bw))) & ((1 << case.width) - 1)
            assert actual_a == forwarded, (case, actual_a, forwarded)


@cocotb.test()
async def test_fp_boundaries(dut: Any) -> None:
    """Isolate NV, UF+NX and OF+NX on first/last beats and test suppression."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    await b.tick()
    b.observe = True
    cases = [
        FlagCase(width, role, flags, last, rm, action)
        for width, role, flags, last, rm, action in product(
            (32, 64),
            ("producer", "consumer", "narrow", "accumulator"),
            (0x10, 0x03, 0x05),
            (False, True),
            range(5),
            ("live", "masked", "flush"),
        )
        if (role != "accumulator" or flags == 0x10)
        and (action != "flush" or role in ("producer", "consumer"))
    ]
    assert len(set(cases)) == 360 + 160
    boundary_rng(dut).shuffle(cases)
    checked: set[FlagCase] = set()
    for case in cases:
        starts = len(b.accepted_cycles)
        await check_flag_pair(b, case)
        assert len(b.accepted_cycles) == starts + 2, case
        checked.add(case)
    assert checked == set(cases)
    bins = Counter((c.role, c.action) for c in checked)
    flushed = len(b.accepted_cycles) - b.completed
    # Each reset cancels the consumer. The producer also gets canceled when
    # the selected first beat has a successor.
    assert flushed == sum(
        1 + int(not c.last and b.vlen // c.width > b.lanes)
        for c in checked
        if c.action == "flush"
    )
    assert b.forwarded_admissions == 240
    dut._log.info(
        "FP boundaries accepted=%d checked=%d flushed=%d forwarded=%d pairs=%d %s",
        len(b.accepted_cycles),
        b.completed,
        flushed,
        b.forwarded_admissions,
        len(checked),
        sorted(bins.items()),
    )
