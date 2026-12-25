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

"""Committed FP instruction semantics, register geometry and active-only flags."""

import ctypes
import os
import random
from functools import cache
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from .test_vec_engine import Model, signed, check_reads, start_clock_in_reset
from .test_vec_fcvt import FLAGS, FTYPE, LIB, ROUNDING, TININESS, fp_value

SPECS: list[tuple[str, int, int, int | None]] = []
for name, f6 in {
    "add": 0x00,
    "sub": 0x02,
    "min": 0x04,
    "max": 0x06,
    "sgnj": 0x08,
    "sgnjn": 0x09,
    "sgnjx": 0x0A,
    "eq": 0x18,
    "le": 0x19,
    "lt": 0x1B,
    "ne": 0x1C,
    "div": 0x20,
    "mul": 0x24,
    "madd": 0x28,
    "nmadd": 0x29,
    "msub": 0x2A,
    "nmsub": 0x2B,
    "macc": 0x2C,
    "nmacc": 0x2D,
    "msac": 0x2E,
    "nmsac": 0x2F,
    "wadd": 0x30,
    "wsub": 0x32,
    "wadd_w": 0x34,
    "wsub_w": 0x36,
    "wmul": 0x38,
    "wmacc": 0x3C,
    "wnmacc": 0x3D,
    "wmsac": 0x3E,
    "wnmsac": 0x3F,
}.items():
    for f3 in (1, 5):
        SPECS.append((name, f6, f3, None))
for name, f6 in {
    "slide1up": 0x0E,
    "slide1down": 0x0F,
    "mv_s_f": 0x10,
    "merge": 0x17,
    "gt": 0x1D,
    "ge": 0x1F,
    "rdiv": 0x21,
    "rsub": 0x27,
}.items():
    SPECS.append((name, f6, 5, None))
for name, code in {"sqrt": 0, "rsqrt7": 4, "rec7": 5, "class": 16}.items():
    SPECS.append((name, 0x13, 1, code))
for name, f6 in {
    "redusum": 1,
    "redosum": 3,
    "redmin": 5,
    "redmax": 7,
    "wredusum": 0x31,
    "wredosum": 0x33,
}.items():
    SPECS.append((name, f6, 1, None))
for code in (
    0,
    1,
    2,
    3,
    6,
    7,
    8,
    9,
    10,
    11,
    12,
    14,
    15,
    16,
    17,
    18,
    19,
    20,
    21,
    22,
    23,
):
    SPECS.append((f"cvt{code}", 0x12, 1, code))
SPECS.append(("mv_v_f", 0x17, 5, None))


@cache
def fn(name: str, result: Any, args: tuple[Any, ...]) -> Any:
    """Bind one reference operation's exact C ABI."""
    f = getattr(LIB, name)
    f.restype = result
    f.argtypes = list(args)
    return f


def fp_call(width: int, name: str, *values: int) -> int:
    """Evaluate one SoftFloat operation without clearing accumulated flags."""
    out = (
        ctypes.c_bool
        if name in {"eq", "lt", "le"}
        else ctypes.c_uint16
        if name == "classify"
        else FTYPE[width]
    )
    return int(fn(f"f{width}_{name}", out, (FTYPE[width],) * len(values))(*values))


def convert(value: int, sw: int, dw: int, kind: str, sign: bool, rm: int) -> int:
    """Use SoftFloat for all FP/integer widths, including eight-bit integers."""
    ROUNDING.value = rm
    if kind == "ff":
        return int(fn(f"f{sw}_to_f{dw}", FTYPE[dw], (FTYPE[sw],))(value))
    if kind == "fi":
        itype: Any = ctypes.c_int64 if sign else ctypes.c_uint64
        return int(
            fn(
                f"f{sw}_to_{'i' if sign else 'ui'}{dw}",
                itype,
                (FTYPE[sw], ctypes.c_uint8, ctypes.c_bool),
            )(value, rm, True)
        ) & ((1 << dw) - 1)
    n = max(32, sw)
    itype = (
        (ctypes.c_int32 if sign else ctypes.c_uint32)
        if n == 32
        else (ctypes.c_int64 if sign else ctypes.c_uint64)
    )
    v = signed(value, sw) if sign else value
    return int(fn(f"{'i' if sign else 'ui'}{n}_to_f{dw}", FTYPE[dw], (itype,))(v))


