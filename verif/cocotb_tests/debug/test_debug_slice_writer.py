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


"""Score queued writes, mirror progress and completion across the programming port."""

from itertools import product
from random import Random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer


async def _release(dut: Any) -> None:
    """End both resets and check that the core side restarts two clocks later."""
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = dut.i_rst_div4.value = 0
    for ready in (False, True):
        await FallingEdge(dut.i_clk)
        assert bool(dut.o_req_ready.value) == bool(dut.o_all_done.value) == ready


async def start_mirror(dut: Any, word: int) -> None:
    """Queue one mirror and stop after the free edge that addresses its row."""
    clk = dut.i_clk_div4
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_port_busy.value = 0
    dut.i_loader_word_addr.value = 0
    dut.i_loader_we.value = dut.i_loader_data.value = 0
    dut.i_req_mirror.value = 1
    dut.i_req_word_addr.value = word
    dut.i_req_data.value = 0
    dut.i_dmem_rd_data.value = 0xCAFE_BABE_1122_3344
    Clock(dut.i_clk, 2, unit="ns").start()
    Clock(clk, 8, unit="ns").start()
    await ClockCycles(clk, 5)
    await _release(dut)
    dut.i_req_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_req_valid.value = 0
    assert not dut.o_all_done.value
    for _ in range(16):
        await FallingEdge(clk)
        if int(dut.state_q.value) == 1:  # MirrorRead
            assert int(dut.o_port_a_byte_addr.value) == word << 2
            return
    raise AssertionError("Mirror did not reach the programming port")


@cocotb.test()
async def test_mirror_under_alternating_loader(dut: Any) -> None:
    """Keep alternating for 2,048 clocks and retire one upper word in the first gap."""
    await start_mirror(dut, 0x101)
    dut.i_loader_word_addr.value = 0x102
    dut.i_loader_we.value = 0xF
    dut.i_loader_data.value = 0xDEAD_BEEF
    for cycle in range(2048):
        dut.i_port_busy.value = cycle % 2
        if cycle == 2:
            # The programming port has just accessed the loader's row.
            dut.i_dmem_rd_data.value = 0xBAD0_BAD0_DEAD_BEEF
        await ReadOnly()
        assert not dut.o_dmem_we.value
        assert bool(dut.o_imem_we.value) == bool(dut.fifo_pop.value) == (cycle == 2)
        if cycle == 2:
            assert int(dut.o_port_a_byte_addr.value) == 0x404
            assert int(dut.o_port_a_data.value) == 0xCAFE_BABE
        assert int(dut.done_count_q.value) == int(cycle >= 5)
        if cycle < 5:
            assert not dut.o_all_done.value
        if cycle >= 6:
            assert dut.o_all_done.value
        await FallingEdge(dut.i_clk_div4)


@cocotb.test()
async def test_mirror_with_loader_byte_writes(dut: Any) -> None:
    """Keep newer bytes through capture and stalls, ignoring the other word."""
    await start_mirror(dut, 0x100)
    dut.i_port_busy.value = 1
    for word, mask, data in (
        (0x100, 0b0101, 0xFFAA_FFBB),
        (0x101, 0b1111, 0xDEAD_BEEF),
        (0x100, 0b0010, 0xFFFF_CCFF),
        (0x100, 0b0000, 0),
    ):
        dut.i_loader_word_addr.value = word
        dut.i_loader_we.value = mask
        dut.i_loader_data.value = data
        await ReadOnly()
        assert not (dut.o_imem_we.value or dut.o_dmem_we.value or dut.fifo_pop.value)
        assert not dut.o_all_done.value
        await FallingEdge(dut.i_clk_div4)
        # The ASIC memory has no specified read result after a write.
        dut.i_dmem_rd_data.value = 0
    dut.i_port_busy.value = 0
    await ReadOnly()
    assert dut.o_imem_we.value and dut.fifo_pop.value and not dut.o_dmem_we.value
    assert int(dut.o_port_a_byte_addr.value) == 0x400
    assert int(dut.o_port_a_data.value) == 0x11AA_CCBB
    await ClockCycles(dut.i_clk_div4, 5)
    assert dut.o_all_done.value and int(dut.done_count_q.value) == 1


