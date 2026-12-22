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

Most tests use a small repository with one program and one bench, and a model
of the Actions cache. The tests of the workflow and of a push's keys use this
checkout.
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
import scripts.frost as frost
from ci_matrix import expand_matrix, workflow
from ci_sim_models import CACHE_BUILD_FILES, CACHE_COMPILER_ENV_VARS
from ci_verilator import aperture_matrix, job_matrix
from test_run_cocotb import TEST_REGISTRY, CocotbRunConfig

ROOT = Path(__file__).resolve().parents[1]
CI = workflow()
CI_JOBS = CI["jobs"]
CONTEXT: dict[str, Any] = {
    "tools": "image-1",
    "lifetime": "5",
    "block": 2,
    "count": 21,
    "marked": False,
}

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
    {"uses": "./.github/actions/sim-reuse"},
    {"uses": "./.github/actions/sim-models"},
    {"run": "python3 tests/helper.py && pytest tests/test_run_cocotb.py"},
]
WORKFLOW = {
    "name": "CI",
    "env": {"FROST_OPTION": "1"},
    "jobs": {
        "gate": {"steps": [{"run": "echo count"}]},
        "build-docker": {"needs": "gate", "steps": [{"run": "make image"}]},
        "build-sim-models": {
            "needs": "build-docker",
            "steps": [{"run": "python3 tests/ci_sim_models.py build"}],
        },
        "test-verilator": {
            "needs": ["build-docker", "build-sim-models"],
            "strategy": {"matrix": "rows"},
            "steps": STEPS,
        },
        "test-pa-width": {
            "needs": ["build-docker", "build-sim-models"],
            "strategy": {"matrix": "rows"},
            "steps": STEPS,
        },
        "test-formal": {"steps": [{"uses": "./.github/actions/proofs"}]},
    },
}
UNIT_BUDGETS = {
    "case_seconds": {"cpu": 10, "other": 20},
    "case_memory_peak_bytes": {"cpu": 100, "other": 200},
    "toplevel_memory_peak_bytes": {"cpu": 1000, "other_top": 2000},
}
PROGRAM_BUDGETS = {"case_seconds": {"bram": {"cpu": 1}, "ddr": {"cpu": 2, "other": 3}}}
WRAPPER = '''\
"""Run a command in the image."""

FORWARDED_ENV_NAMES = {"EXTRA_CFLAGS", "WAVES"}
'''
FILES = {
    ".github/actions/proofs/action.yml": "runs: {}\n",
    ".github/actions/sim-models/action.yml": "runs: {}\n",
    ".github/workflows/ci.yml": json.dumps(WORKFLOW),
    ".github/actions/sim-reuse/action.yml": "run: tests/ci_sim_reuse.py\n",
    ".gitignore": "/.ci-sim-reuse/\n/coverage-job/\n__pycache__/\n",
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
# The runner host imports these from the checkout.
MODULES = ("ci_reuse.py", "ci_sim_models.py", "ci_sim_reuse.py")
SUBMODULE = "linux/opensbi"
NAME = "test-verilator/bram/CPU"
EVIDENCE = "coverage-job/cpu.dat"


def git(root: Path, *arguments: str) -> str:
    """Run Git in a test repository and return its output."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(
        ["git", "-C", str(root), *identity, *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(root: Path) -> None:
    """Commit every change in a test repository."""
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "change")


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
    return root


def simulation(root: Path, **changes: Any) -> reuse.SimulationJob:
    """Describe the test job in a checkout."""
    job = reuse.SimulationJob(
        "test-verilator",
        "bram/CPU",
        {
            "mem_config": "bram",
            "capacity_gib": 1,
            "workers": 4,
            "shard": {"coverage": ["bram"]},
        },
        [{"SOURCES": f"{root}/hw/rtl/cpu.sv"}],
        {"cpu": CocotbRunConfig("cocotb_tests.test_cpu", "cpu", "hello")},
        frozenset({"hello"}),
    )
    return dataclasses.replace(job, **changes)


def maker(root: Path, context: Mapping[str, Any] = CONTEXT) -> reuse.KeyMaker:
    """Read a test repository for its keys."""
    text = json.loads((root / ".github/workflows/ci.yml").read_text())
    registry = {
        "cpu": CocotbRunConfig("cocotb_tests.test_cpu", "cpu", "hello"),
        "other": CocotbRunConfig("cocotb_tests.test_other", "other"),
    }
    return reuse.KeyMaker(reuse.Checkout(root), text, context, registry)


def key(root: Path, context: Mapping[str, Any] = CONTEXT, **changes: Any) -> str:
    """Return the test job's key."""
    return maker(root, context).key(simulation(root, **changes))


def seen(root: Path) -> set[str]:
    """Return the tracked files that the test job sees."""
    return set(maker(root).selected(simulation(root))[1]["files"])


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
        ("scripts/frost.py", WRAPPER + "NAME = 1\n"),
        ("sw/common/link.ld", "SECTIONS { }\n"),
        ("sw/apps/common.mk", "CC = clang\n"),
        ("sw/apps/hello/main.c", "int main(void) { return 1; }\n"),
        ("sw/apps/hello/added.c", ""),
        ("sw/apps/shared/rules.mk", "all: hello\n"),  # named by hello's Makefile
        ("tests/Makefile", "all: cpu\n"),
        ("tests/ci_sim_models.py", "VALUE = 1\n"),  # builds the simulators
        ("tests/fixtures/added.json", "{}\n"),
        (".github/actions/sim-models/action.yml", "runs: {using: node}\n"),
        # The bench, what it imports and what the workflow runs.
        ("verif/cocotb_tests/test_cpu.py", "import helper, json\n"),
        ("tests/helper.py", "VALUE = 2\n"),
        ("tests/helper.py", None),
        # Python or pytest could load these, although no file names them.
        ("conftest.py", ""),
        ("tests/conftest.py", ""),
        ("verif/cocotb_tests/conftest.py", ""),
        ("verif/cocotb_tests/__init__.py", ""),
        # The bench's import finds these first.
        ("verif/cocotb_tests/helper.py", ""),
        ("verif/helper/__init__.py", ""),
        ("tests/json.py", ""),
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
        "tests/test_added.py",
        "verif/models/bus.py",
        "verif/cocotb_tests/test_other.py",
        "verif/cocotb_tests/test_added.py",
        "verif/cocotb_tests/unit/test_added.py",
    ],
)
def test_file_outside_the_key_is_deleted(repository: Path, path: str) -> None:
    """A job cannot read, list or find a file that its key leaves out."""
    before = key(repository)
    edit(repository, path, "changed\n")
    assert key(repository) == before
    checkout = reuse.Checkout(repository)
    files = maker(repository).selected(simulation(repository))[1]["files"]
    checkout.prune(files)
    assert not (repository / path).exists()
    present = {p for p in checkout.entries if (repository / p).is_file()}
    assert present == {p for p, entry in files.items() if entry.startswith("100")}
    # An empty directory would show that a file was there.
    assert not (repository / "formal").exists()


