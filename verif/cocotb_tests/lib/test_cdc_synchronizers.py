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

"""Digital latency checks with input transitions separated from sampling edges."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from cocotb_tests.boundary import Bins

DEPTHS = range(2, 6)
RESET_VALUE = 0b1010


@cocotb.test(timeout_time=10, timeout_unit="us")
async def sampled_levels(dut: Any) -> None:
    """Compare the outputs with the history sampled at destination edges."""
    cycles = 160
    bins = Bins("cdc_sync", [(s, i) for s in DEPTHS for i in range(cycles)])
    dut.i_arst.value = 0
    dut.i_rst.value = 1
    dut.i_async.value = 0
    Clock(dut.i_clk, 20, unit="ns").start(start_high=False)
    history: list[int] = []
    seen: dict[int, set[int]] = {s: set() for s in DEPTHS}
    for i in range(cycles):
        await RisingEdge(dut.i_clk)
        if dut.i_rst.value:
            history = [RESET_VALUE] * max(DEPTHS)
        else:
            history.append(int(dut.i_async.value))
        await Timer(1, unit="ns")
        observed = int(dut.o_sync.value)
        for s in DEPTHS:
            bins.accept((s, i))
            value = (observed >> (4 * (s - 2))) & 15
            bins.check((s, i), value, history[-s])
            seen[s].add(value)

        # Change one bit at a time. Visit all 16 states first, then vary the
        # lane and phase on either side of the falling edge.
        phase = bins.rng.randint(2, 16)
        await Timer(phase - 1, unit="ns")
        if i < 16:
            dut.i_async.value = i ^ (i >> 1)
        else:
            dut.i_async.value = int(dut.i_async.value) ^ (1 << bins.rng.randrange(4))
        dut.i_rst.value = int(i in (32, 69, 70, 71, 123))
        if i == 50:
            # A synchronous request that fits between edges must be ignored.
            dut.i_rst.value = 1
            await Timer(1, unit="ns")
            assert int(dut.o_sync.value) == observed
            dut.i_rst.value = 0
        await Timer(1, unit="ns")
        assert int(dut.o_sync.value) == observed, ("between edges", i)
    assert all(values == set(range(16)) for values in seen.values())
    bins.report()


def _resets_after(edges: int) -> int:
    """Low nibble is reset, upper three bits are the one-edge-early taps."""
    resets = sum(1 << (s - 2) for s in DEPTHS if edges < s)
    taps = sum(1 << (s - 3) for s in DEPTHS if s >= 3 and edges < s - 1)
    return resets | (taps << 4)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def stopped_clock_release(dut: Any) -> None:
    """Stop while released and restart at different offsets after deassertion."""
    offsets = (2, 7, 23)
    release = range(1, max(DEPTHS) + 2)
    bins = Bins(
        "cdc_reset_sync",
        [(delay, s, edge) for delay in offsets for s in DEPTHS for edge in release],
    )
    dut.i_clk.value = 0
    dut.i_arst.value = 0
    dut.i_rst.value = 0
    dut.i_async.value = 0

    def outputs() -> int:
        return int(dut.o_rst.value) | (int(dut.o_rst_next.value) << 4)

    async def tick(edges: int, key: tuple[int, int, int] | None = None) -> None:
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        if key is None:
            assert outputs() == _resets_after(edges), (edges, outputs())
        else:
            bins.accept(key)
            bins.check(key, outputs(), _resets_after(edges))
        dut.i_clk.value = 0
        await Timer(1, unit="ns")
        assert outputs() == _resets_after(edges)

    for delay in offsets:
        for s in DEPTHS:
            await Timer(20, unit="ns")
            dut.i_arst.value = 1
            await Timer(1, unit="ns")
            assert outputs() == _resets_after(0)
            if delay == offsets[-1]:
                await tick(0)  # Restart under an asserted request too.
            dut.i_arst.value = 0
            await Timer(delay, unit="ns")
            assert outputs() == _resets_after(0)
            for edges in range(1, s):
                await tick(edges)

            # Interrupt this depth one edge before release. No rising edge
            # sees the pulse, but it must restart every chain and early tap.
            dut.i_arst.value = 1
            await Timer(500, unit="ps")
            assert outputs() == _resets_after(0)
            dut.i_arst.value = 0
            await Timer(500, unit="ps")
            assert outputs() == _resets_after(0)
            for edges in release:
                await tick(edges, (delay, s, edges))
    bins.report()
