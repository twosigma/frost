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

"""Compare data_mem_response_mux with direct selection through two real routers.

The reference receives MMIO data when valid, otherwise BRAM data, plus a
separate cached payload. The other router receives the merged payload on
both inputs. After two reset edges, compare all outputs before and after
each edge, even when invalid. Standalone 32- and 64-bit instances check
the LUT truth table with portable logic and LUT5 primitives.
"""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

MASK64 = (1 << 64) - 1
FAST_ADDR = 0x100
CACHED_ADDR = 0x80001230
FIFO_ADDR = 0x40000008
OUTPUTS = (
    "cached_read_ready",
    "cached_read_held",
    "data_mem_addr",
    "data_mem_wr_data",
    "data_mem_per_byte_wr_en",
    "data_mem_bram_byte_wr_en",
    "data_mem_bram_write_any",
    "data_mem_read_enable",
    "data_mem_cached_byte_wr_en",
    "data_mem_cached_wr_data",
    "data_mem_cached_read_enable",
    "data_mem_cached_read_id",
    "data_mem_cached_read_no_merge",
    "mmio_read_pulse",
    "mmio_load_addr",
    "mmio_load_valid",
    "mmio_fifo0_read_pulse",
    "mmio_fifo1_read_pulse",
    "mmio_uart_rx_ready_pulse",
    "sq_mem_write_done",
    "amo_mem_write_done",
    "lq_mem_request_valid",
    "device_request_pending",
    "lq_mem_read_data",
    "lq_mem_read_valid",
    "lq_mem_read_is_cached",
    "lq_mem_read_id",
)
INPUTS = (
    "clk",
    "rst",
    "flush_all",
    "sq_mem_write_en",
    "sq_mem_write_addr",
    "sq_mem_write_data",
    "sq_mem_write_byte_en",
    "sq_mem_write_is_mmio",
    "sq_mem_write_is_cached",
    "amo_mem_write_en",
    "amo_mem_write_addr",
    "amo_mem_write_data",
    "amo_mem_write_is_dword",
    "lq_mem_read_en",
    "lq_mem_read_addr",
    "lq_mem_addr_valid",
    "lq_mem_read_id",
    "lq_mem_read_no_merge",
    "sq_committed_empty",
    "data_mem_rd_data",
    "cached_read_data",
    "cached_read_id",
    "cached_read_valid",
    "cached_write_done",
    "cached_write_inflight",
    "mmio_read_data",
    "mmio_read_valid",
    "helper_cached_read_ready",
)


class RouterPair:
    """Drive only the common inputs, checking every observable router output."""

    def __init__(self, dut: Any) -> None:
        """Bind the common top-level signals and actual cached-id width."""
        self.dut = dut
        self.samples = 0
        self.id_mask = (1 << len(dut.i_cached_read_id)) - 1

    def drive(self, **values: int) -> None:
        """Update common inputs without advancing the clock."""
        for name, value in values.items():
            getattr(self.dut, "i_" + name).value = value

    def value(self, name: str) -> int:
        """Read one settled top-level signal."""
        return int(getattr(self.dut, name).value)

    async def sample(self) -> dict[str, int]:
        """Settle and compare every output, plus independently selected data."""
        await Timer(1, unit="ns")
        self.samples += 1
        observed = {}
        for name in OUTPUTS:
            actual = self.value("o_" + name)
            expected = self.value("o_ref_" + name)
            assert actual == expected, (self.samples, name, hex(actual), hex(expected))
            observed[name] = actual
        fast = (
            self.value("i_mmio_read_data")
            if self.value("i_mmio_read_valid")
            else (self.value("i_data_mem_rd_data"))
        )
        standalone = (
            self.value("i_cached_read_data")
            if self.value("i_helper_cached_read_ready")
            else fast
        )
        assert self.value("o_standalone64") == standalone
        assert self.value("o_standalone32") == standalone & 0xFFFFFFFF
        selected = (
            self.value("i_cached_read_data") if observed["cached_read_ready"] else fast
        )
        assert self.value("o_selected_read_data") == selected
        assert observed["lq_mem_read_data"] == selected
        return observed

    async def edge(self) -> dict[str, int]:
        """Check before and after a rising edge and return the post-edge values."""
        await self.sample()
        self.drive(clk=1)
        observed = await self.sample()
        self.drive(clk=0)
        await self.sample()
        return observed

    async def reset(self) -> None:
        """Apply two reset edges before comparing the independent router states."""
        self.drive(**dict.fromkeys(INPUTS, 0))
        self.drive(rst=1, sq_committed_empty=1)
        for _ in range(2):
            await Timer(1, unit="ns")
            self.drive(clk=1)
            await Timer(1, unit="ns")
            self.drive(clk=0)
        self.drive(rst=0)
        await self.sample()


