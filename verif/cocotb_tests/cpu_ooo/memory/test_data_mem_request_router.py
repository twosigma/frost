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

"""Test data_mem_request_router arbitration and device-read ordering."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

CLOCK_PERIOD_NS = 10
MMIO_ADDR = 0x40000000
UART_RX_DATA_MMIO_ADDR = MMIO_ADDR + 0x4
FIFO0_MMIO_ADDR = MMIO_ADDR + 0x8
FIFO1_MMIO_ADDR = MMIO_ADDR + 0xC
CACHED_BASE = 0x80000000
FAST_ADDR = 0x100
CACHED_ADDR = CACHED_BASE + 0x1234


def _ddr_capacity(dut: Any) -> int:
    """Use the elaborated aperture and check any independent test setting."""
    capacity = int(dut.CACHED_SIZE_BYTES.value)
    assert capacity.bit_count() == 1 and 1 << 30 <= capacity <= 1 << 37
    if "FROST_DDR_CAPACITY_LOG2_BYTES" in os.environ:
        assert (
            int(os.environ["FROST_DDR_CAPACITY_LOG2_BYTES"])
            == capacity.bit_length() - 1
        )
    return capacity


def _ddr_alias_base(dut: Any) -> int:
    """Use the capacity bit for the alias, moving up one at 2 GiB to avoid bit 31."""
    capacity = _ddr_capacity(dut)
    offset = 2 * capacity if capacity == 1 << 31 else capacity
    return CACHED_BASE | offset


def _clear_inputs(dut: Any) -> None:
    """Drive all inputs to idle values."""
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_addr.value = 0
    dut.i_sq_mem_write_data.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    dut.i_sq_mem_write_is_mmio.value = 0
    dut.i_sq_mem_write_is_cached.value = 0
    dut.i_flush_all.value = 0
    dut.i_block_new_requests.value = 0
    # Idle: no committed store is waiting to be written. The drain-fence tests
    # drive it low themselves.
    dut.i_sq_committed_empty.value = 1
    dut.i_amo_mem_write_en.value = 0
    dut.i_amo_mem_write_addr.value = 0
    dut.i_amo_mem_write_data.value = 0
    dut.i_amo_mem_write_is_dword.value = 0
    # Registered cached-tier flag of the AMO write address (the LQ captures
    # it beside the address); each AMO test drives the flag its address implies.
    dut.i_amo_mem_write_is_cached.value = 0
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_read_addr.value = 0
    dut.i_lq_mem_read_is_mmio.value = 0
    dut.i_coherent_read_tag.value = 0
    dut.i_lq_mem_read_id.value = 0
    dut.i_lq_mem_read_no_merge.value = 0
    dut.i_coherent_read_kind.value = 0
    dut.i_device_start_hold.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_data_mem_rd_data.value = 0
    dut.i_cached_read_data.value = 0
    dut.i_cached_read_id.value = 0
    dut.i_cached_read_valid.value = 0
    dut.i_cached_write_done.value = 0
    dut.i_cached_write_inflight.value = 0


async def _setup_test(dut: Any) -> None:
    """Start the clock, reset router state, and clear inputs."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _advance_cycle(dut: Any) -> None:
    """Advance one clock edge and let registered outputs settle."""
    await RisingEdge(dut.i_clk)
    await _settle()


async def _advance_arming_cycle(dut: Any) -> None:
    """Require no read enables or MMIO effects for two cycles after device handoff.

    The first sets device_request_pending_q and the CPU interrupt shield;
    the second sets device_accept_armed_q. Acceptance follows both cycles.
    """
    for _ in range(2):
        await _settle()
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_data_mem_cached_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_load_valid.value) == 0
        await _advance_cycle(dut)


async def _advance_rearm_cycle(dut: Any) -> None:
    """Check the single re-arm cycle after a parked request's blockers clear.

    The pending bit and CPU interrupt shield are already set; only
    device_accept_armed_q needs another edge.
    """
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    await _advance_cycle(dut)


@cocotb.test()
async def test_fast_sq_write_done_next_cycle(dut: Any) -> None:
    """A low-BRAM SQ write asserts BRAM enables and done one cycle later."""
    await _setup_test(dut)
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = FAST_ADDR
    dut.i_sq_mem_write_data.value = 0xDEADBEEF
    dut.i_sq_mem_write_byte_en.value = 0b1111
    await _settle()
    assert int(dut.o_data_mem_bram_byte_wr_en.value) == 0b1111
    assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0
    assert int(dut.o_data_mem_addr.value) == FAST_ADDR
    assert int(dut.o_sq_mem_write_done.value) == 0
    await _advance_cycle(dut)
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    await _settle()
    assert int(dut.o_sq_mem_write_done.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_sq_mem_write_done.value) == 0


