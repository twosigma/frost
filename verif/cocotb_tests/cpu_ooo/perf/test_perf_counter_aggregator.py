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

"""Unit tests for the CPU OOO performance-counter aggregator."""

from collections.abc import Mapping
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.cpu_structs import (
    COMMIT_FIELDS,
    ROB_ALLOC_REQ_FIELDS as ALLOC_REQ_FIELDS,
)
from utils.packed_structs import (
    pack_struct as _pack_struct,
)


CLOCK_PERIOD_NS = 10
ROB_TAG_WIDTH = 5
CHECKPOINT_ID_WIDTH = 4
REG_ADDR_WIDTH = 5
EXC_CAUSE_WIDTH = 5
FP_FLAGS_WIDTH = 5
RS_TYPE_WIDTH = 3

PERF_TOP_COUNTER_COUNT = 42
PERF_WRAPPER_COUNTER_COUNT = 64
PERF_WRAPPER_BASE = PERF_TOP_COUNTER_COUNT
PERF_CACHE_COUNTER_COUNT = 35
PERF_CACHE_BASE = PERF_WRAPPER_BASE + PERF_WRAPPER_COUNTER_COUNT
PERF_COUNTER_COUNT = PERF_CACHE_BASE + PERF_CACHE_COUNTER_COUNT

PERF_DISPATCH_FIRE = 0
PERF_DISPATCH_STALL = 1
PERF_FRONTEND_BUBBLE = 2
PERF_FLUSH_RECOVERY = 3
PERF_POST_FLUSH_HOLDOFF = 4
PERF_CSR_SERIALIZE = 5
PERF_CONTROL_FLOW_SERIALIZE = 6
PERF_DISPATCH_STALL_ROB_FULL = 7
PERF_DISPATCH_STALL_INT_RS_FULL = 8
PERF_DISPATCH_STALL_MUL_RS_FULL = 9
PERF_DISPATCH_STALL_MEM_RS_FULL = 10
PERF_DISPATCH_STALL_FP_RS_FULL = 11
# 12 and 13 are reserved and read 0.
PERF_RESERVED_12 = 12
PERF_RESERVED_13 = 13
PERF_DISPATCH_STALL_LQ_FULL = 14
PERF_DISPATCH_STALL_SQ_FULL = 15
PERF_DISPATCH_STALL_CHECKPOINT_FULL = 16
PERF_NO_RETIRE_NOT_EMPTY = 17
PERF_ROB_EMPTY = 18
PERF_PREDICTION_DISABLED = 19
PERF_PREDICTION_FENCE_BRANCH = 20
PERF_PREDICTION_FENCE_JAL = 21
PERF_PREDICTION_FENCE_INDIRECT = 22
PERF_IF_DELIVER1 = 23
PERF_IF_DELIVER2 = 24
PERF_IF_S2KILL_S1_NATIVE_CTRL = 25
PERF_IF_S2KILL_S1_NATIVE_SERIALIZE = 26
PERF_IF_S2KILL_S1_CTRL = 27
PERF_IF_S2KILL_S2_CLASS = 28
PERF_IF_S2KILL_WINDOW_LIMIT = 29
PERF_IF_S2KILL_TRANSIENT = 30
PERF_IF_SLOT2_PRED_TAKEN = 31
PERF_DISPATCH_FIRE_2 = 32
PERF_DISPATCH_SLOT2_PRESENT = 33
PERF_DISPATCH_SLOT2_FP_SERIALIZED = 34
PERF_DISPATCH_SLOT2_BLOCK_S1_BRANCH = 35
PERF_DISPATCH_SLOT2_BLOCK_ROB_FULL2 = 36
PERF_DISPATCH_SLOT2_BLOCK_RS_FULL2 = 37
PERF_DISPATCH_SLOT2_BLOCK_LSQ_FULL2 = 38
PERF_DISPATCH_SLOT2_BLOCK_CKPT = 39
PERF_MEM_RS_TWO_READY_ONE_ISSUED = 40
PERF_CDB_OVERSUBSCRIBED = 41
PERF_L1I_ACCESS = 106
PERF_L1I_HIT = 107
PERF_L1I_MISS = 108
PERF_L1I_WRITEBACK = 109
PERF_L1D_ACCESS = 110
PERF_L1D_HIT = 111
PERF_L1D_MISS = 112
PERF_L1D_WRITEBACK = 113
PERF_L2_ACCESS = 114
PERF_L2_HIT = 115
PERF_L2_MISS = 116
PERF_L2_WRITEBACK = 117
PERF_L1I_FETCH_MISS_STALL = 118
PERF_L1D_MISS_CYCLES_SUM = 119
PERF_L2_MISS_CYCLES_SUM = 120
PERF_L2_CONFLICT_STALL = 127
PERF_L2_MISS_OVERLAP_CYCLES = 129
PERF_L2_WRITE_FILL = 130
PERF_L2_WRITE_FILL_CYCLES_SUM = 131
PERF_L2_WRITE_READ_WAIT = 132
PERF_L2_WRITE_READ_WAIT_CYCLES = 133


