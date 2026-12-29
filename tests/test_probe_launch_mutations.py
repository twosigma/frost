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

"""Prove that the probe-launch and C2b boundary proofs reject targeted mutations."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUTS_S = {
    # Both fail at frame 5. The limit also covers model preparation and
    # witness replay, which a shorter search depth does not reduce.
    "test_probe_zero_hold_removed_rejected": 660,
    "test_probe_zero_hold_flush_clear_rejected": 660,
    "test_probe_sampled_one_cycle_late_rejected": 660,
    "test_c2b_sector_hold_push_prev_removed_rejected": 600,
}

ROOT = Path(__file__).resolve().parents[1]
LOAD_QUEUE = Path("hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv")
SQ_FORWARDING = Path(
    "hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/sq_forwarding_unit.sv"
)
LQ_PROOF = ROOT / "formal/load_queue.sby"
BOUNDARY_PROOF = ROOT / "formal/coherence_store_boundary.sby"


_ENGINE_ASSERT_RE = re.compile(
    r"(?:^|\]\s+)engine_\d+(?:\.\w+)?:\s+##\s+[0-9:]+\s+"
    r"Assert failed in ([^:]+): (\S+)(?: \((\S+)\))?"
    r"(?:\s+\(step \d+\))?(?:\s+\[failed before\])?\s*$"
)
_SUMMARY_ASSERT_RE = re.compile(r"(?:^|\]\s+)summary:\s+failed assertion (\S+) at \S+")


def _failed_assertions(output: str) -> set[str]:
    """Return full hierarchical names of failed assertions from an SBY log."""
    failed: set[str] = set()
    for line in output.splitlines():
        if match := _ENGINE_ASSERT_RE.search(line):
            path = match.group(1).strip()
            cell = (match.group(3) or match.group(2)).lstrip("\\")
            failed.add(f"{path}.{cell}")
        elif match := _SUMMARY_ASSERT_RE.search(line):
            failed.add(match.group(1))
    return failed


def _use_word_level_smt(proof: Path) -> None:
    """Keep the staged probe BMC's depth, parameters and properties intact."""
    # Both bugs have step-5 witnesses. ABC can spend over 1,000 seconds on
    # that frame alone. Give Boolector the word-level design before ABC's
    # gate mapping, leaving the real load_queue.sby unchanged.
    config = proof.read_text(encoding="utf-8")
    gate_mapping = (
        "bmc_mode: memory_map -keepdc\n"
        "bmc_mode: opt -keepdc\n"
        "bmc_mode: techmap\n"
        "bmc_mode: opt -fast -keepdc\n"
        "bmc_mode: setundef -anyseq\n"
        "bmc_mode: opt_clean\n"
    )
    for old, new in (
        ("bmc_mode: aigsmt boolector\n", ""),
        (
            "bmc_probe_launch: abc bmc3 -c\n",
            "bmc_probe_launch: smtbmc boolector\n",
        ),
        (gate_mapping, ""),
    ):
        assert config.count(old) == 1, f"load_queue.sby changed: {old}"
        config = config.replace(old, new)
    proof.write_text(config, encoding="utf-8")


def _run_mutation(
    tmp_path: Path,
    proof_path: Path,
    task: str,
    rel_target: Path,
    original: str,
    mutated: str,
    timeout_s: int,
) -> tuple[set[str], str]:
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")

    source = (ROOT / rel_target).read_text(encoding="utf-8")
    assert source.count(original) == 1, f"mutation target changed in {rel_target}"

    proof = stage_proof(proof_path, ROOT, tmp_path)
    if task == "bmc_probe_launch":
        _use_word_level_smt(proof)
    (tmp_path / rel_target).write_text(
        source.replace(original, mutated), encoding="utf-8"
    )

    logfile = tmp_path / "sby.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout_s,
            check=False,
        )
    assert result.returncode != 0, f"mutation escaped {proof_path.stem}:{task}"
    output = logfile.read_text(encoding="utf-8")
    tail = "\n".join(output.splitlines()[-60:])
    assert result.returncode == 2 and "DONE (FAIL, rc=2)" in tail, tail
    run = proof.parent / f"{proof.stem}_{task}"
    assert (run / "engine_0/trace.yw").stat().st_size > 0
    return _failed_assertions(output), tail


@pytest.mark.formal
def test_probe_zero_hold_removed_rejected(tmp_path: Path) -> None:
    """Removing !probe_zero_hold from probe_launch_pre_hold fails bmc_probe_launch."""
    failed, tail = _run_mutation(
        tmp_path,
        LQ_PROOF,
        "bmc_probe_launch",
        LOAD_QUEUE,
        "        !coh_launch_hold_q && !probe_zero_hold;",
        "        !coh_launch_hold_q;",
        timeout_s=MUTATION_TIMEOUTS_S["test_probe_zero_hold_removed_rejected"],
    )
    assert failed & {
        "load_queue.p_probe_block_inval_no_launch",
        "load_queue.p_probe_zero_twin_no_launch",
    }, tail


