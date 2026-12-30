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

"""Reuse simulation jobs whose inputs are unchanged.

A push to main skips a hosted simulation job if the job passed before with the
same key. The key is a SHA-256 over the mode and contents of every tracked
file that the job can see, the submodule commits, the job's registry entries
and collected tests, matrix row, workflow definition, build settings and
environment, and the tool image's identity. The job's random seeds come from
the key, so a job with the same key runs the same simulation.

A job that simulates first deletes every other tracked file from its working
tree, and so does the job that builds the shared simulators. Code that directly
opens, imports or reads a missing required file then fails instead of reusing
a stale pass. Optional probes, globs, directory listings, import fallbacks and
existence-dependent configuration can still succeed with altered behavior when
a file disappears, so narrowed rules must match real dependencies. The
directory .git names every tracked file and holds its contents, so code that
asks Git is outside this argument. The runner and the two budget files stay
whole, although their contents enter a key only where a job uses them.

The planner refuses a workflow expression that can differ between two runs with
one key, unless RUN_VALUES lists its use. A job compares the matrix row that
GitHub gave it with the planned one. It compares its checkout with the key
before the simulation and at the end. A file that is changed in between and
then restored goes unnoticed.

The cache only describes passes. GitHub's list of runs (ci_main_runs.py) tells
whether one counts: the job that recorded it must have ended with success, and
so must every attempt of the same job on main that ended after that job began.
An attempt that is running, or a list that is incomplete or missing, makes the
job simulate. An attempt that failed, was cancelled, ran out of time or lost its
machine therefore ends the pass, whatever the cache holds.

What the key misses, such as a change of the hosted runner, is bounded as in
ci_reuse.py. The key names the block of FULL_RUN_PERIOD main runs, so the first
run of each block simulates everything with fresh seeds. A run that is marked
[no-rtl] uses the block before while the newest count is one that began a block.
In each run one job in CANARY_PERIOD is simulated again, and a commit message
can force them all.

CI runs these commands on the runner host with the standard library.
tests/README.md describes the CI side.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ci_main_runs import (
    Attempt,
    Run,
    RunListError,
    covers,
    parse_timestamp,
    validate_attempt,
    workflow_runs,
)
from ci_reuse import (
    ModuleSource,
    ReuseKeyError,
    canary,
    canonical_digest,
    describe_origin,
    digest,
    environment_origin,
    write_output,
)
from ci_sim_models import (
    CACHE_COMPILER_ENV_VARS,
    CACHE_FULL_TREES,
    CACHE_SLOTS,
    RUNTIME_SWITCH,
    RVV_SUITE_FILES,
)

# Bump SCHEMA when the meaning of a key or a record changes. Bump SALT to make
# every key new, for example after a change to an input the key leaves out.
SCHEMA = 5
SALT = "2026-12-22"

ROOT = Path(__file__).resolve().parents[1]
# What this job looked up, and the two directories that CI caches for a key.
SELECTION = Path(".ci-sim-reuse/selection.json")
STATE = Path(".ci-sim-reuse/state")
EVIDENCE = Path(".ci-sim-reuse/evidence")
RUNNER = "tests/test_run_cocotb.py"
# Each shared simulator builder sees a subset of its consumers' files.
BUILDER = "build-sim-models"

# The directories in sw/apps that each job builds, besides the applications of
# its registry entries. Scalar TestRIG draws other sequences in every run, so
# it is not listed.
JOBS: dict[str, tuple[str, ...]] = {
    "test-verilator": (),
    "test-pa-width": (),
    "test-arch-compliance": ("arch_test",),
    "test-riscv-tests": ("riscv_tests",),
    "test-riscv-benchmarks": ("riscv_tests",),
    "test-riscv-torture": ("riscv_torture", "riscv_tests"),
    "test-testrig-vector": (),
    "test-rvv": ("riscv_tests",),
}
# Jobs whose results enter the keys by value: the matrix rows, the registry
# entries and the image. Their scripts do not run in a simulation job.
BY_RESULT = ("build-docker", "gate")

# Trees and files outside the shared inputs. A selected Python module in
# one of these trees brings in its other files as well.
OTHER_TREES = (
    ".github/",
    ".vscode/",
    "demo/",
    "docs/",
    "formal/",
    "fpga/build/",
    "fpga/common/",
    "fpga/ddr_ecc/",
    "fpga/debug/",
    "fpga/flash/",
    "fpga/load_software/",
    "fpga/ooc/",
    "fpga/program_bitstream/",
    "linux/",
    "perf-modeling/",
    "tools/",
    "verif/smp/model/",
)
OTHER_FILES = (
    "tests/fixtures/ci_cocotb_artifacts.json",
    "tests/fixtures/ci_formal_budgets/",
    "tests/fixtures/ci_hosted_job_seconds.json",
    "tests/fixtures/ci_named_cocotb_budgets.json",
    "tests/fixtures/ci_startup_samples.json",
    "tests/fixtures/ci_toggle_budgets.json",
    "tests/fixtures/ci_yosys_",
    "tests/fixtures/formal_control_partitions.json",
    "tests/formal_define_inputs.json",
    "tests/formal_model.cc",
    "tests/sby_dump.sby",
)
# The fast Python checks read these lists. Keep them only for a job that
# names one. Construct the paths here so the reuse script does not count
# as a reader when the planner scans its own string literals.
HOST_ALLOWLISTS = {
    f"tests/{name}_allowlist.txt" for name in ("cocotb_clock", "combinational_reset")
}
HDL_SUFFIXES = {".sv", ".svh", ".v", ".vh", ".vlt", ".f"}
# Files whose relevant parts enter by value, besides their modes: the runner
# without its lists of tests, and the budgets of the job's own tests.
UNIT_BUDGETS = "tests/fixtures/ci_unit_budgets.json"
PROGRAM_BUDGETS = "tests/fixtures/ci_real_program_budgets.json"
BY_VALUE = {RUNNER, UNIT_BUDGETS, PROGRAM_BUDGETS}
# These look up only the tests that the job's own selection names.
OWN_TESTS_ONLY = {
    RUNNER,
    "tests/ci_parallel.py",
    "tests/conftest.py",
    "tests/random_start_sweep.py",
}
# The runner's names that spell out tests. A key holds what a job uses of them:
# the entries of its tests, and the id, marks and skip of each collected one.
TEST_LISTS = frozenset(
    {
        "DDR_TIER_EXCLUDE",
        "TEST_REGISTRY",
        "UNIT_TESTS_IN_JOB_B",
        "UNIT_TESTS_IN_JOB_C",
        "UNIT_TESTS_IN_JOB_D",
        "UNIT_TESTS_IN_JOB_E",
        "UNIT_TESTS_IN_JOB_F",
        "UNIT_TESTS_IN_JOB_G",
        "UNIT_TESTS_IN_JOB_H",
        "UNIT_TESTS_IN_JOB_I",
    }
)
# These and the names derived from them give a file access to any entry.
REGISTRY_NAMES = TEST_LISTS | {
    "REAL_PROGRAM_TESTS",
    "REAL_PROGRAM_TEST_PARAMS",
    "UNIT_TESTS",
    "UNIT_TEST_PARAMS",
}

# Where the simulation jobs' Python code imports modules from.
IMPORT_ROOTS = (
    "tests",
    "verif",
    "verif/cocotb_tests",
    "sw/apps",
    "sw/common",
    "scripts",
    "",
)
# Python and pytest load these without a file that names them.
UNNAMED_MODULES = ("__init__.py", "__main__.py", "conftest.py")
# Files that a simulation job's code names but never loads, for example in the
# command line of another job. A job does not have them. The jobs' local
# actions are named by the workflow.
NOT_LOADED = tuple(
    {
        ".github/",
        "fpga/build/build.py",
        "perf-modeling/",
        "sw/apps/build_all_apps.py",
        "tests/ci_matrix.py",
        "tests/ci_sim_plan.py",
        "tests/dmmu_ppn_equiv_check.py",
        "tests/formal_predicates.py",
        "tests/formal_process.py",
        "tests/l0_store_boundary.py",
        "tests/rs_int_equiv_check.py",
        "tests/sby_config.py",
        "tests/test_fpga_build.py",
        "tests/test_run_formal.py",
        "tests/test_run_yosys.py",
        "tests/test_rvv_ci.py",
    }
)
APPLICATION_NAME = re.compile(r"(?:\.\./|apps/)([A-Za-z0-9_.-]+)")
LOCAL_ACTION = re.compile(r"\./(\.github/actions/[A-Za-z0-9_-]+)")
MODULE_NAME = re.compile(r"[A-Za-z_]\w*(?:\.\w+)*")
PATH_NAME = re.compile(r"[\w.+/-]*\w\.\w+")

# What the expressions of a keyed workflow definition can use. These values are
# the same in every push to main, or are part of the key: a job checks its
# whole matrix row, and the variables of env are defined in the workflow.
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
CONDITION = re.compile(r"^[ \t-]*if:[ \t]*(?![|>]-?\s*$)(.+)$", re.MULTILINE)
IDENTIFIER = re.compile(r"(?<![\w.\])-])([A-Za-z_][\w-]*(?:\.[\w*-]+)*)(\s*\()?")
CONSTANTS = {
    "false",
    "github.event.action",
    "github.event.label.name",
    "github.event.pull_request.labels.*.name",
    "github.event.pull_request.number",
    "github.event_name",
    "github.job",
    "github.ref",
    "github.ref_name",
    "github.repository",
    "github.server_url",
    "github.workspace",
    "null",
    "true",
}
CONSTANT_PREFIXES = ("env.", "matrix.")
# Matrix properties omitted by keyed_row() because they only name uploads.
# Bare matrix (which includes them) and these properties are allowed only where
# RUN_VALUES lists them for a specific job, step and field.
UNKEYED_MATRIX = frozenset({"matrix.artifact_index"})
UNKEYED_MATRIX_PREFIXES = tuple(f"{name}." for name in UNKEYED_MATRIX)
# Lowercase lookup tables for GitHub Actions' case-insensitive context properties.
_CONSTANTS_LOWER = frozenset(name.lower() for name in CONSTANTS)
_UNKEYED_MATRIX_LOWER = frozenset(name.lower() for name in UNKEYED_MATRIX)
_UNKEYED_MATRIX_PREFIXES_LOWER = tuple(name.lower() for name in UNKEYED_MATRIX_PREFIXES)
# These differ between runs, or depend on what the run did before. Only the
# jobs whose results enter by value can use them anywhere.
RUN_CONTEXTS = {
    "github.event.head_commit.message",
    "github.run_attempt",
    "github.run_id",
    "github.sha",
    "github.token",
}
_RUN_CONTEXTS_LOWER = frozenset(name.lower() for name in RUN_CONTEXTS)
RUN_PREFIXES = ("job.", "needs.", "steps.", "strategy.")
# Simulation jobs whose matrix labels and model selections use job-index.
INDEXED_JOBS = (
    "test-arch-compliance",
    "test-riscv-tests",
    "test-riscv-benchmarks",
    "test-riscv-torture",
)
# The simulation step name of each job that derives seeds from steps.reuse.
SEEDED_STEPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "test-verilator": (
        "Run Cocotb ${{ matrix.shard.name }} with Verilator (${{ matrix.mem_config }})",
        (
            "env.FROST_DDR_MODEL_SEED",
            "env.FROST_RANDOM_START_SEED",
            "env.FROST_STARTUP_SEED_BASE",
        ),
    ),
    "test-pa-width": (
        "Run aperture checks",
        (
            "env.FROST_DDR_MODEL_SEED",
            "env.FROST_RANDOM_START_SEED",
            "env.FROST_STARTUP_SEED_BASE",
        ),
    ),
    "test-arch-compliance": (
        "Run arch compliance tests (${{ matrix.extensions }} / ${{ matrix.mem_config }}${{ matrix.shard && format(' / {0}', matrix.shard) || '' }})",
        ("env.FROST_DDR_MODEL_SEED", "env.FROST_RANDOM_START_SEED"),
    ),
    "test-riscv-tests": (
        "Run riscv-tests ISA suites (${{ matrix.label || matrix.suites }} / ${{ matrix.mem_config }} / ${{ matrix.env }})",
        ("env.FROST_DDR_MODEL_SEED", "env.FROST_RANDOM_START_SEED"),
    ),
    "test-riscv-benchmarks": (
        "Run riscv-tests benchmarks (${{ matrix.benchmarks }} / ${{ matrix.mem_config }})",
        ("env.FROST_DDR_MODEL_SEED", "env.FROST_RANDOM_START_SEED"),
    ),
    "test-riscv-torture": (
        "Run riscv-torture tests (${{ matrix.mem_config }}${{ matrix.paged && ' / paged' || '' }})",
        ("env.FROST_DDR_MODEL_SEED", "env.FROST_RANDOM_START_SEED"),
    ),
}
# Exact (owner, step, field) locations allowed to use a keyed seed fallback.
# "step" requires an unconditional preceding sim-reuse step (id: reuse).
# "campaign" is the shared RVV campaign seed from build-docker.outputs.sim_keys.
SEED_FIELDS: dict[tuple[str, str, str], str] = {
    **{
        (job, step, field): "step"
        for job, (step, fields) in SEEDED_STEPS.items()
        for field in fields
    },
    ("test-rvv", "", "env.FROST_DDR_MODEL_SEED"): "campaign",
}


def _scoped_run_values() -> dict[tuple[str, str, str], set[str]]:
    """Build the exact (owner, step, field) -> allowed values map.

    owner is a job name, a local action directory, or "workflow".
    step is "" for top-level job/action/workflow fields, or the step identity.
    """
    values: dict[tuple[str, str, str], set[str]] = {
        ("workflow", "", "env.FROST_REUSE_COMMIT"): {"github.sha"},
        ("workflow", "", "env.FROST_REUSE_FORCE"): {
            "github.event.head_commit.message",
            "inputs.reprove",
        },
        ("workflow", "", "env.FROST_REUSE_NO_RTL"): {
            "github.event.head_commit.message"
        },
        ("workflow", "", "env.FROST_REUSE_RUN_URL"): {
            "github.run_attempt",
            "github.run_id",
        },
        ("workflow", "", "env.FROST_SIM_REUSE_FORCE"): {
            "github.event.head_commit.message"
        },
        # Each matrix-driven job may read only its own matrix output.
        ("test-verilator", "", "strategy.matrix"): {
            "needs.build-docker.outputs.verilator_matrix"
        },
        ("test-pa-width", "", "strategy.matrix"): {
            "needs.build-docker.outputs.pa_width_matrix"
        },
        ("test-pa-width", "", "strategy.max-parallel"): {"inputs.pa_width_sweep"},
        ("test-arch-compliance", "", "timeout-minutes"): {
            "inputs.arch_ddr",
            "inputs.arch_zvk",
        },
        ("test-rvv", "", "strategy.matrix"): {"needs.build-docker.outputs.rvv_matrix"},
        ("test-rvv", "", "strategy.max-parallel"): {"inputs.campaign"},
        ("build-sim-models", "", "strategy.matrix"): {
            "needs.build-docker.outputs.sim_matrix"
        },
        ("build-sim-models", "", "if"): {
            "needs.build-docker.outputs.sim_matrix",
            "needs.build-docker.result",
        },
        (
            "build-sim-models",
            "actions/upload-artifact@v7.0.2",
            "with.retention-days",
        ): {"inputs.campaign", "inputs.toggle_coverage"},
        (
            "build-sim-models",
            "Keep only the files that the simulator builds see",
            "env.PLAN",
        ): {"needs.build-docker.outputs.sim_keys"},
        ("build-sim-models", "Load Docker image", "with.image_sha256"): {
            "needs.build-docker.outputs.image_sha256"
        },
        ("build-sim-models", "Load Docker image", "with.image_bytes"): {
            "needs.build-docker.outputs.image_bytes"
        },
        ("build-sim-models", "model-cache-key", "env.TOOLS_ID"): {
            "needs.build-docker.outputs.tools_id"
        },
        **{
            ("build-sim-models", "model-cache", f"with.key_{slot}"): {
                f"steps.model-cache-key.outputs.key_{slot}"
            }
            for slot in range(CACHE_SLOTS)
        },
        **{
            (BUILDER, step, "if"): {
                "steps.allhit.outcome",
                "steps.allhit.outputs.ready",
            }
            for step in (
                "Load Docker image",
                "build-or-restore",
                "Save Verilator model cache",
            )
        },
        (BUILDER, "allhit", "if"): {"steps.model-cache.outcome"},
        (BUILDER, "allhit", "env.FROST_SKIP_IMAGE_ON_ALLHIT"): {
            "vars.FROST_SKIP_IMAGE_ON_ALLHIT"
        },
        (BUILDER, "allhit", "env.IMAGE_ID"): {"needs.build-docker.outputs.image_id"},
        (BUILDER, "allhit", "env.IMAGE_COMPILER_ENV"): {
            "needs.build-docker.outputs.compiler_env"
        },
        (BUILDER, "allhit", "env.CACHE_HITS"): {"steps.model-cache.outputs"},
        (BUILDER, "build-or-restore", "env.EXPECTED_IMAGE_ID"): {
            "needs.build-docker.outputs.image_id"
        },
        (BUILDER, "build-or-restore", "env.EXPECTED_MANIFEST_ID"): {
            "needs.build-docker.outputs.manifest_id"
        },
        **{
            (BUILDER, step, f"env.{field}"): {value}
            for step in ("allhit", "build-or-restore")
            for field, value in (
                ("CACHE_MODE", "steps.model-cache-key.outputs.mode"),
                ("CACHE_KEYS", "steps.model-cache-key.outputs.keys"),
                ("TOOLS_ID", "needs.build-docker.outputs.tools_id"),
            )
        },
        **{
            ("build-sim-models", "build-or-restore", f"env.CACHE_HIT_{slot}"): {
                f"steps.model-cache.outputs.hit_{slot}"
            }
            for slot in range(CACHE_SLOTS)
        },
        **{
            ("build-sim-models", "Save Verilator model cache", f"with.key_{slot}"): {
                f"steps.model-cache-key.outputs.key_{slot}"
            }
            for slot in range(CACHE_SLOTS)
        },
        **{
            ("build-sim-models", "Save Verilator model cache", f"with.save_{slot}"): {
                f"steps.build-or-restore.outputs.save_{slot}"
            }
            for slot in range(CACHE_SLOTS)
        },
        # Job-specific upload/calibration/packaging fields.
        (
            "test-verilator",
            SEEDED_STEPS["test-verilator"][0],
            "env.FROST_COVERAGE_TOGGLE",
        ): {"inputs.toggle_coverage"},
        (
            "test-verilator",
            SEEDED_STEPS["test-verilator"][0],
            "env.FROST_STARTUP_TIMEOUT_SEC",
        ): {"inputs.toggle_coverage"},
        ("test-verilator", "Upload calibration evidence", "with.if-no-files-found"): {
            "job.status"
        },
        ("test-verilator", "Upload calibration evidence", "with.name"): {"github.sha"},
        ("test-verilator", "Upload the job's coverage", "with.name"): {
            "matrix.artifact_index"
        },
        ("test-pa-width", "Save aperture results", "with.name"): {"strategy.job-index"},
        ("test-pa-width", "Upload the job's coverage", "with.name"): {
            "strategy.job-index"
        },
        ("test-arch-compliance", "Upload architecture outcomes", "with.name"): {
            "strategy.job-index"
        },
        ("test-arch-compliance", "Upload the job's coverage", "with.name"): {
            "strategy.job-index"
        },
        ("test-riscv-tests", "Upload architecture outcomes", "with.name"): {
            "strategy.job-index"
        },
        ("test-riscv-tests", "Upload the job's coverage", "with.name"): {
            "strategy.job-index"
        },
        ("test-riscv-torture", "Upload the job's coverage", "with.name"): {
            "strategy.job-index"
        },
        (
            "test-testrig-vector",
            "Upload TestRIG counterexamples and logs",
            "with.if-no-files-found",
        ): {"job.status"},
        ("test-rvv", "Summarize the shard", "env.OUTCOME"): {"steps.programs.outcome"},
        ("test-rvv", "results", "env.ARCHIVE"): {"strategy.job-index"},
        ("test-rvv", "results", "env.OUTCOME"): {"steps.programs.outcome"},
        ("test-rvv", "results", "env.RUN"): {"steps.reuse.outputs.run"},
        ("test-rvv", "upload", "if"): {"steps.results.outcome"},
        ("test-rvv", "upload", "with.path"): {"steps.results.outputs.archive"},
        ("test-rvv", "upload", "with.sha256"): {"steps.results.outputs.sha256"},
        (
            "test-rvv",
            "Require the uploaded shard and its digest",
            "env.ARTIFACT_ID",
        ): {"steps.upload.outputs.artifact-id"},
        ("test-rvv", "Require the uploaded shard and its digest", "env.DIGEST"): {
            "steps.upload.outputs.artifact-digest"
        },
        ("test-rvv", "Require the uploaded shard and its digest", "env.EXPECTED"): {
            "steps.results.outputs.sha256"
        },
        # Local composite actions, including load-image, sim-reuse and sim-record.
        (".github/actions/load-image", "load", "env.GH_TOKEN"): {
            "github.token",
            "inputs.gh_token",
        },
        (".github/actions/load-image", "load", "env.IMAGE_SHA256"): {
            "inputs.image_sha256"
        },
        (".github/actions/load-image", "load", "env.IMAGE_BYTES"): {
            "inputs.image_bytes"
        },
        (".github/actions/load-image", "fallback-download", "if"): {
            "steps.load.outputs.fallback"
        },
        (".github/actions/load-image", "fallback-load", "if"): {
            "steps.load.outputs.fallback"
        },
        (".github/actions/load-image", "fallback-load", "env.IMAGE_SHA256"): {
            "inputs.image_sha256"
        },
        (".github/actions/load-image", "fallback-load", "env.IMAGE_BYTES"): {
            "inputs.image_bytes"
        },
        (".github/actions/submodules", "fetch", "env.PATHS"): {"inputs.paths"},
        (".github/actions/submodules", "fetch", "env.RECURSIVE"): {"inputs.recursive"},
        (".github/actions/sim-models", "receive", "env.GH_TOKEN"): {"github.token"},
        (".github/actions/sim-models", "receive", "env.EXPECTED_IMAGE_ID"): {
            "inputs.image_id"
        },
        (".github/actions/sim-models", "receive", "env.EXPECTED_MANIFEST_ID"): {
            "inputs.manifest_id"
        },
        (".github/actions/sim-models", "receive", "env.SELECTION"): {
            "inputs.selection"
        },
        **{
            (
                ".github/actions/sim-model-cache-restore",
                "",
                f"outputs.hit_{slot}.value",
            ): {f"steps.slot-{slot}.outputs.cache-hit"}
            for slot in range(CACHE_SLOTS)
        },
        **{
            (".github/actions/sim-model-cache-restore", "summary", f"env.HIT_{slot}"): {
                f"steps.slot-{slot}.outputs.cache-hit"
            }
            for slot in range(CACHE_SLOTS)
        },
        (".github/actions/sim-reuse", "", "outputs.key.value"): {
            "steps.select.outputs.key"
        },
        (".github/actions/sim-reuse", "", "outputs.run.value"): {
            "steps.decide.outputs.run"
        },
        (".github/actions/sim-reuse", "", "outputs.seed.value"): {
            "steps.select.outputs.seed"
        },
        (".github/actions/sim-reuse", "select", "env.PLAN"): {"inputs.plan"},
        (".github/actions/sim-reuse", "select", "env.LABEL"): {"inputs.label"},
        (".github/actions/sim-reuse", "select", "env.MATRIX"): {"inputs.matrix"},
        (".github/actions/sim-reuse", "state", "if"): {"steps.select.outputs.key"},
        (".github/actions/sim-reuse", "state", "with.key"): {
            "steps.select.outputs.prefix"
        },
        (".github/actions/sim-reuse", "state", "with.restore-keys"): {
            "steps.select.outputs.prefix"
        },
        (".github/actions/sim-reuse", "evidence", "if"): {
            "steps.select.outputs.evidence",
            "steps.state.outputs.cache-matched-key",
        },
        (".github/actions/sim-reuse", "evidence", "with.key"): {
            "steps.select.outputs.evidence"
        },
        (".github/actions/sim-reuse", "evidence", "with.restore-keys"): {
            "steps.select.outputs.evidence"
        },
        (".github/actions/sim-reuse", "decide", "env.PLAN"): {"inputs.plan"},
        (".github/actions/sim-reuse", "decide", "env.LABEL"): {"inputs.label"},
        (".github/actions/sim-reuse", "decide", "env.MATRIX"): {"inputs.matrix"},
        (".github/actions/sim-reuse", "decide", "env.NAME"): {"inputs.name"},
        (".github/actions/sim-reuse", "decide", "env.ATTEMPT"): {"inputs.attempt"},
        (".github/actions/sim-reuse", "decide", "env.GH_TOKEN"): {"github.token"},
        (".github/actions/sim-reuse", "decide", "env.MATCHED"): {
            "steps.state.outputs.cache-matched-key"
        },
        (".github/actions/sim-record", "record", "env.STATUS"): {"inputs.status"},
        (".github/actions/sim-record", "save-evidence", "if"): {
            "steps.record.outputs.evidence"
        },
        (".github/actions/sim-record", "save-evidence", "with.key"): {
            "steps.record.outputs.evidence"
        },
        (".github/actions/sim-record", "evidence", "if"): {
            "steps.record.outputs.evidence"
        },
        (".github/actions/sim-record", "evidence", "with.key"): {
            "steps.record.outputs.evidence"
        },
        (".github/actions/sim-record", "save-state", "if"): {
            "steps.evidence.outputs.cache-hit",
            "steps.record.outputs.evidence",
            "steps.record.outputs.pass",
        },
        (".github/actions/sim-record", "save-state", "with.key"): {
            "steps.record.outputs.pass"
        },
    }
    skip_steps: dict[str, tuple[str, ...]] = {
        "test-verilator": (
            "Fetch the submodules this job builds against",
            SEEDED_STEPS["test-verilator"][0],
            "Merge the job's coverage",
        ),
        "test-pa-width": (
            SEEDED_STEPS["test-pa-width"][0],
            "Merge the job's coverage",
        ),
        "test-arch-compliance": (
            "Fetch the submodules this job builds against",
            SEEDED_STEPS["test-arch-compliance"][0],
            "Merge the job's coverage",
        ),
        "test-riscv-tests": (
            "Fetch the submodules this job builds against",
            SEEDED_STEPS["test-riscv-tests"][0],
            "Merge the job's coverage",
        ),
        "test-riscv-benchmarks": (
            "Fetch the submodules this job builds against",
            SEEDED_STEPS["test-riscv-benchmarks"][0],
        ),
        "test-riscv-torture": (
            "Fetch the submodules this job builds against",
            SEEDED_STEPS["test-riscv-torture"][0],
            "Merge the job's coverage",
        ),
        "test-testrig-vector": (
            "Compare seeded and directed vector traces",
            "Compare vector segment traces",
            "Compare vector extension traces",
            "Check detection of an incorrect vector result",
            "Check detection of an incorrect segment result",
            "Check detection of an incorrect extension result",
            "Verify vector TestRIG logs",
            "Upload TestRIG counterexamples and logs",
        ),
        "test-rvv": (
            "Fetch the ISA test environment",
            "programs",
            "Summarize the shard",
        ),
    }
    for mode in ("restore", "save"):
        action = f".github/actions/sim-model-cache-{mode}"
        step = f"{mode.title()} local Real Programs models"
        values["test-verilator", step, "if"] = {
            "steps.reuse.outputs.run",
            "vars.FROST_LOCAL_SIM_MODEL_CACHE",
        }
        values["test-verilator", step, "with.local_tools_id"] = {
            "needs.build-docker.outputs.tools_id"
        }
        values[action, "slots", "env.LOCAL_TOOLS_ID"] = {"inputs.local_tools_id"}
        values[action, "summary", "env.START"] = {"steps.slots.outputs.start"}
        for i in range(CACHE_SLOTS):
            values[action, "slots", f"env.KEY_{i}"] = {f"inputs.key_{i}"}
            key = f"steps.slots.outputs.key_{i}"
            for field in ("with.path", "with.key", "if"):
                values[action, f"slot-{i}", field] = {key}
            if mode == "save":
                values[action, "slots", f"env.SAVE_{i}"] = {f"inputs.save_{i}"}
                values[action, f"slot-{i}", "if"].add(f"steps.slots.outputs.save_{i}")
    for job in JOBS:
        values[(job, "", "if")] = (
            {"needs.build-docker.result", "inputs.toggle_coverage"}
            if job == "test-rvv"
            else {"needs.build-docker.result", "needs.gate.outputs.full"}
            | ({"inputs.toggle_coverage"} if job == "test-verilator" else set())
        )
        values[(job, "reuse", "with.attempt")] = {"job.check_run_id"}
        values[(job, "reuse", "with.matrix")] = {"matrix"}
        values[(job, "reuse", "with.plan")] = {"needs.build-docker.outputs.sim_keys"}
        if job in INDEXED_JOBS:
            values[(job, "reuse", "with.label")] = {"strategy.job-index"}
        values[(job, "Fetch the simulators selected for this job", "if")] = {
            "steps.reuse.outputs.run"
        }
        values[
            (job, "Fetch the simulators selected for this job", "with.selection")
        ] = {"needs.build-docker.outputs.sim_consumers"} | (
            {"strategy.job-index"} if job in INDEXED_JOBS else set()
        )
        values[(job, "Fetch the simulators selected for this job", "with.image_id")] = {
            "needs.build-docker.outputs.image_id"
        }
        values[
            (job, "Fetch the simulators selected for this job", "with.manifest_id")
        ] = {"needs.build-docker.outputs.manifest_id"}
        values[(job, "Load Docker image", "if")] = {"steps.reuse.outputs.run"}
        values[(job, "Load Docker image", "with.image_sha256")] = {
            "needs.build-docker.outputs.image_sha256"
        }
        values[(job, "Load Docker image", "with.image_bytes")] = {
            "needs.build-docker.outputs.image_bytes"
        }
        values[(job, "Record the result for later pushes", "if")] = {
            "steps.reuse.outputs.key",
            "steps.reuse.outputs.run",
        }
        values[(job, "Record the result for later pushes", "with.status")] = {
            "job.status"
        }
        for step in skip_steps[job]:
            values[(job, step, "if")] = {"steps.reuse.outputs.run"}
    return values


# The (owner, step, field) entries of a keyed job, local action or shared
# workflow that can read a value outside the key. None changes what a reused
# simulation does: each selects steps, names an artifact/cache entry, fetches a
# digest-checked image or simulator, or belongs to the reuse mechanism itself.
RUN_VALUES: dict[tuple[str, str, str], set[str]] = _scoped_run_values()
# Exact output expressions pinned on the sim-reuse action so varying caller
# inputs (e.g. inputs.attempt or inputs.matrix) cannot reach outputs.seed.
PINNED_ACTION_OUTPUTS: dict[str, dict[str, str]] = {
    ".github/actions/sim-reuse": {
        "key": "${{ steps.select.outputs.key }}",
        "run": "${{ steps.decide.outputs.run }}",
        "seed": "${{ steps.select.outputs.seed }}",
    },
}
# Seeds from the key. A run without keys uses the format(...) after ||.
_FALLBACK_ARGS = r"(?:'(?:[^']|'')*'|[\w.-]+|, )+"
STEP_SEED = re.compile(
    rf"steps\.reuse\.outputs\.seed \|\| format\(({_FALLBACK_ARGS})\)"
)
GUARDED_STEP_SEED = re.compile(
    rf"(?P<guard>.+?)\s*&&\s*\(\s*(?P<seed>{STEP_SEED.pattern})\s*\)"
    r"\s*\|\|\s*'(?:[^']|'')*'"
)
CAMPAIGN_SEED = re.compile(
    rf"fromJSON\(needs\.build-docker\.outputs\.sim_keys\)\.campaign_seed"
    rf" \|\| format\(({_FALLBACK_ARGS})\)"
)
# A step that no push runs.
MANUAL = re.compile(r"github\.event_name == 'workflow_dispatch'(?: && [^|]+)?")
# The same rule for the variables that the runner gives to a shell step. The
# first group is the same in every run. RUN_STATEMENTS scopes each permitted
# run-variable statement to its exact (owner, step).
RUN_ENVIRONMENT = re.compile(
    r"\b(?:(?:ACTIONS|GITHUB|RUNNER)_[A-Z_]+|FROST_(?:SIM_)?REUSE_[A-Z_]+)\b"
)
CONSTANT_ENVIRONMENT = {
    "GITHUB_ENV",
    "GITHUB_EVENT_NAME",
    "GITHUB_JOB",
    "GITHUB_OUTPUT",
    "GITHUB_STEP_SUMMARY",
    "RUNNER_TEMP",
}
RUN_STATEMENTS: dict[tuple[str, str], tuple[str, ...]] = {
    ("build-sim-models", "build-or-restore"): (
        'export FROST_SIM_SCOPE="$GITHUB_RUN_ID:$EXPECTED_IMAGE_ID"',
    ),
    (".github/actions/sim-models", "receive"): (
        'export FROST_SIM_SCOPE="$GITHUB_RUN_ID:$EXPECTED_IMAGE_ID"',
    ),
    (".github/actions/sim-reuse", "decide"): ('--force "$FROST_SIM_REUSE_FORCE"',),
    ("test-verilator", SEEDED_STEPS["test-verilator"][0]): (
        'export FROST_GIT_COMMIT="$GITHUB_SHA"',
    ),
    (
        "test-verilator",
        "Check the calibration trace against the performance model",
    ): ('--rtl-commit "$GITHUB_SHA"',),
}
FUNCTIONS = {
    "always",
    "cancelled",
    "contains",
    "failure",
    "format",
    "fromJSON",
    "join",
    "startsWith",
    "success",
    "toJSON",
}
# Workflow fields that choose when it runs or what else runs beside it.
UNSHARED_FIELDS = {"name", "on", "True", "concurrency", "jobs"}

# Environment variables that can change what a simulation does: those that the
# wrapper passes to the image, and those of the compilers and of Python.
WRAPPER = "scripts/frost.py"
BEHAVIOUR_PREFIXES = ("COCOTB_", "FROST_", "PYTEST_", "PYTHON", "VERILATOR_")
# These name the run or choose what it reuses. Any other variable whose value
# differs between two runs gives them different keys.
RUN_VARIABLES = {
    "FROST_REUSE_COMMIT",
    "FROST_REUSE_FORCE",
    "FROST_REUSE_NO_RTL",
    "FROST_REUSE_REF",
    "FROST_REUSE_RUN_URL",
    "FROST_SIM_MODELS",
    "FROST_SIM_REUSE_FORCE",
    "FROST_SIM_SCOPE",
}

RECORD_FIELDS = {"attempt", "entry", "evidence", "key", "origin", "schema", "test"}

# Where a simulation job leaves files that no .gitignore names.
OUTPUTS = (
    ".ci-cocotb-*",
    "architecture.jsonl",
    "coverage-job/*",
    "rvv-results/*",
    "rvv-v*.zip",
)
# What a compiler writes beside its sources, also in a submodule.
BUILT_SUFFIXES = {".a", ".d", ".elf", ".map", ".o"}
SUBMODULE = "160000 "


def static_input(path: str) -> bool:
    """Return whether a file outside sw/apps is in every key."""
    if path.startswith(tuple(f"{tree}/" for tree in CACHE_FULL_TREES)):
        return not path.endswith(".md")
    if path.endswith((".md", ".py")) or path in BY_VALUE or path in HOST_ALLOWLISTS:
        return False
    if path.startswith((*OTHER_TREES, *OTHER_FILES, "asic/")):
        return False
    return not path.startswith("boards/") or PurePosixPath(path).suffix in HDL_SUFFIXES


def blob(data: bytes) -> str:
    """Return the name that Git gives to a file's contents."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def git(root: Path, *arguments: str) -> str:
    """Return the output of a Git command that reads a checkout."""
    command = ["git", "--no-replace-objects", "-C", str(root), *arguments]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise ReuseKeyError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _joined_path_literal(node: ast.BinOp) -> str | None:
    """Collect static parts of chained pathlib paths for dependency matching.

    At least two string operands must be known. The leftmost path can be a
    literal Path constructor or a computed base. Variables, f-strings, split
    assignments and interior ``..`` still need a tracked literal reference.
    """
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.BinOp) and isinstance(current.op, ast.Div):
        if isinstance(current.right, ast.Constant) and isinstance(
            current.right.value, str
        ):
            parts.append(current.right.value)
            current = current.left
        else:
            return None
    if isinstance(current, ast.Constant) and isinstance(current.value, str):
        parts.append(current.value)
    elif (
        isinstance(current, ast.Call)
        and not current.keywords
        and ast.unparse(current.func) in ("Path", "pathlib.Path")
    ):
        base = [
            arg.value
            for arg in current.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        if len(base) == len(current.args):
            parts.extend(reversed(base))
    if len(parts) < 2:
        return None
    return PurePosixPath(*reversed(parts)).as_posix()


class Checkout:
    """The files tracked by a checkout's HEAD commit."""

    def __init__(self, root: Path, fetched: Iterable[str] = ()) -> None:
        """Read each file's mode and blob, or a submodule's commit, from HEAD.

        fetched lists the submodules that an earlier look at the checkout found.
        """
        self.root = root.resolve()
        self.commit = git(self.root, "rev-parse", "HEAD").strip()
        self.entries: dict[str, str] = {}
        listing = git(self.root, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
        for line in listing.split("\0")[:-1]:
            description, _, path = line.partition("\t")
            mode, _, identity = description.split()
            self.entries[path] = f"{mode} {identity}"
        self.static = set()
        self.applications: dict[str, list[str]] = {}
        self.by_name: dict[str, set[str]] = {}
        for path, entry in self.entries.items():
            parts = path.split("/")
            if path.startswith("sw/apps/") and len(parts) > 3:
                if not path.endswith(".md"):
                    self.applications.setdefault(parts[2], []).append(path)
            elif static_input(path):
                self.static.add(path)
            if entry.startswith(SUBMODULE):
                self.static.add(path)
            self.by_name.setdefault(parts[-1], set()).add(path)
        self.fetched = {*fetched, *self.present()}
        self._named: dict[str, set[str]] = {}
        self._references: dict[str, set[str]] = {}

    def text(self, path: str) -> str:
        """Return the text of a tracked file, or nothing for a link or submodule."""
        if not self.entries[path].startswith("100"):
            return ""
        return (self.root / path).read_text(errors="replace")

    # -- What a job sees ----------------------------------------------------

    def named_applications(self, name: str) -> set[str]:
        """Return the applications whose directories an application's files name."""
        if name not in self.applications:
            raise ReuseKeyError(f"sw/apps/{name} is not an application directory")
        if name not in self._named:
            found: set[str] = set()
            for path in self.applications[name]:
                found.update(APPLICATION_NAME.findall(self.text(path)))
            self._named[name] = found & self.applications.keys()
        return self._named[name]

    def application_files(self, names: Iterable[str]) -> set[str]:
        """Return the files of the applications and of those their files name."""
        pending = list(names)
        seen: set[str] = set()
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(self.named_applications(name))
        return {path for name in seen for path in self.applications[name]}

    def paths(self, text: str) -> set[str]:
        """Return the tracked files that a text names.

        A bare name can identify a Python module. Keep the host allowlists
        on any basename match, including absolute paths in the container.
        """
        found = set()
        for match in PATH_NAME.findall(text):
            name = re.sub(r"^(?:\.{0,2}/)+", "", match)
            named = self.by_name.get(name.rpartition("/")[2], set())
            if "/" in name:
                found |= {p for p in named if p == name or p.endswith(f"/{name}")}
            elif name.endswith(".py"):
                found |= named
            found |= named & HOST_ALLOWLISTS
        return found

    def build_file_paths(self, path: str) -> set[str]:
        """Return the tracked files that a Makefile names outside its comments."""
        if path not in self._references:
            text = re.sub(r"(?m)#.*$", "", self.text(path))
            self._references[path] = self.paths(text)
        return self._references[path]

    def _module_files(self, bases: Collection[str], package_depth: int) -> set[str]:
        """Find Python modules and initializers for the named package levels."""
        endings = (".py", "/__init__.py")
        files = {f"{base}{end}" for base in bases for end in endings}
        files &= self.entries.keys()
        if package_depth:
            for base in bases:
                if any(f"{base}{end}" in files for end in endings):
                    parents = PurePosixPath(base).parents[:package_depth]
                    files.update(
                        str(parent / "__init__.py")
                        for parent in parents
                        if str(parent / "__init__.py") in self.entries
                    )
        return files

    def modules(
        self, name: str, directory: str, *, imports_only: bool = False
    ) -> set[str]:
        """Return the tracked files that an import of a module can load."""
        if not MODULE_NAME.fullmatch(name):
            return set()
        path = name.replace(".", "/")
        bases = [f"{root}/{path}" if root else path for root in IMPORT_ROOTS]
        bases.append(f"{directory}/{path}")
        return self._module_files(bases, name.count(".") if imports_only else 0)

    def references(self, path: str, *, imports_only: bool = False) -> set[str]:
        """Return the tracked files that a Python file imports or names.

        A string that is a module's name or contains a file's name counts, so
        that importlib and command lines are covered. Set imports_only to follow
        static imports alone.
        """
        if not imports_only and path in self._references:
            return self._references[path]
        text = self.text(path)
        tree = ast.parse(
            runner_code(text) if path == RUNNER and not imports_only else text
        )
        directory = PurePosixPath(path).parent.as_posix()
        nodes = list(ast.walk(tree))
        ignored = {id(n.value) for n in nodes if isinstance(n, ast.Expr)}
        if path == "tests/ci_sim_models.py" and not imports_only:
            # The builder declares the suite paths once. Add them by model
            # below. Follow any other literal or import, even in this file.
            declaration = ast.parse(f"RVV_SUITE_FILES = {RVV_SUITE_FILES!r}").body[0]
            expected = ast.dump(declaration)
            for stmt in tree.body:
                if isinstance(stmt, ast.Assign) and ast.dump(stmt) == expected:
                    ignored.update(id(node) for node in ast.walk(stmt.value))
        found = set()
        for node in nodes:
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                package = f"{node.module}." if node.module else ""
                names = [package + alias.name for alias in node.names]
                names.append(package.rstrip("."))
                if node.level:
                    parent = PurePosixPath(path).parents[node.level - 1].as_posix()
                    for name in names:
                        base = PurePosixPath(parent, name.replace(".", "/")).as_posix()
                        depth = len(name.split(".")) if imports_only and name else 0
                        found |= self._module_files((base,), depth)
                    continue
            elif imports_only:
                continue
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in ignored:
                    names = [node.value]
                    found |= self.paths(node.value)
            elif (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and id(node) not in ignored
                and (joined := _joined_path_literal(node)) is not None
            ):
                found |= self.paths(joined)
            for name in names:
                found |= self.modules(name, directory, imports_only=imports_only)
        result = found & self.entries.keys()
        if not imports_only:
            self._references[path] = result
        return result

    def closure(self, roots: Iterable[str], *, imports_only: bool = False) -> set[str]:
        """Return the files that a job's code loads or names, from its first files.

        ``files()`` afterwards expands each ``OTHER_TREES`` directory
        (excluding Markdown) when a selected Python file is inside it; for
        ``fpga/``, each immediate subdirectory is listed separately. In import-only
        mode, follow static imports and the package initializers they can load.
        """
        pending = [path for path in roots if path in self.entries]
        seen: set[str] = set()
        while pending:
            path = pending.pop()
            if path in seen or path.endswith(".md"):
                continue
            if not imports_only and path.startswith((*NOT_LOADED, *OTHER_FILES)):
                continue
            seen.add(path)
            if not imports_only:
                for directory in PurePosixPath(path).parents:
                    names = (str(directory / name) for name in UNNAMED_MODULES)
                    pending.extend(name for name in names if name in self.entries)
            if path.endswith(".py"):
                pending.extend(self.references(path, imports_only=imports_only))
        return seen

    def files(self, view: Mapping[str, Iterable[str]]) -> dict[str, str]:
        """Return the files that a job sees, with their modes and contents.

        The view lists the first files of the job's code, its directories in
        sw/apps and the local actions of its workflow definition.
        """
        applications = self.application_files(view["applications"])
        build_files = {
            path
            for path in self.static | applications
            if path.endswith((".mk", "/Makefile"))
            and not path.startswith(("sw/uboot/", "asic/"))
        }
        roots = set(view["roots"]) | {p for p in applications if p.endswith(".py")}
        for path in build_files:
            roots |= self.build_file_paths(path)
        actions = tuple(f"{name}/" for name in view["actions"])
        selected = self.closure(roots) | self.static | applications | BY_VALUE
        trees = {
            tree
            for tree in OTHER_TREES
            if any(p.startswith(tree) and p.endswith(".py") for p in selected)
        }
        selected |= {
            path
            for path in self.entries
            if path.startswith((*actions, *trees)) and not path.endswith(".md")
        }
        return {p: self.entries[p] for p in sorted(selected & self.entries.keys())}

    # -- The working tree ---------------------------------------------------

    def prune(self, files: Mapping[str, str]) -> int:
        """Delete every tracked file that a job does not see, and count them."""
        removed = self.entries.keys() - files.keys()
        for path in removed:
            (self.root / path).unlink()
            for directory in PurePosixPath(path).parents:
                try:
                    (self.root / directory).rmdir()
                except OSError:
                    break
        return len(removed)

    def present(self) -> list[str]:
        """Return the submodules that have a checkout."""
        return [
            path
            for path, entry in self.entries.items()
            if entry.startswith(SUBMODULE) and (self.root / path / ".git").exists()
        ]

    def submodule(self, path: str) -> Checkout:
        """Return the checkout of a submodule."""
        start = f"{path}/"
        inside = [name for name in self.fetched if name.startswith(start)]
        return Checkout(self.root / path, [n.removeprefix(start) for n in inside])

    def submodules(self) -> list[str]:
        """Return the submodules that have a checkout, with those inside them."""
        found = []
        for path in self.present():
            found.append(path)
            found += [f"{path}/{name}" for name in self.submodule(path).submodules()]
        return found

    def state(self, path: str) -> str:
        """Return a path's mode and contents in the working tree, like entries.

        Git leaves an empty directory for a submodule that nobody fetched. Only
        a submodule can be one, and only if it never had a checkout.
        """
        file = self.root / path
        if file.is_symlink():
            return f"120000 {blob(os.readlink(file).encode())}"
        if file.is_file():
            mode = "100755" if file.stat().st_mode & 0o100 else "100644"
            return f"{mode} {blob(file.read_bytes())}"
        if not file.is_dir():
            return "nothing"
        entry = self.entries.get(path, "")
        if not entry.startswith(SUBMODULE):
            return "a directory"
        if not (file / ".git").exists():
            empty = path not in self.fetched and not any(file.iterdir())
            return entry if empty else "a directory"
        inner = self.submodule(path)
        if altered := inner.altered(inner.entries, outputs=()):
            return f"a submodule with a different {altered[0]}"
        return f"{SUBMODULE}{inner.commit}"

    def added(self, outputs: Iterable[str]) -> set[str]:
        """Return the paths where the index or the working tree adds to HEAD.

        The index must list exactly HEAD's files. A file that is not tracked
        must be named by a .gitignore or be the output of a job or a compiler.
        """
        index = {}
        listing = git(self.root, "ls-files", "--stage", "-z")
        for line in listing.split("\0")[:-1]:
            description, _, path = line.partition("\t")
            mode, identity, stage = description.split()
            index[path] = f"{mode} {identity}" if stage == "0" else "a conflict"
        found = {
            path
            for path in index.keys() | self.entries.keys()
            if index.get(path) != self.entries.get(path)
        }
        # The settings of the machine could hide a file. Only .gitignore can.
        ignored = "--exclude-per-directory=.gitignore"
        listing = git(self.root, "ls-files", "--others", ignored, "-z")
        for path in listing.split("\0")[:-1]:
            built = PurePosixPath(path).suffix in BUILT_SUFFIXES
            if not built and not any(fnmatch.fnmatchcase(path, o) for o in outputs):
                found.add(path)
        return found

    def altered(
        self, files: Mapping[str, str], outputs: Iterable[str] = OUTPUTS
    ) -> list[str]:
        """Return the paths that differ from a checkout with only these files.

        It compares contents, because an edit can keep a file's times.
        """
        differ = {
            path
            for path, entry in self.entries.items()
            if (
                self.state(path) != entry
                if path in files
                else os.path.lexists(self.root / path)
            )
        }
        return sorted(differ | self.added(outputs))


def registry_statement(node: ast.stmt) -> bool:
    """Return whether a runner statement only lists tests.

    A loop does if it assigns registry entries and every other name it binds
    is private, so that no later code uses it.
    """
    if not isinstance(node, ast.For):
        return bool(ModuleSource.names(node) & TEST_LISTS)
    bound = {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
    }
    assigned = {
        name
        for child in ast.walk(node)
        if isinstance(child, (ast.Assign, ast.AnnAssign))
        for name in ModuleSource.names(child)
    }
    return "TEST_REGISTRY" in assigned and all(name.startswith("_") for name in bound)


def registry_lookups(statement: ast.stmt) -> set[str]:
    """Return the names of the registry entries that a statement looks up.

    The empty name stands for a use that does not spell out one entry.
    """
    found = set()
    plain = set()
    for node in ast.walk(statement):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id == "TEST_REGISTRY" and isinstance(
                node.slice, ast.Constant
            ):
                plain.add(id(node.value))
                found.add(str(node.slice.value))
        elif isinstance(node, ast.alias):
            if node.name in REGISTRY_NAMES and node.asname:
                found.add("")
        elif isinstance(node, ast.Attribute):
            if node.attr in REGISTRY_NAMES or node.attr == "for_test":
                found.add("")
        elif isinstance(node, ast.Name):
            if node.id in REGISTRY_NAMES and id(node) not in plain:
                found.add("")
    return found


def runner_code(source: str) -> str:
    """Return the runner's statements except those that only spell out tests."""
    lines = source.splitlines()
    kept = []
    for node in ast.parse(source).body:
        if not registry_statement(node):
            decorators = getattr(node, "decorator_list", [])
            first = min(item.lineno for item in (node, *decorators))
            kept.append("\n".join(lines[first - 1 : node.end_lineno]))
    return "\n".join(kept)


def known_value(name: str, allowed: Collection[str] | None) -> bool:
    """Return whether an expression can use a value.

    GitHub Actions resolves context dictionary properties case-insensitively, so
    forbidden property checks (unkeyed matrix fields, run variables, wildcards)
    normalize to lowercase while permitted RUN_VALUES tokens remain exact.
    """
    lowered = name.lower()
    if lowered in _CONSTANTS_LOWER:
        return True
    if lowered.startswith(CONSTANT_PREFIXES):
        if allowed is None:
            return True
        # A variable that names the run would pass on its value.
        if lowered.removeprefix("env.") in {v.lower() for v in RUN_VARIABLES}:
            return False
        # Wildcard object filters (e.g. matrix.* or env.*) can reach unkeyed fields.
        if "*" in lowered.split("."):
            return name in allowed
        # Naming-only matrix fields omitted from keyed_row() need explicit scope.
        if lowered in _UNKEYED_MATRIX_LOWER or lowered.startswith(
            _UNKEYED_MATRIX_PREFIXES_LOWER
        ):
            return name in allowed
        return True
    if allowed is None:
        return (
            lowered == "matrix"
            or lowered in _RUN_CONTEXTS_LOWER
            or lowered.startswith(RUN_PREFIXES)
            or lowered.startswith("inputs.")
        )
    return name in allowed


def _extract_expressions(text: str) -> tuple[list[str], bool]:
    """Scan ${{ ... }} interpolations while respecting single-quoted literals.

    Returns (expressions, is_whole_single_expression). Raises ReuseKeyError on
    any unclosed or nested ${{ interpolation outside single-quoted literals.
    """
    spans: list[tuple[int, int, str]] = []
    index = 0
    length = len(text)
    while index < length:
        if not text.startswith("${{", index):
            index += 1
            continue
        start = index
        cursor = index + 3
        in_quote = False
        closed = False
        while cursor < length:
            if in_quote:
                if text[cursor] == "'":
                    if cursor + 1 < length and text[cursor + 1] == "'":
                        cursor += 2
                    else:
                        in_quote = False
                        cursor += 1
                else:
                    cursor += 1
            elif text[cursor] == "'":
                in_quote = True
                cursor += 1
            elif text.startswith("}}", cursor):
                spans.append((start, cursor + 2, text[start + 3 : cursor]))
                index = cursor + 2
                closed = True
                break
            elif text.startswith("${{", cursor):
                raise ReuseKeyError(f"unclosed expression in {text.strip()}")
            else:
                cursor += 1
        if not closed:
            raise ReuseKeyError(f"unclosed expression in {text.strip()}")
    expressions = [expr for _, _, expr in spans]
    whole_single = (
        len(spans) == 1
        and text[: spans[0][0]].strip() == ""
        and text[spans[0][1] :].strip() == ""
    )
    return expressions, whole_single


def _balanced_parens(code: str) -> bool:
    """Return whether parentheses are balanced without ever going negative."""
    depth = 0
    for ch in code:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _check_seed_fallback_args(args: str, expression: str) -> None:
    """Validate format(...) arguments inside a keyed-seed fallback."""
    fallback = re.sub(r"'(?:[^']|'')*'", "''", args)
    for name, call in IDENTIFIER.findall(fallback):
        if call or not known_value(name, ("github.run_id", "strategy.job-index")):
            raise ReuseKeyError(f"no key holds {name} in {expression}")


def _validate_seed_expression(expression: str, seed_kind: str) -> bool:
    """Structurally validate a complete keyed-seed expression.

    Returns True when the whole expression is an allowed keyed-seed form where
    a nonempty keyed seed prevents the run-dependent fallback (raising
    ReuseKeyError if its guard or fallback args are unkeyed), or False when
    the caller must check the expression normally without seed exceptions.
    """
    stripped = expression.strip()
    if seed_kind == "campaign":
        match = CAMPAIGN_SEED.fullmatch(stripped)
        if match is None:
            return False
        _check_seed_fallback_args(match.group(1), stripped)
        return True
    if seed_kind == "step":
        match = STEP_SEED.fullmatch(stripped)
        if match is not None:
            _check_seed_fallback_args(match.group(1), stripped)
            return True
        guarded = GUARDED_STEP_SEED.fullmatch(stripped)
        if guarded is not None:
            guard_expr = guarded.group("guard").strip()
            guard_code = re.sub(r"'(?:[^']|'')*'", "''", guard_expr)
            if not _balanced_parens(guard_code) or "||" in guard_code:
                return False
            for name, call in IDENTIFIER.findall(guard_code):
                if not (name in FUNCTIONS if call else known_value(name, ())):
                    raise ReuseKeyError(f"no key holds {name} in {stripped}")
            seed_match = STEP_SEED.fullmatch(guarded.group("seed"))
            assert seed_match is not None
            _check_seed_fallback_args(seed_match.group(1), stripped)
            return True
    return False


def check_expressions(
    text: str, allowed: Collection[str] | None = (), *, seed_kind: str = ""
) -> None:
    """Refuse a workflow text whose expressions use a value outside the key.

    allowed lists the run's own values that the text can use, or is None for a
    text that can use all of them. seed_kind permits only the verified complete
    single-interpolation seed fallback form for a real seed field ("step" or
    "campaign").
    """
    interpolated, whole_single = _extract_expressions(text)
    conditions = CONDITION.findall(text)
    whole_seed = bool(seed_kind) and whole_single and not conditions
    for expression in interpolated + conditions:
        if whole_seed and _validate_seed_expression(expression, seed_kind):
            continue
        code = re.sub(r"'(?:[^']|'')*'", "''", expression)
        for name, call in IDENTIFIER.findall(code):
            if not (name in FUNCTIONS if call else known_value(name, allowed)):
                raise ReuseKeyError(f"no key holds {name} in {expression.strip()}")


def workflow_fields(
    value: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[str, str]]:
    """Return the name and the text of each field of a job, an action or a step.

    The name leaves out the position in a list, like that of a step.
    """
    if isinstance(value, Mapping):
        for name, item in value.items():
            yield from workflow_fields(item, (*path, str(name)))
    elif isinstance(value, list):
        for item in value:
            yield from workflow_fields(item, path)
    else:
        yield ".".join(path), str(value)


def step_identity(step: Mapping[str, Any]) -> str:
    """Return the stable identity of a workflow or composite-action step."""
    for field in ("id", "name", "uses"):
        if value := step.get(field):
            return str(value)
    return "<step>"


def _is_manual_step(owner: str, step: Mapping[str, Any]) -> bool:
    """Validate a step's `if` interpolation shape before filtering manual-only steps."""
    if "if" not in step:
        return False
    text = str(step["if"])
    if "${{" in text:
        exprs, whole = _extract_expressions(text)
        if not whole:
            where = step_identity(step)
            raise ReuseKeyError(
                f"if field in {owner}/{where} mixes expressions and text"
            )
        inner = exprs[0].strip()
    else:
        inner = text.strip()
    return MANUAL.fullmatch(inner) is not None


def check_fields(owner: str, definition: Mapping[str, Any]) -> None:
    """Refuse a job, action or shared workflow where an unkeyed value has an effect."""
    outer = {name: value for name, value in definition.items() if name != "steps"}
    all_steps = definition.get("steps", [])
    seen_steps: set[str] = set()
    for step in all_steps:
        where = step_identity(step)
        if "run" in step and "uses" in step:
            raise ReuseKeyError(f"step {where} in {owner} has both run and uses")
        if where != "<step>":
            if where in seen_steps:
                raise ReuseKeyError(f"duplicate step identity {where} in {owner}")
            seen_steps.add(where)
    if owner in PINNED_ACTION_OUTPUTS:
        outputs = definition.get("outputs")
        if not isinstance(outputs, Mapping):
            raise ReuseKeyError(f"{owner} must define its outputs map")
        for output_name, expected in PINNED_ACTION_OUTPUTS[owner].items():
            entry = outputs.get(output_name)
            if (
                not isinstance(entry, Mapping)
                or str(entry.get("value", "")).strip() != expected
            ):
                raise ReuseKeyError(f"{owner} output {output_name} must be {expected}")
    steps = [step for step in all_steps if not _is_manual_step(owner, step)]
    has_reuse_step = False
    for where, part in [("", outer), *((step_identity(s), s) for s in steps)]:
        for name, text in workflow_fields(part):
            allowed = RUN_VALUES.get((owner, where, name), ())
            seed_kind = SEED_FIELDS.get((owner, where, name), "")
            if seed_kind == "step" and not has_reuse_step:
                seed_kind = ""
            if (
                where == "reuse"
                and name.startswith("with.")
                and part.get("uses") != "./.github/actions/sim-reuse"
            ):
                allowed = ()
            if (
                where
                and name == "with.name"
                and any(u in allowed for u in UNKEYED_MATRIX)
                and not str(part.get("uses", "")).startswith("actions/upload-artifact@")
            ):
                allowed = ()
            if name == "if":
                if "${{" not in text:
                    text = f"${{{{ {text} }}}}"
                elif not _extract_expressions(text)[1]:
                    raise ReuseKeyError(
                        f"if field in {owner}/{where or '<outer>'} mixes expressions and text"
                    )
            check_expressions(text, allowed, seed_kind=seed_kind)
            if name == "run":
                for statement in RUN_STATEMENTS.get((owner, where), ()):
                    text = text.replace(statement, "")
                if found := set(RUN_ENVIRONMENT.findall(text)) - CONSTANT_ENVIRONMENT:
                    raise ReuseKeyError(f"no key holds {min(found)} in a step")
        if (
            where == "reuse"
            and part.get("id") == "reuse"
            and part.get("uses") == "./.github/actions/sim-reuse"
            and "if" not in part
        ):
            has_reuse_step = True


@dataclasses.dataclass(frozen=True)
class SimulationJob:
    """One matrix row of a simulation job, as the planner selected it."""

    job: str
    label: str
    row: Mapping[str, Any]
    settings: list[dict[str, Any]]
    # Registry entries of the row's tests, in the order they were collected,
    # and the directories in sw/apps that build their programs.
    tests: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    applications: frozenset[str] = frozenset()
    # Everything that pytest collects for the row: each test's parameters, id,
    # marks and whether it skips. The entries of those that skip.
    collected: tuple[Any, ...] = ()
    skipped: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    # The row as GitHub evaluates it, if the key leaves out a part of it or
    # adds to it.
    matrix: Mapping[str, Any] | None = None

    @property
    def name(self) -> str:
        """Identify the row among all jobs."""
        return f"{self.job}/{self.label}"


def required_evidence(job: str, row: Mapping[str, Any]) -> list[str]:
    """Return a pattern for each file that a pass of a row must leave.

    The job of a reused row uploads the same files again.
    """
    shard = row.get("shard")
    covered = row.get("coverage") == 1
    if job == "test-verilator":
        covered = row["mem_config"] in row["shard"]["coverage"]
    elif job == "test-pa-width" and isinstance(shard, Mapping):
        covered = row["capacity_gib"] in shard["coverage"]
    patterns = {
        "test-pa-width": ["tests/results/pa.json"],
        "test-arch-compliance": ["architecture.jsonl"],
        "test-riscv-tests": ["architecture.jsonl"],
        "test-rvv": [f"rvv-v{row.get('vlen')}-{row.get('index')}.zip"],
    }.get(job, [])
    return patterns + (["coverage-job/*.dat"] if covered else [])


def push_context(tools_id: str, lifetime: str, block: str) -> dict[str, Any]:
    """Return the tool image and the block of main runs that share passes.

    ci_main_runs.py names a block by the number of the run that began it.
    """
    if not tools_id or not lifetime or not block.isdigit():
        raise ReuseKeyError("no tool image identity or main run count given")
    return {"tools": tools_id, "lifetime": lifetime, "block": int(block)}


def row_digest(row: Mapping[str, Any]) -> str:
    """Identify a matrix row. GitHub writes a whole number without a fraction."""

    def plain(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {name: plain(item) for name, item in value.items()}
        if isinstance(value, list):
            return [plain(item) for item in value]
        whole = isinstance(value, float) and value.is_integer()
        return int(value) if whole else value

    return canonical_digest(plain(row))[:16]


class KeyMaker:
    """Compute the keys of one push from its checkout and push_context."""

    def __init__(
        self,
        checkout: Checkout,
        workflow: Mapping[str, Any],
        context: Mapping[str, Any],
        registry: Mapping[str, Any],
    ) -> None:
        """Read what the keys share."""
        self.checkout = checkout
        self.workflow = workflow
        self.context = dict(context)
        self.registry = registry
        self.runner = digest(runner_code(checkout.text(RUNNER)).encode())
        self.budgets = [
            json.loads(checkout.text(name)) for name in (PROGRAM_BUDGETS, UNIT_BUDGETS)
        ]
        self._uses: dict[str, set[str]] = {}
        self._files: dict[tuple[str, ...], tuple[dict[str, str], set[str]]] = {}
        self._views: dict[str, dict[str, list[str]]] = {}
        self._definitions: dict[str, dict[str, Any]] = {}

    def definition(self, job: str) -> dict[str, Any]:
        """Return the workflow text of a job and the jobs it needs.

        It leaves out the matrix, because the key holds the job's row.
        """
        if job not in self._definitions:
            jobs = self.workflow["jobs"]
            needed: dict[str, Any] = {}
            pending = [job]
            while pending:
                name = pending.pop()
                if name not in needed:
                    fields = jobs[name].items()
                    needed[name] = {k: v for k, v in fields if k != "strategy"}
                    needs = jobs[name].get("needs", [])
                    pending += [needs] if isinstance(needs, str) else needs
            shared = {
                str(k): v
                for k, v in self.workflow.items()
                if str(k) not in UNSHARED_FIELDS
            }
            self._definitions[job] = {"shared": shared, "jobs": needed}
        return self._definitions[job]

    def view(self, job: str) -> dict[str, list[str]]:
        """Return the scripts and local actions that a job's definition names.

        It refuses a definition with an effect that no key holds.
        """
        if job in self._views:
            return self._views[job]
        # Only the planner reads YAML. The commands on the runner do not.
        import yaml  # type: ignore[import-untyped]

        scripts: set[str] = set()
        actions: set[str] = set()
        for name, definition in self.definition(job)["jobs"].items():
            text = "\n".join(strings(definition))
            if name in BY_RESULT:
                check_expressions(text, None)
                continue
            # The key has no matrix, but its expression chooses the rows.
            check_fields(name, self.workflow["jobs"][name])
            actions.update(LOCAL_ACTION.findall(text))
            scripts |= self.checkout.paths(text)
        prefixes = tuple(f"{name}/" for name in actions)
        for path in self.checkout.entries:
            if path.startswith(prefixes):
                text = self.checkout.text(path)
                scripts |= self.checkout.paths(text)
                if path.endswith((".yml", ".yaml")):
                    action = yaml.safe_load(text)
                    if not isinstance(action, Mapping) or not isinstance(
                        action.get("runs"), Mapping
                    ):
                        raise ReuseKeyError(f"malformed action definition {path}")
                    owner = PurePosixPath(path).parent.as_posix()
                    check_fields(
                        owner,
                        {
                            **action["runs"],
                            "inputs": action.get("inputs"),
                            "outputs": action.get("outputs"),
                        },
                    )
        check_fields("workflow", self.definition(job)["shared"])
        if job == "test-rvv":
            scripts.update(RVV_SUITE_FILES)
        roots = sorted(p for p in scripts if p.endswith(".py") or p in HOST_ALLOWLISTS)
        self._views[job] = {
            "roots": [p for p in roots if not p.startswith(NOT_LOADED)],
            "actions": sorted(actions),
            "applications": sorted(JOBS.get(job, ())),
        }
        return self._views[job]

    def used_tests(self, path: str) -> set[str]:
        """Return the registry entries that a file's code looks up.

        Its pytest functions are separate tests. A lookup of a name that the
        file does not spell out can return any entry, so all of them count.
        """
        if path not in self._uses:
            text = self.checkout.text(path)
            uses: set[str] = set()
            # Parsing every file would take most of the planner's time.
            named = any(name in text for name in (*REGISTRY_NAMES, "for_test"))
            for statement in ast.parse(text).body if named else ():
                name = getattr(statement, "name", "")
                if isinstance(statement, ast.FunctionDef) and name.startswith("test_"):
                    continue
                uses |= registry_lookups(statement)
            self._uses[path] = set(self.registry) if "" in uses else uses
        return self._uses[path]

    def selected(self, job: SimulationJob) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the registry entries a row uses and what the row's job sees.

        A job that is not planned from the registry can also run one of its
        entries, like TestRIG.
        """
        tests = dict(job.tests)
        while True:
            # A name that starts with a dot is in the package cocotb_tests.
            benches = {
                re.sub(r"^cocotb_tests(?=\.)", "", name)
                for config in tests.values()
                for name in config.python_test_module.split(",")
            }
            row = {
                "benches": sorted(benches),
                "applications": sorted(job.applications),
            }
            chosen = (job.job, *row["benches"], "", *row["applications"])
            if chosen not in self._files:
                files = self.checkout.files(joined(self.view(job.job), row))
                if missing := {bench_file(name) for name in benches} - files.keys():
                    raise ReuseKeyError(f"{min(missing)} is not a tracked bench")
                uses: set[str] = set()
                for path in files:
                    if path.endswith(".py") and path not in OWN_TESTS_ONLY:
                        uses |= self.used_tests(path)
                self._files[chosen] = files, uses
            files, uses = self._files[chosen]
            if uses <= tests.keys():
                return tests, {**row, "files": files}
            tests.update({name: self.registry[name] for name in sorted(uses)})

    def entries(self, tests: Mapping[str, Any]) -> list[Any]:
        """Return each test's name, registry entry and scheduling budgets."""
        entries = []
        for name, config in tests.items():
            entry = dataclasses.asdict(config)
            budgets = [
                [
                    budget.get("case_seconds", {}).get(name),
                    budget.get("case_seconds", {}).get("bram", {}).get(name),
                    budget.get("case_seconds", {}).get("ddr", {}).get(name),
                    budget.get("case_memory_peak_bytes", {}).get(name),
                    budget.get("toplevel_memory_peak_bytes", {}).get(
                        entry["hdl_toplevel_module"]
                    ),
                ]
                for budget in self.budgets
            ]
            entries.append([name, entry, budgets])
        return entries

    def values(self, job: SimulationJob, tests: Mapping[str, Any]) -> str:
        """Return the digest of a job's inputs besides its files and its row."""
        # Registry entries and TestRIG settings hold absolute checkout paths.
        cases = json.dumps(
            [
                job.settings,
                self.entries(tests),
                job.collected,
                self.entries(job.skipped),
            ],
            sort_keys=True,
            default=repr,
        )
        return canonical_digest(
            {
                **self.context,
                "job": job.job,
                "definition": json.dumps(self.definition(job.job), sort_keys=True),
                "cases": cases.replace(f"{self.checkout.root}/", "<root>/"),
                "runner": self.runner,
            }
        )

    def plan(self, job: SimulationJob) -> dict[str, Any]:
        """Return a row's key and what its job needs to compute it again."""
        tests, view = self.selected(job)
        evidence = required_evidence(job.job, job.row)
        common = self.values(job, tests)
        row = {"label": job.label, "row": dict(job.row), "evidence": evidence}
        values = canonical_digest([common, row])
        entry = {
            "key": files_key(values, view["files"]),
            "values": values,
            "matrix": row_digest(job.row if job.matrix is None else job.matrix),
            "evidence": evidence,
            "benches": view["benches"],
            "applications": view["applications"],
        }
        return {**entry, "campaign": files_key(common, view["files"])}

    def key(self, job: SimulationJob) -> str:
        """Return a row's key."""
        key: str = self.plan(job)["key"]
        return key


def bench_file(name: str) -> str:
    """Return the file of a planned row's bench."""
    package = "verif/cocotb_tests" if name.startswith(".") else "tests/"
    return f"{package}{name.replace('.', '/')}.py"


def joined(family: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
    """Return what a row's job sees, from its job's part and its own."""
    return {
        "roots": [*family["roots"], *(bench_file(name) for name in row["benches"])],
        "actions": family["actions"],
        "applications": sorted({*family["applications"], *row["applications"]}),
    }


def strings(value: Any) -> list[str]:
    """Return the strings in a parsed workflow, with their field names."""
    if isinstance(value, Mapping):
        return [text for v in value.values() for text in strings(v)]
    if isinstance(value, list):
        return [text for v in value for text in strings(v)]
    return [str(value)]


def files_key(values: str, files: Mapping[str, str]) -> str:
    """Return the key of a job from the digest of its values and its files.

    The values already hold what the job uses of the files in BY_VALUE, so only
    the modes of these enter here.
    """
    keyed = {
        path: entry.partition(" ")[0] if path in BY_VALUE else entry
        for path, entry in files.items()
    }
    return canonical_digest([SCHEMA, SALT, values, keyed])


def seed_from(key: str) -> str:
    """Return the seed that a key gives its simulations."""
    return f"sim-{key[:32]}"


def main_plan(
    maker: KeyMaker, jobs: Iterable[SimulationJob], fresh: Iterable[str], reuse: bool
) -> dict[str, Any]:
    """Return what the build-docker job passes on to look up every row.

    The fresh rows always run in a whole checkout. The shards of the vector
    campaign share one seed, which its report compares, so it cannot depend on
    the shard.
    """
    plan: dict[str, Any] = {BUILDER: {**maker.view(BUILDER), "rows": {}}}
    campaigns = set()
    for job in jobs:
        if job.job not in plan:
            plan[job.job] = {**maker.view(job.job), "rows": {}}
        row = maker.plan(job)
        campaign = row.pop("campaign")
        if job.job == "test-rvv":
            campaigns.add(seed_from(campaign))
        plan[job.job]["rows"][job.label] = row
    if len(campaigns) > 1:
        raise ReuseKeyError("the shards of the vector campaign differ in their inputs")
    for name in fresh:
        job_name, _, label = name.partition("/")
        plan[job_name]["rows"][label] = {}
    return {
        "planned": True,
        "enabled": reuse,
        "commit": maker.checkout.commit,
        "context": maker.context,
        "campaign_seed": campaigns.pop() if reuse and campaigns else "",
        "jobs": plan,
    }


def behaviour(environment: Mapping[str, str]) -> dict[str, str]:
    """Return the environment variables that can change a simulation.

    The wrapper's own lists name what it passes to the image.
    """
    source = ast.parse((ROOT / WRAPPER).read_text())
    names = {
        node.value
        for statement in source.body
        if ModuleSource.names(statement)
        & {"FORWARDED_ENV_NAMES", "COCOTB_ENV_NAMES", "WORKFLOW_ENV_NAMES"}
        for node in ast.walk(statement)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    names |= {*CACHE_COMPILER_ENV_VARS, "SIM", "MAKEFLAGS"}
    return {
        name: value
        for name, value in sorted(environment.items())
        if (name in names or name.startswith(BEHAVIOUR_PREFIXES))
        and name not in RUN_VARIABLES
        and (name != RUNTIME_SWITCH or value == "1")
    }


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def job_key(planned: str, environment: Mapping[str, str]) -> str:
    """Return a job's key from its planned key and its environment."""
    return canonical_digest([planned, dict(environment)])


def prefix(key: str, kind: str = "pass") -> str:
    """Return the start of the names of a key's cache entries."""
    return f"sim-{kind}-v{SCHEMA}-{key}-"


def cache_entry(key: str, kind: str = "pass") -> str:
    """Return the name of the cache entry that this attempt of this run saves."""
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    return f"{prefix(key, kind)}{run}-{attempt}"


def read_json(path: Path) -> Any:
    """Return a JSON file's value, or None if there is no readable file."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def copy(source: Path, target: Path) -> str:
    """Copy an evidence file and return the digest of the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return digest(target.read_bytes())


def write_record(root: Path, record: Mapping[str, Any]) -> None:
    """Write the only file of the state directory."""
    shutil.rmtree(root / STATE, ignore_errors=True)
    (root / STATE).mkdir(parents=True)
    text = json.dumps(record, indent=1, sort_keys=True)
    (root / STATE / "record.json").write_text(text + "\n")


def named_origin(origin: Any) -> bool:
    """Return whether a record describes the run and the commit that passed."""
    return (
        isinstance(origin, dict)
        and origin.keys() == {"run_url", "commit", "ref"}
        and all(isinstance(value, str) and value for value in origin.values())
        and re.fullmatch(r"[0-9a-f]{40}", origin["commit"]) is not None
    )


def wrong_evidence(evidence: Any, required: Iterable[str], saved: Path) -> str:
    """Return how the saved files differ from what a pass must leave, or nothing."""
    if not isinstance(evidence, dict):
        return "the record lists no evidence"
    patterns = list(required)
    matches = [
        [path for path in evidence if fnmatch.fnmatchcase(path, pattern)]
        for pattern in patterns
    ]
    if any(len(found) != 1 for found in matches) or len(evidence) != len(patterns):
        return "the record does not list the evidence that the job leaves"
    for path, value in evidence.items():
        file = saved / path
        if ".." in PurePosixPath(path).parts or not file.resolve().is_relative_to(
            saved.resolve()
        ):
            return f"the evidence path {path} is outside the record"
        if (
            file.is_symlink()
            or not file.is_file()
            or digest(file.read_bytes()) != value
        ):
            return f"the evidence file {path} is missing or changed"
    return ""


def refusal(record: Any, matched: str, selection: Mapping[str, Any]) -> str:
    """Return why the cache has no usable record of a pass, or nothing.

    CI passes the name of the entry that it restored, which is empty if there
    was none or the restore failed.
    """
    if not matched:
        return "no earlier run recorded a pass with its key"
    if not isinstance(record, dict) or record.keys() != RECORD_FIELDS:
        return "the record is incomplete"
    expected = {
        "schema": SCHEMA,
        "test": selection["test"],
        "key": selection["key"],
        "entry": matched,
    }
    if any(record[field] != value for field, value in expected.items()):
        return "the record belongs to another entry"
    if type(record["attempt"]) is not int or not named_origin(record["origin"]):
        return "the record does not name the job that passed"
    return ""


def superseded(
    record: Mapping[str, Any], selection: Mapping[str, Any], runs: Mapping[int, Run]
) -> str:
    """Return why a recorded pass may not be the job's last result, or nothing.

    runs is GitHub's list with every attempt of this job. No run that is older
    than the first one of the block has the key, so the list must reach back to
    that one. It must show this job as running, which proves that it is current
    and that it has the job under this name.

    An attempt that ended before the recorded one began is older. All others
    must have passed, whatever their key was. A job that waits for a machine
    has not decided anything.
    """
    if not covers(runs, selection["context"]["block"]):
        return "GitHub does not list every run since the block began"
    if len({run.id for run in runs.values()}) != len(runs):
        return "GitHub lists a CI run ID more than once"
    all_attempt_ids: set[int] = set()
    attempts: dict[int, Attempt] = {}
    own_run: int | None = None
    for run in runs.values():
        for attempt in run.attempts:
            if attempt.id in all_attempt_ids:
                return "GitHub lists a job attempt more than once"
            all_attempt_ids.add(attempt.id)
            if bad_attempt := validate_attempt(attempt):
                return bad_attempt
            if not run.push:
                continue
            attempts[attempt.id] = attempt
            if attempt.id == selection["attempt"]:
                own_run = run.number
    own = attempts.pop(selection["attempt"], None)
    if own is None or own.status != "IN_PROGRESS" or own_run is None:
        return "GitHub does not list this job as running"
    if own_run < selection["context"]["block"]:
        return "GitHub does not list every run since the block began"
    recorded = attempts.get(record["attempt"])
    if recorded is None or not recorded.passed or not recorded.started:
        return "GitHub does not list the job that recorded the pass as passed"
    recorded_started = parse_timestamp(recorded.started)
    for attempt in attempts.values():
        if attempt.waiting:
            continue
        if attempt.completed is None:
            return "another attempt of the job has not ended"
        attempt_completed = parse_timestamp(attempt.completed)
        if attempt_completed >= recorded_started and not attempt.passed:
            return "a later attempt of the job did not pass"
    return ""


@dataclasses.dataclass(frozen=True)
class Decision:
    """What a job does, and why. For a reused job, the reason is the pass."""

    run: bool
    reason: str


def decide(
    root: Path,
    selection: Mapping[str, Any],
    matched: str,
    forced: bool,
    listed: Callable[[], Mapping[int, Run]],
) -> Decision:
    """Decide whether a job with a key runs.

    A reused job puts the evidence of the earlier pass where the upload steps
    expect it. It records nothing, so it cannot hide what another job recorded.
    listed asks GitHub for the attempts of the job. Only a job that would
    otherwise be reused needs them.
    """
    record = read_json(root / STATE / "record.json")
    known = ""
    reason = refusal(record, matched, selection)
    if not reason:
        known = describe_origin(record["origin"])
        if forced:
            reason = "every simulation is forced"
        elif canary(selection["test"], selection["commit"]):
            reason = f"it is a canary for the pass in {known}"
        else:
            saved = root / EVIDENCE
            reason = wrong_evidence(record["evidence"], selection["evidence"], saved)
    if not reason:
        try:
            reason = superseded(record, selection, listed())
        except RunListError as error:
            reason = str(error)
    if reason:
        shutil.rmtree(root / EVIDENCE, ignore_errors=True)
        write_selection(root, {**selection, "known": known})
        return Decision(True, reason)
    for path in record["evidence"]:
        copy(root / EVIDENCE / path, root / path)
    return Decision(False, known)


def prune(root: Path, plan: Mapping[str, Any], view: Mapping[str, Any]) -> Checkout:
    """Delete the tracked files that a planned job does not see."""
    checkout = Checkout(root)
    if checkout.commit != plan["commit"]:
        raise ReuseKeyError(f"the planner read {plan['commit']}, not {checkout.commit}")
    files = checkout.files(view)
    if "values" in view and files_key(view["values"], files) != view["key"]:
        raise ReuseKeyError("the job and the planner select different files")
    removed = checkout.prune(files)
    print(f"Kept {len(files)} tracked files and deleted the {removed} others")
    return checkout


def verify(root: Path, selection: Mapping[str, Any]) -> list[str]:
    """Check that a job has the checkout and the environment of its key.

    It returns the submodules that have a checkout, and raises ReuseKeyError if
    anything differs. The selection names those that an earlier check found.
    """
    try:
        checkout = Checkout(root, selection.get("submodules", ()))
        if checkout.commit != selection["commit"]:
            raise ReuseKeyError("the checkout has another commit")
        files = checkout.files(selection)
        altered = checkout.altered(files)
        submodules = checkout.submodules()
    except OSError as error:
        raise ReuseKeyError(f"a file of its key is gone: {error}") from error
    if altered:
        raise ReuseKeyError(
            f"{len(altered)} paths differ from its key, first {altered[0]}"
        )
    if files_key(selection["values"], files) != selection["planned"]:
        raise ReuseKeyError("its files give another key")
    if behaviour(os.environ) != selection["environment"]:
        raise ReuseKeyError("its environment differs from its key")
    return submodules


def collect_evidence(root: Path, required: Iterable[str]) -> dict[str, str]:
    """Copy the files that a pass must leave to the cached directory."""
    shutil.rmtree(root / EVIDENCE, ignore_errors=True)
    digests = {}
    for pattern in required:
        # The workflow uploads a directory with all its files.
        name = pattern.rpartition("/")[0] + "/*" if "*" in pattern else pattern
        found = sorted(root.glob(name))
        if (
            len(found) != 1
            or found[0].is_symlink()
            or not found[0].is_file()
            or not found[0].match(pattern)
        ):
            raise ReuseKeyError(f"the job did not leave exactly one {pattern}")
        path = found[0].relative_to(root).as_posix()
        digests[path] = copy(found[0], root / EVIDENCE / path)
    return digests


# ---------------------------------------------------------------------------
# CI commands
# ---------------------------------------------------------------------------


def write_selection(root: Path, selection: Mapping[str, Any]) -> None:
    """Save what a job that simulates looked up, for its later steps."""
    (root / SELECTION).parent.mkdir(exist_ok=True)
    (root / SELECTION).write_text(json.dumps(selection) + "\n")


def planned_row(
    plan: Mapping[str, Any], job: str, label: str, matrix: str
) -> dict[str, Any]:
    """Return what a row's job sees and its planned key.

    It is empty if the row always runs in a whole checkout, or if GitHub gave
    the job another matrix row than the planner. A label that the planner does
    not list fails the job.
    """
    if not plan["planned"]:
        return {}
    family = plan["jobs"][job]
    row = family["rows"][label]
    if not row:
        return {}
    if row_digest(json.loads(matrix)) != row["matrix"]:
        print(f"::warning::The matrix row of {job}/{label} is not the planned one")
        return {}
    return {
        **{name: row[name] for name in ("key", "values", "evidence")},
        **joined(family, row),
    }


def command_select(arguments: argparse.Namespace) -> int:
    """Print the key, the seed and the cache entries that a job looks up."""
    plan = json.loads(arguments.plan)
    row = planned_row(plan, arguments.job, arguments.label, arguments.matrix)
    key = seed = ""
    if row and plan["enabled"]:
        key = job_key(row["key"], behaviour(os.environ))
        seed = seed_from(row["key"])
    write_output("key", key)
    write_output("seed", seed)
    write_output("prefix", prefix(key) if key else "")
    evidence = key and row["evidence"]
    write_output("evidence", prefix(key, "evidence") if evidence else "")
    return 0


def command_decide(arguments: argparse.Namespace) -> int:
    """Decide whether a job runs, and delete the files that it does not see."""
    plan = json.loads(arguments.plan)
    row = planned_row(plan, arguments.job, arguments.label, arguments.matrix)
    name = f"{arguments.job}/{arguments.label}"
    decision = Decision(True, "it does not reuse passes in this run")
    if row and plan["enabled"]:
        environment = behaviour(os.environ)
        number = arguments.attempt
        selection = {
            "test": name,
            "key": job_key(row["key"], environment),
            "planned": row["key"],
            "commit": plan["commit"],
            "context": plan["context"],
            "environment": environment,
            "attempt": int(number) if number.isdigit() else 0,
            **{k: v for k, v in row.items() if k != "key"},
        }
        # A person who reruns a job asks for its simulation.
        forced = arguments.force == "true" or os.environ["GITHUB_RUN_ATTEMPT"] != "1"
        decision = decide(
            ROOT,
            selection,
            arguments.matched,
            forced,
            lambda: workflow_runs(arguments.name, ROOT),
        )
    if row and decision.run:
        prune(ROOT, plan, row)
    text = (
        f"`{name}` runs: {decision.reason}."
        if decision.run
        else f"`{name}` is reused. The same simulation passed in {decision.reason}."
    )
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            stream.write(text + "\n")
    write_output("run", "true" if decision.run else "false")
    return 0


def builder_view(view: Mapping[str, Any], models: Any) -> dict[str, Any]:
    """Keep the generated-vector suite only for its own model batches.

    Sharing a checkout across these batches would expose a file outside
    some consumers' keys. Refuse that plan before pruning.
    """
    if not isinstance(models, list) or not models:
        raise ReuseKeyError("expected a nonempty model batch")
    for model in models:
        if not isinstance(model, dict) or set(model) not in (
            {"key", "config"},
            {"key", "native"},
            {"key", "vlen"},
        ):
            raise ReuseKeyError("unknown simulator build inputs")
    generated = ["vlen" in model for model in models]
    if any(generated) and not all(generated):
        raise ReuseKeyError("mixed generated-vector and other models")
    roots = set(view["roots"])
    if all(generated):
        roots.update(RVV_SUITE_FILES)
    return {**view, "roots": sorted(roots)}


def command_prune(arguments: argparse.Namespace) -> int:
    """Delete the files that the job that builds the simulators does not see."""
    plan = json.loads(arguments.plan)
    if plan["planned"]:
        view = plan["jobs"][BUILDER]
        if "MODELS" in os.environ:
            view = builder_view(view, json.loads(os.environ["MODELS"]))
        elif os.environ.get("GITHUB_JOB") == BUILDER:
            raise ReuseKeyError("no model batch for the shared builder")
        else:
            # A standalone prune without a specific batch keeps both sets.
            view = {**view, "roots": [*view["roots"], *RVV_SUITE_FILES]}
        prune(ROOT, plan, view)
    return 0


def command_begin(_arguments: argparse.Namespace) -> int:
    """Check a job's checkout after its last download, before it simulates.

    A job without a key has nothing to check. A checkout that differs does not
    stop the job, but then its pass is not recorded.
    """
    if (selection := read_json(ROOT / SELECTION)) is None:
        return 0
    try:
        submodules = verify(ROOT, selection)
    except ReuseKeyError as error:
        print(f"::warning::{selection['test']} cannot record a pass: {error}")
        return 0
    write_selection(ROOT, {**selection, "submodules": submodules})
    return 0


def command_record(arguments: argparse.Namespace) -> int:
    """Record a pass. A refused record does not fail the job.

    Any other end needs no record, because GitHub lists it.
    """
    selection = json.loads((ROOT / SELECTION).read_text())
    name, known = selection["test"], selection["known"]
    shutil.rmtree(ROOT / STATE, ignore_errors=True)
    if arguments.status != "success":
        if known and arguments.status == "failure":
            print(
                f"::error::{name} failed although the same simulation passed in "
                f"{known}. Its key misses an input, or the simulation is not "
                "deterministic."
            )
        return 0
    try:
        if "submodules" not in selection:
            raise ReuseKeyError("its checkout was not checked before it simulated")
        verify(ROOT, selection)
        record = {
            "schema": SCHEMA,
            "test": name,
            "key": selection["key"],
            "entry": cache_entry(selection["key"]),
            "attempt": selection["attempt"],
            "origin": environment_origin(),
        }
        if not record["attempt"] or not named_origin(record["origin"]):
            raise ReuseKeyError("the environment does not name the job and its run")
        record["evidence"] = collect_evidence(ROOT, selection["evidence"])
    except ReuseKeyError as error:
        print(f"::warning::{name} passed but records nothing: {error}")
        return 0
    write_record(ROOT, record)
    write_output("pass", record["entry"])
    if record["evidence"]:
        write_output("evidence", cache_entry(selection["key"], "evidence"))
    print(f"{name} can record its pass")
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    """Run a CI helper command."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler, text in (
        ("select", command_select, "print a job's key and seed"),
        ("decide", command_decide, "decide whether a job runs"),
        ("prune", command_prune, "keep what the simulator builds see"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--plan", required=True, help="the planner's sim_keys")
        if name != "prune":
            command.add_argument("--job", required=True)
            command.add_argument("--label", required=True, help="the planner's row")
            command.add_argument(
                "--matrix", required=True, help="GitHub's row, as JSON"
            )
        if name == "decide":
            command.add_argument(
                "--matched", required=True, help="the restored cache entry, or nothing"
            )
            command.add_argument("--force", choices=["true", "false"], required=True)
            command.add_argument(
                "--name", required=True, help="the job's name in GitHub's list"
            )
            command.add_argument(
                "--attempt", required=True, help="GitHub's number of this attempt"
            )
        command.set_defaults(handler=handler)
    begin = commands.add_parser("begin", help="check a job before it simulates")
    begin.set_defaults(handler=command_begin)
    record = commands.add_parser("record", help="record a pass")
    record.add_argument(
        "--status", choices=["success", "failure", "cancelled"], required=True
    )
    record.set_defaults(handler=command_record)
    arguments = parser.parse_args(None if argv is None else list(argv))
    return int(arguments.handler(arguments))


if __name__ == "__main__":
    sys.exit(main())