@cocotb.test()
async def test_uncached_sq_store_lanes(dut: Any) -> None:
    """The same SQ class can select BRAM, a physical device or the DDR alias."""
    await _setup_test(dut)
    alias = _ddr_alias_base(dut)
    for addr, lanes, expected in (
        (0x1000, 0x0F, 0x0F),
        (0x3_FFFC, 0xF0, 0xF0),
        (0x4_0000, 0x0F, 0),
        (MMIO_ADDR, 0x0F, 0),
        (alias + 0x1000, 0x0F, 0),
    ):
        dut.i_sq_mem_write_en.value = 1
        dut.i_sq_mem_write_is_mmio.value = 1
        dut.i_sq_mem_write_addr.value = addr
        dut.i_sq_mem_write_byte_en.value = lanes
        await _settle()
        assert int(dut.o_data_mem_addr.value) == addr
        assert int(dut.o_data_mem_bram_byte_wr_en.value) == expected
        assert int(dut.o_data_mem_bram_write_any.value) == bool(expected)
        assert int(dut.o_data_mem_per_byte_wr_en.value) == lanes
        assert not int(dut.o_data_mem_cached_byte_wr_en.value)
        assert not int(dut.o_uncached_write_byte_en.value)
        assert not int(dut.o_sq_mem_write_done.value)
        await _advance_cycle(dut)
        dut.i_sq_mem_write_en.value = 0
        await _settle()
        assert int(dut.o_sq_mem_write_done.value)
        assert not int(dut.o_data_mem_bram_write_any.value)
        await _advance_cycle(dut)


@cocotb.test()
async def test_cached_sq_write_handshake(dut: Any) -> None:
    """Check a cached SQ write: masked off BRAM, completes on cached done."""
    await _setup_test(dut)
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = CACHED_ADDR
    dut.i_sq_mem_write_data.value = 0xA5A5A5A5
    dut.i_sq_mem_write_byte_en.value = 0b0011
    dut.i_sq_mem_write_is_cached.value = 1
    await _settle()
    assert int(dut.o_data_mem_bram_byte_wr_en.value) == 0, (
        "cached store must not hit BRAM"
    )
    assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0b0011
    await _advance_cycle(dut)
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    dut.i_sq_mem_write_is_cached.value = 0
    # The adapter holds the store in flight.
    dut.i_cached_write_inflight.value = 1
    await _settle()
    assert int(dut.o_sq_mem_write_done.value) == 0, "no fast done for a cached store"
    # Several cycles later the adapter reports completion.
    for _ in range(5):
        await _advance_cycle(dut)
        assert int(dut.o_sq_mem_write_done.value) == 0
    dut.i_cached_write_done.value = 1
    dut.i_cached_write_inflight.value = 0
    await _settle()
    assert int(dut.o_sq_mem_write_done.value) == 1
    await _advance_cycle(dut)
    dut.i_cached_write_done.value = 0


@cocotb.test()
async def test_load_queued_behind_cached_write_inflight(dut: Any) -> None:
    """Check a load queues behind a cached store and issues after done."""
    await _setup_test(dut)
    dut.i_cached_write_inflight.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0, (
        "load must wait for the cached store"
    )
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1, "load must be queued"
    assert int(dut.o_data_mem_read_enable.value) == 0
    # Store completes: the queued load issues.
    dut.i_cached_write_inflight.value = 0
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_addr.value) == FAST_ADDR
    dut.i_data_mem_rd_data.value = 0x12345678
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0x12345678


