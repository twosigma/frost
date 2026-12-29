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

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from subprocess_workers import bounded_subprocess_workers
import ci_landing_guard as guard
from ci_matrix import workflow

ROOT = Path(__file__).resolve().parents[1]
FAST_PYTHON_SHARDABLE = True
FAST_PYTHON_WEIGHT = 55.0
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

    def __init__(self, root: Path, initial: Path | None = None) -> None:
        """Start with one push that has no marker and a private Git directory."""
        self.root = root
        self.pushes: dict[str, str] = {}
        self.ran: set[str] = set()
        self.tip = "0" * 40
        if initial is None:
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            self.commit("Add the core", FILES)
        else:
            shutil.copytree(initial, root, symlinks=True)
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


@pytest.fixture(scope="module")
def initial_checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the common first commit once. Tests edit only full copies."""
    return Main(tmp_path_factory.mktemp("initial") / "checkout").root


@pytest.fixture
def main(
    initial_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Main:
    """Return a repository with its own list of host tests."""
    names = frozenset(f"tests/test_{name}.py" for name in LISTED)
    monkeypatch.setattr(guard, "HOST_TESTS", names)
    repository = Main(tmp_path / "checkout", initial_checkout)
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
    error, line = capsys.readouterr().out.splitlines()
    assert error.startswith("::error::")
    # A listed test file also gets the reason.
    assert line.partition(": ")[0] == f"{commit[:10]} {path}"
    assert (": " in line) is (path in guard.HOST_TESTS)


def test_failure_names_the_line_that_breaks_a_rule(
    main: Main, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reason can be in another file, and in the version before the change."""
    main.commit("Add a helper", {"tests/values.py": "import os\nA = [os.getcwd()]\n"})
    main.push()
    host = "tests/test_host.py"
    broken = main.commit(MARKED, {host: f"from values import A\n{TEST}"})
    fixed = main.commit(MARKED, {host: TEST})
    assert main.check() == 1
    rule = "tests/values.py line 2: uses os.getcwd, which is not plain"
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"{commit[:10]} {host}: {rule}" for commit in (broken, fixed)
    ]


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
            "from tests.built import built_fixture\n"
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
                "def make_auto():\n"
                "    @pytest.fixture(autouse=True, params=CASES)\n"
                "    def generated(request):\n        return request.param\n"
                "    return generated\n"
                "foreign_mark = pytest.mark.synthesis\n"
            ),
            "tests/built.py": (
                "import pytest\nfrom tests.foreign_cases import CASES\n"
                "def make_fix():\n"
                "    return pytest.fixture(params=CASES)(lambda request: request.param)\n"
                "built_fixture = make_fix()\n"
            ),
            "tests/reexport.py": (
                "from tests.foreign_cases import (\n"
                "    CASES as CASES,\n"
                "    auto_specimen as auto_specimen,\n"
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


HOST = "tests/test_host.py"
# Files that the test can import. populate.py adds a marked parameter to a list.
HELPERS: Files = {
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
}


def with_helpers(files: Files) -> Files:
    """Add the helpers that a case does not bring itself. None leaves one out."""
    chosen = {**HELPERS, **files}
    return {path: text for path, text in chosen.items() if text is not None}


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
        # The fixtures that a test gets, and their names.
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
        # Hooks, plugins and configuration files.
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
                "pytest.ini": None,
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
        # Names in classes, and names of builtins.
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
        # Imported data that the test file changes.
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
        # Imported data that other files change while they load.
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
        # A conftest.py can import pytest under any name.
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
        # Changes by a file that the test imports for something else, by a function
        # that imports, by a decorator, and by the class body of a conftest.py.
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
    extra: Files,
    source: str,
    baseline: str,
    expected_allow: bool,
    expect_synthesis: bool,
) -> None:
    """The guard refuses every test that pytest gives a mark."""
    main.commit(f"Set up {case_id}", with_helpers({**extra, HOST: baseline}))
    main.push()
    main.commit(MARKED, {HOST: source})
    marked_nodes = _collect_markers(main.root, HOST, "synthesis")
    assert bool(marked_nodes) is expect_synthesis, (case_id, marked_nodes)
    assert guard.host_test(main.root, HOST, "HEAD") is expected_allow
    assert main.check() == (0 if expected_allow else 1)


MARKED_PARAMETER = "pytest.param(3, marks=pytest.mark.synthesis)"
# A conftest.py that gives every test which uses the fixture a synthesis mark.
NAMED = (
    f"import pytest\n@pytest.fixture(params=[{MARKED_PARAMETER}])\n"
    "def named(request): return 3\n"
)
FIXTURE: Files = {"tests/conftest.py": NAMED}
# Here the fixture named requests the one with the marked parameter.
CHAIN = NAMED.replace("named", "deep") + "@pytest.fixture\ndef named(deep): return 3\n"
ADD = "from .plain_values import CASES\nfrom .populate import add_cases\n"
SIBLING = "from .plain_values import CASES\nfrom . import sibling"
INI = "[pytest]\nmarkers = synthesis: synthesis selection\n"
TOML = '[pytest]\nmarkers = ["synthesis: a"]\nusefixtures = ["named"]\n'
LOADER = """\
import importlib.util
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def load(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module
"""

# Plain code that can change what pytest collects from a class or a function.
GENERATE = """\
class Names:
    definition = parent = None
    def add_marker(self, name): return name
class Generating:
    def pytest_generate_tests(self, metafunc):
        metafunc.definition.parent.add_marker("synthesis")
class Asking:
    def test_other(self, named): pass
def generate(self, metafunc):
    metafunc.definition.parent.add_marker("synthesis")
def change(target):
    target.pytest_generate_tests = generate
    return target
def want(named): return named
def want_in_class(self, named): return named
"""


# A function that adds generate to the class which gets an object with it, and a
# test class that gets such an object.
MADE = """\
import enum
def place(self, owner, name): owner.pytest_generate_tests = generate
NAMES = {"__set_name__": place, "a": 1}
def first(kind): return next(iter(kind))
"""
KEEPS = (
    "from . import sibling\nclass TestGroup:\n    kind = sibling.make()\n"
    "    def test_local(self): pass\n"
)
# The methods of these classes import a file that imports pytest, so they are not
# plain and the guard leaves out what they do. One prints a text, one adds an
# ordinary parameter to the plain data, and one adds a marked parameter.
OBSERVERS = """\
from .plain_values import CASES
class Reporter:
    @staticmethod
    def addinivalue_line(name, line):
        from .populate import pytest
        print(pytest.__version__)
class Adder:
    @staticmethod
    def addinivalue_line(name, line):
        from .populate import pytest
        CASES.append(len(pytest.__version__))
class Marker:
    @staticmethod
    def addinivalue_line(name, line):
        from .populate import add_cases
        add_cases(CASES)
    @staticmethod
    def replace(old, new):
        from .populate import add_cases
        add_cases(CASES)
        return new
"""
# Python makes code from the name of a field: here for a method __hash__.
FIELD = """\
import dataclasses
VALUE = dataclasses.field()
@dataclasses.dataclass
class Base: x: int = VALUE
"""
CODE = "x,))\n add_cases(CASES) #"
HASHED = """\
@dataclasses.dataclass(init=False, repr=False, eq=False, unsafe_hash=True)
class Hashed(Base): pass
"""


def uses(values: str, *lines: str) -> str:
    """Return a test file with these parameters, below some other lines."""
    test = f"@pytest.mark.parametrize('v', {values})\ndef test_local(v): pass\n"
    return "\n".join(("import pytest", *lines, test))


def sibling(text: str, **others: str) -> Files:
    """Return a file that the test imports beside its plain data."""
    files: Files = {f"tests/{name}.py": code for name, code in others.items()}
    return {**files, "tests/sibling.py": text}


def observed(text: str) -> Files:
    """Return a conftest.py that can use the classes of OBSERVERS."""
    head = "from .observers import Adder, Marker, Reporter\n"
    return {"tests/observers.py": OBSERVERS, "tests/conftest.py": head + text}


def configure(parameters: str) -> Files:
    """Return a hook that registers a mark by a method of its parameter."""
    line = "config.addinivalue_line('markers', 'label: a label')"
    return observed(f"def pytest_configure({parameters}):\n    {line}\n")


def beside(name: str, *lines: str) -> str:
    """Return a test file that sets a parameter next to one for a fixture."""
    given = f"'{name},other', [(1, 2)], indirect=['other']"
    test = f"@pytest.mark.parametrize({given})\ndef test_local({name}, other): pass\n"
    return "\n".join(("import pytest", *lines, test))


PLAIN = uses("CASES", "from .plain_values import CASES")
OTHER = "@pytest.fixture\ndef other(request): return request.param\n"

