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

import subprocess
from pathlib import Path

import pytest

import ci_landing_guard as guard
from ci_matrix import workflow

ROOT = Path(__file__).resolve().parents[1]
MARKED = "Explain the caches [no-rtl]"
FILES = {
    ".github/workflows/ci.yml": "run: pytest tests/test_dispatch.py\n",
    "README.md": "# FROST\n",
    "docs/guide.txt": "guide\n",
    "hw/README.md": "# RTL\n",
    "hw/rtl/cpu.sv": "module cpu; endmodule\n",
    "perf-modeling/results/run.json": "{}\n",
    "tests/README.md": "Run test_host.py and test_other_host.py.\n",
    "tests/helper.py": "import test_imported\n",
    "tests/test_dispatch.py": "def test_a(): pass\n",
    "tests/test_host.py": "def test_a(): pass\n",
    "tests/test_imported.py": "def test_a(): pass\n",
    "tests/test_marked.py": "@pytest.mark.slow\ndef test_a(): pass\n",
    "tests/test_module_mark.py": "pytestmark = [marks]\n",
}


def git(root: Path, *arguments: str) -> str:
    """Run Git in a test repository and return its output."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(
        ["git", "-C", str(root), *identity, *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def land(root: Path, message: str, **changes: str | None) -> str:
    """Commit a change of the given files, or of none, and return the commit."""
    for path, text in changes.items():
        if text is None:
            (root / path).unlink()
        else:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def main(tmp_path: Path) -> Path:
    """Create a repository with one landing that has no marker."""
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q")
    land(root, "Add the core", **FILES)
    return root


def check(root: Path, before: str, head: str = "HEAD") -> int:
    """Run the check as CI does."""
    return guard.main(["--before", before, "--head", head, "--root", str(root)])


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
        # Only the host test job runs these.
        ("tests/test_host.py", "def test_b(): pass\n"),
        ("tests/test_host.py", None),
        ("tests/test_added.py", "def test_a(): pass\n"),
    ],
)
def test_documentation_and_host_tests_pass(
    main: Path, path: str, text: str | None
) -> None:
    """A marked push may change files that no simulation or proof reads."""
    before = git(main, "rev-parse", "HEAD")
    land(main, MARKED, **{path: text})
    assert check(main, before) == 0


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
    # Named by the workflow, imported by a helper, or selected for other jobs.
    "tests/test_dispatch.py",
    "tests/test_imported.py",
    "tests/test_marked.py",
    "tests/test_module_mark.py",
    "unknown/file",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected_file_fails_the_push(
    main: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    """The run fails and names the file, also next to allowed changes."""
    before = git(main, "rev-parse", "HEAD")
    changes: dict[str, str | None] = {path: "changed\n", "README.md": "# Changed\n"}
    land(main, MARKED, **changes)
    assert check(main, before) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::error::") and lines[1:] == [path]


def test_removed_and_renamed_files_are_changes(main: Path) -> None:
    """Moving RTL to the documentation removes it from the RTL."""
    before = git(main, "rev-parse", "HEAD")
    git(main, "mv", "hw/rtl/cpu.sv", "docs/cpu.sv")
    moved = land(main, MARKED)
    assert guard.protected_changes(main, before, moved) == ["hw/rtl/cpu.sv"]
    git(main, "mv", "tests/helper.py", "tests/helper.md")
    assert guard.protected_changes(main, moved, land(main, MARKED)) == [
        "tests/helper.py"
    ]


def test_test_file_needs_to_be_free_of_job_marks_on_both_sides(main: Path) -> None:
    """Removing a mark, or a workflow's use of a test, changes another job."""
    before = git(main, "rev-parse", "HEAD")
    unmarked = land(main, MARKED, **{"tests/test_marked.py": "def test_a(): pass\n"})
    assert check(main, before) == 1
    # Another landing without a protected change can edit the file afterwards.
    git(main, "commit", "-q", "--amend", "-m", "Run the test on the host")
    unmarked = git(main, "rev-parse", "HEAD")
    land(main, MARKED, **{"tests/test_marked.py": "def test_b(): pass\n"})
    assert check(main, unmarked) == 0


