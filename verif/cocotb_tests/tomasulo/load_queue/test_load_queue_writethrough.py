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

"""Normal read-cache ordering, SQ exclusion, rejected SCs and store updates."""

import random
from collections import Counter
from typing import Any
import cocotb
from cocotb.triggers import Timer
from .test_load_queue import (
    setup,
    alloc_and_addr,
    wait_for_fu_complete,
    wait_for_mem_request,
    accept_fu_complete,
)
from .test_load_queue_axi_errors import launch
from .lq_interface import AMOADD_W, LR_W, LQInterface, pack_lq_addr_update
from .lq_model import (
    MEM_SIZE_BYTE,
    MEM_SIZE_HALF,
    MEM_SIZE_WORD,
    MEM_SIZE_DOUBLE,
    cached,
    load_unit_model,
)

from config import RVY


@cocotb.test()
async def rejected_sc_invalidates_only_its_dword(dut: Any) -> None:
    """Keep the saved address and hashed index across a flush and a bus change."""
    interface, model = await setup(dut)
    for addr, data in ((0x5010, 0x1234), (0x5018, 0x5678)):
        interface.drive_cache_invalidate(addr)
        dut.i_cache_store_data.value = data
        dut.i_cache_store_strb.value = 0xFF
        await interface.step()
    interface.clear_cache_invalidate()
    dut.i_cache_store_strb.value = 0
    await interface.step()
    dut.i_sc_fault_addr.value = 0x5018
    dut.i_sc_fault_valid.value = 1
    await Timer(1, unit="ns")
    assert not int(dut.l0_inval2_valid.value)
    await interface.step()
    dut.i_sc_fault_valid.value = 0
    dut.i_sc_fault_addr.value = 0x5010
    interface.drive_flush_all()
    await Timer(1, unit="ns")
    assert int(dut.l0_inval2_valid.value)
    assert int(dut.l0_inval2_addr.value) == 0x5018
    await interface.step()
    interface.clear_flush_all()
    assert not int(dut.l0_inval2_valid.value)

    await alloc_and_addr(interface, model, 1, 0x5010, size=MEM_SIZE_WORD)
    interface.drive_sq_all_older_known(True)
    interface.drive_sq_forward(match=False, can_forward=False)
    result = await wait_for_fu_complete(interface, max_cycles=16)
    assert result.valid and result.tag == 1 and result.value == 0x1234
    await accept_fu_complete(interface)
    await launch(interface, 2, 0x5018)
    interface.drive_mem_response(0xABCD)
    await interface.step()
    interface.clear_mem_response()
    result = await wait_for_fu_complete(interface, max_cycles=12)
    assert result.valid and result.tag == 2 and result.value == 0xABCD


@cocotb.test()
async def younger_hit_on_sc_clear_is_squashed(dut: Any) -> None:
    """Read speculative bytes on the clear edge, then reuse the tag after redirect."""
    interface, _ = await setup(dut)
    addr = 0x5018
    interface.drive_cache_invalidate(addr)
    dut.i_cache_store_data.value = 0xDEAD
    dut.i_cache_store_strb.value = 0xFF
    await interface.step()
    interface.clear_cache_invalidate()
    dut.i_cache_store_strb.value = 0
    interface.drive_alloc(1, size=MEM_SIZE_DOUBLE)
    await interface.step()
    interface.clear_alloc()
    interface.drive_pre_issue(1)
    await interface.step()
    interface.clear_pre_issue()
    interface.drive_sq_empty()
    interface.drive_addr_update(1, addr)
    dut.i_sc_fault_addr.value = addr
    dut.i_sc_fault_valid.value = 1
    await interface.step()
    dut.i_sc_fault_valid.value = 0
    interface.clear_addr_update()
    await Timer(1, unit="ns")
    assert int(dut.sc_inval_q.value) and int(dut.o_l0_hit.value)
    assert int(dut.cache_lookup_data.value) == 0xDEAD
    await interface.step()
    interface.drive_flush_all()
    await interface.step()
    interface.clear_flush_all()
    assert not interface.read_fu_complete().valid
    await launch(interface, 1, addr)
    interface.drive_mem_response(0xABCD)
    await interface.step()
    interface.clear_mem_response()
    result = await wait_for_fu_complete(interface, max_cycles=12)
    assert result.valid and result.tag == 1 and result.value == 0xABCD