@cocotb.test()
async def test_helper_truth_table_and_walking_bits(dut: Any) -> None:
    """All 32 input combinations and every data bit agree at widths 32 and 64."""
    pair = RouterPair(dut)
    await pair.reset()
    for row in range(32):
        pair.drive(
            data_mem_rd_data=MASK64 if row & 1 else 0,
            mmio_read_data=MASK64 if row & 2 else 0,
            cached_read_data=MASK64 if row & 4 else 0,
            mmio_read_valid=(row >> 3) & 1,
            helper_cached_read_ready=(row >> 4) & 1,
        )
        await pair.sample()
    rng = random.Random(0x5253504D5558)
    for selector in range(4):
        for bit in range(64):
            pair.drive(
                data_mem_rd_data=1 << bit,
                mmio_read_data=MASK64 ^ (1 << bit),
                cached_read_data=rng.getrandbits(64),
                mmio_read_valid=selector & 1,
                helper_cached_read_ready=(selector >> 1) & 1,
            )
            await pair.sample()


@cocotb.test()
async def test_fast_overlap_and_stale_mmio_cached_payload(dut: Any) -> None:
    """Fast beats retain priority; a stale MMIO valid cannot corrupt cached data."""
    pair = RouterPair(dut)
    await pair.reset()
    bram, mmio, cached = 0x12345678ABCDEF01, 0xFEDCBA9876543210, 0xF0E1D2C3B4A59687
    pair.drive(
        data_mem_rd_data=bram,
        mmio_read_data=mmio,
        cached_read_data=cached,
        mmio_read_valid=1,
        cached_read_valid=1,
        cached_read_id=pair.id_mask,
    )
    out = await pair.sample()
    assert out["cached_read_ready"] == out["lq_mem_read_is_cached"] == 1
    assert out["lq_mem_read_data"] == cached
    assert out["lq_mem_read_id"] == pair.id_mask
    pair.drive(lq_mem_read_en=1, lq_mem_addr_valid=1, lq_mem_read_addr=FAST_ADDR)
    assert (await pair.sample())["data_mem_read_enable"] == 1
    out = await pair.edge()
    assert out["cached_read_ready"] == out["lq_mem_read_is_cached"] == 0
    assert out["cached_read_held"] == out["lq_mem_read_valid"] == 1
    assert out["lq_mem_read_data"] == mmio
    pair.drive(mmio_read_valid=0)
    assert (await pair.sample())["lq_mem_read_data"] == bram
    # Consecutive fast accepts hold exactly the same cached response and id.
    for _ in range(3):
        out = await pair.edge()
        assert out["cached_read_held"] == 1
        assert out["lq_mem_read_id"] == pair.id_mask
    pair.drive(lq_mem_read_en=0, lq_mem_addr_valid=0, mmio_read_valid=1)
    out = await pair.edge()
    assert out["cached_read_ready"] == out["lq_mem_read_is_cached"] == 1
    assert out["lq_mem_read_data"] == cached
    # An invalid cached response still passes its data and id through.
    pair.drive(cached_read_valid=0, cached_read_id=0)
    out = await pair.sample()
    assert out["lq_mem_read_valid"] == 0
    assert out["lq_mem_read_data"] == cached
    assert out["lq_mem_read_id"] == 0


