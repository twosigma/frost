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

"""Check AXI responses and the owner of a read held across an uncached write."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cpu_ooo.memory.test_data_mem_request_router import (
    _clear_inputs,
    _ddr_alias_base,
)


class Bench:
    """Observe request acceptance immediately before its rising clock edge."""

    def __init__(self, dut: Any) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut

    async def step(self, **inputs: int) -> dict[str, int]:
        """Advance one clock edge and sample the interface."""
        self.dut.i_clk.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        names = (
            "uncached_read_enable",
            "uncached_read_size",
            "uncached_read_ready",
            "uncached_write_byte_en",
            "sq_mem_write_done",
            "sq_mem_write_error",
            "amo_mem_write_done",
            "amo_mem_write_error",
            "lq_mem_read_valid",
            "lq_mem_read_data",
            "lq_mem_read_error",
            "lq_mem_read_is_cached",
            "lq_mem_read_id",
            "lq_mem_request_valid",
            "lq_mem_request_is_mmio",
            "coherent_read_kind",
            "coherent_read_tag",
            "device_request_pending",
            "mmio_read_pulse",
            "cached_read_ready",
            "cached_read_held",
            "data_mem_addr",
            "data_mem_bram_byte_wr_en",
            "data_mem_bram_write_any",
            "data_mem_cached_byte_wr_en",
            "data_mem_cached_read_enable",
        )
        s = {n: int(getattr(self.dut, "o_" + n).value) for n in names}
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")
        return s

    async def reset(self) -> None:
        """Reset the device and initialize its inputs."""
        _clear_inputs(self.dut)
        await self.step(
            rst=1,
            lq_mem_read_is_mmio=0,
            coherent_read_tag=0,
            lq_mem_read_size=0,
            uncached_read_request_ready=1,
            uncached_read_valid=0,
            uncached_read_data=0,
            uncached_read_status=0,
            uncached_write_done=0,
            uncached_write_status=0,
            uncached_write_inflight=0,
        )
        await self.step(rst=0)


@cocotb.test()
async def device_read_waits_for_drain_admission_and_response(dut: Any) -> None:
    """Check that a side-effecting read is armed once, then waits for its actual response."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        lq_mem_read_en=1,
        lq_mem_addr_valid=1,
        lq_mem_read_addr=0x4000_0004,
        lq_mem_read_size=2,
        sq_committed_empty=0,
    )
    assert not s["uncached_read_enable"]
    for _ in range(6):
        s = await b.step(lq_mem_read_en=0, lq_mem_read_addr=0x100, lq_mem_read_size=0)
        assert s["device_request_pending"] and not s["uncached_read_enable"]
    for _ in range(4):
        s = await b.step(sq_committed_empty=1, uncached_read_request_ready=0)
        assert not s["uncached_read_enable"] and not s["mmio_read_pulse"]
    s = await b.step(uncached_read_request_ready=1)
    assert s["uncached_read_enable"] and s["mmio_read_pulse"]
    assert s["data_mem_addr"] == 0x4000_0004 and s["uncached_read_size"] == 2
    for _ in range(20):
        s = await b.step()
        assert not s["uncached_read_enable"] and not s["mmio_read_pulse"]
        assert not s["lq_mem_read_valid"], "fixed-cycle response escaped in AXI mode"
    s = await b.step(
        uncached_read_valid=1,
        uncached_read_data=0x1234_0000_0000,
        uncached_read_status=3,
        cached_read_valid=1,
        cached_read_data=0x9999,
        cached_read_id=5,
    )
    assert s["lq_mem_read_valid"] and s["lq_mem_read_error"]
    assert s["lq_mem_read_data"] == 0x1234_0000_0000 and not s["lq_mem_read_is_cached"]
    assert (
        s["uncached_read_ready"]
        and not s["cached_read_ready"]
        and s["cached_read_held"]
    )
    s = await b.step(uncached_read_valid=0)
    assert s["lq_mem_read_is_cached"] and s["lq_mem_read_id"] == 5
    assert s["lq_mem_read_data"] == 0x9999 and not s["lq_mem_read_error"]


