#!/usr/bin/env python3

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

"""Read selected RTL eagerly with the project image's native Yosys frontend."""

from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
RTL = Path("hw/rtl")
CPU = RTL / "cpu_and_mem/cpu"
VECTOR = CPU / "vector"


def test_native_yosys_reads_default_modules(tmp_path: Path) -> None:
    """Read the executors, their direct units and selected SoC modules."""
    sources = (
        CPU / "riscv_pkg.sv",
        VECTOR / "vec_pkg.sv",
        VECTOR / "vec_int_exec.sv",
        VECTOR / "vec_crypto_exec.sv",
        VECTOR / "vec_mul_lane.sv",
        VECTOR / "vec_mask_unit.sv",
        VECTOR / "vec_red_unit.sv",
        VECTOR / "vec_fixed_lane.sv",
        VECTOR / "vec_div_lane.sv",
        VECTOR / "vec_aes_group.sv",
        VECTOR / "vec_sha2_group.sv",
        VECTOR / "vec_ghash_shared.sv",
        # These modules also fall outside the default platform hierarchy.
        CPU / "misaligned/ma_pkg.sv",
        RTL / "lib/cache/cache_perf_pkg.sv",
        RTL / "lib/cdc/cdc_reset_hold.sv",
        RTL / "ddr_axi_isolation.sv",
        RTL / "lib/cache/coherence_read_owners.sv",
        RTL / "lib/cache/coherence_c_payload.sv",
        RTL / "peripherals/uart_rx.sv",
        RTL / "peripherals/uart_tx.sv",
        CPU / "if_stage/c_extension/rvc_decompressor.sv",
        CPU / "misaligned/ma_engine.sv",
        CPU / "cpu_ooo/perf/perf_counter_aggregator.sv",
    )
    command = "read_verilog -sv -DSYNTHESIS " + " ".join(map(str, sources))
    log_path = tmp_path / "read_verilog.log"
    with log_path.open("w") as log:
        result = subprocess.run(
            ["yosys", "-Q", "-q", "-p", command],
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )
    assert result.returncode == 0, log_path.read_text()
