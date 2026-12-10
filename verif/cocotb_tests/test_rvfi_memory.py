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

"""Execute real memory in the RVFI platform and require cached fetch activity."""

from collections import Counter
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program


@cocotb.test()
async def real_memory_fetch(dut: Any) -> None:
    """Require real DDR fills, repeated cache hits, prediction and program output."""
    platform = dut.cpu_and_memory_subsystem
    assert not hasattr(platform, "u_rvfi_dii"), "instruction injection is enabled"
    assert int(platform.EnableCachedFetchProvider.value)
    provider = platform.gen_fetch_provider.u_fetch_provider
    geometry = {
        "direct": int(provider.DIRECT_LOOKUP.value),
        "lines": int(provider.VICTIM_LINES.value),
        "line_bytes": int(provider.LINE_BYTES.value),
        "l1i_bytes": int(platform.L1I_CACHE_BYTES.value),
        "l1i_ways": int(platform.L1I_WAYS.value),
        "response_errors": int(provider.ENABLE_RESPONSE_ERRORS.value),
    }
    assert (geometry["direct"], geometry["lines"], geometry["line_bytes"]) == (
        1,
        64,
        32,
    )
    assert geometry["response_errors"] == 0
    cocotb.log.info("RVFI real-memory geometry: %s", geometry)
    counts: Counter[str] = Counter()

    async def monitor() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if int(platform.rst_core.value):
                continue
            # Sample non-parameter signals only after reset has settled.
            assert not int(platform.cpu_inst.i_disable_branch_prediction.value)
            counts["cycles"] += 1
            if counts["cycles"] == 10000 or counts["cycles"] % 100000 == 0:
                cocotb.log.info(
                    "RVFI memory progress: %s; fetch_pc=%#x fetch_valid=%d stall=%d",
                    dict(counts),
                    int(platform.program_counter.value),
                    int(platform.instruction_valid.value),
                    int(platform.pipeline_stall.value),
                )
            counts["requests"] += bool(
                int(provider.o_line_req_valid.value)
                and int(provider.i_line_req_ready.value)
            )
            counts["fills"] += bool(
                int(provider.i_line_resp_valid.value)
                and not int(provider.i_line_resp_error.value)
            )
            if int(provider.o_instr_valid.value) and not int(
                provider.i_pipeline_stall.value
            ):
                assert not int(provider.o_served_fault0.value)
                assert not int(provider.o_served_fault1.value)
                counts["windows"] += 1
                if not int(provider.fill_busy_q.value):
                    counts["hits_without_fill"] += 1

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
        for name in ("requests", "fills", "windows", "hits_without_fill"):
            assert counts[name] > 0, (geometry, counts)
        assert counts["windows"] > counts["fills"], (geometry, counts)
    finally:
        cocotb.log.info("RVFI real-memory activity: %s", dict(counts))
        task.cancel()
