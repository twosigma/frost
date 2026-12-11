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

"""MEM_RS issue with split dispatch, done repair and bus-response faults."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from ..load_queue.lq_interface import pack_lq_addr_update
from ..reorder_buffer.reorder_buffer_model import (
    REORDER_BUFFER_DEPTH,
    AllocationRequest,
)
from .test_tomasulo_wrapper_split_rs import RS_MEM, setup_test
from .tomasulo_interface import instr_op_value

LOAD = instr_op_value("LOAD")
FENCE = instr_op_value("FENCE")
SC = instr_op_value("SC")
READY = dict(src1_ready=True, src2_ready=True, src3_ready=True)
LD = dict(**READY, op=LOAD, use_imm=True, mem_size=3, mem_signed=False)


class RetiredFenceClobbersFaultVAError(AssertionError):
    """ISSUEREV 2. A retired FENCE overwrote the new tag owner's fault VA."""


class HeldLoadMissesLookaheadError(AssertionError):
    """ISSUE2INT 1. An SC held the load past its only LQ look-ahead."""


def load_request(pc: int, rd: int) -> AllocationRequest:
    """Allocate a load with an integer destination."""
    return AllocationRequest(pc=pc, rs_type=RS_MEM, dest_reg=rd, dest_valid=True)


@cocotb.test(expect_error=RetiredFenceClobbersFaultVAError)
async def test_retired_fence_preserves_load_fault_va(dut: Any) -> None:
    """The load's bus fault must retain its address across a late FENCE issue."""
    iface = await setup_test(dut)
    iface.set_fu_ready(RS_MEM)

    # Fill rows 0 and 1 together. The first fence must then take row 2.
    assert iface.read_alloc_response_2() == (True, 1, False)
    assert not dut.o_mem_rs_full_for_2.value and not dut.o_lq_full_for_2.value
    iface.drive_split_rs_dispatch(RS_MEM, rob_tag=0, src1_value=0x8000_1000, **LD)
    iface.drive_split_rs_dispatch_2(RS_MEM, rob_tag=1, src1_value=0x8000_1040, **LD)
    iface.drive_alloc_request_2(load_request(4, 2))
    iface.drive_rat_rename_2(0, 2, 1)
    first_tag = await iface.dispatch(load_request(0, 1))
    assert first_tag == 0
    iface.record_allocated_tags(1)
    iface.clear_alloc_request_2()
    iface.clear_rat_rename_2()
    iface.clear_split_rs_dispatch_2()
    assert iface.lq_count == iface.rs_count_for(RS_MEM) == 2

    # Keep one lower-index row ready at every selection through tag wrap.
    retired = False
    reads = []
    for index in range(REORDER_BUFFER_DEPTH):
        tag = (index + 2) % REORDER_BUFFER_DEPTH
        assert iface.read_alloc_response() == (True, tag, False)
        assert not iface.rs_full_for(RS_MEM)
        iface.drive_split_rs_dispatch(RS_MEM, rob_tag=tag, op=FENCE, **READY)
        await Timer(1, unit="ps")
        request = iface.read_lq_mem_request()
        commit = iface.read_commit()
        if commit["valid"] and commit["tag"] == 2:
            assert commit["pc"] == 8
            retired = True
            dut._log.info(
                "FENCE tag 2 retired, MEM ready mask=%#x",
                int(dut.u_mem_rs.entry_ready_unranked.value),
            )
        await iface.dispatch(
            AllocationRequest(
                pc=8 + index * 4, rs_type=RS_MEM, is_fence=True, insn_bits=0x0330000F
            )
        )
        iface.clear_lq_mem_response()
        if request["en"]:
            reads.append(request["addr"])
            iface.drive_lq_mem_response(1, dword=True, cached=True, slot=request["id"])

    assert retired and reads == [0x8000_1000, 0x8000_1040]
    address = 0x1000  # aligned uncached LD
    assert not iface.rs_full_for(RS_MEM) and not iface.lq_full
    iface.drive_split_rs_dispatch(RS_MEM, rob_tag=2, src1_value=address, **LD)
    reused = await iface.dispatch(load_request(8 + REORDER_BUFFER_DEPTH * 4, 3))
    assert reused == 2
    iface.clear_split_rs_dispatch()

    # Delay the error until both registered address writes have drained.
    issues = []
    writes = []
    for _ in range(32):
        issue = iface.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["rob_tag"] == 2:
            issues.append(issue["op"])
            dut._log.info("tag 2 issued %s", {LOAD: "LD", FENCE: "FENCE"}[issue["op"]])
        request = iface.read_lq_mem_request()
        await iface.step()
        if dut.issue_va_we_q.value and int(dut.issue_va_tag_q.value) == 2:
            writes.append(int(dut.issue_va_q.value))
            dut._log.info("VA write tag 2 data=%#x", writes[-1])
        if request["en"]:
            assert (request["addr"], request["size"]) == (address, 3)
            break
    else:
        raise AssertionError("No uncached LD request")
    await iface.step()
    iface.drive_lq_mem_response(0, dword=True, cached=False)
    dut.i_lq_mem_read_error.value = 1
    await iface.step()
    iface.clear_lq_mem_response()
    dut.i_lq_mem_read_error.value = 0
    for _ in range(16):
        if dut.o_trap_pending.value:
            assert iface.head_tag == 2 and int(dut.o_trap_cause.value) == 5
            assert dut.o_head_bus_fault.value
            va = int(dut.o_head_bus_fault_va.value)
            if va == 0 and issues == [LOAD, FENCE] and writes == [address, 0]:
                raise RetiredFenceClobbersFaultVAError(
                    f"tag 2 load access fault VA={va:#x}, expected {address:#x}"
                )
            assert va == address
            return
        await iface.step()
    raise AssertionError("No trap for the uncached bus error")


