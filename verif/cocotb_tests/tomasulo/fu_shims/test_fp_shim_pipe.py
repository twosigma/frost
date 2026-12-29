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

"""Check the FP issue tracker, forward wake and result FIFO under backpressure."""

from collections.abc import Iterator
import math
import struct
from typing import Any

import cocotb

from cocotb_tests.pipeline_timing import check_valid, pulse_train
from .fp_shim_interface import (
    FP_HALF_FMT_BIT,
    _parse_instr_op_enum,
    fp_operation,
    nan_box_f32,
    unpack_fu_complete,
)
from .test_fp_shim import (
    DP_1_0,
    DP_3_0,
    DP_7_0,
    FLAG_NV,
    FLAG_NX,
    FORMAT_OPERATIONS,
    RM_RNE,
    SP_1_0,
    SP_3_0,
    box16,
    check_op,
    drive,
    expect_no_result,
    issue,
    rne_reference,
    run_to_result,
    setup,
)

_OPS = _parse_instr_op_enum()
_PIPE_OP_PREFIXES = (
    "FADD",
    "FSUB",
    "FMUL",
    "FMADD",
    "FMSUB",
    "FNMADD",
    "FNMSUB",
    "FSGNJ",
    "FMIN",
    "FMAX",
    "FEQ",
    "FLT",
    "FLE",
    "FCLASS",
    "FMV",
    "FLI",
    "VARITH_F",
)


@cocotb.test()
async def test_pipeline_tag_timing(dut: Any) -> None:
    """Match every tracker slot and each forwarded and completed operation."""
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)
    pipe = dut.g_pipe
    ops = ((5, "FADD_D"), (19, "FMUL_D"), (2, "FSUB_D"), (29, "FMADD_D"))
    args = (DP_7_0, DP_3_0, DP_1_0)
    results = [rne_reference(op, *args) for _, op in ops]

    # Seven arithmetic stages followed by one cycle at the FIFO head.
    for cycle, slots in enumerate(pulse_train(8)):
        launch = slots[0]
        if launch is None:
            iface.clear_issue()
        else:
            assert not int(dut.o_pipe_busy.value), cycle
            drive(iface, *ops[launch], *args)
        await iface.step()

        check_valid("trk_valid", cycle, int(pipe.trk_valid.value), slots[:-1])
        assert not int(pipe.trk_flushed.value), cycle
        for stage, item in enumerate(slots[:-1]):
            if item is not None:
                tag = int(pipe.trk_tag[stage].value)
                assert tag == ops[item][0], (cycle, stage, tag, ops[item])

        wake, tail, due = slots[-3:]
        assert int(dut.o_fwd_wake_valid.value) == (wake is not None), cycle
        if wake is not None:
            assert int(dut.o_fwd_wake_tag.value) == ops[wake][0], cycle
        assert int(pipe.pipe_valid_unused.value) == (tail is not None), cycle
        if tail is not None:
            assert int(dut.o_fwd_value.value) == results[tail][0], (cycle, ops[tail])
        complete = dut.o_pipe_complete.value
        assert int(complete[complete.left]) == (due is not None), cycle
        if due is not None:
            result = unpack_fu_complete(int(complete))
            assert result["tag"] == ops[due][0], (cycle, ops[due], result)
            assert (result["value"], result["fp_flags"]) == results[due], (
                cycle,
                ops[due],
            )
        assert int(dut.o_pipe_active.value) == any(i is not None for i in slots), cycle


@cocotb.test()
async def test_format_operations(dut: Any) -> None:
    """Run half precision beside the other formats in the pipe, divider and engine.

    The rows start back to back where the unit is free. The divider and the
    engine share one completion, and the pipe has its own.
    """
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)
    waiting = dict(enumerate(FORMAT_OPERATIONS))
    pending: dict[int, tuple] = {}
    checked = 0
    for _ in range(2000):
        if waiting:
            tag = next(iter(waiting))
            op, funct7, rs2, operands, rm, _, _ = waiting[tag]
            in_pipe = op.startswith(_PIPE_OP_PREFIXES)
            busy = dut.o_pipe_busy.value if in_pipe else dut.o_fu_busy.value
            if not int(busy):
                drive(iface, tag, op, *operands, rm, upper=(funct7 << 5) | rs2)
                pending[tag] = waiting.pop(tag)
        await iface.step()
        iface.clear_issue()
        for port in (dut.o_fu_complete, dut.o_pipe_complete):
            result = unpack_fu_complete(int(port.value))
            if result["valid"]:
                row = pending.pop(result["tag"])
                assert (result["value"], result["fp_flags"]) == row[-2:], (
                    row,
                    hex(result["value"]),
                    result["fp_flags"],
                )
                checked += 1
        if not waiting and not pending:
            break
    assert checked == len(FORMAT_OPERATIONS)


