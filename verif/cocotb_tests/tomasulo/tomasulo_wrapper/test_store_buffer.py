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

"""Exercise the real SQ, post-commit write buffer, LQ and ROB together.

Hold the acknowledgement of a single cached SW. The SQ has already freed its
entry and the cache reports no pending store, so only the buffer can supply
the stored word or enforce ordering. Cached probe reads can return stale data.
The memory peer checks the write port payload before accepting each drain.
"""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import AllocationRequest
from .test_tomasulo_wrapper import _read_cdb_lanes, wait_for_commit, wbeat
from .tomasulo_interface import (
    Atomic,
    RS_MEM,
    StoreWrite,
    TomasuloInterface,
    instr_op_value,
)

CACHED = 0x8000_4000
OTHER = CACHED + 0x100
DEVICE = 0x4000_0008
WORD = 0x1234_5678
READ_WORD = 7
AMO_RESULT = READ_WORD + WORD
CMOS = {"CBO_INVAL": 0, "CBO_CLEAN": 1, "CBO_FLUSH": 2}


async def dispatch(
    tb: TomasuloInterface, op: str, address: int, *, size: int = 2
) -> int:
    """Allocate at the ROB, record expectations and present the memory dispatch packet."""
    store = op in CMOS or op in ("STORE", "SC", "CBO_ZERO")
    req = AllocationRequest(
        pc=0x1000 if address == CACHED and store else 0x1004,
        rs_type=RS_MEM,
        is_store=store,
        is_fence=op == "FENCE",
        is_fence_i=op == "FENCE_I",
        is_amo=op == "AMOADD",
        is_lr=op == "LR",
        is_sc=op == "SC",
        dest_reg=5,
        dest_valid=op in ("LOAD", "LR", "AMOADD", "SC"),
    )
    tag = await tb.dispatch(req)
    if op in ("LR", "AMOADD", "SC"):
        kind = "amo" if req.is_amo else op.lower()
        value = AMO_RESULT if req.is_amo else WORD
        tb.atomic = Atomic(kind, tag, address, size, value, req.pc, req.dest_reg)
    # The buffer emits tag zero for its drains, including cached CBO.ZERO.
    if op == "CBO_ZERO":
        tb.stores[0] = StoreWrite(address, 3, 0, buffered=True)
    elif op == "STORE" and address == CACHED:
        tb.stores[0] = StoreWrite(address, size, WORD, buffered=True)
    elif op == "SC":
        tb.stores[tag] = StoreWrite(address, size, WORD, sc=True)
    elif op == "STORE" and address == DEVICE:
        tb.stores[tag] = StoreWrite(address, size, WORD, cached=False, mmio=True)
    tb.drive_rs_dispatch(
        RS_MEM,
        rob_tag=tag,
        op=instr_op_value(op),
        src1_ready=True,
        src1_value=address,
        src2_ready=True,
        src2_value=WORD,
        src3_ready=True,
        use_imm=True,
        mem_needs_sq=store,
        mem_size=0 if op in CMOS else size,
        mem_signed=False,
    )
    await tb.step()
    tb.clear_rs_dispatch()
    return tag


async def finish_read(tb: TomasuloInterface, tag: int, *, amo: bool) -> None:
    """Accept an LR.W or AMOADD.W and check its memory effect and retirement."""
    for _ in range(32):
        request = tb.read_lq_mem_request()
        if request["en"]:
            break
        await tb.step()
    assert request["en"] and request["addr"] == OTHER
    await tb.step()
    tb.drive_lq_mem_response(READ_WORD)
    await tb.step()
    tb.clear_lq_mem_response()
    if amo:
        for _ in range(16):
            write = tb.read_amo_mem_write()
            if write["en"]:
                break
            await tb.step()
        assert write == {
            "en": True,
            "addr": OTHER,
            "data": wbeat(AMO_RESULT),
            "tag": tag,
            "dword": False,
            "cached": True,
        }
        tb.drive_amo_mem_write_done()
        await tb.step()
        tb.clear_amo_mem_write_done()
    commit = await wait_for_commit(tb)
    assert commit["tag"] == tag and commit["value"] == READ_WORD
    if amo:
        assert tb.atomic and tb.atomic.installed and tb.image[OTHER] == AMO_RESULT
    else:
        tb.check_reservation()


