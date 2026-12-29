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

"""Check top-level imports for Python entry points in GitHub Actions run steps.

The probe uses ``runpy.run_path`` with its default run name, so it skips
``if __name__ == "__main__":`` blocks. Lazy imports inside functions are
exercised only if module startup calls those functions.

Discovery reads literal Bash commands, including ``$(...)`` substitutions and the
command arguments of the wrappers used by the workflows. Working directories
come from the run step and its YAML defaults.
"""

from collections.abc import Iterator
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = re.compile(r"[\w.][\w./-]*\.py")
PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
PYTHON_OPTIONS = re.compile(r"-[bBdEiIOPqRsSuvx]*(?:([WX])(.*))?", re.DOTALL)
SHELL_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
SHELL_PREFIXES = {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
WORD_BOUNDARIES = " \t\r\n;&|()<>"
REDIRECTION = re.compile(r"\d*(<<<|<<-|<<|<>|<&|>&|>>|>\||[<>])|&>>?")
DOCKER_VALUE_OPTIONS = {
    "-e",
    "-u",
    "-v",
    "-w",
    "--cpus",
    "--env",
    "--memory",
    "--memory-swap",
    "--user",
    "--volume",
    "--workdir",
}

IMPORT_PROBE = """\
import runpy
import sys
from pathlib import Path

script = Path(sys.argv[1]).resolve()
cwd = Path.cwd()
sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != cwd]
sys.path.insert(0, str(script.parent))
sys.argv[:] = [str(script)]
runpy.run_path(str(script))
"""


class _ShellCommands:
    """Read simple command arguments from shell source."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.pos = 0
        self.commands: list[list[str]] = []

    def _peek(self) -> str:
        return self.source[self.pos : self.pos + 1]

    def _take(self, prefix: str) -> bool:
        if not self.source.startswith(prefix, self.pos):
            return False
        self.pos += len(prefix)
        return True

    def _until(self, end: str, *, consume: bool = True) -> str:
        start = self.pos
        stop = self.source.find(end, start)
        if stop < 0:
            stop = self.pos = len(self.source)
        else:
            self.pos = stop + (len(end) if consume else 0)
        return self.source[start:stop]

    def _skip_blanks(self) -> None:
        while self.pos < len(self.source):
            if self._peek() in " \t\r":
                self.pos += 1
            elif not self._take("\\\n"):
                break

    def _expansion(self) -> str | None:
        if self._take("${{"):
            self._until("}}")
            return "${{...}}"
        if self._take("${"):
            self._until("}")
            return "${...}"
        if self._take("$(("):
            self._until("))")
            return "$((...))"
        if self._take("$("):
            self.read(end=")")
            return "$()"
        return None

    def _quoted(self, quote: str, *, expand: bool, ansi_c: bool = False) -> str:
        if quote == "'" and not ansi_c:
            return self._until(quote)
        pieces = []
        while self.pos < len(self.source) and not self._take(quote):
            char = self._peek()
            following = self.source[self.pos + 1 : self.pos + 2]
            if char == "\\" and following and (ansi_c or following in '\\"$`\n'):
                self.pos += 2
                if ansi_c:
                    pieces.append(
                        {"n": "\n", "t": "\t", "\\": "\\", "'": "'", '"': '"'}.get(
                            following, "\\" + following
                        )
                    )
                elif following != "\n":
                    pieces.append(following)
            elif (
                expand
                and not ansi_c
                and char == "$"
                and (part := self._expansion()) is not None
            ):
                pieces.append(part)
            else:
                pieces.append(char)
                self.pos += 1
        return "".join(pieces)

    def _word(self, *, expand: bool = True) -> str:
        pieces = []
        while (char := self._peek()) and char not in WORD_BOUNDARIES:
            if self._take("$'"):
                pieces.append(self._quoted("'", expand=False, ansi_c=True))
            elif char in "'\"":
                self.pos += 1
                pieces.append(self._quoted(char, expand=expand))
            elif self._take("\\"):
                char = self._peek()
                self.pos += len(char)
                if char != "\n":
                    pieces.append(char)
            elif expand and char == "$" and (part := self._expansion()) is not None:
                pieces.append(part)
            else:
                pieces.append(char)
                self.pos += 1
        return "".join(pieces)

    def read(self, *, end: str = "") -> None:
        """Collect command words and recurse into shell groups and substitutions."""
        words: list[str] = []
        heredocs: list[tuple[str, bool]] = []
        while self.pos < len(self.source):
            self._skip_blanks()
            char = self._peek()
            if not char:
                break
            if char == "#":
                self._until("\n", consume=False)
            elif match := REDIRECTION.match(self.source, self.pos):
                self.pos = match.end()
                self._skip_blanks()
                if (target := self._peek()) and target not in WORD_BOUNDARIES + "#":
                    operator = match.group(1)
                    heredoc = operator in ("<<", "<<-")
                    delimiter = self._word(expand=not heredoc)
                    if heredoc:
                        heredocs.append((delimiter, operator == "<<-"))
            elif char in ";&|()\n":
                self.pos += 1
                if words and (char != ")" or char == end):
                    self.commands.append(words)
                words = []
                if char == end:
                    return
                if char == "(":
                    self.read(end=")")
                if char == "\n":
                    for delimiter, strip_tabs in heredocs:
                        while self.pos < len(self.source):
                            line = self._until("\n")
                            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                                break
                    heredocs.clear()
            else:
                words.append(self._word())
        if words:
            self.commands.append(words)


def _skip_options(argv: list[str], value_options: set[str]) -> list[str]:
    """Remove leading options and their operands for a known wrapper."""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option == "--":
            return argv[index + 1 :]
        if not option.startswith("-") or option == "-":
            break
        index += 2 if option in value_options else 1
    return argv[index:]


def _command_argv(words: list[str]) -> list[str]:
    """Advance through shell prefixes to the executable word."""
    while words and (words[0] in SHELL_PREFIXES or SHELL_ASSIGNMENT.match(words[0])):
        words = words[1:]
    if words[:1] == ["command"]:
        if len(words) > 1 and words[1] in {"-v", "-V"}:
            return []
        words = _skip_options(words[1:], set())
    if words[:1] == ["exec"]:
        words = _skip_options(words[1:], {"-a", "-ca", "-la", "-cla", "-lca"})
    if words and words[0].rsplit("/", 1)[-1] == "env":
        words = _skip_options(words[1:], {"-u", "--unset"})
        while words and SHELL_ASSIGNMENT.match(words[0]):
            words = words[1:]
    return words


def _python_argv(argv: list[str]) -> list[str]:
    """Return the script and its arguments in Python file mode."""
    index = 0
    while index < len(argv):
        option = argv[index]
        if not option.startswith("-"):
            return argv[index:]
        if option == "--":
            return argv[index + 1 :]
        if option == "--check-hash-based-pycs":
            index += 2
        elif option != "-" and (match := PYTHON_OPTIONS.fullmatch(option)):
            index += 2 if match[1] and not match[2] else 1
        else:
            return []
    return []


def _command_scripts(words: list[str]) -> Iterator[str]:
    words = _command_argv(words)
    if not words:
        return
    command, *argv = words
    executable = command.rsplit("/", 1)[-1]
    if executable in {"bash", "sh"}:
        for index, option in enumerate(argv):
            if not option.startswith("-") or option in {"-", "--"}:
                break
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option) and index + 1 < len(argv):
                yield from _script_invocations(argv[index + 1])
                break
        return
    if executable == "docker" and argv[:1] == ["run"]:
        yield from _command_scripts(_skip_options(argv[1:], DOCKER_VALUE_OPTIONS)[1:])
        return
    if PYTHON.fullmatch(executable):
        words = _python_argv(argv)
    elif "/" not in command:
        return
    if not words or not SCRIPT_PATH.fullmatch(words[0]):
        return
    script, *argv = words
    yield script
    if Path(script).parts[-2:] == ("scripts", "frost.py"):
        argv = _skip_options(argv, {"--image"})
        if argv[:1] == ["run"]:
            yield from _command_scripts(argv[1:])
    elif Path(script).parts[-2:] == ("tests", "ci_plan_python.py"):
        if len(argv) >= 2 and SCRIPT_PATH.fullmatch(argv[1]):
            yield argv[1]
    elif Path(script).parts[-2:] == ("tests", "ci_parallel.py") and "--" in argv:
        commands = argv[argv.index("--") + 1 :]
        if argv[0] == "commands":
            for command in commands:
                yield from _script_invocations(command)
        elif argv[0] in {"formal", "cocotb"}:
            yield from _command_scripts(commands)


def _script_invocations(command: str) -> list[str]:
    """Find literal Python file invocations in a shell run step."""
    commands = _ShellCommands(command)
    commands.read()
    return [script for argv in commands.commands for script in _command_scripts(argv)]


def _default_cwd(group: dict[str, Any]) -> str | None:
    defaults = group.get("defaults") or {}
    run = defaults.get("run") or {}
    return run.get("working-directory")


def _workflow_python_scripts(repo_root: Path) -> list[tuple[Path, Path]]:
    """Find distinct script and working directory pairs in run steps."""
    github = repo_root / ".github"
    manifests = (
        *github.glob("workflows/*.yml"),
        *github.glob("workflows/*.yaml"),
        *github.glob("actions/**/action.yml"),
        *github.glob("actions/**/action.yaml"),
    )
    scripts: set[tuple[Path, Path]] = set()
    for path in manifests:
        definition = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        workflow_cwd = _default_cwd(definition) or "."
        groups = (
            *(definition.get("jobs") or {}).values(),
            definition.get("runs"),
        )
        for group in groups:
            if not group:
                continue
            group_cwd = _default_cwd(group) or workflow_cwd
            for step in group.get("steps") or ():
                command = (step or {}).get("run")
                if not command:
                    continue
                cwd = (
                    repo_root / (step.get("working-directory") or group_cwd)
                ).resolve()
                paths = _script_invocations(command)
                scripts.update(((cwd / script).resolve(), cwd) for script in paths)
    return sorted(scripts)


def _script_id(script: Path, cwd: Path, repo_root: Path) -> str:
    return f"{os.path.relpath(script, repo_root)}@{os.path.relpath(cwd, repo_root)}"


def _check_script_imports(script: Path, cwd: Path) -> None:
    """Check module startup with the script directory first on sys.path."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-P", "-c", IMPORT_PROBE, script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("script", "cwd"),
    [
        pytest.param(script, cwd, id=_script_id(script, cwd, REPO_ROOT))
        for script, cwd in _workflow_python_scripts(REPO_ROOT)
    ],
)
def test_ci_script_imports(script: Path, cwd: Path) -> None:
    """Run each script's top-level code from its step's working directory."""
    _check_script_imports(script, cwd)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param("exec asic/orfs.py run", ["asic/orfs.py"], id="bare-executable"),
        pytest.param("true && asic/orfs.py run", ["asic/orfs.py"], id="command-list"),
        pytest.param("./asic/orfs.py run", ["./asic/orfs.py"], id="dot-executable"),
        pytest.param("test -f asic/orfs.py", [], id="script-argument"),
        pytest.param("test -f ./asic/orfs.py", [], id="dot-script-argument"),
        pytest.param("pytest ./tests/test_native_sim.py", [], id="pytest-argument"),
        pytest.param("python3 -m pytest ./tests/probe.py", [], id="module-argument"),
        pytest.param(
            "python3 tests/a.py ./tests/b.py",
            ["tests/a.py"],
            id="python-script-argument",
        ),
        pytest.param("FOO=1 asic/orfs.py run", ["asic/orfs.py"], id="env-assignment"),
        pytest.param(
            "FOO='has spaces' exec -cl -a name 'asic/orfs.py' run",
            ["asic/orfs.py"],
            id="exec-options",
        ),
        pytest.param(
            "exec -la name -- env -i FOO=1 ./asic/orfs.py run",
            ["./asic/orfs.py"],
            id="env-and-exec",
        ),
        pytest.param("exec FOO=1 ./asic/orfs.py run", [], id="exec-argument"),
        pytest.param(
            "if true; then { ! asic/orfs.py; }; elif tools/control.py; then tools/yes.py; "
            "else tools/no.py; fi",
            ["asic/orfs.py", "tools/control.py", "tools/yes.py", "tools/no.py"],
            id="compound-keywords",
        ),
        pytest.param(
            'echo "python3 tests/ignored.py" "true && asic/orfs.py"; true',
            [],
            id="quoted-arguments",
        ),
        pytest.param("cat <<EOF\nasic/orfs.py\nEOF", [], id="unquoted-heredoc"),
        pytest.param(
            "cat <<'FIRST' <<-\"SECOND\"\nasic/orfs.py\nFIRST\n"
            "\tpython3 tests/ignored.py\n\tSECOND\npython3 tests/probe.py",
            ["tests/probe.py"],
            id="heredoc-bodies",
        ),
        pytest.param(
            "2>/dev/null python3 <input tests/probe.py",
            ["tests/probe.py"],
            id="redirections",
        ),
        pytest.param(
            "python3 -W ignore tests/probe.py", ["tests/probe.py"], id="warning"
        ),
        pytest.param(
            "python3 -X dev tests/probe.py", ["tests/probe.py"], id="extended"
        ),
        pytest.param(
            "python3 -uW ignore tests/probe.py",
            ["tests/probe.py"],
            id="bundled-warning",
        ),
        pytest.param(
            "python3 -IWignore tests/probe.py",
            ["tests/probe.py"],
            id="attached-warning",
        ),
        pytest.param(
            "python3 -uX dev tests/probe.py", ["tests/probe.py"], id="bundled-extended"
        ),
        pytest.param(
            "python3 -R tests/probe.py", ["tests/probe.py"], id="hash-randomization"
        ),
        pytest.param(
            'python3 -W ignore:"foo" -X "key=value with spaces" tests/probe.py',
            ["tests/probe.py"],
            id="quoted-option-arguments",
        ),
        pytest.param(
            "python3 -- tests/probe.py", ["tests/probe.py"], id="end-of-options"
        ),
        pytest.param(
            'python3.12 -I -Wignore -X "example=value with spaces" -- "tests/probe.py"',
            ["tests/probe.py"],
            id="combined-options",
        ),
        pytest.param(
            "python3 --check-hash-based-pycs always tests/probe.py",
            ["tests/probe.py"],
            id="long-option",
        ),
        pytest.param("python3 -m pytest tests/probe.py", [], id="module-mode"),
        pytest.param("python3 -uc 'print(1)' ./tests/probe.py", [], id="inline-mode"),
        pytest.param(
            r"""echo '#' "#" \#literal arg#tail && python3 tests/probe.py # ./ignored.py""",
            ["tests/probe.py"],
            id="inline-comment",
        ),
        pytest.param(
            "# python3 tests/ignored.py\npython3 \\\n    -W ignore tests/probe.py",
            ["tests/probe.py"],
            id="comment-and-continuation",
        ),
        pytest.param(
            r"echo $'a\'b' && python3 tests/probe.py # ./ignored.py",
            ["tests/probe.py"],
            id="ansi-c-quote",
        ),
        pytest.param(
            'echo "$(echo "a" # ./ignored.py\n)" && python3 tests/probe.py',
            ["tests/probe.py"],
            id="substitution-comment",
        ),
        pytest.param(
            'out="$(echo "$(python3 tests/inner.py)" && ../tools/probe.py)"',
            ["tests/inner.py", "../tools/probe.py"],
            id="nested-command-substitution",
        ),
        pytest.param(
            "./scripts/frost.py --image frost run bash -ec 'python3 tests/probe.py'",
            ["./scripts/frost.py", "tests/probe.py"],
            id="frost-shell-command",
        ),
        pytest.param(
            'docker run --rm -v "${{ github.workspace }}:/workspace" frost python3 tests/probe.py',
            ["tests/probe.py"],
            id="docker-command",
        ),
        pytest.param(
            'python3 tests/ci_parallel.py commands -- "python3 tests/probe.py ./ignored.py"',
            ["tests/ci_parallel.py", "tests/probe.py"],
            id="parallel-commands",
        ),
    ],
)
def test_script_invocation_discovery(command: str, expected: list[str]) -> None:
    """Find script invocations in literal shell commands."""
    assert _script_invocations(command) == expected


