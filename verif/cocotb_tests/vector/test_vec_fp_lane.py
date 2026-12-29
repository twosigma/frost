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

"""Mixed-unit return ownership, exact latency and widening reentry checks."""

import random
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from ..fp_boundaries import (
    FUSED_SIGNS,
    Case,
    Coverage,
    Format,
    arithmetic_cases,
    boundary_rng,
    conversion_cases,
    residual_cases,
)
from .test_vec_engine import start_clock_in_reset
from .test_vec_fcvt import fp_value
from .test_vec_fdivsqrt import expected_multi_latency
from .test_vec_fp_exec import allowed, element, geometry


async def reset_lane(dut: Any) -> None:
    """Start the lane clock and clear all requests."""
    start_clock_in_reset(dut, 10)
    for name in (
        "i_valid",
        "i_kind",
        "i_op",
        "i_aw",
        "i_bw",
        "i_dw",
        "i_rm",
        "i_signed",
        "i_neg_prod",
        "i_neg_add",
        "i_a",
        "i_b",
        "i_c",
    ):
        getattr(dut, name).value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


@cocotb.test()
async def mixed_returns(dut: Any) -> None:
    """Keep several formats and units live while checking every returned bit."""
    await reset_lane(dut)
    rng = random.Random(983217)
    names = [
        "add",
        "sub",
        "mul",
        "macc",
        "nmacc",
        "msac",
        "nmsac",
        "wmacc",
        "wnmacc",
        "wmsac",
        "wnmsac",
        "wadd",
        "wadd_w",
        "wsub",
        "wsub_w",
        "wmul",
        "min",
        "max",
        "sgnj",
        "sgnjn",
        "sgnjx",
        "class",
        "cvt0",
        "cvt1",
        "cvt2",
        "cvt3",
        "cvt8",
        "cvt9",
        "cvt10",
        "cvt11",
        "cvt12",
        "cvt16",
        "cvt17",
        "cvt18",
        "cvt19",
        "cvt20",
        "cvt21",
        "cvt6",
        "cvt7",
        "cvt14",
        "cvt15",
        "cvt22",
        "cvt23",
        "rec7",
        "rsqrt7",
    ]
    iterative_cases = [(name, sew) for sew in (16, 32, 64) for name in ("div", "sqrt")]
    mixed_end = 36040
    # Allow the longest divide to return, followed by a FMA in the same format.
    iterative_spacing = 80
    pending: dict[int, tuple[int, int, str]] = {}
    last_due = -1
    iterative_due = -1
    checked = 0
    latencies: set[int] = set()
    kinds: set[int] = set()
    formats: set[int] = set()
    guard_waits = 0
    peak = 0
    longest = streak = 0
    widening: set[tuple[str, int, int]] = set()
    rtz = {"cvt6", "cvt7", "cvt14", "cvt15", "cvt22", "cvt23"}
    required = {
        (name, w, rm)
        for name in names
        for w in (8, 16, 32, 64)
        if allowed(name, w)
        for rm in ((5,) if name == "cvt21" else (1,) if name in rtz else range(5))
    }
    directed = sorted(required)
    rng.shuffle(directed)
    accepted: set[tuple[str, int, int]] = set()
    iterative_forms: set[tuple[str, int]] = set()
    # A widening conversion occupies the arithmetic input two cycles later.
    reserved: set[int] = set()
    cycle = 0
    for slot in range(mixed_end + iterative_spacing * len(iterative_cases)):
        reset = 18000 <= slot < 18003
        dut.i_rst.value = reset
        if reset:
            pending.clear()
            reserved.clear()
            last_due = -1
            iterative_due = -1
        valid = not reset and slot < 36000 and rng.randrange(8) != 0
        rm = rng.randrange(5)
        if slot < 1024:
            # A homogeneous run must sustain initiation every clock.
            name, sew, valid = "macc", 32, True
        elif slot < 1024 + len(directed):
            name, sew, rm = directed[slot - 1024]
            valid = True
        elif slot >= mixed_end:
            # Iterative operations need an empty lane. Launch each at a known
            # gap, then resume pipelined arithmetic as soon as it returns.
            index, offset = divmod(slot - mixed_end, iterative_spacing)
            operation, sew = iterative_cases[index]
            name = operation if offset == 0 else "macc"
            valid = offset == 0 or cycle == iterative_due + 1
        else:
            name = rng.choice(names)
            sew = rng.choice([w for w in (8, 16, 32, 64) if allowed(name, w)])
        aw, dw, _, _ = geometry(name, sew)
        bw = sew
        kind, op, sign, negp, nega = 0, 0, 0, 0, 0
        if name.startswith("cvt"):
            code = int(name[3:])
            sub = code & 7
            kind = 5 if sub in (4, 5) else 4 if sub in (2, 3) else 3
            sign = sub & 1
            rm = 5 if code == 21 else 1 if name in rtz else rm
        elif name in {"min", "max", "sgnj", "sgnjn", "sgnjx", "class"}:
            kind = 1
            op = {"min": 3, "max": 4, "sgnj": 5, "sgnjn": 6, "sgnjx": 7, "class": 8}[
                name
            ]
        elif name in {"div", "sqrt"}:
            kind, op = 2, int(name == "sqrt")
        elif name in {"rec7", "rsqrt7"}:
            kind, op = 6, int(name == "rsqrt7")
        else:
            arithmetic = name.removeprefix("w").removesuffix("_w")
            op = 2 if arithmetic in {"add", "sub"} else 1 if arithmetic == "mul" else 0
            negp = arithmetic in {"nmacc", "nmsac"}
            nega = arithmetic in {"sub", "nmacc", "msac"}
        a, b, c = (
            rng.getrandbits(8) if w == 8 else fp_value(rng, w) for w in (aw, bw, dw)
        )
        if kind == 4:
            a = rng.getrandbits(aw)
        for pin, val in {
            "i_kind": kind,
            "i_op": op,
            "i_aw": aw.bit_length() - 4,
            "i_bw": bw.bit_length() - 4,
            "i_dw": dw.bit_length() - 4,
            "i_rm": rm,
            "i_signed": sign,
            "i_neg_prod": negp,
            "i_neg_add": nega,
            "i_a": a,
            "i_b": b,
            "i_c": c,
        }.items():
            getattr(dut, pin).value = val
        wide = kind == 0 and (aw != dw or bw != dw)
        direct = kind == 0 and not wide
        iterative = kind == 2
        if iterative:
            assert not pending, f"{name}: iterative launch requires an empty lane"
            latency = 0
            unit_latency = expected_multi_latency(
                sew.bit_length() - 4, name == "sqrt", a, b
            )
            # The lane registers the request and the return around the unit.
            return_delay = unit_latency + 2
        else:
            latency = {
                1: 4,
                3: 8,
                4: 10,
                5: 4 if aw < dw else 11,
                6: 6,
            }.get(kind, 11 if wide else 9)
            return_delay = latency - 1
        for _ in range(32):
            ready = not direct or cycle not in reserved
            if valid and not ready:
                guard_waits += 1
            due = cycle + return_delay
            issue = valid and ready and due > last_due
            # An accepted iterative request reserves the input stage immediately.
            next_ready = (
                not issue if iterative else not direct or cycle + 1 not in reserved
            )
            dut.i_valid.value = issue
            await Timer(1, unit="ns")
            assert int(dut.o_latency.value) == latency, (cycle, name, sew, latency)
            if not reset:
                assert int(dut.o_ready.value) == ready, (cycle, name, sew)
                assert int(dut.o_ready_next.value) == next_ready, (cycle, name, sew)
            if issue:
                result, flags = element(name, sew, a, b, c, rm)
                last_due = due
                pending[last_due] = (
                    result,
                    flags,
                    f"{cycle=} {name} {sew=} {rm=} {a=:x} {b=:x} {c=:x}",
                )
                if iterative:
                    iterative_due = due
                    iterative_forms.add((name, sew))
                else:
                    accepted.add((name, sew, rm))
                if wide:
                    reserved.add(cycle + 2)
                latencies.add(latency)
                kinds.add(kind)
                formats.add(dw)
                if name.startswith("w"):
                    widening.add((name, sew, rm))
            streak = streak + 1 if issue else 0
            longest = max(longest, streak)
            peak = max(peak, len(pending))
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if not reset:
                # Geometry remains on the pins through this edge.
                assert int(dut.o_ready.value) == next_ready, (cycle, name, sew)
            expected = pending.pop(cycle, None)
            assert int(dut.o_valid.value) == int(expected is not None), (
                f"{cycle=} {expected=}"
            )
            if expected is not None:
                result, flags, context = expected
                actual = int(dut.o_result.value), int(dut.o_flags.value)
                assert actual == (result, flags), (
                    f"{context}: {actual} != {(result, flags)}"
                )
                checked += 1
            await FallingEdge(dut.i_clk)
            cycle += 1
            if issue or not valid:
                break
        else:
            raise AssertionError(f"blocked {name} {aw=} {dw=} {rm=} at {cycle}")
    assert accepted == required, required - accepted
    assert not pending
    assert checked > 6000
    assert latencies == {0, 4, 6, 8, 9, 10, 11}
    assert kinds == set(range(7))
    assert formats == {8, 16, 32, 64}
    assert iterative_forms == set(iterative_cases)
    assert peak > 7 and longest >= 1024 and guard_waits > 0
    assert widening == {
        (name, sew, rm)
        for name in names
        if name.startswith("w")
        for sew in (16, 32)
        for rm in range(5)
    }, (
        "each widening operation must launch at both source widths and every rounding mode"
    )
    dut._log.info(
        "Mixed lane: %d exact returns; latencies %s; peak %d; reentry waits %d; "
        "%d iterative forms",
        checked,
        sorted(latencies),
        peak,
        guard_waits,
        len(iterative_forms),
    )


