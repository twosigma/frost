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

"""Check DDR image loading and reset behavior through the model's AXI port.

Dense and wide sparse storage load the image and preserve writes
across reset. TestRIG starts empty, ignores the image, and clears on reset.
"""

import json
import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge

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


async def _wait_high(dut: Any, signal: Any, *, response: bool = False) -> None:
    # The checked upper limit on an isolated transfer includes the legacy
    # selection edge. Exact service timing is checked by test_axi_ddr_timing.
    profile = json.loads(os.environ["FROST_DDR_PROFILE"])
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
            if response and not (
                timing["DDR_MODEL_LATENCY_JITTER"] or timing["DDR_MODEL_REORDER"]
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


async def _read(dut: Any, address: int, expected: int) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_axi_araddr.value = address
    dut.i_axi_arvalid.value = 1
    await _wait_high(dut, dut.o_axi_arready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_arvalid.value = 0
    await _wait_high(dut, dut.o_axi_rvalid, response=True)
    assert int(dut.o_axi_rid.value) == 0
    assert int(dut.o_axi_rresp.value) == 0
    assert int(dut.o_axi_rlast.value) == 1
    assert int(dut.o_axi_rdata.value) == expected, f"bad R offer at {address:#x}"
    await FallingEdge(dut.i_clk)
    dut.i_axi_rready.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.o_axi_rvalid.value) == 1
    assert int(dut.o_axi_rid.value) == 0
    assert int(dut.o_axi_rresp.value) == 0
    assert int(dut.o_axi_rlast.value) == 1
    assert int(dut.o_axi_rdata.value) == expected, f"bad R transfer at {address:#x}"
    await FallingEdge(dut.i_clk)
    dut.i_axi_rready.value = 0


async def _write(dut: Any, address: int, data: int, strobes: int) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_axi_awaddr.value = address
    dut.i_axi_awvalid.value = 1
    await _wait_high(dut, dut.o_axi_awready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_awvalid.value = 0
    dut.i_axi_wdata.value = data
    dut.i_axi_wstrb.value = strobes
    dut.i_axi_wvalid.value = 1
    await _wait_high(dut, dut.o_axi_wready)
    await FallingEdge(dut.i_clk)
    dut.i_axi_wvalid.value = 0
    await _wait_high(dut, dut.o_axi_bvalid, response=True)
    assert int(dut.o_axi_bid.value) == 0
    assert int(dut.o_axi_bresp.value) == 0
    await FallingEdge(dut.i_clk)
    dut.i_axi_bready.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.o_axi_bvalid.value) == 1
    assert int(dut.o_axi_bid.value) == 0
    assert int(dut.o_axi_bresp.value) == 0
    await FallingEdge(dut.i_clk)
    dut.i_axi_bready.value = 0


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
    await _read(dut, 0, initial)
    # The second fixture line is explicit even with randomized startup.
    untouched = 0 if mode == "dii" else int.from_bytes(b"\x39" * LINE_BYTES, "little")
    await _read(dut, LINE_BYTES, untouched)

    # Overwrite part of the boot image. A reset must retain the modified
    # bytes, not clear the memory or reload the original image.
    await _write(dut, 0, 0xBBAA << 8, 0b110)
    updated = (initial & ~(0xFFFF << 8)) | (0xBBAA << 8)
    expected = {0: updated, LINE_BYTES: int.from_bytes(b"\x57" * LINE_BYTES, "little")}
    await _write(dut, LINE_BYTES, expected[LINE_BYTES], FULL_STRB)
    if mode != "dense":
        # Same low bits as the image, but beyond 32-bit AXI addressing.
        high = 1 << 35
        await _read(dut, high, 0)
        expected[high] = int.from_bytes(b"\xa3" * LINE_BYTES, "little")
        await _write(dut, high, expected[high], FULL_STRB)
    for address, data in expected.items():
        await _read(dut, address, data)

    await _reset(dut)
    for address, data in expected.items():
        await _read(dut, address, 0 if mode == "dii" else data)
