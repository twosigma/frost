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
from collections import Counter, deque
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
    """Whether FP sums have their own dedicated unit."""
    return int(dut.SUM_UNIT.value) == 1 and int(dut.LANES.value) in (2, 4)


def op_beat_width(name: str, lanes: int) -> int:
    """Return dynamic beat width (2 for div/sqrt/cvt/estimate on 4-lane FP)."""
    if lanes == 4 and (
        name in {"div", "rdiv", "sqrt", "rec7", "rsqrt7"} or name.startswith("cvt")
    ):
        return 2
    return lanes


@cache
def sum_tree(
    vlen: int, lanes: int, reg_data: bool, aw: int, dw: int, vl: int
) -> list[tuple[int, int, int]]:
    """Build (cycle, left, right) nodes before seeing a mask, data or DUT trace.

    Leaf 0 is the seed, leaves 1..vl are source positions. Each new node
    gets the next number. An arriving leaf has priority over a second
    waiting partial. A returning node is available on the following clock.
    """
    # PRE, optional PRE2, SNAP, then one LANES-wide beat per cycle.
    # A destination-width group incurs READ, optional READ2 and CAPTURE,
    # plus ADDRESS for mixed widths. A full FIFO stalls the producer only
    # while there is enough buffered work to hide those gaps.
    per_group = vlen // dw
    gap = 2 + int(reg_data) + int(aw != dw)
    latency = {16: 3, 32: 4, 64: 5}[dw]
    available = deque([0])
    arrivals = {}
    returns: dict[int, int] = {}
    turn = 0
    for i in range(vl):
        beat = 3 + int(reg_data) + i // lanes + i // per_group * gap
        turn = max(turn + 1, beat + 1 + 2 * int(aw != dw))
        arrivals[turn] = i + 1
    nodes: list[tuple[int, int, int]] = []
    cycle = 0
    while len(nodes) < vl:
        cycle += 1
        assert cycle <= turn + (latency + 1) * vl
        if cycle in returns:
            available.append(returns[cycle])
        if cycle in arrivals:
            available.append(arrivals[cycle])
        if len(available) >= 2:
            left, right = available.pop(), available.popleft()
            nodes.append((cycle, left, right))
            returns[cycle + latency + 1] = vl + len(nodes)
    return nodes


def unordered_sum(
    model: Model,
    lanes: int,
    reg_data: bool,
    aw: int,
    dw: int,
    vl: int,
    vm: int,
    vd: int,
    vs2: int,
    vs1: int,
    rm: int,
) -> tuple[int, list[tuple[int, int]], int]:
    """Evaluate the positional tree, including exact widening and empty children."""
    nodes = sum_tree(model.vlen, lanes, reg_data, aw, dw, vl)
    values: list[int | None] = [model.elem(vs1, 0, dw)]
    ROUNDING.value = rm
    TININESS.value = 1
    FLAGS.value = 0
    for i in range(vl):
        if not vm and not (model.regs[0] >> i) & 1:
            values.append(None)
            continue
        x = model.elem(vs2, i, aw)
        values.append(x if aw == dw else convert(x, aw, dw, "ff", False, rm))
    pairs = []
    for _, left, right in nodes:
        a, b = values[left], values[right]
        if a is None or b is None:
            values.append(a if b is None else b)
        else:
            pairs.append((a, b))
            values.append(fp_call(dw, "add", a, b))
    result = values[-1]
    assert result is not None
    model.set_elem(vd, 0, dw, result)
    write = nodes[-1][0] + {16: 3, 32: 4, 64: 5}[dw] + 1
    return int(FLAGS.value), pairs, write