@cocotb.test()
async def test_stalled_direct_fma_held_until_accepted(dut: Any) -> None:
    """Hold a direct FMA through widening reentry and score only the accepted return."""
    await reset_lane(dut)
    # Cycle 0: accept widening FP16->FP32 macc (1.0 * 2.0 + 1.0 = 3.0f).
    # It returns on cycle 10 and reserves reentry on cycle 2.
    dut.i_kind.value = 0
    dut.i_op.value = 0
    dut.i_aw.value = 1
    dut.i_bw.value = 1
    dut.i_dw.value = 2
    dut.i_rm.value = 0
    dut.i_signed.value = 0
    dut.i_neg_prod.value = 0
    dut.i_neg_add.value = 0
    dut.i_a.value = 0x3C00
    dut.i_b.value = 0x4000
    dut.i_c.value = 0x3F800000
    dut.i_valid.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_ready.value) == 1 and int(dut.o_latency.value) == 11
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 0
    await FallingEdge(dut.i_clk)

    # Cycle 1: idle while staging direct FP32 macc (2.0 * 3.0 + 1.0 = 7.0f).
    dut.i_aw.value = 2
    dut.i_bw.value = 2
    dut.i_dw.value = 2
    dut.i_a.value = 0x40000000
    dut.i_b.value = 0x40400000
    dut.i_c.value = 0x3F800000
    dut.i_valid.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_ready.value) == 1 and int(dut.o_ready_next.value) == 0
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 0
    await FallingEdge(dut.i_clk)

    # Cycle 2: offer direct FMA during the widening reentry stall.
    dut.i_valid.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_ready.value) == 0 and int(dut.o_ready_next.value) == 1
    assert int(dut.o_latency.value) == 9
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 0
    await FallingEdge(dut.i_clk)

    # Cycle 3: hold the same direct FMA request until accepted.
    await Timer(1, unit="ns")
    assert int(dut.o_ready.value) == 1
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 0
    await FallingEdge(dut.i_clk)

    dut.i_valid.value = 0
    expected = {10: (0x40400000, 0), 11: (0x40E00000, 0)}
    for cycle in range(4, 16):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        want = expected.get(cycle)
        assert int(dut.o_valid.value) == int(want is not None), (cycle, want)
        if want is not None:
            got = (int(dut.o_result.value), int(dut.o_flags.value))
            assert got == want, (cycle, got, want)
        await FallingEdge(dut.i_clk)