@cocotb.test()
async def test_div_unit_fsqrt_and_early_out(dut: Any) -> None:
    """Verify FSQRT.H/S/D routing, early-out latencies, concurrency and flush kills."""
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)

    # 1. Exact latencies on fp_div_unit via fp_shim (PIPELINE=1, LAUNCH_SQUASH=1).
    cases = [
        ("FSQRT_H", box16(0x4000), 0, box16(0x3DA8), 1, 8),  # sqrt(2.0h)
        ("FSQRT_H", box16(0x4400), 0, box16(0x4000), 0, 4),  # sqrt(4.0h) pow4
        ("FSQRT_S", nan_box_f32(0x4000_0000), 0, nan_box_f32(0x3FB5_04F3), 1, 12),
        ("FSQRT_S", nan_box_f32(0x4080_0000), 0, nan_box_f32(0x4000_0000), 0, 4),
        ("FSQRT_S", nan_box_f32(0x4110_0000), 0, nan_box_f32(SP_3_0), 0, 6),  # sqrt(9)
        (
            "FSQRT_D",
            0x4000_0000_0000_0000,
            0,
            *rne_reference("FSQRT_D", 0x4000_0000_0000_0000, 0, 0),
            22,
        ),
        ("FSQRT_D", 0x4010_0000_0000_0000, 0, 0x4000_0000_0000_0000, 0, 4),  # sqrt(4)
        ("FSQRT_D", 0x4022_0000_0000_0000, 0, DP_3_0, 0, 6),  # sqrt(9)
        ("FSQRT_D", 0x8000_0000_0000_0000, 0, 0x8000_0000_0000_0000, 0, 3),  # sqrt(-0)
        ("FDIV_H", box16(0x3C00), box16(0x4200), box16(0x3555), 1, 9),  # 1/3h
        ("FDIV_H", box16(0x4200), box16(0x4000), box16(0x3E00), 0, 5),  # 3/2h pow2
        ("FDIV_H", box16(0x4200), box16(0x4200), box16(0x3C00), 0, 7),  # 3/3h rem==0
        (
            "FDIV_S",
            nan_box_f32(SP_3_0),
            nan_box_f32(0x4000_0000),
            nan_box_f32(0x3FC0_0000),
            0,
            5,
        ),
        ("FDIV_S", nan_box_f32(SP_3_0), nan_box_f32(SP_3_0), nan_box_f32(SP_1_0), 0, 7),
        ("FDIV_D", DP_7_0, 0x4000_0000_0000_0000, 0x400C_0000_0000_0000, 0, 5),
        ("FDIV_D", DP_7_0, DP_7_0, DP_1_0, 0, 7),
    ]
    for idx, (op, a, b, exp_val, exp_flags, exp_lat) in enumerate(cases):
        lat = await check_op(iface, idx + 1, op, a, b, 0, RM_RNE, exp_val, exp_flags)
        assert lat == exp_lat, f"{op}: latency {lat} != {exp_lat}"

    # 2. Launch-squash on FSQRT_D and pow2 FDIV_S (flushed on launch cycle -> bubble -> silent).
    for op, a, b in (
        ("FSQRT_D", 0x4000_0000_0000_0000, 0),
        ("FDIV_S", nan_box_f32(SP_3_0), nan_box_f32(0x4000_0000)),
    ):
        drive(iface, 20, op, a, b)
        iface.drive_flush()
        await iface.step()
        iface.clear_issue()
        iface.clear_flush()
        await expect_no_result(iface, 40)

    # 3. Mid-flight partial flush kills younger FSQRT_D, spares older FSQRT_D.
    exp_sqrt7, flg_sqrt7 = rne_reference("FSQRT_D", DP_7_0, 0, 0)
    await issue(iface, 12, "FSQRT_D", DP_7_0)
    for _ in range(8):
        await iface.step()
    iface.drive_partial_flush(10, 0)  # 12 > 10 -> killed
    await iface.step()
    iface.clear_partial_flush()
    await expect_no_result(iface, 40)

    await issue(iface, 8, "FSQRT_D", DP_7_0)
    for _ in range(8):
        await iface.step()
    iface.drive_partial_flush(10, 0)  # 8 <= 10 -> survives
    await iface.step()
    iface.clear_partial_flush()
    _, res = await run_to_result(iface)
    assert (res["tag"], res["value"], res["fp_flags"]) == (8, exp_sqrt7, flg_sqrt7)

    # 4. Pipelined FADD_D passes an in-flight FSQRT_D without interference.
    exp_add, flg_add = rne_reference("FADD_D", DP_7_0, DP_3_0, 0)
    await issue(iface, 15, "FSQRT_D", DP_7_0)
    await iface.step()
    assert iface.read_busy()
    drive(iface, 16, "FADD_D", DP_7_0, DP_3_0)
    await iface.step()
    iface.clear_issue()
    seen_pipe = False
    seen_sqrt = False
    for _ in range(45):
        p = unpack_fu_complete(int(dut.o_pipe_complete.value))
        f = iface.read_fu_complete()
        if p["valid"]:
            assert (p["tag"], p["value"], p["fp_flags"]) == (16, exp_add, flg_add)
            assert not seen_sqrt, "FADD_D should finish before FSQRT_D"
            seen_pipe = True
        if f["valid"]:
            assert (f["tag"], f["value"], f["fp_flags"]) == (15, exp_sqrt7, flg_sqrt7)
            seen_sqrt = True
        if seen_pipe and seen_sqrt:
            break
        await iface.step()
    assert seen_pipe and seen_sqrt