DISPATCH_STATUS_FIELDS = [
    ("dispatch_valid", 1),
    ("stall", 1),
    ("reorder_buffer_full", 1),
    ("int_rs_full", 1),
    ("mul_rs_full", 1),
    ("mem_rs_full", 1),
    ("fp_rs_full", 1),
    ("lq_full", 1),
    ("sq_full", 1),
    ("checkpoint_full", 1),
    ("slot2_present", 1),
    ("slot2_fp_serialized", 1),
    ("slot2_block_s1_branch", 1),
    ("slot2_block_rob_full2", 1),
    ("slot2_block_rs_full2", 1),
    ("slot2_block_lsq_full2", 1),
    ("slot2_block_ckpt", 1),
]

IF_WIDTH_EVENTS_FIELDS = [
    ("deliver1", 1),
    ("deliver2", 1),
    ("kill_s1_native_ctrl", 1),
    ("kill_s1_native_serialize", 1),
    ("kill_slot1_ctrl", 1),
    ("kill_class", 1),
    ("kill_window_limit", 1),
    ("kill_transient", 1),
    ("slot2_pred_taken", 1),
]

CACHE_PERF_EVENTS_FIELDS = [
    ("l1i_fill", 1),
    ("l1i_fill_prefetch", 1),
    ("l1i_store_combined", 1),
    ("l1i_store_combined_under_miss", 1),
    ("l1i_path_hit", 1),
    ("l1i_path_hit_under_miss", 1),
    ("l1i_access", 1),
    ("l1i_hit", 1),
    ("l1i_miss", 1),
    ("l1i_writeback", 1),
    ("l1i_miss_outstanding", 5),
    ("l1i_hit_under_miss", 1),
    ("l1i_slot_full_stall", 1),
    ("l1i_conflict_stall", 1),
    ("l1d_fill", 1),
    ("l1d_fill_prefetch", 1),
    ("l1d_store_combined", 1),
    ("l1d_store_combined_under_miss", 1),
    ("l1d_path_hit", 1),
    ("l1d_path_hit_under_miss", 1),
    ("l1d_access", 1),
    ("l1d_hit", 1),
    ("l1d_miss", 1),
    ("l1d_writeback", 1),
    ("l1d_miss_outstanding", 5),
    ("l1d_hit_under_miss", 1),
    ("l1d_slot_full_stall", 1),
    ("l1d_conflict_stall", 1),
    ("l2_fill", 1),
    ("l2_fill_prefetch", 1),
    ("l2_store_combined", 1),
    ("l2_store_combined_under_miss", 1),
    ("l2_path_hit", 1),
    ("l2_path_hit_under_miss", 1),
    ("l2_access", 1),
    ("l2_hit", 1),
    ("l2_miss", 1),
    ("l2_writeback", 1),
    ("l2_miss_outstanding", 5),
    ("l2_hit_under_miss", 1),
    ("l2_slot_full_stall", 1),
    ("l2_conflict_stall", 1),
    ("l2_wb_sent", 5),
    ("l2_wb_valid", 5),
    ("l2_wb_frozen", 5),
    ("l2_wb_alloc", 1),
    ("l2_prefetch_declined_wb", 1),
    ("l2_prefetch_pause", 1),
    ("l2_dma_accepted", 1),
    ("l2_write_fill", 1),
    ("l2_write_fill_outstanding", 5),
    ("l2_write_read_wait", 1),
    ("l2_write_read_waiting", 1),
    ("l1i_fetch_miss_stall", 1),
]