@pytest.mark.parametrize(
    "code,found",
    [
        ("import optional", True),
        ("from optional import value", True),
        ("from . import optional", True),
        ("def load():\n    import optional", True),
        ("try:\n    import optional\nexcept ImportError:\n    pass", True),
        ("import importlib\nimportlib.import_module('cocotb_tests.optional')", True),
        ("RUN = ['python3', 'verif/cocotb_tests/optional.py']", True),
        ("RUN = 'cd verif/cocotb_tests && ./optional.py --all'", True),
        # The job cannot find the module of a name that it computes.
        ("import importlib\nimportlib.import_module('opt' + 'ional')", False),
        ('"""Unlike optional.py, this bench has one case."""', False),
    ],
)
def test_added_module_changes_the_key_or_stays_hidden(
    repository: Path, code: str, found: bool
) -> None:
    """The passing run had no such module, so its files cannot list it."""
    edit(repository, "verif/cocotb_tests/test_cpu.py", code + "\n")
    before = key(repository)
    edit(repository, "verif/cocotb_tests/optional.py", "value = 1\n")
    assert (key(repository) != before) is found
    assert ("verif/cocotb_tests/optional.py" in seen(repository)) is found


def test_file_of_another_tree_brings_that_tree(repository: Path) -> None:
    """A script outside the simulation's directories reads files beside it."""
    edit(repository, "fpga/build/step.tcl", "exit\n")
    assert not any(path.startswith("fpga/") for path in seen(repository))
    edit(repository, "fpga/debug/probe.py", "")
    edit(repository, "verif/cocotb_tests/test_cpu.py", "TOOL = 'debug/probe.py'\n")
    assert {"fpga/debug/probe.py", "fpga/build/step.tcl"} <= seen(repository)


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
        (".github/workflows/ci.yml", '"name": "CI"', '"defaults": {"run": 1}', True),
        (".github/workflows/ci.yml", "make image", "make other", True),
        (".github/workflows/ci.yml", "echo count", "echo none", True),
        (".github/workflows/ci.yml", "models.py build", "models.py make", True),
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
    # The count only tells which records are recent.
    assert key(repository, {**CONTEXT, "count": 22}) == keys[0]
    job = simulation(repository)
    config = job.tests["cpu"]
    changes: list[dict[str, Any]] = [
        {"job": "test-pa-width"},
        {"label": "ddr/CPU"},
        {"row": {**job.row, "workers": 5}},
        {"settings": []},
        {"settings": [{"SOURCES": f"{repository}/hw/rtl/added.sv"}]},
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
        if field.name == "python_test_module":
            changed = f"{value},cocotb_tests.test_other"
        elif isinstance(value, bool):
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


def test_key_holds_every_bench_of_an_entry(repository: Path) -> None:
    """An entry can list several modules, from the package or from tests/."""
    config = simulation(repository).tests["cpu"]
    names = "cocotb_tests.unit.test_alu,cocotb_tests.test_other,helper"
    job = simulation(
        repository, tests={"cpu": dataclasses.replace(config, python_test_module=names)}
    )
    files = maker(repository).selected(job)[1]["files"]
    assert {
        "verif/cocotb_tests/unit/test_alu.py",
        "verif/cocotb_tests/test_other.py",
        "tests/helper.py",
    } <= files.keys()
    assert "verif/cocotb_tests/test_cpu.py" not in files


def test_key_needs_the_files_of_each_test(repository: Path) -> None:
    """A bench or an application that is not found would be missing from the key."""
    with pytest.raises(ci_reuse.ReuseKeyError, match="sw/apps/missing"):
        key(repository, applications=frozenset({"missing"}))
    config = CocotbRunConfig("cocotb_tests.missing", "cpu", "hello")
    with pytest.raises(ci_reuse.ReuseKeyError, match="cocotb_tests/missing.py"):
        key(repository, tests={"cpu": config})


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
        assert context["count"] == int(count)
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


@pytest.mark.parametrize(
    "expression,keyed",
    [
        ("matrix.shard.name", True),
        ("startsWith(matrix.shard.name, 'Unit vars.X') && '360' || 240", True),
        ("fromJSON(needs.build-docker.outputs.sim_consumers)[github.job]", True),
        ("github.event_name == 'push' && !inputs.arch_ddr", True),
        ("vars.FROST_EXTRA", False),
        ("secrets.TOKEN", False),
        ("github.actor", False),
        ("github.event.sender.login", False),
        ("runner.name", False),
        ("hashFiles('tests/*.py')", False),
        ("matrix.shard.workers || vars.WORKERS", False),
    ],
)
def test_workflow_uses_only_keyed_values(
    repository: Path, expression: str, keyed: bool
) -> None:
    """A repository variable could change a job without changing its key."""
    path = repository / ".github/workflows/ci.yml"
    for place in ("if", "env", "action"):
        text = json.loads(FILES[".github/workflows/ci.yml"])
        action = "run: tests/ci_sim_reuse.py\n"
        if place == "if":
            text["jobs"]["test-verilator"]["steps"][2]["if"] = expression
        elif place == "env":
            text["jobs"]["build-docker"]["env"] = {"X": f"a ${{{{ {expression} }}}}"}
        else:
            action += f"env: ${{{{ {expression} }}}}\n"
        path.write_text(json.dumps(text))
        edit(repository, ".github/actions/sim-reuse/action.yml", action)
        if keyed:
            assert key(repository)
        else:
            with pytest.raises(ci_reuse.ReuseKeyError, match="no key holds"):
                key(repository)


# ---------------------------------------------------------------------------
# A job, its checkout and the cache
# ---------------------------------------------------------------------------


class Cache:
    """The Actions cache: entries never change, and a prefix finds the newest."""

    def __init__(self, directory: Path) -> None:
        """Start empty."""
        self.directory = directory
        self.names: list[str] = []
        # Which saves are lost, and whether a restore stops halfway.
        self.lost = re.compile("(?!)")
        self.broken = False

    def save(self, name: str, path: Path) -> None:
        """Save a directory. A failure is only a warning, as in actions/cache."""
        if name not in self.names and not self.lost.search(name):
            shutil.copytree(path, self.directory / name, symlinks=True)
            self.names.append(name)

    def restore(self, values: Mapping[str, Any], path: Path) -> dict[str, str]:
        """Restore an entry and return the action's outputs."""
        exact, start = values["key"], values.get("restore-keys")
        found = [n for n in self.names if n == exact]
        found = found or [n for n in self.names if start and n.startswith(start)]
        if not found:
            return {}
        if not values.get("lookup-only"):
            source = self.directory / found[-1]
            shutil.copytree(source, path, symlinks=True, dirs_exist_ok=True)
            if self.broken:
                return {}
        hit = str(found[-1] == exact).lower()
        return {"cache-hit": hit, "cache-matched-key": found[-1]}


class Job:
    """One attempt of the test job on a machine of its own."""

    def __init__(
        self,
        main: Path,
        cache: Cache,
        run: int,
        count: int = 21,
        attempt: int = 1,
        marked: bool = False,
        force: bool = False,
        reuse_on: bool = True,
        variables: Mapping[str, str] | None = None,
    ) -> None:
        """Check out main and plan the job as the run's build-docker job does."""
        self.cache = cache
        self.root = cache.directory / f"machine-{run}-{attempt}" / "checkout"
        shutil.copytree(main, self.root)
        self.failed = False
        self.output = ""
        context = {**CONTEXT, "count": count, "marked": marked}
        job = simulation(self.root)
        planner = maker(self.root, context)
        fresh = ["test-verilator/bram/Fresh"]
        self.plan = reuse.main_plan(planner, [job], fresh, reuse_on)
        self.environment = {
            "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "GITHUB_JOB": "test-verilator",
            "GITHUB_RUN_ID": str(run),
            "GITHUB_RUN_ATTEMPT": str(attempt),
            "GITHUB_OUTPUT": str(self.root.parent / "output"),
            "GITHUB_STEP_SUMMARY": str(self.root.parent / "summary"),
            "FROST_SIM_REUSE_FORCE": str(force).lower(),
            "FROST_REUSE_RUN_URL": f"https://example.invalid/runs/{run}",
            "FROST_REUSE_COMMIT": self.plan["commit"],
            "FROST_REUSE_REF": "main",
            **(variables or {}),
        }

    def value(self, text: str) -> Any:
        """Evaluate an expression of an action."""

        def look(match: re.Match[str]) -> str:
            kind, _, name = match[0].partition(".")
            if kind == "inputs":
                return repr(self.inputs[name])
            step, _, output = name.partition(".outputs.")
            return repr(self.outputs.get(step, {}).get(output, ""))

        code = re.sub(r"\b(?:steps|inputs)\.[\w.-]+", look, text)
        for old, new in (("&&", "and"), ("||", "or"), ("always()", "True")):
            code = code.replace(old, new)
        return eval(" ".join(code.split()), {"__builtins__": {}})

    def fill(self, text: Any) -> Any:
        """Replace the expressions in a field of an action."""
        if not isinstance(text, str):
            return text
        return re.sub(r"\$\{\{ (.*?) \}\}", lambda m: str(self.value(m[1])), text)

    def action(self, name: str, **inputs: str) -> dict[str, str]:
        """Run every step of an action and return its shell steps' outputs."""
        path = ROOT / ".github/actions" / name / "action.yml"
        self.inputs = inputs
        self.outputs: dict[str, dict[str, str]] = {}
        output = Path(self.environment["GITHUB_OUTPUT"])
        for step in workflow(path)["runs"]["steps"]:
            if not self.value(step.get("if", "True")):
                continue
            if "uses" in step:
                values = {k: self.fill(v) for k, v in step["with"].items()}
                assert step["continue-on-error"] is True
                if step["uses"].startswith("actions/cache/save@"):
                    self.cache.save(values["key"], self.root / values["path"])
                    continue
                assert step["uses"].startswith("actions/cache/restore@")
                found = self.cache.restore(values, self.root / values["path"])
                self.outputs[step.get("id", "")] = found
                continue
            assert step["shell"] == "bash"
            output.write_text("")
            variables = {k: self.fill(v) for k, v in step.get("env", {}).items()}
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                cwd=self.root,
                env={**self.environment, **variables},
                capture_output=True,
                text=True,
            )
            self.output += result.stdout + result.stderr
            lines = output.read_text().splitlines()
            self.outputs[step.get("id", "")] = dict(ln.split("=", 1) for ln in lines)
            if result.returncode and not step.get("continue-on-error"):
                self.failed = True
                break
        return {k: v for found in self.outputs.values() for k, v in found.items()}

    def start(self, label: str = "bram/CPU") -> bool:
        """Look for an earlier pass and return whether the job simulates."""
        self.found = self.action("sim-reuse", plan=json.dumps(self.plan), label=label)
        return self.found["run"] == "true" and not self.failed

    def finish(self, status: str = "success") -> dict[str, str]:
        """Leave the files of a simulation and record how it ended."""
        if status == "success" and not (self.root / EVIDENCE).exists():
            (self.root / EVIDENCE).parent.mkdir()
            (self.root / EVIDENCE).write_text(f"{self.environment['GITHUB_RUN_ID']}\n")
        return self.action("sim-record", key=self.found["key"], status=status)

    def passes(self) -> Job:
        """Simulate and record a pass."""
        assert self.start(), self.output
        self.finish()
        assert self.cache.names[-1].endswith("-passed"), self.output
        return self


