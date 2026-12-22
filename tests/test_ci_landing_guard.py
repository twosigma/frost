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

"""Check which files a push marked [no-rtl] may change, and how CI runs it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import ci_landing_guard as guard
from ci_matrix import workflow

ROOT = Path(__file__).resolve().parents[1]
MARKED = "Explain the caches [no-rtl]"
TEST = "def test_a(): pass\n"
Files = dict[str, str | None]
FILES: Files = {
    ".github/workflows/ci.yml": "run: pytest tests/test_dispatch.py\n",
    "README.md": "# FROST\n",
    "docs/guide.txt": "guide\n",
    "hw/README.md": "# RTL\n",
    "hw/rtl/cpu.sv": "module cpu; endmodule\n",
    "perf-modeling/results/run.json": "{}\n",
    "tests/README.md": "Run test_host.py and test_other_host.py.\n",
    "tests/helper.py": "import test_imported\n",
    "tests/test_dispatch.py": TEST,
    "tests/test_host.py": TEST,
    "tests/test_imported.py": TEST,
    "tests/test_loader.py": "import importlib\n" + TEST,
    "tests/test_marked.py": "import pytest\n@pytest.mark.slow\n" + TEST,
    "tests/test_unlisted.py": TEST,
}
LISTED = {"dispatch", "host", "imported", "loader", "marked"}
CLOCK = "hw/rtl/clock.sv"
RTL: Files = {CLOCK: "module clock; endmodule\n"}
TEXT: Files = {"README.md": "# Changed\n"}


def git(root: Path, *arguments: str) -> str:
    """Run Git in a test repository and return its output."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(
        ["git", "-C", str(root), *identity, *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Main:
    """A checkout of main, with the pushes and the runs that GitHub lists."""

    def __init__(self, root: Path) -> None:
        """Start with one push that has no marker."""
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        self.root = root
        self.pushes: dict[str, str] = {}
        self.ran: set[str] = set()
        self.tip = "0" * 40
        self.commit("Add the core", FILES)
        self.push()

    def commit(self, message: str, files: Files | None = None) -> str:
        """Commit the given files, or whatever changed, and return the commit."""
        for path, text in (files or {}).items():
            if text is None:
                (self.root / path).unlink()
            else:
                (self.root / path).parent.mkdir(parents=True, exist_ok=True)
                (self.root / path).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        return self.head()

    def head(self) -> str:
        """Return the newest commit."""
        return git(self.root, "rev-parse", "HEAD")

    def push(self, ran: bool = True) -> None:
        """Push every commit since the last push. A push can start no run."""
        self.before, self.tip = self.tip, self.head()
        self.pushes[self.tip] = self.before
        if ran:
            self.ran.add(self.tip)

    def check(self) -> int:
        """Run the check as CI does after a push."""
        self.push()
        arguments = ["--before", self.before, "--head", self.tip]
        return guard.main([*arguments, "--root", str(self.root)])

    def merge(self, message: str, *files: Files) -> str:
        """Merge a branch with one commit for each set of files."""
        git(self.root, "checkout", "-q", "-b", "topic")
        for number, changed in enumerate(files):
            self.commit(f"Commit {number}", changed)
        git(self.root, "checkout", "-q", "main")
        git(self.root, "merge", "-q", "--no-ff", "-m", message, "topic")
        git(self.root, "branch", "-q", "-D", "topic")
        return self.head()


@pytest.fixture
def main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Main:
    """Return a repository with its own list of host tests."""
    names = frozenset(f"tests/test_{name}.py" for name in LISTED)
    monkeypatch.setattr(guard, "HOST_TESTS", names)
    repository = Main(tmp_path / "checkout")
    monkeypatch.setattr(guard, "pushes", lambda root: repository.pushes)
    monkeypatch.setattr(guard, "started", lambda root: repository.ran)
    return repository


# ---------------------------------------------------------------------------
# The files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,text",
    [
        ("README.md", "# Changed\n"),
        ("hw/README.md", "# Changed\n"),
        ("formal/README.md", "# Added\n"),
        ("sw/apps/hello/NOTES.md", "# Added\n"),
        ("docs/guide.txt", "changed\n"),
        ("docs/guide.txt", None),
        ("docs/images/core.svg", "<svg/>\n"),
        ("perf-modeling/docs/model.txt", "model\n"),
        ("perf-modeling/results/run.json", "[]\n"),
        # Only the host test job runs this one.
        ("tests/test_host.py", "import pytest\n@pytest.mark.skip\n" + TEST),
        ("tests/test_host.py", None),
    ],
)
def test_documentation_and_host_tests_pass(
    main: Main, path: str, text: str | None
) -> None:
    """A marked push may change files that no simulation or proof reads."""
    main.commit(MARKED, {path: text})
    assert main.check() == 0


