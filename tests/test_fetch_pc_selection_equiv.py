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

"""Prove fetch selection factoring preserves all state and outputs."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]

LEGACY_EARLY = """\
  // Resolve early arms (traps, fence, EX branch, F1 resteer, spanning target,
  // collapsed-lead target, and sequential next window) in parallel with both
  // late targets (PD redirect and live F0 BTB) so only one 3:1 LUT5 sits
  // behind i_pd_redirect_target and i_btb_target.
  logic [XLEN-1:0] early_next_pc_comb;
  logic [EvenDirBits-1:0] early_even_dir_comb;
  logic early_next_realign_comb;
  always_comb begin
    if (trap_or_mret) begin
      early_next_pc_comb      = i_trap_target;
      early_even_dir_comb     = arm1_dir;
      early_next_realign_comb = 1'b1;
    end else if (i_fence_i_flush) begin
      early_next_pc_comb      = i_fence_i_target;
      early_even_dir_comb     = arm2_dir;
      early_next_realign_comb = 1'b1;
    end else if (i_branch_taken) begin
      early_next_pc_comb      = i_branch_target;
      early_even_dir_comb     = arm3_dir;
      early_next_realign_comb = !i_ex_redirect_protect;
    end else if (i_f1_resteer) begin
      early_next_pc_comb      = i_f1_resteer_target;
      early_even_dir_comb     = arm5_dir;
      early_next_realign_comb = 1'b0;
    end else if (i_f1_collapsed_accept ? i_collapsed_span_btb_fire : i_f0_span_btb_fire) begin
      early_next_pc_comb      = i_span_btb_target;
      early_even_dir_comb     = i_span_btb_even_dir_idx;
      early_next_realign_comb = !i_early_entry_protect;
    end else if (i_f1_collapsed_accept && i_collapsed_btb_taken) begin
      early_next_pc_comb      = i_collapsed_btb_target;
      early_even_dir_comb     = i_collapsed_btb_even_dir_idx;
      early_next_realign_comb = !i_early_entry_protect;
    end else begin
      early_next_pc_comb = seq_next_pc;
      early_even_dir_comb = arm13_dir;
      early_next_realign_comb =
          (pc_q[LineOffsetBits-1:2] >= (LineOffsetBits - 2)'(FETCH_LINE_BYTES / 4 - 2)) ?
          1'b1 : o_realign_allowed;
    end
  end

"""


@pytest.mark.parametrize(
    "precomputed,btb_bits,bim_bits,corrupt",
    [(0, 8, 10, False), (1, 8, 10, False), (1, 12, 6, False), (1, 8, 10, True)],
    ids=["direct", "precomputed", "wide_btb", "reject_span_change"],
)
def test_pc_selection_equivalence(
    tmp_path: Path, precomputed: int, btb_bits: int, bim_bits: int, corrupt: bool
) -> None:
    """Compare every output and state bit, and reject changing the span arm."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required for the sequential equivalence proof")
    source = (
        ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_pc_decoupled.sv"
    ).read_text()
    start = source.index("  // Resolve early arms")
    end = source.index('  (* keep = "true" *) logic [XLEN-1:0] early_next_pc;', start)
    gold = source[:start] + LEGACY_EARLY + source[end:]
    if corrupt:
        needle = "!early_recovery && span_btb_fire"
        assert source.count(needle) == 2
        source = source.replace(needle, "!early_recovery && !span_btb_fire")
    for top, text in [("gold", gold), ("gate", source)]:
        (tmp_path / f"{top}.sv").write_text(
            text.replace("module fetch_pc_decoupled #(", f"module {top} #(").replace(
                "endmodule : fetch_pc_decoupled", f"endmodule : {top}"
            )
        )
    commands = []
    for top in ("gold", "gate"):
        commands += [
            f"read_verilog -sv {ROOT}/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv {tmp_path}/{top}.sv",
            f"hierarchy -top {top} -chparam PRECOMPUTED_RESTEER_DIR {precomputed} "
            f"-chparam BTB_INDEX_BITS {btb_bits} -chparam BIM_BITS {bim_bits}",
            "proc; memory_map; opt_clean",
            f"design -stash {top}",
        ]
    commands += [
        "design -copy-from gold -as gold gold",
        "design -copy-from gate -as gate gate",
        "equiv_make gold gate equiv",
        "hierarchy -top equiv",
        "equiv_simple -undef -seq 2",
        "equiv_induct -undef -seq 4",
        "equiv_status -assert",
    ]
    script = tmp_path / "equiv.ys"
    script.write_text("\n".join(commands) + "\n")
    result = subprocess.run(
        [yosys, "-Q", "-T", "-s", str(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    (tmp_path / "equiv.log").write_text(result.stdout + result.stderr)
    if corrupt:
        assert result.returncode != 0, "The wrong spanning selection passed equivalence"
        assert "unproven $equiv cells" in result.stderr, result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Equivalence successfully proven" in result.stdout, result.stdout