@cocotb.test()
@cocotb.parametrize(dma_addr=[0x5018, 0x5060])
async def sc_clear_beats_fill_with_dma(dut: Any, dma_addr: int) -> None:
    """Port 2 must kill a same-dword fill even with the DMA port active."""
    interface, _ = await setup(dut)
    addr = 0x5018
    await launch(interface, 1, addr)
    dut.i_sc_fault_addr.value = addr
    dut.i_sc_fault_valid.value = 1
    await interface.step()
    dut.i_sc_fault_valid.value = 0
    dut.i_coh_inval_valid.value = 1
    dut.i_coh_inval_addr.value = dma_addr
    interface.drive_mem_response(0xDEAD)
    await Timer(1, unit="ns")
    assert int(dut.sc_inval_q.value) and int(dut.o_l0_fill.value)
    await interface.step()
    interface.clear_mem_response()
    dut.i_coh_inval_valid.value = 0
    interface.drive_flush_all()
    await interface.step()
    interface.clear_flush_all()
    await launch(interface, 2, addr)


@cocotb.test()
async def sc_clear_is_not_a_reservation_snoop(dut: Any) -> None:
    """Isolate the port 2 clear from the SC launch and the trap's own clear."""
    interface, _ = await setup(dut)
    await launch(interface, 1, 0x5018, is_lr=True)
    interface.drive_mem_response(0x1234)
    await interface.step()
    interface.clear_mem_response()
    assert interface.read_reservation_valid()
    dut.i_sc_fault_valid.value = 1
    dut.i_sc_fault_addr.value = 0x5018
    await interface.step()
    dut.i_sc_fault_valid.value = 0
    assert int(dut.sc_inval_q.value) and not int(dut.amo_reservation_inval.value)
    await interface.step()
    assert interface.read_reservation_valid()
    interface.drive_flush_all()
    await interface.step()
    assert not interface.read_reservation_valid()


@cocotb.test()
async def older_read_never_refills_after_overlapping_store(dut: Any) -> None:
    """Test both prior and simultaneous invalidation against an older reply."""
    for simultaneous in (False, True):
        interface, model = await setup(dut)
        dut.i_cache_store_strb.value = 0
        dut.i_l0_hit_allowed.value = 0
        await launch(interface, 1, 0x5000)
        interface.drive_mem_bus_busy(True)
        interface.drive_cache_invalidate(0x5000)
        dut.i_cache_store_data.value = 0x12345678
        dut.i_cache_store_strb.value = 255
        if not simultaneous:
            await interface.step()
            interface.clear_cache_invalidate()
            dut.i_cache_store_strb.value = 0
            for _ in range(8):
                await interface.step()
        interface.drive_mem_response(0x654321)
        await Timer(1, unit="ns")
        assert not int(dut.o_l0_fill.value)
        await interface.step()
        interface.clear_mem_response()
        interface.clear_cache_invalidate()
        dut.i_cache_store_strb.value = 0
        interface.drive_mem_bus_busy(False)
        result = await wait_for_fu_complete(interface, max_cycles=12)
        assert result.valid and result.tag == 1 and result.value == 0x654321
        await accept_fu_complete(interface)
        await alloc_and_addr(interface, model, 2, 0x5000, size=MEM_SIZE_WORD)
        interface.drive_sq_all_older_known(True)
        interface.drive_sq_forward(match=False, can_forward=False)
        for _ in range(16):
            assert not interface.read_mem_request()["en"]
            result = interface.read_fu_complete()
            if result.valid:
                break
            await interface.step()
        assert result.valid and result.tag == 2 and result.value == 0x12345678
        await accept_fu_complete(interface)


