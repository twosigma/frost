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

"""Score synthetic events at the local 0–63 snapshot and pulse ports."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import pack_fu_complete
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import FuComplete
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import (
    ROB_PERF_EVENT_FIELDS,
)

# Local indices follow the software event table (global index minus 42).
RESERVED = {8, 9, 19, 20, 47, 49, 62}
OCCUPANCY = (
    "o_rob_count",
    "o_lq_count",
    "o_sq_count",
    "o_rs_count",
    "o_mul_rs_count",
    "o_mem_rs_count",
    "o_fp_rs_count",
    "wbuf_count",
)
IDLE = dict(o_rs_empty=1, o_mul_rs_empty=1, o_fp_rs_empty=1, sq_committed_empty=1)


@cocotb.test()
async def test_event_deltas(dut: Any) -> None:
    """Compare every registered pulse and snapshot against directed cycle deltas."""
    for pin in dut:
        if pin._name.startswith("i_") and pin._name != "i_clk":
            pin.value = 0
    Clock(dut.i_clk, 10, unit="ns").start(start_high=False)
    total = [0] * 64
    snapshot = total.copy()
    pending: list[int] | None = None
    seen: set[int] = set()
    previous: set[str] = set()

    async def tick(
        *events: int,
        rob: tuple[str, ...] = (),
        capture: bool = True,
        reset: bool = False,
        pins: dict[str, int] | None = None,
    ) -> None:
        nonlocal snapshot, pending, previous
        pins = pins or {}
        assert set(rob) <= set(ROB_PERF_EVENT_FIELDS)
        dut.i_rst_n.value = int(not reset)
        dut.i_perf_snapshot_capture.value = int(capture)
        dut.i_rob_perf_events.value = sum(
            1 << bit
            for bit, field in enumerate(reversed(ROB_PERF_EVENT_FIELDS))
            if field in rob
        )
        for name in previous | pins.keys() | IDLE.keys():
            getattr(dut, f"i_{name}").value = pins.get(name, IDLE.get(name, 0))
        previous = set(pins)
        # A randomized clock can fall at startup before reset has been sampled.
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)

        delta = [0] * 64
        if reset:
            total[:] = delta
            snapshot = delta.copy()
            pending = None
        else:
            for index in events:
                delta[index] = 1
            for index, name in enumerate(OCCUPANCY, 25):
                delta[index] = pins.get(name, 0)
            for index, count in enumerate(delta):
                total[index] += count
                if count:
                    seen.add(index)
            # A request includes its own edge's events and becomes readable
            # one edge later. Live counting continues between requests.
            if pending is not None:
                snapshot = pending
            pending = total.copy() if capture else None

        expected = sum((count & 1) << index for index, count in enumerate(delta))
        assert int(dut.o_perf_event_pulse_q.value) == expected, (rob, pins, events)
        for index in (*range(64), 64, 255):
            dut.i_perf_counter_select.value = index
            await Timer(1, unit="ps")
            want = snapshot[index] if index < 64 else 0
            assert int(dut.o_perf_counter_data.value) == want, (index, rob, pins)

    await tick(reset=True)
    await tick(rob=("rob_empty",))
    for index, name in enumerate(
        ("total", "int", "branch", "mul", "mem_load", "mem_store", "mem_amo", "fp")
    ):
        extra = {1: (55,), 4: (38,)}.get(index, ())
        await tick(index, *extra, rob=("head_wait_" + name,))
    for index, name in enumerate(("csr", "fence", "wfi", "mret", "trap"), 10):
        await tick(index, rob=("commit_blocked_" + name,))

    # One pressure source at a time, empty or ready controls, then all
    # stalls together with a full SQ. Exercise even and odd increments.
    mem = pack_fu_complete(FuComplete(valid=True, tag=7, value=123))
    for index, name in ((15, ""), (16, "mul_"), (18, "fp_")):
        occupied = {f"o_{name}rs_empty": 0}
        ready = {f"{name or 'int_'}rs_fu_ready": 1}
        await tick(index, pins=occupied)
        await tick(pins=occupied | ready)
    await tick(pins=dict(mem_fu_to_adapter=mem))
    await tick(pins=dict(mem_adapter_result_pending=1))
    await tick(17, pins=dict(mem_fu_to_adapter=mem, mem_adapter_result_pending=1))
    await tick(pins=dict(sq_check_result_valid=1, sq_all_older_addrs_known=1))
    await tick(21, pins=dict(sq_check_result_valid=1))
    await tick(22, pins=dict(sq_committed_empty=0))
    await tick(23, pins=dict(o_sq_mem_write_en=1))
    await tick(24, pins=dict(o_lq_mem_read_en=1))
    await tick(33, pins=dict(wbuf_drain_write=1))
    await tick(34, pins=dict(lq_l0_hit=1))
    await tick(35, pins=dict(lq_l0_fill=1))
    await tick(
        0,
        4,
        15,
        16,
        17,
        18,
        21,
        22,
        38,
        43,
        rob=("head_wait_total", "head_wait_mem_load"),
        pins=dict(
            o_rs_empty=0,
            o_mul_rs_empty=0,
            o_fp_rs_empty=0,
            mem_fu_to_adapter=mem,
            mem_adapter_result_pending=1,
            sq_check_result_valid=1,
            lq_head_load_sq_disambig=1,
            sq_committed_empty=0,
            o_rob_count=32,
            o_sq_count=16,
            o_lq_count=8,
            o_rs_count=13,
            o_mul_rs_count=3,
            o_mem_rs_count=7,
            o_fp_rs_count=6,
            wbuf_count=4,
        ),
    )
    for name in OCCUPANCY:
        await tick(pins={name: 1})

    for index, reason in (
        (42, "addr_pending"),
        (43, "sq_disambig"),
        (44, "bus_blocked"),
        (45, "cdb_wait"),
        (46, "post_lq"),
        (48, "bb_bus_busy"),
        (50, "bb_sq_wait"),
        (51, "bb_staging"),
        (60, "bbs_other_in_staging"),
        (61, "bbs_launch_gated"),
        (63, "bbs_capture_gap"),
    ):
        detail = {"lq_head_load_" + reason: 1}
        await tick(pins=detail)
        await tick(
            4, 37, rob=("head_wait_mem_load",), pins=detail | {"lq_mem_outstanding": 1}
        )
        await tick(4, 38, index, rob=("head_wait_mem_load",), pins=detail)
    for index, (resident, ready_bit, staged) in enumerate(
        ((1, 0, 1), (1, 1, 0), (0, 0, 1), (0, 1, 0)), 52
    ):
        status = dict(
            int_rs_head_in_rs=resident,
            int_rs_head_rs_ready=ready_bit,
            int_rs_head_in_stage2=staged,
        )
        await tick(pins=status)
        await tick(1, index, rob=("head_wait_int",), pins=status)

    pair = ("head_and_next_done", "head_plus_one_done")
    await tick(39, rob=pair[1:])
    for index, reason in enumerate(
        ("head_serial", "next_serial", "next_branch_mispred", "next_branch_correct"), 56
    ):
        await tick(36, 39, index, rob=(*pair, "commit_2_blocked_" + reason))
    await tick(36, 39, 40, rob=(*pair, "commit_2_opportunity"))
    await tick(
        36, 39, 40, 41, rob=(*pair, "commit_2_opportunity", "commit_2_fire_actual")
    )
    await tick(capture=False, pins=dict(o_sq_count=16))
    await tick(capture=False, pins=dict(o_sq_count=15))
    await tick(pins=dict(o_sq_count=1))
    await tick(24, pins=dict(o_lq_mem_read_en=1))
    await tick(reset=True, pins=dict(o_sq_count=16, o_lq_mem_read_en=1))
    await tick(capture=False)
    await tick(23, pins=dict(o_sq_mem_write_en=1))
    await tick()
    assert seen == set(range(64)) - RESERVED
