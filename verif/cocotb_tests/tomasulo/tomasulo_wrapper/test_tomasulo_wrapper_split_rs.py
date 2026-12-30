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

"""Tomasulo wrapper tests with SPLIT_RS_DISPATCH=1, as used by cpu_ooo."""

from collections import Counter
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer
from config import MASK_XLEN, RVY, XLEN
from models import rvy_cap_model

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    pack_fu_complete,
    unpack_cdb_broadcast,
)
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import (
    CdbBroadcast,
    FU_ALU,
    FU_ALU2,
    FU_DIV,
    FU_FP_ADD,
    FU_FP_DIV,
    FU_MEM,
    FU_MUL,
    FuComplete,
)
from cocotb_tests.tomasulo.fu_cdb_adapter.fu_cdb_adapter_interface import (
    unpack_fu_complete,
)
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    BranchUpdate,
    CDBWrite,
)
from .test_tomasulo_wrapper import initialize_rvy_inputs, ybase
from .tomasulo_interface import (
    RS_FP,
    RS_INT,
    RS_MEM,
    RS_MUL,
    TomasuloInterface,
    instr_op_value,
)
from .fence_dispatch import check_fence_retirement
from .dispatch_routes import check_wrapper_ports

ALL_RS_TYPES = [RS_INT, RS_MUL, RS_MEM, RS_FP]
RS_NAMES = {
    RS_INT: "INT_RS",
    RS_MUL: "MUL_RS",
    RS_MEM: "MEM_RS",
    RS_FP: "FP_RS",
}
OP_SW = instr_op_value("STORE")
OP_LW = instr_op_value("LOAD")
OP_FMADD_D = instr_op_value("FMADD_D")
OP_JALR = instr_op_value("JALR")


def jalr_link(link: int) -> int:
    """Return the value a JALR with link address ``link`` writes to rd.

    With RVY the link is the PCC of the next instruction sealed as a sentry
    (riscv-cheri, JALR). Dispatch builds it (riscv_pkg::ylink_hi) and passes
    it whole in src2_value, which the ALU shim returns. These tests drive INT_RS directly, so they supply that operand:
    the link from a PCC holding the Infinite capability, as from reset.
    Without RVY the ALU returns the link address dispatch puts in imm.
    """
    if RVY:
        meta = rvy_cap_model.ROOT_META | (1 << rvy_cap_model.CT_BIT)
        return rvy_cap_model.pack(link, meta)
    return link


def jalr_link_operand(link: int) -> dict[str, int]:
    """Return the INT_RS operand fields that carry a JALR's link with RVY."""
    return {"src2_value": jalr_link(link)} if RVY else {}


async def setup_test(dut: Any) -> TomasuloInterface:
    """Initialize clock, wrapper interface, and reset DUT."""
    clock = Clock(dut.i_clk, 10, unit="ns")
    clock.start()
    dut_if = TomasuloInterface(dut)
    initialize_rvy_inputs(dut)
    await dut_if.reset_dut()
    return dut_if


def ready_payload(rob_tag: int, op: int = 0) -> dict[str, Any]:
    """Return an RS dispatch payload that will enqueue but not issue."""
    return {
        "rob_tag": rob_tag,
        "op": op,
        "src1_ready": True,
        "src1_value": 0x1000 + rob_tag,
        "src2_ready": True,
        "src2_value": 0x2000 + rob_tag,
        "src3_ready": True,
        "src3_value": 0x3000 + rob_tag,
    }


async def step_and_clear_dispatch(dut_if: TomasuloInterface) -> None:
    """Commit one dispatch cycle, then clear every dispatch input family."""
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_split_rs_dispatch()
    dut_if.clear_split_rs_dispatch_2()


def assert_rs_counts(
    dut_if: TomasuloInterface, expected_counts: dict[int, int]
) -> None:
    """Assert all RS counts match expected values."""
    for rs_type in ALL_RS_TYPES:
        expected = expected_counts.get(rs_type, 0)
        actual = dut_if.rs_count_for(rs_type)
        assert actual == expected, (
            f"{RS_NAMES[rs_type]} count mismatch: got {actual}, expected {expected}"
        )


def read_cdb_lanes(dut: Any) -> list[CdbBroadcast]:
    """Sample both combinational wrapper CDB lanes."""
    return [
        unpack_cdb_broadcast(int(dut.o_cdb.value)),
        unpack_cdb_broadcast(int(dut.o_cdb_2.value)),
    ]


def read_sq_local_cdb(dut: Any, lane: int) -> tuple[bool, int, int]:
    """Decode one SQ-only registered CDB copy as (valid, tag, XLEN value)."""
    signal = dut.sq_cdb_bus_q if lane == 0 else dut.sq_cdb_bus_2_q
    raw = int(signal.value)
    value = raw & MASK_XLEN
    tag = (raw >> XLEN) & 0x1F
    valid = bool((raw >> (XLEN + 5)) & 1)
    return valid, tag, value


def read_sq_early_addr_update(dut: Any) -> tuple[bool, int, int, bool]:
    """Decode the slot-1 early SQ update as (valid, tag, address, is_mmio)."""
    raw = int(dut.sq_early_addr_update.value)
    is_mmio = bool(raw & 1)
    address = (raw >> 1) & MASK_XLEN
    tag = (raw >> (XLEN + 1)) & 0x1F
    valid = bool((raw >> (XLEN + 6)) & 1)
    return valid, tag, address, is_mmio


def assert_cdb_packet(
    cdb: CdbBroadcast,
    *,
    fu_type: int,
    tag: int,
    value: int,
    exception: bool = False,
    exc_cause: int = 0,
    fp_flags: int = 0,
) -> None:
    """Check every field of one valid CDB packet."""
    assert cdb.valid
    assert cdb.fu_type == fu_type
    assert cdb.tag == tag
    assert cdb.value == value
    assert cdb.exception == exception
    assert cdb.exc_cause == exc_cause
    assert cdb.fp_flags == fp_flags


async def dispatch_two_ready_adds(
    dut_if: TomasuloInterface,
    *,
    pc_base: int,
    operands: tuple[tuple[int, int], tuple[int, int]],
) -> dict[int, int]:
    """Allocate and split-dispatch two ready ADDs, returning tag-to-sum."""
    tags = [
        await dut_if.dispatch(AllocationRequest(pc=pc_base)),
        await dut_if.dispatch(AllocationRequest(pc=pc_base + 4)),
    ]
    expected = {
        tag: (src1 + src2) & MASK_XLEN
        for tag, (src1, src2) in zip(tags, operands, strict=True)
    }

    for lane, (tag, (src1, src2)) in enumerate(zip(tags, operands, strict=True)):
        drive = (
            dut_if.drive_split_rs_dispatch
            if lane == 0
            else dut_if.drive_split_rs_dispatch_2
        )
        drive(
            RS_INT,
            rob_tag=tag,
            op=0,  # ADD is the first instr_op_e member.
            src1_ready=True,
            src1_value=src1,
            src2_ready=True,
            src2_value=src2,
            src3_ready=True,
        )

    dut_if.set_fu_ready(RS_INT, True)
    await step_and_clear_dispatch(dut_if)
    return expected


@cocotb.test()
async def test_mem_rs_capacity_and_flush_reuse(dut: Any) -> None:
    """Eight memory entries expose both capacity limits and survive flush reuse."""
    dut_if = await setup_test(dut)

    async def enqueue(*tags: int) -> None:
        for tag in tags:
            allocated = await dut_if.dispatch(
                AllocationRequest(
                    pc=0x1000 + 4 * tag,
                    rs_type=RS_MEM,
                    is_store=tag % 2 != 0,
                )
            )
            assert allocated == tag
        for lane, tag in enumerate(tags):
            drive = (
                dut_if.drive_split_rs_dispatch
                if lane == 0
                else dut_if.drive_split_rs_dispatch_2
            )
            drive(
                RS_MEM,
                rob_tag=tag,
                op=OP_LW if tag % 2 == 0 else OP_SW,
                mem_size=2,
                mem_signed=tag % 2 == 0,
                src1_ready=False,
                src1_tag=30,
                src2_ready=False,
                src2_tag=31,
                src3_ready=True,
            )
        await step_and_clear_dispatch(dut_if)

    async def check_capacity(count: int) -> None:
        await Timer(1, unit="ps")
        assert_rs_counts(dut_if, {RS_MEM: count})
        assert dut_if.rob_count == count
        assert dut_if.rs_full_for(RS_MEM) == (count == 8)
        assert bool(dut.o_mem_rs_full_for_2.value) == (count >= 7)
        assert not dut_if.rs_issue_valid_for(RS_MEM)

    for first in (0, 2, 4):
        await enqueue(first, first + 1)
        await check_capacity(first + 2)
    await enqueue(6)
    await check_capacity(7)
    await enqueue(7)
    await check_capacity(8)

    dut_if.drive_flush_en(3)
    await dut_if.step()
    dut_if.clear_flush_en()
    await check_capacity(4)
    await dut_if.step()  # The SQ repairs its tail before allocation resumes.
    await enqueue(4, 5)
    await check_capacity(6)
    await enqueue(6, 7)
    await check_capacity(8)

    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()
    await check_capacity(0)
    await dut_if.step()
    await enqueue(0, 1)
    await check_capacity(2)


async def wait_for_alu2_cdb(
    dut_if: TomasuloInterface, max_cycles: int = 8
) -> tuple[int, CdbBroadcast]:
    """Wait for a real ALU2 packet on either CDB lane."""
    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        for lane, cdb in enumerate(read_cdb_lanes(dut_if.dut)):
            if cdb.valid and cdb.fu_type == FU_ALU2:
                return lane, cdb
        await dut_if.step()
    raise TimeoutError("ALU2 result did not reach either CDB lane")


@cocotb.test()
async def test_lq_partial_flush_timing_companion_is_full_flush_dominated(
    dut: Any,
) -> None:
    """The LQ's partial-flush input may differ from speculative_flush_en only under full flush."""
    cocotb.log.info("=== Test: LQ Partial-Flush Input Under Full Flush ===")
    dut_if = await setup_test(dut)

    async def park_load(tag: int) -> None:
        dut_if.drive_split_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OP_LW,
            mem_size=2,
            mem_signed=True,
            src1_ready=False,
            src1_tag=31,
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
        )
        await step_and_clear_dispatch(dut_if)
        assert dut_if.lq_count == 1

    await park_load(3)
    dut_if.drive_flush_en(flush_tag=3)
    await Timer(1, unit="ns")
    assert dut.speculative_flush_en.value
    assert dut.lq_partial_flush_en.value
    assert not dut.speculative_flush_all.value

    # Commit-time recovery fully flushes the LQ. lq_partial_flush_en may
    # remain high while speculative_flush_en is masked; full flush wins.
    dut.i_flush_after_head_commit.value = 1
    await Timer(1, unit="ns")
    assert dut.speculative_flush_all.value
    assert not dut.speculative_flush_en.value
    assert dut.lq_partial_flush_en.value

    await dut_if.step()
    dut.i_flush_after_head_commit.value = 0
    dut_if.clear_flush_en()
    assert dut_if.lq_count == 0
    assert not dut.o_lq_mem_read_en.value
    assert not any(cdb.valid for cdb in read_cdb_lanes(dut))

    # An i_flush_all full flush does not mask speculative_flush_en, so both
    # partial terms stay equal while the full flush clears the parked entry.
    await park_load(4)
    dut_if.drive_flush_en(flush_tag=4)
    dut_if.drive_flush_all()
    await Timer(1, unit="ns")
    assert dut.speculative_flush_all.value
    assert dut.speculative_flush_en.value
    assert dut.lq_partial_flush_en.value

    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.clear_flush_en()
    assert dut_if.lq_count == 0
    assert not dut.o_lq_mem_read_en.value
    assert not any(cdb.valid for cdb in read_cdb_lanes(dut))
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_rs_slot1_routes_each_family(dut: Any) -> None:
    """Slot-1 per-RS split dispatch ports route to every RS family."""
    cocotb.log.info("=== Test: Split RS Slot-1 Routes Each Family ===")
    dut_if = await setup_test(dut)

    expected_counts: dict[int, int] = {}
    for idx, rs_type in enumerate(ALL_RS_TYPES, start=1):
        dut_if.drive_split_rs_dispatch(rs_type, **ready_payload(idx))
        await step_and_clear_dispatch(dut_if)
        expected_counts[rs_type] = expected_counts.get(rs_type, 0) + 1
        assert_rs_counts(dut_if, expected_counts)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_rs_slot2_same_family_allocates_second_entry(dut: Any) -> None:
    """Slot 1 and slot 2 can dispatch to the same RS through split ports."""
    cocotb.log.info("=== Test: Split RS Slot-2 Same Family ===")
    dut_if = await setup_test(dut)

    dut_if.drive_split_rs_dispatch(RS_INT, **ready_payload(1))
    dut_if.drive_split_rs_dispatch_2(RS_INT, **ready_payload(2))
    await step_and_clear_dispatch(dut_if)

    assert_rs_counts(dut_if, {RS_INT: 2})

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_fences_preserve_memory_capacity_and_issue_order(dut: Any) -> None:
    """Only plain FENCE bypasses MEM_RS, in either lane of a mixed pair."""
    dut_if = await setup_test(dut)
    dut_if.set_commit_hold(True)
    producer = await dut_if.dispatch(AllocationRequest(pc=0x2000))
    stores = []
    packets_in_order = []

    async def enqueue(*ops: str) -> None:
        packets = []
        for op in ops:
            tag = await dut_if.dispatch(
                AllocationRequest(
                    pc=0x2004 + 4 * dut_if.rob_count,
                    rs_type=RS_MEM,
                    is_store=op == "STORE",
                    is_fence=op == "FENCE",
                    is_fence_i=op == "FENCE_I",
                )
            )
            packets.append((op, tag))
            if op != "FENCE":
                packets_in_order.append((instr_op_value(op), tag))
            if op == "STORE":
                stores.append(tag)
        for lane, (op, tag) in enumerate(packets):
            drive = (
                dut_if.drive_split_rs_dispatch
                if lane == 0
                else dut_if.drive_split_rs_dispatch_2
            )
            drive(
                RS_MEM,
                rob_tag=tag,
                op=instr_op_value(op),
                src1_ready=op != "STORE",
                src1_tag=producer,
                src2_ready=True,
                src2_value=0xB000 + tag,
                src3_ready=True,
                imm=8 * tag,
                use_imm=True,
                mem_size=3,
            )
        await step_and_clear_dispatch(dut_if)
        assert_rs_counts(dut_if, {RS_MEM: len(packets_in_order)})
        assert dut_if.sq_count == len(stores)

    for _ in range(2):
        await enqueue("STORE", "STORE")
    await enqueue("FENCE", "STORE")
    await enqueue("STORE", "FENCE")
    await enqueue("STORE", "FENCE_I")
    assert dut_if.rs_full_for(RS_MEM)

    dut_if.drive_fu_complete(FU_DIV, tag=producer, value=0x2400)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_DIV)
    dut_if.set_fu_ready(RS_MEM, True)
    issued = []
    issue_cycles = []
    for cycle in range(16):
        await dut_if.step()
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            tag = issue["rob_tag"]
            if issue["op"] == OP_SW:
                assert issue["src1_value"] == 0x2400
            assert issue["src2_value"] == 0xB000 + tag
            assert issue["imm"] == 8 * tag
            issued.append((issue["op"], tag))
            issue_cycles.append(cycle)
    assert issued == packets_in_order
    assert issue_cycles == list(range(issue_cycles[0], issue_cycles[0] + 8))
    assert_rs_counts(dut_if, {})