@cocotb.test()
async def fill_uses_selected_store_address(dut: Any) -> None:
    """Check the selected SQ or drain address on fast and cached fills."""
    interface, _ = await setup(dut)
    for addr in (0x5000, 0x80005000):
        for drain in (False, True):
            for block, offset in ((False, 0), (False, 8), (True, 8), (True, 64)):
                await interface.reset_dut()
                await launch(interface, 1, addr)
                other = addr if offset else addr + 64
                interface.drive_cache_invalidate(
                    other if drain else addr + offset, block=block
                )
                dut.i_cache_drain.value = int(drain)
                dut.i_cache_drain_addr.value = addr + offset if drain else other
                dut.i_cache_store_strb.value = 0
                interface.drive_mem_response(0x1234, cached=cached(addr))
                await Timer(1, unit="ns")
                expect_fill = offset >= (64 if block else 8)
                case = (hex(addr), drain, block, offset)
                assert bool(dut.o_l0_fill.value) == expect_fill, case
                await interface.step()
                interface.clear_mem_response()
                interface.clear_cache_invalidate()
                result = await wait_for_fu_complete(interface, max_cycles=12)
                assert result.valid and not result.exception, (case, result)
                assert result.tag == 1 and result.value == 0x1234, (case, result)
                assert not interface.mem_outstanding, case
                await accept_fu_complete(interface)


@cocotb.test()
async def unrelated_store_does_not_discard_valid_read_fill(dut: Any) -> None:
    """Track invalidations by address instead of dropping every busy-period fill."""
    interface, _ = await setup(dut)
    dut.i_cache_store_strb.value = 0
    await launch(interface, 1, 0x5000)
    interface.drive_cache_invalidate(0x5010)
    await interface.step()
    interface.clear_cache_invalidate()
    interface.drive_mem_response(0x11122334)
    await Timer(1, unit="ns")
    assert int(dut.o_l0_fill.value)
    await interface.step()
    interface.clear_mem_response()
    result = await wait_for_fu_complete(interface, max_cycles=12)
    assert result.valid and result.value == 0x11122334


@cocotb.test()
async def l0_hit_and_older_uncached_reply_keep_both_results(dut: Any) -> None:
    """Keep both results when an older Normal read completes alongside a hit."""
    interface, model = await setup(dut)
    dut.i_l0_hit_allowed.value = 0
    interface.drive_cache_invalidate(0x5000)
    dut.i_cache_store_data.value = 0x11223344
    dut.i_cache_store_strb.value = 255
    await interface.step()
    interface.clear_cache_invalidate()
    dut.i_cache_store_strb.value = 0
    await launch(interface, 1, 0x6008)
    interface.drive_mem_bus_busy(True)
    await alloc_and_addr(interface, model, 2, 0x5000, size=MEM_SIZE_WORD)
    interface.drive_sq_all_older_known(True)
    interface.drive_sq_forward(match=False, can_forward=False)
    for _ in range(6):
        await interface.step()
        assert not interface.read_fu_complete().valid
    dut.i_l0_hit_allowed.value = 1
    # Permission also enables the two-cycle SQ probe. Wait until the hit
    # is ready, then return the older read on that exact result-write edge.
    for _ in range(6):
        await Timer(1, unit="ns")
        if int(dut.o_l0_hit.value):
            break
        await interface.step()
    assert int(dut.o_l0_hit.value)
    interface.drive_mem_response(0x55667788)
    await Timer(1, unit="ns")
    assert not interface.read_mem_request()["en"]
    await interface.step()
    interface.clear_mem_response()
    seen = {}
    for _ in range(24):
        result = interface.read_fu_complete()
        if result.valid:
            assert result.tag not in seen and not result.exception
            seen[result.tag] = result.value
            interface.drive_result_accepted(True)
        else:
            interface.clear_result_accepted()
        await interface.step()
    interface.clear_result_accepted()
    assert seen == {1: 0x55667788, 2: 0x11223344}


def live_stores(
    interface: LQInterface,
    *keys: int,
    known: bool = True,
    buffered: tuple[int, ...] = (),
    block: bool = False,
) -> None:
    """Present the SQ's and the write buffer's beats, by address bits [8:3]."""
    dut = interface.dut
    interface.drive_wbuf_beats(*buffered, block=block)
    dut.i_sq_exclude_live.value = (1 << len(keys)) - 1
    dut.i_sq_exclude_single.value = (1 << len(keys)) - 1 if known else 0
    dut.i_sq_exclude_key.value = sum(key << (6 * i) for i, key in enumerate(keys))


