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


"""Drive the replay port directly, without the hart's L1D launch hold."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge


async def _wait(dut: Any, signal: Any) -> None:
    """Wait for a fresh handshake while checking that replay is still idle."""
    for _ in range(8):
        await FallingEdge(dut.i_clk)
        assert not dut.o_inval_done.value and not dut.o_replay_set_mask.value
        if signal.value:
            return
    raise AssertionError(f"no response on {signal}")


@cocotb.test()
async def test_pending_observation(dut: Any) -> None:
    """Include a new matching load even before its table entry is valid."""
    for name in (
        "admit_valid admit_slot admit_addr inval_valid inval_slot release_valid "
        "release_slot lq_query_busy observe_valid observe_rob_tag observe_addr "
        "sc_head_addr_valid sc_head_addr sc_head_query_match sc_fire_success "
        "sc_commit commit_valid commit_tag commit_valid_2 commit_tag_2 "
        "flush_all flush_en flush_tag head_tag"
    ).split():
        getattr(dut, "i_" + name).value = 0
    dut.i_lq_query_held.value = 1
    dut.i_sq_committed_empty.value = 1
    dut.i_rst_n.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1

    # Make each tag the pending observation. Alternate the older load's
    # line to exercise all four combinations of resident and pending hits.
    depth = len(dut.o_replay_set_mask)
    for tag in range(depth):
        older = (tag - 1) % depth
        slot = tag % len(dut.o_lq_block_valid)
        line = 0x8000_0000 + 64 * tag
        for new_addr in (line + 24, line + 32):
            old_addr = line + 8 if tag % 2 else line + 40
            dut.i_head_tag.value = older
            dut.i_observe_valid.value = 1
            dut.i_observe_rob_tag.value = older
            dut.i_observe_addr.value = old_addr
            await FallingEdge(dut.i_clk)
            dut.i_observe_valid.value = 0

            dut.i_admit_valid.value = 1
            dut.i_admit_slot.value = slot
            dut.i_admit_addr.value = line
            await _wait(dut, dut.o_admit_ready)
            assert not dut.o_admit_clean.value
            await FallingEdge(dut.i_clk)
            dut.i_admit_valid.value = 0
            assert int(dut.o_lq_block_valid.value) == 1 << slot
            dut.i_inval_valid.value = 1
            dut.i_inval_slot.value = slot
            await _wait(dut, dut.o_lq_inval_valid)
            assert int(dut.o_lq_inval_addr.value) == line

            # The invalidation pulse is the last edge at which an observation
            # can enter the comparison. The hart blocks such arrivals.
            dut.i_observe_valid.value = 1
            dut.i_observe_rob_tag.value = tag
            dut.i_observe_addr.value = new_addr
            await FallingEdge(dut.i_clk)
            dut.i_observe_valid.value = 0
            assert not dut.o_lq_inval_valid.value
            assert not dut.o_inval_done.value and not dut.o_replay_set_mask.value
            await FallingEdge(dut.i_clk)
            assert dut.o_inval_done.value
            expected = sum(
                1 << t
                for t, addr in ((older, old_addr), (tag, new_addr))
                if addr // 32 == line // 32
            )
            actual = int(dut.o_replay_set_mask.value)
            assert actual == expected, (
                tag,
                hex(old_addr),
                hex(new_addr),
                actual,
                expected,
            )

            await FallingEdge(dut.i_clk)
            dut.i_inval_valid.value = 0
            assert not dut.o_inval_done.value and not dut.o_replay_set_mask.value
            dut.i_release_slot.value = slot
            dut.i_release_valid.value = 1
            dut.i_flush_all.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_release_valid.value = 0
            dut.i_flush_all.value = 0
            assert not dut.o_lq_block_valid.value