def geometry(name: str, sew: int) -> tuple[int, int, bool, bool]:
    """Return source/destination widths, widening, and reduction."""
    cvt = int(name[3:]) if name.startswith("cvt") else -1
    wide = name.startswith("w") or 8 <= cvt < 16
    aw = sew * (2 if cvt >= 16 or name.endswith("_w") else 1)
    dw = sew * (2 if wide else 1)
    return aw, dw, wide, "red" in name


def fits_group(name: str, sew: int, lm: float) -> bool:
    """Count one register each for a reduction seed and result."""
    aw, dw, _, red = geometry(name, sew)
    return lm * aw / sew <= 8 and (red or lm * dw / sew <= 8)


def allowed(name: str, sew: int) -> bool:
    """Only FP formats and EEWs present in the implemented profile."""
    aw, dw, _, _ = geometry(name, sew)
    if max(aw, dw) > 64:
        return False
    if name.startswith("cvt"):
        code = int(name[3:]) & 7
        return (aw >= 16 if code in (0, 1, 4, 5, 6, 7) else True) and (
            dw >= 16 if code in (2, 3, 4, 5) else True
        )
    return sew >= 16


def unbox(value: int, sew: int) -> int:
    """FP scalar inputs use the scalar NaN-boxing rule."""
    if sew < 64 and value >> sew != (1 << (64 - sew)) - 1:
        return 0x7E00 if sew == 16 else 0x7FC00000
    return value & ((1 << sew) - 1)


def reduction_patterns(width: int) -> tuple[tuple[int, ...], ...]:
    """Sequential ties, alignment, cancellation, specials and range boundaries."""
    frac = {16: 10, 32: 23, 64: 52}[width]
    exp = width - frac - 1
    bias = (1 << (exp - 1)) - 1
    sign = 1 << (width - 1)
    one = bias << frac
    half_ulp = (bias - frac - 1) << frac
    inf = ((1 << exp) - 1) << frac
    return (
        (one | 1, half_ulp, one ^ sign, sign),
        (1, one, one ^ sign, 3),
        (one, one ^ sign, one ^ sign, one),
        (inf, inf ^ sign, inf | 1, inf | (1 << (frac - 1))),
        (1, sign | 1, (1 << frac) - 1, 1 << frac),
        (inf - 1, inf - 1, (inf - 1) | sign, (inf - 1) | sign),
    )


