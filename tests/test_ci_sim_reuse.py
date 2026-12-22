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

"""Check the keys, records and decisions that let a push reuse a simulation.

Most tests use a small repository with one program and one bench. The tests of
the workflow and of a push's keys use this checkout.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest

import ci_reuse
import ci_sim_plan
import ci_sim_reuse as reuse
import rvv_ci
from ci_matrix import expand_matrix, workflow
from ci_verilator import aperture_matrix, job_matrix
from test_run_cocotb import CocotbRunConfig

ROOT = Path(__file__).resolve().parents[1]
CI = workflow()
CI_JOBS = CI["jobs"]
CONTEXT: dict[str, Any] = {"tools": "image-1", "lifetime": "5", "block": 2}
# File times long before any job.
PAST = 1_700_000_000 * 10**9

# ---------------------------------------------------------------------------
# A small repository with one simulation job
# ---------------------------------------------------------------------------

RUNNER = '''\
"""Run the benches."""

import os

TEST_REGISTRY = {"cpu": 1}
TEST_REGISTRY["other"] = 2
for _width in (1, 2):
    TEST_REGISTRY[f"wide_{_width}"] = _width


def run(name):
    """Run a bench."""
    return os.environ[name]
'''
STEPS = [
    {"uses": "./.github/actions/sim-models"},
    {"run": "pytest tests/test_run_cocotb.py"},
]
WORKFLOW = {
    "env": {"FROST_OPTION": "1"},
    "jobs": {
        "build-sim-models": {"steps": [{"run": "make models"}]},
        "test-verilator": {"strategy": {"matrix": "rows"}, "steps": STEPS},
        "test-pa-width": {"strategy": {"matrix": "rows"}, "steps": STEPS},
        "test-formal": {"steps": [{"uses": "./.github/actions/proofs"}]},
    },
}
UNIT_BUDGETS = {
    "case_seconds": {"cpu": 10, "other": 20},
    "case_memory_peak_bytes": {"cpu": 100, "other": 200},
    "toplevel_memory_peak_bytes": {"cpu": 1000, "other_top": 2000},
}
PROGRAM_BUDGETS = {"case_seconds": {"bram": {"cpu": 1}, "ddr": {"cpu": 2, "other": 3}}}
# The image runs this in place of the planner.
PLANNER = '''\
"""Plan the test job."""

import json
from dataclasses import dataclass

from ci_sim_reuse import ROOT, KeyMaker, SimulationJob


@dataclass
class Config:
    """A registry entry."""

    hdl_toplevel_module: str = "cpu"


def push_vectors():
    """Return no vector shards."""
    return []


def key_maker(checkout, context):
    """Read the workflow for the keys of a push."""
    text = (ROOT / ".github/workflows/ci.yml").read_text()
    return KeyMaker(checkout, json.loads(text), context)


def reuse_jobs(jobs, vectors):
    """Describe the test job."""
    applications = frozenset({"hello"})
    row = {"workers": 4}
    cases = [{"SOURCES": f"{ROOT}/hw/rtl/cpu.sv"}]
    tests = {"cpu": Config()}
    return [
        SimulationJob("test-verilator", "bram/CPU", row, cases, tests, applications)
    ]
'''
# A stand-in for the wrapper, which would start the image.
WRAPPER = """\
#!/bin/sh
while [ "$1" != run ]; do shift; done
shift
exec "$@"
"""
FILES = {
    ".github/actions/proofs/action.yml": "runs: {}\n",
    ".github/actions/sim-models/action.yml": "runs: {}\n",
    ".github/workflows/ci.yml": json.dumps(WORKFLOW),
    ".gitignore": "/.ci-sim-reuse/\n/results/\n",
    "Dockerfile": "FROM scratch\n",
    "README.md": "# FROST\n",
    "asic/sram/ram.sv": "module ram; endmodule\n",
    "asic/orfs.py": "",
    "boards/x3/build.tcl": "exit\n",
    "boards/x3/top.sv": "module top; endmodule\n",
    "docs/guide.txt": "guide\n",
    "formal/cpu.sby": "[tasks]\n",
    "fpga/build/build.py": "",
    "hw/README.md": "# RTL\n",
    "hw/rtl/cpu.f": "hw/rtl/cpu.sv\n",
    "hw/rtl/cpu.sv": "module cpu; endmodule\n",
    "hw/sim/cpu.vlt": "`verilator_config\n",
    "pyproject.toml": "[tool.pytest]\n",
    "scripts/frost.py": WRAPPER,
    "sw/apps/common.mk": "CC = gcc\n",
    "sw/apps/hello/Makefile": "include ../shared/rules.mk\n",
    "sw/apps/hello/README.md": "# Hello\n",
    "sw/apps/hello/main.c": "int main(void) { return 0; }\n",
    "sw/apps/other/main.c": "int other;\n",
    "sw/apps/shared/rules.mk": "all:\n",
    "sw/common/link.ld": "SECTIONS {}\n",
    "tests/Makefile": "all:\n",
    "tests/ci_sim_plan.py": PLANNER,
    "tests/fixtures/ci_real_program_budgets.json": json.dumps(PROGRAM_BUDGETS),
    "tests/fixtures/ci_unit_budgets.json": json.dumps(UNIT_BUDGETS),
    "tests/fixtures/ci_yosys_budgets.json": "{}\n",
    "tests/helper.py": "VALUE = 1\n",
    "tests/test_run_cocotb.py": RUNNER,
    "verif/cocotb_tests/test_cpu.py": "import helper\n",
    "verif/cocotb_tests/test_other.py": "",
    "verif/cocotb_tests/unit/test_alu.py": "",
    "verif/models/bus.py": "",
}
# The runner host and the image import these from the checkout.
MODULES = ("ci_reuse.py", "ci_sim_models.py", "ci_sim_reuse.py", "sby_config.py")
SUBMODULE = "linux/opensbi"
NAME = "test-verilator/bram/CPU"
EVIDENCE = "results/outcome.json"
# What the test job reads outside its key, besides the runner.
READ = ("tests/helper.py", "verif/cocotb_tests/test_cpu.py")


def git(root: Path, *arguments: str) -> str:
    """Run Git in a test repository and return its output."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(
        ["git", "-C", str(root), *identity, *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def mark_unread(root: Path) -> None:
    """Give every tracked file the times of a fresh checkout."""
    for path in git(root, "ls-files", "-z").split("\0")[:-1]:
        if (root / path).is_file():
            os.utime(root / path, ns=(PAST, PAST))


def mark_read(root: Path, paths: Iterable[str]) -> None:
    """Give files the access time of a read."""
    for path in paths:
        os.utime(root / path, ns=(PAST + 1, PAST))


def commit(root: Path) -> None:
    """Commit every change in a test repository."""
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "change")
    mark_unread(root)


