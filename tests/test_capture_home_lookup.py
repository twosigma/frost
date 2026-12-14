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

"""Check revision-local lookup sources and opt-in Verilator calibration."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_perf_model import REPO_ROOT, _load

DRIVER = REPO_ROOT / "perf-modeling/tools/capture_home_lookup.py"
ARRAY = "hw/rtl/lib/cache/coherence_home_array.sv"
HEADER = "hw/rtl/lib/cache/coherence_l2_index.svh"
CALIBRATION_REV = "FROST_LOOKUP_CALIBRATION_REV"
driver = _load("tools/capture_home_lookup.py", "frost_home_lookup_capture_test")


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def _commit(repo: Path, message: str) -> str:
    _git(
        repo,
        "-c",
        "user.name=Lookup Capture Test",
        "-c",
        "user.email=lookup@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def indexed_rtl(tmp_path: Path) -> Path:
    """Commit a minimal array with a required sibling header."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / ARRAY).parent.mkdir(parents=True)
    (repo / ARRAY).write_text('`include "coherence_l2_index.svh"\n', encoding="utf-8")
    (repo / HEADER).write_text("// Committed header\n", encoding="utf-8")
    _git(repo, "add", ARRAY, HEADER)
    _commit(repo, "Track array and index header")
    return repo


def test_stage_header_from_selected_commit(indexed_rtl: Path, tmp_path: Path) -> None:
    """Stage the selected header as an include and record its blob's digest."""
    revision = _git(indexed_rtl, "rev-parse", "HEAD").decode().strip()
    (indexed_rtl / HEADER).write_text("// Checkout header\n", encoding="utf-8")
    directory = tmp_path / "staged"
    sources, include_dir, hashes = driver._stage_sources(
        indexed_rtl, revision, directory
    )
    assert sources == [directory / ARRAY]
    assert include_dir == (directory / HEADER).parent
    header = _git(indexed_rtl, "show", f"{revision}:{HEADER}")
    assert (directory / HEADER).read_bytes() == header
    assert hashes[HEADER] == hashlib.sha256(header).hexdigest()


def test_missing_required_header_fails_before_build(
    indexed_rtl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a revision missing the header even when the checkout has a copy."""
    _git(indexed_rtl, "rm", "--cached", "--quiet", HEADER)
    revision = _commit(indexed_rtl, "Remove required header")
    output = tmp_path / "capture.json"
    monkeypatch.setattr(
        driver, "__file__", str(indexed_rtl / DRIVER.relative_to(REPO_ROOT))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(DRIVER),
            "--rtl-commit",
            revision,
            "--expected-interval",
            "4",
            "--out",
            str(output),
        ],
    )
    get_runner = Mock(
        side_effect=AssertionError("missing header reached the simulator")
    )
    monkeypatch.setattr("cocotb_tools.runner.get_runner", get_runner)
    with pytest.raises(subprocess.CalledProcessError) as error:
        driver.main()
    assert error.value.cmd[-1] == f"{revision}:{HEADER}"
    assert not output.exists()


@pytest.mark.cocotb
@pytest.mark.parametrize(
    ("historical_ref", "interval"),
    [pytest.param("699b7068", 5, id="historical"), pytest.param(None, 4, id="current")],
)
def test_home_lookup_calibration(
    historical_ref: str | None, interval: int, tmp_path: Path
) -> None:
    """Calibrate both source sets from an empty working directory."""
    current_ref = os.environ.get(CALIBRATION_REV)
    if not current_ref:
        pytest.skip(f"set {CALIBRATION_REV} to the current RTL revision")
    requested = historical_ref or current_ref
    revision = (
        _git(REPO_ROOT, "rev-parse", "--verify", f"{requested}^{{commit}}")
        .decode()
        .strip()
    )
    output = tmp_path / "capture.json"
    subprocess.run(
        [
            sys.executable,
            str(DRIVER),
            "--rtl-commit",
            requested,
            "--expected-interval",
            str(interval),
            "--out",
            str(output),
        ],
        cwd=tmp_path,
        check=True,
    )
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["rtl_commit"] == revision
    assert len(record["accepted_cycles"]) == len(record["response_cycles"]) == 12
    assert record["latency_cycles"] == [interval] * 12
    assert record["interval_cycles"] == [interval] * 11
    assert ARRAY in record["sources"]
    assert (HEADER in record["sources"]) == (historical_ref is None)
    for name, digest in record["sources"].items():
        assert (
            hashlib.sha256(_git(REPO_ROOT, "show", f"{revision}:{name}")).hexdigest()
            == digest
        )