@pytest.mark.formal
def test_probe_zero_hold_flush_clear_rejected(tmp_path: Path) -> None:
    """Clearing twin_wait_q on a flush fails bmc_probe_launch."""
    failed, tail = _run_mutation(
        tmp_path,
        LQ_PROOF,
        "bmc_probe_launch",
        LOAD_QUEUE,
        "      if (!i_rst_n) twin_wait_q <= 1'b0;\n"
        "      else if (zero_push) twin_wait_q <= 1'b1;\n"
        "      else if (twin_push) twin_wait_q <= 1'b0;",
        "      if (!i_rst_n) twin_wait_q <= 1'b0;\n"
        "      else if (zero_push) twin_wait_q <= 1'b1;\n"
        "      else if (twin_push || i_flush_en || i_flush_all) twin_wait_q <= 1'b0;",
        timeout_s=MUTATION_TIMEOUTS_S["test_probe_zero_hold_flush_clear_rejected"],
    )
    assert "load_queue.p_probe_zero_twin_no_launch" in failed, tail


@pytest.mark.formal
def test_probe_sampled_one_cycle_late_rejected(tmp_path: Path) -> None:
    """Delaying the SQ forwarding match by one cycle fails composed p_load_value."""
    failed, tail = _run_mutation(
        tmp_path,
        BOUNDARY_PROOF,
        "bmc_load_same_probe_launch",
        SQ_FORWARDING,
        "  always_ff @(posedge i_clk) begin\n"
        "    if (!i_rst_n) begin\n"
        "      o_sq_all_older_addrs_known <= 1'b0;\n"
        "      o_sq_forward.match         <= 1'b0;\n"
        "      o_sq_forward.can_forward   <= 1'b0;\n"
        "    end else begin\n"
        "      o_sq_all_older_addrs_known <= i_sq_check_capture_valid ? fwd_all_older_known : 1'b0;\n"
        "      o_sq_forward.match         <= i_sq_check_capture_valid ? fwd_found_match : 1'b0;\n"
        "      o_sq_forward.can_forward   <= i_sq_check_capture_valid ? fwd_can_fwd_ordered : 1'b0;\n"
        "    end\n"
        "  end",
        "  logic f_late_match_q;\n"
        "  always_ff @(posedge i_clk) begin\n"
        "    if (!i_rst_n) begin\n"
        "      o_sq_all_older_addrs_known <= 1'b0;\n"
        "      f_late_match_q             <= 1'b0;\n"
        "      o_sq_forward.match         <= 1'b0;\n"
        "      o_sq_forward.can_forward   <= 1'b0;\n"
        "    end else begin\n"
        "      o_sq_all_older_addrs_known <= i_sq_check_capture_valid ? fwd_all_older_known : 1'b0;\n"
        "      f_late_match_q             <= i_sq_check_capture_valid ? fwd_found_match : 1'b0;\n"
        "      o_sq_forward.match         <= f_late_match_q;\n"
        "      o_sq_forward.can_forward   <= i_sq_check_capture_valid ? fwd_can_fwd_ordered : 1'b0;\n"
        "    end\n"
        "  end",
        timeout_s=MUTATION_TIMEOUTS_S["test_probe_sampled_one_cycle_late_rejected"],
    )
    assert "p_load_value" in {name.rsplit(".", 1)[-1] for name in failed}, tail


@pytest.mark.formal
def test_c2b_sector_hold_push_prev_removed_rejected(tmp_path: Path) -> None:
    """Dropping the push_prev_q term from coherent_sector_hold fails C2b boundary BMC."""
    failed, tail = _run_mutation(
        tmp_path,
        BOUNDARY_PROOF,
        "bmc_probe_kept_same",
        LOAD_QUEUE,
        "(push_prev_q && !holder_valid_prev_q[h]) ?\n"
        "          staged_push_match_q : staged_holder_match_q[h];",
        "staged_holder_match_q[h];",
        timeout_s=MUTATION_TIMEOUTS_S[
            "test_c2b_sector_hold_push_prev_removed_rejected"
        ],
    )
    failed_leaves = {name.rsplit(".", 1)[-1] for name in failed}
    assert failed_leaves & {
        "p_sector_hold_exact",
        "p_sector_hold_covers",
        "p_no_fatal",
    }, tail