type _FastCase = tuple[str, int, int, int, int, int]


def _fast_fp_cases() -> Iterator[_FastCase]:
    """Yield operation, operands, immediate, expected value and flags."""
    for fmt, code, emin, inf, quiet in (
        ("H", "e", -14, 0x7C00, 0x0200),
        ("S", "f", -126, 0x7F80_0000, 0x0040_0000),
        ("D", "d", -1022, 0x7FF0_0000_0000_0000, 0x0008_0000_0000_0000),
    ):
        width = 8 * struct.calcsize(">" + code)
        box = (1 << 64) - (1 << width)
        canonical = box | inf | quiet
        # Zfa load-immediate table. All finite values are exactly representable.
        values = (
            -1, 2**emin, 2**-16, 2**-15, 2**-8, 2**-7, 2**-4, 2**-3,
            0.25, 0.3125, 0.375, 0.4375, 0.5, 0.625, 0.75, 0.875,
            1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4, 8, 16, 128, 256, 2**15,
            math.inf if fmt == "H" else 2**16, math.inf,
        )  # fmt: skip
        for index, value in enumerate(values):
            bits = int.from_bytes(struct.pack(">" + code, value), "big")
            yield f"FLI_{fmt}", 0, 0, index, box | bits, 0
        yield f"FLI_{fmt}", 0, 0, 31, canonical, 0

        # A broken box around a signaling payload becomes a quiet NaN.
        snan = box | inf | 1
        nans = [(snan, FLAG_NV), (canonical | 1, 0)]
        if box:
            nans.append((snan ^ (1 << width), 0))
        neg_zero = box | (1 << (width - 1))
        for nan, nv in nans:
            for a, b in ((nan, neg_zero), (neg_zero, nan)):
                for op in ("FEQ", "FLTQ", "FLEQ"):
                    yield f"{op}_{fmt}", a, b, 0, 0, nv
                for op in ("FLT", "FLE"):
                    yield f"{op}_{fmt}", a, b, 0, 0, FLAG_NV
                for op in ("FMIN", "FMAX"):
                    yield f"{op}_{fmt}", a, b, 0, neg_zero, nv
                    yield f"{op}M_{fmt}", a, b, 0, canonical, nv
            for op in ("FMIN", "FMAX", "FMINM", "FMAXM"):
                yield f"{op}_{fmt}", nan, canonical, 0, canonical, nv
                yield f"{op}_{fmt}", canonical, nan, 0, canonical, nv
        for a, b in ((neg_zero, box), (box, neg_zero)):
            for op in ("FEQ", "FLT", "FLE", "FLTQ", "FLEQ"):
                yield f"{op}_{fmt}", a, b, 0, int(op not in ("FLT", "FLTQ")), 0
            for suffix in ("", "M"):
                yield f"FMIN{suffix}_{fmt}", a, b, 0, neg_zero, 0
                yield f"FMAX{suffix}_{fmt}", a, b, 0, box, 0


@cocotb.test()
async def test_fast_constants_and_nan_flags(dut: Any) -> None:
    """Check the pipelined FLI, compare and min/max paths on successive issues."""
    await _run_fast_stream(dut, list(_fast_fp_cases()))


def _fast_payload_cases() -> Iterator[_FastCase]:
    """Compare raw transfers and consumers of the same NaN-boxed registers."""
    for fmt, width, fraction in (("H", 16, 10), ("S", 32, 23), ("D", 64, 52)):
        move = "W" if fmt == "S" else fmt
        sign = 1 << (width - 1)
        box = (1 << 64) - (1 << width)
        normal = 1 << fraction
        inf = sign - normal
        snan = inf | 0x15
        canonical = inf | (normal >> 1)
        qnan = canonical | 3
        # FCLASS bits 0..9. Only the quiet bit distinguishes the two NaN classes.
        classes = (
            sign | inf,
            sign | normal,
            sign | 1,
            sign,
            0,
            1,
            normal,
            inf,
            snan,
            qnan,
        )
        for bit, raw in enumerate(classes):
            yield f"FCLASS_{fmt}", box | raw, 0, 0, 1 << bit, 0
        for bit, raw in ((8, snan), (9, qnan)):
            yield f"FCLASS_{fmt}", box | sign | raw, 0, 0, 1 << bit, 0

        # Each pair holds the register and its effective low bits after
        # the boxing check. Only FMV copies a malformed payload unchanged.
        operands = [(box | raw, raw) for raw in (snan, sign | qnan, sign, normal)]
        if box:
            for missing in (width, 63):
                broken = (box | sign | snan) ^ (1 << missing)
                operands.append((broken, canonical))
                yield f"FCLASS_{fmt}", broken, 0, 0, 1 << 9, 0
        for a, left in operands:
            payload = a & ((1 << width) - 1)
            extended = payload | (box if payload & sign else 0)
            yield f"FMV_X_{move}", a, 0, 0, extended, 0
            yield f"FMV_{move}_X", a, 0, 0, box | payload, 0
            for b, right in operands:
                magnitude = box | (left & (sign - 1))
                yield f"FSGNJ_{fmt}", a, b, 0, magnitude | (right & sign), 0
                yield f"FSGNJN_{fmt}", a, b, 0, magnitude | (~right & sign), 0
                yield f"FSGNJX_{fmt}", a, b, 0, magnitude | ((left ^ right) & sign), 0


