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

"""Operands with one answer for the unordered sums of the generated tests.

vfredusum.vs and vfwredusum.vs may add the seed and the active elements along
any binary tree, rounding at every node. Each node may round in a format with
range and precision at least as great as the destination format. Spike adds in
element order and FROST adds in a tree. rewrite() gives each case with vl > 0
operands for which every tree gives the same result and flags. Inactive and tail
operand slots in those cases hold signaling NaNs. Every case checks fflags.
"""

import random
import re
from pathlib import Path

# The generated instruction forms whose operands rewrite() replaces.
FORMS = ("vfredusum_vs", "vfwredusum_vs")

# Exponent and fraction bits of each element width.
FORMATS = {16: (5, 10), 32: (8, 23), 64: (11, 52)}

# What the operands of one case exercise; cases take them in turn.
KINDS = (
    "exact",  # every partial sum is exact
    "bits",  # distinct powers of two
    "cancel",  # large pairs that cancel
    "sticky",  # one tiny operand, visible in the directed rounding modes
    "tie",  # one operand of half an ulp, rounded to even or away
    "overflow",
    "infinity",
    "invalid",  # opposite infinities
    "quiet_nan",
    "signaling_nan",
    "zero",
    "subnormal",
)
# These place a value beside the seed, so they need an active element.
NEEDS_ELEMENT = ("sticky", "tie", "invalid", "quiet_nan", "signaling_nan")

RNE, RTZ, RDN, RUP, RMM = range(5)


def _bias(width: int) -> int:
    return (1 << (FORMATS[width][0] - 1)) - 1


def encode(k: int, e: int, width: int) -> int:
    """Return the bits of k * 2**e, which the format must hold exactly."""
    if not k:
        return 0
    fraction_bits = FORMATS[width][1]
    magnitude = abs(k)
    bias = _bias(width)
    top = e + magnitude.bit_length() - 1
    # The exponent of the leading one, held at the subnormal limit.
    exponent = max(top, 1 - bias)
    shift = e - (exponent - fraction_bits)
    if top > bias or (shift < 0 and magnitude % (1 << -shift)):
        raise ValueError(f"{k} * 2**{e} does not fit {width} bits")
    significand = magnitude << shift if shift >= 0 else magnitude >> -shift
    # A normal significand's leading one adds the last one to the exponent.
    bits = ((exponent + bias - 1) << fraction_bits) + significand
    return bits | (k < 0) << (width - 1)


def infinity(negative: int, width: int) -> int:
    """Return an infinity."""
    exponent_bits, fraction_bits = FORMATS[width]
    return negative << (width - 1) | ((1 << exponent_bits) - 1) << fraction_bits


def nan(rng: random.Random, width: int, *, signaling: bool) -> int:
    """Return a NaN with a random sign and payload."""
    quiet = 1 << (FORMATS[width][1] - 1)
    payload = rng.randrange(1, quiet) if signaling else quiet | rng.randrange(quiet)
    return infinity(rng.randrange(2), width) | payload


