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

"""Load queue unit tests.

Registered dispatch-full flags may lag a completion or flush by one cycle,
but must never overstate free capacity. SWAP, ADD, XOR, AND, and OR AMOs spend
one cycle in AMO_COMPUTE; MIN and MAX skip it.

Memory responses are aligned 64-bit beats; addr[2:0] selects the lane
(hw/rtl/README.md, "Data-tier bus contract"). Word fixtures put distinct
data in the neighboring lane.
"""

import os
import random
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.triggers import Timer
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.byte_coverage import Cases
from config import MASK32, MASK64, MASK_XLEN, RVY
from models import rvy_cap_model as cap

from ..capacity import capacity_offers, check_capacity
from .lq_interface import CACHED_BASE, LQInterface, pack_lq_addr_update
from .lq_model import (
    LQModel,
    CACHED_SLOTS,
    cached as cached_address,
    FAST,
    FuComplete,
    SQForwardResult,
    MEM_SIZE_BYTE,
    MEM_SIZE_HALF,
    MEM_SIZE_WORD,
    MEM_SIZE_DOUBLE,
    sign_extend_to_xlen,
)

CLOCK_PERIOD_NS = 10
LQ_DEPTH = 8


def wbeat(word: int) -> int:
    """Replicate a write word across both lanes of the 64-bit beat ({2{word}})."""
    word &= MASK32
    return (word << 32) | word


# Set by the load_queue_sq_forward target, which builds the LQ with
# ENABLE_SQ_FORWARD_FAST_PATH=1 as the core does.
SQ_FORWARD_FAST_PATH = os.environ.get("FROST_TEST_SQ_FORWARD_FAST_PATH", "0") == "1"

# Set by load_queue_probe_launch and load_queue_probe_inval, which build the LQ with
# PROBE_LAUNCH=1: an ordinary cached load reads memory in its probe cycle,
# one cycle before the verdict.
PROBE_LAUNCH = os.environ.get("FROST_TEST_PROBE_LAUNCH", "0") == "1"


async def step_past_probe_verdict(dut_if: LQInterface, address: int) -> None:
    """Step over the verdict cycle of a read launched during its probe.

    A response in that cycle is drained and the load launches again, so a
    bench that answers a launch on the next cycle waits one more cycle for a
    cached load, as the L1D's pipeline does. Without PROBE_LAUNCH, or below
    CACHED_BASE, it does nothing.
    """
    if PROBE_LAUNCH and address >= CACHED_BASE:
        await dut_if.step()


async def setup(dut: Any) -> tuple[LQInterface, LQModel]:
    """Start clock, reset DUT, and return interface and model."""
    start_clock_low(dut, CLOCK_PERIOD_NS, i_rst_n=0)
    dut_if = LQInterface(dut)
    model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
    await dut_if.reset_dut()
    return dut_if, model


async def alloc_and_addr(
    dut_if: LQInterface,
    model: LQModel,
    rob_tag: int,
    address: int,
    is_fp: bool = False,
    size: int = MEM_SIZE_WORD,
    sign_ext: bool = False,
    is_mmio: bool = False,
) -> None:
    """Allocate an entry, step, then update its address and step."""
    dut_if.drive_alloc(rob_tag, is_fp=is_fp, size=size, sign_ext=sign_ext)
    assert model.alloc(rob_tag, is_fp, size, sign_ext)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag, address, is_mmio=is_mmio)
    model.addr_update(rob_tag, address, is_mmio)
    await dut_if.step()
    dut_if.clear_addr_update()


async def wait_for_fu_complete(dut_if: LQInterface, max_cycles: int = 4) -> FuComplete:
    """Poll the FU completion output for up to `max_cycles` cycles.

    Returns the first valid result, or the last sample on timeout.
    """
    await Timer(1, unit="ns")
    result = dut_if.read_fu_complete()
    for _ in range(max_cycles):
        if result.valid:
            return result
        await dut_if.step()
        result = dut_if.read_fu_complete()
    return result


async def wait_for_sq_check(
    dut_if: LQInterface, max_cycles: int = 4
) -> dict[str, int | bool]:
    """Poll the SQ-check outputs for up to `max_cycles` cycles.

    Returns the first valid check, or the last sample on timeout.
    """
    await Timer(1, unit="ns")
    sq_check = dut_if.read_sq_check()
    for _ in range(max_cycles):
        if sq_check["valid"]:
            return sq_check
        await dut_if.step()
        sq_check = dut_if.read_sq_check()
    return sq_check


async def wait_for_mem_request(
    dut_if: LQInterface, max_cycles: int = 4, *, quiet_cdb: bool = False
) -> dict[str, int | bool]:
    """Poll the memory read request for up to `max_cycles` cycles.

    Return the first enabled request or the last sample on timeout. For a
    single planned miss, reject any completion before it can receive data.
    """
    await Timer(1, unit="ns")
    for cycle in range(max_cycles + 1):
        if quiet_cdb:
            assert not dut_if.read_fu_complete().valid, "completion before request"
        mem_req = dut_if.read_mem_request()
        if mem_req["en"] or cycle == max_cycles:
            return mem_req
        await dut_if.step()
    raise ValueError("negative request timeout")


async def accept_fu_complete(dut_if: LQInterface) -> None:
    """Accept and clear the currently-presented staged completion."""
    await dut_if.accept_fu_complete()


async def advance_normal_amo_compute(dut_if: LQInterface) -> None:
    """Check that a normal AMO has not started its write, then step past AMO_COMPUTE."""
    await Timer(1, unit="ns")
    assert not dut_if.read_amo_mem_write()["en"], "Normal AMO skipped its compute cycle"
    # Invert the response bus: the result must come from the captured operands.
    dut_if.dut.i_mem_read_data.value = MASK64 ^ int(dut_if.dut.i_mem_read_data.value)
    await dut_if.step()


async def complete_prepared_amo(
    dut_if: LQInterface,
    *,
    rob_tag: int,
    address: int,
    old_value: int,
    expected_write: int,
    description: str,
    size: int = MEM_SIZE_WORD,
    stall_cycles: int = 0,
    expect_equal_relation: bool = False,
    is_minmax: bool = False,
    response_beat: int | None = None,
    model: LQModel | None = None,
) -> None:
    """Run an allocated, addressed AMO at the ROB head through to its CDB result.

    Checks the write latency (one AMO_COMPUTE cycle unless MIN/MAX), the write
    address and beat, that the write holds for `stall_cycles` cycles without
    write-done, and the old value on the CDB.
    """
    is_dword = size == MEM_SIZE_DOUBLE
    dut_if.drive_rob_head_tag(rob_tag)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], f"{description}: AMO read did not issue"
    assert mem_req["addr"] == address, (
        f"{description}: expected read address 0x{address:08x}, got 0x{mem_req['addr']:08x}"
    )
    assert mem_req["size"] == size
    if cached_address(address):
        assert mem_req["id"] == 0
    assert int(dut_if.dut.o_coherent_read_tag.value) == rob_tag
    assert int(dut_if.dut.o_coherent_read_kind.value) == 2
    if model is not None:
        check_read(dut_if, model, mem_req, head=rob_tag)
    await dut_if.step()
    if response_beat is None:
        response_beat = old_value if is_dword else word_image(address, old_value)
    dut_if.drive_mem_response(response_beat, cached=cached_address(address))
    if model is not None:
        model.mem_response(response_beat)
        assert model.candidate(rob_tag) is None
    await dut_if.step()
    dut_if.clear_mem_response()
    if not is_minmax:
        await advance_normal_amo_compute(dut_if)
        if model is not None:
            model.amo_compute_complete()

    await Timer(1, unit="ns")
    amo_write = dut_if.read_amo_mem_write()
    assert amo_write["en"], f"{description}: AMO write did not become active"
    assert amo_write["addr"] == address, (
        f"{description}: expected write address 0x{address:08x}, got 0x{amo_write['addr']:08x}"
    )
    assert amo_write["is_dword"] == is_dword, (
        f"{description}: expected is_dword={is_dword}, got {amo_write['is_dword']}"
    )
    # A .W write replicates the word across the beat ({2{result}}) and the
    # router's word strobes select the addressed half. A .D write fills the beat.
    expected_beat = (
        expected_write & MASK64
        if is_dword
        else ((expected_write & MASK32) << 32) | (expected_write & MASK32)
    )
    assert amo_write["data"] == expected_beat, (
        f"{description}: expected write beat 0x{expected_beat:016x}, "
        f"got 0x{amo_write['data']:016x}"
    )
    if expect_equal_relation:
        relation = int(dut_if.dut.amo_minmax_selected_relation.value)
        assert relation == 0b10, (
            f"{description}: expected captured EQ relation 10, got {relation:02b}"
        )
        assert not bool(dut_if.dut.amo_minmax_select_old_active.value), (
            f"{description}: strict MIN/MAX equality must select rs2"
        )

    # Hold the write request until write-done. Its data uses captured operands
    # and the captured MIN/MAX relation, not live entry state.
    for stall_cycle in range(stall_cycles):
        if model is not None:
            assert model.candidate(rob_tag) is None
            assert (
                not dut_if.read_mem_request()["en"]
                and not dut_if.read_fu_complete().valid
            )
        await dut_if.step()
        stalled_write = dut_if.read_amo_mem_write()
        assert stalled_write == amo_write, (
            f"{description}: write changed on stalled active cycle {stall_cycle}: "
            f"expected {amo_write}, got {stalled_write}"
        )

    dut_if.drive_amo_mem_write_done(True)
    if model is not None:
        model.amo_write_done()
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)

    result = await wait_for_fu_complete(dut_if, max_cycles=8)
    assert result.valid, f"{description}: old value did not reach the CDB"
    assert result.tag == rob_tag, (
        f"{description}: expected CDB tag {rob_tag}, got {result.tag}"
    )
    expected_old_value = (
        old_value & MASK_XLEN if is_dword else sign_extend_to_xlen(old_value, 32)
    )
    assert result.value == expected_old_value, (
        f"{description}: expected CDB old value 0x{expected_old_value:x}, "
        f"got 0x{result.value:016x}"
    )
    assert result == FuComplete(True, rob_tag, expected_old_value)
    if model is not None:
        assert result == model.get_fu_complete()
        model.free_cdb_entry()
    await accept_fu_complete(dut_if)


def word_image(address: int, word: int) -> int:
    """Place a word in its addressed lane and poison the other lane."""
    word &= MASK32
    other = MASK32 ^ word
    return (word << 32 | other) if address & 4 else (other << 32 | word)


def check_read(
    dut_if: LQInterface,
    model: LQModel,
    request: dict[str, int | bool],
    head: int = 0,
    *,
    parked: bool = False,
    drained: bool = True,
) -> int:
    """Match a launch against the allocation stream before admitting a reply."""
    entry = model.candidate(head, drained)
    assert entry is not None, ("unexpected read", request)
    assert request["en"] and (request["addr"], request["size"]) == (
        entry.address,
        entry.size,
    ), (entry, request)
    dut = dut_if.dut
    assert int(dut.o_coherent_read_tag.value) == entry.rob_tag, (entry, request)
    assert int(dut.o_coherent_read_kind.value) == (
        2 if entry.is_amo else int(entry.is_lr)
    )
    assert int(dut.o_mem_read_no_merge.value) == (entry.is_lr or entry.is_amo)
    prediction = model.issue_to_memory(
        True,
        SQForwardResult(),
        rob_head_tag=head,
        sq_committed_empty=drained,
        parked=parked,
    )
    assert prediction is not None, ("ineligible read", entry, model.reads)
    key = next(k for k, owner in model.reads.items() if owner.entry is entry)
    if key != FAST:
        assert request["id"] == key, (entry, request, key)
    return key


def drive_reply(
    dut_if: LQInterface,
    model: LQModel,
    key: int,
    beat: int,
    *,
    partial_flush: tuple[int, int] | None = None,
) -> None:
    """Return a full beat on the predicted tracker and consume its debt."""
    dut_if.drive_mem_response(beat, cached=key != FAST, slot=max(0, key))
    model.mem_response(beat, key=key, partial_flush=partial_flush)


async def checked_completion(dut_if: LQInterface, model: LQModel) -> FuComplete:
    """Compare the entire completion and release that generation exactly once."""
    expected = model.get_fu_complete()
    assert expected.valid
    for _ in range(5):
        await Timer(1, unit="ns")
        assert not dut_if.read_mem_request()["en"], (
            "extra read while waiting for result"
        )
        result = dut_if.read_fu_complete()
        if result.valid:
            assert result == expected, (expected, result)
            await accept_fu_complete(dut_if)
            model.free_cdb_entry()
            assert not dut_if.read_fu_complete().valid, (
                "duplicate completion",
                expected,
            )
            return result
        await dut_if.step()
    raise AssertionError(f"missing completion {expected}")


async def complete_load_no_forward(
    dut_if: LQInterface,
    model: LQModel,
    memory: dict[int, int],
    rob_head_tag: int = 0,
) -> FuComplete:
    """Check the planned miss and return the addressed aligned memory beat."""
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_rob_head_tag(rob_head_tag)
    request = await wait_for_mem_request(dut_if, quiet_cdb=True)
    key = check_read(dut_if, model, request, rob_head_tag)
    address = model.reads[key].entry.address
    beat = memory[address & ~7]
    await dut_if.step()
    assert not dut_if.read_fu_complete().valid, "completion on miss launch"
    await step_past_probe_verdict(dut_if, address)
    assert not dut_if.read_fu_complete().valid, "completion before reply"
    drive_reply(dut_if, model, key, beat)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    return await checked_completion(dut_if, model)


async def complete_warm_load(dut_if: LQInterface, model: LQModel) -> FuComplete:
    """Predict a hit from a previous fill before looking at either DUT output."""
    assert model.cache_hit_complete(
        True, SQForwardResult(), rob_head_tag=model.rob_head_tag
    )
    result = await checked_completion(dut_if, model)
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    return result


# ============================================================================
# Buffered store conflicts and fill suppression
# ============================================================================
@cocotb.test()
async def test_buffered_word_hazards(dut: Any) -> None:
    """Check either half of a doubleword, aliases and a cross-sector load."""
    dut_if, _ = await setup(dut)
    base = CACHED_BASE + 0x240
    # Only the final record overlaps. A disjoint record in the same sector
    # must not hide it. The last load starts in the preceding sector.
    for offset, size, word in (
        (3, MEM_SIZE_BYTE, 0),
        (6, MEM_SIZE_HALF, 1),
        (28, MEM_SIZE_WORD, 7),
        (16, MEM_SIZE_DOUBLE, 4),
        (16, MEM_SIZE_DOUBLE, 5),
        (2, MEM_SIZE_WORD, 1),
        (-2, MEM_SIZE_WORD, 0),
    ):
        await dut_if.reset_dut()
        model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
        dut.i_coherent_block_addr.value = base | (base << (7 * 64))
        dut.i_coherent_block_valid.value = 0x81
        dut.i_coherent_block_word_mask.value = (1 << 3) | (1 << (56 + word))
        dut_if.drive_rob_head_tag(1)
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        await alloc_and_addr(dut_if, model, 1, base + offset, size=size)
        for _ in range(8):
            await Timer(1, unit="ns")
            assert not dut_if.read_sq_check()["valid"]
            assert not dut_if.read_mem_request()["en"]
            assert not dut_if.read_fu_complete().valid
            await dut_if.step()
        if offset >= 0 and offset % (1 << size) == 0:
            dut.i_coherent_block_valid.value = 1
            req = await wait_for_mem_request(dut_if, max_cycles=12, quiet_cdb=True)
            assert req["en"] and req["addr"] == base + offset


@cocotb.test(skip=not RVY)
async def test_capability_load_waits_for_its_sector(dut: Any) -> None:
    """Hold a capability load for a buffered store to any word of its sector."""
    dut_if, _ = await setup(dut)
    base = CACHED_BASE + 0x240
    for word in range(8):
        await dut_if.reset_dut()
        dut.i_coherent_block_addr.value = base << (6 * 64)
        dut.i_coherent_block_valid.value = 1 << 6
        dut.i_coherent_block_word_mask.value = 1 << (6 * 8 + word)
        dut_if.drive_rob_head_tag(1)
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        dut.i_alloc_cap.value = 1
        dut_if.drive_alloc(1, size=MEM_SIZE_DOUBLE)
        await dut_if.step()
        dut_if.clear_alloc()
        dut.i_alloc_cap.value = 0
        dut_if.drive_addr_update(1, base)
        await dut_if.step()
        dut_if.clear_addr_update()
        for _ in range(8):
            await Timer(1, unit="ns")
            assert not dut_if.read_mem_request()["en"], word
            await dut_if.step()
        dut.i_coherent_block_valid.value = 0
        req = await wait_for_mem_request(dut_if, max_cycles=12, quiet_cdb=True)
        assert req["en"] and req["addr"] == base
        assert dut.o_mem_read_cap.value


@cocotb.test(skip=not RVY)
async def test_refused_load_waits_for_store_drain(dut: Any) -> None:
    """A sector conflict holds an access fault even when the SQ offers data."""
    port, _ = await setup(dut)
    addr = CACHED_BASE + 0x800
    for wide in (False, True):
        await port.reset_dut()
        port.drive_rob_head_tag(2)
        port.drive_sq_empty(False)
        port.drive_sq_all_older_known(True)
        port.drive_sq_forward(match=True, can_forward=True, data=0xABCD)
        port.drive_cache_invalidate(addr)
        dut.i_cache_store_strb.value = 0xFF
        dut.i_coherent_store_push_addr.value = addr
        dut.i_coherent_store_push.value = 1
        dut.i_alloc_cap.value = int(wide)
        port.drive_alloc(2, size=MEM_SIZE_DOUBLE)
        await port.step()
        port.clear_alloc()
        port.clear_cache_invalidate()
        dut.i_cache_store_strb.value = 0
        dut.i_coherent_store_push.value = 0
        dut.i_alloc_cap.value = 0
        dut.i_coherent_block_valid.value = 1
        dut.i_coherent_block_addr.value = addr
        dut.i_coherent_block_word_mask.value = 3
        # The wrapper parks an authority refusal as an access fault.
        dut.i_addr_update.value = pack_lq_addr_update(True, 2, addr, fault_kind=3)
        await port.step()
        port.clear_addr_update()
        for _ in range(6):
            await Timer(1, unit="ns")
            assert not port.read_mem_request()["en"]
            assert not port.read_fu_complete().valid
            await port.step()
        dut.i_coherent_block_valid.value = 0
        for _ in range(12):
            await Timer(1, unit="ns")
            assert not port.read_mem_request()["en"]
            result = port.read_fu_complete()
            if result.valid:
                break
            await port.step()
        else:
            raise TimeoutError(
                "The refused load did not report its fault after the drain"
            )
        assert result.exception and result.tag == 2
        assert result.value == addr and result.exc_cause == 5
        await accept_fu_complete(port)
        await port.step()
        assert port.empty and not port.read_fu_complete().valid


@cocotb.test(skip=not (RVY and SQ_FORWARD_FAST_PATH))
async def test_capability_simultaneous_results(dut: Any) -> None:
    """A memory bypass and queued forward each apply their own load authority."""
    port, _ = await setup(dut)
    addr = CACHED_BASE + 0x1000
    high = cap.ROOT_META
    # Without LM or LG, an unsealed result loses W, LM, LG and G. Losing
    # W also removes SL. Without C, only the tag is cleared.
    removed = sum(
        1 << (cap.AP_LO + bit) for bit in (cap.AP_W, cap.AP_LM, cap.AP_LG, cap.AP_SL)
    )
    reduced = high & ~(removed | (1 << cap.G_BIT))
    for memory_reduces in (True, False):
        await port.reset_dut()
        port.drive_rob_head_tag(1)
        port.drive_sq_all_older_known(True)
        port.drive_sq_empty(False)
        port.clear_result_accepted()
        slot = -1
        for tag in (1, 2):
            dut.i_alloc_cap.value = 1
            port.drive_alloc(tag, size=MEM_SIZE_DOUBLE)
            await port.step()
            port.clear_alloc()
            dut.i_alloc_cap.value = 0
            reduces = (tag == 1) == memory_reduces
            dut.i_addr_update_yauth.value = 0b1000 if reduces else 0
            port.drive_addr_update(tag, addr + tag * 64)
            await port.step()
            port.clear_addr_update()
            dut.i_addr_update_yauth.value = 0b1111
            if tag == 1:
                request = await wait_for_mem_request(
                    port, max_cycles=12, quiet_cdb=True
                )
                assert request["en"] and request["addr"] == addr + 64
                slot = int(request["id"])
                await port.step()
                await step_past_probe_verdict(port, addr + 64)
        mem_low = 0x1234
        fwd_low = 0xFEDC
        port.drive_sq_forward(True, True, (1 << 128) | (high << 64) | fwd_low)
        probe_slot = None
        for _ in range(10):
            await Timer(1, unit="ps")
            if int(dut.sq_do_forward.value):
                break
            probe = port.read_mem_request()
            if probe["en"]:
                assert (
                    PROBE_LAUNCH and probe_slot is None and probe["addr"] == addr + 128
                )
                probe_slot = int(probe["id"])
                assert probe_slot != slot
            await port.step()
        else:
            raise TimeoutError("second load did not take its forwarded capability")
        assert (probe_slot is not None) == PROBE_LAUNCH
        port.drive_mem_response(mem_low, cached=True, slot=slot)
        dut.i_mem_read_ctag.value = 1
        dut.i_mem_read_hi.value = high
        await Timer(1, unit="ps")
        assert int(dut.lq_data_we.value) == 3
        await port.step()
        port.clear_sq_forward()
        port.clear_mem_response()
        dut.i_mem_read_ctag.value = 0
        dut.i_mem_read_hi.value = 0
        if probe_slot is not None:
            # A cached read can start alongside the SQ probe. Forwarding
            # cancels that read. A late reply must leave both results intact.
            port.drive_mem_response(MASK64, cached=True, slot=probe_slot)
            dut.i_mem_read_hi.value = MASK64
            dut.i_mem_read_ctag.value = 1
            await Timer(1, unit="ps")
            assert not int(dut.lq_data_we.value)
            await port.step()
            port.clear_mem_response()
            dut.i_mem_read_hi.value = 0
            dut.i_mem_read_ctag.value = 0
        for tag, low in ((1, mem_low), (2, fwd_low)):
            reduces = (tag == 1) == memory_reduces
            expected = cap.pack(low, reduced if reduces else high, reduces)
            for _ in range(2):
                result = port.read_fu_complete()
                assert result.valid and not result.exception and result.tag == tag
                assert result.value == expected, (tag, hex(result.value), hex(expected))
                await port.step()
            await port.accept_fu_complete()
        assert not port.read_fu_complete().valid


async def check_disjoint_reply(
    dut: Any,
    *,
    simultaneous: bool,
    drive_inval: bool = True,
    push_offset: int = 0,
) -> None:
    """Satisfy the high word before the low word is installed."""
    dut_if, model = await setup(dut)
    base = CACHED_BASE + 0x280
    push_addr = base + push_offset
    same_sector = (push_addr >> 5) == (base >> 5)
    dut.i_coherent_block_addr.value = push_addr << (6 * 64)
    dut.i_coherent_block_valid.value = 0 if simultaneous else 1 << 6
    dut.i_coherent_block_word_mask.value = 1 << (6 * 8)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await alloc_and_addr(dut_if, model, 1, base + 4)
    req = await wait_for_mem_request(dut_if, max_cycles=10, quiet_cdb=True)
    if simultaneous:
        # The router holds this read behind the older store. Its record
        # first becomes visible on the cycle after slot allocation.
        if drive_inval:
            dut_if.drive_cache_invalidate(push_addr)
        dut.i_coherent_store_push.value = 1
        dut.i_coherent_store_push_addr.value = push_addr
        await Timer(1, unit="ns")
        req = dut_if.read_mem_request()
    key = check_read(dut_if, model, req, head=1)
    if same_sector:
        model.reads[key].invalidated = True
    await dut_if.step()
    if simultaneous:
        if drive_inval:
            dut_if.clear_cache_invalidate()
        dut.i_coherent_store_push.value = 0
        dut.i_coherent_block_valid.value = 1 << 6
        await dut_if.step()
    dut.i_coherent_block_valid.value = 0
    await step_past_probe_verdict(dut_if, base)
    drive_reply(dut_if, model, key, 0x11223344_DEADBEEF)
    await Timer(1, unit="ns")
    if same_sector:
        assert not dut.o_l0_fill.value
    else:
        assert dut.o_l0_fill.value
    await dut_if.step()
    dut_if.clear_mem_response()
    await checked_completion(dut_if, model)
    if same_sector:
        await alloc_and_addr(dut_if, model, 2, base)
        await complete_load_no_forward(dut_if, model, {base: 0x11223344_12345678}, 2)


@cocotb.test()
async def test_disjoint_word_does_not_cache_stale_neighbor(dut: Any) -> None:
    """Return the clean word but never refill L0 with old bytes of its neighbor."""
    await check_disjoint_reply(dut, simultaneous=False)


@cocotb.test()
async def test_store_on_launch_does_not_cache_stale_neighbor(dut: Any) -> None:
    """The push on the slot allocation edge also excludes a full dword fill."""
    await check_disjoint_reply(dut, simultaneous=True)


@cocotb.test()
async def test_push_only_on_launch_does_not_cache_stale_neighbor(dut: Any) -> None:
    """A same-edge store push without an L0 invalidation still suppresses L0 fill."""
    await check_disjoint_reply(dut, simultaneous=True, drive_inval=False)


@cocotb.test()
async def test_unrelated_push_on_launch_keeps_l0_fill(dut: Any) -> None:
    """A same-edge push to another sector does not suppress L0 fill."""
    await check_disjoint_reply(dut, simultaneous=True, push_offset=64)


# ============================================================================
# Reset state
# ============================================================================
@cocotb.test()
async def test_reset_state(dut: Any) -> None:
    """Empty after reset, no valid outputs."""
    dut_if, _ = await setup(dut)
    await Timer(1, unit="ns")

    assert dut_if.empty, "LQ should be empty after reset"
    assert not dut_if.full, "LQ should not be full after reset"
    assert dut_if.count == 0, "Count should be 0 after reset"
    assert not dut_if.read_fu_complete().valid, "No CDB output after reset"
    assert not dut_if.read_mem_request()["en"], "No memory request after reset"
    assert not dut_if.read_sq_check()["valid"], "No SQ check after reset"