@cocotb.test()
async def test_mixed_formats(dut: Any) -> None:
    """Check independent wide bypasses, invalid ownership and conversion boundaries."""
    await reset_lane(dut)
    # kind, aw, bw, dw, rm, a, b, expected, flags
    vectors = [
        (0, 1, 2, 2, 0, 0x3C00, 0x3F800000, 0x40000000, 0),
        (0, 2, 1, 2, 0, 0x3F800000, 0x3C00, 0x40000000, 0),
        (0, 1, 2, 2, 0, 0, 0x3F807C01, 0x3F807C01, 0),
        (0, 2, 1, 2, 0, 0x3F807C01, 0, 0x3F807C01, 0),
        (0, 1, 1, 2, 0, 0x7C01, 0x3C00, 0x7FC00000, 16),
        (0, 1, 1, 2, 0, 0x3C00, 0x7C01, 0x7FC00000, 16),
        (0, 1, 1, 2, 0, 0x7C01, 0x7C01, 0x7FC00000, 16),
        (0, 2, 2, 3, 0, 0x7F800001, 0, 0x7FF8000000000000, 16),
        (0, 1, 1, 1, 0, 0x3C00, 0, 0x3C00, 0),
        (3, 3, 2, 2, 0, 0x37F0000000000000, 0, 0, 1),
        (3, 3, 2, 2, 3, 0x37F0000000000000, 0, 1, 1),
        (3, 3, 2, 2, 2, 0xB7F0000000000000, 0, 0xFFFFFFFF, 1),
        (4, 2, 1, 1, 0, 65504, 0, 0x7BFF, 0),
        (4, 2, 1, 1, 0, 65520, 0, 0x7C00, 5),
        (4, 3, 3, 3, 0, (1 << 53) + 1, 0, 0x4340000000000000, 1),
        (4, 3, 3, 3, 0, 1 << 63, 0, 0xC3E0000000000000, 0),
        (6, 1, 1, 1, 0, 0x0100, 0, 0x7BF8, 0),
        (6, 1, 1, 1, 1, 0x0080, 0, 0x7BFF, 5),
        (6, 2, 2, 2, 0, 0x00200000, 0, 0x7F7F0000, 0),
        (6, 3, 3, 3, 0, 0x0004000000000000, 0, 0x7FEFE00000000000, 0),
    ]
    pending: dict[int, tuple[int, int]] = {}
    cycle = 0
    for kind, aw, bw, dw, rm, a, b, expected, flags in vectors:
        for pin, value in {
            "i_kind": kind,
            "i_aw": aw,
            "i_bw": bw,
            "i_dw": dw,
            "i_rm": rm,
            "i_a": a,
            "i_b": b,
            "i_c": 0,
            "i_op": 2,
            "i_signed": 1,
            "i_neg_prod": 0,
            "i_neg_add": 0,
        }.items():
            getattr(dut, pin).value = value
        delay = {3: 7, 4: 9, 6: 5}.get(kind, 8 if dw == 1 else 10)
        for _ in range(24):
            await Timer(1, unit="ns")
            due = cycle + delay
            launch = bool(dut.o_ready.value) and due > max(pending, default=-1)
            dut.i_valid.value = launch
            if launch:
                pending[due] = (expected, flags)
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert int(dut.o_valid.value) == int(cycle in pending)
            if cycle in pending:
                assert (int(dut.o_result.value), int(dut.o_flags.value)) == pending.pop(
                    cycle
                )
            await FallingEdge(dut.i_clk)
            cycle += 1
            if launch:
                break
        else:
            raise AssertionError(f"failed to issue at {cycle}")
    dut.i_valid.value = 0
    while pending:
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == int(cycle in pending)
        if cycle in pending:
            assert (int(dut.o_result.value), int(dut.o_flags.value)) == pending.pop(
                cycle
            )
        await FallingEdge(dut.i_clk)
        cycle += 1


