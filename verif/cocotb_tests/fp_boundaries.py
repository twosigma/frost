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


"""Exact operand constructions shared by the scalar and vector FP benches.

The generators operate on encodings and integer significands. The benches
evaluate the resulting operations independently with Berkeley SoftFloat.
"""

import os
import random
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from itertools import product
from typing import Any


class Format:
    """Binary format constants and exact positive finite encodings."""

    def __init__(self, width: int) -> None:
        """Use n for the minimum normal encoding, in least subnormal units."""
        self.width = width
        self.frac = {16: 10, 32: 23, 64: 52}[width]
        self.n = 1 << self.frac
        self.sign = 1 << (width - 1)
        self.bias = (1 << (width - self.frac - 2)) - 1
        self.one = self.bias * self.n
        self.inf = self.sign - self.n
        self.maximum = self.inf - 1

    def nans(self) -> Iterator[int]:
        """Yield both signs of three signaling and two quiet payloads."""
        for sign, payload in product(
            (0, self.sign), (1, 2, self.n // 4, self.n // 2, self.n - 1)
        ):
            yield sign | self.inf | payload

    def value(self, bits: int) -> Fraction:
        """Decode a nonnegative finite value, allowing the next binade above max."""
        assert 0 <= bits <= self.inf
        exp, frac = divmod(bits, self.n)
        return (frac + (self.n if exp else 0)) * Fraction(2) ** (
            max(1, exp) - self.bias - self.frac
        )

    def encode(self, value: Fraction) -> int:
        """Encode an exactly representable magnitude without host FP rounding."""
        assert value >= 0 and value.denominator.bit_count() == 1
        if not value:
            return 0
        exponent = value.numerator.bit_length() - value.denominator.bit_length()
        exp = max(1, exponent + self.bias)
        spacing = Fraction(2) ** (exp - self.bias - self.frac)
        bits = (exp - 1) * self.n + int(value / spacing)
        assert bits < self.inf and self.value(bits) == value
        return bits


@dataclass(frozen=True)
class Case:
    """One raw request. Vector addition uses A and C, leaving B unused."""

    group: str
    op: str
    width: int
    rm: int
    a: int
    b: int = 0
    c: int = 0
    dest: int = 0
    signed: bool = False
    bad_box: int = 0

    @property
    def label(self) -> str:
        """Separate source and destination widths in the coverage log."""
        suffix = f"to{self.dest}" if self.dest else ""
        return f"{self.group}.{self.width}{suffix}"


def boundary_rng(dut: Any) -> random.Random:
    """Vary issue order without changing the required set or the existing fuzz."""
    seed = int(os.environ.get("FROST_FP_BOUNDARY_SEED", "0x5eed"), 0)
    dut._log.info("FP boundary seed %d (%#x)", seed, seed)
    return random.Random(seed)


class Coverage:
    """Require every case once at acceptance and again on successful comparison."""

    def __init__(self, dut: Any, cases: list[Case]) -> None:
        """Record the complete matrix before scheduling or backpressure."""
        self.dut = dut
        self.required = set(cases)
        assert len(self.required) == len(cases) > 0
        self.accepted: set[Case] = set()
        self.checked: set[Case] = set()

    def accept(self, case: Case) -> None:
        """Count only accepted requests."""
        assert case in self.required and case not in self.accepted, case
        self.accepted.add(case)

    def check(self, case: Case) -> None:
        """Count only a matching result and flags for a pending request."""
        assert case in self.accepted and case not in self.checked, case
        self.checked.add(case)

    def compare(
        self, case: Case, actual: tuple[int, int], expected: tuple[int, int]
    ) -> None:
        """Check both outputs and challenge the comparator on the first good return."""

        def verify(observed: tuple[int, int]) -> None:
            assert observed == expected, (
                f"{case}: got {observed[0]:#x}/{observed[1]:#04x}, "
                f"expected {expected[0]:#x}/{expected[1]:#04x}"
            )

        verify(actual)
        if not self.checked:
            result, flags = actual
            for corrupt in ((result ^ 1, flags), (result, flags ^ 1)):
                try:
                    verify(corrupt)
                except AssertionError:
                    continue
                raise AssertionError(f"accepted corrupt return {corrupt} for {case}")
            self.dut._log.info("Rejected corrupted result and NX on %s", case)
        self.check(case)

    def finish(self) -> None:
        """Check the full tuples, then summarize related bins together."""
        assert self.accepted == self.required, self.required - self.accepted
        assert self.checked == self.required, self.required - self.checked
        accepted = Counter(c.label for c in self.accepted)
        checked = Counter(c.label for c in self.checked)
        self.dut._log.info(
            "FP boundaries accepted=%d checked=%d (accepted/checked) %s",
            len(self.accepted),
            len(self.checked),
            " ".join(f"{k}={accepted[k]}/{checked[k]}" for k in sorted(accepted)),
        )


# Vector product and addend sign controls, respectively.
FUSED_SIGNS = {"macc": (0, 0), "msac": (0, 1), "nmsac": (1, 0), "nmacc": (1, 1)}


def fma_cases(width: int) -> Iterator[Case]:
    """Straddle ties near zero, min normal and overflow in all five modes."""
    fmt = Format(width)
    n, sign, one = fmt.n, fmt.sign, fmt.one
    for parity, delta in product((0, 1), (-1, 0, 1)):
        # Target (n - parity - 1/2) units. For opposing signs xy = n/2
        # at the tie, so (n+x)(1+y/n) = n+x+y+1/2. For like signs
        # uv = n and (n+u)(1-v/(2n)) = n+u-v/2-1/2. Compensate the
        # linear term in C on each flank, leaving +/- x/n or +/- u/n.
        x = 1 << ((fmt.frac - 1) // 2)
        y = n // (2 * x) + delta
        u = 1 << (fmt.frac // 2 - 2)
        v = n // u - 2 * delta
        half_spacing = (2 * fmt.bias - fmt.frac - 1) * n
        for group, a, b, c, lower in (
            ("tiny-sub", n + x, one + y, -(x + y + 1 + parity), n - 1 - parity),
            ("tiny-add", n + u, one - v, v // 2 - u - parity, n - 1 - parity),
            ("zero", 1, one - n + delta, parity, parity),
            (
                "overflow",
                fmt.maximum - parity,
                one,
                half_spacing + delta,
                fmt.maximum - parity,
            ),
        ):
            # Check the bin on the decoded operands before sign mirroring.
            if group.startswith("tiny"):
                assert 0 < abs(c) < n
            total = fmt.value(a) * fmt.value(b) + (-1 if c < 0 else 1) * fmt.value(
                abs(c)
            )
            lo, hi = fmt.value(lower), fmt.value(lower + 1)
            mid = (lo + hi) / 2
            assert lo < total < hi and (total > mid) - (total < mid) == delta
            addend = abs(c) | (sign if c < 0 else 0)
            # Re-encode the cancellation family through all fused forms.
            forms = tuple(FUSED_SIGNS) if group == "tiny-sub" else ("macc",)
            for op in forms:
                np, na = FUSED_SIGNS[op]
                for rm, s in product(range(5), (0, sign)):
                    yield Case(
                        group,
                        op,
                        width,
                        rm,
                        a ^ s ^ (np * sign),
                        b,
                        addend ^ s ^ (na * sign),
                    )

    for rm, s in product(range(5), (0, sign)):
        for subnormal in (1, n - 1):
            yield Case(
                "cancel", "macc", width, rm, s | subnormal, one, (s ^ sign) | subnormal
            )
        yield Case("exact-tiny", "macc", width, rm, s | n, one, (s ^ sign) | 1)
        # A power-of-two addend dominates the product at the upper clamp.
        for b, c in ((2 * n - 1, n), (one + n - 1, one)):
            yield Case(
                "upper-clamp", "macc", width, rm, s | (2 * n - 1), b, (s ^ sign) | c
            )
        # At 1/4 and 3/8 below min normal the same RNE result has
        # different UF bits under tininess detection after rounding.
        for b in (one - 2 * n, one - 2 * n + n // 2, one - n):
            yield Case("tininess", "macc", width, rm, s | 1, b, (s ^ sign) | n)


def nan_cases(width: int) -> Iterator[Case]:
    """Distinguish active and ignored NaNs and independent invalid products."""
    fmt = Format(width)
    n, one, inf = fmt.n, fmt.one, fmt.inf
    for nan in fmt.nans():
        other = inf | (n // 4 if nan & (n // 2) else n // 2)
        for a, b, c in (
            (nan, one, one),
            (one, nan, one),
            (one, one, nan),
            (nan, other, one),
        ):
            yield Case("nan-active", "macc", width, 0, a, b, c)
        yield Case("invalid-product", "macc", width, 0, 0, inf, nan)
        yield Case("nan-product", "macc", width, 0, nan, inf, fmt.sign | inf)
        for op, b, c in (("mul", one, nan), ("add", nan, one)):
            yield Case("nan-ignored", op, width, 0, one, b, c)
            yield Case("nan-mixed", op, width, 0, other, b, c)


def arithmetic_cases(width: int) -> list[Case]:
    """Require the sign, parity, flank, mode and payload products in each format."""
    cases = [*fma_cases(width), *nan_cases(width)]
    assert Counter(c.group for c in cases) == {
        "tiny-sub": 240,
        "cancel": 20,
        "tiny-add": 60,
        "zero": 60,
        "overflow": 60,
        "exact-tiny": 10,
        "upper-clamp": 20,
        "tininess": 30,
        "nan-active": 40,
        "invalid-product": 10,
        "nan-product": 10,
        "nan-ignored": 20,
        "nan-mixed": 20,
    }
    return cases


def bad_box_cases(width: int) -> list[Case]:
    """Give narrow operands a malformed box in each position.

    They read as quiet NaNs before invalid classification. A bad zero
    multiplier suppresses 0*inf. A bad C does not.
    """
    fmt = Format(width)
    cases = []
    for nan in fmt.nans():
        for op, bad in (("macc", 1), ("macc", 2), ("macc", 3), ("mul", 3)):
            operands = [fmt.one] * 3
            operands[bad - 1] = nan
            a, b, c = operands
            cases.append(Case("bad-nan", op, width, 0, a, b, c, bad_box=bad))
    for c, bad in ((fmt.sign | fmt.inf, 2), (0, 3)):
        cases.append(Case("bad-zero", "macc", width, 0, fmt.inf, 0, c, bad_box=bad))
    return cases


def scalar_arithmetic(width: int) -> list[Case]:
    """Exercise both sides of the scalar alignment and cancellation limits.

    Half-precision exponents are too narrow to reach those limits, so its
    cases are the common ones and the malformed boxes.
    """
    fmt = Format(width)
    n, one = fmt.n, fmt.one
    cases = arithmetic_cases(width)
    if width == 16:
        cases.extend(bad_box_cases(width))
        assert len(cases) == 642
        return cases
    for rm in range(5):
        # Gap = e + 182 with C at exponent -126. A*B is halfway
        # above an odd encoding. Either sign of nonzero C breaks the tie.
        for gap in (162, 163, 164, 191, 192, 193, 214, 215, 216, 255, 256):
            a = one + (gap - 182) * n + n // 2
            c = one - 126 * n + 1
            for addend in (0, c, fmt.sign | c):
                cases.append(Case("fold", "macc", width, rm, a, one + 1, addend))
        for e in (-57, -56, -55):
            b = one + e * n
            cases.extend(
                (
                    Case("clamp", "nmsac", width, rm, n, b, n),
                    Case("clamp", "macc", width, rm, n, b, n - 1),
                    Case("clamp", "mul", width, rm, n, b),
                )
            )
        # Leading-zero limits 216 and 217, with exact cancellation
        # and with the next representable subtrahend.
        for a, step in product((160 * n, 161 * n), (0, 1)):
            cases.append(Case("barrier", "msac", width, rm, a, one, a + step))
    assert len(cases) == 600 + 5 * (11 * 3 + 3 * 3 + 2 * 2)
    if width == 32:
        cases.extend(bad_box_cases(width))
        assert len(cases) == 872
    return cases


def scalar_request(case: Case) -> tuple[str, int, int, int, int]:
    """Map vector operand order to scalar ports and NaN-box narrow sources."""
    suffix = {16: "H", 32: "S", 64: "D"}
    if case.op == "i2f":
        integer = {32: "W", 64: "L"}[case.width] + ("" if case.signed else "U")
        return f"FCVT_{suffix[case.dest]}_{integer}", case.rm, case.a, 0, 0
    if case.op == "f2i":
        integer = {32: "W", 64: "L"}[case.dest] + ("" if case.signed else "U")
        op = f"FCVT_{integer}"
    elif case.op == "f2f":
        op = f"FCVT_{suffix[case.dest]}"
    else:
        op = {
            "macc": "FMADD",
            "msac": "FMSUB",
            "nmsac": "FNMSUB",
            "nmacc": "FNMADD",
            "mul": "FMUL",
            "add": "FADD",
            "div": "FDIV",
            "sqrt": "FSQRT",
        }[case.op]
    a, b, c = case.a, case.b, case.c
    if case.op == "add":
        b, c = c, b
    if case.width < 64:
        upper = (1 << 64) - (1 << case.width)
        a, b, c = (
            x | (upper if case.bad_box != pos else upper ^ (1 << 63))
            for pos, x in enumerate((a, b, c), 1)
        )
    return f"{op}_{suffix[case.width]}", case.rm, a, b, c


def fp_conversions(sw: int, dw: int, *, odd: bool) -> Iterator[Case]:
    """Choose targets before constructing exact midpoints and source neighbors."""
    src, dst = Format(sw), Format(dw)
    narrow = sw > dw
    small = dst if narrow else src
    n, one, maximum = small.n, small.one, small.maximum
    # Include exact endpoints, independently of the inexact rounding cuts.
    anchors = (0, 1, n - 1, n, maximum)
    modes = range(6 if odd and narrow else 5)
    for s, rm in product((0, src.sign), modes):
        for bits in anchors:
            raw = src.encode(small.value(bits))
            yield Case("endpoint", "f2f", sw, rm, s | raw, dest=dw)
        if not narrow:
            continue
        for lower in (
            0,
            1,
            n - 2,
            n - 1,
            n,
            one,
            one + 1,
            one + n - 1,
            maximum - 1,
            maximum,
        ):
            mid = src.encode((dst.value(lower) + dst.value(lower + 1)) / 2)
            for step in (-1, 0, 1):
                yield Case("midpoint", "f2f", sw, rm, s | (mid + step), dest=dw)
        quarter = src.encode(dst.value(n) - dst.value(1) / 4)
        yield Case("quarter", "f2f", sw, rm, s | quarter, dest=dw)


def integer_conversions(fw: int, iw: int) -> Iterator[Case]:
    """Sweep both directions of each supported signed/unsigned integer cast."""
    fmt = Format(fw)
    precision = fmt.frac + 1
    for signed in (False, True):
        limit = 1 << (iw - int(signed))
        lo, hi = (-limit if signed else 0), limit - 1
        ints = {lo, lo + 1, 0, 1, hi - 1, hi}
        # First lost bit, odd retained bit, carry to the next binade and
        # the binary16 overflow midpoint when in range of the integer source.
        for power in (1 << precision, 1 << (precision + 1), limit):
            for offset in (-3, -2, -1, 0, 1, 2, 3):
                ints.update((power + offset, -power - offset))
        if fw == 16:
            for value in (65504, 65519, 65520, 65521, 65536):
                ints.update((value, -value))
        for value, rm in product(sorted(ints), range(5)):
            if lo <= value <= hi:
                yield Case(
                    "integer", "i2f", iw, rm, value % (1 << iw), dest=fw, signed=signed
                )

        # Exact clipping thresholds can lie between source encodings. In
        # that case take adjacent FP encodings around the power-of-two cut.
        sources = {0, fmt.sign, fmt.maximum, fmt.sign | fmt.maximum}
        for s in (0, fmt.sign):
            for midpoint in (Fraction(1, 2), Fraction(3, 2), Fraction(5, 2)):
                bits = fmt.encode(midpoint)
                sources.update(s | (bits + d) for d in (-1, 0, 1))
        for endpoint in (lo, hi, limit):
            for half_steps in (-2, -1, 0, 1, 2):
                value = endpoint * 2 + half_steps
                mag = abs(value)
                # A half-integer with more than p significant bits is
                # unreachable, as is a finite magnitude above max.
                if not mag or mag > 2 * fmt.value(fmt.maximum):
                    continue
                if (mag // (mag & -mag)).bit_length() > precision:
                    continue
                bits = fmt.encode(Fraction(mag, 2))
                s = fmt.sign if value < 0 else 0
                sources.update(s | (bits + d) for d in (-1, 0, 1))
        for raw, rm in product(sorted(sources), range(5)):
            yield Case("clip", "f2i", fw, rm, raw, dest=iw, signed=signed)


def conversion_cases(*, vector: bool) -> list[Case]:
    """Use adjacent widths on the lane and all scalar conversions on the engine."""
    pairs = [(16, 32), (32, 16), (32, 64), (64, 32)]
    if not vector:
        pairs.extend(((16, 64), (64, 16)))
    cases = []
    for sw, dw in pairs:
        cast = list(fp_conversions(sw, dw, odd=vector))
        assert len(cast) == (50 if sw < dw else 36 * (12 if vector else 10))
        cases.extend(cast)
        if not vector and sw < 64:
            for nan in Format(sw).nans():
                cases.append(Case("bad-cast", "f2f", sw, 0, nan, dest=dw, bad_box=1))
    for fw, iw in product((16, 32, 64), (8, 16, 32, 64)):
        if vector:
            if max(fw, iw) > 2 * min(fw, iw):
                continue
        elif iw < 32:
            continue
        both = list(integer_conversions(fw, iw))
        assert {(c.op, c.signed, c.rm) for c in both} == set(
            product(("i2f", "f2i"), (False, True), range(5))
        )
        cases.extend(both)
    assert Counter(c.op for c in cases) == (
        {"f2i": 3010, "i2f": 1705, "f2f": 964}
        if vector
        else {"f2i": 1920, "i2f": 1620, "f2f": 1270}
    )
    return cases


def residual_cases(width: int) -> list[Case]:
    """Exercise exact ratios, tiny ties and adjacent inputs around squared ties."""
    fmt = Format(width)
    n, one, sign, maximum = fmt.n, fmt.one, fmt.sign, fmt.maximum
    half, two = one - n, one + n
    cases = []
    for rm in range(5):
        # The two exact quotients are 2 and 1.5. Perturb only the dividend.
        for a, b in ((two + n // 2, one + n // 2), (two + 7 * n // 8, two + n // 4)):
            for step in (-1, 0, 1):
                cases.append(Case("ratio", "div", width, rm, a + step, b))
        for s in (0, sign):
            for a in (1, 3, 2 * n - 1):
                cases.append(Case("tiny-ratio", "div", width, rm, s | a, two))
            for a, b in ((1, maximum), (maximum, half), (maximum, 1)):
                cases.append(Case("extreme-ratio", "div", width, rm, s | a, b))
        for a in (sign, sign | 1, 1):
            cases.append(Case("sqrt-zero", "sqrt", width, rm, a))
        for root in (one, one + n // 2, two):
            square = fmt.encode(fmt.value(root) ** 2)
            for step in (-1, 0, 1):
                cases.append(Case("square", "sqrt", width, rm, square + step))
        # (root + 1/2 ulp)^2 needs more than p significant bits.
        # Find the two consecutive inputs on opposite sides using rationals.
        for root in (one, one + 1, one + n // 2, two - 1):
            cut = ((fmt.value(root) + fmt.value(root + 1)) / 2) ** 2
            base = one if cut < 2 else two
            below = base + int(
                (cut - fmt.value(base)) / (fmt.value(base + 1) - fmt.value(base))
            )
            assert fmt.value(below) < cut < fmt.value(below + 1)
            for raw in (below, below + 1):
                cases.append(Case(f"sqrt-mid-{root & 1}", "sqrt", width, rm, raw))
    for nan in fmt.nans():
        cases.append(Case("div-nan-b", "div", width, 0, one, nan))
        cases.append(Case("sqrt-ignored-b", "sqrt", width, 0, one, nan))
    assert len(cases) == 5 * (6 + 6 + 6 + 3 + 9 + 8) + 20
    return cases
