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
A load of the other word of the dword reads memory beside the buffered store,
and the old beat it receives must stay out of the L0.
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
    tb: TomasuloInterface, op: str, address: int, *, size: int = 2, data: int = WORD
) -> int:
    """Allocate at the ROB, record expectations and present the memory dispatch packet."""
    store = op in CMOS or op in ("STORE", "SC", "CBO_ZERO")
    req = AllocationRequest(
        pc=0x1000 if address & ~7 == CACHED and store else 0x1004,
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
    elif op == "STORE" and address & ~7 == CACHED:
        tb.stores[0] = StoreWrite(address, size, data, buffered=True)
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
        src2_value=data,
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


async def absorb_store(
    tb: TomasuloInterface, address: int, *, data: int = WORD, entries: int = 1
) -> None:
    """Retire a cached word store into the buffer and hold it there undrained."""
    dut = tb.dut
    dut.i_coherent_store_ready.value = 0
    tag = await dispatch(tb, "STORE", address, data=data)
    commit = await wait_for_commit(tb)
    assert commit["tag"] == tag
    for _ in range(32):
        assert not dut.o_sq_mem_write_en.value
        if tb.sq_empty and int(dut.wbuf_count.value) == entries:
            break
        await tb.step()
    assert tb.rob_empty and tb.sq_empty and int(dut.wbuf_count.value) == entries
    assert not tb.sq_committed_empty


async def accept_drain(tb: TomasuloInterface, address: int, data: int = WORD) -> None:
    """Grant the buffer its credit and accept one word drain without a done."""
    dut = tb.dut
    dut.i_coherent_store_ready.value = 1
    for _ in range(16):
        write = tb.read_sq_mem_write()
        if write["en"]:
            break
        await tb.step()
    lane = address & 4
    assert write["en"] and write["addr"] == address & ~7
    assert write["byte_en"] == 0x0F << lane
    assert write["data"] >> (8 * lane) & 0xFFFF_FFFF == data
    assert dut.wbuf_drain_write.value and dut.o_sq_mem_write_is_cached.value
    assert not dut.o_coherent_write_zero.value
    await tb.step()
    assert tb.write_outstanding == 0 and not tb.stores


async def start_bench(dut: Any) -> TomasuloInterface:
    """Reset the wrapper with a modeled coherent cache and an idle CMO port."""
    Clock(dut.i_clk, 10, unit="ns").start()
    tb = TomasuloInterface(dut)
    tb.model_coherent_cache = True
    await tb.reset_dut()
    tb.set_fu_ready(RS_MEM, True)
    dut.i_cmo_ready.value = 0
    dut.i_cmo_done.value = 0
    return tb


async def buffered_store(dut: Any, *, reserve: bool = False) -> TomasuloInterface:
    """Retire a cached word store and accept its drain, withholding only done."""
    tb = await start_bench(dut)
    if reserve:
        tag = await dispatch(tb, "LR", OTHER)
        await finish_read(tb, tag, amo=False)
        assert dut.o_coherent_reservation_valid.value
        tb.atomic = None
    await absorb_store(tb, CACHED)
    await accept_drain(tb, CACHED)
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


async def run_load(
    tb: TomasuloInterface,
    address: int,
    expected: int,
    *,
    size: int = 2,
    beat: int | None = None,
    vetoed: bool = False,
    late_done: bool = False,
    forwards: bool = False,
) -> None:
    """Run one load to retirement and check its source, value and L0 fill.

    beat answers the read. Without one, the load takes its value from the
    buffer if forwards is set, and from the L0 otherwise. With late_done the
    buffer's outstanding drain completes, and its entry frees, after the read
    launched and before the beat arrives.
    """
    dut = tb.dut
    tag = await dispatch(tb, "LOAD", address, size=size)
    replies: dict[int, int] = {}
    matched = committed = False
    reads = fills = 0
    value = None
    for cycle in range(48):
        if late_done and cycle + 1 in replies:
            tb.drive_sq_mem_write_done()
        if cycle in replies:
            answer = 0xDEAD_BEEF_DEAD_BEEF if beat is None else beat
            slot = replies.pop(cycle)
            tb.drive_lq_mem_response(answer, cached=True, slot=slot, dword=True)
        await Timer(1, unit="ps")
        request = tb.read_lq_mem_request()
        if request["en"]:
            # A read launched beside its probe is dropped if the buffer
            # forwards, and its answer goes nowhere.
            assert beat is not None or forwards, "the load must hit the L0"
            assert request["addr"] == address
            assert bool(dut.wbuf_fill_veto.value) == (vetoed or forwards)
            replies[cycle + 2] = request["id"]
            reads += 1
        fills += int(dut.lq_l0_fill.value)
        verdict = int(dut.sq_forward.value) >> 64
        matched |= verdict == 3
        assert verdict in ((0, 3) if forwards else (0,)), "the load must not wait"
        for cdb in _read_cdb_lanes(dut):
            if cdb.valid:
                assert cdb.tag == tag
                value = cdb.value
        if tb.commit_valid:
            commit = tb.read_commit()
            assert commit["tag"] == tag and commit["value"] == expected, hex(
                commit["value"]
            )
            committed = True
        await tb.step()
        tb.clear_lq_mem_response()
        tb.clear_sq_mem_write_done()
        if committed and not replies:
            break
    assert committed and value == expected and tb.rob_empty
    assert matched == forwards and reads <= 1
    assert reads or beat is None
    assert fills == int(beat is not None and not vetoed)


@cocotb.test()
@cocotb.parametrize(half=[0, 4], drained=[False, True])
async def test_adjacent_word(dut: Any, half: int, drained: bool) -> None:
    """Load the other word beside a buffered SW without a stall or an L0 fill."""
    old = 0x1122_3344_5566_7788
    new = old & ~(0xFFFF_FFFF << (8 * half)) | WORD << (8 * half)
    store, other = CACHED + half, CACHED + (half ^ 4)
    neighbor = old >> (8 * (half ^ 4)) & 0xFFFF_FFFF
    tb = await start_bench(dut)
    await absorb_store(tb, store)
    if drained:
        # The drain has written the L0's port, and the entry waits for done.
        await accept_drain(tb, store)
    waiting = dut.gen_store_wbuf.u_wbuf.fwd_wait_q
    # The L1D can still answer with the old beat. Its other word is current.
    await run_load(tb, other, neighbor, beat=old, vetoed=True, late_done=drained)
    assert not waiting.value
    if not drained:
        # The load finished while the entry stayed put, and no drain left.
        assert int(dut.wbuf_count.value) == 1 and tb.stores
        await run_load(tb, store, WORD, forwards=True)
        assert int(dut.wbuf_count.value) == 1 and tb.stores
        await accept_drain(tb, store)
        tb.drive_sq_mem_write_done()
        await tb.step()
        tb.clear_sq_mem_write_done()
    await tb.step()
    assert int(dut.wbuf_count.value) == 0 and tb.sq_committed_empty
    # The old beat never reached the L0: the stored word comes from memory,
    # that beat fills, and both words then hit.
    await run_load(tb, store, WORD, beat=new)
    await run_load(tb, store, WORD)
    await run_load(tb, other, neighbor)
    assert tb.write_outstanding is None and not tb.stores


@cocotb.test()
async def test_older_entry_forwards(dut: Any) -> None:
    """Pick the entry that holds the loaded word, not a younger one beside it."""
    upper = 0xAABB_CCDD
    tb = await buffered_store(dut)
    # The first entry is sealed by its drain, so the second store of the dword
    # opens another. The younger entry holds none of the lower word.
    await absorb_store(tb, CACHED + 4, data=upper, entries=2)
    await run_load(tb, CACHED, WORD, forwards=True)
    await run_load(tb, CACHED + 4, upper, forwards=True)
    assert int(dut.wbuf_count.value) == 2 and tb.stores

    # A dword needs both entries. It waits for the younger one to drain.
    full = upper << 32 | WORD
    tag = await dispatch(tb, "LOAD", CACHED, size=3)
    waits = 0
    replies: dict[int, tuple[int, int]] = {}
    committed = None
    for cycle in range(64):
        tb.clear_lq_mem_response()
        tb.clear_sq_mem_write_done()
        held = int(dut.wbuf_count.value) != 0
        # The memory peer takes one write at a time.
        dut.i_coherent_store_ready.value = int(tb.write_outstanding is None)
        if tb.write_outstanding is not None and cycle % 4 == 3:
            tb.drive_sq_mem_write_done()
        if cycle in replies:
            slot, beat = replies.pop(cycle)
            tb.drive_lq_mem_response(beat, cached=True, slot=slot, dword=True)
        await Timer(1, unit="ps")
        verdict = int(dut.wbuf_forward.value) >> 64
        assert verdict in (0, 2), "a partial entry cannot forward a dword"
        waits += verdict == 2
        request = tb.read_lq_mem_request()
        if request["en"]:
            replies[cycle + 2] = (
                request["id"],
                ~full & (1 << 64) - 1 if held else full,
            )
        if tb.commit_valid:
            assert not held
            committed = tb.read_commit()
        await tb.step()
        if committed:
            break
    tb.clear_lq_mem_response()
    tb.clear_sq_mem_write_done()
    assert waits and committed
    assert (committed["tag"], committed["value"]) == (tag, full)
    assert tb.rob_empty and tb.write_outstanding is None and not tb.stores
