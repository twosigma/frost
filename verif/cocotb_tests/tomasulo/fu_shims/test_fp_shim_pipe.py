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

"""Check the FP issue tracker, forward wake and always-accepted result FIFO."""

from typing import Any

import cocotb

from cocotb_tests.pipeline_timing import check_valid, pulse_train
from .fp_shim_interface import unpack_fu_complete
from .test_fp_shim import (
    DP_1_0,
    DP_3_0,
    DP_7_0,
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
from .fp_shim_interface import nan_box_f32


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
            in_pipe = op.startswith(("FADD", "FSUB", "FMUL", "FMADD"))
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
        ("FSQRT_H", box16(0x4000), 0, box16(0x3DA8), 1, 11),  # sqrt(2.0h)
        ("FSQRT_H", box16(0x4400), 0, box16(0x4000), 0, 5),  # sqrt(4.0h) pow4
        ("FSQRT_S", nan_box_f32(0x4000_0000), 0, nan_box_f32(0x3FB5_04F3), 1, 18),
        ("FSQRT_S", nan_box_f32(0x4080_0000), 0, nan_box_f32(0x4000_0000), 0, 5),
        ("FSQRT_S", nan_box_f32(0x4110_0000), 0, nan_box_f32(SP_3_0), 0, 7),  # sqrt(9)
        (
            "FSQRT_D",
            0x4000_0000_0000_0000,
            0,
            *rne_reference("FSQRT_D", 0x4000_0000_0000_0000, 0, 0),
            32,
        ),
        ("FSQRT_D", 0x4010_0000_0000_0000, 0, 0x4000_0000_0000_0000, 0, 5),  # sqrt(4)
        ("FSQRT_D", 0x4022_0000_0000_0000, 0, DP_3_0, 0, 7),  # sqrt(9)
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
