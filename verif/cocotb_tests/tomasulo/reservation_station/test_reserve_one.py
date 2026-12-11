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

"""Directed MEM_RS capacity check with DISPATCH_STATUS_RESERVE=1."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from .test_reservation_station import RS_DEPTH, _parse_op_value, setup_test
from ..tomasulo_wrapper.tomasulo_interface import RS_MEM


class ReserveOneOverbookError(AssertionError):
    """ISSUE2INT 2. A full station grants another dispatch with reserve one."""


@cocotb.test(expect_error=ReserveOneOverbookError)
async def test_reserve_one_after_last_pair(dut: Any) -> None:
    """A dispatcher obeying both exported flags must never overbook MEM_RS."""
    rs, _ = await setup_test(dut)
    # Keep issue blocked. Allocation uses the vacancies before each edge.
    ready = dict(
        rs_type=RS_MEM,
        src1_ready=True,
        src2_ready=True,
        src3_ready=True,
        mem_size=3,
        use_imm=True,
    )
    load = dict(**ready, op=_parse_op_value("LOAD"), mem_needs_lq=True)
    for tag in range(0, RS_DEPTH, 2):
        assert rs.count == tag and not rs.full and not rs.full_for_2
        rs.drive_dispatch(rob_tag=tag, **load)
        rs.drive_dispatch_2(intent_1=True, rob_tag=tag + 1, **load)
        await rs.step()
        dut._log.info(
            "pair %d/%d count=%d full=%d full_for_2=%d",
            tag,
            tag + 1,
            rs.count,
            rs.full,
            rs.full_for_2,
        )

    rs.clear_dispatch_2()
    rs.clear_dispatch()
    assert rs.count == RS_DEPTH and rs.full_for_2
    if not rs.full:
        # Observe the would-be write before the trusted-dispatch assertion
        # fires on the next edge. No illegal write is needed to see the bug.
        rs.drive_dispatch(
            rob_tag=RS_DEPTH,
            op=_parse_op_value("STORE"),
            mem_needs_sq=True,
            **ready,
        )
        await Timer(1, unit="ps")
        next_count = int(dut.count_next.value)
        assert dut.dispatch_fire.value and next_count == RS_DEPTH + 1
        raise ReserveOneOverbookError(
            f"count={rs.count} full=0 store fire=1 row={int(dut.free_idx.value)} next={next_count}"
        )
