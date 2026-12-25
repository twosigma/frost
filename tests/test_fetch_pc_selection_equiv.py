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

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAST_PYTHON_CPU_SLOTS = 4
FAST_PYTHON_WEIGHT = 60.0

LEGACY_EARLY = """\
  // Resolve early arms (traps, fence, EX branch, F1 resteer, spanning target,
  // collapsed-lead target, and sequential next window) in parallel with both
  // late targets (PD redirect and live F0 BTB) so only one 3:1 LUT5 sits
  // behind i_pd_redirect_target and i_btb_target.
  // The sequential window as one rule, collapsed accept included.
  logic legacy_short_window;
  logic [XLEN-1:0] legacy_seq_next_pc;
  assign legacy_short_window = (&pc_q[LineOffsetBits-1:2]) &&
      (o_realign_allowed || (i_f0_split_tier && !i_f1_collapsed_accept));
  assign legacy_seq_next_pc =
      {pc_q[XLEN-1:3] + (XLEN - 3)'(1), pc_q[2] & !legacy_short_window, 2'b00};
  logic [XLEN-1:0] early_next_pc_comb;
  logic [EvenDirBits-1:0] early_even_dir_comb;
  logic early_next_realign_comb;
  logic early_next_cross_comb;
  always_comb begin
    if (trap_or_mret) begin
      early_next_pc_comb      = i_trap_target;
      early_even_dir_comb     = arm1_dir;
      early_next_realign_comb = 1'b1;
      early_next_cross_comb   = page_last_word(i_trap_target);
    end else if (i_fence_i_flush) begin
      early_next_pc_comb      = i_fence_i_target;
      early_even_dir_comb     = arm2_dir;
      early_next_realign_comb = 1'b1;
      early_next_cross_comb   = page_last_word(i_fence_i_target);
    end else if (i_branch_taken) begin
      early_next_pc_comb      = i_branch_target;
      early_even_dir_comb     = arm3_dir;
      early_next_realign_comb = !i_ex_redirect_protect;
      early_next_cross_comb   = page_last_word(i_branch_target);
    end else if (i_f1_resteer) begin
      early_next_pc_comb      = i_f1_resteer_target;
      early_even_dir_comb     = arm5_dir;
      early_next_realign_comb = 1'b0;
      early_next_cross_comb   = resteer_cross;
    end else if (i_f1_collapsed_accept ? i_collapsed_span_btb_fire : i_f0_span_btb_fire) begin
      early_next_pc_comb      = i_span_btb_target;
      early_even_dir_comb     = i_span_btb_even_dir_idx;
      early_next_realign_comb = !i_early_entry_protect;
      early_next_cross_comb   = page_last_word(i_span_btb_target);
    end else if (i_f1_collapsed_accept && i_collapsed_btb_taken) begin
      early_next_pc_comb      = i_collapsed_btb_target;
      early_even_dir_comb     = i_collapsed_btb_even_dir_idx;
      early_next_realign_comb = !i_early_entry_protect;
      early_next_cross_comb   = page_last_word(i_collapsed_btb_target);
    end else begin
      early_next_pc_comb = legacy_seq_next_pc;
      early_even_dir_comb = legacy_short_window ?
          pc_even_dir_idx_q : pc_even_dir_idx_q + EvenDirBits'(1);
      early_next_realign_comb =
          (pc_q[LineOffsetBits-1:2] >= (LineOffsetBits - 2)'(FETCH_LINE_BYTES / 4 - 2)) ?
          1'b1 : o_realign_allowed;
      early_next_cross_comb = page_last_word(legacy_seq_next_pc);
    end
  end

"""


# Each mutation replaces every occurrence of a fragment of the grouped select.
MUTATIONS = {
    "span": ("i_f0_span_btb_fire ?", "!i_f0_span_btb_fire ?", 4),
    "seq_page_end": ("(pc_q[11:2] == 10'h3FD)", "(pc_q[11:2] == 10'h3FF)", 1),
    "collapsed_window": (
        "assign collapsed_short_window = pc_line_last_word && o_realign_allowed;",
        "assign collapsed_short_window = pc_line_last_word && "
        "(o_realign_allowed || i_f0_split_tier);",
        1,
    ),
}


_EQUIV_CASES: tuple[tuple[int, int, int, str | None], ...] = (
    (0, 8, 10, None),
    (1, 8, 10, None),
    (0, 9, 10, None),
    (1, 9, 10, None),
    (1, 12, 6, None),
    (1, 8, 10, "span"),
    (0, 8, 10, "seq_page_end"),
    (1, 8, 10, "collapsed_window"),
)
_EQUIV_IDS: tuple[str, ...] = (
    "direct",
    "precomputed",
    "direct_btb_512",
    "precomputed_btb_512",
    "wide_btb",
    "reject_span_change",
    "reject_seq_page_end_change",
    "reject_collapsed_window_change",
)
_EQUIV_BY_ID: dict[str, tuple[int, int, int, str | None]] = dict(
    zip(_EQUIV_IDS, _EQUIV_CASES, strict=True)
)


