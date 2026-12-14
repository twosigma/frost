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
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from .test_vec_fcvt import fp_value
from .test_vec_fp_exec import allowed, element, geometry


@cocotb.test()
async def mixed_returns(dut: Any) -> None:
    """Keep several formats and units live while checking every returned bit."""
    Clock(dut.i_clk, 10, unit="ns").start()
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
    dut.i_rst.value = 1
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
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
    ]
    iterative_cases = [
        (name, sew)
        for sew in (16, 32, 64)
        for name in ("div", "sqrt", "rec7", "rsqrt7")
    ]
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
    iterative_forms: set[tuple[str, int]] = set()
    for cycle in range(mixed_end + iterative_spacing * len(iterative_cases)):
        reset = 18000 <= cycle < 18003
        dut.i_rst.value = reset
        if reset:
            pending.clear()
            last_due = -1
            iterative_due = -1
        valid = not reset and cycle < 36000 and rng.randrange(8) != 0
        if cycle < 1024:
            # A homogeneous run must sustain initiation every clock.
            name, sew, valid = "macc", 32, True
        elif cycle >= mixed_end:
            # Iterative operations need an empty lane. Launch each at a known
            # gap, then resume pipelined arithmetic as soon as it returns.
            index, offset = divmod(cycle - mixed_end, iterative_spacing)
            operation, sew = iterative_cases[index]
            name = operation if offset == 0 else "macc"
            valid = offset == 0 or cycle == iterative_due + 1
        else:
            name = rng.choice(names)
            sew = rng.choice([w for w in (16, 32, 64) if allowed(name, w)])
        aw, dw, _, _ = geometry(name, sew)
        bw = sew
        kind, op, sign, negp, nega = 0, 0, 0, 0, 0
        rm = rng.randrange(5)
        if name.startswith("cvt"):
            code = int(name[3:])
            sub = code & 7
            kind = 5 if sub in (4, 5) else 4 if sub in (2, 3) else 3
            sign = sub & 1
            rm = 5 if code == 21 else rm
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
        a, b, c = fp_value(rng, aw), fp_value(rng, bw), fp_value(rng, dw)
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
        dut.i_valid.value = 0
        await Timer(1, unit="ns")
        latency = int(dut.o_latency.value)
        ready = int(dut.o_ready.value)
        if valid and not ready:
            guard_waits += 1
        iterative = kind in {2, 6}
        if iterative:
            assert latency == 0, f"{name}: iterative latency marker"
            frac = {16: 10, 32: 23, 64: 52}[sew]
            unit_latency = frac + (11 if kind == 2 else 3)
            # The lane registers the request and the return around the unit.
            due = cycle + unit_latency + 2
        else:
            due = cycle + latency - 1
        valid = (
            valid
            and bool(ready)
            and cycle > iterative_due
            and (not pending if iterative else due > last_due)
        )
        dut.i_valid.value = valid
        if valid:
            result, flags = element(name, sew, a, b, c, rm)
            last_due = due
            if iterative:
                iterative_due = due
                iterative_forms.add((name, sew))
            pending[last_due] = (
                result,
                flags,
                f"{cycle=} {name} {sew=} {rm=} {a=:x} {b=:x} {c=:x}",
            )
            latencies.add(latency)
            kinds.add(kind)
            formats.add(dw)
            if name.startswith("w"):
                widening.add((name, sew, rm))
        streak = streak + 1 if valid else 0
        longest = max(longest, streak)
        peak = max(peak, len(pending))
        await RisingEdge(dut.i_clk)
        await ReadOnly()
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
    assert not pending
    assert checked > 6000
    assert latencies == {0, 4, 8, 9, 10, 11, 17, 18}
    assert kinds == set(range(7))
    assert formats == {16, 32, 64}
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
