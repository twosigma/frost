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

"""Capture uncontended lookup acceptance from a selected historical array."""

import json
import os
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def capture_lookup_service(dut: Any) -> None:
    """Offer alternating sets continuously with the response always ready."""
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = 0

    async def edge() -> None:
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")

    dut.i_rst.value = 1
    await edge()
    dut.i_rst.value = 0
    for _ in range(64):
        await edge()
        if int(dut.o_init_done.value):
            break
    assert int(dut.o_init_done.value)
    dut.i_resp_ready.value = 1
    # No claim hazard: this measures the minimum port occupancy only.
    dut.i_resp_claim.value = 0
    accepted: list[int] = []
    responses: list[int] = []
    for cycle in range(160):
        dut.i_req_valid.value = int(len(accepted) < 12)
        dut.i_req_addr.value = 64 * (len(accepted) % 2)
        dut.i_req_token.value = len(accepted) % 16
        await Timer(1, unit="ns")
        if int(dut.i_req_valid.value) and int(dut.o_req_ready.value):
            accepted.append(cycle)
        if int(dut.o_resp_valid.value):
            responses.append(cycle)
        await edge()
        if len(responses) == 12:
            break
    assert len(accepted) == len(responses) == 12
    intervals = [b - a for a, b in zip(accepted, accepted[1:])]
    latencies = [b - a for a, b in zip(accepted, responses)]
    expected = int(os.environ["FROST_LOOKUP_EXPECTED_INTERVAL"])
    assert intervals == [expected] * 11, intervals
    assert latencies == [expected] * 12, latencies
    Path(os.environ["FROST_LOOKUP_CAPTURE"]).write_text(
        json.dumps(
            {
                "accepted_cycles": accepted,
                "response_cycles": responses,
                "interval_cycles": intervals,
                "latency_cycles": latencies,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
