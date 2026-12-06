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

"""Validate complete vector/scalar comparisons and the shrinking exception set."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
BENCH = Path("sw/apps/vec_perf_bench")
BASELINE = BENCH / "baseline.json"
KNOWN_SLOWER = BENCH / "known_slower.json"
WIDTHS = (128, 256, 512)
Pair = tuple[str, int]
ROW = re.compile(
    r"PAIR (\w+) vlen=(\d+) scalar=(\d+) vector=(\d+) "
    r"ratio=(\d+)\.(\d{3}) id=(\d+) (OK|FAIL)"
)


@dataclass(frozen=True)
class Counts:
    """Completed-call cycle counts; equality does not meet the goal."""

    scalar: int
    vector: int

    @property
    def loses(self) -> bool:
        """Report failure to achieve a strict cycle-count win."""
        return self.vector >= self.scalar


BASELINE_SCHEMA = 3


def read_baseline(
    text: str, *, schema_version: int = BASELINE_SCHEMA
) -> dict[Pair, Counts]:
    """Read historical counts and admitted workloads used as the gate roster."""
    raw = json.loads(text)
    if raw.get("schema_version") != schema_version:
        raise ValueError("unsupported vector performance baseline schema")
    widths = raw["measurements_by_vlen"]
    if set(widths) != {str(w) for w in WIDTHS}:
        raise ValueError("baseline must cover VLEN 128, 256 and 512")
    result: dict[Pair, Counts] = {}
    rosters = []
    for width in WIDTHS:
        names = set()
        for row in widths[str(width)]:
            name = row["kernel"]
            scalar, vector = row["scalar"], row["vector"]
            if not isinstance(name, str) or not re.fullmatch(r"\w+", name):
                raise ValueError("invalid baseline kernel name")
            if any(type(n) is not int or n <= 0 for n in (scalar, vector)):
                raise ValueError("baseline cycle counts must be positive integers")
            if name in names:
                raise ValueError(f"duplicate baseline pair: {name}/{width}")
            names.add(name)
            result[name, width] = Counts(scalar, vector)
        if not names:
            raise ValueError("empty baseline workload roster")
        rosters.append(names)
    if any(names != rosters[0] for names in rosters[1:]):
        raise ValueError("baseline workloads differ across vector lengths")
    return result


def initial_exceptions(baseline: dict[Pair, Counts]) -> set[Pair]:
    """Select exactly the initial main pairs that did not beat scalar."""
    return {pair for pair, counts in baseline.items() if counts.loses}


def read_exceptions(text: str, baseline: dict[Pair, Counts]) -> set[Pair]:
    """Require unique, known pairs that lost in the initial main snapshot."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or set(raw) != {str(w) for w in WIDTHS}:
        raise ValueError("exception list must have exactly the three VLEN keys")
    result: set[Pair] = set()
    for width in WIDTHS:
        names = raw[str(width)]
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            raise ValueError("exception entries must be kernel-name lists")
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate exception at VLEN {width}")
        result.update((name, width) for name in names)
    invalid = result - initial_exceptions(baseline)
    if invalid:
        raise ValueError(
            f"exceptions outside the initial slower pairs: {sorted(invalid)}"
        )
    return result


