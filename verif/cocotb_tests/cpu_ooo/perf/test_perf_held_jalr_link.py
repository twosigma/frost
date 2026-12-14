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

"""Check second-slot commit accounting during a JALR link arbitration loss."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import FU_ALU, FU_MEM, FU_MUL
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    BranchUpdate,
)
from cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper_split_rs import (
    OP_JALR,
    RS_INT,
    setup_test,
    step_and_clear_dispatch,
)


@cocotb.test()
async def test_second_slot_commit_with_held_jalr_link(dut: Any) -> None:
    """Inject the branch update and competing CDB inputs on the JALR issue cycle."""
    bench = await setup_test(dut)
    bench.set_widen_commit_ok(True)
    bench.set_commit_hold(True)
    bench.set_fu_ready(RS_INT, False)

    head = await bench.dispatch(AllocationRequest(pc=0x1000))
    bench.drive_fu_complete(FU_MUL, tag=head, value=1)
    await bench.step()
    bench.clear_fu_complete(FU_MUL)

    pc, target = 0x1004, 0x2000
    link = pc + 4
    jalr = await bench.dispatch(
        AllocationRequest(
            pc=pc,
            rs_type=RS_INT,
            is_branch=True,
            is_jalr=True,
            predicted_taken=True,
            predicted_target=target,
            dest_valid=True,
            dest_reg=1,
        )
    )
    bench.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=jalr,
        op=OP_JALR,
        src1_ready=True,
        src1_value=target,
        src2_ready=True,
        src3_ready=True,
        imm=link,
        predicted_taken=True,
        predicted_target=target,
        predicted_target_ok=True,
        pc=pc,
        link_addr=link,
    )
    await step_and_clear_dispatch(bench)
    mul = await bench.dispatch(AllocationRequest(pc=target))
    mem = await bench.dispatch(AllocationRequest(pc=target + 4))

    bench.set_fu_ready(RS_INT, True)
    for _ in range(8):
        await bench.step()
        issue = bench.read_rs_issue_for(RS_INT)
        if issue["valid"] and issue["rob_tag"] == jalr:
            break
    else:
        raise TimeoutError("JALR did not issue")

    # The real ALU produces the link. The two injected completions take the
    # CDB lanes on the edge that records the correct branch resolution.
    assert not bench.rob_entry_done(jalr)
    bench.drive_branch_update(BranchUpdate(tag=jalr, taken=True, target=target))
    bench.drive_fu_complete(FU_MUL, tag=mul, value=2)
    bench.drive_fu_complete(FU_MEM, tag=mem, value=3)
    await Timer(1, unit="ps")
    assert bench.read_cdb_grant() == (1 << FU_MUL) | (1 << FU_MEM)
    await bench.step()

    bench.clear_branch_update()
    bench.clear_fu_complete(FU_MUL)
    bench.clear_fu_complete(FU_MEM)
    bench.set_commit_hold(False)
    await Timer(1, unit="ps")
    assert int(dut.i_widen_commit_ok.value)
    assert not int(dut.i_early_recovery_en.value) and not int(dut.i_flush_en.value)
    assert not int(dut.i_flush_all.value)
    assert bench.rob_entry_done(jalr) and int(dut.rob_head_next_result_held.value)
    commit = bench.read_commit()
    assert commit["valid"] and commit["tag"] == head
    assert not bench.commit_2_valid_raw
    assert bench.read_cdb_grant() == 1 << FU_ALU
    await bench.step()

    pulses = int(dut.o_perf_event_pulse_q.value)
    opportunity, fire = (pulses >> (index - 42) & 1 for index in (82, 83))
    dut._log.info("Held JALR link gave event 82=%d and 83=%d", opportunity, fire)
    assert (opportunity, fire) == (1, 0)
    assert bench.head_tag == jalr

    for _ in range(4):
        commit = bench.read_commit()
        if commit["valid"] and commit["tag"] == jalr:
            assert commit["dest_valid"] and commit["dest_reg"] == 1
            assert commit["value"] == link and not commit["misprediction"]
            break
        await bench.step()
    else:
        raise TimeoutError("JALR did not retire after the link reached the CDB")
