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

"""Check vector FP streams against program order and two-stage VRF reads."""

from collections import Counter, deque
from dataclasses import dataclass, replace
from functools import cache
from hashlib import sha256
import json
import os
import random
from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import Timer

from cocotb_tests.vector.test_vec_engine import Model
from cocotb_tests.vector.test_vec_fcvt import fp_value
from cocotb_tests.vector.test_vec_fp_exec import element, geometry, has_sum_unit, unbox
from cocotb_tests.vector.test_vec_fp_overlap import (
    Instruction,
    Producer,
    op_beat_width,
)

VLEN = int(os.environ.get("FROST_TEST_VLEN", "256"))
FP32_PER_REG = VLEN // 32
MASK64 = (1 << 64) - 1
ALL = (1 << VLEN) - 1
STREAM = ("add", "mul", "macc", "wmul", "wmacc", "cvt12")
ROWS = ("macc", "wmacc", "add", "mul", "redosum")
ROLL_SAME = frozenset(
    {
        "add",
        "sub",
        "min",
        "max",
        "sgnj",
        "sgnjn",
        "sgnjx",
        "mul",
        "rsub",
        "madd",
        "nmadd",
        "msub",
        "nmsub",
        "macc",
        "nmacc",
        "msac",
        "nmsac",
        "class",
        "cvt0",
        "cvt1",
        "cvt2",
        "cvt3",
        "cvt6",
        "cvt7",
    }
)
ROLL_WIDE = frozenset(
    {
        "wadd",
        "wsub",
        "wadd_w",
        "wsub_w",
        "wmul",
        "wmacc",
        "wnmacc",
        "wmsac",
        "wnmsac",
        "cvt8",
        "cvt9",
        "cvt10",
        "cvt11",
        "cvt12",
        "cvt14",
        "cvt15",
    }
)


@dataclass(frozen=True)
class Op(Instruction):
    """Include the architectural register count even on short tails."""

    lm: float = 1

    def pins(self) -> dict[str, int]:
        """Cover each entire physical group, including inactive registers."""
        pins, _ = self.encoded(VLEN)
        aw, dw, _, red = geometry(self.name, self.sew)

        def group(base: int, length: float) -> int:
            size = max(1, int(length))
            assert size <= 8 and base % size == 0 and base + size <= 32
            return ((1 << size) - 1) << base

        assert self.vl <= self.lm * VLEN // self.sew
        wr = group(self.vd, 1 if red else self.lm * dw / self.sew)
        rw = wr | group(self.vs2, self.lm * aw / self.sew)
        if (
            not self.scalar_form
            and not self.name.startswith("cvt")
            and self.name != "class"
        ):
            rw |= group(self.vs1, 1 if red else self.lm)
        if not self.vm:
            assert not rw & 1
            rw |= 1
        return dict(pins, i_rw_mask=rw, i_wr_mask=wr)

    def rolls(self) -> bool:
        """Predict eligibility from the logical operation and widths."""
        eligible = (self.name in ROLL_SAME and self.sew in (16, 32, 64)) or (
            self.name in ROLL_WIDE and self.sew in (16, 32)
        )
        return (
            eligible
            and self.start == 0
            and self.vl > VLEN // geometry(self.name, self.sew)[1]
        )


