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

Most tests use a small repository with one program and one bench, and models
of the Actions cache and of GitHub's list of runs. The tests of the workflow
and of a push's keys use this checkout.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import dataclasses
import fnmatch
import functools
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import ci_main_runs
import ci_reuse
import ci_sim_plan
import ci_sim_reuse as reuse
import scripts.frost as frost
from ci_matrix import expand_matrix, workflow
from ci_sim_models import (
    CACHE_BUILD_FILES,
    CACHE_COMPILER_ENV_VARS,
    CACHE_RVV_BUILD_FILES,
)
from ci_verilator import aperture_matrix, job_matrix
from test_run_cocotb import TEST_REGISTRY, CocotbRunConfig

ROOT = Path(__file__).resolve().parents[1]
CI = workflow()
CI_JOBS = CI["jobs"]
CONTEXT: dict[str, Any] = {"tools": "image-1", "lifetime": "5", "block": 1}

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
UNIT_TEST_PARAMS = [f"{name} test" for name in TEST_REGISTRY]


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
    ".github/actions/sim-reuse/action.yml": (
        "outputs:\n"
        "  key:\n"
        "    value: ${{ steps.select.outputs.key }}\n"
        "  run:\n"
        "    value: ${{ steps.decide.outputs.run }}\n"
        "  seed:\n"
        "    value: ${{ steps.select.outputs.seed }}\n"
        "runs: {steps: [{run: tests/ci_sim_reuse.py}]}\n"
    ),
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
MODULES = (
    "ci_main_runs.py",
    "ci_reuse.py",
    "ci_sim_models.py",
    "ci_sim_reuse.py",
    "ci_transfers.py",
    "sim_rvy.py",
)
_MODULE_BYTES: dict[str, bytes] = {
    name: (ROOT / "tests" / name).read_bytes() for name in MODULES
}
_VERIFIED_BASH_STEPS: set[str] = set()
_SHELL_VAR_RE = re.compile(r'"\$([A-Za-z_][A-Za-z0-9_]*)"')
_SHELL_LITERAL_RE = re.compile(r"[A-Za-z0-9_./:=+-]+")
SUBMODULE = "linux/opensbi"
NAME = "test-verilator/bram/CPU"
JOB = "Cocotb CPU (Verilator / bram)"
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


@pytest.fixture(scope="module")
def template_keys(template: Path) -> reuse.KeyMaker:
    """Keep the small repository's scans of the runner host modules."""
    return maker(template)


