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

"""Directed MEM_RS capacity and operand checks with DISPATCH_STATUS_RESERVE=1."""

from typing import Any

import cocotb
from config import RVY
from models.rvy_cap_model import ROOT_META, pack

from .test_reservation_station import RS_DEPTH, _parse_op_value, setup_test
from ..tomasulo_wrapper.tomasulo_interface import RS_MEM


@cocotb.test()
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
    assert (rs.count, rs.full, rs.full_for_2) == (RS_DEPTH, True, True)

    # Only one row is free after the first issue. Accept a single store in
    # that row and check all eight loads leave exactly once.
    rs.set_fu_ready()
    await rs.step()
    assert (rs.count, rs.full, rs.full_for_2) == (RS_DEPTH - 1, False, True)
    assert rs.issue_valid and rs.read_issue()["rob_tag"] == 0
    rs.set_fu_ready(False)
    rs.drive_dispatch(
        rob_tag=RS_DEPTH, op=_parse_op_value("STORE"), mem_needs_sq=True, **ready
    )
    await rs.step()
    rs.clear_dispatch()
    assert (rs.count, rs.full, rs.full_for_2) == (RS_DEPTH, True, True)
    rs.set_fu_ready()
    for tag in (RS_DEPTH, *range(1, RS_DEPTH)):
        await rs.step()
        issue = rs.read_issue()
        assert issue["valid"] and issue["rob_tag"] == tag
        assert issue["op"] == _parse_op_value("STORE" if tag == RS_DEPTH else "LOAD")
    assert rs.count == 0


@cocotb.test(skip=not RVY)
async def test_memory_bounds_follow_src1(dut: Any) -> None:
    """Hold the range check request across stalls for each source of src1."""
    rs, _ = await setup_test(dut)
    addr = 0x2000
    finite = ROOT_META | (1 << 26) | (1 << 20)
    values = (
        (pack(addr, finite), True),
        (pack(addr), False),
        (pack(addr, finite, tag=False), False),
        (pack(addr, finite | (1 << 27)), False),
        (pack(addr, finite | (1 << 53)), False),
    )
    for source in ("entry", "cdb0", "cdb1", "alu0", "alu1"):
        for value, expected in values:
            rs.set_fu_ready()
            rs.drive_dispatch(
                rob_tag=7,
                rs_type=RS_MEM,
                op=_parse_op_value("LOAD"),
                src1_tag=3,
                src1_ready=source == "entry",
                src1_value=value if source == "entry" else 0,
                src2_ready=True,
                src3_ready=True,
                mem_needs_lq=True,
                mem_size=3,
                use_imm=True,
            )
            await rs.step()
            rs.clear_dispatch()
            if source == "cdb0":
                rs.drive_cdb(3, value)
            elif source == "cdb1":
                rs.drive_cdb_2(3, value)
            elif source in ("alu0", "alu1"):
                lane = int(source[-1])
                dut.i_b2b_lane_tag.value = 3 << (5 * lane)
                dut.i_b2b_lane_valid.value = 1 << lane
                dut.i_b2b_lane_admitted.value = 1 << lane
                bus = dut.i_b2b_value if lane == 0 else dut.i_b2b_value_2
                bus.value = value
            await rs.step()
            assert rs.issue_valid, source
            assert rs.read_issue()["src1_value"] == value, source
            assert int(dut.o_mem_bounds_pending.value) == expected, (source, hex(value))
            rs.clear_cdb()
            rs.clear_cdb_2()
            dut.i_b2b_lane_valid.value = 0
            dut.i_b2b_lane_admitted.value = 0
            dut.i_b2b_value.value = 0
            dut.i_b2b_value_2.value = 0
            rs.set_fu_ready(False)
            await rs.step()
            assert int(dut.o_issue_staged.value)
            assert rs.read_issue()["src1_value"] == value, source
            assert int(dut.o_mem_bounds_pending.value) == expected, (source, hex(value))
            rs.set_fu_ready()
            await rs.step()
            assert not rs.issue_valid
