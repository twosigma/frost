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

"""Check retired integer instructions at the vector register file write port.

Expected writes come from the architectural models, including writes that
leave a byte unchanged. Compare each instruction before the next writer
can hide a bad result. For a packed carry or borrow result, require
one write of exactly the bytes touched by the mask.
"""

import random
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

from .test_vec_crypto_exec import execute as crypto
from .test_vec_engine import Model, OPS, UNARY, check_group
from .test_vec_integer_exec import SPECS, check_operands, execute, smul_saturating
from .test_vec_unit_memorder import (
    BASE,
    CRYPTO,
    Harness,
    Op,
    Reference,
    initial_memory,
    make_vtype,
)
from .test_vec_unit_offhead import enc_vmv_xs, unpack_fu_complete

# Name and scalar form -> funct6, funct3 and optional subopcode.
FORMS = {
    (name, f3 in (4, 6)): (f6, f3, code)
    for name, f6, f3, code in SPECS
    if f3 != 3 or (name.startswith("mv") and name.endswith("r"))
}
for name, f6 in (
    ("dotuu", 0x28),
    ("dotsu", 0x2A),
    ("dotss", 0x2C),
    ("dotus", 0x2E),
    ("clmul", 12),
    ("clmulh", 13),
):
    FORMS[name, True] = (f6, 6, None)
    if name != "dotus":
        FORMS[name, False] = (f6, 2, None)
GROUP = {name: f6 for f6, (name, forms) in OPS.items() if "vv" in forms}
GROUP["mv"] = GROUP["merge"]
BIT_OP = {name: code for code, name in UNARY.items()}
IMM_OP = {name: f6 for name, f6, f3, code in SPECS if f3 == 3 and code is None}
MASK_WORDS = {
    "msbf",
    "msof",
    "msif",
    "mand",
    "mandn",
    "mor",
    "mxor",
    "morn",
    "mnand",
    "mnor",
    "mxnor",
}
CSR = {"vstart": 0x008, "vxrm": 0x00A}


@dataclass(frozen=True)
class IntegerOp(Op):
    """One arithmetic retirement, with the CSR values sampled at commit."""

    sew: int = 32
    log_lm: int = 0
    vl: int = 1
    start: int = 0
    vm: int = 1
    rm: int = 0
    policy: int = 0
    vx: bool = False
    immediate: int | None = None

    @property
    def vtype(self) -> int:
        """Pack the tail and mask policy above vsew and vlmul."""
        return self.policy << 6 | make_vtype(self.sew, self.log_lm)

    def setup(self, kind: str, value: int) -> "IntegerOp":
        """Make a preceding configuration or scalar CSR retirement."""
        return IntegerOp(
            kind,
            sew=self.sew,
            log_lm=self.log_lm,
            vl=self.vl,
            policy=self.policy,
            scalar=value,
        )

    def insn(self) -> int:
        """Encode the operation using the same fields as the individual benches."""
        if self.kind == "config":
            return self.vtype << 20 | 5 << 15 | 7 << 12 | 1 << 7 | 0x57
        if self.kind in CSR:
            return CSR[self.kind] << 20 | 5 << 15 | 1 << 12 | 0x73
        if self.kind in CRYPTO:
            return super().insn()
        if self.kind in BIT_OP:
            f6, f3, field = 0x12, 2, BIT_OP[self.kind]
        elif self.immediate is not None:
            assert not self.vx
            # vror.vi has a sixth unsigned shift bit in instruction bit 26.
            if self.kind == "ror":
                assert 0 <= self.immediate <= 63
                f6 = GROUP[self.kind] | (self.immediate >> 5)
            else:
                assert (
                    self.kind in ("sadd", "madc", "adc") and -16 <= self.immediate <= 15
                )
                f6 = IMM_OP[self.kind]
            f3, field = 3, self.immediate & 31
        elif self.kind in GROUP:
            f6, f3, field = (
                GROUP[self.kind],
                4 if self.vx else 0,
                5 if self.vx else self.vs1,
            )
        else:
            f6, f3, code = FORMS[self.kind, self.vx]
            field = code if code is not None else 5 if self.vx else self.vs1
        return (
            f6 << 26
            | self.vm << 25
            | self.vs2 << 20
            | field << 15
            | f3 << 12
            | self.vd << 7
            | 0x57
        )