@cocotb.test()
async def test_write_queued_behind_stalled_mirror(dut: Any) -> None:
    """A queued WRITE follows the MIRROR in order and updates both memories."""
    await start_mirror(dut, 0x101)
    dut.i_port_busy.value = 1
    await FallingEdge(dut.i_clk)
    assert dut.o_req_ready.value
    dut.i_req_mirror.value = 0
    dut.i_req_word_addr.value = 0x101
    dut.i_req_data.value = 0x1357_2468
    dut.i_req_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_req_valid.value = 0
    for _ in range(4):
        await FallingEdge(dut.i_clk_div4)
        await ReadOnly()
        assert not (dut.o_imem_we.value or dut.o_dmem_we.value or dut.fifo_pop.value)
        assert not dut.o_all_done.value and not int(dut.done_count_q.value)

    await FallingEdge(dut.i_clk_div4)
    dut.i_port_busy.value = 0
    for write, data in ((False, 0xCAFE_BABE), (True, 0x1357_2468)):
        await ReadOnly()
        assert dut.o_imem_we.value and dut.fifo_pop.value
        assert bool(dut.o_dmem_we.value) == write
        assert int(dut.o_port_a_byte_addr.value) == 0x404
        assert int(dut.o_port_a_data.value) == data
        assert not dut.o_all_done.value
        await FallingEdge(dut.i_clk_div4)

    for _ in range(5):
        await ReadOnly()
        assert not (dut.o_imem_we.value or dut.o_dmem_we.value or dut.fifo_pop.value)
        await FallingEdge(dut.i_clk_div4)
    assert dut.o_all_done.value and int(dut.done_count_q.value) == 2


@cocotb.test()
async def mirror_loader_row_restart(dut: Any) -> None:
    """Interrupt each mirror phase and check which row gets copied."""
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_port_busy.value = 0
    dut.i_req_mirror.value = 1
    dut.i_req_data.value = dut.i_dmem_rd_data.value = 0
    dut.i_loader_word_addr.value = 0x108 >> 2
    dut.i_loader_we.value = dut.i_loader_data.value = 0
    dut.i_req_word_addr.value = 0
    Clock(dut.i_clk, 2, unit="ns").start()
    Clock(dut.i_clk_div4, 8, unit="ns").start()
    await ClockCycles(dut.i_clk_div4, 5)
    await _release(dut)

    rows = (0x01234567_89ABCDEF, 0xBAD0C0DE_DEADBEEF)
    for phase, length, half in product(range(3), (1, 4), range(2)):
        addr = 0x100 + 4 * half
        await FallingEdge(dut.i_clk)
        assert dut.o_all_done.value and dut.o_req_ready.value
        dut.i_req_word_addr.value = addr >> 2
        dut.i_req_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_req_valid.value = 0
        assert not dut.o_all_done.value

        writes = []
        stalled = 0
        for _ in range(20):
            await FallingEdge(dut.i_clk_div4)
            # Only count Idle with the mirror request at the FIFO head.
            at_phase = dut.fifo_out_valid.value and int(dut.state_q.value) == phase
            busy = stalled < length and (stalled > 0 or at_phase)
            dut.i_port_busy.value = int(busy)
            stalled += int(busy)
            await Timer(1, unit="ns")
            port = int(dut.o_port_a_byte_addr.value)
            assert not dut.o_dmem_we.value
            if dut.o_imem_we.value:
                assert not busy
                writes.append((port, int(dut.o_port_a_data.value)))
            # tdp_bram_dc_byte_en registers the muxed address's row on
            # this edge. The loader selects the other row with writes off.
            selected = 0x108 if busy else port
            await RisingEdge(dut.i_clk_div4)
            await Timer(1, unit="ns")
            dut.i_dmem_rd_data.value = rows[(selected >> 3) & 1]
        assert stalled == length and dut.o_all_done.value, (phase, length, half)
        assert writes == [(addr, (rows[0] >> (32 * half)) & 0xFFFFFFFF)], (
            phase,
            length,
            half,
            writes,
        )
        cocotb.log.info(
            "phase=%d busy=%d half=%d wrote=%08x", phase, length, half, writes[0][1]
        )


