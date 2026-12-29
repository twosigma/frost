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

"""Check DDR addressing, split writes, response IDs, image loading and resets.

Dense and wide sparse storage load the image and preserve writes
across reset. TestRIG starts empty, ignores the image, and clears on reset.
"""

import json
import os
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge
from cocotb_tests.clock_start import start_clock_low

from config import RVY

MEM_BYTES = 12 * 1024 * 1024
LINE_BYTES = 32
FULL_STRB = (1 << LINE_BYTES) - 1
IMAGE = sum(
    word << (32 * index)
    for index, word in enumerate(
        (
            0x01234567,
            0x89ABCDEF,
            0x10203040,
            0x50607080,
            0x90A0B0C0,
            0xD0E0F001,
            0x12345678,
            0x9ABCDEF0,
        )
    )
)


async def _wait_high(
    dut: Any, signal: Any, *, response: bool = False, exact_timing: bool = True
) -> None:
    # The checked upper limit on an isolated transfer includes the legacy
    # selection edge. Exact service timing is checked by test_axi_ddr_timing.
    raw = os.environ.get("FROST_DDR_PROFILE")
    if not raw:
        for _ in range(256):
            await RisingEdge(dut.i_clk)
            if int(signal.value):
                return
        raise AssertionError(f"Timed out waiting for {signal._name}")
    profile = json.loads(raw)
    timing = profile["timing"]
    limit = profile["max_stall"] + 1
    if response:
        longest = (
            timing["DDR_MODEL_LATENCY"]
            + timing["DDR_MODEL_LATENCY_JITTER"]
            + 7 * timing["DDR_MODEL_REORDER"]
        )
        limit = max(1, longest) + 1 - profile["stress"]
    for distance in range(1, limit + 1):
        await RisingEdge(dut.i_clk)
        if int(signal.value):
            if (
                response
                and exact_timing
                and not (
                    timing["DDR_MODEL_LATENCY_JITTER"] or timing["DDR_MODEL_REORDER"]
                )
            ):
                assert distance == limit, (
                    f"Early {signal._name} at +{distance}, expected +{limit}"
                )
            return
    raise AssertionError(f"Timed out waiting for {signal._name}")


async def _reset(dut: Any) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