def edit(root: Path, path: str, text: str | None) -> None:
    """Write or remove a file and commit the change."""
    if text is None:
        (root / path).unlink()
    else:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    commit(root)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create the small repository."""
    root = tmp_path_factory.mktemp("template") / "checkout"
    for path, text in FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for name in MODULES:
        shutil.copyfile(ROOT / "tests" / name, root / "tests" / name)
    (root / "scripts/frost.py").chmod(0o755)
    (root / SUBMODULE).mkdir(parents=True)
    git(root, "init", "-q")
    entry = f"160000,{'1' * 40},{SUBMODULE}"
    git(root, "update-index", "--add", "--cacheinfo", entry)
    commit(root)
    return root


@pytest.fixture
def repository(template: Path, tmp_path: Path) -> Path:
    """Return a copy of the small repository."""
    root = tmp_path / "checkout"
    shutil.copytree(template, root)
    mark_unread(root)
    return root


def simulation(root: Path, **changes: Any) -> reuse.SimulationJob:
    """Describe the test job in a checkout."""
    job = reuse.SimulationJob(
        "test-verilator",
        "bram/CPU",
        {"mem_config": "bram", "workers": 4},
        [{"SOURCES": f"{root}/hw/rtl/cpu.sv"}],
        {"cpu": CocotbRunConfig("cocotb_tests.test_cpu", "cpu", "hello")},
        frozenset({"hello"}),
    )
    return dataclasses.replace(job, **changes)


def maker(root: Path, context: Mapping[str, Any] = CONTEXT) -> reuse.KeyMaker:
    """Read a test repository for its keys."""
    text = json.loads((root / ".github/workflows/ci.yml").read_text())
    return reuse.KeyMaker(reuse.Checkout(root), text, context)


def key(root: Path, context: Mapping[str, Any] = CONTEXT, **changes: Any) -> str:
    """Return the test job's key."""
    return maker(root, context).key(simulation(root, **changes))


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,text",
    [
        ("hw/rtl/cpu.sv", "module cpu(input clk); endmodule\n"),
        ("hw/rtl/cpu.sv", None),
        ("hw/rtl/added.sv", "module added; endmodule\n"),
        ("hw/rtl/cpu.f", "hw/rtl/cpu.sv\nhw/rtl/added.sv\n"),
        ("hw/sim/cpu.vlt", "`verilator_config\nlint_off\n"),
        ("asic/sram/ram.sv", "module ram(input clk); endmodule\n"),
        ("boards/x3/top.sv", "module top(input clk); endmodule\n"),
        ("Dockerfile", "FROM scratch\nRUN true\n"),
        ("pyproject.toml", "[tool.pytest]\naddopts = '-x'\n"),
        ("scripts/frost.py", WRAPPER + "true\n"),
        ("sw/common/link.ld", "SECTIONS { }\n"),
        ("sw/apps/common.mk", "CC = clang\n"),
        ("sw/apps/hello/main.c", "int main(void) { return 1; }\n"),
        ("sw/apps/hello/added.c", ""),
        ("sw/apps/shared/rules.mk", "all: hello\n"),  # named by hello's Makefile
        ("tests/Makefile", "all: cpu\n"),
        ("tests/ci_sim_models.py", ""),  # builds the simulators
        ("tests/fixtures/added.json", "{}\n"),
        (".github/actions/sim-models/action.yml", "runs: {using: node}\n"),
        # Python or pytest could load these, although no file names them.
        ("conftest.py", ""),
        ("tests/conftest.py", ""),
        ("verif/cocotb_tests/conftest.py", ""),
        ("verif/models/__init__.py", ""),
        ("tests/json.py", ""),
        ("verif/cocotb_tests.py", ""),
        ("verif/cocotb_tests/unit.py", ""),
        ("tests/helper.py", None),
    ],
)
def test_key_changes_with_each_input_file(
    repository: Path, path: str, text: str | None
) -> None:
    """An edited, added or removed input gives the job another key."""
    before = key(repository)
    edit(repository, path, text)
    assert key(repository) != before


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "hw/README.md",
        "sw/apps/hello/README.md",
        "docs/guide.txt",
        "formal/cpu.sby",
        "formal/added.py",
        "fpga/build/build.py",
        "asic/orfs.py",
        "boards/x3/build.tcl",
        "sw/apps/other/main.c",
        "tests/fixtures/ci_yosys_budgets.json",
        "tests/formal_define_inputs.json",
        ".github/actions/proofs/action.yml",
        # The record compares the Python files that the job read.
        "tests/helper.py",
        "verif/models/bus.py",
        "verif/cocotb_tests/test_cpu.py",
        # A test module that no file names is not loaded.
        "tests/test_added.py",
        "verif/cocotb_tests/test_added.py",
        "verif/cocotb_tests/unit/test_added.py",
    ],
)
def test_key_leaves_out_what_the_job_does_not_use(repository: Path, path: str) -> None:
    """Edits that cannot change the job's result keep its key."""
    before = key(repository)
    edit(repository, path, "changed\n")
    assert key(repository) == before


def test_key_changes_with_a_file_mode_and_a_submodule_commit(
    repository: Path,
) -> None:
    """Neither shows in the contents of a tracked file."""
    keys = {key(repository)}
    (repository / "sw/apps/hello/main.c").chmod(0o755)
    commit(repository)
    keys.add(key(repository))
    entry = f"160000,{'2' * 40},{SUBMODULE}"
    git(repository, "update-index", "--cacheinfo", entry)
    git(repository, "commit", "-q", "-m", "submodule")
    keys.add(key(repository))
    assert len(keys) == 3