@pytest.fixture
def share_module_scans(
    template_keys: reuse.KeyMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seed the per-checkout scans only for identical copies of the host code.

    Imports and path literals resolve against tracked names. Registry lookups
    can select all registered names. Each job reads its own working tree and
    computes its own closure, keys and evidence.
    """
    source = template_keys.checkout
    modules = {f"tests/{name}" for name in MODULES}
    scan = reuse.Checkout.references
    lookups = reuse.KeyMaker.used_tests

    def matches(checkout: reuse.Checkout, path: str) -> bool:
        return (
            path in modules
            and checkout.entries.keys() == source.entries.keys()
            and checkout.text(path) == source.text(path)
        )

    def references(
        checkout: reuse.Checkout, path: str, *, imports_only: bool = False
    ) -> set[str]:
        if (
            not imports_only
            and path not in checkout._references
            and matches(checkout, path)
        ):
            checkout._references[path] = scan(source, path).copy()
        return scan(checkout, path, imports_only=imports_only)

    def used_tests(keys: reuse.KeyMaker, path: str) -> set[str]:
        if (
            path not in keys._uses
            and keys.registry.keys() == template_keys.registry.keys()
            and matches(keys.checkout, path)
        ):
            keys._uses[path] = lookups(template_keys, path).copy()
        return lookups(keys, path)

    monkeypatch.setattr(reuse.Checkout, "references", references)
    monkeypatch.setattr(reuse.KeyMaker, "used_tests", used_tests)


@pytest.fixture
def repository(template: Path, tmp_path: Path, share_module_scans: None) -> Path:
    """Return a copy of the small repository."""
    root = tmp_path / "checkout"
    shutil.copytree(template, root)
    return root


def test_template_module_scans(repository: Path) -> None:
    """A copy shares parsing but observes edits and newly tracked imports."""
    path = "tests/ci_sim_reuse.py"
    first = maker(repository)
    refs = first.checkout.references(path)
    assert "scripts/frost.py" in refs
    assert not first.used_tests(path)
    second = maker(repository)
    with patch.object(ast, "parse", wraps=ast.parse) as parse:
        assert second.checkout.references(path) == refs
        assert not second.used_tests(path)
        parse.assert_not_called()
    assert "scripts/frost.py" not in second.checkout.references(path, imports_only=True)

    # A working tree edit can leave both the file times and HEAD unchanged.
    original = (repository / path).read_text()
    keep_times(repository / path, "import helper\nTEST_REGISTRY['cpu']\n")
    changed = maker(repository)
    assert changed.checkout.references(path) == {"tests/helper.py"}
    assert changed.used_tests(path) == {"cpu"}
    keep_times(repository / path, original)
    edit(repository, "tests/json.py", "")
    assert "tests/json.py" in maker(repository).checkout.references(path)


def test_import_only_closure_follows_relative_imports(repository: Path) -> None:
    """Follow explicit imports and package initializers without inferring named files."""
    entry = "sw/apps/demo_import_entry.py"
    unused = "sw/apps/demo_import_unused.py"
    conftest = "sw/apps/demo_import_pkg/conftest.py"
    search_root = "sw/apps/__init__.py"
    files = {
        entry: 'from demo_import_pkg.inner import config\nextra = "demo_import_unused.py"\n',
        "sw/apps/demo_import_pkg/__init__.py": "from .defaults import VALUE\n",
        "sw/apps/demo_import_pkg/defaults.py": "VALUE = 1\n",
        "sw/apps/demo_import_pkg/other.py": "VALUE = 2\n",
        "sw/apps/demo_import_pkg/inner/__init__.py": "",
        "sw/apps/demo_import_pkg/inner/config.py": "from ..other import VALUE\nfrom . import sibling\n",
        "sw/apps/demo_import_pkg/inner/sibling.py": "VALUE = 3\n",
        unused: "",
        conftest: "",
        search_root: "",
    }
    for name, contents in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    commit(repository)
    checkout = reuse.Checkout(repository)
    assert {unused, conftest, search_root} <= checkout.closure([entry])
    expected = set(files) - {unused, conftest, search_root}
    assert checkout.closure([entry], imports_only=True) == expected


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
        ("tests/ci_sim_reuse.py", "VALUE = 1\n"),
        ("tests/ci_sim_models.py", "VALUE = 1\n"),  # builds the simulators
        ("tests/fixtures/added.json", "{}\n"),
        ("tests/other_allowlist.txt", "entry 1\n"),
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
    "name", ["cocotb_clock_allowlist.txt", "combinational_reset_allowlist.txt"]
)
def test_only_allowlist_readers_see_edits(repository: Path, name: str) -> None:
    """The host checks own these data files. An explicit reader needs the bytes."""
    path = f"tests/{name}"
    original = key(repository)
    edit(repository, path, "entry 1\n")
    assert key(repository) == original
    assert path not in seen(repository)
    edit(repository, path + ".bak", "other data\n")
    assert key(repository) != original
    edit(
        repository,
        "tests/helper.py",
        "from pathlib import Path\n"
        f"data = Path(__file__).with_name({name!r}).read_text()\n",
    )
    assert path in seen(repository)
    reader = key(repository)
    edit(repository, path, "entry 2\n")
    assert key(repository) != reader


@pytest.mark.parametrize("schema", [3, 4])
def test_simulation_key_migration(monkeypatch: pytest.MonkeyPatch, schema: int) -> None:
    """Old pass and evidence keys must differ even with the same file set."""
    key = reuse.files_key("values", {})
    prefixes = [reuse.prefix("k", kind) for kind in ("pass", "evidence")]
    monkeypatch.setattr(reuse, "SCHEMA", schema)
    assert reuse.files_key("values", {}) != key
    for kind, prefix in zip(("pass", "evidence"), prefixes, strict=True):
        assert reuse.prefix("k", kind) != prefix


def test_shell_step_can_read_allowlist(repository: Path) -> None:
    """A shell command can name the same file as a Python helper."""
    path = "tests/cocotb_clock_allowlist.txt"
    action = ".github/actions/sim-models/action.yml"
    edit(repository, path, "entry 1\n")
    edit(repository, action, f"runs: {{steps: [{{run: cat /workspace/{path}}}]}}\n")
    assert path in seen(repository)
    reader = key(repository)
    edit(repository, path, "entry 2\n")
    assert key(repository) != reader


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
        "tests/cocotb_clock_allowlist.txt",
        "tests/combinational_reset_allowlist.txt",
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
    """A script in an OTHER_TREES subdirectory keeps only that subdirectory."""
    edit(repository, "fpga/build/step.tcl", "exit\n")
    edit(repository, "fpga/ooc/run.tcl", "exit\n")
    assert not any(path.startswith("fpga/") for path in seen(repository))
    edit(repository, "fpga/debug/probe.py", "")
    edit(repository, "fpga/debug/probe.cfg", "mode=1\n")
    edit(repository, "verif/cocotb_tests/test_cpu.py", "TOOL = 'debug/probe.py'\n")
    files = seen(repository)
    assert {"fpga/debug/probe.py", "fpga/debug/probe.cfg"} <= files
    assert "fpga/build/step.tcl" not in files
    assert "fpga/ooc/run.tcl" not in files

    # Edits, additions and deletions in the referenced subdirectory change the key.
    before = key(repository)
    edit(repository, "fpga/debug/probe.cfg", "mode=2\n")
    assert key(repository) != before
    before = key(repository)
    edit(repository, "fpga/debug/helper.tcl", "puts ok\n")
    assert key(repository) != before
    before = key(repository)
    edit(repository, "fpga/debug/helper.tcl", None)
    assert key(repository) != before

    # Unrelated fpga/ subdirectories leave the key unchanged.
    before = key(repository)
    edit(repository, "fpga/build/step.tcl", "puts build\n")
    edit(repository, "fpga/load_software/load_software.py", "VALUE = 1\n")
    edit(repository, "fpga/ooc/run.tcl", "puts ooc\n")
    assert key(repository) == before


@pytest.mark.parametrize(
    "expression",
    (
        'Path("fpga/debug") / "openocd_sim.cfg"',
        'pathlib.Path("fpga", "debug") / "openocd_sim.cfg"',
    ),
)
def test_joined_path_constructor_in_pruned_job(
    repository: Path, expression: str
) -> None:
    """Path constructor components participate in the same key as slash operands."""
    edit(repository, "fpga/debug/openocd_sim.cfg", "adapter speed 1000\n")
    edit(repository, "fpga/debug/other.py", "VALUE = 1\n")
    edit(
        repository,
        "verif/cocotb_tests/test_cpu.py",
        f"import pathlib\nfrom pathlib import Path\nCFG = {expression}\n",
    )
    files = seen(repository)
    assert "fpga/debug/openocd_sim.cfg" in files
    assert "fpga/debug/other.py" not in files
    before = key(repository)
    edit(repository, "fpga/debug/openocd_sim.cfg", "adapter speed 2000\n")
    assert key(repository) != before


def test_absolute_joined_operand_does_not_invent_relative_dependency(
    repository: Path,
) -> None:
    """A slash operand rooted at / replaces all earlier path components."""
    edit(repository, "fpga/debug/openocd_sim.cfg", "adapter speed 1000\n")
    edit(
        repository,
        "verif/cocotb_tests/test_cpu.py",
        'from pathlib import Path\nCFG = Path("fpga") / "debug" / "/openocd_sim.cfg"\n',
    )
    assert "fpga/debug/openocd_sim.cfg" not in seen(repository)


def test_joined_path_literals_and_top_level_fpga_scripts(repository: Path) -> None:
    """Chained Path '/' literals keep only the named file; unlisted fpga/ fails safe."""
    edit(repository, "fpga/debug/openocd_sim.cfg", "adapter speed 1000\n")
    edit(repository, "fpga/debug/other.py", "VALUE = 1\n")
    edit(repository, "fpga/build/step.tcl", "exit\n")
    edit(
        repository,
        "verif/cocotb_tests/test_cpu.py",
        "from pathlib import Path\n"
        'CFG = Path(__file__).resolve().parents[1] / "fpga" / "debug" / "openocd_sim.cfg"\n',
    )
    files = seen(repository)
    assert "fpga/debug/openocd_sim.cfg" in files
    assert "fpga/debug/other.py" not in files
    assert "fpga/build/step.tcl" not in files
    before = key(repository)
    edit(repository, "fpga/debug/openocd_sim.cfg", "adapter speed 2000\n")
    assert key(repository) != before
    before = key(repository)
    edit(repository, "fpga/debug/openocd_sim.cfg", None)
    assert key(repository) != before

    # A top-level script directly under fpga/ keeps its own references only.
    edit(repository, "fpga/hw_regression.py", "CFG = 'fpga/debug/extra.tcl'\n")
    edit(repository, "fpga/debug/extra.tcl", "puts ok\n")
    edit(
        repository,
        "verif/cocotb_tests/test_cpu.py",
        "SCRIPT = 'fpga/hw_regression.py'\n",
    )
    files = seen(repository)
    assert {"fpga/hw_regression.py", "fpga/debug/extra.tcl"} <= files
    assert "fpga/debug/other.py" not in files
    assert "fpga/build/step.tcl" not in files
    before = key(repository)
    edit(repository, "fpga/hw_regression.py", "CFG = 'fpga/debug/extra.tcl'\nX = 1\n")
    assert key(repository) != before

    # Non-Python, non-Markdown files outside the listed fpga/ subdirs stay in every key.
    before = key(repository)
    edit(repository, "fpga/top.cfg", "flag=1\n")
    assert key(repository) != before
    assert "fpga/top.cfg" in seen(repository)
    before = key(repository)
    edit(repository, "fpga/new_subdir/settings.tcl", "set x 1\n")
    assert key(repository) != before
    assert "fpga/new_subdir/settings.tcl" in seen(repository)


def test_optional_probe_negative_case_is_documented_behavior(repository: Path) -> None:
    """Pruning drops unreferenced files even if code checks their existence optionally."""
    edit(repository, "fpga/ooc/optional.cfg", "enabled=1\n")
    edit(
        repository,
        "verif/cocotb_tests/test_cpu.py",
        "from pathlib import Path\n"
        "def present(root):\n"
        "    return (root / 'fpga' / 'ooc' / ('opt' + 'ional.cfg')).exists()\n",
    )
    before = key(repository)
    edit(repository, "fpga/ooc/optional.cfg", "enabled=2\n")
    assert key(repository) == before
    checkout = reuse.Checkout(repository)
    files = maker(repository).selected(simulation(repository))[1]["files"]
    assert "fpga/ooc/optional.cfg" not in files
    checkout.prune(files)
    assert not (repository / "fpga/ooc/optional.cfg").exists()


@pytest.mark.parametrize("path", ["sw/apps/hello/main.c", *sorted(reuse.BY_VALUE)])
def test_key_changes_with_a_file_mode(repository: Path, path: str) -> None:
    """The mode does not show in the contents, or in the values of a file."""
    before = key(repository)
    (repository / path).chmod(0o755)
    commit(repository)
    assert key(repository) != before


def test_key_changes_with_a_submodule_commit(repository: Path) -> None:
    """A submodule has no contents in the checkout that names its commit."""
    before = key(repository)
    entry = f"160000,{'2' * 40},{SUBMODULE}"
    git(repository, "update-index", "--cacheinfo", entry)
    git(repository, "commit", "-q", "-m", "submodule")
    assert key(repository) != before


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
        # This code gives each test its id and its marks.
        ("tests/test_run_cocotb.py", "{name} test", "{name}", True),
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
        # What pytest collects: a test, its id, its marks and whether it skips.
        {"collected": (("cpu", "id", ("cpu",), (), False),)},
        {"collected": (("cpu", "other", ("cpu",), (), False),)},
        {"collected": (("cpu", "id", ("cpu",), (("skip", (), {}),), False),)},
        {"collected": (("cpu", "id", ("cpu",), (), True),)},
        {"skipped": {"cpu": config}},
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
    template: Path, tmp_path: Path
) -> None:
    """The runner host and the image have the checkout in different places."""
    # Discover every dependency independently in both locations.
    other = tmp_path / "another/place"
    shutil.copytree(template, other)
    assert key(other) == key(template)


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


def test_push_context() -> None:
    """The keys name the image, the count and the first run of the block."""
    assert reuse.push_context("image-1", "5", "1") == CONTEXT
    for arguments in (("", "5", "1"), ("image-1", "", "1"), ("image-1", "5", "")):
        with pytest.raises(ci_reuse.ReuseKeyError):
            reuse.push_context(*arguments)
    with pytest.raises(ci_reuse.ReuseKeyError):
        reuse.push_context("image-1", "5", "-1")


# ---------------------------------------------------------------------------
# The expressions of the workflow
# ---------------------------------------------------------------------------

PLACES = ("if", "env", "job env", "run", "strategy", "runner", "builder", "action")
# Whether a job can use a value anywhere, because its key holds the value.
EXPRESSIONS = {
    "matrix.shard.name": True,
    "startsWith(matrix.shard.name, 'Unit vars.X') && '360' || 240": True,
    # Workflow and composite-action inputs are scoped explicitly in RUN_VALUES.
    "github.event_name == 'push' && !inputs.arch_ddr": False,
    "inputs.attempt": False,
    "fromJSON(inputs.matrix).artifact_index": False,
    # Seed fallbacks are scoped to verified simulation seed fields, never arbitrary places.
    "steps.reuse.outputs.seed || format('{0}-{1}', github.run_id, 2)": False,
    # Unkeyed naming-only matrix fields (any casing), bare matrix, wildcards,
    # and quoted closing delimiters are refused.
    "matrix.artifact_index": False,
    "matrix.ARTIFACT_INDEX": False,
    "MATRIX.Artifact_Index": False,
    "matrix['artifact_index']": False,
    "toJSON(matrix)": False,
    "toJSON(matrix.*)": False,
    "toJSON(env.*)": False,
    "format('{{}}-{0}', github.run_id)": False,
    "ENV.FROST_REUSE_COMMIT": False,
    # A repository setting, or a property of the machine or the person.
    "vars.FROST_EXTRA": False,
    "secrets.TOKEN": False,
    "github.actor": False,
    "github.event.sender.login": False,
    "runner.name": False,
    "hashFiles('tests/*.py')": False,
    "matrix.shard.workers || vars.WORKERS": False,
    "fromJSON(vars.TEST_MATRIX)": False,
    # These name the run, or depend on its other steps and jobs.
    "github.run_id": False,
    "github.run_attempt": False,
    "github.sha": False,
    "github.event.head_commit.message": False,
    "job.check_run_id": False,
    "strategy.job-index": False,
    "steps.probe.outputs.value": False,
    "needs.gate.outputs.main_run": False,
    "env.FROST_REUSE_COMMIT": False,
    "github.run_id || steps.reuse.outputs.seed": False,
    "steps.reuse.outputs.seed || github.run_id": False,
    "format('{0}', github.run_id)": False,
}


def place_expression(root: Path, place: str, expression: str) -> dict[str, Any]:
    """Return a workflow that uses an expression in a part of the test job."""
    text: dict[str, Any] = json.loads(FILES[".github/workflows/ci.yml"])
    job, builder = text["jobs"]["test-verilator"], text["jobs"]["build-sim-models"]
    value = f"a ${{{{ {expression} }}}}"
    step = {"run": "x", "shell": "bash", "env": {"SEED": value}}
    if place == "if":
        job["steps"] = [*job["steps"], {"run": "x", "if": expression}]
    elif place == "env":
        job["steps"] = [*job["steps"], step]
    elif place == "job env":
        job["env"] = {"SEED": value}
    elif place == "run":
        job["steps"] = [*job["steps"], {"run": f"x {value}"}]
    elif place == "strategy":
        job["strategy"]["matrix"] = value
    elif place == "runner":
        job["runs-on"] = value
    elif place == "builder":
        builder["steps"] = [*builder["steps"], step]
    else:
        path = root / ".github/actions/sim-models/action.yml"
        path.write_text(json.dumps({"runs": {"steps": [step]}}))
    return text


@pytest.mark.parametrize("place", PLACES)
def test_workflow_uses_only_keyed_values(repository: Path, place: str) -> None:
    """Any other value could change a job without changing its key."""
    checkout = reuse.Checkout(repository)
    for expression, keyed in EXPRESSIONS.items():
        text = place_expression(repository, place, expression)
        keys = reuse.KeyMaker(checkout, text, CONTEXT, {})
        if keyed:
            assert keys.view("test-verilator")
        else:
            with pytest.raises(ci_reuse.ReuseKeyError, match="no key holds"):
                keys.view("test-verilator")


def views(root: Path, job: str, *steps: dict[str, Any]) -> reuse.KeyMaker:
    """Return the keys of a workflow in which a job has more steps."""
    text = json.loads(FILES[".github/workflows/ci.yml"])
    text["jobs"][job]["steps"] += steps
    return reuse.KeyMaker(reuse.Checkout(root), text, CONTEXT, {})


@pytest.mark.parametrize("field", ["env", "run"])
def test_jobs_with_keyed_results_can_use_the_run(repository: Path, field: str) -> None:
    """The gate and the image's job pass on the count, the rows and the image."""
    for expression, keyed in (("github.run_id", True), ("vars.IMAGE", False)):
        keys = views(repository, "gate", {field: f"${{{{ {expression} }}}}"})
        if keyed:
            assert keys.view("test-verilator")
        else:
            with pytest.raises(ci_reuse.ReuseKeyError, match="vars.IMAGE"):
                keys.view("test-verilator")


@pytest.mark.parametrize(
    "command,name",
    [
        ("echo $GITHUB_RUN_ID", "GITHUB_RUN_ID"),
        ("SEED=${GITHUB_SHA:0:8} make", "GITHUB_SHA"),
        ("echo $RUNNER_NAME", "RUNNER_NAME"),
        ("echo $FROST_REUSE_COMMIT", "FROST_REUSE_COMMIT"),
        # A statement permitted for build-sim-models/build-or-restore is refused elsewhere.
        (
            reuse.RUN_STATEMENTS[("build-sim-models", "build-or-restore")][0],
            "GITHUB_RUN_ID",
        ),
        ("echo $GITHUB_JOB >> $GITHUB_STEP_SUMMARY", ""),
    ],
)
def test_step_does_not_read_the_run_from_its_environment(
    repository: Path, command: str, name: str
) -> None:
    """The runner gives every step the values that the expressions cannot use."""
    keys = views(repository, "test-verilator", {"run": command})
    if name:
        with pytest.raises(ci_reuse.ReuseKeyError, match=f"no key holds {name}"):
            keys.view("test-verilator")
    else:
        assert keys.view("test-verilator")
    # The scoped build-sim-models statement is accepted only in its exact step.
    allowed_stmt = reuse.RUN_STATEMENTS[("build-sim-models", "build-or-restore")][0]
    scoped = views(
        repository, "build-sim-models", {"id": "build-or-restore", "run": allowed_stmt}
    )
    assert scoped.view("test-verilator")


def test_step_that_no_push_runs_can_use_any_value(repository: Path) -> None:
    """Its condition must require a manual run, whatever else it says."""
    step = {"run": "x ${{ github.sha }}"}
    manual = "github.event_name == 'workflow_dispatch' && inputs.all"
    assert views(repository, "test-verilator", {**step, "if": manual}).view(
        "test-verilator"
    )
    keys = views(repository, "test-verilator", {**step, "if": f"{manual} || always()"})
    with pytest.raises(ci_reuse.ReuseKeyError, match="github.sha"):
        keys.view("test-verilator")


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
        self.github = GitHub(directory)
        self.plans: dict[tuple[str, bool], dict[str, Any]] = {}

    def plan(self, main: Path, reuse_on: bool) -> dict[str, Any]:
        """Return a copy of what the build-docker job plans for a commit."""
        chosen = (git(main, "rev-parse", "HEAD"), reuse_on)
        if chosen not in self.plans:
            fresh = ["test-verilator/bram/Fresh"]
            self.plans[chosen] = reuse.main_plan(
                maker(main), [simulation(main)], fresh, reuse_on
            )
        return copy.deepcopy(self.plans[chosen])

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


@functools.cache
def action_steps(action: str) -> list[dict[str, Any]]:
    """Return the steps of a local action."""
    text = workflow(ROOT / ".github/actions" / action / "action.yml")
    steps: list[dict[str, Any]] = text["runs"]["steps"]
    return steps


class GitHub:
    """GitHub's list of runs with every attempt of the test job.

    Its gh command prints the list, or fails during an outage.
    """

    def __init__(self, directory: Path) -> None:
        """Start without runs."""
        self.directory = directory / "bin"
        self.directory.mkdir()
        self.runs: dict[int, dict[str, Any]] = {}
        self.time = 0
        self.outage = False
        tool = self.directory / "gh"
        tool.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.call"\ncat "$0.json"\n')
        tool.chmod(0o755)

    def now(self) -> str:
        """Return a time that is later than every earlier one."""
        self.time += 1
        return f"2026-01-01T{self.time // 60:02}:{self.time % 60:02}:00Z"

    def run(self, number: int, message: str = "Add", event: str = "push") -> None:
        """List a run, and those before it. Run numbers have no gaps."""
        for each in range(1, number + 1):
            self.runs.setdefault(
                each,
                {
                    "databaseId": 5000 + each,
                    "runNumber": each,
                    "event": event,
                    "message": message,
                    "attempts": {},
                },
            )

    def attempt(self, number: int, status: str = "IN_PROGRESS") -> int:
        """List another attempt of the job in a run and return GitHub's number."""
        name = 9001 + sum(len(run["attempts"]) for run in self.runs.values())
        self.runs[number]["attempts"][name] = {
            "databaseId": name,
            "status": status,
            "conclusion": None,
            "startedAt": self.now(),
            "completedAt": None,
        }
        return name

    def end(self, name: int, conclusion: str) -> None:
        """End an attempt."""
        for run in self.runs.values():
            if attempt := run["attempts"].get(name):
                attempt["status"], attempt["conclusion"] = "COMPLETED", conclusion
                attempt["completedAt"] = self.now()

    def nodes(self) -> list[dict[str, Any]]:
        """Return the newest runs as GitHub's answer lists them."""
        found = []
        for run in sorted(self.runs.values(), key=lambda r: -r["runNumber"]):
            attempts = list(run["attempts"].values())
            suite = {
                "commit": {"oid": "1" * 40, "message": run["message"]},
                "checkRuns": {"totalCount": len(attempts), "nodes": attempts},
            }
            fields = {k: v for k, v in run.items() if k not in ("message", "attempts")}
            found.append({**fields, "checkSuite": suite})
        return found[: ci_main_runs.LISTED]

    def answer(self) -> None:
        """Let the gh command print the list as it is at this time."""
        path = self.directory / "gh.json"
        path.unlink(missing_ok=True)
        if not self.outage:
            answer = {"data": {"resource": {"runs": {"nodes": self.nodes()}}}}
            path.write_text(json.dumps(answer))


class Job:
    """One attempt of the test job on a machine of its own."""

    def __init__(
        self,
        main: Path,
        cache: Cache,
        run: int,
        attempt: int = 1,
        marked: bool = False,
        force: bool = False,
        reuse_on: bool = True,
        variables: Mapping[str, str] | None = None,
    ) -> None:
        """Check out main and plan the job as the run's build-docker job does."""
        self.cache = cache
        self.github = cache.github
        self.number = run
        self.root = cache.directory / f"machine-{run}-{attempt}" / "checkout"
        shutil.copytree(main, self.root)
        self.failed = False
        self.output = ""
        self.github.run(run - 1)
        self.github.run(run, "Explain it [no-rtl]" if marked else "Add")
        self.row = dict(simulation(main).row)
        self.plan = cache.plan(main, reuse_on)
        self.environment = {
            "PATH": f"{self.github.directory}:{os.environ['PATH']}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GITHUB_JOB": "test-verilator",
            "GITHUB_RUN_ID": str(5000 + run),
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
            if kind == "github":
                return repr({"token": "secret"}[name])
            step, _, output = name.partition(".outputs.")
            return repr(self.outputs.get(step, {}).get(output, ""))

        code = re.sub(r"\b(?:steps|inputs|github)\.[\w.-]+", look, text)
        for old, new in (("&&", "and"), ("||", "or"), ("always()", "True")):
            code = code.replace(old, new)
        return eval(" ".join(code.split()), {"__builtins__": {}})

    def fill(self, text: Any) -> Any:
        """Replace the expressions in a field of an action."""
        if not isinstance(text, str):
            return text
        return re.sub(r"\$\{\{ (.*?) \}\}", lambda m: str(self.value(m[1])), text)

    def _parse_inprocess_sim_reuse(
        self, command: str, env: Mapping[str, str]
    ) -> list[str] | None:
        """Parse simple ``python3 tests/ci_sim_reuse.py ...`` steps into argv."""
        if "PYTHONPATH" in env or any(
            ch.isspace() and ch not in " \t" for ch in command
        ):
            return None
        tokens = command.split()
        if (
            len(tokens) < 3
            or tokens[0] != "python3"
            or tokens[1] != "tests/ci_sim_reuse.py"
        ):
            return None
        argv: list[str] = []
        for tok in tokens[2:]:
            match = _SHELL_VAR_RE.fullmatch(tok)
            if match is not None:
                argv.append(env.get(match.group(1), ""))
            elif _SHELL_LITERAL_RE.fullmatch(tok):
                argv.append(tok)
            else:
                return None
        return argv

    def _modules_match_source(self) -> bool:
        """Return True when the temporary repo carries unmodified ci_* helper scripts."""
        for name, expected in _MODULE_BYTES.items():
            target = self.root / "tests" / name
            if not target.is_file() or target.read_bytes() != expected:
                return False
        return True

    def shell(self, step: Mapping[str, Any]) -> int:
        """Run a shell step of an action and return its status."""
        assert step["shell"] == "bash"
        variables = {k: self.fill(v) for k, v in step.get("env", {}).items()}
        step_env = {**self.environment, **variables}
        command = step["run"]
        if command in _VERIFIED_BASH_STEPS and self._modules_match_source():
            argv = self._parse_inprocess_sim_reuse(command, step_env)
            if argv is not None:
                stdout = io.StringIO()
                stderr = io.StringIO()
                orig_env = os.environ.copy()
                orig_cwd = os.getcwd()
                orig_root = reuse.ROOT
                rc = 0
                try:
                    os.environ.clear()
                    os.environ.update(step_env)
                    os.chdir(self.root)
                    reuse.ROOT = self.root
                    with (
                        contextlib.redirect_stdout(stdout),
                        contextlib.redirect_stderr(stderr),
                    ):
                        rc = reuse.main(argv)
                except SystemExit as exc:
                    if exc.code is None:
                        rc = 0
                    elif isinstance(exc.code, int):
                        rc = exc.code
                    else:
                        stderr.write(f"{exc.code}\n")
                        rc = 1
                except Exception:  # noqa: BLE001
                    stderr.write(traceback.format_exc())
                    rc = 1
                finally:
                    reuse.ROOT = orig_root
                    os.chdir(orig_cwd)
                    os.environ.clear()
                    os.environ.update(orig_env)
                self.output += stdout.getvalue() + stderr.getvalue()
                return rc
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", command],
            cwd=self.root,
            env=step_env,
            capture_output=True,
            text=True,
        )
        self.output += result.stdout + result.stderr
        if (
            result.returncode == 0
            and self._parse_inprocess_sim_reuse(command, step_env) is not None
        ):
            _VERIFIED_BASH_STEPS.add(command)
        return result.returncode

    def action(self, action: str, /, **inputs: str) -> dict[str, str]:
        """Run every step of an action and return its shell steps' outputs."""
        self.inputs = inputs
        self.outputs: dict[str, dict[str, str]] = {}
        output = Path(self.environment["GITHUB_OUTPUT"])
        for step in action_steps(action):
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
            output.write_text("")
            status = self.shell(step)
            lines = output.read_text().splitlines()
            self.outputs[step.get("id", "")] = dict(ln.split("=", 1) for ln in lines)
            if status and not step.get("continue-on-error"):
                self.failed = True
                break
        return {k: v for found in self.outputs.values() for k, v in found.items()}

    def start(
        self,
        label: str = "bram/CPU",
        matrix: Mapping[str, Any] | None = None,
        fetch: Callable[[Path], object] = lambda root: None,
    ) -> bool:
        """Look for an earlier pass and return whether the job simulates.

        A job that simulates fetches its submodules and its simulators first.
        """
        self.name = self.github.attempt(self.number)
        self.github.answer()
        self.found = self.action(
            "sim-reuse",
            plan=json.dumps(self.plan),
            label=label,
            matrix=json.dumps(self.row if matrix is None else matrix),
            name=JOB,
            attempt=str(self.name),
        )
        if self.failed or self.found["run"] == "false":
            self.end("FAILURE" if self.failed else "SUCCESS")
            return False
        fetch(self.root)
        # The last step after the simulators are there.
        self.shell(action_steps("sim-models")[-1])
        return True

    def record(self, status: str = "success") -> None:
        """Leave the files of a simulation and record how it ended."""
        if status == "success" and not (self.root / EVIDENCE).exists():
            (self.root / EVIDENCE).parent.mkdir()
            (self.root / EVIDENCE).write_text(f"{self.number}\n")
        if self.found["key"]:
            self.action("sim-record", status=status)

    def end(self, conclusion: str) -> None:
        """Let GitHub list the job with its conclusion."""
        self.github.end(self.name, conclusion)

    def finish(self, status: str = "success") -> None:
        """Record how the job ended, and end it."""
        self.record(status)
        self.end(status.upper())

    def passes(self) -> Job:
        """Simulate and record a pass."""
        assert self.start(), self.output
        self.finish()
        assert self.cache.names[-1] == self.entry(), self.output
        return self

    def entry(self) -> str:
        """Return the name of the cache entry of this attempt's pass."""
        run, attempt = (
            self.environment[f"GITHUB_RUN_{name}"] for name in ("ID", "ATTEMPT")
        )
        return f"{reuse.prefix(self.found['key'])}{run}-{attempt}"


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


@pytest.fixture(scope="module")
def main_template(template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create a template repository already at a commit that picks no canary."""
    root = tmp_path_factory.mktemp("main_template") / "checkout"
    shutil.copytree(template, root)
    return pick(root)


@pytest.fixture
def main(main_template: Path, tmp_path: Path, share_module_scans: None) -> Path:
    """Return the small repository at a commit that picks no canary."""
    root = tmp_path / "checkout"
    shutil.copytree(main_template, root)
    return root


def test_pass_is_reused_by_every_later_run(main: Path, cache: Cache) -> None:
    """Each job uploads the first run's files again and records nothing."""
    first = Job(main, cache, run=1).passes()
    assert "no earlier run" in first.output
    saved = list(cache.names)
    assert len(saved) == 2
    edit(main, "README.md", "# Changed\n")
    pick(main)
    for run in range(2, 6):
        job = Job(main, cache, run=run, marked=run == 4)
        assert not job.start() and not job.failed
        assert (job.root / EVIDENCE).read_text() == "1\n"
        assert "https://example.invalid/runs/1" in job.output
        assert job.found["seed"] == first.found["seed"]
        assert job.found["key"] == first.found["key"]
    assert cache.names == saved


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
    assert Job(pick(main), cache, run=2).start() is run


@pytest.mark.parametrize(
    "name", ["COCOTB_RANDOM_SEED", "FROST_SIM_CXX", "PYTEST_ADDOPTS", "WAVES"]
)
def test_environment_enters_the_key(main: Path, cache: Cache, name: str) -> None:
    """The wrapper passes these variables of the runner to the image."""
    Job(main, cache, run=1).passes()
    job = Job(main, cache, run=2, variables={name: "1"})
    assert job.start()
    job.finish()
    # The variables that name a run do not, and others do not reach the image.
    others = {"RUNNER_NAME": "b", "FROST_SIM_SCOPE": "3"}
    assert not Job(main, cache, run=3, variables=others).start()


# ---------------------------------------------------------------------------
# Attempts that end without a pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["failure", "cancelled", None])
@pytest.mark.parametrize("cause", ["canary", "forced", "rerun"])
def test_repeated_simulation_replaces_the_pass(
    main: Path, cache: Cache, status: str | None, cause: str
) -> None:
    """A pass ends when its simulation is repeated and does not pass again.

    None stands for a job whose machine is gone, like after a hard timeout. It
    runs no further step, but GitHub ends it.
    """
    Job(main, cache, run=1).passes()
    saved = list(cache.names)
    pick(main, chosen=cause == "canary")
    if cause == "rerun":
        job = Job(main, cache, run=1, attempt=2)
    else:
        job = Job(main, cache, run=2, force=cause == "forced")
    assert job.start() and ("canary" if cause == "canary" else "forced") in job.output
    if status:
        job.finish(status)
    else:
        job.end("FAILURE")
    assert cache.names == saved
    found = "::error::" in job.output and "https://example.invalid/runs/1" in job.output
    assert found == (status == "failure")
    after = Job(pick(main), cache, run=3)
    assert after.start() and "did not pass" in after.output


def test_failure_without_a_known_pass(main: Path, cache: Cache) -> None:
    """The next run simulates, and its pass counts."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.finish("failure")
    assert "::error::" not in job.output and not cache.names
    Job(main, cache, run=2).passes()
    assert not Job(main, cache, run=3).start()


@pytest.mark.parametrize("status", ["failure", None])
@pytest.mark.parametrize("run,attempt", [(2, 1), (1, 2)])
def test_attempt_during_a_cache_outage_counts(
    main: Path, cache: Cache, status: str | None, run: int, attempt: int
) -> None:
    """It finds no pass and leaves no trace in the cache."""
    Job(main, cache, run=1).passes()
    names, cache.names, cache.lost = cache.names, [], re.compile("")
    job = Job(main, cache, run=run, attempt=attempt)
    assert job.start() and "no earlier run" in job.output
    if status:
        job.finish(status)
    else:
        job.end("FAILURE")
    assert not cache.names
    cache.names, cache.lost = names, re.compile("(?!)")
    after = Job(main, cache, run=3)
    assert after.start() and "did not pass" in after.output


def test_evicted_pass_does_not_bring_back_an_older_one(
    main: Path, cache: Cache
) -> None:
    """A failure after a pass ends it, whatever entries GitHub drops later."""
    Job(main, cache, run=1).passes()
    first = list(cache.names)
    job = Job(main, cache, run=2, force=True)
    assert job.start()
    job.finish("failure")
    Job(main, cache, run=3).passes()
    assert not Job(main, cache, run=4).start()
    cache.names = first
    after = Job(main, cache, run=5)
    assert after.start() and "did not pass" in after.output


@pytest.mark.parametrize("conclusion", ["FAILURE", "CANCELLED", "TIMED_OUT"])
def test_job_that_fails_after_its_record(
    main: Path, cache: Cache, conclusion: str
) -> None:
    """A last step can fail, or a person can cancel the job while it saves."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.record()
    assert cache.names[-1] == job.entry()
    job.end(conclusion)
    after = Job(main, cache, run=2)
    assert after.start() and "recorded the pass as passed" in after.output


def test_record_of_a_job_that_has_not_ended(main: Path, cache: Cache) -> None:
    """The pass counts when GitHub lists the whole job as passed."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.record()
    after = Job(main, cache, run=2, marked=True)
    assert after.start() and "recorded the pass as passed" in after.output
    job.end("SUCCESS")
    after.finish()
    assert not Job(main, cache, run=3).start()


def test_run_without_the_job_does_not_count(main: Path, cache: Cache) -> None:
    """A run can be cancelled before the job starts, or fail to build its image."""
    Job(main, cache, run=1).passes()
    cache.github.run(3)
    # GitHub already gives a waiting job a start time.
    cache.github.attempt(3, "QUEUED")
    assert not Job(main, cache, run=4).start()


@pytest.mark.parametrize("lost", ["sim-pass", "sim-evidence"])
def test_pass_that_is_not_saved_is_not_reused(
    main: Path, cache: Cache, lost: str
) -> None:
    """A record without its evidence would never be complete."""
    cache.lost = re.compile(lost)
    job = Job(main, cache, run=1)
    assert job.start()
    job.finish()
    assert not any(name.startswith("sim-pass-") for name in cache.names)
    cache.lost = re.compile("(?!)")
    after = Job(main, cache, run=2)
    assert after.start() and "no earlier run" in after.output


def test_interrupted_restore_runs_the_job(main: Path, cache: Cache) -> None:
    """A restore that stops can leave a whole record, but names no entry."""
    Job(main, cache, run=1).passes()
    cache.broken = True
    job = Job(main, cache, run=2)
    assert job.start() and "no earlier run" in job.output
    assert not (job.root / EVIDENCE).exists()


# ---------------------------------------------------------------------------
# Runs that overlap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["reused", "repeated"])
def test_reused_job_does_not_renew_the_pass(
    main: Path, cache: Cache, first: str
) -> None:
    """A repeated simulation beside it decides, whichever job starts first."""
    Job(main, cache, run=1).passes()
    reused = Job(main, cache, run=2)
    repeated = Job(main, cache, run=3, marked=True, force=True)
    if first == "reused":
        assert not reused.start() and repeated.start()
    else:
        assert repeated.start()
        # The other result is not known yet, so this job simulates as well.
        assert reused.start() and "has not ended" in reused.output
        reused.finish()
    repeated.finish("failure")
    after = Job(main, cache, run=4)
    assert after.start() and "did not pass" in after.output


@pytest.mark.parametrize("first", ["counted", "marked"])
@pytest.mark.parametrize("ends", ["failure", "lost", "running"])
def test_later_attempt_decides(main: Path, cache: Cache, first: str, ends: str) -> None:
    """A pass does not count if another attempt began later and did not pass."""
    counted = Job(main, cache, run=1)
    marked = Job(main, cache, run=2, marked=True)
    early, late = (counted, marked) if first == "counted" else (marked, counted)
    assert early.start() and late.start()
    early.finish()
    if ends == "failure":
        late.finish("failure")
    elif ends == "lost":
        late.end("CANCELLED")
    after = Job(main, cache, run=3)
    assert after.start()
    assert ("has not ended" if ends == "running" else "did not pass") in after.output


@pytest.mark.parametrize("order", ["fails last", "fails first", "fails in between"])
def test_failure_beside_a_pass_decides(main: Path, cache: Cache, order: str) -> None:
    """The later attempt passes, but the earlier one fails."""
    early = Job(main, cache, run=1)
    late = Job(main, cache, run=2, marked=True)
    assert early.start() and late.start()
    if order == "fails first":
        early.finish("failure")
    late.record()
    if order == "fails in between":
        early.finish("failure")
    late.end("SUCCESS")
    if order == "fails last":
        early.finish("failure")
    after = Job(main, cache, run=3)
    assert after.start() and "did not pass" in after.output


def test_later_of_two_passes_is_reused(main: Path, cache: Cache) -> None:
    """Both attempts passed, so the next counted run does not simulate."""
    early = Job(main, cache, run=1)
    late = Job(main, cache, run=2, marked=True)
    assert early.start() and late.start()
    early.finish()
    late.finish()
    assert not Job(main, cache, run=3).start()


SELECTION: dict[str, Any] = {"context": {"block": 1}, "attempt": 99}


def listed(*attempts: ci_main_runs.Attempt, **changes: Any) -> dict[int, Any]:
    """Return a list of runs with one attempt each, and with the asking job."""
    own = ci_main_runs.Attempt(99, "IN_PROGRESS", None, "2026-12-21T12:00:00Z", None)
    return {
        number: ci_main_runs.Run(
            **{
                "id": number,
                "number": number,
                "push": True,
                "commit": "",
                "marked": False,
                "attempts": (attempt,),
                **changes,
            }
        )
        for number, attempt in enumerate((*attempts, own), start=1)
    }


def ended(name: int, start: int, end: int, conclusion: str) -> ci_main_runs.Attempt:
    """Return an attempt that ran between two times."""
    return ci_main_runs.Attempt(
        name,
        "COMPLETED",
        conclusion,
        f"2026-12-21T10:{start:02d}:00Z",
        f"2026-12-21T10:{end:02d}:00Z",
    )


def test_every_order_of_three_attempts() -> None:
    """A pass counts only if nothing runs and nothing failed after its start.

    The jobs start and end in every order, and the question comes after each
    step. The cache can hold the record of any of them that passed.
    """
    asked = 0
    for order in sorted(set(itertools.permutations([1, 1, 2, 2, 3, 3]))):
        times = {n: [t for t, m in enumerate(order) if m == n] for n in (1, 2, 3)}
        for results in itertools.product(("SUCCESS", "FAILURE"), repeat=3):
            for now in range(1, 7):
                attempts = []
                for number, result in enumerate(results, start=1):
                    start, end = times[number]
                    if end < now:
                        attempts.append(ended(number, start, end, result))
                    elif start < now:
                        attempts.append(
                            ci_main_runs.Attempt(
                                number,
                                "IN_PROGRESS",
                                None,
                                f"2026-12-21T10:{start:02d}:00Z",
                                None,
                            )
                        )
                running = [a for a in attempts if a.completed is None]
                for record in (a for a in attempts if a.passed):
                    failed = [
                        a
                        for a in attempts
                        if a.conclusion == "FAILURE"
                        and times[a.id][1] > times[record.id][0]
                    ]
                    reason = reuse.superseded(
                        {"attempt": record.id}, SELECTION, listed(*attempts)
                    )
                    assert bool(reason) == bool(running or failed), (order, results)
                    asked += 1
                    # In particular, the attempt that ended last has passed.
                    if not reason:
                        last = max(attempts, key=lambda a: times[a.id][1])
                        assert last.passed
    assert asked > 1000


PASS = ended(1, 10, 20, "SUCCESS")


@pytest.mark.parametrize(
    "runs,reason",
    [
        (listed(PASS), ""),
        # A rerun of other jobs lists the job again with its old times.
        (listed(PASS, ended(2, 10, 20, "SUCCESS")), ""),
        (listed(PASS, ended(2, 1, 9, "FAILURE")), ""),
        # The times have no fractions of a second.
        (listed(PASS, ended(2, 1, 10, "FAILURE")), "later attempt"),
        (listed(PASS, ended(2, 12, 15, "CANCELLED")), "later attempt"),
        (listed(PASS, ended(2, 12, 15, "SKIPPED")), "later attempt"),
        (listed(ended(1, 10, 20, "FAILURE")), "as passed"),
        (listed(ended(2, 10, 20, "SUCCESS")), "as passed"),
        (listed(), "as passed"),
        # A pull request or a manual run does not test main.
        (listed(PASS, push=False), "as running"),
        ({k: v for k, v in listed(PASS).items() if k != 2}, "as running"),
        ({k: v for k, v in listed(PASS, PASS).items() if k != 2}, "every run"),
        ({k: v for k, v in listed(PASS, PASS).items() if k != 1}, "every run"),
        ({}, "every run"),
    ],
)
def test_pass_that_github_does_not_confirm(
    runs: dict[int, ci_main_runs.Run], reason: str
) -> None:
    """The list must be complete and must show both jobs as they are."""
    found = reuse.superseded({"attempt": 1}, SELECTION, runs)
    assert reason in found and bool(found) is bool(reason)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("outage", "does not list the CI runs"),
        ("deleted", "every run since the block began"),
        ("long", "every run since the block began"),
        ("number", "this job as running"),
    ],
)
def test_job_simulates_without_a_complete_list(
    main: Path, cache: Cache, fault: str, reason: str
) -> None:
    """GitHub can fail to answer, and it lists only the newest runs."""
    Job(main, cache, run=1).passes()
    job = Job(main, cache, run=ci_main_runs.LISTED + 1 if fault == "long" else 3)
    if fault == "outage":
        cache.github.outage = True
    elif fault == "deleted":
        del cache.github.runs[2]
    elif fault == "number":
        # A job of another name, or an answer from before the job started.
        cache.github.attempt = lambda number, status="": 0  # type: ignore[method-assign]
    assert job.start() and reason in job.output and not job.failed


def test_only_a_job_that_would_be_reused_asks_github(main: Path, cache: Cache) -> None:
    """A repository can make 1,000 of these requests in an hour."""
    call = cache.github.directory / "gh.call"
    Job(main, cache, run=1).passes()
    job = Job(main, cache, run=2, force=True)
    assert job.start()
    job.finish()
    assert not call.exists()
    assert not Job(main, cache, run=3).start()
    asked = call.read_text().splitlines()
    assert f"job={JOB}" in asked and f"url={ci_main_runs.WORKFLOW}" in asked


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
        change_record(schema=3),
        change_record(test="test-verilator/bram/Other"),
        change_record(key="0" * 64),
        change_record(entry="other"),
        change_record(attempt=None),
        change_record(attempt=0),
        change_record(attempt="9001"),
        change_record(attempt=True),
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
    job = Job(main, cache, run=2)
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
    job = Job(main, cache, run=2)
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
    job.action("sim-record", status="success")
    assert "::warning::" in job.output and "exactly one" in job.output
    assert not job.failed and not cache.names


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


def replace(path: Path) -> None:
    """Put an empty directory in the place of a file."""
    path.unlink()
    path.mkdir()


def write(root: Path, path: str, stage: bool = False) -> None:
    """Add a file, and add it to the index."""
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("added\n")
    if stage:
        git(root, "add", "-f", path)


def link(root: Path) -> None:
    """Put a link to the same contents in the place of a file."""
    (root / "hw/rtl/cpu.sv").rename(root / "cpu.o")
    (root / "hw/rtl/cpu.sv").symlink_to("../../cpu.o")


def hide(root: Path) -> None:
    """Add a file that the settings of the machine leave out of Git's lists."""
    write(root, "hw/rtl/new.sv")
    (root / ".git/info/exclude").write_text("*.sv\n")


def write_outputs(root: Path) -> None:
    """Write files that a job leaves in its checkout."""
    for path in (
        "architecture.jsonl",
        "rvv-v128-0.zip",
        "rvv-results/logs/shard.log",
        ".ci-cocotb-w0/sim_build/top.txt",
        "sw/apps/hello/main.o",
        "sw/apps/hello/main.d",
        "sw/apps/hello/hello.elf",
        "tests/__pycache__/helper.pyc",
    ):
        write(root, path)


# What a simulation can do to its checkout, and what the record then says.
CHANGES: dict[str, tuple[Callable[[Path], object], str]] = {
    "contents": (
        lambda root: keep_times(root / "hw/rtl/cpu.sv", "module cpx; endmodule\n"),
        "first hw/rtl/cpu.sv",
    ),
    "script": (
        lambda root: keep_times(root / "tests/helper.py", "VALUE = 2\n"),
        "first tests/helper.py",
    ),
    "mode": (lambda root: (root / "tests/helper.py").chmod(0o755), "tests/helper.py"),
    "runner's mode": (
        lambda root: (root / reuse.RUNNER).chmod(0o755),
        f"first {reuse.RUNNER}",
    ),
    "deleted": (lambda root: (root / "hw/rtl/cpu.sv").unlink(), "first hw/rtl/cpu.sv"),
    "deleted script": (lambda root: (root / "tests/helper.py").unlink(), "helper.py"),
    # An empty directory stands only for a submodule that nobody fetched.
    "directory": (lambda root: replace(root / "hw/rtl/cpu.sv"), "first hw/rtl/cpu.sv"),
    "link": (link, "first hw/rtl/cpu.sv"),
    # Files that the job did not have when it started.
    "restored": (lambda root: (root / "README.md").write_text("x"), "first README.md"),
    "checked out": (
        lambda root: git(root, "checkout", "--", "docs"),
        "first docs/guide.txt",
    ),
    "added": (lambda root: write(root, "hw/rtl/new.sv"), "first hw/rtl/new.sv"),
    "staged": (lambda root: write(root, "hw/rtl/new.sv", True), "first hw/rtl/new.sv"),
    "staged output": (
        lambda root: write(root, "architecture.jsonl", True),
        "first architecture.jsonl",
    ),
    "hidden": (hide, "first hw/rtl/new.sv"),
    "removed from the index": (
        lambda root: git(root, "rm", "-q", "--cached", "hw/rtl/cpu.sv"),
        "first hw/rtl/cpu.sv",
    ),
    "commit": (lambda root: commit(root), "another commit"),
    "submodule's directory": (lambda root: (root / SUBMODULE).mkdir(exist_ok=True), ""),
    "file in it": (lambda root: write(root, f"{SUBMODULE}/x"), f"first {SUBMODULE}"),
    "outputs": (write_outputs, ""),
}


@pytest.mark.parametrize("change", CHANGES)
def test_changed_checkout_records_no_pass(
    main: Path, cache: Cache, change: str
) -> None:
    """The contents, the types and the modes are compared, not the times."""
    job = Job(main, cache, run=1)
    assert job.start()
    edit_checkout, reason = CHANGES[change]
    edit_checkout(job.root)
    job.finish()
    assert ("::warning::" in job.output) is bool(reason) and reason in job.output
    assert bool(cache.names) is not bool(reason)
    assert not job.failed


def test_checkout_is_compared_before_the_simulation_too(
    main: Path, cache: Cache
) -> None:
    """A step before the simulation could change a file and restore it later."""
    job = Job(main, cache, run=1)
    path = job.root / "tests/helper.py"
    assert job.start(fetch=lambda root: keep_times(path, "VALUE = 2\n"))
    assert "cannot record a pass" in job.output and "tests/helper.py" in job.output
    path.write_text("VALUE = 1\n")
    job.finish()
    assert "was not checked before it simulated" in job.output
    assert not job.failed and not cache.names


def test_forced_rerun_checks_its_checkout_too(main: Path, cache: Cache) -> None:
    """A pass that is known does not stand for a changed checkout."""
    Job(main, cache, run=1).passes()
    saved = list(cache.names)
    job = Job(main, cache, run=2, force=True)
    assert job.start()
    keep_times(job.root / "tests/helper.py", "VALUE = 2\n")
    job.finish()
    assert "first tests/helper.py" in job.output and cache.names == saved


def test_changed_environment_records_no_pass(main: Path, cache: Cache) -> None:
    """A step can give the later steps of its job another environment."""
    job = Job(main, cache, run=1)
    assert job.start()
    job.environment |= {"FROST_SIM_MODELS": "1", "FROST_SIM_SCOPE": "1:sha256"}
    job.environment["COCOTB_TEST_FILTER"] = "one"
    job.finish()
    assert "environment differs" in job.output and not cache.names


def library(path: Path) -> Path:
    """Create a repository with a source file and a submodule of its own."""
    for root in (path / "env", path):
        root.mkdir(parents=True, exist_ok=True)
        git(root, "init", "-q")
        (root / "file.c").write_text("int a;\n")
        git(root, "-c", "advice.addEmbeddedRepo=false", "add", "-A")
        commit(root)
    return path


def empty(path: Path) -> None:
    """Leave what Git leaves for a submodule that nobody fetched."""
    shutil.rmtree(path)
    path.mkdir()


# What a job can do to a submodule that it fetched, and whether its pass counts.
SUBMODULE_CHANGES: dict[str, tuple[Callable[[Path], object], bool]] = {
    "none": (lambda path: None, True),
    "built": (lambda path: write(path, "build/file.o"), True),
    "built inside": (lambda path: write(path, "env/file.a"), True),
    "contents": (lambda path: keep_times(path / "file.c", "int b;\n"), False),
    "contents inside": (
        lambda path: keep_times(path / "env/file.c", "int b;\n"),
        False,
    ),
    "commit": (lambda path: commit(path), False),
    "deleted file": (lambda path: (path / "file.c").unlink(), False),
    "file to directory": (lambda path: replace(path / "file.c"), False),
    "added": (lambda path: write(path, "new.c"), False),
    "staged": (lambda path: write(path, "new.c", True), False),
    "staged object": (lambda path: write(path, "new.o", True), False),
    "staged inside": (lambda path: write(path / "env", "new.c", True), False),
    "emptied": (empty, False),
    "emptied inside": (lambda path: empty(path / "env"), False),
    "removed": (lambda path: shutil.rmtree(path), False),
    "without its repository": (lambda path: shutil.rmtree(path / ".git"), False),
}


@pytest.mark.parametrize("change", SUBMODULE_CHANGES)
def test_changed_submodule_records_no_pass(
    main: Path, cache: Cache, tmp_path: Path, change: str
) -> None:
    """A submodule that was fetched must still be there, whole and unchanged."""
    source = library(tmp_path / "library")
    entry = f"160000,{git(source, 'rev-parse', 'HEAD')},{SUBMODULE}"
    git(main, "update-index", "--cacheinfo", entry)
    git(main, "commit", "-q", "-m", "submodule")

    def fetch(root: Path) -> None:
        shutil.rmtree(root / SUBMODULE, ignore_errors=True)
        shutil.copytree(source, root / SUBMODULE)

    job = Job(pick(main), cache, run=1)
    assert job.start(fetch=fetch)
    assert "::warning::" not in job.output, job.output
    edit_submodule, recorded = SUBMODULE_CHANGES[change]
    edit_submodule(job.root / SUBMODULE)
    job.finish()
    assert bool(cache.names) is recorded
    assert recorded or f"first {SUBMODULE}" in job.output


def test_submodules_of_a_checkout(tmp_path: Path) -> None:
    """The selection names each submodule that was there, also inside another."""
    outer = library(tmp_path / "outer")
    checkout = reuse.Checkout(outer)
    assert checkout.submodules() == ["env"] and not checkout.altered(checkout.entries)
    assert checkout.entries["env"].startswith("160000 ")
    deep = tmp_path / "deep"
    git(tmp_path, "init", "-q", str(deep))
    shutil.copytree(outer, deep / "module")
    git(deep, "-c", "advice.addEmbeddedRepo=false", "add", "-A")
    commit(deep)
    names = reuse.Checkout(deep).submodules()
    assert names == ["module", "module/env"]
    empty(deep / "module/env")
    for fetched, altered in (((), []), (names, ["module"])):
        checkout = reuse.Checkout(deep, fetched)
        assert checkout.altered(checkout.entries) == altered


def test_model_cache_slot_preserves_the_pass(main: Path, cache: Cache) -> None:
    """A restored or published slot can appear after the pre-run check."""
    edit(main, ".gitignore", (ROOT / ".gitignore").read_text())
    job = Job(pick(main), cache, run=1)
    assert job.start(), job.output
    slot = job.root / "sim-model-cache/verilator-sim-model-cache-v2-sim-key"
    slot.mkdir(parents=True)
    (slot / "Vtop").write_bytes(b"model")
    job.finish()
    assert job.entry() in cache.names, job.output


def test_listed_outputs_are_the_ones_of_the_workflow() -> None:
    """Each upload of a job is named by a .gitignore or by OUTPUTS, not by both."""
    uploads = {"rvv-v128-0.zip", "rvv-results/results.jsonl", ".ci-cocotb-w0-1/x"}
    for job in reuse.JOBS:
        for step in CI_JOBS[job]["steps"]:
            if step.get("uses", "").startswith("actions/upload-artifact@"):
                for path in step["with"]["path"].split("\n"):
                    path = re.sub(r"\$\{\{.*?\}\}", "x", path)
                    uploads |= {f"{path}x" if path.endswith("/") else path} - {""}
    assert len(uploads) > 7
    result = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "--stdin"],
        input="\n".join(uploads),
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.splitlines())
    used = set()
    for path in uploads:
        listed = {o for o in reuse.OUTPUTS if fnmatch.fnmatchcase(path, o)}
        assert (path in ignored) is not bool(listed), path
        used |= listed
    assert used == set(reuse.OUTPUTS)