async def _check_read(dut: Any, address: int, expected: int) -> None:
    def check_offer() -> None:
        assert int(dut.o_axi_rvalid.value)
        assert int(dut.o_axi_rid.value) == 0
        assert int(dut.o_axi_rresp.value) == 0
        assert int(dut.o_axi_rlast.value) == 1
        actual = int(dut.o_axi_rdata.value)
        assert actual == expected, (
            f"DDR read at {address:#x}: got {actual:#x}, expected {expected:#x}"
        )

    await FallingEdge(dut.i_clk)
    dut.i_axi_arid.value = 0
    dut.i_axi_araddr.value = address
    dut.i_axi_arvalid.value = 1
    await _wait_high(dut, dut.o_axi_arready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_arvalid.value = 0
    await _wait_high(dut, dut.o_axi_rvalid, response=True)
    check_offer()
    await FallingEdge(dut.i_clk)
    dut.i_axi_rready.value = 1
    await RisingEdge(dut.i_clk)
    check_offer()
    await FallingEdge(dut.i_clk)
    dut.i_axi_rready.value = 0


async def _aw(dut: Any, wid: int, address: int) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_axi_awid.value = wid
    dut.i_axi_awaddr.value = address
    dut.i_axi_awvalid.value = 1
    await _wait_high(dut, dut.o_axi_awready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_awvalid.value = 0


async def _w(dut: Any, data: int, strobes: int) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_axi_wdata.value = data
    dut.i_axi_wstrb.value = strobes
    dut.i_axi_wvalid.value = 1
    await _wait_high(dut, dut.o_axi_wready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_wvalid.value = 0


async def _b(
    dut: Any,
    pending_ids: set[int],
    *,
    exact_timing: bool = False,
    stall_cycles: int = 0,
) -> int:
    await _wait_high(dut, dut.o_axi_bvalid, response=True, exact_timing=exact_timing)
    bid = int(dut.o_axi_bid.value)
    assert bid in pending_ids, (
        f"Unexpected BID {bid}, pending IDs {sorted(pending_ids)}"
    )

    def check_offer() -> None:
        assert int(dut.o_axi_bvalid.value), "BVALID dropped before handshake"
        assert int(dut.o_axi_bid.value) == bid, "BID changed before handshake"
        assert int(dut.o_axi_bresp.value) == 0, f"BID {bid} did not return OKAY"

    check_offer()
    for _ in range(stall_cycles):
        await RisingEdge(dut.i_clk)
        check_offer()
    await FallingEdge(dut.i_clk)
    dut.i_axi_bready.value = 1
    await RisingEdge(dut.i_clk)
    check_offer()
    pending_ids.remove(bid)
    await FallingEdge(dut.i_clk)
    dut.i_axi_bready.value = 0
    return bid


async def _write(dut: Any, address: int, data: int, strobes: int) -> None:
    await _aw(dut, 0, address)
    await _w(dut, data, strobes)
    await _b(dut, {0}, exact_timing=True)


async def _start(dut: Any) -> None:
    for name in (
        "i_rst",
        "i_axi_awvalid",
        "i_axi_awid",
        "i_axi_awaddr",
        "i_axi_awlen",
        "i_axi_wvalid",
        "i_axi_wdata",
        "i_axi_wstrb",
        "i_axi_wuser",
        "i_axi_bready",
        "i_axi_arvalid",
        "i_axi_arid",
        "i_axi_araddr",
        "i_axi_arlen",
        "i_axi_rready",
    ):
        getattr(dut, name).value = 0
    dut.i_rst.value = 1
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut)


@cocotb.test()
async def image_and_writes_follow_reset_contract(dut: Any) -> None:
    """Retain the boot image and modified low/high lines except in TestRIG."""
    mode = os.environ["FROST_AXI_MEMORY_TEST_MODE"]
    await _start(dut)
    initial = 0 if mode == "dii" else IMAGE
    await _check_read(dut, 0, initial)
    # A second known image line keeps this independent of simulator power-up.
    untouched = 0 if mode == "dii" else int.from_bytes(b"\x39" * LINE_BYTES, "little")
    await _check_read(dut, LINE_BYTES, untouched)

    # Overwrite part of the boot image. A reset must retain the modified
    # bytes, not clear the memory or reload the original image.
    await _write(dut, 0, 0xBBAA << 8, 0b110)
    updated = (initial & ~(0xFFFF << 8)) | (0xBBAA << 8)
    expected = {0: updated, LINE_BYTES: int.from_bytes(b"\x57" * LINE_BYTES, "little")}
    await _write(dut, LINE_BYTES, expected[LINE_BYTES], FULL_STRB)
    # MEM_BYTES-1 would discard bit 22 and alias 4 MiB to the boot line.
    # Queue distinct IDs before either W, then reuse them after their Bs with
    # both W beats ahead of AW. Match B responses by ID in either order.
    rng = random.Random(os.environ.get("FROST_DDR_MODEL_SEED", "").strip() or 0)
    addresses = [0x400000, MEM_BYTES - LINE_BYTES]
    for data_first, b_stall in ((False, 0), (True, 3)):
        rng.shuffle(addresses)
        for addr in addresses:
            expected[addr] = rng.getrandbits(8 * LINE_BYTES)
        for send_data in (data_first, not data_first):
            for wid, addr in enumerate(addresses, start=1):
                if send_data:
                    await _w(dut, expected[addr], FULL_STRB)
                else:
                    await _aw(dut, wid, addr)
            if send_data == data_first:
                # An unrelated ID can read while one write channel is queued.
                await _check_read(dut, 0, updated)
                assert not int(dut.o_axi_bvalid.value), "B before both write halves"
        pending_ids = {1, 2}
        while pending_ids:
            await _b(dut, pending_ids, stall_cycles=b_stall)
        for address, data in expected.items():
            await _check_read(dut, address, data)
        assert not int(dut.o_axi_bvalid.value), "Unexpected B after both writes retired"

    if mode == "dense":
        # More than the diagnostic limit, including a high address with the
        # same low bits as the boot line. Empty writes have no byte effects.
        for address in [MEM_BYTES + i * LINE_BYTES for i in range(8)] + [1 << 35]:
            await _check_read(dut, address, 0)
        await _write(dut, 1 << 35, FULL_STRB, 0)
    else:
        # Same low bits as the image, but beyond 32-bit AXI addressing.
        high = 1 << 35
        await _check_read(dut, high, 0)
        expected[high] = int.from_bytes(b"\xa3" * LINE_BYTES, "little")
        await _write(dut, high, expected[high], FULL_STRB)
    for address, data in expected.items():
        await _check_read(dut, address, data)

    await _reset(dut)
    for address, data in expected.items():
        await _check_read(dut, address, 0 if mode == "dii" else data)


if RVY:

    @cocotb.test()
    async def tags_follow_the_strobes_and_clear_on_reset(dut: Any) -> None:
        """Store one tag for each 16 bytes under the strobes, line-relative.

        The reference keeps a tag for each granule: a write gives every
        granule it writes a byte of the WUSER bit of that granule's place in
        its line and leaves the others. Whole-line, single-granule,
        single-byte and empty writes are checked, at the line addresses that
        the model takes. A reset clears every tag in all storage modes.
        """
        mode = os.environ["FROST_AXI_MEMORY_TEST_MODE"]
        for name in (
            "i_axi_awvalid",
            "i_axi_awid",
            "i_axi_awaddr",
            "i_axi_awlen",
            "i_axi_wvalid",
            "i_axi_wdata",
            "i_axi_wstrb",
            "i_axi_wuser",
            "i_axi_bready",
            "i_axi_arvalid",
            "i_axi_arid",
            "i_axi_araddr",
            "i_axi_arlen",
            "i_axi_rready",
        ):
            getattr(dut, name).value = 0
        start_clock_low(dut, 10)
        await _reset(dut)
        granules = LINE_BYTES // 16
        tags: dict[int, int] = {}

        async def read_tags(address: int) -> int:
            await FallingEdge(dut.i_clk)
            dut.i_axi_araddr.value = address
            dut.i_axi_arvalid.value = 1
            await _wait_high(dut, dut.o_axi_arready)
            await FallingEdge(dut.i_clk)
            dut.i_axi_arvalid.value = 0
            await _wait_high(dut, dut.o_axi_rvalid, response=True)
            value = int(dut.o_axi_ruser.value)
            await FallingEdge(dut.i_clk)
            dut.i_axi_rready.value = 1
            await RisingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
            dut.i_axi_rready.value = 0
            return value

        def expected(address: int) -> int:
            line = address - address % LINE_BYTES
            return sum(
                tags.get(line + 16 * granule, 0) << granule
                for granule in range(granules)
            )

        async def write(address: int, strobes: int, user: int) -> None:
            dut.i_axi_wuser.value = user
            await _write(dut, address, (address * 0x0101_0101) & FULL_STRB, strobes)
            dut.i_axi_wuser.value = 0
            for byte in range(LINE_BYTES):
                if strobes & (1 << byte):
                    granule = (address + byte) // 16 * 16
                    tags[granule] = (user >> ((granule % LINE_BYTES) // 16)) & 1

        async def check(*addresses: int) -> None:
            for address in addresses:
                assert await read_tags(address) == expected(address), hex(address)

        base = 4 * LINE_BYTES
        lines = [base + LINE_BYTES * index for index in range(4)]
        # Nothing written: no tag, although the dense array holds an image.
        await check(0, *lines)
        # Whole lines with every tag pattern.
        for index, line in enumerate(lines):
            await write(line, FULL_STRB, index)
        await check(*lines)
        assert expected(lines[3]) == 3
        # One byte of data in the upper granule clears that granule only.
        await write(lines[3], 1 << 21, 0)
        assert expected(lines[3]) == 1
        # No strobe changes nothing, whatever WUSER holds.
        await write(lines[3], 0, 2)
        # The lower granule alone, tag set; the upper granule keeps its own.
        await write(lines[1], 0xFFFF, 3)
        assert expected(lines[1]) == 1
        await write(lines[2], 0xFFFF, 0)
        assert expected(lines[2]) == 2
        await check(*lines)
        # The upper granule alone, set and then cleared by a write across both.
        await write(lines[0], 0xFFFF << 16, 2)
        assert expected(lines[0]) == 2
        await check(lines[0], lines[1])
        await write(lines[0], 0xFFFF << 8, 0)
        assert expected(lines[0]) == 0
        await check(*lines)
        await write(lines[1], FULL_STRB, 3)
        if mode != "dense":
            high = (1 << 35) + base
            await check(high)
            await write(high, FULL_STRB, 1)
            await check(high, lines[0])
        await check(*lines)
        assert expected(lines[1]) == 3
        # Every reset of the model clears every tag.
        await _reset(dut)
        tags.clear()
        await check(0, *lines)
        if mode != "dense":
            await check((1 << 35) + base)
