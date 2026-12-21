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

"""Measure the two FP primitive twin geometries in the pinned frost image.

Run without arguments to audit the cuts. Use --write to refresh both the SBY
and the runner after reviewing the counts. This is an offline maintenance
command. The formal runner never learns thresholds from the design it checks.
"""

import argparse
import re
import shutil
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import sby_config
import test_run_formal as runner

FORMAL = Path(__file__).resolve().parents[1] / "formal"
SBY = FORMAL / "fp_engine_twin.sby"
RUNNER = Path(__file__).with_name("test_run_formal.py")
TASKS = {"full": "fp_engine_twin", "slim": "fp_engine_slim_twin"}


def measure(task: str, work: Path) -> tuple[list[int], dict[str, int]]:
    """Count each selection in place, retaining every clock and port check."""
    cfg = sby_config.source(SBY).task(task)
    for dest, rel in cfg.files.items():
        shutil.copyfile(FORMAL / rel, work / dest)
    paths: list[Path] = []
    lines = []
    for cmd in cfg.parsed(FORMAL, expand_opening=False):
        args = cmd.args
        if args[0] == "equiv_simple":
            break
        if args[:2] in (("select", "-assert-count"), ("select", "-assert-min")):
            path = work / f"selection_{len(paths)}"
            paths.append(path)
            lines.append(" ".join(["select", "-write", path.name, *args[3:]]))
        else:
            lines.append(" ".join(args))
    (work / "measure.ys").write_text("\n".join(lines) + "\n")
    subprocess.run(["yosys", "-Q", "-s", "measure.ys"], cwd=work, check=True)
    counts = [len(path.read_text().splitlines()) for path in paths]
    dff, gold, other_dff, gate, total, gold_after, gate_after, prim, points = counts
    if not (
        dff == other_dff > 0
        and gold == gold_after
        and gate == gate_after
        and total == gold + gate
        and 0 < prim <= points
    ):
        raise ValueError(f"{task} inconsistent cuts {counts}")
    values = dict(
        registers=dff,
        gold_only_free=gold,
        gate_only_free=gate,
        primitive_points=prim,
        all_points=points,
    )
    spec = runner.TWIN_COMPARISONS["fp_engine_twin", task]
    runner.check_twin_interfaces(work / "twin_ports.json", replace(spec, registers=dff))
    return counts, values


def refresh(
    sby: str,
    registry: str,
    tag: str,
    task: str,
    counts: list[int],
    values: dict[str, int],
) -> tuple[str, str]:
    """Update only the tagged guards and the matching registry declaration."""
    seq = iter(counts)
    pattern = rf"^({tag}: select -assert-(?:count|min) )\d+"

    def replacement(match: re.Match[str]) -> str:
        return match[1] + str(next(seq))

    sby, n = re.subn(pattern, replacement, sby, flags=re.M)
    if n != len(counts):
        raise ValueError(f"{task} changed guard inventory")
    begin = registry.index(f'("fp_engine_twin", "{task}"): TwinComparison(')
    end = registry.index("\n    ),", begin)
    block = registry[begin:end]
    for key, value in values.items():
        block, n = re.subn(rf"\b{key}=\d+", f"{key}={value}", block)
        if n != 1:
            raise ValueError(f"{task} missing or duplicate {key}")
    return sby, registry[:begin] + block + registry[end:]


def main() -> None:
    """Write only after both comparisons have compiled and passed port checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    sby = SBY.read_text()
    registry = RUNNER.read_text()
    for tag, task in TASKS.items():
        with tempfile.TemporaryDirectory() as td:
            counts, values = measure(task, Path(td))
        print(task, values)
        sby, registry = refresh(sby, registry, tag, task, counts, values)
    if args.write:
        SBY.write_text(sby)
        RUNNER.write_text(registry)
    elif (sby, registry) != (SBY.read_text(), RUNNER.read_text()):
        raise SystemExit(
            "Review these changes before refreshing the pinned counts with --write"
        )


if __name__ == "__main__":
    main()