@cocotb.test()
async def test_device_drain_stalls_flush_reset_and_side_effects(dut: Any) -> None:
    """Device parking, drain, flush, reset, and destructive pulses match the reference."""
    pair = RouterPair(dut)
    await pair.reset()
    pair.drive(
        sq_committed_empty=0,
        lq_mem_read_en=1,
        lq_mem_addr_valid=1,
        lq_mem_read_addr=FIFO_ADDR,
        cached_read_valid=1,
        cached_read_id=3,
        cached_read_data=0xABCDEF0123456789,
        mmio_read_data=0xDEADFEED11223344,
        mmio_read_valid=1,
    )
    assert (await pair.sample())["mmio_read_pulse"] == 0
    await pair.edge()
    pair.drive(lq_mem_read_en=0, lq_mem_addr_valid=0, lq_mem_read_addr=FAST_ADDR)
    for _ in range(3):
        out = await pair.edge()
        assert out["lq_mem_request_valid"] == 1
        assert out["mmio_read_pulse"] == out["mmio_fifo0_read_pulse"] == 0
        assert out["lq_mem_read_is_cached"] == 1
    pair.drive(sq_committed_empty=1)
    assert (await pair.sample())["mmio_read_pulse"] == 0
    out = await pair.edge()
    assert out["mmio_read_pulse"] == out["mmio_load_valid"] == 1
    assert out["mmio_load_addr"] == FIFO_ADDR
    out = await pair.edge()
    assert out["mmio_read_pulse"] == 0
    assert out["mmio_fifo0_read_pulse"] == 1
    assert out["mmio_fifo1_read_pulse"] == out["mmio_uart_rx_ready_pulse"] == 0
    assert out["lq_mem_read_data"] == 0xDEADFEED11223344
    assert out["cached_read_held"] == 1
    await pair.edge()
    # Cancel a separately captured but unaccepted device request under flush.
    pair.drive(
        sq_committed_empty=0,
        lq_mem_read_en=1,
        lq_mem_addr_valid=1,
        lq_mem_read_addr=FIFO_ADDR + 4,
    )
    await pair.edge()
    pair.drive(lq_mem_read_en=0, lq_mem_addr_valid=0, flush_all=1, sq_committed_empty=1)
    assert (await pair.sample())["mmio_read_pulse"] == 0
    out = await pair.edge()
    assert out["lq_mem_request_valid"] == out["mmio_fifo1_read_pulse"] == 0
    pair.drive(flush_all=0)
    for _ in range(4):
        out = await pair.edge()
        assert out["mmio_read_pulse"] == out["mmio_fifo1_read_pulse"] == 0
    # Synchronous reset clears the fast response but does not mask a valid cached one.
    pair.drive(lq_mem_read_en=1, lq_mem_addr_valid=1, lq_mem_read_addr=FAST_ADDR)
    assert (await pair.edge())["cached_read_ready"] == 0
    pair.drive(lq_mem_read_en=0, rst=1)
    out = await pair.edge()
    assert out["cached_read_ready"] == out["lq_mem_read_is_cached"] == 1
    assert out["lq_mem_read_valid"] == 1
    assert out["mmio_read_pulse"] == out["mmio_fifo0_read_pulse"] == 0