@cocotb.test()
async def test_split_fences_retain_retirement_ordering(dut: Any) -> None:
    """Split dispatch preserves fence store draining and instruction synchronization."""
    dut_if = await setup_test(dut)
    await check_fence_retirement(dut_if, split=True)


@cocotb.test()
@cocotb.parametrize(filler_count=[6, 14])
async def test_split_rs_int_pair_at_issue_window_and_capacity(
    dut: Any, filler_count: int
) -> None:
    """Pairs retain exact payloads across mid-station and full-depth dual issue."""
    dut_if = await setup_test(dut)
    depth = 16
    # u_int_rs uses full-depth ISSUE2_WINDOW = INT_RS_DEPTH under AGE_BRANCH_SCHED.
    in_second_issue_window = True

    # Park unready entries below the boundary pair. Their wait tag must stay
    # distinct from both result tags, so neither completed ADD wakes a filler.
    for entry in range(filler_count):
        dut_if.drive_split_rs_dispatch(
            RS_INT,
            rob_tag=entry,
            op=0,
            src1_ready=False,
            src1_tag=0x1F,
            src2_ready=True,
            src2_value=0x4000 + entry,
            src3_ready=True,
        )
        await step_and_clear_dispatch(dut_if)

    assert_rs_counts(dut_if, {RS_INT: filler_count})
    assert not dut_if.rs_full_for(RS_INT)
    assert not bool(dut.o_int_rs_full_for_2.value)
    operands = ((0x1020_3040, 0x0102_0304), (0x5060_7080, 0x0506_0708))
    expected = {}
    for slot, (src1, src2) in enumerate(operands):
        tag = filler_count + slot
        expected[tag] = (
            FU_ALU2 if slot == 1 and in_second_issue_window else FU_ALU,
            (src1 + src2) & MASK_XLEN,
        )
        drive = (
            dut_if.drive_split_rs_dispatch
            if slot == 0
            else dut_if.drive_split_rs_dispatch_2
        )
        drive(
            RS_INT,
            rob_tag=tag,
            op=0,
            src1_ready=True,
            src1_value=src1,
            src2_ready=True,
            src2_value=src2,
            src3_ready=True,
        )
    await step_and_clear_dispatch(dut_if)

    count = filler_count + 2
    assert_rs_counts(dut_if, {RS_INT: count})
    assert dut_if.rs_full_for(RS_INT) == (count == depth)
    assert bool(dut.o_int_rs_full_for_2.value) == (count >= depth - 1)
    await dut_if.step()
    assert_rs_counts(dut_if, {RS_INT: count})

    # Both boundary pairs (entries 6/7 and 14/15) lie inside u_int_rs's
    # full-depth port-1 window and dual-issue together.
    dut_if.set_fu_ready(RS_INT, True)
    await dut_if.step()
    issue = dut_if.read_rs_issue_for(RS_INT)
    assert issue["valid"]
    assert issue["rob_tag"] == filler_count
    assert issue["src1_value"] == operands[0][0]
    assert issue["src2_value"] == operands[0][1]
    issue_2 = dut_if.read_int_rs_issue_2()
    assert bool(issue_2["valid"]) == in_second_issue_window
    if in_second_issue_window:
        assert issue_2["rob_tag"] == filler_count + 1
    assert_rs_counts(dut_if, {RS_INT: filler_count + int(not in_second_issue_window)})

    seen = set()
    for _ in range(10):
        for packet in read_cdb_lanes(dut):
            if not packet.valid:
                continue
            assert packet.tag in expected
            assert packet.tag not in seen, "Boundary ADD completed more than once"
            fu_type, value = expected[packet.tag]
            assert_cdb_packet(packet, fu_type=fu_type, tag=packet.tag, value=value)
            seen.add(packet.tag)
        if len(seen) == 2:
            break
        await dut_if.step()
    assert seen == set(expected), "Both boundary ADDs must complete"
    assert_rs_counts(dut_if, {RS_INT: filler_count})

    # Refill one slot with an unready instruction. Only count 15 must reject
    # another pair while continuing to admit a single instruction.
    await dut_if.step()
    dut_if.set_fu_ready(RS_INT, False)
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=filler_count + 2,
        op=0,
        src1_ready=False,
        src1_tag=0x1F,
        src2_ready=True,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)
    assert_rs_counts(dut_if, {RS_INT: filler_count + 1})
    assert not dut_if.rs_full_for(RS_INT)
    assert bool(dut.o_int_rs_full_for_2.value) == (filler_count + 1 == depth - 1)


