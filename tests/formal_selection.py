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

"""Print the pytest nodes in a formal CI shard that depend on given files."""

import argparse
import shlex
import subprocess
import sys
from pathlib import Path

import yaml  # type: ignore[import-untyped]

import ci_reuse
import run_vec_fp_v512
import sby_config
from test_coherence_l1d_path_mutations import MUTATIONS as L1D_PATH_MUTATIONS
from test_coherence_l1d_progress_mutations import MUTATIONS as L1D_PROGRESS_MUTATIONS
from test_fp_forward_wake_mutations import MUTATIONS as FP_FORWARD_WAKE_MUTATIONS
from test_lq_port1_amo_mutations import LQ_PROOF as PORT1_AMO_LQ_PROOF
from test_lq_port1_amo_mutations import MUTATIONS as LQ_PORT1_AMO_MUTATIONS
from test_pa_bridge_mutation import PROOF as PA_BRIDGE_PROOF
from test_predictor_mutations import MUTATIONS
from test_probe_launch_mutations import BOUNDARY_PROOF as PROBE_BOUNDARY_PROOF
from test_probe_launch_mutations import LQ_PROOF as PROBE_LQ_PROOF
from test_vec_fp_options_mutations import MUTATIONS as FP_OPTIONS_MUTATIONS
from test_rvy_cap_mutation import BOUNDS_PROOF, CAP_PROOF, CLASSIFIER_PROOF
from test_rvy_vec_head_mutation import ACCESS_PROOF as SPAN_PROOF
from test_rvy_vec_head_mutation import HEAD_PROOF as VEC_HEAD_RVY_PROOF
from test_rvy_vec_head_mutation import MASKING_PROOF
from test_vec_head_mmu_run_hold_mutations import MUTATIONS as RUN_HOLD_MUTATIONS
from test_vec_vmu_fwd_mutations import MUTATIONS as VMU_FWD_MUTATIONS
from test_vec_vmu_pipe_mutations import MUTATIONS as VMU_PIPE_MUTATIONS

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PROOFS = {
    **{
        f"{run_vec_fp_v512.NODE_PREFIX}{case}]": (
            ROOT / "formal" / f"{case.partition('-')[0]}.sby"
        )
        for case in run_vec_fp_v512.HOSTED
    },
    **{
        f"tests/test_coherence_l1d_progress_mutations.py::test_l1d_progress_rejects_planted_bug[{case}]": (
            ROOT / "formal/coherence_l1d_progress.sby"
        )
        for case in L1D_PROGRESS_MUTATIONS
    },
    "tests/test_vec_fp_lane_mutations.py::test_lane_rejects_fault": (
        ROOT / "formal/vec_fp_lane_dead_ff_equiv.sby"
    ),
    "tests/test_vec_sector_mutations.py::test_vec_sector_rejects_response_class_mutation": (
        ROOT / "formal/vec_sector.sby"
    ),
    "tests/test_vec_store_walk_mutations.py::test_store_walk_rejects_planted_bug": (
        ROOT / "formal/vec_unit_prepare.sby"
    ),
    "tests/test_vec_unit_csr_memory_mutations.py::test_csr_memory_rejects_lost_ownership": (
        ROOT / "formal/vec_unit_csr_memory.sby"
    ),
    "tests/test_vec_fp_mem_overlap_mutations.py::test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask": (
        ROOT / "formal/vec_fp_mem_overlap.sby"
    ),
    **{
        f"tests/test_vec_head_mmu_run_hold_mutations.py::test_vec_head_mmu_run_hold_rejects_mutation[{case}]": (
            ROOT / "formal/vec_head_mmu.sby"
        )
        for case in RUN_HOLD_MUTATIONS
    },
    **{
        f"tests/test_vec_head_mmu_lemma_mutations.py::{case}": (
            ROOT / "formal/vec_head_mmu.sby"
        )
        for case in (
            "test_stride_lemmas_reject_walk_before_drain",
            "test_stride_bmc_rejects_fault_vstart",
            "test_span_bmc_rejects_partial_boundary",
        )
    },
    "tests/test_vec_head_mmu_reuse_mutations.py::test_reuse_rejects_planted_bug": (
        ROOT / "formal/vec_head_mmu.sby"
    ),
    "tests/test_vec_head_prepare_mutations.py::test_preparation_rejects_planted_bug": (
        ROOT / "formal/vec_head_prepare.sby"
    ),
    "tests/test_vec_mem_admit_mutations.py::test_admission_rejects_planted_bug": (
        ROOT / "formal/vec_unit_prepare.sby"
    ),
    "tests/test_vec_fp_mem_overlap_mutations.py::test_queue_overlap_rejects_planted_bug": (
        ROOT / "formal/vec_fp_mem_overlap.sby"
    ),
    **{
        f"tests/test_vec_unit_prepare_mutations.py::test_vec_unit_arith_rejects_planted_bug[{case}]": (
            ROOT / "formal/vec_unit_prepare.sby"
        )
        for case in ("aux_release", "group_sources")
    },
    "tests/test_vec_vrf_read_arbiter_mutations.py::test_port4_rejects_capture_grant_theft": (
        ROOT / "formal/vec_vrf_read_arbiter.sby"
    ),
    "tests/test_vec_vmt_mutations.py::test_vec_vmt_rejects_dropped_completion": (
        ROOT / "formal/vec_vmt.sby"
    ),
    **{
        f"tests/test_vec_vmu_mutations.py::test_vec_vmu_context_rejects_planted_bug[{case}]": (
            ROOT / "formal/vec_vmu_ctx.sby"
        )
        for case in (
            "completion",
            "early_completion",
            "memory_raw",
            "memory_war",
            "register_order",
        )
    },
    **{
        f"tests/test_vec_fp_options_mutations.py::test_vec_fp_options_reject_planted_bug[{case}]": (
            ROOT / "formal" / f"{mutation.proof}.sby"
        )
        for case, mutation in FP_OPTIONS_MUTATIONS.items()
    },
    **{
        f"tests/test_vec_vmu_fwd_mutations.py::test_vec_vmu_fwd_rejects_planted_bug[{case}]": (
            ROOT / "formal" / f"{mutation.proof}.sby"
        )
        for case, mutation in VMU_FWD_MUTATIONS.items()
    },
    **{
        f"tests/test_vec_vmu_pipe_mutations.py::test_vec_vmu_pipe_rejects_planted_bug[{case}]": (
            ROOT / "formal" / f"{mutation.proof}.sby"
        )
        for case, mutation in VMU_PIPE_MUTATIONS.items()
    },
    **{
        f"tests/test_vec_scalar_boundary_mutations.py::test_vec_scalar_boundary_rejects_missing_mmio[{case}]": (
            ROOT / "formal/vec_scalar_boundary.sby"
        )
        for case in ("load", "store")
    },
    "tests/test_pa_bridge_mutation.py::test_wide_bridge_rejects_32_bit_offset": (
        PA_BRIDGE_PROOF
    ),
    **{
        f"tests/test_coherence_l1d_path_mutations.py::test_l1d_path_request_rejects_planted_bug[{case}]": (
            mutation.proof
        )
        for case, mutation in L1D_PATH_MUTATIONS.items()
    },
    "tests/test_lq_port1_amo_mutations.py::test_lq_port1_amo_prove_rejects_dropped_fence": (
        PORT1_AMO_LQ_PROOF
    ),
    **{
        f"tests/test_lq_port1_amo_mutations.py::test_lq_port1_amo_exclusive_rejects_fault[{case}]": (
            PORT1_AMO_LQ_PROOF
        )
        for case in LQ_PORT1_AMO_MUTATIONS
    },
    "tests/test_probe_launch_mutations.py::test_probe_zero_hold_removed_rejected": (
        PROBE_LQ_PROOF
    ),
    "tests/test_probe_launch_mutations.py::test_probe_zero_hold_flush_clear_rejected": (
        PROBE_LQ_PROOF
    ),
    "tests/test_probe_launch_mutations.py::test_probe_sampled_one_cycle_late_rejected": (
        PROBE_BOUNDARY_PROOF
    ),
    "tests/test_probe_launch_mutations.py::test_c2b_sector_hold_push_prev_removed_rejected": (
        PROBE_BOUNDARY_PROOF
    ),
    **{
        f"tests/test_coherence_l1d_lemma_mutations.py::{case}": (
            ROOT / "formal/coherence_l1d.sby"
        )
        for case in (
            "test_buffer_lemmas_reject_unrecorded_allocation_sector",
            "test_zero_control_with_lemmas_rejects_cross_block_upper",
            "test_zero_stream_line_with_lemmas_rejects_cross_block_upper",
        )
    },
    **{
        f"tests/test_predictor_mutations.py::test_predictor_rejects_difference[{case}]": (
            ROOT / "formal" / f"{mutation.proof}.sby"
        )
        for case, mutation in MUTATIONS.items()
    },
    **{
        f"tests/test_fp_forward_wake_mutations.py::test_fp_forward_wake_rejects_fault[{case}]": (
            ROOT / "formal" / f"{mutation.proof}.sby"
        )
        for case, mutation in FP_FORWARD_WAKE_MUTATIONS.items()
    },
    "tests/test_rvy_cap_mutation.py::test_bounds_proof_rejects_mutation": BOUNDS_PROOF,
    "tests/test_rvy_cap_mutation.py::test_cap_proof_rejects_mutation": CAP_PROOF,
    "tests/test_rvy_cap_mutation.py::test_classifier_proof_rejects_rvy_mutation": (
        CLASSIFIER_PROOF
    ),
    "tests/test_rvy_vec_head_mutation.py::test_vec_head_rvy_proof_rejects_mutation": (
        VEC_HEAD_RVY_PROOF
    ),
    "tests/test_rvy_vec_head_mutation.py::test_vec_span_proof_rejects_mutation": SPAN_PROOF,
    "tests/test_rvy_vec_head_mutation.py::test_masking_rvy_proof_rejects_mutation": (
        MASKING_PROOF
    ),
}
TOOL_CHECK = "tests/test_run_formal.py::TestFormalVerification::test_sby_installed"


