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

"""Check vec_fdivsqrt and vec_fdivsqrt_multi bit for bit against Berkeley SoftFloat.

The reference is Spike's build of SoftFloat in the frost image
(/usr/local/lib/libsoftfloat.so), called through ctypes: fN_div and fN_sqrt
with softfloat_roundingMode set to the operation's rounding mode and
softfloat_exceptionFlags read afterwards. Operands mix random values with
zeros, infinities, quiet and signaling NaNs, subnormals, negative square root
operands, extreme FP64 Q_max / c3_max boundaries, FP32 26-to-25 sticky fold
cases, and quotients near the overflow and underflow thresholds. The bench
also checks that every operation (including special cases) takes the exact
fixed number of cycles and that o_ready / o_ready_next track busy and return
edges accurately.
"""

import ctypes
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

LIB = ctypes.CDLL("/usr/local/lib/libsoftfloat.so")
ROUNDING = ctypes.c_uint8.in_dll(LIB, "softfloat_roundingMode")
FLAGS = ctypes.c_uint8.in_dll(LIB, "softfloat_exceptionFlags")
TININESS = ctypes.c_uint8.in_dll(LIB, "softfloat_detectTininess")

# Edges after accept edge until o_valid rises (unit cycles inclusive = 13/20/34).
MULTI_LATENCY = {1: 12, 2: 19, 3: 33}
FMT_WIDTH = {1: 16, 2: 32, 3: 64}
FMT_FRAC = {1: 10, 2: 23, 3: 52}


def _softfloat_op(width: int, sqrt: bool, mode: int, a: int, b: int) -> tuple[int, int]:
    ctype = {16: ctypes.c_uint16, 32: ctypes.c_uint32, 64: ctypes.c_uint64}[width]
    ROUNDING.value = mode
    FLAGS.value = 0
    if sqrt:
        fn = getattr(LIB, f"f{width}_sqrt")
        fn.restype = ctype
        fn.argtypes = [ctype]
        return int(fn(a)), int(FLAGS.value)
    fn = getattr(LIB, f"f{width}_div")
    fn.restype = ctype
    fn.argtypes = [ctype, ctype]
    return int(fn(a, b)), int(FLAGS.value)


def _directed_cases(width: int) -> list[tuple[bool, int, int, int]]:
    """Extreme Q_max, subnormal, tie-to-even, tininess-after-rounding and spec_hit lockstep."""
    frac = {16: 10, 32: 23, 64: 52}[width]
    exp = width - 1 - frac
    emax = (1 << exp) - 1
    bias = emax // 2
    sign = 1 << (width - 1)
    one = bias << frac
    two = (bias + 1) << frac
    four = (bias + 2) << frac
    min_norm = 1 << frac
    max_sub = min_norm - 1
    max_fin = (emax << frac) - 1
    inf = emax << frac
    qnan = inf | (1 << (frac - 1))
    snan = inf | 1
    # 4 - ulp hits Q_max = 2^52 - 1 and c3_max = 0x17ffffffffffff1 on FP64 FSQRT.
    four_minus_ulp = ((bias + 2) << frac) - 1
    two_minus_ulp = ((bias + 1) << frac) - 1
    exact_2p25 = ((bias + 1) << frac) | (1 << (frac - 3))
    cases: list[tuple[bool, int, int, int]] = []
    sqrt_vals = [
        0,
        sign,
        1,
        2,
        3,
        max_sub,
        min_norm,
        one,
        two,
        exact_2p25,
        two_minus_ulp,
        four_minus_ulp,
        four,
        max_fin,
        inf,
        sign | inf,
        sign | one,
        qnan,
        snan,
    ]
    div_pairs = [
        (0, 0),
        (one, 0),
        (sign | one, 0),
        (inf, inf),
        (inf, one),
        (one, inf),
        (qnan, one),
        (snan, one),
        (one, snan),
        (1, two),
        (sign | 1, two),
        (2 * min_norm - 1, two),
        (sign | (2 * min_norm - 1), two),
        (max_sub, one),
        (max_fin, 1),
        (1, max_fin),
        (max_fin, max_fin),
        (four_minus_ulp, two_minus_ulp),
        (one, one + (1 << (frac - 1))),
        (one + (1 << (frac - 1)), one),
        (min_norm, (bias + 1) << frac | 1),
        (max_sub, two),
    ]
    for mode in range(5):
        for a in sqrt_vals:
            cases.append((True, mode, a, 0))
        for a, b in div_pairs:
            cases.append((False, mode, a, b))
    return cases