async def _reset_writer(dut: Any, phase: int, clocks: int = 32) -> None:
    """Reset both sides like soc_top's external reset and cdc_reset_sync.

    i_rst_div4 rises with i_rst and falls on the second div4 edge after it.
    """
    await RisingEdge(dut.i_clk_div4)
    for _ in range(phase + 1):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = dut.i_rst_div4.value = 1
    for _ in range(clocks):
        await FallingEdge(dut.i_clk)
        assert not dut.o_all_done.value and not dut.o_req_ready.value
    dut.i_rst.value = 0
    for _ in range(2):
        await RisingEdge(dut.i_clk_div4)
        assert not dut.o_all_done.value and not dut.o_req_ready.value
    await _release(dut)
    assert not (
        dut.req_count_q.value or dut.done_count_q.value or dut.done_count_core.value
    )


@cocotb.test()
async def reset_slice_drain(dut: Any) -> None:
    """Interrupt a program-buffer write, then publish eight new words."""
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_req_mirror.value = dut.i_port_busy.value = 0
    dut.i_req_data.value = dut.i_dmem_rd_data.value = 0
    dut.i_loader_word_addr.value = 0x108 >> 2
    dut.i_loader_we.value = dut.i_loader_data.value = 0
    base = 0x17C14
    dut.i_req_word_addr.value = base >> 2
    Clock(dut.i_clk, 2, unit="ns").start()
    Clock(dut.i_clk_div4, 8, unit="ns").start()
    stages = ("stage", "fifo", "delay1", "delay2", "gray")
    for stage, phase, clocks in product(stages, range(4), (1, 32)):
        await _reset_writer(dut, 0)
        dut.i_req_word_addr.value = base >> 2
        dut.i_req_data.value = 0x00100293
        dut.i_req_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_req_valid.value = 0
        for _ in range(80):
            assert int(dut.req_count_q.value) == 1 and not dut.o_all_done.value
            if {
                "stage": dut.stage_valid_q.value,
                "fifo": dut.fifo_out_valid.value,
                "delay1": int(dut.write_delay_q.value) == 1,
                "delay2": int(dut.write_delay_q.value) == 2,
                "gray": dut.done_gray_sync1.value and not dut.done_gray_sync2.value,
            }[stage]:
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"never saw {stage} before reset")
        await _reset_writer(dut, phase, clocks)

        expected = [(base + 4 * i, ((40 + i + phase) << 20) | 0x293) for i in range(8)]
        writes = []

        async def capture() -> None:
            while True:
                await RisingEdge(dut.i_clk_div4)
                assert dut.o_imem_we.value == dut.o_dmem_we.value
                if dut.o_imem_we.value:
                    writes.append(
                        (
                            int(dut.o_port_a_byte_addr.value),
                            int(dut.o_port_a_data.value),
                        )
                    )

        monitor = cocotb.start_soon(capture())
        for addr, word in expected:
            assert dut.o_req_ready.value
            dut.i_req_valid.value = 1
            dut.i_req_word_addr.value = addr >> 2
            dut.i_req_data.value = word
            await FallingEdge(dut.i_clk)
            assert not dut.o_all_done.value
        dut.i_req_valid.value = 0
        for _ in range(128):
            if dut.o_all_done.value:
                assert writes == expected, (stage, phase, clocks, writes)
                assert not dut.write_delay_q.value
                assert (
                    int(dut.done_count_core.value) == int(dut.done_count_q.value) == 8
                )
                assert int(dut.req_count_q.value) == 8
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(
                f"new slice did not complete after {stage}, phase {phase}, {clocks} clocks"
            )
        await ClockCycles(dut.i_clk_div4, 3)
        monitor.cancel()
        assert writes == expected and dut.o_all_done.value
        cocotb.log.info(
            "reset=%s phase=%d clocks=%d issued=8 visible=8", stage, phase, clocks
        )