@cocotb.test()
async def nc_memory_reads_accept_live(dut: Any) -> None:
    """NC memory can issue with older committed stores and interrupt hold set."""
    b = Bench(dut)
    for addr in (0x104, _ddr_alias_base(dut) + 0x104):
        await b.reset()
        s = await b.step(
            lq_mem_read_en=1,
            lq_mem_addr_valid=1,
            lq_mem_read_addr=addr,
            lq_mem_read_is_mmio=1,
            coherent_read_kind=0,
            sq_committed_empty=0,
            device_start_hold=1,
        )
        assert s["lq_mem_request_is_mmio"]
        assert s["uncached_read_enable"] and s["data_mem_addr"] == addr
        assert not s["mmio_read_pulse"] and not s["device_request_pending"]
        s = await b.step(lq_mem_read_en=0, uncached_read_valid=1)
        assert s["lq_mem_read_valid"] and not s["lq_mem_request_valid"]


@cocotb.test()
async def held_nc_read_across_store(dut: Any) -> None:
    """Keep the parked read's attributes when a store borrows its address bus."""
    b = Bench(dut)
    for store, bram_mask in ((0x1004, 0xF0), (_ddr_alias_base(dut) + 0x1004, 0)):
        await b.reset()
        s = await b.step(
            lq_mem_read_en=1,
            lq_mem_addr_valid=1,
            lq_mem_read_addr=0x106,
            lq_mem_read_size=1,
            lq_mem_read_is_mmio=1,
            coherent_read_tag=31,
            uncached_read_request_ready=0,
        )
        assert not s["uncached_read_enable"]
        # Perturb the live load while a PBMT store uses the same port.
        s = await b.step(
            lq_mem_read_en=0,
            lq_mem_addr_valid=0,
            lq_mem_read_addr=0x208,
            lq_mem_read_size=3,
            lq_mem_read_is_mmio=0,
            coherent_read_tag=0,
            sq_mem_write_en=1,
            sq_mem_write_addr=store,
            sq_mem_write_size=2,
            sq_mem_write_is_mmio=1,
            sq_mem_write_byte_en=0xF0,
            sq_committed_empty=0,
        )
        assert s["lq_mem_request_valid"] and not s["uncached_read_enable"]
        assert s["data_mem_addr"] == store and s["uncached_write_byte_en"] == 0xF0
        assert s["data_mem_bram_byte_wr_en"] == bram_mask
        s = await b.step(sq_mem_write_en=0, uncached_write_inflight=1)
        assert s["lq_mem_request_valid"] and not s["uncached_read_enable"]
        s = await b.step(uncached_write_inflight=0, uncached_write_done=1)
        assert s["sq_mem_write_done"] and not s["uncached_read_enable"]
        s = await b.step(
            uncached_write_done=0, uncached_read_request_ready=1, device_start_hold=1
        )
        assert s["uncached_read_enable"] and s["data_mem_addr"] == 0x106
        assert s["lq_mem_request_is_mmio"] and s["uncached_read_size"] == 1
        assert s["coherent_read_kind"] == 0 and s["coherent_read_tag"] == 31
        assert not s["device_request_pending"] and not s["mmio_read_pulse"]
        s = await b.step(uncached_read_valid=1)
        assert s["lq_mem_read_valid"] and not s["uncached_read_enable"]
        assert not s["lq_mem_request_valid"] and not s["lq_mem_request_is_mmio"]