@cocotb.test()
async def test_fast_read_one_cycle_valid(dut: Any) -> None:
    """A low-BRAM load returns data with the 1-cycle valid pulse."""
    await _setup_test(dut)
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    dut.i_data_mem_rd_data.value = 0xCAFE0001
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0xCAFE0001
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_cached_read_handshake(dut: Any) -> None:
    """Check a cached load completes only on i_cached_read_valid, slot id echoed."""
    await _setup_test(dut)
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = CACHED_ADDR
    dut.i_lq_mem_read_id.value = 2
    dut.i_lq_mem_read_no_merge.value = 1
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_id.value) == 2, (
        "slot id not forwarded to the cached tier"
    )
    assert int(dut.o_data_mem_cached_read_no_merge.value) == 1, (
        "no-merge bit not forwarded to the cached tier"
    )
    assert int(dut.o_cached_read_ready.value) == 1
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _settle()
    # The fast tap must not fire for a cached load.
    assert int(dut.o_lq_mem_read_valid.value) == 0
    for _ in range(7):
        await _advance_cycle(dut)
        assert int(dut.o_lq_mem_read_valid.value) == 0
        assert int(dut.o_cached_read_ready.value) == 1
    dut.i_cached_read_valid.value = 1
    dut.i_cached_read_id.value = 2
    dut.i_cached_read_data.value = 0x0DDC0FFE
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0x0DDC0FFE
    assert int(dut.o_lq_mem_read_is_cached.value) == 1
    assert int(dut.o_lq_mem_read_id.value) == 2
    assert int(dut.o_cached_read_ready.value) == 1
    await _advance_cycle(dut)
    dut.i_cached_read_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_parked_cached_read_keeps_its_slot_id(dut: Any) -> None:
    """A cached load parked behind a cached store keeps its id and no-merge bit.

    While the request is held, the load queue may already present a different
    slot id and no-merge bit live; the held ones must win on the accept cycle.
    """
    await _setup_test(dut)
    dut.i_cached_write_inflight.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = CACHED_ADDR
    dut.i_lq_mem_read_id.value = 3
    dut.i_lq_mem_read_no_merge.value = 1
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_cached_read_enable.value) == 0, (
        "load must wait for the cached store"
    )
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_lq_mem_read_id.value = 0  # the LQ's live (idle) slot presentation
    dut.i_lq_mem_read_no_merge.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1, "request not parked"
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    # The store completes; the parked read is accepted with the held id.
    dut.i_cached_write_inflight.value = 0
    await _settle()
    assert int(dut.o_data_mem_cached_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_id.value) == 3, "parked read lost its slot id"
    assert int(dut.o_data_mem_cached_read_no_merge.value) == 1, (
        "parked read lost its no-merge bit"
    )
    await _advance_cycle(dut)
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 0


@cocotb.test()
async def test_fast_response_holds_a_concurrent_cached_response(dut: Any) -> None:
    """A cached response waits one cycle when a fixed-latency fast beat arrives.

    The fast beat cannot wait. o_cached_read_ready goes low so the adapter
    holds the cached data and slot id until the next cycle.
    """
    await _setup_test(dut)
    # Launch a cached load on slot 1 (its response will come back later).
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = CACHED_ADDR
    dut.i_lq_mem_read_id.value = 1
    dut.i_lq_mem_addr_valid.value = 1
    await _advance_cycle(dut)
    # Launch a fast load; its data beat returns the next cycle.
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_read_id.value = 0
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    dut.i_data_mem_rd_data.value = 0xFA57_0001
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    # The cached response lands in the same cycle as the fast beat.
    dut.i_cached_read_valid.value = 1
    dut.i_cached_read_id.value = 1
    dut.i_cached_read_data.value = 0xCAC4_ED01
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_is_cached.value) == 0, (
        "fast beat must win the response port"
    )
    assert int(dut.o_lq_mem_read_data.value) == 0xFA57_0001
    assert int(dut.o_cached_read_ready.value) == 0, "cached response must be held"
    # The hold is flagged in the same cycle; the load queue registers it into
    # its launch hold so the next launch is skipped (starvation bound).
    assert int(dut.o_cached_read_held.value) == 1, (
        "held flag not raised in the hold cycle"
    )
    await _advance_cycle(dut)
    # Next cycle the held cached response goes through.
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_is_cached.value) == 1
    assert int(dut.o_lq_mem_read_id.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0xCAC4_ED01
    assert int(dut.o_cached_read_ready.value) == 1
    assert int(dut.o_cached_read_held.value) == 0
    await _advance_cycle(dut)
    dut.i_cached_read_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_mmio_read_pulse(dut: Any) -> None:
    """An MMIO load pulses only after it parks and arms behind the interrupt shield."""
    await _setup_test(dut)
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = MMIO_ADDR + 0x10
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_data_mem_cached_read_enable.value) == 0

    # The first edge captures the live device request. Acceptance and every
    # MMIO effect come only from that registered pending and address state.
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1

    # Parked but inert for two cycles while the device-read interrupt shield
    # goes up and the request arms; only then is it accepted.
    await _advance_arming_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_valid.value) == 1
    assert int(dut.o_mmio_load_addr.value) == MMIO_ADDR + 0x10
    assert int(dut.o_data_mem_cached_read_enable.value) == 0

    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 1


@cocotb.test()
async def test_full_flush_cancels_staged_mmio_before_accept(dut: Any) -> None:
    """A next-cycle full flush cancels the staged request with no response."""
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FIFO0_MMIO_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0

    # A registered full flush arrives in the cycle after the handoff edge, with
    # the request parked and its address captured. Nothing may fire in that
    # cycle, and the flush cancels the request at the next edge.
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_flush_all.value = 1
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_mmio_load_addr.value) == FIFO0_MMIO_ADDR
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 0
    assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0

    await _advance_cycle(dut)
    dut.i_flush_all.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 0
    assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0

    # No late pulse or fast-valid response may appear after cancellation.
    for _ in range(2):
        await _advance_cycle(dut)
        assert int(dut.o_lq_mem_read_valid.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_fifo0_read_pulse.value) == 0