def parse_output(
    output: str, width: int, baseline: dict[Pair, Counts]
) -> dict[Pair, Counts]:
    """Reject missing, duplicated, malformed, incorrect or wrong-width rows."""
    if width not in WIDTHS:
        raise ValueError(f"unsupported vector length: {width}")
    result: dict[Pair, Counts] = {}
    ids: set[int] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("PAIR "):
            continue
        match = ROW.fullmatch(line)
        if match is None:
            raise ValueError(f"malformed comparison: {line}")
        name, vl, sc, vc, whole, frac, ident, correct = match.groups()
        observed_width, scalar, vector, row_id = map(int, (vl, sc, vc, ident))
        pair = name, width
        if observed_width != width:
            raise ValueError(
                f"wrong VLEN for {name}: {observed_width}, expected {width}"
            )
        if pair in result or row_id in ids:
            raise ValueError(f"duplicate comparison or row ID: {name}/{width}")
        if scalar <= 0 or vector <= 0 or row_id <= 0:
            raise ValueError(f"nonpositive count or ID: {name}/{width}")
        if correct != "OK":
            raise ValueError(f"incorrect vector result: {name}/{width}")
        printed = int(whole) * 1000 + int(frac)
        rounded = (vector * 1000 + scalar // 2) // scalar
        if printed != rounded:
            raise ValueError(f"ratio disagrees with cycle counts: {name}/{width}")
        result[pair] = Counts(scalar, vector)
        ids.add(row_id)
    expected = {pair for pair in baseline if pair[1] == width}
    if result.keys() != expected:
        raise ValueError(
            f"incomplete workload roster: missing={sorted(expected - result.keys())}; "
            f"unknown={sorted(result.keys() - expected)}"
        )
    if ids != set(range(1, len(expected) + 1)):
        raise ValueError("comparison row IDs must be consecutive from 1")
    if "<<PASS>>" not in output:
        raise ValueError("missing successful program completion")
    return result


def check_output(
    output: str,
    width: int,
    *,
    baseline: dict[Pair, Counts] | None = None,
    exceptions: set[Pair] | None = None,
) -> dict[Pair, Counts]:
    """Fail both new losses and stale exceptions for a completed hardware run."""
    if baseline is None:
        baseline = read_baseline((ROOT / BASELINE).read_text())
    if exceptions is None:
        exceptions = read_exceptions((ROOT / KNOWN_SLOWER).read_text(), baseline)
    rows = parse_output(output, width, baseline)
    failures = []
    for pair, counts in rows.items():
        label = (
            f"{pair[0]}/VLEN{pair[1]} (vector {counts.vector}, scalar {counts.scalar})"
        )
        if counts.loses and pair not in exceptions:
            failures.append(f"new slower pair: {label}")
        elif not counts.loses and pair in exceptions:
            failures.append(f"recovered pair must leave known_slower.json: {label}")
    if failures:
        raise ValueError("vector/scalar ratchet failed:\n" + "\n".join(failures))
    return rows


def require_shrink(current: set[Pair], previous: set[Pair]) -> None:
    """Reject additions, including previously removed pairs."""
    added = current - previous
    if added:
        raise ValueError(f"known-slower list may only shrink; added: {sorted(added)}")


def _blob(root: Path, revision: str, path: Path) -> str | None:
    present = subprocess.check_output(
        ["git", "ls-tree", "--name-only", revision, "--", path.as_posix()],
        cwd=root,
        text=True,
    ).strip()
    if not present:
        return None
    return subprocess.check_output(
        ["git", "show", f"{revision}:{path.as_posix()}"],
        cwd=root,
        text=True,
    )


def check_history(base_ref: str | None = None, *, root: Path = ROOT) -> None:
    """Compare with the PR base or push predecessor; never fetch during tests."""
    baseline = read_baseline((root / BASELINE).read_text())
    current = read_exceptions((root / KNOWN_SLOWER).read_text(), baseline)
    ref = base_ref or os.environ.get("FROST_VEC_PERF_BASE", "").strip()
    if not ref or set(ref) == {"0"}:
        ref = "origin/main"
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    if resolved.returncode:
        raise ValueError(
            f"cannot resolve ratchet base {ref}; fetch it before running the check"
        )
    revision = resolved.stdout.strip()
    previous_text = _blob(root, revision, KNOWN_SLOWER)
    previous_baseline = _blob(root, revision, BASELINE)
    if previous_baseline is not None:
        prior_schema = json.loads(previous_baseline).get("schema_version")
        if prior_schema == 2 and BASELINE_SCHEMA == 3:
            # Warmed measurements supersede the single-warmup schema-2 counts.
            prior = read_baseline(previous_baseline, schema_version=2)
            missing = prior.keys() - baseline.keys()
            if missing:
                raise ValueError(
                    "initial measurements and workload coverage must be retained"
                )
            new_losses = {
                pair for pair in baseline.keys() - prior.keys() if baseline[pair].loses
            }
            if new_losses:
                raise ValueError(
                    "new baseline workloads must strictly beat scalar: "
                    f"{sorted(new_losses)}"
                )
            require_shrink(current, initial_exceptions(baseline))
            return
        prior = read_baseline(previous_baseline)
        if any(baseline.get(pair) != counts for pair, counts in prior.items()):
            raise ValueError(
                "initial measurements and workload coverage must be retained"
            )
        new_losses = {
            pair for pair in baseline.keys() - prior.keys() if baseline[pair].loses
        }
        if new_losses:
            raise ValueError(
                "new baseline workloads must strictly beat scalar: "
                f"{sorted(new_losses)}"
            )
    if previous_text is None:
        require_shrink(current, initial_exceptions(baseline))
    else:
        require_shrink(current, read_exceptions(previous_text, baseline))


def main() -> None:
    """Check a saved UART run or compare the exception list with history."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    log = commands.add_parser("check-log")
    log.add_argument("log", type=Path)
    log.add_argument("--vlen", type=int, choices=WIDTHS, required=True)
    history = commands.add_parser("check-list")
    history.add_argument("--base-ref")
    args = parser.parse_args()
    if args.command == "check-log":
        rows = check_output(args.log.read_text(), args.vlen)
        print(f"verified {len(rows)} pairs at VLEN {args.vlen}")
    else:
        check_history(args.base_ref)
        print("known-slower list only shrinks")


if __name__ == "__main__":
    main()