def element(name: str, sew: int, a: int, b: int, c: int, rm: int) -> tuple[int, int]:
    """Independent element operation using the architectural formula."""
    aw, dw, wide, _ = geometry(name, sew)
    ROUNDING.value = rm
    TININESS.value = 1
    FLAGS.value = 0
    if name.startswith("cvt"):
        code = int(name[3:])
        sub = code & 7
        kind = "ff" if sub in (4, 5) else "if" if sub in (2, 3) else "fi"
        r = convert(
            a,
            aw,
            dw,
            kind,
            bool(sub & 1),
            5 if code == 21 else 1 if sub in (6, 7) else rm,
        )
        return r, int(FLAGS.value)
    if wide:
        if aw != dw:
            a = convert(a, aw, dw, "ff", False, 0)
        if "red" not in name:
            b = convert(b, sew, dw, "ff", False, 0)
        ROUNDING.value = rm
        name = name[1:]
        if name.endswith("_w"):
            name = name[:-2]
    sign = 1 << (dw - 1)
    if name in {"add", "sub", "rsub", "redusum", "redosum"}:
        if name == "rsub":
            a, b = b, a
        r = fp_call(dw, "add", a, b ^ (sign if name in {"sub", "rsub"} else 0))
    elif name in {"mul", "div", "rdiv"}:
        if name == "rdiv":
            a, b = b, a
        r = fp_call(dw, "mul" if name == "mul" else "div", a, b)
    elif name in {"min", "max", "redmin", "redmax"}:
        r = fp_call(dw, "min" if "min" in name else "max", a, b)
    elif name in {"eq", "ne", "lt", "le", "gt", "ge"}:
        if name in {"gt", "ge"}:
            a, b = b, a
        r = fp_call(
            dw,
            "eq" if name in {"eq", "ne"} else "lt" if name in {"lt", "gt"} else "le",
            a,
            b,
        )
        if name == "ne":
            r ^= 1
    elif name in {"sgnj", "sgnjn", "sgnjx"}:
        r = (a & ~sign) | (
            (b ^ (sign if name == "sgnjn" else a if name == "sgnjx" else 0)) & sign
        )
    elif name in {"sqrt", "rec7", "rsqrt7", "class"}:
        r = fp_call(
            dw,
            {
                "sqrt": "sqrt",
                "rec7": "recip7",
                "rsqrt7": "rsqrte7",
                "class": "classify",
            }[name],
            a,
        )
    else:
        if name in {"madd", "nmadd", "msub", "nmsub"}:
            a, c = c, a
        np = name.startswith("n")
        na = name in {"nmadd", "msub", "nmacc", "msac"}
        r = fp_call(dw, "mulAdd", a ^ (sign if np else 0), b, c ^ (sign if na else 0))
    return r, int(FLAGS.value)


def has_sum_unit(dut: Any) -> bool:
    """Whether FP32 and FP64 sums have their own unit."""
    return int(dut.SUM_UNIT.value) == 1 and int(dut.LANES.value) == 2


def execute(
    model: Model,
    name: str,
    sew: int,
    vl: int,
    vm: int,
    vd: int,
    vs2: int,
    vs1: int,
    scalar: int,
    scalar_form: bool,
    rm: int,
    start: int = 0,
) -> int:
    """Apply one operation to a complete register image."""
    old = Model(model.vlen)
    old.regs = model.regs.copy()
    aw, dw, _, red = geometry(name, sew)
    acc = old.elem(vs1, 0, dw)
    flags = 0
    if name == "mv_s_f":
        vl, start = (1, 0) if start == 0 and vl != 0 else (0, 0)
    for i in range(start, vl):
        active = bool(
            vm or ((old.regs[0] >> i) & 1) or name in {"merge", "mv_v_f", "mv_s_f"}
        )
        if not active:
            continue
        a = old.elem(vs2, i, aw)
        b = (
            unbox(scalar, sew)
            if scalar_form
            else old.elem(vs1, 0 if red else i, dw if red else sew)
        )
        if name in {"mv_s_f", "mv_v_f"}:
            value = b
        elif name == "merge":
            value = b if (old.regs[0] >> i) & 1 else a
        elif name == "slide1up":
            value = b if i == 0 else old.elem(vs2, i - 1, sew)
        elif name == "slide1down":
            value = b if i + 1 == vl else old.elem(vs2, i + 1, sew)
        else:
            c = old.elem(vd, 0 if red else i, dw)
            value, f = element(name, sew, a, acc if red else b, c, rm)
            flags |= f
        if red:
            acc = value
        elif name in {"eq", "ne", "lt", "le", "gt", "ge"}:
            model.regs[vd] = (model.regs[vd] & ~(1 << i)) | ((value & 1) << i)
        else:
            model.set_elem(vd, i, dw, value & ((1 << dw) - 1))
    if red and vl > 0:
        model.set_elem(vd, 0, dw, acc & ((1 << dw) - 1))
    return flags


