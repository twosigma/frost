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

"""Check reproducibility and Sail execution of mixed vector campaigns."""

import argparse
import importlib
import json
import os
import random
from pathlib import Path

import pytest
import test_testrig
from test_testrig_vector import _compare_two_sail
from testrig_campaign import main

generator = importlib.import_module("testrig.vector_campaign")


def test_seed_and_family_rotation(tmp_path: Path) -> None:
    """Reproduce a seed and include each strand in one full rotation."""
    strands = len(generator.STRANDS)
    paths = [
        generator.write_tests(tmp_path / str(i), strands, seed, 128, "bram", 1)
        for i, seed in enumerate((9, 9, 10))
    ]
    blobs = [[path.read_text(encoding="utf-8") for path in row] for row in paths]
    assert blobs[0] == blobs[1] != blobs[2]
    families = {f"# {strand.__name__.lstrip('_')}" for strand in generator.STRANDS}
    for corpus in blobs:
        labels = [
            line for text in corpus for line in text.splitlines() if line in families
        ]
        assert sorted(labels) == sorted(families)


def test_campaign_replays_the_generated_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass the inputs and the vector configuration to the standard replay runner."""
    key = "FROST_TESTRIG_COVERAGE_FILE"
    monkeypatch.setenv(key, "earlier.json")

    def run(args: argparse.Namespace) -> int:
        assert args.vlen == 512 and args.continue_on_fail
        assert args.arch == test_testrig.vector.ARCHITECTURE
        assert Path(args.log_dir) == tmp_path
        assert Path(args.save_dir) == tmp_path / "failures"
        assert Path(os.environ[key]) == tmp_path / "execution_coverage.json"
        (trace,) = Path(args.trace_dir).glob("*.S")
        assert trace.read_text(encoding="utf-8").startswith("# VLEN 512, bram")
        return 1

    monkeypatch.setattr(test_testrig, "run", run)
    assert (
        main(
            [
                "--vlen",
                "512",
                "--seed",
                "72",
                "--memory",
                "bram",
                "--tests",
                "1",
                "--log-dir",
                str(tmp_path),
                "--continue-on-fail",
            ]
        )
        == 1
    )
    assert os.environ[key] == "earlier.json"


@pytest.mark.parametrize("vlen", (128, 256, 512))
@pytest.mark.parametrize("memory", ("bram", "ddr"))
def test_campaign_matches_sail(
    tmp_path: Path,
    vlen: int,
    memory: str,
) -> None:
    """Require the generated assertions to pass in the standard Sail profile."""
    directory = tmp_path / "inputs"
    generator.write_tests(directory, 4, 4817, vlen, memory, len(generator.STRANDS))
    config = json.loads(
        test_testrig.write_sail_config(30, tmp_path, vlen=vlen).read_text()
    )
    assert config["extensions"]["Zvfbfmin"]["supported"]
    assert config["extensions"]["Zvfbfwma"]["supported"]
    result = _compare_two_sail(tmp_path, directory, vlen, vlen)
    assert result.returncode == 0 and result.stdout.count("No Failure") == 4, (
        result.stdout[-4000:] + result.stderr[-2000:]
    )


def test_campaign_rejects_a_trapping_half_operation(tmp_path: Path) -> None:
    """Turn a legal FP operation into a trap and check the runner rejects it."""
    directory = tmp_path / "inputs"
    (path,) = generator.write_tests(
        directory, 1, 42, 128, "ddr", len(generator.STRANDS)
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    half_ops = tuple(f" # {name}.vv" for name, _ in generator.HALF_OPS)
    op = next(
        i
        for i, line in enumerate(lines)
        if line.startswith(".4byte") and line.endswith(half_ops)
    )
    lines[op] = ".4byte 0x00000073  # ecall"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _compare_two_sail(tmp_path, directory, 128, 128)
    assert result.returncode != 0
    assert "trap == 0" in result.stdout + result.stderr


def test_mask_agnostic_readback_includes_tail(tmp_path: Path) -> None:
    """Read tail lanes with zero mask bits instead of the earlier memory image."""
    directory = tmp_path / "inputs"
    directory.mkdir()
    trace = generator._Trace(random.Random(9), 128, "bram")
    trace.configure(16, 0)
    trace.fill(0, 1)
    trace.fill(generator.DESTINATION, 5)
    trace.store_result(16)
    trace.fill(generator.DESTINATION, 7)
    trace.read_vector(16, 0, active_vl=2, vm=0, read_tail=True)
    trace.check("rd_wdata", 0x0007_0007_0007_0007, "unmasked tail readback")
    (directory / "tail.S").write_text("\n".join(trace.lines) + "\n", encoding="utf-8")
    result = _compare_two_sail(tmp_path, directory, 128, 128)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-4000:] + result.stderr[-2000:]
    )