def test_planner_and_job_must_agree(main: Path, cache: Cache) -> None:
    """A job on another commit, or with other files, cannot use the plan."""
    for run, change in enumerate(("commit", "file"), start=1):
        job = Job(main, cache, run=run)
        if change == "commit":
            commit(job.root)
        else:
            job.plan["jobs"]["test-verilator"]["roots"].append("asic/orfs.py")
        assert not job.start()
        assert job.failed and "ReuseKeyError" in job.output


def test_job_with_another_matrix_row_reuses_nothing(main: Path, cache: Cache) -> None:
    """The planner and GitHub each expand the matrix, and could differ."""
    Job(main, cache, run=1).passes()
    saved = list(cache.names)
    job = Job(main, cache, run=2)
    assert job.start(matrix={**job.row, "workers": 5})
    assert "::warning::" in job.output and job.found["key"] == job.found["seed"] == ""
    # Its files are not known either, so it keeps them all.
    assert (job.root / "README.md").exists()
    job.finish()
    assert cache.names == saved
    # GitHub writes numbers its own way.
    same = {**job.row, "workers": 4.0}
    assert not Job(main, cache, run=3).start(matrix=same)


def test_inprocess_action_requires_a_successful_bash_run(
    main: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed Bash step cannot authorize its in-process shortcut."""
    job = Job(main, cache, 2)
    monkeypatch.setattr(sys.modules[__name__], "_VERIFIED_BASH_STEPS", set())
    command = 'python3 tests/ci_sim_reuse.py record --status "$STATUS"'
    step = {"shell": "bash", "run": command, "env": {"STATUS": "two words"}}
    for arg in ("$STATUS", "'$STATUS'", '"$STATUS"x', r"\$STATUS", "a*"):
        assert (
            job._parse_inprocess_sim_reuse(
                f"python3 tests/ci_sim_reuse.py record --status {arg}",
                {"STATUS": "two words"},
            )
            is None
        )
    assert job._parse_inprocess_sim_reuse(command, {"PYTHONPATH": "/other"}) is None
    assert job._parse_inprocess_sim_reuse(command, {}) == ["record", "--status", ""]

    exits = iter((2, 0))

    def bash(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[-1] == command
        return subprocess.CompletedProcess(argv, next(exits), "out\n", "err\n")

    def inprocess(argv: list[str]) -> int:
        assert argv == ["record", "--status", "two words"]
        print("err", file=sys.stderr)
        print("out")
        return 0

    monkeypatch.setattr(subprocess, "run", bash)
    monkeypatch.setattr(reuse, "main", inprocess)
    assert job.shell(step) == 2
    assert command not in _VERIFIED_BASH_STEPS
    assert job.shell(step) == 0
    assert command in _VERIFIED_BASH_STEPS
    assert job.shell(step) == 0
    assert job.output == "out\nerr\n" * 3


def test_actions_without_a_key(main: Path, cache: Cache) -> None:
    """Without reuse a job sees the same files, except the calibration row."""
    job = Job(main, cache, run=1, reuse_on=False)
    assert job.start() and job.found["key"] == job.found["seed"] == ""
    assert not (job.root / "README.md").exists()
    fresh = Job(main, cache, run=2)
    assert fresh.start("bram/Fresh") and fresh.found["key"] == ""
    assert (fresh.root / "README.md").exists()
    manual = Job(main, cache, run=3)
    manual.plan = {"planned": False, "enabled": False}
    assert manual.start() and (manual.root / "README.md").exists()
    for each in (job, fresh, manual):
        each.finish()
        assert not each.failed and "::warning::" not in each.output
    assert not cache.names
    unknown = Job(main, cache, run=4)
    assert not unknown.start("bram/Unknown") and unknown.failed


def test_hosted_builder_needs_models(
    main: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing batch on CI must stop the build before pruning the checkout."""
    job = Job(main, cache, run=1)
    monkeypatch.setattr(reuse, "ROOT", job.root)
    monkeypatch.setenv("GITHUB_JOB", reuse.BUILDER)
    monkeypatch.delenv("MODELS", raising=False)
    with pytest.raises(reuse.ReuseKeyError, match="no model batch"):
        reuse.main(["prune", "--plan", json.dumps(job.plan)])
    assert (job.root / "verif/cocotb_tests/test_cpu.py").is_file()


@pytest.mark.parametrize("kind", ["config", "native", "vlen", "standalone"])
def test_builder_only_sees_its_inputs(main: Path, cache: Cache, kind: str) -> None:
    """Prune before cache lookup, keeping the suite for its own builds."""
    for path in reuse.RVV_SUITE_FILES:
        edit(main, path, "VALUE = 1\n")
    job = Job(main, cache, run=1)
    checkout = reuse.Checkout(main)
    builder = set(checkout.files(job.plan["jobs"][reuse.BUILDER]))
    assert {"hw/rtl/cpu.sv", "tests/ci_sim_models.py"} <= builder < seen(main)
    assert builder.isdisjoint(reuse.RVV_SUITE_FILES)
    command = [sys.executable, "tests/ci_sim_reuse.py", "prune", "--plan"]
    command.append(json.dumps(job.plan))
    env = dict(job.environment)
    if kind == "standalone":
        env.pop("GITHUB_JOB", None)
        env.pop("MODELS", None)
    else:
        env["GITHUB_JOB"] = reuse.BUILDER
        env["MODELS"] = json.dumps(
            [{"key": "cpu", kind: 128 if kind == "vlen" else {}}]
        )
    subprocess.run(command, cwd=job.root, env=env, check=True)
    kept = {p for p in checkout.entries if (job.root / p).is_file()}
    if kind in {"vlen", "standalone"}:
        builder.update(reuse.RVV_SUITE_FILES)
    assert kept == builder - {SUBMODULE}


@pytest.mark.parametrize(
    "path", ["tests/test_riscv_vector_tests.py", "tests/rvv_sum_operands.py"]
)
def test_only_generated_vector_readers_need_the_suite(
    repository: Path, path: str
) -> None:
    """The shared builder's table does not make other models load the suite."""
    edit(repository, path, "VALUE = 1\n")
    ordinary = key(repository)
    assert path not in seen(repository)
    edit(repository, path, "VALUE = 2\n")
    assert key(repository) == ordinary
    edit(repository, "tests/helper.py", f"import {Path(path).stem}\n")
    assert path in seen(repository)
    reader = key(repository)
    edit(repository, path, "VALUE = 3\n")
    assert key(repository) != reader


def test_vector_suite_changes_invalidate_generated_jobs(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """Each suite script affects both the row and its campaign seed."""
    keys, jobs = push
    job = next(job for job in jobs if job.job == "test-rvv")
    entry = keys.plan(job)
    files = keys.selected(job)[1]["files"]
    for path in reuse.RVV_SUITE_FILES:
        changed = {**files, path: "100644 " + reuse.blob(b"changed")}
        assert reuse.files_key(entry["values"], changed) != entry["key"]
        common = keys.values(job, keys.selected(job)[0])
        assert reuse.files_key(common, changed) != entry["campaign"]


def test_another_builder_reference_still_counts(repository: Path) -> None:
    """Only the explicit declaration of generated-vector files is special."""
    path = "tests/test_riscv_vector_tests.py"
    edit(repository, path, "VALUE = 1\n")
    builder = "tests/ci_sim_models.py"
    text = (repository / builder).read_text()
    edit(repository, builder, text + f"\nANOTHER = {path!r}\n")
    assert path in seen(repository)
    reader = key(repository)
    edit(repository, path, "VALUE = 2\n")
    assert key(repository) != reader


@pytest.mark.parametrize(
    "models",
    [
        [],
        [{"key": "unknown"}],
        [{"key": "both", "vlen": 128, "config": {}}],
        [{"key": "cpu", "config": {}}, {"key": "rvv", "vlen": 128}],
    ],
)
def test_bad_builder_batches_are_refused(models: list[dict[str, Any]]) -> None:
    """Unplanned combinations must not expose files outside a consumer's key."""
    with pytest.raises(reuse.ReuseKeyError):
        reuse.builder_view({"roots": []}, models)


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
    command += ["--reuse", "true", "--tools-id", CONTEXT["tools"]]
    command += ["--main-lifetime", CONTEXT["lifetime"]]
    command += ["--main-block", str(CONTEXT["block"])]
    result = subprocess.run(
        command,
        cwd=ROOT,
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


@pytest.mark.parametrize("compiler", ["clang++", "g++"])
def test_planned_jobs_name_the_compiler(
    monkeypatch: pytest.MonkeyPatch, compiler: str
) -> None:
    """A GCC rollback reaches the model configurations that job keys hold."""
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    monkeypatch.setenv("FROST_SIM_CXX", compiler)
    jobs = ci_sim_plan.reuse_jobs(CI_JOBS, ci_sim_plan.push_vectors())
    builds = [config for job in jobs for config in job.settings]
    assert builds
    assert all(
        (config["native"]["cxx"] if "native" in config else config["FROST_SIM_CXX"])
        == compiler
        for config in builds
    )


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
        planned = plan["jobs"][job]["rows"]
        rows = [
            (row_label(job, index, row), row)
            for index, row in enumerate(matrix_rows(job))
        ]
        rows = [(label, row) for label, row in rows if planned[label]]
        keys |= {planned[label]["key"] for label, _ in rows}
        # The rows of a job differ in their benches and applications.
        for label, matrix in rows[:: max(len(rows) // 6, 1)]:
            row = reuse.planned_row(plan, job, label, json.dumps(matrix))
            assert reuse.files_key(row["values"], checkout.files(row)) == row["key"]
    assert len(keys) == sum(len(plan["jobs"][j]["rows"]) for j in reuse.JOBS) - 1


def test_keys_are_the_same_in_another_process(
    plan: dict[str, Any],
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
) -> None:
    """The order of a set, or an address in a text, would change every key."""
    keys, jobs = push
    for job in jobs[::7]:
        assert keys.key(job) == plan["jobs"][job.job]["rows"][job.label]["key"]


@pytest.mark.parametrize("job", reuse.JOBS)
def test_job_checks_its_whole_matrix_row(plan: dict[str, Any], job: str) -> None:
    """A field that the label does not show could still change the simulation."""
    checked = 0
    for index, row in enumerate(matrix_rows(job)):
        label = row_label(job, index, row)
        if not plan["jobs"][job]["rows"][label]:
            continue
        assert reuse.planned_row(plan, job, label, json.dumps(row))
        changes = [{**row, name: "other"} for name in row]
        changes.append({**row, "added": 1})
        changes += [{k: v for k, v in row.items() if k != name} for name in row]
        for changed in changes:
            assert not reuse.planned_row(plan, job, label, json.dumps(changed))
        checked += 1
    assert checked == sum(map(bool, plan["jobs"][job]["rows"].values()))


ROSTER = """
import json, sys
import pytest
from _pytest.mark import KeywordMatcher, MarkMatcher
from _pytest.mark.expression import Expression

class Rows:
    def pytest_collection_modifyitems(self, items):
        rows = json.loads(sys.argv[1])
        matchers = [
            (item, MarkMatcher.from_markers(item.iter_markers()),
             KeywordMatcher.from_item(item))
            for item in items
        ]
        found = []
        for mark, text in rows:
            marker = Expression.compile(mark)
            keyword = Expression.compile(text)
            found.append([
                item.nodeid for item, marks, words in matchers
                if marker.evaluate(marks) and keyword.evaluate(words)
            ])
        marks = {i.nodeid: sorted(m.name for m in i.iter_markers()) for i in items}
        print("ROWS=" + json.dumps([found, marks]))

options = ["--collect-only", "-q", "-p", "no:cacheprovider"]
sys.exit(pytest.main(["tests/test_run_cocotb.py", *options], plugins=[Rows()]))
"""


def test_keyed_tests_are_the_ones_that_pytest_collects() -> None:
    """The keys hold the tests of a row as pytest's own rules select them."""
    # The other rows select programs for block RAM like those for DDR.
    rows = [
        row
        for row in matrix_rows("test-verilator")
        if row["mem_config"] == "ddr" or "cocotb_unit" in row["shard"]["pytest_mark"]
    ]
    rows.append(
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit A keyword marker",
                "pytest_mark": "cocotb_unit_a",
                "pytest_filter": "cocotb_unit_a and test_unit and parametrize",
            },
        }
    )
    selectors = [
        (
            row["shard"]["pytest_mark"],
            ci_sim_plan.shard_filter(row["shard"], row["mem_config"]),
        )
        for row in rows
    ]
    result = subprocess.run(
        [sys.executable, "-c", ROSTER, json.dumps(selectors)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    (line,) = (n for n in result.stdout.splitlines() if n.startswith("ROWS="))
    collected, marks = json.loads(line.removeprefix("ROWS="))
    skipped = 0
    for row, nodes in zip(rows, collected, strict=True):
        cases = ci_sim_plan.collected_cases(row)
        assert [case.node for case in cases] == nodes, row["shard"]["name"]
        for case in cases:
            own = [name for name, _, _ in case.marks]
            assert marks[case.node] == sorted(["cocotb", "parametrize", "slow", *own])
        skipped += any(case.skipped for case in cases)
    assert skipped > 1


def planned_job(
    jobs: list[reuse.SimulationJob], label: str
) -> tuple[reuse.SimulationJob, dict[str, Any]]:
    """Return a Cocotb row's job and its matrix row."""
    (job,) = (j for j in jobs if j.name == f"test-verilator/{label}")
    assert job.matrix is not None
    return job, dict(job.matrix)


def collect_again(job: reuse.SimulationJob, row: dict[str, Any]) -> Any:
    """Plan a row's tests again after a change of the runner's lists."""
    cases = ci_sim_plan.collected_cases(row)
    return dataclasses.replace(
        job,
        collected=tuple(map(dataclasses.astuple, cases)),
        skipped={c.name: TEST_REGISTRY[c.name] for c in cases if c.skipped},
    )


INTERRUPTS = "ddr/Real Programs (Interrupts)"


@pytest.mark.parametrize("change", ["skip", "condition", "id", "order"])
def test_key_holds_the_marks_and_ids_of_the_collected_tests(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """A mark can skip a test although the runner's code is the same."""
    keys, jobs = push
    job, row = planned_job(jobs, INTERRUPTS)
    assert collect_again(job, row) == job and len(job.collected) > 1
    chosen = [case[0] for case in job.collected]
    params = []
    for param in ci_sim_plan.REAL_PROGRAM_TEST_PARAMS:
        if param.values[0] == chosen[0]:
            marks, name = list(param.marks), param.id
            if change == "skip":
                marks.append(pytest.mark.skip(reason="test"))
            elif change == "condition":
                marks.append(pytest.mark.skipif(False, reason="test"))
            elif change == "id":
                name = f"{name}_renamed"
            param = pytest.param(*param.values, marks=marks, id=name)
        params.append(param)
    if change == "order":
        params.reverse()
    monkeypatch.setattr(ci_sim_plan, "REAL_PROGRAM_TEST_PARAMS", params)
    assert keys.key(collect_again(job, row)) != keys.key(job)


def test_key_holds_the_tests_that_skip_themselves(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six DDR rows collect programs that only run in block RAM."""
    keys, jobs = push
    rows = [job for job in jobs if job.skipped]
    assert len(rows) == 6 and all(j.label.startswith("ddr/") for j in rows)
    for job in rows:
        assert not job.skipped.keys() & job.tests.keys()
        names = [case[0] for case in job.collected]
        assert sorted(names) == sorted({*job.tests, *job.skipped})
        # The entry of such a test has a part in the row's schedule.
        name, config = next(iter(job.skipped.items()))
        longer = dataclasses.replace(config, app_name=f"{config.app_name}x")
        changed = dataclasses.replace(job, skipped={**job.skipped, name: longer})
        assert keys.key(changed) != keys.key(job)
    job, row = planned_job(jobs, INTERRUPTS)
    fewer = ci_sim_plan.DDR_TIER_EXCLUDE - set(job.skipped)
    monkeypatch.setattr(ci_sim_plan, "DDR_TIER_EXCLUDE", fewer)
    after = collect_again(job, row)
    assert not after.skipped and keys.key(after) != keys.key(job)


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
    builder = keys.checkout.files(keys.view(reuse.BUILDER))
    assert reuse.HOST_ALLOWLISTS <= entries.keys()
    assert reuse.HOST_ALLOWLISTS.isdisjoint(builder)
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
    shared.add("tests/rvv_simulator.py")
    rvv = reuse.builder_view(keys.view(reuse.BUILDER), [{"key": "rvv", "vlen": 128}])
    vector_builder = keys.checkout.files(rvv)
    suite = set(reuse.RVV_SUITE_FILES)
    assert suite.isdisjoint(builder)
    assert suite <= vector_builder.keys()
    assert len(shared) > 100 and shared <= entries.keys()
    for job in jobs:
        tests, view = keys.selected(job)
        files = view["files"]
        assert shared <= files.keys(), job.name
        assert reuse.HOST_ALLOWLISTS.isdisjoint(files), job.name
        if job.job == "test-rvv":
            assert set(CACHE_RVV_BUILD_FILES) <= files.keys(), job.name
            assert vector_builder.keys() <= files.keys(), job.name
        else:
            assert suite.isdisjoint(files), job.name
            assert builder.keys() <= files.keys(), job.name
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
        "tests/ci_parallel.py": {"FROST_SIM_MODELS", "FROST_SIM_SCOPE"},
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


@pytest.mark.parametrize(
    "suite,library,readers",
    [
        (
            "vector.test_vec_integer_exec",
            "vector.integer_reference",
            (
                "vector.integer_stream",
                "vector.test_vec_engine_split",
                "vector.test_vec_fixed_lane",
            ),
        ),
        (
            "vector.test_vec_vmu",
            "vector.memory_ports",
            ("vector.test_vec_head_mmu",),
        ),
        (
            "test_dmmu",
            "mmu.dmmu_driver",
            ("mmu.test_pa56", "tomasulo.tomasulo_wrapper.test_store_buffer"),
        ),
    ],
)
def test_bench_helpers_do_not_load_another_suite(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    tmp_path: Path,
    suite: str,
    library: str,
    readers: tuple[str, ...],
) -> None:
    """A helper edit affects every reader. A test edit affects its own rows."""
    keys, jobs = push

    def path(name: str) -> str:
        return reuse.bench_file(f".{name}")

    owner = path(suite)
    helper = path(library)
    imports = {path(name) for name in readers}
    shared = set()
    owners = 0
    for job in jobs:
        view = keys.selected(job)[1]
        files = view["files"]
        direct = {reuse.bench_file(name) for name in view["benches"]}
        used = imports.intersection(files)
        assert (owner in files) == (owner in direct), job.name
        assert (helper in files) == bool(owner in direct or used), job.name
        if owner in direct:
            owners += 1
        elif used:
            shared.update(used)
        else:
            continue
        entry = keys.plan(job)
        for source in {helper, owner}.intersection(files):
            changed = {**files, source: "100644 " + reuse.blob(b"changed")}
            assert reuse.files_key(entry["values"], changed) != entry["key"]
    assert owners and shared == imports

    keep(keys.checkout.closure(imports), tmp_path)
    assert not (tmp_path / owner).exists()
    command = "\n".join(f"import cocotb_tests.{name}" for name in readers)
    result = run_in(tmp_path, sys.executable, "-c", command)
    assert result.returncode == 0, result.stderr


def test_builder_code_loads_in_the_reduced_checkout(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], tmp_path: Path
) -> None:
    """The builder keeps its scripts, the Makefile and every listed source."""
    keys, _ = push
    builder_files = keys.checkout.files(keys.view(reuse.BUILDER))
    builder_fpga = {p for p in builder_files if p.startswith("fpga/")}
    assert builder_fpga
    assert all(p.startswith("fpga/common/") for p in builder_fpga)
    keep(builder_files, tmp_path)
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


def test_fpga_subtree_scoping_and_cross_tree_dependencies(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], tmp_path: Path
) -> None:
    """Real CI views keep only the fpga/ subtrees and helpers their jobs use."""
    keys, jobs = push
    views = {job.name: set(keys.selected(job)[1]["files"]) for job in jobs}
    assert all("fpga/common/bf16.py" in files for files in views.values())
    assert not any("fpga/build/build.py" in files for files in views.values())
    assert not any(
        p.startswith(("fpga/flash/", "fpga/ooc/", "fpga/program_bitstream/"))
        for files in views.values()
        for p in files
    )

    loader_users = {
        name
        for name, files in views.items()
        if "fpga/load_software/load_software.py" in files
    }
    dbg_name = "test-verilator/bram/Real Programs (Cache counters over OpenOCD)"
    arch_users = {name for name in views if name.startswith("test-arch-compliance/")}
    assert loader_users == {dbg_name, *arch_users}
    assert {
        name for name, files in views.items() if "fpga/hw_regression.py" in files
    } == {dbg_name}

    # Every job that loads test_debug_openocd.py keeps fpga/debug/openocd_sim.cfg.
    openocd_jobs = {
        name
        for name, files in views.items()
        if "verif/cocotb_tests/debug/test_debug_openocd.py" in files
    }
    assert len(openocd_jobs) == 3
    for name in openocd_jobs:
        assert "fpga/debug/openocd_sim.cfg" in views[name], name

    # Cross-tree helpers needed by test_hw_debug_check_openocd.py stay in its view.
    dbg_files = views[dbg_name]
    assert {
        "fpga/hw_regression.py",
        "fpga/sweep_coremark_pro.py",
        "fpga/common/hw_defaults.py",
        "fpga/common/hw_target.py",
        "fpga/common/vcu118_metadata.py",
        "fpga/ddr_ecc/ddr_ecc_status.py",
        "fpga/ddr_ecc/ddr_ecc_status.tcl",
        "fpga/debug/cache_counters.py",
        "fpga/debug/cache_counters.tcl",
        "fpga/debug/hw_debug_check.tcl",
        "fpga/debug/openocd_bscan_common.cfg",
        "fpga/debug/openocd_sim.cfg",
        "fpga/debug/openocd_x3.cfg",
        "fpga/load_software/load_software.py",
        "fpga/build/x3_ddr_bd.tcl",
        "fpga/build/vcu118_ddr_bd.tcl",
    } <= dbg_files

    # verif/rva23.py keeps its loader, board HDL and X3 DDR address-map inputs.
    for name in arch_users:
        assert {
            "verif/rva23.py",
            "fpga/load_software/load_software.py",
            "fpga/build/x3_ddr_bd.tcl",
            "boards/xilinx_frost_subsystem.sv",
        } <= views[name], name

    # Loading fpga/hw_regression.py in the pruned debug checkout matches the full tree.
    keep(dbg_files, tmp_path)
    script = (
        "import importlib.util, pathlib\n"
        "repo = pathlib.Path.cwd()\n"
        "spec = importlib.util.spec_from_file_location('hw_regression', repo / 'fpga/hw_regression.py')\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "assert (repo / mod.DEBUG_SCRIPT).is_file()\n"
        "assert (repo / mod.DEBUG_CONFIGS['x3']).is_file()\n"
        "assert (repo / 'fpga/debug/openocd_bscan_common.cfg').is_file()\n"
        "assert (repo / 'fpga/debug/openocd_sim.cfg').is_file()\n"
        "assert (repo / mod.ECC_STAGE_SCRIPT).is_file()\n"
        "assert hasattr(mod, 'debug_openocd_command')\n"
    )
    result = run_in(tmp_path, sys.executable, "-c", script)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr


def test_runner_code_leaves_out_only_test_lists() -> None:
    """Every function, class and setting of the runner enters the keys."""
    source = (ROOT / reuse.RUNNER).read_text()
    kept = ast.parse(reuse.runner_code(source)).body
    statements = ast.parse(source).body
    dropped = [n for n in statements if reuse.registry_statement(n)]
    assert len(kept) + len(dropped) == len(statements)
    assert {type(node) for node in dropped} <= {ast.Assign, ast.AnnAssign, ast.For}
    names = set().union(*map(ci_reuse.ModuleSource.names, dropped))
    assert names == reuse.TEST_LISTS
    # The code that gives each test its id and its marks stays.
    derived = reuse.REGISTRY_NAMES - reuse.TEST_LISTS
    assert len(derived) == 4
    assert derived <= set().union(*map(ci_reuse.ModuleSource.names, kept))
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
    assert record["with"] == {"status": "${{ job.status }}"}
    rows = matrix_rows(name)
    if name == "test-rvv":
        rows = [{**row, "index": index} for index, row in enumerate(rows)]
    simulated = 0
    for step in (checkout, lookup, *steps, record):
        # Only optional model transfers may fail without affecting pass evidence.
        if step.get("uses") in {
            "./.github/actions/sim-model-cache-restore",
            "./.github/actions/sim-model-cache-save",
        }:
            assert name == "test-verilator" and "local_tools_id" in step["with"]
            assert step["continue-on-error"] is True
        else:
            assert "continue-on-error" not in step
        # The job's checkout lacks files, so these would report them as deleted.
        assert not re.search(r"\bgit (?:status|diff)\b", step.get("run", ""))
    for step in steps:
        terms = conjuncts(step.get("if", ""))
        if NOT_REUSED in terms:
            simulated += (
                "run" in step or step.get("uses") == "./.github/actions/load-image"
            )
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
    for name in ("main_lifetime", "main_block"):
        assert step["env"][name.upper()] == f"${{{{ needs.gate.outputs.{name} }}}}"
        assert f"${name.upper()}" in step["run"]


def test_builder_keeps_only_the_keyed_files() -> None:
    """It does so before it reads the checkout for the model cache."""
    checkout, prune, *steps = CI_JOBS[reuse.BUILDER]["steps"]
    assert checkout["uses"].startswith("actions/checkout@") and "if" not in prune
    assert prune["env"] == {
        "PLAN": "${{ needs.build-docker.outputs.sim_keys }}",
        "MODELS": "${{ toJSON(matrix.models) }}",
    }
    assert prune["run"] == 'python3 tests/ci_sim_reuse.py prune --plan "$PLAN"'
    assert any("cache-key" in step.get("run", "") for step in steps)


def github_name(job: str, row: dict[str, Any]) -> str:
    """Evaluate the name under which GitHub lists the job of a matrix row."""

    def value(match: re.Match[str]) -> str:
        def look(name: re.Match[str]) -> str:
            found: Any = row
            for part in name[1].split("."):
                found = found.get(part, "")
            return repr(found)

        code = re.sub(r"matrix\.([\w.]+)", look, match[1])
        code = re.sub(r"format\(('[^']*'), ", r"\1.format(", code)
        code = code.replace("&&", "and").replace("||", "or")
        return str(eval(code, {"__builtins__": {}}))

    return re.sub(r"\$\{\{ (.*?) \}\}", value, CI_JOBS[job]["name"])


def test_jobs_ask_for_their_own_attempts() -> None:
    """GitHub finds the attempts of a job by the job's whole name."""
    names = [job["name"] for name, job in CI_JOBS.items() if name not in reuse.JOBS]
    for job in reuse.JOBS:
        given = dict(CI_JOBS[job]["steps"][1]["with"])
        label = given.pop("label")
        assert isinstance(label, str) and label
        assert given == {
            "plan": "${{ needs.build-docker.outputs.sim_keys }}",
            "matrix": "${{ toJSON(matrix) }}",
            "name": CI_JOBS[job]["name"],
            "attempt": "${{ job.check_run_id }}",
        }
        names += [github_name(job, row) for row in matrix_rows(job)]
    # Attempts of two rows with one name could not be told apart.
    assert len(set(names)) == len(names) > 200
    assert "Arch Tests (F D / bram / 1/3)" in names
    assert "Arch Tests (I B C / bram)" in names
    assert not any("$" in name for name in names[-100:])


def test_jobs_ask_for_their_own_attempts_leaves_ci_jobs_unchanged(
    plan: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated attempt checks preserve CI_JOBS across interleaved orderings."""
    before = copy.deepcopy(CI_JOBS)

    # Order 1 checks the plan and rows before checking attempts.
    test_plan_lists_every_row_of_a_push(plan)
    for job in reuse.JOBS:
        test_job_checks_its_whole_matrix_row(plan, job)
    test_jobs_ask_for_their_own_attempts()
    assert CI_JOBS == before

    # Order 2 checks attempts before checking the plan and rows.
    test_jobs_ask_for_their_own_attempts()
    test_plan_lists_every_row_of_a_push(plan)
    for job in reuse.JOBS:
        test_job_checks_its_whole_matrix_row(plan, job)
    assert CI_JOBS == before

    # Negative controls: missing, empty, or wrong labels still fail.
    sample_job = next(iter(reuse.JOBS))
    lookup_with = CI_JOBS[sample_job]["steps"][1]["with"]
    monkeypatch.delitem(lookup_with, "label")
    with pytest.raises(KeyError):
        test_jobs_ask_for_their_own_attempts()
    monkeypatch.setitem(lookup_with, "label", "")
    with pytest.raises(AssertionError):
        test_jobs_ask_for_their_own_attempts()
    monkeypatch.setitem(lookup_with, "label", "wrong-label")
    with pytest.raises(AssertionError):
        test_plan_lists_every_row_of_a_push(plan)
    with pytest.raises(KeyError):
        test_job_checks_its_whole_matrix_row(plan, sample_job)
    monkeypatch.undo()
    assert CI_JOBS == before


def test_jobs_can_read_the_list_of_runs() -> None:
    """A called workflow does not start if a job asks for more than its caller."""
    needed = {"contents": "read", "actions": "read", "checks": "read"}
    for name in ("gate", "check-no-rtl", *reuse.JOBS):
        assert CI_JOBS[name]["permissions"] == needed, name
    callers = 0
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        text = workflow(path)
        for job in text["jobs"].values():
            if job.get("uses") == "./.github/workflows/ci.yml":
                granted = job.get("permissions", text.get("permissions"))
                for called in CI_JOBS.values():
                    asked = called.get("permissions", CI["permissions"])
                    assert asked.items() <= granted.items(), path
                callers += 1
    assert callers


@pytest.mark.parametrize("name", reuse.JOBS)
def test_checkout_is_checked_between_the_downloads_and_the_simulation(
    name: str,
) -> None:
    """The check needs the submodules that a job fetches."""
    steps = CI_JOBS[name]["steps"]
    uses = [step.get("uses", "") for step in steps]
    simulators = uses.index("./.github/actions/sim-models")
    downloads = [
        index
        for index, step in enumerate(steps)
        if uses[index].startswith(("actions/download-artifact@", "actions/checkout@"))
        or uses[index]
        in ("./.github/actions/submodules", "./.github/actions/load-image")
        or "ci_transfers.py" in step.get("run", "")
        or "docker load" in step.get("run", "")
    ]
    assert len(downloads) > 1 and max(downloads) < simulators
    commands = [
        index
        for index, step in enumerate(steps)
        if "frost-dev:latest" in step.get("run", "")
        and MANUAL_ONLY not in conjuncts(step.get("if", ""))
    ]
    assert simulators < min(commands)
    assert steps[simulators]["if"] == NOT_REUSED
    last = action_steps("sim-models")[-1]
    assert last["run"] == "python3 tests/ci_sim_reuse.py begin" and "if" not in last


def test_every_allowed_run_value_is_used(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry that no scoped field needs would let a later mistake pass."""
    used = set()

    class Watched(set[str]):
        """The values of one (owner, step, field), which note what the workflow uses."""

        location: tuple[str, str, str] = ("", "", "")

        def __contains__(self, value: object) -> bool:
            if found := super().__contains__(value):
                used.add((*self.location, value))
            return found

    allowed = {}
    for location, values in reuse.RUN_VALUES.items():
        allowed[location] = Watched(values)
        allowed[location].location = location
    listed = {
        (*location, value) for location in allowed for value in list(allowed[location])
    }
    monkeypatch.setattr(reuse, "RUN_VALUES", allowed)
    keys = reuse.KeyMaker(push[0].checkout, push[0].workflow, CONTEXT, {})
    for job in (*reuse.JOBS, reuse.BUILDER):
        assert keys.view(job)
    assert used == listed
    # UNKEYED_MATRIX must match the exact matrix fields omitted by keyed_row().
    omitted = {
        f"matrix.{field}"
        for job in push[1]
        if job.matrix is not None
        for field in set(job.matrix) - set(job.row)
    }
    assert omitted == reuse.UNKEYED_MATRIX


@pytest.fixture
def cache_runner_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the workflow and actions vary within each mutation loop."""
    monkeypatch.setattr(
        reuse, "runner_code", functools.lru_cache(maxsize=1)(reuse.runner_code)
    )


@pytest.mark.usefixtures("cache_runner_source")
def test_scoped_expression_and_action_mutations_are_refused(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unkeyed matrix fields, out-of-scope RUN_VALUES, seed fallbacks and reuse actions fail."""
    import yaml  # type: ignore[import-untyped]

    checkout, base_workflow = push[0].checkout, push[0].workflow

    def cocotb_step(jobs: dict[str, Any]) -> dict[str, Any]:
        return next(
            step
            for step in jobs["test-verilator"]["steps"]
            if step.get("name", "").startswith("Run Cocotb")
        )

    def rvv_programs(jobs: dict[str, Any]) -> dict[str, Any]:
        return next(
            step for step in jobs["test-rvv"]["steps"] if step.get("id") == "programs"
        )

    mutations: list[tuple[str, Callable[[dict[str, Any]], object]]] = [
        # Naming-only matrix property (any casing), bare matrix, wildcards,
        # quoted closing delimiters, and multi-interpolation seeds are refused.
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ matrix.artifact_index }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ matrix.ARTIFACT_INDEX }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ format('{{}}-{0}', github.run_id) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED=(
                    "${{ steps.reuse.outputs.seed || format('{0}', github.run_id) }}-"
                    "${{ steps.reuse.outputs.seed || format('{0}', github.run_id) }}"
                )
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ matrix['artifact_index'] }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ toJSON(matrix) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ toJSON(matrix.*) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ toJSON(env.*) }}"
            ),
        ),
        # Enclosing conjunction must not force the fallback when the keyed seed is nonempty.
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ false && steps.reuse.outputs.seed || format('{0}', github.run_id) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ false && (steps.reuse.outputs.seed || format('{0}', github.run_id)) || format('{0}', github.run_id) }}"
            ),
        ),
        # Duplicate step identity in a manual-only step is still refused.
        (
            "test-verilator",
            lambda js: js["test-verilator"]["steps"].append(
                {
                    **copy.deepcopy(
                        next(
                            s
                            for s in js["test-verilator"]["steps"]
                            if s.get("id") == "reuse"
                        )
                    ),
                    "if": "${{ github.event_name == 'workflow_dispatch' }}",
                }
            ),
        ),
        # env.ARCHIVE = strategy.job-index is permitted only in test-rvv's results step.
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                ARCHIVE="${{ strategy.job-index }}"
            ),
        ),
        (
            "test-rvv",
            lambda js: rvv_programs(js)["env"].update(
                ARCHIVE="${{ strategy.job-index }}"
            ),
        ),
        # Seed fallback is refused in builder flags, non-seed Cocotb env, missing reuse step,
        # and when its fallback format() references vars or unkeyed matrix fields.
        (
            reuse.BUILDER,
            lambda js: (
                js[reuse.BUILDER]["steps"][5]
                .setdefault("env", {})
                .update(
                    CXXFLAGS="${{ steps.reuse.outputs.seed || format('-D={0}', github.run_id) }}"
                )
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                CXXFLAGS="${{ steps.reuse.outputs.seed || format('-D={0}', github.run_id) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: js["test-verilator"]["steps"].pop(1),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ steps.reuse.outputs.seed || format('{0}', vars.LEAK) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: cocotb_step(js)["env"].update(
                FROST_DDR_MODEL_SEED="${{ steps.reuse.outputs.seed || format('{0}', matrix.artifact_index) }}"
            ),
        ),
        # Each matrix-driven job may only read its own matrix output.
        (
            reuse.BUILDER,
            lambda js: js[reuse.BUILDER]["strategy"].update(
                matrix="${{ fromJSON(needs.build-docker.outputs.pa_width_matrix) }}"
            ),
        ),
        (
            "test-verilator",
            lambda js: js["test-verilator"]["strategy"].update(
                matrix="${{ fromJSON(needs.build-docker.outputs.rvv_matrix) }}"
            ),
        ),
    ]
    for job_name, mutate in mutations:
        changed = copy.deepcopy(dict(base_workflow))
        mutate(changed["jobs"])
        keys = reuse.KeyMaker(checkout, changed, CONTEXT, {})
        with pytest.raises(ci_reuse.ReuseKeyError):
            keys.view(job_name)

    # Local composite actions (sim-models, sim-reuse, sim-record) are checked strictly.
    action_mutations: list[tuple[str, Callable[[dict[str, Any]], object]]] = [
        (
            ".github/actions/sim-models/action.yml",
            lambda d: (
                d["runs"]["steps"][0]
                .setdefault("env", {})
                .update(
                    FROST_RANDOM_START_SEED="${{ steps.reuse.outputs.seed || format('{0}', github.run_id) }}"
                )
            ),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: d["runs"]["steps"][0].__setitem__(
                "run",
                d["runs"]["steps"][0]["run"]
                + '\necho "seed=$GITHUB_RUN_ID" >> "$GITHUB_OUTPUT"',
            ),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: (
                d["runs"]["steps"][0]
                .setdefault("env", {})
                .update(SEED="${{ github.run_id }}")
            ),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: d["outputs"]["seed"].__setitem__("value", "${{ github.run_id }}"),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: d["outputs"]["seed"].__setitem__(
                "value", "${{ inputs.attempt }}"
            ),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: d["outputs"]["seed"].__setitem__(
                "value", "${{ fromJSON(inputs.matrix).artifact_index }}"
            ),
        ),
        (
            ".github/actions/sim-reuse/action.yml",
            lambda d: d.pop("outputs"),
        ),
        (
            ".github/actions/sim-models/action.yml",
            lambda d: (
                d["runs"]["steps"][0]
                .setdefault("env", {})
                .update(SEED="${{ inputs.selection }}")
            ),
        ),
        (
            ".github/actions/sim-record/action.yml",
            lambda d: d["runs"]["steps"][0].__setitem__(
                "run", d["runs"]["steps"][0]["run"] + '\necho "$GITHUB_RUN_ID"'
            ),
        ),
        (
            ".github/actions/load-image/action.yml",
            lambda d: d["runs"]["steps"][0].__setitem__(
                "run", d["runs"]["steps"][0]["run"] + '\necho "$GITHUB_RUN_ID"'
            ),
        ),
    ]
    original_text = checkout.text
    for action_path, mutate in action_mutations:
        parsed = yaml.safe_load(original_text(action_path))
        mutate(parsed)
        mutated_yaml = yaml.safe_dump(parsed)
        with monkeypatch.context() as patch:
            patch.setattr(
                checkout,
                "text",
                lambda f, p=action_path, body=mutated_yaml: (
                    body if f == p else original_text(f)
                ),
            )
            keys = reuse.KeyMaker(checkout, base_workflow, CONTEXT, {})
            with pytest.raises(ci_reuse.ReuseKeyError):
                keys.view("test-verilator")