class UnorderedSumOracle:
    """Operand conservation for test_vec_fp_overlap's active-only input list."""

    def __init__(
        self,
        seed: int,
        active_elems: list[int],
        aw: int,
        dw: int,
        rm: int,
        vd: int = 0,
        owner: int = 0,
    ) -> None:
        """Seed the multiset with the initial accumulator and active inputs."""
        self.aw = aw
        self.dw = dw
        self.rm = rm
        self.vd = vd
        self.owner = owner
        self.mask = (1 << dw) - 1
        self.expected_launches = len(active_elems)
        self.pairs: list[tuple[int, int]] = []
        self.launches = 0
        self.flags = 0
        self.tokens: Counter[int] = Counter()
        self.tokens[seed & self.mask] += 1
        for x in active_elems:
            if aw != dw:
                ROUNDING.value = 0
                TININESS.value = 1
                FLAGS.value = 0
                x = convert(x, aw, dw, "ff", False, 0)
                self.flags |= int(FLAGS.value)
            self.tokens[x & self.mask] += 1

    def launch(self, a: int, b: int) -> None:
        """Consume two live tokens and insert their SoftFloat sum."""
        a &= self.mask
        b &= self.mask
        assert self.tokens[a] > 0, (
            f"unordered sum launch operand a={a:#x} not in pool {self.tokens}"
        )
        self.tokens[a] -= 1
        if self.tokens[a] == 0:
            del self.tokens[a]
        assert self.tokens[b] > 0, (
            f"unordered sum launch operand b={b:#x} not in pool {self.tokens}"
        )
        self.tokens[b] -= 1
        if self.tokens[b] == 0:
            del self.tokens[b]
        ROUNDING.value = self.rm
        TININESS.value = 1
        FLAGS.value = 0
        res = fp_call(self.dw, "add", a, b) & self.mask
        self.flags |= int(FLAGS.value)
        self.tokens[res] += 1
        self.launches += 1

    def finish(self) -> tuple[int, int]:
        """Return final (result, flags) after verifying zero synthetic zeros."""
        assert self.launches == self.expected_launches, (
            f"launch count {self.launches} != active count {self.expected_launches}"
        )
        assert sum(self.tokens.values()) == 1, f"pool did not collapse: {self.tokens}"
        (val,) = self.tokens.keys()
        return val, self.flags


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
    """Widen 1.0 and 2.0 into a sum from +0.0 and check for 3.0.

    The second addition needs the first result. The ordered form holds its
    operands through conversion and addition. The interleaved unit converts
    both sources up front and launches two destination-width additions.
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
                if name == "wredosum":
                    # Two cycles to widen, four to add, one to relaunch.
                    assert launch_cycles[1] - launch_cycles[0] == 2 + 4 + 1
                else:
                    # Unordered widening pipelines u_widen and launches same-width adds.
                    assert launch_cycles[1] - launch_cycles[0] == (
                        5 if sew == 16 else 6
                    )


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
    ordered_launch_pairs: list[tuple[int, int]] = []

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
                ordered_launch_pairs.append(
                    (
                        int(dut.u_ordered_sum.i_a.value),
                        int(dut.u_ordered_sum.i_acc.value),
                    )
                )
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
        unordered_pipelined = sum_unit and name in {"redusum", "wredusum"}
        if unordered_pipelined and vl:
            expected_flags, expected_pairs, write_cycle = unordered_sum(
                model, int(dut.LANES.value), reg_data, aw, dw, vl, vm, vd, vs2, vs1, rm
            )
        else:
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
        ordered_launch_pairs.clear()
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        got_flags = 0
        pulses = 0
        for elapsed in range(1, 100001):
            if name == "mv_s_f":
                # PRE unboxes. FORMAT reserves the write for WRITE.
                insert = start == 0 and vl != 0
                assert bool(dut.o_we.value) == (insert and elapsed == 3)
                assert bool(dut.o_pmu_fp.value) == bool(dut.o_we.value)
                if dut.o_we.value:
                    assert int(dut.o_waddr.value) == vd
                    assert int(dut.o_wbe.value) == (1 << (sew // 8)) - 1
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
        if name == "mv_s_f":
            assert activity["launches"] == 0, context
            assert activity["writes"] == int(start == 0 and vl != 0), context
        if unordered_pipelined and vl:
            assert ordered_launch_pairs == expected_pairs, context
            # Owner retirement follows the write. A nonzero flag pulse
            # holds o_idle low for that one additional observation.
            assert elapsed == write_cycle + 1 + int(bool(expected_flags)), context
        assert activity["inflight"] == 0, f"{context}: idle before lane drained"
        if name in {"redosum", "wredosum"} or (
            not sum_unit and name in {"redusum", "wredusum"}
        ):
            assert activity["peak"] <= 1, f"{context}: overlapping ordered additions"
        if unordered_pipelined and vm and vl >= 8:
            assert activity["peak"] >= 2, (
                f"{context}: unordered sum did not interleave in adder pipeline"
            )
        if name in {"redosum", "redusum", "wredosum", "wredusum"}:
            key = (name, sew, vm)
            reduction_checks[key] = reduction_checks.get(key, 0) + 1
            if dw >= 16:
                # With the unit each active element accounts for one add.
                additions = len(added) if sum_unit else vl
                assert len(ordered_launch_cycles) == additions, (
                    f"{context}: missing dedicated sum additions"
                )
        if sum_unit and name == "redosum" and sew >= 16:
            # The queue hides register boundaries. A beat with no elements
            # active takes one clock, so after a long run of them the next active
            # element can come late. The queue is then empty, and a new register
            # adds its read time.
            interval = 3 if sew == 16 else 4
            for k in range(1, len(added)):
                gap = ordered_launch_cycles[k] - ordered_launch_cycles[k - 1]
                skipped = max(added[k] // lanes - added[k - 1] // lanes - 1, 0)
                per_register = vlen // sew
                crossed = added[k] // per_register - added[k - 1] // per_register
                late = 1 + skipped + (0 if vm else crossed * (6 + int(reg_data)))
                assert interval <= gap <= max(interval, late), (context, gap, late)
                ordered_checks += 1
                masked_ordered_checks += int(not vm)
            register_boundary_checks += int(vl > vlen // sew)
        elif (
            not sum_unit
            and name in {"redosum", "redusum"}
            and sew in (16, 32, 64)
            and vl > 1
        ):
            interval = 3 if sew == 16 else 4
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
        if name in {"eq", "ne", "lt", "le", "gt", "ge"}:
            active = [i for i in added if i >= start]
            assert activity["launches"] == len(active), (
                f"{context}: inactive compare lane launch"
            )
            assert activity["writes"] == (1 if active else 0), (
                f"{context}: streamed compare must emit a single mask write"
            )
            if vm and start == 0 and vl >= group and lanes in (2, 4):
                assert activity["parallel"] == min(lanes, group), (
                    f"{context}: compare did not launch full parallel beat"
                )
        if name in {"redmin", "redmax"}:
            active = [i for i in added if i >= start]
            assert activity["writes"] == (1 if start < vl else 0), (
                f"{context}: redmin/redmax write count mismatch"
            )
            if lanes in (2, 4):
                assert activity["launches"] == len(active), (
                    f"{context}: redmin/redmax launch count != active elements"
                )
                if vm and start == 0 and vl >= 8:
                    assert activity["peak"] >= 2, (
                        f"{context}: redmin/redmax did not overlap in pipeline"
                    )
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
            bw = op_beat_width(name, lanes)
            beats = {i // bw for i in active}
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
                flags = dut.g_sum.u_sum.flags_q if sum_unit else dut.acc_flags_q
                for _ in range(300):
                    if (
                        activity["launches"] >= 3
                        and activity["inflight"] >= 1
                        and (int(flags.value) & 0x10)
                    ):
                        break
                    await FallingEdge(dut.i_clk)
                else:
                    raise AssertionError(f"{name}/{sew}/{vm}: no pending third sum")
                assert not activity["writes"]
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


def _special_fp_values(sew: int) -> tuple[int, ...]:
    """IEEE-754 corner values: ±0, ±subnormal, ±1, ±max, ±Inf, qNaN, sNaN."""
    if sew == 16:
        return (
            0x0000,  # +0.0
            0x8000,  # -0.0
            0x0001,  # +min subnormal
            0x8001,  # -min subnormal
            0x03FF,  # +max subnormal
            0x0400,  # +min normal
            0x3C00,  # +1.0
            0xBC00,  # -1.0
            0x7BFF,  # +max finite
            0xFBFF,  # -max finite
            0x7C00,  # +Inf
            0xFC00,  # -Inf
            0x7E00,  # canonical qNaN
            0x7E55,  # payload qNaN
            0xFEAA,  # negative payload qNaN
            0x7C01,  # sNaN
            0xFC02,  # negative sNaN
        )
    if sew == 32:
        return (
            0x0000_0000,
            0x8000_0000,
            0x0000_0001,
            0x8000_0001,
            0x007F_FFFF,
            0x0080_0000,
            0x3F80_0000,
            0xBF80_0000,
            0x7F7F_FFFF,
            0xFF7F_FFFF,
            0x7F80_0000,
            0xFF80_0000,
            0x7FC0_0000,
            0x7FC1_2345,
            0xFFC5_4321,
            0x7F80_0001,
            0xFF80_0002,
        )
    return (
        0x0000_0000_0000_0000,
        0x8000_0000_0000_0000,
        0x0000_0000_0000_0001,
        0x8000_0000_0000_0001,
        0x000F_FFFF_FFFF_FFFF,
        0x0010_0000_0000_0000,
        0x3FF0_0000_0000_0000,
        0xBFF0_0000_0000_0000,
        0x7FEF_FFFF_FFFF_FFFF,
        0xFFEF_FFFF_FFFF_FFFF,
        0x7FF0_0000_0000_0000,
        0xFFF0_0000_0000_0000,
        0x7FF8_0000_0000_0000,
        0x7FF8_1234_5678_9ABC,
        0xFFF8_CBA9_8765_4321,
        0x7FF0_0000_0000_0001,
        0xFFF0_0000_0000_0002,
    )


@cocotb.test()
async def cmp_and_redminmax_corners(dut: Any) -> None:
    """Directed and randomized RVV/IEEE-754 checks for streamed vmfeq..vmfge and vfredmin/max."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    lanes = int(dut.LANES.value)
    model = Model(vlen)
    memory = [0] * 32
    stats = dict(writes=0, launches=0, inflight=0, peak=0, parallel=0, pmu_fp=0)

    async def memory_port() -> None:
        stage1 = 0
        while True:
            await FallingEdge(dut.i_clk)
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            launch = int(dut.lane_launch.value).bit_count()
            ret = int(dut.lane_returns.value).bit_count()
            if int(dut.i_rst.value):
                stats.update({k: 0 for k in stats})
            else:
                stats["inflight"] += launch - ret
                assert stats["inflight"] >= 0
                stats["peak"] = max(stats["peak"], stats["inflight"])
                stats["parallel"] = max(stats["parallel"], launch)
                stats["writes"] += we
                stats["launches"] += launch
                stats["pmu_fp"] += int(dut.o_pmu_fp.value)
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
    for pin in (
        "i_valid",
        "i_prepare",
        "i_insn",
        "i_vl",
        "i_vstart",
        "i_scalar",
        "i_frm",
        "i_rdata",
    ):
        getattr(dut, pin).value = 0
    dut.i_sew.value = 2
    dut.i_rw_mask.value = 0xFFFFFFFF
    dut.i_wr_mask.value = 0xFFFFFFFF
    cocotb.start_soon(memory_port())
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    async def run_one(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        scalar: int,
        start: int,
        label: str,
        prepare_hazard: bool = False,
    ) -> None:
        memory[:] = model.regs
        active = [i for i in range(start, vl) if vm or ((model.regs[0] >> i) & 1)]
        expected_flags = execute(
            model, name, sew, vl, vm, vd, vs2, vs1, scalar, f3 == 5, 0, start
        )
        stats.update({k: 0 for k in stats})
        dut.i_prepare.value = 0
        dut.i_rw_mask.value = 0xFFFFFFFF
        dut.i_wr_mask.value = 0xFFFFFFFF
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | vs2 << 20 | vs1 << 15 | f3 << 12 | vd << 7 | 0x57
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_scalar.value = scalar
        dut.i_frm.value = 0
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        if prepare_hazard:
            # Present a prepared forwardable vfadd.vv at a different SEW while
            # the reduction/compare drains in IDLE to verify prepare_forward_q
            # never clobbers live lane_kind_q/lane_op_q/dw.
            prep_sew = 3 if sew != 64 else 2
            dut.i_insn.value = (
                (0x00 << 26)
                | (1 << 25)
                | (12 << 20)
                | (14 << 15)
                | (1 << 12)
                | (10 << 7)
                | 0x57
            )
            dut.i_sew.value = prep_sew
            dut.i_vl.value = vlen // (8 << prep_sew)
            dut.i_vstart.value = 0
            dut.i_wr_mask.value = 1 << 10
            dut.i_rw_mask.value = (1 << 10) | (1 << 12) | (1 << 14)
            dut.i_prepare.value = 1
        got_flags = 0
        pulses = 0
        for _ in range(20000):
            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
                pulses += 1
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout {label}")
        dut.i_prepare.value = 0
        dut.i_rw_mask.value = 0xFFFFFFFF
        dut.i_wr_mask.value = 0xFFFFFFFF
        ctx = f"{label} ({name} f3={f3} sew={sew} vl={vl} vstart={start} vm={vm} vd={vd} vs2={vs2} vs1={vs1})"
        assert stats["inflight"] == 0, f"{ctx}: non-zero inflight at idle"
        assert got_flags == expected_flags, (
            f"{ctx}: flags {got_flags:#x} != {expected_flags:#x}"
        )
        assert pulses == (1 if expected_flags else 0), f"{ctx}: flag pulses={pulses}"
        if name in {"redmin", "redmax"}:
            assert stats["writes"] == (1 if start < vl else 0), f"{ctx}: writes"
            if lanes in (2, 4):
                assert stats["launches"] == len(active), f"{ctx}: launches"
                expected_beats = len({i // lanes for i in active})
                assert stats["pmu_fp"] == expected_beats, (
                    f"{ctx}: pmu_fp {stats['pmu_fp']} != {expected_beats}"
                )
        else:
            assert stats["writes"] == (1 if active else 0), f"{ctx}: writes"
            assert stats["launches"] == len(active), f"{ctx}: launches"
            expected_beats = len({i // lanes for i in active})
            assert stats["pmu_fp"] == expected_beats, (
                f"{ctx}: pmu_fp {stats['pmu_fp']} != {expected_beats}"
            )
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"{ctx}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
            )

    rng = random.Random(20261225 + vlen)
    cmp_ops = [
        ("eq", 0x18, 1),
        ("eq", 0x18, 5),
        ("le", 0x19, 1),
        ("le", 0x19, 5),
        ("lt", 0x1B, 1),
        ("lt", 0x1B, 5),
        ("ne", 0x1C, 1),
        ("ne", 0x1C, 5),
        ("gt", 0x1D, 5),
        ("ge", 0x1F, 5),
    ]
    checked = 0

    # 1. Directed FP compare corners across SEW=16/32/64:
    #    quiet vs signaling NaN, -0.0 vs +0.0, aliasing (vd==vs2, vd==vs1, vd==v0,
    #    vd inside multi-reg vs2), odd vstart, partial/all-masked, trailing masked beats,
    #    vl==0, vstart>=vl, fractional and multi-reg LMUL.
    for sew in (16, 32, 64):
        specials = _special_fp_values(sew)
        per_reg = vlen // sew
        nan_box = ((1 << (64 - sew)) - 1) << sew if sew < 64 else 0
        for name, f6, f3 in cmp_ops:
            for tag, vl, start, vm, mask_pat, vd, vs2, vs1, s_idx in (
                ("full_specials", 2 * per_reg, 0, 1, -1, 4, 8, 16, 0),
                ("qnan_vs_snan", per_reg + 3, 0, 1, -1, 5, 8, 16, 12),
                ("snan_scalar", per_reg + 1, 0, 1, -1, 6, 8, 16, 15),
                ("neg_zero", per_reg, 0, 1, -1, 7, 8, 16, 1),
                ("odd_vstart", 2 * per_reg - 1, 3, 0, 0xA5A5_5A5A, 4, 8, 16, 6),
                ("trailing_masked", 2 * per_reg, 0, 0, 0x3, 4, 8, 16, 15),
                ("all_masked", 2 * per_reg, 0, 0, 0x0, 4, 8, 16, 15),
                ("vl_zero", 0, 0, 1, -1, 4, 8, 16, 15),
                ("vstart_ge_vl", 4, 5, 1, -1, 4, 8, 16, 15),
                ("alias_vd_vs2", 2 * per_reg, 0, 1, -1, 8, 8, 16, 6),
                ("alias_vd_vs2_hi", 2 * per_reg, 0, 1, -1, 9, 8, 16, 6),
                ("alias_vd_vs1", 2 * per_reg, 0, 1, -1, 16, 8, 16, 6),
                ("alias_vd_v0", per_reg + 2, 1, 0, 0x5555_AAAA, 0, 8, 16, 12),
            ):
                for r in range(32):
                    model.regs[r] = rng.getrandbits(vlen)
                model.regs[0] = (
                    ((1 << vlen) - 1)
                    if mask_pat == -1
                    else (mask_pat & ((1 << vlen) - 1))
                )
                for i in range(max(vl, 1)):
                    a_v = specials[i % len(specials)]
                    b_v = specials[(i * 3 + 1) % len(specials)]
                    # Put sNaN in masked-off/prestart/tail slots for all_masked/trailing_masked
                    if tag in {"all_masked", "trailing_masked"} and i >= 2:
                        a_v = specials[15]
                        b_v = specials[16]
                    model.set_elem(vs2, i, sew, a_v)
                    if f3 == 1:
                        model.set_elem(vs1, i, sew, b_v)
                scalar = nan_box | specials[s_idx]
                await run_one(
                    name, f6, f3, sew, vl, vm, vd, vs2, vs1, scalar, start, f"cmp_{tag}"
                )
                checked += 1

    # 2. Directed vfredmin.vs / vfredmax.vs corners across SEW=16/32/64:
    #    vl==0, all-masked with sNaN seed (must preserve raw sNaN & fflags==0),
    #    single active, odd/even active counts, all-NaN -> canonical qNaN,
    #    -0.0 vs +0.0 only, single sNaN at last element, LMUL=8 full,
    #    vd==vs1, vd==vs2, vd==v0, vd overlapping interior of vs2.
    for sew in (16, 32, 64):
        specials = _special_fp_values(sew)
        per_reg = vlen // sew
        for name, f6 in (("redmin", 0x05), ("redmax", 0x07)):
            for tag, vl, vm, mask_pat, vd, vs2, vs1, mode in (
                ("vl_zero", 0, 1, -1, 4, 8, 3, "mix"),
                ("all_masked_snan_seed", 2 * per_reg, 0, 0, 4, 8, 3, "snan_seed"),
                ("single_elem", 1, 1, -1, 4, 8, 3, "signed_zero"),
                ("two_elems_zero", 2, 1, -1, 4, 8, 3, "signed_zero"),
                ("odd_3", 3, 1, -1, 4, 8, 3, "mix"),
                ("odd_7", 7, 1, -1, 4, 8, 3, "mix"),
                ("all_qnan", per_reg + 3, 1, -1, 4, 8, 3, "all_qnan"),
                ("all_nan_one_snan", per_reg + 5, 1, -1, 4, 8, 3, "one_snan_last"),
                ("sparse_mask", 3 * per_reg, 0, 0x0010_0401_0002, 4, 8, 3, "mix"),
                ("full_m8", 8 * per_reg, 1, -1, 4, 8, 3, "mix"),
                ("alias_vd_vs1", 2 * per_reg, 1, -1, 3, 8, 3, "mix"),
                ("alias_vd_vs2", 2 * per_reg, 1, -1, 8, 8, 3, "mix"),
                ("alias_vd_vs2_mid", 4 * per_reg, 1, -1, 10, 8, 3, "mix"),
                ("alias_vd_v0", 2 * per_reg, 0, 0xA55A_33CC, 0, 8, 3, "mix"),
            ):
                for r in range(32):
                    model.regs[r] = rng.getrandbits(vlen)
                model.regs[0] = (
                    ((1 << vlen) - 1)
                    if mask_pat == -1
                    else (mask_pat & ((1 << vlen) - 1))
                )
                if mode == "snan_seed":
                    model.set_elem(vs1, 0, sew, specials[15])
                    for i in range(vl):
                        model.set_elem(vs2, i, sew, specials[16])
                elif mode == "signed_zero":
                    model.set_elem(vs1, 0, sew, specials[0])  # +0.0
                    for i in range(vl):
                        model.set_elem(vs2, i, sew, specials[1 if i % 2 == 0 else 0])
                elif mode == "all_qnan":
                    model.set_elem(vs1, 0, sew, specials[13])  # non-canonical qNaN
                    for i in range(vl):
                        model.set_elem(vs2, i, sew, specials[14 if i % 2 else 13])
                elif mode == "one_snan_last":
                    model.set_elem(vs1, 0, sew, specials[13])
                    for i in range(vl):
                        model.set_elem(
                            vs2, i, sew, specials[15] if i == vl - 1 else specials[14]
                        )
                else:
                    model.set_elem(vs1, 0, sew, specials[6])
                    for i in range(vl):
                        model.set_elem(vs2, i, sew, specials[i % len(specials)])
                await run_one(
                    name, f6, 1, sew, vl, vm, vd, vs2, vs1, 0, 0, f"red_{tag}"
                )
                checked += 1

    # 3. Randomized differential stress across SEW=16/32/64 and LMUL settings
    # supported by each width. The vector length stays within its chosen
    # group. Nonzero compare starts and high-register overlaps stress the
    # executor directly.
    for trial in range(120):
        sew = rng.choice((16, 32, 64))
        lm = rng.choice((0.125, 0.25, 0.5, 1, 2, 4, 8))
        if sew > 64 * lm:
            lm = 1
        vlmax = int(vlen // sew * lm)
        vl = rng.choice((0, 1, 2, 3, vlmax, rng.randrange(vlmax + 1)))
        vl = min(vl, vlmax)
        assert 0 <= vl <= vlmax, (
            f"vector length outside selected group: {sew=} {lm=} {vl=} {vlmax=}"
        )
        vm = rng.randrange(2)
        specials = _special_fp_values(sew)
        for r in range(32):
            val = 0
            for k in range(vlen // sew):
                elem = (
                    rng.choice(specials)
                    if rng.randrange(3) == 0
                    else fp_value(rng, sew)
                )
                val |= elem << (k * sew)
            model.regs[r] = val
        model.regs[0] = rng.getrandbits(vlen)
        if trial % 2 == 0:
            name, f6, f3 = rng.choice(cmp_ops)
            start = rng.choice((0, 0, 1, 2, 3, vl, vl + 1))
            vd = rng.choice((0, 4, 8, 16))
            vs2, vs1 = 8, 16
            scalar = rng.choice(specials) if rng.randrange(2) else fp_value(rng, sew)
            if sew < 64 and rng.randrange(4):
                scalar |= ((1 << (64 - sew)) - 1) << sew
            await run_one(
                name, f6, f3, sew, vl, vm, vd, vs2, vs1, scalar, start, f"rand_{trial}"
            )
        else:
            name, f6 = rng.choice((("redmin", 0x05), ("redmax", 0x07)))
            vd = rng.choice((0, 3, 4, 8))
            vs2, vs1 = 8, 3
            await run_one(name, f6, 1, sew, vl, vm, vd, vs2, vs1, 0, 0, f"rand_{trial}")
        checked += 1

    # 4. Split-issue i_prepare hazard during IDLE collapse/drain: a prepared
    #    forwardable vfadd.vv at a different SEW sits behind vfredmin/max or
    #    vmfeq while the active reduction/compare finishes in IDLE.
    for sew in (16, 32, 64):
        specials = _special_fp_values(sew)
        per_reg = vlen // sew
        for name, f6 in (("redmin", 0x05), ("redmax", 0x07), ("eq", 0x18)):
            for r in range(32):
                model.regs[r] = rng.getrandbits(vlen)
            model.regs[0] = (1 << vlen) - 1
            vl = 2 * per_reg
            model.set_elem(3, 0, sew, specials[6])
            for i in range(vl):
                model.set_elem(8, i, sew, specials[i % len(specials)])
                model.set_elem(16, i, sew, specials[(i * 3 + 1) % len(specials)])
            await run_one(
                name,
                f6,
                1,
                sew,
                vl,
                1,
                4,
                8,
                3 if name in {"redmin", "redmax"} else 16,
                0,
                0,
                f"prep_hazard_{name}_e{sew}",
                prepare_hazard=True,
            )
            checked += 1

    dut._log.info(
        "%d directed + randomized FP compare & vfredmin/max corner cases checked (VLEN=%d)",
        checked,
        vlen,
    )


@cocotb.test()
async def zerobubble_and_maskskip_corners(dut: Any) -> None:
    """Verify zero-bubble startup/output, sparse/all-zero mask skip, and slide constant time."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    lanes = int(dut.LANES.value)
    model = Model(vlen)
    memory = [0] * 32
    stats = dict(writes=0, launches=0, inflight=0)

    async def memory_port() -> None:
        stage1 = 0
        while True:
            await FallingEdge(dut.i_clk)
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            launch = int(dut.lane_launch.value).bit_count()
            ret = int(dut.lane_returns.value).bit_count()
            if int(dut.i_rst.value):
                stats.update({k: 0 for k in stats})
            else:
                stats["inflight"] += launch - ret
                assert stats["inflight"] >= 0
                stats["writes"] += we
                stats["launches"] += launch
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
    for pin in (
        "i_valid",
        "i_prepare",
        "i_insn",
        "i_vl",
        "i_vstart",
        "i_scalar",
        "i_frm",
        "i_rdata",
    ):
        getattr(dut, pin).value = 0
    dut.i_sew.value = 2
    dut.i_rw_mask.value = 0xFFFFFFFF
    dut.i_wr_mask.value = 0xFFFFFFFF
    cocotb.start_soon(memory_port())
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    async def run_one(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        scalar: int,
        start: int,
        label: str,
    ) -> int:
        memory[:] = model.regs
        expected_flags = execute(
            model, name, sew, vl, vm, vd, vs2, vs1, scalar, f3 == 5, 0, start
        )
        stats.update({k: 0 for k in stats})
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | vs2 << 20 | vs1 << 15 | f3 << 12 | vd << 7 | 0x57
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_scalar.value = scalar
        dut.i_frm.value = 0
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        got_flags = 0
        pulses = 0
        cycles = 1
        for _ in range(25000):
            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
                pulses += 1
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
            cycles += 1
        else:
            raise AssertionError(f"timeout {label}")
        ctx = f"{label} ({name} sew={sew} vl={vl} vstart={start} vm={vm} vd={vd} vs2={vs2} vs1={vs1})"
        assert stats["inflight"] == 0, f"{ctx}: non-zero inflight at idle"
        assert got_flags == expected_flags, (
            f"{ctx}: flags {got_flags:#x} != {expected_flags:#x}"
        )
        assert pulses == (1 if expected_flags else 0), f"{ctx}: pulses={pulses}"
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"{ctx}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
            )
        return cycles

    rng = random.Random(20261226 + vlen + lanes)
    checked = 0

    def fill_snan_and_valid(sew: int, vd: int, vs2: int, vs1: int, count: int) -> None:
        specials = _special_fp_values(sew)
        for r in range(32):
            model.regs[r] = rng.getrandbits(vlen)
        for i in range(count):
            # Alternate sNaN with finite values so any accidental masked launch raises NV
            a_v = specials[15] if i % 3 == 0 else specials[6 + (i % 4)]
            b_v = specials[16] if i % 5 == 0 else specials[2 + (i % 7)]
            model.set_elem(vs2, i, sew, a_v)
            model.set_elem(vs1, i, sew, b_v)
            model.set_elem(vd, i, sew, specials[i % len(specials)])

    # 1. All-zero v0 across m1/m4/m8 (including div/sqrt/widen/narrow/cmp/redmax).
    for sew in (16, 32, 64):
        per_reg = vlen // sew
        for name, f6, f3, vs1_val, lm in (
            ("add", 0x00, 1, 16, 1),
            ("add", 0x00, 1, 16, 4),
            ("macc", 0x2C, 1, 16, 8),
            ("div", 0x20, 1, 16, 4),
            ("sqrt", 0x13, 1, 0, 4),
            ("eq", 0x18, 1, 16, 4),
            ("redmax", 0x07, 1, 3, 4),
        ):
            vl = lm * per_reg
            fill_snan_and_valid(sew, 24, 8, vs1_val if name != "sqrt" else 16, vl)
            model.regs[0] = 0
            cyc = await run_one(
                name, f6, f3, sew, vl, 0, 24, 8, vs1_val, 0, 0, f"allzero_{name}_m{lm}"
            )
            if name in ("div", "sqrt"):
                assert cyc <= 7 + int(reg_data), (name, sew, lm, cyc)
            checked += 1

    # 2. Sparse masks + stray prestart/tail v0 bits + final-reg masked-skip.
    for sew in (16, 32, 64):
        per_reg = vlen // sew
        vl_m4 = 4 * per_reg
        vl_m8 = 8 * per_reg
        mask_all = (1 << vlen) - 1
        sparse_cases = [
            ("only_bit0", vl_m4, 0, 1),
            ("only_mid_reg", vl_m4, 0, 1 << (2 * per_reg + 1)),
            ("only_last_elem", vl_m4, 0, 1 << (vl_m4 - 1)),
            ("final_reg_skipped", vl_m4, 0, (1 << 0) | (1 << (per_reg + 1))),
            ("skip_middle_regs", vl_m8, 0, (1 << 1) | (1 << (7 * per_reg - 1))),
            (
                "stray_prestart_tail_zero",
                vl_m4 - 2,
                per_reg + 1,
                mask_all ^ (((1 << (vl_m4 - 2 - (per_reg + 1))) - 1) << (per_reg + 1)),
            ),
            (
                "stray_prestart_tail_one",
                vl_m4 - 1,
                per_reg + 1,
                (
                    mask_all
                    & ~(((1 << (vl_m4 - 1 - (per_reg + 1))) - 1) << (per_reg + 1))
                )
                | (1 << (2 * per_reg + 1)),
            ),
            (
                "odd_vstart_skip_to_end",
                vl_m4,
                3,
                (1 << 0) | (1 << 1) | (1 << 2) | (1 << (3 * per_reg)),
            ),
            ("vstart_eq_vl_stray", per_reg, per_reg, mask_all),
            ("vl_zero_stray", 0, 0, mask_all),
        ]
        for name, f6, f3, vs1_arg in (
            ("add", 0x00, 1, 16),
            ("macc", 0x2C, 1, 16),
            ("div", 0x20, 1, 16),
            ("sqrt", 0x13, 1, 0),
        ):
            for tag, vl, start, v0_pat in sparse_cases:
                if vl > 8 * per_reg or (vl > 4 * per_reg and name in ("div", "sqrt")):
                    continue
                fill_snan_and_valid(sew, 24, 8, 16, max(vl, 1))
                model.regs[0] = v0_pat & mask_all
                await run_one(
                    name,
                    f6,
                    f3,
                    sew,
                    vl,
                    0,
                    24,
                    8,
                    vs1_arg,
                    0,
                    start,
                    f"sparse_{name}_{tag}",
                )
                checked += 1

    # 3. Widening and narrowing masked-skip across multiple registers (raddr recomputation!).
    for sew in (16, 32):
        per_reg = vlen // sew
        vl = 2 * per_reg  # LMUL=2 -> wide dest/src spans 4 regs
        mask_all = (1 << vlen) - 1
        wide_narrow_masks = [
            0,
            1 << (vl - 1),
            (1 << 0) | (1 << (per_reg + 1)),
            (1 << (per_reg // 2 + 1)) | (1 << (vl - 2)),
            mask_all ^ (((1 << (vl - 3)) - 1) << 3),
        ]
        for name, f6, f3, vs1_arg in (
            ("wadd", 0x30, 1, 4),
            ("wadd_w", 0x34, 1, 4),
            ("wmacc", 0x3C, 1, 4),
            ("cvt12", 0x12, 1, 12),  # vfwcvt.f.f.v
            ("cvt20", 0x12, 1, 20),  # vfncvt.f.f.w
            ("cvt17", 0x12, 1, 17),  # vfncvt.x.f.w
        ):
            aw, dw, _, _ = geometry(name, sew)
            for m_idx, v0_pat in enumerate(wide_narrow_masks):
                for start in (0, 3):
                    for r in range(32):
                        model.regs[r] = rng.getrandbits(vlen)
                    sp_a = _special_fp_values(aw)
                    sp_b = _special_fp_values(sew)
                    sp_d = _special_fp_values(dw)
                    for i in range(vl):
                        model.set_elem(8, i, aw, sp_a[i % len(sp_a)])
                        if name not in ("cvt12", "cvt20", "cvt17"):
                            model.set_elem(4, i, sew, sp_b[(i * 3 + 1) % len(sp_b)])
                        model.set_elem(16, i, dw, sp_d[(i * 5 + 2) % len(sp_d)])
                    model.regs[0] = v0_pat & mask_all
                    await run_one(
                        name,
                        f6,
                        f3,
                        sew,
                        vl,
                        0,
                        16,
                        8,
                        vs1_arg,
                        0,
                        start,
                        f"wn_{name}_m{m_idx}_s{start}",
                    )
                    checked += 1

    # 4. Zvkt constant-time non-skip verification on vfslide1up.vf & vfslide1down.vf.
    for sew in (16, 32, 64):
        per_reg = vlen // sew
        nan_box = ((1 << (64 - sew)) - 1) << sew if sew < 64 else 0
        sc = nan_box | _special_fp_values(sew)[6]
        for name, f6 in (("slide1up", 0x0E), ("slide1down", 0x0F)):
            for lm in (1, 2):
                vl = lm * per_reg
                cycle_counts = []
                for v0_pat in (
                    0,
                    (1 << vlen) - 1,
                    int("55" * (vlen // 8), 16),
                    1 << (vl - 1),
                ):
                    fill_snan_and_valid(sew, 24, 8, 16, vl)
                    model.regs[0] = v0_pat & ((1 << vlen) - 1)
                    cyc = await run_one(
                        name, f6, 5, sew, vl, 0, 24, 8, 0, sc, 0, f"zvkt_{name}_m{lm}"
                    )
                    cycle_counts.append(cyc)
                    checked += 1
                assert len(set(cycle_counts)) == 1, (
                    f"Zvkt timing leak on {name} sew={sew} m{lm}: {cycle_counts}"
                )

    dut._log.info(
        "%d zero-bubble, sparse/all-zero mask-skip & Zvkt slide checks passed (VLEN=%d)",
        checked,
        vlen,
    )


@cocotb.test()
async def interleaved_usum_corners(dut: Any) -> None:
    """Check sum trees, masks, signed zeros, rounding and exception flags."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    sum_unit = has_sum_unit(dut)
    model = Model(vlen)
    memory = [0] * 32
    launches: list[tuple[int, int]] = []
    peak_inflight = [0]
    cur_inflight = [0]
    writes_seen = [0]

    async def memory_port() -> None:
        stage1 = 0
        while True:
            await FallingEdge(dut.i_clk)
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            ol = int(dut.ordered_launch.value)
            ov = int(dut.ordered_valid.value)
            if int(dut.i_rst.value):
                cur_inflight[0] = 0
                peak_inflight[0] = 0
                writes_seen[0] = 0
            else:
                if ol:
                    launches.append(
                        (
                            int(dut.u_ordered_sum.i_a.value),
                            int(dut.u_ordered_sum.i_acc.value),
                        )
                    )
                cur_inflight[0] += ol - ov
                peak_inflight[0] = max(peak_inflight[0], cur_inflight[0])
                writes_seen[0] += we
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            if we:
                for byte in range(vlen // 8):
                    if enable >> byte & 1:
                        m = 255 << (8 * byte)
                        memory[addr] = (memory[addr] & ~m) | (data & m)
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

    def fp_consts(w: int) -> dict[str, int]:
        if w == 16:
            return dict(
                p0=0x0000,
                n0=0x8000,
                one=0x3C00,
                none=0xBC00,
                pinf=0x7C00,
                ninf=0xFC00,
                snan=0x7C01,
                qnan=0x7E00,
                half=0x1000,
            )
        if w == 32:
            return dict(
                p0=0x0000_0000,
                n0=0x8000_0000,
                one=0x3F80_0000,
                none=0xBF80_0000,
                pinf=0x7F80_0000,
                ninf=0xFF80_0000,
                snan=0x7F80_0001,
                qnan=0x7FC0_0000,
                half=0x3380_0000,
            )
        return dict(
            p0=0x0000_0000_0000_0000,
            n0=0x8000_0000_0000_0000,
            one=0x3FF0_0000_0000_0000,
            none=0xBFF0_0000_0000_0000,
            pinf=0x7FF0_0000_0000_0000,
            ninf=0xFFF0_0000_0000_0000,
            snan=0x7FF0_0000_0000_0001,
            qnan=0x7FF8_0000_0000_0000,
            half=0x3CA0_0000_0000_0000,
        )

    async def run_red(
        name: str,
        f6: int,
        sew: int,
        vl: int,
        vm: int,
        rm: int,
        seed: int,
        elems: list[int],
        v0: int = 0,
        vstart: int = 0,
        tag: str = "",
    ) -> tuple[int, int, int]:
        aw, dw, _, _ = geometry(name, sew)
        vd, vs2, vs1 = 5, 8, 3
        for r in range(32):
            model.regs[r] = 0xA5A5_5A5A_A5A5_5A5A % (1 << vlen)
        model.regs[0] = v0 & ((1 << vlen) - 1)
        model.set_elem(vs1, 0, dw, seed)
        for i, val in enumerate(elems):
            model.set_elem(vs2, i, aw, val)
        memory[:] = model.regs
        unordered_pipe = sum_unit and name in {"redusum", "wredusum"}
        if unordered_pipe and vstart < vl:
            exp_flags, expected_pairs, write_cycle = unordered_sum(
                model, int(dut.LANES.value), reg_data, aw, dw, vl, vm, vd, vs2, vs1, rm
            )
        else:
            exp_flags = (
                execute(model, name, sew, vl, vm, vd, vs2, vs1, 0, False, rm, vstart)
                if vstart < vl
                else 0
            )
        launches.clear()
        peak_inflight[0] = 0
        cur_inflight[0] = 0
        writes_seen[0] = 0
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | vs2 << 20 | vs1 << 15 | 1 << 12 | vd << 7 | 0x57
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vl.value = vl
        dut.i_vstart.value = vstart
        dut.i_frm.value = rm
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        got_flags = 0
        pulses = 0
        for elapsed in range(1, 10001):
            if unordered_pipe and vstart < vl:
                assert bool(dut.o_we.value) == (elapsed == write_cycle), (
                    tag,
                    elapsed,
                    write_cycle,
                )

            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
                pulses += 1
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout {tag}")
        if unordered_pipe and vstart < vl:
            assert launches == expected_pairs, (tag, launches, expected_pairs)
        assert got_flags == exp_flags, f"{tag}: flags {got_flags:#x} != {exp_flags:#x}"
        assert pulses == (1 if exp_flags else 0), f"{tag}: pulses={pulses}"
        assert writes_seen[0] == (1 if vstart < vl else 0), (
            f"{tag}: writes={writes_seen[0]}"
        )
        assert memory == model.regs, (
            f"{tag}: vd={memory[vd]:#x} expected={model.regs[vd]:#x}"
        )
        return (
            memory[vd] & ((1 << dw) - 1),
            got_flags,
            peak_inflight[0],
        )

    checked = 0
    ops = [
        ("redosum", 0x03, 16),
        ("redusum", 0x01, 16),
        ("redosum", 0x03, 32),
        ("redusum", 0x01, 32),
        ("redosum", 0x03, 64),
        ("redusum", 0x01, 64),
        ("wredosum", 0x33, 16),
        ("wredusum", 0x31, 16),
        ("wredosum", 0x33, 32),
        ("wredusum", 0x31, 32),
    ]
    for name, f6, sew in ops:
        aw, dw, _, _ = geometry(name, sew)
        ca, cd = fp_consts(aw), fp_consts(dw)
        per_reg = vlen // aw
        vl_long = min(4 * per_reg, 32)
        if name in {"redusum", "wredusum"}:
            # Only the mask of an exact zero changes. In the interleaved
            # tree the quiet NaN reaches -Inf before the seed does.
            for mask in (0b111, 0b110):
                res, fl, _ = await run_red(
                    name,
                    f6,
                    sew,
                    3,
                    0,
                    0,
                    cd["pinf"],
                    [0, ca["ninf"], ca["qnan"]],
                    mask,
                    tag=f"inf_{name}_{sew}_{mask}",
                )
                assert (res, fl) == (cd["qnan"], 0 if sum_unit else 0x10)
                checked += 1
                if aw == dw and sew in (16, 32):
                    big = 0x7000 if sew == 16 else 0x4C00_0000
                    res, fl, _ = await run_red(
                        name,
                        f6,
                        sew,
                        3,
                        0,
                        0,
                        big,
                        [0, big | ca["n0"], ca["one"]],
                        mask,
                        tag=f"finite_{sew}_{mask}",
                    )
                    assert (res, fl) == ((0, 1) if sum_unit else (ca["one"], 0))
                    checked += 1
            rng = random.Random(907 + vlen + aw + dw)
            for rm in range(5):
                for vl in (3, per_reg - 1, per_reg + 1, 8 * per_reg - 1, 8 * per_reg):
                    mask = rng.getrandbits(vl)
                    # Exercise arbitrary bits and a signaling seed with the same
                    # mask. Both must write on the unmasked schedule.
                    for special in (False, True):
                        elems = [
                            rng.choice(_special_fp_values(aw))
                            if special
                            else rng.getrandbits(aw)
                            for _ in range(vl)
                        ]
                        seed = cd["snan"] if special else rng.getrandbits(dw)
                        await run_red(
                            name,
                            f6,
                            sew,
                            vl,
                            0,
                            rm,
                            seed,
                            elems,
                            mask,
                            tag=f"random_{name}_{sew}_{vl}_{rm}_{mask:#x}",
                        )
                        checked += 1
        for rm in range(5):
            # 1. All -0.0 with -0.0 seed MUST produce -0.0 in ALL 5 rounding modes
            # (proves zero synthetic +0.0 is ever injected!).
            res, fl, peak = await run_red(
                name,
                f6,
                sew,
                vl_long,
                1,
                rm,
                cd["n0"],
                [ca["n0"]] * vl_long,
                tag=f"all_n0_{name}_e{sew}_rm{rm}",
            )
            assert res == cd["n0"] and fl == 0, (name, sew, rm, hex(res), fl)
            if sum_unit and name in {"redusum", "wredusum"} and vl_long >= 8:
                assert peak >= 2, (name, sew, rm, peak)
            checked += 1

            # 2. Mixed -0.0 and +0.0: RDN (rm=2) produces -0.0; others produce +0.0.
            mixed = [ca["n0"] if k % 2 == 0 else ca["p0"] for k in range(vl_long)]
            res, fl, _ = await run_red(
                name,
                f6,
                sew,
                vl_long,
                1,
                rm,
                cd["n0"],
                mixed,
                tag=f"mixed_zero_{name}_e{sew}_rm{rm}",
            )
            want_zero = cd["n0"] if rm == 2 else cd["p0"]
            assert res == want_zero and fl == 0, (
                name,
                sew,
                rm,
                hex(res),
                hex(want_zero),
            )
            checked += 1

            # 3. Single active element (vl=1, and masked sole active in middle/end).
            res, fl, _ = await run_red(
                name,
                f6,
                sew,
                1,
                1,
                rm,
                cd["n0"],
                [ca["p0"]],
                tag=f"vl1_n0p0_{name}_e{sew}_rm{rm}",
            )
            assert res == want_zero and fl == 0
            checked += 1

            mid = vl_long // 2
            elems_s = [ca["snan"]] * vl_long
            elems_s[mid] = ca["n0"]
            res, fl, _ = await run_red(
                name,
                f6,
                sew,
                vl_long,
                0,
                rm,
                cd["n0"],
                elems_s,
                v0=(1 << mid),
                tag=f"single_masked_{name}_e{sew}_rm{rm}",
            )
            assert res == cd["n0"] and fl == 0, (name, sew, rm, hex(res), fl)
            checked += 1

        # 4. vl == 0, vstart > 0 (vstart >= vl), and all-masked preserve seed/vd with 0 flags.
        await run_red(name, f6, sew, 0, 1, 0, cd["snan"], [], tag=f"vl0_{name}_e{sew}")
        await run_red(
            name,
            f6,
            sew,
            0,
            1,
            0,
            cd["snan"],
            [],
            vstart=1,
            tag=f"vl0_vstart1_{name}_e{sew}",
        )
        await run_red(
            name,
            f6,
            sew,
            4,
            1,
            0,
            cd["snan"],
            [ca["snan"]] * 4,
            vstart=4,
            tag=f"vstart_eq_vl_{name}_e{sew}",
        )
        res, fl, _ = await run_red(
            name,
            f6,
            sew,
            vl_long,
            0,
            2,
            cd["snan"],
            [ca["snan"]] * vl_long,
            v0=0,
            tag=f"all_masked_snan_{name}_e{sew}",
        )
        assert res == cd["snan"] and fl == 0
        checked += 4

        # 5. Active sNaN vs masked sNaN, and +Inf + (-Inf) -> qNaN + NV.
        elems_inf = [ca["p0"]] * vl_long
        elems_inf[1] = ca["pinf"]
        elems_inf[vl_long - 2] = ca["ninf"]
        res, fl, _ = await run_red(
            name,
            f6,
            sew,
            vl_long,
            1,
            0,
            cd["p0"],
            elems_inf,
            tag=f"inf_cancel_{name}_e{sew}",
        )
        assert res == cd["qnan"] and (fl & 0x10), (name, sew, hex(res), fl)
        elems_snan = [ca["one"]] * vl_long
        elems_snan[vl_long - 1] = ca["snan"]
        res, fl, _ = await run_red(
            name,
            f6,
            sew,
            vl_long,
            1,
            0,
            cd["p0"],
            elems_snan,
            tag=f"active_snan_{name}_e{sew}",
        )
        assert res == cd["qnan"] and (fl & 0x10), (name, sew, hex(res), fl)
        # Non-associative tie pattern across multi-register vl.
        elems_tie = [ca["one"], ca["half"], ca["none"], ca["half"]] * (vl_long // 4)
        for rm in range(5):
            await run_red(
                name,
                f6,
                sew,
                len(elems_tie),
                1,
                rm,
                cd["one"],
                elems_tie,
                tag=f"tie_{name}_e{sew}_rm{rm}",
            )
            checked += 1
        checked += 2

    dut._log.info(
        "%d interleaved usum / FP16 sum corner checks passed (VLEN=%d SUM_UNIT=%d)",
        checked,
        vlen,
        int(sum_unit),
    )


@cocotb.test()
async def test_lanes4_2plus2_regressions(dut: Any) -> None:
    """Verify dynamic 2-lane beat_width ops, lite-lane widening FMA, and FP64 read-ahead."""
    start_clock_in_reset(dut, 10)
    vlen = len(dut.o_wdata)
    lanes = int(dut.LANES.value)
    reg_data = int(dut.VRF_REG_DATA.value)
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
    if hasattr(dut, "i_block_next"):
        dut.i_block_next.value = 0
        dut.i_refill_fault.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)
    rng = random.Random(20261227 + vlen + lanes)
    model = Model(vlen)
    memory = [0] * 32

    async def exec_op(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        vl: int,
        vm: int,
        rm: int,
        vd: int,
        vs2: int,
        vs1: int,
        start: int = 0,
        scalar: int = 0,
        v0: int = -1,
        max_cycles: int = 600,
        stall_cycles: frozenset[int] = frozenset(),
    ) -> tuple[int, int, bool]:
        for r in range(32):
            memory[r] = rng.getrandbits(vlen)
        if v0 >= 0:
            memory[0] = v0 & ((1 << vlen) - 1)
        # Inject signaling NaNs into lanes 2 and 3 of vs2/vs1 for widening checks.
        if name.startswith("w") and vl >= 4:
            aw, _, _, _ = geometry(name, sew)
            snan_a = (
                0x7C01 if aw == 16 else 0x7F800001 if aw == 32 else 0x7FF0000000000001
            )
            snan_b = (
                0x7C01 if sew == 16 else 0x7F800001 if sew == 32 else 0x7FF0000000000001
            )
            model.regs = memory.copy()
            model.set_elem(vs2, 2, aw, snan_a)
            model.set_elem(vs1, 3, sew, snan_b)
            memory[:] = model.regs
        else:
            model.regs = memory.copy()
        insn = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        expected_flags = execute(
            model, name, sew, vl, vm, vd, vs2, vs1, scalar, f3 == 5, rm, start
        )
        dut.i_valid.value = 1
        dut.i_insn.value = insn
        dut.i_sew.value = {8: 0, 16: 1, 32: 2, 64: 3}[sew]
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_scalar.value = scalar
        dut.i_frm.value = rm
        dut.i_rw_mask.value = 0xFFFFFFFF
        dut.i_wr_mask.value = 0xFFFFFFFF
        read_pipe = [0] * (reg_data + 1)
        got_flags = 0
        writes = 0
        saw_short_row = False
        for cyc in range(max_cycles):
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            raddrs = [(int(dut.o_raddr.value) >> (5 * p)) & 0x1F for p in range(4)]
            sampled = sum(memory[a] << (vlen * p) for p, a in enumerate(raddrs))
            if int(dut.roll_q.value):
                if vlen == 512:
                    assert not int(dut.roll_single.value)
                    saw_short_row |= bool(int(dut.roll_short.value))
                else:
                    saw_short_row |= bool(int(dut.roll_single.value))
            if int(dut.o_we.value):
                writes += 1
                waddr = int(dut.o_waddr.value)
                wdata = int(dut.o_wdata.value)
                wbe = int(dut.o_wbe.value)
                cur = memory[waddr]
                for b in range(vlen // 8):
                    if (wbe >> b) & 1:
                        cur = (cur & ~(0xFF << (8 * b))) | (wdata & (0xFF << (8 * b)))
                memory[waddr] = cur
            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
            done = cyc > 0 and int(dut.o_idle.value)
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            if hasattr(dut, "i_block_next"):
                dut.i_block_next.value = (
                    (1 << lanes) - 1 if (cyc + 1) in stall_cycles else 0
                )
            read_pipe.append(sampled)
            dut.i_rdata.value = read_pipe.pop(0)
            if done:
                break
        else:
            raise AssertionError(
                f"timeout (infinite loop?) on {name} sew={sew} vl={vl} vm={vm} start={start}"
            )
        assert got_flags == expected_flags, (
            f"{name} sew={sew} vl={vl} vm={vm}: flags {got_flags:#x} != {expected_flags:#x}"
        )
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"{name} sew={sew} vl={vl} vm={vm}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
            )
        return writes, cyc, saw_short_row

    checked = 0
    # 1. Multi-beat beat_width==2 operations on LANES=4 (div/sqrt/cvt/estimate):
    #    both unmasked and masked (with mask holes and vstart > 0), multi-LMUL.
    bw2_ops = [
        ("div", 0x20, 1, 32, 0),
        ("rdiv", 0x21, 5, 32, 0),
        ("div", 0x20, 1, 64, 0),
        ("sqrt", 0x13, 1, 32, 0),
        ("sqrt", 0x13, 1, 64, 0),
        ("rec7", 0x13, 1, 32, 5),
        ("rsqrt7", 0x13, 1, 32, 4),
        ("cvt3", 0x12, 1, 32, 3),  # vfcvt.f.x.v
        ("cvt1", 0x12, 1, 32, 1),  # vfcvt.x.f.v
        ("cvt12", 0x12, 1, 16, 12),  # vfwcvt.f.f.v FP16->FP32
        ("cvt12", 0x12, 1, 32, 12),  # vfwcvt.f.f.v FP32->FP64
        ("cvt20", 0x12, 1, 16, 20),  # vfncvt.f.f.w FP32->FP16
        ("cvt20", 0x12, 1, 32, 20),  # vfncvt.f.f.w FP64->FP32
    ]
    for name, f6, f3, sew, vs1 in bw2_ops:
        per_reg = vlen // max(geometry(name, sew)[:2])
        for vl, vm, start, v0 in (
            (2 * per_reg, 1, 0, -1),
            (2 * per_reg - 1, 0, 0, 0x55555555),
            (2 * per_reg, 0, 3, 0xA5A5A5A5),
            (per_reg + 2, 0, 0, 0),
        ):
            await exec_op(
                name,
                f6,
                f3,
                sew,
                vl,
                vm,
                0,
                vd=16,
                vs2=8,
                vs1=vs1 if f6 in (0x12, 0x13) else 24,
                start=start,
                scalar=0xFFFFFFFF3FC00000,
                v0=v0,
                max_cycles=1400,
            )
            checked += 1

    # 2. .vv widening FMA/add/sub/mul and .wv widening add/sub exercising BOTH
    #    u_widen_a & u_widen_b on lite lanes 2-3 (including sNaN invalid flags).
    wide_ops = [
        ("wmacc", 0x3C, 1),
        ("wnmacc", 0x3D, 1),
        ("wmsac", 0x3E, 1),
        ("wnmsac", 0x3F, 1),
        ("wadd", 0x30, 1),
        ("wsub", 0x32, 1),
        ("wadd_w", 0x34, 1),
        ("wsub_w", 0x36, 1),
        ("wmul", 0x38, 1),
    ]
    for name, f6, f3 in wide_ops:
        for sew in (16, 32):
            per_reg = vlen // (2 * sew)
            for vl, vm in ((4 * per_reg, 1), (3 * per_reg + 1, 0)):
                await exec_op(
                    name, f6, f3, sew, vl, vm, 0, vd=16, vs2=8, vs1=24, v0=0xF3F3F3F3
                )
                checked += 1

    # 3. One beat per FP64 row at 256, two at 512. Exercise LMUL=2/4/8 with
    #    full registers, partial tails, masks, and lane backpressure stalls.
    fp64_per_reg = vlen // 64
    short_row_hits = 0
    stall_sets = (
        (frozenset(), frozenset({4, 5}), frozenset({6, 9, 10}))
        if hasattr(dut, "i_block_next")
        else (frozenset(),)
    )
    for stalls in stall_sets:
        for name, f6, sew, vl, vm in (
            ("macc", 0x2C, 64, 2 * fp64_per_reg, 1),
            ("macc", 0x2C, 64, 4 * fp64_per_reg, 1),
            ("macc", 0x2C, 64, 8 * fp64_per_reg, 1),
            ("macc", 0x2C, 64, 5 * fp64_per_reg + 3, 0),
            ("add", 0x00, 64, 4 * fp64_per_reg, 1),
            ("mul", 0x24, 64, 4 * fp64_per_reg, 1),
            ("wmacc", 0x3C, 32, 4 * fp64_per_reg, 1),
            ("wadd_w", 0x34, 32, 4 * fp64_per_reg, 1),
        ):
            _, _, saw_rs = await exec_op(
                name,
                f6,
                1,
                sew,
                vl,
                vm,
                0,
                vd=16,
                vs2=8,
                vs1=24,
                v0=0x5A5A5A5A,
                stall_cycles=stalls,
            )
            short_row_hits += int(saw_rs)
            checked += 1
    if vlen in (256, 512) and lanes == 4 and reg_data and int(dut.FP_ROLLING.value):
        assert short_row_hits >= 6, (
            f"expected FP64 read-ahead at VLEN {vlen}, got {short_row_hits}"
        )

    # 4. Dedicated 4-lane compare witnesses with sNaN, nonzero vstart, and
    #    inactive masked neighbors sharing the same destination mask byte.
    for name, f6, f3 in (
        ("eq", 0x18, 1),
        ("ne", 0x1C, 1),
        ("lt", 0x1B, 1),
        ("le", 0x19, 1),
        ("gt", 0x1D, 5),
        ("ge", 0x1F, 5),
    ):
        for sew in (16, 32, 64):
            per_reg = vlen // sew
            for start, vl, vm, v0, inactive_snan in (
                (0, min(2 * per_reg, 12), 0, 0x00000A5B, False),
                (1, min(2 * per_reg, 11), 0, 0x000005D6, False),
                (3, min(2 * per_reg, 10), 1, -1, False),
                (1, min(2 * per_reg, 8), 0, 0b1010_0101, True),
            ):
                if start >= vl:
                    continue
                for r in range(32):
                    memory[r] = rng.getrandbits(vlen)
                memory[0] = (v0 & ((1 << vlen) - 1)) if v0 >= 0 else ((1 << vlen) - 1)
                snan = (
                    0x7C01
                    if sew == 16
                    else 0x7F800001
                    if sew == 32
                    else 0x7FF0000000000001
                )
                model.regs = memory.copy()
                scalar = 0xFFFFFFFF3FC00000
                if inactive_snan:
                    # The active comparisons use finite operands. The set mask
                    # bit before vstart and masked neighbors all hold sNaNs.
                    one = {16: 0x3C00, 32: 0x3F800000, 64: 0x3FF0000000000000}[sew]
                    scalar = (((1 << (64 - sew)) - 1) << sew) | one
                    for idx in range(vl):
                        active = idx >= start and bool(v0 & (1 << idx))
                        model.set_elem(8, idx, sew, one if active else snan)
                        model.set_elem(24, idx, sew, one)
                else:
                    # Mix active and inactive NaNs to test the NV-setting path.
                    for idx in (0, 2, 3, 5):
                        if idx < vl:
                            model.set_elem(8, idx, sew, snan)
                memory[:] = model.regs
                insn = (
                    (f6 << 26)
                    | (vm << 25)
                    | (8 << 20)
                    | (24 << 15)
                    | (f3 << 12)
                    | (16 << 7)
                    | 0x57
                )
                expected_flags = execute(
                    model,
                    name,
                    sew,
                    vl,
                    vm,
                    16,
                    8,
                    24,
                    scalar,
                    f3 == 5,
                    0,
                    start,
                )
                if inactive_snan:
                    assert expected_flags == 0, (name, sew, "finite active operands")
                dut.i_valid.value = 1
                dut.i_insn.value = insn
                dut.i_sew.value = {16: 1, 32: 2, 64: 3}[sew]
                dut.i_vl.value = vl
                dut.i_vstart.value = start
                dut.i_scalar.value = scalar
                dut.i_frm.value = 0
                dut.i_rw_mask.value = 0xFFFFFFFF
                dut.i_wr_mask.value = 0xFFFFFFFF
                read_pipe = [0] * (reg_data + 1)
                got_flags = 0
                for cyc in range(600):
                    await RisingEdge(dut.i_clk)
                    await Timer(1, unit="ns")
                    raddrs = [
                        (int(dut.o_raddr.value) >> (5 * p)) & 0x1F for p in range(4)
                    ]
                    sampled = sum(memory[a] << (vlen * p) for p, a in enumerate(raddrs))
                    if int(dut.o_we.value):
                        waddr = int(dut.o_waddr.value)
                        wdata = int(dut.o_wdata.value)
                        wbe = int(dut.o_wbe.value)
                        cur = memory[waddr]
                        for b in range(vlen // 8):
                            if (wbe >> b) & 1:
                                cur = (cur & ~(0xFF << (8 * b))) | (
                                    wdata & (0xFF << (8 * b))
                                )
                        memory[waddr] = cur
                    if int(dut.o_flags_valid.value):
                        got_flags |= int(dut.o_flags.value)
                    done = cyc > 0 and int(dut.o_idle.value)
                    await FallingEdge(dut.i_clk)
                    dut.i_valid.value = 0
                    if hasattr(dut, "i_block_next"):
                        dut.i_block_next.value = 0
                    read_pipe.append(sampled)
                    dut.i_rdata.value = read_pipe.pop(0)
                    if done:
                        break
                else:
                    raise AssertionError(
                        f"compare timeout: {name} sew={sew} start={start}"
                    )
                assert got_flags == expected_flags, (
                    f"{name} sew={sew} start={start} inactive_snan={inactive_snan}: "
                    f"flags {got_flags:#x} != {expected_flags:#x}"
                )
                assert memory[16] == model.regs[16], (
                    f"{name} sew={sew} start={start}: {memory[16]:#x} != {model.regs[16]:#x}"
                )
                checked += 1

    # 5. Synthetic test-only backpressure (i_block_next=all-ones) during
    #    vfredmin.vs/vfredmax.vs must never overflow the bounded partial pool.
    if hasattr(dut, "i_block_next"):
        for name, f6 in (("redmin", 0x05), ("redmax", 0x07)):
            for sew in (16, 32, 64):
                vl = min(vlen // sew, 16)
                await exec_op(
                    name,
                    f6,
                    1,
                    sew,
                    vl,
                    1,
                    0,
                    vd=16,
                    vs2=8,
                    vs1=24,
                    stall_cycles=frozenset(range(4, 16)),
                )
                checked += 1

    dut._log.info(
        "%d 2+2 lite / dynamic beat_width / FP64 regressions passed (VLEN=%d LANES=%d short rows=%d)",
        checked,
        vlen,
        lanes,
        short_row_hits,
    )


@cocotb.test()
async def fdivsqrt_earlyout_beat_join(dut: Any) -> None:
    """Check independent divides and roots, ordered data and flags, PMU and reset."""
    start_clock_in_reset(dut, 10)
    vlen = len(dut.o_wdata)
    lanes = int(dut.LANES.value)
    reg_data = int(dut.VRF_REG_DATA.value)
    for pin, val in (
        ("i_valid", 0),
        ("i_prepare", 0),
        ("i_rw_mask", 0xFFFFFFFF),
        ("i_wr_mask", 0xFFFFFFFF),
        ("i_insn", 0),
        ("i_sew", 1),
        ("i_vl", 0),
        ("i_vstart", 0),
        ("i_scalar", 0),
        ("i_frm", 0),
        ("i_rdata", 0),
    ):
        getattr(dut, pin).value = val
    if hasattr(dut, "i_block_next"):
        dut.i_block_next.value = 0
        dut.i_refill_fault.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)

    # Format constants: spec, pow2/pow4, exact-remainder, general, subnormal, ovf/uf/tie.
    consts = {
        16: dict(
            p0=0x0000,
            m0=0x8000,
            pinf=0x7C00,
            snan=0x7C01,
            one=0x3C00,
            two=0x4000,
            four=0x4400,
            half=0x3800,
            one_half=0x3E00,
            three=0x4200,
            two_qtr=0x4080,  # 2.25 = 1.5^2
            six_qtr=0x4640,  # 6.25 = 2.5^2
            neg_one=0xBC00,
            gen_a=0x4249,  # ~3.14
            gen_b=0x416A,  # ~2.71
            min_sub=0x0001,
            min_norm=0x0400,
            min_norm_m1=0x03FF,
            min_norm_p1=0x0401,
            max_fin=0x7BFF,
            tiny_pow2=0x0004,
            big_pow2=0x7800,
        ),
        32: dict(
            p0=0x00000000,
            m0=0x80000000,
            pinf=0x7F800000,
            snan=0x7F800001,
            one=0x3F800000,
            two=0x40000000,
            four=0x40800000,
            half=0x3F000000,
            one_half=0x3FC00000,
            three=0x40400000,
            two_qtr=0x40100000,  # 2.25 = 1.5^2
            six_qtr=0x40C80000,  # 6.25 = 2.5^2
            neg_one=0xBF800000,
            gen_a=0x40490FDB,  # pi
            gen_b=0x402DF854,  # e
            min_sub=0x00000001,
            min_norm=0x00800000,
            min_norm_m1=0x007FFFFF,
            min_norm_p1=0x00800001,
            max_fin=0x7F7FFFFF,
            tiny_pow2=0x00000010,
            big_pow2=0x7F000000,
        ),
        64: dict(
            p0=0x0000000000000000,
            m0=0x8000000000000000,
            pinf=0x7FF0000000000000,
            snan=0x7FF0000000000001,
            one=0x3FF0000000000000,
            two=0x4000000000000000,
            four=0x4010000000000000,
            half=0x3FE0000000000000,
            one_half=0x3FF8000000000000,
            three=0x4008000000000000,
            two_qtr=0x4002000000000000,  # 2.25 = 1.5^2
            six_qtr=0x4019000000000000,  # 6.25 = 2.5^2
            neg_one=0xBFF0000000000000,
            gen_a=0x400921FB54442D18,  # pi
            gen_b=0x4005BF0A8B145769,  # e
            min_sub=0x0000000000000001,
            min_norm=0x0010000000000000,
            min_norm_m1=0x000FFFFFFFFFFFFF,
            min_norm_p1=0x0010000000000001,
            max_fin=0x7FEFFFFFFFFFFFFF,
            tiny_pow2=0x0000000000000010,
            big_pow2=0x7FE0000000000000,
        ),
    }

    async def run_case(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        a_elems: list[int],
        b_elems: list[int],
        vm: int = 1,
        v0: int = -1,
        rm: int = 0,
        scalar: int = 0,
        start: int = 0,
        prepare_after: bool = False,
        interval: int | None = None,
        reset_overlap: bool = False,
        tag: str = "",
    ) -> tuple[int, int, int]:
        vl = len(a_elems)
        model = Model(vlen)
        memory = [0] * 32
        for r in range(32):
            memory[r] = 0xA5A5A5A5A5A5A5A5 & ((1 << vlen) - 1)
        if v0 >= 0:
            memory[0] = v0 & ((1 << vlen) - 1)
        model.regs = memory.copy()
        vd, vs2, vs1 = 16, 8, (0 if name == "sqrt" else 24)
        for i, val in enumerate(a_elems):
            model.set_elem(vs2, i, sew, val)
        if f3 == 1 and name != "sqrt":
            for i, val in enumerate(b_elems):
                model.set_elem(vs1, i, sew, val)
        memory[:] = model.regs
        # Predict each retiring tag separately. Checking only the final
        # sticky flags cannot distinguish a duplicated or early update.
        bw = min(lanes, 2)
        beats: list[tuple[int, int]] = []
        expected_flags = 0
        for base in range(start & ~(bw - 1), vl, bw):
            mask = sum(
                1 << lane
                for lane in range(bw)
                if start <= base + lane < vl and (vm or (v0 >> (base + lane)) & 1)
            )
            if mask:
                flags = execute(
                    model,
                    name,
                    sew,
                    min(base + bw, vl),
                    vm,
                    vd,
                    vs2,
                    vs1,
                    scalar,
                    f3 == 5,
                    rm,
                    max(start, base),
                )
                expected_flags |= flags
                beats.append((mask, flags))
        insn = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        # Prepare a two-element vfadd.vv to v6 at a different width. The final
        # reverse-divide beat holds DZ while its other lane finishes 1.5/1.5.
        prep_sew = 3 if sew == 32 else 2
        require_partial = name == "rdiv" and lanes >= 2
        prepared = refreshed = False
        prep_insn = (
            (0x00 << 26)
            | (1 << 25)
            | (4 << 20)
            | (5 << 15)
            | (1 << 12)
            | (6 << 7)
            | 0x57
        )
        dut.i_valid.value = 1
        dut.i_prepare.value = 0
        dut.i_insn.value = insn
        dut.i_sew.value = {16: 1, 32: 2, 64: 3}[sew]
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_scalar.value = scalar
        dut.i_frm.value = rm
        dut.i_rw_mask.value = 0xFFFFFFFF
        dut.i_wr_mask.value = 0xFFFFFFFF
        read_pipe = [0] * (reg_data + 1)
        got_flags = 0
        pmu_beats = 0
        launches: list[int] = []
        saw_partial_join = 0
        saved = 0
        overtook = False
        peak = 0
        for cyc in range(1200):
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            raddrs = [(int(dut.o_raddr.value) >> (5 * p)) & 0x1F for p in range(4)]
            sampled = sum(memory[a] << (vlen * p) for p, a in enumerate(raddrs))
            partial = int(dut.iter_done_q.value)
            pending = len(launches) - pmu_beats
            assert int(dut.tag_count_q.value) == pending
            assert int(dut.iter_flight_q.value) == int(pending != 0)
            peak = max(peak, pending)
            launch = int(dut.lane_launch.value)
            returns = int(dut.lane_returns.value)
            assert partial == saved and not (saved & returns)
            saved |= returns
            head, flags = beats[pmu_beats] if pending else (0, 0)
            retire = bool(head and (saved & head) == head)
            assert int(dut.o_pmu_fp.value) == retire
            assert int(dut.context_flags_valid.value) == retire
            if retire:
                assert int(dut.context_flags.value) == flags, (tag, sew, cyc, flags)
                saved &= ~head
            elif pending >= 2 and (partial & ~head):
                # A younger answer has to wait for the busy divider.
                assert not (launch & partial)
                overtook = True
            if reset_overlap and pending >= 2 and (tag != "reset_saved" or overtook):
                await FallingEdge(dut.i_clk)
                dut.i_rst.value = 1
                await FallingEdge(dut.i_clk)
                dut.i_rst.value = 0
                assert int(dut.o_idle.value)
                assert not int(dut.o_we.value) and not int(dut.o_flags_valid.value)
                assert not int(dut.iter_done_q.value)
                assert not int(dut.iter_owned_q.value) and not int(
                    dut.iter_front_q.value
                )
                return cyc, pmu_beats, saw_partial_join
            if launch:
                assert launch == beats[len(launches)][0]
                assert not (launch & int(dut.iter_owned_q.value))
                if launches and interval is not None:
                    assert cyc - launches[-1] == interval, (tag, sew, launches, cyc)
                if tag == "alternating" and len(launches) >= 2:
                    assert cyc - launches[-2] == gap, (tag, sew, launches, cyc)
                launches.append(cyc)
            if partial:
                saw_partial_join += 1
            draining = int(dut.iter_flight_q.value) and int(dut.idle_port_q.value)
            if prepared and draining and int(dut.lane_kind_q.value) == 0:
                assert int(dut.dw.value) == prep_sew
                assert int(dut.head_dw_q.value) == {16: 1, 32: 2, 64: 3}[sew]
                if require_partial:
                    assert partial == 0b10
                refreshed = True
            if int(dut.o_pmu_fp.value):
                pmu_beats += 1
            if int(dut.o_we.value):
                waddr = int(dut.o_waddr.value)
                wdata = int(dut.o_wdata.value)
                wbe = int(dut.o_wbe.value)
                cur = memory[waddr]
                for b in range(vlen // 8):
                    if (wbe >> b) & 1:
                        cur = (cur & ~(0xFF << (8 * b))) | (wdata & (0xFF << (8 * b)))
                memory[waddr] = cur
            if int(dut.o_flags_valid.value):
                got_flags |= int(dut.o_flags.value)
            done = cyc > 0 and int(dut.o_idle.value)
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            if (
                prepare_after
                and draining
                and not prepared
                # Wait for the final pair's own saved divide-by-zero.
                and (not require_partial or (pending == 1 and partial))
            ):
                assert int(dut.lane_kind_q.value) == 2
                prepared = True
                dut.i_prepare.value = 1
                dut.i_insn.value = prep_insn
                dut.i_sew.value = prep_sew
                dut.i_vl.value = 2
                dut.i_vstart.value = 0
                dut.i_rw_mask.value = (1 << 4) | (1 << 5) | (1 << 6)
                dut.i_wr_mask.value = 1 << 6
            else:
                dut.i_prepare.value = 0
            read_pipe.append(sampled)
            dut.i_rdata.value = read_pipe.pop(0)
            if done:
                break
        else:
            raise AssertionError(f"timeout on {tag or name} sew={sew} vl={vl}")
        dut.i_prepare.value = 0
        assert not reset_overlap, "expected two live divide tags before reset"
        if prepare_after:
            assert refreshed, f"{tag} sew={sew}: no decode refresh during drain"
        if require_partial:
            dut._log.info("vfrdiv e%d: prepared add during partial return", sew)
        assert got_flags == expected_flags, (
            f"{tag or name} sew={sew} rm={rm}: flags {got_flags:#x} != {expected_flags:#x}"
        )
        if tag == "div_masked_snan_finite":
            assert not (got_flags & 0x10)
            dut._log.info("masked sNaNs, active 1/2 e%d: flags=%#x", sew, got_flags)
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"{tag or name} sew={sew} rm={rm}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
            )
        assert pmu_beats == len(beats) and not saved
        if tag == "overtake":
            assert overtook, (sew, v0)
        if tag == "alternating":
            assert peak == 3, (sew, launches)
        return cyc, pmu_beats, saw_partial_join

    checked = 0
    partial_joins = 0
    for sew in (16, 32, 64):
        c = consts[sew]
        box = ((1 << 64) - 1) ^ ((1 << sew) - 1) if sew < 64 else 0
        # 1. Odd vl=3,5 with asymmetric lane finishes in BOTH orders:
        #    beat 0: lane 0 spec_hit (3c) vs lane 1 general (13/20/34c)
        #    beat 1: lane 0 general vs lane 1 pow2 (7c)
        #    beat 2 (vl=5): single active lane 0 exact-rem (1.5 / 1.5)
        a_asym = [c["p0"], c["gen_a"], c["gen_a"], c["gen_a"], c["one_half"]]
        b_asym = [c["p0"], c["gen_b"], c["gen_b"], c["two"], c["one_half"]]
        if lanes >= 2:
            gap = {16: 14, 32: 21, 64: 35}[sew]
            for op, f6 in (("div", 0x20), ("sqrt", 0x13)):
                await run_case(
                    op,
                    f6,
                    1,
                    sew,
                    [c["gen_a"]] * 7,
                    [c["gen_b"]] * 7,
                    start=1,
                    interval=gap,
                    tag="full_iterations",
                )
                checked += 1
            # Four successive singletons reuse each divider at its full
            # rate, including when the tag FIFO pops and pushes together.
            if vlen >= 4 * sew:
                for mask in (0x99, 0x66):
                    for op, f6 in (("div", 0x20), ("sqrt", 0x13)):
                        await run_case(
                            op,
                            f6,
                            1,
                            sew,
                            [c["gen_a"]] * 8,
                            [c["gen_b"]] * 8,
                            vm=0,
                            v0=mask,
                            tag="alternating",
                        )
                        checked += 1
            # The second beat raises DZ before the older NX. Demand its
            # lane again, then leave a hole and a partial final beat.
            for first in (0, 1):
                younger = 1 - first
                mask = (1 << first) | (4 << younger) | (16 << younger) | 0x100
                a = [c["gen_a"]] * 9
                b = [c["gen_b"]] * 9
                b[2 + younger] = c["p0"]
                for reset in (False, True):
                    await run_case(
                        "div",
                        0x20,
                        1,
                        sew,
                        a,
                        b,
                        vm=0,
                        v0=mask,
                        start=first,
                        reset_overlap=reset,
                        tag="reset_saved" if reset else "overtake",
                    )
                    checked += 1
            # Only the early lane participates in the second beat. The
            # exact long quotient in the other lane contributes no flags.
            for early in (0, 1):
                for num, den in (("min_norm_p1", "two"), ("max_fin", "half")):
                    a = [c["three"] + 6] * 2 + [c["one"]] * 2
                    b = [c["three"]] * 2 + [c["one"]] * 2
                    a[early], b[early] = c[num], c[den]
                    _, _, held = await run_case(
                        "div",
                        0x20,
                        1,
                        sew,
                        a,
                        b,
                        vm=0,
                        v0=3 | (4 << early),
                        tag="held_range_flags",
                    )
                    assert held
                    checked += 1
            await run_case(
                "div",
                0x20,
                1,
                sew,
                [c["p0"]] * 6,
                [c["p0"]] * 6,
                interval=4,
                tag="special_reuse",
            )
            await run_case(
                "div",
                0x20,
                1,
                sew,
                a_asym,
                b_asym,
                reset_overlap=True,
                tag="reset_overlap",
            )
            checked += 2
        for vl in (3, 5):
            _, _, pj = await run_case(
                "div",
                0x20,
                1,
                sew,
                a_asym[:vl],
                b_asym[:vl],
                prepare_after=True,
                tag=f"div_asym_vl{vl}",
            )
            partial_joins += pj
            checked += 1
        # Reverse order on beat 0 (lane 0 general, lane 1 spec) + masked beat with sNaN in inactive slot.
        a_mask = [
            c["gen_a"],
            c["pinf"],
            c["snan"],
            c["one_half"],
            c["three"],
            c["snan"],
        ]
        b_mask = [c["gen_b"], c["pinf"], c["p0"], c["one_half"], c["one_half"], c["p0"]]
        _, _, pj = await run_case(
            "div",
            0x20,
            1,
            sew,
            a_mask,
            b_mask,
            vm=0,
            v0=0b011011,
            prepare_after=True,
            tag="div_masked_snan",
        )
        partial_joins += pj
        checked += 1

        # With 1/2 in place of infinity/infinity, only the masked signaling
        # NaNs could raise NV. Keep the invalid case above for held flags.
        a_mask[1], b_mask[1] = c["one"], c["two"]
        _, _, pj = await run_case(
            "div",
            0x20,
            1,
            sew,
            a_mask,
            b_mask,
            vm=0,
            v0=0b011011,
            prepare_after=True,
            tag="div_masked_snan_finite",
        )
        partial_joins += pj
        checked += 1

        # Only the early lane contributes flags. Six ulps above 3, divided
        # by 3, gives an exact quotient four ulps above 1. The late set
        # bit keeps the other lane busy after the power-of-two shortcut.
        for dividend, divisor, tag in (
            (c["min_norm_p1"], c["two"], "underflow"),
            (c["max_fin"], c["half"], "overflow"),
        ):
            for early in (0, 1):
                numerators = [c["three"] + 6] * 2
                denominators = [c["three"]] * 2
                numerators[early], denominators[early] = dividend, divisor
                for mask in (0b11, 0b01, 0b10):
                    _, _, pj = await run_case(
                        "div",
                        0x20,
                        1,
                        sew,
                        numerators,
                        denominators,
                        vm=int(mask == 0b11),
                        v0=mask,
                        tag=f"held_{tag}_lane{early}_mask{mask}",
                    )
                    if mask == 0b11:
                        assert pj, f"e{sew} lane {early} did not wait for its peer"
                    partial_joins += pj
                    checked += 1

        # 2. Both lanes pow2 (fast) vs both lanes general (slow): verify fast beats slow.
        fast_cyc, _, _ = await run_case(
            "div",
            0x20,
            1,
            sew,
            [c["gen_a"], c["one_half"], c["three"], c["gen_b"]],
            [c["two"], c["four"], c["half"], c["one"]],
            tag="div_all_pow2",
        )
        slow_cyc, _, _ = await run_case(
            "div",
            0x20,
            1,
            sew,
            [c["gen_a"], c["gen_a"], c["gen_a"], c["gen_a"]],
            [c["gen_b"], c["gen_b"], c["gen_b"], c["gen_b"]],
            tag="div_all_gen",
        )
        assert fast_cyc < slow_cyc, (
            f"sew={sew}: pow2 {fast_cyc} not faster than gen {slow_cyc}"
        )
        checked += 2

        # 3. FSQRT: asymmetric spec/pow4/exact-square/general + odd vl=3,5.
        sq_asym = [c["neg_one"], c["gen_a"], c["two_qtr"], c["four"], c["six_qtr"]]
        for vl in (3, 5):
            _, _, pj = await run_case(
                "sqrt",
                0x13,
                1,
                sew,
                sq_asym[:vl],
                [],
                prepare_after=True,
                tag=f"sqrt_asym_vl{vl}",
            )
            partial_joins += pj
            checked += 1

        # 4. vfdiv.vf (pow2 scalar & general scalar) and vfrdiv.vf (mixed elements).
        await run_case(
            "div",
            0x20,
            5,
            sew,
            [c["p0"], c["gen_a"], c["one_half"], c["min_norm_m1"]],
            [],
            scalar=box | c["two"],
            tag="vfdiv_vf_pow2",
        )
        await run_case(
            "rdiv",
            0x21,
            5,
            sew,
            [c["two"], c["gen_b"], c["one_half"], c["p0"]],
            [],
            scalar=box | c["one_half"],
            prepare_after=True,
            tag="vfrdiv_vf_mix",
        )
        checked += 2

        # 5. Subnormal pow2 divisors, overflow, underflow, tininess-after-rounding across all 5 RMs.
        a_edge = [
            c["one_half"],
            c["max_fin"],
            c["min_norm_m1"],
            c["min_norm_p1"],
            c["min_sub"],
            c["gen_a"],
        ]
        b_edge = [
            c["tiny_pow2"],
            c["half"],
            c["two"],
            c["two"],
            c["big_pow2"],
            c["min_sub"],
        ]
        for rm in range(5):
            await run_case(
                "div", 0x20, 1, sew, a_edge, b_edge, rm=rm, tag=f"div_edges_rm{rm}"
            )
            await run_case(
                "sqrt",
                0x13,
                1,
                sew,
                [c["min_sub"], c["four"], c["two_qtr"], c["max_fin"]],
                [],
                rm=rm,
                tag=f"sqrt_edges_rm{rm}",
            )
            checked += 2

    if lanes >= 2:
        assert partial_joins > 0, "expected asymmetric beat-join latches to engage"

    # 6. Mid-beat reset while iter_done_q != 0 (lane 0 finished spec_hit, lane 1 still computing).
    if lanes >= 2:
        c = consts[64]
        model = Model(vlen)
        memory = [0] * 32
        model.regs = memory.copy()
        model.set_elem(8, 0, 64, c["p0"])
        model.set_elem(8, 1, 64, c["gen_a"])
        model.set_elem(24, 0, 64, c["p0"])
        model.set_elem(24, 1, 64, c["gen_b"])
        memory[:] = model.regs
        insn = (
            (0x20 << 26)
            | (1 << 25)
            | (8 << 20)
            | (24 << 15)
            | (1 << 12)
            | (16 << 7)
            | 0x57
        )
        dut.i_valid.value = 1
        dut.i_insn.value = insn
        dut.i_sew.value = 3
        dut.i_vl.value = 2
        dut.i_vstart.value = 0
        dut.i_frm.value = 0
        read_pipe = [0] * (reg_data + 1)
        saw_latched = False
        for _ in range(40):
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            raddrs = [(int(dut.o_raddr.value) >> (5 * p)) & 0x1F for p in range(4)]
            sampled = sum(memory[a] << (vlen * p) for p, a in enumerate(raddrs))
            if int(dut.iter_done_q.value) == 1:
                saw_latched = True
                await FallingEdge(dut.i_clk)
                dut.i_valid.value = 0
                dut.i_rst.value = 1
                break
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            read_pipe.append(sampled)
            dut.i_rdata.value = read_pipe.pop(0)
        assert saw_latched, "expected iter_done_q == 1 before mid-beat reset"
        for _ in range(2):
            await RisingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
        dut.i_rst.value = 0
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        assert int(dut.iter_done_q.value) == 0 and int(dut.iter_flight_q.value) == 0
        assert int(dut.o_idle.value) == 1
        await FallingEdge(dut.i_clk)
        # Follow immediately with a normal vfdiv to confirm clean recovery.
        await run_case(
            "div",
            0x20,
            1,
            32,
            [consts[32]["one_half"], consts[32]["gen_a"]],
            [consts[32]["one_half"], consts[32]["two"]],
            tag="post_reset_recovery",
        )
        checked += 1

    dut._log.info(
        "%d variable-latency FDIV/FSQRT beat-join cases passed (VLEN=%d LANES=%d partial_joins=%d)",
        checked,
        vlen,
        lanes,
        partial_joins,
    )


@cocotb.test()
async def bf16_narrow_read_ahead(dut: Any) -> None:
    """Check every two-element beat across source and destination boundaries."""
    from models.bf16_ref import Image

    from .test_bf16_stream import check_stream

    vlen = len(dut.o_wdata)
    read_ahead = (
        vlen in (256, 512)
        and int(dut.LANES.value) in (2, 4)
        and bool(int(dut.VRF_REG_DATA.value))
        and bool(int(dut.FP_ROLLING.value))
    )
    assert bool(int(dut.Rolling.value)) == read_ahead, "unexpected FP read-ahead mode"

    data = random.Random(0xBF16).randbytes(32 * (vlen // 8))
    cases = []
    for lm in (0, 1, 2):
        vl = (vlen // 16) << lm
        for dst in (8, 28):  # Narrow in place, then end at the VRF boundary.
            word = 0x4A8E9057 | (dst << 7)
            image = Image(data, vt=8 | lm, vl=vl)
            cases.append((image, [word] * 3))
            masked = Image(data, vt=8 | lm, vl=vl - 3, frm=4)
            cases.append((masked, [word ^ (1 << 25)]))
    await check_stream(dut, cases)


@cocotb.test()
async def bf16_context_reuse(dut: Any) -> None:
    """Cross two independent streams, then reuse both destinations at first readiness."""
    from models.bf16_ref import Image, box

    from .test_bf16_stream import check_stream

    # e16,m2. A masked narrow and a scalar widening MAC can coexist.
    # The next widen consumes v14-v15 in the high half of v12-v15.
    # Finally a second MAC reads both chains and narrows in place.
    words = [
        0x488E9757,  # vfncvtbf16.f.f.w v14, v8, v0.t
        0xED405C57,  # vfwmaccbf16.vf v24, f0, v20, v0.t
        0x48E69657,  # vfwcvtbf16.f.f.v v12, v14, v0.t
        0x48CE9A57,  # vfncvtbf16.f.f.w v20, v12, v0.t
        0xED6A1C57,  # vfwmaccbf16.vv v24, v20, v22, v0.t
        0x498E9C57,  # vfncvtbf16.f.f.w v24, v24, v0.t
    ]
    size = len(dut.o_wdata) // 8
    n = size  # VLMAX
    cases = []
    for frm in range(5):
        for start, scalar in (
            (0, box(0x3F80, 16)),
            (1, box(0x7F81, 16)),
            (1, box(0x7F81, 16) ^ (1 << (16 + 11 * frm))),
        ):
            data = bytearray([0xA5]) * (32 * size)
            # Keep both sides of the register boundary and the last
            # element of the body. Leave signaling NaNs in the holes.
            mask = 1 | (3 << (n // 2 - 1)) | (3 << (n - 2))
            data[:size] = mask.to_bytes(size, "little")
            for i in range(n):
                x = 0x7F800001
                if mask >> i & 1 and start <= i < n - 1:
                    # Bracket the change in tininess at the rounded
                    # minimum normal. The last product stresses overflow.
                    x = 0x007FBFFF + (i == n // 2)
                    if i == n - 2:
                        x = 0x7F7F8000
                for reg, width, bits in (
                    (8, 4, x),
                    (20, 2, 0x3F80),
                    (22, 2, 0x4000),
                    (24, 4, 0x80000000),
                ):
                    offset = reg * size + i * width
                    data[offset : offset + width] = bits.to_bytes(width, "little")
            image = Image(bytes(data), (scalar,) + (0,) * 31, 9, n - 1, start, frm)
            cases.append((image, words))
    await check_stream(dut, cases)


@cocotb.test()
async def bf16_wide_read_ahead(dut: Any) -> None:
    """Check BF16 widening and both multiply-adds across destination boundaries."""
    vlen = len(dut.o_wdata)
    if vlen < 256 or int(dut.LANES.value) != 4 or not int(dut.Rolling.value):
        return
    from models.bf16_ref import Image, box

    from .test_bf16_stream import check_stream

    data = random.Random(0x16BF).randbytes(4 * vlen)
    fp = (box(0x3FC0, 16),) + (0,) * 31
    cases = []
    for lm in (0, 1, 2):
        vl = vlen // 16 << lm
        # Widen v8, then accumulate v8 * v4 and v8 * f0, all into v16.
        for word in (0x4A869857, 0xEE821857, 0xEE805857):
            cases.append((Image(data, fp, vt=8 | lm, vl=vl), [word] * 3))
            cases.append((Image(data, fp, vt=8 | lm, vl=vl - 3), [word ^ (1 << 25)]))
    await check_stream(dut, cases)