# ============================================================================
# Allocate single entry
# ============================================================================
@cocotb.test()
async def test_single_cycle_reset_during_traffic(dut: Any) -> None:
    """One reset cycle drops loads at every stage and leaves the LQ usable.

    Reset lands with a result waiting for the CDB, a second result held in the
    queue, a response arriving and an allocation on the same edge.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    for tag, address, data in ((0, 0x1000, 0x1111_1111), (1, 0x2000, 0x2222_2222)):
        await alloc_and_addr(dut_if, model, tag, address)
        assert (await wait_for_mem_request(dut_if))["en"]
        await dut_if.step()
        dut_if.drive_mem_response(data)
        await dut_if.step()
        dut_if.clear_mem_response()
    await alloc_and_addr(dut_if, model, 2, 0x3000)
    assert (await wait_for_mem_request(dut_if))["en"]
    await dut_if.step()
    await Timer(1, unit="ns")
    assert dut_if.read_fu_complete().valid
    assert int(dut.lq_data_valid.value) != 0

    dut_if.drive_mem_response(0xDEAD_BEEF)
    dut_if.drive_alloc(3, is_fp=False, size=MEM_SIZE_WORD, sign_ext=False)
    dut.i_rst_n.value = 0
    await dut_if.step()
    dut.i_rst_n.value = 1
    dut_if.clear_mem_response()
    dut_if.clear_alloc()
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()

    for _ in range(4):
        await Timer(1, unit="ns")
        assert dut_if.empty and dut_if.count == 0
        assert int(dut.lq_data_valid.value) == 0
        assert not dut_if.read_fu_complete().valid
        assert not dut_if.read_mem_request()["en"]
        assert not dut_if.read_sq_check()["valid"]
        await dut_if.step()

    fresh = LQModel()
    await alloc_and_addr(dut_if, fresh, 4, 0x4000)
    result = await complete_load_no_forward(
        dut_if, fresh, {0x4000: 0x8765_4321_1234_5678}, rob_head_tag=4
    )
    assert result.valid and result.tag == 4
    assert result.value == 0x1234_5678


@cocotb.test()
async def test_alloc_single(dut: Any) -> None:
    """Allocate one entry, count=1."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD)
    model.alloc(5, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 1, f"Expected count=1, got {dut_if.count}"
    assert not dut_if.empty, "Should not be empty"
    assert not dut_if.full, "Should not be full"


# ============================================================================
# Allocate slot 2 only
# ============================================================================
@cocotb.test()
async def test_alloc_slot2_only(dut: Any) -> None:
    """Slot-2-only load allocation takes the next free entry and can complete."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc_2(rob_tag=6, size=MEM_SIZE_WORD)
    model.alloc(6, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc_2()

    assert dut_if.count == 1, f"Expected count=1, got {dut_if.count}"
    assert not dut_if.empty, "Should not be empty after slot-2-only alloc"

    dut_if.drive_addr_update(rob_tag=6, address=0x1060)
    model.addr_update(6, 0x1060)
    await dut_if.step()
    dut_if.clear_addr_update()

    result = await complete_load_no_forward(
        dut_if, model, {0x1060: word_image(0x1060, 0x1234_5678)}
    )

    assert result.valid, "Slot-2-only load should complete"
    assert result.tag == 6, f"Expected tag=6, got {result.tag}"
    assert result.value == 0x1234_5678


# ============================================================================
# Allocate slot 1 + slot 2 in the same cycle
# ============================================================================
@cocotb.test()
async def test_alloc_slot1_slot2_pair_completes_in_order(dut: Any) -> None:
    """Complete paired allocations in order with sequential memory responses."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=10, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=11, size=MEM_SIZE_WORD)
    model.alloc(10, False, MEM_SIZE_WORD, False)
    model.alloc(11, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    assert dut_if.count == 2, f"Expected two allocated entries, got {dut_if.count}"

    # Use distinct dwords so an L0 hit cannot bypass the memory path under test.
    dut_if.drive_addr_update(rob_tag=10, address=0x1100)
    model.addr_update(10, 0x1100)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_addr_update(rob_tag=11, address=0x1108)
    model.addr_update(11, 0x1108)
    await dut_if.step()
    dut_if.clear_addr_update()

    memory = {0x1100: 0xDEAD_1100_AAAA_0001, 0x1108: 0xFACE_1108_BBBB_0002}
    first = await complete_load_no_forward(dut_if, model, memory)
    assert first.valid and first.tag == 10, (
        f"Expected first completion tag=10, got {first}"
    )
    assert first.value == 0xAAAA_0001

    second = await complete_load_no_forward(dut_if, model, memory)
    assert second.valid and second.tag == 11, (
        f"Expected second completion tag=11, got {second}"
    )
    assert second.value == 0xBBBB_0002


# ============================================================================
# Allocate to full
# ============================================================================
@cocotb.test()
async def test_alloc_to_full(dut: Any) -> None:
    """Fill all 8 entries, verify o_full."""
    dut_if, model = await setup(dut)

    for i in range(LQ_DEPTH):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == LQ_DEPTH, f"Expected count={LQ_DEPTH}, got {dut_if.count}"
    assert dut_if.full, "Should be full"
    assert not dut_if.empty, "Should not be empty"


@cocotb.test()
async def test_capacity_rejection_and_recovery(dut: Any) -> None:
    """Complete every admitted load across refused offers and live queue refill."""
    port, model = await setup(dut)
    pending: list[int] = []

    def check_idle() -> None:
        check_capacity(port, model.entries, dut.lq_valid, dut.lq_rob_tag)
        assert not port.mem_outstanding and not port.read_mem_request()["en"]
        assert not port.read_fu_complete().valid and not port.read_amo_mem_write()["en"]

    async def complete_one() -> None:
        # Resolve only this owner. Put the payload in the high lane of a
        # distinct cold beat so a stale size or extension changes the result.
        tag = pending.pop(0)
        address = 0x4000 + 8 * tag + 8 - (1 << (tag % 4))
        beat = 0x8070_6050_4030_2010 ^ (tag * 0x0101_0101_0101_0101)
        port.drive_addr_update(tag, address)
        model.addr_update(tag, address)
        await port.step()
        port.clear_addr_update()
        result = await complete_load_no_forward(port, model, {address & ~7: beat}, tag)
        assert result.tag == tag
        check_idle()

    check_idle()
    for offer in capacity_offers(LQ_DEPTH):
        for _ in range(offer.release):
            await complete_one()
        for tag, drive in (
            (offer.first, port.drive_alloc),
            (offer.second, port.drive_alloc_2),
        ):
            if tag is not None:
                size, signed = tag % 4, bool(tag & 4)
                drive(tag, size=size, sign_ext=signed)
                assert model.alloc(tag, False, size, signed) == (tag in offer.admitted)
        pending.extend(offer.admitted)
        await Timer(1, unit="ns")
        offer.check_inputs(
            dut.i_alloc, dut.i_alloc_2, dut.slot1_alloc_en, dut.slot2_alloc_en
        )
        assert not port.read_mem_request()["en"] and not port.read_fu_complete().valid
        await port.step()
        port.clear_alloc()
        port.clear_alloc_2()
        check_idle()
        assert bool(dut.o_dispatch_full.value) == port.full
        assert bool(dut.o_dispatch_full_for_2.value) == port.full_for_2

    while pending:
        await complete_one()
    for _ in range(3):
        await port.step()
        check_idle()
    assert port.empty and not model.reads


# ============================================================================
# Dispatch back-pressure conservatively lags entry frees
# ============================================================================
@cocotb.test()
async def test_dispatch_backpressure_lags_free_without_understating_capacity(
    dut: Any,
) -> None:
    """The exact o_full clears on the freeing edge; o_dispatch_full one edge later."""
    dut_if, _ = await setup(dut)

    for tag in range(LQ_DEPTH):
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == LQ_DEPTH
    exact_full_before_free = dut_if.full
    assert exact_full_before_free
    assert bool(dut.o_dispatch_full.value)
    assert bool(dut.o_dispatch_full_for_2.value)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    async def complete_tag(tag: int, address: int, data: int) -> None:
        dut_if.drive_addr_update(rob_tag=tag, address=address)
        await dut_if.step()
        dut_if.clear_addr_update()

        mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
        assert mem_req["en"], f"tag {tag} never issued"
        assert mem_req["addr"] == address
        await dut_if.step()

        dut_if.drive_mem_response(data)
        await dut_if.step()
        dut_if.clear_mem_response()

        result = await wait_for_fu_complete(dut_if, max_cycles=8)
        assert result.valid and result.tag == tag

    # Capturing tag 0 frees an entry on this edge; o_dispatch_full ignores the
    # free and remains high for one more cycle.
    await complete_tag(tag=0, address=0xE300, data=0x1111_0000)
    assert dut_if.count == LQ_DEPTH - 1
    exact_full_after_first_free = dut_if.full
    exact_full_for_2_after_first_free = dut_if.full_for_2
    assert not exact_full_after_first_free
    assert exact_full_for_2_after_first_free
    assert bool(dut.o_dispatch_full.value), "Dispatch took same-edge free credit"
    assert bool(dut.o_dispatch_full_for_2.value)

    await accept_fu_complete(dut_if)
    assert not bool(dut.o_dispatch_full.value), (
        "Dispatch-full did not clear after one edge"
    )
    assert bool(dut.o_dispatch_full_for_2.value)

    # Freeing a second entry (count 6) clears o_full_for_2 on the free edge;
    # o_dispatch_full_for_2 stays high through that edge and clears on the next.
    await complete_tag(tag=1, address=0xE308, data=0x2222_0000)
    assert dut_if.count == LQ_DEPTH - 2
    exact_full_after_second_free = dut_if.full
    exact_full_for_2_after_second_free = dut_if.full_for_2
    assert not exact_full_after_second_free
    assert not exact_full_for_2_after_second_free
    assert bool(dut.o_dispatch_full_for_2.value), (
        "Two-wide dispatch took same-edge free credit"
    )

    await accept_fu_complete(dut_if)
    assert not bool(dut.o_dispatch_full_for_2.value), (
        "Two-wide dispatch-full did not clear after one edge"
    )


# ============================================================================
# Flush-cycle requests reserve conservatively but never allocate
# ============================================================================
@cocotb.test()
async def test_dispatch_reservation_on_partial_flush_cannot_create_ghost(
    dut: Any,
) -> None:
    """A request on a partial-flush cycle may stall dispatch but never allocates."""
    dut_if, _ = await setup(dut)
    dut_if.drive_rob_head_tag(0)

    for tag in range(LQ_DEPTH - 1):
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == LQ_DEPTH - 1
    exact_full_before_flush = dut_if.full
    exact_full_for_2_before_flush = dut_if.full_for_2
    assert not exact_full_before_flush
    assert exact_full_for_2_before_flush

    # The registered dispatch-full flags count the raw request, but the entry
    # write is flush-gated, as the ROB's allocation is. The partial flush keeps
    # tag 0 and kills tags 1..6; tag 20 must not allocate.
    dut_if.drive_alloc(rob_tag=20, size=MEM_SIZE_WORD)
    dut_if.drive_partial_flush(flush_tag=0)
    await dut_if.step()
    dut_if.clear_partial_flush()
    dut_if.clear_alloc()

    assert dut_if.count == 1, "Flush-cycle request created a ghost LQ entry"
    assert int(dut.lq_valid.value) == 0b0000_0001
    exact_full_after_flush = dut_if.full
    exact_full_for_2_after_flush = dut_if.full_for_2
    assert not exact_full_after_flush
    assert not exact_full_for_2_after_flush
    assert bool(dut.o_dispatch_full.value), (
        "Raw flush-cycle request was not conservatively reserved"
    )

    await dut_if.step()
    assert dut_if.count == 1
    assert not bool(dut.o_dispatch_full.value)
    assert not bool(dut.o_dispatch_full_for_2.value)


# ============================================================================
# Dual allocation and response-bypass free remain conservative
# ============================================================================
@cocotb.test()
async def test_dispatch_reservation_covers_dual_alloc_with_simultaneous_free(
    dut: Any,
) -> None:
    """Dual allocation with a same-edge free: dispatch-full errs toward full.

    The registered flags ignore the free, so they may overstate occupancy but
    never understate it.
    """
    dut_if, _ = await setup(dut)

    for tag in range(LQ_DEPTH - 2):
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0xE380)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"] and mem_req["addr"] == 0xE380
    await dut_if.step()

    # Allocation takes free slots 6 and 7 while the response frees slot 0.
    # The resulting mask is 0xFE, but dispatch predicts full by ignoring the free.
    dut_if.drive_alloc(rob_tag=6, size=MEM_SIZE_WORD)
    dut_if.drive_alloc_2(rob_tag=7, size=MEM_SIZE_WORD)
    dut_if.drive_mem_response(0x3333_0000)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    result = dut_if.read_fu_complete()
    assert result.valid and result.tag == 0
    assert dut_if.count == LQ_DEPTH - 1
    assert int(dut.lq_valid.value) == 0xFE, "Free and allocation targets collided"
    assert not dut_if.full
    assert dut_if.full_for_2
    assert bool(dut.o_dispatch_full.value), "Dispatch prediction took free credit"
    assert bool(dut.o_dispatch_full_for_2.value)

    await accept_fu_complete(dut_if)
    assert not bool(dut.o_dispatch_full.value)
    assert bool(dut.o_dispatch_full_for_2.value)


# ============================================================================
# Address update
# ============================================================================
@cocotb.test()
async def test_addr_update(dut: Any) -> None:
    """Allocate -> address update -> SQ check should show address."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=3, address=0x1000)

    # With every older SQ address known, the load reaches the SQ check.
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["valid"], "SQ check should be valid"
    assert sq_check["addr"] == 0x1000, (
        f"Expected addr=0x1000, got 0x{sq_check['addr']:x}"
    )
    assert sq_check["rob_tag"] == 3


# ============================================================================
# LWU and LW from different lanes
# ============================================================================
@cocotb.test()
async def test_simple_lw(dut: Any) -> None:
    """Check a negative word with LWU in the low lane and LW in the high lane."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=7, address=0x2000)
    result = await complete_load_no_forward(
        dut_if, model, {0x2000: word_image(0x2000, 0xDEAD_BEEF)}
    )

    assert result.valid, "CDB should be valid"
    assert result.tag == 7, f"Expected tag=7, got {result.tag}"
    assert result.value == 0xDEAD_BEEF, f"Expected 0xDEADBEEF, got 0x{result.value:x}"

    await alloc_and_addr(dut_if, model, rob_tag=8, address=0x200C, sign_ext=True)
    result = await complete_load_no_forward(
        dut_if, model, {0x2008: word_image(0x200C, 0xDEAD_BEEF)}
    )
    assert result.tag == 8 and result.value == 0xFFFF_FFFF_DEAD_BEEF


# ============================================================================
# LB signed
# ============================================================================
@cocotb.test()
async def test_lb_signed(dut: Any) -> None:
    """LB with sign extension."""
    dut_if, model = await setup(dut)

    # LB at address 0x1001 (byte offset 1), data has 0x80 at byte 1
    await alloc_and_addr(
        dut_if, model, rob_tag=1, address=0x1001, size=MEM_SIZE_BYTE, sign_ext=True
    )
    result = await complete_load_no_forward(
        dut_if, model, {0x1000: word_image(0x1000, 0x0000_8000)}
    )

    assert result.valid
    # Byte at offset 1 is 0x80, sign-extended to architectural XLEN.
    expected = sign_extend_to_xlen(0x80, 8)
    assert result.value == expected, f"Expected 0x{expected:x}, got 0x{result.value:x}"


# ============================================================================
# LBU unsigned
# ============================================================================
@cocotb.test()
async def test_lbu_unsigned(dut: Any) -> None:
    """LBU with zero extension."""
    dut_if, model = await setup(dut)

    # LBU at address 0x1001 (byte offset 1)
    await alloc_and_addr(
        dut_if, model, rob_tag=2, address=0x1001, size=MEM_SIZE_BYTE, sign_ext=False
    )
    result = await complete_load_no_forward(
        dut_if, model, {0x1000: word_image(0x1000, 0x0000_8000)}
    )

    assert result.valid
    # Byte at offset 1 is 0x80, zero-extended to 0x00000080
    expected = 0x80
    assert result.value == expected, f"Expected 0x{expected:x}, got 0x{result.value:x}"


# ============================================================================
# LH signed
# ============================================================================
@cocotb.test()
async def test_lh_signed(dut: Any) -> None:
    """LH with sign extension."""
    dut_if, model = await setup(dut)

    # LH at address 0x1002 (upper halfword), data has 0x8001 at upper half
    await alloc_and_addr(
        dut_if, model, rob_tag=3, address=0x1002, size=MEM_SIZE_HALF, sign_ext=True
    )
    result = await complete_load_no_forward(
        dut_if, model, {0x1000: word_image(0x1000, 0x8001_0000)}
    )

    assert result.valid
    expected = sign_extend_to_xlen(0x8001, 16)
    assert result.value == expected, f"Expected 0x{expected:x}, got 0x{result.value:x}"


# ============================================================================
# LHU unsigned
# ============================================================================
@cocotb.test()
async def test_lhu_unsigned(dut: Any) -> None:
    """LHU with zero extension."""
    dut_if, model = await setup(dut)

    # LHU at address 0x1002 (upper halfword)
    await alloc_and_addr(
        dut_if, model, rob_tag=4, address=0x1002, size=MEM_SIZE_HALF, sign_ext=False
    )
    result = await complete_load_no_forward(
        dut_if, model, {0x1000: word_image(0x1000, 0x8001_0000)}
    )

    assert result.valid
    expected = 0x8001
    assert result.value == expected, f"Expected 0x{expected:x}, got 0x{result.value:x}"


# ============================================================================
# SQ forward
# ============================================================================
@cocotb.test()
async def test_sq_forward(dut: Any) -> None:
    """An SQ match that can forward completes the load with the store's data.

    With ENABLE_SQ_FORWARD_FAST_PATH=1 (the load_queue_sq_forward target) the
    load completes from the forwarded data without reading memory. With 0 it
    waits while the match holds and reads memory once the match clears.
    """
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=10, address=0x3000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=True, can_forward=True, data=0xCAFE_BABE)
    assert (
        model.apply_forward(
            SQForwardResult(match=True, can_forward=True, data=0xCAFE_BABE),
            all_older_known=True,
            rob_head_tag=0,
        )
        == SQ_FORWARD_FAST_PATH
    )
    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["valid"], "Expected forwarded load to reach SQ check stage"

    # While the SQ reports a match, the load must never read memory.
    result = dut_if.read_fu_complete()
    for _ in range(6):
        assert not dut_if.read_mem_request()["en"], (
            "Load read memory while the SQ reported a matching older store"
        )
        if result.valid:
            break
        await dut_if.step()
        result = dut_if.read_fu_complete()
    assert result.valid == SQ_FORWARD_FAST_PATH, (
        "Load should complete by forwarding exactly when forwarding is enabled "
        f"(ENABLE_SQ_FORWARD_FAST_PATH={int(SQ_FORWARD_FAST_PATH)})"
    )
    if not result.valid:
        # Forwarding disabled: release the SQ match and let memory complete
        # the load.
        dut_if.clear_sq_forward()
        mem_req = await wait_for_mem_request(dut_if)
        assert mem_req["en"], "Expected memory read once SQ conflict is released"
        assert mem_req["addr"] == 0x3000
        check_read(dut_if, model, mem_req)
        await dut_if.step()
        dut_if.drive_mem_response(0xCAFE_BABE)
        model.mem_response(0xCAFE_BABE)
        await dut_if.step()
        dut_if.clear_mem_response()
        dut_if.drive_sq_all_older_known(False)
        result = await wait_for_fu_complete(dut_if)
    else:
        dut_if.clear_sq_forward()
        dut_if.drive_sq_all_older_known(False)

    assert result == model.get_fu_complete()
    assert result.valid, "Load should complete via SQ fast path or memory fallback"
    assert result.tag == 10
    assert result.value == 0xCAFE_BABE, f"Expected 0xCAFEBABE, got 0x{result.value:x}"


@cocotb.test()
async def test_forwarded_subloads_of_wider_store(dut: Any) -> None:
    """An SQ match supplies one full beat for signed, unsigned and boxed subloads."""
    dut_if, model = await setup(dut)
    beat = 0x1122_8044_D566_7788
    for tag, (size, offset, signed, fp, value) in enumerate(
        (
            (MEM_SIZE_BYTE, 5, True, False, 0xFFFF_FFFF_FFFF_FF80),
            (MEM_SIZE_BYTE, 5, False, False, 0x80),
            (MEM_SIZE_HALF, 4, True, False, 0xFFFF_FFFF_FFFF_8044),
            (MEM_SIZE_HALF, 4, False, False, 0x8044),
            (MEM_SIZE_HALF, 6, False, True, 0xFFFF_FFFF_FFFF_1122),
            (MEM_SIZE_WORD, 0, True, False, 0xFFFF_FFFF_D566_7788),
            (MEM_SIZE_WORD, 4, False, True, 0xFFFF_FFFF_1122_8044),
            (MEM_SIZE_DOUBLE, 0, False, False, beat),
        )
    ):
        addr = 0x3100 + 8 * tag + offset
        await alloc_and_addr(
            dut_if, model, tag, addr, is_fp=fp, size=size, sign_ext=signed
        )
        dut_if.drive_sq_forward(match=True, can_forward=True, data=beat)
        dut_if.drive_sq_all_older_known(True)
        verdict = SQForwardResult(match=True, can_forward=True, data=beat)
        assert (
            model.apply_forward(verdict, all_older_known=True, rob_head_tag=0)
            == SQ_FORWARD_FAST_PATH
        )
        check = await wait_for_sq_check(dut_if)
        assert check["valid"] and check["addr"] == addr and check["rob_tag"] == tag
        if SQ_FORWARD_FAST_PATH:
            result = await checked_completion(dut_if, model)
        else:
            for _ in range(3):
                assert not dut_if.read_fu_complete().valid
                assert not dut_if.read_mem_request()["en"]
                await dut_if.step()
            dut_if.clear_sq_forward()
            result = await complete_load_no_forward(dut_if, model, {addr & ~7: beat})
        assert result.value == value
        dut_if.clear_sq_forward()
        dut_if.drive_sq_all_older_known(False)


# ============================================================================
# SQ disambiguation stall
# ============================================================================
@cocotb.test()
async def test_sq_disambig_stall(dut: Any) -> None:
    """Older SQ address unknown -> load cannot issue."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=11, address=0x4000)

    dut_if.drive_sq_all_older_known(False)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await Timer(1, unit="ns")

    mem_req = dut_if.read_mem_request()
    assert not mem_req["en"], "Should not issue when older SQ addrs unknown"


# ============================================================================
# SQ match but no forward
# ============================================================================
@cocotb.test()
async def test_sq_match_no_forward(dut: Any) -> None:
    """SQ match but can't forward -> load stalls."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=12, address=0x5000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=True, can_forward=False)
    await Timer(1, unit="ns")

    mem_req = dut_if.read_mem_request()
    assert not mem_req["en"], "Should not issue when SQ match but can't forward"


# ============================================================================
# MMIO load waits for head
# ============================================================================
@cocotb.test()
async def test_mmio_load(dut: Any) -> None:
    """MMIO load waits until rob_tag == head_tag."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=5, address=0x4000_0000, is_mmio=True)

    # ROB head at tag 3, not the load's tag
    dut_if.drive_rob_head_tag(3)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await Timer(1, unit="ns")

    # Not at head: no SQ check
    sq_check = dut_if.read_sq_check()
    assert not sq_check["valid"], "MMIO should not check SQ when not at head"

    # Move the head to the load's tag
    dut_if.drive_rob_head_tag(5)
    sq_check = await wait_for_sq_check(dut_if)

    assert sq_check["valid"], "MMIO should check SQ when at head"
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "MMIO should issue when at head"


@cocotb.test()
async def test_pbmt_read_kind_follows_entry(dut: Any) -> None:
    """Keep the older load's NC or IO type across a younger address update."""
    dut_if, _ = await setup(dut)
    for older_io in (True, False):
        await dut_if.reset_dut()
        dut_if.drive_rob_head_tag(3)
        for tag, addr, io in ((5, 0x104, older_io), (6, 0x108, not older_io)):
            dut_if.drive_alloc(tag)
            await dut_if.step()
            dut_if.clear_alloc()
            dut_if.drive_addr_update(tag, addr, is_mmio=True, pbmt_io=io)
            await dut_if.step()
            dut_if.clear_addr_update()
        dut_if.drive_rob_head_tag(5)
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        request = await wait_for_mem_request(dut_if)
        assert request["en"] and request["addr"] == 0x104
        assert int(dut.o_coherent_read_kind.value) == (3 if older_io else 0)


# ============================================================================
# The router's pending bit serializes MMIO handoffs
# ============================================================================
@cocotb.test()
async def test_mmio_handoff_obeys_router_pending_feedback(dut: Any) -> None:
    """Router pending feedback blocks a second handoff until MMIO acceptance.

    The LQ hands off a ROB-head MMIO load before committed stores drain.
    The router parks it until they drain, holding i_mem_bus_busy through
    acceptance. The next handoff may coincide with the device response.
    MMIO uses the fast tracker, not a cached slot.
    """
    dut_if, model = await setup(dut)

    mmio_addr = 0x4000_0000
    younger_addr = 0x1800

    # Allocate the MMIO load at the ROB head and a younger ordinary load that
    # would otherwise be ready to launch on a following cycle.
    await alloc_and_addr(dut_if, model, rob_tag=5, address=mmio_addr, is_mmio=True)
    await alloc_and_addr(dut_if, model, rob_tag=6, address=younger_addr)
    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(False)

    # The router waits for committed stores, so the LQ may hand off MMIO now.
    # ROB-head priority must evict any staged younger load.
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "head MMIO request never reached the router boundary"
    assert mem_req["addr"] == mmio_addr
    assert not bool(dut.i_sq_committed_empty.value)

    check_read(dut_if, model, mem_req, head=5, parked=True, drained=False)

    # Model the parked request with pending and bus-busy. The younger load
    # must wait despite having no SQ conflict.
    await dut_if.step()
    assert dut_if.mem_outstanding
    dut_if.drive_mem_request_pending(True)
    dut_if.drive_mem_bus_busy(True)
    for cycle in range(6):
        mem_req = dut_if.read_mem_request()
        assert not mem_req["en"], (
            f"cycle {cycle}: younger load escaped while router pending was high"
        )
        await dut_if.step()

    # Pending clears on the acceptance edge; the response arrives next cycle.
    # The younger load may launch as soon as i_mem_bus_busy drops.
    dut_if.drive_sq_committed_empty(True)
    dut_if.drive_mem_request_pending(False)
    dut_if.drive_mem_bus_busy(False)
    dut_if.drive_mem_response(0xA55A_1234)
    model.accept_parked(FAST)
    model.mem_response(0xA55A_1234)
    await Timer(1, unit="ns")
    # The staged younger load may launch in the response cycle itself. Sample
    # that cycle too, or the check below would miss its one-cycle request.
    release_request = dut_if.read_mem_request()
    younger_seen = release_request["en"]
    if younger_seen:
        assert release_request["addr"] == younger_addr
        check_read(dut_if, model, release_request, head=5)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.drive_sq_committed_empty(False)

    # Sample both signals before every edge so the younger request's one-cycle
    # pulse cannot be hidden by waiting for the independently held CDB result.
    result = dut_if.read_fu_complete()
    for _ in range(10):
        mem_req = dut_if.read_mem_request()
        if mem_req["en"]:
            assert mem_req["addr"] == younger_addr
            check_read(dut_if, model, mem_req, head=5, drained=False)
            younger_seen = True
        if result.valid and younger_seen:
            break
        await dut_if.step()
        result = dut_if.read_fu_complete()
    assert result == model.get_fu_complete()
    assert result.valid and result.tag == 5
    assert result.value == 0xA55A_1234

    # The younger load launched once the router's pending bit dropped. Ordinary
    # low-BRAM loads never wait for committed stores to drain; for device
    # reads the router applies that wait.
    assert younger_seen
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    drive_reply(dut_if, model, FAST, word_image(younger_addr, 0xB66B_2345))
    await dut_if.step()
    dut_if.clear_mem_response()
    await checked_completion(dut_if, model)


@cocotb.test()
async def test_mmio_full_flush_cancels_router_pending_without_response_debt(
    dut: Any,
) -> None:
    """After a full flush cancels a request parked in the router, no response is owed."""
    dut_if, model = await setup(dut)

    mmio_addr = 0x4000_0000
    replacement_addr = 0x1A00
    await alloc_and_addr(dut_if, model, rob_tag=5, address=mmio_addr, is_mmio=True)
    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"] and mem_req["addr"] == mmio_addr
    check_read(dut_if, model, mem_req, head=5, parked=True)
    await dut_if.step()
    mem_outstanding_after_handoff = dut_if.mem_outstanding
    assert mem_outstanding_after_handoff

    # The router holds the request but has not accepted it. A full flush
    # cancels it there, so the LQ must clear mem_outstanding without setting
    # drop_mem_response_pending.
    dut_if.drive_mem_request_pending(True)
    dut_if.drive_mem_bus_busy(True)
    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.drive_mem_request_pending(False)
    dut_if.drive_mem_bus_busy(False)
    assert dut_if.empty
    assert not dut_if.mem_outstanding
    assert not model.mem_outstanding

    await alloc_and_addr(dut_if, model, rob_tag=1, address=replacement_addr)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "canceled router request left a response owed"
    assert mem_req["addr"] == replacement_addr