async def buffered_store(dut: Any, *, reserve: bool = False) -> TomasuloInterface:
    """Retire a cached word store and accept its drain, withholding only done."""
    Clock(dut.i_clk, 10, unit="ns").start()
    tb = TomasuloInterface(dut)
    tb.model_coherent_cache = True
    await tb.reset_dut()
    tb.set_fu_ready(RS_MEM, True)
    dut.i_cmo_ready.value = 0
    dut.i_cmo_done.value = 0
    if reserve:
        tag = await dispatch(tb, "LR", OTHER)
        await finish_read(tb, tag, amo=False)
        assert dut.o_coherent_reservation_valid.value
        tb.atomic = None

    dut.i_coherent_store_ready.value = 0
    tag = await dispatch(tb, "STORE", CACHED)
    commit = await wait_for_commit(tb)
    assert commit["tag"] == tag
    for _ in range(32):
        assert not dut.o_sq_mem_write_en.value
        if tb.sq_empty and int(dut.wbuf_count.value) == 1:
            break
        await tb.step()
    assert tb.rob_empty and tb.sq_empty and int(dut.wbuf_count.value) == 1
    assert not tb.sq_committed_empty
    dut.i_coherent_store_ready.value = 1
    for _ in range(16):
        write = tb.read_sq_mem_write()
        if write["en"]:
            break
        await tb.step()
    assert write["en"] and write["addr"] == CACHED
    assert write["byte_en"] == 0x0F and write["data"] & 0xFFFF_FFFF == WORD
    assert dut.wbuf_drain_write.value and dut.o_sq_mem_write_is_cached.value
    assert not dut.o_coherent_write_zero.value
    await tb.step()
    assert tb.write_outstanding == 0 and not tb.stores
    return tb


def check_held(tb: TomasuloInterface, *, allow_zero: bool = False) -> None:
    """Check that the outstanding drain alone holds committed-empty low."""
    dut = tb.dut
    assert not dut.i_coherent_store_pending.value
    assert tb.write_outstanding == 0
    count = int(dut.wbuf_count.value)
    assert count == 1 or (allow_zero and count == 2)
    assert not dut.lq_sq_empty.value
    assert not tb.sq_committed_empty and not dut.o_sq_committed_empty_trap.value
    assert not dut.o_sq_mem_write_en.value and not dut.o_cmo_valid.value
    assert not dut.o_amo_mem_write_en.value and not dut.o_coherent_sc_valid.value
    assert not dut.o_coherent_arm_valid.value and not dut.o_fence_i_sync_req.value
    assert not dut.o_trap_pending.value


@cocotb.test()
@cocotb.parametrize(size=[2, 3])
async def test_buffered_load(dut: Any, size: int) -> None:
    """Forward an LW before done. An LD must reject stale reads and retry."""
    tb = await buffered_store(dut)
    tag = await dispatch(tb, "LOAD", CACHED, size=size)
    full = size == 2
    fresh = (0xBBCC_DDEE << 32) | WORD
    stale = 0xDEAD_BEEF_DEAD_BEEF
    replies: dict[int, tuple[int, int]] = {}
    matches = 0
    probes = 0
    committed = []
    release = 16
    for cycle in range(40):
        if cycle == release:
            tb.drive_sq_mem_write_done()
        if cycle in replies:
            slot, data = replies.pop(cycle)
            tb.drive_lq_mem_response(data, cached=True, slot=slot, dword=True)
        await Timer(1, unit="ps")
        held = cycle <= release
        if held:
            check_held(tb)
            assert tb.sq_empty
            result = int(dut.wbuf_forward.value)
            if result >> 65:
                matches += 1
                assert bool((result >> 64) & 1) == full
                assert not (int(dut.sq_forward_sq.value) >> 65)
        else:
            assert tb.sq_committed_empty and not int(dut.wbuf_count.value)
        request = tb.read_lq_mem_request()
        if request["en"]:
            assert request["addr"] == CACHED
            # Return speculative data after the verdict, even for a dropped
            # probe. Only a read launched after the drain can see the store.
            probes += int(held)
            replies[cycle + 2] = (request["id"], stale if held else fresh)
        for cdb in _read_cdb_lanes(dut):
            if cdb.valid:
                assert cdb.tag == tag and cdb.value == (WORD if full else fresh)
                assert held == full
        if tb.commit_valid:
            assert held == full
            commit = tb.read_commit()
            committed.append((commit["tag"], commit["value"]))
        await tb.step()
        tb.clear_lq_mem_response()
        tb.clear_sq_mem_write_done()
    assert matches, "load never probed a buffered dword with an empty SQ"
    assert probes, "no speculative read competed with the buffer verdict"
    assert committed == [(tag, WORD if full else fresh)] and tb.rob_empty
    assert tb.write_outstanding is None and not tb.stores


