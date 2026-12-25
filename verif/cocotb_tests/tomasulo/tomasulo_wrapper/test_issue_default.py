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

"""FP issue and wakeup with the standalone wrapper's default parameters."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from ..cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from ..cdb_arbiter.cdb_arbiter_model import FU_FP_ADD, FU_FP_MUL
from ..reorder_buffer.reorder_buffer_model import AllocationRequest
from .test_tomasulo_wrapper import setup_test, wait_for_rs_issue
from .tomasulo_interface import RS_FP, RS_INT, RS_MEM, instr_op_value

FMADD = instr_op_value("FMADD_D")


def request(tag: int, station: int) -> AllocationRequest:
    """Give each instruction a distinct PC and destination."""
    return AllocationRequest(
        pc=4 * tag,
        rs_type=station,
        dest_reg=tag + 1,
        dest_valid=True,
        dest_rf=int(station == RS_FP),
        is_fp_instruction=station == RS_FP,
    )


@cocotb.test()
async def test_registered_cdb_on_fp_buffer_entry(dut: Any) -> None:
    """FMADD.D must receive its only source-3 broadcast on the capture edge."""
    iface, _ = await setup_test(dut)
    iface.set_fu_ready(RS_FP)
    producer = await iface.dispatch(request(0, RS_FP))
    word = 0x4008_0000_0000_0000  # 3.0
    iface.drive_fu_complete(FU_FP_ADD, producer, word)
    await iface.step()
    iface.clear_fu_complete(FU_FP_ADD)

    # o_cdb is combinational. Sample the registered lane feeding the buffer.
    lane = unpack_cdb_broadcast(int(dut.cdb_bus_fp_qualified.value))
    assert lane.valid and (lane.tag, lane.value) == (producer, word)
    assert iface.head_valid and iface.head_tag == producer
    dut._log.info(
        "FMADD.D capture with registered CDB tag=%d value=%#x", lane.tag, lane.value
    )
    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=1,
        op=FMADD,
        src1_ready=True,
        src1_value=0x3FF0_0000_0000_0000,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=False,
        src3_tag=producer,
    )
    consumer = await iface.dispatch(request(1, RS_FP))
    assert consumer == 1
    iface.clear_rs_dispatch()
    # The successful CDB bypass can retire the producer on this very edge.
    assert dut.fp_dispatch_pending_valid.value
    assert (int(dut.o_rob_entry_done_vec.value) >> producer) & 1
    dut._log.info(
        "FP pending, head=%d repair_wait=%d",
        iface.head_tag,
        int(dut.fp_pending_repair_wait_q.value),
    )
    # Present the CPU's normal E1 query too. The default wrapper ignores it.
    iface.drive_dispatch_bypass(3, producer)
    await iface.step()
    iface.clear_dispatch_bypasses()
    for _ in range(8):
        issue = iface.read_rs_issue_for(RS_FP)
        if issue["valid"]:
            assert (issue["rob_tag"], issue["op"], issue["src3_value"]) == (
                consumer,
                FMADD,
                word,
            )
            return
        assert dut.fp_rs_fu_ready.value
        await iface.step()
    raise AssertionError("FMADD.D did not issue after its only source-3 broadcast")


@cocotb.test()
async def test_dual_cdb_on_fp_refill(dut: Any) -> None:
    """Both lanes reach the replacement packet while ready words survive."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    for tag in range(2):
        assert await iface.dispatch(request(tag, RS_FP)) == tag
    words = (0x4000_0000_0000_0000, 0x4008_0000_0000_0000)
    stable = 0x3FF0_0000_0000_0000
    iface.drive_fu_complete(FU_FP_ADD, 0, words[0])
    iface.drive_fu_complete(FU_FP_MUL, 1, words[1])
    iface.drive_rs_dispatch(
        RS_FP, rob_tag=2, op=FMADD, src1_ready=True, src2_ready=True, src3_ready=True
    )
    assert await iface.dispatch(request(2, RS_FP)) == 2
    iface.clear_fu_complete(FU_FP_ADD)
    iface.clear_fu_complete(FU_FP_MUL)
    assert dut.fp_dispatch_dequeue.value
    assert dut.cdb_bus_valid.value and dut.cdb_bus_2_valid.value
    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=3,
        op=FMADD,
        src1_ready=False,
        src1_tag=0,
        src2_ready=False,
        src2_tag=1,
        src3_ready=True,
        src3_tag=0,
        src3_value=stable,
    )
    assert await iface.dispatch(request(3, RS_FP)) == 3
    iface.clear_rs_dispatch()
    iface.set_fu_ready(RS_FP)
    first = await wait_for_rs_issue(iface, RS_FP, max_cycles=4)
    assert first["rob_tag"] == 2
    await iface.step()
    second = await wait_for_rs_issue(iface, RS_FP, max_cycles=8)
    assert second["rob_tag"] == 3
    assert (second["src1_value"], second["src2_value"], second["src3_value"]) == (
        *words,
        stable,
    )