QUIESCENT_DISPATCH_STATUS: dict[str, int | bool] = {"dispatch_valid": True}
QUIESCENT_COMMIT: dict[str, int | bool] = {"valid": True}


def _pack_alloc_req(fields: Mapping[str, int | bool]) -> int:
    """Pack a reorder_buffer_alloc_req_t value."""
    return _pack_struct(ALLOC_REQ_FIELDS, fields)


def _pack_commit(fields: Mapping[str, int | bool]) -> int:
    """Pack a reorder_buffer_commit_t value."""
    return _pack_struct(COMMIT_FIELDS, fields)


def _pack_dispatch_status(fields: Mapping[str, int | bool]) -> int:
    """Pack a dispatch_status_t value."""
    return _pack_struct(DISPATCH_STATUS_FIELDS, fields)


def _drive_alloc_req(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the ROB allocation request struct."""
    dut.i_rob_alloc_req.value = _pack_alloc_req(fields)


def _drive_commit(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the ROB commit struct."""
    packet = dict(QUIESCENT_COMMIT)
    packet.update(fields)
    dut.i_rob_commit_comb.value = _pack_commit(packet)


def _drive_dispatch_status(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the dispatch status struct."""
    packet = dict(QUIESCENT_DISPATCH_STATUS)
    packet.update(fields)
    dut.i_dispatch_status.value = _pack_dispatch_status(packet)


def _drive_if_width_events(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the IF width-funnel events struct."""
    dut.i_if_width_events.value = _pack_struct(IF_WIDTH_EVENTS_FIELDS, fields)


def _drive_cache_perf_events(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive the nested cache performance-event bundle in declaration order."""
    dut.i_cache_perf_events.value = _pack_struct(CACHE_PERF_EVENTS_FIELDS, fields)


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to a quiescent no-increment state."""
    _drive_alloc_req(dut, {})
    _drive_dispatch_status(dut, QUIESCENT_DISPATCH_STATUS)
    _drive_commit(dut, QUIESCENT_COMMIT)
    _drive_if_width_events(dut, {})
    _drive_cache_perf_events(dut, {})
    dut.i_dispatch_fire_2.value = 0
    dut.i_mem_rs_two_ready_one_issued.value = 0
    dut.i_cdb_oversubscribed.value = 0
    dut.i_flush_pipeline.value = 0
    dut.i_post_flush_holdoff_q.value = 0
    dut.i_csr_in_flight.value = 0
    dut.i_csr_wb_pending.value = 0
    dut.i_serializing_alloc_fire.value = 0
    dut.i_front_end_cf_serialize_stall.value = 0
    dut.i_rob_empty.value = 0
    dut.i_disable_branch_prediction_ooo.value = 0
    dut.i_disable_branch_prediction.value = 0
    dut.i_prediction_fence_branch.value = 0
    dut.i_prediction_fence_jal.value = 0
    dut.i_prediction_fence_indirect.value = 0
    dut.i_perf_counter_select.value = 0
    dut.i_perf_snapshot_capture.value = 0
    dut.i_perf_cache_previous_select.value = 0
    dut.i_wrapper_perf_counter_data.value = 0


async def _setup_test(dut: Any) -> None:
    """Start the clock, reset the aggregator, and clear inputs."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _advance_cycle(dut: Any) -> None:
    """Advance one clock edge and let registered outputs settle."""
    await RisingEdge(dut.i_clk)
    await _settle()


async def _capture_snapshot(dut: Any) -> None:
    """Capture the live local counter banks into the CSR-visible snapshots."""
    dut.i_perf_snapshot_capture.value = 1
    await _advance_cycle(dut)
    dut.i_perf_snapshot_capture.value = 0
    await _settle()


async def _read_counter(dut: Any, index: int) -> int:
    """Read a counter through the aggregator's two read-path registers."""
    dut.i_perf_counter_select.value = index
    await _advance_cycle(dut)
    await _advance_cycle(dut)
    return int(dut.o_perf_counter_data_q.value)


async def _finish_event_pipeline(dut: Any) -> None:
    """Clear event inputs and advance once so the delayed increment is live."""
    _clear_inputs(dut)
    await _advance_cycle(dut)


@cocotb.test()
async def test_counter_count_and_idle_snapshot_are_zero(dut: Any) -> None:
    """The aggregator reports the full counter count, and an idle snapshot reads zero."""
    await _setup_test(dut)

    await _capture_snapshot(dut)

    assert int(dut.o_perf_counter_count.value) == PERF_COUNTER_COUNT
    assert await _read_counter(dut, PERF_DISPATCH_FIRE) == 0
    assert await _read_counter(dut, PERF_FRONTEND_BUBBLE) == 0
    assert await _read_counter(dut, PERF_ROB_EMPTY) == 0
    assert await _read_counter(dut, PERF_L1I_ACCESS) == 0
    assert await _read_counter(dut, PERF_L2_MISS_CYCLES_SUM) == 0


@cocotb.test()
async def test_dispatch_activity_and_resource_stall_counters(dut: Any) -> None:
    """Dispatch fire, stall, and per-resource stall reasons accumulate."""
    await _setup_test(dut)

    _drive_alloc_req(dut, {"alloc_valid": True})
    _drive_dispatch_status(
        dut,
        {
            "dispatch_valid": False,
            "stall": True,
            "reorder_buffer_full": True,
            "int_rs_full": True,
        },
    )
    await _advance_cycle(dut)

    _drive_alloc_req(dut, {"alloc_valid": True})
    _drive_dispatch_status(
        dut,
        {
            "dispatch_valid": False,
            "stall": True,
            "mem_rs_full": True,
            "fp_rs_full": True,
            "lq_full": True,
            "sq_full": True,
            "checkpoint_full": True,
        },
    )
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    expected = {
        PERF_DISPATCH_FIRE: 2,
        PERF_DISPATCH_STALL: 2,
        PERF_DISPATCH_STALL_ROB_FULL: 1,
        PERF_DISPATCH_STALL_INT_RS_FULL: 1,
        PERF_DISPATCH_STALL_MUL_RS_FULL: 0,
        PERF_DISPATCH_STALL_MEM_RS_FULL: 1,
        PERF_DISPATCH_STALL_FP_RS_FULL: 1,
        PERF_RESERVED_12: 0,
        PERF_RESERVED_13: 0,
        PERF_DISPATCH_STALL_LQ_FULL: 1,
        PERF_DISPATCH_STALL_SQ_FULL: 1,
        PERF_DISPATCH_STALL_CHECKPOINT_FULL: 1,
    }
    for counter, value in expected.items():
        assert await _read_counter(dut, counter) == value


@cocotb.test()
async def test_frontend_bubble_and_serialization_counters(dut: Any) -> None:
    """Frontend bubbles count only when no stall, flush, or serializer blocks."""
    await _setup_test(dut)

    _drive_dispatch_status(dut, {"dispatch_valid": False})
    await _advance_cycle(dut)

    _drive_dispatch_status(dut, {"dispatch_valid": False})
    dut.i_flush_pipeline.value = 1
    await _advance_cycle(dut)
    dut.i_flush_pipeline.value = 0

    _drive_dispatch_status(dut, {"dispatch_valid": False})
    dut.i_post_flush_holdoff_q.value = 2
    await _advance_cycle(dut)
    dut.i_post_flush_holdoff_q.value = 0

    _drive_dispatch_status(dut, {"dispatch_valid": False, "stall": True})
    await _advance_cycle(dut)

    _drive_dispatch_status(dut, {"dispatch_valid": False})
    dut.i_csr_in_flight.value = 1
    await _advance_cycle(dut)
    dut.i_csr_in_flight.value = 0

    dut.i_csr_wb_pending.value = 1
    await _advance_cycle(dut)
    dut.i_csr_wb_pending.value = 0

    dut.i_serializing_alloc_fire.value = 1
    await _advance_cycle(dut)
    dut.i_serializing_alloc_fire.value = 0

    dut.i_front_end_cf_serialize_stall.value = 1
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_FRONTEND_BUBBLE) == 1
    assert await _read_counter(dut, PERF_FLUSH_RECOVERY) == 1
    assert await _read_counter(dut, PERF_POST_FLUSH_HOLDOFF) == 1
    assert await _read_counter(dut, PERF_DISPATCH_STALL) == 1
    assert await _read_counter(dut, PERF_CSR_SERIALIZE) == 3
    assert await _read_counter(dut, PERF_CONTROL_FLOW_SERIALIZE) == 1


@cocotb.test()
async def test_retire_and_empty_rob_counters_ignore_flush(dut: Any) -> None:
    """ROB-empty and no-retire-not-empty counters increment only outside flush."""
    await _setup_test(dut)

    _drive_commit(dut, {"valid": False})
    dut.i_rob_empty.value = 0
    await _advance_cycle(dut)

    _drive_commit(dut, {"valid": False})
    dut.i_rob_empty.value = 1
    await _advance_cycle(dut)

    _drive_commit(dut, {"valid": False})
    dut.i_rob_empty.value = 0
    dut.i_flush_pipeline.value = 1
    await _advance_cycle(dut)

    _drive_commit(dut, {"valid": False})
    dut.i_rob_empty.value = 1
    dut.i_flush_pipeline.value = 1
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_NO_RETIRE_NOT_EMPTY) == 1
    assert await _read_counter(dut, PERF_ROB_EMPTY) == 1


@cocotb.test()
async def test_prediction_disable_and_fence_counters(dut: Any) -> None:
    """Prediction-disabled and prediction-fence counters use their gates."""
    await _setup_test(dut)

    dut.i_disable_branch_prediction_ooo.value = 1
    dut.i_disable_branch_prediction.value = 0
    await _advance_cycle(dut)

    dut.i_disable_branch_prediction_ooo.value = 1
    dut.i_disable_branch_prediction.value = 1
    await _advance_cycle(dut)

    dut.i_disable_branch_prediction_ooo.value = 0
    dut.i_disable_branch_prediction.value = 0
    dut.i_prediction_fence_branch.value = 1
    await _advance_cycle(dut)

    dut.i_prediction_fence_branch.value = 0
    dut.i_prediction_fence_jal.value = 1
    await _advance_cycle(dut)

    dut.i_prediction_fence_jal.value = 0
    dut.i_prediction_fence_indirect.value = 1
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_PREDICTION_DISABLED) == 1
    assert await _read_counter(dut, PERF_PREDICTION_FENCE_BRANCH) == 1
    assert await _read_counter(dut, PERF_PREDICTION_FENCE_JAL) == 1
    assert await _read_counter(dut, PERF_PREDICTION_FENCE_INDIRECT) == 1