@cocotb.test()
async def test_device_quadrant_always_parks_before_accept(dut: Any) -> None:
    """A device-quadrant read parks before accept even with no store to drain."""
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = MMIO_ADDR + 0x10
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()

    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0

    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_data_mem_rd_data.value = 0x5A5A1234
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_data_mem_addr.value) == MMIO_ADDR + 0x10

    await _advance_arming_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_data_mem_addr.value) == MMIO_ADDR + 0x10
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_valid.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 0

    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0x5A5A1234


@cocotb.test()
async def test_device_drain_high_to_low_after_capture_blocks_accept(dut: Any) -> None:
    """A store committed on the handoff edge blocks the parked device read until it drains."""
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = MMIO_ADDR + 0x10
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0

    # The live handoff sees committed-empty high. Right after the capture edge,
    # the SQ's status falls for a store that committed on that edge.
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_sq_committed_empty.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0

    for _ in range(2):
        await _advance_cycle(dut)
        assert int(dut.o_lq_mem_request_valid.value) == 1
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0

    # Reopening the drain re-arms, then releases the held request exactly once.
    dut.i_sq_committed_empty.value = 1
    await _advance_rearm_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_valid.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_device_quadrant_boundary_table_and_drain_scope(dut: Any) -> None:
    """Check physical device boundaries for loads without an NC or IO override.

    Each case is (address, parks as a device read, cached). Every low 4 GiB quadrant-01
    address is a device read with an MMIO effect: the router trusts the PMA,
    which faults loads outside the served device windows before they arrive.
    """
    await _setup_test(dut)
    ddr_limit = CACHED_BASE + _ddr_capacity(dut)
    cases = [
        (0x3FFF_FFFF, False, False),
        (0x4000_0000, True, False),
        (0x4003_0FFF, True, False),
        (0x4400_0000, True, False),
        (0x7FFF_FFFF, True, False),
        (0x8000_0000, False, True),
        (0xBFFF_FFFF, False, True),
        (0xC000_0000, False, 0xC000_0000 < ddr_limit),
        (0xFFFF_FFFF, False, 0xFFFF_FFFF < ddr_limit),
        (ddr_limit - 1, False, True),
        (ddr_limit, False, False),
    ]
    if ddr_limit > 0x1_4000_0004:
        # Low 32 bits match the UART, but this is an ordinary DDR word.
        cases.append((0x1_4000_0004, False, True))

    async def reset_between_cases() -> None:
        _clear_inputs(dut)
        dut.i_rst.value = 1
        await _advance_cycle(dut)
        dut.i_rst.value = 0
        await _settle()

    # With no store to drain, only quadrant 01 parks; the other quadrants take
    # the live low-BRAM, cached, or unmapped bypass.
    for index, (addr, is_device, is_cached) in enumerate(cases):
        if index:
            await reset_between_cases()
        dut.i_sq_committed_empty.value = 1
        dut.i_lq_mem_read_en.value = 1
        dut.i_lq_mem_read_addr.value = addr
        dut.i_lq_mem_addr_valid.value = 1
        await _settle()
        assert int(dut.o_data_mem_addr.value) == addr
        assert int(dut.o_data_mem_read_enable.value) == (0 if is_device else 1)
        assert int(dut.o_data_mem_cached_read_enable.value) == (1 if is_cached else 0)
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_load_valid.value) == 0

        await _advance_cycle(dut)
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        await _settle()
        if is_device:
            assert int(dut.o_lq_mem_request_valid.value) == 1
            await _advance_arming_cycle(dut)
            assert int(dut.o_data_mem_addr.value) == addr
            assert int(dut.o_data_mem_read_enable.value) == 1
            assert int(dut.o_data_mem_cached_read_enable.value) == 0
            assert int(dut.o_mmio_read_pulse.value) == 1
            assert int(dut.o_mmio_load_valid.value) == 1
            await _advance_cycle(dut)
            assert int(dut.o_lq_mem_request_valid.value) == 0
        else:
            assert int(dut.o_lq_mem_request_valid.value) == 0

    # Closing committed-empty changes only the quadrant-01 cases.
    for addr, is_device, is_cached in cases:
        await reset_between_cases()
        dut.i_sq_committed_empty.value = 0
        dut.i_lq_mem_read_en.value = 1
        dut.i_lq_mem_read_addr.value = addr
        dut.i_lq_mem_addr_valid.value = 1
        await _settle()
        assert int(dut.o_data_mem_read_enable.value) == (0 if is_device else 1)
        assert int(dut.o_data_mem_cached_read_enable.value) == (1 if is_cached else 0)
        await _advance_cycle(dut)
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        await _settle()
        if is_device:
            assert int(dut.o_lq_mem_request_valid.value) == 1
            assert int(dut.o_data_mem_read_enable.value) == 0
            assert int(dut.o_mmio_read_pulse.value) == 0
            dut.i_sq_committed_empty.value = 1
            await _advance_arming_cycle(dut)
            assert int(dut.o_data_mem_read_enable.value) == 1
            await _advance_cycle(dut)
            assert int(dut.o_lq_mem_request_valid.value) == 0
        else:
            assert int(dut.o_lq_mem_request_valid.value) == 0