def lane_request(case: Case) -> tuple[dict[str, int], int, tuple[int, int]]:
    """Encode a lane operation and predict its return slot and SoftFloat result."""
    sw, dw = case.width, case.dest or case.width
    sew = min(sw, dw)
    name = case.op
    b, c = case.b, case.c
    if case.dest:
        kind = {"f2i": 3, "i2f": 4, "f2f": 5}[name]
        op = 0
        base = 8 if sw < dw else 16 if sw > dw else 0
        sub = {"f2i": 0, "i2f": 2, "f2f": 4}[name] + int(case.signed or case.rm == 5)
        name = f"cvt{base + sub}"
        assert allowed(name, sew) and geometry(name, sew)[:2] == (sw, dw)
        delay = {3: 7, 4: 9, 5: 3 if sw < dw else 10}[kind]
    elif name in ("div", "sqrt"):
        kind, op = 2, int(name == "sqrt")
        delay = (
            expected_multi_latency(sw.bit_length() - 4, name == "sqrt", case.a, b) + 2
        )
    elif name in ("class", "min", "max"):
        kind, op = 1, {"class": 8, "min": 3, "max": 4}[name]
        delay = 3
    else:
        kind, op = 0, 0 if name in FUSED_SIGNS else {"mul": 1, "add": 2}[name]
        delay = 8
        if name == "add":
            # The lane routes the second operand to C in the FMA unit.
            b, c = c, b
    np, na = FUSED_SIGNS.get(name, (0, 0))
    pins = dict(
        i_kind=kind,
        i_op=op,
        i_neg_prod=np,
        i_neg_add=na,
        i_aw=sw.bit_length() - 4,
        i_bw=sew.bit_length() - 4,
        i_dw=dw.bit_length() - 4,
        i_signed=int(case.signed),
        i_rm=case.rm,
        i_a=case.a,
        i_b=b,
        i_c=c,
    )
    expected = element(name, sew, case.a, b, c, case.rm)
    if sw == 32 and name == "sqrt" and case.a == 1:
        assert expected == (0x1A3504F4 if case.rm == 3 else 0x1A3504F3, 1)
    if case.group == "quarter" and case.rm == 0:
        assert expected == (Format(dw).n | ((case.a >> (sw - 1)) << (dw - 1)), 1)
    return pins, delay, expected


