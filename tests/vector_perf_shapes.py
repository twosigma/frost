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

"""Check separately named FP software methods without adding slower exceptions."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from vector_perf import (
    BASELINE,
    ROOT,
    WIDTHS,
    Counts,
    Pair,
    _blob,
    check_history,
    check_output,
    read_baseline,
)

SHAPES = Path("sw/apps/vec_perf_bench/shapes.json")


@dataclass(frozen=True)
class Shape:
    """A distinct method and its immutable initial paired measurements."""

    reference: str
    counts: Counts


def read_shapes(text: str, baseline: dict[Pair, Counts]) -> dict[Pair, Shape]:
    """Require a complete, unambiguous method roster and measured positive counts."""
    raw = json.loads(text)
    if raw.get("schema_version") != 1 or not isinstance(raw.get("methods"), list):
        raise ValueError("unsupported FP shape policy schema")
    result: dict[Pair, Shape] = {}
    for method in raw["methods"]:
        name, reference = method["kernel"], method["reference"]
        if (
            not isinstance(name, str)
            or not isinstance(reference, str)
            or not re.fullmatch(r"\w+", name)
            or not name.startswith(reference + "_")
            or any((reference, width) not in baseline for width in WIDTHS)
            or any((name, width) in baseline for width in WIDTHS)
        ):
            raise ValueError("shape must name a distinct method of an existing kernel")
        measured = method["measurements_by_vlen"]
        if set(measured) != {str(w) for w in WIDTHS}:
            raise ValueError("shape must cover VLEN 128, 256 and 512")
        for width in WIDTHS:
            counts = Counts(**measured[str(width)])
            if any(
                type(n) is not int or n <= 0 for n in (counts.scalar, counts.vector)
            ):
                raise ValueError("shape cycle counts must be positive integers")
            pair = name, width
            if pair in result:
                raise ValueError("duplicate FP shape")
            result[pair] = Shape(reference, counts)
    if not result:
        raise ValueError("empty FP shape roster")
    return result


def check_shapes_output(
    output: str,
    width: int,
    *,
    shapes: dict[Pair, Shape] | None = None,
) -> dict[Pair, Counts]:
    """Apply the existing strict paired gate with no exceptions for new methods."""
    if shapes is None:
        baseline = read_baseline((ROOT / BASELINE).read_text())
        shapes = read_shapes((ROOT / SHAPES).read_text(), baseline)
    return check_output(
        output,
        width,
        baseline={pair: shape.counts for pair, shape in shapes.items()},
        exceptions=set(),
    )


def check_shapes_history(base_ref: str | None = None, *, root: Path = ROOT) -> None:
    """Retain original exceptions, method coverage and initial measurements."""
    check_history(base_ref, root=root)
    baseline = read_baseline((root / BASELINE).read_text())
    current = read_shapes((root / SHAPES).read_text(), baseline)
    ref = base_ref or os.environ.get("FROST_VEC_PERF_BASE", "").strip()
    if not ref or set(ref) == {"0"}:
        ref = "origin/main"
    previous = _blob(root, ref, SHAPES)
    if previous is None:
        return
    prior = read_shapes(previous, baseline)
    for pair, shape in prior.items():
        if pair not in current:
            raise ValueError("FP software method coverage must be retained")
        updated = current[pair]
        if updated != shape:
            raise ValueError(
                "initial FP software measurements and references must be retained"
            )


def main() -> None:
    """Check the software policy or one completed companion benchmark log."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    log = commands.add_parser("check-log")
    log.add_argument("log", type=Path)
    log.add_argument("--vlen", type=int, choices=WIDTHS, required=True)
    history = commands.add_parser("check-list")
    history.add_argument("--base-ref")
    args = parser.parse_args()
    if args.command == "check-log":
        rows = check_shapes_output(args.log.read_text(), args.vlen)
        print(f"verified {len(rows)} FP software methods at VLEN {args.vlen}")
    else:
        check_shapes_history(args.base_ref)
        print("kernel exceptions only shrink; initial FP software methods retained")


if __name__ == "__main__":
    main()