@cache
def enabled_bytes(be: int) -> int:
    """Expand each byte strobe to eight bits."""
    return sum(255 << (8 * i) for i in range(VLEN // 8) if be >> i & 1)


class Record:
    """One generation, including old operands and the complete reference result."""

    def __init__(
        self,
        model: Model,
        op: Op,
        number: int,
        edge: int,
        rolling: bool = False,
        lanes: int = 2,
        owner_base: int = 0,
    ):
        """Run the scalar oracle on the pre-instruction image."""
        self.op = op
        self.number = number
        self.owner = (number - owner_base) & 1
        self.edge = edge
        self.flags = 0
        self.debt = 0
        self.steps = 0
        self.launches: list[int] = []
        self.write_edges: list[int] = []
        self.active: dict[int, int] = {}
        self.operands = {}
        self.value = {}
        self.exceptions = {}
        self.red = op.name == "redosum"
        self.beat_width = op_beat_width(op.name, lanes)
        self.start = op.start & ~(self.beat_width - 1)
        self.last = op.vl
        old = Model(VLEN)
        old.regs = model.regs.copy()
        self.mask = old.regs[0]
        aw, dw, wide, _ = geometry(op.name, op.sew)
        if op.name.startswith("cvt"):
            sub = int(op.name[3:]) & 7
            # vec_fp_lane adds input and output registers to unit_depth.
            if sub in (4, 5):
                self.latency = (2 if aw < dw else 9) + 2
            else:
                self.latency = (8 if sub in (2, 3) else 6) + 2
        elif op.name == "div":
            # Only the divide-by-zero boundary below uses this schedule.
            # The special result bypasses the radix-4 iterations.
            self.latency = 2 + 2 + 1
        elif op.name in ("min", "max", "sgnj", "sgnjn", "sgnjx", "class"):
            self.latency = 4
        else:
            # Native H/S/D share FpPipeDepth. Widening adds two stages.
            self.latency = 7 + 2 * int(wide) + 2
        acc = old.elem(op.vs1, 0, dw)
        assert not (self.red and op.start)
        for i in range(op.start, op.vl):
            if not (op.vm or (self.mask >> i & 1)):
                continue
            a = old.elem(op.vs2, i, aw)
            b = (
                acc
                if self.red
                else unbox(op.scalar, op.sew)
                if op.scalar_form
                else old.elem(op.vs1, i, op.sew)
                if not op.name.startswith("cvt") and op.name != "class"
                else 0
            )
            c = old.elem(op.vd, 0 if self.red else i, dw)
            self.operands[i] = (a, b, c)
            beat_base = i & ~(self.beat_width - 1)
            self.active[beat_base] = self.active.get(beat_base, 0) | 1 << (
                i % self.beat_width
            )
            v, f = element(op.name, op.sew, a, b, c, op.rm)
            self.value[i], self.exceptions[i] = v, f
            self.flags |= f
            if self.red:
                acc = v
            else:
                model.set_elem(op.vd, i, dw, v)
        if self.red and op.vl:
            model.set_elem(op.vd, 0, dw, acc)
        self.writes = Producer.from_result(
            self.owner, op, model, self.mask, lanes=lanes
        ).writes
        self.mask_skip = not self.red and not op.vm and not (rolling and op.rolls())
        if (self.red and not op.sum_unit) or self.op.start >= self.last:
            self.expected_beats: list[int] = []
        elif self.mask_skip:
            self.expected_beats = sorted(self.active)
        else:
            self.expected_beats = list(range(self.start, self.last, self.beat_width))
        self.finished = False
        self.canceled = False
        self.restart = False

    def expect_steps(self) -> int:
        """Count pairs visited by STREAM (skipping empty masked beats when enabled)."""
        return len(self.expected_beats)


def read(pin: Any) -> int:
    """Read a packed signal as unsigned bits."""
    return int(pin.value)


def image(seed: int, mask: int | None = None) -> list[int]:
    """Create an initialized input image independently of reset."""
    rng = random.Random(seed)
    words = [rng.getrandbits(VLEN) for _ in range(32)]
    if mask is not None:
        words[0] = mask
    return words


class Bench:
    """Drive a held queue head and sample VRF bytes before the same-edge write."""

    def __init__(self, dut: Any) -> None:
        """Check the elaborated configuration before counting transfers."""
        # Settle both pins before a random initial clock can create an edge.
        dut.i_clk.value = Immediate(0)
        dut.i_rst.value = Immediate(1)
        self.d = dut
        for name in ("VRF_REG_DATA", "REGISTERED_HAZARD", "PREDECODED_OVERLAP"):
            assert read(getattr(dut, name)) == 1
        assert len(dut.o_wdata) == VLEN
        self.lanes = read(dut.LANES)
        assert self.lanes in (2, 4)
        self.stats: Counter[str] = Counter()
        self.digest = sha256()
        self.delay = Timer(1, unit="ns")
        self.rolling = bool(read(dut.Rolling))
        self.sum_unit = has_sum_unit(dut)
        Op.sum_unit = self.sum_unit
        self.adapter = hasattr(dut, "i_block_next")
        self.current: Op | None = None

    async def run(
        self,
        ops: list[Op],
        words: list[int],
        stalls: tuple[int, ...] = (),
        reset_at: int | None = None,
        trace: bool = False,
        fault: int = 0,
        fault_at: int = 39,
        blocked_lanes: int = 3,
    ) -> list[Record]:
        """Score launches, scheduled returns, enabled bytes and owner reports."""
        self.misses: list[int] = []
        self.matches: list[int] = []
        self.ordered_returns: list[int] = []
        d = self.d
        pins = [op.pins() for op in ops]
        self.digest.update(json.dumps([pins, words, stalls, reset_at]).encode())
        self.model = Model(VLEN)
        self.model.regs = words.copy()
        memory = words.copy()
        stage = 0
        records = []
        pending: deque[Record] = deque()
        returns: dict[int, tuple[Record, int, int]] = {}
        writes: dict[int, Record] = {}
        sum_write: Record | None = None
        current = None
        p = 0
        owner_base = 0
        post = 0
        self.events: list[tuple[int, int, int]] = []
        self.steps: list[int] = []
        self.reports: list[tuple[int, int]] = []
        self.cancels: list[int] = []
        self.captures: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int, int]] = []
        self.trace: list[tuple[int, ...]] = []
        self.reset_writes = 0
        self.rolls: list[int] = []
        self.samples: dict[int, int] = {}
        self.lane_count = 0
        self.sum_count = 0
        self.total_stalls = 0
        self.stream_empty = 0
        d.i_clk.value = 0
        d.i_rdata.value = 0
        d.i_valid.value = 0
        d.i_prepare.value = 0
        d.i_rst.value = 1
        d.i_next_a.value = 0
        d.i_next_b.value = 0
        for pin in (
            d.i_next_a_rw_mask,
            d.i_next_a_wr_mask,
            d.i_next_b_rw_mask,
            d.i_next_b_wr_mask,
        ):
            pin.value = 0
        for k, v in pins[0].items():
            getattr(d, k).value = v
        if self.adapter:
            d.i_block_next.value = 0
            d.i_refill_fault.value = 0
        for _ in range(2):
            await self.delay
            d.i_clk.value = 1
            await self.delay
            d.i_clk.value = 0
        d.i_rst.value = 0
        d.i_next_a.value = 1
        d.i_next_a_rw_mask.value = pins[0]["i_rw_mask"]
        d.i_next_a_wr_mask.value = pins[0]["i_wr_mask"]
        await self.delay
        d.i_clk.value = 1
        await self.delay
        d.i_clk.value = 0
        d.i_next_a.value = 0
        changed = True
        limit = len(ops) * 3000 + 120
        for t in range(limit):
            reset = t == reset_at
            if changed:
                d.i_prepare.value = int(p < len(ops))
                if p < len(ops):
                    for k, v in pins[p].items():
                        getattr(d, k).value = v
            d.i_rst.value = int(reset)
            d.i_valid.value = 0
            d.i_next_b.value = 0
            if self.adapter:
                d.i_block_next.value = blocked_lanes if t + 1 in stalls else 0
                d.i_refill_fault.value = fault if t == fault_at else 0
            await self.delay
            take = not reset and p < len(ops) and read(d.o_ready)
            if take:
                d.i_valid.value = 1
                if p + 1 < len(ops):
                    d.i_next_b.value = 1
                    d.i_next_b_rw_mask.value = pins[p + 1]["i_rw_mask"]
                    d.i_next_b_wr_mask.value = pins[p + 1]["i_wr_mask"]
                await self.delay
            changed = bool(take)
            addresses = read(d.o_raddr)
            sample = sum(
                memory[(addresses >> (5 * r)) & 31] << (VLEN * r) for r in range(4)
            )
            state = read(d.state)
            we = read(d.o_we)
            lane = read(d.lane_launch)
            ordered = read(d.ordered_launch)
            active = read(d.stream_active_q)
            idx = read(d.idx_q)
            step = read(d.stream_step)
            if read(d.ordered_valid):
                self.ordered_returns.append(t)
            if trace:
                self.trace.append(
                    (
                        t,
                        state,
                        idx,
                        addresses,
                        lane,
                        step,
                        read(d.lane_returns),
                        we,
                        read(d.o_waddr),
                        read(d.o_wbe),
                        read(d.o_idle),
                        read(d.o_ready),
                        read(d.o_wdata) if we else 0,
                        read(d.context_id),
                        read(d.context_ready),
                        read(d.stream_context_q) if we else 0,
                        take,
                        read(d.i_insn),
                    )
                )
            if lane or ordered:
                self.events.append((t, lane.bit_count(), ordered))
                self.lane_count += lane.bit_count()
                self.sum_count += ordered
            if t >= 2 and (state in (3, 7) or (self.rolling and read(d.roll_swap))):
                self.captures.append((t, self.samples[t - 2]))
            self.samples[t] = addresses
            if not reset:
                if ordered and self.sum_unit:
                    owner = next(r for r in pending if r.owner == read(d.sum_owner))
                    assert owner.red
                    owner.launches.append(t)
                if current:
                    self.current = current.op
                    assert read(d.context_q) == current.owner, (t, self.current)
                    assert read(d.rm_q) == current.op.rm
                    if self.rolling and current.restart and state == 4:
                        current.canceled = False
                        current.restart = False
                    if self.rolling and state in (2, 3, 8, 15):
                        expected = current.op.rolls() and not current.canceled
                        assert read(d.roll_q) == expected, (
                            t,
                            current.op,
                            expected,
                            state,
                        )
                        if state == 3 and expected:
                            self.rolls.append(t)
                        if trace and read(d.current_match):
                            self.matches.append(t)
                        if read(d.roll_miss):
                            assert t == fault_at and fault and not read(d.roll_swap)
                            current.canceled = True
                            self.misses.append(t)
                        if read(d.roll_cancel):
                            current.canceled = True
                            current.restart = True
                            self.cancels.append(t)
                    if state == 15 and current.red:
                        assert self.sum_unit and not lane
                        beat = current.expected_beats[current.steps]
                        assert idx & ~(current.beat_width - 1) == beat
                        assert active == current.active.get(beat, 0)
                        for lane_index in range(self.lanes):
                            if active >> lane_index & 1:
                                assert (
                                    read(d.stream_a_q) >> (64 * lane_index) & MASK64
                                    == current.operands[beat + lane_index][0]
                                )
                        if step:
                            current.steps += 1
                    elif state == 15:
                        beat = current.expected_beats[current.steps]
                        assert idx & ~(current.beat_width - 1) == beat, (
                            t,
                            idx,
                            beat,
                            current.op,
                        )
                        slots = current.active.get(beat, 0)
                        assert active == slots and lane == (slots if step else 0), (
                            t,
                            current.op,
                        )
                        expected_rm = (
                            5
                            if current.op.name == "cvt21"
                            else 1
                            if current.op.name.startswith("cvt")
                            and (int(current.op.name[3:]) & 6) == 6
                            else current.op.rm
                        )
                        assert read(d.lane_rm_q) == expected_rm
                        if step:
                            self.steps.append(t)
                            current.steps += 1
                            self.stream_empty += not lane
                        else:
                            assert slots
                            self.total_stalls += 1
                        if lane:
                            last = t + current.latency
                            assert last not in returns
                            returns[last] = (current, beat, lane)
                            writes[last + 1] = current
                            current.debt += 1
                            for lane_index in range(self.lanes):
                                if lane >> lane_index & 1:
                                    a, b, c = current.operands[beat + lane_index]
                                    if current.op.name in (
                                        "madd",
                                        "nmadd",
                                        "msub",
                                        "nmsub",
                                    ):
                                        ea, eb, ec = c, b, a
                                    elif current.op.name == "rsub":
                                        ea, eb, ec = b, a, c
                                    else:
                                        ea, eb, ec = a, b, c
                                    shift = lane_index * 64
                                    assert read(d.stream_a_q) >> shift & MASK64 == ea, (
                                        t,
                                        idx,
                                        current.op,
                                        lane_index,
                                        ea,
                                    )
                                    if (
                                        not current.op.name.startswith("cvt")
                                        and current.op.name != "class"
                                    ):
                                        assert (
                                            read(d.stream_b_q) >> shift & MASK64 == eb
                                        ), (t, idx, current.op, lane_index, eb)
                                    if current.op.name in (
                                        "macc",
                                        "wmacc",
                                        "nmacc",
                                        "msac",
                                        "nmsac",
                                        "wnmacc",
                                        "wmsac",
                                        "wnmsac",
                                        "madd",
                                        "nmadd",
                                        "msub",
                                        "nmsub",
                                    ):
                                        assert (
                                            read(d.stream_c_q) >> shift & MASK64 == ec
                                        ), (t, idx, current.op, lane_index, ec)
                    if lane or (ordered and not self.sum_unit):
                        current.launches.append(t)
                    if read(d.producer_finish):
                        assert current.steps == current.expect_steps(), (
                            t,
                            current.op,
                            current.steps,
                        )
                        if current.red and not self.sum_unit:
                            assert len(current.launches) == current.last
                        current.finished = True
                        current = None
                else:
                    assert not lane and not step and (self.sum_unit or not ordered)
                if take:
                    assert current is None
                    current = Record(
                        self.model,
                        ops[p],
                        p,
                        t,
                        rolling=self.rolling,
                        lanes=self.lanes,
                        owner_base=owner_base,
                    )
                    records.append(current)
                    pending.append(current)
                    assert len(pending) <= 3
                    p += 1
                assert read(d.tag_count_q) == len(returns) - int(
                    bool(lane and state == 15)
                )
                if t in returns:
                    item, beat, slots = returns.pop(t)
                    if item.op.name == "div":
                        assert not returns
                    assert read(d.lane_returns) == slots
                    flags = 0
                    for lane_index in range(self.lanes):
                        if slots >> lane_index & 1:
                            width = geometry(item.op.name, item.op.sew)[1]
                            result = read(d.lane_results) >> (64 * lane_index) & (
                                (1 << width) - 1
                            )
                            assert result == item.value[beat + lane_index], (
                                t,
                                item.op,
                                beat + lane_index,
                                result,
                                item.value[beat + lane_index],
                            )
                            assert (
                                read(d.lane_exceptions) >> (5 * lane_index) & 31
                                == item.exceptions[beat + lane_index]
                            )
                            flags |= item.exceptions[beat + lane_index]
                    assert read(d.stream_result) == 1
                    assert read(d.head_context_q) == item.owner
                    assert read(d.beat_flags) == flags
                else:
                    assert not read(d.stream_result)
                assert read(d.stream_we_q) == (t in writes)
                if self.sum_unit:
                    assert read(d.serial_we_q) == (sum_write is not None)
                    assert we == (int(t in writes) + int(sum_write is not None))
            if we:
                addr, be, data = read(d.o_waddr), read(d.o_wbe), read(d.o_wdata)
                byte_mask = enabled_bytes(be)
                memory[addr] = (memory[addr] & ~byte_mask) | (data & byte_mask)
                self.writes.append((t, addr, be))
                if reset:
                    self.reset_writes += 1
                else:
                    # Lane writes can pass an older detached sum. Match
                    # each port to its scheduled owner, then retire in order.
                    if t in writes:
                        item = writes.pop(t)
                        assert item in pending and not item.red
                        assert item is pending[0] or (self.sum_unit and pending[0].red)
                        assert read(d.stream_context_q) == item.owner
                        item.debt -= 1
                        assert item.debt >= 0
                    else:
                        item = pending[0] if sum_write is None else sum_write
                        assert item.red and item in pending
                        assert read(d.serial_context) == item.owner
                        if self.sum_unit:
                            assert len(item.launches) == len(item.operands)
                    addr_ref, be_ref, data_ref = item.writes.popleft()
                    assert (addr, be) == (addr_ref, be_ref), (
                        t,
                        item.op,
                        addr,
                        be,
                        addr_ref,
                        be_ref,
                    )
                    diff = (data ^ data_ref) & byte_mask
                    assert not diff, (
                        t,
                        item.op,
                        addr,
                        (diff & -diff).bit_length() // 8,
                    )
                    item.write_edges.append(t)
            sum_write = None
            if self.sum_unit and not reset and read(d.sum_take):
                sum_write = next(r for r in pending if r.owner == read(d.sum_owner))
                assert sum_write.red and sum_write.finished
                assert read(d.sum_flags) == sum_write.flags
            if reset:
                # At 512 a reset can precede the second acceptance. The
                # instruction number continues but the next owner is zero.
                owner_base = p
                current = None
                self.model.regs = memory.copy()
                returns.clear()
                pending.clear()
                writes.clear()
            d.i_clk.value = 1
            await self.delay
            d.i_clk.value = 0
            d.i_rdata.value = stage
            stage = sample
            complete = bool(pending and pending[0].finished and not pending[0].writes)
            assert read(d.context_done) == complete, (t, self.current, complete)
            if complete:
                head = pending.popleft()
                assert not head.debt and read(d.context_done_id) == head.owner
                assert read(d.o_flags) == head.flags, (
                    t,
                    head.op,
                    head.flags,
                    read(d.o_flags),
                )
                assert read(d.o_flags_valid) == bool(head.flags)
                self.reports.append((t, head.flags))
            else:
                assert not read(d.o_flags_valid)
            assert len(pending) <= 2
            if pending:
                wr = rw = 0
                for r in pending:
                    # A finished producer releases its sources. Its
                    # destination stays reserved through the final write.
                    mask = pins[r.number]["i_wr_mask"]
                    wr |= mask
                    rw |= (
                        mask
                        if self.sum_unit and r.finished
                        else pins[r.number]["i_rw_mask"]
                    )
                assert (read(d.o_rw_mask), read(d.o_wr_mask)) == (rw, wr)
            if p == len(ops) and not pending and (reset_at is None or t >= reset_at):
                assert not returns and not writes
                assert memory == self.model.regs, (t, self.current)
                post += 1
                if post >= (25 if reset_at is not None else 3):
                    assert (
                        read(d.o_idle) and not read(d.o_we) and not read(d.tag_count_q)
                    )
                    self.stats.update(
                        instructions=p,
                        done=len(self.reports),
                        writes=len(self.writes),
                        rolls=len(self.rolls),
                        stalls=self.total_stalls,
                        holes=self.stream_empty,
                        canceled=len(self.cancels),
                        active=sum(len(r.operands) for r in records),
                        reset_writes=self.reset_writes,
                        flags=sum(bool(f) for _, f in self.reports),
                    )
                    return records
        raise AssertionError(("timeout", p, self.current))


