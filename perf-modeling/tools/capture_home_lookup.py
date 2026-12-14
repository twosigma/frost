#!/usr/bin/env python3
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

"""Measure a selected revision's home array in the repository's frost image.

Stage the array, its required header, and the RAM sources in a fresh directory.
Run this tool through the container wrapper.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def _git(root: Path, *words: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(root), *words])


def _stage_sources(
    root: Path, revision: str, directory: Path
) -> tuple[list[Path], Path, dict[str, str]]:
    names = (
        _git(root, "ls-tree", "-r", "--name-only", revision, "hw/rtl/lib/ram")
        .decode()
        .splitlines()
    )
    hashes: dict[str, str] = {}

    def stage(name: str) -> Path:
        data = _git(root, "show", f"{revision}:{name}")
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
        return path

    sources = [stage(name) for name in names if name.endswith(".sv")]
    array = stage("hw/rtl/lib/cache/coherence_home_array.sv")
    sources.append(array)
    if re.search(
        rb'^\s*`include\s+"coherence_l2_index\.svh"', array.read_bytes(), re.M
    ):
        stage("hw/rtl/lib/cache/coherence_l2_index.svh")
    return sources, array.parent, hashes


def main() -> int:
    """Capture the minimum lookup interval and retain its source provenance."""
    from cocotb_tools.runner import get_results, get_runner
    import cocotb

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rtl-commit", required=True)
    parser.add_argument("--expected-interval", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    output = args.out.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    revision = (
        _git(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{args.rtl_commit}^{{commit}}",
        )
        .decode()
        .strip()
    )
    parameters = {"CACHE_BYTES": 1024, "ULTRA": 1, "TAG_READ_LATENCY": 3}
    with TemporaryDirectory(prefix=".home_lookup_", dir=output.parent) as directory:
        build = Path(directory)
        sources, include_dir, hashes = _stage_sources(root, revision, build / "sources")
        runner = get_runner("verilator")
        runner.build(
            sources=sources,
            includes=[include_dir],
            hdl_toplevel="coherence_home_array",
            parameters=parameters,
            build_args=["--assert"],
            build_dir=build / "sim",
        )
        capture = build / "capture.json"
        verif_dir = str(root / "verif")
        sys.path.insert(0, verif_dir)
        try:
            results = runner.test(
                hdl_toplevel="coherence_home_array",
                test_module="cocotb_tests.cache.test_home_lookup_capture",
                build_dir=build / "sim",
                test_dir=build,
                extra_env={
                    "FROST_LOOKUP_EXPECTED_INTERVAL": str(args.expected_interval),
                    "FROST_LOOKUP_CAPTURE": str(capture),
                    "FROST_LOOKUP_RTL_COMMIT": revision,
                },
            )
        finally:
            sys.path.remove(verif_dir)
        if get_results(results) != (1, 0):
            raise RuntimeError("Expected one passing lookup capture test")
        record = json.loads(capture.read_text(encoding="utf-8"))
        if record.get("rtl_commit") != revision:
            raise RuntimeError(
                f"Lookup capture does not identify RTL commit {revision}"
            )
        expected = args.expected_interval
        if (
            record.get("latency_cycles") != [expected] * 12
            or record.get("interval_cycles") != [expected] * 11
        ):
            raise RuntimeError(
                f"Expected 12 lookup latencies and 11 initiation intervals of {expected} cycles"
            )
        record.update(
            sources=hashes,
            parameters=parameters,
            environment={
                "python": platform.python_version(),
                "cocotb": cocotb.__version__,
                "verilator": subprocess.check_output(
                    ["verilator", "--version"], text=True
                ).strip(),
            },
        )
        capture.write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        capture.replace(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