def test_ambiguous_or_errored_github_responses_force_simulation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contradictory attempts, bad statuses, GraphQL errors and duplicate run IDs refuse reuse."""
    record: dict[str, Any] = {
        "schema": reuse.SCHEMA,
        "test": NAME,
        "key": "k",
        "entry": f"{reuse.prefix('k')}1-1",
        "attempt": 201,
        "origin": {
            "run_url": "https://example.invalid/1",
            "commit": "1" * 40,
            "ref": "main",
        },
        "evidence": {},
    }
    selection: dict[str, Any] = {
        "test": NAME,
        "key": "k",
        "commit": "2" * 40,
        "context": {"block": 100},
        "attempt": 401,
        "evidence": [],
    }

    def att(
        aid: int,
        status: str = "COMPLETED",
        conclusion: str | None = "SUCCESS",
        start: int | None = 10,
        end: int | None = 20,
    ) -> dict[str, Any]:
        def ts(minute: int | None) -> str | None:
            return f"2026-12-21T00:{minute:02d}:00Z" if minute is not None else None

        return {
            "databaseId": aid,
            "status": status,
            "conclusion": conclusion,
            "startedAt": ts(start),
            "completedAt": ts(end),
        }

    def run_node(
        num: int, *atts: dict[str, Any], db_id: int | None = None
    ) -> dict[str, Any]:
        return {
            "databaseId": db_id if db_id is not None else 5000 + num,
            "runNumber": num,
            "event": "push",
            "checkSuite": {
                "commit": {"oid": f"{num:040x}", "message": "Ordinary"},
                "checkRuns": {"totalCount": len(atts), "nodes": list(atts)},
            },
        }

    own = run_node(103, att(401, "IN_PROGRESS", None, 45, None))
    passed = run_node(100, att(201, start=10, end=20))
    control = [own, run_node(102), run_node(101), passed]

    cases = {
        "graphql_errors_rc0": json.dumps(
            {
                "data": {"resource": {"runs": {"nodes": control}}},
                "errors": [{"message": "partial data"}],
            }
        ),
        "contradictory_duplicate_attempt": json.dumps(
            {
                "data": {
                    "resource": {
                        "runs": {
                            "nodes": [
                                own,
                                run_node(
                                    102,
                                    att(302, conclusion="FAILURE", start=25, end=30),
                                    att(302, conclusion="SUCCESS", start=25, end=30),
                                ),
                                run_node(101),
                                passed,
                            ]
                        }
                    }
                }
            }
        ),
        "unrecognized_status": json.dumps(
            {
                "data": {
                    "resource": {
                        "runs": {
                            "nodes": [
                                own,
                                run_node(102, att(302, "UNKNOWN", None, 25, None)),
                                run_node(101),
                                passed,
                            ]
                        }
                    }
                }
            }
        ),
        "duplicate_run_database_id": json.dumps(
            {
                "data": {
                    "resource": {
                        "runs": {
                            "nodes": [
                                own,
                                run_node(102, db_id=5100),
                                run_node(101),
                                passed,
                            ]
                        }
                    }
                }
            }
        ),
        "fractional_later_failure_within_same_second": json.dumps(
            {
                "data": {
                    "resource": {
                        "runs": {
                            "nodes": [
                                own,
                                run_node(
                                    102,
                                    {
                                        "databaseId": 302,
                                        "status": "COMPLETED",
                                        "conclusion": "FAILURE",
                                        "startedAt": "2026-12-21T00:10:00.020Z",
                                        "completedAt": "2026-12-21T00:10:00.100Z",
                                    },
                                ),
                                run_node(101),
                                passed,
                            ]
                        }
                    }
                }
            }
        ),
        "inverted_completed_interval": json.dumps(
            {
                "data": {
                    "resource": {
                        "runs": {
                            "nodes": [
                                own,
                                run_node(
                                    102,
                                    att(302, conclusion="FAILURE", start=30, end=20),
                                ),
                                run_node(101),
                                passed,
                            ]
                        }
                    }
                }
            }
        ),
    }
    monkeypatch.setattr(reuse, "canary", lambda *_: False)
    for label, body in cases.items():
        case_root = tmp_path / label
        case_root.mkdir()
        reuse.write_record(case_root, record)
        (case_root / "answer.json").write_text(body)
        gh = case_root / "gh"
        gh.write_text(f'#!/bin/sh\ncat "{case_root / "answer.json"}"\n')
        gh.chmod(0o755)
        with monkeypatch.context() as patch:
            patch.setenv("PATH", f"{case_root}:{os.environ['PATH']}")

            def fetch(root_dir: Path = case_root) -> dict[int, ci_main_runs.Run]:
                return ci_main_runs.workflow_runs(JOB, root_dir)

            decision = reuse.decide(
                case_root,
                selection,
                str(record["entry"]),
                False,
                fetch,
            )
        assert decision.run, label

    # Subprocess timeout also falls back to simulating and stays well below the
    # shortest sim-reuse step timeout in CI.
    step_timeouts = [
        int(step["timeout-minutes"]) * 60
        for job in CI_JOBS.values()
        for step in job.get("steps", [])
        if step.get("uses") == "./.github/actions/sim-reuse"
        and "timeout-minutes" in step
    ]
    assert step_timeouts and ci_main_runs.QUERY_TIMEOUT <= min(step_timeouts) - 60
    timeout_root = tmp_path / "timeout"
    timeout_root.mkdir()
    reuse.write_record(timeout_root, record)
    with monkeypatch.context() as patch:
        patch.setattr(
            ci_main_runs.subprocess,
            "run",
            lambda *a, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(["gh", "api"], ci_main_runs.QUERY_TIMEOUT)
            ),
        )
        decision = reuse.decide(
            timeout_root,
            selection,
            record["entry"],
            False,
            lambda: ci_main_runs.workflow_runs(JOB, timeout_root),
        )
    assert decision.run and "timed out" in decision.reason

    # Defense-in-depth in superseded(): direct calls with inverted intervals or
    # duplicate attempt IDs across PR and push runs also fail closed.
    direct_base = {r.number: r for r in map(ci_main_runs.parse_run, control)}
    pr_dup = {
        **direct_base,
        102: ci_main_runs.Run(
            5102, 102, False, "c" * 40, False, direct_base[100].attempts
        ),
    }
    assert "more than once" in reuse.superseded(record, selection, pr_dup)
    inverted_direct = {
        **direct_base,
        102: ci_main_runs.Run(
            5102,
            102,
            True,
            "c" * 40,
            False,
            (
                ci_main_runs.Attempt(
                    302,
                    "COMPLETED",
                    "FAILURE",
                    "2026-12-21T00:30:00Z",
                    "2026-12-21T00:05:00Z",
                ),
            ),
        ),
    }
    assert "ended before it started" in reuse.superseded(
        record, selection, inverted_direct
    )
    waiting_corrupt = {
        **direct_base,
        102: ci_main_runs.Run(
            5102,
            102,
            True,
            "c" * 40,
            False,
            (ci_main_runs.Attempt(302, "QUEUED", None, "bad", None),),
        ),
    }
    assert "invalid job timestamp" in reuse.superseded(
        record, selection, waiting_corrupt
    )
    active_with_end = {
        **direct_base,
        102: ci_main_runs.Run(
            5102,
            102,
            True,
            "c" * 40,
            False,
            (
                ci_main_runs.Attempt(
                    302,
                    "IN_PROGRESS",
                    None,
                    "2026-12-21T00:01:00Z",
                    "2026-12-21T00:02:00Z",
                ),
            ),
        ),
    }
    assert "invalid incomplete" in reuse.superseded(record, selection, active_with_end)
    pr_inverted = {
        **direct_base,
        102: ci_main_runs.Run(
            5102,
            102,
            False,
            "c" * 40,
            False,
            (
                ci_main_runs.Attempt(
                    302,
                    "COMPLETED",
                    "FAILURE",
                    "2026-12-21T00:30:00Z",
                    "2026-12-21T00:05:00Z",
                ),
            ),
        ),
    }
    assert "ended before it started" in reuse.superseded(record, selection, pr_inverted)


@pytest.mark.usefixtures("cache_runner_source")
@pytest.mark.parametrize("name", reuse.JOBS)
def test_run_value_in_a_job_of_this_workflow_is_refused(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], name: str
) -> None:
    """No step, setting or matrix can use the run without a change of the key."""
    seed = {"FROST_STARTUP_SEED_BASE": "${{ github.run_id }}"}
    steps = CI_JOBS[name]["steps"]
    places: list[Callable[[dict[str, Any]], object]] = [
        lambda jobs: jobs[name].setdefault("env", {}).update(seed),
        lambda jobs: jobs[reuse.BUILDER].setdefault("env", {}).update(seed),
        lambda jobs: jobs[name]["strategy"].update(
            matrix="${{ fromJSON(vars.TEST_MATRIX) }}"
        ),
        lambda jobs: jobs[name].update({"runs-on": "${{ vars.MACHINE }}"}),
    ]
    simulating = [
        index
        for index, step in enumerate(steps)
        if NOT_REUSED in conjuncts(step.get("if", "")) and "run" in step
    ]
    assert simulating
    for index in simulating:
        places.append(
            lambda jobs, index=index: (  # type: ignore[misc]
                jobs[name]["steps"][index].setdefault("env", {}).update(seed)
            )
        )
        places.append(
            lambda jobs, index=index: jobs[name]["steps"][index].update(  # type: ignore[misc]
                run="FROST_STARTUP_SEED_BASE=$GITHUB_RUN_ID make"
            )
        )
    for place in places:
        changed = copy.deepcopy(dict(push[0].workflow))
        place(changed["jobs"])
        keys = reuse.KeyMaker(push[0].checkout, changed, CONTEXT, {})
        with pytest.raises(ci_reuse.ReuseKeyError, match="no key holds"):
            keys.view(name)


def test_cache_steps_use_the_entries_that_the_code_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entries of another path or version would not be found."""
    monkeypatch.setenv("GITHUB_RUN_ID", "70")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    for kind in ("pass", "evidence"):
        assert reuse.cache_entry("k", kind) == f"{reuse.prefix('k', kind)}70-2"
    assert not reuse.prefix("k").startswith(reuse.prefix("k", "evidence"))
    entries = []
    for name in ("sim-reuse", "sim-record"):
        for step in action_steps(name):
            if "uses" in step:
                # Neither a failed restore nor a failed save fails the job.
                assert step["continue-on-error"] is True
                kind = step["uses"].partition("@")[0].rpartition("/")[2]
                entries.append((kind, step["with"]["path"], step["with"]["key"]))
    state, evidence = str(reuse.STATE), str(reuse.EVIDENCE)
    assert entries == [
        ("restore", state, "${{ steps.select.outputs.prefix }}newest"),
        ("restore", evidence, "${{ steps.select.outputs.evidence }}newest"),
        ("save", evidence, "${{ steps.record.outputs.evidence }}"),
        ("restore", evidence, "${{ steps.record.outputs.evidence }}"),
        ("save", state, "${{ steps.record.outputs.pass }}"),
    ]