@cocotb.test()
async def test_split_int_primary_capture_uses_both_issue_cdb_anchors(
    dut: Any,
) -> None:
    """Port 0 captures exact lane-0/src1 and lane-1/src2 live CDB values."""
    cocotb.log.info("=== Test: Split INT Primary Capture CDB Anchors ===")
    dut_if = await setup_test(dut)

    for target_lane in range(2):
        if target_lane:
            await dut_if.reset_dut()

        dut_if.set_commit_hold(True)
        blocker_tag = await dut_if.dispatch(AllocationRequest(pc=0x6500))
        producer_tag = await dut_if.dispatch(AllocationRequest(pc=0x6504))
        consumer_tag = await dut_if.dispatch(AllocationRequest(pc=0x6508))

        wake_value = 0x89AB_CDEF_1020_3040 & MASK_XLEN
        resident_value = (0x7654_3210_0102_0304) & MASK_XLEN
        expected_src1 = wake_value if target_lane == 0 else resident_value
        expected_src2 = resident_value if target_lane == 0 else wake_value
        expected_result = (expected_src1 + expected_src2) & MASK_XLEN

        # A sole resident entry is necessarily port 0's winner. Exercise src1
        # from registered lane 0, then src2 from registered lane 1 after reset.
        dut_if.drive_split_rs_dispatch(
            RS_INT,
            rob_tag=consumer_tag,
            op=0,
            src1_ready=target_lane != 0,
            src1_tag=producer_tag,
            src1_value=resident_value,
            src2_ready=target_lane != 1,
            src2_tag=producer_tag,
            src2_value=resident_value,
            src3_ready=True,
        )
        await step_and_clear_dispatch(dut_if)
        assert dut_if.rs_count_for(RS_INT) == 1

        dut_if.set_fu_ready(RS_INT, True)
        dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=wake_value)
        if target_lane == 1:
            # MUL outranks FP_ADD, so the matching producer is exclusively on
            # lane 1 while an unrelated packet occupies lane 0.
            dut_if.drive_fu_complete(FU_MUL, tag=blocker_tag, value=0xB10C_0001)
        await Timer(1, unit="ps")
        lanes = read_cdb_lanes(dut)
        assert_cdb_packet(
            lanes[target_lane],
            fu_type=FU_FP_ADD,
            tag=producer_tag,
            value=wake_value,
        )

        # Both INT CDB copies register together. The entry is ready, but
        # port 0 captures it into stage2 only on the next edge.
        await dut_if.step()
        dut_if.clear_fu_complete(FU_FP_ADD)
        if target_lane == 1:
            dut_if.clear_fu_complete(FU_MUL)
        assert bool(
            dut.int_rs_issue_cdb_valid.value
            if target_lane == 0
            else dut.int_rs_issue_cdb_2_valid.value
        )
        assert (
            int(
                dut.int_rs_issue_cdb_tag.value
                if target_lane == 0
                else dut.int_rs_issue_cdb_2_tag.value
            )
            == producer_tag
        )
        assert not dut_if.read_rs_issue_for(RS_INT)["valid"]

        # The next edge performs the same-cycle bypass capture. Port 0 must
        # present the lane's exact value and its ADD result immediately.
        await dut_if.step()
        issue = dut_if.read_rs_issue_for(RS_INT)
        assert issue["valid"] and issue["rob_tag"] == consumer_tag
        assert issue["src1_value"] == expected_src1
        assert issue["src2_value"] == expected_src2
        await Timer(1, unit="ps")
        assert_cdb_packet(
            read_cdb_lanes(dut)[0],
            fu_type=FU_ALU,
            tag=consumer_tag,
            value=expected_result,
        )

        # Backpressure after capture must hold the effective operands in the
        # existing stage2 bank; releasing the ALU reproduces the same packet.
        dut_if.set_fu_ready(RS_INT, False)
        await dut_if.step()
        assert not dut_if.read_rs_issue_for(RS_INT)["valid"]
        dut_if.set_fu_ready(RS_INT, True)
        await Timer(1, unit="ps")
        held_issue = dut_if.read_rs_issue_for(RS_INT)
        assert held_issue["valid"] and held_issue["rob_tag"] == consumer_tag
        assert held_issue["src1_value"] == expected_src1
        assert held_issue["src2_value"] == expected_src2
        assert_cdb_packet(
            read_cdb_lanes(dut)[0],
            fu_type=FU_ALU,
            tag=consumer_tag,
            value=expected_result,
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_rs_slot2_different_family_routes_independently(dut: Any) -> None:
    """Slot 2 can route to a different RS family than slot 1 in split mode."""
    cocotb.log.info("=== Test: Split RS Slot-2 Different Family ===")
    dut_if = await setup_test(dut)

    dut_if.drive_split_rs_dispatch(RS_INT, **ready_payload(3))
    dut_if.drive_split_rs_dispatch_2(RS_MEM, **ready_payload(4))
    await step_and_clear_dispatch(dut_if)

    assert_rs_counts(dut_if, {RS_INT: 1, RS_MEM: 1})

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_rs_ignores_legacy_single_bus_dispatch(dut: Any) -> None:
    """With SPLIT_RS_DISPATCH=1 the wrapper ignores the single-slot i_rs_dispatch bus."""
    cocotb.log.info("=== Test: Split RS Ignores Single-Slot Bus ===")
    dut_if = await setup_test(dut)

    dut_if.drive_rs_dispatch(RS_INT, **ready_payload(5))
    dut_if.drive_split_rs_dispatch(RS_MEM, **ready_payload(6))
    await step_and_clear_dispatch(dut_if)

    assert_rs_counts(dut_if, {RS_MEM: 1})

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_sq_local_cdb_lanes_preserve_repair_timing(dut: Any) -> None:
    """Each SQ-local CDB lane repairs an unready store on the expected edge."""
    cocotb.log.info("=== Test: Split SQ-Local CDB Lane Repair Timing ===")
    dut_if = await setup_test(dut)

    for target_lane in range(2):
        if target_lane:
            await dut_if.reset_dut()

        dut_if.set_commit_hold(True)
        blocker_tag = await dut_if.dispatch(AllocationRequest(pc=0x6800))
        producer_tag = await dut_if.dispatch(AllocationRequest(pc=0x6804))
        store_tag = await dut_if.dispatch(
            AllocationRequest(pc=0x6808, is_store=True, dest_valid=False)
        )

        low_base = 0x1000 + target_lane * 0x1000
        base_addr = (0x1234_5678 << 32) | low_base
        base_value = ybase(base_addr)
        immediate = 0x34 + target_lane * 0x10
        store_data = 0xCAFE_1000 + target_lane
        # The early store-address adders keep the full XLEN width: the
        # address is not masked, and an out-of-map address faults.
        expected_addr = (base_addr + immediate) & MASK_XLEN

        # Production split dispatch allocates both MEM_RS and SQ, but an
        # unready base leaves the SQ address empty while the persistent repair
        # candidate waits for producer_tag.
        dut_if.drive_split_rs_dispatch(
            RS_MEM,
            rob_tag=store_tag,
            op=OP_SW,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=store_data,
            src3_ready=True,
            imm=immediate,
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )
        await step_and_clear_dispatch(dut_if)
        assert dut_if.rs_count_for(RS_MEM) == 1
        assert int(dut.u_sq.sq_valid.value) & 1, "store must occupy SQ slot 0"
        assert not (int(dut.u_sq.sq_addr_valid.value) & 1)
        assert not dut_if.read_rs_issue_for(RS_MEM)["valid"]

        # Hold MEM_RS issue for one cycle so the registered early repair
        # delivers the SQ address independently of MEM_RS issue.
        dut_if.set_fu_ready(RS_MEM, False)
        producer_fu = FU_DIV if RVY else FU_FP_ADD
        dut_if.drive_fu_complete(producer_fu, tag=producer_tag, value=base_value)
        if target_lane == 1:
            # MUL outranks the producer, placing it exclusively on lane 1.
            dut_if.drive_fu_complete(FU_MUL, tag=blocker_tag, value=0xB10C_0001)
        await Timer(1, unit="ps")

        lanes = read_cdb_lanes(dut)
        assert_cdb_packet(
            lanes[target_lane],
            fu_type=producer_fu,
            tag=producer_tag,
            value=base_value,
        )
        if target_lane == 0:
            assert not lanes[1].valid
        else:
            assert_cdb_packet(
                lanes[0],
                fu_type=FU_MUL,
                tag=blocker_tag,
                value=0xB10C_0001,
            )
        assert not read_sq_local_cdb(dut, target_lane)[0]
        assert not read_sq_early_addr_update(dut)[0]
        assert not dut_if.read_rs_issue_for(RS_MEM)["valid"]

        # First edge: both CDB copies register and the repair pipeline matches
        # the lane and latches the repaired address into its hold register.
        await dut_if.step()
        dut_if.clear_fu_complete(producer_fu)
        if target_lane == 1:
            dut_if.clear_fu_complete(FU_MUL)

        assert read_sq_local_cdb(dut, target_lane) == (
            True,
            producer_tag,
            base_value & MASK_XLEN,
        )
        assert not read_sq_early_addr_update(dut)[0]
        assert not (int(dut.u_sq.sq_addr_valid.value) & 1)
        assert not dut_if.read_rs_issue_for(RS_MEM)["valid"]

        # Second edge: the registered repair update appears at the SQ port
        # while MEM_RS issue is still held.
        await dut_if.step()
        assert read_sq_early_addr_update(dut) == (
            True,
            store_tag,
            expected_addr,
            False,
        )
        assert not (int(dut.u_sq.sq_addr_valid.value) & 1)
        assert not dut_if.read_rs_issue_for(RS_MEM)["valid"]

        # Third edge: SQ consumes the registered repair update; release MEM_RS
        # so stage2 presents the store with the same repaired base.
        dut_if.set_fu_ready(RS_MEM, True)
        await dut_if.step()
        assert not read_sq_early_addr_update(dut)[0]
        assert int(dut.u_sq.sq_addr_valid.value) & 1
        issue = dut_if.read_rs_issue_for(RS_MEM)
        assert issue["valid"] and issue["rob_tag"] == store_tag
        assert issue["src1_value"] == base_value
        assert issue["src2_value"] == store_data
        assert issue["imm"] == immediate
        assert issue["mem_needs_sq"]
        assert dut_if.rs_count_for(RS_MEM) == 0

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_sq_own_answer_repair_timing(dut: Any) -> None:
    """Stores whose base is done at dispatch take their own answers' addresses.

    Two unready stores dispatch on slot 1 in consecutive cycles with the same
    done base. The second replaces the first as the repair candidate on the
    cycle the first one's own done-repair answer arrives; each store still gets
    its address two cycles after its dispatch.
    """
    cocotb.log.info("=== Test: Split SQ Own-Answer Repair Timing ===")
    dut_if = await setup_test(dut)
    dut_if.set_commit_hold(True)
    # Keep MEM_RS from issuing the stores, which would also deliver their
    # addresses.
    dut_if.set_fu_ready(RS_MEM, False)

    base_addr = (0x0000_0001 << 32) | 0x8000_1000
    base_value = ybase(base_addr)
    producer_tag = await dut_if.dispatch(
        AllocationRequest(pc=0x6A00, dest_reg=9, dest_valid=True)
    )
    producer_fu = FU_DIV if RVY else FU_FP_ADD
    dut_if.drive_fu_complete(producer_fu, tag=producer_tag, value=base_value)
    await dut_if.step()
    dut_if.clear_fu_complete(producer_fu)
    for _ in range(6):
        await Timer(1, unit="ps")
        if dut_if.rob_entry_done(producer_tag):
            break
        await dut_if.step()
    assert dut_if.rob_entry_done(producer_tag)
    assert await dut_if.read_rob_entry_value(producer_tag) == base_value

    store_tags = [
        await dut_if.dispatch(
            AllocationRequest(pc=0x6A04 + 4 * index, is_store=True, dest_valid=False)
        )
        for index in range(2)
    ]
    immediates = (0x18, 0x7F8)
    expected = [(base_addr + imm) & MASK_XLEN for imm in immediates]

    def drive_store(index: int) -> None:
        dut_if.drive_split_rs_dispatch(
            RS_MEM,
            rob_tag=store_tags[index],
            op=OP_SW,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0xD00D_0000 + index,
            src3_ready=True,
            imm=immediates[index],
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )

    # Dispatch the first store with its base renamed to the done producer.
    drive_store(0)
    await step_and_clear_dispatch(dut_if)
    assert int(dut.u_sq.sq_valid.value) & 1, "the first store must occupy SQ slot 0"
    assert not read_sq_early_addr_update(dut)[0]

    # Its own answer arrives on channel 1 while the second store replaces it
    # as the candidate.
    dut_if.drive_dispatch_bypass(1, producer_tag)
    drive_store(1)
    await step_and_clear_dispatch(dut_if)
    dut_if.clear_dispatch_bypasses()
    assert (int(dut.u_sq.sq_valid.value) >> 1) & 1, (
        "the second store must occupy SQ slot 1"
    )

    # Two cycles after its dispatch, the first store's address reaches the
    # SQ port, while the second store's own answer arrives.
    await Timer(1, unit="ps")
    assert read_sq_early_addr_update(dut) == (True, store_tags[0], expected[0], False)
    assert not (int(dut.u_sq.sq_addr_valid.value) & 0b11)
    dut_if.drive_dispatch_bypass(1, producer_tag)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    await Timer(1, unit="ps")
    assert read_sq_early_addr_update(dut) == (True, store_tags[1], expected[1], False)
    assert int(dut.u_sq.sq_addr_valid.value) & 1
    assert not (int(dut.u_sq.sq_addr_valid.value) >> 1) & 1
    await dut_if.step()

    await Timer(1, unit="ps")
    assert not read_sq_early_addr_update(dut)[0]
    assert int(dut.u_sq.sq_addr_valid.value) & 0b11 == 0b11
    assert not dut_if.read_rs_issue_for(RS_MEM)["valid"]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_held_fp_compare_flags_at_wide_commit(dut: Any) -> None:
    """Hold FLTQ.H behind a slot-6 completion and retire NV beside DZ."""
    iface = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready()
    blocker = await iface.dispatch(AllocationRequest(pc=0x1000))
    div, cmp_tag = [
        await iface.dispatch(
            AllocationRequest(
                pc=pc,
                rs_type=RS_FP,
                is_fp_instruction=True,
                has_fp_flags=True,
                dest_valid=True,
                dest_rf=rf,
                dest_reg=rd,
            )
        )
        for pc, rf, rd in ((0x1004, 1, 2), (0x1008, 0, 3))
    ]
    # A quiet comparison raises NV on a signaling NaN. The integer result
    # is zero, so a value-only check cannot distinguish a lost exception.
    iface.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=cmp_tag,
        op=instr_op_value("FLTQ_S"),
        jalr_imm=1 << 6,  # FpHalfFmtBit
        src1_ready=True,
        src1_value=0xFFFF_FFFF_FFFF_7C01,
        src2_ready=True,
        src2_value=0xFFFF_FFFF_FFFF_3C00,
        src3_ready=True,
    )
    await step_and_clear_dispatch(iface)
    for _ in range(16):
        if unpack_fu_complete(int(dut.fp_pipe_out.value)).valid:
            break
        await iface.step()
    else:
        raise AssertionError("FLTQ.H never reached the FIFO head")

    offer = pack_fu_complete(
        FuComplete(valid=True, tag=cmp_tag, value=0, fp_flags=0x10)
    )
    iface.drive_fu_complete(FU_FP_DIV, blocker, value=42)
    await Timer(1, unit="ps")
    assert int(dut.fp_pipe_adapter_to_arbiter.value) == offer
    assert not dut.u_fp_pipe_adapter.i_grant.value
    assert_cdb_packet(read_cdb_lanes(dut)[0], fu_type=FU_FP_DIV, tag=blocker, value=42)
    await iface.step()
    iface.clear_all_fu_completes()

    # Release the vector slot and inject the older divide's completion on
    # the engine lane. Keep the two ROB entries together for retirement.
    inf = 0x7FF0_0000_0000_0000
    iface.drive_fu_complete(FU_FP_ADD, div, value=inf, fp_flags=0x08)
    await Timer(1, unit="ps")
    assert (
        dut.fp_pipe_adapter_result_pending.value and dut.u_fp_pipe_adapter.i_grant.value
    )
    assert int(dut.fp_pipe_adapter_to_arbiter.value) == offer
    lanes = {p.tag: p for p in read_cdb_lanes(dut) if p.valid}
    assert_cdb_packet(lanes[div], fu_type=FU_FP_ADD, tag=div, value=inf, fp_flags=0x08)
    assert_cdb_packet(
        lanes[cmp_tag], fu_type=FU_FP_DIV, tag=cmp_tag, value=0, fp_flags=0x10
    )
    await iface.step()
    iface.clear_all_fu_completes()
    registered = [
        unpack_cdb_broadcast(int(signal.value))
        for signal in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified)
    ]
    assert registered == list(lanes.values())
    await iface.step()
    iface.set_widen_commit_ok(False)
    iface.set_commit_hold(False)
    await Timer(1, unit="ps")
    first = iface.read_commit()
    assert (
        first["valid"]
        and first["tag"] == blocker
        and not iface.read_commit_2()["valid"]
    )
    await iface.step()
    iface.set_widen_commit_ok(True)
    await Timer(1, unit="ps")
    for commit, tag, value, flags in (
        (iface.read_commit(), div, inf, 0x08),
        (iface.read_commit_2(), cmp_tag, 0, 0x10),
    ):
        assert commit["valid"] and commit["tag"] == tag and not commit["exception"]
        assert commit["has_fp_flags"] and commit["fp_flags"] == flags
        assert commit["value"] == value
    pair = (int(dut.o_commit_comb.value), int(dut.o_commit_comb_2.value))
    await iface.step()
    assert (int(dut.o_commit.value), int(dut.o_commit_2.value)) == pair
    assert iface.rob_empty and not any(p.valid for p in read_cdb_lanes(dut))


@cocotb.test()
async def test_split_fp_held_offer_survives_mem_repair_and_reuse(dut: Any) -> None:
    """Keep a slot-two FSD waiting on a held FP result across younger row reuse."""
    iface = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready()
    rs = dut.u_mem_rs
    pipe = dut.u_fp_shim.g_pipe

    # The first two adds complete normally. Vector completions with distinct
    # live ROB tags take slot 6 while the third add waits in the adapter.
    blockers = [
        await iface.dispatch(AllocationRequest(dest_reg=i + 1, dest_valid=True))
        for i in range(10)
    ]
    base_tag = blockers[0]
    if RVY:
        # The base's capability returns on an integer lane. The FP blockers
        # still take the shared arbiter slot while the FP result waits.
        base_tag = await iface.dispatch(AllocationRequest(dest_reg=11, dest_valid=True))
        iface.drive_fu_complete(FU_DIV, tag=base_tag, value=ybase(0x2000))
        await iface.step()
        iface.clear_fu_complete(FU_DIV)
    fp = [
        await iface.dispatch(
            AllocationRequest(
                rs_type=RS_FP,
                is_fp_instruction=True,
                has_fp_flags=True,
                dest_valid=True,
                dest_rf=1,
                dest_reg=i + 1,
            )
        )
        for i in range(6)
    ]
    # Exact binary64 sums 1+1, 2+2, ..., 32+32.
    sums = {tag: (1024 + i) << 52 for i, tag in enumerate(fp)}
    held = fp[2]
    offer = pack_fu_complete(FuComplete(valid=True, tag=held, value=sums[held]))
    competitors = iter(blockers)
    issued: list[int] = []
    wakes: list[int] = []
    delivered: list[int] = []
    stores: list[tuple[int, int, int]] = []

    async def tick(block: bool = False) -> None:
        if block:
            tag = next(competitors)
            iface.drive_fu_complete(FU_FP_DIV, tag, value=0x2000 + 8 * tag)
        await Timer(1, unit="ps")
        if block:
            assert int(dut.fp_pipe_adapter_to_arbiter.value) == offer
            assert not dut.u_fp_pipe_adapter.i_grant.value
            assert int(dut.o_cdb_grant.value) & (1 << FU_FP_DIV)
        issue = iface.read_rs_issue_for(RS_FP)
        if issue["valid"]:
            issued.append(issue["rob_tag"])
        if dut.fp_fwd_wake_valid.value:
            wakes.append(int(dut.fp_fwd_wake_tag.value))
        for signal in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            packet = unpack_cdb_broadcast(int(signal.value))
            if packet.valid and packet.tag in sums:
                assert_cdb_packet(
                    packet, fu_type=FU_FP_DIV, tag=packet.tag, value=sums[packet.tag]
                )
                delivered.append(packet.tag)
        store = iface.read_rs_issue_for(RS_MEM)
        if store["valid"]:
            assert store["op"] == instr_op_value("STORE_FP")
            stores.append((store["rob_tag"], store["src1_value"], store["src2_value"]))
        await step_and_clear_dispatch(iface)
        iface.clear_all_fu_completes()
        iface.clear_alloc_requests()
        iface.clear_dispatch_bypasses()

    for i, tag in enumerate(fp):
        operand = (1023 + i) << 52
        iface.drive_split_rs_dispatch(
            RS_FP,
            rob_tag=tag,
            op=instr_op_value("FADD_D"),
            src1_ready=True,
            src1_value=operand,
            src2_ready=True,
            src2_value=operand,
            src3_ready=True,
        )
        await tick()
    for _ in range(20):
        if int(dut.fp_pipe_out.value) == offer:
            break
        await tick()
    else:
        raise AssertionError("Third FP result never reached the FIFO head")
    for _ in range(3):
        await tick(block=True)
    assert dut.fp_pipe_adapter_result_pending.value and int(pipe.fifo_count.value) == 3
    assert issued == wakes == fp and delivered == fp[:2]

    async def pair(
        base: int, data1: int, data2: int, repair_base: bool = False
    ) -> tuple[int, int]:
        # Both slots allocate real ROB, SQ and MEM_RS entries. As in dispatch,
        # send the renamed source tags to the repair ports one edge later.
        req = AllocationRequest(
            rs_type=RS_MEM, is_fp_store=True, is_fp_instruction=True
        )
        iface.drive_alloc_request(req)
        iface.drive_alloc_request_2(req)
        ready1, a, _ = iface.read_alloc_response()
        ready2, b, _ = iface.read_alloc_response_2()
        assert ready1 and ready2
        assert not dut.o_mem_rs_full_for_2.value and not dut.o_sq_full_for_2.value
        for drive, tag, address, data in (
            (iface.drive_split_rs_dispatch, a, base, data1),
            (iface.drive_split_rs_dispatch_2, b, base + 8, data2),
        ):
            repair = repair_base and tag == b
            drive(
                RS_MEM,
                rob_tag=tag,
                op=instr_op_value("STORE_FP"),
                mem_size=3,
                src1_ready=not repair,
                src1_value=0 if repair else ybase(address),
                src1_tag=base_tag,
                src2_tag=data,
                src3_ready=True,
                use_imm=True,
            )
        await tick(block=True)
        iface.record_allocated_tags(a, b)
        iface.drive_dispatch_bypass(2, data1)
        iface.drive_dispatch_bypass(5, data2)
        if repair_base:
            iface.drive_dispatch_bypass(4, base_tag)
        return a, b

    # Slot one waits on the third FIFO entry. Slot two repairs its base from
    # the ROB while its data still belongs to the ungranted adapter packet.
    a, b = await pair(0x1000, fp[5], held, repair_base=True)
    await Timer(1, unit="ps")
    assert int(rs.indexed_src1_repair.value) == 0b10
    assert not dut.done_repair_valid_5.value
    iface.drive_alloc_request(AllocationRequest(is_branch=True))
    ready, branch, _ = iface.read_alloc_response()
    assert ready
    await tick(block=True)
    iface.record_allocated_tags(branch)

    killed = await pair(0x3000, fp[3], fp[4])
    assert int(rs.rs_valid.value) == 0b1111
    iface.drive_flush_en(branch)
    await tick(block=True)
    iface.clear_flush_en()
    assert int(rs.rs_valid.value) == 0b0011
    await tick(block=True)  # SQ tail repair
    c, d = await pair(0x4000, fp[4], fp[1])
    assert (c, d) == killed and int(rs.rs_valid.value) == 0b1111
    await Timer(1, unit="ps")
    assert int(rs.indexed_src2_repair.value) == 0b1000
    await tick(block=True)
    await Timer(1, unit="ps")
    assert not stores and delivered == fp[:2]
    assert int(rs.rs_rob_tag[1].value) == b and int(rs.rs_src2_tag[1].value) == held
    assert not (int(rs.rs_src2_ready.value) & 0b10)
    assert int(pipe.fifo_count.value) == 3
    assert int(dut.fp_pipe_adapter_to_arbiter.value) == offer
    assert dut.u_fp_pipe_adapter.i_grant.value
    for _ in range(12):
        await tick()
    assert issued == wakes == delivered == fp
    assert sorted(stores) == [
        (a, ybase(0x1000), sums[fp[5]]),
        (b, ybase(0x2000), sums[held]),
        (c, ybase(0x4000), sums[fp[4]]),
        (d, ybase(0x4008), sums[fp[1]]),
    ], stores
    assert iface.rs_empty_for(RS_MEM) and int(pipe.fifo_count.value) == 0
    dut._log.info(
        "Held FP tag %d with three queued, reused %s, stores %s", held, killed, stores
    )


