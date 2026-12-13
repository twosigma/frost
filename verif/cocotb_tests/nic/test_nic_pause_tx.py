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


class FirstBeatStarvedError(AssertionError):
    """Received PAUSE renewals or generated controls take priority at frame start."""


@cocotb.test(expect_error=FirstBeatStarvedError)
@cocotb.parametrize(generate=[False, True])
async def test_first_beat_under_pause_traffic(dut: Any, generate: bool) -> None:
    """Hold data at the FIFO head through received or generated control frames."""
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
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_pause_ev.value = int(not generate)
    await FallingEdge(dut.i_clk)
    dut.i_f_valid.value = 1
    frames = 0
    clocks = 2050 if generate else 2048
    stalled = None
    for cycle in range(clocks):
        # One decision, three beats and one stall per control frame.
        # Alternate the requested level at each frame boundary.
        dut.i_want_pause.value = int(generate and cycle % 10 < 5)
        dut.i_t_ready.value = int(not generate or cycle % 5 != 2)
        dut.i_pause_ev.value = int(not generate and cycle % 96 == 95)
        await ReadOnly()
        assert bool(dut.o_paused.value) != generate
        assert not dut.o_f_ready.value
        if stalled is not None:
            assert dut.o_t_valid.value and int(dut.o_t_word.value) == stalled
            stalled = None
        if not dut.i_t_ready.value:
            assert dut.o_t_valid.value
            stalled = int(dut.o_t_word.value)
        if dut.o_tx_pause_ev.value:
            assert generate and dut.o_t_valid.value
            assert int(dut.o_t_word.value) == (9 << 64) | (0 if frames % 2 else 0x3412)
            frames += 1
        await FallingEdge(dut.i_clk)
    if generate:
        assert frames == 409 and dut.o_tx_pause_ev.value
        assert dut.o_t_valid.value and int(dut.o_t_word.value) == 9 << 64
    else:
        dut.i_pause_interval.value = 0
        dut.i_pause_ev.value = 1
        await FallingEdge(dut.i_clk)
    assert dut.o_f_ready.value
    # A new pause cannot split a data frame already admitted.
    dut.i_pause_ev.value = int(not generate)
    dut.i_pause_interval.value = 16
    await FallingEdge(dut.i_clk)
    dut.i_want_pause.value = int(generate)
    assert dut.o_t_valid.value and int(dut.o_t_word.value) == (7 << 64) | 0xCAFE
    assert dut.o_f_ready.value
    dut.i_f_word.value = (15 << 64) | 0xBEEF
    await FallingEdge(dut.i_clk)
    assert dut.o_t_valid.value and int(dut.o_t_word.value) == (15 << 64) | 0xBEEF
    raise FirstBeatStarvedError(
        f"generate={generate}, first beat waited {clocks + int(not generate)} clocks"
    )
