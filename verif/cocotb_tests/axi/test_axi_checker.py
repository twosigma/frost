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

"""Check legal AXI4 traces, including stalls, leading data and interleaved responses."""

import cocotb
from typing import Any
from cocotb.handle import Immediate
from cocotb.triggers import Timer


async def clock_edge(dut: Any) -> None:
    """Present one rising edge after a low half-cycle."""
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_clk.value = 1
    await Timer(1, unit="ns")


@cocotb.test()
async def test_reset_history_and_stalls(dut: Any) -> None:
    """Arbitrary wait history is ignored until reset; legal stalls then pass."""
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = Immediate(0)
    await Timer(1, unit="ns")
    for channel in ("aw", "w", "b", "ar", "r"):
        getattr(dut, f"{channel}_wait_q").value = 1
    await clock_edge(dut)
    assert int(dut.reset_seen_q.value) == 0
    await reset(dut)
    assert int(dut.reset_seen_q.value) == 1

    for channel in ("aw", "w", "b", "ar", "r"):
        await reset(dut)
        if channel in ("w", "b"):
            await cycle(dut, awvalid=1, awready=1)
        if channel == "b":
            await cycle(dut, wvalid=1, wready=1, wlast=1)
        if channel == "r":
            await cycle(dut, arvalid=1, arready=1)
        payload = {f"{channel}valid": 1}
        if channel in ("w", "r"):
            payload[f"{channel}last"] = 1
        if channel in ("aw", "ar"):
            payload.update(
                {f"{channel}cache": 11, f"{channel}prot": 2, f"{channel}qos": 8}
            )
        for _ in range(3):
            await cycle(dut, **payload)
        payload[f"{channel}ready"] = 1
        await cycle(dut, **payload)
        await cycle(dut)
    # A live offer is discarded on the first synchronous reset edge.
    await cycle(dut, awvalid=1, awlen=3)
    await cycle(dut, awvalid=1, awlen=3, rst=1)
    await reset(dut)


async def cycle(dut: Any, **values: int) -> None:
    """Sample one cycle. All unspecified inputs are low."""
    for signal in dut:
        name = signal._name
        if name.startswith("i_") and name != "i_clk":
            signal.value = values.pop(name[2:], 0)
    assert not values, values
    await clock_edge(dut)


async def reset(dut: Any) -> None:
    """Sample reset and one quiet release edge."""
    await cycle(dut, rst=1)
    await cycle(dut)


@cocotb.test()
async def leading_data_and_lanes(dut: Any) -> None:
    """Pair multiple leading bursts, a stalled AW and later narrow bursts."""
    await reset(dut)
    for strobe, last in [(8, 0), (0x50, 1), (0, 1)]:
        await cycle(dut, wvalid=1, wready=1, wstrb=strobe, wlast=last)
    first = dict(awvalid=1, awid=1, awaddr=3, awlen=1, awsize=2, awburst=1)
    await cycle(dut, **first)
    await cycle(dut, **first, awready=1)
    await cycle(dut, awvalid=1, awready=1, awid=2)
    # B may reorder across IDs. A stalled offer consumes no credit.
    await cycle(dut, bvalid=1, bid=2)
    await cycle(dut, bvalid=1, bready=1, bid=2)
    await cycle(dut, bvalid=1, bready=1, bid=1)
    for kind, addr, size, masks in (
        (0, 3, 2, [8, 0, 8]),
        (2, 24, 3, [0xFF000000, 1, 0xFF00, 0xA50000]),
        (1, 4095, 2, [1 << 31]),
        (1, 0, 4, [0xFFFF, 0xFFFF0000] * 128),
    ):
        await cycle(
            dut,
            awvalid=1,
            awready=1,
            awlen=len(masks) - 1,
            awsize=size,
            awaddr=addr,
            awburst=kind,
        )
        for beat, mask in enumerate(masks):
            await cycle(
                dut, wvalid=1, wready=1, wstrb=mask, wlast=int(beat + 1 == len(masks))
            )
        await cycle(dut, bvalid=1, bready=1)


@cocotb.test()
async def queue_turnover_and_interleave(dut: Any) -> None:
    """Exceed sixteen outstanding writes and preserve order within each RID."""
    await reset(dut)
    for _ in range(17):
        await cycle(dut, awvalid=1, awready=1)
    await cycle(dut, awvalid=1, awready=1, awlen=1, wvalid=1, wready=1, wlast=1)
    for _ in range(16):
        await cycle(dut, wvalid=1, wready=1, wlast=1)
    await cycle(dut, wvalid=1, wready=1)
    await cycle(dut, wvalid=1, wready=1, wlast=1)
    for _ in range(18):
        await cycle(dut, bvalid=1, bready=1)
    for rid, length in [(1, 1), (9, 0), (1, 0)]:
        await cycle(dut, arvalid=1, arready=1, arid=rid, arlen=length)
    await cycle(dut, rvalid=1, rid=1, rresp=2)
    await cycle(dut, rvalid=1, rid=1, rresp=2, rready=1)
    await cycle(dut, rvalid=1, rid=9, rlast=1, rready=1)
    await cycle(dut, rvalid=1, rid=1, rlast=1, rready=1, arvalid=1, arready=1, arid=1)
    for _ in range(2):
        await cycle(dut, rvalid=1, rid=1, rlast=1, rready=1)
    await cycle(dut, arvalid=1, arready=1, arlock=1, arsize=3)
    await cycle(dut, rvalid=1, rlast=1, rready=1)
    await cycle(
        dut,
        awvalid=1,
        awready=1,
        awlock=1,
        awsize=3,
        awqos=3,
        wvalid=1,
        wready=1,
        wlast=1,
    )
    await cycle(dut, bvalid=1, bready=1)