def emit(kind: str, **kwargs: Any) -> None:
    """Log machine-readable input and cycle records."""
    print("PROBE", kind, json.dumps(kwargs, sort_keys=True), flush=True)


def scalar(rng: random.Random, width: int) -> int:
    """Box a random scalar at the source width."""
    return fp_value(rng, width) | (MASK64 ^ ((1 << width) - 1))


def stream(name: str, sew: int, lm: int, i: int, **kwargs: Any) -> Op:
    """Alternate aligned destinations for a full-length stream."""
    return Op(
        name,
        sew=sew,
        lm=lm,
        vl=VLEN * lm // sew,
        vs2=8,
        vs1=0,
        vd=16 + 8 * (i % 2),
        **kwargs,
    )


async def measure(
    b: Bench, name: str, seq: list[Op], seed: int = 123, mask: int | None = None
) -> None:
    """Check a full issue calendar and record warm and total clocks."""
    records = await b.run(seq, image(seed, mask))
    pops = [r.edge for r in records]
    assert pops[0] == 0
    start, end = pops[4], pops[-4]
    active = sum(len(r.operands) for r in records[4:-4])
    lanes = sum(n for t, n, _ in b.events if start <= t < end)
    adds = sum(n for t, _, n in b.events if start <= t < end)
    assert lanes + adds == active or any(r.red for r in records)
    first = records[0]
    op = first.op
    if op.vm and op.vl and not op.start and first.launches:
        if first.red and b.sum_unit:
            # Beat zero transfers at +4. The adder accepts the first
            # element one clock later. vec_ordered_sum feeds back after
            # three clocks for H and four clocks for S or D.
            gap = {16: 3, 32: 4, 64: 4}[op.sew]
            expected = [5 + gap * i for i in range(op.vl)]
        elif first.red:
            gap, extra = (20, 4) if op.sew == 16 else (4, 7)
            expected = [
                10 + gap * i + extra * (i // (VLEN // op.sew)) for i in range(op.vl)
            ]
        else:
            aw, dw, _, _ = geometry(op.name, op.sew)
            beats = VLEN // (first.beat_width * max(aw, dw))
            short_roll = b.rolling and op.rolls() and beats == 2
            first_launch = 5 if short_roll else 4
            refill = 0 if b.rolling and op.rolls() else 3 if aw == dw else 4
            expected = [
                first_launch + k + refill * (k // beats)
                for k in range(len(first.expected_beats))
            ]
            assert first.write_edges == [x + first.latency + 1 for x in expected], (
                name,
                first.write_edges,
            )
        assert first.launches == expected, (name, first.launches, expected)
    emit(
        "row",
        name=name,
        n=len(seq),
        warm_n=len(seq) - 8,
        warm=end - start,
        active=active,
        lanes=lanes,
        ordered=adds,
        total=b.reports[-1][0] + 1,
        first_pops=pops[:8],
        first_launch=first.launches,
        first_write=first.write_edges,
        flags=[v for t, v in b.reports[:8]],
        all_active=sum(len(r.operands) for r in records),
        all_lanes=b.lane_count,
        empty=b.stream_empty,
        stalls=b.total_stalls,
    )


@cocotb.test()
async def measurements(dut: Any) -> None:
    """Full-width rows, partial groups, restart, mixed lengths and dependencies."""
    b = Bench(dut)
    for sew in (16, 32):
        for name in ROWS:
            for lm in (1, 2, 4, 8):
                if name == "wmacc" and lm == 8:
                    continue
                key = f"{name}.e{sew}.m{lm}"
                count = 16 if name == "redosum" else 128
                ops = [stream(name, sew, lm, i) for i in range(count)]
                await measure(b, key, ops)
                subset = ops[:16]
                await measure(
                    b,
                    key + ".mask",
                    [replace(o, vm=0, vs1=8 if lm == 8 else 4) for o in subset],
                    mask=int("9621a507" * FP32_PER_REG, 16),
                )
                await measure(b, key + ".tu", [replace(o, vl=o.vl - 1) for o in subset])
                if name != "redosum":
                    await measure(
                        b, key + ".restart", [replace(o, start=3) for o in subset]
                    )
                if name == "macc" and lm in (4, 8):
                    await measure(b, key + ".dep", [replace(o, vd=16) for o in ops])
                if name == "macc" and lm == 4:
                    for n in (3, 4):
                        await measure(
                            b,
                            key + f".rot{n}",
                            [
                                replace(o, vd=16 + 4 * (i % n))
                                for i, o in enumerate(ops)
                            ],
                        )
        for name in ("wmul", "cvt12"):
            await measure(
                b, f"{name}.e{sew}.m4", [stream(name, sew, 4, i) for i in range(128)]
            )
        mixed = [stream("macc", sew, (1, 2, 4, 8)[i % 4], i) for i in range(128)]
        await measure(b, f"macc.e{sew}.mixed", mixed)
    for name in ("wmacc", "cvt12"):
        for vl in (24, 40, 48):
            seq = [
                replace(
                    stream(name, 16, 4, i),
                    vl=vl,
                    scalar_form=name == "wmacc",
                    scalar=0xFFFFFFFFFFFF4000 + (i & 1) * 0x200,
                )
                for i in range(128)
            ]
            await measure(b, f"{name}.e16.vl{vl}", seq)
    emit("matrix", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def mixed_trains(dut: Any) -> None:
    """Four repeatable mixed instruction trains with complete output checking."""
    total = 0
    for seed in (1, 7, 37, 257):
        rng = random.Random(seed)
        b = Bench(dut)
        modes, types = set(), set()
        for batch in range(32):
            seq = []
            for i in range(32):
                sew = rng.choice((16, 32))
                name = rng.choice(STREAM + ("nmacc", "cvt20", "add", "macc", "wmacc"))
                aw, dw, _, _ = geometry(name, sew)
                lm = rng.choice((1, 2, 4, 8) if aw == dw else (1, 2, 4))
                vmax = VLEN * lm // sew
                width = VLEN // max(aw, dw)
                vl = rng.choice(
                    [
                        v
                        for v in (
                            0,
                            1,
                            2,
                            width - 1,
                            width,
                            width + 1,
                            2 * width - 1,
                            2 * width,
                            2 * width + 1,
                            24,
                            40,
                            47,
                            48,
                            49,
                            vmax - 1,
                            vmax,
                            vmax,
                        )
                        if 0 <= v <= vmax
                    ]
                )
                start = (
                    rng.choice(
                        (1, width - 1, width, width + 1, max(0, vl - 1), vl, vl + 1)
                    )
                    if i % 6 == 0
                    else 0
                )
                vm, rm = rng.randrange(2), rng.randrange(5)
                vf = not name.startswith("cvt") and bool(rng.getrandbits(1))
                sc = scalar(rng, sew) if i % 7 else rng.getrandbits(32)
                vd, vs2, vs1 = rng.sample((8, 16, 24), 3)
                if aw == dw and i % 4 == 0:
                    vs2 = vd
                    if i % 8 == 0:
                        vs1 = vd
                if vm and i % 9 == 0:
                    vs2 = 0
                op = Op(
                    name,
                    sew=sew,
                    lm=lm,
                    vl=vl,
                    vs2=vs2,
                    vs1=vs1,
                    vd=vd,
                    rm=rm,
                    vm=vm,
                    scalar_form=vf,
                    scalar=sc,
                    start=start,
                )
                seq.append(op)
                modes.add(rm)
                types.add((sew, name))
            try:
                await b.run(seq, image(seed * 1000 + batch))
            except AssertionError:
                emit("error", seed=seed, sequence=batch, op=str(b.current))
                raise
        assert b.stats["done"] == 1024 and len(modes) == 5 and len(types) == 16
        total += b.stats["active"]
        emit("seed", seed=seed, inputs=b.digest.hexdigest(), **b.stats)
    assert total == {256: 45937, 512: 82966}[VLEN]


@cocotb.test()
async def boundaries(dut: Any) -> None:
    """Hit mask, restart, alias, exception, reset and late-register hazards."""
    b = Bench(dut)
    for sew, name in ((32, "add"), (16, "macc"), (16, "wmacc"), (32, "wmacc")):
        width = VLEN // geometry(name, sew)[1]
        for pattern in range(64):
            words = image(pattern, (pattern << (width - 4)) | (1 if width > 4 else 0))
            op = Op(name, sew=sew, lm=2, vl=width + 2, vm=0)
            await b.run([op], words)
        for vl in (width + 1, width + 2):
            for mask in (0, 1 << (vl - 1), ALL, 0x33333333, 0xCCCCCCCC):
                op = Op(name, sew=sew, lm=2, vl=vl, vm=0)
                await b.run([op], image(vl, mask))
                if not mask:
                    assert not b.writes and b.reports[0][1] == 0
                if name == "add" and vl == width + 1:
                    later = [(r, be) for t, r, be in b.writes if r == 17]
                    assert later == ([(17, 15)] if mask & (1 << width) else [])
        for start in (
            1,
            width - 1,
            width,
            width + 1,
            2 * width - 1,
            2 * width,
            2 * width + 1,
        ):
            await b.run(
                [Op(name, sew=sew, lm=2, vl=2 * width, start=start)], image(start)
            )
            if start < 2 * width:
                assert b.steps[0] == 8
            else:
                assert not b.writes and not b.steps
    # A dependency only in the second source word, even on short heads.
    n = FP32_PER_REG
    for vl in (n, n + 1, 2 * n):
        words = image(71)
        words[2] = words[3] = int("3f800000" * FP32_PER_REG, 16)
        words[4] = words[5] = words[9] = 0
        records = await b.run(
            [
                Op("add", vl=n, vd=9, vs2=2, vs1=3),
                Op("add", lm=2, vl=vl, vd=16, vs2=8, vs1=4),
            ],
            words,
        )
        assert (
            records[1].edge
            == records[0].write_edges[-1]
            == 4 + n // 2 + records[0].latency
        )
        assert records[1].op.pins()["i_rw_mask"] == 0x30330
        refill = 3 if vl > n and not b.rolling else 0
        assert (
            b.writes[-1][0]
            == records[1].edge + 4 + (vl + 1) // 2 + records[1].latency + refill
        )
        if vl == 2 * n:
            assert b.model.regs[17] == int("40000000" * FP32_PER_REG, 16)
        emit("v9", vl=vl, pops=[r.edge for r in records], writes=b.writes)
    # Signaling NaN in an empty penultimate pair, then only lane zero at v17.
    words = image(81, (1 << n) | 15)
    words[8] = (0x7F800001 << (VLEN - 128)) | 0x40000000
    words[9] = 0x3F800000
    words[4] = words[5] = 0
    await b.run([Op("add", lm=2, vm=0, vl=n + 1, vs1=4)], words)
    assert b.model.elem(17, 0, 32) == 0x3F800000 and b.reports[0][1] == 0
    assert b.writes[-1][1:] == (17, 15)
    for lm in (1, 2, 4):
        for name in ("wmul", "cvt12", "cvt20"):
            await b.run(
                [
                    Op(
                        name,
                        sew=16,
                        vl=2 * n * lm,
                        lm=lm,
                        vd=16,
                        vs1=8,
                        vs2=16 if name == "cvt20" else 16 + lm,
                    )
                ],
                image(451 + lm),
            )
    for sew, fractional in ((16, 0.25), (16, 0.5), (32, 0.5)):
        for name in STREAM:
            await b.run(
                [Op(name, sew=sew, lm=fractional, vl=int(fractional * VLEN // sew))],
                image(912),
            )
    for sew in (16, 32):
        for name in STREAM:
            for vf in (False,) if name == "cvt12" else (False, True):
                for lm in (1, 2, 4, 8) if name in ("macc", "mul", "add") else (1, 2, 4):
                    width = VLEN // geometry(name, sew)[1]
                    vmax = VLEN * lm // sew
                    lengths = (
                        0,
                        1,
                        2,
                        width // 2 - 1,
                        width // 2,
                        width // 2 + 1,
                        *(
                            n + delta
                            for n in range(width, vmax + 1, width)
                            for delta in (-1, 0, 1)
                        ),
                        width - 1,
                        width,
                        width + 1,
                        2 * width - 1,
                        2 * width,
                        2 * width + 1,
                        24,
                        40,
                        47,
                        48,
                        49,
                        vmax - 1,
                        vmax,
                    )
                    seq = [
                        Op(
                            name,
                            sew=sew,
                            vl=n,
                            lm=lm,
                            vd=16 + 8 * (k % 2),
                            vs1=0,
                            vs2=8,
                            scalar_form=vf,
                            rm=k % 5,
                            scalar=0xFFFFFFFFFFFF4000,
                        )
                        for k, n in enumerate(sorted(set(lengths)))
                        if n <= vmax
                    ]
                    await b.run(seq, image(600 + vmax))
    for sew in (16, 32):
        for mask in (0, ALL):
            words = image(19, mask)
            words[24] = 0x7C01 if sew == 16 else 0x7F800001
            await b.run([Op("redosum", sew=sew, vl=VLEN * 2 // sew, lm=2, vm=0)], words)
            if not mask:
                assert b.model.elem(16, 0, sew) == words[24] and b.reports[0][1] == 0
    words = [0] * 32
    words[8] = (0x4B800000 << (VLEN - 64)) | (0x3F800000 << (VLEN - 32))
    words[9] = 0xCB800000 | (0xBF800000 << 32)
    await b.run([Op("redosum", vl=n + 2, lm=2)], words)
    assert b.model.elem(16, 0, 32) == 0xBF800000 and b.reports[0][1] == 1
    # Adjacent owners round the same halfway value differently.
    words = [0] * 32
    words[8] = words[9] = int("3f800000" * FP32_PER_REG, 16)
    words[4] = words[5] = int("33800000" * FP32_PER_REG, 16)
    await b.run(
        [Op("add", lm=2, vl=2 * n, vs1=4, vd=v, rm=r) for v, r in ((16, 0), (24, 3))],
        words,
    )
    assert b.model.regs[17] == int("3f800000" * FP32_PER_REG, 16)
    assert b.model.regs[25] == int("3f800001" * FP32_PER_REG, 16)
    assert [f for _, f in b.reports] == [1, 1]
    words = [0] * 32
    words[11] = 0x7F800001 << (VLEN - 32)
    words[4] = words[5] = words[6] = words[7] = int("3f800000" * FP32_PER_REG, 16)
    await b.run(
        [
            Op("add", vl=4 * n, lm=4, vs1=4),
            Op("mul", vl=4 * n, lm=4, vd=24, vs2=4, vs1=4),
        ],
        words,
    )
    assert [f for _, f in b.reports] == [16, 0]
    words = [0] * 32
    words[5], words[9] = 0x4000 << (VLEN - 16), 0x7BFF << (VLEN - 16)
    words[12], words[14] = 1, 0x3800
    words[2] = 0x3F800000
    mul_a, mul_b, add, div = await b.run(
        [
            Op("mul", sew=16, vl=4 * n, lm=2, vs1=4, vs2=8),
            Op("mul", sew=16, vl=4 * n, lm=2, vs1=14, vs2=12, vd=24),
            Op("add", vl=8, vs1=3, vs2=2),
            Op("div", vl=1, vs1=3, vs2=2),
        ],
        words,
    )
    assert [f for _, f in b.reports] == [5, 3, 0, 8]
    # Four clocks to the first pair, two rows of pairs and one optional
    # same-width refill. The exclusive divide waits for the add write.
    span = 4 + 2 * n + (0 if b.rolling else 3)
    add_done = 2 * span + 4 + 4 + add.latency
    assert [r.edge for r in (mul_a, mul_b, add, div)] == [0, span, 2 * span, add_done]
    assert [t for t, _ in b.reports] == [
        span + mul_a.latency,
        2 * span + mul_b.latency,
        add_done,
        add_done + 4 + div.latency + 1,
    ]
    emit("flags", reports=b.reports)
    words = [0] * 32
    words[0] = 1
    words[8], words[4] = 0x3F800000 << 32, 0x33800000 << 32
    await b.run([Op("add", vl=2 * n, lm=2, vm=0, vs1=4)], words)
    assert b.reports[0][1] == 0
    # Reset in setup, at swaps, with both slots live and while writes land.
    resets: tuple[int, ...] = (
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        15,
        16,
        17,
        19,
        20,
        22,
        25,
        26,
        27,
        28,
    )
    # With two lanes and sixteen FP32 elements, the first swap is at
    # +4+6 and the second producer can be accepted at +4+16.
    if VLEN == 512:
        resets += (10, 21, 30)
    for t in resets:
        ops = [stream("macc", 32, 2, 0)]
        if t >= 19:
            ops.append(stream("macc", 32, 2, 1))
        await b.run(ops, image(t + 2), reset_at=t)
    assert b.stats["reset_writes"] > 0
    emit("directed", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def phase_trace(dut: Any) -> None:
    """Record local state, interface decisions, payloads and scheduling edge by edge."""
    b = Bench(dut)
    ops = [
        stream(name, w, m, i)
        for i, (name, w, m) in enumerate(
            (
                ("macc", 32, 1),
                ("add", 32, 1),
                ("macc", 32, 1),
                ("wmacc", 32, 2),
                ("macc", 16, 4),
                ("macc", 32, 8),
                ("cvt12", 16, 4),
                ("redosum", 32, 1),
                ("add", 32, 2),
                ("mul", 16, 1),
            )
        )
    ]
    await b.run(ops, image(223), trace=True)
    emit(
        "phase",
        trace=sha256(json.dumps(b.trace).encode()).hexdigest(),
        edges=len(b.trace),
        reports=b.reports,
        inputs=b.digest.hexdigest(),
        **b.stats,
    )


@cocotb.test()
async def rotations(dut: Any) -> None:
    """Check additional destination and length combinations."""
    b = Bench(dut)
    for sew in (16, 32):
        for name in ("macc", "wmacc"):
            for lm in (1, 2, 4, 8):
                span = lm * (2 if name == "wmacc" else 1)
                if span > 8:
                    continue
                for n in (1, 3, 4):
                    if n * span > 16 or (name == "macc" and lm >= 4):
                        continue
                    seq = [
                        replace(stream(name, sew, lm, i), vd=16 + span * (i % n))
                        for i in range(128)
                    ]
                    await measure(b, f"{name}.e{sew}.m{lm}.rot{n}", seq)
    emit("rotation", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def mixed_groups(dut: Any) -> None:
    """Check additional destination and length combinations."""
    b = Bench(dut)
    for sew in (16, 32):
        for name in ("wmacc", "add", "mul", "redosum"):
            groups = (1, 2, 4) if name == "wmacc" else (1, 2, 4, 8)
            n = 16 if name == "redosum" else 128
            ops = [stream(name, sew, groups[i % len(groups)], i) for i in range(n)]
            await measure(b, f"{name}.e{sew}.mixed", ops)
        await measure(
            b,
            f"cvt20.e{sew}.m4",
            [stream("cvt20", sew, 4, i) for i in range(128)],
        )
    emit("mixed", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def masked_tails(dut: Any) -> None:
    """Exercise each boundary with empty pairs and preserved destination bytes."""
    b = Bench(dut)
    masks = [
        0,
        ALL,
        1,
        *(
            int(pattern * (VLEN // 4 // len(pattern)), 16)
            for pattern in ("55", "aa", "9621a507", "33", "cc")
        ),
    ]
    for sew in (16, 32):
        for name in STREAM:
            aw, dw, _, _ = geometry(name, sew)
            width = VLEN // max(aw, dw)
            for vf in (False,) if name == "cvt12" else (False, True):
                for lm in (0.25, 0.5, 1, 2, 4, 8):
                    if lm * 64 < sew or lm * dw > 8 * sew:
                        continue
                    vmax = int(VLEN * lm // sew)
                    sizes = {0, 1, 2, 24, 40, 47, 48, 49, vmax - 1, vmax}
                    for boundary in (width // 2, *range(width, vmax + 1, width)):
                        sizes.update(range(boundary - 1, boundary + 2))
                    ops = [
                        Op(
                            name,
                            sew=sew,
                            vl=vl,
                            lm=lm,
                            vm=0,
                            scalar_form=vf,
                            rm=k % 5,
                            scalar=0xFFFFFFFFFFFF4000,
                        )
                        for k, vl in enumerate(sorted(sizes))
                        if 0 <= vl <= vmax
                    ]
                    for k, mask in enumerate(masks):
                        await b.run(ops, image(1200 + k, mask))
                    # Last-active-only masks depend on the particular VL.
                    for op in ops:
                        if op.vl:
                            await b.run([op], image(1300 + op.vl, 1 << (op.vl - 1)))
                    # Nonzero restarts are leaf probes. CPU legality is
                    # checked independently before commit to the vector unit.
                    vl = max(1, vmax - 1)
                    starts = {
                        0,
                        1,
                        3,
                        7,
                        8,
                        31,
                        width - 1,
                        width,
                        width + 1,
                        vl - 1,
                        vl,
                        vl + 1,
                        vmax,
                        vmax + 1,
                    }
                    await b.run(
                        [replace(ops[-1], vl=vl, start=i) for i in sorted(starts)],
                        image(1400 + vmax, masks[5]),
                    )
    emit("masked_tails", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def expanded_roll_ops(dut: Any) -> None:
    """Verify SEW=64, all same-width/widening streaming ops, and non-BF16 narrowing exclusion."""
    b = Bench(dut)
    # SEW=64 spans two or four pairs per register.
    for idx, name in enumerate(
        (
            "add",
            "sub",
            "min",
            "max",
            "sgnj",
            "sgnjn",
            "sgnjx",
            "mul",
            "madd",
            "nmadd",
            "msub",
            "nmsub",
            "macc",
            "nmacc",
            "msac",
            "nmsac",
            "class",
            "cvt0",
            "cvt1",
            "cvt2",
            "cvt3",
            "cvt6",
            "cvt7",
        )
    ):
        ops = [
            Op(name, sew=64, lm=8, vl=VLEN // 8, vd=16, vs2=8, vs1=0),
            Op(name, sew=64, lm=8, vl=VLEN // 64 + 1, vd=24, vs2=8, vs1=0),
            Op(name, sew=64, lm=4, vl=VLEN // 16 - 1, vd=16, vs2=8, vs1=4, vm=0),
        ]
        if not name.startswith("cvt") and name != "class":
            ops.append(
                Op(
                    name,
                    sew=64,
                    lm=4,
                    vl=VLEN // 16,
                    vd=24,
                    vs2=8,
                    scalar_form=True,
                    scalar=0x3FF0000000000000,
                )
            )
        await b.run(ops, image(2000 + idx, int("a596c33c" * FP32_PER_REG, 16)))
    # rsub.vf at SEW=16, 32, 64
    for sew in (16, 32, 64):
        await b.run(
            [
                Op(
                    "rsub",
                    sew=sew,
                    lm=4,
                    vl=4 * VLEN // sew,
                    vd=16,
                    vs2=8,
                    scalar_form=True,
                    scalar=0xFFFFFFFFFFFF3C00 if sew == 16 else 0xFFFFFFFF3F800000,
                )
            ],
            image(2100 + sew),
        )
    # Widening ops including wadd_w/wsub_w (.wv and .wf) and all widening vfcvt
    for sew in (16, 32):
        for idx, name in enumerate(
            (
                "wadd",
                "wsub",
                "wadd_w",
                "wsub_w",
                "wmul",
                "wmacc",
                "wnmacc",
                "wmsac",
                "wnmsac",
                "cvt8",
                "cvt9",
                "cvt10",
                "cvt11",
                "cvt12",
                "cvt14",
                "cvt15",
            )
        ):
            vl_full = 4 * VLEN // sew
            vs2_base = 8
            vs1_base = 4
            ops = [
                Op(name, sew=sew, lm=4, vl=vl_full, vd=16, vs2=vs2_base, vs1=vs1_base),
                Op(
                    name,
                    sew=sew,
                    lm=4,
                    vl=vl_full - 1,
                    vd=24,
                    vs2=vs2_base,
                    vs1=vs1_base,
                    vm=0,
                ),
            ]
            if not name.startswith("cvt"):
                ops.append(
                    Op(
                        name,
                        sew=sew,
                        lm=4,
                        vl=vl_full,
                        vd=16,
                        vs2=vs2_base,
                        scalar_form=True,
                        scalar=0xFFFFFFFFFFFF3C00 if sew == 16 else 0xFFFFFFFF3F800000,
                    )
                )
            await b.run(
                ops, image(2200 + sew * 100 + idx, int("9621a507" * FP32_PER_REG, 16))
            )
    # Keep non-BF16 narrowing conversions off the read-ahead path.
    for sew in (16, 32):
        for name in (
            "cvt16",
            "cvt17",
            "cvt18",
            "cvt19",
            "cvt20",
            "cvt21",
            "cvt22",
            "cvt23",
        ):
            op = Op(name, sew=sew, lm=4, vl=4 * VLEN // sew, vd=16, vs2=8)
            assert not op.rolls()
            await b.run([op], image(2400 + sew + int(name[3:])))
    # Measure warm issue throughput on newly rolling shapes (16 back-to-back ops)
    for label, name, sew, lm in (
        ("fp64_fma_m8", "macc", 64, 8),
        ("fp64_add_m8", "add", 64, 8),
        ("fp64_mul_m8", "mul", 64, 8),
        ("vfcvt_fx_e32_m8", "cvt3", 32, 8),
        ("vfcvt_xf_e16_m8", "cvt1", 16, 8),
        ("vfmin_e32_m8", "min", 32, 8),
        ("vfmadd_e32_m8", "madd", 32, 8),
        ("vfwadd_wv_e32_m4", "wadd_w", 32, 4),
    ):
        seq = [
            Op(
                name,
                sew=sew,
                lm=lm,
                vl=lm * VLEN // sew,
                vd=16 + 8 * (i % 2),
                vs2=8,
                vs1=4 if name == "wadd_w" else 0,
            )
            for i in range(16)
        ]
        recs = await b.run(seq, image(2500))
        warm_cyc = recs[-4].edge - recs[4].edge
        emit(
            "expanded_bench",
            label=label,
            rolling=int(b.rolling),
            warm_n=8,
            warm_cyc=warm_cyc,
            cyc_per_op=round(warm_cyc / 8, 2),
            first_launches=len(recs[0].launches),
            first_span=recs[0].launches[-1] - recs[0].launches[0] + 1,
        )
    emit("expanded_roll_ops", inputs=b.digest.hexdigest(), **b.stats)