@cocotb.test()
async def test_cached_full_flush_after_accept_drains_stale_response(
    dut: Any,
) -> None:
    """After a full flush, a cached read the router accepted still owes its response.

    Only the load's cached slot waits for it: a replacement load launches
    meanwhile, through another slot or the fast tier. When the stale response
    lands it is drained with no completion and no L0 fill, and the slot frees.
    """
    dut_if, model = await setup(dut)

    cached_addr = 0x8000_0200
    replacement_addr = 0x1C00
    await alloc_and_addr(dut_if, model, rob_tag=5, address=cached_addr)
    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"] and mem_req["addr"] == cached_addr
    stale_slot = check_read(dut_if, model, mem_req, head=5)
    await dut_if.step()
    # With the write port free, the router accepts a cached request in the
    # cycle it arrives, so the pending bit stays low; the response may take
    # any number of cycles.
    dut_if.drive_mem_request_pending(False)
    dut_if.drive_mem_bus_busy(False)

    # Flush the load after the handoff. A replacement load may allocate, stage
    # and launch; only the flushed load's slot waits for the stale response.
    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    assert dut_if.empty

    await alloc_and_addr(dut_if, model, rob_tag=1, address=replacement_addr)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "replacement blocked by another slot's stale response"
    assert mem_req["addr"] == replacement_addr
    check_read(dut_if, model, mem_req, head=1)
    await dut_if.step()
    # The fast-tier replacement answers next cycle and completes normally.
    dut_if.drive_mem_response(0x0123_4567)
    model.mem_response(0x0123_4567, key=FAST)
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == 0x0123_4567
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()

    # Now the stale cached response lands: drained, not completed, no L0 fill.
    drive_reply(dut_if, model, stale_slot, 0xDEAD_BEEF)
    await Timer(1, unit="ns")
    assert not dut_if.read_fu_complete().valid
    assert not bool(dut.o_l0_fill.value), "stale cached response must not refill L0"
    await dut_if.step()
    dut_if.clear_mem_response()
    assert not (await wait_for_fu_complete(dut_if, max_cycles=2)).valid


@cocotb.test()
async def test_mmio_response_coincident_with_full_flush_drains_immediately(
    dut: Any,
) -> None:
    """An MMIO response arriving with a full flush is drained at once; nothing is owed."""
    dut_if, model = await setup(dut)

    mmio_addr = 0x4000_0000
    replacement_addr = 0x1E00
    await alloc_and_addr(dut_if, model, rob_tag=5, address=mmio_addr, is_mmio=True)
    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"] and mem_req["addr"] == mmio_addr
    check_read(dut_if, model, mem_req, head=5, parked=True)
    await dut_if.step()
    mem_outstanding_after_handoff = dut_if.mem_outstanding
    assert mem_outstanding_after_handoff

    # Model the router's pending cycle and its accept edge. In the next cycle
    # pending is low and the response arrives.
    dut_if.drive_mem_request_pending(True)
    dut_if.drive_mem_bus_busy(True)
    await dut_if.step()
    dut_if.drive_mem_request_pending(False)
    dut_if.drive_mem_bus_busy(False)
    dut_if.drive_flush_all()
    model.accept_parked(FAST)
    model.flush_all()
    drive_reply(dut_if, model, FAST, 0x1234_5678)
    await Timer(1, unit="ns")
    assert not dut_if.read_fu_complete().valid
    assert not bool(dut.o_l0_fill.value)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.clear_flush_all()
    assert dut_if.empty
    assert not dut_if.mem_outstanding
    assert not model.mem_outstanding

    await alloc_and_addr(dut_if, model, rob_tag=1, address=replacement_addr)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "coincident MMIO response left a response owed"
    assert mem_req["addr"] == replacement_addr


# ============================================================================
# Misaligned MMIO completes without a device read during SQ drain
# ============================================================================
@cocotb.test()
async def test_misaligned_mmio_completes_without_device_read_during_drain(
    dut: Any,
) -> None:
    """A misaligned MMIO load faults with no device read, even while stores drain.

    With i_trap_misaligned_accesses set, the LQ completes the load with its
    fault while committed stores are still draining; the trap unit waits for
    the drain before taking the trap.
    """
    dut_if, model = await setup(dut)

    mmio_addr = 0x4000_0002
    await alloc_and_addr(dut_if, model, rob_tag=6, address=mmio_addr, is_mmio=True)
    dut_if.drive_rob_head_tag(6)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_trap_misaligned_accesses(True)
    dut_if.drive_sq_committed_empty(False)

    result = dut_if.read_fu_complete()
    for cycle in range(8):
        await Timer(1, unit="ns")
        assert not dut_if.read_mem_request()["en"], (
            f"cycle {cycle}: misaligned MMIO unexpectedly launched a memory read"
        )
        result = dut_if.read_fu_complete()
        if result.valid:
            break
        await dut_if.step()
    assert result.valid, (
        "misaligned MMIO did not report its no-read fault while stores drained"
    )
    assert result.tag == 6
    assert result.exception, "misaligned MMIO completion must be exceptional"
    assert result.exc_cause == 4, "expected load-address-misaligned cause"
    assert result.value == mmio_addr, "faulting MMIO address must be carried as mtval"
    assert not bool(dut.i_sq_committed_empty.value), (
        "test unexpectedly opened the drain gate"
    )
    assert not dut_if.read_mem_request()["en"], (
        "misaligned MMIO must not access the device"
    )


# ============================================================================
# Device-window atomics and unserved device addresses fault
# ============================================================================
@cocotb.test()
async def test_device_atomics_and_unserved_device_loads_fault_without_a_read(
    dut: Any,
) -> None:
    """Device or alias atomics, and loads outside the windows, fault with no read.

    The device windows take loads but no atomics (AMO cause 7, LR cause 5), and
    a device-quadrant address outside them is unmapped (load cause 5). Each
    fault completes at the ROB head with its address as the trap value; a load
    inside a window reads the device. A PBMT alias permits an MMIO load but
    rejects AMO and LR, and high address bits cannot alias the physical map.
    """
    from .lq_interface import AMOSWAP_W, LR_W

    # (name, address, is_amo, is_lr, amo_op, cause); cause None: the load reads.
    cases: list[tuple[str, int, bool, bool, int, int | None]] = [
        ("amo-mmio-window", 0x4000_101C, True, False, AMOSWAP_W, 7),
        ("lr-mmio-window", 0x4000_101C, False, True, LR_W, 5),
        ("amo-pbmt-alias", 0xC000_101C, True, False, AMOSWAP_W, 7),
        ("lr-pbmt-alias", 0xC000_101C, False, True, LR_W, 5),
        ("load-pbmt-alias", 0xC000_101C, False, False, 0, None),
        ("load-above-pbmt-alias", 0x1_C000_101C, False, False, 0, 5),
        ("amo-aplic-window", 0x4400_0004, True, False, AMOSWAP_W, 7),
        ("amo-unserved", 0x4011_8000, True, False, AMOSWAP_W, 7),
        ("load-unserved", 0x4011_8000, False, False, 0, 5),
        ("load-past-mmio-window", 0x4003_1000, False, False, 0, 5),
        ("load-past-aplic-window", 0x4440_0000, False, False, 0, 5),
        ("load-mmio-window", 0x4000_101C, False, False, 0, None),
        ("load-aplic-window", 0x4400_0004, False, False, 0, None),
    ]
    dut_if, _ = await setup(dut)
    for name, address, is_amo, is_lr, amo_op, cause in cases:
        await dut_if.reset_dut()
        dut_if.drive_rob_head_tag(6)
        dut_if.drive_alloc(
            6, size=MEM_SIZE_WORD, is_lr=is_lr, is_amo=is_amo, amo_op=amo_op
        )
        await dut_if.step()
        dut_if.clear_alloc()
        dut_if.drive_addr_update(6, address, is_mmio=True)
        await dut_if.step()
        dut_if.clear_addr_update()
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        dut_if.drive_sq_committed_empty(True)

        launched = False
        result = dut_if.read_fu_complete()
        for _ in range(8):
            await Timer(1, unit="ns")
            launched |= bool(dut_if.read_mem_request()["en"])
            result = dut_if.read_fu_complete()
            if result.valid or launched:
                break
            await dut_if.step()
        if cause is None:
            assert launched, f"{name}: the in-window load did not read the device"
            continue
        assert not launched, f"{name}: the faulting access reached the device"
        assert result.valid, f"{name}: no fault completion"
        assert result.tag == 6 and result.exception, name
        assert result.exc_cause == cause, f"{name}: cause {result.exc_cause}"
        assert result.value == address, f"{name}: trap value 0x{result.value:x}"


# ============================================================================
# FLD single beat
# ============================================================================
@cocotb.test()
async def test_fld_single_beat(dut: Any) -> None:
    """FLD: one memory read returning the full beat, 64-bit CDB broadcast."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(
        dut_if, model, rob_tag=14, address=0x6000, is_fp=True, size=MEM_SIZE_DOUBLE
    )

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "FLD should issue"
    assert mem_req["addr"] == 0x6000, (
        f"FLD addr should be 0x6000, got 0x{mem_req['addr']:x}"
    )
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    # One response carries the whole aligned dword
    fld_beat = 0xCCCC_DDDD_AAAA_BBBB
    dut_if.drive_mem_response(fld_beat)
    model.mem_response(fld_beat)
    await dut_if.step()
    dut_if.clear_mem_response()

    # CDB should have full 64-bit value after the staged completion registers it
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "CDB should be valid after FLD"
    assert result.tag == 14
    assert result.value == fld_beat, (
        f"Expected 0x{fld_beat:016x}, got 0x{result.value:016x}"
    )
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)


@cocotb.test()
async def test_dword_response_bypass(dut: Any) -> None:
    """LD/FLD/LR.D complete at response capture in both tiers, exactly once."""
    from .lq_interface import LR_D

    dut_if, _ = await setup(dut)
    for cached in (False, True):
        for kind in ("ld", "fld", "lr.d"):
            await dut_if.reset_dut()
            address = (0x8000_0000 if cached else 0) + 0x6800
            value = 0x8765_4321_FEDC_BA98
            dut_if.drive_rob_head_tag(3)
            dut_if.drive_alloc(
                3,
                is_fp=kind == "fld",
                size=MEM_SIZE_DOUBLE,
                is_lr=kind == "lr.d",
                amo_op=LR_D if kind == "lr.d" else 0,
            )
            await dut_if.step()
            dut_if.clear_alloc()
            dut_if.drive_addr_update(3, address)
            await dut_if.step()
            dut_if.clear_addr_update()
            dut_if.drive_sq_all_older_known(True)
            dut_if.drive_sq_forward(match=False, can_forward=False)
            request = await wait_for_mem_request(dut_if)
            assert request["en"] and request["addr"] == address
            assert request["size"] == MEM_SIZE_DOUBLE
            if cached:
                assert request["id"] == 0
            assert int(dut.o_coherent_read_tag.value) == 3
            assert int(dut.o_coherent_read_kind.value) == (kind == "lr.d")
            await dut_if.step()
            if kind != "lr.d":
                await step_past_probe_verdict(dut_if, address)
            dut_if.drive_mem_response(value, cached=cached)
            await dut_if.step()
            dut_if.clear_mem_response()

            # No polling here: the latency itself is the contract under test.
            result = dut_if.read_fu_complete()
            assert result.valid, f"{kind}, cached={cached}: missed response bypass"
            assert result.tag == 3 and result.value == value and not result.exception
            assert bool(dut.o_reservation_valid.value) == (kind == "lr.d")
            for _ in range(3):
                await dut_if.step()
                assert dut_if.read_fu_complete() == result, "blocked result changed"
                assert not dut_if.read_mem_request()["en"], "duplicate memory read"
            await accept_fu_complete(dut_if)
            for _ in range(5):
                await dut_if.step()
                assert not dut_if.read_fu_complete().valid, "duplicate completion"
            assert dut_if.empty


@cocotb.test()
async def test_dword_response_backpressure_and_reordering(dut: Any) -> None:
    """A held younger dword completion forces the older response to the RAM path."""
    dut_if, model = await setup(dut)
    requests = []
    values = {1: 0x0123_4567_89AB_CDEF, 2: 0xFEDC_BA98_7654_3210}
    for tag in (1, 2):
        await alloc_and_addr(
            dut_if,
            model,
            tag,
            0x8000_7000 + tag * 8,
            is_fp=tag == 2,
            size=MEM_SIZE_DOUBLE,
        )
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        request = await wait_for_mem_request(dut_if)
        assert request["en"]
        requests.append(check_read(dut_if, model, request))
        await dut_if.step()
        await step_past_probe_verdict(dut_if, 0x8000_7000 + tag * 8)
    assert requests[0] != requests[1]

    drive_reply(dut_if, model, requests[1], values[2])
    await dut_if.step()
    dut_if.clear_mem_response()
    result = dut_if.read_fu_complete()
    assert result == model.get_fu_complete()
    assert result.valid and result.tag == 2 and result.value == values[2]

    drive_reply(dut_if, model, requests[0], values[1])
    await dut_if.step()
    dut_if.clear_mem_response()
    for _ in range(3):
        assert dut_if.read_fu_complete() == result, "response overwrote held CDB result"
        await dut_if.step()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == values[1]
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    for _ in range(5):
        await dut_if.step()
        assert not dut_if.read_fu_complete().valid, "response completed twice"
    assert dut_if.empty


@cocotb.test()
async def test_dword_response_flush_boundary(dut: Any) -> None:
    """A flush that kills a dword load drains its response; a surviving load completes."""
    dut_if, _ = await setup(dut)
    for cached in (False, True):
        for flush in ("full", "younger", "older"):
            await dut_if.reset_dut()
            model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
            address = (0x8000_0000 if cached else 0) + 0x7400
            await alloc_and_addr(dut_if, model, 4, address, size=MEM_SIZE_DOUBLE)
            dut_if.drive_sq_all_older_known(True)
            dut_if.drive_sq_forward(match=False, can_forward=False)
            request = await wait_for_mem_request(dut_if)
            assert request["en"]
            key = check_read(dut_if, model, request)
            await dut_if.step()
            await step_past_probe_verdict(dut_if, address)
            if flush == "full":
                dut_if.drive_flush_all()
                model.flush_all()
            else:
                dut_if.drive_partial_flush(
                    2 if flush == "younger" else 6, early_recovery=True
                )
            value = 0x9876_5432_10FE_DCBA
            partial = None if flush == "full" else (2 if flush == "younger" else 6, 0)
            drive_reply(dut_if, model, key, value, partial_flush=partial)
            await dut_if.step()
            dut_if.clear_mem_response()
            dut_if.clear_flush_all()
            dut_if.clear_partial_flush()
            result = await wait_for_fu_complete(dut_if)
            assert result.valid == model.get_fu_complete().valid
            if flush == "older":
                assert result == model.get_fu_complete()
                assert result.valid and result.tag == 4 and result.value == value
                await accept_fu_complete(dut_if)
            else:
                assert not result.valid, f"{flush} flush leaked a dword completion"
            for _ in range(5):
                await dut_if.step()
                assert not dut_if.read_fu_complete().valid


@cocotb.test()
async def test_lr_d_response_dma_invalidation(dut: Any) -> None:
    """DMA invalidation on LR.D response suppresses reservation, not its value."""
    from .lq_interface import LR_D

    dut_if, _ = await setup(dut)
    address = 0x8000_7800
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_alloc(1, size=MEM_SIZE_DOUBLE, is_lr=True, amo_op=LR_D)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(1, address)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    request = await wait_for_mem_request(dut_if)
    assert request["en"]
    await dut_if.step()
    dut.i_coh_inval_valid.value = 1
    dut.i_coh_inval_addr.value = address
    value = 0xABCD_EF01_2345_6789
    dut_if.drive_mem_response(value, cached=True)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut.i_coh_inval_valid.value = 0
    result = dut_if.read_fu_complete()
    assert result.valid and result.tag == 1 and result.value == value
    assert not bool(dut.o_reservation_valid.value)
    await accept_fu_complete(dut_if)
    for _ in range(5):
        await dut_if.step()
        assert not dut_if.read_fu_complete().valid
        assert not bool(dut.o_reservation_valid.value)


# ============================================================================
# FLW NaN-boxing
# ============================================================================
@cocotb.test()
async def test_flw_nan_boxing(dut: Any) -> None:
    """FLW: 32-bit value NaN-boxed to 64 bits on CDB."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(
        dut_if, model, rob_tag=15, address=0x7000, is_fp=True, size=MEM_SIZE_WORD
    )
    result = await complete_load_no_forward(
        dut_if, model, {0x7000: word_image(0x7000, 0x3F80_0000)}
    )

    assert result.valid
    expected = 0xFFFF_FFFF_3F80_0000
    assert result.value == expected, (
        f"Expected 0x{expected:016x}, got 0x{result.value:016x}"
    )


# ============================================================================
# Flush all
# ============================================================================
@cocotb.test()
async def test_flush_all(dut: Any) -> None:
    """Flush all entries, LQ empty."""
    dut_if, model = await setup(dut)

    for i in range(4):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 4

    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    assert dut_if.empty, "LQ should be empty after flush_all"
    assert dut_if.count == 0