@cocotb.test()
async def test_snapshot_freezes_until_next_capture(dut: Any) -> None:
    """Snapshot readback remains stable until another capture is requested."""
    await _setup_test(dut)

    _drive_alloc_req(dut, {"alloc_valid": True})
    await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_DISPATCH_FIRE) == 1

    for _ in range(2):
        _drive_alloc_req(dut, {"alloc_valid": True})
        await _advance_cycle(dut)
    await _finish_event_pipeline(dut)

    assert await _read_counter(dut, PERF_DISPATCH_FIRE) == 1

    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_DISPATCH_FIRE) == 3


@cocotb.test()
async def test_wrapper_counter_select_and_data_path(dut: Any) -> None:
    """Wrapper-range selects are rebased and return wrapper counter data."""
    await _setup_test(dut)

    dut.i_wrapper_perf_counter_data.value = 0x123456789ABCDEF0
    dut.i_perf_counter_select.value = PERF_WRAPPER_BASE + 7

    await _advance_cycle(dut)

    assert int(dut.o_wrapper_perf_counter_select.value) == 7

    await _advance_cycle(dut)

    assert int(dut.o_perf_counter_data_q.value) == 0x123456789ABCDEF0

    dut.i_perf_counter_select.value = PERF_COUNTER_COUNT
    await _advance_cycle(dut)

    assert int(dut.o_wrapper_perf_counter_select.value) == 0

    await _advance_cycle(dut)

    assert int(dut.o_perf_counter_data_q.value) == 0


