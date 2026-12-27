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
ADDED_BASELINE = BENCH / "added_pairs.json"
ADDED_SLOWER = BENCH / "added_known_slower.json"
VARIANTS = BENCH / "variants.json"
# Main string rows remain strict; the extra memory probes are measurements.
EARLY_EXIT_NAMES = frozenset({"strlen_empty", "strcpy_empty", "memcmp_first_256"})
CROSSOVER_NAMES = frozenset(
    f"{routine}_{size}"
    for routine in (
        "memcpy",
        "memset",
        "memmove",
        "memcmp_equal",
        "memcmp_first",
        "memcmp_last",
        "strlen",
        "strchr_miss",
        "strchr_last",
        "strcpy",
    )
    for size in (16, 32, 64)
)
UNGATED_MEMORY_NAMES = frozenset(
    f"{routine}_{size}"
    for routine in ("memcpy", "memset", "memmove")
    for size in (16, 32, 64)
)
PROTECTED_VARIANTS = frozenset(
    {
        "dot_i8_acc2_m2_n64",
        "dot_i8_acc2_m4_n64",
        "dot_i16_acc2_m4_n64",
        "dot_i8_acc2_m8_n64",
        "dot_i16_acc2_m8_n64",
    }
)
WIDTHS = (128, 256, 512)
Pair = tuple[str, int]
ROW = re.compile(
    r"(PAIR|VARIANT) (\w+) vlen=(\d+) scalar=(\d+) vector=(\d+) "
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
ADDED_SCHEMA = 2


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


def read_exceptions(
    text: str, baseline: dict[Pair, Counts], *, historical: bool = False
) -> set[Pair]:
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
    if not historical and any(name in EARLY_EXIT_NAMES for name, _ in result):
        raise ValueError("early-exit pairs cannot be known-slower entries")
    if not historical and any(name in UNGATED_MEMORY_NAMES for name, _ in result):
        raise ValueError("ungated memory probes cannot be known-slower entries")
    invalid = result - initial_exceptions(baseline)
    if invalid:
        raise ValueError(
            f"exceptions outside the initial slower pairs: {sorted(invalid)}"
        )
    return result


def parse_output(
    output: str,
    width: int,
    baseline: dict[Pair, Counts],
    variants: set[str] | None = None,
    *,
    variant_counts: dict[Pair, Counts] | None = None,
) -> dict[Pair, Counts]:
    """Check row coverage, arithmetic and the final UART verdict."""
    if width not in WIDTHS:
        raise ValueError(f"unsupported vector length: {width}")
    variants = variants or set()
    if variants & {name for name, _ in baseline}:
        raise ValueError("variants must be separate from strict pairs")
    result: dict[Pair, Counts] = {}
    observed_variants: set[str] = set()
    ids: set[int] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith(("PAIR ", "VARIANT ")):
            continue
        match = ROW.fullmatch(line)
        if match is None:
            raise ValueError(f"malformed comparison: {line}")
        kind, name, vl, sc, vc, whole, frac, ident, correct = match.groups()
        observed_width, scalar, vector, row_id = map(int, (vl, sc, vc, ident))
        pair = name, width
        if observed_width != width:
            raise ValueError(
                f"wrong VLEN for {name}: {observed_width}, expected {width}"
            )
        if pair in result or name in observed_variants or row_id in ids:
            raise ValueError(f"duplicate comparison or row ID: {name}/{width}")
        if scalar <= 0 or vector <= 0 or row_id <= 0:
            raise ValueError(f"nonpositive count or ID: {name}/{width}")
        if correct != "OK":
            raise ValueError(f"incorrect vector result: {name}/{width}")
        printed = int(whole) * 1000 + int(frac)
        rounded = (vector * 1000 + scalar // 2) // scalar
        if printed != rounded:
            raise ValueError(f"ratio disagrees with cycle counts: {name}/{width}")
        if kind == "VARIANT":
            if name not in variants:
                raise ValueError(f"unknown experimental variant: {name}/{width}")
            observed_variants.add(name)
            if variant_counts is not None:
                variant_counts[pair] = Counts(scalar, vector)
        else:
            result[pair] = Counts(scalar, vector)
        ids.add(row_id)
    expected = {pair for pair in baseline if pair[1] == width}
    if result.keys() != expected:
        raise ValueError(
            f"incomplete workload roster: missing={sorted(expected - result.keys())}; "
            f"unknown={sorted(result.keys() - expected)}"
        )
    if observed_variants != variants:
        raise ValueError(
            f"incomplete variant roster: {sorted(variants - observed_variants)}"
        )
    if ids != set(range(1, len(expected) + len(variants) + 1)):
        raise ValueError("comparison row IDs must be consecutive from 1")
    # vt_finish emits a verdict on its own line. Saved UART captures can
    # end before the final CRLF. An earlier or embedded marker cannot
    # establish that this invocation completed successfully.
    before, marker, after = output.partition("<<PASS>>")
    if not marker:
        raise ValueError("missing successful program completion")
    if (
        "<<FAIL>>" in output
        or after.strip("\r\n")
        or (before and not before.endswith(("\r", "\n")))
    ):
        raise ValueError("expected a single terminal success marker and no failure")
    # Standalone row fixtures omit the summary. A captured summary must
    # also account for failures outside the timed rows, such as traps.
    if any(
        re.fullmatch(
            r"vec_perf_bench(?:_shapes)?: [0-9]+ checks, [1-9][0-9]* failures",
            line,
        )
        for line in before.splitlines()
    ):
        raise ValueError("benchmark reported failed checks")
    return result


def combine_rosters(
    baseline: dict[Pair, Counts], added: dict[Pair, Counts]
) -> dict[Pair, Counts]:
    """Retain both histories when main admits an existing added workload strictly."""
    overlap = baseline.keys() & added.keys()
    if any(baseline[pair].loses for pair in overlap):
        raise ValueError("overlapping baseline workloads must strictly beat scalar")
    # Main's admitted counts take precedence; the added snapshot stays immutable.
    return {
        pair: counts
        for pair, counts in added.items()
        if pair[0] not in UNGATED_MEMORY_NAMES
    } | baseline


def check_output(
    output: str,
    width: int,
    *,
    baseline: dict[Pair, Counts] | None = None,
    exceptions: set[Pair] | None = None,
    variants: set[str] | None = None,
) -> dict[Pair, Counts]:
    """Fail both new losses and stale exceptions for a completed hardware run."""
    if baseline is None:
        baseline = read_baseline((ROOT / BASELINE).read_text())
        crossovers = read_baseline(
            (ROOT / ADDED_BASELINE).read_text(), schema_version=ADDED_SCHEMA
        )
        if exceptions is None:
            exceptions = read_exceptions((ROOT / KNOWN_SLOWER).read_text(), baseline)
        baseline = combine_rosters(baseline, crossovers)
        if variants is None:
            variants = read_variants((ROOT / VARIANTS).read_text())
        if not PROTECTED_VARIANTS <= variants | {name for name, _ in baseline}:
            raise ValueError("protected variant coverage must be retained")
    if exceptions is None:
        exceptions = read_exceptions((ROOT / KNOWN_SLOWER).read_text(), baseline)
    experimental: dict[Pair, Counts] = {}
    rows = parse_output(output, width, baseline, variants, variant_counts=experimental)
    checked = rows | {
        pair: counts
        for pair, counts in experimental.items()
        if pair[0] in PROTECTED_VARIANTS
    }
    failures = []
    for pair, counts in checked.items():
        label = (
            f"{pair[0]}/VLEN{pair[1]} (vector {counts.vector}, scalar {counts.scalar})"
        )
        if pair[0] in EARLY_EXIT_NAMES and pair in exceptions:
            failures.append(f"early-exit pair cannot be a known-slower entry: {label}")
            continue
        if counts.loses and (pair not in exceptions or pair[0] in PROTECTED_VARIANTS):
            failures.append(f"new slower pair: {label}")
        elif not counts.loses and pair in exceptions:
            failures.append(
                f"recovered pair must leave its known-slower ledger: {label}"
            )
    if failures:
        raise ValueError("vector/scalar ratchet failed:\n" + "\n".join(failures))
    return rows


def read_variants(text: str) -> set[str]:
    """Read explicitly experimental methods; their results still require checking."""
    raw = json.loads(text)
    if not isinstance(raw, list) or any(
        not isinstance(name, str) or not re.fullmatch(r"\w+", name) for name in raw
    ):
        raise ValueError("variants must be a kernel-name list")
    if len(raw) != len(set(raw)):
        raise ValueError("duplicate experimental variant")
    return set(raw)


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
    if previous_text is not None:
        require_shrink(
            current, read_exceptions(previous_text, baseline, historical=True)
        )
    # No new workload may establish an ordinary exception.
    previous_added = _blob(root, revision, ADDED_BASELINE)
    if previous_added is not None and not (root / ADDED_BASELINE).exists():
        raise ValueError("added measurements and coverage must be retained")
    previous_variants = _blob(root, revision, VARIANTS)
    if previous_variants is not None and not (root / VARIANTS).exists():
        raise ValueError("experimental variant coverage must be retained")
    if (root / ADDED_SLOWER).exists():
        raise ValueError("additional known-slower lists are forbidden")
    if (root / ADDED_BASELINE).exists():
        crossovers = read_baseline(
            (root / ADDED_BASELINE).read_text(), schema_version=ADDED_SCHEMA
        )
        combine_rosters(baseline, crossovers)
        cross_prior = _blob(root, revision, ADDED_BASELINE)
        if cross_prior is not None:
            prior_rows = read_baseline(cross_prior, schema_version=ADDED_SCHEMA)
            if any(
                crossovers.get(pair) != counts for pair, counts in prior_rows.items()
            ):
                raise ValueError("added measurements and coverage must be retained")
            if crossovers.keys() != prior_rows.keys():
                raise ValueError("the added workload roster is fixed")
    if (root / VARIANTS).exists():
        names = read_variants((root / VARIANTS).read_text())
        strict_names = {name for name, _ in baseline}
        if (root / ADDED_BASELINE).exists():
            strict_names = {name for name, _ in combine_rosters(baseline, crossovers)}
        if names & strict_names:
            raise ValueError("variants cannot replace strict pairs")
        if previous_variants is not None:
            removed = read_variants(previous_variants) - names - strict_names
            if removed:
                raise ValueError("experimental variant coverage must be retained")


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
