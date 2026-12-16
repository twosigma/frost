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


"""Check queued AXI beats when the paired reset arrives with a stopped clock."""

from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.axi.test_axi_cdc import (
    FIELDS,
    SIDES,
    STAGES,
    Channel,
    assert_empty,
    assert_held_gates,
    check_fresh_beats,
    overlap_inputs,
    queue_before_second_pulse,
    queue_old_beats,
    quiet_inputs,
    step_clocks,
)


async def _release_pair(dut: Any, channels: list[Channel]) -> None:
    for _ in range(8):
        assert_empty(channels)
        held = tuple(side for side in SIDES if int(getattr(dut, f"o_{side}_rst").value))
        if not held:
            return
        assert_held_gates(channels, held)
        await step_clocks(dut)
    raise AssertionError("Paired reset did not release after both clocks resumed")


@cocotb.test()
async def axi_cdc_reset_stopped_peer(dut: Any) -> None:
    """Flush a queued beat on every channel when either clock misses the pulse."""
    channels = [Channel(dut, name) for name in FIELDS]
    resets = {"src": dut.o_src_rst, "dst": dut.o_dst_rst}
    dut.i_src_clk.value = 0
    dut.i_dst_clk.value = 0
    dut.i_arst.value = 0
    await Timer(1, unit="ns")
    for stage, stopped, repeat in product(STAGES, SIDES, (False, True)):
        live = SIDES[1 - SIDES.index(stopped)]
        quiet_inputs(channels)
        dut.i_arst.value = 1
        await Timer(1, unit="ns")
        await step_clocks(dut)
        dut.i_arst.value = 0
        await Timer(1, unit="ns")
        await _release_pair(dut, channels)
        await queue_old_beats(dut, channels, stage)

        # The whole pulse fits between clock edges. Advance only the live
        # clock until it would otherwise leave reset.
        dut.i_arst.value = 1
        await Timer(1, unit="ns")
        assert all(int(reset.value) for reset in resets.values())
        dut.i_arst.value = 0
        await overlap_inputs(dut, channels, (live,))
        assert all(int(reset.value) for reset in resets.values()), (
            f"cover: both resets must stay held with {stopped} clock stopped"
        )

        # The live clock has advanced its local reset chain. The resumed side
        # needs three edges through its peer-release synchronizer.
        for _ in range(2):
            assert_held_gates(channels)
            await step_clocks(dut, (stopped,))
            assert all(int(reset.value) for reset in resets.values())
        assert_held_gates(channels)
        quiet_inputs(channels, ready=1)
        await Timer(1, unit="ns")
        await step_clocks(dut, (stopped,))
        assert not int(resets[stopped].value) and int(resets[live].value), (
            "cover: staggered release after resuming stopped clock"
        )
        assert_empty(channels)
        assert_held_gates(channels, (live,))
        if repeat:
            await queue_before_second_pulse(dut, channels, stopped)
            dut.i_arst.value = 1
            await overlap_inputs(dut, channels)
            assert all(int(reset.value) for reset in resets.values())
            quiet_inputs(channels, ready=1)
            dut.i_arst.value = 0
            await Timer(1, unit="ns")

        await _release_pair(dut, channels)
        await check_fresh_beats(dut, channels)
        dut._log.info(
            "CDC_PAIRED_RESET stage=%s stopped=%s second_pulse=%d fresh=1/channel",
            stage,
            stopped,
            repeat,
        )
