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

"""Retired programs that mix packed dots with FP, group and memory operations.

An in-order reference supplies every register, memory byte and FP flag pulse,
with SoftFloat for the FP results. Directed programs place one register
conflict at a time. Random programs mix every form that can share the register
file ports with forms that cannot. A trap test flushes younger work while an FP
result waits for the write port, then restarts a dot at a nonzero vstart. A
limit test moves an FP instruction against the dots clock by clock, up to the
clock in which its waiting result stops them. A join test moves two FP
instructions across one dot and pins the clocks in which they issue. The same
programs run with sharing enabled and disabled, and event counts show which
overlaps each configuration reached. A build with BF16 adds its accumulates to
the random programs, and to every order of a joining and a rolling instruction.
"""

import itertools
import os
import random
import struct
from collections import Counter, deque
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate

from cocotb_tests.vector.test_vec_engine import Model
from cocotb_tests.vector.test_vec_fp_exec import execute as execute_fp
from cocotb_tests.vector.test_vec_unit_memorder import (
    BASE,
    Harness,
    Op,
    Reference,
    initial_memory,
)
from cocotb_tests.vector.test_vec_unit_offhead import MASK64, ROB_DEPTH, make_vtype
from models.bf16_ref import VF, VV, arithmetic, unbox

# Instruction words with empty register fields.
WORDS = {
    "dot_ss": 0xB202E057,  # vdot4a.vx with x5
    "dot_us": 0xBA02E057,  # vdot4aus.vx with x5
    "cvt": 0x4A019057,  # vfcvt.f.x.v
    "scale": 0xE2055057,  # vfwmul.vf with f10, FP16 to FP32
    "bfmac": 0xEE001057,  # vfwmaccbf16.vv, BF16 to FP32
    "bfmacf": 0xEE055057,  # vfwmaccbf16.vf with f10
    "and": 0x2607B057,  # vand.vi with 15, bytes
    "sra": 0xA6023057,  # vsra.vi by 4, bytes
    "scalar": 0x00000013,  # nop, which the vector unit only sees retire
}
FP = {"cvt": ("cvt3", 32), "vfmacc": ("macc", 32), "scale": ("wmul", 16)}
BF16 = {"bfmac": VV, "bfmacf": VF}
WIDENING = ("scale", *BF16)
BF16_BUILD = bool(os.getenv("FROST_TEST_BF16"))
FP_BUSY = 1 << 2  # In pmu_busy: crypto, FP, integer and group, from bit 3 down.
DOTS = ("dot_ss", "dot_us")
BYTES = ("and", "sra")


@dataclass(frozen=True)
class PairOp(Op):
    """One full row group. A narrow FP source uses half as many registers.

    Among these forms only a packed dot may restart at a nonzero vstart.
    """

    start: int = 0
    rows: int = 0  # Registers per wide operand. 0 uses the program's size.
    length: int = 0  # Elements. 0 fills the registers.

    def insn(self) -> int:
        """Return the instruction word."""
        if self.kind in WORDS:
            word = WORDS[self.kind] | self.vd << 7 | self.vs2 << 20
            return word | self.vs1 << 15 if self.kind == "bfmac" else word
        return super().insn()


class Issue(NamedTuple):
    """One dequeued instruction and its relation to a live FP instruction."""

    word: int
    start: int
    beside: bool  # An FP instruction already shares the ports.
    joins: bool  # This FP instruction starts to share them.
    cycle: int


def rows_of(op: Op, lmul: int) -> int:
    """Return the registers per wide operand of an operation."""
    return getattr(op, "rows", 0) or lmul


def overlap(a: Op, b: Op, lmul: int) -> bool:
    """Return whether two FP instructions share a register that either writes."""
    touched, written = [], []
    for op in (a, b):
        rows = rows_of(op, lmul)
        length = rows // 2 if op.kind in WIDENING else rows
        sources = {op.vs2 + i for i in range(length)}
        if op.kind in ("vfmacc", "bfmac"):
            sources |= {op.vs1 + i for i in range(length)}
        written.append({op.vd + i for i in range(rows)})
        touched.append(sources | written[-1])
    return bool(touched[0] & written[1] or written[0] & touched[1])


