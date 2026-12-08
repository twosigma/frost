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
from collections import deque
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from .test_vec_engine import Model
from .test_vec_fcvt import fp_value
from .test_vec_fp_exec import SPECS, execute, geometry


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

    def encoded(self, vlen: int) -> tuple[dict[str, int], bool]:
        """Encode one instruction and conservatively cover every operand group."""
        _, f6, f3, code = next(s for s in SPECS if s[0] == self.name)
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
        ), f3 == 5


class OverlapBench:
    """Registered VRF model plus per-instruction SoftFloat completion queue."""

    def __init__(self, dut: Any) -> None:
        """Attach the VRF image and the ordered reference queue."""
        self.dut = dut
        self.vlen = len(dut.o_wdata)
        self.registered = int(dut.VRF_REG_DATA.value)
        self.model = Model(self.vlen)
        self.memory = [0] * 32
        self.read_stage = 0
        self.expected: deque[tuple[int, Instruction]] = deque()
        self.completed = 0
        self.overlapped = 0
        self.both = 0
        self.broadcast_conflicts = 0
        self.accepted_cycles: list[int] = []
        self.cycle = 0
        self.launches: list[tuple[int, int]] = []
        self.completion_cycles: list[int] = []
        self.forwarded_admissions = 0
        self.forwarded_returns = 0
        self.measure_chain = False
        self.first_forward_cycle: int | None = None
        self.return_to_launch: list[int] = []
        self.observe = False
        self.observations: list[dict[str, int]] = []
        self.last = Instruction("add").encoded(self.vlen)[0]

    async def tick(
        self,
        insn: Instruction | None = None,
        reset: bool = False,
        prepare: bool = True,
        issue: bool = True,
    ) -> bool:
        """Sample one write/admission and check the resulting completion pulse."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = reset
        dut.i_valid.value = 0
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
        if reset:
            self.expected.clear()
            self.first_forward_cycle = None
        elif accepted:
            self.forwarded_admissions += bool(int(dut.forward_mask.value))
            self.overlapped += int(not int(dut.o_idle.value))
            self.accepted_cycles.append(self.cycle)
            assert insn is not None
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
        self.both += int(len(self.expected) == 2)
        self.broadcast_conflicts += int(
            int(dut.broadcast_pending_q.value) and int(dut.stream_we_q.value)
        )
        if not reset and int(dut.stream_launch.value):
            self.launches.append((self.cycle, int(dut.idx_q.value)))
            if int(dut.idx_q.value) == 0 and self.first_forward_cycle is not None:
                lag = self.cycle - self.first_forward_cycle
                self.return_to_launch.append(lag)
                assert lag == 1, (
                    "rounded return did not reach the next registered launch"
                )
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
        addresses = int(dut.o_raddr.value)
        reads = sum(
            self.memory[(addresses >> (5 * k)) & 31] << (self.vlen * k)
            for k in range(4)
        )
        we, addr = int(dut.o_we.value), int(dut.o_waddr.value)
        data, enable = int(dut.o_wdata.value), int(dut.o_wbe.value)
        if self.observe:
            self.observations.append(
                dict(
                    accepted=int(accepted),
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
        if self.observe:
            self.observations[-1]["state_after"] = int(dut.state.value)
        if we and not reset:
            for byte in range(self.vlen // 8):
                if enable >> byte & 1:
                    mask = 255 << (8 * byte)
                    self.memory[addr] = (self.memory[addr] & ~mask) | (data & mask)
        dut.i_rdata.value = self.read_stage if self.registered else reads
        self.read_stage = reads
        if reset:
            self.model.regs = self.memory.copy()
        elif int(dut.context_done.value):
            assert self.expected, "unowned completion"
            flags, owner = self.expected.popleft()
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

    async def send(self, insn: Instruction) -> None:
        """Keep one candidate stable until its register dependencies clear."""
        for _ in range(4000):
            if await self.tick(insn):
                return
        raise AssertionError(f"admission timeout: {insn}")

    async def drain(self) -> None:
        """Wait for every write and ordered flag publication."""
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
async def overlapping_instructions(dut: Any) -> None:
    """Check mixed returns, masks, all dependencies, broadcasts, and reset."""
    Clock(dut.i_clk, 10, unit="ns").start()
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
    for hazard in ("raw", "waw", "war", "mask", "wide"):
        old = Instruction("wmacc" if hazard == "wide" else "macc", sew=16, vl=n, vm=0)
        await b.send(old)
        new = Instruction(
            "add", vd=4, vs2=16 if hazard == "raw" else 2, vs1=6, vl=2, sew=32
        )
        if hazard in {"waw", "war", "mask", "wide"}:
            new = Instruction(
                "mv_v_f", vd={"waw": 16, "war": 8, "mask": 0, "wide": 17}[hazard], vs2=0
            )
        stalled = 0
        for _ in range(1000):
            older_live = bool(b.expected)
            before = b.completed
            if await b.tick(new):
                assert not older_live or b.completed > before, (
                    f"{hazard} admitted before older completion"
                )
                break
            stalled += int(older_live)
        else:
            raise AssertionError(hazard)
        assert stalled > 0
        await b.drain()

    # Consecutive independent broadcasts admit at the final format edge.
    await b.send(Instruction("mv_v_f", vd=4, vs2=0))
    first = b.accepted_cycles[-1]
    await b.send(Instruction("mv_v_f", vd=6, vs2=0))
    assert b.accepted_cycles[-1] - first == 3 + b.registered
    await b.drain()

    rng = random.Random(6201 + b.vlen)
    families = ["macc", "wmacc", "min", "cvt12", "cvt20", "add", "mv_v_f"]
    for index in range(240):
        name = rng.choice(families)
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
                vs2=8 + 4 * bank,
                vs1=24 + 4 * bank,
                vm=1 if name == "mv_v_f" else rng.randrange(2),
                start=start,
                rm=rng.randrange(5),
            )
        )
    await b.drain()

    # FP32/FP64 sums use the dedicated ordered adder and remain exclusive: a
    # sum admits only after independent older FP work completes, and younger
    # independent work waits for the sum. SoftFloat checks sequential rounding.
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
            assert [i.name for _, i in b.expected] == [name], (
                f"{name}: admitted beside older FP work"
            )
            await b.send(
                Instruction("add", vl=b.vlen // 32, vd=28, vs2=29, vs1=30, rm=rm)
            )
            assert [i.name for _, i in b.expected] == ["add"], (
                f"{name}: younger work admitted before the sum completed"
            )
            sums += 1
        await b.drain()
    assert sums == 20

    # Clear two live instruction owners, their return metadata and pending writes.
    await b.send(Instruction("wmacc", sew=16, vl=n))
    await b.send(Instruction("mv_v_f", vd=4, vl=2 * b.vlen // 32, vs2=0))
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


@cocotb.test()
async def dependent_rounded_beats(dut: Any) -> None:
    """Check dependent rounded operands, precise flags, owner reuse and fallback."""
    Clock(dut.i_clk, 10, unit="ns").start()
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
                for link in range(24):
                    await b.send(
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
                    )
                await b.drain()
                b.measure_chain = False
                firsts = [cycle for cycle, idx in b.launches[start:] if idx == 0]
                assert len(firsts) == 24
                intervals = [right - left for left, right in zip(firsts, firsts[1:])]
                gaps[sew].extend(intervals)
                assert max(intervals) <= 10, "prepared dependency recurrence"
        await b.send(Instruction("macc", sew=sew, vl=n))
        admitted = b.accepted_cycles[-1]
        await b.drain()
        isolated[sew] = b.completion_cycles[-1] - admitted
        assert isolated[sew] <= 18 + (n + 1) // 2

        if sew == 32:
            # Malformed scalar boxes become quiet NaNs before arithmetic,
            # including a lower word that would otherwise signal invalid.
            for scalar in (0x3F800000, 0x7F800001):
                for r in (8, 16, 24):
                    b.memory[r] = sum(0x3F800000 << (32 * k) for k in range(n))
                b.model.regs = b.memory.copy()
                first = len(b.launches)
                await b.send(Instruction("macc", sew=sew, vl=n))
                await b.send(
                    Instruction("macc", sew=sew, vl=n, scalar_form=True, scalar=scalar)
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
            await b.send(prepared)
            for _ in range(6):
                await b.tick(prepared, issue=False)
            await b.send(changed)
            assert len(b.expected) == 1, "stale prepared geometry forwarded"
            await b.drain()

        # Reuse both tags repeatedly, including a destination that was an older
        # source. The older snapshot must survive those younger writes.
        for link in range(30):
            await b.send(
                Instruction(
                    "macc",
                    sew=sew,
                    vl=n,
                    vd=8 if link & 1 else 16,
                    vs2=16 if link & 1 else 8,
                    vs1=24,
                    rm=link % 5,
                )
            )
        await b.drain()
        # Replacing a prefetched queue candidate must restart its read. A
        # withdrawn preparation qualification likewise prevents using reads
        # from before an external register writer finished.
        for withdraw in (False, True):
            old = Instruction("macc", sew=sew, vl=n, vd=16, vs2=12)
            prepared = Instruction("macc", sew=sew, vl=n, vd=16, vs2=12)
            changed = Instruction("macc", sew=sew, vl=n, vd=16, vs2=8)
            await b.send(old)
            for _ in range(6):
                await b.tick(prepared, issue=False)
            if withdraw:
                await b.tick(changed, prepare=False, issue=False)
                b.memory[8] = sum(fp_value(rng, sew) << (sew * k) for k in range(n))
                b.model.regs[8] = b.memory[8]
            await b.send(changed)
            await b.drain()
        for delay in range(12):
            await b.send(Instruction("macc", sew=sew, vl=n, vd=16))
            await b.send(Instruction("macc", sew=sew, vl=n, vd=16))
            for _ in range(delay):
                await b.tick()
            await b.tick(reset=True)
            await b.tick(reset=True)
            await b.tick()
            await b.send(Instruction("add", sew=sew, vl=n, vd=16))
            await b.drain()
    assert b.forwarded_admissions > 100
    assert b.forwarded_returns > 0
    assert b.return_to_launch and set(b.return_to_launch) == {1}
    dut._log.info(
        "Dependent FP: %d completions, %d forwarded admissions, %d immediate returns; "
        "isolated %s; first-beat gaps %s; %d first-return-to-launch checks at one cycle",
        b.completed,
        b.forwarded_admissions,
        b.forwarded_returns,
        isolated,
        {sew: (min(values), max(values)) for sew, values in gaps.items()},
        len(b.return_to_launch),
    )


@cocotb.test()
async def multi_producer_operands(dut: Any) -> None:
    """Check preserved producer tails and mixed VRF/forwarded source operands."""
    Clock(dut.i_clk, 10, unit="ns").start()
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
        await b.send(Instruction("add", sew=sew, vl=n, vd=16, vs2=8))
        first_result = b.model.regs[16]
        await b.send(Instruction("add", sew=sew, vl=short, vd=16, vs2=12))
        assert len(b.expected) == 2
        second_owner = int(dut.context_q.value)
        low = (1 << (short * sew)) - 1
        assert b.model.regs[16] & ~low == first_result & ~low
        assert b.model.regs[16] & low != first_result & low
        b.observations.clear()
        b.observe = True
        await b.send(Instruction("add", sew=sew, vl=length, vd=20, vs2=16, vs1=28))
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
        fill()
        await b.send(Instruction("add", sew=sew, vl=n, vd=8, vs2=4))
        await b.send(Instruction("add", sew=sew, vl=n, vd=16, vs2=12))
        assert len(b.expected) == 2
        second_owner = int(dut.context_q.value)
        b.observations.clear()
        b.observe = True
        await b.send(Instruction("add", sew=sew, vl=n, vd=20, vs2=8, vs1=16))
        admission = b.observations[-1]
        assert admission["live"] == 3 and admission["retiring"]
        assert admission["hazard"] and admission["write_addr"] == 8
        assert admission["forward_mask"] == 1 << 16
        assert admission["state_after"] == 1, "older source bypassed its VRF refresh"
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
    assert b.completed == 12
    dut._log.info("Multi-producer FP: both directed cases matched at FP32 and FP64")