PROTECTED = [
    "hw/rtl/cpu.sv",
    "hw/rtl/cpu.f",
    "hw/sim/cpu_tb.sv",
    "formal/cpu.sby",
    "formal/cpu_props.sv",
    "verif/cocotb_tests/test_cpu.py",
    "verif/models/bus.py",
    "sw/apps/hello/main.c",
    "sw/apps/hello/Makefile",
    "sw/common/link.ld",
    "asic/orfs.py",
    "boards/x3/top.sv",
    "boards/x3/pins.xdc",
    "fpga/build/build.py",
    "linux/config",
    "tools/capture.py",
    "scripts/frost.py",
    "perf-modeling/model.py",
    "Dockerfile",
    ".dockerignore",
    ".gitattributes",
    ".gitignore",
    ".gitmodules",
    ".pre-commit-config.yaml",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    ".github/workflows/asic.yml",
    ".github/actions/sim-reuse/action.yml",
    "tests/Makefile",
    "tests/conftest.py",
    "tests/ci_landing_guard.py",
    "tests/ci_reuse.py",
    "tests/fixtures/budgets.json",
    "tests/helper.py",
    "tests/net10g/run.py",
    "tests/net10g/test_mac.py",
    # Listed, but named by the workflow, imported by a helper, not plain code,
    # or selected for another job.
    "tests/test_dispatch.py",
    "tests/test_imported.py",
    "tests/test_loader.py",
    "tests/test_marked.py",
    # Not listed.
    "tests/test_unlisted.py",
    "tests/test_added.py",
    # Not text or data.
    "docs/conf.py",
    "docs/build.sh",
    "docs/core.sv",
    "docs/Makefile",
    "docs/tool",
    "docs/README.md.py",
    "perf-modeling/docs/model.c",
    "perf-modeling/results/run.py",
    "perf-modeling/results/core.sv",
    "unknown/file",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected_file_fails_the_push(
    main: Main, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    """The run fails and names the commit and the file."""
    commit = main.commit(MARKED, {path: "value = 1\n", **TEXT})
    assert main.check() == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::error::") and lines[1:] == [f"{commit[:10]} {path}"]


def test_removed_and_renamed_files_are_changes(main: Main) -> None:
    """Moving RTL to the documentation removes it from the RTL."""
    git(main.root, "mv", "hw/rtl/cpu.sv", "docs/cpu.txt")
    moved = main.commit(MARKED)
    assert guard.protected_changes(main.root, main.tip, moved) == {"hw/rtl/cpu.sv"}
    git(main.root, "mv", "tests/helper.py", "tests/helper.md")
    renamed = main.commit(MARKED)
    assert guard.protected_changes(main.root, moved, renamed) == {"tests/helper.py"}


@pytest.mark.parametrize("path", ["docs/guide.txt", "README.md", "tests/test_host.py"])
def test_executable_file_is_protected(main: Main, path: str) -> None:
    """A text that can be run is a program, also when it stops being one."""
    for mode in (0o755, 0o644):
        (main.root / path).chmod(mode)
        before, after = main.head(), main.commit(MARKED)
        assert guard.protected_changes(main.root, before, after) == {path}


def test_link_and_submodule_are_never_documentation(main: Main) -> None:
    """A link in docs/ can point anywhere, and a submodule is not a file."""
    (main.root / "docs/link.md").symlink_to("../hw/rtl/cpu.sv")
    linked = main.commit(MARKED)
    assert guard.protected_changes(main.root, main.tip, linked) == {"docs/link.md"}
    entry = f"160000,{'1' * 40},docs/module.md"
    git(main.root, "update-index", "--add", "--cacheinfo", entry)
    git(main.root, "commit", "-q", "-m", MARKED)
    assert guard.protected_changes(main.root, linked, "HEAD") == {"docs/module.md"}


@pytest.mark.parametrize(
    "setting", ["diff.ignoreSubmodules", "submodule.module.ignore"]
)
def test_settings_do_not_hide_a_submodule(main: Main, setting: str) -> None:
    """Git can be told to leave submodules out of a comparison."""
    modules = '[submodule "module"]\n\tpath = module\n\turl = ./module\n'
    main.commit("Add a module", {".gitmodules": modules + "\tignore = all\n"})
    for number in "12":
        main.push()
        entry = f"160000,{number * 40},module"
        git(main.root, "update-index", "--add", "--cacheinfo", entry)
        git(main.root, "commit", "-q", "-m", MARKED)
    git(main.root, "config", setting, "all")
    assert not git(main.root, "diff", "--name-only", main.tip, "HEAD")
    assert guard.protected_changes(main.root, main.tip, "HEAD") == {"module"}
    assert main.check() == 1


def test_replaced_commit_does_not_hide_a_change(main: Main) -> None:
    """Git can show another commit in place of the one that was pushed."""
    harmless = main.commit(MARKED, TEXT)
    git(main.root, "reset", "-q", "--hard", main.tip)
    pushed = main.commit(MARKED, RTL)
    git(main.root, "replace", pushed, harmless)
    assert "clock" not in git(main.root, "ls-tree", "-r", pushed)
    assert main.check() == 1


# ---------------------------------------------------------------------------
# Host tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "import json\nfrom pathlib import Path\n",
        "import re\nmodules = [re.compile('a')]\n",
        "import os\ncount = getattr(os, 'process_cpu_count', None)\n",
        "import pytest\n@pytest.fixture\ndef a(): return 1\n",
        "import pytest\n@pytest.mark.parametrize('a', [pytest.param(1)])\n" + TEST,
        "import pytest\n@pytest.mark.skipif(True, reason='a')\n" + TEST,
        "import test_run_cocotb\nfrom test_run_cocotb import TEST_REGISTRY\n",
        "class Bad(RuntimeError): pass\nclass Worse(Bad): pass\n",
        "def test_a():\n    tests = [1]\n    assert tests\n",
    ],
)
def test_plain_test_code(source: str) -> None:
    """These files show what they load and which marks they use."""
    assert guard.host_code(source)


@pytest.mark.parametrize(
    "source",
    [
        # Code that the imports do not show.
        "import importlib\nimportlib.import_module('test_run_cocotb')\n",
        "import importlib.util\n",
        "import importlib as loader\n",
        "from importlib import import_module\n",
        "from importlib.util import spec_from_file_location as load\n",
        "import runpy\n",
        "import pkgutil\n",
        "def load(): return __import__('test_run_cocotb')\n",
        "import builtins\nbuiltins.__import__('test_run_cocotb')\n",
        "from builtins import __import__ as load\n",
        "import sys\nrunner = sys.modules['test_run_cocotb']\n",
        "from sys import modules\n",
        "from helper import *\n",
        "exec('import test_run_cocotb')\n",
        "run = eval\n",
        "code = compile('1', 'a', 'eval')\n",
        "globals()['a'] = 1\n",
        "pytest_plugins = ['test_run_cocotb']\n",
        # Marks that select a job, and marks that the file hides.
        "import pytest\n@pytest.mark.slow\n" + TEST,
        "import pytest\n@pytest.mark.cocotb\n" + TEST,
        "import pytest\npytestmark = pytest.mark.skip\n",
        "import pytest\nmark = pytest.mark\n",
        "import pytest\nselected = [pytest.mark]\n",
        "import pytest\n@getattr(pytest.mark, 'slow')\n" + TEST,
        "import pytest\nmarks = getattr(pytest, 'mark')\n",
        "import sys\nmarks = getattr(sys.argv, 'mark')\n",
        "import os\nvalue = getattr(os, 'na' + 'me')\n",
        "import os\nread = getattr\n",
        "import pytest\nmarks = pytest.__dict__['mark']\n",
        "import pytest\nmarks = vars(pytest)['mark']\n",
        "import pytest\nlibrary = pytest\n",
        "import pytest as library\n",
        "from pytest import mark\n",
        "from pytest import mark as chosen\n",
        "from _pytest.mark import MARK_GEN\n",
        "def test_a(request): request.node.add_marker('slow')\n",
        # Tests of another file, whose marks do not show here.
        "from helper import test_a\n",
        "from helper import check as test_a\n",
        "from helper import TestA\n",
        "import helper.check as test_a\n",
        "import helper\ntest_a = helper.check\n",
        "import helper\ntest_a, b = helper.checks\n",
        "import helper\nfor test_a in helper.checks: pass\n",
        "import helper\nclass TestA:\n    test_a = helper.check\n",
        "import helper\ndef take():\n    global test_a\n    test_a = helper.check\n",
        "import helper\nhelper.check.__test__ = True\n",
        "import helper\nclass TestA: pass\nTestA.test_a = helper.check\n",
        "import helper\nclass TestA: pass\nsetattr(TestA, 'test_a', helper.check)\n",
        "from helper import Base\nclass TestA(Base): pass\n",
        "import helper\nclass TestA(helper.Base): pass\n",
        "import unittest\nclass A(unittest.TestCase): pass\n",
        "from helper import Meta\nclass TestA(metaclass=Meta): pass\n",
        # A mark of another file.
        "from helper import slow\n@slow\n" + TEST,
        "import helper\n@helper.slow\nclass TestA: pass\n",
        "from helper import slow as pytestmark\n" + TEST,
        "def test_a(:\n",
    ],
)
def test_code_that_hides_its_effect(main: Main, source: str) -> None:
    """A host test with such code is protected before and after its change."""
    assert not guard.host_code(source)
    main.commit(MARKED, {"tests/test_host.py": source})
    assert main.check() == 1
    main.commit("Change the test", {"tests/test_host.py": source + "# changed\n"})
    main.push()
    main.commit(MARKED, {"tests/test_host.py": TEST})
    assert main.check() == 1


