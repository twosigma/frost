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

"""Capture uncontended lookup service from the array staged by the capture driver."""

import json
import os
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def capture_lookup_service(dut: Any) -> None:
    """Measure twelve token-matched lookups with an always-ready response port."""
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
    lookup_count = 12
    accepted: list[int] = []
    responses: list[int] = []
    for cycle in range(160):
        dut.i_req_valid.value = int(len(accepted) < lookup_count)
        dut.i_req_addr.value = 64 * (len(accepted) % 2)
        dut.i_req_token.value = len(accepted)
        await Timer(1, unit="ns")
        if int(dut.i_req_valid.value) and int(dut.o_req_ready.value):
            accepted.append(cycle)
        if int(dut.o_resp_valid.value):
            assert len(responses) < len(accepted), "response without a lookup"
            assert int(dut.o_resp_token.value) == len(responses)
            responses.append(cycle)
        await edge()
        if len(responses) == lookup_count:
            break
    assert len(accepted) == len(responses) == lookup_count
    intervals = [b - a for a, b in zip(accepted, accepted[1:])]
    latencies = [b - a for a, b in zip(accepted, responses)]
    expected = int(os.environ["FROST_LOOKUP_EXPECTED_INTERVAL"])
    assert intervals == [expected] * (lookup_count - 1), intervals
    assert latencies == [expected] * lookup_count, latencies
    Path(os.environ["FROST_LOOKUP_CAPTURE"]).write_text(
        json.dumps(
            {
                "rtl_commit": os.environ["FROST_LOOKUP_RTL_COMMIT"],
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