def operands(
    kind: str, rng: random.Random, sew: int, dw: int, count: int, rm: int
) -> tuple[int, list[int]]:
    """Return a seed of width dw and count elements of width sew.

    Every binary tree over them gives one result and one set of flags in
    rounding mode rm.
    """
    if not count and kind in NEEDS_ELEMENT:
        kind = "exact"
    widths = [dw] + [sew] * count  # position 0 is the seed
    precision = FORMATS[dw][1] + 1
    # count + 1 integers up to this limit keep every partial sum exact.
    limit = min((1 << (FORMATS[sew][1] + 1)) - 1, (1 << precision) // (count + 1), 4095)
    scale = rng.randint(-4, 4)

    def small(width: int, sign: int = 0, e: int = scale) -> int:
        return encode(rng.randint(1, limit) * (sign or rng.choice((-1, 1))), e, width)

    values = [small(width) for width in widths]
    places = range(count + 1)
    sign = rng.choice((-1, 1))
    subnormal_exponent = 1 - _bias(sew) - FORMATS[sew][1]
    if kind == "bits":
        # Below this power, count + 1 of them still sum exactly.
        top = min(FORMATS[sew][1], precision - (count + 1).bit_length() - 1)
        if top > 0:
            values = [
                encode(rng.choice((-1, 1)) << (i % (top + 1)), scale, width)
                for i, width in enumerate(widths)
            ]
    elif kind == "cancel":
        order = rng.sample(places, count + 1)
        for a, b in zip(order[::2], order[1::2], strict=False):
            k = rng.randint((limit + 1) // 2, limit)
            values[a] = encode(k, scale, widths[a])
            values[b] = encode(-k, scale, widths[b])
    elif kind == "sticky":
        # The main terms have one sign and sum exactly. The tiny term is below
        # half a destination ulp of any such sum. Directed rounding preserves
        # its one-step effect as the sum grows.
        u = max(0, subnormal_exponent + precision + 3) + rng.randint(0, 3)
        largest = ((2 << FORMATS[sew][1]) - 1) << (_bias(sew) - FORMATS[sew][1])
        cap = min(limit, largest >> u)
        values = [encode(rng.randint(1, cap) * sign, u, width) for width in widths]
        tiny = {RTZ: -sign, RDN: -1, RUP: 1}.get(rm) or rng.choice((-1, 1))
        if rm == RMM:
            # Opposite signs make RMM resolve a halfway round toward the
            # unperturbed sum even at higher intermediate precision.
            tiny = -sign
        place = rng.choice(places)
        values[place] = encode(tiny, u - precision - 3, widths[place])
    elif kind == "tie":
        # The seed or one element is odd or even in its last place, another is
        # half that place, and the rest are zeros: one tie in every tree.
        u = rng.randint(0, 3)
        large = sign * ((1 << (precision - 1)) + rng.choice((1, 2)))
        values = [rng.randrange(2) << (width - 1) for width in widths]
        place = rng.randrange(1, count + 1)
        values[0] = encode(large, u, dw)
        values[place] = encode(rng.choice((-1, 1)), u - 1, sew)
        if sew == dw and rng.randrange(2):
            values[0], values[place] = values[place], values[0]
    elif kind == "overflow":
        if sew == dw:
            # Two operands of the largest power of two overflow in any tree.
            values = [small(width, sign, -4) for width in widths]
            values[0] = encode(sign, _bias(dw), dw)
            if count:
                values[rng.randrange(1, count + 1)] = values[0]
        else:
            if rm in (RNE, RMM):
                # One power-of-two perturbation avoids repeated nearest rounds
                # near the largest finite value when intermediate precision varies.
                values = [0] * (count + 1)
                if count:
                    tiny = -sign if rm == RMM else sign
                    values[rng.randrange(1, count + 1)] = encode(tiny, scale, sew)
            else:
                values = [small(width, sign) for width in widths]
            values[0] = infinity(int(sign < 0), dw) - 1
    elif kind == "infinity":
        negative = rng.randrange(2)
        for place in rng.sample(places, rng.randint(1, min(2, count + 1))):
            values[place] = infinity(negative, widths[place])
    elif kind == "invalid":
        for negative, place in enumerate(rng.sample(places, 2)):
            values[place] = infinity(negative, widths[place])
    elif kind == "quiet_nan":
        # With one infinity at most, no tree can add two opposite ones.
        place, other = rng.sample(places, 2)
        values[place] = nan(rng, widths[place], signaling=False)
        if rng.randrange(2):
            values[other] = infinity(rng.randrange(2), widths[other])
    elif kind == "signaling_nan":
        place, other = rng.sample(places, 2)
        values[place] = nan(rng, widths[place], signaling=True)
        if rng.randrange(2):
            values[other] = infinity(rng.randrange(2), widths[other])
    elif kind == "zero":
        zeros = rng.randrange(3)  # all +0, all -0 or mixed
        values = [
            (zeros if zeros < 2 else rng.randrange(2)) << (width - 1)
            for width in widths
        ]
    elif kind == "subnormal":
        values = [small(width, 0, subnormal_exponent) for width in widths]
    elif kind != "exact":
        raise ValueError(f"unknown operand kind {kind!r}")
    return values[0], values[1:]


_CASE = re.compile(
    r"^csrwi frm, (?P<rm>\d)[^\n]*\n"
    r"(?P<loads>(?:(?!^csrwi frm).)*?)"
    r"^# -------------- TEST BEGIN --------------\n"
    r"li t0, (?P<avl>\d+)\n"
    r"vsetvli t1, t0, e(?P<sew>\d+),(?P<lmul>mf?\d+),tu,mu\n"
    r"(?P<sum>vf(?P<wide>w?)redusum\.vs v\d+, v(?P<vs2>\d+), v(?P<vs1>\d+)"
    r"(?P<masked>, v0\.t)?\n)"
    r".*?^\.word 0x[0-9a-f]+\n",
    re.M | re.S,
)
_LOAD = re.compile(
    r"li a5, (\d+)\nadd a0, a0, a5\n\n# Load data into v(\d+) register group\.\n"
    r"vsetvli t1, x0, e\d+,m(\d+),tu,mu\n"
)


def _flag_check(register: int) -> str:
    """Record fflags as element 0 of a register that Spike's records cover."""
    return (
        "\n# fflags of the sum, in a register so that its value is checked.\n"
        "frflags t0\n"
        "vsetvli t1, x0, e64,m1,tu,mu\n"
        f"vmv.v.i v{register}, 0\n"
        f"vmv.s.x v{register}, t0\n"
        "la a0, resultdata\n"
        f"vse64.v v{register}, (a0)\n"
        # rs1 = the register, rs2 = (register count << 1) | check_vxsat.
        f".word {1 << 21 | register << 15 | 0x0B:#x}\n"
    )


def rewrite(source: Path, vlen: int, name: str) -> None:
    """Give one stage-1 sum test its operands and flag checks, in place."""
    text, label, tail = source.read_text().partition("\ntestdata:\n")
    body, end, trailer = tail.partition("RVTEST_DATA_END")
    quads = re.findall(r"^\s*\.quad 0x([0-9a-f]+)$", body, re.M)
    if not label or not end or 2 * len(quads) != len(body.split()):
        raise ValueError(f"{source}: unexpected test data layout")
    data = bytearray(b"".join(int(q, 16).to_bytes(8, "little") for q in quads))

    def put(offset: int, width: int, value: int) -> None:
        data[offset : offset + width // 8] = value.to_bytes(width // 8, "little")

    split = int(name.rsplit("-", 1)[1])
    pieces, done = [], 0
    matches = list(_CASE.finditer(text))
    for index, case in enumerate(matches):
        sew = int(case["sew"])
        dw = 2 * sew if case["wide"] else sew
        lmul = case["lmul"]
        if lmul.startswith("mf"):
            vlmax = vlen // (sew * int(lmul[2:]))
        else:
            vlmax = vlen * int(lmul[1:]) // sew
        vl = min(int(case["avl"]), vlmax)
        # Register -> (data offset, registers in the group).
        found = _LOAD.findall(case["loads"])
        loads = {
            int(register): (int(offset), int(group))
            for offset, register, group in found
        }
        vs2, vs1 = int(case["vs2"]), int(case["vs1"])
        used = [r for first, (_, n) in loads.items() for r in range(first, first + n)]
        if (
            not {0, vs2, vs1} <= loads.keys()
            or vs2 == vs1
            or (case["masked"] and 0 in (vs2, vs1))
            or len(loads) != len(found)
            or len(used) != len(set(used))
        ):
            raise ValueError(f"{source}: unexpected operand loads in case {index}")
        mask = int.from_bytes(data[loads[0][0] : loads[0][0] + vlen // 8], "little")
        rng = random.Random(f"{name} {index}")
        if vl:
            active = [i for i in range(vl) if not case["masked"] or mask >> i & 1]
            kind = KINDS[(split + index + index // len(KINDS)) % len(KINDS)]
            seed, elements = operands(kind, rng, sew, dw, len(active), int(case["rm"]))
        # At vl=0 neither input should be used. Keep both poisoned so a
        # mistaken read can show up in the result or exception flags.
        for register, width in ((vs2, sew), (vs1, dw)):
            offset, group = loads[register]
            for slot in range(group * vlen // width):
                put(
                    offset + slot * width // 8,
                    width,
                    nan(rng, width, signaling=True),
                )
        if vl:
            for i, value in zip(active, elements, strict=True):
                put(loads[vs2][0] + i * sew // 8, sew, value)
            put(loads[vs1][0], dw, seed)
        free = next(r for r in range(31, 0, -1) if r not in used)
        pieces += [
            text[done : case.start("sum")],
            "csrwi fflags, 0\n",
            text[case.start("sum") : case.end()],
            _flag_check(free),
        ]
        done = case.end()
    if not matches or len(matches) != len(
        re.findall(r"^\s*vfw?redusum\.vs\b", text, re.M)
    ):
        raise ValueError(f"{source}: unrecognized sum case")
    words = (int.from_bytes(data[i : i + 8], "little") for i in range(0, len(data), 8))
    source.write_text(
        "".join(pieces)
        + text[done:]
        + label
        + "".join(f"  .quad {word:#x}\n" for word in words)
        + "\n"
        + end
        + trailer
    )