@cocotb.test()
async def test_fp_boundaries(dut: Any) -> None:
    """Check every boundary on a real launch and its independently timed return."""
    await reset_lane(dut)
    cases = conversion_cases(vector=True)
    for width in (16, 32, 64):
        cases.extend(arithmetic_cases(width))
        cases.extend(residual_cases(width))
        fmt = Format(width)
        # Exercise FP64 Q_max / c3_max = 0x17ffffffffffff1, FP32 26->25 sticky fold,
        # subnormal/tie-to-even boundaries, and special-case early returns.
        four_minus_ulp = ((fmt.bias + 2) << fmt.frac) - 1
        max_fin = fmt.maximum
        two = (fmt.bias + 1) << fmt.frac
        four = (fmt.bias + 2) << fmt.frac
        one_half = fmt.one | (1 << (fmt.frac - 1))
        three = two | (1 << (fmt.frac - 1))
        two_quarter = two | (1 << (fmt.frac - 3))
        min_norm = fmt.n
        for rm in range(5):
            cases.append(Case("radix4_qmax", "sqrt", width, rm, four_minus_ulp))
            cases.append(Case("radix4_maxfin", "sqrt", width, rm, max_fin))
            cases.append(Case("radix4_tie", "div", width, rm, 2 * min_norm - 1, two))
            cases.append(Case("radix4_sub", "div", width, rm, 1, two))
            cases.append(Case("radix4_pow2_sub", "div", width, rm, one_half, 1))
            cases.append(Case("radix4_pow4", "sqrt", width, rm, four))
            cases.append(Case("radix4_exact_div", "div", width, rm, one_half, one_half))
            cases.append(Case("radix4_exact_div2", "div", width, rm, three, one_half))
            cases.append(Case("radix4_exact_sq", "sqrt", width, rm, two_quarter))
            cases.append(Case("radix4_spec", "div", width, rm, 0, 0))
            cases.append(
                Case("radix4_spec", "sqrt", width, rm, (1 << (width - 1)) | fmt.one)
            )
        for nan in fmt.nans():
            cases.append(Case("class", "class", width, 0, nan))
            for op in ("min", "max"):
                cases.append(Case("select", op, width, 0, nan, fmt.one))
                cases.append(Case("select", op, width, 0, fmt.one, nan))
    coverage = Coverage(dut, cases)
    boundary_rng(dut).shuffle(cases)

    pending: dict[int, tuple[Case, tuple[int, int]]] = {}
    cycle = 0

    async def step(issue: Case | None = None) -> None:
        nonlocal cycle
        dut.i_valid.value = issue is not None
        await RisingEdge(dut.i_clk)
        if issue is not None:
            assert int(dut.o_ready.value), (cycle, issue)
            coverage.accept(issue)
        await ReadOnly()
        assert int(dut.o_valid.value) == int(cycle in pending), (cycle, pending)
        if cycle in pending:
            returned, expected = pending.pop(cycle)
            actual = int(dut.o_result.value), int(dut.o_flags.value)
            coverage.compare(returned, actual, expected)
        await FallingEdge(dut.i_clk)
        cycle += 1

    for case in cases:
        pins, delay, expected = lane_request(case)
        iterative = case.op in ("div", "sqrt")
        # Keep returns strictly ordered. An iterative operation owns the
        # lane exclusively, including its launch and return cycles.
        while pending and (iterative or cycle + delay <= max(pending)):
            await step()
        for pin, value in pins.items():
            getattr(dut, pin).value = value
        pending[cycle + delay] = case, expected
        await step(case)
        if iterative:
            while pending:
                await step()
    while pending:
        await step()
    await step()
    coverage.finish()