async def check_busy_then_reset(
    dut: Any,
    latency: int,
    first: dict[str, int],
    second: dict[str, int],
    fresh: dict[str, int],
    first_result: tuple[int, int],
    fresh_result: tuple[int, int],
) -> None:
    """Exercise the iterative divide handshake.

    The estimate bench uses its own four-stage pipeline driver.
    """

    def drive(inputs: dict[str, int]) -> None:
        for pin, value in inputs.items():
            getattr(dut, pin).value = value

    async def sample(
        phase: str,
        age: int,
        ready: bool,
        result: tuple[int, int] | None = None,
        *,
        reset: bool = False,
    ) -> None:
        context = f"{phase} edge {age}/{latency}"
        await Timer(1, unit="ns")
        if not reset:
            assert int(dut.o_ready_next.value) == ready, f"{context}: ready prediction"
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_ready.value) == ready, f"{context}: unexpected ready"
        assert int(dut.o_valid.value) == (result is not None), (
            f"{context}: unexpected valid"
        )
        if result is not None:
            got = int(dut.o_result.value), int(dut.o_flags.value)
            assert got == result, f"{context}: {got} != {result}"
        await FallingEdge(dut.i_clk)

    async def request(
        phase: str,
        inputs: dict[str, int],
        busy_inputs: dict[str, int],
        result: tuple[int, int] | None,
    ) -> None:
        assert int(dut.o_ready.value), f"{phase}: not ready at request"
        drive(inputs)
        dut.i_valid.value = 1
        await sample(phase, 0, False)
        dut.i_valid.value = 0
        drive(busy_inputs)
        for age in range(1, latency):
            await sample(phase, age, False)
        dut.i_rst.value = int(result is None)
        await sample(phase, latency, True, result, reset=result is None)
        dut.i_rst.value = 0

    Clock(dut.i_clk, 10, unit="ns").start()
    drive(first)
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    await request("first", first, second, first_result)
    await request("reset on return", second, first, None)
    await request("fresh", fresh, second, fresh_result)
    await sample("fresh", latency + 1, True)