def test_failure_of_a_known_pass_is_reported() -> None:
    """The step that reports it also runs after a failure or a cancellation."""
    first, *others = action_steps("sim-record")
    assert conjuncts(first["if"]) == ["always()"]
    assert all("always()" not in step["if"] for step in others)


@pytest.mark.parametrize(
    "condition,accepted",
    [
        ("github.event_name == 'workflow_dispatch' && inputs.arch_zvk", True),
        (
            "${{ github.event_name == 'workflow_dispatch' && inputs.arch_zvk }}",
            True,
        ),
        (
            "${{ github.event_name == 'workflow_dispatch' && inputs.arch_zvk",
            False,
        ),
        (
            "${{ github.event_name == 'workflow_dispatch' && inputs.arch_zvk }} && true",
            False,
        ),
    ],
)
def test_manual_step_if_validates_interpolation_before_filtering(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]],
    condition: str,
    accepted: bool,
) -> None:
    """Unclosed or mixed `if:` templates are refused even on manual-only steps."""
    changed = copy.deepcopy(dict(push[0].workflow))
    changed["jobs"]["test-verilator"]["steps"].append(
        {"name": "Manual check", "if": condition, "run": "true"}
    )
    keys = reuse.KeyMaker(push[0].checkout, changed, CONTEXT, {})
    if accepted:
        keys.view("test-verilator")
    else:
        with pytest.raises(ci_reuse.ReuseKeyError):
            keys.view("test-verilator")