@cocotb.test()
async def test_held_fp_packet_keeps_forwarding_closed(dut: Any) -> None:
    """Count a stalled FP stage-2 packet as waiting FP work for the guard."""
    iface, _ = await setup_test(dut)
    iface.set_fu_ready(RS_FP)
    # INT and MEM start blocked. The lower-index load depends on the ADDI.
    base = 0x8000_1000
    ready = dict(src1_ready=True, src2_ready=True, src3_ready=True)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=0,
        op=instr_op_value("ADDI"),
        src1_value=base,
        use_imm=True,
        imm=8,
        **ready,
    )
    producer = await iface.dispatch(request(0, RS_INT))
    assert producer == 0
    for tag in (1, 2):
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=instr_op_value("LOAD"),
            src1_ready=tag == 2,
            src1_tag=producer,
            src1_value=base if tag == 2 else 0,
            src2_ready=True,
            src3_ready=True,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
        )
        allocated = await iface.dispatch(request(tag, RS_MEM))
        assert allocated == tag
    iface.drive_rs_dispatch(RS_FP, rob_tag=3, op=instr_op_value("FADD_D"), **ready)
    fp = await iface.dispatch(request(3, RS_FP))
    # The guard closes only while a memory row holds an FP store. This one waits
    # for the FADD.
    iface.drive_rs_dispatch(
        RS_MEM,
        rob_tag=4,
        op=instr_op_value("STORE_FP"),
        src1_ready=True,
        src1_value=base,
        src2_ready=False,
        src2_tag=fp,
        src3_ready=True,
        use_imm=True,
        imm=16,
        mem_size=3,
        mem_signed=False,
    )
    store = await iface.dispatch(  # FP buffer to resident row
        AllocationRequest(
            pc=16, rs_type=RS_MEM, is_fp_store=True, is_fp_instruction=True
        )
    )
    iface.clear_rs_dispatch()
    assert (fp, store) == (3, 4) and iface.lq_count == 2
    await iface.step()  # T, row to stage 2
    assert not dut.int_b2b_allow_q.value
    iface.set_fu_ready(RS_FP, False)
    for cycle in range(1, 17):
        if cycle == 16:
            iface.set_fu_ready(RS_INT)
        await iface.step()
        assert dut.u_fp_rs.stage2_valid.value and iface.rs_count_for(RS_MEM) == 3
        assert not dut.fp_all_idle.value and not dut.int_b2b_allow_q.value
        if cycle in (1, 15, 16):
            dut._log.info(
                "T+%d held FP, idle=%d allow=%d",
                cycle,
                int(dut.fp_all_idle.value),
                int(dut.int_b2b_allow_q.value),
            )

    # T+17. Only forwarding can make tag 1 ready before the registered CDB.
    assert (
        iface.rs_issue_valid
        and not dut.cdb_bus_valid.value
        and not dut.cdb_bus_2_valid.value
    )
    iface.set_fu_ready(RS_MEM)
    await iface.step()
    first = iface.read_rs_issue_for(RS_MEM)
    assert first["valid"] and dut.u_fp_rs.stage2_valid.value
    iface.set_fu_ready(RS_FP)
    await Timer(1, unit="ps")
    assert (
        iface.rs_issue_valid_for(RS_FP)
        and iface.read_rs_issue_for(RS_FP)["rob_tag"] == fp
    )
    assert (first["rob_tag"], first["src1_value"]) == (2, base)