@cocotb.test(timeout_time=200, timeout_unit="us")
async def mixed_write_wrap(dut: Any) -> None:
    """Fill, wrap and drain under randomly spaced programming-port grants.

    Free-running clocks stress digital edge ordering only. Binary dc_fifo
    pointers require related clocks that meet timing in hardware.
    """
    rng = Random(0x51CE)
    words = {i: rng.getrandbits(32) for i in range(0x100, 0x140)}
    requests = [
        (bool(rng.getrandbits(1)), rng.choice(list(words)), rng.getrandbits(32))
        for _ in range(327)
    ]
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_req_mirror.value = dut.i_port_busy.value = 0
    dut.i_req_word_addr.value = dut.i_req_data.value = dut.i_dmem_rd_data.value = 0
    dut.i_loader_word_addr.value = 0
    dut.i_loader_we.value = dut.i_loader_data.value = 0
    Clock(dut.i_clk, 4000, unit="ps").start()
    await Timer(75, unit="ps")  # No coincident edges in either direction.
    Clock(dut.i_clk_div4, 10600, unit="ps").start()
    await ClockCycles(dut.i_clk_div4, 6)
    await _release(dut)

    accepted = written = visible = 0
    kinds = set()

    async def port() -> None:
        nonlocal written, visible
        delayed = 0
        for _ in range(10000):
            await RisingEdge(dut.i_clk_div4)
            busy = bool(dut.i_port_busy.value)
            addr = int(dut.o_port_a_byte_addr.value)
            row = (addr >> 2) & ~1
            # Register the selected RAM row. A busy loader selects a
            # different row and leaves a poison value on the read bus.
            data = (
                0xDEADBEEF_BADC0FFE
                if busy
                else (words.get(row, 0) | words.get(row + 1, 0) << 32)
            )
            visible, delayed = delayed, written
            imem, dmem = bool(dut.o_imem_we.value), bool(dut.o_dmem_we.value)
            if imem or dmem:
                assert not busy and written < accepted
                mirror, word, payload = requests[written]
                assert (imem, dmem, addr) == (True, not mirror, word * 4), written
                assert int(dut.o_port_a_data.value) == (
                    words[word] if mirror else payload
                ), written
                if not mirror:
                    words[word] = payload
                kinds.add((mirror, word % 2))
                written += 1
            await FallingEdge(dut.i_clk_div4)
            dut.i_dmem_rd_data.value = data
            dut.i_port_busy.value = int(rng.random() < 0.44)

    monitor = cocotb.start_soon(port())
    sync1 = stalls = late = 0
    # Drain immediately before and after the 8-bit completion count wraps.
    for limit in (96, 255, 256, len(requests)):
        quiet = 0
        for _ in range(12000):
            dut.i_req_valid.value = int(accepted < limit)
            if accepted < limit:
                mirror, word, payload = requests[accepted]
                dut.i_req_mirror.value = int(mirror)
                dut.i_req_word_addr.value = word
                dut.i_req_data.value = payload
            await RisingEdge(dut.i_clk)
            if dut.i_req_valid.value:
                if dut.o_req_ready.value:
                    accepted += 1
                else:
                    stalls += 1
            # The physical count advances to visibility after two port
            # edges, then takes two sampling edges to return to the core.
            returned, sync1 = sync1, visible
            await ReadOnly()
            assert bool(dut.o_all_done.value) == (returned == accepted), (
                accepted,
                written,
                visible,
                returned,
            )
            if written == limit and returned != limit:
                late += 1
            await FallingEdge(dut.i_clk)
            if returned == limit:
                quiet += 1
                if quiet == 12:
                    break
        else:
            raise AssertionError((limit, accepted, written, visible, returned))
    monitor.cancel()
    assert accepted == written == len(requests)
    assert kinds == set(product((True, False), range(2)))
    assert stalls and late