def test_test_of_another_job_cannot_be_imported(main: Main) -> None:
    """Pytest collects it in the host test's file too, with its mark."""
    helper = "import pytest\n@pytest.mark.synthesis\ndef test_fixture(): pass\n"
    main.commit("Add a helper", {"tests/marked_helper.py": helper})
    main.push()
    borrowed = "from marked_helper import test_fixture\n" + TEST
    main.commit(MARKED, {"tests/test_host.py": borrowed})
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-m", "synthesis"]
        + ["--collect-only", "-q", "-p", "no:cacheprovider", "--rootdir", "."],
        cwd=main.root,
        env={**os.environ, "PYTHONPATH": "tests", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )
    assert "tests/test_host.py::test_fixture" in collected.stdout.splitlines()
    assert main.check() == 1


@pytest.mark.parametrize(
    "source,allowed",
    [
        # Direct imported pytest.param list with non-host mark.
        (
            "import pytest\nfrom tests.foreign_cases import CASES\n"
            "@pytest.mark.parametrize('value', CASES)\n"
            "def test_local(value):\n    assert value == 1\n",
            False,
        ),
        # Re-exported parameter list via intermediate helper module.
        (
            "import pytest\nfrom tests.reexport import CASES\n"
            "@pytest.mark.parametrize('value', CASES)\n"
            "def test_local(value):\n    assert value == 1\n",
            False,
        ),
        # Imported and re-exported pytest fixture parametrized with non-host marks.
        (
            "from tests.reexport import specimen\n"
            "def test_local(specimen):\n    assert specimen == 1\n",
            False,
        ),
        # Autouse imported fixture applies marks even without a parameter name.
        (
            "from tests.reexport import auto_specimen\n"
            "def test_local():\n    assert True\n",
            False,
        ),
        # Dotted module attribute, local wrapping, local fixture params, and factory fixture.
        (
            "import pytest\nimport tests.reexport\n"
            "@pytest.mark.parametrize('value', tests.reexport.CASES)\n"
            "def test_local(value):\n    assert value == 1\n",
            False,
        ),
        (
            "import pytest\nfrom tests.reexport import CASES\n"
            "LOCAL = list(CASES)\n"
            "@pytest.mark.parametrize('value', LOCAL)\n"
            "def test_local(value):\n    assert value == 1\n",
            False,
        ),
        (
            "import pytest\nfrom tests.reexport import CASES\n"
            "@pytest.fixture(params=CASES)\ndef val(request):\n    return request.param\n"
            "def test_local(val):\n    assert val == 1\n",
            False,
        ),
        (
            "import pytest\nfrom tests.foreign_cases import foreign_mark\n"
            "@pytest.mark.parametrize('v', [pytest.param(1, marks=foreign_mark)])\n"
            "def test_local(v):\n    assert v == 1\n",
            False,
        ),
        (
            "from tests.reexport import built_fixture\n"
            "def test_local():\n    assert True\n",
            False,
        ),
        # Re-exports extended by assignment, list mutation, conditional import, or star overwrite.
        (
            "import pytest\nfrom tests.extended_assign import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        (
            "import pytest\nfrom tests.extended_append import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        (
            "import pytest\nfrom tests.conditional_reexport import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        (
            "import pytest\nfrom tests.star_overwrite import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        # Imported autouse factory called in host, or its re-exported product.
        (
            "from tests.foreign_cases import make_auto\n"
            "auto = make_auto()\n"
            "def test_local():\n    assert True\n",
            False,
        ),
        (
            "from tests.factory_product import auto\n"
            "def test_local():\n    assert True\n",
            False,
        ),
        # Imported autouse fixture in a local non-Test mixin base class.
        (
            "class FixtureMixin:\n"
            "    from tests.foreign_cases import auto_specimen as sample\n"
            "class TestGroup(FixtureMixin):\n"
            "    def test_local(self):\n        assert True\n",
            False,
        ),
        # Named marked conftest fixtures requested by parameter, class usefixtures,
        # indirect parametrization, conditional tests, or nested classes.
        (
            "def test_local(conftest_marked):\n    assert conftest_marked == 1\n",
            False,
        ),
        (
            "import pytest\n@pytest.mark.usefixtures('conftest_reexported')\n"
            "class TestGroup:\n    def test_local(self):\n        assert True\n",
            False,
        ),
        (
            "import pytest\n@pytest.mark.parametrize('conftest_indirect', [1], indirect=True)\n"
            "def test_local(conftest_indirect):\n    assert conftest_indirect == 2\n",
            False,
        ),
        (
            "import pytest\n@pytest.mark.parametrize('conftest_indirect', [1], indirect=['conftest_indirect'])\n"
            "def test_local(conftest_indirect):\n    assert conftest_indirect == 2\n",
            False,
        ),
        (
            "if True:\n    def test_local(conftest_marked):\n        assert conftest_marked == 1\n",
            False,
        ),
        (
            "class TestOuter:\n    class TestInner:\n"
            "        def test_local(self, conftest_marked):\n            assert conftest_marked == 1\n",
            False,
        ),
        # Class-scoped imported parameter values, aliases, fixture params, and mixin decorators.
        (
            "import pytest\nclass TestGroup:\n    from tests.foreign_cases import CASES\n"
            "    @pytest.mark.parametrize('v', CASES)\n    def test_local(self, v):\n        assert v == 1\n",
            False,
        ),
        (
            "import pytest\nfrom tests.foreign_cases import CASES\nclass TestGroup:\n"
            "    DATA = CASES\n    @pytest.mark.parametrize('v', DATA)\n"
            "    def test_local(self, v):\n        assert v == 1\n",
            False,
        ),
        (
            "import pytest\nclass TestGroup:\n    from tests.foreign_cases import CASES\n"
            "    @pytest.fixture(params=CASES)\n    def item(self, request):\n        return request.param\n"
            "    def test_local(self, item):\n        assert item == 1\n",
            False,
        ),
        (
            "from tests.foreign_cases import foreign_mark\n@foreign_mark\nclass FixtureMixin:\n    pass\n"
            "class TestGroup(FixtureMixin):\n    def test_local(self):\n        assert True\n",
            False,
        ),
        # Mutations through aliases, match/while control flow, and helper calls.
        (
            "import pytest\nfrom tests.alias_mutated import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        (
            "import pytest\nfrom tests.match_mutated import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        (
            "import pytest\nfrom tests.while_mutated import CASES\n"
            "@pytest.mark.parametrize('v', CASES)\n"
            "def test_local(v):\n    assert isinstance(v, int)\n",
            False,
        ),
        # Positive controls: harmless imported helpers, pure mutations/factories,
        # pure indirect conftest fixtures, class-scoped pure params, and local host-only marks.
        (
            "from tests.foreign_cases import CASES\n"
            "def test_local():\n    assert len(CASES) == 1\n",
            True,
        ),
        (
            "import pytest\nfrom tests.harmless import ITEMS, add_one\n"
            "@pytest.mark.parametrize('value', ITEMS)\n"
            "def test_local(value):\n    assert add_one(value) > 1\n",
            True,
        ),
        (
            "import pytest\nfrom tests.pure_appended import CASES\n"
            "@pytest.mark.parametrize('value', CASES)\n"
            "def test_local(value):\n    assert value in (1, 2, 3)\n",
            True,
        ),
        (
            "import pytest\nclass TestGroup:\n    from tests.harmless import CASES\n"
            "    @pytest.mark.parametrize('value', CASES)\n"
            "    def test_local(self, value):\n        assert value in (1, 2)\n",
            True,
        ),
        (
            "import pytest\n@pytest.mark.parametrize('conftest_pure', [1], indirect=True)\n"
            "def test_local(conftest_pure):\n    assert conftest_pure == 1\n",
            True,
        ),
        (
            "import pytest\nCASES = [pytest.param(1, marks=pytest.mark.skip)]\n"
            "@pytest.mark.parametrize('value', CASES)\n"
            "def test_local(value):\n    assert value == 1\n",
            True,
        ),
        (
            "import pytest\nclass TestGroup:\n    CASES = [pytest.param(1, marks=pytest.mark.skip)]\n"
            "    @pytest.mark.parametrize('value', CASES)\n"
            "    def test_local(self, value):\n        assert value == 1\n",
            True,
        ),
    ],
)
def test_imported_parametrization_and_fixture_marks(
    main: Main, source: str, allowed: bool
) -> None:
    """Imported marked parameters and fixtures are refused; harmless helpers pass."""
    main.commit(
        "Add helper modules",
        {
            "tests/__init__.py": "",
            "tests/conftest.py": (
                "import pytest\n"
                "from tests.foreign_cases import specimen as conftest_reexported\n"
                "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                "def conftest_marked(request):\n    return request.param\n"
                "@pytest.fixture\n"
                "def conftest_indirect(request, conftest_marked):\n"
                "    return request.param + conftest_marked\n"
                "@pytest.fixture\n"
                "def conftest_pure(request):\n    return request.param\n"
            ),
            "tests/foreign_cases.py": (
                "import pytest\n"
                "CASES = [pytest.param(1, marks=pytest.mark.synthesis)]\n"
                "@pytest.fixture(params=CASES)\n"
                "def specimen(request):\n    return request.param\n"
                "@pytest.fixture(autouse=True, params=CASES)\n"
                "def auto_specimen(request):\n    return request.param\n"
                "def make_fix():\n"
                "    return pytest.fixture(params=CASES)(lambda request: request.param)\n"
                "def make_auto():\n"
                "    @pytest.fixture(autouse=True, params=CASES)\n"
                "    def generated(request):\n        return request.param\n"
                "    return generated\n"
                "built_fixture = make_fix()\n"
                "foreign_mark = pytest.mark.synthesis\n"
            ),
            "tests/reexport.py": (
                "from tests.foreign_cases import (\n"
                "    CASES as CASES,\n"
                "    auto_specimen as auto_specimen,\n"
                "    built_fixture as built_fixture,\n"
                "    specimen as specimen,\n"
                ")\n"
            ),
            "tests/harmless.py": (
                "ITEMS = (1, 2, 3)\n"
                "CASES = [1, 2]\n"
                "def add_one(x: int) -> int:\n    return x + 1\n"
            ),
            "tests/extended_assign.py": (
                "import pytest\nfrom tests.harmless import CASES\n"
                "CASES = CASES + [pytest.param(3, marks=pytest.mark.synthesis)]\n"
            ),
            "tests/extended_append.py": (
                "import pytest\nfrom tests.harmless import CASES\n"
                "CASES.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
            ),
            "tests/conditional_reexport.py": (
                "if True:\n    from tests.foreign_cases import CASES\n"
                "else:\n    from tests.harmless import CASES\n"
            ),
            "tests/star_overwrite.py": (
                "CASES = [0]\nfrom tests.foreign_cases import *\n"
            ),
            "tests/factory_product.py": (
                "from tests.foreign_cases import make_auto\nauto = make_auto()\n"
            ),
            "tests/alias_mutated.py": (
                "import pytest\nCASES = [1]\nALIAS = CASES\n"
                "ALIAS.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
            ),
            "tests/match_mutated.py": (
                "import pytest\nCASES = [1]\nmatch 1:\n    case 1:\n"
                "        CASES.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
            ),
            "tests/while_mutated.py": (
                "import pytest\nCASES = [1]\nwhile len(CASES) == 1:\n"
                "    CASES.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
            ),
            "tests/pure_appended.py": (
                "from tests.harmless import CASES\nCASES.append(3)\n"
            ),
        },
    )
    main.push()
    main.commit(MARKED, {"tests/test_host.py": source})
    assert guard.host_test(main.root, "tests/test_host.py", "HEAD") is allowed
    assert main.check() == (0 if allowed else 1)


@pytest.mark.parametrize(
    "conftest_source",
    [
        "from tests.foreign_cases import auto_specimen\n",
        "import tests.foreign_cases as fc\nactive = fc.auto_specimen\n",
        "from tests.foreign_cases import make_auto\nactive = make_auto()\n",
        "from tests.foreign_cases import *\n",
        (
            "import pytest as pt\n"
            "@pt.fixture(autouse=True, params=[pt.param(1, marks=pt.mark.synthesis)])\n"
            "def hidden(request):\n    return request.param\n"
        ),
    ],
)
def test_conftest_autouse_exports_are_refused(main: Main, conftest_source: str) -> None:
    """Any marked autouse fixture exported by conftest.py fails closed."""
    main.commit(
        "Add conftest autouse export",
        {
            "tests/__init__.py": "",
            "tests/foreign_cases.py": (
                "import pytest\n"
                "CASES = [pytest.param(1, marks=pytest.mark.synthesis)]\n"
                "@pytest.fixture(autouse=True, params=CASES)\n"
                "def auto_specimen(request):\n    return request.param\n"
                "def make_auto():\n"
                "    @pytest.fixture(autouse=True, params=CASES)\n"
                "    def generated(request):\n        return request.param\n"
                "    return generated\n"
            ),
            "tests/conftest.py": conftest_source,
            "tests/test_host.py": "# Empty host file.\n",
        },
    )
    main.push()
    main.commit(MARKED, {"tests/test_host.py": TEST})
    assert not guard.host_test(main.root, "tests/test_host.py", "HEAD")
    assert main.check() == 1


def _collect_markers(root: Path, relpath: str, marker: str) -> list[str]:
    """Run pytest --collect-only in an isolated disposable repository."""
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join((str(root), str(root / "tests"))),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "--strict-markers",
            "-m",
            marker,
            "--rootdir",
            str(root),
            "--basetemp",
            str(root / ".test-tmp"),
            relpath,
        ],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode in (0, 5), result.stdout + result.stderr
    return [
        line for line in result.stdout.splitlines() if line.startswith(f"{relpath}::")
    ]