@cocotb.test()
async def test_fast_class_sign_and_moves(dut: Any) -> None:
    """Check all ten classes and distinguish sign injection from raw moves."""
    await _run_fast_stream(dut, list(_fast_payload_cases()))


async def _run_fast_stream(dut: Any, cases: list[_FastCase]) -> None:
    """Issue a sequence with no bubbles, checking every tag, result and flag."""
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)
    for cycle in range(len(cases) + 2):
        if cycle < len(cases):
            name, a, b, index, _, _ = cases[cycle]
            op, half = fp_operation(_OPS, name)
            assert not int(dut.o_pipe_busy.value), (cycle, name)
            iface.drive_issue(
                valid=True,
                rob_tag=cycle % 16,
                op=op,
                src1_value=a,
                src2_value=b,
                imm=index,
                jalr_imm=half << FP_HALF_FMT_BIT,
            )
        else:
            iface.clear_issue()
        await iface.step()
        result = unpack_fu_complete(int(dut.o_pipe_complete.value))
        assert bool(result["valid"]) == (cycle >= 2), cycle
        if cycle >= 2:
            name, a, b, index, value, flags = cases[cycle - 2]
            where = (name, hex(a), hex(b), index)
            assert result["tag"] == (cycle - 2) % 16, where
            assert result["value"] == value, where
            assert result["fp_flags"] == flags, where