async def deliver_address(
    interface: LQInterface,
    tag: int,
    address: int,
    *,
    mmio: bool = False,
    fault: int = 0,
) -> None:
    """Present the matching MEM-RS look-ahead one cycle before the AGU."""
    interface.drive_pre_issue(tag)
    await interface.step()
    interface.clear_pre_issue()
    interface.dut.i_addr_update.value = pack_lq_addr_update(
        valid=True, rob_tag=tag, address=address, is_mmio=mmio, fault_kind=fault
    )
    await interface.step()
    interface.clear_addr_update()


def check_capture(dut: Any, tag: int, skip: bool) -> None:
    """Check the actual capture edge, before a normal probe can settle."""
    assert dut.sq_check_pending.value
    assert int(dut.sq_check_rob_tag_q.value) == tag
    assert bool(dut.sq_check_no_older_store_q.value) == skip
    assert bool(dut.sq_check_phase2.value) == skip


@cocotb.test()
async def independent_integer_load_at_capture(dut: Any) -> None:
    """Check the first launch and the subsequent L0 hit at every aligned lane."""
    interface, _ = await setup(dut)
    # Every lane differs and every possible sign bit is set in the first beat.
    for beat, ld_key in ((0xF7E6D5C4B3A29180, 1), (0x7766554433221100, 2)):
        for size in (MEM_SIZE_BYTE, MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE):
            for offset in range(0, 8, 1 << size):
                address = 0x5000 + offset
                for signed in (False, True) if size != MEM_SIZE_DOUBLE else (False,):
                    expected = (
                        beat
                        if size == MEM_SIZE_DOUBLE
                        else load_unit_model(size, signed, address, beat)
                    )
                    await interface.reset_dut()
                    key = ld_key if size == MEM_SIZE_DOUBLE else (1 if signed else 2)
                    live_stores(interface, key, buffered=(3 - key,))
                    for tag in (1, 2):
                        interface.drive_alloc(tag, size=size, sign_ext=signed)
                        await interface.step()
                        interface.clear_alloc()
                        await deliver_address(interface, tag, address)
                        check_capture(dut, tag, True)
                        assert not dut.o_sq_check_valid.value
                        assert not dut.o_sq_check_capture_valid.value
                        request = interface.read_mem_request()
                        assert request["en"] == (tag == 1)
                        assert bool(dut.o_l0_hit.value) == (tag == 2)
                        if tag == 1:
                            assert (request["addr"], request["size"]) == (address, size)
                            await interface.step()
                            interface.drive_mem_response(beat, dword=True)
                            await interface.step()
                            interface.clear_mem_response()
                        result = await wait_for_fu_complete(interface)
                        assert (
                            result.valid and result.tag == tag and not result.exception
                        )
                        assert result.value == expected, (
                            size,
                            signed,
                            offset,
                            tag,
                            beat,
                        )
                        await accept_fu_complete(interface)


@cocotb.test()
async def cached_exclusion_and_forwarding(dut: Any) -> None:
    """Compare warm DDR hits at capture and after a probe, then forward over the hit.

    Loads 1 and 2 skip the probe beside stores in the SQ and in the write
    buffer. The buffer's veto stops load 3, an SQ store of the beat load 4 and
    a buffered store of the beat load 5.
    """
    interface, _ = await setup(dut)
    addr = 0x80005000
    old, fresh = 0x1122334455667788, 0xFEDCBA9876543210
    for tag, key, buffered, block in (
        (1, 1, (), False),
        (2, 1, (2, 3), False),
        (3, 1, (), True),
        (4, 0, (2,), False),
        (5, 1, (0,), False),
    ):
        live_stores(interface, key, buffered=buffered, block=block)
        interface.drive_alloc(tag, size=MEM_SIZE_DOUBLE)
        await interface.step()
        interface.clear_alloc()
        await deliver_address(interface, tag, addr)
        skip = tag in (1, 2)
        check_capture(dut, tag, skip)
        assert bool(dut.o_sq_check_valid.value) != skip
        assert bool(dut.o_l0_hit.value) == (tag == 2)
        request = interface.read_mem_request()
        assert request["en"] == (tag == 1)
        if tag == 1:
            assert request["addr"] == addr
            await interface.step()
            interface.drive_mem_response(old, cached=True, slot=request["id"])
            await interface.step()
            interface.clear_mem_response()
        elif not skip:
            await interface.step()
            interface.drive_sq_all_older_known()
            forward = tag in (4, 5)
            interface.drive_sq_forward(match=forward, can_forward=forward, data=fresh)
            await Timer(1, unit="ns")
            assert bool(dut.o_l0_hit.value) == (tag == 3)
            assert bool(dut.sq_do_forward.value) == forward
            assert not interface.read_mem_request()["en"]
        result = await wait_for_fu_complete(interface)
        assert result.valid and result.tag == tag and not result.exception
        assert result.value == (fresh if tag in (4, 5) else old)
        await accept_fu_complete(interface)
        interface.drive_sq_all_older_known(False)
        interface.clear_sq_forward()


