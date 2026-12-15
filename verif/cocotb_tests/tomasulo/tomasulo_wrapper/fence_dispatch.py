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

"""Exercise operand-free fences through each wrapper dispatch interface."""

from cocotb.triggers import Timer

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import AllocationRequest
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import FU_DIV, FU_MUL

from .tomasulo_interface import RS_MEM, TomasuloInterface, instr_op_value


async def check_fence_retirement(dut_if: TomasuloInterface, *, split: bool) -> None:
    """Both fences wait for store drain. Only FENCE.I issues and synchronizes."""
    dut = dut_if.dut
    for instruction_fence in (False, True):
        await dut_if.reset_dut()
        dut_if.set_commit_hold(True)
        dut.i_coherent_store_pending.value = 1
        dut.i_fence_i_sync_done.value = 0
        tag = await dut_if.dispatch(
            AllocationRequest(
                pc=0x1800,
                rs_type=RS_MEM,
                is_fence=not instruction_fence,
                is_fence_i=instruction_fence,
            )
        )
        drive = dut_if.drive_split_rs_dispatch if split else dut_if.drive_rs_dispatch
        drive(
            RS_MEM,
            rob_tag=tag,
            op=instr_op_value("FENCE_I" if instruction_fence else "FENCE"),
            src1_ready=True,
            src2_ready=True,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        dut_if.clear_split_rs_dispatch()
        assert dut_if.rs_count_for(RS_MEM) == int(instruction_fence)
        assert dut_if.rob_count == 1

        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(False)
        fence_issues = []
        for _ in range(8):
            await dut_if.step()
            assert not dut_if.commit_valid, "fence committed before stores drained"
            assert not dut.issue_va_we_q.value, "fence wrote a bus-fault address"
            issue = dut_if.read_rs_issue_for(RS_MEM)
            if issue["valid"]:
                assert issue["rob_tag"] == tag
                assert issue["op"] == instr_op_value(
                    "FENCE_I" if instruction_fence else "FENCE"
                )
                fence_issues.append(issue)
            assert not dut.o_fence_i_sync_req.value
        assert len(fence_issues) == int(instruction_fence)
        assert dut_if.rs_count_for(RS_MEM) == 0
        assert dut_if.sq_count == 0

        dut.i_coherent_store_pending.value = 0
        if instruction_fence:
            for _ in range(16):
                await dut_if.step()
                assert not dut_if.commit_valid
                if dut.o_fence_i_sync_req.value:
                    break
            assert dut.o_fence_i_sync_req.value, "FENCE.I never requested cache sync"
            for _ in range(8):
                await dut_if.step()
                assert dut.o_fence_i_sync_req.value
                assert not dut_if.commit_valid
                assert not dut.o_fence_i_flush.value
            dut.i_fence_i_sync_done.value = 1

        commits = []
        flushes = 0
        for _ in range(16):
            # Releasing the store or sync hold can present a commit immediately.
            # Sample the handshake before the edge that removes the ROB entry.
            await Timer(1, unit="ps")
            assert not dut_if.rs_issue_valid_for(RS_MEM)
            if dut_if.commit_valid:
                commits.append(dut_if.read_commit())
            flushes += int(dut.o_fence_i_flush.value)
            await dut_if.step()
        assert len(commits) == 1
        assert commits[0]["tag"] == tag and commits[0]["pc"] == 0x1800
        assert commits[0]["is_fence_i"] == instruction_fence
        assert flushes == int(instruction_fence)
        assert dut_if.rob_empty

    # SFENCE.VMA still needs MEM_RS to capture both register operands.
    await dut_if.reset_dut()
    dut_if.set_commit_hold(True)
    address_tag = await dut_if.dispatch(AllocationRequest(pc=0x1900))
    asid_tag = await dut_if.dispatch(AllocationRequest(pc=0x1904))
    sfence_tag = await dut_if.dispatch(
        AllocationRequest(pc=0x1908, is_fence_i=True, is_sfence_vma=True)
    )
    drive(
        RS_MEM,
        rob_tag=sfence_tag,
        op=instr_op_value("SFENCE_VMA"),
        src1_ready=False,
        src1_tag=address_tag,
        src2_ready=False,
        src2_tag=asid_tag,
        src3_ready=True,
        imm=3,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_split_rs_dispatch()
    dut_if.set_fu_ready(RS_MEM, True)
    for _ in range(3):
        await dut_if.step()
        assert dut_if.rs_count_for(RS_MEM) == 1
        assert not dut_if.rs_issue_valid_for(RS_MEM)

    vpn = 0x12345
    asid = 0x167
    dut_if.drive_fu_complete(FU_MUL, tag=address_tag, value=vpn << 12)
    dut_if.drive_fu_complete(FU_DIV, tag=asid_tag, value=asid)
    issues = []
    for cycle in range(6):
        await dut_if.step()
        if cycle == 0:
            dut_if.clear_fu_complete(FU_MUL)
            dut_if.clear_fu_complete(FU_DIV)
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            issues.append(issue)
    assert len(issues) == 1
    assert issues[0]["rob_tag"] == sfence_tag
    assert issues[0]["src1_value"] == vpn << 12
    assert issues[0]["src2_value"] == asid
    assert dut_if.rs_count_for(RS_MEM) == 0

    dut.i_fence_i_sync_done.value = 0
    dut_if.set_commit_hold(False)
    for _ in range(32):
        await dut_if.step()
        if dut.o_fence_i_sync_req.value:
            break
    assert dut.o_fence_i_sync_req.value
    # tlb_flush_t packs en, use_va, 27-bit VPN, use_asid, and 9-bit ASID.
    expected_flush = (3 << 37) | (vpn << 10) | (1 << 9) | asid
    assert int(dut.o_tlb_flush.value) == expected_flush
    dut.i_fence_i_sync_done.value = 1
    for _ in range(16):
        await dut_if.step()
    assert dut_if.rob_empty
