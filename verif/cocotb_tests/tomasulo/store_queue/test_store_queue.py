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

"""Store queue unit tests.

Each drain is one aligned 64-bit beat with an 8-lane byte strobe and replicated
sub-dword data. Forwarding returns the aligned-dword image with store data
in its byte lanes (hw/rtl/README.md, "Data-tier bus contract").
"""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer
from config import MASK_VAL, MASK_XLEN, RVY

from ..capacity import capacity_offers, check_capacity
from .sq_interface import SQInterface, pack_sq_addr_update, pack_sq_data_update
from .sq_model import (
    SQModel,
    MemWriteReq,
    MEM_SIZE_BYTE,
    MEM_SIZE_HALF,
    MEM_SIZE_WORD,
    MEM_SIZE_DOUBLE,
    MASK64,
    MASK_TAG,
)

CLOCK_PERIOD_NS = 10
SQ_DEPTH = 16


def wbeat(word: int) -> int:
    """Return word store data replicated across the 64-bit beat ({2{word}})."""
    word &= 0xFFFF_FFFF
    return (word << 32) | word


def hbeat(half: int) -> int:
    """Return halfword store data replicated across the beat ({4{half}})."""
    half &= 0xFFFF
    return half | half << 16 | half << 32 | half << 48


def bbeat(byte: int) -> int:
    """Return byte store data replicated across the beat ({8{byte}})."""
    byte &= 0xFF
    return int.from_bytes(bytes([byte]) * 8, "little")


async def setup(dut: Any) -> tuple[SQInterface, SQModel]:
    """Start clock, reset DUT, and return interface and model."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut_if = SQInterface(dut)
    model = SQModel()
    await dut_if.reset_dut()
    return dut_if, model


async def alloc_addr_data(
    dut_if: SQInterface,
    model: SQModel,
    rob_tag: int,
    address: int,
    data: int,
    is_fp: bool = False,
    size: int = MEM_SIZE_WORD,
    is_mmio: bool = False,
) -> None:
    """Allocate a store, then supply its address and data on the next cycle."""
    dut_if.drive_alloc(rob_tag, is_fp=is_fp, size=size)
    model.alloc(rob_tag, is_fp, size)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag, address, is_mmio=is_mmio)
    model.addr_update(rob_tag, address, is_mmio)
    dut_if.drive_data_update(rob_tag, data)
    model.data_update(rob_tag, data)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()


async def commit_and_write(
    dut_if: SQInterface,
    model: SQModel,
    rob_tag: int,
) -> MemWriteReq:
    """Commit a store, complete its memory write, and return the request."""
    dut_if.drive_commit(rob_tag)
    model.commit(rob_tag)
    await dut_if.step()
    dut_if.clear_commit()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Expected memory write after commit"

    model.mem_write_initiate()

    await dut_if.step()
    dut_if.drive_mem_write_done()
    model.mem_write_done()
    model.advance_head()
    await dut_if.step()
    dut_if.clear_mem_write_done()

    # head_advance_target uses registered sq_valid, so head advances one
    # cycle after the entry is freed.
    await dut_if.step()

    return write_req


async def complete_mem_write(dut_if: SQInterface, model: SQModel) -> MemWriteReq:
    """Complete the currently eligible memory write and return the request."""
    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Expected memory write after commit"

    model.mem_write_initiate()

    await dut_if.step()
    dut_if.drive_mem_write_done()
    model.mem_write_done()
    model.advance_head()
    await dut_if.step()
    dut_if.clear_mem_write_done()

    # Extra cycle for the head to advance (see commit_and_write).
    await dut_if.step()

    return write_req


async def wait_for_mem_write(dut_if: SQInterface, max_cycles: int = 4) -> MemWriteReq:
    """Poll the registered write outputs for up to `max_cycles` cycles.

    Returns the first request with `en` set, or the last sample on timeout.
    """
    await Timer(1, unit="ns")
    write_req = dut_if.read_mem_write()
    for _ in range(max_cycles):
        if write_req.en:
            return write_req
        await dut_if.step()
        write_req = dut_if.read_mem_write()
    return write_req


async def drain_pipelined_writes(
    dut_if: SQInterface, model: SQModel, count: int
) -> list[MemWriteReq]:
    """Collect count consecutive write launches, sampling the bus every cycle.

    Acknowledge each write one cycle later, as the router does for BRAM.
    Waiting for one write at a time would miss pipelined launches.
    """
    writes: list[MemWriteReq] = []
    launch_cycles: list[int] = []
    dones_pending = 0
    for cycle in range(6 * count + 8):
        await Timer(1, unit="ns")
        model.advance_edge()
        if dones_pending > 0:
            dut_if.drive_mem_write_done()
            model.mem_write_done()
            dones_pending -= 1
        else:
            dut_if.clear_mem_write_done()
        write_req = dut_if.read_mem_write()
        if write_req.en:
            writes.append(write_req)
            launch_cycles.append(cycle)
            model.mem_write_initiate()
            dones_pending += 1
        await dut_if.step()
        if len(writes) == count and dones_pending == 0:
            break
    dut_if.clear_mem_write_done()
    # Let the head advance past the freed entries (see commit_and_write).
    await dut_if.step()
    await dut_if.step()
    if launch_cycles:
        assert launch_cycles == list(
            range(launch_cycles[0], launch_cycles[0] + len(launch_cycles))
        ), f"Pipelined store launches were not consecutive: {launch_cycles}"
    return writes


# ============================================================================
# Reset state
# ============================================================================
@cocotb.test()
async def test_reset_state(dut: Any) -> None:
    """Ignore arbitrary write outputs before the first reset and then start empty."""
    if RVY:
        # The registered reset in the core can start deasserted. Sample
        # the simulator's initial write outputs before reset reaches us.
        for signal in dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        dut.i_rst_n.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")
    dut_if, _ = await setup(dut)
    await Timer(1, unit="ns")
    if RVY:
        assert dut.reset_seen_q.value

    assert dut_if.empty, "SQ should be empty after reset"
    assert not dut_if.full, "SQ should not be full after reset"
    assert dut_if.count == 0, "Count should be 0 after reset"
    assert not dut_if.read_mem_write().en, "No memory write after reset"


@cocotb.test()
async def test_single_cycle_reset_during_traffic(dut: Any) -> None:
    """One reset cycle drops stores at every stage and leaves the SQ usable.

    Reset lands with a committed store draining, a data capture for an entry
    and a commit on the same edge. No write survives, and the committed-empty
    copies read high from the first cycle after reset.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(0)
    await alloc_addr_data(dut_if, model, 0, 0x1000, 0x1111_1111)
    await alloc_addr_data(dut_if, model, 1, 0x2000, 0x2222_2222)
    dut_if.drive_alloc(2, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(2, 0x3000)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_commit(0)
    await dut_if.step()
    dut_if.clear_commit()

    dut_if.drive_data_update(2, 0x3333_3333)
    dut_if.drive_commit(1)
    dut.i_rst_n.value = 0
    await dut_if.step()
    dut.i_rst_n.value = 1
    dut_if.clear_data_update()
    dut_if.clear_commit()

    await Timer(1, unit="ns")
    assert bool(dut.committed_empty_q.value)
    assert bool(dut.committed_empty_rob_q.value)
    assert bool(dut.committed_empty_trap_q.value)
    assert bool(dut.committed_empty_lq_q.value)
    for _ in range(4):
        await Timer(1, unit="ns")
        assert dut_if.empty and dut_if.count == 0
        assert dut_if.committed_empty
        assert not dut_if.read_mem_write().en
        await dut_if.step()

    fresh = SQModel()
    await alloc_addr_data(dut_if, fresh, 3, 0x4000, 0x4444_4444)
    write_req = await commit_and_write(dut_if, fresh, rob_tag=3)
    assert write_req.addr == 0x4000
    assert write_req.data == wbeat(0x4444_4444)


# ============================================================================
# Allocate single entry
# ============================================================================
@cocotb.test()
async def test_alloc_single(dut: Any) -> None:
    """Allocate one entry, count=1."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD)
    model.alloc(5, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 1, f"Expected count=1, got {dut_if.count}"
    assert not dut_if.empty, "Should not be empty"
    assert not dut_if.full, "Should not be full"


# ============================================================================
# Allocate with address already known
# ============================================================================
@cocotb.test()
async def test_alloc_with_initial_address(dut: Any) -> None:
    """Dispatch-time address capture removes the need for addr_update."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(
        rob_tag=6,
        size=MEM_SIZE_WORD,
        addr_valid=True,
        address=0x1040,
    )
    model.alloc(6, False, MEM_SIZE_WORD, addr_valid=True, address=0x1040)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_data_update(6, 0x11223344)
    model.data_update(6, 0x11223344)
    await dut_if.step()
    dut_if.clear_data_update()

    write_req = await commit_and_write(dut_if, model, rob_tag=6)
    assert write_req.addr == 0x1040
    assert write_req.data == wbeat(0x11223344)