async def finish_excluded_miss(
    interface: LQInterface, tag: int, address: int, value: int
) -> None:
    """Check the first read after release and supply a fresh memory value."""
    dut = interface.dut
    request = await wait_for_mem_request(interface, max_cycles=12, quiet_cdb=True)
    assert request["en"] and request["addr"] == address
    check_capture(dut, tag, True)
    assert not dut.o_sq_check_valid.value
    await interface.step()
    interface.drive_mem_response(value, cached=cached(address), slot=request["id"])
    await interface.step()
    interface.clear_mem_response()
    result = await wait_for_fu_complete(interface, max_cycles=12)
    assert result.valid and result.tag == tag and not result.exception
    assert result.value == value
    await accept_fu_complete(interface)


@cocotb.test()
async def disjoint_load_waits_for_read_fence(dut: Any) -> None:
    """Keep the store exclusion across a fence but discard the old L0 value."""
    interface, _ = await setup(dut)
    address = 0x5000
    dut.i_coh_query_addr.value = address
    interface.drive_cache_invalidate(address)
    dut.i_cache_store_data.value = 0xDEAD
    dut.i_cache_store_strb.value = 0xFF
    await interface.step()
    interface.clear_cache_invalidate()
    dut.i_cache_store_strb.value = 0
    interface.drive_rob_head_tag(30)
    dut.i_read_fence_valid.value = 1
    dut.i_read_fence_tag.value = 31
    interface.drive_sq_committed_empty(False)
    live_stores(interface, 1, buffered=(2,))
    interface.drive_alloc(2, size=MEM_SIZE_DOUBLE)
    await interface.step()
    interface.clear_alloc()
    await deliver_address(interface, 2, address)
    for _ in range(4):
        assert dut.o_coh_query_held.value
        assert not interface.read_mem_request()["en"]
        assert not interface.read_fu_complete().valid
        await interface.step()

    # The older stores drain. A younger SQ entry with an unknown address
    # cannot undo the beat exclusion captured for tag 2.
    interface.drive_sq_committed_empty(True)
    live_stores(interface)
    interface.drive_sq_empty()
    await interface.step()
    interface.drive_sq_empty(False)
    live_stores(interface, 0, known=False)
    interface.drive_rob_head_tag(31)
    await interface.step()
    assert not dut.o_coh_query_held.value
    assert not interface.read_mem_request()["en"]
    assert not interface.read_fu_complete().valid
    interface.drive_rob_head_tag(0)
    dut.i_read_fence_valid.value = 0
    await finish_excluded_miss(interface, 2, address, 0x1122334455667788)


