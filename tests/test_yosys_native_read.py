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
import re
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


def _unary_size_casts(text: str) -> list[str]:
    """Recognize simple widths, leaving subtractions and grouped casts alone."""
    text = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"', " ", text, flags=re.S)
    # Minus after an expression is subtraction. A type name denotes a type
    # conversion, not a bit count.
    pattern = r"(?:[~!]|(?:^|[=(:,?&|^+*/%{\[]|\breturn)\s*-)\s*(\w+)\s*'\s*\("
    return [
        width
        for width in re.findall(pattern, text)
        if not re.search(rf"\btypedef\b[^;]*\b{width}\s*;", text)
    ]


def test_group_unary_size_casts() -> None:
    """The native reader can parse a unary operator as part of a cast width."""
    assert _unary_size_casts("x & ~Bits'(1)") == ["Bits"]
    assert _unary_size_casts("m & ~Bits '(1)") == ["Bits"]
    assert _unary_size_casts("a = -N'(x); b = !8'(y);") == ["N", "8"]
    assert not _unary_size_casts("x - Bits'(y) | ~(Bits'(1))")
    for path in (ROOT / RTL).rglob("*.sv*"):
        if path.suffix not in {".sv", ".svh"}:
            continue
        text = path.read_text()
        # This module is converted before the native reader sees it.
        if path == ROOT / RTL / "peripherals/nic/nic_completion.sv":
            text = text.replace("~ADDR_WIDTH'(LINE_BYTES - 1)", "0", 1)
        widths = _unary_size_casts(text)
        assert not widths, (path.relative_to(ROOT), widths)