# ============================================================================
# Flush-cycle SQ-check payload capture contract
# ============================================================================
@cocotb.test()
async def test_flush_cycle_sq_check_payload_capture_contract(dut: Any) -> None:
    """Full flush kills a coincident capture; partial flush blocks it.

    Full flush is absent from the early gate behind ``sq_check_payload_en``:
    the payload may toggle on the flush edge because the same edge resets all
    SQ-check controls and LQ-valid state. Partial flush is selective, so it
    must suppress the payload enable instead of relying on a bulk reset.
    """
    dut_if, _ = await setup(dut)

    full_flush_tag = 2
    full_flush_addr = 0x1234_5678

    dut_if.drive_alloc(rob_tag=full_flush_tag, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    # Prime the registered CAM look-ahead so the next-cycle address update is
    # a same-cycle SQ-check candidate.
    dut_if.drive_pre_issue(full_flush_tag)
    await dut_if.step()
    dut_if.clear_pre_issue()

    dut_if.drive_addr_update(full_flush_tag, full_flush_addr)
    dut_if.drive_flush_all()
    await Timer(1, unit="ns")

    assert bool(dut.issue_mem_found.value), "full-flush marker was not selected"
    assert int(dut.coherent_stage_take.value) == 0b1111, (
        "full flush must not gate any dead SQ-check payload write"
    )
    assert bool(dut.sq_check_payload_en.value)
    assert int(dut.sq_check_addr_next.value) == full_flush_addr

    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_flush_all()

    # The payload write happened, but full-flush reset priority makes it dead.
    assert int(dut.sq_check_addr_q.value) == full_flush_addr
    assert dut_if.empty, "full flush left a live LQ row"
    assert dut_if.count == 0
    assert not bool(dut.sq_check_pending.value)
    assert not bool(dut.sq_check_phase2.value)
    assert int(dut.sq_check_in_flight_mask.value) == 0
    assert not dut_if.read_sq_check()["valid"]
    assert not dut_if.read_mem_request()["en"]
    assert not dut_if.read_fu_complete().valid
    assert not bool(dut.o_mem_addr_valid.value)
    assert not dut_if.read_amo_mem_write()["en"]

    partial_flush_tag = 3
    partial_flush_addr = 0xCAFE_BA5C

    dut_if.drive_alloc(rob_tag=partial_flush_tag, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_pre_issue(partial_flush_tag)
    await dut_if.step()
    dut_if.clear_pre_issue()

    # With ROB head 0, flushing after tag 2 kills tag 3. Unlike full flush,
    # this selective flush must prevent the coincident candidate from ever
    # becoming staged.
    dut_if.drive_addr_update(partial_flush_tag, partial_flush_addr)
    dut_if.drive_partial_flush(flush_tag=2)
    await Timer(1, unit="ns")

    assert bool(dut.issue_mem_found.value), "partial-flush marker was not selected"
    assert int(dut.coherent_stage_take.value) == 0, "partial flush admitted a copy"
    assert not bool(dut.sq_check_payload_en.value), (
        "partial flush admitted an SQ-check payload capture"
    )

    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.clear_partial_flush()

    assert int(dut.sq_check_addr_q.value) == full_flush_addr, (
        "partial flush overwrote the prior dead payload with its marker"
    )
    assert dut_if.empty, "partial flush left its younger LQ row live"
    assert dut_if.count == 0
    assert not bool(dut.sq_check_pending.value)
    assert not bool(dut.sq_check_phase2.value)
    assert int(dut.sq_check_in_flight_mask.value) == 0

    # Observe one unflushed cycle as well: no delayed stage or external side
    # effect may escape after recovery deasserts.
    await dut_if.step()
    assert not dut_if.read_sq_check()["valid"]
    assert not dut_if.read_mem_request()["en"]
    assert not dut_if.read_fu_complete().valid
    assert not bool(dut.o_mem_addr_valid.value)
    assert not dut_if.read_amo_mem_write()["en"]


# ============================================================================
# Partial flush
# ============================================================================
@cocotb.test()
async def test_partial_flush(dut: Any) -> None:
    """Flush younger entries, older entries survive."""
    dut_if, model = await setup(dut)

    dut_if.drive_rob_head_tag(0)

    for i in range(4):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 4

    # Partial flush: invalidate entries younger than tag 1
    # (tags 2 and 3 should be flushed, tags 0 and 1 survive)
    dut_if.drive_partial_flush(flush_tag=1)
    model.partial_flush(1, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == 2, f"Expected count=2, got {dut_if.count}"


# ============================================================================
# Oldest first ordering
# ============================================================================
@cocotb.test()
async def test_oldest_first_ordering(dut: Any) -> None:
    """Multiple ready loads, oldest issues first."""
    dut_if, model = await setup(dut)

    for tag in [10, 11]:
        await alloc_and_addr(dut_if, model, rob_tag=tag, address=0x1000 + tag * 4)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    # The SQ check presents the oldest ready load (tag 10)
    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["rob_tag"] == 10, (
        f"Expected oldest tag=10, got {sq_check['rob_tag']}"
    )


# ============================================================================
# CDB back-pressure
# ============================================================================
@cocotb.test()
async def test_cdb_backpressure(dut: Any) -> None:
    """Staged completion remains asserted until the consumer accepts it."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=19, address=0x8000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Expected memory read before response"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(0x1234_5678)
    model.mem_response(0x1234_5678)
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result == model.get_fu_complete()
    assert result.valid, "Staged completion should appear once ready"
    assert result.value == 0x1234_5678

    # Without acceptance, the staged result must remain visible.
    await dut_if.step()
    held = dut_if.read_fu_complete()
    assert held == model.get_fu_complete()
    assert held.valid, "Completion should stay asserted until accepted"
    assert held.value == 0x1234_5678

    await accept_fu_complete(dut_if)
    assert not dut_if.read_fu_complete().valid, (
        "Completion should clear after acceptance"
    )


# ============================================================================
# Back-to-back loads
# ============================================================================
@cocotb.test()
async def test_back_to_back_loads(dut: Any) -> None:
    """Complete one load, immediately issue next."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=20, address=0xA000)
    await alloc_and_addr(dut_if, model, rob_tag=21, address=0xA004)

    result = await complete_load_no_forward(
        dut_if, model, {0xA000: word_image(0xA000, 0x1111_1111)}
    )
    assert result.valid and result.tag == 20

    # Clear SQ signals before stepping to avoid second load issuing prematurely
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()

    await dut_if.step()

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await Timer(1, unit="ns")

    sq_check = dut_if.read_sq_check()
    assert sq_check["valid"], "Second load should be ready"
    assert sq_check["rob_tag"] == 21
    result = await complete_warm_load(dut_if, model)
    assert result.tag == 21 and result.value == 0xEEEE_EEEE


# ============================================================================
# Empty SQ skips the SQ query round-trip
# ============================================================================
@cocotb.test()
async def test_empty_sq_skips_disambiguation_query(dut: Any) -> None:
    """When the SQ is empty, a staged load should issue without an SQ query."""
    dut_if, model = await setup(dut)

    await alloc_and_addr(dut_if, model, rob_tag=22, address=0xA100)

    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()

    await Timer(1, unit="ns")
    assert not dut_if.read_sq_check()["valid"], "Empty SQ should skip the SQ query"

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], (
        "Load should issue once the staged empty-SQ candidate reaches phase 2"
    )
    assert mem_req["addr"] == 0xA100
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()
    drive_reply(dut_if, model, key, word_image(0xA100, 0x1234_5678))
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.drive_sq_empty(False)

    result = await wait_for_fu_complete(dut_if)
    assert result == model.get_fu_complete()
    assert result.valid, "Load should complete after the memory response"
    assert result.tag == 22
    assert result.value == 0x1234_5678

    await accept_fu_complete(dut_if)


# ============================================================================
# Constrained random
# ============================================================================
async def random_loads(dut_if: LQInterface, model: LQModel, base: int) -> None:
    """Exercise one memory tier with independently delayed reads and CDB grants."""
    rng = random.Random(cocotb.RANDOM_SEED + base)
    cycles = 1800
    # Each generation gets a cold dword. Shuffling the aligned offsets in
    # rounds keeps narrow loads and the upper lane reachable for every seed.
    lanes = [(size, offset) for size in range(4) for offset in range(0, 8, 1 << size)]
    choices: list[tuple[int, int]] = []
    memory: dict[int, int] = {}
    pending_address: tuple[int, int] | None = None
    # Keep generation numbers in dispatch order even when cached replies
    # reorder. ROB head skips retired generations and never laps live ones.
    live: dict[int, int] = {}
    killed: set[int] = set()
    completed: dict[int, FuComplete] = {}
    due: dict[int, int] = {}
    launched: dict[int, int] = {}
    offsets: set[tuple[int, int]] = set()
    latencies: set[int] = set()
    held: set[int] = set()
    stall = 0
    flushed_live_read = False
    reordered = False
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    for cycle in range(cycles + 160):
        draining = cycle >= cycles
        generation = model.next_generation
        oldest = next(iter(live), generation)
        head = oldest % 32
        dut_if.drive_rob_head_tag(head)
        model.rob_head_tag = head
        # Decide all inputs from the independent ledger before sampling outputs.
        flush = not draining and rng.random() < 0.035
        accept = (
            model.cdb_stage.valid and not flush and (draining or rng.random() < 0.55)
        )
        busy = FAST in due or (not draining and rng.random() < 0.22)
        dut_if.drive_mem_bus_busy(busy)
        dut_if.drive_result_accepted(accept)
        if flush:
            dut_if.drive_flush_all()
        if pending_address is not None and not flush:
            dut_if.drive_addr_update(*pending_address)
        dispatch = (
            not draining
            and not flush
            and not model.full
            and generation - oldest < 24
            and rng.random() < 0.6
        )
        if dispatch:
            if not choices:
                choices = lanes.copy()
                rng.shuffle(choices)
            size, offset = choices.pop()
            fp = size != MEM_SIZE_BYTE and rng.random() < 0.2
            signed = not fp and size != MEM_SIZE_DOUBLE and rng.choice((True, False))
            tag = generation % 32
            dut_if.drive_alloc(tag, is_fp=fp, size=size, sign_ext=signed)
            address = base + 8 * generation + offset
            low = rng.getrandbits(32)
            high = low ^ rng.randint(1, MASK32)
            memory[address & ~7] = (high << 32) | low

        ready = [key for key, deadline in due.items() if deadline <= cycle]
        response = rng.choice(ready) if ready else None
        if response is not None:
            read = model.reads[response]
            beat = memory[read.entry.address & ~7]
            dut_if.drive_mem_response(
                beat, cached=response != FAST, slot=max(0, response)
            )
            latencies.add(cycle - launched[read.entry.generation])
            reordered |= (
                any(
                    o.entry.generation < read.entry.generation and not o.drop
                    for o in model.reads.values()
                )
                and not read.drop
            )

        await Timer(1, unit="ns")
        context = (base, cycle, head, live)
        assert (dut_if.count, dut_if.empty, dut_if.full, dut_if.full_for_2) == (
            model.count,
            model.empty,
            model.full,
            model.count >= LQ_DEPTH - 1,
        ), context
        assert dut_if.mem_outstanding == any(
            key != FAST or not owner.drop for key, owner in model.reads.items()
        ), context
        actual = dut_if.read_fu_complete()
        expected = model.cdb_stage
        assert actual.valid == expected.valid, (context, expected, actual)
        if expected.valid:
            assert actual == expected, (context, expected, actual)
        req = dut_if.read_mem_request()
        if req["en"]:
            assert not busy and not flush, (context, req)
            key = check_read(dut_if, model, req, head)
            entry = model.reads[key].entry
            assert entry.generation in live and entry.generation not in launched
            launched[entry.generation] = cycle
            offsets.add((entry.size, entry.address & 7))
            due[key] = cycle + rng.randint(3 if base >= CACHED_BASE else 1, 11)
        if response is not None:
            expected_fill = not flush and not model.reads[response].drop
            assert bool(dut_if.dut.o_l0_fill.value) == expected_fill, (
                context,
                response,
                expected_fill,
            )

        if flush:
            flushed_live_read |= any(not owner.drop for owner in model.reads.values())
            killed.update(live)
            live.clear()
            pending_address = None
            model.flush_all()
            stall = 0
        else:
            if accept:
                owner_id = model.cdb_generation
                assert owner_id is not None and owner_id not in completed
                assert live.pop(owner_id) == actual.tag
                completed[owner_id] = actual
                model.free_cdb_entry()
                held.add(stall)
                stall = 0
            elif expected.valid:
                stall += 1
            # Buffered results arbitrate before a same-edge response bypass.
            model.get_fu_complete()
            if pending_address is not None:
                model.addr_update(*pending_address)
                pending_address = None
            if dispatch:
                assert model.alloc(tag, fp, size, signed)
                live[generation] = tag
                pending_address = tag, address
        if response is not None:
            del due[response]
            model.mem_response(beat, key=response)
            model.get_fu_complete()

        await dut_if.step()
        dut_if.clear_mem_response()
        dut_if.clear_result_accepted()
        dut_if.clear_alloc()
        dut_if.clear_addr_update()
        dut_if.clear_flush_all()

    assert not live and not due and not model.reads and not model.cdb_stage.valid
    assert (
        dut_if.empty
        and not dut_if.mem_outstanding
        and not dut_if.read_fu_complete().valid
    )
    assert completed.keys().isdisjoint(killed)
    assert completed.keys() | killed == set(range(model.next_generation))
    assert completed and completed.keys() <= launched.keys()
    assert offsets == set(lanes) and flushed_live_read
    assert len(latencies) >= 5 and min(latencies) <= 3 and max(latencies) >= 9, (
        latencies
    )
    assert {0, 1} <= held and max(held) >= 3, held
    assert base < CACHED_BASE or reordered
    cocotb.log.info(
        "base=%x completed=%d killed=%d delays=%s stalls=%s",
        base,
        len(completed),
        len(killed),
        sorted(latencies),
        sorted(held),
    )


@cocotb.test()
async def test_constrained_random(dut: Any) -> None:
    """Check cold fast and cached loads through stalls, flushes and final drain."""
    dut_if, model = await setup(dut)
    await random_loads(dut_if, model, 0x1000)
    await dut_if.reset_dut()
    model.reset()
    await random_loads(dut_if, model, CACHED_BASE + 0x1000)


@cocotb.test()
async def test_flush_reuses_slot_and_tag_before_response(dut: Any) -> None:
    """The killed generation still owns its reply through immediate slot reuse."""
    dut_if, model = await setup(dut)
    for full in (False, True):
        for base in (0x1800, CACHED_BASE + 0x1800):
            await dut_if.reset_dut()
            model.reset()
            dut_if.drive_sq_empty(True)
            dut_if.drive_sq_all_older_known(True)
            if not full:
                # Seven surviving, unresolved loads leave exactly one hole.
                for tag in range(LQ_DEPTH - 1):
                    dut_if.drive_alloc(tag)
                    assert model.alloc(tag, False, MEM_SIZE_WORD, False)
                    await dut_if.step()
                    dut_if.clear_alloc()
            await alloc_and_addr(dut_if, model, 8, base)
            key = check_read(dut_if, model, await wait_for_mem_request(dut_if))
            old = model.reads[key].entry
            slot = model.entries.index(old)
            await dut_if.step()
            await step_past_probe_verdict(dut_if, base)
            if full:
                dut_if.drive_flush_all()
                model.flush_all()
            else:
                dut_if.drive_partial_flush(7)
                model.partial_flush(7, 0)
            await dut_if.step()
            dut_if.clear_flush_all()
            dut_if.clear_partial_flush()
            assert model.reads[key].drop
            assert dut_if.count == model.count
            replacement = base + 12
            await alloc_and_addr(dut_if, model, 8, replacement)
            assert (
                model.entries[slot].valid
                and model.entries[slot].generation != old.generation
            )
            assert dut_if.count == model.count
            if key == FAST:
                # The untagged bus cannot carry another read until the drop.
                assert not dut_if.read_mem_request()["en"]
            else:
                new_key = check_read(dut_if, model, await wait_for_mem_request(dut_if))
                assert new_key != key
                await dut_if.step()
                await step_past_probe_verdict(dut_if, replacement)
            drive_reply(dut_if, model, key, 0x5555_0000_FFFF_AAAA)
            await Timer(1, unit="ns")
            assert not int(dut.accept_mem_response.value)
            assert not dut_if.read_fu_complete().valid and not bool(dut.o_l0_fill.value)
            await dut_if.step()
            dut_if.clear_mem_response()
            assert not int(dut.lq_data_valid.value)
            assert not dut_if.read_fu_complete().valid and dut_if.count == model.count
            fresh = 0xA1B2_C3D4_0123_4567
            if key == FAST:
                result = await complete_load_no_forward(
                    dut_if, model, {replacement & ~7: fresh}
                )
            else:
                drive_reply(dut_if, model, new_key, fresh)
                await dut_if.step()
                dut_if.clear_mem_response()
                result = await checked_completion(dut_if, model)
            assert result.tag == 8 and result.value == 0xA1B2_C3D4
            assert not model.reads and not dut_if.mem_outstanding
            for _ in range(3):
                assert (
                    dut_if.count == model.count and not dut_if.read_fu_complete().valid
                )
                assert not dut_if.read_mem_request()["en"]
                await dut_if.step()
            # Squash any unresolved placeholders.
            model.flush_all()
            dut_if.drive_flush_all()
            await dut_if.step()
            dut_if.clear_flush_all()
            assert dut_if.empty


# ============================================================================
# Stale response after partial flush
# ============================================================================
@cocotb.test()
async def test_stale_response_after_partial_flush(dut: Any) -> None:
    """Partial flush of in-flight load, late mem response is discarded."""
    dut_if, model = await setup(dut)

    dut_if.drive_rob_head_tag(0)

    await alloc_and_addr(dut_if, model, rob_tag=5, address=0x1000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Should issue to memory"
    check_read(dut_if, model, mem_req)
    await dut_if.step()
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()

    # Partial flush: tag 5 is younger than tag 2 (relative to head 0)
    dut_if.drive_partial_flush(flush_tag=2)
    model.partial_flush(2, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == 0, f"Tag 5 should be flushed, count={dut_if.count}"
    assert not dut_if.mem_outstanding, "Killed response owner remained live after flush"
    assert model.mem_outstanding, "Model should keep mem_outstanding (drain)"

    # The late memory response is drained, not completed
    dut_if.drive_mem_response(0xDEAD_BEEF)
    model.mem_response(0xDEAD_BEEF)
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_fill.value), "Late stale response refilled L0"
    assert not dut_if.read_fu_complete().valid, (
        "Late stale response completed a killed load"
    )
    await dut_if.step()
    dut_if.clear_mem_response()

    assert not dut_if.mem_outstanding
    assert not model.mem_outstanding, "mem_outstanding should be cleared after drain"
    assert dut_if.count == 0, "No valid entries after drain"  # type: ignore[unreachable]

    # Allocation works again: no stale state remains
    dut_if.drive_alloc(rob_tag=10, size=MEM_SIZE_WORD)
    model.alloc(10, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 1, "Should be able to allocate after drain"


# ============================================================================
# Partial-flush-coincident response warms L0 but is still discarded
# ============================================================================
@cocotb.test()
async def test_partial_flush_coincident_response_fills_l0_only(dut: Any) -> None:
    """A killed load's coincident ordinary response may fill L0, not complete.

    The branch-recovery flush does not change architectural memory, so an
    ordinary non-MMIO response remains a valid cache image. The killed load
    must still leave the LQ without an FU completion.
    """
    dut_if, model = await setup(dut)

    addr = 0x1800
    returned_word = 0xD15C_A11E

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(True)
    await alloc_and_addr(dut_if, model, rob_tag=5, address=addr)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Expected the soon-to-be-flushed load to issue"
    assert mem_req["addr"] == addr
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    # Tag 5 is younger than the tag-2 flush boundary. Present its response in
    # the same cycle as the flush: the cache fill pulse must fire, while the
    # LQ response-accept path remains suppressed.
    dut_if.drive_partial_flush(flush_tag=2, early_recovery=True)
    drive_reply(
        dut_if, model, FAST, word_image(addr, returned_word), partial_flush=(2, 0)
    )
    await Timer(1, unit="ns")
    assert bool(dut.o_l0_fill.value), (
        "Safe ordinary response did not fill L0 on the coincident partial flush"
    )
    assert not dut_if.read_fu_complete().valid, (
        "Killed load completed while its response was being drained"
    )

    await dut_if.step()
    dut_if.clear_partial_flush()
    dut_if.clear_mem_response()
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()

    assert dut_if.empty, "Partial flush did not remove the killed load"
    assert dut_if.count == 0
    assert not (await wait_for_fu_complete(dut_if, max_cycles=2)).valid, (
        "Drained response produced a delayed FU completion"
    )

    # A later architectural load to the same word must consume the retained
    # memory image from L0 without issuing another memory request.
    await alloc_and_addr(dut_if, model, rob_tag=6, address=addr)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid and result.tag == 6
    assert result.value == returned_word


# ============================================================================
# Tail reclamation after partial flush
# ============================================================================
@cocotb.test()
async def test_tail_reclamation_after_partial_flush(dut: Any) -> None:
    """After partial flush, LQ not falsely full, can allocate."""
    dut_if, model = await setup(dut)

    dut_if.drive_rob_head_tag(0)

    # Fill all 8 entries with tags 0-7
    for i in range(LQ_DEPTH):
        dut_if.drive_alloc(rob_tag=i, size=MEM_SIZE_WORD)
        model.alloc(i, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.full, "LQ should be full"

    # Partial flush: invalidate tags 4-7 (younger than tag 3)
    dut_if.drive_partial_flush(flush_tag=3)
    model.partial_flush(3, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == 4, f"Expected 4 valid entries, got {dut_if.count}"
    assert not dut_if.full, (
        "LQ should NOT be full after partial flush with tail reclamation"
    )

    dut_if.drive_alloc(rob_tag=20, size=MEM_SIZE_WORD)  # type: ignore[unreachable]
    model.alloc(20, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 5, f"Expected 5 after allocation, got {dut_if.count}"


# ============================================================================
# Non-contiguous hole reuse without immediate tail compaction
# ============================================================================
@cocotb.test()
async def test_tail_retraction_non_contiguous_hole(dut: Any) -> None:
    """Sparse allocation reuses holes even though partial flush leaves tail stale.

    Allocate out-of-ROB-order so that a partial flush creates the pattern:
      idx 0(V) 1(V) 2(INVALID) 3(V) 4(INVALID) 5(INVALID)
    The queue should not report full after reusing four free holes, and the
    fifth new allocation should consume the last remaining hole.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(0)

    # Allocate 6 entries with tags that create a hole after flush.
    # Tags 5, 6, 7 are younger than flush_tag=4, tags 0, 1, 2 are not.
    for tag in [0, 1, 5, 2, 6, 7]:
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        model.alloc(tag, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    assert dut_if.count == 6, f"Expected 6 entries, got {dut_if.count}"

    # Partial flush: tags 5, 6, 7 are younger than 4 (relative to head 0)
    # Post-flush: idx 0(V:tag0) 1(V:tag1) 2(I:tag5) 3(V:tag2) 4(I:tag6) 5(I:tag7)
    dut_if.drive_partial_flush(flush_tag=4)
    model.partial_flush(4, 0)
    await dut_if.step()
    dut_if.clear_partial_flush()

    assert dut_if.count == 3, f"Expected 3 valid entries, got {dut_if.count}"
    assert not dut_if.full, "LQ should not be full after partial flush"

    # Four allocations should reuse four of the five free holes, but the queue
    # should not report full until the final free slot is consumed.
    for i in range(4):
        dut_if.drive_alloc(rob_tag=10 + i, size=MEM_SIZE_WORD)
        model.alloc(10 + i, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()

    count = dut_if.count
    assert count == 7, f"Expected 7 valid entries (with hole), got {count}"
    assert model.count == 7, f"Model count must match DUT (got {model.count})"
    assert not dut_if.full, "LQ should not be full while one free hole remains"
    assert not model.full, "Model should not be full while one free hole remains"

    dut_if.drive_alloc(rob_tag=14, size=MEM_SIZE_WORD)
    model.alloc(14, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    assert dut_if.count == 8, f"Expected 8 valid entries, got {dut_if.count}"
    assert model.count == 8, f"Model count must match DUT (got {model.count})"


# ============================================================================
# L0 cache hit delivers data after SQ disambiguation
# ============================================================================
@cocotb.test()
async def test_cache_hit_bypasses_memory(dut: Any) -> None:
    """A repeated load must use the line installed by the previous read."""
    dut_if, model = await setup(dut)

    # First load: fill the cache via memory
    await alloc_and_addr(dut_if, model, rob_tag=1, address=0x2000)
    result = await complete_load_no_forward(
        dut_if, model, {0x2000: word_image(0x2000, 0xAAAA_BBBB)}
    )
    assert result.valid and result.tag == 1
    assert result.value == 0xAAAA_BBBB

    await dut_if.step()

    # Second load at the same address should hit L0 after SQ disambiguation
    await alloc_and_addr(dut_if, model, rob_tag=2, address=0x2000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    result = await complete_warm_load(dut_if, model)
    assert result.valid, "Second load should complete from cache"
    assert result.tag == 2
    assert result.value == 0xAAAA_BBBB, f"Expected 0xAAAABBBB, got 0x{result.value:x}"
    assert not dut_if.read_mem_request()["en"], "Fast-path cache hit should skip memory"


@cocotb.test()
async def test_cache_hit_blocked_while_mem_bus_busy(dut: Any) -> None:
    """A warm L0 hit must wait while a store or AMO write holds the memory port.

    The write can hold the port before its L0 invalidation takes effect, so a
    load that has passed the SQ check must not complete from the L0 while
    i_mem_bus_busy is high.
    """
    dut_if, model = await setup(dut)

    addr = 0x8000_0040
    stale_word = 0x1122_3344

    # Fill L0 with the old value.
    dut_if.drive_sq_empty(True)
    await alloc_and_addr(dut_if, model, rob_tag=1, address=addr)
    result = await complete_load_no_forward(
        dut_if, model, {addr: word_image(addr, stale_word)}
    )
    assert result.valid and result.value == stale_word
    await dut_if.step()

    # Capture another load to the same warm line. Keep SQ non-empty so the
    # candidate reaches phase 2 through the SQ-check response path,
    # matching an older-store drain window.
    dut_if.drive_sq_empty(False)
    await alloc_and_addr(dut_if, model, rob_tag=2, address=addr)

    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["valid"], "Expected LQ to present SQ check"
    assert sq_check["addr"] == addr

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await dut_if.step()

    dut_if.drive_mem_bus_busy(True)
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_hit.value), "L0 fast path fired while memory bus was busy"
    assert not dut_if.read_fu_complete().valid, (
        "Load completed from stale L0 during SQ write"
    )
    assert not dut_if.read_mem_request()["en"], (
        "Busy memory bus should block memory issue"
    )

    await dut_if.step()
    assert not (await wait_for_fu_complete(dut_if, max_cycles=1)).valid

    dut_if.drive_mem_bus_busy(False)
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()


@cocotb.test()
async def test_cache_hit_blocked_until_delayed_store_invalidation(dut: Any) -> None:
    """A store launch invalidates the L0 line before a younger load can hit stale data.

    The core holds i_mem_bus_busy through the write via i_slow_write_inflight.
    This test drops busy after launch to check that invalidation alone
    forces a miss during the remaining write latency.
    """
    dut_if, model = await setup(dut)

    addr = 0x8000_0080
    stale_word = 0xCAFE_BABE
    fresh_word = 0x0BAD_F00D

    # Fill L0 with the old value.
    dut_if.drive_sq_empty(True)
    await alloc_and_addr(dut_if, model, rob_tag=1, address=addr)
    result = await complete_load_no_forward(
        dut_if, model, {addr: word_image(addr, stale_word)}
    )
    assert result.valid and result.value == stale_word
    await dut_if.step()

    # Capture another load to the same warm line through the SQ-check path so
    # it models a younger load behind a draining store.
    dut_if.drive_sq_empty(False)
    await alloc_and_addr(dut_if, model, rob_tag=2, address=addr)

    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["valid"], "Expected LQ to present SQ check"
    assert sq_check["addr"] == addr

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await dut_if.step()

    # Store launch: busy and same-cycle L0 invalidation both suppress hits.
    dut_if.drive_mem_bus_busy(True)
    dut_if.drive_cache_invalidate(addr)
    model.invalidate(addr)
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_hit.value), (
        "L0 fast path fired while SQ write owned the bus"
    )
    assert not dut_if.read_fu_complete().valid, (
        "Load completed from stale L0 during SQ write"
    )
    assert not dut_if.read_mem_request()["en"], (
        "Busy memory bus should block memory issue"
    )
    await dut_if.step()
    dut_if.clear_cache_invalidate()

    # Drop busy before the modeled write completes. Launch invalidation alone
    # must prevent a stale hit.
    dut_if.drive_mem_bus_busy(False)
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_hit.value), (
        "L0 fast path fired in the write-flight gap despite the launch-time "
        "invalidation"
    )
    assert not dut_if.read_fu_complete().valid, (
        "Load completed from stale L0 in the write-flight gap"
    )
    mem_req = dut_if.read_mem_request()
    if not mem_req["en"]:
        await dut_if.step()
        mem_req = await wait_for_mem_request(dut_if, max_cycles=3)
    assert mem_req["en"], "Load should issue to memory after the launch invalidation"
    assert mem_req["addr"] == addr
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()

    drive_reply(dut_if, model, key, word_image(addr, fresh_word))
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "Load should complete after fetching fresh memory data"
    assert result.tag == 2
    assert result.value == fresh_word, (
        f"Expected fresh value 0x{fresh_word:x}, got 0x{result.value:x}"
    )

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


@cocotb.test()
async def test_cached_response_after_invalidate_does_not_refill_l0(dut: Any) -> None:
    """A cached-tier response must not fill L0 after a store hit its dword in flight.

    An older store to the other word of the same dword does not conflict with
    the load, so the load can launch before the store drains, and its beat may
    then hold the pre-store word. The response still completes the load but
    must not fill L0, or a younger load could hit stale data.
    """
    dut_if, model = await setup(dut)

    addr = 0x8000_0200
    stale_word = 0x1122_3344
    fresh_word = 0x5566_7788

    dut_if.drive_sq_empty(True)

    # Launch a cached-region load and leave its response delayed.
    await alloc_and_addr(dut_if, model, rob_tag=1, address=addr)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Expected first cached load to issue"
    assert mem_req["addr"] == addr
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()

    # A store write invalidates the load's dword while its read is in flight.
    dut_if.drive_cache_invalidate(addr)
    model.invalidate(addr)
    await dut_if.step()
    dut_if.clear_cache_invalidate()

    # The load still completes with the value its read returned.
    await dut_if.step()
    drive_reply(dut_if, model, key, word_image(addr, stale_word))
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "Delayed cached load should still complete"
    assert result.tag == 1
    assert result.value == stale_word
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()

    # A later load to the same word must miss L0 and fetch the post-store value.
    await alloc_and_addr(dut_if, model, rob_tag=2, address=addr)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await Timer(1, unit="ns")

    assert not bool(dut.o_l0_hit.value), (
        "Stale cached response refilled L0 after invalidation"
    )
    mem_req = await wait_for_mem_request(dut_if, max_cycles=4)
    assert mem_req["en"], "Later load should miss L0 and issue to memory"
    assert mem_req["addr"] == addr
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()

    drive_reply(dut_if, model, key, word_image(addr, fresh_word))
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "Later load should complete from memory"
    assert result.tag == 2
    assert result.value == fresh_word

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


@cocotb.test()
async def test_cached_response_during_flush_all_does_not_refill_l0(dut: Any) -> None:
    """A cached-tier response coincident with flush_all must be drained only."""
    dut_if, model = await setup(dut)

    addr = 0x8000_0300
    stale_word = 0x0000_0CC0
    fresh_word = 0xA5A5_5A5A

    dut_if.drive_sq_empty(True)

    # Launch a cached-region load and delay its response until full flush.
    await alloc_and_addr(dut_if, model, rob_tag=1, address=addr)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Expected cached load to issue"
    assert mem_req["addr"] == addr
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()

    # The response arrives in the same cycle as trap/MRET-style full flush.
    # It must not complete the killed load and must not refill the persistent L0.
    dut_if.drive_flush_all()
    model.flush_all()
    drive_reply(dut_if, model, key, word_image(addr, stale_word))
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_fill.value), "Full-flush response filled L0"
    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.clear_mem_response()

    assert dut_if.empty, "Full flush should clear the LQ"
    assert not (await wait_for_fu_complete(dut_if, max_cycles=1)).valid

    # A later load to the same word must miss L0 and fetch the fresh value.
    await alloc_and_addr(dut_if, model, rob_tag=2, address=addr)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await Timer(1, unit="ns")

    assert not bool(dut.o_l0_hit.value), "Flushed response left a stale L0 hit"
    mem_req = await wait_for_mem_request(dut_if, max_cycles=4)
    assert mem_req["en"], "Later load should miss L0 and issue to memory"
    assert mem_req["addr"] == addr
    key = check_read(dut_if, model, mem_req)
    await dut_if.step()

    drive_reply(dut_if, model, key, word_image(addr, fresh_word))
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "Later load should complete from memory"
    assert result.tag == 2
    assert result.value == fresh_word

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


# ============================================================================
# Cache miss fills cache, subsequent hit
# ============================================================================
@cocotb.test()
async def test_cache_miss_fills_cache(dut: Any) -> None:
    """A load that misses fills the L0, and a later load to it hits."""
    dut_if, model = await setup(dut)

    # First load at 0x3000 misses the cold cache and goes to memory
    await alloc_and_addr(dut_if, model, rob_tag=3, address=0x3000)
    result = await complete_load_no_forward(
        dut_if, model, {0x3000: word_image(0x3000, 0x1234_5678)}
    )
    assert result.valid and result.value == 0x1234_5678
    await dut_if.step()

    # Second load at 0x3000 should hit the cache after SQ disambiguation
    await alloc_and_addr(dut_if, model, rob_tag=4, address=0x3000)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    result = await complete_warm_load(dut_if, model)
    assert result.valid, "Second load should complete after warm-cache lookup"
    assert result.tag == 4
    assert result.value == 0x1234_5678


# ============================================================================
# Warm-cache LBU uses the fast path
# ============================================================================
@cocotb.test()
async def test_cache_hit_lbu_uses_fast_path(dut: Any) -> None:
    """Warm-cache LBU should complete without issuing a memory read."""
    dut_if, model = await setup(dut)

    base_addr = 0x2400
    raw_word = 0x80FE_AA55

    await alloc_and_addr(dut_if, model, rob_tag=5, address=base_addr)
    result = await complete_load_no_forward(
        dut_if, model, {base_addr: word_image(base_addr, raw_word)}
    )
    assert result.valid and result.value == raw_word
    await dut_if.step()

    await alloc_and_addr(
        dut_if,
        model,
        rob_tag=6,
        address=base_addr + 1,
        size=MEM_SIZE_BYTE,
        sign_ext=False,
    )

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid, "Warm-cache LBU should complete"
    assert result.tag == 6
    assert result.value == 0xAA


# ============================================================================
# Warm-cache LH/LHU use the fast path
# ============================================================================
@cocotb.test()
async def test_cache_hit_halfword_uses_fast_path(dut: Any) -> None:
    """Warm-cache LH and LHU should complete without issuing a memory read."""
    dut_if, model = await setup(dut)

    base_addr = 0x2800
    raw_word = 0x8001_7F22

    await alloc_and_addr(dut_if, model, rob_tag=7, address=base_addr)
    result = await complete_load_no_forward(
        dut_if, model, {base_addr: word_image(base_addr, raw_word)}
    )
    assert result.valid and result.value == raw_word
    await dut_if.step()

    await alloc_and_addr(
        dut_if,
        model,
        rob_tag=0,
        address=base_addr + 2,
        size=MEM_SIZE_HALF,
        sign_ext=True,
    )

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid, "Warm-cache LH should complete"
    assert result.tag == 0
    assert result.value == sign_extend_to_xlen(0x8001, 16)
    await dut_if.step()

    await alloc_and_addr(
        dut_if,
        model,
        rob_tag=1,
        address=base_addr + 2,
        size=MEM_SIZE_HALF,
        sign_ext=False,
    )

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid, "Warm-cache LHU should complete"
    assert result.tag == 1
    assert result.value == 0x8001


# ============================================================================
# MMIO address always misses cache
# ============================================================================
@cocotb.test()
async def test_cache_mmio_bypass(dut: Any) -> None:
    """An MMIO load at the ROB head reads memory; the L0 never serves MMIO."""
    dut_if, model = await setup(dut)

    # MMIO quadrant: addr[31:30] == 2'b01
    mmio_addr = 0x4000_0000

    await alloc_and_addr(dut_if, model, rob_tag=5, address=mmio_addr, is_mmio=True)

    # Set ROB head to tag 5 (MMIO loads must be at head)
    dut_if.drive_rob_head_tag(5)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)

    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "MMIO load should issue to memory, not cache"


# ============================================================================
# FLD fills both cache words, subsequent LW hits correct addresses
# ============================================================================
@cocotb.test()
async def test_fld_cache_fill_both_words(dut: Any) -> None:
    """FLD fills its dword L0 line; later LW loads hit either word of it."""
    dut_if, model = await setup(dut)

    base_addr = 0x2000
    low_word = 0xAAAA_BBBB
    high_word = 0xCCCC_DDDD
    fld_beat = (high_word << 32) | low_word

    # -- FLD at base_addr: single-beat memory completion fills the line --
    await alloc_and_addr(
        dut_if, model, rob_tag=1, address=base_addr, is_fp=True, size=MEM_SIZE_DOUBLE
    )

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "FLD should issue"
    assert mem_req["addr"] == base_addr
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(fld_beat)
    model.mem_response(fld_beat)
    await dut_if.step()
    dut_if.clear_mem_response()

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "FLD CDB should be valid"
    assert result.tag == 1
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)

    # -- LW at base_addr: should hit L0 cache with low_word --
    await alloc_and_addr(dut_if, model, rob_tag=2, address=base_addr)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid, "LW at base_addr should complete"
    assert result.tag == 2
    assert result.value == low_word, (
        f"LW at base_addr: expected 0x{low_word:08x}, got 0x{result.value:08x} "
        "(dword L0 line served the wrong word?)"
    )

    # -- LW at base_addr + 4: should hit L0 cache with high_word --
    await alloc_and_addr(dut_if, model, rob_tag=3, address=base_addr + 4)

    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    result = await complete_warm_load(dut_if, model)
    assert result.valid, "LW at base_addr+4 should complete"
    assert result.tag == 3
    assert result.value == high_word, (
        f"LW at base_addr+4: expected 0x{high_word:08x}, got 0x{result.value:08x}"
    )


# ============================================================================
# MMIO load blocks SQ forwarding even when SQ says can_forward
# ============================================================================
@cocotb.test()
async def test_mmio_load_blocks_sq_forward(dut: Any) -> None:
    """MMIO cannot use SQ forwarding and waits for a matching store to drain.

    With ENABLE_SQ_FORWARD_FAST_PATH=1 this checks sq_do_forward's MMIO
    filter; with forwarding disabled it checks only the stall.
    """
    dut_if, model = await setup(dut)

    mmio_addr = 0x4000_0000

    await alloc_and_addr(dut_if, model, rob_tag=5, address=mmio_addr, is_mmio=True)

    # MMIO loads require rob_tag == head_tag to issue
    dut_if.drive_rob_head_tag(5)

    # SQ says: all older known, can_forward=True (would forward for non-MMIO)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=True, can_forward=True, data=0xBADD_A7A0)

    # SQ check should be valid (MMIO at head can disambiguate)
    sq_check = await wait_for_sq_check(dut_if)
    assert sq_check["valid"], "MMIO load at head should check SQ"

    # A matching store blocks both forwarding and memory issue for MMIO.
    for _ in range(6):
        await Timer(1, unit="ns")
        assert not dut_if.read_mem_request()["en"], (
            "MMIO load with SQ match should stall, not issue to memory"
        )
        assert not dut_if.read_fu_complete().valid, (
            "MMIO load completed from forwarded store data"
        )
        await dut_if.step()

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()


# ============================================================================
# LR waits for ROB head
# ============================================================================
@cocotb.test()
async def test_lr_waits_for_rob_head(dut: Any) -> None:
    """LR entry doesn't issue until rob_tag matches ROB head tag."""
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(5, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=5, address=0x1000)
    model.addr_update(5, 0x1000)
    await dut_if.step()
    dut_if.clear_addr_update()

    # ROB head at tag 3, not the LR's tag: the LR must not issue
    dut_if.drive_rob_head_tag(3)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    mem_req = dut_if.read_mem_request()
    assert not mem_req["en"], "LR should not issue when not at ROB head"

    # Head at the LR's tag: the LR issues
    dut_if.drive_rob_head_tag(5)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue when at ROB head"


# ============================================================================
# LR waits for committed stores to drain
# ============================================================================
@cocotb.test()
async def test_lr_waits_for_sq_committed_empty(dut: Any) -> None:
    """A head LR doesn't issue until no committed store is left to write.

    A store older than the LR, to the other word of its dword, does not
    overlap the LR, and its write would cancel a reservation set before it.
    """
    dut_if, model = await setup(dut)

    dut_if.drive_alloc(rob_tag=5, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(5, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=5, address=0x1000)
    model.addr_update(5, 0x1000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(5)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(False)

    await Timer(1, unit="ns")
    for _ in range(6):
        assert not dut_if.read_mem_request()["en"], (
            "LR should not issue while committed stores remain"
        )
        await dut_if.step()

    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue once committed stores drain"
    assert mem_req["addr"] == 0x1000


# ============================================================================
# LR sets reservation
# ============================================================================
@cocotb.test()
async def test_lr_sets_reservation(dut: Any) -> None:
    """After LR memory response, o_reservation_valid=1."""
    dut_if, model = await setup(dut)

    assert not dut_if.read_reservation_valid(), (
        "Reservation should be invalid after reset"
    )

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(0, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x2000)
    model.addr_update(0, 0x2000)
    await dut_if.step()
    dut_if.clear_addr_update()

    # Issue LR (at ROB head)
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(0xDEADBEEF)
    model.mem_response(0xDEADBEEF)
    await dut_if.step()
    dut_if.clear_mem_response()

    await Timer(1, unit="ns")
    assert dut_if.read_reservation_valid(), "Reservation should be valid after LR"
    assert dut_if.read_reservation_addr() == 0x2000, "Reservation addr should match"
    result = await checked_completion(dut_if, model)
    assert result.value == 0xFFFF_FFFF_DEAD_BEEF


@cocotb.test()
async def test_lr_replaces_previous_reservation(dut: Any) -> None:
    """A second LR supersedes the first even if a snoop cuts the new LR."""
    dut_if, model = await setup(dut)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_committed_empty(True)
    first = CACHED_BASE + 0x3804
    second = CACHED_BASE + 0x3880
    beat = 0x8F01_2345_DEAD_BEEF
    # Use distinct sectors so the cut cannot clear the old reservation.
    for tag, (size, address, cut) in enumerate(
        (
            (MEM_SIZE_WORD, first, False),
            (MEM_SIZE_DOUBLE, second, False),
            (MEM_SIZE_WORD, first, True),
            (MEM_SIZE_WORD, first, False),
            (MEM_SIZE_DOUBLE, second, True),
        )
    ):
        dut_if.drive_rob_head_tag(tag)
        dut_if.drive_alloc(tag, size=size, is_lr=True)
        assert model.alloc(tag, False, size, size == MEM_SIZE_WORD, is_lr=True)
        await dut_if.step()
        dut_if.clear_alloc()
        dut_if.drive_addr_update(tag, address)
        model.addr_update(tag, address)
        await dut_if.step()
        dut_if.clear_addr_update()
        key = check_read(dut_if, model, await wait_for_mem_request(dut_if), head=tag)
        await dut_if.step()
        assert not dut_if.read_reservation_valid(), ("stale LR at launch", tag)
        assert not model.reservation_valid
        if cut:
            dut.i_coh_inval_valid.value = 1
            dut.i_coh_inval_addr.value = address
            model.coherence_cut(address)
            await dut_if.step()
            dut.i_coh_inval_valid.value = 0
        drive_reply(dut_if, model, key, beat)
        await dut_if.step()
        dut_if.clear_mem_response()
        result = await checked_completion(dut_if, model)
        assert result.value == (
            beat if size == MEM_SIZE_DOUBLE else 0xFFFF_FFFF_8F01_2345
        )
        assert (
            dut_if.read_reservation_valid() == model.reservation_valid == (not cut)
        ), tag
        if not cut:
            assert dut_if.read_reservation_addr() == model.reservation_addr == address
            assert int(dut.o_reservation_size.value) == model.reservation_size == size


@cocotb.test()
async def test_lr_coherence_cut_around_response(dut: Any) -> None:
    """A matching sector cut can suppress LR.W or LR.D without losing its data."""
    dut_if, model = await setup(dut)
    beat = 0x8F01_2345_DEAD_BEEF
    sector = CACHED_BASE + 0x3800
    for size, offset, value in (
        (MEM_SIZE_WORD, 0, 0xFFFF_FFFF_DEAD_BEEF),
        (MEM_SIZE_WORD, 4, 0xFFFF_FFFF_8F01_2345),
        (MEM_SIZE_DOUBLE, 0, beat),
    ):
        address = sector + offset
        for cut in (sector + 24, sector + 32):
            for cut_cycle in (-1, 0, 1):
                await dut_if.reset_dut()
                model.reset()
                dut_if.drive_rob_head_tag(31)
                dut_if.drive_sq_empty(True)
                dut_if.drive_sq_all_older_known(True)
                dut_if.drive_sq_committed_empty(True)
                dut_if.drive_alloc(31, size=size, is_lr=True)
                assert model.alloc(31, False, size, size == MEM_SIZE_WORD, is_lr=True)
                await dut_if.step()
                dut_if.clear_alloc()
                dut_if.drive_addr_update(31, address)
                model.addr_update(31, address)
                await dut_if.step()
                dut_if.clear_addr_update()
                key = check_read(
                    dut_if, model, await wait_for_mem_request(dut_if), head=31
                )
                await dut_if.step()
                for cycle in range(-2, 4):
                    dut.i_coh_inval_valid.value = cycle == cut_cycle
                    dut.i_coh_inval_addr.value = cut
                    if cycle == cut_cycle:
                        model.coherence_cut(cut)
                    if cycle == 0:
                        drive_reply(dut_if, model, key, beat)
                    await dut_if.step()
                    dut_if.clear_mem_response()
                    assert not dut_if.read_mem_request()["en"]
                    if cycle >= 0:
                        assert dut_if.read_fu_complete() == model.get_fu_complete()
                    else:
                        assert not dut_if.read_fu_complete().valid
                    expected = cycle >= 0 and (cut == sector + 32 or cycle < cut_cycle)
                    assert (
                        dut_if.read_reservation_valid()
                        == model.reservation_valid
                        == expected
                    ), (size, offset, cut, cut_cycle, cycle)
                    if expected:
                        assert (
                            dut_if.read_reservation_addr()
                            == model.reservation_addr
                            == address
                        )
                        assert (
                            int(dut.o_reservation_size.value)
                            == model.reservation_size
                            == size
                        )
                result = await checked_completion(dut_if, model)
                assert result.value == value
                assert not dut_if.read_fu_complete().valid and not model.reads


# ============================================================================
# LR reservation cleared by flush_all
# ============================================================================
@cocotb.test()
async def test_lr_reservation_clear_at_response_boundary(dut: Any) -> None:
    """A clear on or after an LR response prevents reservation resurrection."""
    dut_if, _ = await setup(dut)
    for cached in (False, True):
        for clear_kind in ("sc", "snoop", "coherence"):
            if clear_kind == "coherence" and not cached:
                continue
            for clear_delay in (0, 1, 2):
                await dut_if.reset_dut()
                address = (0x8000_0000 if cached else 0) + 0x3800
                dut_if.drive_rob_head_tag(0)
                dut_if.drive_alloc(0, size=MEM_SIZE_WORD, is_lr=True)
                await dut_if.step()
                dut_if.clear_alloc()
                dut_if.drive_addr_update(0, address)
                await dut_if.step()
                dut_if.clear_addr_update()
                dut_if.drive_sq_all_older_known(True)
                dut_if.drive_sq_forward(match=False, can_forward=False)
                request = await wait_for_mem_request(dut_if)
                assert request["en"] and request["addr"] == address
                assert request["size"] == MEM_SIZE_WORD
                if cached:
                    assert request["id"] == 0
                assert int(dut.o_coherent_read_tag.value) == 0
                assert int(dut.o_coherent_read_kind.value) == 1
                await dut_if.step()
                dut_if.drive_mem_response(0x1234, cached=cached)
                for cycle in range(6):
                    clearing = cycle == clear_delay
                    dut_if.drive_sc_clear_reservation(clearing and clear_kind == "sc")
                    dut_if.drive_reservation_snoop_invalidate(
                        clearing and clear_kind == "snoop"
                    )
                    dut.i_coh_inval_valid.value = clearing and clear_kind == "coherence"
                    dut.i_coh_inval_addr.value = address
                    await dut_if.step()
                    dut_if.clear_mem_response()
                    assert dut_if.read_reservation_valid() == (cycle < clear_delay), (
                        f"cached={cached}, clear={clear_kind}, "
                        f"delay={clear_delay}, cycle={cycle}"
                    )


@cocotb.test()
async def test_lr_reservation_cleared_by_flush(dut: Any) -> None:
    """flush_all clears reservation."""
    dut_if, model = await setup(dut)

    # Set up LR and get reservation
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(0, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x3000)
    model.addr_update(0, 0x3000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue before reservation is set"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(0x1234)
    model.mem_response(0x1234)
    await dut_if.step()
    dut_if.clear_mem_response()

    await Timer(1, unit="ns")
    assert dut_if.read_reservation_valid(), "Reservation should be set"

    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    assert not dut_if.read_reservation_valid(), "Reservation cleared after flush_all"


# ============================================================================
# LR reservation kept by commit-time misprediction recovery
# ============================================================================
async def set_reservation(dut_if: LQInterface, model: LQModel, address: int) -> None:
    """Run an LR.W with ROB tag 0 at the head and accept its result."""
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(0, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=address)
    model.addr_update(0, address)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    drive_reply(dut_if, model, FAST, word_image(address, 0x1234))
    await dut_if.step()
    dut_if.clear_mem_response()

    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 0, "LR result should reach the CDB"
    assert model.get_fu_complete() == result
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    assert dut_if.read_reservation_valid(), "Reservation should be set"
    assert model.reservation_valid
    assert dut_if.read_reservation_addr() == address


@cocotb.test()
async def test_lr_reservation_kept_by_commit_recovery_flush(dut: Any) -> None:
    """Commit-time misprediction recovery's flush keeps the reservation."""
    dut_if, model = await setup(dut)
    await set_reservation(dut_if, model, 0x3000)

    dut_if.drive_flush_all(full=False)
    model.flush_all(full=False)
    await dut_if.step()
    dut_if.clear_flush_all()

    assert dut_if.read_reservation_valid(), "Commit recovery kept the reservation"
    assert dut_if.read_reservation_addr() == 0x3000

    # A clear that lands with the recovery flush still applies.
    dut_if.drive_flush_all(full=False)
    dut_if.drive_sc_clear_reservation(True)
    model.flush_all(full=False)
    model.sc_clear_reservation()
    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.drive_sc_clear_reservation(False)

    assert not dut_if.read_reservation_valid(), "SC clear during recovery flush"


# ============================================================================
# AMO write to the reserved line
# ============================================================================
@cocotb.test()
async def test_amo_write_cancels_reservation_on_its_line(dut: Any) -> None:
    """An AMO write cancels the reservation within its 32-byte line."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOADD_W

    await set_reservation(dut_if, model, 0x5000)
    for rob_tag, address, kept in ((1, 0x5020, True), (2, 0x5008, False)):
        assert model.alloc(
            rob_tag, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOADD_W
        )
        model.addr_update(rob_tag, address, amo_rs2=1)
        dut_if.drive_alloc(
            rob_tag=rob_tag, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOADD_W
        )
        await dut_if.step()
        dut_if.clear_alloc()
        dut_if.drive_addr_update(rob_tag=rob_tag, address=address, amo_rs2=1)
        await dut_if.step()
        dut_if.clear_addr_update()
        await complete_prepared_amo(
            dut_if,
            rob_tag=rob_tag,
            address=address,
            model=model,
            old_value=0x40,
            expected_write=0x41,
            description=f"AMOADD.W at 0x{address:x}",
        )
        assert dut_if.read_reservation_valid() == model.reservation_valid == kept, (
            f"AMO at 0x{address:x}: reservation valid should be {kept}"
        )


# ============================================================================
# LR reservation cleared by SC
# ============================================================================
@cocotb.test()
async def test_lr_reservation_cleared_by_sc(dut: Any) -> None:
    """i_sc_clear_reservation clears reservation."""
    dut_if, model = await setup(dut)

    # Set up LR and get reservation
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(0, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x4000)
    model.addr_update(0, 0x4000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue before reservation is set"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(0x5678)
    model.mem_response(0x5678)
    await dut_if.step()
    dut_if.clear_mem_response()

    await Timer(1, unit="ns")
    assert dut_if.read_reservation_valid(), "Reservation should be set"

    dut_if.drive_sc_clear_reservation(True)
    model.sc_clear_reservation()
    await dut_if.step()
    dut_if.drive_sc_clear_reservation(False)

    assert not dut_if.read_reservation_valid(), "Reservation cleared by SC"


# ============================================================================
# LR reservation cleared by snoop
# ============================================================================
@cocotb.test()
async def test_lr_reservation_cleared_by_snoop(dut: Any) -> None:
    """i_reservation_snoop_invalidate clears reservation."""
    dut_if, model = await setup(dut)

    # Set up LR and get reservation
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_lr=True)
    model.alloc(0, False, MEM_SIZE_WORD, True, is_lr=True)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x5000)
    model.addr_update(0, 0x5000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LR should issue before reservation is set"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(0x9ABC)
    model.mem_response(0x9ABC)
    await dut_if.step()
    dut_if.clear_mem_response()

    await Timer(1, unit="ns")
    assert dut_if.read_reservation_valid(), "Reservation should be set"

    dut_if.drive_reservation_snoop_invalidate(True)
    model.reservation_snoop_invalidate()
    await dut_if.step()
    dut_if.drive_reservation_snoop_invalidate(False)

    assert not dut_if.read_reservation_valid(), "Reservation cleared by snoop"


# ============================================================================
# AMO waits for ROB head and SQ committed empty
# ============================================================================
@cocotb.test()
async def test_amo_waits_for_rob_head_and_sq_committed_empty(dut: Any) -> None:
    """AMO entry doesn't issue until rob_tag == head AND sq_committed_empty."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    dut_if.drive_alloc(rob_tag=3, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(3, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=3, address=0x6000, amo_rs2=0xAA)
    model.addr_update(3, 0x6000, amo_rs2=0xAA)
    await dut_if.step()
    dut_if.clear_addr_update()

    # Case 1: head=3 but sq_committed_empty=false: no issue
    dut_if.drive_rob_head_tag(3)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(False)

    mem_req = dut_if.read_mem_request()
    assert not mem_req["en"], "AMO should not issue when sq_committed_empty=false"

    # Case 2: head=0 but sq_committed_empty=true: no issue
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_committed_empty(True)
    await Timer(1, unit="ns")

    mem_req = dut_if.read_mem_request()
    assert not mem_req["en"], "AMO should not issue when not at ROB head"

    # Case 3: head=3 and sq_committed_empty=true: issues
    dut_if.drive_rob_head_tag(3)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "AMO should issue when at ROB head and sq_committed_empty"


# ============================================================================
# ROB-head AMO ignores a physically earlier younger AMO
# ============================================================================
@cocotb.test()
async def test_head_amo_ignores_physically_earlier_younger_amo(dut: Any) -> None:
    """Physical queue order does not make a younger AMO block the ROB-head AMO."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    # Physical order: younger pending AMO, then the ROB-head AMO. Dependency
    # rows are built from ROB-tag age, not physical order, so the head AMO
    # stays eligible.
    dut_if.drive_alloc(rob_tag=1, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(1, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=1, address=0x9000, amo_rs2=0x11)
    model.addr_update(1, 0x9000, amo_rs2=0x11)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_addr_update(rob_tag=0, address=0x9004, amo_rs2=0x22)
    model.addr_update(0, 0x9004, amo_rs2=0x22)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_committed_empty(True)

    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "ROB-head AMO should ignore physically earlier younger AMO"
    assert mem_req["addr"] == 0x9004, (
        f"Expected head AMO addr=0x9004, got 0x{mem_req['addr']:x}"
    )


@cocotb.test()
async def test_load_waits_only_for_older_read_fences(dut: Any) -> None:
    """Hold the first available address across ROB wrap and two older fences."""
    dut_if, model = await setup(dut)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_committed_empty(True)
    dut_if.drive_rob_head_tag(30)
    # Fences 31 and 1 precede load 4. Fence 5 follows it.
    dut.i_read_fence_valid.value = 1
    dut.i_read_fence_tag.value = 31
    await alloc_and_addr(dut_if, model, 4, 0x20100)
    for head, oldest in ((30, 31), (1, 1)):
        dut_if.drive_rob_head_tag(head)
        dut.i_read_fence_tag.value = oldest
        for _ in range(6):
            await Timer(1, unit="ns")
            assert not dut_if.read_mem_request()["en"]
            assert not dut_if.mem_outstanding
            assert not dut_if.read_fu_complete().valid
            await dut_if.step()

    # Load 4 can now issue away from the head despite the younger fence.
    dut_if.drive_rob_head_tag(2)
    dut.i_read_fence_tag.value = 5
    req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert req["en"] and req["addr"] == 0x20100


# ============================================================================
# AMO write fence orders younger loads behind the head AMO
# ============================================================================
@cocotb.test()
async def test_amo_write_fence_orders_younger_load_behind_head_amo(dut: Any) -> None:
    """Younger loads are fenced until every older AMO has written memory.

    The AMO write fence (older_amo_write_pending) holds any load younger than
    an un-written AMO: letting it launch would read the pre-AMO memory value.
    The fenced load also releases SQ-check staging, so the eligible ROB-head
    AMO itself is the entry that reaches the memory port first.
    """
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    # Physical order: normal younger load, younger pending AMO, ROB-head AMO.
    # Both AMOs are architecturally older than the normal load, so the AMO
    # write fence holds the load and the eligible ROB-head AMO issues first.
    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    model.alloc(2, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_alloc(rob_tag=1, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(1, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=2, address=0xA000)
    model.addr_update(2, 0xA000)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_addr_update(rob_tag=1, address=0xA004, amo_rs2=0x11)
    model.addr_update(1, 0xA004, amo_rs2=0x11)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_addr_update(rob_tag=0, address=0xA008, amo_rs2=0x22)
    model.addr_update(0, 0xA008, amo_rs2=0x22)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_committed_empty(True)

    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "Head AMO read should issue while younger loads are fenced"
    assert mem_req["addr"] == 0xA008, (
        f"Expected head AMO addr=0xA008 (younger load fenced), got 0x{mem_req['addr']:x}"
    )


# ============================================================================
# AMO write fence evicts a fenced younger load from SQ-check
# ============================================================================
@cocotb.test()
async def test_amo_write_fence_evicts_staged_load_for_head_amo(dut: Any) -> None:
    """A staged load fenced by older AMOs releases SQ-check for the head AMO.

    Once older un-written AMOs exist, the staged younger load must not issue
    (it would read pre-AMO memory). It releases staging instead, and the
    eligible ROB-head AMO takes the memory port.
    """
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(False)
    dut_if.drive_sq_all_older_known(False)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    await alloc_and_addr(dut_if, model, rob_tag=2, address=0xB000)

    sq_check = await wait_for_sq_check(dut_if, max_cycles=4)
    assert sq_check["valid"], "Younger load should occupy SQ-check"
    assert sq_check["rob_tag"] == 2

    # Physical order after the staged load: younger pending AMO, then the true
    # ROB-head AMO. Both AMOs are architecturally older than the staged load
    # (tags 0 and 1 vs 2), so the AMO write fence must evict the staged load
    # and the head AMO must reach the memory port.
    dut_if.drive_alloc(rob_tag=1, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(1, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=1, address=0xB004, amo_rs2=0x11)
    model.addr_update(1, 0xB004, amo_rs2=0x11)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_addr_update(rob_tag=0, address=0xB008, amo_rs2=0x22)
    model.addr_update(0, 0xB008, amo_rs2=0x22)
    await dut_if.step()
    dut_if.clear_addr_update()

    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], (
        "Head AMO read should issue once the fenced load releases staging"
    )
    assert mem_req["addr"] == 0xB008, (
        f"Expected head AMO addr=0xB008 (fenced load evicted), got 0x{mem_req['addr']:x}"
    )


# ============================================================================
# Every older-AMO dependency must retire independently
# ============================================================================
@cocotb.test()
async def test_younger_load_waits_for_every_older_amo_dependency(dut: Any) -> None:
    """Completing one of two older AMOs must not release a younger load."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    # Physical/program order is AMO 0, AMO 1, then load 2. Leave AMO 1 without
    # an address so it cannot issue after AMO 0 completes. The younger load is
    # otherwise fully ready, making any lost dependency visible as a read.
    for rob_tag in (0, 1):
        assert model.alloc(
            rob_tag, False, MEM_SIZE_WORD, True, is_amo=True, amo_op=AMOSWAP_W
        )
        dut_if.drive_alloc(
            rob_tag=rob_tag,
            size=MEM_SIZE_WORD,
            is_amo=True,
            amo_op=AMOSWAP_W,
        )
        await dut_if.step()
        dut_if.clear_alloc()

    assert model.alloc(2, False, MEM_SIZE_WORD, False)
    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    model.addr_update(0, 0xC000, amo_rs2=0x1234)
    dut_if.drive_addr_update(rob_tag=0, address=0xC000, amo_rs2=0x1234)
    await dut_if.step()
    dut_if.clear_addr_update()
    model.addr_update(2, 0xC008)
    dut_if.drive_addr_update(rob_tag=2, address=0xC008)
    await dut_if.step()
    dut_if.clear_addr_update()

    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xC000,
        old_value=0xAAAA_5555,
        expected_write=0x1234,
        description="first of two older AMOs",
        model=model,
        stall_cycles=4,
    )

    dut_if.drive_rob_head_tag(1)
    for _ in range(6):
        await Timer(1, unit="ns")
        assert model.candidate(1) is None
        assert not dut_if.mem_outstanding, (
            "Younger load launched after only one of two older AMOs completed"
        )
        assert not dut_if.read_mem_request()["en"], (
            "Younger load was released while the second older AMO was pending"
        )
        await dut_if.step()


# ============================================================================
# Reusing an AMO's physical slot starts a new dependency generation
# ============================================================================
@cocotb.test()
async def test_younger_amo_slot_reuse_does_not_revive_stale_dependency(
    dut: Any,
) -> None:
    """A younger AMO reusing a slot cannot re-block an older surviving load."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOSWAP_W

    # AMO 0 occupies physical slot 0; the surviving load occupies slot 1 and
    # records slot 0 as an older dependency. Keep the load addressless while
    # AMO 0 completes so it cannot launch before slot 0 is reused.
    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_alloc(rob_tag=1, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0xD000, amo_rs2=0xCAFE)
    await dut_if.step()
    dut_if.clear_addr_update()
    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xD000,
        old_value=0x1020_3040,
        expected_write=0xCAFE,
        description="AMO before physical-slot reuse",
    )
    assert dut_if.count == 1, f"Expected only the surviving load, got {dut_if.count}"

    # Fill physical slots 2..7, wrapping the allocator back to freed slot 0.
    # These fillers remain addressless and therefore cannot contend for issue.
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_all_older_known(False)
    for filler_tag in range(2, 8):
        dut_if.drive_alloc(rob_tag=filler_tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    # Tag 8 is younger than the surviving tag-1 load but reuses the exact
    # physical bit that represented completed AMO 0.
    dut_if.drive_alloc(
        rob_tag=8,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    assert dut_if.full, "Younger AMO did not reuse the final free physical slot"

    dut_if.drive_addr_update(rob_tag=1, address=0xD100)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "Older load deadlocked on a reused stale AMO dependency"
    assert mem_req["addr"] == 0xD100, (
        f"Expected older load addr=0xD100, got 0x{mem_req['addr']:x}"
    )


# ============================================================================
# Slot-2 sees a simultaneous older slot-1 AMO
# ============================================================================
@cocotb.test()
async def test_dual_alloc_slot2_load_depends_on_slot1_amo(dut: Any) -> None:
    """A slot-2 load captures a slot-1 AMO allocated on the same edge."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOSWAP_W

    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    dut_if.drive_alloc_2(rob_tag=1, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    # Only the younger load is address-ready. With no dependency capture it
    # would pass SQ-check and issue; the addressless older AMO cannot explain
    # an idle memory port.
    dut_if.drive_addr_update(rob_tag=1, address=0xE004)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    for _ in range(6):
        await Timer(1, unit="ns")
        assert not dut_if.mem_outstanding, (
            "Slot-2 load launched through its simultaneous older slot-1 AMO"
        )
        assert not dut_if.read_mem_request()["en"], (
            "Slot-2 load did not capture the simultaneous slot-1 AMO dependency"
        )
        await dut_if.step()


# ============================================================================
# Partial-flush dependency state cannot poison physical-slot reuse
# ============================================================================
@cocotb.test()
async def test_partial_flush_dependency_row_cannot_poison_reused_slot(
    dut: Any,
) -> None:
    """A flushed row may stay blocked for one invalid cycle, never on reuse."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOSWAP_W

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)

    # Physical slot 0 survives the tag-0 partial-flush boundary. Slot 1 is a
    # pending AMO and slot 2 is its younger dependent load.
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_alloc(
        rob_tag=1,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()

    # Dependency rows are built in the cycle after allocation.
    await dut_if.step()
    assert int(dut.lq_valid.value) == 0b0000_0111, "Unexpected initial physical layout"
    assert int(dut.older_amo_block_q.value) == (1 << 2), (
        "Younger load did not capture its older-AMO dependency"
    )

    # Make only the dependent load address-ready. With an empty SQ it would be
    # immediately eligible except for its exact older-AMO dependency.
    dut_if.drive_addr_update(rob_tag=2, address=0xE100)
    await dut_if.step()
    dut_if.clear_addr_update()
    await Timer(1, unit="ns")
    assert not dut_if.read_sq_check()["valid"], "Blocked load entered SQ check"
    assert not dut_if.read_mem_request()["en"], "Blocked load reached memory"
    assert not dut_if.mem_outstanding, "Blocked load acquired response ownership"

    # This is not flush_all_entries: head=0 differs from flush_tag+1. The
    # surviving tag-0 row remains live, while tags 1 and 2 are invalidated.
    # Dependency maintenance is allowed to be conservative for this one dead
    # cycle, but the stale-high bit must have no architectural effect.
    dut_if.drive_partial_flush(flush_tag=0)
    await dut_if.step()
    dut_if.clear_partial_flush()
    assert int(dut.lq_valid.value) == 0b0000_0001, (
        "Partial flush retained a younger row"
    )
    assert dut_if.count == 1, f"Expected one retained entry, got {dut_if.count}"
    assert int(dut.older_amo_block_q.value) == (1 << 2), (
        "Partial flush cleared the dependency row on its own edge, not the next"
    )
    assert not dut_if.read_sq_check()["valid"], (
        "Invalid stale-high row entered SQ check"
    )
    assert not dut_if.read_mem_request()["en"], "Invalid stale-high row reached memory"
    assert not dut_if.read_fu_complete().valid, "Invalid stale-high row completed"
    assert not dut_if.mem_outstanding, (
        "Invalid stale-high row acquired response ownership"
    )

    # One complete invalid cycle must drain both the killed destination row and
    # killed AMO source column before either physical identity can be reused.
    await dut_if.step()
    assert int(dut.older_amo_block_q.value) == 0, (
        "Invalid-cycle dependency cleanup stalled"
    )

    # Starting at slot 3, fill slots 3..7 and 1, leaving only the dependent slot 2.
    for filler_tag in range(3, 9):
        dut_if.drive_alloc(rob_tag=filler_tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()
    assert dut_if.count == 7, f"Expected seven live entries, got {dut_if.count}"
    assert int(dut.lq_valid.value) == 0xFB, "Allocator did not isolate physical slot 2"
    assert int(dut.older_amo_block_q.value) == 0, (
        "Filler allocation revived stale state"
    )

    dut_if.drive_alloc(rob_tag=9, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    assert dut_if.full, "Reusing the final physical slot did not fill the LQ"
    assert int(dut.lq_valid.value) == 0xFF, "Physical slot 2 was not reused"
    assert int(dut.older_amo_block_q.value) == 0, (
        "Reused slot inherited stale AMO state"
    )

    dut_if.drive_addr_update(rob_tag=9, address=0xE200)
    await dut_if.step()
    dut_if.clear_addr_update()
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "Reused slot retained a stale partial-flush AMO block"
    assert mem_req["addr"] == 0xE200, (
        f"Expected reused-slot load addr=0xE200, got 0x{mem_req['addr']:x}"
    )


# ============================================================================
# Earliest legal reuse drains the prior dependency generation
# ============================================================================
@cocotb.test()
async def test_dependency_row_drains_on_immediate_next_edge_slot_reuse(
    dut: Any,
) -> None:
    """The sole flushed hole may be reused next edge without stale AMO state."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOSWAP_W

    # With ROB head 10 and flush boundary 20, tag 21 is the only younger tag.
    # Physical slot 0 holds its older AMO (tag 19), slot 1 the dependent load,
    # and slots 2..7 hold distinct entries older than the boundary.
    dut_if.drive_rob_head_tag(10)
    dut_if.drive_sq_empty(True)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    dut_if.drive_alloc(
        rob_tag=19,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_alloc(rob_tag=21, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    for filler_tag in range(10, 16):
        dut_if.drive_alloc(rob_tag=filler_tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    # Step once so the last allocation's dependency row is built. Eight
    # single-slot bundles also wrap the free-search cursor back to slot 0, so
    # slot 1 will be the first and only hole after the flush.
    await dut_if.step()
    assert int(dut.lq_valid.value) == 0xFF
    assert int(dut.older_amo_block_q.value) == (1 << 1), (
        "Physical slot 1 did not capture the older AMO"
    )

    dut_if.drive_partial_flush(flush_tag=20)
    await dut_if.step()
    dut_if.clear_partial_flush()
    assert dut_if.count == LQ_DEPTH - 1
    assert int(dut.lq_valid.value) == 0xFD, "Flush did not isolate physical slot 1"
    assert int(dut.older_amo_block_q.value) == (1 << 1), (
        "Expected one dead-cycle stale-high dependency"
    )

    # Reuse the sole hole immediately, with no idle cycle between. On this edge
    # the dependency logic sees !lq_valid[1] and clears the old row, while
    # allocation writes the new entry with no ready state.
    dut_if.drive_alloc(rob_tag=16, size=MEM_SIZE_WORD)
    await dut_if.step()
    dut_if.clear_alloc()
    assert dut_if.count == LQ_DEPTH
    assert int(dut.lq_valid.value) == 0xFF
    assert int(dut.older_amo_block_q.value) == 0
    assert (int(dut.lq_addr_valid.value) & (1 << 1)) == 0
    assert (int(dut.lq_issued.value) & (1 << 1)) == 0
    assert (int(dut.lq_data_valid.value) & (1 << 1)) == 0

    # Tag 16 is architecturally older than the still-pending tag-19 AMO, so its
    # rebuilt row remains clear. It must issue from reused slot 1.
    dut_if.drive_addr_update(rob_tag=16, address=0xE280)
    await dut_if.step()
    dut_if.clear_addr_update()
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"], "Immediate slot reuse retained a stale AMO block"
    assert mem_req["addr"] == 0xE280


# ============================================================================
# AMO SWAP
# ============================================================================
@cocotb.test()
async def test_amo_swap(dut: Any) -> None:
    """AMOSWAP: read old value, write rs2, CDB gets old value."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    rs2_val = 0xCAFEBABE
    old_val = 0xDEADBEEF

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x7000, amo_rs2=rs2_val)
    model.addr_update(0, 0x7000, amo_rs2=rs2_val)
    await dut_if.step()
    dut_if.clear_addr_update()

    # Issue AMO (at head, sq committed empty)
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "AMO should issue memory read"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    # Memory response: old value
    dut_if.drive_mem_response(old_val)
    model.mem_response(old_val)
    await dut_if.step()
    dut_if.clear_mem_response()

    await advance_normal_amo_compute(dut_if)
    model.amo_compute_complete()

    # AMO write should fire (write rs2 to memory)
    await Timer(1, unit="ns")
    amo_write = dut_if.read_amo_mem_write()
    assert amo_write["en"], "AMO write should be active"
    assert amo_write["addr"] == 0x7000, f"AMO write addr: {amo_write['addr']:#x}"
    assert amo_write["data"] == wbeat(rs2_val), f"AMOSWAP write: {amo_write['data']:#x}"

    dut_if.drive_amo_mem_write_done(True)
    model.amo_write_done()
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)

    # CDB should have old value after the staged completion registers it
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "CDB should be valid after AMO"
    assert result.tag == 0
    expected_old_value = sign_extend_to_xlen(old_val, 32)
    assert result.value == expected_old_value, (
        f"Expected 0x{expected_old_value:x}, got 0x{result.value:x}"
    )
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)


# ============================================================================
# AMO ADD
# ============================================================================
@cocotb.test()
async def test_amo_add(dut: Any) -> None:
    """AMOADD: write old+rs2 to memory, CDB gets old value."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOADD_W

    rs2_val = 100
    old_val = 200

    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOADD_W)
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOADD_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=0x8000, amo_rs2=rs2_val)
    model.addr_update(0, 0x8000, amo_rs2=rs2_val)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "AMOADD should issue memory read"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(old_val)
    model.mem_response(old_val)
    await dut_if.step()
    dut_if.clear_mem_response()

    await advance_normal_amo_compute(dut_if)
    model.amo_compute_complete()

    # AMO write: old + rs2
    await Timer(1, unit="ns")
    amo_write = dut_if.read_amo_mem_write()
    assert amo_write["en"], "AMO write should be active"
    expected_write = (old_val + rs2_val) & MASK32
    assert amo_write["data"] == wbeat(expected_write), (
        f"AMOADD should write beat {wbeat(expected_write):#x}, got {amo_write['data']:#x}"
    )

    dut_if.drive_amo_mem_write_done(True)
    model.amo_write_done()
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)

    # CDB gets old value after the staged completion registers it
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "CDB should be valid"
    assert result.value == old_val, f"Expected {old_val}, got {result.value}"
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)


# ============================================================================
# Slot-2-only AMO gets its compact kind from the delayed write
# ============================================================================
@cocotb.test()
async def test_slot2_only_amo_uses_compact_staged_kind(dut: Any) -> None:
    """A slot-2-only AMO uses its compact kind, written one cycle after allocation."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOADD_W

    # Allocate through slot 2 only, then send the address update as early as
    # possible. The delayed compact-kind write lands on the address-update
    # edge, before SQ-check phase 2 can launch the AMO read.
    rs2_val = 11
    old_val = 7
    dut_if.drive_alloc_2(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOADD_W,
    )
    model.alloc(0, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOADD_W)
    await dut_if.step()
    dut_if.clear_alloc_2()

    dut_if.drive_addr_update(rob_tag=0, address=0x8080, amo_rs2=rs2_val)
    model.addr_update(0, 0x8080, amo_rs2=rs2_val)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "Slot-2-only AMO should issue its memory read"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    dut_if.drive_mem_response(old_val)
    model.mem_response(old_val)
    await dut_if.step()
    dut_if.clear_mem_response()

    await advance_normal_amo_compute(dut_if)
    model.amo_compute_complete()

    await Timer(1, unit="ns")
    amo_write = dut_if.read_amo_mem_write()
    assert amo_write["en"], "Slot-2-only AMO write should be active"
    assert amo_write["addr"] == 0x8080
    assert amo_write["data"] == wbeat(old_val + rs2_val), (
        f"Expected compact AMOADD result beat {wbeat(old_val + rs2_val):#x}, "
        f"got {amo_write['data']:#x}"
    )
    assert amo_write["data"] != wbeat(rs2_val), (
        "AMO operation unexpectedly decoded as AMOSWAP"
    )

    dut_if.drive_amo_mem_write_done(True)
    model.amo_write_done()
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)

    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "Slot-2-only AMO should complete on the CDB"
    assert result.tag == 0
    assert result.value == old_val
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)


# ============================================================================
# Every compact AMO kind computes the right result
# ============================================================================
@cocotb.test()
async def test_all_compact_amo_kinds_preserve_arithmetic(dut: Any) -> None:
    """Check all nine compact AMO kinds, including signed and unsigned edge cases."""
    dut_if, _ = await setup(dut)

    from .lq_interface import (
        AMOADD_W,
        AMOAND_W,
        AMOMAXU_W,
        AMOMAX_W,
        AMOMINU_W,
        AMOMIN_W,
        AMOOR_W,
        AMOSWAP_W,
        AMOXOR_W,
    )

    cases = [
        ("AMOSWAP", AMOSWAP_W, 0xDEAD_BEEF, 0x1234_5678, 0x1234_5678),
        ("AMOADD-overflow", AMOADD_W, 0xFFFF_FFFE, 0x0000_0003, 0x0000_0001),
        ("AMOXOR", AMOXOR_W, 0xA5A5_0F0F, 0x0FF0_55AA, 0xAA55_5AA5),
        ("AMOAND", AMOAND_W, 0xF0F0_AA55, 0x0FF0_5A5A, 0x00F0_0A50),
        ("AMOOR", AMOOR_W, 0xF000_0055, 0x0F00_AA00, 0xFF00_AA55),
        (
            "AMOMIN-signed",
            AMOMIN_W,
            0x8000_0000,
            0x7FFF_FFFF,
            0x8000_0000,
        ),
        (
            "AMOMAX-signed",
            AMOMAX_W,
            0x8000_0000,
            0x7FFF_FFFF,
            0x7FFF_FFFF,
        ),
        (
            "AMOMINU-unsigned",
            AMOMINU_W,
            0xFFFF_FFFF,
            0x0000_0001,
            0x0000_0001,
        ),
        (
            "AMOMAXU-unsigned",
            AMOMAXU_W,
            0x8000_0000,
            0x7FFF_FFFF,
            0x8000_0000,
        ),
    ]

    for case_idx, (name, amo_op, old_value, rs2_value, expected_write) in enumerate(
        cases
    ):
        rob_tag = case_idx
        address = 0x9000 + case_idx * 4

        dut_if.drive_alloc(
            rob_tag=rob_tag,
            size=MEM_SIZE_WORD,
            is_amo=True,
            amo_op=amo_op,
        )
        await dut_if.step()
        dut_if.clear_alloc()

        dut_if.drive_addr_update(
            rob_tag=rob_tag,
            address=address,
            amo_rs2=rs2_value,
        )
        await dut_if.step()
        dut_if.clear_addr_update()

        await complete_prepared_amo(
            dut_if,
            rob_tag=rob_tag,
            address=address,
            old_value=old_value,
            expected_write=expected_write,
            description=name,
            is_minmax=amo_op in (AMOMIN_W, AMOMAX_W, AMOMINU_W, AMOMAXU_W),
        )


# ============================================================================
# MIN/MAX width, equality, and write stalls
# ============================================================================
@cocotb.test()
async def test_amo_minmax_relation_split_width_equality_and_stall(dut: Any) -> None:
    """Check every MIN/MAX kind, W/D extrema and equality, and active stalls."""
    dut_if, _ = await setup(dut)

    from .lq_interface import (
        AMOMAXU_D,
        AMOMAXU_W,
        AMOMAX_D,
        AMOMAX_W,
        AMOMINU_D,
        AMOMINU_W,
        AMOMIN_D,
        AMOMIN_W,
    )

    # Hostile RV64 upper halves catch an accidental XLEN-wide implementation
    # of AMO*.W.
    upper_ones = 0xFFFF_FFFF_0000_0000
    word_cases = [
        (
            "AMOMIN.W signed extrema selects old",
            AMOMIN_W,
            0x8000_0000,
            upper_ones | 0x7FFF_FFFF,
            0x8000_0000,
        ),
        (
            "AMOMIN.W signed extrema selects rs2",
            AMOMIN_W,
            0x7FFF_FFFF,
            0x0000_0000_8000_0000,
            0x8000_0000,
        ),
        (
            "AMOMAX.W signed extrema selects rs2",
            AMOMAX_W,
            0x8000_0000,
            upper_ones | 0x7FFF_FFFF,
            0x7FFF_FFFF,
        ),
        (
            "AMOMAX.W signed extrema selects old",
            AMOMAX_W,
            0x7FFF_FFFF,
            0x0000_0000_8000_0000,
            0x7FFF_FFFF,
        ),
        (
            "AMOMINU.W unsigned extrema selects old",
            AMOMINU_W,
            0x0000_0000,
            0xFFFF_FFFF,
            0x0000_0000,
        ),
        (
            "AMOMINU.W unsigned extrema selects rs2",
            AMOMINU_W,
            0xFFFF_FFFF,
            upper_ones,
            0x0000_0000,
        ),
        (
            "AMOMAXU.W unsigned extrema selects rs2",
            AMOMAXU_W,
            0x0000_0000,
            0xFFFF_FFFF,
            0xFFFF_FFFF,
        ),
        (
            "AMOMAXU.W unsigned extrema selects old",
            AMOMAXU_W,
            0xFFFF_FFFF,
            upper_ones,
            0xFFFF_FFFF,
        ),
        (
            "AMOMIN.W equality ignores hostile rs2 upper half",
            AMOMIN_W,
            0x8000_0001,
            0x0123_4567_8000_0001,
            0x8000_0001,
        ),
        (
            "AMOMAX.W equality ignores hostile rs2 upper half",
            AMOMAX_W,
            0x8000_0001,
            0x89AB_CDEF_8000_0001,
            0x8000_0001,
        ),
        (
            "AMOMINU.W equality ignores hostile rs2 upper half",
            AMOMINU_W,
            0x8000_0001,
            0x0000_0000_8000_0001,
            0x8000_0001,
        ),
        (
            "AMOMAXU.W equality ignores hostile rs2 upper half",
            AMOMAXU_W,
            0x8000_0001,
            0xDEAD_BEEF_8000_0001,
            0x8000_0001,
        ),
    ]

    cases = [
        (name, MEM_SIZE_WORD, amo_op, old_value, rs2_value, expected_write)
        for name, amo_op, old_value, rs2_value, expected_write in word_cases
    ]
    dword_cases = [
        (
            "AMOMIN.D signed extrema selects old",
            AMOMIN_D,
            0x8000_0000_0000_0000,
            0x7FFF_FFFF_FFFF_FFFF,
            0x8000_0000_0000_0000,
        ),
        (
            "AMOMIN.D signed extrema selects rs2",
            AMOMIN_D,
            0x7FFF_FFFF_FFFF_FFFF,
            0x8000_0000_0000_0000,
            0x8000_0000_0000_0000,
        ),
        (
            "AMOMAX.D signed extrema selects rs2",
            AMOMAX_D,
            0x8000_0000_0000_0000,
            0x7FFF_FFFF_FFFF_FFFF,
            0x7FFF_FFFF_FFFF_FFFF,
        ),
        (
            "AMOMAX.D signed extrema selects old",
            AMOMAX_D,
            0x7FFF_FFFF_FFFF_FFFF,
            0x8000_0000_0000_0000,
            0x7FFF_FFFF_FFFF_FFFF,
        ),
        (
            "AMOMINU.D unsigned extrema selects old",
            AMOMINU_D,
            0x0000_0000_0000_0000,
            0xFFFF_FFFF_FFFF_FFFF,
            0x0000_0000_0000_0000,
        ),
        (
            "AMOMINU.D unsigned extrema selects rs2",
            AMOMINU_D,
            0xFFFF_FFFF_FFFF_FFFF,
            0x0000_0000_0000_0000,
            0x0000_0000_0000_0000,
        ),
        (
            "AMOMAXU.D unsigned extrema selects rs2",
            AMOMAXU_D,
            0x0000_0000_0000_0000,
            0xFFFF_FFFF_FFFF_FFFF,
            0xFFFF_FFFF_FFFF_FFFF,
        ),
        (
            "AMOMAXU.D unsigned extrema selects old",
            AMOMAXU_D,
            0xFFFF_FFFF_FFFF_FFFF,
            0x0000_0000_0000_0000,
            0xFFFF_FFFF_FFFF_FFFF,
        ),
        (
            "AMOMIN.D equality selects the same value",
            AMOMIN_D,
            0x8000_0000_0000_0001,
            0x8000_0000_0000_0001,
            0x8000_0000_0000_0001,
        ),
        (
            "AMOMAX.D equality selects the same value",
            AMOMAX_D,
            0x7FFF_FFFF_FFFF_FFFE,
            0x7FFF_FFFF_FFFF_FFFE,
            0x7FFF_FFFF_FFFF_FFFE,
        ),
        (
            "AMOMINU.D equality selects the same value",
            AMOMINU_D,
            0x0123_4567_89AB_CDEF,
            0x0123_4567_89AB_CDEF,
            0x0123_4567_89AB_CDEF,
        ),
        (
            "AMOMAXU.D equality selects the same value",
            AMOMAXU_D,
            0xFEDC_BA98_7654_3210,
            0xFEDC_BA98_7654_3210,
            0xFEDC_BA98_7654_3210,
        ),
    ]
    cases.extend(
        (name, MEM_SIZE_DOUBLE, amo_op, old_value, rs2_value, expected_write)
        for name, amo_op, old_value, rs2_value, expected_write in dword_cases
    )

    for case_idx, (
        name,
        size,
        amo_op,
        old_value,
        rs2_value,
        expected_write,
    ) in enumerate(cases):
        rob_tag = case_idx
        address = 0xC000 + case_idx * 16
        if size == MEM_SIZE_WORD and (case_idx & 1):
            address += 4

        dut_if.drive_alloc(
            rob_tag=rob_tag,
            size=size,
            is_amo=True,
            amo_op=amo_op,
        )
        await dut_if.step()
        dut_if.clear_alloc()

        dut_if.drive_addr_update(
            rob_tag=rob_tag,
            address=address,
            amo_rs2=rs2_value,
        )
        await dut_if.step()
        dut_if.clear_addr_update()

        await complete_prepared_amo(
            dut_if,
            rob_tag=rob_tag,
            address=address,
            old_value=old_value,
            expected_write=expected_write,
            description=name,
            size=size,
            stall_cycles=3,
            is_minmax=True,
            expect_equal_relation=(
                (old_value & (MASK64 if size == MEM_SIZE_DOUBLE else MASK32))
                == (rs2_value & (MASK64 if size == MEM_SIZE_DOUBLE else MASK32))
            ),
        )


# ============================================================================
# Simultaneous dual AMO allocations retain distinct compact kinds
# ============================================================================
@cocotb.test()
async def test_dual_allocated_amos_keep_distinct_compact_kinds(dut: Any) -> None:
    """Both staged allocation ports preserve their own index and AMO kind."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOADD_W, AMOXOR_W

    # Both requests are accepted on one edge and must drain to different
    # physical entries on the next edge. Distinguishable operations catch
    # swapped indices, swapped staging bits, and one port overwriting the other.
    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOADD_W,
    )
    dut_if.drive_alloc_2(
        rob_tag=1,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOXOR_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    dut_if.drive_addr_update(rob_tag=0, address=0xA000, amo_rs2=7)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_addr_update(rob_tag=1, address=0xA004, amo_rs2=0xAA)
    await dut_if.step()
    dut_if.clear_addr_update()

    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xA000,
        old_value=5,
        expected_write=12,
        description="dual slot-1 AMOADD",
    )
    await complete_prepared_amo(
        dut_if,
        rob_tag=1,
        address=0xA004,
        old_value=0xF0,
        expected_write=0x5A,
        description="dual slot-2 AMOXOR",
    )


# ============================================================================
# Rejected slot-2 AMO cannot overwrite an accepted slot-1 AMO
# ============================================================================
@cocotb.test()
async def test_rejected_slot2_amo_cannot_overwrite_slot1_kind(dut: Any) -> None:
    """A full-for-2 rejection cannot drain through an aliased staging index."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOADD_W, AMOXOR_W

    # Leave exactly one free physical entry. The second-free encoder has no
    # valid result in this state, so its unused candidate index aliases the
    # first target. Slot 1 must be accepted and slot 2 rejected.
    for rob_tag in range(1, LQ_DEPTH):
        dut_if.drive_alloc(rob_tag=rob_tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()

    # tail_ptr advances one cycle after each allocation bundle. Step once more
    # so it points at the sole free entry, where the missing second target
    # also points.
    await dut_if.step()

    assert dut_if.count == LQ_DEPTH - 1
    assert dut_if.full_for_2, "Expected capacity for only one allocation"

    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOADD_W,
    )
    dut_if.drive_alloc_2(
        rob_tag=LQ_DEPTH,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOXOR_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.clear_alloc_2()

    assert dut_if.count == LQ_DEPTH, "Slot 1 should consume the final free entry"
    assert dut_if.full

    dut_if.drive_addr_update(rob_tag=0, address=0xA100, amo_rs2=7)
    await dut_if.step()
    dut_if.clear_addr_update()

    # AMOADD(5, 7) is 12; the rejected AMOXOR payload would instead produce 2.
    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xA100,
        old_value=5,
        expected_write=12,
        description="slot-1 AMO with rejected aliased slot-2 candidate",
    )


# ============================================================================
# Full/partial flush followed by physical-entry reuse
# ============================================================================
@cocotb.test()
async def test_amo_kind_staging_survives_flush_and_entry_reuse(dut: Any) -> None:
    """Canceled or stale staged writes cannot poison a reused physical entry."""
    dut_if, _ = await setup(dut)

    from .lq_interface import AMOADD_W, AMOOR_W, AMOSWAP_W, AMOXOR_W

    # Full flush cancels a still-pending slot-1 kind write and resets the
    # allocator, so the replacement immediately reuses physical entry zero.
    dut_if.drive_alloc(
        rob_tag=2,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOSWAP_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()
    assert dut_if.empty, "Full flush did not invalidate the canceled AMO"

    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOOR_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(rob_tag=0, address=0xB000, amo_rs2=0x0F)
    await dut_if.step()
    dut_if.clear_addr_update()
    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xB000,
        old_value=0x50,
        expected_write=0x5F,
        description="full-flush reused AMOOR",
    )

    # Start the partial-flush case from physical entry zero. Unlike full flush,
    # a partial flush lets the pending data-only write drain.
    await dut_if.reset_dut()
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_alloc(
        rob_tag=2,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOADD_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_partial_flush(flush_tag=1)
    await dut_if.step()
    dut_if.clear_partial_flush()
    assert dut_if.empty, "Partial flush did not invalidate the younger AMO"

    # Partial flush leaves tail_ptr unchanged. Seven non-AMO fillers consume
    # entries 1..7, forcing the replacement AMO to wrap and reuse entry zero,
    # whose stale compact kind is AMOADD.
    for filler_tag in range(8, 15):
        dut_if.drive_alloc(rob_tag=filler_tag, size=MEM_SIZE_WORD)
        await dut_if.step()
        dut_if.clear_alloc()
    assert dut_if.count == 7, f"Expected seven fillers, got {dut_if.count}"

    dut_if.drive_alloc(
        rob_tag=0,
        size=MEM_SIZE_WORD,
        is_amo=True,
        amo_op=AMOXOR_W,
    )
    await dut_if.step()
    dut_if.clear_alloc()
    assert dut_if.full, "Replacement AMO did not wrap into the final free entry"

    dut_if.drive_addr_update(rob_tag=0, address=0xB100, amo_rs2=0x03)
    await dut_if.step()
    dut_if.clear_addr_update()
    await complete_prepared_amo(
        dut_if,
        rob_tag=0,
        address=0xB100,
        old_value=0x0F,
        expected_write=0x0C,
        description="partial-flush reused AMOXOR",
    )


# ============================================================================
# AMO write completion invalidates L0 cache
# ============================================================================
@cocotb.test()
async def test_amo_write_invalidates_l0_cache(dut: Any) -> None:
    """An AMO write invalidates a warm L0 line; a later load must read memory."""
    dut_if, model = await setup(dut)

    from .lq_interface import AMOSWAP_W

    addr = 0x2000
    orig_data = 0xAAAA_BBBB
    amo_rs2 = 0x1111_2222

    # --- Step 1: regular LW to fill L0 cache ---
    dut_if.drive_alloc(rob_tag=0, size=MEM_SIZE_WORD)
    model.alloc(0, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=0, address=addr)
    model.addr_update(0, addr)
    await dut_if.step()
    dut_if.clear_addr_update()

    # Issue to memory (SQ says no match)
    dut_if.drive_rob_head_tag(0)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LW should issue to memory"
    check_read(dut_if, model, mem_req)
    await dut_if.step()

    # Memory response fills L0 cache
    dut_if.drive_mem_response(orig_data)
    model.mem_response(orig_data)
    await dut_if.step()
    dut_if.clear_mem_response()

    # Accept the staged LW completion
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "CDB should broadcast LW result"
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)

    # --- Step 2: AMOSWAP at same address ---
    dut_if.drive_alloc(rob_tag=1, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOSWAP_W)
    model.alloc(1, False, MEM_SIZE_WORD, False, is_amo=True, amo_op=AMOSWAP_W)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=1, address=addr, amo_rs2=amo_rs2)
    model.addr_update(1, addr, amo_rs2=amo_rs2)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(1)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "AMO should issue memory read"
    check_read(dut_if, model, mem_req, head=1)
    await dut_if.step()

    # Memory response for AMO read
    dut_if.drive_mem_response(orig_data)
    model.mem_response(orig_data)
    await dut_if.step()
    dut_if.clear_mem_response()

    await advance_normal_amo_compute(dut_if)
    model.amo_compute_complete()

    # AMO write phase
    await Timer(1, unit="ns")
    amo_write = dut_if.read_amo_mem_write()
    assert amo_write["en"], "AMO write should be active"
    assert amo_write["addr"] == addr and amo_write["data"] == wbeat(amo_rs2)
    assert not amo_write["is_dword"]

    # AMO write done invalidates the L0 line at addr
    dut_if.drive_amo_mem_write_done(True)
    model.amo_write_done()
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)

    # Accept the staged AMO completion
    result = await wait_for_fu_complete(dut_if)
    assert result.valid, "CDB should broadcast AMO result"
    assert result == model.get_fu_complete()
    model.free_cdb_entry()
    await accept_fu_complete(dut_if)

    # --- Step 3: new LW at same address must miss the L0 cache ---
    dut_if.drive_alloc(rob_tag=2, size=MEM_SIZE_WORD)
    model.alloc(2, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()

    dut_if.drive_addr_update(rob_tag=2, address=addr)
    model.addr_update(2, addr)
    await dut_if.step()
    dut_if.clear_addr_update()

    dut_if.drive_rob_head_tag(2)

    # With the L0 line invalidated, this load issues to memory instead of
    # taking the fast path
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], "LW after AMO should miss L0 cache and issue to memory"
    key = check_read(dut_if, model, mem_req, head=2)
    await dut_if.step()
    drive_reply(dut_if, model, key, word_image(addr, amo_rs2))
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await checked_completion(dut_if, model)
    assert result.tag == 2 and result.value == amo_rs2


# ============================================================================
# Test: ROB-head MMIO load preempts a younger fenced staging-slot hog
# ============================================================================
@cocotb.test()
async def test_head_mmio_preempts_younger_fenced_hog(dut: Any) -> None:
    """ROB-head MMIO overrides the ring-order scan and evicts a younger staged load.

    With head_ptr=0, the physical slots are:
      slot 0, age 4: staged first, held by an SQ match that cannot forward.
      slot 1, age 8: the first eligible ring-scan candidate after slot 0 stages.
      slot 2, age 0: the ROB-head MMIO load.
    The slot-1 candidate is too young to replace slot 0, and hides slot 2
    from the ring scan. The ROB-head path must select slot 2 so
    sq_check_replace can evict slot 0.
    """
    dut_if, model = await setup(dut)

    head_tag = 2  # oldest (ROB head): the MMIO load, age 0
    hog_tag = 6  # age 4: staged first, then held by the SQ match
    block_tag = 10  # age 8: younger than hog, parks the ring-order scan
    mmio_addr = 0x4000_0000  # UART region -> is_mmio

    # Allocation order == physical slot order (ring order from head_ptr=0):
    # hog -> slot 0, block -> slot 1, head -> slot 2.
    await alloc_and_addr(dut_if, model, rob_tag=hog_tag, address=0x5000)
    await alloc_and_addr(dut_if, model, rob_tag=block_tag, address=0x6000)
    await alloc_and_addr(
        dut_if, model, rob_tag=head_tag, address=mmio_addr, is_mmio=True
    )

    # The MMIO load is the ROB head. i_sq_empty stays 0 (reset default) so a
    # match/no-forward response fences the staged hog.
    dut_if.drive_rob_head_tag(head_tag)

    head_issued = False
    for _ in range(80):
        # Fence the staging slot only while the hog holds it. The head MMIO
        # load is oldest, has no older store, and issues.
        sq_check = dut_if.read_sq_check()
        dut_if.drive_sq_all_older_known(True)
        if sq_check["valid"] and sq_check["rob_tag"] == hog_tag:
            dut_if.drive_sq_forward(match=True, can_forward=False)
        else:
            dut_if.drive_sq_forward(match=False, can_forward=False)

        await Timer(1, unit="ns")
        mem_req = dut_if.read_mem_request()
        if mem_req["en"] and mem_req["addr"] == mmio_addr:
            head_issued = True
            break
        await dut_if.step()

    assert head_issued, (
        "ROB-head MMIO load never issued: it was starved behind younger loads "
        "monopolizing the sq_check staging slot / stored-scan candidate "
        "(head-priority MMIO preemption missing from head_mem_stored)"
    )


# ============================================================================
# Overlapped cached-tier loads (one slot each)
# ============================================================================
async def _launch_cached(
    dut_if: LQInterface,
    model: LQModel,
    rob_tag: int,
    address: int,
    *,
    head: int = 1,
    parked: bool = False,
) -> int:
    """Check one cached launch and return its predicted response slot."""
    await alloc_and_addr(dut_if, model, rob_tag=rob_tag, address=address)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if)
    assert mem_req["en"], f"cached load tag {rob_tag} did not launch"
    assert mem_req["addr"] == address
    key = check_read(dut_if, model, mem_req, head=head, parked=parked)
    assert key != FAST
    await dut_if.step()
    return key


async def drain_cached_loads(dut_if: LQInterface, model: LQModel) -> None:
    """Finish outstanding reads one at a time, including killed generations."""
    for key, owner in list(model.reads.items()):
        beat = 0xC0DE_0000_4321_0000 + owner.entry.generation
        drive_reply(dut_if, model, key, beat)
        await dut_if.step()
        dut_if.clear_mem_response()
        if owner.drop:
            assert not dut_if.read_fu_complete().valid
        else:
            await checked_completion(dut_if, model)
    assert dut_if.empty and not dut_if.mem_outstanding and not model.reads
    assert not dut_if.read_fu_complete().valid


@cocotb.test()
async def test_late_reply_after_replacement_release(dut: Any) -> None:
    """Only a surviving owner can buffer a late beat behind a held result."""
    port, model = await setup(dut)
    for kill in (False, True):
        await port.reset_dut()
        model.reset()
        port.drive_rob_head_tag(1)
        port.drive_sq_empty(True)
        first = await _launch_cached(port, model, 6, CACHED_BASE + 0x1980)
        await step_past_probe_verdict(port, CACHED_BASE + 0x1980)
        # Full recovery also restarts allocation at row zero. A selective
        # flush through tag 6 preserves both the owner and allocation cursor.
        if kill:
            port.drive_flush_all()
            model.flush_all()
        else:
            port.drive_partial_flush(6)
            model.partial_flush(6, 1)
        await port.step()
        port.clear_flush_all()
        port.clear_partial_flush()
        assert model.reads[first].drop == kill

        # When killed, reuse the same tag and physical entry. Return the new
        # data first so the row is already released when the old beat arrives.
        tag = 6 if kill else 7
        second = await _launch_cached(port, model, tag, CACHED_BASE + 0x1A00)
        await step_past_probe_verdict(port, CACHED_BASE + 0x1A00)
        assert second != first
        assert int(dut.lq_valid.value) == (1 if kill else 3)
        drive_reply(port, model, second, 0x1234_5678)
        await port.step()
        port.clear_mem_response()
        held = model.get_fu_complete()
        assert held.valid and held.tag == tag and port.read_fu_complete() == held
        assert int(dut.lq_valid.value) == (0 if kill else 1)
        assert not int(dut.lq_data_valid.value)

        drive_reply(port, model, first, 0xDEAD_BEEF)
        await Timer(1, unit="ns")
        assert bool(dut.accept_mem_response.value) == (not kill)
        assert port.read_fu_complete() == held
        await port.step()
        port.clear_mem_response()
        assert int(dut.lq_data_valid.value) == (0 if kill else 1)
        assert port.read_fu_complete() == held
        await port.accept_fu_complete()
        model.free_cdb_entry()
        if not kill:
            result = await checked_completion(port, model)
            assert result.tag == 6 and result.value == 0xDEAD_BEEF
        assert not model.reads and port.empty and not port.mem_outstanding
        for _ in range(3):
            assert (
                not port.read_fu_complete().valid and not port.read_mem_request()["en"]
            )
            await port.step()


@cocotb.test()
async def test_two_cached_loads_overlap_and_complete_out_of_order(dut: Any) -> None:
    """Two cached loads launch back to back; the younger answers first."""
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    first = await _launch_cached(dut_if, model, rob_tag=1, address=0x8000_1000)
    second = await _launch_cached(dut_if, model, rob_tag=2, address=0x8000_2000)
    assert first != second, "both loads took the same cached slot"

    # The younger load's response lands first and completes it.
    drive_reply(dut_if, model, second, word_image(0, 0x2222_2222))
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 2 and result.value == 0x2222_2222
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()

    drive_reply(dut_if, model, first, word_image(0, 0x1111_1111))
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == 0x1111_1111
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    await dut_if.step()
    assert dut_if.empty


@cocotb.test()
async def test_partial_flush_kills_only_the_younger_cached_slot(dut: Any) -> None:
    """A partial flush drains the younger slot's response and keeps the older one."""
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    older = await _launch_cached(dut_if, model, rob_tag=1, address=0x8000_1100)
    younger = await _launch_cached(dut_if, model, rob_tag=6, address=0x8000_2200)

    # Flush everything younger than tag 3: tag 6 dies, tag 1 survives.
    dut_if.drive_partial_flush(flush_tag=3, early_recovery=True)
    model.partial_flush(3, 1)
    await dut_if.step()
    dut_if.clear_partial_flush()
    await dut_if.step()

    # The dead slot's response is drained without a completion.
    drive_reply(dut_if, model, younger, word_image(0, 0x6666_6666))
    await Timer(1, unit="ns")
    assert not dut_if.read_fu_complete().valid
    await dut_if.step()
    dut_if.clear_mem_response()
    assert not (await wait_for_fu_complete(dut_if, max_cycles=2)).valid

    # The survivor completes normally.
    drive_reply(dut_if, model, older, word_image(0, 0x1234_5678))
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == 0x1234_5678
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


@cocotb.test()
async def test_flush_cycle_cached_response_does_not_hide_fast_kill(dut: Any) -> None:
    """A cached response must not mask a same-cycle partial flush of the fast load.

    The fast tracker uses its launch snapshot for the flush comparison.
    The response mux selects the answering cached slot, so using that tag
    would miss the fast load's kill and let its later response complete.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    older = await _launch_cached(dut_if, model, rob_tag=1, address=0x8000_1100)

    # A younger fast-tier load launches and is left waiting for its response.
    await alloc_and_addr(dut_if, model, rob_tag=6, address=0x0000_1100)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    fast_req = await wait_for_mem_request(dut_if)
    assert fast_req["en"] and fast_req["addr"] == 0x0000_1100
    check_read(dut_if, model, fast_req, head=1)
    await dut_if.step()

    # Same cycle: flush everything younger than tag 3 (kills tag 6) while the
    # older cached slot answers.
    dut_if.drive_partial_flush(flush_tag=3, early_recovery=True)
    model.partial_flush(3, 1)
    drive_reply(dut_if, model, older, word_image(0, 0x1111_1111))
    await dut_if.step()
    dut_if.clear_partial_flush()
    dut_if.clear_mem_response()
    # The fast tracker is killed but still owes a response to drain.
    # Its LQ entry may be reallocated before that response arrives.
    assert not bool(dut.mem_outstanding.value), (
        "flushed fast load still counted as outstanding"
    )
    assert bool(dut.drop_mem_response_pending.value), (
        "stale fast response drain not armed"
    )
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == 0x1111_1111
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()

    # The flushed fast load's response lands later and must be drained.
    drive_reply(dut_if, model, FAST, word_image(0, 0x6666_6666))
    await Timer(1, unit="ns")
    assert not dut_if.read_fu_complete().valid, (
        "stale fast-tier response completed a flushed load"
    )
    await dut_if.step()
    dut_if.clear_mem_response()
    assert not (await wait_for_fu_complete(dut_if, max_cycles=3)).valid


@cocotb.test()
async def test_full_flush_frees_the_router_canceled_cached_slot(dut: Any) -> None:
    """Full flush frees the slot of a cached request still parked in the router.

    The router cancels the unaccepted request. Marking the slot for draining
    would leak a credit because no response can arrive.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    parked = await _launch_cached(
        dut_if, model, rob_tag=1, address=0x8000_1500, parked=True
    )
    # The router holds the request unaccepted (as when a write holds the port)
    # and reports it pending.
    dut_if.drive_mem_request_pending(True)
    await dut_if.step()
    dut_if.drive_flush_all()
    model.flush_all()
    assert not model.reads
    await dut_if.step()
    dut_if.clear_flush_all()
    dut_if.drive_mem_request_pending(False)
    await dut_if.step()

    # Every slot is available again: four cached loads launch back to back and
    # the canceled request's slot is among them.
    ids = set()
    for k in range(4):
        launch = await _launch_cached(
            dut_if, model, rob_tag=k + 1, address=0x8000_6000 + k * 0x100
        )
        ids.add(launch)
    assert ids == {0, 1, 2, 3}, f"cached slots after the flush: {sorted(ids)}"
    assert parked in ids
    await drain_cached_loads(dut_if, model)


@cocotb.test()
async def test_held_cached_response_skips_one_launch(dut: Any) -> None:
    """A held cached response blocks the following cycle's launch.

    Registering this hold prevents repeated fast launches from starving the
    cached response. Launches resume the cycle after the hold clears.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    # Stage a ready cached load, but assert the held flag as it is about to go.
    await alloc_and_addr(dut_if, model, rob_tag=1, address=0x8000_1700)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_cached_resp_held(True)
    await dut_if.step()
    dut_if.drive_cached_resp_held(False)
    await Timer(1, unit="ns")
    assert not dut_if.read_mem_request()["en"], (
        "launch not skipped after a held response"
    )
    await dut_if.step()
    await Timer(1, unit="ns")
    req = dut_if.read_mem_request()
    assert req["en"] and req["addr"] == 0x8000_1700, (
        "launch did not resume after the hold"
    )


@cocotb.test()
async def test_store_invalidation_guards_only_the_hit_slot(dut: Any) -> None:
    """A store into one in-flight line suppresses that slot's L0 fill only."""
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    hit = await _launch_cached(dut_if, model, rob_tag=1, address=0x8000_1300)
    clean = await _launch_cached(dut_if, model, rob_tag=2, address=0x8000_2300)

    # A store write hits the first load's dword while both loads are in flight.
    dut_if.drive_cache_invalidate(0x8000_1300)
    model.invalidate(0x8000_1300)
    await dut_if.step()
    dut_if.clear_cache_invalidate()

    # The clean slot's response fills L0; the hit slot's response must not.
    drive_reply(dut_if, model, clean, word_image(0, 0xC1EA_0000))
    await Timer(1, unit="ns")
    assert bool(dut.o_l0_fill.value), "unaffected slot's response did not fill L0"
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 2
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()

    drive_reply(dut_if, model, hit, word_image(0, 0x0BAD_0000))
    await Timer(1, unit="ns")
    assert not bool(dut.o_l0_fill.value), "stale line filled L0 after a store hit it"
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 1 and result.value == 0x0BAD_0000
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


@cocotb.test()
async def test_cached_slots_full_blocks_launch_until_a_response(dut: Any) -> None:
    """With every cached slot busy, the next load waits for a slot to free.

    When the queue has no more entries than cached slots, filling the slots
    fills the queue. A partial flush then frees the youngest load's entry while
    its slot still waits for the flushed load's response, and the load
    allocated next must wait for a slot.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)
    dut_if.drive_sq_empty(True)
    dut_if.drive_mem_request_pending(False)

    slots = CACHED_SLOTS
    assert 1 << len(dut.o_mem_read_id) == slots
    launches = []
    for k in range(slots):
        launches.append(
            await _launch_cached(
                dut_if, model, rob_tag=k + 1, address=0x8000_4000 + k * 0x100
            )
        )
    assert len(set(launches)) == slots, "slot ids not distinct"

    if LQ_DEPTH <= slots:
        # Keep tags 1..slots-1 and flush the youngest load.
        dut_if.drive_partial_flush(flush_tag=slots - 1)
        model.partial_flush(flush_tag=slots - 1, rob_head_tag=1)
        await dut_if.step()
        dut_if.clear_partial_flush()

    await alloc_and_addr(dut_if, model, rob_tag=slots + 1, address=0x8000_5000)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    for cycle in range(4):
        await Timer(1, unit="ns")
        assert not dut_if.read_mem_request()["en"], (
            f"cycle {cycle}: launched with no free slot"
        )
        await dut_if.step()

    # Free one slot: the waiting load launches into it (before its completion
    # is even drained from the CDB stage).
    drive_reply(dut_if, model, launches[2], word_image(0, 0xAAAA_0000))
    await dut_if.step()
    dut_if.clear_mem_response()
    mem_req = await wait_for_mem_request(dut_if, max_cycles=6)
    assert mem_req["en"] and mem_req["addr"] == 0x8000_5000
    assert int(mem_req["id"]) == launches[2], "freed slot was not reused"
    check_read(dut_if, model, mem_req, head=1)
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 3
    assert result == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    await drain_cached_loads(dut_if, model)


async def enter_normal_amo_compute(
    dut_if: LQInterface, *, address: int = 0x8000_0104, tag: int = 5
) -> None:
    """Accept a cached upper-word AMOADD response and stop in COMPUTE."""
    from .lq_interface import AMOADD_W

    dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD, is_amo=True, amo_op=AMOADD_W)
    await dut_if.step()
    dut_if.clear_alloc()
    dut_if.drive_addr_update(rob_tag=tag, address=address, amo_rs2=3)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_rob_head_tag(tag)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_sq_committed_empty(True)
    request = await wait_for_mem_request(dut_if, max_cycles=8)
    assert request["en"] and request["addr"] == address
    await dut_if.step()
    dut_if.drive_mem_response(0xFFFF_FFFE_1234_5678, cached=cached_address(address))
    await dut_if.step()
    dut_if.clear_mem_response()
    assert int(dut_if.dut.amo_state.value) == 2
    assert not dut_if.read_amo_mem_write()["en"]


@cocotb.test()
async def test_normal_amo_compute_widths_and_stalls(dut: Any) -> None:
    """Every normal AMO computes from its captured W or D operands, in either W lane."""
    dut_if, _ = await setup(dut)
    from . import lq_interface as ops

    functions = {
        "SWAP": lambda old, rs2: rs2,
        "ADD": lambda old, rs2: old + rs2,
        "XOR": lambda old, rs2: old ^ rs2,
        "AND": lambda old, rs2: old & rs2,
        "OR": lambda old, rs2: old | rs2,
    }
    tag = 0
    for kind, function in functions.items():
        for size, lane in (
            (MEM_SIZE_WORD, 0),
            (MEM_SIZE_WORD, 1),
            (MEM_SIZE_DOUBLE, 0),
        ):
            is_d = size == MEM_SIZE_DOUBLE
            old = 0xFFFF_FFFF_FFFF_FFFE if is_d else 0xFFFF_FFFE
            rs2 = 0x0123_4567_89AB_CDEF if kind != "ADD" else 3
            mask = MASK64 if is_d else MASK32
            address = 0xA000 + tag * 16 + lane * 4
            response = (
                old
                if is_d
                else ((old << 32) | 0x1234_5678 if lane else (0x1234_5678 << 32) | old)
            )
            dut_if.drive_alloc(
                rob_tag=tag,
                size=size,
                is_amo=True,
                amo_op=getattr(ops, f"AMO{kind}_{'D' if is_d else 'W'}"),
            )
            await dut_if.step()
            dut_if.clear_alloc()
            dut_if.drive_addr_update(rob_tag=tag, address=address, amo_rs2=rs2)
            await dut_if.step()
            dut_if.clear_addr_update()
            await complete_prepared_amo(
                dut_if,
                rob_tag=tag,
                address=address,
                old_value=old,
                expected_write=function(old, rs2) & mask,
                size=size,
                description=f"{kind} size{size} lane{lane}",
                stall_cycles=3,
                response_beat=response,
            )
            tag += 1


@cocotb.test()
async def test_amo_compute_retains_coherence_and_ignores_premature_done(
    dut: Any,
) -> None:
    """An AMO in AMO_COMPUTE keeps DMA admission busy and cannot complete early.

    Its response slot is already free, so a repeated response and an early
    write-done must not change its result or retire it.
    """
    dut_if, _ = await setup(dut)
    address = 0x8000_0104
    dut.i_coh_query_addr.value = address
    await enter_normal_amo_compute(dut_if, address=address)
    assert int(dut.cs_valid.value) == 0, "Response slot should already be free"
    assert bool(dut.o_coh_query_busy.value), "Compute opened a DMA admission gap"
    assert not dut_if.read_fu_complete().valid
    assert not int(dut.lq_data_valid.value)
    assert not bool(dut.amo_cache_inv.value)
    assert not int(dut.dep_done_oh.value)

    # Repeat the already-consumed response with hostile data and an early done.
    # Neither has an active response tracker or write request, so neither
    # may retire this AMO.
    dut_if.drive_mem_response(0x1111_2222_3333_4444, cached=True)
    dut_if.drive_amo_mem_write_done(True)
    await dut_if.step()
    dut_if.clear_mem_response()
    dut_if.drive_amo_mem_write_done(False)
    await Timer(1, unit="ns")
    write = dut_if.read_amo_mem_write()
    assert write["en"] and write["addr"] == address
    assert write["data"] == wbeat(1), "Compute used a newer response operand"
    assert not dut_if.read_fu_complete().valid
    assert not int(dut.lq_data_valid.value), "Premature done completed the AMO"
    assert bool(dut.o_coh_query_busy.value)
    for _ in range(3):
        await dut_if.step()
        assert dut_if.read_amo_mem_write() == write
        assert bool(dut.o_coh_query_busy.value)
    dut_if.drive_amo_mem_write_done(True)
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)
    result = await wait_for_fu_complete(dut_if, max_cycles=8)
    assert result.valid and result.tag == 5
    assert result.value == sign_extend_to_xlen(0xFFFF_FFFE, 32)
    await accept_fu_complete(dut_if)
    await dut_if.step()
    assert not bool(dut.o_coh_query_busy.value)


@cocotb.test()
async def test_amo_compute_canceled_before_write(dut: Any) -> None:
    """A full flush, reset, or killing partial flush cancels an AMO in AMO_COMPUTE.

    Write-done is also raised early, in the kill cycle.
    """
    dut_if, _ = await setup(dut)
    for kill in ("full", "reset", "partial", "partial_all"):
        await dut_if.reset_dut()
        await enter_normal_amo_compute(dut_if)
        dut_if.drive_amo_mem_write_done(True)
        if kill == "full":
            dut_if.drive_flush_all()
        elif kill == "reset":
            dut.i_rst_n.value = 0
        elif kill == "partial":
            # Exercise the LQ's own kill logic. In the core the AMO is at the
            # ROB head, so no partial flush reaches it.
            dut_if.drive_rob_head_tag(4)
            dut_if.drive_partial_flush(4, early_recovery=True)
        else:
            dut_if.drive_partial_flush(4)  # head 5 == flush_tag + 1: flush_all_entries
        await dut_if.step()
        dut_if.clear_flush_all()
        dut_if.clear_partial_flush()
        dut_if.drive_amo_mem_write_done(False)
        dut.i_rst_n.value = 1
        for _ in range(4):
            await Timer(1, unit="ns")
            assert not dut_if.read_amo_mem_write()["en"], f"{kill}: killed AMO wrote"
            assert not dut_if.read_fu_complete().valid, (
                f"{kill}: the killed AMO completed"
            )
            assert not bool(dut.amo_cache_inv.value)
            await dut_if.step()
        assert dut_if.empty


@cocotb.test()
async def test_amo_compute_survives_younger_partial_flush(dut: Any) -> None:
    """A partial flush of younger entries leaves an AMO in AMO_COMPUTE intact."""
    dut_if, _ = await setup(dut)
    await enter_normal_amo_compute(dut_if)
    dut_if.drive_partial_flush(6, early_recovery=True)
    await dut_if.step()
    dut_if.clear_partial_flush()
    write = dut_if.read_amo_mem_write()
    assert write["en"] and write["data"] == wbeat(1)
    dut_if.drive_amo_mem_write_done(True)
    await dut_if.step()
    dut_if.drive_amo_mem_write_done(False)
    result = await wait_for_fu_complete(dut_if, max_cycles=8)
    assert result.valid and result.tag == 5
    await accept_fu_complete(dut_if)


@cocotb.test(skip=os.environ.get("FROST_TEST_PREPARE_LOAD_WHILE_BUSY", "1") != "1")
async def test_busy_port_prepares_load_without_probe_or_launch(dut: Any) -> None:
    """While the memory port is busy, a load may be staged but goes no further.

    It must not probe the SQ, complete from the L0, or launch until the port frees.
    """
    dut_if, model = await setup(dut)
    address = 0x1800
    dut_if.drive_mem_bus_busy(True)
    dut_if.drive_sq_empty(False)
    dut_if.drive_sq_all_older_known(False)
    dut_if.clear_sq_forward()
    await alloc_and_addr(dut_if, model, rob_tag=3, address=address)
    for _ in range(6):
        assert not dut_if.read_mem_request()["en"]
        assert not dut_if.read_sq_check()["valid"]
        assert not int(dut.o_sq_check_capture_valid.value)
        assert not dut_if.read_fu_complete().valid
        await dut_if.step()
    assert int(dut.sq_check_pending.value), "Busy port prevented inert load staging"
    assert int(dut.sq_check_addr_q.value) == address

    dut_if.drive_mem_bus_busy(False)
    await Timer(1, unit="ns")
    check = dut_if.read_sq_check()
    assert check["valid"] and check["addr"] == address
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await dut_if.step()
    request = dut_if.read_mem_request()
    assert request["en"] and request["addr"] == address
    await dut_if.step()
    dut_if.drive_mem_response(0x1234ABCD)
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 3 and result.value == 0x1234ABCD


@cocotb.test()
async def test_cached_response_with_zero_block_does_not_fill_l0(dut: Any) -> None:
    """A same-cycle block invalidation kills every dword's fill write and valid bit."""
    dut_if, model = await setup(dut)
    block = 0x8000_4000
    # Start with the upper sector to expose a dword-only kill immediately.
    # The adjacent block is a control: its response must still fill.
    for offset in (32, 0, 8, 16, 24, 40, 48, 56, 64):
        await dut_if.reset_dut()
        model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
        dut_if.drive_sq_empty(True)
        dut_if.drive_mem_request_pending(False)
        key = await _launch_cached(dut_if, model, 1, block + offset, head=0)
        dut_if.drive_cache_invalidate(block, block=True)
        for dword in range(block, block + 64, 8):
            model.invalidate(dword)
        drive_reply(dut_if, model, key, word_image(0, 0x1234_5678))
        await Timer(1, unit="ns")
        keep = offset == 64
        assert bool(dut.o_l0_fill.value) == keep
        assert bool(dut.cache_fill_write.value) == keep, (
            "The L0 RAM write kill must cover the same block as its valid bits",
            offset,
        )
        await dut_if.step()
        dut_if.clear_cache_invalidate()
        dut_if.clear_mem_response()
        result = await wait_for_fu_complete(dut_if)
        assert result.valid and result.tag == 1 and result.value == 0x1234_5678
        assert result == model.get_fu_complete()
        await accept_fu_complete(dut_if)
        model.free_cdb_entry()


@cocotb.test()
async def test_flh_memory_and_l0_boxing(dut: Any) -> None:
    """Each halfword lane is boxed on memory responses and warm L0 hits."""
    dut_if, model = await setup(dut)
    beat = 0xFE55_7C01_3C00_8000
    for cached in (False, True):
        for offset in (0, 2, 4, 6):
            await dut_if.reset_dut()
            model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
            address = (0x8000_7000 if cached else 0x7000) + offset
            expected = (MASK64 ^ 0xFFFF) | ((beat >> (8 * offset)) & 0xFFFF)
            await alloc_and_addr(
                dut_if,
                model,
                rob_tag=1,
                address=address,
                is_fp=True,
                size=MEM_SIZE_HALF,
            )
            dut_if.drive_sq_all_older_known(True)
            dut_if.drive_sq_forward(match=False, can_forward=False)
            request = await wait_for_mem_request(dut_if)
            assert request["en"] and request["addr"] == address
            key = check_read(dut_if, model, request)
            await dut_if.step()
            await step_past_probe_verdict(dut_if, address)
            drive_reply(dut_if, model, key, beat)
            await dut_if.step()
            dut_if.clear_mem_response()
            result = await wait_for_fu_complete(dut_if)
            assert result.valid and result.value == expected, (cached, offset, result)
            assert result == model.get_fu_complete()
            model.free_cdb_entry()
            await accept_fu_complete(dut_if)
            if not cached:
                await alloc_and_addr(
                    dut_if,
                    model,
                    rob_tag=2,
                    address=address,
                    is_fp=True,
                    size=MEM_SIZE_HALF,
                )
                dut_if.drive_sq_all_older_known(True)
                result = await complete_warm_load(dut_if, model)
                assert result.value == expected, (offset, result)


@cocotb.test()
async def test_half_forwarding_and_queued_boxing(dut: Any) -> None:
    """Forwarded halfwords retain raw bits for FP and signed or unsigned loads."""
    if not SQ_FORWARD_FAST_PATH:
        return
    dut_if, model = await setup(dut)
    beat = 0xFE55_7C01_3C00_8000
    for blocked in (False, True):
        for offset in (0, 2, 4, 6):
            for kind in ("fp", "signed", "unsigned"):
                await dut_if.reset_dut()
                model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
                if blocked:
                    await alloc_and_addr(dut_if, model, rob_tag=0, address=0x6000)
                    dut_if.drive_sq_all_older_known(True)
                    dut_if.drive_sq_forward(match=False, can_forward=False)
                    request = await wait_for_mem_request(dut_if)
                    assert request["en"]
                    await dut_if.step()
                    dut_if.drive_mem_response(0x12345678)
                    await dut_if.step()
                    dut_if.clear_mem_response()
                    held = await wait_for_fu_complete(dut_if)
                    assert held.valid
                await alloc_and_addr(
                    dut_if,
                    model,
                    rob_tag=1,
                    address=0x7000 + offset,
                    is_fp=kind == "fp",
                    size=MEM_SIZE_HALF,
                    sign_ext=kind == "signed",
                )
                dut_if.drive_sq_all_older_known(True)
                dut_if.drive_sq_forward(match=True, can_forward=True, data=beat)
                check = await wait_for_sq_check(dut_if)
                assert check["valid"]
                for _ in range(8):
                    assert not dut_if.read_mem_request()["en"]
                    await dut_if.step()
                if blocked:
                    assert dut_if.read_fu_complete() == held
                    await accept_fu_complete(dut_if)
                result = await wait_for_fu_complete(dut_if)
                raw = (beat >> (8 * offset)) & 0xFFFF
                expected = (
                    (MASK64 ^ 0xFFFF) | raw
                    if kind == "fp"
                    else sign_extend_to_xlen(raw, 16)
                    if kind == "signed"
                    else raw
                )
                assert result.valid and result.tag == 1 and result.value == expected, (
                    blocked,
                    offset,
                    kind,
                    result,
                    expected,
                )
                dut_if.clear_sq_forward()
                await accept_fu_complete(dut_if)


# ============================================================================
# Launch during the probe (PROBE_LAUNCH)
# ============================================================================
PROBE_ADDRESS = CACHED_BASE + 0x5A40


async def stage_probed_dword_load(
    dut_if: LQInterface, rob_tag: int, address: int = PROBE_ADDRESS
) -> None:
    """Stage a dword load and step to its first probe cycle."""
    model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
    await alloc_and_addr(dut_if, model, rob_tag, address, size=MEM_SIZE_DOUBLE)
    check = await wait_for_sq_check(dut_if)
    assert check["valid"] and check["rob_tag"] == rob_tag


async def expect_no_completion(dut_if: LQInterface, cycles: int) -> None:
    """Step `cycles` times; no result and no memory read may appear."""
    for _ in range(cycles):
        await Timer(1, unit="ns")
        assert not dut_if.read_fu_complete().valid, "unexpected completion"
        assert not dut_if.read_mem_request()["en"], "unexpected memory read"
        await dut_if.step()


@cocotb.test()
async def test_probe_launch_clean_verdict_keeps_read(dut: Any) -> None:
    """A clean probe keeps the read launched during it, one cycle early."""
    dut_if, _ = await setup(dut)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await stage_probed_dword_load(dut_if, rob_tag=5)
    request = dut_if.read_mem_request()
    assert request["en"] == PROBE_LAUNCH, "the read launches in the probe cycle"
    if not PROBE_LAUNCH:
        await dut_if.step()
        request = dut_if.read_mem_request()
        assert request["en"], "the read launches in the verdict cycle"
    assert request["addr"] == PROBE_ADDRESS
    assert request["size"] == MEM_SIZE_DOUBLE and request["id"] == 0
    # Answer two cycles after the launch, as the L1D does at the earliest.
    await dut_if.step()
    await dut_if.step()
    value = 0x1357_9BDF_2468_ACE0
    dut_if.drive_mem_response(value, cached=True, slot=0)
    await dut_if.step()
    dut_if.clear_mem_response()
    result = dut_if.read_fu_complete()
    assert result.valid and result.tag == 5 and result.value == value
    await accept_fu_complete(dut_if)
    await expect_no_completion(dut_if, 6)
    assert dut_if.empty


@cocotb.test(skip=not (PROBE_LAUNCH and RVY))
@cocotb.parametrize(cap=[False, True])
async def test_probe_launch_after_a_block_store(dut: Any, cap: bool) -> None:
    """Hold probe launches for a cbo.zero's twin; a capability store has none."""
    dut_if, _ = await setup(dut)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    block = CACHED_BASE + 0x7000
    # The write to the block's lower sector enters the L1D's store buffer.
    dut.i_cache_invalidate_valid.value = 1
    dut.i_cache_invalidate_addr.value = block
    dut.i_cache_invalidate_block.value = 1
    dut.i_cache_invalidate_cap.value = int(cap)
    dut.i_coherent_store_push.value = 1
    dut.i_coherent_store_push_addr.value = block
    await dut_if.step()
    dut.i_cache_invalidate_valid.value = 0
    dut.i_cache_invalidate_block.value = 0
    dut.i_cache_invalidate_cap.value = 0
    dut.i_coherent_store_push.value = 0
    for _ in range(20):
        await dut_if.step()
    await stage_probed_dword_load(dut_if, rob_tag=5)
    assert dut_if.read_mem_request()["en"] == cap


@cocotb.test(skip=not PROBE_LAUNCH)
async def test_probe_invalidate_during_cached_launch(dut: Any) -> None:
    """Invalidate an outstanding line while a different SQ probe launches."""
    interface, _ = await setup(dut)
    interface.drive_sq_all_older_known(True)
    interface.drive_sq_forward(match=False, can_forward=False)
    await stage_probed_dword_load(interface, 5)
    first = interface.read_mem_request()
    assert first["en"] and first["addr"] == PROBE_ADDRESS
    await interface.step()
    await interface.step()

    await stage_probed_dword_load(interface, 6, PROBE_ADDRESS + 64)
    dut.i_coh_inval_valid.value = 1
    dut.i_coh_inval_addr.value = PROBE_ADDRESS
    await Timer(1, unit="ns")
    second = interface.read_mem_request()
    assert second["en"] and second["addr"] == PROBE_ADDRESS + 64
    assert first["id"] != second["id"]
    assert int(dut.probe_launch_fire.value)
    assert int(dut.cs_capture.value) == 1 << second["id"]
    assert int(dut.cs_coh_inval_now.value) == 1 << first["id"]
    await interface.step()
    dut.i_coh_inval_valid.value = 0
    assert int(dut.cs_inval.value) == 1 << first["id"]
    dut._log.info(
        "Invalidated slot %d alongside cached launch %d", first["id"], second["id"]
    )
    await interface.step()
    for req, tag, value in (
        (first, 5, 0x1122334455667788),
        (second, 6, 0xFEEDCAFEBEEF),
    ):
        interface.drive_mem_response(value, dword=True, cached=True, slot=req["id"])
        await Timer(1, unit="ns")
        assert int(dut.o_l0_fill.value) == (req is second)
        await interface.step()
        interface.clear_mem_response()
        result = interface.read_fu_complete()
        assert result.valid and result.tag == tag and result.value == value
        await accept_fu_complete(interface)
    await expect_no_completion(interface, 4)
    assert interface.empty


@cocotb.test()
async def test_probe_launch_forward_drops_read(dut: Any) -> None:
    """A forwarding verdict completes the load and drains the early read."""
    if not SQ_FORWARD_FAST_PATH:
        return
    dut_if, _ = await setup(dut)
    forwarded = 0x0F1E_2D3C_4B5A_6978
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=True, can_forward=True, data=forwarded)
    await stage_probed_dword_load(dut_if, rob_tag=6)
    request = dut_if.read_mem_request()
    assert request["en"] == PROBE_LAUNCH
    if PROBE_LAUNCH:
        assert request["addr"] == PROBE_ADDRESS
        assert request["size"] == MEM_SIZE_DOUBLE and request["id"] == 0
    await dut_if.step()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 6 and result.value == forwarded
    dut_if.clear_sq_forward()
    if PROBE_LAUNCH:
        # The dropped read's response must not replace or repeat the result.
        dut_if.drive_mem_response(0xDEAD_BEEF_DEAD_BEEF, cached=True, slot=0)
        await dut_if.step()
        dut_if.clear_mem_response()
        assert dut_if.read_fu_complete() == result
    await accept_fu_complete(dut_if)
    await expect_no_completion(dut_if, 6)
    assert dut_if.empty


@cocotb.test()
async def test_probe_launch_block_relaunches(dut: Any) -> None:
    """A blocking verdict drains the early read; the load launches again."""
    dut_if, _ = await setup(dut)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=True, can_forward=False)
    await stage_probed_dword_load(dut_if, rob_tag=7)
    request = dut_if.read_mem_request()
    assert request["en"] == PROBE_LAUNCH
    if PROBE_LAUNCH:
        assert request["addr"] == PROBE_ADDRESS
        assert request["size"] == MEM_SIZE_DOUBLE and request["id"] == 0
    await dut_if.step()
    if PROBE_LAUNCH:
        # After the verdict cycle, the response of the dropped read arrives
        # while the load waits.
        await expect_no_completion(dut_if, 1)
        dut_if.drive_mem_response(0xDEAD_BEEF_DEAD_BEEF, cached=True, slot=0)
        await dut_if.step()
        dut_if.clear_mem_response()
    await expect_no_completion(dut_if, 4)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    relaunch = await wait_for_mem_request(dut_if)
    assert relaunch["en"] and relaunch["addr"] == PROBE_ADDRESS
    assert relaunch["size"] == MEM_SIZE_DOUBLE and relaunch["id"] == 0
    await dut_if.step()
    value = 0x2468_ACE0_1357_9BDF
    dut_if.drive_mem_response(value, cached=True, slot=0)
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 7 and result.value == value
    await accept_fu_complete(dut_if)
    await expect_no_completion(dut_if, 6)
    assert dut_if.empty


@cocotb.test()
async def test_probe_launch_verdict_cycle_response_is_drained(dut: Any) -> None:
    """A response in the verdict cycle is drained and the load relaunches."""
    if not PROBE_LAUNCH:
        return
    dut_if, _ = await setup(dut)
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    await stage_probed_dword_load(dut_if, rob_tag=8)
    request = dut_if.read_mem_request()
    assert request["en"] and request["addr"] == PROBE_ADDRESS
    assert request["size"] == MEM_SIZE_DOUBLE and request["id"] == 0
    await dut_if.step()
    dut_if.drive_mem_response(0xDEAD_BEEF_DEAD_BEEF, cached=True, slot=0)
    await dut_if.step()
    dut_if.clear_mem_response()
    assert not dut_if.read_fu_complete().valid, "the drained response completed"
    relaunch = await wait_for_mem_request(dut_if, max_cycles=6)
    assert relaunch["en"] and relaunch["addr"] == PROBE_ADDRESS
    assert relaunch["size"] == MEM_SIZE_DOUBLE and relaunch["id"] == 0
    await dut_if.step()
    await dut_if.step()
    value = 0x1111_2222_3333_4444
    dut_if.drive_mem_response(value, cached=True, slot=0)
    await dut_if.step()
    dut_if.clear_mem_response()
    result = await wait_for_fu_complete(dut_if)
    assert result.valid and result.tag == 8 and result.value == value
    await accept_fu_complete(dut_if)
    await expect_no_completion(dut_if, 6)
    assert dut_if.empty


@cocotb.test()
async def test_probe_launch_excludes_uncached_and_lr(dut: Any) -> None:
    """Loads below the cached tier and LRs read memory only after the verdict."""
    from .lq_interface import LR_D

    dut_if, _ = await setup(dut)
    for kind in ("uncached", "lr.d"):
        await dut_if.reset_dut()
        address = 0x5A40 if kind == "uncached" else PROBE_ADDRESS
        dut_if.drive_rob_head_tag(9)
        dut_if.drive_alloc(
            9,
            size=MEM_SIZE_DOUBLE,
            is_lr=kind == "lr.d",
            amo_op=LR_D if kind == "lr.d" else 0,
        )
        await dut_if.step()
        dut_if.clear_alloc()
        dut_if.drive_addr_update(9, address)
        await dut_if.step()
        dut_if.clear_addr_update()
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        check = await wait_for_sq_check(dut_if)
        assert check["valid"]
        assert not dut_if.read_mem_request()["en"], f"{kind}: read during the probe"
        await dut_if.step()
        request = dut_if.read_mem_request()
        assert request["en"] and request["addr"] == address, kind
        await dut_if.step()
        dut_if.drive_mem_response(0x5555_6666_7777_8888, cached=kind != "uncached")
        await dut_if.step()
        dut_if.clear_mem_response()
        result = await wait_for_fu_complete(dut_if)
        assert result.valid and result.value == 0x5555_6666_7777_8888, kind
        await accept_fu_complete(dut_if)


# ============================================================================
# Hole reuse must not starve an older ready load behind a younger staged load
# ============================================================================
@cocotb.test()
async def test_hole_reuse_does_not_starve_older_ready_load(dut: Any) -> None:
    """An older ready load evicts a younger blocked staged load despite hole reuse.

    Physical slot layout after freeing and reusing slot 1:
      slot 0: anchor load (tag 2, unaddressed)
      slot 1: youngest load (tag 7, ready, reused hole ahead of slot 2 in ring order)
      slot 2: older load (tag 4, ready, NOT at ROB head)
      slot 3: staged younger load (tag 6, blocked by an older unresolved store)
      slots 4..7: younger unaddressed loads (tags 8..11)
    With ROB head at tag 1 (representing draining MMIO stores), tag 4 is older
    than staged tag 6 and must evict it from sq_check even though slot 1 holds
    a ready younger load ahead of slot 2 in physical ring order.
    """
    dut_if, model = await setup(dut)
    dut_if.drive_rob_head_tag(1)

    for tag in (2, 3, 4, 6, 8, 9, 10, 11):
        dut_if.drive_alloc(rob_tag=tag, size=MEM_SIZE_WORD)
        model.alloc(tag, False, MEM_SIZE_WORD, False)
        await dut_if.step()
        dut_if.clear_alloc()
    assert dut_if.full

    # Complete and free tag 3 (slot 1) so slot 1 is the sole free hole.
    dut_if.drive_addr_update(rob_tag=3, address=0x1000)
    model.addr_update(3, 0x1000)
    await dut_if.step()
    dut_if.clear_addr_update()
    dut_if.drive_sq_all_older_known(True)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=8)
    assert mem_req["en"] and mem_req["addr"] == 0x1000
    key = check_read(dut_if, model, mem_req, head=1)
    await dut_if.step()
    drive_reply(dut_if, model, key, word_image(0x1000, 0x1111_2222))
    await dut_if.step()
    dut_if.clear_mem_response()
    res = await wait_for_fu_complete(dut_if, max_cycles=8)
    assert res.valid and res.tag == 3
    assert res == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()
    assert int(dut.lq_valid.value) == 0b1111_1101

    # Stage younger load tag 6 (slot 3) and block it on an unresolved older store.
    dut_if.drive_sq_all_older_known(False)
    dut_if.drive_sq_forward(match=False, can_forward=False)
    dut_if.drive_addr_update(rob_tag=6, address=0x3000)
    model.addr_update(6, 0x3000)
    await dut_if.step()
    dut_if.clear_addr_update()
    sq_check = await wait_for_sq_check(dut_if, max_cycles=6)
    assert sq_check["valid"] and sq_check["rob_tag"] == 6

    # Reuse the hole in slot 1 for an even younger ready load (tag 7).
    dut_if.drive_alloc(rob_tag=7, size=MEM_SIZE_WORD)
    assert model.alloc(7, False, MEM_SIZE_WORD, False)
    await dut_if.step()
    dut_if.clear_alloc()
    assert int(dut.lq_valid.value) == 0xFF
    assert int(dut.lq_rob_tag[1].value) == 7
    dut_if.drive_addr_update(rob_tag=7, address=0x4000)
    model.addr_update(7, 0x4000)
    await dut_if.step()
    dut_if.clear_addr_update()

    # Resolve the older load (tag 4 in slot 2). ROB head remains at tag 1.
    dut_if.drive_addr_update(rob_tag=4, address=0x2000)
    model.addr_update(4, 0x2000)
    await dut_if.step()
    dut_if.clear_addr_update()

    evicted_to_older = False
    for _ in range(8):
        sq_check = dut_if.read_sq_check()
        if sq_check["valid"] and sq_check["rob_tag"] == 4:
            assert sq_check["addr"] == 0x2000
            evicted_to_older = True
            break
        await dut_if.step()
    assert evicted_to_older, (
        "Older ready load (tag 4, slot 2) was starved behind younger staged load "
        f"(tag 6) and reused-hole candidate (tag 7, slot 1); sq_check={sq_check}"
    )

    # Disambiguate tag 4 (older stores known, non-overlapping) and verify launch.
    dut_if.drive_sq_all_older_known(True)
    mem_req = await wait_for_mem_request(dut_if, max_cycles=6)
    assert mem_req["en"] and mem_req["addr"] == 0x2000
    key = check_read(dut_if, model, mem_req, head=1)
    await dut_if.step()
    dut_if.drive_sq_all_older_known(False)
    drive_reply(dut_if, model, key, word_image(0x2000, 0xCAFE_4444))
    await dut_if.step()
    dut_if.clear_mem_response()
    res = await wait_for_fu_complete(dut_if, max_cycles=6)
    assert res.valid and res.tag == 4 and res.value == 0xCAFE_4444
    assert res == model.get_fu_complete()
    await accept_fu_complete(dut_if)
    model.free_cdb_entry()


@cocotb.test()
async def test_nc_io_vector_alias_hold(dut: Any) -> None:
    """A different-PPN NC/IO alias waits through address maturation for older vectors."""
    dut_if, model = await setup(dut)
    tagw = len(dut.i_rob_head_tag)
    segw = (len(dut.i_vmt) // 4 - 3 - tagw) // 2
    ppnw = segw - 15
    segment = (1 << (ppnw + 14)) | (0x80000 << 14) | (2 << 7) | 2

    def entry(retired: bool, tag: int) -> int:
        header = (1 << (tagw + 2)) | (int(retired) << (tagw + 1)) | (tag << 1) | 1
        return (header << (2 * segw)) | segment

    for address, mmio, younger in (
        (0xC000_0040, True, False),
        (0x4000_0040, True, False),
        (0xC000_0040, True, True),
        (0x8000_1040, False, False),
    ):
        await dut_if.reset_dut()
        model = LQModel(forwarding=SQ_FORWARD_FAST_PATH)
        dut.i_vmt.value = entry(not younger, 6 if younger else 0)
        dut_if.drive_rob_head_tag(5)
        dut_if.drive_sq_all_older_known(True)
        dut_if.drive_sq_forward(match=False, can_forward=False)
        await alloc_and_addr(dut_if, model, rob_tag=5, address=address, is_mmio=mmio)
        if mmio and not younger:
            for cycle in range(16):
                assert not dut_if.read_mem_request()["en"], (
                    f"NC/IO {address:#x} passed older vector during maturation cycle {cycle}"
                )
                await dut_if.step()
            dut.i_vmt.value = 0
        request = await wait_for_mem_request(dut_if, max_cycles=32)
        assert request["en"] and request["addr"] == address, (
            "The alias must issue after the older vector frees; younger and disjoint cached entries do not hold"
        )
    dut.i_vmt.value = 0


@cocotb.test()
async def test_delayed_head_fault_under_cached_returns(dut: Any) -> None:
    """Stage a fault after younger launches across tag wrap, then answer all seven."""
    port, model = await setup(dut)
    head = 30
    port.drive_rob_head_tag(head)
    port.drive_sq_empty(True)
    port.drive_sq_committed_empty(True)
    port.drive_mem_request_pending(False)
    port.drive_alloc(head, size=MEM_SIZE_WORD)
    model.alloc(head, False, MEM_SIZE_WORD, False)
    await port.step()
    port.clear_alloc()
    slots = {}
    for n in range(1, LQ_DEPTH):
        tag = (head + n) % 32
        slots[tag] = await _launch_cached(
            port, model, tag, CACHED_BASE + n * 64, head=head
        )
    assert len(set(slots.values())) == 7
    fault = 0x4011_8000  # outside the device windows
    port.drive_addr_update(head, fault, is_mmio=True)
    await port.step()
    port.clear_addr_update()
    for _ in range(12):
        if dut.sq_check_misaligned.value:
            break
        await port.step()
    assert dut.sq_check_misaligned.value
    for tag, slot in slots.items():
        port.drive_mem_response(0x100 + tag, cached=True, slot=slot)
        port.drive_result_accepted(port.read_fu_complete().valid)
        await Timer(1, unit="ns")
        assert dut.sq_check_misaligned.value and dut.resp_bypass_fire.value
        assert not dut.misalign_bypass_fire.value and not port.read_mem_request()["en"]
        await port.step()
        result = port.read_fu_complete()
        assert result.valid and result.tag == tag and result.value == 0x100 + tag
    port.clear_mem_response()
    await Timer(1, unit="ns")
    assert dut.misalign_bypass_fire.value
    await port.step()
    result = port.read_fu_complete()
    assert result.valid and result.tag == head and result.exception
    assert result.value == fault and result.exc_cause == 5
    await accept_fu_complete(port)
    await port.step()
    assert port.empty and not port.read_fu_complete().valid
    dut._log.info("Fault captured after %d consecutive return bypasses", len(slots))


def check_lane_result(result: FuComplete, tag: int, data: bytes, signed: bool) -> None:
    """Decode just the addressed bytes independently of the queue model."""
    expected = int.from_bytes(data, "little", signed=signed) & MASK64
    assert result == FuComplete(valid=True, tag=tag, value=expected), (
        tag,
        data.hex(),
        signed,
        hex(expected),
        result,
    )


@cocotb.test()
async def test_byte_load_lanes(dut: Any) -> None:
    """Cross all integer widths, lanes and extensions with hits, misses, SQ and kills."""
    port, model = await setup(dut)
    sq = "forward" if SQ_FORWARD_FAST_PATH else "blocked"
    cases = Cases(
        dut,
        "load " + sq,
        (
            (size, offset, signed, high, path, held)
            for size in range(4)
            for offset in range(0, 8, 1 << size)
            for signed in ((False, True) if size < 3 else (False,))
            for high in (0x7F, 0x80, 0xFF)
            for path in ("fast", "cached", "hit", sq, "kill")
            for held in (0, 3)
        ),
    )
    corrupted = False
    for index, key in enumerate(cases.order):
        size, offset, signed, high, path, held = key
        # Distinct poison in every inactive byte, including the other word.
        image = bytearray(cases.rng.sample(range(256), 9))
        if high in image:
            image[image.index(high)] = image[-1]
        image.pop()
        stop = offset + (1 << size)
        image[stop - 1] = high
        data = bytes(image[offset:stop])
        beat = int.from_bytes(image, "little")
        base = CACHED_BASE if path in ("cached", "kill") else 0
        addr = base + 0x2000 + 8 * index + offset
        if path == "hit":
            warm = model.next_generation % 32
            await alloc_and_addr(port, model, warm, addr & ~7, size=MEM_SIZE_DOUBLE)
            fill = await complete_load_no_forward(port, model, {addr & ~7: beat}, warm)
            check_lane_result(fill, warm, bytes(image), False)
        tag = model.next_generation % 32
        port.drive_rob_head_tag(tag)
        model.rob_head_tag = tag
        await alloc_and_addr(port, model, tag, addr, size=size, sign_ext=signed)
        assert port.count == 1
        port.drive_sq_all_older_known(True)
        if path == sq:
            forwarded = beat if SQ_FORWARD_FAST_PATH else beat ^ MASK64
            port.drive_sq_forward(True, True, forwarded)
            assert (
                model.apply_forward(
                    SQForwardResult(True, True, forwarded),
                    all_older_known=True,
                    rob_head_tag=tag,
                )
                == SQ_FORWARD_FAST_PATH
            )
            probe = await wait_for_sq_check(port)
            assert probe == {"valid": True, "addr": addr, "rob_tag": tag, "size": size}
            if not SQ_FORWARD_FAST_PATH:
                for _ in range(3):
                    assert (
                        not port.read_mem_request()["en"]
                        and not port.read_fu_complete().valid
                    )
                    await port.step()
                port.clear_sq_forward()
        if path == "hit":
            assert model.cache_hit_complete(True, SQForwardResult(), rob_head_tag=tag)
        elif path != "forward":
            request = await wait_for_mem_request(port, quiet_cdb=True)
            slot = check_read(port, model, request, tag)
            await port.step()
            await step_past_probe_verdict(port, addr)
            if path == "kill":
                port.drive_flush_all()
                model.flush_all()
                await port.step()
                port.clear_flush_all()
                assert model.reads[slot].drop and port.empty
            for _ in range(held + cases.rng.randrange(3)):
                assert (
                    not port.read_fu_complete().valid
                    and not port.read_mem_request()["en"]
                )
                await port.step()
            drive_reply(port, model, slot, beat)
            await Timer(1, unit="ns")
            assert bool(dut.o_l0_fill.value) == (path != "kill"), key
            await port.step()
            port.clear_mem_response()
        cases.accept(key)
        if path == "kill":
            for _ in range(4):
                assert not port.read_fu_complete().valid and not port.mem_outstanding
                assert not port.read_mem_request()["en"] and not dut.o_l0_fill.value
                await port.step()
        else:
            for _ in range(6):
                await Timer(1, unit="ns")
                assert not port.read_mem_request()["en"], key
                if port.read_fu_complete().valid:
                    break
                await port.step()
            else:
                raise AssertionError(("missing completion", key, tag))
            for _ in range(held):
                check_lane_result(port.read_fu_complete(), tag, data, signed)
                assert not port.read_mem_request()["en"]
                await port.step()
            result = await checked_completion(port, model)
            check_lane_result(result, tag, data, signed)
            if not corrupted and signed and offset == 7 and high == 0x80:
                with pytest.raises(AssertionError):
                    check_lane_result(replace(result, value=0x80), tag, data, signed)
                dut._log.info(
                    "corruption rejected: zero-extended negative LB at lane 7"
                )
                corrupted = True
        port.clear_sq_forward()
        port.drive_sq_all_older_known(False)
        assert port.empty and not model.reads
        cases.check(key)
    assert corrupted
    cases.finish(870)