@pytest.mark.parametrize(
    "condition",
    [
        "${{ true",
        "${{ true ${{ matrix.mem_config }} }}",
        "true && ${{ matrix.mem_config != '' }}",
        "${{ matrix.mem_config != '' }} && true",
        "${{ true }} && ${{ matrix.mem_config != '' }}",
        "${{ format('{{}}-{0}', github.run_id) != '' }}",
    ],
)
def test_malformed_nested_or_mixed_if_expressions_are_refused(
    push: tuple[reuse.KeyMaker, list[reuse.SimulationJob]], condition: str
) -> None:
    """Step `if:` fields refuse unclosed, nested, mixed, or quote-hidden run values."""
    changed = copy.deepcopy(dict(push[0].workflow))
    seed_step = reuse.SEEDED_STEPS["test-verilator"][0]
    for step in changed["jobs"]["test-verilator"]["steps"]:
        if step.get("name") == seed_step:
            step["if"] = condition
            break
    keys = reuse.KeyMaker(push[0].checkout, changed, CONTEXT, {})
    with pytest.raises(ci_reuse.ReuseKeyError):
        keys.view("test-verilator")


def test_local_model_cache_is_downstream_of_pass_decisions() -> None:
    """The switch and service outputs cannot select, seed or skip a test."""
    job = CI_JOBS["test-verilator"]
    steps = job["steps"]
    restore, save = [s for s in steps if "sim-model-cache-" in s.get("uses", "")]
    simulate = next(s for s in steps if "ci_parallel.py cocotb" in s.get("run", ""))
    assert steps.index(restore) > next(
        i for i, s in enumerate(steps) if s.get("id") == "reuse"
    )
    assert steps.index(restore) < steps.index(simulate) < steps.index(save)
    for step in (restore, save):
        assert NOT_REUSED in conjuncts(step["if"])
        assert "(vars.FROST_LOCAL_SIM_MODEL_CACHE || '1') != '0'" in conjuncts(
            step["if"]
        )
    for field in ("vars.FROST_LOCAL_SIM_MODEL_CACHE", "steps.slots.outputs.key_0"):
        with pytest.raises(ci_reuse.ReuseKeyError):
            reuse.check_fields(
                "test-verilator", {"env": {"SEED": "${{ " + field + " }}"}}
            )