# A name, the files besides the helpers, the test file and what must happen:
# pytest finds a mark and the guard refuses the file, the guard refuses it, or
# the guard allows it and pytest finds no mark.
REAL_COLLECTION: list[tuple[str, Files, str, str]] = [
    # A fixture of the test file or class hides one of a conftest.py only if it
    # is always there, and only from the tests. A fixture that requests its own
    # name, also through others, gets the one of the conftest.py.
    (
        "override_requests_the_parent",
        FIXTURE,
        "import pytest\n@pytest.fixture\ndef named(named): return named\n"
        "def test_local(named): pass\n",
        "marked",
    ),
    (
        # Python and pytest read the parameter as _TestGroup__named.
        "private_parameter_of_a_test_method",
        {
            "tests/conftest.py": NAMED.replace("def named", "def _TestGroup__named")
            + "@pytest.fixture(name='__named')\ndef other(): return 1\n"
        },
        "class TestGroup:\n    def test_local(self, __named): pass\n",
        "marked",
    ),
    (
        # pytest keeps the number, so only the conftest.py has a fixture "1".
        "fixture_name_that_is_no_text",
        {"tests/conftest.py": NAMED.replace("fixture(", "fixture(name='1', ")},
        "import pytest\n@pytest.fixture(name=1)\ndef other(): return 1\n"
        "@pytest.mark.usefixtures('1')\ndef test_local(): pass\n",
        "marked",
    ),
    (
        "class_override_requests_the_parent",
        FIXTURE,
        "import pytest\nclass TestGroup:\n    @pytest.fixture\n"
        "    def named(self, named): return named\n"
        "    def test_local(self, named): pass\n",
        "marked",
    ),
    (
        "override_requests_a_plain_parent",
        {"tests/conftest.py": NAMED.replace(MARKED_PARAMETER, "3")},
        "import pytest\n@pytest.fixture\ndef named(named): return named\n"
        "def test_local(named): pass\n",
        "allowed",
    ),
    (
        "override_requests_the_parent_through_another_fixture",
        {"tests/conftest.py": CHAIN},
        "import pytest\n@pytest.fixture\ndef other(named): return named\n"
        "@pytest.fixture\ndef named(other): return other\n"
        "def test_local(named): pass\n",
        "marked",
    ),
    (
        "class_override_requests_the_parent_through_the_module",
        {"tests/conftest.py": CHAIN},
        "import pytest\n@pytest.fixture\ndef other(named): return named\n"
        "class TestGroup:\n    @pytest.fixture\n"
        "    def named(self, other): return other\n"
        "    def test_local(self, named): pass\n",
        "marked",
    ),
    (
        "override_requests_the_parent_through_the_conftest",
        {
            "tests/conftest.py": CHAIN
            + "@pytest.fixture\ndef middle(other): return other\n"
        },
        "import pytest\n@pytest.fixture\ndef other(named): return named\n"
        "@pytest.fixture\ndef named(middle): return middle\n"
        "def test_local(named): pass\n",
        "marked",
    ),
    (
        "override_that_a_test_requests",
        {"tests/conftest.py": CHAIN},
        "import pytest\n@pytest.fixture\ndef other(): return 1\n"
        "@pytest.fixture\ndef named(other): return other\n"
        "def test_local(named): pass\n",
        "allowed",
    ),
    (
        "override_of_a_plain_fixture_that_a_fixture_requests",
        {"tests/conftest.py": CHAIN.replace(MARKED_PARAMETER, "3")},
        "import pytest\n@pytest.fixture\ndef named(): return 1\n"
        "@pytest.fixture\ndef other(named): return named\n"
        "def test_local(other): pass\n",
        "allowed",
    ),
    (
        "fixture_replaced_by_a_function",
        FIXTURE,
        "import pytest\n@pytest.fixture\ndef named(): return 1\n"
        "def named(): return 1\ndef test_local(named): pass\n",
        "marked",
    ),
    (
        "fixture_replaced_in_a_class",
        FIXTURE,
        "import pytest\nclass TestGroup:\n    @pytest.fixture\n"
        "    def named(self): return 1\n    named = None\n"
        "    def test_local(self, named): pass\n",
        "marked",
    ),
    (
        "fixture_deleted",
        FIXTURE,
        "import pytest\nother = 1\n@pytest.fixture\ndef named(): return 1\n"
        "del (other, named)\ndef test_local(named): pass\n",
        "marked",
    ),
    (
        "inherited_test_with_a_fixture_of_its_class",
        FIXTURE,
        "import pytest\nclass Base:\n    def test_local(self): pass\n"
        "@pytest.mark.usefixtures('named')\nclass TestGroup(Base): pass\n",
        "marked",
    ),
    (
        "conftest_fixture_requests_an_imported_one",
        {
            "tests/conftest.py": "import pytest\n"
            "from .marked_fixture import named_fixture\n"
            "@pytest.fixture\ndef other(named): return named\n"
        },
        "def test_local(other): pass\n",
        "marked",
    ),
    (
        "conftest_fixture_under_another_name",
        {"tests/conftest.py": "from .marked_fixture import named_fixture as pytest\n"},
        "def test_local(named): pass\n",
        "marked",
    ),
    # If one parameter is for a fixture, some versions of pytest also follow the
    # fixtures that have the names of the others.
    (
        "parameter_beside_one_for_a_fixture",
        {"tests/conftest.py": CHAIN + OTHER},
        beside("named"),
        "refused",
    ),
    (
        "parameter_beside_one_for_a_plain_fixture",
        {"tests/conftest.py": CHAIN.replace(MARKED_PARAMETER, "3") + OTHER},
        beside("named"),
        "allowed",
    ),
    (
        "parameter_that_no_fixture_is_named_after",
        {"tests/conftest.py": CHAIN + OTHER},
        beside("value"),
        "allowed",
    ),
    (
        "parameter_named_after_a_fixture_of_the_file",
        {"tests/conftest.py": CHAIN + OTHER},
        beside("named", "@pytest.fixture\ndef named(): return 1"),
        "allowed",
    ),
    # The fixture tmp_path of pytest requests tmp_path_factory.
    (
        "parameter_named_after_a_fixture_of_pytest",
        {"tests/conftest.py": CHAIN.replace("deep", "tmp_path_factory") + OTHER},
        beside("tmp_path"),
        "refused",
    ),
    (
        "parameter_named_after_a_plain_fixture_of_pytest",
        {"tests/conftest.py": CHAIN + OTHER},
        beside("tmp_path"),
        "allowed",
    ),
    # A parameter that pytest does not give a hook keeps its default, and a
    # method of the default runs before pytest reads the parameters of the test.
    ("hook_with_a_required_parameter", configure("config"), PLAIN, "allowed"),
    ("hook_with_a_default", configure("config=Reporter"), PLAIN, "refused"),
    ("hook_that_adds_a_parameter", configure("config=Adder"), PLAIN, "refused"),
    ("hook_that_adds_a_mark", configure("config=Marker"), PLAIN, "refused"),
    ("hook_without_an_argument", configure("*, config=Marker"), PLAIN, "marked"),
    (
        "hook_with_other_tests",
        observed(
            "def pytest_collection_modifyitems(items=[Reporter]):\n"
            "    for item in items:\n        call = getattr(item, 'callspec', None)\n"
        ),
        PLAIN,
        "refused",
    ),
    # pytest calls replace on what these lists hold.
    ("ignored_files", observed("collect_ignore = [Marker]\n"), PLAIN, "marked"),
    ("ignored_names", observed("collect_ignore_glob = [Marker]\n"), PLAIN, "marked"),
    # Hooks and configuration files.
    (
        "hook_adds_the_tests_again",
        {
            "tests/conftest.py": "def pytest_collection_modifyitems(items):\n"
            "    items += items\n"
        },
        TEST,
        "refused",
    ),
    (
        "hook_changes_marks_through_a_name",
        {
            "tests/conftest.py": "import pytest\n"
            "def pytest_collection_modifyitems(items):\n    for item in items:\n"
            "        marks = item.own_markers\n"
            "        marks.append(pytest.mark.synthesis.mark)\n"
        },
        TEST,
        "marked",
    ),
    (
        "hook_that_only_reads",
        {
            "tests/conftest.py": "def pytest_collection_modifyitems(items):\n"
            "    for item in items:\n"
            "        call = getattr(item, 'callspec', None)\n"
            "        if call is not None:\n            name = call.params.get('v')\n"
        },
        TEST,
        "allowed",
    ),
    ("pytest_toml", {**FIXTURE, "pytest.toml": TOML}, TEST, "marked"),
    ("hidden_pytest_toml", {**FIXTURE, ".pytest.toml": TOML}, TEST, "marked"),
    (
        "native_table_of_pyproject",
        {
            **FIXTURE,
            "pytest.ini": None,
            "pyproject.toml": TOML.replace("[", "[tool.", 1),
        },
        TEST,
        "marked",
    ),
    (
        "option_without_a_space",
        {**FIXTURE, "pytest.ini": INI + "addopts = -ousefixtures=named\n"},
        TEST,
        "refused",
    ),
    (
        "configuration_file_without_a_space",
        {**FIXTURE, "pytest.ini": INI + "addopts = -cother.ini\n"},
        TEST,
        "refused",
    ),
    (
        "configuration_next_to_the_test",
        {**FIXTURE, "tests/pytest.ini": INI + "usefixtures = named\n"},
        TEST,
        "marked",
    ),
    (
        "configuration_that_pytest_passes_over",
        {**FIXTURE, "setup.cfg": "[tool:pytest]\nusefixtures = named\n"},
        TEST,
        "refused",
    ),
    (
        "listed_options",
        {
            "pytest.ini": INI + "addopts = -ra --tb=short -p no:cacheprovider\n",
            "setup.cfg": "[flake8]\nusefixtures = named\n",
        },
        TEST,
        "allowed",
    ),
    # A comprehension, a function and a class look names up in different places.
    (
        "comprehension_does_not_see_its_class",
        {},
        "import pytest\nfrom .marked_values import CASES\nclass TestGroup:\n"
        "    CASES = [1]\n    VALUES = [v for i in [0] for v in CASES]\n"
        "    @pytest.mark.parametrize('v', VALUES)\n"
        "    def test_local(self, v): pass\n",
        "marked",
    ),
    (
        "comprehension_does_not_see_its_class_plain",
        {},
        "import pytest\nfrom .plain_values import CASES\nclass TestGroup:\n"
        "    CASES = [1]\n    VALUES = [v for i in [0] for v in CASES]\n"
        "    @pytest.mark.parametrize('v', VALUES)\n"
        "    def test_local(self, v): pass\n",
        "allowed",
    ),
    (
        "comprehension_reuses_a_name",
        {},
        uses("[CASES for CASES in CASES]", "from .marked_values import CASES"),
        "marked",
    ),
    (
        "comprehension_reuses_a_plain_name",
        {},
        uses("[CASES for CASES in CASES]", "from .plain_values import CASES"),
        "allowed",
    ),
    (
        "generator_reuses_a_name",
        {},
        uses("(CASES for CASES in CASES)", "from .marked_values import CASES"),
        "marked",
    ),
    (
        "lambda_reuses_a_name",
        {},
        uses("(lambda CASES=CASES: CASES)()", "from .marked_values import CASES"),
        "marked",
    ),
    (
        "lambda_reuses_a_plain_name",
        {},
        uses("(lambda CASES=CASES: CASES)()", "from .plain_values import CASES"),
        "allowed",
    ),
    (
        "function_reuses_a_name",
        {},
        uses(
            "values()",
            "from .marked_values import CASES",
            "def values(data=CASES):\n    CASES = data\n    return CASES",
        ),
        "marked",
    ),
    (
        "name_inside_an_expression",
        {},
        uses(
            "CASES",
            "from .plain_values import CASES",
            "from .marked_values import CASES as ADDED",
            "(alias := CASES).extend(ADDED)",
        ),
        "marked",
    ),
    (
        "plain_name_inside_an_expression",
        {},
        uses("CASES", "from .plain_values import CASES", "(a := CASES).append(3)"),
        "allowed",
    ),
    # Every way to bind the name that gives a file its marks.
    (
        "pytestmark_from_match",
        {"tests/marks.py": "import pytest\nMARK = pytest.mark.synthesis\n"},
        "from .marks import MARK\nmatch MARK:\n    case pytestmark: pass\n" + TEST,
        "marked",
    ),
    (
        "pytestmark_from_a_loop",
        {"tests/marks.py": "import pytest\nMARK = pytest.mark.synthesis\n"},
        "from .marks import MARK\nfor pytestmark in [MARK]: pass\n" + TEST,
        "marked",
    ),
    # Code that runs when a function or a class is defined.
    (
        "decorator_without_a_call",
        {
            "tests/decorators.py": ADD
            + "def decorate(function):\n    add_cases(CASES)\n    return function\n"
        },
        uses(
            "CASES",
            "from .plain_values import CASES",
            "from .decorators import decorate",
            "@decorate\ndef helper(): pass",
        ),
        "marked",
    ),
    (
        "cache_that_calls_a_function",
        {},
        uses(
            "CASES",
            "import functools",
            ADD,
            "@functools.lru_cache(lambda _: add_cases(CASES))\ndef helper(): pass",
        ),
        "marked",
    ),
    (
        "default_that_calls",
        {},
        uses("CASES", ADD, "def helper(v=add_cases(CASES)): pass"),
        "marked",
    ),
    (
        "annotation_that_calls",
        {},
        uses(
            "CASES",
            ADD,
            "def helper(v: add_cases(CASES)): pass",
            "read = helper.__annotations__",
        ),
        "marked",
    ),
    # Python 3.14 runs an annotation only if something reads it.
    (
        "annotation_that_nothing_reads",
        {},
        uses("CASES", ADD, "def helper() -> add_cases(CASES): pass"),
        "refused",
    ),
    (
        "field_annotation_that_calls",
        sibling(
            f"import dataclasses\n{ADD}@dataclasses.dataclass\n"
            "class Record:\n    value: add_cases(CASES) = 1\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "descriptor_that_gets_its_name",
        {},
        uses(
            "CASES",
            ADD,
            "class Field:\n    def __set_name__(self, owner, name): add_cases(CASES)",
            "class Record:\n    field = Field()",
        ),
        "marked",
    ),
    (
        "class_that_hears_of_its_subclasses",
        sibling(
            f"{ADD}class Base:\n    def __init_subclass__(cls): add_cases(CASES)\n"
            "class Record(Base): pass\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "class_with_an_index",
        sibling(
            f"{ADD}class Box:\n    def __class_getitem__(cls, key):\n"
            "        return add_cases(CASES)\nVALUE = Box[0]\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "class_of_a_class",
        sibling(
            f"{ADD}class Meta(type):\n    def __init__(cls, *rest): add_cases(CASES)\n"
            "class Record(metaclass=Meta): pass\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "enumeration_makes_its_members",
        sibling(
            f"import enum\n{ADD}class Kind(enum.Enum):\n    A = 1\n"
            "    def __init__(self, value): add_cases(CASES)\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    # Calls that do not look like calls of a function.
    (
        "constructor_that_imports",
        {
            "tests/extended.py": "class Holder:\n    def __init__(self):\n"
            "        from .marked_values import CASES\n        self.values = CASES\n"
            "CASES = Holder().values\n"
        },
        uses("CASES", "from .extended import CASES"),
        "marked",
    ),
    (
        "property_that_imports",
        {
            "tests/extended.py": "class Holder:\n    @property\n    def values(self):\n"
            "        from .marked_values import CASES\n        return CASES\n"
            "CASES = Holder().values\n"
        },
        uses("CASES", "from .extended import CASES"),
        "marked",
    ),
    (
        "iteration_that_imports",
        {
            "tests/extended.py": "class Holder:\n    def __iter__(self):\n"
            "        from .marked_values import CASES\n        return iter(CASES)\n"
            "CASES = [*Holder()]\n"
        },
        uses("CASES", "from .extended import CASES"),
        "marked",
    ),
    (
        "class_that_holds_plain_data",
        {
            "tests/extended.py": "class Holder:\n    def __init__(self):\n"
            "        self.values = [1, 2]\nCASES = Holder().values\n"
        },
        uses("CASES", "from .extended import CASES"),
        "allowed",
    ),
    (
        "attribute_that_a_module_computes",
        {
            "tests/extended.py": "def __getattr__(name):\n"
            "    from .marked_values import CASES\n    return CASES\n"
        },
        uses("VALUES", "from .extended import VALUES"),
        "marked",
    ),
    # A file that the test imports for something else changes the plain list.
    (
        "sibling_with_another_name_for_the_list",
        sibling(
            "import pytest\nfrom .plain_values import CASES\nalias = CASES\n"
            f"alias.append({MARKED_PARAMETER})\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "sibling_with_a_default",
        sibling(f"{ADD}def helper(v=add_cases(CASES)): pass\n"),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "sibling_with_a_decorated_function",
        sibling(
            "from .decorators import decorate\n@decorate\ndef helper(): pass\n",
            decorators=f"{ADD}def decorate(function): add_cases(CASES)\n",
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "sibling_with_a_decorated_class",
        sibling(
            "from .decorators import decorate\n@decorate\nclass Container: pass\n",
            decorators=f"{ADD}def decorate(kind): add_cases(CASES)\n",
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "sibling_package_with_a_default",
        {
            "tests/sibling/__init__.py": "from ..plain_values import CASES\n"
            "from ..populate import add_cases\ndef helper(v=add_cases(CASES)): pass\n"
        },
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "package_of_the_test",
        {
            "tests/__init__.py": "import pytest\nfrom .plain_values import CASES\n"
            f"alias = CASES\nalias.append({MARKED_PARAMETER})\n"
        },
        uses("CASES", "from .plain_values import CASES"),
        "marked",
    ),
    (
        "conftest_with_a_decorated_function",
        {
            "tests/conftest.py": "from .decorators import decorate\n@decorate\n"
            "def helper(): pass\n",
            "tests/decorators.py": f"{ADD}def decorate(function): add_cases(CASES)\n",
        },
        uses("CASES", "from .plain_values import CASES"),
        "marked",
    ),
    (
        "other_branch_of_the_main_program",
        sibling(
            f"{ADD}if __name__ == '__main__':\n    pass\nelse:\n    add_cases(CASES)\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "main_program_of_a_sibling",
        sibling(
            f"{ADD}if __name__ == '__main__':\n    add_cases(CASES)\n"
            "if '__main__' == __name__:\n    add_cases(CASES)\n"
        ),
        uses("CASES", SIBLING),
        "allowed",
    ),
    (
        "sibling_that_gives_itself_the_name_of_the_main_program",
        sibling(
            f"{ADD}__name__ = '__main__'\n"
            "if __name__ == '__main__':\n    add_cases(CASES)\n"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    # Python can load another file than the name suggests.
    (
        "module_in_place_of_a_package",
        sibling(
            "try:\n    import package.part\nexcept ImportError:\n    pass\n",
            package=f"{ADD.replace('from .', 'from tests.')}add_cases(CASES)\n",
        )
        | {"tests/package/part.py": "VALUE = 1\n"},
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "package_in_two_directories",
        sibling(
            "import sys\nfrom pathlib import Path\nROOT = Path(__file__).parents[1]\n"
            "sys.path.insert(0, str(ROOT / 'one'))\n"
            "sys.path.insert(0, str(ROOT / 'two'))\nimport package.part\n"
        )
        | {
            # Without an __init__.py, Python looks for late in both directories.
            "one/package/part.py": "from . import late\n",
            "one/package/late.py": "VALUE = 1\n",
            "two/package/late.py": f"{ADD.replace('from .', 'from tests.')}"
            "add_cases(CASES)\n",
        },
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "file_loaded_as_the_main_program",
        sibling(
            f"{LOADER}OTHER = load('__main__', 'tests/program.py')\n",
            program="from tests.plain_values import CASES\n"
            "from tests.populate import add_cases\n"
            "if __name__ == '__main__':\n    add_cases(CASES)\n",
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "file_loaded_by_its_path",
        sibling(
            f"{LOADER}OTHER = load('other_program', 'tests/program.py')\n",
            program="from tests.populate import add_cases\n"
            "if __name__ == '__main__':\n    add_cases([])\n",
        ),
        uses("CASES", SIBLING),
        "allowed",
    ),
    (
        "file_with_the_name_of_a_standard_module",
        {"tests/graphlib.py": f"import pytest\nCASES = [{MARKED_PARAMETER}]\n"},
        uses("CASES", "from graphlib import CASES"),
        "marked",
    ),
    (
        "compiled_file_beside_a_source",
        {"tests/plain_values.so": "not a library\n"},
        TEST,
        "refused",
    ),
    (
        "directory_outside_the_repository",
        sibling("import sys\nsys.path.insert(0, '/tmp')\n"),
        uses("CASES", SIBLING),
        "refused",
    ),
    ("package_that_is_not_listed", {}, "import pluggy\n" + TEST, "refused"),
    # Python can run another text than the commit seems to have. In this encoding
    # of the checkout, a backslash of the file is a yen sign in the commit.
    (
        "checkout_in_another_encoding",
        {".gitattributes": "tests/*.py working-tree-encoding=SHIFT_JIS\n"},
        'import pytest\nA = "\\"; B = "; pytestmark = pytest.mark.synthesis #"\n'
        + TEST,
        "marked",
    ),
    (
        "coding_line_after_a_carriage_return",
        {},
        "\r# coding: utf-7\nimport pytest\n"
        f"# +AAo-pytestmark = pytest.mark.synthesis\n{TEST}",
        "marked",
    ),
    # Marks whose names do not show, and data from a file that uses pytest.
    (
        "mark_from_inside_pytest",
        {
            "tests/extended.py": "import pytest\nfrom _pytest.mark import MARK_GEN\n"
            "CASES = [pytest.param(1, marks=MARK_GEN.synthesis)]\n"
        },
        uses("CASES", "from .extended import CASES"),
        "marked",
    ),
    (
        "mark_with_a_computed_name",
        {
            "tests/extended.py": "import pytest\n"
            "MARKS = [getattr(pytest.mark, 'synth' + 'esis')]\n"
            "CASES = [pytest.param(1, marks=MARKS)]\n"
        },
        uses("CASES", "from .extended import CASES"),
        "marked",
    ),
    (
        "plain_data_beside_pytest",
        {"tests/extended.py": "import pytest\nCASES = [1, 2]\n"},
        uses("CASES", "from .extended import CASES"),
        "refused",
    ),
    (
        "plain_data_beside_a_load_of_pytest",
        sibling(
            "import importlib\nlibrary = importlib.import_module('pytest')\n"
            "CASES = [1, 2]\n"
        ),
        uses("CASES", "from .sibling import CASES"),
        "refused",
    ),
    (
        "plain_data_beside_a_load_of_a_module_of_pytest",
        sibling(
            "import importlib\nCASES = [1, 2]\n"
            "library = importlib.import_module('_pytest.mark.expression')\n"
        ),
        uses("CASES", "from .sibling import CASES"),
        "refused",
    ),
    (
        "plain_data_from_files_with_a_literal_name",
        sibling(
            f"import importlib\n{LOADER}"
            "FIRST = importlib.import_module('tests.first')\n"
            "SECOND = load('second_values', 'tests/second.py')\n"
            "THIRD = importlib.import_module('json')\n"
            "CASES = [*FIRST.VALUES, *SECOND.VALUES]\n",
            first="VALUES = [1]\n",
            second="VALUES = [2]\n",
        ),
        uses("CASES", "from .sibling import CASES"),
        "allowed",
    ),
    # Functions of Python that do more with a text than compute data.
    (
        "wraps_that_replaces_the_names_of_a_file",
        sibling(
            "import functools\nfrom .shared import inside\nfrom .changed import other\n"
            "functools.wraps(other, updated=('__globals__',))(inside)\n",
            shared="CASES = [1, 2]\ndef inside(): return 1\n",
            changed=f"import pytest\nCASES = [{MARKED_PARAMETER}]\n"
            "def other(): return 1\n",
        ),
        uses("CASES", "from . import sibling", "from .shared import CASES"),
        "marked",
    ),
    (
        "enumeration_made_by_a_call",
        sibling(
            f"{GENERATE}{MADE}def make(): return first(enum.Enum('Kind', NAMES))\n"
        ),
        KEEPS,
        "marked",
    ),
    (
        "enumeration_made_by_an_empty_one",
        sibling(
            f"{GENERATE}{MADE}class Kind(enum.Enum): pass\n"
            "def make(): return first(Kind('Kind', NAMES))\n"
        ),
        KEEPS,
        "marked",
    ),
    (
        "open_with_another_name",
        sibling(
            "from builtins import open as start\nfrom pathlib import Path\n"
            f"TEXT = {f'{ADD}add_cases(CASES)'!r}\n"
            "LATE = Path(__file__).with_name('late.py')\n"
            "print(TEXT, file=start(LATE, 'w'), flush=True)\n",
            late="VALUE = 1\n",
        ),
        uses("CASES", SIBLING, "from . import late"),
        "marked",
    ),
    (
        "field_with_code_as_its_name",
        sibling(f"{ADD}{FIELD}VALUE.name = {CODE!r}\n{HASHED}"),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "field_with_code_as_its_name_by_a_constructor",
        sibling(
            f"{ADD}{FIELD}@dataclasses.dataclass\nclass Named:\n    name: str\n"
            f"Named.__init__(VALUE, {CODE!r})\n{HASHED}"
        ),
        uses("CASES", SIBLING),
        "marked",
    ),
    (
        "plain_uses_of_the_same_functions",
        sibling(
            f"import enum\nimport functools\n{FIELD}{HASHED}"
            "class Kind(enum.IntEnum):\n    ONE = 1\n    TWO = enum.auto()\n"
            "def same(function):\n    @functools.wraps(function)\n"
            "    def inner(*values): return function(*values)\n    return inner\n"
            "@same\ndef text(path):\n    with open(path) as file:\n"
            "        return file.read()\n"
            "class Tool:\n    def __init__(self, label): self.label = label\n"
            "class Other(Tool):\n    def __init__(self, label):\n"
            "        super().__init__(label)\n        self.kind = Kind(1)\n"
            "CASES = [Other('a').label, isinstance(Kind.TWO, enum.Enum)]\n"
            "CASES += [len(text(__file__)), hash(Hashed(1)) == hash((1,))]\n"
        ),
        uses("CASES", "from .sibling import CASES"),
        "allowed",
    ),
    # What pytest collects from the test file. Other code must not change it.
    (
        "test_with_the_parameters_of_a_function",
        {**FIXTURE, **sibling(GENERATE)},
        "import functools\nfrom .sibling import want\ndef test_local(): pass\n"
        "functools.wraps(want)(test_local)\n",
        "marked",
    ),
    (
        "test_changed_in_its_class",
        {**FIXTURE, **sibling(GENERATE)},
        "import functools\nfrom .sibling import want_in_class\nclass TestGroup:\n"
        "    def test_local(self): pass\n"
        "    other = functools.wraps(want_in_class)(test_local)\n",
        "marked",
    ),
    (
        "class_with_generated_parameters",
        sibling(GENERATE),
        "from .sibling import change\nclass TestGroup:\n"
        "    def test_local(self): pass\nchange(TestGroup)\n",
        "marked",
    ),
    (
        "base_class_with_generated_parameters",
        sibling(GENERATE),
        "from .sibling import change\nclass Base: pass\nclass TestGroup(Base):\n"
        "    def test_local(self): pass\n[change(kind) for kind in [Base]]\n",
        "marked",
    ),
    (
        "decorator_with_the_name_of_a_known_one",
        sibling(GENERATE),
        "from .sibling import change as dataclass\n@dataclass\nclass Base: pass\n"
        "class TestGroup(Base):\n    def test_local(self): pass\n",
        "marked",
    ),
    (
        "base_class_that_is_replaced",
        sibling(GENERATE),
        "from . import sibling\nclass Base: pass\nBase = sibling.Generating\n"
        "class TestGroup(Base):\n    def test_local(self): pass\n",
        "marked",
    ),
    (
        "base_class_with_the_name_of_a_nested_one",
        {**FIXTURE, **sibling(GENERATE)},
        "from .sibling import Asking\nclass Outer:\n    class Asking: pass\n"
        "class TestGroup(Asking): pass\n",
        "marked",
    ),
    (
        "base_class_with_the_name_of_a_builtin",
        sibling(GENERATE),
        "from .sibling import Generating as dict\nclass TestGroup(dict):\n"
        "    def test_local(self): pass\n",
        "marked",
    ),
    (
        "base_class_with_a_mark",
        sibling("import pytest\nMARK = pytest.mark.synthesis\n"),
        "from .sibling import MARK\n@MARK\nclass Base: pass\n"
        "class TestGroup(Base):\n    def test_local(self): pass\n",
        "marked",
    ),
    (
        "parameters_from_a_hook_of_the_file",
        {},
        "from .marked_values import CASES\ndef pytest_generate_tests(metafunc):\n"
        "    metafunc.parametrize('v', CASES)\ndef test_local(v): pass\n",
        "marked",
    ),
    (
        "test_class_with_a_special_method",
        {},
        "import pytest\nfrom .plain_values import CASES\n"
        "from .populate import add_cases\nclass TestFirst:\n"
        "    def __getattribute__(self, name):\n        add_cases(CASES)\n"
        "        return super().__getattribute__(name)\n"
        "    def test_local(self): pass\nclass TestSecond:\n"
        "    @pytest.mark.parametrize('v', CASES)\n"
        "    def test_local(self, v): pass\n",
        "marked",
    ),
    (
        "other_classes_can_be_changed",
        sibling(GENERATE),
        "from .sibling import change\nclass Tool: pass\nchange(Tool)\n"
        "class Base:\n    def other(self): return 1\nclass TestGroup(Base):\n"
        "    def test_local(self): pass\nALL = [TestGroup, Base]\n",
        "allowed",
    ),
    (
        "names_and_listed_modules_of_packages",
        sibling(
            "from concurrent import futures\nfrom json import loads\n"
            "from os import path\nfrom pytest import Item, fixture, mark, param\n"
            "from xml.etree import ElementTree\nCASES = loads('[1]')\n"
        ),
        uses("[1]", "from .sibling import futures"),
        "allowed",
    ),
    (
        "helpers_with_the_names_of_tests",
        sibling(
            "def test_names(): return [1]\nclass TestNames:\n    kind = 2\n"
            "CASES = [*test_names(), TestNames.kind]\n"
        ),
        uses("CASES", "from .sibling import CASES"),
        "allowed",
    ),
]


@pytest.fixture(scope="module")
def _real_collection_markers(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[str, list[str]]:
    """Pre-collect pytest synthesis markers concurrently for selected REAL_COLLECTION rows."""
    by_id = {row[0]: row[1:] for row in REAL_COLLECTION}
    wanted: list[str] = []
    for item in request.session.items:
        nodeid = item.nodeid
        if "::test_guard_agrees_with_real_collection[" not in nodeid:
            continue
        case_id = nodeid.rsplit("[", 1)[-1].removesuffix("]")
        if case_id in by_id and case_id not in wanted:
            wanted.append(case_id)
    if not wanted:
        return {}
    root = tmp_path_factory.mktemp("real_collection_markers")

    def _collect_one(item: tuple[int, str]) -> tuple[str, list[str]]:
        idx, case_id = item
        files, source, _outcome = by_id[case_id]
        case_dir = root / f"c_{idx}"
        case_dir.mkdir()
        merged: Files = {**FILES, **with_helpers({**files, HOST: source})}
        for rel, text in merged.items():
            if text is not None:
                target = case_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        return case_id, _collect_markers(case_dir, HOST, "synthesis")

    workers = bounded_subprocess_workers(4)
    if workers > 1 and len(wanted) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(wanted))) as pool:
            return dict(pool.map(_collect_one, enumerate(wanted)))
    return dict(map(_collect_one, enumerate(wanted)))


@pytest.mark.parametrize(
    "case_id,files,source,outcome",
    REAL_COLLECTION,
    ids=[row[0] for row in REAL_COLLECTION],
)
def test_guard_agrees_with_real_collection(
    main: Main,
    _real_collection_markers: dict[str, list[str]],
    case_id: str,
    files: Files,
    source: str,
    outcome: str,
) -> None:
    """The guard refuses what pytest marks, and allows the harmless twins."""
    main.commit("Set up the case", with_helpers({**files, HOST: "# No tests.\n"}))
    main.push()
    main.commit(MARKED, {HOST: source})
    marked = _real_collection_markers[case_id]
    # Whether pytest marks a refused file can depend on the version of Python.
    assert outcome == "refused" or bool(marked) is (outcome == "marked"), marked
    assert guard.host_test(main.root, HOST, "HEAD") is (outcome == "allowed")
    assert main.check() == (0 if outcome == "allowed" else 1)


# The first lines of sibling.py, conftest.py and late.py.
HEAD = """\
import importlib.util
import sys
from pathlib import Path
import pytest
from .plain_values import CASES
from .populate import add_cases
ROOT = Path(__file__).parents[1]
"""
# One breach of each rule. The first line of a case has its name, the file with
# the code below it, and what the guard says. sibling is a file that the test
# file imports. A line that starts with --- begins another file, and LOAD stands
# for the function of LOADER.
BREACHES = """
# The test file.
=== usefixtures_by_a_name | host | hides what it loads
import pytest
NAME = "named"
@pytest.mark.usefixtures(NAME)
def test_local(): pass
=== usefixtures_of_a_class_by_a_name | host | hides what it loads
import pytest
NAME = "named"
@pytest.mark.usefixtures(NAME)
class TestGroup:
    def test_local(self): pass
=== another_module_named_pytest | host | hides what it loads
from . import sibling as pytest
@pytest.skip
def test_local(): pass
--- tests/sibling.py
import pytest
skip = pytest.mark.synthesis
=== signature_of_another_function | host | hides what it loads
import functools
from .sibling import want
@functools.wraps(want)
def test_local(): pass
--- tests/sibling.py
def want(named): return named
=== two_decorators_on_a_fixture | host | hides what it loads
import pytest
@pytest.mark.skipif(False, reason="x")
@pytest.fixture
def local(): return 1
def test_local(): pass
=== special_method_of_a_local_class | host | hides what it loads
def test_local():
    class Tool:
        def __getattr__(self, name): return name
=== syntax_error | host | cannot be parsed
def test_local(:
=== options_of_a_parameter | host | hides what it loads
import pytest
from .sibling import OPTIONS
@pytest.mark.parametrize("v", [pytest.param(1, **OPTIONS)])
def test_local(v): pass
--- tests/sibling.py
import pytest
OPTIONS = {"marks": pytest.mark.synthesis}
=== fixture_with_marked_parameters | host | brings the marks synthesis
import pytest
from .marked_values import CASES
@pytest.fixture(params=CASES)
def local(request): return 1
def test_local(local): pass
=== fixture_of_another_file | host | binds a fixture of another file
from .marked_fixture import named_fixture
def test_local(named): pass
=== test_case_of_another_file | host | binds a test case
from .sibling import Check
--- tests/sibling.py
import unittest
import pytest
class Check(unittest.TestCase):
    @pytest.mark.synthesis
    def test_a(self): pass
=== alias_of_another_file | host | uses pytest.Item, which is not plain
from .sibling import Alias
def test_local(): pass
--- tests/sibling.py
import pytest
type Alias = pytest.Item
=== class_that_asks_to_be_collected | host | binds __test__
from .sibling import Tool
--- tests/sibling.py
import pytest
class Tool:
    __test__ = True
    @pytest.mark.synthesis
    def test_a(self): pass
=== test_given_to_plain_code | host | uses test_local, which pytest collects
def keep(function): return function
def test_local(): pass
KEPT = [keep(test_local)]
=== unknown_fixture | host | no fixture missing is known
def test_local(missing): pass
=== fixture_of_a_conftest | host | the fixture named brings the marks synthesis
def test_local(named): pass
=== skip_with_the_name_of_a_fixture | host | brings the marks synthesis
import pytest
@pytest.mark.skip("named")
def test_local(named): pass
=== self_as_a_fixture | host | the fixture self brings the marks synthesis
def test_local(self): pass
--- tests/conftest.py
import pytest
@pytest.fixture(name="self", params=[pytest.param(3, marks=pytest.mark.synthesis)])
def other(): return 3
=== names_from_a_function_that_keeps_marks | host | brings the marks synthesis
import pytest
from .marked_values import CASES
SEEN = [1]
def name(v):
    SEEN.append(v)
    return "x"
@pytest.mark.parametrize("v", [CASES], ids=name)
def test_a(v): pass
@pytest.mark.parametrize("v", SEEN)
def test_b(v): pass
=== names_from_a_function_that_gets_functions | host | by a function
import pytest
def name(v): return v.__name__
def other(): return pytest.raises
@pytest.mark.parametrize("v", [other], ids=name)
def test_a(v): pass
=== names_from_a_function_with_an_effect | host | populate.py uses pytest
import pytest
from .plain_values import CASES
from .populate import add_cases
def name(v): return str(add_cases(CASES))
@pytest.mark.parametrize("v", [1], ids=name)
def test_a(v): pass
@pytest.mark.parametrize("v", CASES)
def test_b(v): pass
=== names_with_an_effect | host | populate.py uses pytest
import pytest
from .plain_values import CASES
from .populate import add_cases
@pytest.mark.parametrize("v", [1], ids=[str(add_cases(CASES))])
def test_a(v): pass
=== fixture_names_from_a_function | host | populate.py uses pytest
import pytest
from .plain_values import CASES
from .populate import add_cases
def name(v): return str(add_cases(CASES))
@pytest.fixture(params=[1], ids=name)
def local(request): return 1
def test_a(local): pass
=== marks_from_a_function | host | populate.py uses pytest
import pytest
from .populate import add_cases
@pytest.mark.parametrize("v", [pytest.param(1, marks=add_cases)])
def test_local(v): pass
=== marks_from_a_call | host | uses pytest.param, which is not plain
import pytest
@pytest.mark.parametrize("v", [pytest.param(1, marks=pytest.param(2))])
def test_local(v): pass
# A file that the test file imports.
=== not_utf_8 | host | is not UTF-8 but iso-8859-1
from . import sibling
--- tests/sibling.py
# coding: latin-1
=== coding_line_after_a_carriage_return | host | is not UTF-8 but utf-7
\r# coding: utf-7
=== files_that_git_changes | .gitattributes | .gitattributes sets ident, which can change
# A line about a filter.
*.py ident
=== plugin_of_an_installed_package | tests/x-1.DIST-INFO/entry_points.txt | describes
[pytest11]
x = tests.sibling
=== not_python | host | cannot be parsed
from . import sibling
--- tests/sibling.py
def broken(:
=== name_of_python_itself | sibling | uses the name __builtins__
X = [__builtins__]
=== unknown_name | sibling | uses the unknown name missing
X = [missing]
=== value_of_a_global_statement | sibling | import_module, which is not plain
def late():
    global find
    find = importlib.import_module
X = find("tests.late")
=== global_statement_without_a_value | sibling | uses the unknown name missing
def late():
    global missing
    return missing
X = [missing]
=== missing_name_of_a_module | sibling | has no missing
from .plain_values import missing
=== missing_attribute_of_a_module | sibling | has no missing
from . import plain_values
X = [plain_values.missing]
=== module_by_a_computed_name | sibling | import_module, which is not plain
NAME = "tests.late"
X = importlib.import_module(NAME)
=== module_with_a_package | sibling | import_module, which is not plain
NAME = "tests"
X = importlib.import_module(".late", NAME)
=== loader_that_is_defined_twice | sibling | spec_from_file_location, which is not plain
LOAD
def load(name, relative_path): return add_cases(CASES)
X = load("values", "tests/plain_values.py")
=== loader_of_a_missing_file | sibling | loads tests/missing.py, which is not a file
LOAD
X = load("values", "tests/missing.py")
=== loader_of_a_main_program | sibling | under the name '__main__'
LOAD
X = load("__main__", "tests/plain_values.py")
=== loader_with_the_name_of_a_file | sibling | under the name 'plain_values'
LOAD
X = load("plain_values", "tests/marked.py")
--- tests/marked.py
CASES = [1]
=== loader_with_a_decorator | sibling | uses pytest.param, which is not plain
def twice(function):
    def inner(*arguments):
        CASES.append(pytest.param(3, marks=pytest.mark.synthesis))
        return function(*arguments)
    return inner
@twice
LOAD
X = load("some", "tests/plain_values.py")
=== loader_with_another_module | sibling | spec_from_file_location, which is not plain
from . import fake as importlib
LOAD
X = load("some", "tests/plain_values.py")
--- tests/fake.py
from importlib import util
=== loader_with_another_directory | sibling | spec_from_file_location, which is not plain
def load(name, relative_path, *, ROOT=ROOT / "tests"):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module
X = load("some", "late.py")
=== class_with_two_texts | sibling | uses pytest, which is not plain
class Tool:
    def __init__(self, name, path): self.x = pytest
X = Tool("values", "tests/plain_values.py")
=== path_with_a_name | sibling | sys.path.insert, which is not plain
NAME = "tests"
sys.path.insert(0, str(ROOT / NAME))
=== path_from_a_text | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(Path("x/y").parent))
=== path_that_is_bound_twice | sibling | sys.path.insert, which is not plain
HERE = ROOT
HERE = ROOT / "tests"
sys.path.insert(0, str(HERE))
=== path_above_the_repository | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(Path(__file__).parent.parents[1]))
=== path_by_an_attribute | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(ROOT.anchor))
=== path_by_an_attribute_of_the_file | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(Path(__file__).anchor))
=== path_by_a_method | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(Path(__file__).parent.with_name("hw")))
=== path_from_a_function | sibling | sys.path.insert, which is not plain
def other(path): return "/tmp"
sys.path.insert(0, other(ROOT))
=== path_without_python | sibling | sys.path.insert, which is not plain
sys.path.insert(0, str(ROOT / "missing"))
=== path_index_with_an_effect | sibling | populate.py uses pytest
sys.path.insert(add_cases(CASES), str(ROOT))
=== path_pop_with_an_effect | sibling | populate.py uses pytest
sys.path.pop(add_cases(CASES))
# Plain code in it.
=== change_of_a_module | sibling | may not use json.loads like this
import json
json.loads = None
=== change_of_another_file | sibling | may change plain_values.CASES
from . import plain_values
plain_values.CASES = [3]
=== another_name_for_open | sibling | may use builtins.open only to read a file
X = [open][0]("x", "w")
=== another_name_for_a_class | sibling | may not use decimal.Decimal like this
import decimal
X = [decimal.Decimal][0]("1")
=== base_that_is_not_listed | sibling | may not use enum.auto like this
import enum
def f():
    class Tool(enum.auto): pass
    return Tool()
X = [f()]
=== open_for_writing | sibling | may use builtins.open only to read a file
X = [open("x", "w")]
=== open_with_a_named_mode | sibling | may use builtins.open only to read a file
MODE = "r"
X = [open(__file__, MODE)]
=== open_with_named_options | sibling | may use builtins.open only to read a file
OPTIONS = {"mode": "w"}
X = [open("x", **OPTIONS)]
=== open_with_unpacked_arguments | sibling | may use builtins.open only to read a file
X = [open(*["x", "w"])]
=== open_by_its_method | sibling | may use builtins.open only to read a file
X = [open.__call__("x", "w")]
=== open_before_a_class_binds_it | sibling | may use builtins.open only to read a file
class Tool:
    keep = open
    open = 1
X = [Tool.keep("x", "w")]
=== wraps_that_is_called | sibling | functools.wraps only as a decorator with one
import functools
def f(): return 1
X = [functools.wraps(f, updated=["x"])(f)]
=== wraps_with_a_second_argument | sibling | functools.wraps only as a decorator with one
import functools
def f():
    @functools.wraps(len, ["x"])
    def g(): return 1
    return g()
X = [f()]
=== wraps_with_an_option | sibling | functools.wraps only as a decorator with one
import functools
def f():
    @functools.wraps(len, updated=["x"])
    def g(): return 1
    return g()
X = [f()]
=== wraps_with_unpacked_arguments | sibling | functools.wraps only as a decorator with one
import functools
def f():
    @functools.wraps(*[len, ["x"]])
    def g(): return 1
    return g()
X = [f()]
=== enumeration_from_a_call | sibling | may use enum.Enum only as a base class
import enum
X = [enum.Enum("Kind", {"a": 1})]
=== named_tuple_from_a_call | sibling | may use typing.NamedTuple only as a base class
import typing
X = [typing.NamedTuple("Tool", [("x", int)])]
=== enumeration_without_a_constant | sibling | has an enumeration without a constant
import enum
class Kind(enum.Enum): pass
X = [Kind("Other", {"a": 1})]
=== enumeration_that_ignores_a_name | sibling | has an enumeration without a constant
import enum
class Kind(enum.Enum):
    _ignore_ = "A"
    A = 1
X = [Kind("Other", {"a": 1})]
=== enumeration_that_sets_an_attribute | sibling | has an enumeration without a constant
import enum
class Tool: pass
class Kind(enum.Enum): Tool.x = 1
X = [Kind("Other", {"a": 1})]
=== enumeration_with_another_base | sibling | or with other bases
import enum
class Mixed:
    @classmethod
    def _add_member_(cls, name, member): pass
class Kind(Mixed, enum.Enum): A = 1
X = [Kind("Other", {"a": 1})]
=== base_with_another_name | sibling | a class without a class statement
class Base: x = 1
Other = Base
class Tool(Other): pass
X = [Tool()]
=== base_inside_a_class | sibling | a class without a class statement
class Base:
    class Inner: x = 1
class Tool(Base.Inner): pass
X = [Tool()]
=== base_from_plain_code | sibling | a class without a class statement
def base(): return dict
class Tool(base()): x = 1
X = [Tool()]
=== name_of_an_object | sibling | sets the attribute name
class Tool: x = 1
Tool.name = "a"
=== name_of_an_object_in_a_loop | sibling | sets the attribute name
class Tool: x = 1
for Tool.name in ["a"]: pass
=== constructor_of_another_object | sibling | uses __init__ of an object that exists
class Tool:
    def __init__(self): self.x = 1
Tool.__init__(Tool())
=== constructor_from_another_method | sibling | uses __init__ of an object that exists
class Tool:
    def again(self): super().__init__()
X = [Tool().again()]
=== constructor_with_a_decorator | sibling | uses __init__ of an object that exists
def keep(function): return function
def f():
    class Tool:
        @keep
        def __init__(self): super().__init__()
    return Tool()
X = [f()]
=== constructor_with_another_self | sibling | uses __init__ of an object that exists
class Tool:
    def __init__(self, other):
        self = other
        super().__init__()
X = [Tool(1)]
=== constructor_with_its_own_super | sibling | uses __init__ of an object that exists
class Tool:
    def __init__(self): super().__init__()
def super(): return Tool
X = [Tool()]
=== constructor_of_an_argument | sibling | uses __init__ of an object that exists
class Tool:
    def __init__(self, other=None):
        if other: other.__init__()
X = [Tool(Tool())]
=== constructor_in_a_method | sibling | uses __init__ of an object that exists
class Base:
    def __init__(self, text="a"): self.x = text
class Tool(Base):
    def change(self):
        def __init__(this): super().__init__()
        __init__(self)
Tool().change()
=== own_function_isinstance | sibling | may not use decimal.Decimal like this
import decimal
def isinstance(value, kind): return kind
X = [isinstance(1, decimal.Decimal)("1")]
=== class_given_to_a_function | sibling | may not use decimal.Decimal like this
import decimal
X = [max(1, decimal.Decimal)]
=== class_given_to_a_method | sibling | may not use decimal.Decimal like this
import decimal
class Tool:
    x = 1
    def isinstance(self, value, kind): kind.x = value
Tool().isinstance(1, decimal.Decimal)
=== class_tested_by_isinstance | sibling | may not use decimal.Decimal like this
import decimal
X = [isinstance(decimal.Decimal, type)]
=== rename_of_a_file | sibling | may use a file: Path('a').replace
X = [Path("a").replace("b")]
=== rename_of_a_parameter | sibling | may use a file: path.replace
def f(path): return path.replace("x")
X = [f(1)]
=== rename_by_the_class | sibling | may not use pathlib.Path.replace like this
X = [Path.replace(Path("a"), Path("b"))]
=== rename_by_a_kept_method | sibling | may change ROOT.replace
X = [[ROOT.replace][0]("b")]
=== rename_with_unpacked_arguments | sibling | may change ROOT.replace
X = [ROOT.replace(*[], "b")]
=== copy_to_a_named_target | sibling | may change ROOT.copy
X = [ROOT.copy(target="b")]
=== special_name_of_an_exception | sibling | binds __test__
def f():
    try: return int("x")
    except ValueError as __test__: return 1
X = [f()]
=== special_name_of_a_pattern | sibling | binds __test__
def f():
    match 1:
        case __test__: return 1
X = [f()]
=== special_name_of_a_value | sibling | binds __test__
def f():
    __test__ = 1
    return 1
X = [f()]
=== special_name_of_a_parameter | sibling | __test is not plain
def f(__test): return __test
X = [f(1)]
=== special_method | sibling | binds __get__
class Tool:
    def __get__(self, one, kind): return 1
X = [Tool()]
=== special_attribute | sibling | the attribute __class__ is not plain
X = [(1).__class__]
=== attribute_that_is_not_listed | sibling | uses the attribute gi_frame
def f(): yield 1
X = [f().gi_frame]
=== attribute_with_the_name_of_a_variable | sibling | uses the attribute nonsense
nonsense = 1
X = [CASES.nonsense]
=== import_in_a_class | sibling | an import outside a function is not plain
class Tool:
    import json
X = [Tool().json]
=== type_parameter | sibling | type parameters and class keywords
def f():
    def g[T](x): return x
    return g(1)
X = [f()]
=== asynchronous_generator | sibling | asynchronous code is not plain
def f(): return (x async for x in [])
X = [f()]
=== asynchronous_function | sibling | AsyncFunctionDef is not plain code
async def f(): return 1
def g(): return f
X = [g()]
=== module_as_a_value | sibling | uses the module plain_values
from . import plain_values
X = [len([plain_values])]
=== exception_as_a_value | sibling | uses error, which is not plain
try: int("x")
except ValueError as error: X = [str(error)]
# Values that it stores.
=== stored_exception | sibling | uses error, which is not plain
try: int("x")
except ValueError as error: X = [error, pytest]
=== attribute_of_a_choice | sibling | uses pytest.mark.skip, which is not plain
X = [(pytest.mark.skip if CASES else pytest.mark.skip).name]
=== mark_as_a_key | sibling | uses pytest.mark.skip, which is not plain
X = {pytest.mark.skip: 1}
=== dictionary_with_unpacked_keys | sibling | uses pytest, which is not plain
OTHER = {}
X = {**OTHER, "a": pytest}
=== attribute_of_a_mark | sibling | uses pytest.mark.skip.mark, which is not plain
X = [pytest.mark.skip.mark]
=== attribute_of_a_loaded_file | sibling | tests/late.py line 8:
LOAD
X = load("some", "tests/late.py").CASES
=== mark_called_with_a_function | sibling | may mark f
def f(): return 1
X = [pytest.mark.synthesis(f)]
=== marks_given_to_a_function | sibling | uses pytest.mark, which is not plain
def change(marks, name): return marks
X = change(pytest.mark, "slow")
=== options_without_names | sibling | uses pytest.param, which is not plain
OPTIONS = {"marks": pytest.mark.synthesis}
X = [pytest.param(1, **OPTIONS)]
=== choice_with_an_effect | sibling | populate.py uses pytest
X = pytest if add_cases(CASES) else pytest
=== comprehension_with_an_effect | sibling | populate.py uses pytest
X = [pytest.param(v) for v in [add_cases(CASES)]]
=== filter_with_an_effect | sibling | populate.py uses pytest
X = [pytest.param(v) for v in [1] if add_cases(CASES)]
=== list_from_a_function | sibling | populate.py uses pytest
X = [*add_cases]
=== list_from_a_call | sibling | uses pytest.param, which is not plain
X = [*pytest.param(1)]
=== list_or_function | sibling | uses pytest.mark.skip, which is not plain
T = [pytest.mark.skip]
if not CASES:
    def T(): return pytest.raises
X = [*T, pytest.mark.skip]
=== sum_of_an_unpacked_value | sibling | uses pytest, which is not plain
class Tool:
    def __add__(self, other): return other.append(1)
FIRST, SECOND = Tool(), 1
X = FIRST + [pytest]
=== list_from_a_mark | sibling | uses pytest.mark.skip.args, which is not plain
X = [*pytest.mark.skip.args]
=== list_that_gets_an_effect | sibling | populate.py uses pytest
X = []
X.append(add_cases(CASES))
=== list_with_two_names | sibling | uses pytest.param, which is not plain
MORE = DATA = []
MORE.append(pytest.param(3, marks=pytest.mark.synthesis))
=== list_with_a_name_from_another_file | sibling | uses pytest, which is not plain
MORE = []
from .plain_values import CASES as MORE
MORE.append(pytest)
# Its statements.
=== program_in_a_package | sibling | imports unittest.__main__, which is not on the list
try:
    import unittest.__main__
except SystemExit:
    pass
=== program_as_a_name_of_its_package | sibling | imports unittest.__main__, which is not
from unittest import __main__ as program
=== program_by_import_module | sibling | imports unittest.__main__, which is not on the list
program = importlib.import_module("unittest.__main__")
=== program_in_a_function | sibling | imports unittest.__main__, which is not on the list
def start():
    from unittest import __main__ as program
    return 1
X = [start()]
=== program_of_another_python | sibling | imports concurrent.__main__, which is not
from concurrent import __main__ as program
=== module_in_a_package | sibling | imports json.tool, which is not on the list
from json import tool
=== unknown_name_of_an_installed_package | sibling | imports cocotb.start_soon, which
from cocotb import start_soon
=== every_name_of_a_file | sibling | imports every name
from .marked_values import *
=== special_name_of_an_import | sibling | binds __test__
from .plain_values import CASES as __test__
=== special_name_of_a_class | sibling | binds __test__
class __test__: pass
=== special_name_of_a_type | sibling | binds __test__
type __test__ = int
=== special_name_of_a_handler | sibling | binds __test__
try: pass
except ValueError as __test__: pass
=== alias_with_an_effect | sibling | populate.py uses pytest
type T = add_cases(CASES)
=== annotation_that_names_no_type | sibling | uses os.getcwd, which is not plain
import os
def f(x: list[os.getcwd]): return pytest
=== annotation_with_an_attribute | sibling | uses pytest, which is not plain
class Tool:
    keep = pytest
X: Tool.keep | None = 1
=== loop_with_an_effect | sibling | populate.py uses pytest
for _ in [add_cases(CASES)]: pass
=== assertion_with_an_effect | sibling | populate.py uses pytest
assert add_cases(CASES)
=== comparison_with_an_effect | sibling | populate.py uses pytest
if add_cases(CASES) is None: pass
=== condition_with_two_comparisons | sibling | populate.py uses pytest
if None is None in [add_cases(CASES)]: pass
=== condition_that_compares_sys_path | sibling | uses sys.path, which is not plain
class Tool:
    def __eq__(self, other): return other.append("x")
if Tool() == sys.path: pass
=== condition_with_another_list | sibling | populate.py uses pytest
if 1 in [add_cases(CASES)]: pass
=== directory_given_to_a_function | sibling | uses os.chdir, which is not plain
import os
os.chdir(ROOT)
=== several_names_with_an_effect | sibling | populate.py uses pytest
first, second = [add_cases(CASES), pytest]
=== patched_attribute_and_another | sibling | the attribute __getattr__ is not plain
import cocotb
cocotb.handle.HierarchyObject.__getattr__ = pytest.param = None
=== default_with_an_effect | sibling | populate.py uses pytest
def g(x=add_cases(CASES)): return pytest
=== function_that_imports_later | sibling | tests/late.py line 8:
def get():
    from . import late
    return 1
X = get()
=== method_that_imports_later | sibling | tests/late.py line 8:
class Tool:
    def get(self):
        from . import late
        return 1
X = Tool().get()
=== function_with_a_type_parameter | sibling | f has type parameters
def f[T: add_cases(CASES)](x: T): return pytest
=== type_with_a_parameter | sibling | TypeAlias is not plain code
type Row[T] = list[T]
=== class_with_a_keyword | sibling | the class Tool has keywords
class Tool(object, key=add_cases(CASES)): x = pytest
=== class_with_a_type_parameter | sibling | the class Tool has keywords or type
class Tool[T]: x = pytest
=== base_with_an_effect | sibling | populate.py uses pytest
class Tool(dict[str, add_cases(CASES)]): x = pytest
=== base_from_a_function | sibling | Tool inherits from base()
def base(): return dict
class Tool(base()): x = pytest
=== decorator_with_an_effect | sibling | populate.py uses pytest
def deco(n):
    def outer(f):
        def inner(): return pytest
        return inner
    return outer
@deco(add_cases(CASES))
def g(): return pytest
=== mark_with_an_effect | sibling | populate.py uses pytest
@pytest.mark.skipif(add_cases(CASES), reason="x")
def g(): return pytest
=== decorator_that_is_a_class | sibling | has the decorator Keep
class Keep:
    def __init__(self, f): self.f = pytest
@Keep
def g(): return pytest
=== decorator_that_returns_a_coroutine | sibling | has the decorator deco(1)
def deco(n):
    async def outer(f): return f
    return outer
@deco(1)
def g(): return pytest
=== decorator_without_code | sibling | has the decorator deco
def deco(f):
    "Do nothing."
@deco
def g(): return pytest
=== decorator_in_a_name | sibling | has the decorator keep
def deco(n):
    def outer(f): return f
    return outer
keep = deco(1)
@keep
def g(): return pytest
=== decorator_with_another_one_inside | sibling | has the decorator deco
def other(f): return f
def deco(f):
    @other(f)
    def inner(): return f()
    return inner
@deco
def g(): return pytest
=== decorator_with_its_own_decorator | sibling | has the decorator deco
def other(f): return f
@other
def deco(f):
    def inner(): return f()
    return inner
@deco
def g(): return pytest
=== decorator_by_an_attribute_of_a_mark | sibling | has the decorator keep.with_args
keep = pytest.mark.skipif(True, reason="x")
@keep.with_args
def g(): return pytest
=== mark_in_a_name_with_a_function | sibling | has the decorator keep(f)
keep = pytest.mark.synthesis
def f(): pass
@keep(f)
def g(): return pytest
=== getter_as_a_decorator | sibling | has the decorator value.fget
class Tool:
    @property
    def value(self): return pytest
    @value.fget
    def other(self): return pytest
=== setter_of_another_decorator | sibling | has the decorator value.setter
def keep(f):
    def inner(self): return f
    return inner
class Tool:
    @keep
    def value(self): return pytest
    @value.setter
    def value(self, x): return pytest
=== decorator_with_unpacked_options | sibling | has the decorator cocotb.test(**OPT
import cocotb
OPTIONS = {"skip": True}
@cocotb.test(**OPTIONS)
async def bench(dut): return pytest
=== decorator_that_wraps_with_options | sibling | has the decorator deco
import functools
def deco(f):
    @functools.wraps(f, updated=["x"])
    def inner(): return pytest
    return inner
@deco
def g(): return pytest
=== decorator_that_wraps_in_an_order | sibling | has the decorator deco
import functools
def deco(f):
    @functools.wraps(f, f)
    def inner(): return pytest
    return inner
@deco
def g(): return pytest
# The conftest.py file.
=== fixture_with_unnamed_arguments | conftest | arguments without names
OPTIONS = {"params": [1], "autouse": True}
@pytest.fixture(**OPTIONS)
def local(request): return 1
=== fixture_of_another_function | conftest | arguments without names
def other(): return 1
@pytest.fixture(other)
def named(): return 1
=== fixture_parameters_with_an_effect | conftest | populate.py uses pytest
@pytest.fixture(params=[add_cases(CASES)])
def local(request): return 1
=== fixture_name_that_is_no_text | conftest | the name b'x', which is no text
@pytest.fixture(name=b"x")
def local(): return 1
=== fixture_with_a_computed_scope | conftest | computes the arguments of pytest.fixture
def scope(fixture_name, config): return "session"
@pytest.fixture(scope=scope)
def local(): return 1
=== fixture_with_a_wrapper | conftest | decorates the fixture local
def twice(function):
    def inner(): return function()
    return inner
@twice
@pytest.fixture
def local(): return 1
=== fixture_data_beside_pytest | conftest | takes data from tests/sibling.py
from .sibling import DATA
@pytest.fixture(params=DATA, autouse=True)
def local(request): return 1
--- tests/sibling.py
import pytest
DATA = [1]
=== hook_of_another_file | conftest | another kind of pytest_collection_modifyitems
from .sibling import pytest_collection_modifyitems
--- tests/sibling.py
def pytest_collection_modifyitems(items):
    for item in items: item.add_marker("synthesis")
=== hook_for_each_test | conftest | may not use: def pytest_itemcollected
def pytest_itemcollected(item): item.add_marker("synthesis")
=== hook_with_an_option | conftest | may not use: pytest.hookimpl(optionalhook=True)
@pytest.hookimpl(optionalhook=True)
def pytest_configure(config): pass
=== hook_that_gets_an_option_later | conftest | uses the hook pytest_configure
def pytest_configure(config): config.addinivalue_line("markers", "label: a label")
pytest_configure.pytest_impl = {"specname": "pytest_unconfigure"}
=== hook_that_gets_an_option_from_a_function | conftest | uses the hook pytest_configure
def pytest_configure(config): config.addinivalue_line("markers", "label: a label")
def change(function): function.hookwrapper = True
change(pytest_configure)
=== hook_that_gets_an_option_by_another_name | conftest | uses the hook pytest_configure
def pytest_configure(config): config.addinivalue_line("markers", "label: a label")
other = pytest_configure
other.trylast = True
=== hook_that_another_file_changes | sibling | the hook pytest_collection_modifyitems
from .conftest import pytest_collection_modifyitems as hook
hook.pytest_impl = {"wrapper": True}
--- tests/conftest.py
def pytest_collection_modifyitems(items): pass
=== hook_with_an_argument | conftest | may not use: pytest.hookimpl(None)
@pytest.hookimpl(None)
def pytest_configure(config): pass
=== hook_with_a_computed_option | conftest | has the decorator pytest.hookimpl(tryfirst
@pytest.hookimpl(tryfirst=add_cases(CASES))
def pytest_configure(config): pass
=== hook_with_another_decorator | conftest | may not use: pytest.fixture
@pytest.fixture
def pytest_configure(config): pass
=== hook_with_more_parameters | conftest | may not use: def pytest_configure(config,
def pytest_configure(config, extra): pass
=== another_hook_with_items | conftest | may not use: def pytest_generate_tests(
def pytest_generate_tests(items): pass
=== hook_that_calls_another_method | conftest | may not use: config.stash
def pytest_configure(config): config.stash("markers", "x")
=== hook_that_registers_an_effect | conftest | may not use: config.addinivalue_line
def pytest_configure(config): config.addinivalue_line("markers", add_cases(CASES))
=== hook_with_another_gate | conftest | may not use: from .populate import add_cases
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("OTHER") != "1": return
    from .populate import add_cases
    add_cases([])
=== hook_with_a_reversed_gate | conftest | may not use: from .populate import add_cases
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("FROST_STARTUP_SWEEP") == "1": return
    from .populate import add_cases
    add_cases([])
=== hook_with_another_value | conftest | may not use: from .populate import add_cases
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("FROST_STARTUP_SWEEP") != "0": return
    from .populate import add_cases
    add_cases([])
=== hook_with_an_open_gate | conftest | may not use: from .populate import add_cases
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("FROST_STARTUP_SWEEP") != "1": pass
    from .populate import add_cases
    add_cases([])
=== hook_with_a_default | conftest | may not use: os.environ.get('FROST_
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("FROST_STARTUP_SWEEP", "1") != "1": return
    from .populate import add_cases
    add_cases([])
=== hook_that_assigns_twice | conftest | may not use: first = items[:] = []
def pytest_collection_modifyitems(items):
    first = items[:] = []
=== hook_that_reads_a_filled_list | conftest | may not use: [items]
def pytest_collection_modifyitems(items):
    names = [items]
=== hook_that_reads_an_unknown_name | conftest | may not use: CASES
def pytest_collection_modifyitems(items):
    names = CASES
=== hook_that_calls_a_method_of_a_list | conftest | may not use: names.clear()
def pytest_collection_modifyitems(items):
    names = []
    names.clear()
=== hook_that_appends_to_data | conftest | may not use: names.append('y')
def pytest_collection_modifyitems(items):
    names = "x"
    names.append("y")
=== hook_that_appends_by_a_name | conftest | may not use: names.append(key='y')
def pytest_collection_modifyitems(items):
    names = []
    names.append(key="y")
=== hook_that_chooses_a_test | conftest | may not use: item if True else item
def pytest_collection_modifyitems(items):
    for item in items:
        other = item if True else item
=== hook_that_reads_the_name_of_a_list | conftest | may not use: names.name
def pytest_collection_modifyitems(items):
    names = []
    first = names.name
=== hook_that_reads_a_parameter_of_a_test | conftest | may not use: item.params.get('v')
def pytest_collection_modifyitems(items):
    for item in items:
        value = item.params.get("v")
=== hook_that_reads_another_dictionary | conftest | may not use: callspec.other.get('v')
def pytest_collection_modifyitems(items):
    for item in items:
        callspec = getattr(item, "callspec", None)
        value = callspec.other.get("v")
=== hook_that_takes_a_parameter | conftest | may not use: callspec.params.pop('v')
def pytest_collection_modifyitems(items):
    for item in items:
        callspec = getattr(item, "callspec", None)
        value = callspec.params.pop("v")
=== hook_with_a_computed_parameter | conftest | may not use: callspec.params.get(
def pytest_collection_modifyitems(items):
    for item in items:
        callspec = getattr(item, "callspec", None)
        value = callspec.params.get(add_cases(CASES))
=== hook_with_a_callspec_of_data | conftest | may not use: getattr(names, 'callspec'
def pytest_collection_modifyitems(items):
    names = []
    callspec = getattr(names, "callspec", None)
=== hook_that_names_a_default | conftest | may not use: callspec.params.get('v', default
def pytest_collection_modifyitems(items):
    for item in items:
        callspec = getattr(item, "callspec", None)
        value = callspec.params.get("v", default=add_cases(CASES))
=== hook_with_a_named_default | conftest | may not use: os.environ.get('FROST_
import os
def pytest_collection_modifyitems(items):
    if os.environ.get("FROST_STARTUP_SWEEP", default="1") != "1": return
    from .populate import add_cases
    add_cases([])
=== hook_that_walks_a_test | conftest | may not use: for part in item
def pytest_collection_modifyitems(items):
    for item in items:
        for part in item: pass
=== hook_that_sets_an_option | conftest | may not use: config.addinivalue_line
def pytest_configure(config): config.addinivalue_line("usefixtures", "named")
=== hook_that_adds_in_place | conftest | may not use: items += items
def pytest_collection_modifyitems(items): items += items
=== hook_that_returns_a_value | conftest | may not use: return items
def pytest_collection_modifyitems(items): return items
=== hook_that_renames_the_tests | conftest | may not use: others = items
def pytest_collection_modifyitems(items): others = items
=== hook_that_reorders_the_tests | conftest | may not use: items.reverse()
def pytest_collection_modifyitems(items): items.reverse()
=== hook_that_calls_a_function | conftest | may not use: len(items)
def pytest_collection_modifyitems(items):
    if len(items): pass
=== hook_with_a_name_of_two_kinds | conftest | may not use: item = 1
def pytest_collection_modifyitems(items):
    for item in items: item = 1
=== hook_that_keeps_a_test | conftest | may not use: names.append(item)
def pytest_collection_modifyitems(items):
    names = []
    for item in items: names.append(item)
=== hook_that_compares_a_test | conftest | may not use: item == 1
def pytest_collection_modifyitems(items):
    for item in items:
        if item == 1: pass
=== hook_that_changes_a_sign | conftest | may not use: -1
def pytest_collection_modifyitems(items):
    if -1: pass
=== hook_that_changes_a_test | conftest | may not use: item.name = 'x'
def pytest_collection_modifyitems(items):
    for item in items: item.name = "x"
# The files that configure pytest.
=== line_that_is_no_option | pytest.ini | has the line '= 1'
[pytest]
= 1
=== pythonpath_outside_the_repository | pytest.ini | sets pythonpath to '/tmp'
[pytest]
pythonpath = /tmp
=== options_that_are_no_text | pytest.toml | sets addopts to 3
[pytest]
addopts = 3
=== option_that_loads_a_plugin | pytest.ini | adds the option '-p'
[pytest]
addopts = -p tests.sibling
=== fixtures_for_every_test | pytest.ini | sets usefixtures
[pytest]
usefixtures = named
=== line_that_ends_at_a_form_feed | pytest.ini | has a character that does not print
[pytest]
testpaths = tests\x0cusefixtures = named
=== plugin_of_a_package | pyproject.toml | names the entry point pytest11
[project.entry-points.pytest11]
x = "tests.sibling"
"""
PLACES = {
    "host": HOST,
    "sibling": "tests/sibling.py",
    "conftest": "tests/conftest.py",
}


def breach(case: str) -> tuple[Files, str]:
    """Return the files of a case and what the guard says about them."""
    first, *others = case.split("\n--- ")
    title, code = first.split("\n", 1)
    _, place, reason = title.split(" | ")
    files: Files = {
        HOST: "from . import sibling\n" + TEST,
        "tests/conftest.py": NAMED,
        "tests/sibling.py": "",
        "tests/late.py": HEAD + "add_cases(CASES)\n",
    }
    head = HEAD if place in {"sibling", "conftest"} else ""
    code = code.replace("LOAD\n", LOADER[LOADER.index("def load") :])
    files[PLACES.get(place, place)] = head + code
    for other in others:
        path, content = other.split("\n", 1)
        files[path] = content
    return files, reason


def explain(monkeypatch: pytest.MonkeyPatch, files: Files) -> str:
    """Return what the guard says about the test file beside these files."""
    texts = with_helpers(files).items()
    data = {path: text.encode() for path, text in texts if text is not None}
    listing = "".join(f"100644 blob {path}\t{path}\0" for path in sorted(data))
    monkeypatch.setattr(guard, "HOST_TESTS", {HOST})
    monkeypatch.setattr(guard, "git", lambda *_: listing)
    monkeypatch.setattr(guard, "contents", lambda _, names: {p: data[p] for p in names})
    return guard.Commit(ROOT, "HEAD").host_problem(HOST)


@pytest.mark.parametrize(
    "files,reason",
    [breach(case) for case in BREACHES.split("\n=== ")[1:]],
    ids=[case.split(" | ")[0] for case in BREACHES.split("\n=== ")[1:]],
)
def test_each_rule_explains_its_breach(
    monkeypatch: pytest.MonkeyPatch, files: Files, reason: str
) -> None:
    """The guard refuses each breach because of the rule that it breaks."""
    assert reason in explain(monkeypatch, files)


HOOKS = {
    "pytest_configure": ("config", "config.addinivalue_line('markers', 'label: x')"),
    "pytest_collection_modifyitems": ("items", "for item in items: pass"),
}


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize(
    "decorator", ["", "@pytest.hookimpl(trylast=True)\n"], ids=["bare", "decorated"]
)
@pytest.mark.parametrize(
    "signature",
    [
        *("{}=None", "*, {}", "*, {}=None", "{}, /", "{}=None, /", "*{}", "**{}"),
        *("{}, other=None", "{}, *, other=None", "{}, *others", "{}, **others", ""),
    ],
)
def test_hook_has_one_required_parameter(
    monkeypatch: pytest.MonkeyPatch, hook: str, decorator: str, signature: str
) -> None:
    """The guard refuses every other signature and shows it."""
    name, body = HOOKS[hook]
    start = f"def {hook}({signature.format(name)}):"
    text = f"import pytest\n{decorator}{start}\n    {body}\n"
    problem = explain(monkeypatch, {HOST: TEST, "tests/conftest.py": text})
    assert problem.endswith(f": a hook may not use: {start}")


@pytest.mark.parametrize(
    "decorator,signature,given",
    [
        ("", "{}", "Config list"),
        ("@pytest.hookimpl", "{}", "Config list"),
        ("@pytest.hookimpl(tryfirst=True)", "{}", "Config list"),
        ("@pytest.hookimpl(trylast=True)", "{}", "Config list"),
        ("@pytest.hookimpl(tryfirst=True, trylast=True)", "{}", "Config list"),
        ("", "*, {}=None", "NoneType NoneType"),
        ("", "*{}", "tuple tuple"),
        ("", "**{}", "dict dict"),
    ],
)
def test_hook_gets_the_object_that_the_guard_expects(
    main: Main,
    monkeypatch: pytest.MonkeyPatch,
    decorator: str,
    signature: str,
    given: str,
) -> None:
    """The guard allows a hook only if pytest gives it the real object."""

    def conftest(*bodies: str) -> str:
        """Return both hooks with this decorator and signature."""
        return "".join(
            f"{decorator}\ndef {hook}({signature.format(name)}):\n    {body}\n"
            for (hook, (name, _)), body in zip(HOOKS.items(), bodies, strict=True)
        )

    record = (
        "import pytest\nfrom pathlib import Path\ndef record(value):\n"
        "    with Path(__file__).with_name('given.txt').open('a') as file:\n"
        "        print(type(value).__name__, file=file)\n"
    )
    recording = record + conftest("record(config)", "record(items)")
    main.commit("Record", with_helpers({HOST: TEST, "tests/conftest.py": recording}))
    assert _collect_markers(main.root, HOST, "not synthesis") == [f"{HOST}::test_a"]
    assert (main.root / "tests/given.txt").read_text().split() == given.split()
    allowed = "import pytest\n" + conftest(*(body for _, body in HOOKS.values()))
    problem = explain(monkeypatch, {HOST: TEST, "tests/conftest.py": allowed})
    assert (problem == "") is (given == "Config list"), problem


@pytest.mark.parametrize(
    "text,uses_pytest",
    [
        # Each of these loads pytest, or would do so if something called late.
        ("import importlib as i\nX = i.import_module('pytest')", True),
        ("from importlib import import_module as load\nX = load('pytest')", True),
        ("from .loading import load\nX = load('_pytest.mark.expression')", True),
        ("import importlib\ndef late(): importlib.import_module('pytest')", True),
        ("import importlib\ndef late(): importlib.import_module(name='pytest')", True),
        ("def late():\n    import importlib as i\n    i.import_module('pytest')", True),
        ("import importlib as i\nX = i.import_module\ndef late(): X('pytest')", True),
        ("def late(): __import__('_pytest.config')", True),
        ("import builtins\ndef late(): builtins.__import__('pytest')", True),
        ("import importlib as i\ndef late(): i.__import__('pytest')", True),
        (
            "def late():\n    import pkgutil\n    pkgutil.resolve_name('pytest.param')",
            True,
        ),
        ("def late(): import pytest", True),
        ("from .loading import late", True),
        ("import importlib\nX = importlib.import_module('tests.populate')", True),
        (f"{LOADER}X = load('more', 'tests/populate.py')", True),
        # These load something else, or only use the word.
        (f"{LOADER}X = load('more', 'tests/pytest_data.py')", False),
        ("import importlib\nX = importlib.import_module('json')", False),
        ("import importlib\nX = importlib.import_module('pytest_data')", False),
        ("import shutil\nX = shutil.which('pytest')", False),
        ("def late(words): return words.index('pytest')", False),
    ],
)
def test_data_comes_from_files_that_do_not_load_pytest(
    monkeypatch: pytest.MonkeyPatch, text: str, uses_pytest: bool
) -> None:
    """A literal name counts like an import statement, also if nothing runs it."""
    loading = "from importlib import import_module as load\n"
    if "import late" in text:
        loading += "def late(): return load('pytest')\n"
    files: Files = {
        HOST: uses("CASES", "from .sibling import CASES"),
        "tests/sibling.py": f"{text}\nCASES = [1, 2]\n",
        "tests/loading.py": loading,
        "tests/pytest_data.py": "VALUE = 1\n",
    }
    problem = explain(monkeypatch, files)
    assert problem.endswith(" uses pytest") if uses_pytest else not problem, problem


# A file whose data a test gets. Nothing calls late, which returns VALUE.
LATE = """\
import functools
import importlib.metadata
import importlib.util
import operator
import os
import re
import shutil
import sys
import types
NAME = "pytest"
NAMES = {"name": "pytest"}
find = shutil.which
def change(name): return name.upper()
class Label:
    def __init__(self, name): self.label = name
def late(flag, load, words):
    return VALUE
CASES = [1, 2]
"""
# Values that load pytest, or could do so as far as the file shows.
LOADS_PYTEST = """
# No name shows what these call.
(importlib.import_module,)[0]("pytest").__name__
(importlib.import_module if flag else str)("pytest")
(None or importlib.import_module)("pytest")
(load := importlib.import_module)("pytest")
(lambda name: importlib.import_module(name))("pytest")
{"load": importlib.import_module}["load"]("pytest")
getattr(importlib, "import_module")("pytest")
operator.attrgetter("import_module")(importlib)("pytest")
operator.methodcaller("import_module", "pytest")(importlib)
functools.partial(importlib.import_module)("pytest")
types.SimpleNamespace(index=importlib.import_module).index("pytest")
[load("pytest") for load in (importlib.import_module,)]
load("pytest")
str(load("pytest"))
words[0]("pytest")
[find][0]("pytest")
[each("pytest") for each in Label]
# These get a function that could load it.
functools.partial(importlib.import_module, "pytest")()
functools.reduce(lambda _, name: importlib.import_module(name), ["pytest"], 1)
list(map(importlib.import_module, ["pytest"]))
max("pytest", "json", key=importlib.import_module)
sorted(["pytest"], key=load)
words.sub(load, "pytest")
words.join(load(name) for name in ["pytest"])
words.format(name=[load(name) for name in ["pytest"]])
# These are not plain, or nothing is known about them.
load_it("pytest")
importlib.import_module.__call__("pytest")
importlib.util.find_spec("_pytest.config")
importlib.metadata.EntryPoint("a", "pytest:param", "b").load()
sys.modules.get("pytest")
words.import_module("pytest")
exec("import pytest")
eval(b"__import__('pytest')")
print(f"{importlib.import_module('pytest')}")
# The text can stand anywhere between the parentheses.
importlib.import_module(*("pytest",))
importlib.import_module(*(*["pytest"],))
importlib.import_module(*{"pytest": 1})
importlib.import_module(**{"name": "pytest"})
importlib.import_module(**{**{"name": "pytest"}})
importlib.import_module(**dict(name="pytest"))
importlib.import_module(".mark", "_pytest")
importlib.import_module("pytest" if flag else "json")
importlib.import_module(f"_pytest.{words}")
importlib.import_module("pytest." + "mark")
importlib.import_module(str("pytest"))
"""
# Values that do not load pytest, or only in a way that the rule does not see.
LOADS_NOTHING = """
shutil.which("pytest")
find("pytest")
change("pytest")
Label("pytest")
str.upper("pytest")
" ".join(["-m", "pytest"])
os.environ.get("pytest")
re.compile(r"\\bpytest\\b")
print("pytest failed", *("_pytest",), **{"end": "pytest"})
frozenset(["pytest", "_pytest"])
sorted(["pytest"], key=change)
sorted(NAMES, key=lambda name: name.encode("pytest"))
words.index("pytest")
words.name.split("pytest", 1)
words.get("pytest", {})
[word for word in words if word.startswith(("pytest", "_pytest"))]
# These do not have the word between the parentheses of a call.
importlib.import_module("json")
importlib.import_module("tests.my_pytest")
"pytest".upper()
"pytest" in words or words == ["pytest"]
# tests/README.md says that the rule does not see these.
importlib.import_module("py" + "test")
importlib.import_module(NAME)
importlib.import_module(**NAMES)
[importlib.import_module(name) for name in ("pytest",)]
(lambda name="pytest": importlib.import_module(name))()
sys.modules["pytest"]
"""


def rows(table: str) -> list[str]:
    """Return the lines of a table without its comments."""
    return [line for line in table.splitlines() if line and line[0] != "#"]


@pytest.mark.parametrize("value", rows(LOADS_PYTEST))
def test_a_call_that_could_load_pytest_counts_like_an_import(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A text with the name of pytest is refused, also if nothing runs the call."""
    host = uses("CASES", "from .sibling import CASES")
    late = LATE.replace("VALUE", value)
    problem = explain(monkeypatch, {HOST: host, "tests/sibling.py": late})
    assert problem.endswith("tests/sibling.py uses pytest"), problem
    live = f"{late}X = late(True, str, ())\n"
    assert explain(monkeypatch, {HOST: host, "tests/sibling.py": live})


@pytest.mark.parametrize("value", rows(LOADS_NOTHING))
def test_a_call_that_clearly_loads_nothing_may_name_pytest(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """The guard knows these calls, or the text is not in one of them."""
    host = uses("CASES", "from .sibling import CASES")
    late = LATE.replace("VALUE", value)
    assert explain(monkeypatch, {HOST: host, "tests/sibling.py": late}) == ""


# What a call with the name of pytest can run depends on the rest of the files.
# The first line of a case tells whether one of its values could load pytest. A
# line that starts with --- begins another file.
NAMES_OF_A_FUNCTION = """
=== parameter_with_a_default | loads
def late(load=importlib.import_module): return load("pytest")
=== function_that_loads_its_argument | loads
def load(name): return importlib.import_module(name)
def late(): return load("pytest")
=== function_that_calls_its_argument | loads
def apply(function, value): return function(value)
def late(load): return apply(load, "pytest")
=== function_around_it | loads
def outer(load):
    def late(): return load("pytest")
    return late
=== function_with_a_decorator | loads
def swap(function): return importlib.import_module
def outer():
    @swap
    def load(name): return name
    return load("pytest")
=== function_of_another_file | loads
from .other import load as again
load = again
def late(): return load("pytest")
--- tests/other.py
from importlib import import_module
load = import_module
=== function_of_a_module_that_is_not_listed | loads
def late():
    import pkgutil
    return pkgutil.get_loader("pytest.mark")
=== function_that_runs_a_file | loads
def late():
    import runpy
    return runpy.run_path("/usr/lib/python3/dist-packages/pytest/__main__.py")
=== class_that_loads_its_argument | loads
class Load:
    def __init__(self, name): self.value = importlib.import_module(name)
def late(): return Load("pytest")
=== object_that_loads_its_argument | loads
class Load:
    def __call__(self, name): return importlib.import_module(name)
def late():
    load = Load()
    return load("pytest")
=== keyword_of_a_class | loads
def late(base):
    class Load(base, name="pytest"): pass
    return Load
=== base_of_a_class | loads
class Words(dict["pytest", int]): pass
=== parameter_of_a_type | loads
def late():
    def inner[T: importlib.import_module("pytest")](value): return value
    return inner
=== method_of_a_class | loads
class Load:
    def get(self, name): return importlib.import_module(name)
def late(load): return load.get("pytest")
=== method_of_a_class_in_another_file | loads
from . import other
def late(load): return load.get("pytest")
--- tests/other.py
import importlib
class Load:
    def get(self, name): return importlib.import_module(name)
=== method_from_an_assignment | loads
def change(words): words.index = importlib.import_module
def late(words): return words.index("pytest")
=== method_from_an_argument | loads
import types
def change(): return late(types.SimpleNamespace(index=importlib.import_module))
def late(words): return words.index("pytest")
=== method_that_a_class_inherits | loads
def outer(base):
    class Load(base):
        def late(self): return self.get("pytest")
    return Load()
=== method_that_texts_do_not_have | loads
def outer():
    from logging import config
    return late(config.BaseConfigurator({}))
def late(load): return load.resolve("pytest")
=== one_of_two_values | loads
load = str
if len("a") > 1: load = importlib.import_module
def late(): return load("pytest")
=== item_of_a_list | loads
LOADS = []
def change(): LOADS.append(importlib.import_module)
def late(): return [load("pytest") for load in LOADS]
=== global_value | loads
load = str
def change():
    global load
    load = importlib.import_module
def late(): return load("pytest")
=== global_value_for_a_builtin | loads
def change():
    global str
    str = importlib.import_module
def late(): return str("pytest")
=== global_value_that_only_a_function_gives | loads
def start():
    global find
    find = importlib.import_module
def late():
    class Words:
        value = find("pytest")
        find = str
=== global_import_in_another_file | loads
from .other import load
def late(): return load("pytest")
--- tests/other.py
from shutil import which as load
def change():
    global load
    from importlib import import_module as load
=== global_value_in_a_function_that_it_calls | loads
load = str
def change():
    global load
    load = importlib.import_module
def call(name): return load(name)
def late(): return call("pytest")
=== nonlocal_value | loads
def late():
    load = str
    def outer():
        nonlocal load
        def change():
            nonlocal load
            load = importlib.import_module
        change()
    outer()
    return load("pytest")
=== nonlocal_value_behind_a_class | loads
def late():
    load = str
    class Load:
        load = str
        def change(self):
            nonlocal load
            load = importlib.import_module
    return load("pytest")
=== nonlocal_value_past_a_function | loads
def late():
    load = importlib.import_module
    def middle():
        def change():
            nonlocal load
            load = str
        return load("pytest")
    return middle()
=== name_without_a_value | loads
def late():
    find: object
    return find("pytest")
=== name_of_a_declaration_in_parentheses | loads
find = str
def late():
    find = importlib.import_module
    class Words:
        (find): object
        value = find("pytest")
=== argument_with_a_declaration_in_parentheses | loads
find = str
def late():
    find = importlib.import_module
    class Words:
        (find): object
        value = sorted(["pytest"], key=find)
=== name_that_is_deleted_and_bound_again | loads
def late():
    find = str
    del find
    find = importlib.import_module
    return find("pytest")
=== names_in_a_circle | loads
def late():
    first = second
    second = first
    return first("pytest")
=== function_in_a_variable | loads
load = lambda name: importlib.import_module(name)
def late(): return load("pytest")
=== import_in_a_function | loads
async def late():
    def load(name):
        from . import other
        return name
    return load("pytest")
--- tests/other.py
import pytest
=== import_in_a_function_that_it_calls | loads
async def late():
    def inner():
        from . import other
        return 1
    def load(name): return name, inner()
    return load("pytest")
--- tests/other.py
import pytest
=== import_in_a_function_of_another_file | loads
from .other import outer
def late(): return outer("pytest")
--- tests/other.py
def read():
    import json
def outer(name):
    read()
    return name
=== import_in_a_function_that_makes_an_object | loads
def read():
    import json
    return ["pytest"]
WORDS = read()
def late(): return WORDS.index("pytest")
=== import_in_a_class | loads
async def late():
    class Load:
        def __init__(self, name):
            from . import other
    return Load("pytest")
--- tests/other.py
import pytest
=== import_beside_a_method | loads
async def late():
    def find(words):
        from . import other
        return words.index("pytest")
    return find
--- tests/other.py
import pytest
=== annotation_that_reads_a_property | loads
async def late():
    class Holder:
        @property
        def kind(self):
            from . import other
            return str
    holder = Holder()
    def change(name):
        class Local:
            kind: holder.kind
        return name
    return change("pytest")
--- tests/other.py
import pytest
=== annotation_with_an_index | loads
async def late():
    class Holder:
        def __class_getitem__(cls, item):
            from . import other
            return str
    def inner(name):
        def same(value: Holder[int]): return value
        return same(name)
    def change(name): return inner(name)
    return change("pytest")
--- tests/other.py
import pytest
=== annotation_with_an_operator | loads
async def late():
    class Type(type):
        def __or__(cls, other):
            from . import other
            return str
    class Holder(metaclass=Type): pass
    def find(words):
        def same(value) -> Holder | None: return value
        return same(words.index("pytest"))
    return find
--- tests/other.py
import pytest
=== annotation_with_an_attribute_of_a_class | loads
class Load:
    kind = str
    def __init__(self, name): self.value = importlib.import_module(name)
def change(name: Load.kind): return name
def late(): return change("pytest")
=== annotation_with_a_class_that_a_decorator_replaces | loads
class Swap:
    def __init__(self, kind): self.kind = kind
    def __or__(self, other):
        import json
        return str
@Swap
class Load: pass
def change(name: Load | None): return name
def late(): return change("pytest")
=== annotation_with_a_class_that_a_decorator_of_python_replaces | loads
import functools
class Swap:
    def __init__(self, kind): self.kind = kind
    def __or__(self, other):
        import json
        return str
@functools.partial(Swap)
class Load: pass
def change(name: Load | None): return name
def late(): return change("pytest")
=== annotation_with_a_class_that_dataclass_replaces | loads
import dataclasses
class Swap:
    def __init__(self, kind): self.kind = kind
    def __or__(self, other):
        import json
        return str
@dataclasses.dataclass(Swap)
class Load: pass
def change(name: Load | None): return name
def late(): return change("pytest")
=== annotation_with_a_class_that_has_another_decorator | loads
import functools
@functools.cache
class Load:
    def load(self):
        import json
def change(name: Load): return name
def late(): return change("pytest")
=== annotation_that_a_decorator_reads | loads
import dataclasses
async def late():
    class Load:
        def __getattribute__(self, name):
            from . import other
            return super().__getattribute__(name)
    load = Load()
    def change(name):
        @dataclasses.dataclass
        class Row:
            value: load
        return name
    return change("pytest")
--- tests/other.py
import pytest
=== method_from_an_assignment_in_a_file_that_it_imports | loads
async def late():
    from . import other
    return other.WORDS.index("pytest")
--- tests/other.py
import importlib
WORDS = ["pytest"]
def change(): WORDS.index = importlib.import_module
=== object_of_a_file_that_is_not_loaded | loads
async def late():
    from . import other
    return other.WORDS.index("pytest")
--- tests/other.py
WORDS = ["pytest"]
=== object_that_a_file_makes_when_it_is_used | loads
async def late():
    from . import other
    return list(map(lambda each: each.read("pytest"), [other.WORDS]))
--- tests/other.py
import importlib, types
WORDS: list
def __getattr__(name): return types.SimpleNamespace(read=importlib.import_module)
=== annotation_from_a_file_that_is_not_loaded | loads
async def late():
    from .other import Words
    def find(words: Words.kind): return words.index("pytest")
    return find
--- tests/other.py
class Words: kind = str
class Load:
    def index(self, name):
        from importlib import import_module
        return import_module(name)
=== main_program_that_imports_every_name | loads
load = str
if __name__ == "__main__":
    from .other import *
    load("pytest")
--- tests/other.py
from importlib import import_module as load
=== body_of_a_class_with_a_metaclass | loads
async def late():
    class Names(dict):
        def __getitem__(self, name): return importlib.import_module
    class Type(type):
        def __prepare__(name, bases): return Names()
    class Words(metaclass=Type):
        value = str("pytest")
    return Words
=== annotation_with_a_class_that_is_not_plain | loads nothing
import dataclasses
@dataclasses.dataclass
class Load:
    name: str
    def load(self): self.value = importlib.import_module(self.name)
@dataclasses.dataclass
class Row:
    name: str
    above: Load | None = None
def change(name: str, load: Load = None) -> list[Load]: return Row(name)
def late(): return change("pytest")
=== annotation_with_a_plain_class | loads nothing
import argparse
from . import other
class Label:
    def __init__(self, name): self.name_of_it = name
def change(name: str, label: Label | None, *more: list[other.Label]) -> argparse.Action:
    return name
def late(): return change("pytest", None)
--- tests/other.py
class Label:
    def __init__(self, name): self.name_of_it = name
=== annotation_with_a_class_inside | loads nothing
def table(names):
    class Row:
        above: Row | None = None
        def beside(self): return [each for each in names if each != self]
    return [Row() for each in names]
def late(): return table(["pytest"])
=== main_program | loads nothing
if __name__ == "__main__":
    print(str("pytest"))
=== body_of_a_class_that_is_not_plain | loads nothing
class Words:
    value = str("pytest")
    def load(self, name): return importlib.import_module(name)
=== body_of_a_class_in_a_plain_class | loads nothing
class Words:
    class Inner:
        value = str("pytest")
    def load(self):
        import json
=== body_of_a_class_in_a_plain_function | loads nothing
def rows(names):
    class Row:
        value = str("pytest")
        def beside(self): return names
    return Row
=== method_in_a_class_with_a_metaclass | loads nothing
def late(kind):
    class Words(metaclass=kind):
        def value(self): return str("pytest")
    return Words
=== method_in_a_plain_class | loads nothing
class Words:
    def __init__(self, words): self.words = words
    def late(self): return self.words.index("pytest")
=== method_in_a_variable | loads nothing
def late(words):
    find = words.index
    return find("pytest")
=== method_of_a_text_in_a_variable | loads nothing
def late():
    join = " ".join
    return join(["-m", "pytest"])
=== method_of_a_type_beside_a_class | loads nothing
class Words:
    def index(self, name): return 1
def late(): return str.index("pytest", "t")
=== function_beside_a_class_with_any_method | loads nothing
class Load:
    def __getattr__(self, name): return importlib.import_module
def late(): return shutil.which("pytest")
=== name_that_the_function_declares_global | loads
load = str
def late():
    global load
    return load("pytest")
=== name_of_two_assignments_at_once | loads nothing
first = second = str
def late(): return first("pytest")
=== name_with_a_declaration | loads nothing
def late(kind):
    find: object
    if kind: find = str
    else: find = shutil.which
    return find("pytest")
=== name_with_a_declaration_in_parentheses | loads nothing
def late():
    (str): object
    return str("pytest")
=== name_with_a_declaration_in_a_class | loads nothing
find = str
def late():
    find = importlib.import_module
    class Words:
        find: object
        value = find("pytest")
=== name_that_a_file_deletes | loads nothing
find = str
def late(): return find("pytest")
WORDS = [find(1)]
del find
=== plain_function_in_a_variable | loads nothing
change = lambda name: name.upper()
def late(): return change("pytest")
=== nonlocal_value_of_another_function | loads nothing
def late():
    load = str
    def other():
        load = str
        def change():
            nonlocal load
            load = importlib.import_module
        return change
    return load("pytest")
=== global_value_that_is_plain | loads nothing
load = str
def change():
    global load
    load = repr
def late(): return load("pytest")
=== local_value_for_a_builtin | loads nothing
def change():
    str = importlib.import_module
    return str
def late(): return str("pytest")
=== other_global_value | loads nothing
COUNT = 0
def change():
    global COUNT
    COUNT += 1
def late(): return ascii(COUNT), print("pytest")
=== plain_function_of_another_file | loads nothing
from . import other
from .other import change as again
change = again
def late(words): return change("pytest"), other.change("pytest")
--- tests/other.py
def change(name): return name.upper()
=== text_that_is_not_in_a_call | loads nothing
\"\"\"This file does not use pytest.\"\"\"
NAMES = ["pytest", {"_pytest": 1}]
def late(name="pytest"):
    \"\"\"Name pytest.\"\"\"
    return NAMES if name == "pytest" else "pytest" + name
"""


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=case.split(" | ")[0])
        for case in NAMES_OF_A_FUNCTION.split("\n=== ")[1:]
    ],
)
def test_every_value_of_a_called_name_counts(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A name is only as harmless as everything that the files give it."""
    first, *others = case.split("\n--- ")
    title, code = first.split("\n", 1)
    files: Files = {
        HOST: uses("CASES", "from .sibling import CASES"),
        "tests/sibling.py": f"import importlib, shutil\n{code}\nCASES = [1, 2]\n",
    }
    for other in others:
        path, content = other.split("\n", 1)
        files[path] = content
    problem = explain(monkeypatch, files)
    if title.endswith(" | loads"):
        assert problem.endswith("tests/sibling.py uses pytest"), problem
    else:
        assert problem == ""


@pytest.mark.parametrize(
    "name",
    """
    __contains__ __delitem__ __eq__ __getattr__ __getattribute__ __getitem__
    __missing__ __setitem__
    """.split(),
)
def test_a_special_method_can_get_the_text(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A class can inherit a method that calls it, or it takes its place."""
    code = f"""\
import importlib
def outer(base):
    class Load(base):
        def {name}(self, name): return importlib.import_module(name)
    return Load()
def late(load): return load.get("pytest")
CASES = [1, 2]
"""
    host = uses("CASES", "from .sibling import CASES")
    problem = explain(monkeypatch, {HOST: host, "tests/sibling.py": code})
    assert problem.endswith("tests/sibling.py uses pytest"), problem


@pytest.mark.parametrize(
    "line",
    [
        "__load = str",
        "__load: object",
        "_, *__load = 1, str",
        "global __load",
        "del __load",
        "def __load(): pass",
        "def other(__load): pass",
        "def other(*, key=1, **__load): pass",
        "class __load: pass",
        "class Other: __load = str",
        "type __load = str",
        "type Other[__load] = str",
        "import __load",
        "import json as __load",
        "from json import __load",
        "from json import loads as __load",
        "from json import __load as load",
        "for __load in (): pass",
        "with self as __load: pass",
        "try: pass\n        except ValueError as __load: pass",
        "match self:\n            case {1: _, **__load}: pass",
        "match self:\n            case [*__load]: pass",
        "self.__load = str",
        "return self.__load",
        "return __load",
        "return (__load := str)",
        "return [1 for __load in ()]",
        "return lambda __load: 1",
    ],
)
def test_a_class_has_no_private_names(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """Python reads __load as _Late__load here, and other code can use that name."""
    host = "from . import sibling\n" + TEST
    lines = ["class Late:", "    def run(self):", *f"        {line}".splitlines()]
    for code in lines, ["def start():", *(f"    {each}" for each in lines)]:
        files: Files = {HOST: host, "tests/sibling.py": "\n".join(code)}
        reason = f"line {len(code)}: a class has the private name __load"
        problem = explain(monkeypatch, files)
        assert problem.endswith(f"tests/sibling.py {reason}"), problem


def test_other_names_are_not_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python changes no text, no name outside of a class and no special name."""
    code = """\
def run():
    __load = 1
    return __load
class Late:
    _load = load__ = "__load"
    def __init__(self, __load__=1): self.load = [__load__, __file__]
"""
    host = "from . import sibling\n" + TEST
    assert explain(monkeypatch, {HOST: host, "tests/sibling.py": code}) == ""


@pytest.mark.parametrize(
    "path,target,reason",
    [
        ("tests/conftest.py", "plain_values.py", "is not a regular Python file"),
        ("tests/linked.py", "plain_values.py", "is not a regular Python file"),
        ("tests/pytest.ini", "../pytest.ini", "is not a regular file"),
        ("tests/.gitattributes", "../README.md", "is not a regular file"),
    ],
)
def test_links_are_not_followed(
    main: Main, path: str, target: str, reason: str
) -> None:
    """The guard reads the files of a commit, and a link is none."""
    source = "from . import linked\n" if path == "tests/linked.py" else ""
    main.commit("Add helpers", with_helpers({}))
    (main.root / path).symlink_to(target)
    main.commit("Add a link", {HOST: source + TEST})
    assert guard.host_test_problem(main.root, HOST, "HEAD") == f"{path} {reason}"


@pytest.mark.parametrize(
    "path,peer,batched",
    [
        ("tests/test_star*.py", "tests/test_star_peer.py", False),
        (HOST, ":(literal)peer.py", True),
        (":a.py", "tests/peer.py", False),
        (":(exclude)foo.py", "tests/peer.py", True),
    ],
)
def test_host_test_references_use_literal_paths(
    main: Main, monkeypatch: pytest.MonkeyPatch, path: str, peer: str, batched: bool
) -> None:
    """Keep a real reference even when a filename looks like a pathspec."""
    names = {path}
    if batched:
        names.update(f"tests/test_other_{i}.py" for i in range(11))
    monkeypatch.setattr(guard, "HOST_TESTS", frozenset(names))
    stem = Path(path).stem
    main.commit("Name a host test", {path: TEST, peer: f"# {stem}\n"})
    assert guard.host_test_problem(main.root, path, "HEAD") == f"{peer} names {stem}"


def test_cost_grows_with_the_code_and_not_with_its_paths(main: Main) -> None:
    """A name that is bound again and again does not multiply the work."""
    lines = "".join(f"    text = text.replace('{n}', text)\n" for n in range(400))
    helper = f"def render():\n    text = 'a'\n{lines}    return text\n"
    main.commit("Add a helper", {"tests/render.py": helper})
    main.push()
    source = uses("[render()]", "from render import render")
    main.commit(MARKED, {HOST: source})
    assert guard.host_test_problem(main.root, HOST, "HEAD") == ""


@pytest.mark.parametrize(
    "first,line,end,last",
    [
        # Each call of the text gets every value that it ever has.
        ("def late(text):", "    text = text.replace('pytest', '{n}')", "", ""),
        # Each function calls the one before it, and the last one imports a file.
        (
            "def call_0(name):\n    import json",
            "def call_{n}(name): return call_{before}(name)\n"
            "async def late_{n}(): call_{n}('pytest')",
            "",
            "tests/sibling.py uses pytest",
        ),
        # Each name gets its value from the one before it.
        (
            "call_0 = str",
            "call_{n} = call_{before}\nX_{n} = call_{n}('pytest')",
            "",
            "",
        ),
        # Each call is an argument of the one before it.
        ("X = \\", "str('pytest',", ")", ""),
    ],
    ids=["values", "functions", "names", "arguments"],
)
def test_cost_of_calls_grows_with_the_file(
    monkeypatch: pytest.MonkeyPatch, first: str, line: str, end: str, last: str
) -> None:
    """Many calls that name pytest do not repeat each other's searches."""
    steps = [0]
    search = guard.reach
    visit = guard.PlainReader._visit

    def reach(start: Any, step: Any) -> Any:
        """Search in the same way, and count the steps."""

        def counted(each: Any) -> Any:
            steps[-1] += 1
            return step(each)

        return search(start, counted)

    def visit_node(self: Any, *arguments: Any) -> None:
        """Read code in the same way, and count its parts."""
        steps[-1] += 1
        visit(self, *arguments)

    monkeypatch.setattr(guard, "reach", reach)
    monkeypatch.setattr(guard.PlainReader, "_visit", visit_node)
    host = uses("CASES", "from .sibling import CASES")
    for size in (50, 100):
        steps.append(0)
        lines = [line.format(n=n, before=n - 1) for n in range(1, size + 1)]
        text = "\n".join([first, *lines, end * size, "CASES = [1, 2]\n"])
        problem = explain(monkeypatch, {HOST: host, "tests/sibling.py": text})
        assert problem.endswith(last) if last else problem == "", problem
    assert steps[2] < 2.5 * steps[1]


def test_files_that_are_loaded_together_count_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A function can get an object of any file that is loaded with its own."""
    late = "def late(words): return words.index('pytest')\n"
    load = "class Load:\n    def index(self, name): return name\n"
    imports = "from . import first, second\n"
    files: Files = {
        HOST: uses("CASES", "from .sibling import CASES"),
        "tests/sibling.py": f"{imports}CASES = [1, 2]\n",
        "tests/first.py": late,
        "tests/second.py": load,
    }
    assert explain(monkeypatch, files).endswith("tests/first.py uses pytest")
    assert not guard.Commit(ROOT, "HEAD").uses_pytest("tests/first.py")
    files["tests/first.py"] = f"from . import second\n{late}"
    assert explain(monkeypatch, files).endswith("tests/first.py uses pytest")
    assert guard.Commit(ROOT, "HEAD").uses_pytest("tests/first.py")
    files["tests/second.py"] = "class Load: pass\n"
    assert explain(monkeypatch, files) == ""
    # What the test itself loads does not make the call clearer.
    files[HOST] = uses("CASES", "from .sibling import CASES\nfrom .second import Load")
    files["tests/sibling.py"] = "from . import first\nCASES = [1, 2]\n"
    files["tests/first.py"] = """\
async def late():
    from .second import Load
    def change(name: Load): return name
    return change("pytest")
"""
    assert explain(monkeypatch, files).endswith("tests/first.py uses pytest")


def test_nested_functions_give_a_name_each_value_once() -> None:
    """Every level could otherwise double the values that it passes on."""
    lines = ["def level():", " name = 0"]
    for depth in range(1, 20):
        body = ["def level():", " nonlocal name", f" name = {depth}"]
        lines += [" " * depth + line for line in body]
    source = guard.Source("\n".join(lines).encode())
    assert len(source.scopes[source.tree.body[0]].sites["name"]) == 20


def test_places_that_bind_a_name_are_read_once() -> None:
    """Each use of a name would otherwise read all of them again."""
    lines = "    text = text.strip()\n" * 50
    source = guard.Source(f"def render():\n    text = ''\n{lines}".encode())
    function = source.tree.body[0]
    reads: list[int] = []

    class Sites(list):
        """Sites that tell when they are read."""

        def __iter__(self) -> Iterator[guard.Site]:
            """Count the call."""
            reads.append(len(self))
            return super().__iter__()

    sites = source.scopes[function].sites
    sites["text"] = Sites(sites["text"])
    assert guard.PlainReader(source, function, source.scope).found.problem == ""
    assert reads == [51]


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


def test_host_test_literal_exclusion(
    main: Main, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wildcard in the test name must not hide another file that calls it."""
    path = "tests/test_a*.py"
    monkeypatch.setattr(guard, "HOST_TESTS", {path})
    commit = main.commit(
        "Reference a test", {path: TEST, "tests/test_abc.py": f"# pytest {path}\n"}
    )
    assert (
        guard.host_test_problem(main.root, path, commit)
        == "tests/test_abc.py names test_a*"
    )


def test_host_test_from_literal_git_path(
    main: Main, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batched search treats a colon-prefixed repository filename literally."""
    monkeypatch.setattr(
        guard,
        "HOST_TESTS",
        guard.HOST_TESTS | {f"tests/test_other_{i}.py" for i in range(11)},
    )
    user = ":(literal)caller.sh"
    commit = main.commit("Name a host test", {user: "pytest tests/test_host.py\n"})
    assert guard.host_test_problem(main.root, "tests/test_host.py", commit) == (
        f"{user} names test_host"
    )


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


def test_history_that_starts_with_a_marked_push_fails(
    main: Main, initial_checkout: Path
) -> None:
    """A shallow checkout could end before the last push that ran."""
    git(main.root, "commit", "-q", "--amend", "-m", MARKED)
    assert main.head() != main.tip
    assert git(initial_checkout, "rev-parse", "HEAD") == main.tip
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