@cocotb.test()
async def test_device_read_parks_until_store_drain_then_releases_once(
    dut: Any,
) -> None:
    """A staged device read stays inert and stable until drain, then releases."""
    await _setup_test(dut)

    destructive_outputs = (
        "o_mmio_fifo0_read_pulse",
        "o_mmio_fifo1_read_pulse",
        "o_mmio_uart_rx_ready_pulse",
    )
    held_addr = FIFO0_MMIO_ADDR
    dut.i_sq_committed_empty.value = 0
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = held_addr
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()

    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    for output_name in destructive_outputs:
        assert int(getattr(dut, output_name).value) == 0

    # Park the request, then remove and perturb the live LQ inputs. The parked
    # address must remain the sole candidate while the drain status is closed.
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 1
    dut.i_lq_mem_read_addr.value = CACHED_ADDR
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1
    for cycle in range(3):
        assert int(dut.o_data_mem_addr.value) == held_addr
        assert int(dut.o_mmio_load_addr.value) == held_addr
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_data_mem_cached_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_load_valid.value) == 0
        assert int(dut.o_lq_mem_read_valid.value) == 0
        for output_name in destructive_outputs:
            assert int(getattr(dut, output_name).value) == 0
        await _advance_cycle(dut)

    # Opening the drain fence accepts exactly the held read. The destructive
    # side effect and fast response-valid each occur on the following cycle.
    dut.i_lq_mem_addr_valid.value = 0
    dut.i_sq_committed_empty.value = 1
    await _advance_rearm_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_addr.value) == held_addr
    assert int(dut.o_mmio_load_addr.value) == held_addr
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_valid.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 0

    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 1
    assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0

    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_read_valid.value) == 0
    for output_name in destructive_outputs:
        assert int(getattr(dut, output_name).value) == 0
    for _ in range(2):
        await _advance_cycle(dut)
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_device_read_waits_for_write_port_and_store_drain(dut: Any) -> None:
    """Both the write-port conflict and committed-store drain block release."""
    await _setup_test(dut)

    held_addr = MMIO_ADDR + 0x10
    dut.i_sq_committed_empty.value = 0
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = FAST_ADDR
    dut.i_sq_mem_write_byte_en.value = 0b1111
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = held_addr
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0

    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    assert int(dut.o_lq_mem_request_valid.value) == 1

    # Drain status alone cannot release while the SQ still owns the port.
    dut.i_sq_committed_empty.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    await _advance_cycle(dut)

    # Likewise, freeing the port cannot release while the drain closes again.
    dut.i_sq_committed_empty.value = 0
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    await _advance_cycle(dut)

    dut.i_sq_committed_empty.value = 1
    await _advance_rearm_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_addr.value) == held_addr
    assert int(dut.o_mmio_read_pulse.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0


@cocotb.test()
async def test_reset_discards_parked_device_read(dut: Any) -> None:
    """Reset clears a drain-blocked request without releasing its side effect."""
    await _setup_test(dut)

    dut.i_sq_committed_empty.value = 0
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FIFO1_MMIO_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    assert int(dut.o_lq_mem_request_valid.value) == 1

    # Opening the drain while reset is asserted must not expose the old pending
    # request in the interval before the reset edge.
    dut.i_sq_committed_empty.value = 1
    dut.i_rst.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 0
    assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0
    await _advance_cycle(dut)
    dut.i_rst.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 0
    assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0
    await _advance_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_lq_mem_read_valid.value) == 0