@pytest.fixture
def cache(tmp_path: Path) -> Cache:
    """Return an empty cache."""
    (tmp_path / "cache").mkdir()
    return Cache(tmp_path / "cache")


def pick(root: Path, chosen: bool = False) -> Path:
    """Commit until the test job is a canary, or is not one."""
    while ci_reuse.canary(NAME, git(root, "rev-parse", "HEAD")) is not chosen:
        commit(root)
    return root


@pytest.fixture
def main(repository: Path) -> Path:
    """Return the small repository at a commit that picks no canary."""
    return pick(repository)


def test_pass_is_reused_by_every_later_run(main: Path, cache: Cache) -> None:
    """Each run renews the record and uploads the first run's files again."""
    first = Job(main, cache, run=100, count=21).passes()
    assert "no earlier run" in first.output
    edit(main, "README.md", "# Changed\n")
    pick(main)
    for run in range(1, 5):
        job = Job(main, cache, run=100 + run, count=21 + run)
        assert not job.start() and not job.failed
        assert (job.root / EVIDENCE).read_text() == "100\n"
        assert "https://example.invalid/runs/100" in job.output
        assert cache.names[-1].endswith(f"-{100 + run}-1-renewed")
        assert job.found["seed"] == first.found["seed"]
        assert job.found["key"] == first.found["key"]
    # The evidence is saved once.
    assert sum(name.startswith("sim-evidence-") for name in cache.names) == 1


@pytest.mark.parametrize(
    "path,text,run",
    [
        ("tests/helper.py", "VALUE = 2\n", True),
        ("verif/cocotb_tests/test_cpu.py", "import helper, json\n", True),
        ("verif/cocotb_tests/helper.py", "", True),
        ("hw/rtl/cpu.sv", "module cpu(input clk); endmodule\n", True),
        ("sw/apps/hello/main.c", "int main(void) { return 1; }\n", True),
        ("verif/cocotb_tests/test_other.py", "VALUE = 1\n", False),
        ("verif/models/bus.py", "VALUE = 1\n", False),
        ("formal/cpu.sby", "[tasks]\nbmc\n", False),
    ],
)
def test_changed_input_runs_the_job_again(
    main: Path, cache: Cache, path: str, text: str, run: bool
) -> None:
    """A pass stands for the files that the job saw, and for no others."""
    Job(main, cache, run=1).passes()
    edit(main, path, text)
    assert Job(pick(main), cache, run=2, count=22).start() is run


@pytest.mark.parametrize("name", ["COCOTB_RANDOM_SEED", "PYTEST_ADDOPTS", "WAVES"])
def test_environment_enters_the_key(main: Path, cache: Cache, name: str) -> None:
    """The wrapper passes these variables of the runner to the image."""
    Job(main, cache, run=1).passes()
    assert Job(main, cache, run=2, count=22, variables={name: "1"}).start()
    # The variables that name a run do not, and others do not reach the image.
    others = {"RUNNER_NAME": "b", "FROST_SIM_SCOPE": "3"}
    assert not Job(main, cache, run=3, count=22, variables=others).start()