@cocotb.test()
async def io_memory_reads_wait_without_peripheral_strobes(dut: Any) -> None:
    """Keep IO attributes with the parked read through a BRAM write and its reply."""
    b = Bench(dut)
    for addr, store_mmio in ((0x104, 0), (_ddr_alias_base(dut) + 0x104, 1)):
        await b.reset()
        s = await b.step(
            lq_mem_read_en=1,
            lq_mem_addr_valid=1,
            lq_mem_read_addr=addr,
            lq_mem_read_is_mmio=1,
            lq_mem_read_size=2,
            coherent_read_tag=31,
            coherent_read_kind=3,  # LqReadDevice
            sq_committed_empty=0,
        )
        assert not s["uncached_read_enable"]
        # An older write-through store takes the shared address bus. The
        # physical BRAM lanes are the same for Normal and NC stores. Change
        # the live load inputs while the router owns the IO request.
        s = await b.step(
            lq_mem_read_en=0,
            lq_mem_addr_valid=0,
            lq_mem_read_addr=0x200,
            lq_mem_read_size=0,
            lq_mem_read_is_mmio=0,
            coherent_read_kind=0,
            coherent_read_tag=0,
            sq_mem_write_en=1,
            sq_mem_write_addr=0x3_FFFC,
            sq_mem_write_size=2,
            sq_mem_write_is_mmio=store_mmio,
            sq_mem_write_byte_en=0xF0,
        )
        assert s["data_mem_addr"] == 0x3_FFFC
        assert s["uncached_write_byte_en"] == s["data_mem_bram_byte_wr_en"] == 0xF0
        assert s["device_request_pending"] and not s["uncached_read_enable"]
        for _ in range(4):
            s = await b.step(sq_mem_write_en=0, uncached_write_inflight=1)
            assert s["device_request_pending"] and not s["uncached_read_enable"]
            assert not s["mmio_read_pulse"]
        s = await b.step(uncached_write_inflight=0, uncached_write_done=1)
        assert s["sq_mem_write_done"] and not s["uncached_read_enable"]
        s = await b.step(sq_committed_empty=1, uncached_write_done=0)
        assert not s["uncached_read_enable"]
        s = await b.step()
        assert s["lq_mem_request_is_mmio"] and s["uncached_read_size"] == 2
        assert s["coherent_read_tag"] == 31 and s["coherent_read_kind"] == 3
        assert s["uncached_read_enable"] and s["data_mem_addr"] == addr
        assert not s["mmio_read_pulse"]
        s = await b.step(uncached_read_valid=1)
        assert s["lq_mem_read_valid"] and not s["uncached_read_enable"]


@cocotb.test()
async def flush_cancels_unaccepted_device_read(dut: Any) -> None:
    """Cancel the held request before the peripheral sees a transaction."""
    b = Bench(dut)
    await b.reset()
    await b.step(
        lq_mem_read_en=1,
        lq_mem_read_addr=0x4000_0008,
        lq_mem_read_size=2,
        uncached_read_request_ready=0,
    )
    await b.step(lq_mem_read_en=0)
    await b.step()
    s = await b.step(flush_all=1, uncached_read_request_ready=1)
    assert not s["uncached_read_enable"] and not s["mmio_read_pulse"]
    for _ in range(6):
        s = await b.step(flush_all=0)
        assert not s["lq_mem_request_valid"] and not s["uncached_read_enable"]
        assert not s["lq_mem_read_valid"]


@cocotb.test()
async def pbmt_bram_store_waits_for_reply(dut: Any) -> None:
    """Check AXI request and response timing when local lanes are selected."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        sq_mem_write_en=1,
        sq_mem_write_addr=0x1004,
        sq_mem_write_is_mmio=1,
        sq_mem_write_byte_en=0xF0,
    )
    assert s["data_mem_addr"] == 0x1004
    assert s["data_mem_bram_byte_wr_en"] == 0xF0 and s["data_mem_bram_write_any"]
    assert s["uncached_write_byte_en"] == 0xF0 and not s["sq_mem_write_done"]
    s = await b.step(sq_mem_write_en=0, uncached_write_inflight=1)
    assert not s["sq_mem_write_done"] and not s["data_mem_bram_write_any"]
    s = await b.step(uncached_write_done=1, uncached_write_inflight=0)
    assert s["sq_mem_write_done"] and not s["sq_mem_write_error"]


@cocotb.test()
async def uncached_store_waits_for_b_and_returns_error(dut: Any) -> None:
    """SQ completion and fence-drain progress wait for the real write reply."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        sq_mem_write_en=1,
        sq_mem_write_addr=0x4000_0000,
        sq_mem_write_is_mmio=1,
        sq_mem_write_byte_en=15,
    )
    assert s["uncached_write_byte_en"] == 15 and not s["sq_mem_write_done"]
    for _ in range(20):
        s = await b.step(sq_mem_write_en=0, uncached_write_inflight=1)
        assert not s["sq_mem_write_done"] and not s["uncached_write_byte_en"]
    s = await b.step(
        uncached_write_done=1, uncached_write_status=2, uncached_write_inflight=0
    )
    assert s["sq_mem_write_done"] and s["sq_mem_write_error"]
    assert not s["amo_mem_write_done"] and not s["amo_mem_write_error"]
    s = await b.step(uncached_write_done=0)
    assert not s["sq_mem_write_done"] and not s["sq_mem_write_error"]