def test_workflow_script_working_directory(tmp_path: Path) -> None:
    """Probe one script from workflow, job, step and nested action directories."""
    workflow = tmp_path / ".github/workflows/probe.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """\
defaults:
  run:
    working-directory: work
jobs:
  workflow_default:
    steps:
      - run: python3 ../tools/probe.py
  job_default:
    defaults:
      run:
        working-directory: job
    steps:
      - run: python3 ../tools/probe.py
      - working-directory: step
        run: python3 ../tools/probe.py
""",
        encoding="utf-8",
    )
    action = tmp_path / ".github/actions/checks/nested/probe/action.yaml"
    action.parent.mkdir(parents=True)
    action.write_text(
        """\
runs:
  using: composite
  steps:
    - shell: bash
      working-directory: tools
      run: python3 probe.py
""",
        encoding="utf-8",
    )
    directories = [tmp_path / name for name in ("job", "step", "tools", "work")]
    for directory in directories:
        directory.mkdir()
    tools = tmp_path / "tools"
    script = tools / "probe.py"
    script.write_text(
        """\
from pathlib import Path

Path(__file__).with_name("observed-cwd").write_text(str(Path.cwd()), encoding="utf-8")

def main():
    import missing_probe_dependency

if __name__ == "__main__":
    main()
