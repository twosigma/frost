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

"""Differential tests of integer, fixed-point, mask and permutation execution."""

import os
import random
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge

from cocotb_tests.boundary import Bins, masks

from .test_vec_engine import (
    OPS,
    UNARY,
    Model,
    signed,
    check_reads,
    memory_writer_rows,
    start_clock_in_reset,
)

# Mnemonic, funct6, operand class, unary selector (when present).
SPECS: list[tuple[str, int, int, int | None]] = []
for name, f6 in {
    "adc": 0x10,
    "madc": 0x11,
    "sbc": 0x12,
    "msbc": 0x13,
    "saddu": 0x20,
    "sadd": 0x21,
    "ssubu": 0x22,
    "ssub": 0x23,
    "smul": 0x27,
    "ssrl": 0x2A,
    "ssra": 0x2B,
    "nsrl": 0x2C,
    "nsra": 0x2D,
    "nclipu": 0x2E,
    "nclip": 0x2F,
    "wsll": 0x35,
    "rgather": 0x0C,
}.items():
    for f3 in [0, 4] if name in {"sbc", "msbc", "ssubu", "ssub", "smul"} else [0, 4, 3]:
        SPECS.append((name, f6, f3, None))
for name, f6 in {
    "aaddu": 0x08,
    "aadd": 0x09,
    "asubu": 0x0A,
    "asub": 0x0B,
    "divu": 0x20,
    "div": 0x21,
    "remu": 0x22,
    "rem": 0x23,
    "mulhu": 0x24,
    "mul": 0x25,
    "mulhsu": 0x26,
    "mulh": 0x27,
    "madd": 0x29,
    "nmsub": 0x2B,
    "macc": 0x2D,
    "nmsac": 0x2F,
    "waddu": 0x30,
    "wadd": 0x31,
    "wsubu": 0x32,
    "wsub": 0x33,
    "waddu_w": 0x34,
    "wadd_w": 0x35,
    "wsubu_w": 0x36,
    "wsub_w": 0x37,
    "wmulu": 0x38,
    "wmulsu": 0x3A,
    "wmul": 0x3B,
    "wmaccu": 0x3C,
    "wmacc": 0x3D,
    "wmaccsu": 0x3F,
}.items():
    for f3 in [2, 6]:
        SPECS.append((name, f6, f3, None))
SPECS.append(("wmaccus", 0x3E, 6, None))
for name, f6 in {"slideup": 0x0E, "slidedown": 0x0F}.items():
    for f3 in [3, 4]:
        SPECS.append((name, f6, f3, None))
SPECS += [
    ("slide1up", 0x0E, 6, None),
    ("slide1down", 0x0F, 6, None),
    ("rgatherei16", 0x0E, 0, None),
    ("compress", 0x17, 2, None),
    ("mv_s_x", 0x10, 6, None),
]
for count in [1, 2, 4, 8]:
    SPECS.append((f"mv{count}r", 0x27, 3, count - 1))
for log in [1, 2, 3]:
    for sign in [0, 1]:
        SPECS.append(
            (f"{'s' if sign else 'z'}ext{1 << log}", 0x12, 2, 8 - 2 * log + sign)
        )
for name, code in {"msbf": 1, "msof": 2, "msif": 3, "iota": 16, "id": 17}.items():
    SPECS.append((name, 0x14, 2, code))
for i, name in enumerate(
    ["mandn", "mand", "mor", "mxor", "morn", "mnand", "mnor", "mxnor"]
):
    SPECS.append((name, 0x18 + i, 2, None))
for i, name in enumerate(
    ["redsum", "redand", "redor", "redxor", "redminu", "redmin", "redmaxu", "redmax"]
):
    SPECS.append((name, i, 2, None))
SPECS += [("wredsumu", 0x30, 0, None), ("wredsum", 0x31, 0, None)]


def check_operands(
    name: str,
    f3: int,
    f6: int,
    code: int | None,
    vm: int,
    vd: int,
    vs1: int,
    vs2: int,
    sew: int,
    lm: float,
) -> None:
    """Validate the physical reads, including scalar reduction seeds."""
    mask_logic = f3 == 2 and 0x18 <= f6 <= 0x1F
    red = name.startswith(("red", "wred"))
    aw = sew * (2 if name.endswith("_w") or name.startswith(("nsr", "nclip")) else 1)
    if name.startswith(("sext", "zext")):
        aw //= int(name[4:])
    reads: list[tuple[int, int, float]] = []
    if name in {"msbf", "msif", "msof", "iota"} or mask_logic:
        reads.append((vs2, 1, 1))
    elif name.startswith("mv") and name.endswith("r"):
        reads.append((vs2, 8, int(name[2:-1])))
    elif name not in {"mv_s_x", "id"}:
        reads.append((vs2, aw, lm * aw / sew))
    if red:
        reads.append((vs1, sew * (2 if name.startswith("wred") else 1), 1))
    elif mask_logic or name == "compress":
        reads.append((vs1, 1, 1))
    elif f3 in (0, 2) and code is None:
        bw = 16 if name == "rgatherei16" else sew
        reads.append((vs1, bw, lm * bw / sew))
    if name.startswith("wmacc"):
        reads.append((vd, 2 * sew, 2 * lm))
    elif name.startswith("dot") or name in {"macc", "madd", "nmsub", "nmsac"}:
        reads.append((vd, sew, lm))
    check_reads(vm, *reads)


def rounded(value: int, shift: int, rm: int) -> int:
    """Unbounded integer rounding, independent of the implementation widths."""
    quotient, remainder = divmod(value, 1 << shift)
    if not shift:
        return value
    half = 1 << (shift - 1)
    if rm == 0:
        return quotient + (remainder >= half)
    if rm == 1:
        return quotient + (remainder > half or (remainder == half and quotient & 1))
    if rm == 2:
        return quotient
    return quotient | bool(remainder)