@cocotb.test()
async def test_parked_request_identity_and_write_arbitration(dut: Any) -> None:
    """Keep a parked load's identity through serialized AMO and SQ writes."""
    pair = RouterPair(dut)
    await pair.reset()
    pair.drive(
        amo_mem_write_en=1,
        amo_mem_write_addr=0x408,
        amo_mem_write_data=0x55667788,
        amo_mem_write_is_dword=1,
        lq_mem_read_en=1,
        lq_mem_addr_valid=1,
        lq_mem_read_addr=CACHED_ADDR,
        lq_mem_read_id=pair.id_mask,
        lq_mem_read_no_merge=1,
    )
    out = await pair.sample()
    assert out["data_mem_addr"] == 0x408
    assert out["data_mem_wr_data"] == 0x55667788
    assert out["data_mem_bram_byte_wr_en"] == 0xFF
    assert out["amo_mem_write_done"] == 1
    assert out["data_mem_read_enable"] == 0
    assert (await pair.edge())["lq_mem_request_valid"] == 1

    # Hand the port to SQ after the BRAM AMO completes.
    pair.drive(
        amo_mem_write_en=0,
        sq_mem_write_en=1,
        sq_mem_write_addr=0x300,
        sq_mem_write_data=0x11223344,
        sq_mem_write_byte_en=0xF0,
        sq_committed_empty=0,
        lq_mem_read_en=0,
        lq_mem_addr_valid=0,
        lq_mem_read_addr=FAST_ADDR,
        lq_mem_read_id=0,
        lq_mem_read_no_merge=0,
    )
    out = await pair.sample()
    assert out["data_mem_addr"] == 0x300
    assert out["data_mem_wr_data"] == 0x11223344
    assert out["data_mem_bram_byte_wr_en"] == 0xF0
    assert out["data_mem_read_enable"] == 0
    assert (await pair.edge())["sq_mem_write_done"] == 1

    # The next SQ write leaves the adapter busy after the launch pulse ends.
    pair.drive(sq_mem_write_addr=CACHED_ADDR + 8, sq_mem_write_is_cached=1)
    out = await pair.sample()
    assert out["data_mem_addr"] == CACHED_ADDR + 8
    assert out["data_mem_bram_byte_wr_en"] == 0
    assert out["data_mem_cached_byte_wr_en"] == 0xF0
    assert out["data_mem_cached_wr_data"] == 0x11223344
    assert out["data_mem_read_enable"] == 0
    assert (await pair.edge())["lq_mem_request_valid"] == 1
    pair.drive(sq_mem_write_en=0, cached_write_inflight=1)
    for _ in range(3):
        out = await pair.edge()
        assert out["lq_mem_request_valid"] == 1
        assert out["data_mem_read_enable"] == 0
    pair.drive(cached_write_inflight=0, cached_write_done=1)
    out = await pair.sample()
    assert out["sq_mem_write_done"] == 1
    assert out["data_mem_cached_read_enable"] == 1
    assert out["data_mem_addr"] == CACHED_ADDR
    assert out["data_mem_cached_read_id"] == pair.id_mask
    assert out["data_mem_cached_read_no_merge"] == 1
    assert (await pair.edge())["lq_mem_request_valid"] == 0
    pair.drive(
        cached_write_done=0,
        sq_committed_empty=1,
        cached_read_valid=1,
        cached_read_id=pair.id_mask,
        cached_read_data=0x1234FEDCBA987654,
        mmio_read_valid=1,
        mmio_read_data=0x1111111111111111,
    )
    out = await pair.sample()
    assert out["lq_mem_read_valid"] == 1
    assert out["lq_mem_read_is_cached"] == 1
    assert out["lq_mem_read_id"] == pair.id_mask
    assert out["lq_mem_read_data"] == 0x1234FEDCBA987654


