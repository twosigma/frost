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


"""Data admission, received pause timing and generated PAUSE frames."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.boundary import Bins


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


async def _start(dut: Any) -> int:
    dut.i_rst.value = 1
    dut.i_tx_busy.value = dut.i_tx_no_prefetch.value = 0
    dut.i_rx_en.value = dut.i_tx_en.value = 1
    dut.i_f_valid.value = dut.i_f_word.value = 0
    dut.i_pause_ev.value = dut.i_pause_interval.value = 0
    dut.i_want_pause.value = dut.i_mac.value = dut.i_interval_cfg.value = 0
    dut.i_tick.value = dut.i_t_ready.value = 1
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    return int(os.environ.get("FROST_PAUSE_TICKS", "8"))


@cocotb.test()
async def received_ticks(dut: Any) -> None:
    """Count only enabled ticks after the in-flight transmission finishes."""
    quantum = await _start(dut)
    remaining = 0
    waiting = False
    # Cover expiry, replacement, a zero interval and disabling reception.
    events = {
        0: 2,
        4 * quantum: 3,
        5 * quantum: 1,
        8 * quantum: 2,
        9 * quantum: 0,
        10 * quantum: 2,
    }
    expiries = []
    for cycle in range(12 * quantum):
        tick = cycle % 5 != 2
        busy = cycle < 5 or quantum <= cycle < 2 * quantum
        enabled = cycle != 11 * quantum
        dut.i_tick.value = tick
        dut.i_tx_busy.value = busy
        dut.i_rx_en.value = enabled
        dut.i_pause_ev.value = cycle in events
        dut.i_pause_interval.value = events.get(cycle, 0xDEAD)
        if not enabled or cycle in events:
            remaining = events.get(cycle, 0) * quantum
            waiting = remaining > 0
        elif remaining and tick and not (waiting and busy):
            waiting = False
            remaining -= 1
            if not remaining:
                expiries.append(cycle)
        await FallingEdge(dut.i_clk)
        assert bool(dut.o_paused.value) == (remaining > 0), (cycle, remaining)
        assert bool(dut.o_f_ready.value) == (remaining == 0), cycle
    assert len(expiries) == 2


def _pause_frame(station: bytes, interval: int) -> list[int]:
    packet = (
        bytes.fromhex("01 80 c2 00 00 01")
        + station
        + bytes.fromhex("88 08 00 01")
        + interval.to_bytes(2, "big")
    )
    return [
        (code << 64) | int.from_bytes(packet[start : start + 8], "little")
        for start, code in ((0, 7), (8, 7), (16, 9))
    ]


@cocotb.test()
async def generated_ticks(dut: Any) -> None:
    """Cross the refresh deadline with the request's last beat still stalled."""
    quantum = await _start(dut)
    bins = Bins("pause_tx", ["request", "stalled refresh", "refresh", "release"])
    a, b, c = (bins.rng.randbytes(6) for _ in range(3))
    first = _pause_frame(a, 3)
    second = _pause_frame(b, 0x102)
    third = _pause_frame(c, 0x102)
    release = _pause_frame(a, 0)
    cycle = ticks = events = 0
    received: list[int] = []

    def configure(station: bytes, interval: int) -> None:
        dut.i_mac.value = int.from_bytes(station, "little")
        dut.i_interval_cfg.value = interval

    async def step(
        word: int | None = None, *, ready: bool = True, event: str | None = None
    ) -> None:
        nonlocal ticks, cycle, events
        tick = cycle % 4 != 1
        dut.i_tick.value = tick
        dut.i_t_ready.value = ready
        await ReadOnly()
        assert bool(dut.o_tx_pause_ev.value) == (event is not None), cycle
        if event is not None:
            bins.accept(event)
        assert bool(dut.o_t_valid.value) == (word is not None), cycle
        if word is not None:
            assert dut.o_t_pause.value
            actual = int(dut.o_t_word.value)
            assert actual == word, (cycle, hex(actual), hex(word))
            if ready:
                received.append(actual)
        events += int(dut.o_tx_pause_ev.value)
        ticks += tick
        cycle += 1
        await FallingEdge(dut.i_clk)

    def check(name: str, frame: list[int]) -> None:
        assert len(received) == 3
        bins.check(name, received[-1], frame[-1])
        assert received == frame
        received.clear()

    dut.i_want_pause.value = 1
    configure(a, 3)
    await step()
    configure(c, 7)  # The request already owns its station and interval.
    await step()
    await step(first[0])
    await step(first[1])

    # Refresh time starts at staging, even if the MAC cannot take the
    # tail. Make the expected station visible for exactly the due cycle.
    start = ticks
    await step(first[2], ready=False, event="request")
    for _ in range(3 * quantum):
        if ticks - start == 3 * quantum // 2:
            break
        await step(first[2], ready=False)
    assert ticks - start == 3 * quantum // 2
    configure(b, 0x102)
    await step(first[2], ready=False)
    configure(c, 0)  # Zero keeps the last configured interval.
    for _ in range(3 * quantum):
        await step(first[2], ready=False)
    await step(first[2])
    check("request", first)
    await step(second[0])
    await step(second[1])
    start = ticks
    await step(second[2], event="stalled refresh")
    check("stalled refresh", second)

    # With a free sink the next header appears two edges after expiry.
    deadline = start + 0x102 * quantum // 2
    for _ in range(0x102 * quantum):
        if ticks == deadline:
            break
        await step()
    assert ticks == deadline
    await step()
    await step()
    await step(third[0])
    await step(third[1])
    dut.i_want_pause.value = 0
    configure(a, 9)
    await step(third[2], event="refresh")
    check("refresh", third)
    await step()
    configure(c, 11)
    await step(release[0], ready=False)
    await step(release[0])
    await step(release[1])
    await step(release[2], event="release")
    check("release", release)
    for _ in range(2 * quantum):
        await step()
    assert events == 4
    bins.report()