async def _check_multi_busy_then_reset(dut: Any) -> None:
    """Verify 13/20/34 cycle latency, per-format ready/ready_next and reset on vec_fdivsqrt_multi."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for sig in ("i_valid", "i_sqrt", "i_fmt", "i_rm", "i_a", "i_b"):
        getattr(dut, sig).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    for fmt in (1, 2, 3):
        width = FMT_WIDTH[fmt]
        frac = FMT_FRAC[fmt]
        bias = (1 << (width - frac - 2)) - 1
        one, two, four = (bias << frac), ((bias + 1) << frac), ((bias + 2) << frac)
        latency = MULTI_LATENCY[fmt]
        all_ready = 0b1110
        busy_ready = all_ready & ~(1 << fmt)

        async def run_req(
            phase: str,
            op: dict[str, int],
            other: dict[str, int],
            expected: tuple[int, int] | None,
        ) -> None:
            assert int(dut.o_ready.value) == all_ready, f"{phase}: not idle"
            for pin, val in op.items():
                getattr(dut, pin).value = val
            dut.i_fmt.value = fmt
            dut.i_valid.value = 1
            await Timer(1, unit="ns")
            assert int(dut.o_ready_next.value) == busy_ready, f"{phase} accept pred"
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert int(dut.o_ready.value) == busy_ready, f"{phase} edge 0 ready"
            assert int(dut.o_valid.value) == 0, f"{phase} edge 0 valid"
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for pin, val in other.items():
                getattr(dut, pin).value = val
            for age in range(1, latency):
                await Timer(1, unit="ns")
                assert int(dut.o_ready_next.value) == busy_ready, (
                    f"{phase} edge {age}/{latency}: early ready prediction"
                )
                await RisingEdge(dut.i_clk)
                await ReadOnly()
                assert int(dut.o_ready.value) == busy_ready, (
                    f"{phase} edge {age}/{latency}: early ready"
                )
                assert int(dut.o_valid.value) == 0, (
                    f"{phase} edge {age}/{latency}: early valid"
                )
                await FallingEdge(dut.i_clk)
            dut.i_rst.value = int(expected is None)
            await Timer(1, unit="ns")
            if expected is not None:
                assert int(dut.o_ready_next.value) == all_ready, (
                    f"{phase} edge {latency}/{latency}: missing ready prediction"
                )
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert int(dut.o_ready.value) == all_ready, f"{phase} return ready"
            assert int(dut.o_valid.value) == int(expected is not None), (
                f"{phase} return valid"
            )
            if expected is not None:
                assert int(dut.o_fmt.value) == fmt, f"{phase} return fmt"
                got = int(dut.o_result.value), int(dut.o_flags.value)
                assert got == expected, f"{phase}: {got} != {expected}"
            await FallingEdge(dut.i_clk)
            dut.i_rst.value = 0

        first = {"i_a": 1, "i_b": two, "i_rm": 3, "i_sqrt": 0}
        second = {"i_a": four, "i_b": 0, "i_rm": 1, "i_sqrt": 1}
        fresh = {"i_a": four, "i_b": four, "i_rm": 0, "i_sqrt": 0}
        await run_req(f"fmt{fmt}_first", first, second, (1, 0x03))
        await run_req(f"fmt{fmt}_reset", second, first, None)
        await run_req(f"fmt{fmt}_fresh", fresh, second, (one, 0))


@cocotb.test()
async def test_vec_fdivsqrt_busy_then_reset(dut: Any) -> None:
    """Keep the captured dividend, divisor, operation and rounding mode."""
    if hasattr(dut, "i_fmt"):
        await _check_multi_busy_then_reset(dut)
        return
    width = len(dut.i_a)
    frac = {16: 10, 32: 23, 64: 52}[width]
    bias = (1 << (width - frac - 2)) - 1
    one, two, four = (bias << frac), ((bias + 1) << frac), ((bias + 2) << frac)

    # RUP rounds the positive half-minimum subnormal to the minimum subnormal.
    # The interrupted request is sqrt(4); the fresh request divides 4 by 4.
    await check_busy_then_reset(
        dut,
        frac + 11,
        first={"i_a": 1, "i_b": two, "i_rm": 3, "i_sqrt": 0},
        second={"i_a": four, "i_b": 0, "i_rm": 1, "i_sqrt": 1},
        fresh={"i_a": four, "i_b": four, "i_rm": 0, "i_sqrt": 0},
        first_result=(1, 0x03),
        fresh_result=(one, 0),
    )


def special(rng: random.Random, exp: int, frac: int) -> int:
    """Return a random value, often a special or boundary one."""
    w = 1 + exp + frac
    emax = (1 << exp) - 1
    s = rng.getrandbits(1) << (w - 1)
    pick = rng.random()
    if pick < 0.05:
        return s
    if pick < 0.08:
        return s | (emax << frac)
    if pick < 0.10:
        return s | (emax << frac) | (1 << (frac - 1)) | rng.getrandbits(frac - 1)
    if pick < 0.12:
        return s | (emax << frac) | (rng.getrandbits(frac - 1) | 1)
    if pick < 0.25:
        return s | rng.getrandbits(frac)
    if pick < 0.35:
        return (
            s | (rng.choice([1, 2, emax - 2, emax - 1]) << frac) | rng.getrandbits(frac)
        )
    return s | (rng.randrange(1, emax) << frac) | rng.getrandbits(frac)


async def _run_multi_softfloat(dut: Any) -> None:
    """Verify FP16/FP32/FP64 directed + random vectors on radix-4 vec_fdivsqrt_multi."""
    TININESS.value = 1
    rng = random.Random(2039 + 64)
    Clock(dut.i_clk, 2, unit="ns").start()
    for sig in ("i_valid", "i_sqrt", "i_fmt", "i_rm", "i_a", "i_b"):
        getattr(dut, sig).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    work: list[tuple[int, bool, int, int, int]] = []
    for fmt in (1, 2, 3):
        width = FMT_WIDTH[fmt]
        frac = FMT_FRAC[fmt]
        exp = width - 1 - frac
        for sqrt, mode, a, b in _directed_cases(width):
            work.append((fmt, sqrt, mode, a, b))
        for _ in range(2500):
            sqrt = rng.random() < 0.45
            mode = rng.randrange(5)
            a, b = special(rng, exp, frac), special(rng, exp, frac)
            if sqrt and rng.random() < 0.8:
                a &= (1 << (width - 1)) - 1
            work.append((fmt, sqrt, mode, a, b))
    rng.shuffle(work)

    mismatches = []
    for fmt, sqrt, mode, a, b in work:
        width = FMT_WIDTH[fmt]
        latency = MULTI_LATENCY[fmt]
        want, want_flags = _softfloat_op(width, sqrt, mode, a, b)
        assert int(dut.o_ready.value) == 0b1110
        dut.i_valid.value = 1
        dut.i_fmt.value = fmt
        dut.i_sqrt.value = int(sqrt)
        dut.i_rm.value = mode
        dut.i_a.value = a
        dut.i_b.value = b
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        cycles = 1
        while True:
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if int(dut.o_valid.value):
                break
            assert int(dut.o_ready.value) == (0b1110 & ~(1 << fmt)), (
                f"fmt={fmt} cycle={cycles}: unexpected ready {int(dut.o_ready.value):#x}"
            )
            cycles += 1
            assert cycles <= latency, f"fmt={fmt}: no result after {cycles}"
        assert cycles == latency, f"fmt={fmt} latency {cycles}, expected {latency}"
        assert int(dut.o_fmt.value) == fmt, (
            f"o_fmt mismatch {int(dut.o_fmt.value)} != {fmt}"
        )
        assert int(dut.o_ready.value) == 0b1110, "not ready on return cycle"
        got, got_flags = int(dut.o_result.value), int(dut.o_flags.value)
        if got != want or got_flags != want_flags:
            op = "sqrt" if sqrt else "div"
            mismatches.append(
                f"FP{width} {op} mode={mode} a={a:#x} b={b:#x}: "
                f"{got:#x}/{got_flags:#04x} want {want:#x}/{want_flags:#04x}"
            )
        await FallingEdge(dut.i_clk)
    for m in mismatches[:20]:
        dut._log.error(m)
    assert not mismatches, (
        f"{len(mismatches)} of {len(work)} multi-format operations disagreed with SoftFloat"
    )
    dut._log.info(
        f"{len(work)} mixed FP16/FP32/FP64 radix-4 operations matched SoftFloat "
        f"(13/20/34 unit cycles)"
    )


@cocotb.test()
async def test_vec_fdivsqrt_softfloat(dut: Any) -> None:
    """Directed + random divisions and square roots against SoftFloat."""
    if hasattr(dut, "i_fmt"):
        await _run_multi_softfloat(dut)
        return
    width = len(dut.i_a)
    frac = {16: 10, 32: 23, 64: 52}[width]
    exp = width - 1 - frac
    TININESS.value = 1
    latency = frac + 1 + 10

    rng = random.Random(2039 + width)
    Clock(dut.i_clk, 2, unit="ns").start()
    for sig in ("i_valid", "i_sqrt", "i_rm", "i_a", "i_b"):
        getattr(dut, sig).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    work = _directed_cases(width)
    for _ in range(6000):
        sqrt = rng.random() < 0.4
        mode = rng.randrange(5)
        a, b = special(rng, exp, frac), special(rng, exp, frac)
        if sqrt and rng.random() < 0.8:
            a &= (1 << (width - 1)) - 1
        work.append((sqrt, mode, a, b))

    mismatches = []
    for sqrt, mode, a, b in work:
        want, want_flags = _softfloat_op(width, sqrt, mode, a, b)
        assert int(dut.o_ready.value) == 1
        dut.i_valid.value = 1
        dut.i_sqrt.value = int(sqrt)
        dut.i_rm.value = mode
        dut.i_a.value = a
        dut.i_b.value = b
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        cycles = 1
        while True:
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if int(dut.o_valid.value):
                break
            assert int(dut.o_ready.value) == 0, "ready while an operation is in flight"
            cycles += 1
            assert cycles <= latency, "no result"
        assert cycles == latency, f"latency {cycles}, expected {latency}"
        got, got_flags = int(dut.o_result.value), int(dut.o_flags.value)
        if got != want or got_flags != want_flags:
            op = "sqrt" if sqrt else "div"
            mismatches.append(
                f"{op} mode={mode} a={a:#x} b={b:#x}: {got:#x}/{got_flags:#04x} "
                f"want {want:#x}/{want_flags:#04x}"
            )
        await FallingEdge(dut.i_clk)
    for m in mismatches[:20]:
        dut._log.error(m)
    assert not mismatches, (
        f"{len(mismatches)} of {len(work)} operations disagreed with SoftFloat"
    )
    dut._log.info(
        f"{len(work)} FP{width} operations matched SoftFloat, {latency} cycles each"
    )