class Destination(Model):
    """Track the set of destination bytes updated by the element model."""

    def __init__(self, vlen: int, regs: list[int]) -> None:
        """Share architectural registers with the memory reference."""
        super().__init__(vlen)
        self.regs = regs
        self.enables: dict[int, int] = {}

    def set_elem(self, base: int, i: int, sew: int, v: int) -> None:
        """Record even an element whose result equals its previous value."""
        super().set_elem(base, i, sew, v)
        row, byte = divmod(i * (sew // 8), self.vlen // 8)
        reg = base + row
        self.enables[reg] = self.enables.get(reg, 0) | (((1 << (sew // 8)) - 1) << byte)

    def apply(self, op: IntegerOp) -> dict[int, int]:
        """Update the register image and identify the bytes whose element saturated."""
        name, sew, vm = op.kind, op.sew, op.vm
        lm = 2**op.log_lm
        assert -3 <= op.log_lm <= 3 and sew <= 64 * lm
        vlmax = int(self.vlen // sew * lm)
        assert 0 <= op.vl <= vlmax and 0 <= op.start < vlmax
        vd, a, b = op.vd, op.vs2, op.vs1
        word = op.insn()
        f6, f3 = word >> 26, (word >> 12) & 7
        saturated: dict[int, int] = {}
        scalar = op.immediate if op.immediate is not None else op.scalar
        if name in CRYPTO or name.startswith("clmul"):
            if name in CRYPTO:
                assert vm and not (op.start % 4 or op.vl % 4)
                name = CRYPTO[name][0]
            crypto(
                self,
                name,
                sew,
                op.vl,
                op.start,
                vm,
                vd,
                a,
                b,
                op.scalar,
                f6,
                f3,
                word >> 15 & 31,
            )
        elif name in GROUP or name in BIT_OP:
            assert op.start == 0
            form = "vi" if op.immediate is not None else "vx" if op.vx else "vv"
            check_group(name, form, vm, b, a, sew, max(1, int(lm)))
            self.execute(
                name, form, sew, op.vl, 0, vm, vd, b, a, scalar & ((1 << sew) - 1)
            )
            if name.startswith("ms") and op.vl:
                # Compare merges all bits into a single register write.
                self.enables[vd] = (1 << (self.vlen // 8)) - 1
        else:
            assert not op.start or name.startswith(("dot", "mv"))
            code = FORMS[name, op.vx][2]
            check_operands(name, f3, f6, code, vm, vd, b, a, sew, lm)

            def apply_range(target: Model, first: int, stop: int) -> bool:
                """Apply an element interval and return the OR of its saturation flags."""
                return execute(
                    target,
                    name,
                    sew,
                    lm,
                    stop,
                    vm,
                    vd,
                    b,
                    a,
                    scalar,
                    op.vx or op.immediate is not None,
                    op.rm,
                    first,
                )

            original = self.regs.copy()
            if apply_range(self, op.start, op.vl):
                # The architectural model returns one flag. For a saturating
                # instruction, replay each element from the original snapshot
                # to locate the flag without relying on DUT beat boundaries.
                probe = Model(self.vlen)
                for i in range(op.start, op.vl):
                    probe.regs = original.copy()
                    if apply_range(probe, i, i + 1):
                        row, byte = divmod(i * sew // 8, self.vlen // 8)
                        mask = ((1 << (sew // 8)) - 1) << byte
                        saturated[vd + row] = saturated.get(vd + row, 0) | mask
                assert saturated, op
            if name in ("madc", "msbc") and op.vl:
                # The last touched byte also contains undisturbed tail bits.
                self.enables[vd] = (1 << ((op.vl + 7) // 8)) - 1
            if name in MASK_WORDS and op.vl:
                # Mask logic and scans merge only the visited 64-bit words.
                self.enables[vd] = (1 << (8 * ((op.vl + 63) // 64))) - 1
        return saturated


@dataclass
class Result:
    """Remaining byte writes and saturation for a single instruction."""

    op: IntegerOp
    enables: dict[int, int]
    data: dict[int, int]
    saturated: dict[int, int]

    @property
    def sat(self) -> bool:
        """Return the architectural flag for the whole instruction."""
        return bool(self.saturated)


class StreamReference(Reference):
    """Execute in order, keeping all intermediate arithmetic results."""

    def __init__(self, vlen: int, mem: dict[int, int]) -> None:
        """Begin with no queued writes."""
        super().__init__(vlen, mem)
        self.results: deque[Result] = deque()

    def run(self, op: Op) -> None:
        """Let the base memory model load inputs and save final values."""
        if not isinstance(op, IntegerOp):
            super().run(op)
            return
        if op.kind == "config" or op.kind in CSR:
            return
        model = Destination(self.vlen, self.regs)
        saturated = model.apply(op)
        data = {r: self.regs[r] for r in model.enables}
        self.results.append(Result(op, model.enables, data, saturated))


class Stream(Harness):
    """Drive the VIQ through the ROB interface and check issue and writeback."""

    def __init__(self, dut: Any, seed: int) -> None:
        """Set distinct initial bytes and deterministic memory service."""
        super().__init__(dut, random.Random(42), initial_memory(random.Random(seed)))
        self.ref: StreamReference = StreamReference(self.vlen, self.mem)
        self.allocate: deque[IntegerOp] = deque()
        self.config: dict[int, IntegerOp] = {}
        self.writers: deque[Result] = deque()
        self.issues: list[tuple[int, IntegerOp]] = []
        self.writes = 0
        self.peak = 0
        self.last_product: int | None = None
        self.read_spacing: list[int] = []

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Use the allocated configuration again on the registered commit bus."""
        if pulses.get("i_alloc_is_varith"):
            op = self.allocate.popleft()
            assert pulses["i_alloc_insn"] == op.insn()
            self.config[pulses["i_alloc_tag"]] = op
            pulses["i_alloc_vtype"] = op.vtype
            if op.kind == "config":
                pulses.update(i_alloc_is_varith=0, i_alloc_is_vcfg=1)
            elif op.kind in CSR:
                pulses["i_alloc_is_varith"] = 0
        if pulses.get("i_commit_valid"):
            current = self.config.pop(pulses["i_commit_tag"], None)
        else:
            # Supply the bounds before OP-VE's head completion as well.
            current = self.config.get(self.bench.state["i_head_tag"])
        if current is not None and current.kind == "config":
            pulses["i_vcfg_commit_valid"] = pulses.get("i_commit_valid", 0)
        if current is not None and current.kind in CSR:
            pulses["i_csr_wb_pending"] = pulses.get("i_commit_valid", 0)
        if current is not None:
            pulses.update(
                i_vtype=current.vtype,
                i_vl=current.vl,
                i_vstart=current.start,
                i_vxrm=current.rm,
            )
        return await super().step(pulses)

    def observe(self) -> None:
        """Sample each arithmetic issue and the bytes about to write on port 0."""
        d = self.dut
        e = d.u_engine
        u = e.u_int_exec
        self.peak = max(self.peak, int(d.count_q.value))
        self.note("hold", bool(d.o_commit_hold.value))
        self.note(
            "red_stall",
            int(u.state.value) == 1
            and bool(u.reduce_op.value)
            and bool(u.red_stall.value),
        )
        forwarded = int(u.mul_late_z_en.value)
        self.note(
            "partial_lane",
            any(
                0 < (forwarded >> b & 255) < 255
                for b in range(0, forwarded.bit_length(), 8)
            ),
        )
        if u.rd_mul.value:
            self.last_product = self.cycle
        if u.rd_red.value and self.last_product is not None:
            self.read_spacing.append(self.cycle - self.last_product)
            self.last_product = None
        if d.pop.value:
            result = self.ref.results.popleft()
            op = result.op
            got = (
                int(d.e_insn.value),
                int(d.e_vtype.value),
                int(d.e_vl.value),
                int(d.e_vstart.value),
                int(d.e_vxrm.value),
            )
            assert got == (op.insn(), op.vtype, op.vl, op.start, op.rm), (
                self.cycle,
                op,
                got,
            )
            if op.vx:
                assert int(d.e_scalar.value) == op.scalar
            if self.issues and self.issues[-1][1].kind == op.kind == "iota":
                assert d.eng_int_finishing.value, "second iota missed the final write"
                self.note("iota_handoff", True)
            self.issues.append((self.cycle, op))
            self.note("finishing", bool(d.eng_int_finishing.value))
            self.note("replace", bool(d.eng_int_final_read.value))
            if result.enables:
                self.writers.append(result)
            else:
                assert not result.sat, op

        sat = bool(d.o_vxsat_set.value)
        enable = int(e.rf_wbe.value) & ((1 << (self.vlen // 8)) - 1)
        if not (int(e.rf_we.value) & 1 and enable):
            assert not sat, self.cycle
            return
        row = int(e.rf_waddr.value) & 31
        assert self.writers, (self.cycle, row, enable)
        result = self.writers[0]
        ctx = (self.cycle, result.op, row, hex(enable))
        if result.op.kind in ("madc", "msbc"):
            assert result.enables == {row: enable}, (ctx, result.enables)
        assert not enable & ~result.enables.get(row, 0), (ctx, result.enables)
        mask = sum(255 << (8 * b) for b in range(self.vlen // 8) if enable >> b & 1)
        actual = int(e.rf_wdata.value) & mask
        expected = result.data[row] & mask
        assert actual == expected, (ctx, hex(actual), hex(expected))
        self.writes += 1
        assert sat == bool(result.saturated.get(row, 0) & enable), ("saturation", ctx)
        if sat:
            assert int(d.o_csr_pending.value) & 1, ctx
            self.note("sat", True)
        result.enables[row] &= ~enable
        if not result.enables[row]:
            del result.enables[row]
        if not result.enables:
            self.writers.popleft()

    async def program(self, ops: list[IntegerOp]) -> None:
        """Run without artificial gaps between arithmetic operations."""
        rm = 0
        self.last_product = None
        self.read_spacing.clear()
        for i, op in enumerate(ops):
            # A changed configuration separates arithmetic retirements. In
            # particular OP-VE may use the preceding retirement's vl when
            # it checks the next head on that same edge.
            if i and (ops[i - 1].vtype, ops[i - 1].vl) != (op.vtype, op.vl):
                self.allocate.append(op.setup("config", op.vl))
            # Model the intervening scalar retirement slots. The unit
            # receives the resulting CSR values from the test driver.
            if op.rm != rm:
                self.allocate.append(op.setup("vxrm", op.rm))
                rm = op.rm
            if op.start:
                self.allocate.append(op.setup("vstart", op.start))
            self.allocate.append(op)
        await self.run(list(self.allocate))
        assert not self.config and not self.allocate and not self.ref.results
        assert not self.writers, self.writers[0]
        assert not int(self.dut.count_q.value)

    async def transfer(self, load: bool) -> None:
        """Load or check all registers in four groups of eight."""
        addr = BASE if load else BASE + 4096
        await self.run(
            [
                Op("vle" if load else "vse", vd=r, addr=addr + r * self.vlen // 8)
                for r in range(0, 32, 8)
            ],
            lmul=8,
        )


def dependencies(vlen: int) -> list[IntegerOp]:
    """Force short, conflicting streams behind a slow divide."""
    words = vlen // 32
    n = vlen // 8
    return [
        IntegerOp("divu", 16, vs2=16, vx=True, scalar=3, sew=64, log_lm=1, vl=words),
        # The last e64 accumulator needs seven forwarded bytes and one
        # untouched byte from the register file.
        IntegerOp("mul", 28, 24, 16, sew=8, log_lm=1, vl=2 * n - 1),
        IntegerOp("macc", 28, 24, 16, sew=64, log_lm=1, vl=words),
        # Redeclare the mask and immediately consume it. Merge back into v0
        # with old v0 both the predicate and the source of undisturbed bits.
        IntegerOp("msltu", 0, 8, 16, vl=words),
        IntegerOp("msne", 0, 24, 16, vl=words - 1, vm=0),
        IntegerOp("adc", 16, 8, 16, vl=words, vm=0),
        IntegerOp("mul", 4, 8, 16, vl=words),
        IntegerOp("macc", 4, 8, 16, vl=words, vm=0),
        IntegerOp("nmsac", 4, 8, 16, vl=words - 1),
        IntegerOp("dotss", 4, 8, 16, vl=words),
        IntegerOp("madd", 4, 8, 16, vl=words),
        # Only the youngest value of each byte may reach this read.
        IntegerOp("mulh", 4, 4, 16, vl=words),
        # A short reduction must wait for the deeper byte tree ahead of it.
        # The reduction overwrites the last row it reads.
        IntegerOp("redsum", 11, 4, 8, sew=8, log_lm=2, vl=4 * n),
        IntegerOp("redmax", 12, 13, 16, sew=64, vl=1),
        IntegerOp("mul", 5, 24, 16, vl=words),
        IntegerOp("dotuu", 12, 24, 16, vl=words),
        IntegerOp("wredsum", 12, 12, 16, vl=words, vm=0),
        IntegerOp("redxor", 0, 12, 16, vl=words, vm=0),
        # The upper source of the widening add and the lower destination
        # of the narrowing shift both alias the wide group.
        IntegerOp("wadd", 8, 16, 10, sew=16, log_lm=1, vl=words * 4),
        IntegerOp("nsra", 8, 16, 8, sew=16, log_lm=1, vl=words * 4, vm=0),
        IntegerOp("sext2", 8, vs2=9, sew=16, log_lm=1, vl=words + 1),
        IntegerOp("nclip", 8, 24, 8, sew=8, vl=n, rm=1),
        # Consecutive prefix sums start with different inputs and share vd.
        IntegerOp("iota", 8, vs2=0, sew=8, log_lm=3, vl=vlen - 1),
        IntegerOp("iota", 8, vs2=3, sew=8, log_lm=3, vl=vlen - 1, vm=0),
        IntegerOp("msif", 2, vs2=0, sew=8, log_lm=3, vl=vlen - 1, vm=0),
        IntegerOp("mxor", 2, 0, 2, sew=8, log_lm=3, vl=vlen - 1),
        IntegerOp("compress", 16, 2, 8, sew=8, log_lm=3, vl=vlen - 1),
        IntegerOp(
            "slidedown", 16, vs2=16, sew=8, log_lm=3, vl=vlen - 1, vx=True, scalar=n + 1
        ),
        IntegerOp("rgather", 24, 8, 16, sew=8, log_lm=3, vl=vlen - 1, vm=0),
        IntegerOp("rgatherei16", 8, 16, 24, sew=32, log_lm=2, vl=words * 4),
        # Replace v0 through the first bit of the next word.
        # Borrow writes into the lowest row of its own source group.
        IntegerOp("madc", 0, 16, 8, sew=8, log_lm=3, vl=65, vm=0),
        IntegerOp("msbc", 8, vs2=8, sew=8, log_lm=3, vl=65, vm=0, vx=True, scalar=0x80),
        IntegerOp("sbc", 16, 8, 24, sew=8, log_lm=3, vl=65, vm=0),
        IntegerOp("rem", 8, 8, 24, vl=words, vm=0),
        IntegerOp("mul", 8, 16, 8, vl=words),
        IntegerOp("redmin", 8, 8, 8, vl=words),
        IntegerOp("mv8r", 16, vs2=8, log_lm=3, vl=0, start=words + 1),
        IntegerOp("mv8r", 8, vs2=16, log_lm=3, vl=0, start=words * 8 - 1),
    ]


async def check_carry_masks(h: Stream) -> None:
    """Propagate v0 twice, generate carries, then kill just the low three."""
    ops = [
        IntegerOp("mv", r, sew=8, log_lm=3, vl=h.vlen, vx=True, scalar=value)
        for r, value in ((0, 0xA6), (8, 0x7F), (16, 0x80))
    ]
    carry = IntegerOp("madc", 0, 16, 8, sew=8, log_lm=3, vl=65, vm=0)
    ops += [
        # 127 + 128 + c carries exactly when c is one. The write to
        # v0 must occur even though all its bits are unchanged.
        carry,
        # 127 - 127 - c borrows exactly when c is one. Overwrite vs2.
        replace(carry, kind="msbc", vd=8, vx=True, scalar=127),
        # 128 + 128 always carries. Both sources of the subtract are
        # the same group, which also holds the resulting mask.
        replace(carry, vs2=16, vx=True, scalar=128, vm=1),
        replace(carry, kind="msbc", vd=16, vs2=16),
        replace(carry, vs2=16, vx=True, vm=1, vl=3),
    ]
    await h.program(ops)
    # Independent low nine bytes, including the seven preserved tail
    # bits. The following stores check all rows against this same image.
    mask = (1 << 72) - 1
    assert h.ref.regs[0] & mask == 0xA7_FFFF_FFFF_FFFF_FFF8
    assert h.ref.regs[8] & mask == 0x7E_A6A6_A6A6_A6A6_A6A6
    assert h.ref.regs[16] & mask == 0x81_FFFF_FFFF_FFFF_FFFF


async def check_reduction_spacing(h: Stream) -> None:
    """Overwrite the product's last row at the shortest legal return distance."""
    # A product writes ten clocks after its final read. A reduction of
    # one beat writes six (128) or seven (256 and 512) clocks after its
    # first read. Each additional beat allows one clock less separation.
    per_beat = min(h.vlen, 256) // 64
    gap = 5 if h.vlen == 128 else 4
    ops = []
    for extra in range(gap):
        ops.append(IntegerOp("mul", 16, 8, 8, sew=64, log_lm=3, vl=h.vlen // 8))
        # A single element takes the conservative path through final
        # writeback. Two elements fit in one physical reduction beat.
        ops.append(
            IntegerOp(
                "redsum", 23, 30, 8, sew=64, log_lm=3, vl=max(2, extra * per_beat + 1)
            )
        )
    await h.program(ops)
    assert h.read_spacing == list(range(gap, 0, -1)), h.read_spacing
    h.dut._log.info("Product to reduction read distances %s", h.read_spacing)


async def check_accumulator_spacing(h: Stream) -> None:
    """Vary the age of a partial byte product when a wide accumulator reads it."""
    beat = 8 * int(h.dut.u_engine.u_int_exec.MUL_LANES.value)
    # An e8,m8 group holds VLEN bytes. At VLEN 512 keep all ten
    # distances, including the first register-file-only read at eleven.
    capacity = h.vlen // beat
    ages = range(2, 12 if h.vlen == 512 else 9)
    ops = [
        IntegerOp("mv", r, sew=8, log_lm=3, vl=h.vlen, vx=True, scalar=value)
        for r, value in ((8, 0x2D), (16, 0x43), (24, 0xC7))
    ]
    pairs = []
    for age in ages:
        # Eight lanes consume a full m8 group in eight clocks. For
        # distances 9..11, interpose three independent beats in v4..v6.
        extra = 3 if age > capacity else 0
        product = len(ops)
        vl = (age - extra) * beat - 1
        ops.append(IntegerOp("mul", 8, 24, 16, sew=8, log_lm=3, vl=vl))
        if extra:
            ops.append(IntegerOp("mul", 4, 24, 16, sew=8, log_lm=2, vl=extra * beat))
        pairs.append((product, len(ops)))
        ops.append(IntegerOp("macc", 8, 24, 16, sew=64, log_lm=3, vl=h.vlen // 8))
    start = len(h.issues)
    await h.program(ops)
    # Both instructions read beat zero one cycle after issue. Every
    # subsequent beat advances by one cycle in these unpaused streams.
    issues = h.issues[start:]
    assert len(issues) == len(ops)
    gaps = [issues[b][0] - issues[a][0] for a, b in pairs]
    assert gaps == list(ages), gaps
    h.dut._log.info("Partial product to accumulator distances %s", gaps)


def geometries(vlen: int) -> list[IntegerOp]:
    """Exercise every legal SEW and LMUL pair with a partial tail and all policies."""
    ops = []
    for sew in (8, 16, 32, 64):
        # Restore a known predicate after the preceding saturation checks.
        # Every other element is active, beginning at element zero.
        ops.append(
            IntegerOp(
                "mv", 0, sew=64, vl=vlen // 64, vx=True, scalar=0x5555_5555_5555_5555
            )
        )
        for log_lm in range(-3, 4):
            if sew > 64 * 2**log_lm:
                continue
            n = int(vlen // sew * 2**log_lm)
            for policy, name in enumerate(("sadd", "smul", "ssra", "asub")):
                op = IntegerOp(
                    name,
                    8,
                    16,
                    8,
                    sew=sew,
                    log_lm=log_lm,
                    vl=n - 1,
                    vm=0,
                    rm=(policy + log_lm) % 4,
                    policy=policy,
                )
                ops.append(op)
                # With two slots a single instruction cannot have an
                # active lane, a masked-off lane and a tail.
                if n == 2:
                    ops.append(replace(op, vl=n))
            ops.append(
                IntegerOp("redmaxu", 16, 16, 8, sew=sew, log_lm=log_lm, vl=n, vm=0)
            )
            ops.append(IntegerOp("smul", 8, 8, 8, sew=sew, log_lm=log_lm, vl=0))
        # With inputs 1 and 3, shifting right once distinguishes all
        # four rounding modes. Only vxrm changes between these writers.
        ops.append(IntegerOp("id", 8, sew=sew, log_lm=1, vl=4))
        for rm in range(4):
            ops.append(
                IntegerOp(
                    "ssra", 24, vs2=8, sew=sew, log_lm=1, vl=4, vx=True, scalar=1, rm=rm
                )
            )
        if sew < 64:
            # (2**SEW - 1) / 2 lies exactly half a unit above signed max.
            # All four clips write max, but only RNU and RNE saturate.
            n = vlen // sew
            ops.append(
                IntegerOp(
                    "mv",
                    16,
                    sew=2 * sew,
                    log_lm=1,
                    vl=n,
                    vx=True,
                    scalar=(1 << sew) - 1,
                )
            )
            for rm in (0, 2, 1, 3):
                ops.append(
                    IntegerOp(
                        "nclip", 8, vs2=16, sew=sew, vl=n, vx=True, scalar=1, rm=rm
                    )
                )
        # Only the inserted minimum can saturate when multiplied by
        # itself. Check the last beat at two lengths and exclude that
        # same element on the shorter replay.
        n = vlen // sew
        for length in (2 * n, n):
            ops.append(IntegerOp("mv", 8, sew=sew, log_lm=1, vl=length, vx=True))
            ops.append(
                IntegerOp(
                    "slide1down",
                    8,
                    vs2=8,
                    sew=sew,
                    log_lm=1,
                    vl=length,
                    vx=True,
                    scalar=1 << (sew - 1),
                )
            )
            for vl in (length, length - 1):
                ops.append(IntegerOp("smul", 16, 8, 8, sew=sew, log_lm=1, vl=vl))
        # min * min saturates in every active lane. Reuse the identical
        # multiply with an empty mask, a full mask and then new data.
        square = IntegerOp("smul", 8, 8, 8, sew=sew, vl=n, vm=0)
        ops.extend(
            [
                IntegerOp("mv", 8, sew=sew, vl=n, vx=True, scalar=1 << (sew - 1)),
                IntegerOp("msne", 0, 8, 8, sew=sew, vl=n),
                square,
                IntegerOp("mseq", 0, 8, 8, sew=sew, vl=n),
                square,
                square,
            ]
        )
    return ops


def top_register_chain(vlen: int) -> list[IntegerOp]:
    """Read the last row of a product as a seed and reuse it as a packed mask."""
    n = vlen // 64
    return [
        IntegerOp("mv", 8, sew=64, log_lm=1, vl=2 * n, vx=True, scalar=1),
        IntegerOp("mv", 16, sew=64, log_lm=1, vl=2 * n, vx=True, scalar=3),
        IntegerOp("mv", 31, sew=64, vl=n, vx=True),
        IntegerOp(
            "slide1down", 8, vs2=8, sew=64, log_lm=1, vl=n + 1, vx=True, scalar=5
        ),
        # v30 starts with 3. The new seed in v31 is 15, the old one 0.
        # The reduction adds n ones and a five, then overwrites the seed.
        IntegerOp("mul", 30, 8, 16, sew=64, log_lm=1, vl=2 * n),
        IntegerOp("redsum", 31, 31, 8, sew=64, log_lm=1, vl=n + 1),
        # The mask selects all but the first element in the second row.
        IntegerOp("msltu", 31, 16, 8, sew=64, log_lm=1, vl=2 * n),
        IntegerOp("iota", 24, vs2=31, sew=64, log_lm=1, vl=2 * n),
        IntegerOp("compress", 16, 31, 8, sew=64, log_lm=1, vl=2 * n),
        IntegerOp("rgather", 8, 24, 16, sew=64, log_lm=1, vl=2 * n),
    ]


def mask_chain(vlen: int) -> list[IntegerOp]:
    """Move the first set bit from 63 to 64 and cross a compressed row boundary."""

    def op(
        name: str,
        vd: int,
        a: int = 0,
        b: int = 0,
        *,
        scalar: int | None = None,
        vl: int = vlen,
        vm: int = 1,
    ) -> IntegerOp:
        return IntegerOp(
            name,
            vd,
            b,
            a,
            sew=8,
            log_lm=3,
            vl=vl,
            vm=vm,
            vx=scalar is not None,
            scalar=scalar or 0,
        )

    return [
        op("id", 8),
        op("mseq", 1, 8, scalar=63),
        op("mseq", 2, 8, scalar=64),
        op("mor", 3, 1, 2),
        op("mnand", 0, 1, 1),
        op("mxor", 6, 1, 1),
        # v0 excludes index 63, so only the masked scan skips the first
        # hit. At VLEN 512, e8 indices repeat in the second half.
        op("msbf", 4, 3),
        op("msif", 5, 3),
        op("msof", 6, 3, vm=0),
        op("mor", 0, 5, 6),
        # With no gaps between operations, compact 63, 64 and 65 elements
        # into the same destination. A count of 64 fills whole rows.
        op("compress", 16, 8, 4),
        op("compress", 16, 8, 5),
        op("compress", 16, 8, 0),
        op("slide1down", 16, 16, scalar=0xB1, vl=65),
        op("iota", 24, 0),
        op("rgather", 8, 16, 24),
        # Scalar indices use all 64 bits, even for byte elements.
        op("rgather", 24, 16, scalar=(1 << 32) + 64, vl=1),
        op("rgather", 24, 16, scalar=64, vl=1),
    ]


def dot_chain(vlen: int) -> list[IntegerOp]:
    """Mix all seven packed dot encodings and restart on both sides of a row."""
    # Distinct signed and unsigned contributions, including a positive
    # first sum of 409 that wraps the initial 0xfffffff0 accumulator.
    ops = [
        IntegerOp(
            "mv", 0, sew=64, vl=vlen // 64, vx=True, scalar=0x5555_5555_5555_5555
        ),
        IntegerOp("mv", 8, log_lm=3, vl=vlen // 4, vx=True, scalar=0xFFFF_FFF0),
        IntegerOp("mv", 16, log_lm=3, vl=vlen // 4, vx=True, scalar=0x8060_FF01),
        IntegerOp("mv", 24, log_lm=3, vl=vlen // 4, vx=True, scalar=0xFE03_0780),
    ]
    for log_lm in range(-1, 4):
        n = int(vlen // 32 * 2**log_lm)
        for vx in (False, True):
            for i, name in enumerate(("dotss", "dotsu", "dotuu", "dotus")):
                if not vx and name == "dotus":
                    continue
                ops.append(
                    IntegerOp(
                        name,
                        8,
                        16,
                        24,
                        log_lm=log_lm,
                        vl=n - (i & 1),
                        vm=int(i != 1),
                        vx=vx,
                        scalar=0xA577_3188_FF7F_0180,
                    )
                )
        for start in sorted(
            {0, n - 1, min(n - 1, vlen // 32 - 1), min(n - 1, vlen // 32)}
        ):
            ops.append(IntegerOp("dotsu", 8, 8, 24, log_lm=log_lm, vl=n, start=start))
            ops.append(
                IntegerOp("dotss", 8, 16, 8, log_lm=log_lm, vl=n - 1, start=start, vm=0)
            )
    return ops


def crypto_chain(vlen: int) -> list[IntegerOp]:
    """Interleave OP-VE results with carry-less products and integer consumers."""
    n = vlen // 8
    return [
        # Reuse one destination through every supported OP-VE form.
        *(IntegerOp(name, 8, 16, 24, log_lm=2, vl=n) for name in CRYPTO),
        IntegerOp("vaesem.vs", 8, vs2=27, log_lm=2, vl=n, start=4),
        IntegerOp("vghsh", 8, 16, 24, log_lm=2, vl=n),
        IntegerOp("vaeskf1", 8, vs2=16, log_lm=2, vl=n - 4),
        IntegerOp("vsha2ch", 12, 8, 24, log_lm=2, vl=n),
        IntegerOp("add", 16, 8, 12, log_lm=2, vl=n),
        IntegerOp("vsha2ms", 24, 8, 16, sew=64, log_lm=2, vl=n // 2, start=4),
        IntegerOp("vsha2cl", 16, 8, 24, sew=64, log_lm=2, vl=n // 2),
        IntegerOp("clmulh", 16, 8, 16, sew=64, log_lm=2, vl=n // 2, start=1, vm=0),
        IntegerOp(
            "clmul",
            8,
            vs2=16,
            sew=64,
            log_lm=2,
            vl=n // 2 - 1,
            vx=True,
            scalar=0xFEDC_BA98_7654_3211,
        ),
        IntegerOp("redxor", 8, 8, 8, sew=64, log_lm=2, vl=n // 2),
    ]


class ResetPointError(Exception):
    """Reached the requested in-flight condition before the next reset edge."""


class ResetStream(Stream):
    """Interrupt a queued program at an observed busy point."""

    target = ""

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Trigger on live work, independent of instruction latency."""
        from cocotb.triggers import ReadOnly

        sample = await super().step(pulses)
        if not self.target:
            return sample
        await ReadOnly()
        d = self.dut
        u = d.u_engine.u_int_exec
        reached = {
            "divu": int(u.div_lane_busy_q.value).bit_count() >= 2
            and int(d.count_q.value) >= 6,
            "remu": int(u.div_lane_done_q.value) == 15 and int(d.count_q.value) == 7,
            "msltu": int(d.u_engine.w_valid_q.value)
            and int(d.u_engine.w_mask_dest_q.value)
            and int(d.u_engine.w_last_q.value),
            "madc": bool(u.carry_mask.value)
            and int(u.fx_pipe_q.value) & 8
            and 0 < int(u.cm_be_q.value) < (1 << (self.vlen // 8)) - 1,
            "smul": smul_saturating(u) and int(d.o_csr_pending.value) & 1,
            "dotss": int(u.gm_valid_q.value) and int(u.byp_valid_q.value),
            "redsum": int(u.red_last_sr_q.value),
            "rgather": int(u.ga_g3_v_q.value),
            "compress": int(u.cp_ex_v_q.value)
            and int(u.cp_last.value)
            and int(u.cp_next_be.value),
            "iota": int(u.mask_valid.value),
            "vsha2ms": int(d.u_engine.u_crypto_exec.valid_q.value),
        }
        if reached[self.target]:
            raise ResetPointError
        return sample


async def interrupt(dut: Any, op: IntegerOp) -> None:
    """Cancel active work with one synchronous reset, then check for late writes."""
    h = ResetStream(dut, 0x5E7)
    b = h.bench
    await b.reset()
    data = b""
    if op.kind == "smul":
        # Every live e8 product is min * min. Interrupt just before the
        # first saturated result would raise vxsat.
        data = bytes([0x80] * op.vl)
    elif op.kind == "remu":
        # With divisor 3 the four consecutive launches need 4, 3, 2 and
        # 1 radix-four steps, so all four result buffers fill at once.
        data = b"".join(x.to_bytes(4, "little") for x in (191, 47, 13, 6))
    elif op.kind == "compress":
        # The last input is unselected but a partial row must still drain.
        data = (0x55).to_bytes(h.vlen // 8, "little")
    src = op.vs1 if op.kind == "compress" else op.vs2
    for i, byte in enumerate(data, BASE + src * h.vlen // 8):
        h.mem[i] = h.ref.mem[i] = byte
    await h.transfer(True)
    h.target = op.kind
    try:
        await h.program([op] * 12)
    except ResetPointError:
        dut._log.info("Reset during %s after %d issues", op.kind, len(h.issues))
    else:
        raise AssertionError(f"did not reach reset condition for {op.kind}")

    # The VRF has no reset. A write sampled on the reset edge can persist.
    # No captured work may write or report saturation after that edge.
    await b.tick(i_rst=1, i_rob_empty=1, i_head_tag=0)
    for cycle in range(40):
        assert int(dut.o_idle.value), (op.kind, cycle)
        assert not int(dut.u_engine.rf_we.value)
        assert not int(dut.o_vxsat_set.value) and not int(dut.o_csr_pending.value)
        assert not unpack_fu_complete(int(dut.o_vtox_complete.value))["valid"]
        assert not int(dut.count_q.value) and not int(dut.cpush_valid_q.value)
        assert not int(dut.u_engine.u_int_exec.div_lane_done_q.value)
        await b.tick(i_rst=0)
    # Reuse the first tag and destination with fully defined data.
    await b.write_vreg_splat(op.vd, 0x8123_4567_89AB_CDEF)
    value = await b.run_vtox_expect(enc_vmv_xs(op.vd), sew=64, vl=1, tag=1)
    assert value == 0x8123_4567_89AB_CDEF, (op.kind, hex(value))
    if op.kind == "madc":
        # The mask buffer has no reset. A new, much shorter scan must
        # discard the old byte enables before writing the same register.
        resume = Stream(dut, 0x5E8)
        await resume.transfer(True)
        await resume.program([replace(op, vl=3)])
        await resume.transfer(False)


def restarts(vlen: int) -> Iterator[list[IntegerOp]]:
    """Visit every possible in-body restart index for each supported capacity."""
    for sew in (8, 16, 32, 64):
        for count in (1, 2, 4, 8):
            # At vl=0 a whole move must still use the entire register group.
            # Alternate distinct inputs so ignoring a restart changes data.
            size = count * (vlen // sew)
            # Pick the smallest legal LMUL with vstart below VLMAX.
            # The minimum VLMAX is VLEN/64, then doubles with each
            # increase in LMUL. Only the register count determines how
            # far the move continues, even past that VLMAX.
            min_lm = sew.bit_length() - 7
            ops = [
                IntegerOp(
                    f"mv{count}r",
                    16,
                    vs2=8 if i & 1 else 24,
                    sew=sew,
                    log_lm=min_lm + (i // (vlen // 64)).bit_length(),
                    vl=0,
                    start=i,
                    policy=(i + count.bit_length() - 1) % 4,
                )
                for i in range(size)
            ]
            # A longer architectural vl must not extend the move past
            # its effective length, even on a later register boundary.
            full = 8 * vlen // sew
            if count < 8:
                for start in (size, full - 1):
                    ops.append(
                        IntegerOp(
                            f"mv{count}r",
                            16,
                            vs2=8,
                            sew=sew,
                            log_lm=3,
                            vl=full,
                            start=start,
                        )
                    )
            yield ops
    forms = [(name, vx) for name, vx in FORMS if name.startswith("dot")]
    assert len(forms) == 7
    for lm in range(-1, 4):
        n = int(vlen // 32 * 2**lm)
        # Restart on every e32 lane. Reuse the accumulator as a vector
        # input and alternate all four packed signedness combinations.
        ops = []
        for i in range(n):
            name, vx = forms[i % len(forms)]
            ops.append(
                IntegerOp(
                    name,
                    8,
                    16,
                    8,
                    log_lm=lm,
                    vl=n,
                    start=i,
                    scalar=0x807F_01FF,
                    vx=vx,
                    policy=i % 4,
                )
            )
        # A tail-only start at the highest in-range index, both at
        # and strictly above vl, must leave the accumulator alone.
        for vl in (n - 1, 0):
            ops.append(
                IntegerOp(
                    forms[0][0], 8, 16, 8, log_lm=lm, vl=vl, start=n - 1, vx=forms[0][1]
                )
            )
        yield ops
        for sew in (32, 64):
            if sew == 64 and lm == -1:
                continue
            length = int(vlen // sew * 2**lm)
            if sew == 64:
                yield [
                    IntegerOp(
                        "clmulh" if i & 1 else "clmul",
                        8,
                        16,
                        24,
                        sew=64,
                        log_lm=lm,
                        vl=length,
                        start=i,
                        vx=bool(i & 2),
                        scalar=0xA55A_81FF_82D1_B069,
                    )
                    for i in range(length)
                ] + [
                    IntegerOp(
                        "clmul", 8, 16, 24, sew=64, log_lm=lm, vl=vl, start=length - 1
                    )
                    for vl in (length - 1, 0)
                ]
            if length < 4:
                continue
            # Group starts advance by four elements, including the split
            # SHA-512 path at VLEN=128. End with a legal empty issue.
            names = ["vsha2cl", "vsha2ch", "vsha2ms"]
            if sew == 32:
                names += [name for name in CRYPTO if name not in names]
            # For the empty issue, keep vstart below VLMAX by shortening vl.
            yield [
                IntegerOp(
                    names[(i // 4) % len(names)],
                    8,
                    16,
                    24,
                    sew=sew,
                    log_lm=lm,
                    vl=length,
                    start=i,
                )
                for i in range(0, length, 4)
            ] + [
                IntegerOp(
                    names[0], 8, 16, 24, sew=sew, log_lm=lm, vl=vl, start=length - 4
                )
                for vl in sorted({length - 4, 0})
            ]


async def scalar_edges(h: Stream) -> int:
    """Check full-width mask counts and scalar results with no active elements."""
    from itertools import product

    from .test_vec_unit_offhead import enc_vcpop_m, enc_vfirst_m

    b = h.bench
    n = h.vlen
    checked = 0
    # v0 doubles as the predicate and one of the data sources. v2 has
    # all bits set, while v3 and v4 are disjoint from v0. The latter
    # distinguish a first hit at 63 from a hit in the next block.
    for vl, source, vm in product((0, 1, 63, 64, 65, n - 1, n), (0, 2, 3, 4), (0, 1)):
        bits = h.ref.regs[source] & ((1 << vl) - 1)
        if not vm:
            bits &= h.ref.regs[0]
        first = (bits & -bits).bit_length() - 1
        for enc, want in ((enc_vcpop_m, bits.bit_count()), (enc_vfirst_m, first)):
            got = await b.run_vtox_expect(enc(source, vm=vm), sew=8, vl=vl, lmul_code=3)
            assert got == want & ((1 << 64) - 1), (
                enc.__name__,
                vl,
                source,
                vm,
                got,
                want,
            )
            checked += 1
    # m8 spans all representable in-body indices for each SEW. vmv.x.s
    # still sign-extends element zero at vl=0. Alternate positive and
    # negative inputs so repeating a preceding result also fails.
    for sew in (8, 16, 32, 64):
        for start in range(8 * n // sew):
            source = 1 if start & 1 else 5
            value = (h.ref.regs[source] & ((1 << sew) - 1)).to_bytes(sew // 8, "little")
            want = int.from_bytes(value, "little", signed=True) & ((1 << 64) - 1)
            b.set_state(i_vstart=start)
            got = await b.run_vtox_expect(
                enc_vmv_xs(source), sew=sew, vl=0, lmul_code=3
            )
            assert got == want, (sew, start, hex(got), hex(want))
            checked += 1
    b.set_state(i_vstart=0)
    return checked
