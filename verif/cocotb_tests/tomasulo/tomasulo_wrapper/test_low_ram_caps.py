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

"""Order capability-width and dword accesses of one granule.

A load of ordinary low memory or of cached DDR may launch without a store
queue probe when no live store names its dword. Each case holds an older store
in the store queue and checks when the younger load reads memory.
"""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from models import rvy_cap_model

from .test_tomasulo_wrapper import (
    OP_LW,
    OP_SD,
    make_int_req,
    make_store_req,
    setup_test,
    ybase,
)
from .tomasulo_interface import RS_MEM

from config import RVY

GRANULE = 0x40C0
DDR_GRANULE = 0x8000_40C0
LOW, HIGH = 0x0123_4567_89AB_CDEF, 0xF01F_E800_1234_5678


async def access(tb: Any, address: int, *, store: bool, cap: bool) -> int:
    """Dispatch a dword or capability-width load or store; return its tag."""
    request = make_store_req(pc=0x1000) if store else make_int_req(pc=0x1004, rd=9)
    tag = await tb.dispatch(request)
    tb.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_SD if store else OP_LW,
        src1_ready=True,
        src1_value=ybase(address),
        src2_ready=True,
        src2_value=rvy_cap_model.pack(LOW) if store else 0,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_needs_sq=store,
        mem_size=3,
        mem_signed=False,
        rm=int(cap),
    )
    await tb.step()
    tb.clear_rs_dispatch()
    return int(tag)


async def reads_within(tb: Any, cycles: int) -> bool:
    """Step until the load reads memory, or for the given cycles."""
    for _ in range(cycles):
        await Timer(1, unit="ps")
        if tb.read_lq_mem_request()["en"]:
            return True
        await tb.step()
    return False


@cocotb.test(skip=not RVY)
@cocotb.parametrize(
    (
        ("store_offset", "store_cap", "load_offset", "load_cap", "overlap"),
        [
            (8, False, 0, True, True),  # sd of the high dword, then ly
            (0, False, 0, True, True),  # sd of the low dword, then ly
            (0, True, 8, False, True),  # sy, then ld of the high dword
            (0, True, 0, False, True),  # sy, then ld of the low dword
            (16, False, 0, True, False),  # sd of the next granule, then ly
            (16, True, 8, False, False),  # sy of the next granule, then ld
        ],
    )
)
async def test_low_ram_granule_order(
    dut: Any,
    store_offset: int,
    store_cap: bool,
    load_offset: int,
    load_cap: bool,
    overlap: bool,
) -> None:
    """Hold a store's completion; only a load of another granule may read."""
    tb, _ = await setup_test(dut)
    tb.set_fu_ready(RS_MEM, True)
    await access(tb, GRANULE + store_offset, store=True, cap=store_cap)
    for _ in range(12):
        if int(dut.u_sq.sq_addr_valid.value):
            break
        await tb.step()
    else:
        raise TimeoutError("the store's address did not reach the store queue")
    tag = await access(tb, GRANULE + load_offset, store=False, cap=load_cap)
    assert await reads_within(tb, 30) == (not overlap)
    if overlap:
        # The store has left for memory by now and only its completion is held.
        assert not tb.sq_empty
        tb.drive_sq_mem_write_done()
        await tb.step()
        tb.clear_sq_mem_write_done()
        assert await reads_within(tb, 30)
    request = tb.read_lq_mem_request()
    assert request["addr"] == GRANULE + load_offset
    assert int(dut.o_lq_mem_read_cap.value) == int(load_cap)
    await tb.step()
    dut.i_lq_mem_read_hi.value = HIGH
    tb.drive_lq_mem_response(LOW, dword=True)
    await tb.step()
    tb.clear_lq_mem_response()
    dut.i_lq_mem_read_hi.value = 0
    for _ in range(20):
        cdb = tb.read_cdb_output()
        if cdb.valid and cdb.tag == tag:
            break
        await tb.step()
    else:
        raise TimeoutError("the load did not complete")
    assert not cdb.exception
    value = rvy_cap_model.pack(LOW, HIGH, False) if load_cap else LOW
    assert cdb.value == value, f"{cdb.value:#x}"


@cocotb.test(skip=not RVY)
@cocotb.parametrize(
    (
        ("store_offset", "store_cap", "load_offset", "load_cap", "overlap"),
        [
            (8, False, 0, True, True),  # sd of the high dword, then ly
            (0, False, 0, True, True),  # sd of the low dword, then ly
            (0, True, 8, False, True),  # sy, then ld of the high dword
            (0, True, 0, False, True),  # sy, then ld of the low dword
            (16, False, 0, True, False),  # sd of the next granule, then ly
            (16, True, 8, False, False),  # sy of the next granule, then ld
        ],
    )
)
async def test_ddr_granule_order(
    dut: Any,
    store_offset: int,
    store_cap: bool,
    load_offset: int,
    load_cap: bool,
    overlap: bool,
) -> None:
    """Hold a DDR store uncommitted; only a load of another granule may read.

    An older instruction that does not complete keeps the store in the store
    queue. A committed one would move to the write buffer, and the probe is
    skipped only while that buffer is empty.
    """
    tb, _ = await setup_test(dut)
    tb.set_fu_ready(RS_MEM, True)
    await tb.dispatch(make_int_req(pc=0x0FFC, rd=8))
    await access(tb, DDR_GRANULE + store_offset, store=True, cap=store_cap)
    for _ in range(12):
        if int(dut.u_sq.sq_addr_valid.value):
            break
        await tb.step()
    else:
        raise TimeoutError("the store's address did not reach the store queue")
    await access(tb, DDR_GRANULE + load_offset, store=False, cap=load_cap)
    assert await reads_within(tb, 30) == (not overlap)
    assert int(dut.u_sq.sq_valid.value), "the store left the store queue"
    if not overlap:
        request = tb.read_lq_mem_request()
        assert request["addr"] == DDR_GRANULE + load_offset
        assert int(dut.o_lq_mem_read_cap.value) == int(load_cap)