@cocotb.test()
async def test_cache_counter_block_accumulates_snapshots_and_muxes(dut: Any) -> None:
    """Cache counters accumulate; a capture freezes a snapshot and keeps the preceding one."""
    await _setup_test(dut)

    patterns: list[dict[str, int | bool]] = [
        {
            "l1i_access": True,
            "l1d_access": True,
            "l2_access": True,
            "l1d_store_combined": True,
        },
        # A hit-path hit counts as an L1D access and hit beside the
        # controller's event.
        {
            "l1i_hit": True,
            "l1d_hit": True,
            "l1d_path_hit": True,
            "l2_hit": True,
            "l1i_fetch_miss_stall": True,
        },
        {"l1i_access": True, "l1d_access": True, "l2_access": True},
        {
            "l1i_miss": True,
            "l1d_miss": True,
            "l2_miss": True,
            "l1d_miss_outstanding": True,
            "l2_miss_outstanding": True,
            "l1i_fetch_miss_stall": True,
        },
        {
            "l1i_writeback": True,
            "l1d_writeback": True,
            "l2_writeback": True,
            "l1d_miss_outstanding": True,
            "l2_miss_outstanding": True,
            "l1i_fetch_miss_stall": True,
        },
        # The outstanding-miss fields are counts: a cycle with three L1D
        # misses in flight adds 3 to the L1D sum.
        {"l1d_miss_outstanding": 3, "l2_miss_outstanding": 2},
        {"l2_miss_outstanding": True},
        {"l2_miss_outstanding": True},
    ]
    for pattern in patterns:
        _drive_cache_perf_events(dut, pattern)
        await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    expected = {
        PERF_L1I_ACCESS: 2,
        PERF_L1I_HIT: 1,
        PERF_L1I_MISS: 1,
        PERF_L1I_WRITEBACK: 1,
        PERF_L1D_ACCESS: 4,
        PERF_L1D_HIT: 3,
        PERF_L1D_MISS: 1,
        PERF_L1D_WRITEBACK: 1,
        PERF_L2_ACCESS: 2,
        PERF_L2_HIT: 1,
        PERF_L2_MISS: 1,
        PERF_L2_WRITEBACK: 1,
        PERF_L1I_FETCH_MISS_STALL: 3,
        PERF_L1D_MISS_CYCLES_SUM: 5,
        PERF_L2_MISS_CYCLES_SUM: 6,
    }
    for counter, value in expected.items():
        assert await _read_counter(dut, counter) == value

    # Cache-range selections must never leak into the wrapper-local selector.
    dut.i_perf_counter_select.value = PERF_CACHE_BASE
    await _advance_cycle(dut)
    assert int(dut.o_wrapper_perf_counter_select.value) == 0

    # The snapshot remains frozen while the live cache bank advances.
    for _ in range(2):
        _drive_cache_perf_events(dut, {"l1d_access": True})
        await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    assert await _read_counter(dut, PERF_L1D_ACCESS) == 4

    await _capture_snapshot(dut)
    assert await _read_counter(dut, PERF_L1D_ACCESS) == 6

    # The second capture moved the first cache snapshot into the preceding
    # bank, which i_perf_cache_previous_select reads, so software can read both
    # ends of a timed region afterward. The select does not affect indices
    # 0-105.
    dut.i_perf_cache_previous_select.value = 1
    for counter, value in expected.items():
        assert await _read_counter(dut, counter) == value

    dut.i_perf_cache_previous_select.value = 0
    assert await _read_counter(dut, PERF_L1D_ACCESS) == 6