# ---------------------------------------------------------------------------
# Attempts that end without a pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["failure", "cancelled", None])
@pytest.mark.parametrize("cause", ["canary", "forced"])
def test_repeated_simulation_replaces_the_pass(
    main: Path, cache: Cache, status: str | None, cause: str
) -> None:
    """A pass ends when its simulation starts again, also if nothing more is saved.

    None stands for a job whose machine is gone, like after a hard timeout.
    """
    Job(main, cache, run=1).passes()
    pick(main, chosen=cause == "canary")
    job = Job(main, cache, run=2, count=22, force=cause == "forced")
    assert job.start() and cause in job.output
    if status:
        job.finish(status)
    found = "::error::" in job.output and "https://example.invalid/runs/1" in job.output
    assert found == (status == "failure")
    after = Job(pick(main), cache, run=3, count=23)
    assert after.start() and "did not pass" in after.output
    after.finish()
    assert not Job(main, cache, run=4, count=24).start()


def test_failure_without_a_known_pass_is_recorded(main: Path, cache: Cache) -> None:
    """The next run simulates, and its pass counts."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.finish("failure")
    assert "::error::" not in job.output and cache.names[-1].endswith("-failed")
    Job(main, cache, run=2, count=22).passes()
    assert not Job(main, cache, run=3, count=23).start()


@pytest.mark.parametrize("status", ["failure", None])
def test_run_without_the_cache_ends_every_pass(
    main: Path, cache: Cache, status: str | None
) -> None:
    """The next run does not know how the job ended, so it needs a renewed pass."""
    Job(main, cache, run=1).passes()
    names, cache.names, cache.lost = cache.names, [], re.compile("")
    job = Job(main, cache, run=2, count=22)
    assert job.start()
    if status:
        job.finish(status)
    assert not cache.names
    cache.names, cache.lost = names, re.compile("(?!)")
    after = Job(main, cache, run=3, count=23)
    assert after.start() and "did not renew" in after.output


def test_evicted_failure_does_not_bring_back_a_pass(main: Path, cache: Cache) -> None:
    """The order in which GitHub drops entries does not matter."""
    Job(main, cache, run=1).passes()
    job = Job(main, cache, run=2, count=22, force=True)
    assert job.start()
    job.finish("failure")
    cache.names = [name for name in cache.names if "-1-1" in name]
    assert Job(main, cache, run=3, count=23).start()


def test_run_that_skips_the_job_ends_its_pass(main: Path, cache: Cache) -> None:
    """A record that no run renewed can hide an attempt that left none."""
    Job(main, cache, run=1, count=21).passes()
    assert Job(main, cache, run=3, count=23).start()


@pytest.mark.parametrize("lost", ["-passed", "sim-evidence"])
def test_pass_that_is_not_saved_is_not_reused(
    main: Path, cache: Cache, lost: str
) -> None:
    """The record of the start stays the newest one."""
    cache.lost = re.compile(lost)
    job = Job(main, cache, run=1)
    assert job.start()
    job.finish()
    assert cache.names[-1].endswith("-started")
    cache.lost = re.compile("(?!)")
    assert Job(main, cache, run=2, count=22).start()


def test_interrupted_restore_runs_the_job(main: Path, cache: Cache) -> None:
    """A restore that stops can leave a whole record, but names no entry."""
    Job(main, cache, run=1).passes()
    cache.broken = True
    job = Job(main, cache, run=2, count=22)
    assert job.start() and "no earlier run" in job.output
    assert not (job.root / EVIDENCE).exists()


@pytest.mark.parametrize(
    "options",
    [
        {"run": 2, "count": 22, "force": True},
        {"run": 2, "count": 21, "force": True, "marked": True},
        # GitHub repeats a job with the count of its run.
        {"run": 1, "count": 21, "attempt": 2},
    ],
)
def test_repeated_simulation_needs_its_record(
    main: Path, cache: Cache, options: dict[str, Any]
) -> None:
    """A push that comes later would not notice that this simulation failed."""
    Job(main, cache, run=1).passes()
    cache.lost = re.compile("-started")
    job = Job(main, cache, **options)
    assert not job.start()
    assert job.failed and "could not be recorded" in job.output
    cache.lost = re.compile("(?!)")
    shutil.rmtree(job.root.parent)
    job = Job(main, cache, **options)
    assert job.start() and not job.failed
    assert Job(main, cache, run=4, count=22, marked=True).start()


# ---------------------------------------------------------------------------
# Runs that overlap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("marked", [False, True])
def test_push_reuses_recent_passes_only(main: Path, cache: Cache, marked: bool) -> None:
    """A marked push has the newest counted run's count and can overtake it."""
    Job(main, cache, run=1, count=21).passes()
    names = list(cache.names)
    for count, run in ((20, True), (21, False), (22, False), (23, True)):
        job = Job(main, cache, run=10 + count, count=count, marked=marked)
        assert job.start() is run, count
        # A marked push renews nothing, because the counted run may have
        # started the simulation again.
        ends = {name.rpartition("-")[2] for name in cache.names[len(names) :]}
        assert ends == ({"started"} if run else set() if marked else {"renewed"})
        cache.names = list(names)


@pytest.mark.parametrize("first", ["counted", "marked"])
@pytest.mark.parametrize("ends", ["failure", None])
def test_later_attempt_decides(
    main: Path, cache: Cache, first: str, ends: str | None
) -> None:
    """A pass does not count if another attempt started or failed after its start."""
    counted = Job(main, cache, run=1, count=21)
    marked = Job(main, cache, run=2, count=21, marked=True)
    early, late = (counted, marked) if first == "counted" else (marked, counted)
    assert early.start() and late.start()
    early.finish()
    states = [name for name in cache.names if name.startswith("sim-state-")]
    assert len(states) == 2 and all(name.endswith("-started") for name in states)
    if ends:
        late.finish(ends)
    assert Job(main, cache, run=3, count=22).start()


@pytest.mark.parametrize("order", ["late fails last", "late fails first"])
def test_failure_beside_a_pass_decides(main: Path, cache: Cache, order: str) -> None:
    """The later attempt passes, but the earlier one fails."""
    early = Job(main, cache, run=1, count=21)
    late = Job(main, cache, run=2, count=21, marked=True)
    assert early.start() and late.start()
    jobs: list[tuple[Job, str]] = [(late, "success"), (early, "failure")]
    for job, status in jobs if order == "late fails last" else jobs[::-1]:
        job.finish(status)
    assert Job(main, cache, run=3, count=22).start()


def test_later_of_two_passes_is_reused(main: Path, cache: Cache) -> None:
    """Both attempts passed, so the next counted run does not simulate."""
    early = Job(main, cache, run=1, count=21)
    late = Job(main, cache, run=2, count=21, marked=True)
    assert early.start() and late.start()
    early.finish()
    late.finish()
    assert not Job(main, cache, run=3, count=22).start()


# ---------------------------------------------------------------------------
# What a record must show
# ---------------------------------------------------------------------------


def change_record(**fields: Any) -> Callable[[Path], None]:
    """Return an edit of a saved record."""

    def change(state: Path) -> None:
        record = json.loads((state / "record.json").read_text())
        (state / "record.json").write_text(json.dumps({**record, **fields}))

    return change


