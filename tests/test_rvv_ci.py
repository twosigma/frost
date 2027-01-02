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

"""Check the vector workflow's dispatch, selection and evidence."""

import csv
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import zipfile
from collections import Counter
from graphlib import TopologicalSorter
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO, cast

import pytest

from ci_matrix import workflow as load_workflow
import rvv_ci as ci
import rvv_simulator
import test_riscv_vector_tests as suite

ROOT = Path(__file__).resolve().parents[1]
# A step that a reused pass skips has this in its condition.
NOT_REUSED = " && steps.reuse.outputs.run != 'false'"


def _workflow_events(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the events under the YAML key ``on``, resolved as ``True``."""
    return cast(dict[str | bool, Any], workflow)[True]


def test_testrig_vector_matrix_and_replay_arguments() -> None:
    """Run the seeded and directed suites with each job's vector length."""
    workflow = load_workflow()
    job = workflow["jobs"]["test-testrig-vector"]
    assert job["timeout-minutes"] == 98, (
        "Vector TestRIG job needs the registered budget"
    )
    assert job["strategy"]["matrix"] == {
        "vlen": [128, 256, 512],
        "shard": ["core", "segment", "ext"],
    }
    replay = next(
        step
        for step in job["steps"]
        if step.get("name") == "Compare seeded and directed vector traces"
    )
    assert replay["if"] == f"matrix.shard == 'core'{NOT_REUSED}"
    command = shlex.split(replay["run"].replace("\\\n", ""))
    assert command[command.index("--kill-after=10s") + 1] == "55m", (
        "Vector TestRIG replay needs the registered budget"
    )
    arguments = command[command.index("tests/test_testrig.py") + 1 :]
    assert arguments.count("--vlen") == 1
    assert arguments[arguments.index("--vlen") + 1] == "${{ matrix.vlen }}"
    assert arguments[arguments.index("--startup-timeout") + 1] == "1200"
    assert arguments[arguments.index("--response-timeout") + 1] == "600"
    assert "--vector-source-widths" in arguments
    assert "--vector-directed" in arguments
    seg_replay = next(
        step
        for step in job["steps"]
        if step.get("name") == "Compare vector segment traces"
    )
    assert seg_replay["if"] == f"matrix.shard == 'segment'{NOT_REUSED}"
    seg_command = shlex.split(seg_replay["run"].replace("\\\n", ""))
    assert seg_command[seg_command.index("--kill-after=10s") + 1] == "30m"
    seg_args = seg_command[seg_command.index("tests/test_testrig.py") + 1 :]
    assert "--vector-segments" in seg_args
    assert seg_args[seg_args.index("--vlen") + 1] == "${{ matrix.vlen }}"
    assert seg_args[seg_args.index("--startup-timeout") + 1] == "1200"
    assert seg_args[seg_args.index("--response-timeout") + 1] == "600"
    ext_replay = next(
        step
        for step in job["steps"]
        if step.get("name") == "Compare vector extension traces"
    )
    assert ext_replay["if"] == f"matrix.shard == 'ext'{NOT_REUSED}"
    ext_command = shlex.split(ext_replay["run"].replace("\\\n", ""))
    assert ext_command[ext_command.index("--kill-after=10s") + 1] == "16m"
    ext_args = ext_command[ext_command.index("tests/test_testrig.py") + 1 :]
    assert "--vector-ext" in ext_args
    assert ext_args[ext_args.index("--vlen") + 1] == "${{ matrix.vlen }}"
    assert ext_args[ext_args.index("--startup-timeout") + 1] == "1200"
    assert ext_args[ext_args.index("--response-timeout") + 1] == "600"
    control = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check detection of an incorrect vector result"
    )
    assert control["if"] == (
        f"matrix.vlen == 128 && matrix.shard == 'core'{NOT_REUSED}"
    )
    assert control["timeout-minutes"] == 50, (
        "Vector controls need the registered budget"
    )
    seg_control = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check detection of an incorrect segment result"
    )
    assert seg_control["if"] == (
        f"matrix.vlen == 128 && matrix.shard == 'segment'{NOT_REUSED}"
    )
    assert seg_control["timeout-minutes"] == 15
    seg_calls = [
        shlex.split(line)[1:]
        for line in seg_control["run"].replace("\\\n", "").splitlines()
        if line.startswith("check_segment_result ")
    ]
    assert seg_calls == [
        [
            "segment",
            "vector_segment",
            "order=45 insn=0x43e02557 rd=x10",
            "0x19475b81 != 0x19475b80",
            "--trace",
            "verif/testrig/vector_segment.S",
        ],
        [
            "segment-matrix",
            "vector_segments",
            "order=147 insn=0x43d02557 rd=x10",
            "0x42eadaac != 0x42eadaad",
            "--vector-segments",
        ],
    ]
    assert job["steps"].index(seg_replay) < job["steps"].index(seg_control)
    ext_control = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check detection of an incorrect extension result"
    )
    assert ext_control["if"] == (
        f"matrix.vlen == 128 && matrix.shard == 'ext'{NOT_REUSED}"
    )
    assert ext_control["timeout-minutes"] == 11
    ext_calls = [
        shlex.split(line)[1:]
        for line in ext_control["run"].replace("\\\n", "").splitlines()
        if line.startswith("check_ext_result ")
    ]
    assert ext_calls == [
        [
            "zvfhmin",
            "vector_zvfhmin",
            "order=30 insn=0x42102557 rd=x10",
            "0x3e00 != 0x3e01",
        ],
        [
            "zvbb",
            "vector_zvbb",
            "order=24 insn=0x42202557 rd=x10",
            "0xfffffffff00a1030 != 0xfffffffff00a1031",
        ],
        [
            "zvbc-zvkned-zvkg",
            "vector_zvbc_zvkned_zvkg",
            "order=36 insn=0x42302557 rd=x10",
            "0x40a0789828c810f0 != 0x40a0789828c810f1",
        ],
        [
            "zvknhb",
            "vector_zvknhb",
            "order=56 insn=0x42402557 rd=x10",
            "0xffffffff84c9dd79 != 0xffffffff84c9dd78",
        ],
        [
            "zvfh-arith",
            "vector_zvfh_arith_fma",
            "order=25 insn=0x42502557 rd=x10",
            "0x4100 != 0x4101",
        ],
        [
            "zvfh-misc-red",
            "vector_zvfh_cmp_misc_red",
            "order=39 insn=0x42602557 rd=x10",
            "0x3e00 != 0x3e01",
        ],
        [
            "zvfh-widen",
            "vector_zvfh_widen",
            "order=26 insn=0x42702557 rd=x10",
            "0x40200000 != 0x40200001",
        ],
        [
            "zvfh-cvt",
            "vector_zvfh_cvt",
            "order=27 insn=0x42802557 rd=x10",
            "0x3c01 != 0x3c00",
        ],
    ]
    assert job["steps"].index(ext_replay) < job["steps"].index(ext_control)
    control_command = shlex.split(control["run"].replace("\\\n", ""))
    assert "timeout --kill-after=10s 600s" in control["run"], (
        "Vector result controls require the 600-second outer guard"
    )
    control_arguments = control_command[
        control_command.index("tests/test_testrig.py") + 1 :
    ]
    assert control_arguments[control_arguments.index("--startup-timeout") + 1] == "360"
    assert (
        control_arguments[control_arguments.index("--response-timeout") + 1] == "180"
    ), "Vector result controls need the 180-second response timeout"
    assert job["steps"].index(replay) < job["steps"].index(control)
    calls = [
        shlex.split(line)[1:]
        for line in control["run"].replace("\\\n", "").splitlines()
        if line.startswith("check_vector_result ")
    ]
    assert calls == [
        [
            "1",
            "vector_source_widths_integer",
            "order=17 insn=0x43002557 rd=x10",
            "0x8 != 0x9",
        ],
        [
            "state",
            "vector_state_results",
            "order=62 insn=0x42182557 rd=x10",
            "0x3 != 0x2",
        ],
        [
            "fractional-lmul",
            "vector_fractional_lmul",
            "order=14 insn=0x42902557 rd=x10",
            "0x9 != 0x8",
        ],
        [
            "base-fp",
            "vector_fp_results_flags",
            "order=10 insn=0x43102557 rd=x10",
            "0x40400000 != 0x40400001",
        ],
        [
            "fma",
            "vector_fma",
            "order=14 insn=0x43602557 rd=x10",
            "0xffffffffa8800000 != 0xffffffffa8800001",
        ],
        [
            "fp-compare",
            "vector_fp_compare",
            "order=15 insn=0x43882557 rd=x10",
            "0x1 != 0x0",
        ],
        [
            "fp-convert",
            "vector_fp_convert",
            "order=9 insn=0x43802557 rd=x10",
            "0x3 != 0x2",
        ],
        [
            "unit-stride",
            "vector_unit_stride",
            "order=109 insn=0x43a02557 rd=x10",
            "0x12345678 != 0x12345679",
        ],
        [
            "int-compare",
            "vector_int_compare",
            "order=21 insn=0x43902557 rd=x10",
            "0x0 != 0x1",
        ],
        [
            "strided",
            "vector_strided",
            "order=158 insn=0x43b02557 rd=x10",
            "0x24681356 != 0x24681357",
        ],
        [
            "indexed",
            "vector_indexed",
            "order=217 insn=0x43c02557 rd=x10",
            "0x31415926 != 0x31415927",
        ],
        [
            "fof",
            "vector_fof",
            "order=29 insn=0x43f02557 rd=x10",
            "0x13572468 != 0x13572469",
        ],
        [
            "int-widen-narrow",
            "vector_int_widen_narrow",
            "order=72 insn=0x42e02557 rd=x10",
            "0x1fe != 0x1ff",
        ],
        [
            "fixed-point",
            "vector_fixed_point",
            "order=49 insn=0x42f02557 rd=x10",
            "0x7f != 0x7e",
        ],
        [
            "fp-single",
            "vector_fp_single",
            "order=30 insn=0x42d02557 rd=x10",
            "0x40100000 != 0x40100001",
        ],
        [
            "whole-reg",
            "vector_whole_reg",
            "order=45 insn=0x42c02557 rd=x10",
            "0x135724689acebdf1 != 0x135724689acebdf0",
        ],
        [
            "fp-widen",
            "vector_fp_widen",
            "order=22 insn=0x42a02557 rd=x10",
            "0x400e000000000000 != 0x400e000000000001",
        ],
        [
            "permutes",
            "vector_permutes",
            "order=23 insn=0x42b02557 rd=x10",
            "0x2468ace0 != 0x2468ace1",
        ],
        [
            "reductions",
            "vector_reductions",
            "order=30 insn=0x43202557 rd=x10",
            "0x1234a00a != 0x1234a00b",
        ],
        [
            "carry-borrow",
            "vector_carry_borrow",
            "order=48 insn=0x43302557 rd=x10",
            "0x1234a00a != 0x1234a00b",
        ],
        [
            "mask-ops",
            "vector_mask_ops",
            "order=27 insn=0x43502557 rd=x10",
            "0xf884 != 0xf885",
        ],
        [
            "int-mul-add",
            "vector_int_mul_add",
            "order=52 insn=0x43702557 rd=x10",
            "0x10010010 != 0x10010011",
        ],
        [
            "int-vx-merge",
            "vector_int_vx_merge",
            "order=18 insn=0x43402557 rd=x10",
            "0x20020020 != 0x20020021",
        ],
    ]


