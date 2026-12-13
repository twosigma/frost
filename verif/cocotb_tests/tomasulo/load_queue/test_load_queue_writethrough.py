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

from typing import Any
import cocotb
from cocotb.triggers import Timer
from .test_load_queue import (
    setup,
    alloc_and_addr,
    wait_for_fu_complete,
    accept_fu_complete,
)
from .test_load_queue_axi_errors import launch
from .lq_model import MEM_SIZE_DOUBLE, MEM_SIZE_WORD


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


@cocotb.test()
async def independent_ld_at_capture(dut: Any) -> None:
    """Only an aligned LD with a proven miss can skip the first probe."""
    interface, _ = await setup(dut)
    for name, key, known, enable, size, address, skip in (
        ("disjoint", 2, 1, 1, MEM_SIZE_DOUBLE, 0x5000, True),
        ("adjacent", 1, 1, 1, MEM_SIZE_DOUBLE, 0x5000, True),
        ("alias", 0, 1, 1, MEM_SIZE_DOUBLE, 0x5200, False),
        ("unknown or block store", 2, 0, 1, MEM_SIZE_DOUBLE, 0x5000, False),
        ("buffer or translation", 2, 1, 0, MEM_SIZE_DOUBLE, 0x5000, False),
        ("word", 2, 1, 1, MEM_SIZE_WORD, 0x5000, False),
        ("split", 2, 1, 1, MEM_SIZE_DOUBLE, 0x5004, False),
        ("outside Normal", 2, 1, 1, MEM_SIZE_DOUBLE, 0x80005000, False),
    ):
        await interface.reset_dut()
        dut.i_sq_exclude_enable.value = enable
        dut.i_sq_exclude_live.value = 1
        dut.i_sq_exclude_single.value = known
        dut.i_sq_exclude_key.value = key
        interface.drive_alloc(rob_tag=3, size=size)
        await interface.step()
        interface.clear_alloc()
        interface.drive_pre_issue(3)
        await interface.step()
        interface.clear_pre_issue()
        interface.drive_addr_update(3, address)
        await interface.step()
        interface.clear_addr_update()
        assert bool(dut.sq_check_pending.value), name
        assert bool(dut.sq_check_no_older_store_q.value) == skip, name
        assert bool(dut.sq_check_phase2.value) == skip, name
        if address & 7 == 0:
            assert bool(dut.o_sq_check_valid.value) != skip, name


@cocotb.test()
async def waiting_ld_retains_only_its_own_exclusion(dut: Any) -> None:
    """Keep the older load staged, then capture an LD from its stored address."""
    interface, model = await setup(dut)
    for disjoint, enabled in ((True, True), (False, True), (True, False)):
        model.reset()
        await interface.reset_dut()
        dut.i_sq_exclude_enable.value = 1
        dut.i_sq_exclude_live.value = 1
        dut.i_sq_exclude_single.value = 1
        dut.i_sq_exclude_key.value = int(disjoint)
        await alloc_and_addr(interface, model, 1, 0x5100)
        interface.drive_alloc(rob_tag=2, size=MEM_SIZE_DOUBLE)
        await interface.step()
        interface.clear_alloc()
        interface.drive_pre_issue(2)
        await interface.step()
        interface.clear_pre_issue()
        interface.drive_addr_update(2, 0x5000)
        await interface.step()
        interface.clear_addr_update()
        assert bool(dut.sq_check_pending.value)
        assert int(dut.sq_check_rob_tag_q.value) == 1

        # The buffer must still be empty at capture. An older load gets
        # to finish first even if the waiting LD has a proven miss.
        dut.i_sq_exclude_enable.value = enabled
        interface.drive_sq_all_older_known(True)
        await interface.step()
        assert bool(dut.sq_check_pending.value)
        assert int(dut.sq_check_rob_tag_q.value) == 2
        assert bool(dut.sq_check_phase2.value) == (disjoint and enabled)