ORIGIN = {"run_url": "https://example.invalid", "commit": "1" * 40, "ref": "main"}


@pytest.mark.parametrize(
    "damage",
    [
        lambda state: (state / "record.json").unlink(),
        lambda state: (state / "record.json").write_text("{"),
        lambda state: (state / "record.json").write_text("[]"),
        lambda state: (state / "record.json").write_text("{}"),
        change_record(extra=1),
        change_record(schema=1),
        change_record(test="test-verilator/bram/Other"),
        change_record(key="0" * 64),
        change_record(entry="other"),
        change_record(lifetime="6"),
        change_record(count=20),
        change_record(count=23),
        change_record(count=None),
        change_record(count=True),
        change_record(status="failed"),
        change_record(status="started"),
        change_record(status=None),
        change_record(origin=None),
        change_record(origin={}),
        change_record(origin={**ORIGIN, "commit": ""}),
        change_record(origin={**ORIGIN, "commit": "main"}),
        change_record(origin={**ORIGIN, "run_url": ""}),
        change_record(origin={"run_url": "https://example.invalid"}),
        change_record(evidence=None),
        change_record(evidence={}),
        change_record(evidence={EVIDENCE: "0" * 64}),
        change_record(evidence={"coverage-job/other.dat": "0" * 64}),
        change_record(evidence={"coverage-job/../../x.dat": "0" * 64}),
        change_record(evidence={"/etc/hostname": "0" * 64}),
    ],
)
def test_unusable_record_runs_the_job(
    main: Path, cache: Cache, damage: Callable[[Path], None]
) -> None:
    """A missing, damaged, incomplete or foreign record replaces no simulation."""
    Job(main, cache, run=1).passes()
    damage(cache.directory / cache.names[-1])
    job = Job(main, cache, run=2, count=22)
    assert job.start()
    # Nothing of the refused pass is left for the job to upload.
    assert not (job.root / EVIDENCE).exists()
    assert not (job.root / reuse.EVIDENCE).exists()


@pytest.mark.parametrize("damage", ["missing", "changed", "link", "entry"])
def test_damaged_evidence_runs_the_job(main: Path, cache: Cache, damage: str) -> None:
    """The record's digests show evidence that is not the pass's own."""
    Job(main, cache, run=1).passes()
    (name,) = (n for n in cache.names if n.startswith("sim-evidence-"))
    file = cache.directory / name / EVIDENCE
    if damage == "entry":
        cache.names.remove(name)
    else:
        text = file.read_text()
        file.unlink()
        if damage == "changed":
            file.write_text("failed\n")
        elif damage == "link":
            (file.parent / "copy").write_text(text)
            file.symlink_to("copy")
    job = Job(main, cache, run=2, count=22)
    assert job.start() and not (job.root / EVIDENCE).exists()
    # The simulation did pass before, which a failure of this one contradicts.
    job.finish("failure")
    assert "::error::" in job.output


@pytest.mark.parametrize("fault", ["none", "two", "link", "extra"])
def test_pass_needs_its_evidence(main: Path, cache: Cache, fault: str) -> None:
    """A later push uploads exactly these files again."""
    job = Job(main, cache, run=1)
    assert job.start()
    directory = (job.root / EVIDENCE).parent
    directory.mkdir()
    if fault in ("two", "extra"):
        (directory / "cpu.dat").write_text("1\n")
        (directory / ("b.dat" if fault == "two" else "notes")).write_text("2\n")
    elif fault == "link":
        (directory / "cpu.dat").symlink_to(job.root / "Dockerfile")
    job.action("sim-record", key=job.found["key"], status="success")
    assert "::warning::" in job.output and "exactly one" in job.output
    assert not job.failed and cache.names[-1].endswith("-started")


def test_every_job_names_the_evidence_it_uploads() -> None:
    """Only the vector jobs without a coverage row and the benchmarks leave none."""
    shard = {"coverage": ["bram"]}
    expected = {
        ("test-verilator", "ddr"): [],
        ("test-verilator", "bram"): ["coverage-job/*.dat"],
    }
    for (job, tier), patterns in expected.items():
        assert reuse.required_evidence(job, {"mem_config": tier, "shard": shard}) == (
            patterns
        )
    row = {"capacity_gib": 1, "shard": {"coverage": [1]}}
    both = ["tests/results/pa.json", "coverage-job/*.dat"]
    assert reuse.required_evidence("test-pa-width", row) == both
    for job in ("test-arch-compliance", "test-riscv-tests"):
        assert reuse.required_evidence(job, {"coverage": 0}) == ["architecture.jsonl"]
        assert len(reuse.required_evidence(job, {"coverage": 1})) == 2
    assert reuse.required_evidence("test-riscv-benchmarks", {}) == []
    assert reuse.required_evidence("test-testrig-vector", {"shard": "core"}) == []
    row = {"vlen": 512, "index": 3}
    assert reuse.required_evidence("test-rvv", row) == ["rvv-v512-3.zip"]


# ---------------------------------------------------------------------------
# The checkout after a job
# ---------------------------------------------------------------------------


def keep_times(path: Path, text: str) -> None:
    """Edit a file and give it its old times."""
    before = path.stat()
    path.write_text(text)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


@pytest.mark.parametrize(
    "change,reason",
    [
        (
            lambda root: keep_times(root / "hw/rtl/cpu.sv", "module cpx; endmodule\n"),
            "first hw/rtl/cpu.sv",
        ),
        (
            lambda root: keep_times(root / "tests/helper.py", "VALUE = 2\n"),
            "first tests/helper.py",
        ),
        (lambda root: (root / "tests/helper.py").chmod(0o755), "tests/helper.py"),
        (lambda root: (root / "hw/rtl/cpu.sv").unlink(), "first hw/rtl/cpu.sv"),
        (lambda root: (root / "tests/helper.py").unlink(), "helper.py"),
        # A file that the job did not have when it started.
        (lambda root: (root / "README.md").write_text("x"), "first README.md"),
        (lambda root: git(root, "checkout", "--", "docs"), "first docs/guide.txt"),
        (lambda root: commit(root), "another commit"),
        (lambda root: (root / SUBMODULE).mkdir(exist_ok=True), ""),
        (
            lambda root: (root / SUBMODULE / "file").write_text("x"),
            f"first {SUBMODULE}",
        ),
    ],
)
def test_changed_checkout_records_no_pass(
    main: Path, cache: Cache, change: Callable[[Path], object], reason: str
) -> None:
    """The contents and modes are compared, not the times of the files."""
    job = Job(main, cache, run=1)
    assert job.start()
    change(job.root)
    job.finish()
    assert ("::warning::" in job.output) is bool(reason) and reason in job.output
    assert cache.names[-1].endswith("-started" if reason else "-passed")
    assert not job.failed


def test_forced_rerun_checks_its_checkout_too(main: Path, cache: Cache) -> None:
    """A pass that is known does not stand for a changed checkout."""
    Job(main, cache, run=1).passes()
    job = Job(main, cache, run=2, count=22, force=True)
    assert job.start()
    keep_times(job.root / "tests/helper.py", "VALUE = 2\n")
    job.finish()
    assert "first tests/helper.py" in job.output
    assert Job(main, cache, run=3, count=23).start()