async def two_element_widening_sums(
    dut: Any,
    model: Model,
    memory: list[int],
    activity: dict[str, int],
    launch_cycles: list[int],
) -> None:
    """Widen 1.0 and 2.0 into a sum from +0.0, in order: the result is 3.0.

    The second addition takes the result of the first, and the ordered adder
    reads each addition's operands until its result returns.
    """
    for name, f6 in (("wredusum", 0x31), ("wredosum", 0x33)):
        for sew, one, two, three in (
            (16, 0x3C00, 0x4000, 0x4040_0000),
            (32, 0x3F80_0000, 0x4000_0000, 0x4008_0000_0000_0000),
        ):
            model.regs = [0] * 32
            model.set_elem(8, 0, sew, one)
            model.set_elem(8, 1, sew, two)
            memory[:] = model.regs
            assert execute(model, name, sew, 2, 1, 5, 8, 3, 0, False, 0) == 0
            assert model.elem(5, 0, 2 * sew) == three
            activity.update({key: 0 for key in activity})
            launch_cycles.clear()
            dut.i_insn.value = (
                f6 << 26 | 1 << 25 | 8 << 20 | 3 << 15 | 1 << 12 | 5 << 7 | 0x57
            )
            dut.i_sew.value = sew.bit_length() - 4
            dut.i_vl.value = 2
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for _ in range(200):
                assert not int(dut.o_flags_valid.value)
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"{name}/{sew}: widening sum did not complete")
            assert memory == model.regs, f"{name}/{sew}: wrong two-element sum"
            assert len(launch_cycles) == 2, f"{name}/{sew}: {launch_cycles}"
            if has_sum_unit(dut):
                # Nine cycles to convert, four or five to add, one to launch.
                assert launch_cycles[1] - launch_cycles[0] == (14 if sew == 16 else 15)