@pytest.mark.parametrize(
    "case_id,extra,source,baseline,expected_allow,expect_synthesis",
    [
        # B6.1 — Fixture availability and registered names.
        (
            "conditional_local_fixture",
            {
                "tests/conftest.py": (
                    "import pytest\n"
                    "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            (
                "import sys\nimport pytest\n"
                "if sys.platform == 'win32':\n"
                "    @pytest.fixture\n    def named():\n        return 1\n"
                "def test_local(named):\n    assert named == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "unconditional_local_fixture_control",
            {
                "tests/conftest.py": (
                    "import pytest\n"
                    "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            (
                "import pytest\n@pytest.fixture\ndef named():\n    return 1\n"
                "def test_local(named):\n    assert named == 1\n"
            ),
            TEST,
            True,
            False,
        ),
        (
            "conftest_imported_explicit_fixture_name",
            {"tests/conftest.py": "from .marked_fixture import named_fixture\n"},
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            False,
            True,
        ),
        (
            "conftest_dynamic_fixture_name",
            {
                "tests/conftest.py": (
                    "import pytest\nFIXTURE_NAME = 'named'\n"
                    "@pytest.fixture(name=FIXTURE_NAME, "
                    "params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def fixture_impl(request):\n    return request.param\n"
                )
            },
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            False,
            True,
        ),
        (
            "local_computed_fixture_name",
            {
                "tests/conftest.py": (
                    "import pytest\n"
                    "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            (
                "import pytest\nFIXTURE_NAME = 'different'\n"
                "@pytest.fixture(name=FIXTURE_NAME)\ndef named():\n    return 1\n"
                "def test_local(named):\n    assert named == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        # B6.2 — Collection hooks, plugins, and pytest config files.
        (
            "host_generate_tests",
            {},
            (
                "from .marked_values import CASES\n"
                "def pytest_generate_tests(metafunc):\n"
                "    if 'v' in metafunc.fixturenames:\n"
                "        metafunc.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "conftest_generate_tests",
            {
                "tests/conftest.py": (
                    "import pytest\n"
                    "def pytest_generate_tests(metafunc):\n"
                    "    if 'v' in metafunc.fixturenames:\n"
                    "        metafunc.parametrize('v', "
                    "[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                )
            },
            "def test_local(v):\n    assert v == 1\n",
            TEST,
            False,
            True,
        ),
        (
            "conftest_aliased_hookimpl_generate_tests",
            {
                "tests/conftest.py": (
                    "import pytest as pt\n@pt.hookimpl\n"
                    "def pytest_generate_tests(metafunc):\n"
                    "    if 'v' in metafunc.fixturenames:\n"
                    "        metafunc.parametrize('v', "
                    "[pt.param(1, marks=pt.mark.synthesis)])\n"
                )
            },
            "def test_local(v):\n    assert v == 1\n",
            TEST,
            False,
            True,
        ),
        (
            "conftest_plugin_fixture",
            {
                "conftest.py": "pytest_plugins = ['tests.named_plugin']\n",
                "tests/named_plugin.py": (
                    "import pytest\n"
                    "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                ),
            },
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            False,
            True,
        ),
        (
            "ini_usefixtures",
            {
                "pytest.ini": (
                    "[pytest]\nmarkers =\n    synthesis: synthesis selection\n"
                    "usefixtures = named\n"
                ),
                "tests/conftest.py": (
                    "import pytest\n"
                    "@pytest.fixture(params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                ),
            },
            TEST + "\n",
            "# Empty.\n",
            False,
            True,
        ),
        (
            "pyproject_addopts_plugin",
            {
                "pytest.ini": "",
                "pyproject.toml": (
                    "[tool.pytest.ini_options]\n"
                    "markers = ['synthesis: synthesis selection']\n"
                    "addopts = ['-p', 'tests.named_plugin']\n"
                ),
                "tests/named_plugin.py": (
                    "import pytest\n"
                    "@pytest.fixture(autouse=True, "
                    "params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                ),
            },
            TEST + "\n",
            "# Empty.\n",
            False,
            True,
        ),
        (
            "conftest_modifyitems_adds_marker",
            {
                "tests/conftest.py": (
                    "import pytest\n"
                    "def pytest_collection_modifyitems(items):\n"
                    "    for item in items:\n"
                    "        item.add_marker(pytest.mark.synthesis)\n"
                )
            },
            TEST + "\n",
            "# Empty.\n",
            False,
            True,
        ),
        # B6.3 — Class scope lookup and shadowed builtins.
        (
            "class_alias_shadowed_global",
            {},
            (
                "import pytest\nCASES = [1, 2]\n"
                "class TestGroup:\n"
                "    from .marked_values import CASES\n"
                "    DATA = CASES\n"
                "    @pytest.mark.parametrize('v', DATA)\n"
                "    def test_local(self, v):\n        assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "class_local_alias_control",
            {},
            (
                "import pytest\nclass TestGroup:\n"
                "    from .plain_values import CASES\n"
                "    DATA = CASES\n"
                "    @pytest.mark.parametrize('v', DATA)\n"
                "    def test_local(self, v):\n        assert v in (1, 2)\n"
            ),
            TEST,
            True,
            False,
        ),
        (
            "nested_class_global_lookup",
            {},
            (
                "import pytest\nfrom .marked_values import CASES\n"
                "class TestOuter:\n    CASES = [1, 2]\n"
                "    class TestInner:\n"
                "        @pytest.mark.parametrize('v', CASES)\n"
                "        def test_local(self, v):\n            assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "conditional_class_falls_back_to_global",
            {},
            (
                "import sys\nimport pytest\nfrom .marked_values import CASES\n"
                "class TestGroup:\n"
                "    if sys.platform == 'win32':\n        CASES = [1, 2]\n"
                "    @pytest.mark.parametrize('v', CASES)\n"
                "    def test_local(self, v):\n        assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "parameter_source_shadows_builtin",
            {},
            (
                "import pytest\nfrom .marked_values import CASES as input\n"
                "@pytest.mark.parametrize('v', input)\n"
                "def test_local(v):\n    assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        # B6.4 — Mutations of imported data in host module and its classes.
        (
            "host_direct_list_extension",
            {},
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "from .marked_values import CASES as ADDITIONAL\n"
                "CASES.extend(ADDITIONAL)\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "host_list_extension_through_alias",
            {},
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "from .marked_values import CASES as ADDITIONAL\n"
                "alias = CASES\nalias.extend(ADDITIONAL)\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "class_imported_list_extension",
            {},
            (
                "import pytest\nclass TestGroup:\n"
                "    from .plain_values import CASES\n"
                "    from .marked_values import CASES as ADDITIONAL\n"
                "    CASES.extend(ADDITIONAL)\n"
                "    @pytest.mark.parametrize('v', CASES)\n"
                "    def test_local(self, v):\n        assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "host_pure_list_extension_control",
            {},
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "alias = CASES\nalias.append(3)\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            True,
            False,
        ),
        # B6.5 — Complete import-time module effect & package __init__.py closure.
        (
            "helper_annotated_result",
            {
                "tests/extended.py": (
                    "from .plain_values import CASES\n"
                    "from .populate import add_cases\n"
                    "COUNT: int = add_cases(CASES)\n"
                )
            },
            (
                "import pytest\nfrom .extended import CASES\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "helper_qualified_result",
            {
                "tests/extended.py": (
                    "from .plain_values import CASES\n"
                    "from . import populate\n"
                    "COUNT = populate.add_cases(CASES)\n"
                )
            },
            (
                "import pytest\nfrom .extended import CASES\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "helper_call_in_condition",
            {
                "tests/extended.py": (
                    "from .plain_values import CASES\n"
                    "from .populate import add_cases\n"
                    "if add_cases(CASES):\n    COUNT = len(CASES)\n"
                )
            },
            (
                "import pytest\nfrom .extended import CASES\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "helper_import_side_effect",
            {
                "tests/extended.py": (
                    "from .plain_values import CASES\nfrom .extension import COUNT\n"
                ),
                "tests/extension.py": (
                    "from .plain_values import CASES\n"
                    "from .populate import add_cases\n"
                    "COUNT = add_cases(CASES)\n"
                ),
            },
            (
                "import pytest\nfrom .extended import CASES\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "package_init_side_effect",
            {
                "tests/case_pkg/values.py": "CASES = [1, 2]\n",
                "tests/case_pkg/__init__.py": (
                    "from .values import CASES\n"
                    "from ..populate import add_cases\n"
                    "add_cases(CASES)\n"
                ),
            },
            (
                "import pytest\nfrom .case_pkg.values import CASES\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        # Positive controls for aliased pytest imports in conftest & pure append.
        (
            "pure_alias_conftest",
            {
                "tests/conftest.py": (
                    "import pytest as pt\n@pt.fixture(params=[1])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            True,
            False,
        ),
        (
            "pure_from_import_fixture_conftest",
            {
                "tests/conftest.py": (
                    "from pytest import fixture as make_fixture\n"
                    "@make_fixture(params=[1])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            True,
            False,
        ),
        (
            "aliased_from_import_fixture_conftest_marked",
            {
                "tests/conftest.py": (
                    "from pytest import fixture as make_fixture, param, mark\n"
                    "@make_fixture(params=[param(1, marks=mark.synthesis)])\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            "def test_local(named):\n    assert named == 1\n",
            TEST,
            False,
            True,
        ),
        # Extra adversarial closure cases (sibling mutation, lazy helper import,
        # decorator side effect, conftest import/class mutation, host mutating
        # conftest params list, metaclass/__init_subclass__).
        (
            "sibling_module_mutates_plain_list",
            {
                "tests/sneaky.py": (
                    "from .plain_values import CASES\n"
                    "from .populate import add_cases\n"
                    "UNUSED = add_cases(CASES)\n"
                )
            },
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "from .sneaky import UNUSED\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "host_helper_lazy_import_marked",
            {},
            (
                "import pytest\n"
                "def _cases():\n"
                "    from .marked_values import CASES\n"
                "    return CASES\n"
                "@pytest.mark.parametrize('v', _cases())\n"
                "def test_local(v):\n    assert v == 1\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "host_skipif_decorator_mutates_cases",
            {},
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "from .populate import add_cases\n"
                "@pytest.mark.skipif(not add_cases(CASES), reason='x')\n"
                "@pytest.mark.parametrize('v', CASES)\n"
                "def test_local(v):\n    assert isinstance(v, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "host_mutates_conftest_params_list",
            {
                "tests/conftest.py": (
                    "import pytest\nfrom .plain_values import CASES\n"
                    "@pytest.fixture(params=CASES)\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            (
                "from .plain_values import CASES\n"
                "from .marked_values import CASES as MARKED\n"
                "CASES.extend(MARKED)\n"
                "def test_local(named):\n    assert isinstance(named, int)\n"
            ),
            TEST,
            False,
            False,
        ),
        (
            "host_mutates_local_fixture_params_list",
            {},
            (
                "import pytest\nfrom .plain_values import CASES\n"
                "from .marked_values import CASES as MARKED\n"
                "CASES.extend(MARKED)\n"
                "@pytest.fixture(params=CASES)\n"
                "def named(request):\n    return request.param\n"
                "def test_local(named):\n    assert isinstance(named, int)\n"
            ),
            TEST,
            False,
            True,
        ),
        (
            "conftest_class_mutates_params_list",
            {
                "tests/conftest.py": (
                    "import pytest\nfrom .plain_values import CASES\n"
                    "class _Init:\n"
                    "    CASES.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
                    "@pytest.fixture(params=CASES)\n"
                    "def named(request):\n    return request.param\n"
                )
            },
            "def test_local(named):\n    assert isinstance(named, int)\n",
            TEST,
            False,
            True,
        ),
        (
            "host_init_subclass_refused",
            {},
            (
                "class Base:\n"
                "    def __init_subclass__(cls):\n        pass\n"
                "class TestGroup(Base):\n"
                "    def test_local(self):\n        assert True\n"
            ),
            TEST,
            False,
            False,
        ),
    ],
)
def test_closed_world_host_guard_and_collection(
    main: Main,
    case_id: str,
    extra: dict[str, str],
    source: str,
    baseline: str,
    expected_allow: bool,
    expect_synthesis: bool,
) -> None:
    """Fixture names, hooks, configs, scopes, and closures match real pytest collection."""
    common = {
        "pytest.ini": "[pytest]\nmarkers =\n    synthesis: synthesis selection\n",
        "tests/__init__.py": "",
        "tests/plain_values.py": "CASES = [1, 2]\n",
        "tests/marked_values.py": (
            "import pytest\nCASES = [pytest.param(1, marks=pytest.mark.synthesis)]\n"
        ),
        "tests/marked_fixture.py": (
            "import pytest\n"
            "@pytest.fixture(name='named', "
            "params=[pytest.param(1, marks=pytest.mark.synthesis)])\n"
            "def named_fixture(request):\n    return request.param\n"
        ),
        "tests/populate.py": (
            "import pytest\ndef add_cases(cases):\n"
            "    cases.append(pytest.param(3, marks=pytest.mark.synthesis))\n"
            "    return len(cases)\n"
        ),
        "tests/test_host.py": baseline,
    }
    files: Files = {**common, **extra}
    # If pyproject.toml is provided with empty pytest.ini, remove pytest.ini so
    # pytest reads pyproject.toml cleanly.
    if files.get("pytest.ini") == "":
        files.pop("pytest.ini")
    main.commit(f"Setup {case_id}", files)
    main.push()
    main.commit(MARKED, {"tests/test_host.py": source})
    marked_nodes = _collect_markers(main.root, "tests/test_host.py", "synthesis")
    assert bool(marked_nodes) is expect_synthesis, (case_id, marked_nodes)
    assert guard.host_test(main.root, "tests/test_host.py", "HEAD") is expected_allow
    assert main.check() == (0 if expected_allow else 1)


def test_host_test_is_named_nowhere_else(main: Main) -> None:
    """Another file could import it or select it for a job of its own."""
    main.commit("Use the test", {"scripts/run.sh": "pytest tests/test_host.py\n"})
    main.push()
    main.commit(MARKED, {"tests/test_host.py": TEST + "\n"})
    assert main.check() == 1
    main.commit("Remove the use", {"scripts/run.sh": "true\n"})
    main.push()
    main.commit(MARKED, {"tests/test_host.py": TEST})
    assert main.check() == 0


def test_host_tests_of_this_repository() -> None:
    """Each listed file keeps to the rules, so a marked push can change it."""
    listed = sorted(guard.HOST_TESTS)
    refused = [path for path in listed if not guard.host_test(ROOT, path, "HEAD")]
    assert not refused, (
        "Another file names these tests, or they break a rule of host_code. "
        f"Take them off HOST_TESTS in tests/ci_landing_guard.py: {refused}"
    )
    # A marked push may delete a listed file, but cannot change the list.
    assert sum((ROOT / path).is_file() for path in listed) > len(listed) / 2
    runners = ("arch_compliance", "run_cocotb", "run_formal", "run_yosys", "testrig")
    for name in runners:
        assert (ROOT / f"tests/test_{name}.py").is_file()
        assert f"tests/test_{name}.py" not in guard.HOST_TESTS


def test_documentation_types_of_this_repository() -> None:
    """The listed types cover every file of the documentation directories."""
    listing = git(ROOT, "ls-files", "-s", "--", *guard.DOCUMENTATION)
    files = [line.partition("\t")[::2] for line in listing.splitlines()]
    assert len(files) > 100
    refused = [
        path
        for description, path in files
        if not description.startswith("100644 ") or not guard.documentation(path)
    ]
    assert refused == []
    for name in ("run.py", "run.sh", "top.sv", "Makefile", "run", "page.html"):
        for directory in guard.DOCUMENTATION:
            assert not guard.documentation(directory + name), directory + name


# ---------------------------------------------------------------------------
# The commits
# ---------------------------------------------------------------------------


def test_unmarked_commit_inside_a_push_is_no_boundary(main: Main) -> None:
    """The run of the marked push that brought it never simulated it."""
    main.commit("Add a clock", RTL)
    main.commit(MARKED, TEXT)
    assert main.check() == 1
    for text in ("again", "once more"):
        main.commit(MARKED, {"README.md": f"# Changed {text}\n"})
        assert main.check() == 1
    # Only a push without the marker simulates the change.
    main.commit("Describe the clock", {"README.md": "# Clock\n"})
    main.push()
    main.commit(MARKED, TEXT)
    assert main.check() == 0


def test_change_that_a_later_commit_takes_back(
    main: Main, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pushed tree differs only in the README, but its history does not."""
    added = main.commit("Add a clock", RTL)
    removed = main.commit("Remove it", {CLOCK: None})
    main.commit(MARKED, TEXT)
    assert not guard.protected_changes(main.root, main.tip, "HEAD")
    assert main.check() == 1
    lines = capsys.readouterr().out.splitlines()[1:]
    assert lines == [f"{added[:10]} {CLOCK}", f"{removed[:10]} {CLOCK}"]


def test_change_that_a_side_branch_takes_back(main: Main) -> None:
    """The merge commit shows no trace of the change."""
    main.merge(MARKED, RTL, {CLOCK: None}, TEXT)
    assert not guard.protected_changes(main.root, main.tip, "HEAD")
    assert main.check() == 1


@pytest.mark.parametrize(
    "files,result",
    [([TEXT], 0), ([TEXT, {"docs/more.txt": "more\n"}], 0), ([TEXT, RTL], 1)],
)
def test_merged_branch(
    main: Main, files: list[dict[str, str | None]], result: int
) -> None:
    """A landing is a merge commit, and each commit of its branch counts."""
    main.merge(MARKED, *files)
    assert main.check() == result


def test_branch_that_contains_an_older_main(main: Main) -> None:
    """A landing of others between the branch's commits is not this push's."""
    git(main.root, "checkout", "-q", "-b", "feature")
    main.commit("Explain the caches", TEXT)
    git(main.root, "checkout", "-q", "main")
    main.commit("Add a clock", RTL)
    main.push()
    git(main.root, "checkout", "-q", "feature")
    git(main.root, "merge", "-q", "-m", "Merge main", "main")
    git(main.root, "checkout", "-q", "main")
    git(main.root, "merge", "-q", "--no-ff", "-m", MARKED, "feature")
    assert main.check() == 0


def test_change_made_by_the_merge_itself(main: Main) -> None:
    """Neither branch has the file that the merge commit adds."""
    main.merge(MARKED, TEXT)
    (main.root / CLOCK).write_text("module clock; endmodule\n")
    git(main.root, "add", "-A")
    git(main.root, "commit", "-q", "--amend", "--no-edit")
    assert main.check() == 1


# ---------------------------------------------------------------------------
# The pushes
# ---------------------------------------------------------------------------


def test_marked_push_covers_the_marked_ones_before_it(main: Main) -> None:
    """Its run may have replaced theirs before they started."""
    main.commit(MARKED, RTL)
    assert main.check() == 1
    main.commit(MARKED, TEXT)
    assert main.check() == 1
    # The run of a push without the marker simulates its own files.
    main.commit("Add a reset", {"hw/rtl/reset.sv": "module reset; endmodule\n"})
    main.push()
    main.commit(MARKED.upper(), {"README.md": "# Changed again\n"})
    assert main.check() == 0


@pytest.mark.parametrize("skip", guard.SKIPPED)
@pytest.mark.parametrize("place", ["last", "inner"])
def test_push_without_a_run_is_covered(
    main: Main, capsys: pytest.CaptureFixture[str], skip: str, place: str
) -> None:
    """An annotation in any commit of a push can keep GitHub from starting a run."""
    skipped = main.commit(f"Add a clock\n\n{skip.upper()}", RTL)
    if place == "inner":
        # The message of the pushed commit shows nothing.
        main.commit("Describe the clock", {"hw/README.md": "# Clock\n"})
    end = main.head()
    main.push(ran=False)
    for text in ("changed", "changed again"):
        main.commit(MARKED, {"docs/guide.txt": f"{text}\n"})
        assert main.check() == 1
        output = capsys.readouterr().out
        assert f"{skipped[:10]} {CLOCK}" in output
        reason = f"GitHub lists no CI run for it ({skipped[:10]} contains {skip})"
        assert f"Also checking the push that ended at {end[:10]}: {reason}" in output
    # The run of a later push without the marker covers the change.
    main.commit("Describe the core", TEXT)
    main.push()
    main.commit(MARKED, {"docs/guide.txt": "guide\n"})
    assert main.check() == 0


def test_push_without_a_run_can_change_documentation(main: Main) -> None:
    """Its files keep to the same rules as those of a marked push."""
    main.commit("Correct the guide [skip ci]", TEXT)
    main.push(ran=False)
    main.commit(MARKED, {"docs/guide.txt": "changed\n"})
    assert main.check() == 0


def test_push_that_started_no_run_without_a_reason(
    main: Main, capsys: pytest.CaptureFixture[str]
) -> None:
    """A workflow made it with the repository's token, or CI was disabled."""
    main.commit("Update the clock", RTL)
    main.push(ran=False)
    main.commit(MARKED, TEXT)
    assert main.check() == 1
    assert "(no commit message explains it)" in capsys.readouterr().out


def test_list_of_runs_decides_and_not_the_messages(main: Main) -> None:
    """GitHub does start a run for most pushes with an annotation inside them."""
    main.commit("Add a clock [skip ci]", RTL)
    main.commit("Describe the clock", TEXT)
    main.push()
    main.commit(MARKED, {"docs/guide.txt": "changed\n"})
    assert main.check() == 0


def test_push_that_github_does_not_list(
    main: Main, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commits of a marked push are unknown without its starting point."""
    main.commit(MARKED, TEXT)
    assert main.check() == 0
    main.pushes.clear()
    main.commit(MARKED, {"README.md": "# Changed again\n"})
    assert main.check() == 1
    assert "lists no single push to main that ends at" in capsys.readouterr().out


@pytest.mark.parametrize("before", ["0" * 40, "1" * 40, "", "topic"])
def test_unknown_starting_point_fails(
    main: Main, capsys: pytest.CaptureFixture[str], before: str
) -> None:
    """A lost commit or a rewritten history cannot be checked."""
    git(main.root, "checkout", "-q", "-b", "topic")
    main.commit("Leave main", {"docs/topic.txt": "topic\n"})
    git(main.root, "checkout", "-q", "main")
    main.commit(MARKED, TEXT)
    arguments = ["--head", "HEAD", "--root", str(main.root), "--before"]
    assert guard.main([*arguments, before]) == 1
    assert capsys.readouterr().out.startswith("::error::")
    assert guard.main([*arguments, main.tip]) == 0


def test_history_that_starts_with_a_marked_push_fails(main: Main) -> None:
    """A shallow checkout could end before the last push that ran."""
    git(main.root, "commit", "-q", "--amend", "-m", MARKED)
    main.tip = "0" * 40
    main.push()
    main.commit(MARKED, TEXT)
    assert main.check() == 1


PUSHES = [
    {"before": "b", "after": "c"},
    {"before": "a", "after": "b"},
    # Main went back to a commit, so two pushes ended there.
    {"before": "d", "after": "a"},
    {"before": "z", "after": "d"},
    {"before": "y", "after": "a"},
]


def run_node(number: int, commit: str, event: str = "push") -> dict[str, Any]:
    """Describe a run without jobs as GitHub lists it."""
    suite = {
        "commit": {"oid": commit, "message": "Add"},
        "checkRuns": {"totalCount": 0, "nodes": []},
    }
    fields = {"databaseId": number, "runNumber": number, "event": event}
    return {**fields, "checkSuite": suite}


def fake_tool(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    pushes: str,
    runs: str,
    status: int = 0,
) -> None:
    """Let gh print one answer for the pushes and another one for the runs."""
    (directory / "pushes").write_text(pushes)
    (directory / "runs").write_text(runs)
    tool = directory / "gh"
    tool.write_text(
        f'#!/bin/sh\necho "$@" > {directory}/call\n'
        f"[ $2 = graphql ] && cat {directory}/runs || cat {directory}/pushes\n"
        f"exit {status}\n"
    )
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")


def listed_runs(*nodes: dict[str, Any]) -> str:
    """Return GitHub's answer with a list of runs."""
    return json.dumps({"data": {"resource": {"runs": {"nodes": list(nodes)}}}})


def test_lists_of_pushes_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit with two pushes has no single start, so the check would fail."""
    runs = listed_runs(run_node(3, "c"), run_node(2, "b", "workflow_dispatch"))
    fake_tool(tmp_path, monkeypatch, json.dumps(PUSHES), runs)
    assert guard.pushes(tmp_path) == {"c": "b", "b": "a", "d": "z"}
    assert "/activity?ref=refs/heads/main" in (tmp_path / "call").read_text()
    # A run that a person starts by hand does not test a push.
    assert guard.started(tmp_path) == {"c"}


@pytest.mark.parametrize(
    "answer,status",
    [("[]", 1), ("", 0), ("{}", 0), ('[{"after": "a"}]', 0), ("null", 0)],
)
def test_wrong_answer_stops_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, status: int
) -> None:
    """Neither list can be replaced by a guess."""
    fake_tool(tmp_path, monkeypatch, answer, answer, status)
    with pytest.raises(guard.GuardError):
        guard.pushes(tmp_path)
    with pytest.raises(guard.GuardError):
        guard.started(tmp_path)


def test_missing_tool_stops_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner image could lose the GitHub command."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(guard.GuardError):
        guard.pushes(tmp_path)
    with pytest.raises(guard.GuardError):
        guard.started(tmp_path)


def test_ambiguous_run_list_and_graphql_errors_stop_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate workflow run database IDs and GraphQL errors with rc 0 fail closed."""
    dup_a = run_node(100, "a" * 40)
    dup_b = {**run_node(101, "b" * 40), "databaseId": dup_a["databaseId"]}
    fake_tool(tmp_path, monkeypatch, "[]", listed_runs(dup_a, dup_b))
    with pytest.raises(guard.GuardError):
        guard.started(tmp_path)
    partial_error = json.dumps(
        {
            "data": {"resource": {"runs": {"nodes": [run_node(100, "a" * 40)]}}},
            "errors": [{"message": "partial data"}],
        }
    )
    fake_tool(tmp_path, monkeypatch, "[]", partial_error)
    with pytest.raises(guard.GuardError):
        guard.started(tmp_path)


def test_check_asks_github_for_both_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a run of an unmarked push in the list, no push is a boundary."""
    monkeypatch.setattr(guard, "HOST_TESTS", frozenset())
    main = Main(tmp_path / "checkout")
    first = main.tip
    main.commit("Add a clock", RTL)
    main.push()
    clock = main.tip
    main.commit(MARKED, TEXT)
    main.push()
    pushes = json.dumps([{"before": b, "after": a} for a, b in main.pushes.items()])
    arguments = ["--before", clock, "--head", main.tip, "--root", str(main.root)]
    for nodes, status, text in (
        ([run_node(1, first), run_node(2, clock)], 0, "No protected file changed"),
        ([run_node(1, first), run_node(2, clock, "workflow_dispatch")], 1, CLOCK),
        ([run_node(1, first)], 1, CLOCK),
        ([run_node(9, "1" * 40)], 1, "is not a first-parent ancestor"),
    ):
        fake_tool(tmp_path, monkeypatch, pushes, listed_runs(*nodes))
        assert guard.main(arguments) == status
        assert text in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The workflow
# ---------------------------------------------------------------------------


def test_workflow_guards_marked_pushes() -> None:
    """One condition selects the group, the settings and the check."""
    ci = workflow()
    marked = (
        "github.event_name == 'push' && "
        f"contains(github.event.head_commit.message, '{guard.MARKER}')"
    )
    group = " ".join(ci["concurrency"]["group"].split())
    assert f"${{{{ {marked} && '-no-rtl' || '' }}}}" in group
    assert group.count(guard.MARKER) == 1
    assert ci["env"]["FROST_REUSE_NO_RTL"] == f"${{{{ {marked} }}}}"

    gate, job = ci["jobs"]["gate"], ci["jobs"]["check-no-rtl"]
    assert gate["outputs"]["no_rtl"] == "${{ steps.select.outputs.no_rtl }}"
    assert job["needs"] == "gate"
    assert job["if"] == "${{ needs.gate.outputs.no_rtl == 'true' }}"
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "checks": "read",
    }
    checkout, step = job["steps"]
    # The last push that ran can be any number of commits back.
    assert checkout["with"] == {"fetch-depth": 0}
    assert step["env"] == {
        "BEFORE": "${{ github.event.before }}",
        "GH_TOKEN": "${{ github.token }}",
    }
    assert step["run"] == (
        'python3 tests/ci_landing_guard.py --before "$BEFORE" --head "$GITHUB_SHA"'
    )
    for part in (job, *job["steps"]):
        assert "continue-on-error" not in part
    # A push replaces only a waiting run of its own group.
    assert ci["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' }}"
    )