def execute(
    model: Model,
    name: str,
    sew: int,
    lm: float,
    vl: int,
    vm: int,
    vd: int,
    vs1: int,
    vs2: int,
    scalar: int,
    scalar_form: bool,
    rm: int,
    start: int = 0,
) -> bool:
    """Apply an instruction from a snapshot, including allowed register overlap."""
    old = Model(model.vlen)
    old.regs = model.regs.copy()
    m = (1 << sew) - 1
    wide = name.startswith("w") and not name.startswith("wred")
    narrowing = name.startswith(("nsr", "nclip"))
    dw = sew * (2 if wide or name.startswith("wred") else 1)
    aw = sew * (2 if narrowing or name.endswith("_w") else 1)
    if name.startswith(("zext", "sext")):
        aw = sew // int(name[4:])
    is_reduction = name.startswith(("red", "wred"))
    packed = {
        "mandn",
        "mand",
        "mor",
        "mxor",
        "morn",
        "mnand",
        "mnor",
        "mxnor",
        "msbf",
        "msof",
        "msif",
    }
    mask_names = packed | {"madc", "msbc"}
    # A reduction seed or packed mask occupies one register regardless of
    # LMUL. A speculative element read at v31 could run past the VRF even
    # though the operation uses only the seed or a single mask bit.
    accumulator = old.elem(vs1, 0, dw) if is_reduction else 0
    vector_vs2 = name not in packed and name not in {"iota", "id", "mv_s_x"}
    vector_vs1 = (
        vector_vs2
        and not scalar_form
        and not is_reduction
        and name != "compress"
        and not name.startswith(("mv", "sext", "zext"))
    )
    reads_vd = name.startswith(("wmacc", "dot")) or name in {
        "madd",
        "nmsub",
        "macc",
        "nmsac",
    }
    found = False
    count = 0
    sat = False
    if name.startswith("mv") and name.endswith("r"):
        vl = int(name[2:-1]) * model.vlen // sew
    if name == "mv_s_x":
        vl, start = (1, 0) if start == 0 and vl != 0 else (0, 0)
    vlmax = int(model.vlen // sew * lm)
    for i in range(start, vl):
        a = old.elem(vs2, i, aw) if vector_vs2 else 0
        bw = 16 if name == "rgatherei16" else sew
        b = old.elem(vs1, i, bw) if vector_vs1 else scalar
        b &= (1 << bw) - 1
        sa, sb = signed(a, aw), signed(b, bw)
        c = old.elem(vd, i, dw) if reads_vd else 0
        mask = (old.regs[0] >> i) & 1
        active = bool(vm or mask)
        if name in {"adc", "madc", "sbc", "msbc", "mv_s_x"} or (
            name.startswith("mv") and name.endswith("r")
        ):
            active = True
        out = i
        result = a
        if name in {"adc", "madc", "sbc", "msbc"}:
            carry = mask if not vm else 0
            total = a - b - carry if name in {"sbc", "msbc"} else a + b + carry
            result = (
                int(total < 0)
                if name == "msbc"
                else int(total > m)
                if name == "madc"
                else total
            )
        elif name in {"saddu", "sadd", "ssubu", "ssub"}:
            sign = name in {"sadd", "ssub"}
            x, y = (sa, sb) if sign else (a, b)
            result = x - y if name.startswith("ssub") else x + y
            lo, hi = (-(1 << (sew - 1)), (1 << (sew - 1)) - 1) if sign else (0, m)
            clipped = min(hi, max(lo, result))
            sat |= active and clipped != result
            result = clipped
        elif name in {"aaddu", "aadd", "asubu", "asub"}:
            x, y = (a, b) if name.endswith("u") else (sa, sb)
            result = rounded(x - y if name.startswith("asub") else x + y, 1, rm)
        elif name.startswith("dot"):
            result = c
            for j in range(0, 32, 8):
                x, y = a >> j & 255, b >> j & 255
                result += (signed(x, 8) if name[-2] == "s" else x) * (
                    signed(y, 8) if name[-1] == "s" else y
                )
        elif name == "smul":
            result = rounded(sa * sb, sew - 1, rm)
            clipped = min((1 << (sew - 1)) - 1, max(-(1 << (sew - 1)), result))
            sat |= active and clipped != result
            result = clipped
        elif name in {"ssrl", "ssra", "nsrl", "nsra", "nclipu", "nclip"}:
            x = sa if name in {"ssra", "nsra", "nclip"} else a
            shift = b & (aw - 1)
            result = x >> shift if name.startswith("nsr") else rounded(x, shift, rm)
            if name.startswith("nclip"):
                lo, hi = (
                    (0, m)
                    if name.endswith("u")
                    else (-(1 << (sew - 1)), (1 << (sew - 1)) - 1)
                )
                clipped = min(hi, max(lo, result))
                sat |= active and clipped != result
                result = clipped
        elif name.startswith(("wadd", "wsub")):
            x, y = (a, b) if name.startswith(("waddu", "wsubu")) else (sa, sb)
            result = x - y if name.startswith("wsub") else x + y
        elif name == "wsll":
            result = a << (b & (2 * sew - 1))
        elif name.startswith(("zext", "sext")):
            result = sa if name.startswith("s") else a
        elif name in {
            "mul",
            "mulh",
            "mulhu",
            "mulhsu",
            "madd",
            "nmsub",
            "macc",
            "nmsac",
            "wmul",
            "wmulu",
            "wmulsu",
            "wmacc",
            "wmaccu",
            "wmaccsu",
            "wmaccus",
        }:
            x, y = a, b
            if name in {"mulh", "wmul", "wmacc"}:
                x, y = sa, sb
            elif name in {"mulhsu", "wmulsu", "wmaccus"}:
                x = sa
            elif name == "wmaccsu":
                y = sb
            if name in {"madd", "nmsub"}:
                result = a + c * b if name == "madd" else a - c * b
            elif name in {"macc", "nmsac"}:
                result = c + a * b if name == "macc" else c - a * b
            else:
                result = x * y
                if name in {"mulh", "mulhu", "mulhsu"}:
                    result >>= sew
                if name.startswith("wmacc"):
                    result += c
        elif name in {"div", "divu", "rem", "remu"}:
            x, y = (a, b) if name.endswith("u") else (sa, sb)
            if y == 0:
                result = x if name.startswith("rem") else m
            else:
                quotient = abs(x) // abs(y) * (-1 if (x < 0) != (y < 0) else 1)
                result = x - quotient * y if name.startswith("rem") else quotient
        elif name in {"rgather", "rgatherei16"}:
            index = scalar if scalar_form else b
            result = old.elem(vs2, index, sew) if index < vlmax else 0
        elif name in {"slideup", "slidedown", "slide1up", "slide1down"}:
            offset = 1 if "1" in name else scalar
            index = i - offset if name.endswith("up") else i + offset
            if name == "slide1up" and i == 0 or name == "slide1down" and i == vl - 1:
                result = scalar
            elif index < 0:
                active = False
            else:
                result = old.elem(vs2, index, sew) if index < vlmax else 0
        elif name == "mv_s_x":
            result = scalar
        elif name == "compress":
            active = bool((old.regs[vs1] >> i) & 1)
            out = count
            count += active
        elif name in mask_names or name in {"iota", "id"}:
            bit_a, bit_b = (old.regs[vs2] >> i) & 1, (old.regs[vs1] >> i) & 1
            logical = {
                "mandn": bit_a & ~bit_b,
                "mand": bit_a & bit_b,
                "mor": bit_a | bit_b,
                "mxor": bit_a ^ bit_b,
                "morn": bit_a | ~bit_b,
                "mnand": ~(bit_a & bit_b),
                "mnor": ~(bit_a | bit_b),
                "mxnor": ~(bit_a ^ bit_b),
            }
            if name in logical:
                result = logical[name] & 1
            elif name == "id":
                result = i
            elif name == "iota":
                result = count
                count += bool(bit_a and active)
            else:
                first = bool(bit_a and active and not found)
                result = (
                    int(not found and not first)
                    if name == "msbf"
                    else int(not found)
                    if name == "msif"
                    else int(first)
                )
                found |= first
        elif is_reduction:
            if active:
                acc_s = signed(accumulator, dw)
                if name in {"redsum", "wredsumu", "wredsum"}:
                    accumulator += sa if name == "wredsum" else a
                elif name == "redand":
                    accumulator &= a
                elif name == "redor":
                    accumulator |= a
                elif name == "redxor":
                    accumulator ^= a
                elif name == "redminu":
                    accumulator = min(accumulator, a)
                elif name == "redmaxu":
                    accumulator = max(accumulator, a)
                elif name == "redmin":
                    accumulator = min(acc_s, sa)
                elif name == "redmax":
                    accumulator = max(acc_s, sa)
                accumulator &= (1 << dw) - 1
            active = i == vl - 1
            out, result = 0, accumulator
        if active:
            if name in mask_names:
                model.regs[vd] = (model.regs[vd] & ~(1 << out)) | ((result & 1) << out)
            else:
                model.set_elem(vd, out, dw, result & ((1 << dw) - 1))
    return sat


async def reset_engine(dut: Any, cycles: int = 3) -> None:
    """Hold reset through the requested rising edges before issuing work."""
    start_clock_in_reset(dut, 10, i_rst=1, i_xw_en=0)
    dut.i_valid.value = 0
    await ClockCycles(dut.i_clk, cycles)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


# Run before other cases load register values through the memory-side port.
@cocotb.test(stage=-1)
async def first_mask_logic(dut: Any) -> None:
    """Check mask operations whose result is constant for equal sources."""
    vlen = len(dut.i_xw_data)
    power_up_rows = memory_writer_rows(dut)
    await reset_engine(dut)
    assert memory_writer_rows(dut) == power_up_rows, "memory-side write during startup"
    dut.i_vstart.value = 0
    # Use a fresh source each time. Only the active byte of vmset is defined.
    for name, f6, vd, vs, ones in (
        ("vmset", 0x1F, 0, 0, True),
        ("vmclr", 0x1B, 1, 1, False),
        ("vmandn", 0x18, 2, 3, False),
        ("vmorn", 0x1C, 4, 5, True),
        ("vmxnor", 0x1F, 6, 7, True),
        ("vmxor", 0x1B, 8, 9, False),
    ):
        # e32,m1 for vmset (m2 at VLEN 128). Exercise every beat at e8,m8.
        if name == "vmset":
            sew, lmul, vl = 2, int(vlen == 128), 8
        else:
            sew, lmul, vl = 0, 3, vlen
        dut.i_vsew.value = sew
        dut.i_vlmul.value = lmul
        dut.i_vl.value = vl
        dut.i_insn.value = (
            f6 << 26 | 1 << 25 | vs << 20 | vs << 15 | 2 << 12 | vd << 7 | 0x57
        )
        dut.i_xr_addr.value = vd
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        # Four setup and drain cycles plus one cycle per mask beat.
        for _ in range(4 + (vl + 63) // 64):
            assert not dut.o_idle.value and not dut.o_unsupported.value, name
            await FallingEdge(dut.i_clk)
        assert dut.o_idle.value, name
        # The registered read port sees the last write on the following edge.
        await FallingEdge(dut.i_clk)
        active = (1 << vl) - 1
        got = int(dut.o_xr_data.value) & active
        expected = active if ones else 0
        assert got == expected, (
            f"{name} v{vd} from v{vs} vl={vl} got {got:#x} expected {expected:#x} "
            f"FROST_RANDOM_START_SEED={os.getenv('FROST_RANDOM_START_SEED')}"
        )


@cocotb.test()
async def whole_register_bursts(dut: Any) -> None:
    """Check the effective length, first byte, reservations and consecutive writes."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0xC0F0 + vlen)
    await reset_engine(dut, cycles=1)
    full = (1 << (vlen // 8)) - 1
    dut.i_xw_be.value = full
    for nr in (1, 2, 4, 8):
        for sew in (8, 16, 32, 64):
            epr = vlen // sew
            limit = nr * epr
            for lm in (7, 0, 2, 3):
                if lm == 7 and sew == 64:
                    continue  # e64,mf2 exceeds ELEN * LMUL
                for case, start in enumerate(
                    (0, 1, limit // 2, limit - 1, limit, limit + 1, 0)
                ):
                    vs2 = 8
                    vd = 8 if case == 6 else 16
                    regs = [rng.getrandbits(vlen) for _ in range(32)]
                    regs[0] = 0
                    dut.i_xw_en.value = 1
                    for r in [0, *range(8, 24)]:
                        dut.i_xw_addr.value = r
                        dut.i_xw_data.value = regs[r]
                        await FallingEdge(dut.i_clk)
                    dut.i_xw_en.value = 0
                    dut.i_vl.value = 0
                    dut.i_vstart.value = start
                    dut.i_vsew.value = sew.bit_length() - 4
                    dut.i_vlmul.value = lm
                    dut.i_insn.value = 0x9E003057 | vs2 << 20 | (nr - 1) << 15 | vd << 7
                    reads = ((1 << nr) - 1) << vs2
                    dut.i_rd_mask.value = reads
                    dut.i_valid.value = 1
                    await FallingEdge(dut.i_clk)
                    dut.i_valid.value = 0
                    dut.i_rd_mask.value = 0
                    expected = []
                    for i in range(start // epr, nr):
                        skip = max(0, start - i * epr) * (sew // 8)
                        expected.append((vd + i, (full << skip) & full))
                        keep = (1 << (skip * 8)) - 1
                        regs[vd + i] = (regs[vd + i] & keep) | (regs[vs2 + i] & ~keep)
                    writes: list[tuple[int, int]] = []
                    ctx = (nr, sew, lm, start, vd)
                    for cycle in range(16):
                        if dut.o_idle.value:
                            break
                        # The sequencer reserves the entire destination while
                        # issuing. Only in-flight writes remain after its last read.
                        issuing = cycle < len(expected) or cycle == 0
                        assert int(dut.o_rd_mask.value) == (reads if issuing else 0), (
                            ctx
                        )
                        pending = expected if issuing else expected[len(writes) :]
                        assert int(dut.o_wr_mask.value) == sum(
                            1 << r for r, _ in pending
                        ), ctx
                        if dut.int_we.value:
                            writes.append(
                                (int(dut.int_waddr.value), int(dut.int_wbe.value))
                            )
                        elif writes:
                            raise AssertionError(f"bubble in whole move {ctx}")
                        await FallingEdge(dut.i_clk)
                    assert dut.o_idle.value and writes == expected, (
                        ctx,
                        writes,
                        expected,
                    )
                    for r in [0, *range(8, 24)]:
                        dut.i_xr_addr.value = r
                        await FallingEdge(dut.i_clk)
                        assert int(dut.o_xr_data.value) == regs[r], (ctx, r)


@cocotb.test()
async def continuous_integer_beats(dut: Any) -> None:
    """Check lane cadence, return tags and all VRF bytes against a snapshot."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0xC017 + vlen)
    model = Model(vlen)
    dut.i_xw_be.value = (1 << (vlen // 8)) - 1
    await reset_engine(dut, cycles=1)
    forms = [
        spec
        for spec in SPECS
        if spec[0].startswith(("mul", "wmul", "wmacc", "red", "wred"))
        or spec[0] in {"macc", "madd", "nmsac", "nmsub"}
    ]
    # Unsigned-by-signed vv uses signed-by-unsigned with reversed inputs.
    for f3 in (2, 6):
        forms.extend(
            (name, code, f3, None)
            for name, code in (("dotuu", 0x28), ("dotsu", 0x2A), ("dotss", 0x2C))
        )
    forms.append(("dotus", 0x2E, 6, None))
    assert len(forms) == 46
    mul_bits = 64 * int(dut.u_int_exec.MUL_LANES.value)
    checked = 0
    for name, f6, f3, _ in forms:
        red = name.startswith(("red", "wred"))
        wide = name.startswith("w")
        for sew in (8, 16, 32, 64):
            if name.startswith("dot") and sew != 32:
                continue
            if wide and sew == 64:
                continue
            per_reg = vlen // sew
            beat_bits = min(vlen, 256) if red else mul_bits // (2 if wide else 1)
            per_beat = beat_bits // sew
            size = sew // 8 * (2 if wide else 1)
            for code in (5, 6, 7, 0, 1, 2, 3):
                lm = 2 ** (code if code < 4 else code - 8)
                if sew > 64 * lm or (wide and not red and lm > 4):
                    continue
                limit = int(per_reg * lm)
                cases = [
                    (limit, 0, 1),
                    (limit, 0, 0),
                    (limit - 1, min(per_reg + 1, limit - 2), 0),
                    (limit, limit - 1, 1),
                    (limit, limit, 0),
                    (0, 0, 1),
                ]
                for mode, (vl, start, vm) in enumerate(cases):
                    vd, vs2, vs1 = 8, 16, 24
                    if mode == 1:
                        if red:
                            vd = vs1
                        elif not wide:
                            vs2 = vd
                        elif lm >= 1 and name.startswith("wmul"):
                            vs2 = vd + int(lm)
                    if mode == 3 and red:
                        vd = vs2
                    if name.startswith("dot") and mode == 3 and f3 == 2:
                        vs1 = vd
                    check_operands(name, f3, f6, None, vm, vd, vs1, vs2, sew, lm)
                    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
                    if mode == 1:
                        model.regs[0] = int("a5" * (vlen // 8), 16)
                    mask = model.regs[0]
                    dut.i_xw_en.value = 1
                    for r, value in enumerate(model.regs):
                        dut.i_xw_addr.value = r
                        dut.i_xw_data.value = value
                        await FallingEdge(dut.i_clk)
                    dut.i_xw_en.value = 0
                    scalar = rng.getrandbits(64)
                    execute(
                        model,
                        name,
                        sew,
                        lm,
                        vl,
                        vm,
                        vd,
                        vs1,
                        vs2,
                        scalar,
                        f3 == 6,
                        0,
                        start,
                    )
                    dut.i_insn.value = (
                        f6 << 26
                        | vm << 25
                        | vs2 << 20
                        | vs1 << 15
                        | f3 << 12
                        | vd << 7
                        | 0x57
                    )
                    dut.i_vsew.value = sew.bit_length() - 4
                    dut.i_vlmul.value = code
                    dut.i_vl.value = vl
                    dut.i_vstart.value = start
                    dut.i_rs1.value = scalar
                    dut.i_vxrm.value = 0
                    dut.i_valid.value = 1
                    await FallingEdge(dut.i_clk)
                    dut.i_valid.value = 0
                    ctx = (name, f3, sew, lm, vl, start, vm, vd, vs2, vs1)
                    launches = []
                    writes = []
                    for cycle in range(90):
                        assert not dut.o_sat.value and not dut.o_unsupported.value, ctx
                        if dut.o_idle.value:
                            break
                        unit = dut.u_int_exec
                        if int((unit.red_read_q if red else unit.gm_read_q).value) & 2:
                            launches.append(cycle)
                        if dut.aux_we.value:
                            writes.append(
                                (
                                    cycle,
                                    int(dut.aux_waddr.value),
                                    int(dut.aux_wbe.value),
                                )
                            )
                        await FallingEdge(dut.i_clk)
                    else:
                        raise AssertionError(f"integer stream timeout {ctx}")
                    first = 0 if red else start // per_reg * per_reg
                    beats = range(first, vl, per_beat) if start < vl else range(0)
                    assert len(launches) == len(beats), ctx
                    if launches:
                        assert launches[-1] - launches[0] + 1 == len(beats), ctx
                    expected = []
                    if red and beats:
                        expected.append((vd, (1 << size) - 1))
                    elif not red:
                        for base in beats:
                            enables = sum(
                                ((1 << size) - 1) << (i * size % (vlen // 8))
                                for i in range(
                                    max(base, start), min(base + per_beat, vl)
                                )
                                if vm or mask >> i & 1
                            )
                            expected.append((vd + base * size // (vlen // 8), enables))
                    assert [(r, be) for _, r, be in writes] == expected, (
                        ctx,
                        writes,
                        expected,
                    )
                    if writes:
                        assert writes[-1][0] - writes[0][0] + 1 == len(expected), ctx
                    for r in range(32):
                        dut.i_xr_addr.value = r
                        await FallingEdge(dut.i_clk)
                        assert int(dut.o_xr_data.value) == model.regs[r], (ctx, r)
                    checked += 1
    dut._log.info("%d stream cases matched across %d forms", checked, len(forms))


@cocotb.test()
async def compare_narrow_copy_widen(dut: Any) -> None:
    """Chain a new v0 through both halves of a narrow write and a whole move."""
    await reset_engine(dut)
    vlen = len(dut.i_xw_data)
    row = vlen // 8
    rng = random.Random(0x4C10 + vlen)
    model = Model(vlen)
    dut.i_xw_be.value = (1 << row) - 1
    dut.i_vsew.value = 0
    dut.i_vlmul.value = 2
    dut.i_rs1.value = 0
    dut.i_vxrm.value = 0
    # e8,m4. The last instruction reads the move through v31 and
    # overwrites the compare sources, so check each intermediate write.
    ops = (
        # funct6, vm, vs2, vs1 or immediate, funct3, vd, read mask
        (0x18, 1, 8, 12, 0, 0, 0x0000FF01),  # vmseq.vv
        (0x2C, 0, 16, 3, 3, 24, 0x00FF0001),  # vnsrl.wi
        (0x27, 1, 24, 3, 3, 28, 0x0F000000),  # vmv4r.v
        (0x35, 0, 28, 2, 3, 8, 0xF0000001),  # vwsll.vi
    )
    for vl, start in ((4 * row, 0), (4 * row - 1, row + 1)):
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        for i in range(vl):
            # Each comparison flips the old mask bit. Keep enabled bytes
            # in both halves of every packed destination register.
            model.set_elem(12, i, 8, model.elem(8, i, 8) ^ (i % 3 == 1))
            model.set_elem(0, i, 1, int(i % 3 == 1))
        dut.i_xw_en.value = 1
        for reg, value in enumerate(model.regs):
            dut.i_xw_addr.value = reg
            dut.i_xw_data.value = value
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0
        model.execute("mseq", "vv", 8, vl, start, 1, 0, 12, 8, 0)
        execute(model, "nsrl", 8, 4, vl, 0, 24, 3, 16, 3, True, 0)
        model.regs[28:32] = model.regs[24:28]
        execute(model, "wsll", 8, 4, vl, 0, 8, 2, 28, 2, True, 0)

        issued = 0
        writes = []
        dut.i_vl.value = vl
        for _ in range(80):
            assert not dut.o_unsupported.value
            if dut.int_we.value:
                reg = int(dut.int_waddr.value)
                be = int(dut.int_wbe.value)
                data = int(dut.int_wdata.value)
                for b in range(row):
                    if be >> b & 1:
                        assert (data >> (8 * b)) & 255 == model.elem(reg, b, 8)
                writes.append(reg)
            if issued == len(ops) and dut.o_idle.value:
                break
            take = issued < len(ops) and bool(dut.o_grp_ready.value)
            dut.i_valid.value = int(take)
            if take:
                if issued:
                    assert not dut.o_idle.value
                f6, vm, vs2, field, f3, vd, reads = ops[issued]
                dut.i_insn.value = (
                    f6 << 26
                    | vm << 25
                    | vs2 << 20
                    | field << 15
                    | f3 << 12
                    | vd << 7
                    | 0x57
                )
                dut.i_rd_mask.value = reads
                dut.i_vstart.value = start if issued == 0 else 0
                issued += 1
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError((vl, start, issued, writes))
        dut.i_rd_mask.value = 0
        packed = [24 + i // 2 for i in range(8)]
        assert writes == [0, *packed, *range(28, 32), *range(8, 16)]
        for reg in range(32):
            dut.i_xr_addr.value = reg
            await FallingEdge(dut.i_clk)
            assert int(dut.o_xr_data.value) == model.regs[reg], (vl, start, reg)


@cocotb.test()
async def mixed_width_groups(dut: Any) -> None:
    """Compare every accelerated form and legal geometry to the snapshot model."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0xD0B1E + vlen)
    model = Model(vlen)
    dut.i_xw_be.value = (1 << (vlen // 8)) - 1
    await reset_engine(dut, cycles=1)
    forms = [
        spec for spec in SPECS if spec[0].startswith(("wadd", "wsub", "wsll", "nsr"))
    ]
    assert len(forms) == 25
    checked = 0
    for name, f6, f3, _ in forms:
        narrow = name.startswith("nsr")
        vector_b = f3 in (0, 2)
        for sew in (8, 16, 32):
            per_group = vlen // (2 * sew)
            for code in (5, 6, 7, 0, 1, 2):
                lm = 2 ** (code if code < 4 else code - 8)
                if sew > 64 * lm:
                    continue
                limit = int(vlen * lm / sew)
                cases = [
                    (limit, 0, 1),
                    (limit, 0, 0),
                    (limit - 1, rng.randrange(limit), 0),
                    (limit, min(limit - 1, per_group + 1), 1),
                    (limit, limit, 0),
                    (0, 0, 1),
                ]
                for mode, (vl, start, vm) in enumerate(cases):
                    vd, vs2, vs1 = 16, 8, 24
                    if mode == 1:
                        # A wide input may alias vd. A narrow input can
                        # overlap the top of a widened group only at EMUL >= 1.
                        if narrow or name.endswith("_w"):
                            vs2 = vd
                        elif lm >= 1:
                            vs2 = vd + int(lm)
                    if mode == 3 and vector_b:
                        if narrow:
                            vs1 = vd
                        elif lm >= 1:
                            vs1 = vd + int(lm)
                    check_operands(name, f3, f6, None, vm, vd, vs1, vs2, sew, lm)
                    scalar = (
                        rng.getrandbits(64),
                        (1 << 64) - 1,
                        1 << (sew - 1),
                        2 * sew,
                        0,
                        1,
                    )[mode]
                    if f3 == 3:
                        scalar = (31, 0, 16, 15, 1, 7)[mode]
                    field = scalar if f3 == 3 else vs1
                    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
                    if mode == 1:
                        model.regs[0] = int("a5" * (vlen // 8), 16)
                    if vector_b and mode == 0:
                        for i in range(limit):
                            model.set_elem(
                                vs1,
                                i,
                                sew,
                                (0, sew, 2 * sew - 1, 2 * sew, (1 << sew) - 1)[i % 5],
                            )
                    dut.i_xw_en.value = 1
                    for r, value in enumerate(model.regs):
                        dut.i_xw_addr.value = r
                        dut.i_xw_data.value = value
                        await FallingEdge(dut.i_clk)
                    dut.i_xw_en.value = 0
                    execute(
                        model,
                        name,
                        sew,
                        lm,
                        vl,
                        vm,
                        vd,
                        vs1,
                        vs2,
                        scalar,
                        not vector_b,
                        0,
                        start,
                    )
                    dut.i_insn.value = (
                        f6 << 26
                        | vm << 25
                        | vs2 << 20
                        | field << 15
                        | f3 << 12
                        | vd << 7
                        | 0x57
                    )
                    dut.i_vsew.value = sew.bit_length() - 4
                    dut.i_vlmul.value = code
                    dut.i_vl.value = vl
                    dut.i_vstart.value = start
                    dut.i_rs1.value = rng.getrandbits(64) if f3 == 3 else scalar
                    dut.i_vxrm.value = rng.randrange(4)
                    dut.i_valid.value = 1
                    await FallingEdge(dut.i_clk)
                    dut.i_valid.value = 0
                    ctx = (name, f3, sew, lm, vl, start, vm, vd, vs2, vs1)
                    writes = []
                    for cycle in range(64):
                        assert not dut.o_sat.value and not dut.o_unsupported.value, ctx
                        if dut.o_idle.value:
                            break
                        if dut.int_we.value:
                            writes.append((cycle, int(dut.int_waddr.value)))
                        await FallingEdge(dut.i_clk)
                    else:
                        raise AssertionError(f"mixed-width timeout {ctx}")
                    groups = (
                        range(start // per_group, (vl - 1) // per_group + 1)
                        if start < vl
                        else range(0)
                    )
                    assert [r for _, r in writes] == [
                        vd + (g // 2 if narrow else g) for g in groups
                    ], ctx
                    if mode == 0:
                        assert writes[-1][0] - writes[0][0] + 1 == len(groups), ctx
                    for r in range(32):
                        dut.i_xr_addr.value = r
                        await FallingEdge(dut.i_clk)
                        assert int(dut.o_xr_data.value) == model.regs[r], (ctx, r)
                    checked += 1
    dut._log.info("%d mixed-width cases matched across %d forms", checked, len(forms))


@cocotb.test()
async def integer_families(dut: Any) -> None:
    """Check encoded forms, widths, LMULs, rounding, policies and v31 masks or seeds."""
    rng = random.Random(0x5A17)
    vlen = len(dut.i_xw_data)
    model = Model(vlen)
    dut.i_xr_addr.value = 0
    await reset_engine(dut)
    cases = [
        (spec, w, rm, False)
        for spec in SPECS
        for w in [8, 16, 32, 64]
        for rm in range(4)
    ]
    # Legal source/destination overlaps need original source values even as
    # earlier destination elements are written. Include the high-half overlap
    # for widening, low-half for narrowing, and in-place descending slides.
    overlap_names = {
        "wmul",
        "wadd",
        "wadd_w",
        "wsub",
        "wsll",
        "nsrl",
        "nclip",
        "zext2",
        "sext2",
        "zext4",
        "sext8",
        "macc",
        "madd",
        "sadd",
        "smul",
        "slidedown",
        "slide1down",
        "redsum",
        "wredsum",
        "mand",
        "madc",
    }
    for spec in SPECS:
        if spec[0] in overlap_names:
            cases.extend(
                (spec, 64 if "ext" in spec[0] else 16, rm, True) for rm in range(4)
            )
    rng.shuffle(cases)
    checked = 0
    # Target the last element in v15 and disambiguate signed/unsigned
    # immediates with two unrelated values on the unused scalar port.
    directed = [
        (spec, 16, 0, False)
        for spec in SPECS
        if spec[0].startswith("wred") or (spec[2] == 3 and spec[3] is None)
    ]
    # Enter the second data register with a one-register operand at v31.
    # The tuples give vd, vs1, vs2. Each reduction should return 5 + 7 + 11.
    at_top = {
        "redsum": (1, 31, 8),
        "wredsum": (1, 31, 8),
        "msif": (1, 0, 31),
        "mor": (1, 31, 8),
        "msbf": (31, 0, 8),
        "compress": (16, 31, 8),
        "iota": (16, 0, 31),
        "madc": (31, 16, 8),
    }
    first_top = len(cases) + len(directed)
    directed.extend(
        (spec, 32 if spec[0] == "wredsum" else 64, 0, False)
        for spec in SPECS
        if spec[0] in at_top and spec[2] in (0, 2)
    )
    top_checked: set[str] = set()
    last_lane: set[str] = set()
    for n, ((name, f6, f3, code), sew, rm, overlap) in enumerate(cases + directed):
        directed_case = n >= len(cases)
        top = n >= first_top
        last = directed_case and not top and name.startswith("wred")
        width_change = name.startswith(("w", "nsr", "nclip"))
        if width_change and sew == 64:
            continue
        if name.startswith(("zext", "sext")) and sew // int(name[4:]) < 8:
            continue
        lmul_code = rng.choice([0, 1, 2, 3, 5, 6, 7])
        lm = 2 ** (lmul_code if lmul_code < 4 else lmul_code - 8)
        if sew > 64 * lm or width_change and not name.startswith("wred") and lm > 4:
            lmul_code, lm = 0, 1
        if name == "rgatherei16" and not 0.125 <= lm * 16 / sew <= 8:
            lmul_code, lm = 0, 1
        if name.startswith(("zext", "sext")) and lm / int(name[4:]) < 0.125:
            lmul_code, lm = 0, 1
        vd, vs2, vs1 = 16, 8, 24
        if name.startswith(("red", "wred")):
            vd, vs1 = 5, 3
        if name == "mv_s_x":
            vs2 = 0
        if name == "id":
            vs2 = 0
        whole = name.startswith("mv") and name.endswith("r")
        if overlap:
            lmul_code, lm = 1, 2
            vd, vs2, vs1 = 8, 8, 24
            if (
                name.startswith("w")
                and not name.startswith("wred")
                and not name.endswith("_w")
            ):
                vs2 = 10  # upper two registers of the four-register destination
            if "ext" in name:
                lm = int(name[4:])
                lmul_code = lm.bit_length() - 1
                vs2 = vd + lm - 1
        if directed_case:
            lmul_code, lm = 3 if last else 1, 8 if last else 2
        vm = rng.randrange(2)
        if name in {"adc", "sbc"}:
            vm = 0
        if (
            whole
            or name == "compress"
            or name == "mv_s_x"
            or f3 == 2
            and 0x18 <= f6 <= 0x1F
        ):
            vm = 1
        vlmax = int(vlen // sew * lm)
        vl = rng.choice([0, 1, vlmax, rng.randrange(vlmax + 1)])
        if overlap or directed_case:
            vl = vlmax
        if top:
            vd, vs1, vs2 = at_top[name]
            vl = vlen // sew + 1
        if directed_case and name != "adc":
            vm = 1
        check_operands(name, f3, f6, code, vm, vd, vs1, vs2, sew, lm)
        scalar = rng.getrandbits(64)
        if "slide" in name or name == "rgather":
            scalar = rng.choice([0, 1, 3, vlmax, 2**64 - 1])
        field = vs1 if code is None else code
        if f3 in (4, 6):
            field = rng.randrange(32)
            if not field:
                scalar = 0
        if f3 == 3 and not whole:
            field = 19 if directed_case else rng.randrange(32)
            scalar = field
            if name in {"adc", "madc", "saddu", "sadd"} and field & 16:
                scalar -= 32
        for r in range(32):
            # Repeated boundaries exercise saturation and divide exceptions.
            value = rng.choice(
                [
                    rng.getrandbits(vlen),
                    0,
                    (1 << vlen) - 1,
                    sum(1 << (i + sew - 1) for i in range(0, vlen, sew)),
                ]
            )
            if last and (r == vs1 or 8 <= r <= 15):
                value = (0x8001 << (vlen - sew)) if r == 15 else 0
            model.regs[r] = value
        if top:
            model.regs[30], model.regs[31] = 0, 5
            model.regs[8], model.regs[9] = 7, 11
        inputs = model.regs.copy()
        port_values = [scalar & ((1 << 64) - 1)]
        if f3 == 3:
            port_values = [0x56AAA59B33D68964, 0xA9555A64CC29769B]
        for port in port_values:
            model.regs = inputs.copy()
            for r, value in enumerate(inputs):
                dut.i_xw_en.value = 1
                dut.i_xw_addr.value = r
                dut.i_xw_data.value = value
                dut.i_xw_be.value = (1 << (vlen // 8)) - 1
                await FallingEdge(dut.i_clk)
            dut.i_xw_en.value = 0
            start = 0
            if whole:
                count = int(name[2:-1]) * vlen // sew
                start = rng.choice([0, 1, count - 1, count, count + 1])
            elif name == "mv_s_x":
                start = rng.choice([0, 1, vl, vl + 1])
                # Exercise the final write at every width. Without this,
                # a seed can exercise only empty or restarted inserts.
                if rm == 0:
                    vl, start = vlmax, 0
            expected_sat = execute(
                model,
                name,
                sew,
                lm,
                vl,
                vm,
                vd,
                vs1,
                vs2,
                scalar,
                f3 in [3, 4, 6],
                rm,
                start,
            )
            if os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1" and checked == 0:
                model.regs[vd] ^= 1
            insn = (
                f6 << 26
                | vm << 25
                | vs2 << 20
                | field << 15
                | f3 << 12
                | vd << 7
                | 0x57
            )
            dut.i_insn.value = insn
            dut.i_vsew.value = sew.bit_length() - 4
            dut.i_vlmul.value = lmul_code
            dut.i_vl.value = vl
            dut.i_vstart.value = start
            dut.i_rs1.value = port
            dut.i_vxrm.value = rm
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            got_sat = False
            for cycle in range(100000):
                if name == "mv_s_x":
                    # The first sample is PRE. Only an active insert
                    # uses the following write slot and delays idle.
                    insert = start == 0 and vl != 0
                    assert bool(dut.aux_we.value) == (insert and cycle == 1)
                    if dut.aux_we.value:
                        assert int(dut.aux_waddr.value) == vd
                        assert int(dut.aux_wbe.value) == (1 << (sew // 8)) - 1
                    assert bool(dut.o_idle.value) == (cycle == 1 + int(insert))
                got_sat |= bool(int(dut.o_sat.value))
                assert not int(dut.o_unsupported.value), name
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"engine timeout {name}")
            ctx = f"{name} scalar={scalar:#x} sew={sew} lmul={lmul_code} vl={vl} vm={vm} rm={rm} f3={f3}"
            assert got_sat == expected_sat, (
                f"{ctx}: saturation {got_sat} != {expected_sat}"
            )
            for r in range(32):
                dut.i_xr_addr.value = r
                await FallingEdge(dut.i_clk)
                got = int(dut.o_xr_data.value)
                if got != model.regs[r]:
                    raise AssertionError(f"{ctx} v{r}: {got:#x} != {model.regs[r]:#x}")
            checked += 1
        if top:
            if name in {"redsum", "wredsum"}:
                assert model.elem(vd, 0, 64) == 5 + 7 + 11
            top_checked.add(name)
        if last:
            assert model.elem(vd, 0, 32) == (
                0x8001 if name == "wredsumu" else 0xFFFF8001
            )
            last_lane.add(name)
    assert top_checked == at_top.keys()
    assert last_lane == {"wredsum", "wredsumu"}
    dut._log.info("%d instruction/width/rounding cases matched", checked)


def zvkt_arithmetic_forms() -> list[tuple[str, int, int]]:
    """Return the encodings and SEWs of the base-vector and Zvbb forms listed by Zvkt."""
    forms = []

    def add(
        name: str,
        f6: int,
        f3: int,
        *,
        field: int = 24,
        vm: int = 1,
        vs2: int = 8,
        sew: int = 32,
    ) -> None:
        insn = f6 << 26 | vm << 25 | vs2 << 20 | field << 15 | f3 << 12 | 16 << 7 | 0x57
        forms.append((name, insn, sew))

    for f6, (name, suffixes) in OPS.items():
        if name in {"min", "minu", "max", "maxu"}:
            continue
        for suffix in suffixes.split():
            f3 = {"vv": 0, "vx": 4, "vi": 3}[suffix]
            add(name, f6, f3, vm=int(name != "merge"))
            if name == "merge":
                add("mv", f6, f3, vs2=0)
            if name == "ror" and suffix == "vi":
                add("ror", f6 | 1, f3, sew=64)
    for field, name in UNARY.items():
        add(name, 0x12, 2, field=field)

    for name, f6, f3, selector in SPECS:
        if not (
            name.startswith(
                (
                    "wadd",
                    "wsub",
                    "wmul",
                    "wmacc",
                    "mul",
                    "mv",
                    "slide",
                    "rgather",
                    "sext",
                    "zext",
                    "nsr",
                    "mand",
                    "mor",
                    "mxor",
                    "mnand",
                    "mnor",
                    "mxnor",
                )
            )
            or name
            in {"adc", "madc", "sbc", "msbc", "wsll", "madd", "nmsub", "macc", "nmsac"}
        ):
            continue
        field = 24 if selector is None else selector
        add(
            name,
            f6,
            f3,
            field=field,
            vm=int(name not in {"adc", "madc", "sbc", "msbc"}),
            vs2=0 if name == "mv_s_x" else 8,
            sew=64 if "ext" in name else 32,
        )
        if name in {"madc", "msbc"}:
            add(name, f6, f3, field=field)
    for f6 in (0x0E, 0x0F):
        add("vfslide1", f6, 5)
    return forms


@cocotb.test()
async def zvkt_arithmetic_latency(dut: Any) -> None:
    """Compare execution times for opposite operands at the same vector configuration."""
    vlen = len(dut.i_xw_data)
    dut.i_xr_addr.value = 0
    dut.i_frm.value = 0
    dut.i_vxrm.value = 0
    await reset_engine(dut)
    dut.i_vlmul.value = 0
    dut.i_vl.value = 2
    dut.i_vstart.value = 0
    dut.i_xw_be.value = (1 << (vlen // 8)) - 1

    forms = zvkt_arithmetic_forms()
    for name, insn, sew in forms:
        dut.i_insn.value = insn
        dut.i_vsew.value = sew.bit_length() - 4
        cycles = []
        for bit in (0, 1):
            dut.i_xw_en.value = 1
            dut.i_xw_data.value = ((1 << vlen) - 1) * bit
            for r in range(32):
                dut.i_xw_addr.value = r
                await FallingEdge(dut.i_clk)
            dut.i_xw_en.value = 0
            dut.i_rs1.value = ((1 << 64) - 1) * bit
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for cycle in range(8192):
                assert not int(dut.o_unsupported.value), f"{name} {insn:#x}"
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"{name} {insn:#x} timeout")
            assert cycle, f"{name} {insn:#x} did not execute"
            cycles.append(cycle)
        assert cycles[0] == cycles[1], f"{name} {insn:#x} latency {cycles}"
    dut._log.info("%d base-vector and Zvbb forms matched paired latencies", len(forms))


@cocotb.test()
async def packed_carry_and_extension(dut: Any) -> None:
    """Check all forms, exact write slots, byte enables and overlapping groups."""
    vlen = len(dut.i_xw_data)
    # One packed beat spans all active 64-bit multiply lanes.
    beat_bits = 64 * int(dut.u_int_exec.MUL_LANES.value)
    rng = random.Random(0xADC)
    full = (1 << vlen) - 1
    model = Model(vlen)
    dut.i_xr_addr.value = dut.i_vxrm.value = dut.i_frm.value = 0
    dut.i_xw_be.value = (1 << (vlen // 8)) - 1
    await reset_engine(dut)
    forms = 0
    for name, f6, f3, code in SPECS:
        ext = name.startswith(("sext", "zext"))
        mask = name in {"madc", "msbc"}
        if not (ext or mask or name in {"adc", "sbc"}):
            continue
        factor = int(name[4:]) if ext else 1
        for sew in (8, 16, 32, 64):
            if sew < 8 * factor:
                continue
            per_reg = vlen // sew
            per_beat = beat_bits // sew
            for vm in range(2 if mask or ext else 1):
                forms += 1
                # Disjoint and overlapping groups, including a source at the
                # high end of vd and a mask destination at v0 or low vs2.
                for lm, start, vl, vd, v0 in (
                    (1, 0, per_reg, 16, full),
                    (1, 0, per_reg, 16, 0),
                    (1, 0, 0, 16, full),
                    (1, 1, 1, 16, 0),
                    (8, 3, 8 * per_reg - 1, 16 if ext else 8, full // 3),
                    (8, 5 * per_reg + 1, 8 * per_reg, 0 if mask else 16, full // 5),
                ):
                    vs2 = vd + lm - lm // factor if ext and lm == 8 else 8
                    vs1 = code if code is not None else 24
                    field = 17 if f3 == 3 else vs1
                    scalar = rng.getrandbits(64)
                    key = (name, f3, vm, sew, lm, start, vl, vd, vs2)
                    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
                    model.regs[0] = v0
                    dut.i_xw_en.value = 1
                    for r, data in enumerate(model.regs):
                        dut.i_xw_addr.value = r
                        dut.i_xw_data.value = data
                        await FallingEdge(dut.i_clk)
                    dut.i_xw_en.value = 0
                    # Snapshot all sources before the first destination update.
                    assert not execute(
                        model,
                        name,
                        sew,
                        lm,
                        vl,
                        vm,
                        vd,
                        vs1,
                        vs2,
                        signed(field, 5) if f3 == 3 else scalar,
                        f3 in (3, 4),
                        0,
                        start,
                    )
                    first = start // per_reg * per_reg
                    beats = len(range(first, vl, per_beat)) if start < vl else 0
                    writes = []
                    if beats and mask:
                        enables = (1 << ((vl + 7) // 8)) - (1 << (start // 8))
                        writes.append((8 + beats, vd, enables))
                    elif beats:
                        size = sew // 8
                        for slot, base in enumerate(range(first, vl, per_beat), 9):
                            enables = 0
                            for i in range(max(base, start), min(vl, base + per_beat)):
                                if not ext or vm or (v0 >> i) & 1:
                                    enables |= ((1 << size) - 1) << (i % per_reg * size)
                            writes.append((slot, vd + base // per_reg, enables))
                    dut.i_insn.value = (
                        f6 << 26
                        | vm << 25
                        | vs2 << 20
                        | field << 15
                        | f3 << 12
                        | vd << 7
                        | 0x57
                    )
                    dut.i_vlmul.value = lm.bit_length() - 1
                    dut.i_vsew.value = sew.bit_length() - 4
                    dut.i_vstart.value = start
                    dut.i_vl.value = vl
                    dut.i_rs1.value = scalar
                    dut.i_valid.value = 1
                    await FallingEdge(dut.i_clk)
                    dut.i_valid.value = 0
                    seen = []
                    deadline = 9 + beats if beats else 2
                    for cycle in range(1, deadline + 1):
                        assert not dut.o_unsupported.value and not dut.o_sat.value, key
                        assert bool(dut.o_idle.value) == (cycle == deadline), (
                            key,
                            cycle,
                        )
                        if dut.aux_we.value:
                            seen.append(
                                (
                                    cycle,
                                    int(dut.aux_waddr.value),
                                    int(dut.aux_wbe.value),
                                )
                            )
                        if cycle < deadline:
                            await FallingEdge(dut.i_clk)
                    assert seen == writes, (key, seen, writes)
                    for r, data in enumerate(model.regs):
                        dut.i_xr_addr.value = r
                        await FallingEdge(dut.i_clk)
                        assert int(dut.o_xr_data.value) == data, (key, r)
    assert forms == 84


@cocotb.test()
async def packed_mask_logic(dut: Any) -> None:
    """Packed mask results, overlap, restart boundaries and one beat per cycle."""
    rng = random.Random(0xB17)
    vlen = len(dut.i_xw_data)
    full = (1 << vlen) - 1
    # A Boolean truth table indexed by (vs2 << 1) | vs1 is independent
    # of the word-level datapath. The final four entries are assembler aliases.
    operations = [
        ("vmandn", 0x18, 0b0100),
        ("vmand", 0x19, 0b1000),
        ("vmor", 0x1A, 0b1110),
        ("vmxor", 0x1B, 0b0110),
        ("vmorn", 0x1C, 0b1101),
        ("vmnand", 0x1D, 0b0111),
        ("vmnor", 0x1E, 0b0001),
        ("vmxnor", 0x1F, 0b1001),
        ("vmmv", 0x19, 0b1000),
        ("vmclr", 0x1B, 0b0110),
        ("vmset", 0x1F, 0b1001),
        ("vmnot", 0x1D, 0b0111),
    ]
    edges = sorted({0, 1, 7, 8, 9, 63, 64, 65, vlen - 1, vlen})
    cases = [
        (op, vl, start)
        for op in operations
        for vl in edges
        for start in sorted({0, 1, 7, 8, 63, 64, 65, max(0, vl - 1), vl, vl + 1})
    ]
    # Sweep every bit as both the first and the last body bit, including
    # all byte and beat boundaries, then add arbitrary body intervals.
    for op in operations:
        cases.extend((op, bit + 1, bit) for bit in range(vlen))
        cases.extend(
            (op, rng.randrange(vlen + 1), rng.randrange(vlen + 1)) for _ in range(64)
        )
    rng.shuffle(cases)
    for sig in (
        "i_insn",
        "i_vsew",
        "i_vlmul",
        "i_vl",
        "i_vstart",
        "i_rs1",
        "i_vxrm",
        "i_xr_addr",
        "i_xw_addr",
        "i_xw_data",
        "i_xw_be",
    ):
        getattr(dut, sig).value = 0
    await reset_engine(dut)
    # Keep every register image so writes outside the destination are visible.
    regs = [rng.getrandbits(vlen) for _ in range(32)]
    for reg, value in enumerate(regs):
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = value
        dut.i_xw_be.value = (1 << (vlen // 8)) - 1
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0
    overheads: set[int] = set()
    counts = dict.fromkeys((op[0] for op in operations), 0)
    overlaps = [
        (16, 8, 24),
        (8, 8, 24),
        (24, 8, 24),
        (8, 8, 8),
        (0, 8, 24),
        (0, 0, 0),
        (31, 1, 2),
    ]
    for case, ((name, f6, truth), vl, start) in enumerate(cases):
        vd, vs1, vs2 = overlaps[case % len(overlaps)]
        if name in {"vmmv", "vmnot"}:
            vs1 = vs2
        elif name in {"vmclr", "vmset"}:
            vs1 = vs2 = vd
        # Ensure asymmetric source bits and both old tail values occur.
        for reg in sorted({vd, vs1, vs2}):
            regs[reg] = rng.choice(
                [0, full, full // 3, full ^ (full // 3), rng.getrandbits(vlen)]
            )
            dut.i_xw_en.value = 1
            dut.i_xw_addr.value = reg
            dut.i_xw_data.value = regs[reg]
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0
        a, b, expected = regs[vs2], regs[vs1], regs[vd]
        for bit in range(start, vl):
            index = (((a >> bit) & 1) << 1) | ((b >> bit) & 1)
            expected = (expected & ~(1 << bit)) | (((truth >> index) & 1) << bit)
        regs[vd] = expected
        # Select a legal SEW/LMUL with enough elements for vl. Mask operands
        # still occupy exactly one register, including an unaligned vd.
        geometries = [
            (sew, lm)
            for sew in range(4)
            for lm in (0, 1, 2, 3, 5, 6, 7)
            if (vlen >> (3 + sew)) * 2 ** (lm if lm < 4 else lm - 8) >= max(1, vl)
            and (8 << sew) <= 64 * 2 ** (lm if lm < 4 else lm - 8)
        ]
        sew, lm = rng.choice(geometries)
        dut.i_vsew.value = sew
        dut.i_vlmul.value = lm
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_insn.value = (
            f6 << 26 | 1 << 25 | vs2 << 20 | vs1 << 15 | 2 << 12 | vd << 7 | 0x57
        )
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        beats = 0 if start >= vl else (vl - 1) // 64 - start // 64 + 1
        context = f"{name} vl={vl} start={start} vd={vd} vs1={vs1} vs2={vs2}"
        for cycles in range(beats + 16):
            assert not int(dut.o_unsupported.value), context
            assert not int(dut.o_sat.value), context
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"packed mask latency exceeded: {context}")
        if beats:
            overheads.add(cycles - beats)
            assert len(overheads) == 1, (
                f"non-streaming mask beats: {overheads} {context}"
            )
        # Every register, including bytes straddling vstart/vl, must match.
        for reg, expected_reg in enumerate(regs):
            dut.i_xr_addr.value = reg
            await FallingEdge(dut.i_clk)
            assert int(dut.o_xr_data.value) == expected_reg, f"{context} v{reg}"
        counts[name] += 1
    assert all(count > 0 for count in counts.values())
    dut._log.info(
        "Packed mask cases VLEN=%d: %s; cycle overhead=%s", vlen, counts, overheads
    )


def fixed_inputs(name: str, sew: int, count: int) -> list[int]:
    """Construct representable remainders and both sides of the clip limits."""
    narrow = name.startswith("nclip")
    width = 2 * sew if narrow else sew
    shift = count % width
    sign = name in ("ssra", "nclip")
    # At shift w-1 only two quotients fit, -1 and 0 for signed inputs.
    kept = {-1 if sign else 1, 0}
    if not shift:
        # Distinguish no shift from any nonzero arithmetic right shift.
        kept = {-4, -3} if sign else {2, 3}
    if narrow and shift <= 2:
        high = (1 << (sew - int(sign))) - 1
        limits = (high, -high - 1) if sign else (high,)
        kept.update(limit + delta for limit in limits for delta in (-1, 0, 1))
    # At shift one, half + 1 carries into the quotient. Exercise the
    # three distinct remainders at shift two and at the maximum shift.
    remainders = [0]
    if shift:
        half = 1 << (shift - 1)
        remainders = [half - 1, half] + ([half + 1] if shift > 1 else [])
    values = [(q << shift) + r for q in sorted(kept) for r in remainders]
    assert all(-(1 << (width - 1)) <= x < 1 << (width - int(sign)) for x in values)
    return [x % (1 << width) for x in values]


async def start_integer(dut: Any) -> None:
    """Reset the integer engine and enable full register initialization."""
    dut.i_xw_be.value = (1 << (len(dut.i_xw_data) // 8)) - 1
    await reset_engine(dut)


async def check_boundary(
    dut: Any,
    model: Model,
    bins: Bins,
    key: tuple,
    name: str,
    f6: int,
    f3: int,
    sew: int,
    lm: int,
    start: int,
    vl: int,
    vd: int,
    vm: int,
    count: int,
    rm: int,
) -> bool:
    """Check acceptance, byte enables, saturation and register readback."""
    vs2, vs1 = 8, 24
    size = sew // 8
    regbytes = model.vlen // 8
    wide = name.startswith("nclip")
    dest = range(vd, vd + lm)
    regs = {0, *dest, *range(vs2, vs2 + lm * (2 if wide else 1))}
    if f3 == 0:
        regs.add(vs1)
    dut.i_xw_en.value = 1
    for reg in sorted(regs):
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = model.regs[reg]
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0
    # The product stream writes a zero byte mask for a fully masked beat.
    # The packed path suppresses that write.
    lanes = int(dut.u_int_exec.MUL_LANES.value)
    product = name == "smul" and lanes == 8
    per_beat = 8 * lanes // size
    writes = []
    for first in range(0, vl, per_beat):
        enables = 0
        for i in range(max(start, first), min(first + per_beat, vl)):
            if vm or (model.regs[0] >> i) & 1:
                enables |= ((1 << size) - 1) << (i * size % regbytes)
        if enables or (product and start < vl and first + per_beat > start):
            writes.append((vd + first * size // regbytes, enables))
    sat = execute(model, name, sew, lm, vl, vm, vd, vs1, vs2, count, f3 != 0, rm, start)
    field = count if f3 == 3 else vs1
    dut.i_insn.value = (
        f6 << 26 | vm << 25 | vs2 << 20 | field << 15 | f3 << 12 | vd << 7 | 0x57
    )
    dut.i_vsew.value = sew.bit_length() - 4
    dut.i_vlmul.value = lm.bit_length() - 1
    dut.i_vl.value = vl
    dut.i_vstart.value = start
    dut.i_rs1.value = count if f3 == 4 else bins.rng.getrandbits(64)
    dut.i_vxrm.value = rm
    assert dut.o_idle.value
    dut.i_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    assert not dut.o_idle.value, key
    bins.accept(key)
    seen = []
    got_sat = False
    for _ in range(16 + 32 * (vl - start)):
        assert not dut.o_unsupported.value, key
        got_sat |= bool(dut.o_sat.value)
        if dut.aux_we.value:
            seen.append((int(dut.aux_waddr.value), int(dut.aux_wbe.value)))
        if dut.o_idle.value:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(key)
    assert seen == writes, (key, seen, writes)
    for reg in sorted(regs):
        dut.i_xr_addr.value = reg
        await FallingEdge(dut.i_clk)
        assert int(dut.o_xr_data.value) == model.regs[reg], (key, reg)
    bins.check(key, int(got_sat), int(sat))
    return sat


@cocotb.test()
async def fixed_point_boundaries(dut: Any) -> None:
    """Isolate one restarted lane and repeat each operand with that lane disabled."""
    vlen = len(dut.i_xw_data)
    model = Model(vlen)
    cases = []
    for name, f6, f3, _ in SPECS:
        if f3 == 0 and name in ("sadd", "saddu", "ssub", "ssubu"):
            # ELEN 64 precludes narrowing to 64. Exercise vxsat at every
            # destination width with a sum or difference one unit from clip.
            for sew in (8, 16, 32, 64):
                signed_op = name in ("sadd", "ssub")
                top = 1 << (sew - int(signed_op))
                low = -top if signed_op else 0
                base = low + 1 if name.startswith("ssub") else top - 2
                for operand in (0, 1, 2):
                    for rm in range(4):
                        cases.append(
                            (name, f6, f3, sew, operand, base % (1 << sew), rm)
                        )
        if name not in ("ssrl", "ssra", "nclipu", "nclip"):
            continue
        narrow = name.startswith("nclip")
        for sew in (8, 16, 32) if narrow else (8, 16, 32, 64):
            w = sew * (2 if narrow else 1)
            for count in (0, 1, 2, w - 1, w, w + 1, 2 * w - 1):
                if f3 == 3 and count >= 32:
                    continue
                for x in fixed_inputs(name, sew, count):
                    for rm in range(4):
                        cases.append((name, f6, f3, sew, count, x, rm))
    bins = Bins("fixed", ((*case, vm) for case in cases for vm in (0, 1)))
    bins.rng.shuffle(cases)
    await start_integer(dut)
    saturated = set()
    for case in cases:
        name, f6, f3, sew, count, x, rm = case
        width = sew * (2 if name.startswith("nclip") else 1)
        lane = vlen // sew - 1
        for r in (8, 9, 16, 24):
            model.regs[r] = bins.rng.getrandbits(vlen)
        model.regs[0] = 0
        model.set_elem(8, lane, width, x)
        model.set_elem(24, lane, sew, count)
        for vm in (0, 1):
            sat = await check_boundary(
                dut,
                model,
                bins,
                (*case, vm),
                name,
                f6,
                f3,
                sew,
                1,
                lane,
                lane + 1,
                16,
                vm,
                count,
                rm,
            )
            if sat:
                assert vm
                saturated.add((name, sew, rm))
    assert saturated == {
        (name, sew, rm)
        for name in ("nclip", "nclipu", "sadd", "saddu", "ssub", "ssubu")
        for sew in (8, 16, 32, 64)
        if sew < 64 or not name.startswith("nclip")
        for rm in range(4)
    }
    bins.report()


@cocotb.test()
async def mask_alias_boundaries(dut: Any) -> None:
    """Check byte masks and source aliasing across lane, beat and register ends."""
    vlen = len(dut.i_xw_data)
    model = Model(vlen)
    row = vlen // 8
    cases = [
        (edge, delta, pattern, vd)
        for edge in sorted({8, min(row, 32), row, 2 * row})
        for delta in (-1, 0, 1)
        for pattern in masks(edge + delta - 1)
        for vd in (16, 8)
    ]
    bins = Bins("alias", cases)
    await start_integer(dut)
    for key in cases:
        edge, delta, pattern, vd = key
        vl = edge + delta
        if vd == 16:
            for r in range(8, 12):
                model.regs[r] = bins.rng.getrandbits(vlen)
                model.regs[r + 8] = model.regs[r]
        # Skip byte zero and enable the entire tail to expose stray writes.
        model.regs[0] = (masks(vl - 1)[pattern] << 1) | 1 | ((1 << vlen) - (1 << vl))
        await check_boundary(
            dut, model, bins, key, "saddu", 0x20, 4, 8, 4, 1, vl, vd, 0, 1, 0
        )
    bins.report()


@cocotb.test()
async def mask_unit_64b_stream(dut: Any) -> None:
    """Verify 64-bit vec_mask_unit streaming for vmsbf/vmsof/vmsif, viota.m and vid.v."""
    rng = random.Random(0x64B5CA)
    vlen = len(dut.i_xw_data)
    full = (1 << vlen) - 1
    model = Model(vlen)
    await start_integer(dut)

    async def stage_registers(values: dict[int, int]) -> None:
        for reg, value in sorted(values.items()):
            model.regs[reg] = value
            dut.i_xw_en.value = 1
            dut.i_xw_addr.value = reg
            dut.i_xw_data.value = value
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

    await stage_registers({reg: rng.getrandbits(vlen) for reg in range(32)})

    async def run_mask_op(
        name: str,
        code: int,
        sew: int,
        lm_code: int,
        lm: float,
        vl: int,
        start: int,
        vm: int,
        vd: int,
        vs2: int,
        *,
        src_val: int | None = None,
        v0_val: int | None = None,
        old_vd: int | None = None,
        defer_readback: bool = False,
    ) -> tuple[int, list[tuple[int, int]]]:
        updates: dict[int, int] = {}
        if v0_val is not None:
            updates[0] = v0_val & full
        if src_val is not None:
            updates[vs2] = src_val & full
        if old_vd is not None:
            nregs = max(1, int(lm)) if name in {"iota", "id"} else 1
            for off in range(nregs):
                updates[vd + off] = (old_vd ^ (off * 0x5A5A5A5A)) & full
        await stage_registers(updates)

        expected_writes = []
        if name in {"iota", "id"}:
            byte_masks: dict[int, int] = {}
            elem_bytes = sew // 8
            for elem in range(start, vl):
                if vm or model.regs[0] & (1 << elem):
                    beat, offset = divmod(elem * elem_bytes, 8)
                    byte_masks[beat] = byte_masks.get(beat, 0) | (
                        ((1 << elem_bytes) - 1) << offset
                    )
            for beat, enable in byte_masks.items():
                reg, lane = divmod(beat, vlen // 64)
                expected_writes.append((vd + reg, enable << (lane * 8)))
        elif start < vl:
            expected_writes = [
                (vd, 0xFF << (8 * beat)) for beat in range(start // 64, (vl + 63) // 64)
            ]

        execute(model, name, sew, lm, vl, vm, vd, code, vs2, 0, False, 0, start)
        dut.i_vsew.value = sew.bit_length() - 4
        dut.i_vlmul.value = lm_code
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_rs1.value = 0
        dut.i_vxrm.value = 0
        dut.i_insn.value = (
            0x14 << 26 | vm << 25 | vs2 << 20 | code << 15 | 2 << 12 | vd << 7 | 0x57
        )
        assert int(dut.o_idle.value)
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0

        ctx = (
            f"{name} sew={sew} lm={lm} vl={vl} start={start} vm={vm} vd={vd} vs2={vs2}"
        )
        writes: list[tuple[int, int]] = []
        for cycles in range(256):
            assert not int(dut.o_unsupported.value), ctx
            assert not int(dut.o_sat.value), ctx
            if int(dut.aux_we.value):
                waddr = int(dut.aux_waddr.value)
                wbe = int(dut.aux_wbe.value)
                assert wbe != 0, f"zero byte enable write: {ctx}"
                writes.append((waddr, wbe))
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout: {ctx}")

        assert writes == expected_writes, (
            f"write addresses or byte enables differ: {ctx}, "
            f"got={writes}, expected={expected_writes}"
        )
        if defer_readback:
            return cycles, writes
        for reg in range(32):
            dut.i_xr_addr.value = reg
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[reg], (
                f"{ctx} v{reg}: got={got:#x} exp={model.regs[reg]:#x}"
            )
        return cycles, writes

    # 1. Mask prefix scans (vmsbf/vmsof/vmsif): boundaries, masking, v0/vs2
    #    aliasing, reseeding and constant operand-independent latency.
    scan_ops = [("msbf", 1), ("msof", 2), ("msif", 3)]
    scan_overheads: set[int] = set()
    scan_bounds = [
        (0, 0),
        (5, 5),
        (1, 0),
        (63, 0),
        (64, 0),
        (65, 0),
        (vlen - 1, 0),
        (vlen, 0),
        (2, 1),
        (65, 63),
        (65, 64),
        (vlen, 63),
        (vlen, vlen - 1),
    ]
    scan_patterns = [
        0,
        1,
        1 << 63,
        1 << 64,
        (1 << 3) | (1 << 63) | (1 << 64) | (1 << (vlen - 2)),
        full,
    ]
    checked = 0
    for name, code in scan_ops:
        for idx_b, (vl, start) in enumerate(scan_bounds):
            beats = 0 if start >= vl else (vl - 1) // 64 - start // 64 + 1
            for vm in (1, 0):
                pairs = [(16, 8), (16, 0), (0, 8)] if vm else [(16, 8), (16, 0)]
                vd, vs2 = pairs[idx_b % len(pairs)]
                latencies: set[int] = set()
                for pat in scan_patterns:
                    v0_val = (
                        full
                        if vm
                        else rng.choice([0, full, ~pat & full, rng.getrandbits(vlen)])
                    )
                    if vs2 == 0:
                        src_val = v0_val
                    else:
                        pre_bit = (1 << (start - 1)) if start > 0 else 0
                        tail_bit = (1 << vl) if vl < vlen else 0
                        src_val = pat | pre_bit | tail_bit
                    old_vd = rng.getrandbits(vlen) | 1 | (1 << (vlen - 1))
                    cyc, _ = await run_mask_op(
                        name,
                        code,
                        8,
                        3,
                        8,
                        vl,
                        start,
                        vm,
                        vd,
                        vs2,
                        src_val=src_val,
                        v0_val=v0_val,
                        old_vd=old_vd,
                    )
                    latencies.add(cyc)
                    if beats:
                        scan_overheads.add(cyc - beats)
                    checked += 1
                assert len(latencies) == 1, (
                    f"operand-dependent scan latency {name} vl={vl} start={start} "
                    f"vm={vm}: {latencies}"
                )
    assert len(scan_overheads) == 1, f"non-streaming scan cadence: {scan_overheads}"

    # 2. viota.m and vid.v across all SEWs (8/16/32/64), LMUL=1/8..8,
    #    mid-beat vstart/vl, empty bodies, sparse masks (zero-enable beat skip),
    #    back-to-back reseeding, and operand-independent vs2 latency.
    iota_overheads: set[int] = set()
    lm_table = [(5, 0.125), (6, 0.25), (7, 0.5), (0, 1), (1, 2), (2, 4), (3, 8)]
    for sew in (8, 16, 32, 64):
        epb = 64 // sew
        for lm_code, lm in lm_table:
            if sew > 64 * lm:
                continue
            vlmax = int((vlen // sew) * lm)
            if vlmax == 0:
                continue
            vd = 8
            vs2 = 24
            bounds = sorted(
                {
                    (0, 0),
                    (1, 1),
                    (min(epb + 1, vlmax), 0),
                    (vlmax, 0),
                    (vlmax, min(epb - 1, vlmax)),
                    (vlmax, min(epb, vlmax)),
                    (vlmax, max(0, vlmax - 1)),
                }
            )
            for vl, start in bounds:
                beats = 0 if start >= vl else (vl - 1) // epb - start // epb + 1
                for name, code in (("iota", 16), ("id", 17)):
                    op_vs2 = 0 if name == "id" else vs2
                    for vm in (1, 0):
                        v0_cases = (
                            [full]
                            if vm
                            else [0, 1 | (1 << max(0, vl - 1)), rng.getrandbits(vlen)]
                        )
                        for v0_val in v0_cases:
                            src_cases: list[int | None] = (
                                [0, full] if name == "iota" else [None]
                            )
                            latencies = set()
                            for iota_src in src_cases:
                                cyc, _ = await run_mask_op(
                                    name,
                                    code,
                                    sew,
                                    lm_code,
                                    lm,
                                    vl,
                                    start,
                                    vm,
                                    vd,
                                    op_vs2,
                                    src_val=iota_src,
                                    v0_val=v0_val,
                                    old_vd=rng.getrandbits(vlen),
                                )
                                latencies.add(cyc)
                                if vm and beats:
                                    iota_overheads.add(cyc - beats)
                                checked += 1
                            assert len(latencies) == 1, (
                                f"operand-dependent {name} latency sew={sew} lm={lm} "
                                f"vl={vl} start={start} vm={vm}: {latencies}"
                            )
    assert len(iota_overheads) == 1, f"non-streaming iota/id cadence: {iota_overheads}"

    # 3. Issue the zero-mask iota on the first idle cycle after the first iota.
    # Stage both sources and destinations before the pair.
    await stage_registers({8: full, 9: full, 24: full, 25: 0})
    vl = vlen // 32
    await run_mask_op("iota", 16, 32, 0, 1, vl, 0, 1, 8, 24, defer_readback=True)
    await run_mask_op("iota", 16, 32, 0, 1, vl, 0, 1, 9, 25)
    await run_mask_op("iota", 16, 32, 0, 1, vl, 1, 1, 8, 24, src_val=0)
    await run_mask_op("msbf", 1, 8, 3, 8, vlen, 0, 1, 16, 8, src_val=1)
    await run_mask_op("msbf", 1, 8, 3, 8, vlen, 3, 1, 16, 8, src_val=0)
    await run_mask_op("id", 17, 8, 3, 8, vlen, 0, 1, 8, 0)
    await run_mask_op("id", 17, 8, 3, 8, vlen, 65, 1, 8, 0)
    await run_mask_op(
        "iota", 16, 16, 1, 2, 2 * (vlen // 16), 0, 1, 8, 0, v0_val=full, src_val=full
    )
    await run_mask_op("id", 17, 16, 1, 2, 2 * (vlen // 16), 3, 1, 8, 0)
    dut._log.info(
        "mask_unit_64b_stream VLEN=%d: %d cases matched; scan_ov=%s iota_ov=%s",
        vlen,
        checked + 9,
        scan_overheads,
        iota_overheads,
    )


@cocotb.test()
async def perm_slide_gather_compress_pipe(dut: Any) -> None:
    """Verify beat-parallel vslide*, pipelined vrgather*, and vcompress.vm."""
    rng = random.Random(0x511DE6A)
    vlen = len(dut.i_xw_data)
    full = (1 << vlen) - 1
    model = Model(vlen)
    await start_integer(dut)
    for reg in range(32):
        model.regs[reg] = rng.getrandbits(vlen)
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = reg
        dut.i_xw_data.value = model.regs[reg]
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0

    lm_table = [(5, 0.125), (6, 0.25), (7, 0.5), (0, 1), (1, 2), (2, 4), (3, 8)]

    async def run_perm_op(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        lm: float,
        vl: int,
        start: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        scalar: int,
        *,
        v0_val: int | None = None,
        vs1_vals: dict[int, int] | None = None,
        vs2_vals: dict[int, int] | None = None,
        check_all_regs: bool = True,
    ) -> tuple[int, list[tuple[int, int]]]:
        updates: dict[int, int] = {}
        if v0_val is not None:
            updates[0] = v0_val & full
        if vs1_vals is not None:
            for r, val in vs1_vals.items():
                updates[r] = val & full
        if vs2_vals is not None:
            for r, val in vs2_vals.items():
                updates[r] = val & full
        nregs = max(1, int(lm))
        for off in range(nregs):
            if (vd + off) not in updates:
                updates[vd + off] = rng.getrandbits(vlen)
        for reg, val in sorted(updates.items()):
            model.regs[reg] = val
            dut.i_xw_en.value = 1
            dut.i_xw_addr.value = reg
            dut.i_xw_data.value = val
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

        field = (scalar & 0x1F) if f3 == 3 else vs1
        eff_scalar = field if f3 == 3 else (scalar & ((1 << 64) - 1))
        execute(
            model,
            name,
            sew,
            lm,
            vl,
            vm,
            vd,
            vs1,
            vs2,
            eff_scalar,
            f3 in (3, 4, 6),
            0,
            start,
        )
        dut.i_vsew.value = sew.bit_length() - 4
        dut.i_vlmul.value = lm_code
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_rs1.value = rng.getrandbits(64) if f3 == 3 else eff_scalar
        dut.i_vxrm.value = 0
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | vs2 << 20 | field << 15 | f3 << 12 | vd << 7 | 0x57
        )
        assert int(dut.o_idle.value)
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0

        ctx = (
            f"{name} f3={f3} sew={sew} lm={lm} vl={vl} start={start} "
            f"vm={vm} vd={vd} vs2={vs2} vs1={vs1} sc={eff_scalar:#x}"
        )
        writes: list[tuple[int, int]] = []
        for cycles in range(vlen + 64):
            assert not int(dut.o_unsupported.value), ctx
            assert not int(dut.o_sat.value), ctx
            assert not int(dut.u_int_exec.o_pmu_iter.value), f"iter pulse: {ctx}"
            if int(dut.aux_we.value):
                waddr = int(dut.aux_waddr.value)
                wbe = int(dut.aux_wbe.value)
                assert wbe != 0, f"zero byte enable write: {ctx}"
                writes.append((waddr, wbe))
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout: {ctx}")

        regs_to_check = (
            range(32)
            if check_all_regs
            else sorted(
                {0, (vd - 1) & 31, (vd + nregs) & 31}
                | {vd + off for off in range(nregs)}
                | ({vs2 + off for off in range(nregs)} if vs2_vals else set())
            )
        )
        for reg in regs_to_check:
            dut.i_xr_addr.value = reg
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[reg], (
                f"{ctx} v{reg}: got={got:#x} exp={model.regs[reg]:#x}"
            )
        return cycles + 1, writes

    checked = 0

    # 1. All 6 vslide* forms: SEW=8..64, LMUL=1/8..8, aliasing vd==vs2,
    #    vstart/vl boundaries, masking, out-of-range offsets, and fixed
    #    constant latency per register count regardless of offset/data.
    slide_forms = [
        ("slideup", 0x0E, 4),
        ("slideup", 0x0E, 3),
        ("slidedown", 0x0F, 4),
        ("slidedown", 0x0F, 3),
        ("slide1up", 0x0E, 6),
        ("slide1down", 0x0F, 6),
    ]
    for sew in (8, 16, 32, 64):
        epr = vlen // sew
        for lm_code, lm in lm_table:
            if sew > 64 * lm:
                continue
            vlmax = int(epr * lm)
            nregs = max(1, int(lm))
            bounds = sorted(
                {
                    (0, 0),
                    (1, 1),
                    (1, 0),
                    (vlmax, 0),
                    (max(1, vlmax - 1), min(1, max(0, vlmax - 2))),
                    (vlmax, min(epr, max(0, vlmax - 1))),
                }
            )
            for name, f6, f3 in slide_forms:
                for b_idx, (vl, start) in enumerate(bounds):
                    offsets = (
                        [0, 1, 31]
                        if f3 == 3
                        else [0, 1, epr - 1, epr, vlmax, (1 << 64) - 1]
                        if f3 == 4
                        else [0, rng.getrandbits(64)]
                    )
                    vm = b_idx & 1
                    vd = 8
                    # Test both disjoint vd!=vs2 and overlapping vd==vs2.
                    vs2 = 8 if (b_idx % 2 == 0) else 16
                    v0_val = (
                        full if vm else rng.choice([0, full, rng.getrandbits(vlen)])
                    )
                    src_map = {vs2 + off: rng.getrandbits(vlen) for off in range(nregs)}
                    latencies: set[int] = set()
                    for off_idx, off in enumerate(offsets):
                        cyc, _ = await run_perm_op(
                            name,
                            f6,
                            f3,
                            sew,
                            lm_code,
                            lm,
                            vl,
                            start,
                            vm,
                            vd,
                            vs2,
                            0,
                            off,
                            v0_val=v0_val,
                            vs2_vals=src_map,
                            check_all_regs=(off_idx == 0 and b_idx in (0, 3)),
                        )
                        latencies.add(cyc)
                        checked += 1
                    assert len(latencies) == 1, (
                        f"non-constant slide latency {name} f3={f3} sew={sew} "
                        f"lm={lm} vl={vl} start={start}: {latencies}"
                    )
                    expected_cyc = (
                        2 if start >= vl else 6 + ((vl - 1) // epr - start // epr + 1)
                    )
                    assert next(iter(latencies)) == expected_cyc, (
                        f"slide latency mismatch {name} sew={sew} lm={lm} "
                        f"vl={vl} start={start}: got {latencies} exp {expected_cyc}"
                    )

    # 2. All 4 vrgather* forms (vrgather.vv/.vx/.vi, vrgatherei16.vv):
    #    SEW=8..64, LMUL=1/8..8, out-of-range indices, masking, vstart,
    #    single-reg fast path (LMUL <= 1) vs pipelined multi-reg path,
    #    and constant operand-independent latency.
    gather_forms = [
        ("rgather", 0x0C, 0),
        ("rgather", 0x0C, 4),
        ("rgather", 0x0C, 3),
        ("rgatherei16", 0x0E, 0),
    ]
    for sew in (8, 16, 32, 64):
        epr = vlen // sew
        for lm_code, lm in lm_table:
            if sew > 64 * lm:
                continue
            vlmax = int(epr * lm)
            nregs = max(1, int(lm))
            for name, f6, f3 in gather_forms:
                if name == "rgatherei16":
                    emul_idx = lm * 16 / sew
                    if not (0.125 <= emul_idx <= 8):
                        continue
                    idx_regs = max(1, int(emul_idx))
                    bw = 16
                else:
                    idx_regs = nregs
                    bw = sew
                vd = 8
                vs2 = 16
                vs1 = 24
                if (f3 in (3, 4) or lm <= 1) and (lm_code & 1):
                    vs2 = vd  # Single-reg / scalar gather alias safety
                bounds = sorted(
                    {
                        (0, 0),
                        (1, 1),
                        (1, 0),
                        (min(epr + 1, vlmax), 0),
                        (vlmax, max(0, vlmax - 3)),
                    }
                )
                for b_idx, (vl, start) in enumerate(bounds):
                    vm = b_idx & 1
                    v0_val = (
                        full if vm else rng.choice([0, full, rng.getrandbits(vlen)])
                    )
                    vs2_map = {vs2 + off: rng.getrandbits(vlen) for off in range(nregs)}
                    latencies = set()
                    for trial in range(2):
                        if f3 == 3:
                            sc = 0 if trial == 0 else 31
                            vs1_map = None
                        elif f3 == 4:
                            sc = (
                                0
                                if trial == 0
                                else rng.choice([vlmax - 1, vlmax, (1 << 64) - 1])
                            )
                            vs1_map = None
                        else:
                            sc = 0
                            vs1_map = {vs1 + off: 0 for off in range(idx_regs)}
                            tmp = Model(vlen)
                            for elem_i in range(vlmax):
                                idx_val = (
                                    0
                                    if trial == 0
                                    else rng.choice(
                                        [
                                            0,
                                            vlmax - 1,
                                            vlmax,
                                            (1 << bw) - 1,
                                            rng.randrange(vlmax),
                                        ]
                                    )
                                )
                                tmp.set_elem(vs1, elem_i, bw, idx_val & ((1 << bw) - 1))
                            for off in range(idx_regs):
                                vs1_map[vs1 + off] = tmp.regs[vs1 + off]
                        cyc, _ = await run_perm_op(
                            name,
                            f6,
                            f3,
                            sew,
                            lm_code,
                            lm,
                            vl,
                            start,
                            vm,
                            vd,
                            vs2,
                            vs1,
                            sc,
                            v0_val=v0_val,
                            vs1_vals=vs1_map,
                            vs2_vals=vs2_map,
                            check_all_regs=(trial == 0 and b_idx == 0),
                        )
                        latencies.add(cyc)
                        checked += 1
                    assert len(latencies) == 1, (
                        f"non-constant gather latency {name} f3={f3} sew={sew} "
                        f"lm={lm} vl={vl} start={start}: {latencies}"
                    )
                    if start >= vl:
                        exp_cyc = 2
                    elif f3 in (3, 4):
                        exp_cyc = 6 + ((vl - 1) // epr - start // epr + 1)
                    else:
                        exp_cyc = (6 if lm <= 1 else 8) + (vl - start)
                    assert next(iter(latencies)) == exp_cyc, (
                        f"gather latency mismatch {name} f3={f3} sew={sew} lm={lm} "
                        f"vl={vl} start={start}: got {latencies} exp {exp_cyc}"
                    )

    # 3. vcompress.vm: SEW=8..64, LMUL=1/8..8, all-0/all-1/alternating/edge
    #    masks, vstart>0, vl=0, tail undisturbed, direct executor alias stress,
    #    and pipelined 1 source element/cycle cadence.
    for sew in (8, 16, 32, 64):
        epr = vlen // sew
        for lm_code, lm in lm_table:
            if sew > 64 * lm:
                continue
            vlmax = int(epr * lm)
            nregs = max(1, int(lm))
            bounds = sorted(
                {
                    (0, 0),
                    (1, 1),
                    (1, 0),
                    (vlmax, 0),
                    (vlmax, min(3, max(0, vlmax - 1))),
                    (max(1, vlmax - 1), 1 if vlmax > 2 else 0),
                }
            )
            mask_pats = [
                0,
                full,
                int("55" * (vlen // 8), 16),
                1 | (1 << max(0, vlmax - 1)),
                (1 << min(epr - 1, vlmax - 1)) | (1 << min(epr, vlmax - 1)),
                rng.getrandbits(vlen),
            ]
            for b_idx, (vl, start) in enumerate(bounds):
                vd = 8
                vs2 = 8 if (b_idx == 1) else 16
                vs1 = 8 if (b_idx == 2) else 24
                vs2_map = {vs2 + off: rng.getrandbits(vlen) for off in range(nregs)}
                for mpat in mask_pats:
                    vs1_map = {vs1: mpat & full}
                    cyc, writes = await run_perm_op(
                        "compress",
                        0x17,
                        2,
                        sew,
                        lm_code,
                        lm,
                        vl,
                        start,
                        1,
                        vd,
                        vs2,
                        vs1,
                        0,
                        vs1_vals=vs1_map,
                        vs2_vals=vs2_map,
                        check_all_regs=(mpat == 0 and b_idx == 0),
                    )
                    checked += 1
                    sel_count = (
                        0
                        if start >= vl
                        else ((mpat >> start) & ((1 << (vl - start)) - 1)).bit_count()
                    )
                    exp_writes = (sel_count + epr - 1) // epr if sel_count else 0
                    assert len(writes) == exp_writes, (
                        f"compress write count sew={sew} lm={lm} vl={vl} start={start} "
                        f"sel={sel_count}: got {len(writes)} exp {exp_writes}"
                    )
                    if start >= vl:
                        assert cyc == 2
                    else:
                        n_el = vl - start
                        assert cyc in (4 + n_el, 5 + n_el), (
                            f"compress latency sew={sew} lm={lm} n={n_el}: got {cyc}"
                        )

    # Drive the reserved vd=vs1 overlap directly to check mask capture.
    # Two selected elements across the source group leave a partial word
    # that writes on the last cycle, when the internal state goes idle.
    vl = vlen // 4
    _, writes = await run_perm_op(
        "compress",
        0x17,
        2,
        8,
        1,
        2,
        vl,
        0,
        1,
        8,
        16,
        8,
        0,
        vs1_vals={8: 1 | (1 << (vl - 1))},
        vs2_vals={16: 0xA5, 17: 0xB2 << (vlen - 8)},
    )
    assert writes == [(8, 0b11)], f"expected one partial terminal write, saw {writes}"
    checked += 1

    # Select two of every three elements across three source registers. Each
    # alias must pack two complete destination registers through the direct port.
    elements_per_reg = vlen // 32
    vl = 3 * elements_per_reg
    selection = sum(1 << element for element in range(vl) if element % 3 != 1)
    all_bytes = (1 << (vlen // 8)) - 1
    for vd, vs2, vs1 in ((8, 8, 24), (8, 16, 8), (0, 16, 24)):
        _, writes = await run_perm_op(
            "compress",
            0x17,
            2,
            sew=32,
            lm_code=2,
            lm=4,
            vl=vl,
            start=0,
            vm=1,
            vd=vd,
            vs2=vs2,
            vs1=vs1,
            scalar=0,
            vs1_vals={vs1: selection},
            vs2_vals={vs2 + offset: rng.getrandbits(vlen) for offset in range(4)},
        )
        assert writes == [(vd, all_bytes), (vd + 1, all_bytes)], (vd, vs2, vs1, writes)
        checked += 1

    dut._log.info(
        "perm_slide_gather_compress_pipe VLEN=%d: %d cases matched",
        vlen,
        checked,
    )


@cocotb.test()
async def mul_4x_edge_cases(dut: Any) -> None:
    """Check drained multiply and MAC results, write counts, masking and vsmul rounding."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0x4444 + vlen)
    model = Model(vlen)
    full_be = (1 << (vlen // 8)) - 1
    dut.i_xw_be.value = full_be
    await reset_engine(dut, cycles=1)

    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    dut.i_xw_en.value = 1
    for r, val in enumerate(model.regs):
        dut.i_xw_addr.value = r
        dut.i_xw_data.value = val
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0

    async def run_one(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        scalar: int = 0,
        rm: int = 0,
        start: int = 0,
    ) -> tuple[int, int]:
        lm = 2 ** (lm_code if lm_code < 4 else lm_code - 8)
        check_operands(name, f3, f6, None, vm, vd, vs1, vs2, sew, lm)
        exp_sat = execute(
            model, name, sew, lm, vl, vm, vd, vs1, vs2, scalar, f3 in (4, 6), rm, start
        )
        dut.i_insn.value = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        dut.i_vsew.value = sew.bit_length() - 4
        dut.i_vlmul.value = lm_code
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_rs1.value = scalar
        dut.i_vxrm.value = rm
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        sat_seen = False
        writes = 0
        for cyc in range(1200):
            assert not dut.o_unsupported.value, (name, sew, lm)
            if dut.o_sat.value:
                sat_seen = True
            if dut.aux_we.value:
                writes += 1
            if dut.o_idle.value:
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"timeout in mul_4x_edge_cases: {name}")
        assert sat_seen == exp_sat, (name, sat_seen, exp_sat)
        for r in range(32):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[r], (
                f"mul_4x_edge_cases {name} sew={sew} lm={lm} v{r}: "
                f"got={got:#x} exp={model.regs[r]:#x}"
            )
        return cyc + 1, writes

    # 1. Isolated drained m1/m2/m4/m8 instruction checks (run_one waits for
    #    o_idle and reads all 32 registers between calls; streaming back-to-back
    #    bypass chains are exercised in test_vec_engine_split.py and
    #    test_vec_dot_fp_pair.py): vmul/vmacc/vnmsac/vmadd/vnmsub/vdot4*/vwmacc,
    #    masked partial-byte updates, interleaved redsum, and vsmul.
    mul_bits = 64 * int(dut.u_int_exec.MUL_LANES.value)
    mul_beats_per_reg = vlen // mul_bits
    wide_beats_per_src = 2 * mul_beats_per_reg
    checked = 0
    for lm_code, lm in ((0, 1), (1, 2), (2, 4), (3, 8)):
        epr32 = vlen // 32
        vl32 = epr32 * lm
        # vmul -> vmacc -> vnmsac -> dotss -> dotuu -> dotsu -> dotus.vx
        for name, f6, f3 in (
            ("mul", 0x25, 2),
            ("macc", 0x2D, 2),
            ("nmsac", 0x2F, 2),
            ("madd", 0x29, 2),
            ("nmsub", 0x2B, 2),
            ("dotss", 0x2C, 2),
            ("dotuu", 0x28, 2),
            ("dotsu", 0x2A, 2),
            ("dotus", 0x2E, 6),
        ):
            _, w = await run_one(
                name, f6, f3, 32, lm_code, vl32, 1, 8, 16, 24, rng.getrandbits(64)
            )
            assert w == lm * mul_beats_per_reg, (name, lm, w)
            checked += 1
        # Masked partial-byte MAC + dot4
        for name, f6, f3 in (("macc", 0x2D, 2), ("dotss", 0x2C, 2), ("madd", 0x29, 2)):
            await run_one(
                name, f6, f3, 32, lm_code, vl32, 0, 8, 16, 24, rng.getrandbits(64)
            )
            checked += 1
        # Widening vwmul -> vwmacc -> vwmaccu -> vwmaccsu -> vwmaccus.vx (up to m4)
        if lm <= 4:
            epr16 = vlen // 16
            vl16 = epr16 * lm
            for name, f6, f3 in (
                ("wmul", 0x3B, 2),
                ("wmacc", 0x3D, 2),
                ("wmaccu", 0x3C, 2),
                ("wmaccsu", 0x3F, 2),
                ("wmaccus", 0x3E, 6),
            ):
                _, w = await run_one(
                    name, f6, f3, 16, lm_code, vl16, 1, 8, 16, 24, rng.getrandbits(64)
                )
                assert w == lm * wide_beats_per_src, (name, lm, w)
                checked += 1
            # Masked widening MAC
            await run_one("wmacc", 0x3D, 2, 16, lm_code, vl16, 0, 8, 16, 24)
            checked += 1

    # 2. Interleaved reduction -> MAC non-poisoning + vsmul
    epr32 = vlen // 32
    await run_one("redsum", 0x00, 2, 32, 0, epr32, 1, 8, 16, 24)
    await run_one("macc", 0x2D, 2, 32, 0, epr32, 1, 8, 16, 24)
    await run_one("smul", 0x27, 0, 16, 0, vlen // 16, 1, 8, 16, 24, rm=1)
    await run_one("macc", 0x2D, 2, 16, 0, vlen // 16, 1, 8, 16, 24)
    checked += 4
    if mul_bits == 512:
        # Place the only saturating product in the upper half. Disable it
        # with v0, the tail or vstart, then enable it. Check constant latency
        # across opposite operands, masks and all four rounding modes.
        for sew in (8, 16, 32, 64):
            count = vlen // sew
            pivot = count + count // 2
            minimum = 1 << (sew - 1)
            for f3 in (0, 4):
                for start, vl in (
                    (1, 2 * count - 1),
                    (pivot + 1, 2 * count),
                    (1, pivot),
                ):
                    schedules = set()
                    for rm in range(4):
                        for active in (False, True):
                            for r in (16, 17, 24, 25):
                                model.regs[r] = rng.getrandbits(vlen)
                            for i in range(2 * count):
                                if model.elem(16, i, sew) == minimum:
                                    model.set_elem(16, i, sew, 0)
                            model.set_elem(16, pivot, sew, minimum)
                            model.set_elem(24, pivot, sew, minimum)
                            model.regs[0] = ((1 << (2 * count)) - 1) ^ (
                                int(not active) << pivot
                            )
                            dut.i_xw_en.value = 1
                            for r in (0, 16, 17, 24, 25):
                                dut.i_xw_addr.value = r
                                dut.i_xw_data.value = model.regs[r]
                                await FallingEdge(dut.i_clk)
                            dut.i_xw_en.value = 0
                            cycles, writes = await run_one(
                                "smul",
                                0x27,
                                f3,
                                sew,
                                1,
                                vl,
                                0,
                                8,
                                16,
                                24,
                                minimum,
                                rm,
                                start,
                            )
                            assert writes == 2 - start // count
                            schedules.add(cycles)
                            checked += 1
                    assert len(schedules) == 1, (f3, sew, start, vl, schedules)
    dut._log.info("mul_4x_edge_cases VLEN=%d: %d cases matched", vlen, checked)


@cocotb.test()
async def div_pool_4x(dut: Any) -> None:
    """Exercise 4-lane concurrent divide pool, hold-buffer stress, vd==v0, masks, vstart, and corners."""
    vlen = len(dut.i_xw_data)
    rng = random.Random(0xD174 + vlen)
    model = Model(vlen)
    full_be = (1 << (vlen // 8)) - 1
    dut.i_xw_be.value = full_be
    await reset_engine(dut, cycles=1)

    async def load_regs() -> None:
        dut.i_xw_en.value = 1
        for r, val in enumerate(model.regs):
            dut.i_xw_addr.value = r
            dut.i_xw_data.value = val
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

    async def run_div(
        name: str,
        f6: int,
        f3: int,
        sew: int,
        lm_code: int,
        vl: int,
        vm: int,
        vd: int,
        vs2: int,
        vs1: int,
        scalar: int = 0,
        start: int = 0,
        check_return_wave: bool = False,
    ) -> tuple[int, int]:
        lm = 2 ** (lm_code if lm_code < 4 else lm_code - 8)
        check_operands(name, f3, f6, None, vm, vd, vs1, vs2, sew, lm)
        await load_regs()
        exp_sat = execute(
            model, name, sew, lm, vl, vm, vd, vs1, vs2, scalar, f3 == 6, 0, start
        )
        assert not exp_sat
        dut.i_insn.value = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        dut.i_vsew.value = sew.bit_length() - 4
        dut.i_vlmul.value = lm_code
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_rs1.value = scalar
        dut.i_vxrm.value = 0
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        writes = 0
        launches: list[tuple[int, int]] = []
        returns: list[int] = []
        held: list[int] = []
        drained: set[int] = set()
        unit = dut.u_int_exec
        for cyc in range(60000):
            assert not dut.o_unsupported.value, (name, sew, lm)
            assert not dut.o_sat.value, (name, sew, lm)
            if dut.aux_we.value:
                writes += 1
            if dut.o_idle.value:
                break
            if check_return_wave:
                if int(unit.div_launch_valid_q.value):
                    launches.append((cyc, int(unit.div_launch_lane_q.value)))
                if returned := int(unit.div_lane_ovalid.value):
                    returns.append(returned)
                if waiting := int(unit.div_lane_done_q.value):
                    held.append(waiting.bit_count())
                    assert int(unit.div_wb_valid.value)
                    lane = int(unit.div_wb_lane.value)
                    elem = int(unit.div_wb_elem.value)
                    assert waiting & (1 << lane), (waiting, lane)
                    # Elements 0..3 issue in order. Tie each selected result
                    # back to the launch without fixing a drain priority.
                    assert lane not in drained and elem < len(launches), (lane, elem)
                    assert launches[elem][1] == lane, (launches, lane, elem)
                    drained.add(lane)
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(
                f"timeout in div_pool_4x: {name} sew={sew} lm={lm} vl={vl} start={start}"
            )
        for r in range(32):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            got = int(dut.o_xr_data.value)
            assert got == model.regs[r], (
                f"div_pool_4x {name} f3={f3} sew={sew} lm={lm} vl={vl} "
                f"start={start} vm={vm} vd=v{vd} v{r}: got={got:#x} exp={model.regs[r]:#x}"
            )
        if check_return_wave:
            assert sorted(lane for _, lane in launches) == list(range(4)), launches
            first = launches[0][0]
            assert [cycle for cycle, _ in launches] == list(range(first, first + 4))
            assert returns == [0b1111], returns
            assert held == [4, 3, 2, 1], held
            assert drained == set(range(4)), drained
        return cyc + 1, writes

    div_ops = (
        ("divu", 0x20, 2),
        ("div", 0x21, 2),
        ("remu", 0x22, 2),
        ("rem", 0x23, 2),
        ("divu", 0x20, 6),
        ("div", 0x21, 6),
        ("remu", 0x22, 6),
        ("rem", 0x23, 6),
    )
    checked = 0

    # 1. All 4 SEWs with corner operands (div-by-zero, signed overflow -2^(SEW-1)/-1,
    #    powers of two, equal, smaller, and ordinary divisors).
    for sew in (8, 16, 32, 64):
        epr = vlen // sew
        sign = 1 << (sew - 1)
        all1 = (1 << sew) - 1
        corners_a = [0, 1, sign, all1, sign - 1, 0x55 & all1, 17 & all1, sign | 1]
        corners_b = [0, all1, 1, 2, sign, 3 & all1, all1 - 1, 0]
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        for i in range(epr):
            model.set_elem(8, i, sew, corners_a[i % len(corners_a)])
            model.set_elem(16, i, sew, corners_b[i % len(corners_b)])
        for name, f6, f3 in div_ops:
            scalar = all1 if name in ("div", "rem") else 0
            cyc, w = await run_div(name, f6, f3, sew, 0, epr, 1, 24, 8, 16, scalar)
            assert w == 1, (name, sew, w)
            if epr >= 4 and f3 == 2 and name == "div":
                # Bound service for the corner vector separately from lane overlap.
                assert cyc < 30 * epr, (
                    f"corner divide too slow at sew={sew} epr={epr}, got {cyc} cyc"
                )
            checked += 1

    # 2. Mixed dividend lengths also exercise writeback across two registers.
    for sew in (8, 32):
        epr = vlen // sew
        vl = 2 * epr
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        for i in range(vl):
            model.set_elem(8, i, sew, (i * 13 + 7) & ((1 << sew) - 1))
            model.set_elem(16, i, sew, 3)
        cyc, w = await run_div("div", 0x21, 2, sew, 1, vl, 1, 24, 8, 16)
        assert w == 2, (sew, w)
        assert cyc < 25 * vl, (
            f"mixed-latency divide too slow: sew={sew} vl={vl} cyc={cyc}"
        )
        checked += 1

    # 3. vd == v0 across m4 and m8 (masked vm=0): overwriting v0 in group 0 MUST NOT
    #    corrupt mask bits used by groups 1..3 (m4) and 1..7 (m8).
    for lm_code, lm in ((2, 4), (3, 8)):
        sew = 32
        epr = vlen // sew
        vl = epr * lm
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        # Non-trivial mask across all groups; group 0 will overwrite v0 with ~old_v0 bits.
        mask_pattern = 0
        for i in range(vl):
            if (i % 3) != 1:
                mask_pattern |= 1 << i
        model.regs[0] = mask_pattern
        # Place zeros in vs2[0] and vs1[0] so vdivu writes 0xffff_ffff into v0's active lanes,
        # flipping masked-off bits if mask0_q were mistakenly re-latched on later groups.
        for i in range(vl):
            model.set_elem(8, i, sew, 0 if i < epr else (0x10000001 + i * 97))
            model.set_elem(16, i, sew, 0 if i < epr else ((i % 7) + 1))
        cyc, w = await run_div("divu", 0x20, 2, sew, lm_code, vl, 0, 0, 8, 16)
        assert w == lm, (lm, w)
        checked += 1

    # 4. All-masked registers (0-cycle skip, 0 writes) + sparse mask speedup.
    epr32 = vlen // 32
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    model.regs[0] = 0
    cyc_all0, w_all0 = await run_div("divu", 0x20, 2, 32, 2, 4 * epr32, 0, 24, 8, 16)
    assert w_all0 == 0, f"all-masked m4 must emit 0 writes, got {w_all0}"
    assert cyc_all0 <= 24, f"all-masked m4 must skip in 0 div cycles, got {cyc_all0}"
    checked += 1

    # Middle registers all-masked (only reg 0 elem 1 and reg 3 last elem active).
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    model.regs[0] = (1 << 1) | (1 << (4 * epr32 - 1))
    cyc_sparse, w_sparse = await run_div("rem", 0x23, 2, 32, 2, 4 * epr32, 0, 24, 8, 16)
    assert w_sparse == 2, f"sparse m4 expected 2 reg writes, got {w_sparse}"
    assert cyc_sparse < 200, f"sparse 2-elem m4 expected fast skip, got {cyc_sparse}"
    checked += 1

    # 5. vstart > 0 (mid-reg, later group first_g > 0, last elem, empty vstart >= vl)
    #    plus fractional LMUL and source/destination register aliasing (vd == vs2 == vs1).
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    for start, vl, exp_w in (
        (1, epr32 - 1, 1),
        (2 * epr32 + 1, 4 * epr32 - 1, 2),
        (4 * epr32 - 1, 4 * epr32, 1),
        (4 * epr32, 4 * epr32, 0),
        (3, 2, 0),
    ):
        cyc, w = await run_div("div", 0x21, 2, 32, 2, vl, 1, 24, 8, 16, start=start)
        assert w == exp_w, (start, vl, w, exp_w)
        if start >= vl:
            assert cyc <= 4, f"empty divide body expected immediate exit, got {cyc}"
        checked += 1

    # Source/dest aliasing: vd == vs2, vd == vs1, vd == vs2 == vs1, plus fractional LMUL.
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    await run_div("div", 0x21, 2, 16, 1, 2 * (vlen // 16), 1, 8, 8, 16)
    await run_div("remu", 0x22, 2, 16, 1, 2 * (vlen // 16), 1, 16, 8, 16)
    await run_div("divu", 0x20, 2, 64, 0, vlen // 64, 1, 8, 8, 8)
    await run_div(
        "rem", 0x23, 6, 8, 5, max(1, (vlen // 8) // 8), 1, 24, 8, 16, scalar=7
    )
    checked += 4

    # 6. Exercise both divisor sources when e64/m1 only holds two elements.
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    model.set_elem(8, 0, 64, 1 << 63)
    model.set_elem(16, 0, 64, (1 << 64) - 1)
    for name, f6 in (("div", 0x21), ("rem", 0x23)):
        for f3 in (2, 6):
            _, writes = await run_div(
                name, f6, f3, 64, 0, 1, 1, 24, 8, 16, (1 << 64) - 1
            )
            assert writes == 1, (name, f3, writes)
            checked += 1

    # 7. Four consecutive launches whose radix-4 step counts are 4, 3, 2, 1.
    #    They return together and occupy every result hold buffer.
    for sew in (8, 32):
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        for i, dividend in enumerate((128, 32, 8, 4)):
            model.set_elem(8, i, sew, dividend)
            model.set_elem(16, i, sew, 3)
        _, w = await run_div(
            "divu", 0x20, 2, sew, 0, 4, 1, 24, 8, 16, check_return_wave=True
        )
        assert w == 1, (sew, w)
        checked += 1

    dut._log.info("div_pool_4x VLEN=%d: %d directed cases matched", vlen, checked)


@cocotb.test()
async def fixed_beat_stream(dut: Any) -> None:
    """Check per-beat saturation, restart, overlap and consecutive issuances."""
    await start_integer(dut)
    vlen = len(dut.i_xw_data)
    rng = random.Random(7205 + vlen)
    model = Model(vlen)
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]

    async def load() -> None:
        dut.i_xw_en.value = 1
        for r, value in enumerate(model.regs):
            dut.i_xw_addr.value = r
            dut.i_xw_data.value = value
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

    async def issue(
        name: str,
        sew: int,
        code: int,
        start: int,
        vl: int,
        vm: int,
        rm: int,
        vd: int = 16,
    ) -> None:
        ctx = name, sew, code, start, vl, vm, rm, vd
        lm = 2 ** (code if code < 4 else code - 8)
        f6, f3 = next((f, t) for n, f, t, _ in SPECS if n == name and t in (0, 2))
        lanes = int(dut.u_int_exec.MUL_LANES.value)
        product = name == "smul" and lanes == 8
        per = 64 * lanes // sew
        expected = []
        for first in range(0, vl, per):
            lo, hi = max(start, first), min(first + per, vl)
            size = sew // 8
            be = sum(
                ((1 << size) - 1) << ((i * size) % (vlen // 8))
                for i in range(lo, hi)
                if vm or (model.regs[0] >> i) & 1
            )
            if be or (product and lo < hi):
                pulse = execute(
                    model, name, sew, lm, hi, vm, vd, 24, 8, 0, False, rm, lo
                )
                expected.append((vd + first * sew // vlen, be, pulse))
        assert dut.o_idle.value, ctx
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | 8 << 20 | 24 << 15 | f3 << 12 | vd << 7 | 0x57
        )
        dut.i_vsew.value = sew.bit_length() - 4
        dut.i_vlmul.value = code
        dut.i_vstart.value = start
        dut.i_vl.value = vl
        dut.i_vxrm.value = rm
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        seen = []
        for cycle in range(40):
            assert not dut.o_unsupported.value, ctx
            if dut.aux_we.value:
                seen.append(
                    (
                        int(dut.aux_waddr.value),
                        int(dut.aux_wbe.value),
                        bool(dut.o_sat.value),
                    )
                )
            else:
                assert not dut.o_sat.value, ctx
            if dut.o_idle.value:
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(ctx)
        assert seen == expected, (ctx, seen, expected)
        assert cycle <= (vl + per - 1) // per + (12 if name == "smul" else 8), ctx

    async def readback() -> None:
        for r in range(8, 24):
            dut.i_xr_addr.value = r
            await FallingEdge(dut.i_clk)
            assert int(dut.o_xr_data.value) == model.regs[r], r

    await load()
    for sew in (8, 16, 32, 64):
        for rm in range(4):
            for name in (
                "aadd",
                "smul",
                "aaddu",
                "asub",
                "asubu",
                "ssra",
                "ssrl",
                "nclip",
                "nclipu",
            ):
                narrow = name.startswith("nclip")
                if narrow and sew == 64:
                    continue
                code = (2 if narrow else 3) if rm != 3 or sew == 64 else 7
                vl = (vlen * (1 << code) if code < 4 else vlen // 2) // sew
                start = min(vl - 1, vlen // sew + 1) if rm == 1 else 0
                await issue(name, sew, code, start, vl, rm % 2, rm, 8 if narrow else 16)
                await readback()

    # Only element 1 is enabled. The other overflowing products are
    # prestart, masked, or tail. Follow a short shift directly with vsmul.
    for i in range(vlen // 8):
        model.set_elem(8, i, 8, 128)
        model.set_elem(24, i, 8, 128)
    model.set_elem(8, 1, 8, 1)
    model.regs[0] = 0b1011
    await load()
    await issue("ssrl", 8, 0, 0, 3, 1, 2)
    await issue("smul", 8, 0, 1, 3, 0, 0)
    await issue("smul", 8, 0, 0, 0, 1, 0)
    await issue("smul", 8, 0, 0, 3, 1, 0)
    await readback()


def smul_saturating(unit: Any) -> bool:
    """Recognize an enabled saturating product just before its write edge."""
    if int(unit.MUL_LANES.value) == 8:
        # The multiply pipeline gates overflow with validity and byte enables.
        return bool(unit.gm_sat.value)
    return bool(unit.fx_valid_q.value) and bool(
        int(unit.fx_sat.value) & int(unit.fx_be_q.value)
    )


@cocotb.test()
async def reset_before_arithmetic_write(dut: Any) -> None:
    """Cancel held divides or a saturating product and reuse the destination."""
    await start_integer(dut)
    vlen = len(dut.i_xw_data)
    row = vlen // 8
    rng = random.Random(0xD17E + vlen)
    unit = dut.u_int_exec
    model = Model(vlen)

    async def issue(
        f6: int, f3: int, vs2: int, vs1: int, vl: int, start: int = 0, rm: int = 0
    ) -> None:
        assert dut.o_idle.value
        dut.i_insn.value = (
            f6 << 26
            | int(start == 0) << 25
            | vs2 << 20
            | vs1 << 15
            | f3 << 12
            | 24 << 7
            | 0x57
        )
        dut.i_vsew.value = 0
        dut.i_vlmul.value = 1
        dut.i_vl.value = vl
        dut.i_vstart.value = start
        dut.i_rs1.value = 0
        dut.i_vxrm.value = rm
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        assert not dut.o_idle.value

    for rm in range(4):
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        # Four launches, longest first, with a single coincident return.
        for i, dividend in enumerate((128, 32, 8, 4)):
            model.set_elem(8, i, 8, dividend)
            model.set_elem(16, i, 8, 3)
        # Only one lane in each register survives the restart and mask.
        # -257 / 2 rounds back to -128 for RNU/RNE, but needs saturation
        # for RDN/ROD. The other active lane is exact under all modes.
        first, last = row - 1, 2 * row - 2
        model.regs[0] = 1 | (1 << first) | (3 << last)
        for i in range(2 * row):
            model.set_elem(4, i, 16, 0x7FFF)
            model.set_elem(12, i, 8, 0x80)
        model.set_elem(4, first, 16, 10)
        model.set_elem(4, last, 16, (-257) & 0xFFFF)
        dut.i_xw_en.value = 1
        for r, value in enumerate(model.regs):
            dut.i_xw_addr.value = r
            dut.i_xw_data.value = value
            await FallingEdge(dut.i_clk)
        dut.i_xw_en.value = 0

        for product in (False, True):
            if product:
                await issue(0x27, 0, 12, 12, 2 * row)
            else:
                await issue(0x20, 2, 8, 16, 4)
            for _ in range(40):
                assert not dut.aux_we.value and not dut.o_sat.value
                if product:
                    # Reset on the last edge before the saturating write.
                    if smul_saturating(unit):
                        break
                elif int(unit.div_lane_done_q.value).bit_count() == 4 - rm:
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError((product, rm))
            dut.i_rst.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_rst.value = 0
            assert not dut.aux_we.value and not dut.o_sat.value
            assert not unit.div_lane_done_q.value

        # Issue vnclip.wi on the first free edge. Check the pulse on the
        # precise write that saturated, then consume the result in place.
        for name, f6, f3, vs2, vs1 in (
            ("nclip", 0x2F, 3, 4, 1),
            ("smul", 0x27, 0, 24, 24),
        ):
            await issue(f6, f3, vs2, vs1, last + 1, first, rm)
            sat = execute(
                model, name, 8, 2, last + 1, 0, 24, vs1, vs2, 1, f3 == 3, rm, first
            )
            assert sat == (name == "smul" or rm >= 2)
            writes = []
            for _ in range(40):
                assert not dut.o_unsupported.value
                if dut.aux_we.value:
                    addr = int(dut.aux_waddr.value)
                    be = int(dut.aux_wbe.value)
                    writes.append((addr, be, bool(dut.o_sat.value)))
                    shift = 8 * (be.bit_length() - 1)
                    got = int(dut.aux_wdata.value) >> shift & 255
                    assert got == model.regs[addr] >> shift & 255, (name, rm, addr)
                else:
                    assert not dut.o_sat.value
                if dut.o_idle.value:
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError((name, rm))
            assert writes == [(24, 1 << first, False), (25, 1 << (last - row), sat)]
        for reg in (24, 25):
            dut.i_xr_addr.value = reg
            await FallingEdge(dut.i_clk)
            assert int(dut.o_xr_data.value) == model.regs[reg], (reg, rm)