@cocotb.test()
async def test_cache_block_bounds_and_out_of_range_selects(dut: Any) -> None:
    """A cache event stays in the cache block; selectors past the last counter read zero."""
    await _setup_test(dut)

    _drive_cache_perf_events(dut, {"l2_miss_outstanding": True})
    await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_CACHE_BASE - 1) == 0
    assert await _read_counter(dut, PERF_L2_MISS_CYCLES_SUM) == 1
    assert await _read_counter(dut, PERF_COUNTER_COUNT) == 0
    assert await _read_counter(dut, 0xFF) == 0


@cocotb.test()
async def test_l2_write_cost_counters(dut: Any) -> None:
    """The L2's original write-cost events keep indices 130 through 133.

    The fill and wait pulses count events, the outstanding-fill count adds
    its value each cycle, and the waiting level counts cycles. None of them
    moves another cache counter, and the preceding cache bank keeps them.
    """
    await _setup_test(dut)

    patterns: list[dict[str, int | bool]] = [
        {"l2_write_fill": True, "l2_write_fill_outstanding": 1},
        {"l2_write_fill": True, "l2_write_fill_outstanding": 2},
        {"l2_write_fill_outstanding": 3, "l2_write_read_wait": True},
        {"l2_write_fill_outstanding": 1, "l2_write_read_waiting": True},
        {"l2_write_read_waiting": True},
        {"l2_write_read_wait": True, "l2_write_read_waiting": True},
    ]
    for pattern in patterns:
        _drive_cache_perf_events(dut, pattern)
        await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    expected = {
        PERF_L2_WRITE_FILL: 2,
        PERF_L2_WRITE_FILL_CYCLES_SUM: 7,
        PERF_L2_WRITE_READ_WAIT: 2,
        PERF_L2_WRITE_READ_WAIT_CYCLES: 3,
        PERF_L2_MISS: 0,
        PERF_L2_MISS_CYCLES_SUM: 0,
        PERF_L2_CONFLICT_STALL: 0,
        PERF_L2_MISS_OVERLAP_CYCLES: 0,
    }
    for counter, value in expected.items():
        assert await _read_counter(dut, counter) == value

    # A second capture moves these into the preceding bank.
    _drive_cache_perf_events(dut, {"l2_write_fill": True})
    await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)
    assert await _read_counter(dut, PERF_L2_WRITE_FILL) == 3
    dut.i_perf_cache_previous_select.value = 1
    for counter, value in expected.items():
        assert await _read_counter(dut, counter) == value
    dut.i_perf_cache_previous_select.value = 0


