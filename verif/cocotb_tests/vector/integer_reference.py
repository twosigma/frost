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

"""Shared integer execution model and checks for the vector benches."""

from typing import Any

from .test_vec_engine import Model, check_reads, signed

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


def smul_saturating(unit: Any) -> bool:
    """Recognize an enabled saturating product just before its write edge."""
    if int(unit.MUL_LANES.value) == 8:
        # The multiply pipeline gates overflow with validity and byte enables.
        return bool(unit.gm_sat.value)
    return bool(unit.fx_valid_q.value) and bool(
        int(unit.fx_sat.value) & int(unit.fx_be_q.value)
    )