@cocotb.test()
async def test_fast_pipe_ops_skid_and_concurrency(dut: Any) -> None:
    """Verify fast-FP II=1 streaming, non-blocking behind FDIV, 5-entry skid, and flushes."""
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)
    pipe = dut.g_pipe

    # 1. Back-to-back II=1 streaming through empty-skid direct bypass (3-cycle shim latency).
    fast_stream = [
        (1, "FSGNJN_D", DP_3_0, DP_1_0, 0, 0xC008_0000_0000_0000, 0),
        (2, "FSGNJX_H", box16(0xBC00), box16(0xBC00), 0, box16(0x3C00), 0),
        (
            3,
            "FMIN_S",
            nan_box_f32(0x0000_0000),
            nan_box_f32(0x8000_0000),
            0,
            nan_box_f32(0x8000_0000),
            0,
        ),
        (4, "FMAXM_D", 0x7FF8_0000_0000_0000, DP_1_0, 0, 0x7FF8_0000_0000_0000, 0),
        (5, "FLT_D", 0x7FF0_0000_0000_0001, DP_1_0, 0, 0, FLAG_NV),
        (6, "FLTQ_D", 0x7FF8_0000_0000_0000, DP_1_0, 0, 0, 0),
        (7, "FCLASS_S", 0x1234_5678_3F80_0000, 0, 0, 1 << 9, 0),  # unboxed -> qNaN
        (8, "FMV_X_W", 0x0000_0000_8000_0001, 0, 0, 0xFFFF_FFFF_8000_0001, 0),
        (9, "FMV_X_H", 0x0000_0000_0000_8123, 0, 0, 0xFFFF_FFFF_FFFF_8123, 0),
        (10, "FMV_W_X", 0x1234_5678_9ABC_DEF0, 0, 0, 0xFFFF_FFFF_9ABC_DEF0, 0),
        (11, "FLI_H", 0, 0, 2, box16(0x0100), 0),
        (12, "VARITH_F", 0xDEAD_BEEF_CAFE_BABE, 0, 0, 0xDEAD_BEEF_CAFE_BABE, 0),
    ]
    seen: list[tuple[int, int, int, int]] = []
    for cycle in range(len(fast_stream) + 5):
        if cycle < len(fast_stream):
            tag, op, a, b, imm_idx, _, _ = fast_stream[cycle]
            val, half = fp_operation(_OPS, op)
            iface.drive_issue(
                valid=True,
                rob_tag=tag,
                op=val,
                src1_value=a,
                src2_value=b,
                imm=imm_idx,
                jalr_imm=half << FP_HALF_FMT_BIT,
            )
        else:
            iface.clear_issue()
        await iface.step()
        assert not iface.read_busy(), f"fast op must not occupy engine on cycle {cycle}"
        assert int(pipe.fast_skid_count.value) == 0, "empty-skid direct bypass expected"
        comp = unpack_fu_complete(int(dut.o_pipe_complete.value))
        if comp["valid"]:
            seen.append((cycle, comp["tag"], comp["value"], comp["fp_flags"]))
    assert len(seen) == len(fast_stream)
    for idx, (cycle, tag, value, flags) in enumerate(seen):
        exp_tag, op, _, _, _, exp_val, exp_flags = fast_stream[idx]
        # Launch at cycle idx -> o_pipe_complete valid after edge idx+2 (observed at loop idx+2).
        assert cycle == idx + 2, f"{op}: expected cycle {idx + 2}, got {cycle}"
        assert (tag, value, flags) == (exp_tag, exp_val, exp_flags), (
            op,
            hex(value),
            flags,
        )

    # 2. Fast ops pass an in-flight FDIV_D at II=1 without blocking.
    exp_div, flg_div = rne_reference("FDIV_D", DP_7_0, DP_3_0, 0)
    await issue(iface, 20, "FDIV_D", DP_7_0, DP_3_0)
    await iface.step()
    assert iface.read_busy()
    fast_tags = {21, 22, 23, 24}
    got_fast: dict[int, tuple[int, int]] = {}
    got_div = False
    for cyc in range(30):
        if cyc < 4:
            drive(iface, 21 + cyc, "FMV_X_D", 0x100 + cyc)
        else:
            iface.clear_issue()
        await iface.step()
        p = unpack_fu_complete(int(dut.o_pipe_complete.value))
        f = iface.read_fu_complete()
        if p["valid"]:
            assert not got_div, "fast ops must overtake in-flight FDIV_D"
            got_fast[p["tag"]] = (p["value"], p["fp_flags"])
        if f["valid"]:
            assert (f["tag"], f["value"], f["fp_flags"]) == (20, exp_div, flg_div)
            got_div = True
        if got_div and len(got_fast) == len(fast_tags):
            break
    assert got_div and set(got_fast) == fast_tags
    for idx in range(4):
        assert got_fast[21 + idx] == (0x100 + idx, 0)

    # 3. Worst-case 5 FMAs + 5 fast ops saturates fast_skid to its exact bound of 5,
    #    then drains cleanly without loss or corruption.
    exp_fma, flg_fma = rne_reference("FADD_D", DP_7_0, DP_3_0, 0)
    max_skid = 0
    expected_results: dict[int, tuple[int, int]] = {}
    received_results: dict[int, tuple[int, int]] = {}
    for cyc in range(25):
        if cyc < 5:
            tag = 1 + cyc
            drive(iface, tag, "FADD_D", DP_7_0, DP_3_0)
            expected_results[tag] = (exp_fma, flg_fma)
        elif cyc < 10:
            tag = 11 + (cyc - 5)
            val_in = 0x5500 + (cyc - 5)
            drive(iface, tag, "FMV_X_D", val_in)
            expected_results[tag] = (val_in, 0)
        else:
            iface.clear_issue()
        await iface.step()
        skid_c = int(pipe.fast_skid_count.value)
        assert skid_c <= 5, f"fast_skid_count {skid_c} exceeded bound 5"
        max_skid = max(max_skid, skid_c)
        p = unpack_fu_complete(int(dut.o_pipe_complete.value))
        if p["valid"]:
            assert p["tag"] not in received_results, f"duplicate completion {p['tag']}"
            received_results[p["tag"]] = (p["value"], p["fp_flags"])
    assert max_skid == 5, f"expected worst-case fast_skid_count == 5, saw {max_skid}"
    assert received_results == expected_results

    # 4. Kill younger operations with both fast storage stages occupied.
    survivors: dict[int, tuple[int, int]] = {}

    def sample_survivor() -> None:
        packet = unpack_fu_complete(int(dut.o_pipe_complete.value))
        if packet["valid"]:
            tag = packet["tag"]
            assert tag <= 10, f"killed tag {tag} leaked past partial flush"
            assert tag not in survivors, (
                f"duplicate completion after partial flush: {tag}"
            )
            survivors[tag] = (packet["value"], packet["fp_flags"])

    for cyc in range(5):
        drive(iface, 1 + cyc, "FADD_D", DP_7_0, DP_3_0)
        await iface.step()
        sample_survivor()
    for cyc in range(4):
        drive(iface, 10 + cyc, "FMV_X_D", 0x9000 + cyc)
        await iface.step()
        sample_survivor()
    iface.clear_issue()
    assert int(pipe.fast_skid_count.value) == 2, (
        "flush must see two queued fast results"
    )
    assert int(pipe.fast_trk_valid.value).bit_count() == 2, (
        "flush must see two active fast stages"
    )
    iface.drive_partial_flush(10, 0)  # tags 1..5, 10 survive; tags 11, 12, 13 killed
    await iface.step()
    iface.clear_partial_flush()
    for _ in range(20):
        sample_survivor()
        await iface.step()
    assert survivors == {
        **dict.fromkeys(range(1, 6), (exp_fma, flg_fma)),
        10: (0x9000, 0),
    }