# ============================================================================
# Slot-2-only allocation with initial address
# ============================================================================
@cocotb.test()
async def test_slot2_only_alloc_with_initial_address(dut: Any) -> None:
    """A store on slot 2 alone takes the tail entry and drains normally."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc_2(
        rob_tag=9,
        size=MEM_SIZE_WORD,
        addr_valid=True,
        address=0x1090,
    )
    model.alloc(9, False, MEM_SIZE_WORD, addr_valid=True, address=0x1090)
    await dut_if.step()
    dut_if.clear_alloc_2()

    assert dut_if.count == 1, f"Expected one slot-2-only entry, got {dut_if.count}"

    dut_if.drive_data_update(9, 0x55667788)
    model.data_update(9, 0x55667788)
    await dut_if.step()
    dut_if.clear_data_update()

    write_req = await commit_and_write(dut_if, model, rob_tag=9)

    assert write_req.addr == 0x1090
    assert write_req.data == wbeat(0x55667788)
    assert dut_if.empty, "SQ should be empty after slot-2-only store drains"


@cocotb.test()
async def test_issue_and_both_early_addresses_at_even_slots(dut: Any) -> None:
    """A younger load sees all three addresses after one update edge."""
    dut_if, _ = await setup(dut)
    # Same parity and half. In particular, a store issuing from entry 8
    # must not discard the second early slot's repair for entry 12.
    updates = {8: 0x8000_75B8, 10: 0x8000_75C8, 12: 0x8000_75D8}
    for slot in range(13):
        dut_if.drive_alloc(
            rob_tag=slot,
            size=MEM_SIZE_DOUBLE,
            addr_valid=slot not in updates,
            address=0 if slot in updates else 0x8000_7578 + 8 * slot,
        )
        await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_sq_check(addr=0x8000_8760, rob_tag=13)
    dut_if.drive_addr_update(8, updates[8])
    dut_if.drive_early_addr_update(10, updates[10])
    dut_if.drive_early_addr_update_2(12, updates[12])
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_early_addr_update()
    dut_if.clear_early_addr_update_2()
    assert not dut_if.read_all_older_addrs_known()
    addresses = int(dut.sq_address_flat.value)
    for slot, address in updates.items():
        assert (addresses >> (64 * slot)) & MASK_XLEN == address
    await dut_if.step()
    assert dut_if.read_all_older_addrs_known()


# ============================================================================
# Dual allocation, dual early-address update, and widen commit
# ============================================================================
@cocotb.test()
async def test_slot1_slot2_dual_alloc_early_addr_and_widen_commit(dut: Any) -> None:
    """Slot-1/slot-2 stores can capture early addresses and commit together."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=4, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=5, size=MEM_SIZE_WORD)
    model.alloc(4, False, MEM_SIZE_WORD)
    model.alloc(5, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    assert dut_if.count == 2, f"Expected two allocated stores, got {dut_if.count}"

    dut_if.drive_early_addr_update(rob_tag=4, address=0x2040)
    dut_if.drive_early_addr_update_2(rob_tag=5, address=0x2044)
    model.addr_update(4, 0x2040)
    model.addr_update(5, 0x2044)
    await dut_if.step()
    dut_if.clear_early_addr_update()
    dut_if.clear_early_addr_update_2()

    dut_if.drive_data_update(4, 0xAAAA_0004)
    model.data_update(4, 0xAAAA_0004)
    await dut_if.step()
    dut_if.clear_data_update()

    dut_if.drive_data_update(5, 0xBBBB_0005)
    model.data_update(5, 0xBBBB_0005)
    await dut_if.step()
    dut_if.clear_data_update()

    dut_if.drive_commit(4)
    dut_if.drive_commit_2(5)
    model.commit(4)
    model.commit(5)
    await dut_if.step()
    dut_if.clear_commit()
    dut_if.clear_commit_2()

    # The pipelined drain launches both writes back-to-back; collect them
    # with per-cycle sampling.
    writes = await drain_pipelined_writes(dut_if, model, 2)
    assert len(writes) == 2, f"Expected 2 drain writes, got {len(writes)}"
    assert writes[0].addr == 0x2040
    assert writes[0].data == wbeat(0xAAAA_0004)
    assert writes[1].addr == 0x2044
    assert writes[1].data == wbeat(0xBBBB_0005)

    assert dut_if.empty, "SQ should be empty after both widened stores drain"


# ============================================================================
# Live-count event union and same-edge visibility
# ============================================================================
@cocotb.test()
async def test_live_count_same_edge_event_union(dut: Any) -> None:
    """The live count stays exact when allocations, removals, and flushes coincide."""
    dut_if, model = await setup(dut)

    # Put one ordinary store on the drain bus, then acknowledge it on the same
    # edge that two younger stores allocate. The exact net change is +1.
    await alloc_addr_data(dut_if, model, rob_tag=1, address=0x2100, data=0x1111)
    dut_if.drive_commit(1)
    model.commit(1)
    await dut_if.step()
    dut_if.clear_commit()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Expected the older store to reach the drain bus"
    model.mem_write_initiate()
    await dut_if.step()  # Let the on-bus write enter the in-flight FIFO.

    dut_if.drive_mem_write_done()
    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=3, size=MEM_SIZE_WORD)
    model.mem_write_done()
    model.advance_head()
    model.alloc(2, False, MEM_SIZE_WORD)
    model.alloc(3, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_mem_write_done()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    # Compare with the model so mypy does not keep a narrowed empty value
    # across step() calls and mark later assertions unreachable.
    assert dut_if.count == model.count == 2
    assert dut_if.empty == model.empty
    assert int(dut.o_dispatch_count.value) == model.count
    assert not bool(dut.o_dispatch_empty.value)

    # A partial flush that removes both entries must make empty/count visible
    # immediately after its edge; the deferred tail pullback is unrelated to
    # live occupancy.
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_partial_flush(flush_tag=0)
    model.partial_flush(0, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == model.count == 0
    assert dut_if.empty == model.empty
    assert int(dut.o_dispatch_count.value) == 0
    assert bool(dut.o_dispatch_empty.value)
    model.recover_tail()
    await dut_if.step()  # Apply the deferred tail pullback before allocating.

    # Discard and partial flush target the same sole SC. Their union is one
    # removal, not two, and empty changes on this edge again.
    dut_if.drive_alloc(rob_tag=4, size=MEM_SIZE_WORD, is_sc=True)
    model.alloc(4, False, MEM_SIZE_WORD, is_sc=True)
    await dut_if.step()
    dut_if.clear_alloc()
    assert dut_if.count == model.count == 1

    dut_if.drive_sc_discard(rob_tag=4)
    dut_if.drive_partial_flush(flush_tag=0)
    model.sc_discard(4)
    model.partial_flush(0, 0)
    await dut_if.step()
    dut_if.clear_sc_discard()
    dut_if.clear_partial_flush()

    assert dut_if.count == model.count == 0
    assert dut_if.empty == model.empty
    model.recover_tail()
    await dut_if.step()  # Apply the second deferred tail pullback.

    # A full flush drops allocations presented in the same cycle, so the live
    # count stays at zero.
    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=6, size=MEM_SIZE_WORD)
    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()
    dut_if.clear_flush_all()

    assert dut_if.count == model.count == 0
    assert dut_if.empty == model.empty


# ============================================================================
# Slot-2 store is newest forwarding candidate
# ============================================================================
@cocotb.test()
async def test_slot2_store_forwarding_newest_wins(dut: Any) -> None:
    """A same-cycle slot-2 store forwards over its older slot-1 peer."""
    dut_if, model = await setup(dut)

    store_addr = 0x2080

    dut_if.drive_alloc(rob_tag=6, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=7, size=MEM_SIZE_WORD)
    model.alloc(6, False, MEM_SIZE_WORD)
    model.alloc(7, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    dut_if.drive_early_addr_update(rob_tag=6, address=store_addr)
    dut_if.drive_early_addr_update_2(rob_tag=7, address=store_addr)
    model.addr_update(6, store_addr)
    model.addr_update(7, store_addr)
    await dut_if.step()
    dut_if.clear_early_addr_update()
    dut_if.clear_early_addr_update_2()

    dut_if.drive_data_update(6, 0x1111_0006)
    model.data_update(6, 0x1111_0006)
    await dut_if.step()
    dut_if.clear_data_update()

    dut_if.drive_data_update(7, 0x2222_0007)
    model.data_update(7, 0x2222_0007)
    await dut_if.step()
    dut_if.clear_data_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=store_addr, rob_tag=8, size=MEM_SIZE_WORD)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "Both older slot stores have known addresses"
    assert fwd.match, "Load should match the same-address stores"
    assert fwd.can_forward, "Newest slot-2 store should be forwardable"
    assert fwd.data == 0x2222_0007, f"Expected slot-2 data, got 0x{fwd.data:x}"

    dut_if.clear_sq_check()


# ============================================================================
# Allocate to full
# ============================================================================
@cocotb.test()
async def test_alloc_to_full(dut: Any) -> None:
    """Fill every entry, verify o_full."""
    dut_if, model = await setup(dut)

    for i in range(SQ_DEPTH):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == SQ_DEPTH, f"Expected count={SQ_DEPTH}, got {dut_if.count}"
    assert dut_if.full, "Should be full"
    assert not dut_if.empty, "Should not be empty"


# ============================================================================
# Address and data update
# ============================================================================
@cocotb.test()
async def test_addr_data_update(dut: Any) -> None:
    """Allocate, update address and data, verify no write (not committed)."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=3, address=0x1000, data=0xDEADBEEF)

    await Timer(1, unit="ns")
    write_req = dut_if.read_mem_write()
    assert not write_req.en, "No memory write without commit"
    assert dut_if.count == 1


@cocotb.test()
async def test_payload_only_fault_capture_stays_invisible(dut: Any) -> None:
    """A faulted update may write the payload but must never set a valid bit."""
    dut_if, model = await setup(dut)
    rob_tag = 11

    dut_if.drive_alloc(rob_tag=rob_tag, size=MEM_SIZE_WORD)
    model.alloc(rob_tag, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    # Drive the updates as the wrapper does for a faulting store: capture
    # enables high, valid bits clear.
    dut.i_addr_update.value = pack_sq_addr_update(
        valid=False, rob_tag=rob_tag, address=0xDEAD_1000, is_mmio=True
    )
    dut.i_addr_update_capture_valid.value = 1
    dut.i_data_update.value = pack_sq_data_update(
        valid=False, rob_tag=rob_tag, data=0xDEAD_BEEF_CAFE_0001
    )
    dut.i_data_update_capture_valid.value = 1
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()

    assert int(dut.sq_addr_valid.value) == 0
    assert int(dut.sq_data_valid.value) == 0
    assert int(dut.sq_address_flat.value) & MASK_XLEN == 0xDEAD_1000
    assert int(dut.sq_is_mmio.value) & 1
    assert int(dut.u_sq_data_fwd.ram[0].value) == 0xDEAD_BEEF_CAFE_0001

    # The hidden payload must not let the committed entry drain. A later valid
    # update replaces it, and only that payload reaches memory.
    dut_if.drive_commit(rob_tag)
    model.commit(rob_tag)
    await dut_if.step()
    dut_if.clear_commit()
    assert not dut_if.read_mem_write().en

    dut_if.drive_addr_update(rob_tag, 0x2000)
    model.addr_update(rob_tag, 0x2000)
    dut_if.drive_data_update(rob_tag, 0x1234_5678)
    model.data_update(rob_tag, 0x1234_5678)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.addr == 0x2000
    assert write_req.data == wbeat(0x1234_5678)


@cocotb.test()
async def test_early_payload_capture_stays_hidden_and_normal_update_wins(
    dut: Any,
) -> None:
    """Early-address payload refreshes stay hidden; a same-cycle MEM_RS update wins."""
    dut_if, model = await setup(dut)

    # The slot-1 early-address pipeline may refresh a waiting store's address
    # payload every cycle; only an update with valid set exposes it.
    rob_tag = 12
    dut_if.drive_alloc(rob_tag=rob_tag, size=MEM_SIZE_WORD)
    model.alloc(rob_tag, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_early_addr_capture(rob_tag, 0x4000_1000, is_mmio=True)
    await dut_if.step()
    dut_if.clear_early_addr_update()
    assert int(dut.sq_addr_valid.value) == 0
    assert int(dut.sq_address_flat.value) & MASK_XLEN == 0x4000_1000
    assert int(dut.sq_is_mmio.value) & 1

    dut_if.drive_commit(rob_tag)
    model.commit(rob_tag)
    await dut_if.step()
    dut_if.clear_commit()
    assert not dut_if.read_mem_write().en

    # The valid early update exposes its own address, not the provisional one
    # captured above.
    dut_if.drive_early_addr_update(rob_tag, 0x2400)
    model.addr_update(rob_tag, 0x2400)
    dut_if.drive_data_update(rob_tag, 0xA5A5_1212)
    model.data_update(rob_tag, 0xA5A5_1212)
    await dut_if.step()
    dut_if.clear_early_addr_update()
    dut_if.clear_data_update()

    write_req = await complete_mem_write(dut_if, model)
    assert write_req.addr == 0x2400
    assert write_req.data == wbeat(0xA5A5_1212)

    # If a provisional slot-2 capture and a MEM_RS update hit the same entry on
    # one edge, the MEM_RS address and MMIO flag must win (the SQ applies the
    # MEM_RS capture after both early captures).
    rob_tag = 13
    dut_if.drive_alloc(rob_tag=rob_tag, size=MEM_SIZE_WORD)
    model.alloc(rob_tag, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_early_addr_capture_2(rob_tag, 0x4000_2000, is_mmio=True)
    dut_if.drive_addr_update(rob_tag, 0x2800, is_mmio=False)
    model.addr_update(rob_tag, 0x2800, is_mmio=False)
    dut_if.drive_data_update(rob_tag, 0x5A5A_1313)
    model.data_update(rob_tag, 0x5A5A_1313)
    await dut_if.step()
    dut_if.clear_early_addr_update_2()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()
    assert not (int(dut.sq_is_mmio.value) & 1)

    write_req = await commit_and_write(dut_if, model, rob_tag)
    assert write_req.addr == 0x2800
    assert write_req.data == wbeat(0x5A5A_1313)


# ============================================================================
# Simple SW commit and write
# ============================================================================
@cocotb.test()
async def test_simple_sw(dut: Any) -> None:
    """Full SW flow: alloc -> addr/data -> commit -> mem write -> done."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=7, address=0x2000, data=0xCAFEBABE)
    write_req = await commit_and_write(dut_if, model, rob_tag=7)

    assert write_req.addr == 0x2000, f"Expected addr=0x2000, got 0x{write_req.addr:x}"
    assert write_req.data == wbeat(0xCAFEBABE), (
        f"Expected replicated 0xCAFEBABE beat, got 0x{write_req.data:x}"
    )
    assert write_req.byte_en == 0x0F, (
        f"Expected byte_en=0x0F for SW at addr[2]=0, got 0x{write_req.byte_en:x}"
    )
    assert dut_if.empty, "SQ should be empty after write completes"


# ============================================================================
# SH commit and write
# ============================================================================
@cocotb.test()
async def test_sh_lower(dut: Any) -> None:
    """SH at word-aligned address: byte_en=0x3, data replicated."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if, model, rob_tag=1, address=0x1000, data=0x1234, size=MEM_SIZE_HALF
    )
    write_req = await commit_and_write(dut_if, model, rob_tag=1)

    assert write_req.addr == 0x1000
    assert write_req.byte_en == 0x03, (
        f"Expected byte_en=0x03, got 0x{write_req.byte_en:x}"
    )
    assert write_req.data == hbeat(0x1234), (
        f"Expected replicated 0x1234 beat, got 0x{write_req.data:x}"
    )


# ============================================================================
# SH at upper halfword
# ============================================================================
@cocotb.test()
async def test_sh_upper(dut: Any) -> None:
    """SH at addr+2: byte_en=0xC, data replicated."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if, model, rob_tag=2, address=0x1002, data=0xABCD, size=MEM_SIZE_HALF
    )
    write_req = await commit_and_write(dut_if, model, rob_tag=2)

    assert write_req.addr == 0x1002
    assert write_req.byte_en == 0x0C, (
        f"Expected byte_en=0x0C, got 0x{write_req.byte_en:x}"
    )
    assert write_req.data == hbeat(0xABCD), (
        f"Expected replicated 0xABCD beat, got 0x{write_req.data:x}"
    )


# ============================================================================
# SB commit and write
# ============================================================================
@cocotb.test()
async def test_sb(dut: Any) -> None:
    """SB at byte offset 1: byte_en=0x2, data replicated."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if, model, rob_tag=3, address=0x1001, data=0x42, size=MEM_SIZE_BYTE
    )
    write_req = await commit_and_write(dut_if, model, rob_tag=3)

    assert write_req.addr == 0x1001
    assert write_req.byte_en == 0x02, (
        f"Expected byte_en=0x02, got 0x{write_req.byte_en:x}"
    )
    assert write_req.data == bbeat(0x42), (
        f"Expected replicated 0x42 beat, got 0x{write_req.data:x}"
    )


# ============================================================================
# FSW commit and write
# ============================================================================
@cocotb.test()
async def test_fsw(dut: Any) -> None:
    """FSW stores lower 32 bits of FP register."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=4,
        address=0x3000,
        data=0x40490FDB,
        is_fp=True,
        size=MEM_SIZE_WORD,
    )
    write_req = await commit_and_write(dut_if, model, rob_tag=4)

    assert write_req.addr == 0x3000
    assert write_req.data == wbeat(0x40490FDB), (
        f"Expected replicated FP word beat, got 0x{write_req.data:x}"
    )
    assert write_req.byte_en == 0x0F


# ============================================================================
# FSD single-beat commit
# ============================================================================
@cocotb.test()
async def test_fsd_single_beat(dut: Any) -> None:
    """FSD: one 64-bit write covering the aligned dword with all lanes."""
    dut_if, model = await setup(dut)

    fp64_data = 0x400921FB54442D18  # pi
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=5,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_commit(5)
    model.commit(5)
    await dut_if.step()
    dut_if.clear_commit()

    # Single beat: full dword at addr with an all-lanes strobe
    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "FSD write expected"
    assert write_req.addr == 0x4000, (
        f"FSD addr should be 0x4000, got 0x{write_req.addr:x}"
    )
    assert write_req.data == fp64_data, "FSD beat data mismatch"
    assert write_req.byte_en == 0xFF, "FSD must strobe all 8 lanes"

    model.mem_write_initiate()
    await dut_if.step()
    dut_if.drive_mem_write_done()
    model.mem_write_done()
    model.advance_head()
    await dut_if.step()
    dut_if.clear_mem_write_done()
    # Extra cycle for head pointer advancement
    await dut_if.step()

    assert dut_if.empty, "SQ should be empty after FSD completes"


# ============================================================================
# Store-to-load forwarding at the same address
# ============================================================================
@cocotb.test()
async def test_forward_sw_to_lw(dut: Any) -> None:
    """An SW forwards its data to a younger LW at the same address."""
    dut_if, model = await setup(dut)

    store_data = 0xDEADBEEF
    store_addr = 0x2000
    await alloc_addr_data(dut_if, model, rob_tag=3, address=store_addr, data=store_data)

    # LQ check: load at same address, younger rob_tag
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=store_addr, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "All older addrs should be known"
    assert fwd.match, "Should match"
    assert fwd.can_forward, "Should be able to forward"
    assert fwd.data == store_data, f"Expected 0x{store_data:x}, got 0x{fwd.data:x}"

    dut_if.clear_sq_check()


# ============================================================================
# Forwarding - no match (different address)
# ============================================================================
@cocotb.test()
async def test_forward_no_match(dut: Any) -> None:
    """A store in a different aligned dword does not match the load."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=3, address=0x2000, data=0xAAAA)

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x3000, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "All older addrs should be known"
    assert not fwd.match, "Should not match (different word address)"
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding stall - older store without address
# ============================================================================
@cocotb.test()
async def test_forward_stall_no_addr(dut: Any) -> None:
    """An unresolved older store clears all_older_addrs_known."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    model.alloc(2, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2000, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    all_known = dut_if.read_all_older_addrs_known()
    assert not all_known, "Should NOT have all older addrs known"
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding stall - address match but data not ready
# ============================================================================
@cocotb.test()
async def test_forward_match_no_data(dut: Any) -> None:
    """A matching store without data cannot forward."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=3, size=MEM_SIZE_WORD)
    model.alloc(3, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=3, address=0x2000)
    model.addr_update(3, 0x2000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2000, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "Should match (same word address)"
    assert not fwd.can_forward, "Can't forward without data"
    dut_if.clear_sq_check()


# ============================================================================
# Word store covers a sub-word load
# ============================================================================
@cocotb.test()
async def test_forward_covered_subword_load(dut: Any) -> None:
    """An SW forwards the aligned-dword image to a covered sub-word load.

    The LQ extracts the load's bytes; byte 1 here is 0xAA.
    """
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=3, address=0x2000, data=0xAAAA)

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2001, rob_tag=5, size=MEM_SIZE_BYTE)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "Should match (same word address)"
    assert fwd.can_forward, "Word store covers a byte load in the same word"
    assert fwd.data == 0xAAAA, f"Expected image word 0xAAAA, got 0x{fwd.data:x}"
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding - sub-word store covering / not covering the load
# ============================================================================
@cocotb.test()
async def test_forward_subword_store_cover(dut: Any) -> None:
    """An SH at offset 2 covers an LB at offset 3; an SB cannot cover an LH."""
    dut_if, model = await setup(dut)

    # SH 0xBEEF at 0x3002 gives the memory image 0xBEEF0000.
    await alloc_addr_data(
        dut_if, model, rob_tag=2, address=0x3002, data=0xBEEF, size=MEM_SIZE_HALF
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x3003, rob_tag=5, size=MEM_SIZE_BYTE)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "LB@3 overlaps SH@2"
    assert fwd.can_forward, "Half store covers the byte load"
    assert fwd.data == 0xBEEF_0000, f"Expected image 0xBEEF0000, got 0x{fwd.data:x}"
    dut_if.clear_sq_check()
    await dut_if.step()

    # SB 0x55 at 0x3100 does not cover LH@0x3100 (needs bytes 0 and 1)
    await alloc_addr_data(
        dut_if, model, rob_tag=6, address=0x3100, data=0x55, size=MEM_SIZE_BYTE
    )

    dut_if.drive_sq_check(addr=0x3100, rob_tag=9, size=MEM_SIZE_HALF)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "LH@0 overlaps SB@0"
    assert not fwd.can_forward, "Byte store cannot cover a halfword load"
    dut_if.clear_sq_check()


# ============================================================================
# Disjoint halfwords in same word do not conflict
# ============================================================================
@cocotb.test()
async def test_forward_disjoint_halfwords_no_match(dut: Any) -> None:
    """Disjoint halfword accesses in the same word do not match."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if, model, rob_tag=3, address=0x2000, data=0x1234, size=MEM_SIZE_HALF
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2002, rob_tag=5, size=MEM_SIZE_HALF)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "All older addrs should be known"
    assert not fwd.match, "Disjoint halfwords in the same word should not conflict"
    assert not fwd.can_forward, "No match means no forward either"
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding - newer store overwrites older
# ============================================================================
@cocotb.test()
async def test_forward_newest_wins(dut: Any) -> None:
    """Two stores to same addr: newest store's data is forwarded."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=2, address=0x2000, data=0x1111)
    await alloc_addr_data(dut_if, model, rob_tag=4, address=0x2000, data=0x2222)

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2000, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match
    assert fwd.can_forward
    assert fwd.data == 0x2222, f"Should forward newest store data, got 0x{fwd.data:x}"
    dut_if.clear_sq_check()


# ============================================================================
# FSD forwarding to FLD
# ============================================================================
@cocotb.test()
async def test_forward_fsd_to_fld(dut: Any) -> None:
    """An FSD forwards all 64 bits to an FLD at the same address."""
    dut_if, model = await setup(dut)

    fp64_data = 0x400921FB54442D18
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=3,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x4000, rob_tag=5, size=MEM_SIZE_DOUBLE)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match
    assert fwd.can_forward
    assert fwd.data == fp64_data, f"Expected 0x{fp64_data:x}, got 0x{fwd.data:x}"
    dut_if.clear_sq_check()


# ============================================================================
# Registered forwarding metadata: newest winner across physical ring wrap
# ============================================================================
@cocotb.test()
async def test_forward_newest_winner_across_sq_ring_wrap(dut: Any) -> None:
    """The post-register payload mux uses the wrapped winner's physical slot."""
    dut_if, model = await setup(dut)

    # Advance the empty SQ's physical head/tail to slot SQ_DEPTH - 2. The three
    # live entries below then occupy the last two slots and slot 0, so the
    # newest matching store is physically below the older one across the ring
    # wrap.
    base = SQ_DEPTH - 2
    for tag in range(base):
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=tag,
            address=0x8000 + 4 * tag,
            data=0x1000 + tag,
        )
        await commit_and_write(dut_if, model, rob_tag=tag)

    assert dut_if.empty, "SQ should be empty before the wrapped allocation"
    dut_if.drive_rob_head_tag(base)

    await alloc_addr_data(dut_if, model, base, 0x9000, 0x6666_0006)
    await alloc_addr_data(dut_if, model, base + 1, 0xA000, 0x7777_0007)
    await alloc_addr_data(dut_if, model, base + 2, 0xA000, 0x8888_0008)

    dut_if.drive_sq_check(addr=0xA000, rob_tag=base + 3, size=MEM_SIZE_WORD)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match and fwd.can_forward, "Wrapped same-address stores should forward"
    assert fwd.data == 0x8888_0008, (
        "The newest store in wrapped slot 0 must beat the older store in the last slot: "
        f"got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# Registered forwarding metadata: selected entry freed on the capture edge
# ============================================================================
@cocotb.test()
async def test_forward_metadata_survives_same_edge_store_free(dut: Any) -> None:
    """A write completion cannot invalidate the captured index/offset/data."""
    dut_if, model = await setup(dut)

    # An SH at offset 2 checks that the captured byte offset still places the
    # data after the entry is freed (expected image 0xBEEF0000).
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=3,
        address=0x3002,
        data=0xBEEF,
        size=MEM_SIZE_HALF,
    )
    dut_if.drive_rob_head_tag(0)

    dut_if.drive_commit(3)
    model.commit(3)
    await dut_if.step()
    dut_if.clear_commit()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Committed halfword store should launch a write"
    model.mem_write_initiate()

    # Capture the younger load's probe on the write-acknowledgment edge,
    # one cycle after launch, as the selected store is freed.
    await dut_if.step()
    dut_if.drive_mem_write_done()
    model.mem_write_done()
    model.advance_head()
    dut_if.drive_sq_check(addr=0x3003, rob_tag=5, size=MEM_SIZE_BYTE)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match and fwd.can_forward, "The capture-edge store must still forward"
    assert fwd.data == 0xBEEF_0000, (
        "Captured slot/offset must select the write-once mirror after free: "
        f"got 0x{fwd.data:x}"
    )
    assert dut_if.empty, "The selected store should have been freed on the capture edge"

    dut_if.clear_mem_write_done()
    dut_if.clear_sq_check()