@cocotb.test()
async def floating_point_families(dut: Any) -> None:
    """Every instruction form, width, rounding mode, mask, tail and flag result."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    lanes = int(dut.LANES.value)
    sum_unit = has_sum_unit(dut)
    model = Model(vlen)
    memory = [0] * 32
    saw_half_fma_boundary = False
    activity = dict(
        inflight=0, peak=0, streak=0, longest=0, writes=0, launches=0, parallel=0
    )
    throughput_checks = 0
    ordered_checks = 0
    masked_ordered_checks = 0
    register_boundary_checks = 0
    reduction_checks: dict[tuple[str, int, int], int] = {}
    ordered_launch_cycles: list[int] = []

    async def memory_port() -> None:
        stage1 = 0
        clock_count = 0
        while True:
            await FallingEdge(dut.i_clk)
            clock_count += 1
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            launch = int(dut.lane_launch.value).bit_count()
            ordered_launch = int(dut.ordered_launch.value)
            launch += ordered_launch
            result = int(dut.lane_returns.value).bit_count() + int(
                dut.ordered_valid.value
            )
            if ordered_launch and not int(dut.i_rst.value):
                ordered_launch_cycles.append(clock_count)
            if int(dut.i_rst.value):
                activity.update({key: 0 for key in activity})
            else:
                activity["inflight"] += launch - result
                assert activity["inflight"] >= 0, "lane result has no accepted element"
                activity["peak"] = max(activity["peak"], activity["inflight"])
                activity["streak"] = activity["streak"] + 1 if launch else 0
                activity["longest"] = max(activity["longest"], activity["streak"])
                activity["writes"] += we
                activity["launches"] += launch
                activity["parallel"] = max(activity["parallel"], launch)
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            if we:
                for byte in range(vlen // 8):
                    if enable >> byte & 1:
                        mask = 255 << (8 * byte)
                        memory[addr] = (memory[addr] & ~mask) | (data & mask)
            if reg_data:
                dut.i_rdata.value = stage1
                stage1 = reads
            else:
                dut.i_rdata.value = reads

    start_clock_in_reset(dut, 10)
    dut.i_valid.value = 0
    dut.i_prepare.value = 0
    dut.i_rw_mask.value = 0xFFFFFFFF
    dut.i_wr_mask.value = 0xFFFFFFFF
    dut.i_insn.value = 0
    dut.i_sew.value = 1
    dut.i_vl.value = 0
    dut.i_vstart.value = 0
    dut.i_scalar.value = 0
    dut.i_frm.value = 0
    dut.i_rdata.value = 0
    cocotb.start_soon(memory_port())
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await two_element_widening_sums(dut, model, memory, activity, ordered_launch_cycles)
    rng = random.Random(9027 + vlen)
    cases = [
        (spec, w, rm, lm, boundary)
        for spec in SPECS
        for w in (8, 16, 32, 64)
        for rm in range(5)
        for lm in (0.125, 0.25, 0.5, 1, 2, 4, 8)
        for boundary in (False, True)
        if allowed(spec[0], w) and w <= 64 * lm and fits_group(spec[0], w, lm)
    ]
    rng.shuffle(cases)
    random_count = len(cases)
    directed = [
        (spec, sew, rm, mask, pattern)
        for spec in SPECS
        if spec[0] in {"redosum", "redusum", "wredosum", "wredusum"}
        for sew in (16, 32, 64)
        if allowed(spec[0], sew)
        for rm in range(5)
        for mask in range(3)
        for pattern in range(6)
    ]
    cases.extend((spec, sew, rm, 2, False) for spec, sew, rm, _, _ in directed)
    last_start = len(cases)
    cases.extend(
        (spec, 16, 0, 8, False) for spec in SPECS if spec[0].startswith("wred")
    )
    last_lane: set[str] = set()
    overlaps: list[
        tuple[tuple[str, int, int, int | None], int, int, float | int, bool, int]
    ] = [
        (spec, w, rm, lm, False, source)
        for spec in SPECS
        if spec[0] in {"wadd", "wsub", "wmul"} and spec[2] == 1
        for w in (16, 32)
        for rm in range(5)
        for lm in (1, 2, 4)
        for source in (1, 2)
    ]
    for n, ((name, f6, f3, code), sew, rm, lm, boundary, overlap) in enumerate(
        [(*case, 0) for case in cases] + overlaps
    ):
        aw, dw, _, red = geometry(name, sew)
        vlmax = int(vlen // sew * lm)
        vl = rng.choice((0, 1, vlmax, rng.randrange(vlmax + 1))) if boundary else vlmax
        vm = rng.randrange(2) if boundary else 1
        vd, vs2, vs1 = (5, 8, 3) if red else (16, 8, 24)
        if name in {"mv_s_f", "mv_v_f"}:
            vs2 = 0
            vm = 1
        if name == "merge":
            vm = 0
        if name in {"add", "macc", "slide1down"} and rng.randrange(2):
            vd = vs2
        accumulator = f3 in (1, 5) and f6 in (*range(0x28, 0x30), *range(0x3C, 0x40))
        if not red and not accumulator and dw > aw and lm >= 1 and rng.randrange(2):
            # A narrow source with EMUL >= 1 may occupy the highest registers
            # of its widening destination group.
            vs2 = vd + int(lm)
        if not red and dw > sew and aw == dw and rng.randrange(2):
            vs2 = vd
        if name.startswith("cvt") and aw > dw and rng.randrange(2):
            # A narrowing result may overlap the lowest part of its source.
            vs2 = vd
        if overlap:
            # Exercise each vector source separately, with the other disjoint.
            vs1 = vd + int(lm) if overlap == 1 else 24
            vs2 = vd + int(lm) if overlap == 2 else 8
        reads: list[tuple[int, int, float]] = []
        if name not in {"mv_s_f", "mv_v_f"}:
            reads.append((vs2, aw, lm * aw / sew))
        if red:
            reads.append((vs1, dw, 1))
        elif f3 == 1 and code is None:
            reads.append((vs1, sew, lm))
        if accumulator:
            reads.append((vd, dw, lm * dw / sew))
        check_reads(vm, *reads)
        for r in range(32):
            fw = max(16, sew)
            value = sum(fp_value(rng, fw) << (k * fw) for k in range(vlen // fw))
            memory[r] = model.regs[r] = value
        if random_count <= n < random_count + len(directed):
            _, _, _, mask, pattern = directed[n - random_count]
            vm = int(mask == 0)
            model.regs[0] = sum(1 << i for i in range(0, vl, 2)) if mask == 1 else 0
            values = reduction_patterns(sew)[pattern]
            for i in range(vl):
                model.set_elem(vs2, i, sew, values[i % len(values)])
            # An all-inactive reduction must preserve even a signaling NaN seed.
            seed = reduction_patterns(dw)[3][2] if mask == 2 else 0
            model.set_elem(vs1, 0, dw, seed)
            memory[:] = model.regs
        last = last_start <= n < len(cases)
        if last:
            model.regs[8:16] = [0] * 8
            model.regs[vs1] = 0
            model.set_elem(vs2, vl - 1, sew, 0x7C01)  # sole sNaN in v15
            memory[:] = model.regs
        scalar = fp_value(rng, max(16, sew))
        if sew < 64 and rng.randrange(3):
            scalar |= ((1 << (64 - sew)) - 1) << sew
        start = rng.choice((0, 0, 1, vl, vl + 1)) if boundary and not red else 0
        half_fma_boundary = (
            vlen == 256
            and (name, f3, sew, lm, vl, start, vm, rm)
            == ("macc", 5, 16, 8, 128, 0, 1, 0)
            and (vd, vs2, vs1) == (8, 8, 24)
            and scalar == 0xFFFFFFFFFFFFF003
            and model.elem(8, 10, 16) == 1
        )
        added = [i for i in range(vl) if vm or (model.regs[0] >> i) & 1]
        expected_flags = execute(
            model, name, sew, vl, vm, vd, vs2, vs1, scalar, f3 == 5, rm, start
        )
        if half_fma_boundary:
            assert model.elem(8, 10, 16) == 0x9003
            saw_half_fma_boundary = True
        if last:
            assert expected_flags == 16 and model.elem(vd, 0, 32) == 0x7FC00000
            last_lane.add(name)
        if os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1" and n == 0:
            model.regs[vd] ^= 1
        field = vs1 if code is None else code
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | vs2 << 20 | field << 15 | f3 << 12 | vd << 7 | 0x57
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_scalar.value = scalar
        dut.i_frm.value = rm
        activity.update({key: 0 for key in activity})
        ordered_launch_cycles.clear()
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        got_flags = 0
        pulses = 0
        for _ in range(100000):
            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
                pulses += 1
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout {name}")
        context = (
            f"{name} f3={f3} sew={sew} lmul={lm} vl={vl} start={start} vm={vm} rm={rm} "
            f"overlap={overlap}"
        )
        assert activity["inflight"] == 0, f"{context}: idle before lane drained"
        if red:
            assert activity["peak"] <= 1, f"{context}: overlapping ordered additions"
        if name in {"redosum", "redusum", "wredosum", "wredusum"}:
            key = (name, sew, vm)
            reduction_checks[key] = reduction_checks.get(key, 0) + 1
            if dw >= 32:
                # The unit skips an inactive element.
                additions = len(added) if sum_unit else vl
                assert len(ordered_launch_cycles) == additions, (
                    f"{context}: missing dedicated sum additions"
                )
        if sum_unit and name in {"redosum", "redusum"} and sew >= 32:
            # The queue hides register boundaries. A pair of elements with neither
            # active takes one clock, so after a long run of them the next active
            # element can come late. The queue is then empty, and a new register
            # adds its read time.
            interval = 4 if sew == 32 else 5
            for k in range(1, len(added)):
                gap = ordered_launch_cycles[k] - ordered_launch_cycles[k - 1]
                skipped = max(added[k] // 2 - added[k - 1] // 2 - 1, 0)
                per_register = vlen // sew
                crossed = added[k] // per_register - added[k - 1] // per_register
                late = 1 + skipped + (0 if vm else crossed * (6 + int(reg_data)))
                assert interval <= gap <= max(interval, late), (context, gap, late)
                ordered_checks += 1
                masked_ordered_checks += int(not vm)
            register_boundary_checks += int(vl > vlen // sew)
        elif name in {"redosum", "redusum"} and sew in (32, 64) and vl > 1:
            interval = 4 if sew == 32 else 5
            for k in range(1, vl):
                gap = ordered_launch_cycles[k] - ordered_launch_cycles[k - 1]
                if k % (vlen // sew):
                    assert gap == interval, context
                    ordered_checks += 1
                    masked_ordered_checks += int(not vm)
                else:
                    # Result capture advances the index. The next register
                    # needs ADDRESS, READ, optional READ2, CAPTURE, EXTRACT
                    # and OPERANDS before LAUNCH.
                    assert gap == interval + 6 + int(reg_data), (context, gap)
                    register_boundary_checks += 1
        if name == "mv_v_f":
            assert activity["launches"] == 0, f"{context}: broadcast used FP arithmetic"
            registers = (vl * sew + vlen - 1) // vlen - start * sew // vlen
            assert activity["writes"] == (registers if start < vl else 0)
        group = vlen // max(aw, dw)
        first_group = (start + group - 1) // group * group
        if name in {"mul", "macc", "wmacc"} and vm and vl >= first_group + group:
            assert activity["longest"] >= (group + lanes - 1) // lanes, (
                f"{context}: element launch bubbles"
            )
            assert activity["peak"] >= min(group, 4), f"{context}: serialized elements"
            assert activity["parallel"] == min(lanes, group), (
                f"{context}: did not launch a complete parallel beat"
            )
            throughput_checks += 1
        if not red and name not in {
            "eq",
            "ne",
            "lt",
            "le",
            "gt",
            "ge",
            "slide1up",
            "slide1down",
            "merge",
            "mv_v_f",
            "mv_s_f",
        }:
            active = [i for i in range(start, vl) if vm or (memory[0] >> i) & 1]
            assert activity["launches"] == len(active), (
                f"{context}: inactive lane launch"
            )
            beats = {i // lanes for i in active}
            assert activity["writes"] == len(beats), f"{context}: unpacked or lost beat"
        assert got_flags == expected_flags, (
            f"{context}: flags {got_flags:#x} != {expected_flags:#x}"
        )
        # The flags of all active elements leave in one pulse, after the
        # last element and before the engine reports idle; an instruction
        # that raises no flag sends no pulse.
        assert pulses == (1 if expected_flags else 0), (
            f"{context}: {pulses} flag pulses"
        )
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"{context}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
            )
    dut._log.info(
        "%d FP instruction/width/LMUL/rounding cases, %d directed sums and %d "
        "directed source overlaps checked",
        random_count,
        len(directed),
        len(overlaps),
    )
    if vlen == 256:
        assert saw_half_fma_boundary, "VLEN 256 stimulus missed the half FMA boundary"
    assert last_lane == {"wredosum", "wredusum"}
    assert register_boundary_checks > 0
    dut._log.info("%d sum register boundary checks", register_boundary_checks)
    assert ordered_checks > 0
    dut._log.info("%d ordered-add recurrence checks", ordered_checks)
    assert masked_ordered_checks > 0
    dut._log.info("%d masked sum recurrence checks", masked_ordered_checks)
    for (name, sew, vm), count in sorted(reduction_checks.items()):
        assert count > 0
        dut._log.info("%s sew=%d vm=%d: %d SoftFloat cases", name, sew, vm, count)
    assert throughput_checks > 0
    dut._log.info(
        "%d independent-element initiation interval checks", throughput_checks
    )

    # Reset an instruction with several arithmetic results still in flight.
    # A later broadcast must receive neither writes nor flags from that epoch.
    activity.update({key: 0 for key in activity})
    dut.i_insn.value = (
        0x24 << 26 | 1 << 25 | 8 << 20 | 24 << 15 | 1 << 12 | 16 << 7 | 0x57
    )
    dut.i_sew.value = 2
    dut.i_vl.value = vlen // 4
    dut.i_vstart.value = 0
    dut.i_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    for _ in range(100):
        if activity["inflight"] >= 4:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError("reset case never reached four in-flight elements")
    dut.i_rst.value = 1
    for _ in range(2):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    for _ in range(40):
        assert int(dut.o_idle.value)
        assert not int(dut.o_we.value)
        assert not int(dut.o_flags_valid.value)
        await FallingEdge(dut.i_clk)
    scalar = 0xFFFF_FFFF_7F80_0001
    dut.i_insn.value = 0x17 << 26 | 1 << 25 | 5 << 12 | 16 << 7 | 0x57
    dut.i_scalar.value = scalar
    dut.i_vl.value = vlen // 32
    dut.i_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    for _ in range(100):
        assert not int(dut.o_flags_valid.value)
        if int(dut.o_idle.value):
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError("broadcast after reset did not complete")
    assert memory[16] == sum((scalar & 0xFFFF_FFFF) << k for k in range(0, vlen, 32))

    # Abort each sum form after two results have fed back and a third addition
    # is pending. A fresh reduction must not inherit its accumulator or flags.
    reset_checks = 0
    for name, f6, _, _ in SPECS:
        if name not in {"redosum", "redusum", "wredosum", "wredusum"}:
            continue
        for sew in (16, 32, 64):
            if not allowed(name, sew) or geometry(name, sew)[1] < 32:
                continue
            dw = geometry(name, sew)[1]
            for vm in (0, 1):
                # The unit adds only the active half, which must still be three
                # elements or more.
                vl = (4 if sum_unit else 2) * vlen // sew
                model.regs = memory.copy()
                model.regs[0] = sum(1 << i for i in range(0, vl, 2))
                for i in range(vl):
                    model.set_elem(8, i, sew, reduction_patterns(sew)[3][2])
                model.set_elem(3, 0, dw, 0)
                memory[:] = model.regs
                before = memory.copy()
                activity.update({key: 0 for key in activity})
                dut.i_insn.value = (
                    f6 << 26 | vm << 25 | 8 << 20 | 3 << 15 | 1 << 12 | 5 << 7 | 0x57
                )
                dut.i_sew.value = sew.bit_length() - 4
                dut.i_vl.value = vl
                dut.i_frm.value = 0
                dut.i_valid.value = 1
                await FallingEdge(dut.i_clk)
                dut.i_valid.value = 0
                for _ in range(300):
                    if activity["launches"] >= 3 and activity["inflight"] == 1:
                        break
                    await FallingEdge(dut.i_clk)
                else:
                    raise AssertionError(f"{name}/{sew}/{vm}: no pending third sum")
                assert not activity["writes"]
                flags = dut.g_sum.u_sum.flags_q if sum_unit else dut.acc_flags_q
                assert int(flags.value) & 0x10
                dut.i_rst.value = 1
                for _ in range(2):
                    await FallingEdge(dut.i_clk)
                dut.i_rst.value = 0
                for _ in range(40):
                    assert int(dut.o_idle.value)
                    assert not int(dut.o_we.value)
                    assert not int(dut.o_flags_valid.value)
                    await FallingEdge(dut.i_clk)
                assert memory == before
                for i in range(vl):
                    model.set_elem(8, i, sew, reduction_patterns(sew)[2][i % 4])
                model.set_elem(3, 0, dw, 0)
                memory[:] = model.regs
                expected_flags = execute(model, name, sew, vl, vm, 5, 8, 3, 0, False, 0)
                assert expected_flags == 0
                dut.i_valid.value = 1
                await FallingEdge(dut.i_clk)
                dut.i_valid.value = 0
                for _ in range(5000):
                    assert not int(dut.o_flags_valid.value)
                    if int(dut.o_idle.value):
                        break
                    await FallingEdge(dut.i_clk)
                else:
                    raise AssertionError(f"{name}/{sew}/{vm}: restart timeout")
                assert memory == model.regs
                reset_checks += 1
    assert reset_checks == 16
    dut._log.info("%d ordered/unordered mid-reduction reset checks", reset_checks)
