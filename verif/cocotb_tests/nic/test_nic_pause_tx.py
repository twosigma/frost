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


"""Data-frame admission at the MAC pause controller."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly


@cocotb.test()
@cocotb.parametrize(generate=[False, True])
async def test_first_beat_under_pause_traffic(dut: Any, generate: bool) -> None:
    """Hold data under received PAUSE per 802.3x, and admit TX data after one generated control."""
    dut.i_rst.value = 1
    dut.i_tx_busy.value = dut.i_tx_no_prefetch.value = 0
    dut.i_tick.value = dut.i_t_ready.value = 1
    dut.i_mac.value = 0x1122_3344_5566
    dut.i_tx_en.value = int(generate)
    dut.i_rx_en.value = int(not generate)
    dut.i_interval_cfg.value = 0x1234
    dut.i_pause_interval.value = 16
    dut.i_f_word.value = (7 << 64) | 0xCAFE
    dut.i_f_valid.value = dut.i_pause_ev.value = dut.i_want_pause.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    # Hold synchronous reset across two falling edges so a rising clock edge is
    # guaranteed even if randomized startup initializes i_clk high.
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_pause_ev.value = int(not generate)
    await FallingEdge(dut.i_clk)
    dut.i_f_valid.value = 1
    if not generate:
        for cycle in range(2048):
            dut.i_pause_ev.value = int(cycle % 96 == 95)
            await ReadOnly()
            assert dut.o_paused.value and not dut.o_f_ready.value
            await FallingEdge(dut.i_clk)
        dut.i_pause_interval.value = 0
        dut.i_pause_ev.value = 1
        await FallingEdge(dut.i_clk)
        assert dut.o_f_ready.value
        # A new pause cannot split a data frame already admitted.
        dut.i_pause_ev.value = 1
        dut.i_pause_interval.value = 16
        await FallingEdge(dut.i_clk)
        assert dut.o_t_valid.value and int(dut.o_t_word.value) == (7 << 64) | 0xCAFE
        assert dut.o_f_ready.value
        dut.i_f_word.value = (15 << 64) | 0xBEEF
        await FallingEdge(dut.i_clk)
        assert dut.o_t_valid.value and int(dut.o_t_word.value) == (15 << 64) | 0xBEEF
        dut._log.info("RX pause held for 2048 clocks per 802.3x and released intact")
        return

    frames = 0
    admitted: list[int] = []
    stalled = None
    in_frame = False
    for cycle in range(64):
        dut.i_want_pause.value = int(cycle % 10 < 5)
        dut.i_t_ready.value = int(cycle % 5 != 2)
        await ReadOnly()
        assert not dut.o_paused.value
        if stalled is not None:
            assert dut.o_t_valid.value and int(dut.o_t_word.value) == stalled
            stalled = None
        if not dut.i_t_ready.value and dut.o_t_valid.value:
            stalled = int(dut.o_t_word.value)
        if dut.o_tx_pause_ev.value:
            assert dut.o_t_valid.value
            assert int(dut.o_t_word.value) == (9 << 64) | (0 if frames % 2 else 0x3412)
            frames += 1
        ready_now = bool(dut.o_f_ready.value)
        if ready_now:
            admitted.append(cycle)
            assert len(admitted) <= 2 or (cycle - admitted[-2]) <= 12
        await FallingEdge(dut.i_clk)
        if ready_now:
            if not in_frame:
                in_frame = True
                dut.i_f_word.value = (15 << 64) | 0xBEEF
            else:
                in_frame = False
                dut.i_f_word.value = (7 << 64) | 0xCAFE
        if len(admitted) >= 6 and not in_frame and frames >= 2:
            break
    else:
        raise AssertionError(
            f"Data or control starved: admitted={admitted}, frames={frames}"
        )
    assert admitted[0] < 12 and frames >= 2
    dut._log.info(
        "TX data beat 0 admitted after %d clocks; %d beats and %d control frames in %d clocks",
        admitted[0],
        len(admitted),
        frames,
        admitted[-1],
    )
