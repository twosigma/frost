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

"""Fence retirement and cancellation with the ROB qualifying live SFENCE tags."""

from typing import Any

import cocotb
from cocotb.clock import Clock

from .reorder_buffer_interface import ReorderBufferInterface
from .reorder_buffer_model import AllocationRequest, CDBWrite

RS_MEM = 2


async def capture(rob: ReorderBufferInterface, tag: int, filters: int) -> None:
    """Deliver one issued filter at the MEM station boundary."""
    rob.dut.i_sfence_cap_valid.value = 1
    rob.dut.i_sfence_cap_tag.value = tag
    rob.dut.i_sfence_cap_data.value = filters
    await rob.step()
    rob.dut.i_sfence_cap_valid.value = 0


@cocotb.test()
async def test_flush_before_operands(dut: Any) -> None:
    """Reuse each allocation slot after a stale issue and inspect the retiring filter."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rob = ReorderBufferInterface(dut)

    async def allocate(pc: int, second: bool) -> int:
        fence = AllocationRequest(
            pc=pc, rs_type=RS_MEM, is_fence_i=True, is_sfence_vma=True
        )
        if second:
            rob.drive_alloc_request(AllocationRequest(pc=pc - 4))
            rob.drive_alloc_request_2(fence)
        else:
            rob.drive_alloc_request(fence)
        await rob.wait_rising()
        ready, first_tag, full = rob.read_alloc_response()
        assert ready and not full
        tag = first_tag
        if second:
            ready, tag, full = rob.read_alloc_response_2()
            assert ready and not full and first_tag != tag
        await rob.wait_falling()
        rob.clear_alloc_requests()
        return tag

    for mask in range(4):
        second = bool(mask & 1)
        await rob.reset_dut()
        rob.set_fence_i_sync_done(False)
        old = await allocate(0x1800, second)
        await rob.full_flush()
        assert rob.empty
        await capture(rob, old, (1 << 38) - 1)

        new = await allocate(0x2800, second)
        assert new == old
        if second:
            # Let the ordinary predecessor complete and retire by itself.
            rob.drive_cdb_write(CDBWrite(tag=rob.head_tag, value=0xC0DE))
            await rob.step()
            rob.clear_cdb_write()
            for _ in range(4):
                if rob.head_tag == new:
                    break
                await rob.step()
        for _ in range(3):
            assert rob.head_tag == new and rob.count == 1 and rob.head_done
            assert not (rob.commit_valid or rob.fence_i_sync_req or rob.sfence_window)
            await rob.step()

        # The capture and the TLB command have different packed layouts.
        # A non-x0 operand can select page or ASID zero.
        vpn = 0 if mask == 1 else 0x456789A
        asid = 0 if mask == 2 else 0x135
        rob.set_sq_committed_empty(False)
        await capture(rob, new, (asid << 29) | (vpn << 2) | mask)
        for _ in range(2):
            assert not (rob.commit_valid or rob.fence_i_sync_req or rob.sfence_window)
            await rob.step()
        rob.set_sq_committed_empty(True)
        await rob.step()
        expected = (
            (1 << 38) | ((mask & 1) << 37) | (vpn << 10) | ((mask >> 1) << 9) | asid
        )
        for done in (False, False, True):
            rob.set_fence_i_sync_done(done)
            await rob.wait_rising()
            assert rob.sfence_window and rob.fence_i_sync_req
            assert int(dut.o_sfence_flush.value) == expected
            assert rob.commit_valid == done and rob.fence_class_flush_event == done
            if done:
                commit = rob.read_commit()
                assert commit["tag"] == new and commit["pc"] == 0x2800
            await rob.wait_falling()
        assert rob.empty and not rob.sfence_window and not rob.fence_i_sync_req
        assert not (int(dut.o_sfence_flush.value) >> 38)


@cocotb.test()
async def test_flush_on_sync_done(dut: Any) -> None:
    """Cancel each native fence exactly when the cache acknowledges its request."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rob = ReorderBufferInterface(dut)
    for selective in (False, True):
        await rob.reset_dut()
        rob.set_fence_i_sync_done(False)
        tag = await rob.allocate(
            AllocationRequest(
                pc=0x3800, rs_type=RS_MEM, is_fence_i=True, is_sfence_vma=selective
            )
        )
        assert tag is not None
        if selective:
            await capture(rob, tag, 0x13579BDF)
        await rob.step()
        requested = rob.fence_i_sync_req
        assert requested and rob.sfence_window == selective
        rob.drive_full_flush()
        rob.set_fence_i_sync_done(True)
        await rob.wait_rising()
        assert not (rob.commit_valid or rob.fence_class_flush_event)
        await rob.wait_falling()
        rob.clear_full_flush()
        # Hold done high long enough to catch a delayed commit or flush.
        for _ in range(3):
            await rob.wait_rising()
            assert rob.empty and not (rob.fence_i_sync_req or rob.sfence_window)
            assert not (
                rob.commit_valid or rob.fence_class_flush_event or rob.fence_i_flush
            )
            await rob.wait_falling()