@cocotb.test()
async def test_fast_pipe_forward_wake_and_collisions(dut: Any) -> None:
    """Verify fast-pipe direct forward wake (+1 tag / +2 value), FMA priority, skid suppression, and flushes."""
    dut.i_pipe_accepted.value = 1
    iface = await setup(dut)
    pipe = dut.g_pipe

    # 1. Back-to-back II=1 fast stream with wrapped ROB tags (30, 31, 0, 1, 2):
    #    every op asserts o_fwd_wake on launch+1 (post-edge index idx), drives
    #    o_fwd_value on launch+2 (idx+1), and completes at FIFO head on idx+2.
    stream = [
        (30, "FSGNJN_D", DP_3_0, DP_1_0, 0, 0xC008_0000_0000_0000, 0),
        (31, "FSGNJX_H", box16(0xBC00), box16(0xBC00), 0, box16(0x3C00), 0),
        (
            0,
            "FMIN_S",
            nan_box_f32(0x0000_0000),
            nan_box_f32(0x8000_0000),
            0,
            nan_box_f32(0x8000_0000),
            0,
        ),
        (1, "FLT_D", 0x7FF0_0000_0000_0001, DP_1_0, 0, 0, FLAG_NV),
        (2, "FMV_X_W", 0x0000_0000_8000_0001, 0, 0, 0xFFFF_FFFF_8000_0001, 0),
    ]
    wakes: list[tuple[int, int]] = []
    fwd_vals: list[tuple[int, int]] = []
    comps: list[tuple[int, int, int, int]] = []
    for cyc in range(len(stream) + 4):
        if cyc < len(stream):
            tag, op, a, b, imm_idx, _, _ = stream[cyc]
            val, half = fp_operation(_OPS, op)
            iface.drive_issue(
                valid=True,
                rob_tag=tag,
                op=val,
                src1_value=a,
                src2_value=b,
                imm=imm_idx,
                jalr_imm=half << FP_HALF_FMT_BIT,
            )
        else:
            iface.clear_issue()
        await iface.step()
        if int(dut.o_fwd_wake_valid.value):
            wakes.append((cyc, int(dut.o_fwd_wake_tag.value)))
        if int(pipe.fwd_from_fast_q.value):
            fwd_vals.append((cyc, int(dut.o_fwd_value.value)))
        comp = unpack_fu_complete(int(dut.o_pipe_complete.value))
        if comp["valid"]:
            comps.append((cyc, comp["tag"], comp["value"], comp["fp_flags"]))
    assert wakes == [(i, row[0]) for i, row in enumerate(stream)], wakes
    assert fwd_vals == [(i + 1, row[5]) for i, row in enumerate(stream)], fwd_vals
    assert comps == [(i + 2, row[0], row[5], row[6]) for i, row in enumerate(stream)], (
        comps
    )

    # 2. +5 FMA+fast collision: FMA wins wake/value; fast enters skid (no wake);
    #    next fast at +6 is suppressed by !(fast_tail_live && fma_tail_live);
    #    fast at +7 is suppressed by !fast_skid_nonempty; all complete once with exact flags.
    exp_fma, flg_fma = rne_reference("FADD_D", DP_7_0, DP_3_0, 0)
    snan_d = 0x7FF0_0000_0000_0001
    expected = {
        5: (exp_fma, flg_fma),
        6: (0, FLAG_NV),
        7: (0xAAAA_BBBB_CCCC_0007, 0),
        8: (0xAAAA_BBBB_CCCC_0008, 0),
    }
    got: dict[int, tuple[int, int]] = {}
    wake_seen: list[tuple[int, int]] = []
    for cyc in range(16):
        if cyc == 0:
            drive(iface, 5, "FADD_D", DP_7_0, DP_3_0)
        elif cyc == 5:
            drive(iface, 6, "FLT_D", snan_d, DP_1_0)
        elif cyc == 6:
            drive(iface, 7, "FMV_X_D", 0xAAAA_BBBB_CCCC_0007)
        elif cyc == 7:
            drive(iface, 8, "FMV_X_D", 0xAAAA_BBBB_CCCC_0008)
        else:
            iface.clear_issue()
        await iface.step()
        if int(dut.o_fwd_wake_valid.value):
            wake_seen.append((cyc, int(dut.o_fwd_wake_tag.value)))
        if cyc == 5:
            # FMA wins the +5 collision wake; fast tag 6 must not wake.
            assert int(dut.o_fwd_wake_valid.value) == 1
            assert int(dut.o_fwd_wake_tag.value) == 5
        elif cyc == 6:
            # FMA supplies o_fwd_value; fast tag 7 suppressed by tail collision.
            assert int(pipe.fwd_from_fast_q.value) == 0
            assert int(dut.o_fwd_value.value) == exp_fma
            assert int(dut.o_fwd_wake_valid.value) == 0
        elif cyc == 7:
            # Skid is nonempty (holds tag 6), so fast tag 8 must not wake.
            assert int(pipe.fast_skid_count.value) >= 1
            assert int(dut.o_fwd_wake_valid.value) == 0
        comp = unpack_fu_complete(int(dut.o_pipe_complete.value))
        if comp["valid"]:
            assert comp["tag"] not in got, f"duplicate completion {comp['tag']}"
            got[comp["tag"]] = (comp["value"], comp["fp_flags"])
    assert wake_seen == [(5, 5)], wake_seen
    assert got == expected, got

    # 3. Adjacent non-colliding offers: fast at +4 -> FMA at +5, and FMA at +5 -> fast at +6.
    for fast_launch, label in ((4, "fast_then_fma"), (6, "fma_then_fast")):
        fast_val = 0x1234_5678_9ABC_0000 | fast_launch
        seen_wake: dict[int, int] = {}
        seen_val: dict[int, int] = {}
        seen_comp: dict[int, tuple[int, int]] = {}
        for cyc in range(12):
            if cyc == 0:
                drive(iface, 10, "FADD_D", DP_7_0, DP_3_0)
            elif cyc == fast_launch:
                drive(iface, 11, "FMV_X_D", fast_val)
            else:
                iface.clear_issue()
            await iface.step()
            if int(dut.o_fwd_wake_valid.value):
                seen_wake[int(dut.o_fwd_wake_tag.value)] = cyc
            if cyc == 6:
                seen_val[10] = int(dut.o_fwd_value.value)
            if cyc == fast_launch + 1:
                seen_val[11] = int(dut.o_fwd_value.value)
            comp = unpack_fu_complete(int(dut.o_pipe_complete.value))
            if comp["valid"]:
                seen_comp[comp["tag"]] = (comp["value"], comp["fp_flags"])
        assert seen_wake == {10: 5, 11: fast_launch}, (label, seen_wake)
        assert seen_val == {10: exp_fma, 11: fast_val}, (label, seen_val)
        assert seen_comp == {10: (exp_fma, flg_fma), 11: (fast_val, 0)}, (
            label,
            seen_comp,
        )

    # 4. Partial flush killing a fast op on its offer cycle drops it at the tail;
    #    full flush on the offer cycle clears both trackers immediately.
    drive(iface, 15, "FMV_X_D", 0xDEAD_0015)
    await iface.step()
    iface.clear_issue()
    assert int(dut.o_fwd_wake_valid.value) == 1 and int(dut.o_fwd_wake_tag.value) == 15
    iface.drive_partial_flush(14, 0)  # tag 15 > 14 -> killed on offer edge
    await iface.step()
    iface.clear_partial_flush()
    assert int(pipe.fast_tail_live.value) == 0
    for _ in range(5):
        comp = unpack_fu_complete(int(dut.o_pipe_complete.value))
        assert not comp["valid"], f"flushed fast op leaked: {comp}"
        await iface.step()

    drive(iface, 16, "FMV_X_D", 0xDEAD_0016)
    await iface.step()
    iface.clear_issue()
    assert int(dut.o_fwd_wake_valid.value) == 1 and int(dut.o_fwd_wake_tag.value) == 16
    iface.drive_flush()
    await iface.step()
    iface.clear_flush()
    assert int(pipe.fast_trk_valid.value) == 0
    assert not int(dut.o_pipe_active.value)


