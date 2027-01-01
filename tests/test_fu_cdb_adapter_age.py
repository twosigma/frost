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

"""Prove completion tag ordering and memory result selection against tag distances."""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _prove_age(harness: Path) -> None:
    """Prove the single combinational check in the supplied age harness."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required for the combinational equivalence proof")
    script = harness.with_suffix(".ys")
    script.write_text(
        f"read_verilog -formal -sv {ROOT}/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv {harness}\n"
        f"prep -top {harness.stem} -flatten\n"
        "select -assert-count 1 t:$check r:FLAVOR=assert %i\n"
        "select -assert-none t:$check r:FLAVOR=assume %i\n"
        "select -clear\n"
        "chformal -lower\n"
        "sat -verify -prove-asserts -show-inputs\n"
    )
    result = subprocess.run(
        [yosys, "-Q", "-T", "-s", str(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    harness.with_suffix(".log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SUCCESS" in result.stdout, result.stdout


@pytest.mark.parametrize(
    "relative_source",
    [
        "tomasulo/fu_cdb_adapter/fu_cdb_adapter.sv",
        "vector/vec_unit.sv",
        "tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv",
    ],
    ids=["adapter", "vector", "wrapper"],
)
def test_completion_age_matches_extended_subtraction(
    tmp_path: Path, relative_source: str
) -> None:
    """Check every input combination in the actual production function."""
    source = (ROOT / "hw/rtl/cpu_and_mem/cpu" / relative_source).read_text()
    functions = re.findall(
        r"function automatic logic is_younger\(.*?endfunction", source, re.S
    )
    assert len(functions) == 1
    harness = tmp_path / "adapter_age.sv"
    harness.write_text(
        "module adapter_age(input logic [riscv_pkg::ReorderBufferTagWidth-1:0] "
        "entry_tag, flush_tag, head);\n"
        "localparam TagW = riscv_pkg::ReorderBufferTagWidth;\n"
        + functions[0]
        + "\nlogic [TagW:0] entry_age, flush_age;\n"
        "assign entry_age = {1'b0, entry_tag} - {1'b0, head};\n"
        "assign flush_age = {1'b0, flush_tag} - {1'b0, head};\n"
        "always_comb assert (is_younger(entry_tag, flush_tag, head) == "
        "(entry_age > flush_age));\nendmodule\n"
    )
    _prove_age(harness)


def test_memory_completion_age_and_priority(tmp_path: Path) -> None:
    """A squashed winner must block lower-priority memory completions."""
    source = (
        ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv"
    ).read_text()
    start = source.index("  riscv_pkg::fu_complete_t mem_fu_to_adapter;")
    end = source.index("\n  // LQ yields", start)
    harness = tmp_path / "memory_age.sv"
    harness.write_text(
        """module memory_age(
    input riscv_pkg::fu_complete_t store_misalign_fu_complete_reg,
    input riscv_pkg::fu_complete_t sc_fu_complete_reg,
    input riscv_pkg::fu_complete_t uncached_store_complete,
    input riscv_pkg::fu_complete_t lq_fu_complete,
    input logic sc_valid_adapter_q, speculative_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag, head_tag
);
"""
        + source[start:end]
        + """
  localparam TagW = riscv_pkg::ReorderBufferTagWidth;
  function automatic logic younger(input logic [TagW-1:0] tag);
    logic [TagW-1:0] distance, boundary;
    distance = tag - head_tag;
    boundary = i_flush_tag - head_tag;
    younger = distance > boundary;
  endfunction

  // Compare after the raw priority mux. Also check the independent age
  // bits used by bus faults, even when a different source takes the bus.
  always_comb assert (
      mem_filtered_to_adapter.valid == (mem_fu_to_adapter.valid &&
          !(speculative_flush_en && younger(mem_fu_to_adapter.tag))) &&
      mem_uncached_store_younger == younger(uncached_store_complete.tag) &&
      mem_lq_younger == younger(lq_fu_complete.tag));
endmodule
"""
    )
    _prove_age(harness)


def test_offhead_older_matches_wrapped_subtraction(tmp_path: Path) -> None:
    """Check each ROB entry's production hazard predicate for every tag and head."""
    source = (ROOT / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv").read_text()
    ov_no_wrap = re.findall(r"assign\s+ov_no_wrap\s*=\s*([^;]+);", source)
    j_from_head = re.findall(r"j_from_head\s*=\s*([^;]+);", source)
    j_before_ov = re.findall(r"j_before_ov\s*=\s*([^;]+);", source)
    predicates = re.findall(r"j_older\s*=\s*([^;]+);", source)
    assert (
        len(ov_no_wrap) == len(j_from_head) == len(j_before_ov) == len(predicates) == 1
    )
    harness = tmp_path / "offhead_age.sv"
    harness.write_text(
        "module offhead_age(input logic [riscv_pkg::ReorderBufferTagWidth-1:0] "
        "j, ov_tag_q, head_tag_q);\n"
        "localparam TagW = riscv_pkg::ReorderBufferTagWidth;\n"
        "logic ov_no_wrap, j_from_head, j_before_ov, j_older;\n"
        f"assign ov_no_wrap = {ov_no_wrap[0]};\n"
        f"assign j_from_head = {j_from_head[0]};\n"
        f"assign j_before_ov = {j_before_ov[0]};\n"
        f"assign j_older = {predicates[0]};\n"
        "logic [TagW-1:0] j_age, ov_age;\n"
        "assign j_age = j - head_tag_q;\n"
        "assign ov_age = ov_tag_q - head_tag_q;\n"
        "always_comb assert (j_older == (j_age < ov_age));\nendmodule\n"
    )
    _prove_age(harness)