@cocotb.test()
async def test_single_cycle_reset_during_traffic(dut: Any) -> None:
    """One reset cycle leaves no device effect and no request behind.

    Reset lands on the cycle an armed device read would be accepted. Its read
    enable can stay live for that cycle, since the memory it reaches has no
    read side effect, but the device strobes stay low, the destructive pulses
    never fire, and the held request is gone at the reset edge.
    """
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FIFO1_MMIO_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _advance_arming_cycle(dut)

    dut.i_rst.value = 1
    await _settle()
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    await _advance_cycle(dut)
    dut.i_rst.value = 0
    await _settle()
    for _ in range(3):
        assert int(dut.o_lq_mem_request_valid.value) == 0
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_load_valid.value) == 0
        assert int(dut.o_lq_mem_read_valid.value) == 0
        assert int(dut.o_mmio_fifo0_read_pulse.value) == 0
        assert int(dut.o_mmio_fifo1_read_pulse.value) == 0
        assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0
        await _advance_cycle(dut)

    # The next read takes the ordinary path.
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    assert int(dut.o_lq_mem_read_valid.value) == 1


@cocotb.test()
async def test_store_drain_status_does_not_block_fast_or_cached_reads(
    dut: Any,
) -> None:
    """Ordinary BRAM and cached loads bypass the committed-store drain."""
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 0

    # A low-BRAM request keeps its one-cycle path.
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    assert int(dut.o_lq_mem_read_valid.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_read_valid.value) == 0

    # Cached-tier request is likewise unaffected; it completes only on the
    # adapter's variable-latency response-valid handshake.
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = CACHED_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_data_mem_cached_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 0
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    assert int(dut.o_lq_mem_read_valid.value) == 0
    dut.i_cached_read_data.value = 0xABCD1234
    dut.i_cached_read_valid.value = 1
    await _settle()
    assert int(dut.o_lq_mem_read_valid.value) == 1
    assert int(dut.o_lq_mem_read_data.value) == 0xABCD1234
    await _advance_cycle(dut)
    dut.i_cached_read_valid.value = 0


@cocotb.test()
async def test_mmio_destructive_read_pulses_registered(dut: Any) -> None:
    """Destructive MMIO read pulses fire one cycle after the accept."""
    await _setup_test(dut)
    pulse_outputs = [
        "o_mmio_fifo0_read_pulse",
        "o_mmio_fifo1_read_pulse",
        "o_mmio_uart_rx_ready_pulse",
    ]
    cases = [
        (FIFO0_MMIO_ADDR, "o_mmio_fifo0_read_pulse"),
        (FIFO1_MMIO_ADDR, "o_mmio_fifo1_read_pulse"),
        (UART_RX_DATA_MMIO_ADDR, "o_mmio_uart_rx_ready_pulse"),
    ]

    for addr, expected_pulse in cases:
        dut.i_lq_mem_read_en.value = 1
        dut.i_lq_mem_read_addr.value = addr
        dut.i_lq_mem_addr_valid.value = 1
        await _settle()
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        for output_name in pulse_outputs:
            assert int(getattr(dut, output_name).value) == 0

        # Capture the device request and step to its accept; the destructive
        # pulses come one cycle later.
        await _advance_cycle(dut)
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        await _settle()
        assert int(dut.o_lq_mem_request_valid.value) == 1

        await _advance_arming_cycle(dut)
        assert int(dut.o_lq_mem_request_valid.value) == 1
        assert int(dut.o_mmio_read_pulse.value) == 1
        for output_name in pulse_outputs:
            assert int(getattr(dut, output_name).value) == 0

        await _advance_cycle(dut)
        assert int(dut.o_lq_mem_request_valid.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        for output_name in pulse_outputs:
            expected = 1 if output_name == expected_pulse else 0
            assert int(getattr(dut, output_name).value) == expected

        await _advance_cycle(dut)
        for output_name in pulse_outputs:
            assert int(getattr(dut, output_name).value) == 0


@cocotb.test()
async def test_device_read_needs_two_pending_cycles_before_accept(dut: Any) -> None:
    """A device read may not fire in its first pending cycle.

    cpu_ooo raises its device-read interrupt shield at the end of that cycle,
    so an accept in it could be followed by an interrupt that repeats the
    destructive read.
    """
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FIFO0_MMIO_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()

    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    await _settle()
    assert int(dut.o_lq_mem_request_valid.value) == 1
    assert int(dut.o_device_request_pending.value) == 1
    # First pending cycle: drain open, port free, and still nothing fires.
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_load_valid.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 0

    # The remaining arming window is inert too; then the accept follows.
    await _advance_arming_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_addr.value) == FIFO0_MMIO_ADDR

    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_device_request_pending.value) == 0
    assert int(dut.o_mmio_fifo0_read_pulse.value) == 1