@pytest.mark.parametrize(
    "path,old,new,changed",
    [
        ("tests/test_run_cocotb.py", "os.environ[name]", "os.getenv(name)", True),
        ("tests/test_run_cocotb.py", "import os", "import os, sys", True),
        # Only the entries of the job's own tests enter its key, by value.
        ("tests/test_run_cocotb.py", '{"cpu": 1}', '{"cpu": 1, "new": 3}', False),
        ("tests/test_run_cocotb.py", '["other"] = 2', '["other"] = 3', False),
        ("tests/test_run_cocotb.py", "in (1, 2)", "in (1, 2, 3)", False),
        # Other code can use the name that this loop leaves behind.
        ("tests/test_run_cocotb.py", "_width", "width", True),
        ("tests/fixtures/ci_unit_budgets.json", '"cpu": 10,', '"cpu": 11,', True),
        ("tests/fixtures/ci_unit_budgets.json", '"cpu": 100,', '"cpu": 101,', True),
        ("tests/fixtures/ci_unit_budgets.json", '"cpu": 1000', '"cpu": 1001', True),
        ("tests/fixtures/ci_unit_budgets.json", '"other": 20', '"other": 21', False),
        ("tests/fixtures/ci_real_program_budgets.json", '"cpu": 1', '"cpu": 9', True),
        ("tests/fixtures/ci_real_program_budgets.json", '"cpu": 2', '"cpu": 9', True),
        (
            "tests/fixtures/ci_real_program_budgets.json",
            '"other": 3',
            '"other": 9',
            False,
        ),
        (".github/workflows/ci.yml", '"FROST_OPTION": "1"', '"X": "1"', True),
        (".github/workflows/ci.yml", "make models", "make all", True),
        (".github/workflows/ci.yml", "pytest tests", "pytest -x tests", True),
        # The job's row enters by value.
        (".github/workflows/ci.yml", '"matrix": "rows"', '"matrix": "all"', False),
        (".github/workflows/ci.yml", "actions/proofs", "actions/other", False),
    ],
)
def test_key_takes_the_relevant_part_of_a_shared_file(
    repository: Path, path: str, old: str, new: str, changed: bool
) -> None:
    """The runner, the budgets and the workflow serve many jobs."""
    before = key(repository)
    text = (repository / path).read_text()
    assert old in text
    edit(repository, path, text.replace(old, new))
    assert (key(repository) != before) is changed