# ============================================================================
# Registered forwarding metadata: full flush on the capture edge
# ============================================================================
@cocotb.test()
async def test_forward_metadata_survives_flush_capture_edge(dut: Any) -> None:
    """A full flush on the capture edge clears SQ state but not the captured result."""
    dut_if, model = await setup(dut)

    store_data = 0xDEADBEEF_CAFEBABE
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=3,
        address=0x4000,
        data=store_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_rob_head_tag(0)

    # Full flush clears SQ control state, but the captured forwarding result
    # must still carry the store's image. The core's LQ discards this result.
    dut_if.drive_sq_check(addr=0x4004, rob_tag=5, size=MEM_SIZE_WORD)
    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match and fwd.can_forward, (
        "Flush-edge probe should be captured coherently"
    )
    assert fwd.data == store_data, (
        "Captured image reconstruction must survive the flush edge "
        "(the LQ extracts the probe's word from the dword image): "
        f"got 0x{fwd.data:x}"
    )
    assert dut_if.empty, "Full flush should clear all architectural SQ entries"

    dut_if.clear_flush_all()
    dut_if.clear_sq_check()


# ============================================================================
# Full flush empties SQ
# ============================================================================
@cocotb.test()
async def test_flush_all(dut: Any) -> None:
    """Full flush clears the queue's live count and asserts empty."""
    dut_if, model = await setup(dut)

    for i in range(4):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 4

    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    assert dut_if.empty, "SQ should be empty after flush_all"
    assert dut_if.count == 0