class PairReference(Reference):
    """In-order results, plus the exception flags of each FP instruction."""

    rounding = 0

    def __init__(self, vlen: int, mem: dict[int, int]) -> None:
        """Start with no FP instruction executed."""
        super().__init__(vlen, mem)
        self.flags: list[int] = []
        self.fp_flags: list[int] = []  # Include exact results for issue timing.

    def run(self, op: Op) -> None:
        """Execute one instruction in program order, at its own size."""
        size = self.lmul
        self.lmul = rows_of(op, size)
        self.execute(op)
        self.lmul = size

    def execute(self, op: Op) -> None:
        """Execute one instruction with the current register count."""
        if op.kind in FP:
            name, sew = FP[op.kind]
            model = Model(self.vlen)
            model.regs = self.regs
            flags = execute_fp(
                model,
                name,
                sew,
                getattr(op, "length", 0) or self.lmul * self.vlen // 32,
                1,
                op.vd,
                op.vs2,
                op.vs1,
                op.scalar,
                op.kind == "scale",
                self.rounding,
            )
            self.fp_flags.append(flags)
            if flags:
                self.flags.append(flags)
        elif op.kind in BF16:
            model = Model(self.vlen)
            model.regs = self.regs
            flags = 0
            for i in range(self.lmul * self.vlen // 32):
                scalar = op.kind == "bfmacf"
                value, raised = arithmetic(
                    BF16[op.kind],
                    model.elem(op.vs2, i, 16),
                    unbox(op.scalar, 16) if scalar else model.elem(op.vs1, i, 16),
                    model.elem(op.vd, i, 32),
                    self.rounding,
                )
                model.set_elem(op.vd, i, 32, value)
                flags |= raised
            if flags:
                self.flags.append(flags)
        elif op.kind in DOTS:
            left = struct.unpack("<4b", (op.scalar & 0xFFFFFFFF).to_bytes(4, "little"))
            values = self.elems(op.vd)
            layout = "<4b" if op.kind == "dot_ss" else "<4B"
            start = op.start if isinstance(op, PairOp) else 0
            length = getattr(op, "length", 0) or len(values)
            for i, word in enumerate(self.elems(op.vs2)):
                right = struct.unpack(layout, word.to_bytes(4, "little"))
                if start <= i < length:
                    values[i] += sum(x * y for x, y in zip(left, right))
            self.put(op.vd, values)
        elif op.kind in BYTES:
            for g in range(self.lmul):
                data = self.regs[op.vs2 + g].to_bytes(self.vlen // 8, "little")
                self.regs[op.vd + g] = int.from_bytes(
                    bytes(
                        b & 15 if op.kind == "and" else ((b ^ 0x80) - 0x80 >> 4) & 255
                        for b in data
                    ),
                    "little",
                )
        elif op.kind != "scalar":
            super().run(op)


class PairHarness(Harness):
    """Count overlaps, check event 0x029, and flush or trap on request."""

    def __init__(self, dut: Any, rng: random.Random, mem: dict[int, int]) -> None:
        """Use the reference with FP flags."""
        super().__init__(dut, rng, mem)
        self.ref: PairReference = PairReference(self.vlen, mem)
        self.paired = bool(int(dut.DOT_FP_PAIR.value))
        self.flush_pair = False
        self.trap_in: int | None = None
        self.config: dict[int, tuple[int, int, int]] = {}
        self.flags: list[int] = []
        self.issued: list[Issue] = []
        # Arithmetic of the current program: all of it, and the starting
        # elements of the operations that have yet to be allocated.
        self.arithmetic: list[Op] = []
        self.starts: deque[int] = deque()
        self.sizes: deque[int] = deque()
        self.lengths: deque[int] = deque()
        self.sharing: Op | None = None
        self.starved = False
        self.fp_end = 0  # The last clock with a live FP instruction.
        self.limit_reached = False
        self.max_waiting = 0
        # For the last two clocks: an FP head waited behind a sharing FP
        # instruction, needed its result, and nothing else could stall it.
        self.waits = [(False, False, False)] * 2

    def predict(self, program: list[Op], lmul: int) -> None:
        """Run the reference and list the arithmetic that must issue, in order."""
        super().predict(program, lmul)
        others = ("vle", "vse", "scalar")
        arithmetic = [op for op in program if op.kind not in others]
        self.arithmetic += arithmetic
        self.starts = deque(
            op.start if isinstance(op, PairOp) else 0 for op in arithmetic
        )
        self.sizes = deque(rows_of(op, lmul) for op in arithmetic)
        self.lengths = deque(getattr(op, "length", 0) for op in arithmetic)

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Give each instruction its own vtype, vl and vstart."""
        if pulses.get("i_alloc"):
            word = pulses["i_alloc_insn"]
            if word == WORDS["scalar"]:
                pulses["i_alloc_is_varith"] = 0
            code = word & ~(31 << 20 | 31 << 7)
            lmul = self.ref.lmul
            # Operations that a trap discards are not in the list of starts.
            begin = length = 0
            if pulses["i_alloc_is_varith"] and self.starts:
                begin = self.starts.popleft()
                lmul = self.sizes.popleft()
                length = self.lengths.popleft()
            lm = lmul.bit_length() - 1
            vtype, vl = make_vtype(32, lmul_code=lm), lmul * self.vlen // 32
            narrow = (WORDS["scale"], WORDS["bfmac"], WORDS["bfmacf"])
            if code in narrow or code & ~(31 << 15) == WORDS["bfmac"]:
                vtype = make_vtype(16, lmul_code=lm - 1)
            elif code in (WORDS["and"], WORDS["sra"]):
                vtype, vl = make_vtype(8, lmul_code=lm), lmul * self.vlen // 8
            self.config[pulses["i_alloc_tag"]] = vtype, length or vl, begin
            pulses["i_alloc_vtype"] = vtype
        if pulses.get("i_commit_valid"):
            vtype, vl, begin = self.config[pulses["i_commit_tag"]]
            pulses.update(i_vtype=vtype, i_vl=vl, i_vstart=begin)
        quiet = not pulses.get("i_alloc") and not pulses.get("i_commit_valid")
        if (
            self.flush_pair
            and not self.flushed
            and quiet
            and self.bench.state["i_rob_empty"]
            and int(self.dut.pair_fp_q.value)
        ):
            pulses.update(i_flush_all=1, i_flush_spec=1)
            self.flushed = True
        return await super().step(pulses)

    def observe(self) -> None:
        """Sample issue, port ownership and flags before the clock edge."""
        d = self.dut
        e = d.u_engine
        live = bool(int(d.pair_fp_q.value))
        fp_live = bool(int(e.u_fp_exec.u_contexts.valid_q.value))
        if fp_live:
            self.fp_end = self.cycle
        head = None
        if int(d.count_q.value):
            head = self.arithmetic[len(self.issued)]
        self.check_raw_event(head if live and not int(d.pop.value) else None, fp_live)
        if int(d.pop.value):
            joins = bool(int(d.join_fp.value))
            if joins:
                self.sharing = head
            self.issued.append(
                Issue(
                    int(d.e_insn.value), int(d.e_vstart.value), live, joins, self.cycle
                )
            )
        if int(d.o_fp_flags_valid.value):
            assert int(d.o_csr_pending.value) & 2
            self.flags.append(int(d.o_fp_flags.value))
        assert not int(d.o_vxsat_set.value)
        writes = int(e.rf_we.value) & 1
        if writes:
            row = int(e.rf_waddr.value) & 31
            assert int(d.arith_res_wr.value) >> row & 1, (self.cycle, row)
        self.note("join", bool(int(d.join_fp.value)))
        self.note("read_ahead", fp_live and bool(int(e.u_fp_exec.roll_q.value)))
        self.note("bf16_read_ahead", bool(int(e.u_fp_exec.bf_roll_q.value)))
        self.note("peer_dot", live and bool(int(d.pop_int_exec.value)))
        self.note("peer_group", live and bool(int(d.pop_grp.value)))
        self.note(
            "both_launch",
            bool(int(e.u_int_exec.mul_lane_valid.value))
            and bool(int(e.u_fp_exec.stream_launch.value)),
        )
        blocked = live and bool(int(e.fp_we.value)) and not int(e.fp_wr_grant.value)
        self.note("deferred_write", blocked)
        if self.paired:
            queue = e.u_fp_exec.g_dot_pair.u_pair_queue
            waiting = int(queue.done_q.value) - int(queue.head_q.value)
            if waiting > self.max_waiting:
                self.max_waiting = waiting
            # With 4-lane dots, each FP source read pauses dot issue for one
            # clock via i_pair_yield/i_pair_grant, opening a guaranteed write
            # bubble 10 clocks later; combined with zero-bubble FP streaming
            # and pad-free widening, each completed register drains into
            # vec_fp_pair_queue on those bubbles without piling past depth 1
            # (standalone 4-entry occupancy is covered by vec_fp_pair_formal.sv:305
            # and vec_fp_pair_queue_formal.sv:95).
            self.note("queued_writes", waiting >= 1)
        self.note("memory_command_in_pair", live and bool(int(d.vmu_accept.value)))
        # A register that has waited 32 clocks stops further issue. The grant is
        # registered, so one instruction can still issue in the first clock.
        # The limit does not hold back loads and stores.
        starved = live and bool(int(d.eng_pair_starved.value))
        popped = bool(int(d.pop.value))
        assert not (starved and self.starved and popped), (self.cycle, "issue")
        self.note("starved", starved)
        self.note("issue_at_limit", starved and popped)
        self.note("held_at_limit", starved and self.starved and head is not None)
        self.note("memory_at_limit", starved and bool(int(d.vmu_accept.value)))
        self.starved = starved
        self.limit_reached |= starved
        self.note(
            "memory_before_limit",
            live and not self.limit_reached and bool(int(d.vmu_accept.value)),
        )
        self.note(
            "restart_waits",
            live and head is not None and isinstance(head, PairOp) and head.start > 0,
        )
        if self.trap_in is not None and (blocked if self.paired else fp_live):
            if self.trap_in == 0:
                # The flush takes effect on the edge that ends this clock.
                d.i_flush_all.value = 1
                d.i_flush_spec.value = 1
                d.i_head_safe.value = 0
                self.trap_in = None
                self.flushed = True
            else:
                self.trap_in -= 1

    def check_raw_event(self, head: Op | None, fp_live: bool) -> None:
        """Compare VEC_STALL_RAW_DEP with the registers of the waiting head.

        The event appears two clocks after the stall it counts. Another busy
        class, an issue on the clock before, or a memory hazard has priority.
        """
        d = self.dut
        event = bool(int(d.o_vec_pmu_pulse_q.value) >> 9 & 1)
        self.note("raw_event", event)
        waited, needed, alone = self.waits.pop(0)
        if waited:
            assert not event or needed, (self.cycle, "event without a dependency")
            assert event or not (needed and alone), (self.cycle, "event missing")
        self.note("follower_waits", waited and alone)
        waits = needs = False
        fp_head = head is not None and head.kind in (*FP, *BF16)
        if head is not None and fp_head and self.sharing is not None:
            waits, needs = True, overlap(head, self.sharing, self.ref.lmul)
        only_fp = (
            fp_live
            and int(d.pmu_busy.value) == FP_BUSY
            and not int(d.issued_non_grp_q.value)
            and not int(d.vmem_desc_valid_q.value)
            and bool(int(d.vmu_idle.value))
        )
        self.waits.append((waits, needs, only_fp))

    async def trap(
        self, older: list[Op], younger: list[Op], skip: int, gap: int
    ) -> None:
        """Retire the older operations and discard the younger ones in a trap.

        The instruction that traps is not a vector instruction. It reaches the
        head behind the older operations, with the younger ones allocated after
        it. The full flush takes a clock in which the FP instruction that shares
        the ports has a result and no write grant, after skipping the given
        number of such clocks. With exclusive executors the FP instruction only
        has to be live. The younger tags start at zero, and the program that
        follows uses them again.
        """
        b = self.bench
        self.predict(older, 4)
        b.set_state(i_grant=1)
        base = ROB_DEPTH - 1 - len(older)
        program: list[Op | None] = [*older, None, *younger]
        retired = 0
        commit: dict[str, int] = {}
        for n in range(400):
            pulses, commit = commit, {}
            if n < len(program):
                op = program[n]
                pulses.update(
                    i_alloc=1,
                    i_alloc_tag=(base + n) % ROB_DEPTH,
                    i_alloc_is_varith=int(op is not None),
                    i_alloc_insn=0x00000073 if op is None else op.insn(),
                )
            elif retired == len(older) and not pulses and not self.flushed:
                if self.trap_in is None:
                    self.trap_in = skip
            b.set_state(i_rob_empty=0, i_head_tag=base + retired)
            sample = await self.step(pulses)
            if self.flushed:
                break
            if retired < min(len(older), n) and not sample["commit_hold"]:
                commit = {
                    "i_commit_valid": 1,
                    "i_commit_tag": base + retired,
                    "i_commit_value": older[retired].scalar & MASK64,
                }
                retired += 1
        assert self.flushed, "the FP result never waited long enough"
        b.set_state(i_rob_empty=1, i_head_tag=0)
        for _ in range(gap):
            await self.step({})


async def execute(
    dut: Any,
    rng: random.Random,
    program: list[Op],
    *,
    lmul: int = 4,
    flush: bool = False,
    delay: int | None = None,
    trap: tuple[int, int, int] | None = None,
) -> PairHarness:
    """Load random registers, run one program and compare all architectural state.

    A trap is given as the number of operations that retire before it, and the
    skip and gap of PairHarness.trap. The other operations run after the gap.
    """
    mem = initial_memory(rng)
    h = PairHarness(dut, rng, mem)
    await h.bench.reset()
    rounding = rng.randrange(5)
    h.bench.set_state(i_frm=rounding)
    h.ref.rounding = rounding
    # One group of small integers and one of FP32 values near one keep
    # conversions and products away from NaN. The others hold random bits.
    group_bytes = 4 * (h.vlen // 8)
    for i in range(group_bytes // 4):
        for base, value in (
            (0, rng.randrange(-200000, 200000)),
            (
                group_bytes,
                struct.unpack("<I", struct.pack("<f", rng.uniform(-4, 4)))[0],
            ),
        ):
            for b in range(4):
                mem[BASE + base + 4 * i + b] = value >> (8 * b) & 255
    h.mem = dict(mem)
    h.ref.mem = dict(mem)
    loads: list[Op] = [
        PairOp("vle", vd=4 * g, addr=BASE + group_bytes * g) for g in range(8)
    ]
    await h.run(loads, lmul=4)
    h.events.clear()
    h.issued.clear()
    h.flush_pair = flush
    h.response_delay = delay
    rest = program
    if trap is not None:
        retired, skip, gap = trap
        rest = program[retired:]
        await h.trap(program[:retired], rest, skip, gap)
    await h.run(rest, lmul=lmul)
    assert [issue.word for issue in h.issued] == [op.insn() for op in h.arithmetic]
    assert h.flags == h.ref.flags, (h.flags, h.ref.flags)
    issued = list(h.issued)
    saves: list[Op] = [
        PairOp("vse", vd=4 * g, addr=BASE + 8192 + group_bytes * g) for g in range(8)
    ]
    await h.run(saves, lmul=4)
    h.issued = issued
    return h


def start(dut: Any) -> None:
    """Drive reset before the first evaluation, including a randomized clock."""
    dut.i_rst.value = Immediate(1)
    dut.i_clk.value = Immediate(0)
    Clock(dut.i_clk, 10, unit="ns").start(start_high=False)


@cocotb.test()
async def directed_conflicts(dut: Any) -> None:
    """Join only a disjoint dot, and issue only disjoint work beside the pair."""
    start(dut)
    rng = random.Random(0x4A8)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    last = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105)
    cvt = PairOp("cvt", vd=4, vs2=4)
    mac = PairOp("vfmacc", vd=8, vs1=4, vs2=12)
    scale = PairOp("scale", vd=12, vs2=28, scalar=0xFFFFFFFFFFFF3555)
    restarted = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105, start=7)
    group = PairOp("vmv", vd=24, scalar=0x12233445)
    low = PairOp("and", vd=16, vs2=20)
    high = PairOp("sra", vd=20, vs2=20)
    if int(dut.VLEN.value) == 512:
        # Q4 panels have 32 rows even when a full m4 would have 64.
        # Load and dump the entire VRF around each shorter program.
        for first in (mac, scale, cvt):
            for peer in (last, group, low, high):
                h = await execute(dut, rng, [dot, first, peer], lmul=2)
                assert h.issued[1].joins == h.paired
                assert h.issued[2].beside == h.paired
            h = await execute(
                dut, rng, [dot, first, PairOp("dot_us", vd=0, vs2=first.vd)], lmul=2
            )
            assert not h.issued[2].beside
    # Program, whether an FP instruction joins, whether its last operation
    # may issue while the FP instruction is live.
    programs: dict[str, tuple[list[Op], bool, bool]] = {
        "steady": ([dot, cvt, last, group, dot, mac, last, low, high] * 3, True, True),
        "scale": ([dot, scale, last, group], True, True),
        "shared source": ([dot, PairOp("cvt", vd=4, vs2=20), last], True, True),
        "read after dot": ([dot, PairOp("cvt", vd=4, vs2=0), last], False, False),
        "write under dot": ([dot, PairOp("cvt", vd=20, vs2=4), last], False, False),
        "write after dot": ([dot, PairOp("cvt", vd=0, vs2=4), last], False, False),
        "dot reads FP": (
            [dot, cvt, PairOp("dot_us", vd=0, vs2=4, scalar=3)],
            True,
            False,
        ),
        "group writes FP": ([dot, cvt, last, PairOp("vmv", vd=4)], True, False),
        "group under FP": ([dot, mac, last, PairOp("vmv", vd=12)], True, False),
        "group reads FP": ([dot, cvt, last, PairOp("and", vd=24, vs2=4)], True, False),
        "other group form": ([dot, cvt, PairOp("vadd", vd=24, vs2=28)], True, False),
        "second FP": ([dot, cvt, last, scale], True, False),
        "restarted dot": ([dot, cvt, restarted], True, False),
        "after restarted dot": ([restarted, cvt, last], False, False),
    }
    for label, (program, joins, beside) in programs.items():
        for flush in (False, True):
            h = await execute(dut, rng, program, flush=flush and joins)
            dut._log.info("%s flush=%d %s", label, flush, h.events)
            if not h.paired:
                assert not h.events.get("join")
                continue
            assert bool(h.events.get("join")) == joins, label
            assert h.flushed == (flush and joins), label
            assert h.issued[-1].beside == beside, label
            if label == "steady":
                for event in (
                    "peer_dot",
                    "peer_group",
                    "both_launch",
                    "deferred_write",
                ):
                    assert h.events.get(event), event


@cocotb.test()
async def dependency_event(dut: Any) -> None:
    """Count VEC_STALL_RAW_DEP only for a follower that needs the FP result."""
    start(dut)
    rng = random.Random(0x029)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    cvt = PairOp("cvt", vd=4, vs2=4)
    for label, follower in (
        ("disjoint", PairOp("cvt", vd=8, vs2=8)),
        ("reads the result", PairOp("cvt", vd=8, vs2=4)),
        ("overwrites the result", PairOp("cvt", vd=4, vs2=8)),
    ):
        h = await execute(dut, rng, [dot, cvt, follower])
        events = h.events.get("raw_event", 0)
        waits = h.events.get("follower_waits", 0)
        dut._log.info("%s: %d events, %d waiting clocks", label, events, waits)
        if h.paired:
            # The dot drains first. The follower then waits for the FP
            # instruction alone, whether or not it needs the result.
            assert waits, label
            assert events == (waits if overlap(follower, cvt, h.ref.lmul) else 0), label
        else:
            assert bool(events) == overlap(follower, cvt, h.ref.lmul), label


@cocotb.test()
async def trap_behind_blocked_write(dut: Any) -> None:
    """Keep a blocked FP write across a younger trap, then restart a dot midway."""
    start(dut)
    rng = random.Random(0x7A9)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    last = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105)
    paired = bool(int(dut.DOT_FP_PAIR.value))
    # The trailing dots keep the port busy through the last trap while
    # letting the restart reach the head before the first pair drains. A
    # conversion takes twice as long at 512, where a dot reads four or
    # eight beats. Four dots fit behind it in exclusive mode.
    repeats = 7 if int(dut.VLEN.value) == 256 else 40 // dot_reads(dut)
    older: list[Op] = [
        dot,
        PairOp("cvt", vd=4, vs2=4),
        *([last, dot] * (repeats if paired else 2)),
    ]
    traps = ((0, 0, 5), (10, 10, 31), (26, 3, 1), (28, 0, 8), (29, 0, 17))
    for wait, gap, begin in traps:
        skip = wait if paired else wait // 4
        younger: list[Op] = [
            PairOp("dot_us", vd=0, vs2=16, scalar=0x01FF807F, start=begin),
            PairOp("cvt", vd=8, vs2=4),
            dot,
            PairOp("cvt", vd=12, vs2=8),
            last,
        ]
        h = await execute(dut, rng, older + younger, trap=(len(older), skip, gap))
        dut._log.info("skip=%d gap=%d start=%d %s", skip, gap, begin, h.events)
        restart = h.issued[len(older)]
        assert restart.start == begin and not restart.beside
        if not h.paired:
            assert not h.events.get("join")
            continue
        # The restarted dot reaches the head while the first pair is live. The
        # conversion after it runs by itself. The next dot begins in an empty
        # engine, and the last conversion joins it.
        assert h.events.get("restart_waits"), begin
        joins = [n for n, issue in enumerate(h.issued) if issue.joins]
        assert joins == [1, len(older) + 3], joins


@cocotb.test()
async def write_limit(dut: Any) -> None:
    """Hold dots, but not a load, once an FP result has waited 32 clocks."""
    start(dut)
    rng = random.Random(0x20)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    mac = PairOp("vfmacc", vd=8, vs1=4, vs2=12)
    load = PairOp("vle", vd=24, addr=BASE + 256)
    total: Counter[str] = Counter()
    reads = dot_reads(dut)
    # A full dot reads four or eight beats. Sweep scalar spacing to land a dot
    # pop on the exact 32-clock starvation edge (issue_at_limit), place load
    # across the dot-count boundary so load reaches the VIQ head while starved
    # (memory_at_limit), and run scale behind continuous dots to verify multi-
    # register queueing in vec_fp_pair_queue (queued_writes).
    # A scalar inserted while the first dot is still reading need not
    # move the next dot. Include a full period after that first read.
    for scalars in range(3, 4 + 2 * reads if reads == 8 else 8):
        program: list[Op] = [dot, mac, *[PairOp("scalar")] * scalars]
        h = await execute(dut, rng, [*program, *[dot] * 20, load], delay=0)
        dut._log.info(
            "vfmacc scalars=%d max_waiting=%d %s", scalars, h.max_waiting, h.events
        )
        assert bool(h.events.get("join")) == h.paired
        if h.paired:
            assert h.max_waiting <= 2, h.max_waiting
        total.update(h.events)
    for ndots in (16, 17, 18) if reads == 4 else range(6, 19):
        h = await execute(
            dut,
            rng,
            [dot, mac, *[PairOp("scalar")] * 4, *[dot] * ndots, load],
            delay=0,
        )
        dut._log.info(
            "vfmacc ndots=%d max_waiting=%d %s", ndots, h.max_waiting, h.events
        )
        assert bool(h.events.get("join")) == h.paired
        if h.paired:
            assert h.max_waiting <= 2, h.max_waiting
        total.update(h.events)
    ones = PairOp("vmv", vd=28, scalar=0x3C003C00)
    scale = PairOp("scale", vd=8, vs2=28, scalar=0xFFFFFFFFFFFF3555)
    h = await execute(
        dut,
        rng,
        [ones, *[PairOp("scalar")] * 20, dot, scale, *[dot] * 20, load],
        delay=0,
    )
    dut._log.info("scale queued max_waiting=%d %s", h.max_waiting, h.events)
    assert bool(h.events.get("join")) == h.paired
    if h.paired:
        assert h.max_waiting <= 2, h.max_waiting
    total.update(h.events)
    events = ("held_at_limit", "issue_at_limit", "memory_at_limit", "queued_writes")
    for event in events:
        assert bool(total[event]) == h.paired, event
    if h.early_load:
        # With early loads enabled, the shorter scalar spacings also let the
        # load enter beside the live pair before the 32-clock starvation limit.
        assert bool(total["memory_before_limit"]) == h.paired, total


def dot_reads(dut: Any) -> int:
    """Count the read beats of a dot with four registers per operand."""
    # Each multiplier lane takes a 64-bit element of the register.
    return int(dut.VLEN.value) // (16 * int(dut.u_engine.u_int_exec.MUL_LANES.value))


def fp_spacing(
    kind: str,
    *,
    vlen: int,
    reads: int,
    rolling: bool,
    lanes: int,
    dependent: bool,
    join_at: int | None = None,
    flags: int = 0,
) -> int:
    """Count clocks from the first FP issue until the second can issue."""
    # vec_fp_lane wraps unit_depth in input and output registers. Integer
    # conversion uses eight stages. FMA uses FpPipeDepth, plus two for
    # the widening multiply.
    wide = kind == "scale"
    lane = 1 + (8 if kind == "cvt" else 7 + 2 * int(wide)) + 1
    # PRE, PRE2 and SNAP put the first launch at +4. Conversions
    # always use two lanes. Without read-ahead each further register costs READ,
    # READ2 and CAPTURE, plus ADDRESS when the operand widths differ.
    registers = 4
    width = 2 if kind == "cvt" else lanes
    beats = registers * (vlen // 32) // width
    refill = (registers - 1) * (3 + int(wide))
    next_issue = 4 + beats
    if not rolling or join_at is not None:
        next_issue += refill
    elif vlen // 32 == 2 * width:
        # With only two beats per output register the first read-ahead
        # request must start before beat zero can launch.
        next_issue += 1
    if join_at is None:
        # A reader must wait for the last return and its registered write.
        return next_issue + (lane if dependent else 0)
    # A joined PRE can lose its first grant to the remaining dot read.
    # The pair holds both readers and independent followers through the
    # last write, any flags pulse, fp_idle and release of pair_fp_q.
    lost_grant = int(join_at < reads)
    return next_issue + lost_grant + lane + int(bool(flags)) + 2


@cocotb.test()
async def join_times(dut: Any) -> None:
    """Join a dot in each possible clock and time the next FP instruction."""
    start(dut)
    rng = random.Random(0x701)
    vlen = int(dut.VLEN.value)
    # gm_read_q, MulStages and the registered write follow the final read.
    reads = dot_reads(dut)
    alone = reads + 2 + 7 + 1 + 1
    first_join = 2  # allow_join_q needs a stable head after the pop.
    joins_available = alone - first_join
    late = alone - (reads + 1)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    # Make the widening product exact so it drains without a flags pulse.
    ones = PairOp("vmv", vd=28, scalar=0x3C003C00)
    drain: list[Op] = [PairOp("scalar")] * 140
    for first in (
        PairOp("cvt", vd=4, vs2=4),
        PairOp("vfmacc", vd=8, vs1=4, vs2=12),
        PairOp("scale", vd=12, vs2=28, scalar=0xFFFFFFFFFFFF3555),
    ):
        read_ahead = bool(int(dut.FP_ROLLING.value))
        lanes = int(dut.u_engine.u_fp_exec.LANES.value)
        guarded = int(read_ahead and first.kind != "cvt")
        for relation, source in (("dependent", first.vd), ("independent", 24)):
            second = PairOp("cvt", vd=24, vs2=source)
            program: list[Op] = [ones, *drain]
            for scalars in range(joins_available + 2):
                # Each scalar instruction delays the first FP one by a clock.
                program += [dot, *[PairOp("scalar")] * scalars, first, second, *drain]
            h = await execute(dut, rng, program, delay=0)
            dependent = source == first.vd
            solo = fp_spacing(
                first.kind,
                vlen=vlen,
                reads=reads,
                rolling=read_ahead,
                lanes=lanes,
                dependent=dependent,
            )
            delays = []
            for scalars in range(joins_available + 2):
                a, b, c = h.issued[1 + 3 * scalars :][:3]
                joins = h.paired and scalars < joins_available - late * guarded
                assert (a.joins, b.joins, c.joins) == (False, joins, False)
                offset = scalars + first_join
                assert b.cycle - a.cycle == (offset if joins else alone)
                spacing = fp_spacing(
                    first.kind,
                    vlen=vlen,
                    reads=reads,
                    rolling=read_ahead,
                    lanes=lanes,
                    dependent=dependent,
                    join_at=offset if joins else None,
                    flags=h.ref.fp_flags[2 * scalars],
                )
                assert c.cycle - b.cycle == spacing, (
                    first.kind,
                    relation,
                    scalars,
                    c.cycle - b.cycle,
                    spacing,
                )
                delays.append(c.cycle - a.cycle - alone - solo)
            dut._log.info("%s, %s: next delayed by %s", first.kind, relation, delays)
        # Any other next instruction leaves the last ten clocks as they are: a
        # second dot in the queue, or a load, which waits outside it.
        for other in (dot, PairOp("vle", vd=16, addr=BASE)):
            program = [ones, *drain]
            for scalars in range(joins_available - late, joins_available):
                program += [dot, *[PairOp("scalar")] * scalars, first, other, *drain]
            h = await execute(dut, rng, program, delay=0)
            length = 3 if other is dot else 2  # A load is not in h.issued.
            for index, scalars in enumerate(
                range(joins_available - late, joins_available)
            ):
                a, b = h.issued[1 + length * index :][:2]
                assert (a.joins, b.joins) == (False, h.paired), (other.kind, scalars)
                assert b.cycle - a.cycle == (
                    scalars + first_join if h.paired else alone
                )


@cocotb.test(skip=not BF16_BUILD)
async def three_options(dut: Any) -> None:
    """Run one joined, one read-ahead and one BF16 instruction behind one dot."""
    start(dut)
    rng = random.Random(0xBF16)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    last = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105)
    scale = PairOp("scale", vd=12, vs2=28, scalar=0xFFFFFFFFFFFF3555)
    boxed = 0xFFFFFFFFFFFF3FC0  # 1.5 in BF16
    total: Counter[str] = Counter()
    for chained, scalar in itertools.product((False, True), repeat=2):
        # Chained operations read the result of the one before them.
        mac = PairOp("vfmacc", vd=8, vs1=4, vs2=12 if chained else 24)
        kind = "bfmacf" if scalar else "bfmac"
        source = 8 if chained else 30
        bf16 = PairOp(kind, vd=4, vs1=0 if scalar else 26, vs2=source, scalar=boxed)
        for order in itertools.permutations((scale, mac, bf16)):
            for flush in (False, True):
                program: list[Op] = [dot, *order, last, order[0], dot]
                h = await execute(dut, rng, program, flush=flush)
                label = [op.kind for op in order], chained, flush
                dut._log.info("%s %s", label, h.events)
                total.update(h.events)
                # The first FP instruction joins the dot unless it is the BF16
                # one. The others wait for it and run by themselves.
                shares = h.paired and order[0] is not bf16
                assert [x.joins for x in h.issued[1:4]] == [shares, False, False]
                assert h.flushed == (flush and shares), label
    assert bool(total["join"]) == bool(total["both_launch"]) == h.paired
    assert bool(total["read_ahead"]) == bool(int(dut.FP_ROLLING.value))
    assert not total["bf16_read_ahead"]  # Four lanes use ordinary read-ahead.


def random_program(rng: random.Random, length: int) -> list[Op]:
    """Draw operations whose registers usually avoid the three before them."""
    kinds = {
        "dot_ss": 8,
        "dot_us": 6,
        "cvt": 5,
        "vfmacc": 4,
        "scale": 3,
        "vmv": 3,
        "and": 3,
        "sra": 3,
        "vadd": 1,
        "vmacc": 1,
        "vle": 2,
        "vse": 2,
    }
    if BF16_BUILD:
        kinds |= {"bfmac": 3, "bfmacf": 3}
    ops: list[Op] = []
    for _ in range(length):
        kind = rng.choices(list(kinds), list(kinds.values()))[0]
        recent = {r & ~3 for op in ops[-3:] for r in (op.vd, op.vs1, op.vs2)}
        free = [g for g in range(0, 32, 4) if g not in recent]
        pool = free if free and rng.random() < 0.8 else list(range(0, 32, 4))
        vd, vs1, vs2 = (rng.choice(pool) for _ in range(3))
        scalar = rng.getrandbits(32)
        if kind == "scale":
            vs2 += 2 if vs2 == vd else rng.choice((0, 2))
            scalar = 0xFFFFFFFFFFFF0000 | rng.getrandbits(16)
        elif kind in BF16:
            # Neither narrow source may overlap the accumulator.
            narrow = [g for g in range(0, 32, 2) if g & ~3 != vd]
            vs1, vs2 = rng.choice(narrow), rng.choice(narrow)
            scalar = 0xFFFFFFFFFFFF0000 | rng.getrandbits(16)
        elif kind == "vmv":
            vs2 = 0
        elif kind in ("vle", "vse"):
            address = BASE + 4 * rng.randrange(1900)
            ops.append(PairOp(kind, vd=vd, addr=address))
            continue
        ops.append(PairOp(kind, vd=vd, vs1=vs1, vs2=vs2, scalar=scalar))
    return ops


@cocotb.test()
async def random_programs(dut: Any) -> None:
    """Mix every sharing form with conflicts, other forms, memory and flushes."""
    start(dut)
    total = {"flush": 0}
    paired = False
    # A flush needs a live pair and an empty reorder buffer.
    tail = [
        PairOp("dot_ss", vd=0, vs2=20, scalar=0x7F80FF01),
        PairOp("cvt", vd=4, vs2=4),
        PairOp("dot_us", vd=0, vs2=16, scalar=0x01FF807F),
    ]
    starve_tail = [
        *[PairOp("scalar")] * 40,
        PairOp("dot_ss", vd=0, vs2=20, scalar=0x7F80FF01),
        PairOp("cvt", vd=4, vs2=4),
        *(
            [
                PairOp("dot_us", vd=0, vs2=16, scalar=0x01FF807F),
                PairOp("dot_ss", vd=0, vs2=20, scalar=0x7F80FF01),
            ]
            * 10
        ),
    ]
    for seed in range(40):
        rng = random.Random(0x5EED + seed)
        delay = rng.choice((None, None, 0, 9, 40))
        flush = seed % 4 == 3
        extra = tail if flush else (starve_tail if seed == 9 else [])
        program = random_program(rng, 40) + extra
        h = await execute(dut, rng, program, flush=flush, delay=delay)
        paired = h.paired
        total["flush"] += h.flushed
        for name, count in h.events.items():
            total[name] = total.get(name, 0) + count
    dut._log.info("Overlaps in 40 random programs: %s", total)
    events = ("join", "peer_dot", "peer_group", "both_launch", "deferred_write")
    if paired:
        for event in (*events, "memory_command_in_pair", "starved", "flush"):
            assert total.get(event), event
    else:
        assert not any(total.get(event) for event in events)


def resize(op: Op, rng: random.Random) -> Op:
    """Give half of the sharing forms a 32-result panel on any even register."""
    if op.kind not in (*DOTS, *BYTES, *FP, "vmv") or rng.random() < 0.5:
        return op
    vd, vs1, vs2 = ((r & ~3) + rng.choice((0, 2)) for r in (op.vd, op.vs1, op.vs2))
    if op.kind == "vmv":
        vs2 = 0
    elif op.kind == "scale" and vs2 == vd:
        vs2 += 1  # The narrow source may overlap only the upper half.
    assert isinstance(op, PairOp)
    return replace(op, vd=vd, vs1=vs1, vs2=vs2, rows=2)


@cocotb.test()
async def mixed_panels(dut: Any) -> None:
    """Share the ports between a 64-result and a 32-result instruction."""
    start(dut)
    if int(dut.VLEN.value) != 512:
        return
    rng = random.Random(0x3264)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    last = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105)
    joined: Counter[tuple[int, int]] = Counter()
    for first in (
        PairOp("cvt", vd=4, vs2=4),
        PairOp("vfmacc", vd=8, vs1=4, vs2=12),
        PairOp("scale", vd=12, vs2=28, scalar=0xFFFFFFFFFFFF3555),
    ):
        # The peer that follows is disjoint, or reads registers 2 and 3 of the
        # FP destination, which only the 64-result form writes.
        upper = PairOp("dot_us", vd=0, vs2=first.vd + 2, scalar=3)
        for sizes in itertools.product((2, 4), repeat=2):
            for peer, clear in ((last, True), (upper, sizes[1] == 2)):
                program: list[Op] = [
                    replace(dot, rows=sizes[0]),
                    replace(first, rows=sizes[1]),
                    replace(peer, rows=2),
                ]
                h = await execute(dut, rng, program)
                assert h.issued[1].joins == h.paired, (first.kind, sizes)
                assert h.issued[2].beside == (h.paired and clear), (first.kind, sizes)
    total: Counter[str] = Counter()
    for seed in range(8):
        rng = random.Random(0x6432 + seed)
        flush = seed % 4 == 3
        program = [resize(op, rng) for op in random_program(rng, 40)]
        if flush:
            program += [replace(dot, rows=2), PairOp("cvt", vd=4, vs2=4), last]
        delay = rng.choice((None, None, 0, 9, 40))
        h = await execute(dut, rng, program, flush=flush, delay=delay)
        total.update(h.events)
        total["flush"] += h.flushed
        running = 0
        for op, issue in zip(h.arithmetic, h.issued):
            if op.kind in DOTS:
                running = rows_of(op, 4)
            elif issue.joins:
                joined[running, rows_of(op, 4)] += 1
    dut._log.info("Joined sizes (dot, FP): %s, %s", dict(joined), dict(total))
    if h.paired:
        assert all(joined[a, b] for a, b in itertools.product((2, 4), repeat=2))
        assert total["flush"] and total["peer_group"] and total["deferred_write"]


@cocotb.test()
async def partial_panels(dut: Any) -> None:
    """Join only instructions that fill their registers with 32 or 64 results."""
    start(dut)
    if int(dut.VLEN.value) != 512:
        return
    rng = random.Random(0x5170)
    dot = PairOp("dot_ss", vd=0, vs2=20, scalar=0x80817F01)
    last = PairOp("dot_us", vd=0, vs2=16, scalar=0x7F800105)
    sizes = ((4, 32), (4, 48), (4, 63), (2, 16))
    for first in (
        PairOp("cvt", vd=4, vs2=4),
        PairOp("vfmacc", vd=8, vs1=4, vs2=12),
        PairOp("scale", vd=12, vs2=28, scalar=0xFFFFFFFFFFFF3555),
    ):
        for rows, length in sizes:
            partial = replace(first, rows=rows, length=length)
            h = await execute(dut, rng, [dot, partial, last])
            assert not h.issued[1].joins, (first.kind, rows, length)
        for rows, length in sizes:
            partial = replace(dot, rows=rows, length=length)
            h = await execute(dut, rng, [partial, first, last])
            assert not h.issued[1].joins, ("dot", first.kind, rows, length)


@cocotb.test()
async def late_z_bypass_unit_chains(dut: Any) -> None:
    """Exercise late-z bypass with varied scalar gaps, dependent chains and DotFpPair."""
    start(dut)
    rng = random.Random(0x1A7E2)
    dot_a = PairOp("dot_ss", vd=24, vs2=20, scalar=0x80817F01)
    dot_b = PairOp("dot_us", vd=24, vs2=16, scalar=0x7F800105)
    vmul0 = PairOp("vmul", vd=24, vs1=16, vs2=20)
    vmacc0 = PairOp("vmacc", vd=24, vs1=16, vs2=20)
    vmacc0_b = PairOp("vmacc", vd=24, vs1=20, vs2=16)
    red0 = PairOp("vredsum", vd=24, vs1=16, vs2=20)
    cvt4 = PairOp("cvt", vd=4, vs2=4)
    mac8 = PairOp("vfmacc", vd=8, vs1=4, vs2=12)

    # 1. Sweep 0..10 scalar NOPs. Vector dispatch and the producer's
    # register reads determine when its consumer can read.
    for gap in range(11):
        prog: list[Op] = [
            vmul0,
            *[PairOp("scalar")] * gap,
            vmacc0,
            *[PairOp("scalar")] * gap,
            dot_a,
            *[PairOp("scalar")] * gap,
            dot_b,
        ]
        await execute(dut, rng, prog, delay=0)

    # 2. 2-deep and 3-deep vmul->vmacc->vmacc & dot chains + interleaved red->mul non-poisoning
    chain_prog: list[Op] = [
        vmul0,
        vmacc0,
        vmacc0_b,
        dot_a,
        dot_b,
        red0,
        vmacc0,
        dot_a,
        red0,
        dot_b,
    ]
    await execute(dut, rng, chain_prog, delay=0)

    # 3. DotFpPair coexistence with same-vd late-z bypass (FP pauses dot mid-stream!)
    for fp_op in (cvt4, mac8):
        pair_chain: list[Op] = [dot_a, fp_op, dot_b, dot_a, dot_b]
        h = await execute(dut, rng, pair_chain, delay=0)
        if h.paired:
            assert h.events.get("join"), fp_op.kind
            assert h.events.get("peer_dot"), fp_op.kind

    dut._log.info(
        "late_z_bypass_unit_chains PASSED (paired=%d)", int(dut.DOT_FP_PAIR.value)
    )