@cocotb.test()
async def test_split_fp_pending_done_repair_survives_recovery_hold(dut: Any) -> None:
    """Production split dispatch retains an FP repair while dequeue is held."""
    cocotb.log.info("=== Test: Split FP Pending Done Repair Under Hold ===")
    dut_if = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_value = 0x3FF0_0000_0000_0000
    producer_tag = await dut_if.dispatch(
        AllocationRequest(pc=0x7000, dest_rf=1, dest_reg=1, dest_valid=True)
    )
    dut_if.drive_cdb_write(CDBWrite(tag=producer_tag, value=producer_value))
    await dut_if.step()
    dut_if.clear_cdb_write()

    for _ in range(6):
        await Timer(1, unit="ps")
        if dut_if.rob_entry_done(producer_tag):
            break
        await dut_if.step()
    assert dut_if.rob_entry_done(producer_tag)
    assert await dut_if.read_rob_entry_value(producer_tag) == producer_value

    consumer_tag = await dut_if.dispatch(
        AllocationRequest(pc=0x7004, dest_rf=1, dest_reg=2, dest_valid=True)
    )
    dut_if.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=consumer_tag,
        op=0,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)

    # Hold only after the split-routed packet is resident in the FP buffer.
    dut.i_backend_recovery_hold.value = 1
    dut.i_station_backend_recovery_hold.value = 0xF
    dut_if.drive_dispatch_bypass(1, producer_tag)
    dut_if.set_fu_ready(RS_FP, True)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    dut.i_backend_recovery_hold.value = 0
    dut.i_station_backend_recovery_hold.value = 0
    issue = None
    for _ in range(8):
        await Timer(1, unit="ps")
        candidate = dut_if.read_rs_issue_for(RS_FP)
        if candidate["valid"]:
            issue = candidate
            break
        await dut_if.step()
    assert issue is not None, "Split-routed FP packet never issued after recovery hold"
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_value

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_split_fp_pending_done_repair_uses_three_channels(dut: Any) -> None:
    """Production split routing stores three FMA repair responses before RS entry."""
    cocotb.log.info("=== Test: Split FP Three-Source Pending Repair ===")
    dut_if = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_values = (
        0x3FF0_0000_0000_0000,
        0x4000_0000_0000_0000,
        0x4008_0000_0000_0000,
    )
    producer_tags = (
        await dut_if.dispatch(
            AllocationRequest(pc=0x7020, dest_rf=1, dest_reg=3, dest_valid=True)
        ),
        await dut_if.dispatch(
            AllocationRequest(pc=0x7024, dest_rf=1, dest_reg=4, dest_valid=True)
        ),
        await dut_if.dispatch(
            AllocationRequest(pc=0x7028, dest_rf=1, dest_reg=5, dest_valid=True)
        ),
    )
    for tag, value in zip(producer_tags, producer_values, strict=True):
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=value))
        await dut_if.step()
        dut_if.clear_cdb_write()
        for _ in range(6):
            await Timer(1, unit="ps")
            if dut_if.rob_entry_done(tag):
                break
            await dut_if.step()
        assert dut_if.rob_entry_done(tag)
        assert await dut_if.read_rob_entry_value(tag) == value

    consumer_tag = await dut_if.dispatch(
        AllocationRequest(pc=0x702C, dest_rf=1, dest_reg=6, dest_valid=True)
    )
    dut_if.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=False,
        src1_tag=producer_tags[0],
        src2_ready=False,
        src2_tag=producer_tags[1],
        src3_ready=False,
        src3_tag=producer_tags[2],
    )
    dut_if.set_fu_ready(RS_FP, True)
    await step_and_clear_dispatch(dut_if)
    assert int(dut.fp_pending_repair_capture_q.value)
    assert int(dut.fp_pending_repair_wait_q.value)

    for channel, tag in enumerate(producer_tags, start=1):
        dut_if.drive_dispatch_bypass(channel, tag)
    await Timer(1, unit="ps")
    assert int(dut.fp_repair_window_block.value)
    assert not int(dut.fp_dispatch_dequeue.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    await Timer(1, unit="ps")
    assert not int(dut.fp_pending_repair_wait_q.value)
    assert int(dut.fp_dispatch_dequeue.value)
    await dut_if.step()

    issue = None
    for _ in range(5):
        await Timer(1, unit="ps")
        candidate = dut_if.read_rs_issue_for(RS_FP)
        if candidate["valid"]:
            issue = candidate
            break
        await dut_if.step()
    assert issue is not None, "Split-routed FMA packet never issued"
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_values[0]
    assert issue["src2_value"] == producer_values[1]
    assert issue["src3_value"] == producer_values[2]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_alu_effective_packet_uses_idle_injection(dut: Any) -> None:
    """An idle ALU adapter exposes the complete slot-0 injection packet."""
    cocotb.log.info("=== Test: ALU Effective Packet Injection Source ===")
    dut_if = await setup_test(dut)

    tag = await dut_if.dispatch(AllocationRequest(pc=0x70F0))
    value = 0xA15C_A11E_CAFE_BEEF
    dut_if.drive_fu_complete(
        FU_ALU,
        tag=tag,
        value=value,
        exception=True,
        exc_cause=0x11,
        fp_flags=0x14,
    )
    await Timer(1, unit="ps")

    lane0, lane1 = read_cdb_lanes(dut)
    assert_cdb_packet(
        lane0,
        fu_type=FU_ALU,
        tag=tag,
        value=value,
        exception=True,
        exc_cause=0x11,
        fp_flags=0x14,
    )
    assert not lane1.valid
    assert int(dut.o_cdb_grant.value) == 1 << FU_ALU

    dut_if.clear_fu_complete(FU_ALU)
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_alu2_effective_packet_uses_idle_injection(dut: Any) -> None:
    """An idle ALU2 adapter exposes the complete slot-7 injection packet."""
    cocotb.log.info("=== Test: ALU2 Effective Packet Injection Source ===")
    dut_if = await setup_test(dut)

    tag = await dut_if.dispatch(AllocationRequest(pc=0x7100))
    value = 0xD15C_A11E_CAFE_BEEF
    dut_if.drive_fu_complete(
        FU_ALU2,
        tag=tag,
        value=value,
        exception=True,
        exc_cause=0x12,
        fp_flags=0x15,
    )
    await Timer(1, unit="ps")

    lane0, lane1 = read_cdb_lanes(dut)
    assert_cdb_packet(
        lane0,
        fu_type=FU_ALU2,
        tag=tag,
        value=value,
        exception=True,
        exc_cause=0x12,
        fp_flags=0x15,
    )
    assert not lane1.valid
    assert int(dut.o_cdb_grant.value) == 1 << FU_ALU2

    dut_if.clear_fu_complete(FU_ALU2)
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_alu2_effective_packet_uses_live_adapter(dut: Any) -> None:
    """A grantable second ADD reaches CDB directly through the live adapter."""
    cocotb.log.info("=== Test: ALU2 Effective Packet Live Source ===")
    dut_if = await setup_test(dut)
    expected = await dispatch_two_ready_adds(
        dut_if,
        pc_base=0x7200,
        operands=(
            (0x0000_0001_1020_3040, 0x0000_0002_0102_0304),
            (0x0000_0003_5060_7080, 0x0000_0004_0506_0708),
        ),
    )

    lane, cdb = await wait_for_alu2_cdb(dut_if)
    assert lane == 1, "ALU outranks a simultaneous ALU2 result"
    lane0 = read_cdb_lanes(dut)[0]
    assert {lane0.tag, cdb.tag} == set(expected)
    assert_cdb_packet(
        lane0,
        fu_type=FU_ALU,
        tag=lane0.tag,
        value=expected[lane0.tag],
    )
    assert_cdb_packet(
        cdb,
        fu_type=FU_ALU2,
        tag=cdb.tag,
        value=expected[cdb.tag],
    )
    assert int(dut.o_cdb_grant.value) & (1 << FU_ALU)
    assert int(dut.o_cdb_grant.value) & (1 << FU_ALU2)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_alu2_effective_packet_held_adapter_beats_injection(dut: Any) -> None:
    """A contended ALU2 result is held and wins over divergent slot-7 input."""
    cocotb.log.info("=== Test: ALU2 Effective Packet Held Source ===")
    dut_if = await setup_test(dut)

    # Park an incomplete entry at the ROB head so repeated blocker packets
    # cannot commit and turn into free-tag noise during the contention window.
    await dut_if.dispatch(AllocationRequest(pc=0x7300))
    mul_tag = await dut_if.dispatch(AllocationRequest(pc=0x7304))
    mem_tag = await dut_if.dispatch(AllocationRequest(pc=0x7308))
    dut_if.drive_fu_complete(FU_MUL, tag=mul_tag, value=0x1111)
    dut_if.drive_fu_complete(FU_MEM, tag=mem_tag, value=0x2222)

    expected = await dispatch_two_ready_adds(
        dut_if,
        pc_base=0x7310,
        operands=(
            (0x0000_1111_1111_2222, 0x0000_2222_0101_0202),
            (0x0000_3333_3333_4444, 0x0000_4444_0303_0404),
        ),
    )

    # MUL and MEM occupy both lanes. Wait until both INT entries have left the RS;
    # their ungranted ALU/ALU2 completions are then resident in the adapters.
    for _ in range(8):
        await Timer(1, unit="ps")
        assert all(cdb.fu_type != FU_ALU2 for cdb in read_cdb_lanes(dut))
        if dut_if.rs_count_for(RS_INT) == 0:
            break
        await dut_if.step()
    else:
        raise TimeoutError("dual ADDs did not leave INT_RS under CDB contention")

    assert not (int(dut.o_cdb_grant.value) & (1 << FU_ALU2))
    await dut_if.step()

    # Make every injection field disagree with a normal ADD result. The
    # adapter-held packet must remain the effective slot-7 request.
    injected_value = 0xFEED_FACE_DEAD_BEEF
    dut_if.drive_fu_complete(
        FU_ALU2,
        tag=0x1F,
        value=injected_value,
        exception=True,
        exc_cause=0x1B,
        fp_flags=0x1D,
    )
    dut_if.clear_fu_complete(FU_MUL)
    dut_if.clear_fu_complete(FU_MEM)
    await Timer(1, unit="ps")

    lane, cdb = await wait_for_alu2_cdb(dut_if, max_cycles=1)
    assert lane == 1, "held ALU outranks held ALU2"
    lane0 = read_cdb_lanes(dut)[0]
    assert {lane0.tag, cdb.tag} == set(expected)
    assert_cdb_packet(
        lane0,
        fu_type=FU_ALU,
        tag=lane0.tag,
        value=expected[lane0.tag],
    )
    assert cdb.tag != 0x1F
    assert cdb.value != injected_value
    assert_cdb_packet(
        cdb,
        fu_type=FU_ALU2,
        tag=cdb.tag,
        value=expected[cdb.tag],
    )
    assert int(dut.o_cdb_grant.value) & (1 << FU_ALU2)

    dut_if.clear_fu_complete(FU_ALU2)
    cocotb.log.info("=== Test Passed ===")


def cdb_lane_packets(dut: Any) -> set[tuple[int, int, int]]:
    """Check each CDB lane before making an order-independent comparison."""
    packets = [
        (cdb.fu_type, cdb.tag, cdb.value) for cdb in read_cdb_lanes(dut) if cdb.valid
    ]
    unique = set(packets)
    assert len(unique) == len(packets), f"duplicate packet on both CDB lanes: {packets}"
    return unique


async def run_port0_behind_held_alu_result(
    dut: Any, *, second_is_jalr: bool, second_loses: bool
) -> None:
    """Hold port 0's first result behind MUL and MEM, then present its next op.

    Port 0 issues A and then B on consecutive cycles. A presents while MUL and
    MEM take both lanes, so the ALU adapter holds it. In the next cycle port 0
    presents B through the idle ALU2 adapter, unless B is a JALR, which waits
    for A's grant and then presents through the ALU adapter. With
    second_loses, MUL and MEM also take both lanes from A and B in B's cycle,
    and the ALU2 adapter holds B.
    """
    dut_if = await setup_test(dut)

    # Park an incomplete entry at the ROB head so the blockers cannot retire.
    await dut_if.dispatch(AllocationRequest(pc=0x7300))
    mul_tag = await dut_if.dispatch(AllocationRequest(pc=0x7304))
    mem_tag = await dut_if.dispatch(AllocationRequest(pc=0x7308))
    a_tag = await dut_if.dispatch(AllocationRequest(pc=0x7310))
    b_tag = await dut_if.dispatch(
        AllocationRequest(
            pc=0x7314,
            is_branch=second_is_jalr,
            is_jalr=second_is_jalr,
            predicted_taken=second_is_jalr,
            predicted_target=0x9000 if second_is_jalr else 0,
        )
    )
    a_value = (0x0000_1111_0000_0001 + 0x0000_2222_0000_0002) & MASK_XLEN
    b_link = 0x7318
    b_value = (
        jalr_link(b_link)
        if second_is_jalr
        else (0x0000_3333_0000_0003 + 0x4) & MASK_XLEN
    )
    dut_if.set_fu_ready(RS_INT, True)

    # A enters INT_RS; port 0 selects it in the next cycle.
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=a_tag,
        op=0,
        src1_ready=True,
        src1_value=0x0000_1111_0000_0001,
        src2_ready=True,
        src2_value=0x0000_2222_0000_0002,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)

    # B enters INT_RS while port 0 selects A.
    b_payload: dict[str, Any] = {
        "rob_tag": b_tag,
        "src1_ready": True,
        "src2_ready": True,
        "src3_ready": True,
    }
    if second_is_jalr:
        b_payload.update(
            op=OP_JALR,
            src1_value=0x9000,
            imm=b_link,
            predicted_taken=True,
            predicted_target=0x9000,
            predicted_target_ok=True,
            pc=0x7314,
            link_addr=b_link,
            **jalr_link_operand(b_link),
        )
    else:
        b_payload.update(op=0, src1_value=0x0000_3333_0000_0003, src2_value=0x4)
    dut_if.drive_split_rs_dispatch(RS_INT, **b_payload)
    await step_and_clear_dispatch(dut_if)

    # A presents on port 0 and loses to MUL and MEM; port 0 selects B.
    dut_if.drive_fu_complete(FU_MUL, tag=mul_tag, value=0x1111)
    dut_if.drive_fu_complete(FU_MEM, tag=mem_tag, value=0x2222)
    await Timer(1, unit="ps")
    issue = dut_if.read_rs_issue()
    assert issue["valid"] and issue["rob_tag"] == a_tag
    assert not (int(dut.o_cdb_grant.value) & (1 << FU_ALU))
    await dut_if.step()
    if not second_loses:
        dut_if.clear_fu_complete(FU_MUL)
        dut_if.clear_fu_complete(FU_MEM)
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value)

    if second_is_jalr:
        # The JALR stays in stage 2 until the ALU adapter is free.
        assert not int(dut.int_rs_fu_ready.value)
        assert cdb_lane_packets(dut) == {(FU_ALU, a_tag, a_value)}
        await dut_if.step()
        await Timer(1, unit="ps")
        assert cdb_lane_packets(dut) == {(FU_ALU, b_tag, b_value)}
    elif second_loses:
        # B passes through the ALU2 adapter, loses with A, and waits there.
        assert int(dut.int_rs_fu_ready.value)
        assert not (int(dut.o_cdb_grant.value) & ((1 << FU_ALU) | (1 << FU_ALU2)))
        await dut_if.step()
        dut_if.clear_fu_complete(FU_MUL)
        dut_if.clear_fu_complete(FU_MEM)
        await Timer(1, unit="ps")
        assert int(dut.alu2_adapter_result_pending.value)
        assert cdb_lane_packets(dut) == {
            (FU_ALU, a_tag, a_value),
            (FU_ALU2, b_tag, b_value),
        }
    else:
        # B passes through the idle ALU2 adapter while A keeps the ALU slot.
        assert int(dut.int_rs_fu_ready.value)
        assert cdb_lane_packets(dut) == {
            (FU_ALU, a_tag, a_value),
            (FU_ALU2, b_tag, b_value),
        }

    for _ in range(3):
        await dut_if.step()
    assert dut_if.rob_entry_done(a_tag)
    assert dut_if.rob_entry_done(b_tag)
    assert await dut_if.read_rob_entry_value(a_tag) == a_value
    assert await dut_if.read_rob_entry_value(b_tag) == b_value
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_port0_passes_through_alu2_while_alu_holds(dut: Any) -> None:
    """Port 0's next result uses the idle ALU2 adapter while the ALU adapter holds."""
    await run_port0_behind_held_alu_result(
        dut, second_is_jalr=False, second_loses=False
    )