def _equiv_workers(limit: int = 4) -> int:
    """Return bounded worker count for independent read-only Yosys equiv proofs."""
    raw = os.environ.get("FROST_FAST_PYTHON_INNER_WORKERS", "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return min(limit, int(raw))
    cpus = os.cpu_count() or 1
    env_cores = os.environ.get("NUMBER_OF_CPU_CORES", "").strip()
    if env_cores.isdigit() and int(env_cores) >= 1:
        cpus = min(cpus, int(env_cores))
    return max(1, min(limit, cpus))


def _run_pc_selection_equiv(
    yosys: str,
    work_dir: Path,
    source_text: str,
    precomputed: int,
    btb_bits: int,
    bim_bits: int,
    corrupt: str | None,
) -> subprocess.CompletedProcess[str]:
    """Run one Yosys sequential equivalence check in an isolated directory."""
    work_dir.mkdir(parents=True, exist_ok=True)
    source = source_text
    start = source.index("  // Resolve early arms")
    end = source.index('  (* keep = "true" *) logic [XLEN-1:0] early_next_pc;', start)
    gold = source[:start] + LEGACY_EARLY + source[end:]
    if corrupt:
        needle, replacement, count = MUTATIONS[corrupt]
        assert source.count(needle) == count
        source = source.replace(needle, replacement)
    for top, text in [("gold", gold), ("gate", source)]:
        (work_dir / f"{top}.sv").write_text(
            text.replace("module fetch_pc_decoupled #(", f"module {top} #(").replace(
                "endmodule : fetch_pc_decoupled", f"endmodule : {top}"
            )
        )
    commands = []
    for top in ("gold", "gate"):
        commands += [
            f"read_verilog -sv {ROOT}/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv {work_dir}/{top}.sv",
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
    script = work_dir / "equiv.ys"
    script.write_text("\n".join(commands) + "\n")
    result = subprocess.run(
        [yosys, "-Q", "-T", "-s", str(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    (work_dir / "equiv.log").write_text(result.stdout + result.stderr)
    return result


@pytest.fixture(scope="module")
def _pc_selection_equiv_results(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[tuple[int, int, int, str | None], subprocess.CompletedProcess[str]]:
    """Run all selected equivalence configurations concurrently."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required for the sequential equivalence proof")
    selected: list[tuple[int, int, int, str | None]] = []
    for item in request.session.items:
        nodeid = item.nodeid
        if "::test_pc_selection_equivalence[" not in nodeid:
            continue
        case_id = nodeid.rsplit("[", 1)[-1].removesuffix("]")
        spec = _EQUIV_BY_ID.get(case_id)
        if spec is not None and spec not in selected:
            selected.append(spec)
    if not selected:
        selected = list(_EQUIV_CASES)
    source_text = (
        ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_pc_decoupled.sv"
    ).read_text()
    root = tmp_path_factory.mktemp("pc_selection_equiv")
    workers = _equiv_workers(len(selected))
    if workers > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                (
                    spec,
                    pool.submit(
                        _run_pc_selection_equiv,
                        yosys,
                        root / f"case_{idx}",
                        source_text,
                        *spec,
                    ),
                )
                for idx, spec in enumerate(selected)
            ]
            return {spec: fut.result() for spec, fut in futs}
    return {
        spec: _run_pc_selection_equiv(yosys, root / f"case_{idx}", source_text, *spec)
        for idx, spec in enumerate(selected)
    }


@pytest.mark.parametrize(
    "precomputed,btb_bits,bim_bits,corrupt",
    list(_EQUIV_CASES),
    ids=list(_EQUIV_IDS),
)
def test_pc_selection_equivalence(
    _pc_selection_equiv_results: dict[
        tuple[int, int, int, str | None], subprocess.CompletedProcess[str]
    ],
    precomputed: int,
    btb_bits: int,
    bim_bits: int,
    corrupt: str | None,
) -> None:
    """Compare every output and state bit, and reject each planted select change.

    The reference takes the page-end bit of each arm's target, including the
    sequential +8 target, so the grouped select's offset compare is checked
    against it. It also forms the sequential window with the collapsed accept
    inside one rule, so the select's two windows are checked against it. The
    planted changes are a span arm, the sequential page-end bit and the
    collapsed-accept window.
    """
    result = _pc_selection_equiv_results[(precomputed, btb_bits, bim_bits, corrupt)]
    if corrupt:
        assert result.returncode != 0, f"The {corrupt} mutation passed equivalence"
        assert "unproven $equiv cells" in result.stderr, result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Equivalence successfully proven" in result.stdout, result.stdout