@cocotb.test()
async def disjoint_load_waits_for_vector_store(dut: Any) -> None:
    """Hold a scalar SQ miss behind the second page of an older vector store."""
    interface, _ = await setup(dut)
    address = 0x80005000
    dut.i_coh_query_addr.value = address
    await launch(interface, 30, address)
    interface.drive_mem_response(0xDEAD, cached=True)
    await interface.step()
    interface.clear_mem_response()
    result = await wait_for_fu_complete(interface)
    assert result.valid and result.value == 0xDEAD
    await accept_fu_complete(interface)

    # The retired vector store covers sector 127 of page 0 and sector 0
    # of page 1. Both scalar store keys miss the load's dword.
    tag_bits = len(dut.i_rob_head_tag)
    seg_bits = (len(dut.i_vmt) // 4 - tag_bits - 3) // 2
    valid = 1 << (seg_bits - 1)
    first = valid | (0x80004 << 14) | (127 << 7) | 127
    second = valid | (0x80005 << 14)
    header = (3 << (tag_bits + 1)) | (31 << 1) | 1
    dut.i_vmt.value = (header << (2 * seg_bits)) | (second << seg_bits) | first
    interface.drive_rob_head_tag(0)
    interface.drive_sq_committed_empty(False)
    live_stores(interface, 8, buffered=(9,))
    interface.drive_alloc(1, size=MEM_SIZE_DOUBLE)
    await interface.step()
    interface.clear_alloc()
    await deliver_address(interface, 1, address)
    for _ in range(8):
        assert dut.o_coh_query_held.value
        assert not interface.read_mem_request()["en"]
        assert not interface.read_fu_complete().valid
        await interface.step()

    # Invalidate the cached copy before releasing the vector's range.
    dut.i_coh_inval_addr.value = address
    dut.i_coh_inval_valid.value = 1
    await interface.step()
    dut.i_coh_inval_valid.value = 0
    assert not dut.o_coh_query_held.value
    assert not interface.read_mem_request()["en"]
    dut.i_vmt.value = 0
    await finish_excluded_miss(interface, 1, address, 0x1234)


@cocotb.test()
async def cached_exclusion_respects_holds_and_flush(dut: Any) -> None:
    """Hold a disjoint load through a coherence cut, then squash it."""
    interface, _ = await setup(dut)
    live_stores(interface, 1)
    interface.drive_alloc(3, size=MEM_SIZE_DOUBLE)
    await interface.step()
    interface.clear_alloc()
    await deliver_address(interface, 3, 0x80005000)
    check_capture(dut, 3, True)
    dut.i_coherent_cut_hold.value = 1
    await Timer(1, unit="ns")
    assert not interface.read_mem_request()["en"]
    await interface.step()
    dut.i_coherent_cut_hold.value = 0
    interface.drive_partial_flush(2)
    await Timer(1, unit="ns")
    assert not interface.read_mem_request()["en"]
    await interface.step()
    interface.clear_partial_flush()
    assert not dut.sq_check_pending.value
    live_stores(interface, 0)
    interface.drive_alloc(3, size=MEM_SIZE_DOUBLE)
    await interface.step()
    interface.clear_alloc()
    await deliver_address(interface, 3, 0x80005000)
    check_capture(dut, 3, False)
    assert dut.o_sq_check_valid.value
    assert not interface.read_mem_request()["en"]


@cocotb.test()
async def exclusion_vetoes(dut: Any) -> None:
    """Reject misaligned or ineligible loads even with a disjoint key."""
    interface, _ = await setup(dut)
    for size in (MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE):
        for offset in range(8):
            if offset % (1 << size) == 0:
                continue
            await interface.reset_dut()
            live_stores(interface, 2)
            interface.drive_alloc(3, size=size)
            await interface.step()
            interface.clear_alloc()
            await deliver_address(interface, 3, 0x5000 + offset)
            check_capture(dut, 3, False)

    for kind, address in (
        ("fp", 0x5004),
        ("lr", 0x5004),
        ("amo", 0x5004),
        ("mmio", 0x5004),
        ("fault", 0x5004),
        ("debug", 0x17C04),
        ("device", 0x40000004),
        ("fp", 0x80005004),
        ("lr", 0x80005004),
        ("amo", 0x80005004),
        ("fault", 0x80005004),
        ("nc", 0xC0005004),
        ("io", 0x5004),
        ("alias_without_pbmt", 0xC0005004),
        ("cross_dword", 0x80005006),
        ("cross_page", 0x80005FFE),
    ):
        await interface.reset_dut()
        interface.drive_rob_head_tag(3)
        live_stores(interface, 2)
        interface.drive_alloc(
            3,
            size=MEM_SIZE_WORD,
            is_fp=kind == "fp",
            is_lr=kind == "lr",
            is_amo=kind == "amo",
            amo_op=LR_W if kind == "lr" else AMOADD_W,
        )
        await interface.step()
        interface.clear_alloc()
        dut.i_addr_update_pbmt_io.value = int(kind == "io")
        await deliver_address(
            interface,
            3,
            address,
            mmio=kind in ("mmio", "io", "nc"),
            fault=2 if kind == "fault" else 0,
        )
        check_capture(dut, 3, False)


@cocotb.test(skip=not RVY)
async def capability_load_always_probes(dut: Any) -> None:
    """Probe for every capability load: it reads two dwords, not one key's."""
    interface, _ = await setup(dut)
    for cap, keys, buffered, skip in (
        (0, (1,), (), True),  # a dword load beside a store of the other dword
        (1, (1,), (), False),  # the store writes the granule's high dword
        (1, (2,), (), False),  # disjoint, but the shortcut is not for this width
        (0, (), (1,), True),  # the same three with the store in the write buffer
        (1, (), (1,), False),
        (1, (), (2,), False),
    ):
        await interface.reset_dut()
        live_stores(interface, *keys, buffered=buffered)
        dut.i_alloc_cap.value = cap
        interface.drive_alloc(3, size=MEM_SIZE_DOUBLE)
        await interface.step()
        interface.clear_alloc()
        dut.i_alloc_cap.value = 0
        await deliver_address(interface, 3, 0x5000)
        check_capture(dut, 3, skip)
        assert interface.read_mem_request()["en"] == skip
        if not skip:
            assert dut.o_sq_check_valid.value and dut.o_sq_check_cap.value


@cocotb.test()
async def conservative_beat_probe(dut: Any) -> None:
    """Even a byte at the opposite end of a possible store beat must probe."""
    interface, _ = await setup(dut)
    for keys, known, buffered, block, base in (
        ((0,), True, (), False, 0x5000),  # same beat
        ((0,), True, (), False, 0x5200),  # equal six-bit key
        ((1, 16), True, (), False, 0x5000),  # different stores match each key group
        ((2,), False, (), False, 0x5000),  # unknown or multi-beat store
        ((2,), True, (0,), False, 0x5000),  # same beat in the write buffer
        ((2,), True, (3, 0), False, 0x80005200),  # equal key in the buffer
        ((2,), True, (1, 16), False, 0x5000),  # buffered stores match each group
        ((2,), True, (), True, 0x5000),  # the buffer's veto alone
        ((), True, (0,), False, 0x5000),  # only the buffer holds a store
        ((), True, (), True, 0x5000),
    ):
        for size in (MEM_SIZE_BYTE, MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE):
            await interface.reset_dut()
            live_stores(interface, *keys, known=known, buffered=buffered, block=block)
            interface.drive_alloc(3, size=size, sign_ext=True)
            await interface.step()
            interface.clear_alloc()
            await deliver_address(interface, 3, base + 8 - (1 << size))
            check_capture(dut, 3, False)
            assert dut.o_sq_check_valid.value
            assert not interface.read_mem_request()["en"]


def misses(beat: int, stores: tuple[int, ...]) -> bool:
    """Report a beat whose bits [6:3], or whose bits {[8:7],[5:4]}, no store has."""
    return any(all((s ^ beat) & bits for s in stores) for bits in (0b001111, 0b110110))


@cocotb.test()
async def buffered_beats_stop_only_possible_conflicts(dut: Any) -> None:
    """Compare the shortcut with random SQ and buffered beats around the load's.

    The SQ and the buffer are looked up separately, each with two key groups,
    so a load must miss one group in each. Many stores are one key bit away
    from the load, in the private write-through range and in cached DDR.
    """
    interface, _ = await setup(dut)
    rng = random.Random(0x5B0F)
    seen: Counter[str] = Counter()
    for _ in range(600):
        await interface.reset_dut()
        beat = rng.randrange(64)
        near = [beat ^ 1 << bit for bit in range(6)]
        queued = tuple(rng.choices([*near, *range(64)], k=rng.randrange(3)))
        buffered = tuple(
            rng.choices([beat, *near, *range(0, 64, 5)], k=rng.randrange(5))
        )
        block = rng.randrange(8) == 0
        size = rng.choice(
            (MEM_SIZE_BYTE, MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE)
        )
        address = rng.choice((0x5000, 0x80005000)) + rng.randrange(4) * 0x200
        address += beat * 8 + rng.randrange(0, 8, 1 << size)
        live_stores(interface, *queued, buffered=buffered, block=block)
        interface.drive_alloc(5, size=size)
        await interface.step()
        interface.clear_alloc()
        await deliver_address(interface, 5, address)
        skip = misses(beat, queued) and misses(beat, buffered) and not block
        assert not (skip and beat in queued + buffered)
        check_capture(dut, 5, skip)
        assert bool(dut.o_sq_check_valid.value) != skip
        assert interface.read_mem_request()["en"] == skip
        if skip:
            seen["skip beside the buffer" if buffered else "skip"] += 1
        elif misses(beat, queued) and not block:
            seen["same beat" if beat in buffered else "key groups"] += 1
        else:
            seen["veto" if misses(beat, queued + buffered) else "SQ"] += 1
    dut._log.info(f"Loads by outcome: {dict(seen)}")
    assert min(seen[k] for k in ("skip beside the buffer", "same beat", "veto")) > 20
    assert seen["skip"] and seen["key groups"] and seen["SQ"], seen


@cocotb.test()
async def waiting_load_retains_only_its_own_exclusion(dut: Any) -> None:
    """Check a saved negative, a key collision and the buffer at address delivery.

    The buffer's beats count in the cycle the address arrives. A buffer that
    fills or vetoes afterwards leaves a saved negative alone, and one that
    empties afterwards does not turn a possible conflict into a negative.
    """
    interface, _ = await setup(dut)
    for size in (MEM_SIZE_BYTE, MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE):
        for disjoint, arrival, capture, skip in (
            (True, ((), False), ((), False), True),
            (False, ((), False), ((), False), False),
            (True, ((0, 2), False), ((3,), True), True),
            (True, ((), True), ((), False), False),
            (True, ((1,), False), ((), False), False),
        ):
            await interface.reset_dut()
            live_stores(interface, 0, buffered=arrival[0], block=arrival[1])
            # Keep the older load staged behind an unresolved store match.
            interface.drive_alloc(1, size=MEM_SIZE_WORD)
            interface.drive_alloc_2(2, size=size, sign_ext=True)
            await interface.step()
            interface.clear_alloc()
            interface.clear_alloc_2()
            await deliver_address(interface, 1, 0x5000)
            check_capture(dut, 1, False)
            interface.drive_sq_all_older_known(True)
            interface.drive_sq_forward(match=True, can_forward=False)
            address = (0x5010 if disjoint else 0x5208) - (1 << size)
            await deliver_address(interface, 2, address)
            assert int(dut.sq_check_rob_tag_q.value) == 1
            assert not interface.read_mem_request()["en"]
            # A surviving load keeps its saved result through partial recovery.
            interface.drive_partial_flush(2)
            await interface.step()
            interface.clear_partial_flush()
            live_stores(interface, 0, buffered=capture[0], block=capture[1])
            interface.clear_sq_forward()
            await Timer(1, unit="ns")
            assert interface.read_mem_request()["en"]
            await interface.step()
            check_capture(dut, 2, skip)
            assert bool(dut.o_sq_check_valid.value) != skip
            assert interface.read_mem_request()["en"] == skip

            # Without the shortcut the probe must settle before launch. Return
            # consecutive beats with distinct values and check both owners.
            interface.drive_mem_response(0x12345678)
            await interface.step()
            interface.clear_mem_response()
            if not skip:
                assert interface.read_mem_request()["en"]
                await interface.step()
            beat = 0x9586A7C8D9EA0B1C
            interface.drive_mem_response(beat, dword=True)
            await interface.step()
            interface.clear_mem_response()
            expected = (
                beat
                if size == MEM_SIZE_DOUBLE
                else load_unit_model(size, True, address, beat)
            )
            for tag, value in ((1, 0x12345678), (2, expected)):
                result = await wait_for_fu_complete(interface)
                assert result.valid and result.tag == tag and not result.exception
                assert result.value == value
                await accept_fu_complete(interface)
