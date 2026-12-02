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

Export only the array and RAM sources to an isolated build directory. The
checkout's RTL remains untouched. Run this tool through the container wrapper.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path


def main() -> int:
    """Capture the minimum lookup interval and retain its source provenance."""
    from cocotb_tools.runner import get_runner
    import cocotb

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rtl-commit", required=True)
    parser.add_argument("--expected-interval", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    output = args.out.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    build = output.parent / "home_lookup_build"

    def git(*words: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(root), *words])

    revision = (
        git("rev-parse", "--verify", f"{args.rtl_commit}^{{commit}}").decode().strip()
    )
    names = (
        git("ls-tree", "-r", "--name-only", revision, "hw/rtl/lib/ram")
        .decode()
        .splitlines()
    )
    names = [name for name in names if name.endswith(".sv")]
    names.append("hw/rtl/lib/cache/coherence_home_array.sv")
    sources = []
    hashes = {}
    for name in names:
        data = git("show", f"{revision}:{name}")
        path = build / "sources" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        sources.append(path)
        hashes[name] = hashlib.sha256(data).hexdigest()
    # Use the same preflight cleanup as the repository's cocotb shortcut.
    subprocess.run(["make", "clean"], cwd=root / "tests", check=True)
    runner = get_runner("verilator")
    runner.build(
        sources=sources,
        hdl_toplevel="coherence_home_array",
        parameters={"CACHE_BYTES": 1024},
        build_args=["--assert", "-Wno-fatal"],
        build_dir=build / "sim",
        always=True,
    )
    output.unlink(missing_ok=True)
    sys.path.insert(0, str(root / "verif"))
    runner.test(
        hdl_toplevel="coherence_home_array",
        test_module="cocotb_tests.cache.test_home_lookup_capture",
        build_dir=build / "sim",
        test_dir=build,
        extra_env={
            "PYTHONPATH": str(root / "verif"),
            "FROST_LOOKUP_EXPECTED_INTERVAL": str(args.expected_interval),
            "FROST_LOOKUP_CAPTURE": str(output),
        },
    )
    record = json.loads(output.read_text(encoding="utf-8"))
    record.update(
        rtl_commit=revision,
        sources=hashes,
        parameters={"CACHE_BYTES": 1024, "ULTRA": 1, "TAG_READ_LATENCY": 3},
        environment={
            "python": platform.python_version(),
            "cocotb": cocotb.__version__,
            "verilator": subprocess.check_output(
                ["verilator", "--version"], text=True
            ).strip(),
        },
    )
    output.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