""",
        encoding="utf-8",
    )

    scripts = _workflow_python_scripts(tmp_path)
    assert scripts == [(script, cwd) for cwd in directories]
    assert [_script_id(path, cwd, tmp_path) for path, cwd in scripts] == [
        "tools/probe.py@job",
        "tools/probe.py@step",
        "tools/probe.py@tools",
        "tools/probe.py@work",
    ]
    for path, cwd in scripts:
        _check_script_imports(path, cwd)
        assert (tools / "observed-cwd").read_text(encoding="utf-8") == str(cwd)


def test_workflow_script_discovery_handles_null_mappings(tmp_path: Path) -> None:
    """Treat null jobs, job entries, and action runs as empty."""
    workflow = tmp_path / ".github/workflows/empty.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("jobs:\n", encoding="utf-8")
    (workflow.parent / "null-job.yml").write_text(
        "defaults:\n  run:\njobs:\n  empty_job:\n  empty_steps:\n    steps:\n",
        encoding="utf-8",
    )
    action = tmp_path / ".github/actions/empty/action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("runs:\n", encoding="utf-8")

    assert _workflow_python_scripts(tmp_path) == []


def test_current_workflow_script_discovery() -> None:
    """Check the exact script and working directory pairs in the manifests."""
    expected = (
        "asic/orfs.py",
        "perf-modeling/tools/capture_results.py",
        "perf-modeling/tools/run_calibration.py",
        "scripts/frost.py",
        "tests/aplic_msi_mutations.py",
        "tests/ci_config.py",
        "tests/ci_config_identity.py",
        "tests/ci_fast_python.py",
        "tests/ci_formal.py",
        "tests/ci_landing_guard.py",
        "tests/ci_main_runs.py",
        "tests/ci_parallel.py",
        "tests/ci_plan_python.py",
        "tests/ci_qemu_boot.py",
        "tests/ci_required.py",
        "tests/ci_reuse.py",
        "tests/ci_sim_models.py",
        "tests/ci_sim_plan.py",
        "tests/ci_sim_reuse.py",
        "tests/ci_testrig.py",
        "tests/ci_transfers.py",
        "tests/ci_verilator.py",
        "tests/coverage_report.py",
        "tests/net10g/run.py",
        "tests/net10g/synthesize.py",
        "tests/random_start_sweep.py",
        "tests/rvv_ci.py",
        "tests/slang_frontend.py",
        "tests/suite_guard.py",
        "tests/test_arch_compliance.py",
        "tests/test_native_sim.py",
        "tests/test_riscv_tests.py",
        "tests/test_riscv_torture.py",
        "tests/test_testrig.py",
        "tests/test_vector_integer_corners.py",
        "tests/yosys_slang_equiv.py",
    )
    assert _workflow_python_scripts(REPO_ROOT) == [
        (REPO_ROOT / script, REPO_ROOT) for script in expected
    ]