@cocotb.test()
@cocotb.parametrize(cut=[7, 8])
async def test_older_fast_result_survives_a_younger_fma_flush(
    dut: Any, cut: int
) -> None:
    """Move recovery one edge across a collision while a half root completes."""
    dut.i_pipe_accepted.value = 0
    iface = await setup(dut)

    # The branch at 31 kills only tag 0. Its add issued before two older
    # operations became ready. The compare and wrong-path add reach their
    # tails together. The add wins the wake before either recovery edge.
    compare = (30, 0, FLAG_NV)
    add = (29, box16(0x3C01), FLAG_NX)
    replay = (0, 0xFFFF_FFFF_FFFF_8123, 0)
    # An early cut leaves the fast path clear. A cut on FIFO insertion
    # instead sends the compare to the skid behind the surviving add.
    order = [compare, add, replay] if cut == 7 else [add, compare, replay]
    wake = {6: 0, 7: 29, 13: 0}
    for cycle in range(19):
        iface.clear_issue()
        if cycle == 0:
            drive(iface, 28, "FSQRT_H", box16(0x4000))
        elif cycle == 1:
            drive(iface, 0, "FADD_H", box16(0x4000), box16(0x4200))
        elif cycle == 2:
            drive(iface, 29, "FADD_H", box16(0x3C00), box16(0x1000), rm=3)
        elif cycle == 6:
            drive(iface, 30, "FLT_H", box16(0x7C01), box16(0x3C00))
        elif cycle == 13:
            drive(iface, 0, "FMV_X_H", box16(0x8123))
        if cycle == cut:
            iface.drive_partial_flush(31, 28)
        dut.i_pipe_accepted.value = int(cycle >= 16)
        await iface.step()
        iface.clear_partial_flush()

        root = iface.read_fu_complete()
        assert root["valid"] == (cycle == 7), (cycle, root)
        if root["valid"]:
            assert (root["tag"], root["value"], root["fp_flags"]) == (
                28,
                box16(0x3DA8),
                FLAG_NX,
            )
        assert bool(dut.o_fwd_wake_valid.value) == (cycle in wake), cycle
        if cycle in wake:
            assert int(dut.o_fwd_wake_tag.value) == wake[cycle], cycle
        if cycle in (8, 14):
            assert int(dut.o_fwd_value.value) == (add if cycle == 8 else replay)[1]

        head = unpack_fu_complete(int(dut.o_pipe_complete.value))
        assert head["valid"] == (cut + 1 <= cycle < 18), (cycle, head)
        if head["valid"]:
            assert not head["exception"]
            assert (head["tag"], head["value"], head["fp_flags"]) == order[
                max(0, cycle - 15)
            ], (cycle, head)
    assert not dut.o_pipe_active.value and not dut.o_pipe_busy.value
    assert not iface.read_busy()