def test_key_changes_with_each_value(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image, the block of runs, the row and the settings enter the key."""
    keys = [key(repository)]
    assert key(repository) == keys[0]
    for name, value in (("tools", "image-2"), ("lifetime", "6"), ("block", 3)):
        keys.append(key(repository, {**CONTEXT, name: value}))
    job = simulation(repository)
    config = job.tests["cpu"]
    changes: list[dict[str, Any]] = [
        {"job": "test-pa-width"},
        {"label": "ddr/CPU"},
        {"row": {**job.row, "workers": 5}},
        {"settings": []},
        {"settings": [{"SOURCES": f"{repository}/hw/rtl/added.sv"}]},
        {"tests": {}},
        {"tests": {"renamed": config}},
        {"tests": {"cpu": config, "second": config}},
        {"tests": {"second": config, "cpu": config}},
        {"applications": frozenset({"hello", "other"})},
    ]
    for change in changes:
        keys.append(key(repository, **change))
    for name in ("SALT", "SCHEMA"):
        with monkeypatch.context() as patch:
            patch.setattr(reuse, name, "changed")
            keys.append(key(repository))
    assert len(set(keys)) == len(keys)


def test_key_holds_every_field_of_a_registry_entry(repository: Path) -> None:
    """A changed program, bench, build argument or cycle budget is a new key."""
    config = simulation(repository).tests["cpu"]
    keys = {key(repository)}
    fields = dataclasses.fields(config)
    for field in fields:
        value = getattr(config, field.name)
        changed: Any = f"{value}x"
        if isinstance(value, bool):
            changed = not value
        elif isinstance(value, tuple):
            changed = (*value, ("NAME", "1"))
        tests = {"cpu": dataclasses.replace(config, **{field.name: changed})}
        keys.add(key(repository, tests=tests))
    assert len(keys) == len(fields) + 1


def test_key_is_independent_of_the_checkout_path(
    repository: Path, tmp_path: Path
) -> None:
    """The runner host and the image have the checkout in different places."""
    other = tmp_path / "another/place"
    shutil.copytree(repository, other)
    assert key(other) == key(repository)


def test_key_needs_the_directory_of_each_application(repository: Path) -> None:
    """An application without sources would leave its inputs out of the key."""
    with pytest.raises(ci_reuse.ReuseKeyError, match="missing"):
        key(repository, applications=frozenset({"missing"}))


@pytest.mark.parametrize(
    "statement,listing",
    [
        ("TEST_REGISTRY = {}", True),
        ("TEST_REGISTRY: dict = {}", True),
        ("TEST_REGISTRY['cpu'] = 1", True),
        ("UNIT_TESTS_IN_JOB_B = ('cpu',)", True),
        ("for _n in range(2): TEST_REGISTRY[_n] = _n", True),
        ("for n in range(2): TEST_REGISTRY[n] = n", False),
        ("for _n in range(2): OTHER[_n] = _n", False),
        ("LIMIT = 3", False),
        ("TEST_REGISTRY.update(cpu=1)", False),
        ("def run(): TEST_REGISTRY['cpu'] = 1", False),
    ],
)
def test_registry_statement(statement: str, listing: bool) -> None:
    """Only a statement that does nothing but list tests is left out."""
    assert reuse.registry_statement(ast.parse(statement).body[0]) is listing


def test_push_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A push uses the passes of its block, or of the last finished first run."""

    def block(count: str) -> int:
        context = reuse.push_context("image-1", count, "5")
        assert context["tools"] == "image-1" and context["lifetime"] == "5"
        return int(context["block"])

    period = ci_reuse.FULL_RUN_PERIOD
    monkeypatch.delenv("FROST_REUSE_NO_RTL", raising=False)
    assert [block(str(n)) for n in (0, period - 1, period, period + 1)] == [0, 0, 1, 1]
    # The run with the newest count may still be the only one of its block.
    monkeypatch.setenv("FROST_REUSE_NO_RTL", "true")
    assert [block(str(n)) for n in (0, period - 1, period, period + 1)] == [0, 0, 0, 1]
    for arguments in (("", "1", "5"), ("image-1", "", "5"), ("image-1", "1", "")):
        with pytest.raises(ci_reuse.ReuseKeyError):
            reuse.push_context(*arguments)
    with pytest.raises(ci_reuse.ReuseKeyError):
        reuse.push_context("image-1", "-1", "5")


# ---------------------------------------------------------------------------
# Decisions and records
# ---------------------------------------------------------------------------


def commit_id(chosen: bool) -> str:
    """Return a commit that picks the test job as a canary, or one that does not."""
    names = (ci_reuse.digest(str(n).encode())[:40] for n in range(1000))
    return next(name for name in names if ci_reuse.canary(NAME, name) is chosen)


def decide(root: Path, forced: bool = False, chosen: bool = False) -> tuple[bool, str]:
    """Decide whether the test job runs."""
    return reuse.decide(root, NAME, key(root), commit_id(chosen), forced, CONTEXT)


def selection(root: Path) -> dict[str, Any]:
    """Return what decide saved for a job that runs."""
    saved: dict[str, Any] = json.loads((root / reuse.SELECTION).read_text())
    return saved


def pass_job(root: Path, read: Iterable[str] = READ) -> None:
    """Run the test job, record its pass and leave a fresh checkout."""
    assert decide(root)[0]
    (root / EVIDENCE).parent.mkdir(exist_ok=True)
    (root / EVIDENCE).write_text("passed\n")
    files = {reuse.RUNNER, "hw/rtl/cpu.sv", *read}
    job = simulation(root)
    reuse.record_pass(root, selection(root), job, maker(root), files, ["results"])
    shutil.rmtree(root / "results")


def test_pass_is_reused_with_its_evidence(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second push gets the first one's files and does not simulate."""
    monkeypatch.setenv("FROST_REUSE_RUN_URL", "https://example.invalid/runs/1")
    assert decide(repository) == (True, "no earlier run recorded a result for its key")
    pass_job(repository)
    edit(repository, "README.md", "# Changed\n")
    run, origin = decide(repository)
    assert not run and "https://example.invalid/runs/1" in origin
    assert (repository / EVIDENCE).read_text() == "passed\n"


@pytest.mark.parametrize(
    "path,text,run",
    [
        ("tests/helper.py", "VALUE = 2\n", True),
        ("tests/helper.py", None, True),
        ("verif/cocotb_tests/test_cpu.py", "import helper, json\n", True),
        ("verif/cocotb_tests/test_cpu.py", None, True),
        ("hw/rtl/cpu.sv", "module cpu(input clk); endmodule\n", True),
        ("sw/apps/hello/main.c", "int main(void) { return 1; }\n", True),
        ("verif/cocotb_tests/test_other.py", "VALUE = 1\n", False),
        ("verif/models/bus.py", "VALUE = 1\n", False),
        ("formal/cpu.sby", "[tasks]\nbmc\n", False),
    ],
)
def test_changed_input_runs_the_job_again(
    repository: Path, path: str, text: str | None, run: bool
) -> None:
    """A pass stands for the files that the job read, and for no others."""
    pass_job(repository)
    edit(repository, path, text)
    assert decide(repository)[0] is run


def test_read_file_is_compared_with_its_mode(repository: Path) -> None:
    """A Python file that becomes executable or a link is a changed file."""
    pass_job(repository)
    (repository / "verif/cocotb_tests/test_cpu.py").chmod(0o755)
    commit(repository)
    run, reason = decide(repository)
    assert run and "test_cpu.py" in reason


def change_record(**fields: Any) -> Callable[[Path], None]:
    """Return an edit of the restored record."""

    def change(store: Path) -> None:
        record = json.loads((store / "record.json").read_text())
        (store / "record.json").write_text(json.dumps({**record, **fields}))

    return change


@pytest.mark.parametrize(
    "damage",
    [
        shutil.rmtree,
        lambda store: (store / "record.json").unlink(),
        lambda store: (store / "record.json").write_text("{"),
        lambda store: (store / "record.json").write_text("[]"),
        change_record(schema=0),
        change_record(test="test-verilator/bram/Other"),
        change_record(key="0" * 64),
        change_record(status="failure"),
        change_record(status="cancelled"),
        change_record(status=None),
        change_record(origin=None),
        change_record(python={}),
        change_record(python=None),
        change_record(evidence=None),
        change_record(evidence={EVIDENCE: "0" * 64}),
        change_record(evidence={"../../../README.md": "0" * 64}),
        change_record(evidence={"/etc/hostname": "0" * 64}),
        lambda store: (store / "evidence" / EVIDENCE).unlink(),
        lambda store: (store / "evidence" / EVIDENCE).write_text("failed\n"),
    ],
)
def test_unusable_record_runs_the_job(
    repository: Path, damage: Callable[[Path], None]
) -> None:
    """A missing, damaged or foreign record never replaces a simulation."""
    pass_job(repository)
    damage(repository / reuse.STORE)
    assert decide(repository)[0]
    # Nothing of the refused record is left for the job to save again.
    assert not (repository / reuse.STORE).exists()
    assert selection(repository)["known"] == ""
    assert not (repository / EVIDENCE).exists()


def test_canary_and_forced_run_keep_the_known_pass(repository: Path) -> None:
    """Both simulate again although the record is valid, and name its run."""
    for options in ({"chosen": True}, {"forced": True}):
        pass_job(repository)
        run, reason = decide(repository, **options)
        assert run and ("canary" in reason) is ("chosen" in options)
        assert selection(repository)["known"]
        # The choice depends only on the commit and the job.
        store = repository / reuse.STORE
        assert not store.exists()
    pass_job(repository)
    assert [decide(repository)[0] for _ in range(3)] == [False] * 3


def test_canary_picks_one_job_in_twenty() -> None:
    """Every commit picks its canaries by a fixed rule."""
    names = [ci_reuse.digest(str(n).encode())[:40] for n in range(4000)]
    chosen = [ci_reuse.canary(NAME, name) for name in names]
    assert chosen == [ci_reuse.canary(NAME, name) for name in names]
    assert 150 < sum(chosen) < 250
    # Two jobs are not always picked together.
    assert chosen != [ci_reuse.canary(f"{NAME}s", name) for name in names]


def test_read_files_come_from_access_times(repository: Path) -> None:
    """A read moves a file's access time past its modification time."""
    checkout = reuse.Checkout(repository)
    started = PAST + 10**9
    assert checkout.read_files(started) == set()
    mark_read(repository, ["tests/helper.py", "sw/apps/hello/main.c"])
    assert checkout.read_files(started) == {"tests/helper.py", "sw/apps/hello/main.c"}


def test_unreliable_access_times_are_refused(repository: Path) -> None:
    """A written, removed or compiled file does not show whether it was read."""
    checkout = reuse.Checkout(repository)
    started = PAST + 10**9
    helper = repository / "tests/helper.py"
    os.utime(helper, ns=(started, started))
    with pytest.raises(ci_reuse.ReuseKeyError, match="written during the job"):
        checkout.read_files(started)
    os.utime(helper, ns=(PAST, PAST))
    compiled = repository / "tests/__pycache__/helper.cpython-314.pyc"
    compiled.parent.mkdir(exist_ok=True)
    compiled.touch()
    with pytest.raises(ci_reuse.ReuseKeyError, match="compiled before the job"):
        checkout.read_files(started)
    mark_read(repository, ["tests/helper.py"])
    assert checkout.read_files(started) == {"tests/helper.py"}
    helper.unlink()
    with pytest.raises(ci_reuse.ReuseKeyError, match="disappeared"):
        checkout.read_files(started)


@pytest.mark.parametrize(
    "path",
    [
        "docs/guide.txt",
        "formal/cpu.sby",
        "hw/README.md",
        "boards/x3/build.tcl",
        "sw/apps/other/main.c",
        ".github/actions/proofs/action.yml",
    ],
)
def test_read_outside_the_key_records_nothing(repository: Path, path: str) -> None:
    """A file that the key's rules miss costs a simulation and hides nothing."""
    assert decide(repository)[0]
    with pytest.raises(ci_reuse.ReuseKeyError, match=re.escape(path)):
        pass_job(repository, [*READ, path])
    assert not (repository / reuse.STORE).exists()
    assert decide(repository)[0]


def test_refusal_names_only_a_few_files(repository: Path) -> None:
    """A step that reads the whole checkout must not flood the job's log."""
    keyed = maker(repository).inputs(simulation(repository))["files"]
    checkout = reuse.Checkout(repository)
    extra = {f"formal/proof_{n}.sby" for n in range(1000)}
    with pytest.raises(ci_reuse.ReuseKeyError, match="1000 in all, first") as error:
        reuse.python_inputs({reuse.RUNNER, *extra}, keyed, reuse.RUNNER, checkout)
    assert len(str(error.value)) < 300


def test_simulation_jobs_load_no_formal_helper() -> None:
    """A change to the formal helpers must not run every simulation again."""
    modules = (
        "ci_parallel",
        "ci_sim_models",
        "ci_sim_reuse",
        "rvv_ci",
        "test_arch_compliance",
        "test_riscv_tests",
        "test_riscv_torture",
        "test_run_cocotb",
        "test_testrig",
    )
    code = f"import sys, {', '.join(modules)}\nprint(*sys.modules)"
    loaded = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT / "tests",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert {"ci_reuse", *modules} <= set(loaded)
    assert not {"formal_predicates", "sby_config", "slang_frontend"} & set(loaded)


def test_missing_access_times_record_nothing(repository: Path) -> None:
    """Every job reads its runner, so a runner that shows no read keeps none."""
    keyed = maker(repository).inputs(simulation(repository))["files"]
    checkout = reuse.Checkout(repository)
    with pytest.raises(ci_reuse.ReuseKeyError, match="keeps no access times"):
        reuse.python_inputs(set(READ), keyed, reuse.RUNNER, checkout)


def test_record_needs_the_key_of_the_runner_host(repository: Path) -> None:
    """A checkout that changed during the job records nothing."""
    assert decide(repository)[0]
    saved = selection(repository)
    edit(repository, "hw/rtl/cpu.sv", "module cpu(input clk); endmodule\n")
    with pytest.raises(ci_reuse.ReuseKeyError, match="different keys"):
        reuse.record_pass(
            repository,
            saved,
            simulation(repository),
            maker(repository),
            {reuse.RUNNER, *READ},
            [],
        )
    assert not (repository / reuse.STORE).exists()


def test_record_needs_the_evidence(repository: Path) -> None:
    """A later push uploads the evidence again, so a pass must have left it."""
    (repository / "empty").mkdir()
    (repository / "link").symlink_to(repository / "README.md")
    for name in ("missing", "empty", "link"):
        with pytest.raises(ci_reuse.ReuseKeyError, match=f"no evidence in {name}"):
            reuse.evidence_files(repository, [name])
    assert reuse.evidence_files(repository, ["sw/common", "Dockerfile"]) == [
        "Dockerfile",
        "sw/common/link.ld",
    ]


# ---------------------------------------------------------------------------
# The composite actions
# ---------------------------------------------------------------------------


class Runner:
    """Run the actions' shell in a test repository, as a hosted job does."""

    PLAN = (
        "import json, ci_sim_plan, ci_sim_reuse as reuse\n"
        f"maker = ci_sim_plan.key_maker(reuse.Checkout(reuse.ROOT), {CONTEXT!r})\n"
        "jobs = ci_sim_plan.reuse_jobs({}, [])\n"
        "print(json.dumps(reuse.main_plan(maker, jobs, ['test-verilator/bram/Fresh'])))"
    )

    def __init__(self, root: Path) -> None:
        """Plan the job."""
        self.root = root
        self.output = ""
        self.environment = {
            **os.environ,
            "PYTHONPATH": str(root / "tests"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "GITHUB_JOB": "test-verilator",
            "LABEL": "bram/CPU",
            "GITHUB_SHA": commit_id(False),
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(root.parent / "output"),
            "GITHUB_STEP_SUMMARY": str(root.parent / "summary"),
            "FROST_SIM_REUSE_FORCE": "false",
            "FROST_REUSE_RUN_URL": "https://example.invalid/runs/1",
        }
        self.environment["PLAN"] = self.python(self.PLAN)
        mark_unread(root)

    def python(self, code: str) -> str:
        """Run Python code in the checkout and return its output."""
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=self.root,
            env=self.environment,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def action(self, name: str, **variables: str) -> dict[str, str]:
        """Run an action's shell steps and return their outputs."""
        path = ROOT / ".github/actions" / name / "action.yml"
        outputs = Path(self.environment["GITHUB_OUTPUT"])
        outputs.write_text("")
        self.output = ""
        for step in workflow(path)["runs"]["steps"]:
            if "run" in step:
                assert step["shell"] == "bash"
                self.output += subprocess.run(
                    ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
                    + [step["run"]],
                    cwd=self.root,
                    env={**self.environment, **variables},
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
        return dict(line.split("=", 1) for line in outputs.read_text().splitlines())

    def simulate(self) -> None:
        """Leave the traces of a job that ran."""
        mark_read(self.root, [reuse.RUNNER, *READ, "hw/rtl/cpu.sv"])
        (self.root / EVIDENCE).parent.mkdir(exist_ok=True)
        (self.root / EVIDENCE).write_text("passed\n")


def test_actions_record_and_reuse_a_pass(repository: Path) -> None:
    """Follow a job over several pushes through the shell of both actions."""
    runner = Runner(repository)
    store = repository / reuse.STORE

    first = runner.action("sim-reuse")
    assert first["run"] == "true" and first["seed"] == reuse.seed_from(first["key"])
    runner.simulate()
    recorded = runner.action("sim-record", STATUS="failure", EVIDENCE="results")
    assert recorded == {"save": "true"} and "::error::" not in runner.output
    # A push after a failure simulates, whatever passed before it.
    assert runner.action("sim-reuse")["run"] == "true"
    assert "did not pass" in runner.output

    runner.simulate()
    assert runner.action("sim-record", STATUS="success", EVIDENCE="results") == {
        "save": "true"
    }, runner.output
    record = json.loads((store / "record.json").read_text())
    assert record["status"] == "success" and set(READ) <= record["python"].keys()
    shutil.rmtree(repository / "results")
    mark_unread(repository)
    saved = repository.parent / "cache"
    shutil.copytree(store, saved)

    reused = runner.action("sim-reuse")
    assert reused == {**first, "run": "false"}
    assert (repository / EVIDENCE).read_text() == "passed\n"
    assert "https://example.invalid/runs/1" in runner.output

    # Another attempt, a commit message or a canary runs the job again. If it
    # passes there is nothing to save, and if it does not, later pushes run it.
    for variables, status in (
        ({"FROST_SIM_REUSE_FORCE": "true"}, "success"),
        ({"GITHUB_RUN_ATTEMPT": "2"}, "cancelled"),
        ({"GITHUB_SHA": commit_id(True)}, "failure"),
    ):
        shutil.copytree(saved, store, dirs_exist_ok=True)
        assert runner.action("sim-reuse", **variables)["run"] == "true"
        outputs = runner.action("sim-record", STATUS=status, EVIDENCE="results")
        assert outputs == ({} if status == "success" else {"save": "true"})
        assert ("::error::" in runner.output) == (status == "failure")
    assert runner.action("sim-reuse")["run"] == "true"
    assert "did not pass" in runner.output


def test_refused_record_does_not_fail_the_job(repository: Path) -> None:
    """A pass that cannot be recorded is still a pass, and is not saved."""
    runner = Runner(repository)
    assert runner.action("sim-reuse")["run"] == "true"
    runner.simulate()
    mark_read(repository, ["docs/guide.txt"])
    assert not runner.action("sim-record", STATUS="success", EVIDENCE="results")
    assert "::warning::" in runner.output and "docs/guide.txt" in runner.output


def test_actions_without_a_key(repository: Path) -> None:
    """Pull requests, manual runs and the calibration row always simulate."""
    runner = Runner(repository)
    for variables in ({"PLAN": '{"enabled":false}'}, {"LABEL": "bram/Fresh"}):
        assert runner.action("sim-reuse", **variables) == {
            "key": "",
            "seed": "",
            "run": "true",
        }
        assert not (repository / reuse.SELECTION).exists()
    with pytest.raises(subprocess.CalledProcessError):
        runner.action("sim-reuse", LABEL="bram/Unknown")


# ---------------------------------------------------------------------------
# The keys of a push
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def plan() -> dict[str, Any]:
    """Return what the planner passes to the jobs of a push."""
    vectors = json.dumps({"include": ci_sim_plan.push_vectors()})
    command = [sys.executable, "tests/ci_sim_plan.py", "--full", "true"]
    command += ["--event", "push", "--vectors", vectors, "--image-root", "/workspace"]
    command += ["--reuse", "true", "--tools-id", CONTEXT["tools"], "--main-run", "21"]
    command += ["--main-lifetime", CONTEXT["lifetime"]]
    result = subprocess.run(
        command,
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if k != "FROST_REUSE_NO_RTL"},
        check=True,
        capture_output=True,
        text=True,
    )
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines())
    # The jobs pass this output in one environment variable, which Linux limits
    # to 128 KiB.
    assert len(outputs["sim_keys"]) < 100_000
    keys: dict[str, Any] = json.loads(outputs["sim_keys"])
    return keys


@pytest.fixture(scope="module")
def push() -> tuple[reuse.KeyMaker, list[reuse.SimulationJob]]:
    """Describe the jobs of a push, as a job that records its pass does."""
    keys = ci_sim_plan.key_maker(reuse.Checkout(ROOT), CONTEXT)
    jobs = ci_sim_plan.reuse_jobs(keys.workflow["jobs"], ci_sim_plan.push_vectors())
    return keys, jobs


def matrix_rows(job: str) -> list[dict[str, Any]]:
    """Return the rows of a job's matrix on a push."""
    if job == "test-verilator":
        return list(expand_matrix(job_matrix(coverage_only=False)))
    if job == "test-pa-width":
        return list(aperture_matrix()["include"])
    if job == "test-rvv":
        return ci_sim_plan.push_vectors()
    return list(expand_matrix(CI_JOBS[job]["strategy"]["matrix"]))


def row_label(job: str, index: int, row: dict[str, Any]) -> str:
    """Evaluate the label that a row passes to its lookup step."""

    def value(match: re.Match[str]) -> str:
        found: Any = {"strategy": {"job-index": index}, "matrix": row}
        for name in match[1].split("."):
            found = found[name]
        return str(found)

    lookup = CI_JOBS[job]["steps"][1]
    return re.sub(r"\$\{\{ ([\w.-]+) \}\}", value, lookup["with"]["label"])


def test_plan_lists_every_row_of_a_push(plan: dict[str, Any]) -> None:
    """A lookup fails if the planner and the workflow name a row differently."""
    assert plan["enabled"] and plan["context"] == CONTEXT
    assert plan["jobs"].keys() == reuse.JOBS.keys()
    fresh = set()
    for job, planned in plan["jobs"].items():
        rows = matrix_rows(job)
        labels = [row_label(job, index, row) for index, row in enumerate(rows)]
        assert len(set(labels)) == len(labels)
        assert set(labels) == planned.keys(), job
        fresh |= {f"{job}/{label}" for label in labels if not planned[label]["key"]}
    # This row captures the calibration trace of its commit.
    assert fresh == {
        f"test-verilator/bram/{row['shard']['name']}"
        for row in matrix_rows("test-verilator")
        if row["mem_config"] == "bram" and "calibration_test" in row["shard"]
    }
    assert len(fresh) == 1


def test_image_computes_the_planned_keys(
    plan: dict[str, Any], push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]]
) -> None:
    """A job records its pass only if both computations agree on its key."""
    keys, jobs = push
    planned = {
        f"{job}/{label}": entry["key"]
        for job, rows in plan["jobs"].items()
        for label, entry in rows.items()
        if entry["key"]
    }
    computed = {job.name: keys.key(job) for job in jobs}
    assert computed == planned and len(jobs) == len(computed)
    assert len(set(computed.values())) == len(computed)