def collect_nodes(command: str, expression: str) -> list[str]:
    """Collect with the same test paths and filter as the workflow."""
    words = shlex.split(command.replace("\\\n", ""))
    args = [
        arg
        for arg in words[words.index("pytest") + 1 :]
        if arg not in ("-v", "--durations=0")
    ]
    args[args.index("$PYTEST_FILTER")] = expression
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *args, "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise ValueError((result.stdout + result.stderr).strip())
    return ci_reuse.parse_collection(result.stdout)


def affected_nodes(nodes: list[str], sources: set[Path]) -> list[str]:
    """Match collected tasks and mutation cases against their proof inputs."""
    registry = ci_reuse.FormalRegistry(ROOT)
    selected = []
    affected: dict[Path, bool] = {}
    for node in nodes:
        if node == TOOL_CHECK:
            continue
        if match := ci_reuse.FORMAL_NODE.fullmatch(node):
            task = registry.tasks[match[1]]
            proof = ROOT / registry.formal_dir / task.sby_file
        else:
            fixture = node if node in FIXTURE_PROOFS else node.partition("[")[0]
            if fixture not in FIXTURE_PROOFS:
                raise ValueError(f"No proof mapping for collected fixture {fixture}")
            proof = FIXTURE_PROOFS[fixture]
            if (
                ROOT / node.partition("::")[0] in sources
                or (
                    node.startswith("tests/test_vec_fp_lane_mutations.py::")
                    and ROOT / "tests/fp_area_mutations.py" in sources
                )
                or (
                    node.startswith(run_vec_fp_v512.NODE_PREFIX)
                    and ROOT / "tests/run_vec_fp_v512.py" in sources
                )
            ):
                selected.append(node)
                continue
        if proof not in affected:
            affected[proof] = bool(
                sources.intersection(
                    path.resolve() for path in sby_config.proof_inputs(proof)
                )
            )
        if affected[proof]:
            selected.append(node)
    return selected


def main() -> None:
    """Read a shard from the workflow and print its matching node IDs."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["test-formal"]
    filters = {
        shard["shard"]: shard["pytest_filter"]
        for shard in job["strategy"]["matrix"]["include"]
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", choices=filters, default="Other tasks")
    parser.add_argument("sources", nargs="*", type=Path, help="proof or input paths")
    options = parser.parse_args()
    command = next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Run formal verification"
    )
    try:
        selected = collect_nodes(command, filters[options.shard])
        if options.sources:
            selected = affected_nodes(
                selected, {path.resolve() for path in options.sources}
            )
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    if selected:
        print("\n".join(selected))
    else:
        print(f"No matching tests in {options.shard}", file=sys.stderr)


if __name__ == "__main__":
    main()