@cocotb.test()
async def test_randomized_exact_cycle_router_pair(dut: Any) -> None:
    """Independent payloads and valid bits accompany legal one-entry request traffic."""
    pair = RouterPair(dut)
    await pair.reset()
    rng = random.Random(0x5EA064)
    ram_addresses = (FAST_ADDR, FAST_ADDR + 8, CACHED_ADDR, CACHED_ADDR + 8)
    amo_word_addresses = (*ram_addresses, *(addr + 4 for addr in ram_addresses))
    addresses = (*ram_addresses, FIFO_ADDR, FIFO_ADDR + 4, FIFO_ADDR - 4, 0x50001234)
    coverage = dict.fromkeys(
        (
            "fast",
            "cached",
            "overlap",
            "stale",
            "pending",
            "flush_pending",
            "sq_stall",
            "amo_stall",
            "cached_write_stall",
            "cached_amo_done",
            "bram_amo_w_0f",
            "bram_amo_w_f0",
            "cached_amo_w_0f",
            "cached_amo_w_f0",
        ),
        0,
    )
    amo_request: tuple[int, int, int] | None = None
    cached_write_cycles = 0
    for cycle in range(1200):
        pending = pair.value("o_lq_mem_request_valid")
        reset = cycle % 137 == 136
        flush = rng.randrange(23) == 0
        lq_read = not pending and rng.randrange(3) == 0
        sq_addr = rng.choice(addresses)
        # An AMO owns the port from its first enable through its done edge.
        # Delay new writes while the cached adapter still owes a completion.
        sq_empty = amo_request is not None or rng.randrange(2) == 0
        write_available = not reset and amo_request is None and not cached_write_cycles
        sq_write = write_available and not sq_empty and rng.randrange(4) == 0
        if write_available and sq_empty and rng.randrange(5) == 0:
            amo_is_dword = rng.randrange(2)
            amo_request = (
                rng.choice(ram_addresses if amo_is_dword else amo_word_addresses),
                rng.getrandbits(64),
                amo_is_dword,
            )
        amo_addr, amo_data, amo_is_dword = amo_request or (0, 0, 0)
        cached_write_inflight = cached_write_cycles > 1
        cached_write_done = cached_write_cycles == 1
        pair.drive(
            rst=int(reset),
            flush_all=int(flush),
            sq_mem_write_en=int(sq_write),
            sq_mem_write_addr=sq_addr,
            sq_mem_write_data=rng.getrandbits(64),
            sq_mem_write_byte_en=rng.randrange(256),
            sq_mem_write_is_mmio=int(0x40000000 <= sq_addr < 0x4000002C),
            sq_mem_write_is_cached=int(sq_addr >= 0x80000000),
            amo_mem_write_en=int(amo_request is not None),
            amo_mem_write_addr=amo_addr,
            amo_mem_write_data=amo_data,
            amo_mem_write_is_dword=amo_is_dword,
            lq_mem_read_en=int(lq_read),
            lq_mem_read_addr=rng.choice(addresses),
            lq_mem_addr_valid=rng.randrange(2),
            lq_mem_read_id=rng.randrange(pair.id_mask + 1),
            sq_committed_empty=int(sq_empty),
            cached_write_inflight=int(cached_write_inflight),
            cached_write_done=int(cached_write_done),
            cached_read_valid=rng.randrange(2),
            cached_read_id=rng.randrange(pair.id_mask + 1),
            data_mem_rd_data=rng.getrandbits(64),
            mmio_read_data=rng.getrandbits(64),
            cached_read_data=rng.getrandbits(64),
            mmio_read_valid=rng.randrange(2),
            helper_cached_read_ready=rng.randrange(2),
        )
        out = await pair.sample()
        coverage["fast"] += 1 - out["cached_read_ready"]
        coverage["cached"] += out["lq_mem_read_is_cached"]
        coverage["overlap"] += out["cached_read_held"]
        coverage["stale"] += out["lq_mem_read_is_cached"] * pair.value(
            "i_mmio_read_valid"
        )
        coverage["pending"] += pending
        coverage["flush_pending"] += pending * flush
        stalled = (pending or lq_read) and not (
            flush or reset or out["data_mem_read_enable"]
        )
        coverage["sq_stall"] += stalled and sq_write
        coverage["amo_stall"] += stalled and amo_request is not None
        coverage["cached_write_stall"] += (
            stalled and cached_write_inflight and amo_request is None
        )
        coverage["cached_amo_done"] += cached_write_done and out["amo_mem_write_done"]
        if not reset and amo_request is not None and not amo_is_dword:
            bram_strobe = out["data_mem_bram_byte_wr_en"]
            cached_strobe = out["data_mem_cached_byte_wr_en"]
            expected_strobe = 0xF0 if amo_addr & 4 else 0x0F
            if amo_addr >= 0x80000000:
                assert bram_strobe == 0
                # Cached AMOs strobe only on launch.
                assert cached_strobe in (0, expected_strobe)
            else:
                assert bram_strobe == expected_strobe and cached_strobe == 0
            coverage["bram_amo_w_0f"] += bram_strobe == 0x0F
            coverage["bram_amo_w_f0"] += bram_strobe == 0xF0
            coverage["cached_amo_w_0f"] += cached_strobe == 0x0F
            coverage["cached_amo_w_f0"] += cached_strobe == 0xF0
        await pair.edge()
        if reset or out["amo_mem_write_done"]:
            amo_request = None
        if reset:
            cached_write_cycles = 0
        elif out["data_mem_cached_byte_wr_en"]:
            assert not cached_write_cycles, "cached write launched before completion"
            cached_write_cycles = rng.randrange(2, 7)
        elif cached_write_cycles:
            cached_write_cycles -= 1
    assert all(coverage.values()), coverage
    dut._log.info("exact-cycle samples=%d coverage=%s", pair.samples, coverage)