@cocotb.test(expect_error=HeldLoadMissesLookaheadError)
async def test_sc_hold_preserves_load_lookahead(dut: Any) -> None:
    """A failed head SC blocks stage 2 for one cycle after load selection."""
    iface = await setup_test(dut)
    iface.set_fu_ready(RS_MEM)
    iface.drive_split_rs_dispatch(
        RS_MEM, rob_tag=0, op=SC, src1_value=0x1000, mem_size=2, **READY
    )
    sc_tag = await iface.dispatch(
        AllocationRequest(
            rs_type=RS_MEM, is_sc=True, is_store=True, dest_reg=1, dest_valid=True
        )
    )
    assert sc_tag == 0
    iface.clear_split_rs_dispatch()
    await iface.step()
    assert iface.rs_issue_valid_for(RS_MEM)
    await iface.step()  # SC transfers without an LR reservation.

    address = 0x8000_1000
    iface.drive_split_rs_dispatch(RS_MEM, rob_tag=1, src1_value=address, **LD)
    load_tag = await iface.dispatch(load_request(4, 2))
    assert load_tag == 1
    iface.clear_split_rs_dispatch()
    lq = dut.u_lq
    assert dut.sc_pending_unit_inst.sc_fire_now.value
    assert lq.i_pre_issue_needs_lq.value and int(lq.i_pre_issue_rob_tag.value) == 1
    dut._log.info("SC completing, LQ look-ahead tag 1")
    await iface.step()
    assert dut.sc_valid_issue_q.value and dut.mem_rs_issue_staged.value
    assert not iface.rs_issue_valid_for(RS_MEM)
    dut._log.info(
        "held load, pre=%d match=%#x",
        int(lq.i_pre_issue_needs_lq.value),
        int(lq.addr_update_pre_match_q.value),
    )
    await iface.step()
    assert int(lq.i_addr_update.value) == pack_lq_addr_update(
        valid=True, rob_tag=1, address=address
    )
    match = int(lq.addr_update_pre_match_q.value)
    selected = bool(lq.sq_check_capture.value)
    dut._log.info("update tag 1 match=%#x capture=%d", match, selected)
    if not match:
        assert not selected and lq.lq_addr_update_we.value
        await iface.step()
        assert lq.sq_check_capture.value and int(lq.issue_mem_rob_tag.value) == 1
        raise HeldLoadMissesLookaheadError(
            "tag 1 selected one cycle late via stored address"
        )
    assert selected