@cocotb.test()
async def test_port0_pass_through_result_waits_in_alu2(dut: Any) -> None:
    """A passed-through port-0 result that loses waits in the ALU2 adapter."""
    await run_port0_behind_held_alu_result(dut, second_is_jalr=False, second_loses=True)


@cocotb.test()
async def test_port0_jalr_waits_for_held_alu_result(dut: Any) -> None:
    """A JALR in port 0's stage 2 waits for the held ALU result, then uses ALU."""
    await run_port0_behind_held_alu_result(dut, second_is_jalr=True, second_loses=False)


async def check_held_jalr_link(
    dut: Any, contended_cycles: int, *, jalr_at_head_next: bool = False
) -> None:
    """Hold a JALR's link behind MUL and MEM and check the JALR waits for it.

    The branch update marks a JALR done while its link still has to reach the
    CDB. With the ROB full behind the JALR and MUL and MEM taking both lanes,
    the link waits in the ALU adapter. If the JALR retired meanwhile, its tag
    would be reallocated and the late link broadcast would complete the new
    entry: in the drain window after three contended cycles, silently after
    more. With jalr_at_head_next, two-wide commit is enabled and the JALR sits
    at head+1 behind a done entry, at the tag wrap (head 31, JALR 0), so the
    slot-2 gate decides.
    """
    dut_if = await setup_test(dut)
    dut_if.set_fu_ready(RS_INT, False)

    head_entry_tag: int | None = None
    if jalr_at_head_next:
        dut_if.set_widen_commit_ok(True)
        # Retire 31 entries so that the head reaches the last tag.
        for index in range(31):
            tag = await dut_if.dispatch(AllocationRequest(pc=0x6000 + 4 * index))
            dut_if.drive_fu_complete(FU_MUL, tag=tag, value=index)
            await dut_if.step()
            dut_if.clear_fu_complete(FU_MUL)
        for _ in range(4):
            await dut_if.step()
        assert dut_if.rob_empty and dut_if.head_tag == 31
        # A done entry at the head, held by commit hold until the JALR's
        # link is held, so that the JALR is head+1 when both are done.
        dut_if.set_commit_hold(True)
        head_entry_tag = await dut_if.dispatch(AllocationRequest(pc=0x7FFC))
        dut_if.drive_fu_complete(FU_MUL, tag=head_entry_tag, value=0x55)
        await dut_if.step()
        dut_if.clear_fu_complete(FU_MUL)

    jalr_pc = 0x8000
    target = 0x9000
    link = jalr_pc + 4
    jalr_tag = await dut_if.dispatch(
        AllocationRequest(
            pc=jalr_pc,
            is_branch=True,
            is_jalr=True,
            predicted_taken=True,
            predicted_target=target,
            dest_valid=True,
            dest_reg=1,
        )
    )
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=jalr_tag,
        op=OP_JALR,
        src1_ready=True,
        src1_value=target,
        src2_ready=True,
        src3_ready=True,
        imm=link,
        predicted_taken=True,
        predicted_target=target,
        predicted_target_ok=True,
        pc=jalr_pc,
        link_addr=link,
        **jalr_link_operand(link),
    )
    await step_and_clear_dispatch(dut_if)

    # Fill the ROB behind the JALR with entries that only complete when a
    # test-injected MUL or MEM packet names them.
    younger: list[int] = []
    while not dut_if.rob_full:
        younger.append(
            await dut_if.dispatch(
                AllocationRequest(pc=jalr_pc + 0x100 + 4 * len(younger))
            )
        )
    expected_head = head_entry_tag if head_entry_tag is not None else jalr_tag
    assert dut_if.head_tag == expected_head

    # Port 0 selects the JALR, then presents it.
    dut_if.set_fu_ready(RS_INT, True)
    for _ in range(8):
        await dut_if.step()
        issue = dut_if.read_rs_issue()
        if issue["valid"] and issue["rob_tag"] == jalr_tag:
            break
    else:
        raise TimeoutError("JALR did not reach INT RS port 0")

    # Resolve the JALR as predicted in its presentation cycle, as
    # branch_resolution does, while MUL and MEM take both lanes for several
    # cycles. A new ROB request waits for room the whole time.
    dut_if.drive_branch_update(BranchUpdate(tag=jalr_tag, taken=True, target=target))
    lane_tags = iter(younger)
    reused_tag_cycle: int | None = None
    link_grant_cycle: int | None = None
    jalr_commit_cycle: int | None = None
    held_link_committed = False
    for cycle in range(contended_cycles + 12):
        if cycle < contended_cycles:
            dut_if.drive_fu_complete(FU_MUL, tag=next(lane_tags), value=0x1111)
            dut_if.drive_fu_complete(FU_MEM, tag=next(lane_tags), value=0x2222)
        else:
            dut_if.clear_fu_complete(FU_MUL)
            dut_if.clear_fu_complete(FU_MEM)
        # Dispatch requests allocation only while the ROB reports room.
        rob_has_room = not int(dut.o_rob_full.value)
        if reused_tag_cycle is None and rob_has_room:
            dut_if.drive_alloc_request(AllocationRequest(pc=0xA000))
        else:
            dut_if.clear_alloc_request()
        await Timer(1, unit="ps")
        if cycle == 0:
            assert not (int(dut.o_cdb_grant.value) & (1 << FU_ALU)), (
                "MUL and MEM should take both lanes from the JALR link"
            )
        held = (
            bool(int(dut.alu_adapter_result_pending.value))
            and (
                int(dut.alu_adapter_to_arbiter.value)
                >> (len(dut.alu_adapter_to_arbiter) - 6)
            )
            & 0x1F
            == jalr_tag
        )
        if held and int(dut.o_cdb_grant.value) & (1 << FU_ALU):
            link_grant_cycle = cycle
        for read in (dut_if.read_commit, dut_if.read_commit_2):
            commit = read()
            if commit["valid"] and commit["tag"] == jalr_tag:
                jalr_commit_cycle = cycle
                if held:
                    held_link_committed = True
        if reused_tag_cycle is None and rob_has_room:
            alloc_ready, alloc_tag, _ = dut_if.read_alloc_response()
            if alloc_ready and alloc_tag == jalr_tag:
                reused_tag_cycle = cycle
        await dut_if.step()
        if cycle == 0:
            dut_if.clear_branch_update()
            # Both the head entry and the JALR are done from here on.
            dut_if.set_commit_hold(False)
        dut_if.clear_alloc_request()

    reused_done = reused_tag_cycle is not None and dut_if.rob_entry_done(jalr_tag)
    reused_value = await dut_if.read_rob_entry_value(jalr_tag) if reused_done else None
    cocotb.log.info(
        f"link granted in cycle {link_grant_cycle}; JALR retired in cycle "
        f"{jalr_commit_cycle} (while held: {held_link_committed}); tag {jalr_tag} "
        f"reused in cycle {reused_tag_cycle}; reused entry done: {reused_done}; value: "
        f"{reused_value if reused_value is None else hex(reused_value)} (link {link:#x})"
    )
    assert not held_link_committed, (
        "JALR retired while its link was held in the ALU adapter"
    )
    assert link_grant_cycle is not None, "the held link was never granted"
    assert jalr_commit_cycle is not None, "the JALR never retired"
    assert jalr_commit_cycle > link_grant_cycle
    assert reused_tag_cycle is not None, "the JALR's tag was never reallocated"
    assert not dut_if.rob_entry_done(jalr_tag), (
        "the JALR's late link broadcast completed the entry that reused its tag"
    )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_held_jalr_link_six_cycles(dut: Any) -> None:
    """A JALR waits for a link that MUL and MEM hold for six cycles."""
    await check_held_jalr_link(dut, contended_cycles=6)


@cocotb.test()
async def test_held_jalr_link_three_cycles(dut: Any) -> None:
    """A JALR waits for a link that MUL and MEM hold for three cycles."""
    await check_held_jalr_link(dut, contended_cycles=3)


