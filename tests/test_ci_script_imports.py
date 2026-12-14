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
"""

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[1]
# Bare executable paths start a shell command, optionally after exec. Keep
# matching ./ paths and interpreter calls inside command wrappers.
SCRIPT_INVOCATION = re.compile(
    r"""
    (?:
        (?<![\w.-]) python(?:3(?:\.\d+)?)? [ \t]+
        (?:
            (?:
                -[bBdEiIOPqsSuvx]+
                | (?: -[WX][ \t]* | --check-hash-based-pycs[ \t]+ )
                  (?: "[^"\n]*" | '[^'\n]*' | [^\s'"();&|<>]+ )
            ) [ \t]+
        )*
        (?:--[ \t]+)?
        | (?<![\w./-]) (?=\./)
        | (?:^|[;&|(]) [ \t]* (?:exec[ \t]+)? (?=["']?[\w.][\w./-]*/)
    )
    ["']? ([\w.][\w./-]*\.py) (?=$|[\s'"();&|<>])
    """,
    re.VERBOSE | re.MULTILINE,
)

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


def _strip_shell_comments(command: str) -> str:
    """Remove unquoted shell comments and join continued lines."""
    parts: list[str] = []
    quote = ""
    word_start = True
    characters = iter(command)
    for char in characters:
        if char == "\\" and quote != "'":
            escaped = next(characters, "")
            if escaped != "\n":
                parts.extend((char, escaped))
                word_start = False
        elif quote:
            parts.append(char)
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
            parts.append(char)
            word_start = False
        elif char == "#" and word_start:
            for rest in characters:
                if rest == "\n":
                    parts.append(rest)
                    break
        else:
            parts.append(char)
            word_start = char in " \t\n;&|()<>"
    return "".join(parts)


def _workflow_python_scripts(repo_root: Path) -> list[tuple[Path, Path]]:
    """Find distinct script and working directory pairs in run steps."""
    github = repo_root / ".github"
    manifests = (
        *github.glob("workflows/*.yml"),
        *github.glob("workflows/*.yaml"),
        *github.glob("actions/*/action.yml"),
        *github.glob("actions/*/action.yaml"),
    )
    scripts: set[tuple[Path, Path]] = set()
    for path in manifests:
        definition = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        groups = (
            *(definition.get("jobs") or {}).values(),
            definition.get("runs") or {},
        )
        for group in groups:
            for step in group.get("steps") or ():
                command = step.get("run")
                if not command:
                    continue
                cwd = (repo_root / (step.get("working-directory") or ".")).resolve()
                paths = SCRIPT_INVOCATION.findall(_strip_shell_comments(command))
                scripts.update(((cwd / script).resolve(), cwd) for script in paths)
    return sorted(scripts)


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
        pytest.param(script, cwd, id=os.path.relpath(script, REPO_ROOT))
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
        pytest.param("test -f asic/orfs.py", [], id="script-argument"),
        pytest.param(
            "python3 -W ignore tests/probe.py", ["tests/probe.py"], id="warning"
        ),
        pytest.param(
            "python3 -X dev tests/probe.py", ["tests/probe.py"], id="extended"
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
    ],
)
def test_script_invocation_discovery(command: str, expected: list[str]) -> None:
    """Find script invocations in literal shell commands."""
    assert SCRIPT_INVOCATION.findall(_strip_shell_comments(command)) == expected


def test_workflow_script_working_directory(tmp_path: Path) -> None:
    """Discover and probe a script from two working directories in YAML manifests."""
    workflow = tmp_path / ".github/workflows/probe.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """\
jobs:
  verify:
    steps:
      - working-directory: work
        run: python3 ../tools/probe.py
""",
        encoding="utf-8",
    )
    action = tmp_path / ".github/actions/probe/action.yaml"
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
    tools = tmp_path / "tools"
    work = tmp_path / "work"
    tools.mkdir()
    work.mkdir()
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
    assert scripts == [(script, tools), (script, work)]
    for path, cwd in scripts:
        _check_script_imports(path, cwd)
        assert (tools / "observed-cwd").read_text(encoding="utf-8") == str(cwd)


def test_workflow_script_discovery_handles_null_mappings(tmp_path: Path) -> None:
    """Treat explicitly null jobs and runs mappings as empty."""
    workflow = tmp_path / ".github/workflows/empty.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("jobs:\n", encoding="utf-8")
    action = tmp_path / ".github/actions/empty/action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("runs:\n", encoding="utf-8")

    assert _workflow_python_scripts(tmp_path) == []


def test_current_workflow_script_discovery() -> None:
    """Check the exact script and working directory pairs in the manifests."""
    expected = (
        "asic/orfs.py",
        "perf-modeling/tools/run_calibration.py",
        "scripts/frost.py",
        "tests/aplic_msi_mutations.py",
        "tests/ci_formal.py",
        "tests/ci_parallel.py",
        "tests/ci_required.py",
        "tests/ci_reuse.py",
        "tests/ci_sim_models.py",
        "tests/ci_sim_plan.py",
        "tests/ci_verilator.py",
        "tests/coverage_report.py",
        "tests/net10g/run.py",
        "tests/net10g/synthesize.py",
        "tests/random_start_sweep.py",
        "tests/rvv_ci.py",
        "tests/slang_frontend.py",
        "tests/test_arch_compliance.py",
        "tests/test_native_sim.py",
        "tests/test_riscv_tests.py",
        "tests/test_riscv_torture.py",
        "tests/test_testrig.py",
        "tests/yosys_slang_equiv.py",
    )
    assert _workflow_python_scripts(REPO_ROOT) == [
        (REPO_ROOT / script, REPO_ROOT) for script in expected
    ]
