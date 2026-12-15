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
from .test_fp_shim import DP_1_0, DP_3_0, DP_7_0, drive, rne_reference, setup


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