def test_vector_workflow(tmp_path: Path) -> None:
    """Run the matrix-producing workflow step for every event."""
    workflow = load_workflow()
    events = _workflow_events(workflow)
    assert set(events) == {"push", "pull_request", "workflow_dispatch", "workflow_call"}
    assert events["workflow_call"]["inputs"]["campaign"] == {
        "type": "string",
        "required": True,
    }
    weekly = load_workflow(ROOT / ".github/workflows/rvv-weekly.yml")
    assert _workflow_events(weekly) == {"schedule": [{"cron": "17 3 * * 6"}]}
    assert weekly["jobs"]["vectors"] == {
        "uses": "./.github/workflows/ci.yml",
        "with": {"campaign": "complete"},
    }
    inputs = events["workflow_dispatch"]["inputs"]
    assert inputs["campaign"]["options"] == ["rotation", "complete"]
    assert inputs["slice"]["type"] == "string"
    jobs = workflow["jobs"]
    job = jobs["test-rvv"]
    assert set(job["needs"]) == {"build-docker", "build-sim-models"}
    assert job["if"] == (
        "${{ !cancelled() && needs.build-docker.result == 'success' && !inputs.toggle_coverage }}"
    )
    assert job["strategy"]["fail-fast"] is False
    # Main bounds its rotation. Both ways to request a complete campaign
    # leave eleven of the twenty runner slots available to other jobs.
    assert job["strategy"]["max-parallel"] == (
        "${{ github.event_name == 'push' && 7 || "
        "inputs.campaign == 'complete' && 9 || 256 }}"
    )
    assert "needs.build-docker.outputs.rvv_matrix" in job["strategy"]["matrix"]
    assert (
        jobs["build-docker"]["outputs"]["rvv_matrix"]
        == "${{ steps.rvv.outputs.matrix }}"
    )
    step = next(s for s in jobs["build-docker"]["steps"] if s.get("id") == "rvv")
    assert step["env"]["MAIN_RUN"] == "${{ needs.gate.outputs.main_run }}"
    assert step["env"]["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
    default = step["env"]["SLICES_PER_MAIN_RUN"]
    assert int(default) == ci.SLICES == 20
    run = next(s for s in job["steps"] if s.get("name") == "Run vector programs")
    setup = [s["timeout-minutes"] for s in job["steps"][: job["steps"].index(run)]]
    assert setup == [5, 2, 5, 30, 5]
    setup_minutes = sum(setup)
    assert ci.FORM_PLANS == {
        128: ci.ShardPlan(4, 93, 148),
        256: ci.ShardPlan(7, 92, 147),
        512: ci.ShardPlan(13, 97, 152),
    }
    assert ci.COMPLETE_PLANS == {
        128: ci.ShardPlan(7, 299, 354),
        256: ci.ShardPlan(11, 297, 352),
        512: ci.ShardPlan(27, 295, 350),
    }
    for event, campaign, part, count, per_run, mode, parts in [
        ("push", "rotation", "", "0", default, "forms", []),
        ("push", "rotation", "", "7", "20", "forms", []),
        ("push", "rotation", "", "", "20", "forms", []),
        ("push", "rotation", "", "7", "1", "slice", ["7"]),
        ("push", "rotation", "", "0", "1", "slice", ["0"]),
        ("push", "rotation", "", "", "1", "slice", ["19"]),
        ("push", "rotation", "", "6", "3", "slice", ["18", "19", "0"]),
        ("pull_request", "rotation", "", "", default, "slice", ["4"]),
        ("workflow_dispatch", "rotation", "", "", default, "slice", ["19"]),
        ("workflow_dispatch", "rotation", "0", "", default, "slice", ["0"]),
        ("workflow_dispatch", "rotation", "19", "", default, "slice", ["19"]),
        ("workflow_dispatch", "complete", "", "", default, "complete", []),
        ("schedule", "complete", "", "", default, "complete", []),
    ]:
        output = tmp_path / "outputs"
        output.write_text("")
        subprocess.run(
            ["bash", "-eu", "-c", step["run"]],
            cwd=ROOT,
            check=True,
            env={
                **os.environ,
                "GITHUB_OUTPUT": str(output),
                "GITHUB_RUN_NUMBER": "59",
                "GITHUB_EVENT_NAME": event,
                "MAIN_RUN": count,
                "PR_NUMBER": "424" if event == "pull_request" else "",
                "SLICES_PER_MAIN_RUN": per_run,
                "SLICE": part,
                "CAMPAIGN": campaign,
            },
        )
        key, data = output.read_text().strip().split("=", 1)
        assert key == "matrix"
        rows = json.loads(data)["include"]
        if event == "pull_request":
            assert [r for r in rows if r["mode"] == "crypto"] == [
                {"vlen": v, "mode": "crypto", "part": "all"} for v in (512, 256, 128)
            ]
            rows = [r for r in rows if r["mode"] != "crypto"]
        assert {r["mode"] for r in rows} == {mode}
        plans = ci.COMPLETE_PLANS if mode == "complete" else ci.FORM_PLANS
        if mode == "slice":
            assert [(r["part"], r["vlen"]) for r in rows] == [
                (p, v) for v in (512, 256, 128) for p in parts
            ]
        else:
            widths = {vlen: plan.shards for vlen, plan in plans.items()}
            assert Counter(r["vlen"] for r in rows) == widths
            for vlen, n in widths.items():
                assert {r["part"] for r in rows if r["vlen"] == vlen} == {
                    f"{i}/{n}" for i in range(1, n + 1)
                }
        for row in rows:
            if mode != "slice":
                plan = plans[row["vlen"]]
                step_minutes = row["step_minutes"]
                job_minutes = row["job_minutes"]
                assert step_minutes == plan.deadline_minutes + 3
                assert job_minutes == plan.job_minutes
            else:
                assert "step_minutes" not in row and "job_minutes" not in row
                step_minutes, job_minutes = 100, 152
                assert ci.SLICE_SECONDS < step_minutes * 60
            assert job_minutes == setup_minutes + step_minutes + 5
            assert job_minutes <= 360
    assert 'tests/rvv_ci.py run "$VLEN" "$MODE" "$PART"' in run["run"]
    assert run["env"] == {
        "VLEN": "${{ matrix.vlen }}",
        "MODE": "${{ matrix.mode }}",
        "PART": "${{ matrix.part }}",
    }

    assert run["timeout-minutes"] == "${{ matrix.step_minutes || 100 }}"
    assert job["timeout-minutes"] == "${{ matrix.job_minutes || 152 }}"
    summarize, freeze, upload, verify, record = job["steps"][
        job["steps"].index(run) + 1 :
    ]
    assert summarize["if"] == f"${{{{ !cancelled(){NOT_REUSED} }}}}"
    # A reused shard publishes the archive of its earlier pass.
    assert freeze["if"] == verify["if"] == "${{ !cancelled() }}"
    assert record["uses"] == "./.github/actions/sim-record"
    assert all(not step.get("continue-on-error") for step in job["steps"])
    assert (
        sum("tests/rvv_ci.py run" in step.get("run", "") for step in job["steps"]) == 1
    )
    assert freeze["env"]["OUTCOME"] == "${{ steps.programs.outcome }}"
    assert (
        freeze["env"]["ARCHIVE"]
        == "rvv-v${{ matrix.vlen }}-${{ strategy.job-index }}.zip"
    )
    assert upload["if"] == "${{ !cancelled() && steps.results.outcome == 'success' }}"
    assert upload["uses"] == "./.github/actions/rvv-upload"
    assert upload["timeout-minutes"] == 10
    assert upload["with"]["path"] == "${{ steps.results.outputs.archive }}"
    assert upload["with"]["sha256"] == "${{ steps.results.outputs.sha256 }}"
    assert verify["env"] == {
        "EXPECTED": "${{ steps.results.outputs.sha256 }}",
        "ARTIFACT_ID": "${{ steps.upload.outputs.artifact-id }}",
        "DIGEST": "${{ steps.upload.outputs.artifact-digest }}",
    }
    assert "rvv-results/summary.md" in summarize["run"]
    assert summarize["env"]["OUTCOME"] == "${{ steps.programs.outcome }}"
    summary = tmp_path / "step-summary"
    subprocess.run(
        ["bash", "-eu", "-c", summarize["run"]],
        cwd=tmp_path,
        check=True,
        env={**os.environ, "OUTCOME": "failure", "GITHUB_STEP_SUMMARY": str(summary)},
    )
    assert "failure" in summary.read_text()
    assert (tmp_path / "rvv-results/summary.md").read_text() == summary.read_text()
    # Failure summaries are useful, but cannot satisfy a successful upload.
    assert (
        subprocess.run(
            ["bash", "-eu", "-c", summarize["run"]],
            cwd=tmp_path,
            env={
                **os.environ,
                "OUTCOME": "success",
                "GITHUB_STEP_SUMMARY": str(summary),
            },
        ).returncode
        != 0
    )
    assert any(
        s.get("uses") == "./.github/actions/load-image"
        and s.get("with")
        == {
            "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
            "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
        }
        for s in job["steps"]
    )
    assert any(
        s.get("uses") == "./.github/actions/submodules"
        and s["with"]["recursive"] == "sw/apps/riscv_tests/riscv-tests"
        for s in job["steps"]
    )
    report = jobs["rvv-campaign-report"]
    assert (
        "test-rvv" in report["needs"]
        and "inputs.campaign == 'complete'" in report["if"]
    )
    assert "github.event_name == 'workflow_dispatch'" in report["if"]
    assert "!cancelled()" in report["if"]
    assert any(
        s.get("with", {}).get("pattern") == "rvv-v*"
        and s["with"]["digest-mismatch"] == "error"
        for s in report["steps"]
    )
    assert any(
        "rvv-complete" in s.get("with", {}).get("name", "") for s in report["steps"]
    )
    assert any("--forms" in s.get("run", "") for s in report["steps"])


def test_campaign_report_image_lifetime() -> None:
    """A report queued after the last shard can still load the campaign's image."""
    jobs = load_workflow()["jobs"]
    report = jobs["rvv-campaign-report"]
    assert set(report["needs"]) == {"build-docker", "test-rvv"}
    (image,) = (
        s["with"]
        for s in jobs["build-docker"]["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact@")
        and s["with"]["name"] == "frost-docker-image"
    )
    (build,) = (
        s["with"]
        for s in jobs["build-docker"]["steps"]
        if s.get("uses", "").startswith("docker/build-push-action@")
        and s["with"].get("outputs", "").startswith("type=docker,")
    )
    # The build writes the tar; the job compresses it before the upload.
    assert f"{build['outputs']}.zst" == f"type=docker,dest={image['path']}"
    (shards,) = (
        s["with"]
        for s in jobs["test-rvv"]["steps"]
        if s.get("uses") == "./.github/actions/rvv-upload"
    )
    days = shards["retention-days"]
    assert days >= 14
    condition = "inputs.campaign == 'complete' && !inputs.toggle_coverage"
    assert image["retention-days"] == "${{ " + f"{condition} && {days} || 1" + " }}"
    (load_step,) = (
        s for s in report["steps"] if s.get("uses") == "./.github/actions/load-image"
    )
    assert load_step["with"] == {
        "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
        "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
    }
    assert report["permissions"]["actions"] == "read"
    (collector,) = (
        s for s in report["steps"] if "tests/rvv_ci.py collect" in s.get("run", "")
    )
    assert f"--image {build['tags']} run" in collector["run"]
    assert (
        collector["env"]["FROST_RVV_IMAGE_ID"]
        == "${{ needs.build-docker.outputs.tools_id }}"
    )


VECTOR_JOBS = {"build-docker", "test-rvv"}
CAMPAIGN_JOBS = VECTOR_JOBS | {"build-sim-models", "rvv-campaign-report"}
TOGGLE_JOBS = {
    "build-docker",
    "build-sim-models",
    "test-verilator",
    "coverage-report",
}
REGULAR_CI = VECTOR_JOBS | {
    "build-sim-models",
    "gate",
    "lint",
    "test-python",
    "test-axi-four-state",
    "test-required",
    "test-verilator",
    "test-pa-width",
    "test-rvy-hybrid",
    "test-rvy-off",
    "test-net10g",
    "test-arch-compliance",
    "test-riscv-tests",
    "test-riscv-benchmarks",
    "test-riscv-torture",
    "test-testrig",
    "coverage-report",
    "test-synthesis",
    "test-slang-frontend",
    "test-pa-synthesis-width",
    "test-formal",
    "test-native",
    "test-demo-image",
    "build-frost-linux-mmu",
    "linux-boot-qemu-mmu",
    "plan-configs",
}
RECURRING_CI = REGULAR_CI | {"test-testrig-vector"}
SECONDARY_JOBS = {
    "check-config-identity",
    "build-sim-models-secondary",
    "test-verilator-tier1",
    "test-testrig-tier1",
    "record-config-identity",
    "test-rvy-unit",
    "test-purecap-elab",
}


def job_condition(condition: str, context: dict[str, str]) -> bool:
    """Evaluate the job guard for an uncanceled workflow."""

    def compare(match: re.Match[str]) -> str:
        equal = context[match[1]].casefold() == match[3].casefold()
        return str(equal if match[2] == "==" else not equal).lower()

    expression = condition.removeprefix("${{").removesuffix("}}").strip()
    expression = re.sub(
        r"\b((?:github|inputs|needs)\.[\w.-]+)\s*(==|!=)\s*'([^']*)'",
        compare,
        expression,
    ).replace("!cancelled()", "true")
    expression = re.sub(
        r"(!?)\b(inputs\.\w+)\b",
        lambda match: str((context[match[2]] == "true") != bool(match[1])).lower(),
        expression,
    )
    assert re.fullmatch(r"(?:true|false|&&|\|\||[()\s])+", expression), condition
    result = subprocess.run(["bash", "-c", expression])
    assert result.returncode in (0, 1), condition
    return result.returncode == 0


def ci_job_scopes() -> list[
    tuple[str, dict[str, str | bool], tuple[str, ...], set[str]]
]:
    """List the dispatch scenarios and the complete job set each enables."""
    return [
        ("workflow_dispatch", {"campaign": "complete"}, (), CAMPAIGN_JOBS),
        (
            "workflow_dispatch",
            {"campaign": "complete", "reprove": True},
            (),
            CAMPAIGN_JOBS,
        ),
        ("workflow_dispatch", {"slice": "0", "reprove": True}, (), VECTOR_JOBS),
        (
            "workflow_dispatch",
            {"extended_cocotb": True},
            (),
            REGULAR_CI | {"test-cocotb-extended"},
        ),
        (
            "workflow_dispatch",
            {"extended_cocotb": True, "slice": "0"},
            (),
            VECTOR_JOBS,
        ),
        (
            "workflow_dispatch",
            {"extended_cocotb": True, "campaign": "complete"},
            (),
            CAMPAIGN_JOBS,
        ),
        (
            "workflow_dispatch",
            {"extended_cocotb": True, "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        ("workflow_dispatch", {"slice": "19"}, (), VECTOR_JOBS),
        (
            "schedule",
            {"campaign": "complete"},
            (),
            CAMPAIGN_JOBS | {"test-cocotb-extended"},
        ),
        ("workflow_dispatch", {}, (), REGULAR_CI),
        ("workflow_dispatch", {"reprove": True}, (), REGULAR_CI),
        ("workflow_dispatch", {"pa_width_sweep": True}, (), REGULAR_CI),
        (
            "workflow_dispatch",
            {"pa_width_sweep": True, "extended_cocotb": True, "service_captures": True},
            (),
            REGULAR_CI | {"test-cocotb-extended", "test-service-captures"},
        ),
        (
            "workflow_dispatch",
            {"pa_width_sweep": True, "slice": "0"},
            (),
            VECTOR_JOBS,
        ),
        (
            "workflow_dispatch",
            {
                "pa_width_sweep": True,
                "integer_corners": True,
                "extended_cocotb": True,
                "service_captures": True,
            },
            (),
            VECTOR_JOBS,
        ),
        (
            "workflow_dispatch",
            {"pa_width_sweep": True, "campaign": "complete"},
            (),
            CAMPAIGN_JOBS,
        ),
        (
            "workflow_dispatch",
            {"pa_width_sweep": True, "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        (
            "workflow_dispatch",
            {"aplic_msi_mutations": True},
            (),
            REGULAR_CI | {"test-aplic-msi-mutations"},
        ),
        (
            "workflow_dispatch",
            {"aplic_msi_mutations": True, "slice": "0"},
            (),
            VECTOR_JOBS,
        ),
        (
            "workflow_dispatch",
            {"aplic_msi_mutations": True, "campaign": "complete"},
            (),
            CAMPAIGN_JOBS,
        ),
        (
            "workflow_dispatch",
            {"aplic_msi_mutations": True, "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        (
            "workflow_dispatch",
            {"service_captures": True},
            (),
            REGULAR_CI | {"test-service-captures"},
        ),
        (
            "workflow_dispatch",
            {"service_captures": True, "slice": "0"},
            (),
            VECTOR_JOBS,
        ),
        (
            "workflow_dispatch",
            {"service_captures": True, "campaign": "complete"},
            (),
            CAMPAIGN_JOBS,
        ),
        (
            "workflow_dispatch",
            {"service_captures": True, "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        ("workflow_dispatch", {"toggle_coverage": False}, (), REGULAR_CI),
        ("workflow_dispatch", {"toggle_coverage": True}, (), TOGGLE_JOBS),
        (
            "workflow_dispatch",
            {"reprove": True, "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        ("workflow_dispatch", {"slice": "0", "toggle_coverage": True}, (), TOGGLE_JOBS),
        (
            "workflow_dispatch",
            {"campaign": "complete", "toggle_coverage": True},
            (),
            TOGGLE_JOBS,
        ),
        ("push", {}, (), REGULAR_CI),
        ("pull_request", {}, ("run-ci",), REGULAR_CI),
        ("pull_request", {}, ("documentation",), {"gate"}),
        ("pull_request", {}, ("run-ci", "documentation"), {"gate"}),
    ]


# A push whose head commit message contains the marker.
MARKED_PUSH = "push [no-rtl]"


@pytest.mark.parametrize(
    ("event", "inputs", "labels", "expected"),
    [*ci_job_scopes(), (MARKED_PUSH, {}, (), REGULAR_CI)],
)
def test_ci_job_scope(
    tmp_path: Path,
    event: str,
    inputs: dict[str, str | bool],
    labels: tuple[str, ...],
    expected: set[str],
) -> None:
    """Check which jobs the selector, guards and dependencies enable."""
    workflow = load_workflow()
    jobs = workflow["jobs"]
    assert set(jobs) == RECURRING_CI.union(
        {"check-no-rtl"},
        SECONDARY_JOBS,
        *(selected for _, _, _, selected in ci_job_scopes()),
    )
    marked = event == MARKED_PUSH
    event = event.split()[0]
    if expected == REGULAR_CI and event in ("push", "pull_request"):
        expected = RECURRING_CI
        if event == "push":
            expected = expected | {"rvv-campaign-report"}
        if marked:
            expected = expected | {"check-no-rtl"}
    needs = {}
    for name, job in jobs.items():
        deps = job.get("needs", [])
        needs[name] = [deps] if isinstance(deps, str) else deps

    context = {
        "github.event_name": event,
        "github.event.action": "labeled" if labels else "",
        "github.event.label.name": labels[-1] if labels else "",
        "contains(github.event.pull_request.labels.*.name, 'run-ci')": str(
            "run-ci" in labels
        ).lower(),
        "needs.gate.outputs.full": "",
        "needs.gate.outputs.no_rtl": "",
        "needs.gate.outputs.reuse": "",
        "needs.build-docker.outputs.verilator_matrix": "",
        "needs.build-docker.outputs.sim_matrix": "",
        "needs.plan-configs.outputs.tier1_active": "",
        "needs.plan-configs.outputs.tier1_identity_check": "",
        "needs.plan-configs.outputs.tier1_sim_matrix": "",
        "needs.plan-configs.outputs.tier1_unit_matrix": "",
        "needs.plan-configs.outputs.tier2_matrix": "",
        "needs.check-config-identity.outputs.run_programs": "",
        "needs.check-config-identity.outputs.identity_key": "",
    }
    dispatch_inputs = _workflow_events(workflow)["workflow_dispatch"]["inputs"]
    for key, spec in dispatch_inputs.items():
        value = (
            inputs.get(key, spec.get("default", ""))
            if event in ("workflow_dispatch", "schedule")
            else ""
        )
        context[f"inputs.{key}"] = (
            str(value).lower() if isinstance(value, bool) else value
        )
    group = workflow["concurrency"]["group"]
    _, toggle_group, vector_group, aperture_group = group.rsplit("${{", 3)
    toggle_guard, toggle_suffix = toggle_group.rsplit("&&", 1)
    vector_guard, vector_suffix = vector_group.rsplit("&& format", 1)
    aperture_guard, aperture_suffix = aperture_group.rsplit("&&", 1)
    assert toggle_suffix == " '-toggle' || '' }}"
    assert vector_suffix == "('-rvv-{0}', github.run_id) || '' }}"
    assert aperture_suffix == " '-pa-sweep' || '' }}"
    assert job_condition(toggle_guard, context) == (expected == TOGGLE_JOBS)
    assert job_condition(vector_guard, context) == (
        expected
        in (VECTOR_JOBS, CAMPAIGN_JOBS, CAMPAIGN_JOBS | {"test-cocotb-extended"})
    )
    aperture_sweep = event == "workflow_dispatch" and (
        "test-pa-width" in expected and inputs.get("pa_width_sweep") is True
    )
    assert job_condition(aperture_guard, context) == aperture_sweep
    enabled: set[str] = set()
    for name in TopologicalSorter(needs).static_order():
        guard = jobs[name].get("if", "")
        assert set(re.findall(r"\bneeds\.([\w-]+)\.", guard)) <= set(needs[name])
        # Without a status function, Actions requires successful needs.
        ready = "!cancelled()" in guard or enabled.issuperset(needs[name])
        runs = ready and (not guard or job_condition(guard, context))
        context[f"needs.{name}.result"] = "success" if runs else "skipped"
        if runs:
            enabled.add(name)
        if runs and name == "gate":
            step = next(s for s in jobs[name]["steps"] if s.get("id") == "select")
            env = {
                k: context[v.removeprefix("${{").removesuffix("}}").strip()]
                for k, v in step["env"].items()
            }
            output = tmp_path / "gate"
            subprocess.run(
                ["bash", "-eu", "-c", step["run"]],
                check=True,
                env={
                    **os.environ,
                    **env,
                    "FROST_REUSE_NO_RTL": str(marked).lower(),
                    "GITHUB_OUTPUT": str(output),
                },
            )
            outputs = dict(
                line.split("=", 1) for line in output.read_text().splitlines()
            )
            assert set(outputs) == {"full", "no_rtl"}
            for key, value in outputs.items():
                assert (
                    jobs[name]["outputs"][key]
                    == f"${{{{ steps.select.outputs.{key} }}}}"
                )
                context[f"needs.gate.outputs.{key}"] = value
            context["needs.gate.outputs.reuse"] = "true" if event == "push" else "false"
        if runs and name == "plan-configs":
            # Stage-0 pre-RVY registry has no enabled Tier-1 or Tier-2 profiles.
            context["needs.plan-configs.outputs.tier1_active"] = "false"
            context["needs.plan-configs.outputs.tier1_identity_check"] = "false"
            context["needs.plan-configs.outputs.tier1_sim_matrix"] = "{}"
            context["needs.plan-configs.outputs.tier1_unit_matrix"] = "{}"
            context["needs.plan-configs.outputs.tier2_matrix"] = "{}"
        if runs and name == "build-docker":
            steps = {s.get("id"): s for s in jobs[name]["steps"]}
            assert job_condition(steps["models"]["env"]["PA_WIDTH_SWEEP"], context) == (
                aperture_sweep
            )
            has_verilator = job_condition(steps["verilator"]["if"], context)
            assert has_verilator == ("test-verilator" in expected)
            assert job_condition(steps["extended-cocotb"]["if"], context) == (
                "test-cocotb-extended" in expected
            )
            assert job_condition(steps["rvv"]["if"], context) == (
                "test-rvv" in expected
            )
            if has_verilator:
                context["needs.build-docker.outputs.verilator_matrix"] = "planned"
            context["needs.build-docker.outputs.sim_matrix"] = (
                "models"
                if context["needs.gate.outputs.full"] == "true"
                or context["inputs.toggle_coverage"] == "true"
                or inputs.get("campaign") == "complete"
                else "{}"
            )
    assert enabled == expected


def test_rotation_and_manual_replay() -> None:
    """Every residue maps to the same one-based shard as its manual replay."""
    for run in range(37, 57):
        part = str(run % 20)
        assert ci.matrix("rotation", run, "") == ci.matrix("rotation", 1, part)
        assert ci.shard_options("slice", part) == [
            "--one-per-form",
            "--shard",
            f"{run % 20 + 1}/20",
        ]
    for invalid in ("-1", "20", "1/20", "oops"):
        with pytest.raises(ValueError, match="0 to 19"):
            ci.matrix("rotation", 1, invalid)
    with pytest.raises(ValueError, match="either"):
        ci.matrix("complete", 1, "0")

    for count in range(1, ci.SLICES):
        seen = []
        for run in range((ci.SLICES + count - 1) // count):
            rows = ci.matrix("rotation", run, "", count)
            parts = [int(row["part"]) for row in rows if row["vlen"] == 128]
            assert len(set(parts)) == count
            assert len(rows) == 3 * count
            seen.extend(parts)
        assert seen == [i % ci.SLICES for i in range(len(seen))]
        assert len(set(seen)) == ci.SLICES
    for count in (0, 21):
        with pytest.raises(ValueError, match="slices per run"):
            ci.matrix("rotation", 0, "", count)
    assert ci.matrix("rotation", 99, "19", 20) == ci.matrix("rotation", 0, "19")
    assert ci.shard_options("forms", "2/4") == [
        "--one-per-form",
        "--shard-profile",
        "tests/fixtures/rvv_ci_form_times.csv",
        "--shard",
        "2/4",
    ]
    assert ci.shard_options("complete", "2/7") == [
        "--shard-profile",
        "tests/fixtures/rvv_ci_complete_times.csv",
        "--shard",
        "2/7",
    ]


@pytest.mark.parametrize(
    ("width", "cycles", "selection"),
    [
        (
            128,
            98820969,
            "6ab7746f8fa9d94cd57156444349113058406b261118f5d1a822a8c041a8e128",
        ),
        (
            256,
            188369444,
            "c3b7f22750a568f210eb5e926c5d0f5606bca3b332f66493a7e56a022fa9d912",
        ),
        (
            512,
            340931108,
            "8e45b905fed277139b46852b83bde1017809053aadc7ba0d7c04f43344c32bd1",
        ),
    ],
)
def test_ci_profile_matches_form_selection(
    width: int, cycles: int, selection: str
) -> None:
    """The cycle calibration and rotation cover the same pinned splits."""
    profile = (ROOT / ci.CYCLE_PROFILE).read_bytes()
    source = {
        r["name"]: int(r["source_weight"])
        for r in csv.DictReader(profile.decode().splitlines())
        if int(r["vlen"]) == width and r["form_weight"]
    }
    measured = suite.calibrated_shard_weights(source, width, profile, one=True)
    parts = [ci.rotation_names(width, str(index)) for index in range(ci.SLICES)]
    assert all(parts)
    assert sorted(name for part in parts for name in part) == sorted(source)
    assert len(measured) == ci.FORMS_PER_WIDTH
    assert suite.selection_sha256(list(measured), width) == selection
    assert sum(measured.values()) == cycles


@pytest.mark.parametrize(
    ("width", "build_s", "prepare_s", "observed_ms"),
    [
        (128, 260, 211, (9915725, 8983246)),
        (256, 307, 271, (13790551, 13881138)),
        (512, 382, 368, (30544770, 11089889)),
    ],
)
def test_main_shards_fit_measured_time(
    tmp_path: Path,
    width: int,
    build_s: int,
    prepare_s: int,
    observed_ms: tuple[int, int],
) -> None:
    """Each actual partition must fit with model build and guest preparation."""
    with (ROOT / ci.CYCLE_PROFILE).open() as stream:
        names = sorted(
            r["name"]
            for r in csv.DictReader(stream)
            if int(r["vlen"]) == width and r["form_weight"]
        )
    profile = (ROOT / ci.FORM_PROFILE).read_bytes()
    rows = [
        r
        for r in csv.DictReader(profile.decode().splitlines())
        if int(r["vlen"]) == width
    ]
    assert sorted(r["name"] for r in rows) == names
    assert len(names) == ci.FORMS_PER_WIDTH
    assert (
        tuple(sum(int(r[k] or 0) for r in rows) for k in ("main_ms", "complete_ms"))
        == observed_ms
    )
    observed = {
        r["name"]: max(int(r["main_ms"] or 0), int(r["complete_ms"] or 0)) for r in rows
    }
    weights = suite.shard_weights(tmp_path, names, width, profile, one=True)
    assert weights == observed
    plan = ci.FORM_PLANS[width]
    setup_ms = 1000 * (build_s + prepare_s)
    batches = [
        suite.select_shard(weights, i, plan.shards) for i in range(1, plan.shards + 1)
    ]
    peak_ms = assert_shards_fit(width, observed, plan, setup_ms, batches)
    target_ms = 54 * 60_000
    assert peak_ms < target_ms
    assert sum(observed.values()) >= (plan.shards - 1) * (target_ms - setup_ms)


@pytest.mark.parametrize(
    ("width", "build_s", "prep_ms", "prep_cases", "program_ms", "selection"),
    [
        (
            128,
            260,
            208301,
            503,
            66303485,
            "051541ae0f7ae4fc93f525f0ae1c0be23cbf6d506b865f17b738837ae70eccee",
        ),
        (
            256,
            307,
            268254,
            252,
            102086469,
            "26baf6c6390925c9c3ec41c8bf004f047576fc314ec33644bddfa5a098f133b3",
        ),
        (
            512,
            324,
            453403,
            95,
            241393410,
            "62aad417c473b3d211f21fdab91551dfc47a0c4d38a330de6f36de163b832b43",
        ),
    ],
)
def test_complete_shards_fit_measured_time(
    tmp_path: Path,
    width: int,
    build_s: int,
    prep_ms: int,
    prep_cases: int,
    program_ms: int,
    selection: str,
) -> None:
    """Partition every verified campaign case once within the execution and job limits."""
    profile = (ROOT / ci.COMPLETE_PROFILE).read_bytes()
    rows = [
        r
        for r in csv.DictReader(profile.decode().splitlines())
        if int(r["vlen"]) == width
    ]
    names = [r["name"] for r in rows]
    assert len(names) == len(set(names)) == ci.PROGRAMS_PER_WIDTH
    assert suite.selection_sha256(names, width) == selection
    assert all(not r["main_ms"] for r in rows)
    observed = {r["name"]: int(r["complete_ms"]) for r in rows}
    assert min(observed.values()) > 0 and sum(observed.values()) == program_ms
    weights = suite.shard_weights(tmp_path, names, width, profile)
    assert weights == observed
    plan = ci.COMPLETE_PLANS[width]
    batches = [
        suite.select_shard(weights, i, plan.shards) for i in range(1, plan.shards + 1)
    ]

    # The slowest measured preparation also had the highest cost per guest.
    def setup_ms(largest: int) -> int:
        guests = max(largest, prep_cases)
        prepare_s = ceil(prep_ms * guests / (1000 * prep_cases)) + 2
        return 1000 * (build_s + prepare_s)

    peak_ms = assert_shards_fit(
        width, observed, plan, setup_ms(max(map(len, batches))), batches
    )
    target_ms = 180 * 60_000
    assert peak_ms < target_ms
    # Even a perfectly balanced layout with one fewer job needs at
    # least this many guests in its largest batch. Apply that layout's
    # preparation allowance before checking the mean execution cost.
    fewer = plan.shards - 1
    min_batch = ceil(len(names) / fewer)
    mean_if_fewer_ms = setup_ms(min_batch) + program_ms / fewer
    job_overhead_minutes = plan.job_minutes - plan.deadline_minutes
    assert (
        mean_if_fewer_ms >= target_ms
        or ceil(1.8 * mean_if_fewer_ms / 60_000) + job_overhead_minutes > 360
    )


def assert_shards_fit(
    width: int,
    observed: dict[str, int],
    plan: ci.ShardPlan,
    setup_ms: int,
    batches: list[list[str]],
) -> int:
    """Check each assigned batch against its measured cost and return the peak."""
    seen = []
    peak_ms = 0
    for index, batch in enumerate(batches, 1):
        assert batch
        seen.extend(batch)
        inner_ms = sum(observed[n] for n in batch) + setup_ms
        assert 5 * inner_ms < 3 * plan.deadline_minutes * 60_000, (
            width,
            index,
            inner_ms,
        )
        peak_ms = max(peak_ms, inner_ms)
    assert sorted(seen) == sorted(observed)
    assert plan.deadline_minutes == ceil(1.8 * peak_ms / 60_000)
    return peak_ms


def result(name: str) -> dict:
    """Return the fields a successfully executed program contributes."""
    return {
        "name": name,
        "vlen": 128,
        "simulator": "native",
        "verdict": "PASS",
        "image_sha256": "a" * 64,
        "cycles": 91,
        "wall_seconds": 0.1,
        "assertions_armed": True,
    }


def test_shard_failures_and_reproduction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a zero process exit needs actual results for every selected split."""
    names = ["vadd_vv-7", "vsub_vx-2"]
    assert ci.check_rows([], [], 128)[2]
    assert ci.check_rows(names, [], 128)[2]
    assert ci.check_rows(names, [result(names[0])] * 2, 128)[2]
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "rvv-42")

    def simulate(command: list[str], deadline: float, transcript: object) -> int:
        if "--build-sim" in command:
            path = Path(command[command.index("--build-sim") + 1])
            path.parent.mkdir()
            Path(f"{path}.json").write_text("{}")
        else:
            assert "--prebuilt-sim" in command and "--one-per-form" in command
            assert command[command.index("--shard") + 1] == "1/20"
            workdir = Path(command[command.index("--workdir") + 1])
            (workdir / "Makefrag").write_text("tests =\n" + "\n".join(names))
            (workdir / "selection.json").write_text('{"selection_count":669}')
            log = workdir / "images" / names[1] / "native.log"
            log.parent.mkdir(parents=True)
            log.write_text("partial UART output\n")
            rows = [
                result(names[0]),
                {
                    **result(names[1]),
                    "assertions_armed": False,
                    "message": f"assertions disarmed ({log})",
                },
            ]
            dest = Path(command[command.index("--results-jsonl") + 1])
            dest.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return 0

    monkeypatch.setattr(ci, "run_until", simulate)
    assert ci.run_shard(128, "slice", "0", tmp_path, None) == 1
    summary = (tmp_path / "summary.md").read_text()
    assert "VLEN 128, slice 0" in summary and "2 selected, 2 ran, 1 failed" in summary
    assert "FROST_DDR_MODEL_SEED=rvv-42 ./scripts/frost.py run" in summary
    assert "--vlen 128 --test vsub_vx-2" in summary
    assert "assertions disarmed" in summary
    assert (tmp_path / "failures/vsub_vx-2.log").read_text() == "partial UART output\n"
    assert ci.read_rows(tmp_path / "results.jsonl")[1]["message"] == (
        "assertions disarmed (failures/vsub_vx-2.log)"
    )


@pytest.mark.parametrize(
    ("mode", "part", "total"),
    [("slice", "0", 669), ("forms", "1/4", 669), ("complete", "1/7", 3036)],
)
def test_shard_requires_full_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, part: str, total: int
) -> None:
    """All passes in a shard still require the full selection at that width."""
    selection = {"selection_count": total}
    monkeypatch.setattr(ci, "rotation_names", lambda width, part: ["vadd_vv-0"])
    suffix = ""
    model = tmp_path / "model"
    model.write_bytes(b"model")
    Path(f"{model}.json").write_text(
        json.dumps({"sha256": rvv_simulator.file_sha256(model)})
    )
    monkeypatch.setattr(ci.time, "monotonic", lambda: 123.0)
    seconds = {"forms": 93 * 60, "complete": 299 * 60, "slice": 90 * 60}[mode]

    output = tmp_path / "rvv-results"

    def simulate(command: list[str], deadline: float, transcript: TextIO) -> int:
        print("running vector shard", file=transcript)
        assert deadline == 123.0 + seconds
        if mode == "slice":
            assert "--cycle-profile" not in command and "--shard-profile" not in command
        else:
            profile = ci.FORM_PROFILE if mode == "forms" else ci.COMPLETE_PROFILE
            assert Path(command[command.index("--shard-profile") + 1]) == ROOT / profile
        work = Path(command[command.index("--workdir") + 1])
        (work / "Makefrag").write_text("tests =\nvadd_vv-0\n")
        (work / "selection.json").write_text(json.dumps(selection))
        (output / "results.jsonl").write_text(
            json.dumps(result("vadd_vv-0")) + "\n" + suffix
        )
        return 0

    monkeypatch.setattr(ci, "run_until", simulate)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rvv_ci.py", "run", "128", mode, part, "--prebuilt-sim", str(model)],
    )
    assert ci.main() == 0
    ci.verify_results(output, 128, mode, part)
    model.write_bytes(b"changed")
    with pytest.raises(ValueError, match="executable digest"):
        ci.run_shard(128, mode, part, output, model)
    assert not (output / "manifest.json").exists()
    model.write_bytes(b"model")
    if mode == "slice":
        monkeypatch.setattr(
            ci, "rotation_names", lambda width, part: ["vadd_vv-0", "missing"]
        )
        assert ci.run_shard(128, mode, part, output, model) == 1
    selection["selection_count"] -= 1
    assert ci.run_shard(128, mode, part, output, model) == 1
    summary = (output / "summary.md").read_text()
    assert f"Expected {total} programs before sharding, found {total - 1}" in summary
    selection["selection_count"] = total
    suffix = '{"name":'
    assert ci.run_shard(128, mode, part, output, model) == 1
    summary = (output / "summary.md").read_text()
    assert "1 selected, 1 ran" in summary and "results.jsonl:2:" in summary
    assert (output / "results.jsonl").read_text().endswith(suffix)


def test_shard_deadline_keeps_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled subprocess leaves its output, completed rows and a failed summary."""
    model = tmp_path / "model"
    model.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, time\n"
        f"with open({str(tmp_path / 'active')!r}, 'w') as lock:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    print('UART before stall', flush=True)\n"
        "    time.sleep(120)\n"
    )
    model.chmod(0o755)
    Path(f"{model}.json").write_text("{}")
    driver = tmp_path / "stall.py"
    completed = json.dumps(result("vadd_vv-0")) + "\n"
    driver.write_text(
        textwrap.dedent(f"""\
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from rvv_simulator import IMAGE_FILES, VectorSimulator

        work = Path(sys.argv[sys.argv.index("--workdir") + 1])
        out = Path(sys.argv[sys.argv.index("--results-jsonl") + 1])
        (work / "Makefrag").write_text("tests =\\nvadd_vv-0\\nvsub_vv-0\\n")
        (work / "selection.json").write_text('{{"selection_count":669}}')
        out.write_text({completed!r})
        image = work / "images/vsub_vv-0"
        image.mkdir(parents=True)
        for name in IMAGE_FILES:
            (image / name).touch()
        sim = VectorSimulator("native", 128, 4096, 100)
        sim.binary = Path(sys.argv[sys.argv.index("--prebuilt-sim") + 1])
        print("running vsub_vv-0", flush=True)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(sim.run, image).result()
        """)
    )
    monkeypatch.setattr(ci, "SUITE", str(driver))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "tests"))
    wait = subprocess.Popen.wait
    limits: list[float | None] = []

    def expire_after_uart(
        process: subprocess.Popen[bytes], timeout: float | None = None
    ) -> int:
        argv = process.args
        if limits or not isinstance(argv, list) or str(driver) not in argv:
            return wait(process, timeout=timeout)
        log = Path(argv[argv.index("--workdir") + 1]) / ("images/vsub_vv-0/native.log")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and process.poll() is None:
            if log.is_file() and "UART before stall\n" in log.read_text():
                limits.append(timeout)
                raise subprocess.TimeoutExpired(argv, timeout or 0)
            time.sleep(0.01)
        pytest.fail("stalled model did not emit its UART output")

    # The shard's clock moves a second each time it is read.
    ticks = itertools.count()
    monkeypatch.setattr(ci, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(subprocess.Popen, "wait", expire_after_uart)
    assert ci.run_shard(128, "slice", "0", tmp_path, model) == 1
    # The suite's limit is what is left of the shard's one budget.
    (limit,) = limits
    assert limit is not None and ci.SLICE_SECONDS - 60 < limit < ci.SLICE_SECONDS
    summary = (tmp_path / "summary.md").read_text()
    assert f"{ci.SLICE_SECONDS}-second deadline" in summary
    assert "2 selected, 1 ran, 1 failed" in summary
    assert "--test vsub_vv-0" in summary
    assert "running vsub_vv-0" in (tmp_path / "shard.log").read_text()
    assert (tmp_path / "failures/vsub_vv-0.log").read_text() == "UART before stall\n"
    assert [r["name"] for r in ci.read_rows(tmp_path / "results.jsonl")] == [
        "vadd_vv-0"
    ]
    assert (tmp_path / "active").is_file()
    subprocess.run(["flock", "-w", "30", str(tmp_path / "active"), "true"], check=True)


@suite.needs_suite
def test_campaign_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The complete union includes all checked models and rejects lost evidence."""
    monkeypatch.setattr(ci, "COMPLETE_PLANS", {128: ci.ShardPlan(2, 297, 335)})
    monkeypatch.setattr(ci, "PROGRAMS_PER_WIDTH", 2)
    names = ["vadd_vv-7", "vsub_vx-2"]
    profile = tmp_path / "complete.csv"
    profile.write_text("vlen,name\n" + "".join(f"128,{name}\n" for name in names))
    monkeypatch.setattr(ci, "COMPLETE_PROFILE", profile)
    monkeypatch.setattr(ci, "FORM_PROFILE", profile)
    monkeypatch.setattr(ci, "FORMS_PER_WIDTH", 2)
    monkeypatch.setattr(ci, "EXTRA_FP_PER_WIDTH", 0)
    manifest = {
        "sources": rvv_simulator.native_source_identity(os.environ.copy()),
        "settings": rvv_simulator.VectorSimulator(
            "native", 128, suite.DEFAULT_DDR_BYTES, 1
        ).model_settings,
        "sha256": "b" * 64,
    }
    for i, name in enumerate(names):
        shard = tmp_path / f"rvv-v128-{i}.zip"
        shard.mkdir()
        row = {
            **result(name),
            "selection_sha256": suite.selection_sha256(names, 128),
            "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
        }
        (shard / "results.jsonl").write_text(json.dumps(row) + "\n")
        (shard / "selected.txt").write_text(name + "\n")
        (shard / "simulator.json").write_text(json.dumps(manifest))
        (shard / "shard.log").write_text("suite transcript")
        (shard / "summary.md").write_text("summary")

    def write_manifests(mode: str) -> None:
        for i in range(len(names)):
            folder = tmp_path / f"rvv-v128-{i}.zip"
            (folder / "manifest.json").write_text(
                json.dumps(ci.result_manifest(folder, 128, mode, f"{i + 1}/2"))
            )

    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "rvv-1")
    write_manifests("complete")
    out = tmp_path / "out"
    assert ci.collect(tmp_path, out) == 0
    # A shared executable can serve another seed, but its results cannot.
    with monkeypatch.context() as patch:
        patch.setenv("FROST_DDR_MODEL_SEED", "rvv-2")
        assert ci.collect(tmp_path, out) == 1
        assert "result manifest differs" in (out / "summary.md").read_text()
    monkeypatch.setattr(ci, "FORM_PLANS", ci.COMPLETE_PLANS)
    monkeypatch.setattr(ci, "FORMS_PER_WIDTH", 2)
    assert ci.collect(tmp_path, out, forms=True) == 1

    write_manifests("forms")
    assert ci.collect(tmp_path, out, forms=True) == 0
    monkeypatch.setattr(ci, "FORMS_PER_WIDTH", 3)
    assert ci.collect(tmp_path, tmp_path / "short", forms=True) == 1
    proof = json.loads((out / "evidence.json").read_text())
    assert proof["widths"][0]["ran"] == 2 and proof["widths"][0]["passed"]
    assert (
        "All 2 programs passed with assertions armed"
        in (out / "summary.md").read_text()
    )
    assert set(proof["tools"]) == {"generator", "merger", "pspike"}
    write_manifests("complete")
    assert ci.collect(tmp_path, out, "failure") == 1
    assert json.loads((out / "evidence.json").read_text())["passed"] is False
    (shard / "shard.log").write_text("altered")
    assert ci.collect(tmp_path, out) == 1
    assert "result manifest differs" in (out / "summary.md").read_text()
    (shard / "shard.log").write_text("suite transcript")
    (shard / "manifest.json").write_text(
        json.dumps(ci.result_manifest(shard, 128, "complete", "1/2"))
    )
    assert ci.collect(tmp_path, out) == 1
    assert "duplicate or unexpected shard" in (out / "summary.md").read_text()
    (shard / "simulator.json").write_text(json.dumps({**manifest, "sources": {}}))
    assert ci.collect(tmp_path, out) == 1
    assert "identity differs" in (out / "summary.md").read_text()
    assert not (out / "v128.jsonl").exists()
    (shard / "simulator.json").write_text(json.dumps({**manifest, "sha256": 17}))
    assert ci.collect(tmp_path, out) == 1
    shard.rename(tmp_path / "missing")
    assert ci.collect(tmp_path, out) == 1
    assert "expected 2 shards, found 1" in (out / "summary.md").read_text()


@pytest.mark.parametrize(
    ("mode", "part", "other_part"), [("forms", "6/7", "5/7"), ("crypto", "all", "0")]
)
def test_package_requires_the_original_manifest_and_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    part: str,
    other_part: str,
) -> None:
    """A successful shard must retain exactly the validated inputs to upload."""
    results = tmp_path / "rvv-results"
    results.mkdir()
    archive = tmp_path / "rvv-v256-9.zip"
    for name in (
        "summary.md",
        "shard.log",
        "simulator.json",
        "selected.txt",
        "results.jsonl",
    ):
        (results / name).write_text(name)
    manifest = results / "manifest.json"

    def pack() -> str:
        return ci.package(results, archive, 256, mode, part, "success")

    with pytest.raises(FileNotFoundError):
        pack()
    manifest.write_text(json.dumps(ci.result_manifest(results, 256, mode, other_part)))
    with pytest.raises(ValueError, match="manifest differs"):
        pack()
    manifest.write_text(json.dumps(ci.result_manifest(results, 256, mode, part)))
    for name in ci.RESULT_FILES:
        file = results / name
        file.unlink()
        with pytest.raises(ValueError, match="missing"):
            pack()
        file.write_text("changed")
        with pytest.raises(ValueError, match="manifest differs"):
            pack()
        file.write_text(name)
    extra = results / "unrelated"
    extra.touch()
    with pytest.raises(ValueError, match="unexpected"):
        pack()
    extra.unlink()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rvv_ci.py", "package", "256", mode, part, "success", str(archive)],
    )
    assert ci.main() == 0
    assert (
        capsys.readouterr().out.strip()
        == hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == ci.RESULT_FILES | {"manifest.json"}
        for file in results.iterdir():
            assert file.read_bytes() == bundle.read(file.name)
    archive.unlink()
    manifest.unlink()
    (results / "selected.txt").unlink()
    (results / "failures").mkdir()
    (results / "failures/crash.log").write_text("diagnostic")
    ci.package(results, archive, 256, mode, part, "failure")
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read("failures/crash.log") == b"diagnostic"
        assert "manifest.json" not in bundle.namelist()


def test_integer_corner_workflow_packages_verified_results(tmp_path: Path) -> None:
    """Run manifest creation and packaging for a successful corner shard."""
    workflow = load_workflow()
    steps = {
        s["id"]: s["run"]
        for s in workflow["jobs"]["test-rvv"]["steps"]
        if "id" in s and "run" in s
    }
    record_manifest = next(
        line.strip()
        for line in steps["programs"].splitlines()
        if line.strip().startswith("python3 tests/rvv_ci.py manifest ")
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/rvv_ci.py").symlink_to(ROOT / "tests/rvv_ci.py")
    results = tmp_path / "rvv-results"
    results.mkdir()
    for name in ci.RESULT_FILES:
        (results / name).write_text(name)
    archive = tmp_path / "rvv-v256-0.zip"
    github_output = tmp_path / "output"
    env = {
        **os.environ,
        "VLEN": "256",
        "MODE": "corners",
        "PART": "averaging-subtract",
        "OUTCOME": "success",
        "ARCHIVE": archive.name,
        "RUN": "true",
        "GITHUB_OUTPUT": str(github_output),
    }
    for command in (record_manifest, steps["results"]):
        subprocess.run(
            ["bash", "-eu", "-c", command], cwd=tmp_path, env=env, check=True
        )

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert github_output.read_text().splitlines() == [
        f"sha256={digest}",
        f"archive={archive.name}",
    ]
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == ci.RESULT_FILES | {"manifest.json"}
        manifest = json.loads(bundle.read("manifest.json"))
        assert (manifest["vlen"], manifest["mode"], manifest["part"]) == (
            256,
            "corners",
            "averaging-subtract",
        )
        assert manifest["files"] == {
            name: hashlib.sha256(bundle.read(name)).hexdigest()
            for name in ci.RESULT_FILES
        }

    # A reused shard has no results, only the archive of its earlier pass.
    shutil.rmtree(results)
    published = github_output.read_text()
    github_output.write_text("")
    subprocess.run(
        ["bash", "-eu", "-c", steps["results"]],
        cwd=tmp_path,
        env={**env, "OUTCOME": "skipped", "RUN": "false"},
        check=True,
    )
    assert github_output.read_text() == published


def test_upload_requires_id_and_digest() -> None:
    """Execute the workflow's check, including absent and mismatched outputs."""
    workflow = load_workflow()
    (verify,) = (
        step["run"]
        for step in workflow["jobs"]["test-rvv"]["steps"]
        if step.get("name") == "Require the uploaded shard and its digest"
    )
    for expected, digest, identifier, ok in (
        ("a" * 64, "a" * 64, "9", True),
        ("a" * 64, "b" * 64, "9", False),
        ("a" * 64, "", "9", False),
        ("", "", "9", False),
        ("abc", "abc", "9", False),
        ("a" * 64, "a" * 64, "", False),
        ("a" * 64, "a" * 64, "0", False),
    ):
        result = subprocess.run(
            ["bash", "-e", "-c", verify],
            env={"EXPECTED": expected, "DIGEST": digest, "ARTIFACT_ID": identifier},
        )
        assert (result.returncode == 0) == ok


@pytest.mark.parametrize(
    ("message", "behavior", "attempts", "ok"),
    [
        (
            "Failed to CreateArtifact: Unable to make request: ECONNRESET",
            "recover",
            2,
            True,
        ),
        (
            "Unable to make request: ETIMEDOUT%0AIf you are using self-hosted runners",
            "recover",
            2,
            True,
        ),
        (
            "Failed to FinalizeArtifact: Failed to make request after 5 attempts: Failed request: (503) Service Unavailable",
            "recover",
            2,
            True,
        ),
        (
            "Failed to CreateArtifact: Unable to make request: ECONNRESET",
            "exhaust",
            2,
            False,
        ),
        (
            "Failed to CreateArtifact: Unable to make request: ECONNRESET",
            "mutate",
            1,
            False,
        ),
        (
            "Failed to CreateArtifact: artifact storage quota has been hit",
            "recover",
            1,
            False,
        ),
        ("Failed request: (403) Forbidden", "recover", 1, False),
        ("Unexpected error ECONNRESET", "recover", 1, False),
        ("No files were found", "recover", 1, False),
    ],
)
def test_vector_upload_retry(
    tmp_path: Path, message: str, behavior: str, attempts: int, ok: bool
) -> None:
    """Drive the real action with a stub for just the upload-artifact child."""
    action = ROOT / ".github/actions/rvv-upload/index.js"
    client = tmp_path / "client.js"
    client.write_text("""
const fs = require('node:fs')
const env = process.env
if (env.INPUT_NAME !== 'rvv-v256-9.zip' || env.INPUT_ARCHIVE !== 'false' ||
    env.INPUT_OVERWRITE !== 'true' || env['INPUT_RETENTION-DAYS'] !== '14' ||
    env['INPUT_IF-NO-FILES-FOUND'] !== 'error') process.exit(2)
const first = !fs.existsSync('attempts')
fs.appendFileSync('attempts', fs.readFileSync(env.INPUT_PATH))
if (first || env.BEHAVIOR === 'exhaust') {
  if (env.BEHAVIOR === 'mutate') fs.writeFileSync(env.INPUT_PATH, 'changed')
  fs.appendFileSync(env.GITHUB_OUTPUT, 'failed output')
  console.log('::error::' + env.FAILURE)
  process.exitCode = 1
} else {
  fs.appendFileSync(env.GITHUB_OUTPUT, 'success')
}
""")
    archive = tmp_path / "rvv-v256-9.zip"
    archive.write_bytes(b"fixed")
    output = tmp_path / "output"
    command = """
global.setTimeout = fn => fn()
const child = require('node:child_process')
const spawn = child.spawnSync
child.spawnSync = (cmd, args, opts) => {
  require('node:assert/strict').equal(opts.timeout, 140000)
  return spawn(cmd, args, opts)
}
require(process.argv[1]).upload(process.argv[2], process.cwd())
  .catch(error => { console.error(error.message); process.exitCode = 1 })
"""
    process = subprocess.run(
        ["node", "-e", command, str(action), str(client)],
        cwd=tmp_path,
        env={
            **os.environ,
            "INPUT_PATH": str(archive),
            "INPUT_SHA256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "INPUT_RETENTION-DAYS": "14",
            "GITHUB_OUTPUT": str(output),
            "BEHAVIOR": behavior,
            "FAILURE": message,
        },
    )
    assert (process.returncode == 0) == ok
    assert (tmp_path / "attempts").read_bytes() == b"fixed" * attempts
    if ok:
        assert output.read_text() == "success"
    else:
        assert not output.exists()


def test_weekly_split_union(tmp_path: Path) -> None:
    """One scheduled invocation covers every (VLEN, split) exactly once."""
    profile = (ROOT / ci.COMPLETE_PROFILE).read_bytes()
    digest = hashlib.sha256(profile).hexdigest()
    push_digest = hashlib.sha256((ROOT / ci.FORM_PROFILE).read_bytes()).hexdigest()
    rows = ci.matrix("complete", 0, "")
    seen: Counter[tuple[int, str]] = Counter()
    for vlen in (128, 256, 512):
        names = ci.profile_names(ci.COMPLETE_PROFILE, vlen)
        push = ci.profile_names(ci.FORM_PROFILE, vlen)
        assert sorted(push) == suite.one_per_form(sorted(names), vlen)
        push_rows = [{"name": n, "profile_sha256": push_digest} for n in push]
        assert ci.check_campaign(push_rows, vlen) == 0
        weights = suite.shard_weights(tmp_path, sorted(names), vlen, profile)
        runs: list[dict] = []
        for row in rows:
            if row["vlen"] != vlen:
                continue
            opts = ci.shard_options(row["mode"], row["part"])
            assert opts[:3] == ["--shard-profile", str(ci.COMPLETE_PROFILE), "--shard"]
            batch = suite.select_shard(weights, *suite.parse_shard(opts[3]))
            assert batch
            runs.extend({"name": n, "profile_sha256": digest} for n in batch)
            seen.update((vlen, n) for n in batch)
        assert ci.check_campaign(runs, vlen) == 1161
        assert sum(suite.instruction_class(n) == "float" for n in push) == 101
        # Substitute one omitted FP split while keeping the count and width.
        victim = next(
            row
            for row in runs
            if row["name"] not in push
            and suite.instruction_class(row["name"]) == "float"
        )
        with pytest.raises(ValueError, match="wrong complete profile"):
            ci.check_campaign(
                [*runs[:-1], {**runs[-1], "profile_sha256": "a" * 64}], vlen
            )
        victim["name"] = "vfadd_vv-99999"
        with pytest.raises(ValueError, match="pinned complete inventory"):
            ci.check_campaign(runs, vlen)
    assert len(rows) == 45 and len(seen) == 9108 and set(seen.values()) == {1}


@suite.needs_suite
@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_pr_crypto_bodies(tmp_path: Path, vlen: int) -> None:
    """Generate and patch the fixed cases, including on crypto-free rotations."""
    for index in range(ci.SLICES):
        matrix = ci.matrix("rotation", index, "", crypto=True)
        assert matrix[:3] == ci.matrix("rotation", index, "")
        assert matrix[3:] == [
            {"vlen": width, "mode": "crypto", "part": "all"}
            for width in (512, 256, 128)
        ]
    one, pattern, regex = ci.shard_options("crypto", "all")
    assert (one, pattern) == ("--one-per-form", "--pattern")
    names, failures = suite.prepare(tmp_path, vlen, regex, None, 1, rtl=True, one=True)
    assert not failures
    assert {n.split("-")[0] for n in names} == {
        "vaesem_vv",
        "vsha2ms_vv",
        "vsha2ch_vv",
        "vsha2cl_vv",
        "vghsh_vv",
        "vgmul_vv",
        "vclmul_vv",
        "vror_vv",
    }
    stage = tmp_path / "stage2"
    counts = ci.check_crypto_bodies(stage, names, vlen)
    assert len(counts) == 8 and min(counts.values()) > 0
    with pytest.raises(ValueError, match="crypto selection"):
        ci.check_crypto_bodies(stage, names[1:], vlen)
    source = stage / "vsha2ms_vv-0.S"
    original = source.read_text()
    for corrupted in (
        re.sub(r"^li t0, \d+$", "li t0, 0", original, flags=re.M),
        original.replace("TEST_CASE(", "# TEST_CASE("),
        re.sub(r"^vsha2ms\.vv .+$", r"\g<0>, v0.t", original, flags=re.M),
        original.replace("vsha2ms.vv", "vsha2cl.vv"),
    ):
        source.write_text(corrupted)
        with pytest.raises(ValueError, match="no checked nonzero-VL body"):
            ci.check_crypto_bodies(stage, names, vlen)