def test_link_and_submodule_are_never_documentation(main: Path) -> None:
    """A link in docs/ can point anywhere, and a submodule is not a file."""
    before = git(main, "rev-parse", "HEAD")
    (main / "docs/link.md").symlink_to("../hw/rtl/cpu.sv")
    linked = land(main, MARKED)
    assert guard.protected_changes(main, before, linked) == ["docs/link.md"]
    entry = f"160000,{'1' * 40},docs/module"
    git(main, "update-index", "--add", "--cacheinfo", entry)
    git(main, "commit", "-q", "-m", MARKED)
    assert guard.protected_changes(main, linked, "HEAD") == ["docs/module"]


def test_replaced_marked_push_is_checked_by_the_next_one(main: Path) -> None:
    """A marked push whose run never started stays covered."""
    land(main, MARKED, **{"hw/rtl/cpu.sv": "module cpu(input clk); endmodule\n"})
    before = git(main, "rev-parse", "HEAD")
    land(main, MARKED, **{"README.md": "# Changed\n"})
    assert check(main, before) == 1
    # The run of a landing without the marker checks its own files.
    before = land(main, "Add a clock", **{"hw/rtl/clock.sv": "module c; endmodule\n"})
    land(main, MARKED.upper(), **{"README.md": "# Changed again\n"})
    assert check(main, before) == 0


def test_every_commit_of_the_push_is_checked(main: Path) -> None:
    """The marker of the last commit does not cover the ones before it."""
    before = git(main, "rev-parse", "HEAD")
    land(main, "Add a clock", **{"hw/rtl/clock.sv": "module c; endmodule\n"})
    land(main, MARKED, **{"README.md": "# Changed\n"})
    assert check(main, before) == 1


def test_merged_branch_is_checked(main: Path) -> None:
    """A merge commit brings in the files of its branch."""
    before = git(main, "rev-parse", "HEAD")
    branch = git(main, "rev-parse", "--abbrev-ref", "HEAD")
    for path, result in (("docs/more.txt", 0), ("hw/rtl/more.sv", 1)):
        git(main, "checkout", "-q", "-b", f"topic-{result}", before)
        land(main, "Add a file", **{path: "text\n"})
        git(main, "checkout", "-q", "-B", branch, before)
        git(main, "merge", "-q", "--no-ff", "-m", MARKED, f"topic-{result}")
        assert check(main, before) == result


@pytest.mark.parametrize("before", ["0" * 40, "1" * 40, "", "topic"])
def test_unknown_starting_point_fails(
    main: Path, capsys: pytest.CaptureFixture[str], before: str
) -> None:
    """A new branch, a lost commit or a rewritten history cannot be checked."""
    first = git(main, "rev-parse", "HEAD")
    branch = git(main, "rev-parse", "--abbrev-ref", "HEAD")
    git(main, "checkout", "-q", "-b", "topic")
    land(main, "Leave main", **{"docs/topic.txt": "topic\n"})
    git(main, "checkout", "-q", branch)
    land(main, MARKED, **{"README.md": "# Changed\n"})
    assert check(main, before) == 1
    assert capsys.readouterr().out.startswith("::error::")
    assert check(main, first) == 0


def test_history_without_an_unmarked_commit_fails(tmp_path: Path) -> None:
    """A shallow checkout could end before the last unmarked commit."""
    git(tmp_path, "init", "-q")
    before = land(tmp_path, MARKED, **{"README.md": "# FROST\n"})
    land(tmp_path, MARKED, **{"README.md": "# Changed\n"})
    assert check(tmp_path, before) == 1


def test_rules_in_this_repository() -> None:
    """The runners of the other jobs are protected, and a host test is not."""
    runners = ("arch_compliance", "run_cocotb", "run_formal", "run_yosys", "testrig")
    for name in (*runners, "verification_helpers"):
        path = f"tests/test_{name}.py"
        assert (ROOT / path).is_file()
        allowed = guard.host_only(ROOT, path, "HEAD", "HEAD")
        assert allowed == (name not in runners), path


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
    checkout, step = job["steps"]
    # The last landing without the marker can be any number of commits back.
    assert checkout["with"] == {"fetch-depth": 0}
    assert step["env"] == {"BEFORE": "${{ github.event.before }}"}
    assert step["run"] == (
        'python3 tests/ci_landing_guard.py --before "$BEFORE" --head "$GITHUB_SHA"'
    )
    for part in (job, *job["steps"]):
        assert "continue-on-error" not in part
    # A push replaces only a waiting run of its own group.
    assert ci["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' }}"
    )