@cocotb.test()
async def test_held_jalr_link_at_head_next(dut: Any) -> None:
    """Two-wide commit does not retire a JALR at head+1 while its link is held."""
    await check_held_jalr_link(dut, contended_cycles=4, jalr_at_head_next=True)


@cocotb.test()
async def test_split_payload_and_live_counters(dut: Any) -> None:
    """Check both payload muxes and the positive control for disabled profiling."""
    await check_wrapper_ports(await setup_test(dut), split=True, enabled=True)


@cocotb.test()
async def test_alu2_two_entry_buffer_fill_b2b_and_drain(dut: Any) -> None:
    """ALU2 absorbs a second port-1 writer while holding one result and wakes a B2B consumer."""
    dut_if = await setup_test(dut)
    dut_if.set_commit_hold(True)
    dut_if.set_fu_ready(RS_INT, False)

    # Allocate tags for: 2 MUL/MEM blockers per cycle, 2 ALU/ALU2 pair 1, 2 ALU/ALU2 pair 2,
    # and a dependent consumer of the second ALU2 result.
    mul_tags = [
        await dut_if.dispatch(AllocationRequest(pc=0x1000 + 4 * i)) for i in range(4)
    ]
    mem_tags = [
        await dut_if.dispatch(AllocationRequest(pc=0x1100 + 4 * i)) for i in range(4)
    ]
    a0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2000))
    b0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2004))
    b1_tag = await dut_if.dispatch(AllocationRequest(pc=0x2008))
    dep_tag = await dut_if.dispatch(AllocationRequest(pc=0x200C))

    # Dispatch a0 (ALU0) and b0 (ALU2) so both issue together while MUL+MEM take both CDB lanes.
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=a0_tag,
        op=0,
        src1_ready=True,
        src1_value=0x1000,
        src2_ready=True,
        src2_value=0x11,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=b0_tag,
        op=0,
        src1_ready=True,
        src1_value=0x2000,
        src2_ready=True,
        src2_value=0x22,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)
    # b1 waits in INT_RS to refill port 1 as soon as b0 issues; dep depends on b1.
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=b1_tag,
        op=0,
        src1_ready=True,
        src1_value=0x3000,
        src2_ready=True,
        src2_value=0x33,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)
    dut_if.drive_split_rs_dispatch(
        RS_INT,
        rob_tag=dep_tag,
        op=0,
        src1_ready=False,
        src1_tag=b1_tag,
        src2_ready=True,
        src2_value=0x0100,
        src3_ready=True,
    )
    await step_and_clear_dispatch(dut_if)

    # Enable INT issue while MUL and MEM occupy both CDB lanes for two cycles:
    # cycle 0: a0 + b0 issue, both lose -> alu_adapter holds a0, alu2_adapter occ=1 (holds b0),
    #          b1 loads into stage2b because alu2_adapter_full is still 0.
    # cycle 1: MUL + MEM block again; port 1 issues b1 into alu2_adapter slot1 (occ=2 -> full=1!)
    #          while dep wakes up via port-1 B2B!
    dut_if.set_fu_ready(RS_INT, True)
    saw_occ1_ready = False
    saw_occ2_full = False
    b1_cdb_delivered = False
    dep_issued_before_b1_cdb = False
    cdb_counts: Counter[int] = Counter()
    tracked_tags = {a0_tag, b0_tag, b1_tag, dep_tag}

    def sample_cycle() -> None:
        nonlocal b1_cdb_delivered, dep_issued_before_b1_cdb
        for cdb in read_cdb_lanes(dut):
            if cdb.valid and cdb.tag in tracked_tags:
                cdb_counts[cdb.tag] += 1
        if (
            int(dut.int_rs_issue_cdb_valid.value)
            and int(dut.int_rs_issue_cdb_tag.value) == b1_tag
        ) or (
            int(dut.int_rs_issue_cdb_2_valid.value)
            and int(dut.int_rs_issue_cdb_2_tag.value) == b1_tag
        ):
            b1_cdb_delivered = True
        p0_out = unpack_fu_complete(int(dut.alu_shim_out.value))
        p1_out = unpack_fu_complete(int(dut.alu2_shim_out.value))
        if not b1_cdb_delivered and (
            (p0_out.valid and p0_out.tag == dep_tag)
            or (p1_out.valid and p1_out.tag == dep_tag)
        ):
            dep_issued_before_b1_cdb = True

    for cyc in range(4):
        if cyc < 3:
            dut_if.drive_fu_complete(FU_MUL, tag=mul_tags[cyc], value=0x5000 + cyc)
            dut_if.drive_fu_complete(FU_MEM, tag=mem_tags[cyc], value=0x6000 + cyc)
        else:
            dut_if.clear_fu_complete(FU_MUL)
            dut_if.clear_fu_complete(FU_MEM)
        await Timer(1, unit="ps")
        sample_cycle()
        if int(dut.alu2_adapter_result_pending.value) and not int(
            dut.alu2_adapter_full.value
        ):
            assert int(dut.int_rs_fu_ready_2.value), (
                "port 1 must remain ready at ALU2 occupancy 1"
            )
            saw_occ1_ready = True
        if int(dut.alu2_adapter_full.value):
            staged = int(dut.int_rs_issue_2_staged.value)
            assert int(dut.int_rs_fu_ready_2.value) == 1 - staged
            assert not unpack_fu_complete(int(dut.alu2_adapter_in.value)).valid
            saw_occ2_full = True
        await dut_if.step()

    dut_if.clear_fu_complete(FU_MUL)
    dut_if.clear_fu_complete(FU_MEM)
    for _ in range(10):
        await Timer(1, unit="ps")
        sample_cycle()
        await dut_if.step()

    assert saw_occ1_ready, "never observed ALU2 occupancy 1 with port 1 ready"
    assert saw_occ2_full, "never observed ALU2 occupancy 2 (buffer full)"
    assert b1_cdb_delivered, "b1 never reached INT RS on the registered CDB by drain"
    assert dep_issued_before_b1_cdb, (
        "dependent op did not issue via back-to-back wakeup before registered b1 delivery"
    )
    for tag, exp in (
        (a0_tag, 0x1011),
        (b0_tag, 0x2022),
        (b1_tag, 0x3033),
        (dep_tag, 0x3133),
    ):
        assert cdb_counts[tag] == 1, (
            f"ROB tag {tag} broadcast {cdb_counts[tag]} times (expected 1)"
        )
        assert dut_if.rob_entry_done(tag), f"ROB tag {tag} did not complete"
        got = await dut_if.read_rob_entry_value(tag)
        assert got == exp, f"ROB tag {tag}: got {got:#x}, expected {exp:#x}"
    cocotb.log.info("=== ALU2 two-entry fill, B2B wakeup, and drain passed ===")


@cocotb.test()
async def test_alu2_two_entry_partial_flush_slot_matrix(dut: Any) -> None:
    """Check all four kill masks and both arrival orders of wrapped faults."""
    for mode in (
        "kill_slot1_only",
        "kill_slot0_only",
        "kill_both",
        "keep_both",
        "keep_fault",
        "promote_fault",
    ):
        dut_if = await setup_test(dut)
        faults = mode in ("keep_fault", "promote_fault")
        if faults:
            # Put the branch at 31 after twelve blockers and two older ALU operations.
            for index in range(17):
                tag = await dut_if.dispatch(AllocationRequest(pc=0x4000 + 4 * index))
                dut_if.drive_fu_complete(FU_MUL, tag=tag, value=index)
                await dut_if.step()
                dut_if.clear_fu_complete(FU_MUL)
            for _ in range(4):
                await dut_if.step()
            assert dut_if.rob_empty and dut_if.head_tag == 17
        dut_if.set_commit_hold(True)
        dut_if.set_fu_ready(RS_INT, False)

        mul_tags = [
            await dut_if.dispatch(AllocationRequest(pc=0x1000 + 4 * i))
            for i in range(6)
        ]
        mem_tags = [
            await dut_if.dispatch(AllocationRequest(pc=0x1100 + 4 * i))
            for i in range(6)
        ]

        # Build ROB order around a checkpointed branch to test every kill mask:
        # For kill_slot0_only, give the younger op ready operands first so it
        # enters slot0 before the older op (which waits 1 cycle) enters slot1.
        cp_id = int(dut.o_checkpoint_alloc_id.value)
        if mode in ("kill_slot1_only", "keep_fault"):
            a0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2000))
            s0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2004))
            br_tag = await dut_if.dispatch(
                AllocationRequest(pc=0x2008, is_branch=True), checkpoint_save=True
            )
            s1_tag = await dut_if.dispatch(AllocationRequest(pc=0x200C))
            exp_survive = {a0_tag: 0x1001, s0_tag: 0x2002}
            exp_killed = {s1_tag}
        elif mode in ("kill_slot0_only", "promote_fault"):
            a0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2000))
            s1_tag = await dut_if.dispatch(AllocationRequest(pc=0x2004))
            br_tag = await dut_if.dispatch(
                AllocationRequest(pc=0x2008, is_branch=True), checkpoint_save=True
            )
            s0_tag = await dut_if.dispatch(AllocationRequest(pc=0x200C))
            exp_survive = {a0_tag: 0x1001, s1_tag: 0x3003}
            exp_killed = {s0_tag}
        elif mode == "kill_both":
            a0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2000))
            br_tag = await dut_if.dispatch(
                AllocationRequest(pc=0x2004, is_branch=True), checkpoint_save=True
            )
            s0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2008))
            s1_tag = await dut_if.dispatch(AllocationRequest(pc=0x200C))
            exp_survive = {a0_tag: 0x1001}
            exp_killed = {s0_tag, s1_tag}
        else:
            a0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2000))
            s0_tag = await dut_if.dispatch(AllocationRequest(pc=0x2004))
            s1_tag = await dut_if.dispatch(AllocationRequest(pc=0x2008))
            br_tag = await dut_if.dispatch(
                AllocationRequest(pc=0x200C, is_branch=True), checkpoint_save=True
            )
            exp_survive = {a0_tag: 0x1001, s0_tag: 0x2002, s1_tag: 0x3003}
            exp_killed = set()

        if faults:
            assert br_tag == 31 and {s0_tag, s1_tag} == {30, 0}
            # The two faults have different causes and fault addresses.
            # Tag 30 survives in either arrival order.
            cause, address = (1, 0x2006) if s0_tag == 30 else (12, 0x2004)
            exp_survive[30] = address

        # Dispatch a0 (ALU0) and s0 (ALU2 slot0) ready immediately; dispatch s1
        # one cycle later (after s0 enters stage2b) so s0 is guaranteed to enter
        # slot0 and s1 enters slot1 even when s0 is younger than s1.
        for tag, base in ((a0_tag, 0x1000), (s0_tag, 0x2000)):
            dut_if.drive_split_rs_dispatch(
                RS_INT,
                rob_tag=tag,
                op=instr_op_value("FETCH_FAULT") if faults and tag == s0_tag else 0,
                imm=0x2006 if tag == 30 else 0x200E,
                src1_ready=True,
                src1_value=base,
                src2_ready=True,
                src2_value=1 if tag == a0_tag else 2,
                src3_ready=True,
            )
            await step_and_clear_dispatch(dut_if)

        # Let a0 and s0 move into stage2 / stage2b, while MUL+MEM block CDB.
        dut_if.set_fu_ready(RS_INT, True)
        dut_if.drive_fu_complete(FU_MUL, tag=mul_tags[0], value=0x7000)
        dut_if.drive_fu_complete(FU_MEM, tag=mem_tags[0], value=0x8000)
        await dut_if.step()

        # Now dispatch s1 ready; it loads into stage2b as s0 issues into slot0.
        dut_if.drive_split_rs_dispatch(
            RS_INT,
            rob_tag=s1_tag,
            op=instr_op_value("FETCH_PAGE_FAULT") if faults else 0,
            imm=0x2004 if s1_tag == 30 else 0x200C,
            src1_ready=True,
            src1_value=0x3000,
            src2_ready=True,
            src2_value=3,
            src3_ready=True,
        )
        dut_if.drive_fu_complete(FU_MUL, tag=mul_tags[1], value=0x7001)
        dut_if.drive_fu_complete(FU_MEM, tag=mem_tags[1], value=0x8001)
        await dut_if.step()
        dut_if.clear_split_rs_dispatch()

        # Wait until alu2_adapter_full == 1 (slot0=s0, slot1=s1) while MUL+MEM block.
        for cyc in range(2, 6):
            dut_if.drive_fu_complete(FU_MUL, tag=mul_tags[cyc], value=0x7000 + cyc)
            dut_if.drive_fu_complete(FU_MEM, tag=mem_tags[cyc], value=0x8000 + cyc)
            await Timer(1, unit="ps")
            if int(dut.alu2_adapter_full.value):
                break
            await dut_if.step()
        assert int(dut.alu2_adapter_full.value), f"[{mode}] ALU2 did not reach full=1"
        front_pkt = unpack_fu_complete(int(dut.u_alu2_adapter.held_result.value))
        back_pkt = unpack_fu_complete(int(dut.u_alu2_adapter.slot1_result.value))
        assert front_pkt.tag == s0_tag and back_pkt.tag == s1_tag, (
            f"[{mode}] unexpected slot order before flush: "
            f"front={front_pkt.tag} (exp {s0_tag}), back={back_pkt.tag} (exp {s1_tag})"
        )

        if faults:
            assert front_pkt.exception and front_pkt.exc_cause == 1
            assert back_pkt.exception and back_pkt.exc_cause == 12

        # Keep both lanes occupied through the cut for the fault cases.
        if not faults:
            dut_if.clear_all_fu_completes()
        dut_if.drive_branch_update(
            BranchUpdate(tag=br_tag, taken=True, target=0x9000, mispredicted=True)
        )
        dut.i_flush_en.value = 1
        dut.i_flush_tag.value = br_tag
        dut.i_early_recovery_flush.value = 1
        dut_if.drive_checkpoint_restore(cp_id)
        if faults:
            await Timer(1, unit="ps")
            grants = {p.tag for p in read_cdb_lanes(dut) if p.valid}
            assert grants == {mul_tags[cyc], mem_tags[cyc]}, grants
        await dut_if.step()
        dut_if.clear_all_fu_completes()
        dut_if.clear_branch_update()
        dut_if.clear_flush_en()
        dut.i_early_recovery_flush.value = 0
        dut_if.clear_checkpoint_restore()

        if faults:
            await Timer(1, unit="ps")
            grants = {p.tag for p in read_cdb_lanes(dut) if p.valid}
            assert grants.isdisjoint(exp_killed), grants
            survivors = [p for p in read_cdb_lanes(dut) if p.valid and p.tag == 30]
            assert len(survivors) == 1, survivors
            assert_cdb_packet(
                survivors[0],
                fu_type=FU_ALU2,
                tag=30,
                value=address,
                exception=True,
                exc_cause=cause,
            )
            # Allocate tag 0 again before the old fault can affect it.
            assert await dut_if.dispatch(AllocationRequest(pc=0x9000)) == 0

        # Drain remaining valid entries and verify zero stale broadcasts of killed tags.
        for _ in range(8):
            await Timer(1, unit="ps")
            for _fu, tag, _val in cdb_lane_packets(dut):
                assert not faults or tag != 30, f"[{mode}] duplicate fault"
                assert tag not in exp_killed, (
                    f"[{mode}] killed tag {tag} broadcast on CDB!"
                )
            await dut_if.step()

        for tag, exp_val in exp_survive.items():
            assert dut_if.rob_entry_done(tag), f"[{mode}] surviving tag {tag} not done"
            got = await dut_if.read_rob_entry_value(tag)
            assert got == exp_val, f"[{mode}] tag {tag}: got {got:#x}, exp {exp_val:#x}"
        if faults:
            assert not dut_if.rob_entry_done(0)
            # Finish any unused blockers, then let the oldest fault reach
            # the trap port. The wrong-path fault must never take its place.
            for m, n in zip(mul_tags, mem_tags, strict=True):
                for tag, port in ((m, FU_MUL), (n, FU_MEM)):
                    if not dut_if.rob_entry_done(tag):
                        dut_if.drive_fu_complete(port, tag=tag, value=tag)
                await dut_if.step()
                dut_if.clear_all_fu_completes()
            dut_if.set_commit_hold(False)
            for _ in range(20):
                await Timer(1, unit="ps")
                if dut.o_trap_pending.value:
                    break
                await dut_if.step()
            assert dut.o_trap_pending.value and dut_if.head_tag == 30
            assert int(dut.o_trap_pc.value) == 0x2004
            assert int(dut.o_trap_cause.value) == cause
            assert int(dut.o_trap_value.value) == address
            dut.i_trap_taken.value = 1
            await dut_if.step()
            dut.i_trap_taken.value = 0
            dut_if.drive_flush_all()
            await dut_if.step()
            dut_if.clear_flush_all()
            await Timer(1, unit="ps")
            assert await dut_if.dispatch(AllocationRequest(pc=0xA000)) == 30
            assert not dut_if.rob_entry_done(30) and not dut.o_trap_pending.value
            dut_if.drive_fu_complete(FU_MUL, tag=30, value=123)
            await dut_if.step()
            dut_if.clear_all_fu_completes()
            for _ in range(4):
                await dut_if.step()
                assert not dut.o_trap_pending.value
            assert dut_if.rob_empty
        cocotb.log.info(f"[{mode}] passed")