def test_changed_environment_records_no_pass(main: Path, cache: Cache) -> None:
    """A step can give the later steps of its job another environment."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.environment |= {"FROST_SIM_MODELS": "1", "FROST_SIM_SCOPE": "1:sha256"}
    job.environment["COCOTB_TEST_FILTER"] = "one"
    job.finish()
    assert "environment changed" in job.output
    assert cache.names[-1].endswith("-started")


@pytest.mark.parametrize(
    "fault", ["none", "absent", "contents", "commit", "nested", "deleted"]
)
def test_submodule_is_compared_with_its_commit(tmp_path: Path, fault: str) -> None:
    """The superproject's own status does not show an edit that keeps the times."""
    outer, inner = tmp_path / "outer", tmp_path / "outer/module"
    nested = inner / "env"
    for path in (nested, inner, outer):
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-q")
        (path / "file.c").write_text("int a;\n")
        git(path, "-c", "advice.addEmbeddedRepo=false", "add", "-A")
        commit(path)
    if fault == "absent":
        shutil.rmtree(inner)
        inner.mkdir()
    elif fault == "contents":
        keep_times(inner / "file.c", "int b;\n")
    elif fault == "nested":
        keep_times(nested / "file.c", "int b;\n")
    elif fault == "commit":
        commit(inner)
    elif fault == "deleted":
        (inner / "file.c").unlink()
    checkout = reuse.Checkout(outer)
    assert checkout.entries["module"].startswith("160000 ")
    # A build can leave files beside the sources.
    if fault != "absent":
        (inner / "file.o").write_text("")
    expected = [] if fault in ("none", "absent") else ["module"]
    assert checkout.altered(checkout.entries) == expected


def test_planner_and_job_must_agree(main: Path, cache: Cache) -> None:
    """A job on another commit, or with other files, cannot use the plan."""
    for change in ("commit", "file"):
        job = Job(main, cache, run=1 if change == "commit" else 2)
        if change == "commit":
            commit(job.root)
        else:
            job.plan["jobs"]["test-verilator"]["roots"].append("asic/orfs.py")
        with pytest.raises(KeyError):
            job.start()
        assert job.failed and "ReuseKeyError" in job.output


def test_actions_without_a_key(main: Path, cache: Cache) -> None:
    """Without reuse a job sees the same files, except the calibration row."""
    job = Job(main, cache, run=1, reuse_on=False)
    assert job.start() and job.found["key"] == job.found["seed"] == ""
    assert not (job.root / "README.md").exists() and not cache.names
    fresh = Job(main, cache, run=2)
    assert fresh.start("bram/Fresh") and fresh.found["key"] == ""
    assert (fresh.root / "README.md").exists() and not cache.names
    manual = Job(main, cache, run=3)
    manual.plan = {"planned": False, "enabled": False}
    assert manual.start() and (manual.root / "README.md").exists()
    unknown = Job(main, cache, run=4)
    with pytest.raises(KeyError):
        unknown.start("bram/Unknown")
    assert unknown.failed


def test_builder_sees_a_part_of_every_job(main: Path, cache: Cache) -> None:
    """The keys then hold everything that can change a shared simulator."""
    job = Job(main, cache, run=1)
    checkout = reuse.Checkout(main)
    builder = set(checkout.files(job.plan["jobs"][reuse.BUILDER]))
    assert {"hw/rtl/cpu.sv", "tests/ci_sim_models.py"} <= builder < seen(main)
    command = [sys.executable, "tests/ci_sim_reuse.py", "prune", "--plan"]
    command.append(json.dumps(job.plan))
    subprocess.run(command, cwd=job.root, env=job.environment, check=True)
    kept = {p for p in checkout.entries if (job.root / p).is_file()}
    assert kept == builder - {SUBMODULE}


def test_canary_picks_one_job_in_twenty() -> None:
    """Every commit picks its canaries by a fixed rule."""
    names = [ci_reuse.digest(str(n).encode())[:40] for n in range(4000)]
    chosen = [ci_reuse.canary(NAME, name) for name in names]
    assert chosen == [ci_reuse.canary(NAME, name) for name in names]
    assert 150 < sum(chosen) < 250
    # Two jobs are not always picked together.
    assert chosen != [ci_reuse.canary(f"{NAME}s", name) for name in names]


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
    """Describe the jobs of a push."""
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
    assert plan["planned"] and plan["enabled"] and plan["context"] == CONTEXT
    assert plan["jobs"].keys() == {*reuse.JOBS, reuse.BUILDER}
    fresh = set()
    for job in reuse.JOBS:
        planned = plan["jobs"][job]["rows"]
        rows = matrix_rows(job)
        labels = [row_label(job, index, row) for index, row in enumerate(rows)]
        assert len(set(labels)) == len(labels)
        assert set(labels) == planned.keys(), job
        fresh |= {f"{job}/{label}" for label in labels if not planned[label]}
    # This row captures the calibration trace of its commit.
    assert fresh == {
        f"test-verilator/bram/{row['shard']['name']}"
        for row in matrix_rows("test-verilator")
        if row["mem_config"] == "bram" and "calibration_test" in row["shard"]
    }
    assert len(fresh) == 1


