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

"""First-use and back-to-back split-issue (SPLIT_ISSUE=1) checks for vec_engine.

Drives vec_engine the same way vec_unit does: group-ALU instructions issue on
the first cycle o_grp_ready is high without waiting for o_idle, exercising the
R1/E0/E1/E2/W/MWR RAW hazard logic, pipe_tail_wr_mask_q, group skipping past
vl, compare writeback overlap, v0 hazards, and split i_int_valid
handoff (including multi-beat single-width and widening multiply-accumulate).
Crypto instructions also take the shared ports between an ALU producer and
dependent ALU and integer consumers, including both SHA-512 registers.
Clip-to-widen handoffs check rounding, saturation and both overlap directions.
Scalar slides and gathers use full XLEN offsets. A first-set mask feeds a
widening reduction that overwrites its own mask.
All 32 architectural vector registers are checked against the element-level
reference model after each burst.
"""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge

from cocotb_tests.vector.test_vec_engine import (
    OPS,
    UIMM,
    UNARY,
    Model,
    check_group,
    check_reads,
    memory_writer_rows,
    start_clock_in_reset,
)
from cocotb_tests.vector.test_vec_crypto_exec import SPECS, execute as execute_crypto
from cocotb_tests.vector.integer_reference import execute as execute_integer
from cocotb_tests.vector.test_vec_red_unit import step_latency

NAME_TO_FUNCT6: dict[str, int] = {name: f6 for f6, (name, _) in OPS.items()}
UNARY_TO_CODE: dict[str, int] = {name: code for code, name in UNARY.items()}


@dataclass(frozen=True)
class EngineOp:
    """One encoded vec_engine instruction and its model inputs."""

    kind: str  # "grp", "int" or "crypto"
    name: str
    form: str
    sew: int
    lmul_code: int
    vl: int
    vstart: int
    vm: int
    vd: int
    vs1: int
    vs2: int
    scalar: int
    rs1: int
    insn: int


def encode_grp_op(
    name: str,
    form: str,
    sew: int,
    lmul_code: int,
    vl: int,
    vstart: int,
    vm: int,
    vd: int,
    vs1: int,
    vs2: int,
    rs1: int = 0,
    imm5: int = 0,
    imm6_hi: int = 0,
) -> EngineOp:
    """Encode a group-ALU instruction for vec_engine."""
    if form == "vx" and vs1 == 0:
        rs1 = 0
    if name in UNARY_TO_CODE:
        funct6 = 0b010010
        f3 = 0b010
        field15 = UNARY_TO_CODE[name]
        scalar = 0
    elif name == "mv":
        funct6 = 0b010111
        vm = 1
        vs2 = 0
        f3 = {"vv": 0b000, "vx": 0b100, "vi": 0b011}[form]
        if form == "vi":
            scalar = (imm5 - 32 if imm5 & 16 else imm5) & ((1 << sew) - 1)
            field15 = imm5 & 0x1F
        else:
            scalar = rs1 & ((1 << sew) - 1)
            field15 = vs1
    else:
        funct6 = NAME_TO_FUNCT6[name]
        if name == "merge":
            vm = 0
        f3 = {"vv": 0b000, "vx": 0b100, "vi": 0b011}[form]
        if form == "vi":
            if name in UIMM:
                scalar = imm5 & 0x1F
                if name == "ror" and imm6_hi:
                    scalar |= 32
                    funct6 = 0b010101
            else:
                scalar = imm5 - 32 if imm5 & 16 else imm5
            scalar &= (1 << sew) - 1
            field15 = imm5 & 0x1F
        else:
            scalar = rs1 & ((1 << sew) - 1)
            field15 = vs1
    check_group(name, form, vm, vs1, vs2, sew, (1 << lmul_code) if lmul_code < 4 else 1)
    insn = (
        (funct6 << 26)
        | (vm << 25)
        | (vs2 << 20)
        | (field15 << 15)
        | (f3 << 12)
        | (vd << 7)
        | 0b1010111
    )
    return EngineOp(
        kind="grp",
        name=name,
        form=form,
        sew=sew,
        lmul_code=lmul_code,
        vl=vl,
        vstart=vstart,
        vm=vm,
        vd=vd,
        vs1=vs1,
        vs2=vs2,
        scalar=scalar,
        rs1=rs1,
        insn=insn,
    )