@cocotb.test()
@cocotb.parametrize(
    op=["FENCE", "FENCE_I", "LR", "AMOADD", "SC", *CMOS, "CBO_ZERO", "STORE"]
)
async def test_drain_order(dut: Any, op: str) -> None:
    """Check issue and retirement while a retired SW waits for its drain."""
    tb = await buffered_store(dut, reserve=op == "SC")
    dut.i_fence_i_sync_done.value = 0
    dut.i_uncached_store_shield.value = 1
    address = DEVICE if op == "STORE" else OTHER
    tag = await dispatch(tb, op, address)
    issued = False
    for cycle in range(16):
        if cycle == 15:
            tb.drive_sq_mem_write_done()
        await Timer(1, unit="ps")
        check_held(tb, allow_zero=op == "CBO_ZERO")
        assert not dut.o_lq_mem_read_en.value
        if op == "FENCE":
            # Plain FENCE waits at the ROB without occupying a MEM_RS row.
            assert tb.rs_count_for(RS_MEM) == 0
        issue = tb.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            assert issue["rob_tag"] == tag
            issued = True
        # Zicbom retires into the SQ. Its request to the home must wait.
        # A cached CBO.ZERO can enter the buffer but must drain alone.
        if op not in CMOS and op != "CBO_ZERO":
            assert not tb.commit_valid and tb.rob_count == 1
        if cycle == 15:
            assert issued == (op != "FENCE")
            if op in CMOS or op == "STORE":
                assert dut.sq_waits_drain.value and tb.sq_count == 1
            if op in CMOS:
                assert tb.rob_empty
            if op == "CBO_ZERO":
                assert tb.rob_empty and tb.sq_empty and int(dut.wbuf_count.value) == 2
        await tb.step()
    tb.clear_sq_mem_write_done()
    assert int(dut.wbuf_count.value) == int(op == "CBO_ZERO")

    if op in ("LR", "AMOADD"):
        await finish_read(tb, tag, amo=op == "AMOADD")
    elif op in CMOS:
        for _ in range(16):
            if dut.o_cmo_valid.value:
                break
            await tb.step()
        assert dut.o_cmo_valid.value and int(dut.o_cmo_kind.value) == CMOS[op]
        assert int(dut.o_cmo_addr.value) == address
        dut.i_cmo_ready.value = 1
        await tb.step()
        dut.i_cmo_ready.value = 0
        dut.i_cmo_done.value = 1
        await tb.step()
        dut.i_cmo_done.value = 0
    elif op in ("STORE", "SC", "CBO_ZERO"):
        if op == "SC":
            commit = await wait_for_commit(tb)
            assert commit["tag"] == tag and commit["value"] == 0
        for _ in range(32):
            write = tb.read_sq_mem_write()
            if write["en"]:
                break
            await tb.step()
        assert write["en"] and write["addr"] == address
        assert bool(dut.o_coherent_write_sc.value) == (op == "SC")
        assert bool(dut.o_sq_mem_write_is_mmio.value) == (op == "STORE")
        assert bool(dut.wbuf_drain_write.value) == (op == "CBO_ZERO")
        assert bool(dut.o_coherent_write_zero.value) == (op == "CBO_ZERO")
        if op == "CBO_ZERO":
            assert write["byte_en"] == 0xFF and write["data"] == 0
        await tb.step()
        tb.drive_sq_mem_write_done()
        await tb.step()
        tb.clear_sq_mem_write_done()
        if op == "STORE":
            assert (await wait_for_commit(tb))["tag"] == tag
    else:
        if op == "FENCE_I":
            for _ in range(16):
                if dut.o_fence_i_sync_req.value:
                    break
                await tb.step()
            assert dut.o_fence_i_sync_req.value and not tb.commit_valid
            dut.i_fence_i_sync_done.value = 1
        assert (await wait_for_commit(tb))["tag"] == tag
    for _ in range(8):
        await tb.step()
    assert tb.rob_empty and tb.sq_empty and tb.sq_committed_empty
    assert tb.write_outstanding is None and not tb.stores