@cocotb.test()
async def test_device_arming_does_not_gate_non_device_reads(dut: Any) -> None:
    """Low-BRAM and cached reads keep their live bypass; arming is device-only."""
    await _setup_test(dut)

    for addr, is_cached in ((FAST_ADDR, False), (CACHED_ADDR, True)):
        dut.i_lq_mem_read_en.value = 1
        dut.i_lq_mem_read_addr.value = addr
        dut.i_lq_mem_addr_valid.value = 1
        await _settle()
        assert int(dut.o_data_mem_read_enable.value) == 1
        assert int(dut.o_data_mem_cached_read_enable.value) == (1 if is_cached else 0)
        # Never a device request, so the shield is irrelevant to them.
        assert int(dut.o_device_request_pending.value) == 0
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        await _advance_cycle(dut)
        await _advance_cycle(dut)


@cocotb.test()
async def test_blocker_returning_after_arming_still_blocks_accept(dut: Any) -> None:
    """A write-port blocker that appears after arming keeps a device read parked.

    Arming only adds a precondition; the accept checks every live blocker again.
    Once the blocker leaves, the request re-arms and is read exactly once.
    """
    await _setup_test(dut)
    dut.i_sq_committed_empty.value = 1
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = UART_RX_DATA_MMIO_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    await _settle()
    await _advance_cycle(dut)
    dut.i_lq_mem_read_en.value = 0
    dut.i_lq_mem_addr_valid.value = 0
    # Both pending cycles pass with every blocker open, so the request arms.
    await _advance_arming_cycle(dut)
    assert int(dut.device_accept_armed_q.value) == 1
    # The SQ takes the write port in the cycle the accept would fire.
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = FAST_ADDR
    dut.i_sq_mem_write_byte_en.value = 0b1111
    await _settle()
    assert int(dut.o_data_mem_read_enable.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0
    assert int(dut.o_lq_mem_request_valid.value) == 1

    for _ in range(3):
        await _advance_cycle(dut)
        assert int(dut.device_accept_armed_q.value) == 0
        assert int(dut.o_data_mem_read_enable.value) == 0
        assert int(dut.o_mmio_read_pulse.value) == 0
        assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0
        assert int(dut.o_lq_mem_request_valid.value) == 1

    # The port frees: one re-arm cycle, then the read fires once.
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    await _advance_rearm_cycle(dut)
    assert int(dut.o_data_mem_read_enable.value) == 1
    assert int(dut.o_mmio_read_pulse.value) == 1
    assert int(dut.o_mmio_load_addr.value) == UART_RX_DATA_MMIO_ADDR
    await _advance_cycle(dut)
    assert int(dut.o_lq_mem_request_valid.value) == 0
    assert int(dut.o_mmio_read_pulse.value) == 0
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 1
    await _advance_cycle(dut)
    assert int(dut.o_mmio_uart_rx_ready_pulse.value) == 0


@cocotb.test()
async def test_amo_write_bram_and_priority(dut: Any) -> None:
    """Check AMO writes hit BRAM and defer to SQ priority."""
    await _setup_test(dut)
    # AMO alone: done combinationally, BRAM write-enable asserted.
    dut.i_amo_mem_write_en.value = 1
    dut.i_amo_mem_write_addr.value = FAST_ADDR + 8
    dut.i_amo_mem_write_data.value = 0x77
    await _settle()
    assert int(dut.o_amo_mem_write_done.value) == 1
    # Word-lane strobe on the 64-bit beat: addr[2]=0 selects the low lanes
    # (hw/rtl/README.md, "Data-tier bus contract").
    assert int(dut.o_data_mem_bram_byte_wr_en.value) == 0x0F
    assert int(dut.o_data_mem_bram_write_any.value) == 1
    # SQ arrives: AMO must defer.
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = FAST_ADDR
    dut.i_sq_mem_write_byte_en.value = 0b1111
    await _settle()
    assert int(dut.o_amo_mem_write_done.value) == 0
    assert int(dut.o_data_mem_addr.value) == FAST_ADDR, "SQ owns the address mux"
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    dut.i_amo_mem_write_en.value = 0
    await _advance_cycle(dut)


@cocotb.test()
async def test_amo_cached_write_handshake(dut: Any) -> None:
    """A cached-region AMO write is masked off BRAM and forwarded to the cache.

    The LQ holds i_amo_mem_write_en high for the whole write phase, so the
    adapter must see a single-cycle cached byte-enable pulse (it re-enqueues on
    every non-zero strobe cycle), the new value on o_data_mem_cached_wr_data
    that same cycle, and the AMO done only when the adapter reports completion.
    The launch comes from a register, one cycle after the enable.
    """
    await _setup_test(dut)
    dut.i_amo_mem_write_en.value = 1
    dut.i_amo_mem_write_addr.value = CACHED_ADDR
    dut.i_amo_mem_write_is_cached.value = 1
    dut.i_amo_mem_write_data.value = 0xCAFEF00D
    await _settle()
    # The enable's own cycle arms the launch register: nothing reaches the cache.
    assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0
    assert int(dut.o_amo_mem_write_done.value) == 0
    await _advance_cycle(dut)
    await _settle()
    # Launch cycle: masked off BRAM, single word-wide strobe to the cache, with
    # the AMO new value on the cached write-data bus. No done yet.
    assert int(dut.o_data_mem_bram_byte_wr_en.value) == 0, (
        "cached AMO must not hit BRAM"
    )
    # Word-lane strobe on the 64-bit beat: CACHED_ADDR has addr[2]=1, so the
    # AMO word occupies the high lanes (hw/rtl/README.md, "Data-tier bus contract").
    assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0xF0
    assert int(dut.o_data_mem_cached_wr_data.value) == 0xCAFEF00D
    assert int(dut.o_amo_mem_write_done.value) == 0, "no fast done for a cached AMO"
    await _advance_cycle(dut)
    # The held enable must not repeat the cached strobe while the adapter is busy.
    dut.i_cached_write_inflight.value = 1
    await _settle()
    assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0, (
        "cached AMO strobe must be a single-cycle pulse"
    )
    assert int(dut.o_amo_mem_write_done.value) == 0
    for _ in range(4):
        await _advance_cycle(dut)
        assert int(dut.o_data_mem_cached_byte_wr_en.value) == 0
        assert int(dut.o_amo_mem_write_done.value) == 0
    # Adapter reports completion: AMO done pulses, SQ done stays low (no store).
    dut.i_cached_write_done.value = 1
    dut.i_cached_write_inflight.value = 0
    await _settle()
    assert int(dut.o_amo_mem_write_done.value) == 1
    assert int(dut.o_sq_mem_write_done.value) == 0, (
        "cached AMO done must not hit the SQ"
    )
    dut.i_amo_mem_write_en.value = 0
    dut.i_amo_mem_write_is_cached.value = 0
    dut.i_cached_write_done.value = 0
    await _advance_cycle(dut)
    assert int(dut.o_amo_mem_write_done.value) == 0


@cocotb.test()
async def test_cached_read_enable_not_spurious(dut: Any) -> None:
    """Check low-BRAM loads never pulse the cached read enable."""
    await _setup_test(dut)
    for addr in (0x0, 0x1FFC, FAST_ADDR):
        dut.i_lq_mem_read_en.value = 1
        dut.i_lq_mem_read_addr.value = addr
        dut.i_lq_mem_addr_valid.value = 1
        await _settle()
        assert int(dut.o_data_mem_cached_read_enable.value) == 0
        await _advance_cycle(dut)
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        await _advance_cycle(dut)


@cocotb.test()
async def test_disjoint_writes_over_parked_read(dut: Any) -> None:
    """Verify SQ write priority over a parked read and launch on the first write-free cycle."""
    await _setup_test(dut)
    dut.i_lq_mem_read_en.value = 1
    dut.i_lq_mem_read_addr.value = FAST_ADDR
    dut.i_lq_mem_addr_valid.value = 1
    dut.i_sq_mem_write_en.value = 1
    dut.i_sq_mem_write_addr.value = FAST_ADDR + 64
    dut.i_sq_mem_write_byte_en.value = 255
    for cycle in range(2048):
        dut.i_sq_mem_write_data.value = cycle
        await _settle()
        assert int(dut.o_data_mem_bram_byte_wr_en.value) == 255
        assert int(dut.o_data_mem_addr.value) == FAST_ADDR + 64
        assert not dut.o_data_mem_read_enable.value
        await _advance_cycle(dut)
        dut.i_lq_mem_read_en.value = 0
        dut.i_lq_mem_addr_valid.value = 0
        assert dut.o_sq_mem_write_done.value and dut.o_lq_mem_request_valid.value
    dut.i_sq_mem_write_en.value = 0
    dut.i_sq_mem_write_byte_en.value = 0
    dut.i_data_mem_rd_data.value = 0xCAFE
    await _settle()
    assert (
        dut.o_data_mem_read_enable.value and int(dut.o_data_mem_addr.value) == FAST_ADDR
    )
    await _advance_cycle(dut)
    assert dut.o_lq_mem_read_valid.value and int(dut.o_lq_mem_read_data.value) == 0xCAFE
    await _advance_cycle(dut)
    assert not dut.o_lq_mem_request_valid.value and not dut.o_lq_mem_read_valid.value
    dut._log.info("Parked read launched on first free cycle after 2048 writes")