@cocotb.test()
async def test_split_fast_fp_forward_wake(dut: Any) -> None:
    """Verify fast-pipe tail forwarding in tomasulo_wrapper.

    Covers +2 launch on src1/2/3, repeated source tags, two waiting rows,
    held winner, integer-dest FMV round trip, and +5 FMA/fast collision.
    """
    iface = await setup_test(dut)
    iface.set_commit_hold(True)

    dp_pos1 = 0x3FF0_0000_0000_0000
    dp_neg1 = 0xBFF0_0000_0000_0000
    dp_half = 0x3FE0_0000_0000_0000
    dp_pos2 = 0x4000_0000_0000_0000
    dp_pos3 = 0x4008_0000_0000_0000
    dp_neg3 = 0xC008_0000_0000_0000
    dp_neg2 = 0xC000_0000_0000_0000
    dp_zero = 0x0000_0000_0000_0000

    async def alloc_fp(dest_rf: int = 1, dest_reg: int = 1) -> int:
        return await iface.dispatch(
            AllocationRequest(
                rs_type=RS_FP,
                is_fp_instruction=True,
                has_fp_flags=True,
                dest_valid=True,
                dest_rf=dest_rf,
                dest_reg=dest_reg,
            )
        )

    # -------------------------------------------------------------------------
    # 1. Dependent chain exercising src1, src2, src3 fast forwarding (+2 each)
    #    followed by unchanged +7 arithmetic forwarding.
    # -------------------------------------------------------------------------
    dut.i_fp_rs_fu_ready.value = 0
    t_p = await alloc_fp(1, 1)
    t_c1 = await alloc_fp(1, 2)
    t_c2 = await alloc_fp(1, 3)
    t_c3 = await alloc_fp(1, 4)
    t_c4 = await alloc_fp(1, 5)

    dispatches = [
        # P: FSGNJN.D(+1.0, +1.0) -> -1.0
        dict(
            rob_tag=t_p,
            op=instr_op_value("FSGNJN_D"),
            src1_ready=True,
            src1_value=dp_pos1,
            src2_ready=True,
            src2_value=dp_pos1,
            src3_ready=True,
        ),
        # C1: FMIN.D(src1=P, src2=+0.5) -> -1.0 (src1 forward)
        dict(
            rob_tag=t_c1,
            op=instr_op_value("FMIN_D"),
            src1_ready=False,
            src1_tag=t_p,
            src2_ready=True,
            src2_value=dp_half,
            src3_ready=True,
        ),
        # C2: FSGNJX.D(src1=+3.0, src2=C1) -> -3.0 (src2 forward)
        dict(
            rob_tag=t_c2,
            op=instr_op_value("FSGNJX_D"),
            src1_ready=True,
            src1_value=dp_pos3,
            src2_ready=False,
            src2_tag=t_c1,
            src3_ready=True,
        ),
        # C3: FMADD.D(src1=+1.0, src2=+2.0, src3=C2) -> -1.0 (src3 forward)
        dict(
            rob_tag=t_c3,
            op=instr_op_value("FMADD_D"),
            src1_ready=True,
            src1_value=dp_pos1,
            src2_ready=True,
            src2_value=dp_pos2,
            src3_ready=False,
            src3_tag=t_c2,
        ),
        # C4: FADD.D(src1=C3, src2=+1.0) -> +0.0 (arithmetic +7 forward)
        dict(
            rob_tag=t_c4,
            op=instr_op_value("FADD_D"),
            src1_ready=False,
            src1_tag=t_c3,
            src2_ready=True,
            src2_value=dp_pos1,
            src3_ready=True,
        ),
    ]
    for pkt in dispatches:
        iface.drive_split_rs_dispatch(RS_FP, **pkt)
        await step_and_clear_dispatch(iface)
        # Allow the 1-entry FP pending buffer (and repair cycle) to drain into FP_RS.
        await iface.step()
    await iface.step()

    dut.i_fp_rs_fu_ready.value = 1
    issue_cycle: dict[int, int] = {}
    issue_srcs: dict[int, tuple[int, int, int]] = {}
    cdb_vals: dict[int, int] = {}
    for cyc in range(30):
        await Timer(1, unit="ps")
        iss = iface.read_rs_issue_for(RS_FP)
        if iss["valid"]:
            issue_cycle[iss["rob_tag"]] = cyc
            issue_srcs[iss["rob_tag"]] = (
                iss["src1_value"],
                iss["src2_value"],
                iss["src3_value"],
            )
        for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            pkt_c = unpack_cdb_broadcast(int(sig.value))
            if pkt_c.valid:
                cdb_vals[pkt_c.tag] = pkt_c.value
        await iface.step()
        if all(t in cdb_vals for t in (t_p, t_c1, t_c2, t_c3, t_c4)):
            break

    assert issue_cycle[t_c1] - issue_cycle[t_p] == 2, issue_cycle
    assert issue_cycle[t_c2] - issue_cycle[t_c1] == 2, issue_cycle
    assert issue_cycle[t_c3] - issue_cycle[t_c2] == 2, issue_cycle
    assert issue_cycle[t_c4] - issue_cycle[t_c3] == 7, issue_cycle
    assert issue_srcs[t_c1][0] == dp_neg1
    assert issue_srcs[t_c2][1] == dp_neg1
    assert issue_srcs[t_c3][2] == dp_neg3
    assert issue_srcs[t_c4][0] == dp_neg1
    assert cdb_vals[t_p] == dp_neg1
    assert cdb_vals[t_c1] == dp_neg1
    assert cdb_vals[t_c2] == dp_neg3
    assert cdb_vals[t_c3] == dp_neg1
    assert cdb_vals[t_c4] == dp_zero

    # -------------------------------------------------------------------------
    # 2. Two resident consumers waiting on one fast op (winner uses repeated
    #    source tags src1=src2; second row captures via src1_fwd_pend) +
    #    held winner (fu_ready=0 on data cycle) + integer-dest FMV_X_D -> FMV_D_X.
    # -------------------------------------------------------------------------
    for held in (False, True):
        dut.i_fp_rs_fu_ready.value = 0
        t_prod = await alloc_fp(1, 6)
        t_win = await alloc_fp(1, 7)
        t_pend = await alloc_fp(1, 8)
        for pkt in (
            dict(
                rob_tag=t_prod,
                op=instr_op_value("FSGNJN_D"),
                src1_ready=True,
                src1_value=dp_pos1,
                src2_ready=True,
                src2_value=dp_pos1,
                src3_ready=True,
            ),
            dict(
                rob_tag=t_win,
                op=instr_op_value("FSGNJX_D"),
                src1_ready=False,
                src1_tag=t_prod,
                src2_ready=False,
                src2_tag=t_prod,
                src3_ready=True,
            ),
            dict(
                rob_tag=t_pend,
                op=instr_op_value("FMAX_D"),
                src1_ready=False,
                src1_tag=t_prod,
                src2_ready=True,
                src2_value=dp_neg2,
                src3_ready=True,
            ),
        ):
            iface.drive_split_rs_dispatch(RS_FP, **pkt)
            await step_and_clear_dispatch(iface)
            await iface.step()
        await iface.step()

        dut.i_fp_rs_fu_ready.value = 1
        iss2: dict[int, int] = {}
        srcs2: dict[int, tuple[int, int]] = {}
        cdb2: dict[int, int] = {}
        prod_launch = None
        for cyc in range(25):
            # Hold the woken winner in stage2 for 2 cycles on its data cycle (prod_launch + 2)
            # to verify stage2_fwd_value_q retention across a stall.
            if (
                held
                and prod_launch is not None
                and cyc in (prod_launch + 2, prod_launch + 3)
            ):
                dut.i_fp_rs_fu_ready.value = 0
            else:
                dut.i_fp_rs_fu_ready.value = 1
            await Timer(1, unit="ps")
            iss = iface.read_rs_issue_for(RS_FP)
            if iss["valid"]:
                iss2[iss["rob_tag"]] = cyc
                srcs2[iss["rob_tag"]] = (iss["src1_value"], iss["src2_value"])
                if iss["rob_tag"] == t_prod:
                    prod_launch = cyc
            for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
                pkt_c = unpack_cdb_broadcast(int(sig.value))
                if pkt_c.valid:
                    cdb2[pkt_c.tag] = pkt_c.value
            await iface.step()
            if all(t in cdb2 for t in (t_prod, t_win, t_pend)):
                break
        dut.i_fp_rs_fu_ready.value = 1
        assert prod_launch is not None
        # Check both an unstalled launch and retention across a two-cycle hold.
        assert iss2[t_win] == prod_launch + (4 if held else 2), (prod_launch, iss2)
        assert srcs2[t_win] == (dp_neg1, dp_neg1)
        assert srcs2[t_pend] == (dp_neg1, dp_neg2)
        assert cdb2[t_win] == dp_pos1
        assert cdb2[t_pend] == dp_neg1

    # -------------------------------------------------------------------------
    # 3. Integer-destination fast op (FMV_X_D) feeding FMV_D_X in FP_RS at +2.
    # -------------------------------------------------------------------------
    dut.i_fp_rs_fu_ready.value = 0
    t_mvx = await alloc_fp(0, 9)
    t_mvf = await alloc_fp(1, 9)
    raw_pat = 0x3FD5_5555_5555_5555
    for pkt in (
        dict(
            rob_tag=t_mvx,
            op=instr_op_value("FMV_X_D"),
            src1_ready=True,
            src1_value=raw_pat,
            src2_ready=True,
            src3_ready=True,
        ),
        dict(
            rob_tag=t_mvf,
            op=instr_op_value("FMV_D_X"),
            src1_ready=False,
            src1_tag=t_mvx,
            src2_ready=True,
            src3_ready=True,
        ),
    ):
        iface.drive_split_rs_dispatch(RS_FP, **pkt)
        await step_and_clear_dispatch(iface)
        await iface.step()
    await iface.step()

    dut.i_fp_rs_fu_ready.value = 1
    iss3: dict[int, int] = {}
    cdb3: dict[int, int] = {}
    for cyc in range(15):
        await Timer(1, unit="ps")
        iss = iface.read_rs_issue_for(RS_FP)
        if iss["valid"]:
            iss3[iss["rob_tag"]] = cyc
        for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            pkt_c = unpack_cdb_broadcast(int(sig.value))
            if pkt_c.valid:
                cdb3[pkt_c.tag] = pkt_c.value
        await iface.step()
        if t_mvx in cdb3 and t_mvf in cdb3:
            break
    assert iss3[t_mvf] - iss3[t_mvx] == 2, iss3
    assert cdb3[t_mvx] == raw_pat and cdb3[t_mvf] == raw_pat

    # -------------------------------------------------------------------------
    # 4. +5 FMA+fast collision: FMA forwards, fast falls back to skid -> CDB,
    #    both deliver exact results and fp_flags once.
    # -------------------------------------------------------------------------
    t_fma = await alloc_fp(1, 10)
    t_fast = await alloc_fp(0, 11)
    t_cons_fast = await alloc_fp(1, 12)
    # 1.0 + 2^-60 -> 1.0 with NX=1 (0x01); FLT_D(sNaN, 1.0) -> 0 with NV=1 (0x10).
    dp_tiny = 0x3C30_0000_0000_0000
    snan_d = 0x7FF0_0000_0000_0001
    iface.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=t_fma,
        op=instr_op_value("FADD_D"),
        src1_ready=True,
        src1_value=dp_pos1,
        src2_ready=True,
        src2_value=dp_tiny,
        src3_ready=True,
    )
    await step_and_clear_dispatch(iface)
    fma_launch = None
    col_cdb: dict[int, tuple[int, int]] = {}
    fast_dispatched = False
    fast_launch = None
    fma_won = False
    for cyc in range(30):
        await Timer(1, unit="ps")
        iss = iface.read_rs_issue_for(RS_FP)
        if iss["valid"] and iss["rob_tag"] == t_fma:
            fma_launch = cyc
        if iss["valid"] and iss["rob_tag"] == t_fast:
            fast_launch = cyc
        if fma_launch is not None and cyc == fma_launch + 6:
            assert int(dut.fp_fwd_wake_valid.value)
            assert int(dut.fp_fwd_wake_tag.value) == t_fma
            fma_won = True
        # Dispatch fast so it launches at fma_launch + 5 (3 cycles after dispatch).
        if fma_launch is not None and not fast_dispatched and cyc == fma_launch + 2:
            iface.drive_split_rs_dispatch(
                RS_FP,
                rob_tag=t_fast,
                op=instr_op_value("FLT_D"),
                src1_ready=True,
                src1_value=snan_d,
                src2_ready=True,
                src2_value=dp_pos1,
                src3_ready=True,
            )
            fast_dispatched = True
        elif fma_launch is not None and cyc == fma_launch + 3:
            iface.drive_split_rs_dispatch(
                RS_FP,
                rob_tag=t_cons_fast,
                op=instr_op_value("FMV_D_X"),
                src1_ready=False,
                src1_tag=t_fast,
                src2_ready=True,
                src3_ready=True,
            )
        for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            pkt_c = unpack_cdb_broadcast(int(sig.value))
            if pkt_c.valid and pkt_c.tag in (t_fma, t_fast, t_cons_fast):
                assert pkt_c.tag not in col_cdb, f"duplicate CDB for tag {pkt_c.tag}"
                col_cdb[pkt_c.tag] = (pkt_c.value, pkt_c.fp_flags)
        await step_and_clear_dispatch(iface)
        if all(t in col_cdb for t in (t_fma, t_fast, t_cons_fast)):
            break
    assert fma_launch is not None and fast_launch == fma_launch + 5
    assert fma_won
    assert col_cdb[t_fma] == (dp_pos1, 0x01), col_cdb
    assert col_cdb[t_fast] == (0, 0x10), col_cdb
    assert col_cdb[t_cons_fast] == (0, 0x00), col_cdb

    # -------------------------------------------------------------------------
    # Late-arriving consumer dispatched after fast producer already launched (misses wake,
    # receives result from CDB slot 6 or ROB done repair cleanly).
    t_late_p = await alloc_fp(1, 17)
    t_late_c = await alloc_fp(1, 18)
    iface.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=t_late_p,
        op=instr_op_value("FSGNJN_D"),
        src1_ready=True,
        src1_value=dp_pos3,
        src2_ready=True,
        src2_value=dp_pos3,
        src3_ready=True,
    )
    await step_and_clear_dispatch(iface)
    # Wait until fast producer actually launches so consumer enters FP_RS late.
    for _ in range(6):
        await Timer(1, unit="ps")
        iss = iface.read_rs_issue_for(RS_FP)
        if iss["valid"] and iss["rob_tag"] == t_late_p:
            break
        await iface.step()
    else:
        raise AssertionError("late producer did not launch")
    await iface.step()
    await Timer(1, unit="ps")
    assert int(dut.fp_fwd_wake_valid.value)
    assert int(dut.fp_fwd_wake_tag.value) == t_late_p
    # Dispatch on the offer edge, too late to use the wake signal.
    iface.drive_split_rs_dispatch(
        RS_FP,
        rob_tag=t_late_c,
        op=instr_op_value("FMIN_D"),
        src1_ready=False,
        src1_tag=t_late_p,
        src2_ready=True,
        src2_value=dp_pos1,
        src3_ready=True,
    )
    await step_and_clear_dispatch(iface)
    late_cdb: dict[int, int] = {}
    for _ in range(15):
        await Timer(1, unit="ps")
        for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            pkt_c = unpack_cdb_broadcast(int(sig.value))
            if pkt_c.valid and pkt_c.tag in (t_late_p, t_late_c):
                late_cdb[pkt_c.tag] = pkt_c.value
        await iface.step()
        if t_late_c in late_cdb:
            break
    assert late_cdb == {t_late_p: dp_neg3, t_late_c: dp_neg3}, late_cdb


