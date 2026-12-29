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

"""Exercise checkout package setup in an isolated pytest process."""

import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = "tests/probe/test_selected.py::probe.test_selected"
PROBE = '''\
"""Exercise package setup before a selected doctest.

>>> verify_checkout()
"""

from pathlib import Path
from runpy import run_path
import sys

from . import _version as unrelated_version

sys.modules["_version"] = unrelated_version


def verify_checkout():
    root = Path.cwd()
    assert Path(__file__).resolve() == root / "tests/probe/test_selected.py"
    [checkout] = [
        module
        for module in sys.modules.copy().values()
        if getattr(module, "__file__", None) == str(root / "__init__.py")
    ]
    if checkout.__package__:
        assert checkout.__version__ == run_path(str(root / "_version.py"))["__version__"]
        assert checkout.__all__ == ["__version__"]
    else:
        assert not hasattr(checkout, "__version__"), checkout.__version__
        assert checkout.__all__ == []
    assert sys.modules["_version"] is unrelated_version
'''


def _copy_checkout(root: Path) -> None:
    root.mkdir()
    for name in ("__init__.py", "_version.py", "pyproject.toml"):
        copyfile(ROOT / name, root / name)


def _python(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-E", *args],
        cwd=cwd,
        env={
            **os.environ,
            "PY_COLORS": "0",
            "PYTEST_ADDOPTS": "",
            "PYTEST_PLUGINS": "",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
        check=False,
    )


def _prepare_checkout(root: Path) -> None:
    _copy_checkout(root)
    with (root / "_version.py").open("a", encoding="utf-8") as version:
        version.write(f"\n__version__ += '+{root.name}'\n")
    package = root / "tests" / "probe"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "_version.py").write_text(
        "__version__ = 'unrelated'\n", encoding="utf-8"
    )
    (package / "test_selected.py").write_text(PROBE, encoding="utf-8")


@pytest.mark.parametrize("directory", ["frost-dev", "frost_dev"])
def test_selected_doctest_runs(tmp_path: Path, directory: str) -> None:
    """The selected doctest runs with the same node ID in either checkout."""
    checkout = tmp_path / directory
    _prepare_checkout(checkout)
    result = _python(checkout, "-m", "pytest", "-v", NODE)
    assert result.returncode == 0, result.stdout
    assert f"{NODE} PASSED" in result.stdout, result.stdout
    assert "1 passed" in result.stdout, result.stdout


def test_broken_version_fails_at_setup(tmp_path: Path) -> None:
    """A version source that raises ImportError fails during package setup."""
    checkout = tmp_path / "frost_dev"
    _prepare_checkout(checkout)
    (checkout / "_version.py").write_text(
        'raise ImportError("broken checkout version import")\n', encoding="utf-8"
    )
    result = _python(checkout, "-m", "pytest", "-v", NODE)
    assert result.returncode == 1, result.stdout
    assert f"{NODE} ERROR" in result.stdout, result.stdout
    assert "ImportError: broken checkout version import" in result.stdout, result.stdout


def test_checkout_package_import(tmp_path: Path) -> None:
    """Normal Python imports export the version from the local submodule."""
    root = tmp_path / "frost_dev"
    _copy_checkout(root)
    result = _python(
        tmp_path,
        "-c",
        """
from pathlib import Path
import frost_dev
from frost_dev import _version

assert Path(frost_dev.__file__) == Path.cwd() / "frost_dev/__init__.py"
assert frost_dev.__version__ == _version.__version__
assert frost_dev.__all__ == ["__version__"]
""",
    )
    assert result.returncode == 0, result.stdout