@cocotb.test()
async def test_if_width_funnel_counters(dut: Any) -> None:
    """IF delivery-width events and slot-2 kill causes accumulate per cycle."""
    await _setup_test(dut)

    for _ in range(2):
        _drive_if_width_events(dut, {"deliver1": True, "kill_s1_native_ctrl": True})
        await _advance_cycle(dut)

    _drive_if_width_events(dut, {"deliver1": True, "kill_s1_native_serialize": True})
    await _advance_cycle(dut)

    _drive_if_width_events(dut, {"deliver1": True, "deliver2": True})
    await _advance_cycle(dut)

    _drive_if_width_events(dut, {"deliver1": True, "kill_class": True})
    await _advance_cycle(dut)

    for _ in range(3):
        _drive_if_width_events(dut, {"deliver1": True, "kill_window_limit": True})
        await _advance_cycle(dut)

    _drive_if_width_events(dut, {"deliver1": True, "kill_transient": True})
    await _advance_cycle(dut)

    _drive_if_width_events(dut, {"deliver1": True, "kill_slot1_ctrl": True})
    await _advance_cycle(dut)

    _drive_if_width_events(
        dut, {"deliver1": True, "deliver2": True, "slot2_pred_taken": True}
    )
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_IF_DELIVER1) == 11
    assert await _read_counter(dut, PERF_IF_DELIVER2) == 2
    assert await _read_counter(dut, PERF_IF_S2KILL_S1_NATIVE_CTRL) == 2
    assert await _read_counter(dut, PERF_IF_S2KILL_S1_NATIVE_SERIALIZE) == 1
    assert await _read_counter(dut, PERF_IF_S2KILL_S1_CTRL) == 1
    assert await _read_counter(dut, PERF_IF_S2KILL_S2_CLASS) == 1
    assert await _read_counter(dut, PERF_IF_S2KILL_WINDOW_LIMIT) == 3
    assert await _read_counter(dut, PERF_IF_S2KILL_TRANSIENT) == 1
    assert await _read_counter(dut, PERF_IF_SLOT2_PRED_TAKEN) == 1