@pytest.mark.parametrize("test_status", [0, 1])
def test_local_cache_helper_failures_preserve_job_result(
    main: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch, test_status: int
) -> None:
    """Both composite actions tolerate failed planning and bookkeeping."""
    job = Job(main, cache, run=1)
    assert job.start()
    shell = job.shell
    executed = []

    def fail_helpers(step: Mapping[str, Any]) -> int:
        if "tests/ci_sim_models.py action-" in step["run"]:
            executed.append(step["id"])
            return 1
        return shell(step)

    monkeypatch.setattr(job, "shell", fail_helpers)

    def transfer(mode: str) -> None:
        action = f"sim-model-cache-{mode}"
        inputs = workflow(ROOT / ".github/actions" / action / "action.yml")["inputs"]
        defaults = {key: field["default"] for key, field in inputs.items()}
        job.action(action, **{**defaults, "local_tools_id": "image-1"})
        assert not job.failed
        assert executed == ["slots", "summary"]
        executed.clear()

    transfer("restore")
    status = job.shell(
        {
            "shell": "bash",
            "run": f"mkdir coverage-job && echo simulated > {EVIDENCE} && exit {test_status}",
        }
    )
    assert status == test_status
    assert (job.root / EVIDENCE).read_text() == "simulated\n"
    if status == 0:
        transfer("save")
    job.finish("success" if status == 0 else "failure")
    next_job = Job(main, cache, run=2)
    assert next_job.start() == (test_status != 0), next_job.output
    assert not next_job.failed
    if test_status == 0:
        assert (next_job.root / EVIDENCE).read_text() == "simulated\n"
