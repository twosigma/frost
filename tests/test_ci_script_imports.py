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

"""Check imports for Python entry points in GitHub Actions run steps."""

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[1]
# Match literal script paths in interpreter commands and executable ./path commands.
SCRIPT_INVOCATION = re.compile(
    r"""
    (?:
        (?<![\w.-]) python(?:3(?:\.\d+)?)? [ \t]+
        (?:-[bBdEiIOPqsSuvx]+[ \t]+)* ["']?
        | (?<![\w./-]) (?=\./)
    )
    ([\w.][\w./-]*\.py) (?=$|[\s'"();&|<>])
    """,
    re.VERBOSE,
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


def _workflow_python_scripts() -> list[str]:
    """Find distinct script paths in workflow and composite action run steps."""
    github = REPO_ROOT / ".github"
    manifests = (*github.glob("workflows/*.yml"), *github.glob("actions/*/action.yml"))
    scripts: set[str] = set()
    for path in manifests:
        definition = yaml.safe_load(path.read_text(encoding="utf-8"))
        groups = (*definition.get("jobs", {}).values(), definition.get("runs", {}))
        for group in groups:
            for step in group.get("steps", ()):
                command = "\n".join(
                    line
                    for line in step.get("run", "").splitlines()
                    if not line.lstrip().startswith("#")
                ).replace("\\\n", " ")
                scripts.update(
                    Path(script).as_posix()
                    for script in SCRIPT_INVOCATION.findall(command)
                )
    assert scripts, "No Python entry points found in GitHub Actions run steps"
    return sorted(scripts)


@pytest.mark.parametrize("script", _workflow_python_scripts())
def test_ci_script_imports(script: str) -> None:
    """Run module startup with the script directory first and skip its main guard."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-P", "-c", IMPORT_PROBE, script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