@cocotb.test()
async def test_stalled_mixed_results(dut: Any) -> None:
    """Fill every credit, then reset or drain across a wrapped recovery."""
    dut.i_pipe_accepted.value = 0
    iface = await setup(dut)
    div = rne_reference("FDIV_D", DP_7_0, DP_3_0, 0)

    def check_head(expected: tuple[int, int, int] | None) -> None:
        head = unpack_fu_complete(int(dut.o_pipe_complete.value))
        assert head["valid"] == (expected is not None), (head, expected)
        if expected is not None:
            assert not head["exception"]
            assert (head["tag"], head["value"], head["fp_flags"]) == expected, (
                head,
                expected,
            )

    # First reset with both fast stages occupied and five skid entries,
    # then with all 16 results in RAM. Restart the divide on the next edge.
    # At the partial flush, the first nine entries have reached the FIFO.
    # Cut before or inside the skid, with the branch at tag 31 or 3.
    for reset_at, keep in ((16, 16), (24, 16), (0, 8), (0, 12), (0, 16)):
        dut.i_pipe_accepted.value = 0
        await issue(iface, 22, "FDIV_D", DP_7_0, DP_3_0)
        stream = []
        for cycle in range(25):
            iface.clear_issue()
            if cycle < 16:
                assert not dut.o_pipe_busy.value
                tag = (23 + cycle + int(cycle >= keep)) % 32
                if cycle < 5:
                    # Positive halfway sums with even low bit. Only rounding
                    # up and nearest with ties to max magnitude increment.
                    a = 0x3C00 + 2 * cycle
                    drive(iface, tag, "FADD_H", box16(a), box16(0x1000), rm=cycle)
                    stream.append((tag, box16(a + int(cycle in (3, 4))), FLAG_NX))
                else:
                    # The low word is an sNaN. Breaking the box makes the
                    # operand a quiet NaN instead. The numeric operand wins.
                    b = nan_box_f32(cycle)
                    a = nan_box_f32(0x7F80_0001) ^ ((cycle & 1) << 32)
                    drive(iface, tag, "FMIN_S", a, b)
                    stream.append((tag, b, 0 if cycle & 1 else FLAG_NV))
            if cycle == 16 and keep < 16:
                iface.drive_partial_flush((23 + keep) % 32, 22)
            await iface.step()
            iface.clear_partial_flush()
            check_head(stream[0] if cycle >= 7 else None)
            if cycle == 15:
                assert int(dut.g_pipe.fast_skid_count.value) == 5
            if cycle >= 15 and keep == 16:
                assert dut.o_pipe_busy.value
            result = iface.read_fu_complete()
            assert result["valid"] == (cycle == 17), (cycle, result)
            if result["valid"]:
                assert (result["tag"], result["value"], result["fp_flags"]) == (
                    22,
                    *div,
                )
            if cycle + 1 == reset_at:
                iface.clear_issue()
                dut.i_rst_n.value = 0
                await iface.step()
                dut.i_rst_n.value = 1
                break

        if not reset_at:
            # Release one credit, reuse the first killed tag while its old
            # payload may still be queued, then alternate stalls and accepts.
            expected = stream[:keep]
            replay = stream[keep][0] if keep < 16 else 7
            for cycle in range(48):
                accept = cycle % 3 != 1
                dut.i_pipe_accepted.value = accept
                if cycle == 1:
                    assert not dut.o_pipe_busy.value
                    drive(iface, replay, "FMV_W_X", 0x8000_0001)
                    expected.append((replay, nan_box_f32(0x8000_0001), 0))
                else:
                    iface.clear_issue()
                head = unpack_fu_complete(int(dut.o_pipe_complete.value))
                if head["valid"] or len(expected) > 1:
                    assert expected, head
                    check_head(expected[0])
                    if accept:
                        expected.pop(0)
                await iface.step()
                if not accept and head["valid"]:
                    check_head(expected[0])
                assert not iface.read_fu_complete()["valid"]
            assert not expected, (keep, expected)
        check_head(None)
        assert not dut.o_pipe_active.value and not dut.o_pipe_busy.value
        assert not dut.o_fwd_wake_valid.value
        assert not iface.read_busy() and not iface.read_fu_complete()["valid"]
