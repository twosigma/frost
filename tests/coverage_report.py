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

"""Merge Verilator coverage files and report what the simulations reach.

A simulation built with FROST_COVERAGE=1 writes one coverage file (see
tests/README.md). ``merge`` combines coverage files into one, and ``report``
merges them and writes a report:

    ./scripts/frost.py run python3 tests/coverage_report.py merge tests/coverage --output all.dat
    ./scripts/frost.py run python3 tests/coverage_report.py report tests/coverage

A merge adds up each point's counts across runs, and also across the
instances and the parameter sets of its module, but keeps the counts of
different toplevels apart: a cover point hit only by a unit bench has not
been reached by a whole-SoC run. The report directory holds the merged file
(coverage.dat), its line and branch coverage in lcov format (coverage.info,
with paths relative to the repository root), and summary.md: the totals,
every cover point with its hits in all runs and in whole-SoC runs, and line,
branch, and toggle coverage per module. Toggle totals use the union of the
points collected, with a separate whole-SoC union for builds that collect a
subset. ``--annotate`` also writes annotated copies of the sources with
verilator_coverage and requires the source files to exist. Recorded paths
are made canonical on merge: a relative path is relative to tests/, and a
generated source under a worker directory (.ci-cocotb-w*-*) is the file that
``make -C tests coverage-sources`` writes under tests/ (only the default
SIM_BUILD layout). Annotated sources that share a file name go to
annotated/duplicate-<n>/.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_DIR = REPO_ROOT / "tests" / "coverage_report"
HEADER = "# SystemC::Coverage-3\n"
# The toplevel of the whole-SoC builds: the programs, the ISA suites, and
# TestRIG. Unit benches have toplevels of their own.
SOC_TOPLEVEL = "frost"

# Verilator point types in report order. Line points count statement blocks,
# including case arms. Branch points count if/else and conditional expressions.
# Toggle points count each bit per direction. User points count SystemVerilog
# cover statements.
KIND_TITLES = {
    "line": "Line",
    "branch": "Branch",
    "toggle": "Toggle (all runs)",
    "user": "Cover points",
}


@dataclass(frozen=True)
class CoveragePoint:
    """One coverage point: where it is, what it counts, and its hit counts.

    ``soc_count`` is the part of ``count`` that whole-SoC builds hit.
    ``soc_instrumented`` distinguishes an unhit whole-SoC point from one
    that only a unit bench collected.
    """

    kind: str
    module: str
    file: str
    line: int
    column: int
    comment: str
    count: int
    soc_count: int = 0
    soc_instrumented: bool = False


@dataclass
class Tally:
    """Covered and total points of one kind."""

    covered: int = 0
    total: int = 0

    def add(self, count: int) -> None:
        """Count one point with ``count`` hits."""
        self.total += 1
        if count > 0:
            self.covered += 1

    def cell(self) -> str:
        """Return the percentage and counts as one table cell."""
        if self.total == 0:
            return "-"
        return (
            f"{100 * self.covered / self.total:.1f}% ({self.covered:,}/{self.total:,})"
        )


@dataclass
class ModuleSummary:
    """Per-kind tallies of one module and the files its points come from."""

    tallies: dict[str, Tally] = field(default_factory=lambda: defaultdict(Tally))
    soc_toggle: Tally = field(default_factory=Tally)
    files: Counter[str] = field(default_factory=Counter)


def record_run(env: Mapping[str, str]) -> None:
    """Register one actual launch, after build planning and before starting make."""
    if env.get("FROST_COVERAGE") != "1":
        return
    path = Path(env["FROST_COVERAGE_FILE"])
    directory = Path(env.get("FROST_COVERAGE_ROOT") or path.parent)
    if path.exists():
        raise ValueError(f"Stale coverage before launch: {path}")
    # Workers have private subdirectories. One append to the shared manifest
    # keeps the launch visible even if a whole worker directory disappears.
    with (directory / "runs.txt").open("a") as stream:
        stream.write(f"{path.relative_to(directory)}\n")


def check_runs(directory: Path, files: Sequence[Path]) -> None:
    """Require exactly one fresh file for each recorded simulation."""
    manifest = directory / "runs.txt"
    expected = [directory / name for name in manifest.read_text().splitlines()]
    if (
        not expected
        or len(expected) != len(set(expected))
        or sorted(expected) != sorted(files)
    ):
        raise ValueError(
            f"Coverage runs differ from {manifest}: expected {len(expected)} unique files, "
            f"missing {sorted(set(expected) - set(files))}, unexpected {sorted(set(files) - set(expected))}"
        )


def coverage_files(paths: Iterable[Path], exclude: Path | None = None) -> list[Path]:
    """Return the coverage files that paths name: files as given, directories searched.

    Only the merge output is excluded. Missing or empty inputs fail the merge.
    """
    found: list[Path] = []
    for path in paths:
        if path.is_dir():
            found.extend(sorted(path.rglob("*.dat")))
        elif path.is_file():
            found.append(path)
        else:
            raise ValueError(f"Missing coverage input: {path}")
    skip = exclude.resolve() if exclude is not None else None
    return [path for path in found if skip is None or path.resolve() != skip]


def split_record(record: bytes) -> tuple[dict[str, str], int] | None:
    r"""Split one ``C '<keys>' <count>`` record into its keys and its count.

    Each key is ``\x01<name>\x02<value>``. Other lines return None.

    >>> split_record(b"C '\x01t\x02user\x01o\x02cover_x' 3\n")
    ({'t': 'user', 'o': 'cover_x'}, 3)
    """
    if not record.startswith(b"C '"):
        return None
    body, separator, count = record.rstrip(b"\r\n").rpartition(b"' ")
    if not separator or not count.isdigit():
        return None
    keys: dict[str, str] = {}
    for item in body[3:].split(b"\x01"):
        name, _, value = item.partition(b"\x02")
        if name:
            keys[name.decode()] = value.decode(errors="replace")
    return keys, int(count)


def module_name(page: str) -> str:
    """Return the module of a page key, without Verilator's parameter suffix.

    >>> module_name("v_toggle/lq_l0_cache__D80_X40")
    'lq_l0_cache'
    """
    return page.partition("/")[2].partition("__")[0]


def toplevel(hierarchy: str) -> str:
    """Return the toplevel of an instance hierarchy key, its first name.

    >>> toplevel("frost.cpu_and_memory_subsystem.u_*.cover_x")
    'frost'
    """
    return hierarchy.partition(".")[0]


@lru_cache(maxsize=4096)
def canonical_source(path: str, root: Path = REPO_ROOT) -> str:
    """Return the path of the file a recorded source path was built from.

    A relative path was recorded by a build that ran in tests/. A parallel
    cocotb worker builds in a directory that stands in for tests/
    (tests/ci_parallel.py: ``<root>/.ci-cocotb-w<index>-<run tag>``), so the
    generated sources it records lie under that directory; they map to the files
    that ``make -C tests coverage-sources`` writes under tests/. Only the default
    SIM_BUILD layout (``sim_build/<file>``) is regenerated: a nested build
    directory maps to a file that does not exist and fails the report. Other
    paths, including worker-shaped paths outside the root, are unchanged.

    >>> canonical_source("../verif/x.sv", Path("/workspace"))
    '/workspace/verif/x.sv'
    >>> canonical_source("/workspace/.ci-cocotb-w1-7_5/sim_build/p.sv", Path("/workspace"))
    '/workspace/tests/sim_build/p.sv'
    >>> canonical_source("../.ci-cocotb-w1-7_5/sim_build/p.sv", Path("/workspace"))
    '/workspace/tests/sim_build/p.sv'
    >>> canonical_source("/workspace/hw/rtl/frost.sv", Path("/workspace"))
    '/workspace/hw/rtl/frost.sv'
    >>> canonical_source("/other/.ci-cocotb-w1-7_5/a.sv", Path("/workspace"))
    '/other/.ci-cocotb-w1-7_5/a.sv'
    """
    if not path:
        return path
    if not os.path.isabs(path):
        path = os.path.normpath(root / "tests" / path)
    match = re.fullmatch(
        rf"{re.escape(str(root))}/\.ci-cocotb-w\d+-[^/]+/(.*)", path, re.DOTALL
    )
    return f"{root}/tests/{match.group(1)}" if match else path


def merge_key(keys: dict[str, str]) -> str:
    """Return the identity a merge sums counts by.

    It is every key in key order, with the instance hierarchy cut to its
    toplevel, the page naming the module without its parameter suffix, and
    the source path canonical.
    """
    merged = dict(keys)
    if "f" in merged:
        merged["f"] = canonical_source(merged["f"])
    if "h" in merged:
        merged["h"] = toplevel(merged["h"])
    if "page" in merged:
        kind = merged["page"].partition("/")[0]
        merged["page"] = f"{kind}/{module_name(merged['page'])}"
    return "".join(f"\x01{name}\x02{merged[name]}" for name in sorted(merged))


def parse_point(record: bytes) -> CoveragePoint | None:
    r"""Parse one record of a coverage file into a point; other lines return None.

    >>> parse_point(b"C '\x01t\x02user\x01page\x02v_user/lq__D8\x01o\x02c' 3\n").module
    'lq'
    """
    parsed = split_record(record)
    if parsed is None:
        return None
    keys, count = parsed
    return CoveragePoint(
        kind=keys.get("t", ""),
        module=module_name(keys.get("page", "")),
        file=sys.intern(keys.get("f", "")),
        line=int(keys.get("l") or 0),
        column=int(keys.get("n") or 0),
        comment=keys.get("o", ""),
        count=count,
        soc_count=count if toplevel(keys.get("h", "")) == SOC_TOPLEVEL else 0,
        soc_instrumented=toplevel(keys.get("h", "")) == SOC_TOPLEVEL,
    )


def read_points(
    path: Path,
    *,
    line_and_branch: BinaryIO | None = None,
    record_sources: list[str | None] | None = None,
) -> list[CoveragePoint]:
    """Return the points of a coverage file, one per source location.

    The points of every toplevel, instance, and parameter set of a module at
    one source location become one point, which counts as covered when any of
    them was. On the same pass, optionally copy the original line and branch
    records for LCOV and index each record by its interned source path for
    annotation. A header has no point and belongs in every copy.
    """
    counts: dict[tuple[str, str, str, int, int, str], list[int]] = defaultdict(
        lambda: [0, 0]
    )
    soc_keys = set()
    with path.open("rb") as stream:
        for record in stream:
            point = parse_point(record)
            if line_and_branch is not None and (
                point is None or point.kind in ("line", "branch")
            ):
                line_and_branch.write(record)
            if record_sources is not None:
                record_sources.append(point.file if point is not None else None)
            if point is not None:
                key = (
                    point.kind,
                    point.module,
                    point.file,
                    point.line,
                    point.column,
                    point.comment,
                )
                counts[key][0] += point.count
                counts[key][1] += point.soc_count
                if point.soc_instrumented:
                    soc_keys.add(key)
    return [
        CoveragePoint(
            *key, count=count[0], soc_count=count[1], soc_instrumented=key in soc_keys
        )
        for key, count in counts.items()
    ]


@lru_cache(maxsize=4096)
def relative_path(path: str, root: Path = REPO_ROOT) -> str:
    """Return path relative to the repository root when it lies inside it.

    >>> relative_path("/workspace/hw/rtl/frost.sv", Path("/workspace"))
    'hw/rtl/frost.sv'
    >>> relative_path("/other/x.sv", Path("/workspace"))
    '/other/x.sv'
    """
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return path


def cover_names(points: Iterable[CoveragePoint]) -> str:
    """Return cover points as a comma-separated list of ``module.name``."""
    return ", ".join(f"`{point.module}.{point.comment}`" for point in points)


def summary_markdown(points: Sequence[CoveragePoint], inputs: Sequence[str]) -> str:
    """Return the Markdown summary of merged coverage points and their input files."""
    totals: dict[str, Tally] = defaultdict(Tally)
    soc_toggle = Tally()
    modules: dict[str, ModuleSummary] = defaultdict(ModuleSummary)
    for point in points:
        totals[point.kind].add(point.count)
        summary = modules[point.module]
        summary.tallies[point.kind].add(point.count)
        if point.kind == "toggle" and point.soc_instrumented:
            soc_toggle.add(point.soc_count)
            summary.soc_toggle.add(point.soc_count)
        summary.files[relative_path(point.file)] += 1

    lines = [
        "## Coverage",
        "",
        f"Merged from {len(inputs):,} coverage file{'' if len(inputs) == 1 else 's'}.",
        "",
        "<details><summary>Coverage files</summary>",
        "",
        *(f"- `{name}`" for name in inputs),
        "",
        "</details>",
        "",
        "Each toggle point is one source bit and transition direction. Toggle",
        "figures count their union across runs, instances, and parameter sets.",
        "Whole-SoC toggle figures use only the",
        "points collected by whole-SoC builds. An omitted point is outside that",
        "denominator; a collected point with zero hits is uncovered. These",
        "figures do not imply that every signal was instrumented.",
        "",
        "| Coverage | Covered | Points | Percent |",
        "| --- | ---: | ---: | ---: |",
    ]
    for kind, title in KIND_TITLES.items():
        tally = totals.get(kind, Tally())
        percent = f"{100 * tally.covered / tally.total:.1f}%" if tally.total else "-"
        lines.append(f"| {title} | {tally.covered:,} | {tally.total:,} | {percent} |")
        if kind == "toggle":
            percent = (
                f"{100 * soc_toggle.covered / soc_toggle.total:.1f}%"
                if soc_toggle.total
                else "-"
            )
            lines.append(
                f"| Toggle (whole-SoC) | {soc_toggle.covered:,} | "
                f"{soc_toggle.total:,} | {percent} |"
            )

    covers = sorted(
        (point for point in points if point.kind == "user"),
        key=lambda point: (point.module, point.file, point.line, point.comment),
    )
    missed = [point for point in covers if point.count == 0]
    bench_only = [point for point in covers if point.count and not point.soc_count]
    lines += ["", "### Cover points", ""]
    if not covers:
        lines.append("No cover points.")
    else:
        if missed:
            lines += [f"Not hit by any run: {cover_names(missed)}.", ""]
        else:
            lines += ["Every cover point was hit.", ""]
        if bench_only:
            lines += [
                "Hit only by unit benches, not by a whole-SoC run: "
                f"{cover_names(bench_only)}.",
                "",
            ]
        lines += [
            "| Module | Cover point | Hits | Whole-SoC hits | Source |",
            "| --- | --- | ---: | ---: | --- |",
        ]
        for point in covers:
            lines.append(
                f"| `{point.module}` | `{point.comment}` | {point.count:,} | "
                f"{point.soc_count:,} | `{relative_path(point.file)}:{point.line}` |"
            )

    lines += [
        "",
        "### Modules",
        "",
        "| Module | Source | Line | Branch | Toggle (all runs) | Toggle (whole-SoC) |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    rows = []
    for name, summary in modules.items():
        source = summary.files.most_common(1)[0][0] if summary.files else ""
        rows.append((source, name, summary))
    for source, name, summary in sorted(rows):
        cells = " | ".join(
            summary.tallies[kind].cell() if kind in summary.tallies else "-"
            for kind in ("line", "branch", "toggle")
        )
        lines.append(
            f"| `{name}` | `{source}` | {cells} | {summary.soc_toggle.cell()} |"
        )
    return "\n".join(lines) + "\n"


def verilator_coverage(arguments: Sequence[str]) -> None:
    """Run verilator_coverage, raising CalledProcessError if it fails."""
    tool = shutil.which("verilator_coverage")
    if tool is None:
        raise FileNotFoundError(
            "verilator_coverage is not on PATH (it is in the frost image)"
        )
    subprocess.run([tool, *arguments], check=True)


def merge(
    inputs: Sequence[Path], output: Path, *, require_runs: bool = False
) -> list[Path]:
    """Merge each distinct coverage file that inputs name and return those files."""
    if any(path.resolve() == output.resolve() for path in inputs):
        raise ValueError("Use a separate merged coverage output")
    output.unlink(missing_ok=True)
    files = coverage_files(inputs, exclude=output)
    if not files:
        raise ValueError("No coverage files found")
    if require_runs:
        if len(inputs) != 1 or not inputs[0].is_dir():
            raise ValueError("Give one coverage run directory")
        check_runs(inputs[0], files)
    counts: dict[str, int] = defaultdict(int)
    files_by_path: dict[Path, Path] = {}
    for path in files:
        files_by_path.setdefault(path.resolve(), path)
    files = list(files_by_path.values())
    # Jobs write canonical keys. While every key arrived in that form, a
    # lookup matches an already validated point, regardless of input order.
    canonical_inputs = not require_runs and len(files) > 1
    for path in files:
        valid = False
        with path.open("rb") as stream:
            for record in stream:
                encoded = None
                if canonical_inputs and record.startswith(b"C '"):
                    body, _, suffix = record[3:].rpartition(b"' ")
                    # Keep invalid UTF-8 distinct until split_record handles it.
                    encoded = body.decode(errors="surrogateescape")
                    hits = suffix.rstrip(b"\r\n")
                    if encoded in counts and hits.isdigit():
                        counts[encoded] += int(hits)
                        valid = True
                        continue
                parsed = split_record(record)
                if (
                    parsed is not None
                    and parsed[0].get("f")
                    and parsed[0].get("t") in KIND_TITLES
                ):
                    key = merge_key(parsed[0])
                    # A rewritten key may never have appeared as input.
                    # Parse the remaining records in full in that case.
                    if canonical_inputs and key != encoded:
                        canonical_inputs = False
                    counts[key] += parsed[1]
                    valid = True
                elif record.startswith(b"C "):
                    raise ValueError(f"Malformed coverage record in {path}")
        if not valid:
            raise ValueError(f"No coverage records in {path}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as stream:
        stream.write(HEADER)
        for key in sorted(counts):
            stream.write(f"C '{key}' {counts[key]}\n")
    return files


def ci_coverage_files(directory: Path, *, toggle_coverage: bool = False) -> list[Path]:
    """Require a readable coverage payload from each CI coverage producer."""
    from ci_matrix import coverage_artifacts, workflow_jobs

    expected = coverage_artifacts(workflow_jobs(), toggle_coverage=toggle_coverage)
    downloaded = {path.name for path in directory.glob("coverage-job-*")}
    errors = [
        f"missing {name} ({expected[name]})"
        for name in expected
        if name not in downloaded
    ]
    errors.extend(f"unexpected {name}" for name in sorted(downloaded - expected.keys()))
    files = []
    for name in expected.keys() & downloaded:
        payloads = sorted((directory / name).rglob("*.dat"))
        if len(payloads) != 1 or not payloads[0].is_file():
            errors.append(f"{name} ({expected[name]}) must contain one .dat file")
            continue
        required = {"line", "branch"}
        # Some unit designs have no user cover statements. Whole-SoC
        # designs always have them, including with selective toggles.
        unit = " / Unit " in expected[name]
        if not unit:
            required.add("user")
        if toggle_coverage or " / Unit Tests " in expected[name]:
            required.add("toggle")
        found: set[str] = set()
        with payloads[0].open("rb") as stream:
            for record in stream:
                parsed = split_record(record)
                if parsed is not None and parsed[0].get("f") and parsed[0].get("t"):
                    found.add(parsed[0]["t"])
                    if required <= found:
                        break
        if not found:
            errors.append(f"{name} ({expected[name]}) has no coverage records")
        elif missing := required - found:
            errors.append(
                f"{name} ({expected[name]}) missing instrumentation: {sorted(missing)}"
            )
        files.append(payloads[0])
    if errors:
        raise ValueError("Incomplete CI coverage:\n" + "\n".join(sorted(errors)))
    return sorted(files)


def missing_source_paths(sources: Iterable[str]) -> list[str]:
    """Return the distinct recorded paths that do not name files, in sorted order."""
    return sorted(source for source in set(sources) if not Path(source).is_file())


def write_lcov(line_and_branch: Path, info: Path) -> None:
    """Write lcov with repository-relative paths from the filtered records.

    verilator_coverage writes toggle and cover points as lcov branches, so the
    lcov file is written from a copy that holds only line and branch points
    (its --filter-type takes a single type pattern).
    """
    # Without --annotate-min 1, --write-info counts a branch as hit only
    # after ten hits (its default threshold).
    verilator_coverage(
        ["--annotate-min", "1", "--write-info", str(info), str(line_and_branch)]
    )
    text = info.read_text(encoding="utf-8")
    info.write_text(
        "".join(
            f"SF:{relative_path(line[3:].rstrip(chr(10)))}\n"
            if line.startswith("SF:")
            else line
            for line in text.splitlines(keepends=True)
        ),
        encoding="utf-8",
    )


def annotation_groups(sources: Iterable[str]) -> list[list[str]]:
    """Split sources into groups that share no file name.

    verilator_coverage names each annotated file by its base name, so two
    sources with one name would overwrite each other in one run. Each group is
    annotated by its own run; the first holds the first source of every name in
    sorted order, the second holds the second, and so on.
    """
    groups: list[list[str]] = []
    seen: Counter[str] = Counter()
    for source in sorted(set(sources)):
        name = Path(source).name
        if seen[name] == len(groups):
            groups.append([])
        groups[seen[name]].append(source)
        seen[name] += 1
    return groups


def annotate_sources(
    merged: Path,
    output_dir: Path,
    sources: set[str],
    record_sources: Sequence[str | None],
) -> None:
    """Write annotated sources of merged coverage under output_dir.

    Sources that share a file name go to ``output_dir/duplicate-<n>/``, so no
    annotation replaces another.
    """
    for index, group in enumerate(annotation_groups(sources)):
        wanted = set(group)
        part = merged.with_name(f"{merged.stem}.annotate{index}.dat")
        destination = output_dir if index == 0 else output_dir / f"duplicate-{index}"
        try:
            with merged.open("rb") as stream, part.open("wb") as copy:
                for record, source in zip(stream, record_sources, strict=True):
                    if source is None or source in wanted:
                        copy.write(record)
            expected = [destination / Path(source).name for source in group]
            for path in expected:
                path.unlink(missing_ok=True)
            verilator_coverage(
                [
                    "--annotate",
                    str(destination),
                    "--annotate-all",
                    "--annotate-min",
                    "1",
                    str(part),
                ]
            )
            for path in expected:
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError(f"Missing coverage annotation: {path}")
        finally:
            part.unlink()


def report(inputs: Sequence[Path], output_dir: Path, *, annotate: bool = False) -> int:
    """Merge inputs into output_dir and write the report; return an exit status."""
    output_dir.mkdir(parents=True, exist_ok=True)
    merged = output_dir / "coverage.dat"
    try:
        files = merge(inputs, merged)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    info = output_dir / "coverage.info"
    filtered = info.with_suffix(".lines.dat")
    record_sources: list[str | None] = []
    try:
        with filtered.open("wb") as copy:
            points = read_points(
                merged,
                line_and_branch=copy,
                record_sources=record_sources if annotate else None,
            )
        write_lcov(filtered, info)
    finally:
        filtered.unlink(missing_ok=True)
    if annotate:
        sources = {source for source in record_sources if source}
        missing = missing_source_paths(sources)
        if missing:
            print(
                "Missing source files for coverage annotation\n"
                + "\n".join(f"  {path}" for path in missing),
                file=sys.stderr,
            )
            return 1
        annotate_sources(merged, output_dir / "annotated", sources, record_sources)
    text = summary_markdown(points, sorted(path.name for path in files))
    (output_dir / "summary.md").write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    merge_parser = commands.add_parser("merge", help="merge coverage files into one")
    merge_parser.add_argument(
        "inputs", nargs="+", type=Path, help="files or directories"
    )
    merge_parser.add_argument(
        "--require-runs", action="store_true", help="check every recorded CI launch"
    )
    merge_parser.add_argument("--output", type=Path, required=True)

    report_parser = commands.add_parser("report", help="merge and summarize")
    report_parser.add_argument(
        "inputs", nargs="+", type=Path, help="files or directories"
    )
    report_parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_REPORT_DIR,
        help="report directory (default tests/coverage_report)",
    )
    report_parser.add_argument(
        "--annotate", action="store_true", help="also write annotated sources"
    )
    report_parser.add_argument(
        "--require-ci-artifacts",
        action="store_true",
        help="require every coverage artifact selected by the CI workflow",
    )
    report_parser.add_argument(
        "--toggle-coverage",
        action="store_true",
        help="with --require-ci-artifacts, require the manual toggle shards",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the merge or report command."""
    arguments = parse_arguments(argv)
    if arguments.command == "merge":
        try:
            files = merge(
                arguments.inputs, arguments.output, require_runs=arguments.require_runs
            )
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        print(f"Merged {len(files)} coverage files into {arguments.output}")
        return 0
    inputs = arguments.inputs
    if arguments.require_ci_artifacts:
        if len(inputs) != 1:
            print("Give one CI artifact download directory", file=sys.stderr)
            return 1
        try:
            inputs = ci_coverage_files(
                inputs[0], toggle_coverage=arguments.toggle_coverage
            )
        except ValueError as error:
            print(error, file=sys.stderr)
            return 1
    return report(inputs, arguments.output_dir, annotate=arguments.annotate)


if __name__ == "__main__":
    sys.exit(main())