@cocotb.test()
async def uncached_amo_write_is_not_reissued_while_waiting(dut: Any) -> None:
    """Check that the LQ's level request turns into exactly one narrow write handoff."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        amo_mem_write_en=1,
        amo_mem_write_addr=0x104,
        amo_mem_write_data=0xAA,
        amo_mem_write_is_dword=0,
    )
    assert s["uncached_write_byte_en"] == 0xF0
    for _ in range(20):
        s = await b.step(uncached_write_inflight=1)
        assert not s["uncached_write_byte_en"] and not s["amo_mem_write_done"]
    s = await b.step(
        uncached_write_done=1, uncached_write_status=3, uncached_write_inflight=0
    )
    assert s["amo_mem_write_done"] and s["amo_mem_write_error"]
    assert not s["sq_mem_write_done"] and not s["sq_mem_write_error"]
    s = await b.step(amo_mem_write_en=0, uncached_write_done=0)
    assert not s["uncached_write_byte_en"] and not s["amo_mem_write_done"]


@cocotb.test()
async def fatal_stop_blocks_new_accesses_but_drains_responses(dut: Any) -> None:
    """Suppress every request source without stranding an accepted response."""
    b = Bench(dut)
    for cached in (0, 1):
        for source in ("sq", "amo", "lq"):
            await b.reset()
            addr = 0x80000100 if cached else 0x100
            if source == "lq":
                request = dict(
                    lq_mem_read_en=1, lq_mem_addr_valid=1, lq_mem_read_addr=addr
                )
            elif source == "sq":
                request = dict(
                    sq_mem_write_en=1,
                    sq_mem_write_addr=addr,
                    sq_mem_write_byte_en=255,
                    sq_mem_write_is_cached=cached,
                )
            else:
                request = dict(
                    amo_mem_write_en=1,
                    amo_mem_write_addr=addr,
                    amo_mem_write_is_dword=1,
                    amo_mem_write_is_cached=cached,
                )
            for _ in range(4):
                s = await b.step(block_new_requests=1, **request)
                assert s["data_mem_addr"] == addr
                assert not s["uncached_write_byte_en"]
                assert not s["uncached_read_enable"]
                assert not s["data_mem_cached_byte_wr_en"]
                assert not s["data_mem_cached_read_enable"]
                assert not s["lq_mem_request_valid"]
            s = await b.step(
                uncached_read_valid=1,
                uncached_read_data=0x1234,
                uncached_write_done=1,
            )
            assert s["uncached_read_ready"] and s["lq_mem_read_valid"]
            assert s["lq_mem_read_data"] == 0x1234
            assert s["sq_mem_write_done"]

    # A device read parked before the fatal event must not slip through when
    # the fabric becomes ready on the same edge as the stop and flush.
    await b.reset()
    await b.step(lq_mem_read_en=1, lq_mem_read_addr=0x40000008)
    await b.step(lq_mem_read_en=0, uncached_read_request_ready=0)
    for _ in range(3):
        await b.step()
    s = await b.step(block_new_requests=1, flush_all=1, uncached_read_request_ready=1)
    assert not s["uncached_read_enable"] and not s["mmio_read_pulse"]
    assert not (await b.step())["lq_mem_request_valid"]