def test_job_computes_the_planned_keys(plan: dict[str, Any]) -> None:
    """A job finds the planned files again without the planner's packages."""
    checkout = reuse.Checkout(ROOT)
    keys = set()
    for job in reuse.JOBS:
        rows = [row for row in plan["jobs"][job]["rows"].items() if row[1]]
        keys |= {row["key"] for _, row in rows}
        # The rows of a job differ in their benches and applications.
        for label, _ in rows[:: max(len(rows) // 6, 1)]:
            row = reuse.planned_row(plan, job, label)
            assert reuse.files_key(row["values"], checkout.files(row)) == row["key"]
    assert len(keys) == sum(len(plan["jobs"][j]["rows"]) for j in reuse.JOBS) - 1


def test_seeds_come_from_the_keys(
    plan: dict[str, Any],
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """Equal keys repeat a simulation, and the campaign's shards share a seed."""
    maker, jobs = push
    campaigns = {maker.plan(job)["campaign"] for job in jobs if job.job == "test-rvv"}
    assert {reuse.seed_from(key) for key in campaigns} == {plan["campaign_seed"]}
    for job in ("test-rvv", "rvv-campaign-report"):
        assert "sim_keys).campaign_seed ||" in json.dumps(CI_JOBS[job])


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
        or (
            path.startswith(("sw/common/", "sw/lib/"))
            and not path.endswith((".md", ".py"))
        )
    }
    shared |= {"Dockerfile", "pyproject.toml", "scripts/frost.py", "tests/Makefile"}
    shared |= {reuse.RUNNER, *CACHE_BUILD_FILES}
    assert len(shared) > 100 and shared <= entries.keys()
    for job in jobs:
        tests, view = keys.selected(job)
        files = view["files"]
        assert shared <= files.keys(), job.name
        names = {*job.applications, *reuse.JOBS[job.job]}
        programs = tuple(f"sw/apps/{name}/" for name in names)
        assert files.keys() >= {
            path
            for path in entries
            if programs and path.startswith(programs) and not path.endswith(".md")
        }
        assert not any(path.endswith(".md") for path in files)
        for config in tests.values():
            for name in config.python_test_module.split(","):
                base = "verif" if name.startswith("cocotb_tests.") else "tests"
                assert f"{base}/{name.replace('.', '/')}.py" in files, name
    assert sum(bool(job.applications) for job in jobs) > 50
    assert all(job.tests for job in jobs if job.job == "test-verilator")


@pytest.mark.parametrize(
    "field", [field.name for field in dataclasses.fields(CocotbRunConfig)]
)
def test_testrig_keys_hold_the_whole_registry_entry(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], field: str
) -> None:
    """The TestRIG jobs run an entry that no matrix row names.

    Some fields only reach the simulation through its environment, like
    nic_mac_clocks through FROST_NIC_MAC_CLOCKS.
    """
    keys, jobs = push
    config = TEST_REGISTRY["rvfi_dii"]
    value = getattr(config, field)
    changed: Any = f"{value}x"
    if field == "nic_mac_clocks":
        assert value is False
        changed = True
    elif field == "python_test_module":
        changed = "cocotb_tests.test_rvfi_memory"
    elif isinstance(value, bool):
        changed = not value
    elif isinstance(value, tuple):
        changed = (*value, ("FROST_FULL_VISIBILITY", "1"))
    registry = {
        **TEST_REGISTRY,
        "rvfi_dii": dataclasses.replace(config, **{field: changed}),
    }
    other = reuse.KeyMaker(keys.checkout, keys.workflow, CONTEXT, registry)
    vector = [job for job in jobs if job.job == "test-testrig-vector"]
    assert len(vector) == 9
    assert all(other.key(job) != keys.key(job) for job in vector)
    for job in {job.job: job for job in jobs if job not in vector}.values():
        used = "rvfi_dii" in keys.selected(job)[0]
        assert (other.key(job) != keys.key(job)) is used


def test_registry_entries_of_jobs_that_the_registry_does_not_plan(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """Only TestRIG's code looks up an entry by itself.

    The architecture tests load that code to list the features it covers.
    """
    keys, jobs = push
    used = {job.job: set(keys.selected(job)[0]) for job in jobs if not job.tests}
    planned = {"test-verilator", "test-pa-width"}
    assert used.keys() == reuse.JOBS.keys() - planned
    for job in ("test-testrig-vector", "test-arch-compliance"):
        assert used.pop(job) == {"rvfi_dii"}
    assert not set().union(*used.values())


@pytest.mark.parametrize(
    "code,found",
    [
        ("config = TEST_REGISTRY['cpu']", {"cpu"}),
        ("def load():\n    return TEST_REGISTRY['cpu'].app_name", {"cpu"}),
        ("from test_run_cocotb import TEST_REGISTRY", set()),
        # These can return any entry.
        ("config = TEST_REGISTRY[name]", {""}),
        ("for name in TEST_REGISTRY: pass", {""}),
        ("config = TEST_REGISTRY.get('cpu')", {""}),
        ("config = runner.TEST_REGISTRY['cpu']", {""}),
        ("from test_run_cocotb import TEST_REGISTRY as tests", {""}),
        ("runner = CocotbRunner.for_test(name)", {""}),
        ("names = REAL_PROGRAM_TESTS", {""}),
    ],
)
def test_registry_lookups(code: str, found: set[str]) -> None:
    """A name that the code does not spell out stands for every entry."""
    assert reuse.registry_lookups(ast.parse(code).body[0]) == found


def test_computed_lookup_brings_the_whole_registry(repository: Path) -> None:
    """An entry of another test can then change the job."""
    plain = simulation(repository, tests={})
    assert not maker(repository).selected(plain)[0]
    edit(repository, "tests/helper.py", "def run(name): return TEST_REGISTRY[name]\n")
    edit(repository, "verif/cocotb_tests/test_cpu.py", "")
    assert set(maker(repository).selected(plain)[0]) == {"cpu", "other"}
    text = "def test_all():\n    assert TEST_REGISTRY[name]\n"
    edit(repository, "tests/helper.py", text)
    assert not maker(repository).selected(plain)[0]


def test_rules_name_tracked_files(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """A rule for a moved file would leave its new place to another rule."""
    entries = push[0].checkout.entries
    for prefix in (*reuse.OTHER_TREES, *reuse.OTHER_FILES, *reuse.NOT_LOADED):
        assert any(path.startswith(prefix) for path in entries), prefix
    named = {*reuse.BY_VALUE, *reuse.OWN_TESTS_ONLY, reuse.WRAPPER}
    assert named <= entries.keys()


def test_behaviour_covers_what_the_wrapper_passes_on() -> None:
    """A variable that reaches the image and is not in the key is a rule's name."""
    names = {
        "COCOTB_ANY",
        "FROST_ANY",
        *frost.FORWARDED_ENV_NAMES,
        *set().union(*frost.WORKFLOW_ENV_NAMES.values()),
        *CACHE_COMPILER_ENV_VARS,
        *reuse.RUN_VARIABLES,
    }
    environment = {**dict.fromkeys(names, "1"), "HOME": "/", "RUNNER_NAME": "a"}
    kept = reuse.behaviour(environment)
    assert kept.keys() == names - reuse.RUN_VARIABLES
    for command in ("run", "cocotb", "native"):
        forwarded = frost.forwarded_environment_names(environment, workflow=command)
        assert set(forwarded) - reuse.RUN_VARIABLES <= kept.keys()


def test_simulations_do_not_read_the_run_variables(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """The keys leave them out, so only the reuse code and one check use them."""
    keys, jobs = push
    readers = {
        "scripts/frost.py": set(),
        "tests/ci_reuse.py": {n for n in reuse.RUN_VARIABLES if "_REUSE_" in n},
        "tests/ci_sim_models.py": {"FROST_SIM_SCOPE"},
        "tests/ci_sim_reuse.py": reuse.RUN_VARIABLES,
        # The scope names the simulators that belong to this run.
        "tests/ci_parallel.py": {"FROST_SIM_SCOPE"},
        reuse.RUNNER: {"FROST_SIM_MODELS", "FROST_SIM_SCOPE"},
    }
    paths = {path for job in jobs for path in keys.selected(job)[1]["files"]}
    for path in sorted(paths):
        if path.endswith((".py", ".mk", "/Makefile", ".c", ".cpp", ".sv")):
            text = keys.checkout.text(path)
            found = {name for name in reuse.RUN_VARIABLES if name in text}
            assert found <= readers.get(path, set()), path


# What each job starts, without the simulation itself.
LOADS = {
    "test-verilator/bram/Real Programs (OpenSBI smoke)": "programs",
    "test-verilator/bram/Real Programs (Cache counters over OpenOCD)": "programs",
    "test-verilator/ddr/Real Programs (Runtime and other)": "programs",
    "test-verilator/bram/Unit Tests A": "units",
    "test-pa-width/1/Unit boundaries": "units",
    "test-arch-compliance/0": "tests/test_arch_compliance.py",
    "test-riscv-tests/0": "tests/test_riscv_tests.py",
    "test-riscv-torture/0": "tests/test_riscv_torture.py",
    "test-testrig-vector/128/core": "tests/test_testrig.py",
    "test-rvv/128-forms-1/4": "tests/rvv_ci.py",
}


def keep(files: Iterable[str], root: Path) -> None:
    """Copy the files that a job keeps to an empty directory."""
    for path in files:
        if (ROOT / path).is_file():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, root / path)


def run_in(root: Path, *command: str) -> subprocess.CompletedProcess[str]:
    """Run a command in a reduced checkout with the runner's import paths."""
    path = ":".join(str(root / part) for part in ("verif", "tests", ""))
    return subprocess.run(
        command,
        cwd=root,
        env={**os.environ, "PYTHONPATH": path, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("name", LOADS)
def test_code_loads_in_the_reduced_checkout(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], tmp_path: Path, name: str
) -> None:
    """The files that a job keeps are enough to collect its tests."""
    keys, jobs = push
    (job,) = (job for job in jobs if job.name == name)
    tests, view = keys.selected(job)
    keep(view["files"], tmp_path)
    benches = [
        (dict(config.extra_env), bench)
        for config in tests.values()
        for bench in config.python_test_module.split(",")
    ]
    scripts = ["coverage_report", "ci_sim_models"]
    if not name.startswith("test-testrig"):
        scripts += ["ci_parallel", "ci_parallel_worker"]
    modules = [({}, script) for script in scripts] + benches
    code = f"import importlib, os\nfor environment, name in {modules!r}:\n"
    code += "    os.environ.update(environment)\n    importlib.import_module(name)\n"
    commands = [[sys.executable, "-c", code]]
    if LOADS[name] in ("programs", "units"):
        node = {"programs": "TestRealPrograms", "units": "TestUnitTests"}[LOADS[name]]
        only = f"tests/test_run_cocotb.py::{node}"
        options = ("--collect-only", "-q", "-p", "no:cacheprovider")
        commands.append([sys.executable, "-m", "pytest", only, *options])
    else:
        commands.append([sys.executable, LOADS[name], "--help"])
    for command in commands:
        result = run_in(tmp_path, *command)
        assert result.returncode == 0, result.stdout[-2000:] + result.stderr


def test_builder_code_loads_in_the_reduced_checkout(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], tmp_path: Path
) -> None:
    """The builder keeps its scripts, the Makefile and every listed source."""
    keys, _ = push
    keep(keys.checkout.files(keys.view(reuse.BUILDER)), tmp_path)
    # Verilator writes this file, and make reads it in a dry run too.
    (tmp_path / "tests/sim_build").mkdir()
    (tmp_path / "tests/sim_build/Vtop.mk").write_text("all:\n")
    root = f"ROOT={tmp_path}"
    sources = ("hw/sim/cpu_tb.sv", "hw/sim/ddr_line_monitor.sv")
    for command in (
        (sys.executable, "-c", "import ci_sim_models, rvv_simulator"),
        ("make", "-n", "-C", "tests", "sim_build/Vtop", root),
        # The preprocessor opens every source of the list and every include.
        ("env", root, "verilator", "-E", "-f", "hw/rtl/frost.f", *sources),
    ):
        result = run_in(tmp_path, *command)
        assert result.returncode == 0, result.stdout[-2000:] + result.stderr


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
    assert record["with"] == {
        "key": "${{ steps.reuse.outputs.key }}",
        "status": "${{ job.status }}",
    }
    rows = matrix_rows(name)
    if name == "test-rvv":
        rows = [{**row, "index": index} for index, row in enumerate(rows)]
    simulated = 0
    for step in (checkout, lookup, *steps, record):
        # A failure that leaves the job's status alone would be recorded as a pass.
        assert "continue-on-error" not in step
        # The job's checkout lacks files, so these would report them as deleted.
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
            for index, row in enumerate(rows):
                archive = step["env"]["ARCHIVE"]
                archive = archive.replace("${{ matrix.vlen }}", str(row["vlen"]))
                archive = archive.replace("${{ strategy.job-index }}", str(index))
                assert reuse.required_evidence(name, row) == [archive]
        elif name == "test-rvv":
            assert "steps.results.outputs.sha256" in str(step), step
        else:
            # A reused job uploads the recorded files under the same condition.
            assert step["uses"].startswith("actions/upload-artifact@"), step
            path = step["with"]["path"]
            selected = [t for t in terms if t not in ("always()", "!cancelled()")]
            for row in rows:
                evidence = reuse.required_evidence(name, row)
                recorded = any(p == path or p.startswith(path) for p in evidence)
                assert recorded is covered(selected, row), (path, row)
    assert simulated >= 2


def covered(terms: list[str], row: dict[str, Any]) -> bool:
    """Evaluate the condition of an upload step for a matrix row."""
    if not terms:
        return True
    (term,) = terms
    if match := re.fullmatch(
        r"contains\(matrix\.shard\.coverage, matrix\.(\w+)\)", term
    ):
        return row[match[1]] in row["shard"]["coverage"]
    assert term == "matrix.coverage == 1"
    return bool(row["coverage"] == 1)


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
    assert '--force "$FROST_SIM_REUSE_FORCE"' in step["run"]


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


def test_builder_keeps_only_the_keyed_files() -> None:
    """It does so before it reads the checkout for the model cache."""
    checkout, prune, *steps = CI_JOBS[reuse.BUILDER]["steps"]
    assert checkout["uses"].startswith("actions/checkout@") and "if" not in prune
    assert prune["env"] == {"PLAN": "${{ needs.build-docker.outputs.sim_keys }}"}
    assert prune["run"] == 'python3 tests/ci_sim_reuse.py prune --plan "$PLAN"'
    assert any("cache-key" in step.get("run", "") for step in steps)


def test_cache_entries_have_the_names_and_paths_of_the_records() -> None:
    """Entries of another path or version would not be found."""
    state, evidence = str(reuse.STATE), str(reuse.EVIDENCE)
    prefix = f"sim-state-v{reuse.SCHEMA}-"
    assert reuse.prefix("k") == f"{prefix}k-"
    names: dict[str, set[str]] = {state: set(), evidence: set()}
    for name in ("sim-reuse", "sim-record"):
        path = ROOT / f".github/actions/{name}/action.yml"
        for step in workflow(path)["runs"]["steps"]:
            if "uses" not in step:
                continue
            # Neither a failed restore nor a failed save changes the job's result.
            assert step["continue-on-error"] is True
            names[step["with"]["path"]].add(step["with"]["key"])
    literal = {name for found in names.values() for name in found if "sim-" in name}
    assert literal == {
        f"{prefix}${{{{ inputs.key }}}}-newest",
        f"sim-evidence-v{reuse.SCHEMA}-${{{{ steps.select.outputs.key }}}}-newest",
    }


def test_records_are_saved_after_a_failure() -> None:
    """The action's own steps also run after a failure or a cancellation."""
    action = workflow(ROOT / ".github/actions/sim-record/action.yml")
    for step in action["runs"]["steps"]:
        assert "always()" in conjuncts(step["if"])