# ============================================================================
# Partial flush - uncommitted entries flushed
# ============================================================================
@cocotb.test()
async def test_partial_flush_uncommitted(dut: Any) -> None:
    """Partial flush: uncommitted younger entries are invalidated."""
    dut_if, model = await setup(dut)

    dut_if.drive_rob_head_tag(0)

    for tag in [1, 2, 3]:
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        model.alloc(tag, False, MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 3

    # Partial flush at tag=1 (tags 2 and 3 are younger, should be flushed)
    dut_if.drive_partial_flush(flush_tag=1)
    model.partial_flush(1, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == 1, f"Expected 1 entry remaining, got {dut_if.count}"


# ============================================================================
# Partial flush - committed entries survive
# ============================================================================
@cocotb.test()
async def test_partial_flush_committed_survives(dut: Any) -> None:
    """Committed entries survive partial flush even if younger than flush_tag."""
    dut_if, model = await setup(dut)

    dut_if.drive_rob_head_tag(0)

    await alloc_addr_data(dut_if, model, rob_tag=1, address=0x1000, data=0xAA)
    dut_if.drive_commit(1)
    model.commit(1)
    await dut_if.step()
    dut_if.clear_commit()

    for tag in [2, 3]:
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        model.alloc(tag, False, MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 3

    # Flush at tag=0: all tags 1,2,3 are "younger" than 0, but tag 1 is committed
    dut_if.drive_partial_flush(flush_tag=0)
    model.partial_flush(0, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    # Tag 1 (committed) should survive; tags 2, 3 (uncommitted) should be flushed
    assert dut_if.count == 1, f"Expected 1 committed entry, got {dut_if.count}"


@cocotb.test()
async def test_partial_flush_spares_registered_commits_on_both_slots(dut: Any) -> None:
    """Partial flush preserves stores with same-cycle registered commits.

    The head has passed both stores, so age alone would kill them. Each
    commit port must exempt its store before sq_committed is set. This
    checks the SQ guard directly; the core excludes this overlap.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(2)

    stores = {
        2: (0x1000, 0xA1),
        3: (0x1100, 0xA2),
        4: (0x1200, 0xA3),
        6: (0x1300, 0xA4),
    }
    for tag, (address, data) in stores.items():
        await alloc_addr_data(dut_if, model, rob_tag=tag, address=address, data=data)

    # Flush cycle: registered commits of tags 2 (slot 1) and 3 (slot 2), the
    # head at 4, and a partial flush at a branch with tag 5. Store 4 is older
    # than the branch and stays; store 6 is younger and is removed.
    dut_if.drive_commit(2)
    dut_if.drive_commit_2(3)
    model.commit(2)
    model.commit(3)
    dut_if.drive_rob_head_tag(4)
    dut_if.drive_partial_flush(5)
    model.partial_flush(5, 4)
    await dut_if.step()
    dut_if.clear_commit()
    dut_if.clear_commit_2()
    dut_if.clear_partial_flush()

    assert dut_if.count == 3, (
        f"{dut_if.count} stores left after the flush, expected 3 (tags 2, 3 and 4)"
    )
    writes = await drain_pipelined_writes(dut_if, model, 2)
    drained = [(w.addr, w.data) for w in writes]
    assert drained == [(0x1000, wbeat(0xA1)), (0x1100, wbeat(0xA2))], (
        f"committed stores drained as {[(hex(a), hex(d)) for a, d in drained]}"
    )
    assert dut_if.count == 1, "store 4 must stay, waiting for its commit"


# ============================================================================
# In-order commit and write for multiple stores
# ============================================================================
@cocotb.test()
async def test_in_order_write(dut: Any) -> None:
    """Stores write memory in program order even when they commit out of order."""
    dut_if, model = await setup(dut)

    addrs = [0x1000, 0x2000, 0x3000]
    datas = [0xAAAA, 0xBBBB, 0xCCCC]
    for i, (addr, data) in enumerate(zip(addrs, datas)):
        await alloc_addr_data(dut_if, model, rob_tag=i, address=addr, data=data)

    # Commit out of order to show that writes still leave in program order.
    # The head entry commits last; committed first, its write would launch
    # before drain_pipelined_writes starts sampling.
    for tag in [1, 2, 0]:
        dut_if.drive_commit(tag)
        model.commit(tag)
        await dut_if.step()
        dut_if.clear_commit()

    # Writes must leave in program order (tag 0, 1, 2). The pipelined drain
    # launches them back-to-back, so collect with per-cycle sampling.
    writes = await drain_pipelined_writes(dut_if, model, 3)
    assert len(writes) == 3, f"Expected 3 drain writes, got {len(writes)}"
    for i, (addr, data) in enumerate(zip(addrs, datas)):
        assert writes[i].addr == addr, (
            f"Write {i}: expected addr 0x{addr:x}, got 0x{writes[i].addr:x}"
        )
        assert writes[i].data == wbeat(data), (
            f"Write {i}: expected beat 0x{wbeat(data):x}, got 0x{writes[i].data:x}"
        )

    assert dut_if.empty, "SQ should be empty after all writes"


# ============================================================================
# No write without commit
# ============================================================================
@cocotb.test()
async def test_no_write_without_commit(dut: Any) -> None:
    """Store with addr+data but no commit does not write to memory."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=3, address=0x1000, data=0xDEAD)

    for _ in range(5):
        await dut_if.step()
        await Timer(1, unit="ns")
        assert not dut_if.read_mem_write().en, "No write without commit"


# ============================================================================
# No write without data
# ============================================================================
@cocotb.test()
async def test_no_write_without_data(dut: Any) -> None:
    """Committed store without data does not write to memory."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=3, size=MEM_SIZE_WORD)
    model.alloc(3, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=3, address=0x1000)
    model.addr_update(3, 0x1000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_commit(3)
    model.commit(3)
    await dut_if.step()
    dut_if.clear_commit()

    await Timer(1, unit="ns")
    assert not dut_if.read_mem_write().en, "No write without data"

    dut_if.drive_data_update(rob_tag=3, data=0xBEEF)
    model.data_update(3, 0xBEEF)
    await dut_if.step()
    dut_if.clear_data_update()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Write should fire once data arrives"
    assert write_req.data == wbeat(0xBEEF)


# ============================================================================
# Cache invalidation on write launch
# ============================================================================
@cocotb.test()
async def test_cache_invalidation(dut: Any) -> None:
    """The memory write launch, not its completion, triggers L0 invalidation.

    Invalidating at launch closes the stale-L0 window for any write latency:
    the line dies before the write lands, and the router orders any read
    behind the write flight.
    """
    dut_if, model = await setup(dut)

    store_addr = 0x5000
    await alloc_addr_data(dut_if, model, rob_tag=1, address=store_addr, data=0xAA)

    dut_if.drive_commit(1)
    model.commit(1)
    await dut_if.step()
    dut_if.clear_commit()

    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "Expected memory write after commit"

    # The invalidate fires in the same cycle as the write launch.
    inv = dut_if.read_cache_invalidate()
    assert inv["valid"], "Cache invalidation should fire with the write launch"
    assert inv["addr"] == store_addr, f"Should invalidate at 0x{store_addr:x}"

    model.mem_write_initiate()
    await dut_if.step()

    # By the write-done cycle the pulse is gone (it tracked the launch).
    dut_if.drive_mem_write_done()
    await Timer(1, unit="ns")
    assert not dut_if.read_cache_invalidate()["valid"], (
        "Invalidate must be a launch-cycle pulse, not a done-cycle one"
    )

    model.mem_write_done()
    model.advance_head()
    await dut_if.step()
    dut_if.clear_mem_write_done()


# ============================================================================
# Forwarding - load older than store (no forward)
# ============================================================================
@cocotb.test()
async def test_forward_load_older_than_store(dut: Any) -> None:
    """A store cannot forward to an older load."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(dut_if, model, rob_tag=5, address=0x2000, data=0xAAAA)

    # Load with tag=3 (older than store tag=5, head=0)
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x2000, rob_tag=3, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert not fwd.match, "Store is not older than load, should not match"
    dut_if.clear_sq_check()


# ============================================================================
# Commit-visible forwarding when ROB head has advanced
# ============================================================================
@cocotb.test()
async def test_forward_same_cycle_commit_after_head_advance(dut: Any) -> None:
    """A same-cycle commit makes a store visible to a younger load's forwarding scan.

    Advance the registered head to the load's tag so age alone misranks the
    store as younger. Only the commit term prevents the load from passing
    it. In the core, the registered head still ranks the store older during
    the commit pulse; this test isolates the guard.
    """
    dut_if, model = await setup(dut)

    store_addr = 0x2000
    store_data = 0x1234ABCD
    store_tag = 3
    load_tag = 4

    await alloc_addr_data(
        dut_if, model, rob_tag=store_tag, address=store_addr, data=store_data
    )

    # The forwarding unit ranks ages against a registered copy of the head
    # tag, so the head moves one cycle before the probe.
    dut_if.drive_rob_head_tag(load_tag)
    await dut_if.step()

    dut_if.drive_commit(store_tag)
    dut_if.drive_sq_check(addr=store_addr, rob_tag=load_tag, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "The committing older store should still count as known"
    assert fwd.match, "A just-committed older store must still match the load"
    assert fwd.can_forward, "A just-committed older store must still forward"
    assert fwd.data == store_data, f"Expected 0x{store_data:x}, got 0x{fwd.data:x}"

    dut_if.clear_commit()
    dut_if.clear_sq_check()
    await dut_if.step()


@cocotb.test()
async def test_forward_same_cycle_slot2_commit_after_head_advance(dut: Any) -> None:
    """The slot-2 commit guard preserves forwarding after the head advances.

    Commit both slots with the head at the load's tag, so only the slot-2
    commit term identifies the matching store as older.
    """
    dut_if, model = await setup(dut)

    store_addr = 0x2000
    store_data = 0x1234ABCD
    older_tag = 2
    store_tag = 3
    load_tag = 4

    await alloc_addr_data(dut_if, model, rob_tag=older_tag, address=0x1000, data=0x55)
    await alloc_addr_data(
        dut_if, model, rob_tag=store_tag, address=store_addr, data=store_data
    )

    # As in the slot-1 test, the head moves one cycle before the probe.
    dut_if.drive_rob_head_tag(load_tag)
    await dut_if.step()

    # Slot 1 commits the older store, whose address the load does not touch.
    dut_if.drive_commit(older_tag)
    dut_if.drive_commit_2(store_tag)
    dut_if.drive_sq_check(addr=store_addr, rob_tag=load_tag, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    all_known = dut_if.read_all_older_addrs_known()

    assert all_known, "Both committing older stores should still count as known"
    assert fwd.match, "A store committing on slot 2 must still match the load"
    assert fwd.can_forward, "A store committing on slot 2 must still forward"
    assert fwd.data == store_data, f"Expected 0x{store_data:x}, got 0x{fwd.data:x}"

    dut_if.clear_commit()
    dut_if.clear_commit_2()
    dut_if.clear_sq_check()
    await dut_if.step()


# ============================================================================
# FLW overlaps an FSD at byte offset 4
# ============================================================================
@cocotb.test()
async def test_forward_fsd_overlap_plus4(dut: Any) -> None:
    """An FSD forwards its dword image to an FLW at byte offset 4."""
    dut_if, model = await setup(dut)

    fp64_data = 0x1234567890ABCDEF
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x4004, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "DOUBLE store overlaps the load's dword"
    assert fwd.can_forward, "FSD covers a word load anywhere in its dword"
    assert fwd.data == fp64_data, (
        "The SQ delivers the aligned-dword image (the LQ extracts the "
        f"addressed word by addr[2]): got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# MMIO store does not forward
# ============================================================================
@cocotb.test()
async def test_mmio_store_no_forward(dut: Any) -> None:
    """An MMIO store matches the address but cannot forward."""
    dut_if, model = await setup(dut)

    mmio_addr = 0x40000000
    await alloc_addr_data(
        dut_if, model, rob_tag=3, address=mmio_addr, data=0xDEAD, is_mmio=True
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=mmio_addr, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "Should match MMIO store address"
    assert not fwd.can_forward, "MMIO store must not forward"
    dut_if.clear_sq_check()


# ============================================================================
# Non-MMIO store forwards when MMIO store also present
# ============================================================================
@cocotb.test()
async def test_non_mmio_forwards_over_mmio(dut: Any) -> None:
    """Newer non-MMIO store at same address forwards over older MMIO store."""
    dut_if, model = await setup(dut)

    addr = 0x40000000
    await alloc_addr_data(
        dut_if, model, rob_tag=2, address=addr, data=0xAAAA, is_mmio=True
    )
    await alloc_addr_data(
        dut_if, model, rob_tag=4, address=addr, data=0xBBBB, is_mmio=False
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=addr, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match
    assert fwd.can_forward, "Newer non-MMIO store should forward"
    assert fwd.data == 0xBBBB, f"Expected 0xBBBB, got 0x{fwd.data:x}"
    dut_if.clear_sq_check()


# ============================================================================
# FSD single-launch cache invalidation covers its dword
# ============================================================================
@cocotb.test()
async def test_fsd_cache_invalidation_single_beat(dut: Any) -> None:
    """A single-beat FSD launch fires one dword-covering invalidate.

    The L0 holds dword lines and the wrapper's reservation snoop compares
    dword addresses, so one pulse covers both words of the FSD.
    """
    dut_if, model = await setup(dut)

    fp64_data = 0x400921FB54442D18  # pi
    base_addr = 0x4000
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=5,
        address=base_addr,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_commit(5)
    model.commit(5)
    await dut_if.step()
    dut_if.clear_commit()

    # The invalidate fires with the single launch and covers the whole dword.
    write_req = await wait_for_mem_write(dut_if)
    assert write_req.en, "FSD write expected"
    inv = dut_if.read_cache_invalidate()
    assert inv["valid"], "Cache invalidation expected at launch"
    assert inv["addr"] == base_addr, (
        f"Should invalidate at base 0x{base_addr:x}, got 0x{inv['addr']:x}"
    )

    model.mem_write_initiate()
    await dut_if.step()
    dut_if.drive_mem_write_done()
    model.mem_write_done()
    model.advance_head()
    await dut_if.step()
    dut_if.clear_mem_write_done()


# ============================================================================
# FLW at FSD base
# ============================================================================
@cocotb.test()
async def test_forward_flw_at_fsd_base(dut: Any) -> None:
    """An FSD forwards its dword image to an FLW at its base; the LQ takes [31:0]."""
    dut_if, model = await setup(dut)

    fp64_data = 0xDEADBEEF_CAFEBABE
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x4000, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "FLW at FSD base should match"
    assert fwd.can_forward, "FLW at FSD base should forward"
    assert fwd.data == fp64_data, (
        "The SQ delivers the aligned-dword image (the LQ extracts the low "
        f"word by addr[2]=0): got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# FLW at FSD byte offset 4
# ============================================================================
@cocotb.test()
async def test_forward_flw_at_fsd_plus4(dut: Any) -> None:
    """An FSD forwards to an FLW at byte offset 4; the LQ takes [63:32]."""
    dut_if, model = await setup(dut)

    fp64_data = 0xDEADBEEF_CAFEBABE
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x4004, rob_tag=5, size=MEM_SIZE_WORD)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "FLW at FSD+4 should match"
    assert fwd.can_forward, "FLW at FSD+4 should forward"
    assert fwd.data == fp64_data, (
        "The SQ delivers the aligned-dword image (the LQ extracts the high "
        f"word by addr[2]=1): got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# LB at FSD base
# ============================================================================
@cocotb.test()
async def test_forward_lb_at_fsd_base(dut: Any) -> None:
    """An FSD forwards its dword image to an LB at its base; the LQ takes byte 0."""
    dut_if, model = await setup(dut)

    fp64_data = 0xDEADBEEF_CAFEBABE
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=0x4000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x4000, rob_tag=5, size=MEM_SIZE_BYTE)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "LB at FSD base should match"
    assert fwd.can_forward, "FSD covers a byte load anywhere in its dword"
    assert fwd.data == fp64_data, (
        f"Expected the full dword image (LQ extracts byte 0), got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# Store drain scoreboards
# ============================================================================
def store_beat(data: int, size: int) -> int:
    """Return the drain beat of a store: sub-dword data replicated across 64 bits."""
    if size == MEM_SIZE_BYTE:
        return bbeat(data)
    if size == MEM_SIZE_HALF:
        return hbeat(data)
    if size == MEM_SIZE_WORD:
        return wbeat(data)
    return data & MASK64


def store_strobe(address: int, size: int) -> int:
    """Return the 8-lane byte strobe of a naturally aligned store."""
    width = 1 << size
    return ((1 << width) - 1) << (address & 0x7)


def record_store(image: dict[int, int], address: int, data: int, size: int) -> None:
    """Apply the instruction's bytes at its effective address."""
    for byte in range(1 << size):
        image[address + byte] = (data >> (8 * byte)) & 255


def record_write(image: dict[int, int], write: MemWriteReq) -> None:
    """Apply only the enabled lanes of an observed bus beat."""
    for lane in range(8):
        if write.byte_en & (1 << lane):
            image[(write.addr & ~7) + lane] = (write.data >> (lane * 8)) & 255


@dataclass
class RandomStore:
    """One store of the constrained-random reference, in program order."""

    tag: int
    size: int
    address: int
    data: int
    alloc_cycle: int
    addr_sent: bool = False
    data_sent: bool = False
    committed: bool = False
    launched: bool = False


def check_drain(dut: Any, model: SQModel, *, cached_strobe: bool = False) -> None:
    """Check every drain consumer against the independent pending owners."""
    expected = model.committed_empty(cached_strobe=cached_strobe)
    for suffix in ("", "_rob", "_trap", "_lq"):
        port = "o_committed_empty" + suffix
        assert int(getattr(dut, port).value) == expected, (
            port,
            expected,
            model.inflight,
            model.downstream,
            model.selected_sc,
        )


@cocotb.test()
async def test_capacity_rejection_and_recovery(dut: Any) -> None:
    """Drain only admitted stores, including refills across the ring wrap."""
    port, model = await setup(dut)
    architectural: dict[int, int] = {}
    written: dict[int, int] = {}
    pending: list[int] = []

    async def step(*, launch: bool = False, done: bool = False) -> None:
        # Sample every bus cycle, including allocation and head advancement.
        assert port.read_mem_write().en == launch
        model.advance_edge()
        if done:
            port.drive_mem_write_done()
            model.mem_write_done()
        await port.step()
        port.clear_mem_write_done()
        check_capacity(
            port,
            model.entries,
            dut.sq_valid,
            dut.sq_rob_tag,
            window=model.window_occupancy,
        )
        check_drain(dut, model)

    async def drain_one() -> None:
        tag = pending.pop(0)
        port.drive_rob_head_tag(tag)
        port.drive_commit(tag)
        model.commit(tag)
        await step()
        port.clear_commit()
        for _ in range(8):
            req = port.read_mem_write()
            if req.en:
                break
            await step()
        else:
            raise AssertionError(f"missing write for tag {tag}")

        owner = model.mem_write_initiate()
        assert int(dut.o_coherent_write_tag.value) == owner.rob_tag == tag
        assert int(dut.o_mem_write_size.value) == owner.size
        assert req == MemWriteReq(
            True,
            owner.address,
            store_beat(owner.data, owner.size),
            store_strobe(owner.address, owner.size),
        )
        record_write(written, req)
        await step(launch=True)
        await step(done=True)
        # The freed row still consumes capacity until the head moves.
        await step()

    for offer in capacity_offers(SQ_DEPTH):
        for _ in range(offer.release):
            await drain_one()
        updates: list[tuple[int, int]] = []
        for tag, drive in (
            (offer.first, port.drive_alloc),
            (offer.second, port.drive_alloc_2),
        ):
            if tag is None:
                continue
            size = tag % 4
            address = 0x8000_2000 + 8 * tag + ((tag * 3) & (8 - (1 << size)))
            drive(tag, size=size, addr_valid=True, address=address)
            accepted = model.alloc(tag, False, size, addr_valid=True, address=address)
            assert accepted == (tag in offer.admitted)
            if accepted:
                data = 0xFEDC_BA98_7654_3210 ^ (tag * 0x0101_0101_0101_0101)
                record_store(architectural, address, data, size)
                updates.append((tag, data))
        await Timer(1, unit="ns")
        offer.check_inputs(
            dut.i_alloc, dut.i_alloc_2, dut.slot1_alloc_en, dut.slot2_alloc_en
        )
        await step()
        port.clear_alloc()
        port.clear_alloc_2()
        assert bool(dut.o_dispatch_full.value) == port.full
        assert bool(dut.o_dispatch_full_for_2.value) == port.full_for_2
        pending.extend(offer.admitted)
        for tag, data in updates:
            port.drive_data_update(tag, data)
            model.data_update(tag, data)
            await step()
            port.clear_data_update()

    while pending:
        await drain_one()
    for _ in range(3):
        await step()
    assert port.empty and port.committed_empty and not model.inflight
    assert written == architectural


@cocotb.test()
async def test_adjacent_commits_and_delayed_installation(dut: Any) -> None:
    """Wrap the ROB behind a stalled SQ, then overlap cached writes and replies."""
    port, model = await setup(dut)
    rng = random.Random(614)
    bins: set[str] = set()
    installed: dict[int, int] = {}
    architectural: dict[int, int] = {}
    launches: dict[int, MemWriteReq] = {}
    acknowledgments: list[tuple[int, int]] = []
    installations: list[tuple[int, int]] = []
    cycle = 0
    registered_pair: list[RandomStore] = []
    strobe = False
    rob = 30

    async def tick(
        *,
        pair: list[RandomStore] | None = None,
        update: RandomStore | None = None,
        retire: list[RandomStore] | None = None,
        ready: bool = False,
    ) -> None:
        nonlocal registered_pair, strobe, cycle
        port.clear_alloc()
        port.clear_alloc_2()
        port.clear_addr_update()
        port.clear_data_update()
        port.clear_commit()
        port.clear_commit_2()
        port.clear_mem_write_done()
        port.drive_rob_head_tag(rob)
        dut.i_coherent_store_ready.value = ready
        dut.i_coherent_store_pending.value = bool(installations)
        dut.i_commit_valid_comb.value = bool(retire)
        dut.i_commit_valid_comb_2.value = bool(retire)
        if registered_pair:
            port.drive_commit(registered_pair[0].tag)
            port.drive_commit_2(registered_pair[1].tag)
        if pair:
            port.drive_alloc(pair[0].tag, size=pair[0].size)
            port.drive_alloc_2(pair[1].tag, size=pair[1].size)
        if update:
            port.drive_addr_update(update.tag, update.address)
            port.drive_data_update(update.tag, update.data)
        done = bool(acknowledgments and acknowledgments[0][0] <= cycle)
        if done:
            port.drive_mem_write_done()
        await Timer(1, unit="ns")
        assert port.count == int(dut.o_dispatch_count.value) == model.count
        assert (
            port.empty == model.empty and int(dut.o_dispatch_empty.value) == model.empty
        )
        assert port.full == model.full
        assert port.full_for_2 == (model.window_occupancy >= SQ_DEPTH - 1)
        if model.count == SQ_DEPTH:
            bins.add("full")
        check_drain(dut, model, cached_strobe=strobe)
        if model.local_committed_empty and model.registered_idle and installations:
            bins.add("downstream only")
        req = port.read_mem_write()
        assert req.en == strobe, (cycle, req, model.inflight)
        # In this stream every store is a plain cached store. The cursor
        # has settled before credit is enabled. One registered launch may
        # follow when the two-entry FIFO has space after this edge.
        model.advance_edge(committing=bool(retire or registered_pair))
        if installations and installations[0][0] <= cycle:
            _, sequence = installations.pop(0)
            model.install(sequence)
            write = launches[sequence]
            record_write(installed, write)
        if done:
            _, sequence = acknowledgments.pop(0)
            assert model.mem_write_done(transfer=True).sequence == sequence
            installations.append((cycle + rng.randint(4, 12), sequence))
        if strobe:
            if done:
                bins.add("launch with done")
            if acknowledgments:
                bins.add("overlap")
            owner = model.mem_write_initiate()
            assert req == MemWriteReq(
                True,
                owner.address,
                store_beat(owner.data, owner.size),
                store_strobe(owner.address, owner.size),
            ), (cycle, owner, req)
            assert int(dut.o_mem_write_size.value) == owner.size
            assert int(dut.o_coherent_write_tag.value) == owner.rob_tag
            assert int(dut.o_mem_write_is_cached.value)
            assert not int(dut.o_mem_write_is_mmio.value)
            assert owner.sequence not in launches
            launches[owner.sequence] = req
            acknowledgments.append((cycle + rng.randint(1, 8), owner.sequence))
        strobe = (
            ready
            and len(model.inflight) < 2
            and any(e.valid and e.committed and not e.sent for e in model.entries)
        )
        for op in registered_pair:
            model.commit(op.tag)
            record_store(architectural, op.address, op.data, op.size)
        registered_pair = retire or []
        if update:
            model.addr_update(update.tag, update.address)
            model.data_update(update.tag, update.data)
        if pair:
            for op in pair:
                if any(
                    e.valid and e.committed and e.rob_tag == op.tag
                    for e in model.entries
                ):
                    bins.add("live reuse")
                assert model.alloc(op.tag, False, op.size)
        await port.step()
        cycle += 1

    # Retire an adjacent pair, then fifteen non-store pairs, while cached
    # credit is held off. The next store pair reuses both still-live tags.
    for _ in range(8):
        for index in range(SQ_DEPTH // 2):
            pair = []
            for slot in (0, 1):
                size = rng.randrange(4)
                address = 0x80001000 + (rng.randrange(32) & ~((1 << size) - 1))
                pair.append(
                    RandomStore(
                        (rob + slot) & MASK_TAG,
                        size,
                        address,
                        rng.getrandbits(64),
                        cycle,
                    )
                )
            await tick(pair=pair)
            for update in rng.sample(pair, 2):
                await tick(update=update)
            await tick(retire=pair)
            if rob == MASK_TAG - 1:
                bins.add("wrap")
            rob = (rob + 2) & MASK_TAG
            await tick()
            if index == 0:
                for _ in range(15):
                    rob = (rob + 2) & MASK_TAG
                    await tick()
        for _ in range(300):
            await tick(ready=rng.random() < 0.85)
            if model.empty and not installations and not acknowledgments:
                break
        else:
            raise AssertionError(
                ("cached drain timeout", model.inflight, installations)
            )
        await tick()
        await tick()
        assert installed == architectural
        assert len(launches) == model.next_sequence
        assert port.empty and port.committed_empty
    assert {
        "wrap",
        "live reuse",
        "full",
        "overlap",
        "launch with done",
        "downstream only",
    } <= bins, bins


@cocotb.test()
async def test_sc_drain_and_discard_ownership(dut: Any) -> None:
    """Hold drain through selected SC cancellation and a completed SC transfer."""
    port, model = await setup(dut)
    for permit in (False, True):
        tag = 7
        port.drive_rob_head_tag(tag)
        port.drive_alloc(tag, is_sc=True)
        assert model.alloc(tag, False, MEM_SIZE_WORD, is_sc=True)
        await port.step()
        port.clear_alloc()
        port.drive_addr_update(tag, 0x8000_1004)
        port.drive_data_update(tag, 0x1234_5678)
        model.addr_update(tag, 0x8000_1004)
        model.data_update(tag, 0x1234_5678)
        await port.step()
        port.clear_addr_update()
        port.clear_data_update()
        model.selected_sc = tag
        dut.i_coherent_sc_pending.value = 1
        dut.i_coherent_sc_tag.value = tag
        dut.i_coherent_store_ready.value = 0
        for _ in range(3):
            await Timer(1, unit="ns")
            check_drain(dut, model)
            assert not port.read_mem_write().en
            await port.step()
        if permit:
            port.drive_commit(tag)
            model.commit(tag)
            await port.step()
            port.clear_commit()
            check_drain(dut, model)
            await port.step()
            check_drain(dut, model, cached_strobe=True)
            req = port.read_mem_write()
            assert req == MemWriteReq(True, 0x80001004, wbeat(0x12345678), 0xF0)
            assert int(dut.o_coherent_write_sc.value)
            owner = model.mem_write_initiate()
            await port.step()
            port.drive_mem_write_done()
            model.advance_edge()
            model.mem_write_done()
            await port.step()
            port.clear_mem_write_done()
            assert not owner.valid
        else:
            port.drive_sc_discard(tag)
            model.sc_discard(tag)
            await port.step()
            port.clear_sc_discard()
        for _ in range(4):
            check_drain(dut, model)
            assert port.empty and not port.read_mem_write().en
            model.advance_edge()
            await port.step()
        model.selected_sc = None
        dut.i_coherent_sc_pending.value = 0
        await Timer(1, unit="ns")
        check_drain(dut, model)
        assert port.committed_empty


@cocotb.test()
async def test_constrained_random(dut: Any) -> None:
    """Compare random stores, commits, drains, and flushes with a reference.

    Sample every cycle to catch pipelined writes. Each must be the oldest
    committed, unwritten store, with matching address, beat, and strobe.
    Check live count every cycle and drain every committed store.

    Partial flush kills younger uncommitted stores; commit-time recovery
    kills all uncommitted stores. Exercise same-cycle registered commits
    on either slot, including nonadjacent tags. The core excludes this
    overlap and uses adjacent commit tags. Full flush waits for committed
    stores to drain, as in the core.
    """
    dut_if, _ = await setup(dut)
    rng = random.Random(42)

    stores: list[RandomStore] = []
    # ROB tags step by 2 per store; the odd tag before each store stands for
    # the other instruction (a branch, say) that a partial flush names.
    next_tag = 2
    done_due = False
    quiet = 0  # no allocation for this many cycles after a flush
    writes_checked = 0
    committed_total = 0
    flushes = {"partial": 0, "commit-time": 0, "full": 0}
    flush_cycle_commits = {"slot 1": 0, "slot 2": 0}

    def uncommitted() -> list[RandomStore]:
        return [st for st in stores if not st.committed]

    def head_tag() -> int:
        """ROB head: the instruction just older than the oldest uncommitted store."""
        pending = uncommitted()
        return ((pending[0].tag if pending else next_tag) - 1) & MASK_TAG

    def ready(st: RandomStore) -> bool:
        return st.addr_sent and st.data_sent

    def clear_drives() -> None:
        dut_if.clear_alloc()
        dut_if.clear_alloc_2()
        dut_if.clear_addr_update()
        dut_if.clear_data_update()
        dut_if.clear_commit()
        dut_if.clear_commit_2()
        dut_if.clear_partial_flush()
        dut_if.clear_flush_all()
        dut.i_flush_after_head_commit.value = 0

    async def check_cycle(cycle: int) -> bool:
        """Check the count and the write bus; return whether a write completes now."""
        nonlocal done_due, writes_checked
        await Timer(1, unit="ns")
        assert dut_if.count == len(stores), (
            f"cycle {cycle}: count DUT={dut_if.count} reference={len(stores)}"
        )
        complete_now = done_due
        done_due = False
        req = dut_if.read_mem_write()
        if req.en:
            expected = next((st for st in stores if not st.launched), None)
            assert expected is not None and expected.committed, (
                f"cycle {cycle}: write to 0x{req.addr:x} launched with no committed "
                "store waiting to drain"
            )
            assert req.addr == expected.address, (
                f"cycle {cycle}: tag {expected.tag} wrote 0x{req.addr:x}, "
                f"expected 0x{expected.address:x}"
            )
            beat = store_beat(expected.data, expected.size)
            assert req.data == beat, (
                f"cycle {cycle}: tag {expected.tag} wrote data 0x{req.data:016x}, "
                f"expected 0x{beat:016x}"
            )
            strobe = store_strobe(expected.address, expected.size)
            assert req.byte_en == strobe, (
                f"cycle {cycle}: tag {expected.tag} strobe 0x{req.byte_en:02x}, "
                f"expected 0x{strobe:02x}"
            )
            expected.launched = True
            done_due = True
            writes_checked += 1
        return complete_now

    def complete_write(complete_now: bool) -> None:
        """Acknowledge last cycle's write, as the router does for a BRAM store."""
        if complete_now:
            assert stores and stores[0].launched
            stores.pop(0)
            dut_if.drive_mem_write_done()
        else:
            dut_if.clear_mem_write_done()

    def commit(st: RandomStore, slot2: bool = False) -> None:
        nonlocal committed_total
        if slot2:
            dut_if.drive_commit_2(st.tag)
        else:
            dut_if.drive_commit(st.tag)
        st.committed = True
        committed_total += 1

    def send_updates(cycle: int) -> None:
        waiting_addr = [
            st for st in stores if not st.addr_sent and st.alloc_cycle < cycle
        ]
        if waiting_addr and rng.random() < 0.5:
            st = rng.choice(waiting_addr)
            dut_if.drive_addr_update(st.tag, st.address)
            st.addr_sent = True
        waiting_data = [
            st for st in stores if not st.data_sent and st.alloc_cycle < cycle
        ]
        if waiting_data and rng.random() < 0.5:
            st = rng.choice(waiting_data)
            dut_if.drive_data_update(st.tag, st.data)
            st.data_sent = True

    def can_allocate(tag: int) -> bool:
        """Keep live tags distinct and inside a window that ages compare correctly."""
        if any(st.tag == tag for st in stores):
            return False
        return not stores or ((tag - stores[0].tag) & MASK_TAG) < 24

    def new_store(cycle: int) -> RandomStore:
        nonlocal next_tag
        size = rng.choice(
            [MEM_SIZE_BYTE, MEM_SIZE_HALF, MEM_SIZE_WORD, MEM_SIZE_DOUBLE]
        )
        address = rng.randrange(0, 0x1_0000) & ~((1 << size) - 1)
        st = RandomStore(next_tag, size, address, rng.getrandbits(64), cycle)
        next_tag = (next_tag + 2) & MASK_TAG
        stores.append(st)
        return st

    num_cycles = 3000
    for cycle in range(num_cycles):
        complete_now = await check_cycle(cycle)
        clear_drives()
        complete_write(complete_now)
        pending = uncommitted()
        action = rng.random()

        if action < 0.03 and pending:
            # Partial flush at a branch just older than pending[k]: kills
            # pending[k:]. When k > 0 the oldest pending store may take its
            # registered commit in the same cycle, and when k > 1 the next one
            # may take slot 2; the ROB head is then already past both.
            k = rng.randrange(len(pending))
            if k > 0 and ready(pending[0]) and rng.random() < 0.5:
                commit(pending[0])
                flush_cycle_commits["slot 1"] += 1
                if k > 1 and ready(pending[1]) and rng.random() < 0.5:
                    commit(pending[1], slot2=True)
                    flush_cycle_commits["slot 2"] += 1
            flush_tag = (pending[k].tag - 1) & MASK_TAG
            dut_if.drive_rob_head_tag(head_tag())
            dut_if.drive_partial_flush(flush_tag)
            for st in pending[k:]:
                stores.remove(st)
            next_tag = (flush_tag + 1) & MASK_TAG
            quiet = 2
            flushes["partial"] += 1
        elif action < 0.045 and pending:
            # Commit-time recovery: the mispredicted branch, just older than
            # the oldest store left uncommitted, has retired, so the ROB head
            # is past it and no store ranks younger than the flush tag by age.
            # i_flush_after_head_commit alone removes every uncommitted store,
            # except those whose registered commits land in this cycle.
            if ready(pending[0]) and rng.random() < 0.5:
                commit(pending[0])
                flush_cycle_commits["slot 1"] += 1
                if len(pending) > 1 and ready(pending[1]) and rng.random() < 0.5:
                    commit(pending[1], slot2=True)
                    flush_cycle_commits["slot 2"] += 1
            branch = head_tag()
            dut_if.drive_rob_head_tag(branch + 1)
            dut_if.drive_partial_flush(branch)
            dut.i_flush_after_head_commit.value = 1
            for st in uncommitted():
                stores.remove(st)
            next_tag = (branch + 1) & MASK_TAG
            quiet = 2
            flushes["commit-time"] += 1
        elif (
            action < 0.06
            and not any(st.committed for st in stores)
            and not complete_now
        ):
            # Full flush: its sources first wait for o_committed_empty.
            dut_if.drive_flush_all()
            stores.clear()
            quiet = 2
            flushes["full"] += 1
        else:
            pending = uncommitted()
            if pending and ready(pending[0]) and rng.random() < 0.4:
                commit(pending[0])
                if len(pending) > 1 and ready(pending[1]) and rng.random() < 0.3:
                    commit(pending[1], slot2=True)
            send_updates(cycle)
            if (
                quiet == 0
                and rng.random() < 0.4
                and not dut_if.full
                and can_allocate(next_tag)
            ):
                st = new_store(cycle)
                dut_if.drive_alloc(rob_tag=st.tag, size=st.size)
                if (
                    rng.random() < 0.3
                    and not dut_if.full_for_2
                    and can_allocate(next_tag)
                ):
                    st2 = new_store(cycle)
                    dut_if.drive_alloc_2(rob_tag=st2.tag, size=st2.size)
            dut_if.drive_rob_head_tag(head_tag())
            quiet = max(0, quiet - 1)
        await dut_if.step()

    # Drain: no more allocations or flushes; every store gets its address and
    # data, commits in order, and must reach the bus.
    for cycle in range(num_cycles, num_cycles + 400):
        complete_now = await check_cycle(cycle)
        clear_drives()
        if not stores and not complete_now:
            break
        complete_write(complete_now)
        pending = uncommitted()
        if pending and ready(pending[0]):
            commit(pending[0])
        send_updates(cycle)
        dut_if.drive_rob_head_tag(head_tag())
        await dut_if.step()
    clear_drives()
    dut_if.clear_mem_write_done()

    assert not stores, f"{len(stores)} stores never drained"
    assert writes_checked == committed_total, (
        f"{committed_total} stores committed but {writes_checked} writes reached the bus"
    )
    assert dut_if.count == 0 and dut_if.empty
    assert all(count > 0 for count in flushes.values()), f"flush coverage: {flushes}"
    assert all(count > 0 for count in flush_cycle_commits.values()), (
        f"flush-cycle commit coverage: {flush_cycle_commits}"
    )
    cocotb.log.info(
        f"{writes_checked} writes checked; flushes: {flushes}; "
        f"commits in flush cycles: {flush_cycle_commits}"
    )


# ============================================================================
# SC discard on failure
# ============================================================================
@cocotb.test()
async def test_sc_discard_on_failure(dut: Any) -> None:
    """SC entry invalidated when i_sc_discard is asserted."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD, is_sc=True)
    model.alloc(5, False, MEM_SIZE_WORD, is_sc=True)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 1, f"Expected count=1, got {dut_if.count}"

    # A failed SC is discarded rather than drained.
    dut_if.drive_sc_discard(rob_tag=5)
    model.sc_discard(5)
    await dut_if.step()
    dut_if.clear_sc_discard()

    assert dut_if.count == 0, f"SC should be discarded, count={dut_if.count}"

    # Head pointer advances past invalidated entry on next cycle
    await dut_if.step()
    assert dut_if.empty, "SQ should be empty after SC discard + head advance"


# ============================================================================
# committed_empty signal
# ============================================================================
@cocotb.test()
async def test_committed_empty_signal(dut: Any) -> None:
    """Check committed-empty with immediate installation and no downstream hold."""
    dut_if, model = await setup(dut)
    await Timer(1, unit="ns")

    assert bool(dut_if.committed_empty), "committed_empty should be true when SQ empty"

    dut_if.drive_alloc(rob_tag=3, size=MEM_SIZE_WORD)
    model.alloc(3, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=3, address=0x1000)
    model.addr_update(3, 0x1000)
    dut_if.drive_data_update(rob_tag=3, data=0xAA)
    model.data_update(3, 0xAA)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()

    await Timer(1, unit="ns")
    assert bool(dut_if.committed_empty), (
        "committed_empty should be true with only uncommitted entries"
    )

    dut_if.drive_commit(3)
    model.commit(3)
    await dut_if.step()
    dut_if.clear_commit()

    await Timer(1, unit="ns")
    assert not bool(dut_if.committed_empty), (
        "committed_empty should be false with committed entry"
    )

    write_req = await complete_mem_write(dut_if, model)
    assert write_req.en, "Expected memory write after commit"

    await Timer(1, unit="ns")
    assert bool(dut_if.committed_empty), (
        "committed_empty should be true after write completes"
    )


# ============================================================================
# FP64 forwarding edge cases
# ============================================================================


@cocotb.test()
async def test_forward_fld_from_fsw_stalls(dut: Any) -> None:
    """An FSW matches an FLD at the same address but cannot cover all its bytes."""
    dut_if, model = await setup(dut)

    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=1,
        address=0x5000,
        data=0x3F800000,  # 1.0f
        is_fp=True,
        size=MEM_SIZE_WORD,
    )

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x5000, rob_tag=5, size=MEM_SIZE_DOUBLE)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "FLD at FSW address should match"
    assert not fwd.can_forward, (
        "WORD store cannot forward to DOUBLE load (size mismatch)"
    )
    dut_if.clear_sq_check()


@cocotb.test()
async def test_forward_lh_from_fsd_both_words(dut: Any) -> None:
    """An FSD forwards its dword image to covered halfword loads in either word."""
    dut_if, model = await setup(dut)

    fp64_data = 0xDEADBEEF_CAFEBABE
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=3,
        address=0x7000,
        data=fp64_data,
        is_fp=True,
        size=MEM_SIZE_DOUBLE,
    )

    dut_if.drive_rob_head_tag(0)
    # LH at FSD base: the LQ extracts lanes 0-1 from the dword image
    dut_if.drive_sq_check(addr=0x7000, rob_tag=5, size=MEM_SIZE_HALF)
    await dut_if.step()  # Wait for registered SQ forwarding output

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "LH at FSD base should match"
    assert fwd.can_forward, "FSD covers a half load anywhere in its dword"
    assert fwd.data == fp64_data, (
        f"Expected the full dword image (LQ extracts half 0), got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()
    await dut_if.step()

    # LH at FSD addr+6: the same dword image, LQ extracts lanes 6-7
    dut_if.drive_sq_check(addr=0x7006, rob_tag=5, size=MEM_SIZE_HALF)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert fwd.match, "LH in FSD high word should match"
    assert fwd.can_forward, "FSD covers a half load anywhere in its dword"
    assert fwd.data == fp64_data, (
        f"Expected the full dword image (LQ extracts half 3), got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding - unresolved older store blocks forwarding
# ============================================================================
@cocotb.test()
async def test_no_forward_while_older_addr_unknown(dut: Any) -> None:
    """A matching older store must not forward while any older address is unknown.

    Store A is resolved at the load's address; a newer store B, still older
    than the load, has no address yet. The CAM winner (A) cannot be trusted,
    because B may resolve to the same address. The LQ's forward gate
    consumes o_sq_all_older_addrs_known, registered from the same scan as
    can_forward, and must see 0 here. Once B resolves to the same address,
    forwarding must deliver B's (newest-older) data, not A's.
    """
    dut_if, model = await setup(dut)

    # Store A: older, fully resolved at the probe address.
    await alloc_addr_data(dut_if, model, rob_tag=2, address=0x6000, data=0xAAAA5555)

    # Store B: newer than A but still older than the load; address unknown.
    dut_if.drive_alloc(rob_tag=4, size=MEM_SIZE_WORD)
    model.alloc(4, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    # Probe: load (tag 6) at A's address while B's address is unresolved.
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=0x6000, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()

    assert not dut_if.read_all_older_addrs_known(), (
        "all_older_addrs_known must be 0 while an older store's address is "
        "unresolved; the LQ forward gate depends on it"
    )
    dut_if.clear_sq_check()
    await dut_if.step()

    # B resolves to the same address with different data: it is the newest
    # older store, so a re-probe must forward B's data, not A's.
    dut_if.drive_addr_update(4, 0x6000)
    model.addr_update(4, 0x6000, False)
    dut_if.drive_data_update(4, 0xBBBB1111)
    model.data_update(4, 0xBBBB1111)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()

    dut_if.drive_sq_check(addr=0x6000, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert dut_if.read_all_older_addrs_known(), "All older addresses resolved"
    assert fwd.match and fwd.can_forward, "Resolved same-address stores forward"
    assert fwd.data == 0xBBBB1111, (
        f"Newest older store must win: expected 0xBBBB1111, got 0x{fwd.data:x}"
    )
    dut_if.clear_sq_check()


# ============================================================================
# Forwarding - stale age-reference window on same-cycle ROB tag reuse
# ============================================================================
@cocotb.test()
async def test_stale_head_reused_tag_misrank_window(dut: Any) -> None:
    """Check forwarding with a reused tag and a stale registered ROB head.

    rob_head_tag_q lags i_rob_head_tag by one cycle. Force a reused store tag
    to rank oldest for that cycle. As in the core, allocate it without an
    address: all_older_addrs_known must be false, blocking forwarding.
    After the head catches up and the address resolves, the store must
    rank younger than the load and cannot forward to it.
    """
    dut_if, model = await setup(dut)

    # Cycle W: allocate tag 4 with head 4, then advance the input head.
    # This forces stale-head ranking without modeling ROB allocation timing.
    dut_if.drive_rob_head_tag(4)
    dut_if.drive_alloc(rob_tag=4, size=MEM_SIZE_WORD)
    model.alloc(4, False, MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    # Cycle X: head is 5 but rob_head_tag_q is 4. Probe with the older load
    # at tag 6 while the reused store is misranked as age 0.
    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_check(addr=0x7000, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()

    # The addressless store must keep all-known low during the stale scan.
    assert not dut_if.read_all_older_addrs_known(), (
        "Misranked reused-tag store must surface as an unresolved older "
        "store during the stale-reference cycle (LQ forward gate blocks)"
    )
    fwd = dut_if.read_sq_forward()
    assert not fwd.can_forward, "Nothing resolved at this address to forward"
    dut_if.clear_sq_check()
    await dut_if.step()

    # With rob_head_tag_q=5, store 4 ranks younger. Resolve it at the probe
    # address; it must neither forward to nor block the older load.
    dut_if.drive_addr_update(4, 0x7000)
    model.addr_update(4, 0x7000, False)
    dut_if.drive_data_update(4, 0xDEADBEEF)
    model.data_update(4, 0xDEADBEEF)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()

    dut_if.drive_sq_check(addr=0x7000, rob_tag=6, size=MEM_SIZE_WORD)
    await dut_if.step()

    fwd = dut_if.read_sq_forward()
    assert dut_if.read_all_older_addrs_known(), (
        "The reused-tag store ranks younger than the load once the "
        "reference catches up; no older store is unresolved"
    )
    assert not fwd.can_forward, "A younger store must never forward to an older load"
    dut_if.clear_sq_check()


# ============================================================================
# Capacity after a flush tail pullback and an SC-discard hole
# ============================================================================
@cocotb.test()
async def test_pointer_full_with_hole(dut: Any) -> None:
    """A flush reclaims tail slots; an SC-discard hole still consumes ring capacity.

    Allocate tags 0,1,2,5,6,7, then flush after tag 4. Once the tail pulls
    back on the next edge, three entries remain and SQ_DEPTH - 3 slots are
    reusable. Fill the queue, then discard an SC in the middle: the ring stays
    full with SQ_DEPTH - 1 live entries, and the discarded slot stays
    unavailable until the head passes it.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(0)

    # In-order allocation; tags 5,6,7 are younger than flush_tag=4.
    for tag in [0, 1, 2, 5, 6, 7]:
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        model.alloc(tag, False, MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 6, f"Expected 6 entries, got {dut_if.count}"
    assert model.count == 6

    # Flush the suffix at tags 5, 6, and 7. Wait one cycle for tail pullback
    # before allocating, as redirect/refill latency requires in the core.
    dut_if.drive_partial_flush(flush_tag=4)
    model.partial_flush(4, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()
    assert model.window_occupancy == 6
    model.recover_tail()
    await dut_if.step()  # tail pullback applies from registered state
    assert model.window_occupancy == 3

    assert dut_if.count == 3, f"Expected 3 valid entries, got {dut_if.count}"
    assert model.count == 3
    dut_full_after_flush = dut_if.full
    model_full_after_flush = model.full
    assert not dut_full_after_flush, "SQ should not be full after partial flush"
    assert not model_full_after_flush, "Model should not be full after partial flush"

    # SQ_DEPTH - 3 allocations refill the window. Use locals so mypy does not
    # carry narrowed full properties out of the loop and mark assertions
    # unreachable.
    for i in range(SQ_DEPTH - 3):
        dut_full_now = dut_if.full
        model_full_now = model.full
        assert not dut_full_now, f"SQ reported full too early at alloc {i}"
        assert not model_full_now, f"Model reported full too early at alloc {i}"
        is_sc = i == 2
        dut_if.drive_alloc(rob_tag=10 + i, size=MEM_SIZE_WORD, is_sc=is_sc)
        model.alloc(10 + i, False, MEM_SIZE_WORD, is_sc=is_sc)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == SQ_DEPTH, (
        f"Expected {SQ_DEPTH} valid entries, got {dut_if.count}"
    )
    assert model.count == SQ_DEPTH, f"Model count must match DUT (got {model.count})"
    assert dut_if.full, f"SQ must be full at {SQ_DEPTH} valid entries"
    assert model.full, f"Model must be window-full at {SQ_DEPTH} entries"

    # Failed SC discard leaves a mid-window hole. Pure-tail allocation must
    # not reuse it: the window (and therefore full) is unchanged even though
    # the live count dropped.
    dut_if.drive_sc_discard(12)
    model.sc_discard(12)
    await dut_if.step()
    dut_if.clear_sc_discard()

    assert dut_if.count == SQ_DEPTH - 1, (
        f"Expected {SQ_DEPTH - 1} valid entries, got {dut_if.count}"
    )
    assert model.count == SQ_DEPTH - 1, (
        f"Model count must match DUT (got {model.count})"
    )
    assert dut_if.full, "sc hole must keep consuming capacity (no hole reuse)"
    assert model.full, "Model must stay window-full across the sc hole"


# ============================================================================
# Drain order after a partial flush and re-dispatch
# ============================================================================
@cocotb.test()
async def test_partial_flush_hole_reuse_does_not_strand_committed_stores(
    dut: Any,
) -> None:
    """Reused flush slots must preserve program-order store drain.

    Putting a younger uncommitted store before an older one can block the
    older store indefinitely, deadlocking a load that waits for it. It can
    also reorder same-address writes and leave stale memory.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(2)

    old_addrs = [0x1000 + 0x10 * i for i in range(6)]
    new_addrs = [0x2000 + 0x10 * i for i in range(4)]

    # Six in-flight stores, program order tags 2,4,...,12.
    for i, tag in enumerate([2, 4, 6, 8, 10, 12]):
        await alloc_addr_data(dut_if, model, tag, old_addrs[i], 0xA0 + i)

    # Partial flush at tag 9: kills tags 10 and 12, the two youngest.
    dut_if.drive_partial_flush(9)
    model.partial_flush(9, 2)
    await dut_if.step()
    dut_if.clear_partial_flush()
    model.recover_tail()
    await dut_if.step()  # tail pullback applies the cycle after the flush

    # Re-dispatch four younger stores (tags 10,12,14,16). The first two take
    # the slots the flush freed.
    for i, tag in enumerate([10, 12, 14, 16]):
        await alloc_addr_data(dut_if, model, tag, new_addrs[i], 0xB0 + i)

    drained: list[int] = []

    async def commit_and_drain(tag: int, what: str) -> None:
        dut_if.drive_commit(tag)
        await dut_if.step()
        dut_if.clear_commit()
        write_req = await wait_for_mem_write(dut_if, max_cycles=12)
        assert write_req.en, (
            f"SQ stopped draining while committed stores are pending ({what}): "
            "a younger uncommitted store ahead of them in ring order is "
            "blocking the drain"
        )
        drained.append(write_req.addr)
        await dut_if.step()
        dut_if.drive_mem_write_done()
        await dut_if.step()
        dut_if.clear_mem_write_done()
        await dut_if.step()

    # Drain survivors 2..8, then the replacements. Tags 10 and 12 must drain
    # while 14 and 16 remain uncommitted; incorrect ring order would block them.
    for tag in [2, 4, 6, 8]:
        await commit_and_drain(tag, f"survivor tag {tag}")
    await commit_and_drain(10, "oldest post-flush store (tag 10)")
    await commit_and_drain(12, "tag 12")
    await commit_and_drain(14, "tag 14")
    await commit_and_drain(16, "tag 16")

    expected = old_addrs[:4] + new_addrs
    assert drained == expected, (
        f"stores drained out of program order: {[hex(a) for a in drained]} != "
        f"{[hex(a) for a in expected]}; same-address stores would leave stale "
        "data in memory"
    )


# ============================================================================
# Registered commit in a commit-time recovery flush cycle
# ============================================================================
@cocotb.test()
async def test_commit_cycle_registered_guard_survives_flush_after_head(
    dut: Any,
) -> None:
    """Commit-time recovery preserves a store whose registered commit arrives with it.

    The combinational commit preceded the flush; the SQ has not yet latched
    sq_committed. i_flush_after_head_commit kills all uncommitted stores,
    so the matching registered commit must exempt this store. The core
    retires the mispredicted branch alone before recovery; this test
    isolates the SQ guard.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(3)

    await alloc_addr_data(dut_if, model, 3, 0x3000, 0xDD)

    # Same cycle: registered commit of store 3 (its combinational commit fired
    # the previous cycle) plus a commit-time recovery flush for the branch at
    # tag 4. The head is past the branch, at 5, so by age the store is older
    # than the flush tag and only i_flush_after_head_commit would remove it.
    dut_if.drive_commit(3)
    dut_if.drive_rob_head_tag(5)
    dut.i_flush_after_head_commit.value = 1
    dut_if.drive_partial_flush(4)
    await dut_if.step()
    dut_if.clear_partial_flush()
    dut.i_flush_after_head_commit.value = 0
    dut_if.clear_commit()

    assert dut_if.count == 1, (
        "commit-time recovery flush removed a store whose registered commit "
        "arrived in the same cycle"
    )
    write_req = await wait_for_mem_write(dut_if, max_cycles=8)
    assert write_req.en and write_req.addr == 0x3000, (
        "flush-cycle-committed store never drained after the flush"
    )


# ============================================================================
# Tier-matched store drain sequencing
# ============================================================================
@cocotb.test()
async def test_mixed_tier_stores_do_not_overlap_in_flight(dut: Any) -> None:
    """A store never launches behind an in-flight write of the other tier.

    The router ORs the BRAM tier's fast done with the cached tier's done into the
    queue's single write-done, so two tiers in flight could drop a done and hang
    the drain. Cached stores are at DdrBase, BRAM stores below it.
    """
    dut_if, model = await setup(dut)
    cached_base = 0x8000_4000
    bram_base = 0x0000_4000
    addrs = [
        bram_base,
        cached_base,
        cached_base + 8,
        bram_base + 8,
        bram_base + 16,
        cached_base + 16,
    ]

    for i, addr in enumerate(addrs):
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=i,
            address=addr,
            data=0x3333_0000 + i,
            size=MEM_SIZE_DOUBLE,
        )
    for tag in list(range(1, len(addrs))) + [0]:
        dut_if.drive_commit(tag)
        model.commit(tag)
        await dut_if.step()
        dut_if.clear_commit()

    # Each write is acknowledged two cycles after launch, like a slow tier.
    in_flight: list[int] = []
    launched: list[MemWriteReq] = []
    prev_cached: bool | None = None
    for cycle in range(12 * len(addrs)):
        await Timer(1, unit="ns")
        if in_flight and in_flight[0] <= cycle:
            in_flight.pop(0)
            dut_if.drive_mem_write_done()
            model.mem_write_done()
            model.advance_head()
        else:
            dut_if.clear_mem_write_done()
        write_req = dut_if.read_mem_write()
        if write_req.en:
            is_cached = write_req.addr >= 0x8000_0000
            assert not (
                in_flight and prev_cached is not None and is_cached != prev_cached
            ), (
                f"Launched {'cached' if is_cached else 'BRAM'} store {write_req.addr:#x} "
                f"behind {len(in_flight)} in-flight write(s) of the other tier"
            )
            launched.append(write_req)
            prev_cached = is_cached
            model.mem_write_initiate()
            in_flight.append(cycle + 2)
        await dut_if.step()
        if len(launched) == len(addrs) and not in_flight:
            break
    dut_if.clear_mem_write_done()
    await dut_if.step()
    await dut_if.step()
    assert [w.addr for w in launched] == addrs, "Stores must leave in program order"
    assert dut_if.empty, "SQ should be empty after all stores drain"


# ============================================================================
# cbo.zero: one write per cached entry, eight zero beats per uncached entry
# ============================================================================
CBO_BLOCK = 64


async def alloc_zero_block(
    dut_if: SQInterface, rob_tag: int, address: int, junk_data: int = MASK64
) -> None:
    """Allocate a cbo.zero entry and supply its rs1 address and src2 value.

    MEM_RS sends a data update for every SQ entry; a zero entry ignores it.
    """
    dut_if.drive_alloc(rob_tag, size=MEM_SIZE_BYTE, is_zero=True)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(rob_tag, address)
    dut_if.drive_data_update(rob_tag, junk_data)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()


async def collect_writes(
    dut_if: SQInterface, count: int, done_delay: int = 1, max_cycles: int = 200
) -> tuple[list[MemWriteReq], list[int]]:
    """Collect count write launches, answering each done_delay cycles later.

    Returns the writes and the SQ live count sampled at each launch.
    """
    writes: list[MemWriteReq] = []
    counts: list[int] = []
    pending: list[int] = []
    for cycle in range(max_cycles):
        await Timer(1, unit="ns")
        if pending and pending[0] <= cycle:
            pending.pop(0)
            dut_if.drive_mem_write_done()
        else:
            dut_if.clear_mem_write_done()
        write_req = dut_if.read_mem_write()
        if write_req.en:
            writes.append(write_req)
            counts.append(dut_if.count)
            pending.append(cycle + done_delay)
        await dut_if.step()
        if len(writes) == count and not pending:
            break
    dut_if.clear_mem_write_done()
    await dut_if.step()
    await dut_if.step()
    return writes, counts


@cocotb.test()
async def test_cbo_zero_drains_eight_zero_beats(dut: Any) -> None:
    """A zero entry writes its aligned 64-byte block as eight full zero beats.

    rs1 stays unaligned in the entry; the drain aligns it. The entry stays
    live through the first seven beats and frees on the eighth's done.
    """
    dut_if, _model = await setup(dut)

    rs1 = 0x0001_2345_6789_ABED
    block = rs1 & ~(CBO_BLOCK - 1)
    await alloc_zero_block(dut_if, rob_tag=4, address=rs1)
    dut_if.drive_commit(4)
    await dut_if.step()
    dut_if.clear_commit()

    for done_delay in (1,):
        writes, counts = await collect_writes(dut_if, 8, done_delay=done_delay)
        assert len(writes) == 8, f"Expected eight beats, got {len(writes)}"
        for beat, write_req in enumerate(writes):
            assert write_req.addr == (block | (beat << 3)) & MASK_XLEN, (
                f"Beat {beat}: address 0x{write_req.addr:x}"
            )
            assert write_req.data == 0, f"Beat {beat}: data 0x{write_req.data:x}"
            assert write_req.byte_en == 0xFF, (
                f"Beat {beat}: strobe 0x{write_req.byte_en:x}"
            )
        assert all(count == 1 for count in counts), (
            f"The entry must stay live through every beat: {counts}"
        )
    assert dut_if.empty, "The eighth done must free the zero entry"


@cocotb.test()
async def test_cbo_zero_cached_block_is_one_write(dut: Any) -> None:
    """A cached zero entry leaves as one marked write; a younger SD follows.

    The write sits at the block base with zero data and every strobe, carries
    the coherent zero mark and the block-wide L0 invalidation, and its done
    frees the entry.
    """
    dut_if, model = await setup(dut)

    rs1 = 0x8000_0040 + 0x13
    block = rs1 & ~(CBO_BLOCK - 1)
    await alloc_zero_block(dut_if, rob_tag=1, address=rs1)
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=block + 0x18,
        data=0x1122_3344_5566_7788,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.drive_commit(2)
    await dut_if.step()
    dut_if.clear_commit()

    marks: list[tuple[int, int]] = []
    writes: list[MemWriteReq] = []
    pending: list[int] = []
    for cycle in range(200):
        await Timer(1, unit="ns")
        if pending and pending[0] <= cycle:
            pending.pop(0)
            dut_if.drive_mem_write_done()
        else:
            dut_if.clear_mem_write_done()
        write_req = dut_if.read_mem_write()
        if write_req.en:
            writes.append(write_req)
            marks.append(
                (
                    int(dut.o_coherent_write_zero.value),
                    int(dut.o_cache_invalidate_block.value),
                )
            )
            pending.append(cycle + 3)
        await dut_if.step()
        if len(writes) == 2 and not pending:
            break
    dut_if.clear_mem_write_done()
    await dut_if.step()
    assert len(writes) == 2, f"Expected two writes, got {len(writes)}"
    assert writes[0].addr == block and writes[0].data == 0 and writes[0].byte_en == 0xFF
    assert marks[0] == (1, 1), f"The block write carries both marks: {marks[0]}"
    assert writes[1].addr == block + 0x18 and writes[1].data == 0x1122_3344_5566_7788
    assert marks[1] == (0, 0), f"The SD carries neither mark: {marks[1]}"
    assert dut_if.empty


@cocotb.test()
async def test_cbo_zero_uncached_slow_done_and_following_store(dut: Any) -> None:
    """With slow completions an uncached block's beats stay ordered; an SD follows."""
    dut_if, model = await setup(dut)

    rs1 = 0x0000_1040 + 0x13
    block = rs1 & ~(CBO_BLOCK - 1)
    await alloc_zero_block(dut_if, rob_tag=1, address=rs1)
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=2,
        address=block + 0x18,
        data=0x1122_3344_5566_7788,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.drive_commit(2)
    await dut_if.step()
    dut_if.clear_commit()

    writes, counts = await collect_writes(dut_if, 9, done_delay=3)
    assert len(writes) == 9, f"Expected nine writes, got {len(writes)}"
    assert [w.addr for w in writes[:8]] == [block | (b << 3) for b in range(8)]
    assert all(w.data == 0 and w.byte_en == 0xFF for w in writes[:8])
    assert writes[8].addr == block + 0x18 and writes[8].data == 0x1122_3344_5566_7788
    assert counts[:8] == [2] * 8, f"Both entries stay live during the block: {counts}"
    assert dut_if.empty


@cocotb.test()
async def test_cbo_zero_forwarding_waits_in_block(dut: Any) -> None:
    """A younger load anywhere in a pending zero block matches without forwarding.

    Loads outside the block see no conflict, and a younger covering store
    still forwards over the older zero block.
    """
    dut_if, model = await setup(dut)

    rs1 = 0x2000_0105
    block = rs1 & ~(CBO_BLOCK - 1)
    await alloc_zero_block(dut_if, rob_tag=3, address=rs1)
    dut_if.drive_rob_head_tag(0)

    for offset, size in (
        (0, MEM_SIZE_BYTE),
        (0x3C, MEM_SIZE_WORD),
        (0x38, MEM_SIZE_DOUBLE),
    ):
        dut_if.drive_sq_check(addr=block + offset, rob_tag=6, size=size)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        assert fwd.match, f"Load at +0x{offset:x} must see the zero block"
        assert not fwd.can_forward, "A zero block never forwards"
        dut_if.clear_sq_check()

    for addr in (block - 8, block + CBO_BLOCK):
        dut_if.drive_sq_check(addr=addr, rob_tag=6, size=MEM_SIZE_DOUBLE)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        assert not fwd.match, f"Load at 0x{addr:x} is outside the block"
        dut_if.clear_sq_check()

    # A load older than the zero entry ignores it.
    dut_if.drive_sq_check(addr=block, rob_tag=2, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    assert not dut_if.read_sq_forward().match, "An older load ignores the zero block"
    dut_if.clear_sq_check()

    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=4,
        address=block + 0x20,
        data=0xCAFE_F00D_1234_5678,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_sq_check(addr=block + 0x20, rob_tag=6, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    fwd = dut_if.read_sq_forward()
    assert fwd.match and fwd.can_forward, "The younger SD covers the load"
    assert fwd.data == 0xCAFE_F00D_1234_5678
    dut_if.clear_sq_check()

    dut_if.drive_sq_check(addr=block + 0x28, rob_tag=6, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    fwd = dut_if.read_sq_forward()
    assert fwd.match and not fwd.can_forward, (
        "Outside the SD the zero block still waits"
    )
    dut_if.clear_sq_check()


@cocotb.test()
async def test_cbo_zero_survives_partial_flush_mid_block(dut: Any) -> None:
    """A committed zero entry keeps draining across a partial flush.

    The flush removes a younger uncommitted store; the block finishes its
    eight beats and the removed store never writes.
    """
    dut_if, model = await setup(dut)

    rs1 = 0x3000_0000
    await alloc_zero_block(dut_if, rob_tag=1, address=rs1)
    await alloc_addr_data(dut_if, model, rob_tag=5, address=0x4000, data=0x55)
    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.clear_commit()

    writes: list[MemWriteReq] = []
    flushed = False
    prev_en = False
    for _cycle in range(120):
        await Timer(1, unit="ns")
        write_req = dut_if.read_mem_write()
        if write_req.en:
            writes.append(write_req)
        if len(writes) == 3 and not flushed:
            dut_if.drive_partial_flush(flush_tag=2)
            flushed = True
        else:
            dut_if.clear_partial_flush()
        # Answer every write on the following cycle.
        if prev_en:
            dut_if.drive_mem_write_done()
        else:
            dut_if.clear_mem_write_done()
        prev_en = write_req.en
        await dut_if.step()
        if len(writes) >= 8 and dut_if.empty:
            break
    dut_if.clear_mem_write_done()
    dut_if.clear_partial_flush()
    assert [w.addr for w in writes] == [rs1 | (b << 3) for b in range(8)], (
        f"Unexpected writes {[hex(w.addr) for w in writes]}"
    )
    assert dut_if.empty


# ============================================================================
# Zicbom: cbo.clean/flush/inval entries free without a write, in order
# ============================================================================
CMO_INVAL = 0
CMO_CLEAN = 1
CMO_FLUSH = 2


async def alloc_cmo(
    dut_if: SQInterface,
    rob_tag: int,
    address: int,
    kind: int,
    is_mmio: bool = False,
    junk_data: int = MASK64,
) -> None:
    """Allocate a Zicbom entry and supply its rs1 address and src2 value.

    MEM_RS sends a data update for every SQ entry; a Zicbom entry ignores it.
    """
    dut_if.drive_alloc(rob_tag, size=MEM_SIZE_BYTE, is_cmo=True, cmo_kind=kind)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(rob_tag, address, is_mmio=is_mmio)
    dut_if.drive_data_update(rob_tag, junk_data)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_data_update()


@cocotb.test()
async def test_cbo_mgmt_frees_without_write(dut: Any) -> None:
    """Each Zicbom kind frees once committed, with no write on the bus.

    In cached DDR, low BRAM and a device window alike, the entry frees on its
    own; flush and inval pulse the block-wide L0 invalidation at rs1, clean
    pulses nothing. An uncommitted entry never frees.
    """
    dut_if, _model = await setup(dut)

    tag = 1
    for address, is_mmio in (
        (0x8000_0040 + 0x13, False),
        (0x0000_1040 + 0x2F, False),
        (0x4000_0010 + 0x05, True),
    ):
        for kind in (CMO_CLEAN, CMO_FLUSH, CMO_INVAL):
            await alloc_cmo(dut_if, tag, address, kind, is_mmio=is_mmio)
            for _ in range(6):
                await dut_if.step()
                assert not dut_if.read_mem_write().en, "An uncommitted CMO never writes"
            assert dut_if.count == 1, "An uncommitted CMO stays live"
            dut_if.drive_commit(tag)
            await dut_if.step()
            dut_if.clear_commit()
            pulses: list[tuple[int, int]] = []
            for _ in range(10):
                await Timer(1, unit="ns")
                assert not dut_if.read_mem_write().en, "A CMO never writes"
                inv = dut_if.read_cache_invalidate()
                if inv["valid"]:
                    pulses.append(
                        (inv["addr"], int(dut.o_cache_invalidate_block.value))
                    )
                await dut_if.step()
            assert dut_if.empty, f"kind {kind} at 0x{address:x} must free"
            if kind == CMO_CLEAN:
                assert pulses == [], f"clean pulses no L0 invalidation: {pulses}"
            else:
                assert pulses == [(address, 1)], (
                    f"kind {kind} pulses one block invalidation at rs1: {pulses}"
                )
            tag = (tag + 1) & MASK_TAG


@cocotb.test()
async def test_cbo_mgmt_orders_after_older_writes(dut: Any) -> None:
    """A CMO frees only after older writes complete and no L1D store is pending.

    A younger store writes only after the CMO frees.
    """
    dut_if, model = await setup(dut)

    block = 0x8000_0200
    await alloc_addr_data(
        dut_if, model, rob_tag=1, address=block + 8, data=0x11, size=MEM_SIZE_DOUBLE
    )
    await alloc_cmo(dut_if, rob_tag=2, address=block + 0x21, kind=CMO_FLUSH)
    await alloc_addr_data(
        dut_if, model, rob_tag=3, address=block + 0x10, data=0x33, size=MEM_SIZE_DOUBLE
    )
    events: list[tuple[int, str]] = []
    pending: list[int] = []
    prev_count = dut_if.count
    for cycle in range(120):
        if cycle < 3:
            dut_if.drive_commit(cycle + 1)
        else:
            dut_if.clear_commit()
        await Timer(1, unit="ns")
        # The L1D holds the older store's record for a while after its done.
        dut.i_coherent_store_pending.value = 1 if 8 <= cycle < 20 else 0
        if pending and pending[0] <= cycle:
            pending.pop(0)
            dut_if.drive_mem_write_done()
        else:
            dut_if.clear_mem_write_done()
        write_req = dut_if.read_mem_write()
        if write_req.en:
            events.append((cycle, f"write 0x{write_req.addr:x}"))
            pending.append(cycle + 6)
        await dut_if.step()
        count = dut_if.count
        if count != prev_count:
            events.append((cycle, f"count {count}"))
            prev_count = count
        if dut_if.empty and not pending:
            break
    dut_if.clear_mem_write_done()
    dut.i_coherent_store_pending.value = 0
    await dut_if.step()

    names = [e[1] for e in events]
    assert names == [
        f"write 0x{block + 8:x}",
        "count 2",
        "count 1",
        f"write 0x{block + 0x10:x}",
        "count 0",
    ], f"Unexpected order {events}"
    cmo_free = next(c for c, n in events if n == "count 1")
    assert cmo_free >= 20, f"The CMO waits for the pending L1D store record: {events}"


@cocotb.test()
async def test_cbo_mgmt_reused_rob_tag_keeps_store_data(dut: Any) -> None:
    """A store whose ROB tag a committed, undrained CMO still holds keeps its data.

    A Zicbom entry is never data-valid and frees only when it drains, so it can
    outlive its ROB tag. A younger store that reuses the tag writes its own
    payload, in a slot below the CMO's across the ring wrap, and forwards and
    drains that payload.
    """
    dut_if, model = await setup(dut)

    # Advance the empty SQ's physical head/tail to slot 7: the CMO takes slot 7
    # and the store slot 0, whose last payload was the first store's.
    for tag in range(7):
        await alloc_addr_data(
            dut_if, model, rob_tag=tag, address=0x8000 + 8 * tag, data=0x1000 + tag
        )
        await commit_and_write(dut_if, model, rob_tag=tag)
    assert dut_if.empty, "SQ should be empty before the wrapped allocation"

    reused = 9
    store_addr = 0x0003_FF28
    store_data = 0xBF58_476D_1CE4_E5B9
    # The L1D holds a store record, so the committed CMO cannot drain.
    dut.i_coherent_store_pending.value = 1
    await alloc_cmo(
        dut_if, rob_tag=reused, address=0x8000_0040, kind=CMO_FLUSH, junk_data=0
    )
    dut_if.drive_commit(reused)
    await dut_if.step()
    dut_if.clear_commit()
    for _ in range(4):
        await dut_if.step()
    assert dut_if.count == 1, "The committed CMO waits for the L1D store record"

    # The ROB has wrapped: a new store takes the CMO's tag.
    dut_if.drive_rob_head_tag(reused)
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=reused,
        address=store_addr,
        data=store_data,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_sq_check(
        addr=store_addr, rob_tag=(reused + 1) & MASK_TAG, size=MEM_SIZE_DOUBLE
    )
    await dut_if.step()
    fwd = dut_if.read_sq_forward()
    dut_if.clear_sq_check()
    assert fwd.match and fwd.can_forward, "The store forwards to a younger load"
    assert fwd.data == store_data, f"Forwarded 0x{fwd.data:x}, want 0x{store_data:x}"

    dut_if.drive_commit(reused)
    await dut_if.step()
    dut_if.clear_commit()
    dut.i_coherent_store_pending.value = 0
    write_req = None
    done_next = False
    for _ in range(40):
        await Timer(1, unit="ns")
        if done_next:
            dut_if.drive_mem_write_done()
            done_next = False
        else:
            dut_if.clear_mem_write_done()
        req = dut_if.read_mem_write()
        if req.en:
            write_req = req
            done_next = True
        await dut_if.step()
        if write_req is not None and not done_next and dut_if.empty:
            break
    dut_if.clear_mem_write_done()
    assert write_req is not None, "The store must write after the CMO frees"
    assert write_req.addr == store_addr, f"Write to 0x{write_req.addr:x}"
    assert write_req.data == store_data, (
        f"The store wrote 0x{write_req.data:x}, want 0x{store_data:x}: its payload "
        "went to the CMO that holds the same ROB tag"
    )


@cocotb.test()
async def test_cbo_mgmt_forwarding_waits_in_block(dut: Any) -> None:
    """A younger load in a pending CMO's block matches without forwarding.

    Loads outside the block, and older loads, see no conflict.
    """
    dut_if, _model = await setup(dut)

    rs1 = 0x8000_0105
    block = rs1 & ~(CBO_BLOCK - 1)
    await alloc_cmo(dut_if, rob_tag=3, address=rs1, kind=CMO_CLEAN)
    dut_if.drive_rob_head_tag(0)

    for offset, size in (
        (0, MEM_SIZE_BYTE),
        (0x3C, MEM_SIZE_WORD),
        (0x38, MEM_SIZE_DOUBLE),
    ):
        dut_if.drive_sq_check(addr=block + offset, rob_tag=6, size=size)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        assert fwd.match, f"Load at +0x{offset:x} must wait for the CMO"
        assert not fwd.can_forward, "A CMO never forwards"
        dut_if.clear_sq_check()

    for addr in (block - 8, block + CBO_BLOCK):
        dut_if.drive_sq_check(addr=addr, rob_tag=6, size=MEM_SIZE_DOUBLE)
        await dut_if.step()
        assert not dut_if.read_sq_forward().match, (
            f"Load at 0x{addr:x} is outside the block"
        )
        dut_if.clear_sq_check()

    dut_if.drive_sq_check(addr=block, rob_tag=2, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    assert not dut_if.read_sq_forward().match, "An older load ignores the CMO"
    dut_if.clear_sq_check()


@cocotb.test()
async def test_cbo_mgmt_blocks_forwarding_from_newer_store(dut: Any) -> None:
    """A store between a CMO and a younger load of its block does not forward.

    The load follows the CMO, so it waits for it even where the newer store
    covers every byte the load reads. With no CMO, the same store forwards.
    """
    dut_if, model = await setup(dut)

    block = 0x8000_0300
    await alloc_cmo(dut_if, rob_tag=2, address=block + 0x11, kind=CMO_CLEAN)
    await alloc_addr_data(
        dut_if, model, rob_tag=3, address=block, data=0x2222, size=MEM_SIZE_DOUBLE
    )
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_check(addr=block, rob_tag=6, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    fwd = dut_if.read_sq_forward()
    assert fwd.match, "The load conflicts with the CMO and the store"
    assert not fwd.can_forward, "No store forwards past an older CMO of the block"
    dut_if.clear_sq_check()

    # Outside the CMO's block, a covering store still forwards.
    await alloc_addr_data(
        dut_if,
        model,
        rob_tag=4,
        address=block + CBO_BLOCK,
        data=0x4444,
        size=MEM_SIZE_DOUBLE,
    )
    dut_if.drive_sq_check(addr=block + CBO_BLOCK, rob_tag=6, size=MEM_SIZE_DOUBLE)
    await dut_if.step()
    fwd = dut_if.read_sq_forward()
    assert fwd.match and fwd.can_forward, "A store outside the block forwards"
    dut_if.clear_sq_check()


@cocotb.test()
async def test_cbo_mgmt_partial_flush_removes_uncommitted(dut: Any) -> None:
    """A partial flush removes an uncommitted CMO and keeps a committed one."""
    dut_if, _model = await setup(dut)

    await alloc_cmo(dut_if, rob_tag=1, address=0x8000_0000, kind=CMO_INVAL)
    await alloc_cmo(dut_if, rob_tag=4, address=0x8000_0040, kind=CMO_FLUSH)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.clear_commit()
    dut_if.drive_partial_flush(flush_tag=2)
    await dut_if.step()
    dut_if.clear_partial_flush()
    for _ in range(8):
        await dut_if.step()
        assert not dut_if.read_mem_write().en
    assert dut_if.empty, "The committed CMO frees and the flushed one is gone"


def _pack_vmt_entry0(
    dut: Any,
    *,
    live: bool,
    retired: bool,
    rob_tag: int,
    range_known: bool,
    seg0: tuple[int, int, int, int] = (0, 0, 0, 0),
    seg1: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> int:
    """Pack entry 0 of i_vmt using the DUT's configured tag and PPN widths."""
    tagw = len(dut.i_rob_head_tag)
    seg_w = (len(dut.i_vmt) // 4 - 3 - tagw) // 2
    ppn_w = seg_w - 15

    def pack_seg(s: tuple[int, int, int, int]) -> int:
        v, ppn, lo, hi = s
        return (
            ((v & 1) << (ppn_w + 14))
            | ((ppn & ((1 << ppn_w) - 1)) << 14)
            | ((lo & 0x7F) << 7)
            | (hi & 0x7F)
        )

    s0 = pack_seg(seg0)
    s1 = pack_seg(seg1)
    top = (
        ((1 if live else 0) << (tagw + 2))
        | ((1 if retired else 0) << (tagw + 1))
        | ((rob_tag & ((1 << tagw) - 1)) << 1)
        | (1 if range_known else 0)
    )
    return (top << (2 * seg_w)) | (s1 << seg_w) | s0


@cocotb.test()
async def test_cbo_mgmt_orders_pbmt_aliases(dut: Any) -> None:
    """A CMO orders both DDR views against younger loads and older vector sectors."""
    dut_if, _model = await setup(dut)
    real = 0x8000_0040
    alias = 0xC000_0040  # Translated alias in the registered 1 GiB DDR map.
    dut.i_vmt.value = _pack_vmt_entry0(
        dut,
        live=True,
        retired=True,
        rob_tag=0,
        range_known=True,
        seg0=(1, real >> 12, 3, 3),
    )
    await alloc_cmo(dut_if, rob_tag=1, address=alias + 4, kind=CMO_FLUSH, is_mmio=True)
    await alloc_cmo(dut_if, rob_tag=2, address=real + CBO_BLOCK, kind=CMO_INVAL)
    dut_if.drive_rob_head_tag(0)
    for addr in (real + 56, alias + 1, real + CBO_BLOCK + 32, alias + CBO_BLOCK + 7):
        dut_if.drive_sq_check(addr=addr, rob_tag=5, size=MEM_SIZE_BYTE)
        await dut_if.step()
        forward = dut_if.read_sq_forward()
        assert forward.match and not forward.can_forward, (
            f"CMO must order load at {addr:#x}"
        )
    dut_if.drive_sq_check(addr=alias + 2 * CBO_BLOCK, rob_tag=5, size=MEM_SIZE_BYTE)
    await dut_if.step()
    assert not dut_if.read_sq_forward().match
    dut_if.clear_sq_check()

    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.clear_commit()
    for _ in range(10):
        await dut_if.step()
        assert dut_if.count == 2, (
            "CMO passed an older vector range at the real DDR address"
        )
    dut.i_vmt.value = 0
    for _ in range(10):
        await dut_if.step()
    assert dut_if.count == 1, "Clearing the vector range must release the committed CMO"


@cocotb.test()
async def test_cbo_mgmt_waits_for_vec_hold_block(dut: Any) -> None:
    """A Zicbom entry waits when its 64 B block overlaps a held vector sector.

    VMT entry 0 is retired and covers only the upper 32 B sector (sector 3:
    0x8000_0060..0x8000_007F) of block 0x8000_0040..0x8000_007F, while a
    younger cbo.flush addresses 0x8000_0044 in the lower 32 B sector (sector 2)
    of that same 64 B block. Block-wide overlap keeps vec_hold_q asserted and
    prevents cmo_drain_fire until the VMT entry frees; a second cbo.inval in a
    non-overlapping block drains immediately once at the cursor.
    """
    dut_if, _model = await setup(dut)

    ppn = 0x80000
    # Hold only upper 32 B sector 3 (0x8000_0060..0x8000_007F) of block 0x8000_0040.
    dut.i_vmt.value = _pack_vmt_entry0(
        dut,
        live=True,
        retired=True,
        rob_tag=0,
        range_known=True,
        seg0=(1, ppn, 3, 3),
    )
    await dut_if.step()

    # Allocate cbo.flush in lower 32 B sector 2 of the SAME 64 B block (0x8000_0044),
    # followed by cbo.inval in a non-overlapping block (0x8000_0100).
    await alloc_cmo(dut_if, rob_tag=1, address=0x8000_0044, kind=CMO_FLUSH)
    await alloc_cmo(dut_if, rob_tag=2, address=0x8000_0100, kind=CMO_INVAL)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_commit(1)
    await dut_if.step()
    dut_if.drive_rob_head_tag(2)
    dut_if.drive_commit(2)
    await dut_if.step()
    dut_if.clear_commit()

    # While VMT entry 0 holds sector 3, the committed cbo.flush at 0x8000_0044
    # must NOT fire or pulse L0 invalidation or free.
    for _ in range(8):
        await dut_if.step()
        assert not dut_if.read_mem_write().en
        assert int(dut.o_cache_invalidate_valid.value) == 0
        assert int(dut.o_count.value) == 2, (
            "CMO drained while its 64 B block was vector-held"
        )

    # Free VMT entry 0: both CMOs now drain in order, each pulsing block invalidation.
    dut.i_vmt.value = 0
    inval_addrs: list[int] = []
    for _ in range(10):
        await dut_if.step()
        assert not dut_if.read_mem_write().en
        if int(dut.o_cache_invalidate_valid.value):
            assert int(dut.o_cache_invalidate_block.value) == 1
            inval_addrs.append(int(dut.o_cache_invalidate_addr.value))
    assert dut_if.empty, "Both CMOs must free once the held vector range releases"
    assert inval_addrs == [0x8000_0044, 0x8000_0100]

    # Also check an older unretired VMT entry with range_known=False holds a younger CMO.
    dut.i_vmt.value = _pack_vmt_entry0(
        dut,
        live=True,
        retired=False,
        rob_tag=3,
        range_known=False,
    )
    dut_if.drive_rob_head_tag(3)
    await dut_if.step()
    await alloc_cmo(dut_if, rob_tag=4, address=0x8000_0200, kind=CMO_CLEAN)
    dut_if.drive_rob_head_tag(4)
    dut_if.drive_commit(4)
    await dut_if.step()
    dut_if.clear_commit()
    for _ in range(6):
        await dut_if.step()
        assert int(dut.o_cache_invalidate_valid.value) == 0
        assert int(dut.o_count.value) == 1
    dut.i_vmt.value = 0
    for _ in range(6):
        await dut_if.step()
        if dut_if.empty:
            break
    assert dut_if.empty, "CMO must drain once the unknown-range older VMT entry clears"


@cocotb.test()
async def test_nc_io_vector_alias_hold(dut: Any) -> None:
    """A committed NC/IO store waits for the older cached owner despite a different PPN."""
    dut_if, model = await setup(dut)
    for address, mmio, younger in (
        (0xC000_0040, True, False),
        (0x4000_0040, True, False),
        (0xC000_0040, True, True),
        (0x8000_1040, False, False),
    ):
        await dut_if.reset_dut()
        model = SQModel()
        dut.i_vmt.value = _pack_vmt_entry0(
            dut,
            live=True,
            retired=not younger,
            rob_tag=6 if younger else 0,
            range_known=True,
            seg0=(1, 0x80000, 2, 2),
        )
        dut_if.drive_rob_head_tag(5)
        await alloc_addr_data(
            dut_if, model, rob_tag=5, address=address, data=0x1234, is_mmio=mmio
        )
        dut_if.drive_commit(5)
        await dut_if.step()
        dut_if.clear_commit()
        if mmio and not younger:
            for cycle in range(16):
                assert not dut_if.read_mem_write().en, (
                    f"NC/IO {address:#x} passed older vector during maturation cycle {cycle}"
                )
                await dut_if.step()
            dut.i_vmt.value = 0
        request = await wait_for_mem_write(dut_if, max_cycles=32)
        assert request.en and request.addr == address, (
            "Only older vector owners hold the alias; a disjoint cached access must still drain"
        )
    dut.i_vmt.value = 0


# ============================================================================
# RVY: a carrier moves every bit of a value, not only the low 64
# ============================================================================
WIDE_VALUE = (
    (0x1_5A5A_A5A5_0F0F_F0F0_3C3C_C3C3 << 64) | 0x0123_4567_89AB_CDEF
) & MASK_VAL

if RVY:

    @cocotb.test()
    async def test_wide_store_data_to_forward(dut: Any) -> None:
        """A doubleword store at offset 0 forwards every bit of its data."""
        dut_if, model = await setup(dut)
        store_addr = 0x2000
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=3,
            address=store_addr,
            data=WIDE_VALUE,
            size=MEM_SIZE_DOUBLE,
        )
        dut_if.drive_rob_head_tag(0)
        dut_if.drive_sq_check(addr=store_addr, rob_tag=5, size=MEM_SIZE_DOUBLE)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        assert fwd.match and fwd.can_forward
        assert fwd.data == WIDE_VALUE, f"got {fwd.data:#x}"
        dut_if.clear_sq_check()

    # A capability as the store queue holds it: {tag, high dword, low dword}.
    @cocotb.test()
    async def test_wide_forward_byte_lanes(dut: Any) -> None:
        """A word at offset four shifts within the low dword only."""
        dut_if, model = await setup(dut)
        addr = 0x2104
        await alloc_addr_data(
            dut_if, model, rob_tag=3, address=addr, data=WIDE_VALUE, size=MEM_SIZE_WORD
        )
        dut_if.drive_rob_head_tag(0)
        dut_if.drive_sq_check(addr=addr, rob_tag=5, size=MEM_SIZE_WORD)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        assert fwd.match and fwd.can_forward
        assert fwd.data & MASK_XLEN == (WIDE_VALUE & 0xFFFF_FFFF) << 32
        assert fwd.data >> 64 == WIDE_VALUE >> 64
        dut_if.clear_sq_check()

    CAP_LOW = 0x0000_0000_8010_0040
    CAP_HIGH = 0xF01F_E800_1234_5678
    CAP_GRANULE = (1 << 128) | (CAP_HIGH << 64) | CAP_LOW

    async def alloc_capability_store(
        dut_if: SQInterface, model: SQModel, rob_tag: int, address: int, data: int
    ) -> None:
        """Allocate a capability store, then supply its address and granule."""
        dut_if.dut.i_alloc_cap.value = 1
        dut_if.drive_alloc(rob_tag, size=MEM_SIZE_DOUBLE)
        model.alloc(rob_tag, False, MEM_SIZE_DOUBLE)
        await dut_if.step()
        dut_if.clear_alloc()
        dut_if.dut.i_alloc_cap.value = 0
        dut_if.drive_addr_update(rob_tag, address)
        model.addr_update(rob_tag, address, False)
        dut_if.drive_data_update(rob_tag, data)
        model.data_update(rob_tag, data)
        await dut_if.step()
        dut_if.clear_addr_update()
        dut_if.clear_data_update()

    async def probe(
        dut_if: SQInterface, addr: int, rob_tag: int, size: int, cap: bool
    ) -> Any:
        """Return the forwarding result of one load probe."""
        dut_if.dut.i_sq_check_cap.value = int(cap)
        dut_if.drive_sq_check(addr=addr, rob_tag=rob_tag, size=size)
        await dut_if.step()
        fwd = dut_if.read_sq_forward()
        dut_if.clear_sq_check()
        dut_if.dut.i_sq_check_cap.value = 0
        return fwd

    @cocotb.test()
    async def test_capability_store_blocks_every_exclusion_key(dut: Any) -> None:
        """A capability store writes two dwords, so it never names one key."""
        dut_if, model = await setup(dut)
        dut_if.drive_rob_head_tag(0)
        await alloc_capability_store(dut_if, model, 3, 0x2100, CAP_GRANULE)
        await alloc_addr_data(
            dut_if, model, rob_tag=4, address=0x2118, data=1, size=MEM_SIZE_DOUBLE
        )
        live = int(dut.o_exclude_live.value)
        single = int(dut.o_exclude_single.value)
        assert live.bit_count() == 2
        scalar = live & ~(live & -live)  # allocated second, one slot up
        assert single & live == scalar, f"live {live:#x} single {single:#x}"

    @cocotb.test()
    async def test_capability_store_forwarding_rule(dut: Any) -> None:
        """A capability load forwards only from a capability store of its granule."""
        dut_if, model = await setup(dut)
        dut_if.drive_rob_head_tag(0)
        granule = 0x2100
        await alloc_capability_store(dut_if, model, 3, granule, CAP_GRANULE)
        # A capability load of the granule takes the granule and its tag.
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and fwd.can_forward
        assert fwd.data & ((1 << 129) - 1) == CAP_GRANULE, f"got {fwd.data:#x}"
        # A scalar load of either dword conflicts and does not forward.
        scalar_loads = ((0, MEM_SIZE_DOUBLE), (8, MEM_SIZE_DOUBLE), (12, 2), (15, 0))
        for offset, size in scalar_loads:
            fwd = await probe(dut_if, granule + offset, 9, size, cap=False)
            assert fwd.match and not fwd.can_forward, f"offset {offset}"
        # The neighbouring granules do not conflict.
        for offset in (-8, 16):
            fwd = await probe(dut_if, granule + offset, 9, MEM_SIZE_DOUBLE, cap=False)
            assert not fwd.match, f"offset {offset}"
        fwd = await probe(dut_if, granule + 16, 9, MEM_SIZE_DOUBLE, cap=True)
        assert not fwd.match
        # Every high bit, including the PBMT alias bit, distinguishes
        # granules. The alias exception is for cache management only.
        for bit in range(4, 64):
            other = granule ^ (1 << bit)
            fwd = await probe(dut_if, other, 9, MEM_SIZE_DOUBLE, cap=True)
            assert not fwd.match, f"address bit {bit} was ignored"
        # A newer scalar byte store into the high dword blocks the forward:
        # the capability load waits for memory, where the tag is cleared.
        await alloc_addr_data(
            dut_if, model, rob_tag=4, address=granule + 15, data=0xAB, size=0
        )
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and not fwd.can_forward
        # A scalar load of that byte still forwards from the scalar store.
        fwd = await probe(dut_if, granule + 15, 9, 0, cap=False)
        assert fwd.match and fwd.can_forward
        # A capability load older than both stores sees neither.
        fwd = await probe(dut_if, granule, 2, MEM_SIZE_DOUBLE, cap=True)
        assert not fwd.match

    @cocotb.test()
    async def test_capability_load_never_forwards_from_scalar_store(dut: Any) -> None:
        """A scalar store into the granule gives a capability load nothing."""
        dut_if, model = await setup(dut)
        dut_if.drive_rob_head_tag(0)
        granule = 0x2200
        for rob_tag, offset in ((3, 0), (4, 8)):
            await alloc_addr_data(
                dut_if,
                model,
                rob_tag=rob_tag,
                address=granule + offset,
                data=WIDE_VALUE,
                size=MEM_SIZE_DOUBLE,
            )
            fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
            assert fwd.match and not fwd.can_forward, f"store at +{offset}"

    async def commit_and_observe(
        dut_if: SQInterface, model: SQModel, rob_tag: int
    ) -> tuple[MemWriteReq, int, int, int, int]:
        """Commit a store; return its write with the capability outputs beside it."""
        dut_if.drive_commit(rob_tag)
        model.commit(rob_tag)
        await dut_if.step()
        dut_if.clear_commit()
        write_req = await wait_for_mem_write(dut_if)
        assert write_req.en, "Expected memory write after commit"
        seen = (
            write_req,
            int(dut_if.dut.o_mem_write_cap.value),
            int(dut_if.dut.o_mem_write_hi.value),
            int(dut_if.dut.o_mem_write_ctag.value),
            int(dut_if.dut.o_cache_invalidate_block.value),
        )
        model.mem_write_initiate()
        await dut_if.step()
        dut_if.drive_mem_write_done()
        model.mem_write_done()
        model.advance_head()
        await dut_if.step()
        dut_if.clear_mem_write_done()
        await dut_if.step()
        return seen

    @cocotb.test()
    async def test_capability_store_drain(dut: Any) -> None:
        """A capability store drains its granule and tag; a scalar store has none."""
        dut_if, model = await setup(dut)
        granule = 0x2040
        # Tagged: the low dword on the data bus, the high dword and tag beside
        # it, and an invalidation that covers both dwords.
        await alloc_capability_store(dut_if, model, 5, granule, CAP_GRANULE)
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 5)
        assert write_req.addr == granule and write_req.byte_en == 0xFF
        assert write_req.data == CAP_LOW
        assert (cap, high, tag, block) == (1, CAP_HIGH, 1, 1)
        # Untagged: the same granule with tag 0.
        untagged = CAP_GRANULE & ((1 << 128) - 1)
        await alloc_capability_store(dut_if, model, 6, granule, untagged)
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 6)
        assert write_req.data == CAP_LOW
        assert (cap, high, tag, block) == (1, CAP_HIGH, 0, 1)
        # A scalar doubleword store of a value with bits above 64 writes its
        # low 64 bits and carries no capability mark, high dword or tag.
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=7,
            address=granule,
            data=WIDE_VALUE,
            size=MEM_SIZE_DOUBLE,
        )
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 7)
        assert write_req.data == WIDE_VALUE & MASK_XLEN
        assert (cap, high, tag, block) == (0, 0, 0, 0)

    @cocotb.test()
    async def test_partial_flush_cap_slot_reuse_clears_upper_half(dut: Any) -> None:
        """Reusing a flushed capability store slot never leaks its upper half or tag."""
        dut_if, model = await setup(dut)
        dut_if.drive_rob_head_tag(2)
        granule = 0x2080
        # Keep an older survivor at tag 2 so each flush is partial.
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=2,
            address=0x1000,
            data=0x1111,
            size=MEM_SIZE_DOUBLE,
        )
        # Allocate and populate a tagged capability store with a nonzero upper half.
        await alloc_capability_store(dut_if, model, 3, granule, CAP_GRANULE)
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and fwd.can_forward
        assert fwd.data & ((1 << 129) - 1) == CAP_GRANULE

        # Flush tag 3 and reuse its slot for a scalar doubleword store.
        dut_if.drive_partial_flush(2)
        model.partial_flush(2, 2)
        await dut_if.step()
        dut_if.clear_partial_flush()
        model.recover_tail()
        await dut_if.step()
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=3,
            address=granule,
            data=WIDE_VALUE,
            size=MEM_SIZE_DOUBLE,
        )
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=False)
        assert fwd.match and fwd.can_forward
        assert fwd.data & MASK_XLEN == WIDE_VALUE & MASK_XLEN
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and not fwd.can_forward

        # Commit survivor and reused scalar slot; no upper half or tag may drain.
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 2)
        assert write_req.addr == 0x1000 and (cap, high, tag, block) == (0, 0, 0, 0)
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 3)
        assert write_req.addr == granule and write_req.data == WIDE_VALUE & MASK_XLEN
        assert (cap, high, tag, block) == (0, 0, 0, 0)

        # Repeat with a capability store whose upper half and tag are both zero.
        dut_if.drive_rob_head_tag(4)
        await alloc_addr_data(
            dut_if,
            model,
            rob_tag=4,
            address=0x1040,
            data=0x2222,
            size=MEM_SIZE_DOUBLE,
        )
        await alloc_capability_store(dut_if, model, 5, granule, CAP_GRANULE)
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and fwd.can_forward
        assert fwd.data & ((1 << 129) - 1) == CAP_GRANULE

        dut_if.drive_partial_flush(4)
        model.partial_flush(4, 4)
        await dut_if.step()
        dut_if.clear_partial_flush()
        model.recover_tail()
        await dut_if.step()
        low_only = 0x0000_0000_8020_0080
        await alloc_capability_store(dut_if, model, 5, granule, low_only)
        fwd = await probe(dut_if, granule, 9, MEM_SIZE_DOUBLE, cap=True)
        assert fwd.match and fwd.can_forward
        assert fwd.data & ((1 << 129) - 1) == low_only

        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 4)
        assert write_req.addr == 0x1040 and (cap, high, tag, block) == (0, 0, 0, 0)
        write_req, cap, high, tag, block = await commit_and_observe(dut_if, model, 5)
        assert write_req.addr == granule and write_req.data == low_only
        assert (cap, high, tag, block) == (1, 0, 0, 1)