@cocotb.test()
@cocotb.parametrize(cut_edge=[1, 2], kill_both=[False, True])
async def test_split_fast_fp_wrapped_flush(
    dut: Any, cut_edge: int, kill_both: bool
) -> None:
    """Check an offer or data cut across tag zero, including a killed producer."""
    iface = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_FP, True)

    dp_pos1 = 0x3FF0_0000_0000_0000
    dp_pos2 = 0x4000_0000_0000_0000
    dp_neg2 = 0xC000_0000_0000_0000

    async def alloc_fp(dest_rf: int = 1, dest_reg: int = 1) -> int:
        return await iface.dispatch(
            AllocationRequest(
                rs_type=RS_FP,
                is_fp_instruction=True,
                has_fp_flags=True,
                dest_valid=True,
                dest_rf=dest_rf,
                dest_reg=dest_reg,
            )
        )

    # Advance allocation pointer near wrap boundary.
    for _ in range(32):
        if int(dut.u_rob.tail_idx.value) == (29 if kill_both else 30):
            break
        t_pad = await alloc_fp(1, 13)
        iface.drive_split_rs_dispatch(
            RS_FP,
            rob_tag=t_pad,
            op=instr_op_value("FMV_D_X"),
            src1_ready=True,
            src1_value=dp_pos1,
            src2_ready=True,
            src3_ready=True,
        )
        await step_and_clear_dispatch(iface)
        iface.set_commit_hold(False)
        for _ in range(8):
            await iface.step()
        iface.set_commit_hold(True)

    # Allocate wrapped tags: producer at 30, branch at 31, younger consumer at 0.
    earlier = (
        await iface.dispatch(AllocationRequest(is_branch=True)) if kill_both else None
    )
    t_wrap_p = await alloc_fp(1, 14)
    t_wrap_br = await iface.dispatch(AllocationRequest(is_branch=True))
    t_wrap_young = await alloc_fp(1, 15)
    t_late_cons = await alloc_fp(1, 16)
    assert (
        t_wrap_p == 30 and t_wrap_br == 31 and t_wrap_young == 0 and t_late_cons == 1
    ), (
        t_wrap_p,
        t_wrap_br,
        t_wrap_young,
        t_late_cons,
    )

    # Dispatch surviving fast producer (tag 30) and younger consumer (tag 0),
    # then flush on the offer or data edge.
    dut.i_fp_rs_fu_ready.value = 0
    for pkt in (
        dict(
            rob_tag=t_wrap_p,
            op=instr_op_value("FSGNJN_D"),
            src1_ready=True,
            src1_value=dp_pos2,
            src2_ready=True,
            src2_value=dp_pos2,
            src3_ready=True,
        ),
        dict(
            rob_tag=t_wrap_young,
            op=instr_op_value("FSGNJX_D"),
            src1_ready=False,
            src1_tag=t_wrap_p,
            src2_ready=True,
            src2_value=dp_pos1,
            src3_ready=True,
        ),
    ):
        iface.drive_split_rs_dispatch(RS_FP, **pkt)
        await step_and_clear_dispatch(iface)
        await iface.step()
    await iface.step()

    dut.i_fp_rs_fu_ready.value = 1
    wrap_cdb: dict[int, int] = {}
    launch = None
    flushed = False
    for cycle in range(18):
        await Timer(1, unit="ps")
        issue = iface.read_rs_issue_for(RS_FP)
        if issue["valid"] and issue["rob_tag"] == t_wrap_p:
            assert launch is None
            launch = cycle
        if launch is not None and cycle == launch + 1:
            assert int(dut.fp_fwd_wake_valid.value)
            assert int(dut.fp_fwd_wake_tag.value) == t_wrap_p
        if launch is not None and cycle == launch + cut_edge:
            if cut_edge == 2:
                # Verify stage 2 before asserting the flush inputs.
                assert issue["valid"] and issue["rob_tag"] == t_wrap_young
                assert issue["src1_value"] == dp_neg2
            iface.drive_flush_en(t_wrap_br if earlier is None else earlier)
            await Timer(1, unit="ps")
            flushed = True
        issue = iface.read_rs_issue_for(RS_FP)
        # The raw stage-2 packet can launch on the cut itself. The shim
        # must mark that launch squashed and never wake or reissue it.
        child_issue = issue["valid"] and issue["rob_tag"] == t_wrap_young
        if child_issue:
            assert cut_edge == 2 and launch is not None and cycle == launch + 2
        if int(dut.fp_fwd_wake_valid.value):
            assert int(dut.fp_fwd_wake_tag.value) != t_wrap_young
        for sig in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            packet = unpack_cdb_broadcast(int(sig.value))
            if packet.valid:
                assert packet.tag not in wrap_cdb
                wrap_cdb[packet.tag] = packet.value
        await iface.step()
        if child_issue:
            pipe = dut.u_fp_shim.g_pipe
            assert int(pipe.fast_trk_valid.value) & 1
            assert int(pipe.fast_trk_flushed.value) & 1
        iface.clear_flush_en()
    # A leaked child could arrive two cycles after its surviving parent.
    assert flushed and launch is not None and cycle >= launch + 6
    assert wrap_cdb == ({} if kill_both else {t_wrap_p: dp_neg2}), wrap_cdb
    assert await alloc_fp(1, 17) == (t_wrap_p if kill_both else t_wrap_young)


@cocotb.test()
async def test_split_fast_wake_while_root_and_both_lanes_busy(dut: Any) -> None:
    """Interleave root, fast wake, ALU2 and a one-cycle carry-less product."""
    iface = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready(False)
    one = 0x3FF0_0000_0000_0000
    neg = 0xBFF0_0000_0000_0000
    two = 0x4000_0000_0000_0000
    four = 0x4010_0000_0000_0000
    kinds = [RS_FP] * 4 + [RS_INT, RS_INT, RS_MUL, RS_MEM]
    tags = [
        await iface.dispatch(
            AllocationRequest(
                rs_type=station,
                is_fp_instruction=station == RS_FP,
                has_fp_flags=station == RS_FP,
                dest_valid=True,
                dest_rf=int(station == RS_FP),
                dest_reg=i + 1,
            )
        )
        for i, station in enumerate(kinds)
    ]
    root, producer, child, other, alu, alu2, product, mem = tags
    expected = {
        root: (0x3FF6_A09E_667F_3BCD, 1),
        producer: (neg, 0),
        child: (one, 0),
        other: (two, 0),
        alu: (14, 0),
        alu2: (15, 0),
        product: (9, 0),
        mem: (41, 0),
    }
    for station, tag, op, a, b in (
        (RS_FP, root, "FSQRT_D", two, 0),
        (RS_FP, producer, "FSGNJN_D", one, one),
        (RS_FP, child, "FSGNJX_D", 0, neg),
        (RS_FP, other, "FSQRT_D", four, 0),
        (RS_INT, alu, "ADD", 4, 10),
        (RS_INT, alu2, "ADD", 5, 10),
        (RS_MUL, product, "CLMUL", 7, 3),
    ):
        iface.drive_split_rs_dispatch(
            station,
            rob_tag=tag,
            op=instr_op_value(op),
            src1_ready=tag != child,
            src1_value=a,
            src1_tag=producer if tag == child else 0,
            src2_ready=True,
            src2_value=b,
            src3_ready=True,
        )
        await step_and_clear_dispatch(iface)
        await iface.step()

    iface.set_fu_ready(RS_FP, True)
    seen: dict[int, int] = {}
    launched: dict[int, int] = {}
    denied = False
    for cycle in range(55):
        if producer in launched:
            age = cycle - launched[producer]
            if age == 1:
                iface.set_fu_ready(RS_MUL, True)
            if age == 2:
                iface.set_fu_ready(RS_INT, True)
            if age == 3:
                iface.drive_fu_complete(FU_MEM, mem, 41)
        await Timer(1, unit="ps")
        issue = iface.read_rs_issue_for(RS_FP)
        if issue["valid"]:
            tag = issue["rob_tag"]
            assert tag not in launched
            launched[tag] = cycle
            if tag in (producer, child):
                assert int(dut.fp_busy.value)
            if tag == child:
                assert issue["src1_value"] == neg
        lanes = [
            unpack_cdb_broadcast(int(signal.value))
            for signal in (dut.o_cdb, dut.o_cdb_2)
        ]
        if producer in launched and cycle == launched[producer] + 3:
            for signal, tag in (
                (dut.fp_pipe_adapter_to_arbiter, producer),
                (dut.alu2_adapter_to_arbiter, alu2),
            ):
                request = unpack_fu_complete(int(signal.value))
                assert request.valid and request.tag == tag, (cycle, tag, request)
            assert [lane.tag for lane in lanes if lane.valid] == [product, mem]
            denied = True
        for lane in lanes:
            if lane.valid:
                assert lane.tag not in seen and not lane.exception
                assert (lane.value, lane.fp_flags) == expected[lane.tag], (cycle, lane)
                seen[lane.tag] = cycle
        await iface.step()
        iface.clear_all_fu_completes()
    assert denied and set(seen) == set(tags)
    assert launched[child] == launched[producer] + 2
    assert launched[child] < seen[producer] < seen[root] < launched[other]