def encode_vmacc_vv(
    sew: int, lmul_code: int, vl: int, vstart: int, vm: int, vd: int, vs1: int, vs2: int
) -> EngineOp:
    """Encode vmacc.vv (OPMVV, funct6=101101, funct3=010) for split i_int_valid."""
    lm = 2 ** (lmul_code if lmul_code < 4 else lmul_code - 8)
    check_reads(vm, (vs1, sew, lm), (vs2, sew, lm), (vd, sew, lm))
    insn = (
        (0b101101 << 26)
        | (vm << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (0b010 << 12)
        | (vd << 7)
        | 0b1010111
    )
    return EngineOp(
        kind="int",
        name="vmacc",
        form="vv",
        sew=sew,
        lmul_code=lmul_code,
        vl=vl,
        vstart=vstart,
        vm=vm,
        vd=vd,
        vs1=vs1,
        vs2=vs2,
        scalar=0,
        rs1=0,
        insn=insn,
    )


def encode_vwmacc_vv(
    sew: int, lmul_code: int, vl: int, vstart: int, vm: int, vd: int, vs1: int, vs2: int
) -> EngineOp:
    """Encode vwmacc.vv (OPMVV, funct6=111101, funct3=010) for split i_int_valid."""
    lm = 2 ** (lmul_code if lmul_code < 4 else lmul_code - 8)
    check_reads(vm, (vs1, sew, lm), (vs2, sew, lm), (vd, sew * 2, lm * 2))
    insn = (
        (0b111101 << 26)
        | (vm << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (0b010 << 12)
        | (vd << 7)
        | 0b1010111
    )
    return EngineOp(
        kind="int",
        name="vwmacc",
        form="vv",
        sew=sew,
        lmul_code=lmul_code,
        vl=vl,
        vstart=vstart,
        vm=vm,
        vd=vd,
        vs1=vs1,
        vs2=vs2,
        scalar=0,
        rs1=0,
        insn=insn,
    )


def encode_crypto(name: str, sew: int, vl: int, vstart: int = 0) -> EngineOp:
    """Encode a crypto instruction with separate m8 source and destination groups."""
    _, f6, sub, f3, opcode = next(spec for spec in SPECS if spec[0] == name)
    field = 24 if sub is None else sub
    insn = f6 << 26 | 1 << 25 | 8 << 20 | field << 15 | f3 << 12 | 16 << 7 | opcode
    return EngineOp("crypto", name, "vv", sew, 3, vl, vstart, 1, 16, 24, 8, 0, 0, insn)


def apply_model(model: Model, op: EngineOp) -> None:
    """Apply group-ALU, integer and crypto instructions to the architectural model."""
    if op.kind == "crypto":
        execute_crypto(
            model,
            op.name,
            op.sew,
            op.vl,
            op.vstart,
            op.vm,
            op.vd,
            op.vs2,
            op.vs1,
            op.scalar,
            op.insn >> 26,
            op.insn >> 12 & 7,
            op.insn >> 15 & 31,
        )
        return
    if op.kind == "grp":
        model.execute(
            op.name,
            op.form,
            op.sew,
            op.vl,
            op.vstart,
            op.vm,
            op.vd,
            op.vs1,
            op.vs2,
            op.scalar,
        )
        return
    v0 = model.regs[0]
    if op.name == "vmacc":
        mask = (1 << op.sew) - 1
        updates = []
        for i in range(op.vstart, op.vl):
            if op.vm or ((v0 >> i) & 1):
                a = model.elem(op.vs2, i, op.sew)
                b = model.elem(op.vs1, i, op.sew)
                acc = model.elem(op.vd, i, op.sew)
                updates.append((i, (acc + a * b) & mask))
        for i, val in updates:
            model.set_elem(op.vd, i, op.sew, val)
        return
    assert op.name == "vwmacc"
    dsew = 2 * op.sew
    dmask = (1 << dsew) - 1
    sign_bit = 1 << (op.sew - 1)
    updates = []
    for i in range(op.vstart, op.vl):
        if op.vm or ((v0 >> i) & 1):
            a = model.elem(op.vs2, i, op.sew)
            b = model.elem(op.vs1, i, op.sew)
            sa = a - (1 << op.sew) if (a & sign_bit) else a
            sb = b - (1 << op.sew) if (b & sign_bit) else b
            acc = model.elem(op.vd, i, dsew)
            updates.append((i, (acc + sa * sb) & dmask))
    for i, val in updates:
        model.set_elem(op.vd, i, dsew, val)


def group_regs(base: int, op: EngineOp) -> int:
    """Return the register mask of one operand group of op."""
    groups = 1 << op.lmul_code if op.lmul_code < 4 else 1
    return sum(1 << ((base + g) & 31) for g in range(groups))


def read_mask(op: EngineOp) -> int:
    """Return the registers a group-ALU op reads, as vec_unit reserves them."""
    mask = 0
    if op.name != "mv":
        mask |= group_regs(op.vs2, op)
    if op.form == "vv" and op.name not in UNARY_TO_CODE:
        mask |= group_regs(op.vs1, op)
    if op.vm == 0:
        mask |= 1
    if op.name.startswith("ms"):
        mask |= 1 << op.vd
    return mask


async def reset_engine(dut: Any) -> None:
    """Reset the engine with the memory-side write port idle."""
    for sig in (
        "i_valid",
        "i_int_valid",
        "i_fp_valid",
        "i_fp_prepare",
        "i_frm",
        "i_vxrm",
        "i_crypto_valid",
        "i_insn",
        "i_vsew",
        "i_vlmul",
        "i_vl",
        "i_vstart",
        "i_rs1",
        "i_rd_mask",
        "i_xr_addr",
        "i_xw_addr",
        "i_xw_data",
        "i_xw_be",
    ):
        getattr(dut, sig).value = 0
    start_clock_in_reset(dut, 2, i_rst=1, i_xw_en=0)
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


async def reset_and_load(dut: Any, vlen: int, rng: random.Random) -> Model:
    """Reset vec_engine and populate all 32 vector registers with random values."""
    await reset_engine(dut)
    model = Model(vlen)
    full_be = (1 << (vlen // 8)) - 1
    for r in range(32):
        val = rng.getrandbits(vlen)
        model.regs[r] = val
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = r
        dut.i_xw_data.value = val
        dut.i_xw_be.value = full_be
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0
    await FallingEdge(dut.i_clk)
    return model


async def run_burst(
    dut: Any, model: Model, ops: list[EngineOp], label: str
) -> tuple[int, int, int]:
    """Stream ops back to back using SPLIT_ISSUE handshakes, then verify all 32 regs."""
    sew_code = {8: 0, 16: 1, 32: 2, 64: 3}
    overlapped = 0
    stalls = 0
    cycles = 0
    issued_aux = False

    idx = 0
    # The read reservation of the instruction the sequencer holds; the engine
    # itself asserts that every group read falls inside it.
    held_mask = 0
    while idx < len(ops):
        assert int(dut.o_unsupported.value) == 0, f"{label}: unexpected o_unsupported"
        rd = int(dut.o_rd_mask.value)
        assert rd in (0, held_mask), f"{label}: o_rd_mask {rd:#x}, held {held_mask:#x}"
        op = ops[idx]
        can_issue = False
        if op.kind == "grp":
            can_issue = (not issued_aux) and bool(int(dut.o_grp_ready.value))
        else:
            can_issue = (not issued_aux) and bool(int(dut.o_idle.value))

        if can_issue:
            if not int(dut.o_idle.value):
                overlapped += 1
            dut.i_valid.value = 1 if op.kind == "grp" else 0
            dut.i_int_valid.value = 1 if op.kind == "int" else 0
            dut.i_crypto_valid.value = 1 if op.kind == "crypto" else 0
            dut.i_insn.value = op.insn
            dut.i_vsew.value = sew_code[op.sew]
            dut.i_vlmul.value = op.lmul_code
            dut.i_vl.value = op.vl
            dut.i_vstart.value = op.vstart
            dut.i_rs1.value = op.rs1
            dut.i_rd_mask.value = read_mask(op) if op.kind == "grp" else 0
            if op.kind == "grp":
                held_mask = read_mask(op)
            apply_model(model, op)
            issued_aux = op.kind != "grp"
            idx += 1
        else:
            dut.i_valid.value = 0
            dut.i_int_valid.value = 0
            dut.i_crypto_valid.value = 0
            issued_aux = False
            stalls += 1

        await FallingEdge(dut.i_clk)
        cycles += 1
        assert cycles < 4000, f"{label}: stalled at op {idx}/{len(ops)}"

    dut.i_valid.value = 0
    dut.i_int_valid.value = 0
    dut.i_crypto_valid.value = 0

    for _ in range(2000):
        assert int(dut.o_unsupported.value) == 0, (
            f"{label}: unexpected o_unsupported during drain"
        )
        if int(dut.o_idle.value) and not issued_aux:
            break
        issued_aux = False
        await FallingEdge(dut.i_clk)
        cycles += 1
    else:
        raise AssertionError(f"{label}: engine did not return to o_idle")

    assert int(dut.o_wr_mask.value) == 0, (
        f"{label}: o_wr_mask {int(dut.o_wr_mask.value):#x} non-zero while o_idle"
    )
    assert int(dut.o_rd_mask.value) == 0, (
        f"{label}: o_rd_mask {int(dut.o_rd_mask.value):#x} non-zero while o_idle"
    )

    for r in range(32):
        dut.i_xr_addr.value = r
        await FallingEdge(dut.i_clk)
        got = int(dut.o_xr_data.value)
        if got != model.regs[r]:
            raise AssertionError(f"{label}: v{r} got {got:#x}, want {model.regs[r]:#x}")
    return overlapped, stalls, cycles


def rand_grp_op(rng: random.Random, vlen: int, narrow_pool: bool) -> EngineOp:
    """Build one legal random group-ALU op; narrow_pool biases toward RAW hazards."""
    funct6 = rng.choice(list(OPS) + [0b010010] * 2)
    sew = 8 << rng.randrange(4)
    lmul_code = rng.choice(
        [0, 0, 1, 2, 3, 5, 6, 7] if narrow_pool else [0, 1, 2, 3, 5, 6, 7]
    )
    lmul = 1 << lmul_code if lmul_code < 4 else 1
    frac = {5: 8, 6: 4, 7: 2}.get(lmul_code, 1)
    if sew * frac > 64:
        lmul_code, frac = 0, 1
    vlmax = (vlen // sew) * lmul // frac
    vl = rng.choice([vlmax, rng.randrange(vlmax + 1), min(4, vlmax), 1, 0])
    vstart = rng.randrange(vl + 1) if rng.random() < 0.15 else 0
    vm = rng.getrandbits(1)

    if funct6 == 0b010010:
        name = UNARY[rng.choice(list(UNARY))]
        form = "vv"
    else:
        name, forms = OPS[funct6]
        form = rng.choice(forms.split())
        if funct6 == 0b010111:
            name = "merge" if vm == 0 else "mv"

    groups = lmul
    reg_limit = 8 if (narrow_pool and groups <= 4) else 32
    slots = max(1, reg_limit // groups)
    vs2 = rng.randrange(1 - vm, slots) * groups
    vs1 = rng.randrange(32) if form == "vx" else rng.randrange(1 - vm, slots) * groups
    if name.startswith("ms"):
        # Include v0 as a legal compare destination to stress v0 MWR hazards.
        vd = rng.randrange(reg_limit)
        while vs2 < vd < vs2 + groups or (form == "vv" and vs1 < vd < vs1 + groups):
            vd = rng.randrange(reg_limit)
    else:
        # Allow v0 as destination when unmasked to stress v0 RAW hazards.
        start_slot = 0 if (vm == 1 and name != "merge" and groups == 1) else 1
        if start_slot >= slots:
            start_slot = 0
        vd = rng.randrange(start_slot, slots) * groups
    if name == "mv":
        vs2 = 0
        vm = 1
    return encode_grp_op(
        name=name,
        form=form,
        sew=sew,
        lmul_code=lmul_code,
        vl=vl,
        vstart=vstart,
        vm=vm,
        vd=vd,
        vs1=vs1,
        vs2=vs2,
        rs1=rng.getrandbits(64),
        imm5=rng.getrandbits(5),
        imm6_hi=rng.getrandbits(1),
    )


@cocotb.test(stage=-1)
async def first_equal_reads(dut: Any) -> None:
    """Check equal-source identities before the bench loads register values."""
    vlen = len(dut.o_xr_data)
    power_up_rows = memory_writer_rows(dut)
    await reset_engine(dut)
    assert memory_writer_rows(dut) == power_up_rows, "memory-side write during startup"
    full = (1 << vlen) - 1
    signs = sum(1 << bit for bit in range(31, vlen, 32))
    # For each operation the selected bits must be zero for every input.
    # vnmsac computes vd - vs2 * 1, and vghsh multiplies (vd XOR vs1) by vs2.
    # The square of a binary polynomial has only even powers.
    cases = (
        # name, issue, funct6, funct3, sew, vd, vs2, vs1/rs1, checked bits
        ("vxor.vv", dut.i_valid, 0x0B, 0, 8, 0, 0, 0, full),
        ("vsub.vv", dut.i_valid, 0x02, 0, 32, 1, 2, 2, full),
        ("vssub.vv", dut.i_int_valid, 0x23, 0, 8, 3, 4, 4, full),
        ("vnmsac.vx", dut.i_int_valid, 0x2F, 6, 32, 5, 5, 1, full),
        ("vfsgnjx.vv", dut.i_fp_valid, 0x0A, 1, 32, 6, 7, 7, signs),
        ("vmflt.vv", dut.i_fp_valid, 0x1B, 1, 32, 8, 9, 9, (1 << (vlen // 32)) - 1),
        ("vclmul.vv", dut.i_crypto_valid, 0x0C, 2, 64, 10, 11, 11, full // 3 * 2),
        ("vghsh.vv", dut.i_crypto_valid, 0x2C, 2, 32, 12, 13, 12, full),
    )

    async def execute(
        name: str,
        issue: Any,
        f6: int,
        f3: int,
        sew: int,
        vd: int,
        vs2: int,
        vs1: int,
        *,
        vl: int | None = None,
    ) -> int:
        assert int(dut.o_idle.value)
        opcode = 0x77 if name == "vghsh.vv" else 0x57
        dut.i_insn.value = (
            f6 << 26 | 1 << 25 | vs2 << 20 | vs1 << 15 | f3 << 12 | vd << 7 | opcode
        )
        dut.i_rs1.value = int(name == "vnmsac.vx")
        dut.i_vsew.value = {8: 0, 32: 2, 64: 3}[sew]
        dut.i_vl.value = vlen // sew if vl is None else vl
        dut.i_xr_addr.value = vd
        issue.value = 1
        await FallingEdge(dut.i_clk)
        issue.value = 0
        sat = 0
        for cycles in range(2000):
            assert not int(dut.o_unsupported.value), name
            sat |= int(dut.o_sat.value)
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"{name} did not finish")
        assert cycles, f"{name} did not issue"
        await FallingEdge(dut.i_clk)  # Read after the last write edge.
        value = int(dut.o_xr_data.value)
        dut._log.info(f"{name} busy={cycles} v{vd}={value:#x} sat={sat}")
        assert not sat, name
        return value

    for name, issue, f6, f3, sew, vd, vs2, vs1, mask in cases:
        value = await execute(name, issue, f6, f3, sew, vd, vs2, vs1)
        assert not (value & mask), name

    # v15 has never been written. Take two vs2 snapshots, clear just its
    # low byte and read it again on vs1. No initial tail value is assumed.
    slide = await execute("vslideup.vi", dut.i_int_valid, 0x0E, 3, 8, 16, 15, 0)
    add = await execute("vadd.vx", dut.i_valid, 0, 4, 8, 17, 15, 0)
    partial = await execute("vmv.v.i", dut.i_valid, 0x17, 3, 8, 15, 0, 0, vl=1)
    move = await execute("vmv.v.v", dut.i_valid, 0x17, 0, 8, 18, 0, 15)
    assert slide == add
    assert move == (add & ~0xFF)
    assert partial == move


@cocotb.test()
async def test_vec_engine_split_directed(dut: Any) -> None:
    """Directed split-issue back-to-back hazard, chaining, skip, v0 and aux tests."""
    vlen = len(dut.o_xr_data)
    epr32 = vlen // 32
    rng = random.Random(9001 + vlen)
    model = await reset_and_load(dut, vlen, rng)

    # 1. Independent back-to-back stream proves o_grp_ready streams at 1 op/cycle.
    indep = [
        encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 1 + i, 16 + i, 24 + i)
        for i in range(8)
    ]
    ov, st, cyc = await run_burst(dut, model, indep, "indep_stream")
    assert ov == 7, f"expected 7 overlapped issues in 8 independent ops, got {ov}"
    assert st == 0, f"expected 0 stall cycles for independent ops, got {st}"
    assert cyc < 20, f"expected pipelined completion (<20 cycles), took {cyc}"

    # 2. RAW distances 0..5 on vs2 and vs1 (hits R1, E0, E1, E2, W and clean).
    raw_ops: list[EngineOp] = []
    for dist in range(6):
        raw_ops.append(encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 2, 10, 11))
        for pad in range(dist):
            raw_ops.append(
                encode_grp_op("xor", "vv", 32, 0, epr32, 0, 1, 20 + pad, 12, 13)
            )
        # Read v2 on vs2, then immediately on vs1.
        raw_ops.append(encode_grp_op("sub", "vv", 32, 0, epr32, 0, 1, 3, 14, 2))
        raw_ops.append(encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 4, 3, 15))
    ov, st, _ = await run_burst(dut, model, raw_ops, "raw_distances")
    assert ov > 0 and st > 0, (
        f"raw_distances must exercise both overlap ({ov}) and stalls ({st})"
    )

    # 3. Multi-group LMUL=4 chaining + skip-beyond-vl + vl=0 interleaved.
    lmul4_ops = [
        encode_grp_op("add", "vv", 32, 2, 4 * epr32, 0, 1, 4, 8, 12),
        encode_grp_op("xor", "vv", 32, 2, 4 * epr32, 0, 1, 16, 4, 20),
        # Skip groups beyond vl=2 at m8, followed by full m4 consumer reading v8..v11.
        encode_grp_op("sub", "vv", 32, 3, 2, 0, 1, 8, 16, 24),
        encode_grp_op("or", "vv", 32, 2, 4 * epr32, 0, 1, 24, 8, 16),
        # Zero-body op interleaved between active writers/readers.
        encode_grp_op("add", "vv", 32, 2, 0, 0, 1, 8, 16, 24),
        encode_grp_op("and", "vv", 32, 2, 4 * epr32, 0, 1, 28, 24, 8),
    ]
    ov, st, _ = await run_burst(dut, model, lmul4_ops, "lmul4_chain_skip")
    assert ov > 0 and st > 0

    # 4. v0 and old-vd compare RAW distances 0..5 (covers R1..W and MWR).
    v0_ops: list[EngineOp] = []
    for dist in range(6):
        # Producer writes v0, followed by `dist` independent pads, then masked add + vmerge.
        v0_ops.append(encode_grp_op("xor", "vv", 32, 0, epr32, 0, 1, 0, 6, 7))
        for pad in range(dist):
            v0_ops.append(
                encode_grp_op("or", "vv", 32, 0, epr32, 0, 1, 20 + pad, 10, 11)
            )
        v0_ops.append(encode_grp_op("add", "vv", 32, 0, epr32, 0, 0, 5, 8, 9))
        v0_ops.append(encode_grp_op("merge", "vv", 32, 0, epr32, 0, 0, 6, 12, 13))
        # Producer writes v7, followed by `dist` pads, then compare reads old v7.
        v0_ops.append(encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 7, 14, 15))
        for pad in range(dist):
            v0_ops.append(
                encode_grp_op("sub", "vv", 32, 0, epr32, 0, 1, 20 + pad, 16, 17)
            )
        v0_ops.append(encode_grp_op("mseq", "vv", 32, 0, epr32, 0, 1, 7, 8, 9))
        v0_ops.append(encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 18, 7, 10))
    # Compare writes v0 directly, then masked op + vmerge read v0.
    v0_ops.extend(
        [
            encode_grp_op("mslt", "vv", 32, 1, 2 * epr32, 0, 1, 0, 8, 10),
            encode_grp_op("sub", "vv", 32, 1, 2 * epr32, 0, 0, 12, 14, 16),
            encode_grp_op("merge", "vi", 32, 0, epr32, 0, 0, 18, 0, 19, imm5=7),
        ]
    )
    await run_burst(dut, model, v0_ops, "v0_and_compare_hazards")

    # Independent one-register compares start four cycles apart. At
    # steady state the next compare seeds its mask on the older MWR.
    stream = [
        encode_grp_op("mslt", "vv", 32, 0, epr32 - 1, 0, 1, r, 8, 12)
        for r in (1, 2, 3, 4, 1, 2, 3, 4)
    ]
    ov, stalls, _ = await run_burst(dut, model, stream, "compare_interval")
    assert ov == len(stream) - 1
    assert stalls == 3 * (len(stream) - 1), stalls

    # The two earlier read opportunities still wait on a compare if
    # either source, the mask or a partially overwritten vd needs it.
    raw = [
        encode_grp_op("mseq", "vv", 32, 0, epr32, 0, 1, 1, 8, 8),
        encode_grp_op("mslt", "vv", 32, 0, epr32, 1, 1, 1, 8, 12),
        encode_grp_op("xor", "vv", 32, 0, epr32, 0, 1, 16, 1, 8),
        encode_grp_op("mseq", "vv", 32, 0, epr32, 0, 1, 2, 16, 8),
        encode_grp_op("xor", "vv", 32, 0, epr32, 0, 1, 17, 8, 2),
        encode_grp_op("mseq", "vv", 32, 0, epr32, 0, 1, 0, 17, 17),
        encode_grp_op("xor", "vv", 32, 0, epr32, 0, 0, 18, 12, 8),
    ]
    await run_burst(dut, model, raw, "compare_early_raw")

    # The next setup can coincide with the previous compare's last E1.
    # Read old vd again with a short masked body, then read the new v0.
    cmps = [
        encode_grp_op("mslt", "vv", 32, 2, 4 * epr32, 0, 1, r, 8, 12)
        for r in (1, 2, 3, 0)
    ]
    cmps.extend(
        [
            encode_grp_op("mseq", "vv", 32, 2, 3 * epr32 - 1, 1, 0, 3, 8, 12),
            encode_grp_op("mslt", "vv", 32, 2, 4 * epr32 - 1, 0, 0, 3, 12, 8),
            encode_grp_op("xor", "vv", 32, 2, 4 * epr32, 0, 0, 16, 20, 24),
        ]
    )
    ov, _, _ = await run_burst(dut, model, cmps, "compare_writeback")
    assert ov == len(cmps) - 1, "compare setup waited for idle"

    # 5. Zvbb unary vs2->r_vs1 hazard, VI_MV (vs2 ignored), and split i_int_valid
    #    handoff (single-beat, multi-beat, and widening vwmacc at m1 and m2).
    mixed_ops = [
        encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 0, 1, 2),
        # vmv.v.x encodes vs2=0; should not falsely stall or misread while v0 writes.
        encode_grp_op("mv", "vx", 32, 0, epr32, 0, 1, 3, 13, 0, rs1=0x123456789ABCDEF0),
        # Unary Zvbb consumes v3 (just written by mv).
        encode_grp_op("rev8", "vv", 32, 0, epr32, 0, 1, 5, 0, 3),
        encode_grp_op("clz", "vv", 32, 0, epr32, 0, 1, 6, 0, 5),
        # Split i_int_valid vmacc.vv (partial beat, full reg, and LMUL=2).
        encode_vmacc_vv(32, 0, min(3, epr32), 0, 1, 7, 5, 6),
        encode_vmacc_vv(32, 0, epr32, 0, 1, 7, 5, 6),
        encode_vmacc_vv(32, 1, 2 * epr32 - 1, 0, 0, 10, 12, 14),
        # Widening vwmacc.vv: single-beat (<=64b), two-beat (<=128b), and full m1/m2.
        encode_vwmacc_vv(32, 0, min(2, epr32), 0, 1, 16, 5, 6),
        encode_vwmacc_vv(32, 0, min(4, epr32), 0, 1, 16, 5, 6),
        encode_vwmacc_vv(32, 0, epr32, 0, 1, 18, 5, 6),
        encode_vwmacc_vv(32, 1, 2 * epr32, 0, 0, 20, 12, 14),
        encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 8, 16, 17),
        encode_grp_op("xor", "vv", 32, 0, epr32, 0, 1, 9, 18, 19),
    ]
    await run_burst(dut, model, mixed_ops, "unary_mv_and_int_handoff")
    await run_burst(
        dut,
        model,
        [
            encode_grp_op("mv", "vx", 32, 0, epr32, 0, 1, 23, 0, 0),
            encode_grp_op(
                "add", "vx", 32, 3, 8 * epr32, 0, 1, 8, 31, 16, rs1=0x8215379480730259
            ),
        ],
        "x0_and_unaligned_scalar",
    )
    # Reuse the same source image with unrelated values on the unused
    # scalar port. Exercise signed -13 and unsigned rotate amount 51.
    for name in ("add", "ror"):
        for poison in (0x0123456789ABCDEF, 0xFEDCBA9876543210):
            await run_burst(
                dut,
                model,
                [
                    encode_grp_op(
                        name,
                        "vi",
                        64,
                        0,
                        vlen // 64,
                        0,
                        1,
                        4,
                        0,
                        10,
                        imm5=19,
                        imm6_hi=int(name == "ror"),
                        rs1=poison,
                    ),
                ],
                f"{name}.vi poison={poison:#x}",
            )
    # 6. Hand the shared VRF ports from ALU producers to every crypto family
    # and back to consumers of the active result, including its second register.
    for name, sew in (
        ("EM", 32),
        ("GHSH", 32),
        ("GMUL", 32),
        ("MS", 32),
        ("MS", 64),
        ("CH", 64),
        ("CL", 64),
        ("clmul", 64),
        ("clmulh", 64),
    ):
        epr = vlen // sew
        first = 16 + 4 * sew // vlen
        last = 16 + (8 * sew - 1) // vlen
        ops = [
            encode_grp_op("xor", "vv", sew, 3, 8 * epr, 0, 1, 8, 24, 16),
            encode_crypto(name, sew, 12, 4),
            encode_grp_op("add", "vv", sew, 3, 8 * epr, 0, 1, 24, 16, 8),
            encode_vmacc_vv(sew, 0, epr, 0, 1, 4, last, first),
        ]
        _, stalls, _ = await run_burst(dut, model, ops, f"crypto_{name}_{sew}")
        assert stalls > 0, f"{name}: missing crypto handoff stalls"
    # Single SHA-256 groups use the initial VRF read and release the port at
    # their only write. Follow each with another crypto form and an ALU reader.
    for name in ("MS", "CH", "CL"):
        ops = [
            encode_grp_op("xor", "vv", 32, 3, 8 * epr32, 0, 1, 8, 24, 16),
            encode_crypto(name, 32, 4, 0),
            encode_crypto("MS", 64, 4, 0),
            encode_crypto(name, 32, 4, 0),
            encode_grp_op("add", "vv", 32, 0, epr32, 0, 1, 24, 16, 8),
            encode_vmacc_vv(32, 0, epr32, 0, 1, 4, 16, 24),
        ]
        await run_burst(dut, model, ops, f"single_sha256_{name}")
    dut._log.info(f"Directed split-issue suites passed at VLEN={vlen}")


@cocotb.test()
async def test_vec_engine_split_random(dut: Any) -> None:
    """Randomized back-to-back split-issue bursts against the reference model."""
    vlen = len(dut.o_xr_data)
    rng = random.Random(20400 + vlen)
    model = await reset_and_load(dut, vlen, rng)

    total_ops = 0
    total_overlapped = 0
    total_stalls = 0
    for burst_idx in range(40):
        narrow = (burst_idx % 2) == 0
        burst_len = rng.randint(12, 18)
        ops = [rand_grp_op(rng, vlen, narrow_pool=narrow) for _ in range(burst_len)]
        if burst_idx % 8 == 7:
            epr32 = vlen // 32
            ops.insert(
                burst_len // 2,
                encode_vmacc_vv(
                    32, 0, rng.randint(0, epr32), 0, rng.getrandbits(1), 5, 6, 7
                ),
            )
        ov, st, _ = await run_burst(dut, model, ops, f"rand_burst_{burst_idx}")
        total_ops += len(ops)
        total_overlapped += ov
        total_stalls += st

    assert total_overlapped > total_ops // 2, (
        f"expected frequent back-to-back overlap, got {total_overlapped}/{total_ops}"
    )
    assert total_stalls > 0, "expected RAW/compare stalls in randomized split bursts"
    dut._log.info(
        f"VLEN={vlen}: {total_ops} split-issue ops across 40 bursts matched model "
        f"({total_overlapped} overlapped, {total_stalls} stall cycles)"
    )


@cocotb.test()
async def test_mul_4x_late_z_bypass(dut: Any) -> None:
    """Check late accumulator forwarding, including changes of SEW and LMUL."""
    vlen = len(dut.o_xr_data)
    rng = random.Random(0x1A7E2 + vlen)
    model = await reset_and_load(dut, vlen, rng)
    sew_code = {8: 0, 16: 1, 32: 2, 64: 3}

    def signed_val(x: int, w: int) -> int:
        return x - (1 << w) if (x >> (w - 1)) & 1 else x

    def enc_opm(
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        rs1: int = 0,
    ) -> tuple[int, int, int, int, int, int, int, int, int, int, int]:
        insn = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        return (f6, f3, sew, lm_code, vl, vm, vd, vs2, vs1, rs1 & ((1 << 64) - 1), insn)

    def apply_int(spec: tuple[Any, ...]) -> None:
        f6, f3, sew, _lm, vl, vm, vd, vs2, vs1, rs1, _insn = spec
        v0 = model.regs[0]
        m = (1 << sew) - 1
        dm = (1 << (2 * sew)) - 1
        old = [r for r in model.regs]

        def get_e(reg: int, idx: int, w: int) -> int:
            epr = vlen // w
            return (old[reg + idx // epr] >> ((idx % epr) * w)) & ((1 << w) - 1)

        if f3 == 2 and f6 == 0x00:  # vredsum.vs
            if vl > 0:
                acc = get_e(vs1, 0, sew)
                for i in range(vl):
                    if vm or ((v0 >> i) & 1):
                        acc = (acc + get_e(vs2, i, sew)) & m
                model.set_elem(vd, 0, sew, acc)
            return
        if f3 == 0 and f6 == 0x27:  # vsmul.vv (rm=0 RNU)
            for i in range(vl):
                if vm or ((v0 >> i) & 1):
                    a = signed_val(get_e(vs2, i, sew), sew)
                    b = signed_val(get_e(vs1, i, sew), sew)
                    if a == -(1 << (sew - 1)) and b == -(1 << (sew - 1)):
                        res = (1 << (sew - 1)) - 1
                    else:
                        prod = a * b
                        shift = sew - 1
                        res = ((prod >> shift) + ((prod >> (shift - 1)) & 1)) & m
                    model.set_elem(vd, i, sew, res)
            return
        for i in range(vl):
            if not (vm or ((v0 >> i) & 1)):
                continue
            a = get_e(vs2, i, sew)
            b = (rs1 & m) if f3 == 6 else get_e(vs1, i, sew)
            if f6 == 0x25:  # vmul
                model.set_elem(vd, i, sew, (a * b) & m)
            elif f6 == 0x2D:  # vmacc
                c = get_e(vd, i, sew)
                model.set_elem(vd, i, sew, (c + a * b) & m)
            elif f6 == 0x2F:  # vnmsac
                c = get_e(vd, i, sew)
                model.set_elem(vd, i, sew, (c - a * b) & m)
            elif f6 == 0x29:  # vmadd: vd = (vd * vs1) + vs2
                c = get_e(vd, i, sew)
                model.set_elem(vd, i, sew, (c * b + a) & m)
            elif f6 == 0x2B:  # vnmsub: vd = -(vd * vs1) + vs2
                c = get_e(vd, i, sew)
                model.set_elem(vd, i, sew, (a - c * b) & m)
            elif f6 in (0x28, 0x2A, 0x2C, 0x2E):  # vdot4*
                c = get_e(vd, i, 32)
                sx = f6 in (0x2A, 0x2C)
                sy = f6 in (0x2C, 0x2E)
                tot = c
                for j in range(4):
                    ba = (a >> (8 * j)) & 0xFF
                    bb = (b >> (8 * j)) & 0xFF
                    pa = signed_val(ba, 8) if sx else ba
                    pb = signed_val(bb, 8) if sy else bb
                    tot = (tot + pa * pb) & 0xFFFFFFFF
                model.set_elem(vd, i, 32, tot)
            elif f6 in (0x38, 0x3B):  # vwmul / vwmulu
                sa = signed_val(a, sew) if f6 == 0x3B else a
                sb = signed_val(b, sew) if f6 == 0x3B else b
                model.set_elem(vd, i, 2 * sew, (sa * sb) & dm)
            elif f6 in (0x3C, 0x3D, 0x3E, 0x3F):  # vwmacc*
                c = get_e(vd, i, 2 * sew)
                sa = signed_val(a, sew) if f6 in (0x3D, 0x3E) else a
                sb = signed_val(b, sew) if f6 in (0x3D, 0x3F) else b
                model.set_elem(vd, i, 2 * sew, (c + sa * sb) & dm)
            else:
                raise AssertionError(f"unsupported f6={f6:#x}")

    async def run_stream(
        seq: list[tuple[tuple[Any, ...], int, bool]], label: str
    ) -> int:
        """Issue int ops with (spec, extra_wait_cycles, wait_idle_before)."""
        byp_hits = 0
        for spec, extra_gap, wait_idle in seq:
            f6, f3, sew, lm_code, vl, vm, vd, vs2, vs1, rs1, insn = spec
            waited = 0
            while True:
                if wait_idle:
                    ready = bool(int(dut.o_idle.value))
                else:
                    ready = bool(
                        int(dut.o_idle.value)
                        or int(dut.o_int_stream_ready.value)
                        or int(dut.o_int_finishing.value)
                    )
                if ready:
                    if waited >= extra_gap:
                        break
                    waited += 1
                if int(dut.u_int_exec.mul_late_z_en.value):
                    byp_hits += 1
                await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 1
            dut.i_insn.value = insn
            dut.i_vsew.value = sew_code[sew]
            dut.i_vlmul.value = lm_code
            dut.i_vl.value = vl
            dut.i_vstart.value = 0
            dut.i_rs1.value = rs1
            dut.i_vxrm.value = 0
            apply_int(spec)
            await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 0
            if int(dut.u_int_exec.mul_late_z_en.value):
                byp_hits += 1
        for _ in range(400):
            if int(dut.u_int_exec.mul_late_z_en.value):
                byp_hits += 1
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"{label}: drain timeout")
        for r in range(32):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[r], (
                f"{label} v{r}: got={got:#x} exp={model.regs[r]:#x}"
            )
        return byp_hits

    epr32 = vlen // 32
    epr16 = vlen // 16
    mac_bypass = dot_bypass = 0

    # Match the old destination by byte even when the element boundaries
    # and group sizes change. A masked producer can update just part
    # of one consumer element.
    mixed_hits = 0
    for prod_sew, cons_sew in ((8, 32), (32, 8), (16, 64), (64, 16)):
        for prod_lm, cons_lm in ((0, 1), (1, 0)):
            for vm, trim in ((1, 0), (1, 1), (0, 1)):
                prod_vl = (vlen << prod_lm) // prod_sew - trim
                cons_vl = (vlen << cons_lm) // cons_sew
                prod = enc_opm(0x25, 2, prod_sew, prod_lm, prod_vl, vm, 8, 2, 4)
                cons = enc_opm(0x2D, 2, cons_sew, cons_lm, cons_vl, 1, 8, 16, 24)
                label = (
                    f"vmul{prod_sew} vl={prod_vl} vm={vm} vmacc{cons_sew} vl={cons_vl}"
                )
                hits = await run_stream([(prod, 0, True), (cons, 0, False)], label)
                if not trim:
                    assert hits, f"{label} missed late accumulator forwarding"
                mixed_hits += hits
    dut._log.info(f"Observed {mixed_hits} late forwards across element widths")

    # 1. Exact m1 short-chain distances (gaps 0..11):
    #    - Narrow m1: d=2..13 at VLEN=128/256/512 (one-beat PRE cannot hand off).
    #    - Widening m1: d=2..13 for full beats, d=4..15 for half beats
    #      (gap 9 hits d=11 for full beats, gap 7 for widening half beats).
    for gap in range(12):
        # Non-widening vmacc m1 (d = gap + 2)
        seq_macc = [
            (enc_opm(0x25, 2, 32, 0, epr32, 1, 8, 16, 24), 0, True),
            (enc_opm(0x2D, 2, 32, 0, epr32, 1, 8, 17, 25), gap, False),
            (enc_opm(0x2F, 2, 32, 0, epr32, 1, 8, 18, 26), gap, False),
        ]
        mac_bypass += await run_stream(seq_macc, f"m1_vmacc_gap{gap}")
        # Non-widening vdot4 m1
        seq_dot = [
            (enc_opm(0x2C, 2, 32, 0, epr32, 1, 8, 16, 24), 0, True),
            (
                enc_opm(0x2E, 6, 32, 0, epr32, 1, 8, 17, 0, rng.getrandbits(32)),
                gap,
                False,
            ),
            (enc_opm(0x28, 2, 32, 0, epr32, 1, 8, 18, 26), gap, False),
        ]
        dot_bypass += await run_stream(seq_dot, f"m1_vdot4_gap{gap}")
        # Widening vwmul -> vwmacc -> vwmaccsu (mf2/m1)
        seq_wide = [
            (enc_opm(0x3B, 2, 16, 0, epr16, 1, 8, 16, 24), 0, True),
            (enc_opm(0x3D, 2, 16, 0, epr16, 1, 8, 17, 25), gap, False),
            (enc_opm(0x3F, 2, 16, 0, epr16, 1, 8, 18, 26), gap, False),
        ]
        assert await run_stream(seq_wide, f"m1_vwmacc_gap{gap}") == 0

    assert mac_bypass > 0, "no late-z bypass in the MAC distance sweep"
    assert dot_bypass > 0, "no late-z bypass in the packed dot distance sweep"

    # 2. Back-to-back m1/m2/m4/m8 chains (2-deep and 3-deep vmul->vmacc->vmacc & vwmul->vwmacc->vwmacc)
    for lm_code, lm in ((0, 1), (1, 2), (2, 4), (3, 8)):
        vl32 = epr32 * lm
        seq_chain = [
            (enc_opm(0x25, 2, 32, lm_code, vl32, 1, 8, 16, 24), 0, True),
            (enc_opm(0x2D, 2, 32, lm_code, vl32, 1, 8, 16, 24), 0, False),
            (enc_opm(0x2C, 2, 32, lm_code, vl32, 1, 8, 16, 24), 0, False),
            (enc_opm(0x2F, 2, 32, lm_code, vl32, 1, 8, 16, 24), 0, False),
        ]
        await run_stream(seq_chain, f"chain_m{lm}_3deep")
        if lm <= 4:
            vl16 = epr16 * lm
            seq_wchain = [
                (enc_opm(0x3B, 2, 16, lm_code, vl16, 1, 8, 16, 24), 0, True),
                (enc_opm(0x3D, 2, 16, lm_code, vl16, 1, 8, 16, 24), 0, False),
                (enc_opm(0x3C, 2, 16, lm_code, vl16, 1, 8, 16, 24), 0, False),
                (
                    enc_opm(
                        0x3E, 6, 16, lm_code, vl16, 1, 8, 16, 0, rng.getrandbits(16)
                    ),
                    0,
                    False,
                ),
            ]
            await run_stream(seq_wchain, f"wchain_m{lm}_3deep")

    # 3. Masked partial-byte bypass across consecutive producers (alternating v0 masks!)
    model.regs[0] = int("55" * (vlen // 8), 16)
    dut.i_xw_en.value = 1
    dut.i_xw_addr.value = 0
    dut.i_xw_data.value = model.regs[0]
    dut.i_xw_be.value = (1 << (vlen // 8)) - 1
    await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0
    for sew in (8, 16, 32, 64):
        epr = vlen // sew
        seq_mask = [
            (enc_opm(0x25, 2, sew, 0, epr, 0, 8, 16, 24), 0, True),
            (enc_opm(0x2D, 2, sew, 0, epr, 0, 8, 17, 25), 0, False),
            (enc_opm(0x2F, 2, sew, 0, epr, 1, 8, 18, 26), 0, False),
            (enc_opm(0x2D, 2, sew, 0, epr, 0, 8, 19, 27), 0, False),
        ]
        await run_stream(seq_mask, f"masked_partial_e{sew}")
    # Masked partial-byte widening bypass
    seq_wmask = [
        (enc_opm(0x3B, 2, 16, 0, epr16, 0, 8, 16, 24), 0, True),
        (enc_opm(0x3D, 2, 16, 0, epr16, 0, 8, 17, 25), 0, False),
        (enc_opm(0x3D, 2, 16, 0, epr16, 1, 8, 18, 26), 0, False),
    ]
    await run_stream(seq_wmask, "masked_partial_wide")

    # 4. vmadd/vnmsub (swap_ac=1) non-bypass: producer writes v8, wait_idle, then
    #    also stream vmadd with unrelated vd while earlier v8 is in the bypass ring!
    seq_swap_ac = [
        (enc_opm(0x25, 2, 32, 0, epr32, 1, 8, 16, 24), 0, True),
        (enc_opm(0x29, 2, 32, 0, epr32, 1, 8, 17, 25), 0, True),
        (enc_opm(0x2B, 2, 32, 0, epr32, 1, 8, 18, 26), 0, True),
        # Producer writes v12, then immediately stream vmadd targeting v12 (wait_idle
        # because swap_ac cannot bypass vd into vs2, and also verify streaming vmadd
        # writing v12 right behind vmul writing v13 doesn't falsely bypass!)
        (enc_opm(0x25, 2, 32, 0, epr32, 1, 13, 16, 24), 0, True),
        (enc_opm(0x29, 2, 32, 0, epr32, 1, 12, 17, 25), 0, False),
        (enc_opm(0x2B, 2, 32, 0, epr32, 1, 12, 18, 26), 0, True),
    ]
    await run_stream(seq_swap_ac, "vmadd_vnmsub_non_bypass")

    # 5. Check that interleaved reductions and vsmul preserve the MAC input.
    seq_poison = [
        (enc_opm(0x25, 2, 32, 0, epr32, 1, 8, 16, 24), 0, True),
        # Reduction writes v8 after idle, then vmacc streams immediately on v9 then v8
        (enc_opm(0x00, 2, 32, 0, epr32, 1, 8, 17, 25), 0, True),
        (enc_opm(0x2D, 2, 32, 0, epr32, 1, 8, 18, 26), 0, True),
        # vmul v8 -> wait -> vsmul v8 -> wait -> vmacc v8 (verifies vsmul never poisons ring)
        (enc_opm(0x25, 2, 16, 0, epr16, 1, 8, 16, 24), 0, True),
        (enc_opm(0x27, 0, 16, 0, epr16, 1, 8, 17, 25), 0, True),
        (enc_opm(0x2D, 2, 16, 0, epr16, 1, 8, 18, 26), 0, True),
    ]
    await run_stream(seq_poison, "red_and_vsmul_non_poison")

    dut._log.info(
        "VLEN=%d late-z bypass enabled on %d MAC clocks and %d packed dot clocks",
        vlen,
        mac_bypass,
        dot_bypass,
    )


@cocotb.test()
async def test_mul_4x_d11_upper_refresh(dut: Any) -> None:
    """Check both halves at the ring boundary across narrow, wide and masked MACs."""
    vlen = len(dut.o_xr_data)
    rng = random.Random(0x512D11 + vlen)
    model = await reset_and_load(dut, vlen, rng)
    sew_code = {8: 0, 16: 1, 32: 2, 64: 3}
    full_be = (1 << (vlen // 8)) - 1

    async def write_reg(reg: int, val: int) -> None:
        model.regs[reg] = val
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = val
        dut.i_xw_be.value = full_be
        await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

    def splat(w: int, val: int) -> int:
        res = 0
        mask = (1 << w) - 1
        for i in range(vlen // w):
            res |= (val & mask) << (i * w)
        return res

    def signed_val(x: int, w: int) -> int:
        return x - (1 << w) if (x >> (w - 1)) & 1 else x

    def enc_opm(
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        rs1: int = 0,
    ) -> tuple[int, int, int, int, int, int, int, int, int, int, int]:
        insn = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        return (f6, f3, sew, lm_code, vl, vm, vd, vs2, vs1, rs1 & ((1 << 64) - 1), insn)

    def apply_op(spec: tuple[Any, ...]) -> None:
        f6, f3, sew, _lm, vl, vm, vd, vs2, vs1, rs1, _insn = spec
        v0 = model.regs[0]
        m = (1 << sew) - 1
        dm = (1 << (2 * sew)) - 1
        old = [r for r in model.regs]

        def get_e(reg: int, idx: int, w: int) -> int:
            epr = vlen // w
            return (old[reg + idx // epr] >> ((idx % epr) * w)) & ((1 << w) - 1)

        for i in range(vl):
            if not (vm or ((v0 >> i) & 1)):
                continue
            a = get_e(vs2, i, sew)
            b = (rs1 & m) if f3 == 6 else get_e(vs1, i, sew)
            if f6 == 0x25:
                model.set_elem(vd, i, sew, (a * b) & m)
            elif f6 == 0x2D:
                model.set_elem(vd, i, sew, (get_e(vd, i, sew) + a * b) & m)
            elif f6 == 0x2F:
                model.set_elem(vd, i, sew, (get_e(vd, i, sew) - a * b) & m)
            elif f6 == 0x2C:
                tot = get_e(vd, i, 32)
                for j in range(4):
                    pa = signed_val((a >> (8 * j)) & 0xFF, 8)
                    pb = signed_val((b >> (8 * j)) & 0xFF, 8)
                    tot = (tot + pa * pb) & 0xFFFFFFFF
                model.set_elem(vd, i, 32, tot)
            elif f6 == 0x3B:
                model.set_elem(
                    vd, i, 2 * sew, (signed_val(a, sew) * signed_val(b, sew)) & dm
                )
            elif f6 in (0x3D, 0x3F):
                c = get_e(vd, i, 2 * sew)
                sa = signed_val(a, sew) if f6 == 0x3D else a
                sb = signed_val(b, sew)
                model.set_elem(vd, i, 2 * sew, (c + sa * sb) & dm)
            else:
                raise AssertionError(f"unsupported f6={f6:#x}")

    async def run_checked(
        seq: list[tuple[tuple[Any, ...], int, bool]], label: str
    ) -> None:
        for spec, extra_gap, wait_idle in seq:
            _f6, _f3, sew, lm_code, vl, _vm, _vd, _vs2, _vs1, rs1, insn = spec
            waited = 0
            while True:
                ready = bool(
                    int(dut.o_idle.value)
                    if wait_idle
                    else (
                        int(dut.o_idle.value)
                        or int(dut.o_int_stream_ready.value)
                        or int(dut.o_int_finishing.value)
                    )
                )
                if ready:
                    if waited >= extra_gap:
                        break
                    waited += 1
                await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 1
            dut.i_insn.value = insn
            dut.i_vsew.value = sew_code[sew]
            dut.i_vlmul.value = lm_code
            dut.i_vl.value = vl
            dut.i_vstart.value = 0
            dut.i_rs1.value = rs1
            dut.i_vxrm.value = 0
            apply_op(spec)
            await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 0
        for _ in range(400):
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"{label}: drain timeout")
        for r in range(32):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[r], (
                f"{label} v{r}: got={got:#x} exp={model.regs[r]:#x}"
            )

    epr32 = vlen // 32
    epr16 = vlen // 16

    # 1. VLEN 512 e32 m8 vl=88 spans six full beats or eleven half beats.
    #    Two consecutive unmasked vmacc.vv v8, v16, v24 (0xb7882457): every active element must be 2.
    for r in range(8, 16):
        await write_reg(r, 0)
    for r in range(16, 32):
        await write_reg(r, splat(32, 1))
    vl_narrow_11 = min(88, 8 * epr32)
    vmacc_11 = enc_opm(0x2D, 2, 32, 3, vl_narrow_11, 1, 8, 24, 16)
    await run_checked(
        [(vmacc_11, 0, True), (vmacc_11, 0, False)], "exact_e32_m8_vl88_vmacc"
    )

    # 2. VLEN 512 e16 m4 vl=88 spans six full or eleven half destination beats.
    #    Two consecutive unmasked vwmacc.vv v8, v16, v24 (0xf7882457): every active element must be 2.
    for r in range(8, 16):
        await write_reg(r, 0)
    for r in range(16, 32):
        await write_reg(r, splat(16, 1))
    vl_wide_11 = min(88, 4 * epr16)
    vwmacc_11 = enc_opm(0x3D, 2, 16, 2, vl_wide_11, 1, 8, 24, 16)
    await run_checked(
        [(vwmacc_11, 0, True), (vwmacc_11, 0, False)], "exact_e16_m4_vl88_vwmacc"
    )

    # 3. Masked and mixed chains spanning d=10..12 in the half-width build.
    await write_reg(0, int("A5" * (vlen // 8), 16))
    for r in range(1, 32):
        await write_reg(r, rng.getrandbits(vlen))
    for vl_n in (min(80, 8 * epr32), min(88, 8 * epr32), min(96, 8 * epr32)):
        await run_checked(
            [
                (enc_opm(0x25, 2, 32, 3, vl_n, 0, 8, 24, 16), 0, True),
                (enc_opm(0x2D, 2, 32, 3, vl_n, 1, 8, 24, 16), 0, False),
                (enc_opm(0x2C, 2, 32, 3, vl_n, 0, 8, 24, 16), 0, False),
                (enc_opm(0x2F, 2, 32, 3, vl_n, 1, 8, 24, 16), 0, False),
            ],
            f"mixed_masked_narrow_vl{vl_n}",
        )
    for vl_w in (min(80, 4 * epr16), min(88, 4 * epr16), min(96, 4 * epr16)):
        await run_checked(
            [
                (enc_opm(0x3B, 2, 16, 2, vl_w, 0, 8, 24, 16), 0, True),
                (enc_opm(0x3D, 2, 16, 2, vl_w, 1, 8, 24, 16), 0, False),
                (enc_opm(0x3F, 2, 16, 2, vl_w, 0, 8, 24, 16), 0, False),
            ],
            f"mixed_masked_wide_vl{vl_w}",
        )
    # Sweep through distances 10, 11 and 12 at either beat width.
    for gap in (6, 7, 8, 9, 10):
        await run_checked(
            [
                (enc_opm(0x25, 2, 32, 0, epr32, 1, 8, 16, 24), 0, True),
                (enc_opm(0x2D, 2, 32, 0, epr32, 0, 8, 17, 25), gap, False),
                (enc_opm(0x2D, 2, 32, 0, epr32, 1, 8, 18, 26), gap, False),
            ],
            f"m1_narrow_masked_gap{gap}",
        )
        await run_checked(
            [
                (enc_opm(0x3B, 2, 16, 0, epr16, 1, 8, 16, 24), 0, True),
                (enc_opm(0x3D, 2, 16, 0, epr16, 0, 8, 17, 25), gap, False),
                (enc_opm(0x3F, 2, 16, 0, epr16, 1, 8, 18, 26), gap, False),
            ],
            f"m1_wide_masked_gap{gap}",
        )

    dut._log.info("test_mul_4x_d11_upper_refresh VLEN=%d PASSED", vlen)


@cocotb.test()
async def test_mul_4x_wide_waw_overwrite(dut: Any) -> None:
    """Check wide WAW overwrite and distance-one forwarding to both MAC widths."""
    vlen = len(dut.o_xr_data)
    rng = random.Random(0x5A17 + vlen)
    model = await reset_and_load(dut, vlen, rng)
    sew_code = {8: 0, 16: 1, 32: 2, 64: 3}

    async def write_reg(reg: int, val: int) -> None:
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = val
        dut.i_xw_be.value = (1 << (vlen // 8)) - 1
        await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0
        model.regs[reg] = val

    def splat(w: int, val: int) -> int:
        out = 0
        mask = (1 << w) - 1
        for i in range(vlen // w):
            out |= (val & mask) << (i * w)
        return out

    def signed_val(x: int, w: int) -> int:
        return x - (1 << w) if (x >> (w - 1)) & 1 else x

    def enc_opm(
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
    ) -> tuple[int, int, int, int, int, int, int, int, int, int]:
        insn = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        return (f6, f3, sew, lm_code, vl, vm, vd, vs2, vs1, insn)

    def apply_op(spec: tuple[Any, ...]) -> None:
        f6, _f3, sew, _lm, vl, vm, vd, vs2, vs1, _insn = spec
        v0 = model.regs[0]
        m = (1 << sew) - 1
        dm = (1 << (2 * sew)) - 1
        old = [r for r in model.regs]

        def get_e(reg: int, idx: int, w: int) -> int:
            epr = vlen // w
            return (old[reg + idx // epr] >> ((idx % epr) * w)) & ((1 << w) - 1)

        for i in range(vl):
            if not (vm or ((v0 >> i) & 1)):
                continue
            a = get_e(vs2, i, sew)
            b = get_e(vs1, i, sew)
            if f6 == 0x25:  # vmul
                model.set_elem(vd, i, sew, (a * b) & m)
            elif f6 == 0x24:  # vmulhu
                model.set_elem(vd, i, sew, ((a * b) >> sew) & m)
            elif f6 == 0x26:  # vmulhsu
                model.set_elem(vd, i, sew, ((signed_val(a, sew) * b) >> sew) & m)
            elif f6 == 0x27:  # vmulh
                model.set_elem(
                    vd, i, sew, ((signed_val(a, sew) * signed_val(b, sew)) >> sew) & m
                )
            elif f6 == 0x2D:  # vmacc
                model.set_elem(vd, i, sew, (get_e(vd, i, sew) + a * b) & m)
            elif f6 == 0x2C:  # vdot4.vv (ss)
                tot = get_e(vd, i, 32)
                for j in range(4):
                    pa = signed_val((a >> (8 * j)) & 0xFF, 8)
                    pb = signed_val((b >> (8 * j)) & 0xFF, 8)
                    tot = (tot + pa * pb) & 0xFFFFFFFF
                model.set_elem(vd, i, 32, tot)
            elif f6 == 0x3B:  # vwmul
                model.set_elem(
                    vd, i, 2 * sew, (signed_val(a, sew) * signed_val(b, sew)) & dm
                )
            elif f6 == 0x3D:  # vwmacc
                c = get_e(vd, i, 2 * sew)
                model.set_elem(
                    vd, i, 2 * sew, (c + signed_val(a, sew) * signed_val(b, sew)) & dm
                )
            else:
                raise AssertionError(f"unsupported f6={f6:#x}")

    async def run_checked(
        seq: list[tuple[tuple[Any, ...], bool]], label: str
    ) -> tuple[int, int, int]:
        d1_hits = 0
        d1_bytes_total = 0
        ring_hits = 0

        ms = len(dut.u_int_exec.gm_valid_q)
        byp_depth = len(dut.u_int_exec.byp_valid_q)
        lane_bits = len(dut.u_int_exec.wb) - 10
        mul_act_w = 8 * int(dut.u_int_exec.MUL_LANES.value)
        lane_mask = (1 << lane_bits) - 1

        def decode_tag(val: int) -> tuple[int, int, int, int, int]:
            lane = val & lane_mask
            vd = (val >> lane_bits) & 0x1F
            swap_ac = (val >> (lane_bits + 7)) & 1
            mac = (val >> (lane_bits + 8)) & 1
            wide = (val >> (lane_bits + 9)) & 1
            return wide, mac, swap_ac, vd, lane

        def sample_bypass() -> None:
            nonlocal d1_hits, d1_bytes_total, ring_hits
            gm_v = int(dut.u_int_exec.gm_valid_q.value)
            if not ((gm_v >> (ms - 2)) & 1):
                return
            s2_wide, s2_mac, s2_swap_ac, s2_vd, s2_lane = decode_tag(
                int(dut.u_int_exec.s2_tag.value)
            )
            if (s2_wide and not s2_mac) or s2_swap_ac:
                return
            s2_shift = mul_act_w if (mul_act_w < vlen // 8 and (s2_lane & 1)) else 0
            s2_be = int(dut.u_int_exec.be_q[ms - 2].value) << s2_shift
            # The wide adder takes its own forwarded addend. Count the live
            # overlap independently of the result and check the data below.
            late_en_reg = (
                s2_be
                if s2_wide
                else int(dut.u_int_exec.mul_late_z_en.value) << s2_shift
            )

            # Direct Stage-6 -> Stage-5 d=1 forwarding requires matching vd and
            # overlapping written (gm_wbe_next) & consumed (be_q[ms-2]) bytes.
            direct_mask = 0
            if (gm_v >> (ms - 1)) & 1:
                wb_wide, wb_mac, _wb_swap_ac, wb_vd, _wb_lane = decode_tag(
                    int(dut.u_int_exec.wb.value)
                )
                if (s2_wide or not (wb_wide and wb_mac)) and wb_vd == s2_vd:
                    gm_wbe = int(dut.u_int_exec.gm_wbe_next.value)
                    direct_mask = gm_wbe & s2_be & late_en_reg
                    if direct_mask:
                        d1_hits += 1
                        d1_bytes_total += direct_mask.bit_count()

            # Ring forwarding (d=2..10): bytes supplied by byp_*_q[0..BypDepth-2]
            # not overridden by a direct d=1 byte match.
            byp_v = int(dut.u_int_exec.byp_valid_q.value)
            ring_mask = 0
            for k in range(byp_depth - 1):
                if ((byp_v >> k) & 1) and int(
                    dut.u_int_exec.byp_vd_q[k].value
                ) == s2_vd:
                    ring_mask |= int(dut.u_int_exec.byp_be_q[k].value)
            if (ring_mask & ~direct_mask) & s2_be & late_en_reg:
                ring_hits += 1

        for spec, wait_idle in seq:
            _f6, _f3, sew, lm_code, vl, _vm, _vd, _vs2, _vs1, insn = spec
            while True:
                ready = bool(
                    int(dut.o_idle.value)
                    if wait_idle
                    else (
                        int(dut.o_idle.value)
                        or int(dut.o_int_stream_ready.value)
                        or int(dut.o_int_finishing.value)
                    )
                )
                if ready:
                    break
                sample_bypass()
                await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 1
            dut.i_insn.value = insn
            dut.i_vsew.value = sew_code[sew]
            dut.i_vlmul.value = lm_code
            dut.i_vl.value = vl
            dut.i_vstart.value = 0
            dut.i_rs1.value = 0
            dut.i_vxrm.value = 0
            apply_op(spec)
            sample_bypass()
            await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 0
        for _ in range(400):
            sample_bypass()
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"{label}: drain timeout")
        for r in range(32):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[r], (
                f"{label} v{r}: got={got:#x} exp={model.regs[r]:#x}"
            )
        return d1_hits, d1_bytes_total, ring_hits

    epr16 = vlen // 16
    epr32 = vlen // 32

    # 1. Exact legal WAW overwrite: vwmacc.vv v8,v16,v24 (0xf7882457) followed
    #    immediately by vmul.vv v9,v24,v16 (0x978824d7), e16 m1 unmasked.
    await write_reg(8, 0)
    await write_reg(9, 0)
    await write_reg(16, splat(16, 1))
    await write_reg(24, splat(16, 1))
    vwmacc_v8 = enc_opm(0x3D, 2, 16, 0, epr16, 1, 8, 24, 16)
    vmul_v9 = enc_opm(0x25, 2, 16, 0, epr16, 1, 9, 24, 16)
    assert vwmacc_v8[-1] == 0xF7882457
    assert vmul_v9[-1] == 0x978824D7
    await run_checked([(vwmacc_v8, True), (vmul_v9, False)], "vwmacc_v8_to_vmul_v9")

    # 2. Additional non-accumulating WAW overwrites on v9 (vmulh/hu/hsu & masked vmul)
    await write_reg(0, int("A5" * (vlen // 8), 16))
    for r in (8, 9, 16, 24):
        await write_reg(r, rng.getrandbits(vlen))
    for f6, vm, tag in (
        (0x24, 1, "vmulhu"),
        (0x26, 1, "vmulhsu"),
        (0x27, 1, "vmulh"),
        (0x25, 0, "vmul_masked"),
    ):
        await run_checked(
            [(vwmacc_v8, True), (enc_opm(f6, 2, 16, 0, epr16, vm, 9, 24, 16), False)],
            f"vwmacc_v8_to_{tag}_v9",
        )

    # A full m2 producer ends at v9. At full width the first v8 beat
    # is two cycles old. With half beats, both v9 halves are that old.
    for r in (8, 9, 16, 17, 24, 25):
        await write_reg(r, rng.getrandbits(vlen))
    beat_bytes = 8 * int(dut.u_int_exec.MUL_LANES.value)
    halves = beat_bytes < vlen // 8
    if vlen == 512:
        for f6 in (0x2D, 0x2C):
            hits = await run_checked(
                [
                    (enc_opm(0x25, 2, 32, 1, 2 * epr32, 1, 8, 24, 16), True),
                    (
                        enc_opm(f6, 2, 32, 0, epr32, 1, 9 if halves else 8, 24, 16),
                        False,
                    ),
                ],
                f"m2_vmul_to_m1_{f6:x}_d2_ring",
            )
            assert hits == (0, 0, 2 if halves else 1), (f6, hits)
            # A partial v9 hits the low 32 bytes directly in either build.
            hits = await run_checked(
                [
                    (enc_opm(0x25, 2, 32, 1, 24, 1, 8, 24, 16), True),
                    (enc_opm(f6, 2, 32, 0, 8, 1, 9, 24, 16), False),
                ],
                f"m2_partial_to_m1_{f6:x}_d1",
            )
            assert hits == (1, 32, 0), (f6, hits)

    # Exercise all bytes, including both sides of the lane 3/4 boundary.
    prod_vl = 24 if halves else 2 * epr32
    cons_vl = 8 if halves else epr32
    exp_d1_bytes = beat_bytes
    # Row v9 receives 7 * 11 from the producer. Give each consumer a distinct
    # stale destination so the register data exposes a lost bypass.
    await write_reg(17, splat(32, 7))
    await write_reg(25, splat(32, 11))
    await write_reg(9, splat(32, 0x55555555))
    d1_vmacc, d1b_vmacc, ring_vmacc = await run_checked(
        [
            (enc_opm(0x25, 2, 32, 1, prod_vl, 1, 8, 24, 16), True),
            (enc_opm(0x2D, 2, 32, 0, cons_vl, 1, 9, 24, 16), False),
        ],
        f"m2_vmul_v8_vl{prod_vl}_to_m1_vmacc_v9_vl{cons_vl}_d1",
    )
    await write_reg(9, splat(32, 0xAAAAAAAA))
    d1_vdot4, d1b_vdot4, ring_vdot4 = await run_checked(
        [
            (enc_opm(0x25, 2, 32, 1, prod_vl, 1, 8, 24, 16), True),
            (enc_opm(0x2C, 2, 32, 0, cons_vl, 1, 9, 24, 16), False),
        ],
        f"m2_vmul_v8_vl{prod_vl}_to_m1_vdot4_v9_vl{cons_vl}_d1",
    )
    assert d1_vmacc == 1 and d1b_vmacc == exp_d1_bytes and ring_vmacc == 0, (
        f"expected direct d=1 vmacc ({exp_d1_bytes}B, 0 ring), "
        f"got d1={d1_vmacc} bytes={d1b_vmacc} ring={ring_vmacc}"
    )
    assert d1_vdot4 == 1 and d1b_vdot4 == exp_d1_bytes and ring_vdot4 == 0, (
        f"expected direct d=1 vdot4 ({exp_d1_bytes}B, 0 ring), "
        f"got d1={d1_vdot4} bytes={d1b_vdot4} ring={ring_vdot4}"
    )
    # 4. At the split engine boundary the last m2 vwmul beat can feed
    # the first m1 vwmacc beat directly. End on the first beat of v10,
    # including its upper half when all eight lanes are present.
    wide_vl = beat_bytes // 4
    prod_wvl = 2 * epr32 + wide_vl
    for r in (8, 9, 10, 11, 16, 17, 24, 25):
        await write_reg(r, rng.getrandbits(vlen))
    d1_wide, d1b_wide, ring_wide = await run_checked(
        [
            (enc_opm(0x3B, 2, 16, 1, prod_wvl, 1, 8, 24, 16), True),
            (enc_opm(0x3D, 2, 16, 0, wide_vl, 1, 10, 24, 16), False),
        ],
        f"m2_vwmul_v8_vl{prod_wvl}_to_m1_vwmacc_v10_vl{wide_vl}_d1",
    )
    assert (d1_wide, d1b_wide, ring_wide) == (1, exp_d1_bytes, 0), (
        f"expected direct d=1 vwmacc ({exp_d1_bytes}B, 0 ring), "
        f"got d1={d1_wide} bytes={d1b_wide} ring={ring_wide}"
    )
    # The split engine can also send a signed widening product directly
    # to a regular MAC. End in the first beat of v9. A short product must
    # leave the last addend in that beat untouched in the register file.
    await write_reg(16, splat(16, 0x8001))
    await write_reg(24, splat(16, 0x2345))
    for words in (wide_vl, wide_vl - 1):
        await write_reg(9, splat(32, 0x12345678))
        hits = await run_checked(
            [
                (enc_opm(0x3B, 2, 16, 0, epr32 + words, 1, 8, 24, 16), True),
                (enc_opm(0x2D, 2, 32, 0, wide_vl, 1, 9, 24, 16), False),
            ],
            f"vwmul_to_vmacc_{words}_words",
        )
        assert hits == (1, 4 * words, 0), (words, hits)

    dut._log.info(
        "test_mul_4x_wide_waw_overwrite VLEN=%d PASSED "
        "(direct d1_vmacc=%d/%dB ring=%d, d1_vdot4=%d/%dB ring=%d, "
        "d1_vwmacc=%d/%dB ring=%d)",
        vlen,
        d1_vmacc,
        d1b_vmacc,
        ring_vmacc,
        d1_vdot4,
        d1b_vdot4,
        ring_vdot4,
        d1_wide,
        d1b_wide,
        ring_wide,
    )


@cocotb.test()
async def reduction_handoffs(dut: Any) -> None:
    """Issue on the previous final read, including a shorter exit behind a longer one."""
    vlen = len(dut.i_xw_data)
    red_width = min(256, vlen)
    lanes = red_width // 64
    mul_width = 64 * int(dut.u_int_exec.MUL_LANES.value)
    mul_stages = len(dut.u_int_exec.gm_valid_q)
    model = await reset_and_load(dut, vlen, random.Random(0xCE11 + vlen))
    # Both operands of a product span two registers. A reduction takes
    # only the low element of the first register as its seed.
    for mask in (0, ((1 << vlen) - 1) // 3):
        model.regs[0] = mask
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = 0
        dut.i_xw_data.value = mask
        await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

        for prev in range(5):
            mul = prev == 4
            # At VLEN 512 a multiply can read a whole register per beat.
            # The next reduction still reads at most 256 bits at a time.
            width = mul_width if mul else red_width
            beats = 2 * vlen // width
            p = 2 if mul else prev
            for q in range(4):
                w, x = 8 << p, 8 << q
                # The second instruction fits in one physical beat, but
                # spans more than 64 bits even behind a multiply.
                specs = {
                    0: (
                        "mul" if mul else "redmin",
                        0x25 if mul else 5,
                        2,
                        p,
                        2,
                        2 * vlen // w,
                        int(mul),
                        16,
                        4,
                        8,
                    ),
                    beats: (
                        "wredsum" if q < 3 else "redmax",
                        0x31 if q < 3 else 7,
                        0 if q < 3 else 2,
                        q,
                        1,
                        red_width // x,
                        0,
                        20,
                        6,
                        10,
                    ),
                }
                # Count from the read edge. Two register file stages,
                # arithmetic and a registered write. The new write must
                # follow the older one even on a faster reduction tap.
                writes = {}
                if mul:
                    for i in range(beats):
                        be = ((1 << (width // 8)) - 1) << (i * width % vlen // 8)
                        writes[3 + mul_stages + i] = (16 + i * width // vlen, be)
                else:
                    writes[beats + 3 + step_latency(lanes, p)] = (
                        16,
                        (1 << (w // 8)) - 1,
                    )
                finish = max(max(writes) + 1, beats + 4 + step_latency(lanes, q))
                writes[finish] = (20, (1 << (min(2 * x, 64) // 8)) - 1)
                for cycle in range(finish + 2):
                    if cycle in specs:
                        name, f6, f3, sew, lm, vl, vm, vd, vs1, vs2 = specs[cycle]
                        if cycle:
                            assert dut.o_int_stream_ready.value, (prev, q, width, cycle)
                            assert dut.o_int_final_read.value, (prev, q, width, cycle)
                        else:
                            assert dut.o_idle.value
                        dut.i_int_valid.value = 1
                        dut.i_insn.value = (
                            f6 << 26
                            | vm << 25
                            | vs2 << 20
                            | vs1 << 15
                            | f3 << 12
                            | vd << 7
                            | 0x57
                        )
                        dut.i_vsew.value = sew
                        dut.i_vlmul.value = lm - 1
                        dut.i_vl.value = vl
                        execute_integer(
                            model, name, 8 << sew, lm, vl, vm, vd, vs1, vs2, 0, False, 0
                        )
                    else:
                        dut.i_int_valid.value = 0
                    await FallingEdge(dut.i_clk)
                    context = (prev, q, mask, cycle, writes)
                    assert bool(dut.aux_we.value) == (cycle in writes), context
                    if cycle in writes:
                        reg, be = writes[cycle]
                        assert int(dut.aux_waddr.value) == reg, context
                        assert int(dut.aux_wbe.value) == be, context
                        data = int(dut.aux_wdata.value)
                        enabled = sum(
                            255 << (8 * j) for j in range(vlen // 8) if be >> j & 1
                        )
                        assert (data ^ model.regs[reg]) & enabled == 0, context
                    assert bool(dut.o_idle.value) == (cycle > finish), context
                for reg in (16, 17, 20):
                    dut.i_xr_addr.value = reg
                    await FallingEdge(dut.i_clk)
                    assert int(dut.o_xr_data.value) == model.regs[reg], (context, reg)


async def _stage_rows(dut: Any, model: Model, rows: list[int]) -> None:
    """Write selected rows of a model snapshot while the engine is idle."""
    assert dut.o_idle.value
    dut.i_xw_en.value = 1
    dut.i_xw_be.value = (1 << (model.vlen // 8)) - 1
    for reg in rows:
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = model.regs[reg]
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0


async def _check_rows(dut: Any, model: Model, label: str) -> None:
    """Read every row back, including the unused parts of overlapping groups."""
    for reg, want in enumerate(model.regs):
        dut.i_xr_addr.value = reg
        await FallingEdge(dut.i_clk)
        got = int(dut.o_xr_data.value)
        assert got == want, f"{label} v{reg}: got {got:#x}, expected {want:#x}"


async def _issue_and_check(
    dut: Any, model: Model, label: str, *, empty: bool = False
) -> None:
    """Issue a nonsaturating instruction and check all registers at idle."""
    assert dut.o_idle.value or dut.o_int_finishing.value, label
    dut.i_int_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_int_valid.value = 0
    for _ in range(100):
        assert not dut.o_sat.value and not dut.o_unsupported.value, label
        if empty:
            assert not dut.aux_we.value, label
        if dut.o_idle.value:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(f"{label} did not drain")
    await _check_rows(dut, model, label)


@cocotb.test()
async def clip_to_widen_handoff(dut: Any) -> None:
    """Consume a masked clip on its last write, with both legal overlap directions."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0xC11F + vlen)
    model = await reset_and_load(dut, vlen, rng)
    for sew in (8, 16, 32):
        row = vlen // sew
        size = sew // 8
        vl = 4 * row - 2
        for signed in (False, True):
            clip = "nclip" if signed else "nclipu"
            high = (1 << (sew - int(signed))) - 1
            for rm in range(4):
                for enable in (True, False):
                    # vnclip[u].wi v24,v24,1,v0.t narrows v24..31 to v24..27.
                    # Keep a tie on either side of a register boundary. The
                    # last tie (high + 1/2) clips only under RNU and RNE.
                    # Poison other inactive elements with definite overflow.
                    # Nonzero starts stress only the executor, bypassing dispatch.
                    start = 0 if enable else row - 1
                    label = f"{clip} e{sew} {rm=} {start=} {vl=} {enable=}"
                    active = {row - 1: 1, row: 3, vl - 2: 4}
                    if enable:
                        active[vl - 1] = 2 * high + 1
                    model.regs[0] = (1 << vl) | sum(1 << i for i in active)
                    if start:
                        model.regs[0] |= (1 << start) - 1
                    for i in range(4 * row):
                        model.set_elem(24, i, 2 * sew, active.get(i, 2 * high + 2))
                    model.set_elem(24, vl - 1, 2 * sew, 2 * high + 1)
                    for r in range(20, 24):
                        model.regs[r] = rng.getrandbits(vlen)
                    # Make the multiplier of the last written element nonzero.
                    final = max(active)
                    model.set_elem(20, final, sew, model.elem(20, final, sew) | 1)
                    await _stage_rows(dut, model, [0, *range(20, 32)])
                    sat = execute_integer(
                        model, clip, sew, 4, vl, 0, 24, 1, 24, 1, True, rm, start
                    )
                    assert sat == (enable and rm < 2), label
                    dut.i_insn.value = (
                        (0x2E + signed) << 26
                        | 24 << 20
                        | 1 << 15
                        | 3 << 12
                        | 24 << 7
                        | 0x57
                    )
                    dut.i_vsew.value = sew.bit_length() - 4
                    dut.i_vlmul.value = 2
                    dut.i_vl.value = vl
                    dut.i_vstart.value = start
                    dut.i_vxrm.value = rm
                    dut.i_int_valid.value = 1
                    await FallingEdge(dut.i_clk)
                    dut.i_int_valid.value = 0
                    # Issue inputs are free to change after acceptance.
                    dut.i_vxrm.value = rm ^ 2
                    remaining = sum(((1 << size) - 1) << (i * size) for i in active)
                    for _ in range(100):
                        assert not dut.o_idle.value and not dut.o_unsupported.value, (
                            label
                        )
                        written = 0
                        if dut.aux_we.value:
                            r = int(dut.aux_waddr.value)
                            assert 24 <= r < 28, (label, r)
                            written = int(dut.aux_wbe.value) << ((r - 24) * (vlen // 8))
                            assert written and not written & ~remaining, (
                                label,
                                written,
                                remaining,
                            )
                            remaining ^= written
                        pulse = sat and bool(written >> ((vl - 1) * size))
                        assert bool(dut.o_sat.value) == pulse, (label, written, pulse)
                        if dut.o_int_finishing.value:
                            assert written and not remaining, (label, remaining)
                            break
                        await FallingEdge(dut.i_clk)
                    else:
                        raise AssertionError(f"{label} missing clip handoff")

                    # vwmul.vv / vwmulu.vv v16,v20,v24 consumes the last
                    # clip result and reads the high half of its own v16..23.
                    name, f6 = ("wmul", 0x3B) if signed else ("wmulu", 0x38)
                    execute_integer(
                        model, name, sew, 4, 4 * row, 1, 16, 24, 20, 0, False, 0
                    )
                    dut.i_insn.value = (
                        f6 << 26
                        | 1 << 25
                        | 20 << 20
                        | 24 << 15
                        | 2 << 12
                        | 16 << 7
                        | 0x57
                    )
                    dut.i_vl.value = 4 * row
                    dut.i_vstart.value = 0
                    await _issue_and_check(dut, model, label)


@cocotb.test()
@cocotb.parametrize(name=["rgather", "slideup", "slidedown"])
async def scalar_permutation_bounds(dut: Any, name: str) -> None:
    """Use the full unsigned XLEN index, even at fractional LMUL and short vl."""
    vlen = len(dut.i_xw_data)
    model = await reset_and_load(dut, vlen, random.Random(0x51DE + vlen))
    f6 = {"rgather": 0x0C, "slideup": 0x0E, "slidedown": 0x0F}[name]
    for sew, lm, code in ((8, 8, 3), (64, 1, 0), (8, 1 / 8, 5)):
        limit = int(vlen // sew * lm)
        last = limit - 1
        regs = max(1, int(lm))
        # An out-of-range index with small low bits must not wrap. With a
        # short vl, the last source element is still a legal read. Nonzero
        # starts here test the executor interface in isolation from dispatch.
        for offset, vl, start in (
            (last, limit, 0),
            (last, last, 0),
            (limit, limit, 0),
            ((1 << 32) + 1, limit, 0),
            (1 << 63, limit, 0),
            (1, limit, last),
            (1, last, last),
            (1, last - 1, last),
            (0, 0, 0),
        ):
            label = f"{name}.vx e{sew} {lm=} {offset=:#x} {vl=} {start=}"
            # Permit in-place slide down. Source bytes at 0, 1 and the
            # group end are nonzero, distinct from the destination poison.
            vd = 24 if name == "slidedown" else 8
            mask = (1 << vlen) - 1
            model.regs[0] = (mask // 3) | (1 << last)
            for r in range(regs):
                model.regs[8 + r] = mask
                model.regs[24 + r] = mask
            for i in range(limit):
                model.set_elem(24, i, sew, i % 251 + 1)
            rows = [0, *range(8, 8 + regs), *range(24, 24 + regs)]
            await _stage_rows(dut, model, rows)
            execute_integer(
                model, name, sew, lm, vl, 0, vd, 5, 24, offset, True, 0, start
            )
            dut.i_insn.value = f6 << 26 | 24 << 20 | 5 << 15 | 4 << 12 | vd << 7 | 0x57
            dut.i_rs1.value = offset
            dut.i_vsew.value = sew.bit_length() - 4
            dut.i_vlmul.value = code
            dut.i_vl.value = vl
            dut.i_vstart.value = start
            await _issue_and_check(dut, model, label, empty=start >= vl)


@cocotb.test()
async def scan_to_masked_reduction(dut: Any) -> None:
    """Consume vmsof.m on its final write to v0 and reduce back into v0."""
    vlen = len(dut.i_xw_data)
    model = await reset_and_load(dut, vlen, random.Random(0x5CA1 + vlen))
    seed = 0x2381
    model.regs[31] = seed
    for i in range(vlen):
        model.set_elem(8, i, 8, 0x80 + i % 127)
    await _stage_rows(dut, model, [31, *range(8, 16)])
    dut.i_vsew.value = 0
    dut.i_vlmul.value = 3
    for vl, first in (
        (0, 0),
        (1, 0),
        (vlen, 63),
        (vlen, 64),
        (vlen, vlen - 1),
        (vlen - 1, vlen - 1),
        (vlen, vlen),
    ):
        label = f"vmsof -> vwredsum e8 m8 {vl=} {first=}"
        # The old v0 and all bits following the first one would enable
        # extra negative terms. The final two cases must return just seed.
        model.regs[0] = (1 << vlen) - 1
        model.regs[30] = model.regs[0] ^ ((1 << first) - 1)
        await _stage_rows(dut, model, [0, 30])
        dut.i_vl.value = vl
        execute_integer(model, "msof", 8, 8, vl, 1, 0, 2, 30, 0, False, 0)
        dut.i_insn.value = 0x14 << 26 | 1 << 25 | 30 << 20 | 2 << 15 | 2 << 12 | 0x57
        if vl:
            dut.i_int_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_int_valid.value = 0
            for _ in range(100):
                assert not dut.o_idle.value and not dut.o_unsupported.value, label
                if dut.o_int_finishing.value:
                    assert dut.aux_we.value and int(dut.aux_waddr.value) == 0, label
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"{label} missing scan handoff")
        else:
            await _issue_and_check(dut, model, label, empty=True)

        execute_integer(model, "wredsum", 8, 8, vl, 0, 0, 31, 8, 0, False, 0)
        if vl:
            term = -128 + first % 127 if first < vl else 0
            assert model.elem(0, 0, 16) == seed + term, label
        dut.i_insn.value = 0x31 << 26 | 8 << 20 | 31 << 15 | 0x57
        await _issue_and_check(dut, model, label, empty=not vl)