@cocotb.test()
async def test_dispatch_width_funnel_counters(dut: Any) -> None:
    """Dispatch fire-2 and the slot-2 present/blocked taps accumulate."""
    await _setup_test(dut)

    for _ in range(3):
        _drive_alloc_req(dut, {"alloc_valid": True})
        dut.i_dispatch_fire_2.value = 1
        _drive_dispatch_status(dut, {"slot2_present": True})
        await _advance_cycle(dut)

    dut.i_dispatch_fire_2.value = 0
    _drive_alloc_req(dut, {"alloc_valid": True})
    _drive_dispatch_status(
        dut,
        {
            "slot2_present": True,
            "slot2_block_rs_full2": True,
        },
    )
    await _advance_cycle(dut)

    _drive_alloc_req(dut, {})
    _drive_dispatch_status(
        dut,
        {
            "slot2_present": True,
            "slot2_fp_serialized": True,
            "slot2_block_rob_full2": True,
            "slot2_block_lsq_full2": True,
            "slot2_block_ckpt": True,
            "slot2_block_s1_branch": True,
        },
    )
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_DISPATCH_FIRE) == 4
    assert await _read_counter(dut, PERF_DISPATCH_FIRE_2) == 3
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_PRESENT) == 5
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_FP_SERIALIZED) == 1
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_BLOCK_S1_BRANCH) == 1
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_BLOCK_ROB_FULL2) == 1
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_BLOCK_RS_FULL2) == 1
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_BLOCK_LSQ_FULL2) == 1
    assert await _read_counter(dut, PERF_DISPATCH_SLOT2_BLOCK_CKPT) == 1


@cocotb.test()
async def test_backend_width_limiter_counters(dut: Any) -> None:
    """MEM_RS issue-port and CDB oversubscription observers accumulate."""
    await _setup_test(dut)

    for _ in range(2):
        dut.i_mem_rs_two_ready_one_issued.value = 1
        await _advance_cycle(dut)

    dut.i_mem_rs_two_ready_one_issued.value = 0
    dut.i_cdb_oversubscribed.value = 1
    await _advance_cycle(dut)

    dut.i_mem_rs_two_ready_one_issued.value = 1
    dut.i_cdb_oversubscribed.value = 1
    await _advance_cycle(dut)

    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)

    assert await _read_counter(dut, PERF_MEM_RS_TWO_READY_ONE_ISSUED) == 3
    assert await _read_counter(dut, PERF_CDB_OVERSUBSCRIBED) == 2


@cocotb.test()
async def test_service_counter_sums_and_snapshots(dut: Any) -> None:
    """Service levels add their multiplicity and event pulses add once."""
    await _setup_test(dut)
    fields = (
        "wb_sent",
        "wb_valid",
        "wb_frozen",
        "wb_alloc",
        "prefetch_declined_wb",
        "prefetch_pause",
        "dma_accepted",
    )
    for values in ((1, 2, 1, 1, 0, 1, 1), (2, 2, 2, 0, 1, 1, 0), (0, 1, 0, 1, 1, 0, 1)):
        _drive_cache_perf_events(
            dut, {"l2_" + name: value for name, value in zip(fields, values)}
        )
        await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)
    for index, expected in enumerate((3, 5, 3, 2, 2, 2, 2), 134):
        assert await _read_counter(dut, index) == expected
    for index in range(106, 134):
        assert await _read_counter(dut, index) == 0

    # A second capture advances every service counter and retains all seven
    # preceding values, including level sums greater than a single event.
    extra = (2, 3, 2, 1, 0, 1, 1)
    _drive_cache_perf_events(
        dut, {"l2_" + name: value for name, value in zip(fields, extra)}
    )
    await _advance_cycle(dut)
    await _finish_event_pipeline(dut)
    await _capture_snapshot(dut)
    baseline = (3, 5, 3, 2, 2, 2, 2)
    for index, (before, increment) in enumerate(zip(baseline, extra), 134):
        assert await _read_counter(dut, index) == before + increment
    dut.i_perf_cache_previous_select.value = 1
    for index, expected in enumerate(baseline, 134):
        assert await _read_counter(dut, index) == expected
    dut.i_perf_cache_previous_select.value = 0
    for index, (before, increment) in enumerate(zip(baseline, extra), 134):
        assert await _read_counter(dut, index) == before + increment