def test_seeds_come_from_the_keys(plan: dict[str, Any]) -> None:
    """Equal keys repeat a simulation, and the campaign's shards share a seed."""
    for job, rows in plan["jobs"].items():
        for entry in rows.values():
            if job == "test-rvv":
                assert entry["seed"] == plan["campaign_seed"] != ""
            elif entry["key"]:
                assert entry["seed"] == reuse.seed_from(entry["key"])
            else:
                assert not entry["seed"]
    for job in ("test-rvv", "rvv-campaign-report"):
        assert "sim_keys).campaign_seed ||" in json.dumps(CI_JOBS[job])


def test_vector_shards_do_not_depend_on_the_count() -> None:
    """A job that records its pass plans the shards without the run's count."""
    steps = CI_JOBS["build-docker"]["steps"]
    (step,) = (step for step in steps if step.get("id") == "rvv")
    slices = int(step["env"]["SLICES_PER_MAIN_RUN"])
    for count in (0, 1, 7, 20, 133):
        shards = rvv_ci.matrix("rotation", count, "", slices)
        assert shards == ci_sim_plan.push_vectors()


def test_keys_hold_all_shared_inputs(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """All RTL, build files and submodule commits enter each key of a push."""
    keys, jobs = push
    entries = keys.checkout.entries
    shared = {
        path
        for path, entry in entries.items()
        if entry.startswith("160000")
        or (path.startswith(("hw/", "asic/sram/")) and not path.endswith(".md"))
        # The record holds the Python files that a job reads outside hw/.
        or (
            path.startswith(("sw/common/", "sw/lib/"))
            and not path.endswith((".md", ".py"))
        )
    }
    shared |= {"Dockerfile", "pyproject.toml", "scripts/frost.py", "tests/Makefile"}
    assert len(shared) > 100 and shared <= entries.keys()
    for job in jobs:
        files = keys.inputs(job)["files"]
        assert shared <= files.keys(), job.name
        programs = {f"sw/apps/{name}/" for name in keys.applications(job)}
        assert files.keys() >= {
            path
            for path in entries
            if path.startswith(tuple(programs)) and not path.endswith(".md")
        }
        assert not any(path.endswith(".md") for path in files)
    assert sum(bool(job.applications) for job in jobs) > 50
    assert all(job.tests for job in jobs if job.job == "test-verilator")


def test_rules_name_tracked_files(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """A rule for a moved file would leave its new place to another rule."""
    checkout = push[0].checkout
    for prefix in reuse.UNREAD:
        assert any(path.startswith(prefix) for path in checkout.entries), prefix
    witnesses = {rule.witness for rule in reuse.JOBS.values()}
    named = {*reuse.STATIC_PYTHON, *reuse.BY_VALUE, *witnesses}
    assert named <= checkout.entries.keys()
    # A static witness would show a read of the key's files, not of the job.
    assert not witnesses & checkout.static


def test_runner_code_leaves_out_only_test_lists() -> None:
    """Every function, class and setting of the runner enters the keys."""
    source = (ROOT / reuse.RUNNER).read_text()
    kept = ast.parse(reuse.runner_code(source)).body
    dropped = [n for n in ast.parse(source).body if reuse.registry_statement(n)]
    assert len(kept) + len(dropped) == len(ast.parse(source).body)
    assert {type(node) for node in dropped} <= {ast.Assign, ast.AnnAssign, ast.For}
    names = set().union(*map(ci_reuse.ModuleSource.names, dropped))
    assert names == reuse.REGISTRY_NAMES
    for node in dropped:
        calls = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        }
        # The entries that these helpers return enter the keys by value.
        assert not calls & {"exec", "eval", "open", "setattr"}


# ---------------------------------------------------------------------------
# The workflow
# ---------------------------------------------------------------------------

NOT_REUSED = "steps.reuse.outputs.run != 'false'"
MANUAL_ONLY = "github.event_name == 'workflow_dispatch'"
CALIBRATION_ONLY = "matrix.shard.calibration_test"
# Values of the run or its commit, which a key does not hold.
RUN_VALUE = re.compile(r"github\.(?:run_|sha|ref|actor|triggering_actor|event\.)")
KEY_SEED = re.compile(
    r"(?:steps\.reuse\.outputs\.seed"
    r"|fromJSON\(needs\.build-docker\.outputs\.sim_keys\)\.campaign_seed)"
    r" \|\| format\([^()]*\)"
)


def conjuncts(condition: str) -> list[str]:
    """Return the terms that must all hold for a step to run."""
    text = condition.strip().removeprefix("${{").removesuffix("}}")
    terms = [""]
    depth = 0
    for token in re.split(r"(&&|\|\||[()])", text):
        depth += (token == "(") - (token == ")")
        if token == "||" and depth == 0:
            return []
        if token == "&&" and depth == 0:
            terms.append("")
        else:
            terms[-1] += token
    return [term.strip() for term in terms]


def test_conjuncts() -> None:
    """An alternative outside parentheses requires none of its terms."""
    assert conjuncts("a") == ["a"]
    assert conjuncts("${{ !cancelled() && (a || b) && c }}") == [
        "!cancelled()",
        "(a || b)",
        "c",
    ]
    assert conjuncts("a && b || c") == []


def test_only_the_listed_jobs_reuse_a_pass() -> None:
    """Each of them looks for a pass first and records its own last."""
    for action, position in (("sim-reuse", 1), ("sim-record", -1)):
        users = {
            name: [step.get("uses") for step in job["steps"]]
            for name, job in CI_JOBS.items()
            if f"./.github/actions/{action}" in str(job.get("steps"))
        }
        assert users.keys() == reuse.JOBS.keys()
        for uses in users.values():
            assert uses.count(f"./.github/actions/{action}") == 1
            assert uses[position] == f"./.github/actions/{action}"


@pytest.mark.parametrize("name", reuse.JOBS)
def test_reused_job_publishes_only_its_evidence(name: str) -> None:
    """Every step is skipped, uploads recorded files or never sees a key."""
    checkout, lookup, *steps, record = CI_JOBS[name]["steps"]
    assert "if" not in checkout and "if" not in lookup and lookup["id"] == "reuse"
    assert lookup["with"]["plan"] == "${{ needs.build-docker.outputs.sim_keys }}"
    assert record["if"] == (
        "${{ always() && steps.reuse.outputs.run == 'true' && "
        "steps.reuse.outputs.key != '' }}"
    )
    assert record["with"]["key"] == "${{ steps.reuse.outputs.key }}"
    assert record["with"]["status"] == "${{ job.status }}"
    evidence = record["with"]["evidence"]
    simulated = 0
    for step in (checkout, lookup, *steps, record):
        # A failure that leaves the job's status alone would be recorded as a pass.
        assert "continue-on-error" not in step
        # These read a fresh checkout's files, and the job then records nothing.
        assert not re.search(r"\bgit (?:status|diff)\b", step.get("run", ""))
    for step in steps:
        terms = conjuncts(step.get("if", ""))
        if NOT_REUSED in terms:
            simulated += "run" in step
        elif MANUAL_ONLY in terms or CALIBRATION_ONLY in terms:
            continue
        elif step.get("id") == "results":
            # The vector job packs its results, or takes the archive as it is.
            assert step["env"]["RUN"] == "${{ steps.reuse.outputs.run }}"
            assert step["env"]["ARCHIVE"] == evidence
        elif name == "test-rvv":
            assert "steps.results.outputs.sha256" in str(step), step
        else:
            assert step["uses"].startswith("actions/upload-artifact@"), step
            path = step["with"]["path"].rstrip("/")
            selected = [t for t in terms if t not in ("always()", "!cancelled()")]
            if selected:
                (condition,) = selected
                assert f"{condition} && '{path}' || ''" in evidence
            else:
                assert path in evidence.split()
    assert simulated >= 2


@pytest.mark.parametrize("name", reuse.JOBS)
def test_reused_job_does_not_depend_on_its_run(name: str) -> None:
    """A value of the run in a job's settings would escape its key."""
    job = CI_JOBS[name]
    steps = [
        step
        for step in job["steps"]
        if MANUAL_ONLY not in conjuncts(step.get("if", ""))
    ]
    texts = [job.get("env"), *([s.get("env"), s.get("run")] for s in steps)]
    seeds = 0
    for text in re.findall(r"\$\{\{.*?\}\}", str(texts), re.DOTALL):
        without_seed, count = KEY_SEED.subn("", text)
        seeds += count
        without_event = without_seed.replace("github.event_name", "")
        assert not RUN_VALUE.search(without_event), text
    if name == "test-testrig-vector":
        assert job["env"]["FROST_DDR_MODEL_SEED"] == "testrig-vector"
    else:
        assert seeds


def test_what_forces_every_simulation() -> None:
    """Either marker of a commit message, a rerun or a person can force them."""
    message = "contains(github.event.head_commit.message, '{}')".format
    assert CI["env"]["FROST_SIM_REUSE_FORCE"] == (
        f"${{{{ {message('[reprove]')} || {message('[resim]')} }}}}"
    )
    proofs = CI["env"]["FROST_REUSE_FORCE"]
    assert message("[reprove]") in proofs and "[resim]" not in proofs
    action = workflow(ROOT / ".github/actions/sim-reuse/action.yml")
    (step,) = (s for s in action["runs"]["steps"] if s.get("id") == "decide")
    for argument in (
        '--commit "$GITHUB_SHA"',
        '--attempt "$GITHUB_RUN_ATTEMPT"',
        '--force "$FROST_SIM_REUSE_FORCE"',
    ):
        assert argument in step["run"]


def test_only_a_counted_push_plans_reuse() -> None:
    """Pull requests and manual runs simulate everything with fresh seeds."""
    steps = CI_JOBS["build-docker"]["steps"]
    (step,) = (step for step in steps if step.get("id") == "models")
    # The jobs parse its output, so it must always run.
    assert "if" not in step
    assert step["env"]["REUSE"] == (
        "${{ github.event_name == 'push' && needs.gate.outputs.reuse == 'true' }}"
    )
    assert step["env"]["TOOLS_ID"] == "${{ steps.identity.outputs.tools_id }}"
    assert step["env"]["MAIN_RUN"] == "${{ needs.gate.outputs.main_run }}"
    assert step["env"]["MAIN_LIFETIME"] == "${{ needs.gate.outputs.main_lifetime }}"


def test_newest_result_of_a_key_is_restored() -> None:
    """The cache returns the newest entry whose name starts with the key."""
    steps = [
        step
        for name in ("sim-reuse", "sim-record")
        for step in workflow(ROOT / f".github/actions/{name}/action.yml")["runs"][
            "steps"
        ]
        if "uses" in step
    ]
    restore, save = steps
    assert restore["uses"].startswith("actions/cache/restore@")
    assert save["uses"].startswith("actions/cache/save@")
    assert restore["with"]["path"] == save["with"]["path"] == str(reuse.STORE)
    # Each attempt of each run saves its own entry. The restored one is an
    # earlier attempt's or run's.
    attempt = "${{ github.run_id }}-${{ github.run_attempt }}"
    assert save["with"]["key"] == "sim-result-v1-${{ inputs.key }}-" + attempt
    prefix = "sim-result-v1-${{ steps.select.outputs.key }}-"
    assert restore["with"]["restore-keys"] == prefix
    assert restore["with"]["key"] == prefix + attempt
    # Neither a failed restore nor a failed save changes the job's result.
    assert restore["continue-on-error"] and save["continue-on-error"]


def test_failed_jobs_are_recorded() -> None:
    """The action's own steps also run after a failure or a cancellation."""
    action = workflow(ROOT / ".github/actions/sim-record/action.yml")
    for step in action["runs"]["steps"]:
        assert "always()" in conjuncts(step["if"])
