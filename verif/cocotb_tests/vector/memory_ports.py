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

"""Drive the clock and inputs of the vector memory and translation benches."""

from typing import Any

from cocotb.triggers import Timer


async def edge(dut: Any) -> None:
    """Advance one edge, leaving the clock low for input changes."""
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    dut.i_clk.value = 0
    await Timer(1, unit="ns")


def put(dut: Any, **values: int) -> None:
    """Write the named input ports."""
    if values.get("rst") == 1:
        for name in ("xr_grant", "vrf_read_grant"):
            if name not in values and hasattr(dut, "i_" + name):
                getattr(dut, "i_" + name).value = 1
        for name in (
            "run_sector",
            "wb_hold",
            "vmu_run_error",
            "vmu_run_error_upper",
            "stride2",
            "cancel_run",
            "prepare_enable",
            "older_vec_store_busy",
            "vcfg_commit_valid",
            "vl_trim_pending",
            "flush_en",
        ):
            if name not in values and hasattr(dut, "i_" + name):
                getattr(dut, "i_" + name).value = 0
    for name, value in values.items():
        getattr(dut, "i_" + name).value = value
