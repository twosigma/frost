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

"""Fast tests of the coverage merge and report (tests/coverage_report.py)."""

import errno
import shutil
from pathlib import Path
from typing import IO, Any

import pytest

import ci_parallel
import coverage_report

ROOT = coverage_report.REPO_ROOT


def _record(
    kind: str,
    module: str,
    comment: str,
    count: int,
    *,
    source: str = "hw/rtl/lib/cache/frost_cache.sv",
    line: int = 10,
    column: int = 3,
    top: str = "frost",
    recorded: str | None = None,
) -> str:
    """Return one coverage record in Verilator's format, from toplevel ``top``.

    ``recorded`` is the source path as written, for forms other than a path under the root.
    """
    keys = {
        "f": recorded if recorded is not None else str(ROOT / source),
        "l": str(line),
        "n": str(column),
        "t": kind,
        "page": f"v_{kind}/{module}",
        "o": comment,
        "h": f"{top}.u_{module}.u_*",
    }
    body = "".join(f"\x01{name}\x02{value}" for name, value in keys.items())
    return f"C '{body}' {count}\n"


def _write(path: Path, *records: str) -> Path:
    """Write a coverage file holding records."""
    path.write_text("# SystemC::Coverage-3\n" + "".join(records), encoding="utf-8")
    return path


def test_parse_point_reads_every_key() -> None:
    """The parser keeps each field and drops the parameter suffix of a module."""
    record = _record("user", "frost_cache__N4_W2", "cover_x", 7, line=42, column=5)
    point = coverage_report.parse_point(record.encode())
    assert point == coverage_report.CoveragePoint(
        kind="user",
        module="frost_cache",
        file=str(ROOT / "hw/rtl/lib/cache/frost_cache.sv"),
        line=42,
        column=5,
        comment="cover_x",
        count=7,
        soc_count=7,
        soc_instrumented=True,
    )
    bench = _record("user", "frost_cache", "cover_x", 7, top="frost_cache_test_harness")
    bench_point = coverage_report.parse_point(bench.encode())
    assert bench_point is not None and bench_point.soc_count == 0
    assert not bench_point.soc_instrumented
    assert coverage_report.parse_point(b"# SystemC::Coverage-3\n") is None


def test_specializations_of_a_module_share_a_point(tmp_path: Path) -> None:
    """A location counts once, hit if any specialization of its module hit it."""
    data = _write(
        tmp_path / "a.dat",
        _record("line", "sdp_dist_ram__A3", "block", 0),
        _record("line", "sdp_dist_ram__A7", "block", 4),
        _record("line", "sdp_dist_ram__A7", "block", 0, line=11),
    )
    points = sorted(coverage_report.read_points(data), key=lambda point: point.line)
    assert [(point.line, point.count) for point in points] == [(10, 4), (11, 0)]


def test_merge_adds_runs_instances_and_parameter_sets(tmp_path: Path) -> None:
    """A merge sums a location's counts by toplevel, whatever its instances or parameters."""
    first = _write(
        tmp_path / "bench.dat",
        _record(
            "user", "frost_cache__N4", "cover_a", 2, top="frost_cache_test_harness"
        ),
        _record(
            "user", "frost_cache__N2", "cover_a", 1, top="frost_cache_test_harness"
        ),
        _record("line", "frost_cache", "block", 0, line=11),
    )
    second = _write(
        tmp_path / "soc.dat",
        _record("user", "frost_cache__N8", "cover_a", 3),
        _record("line", "frost_cache", "block", 0, line=11),
    )
    output = tmp_path / "merged.dat"
    assert coverage_report.merge([first, second], output) == [first, second]
    text = output.read_text(encoding="utf-8")
    assert text.startswith("# SystemC::Coverage-3\n")
    records = sorted(line for line in text.splitlines() if line.startswith("C '"))
    # The bench's two parameter sets become one record, apart from the SoC's.
    assert len(records) == 3
    assert all(".u_" not in record for record in records)
    assert "\x01h\x02frost_cache_test_harness\x01" in "".join(records)
    points = {point.comment: point for point in coverage_report.read_points(output)}
    assert (points["cover_a"].count, points["cover_a"].soc_count) == (6, 3)
    assert points["cover_a"].module == "frost_cache"
    assert points["block"].count == 0


def test_summary_lists_totals_cover_points_and_modules() -> None:
    """The summary counts each kind, names every unhit cover point, and lists modules."""
    points = [
        coverage_report.CoveragePoint(*fields)
        for fields in (
            ("line", "load_queue", "/x/load_queue.sv", 1, 1, "block", 3),
            ("line", "load_queue", "/x/load_queue.sv", 2, 1, "block", 0),
            ("toggle", "load_queue", "/x/load_queue.sv", 3, 1, "a:0->1", 1),
            ("user", "load_queue", "/x/load_queue.sv", 9, 3, "cover_hit", 12, 10),
            ("user", "load_queue", "/x/load_queue.sv", 8, 3, "cover_missed", 0),
            ("user", "load_queue", "/x/load_queue.sv", 7, 3, "cover_bench", 4, 0),
            ("branch", "dispatch", "/x/dispatch.sv", 5, 1, "if", 1),
        )
    ]
    text = coverage_report.summary_markdown(points, ["a.dat", "b.dat"])
    assert "Merged from 2 coverage files." in text
    assert "- `b.dat`" in text
    assert "| Line | 1 | 2 | 50.0% |" in text
    assert "| Cover points | 2 | 3 | 66.7% |" in text
    assert "Not hit by any run: `load_queue.cover_missed`." in text
    assert (
        "Hit only by unit benches, not by a whole-SoC run: `load_queue.cover_bench`."
        in text
    )
    assert "| `load_queue` | `cover_hit` | 12 | 10 | `/x/load_queue.sv:9` |" in text
    assert (
        "| `load_queue` | `/x/load_queue.sv` | 50.0% (1/2) | - | 100.0% (1/1) | - |"
        in text
    )
    assert "| `dispatch` | `/x/dispatch.sv` | - | 100.0% (1/1) | - | - |" in text


def test_mixed_toggle_sets_merge_in_stages(tmp_path: Path) -> None:
    """Full benches and reduced SoC builds share points without sharing denominators."""
    bench = _write(
        tmp_path / "bench.dat",
        _record("toggle", "cache__N4", "ready", 0, top="cache_tb"),
        _record("toggle", "cache__N4", "valid", 2, top="cache_tb"),
        _record("toggle", "cache__N4", "data[0]", 8, top="cache_tb"),
        _record("toggle", "bench_only", "ready", 1, top="cache_tb"),
    )
    soc = _write(
        tmp_path / "soc.dat",
        _record("toggle", "cache__N8", "ready", 3),
        _record("toggle", "cache__N16", "ready", 4),
        _record("toggle", "cache__N8", "valid", 0),
        _record("toggle", "soc_only", "busy", 0),
    )
    line_only = _write(tmp_path / "line.dat", _record("line", "cache", "block", 9))
    job = tmp_path / "job.dat"
    merged = tmp_path / "merged.dat"
    direct = tmp_path / "direct.dat"
    coverage_report.merge([soc, line_only], job)
    coverage_report.merge([bench, job], merged)
    coverage_report.merge([bench, soc, line_only], direct)
    assert merged.read_bytes() == direct.read_bytes()
    points = coverage_report.read_points(merged)
    cache = {point.comment: point for point in points if point.module == "cache"}
    assert (cache["ready"].count, cache["ready"].soc_count) == (7, 7)
    assert (cache["valid"].count, cache["valid"].soc_count) == (2, 0)
    assert cache["valid"].soc_instrumented
    assert not cache["data[0]"].soc_instrumented
    text = coverage_report.summary_markdown(points, ["bench.dat", "job.dat"])
    assert "| Toggle (all runs) | 4 | 5 | 80.0% |" in text
    assert "| Toggle (whole-SoC) | 1 | 3 | 33.3% |" in text
    assert "100.0% (3/3) | 50.0% (1/2) |" in text
    assert "100.0% (1/1) | - |" in text
    assert "0.0% (0/1) | 0.0% (0/1) |" in text


def test_line_only_soc_does_not_claim_toggle_instrumentation(tmp_path: Path) -> None:
    """A line-only SoC run provides no evidence about bench-only toggle points."""
    data = _write(
        tmp_path / "mixed.dat",
        _record("toggle", "cache", "ready", 0, top="cache_tb"),
        _record("line", "cache", "block", 1),
    )
    text = coverage_report.summary_markdown(coverage_report.read_points(data), [])
    assert "| Toggle (all runs) | 0 | 1 | 0.0% |" in text
    assert "| Toggle (whole-SoC) | 0 | 0 | - |" in text
    assert "0.0% (0/1) | - |" in text


def test_coverage_files_search_directories_and_retain_empty_files(
    tmp_path: Path,
) -> None:
    """Directories are searched, empty files accounted for, and the merge output left out."""
    nested = tmp_path / "job" / "nested"
    nested.mkdir(parents=True)
    first = _write(tmp_path / "job" / "a.dat", _record("line", "m", "block", 1))
    second = _write(nested / "b.dat", _record("line", "m", "block", 1))
    (tmp_path / "job" / "empty.dat").touch()
    output = _write(tmp_path / "job" / "merged.dat", _record("line", "m", "block", 1))
    found = coverage_report.coverage_files([tmp_path / "job"], exclude=output)
    assert found == [first, tmp_path / "job/empty.dat", second]


def test_merge_counts_each_resolved_file_once(tmp_path: Path) -> None:
    """Repeated paths and symlinks count once, while distinct runs still add hits."""
    runs = tmp_path / "runs"
    runs.mkdir()
    first = _write(runs / "a.dat", _record("user", "lq", "cover_a", 7))
    second = _write(runs / "b.dat", _record("user", "lq", "cover_a", 5))
    alias = tmp_path / "alias.dat"
    alias.symlink_to(first)
    merged = tmp_path / "merged.dat"

    assert coverage_report.merge([runs, first, alias, runs], merged) == [first, second]
    (point,) = coverage_report.read_points(merged)
    assert (point.count, point.soc_count) == (12, 12)


@pytest.mark.parametrize("order", ["sorted", "last_descends", "shuffled", "raw"])
def test_report_sums_shared_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Compare shared job points with a per-run merge, including a late alias."""
    runs = tmp_path / "runs"
    runs.mkdir()
    shared = _record("line", "m__W2", "block", 3, recorded="sim_build/m.sv")
    alias = _record(
        "line",
        "m__W8",
        "block",
        7,
        recorded=f"{ROOT}/.ci-cocotb-w2-7_5/sim_build/m.sv",
        top="frost.other",
    )
    soc = _record("toggle", "m", "ready", 0)
    bench = _record("toggle", "m", "ready", 11, top="bench")
    first = _write(runs / "a.dat", shared, shared, soc, bench)
    second = _write(runs / "b.dat", soc, bench, shared, alias)
    (runs / "runs.txt").write_text("a.dat\nb.dat\n")
    expected = tmp_path / "expected.dat"
    coverage_report.merge([runs], expected, require_runs=True)

    jobs = tmp_path / "jobs"
    a, b = jobs / first.name, jobs / second.name
    coverage_report.merge([first], a)
    coverage_report.merge([second], b)
    if order == "raw":
        b.write_bytes(second.read_bytes())
    elif order != "sorted":
        records = b.read_text().splitlines(keepends=True)[1:]
        if order == "last_descends":
            records.append(records.pop(0).rstrip("\n"))
        else:
            records.reverse()
        _write(b, *records)

    decoded: list[bytes] = []
    split = coverage_report.split_record

    def track(record: bytes) -> tuple[dict[str, str], int] | None:
        if record.startswith(b"C ") and record.endswith(b"' 11\n"):
            decoded.append(record)
        return split(record)

    monkeypatch.setattr(coverage_report, "split_record", track)
    monkeypatch.setattr(coverage_report, "write_lcov", lambda *args: None)
    link = tmp_path / "link.dat"
    link.symlink_to(a)
    output = jobs / "report"
    output.mkdir()
    merged = _write(output / "coverage.dat", shared)
    assert coverage_report.report([jobs, link, b], output) == 0
    assert merged.read_bytes() == expected.read_bytes()
    assert "Merged from 2 coverage files." in (output / "summary.md").read_text()
    points = {p.comment: p for p in coverage_report.read_points(merged)}
    assert (points["block"].count, points["block"].soc_count) == (16, 16)
    assert points["ready"].soc_instrumented
    assert (points["ready"].count, points["ready"].soc_count) == (22, 0)
    if order == "sorted":
        # Both jobs supply the same bench point. Its merged record has 22 hits.
        assert len(decoded) == 1


def _job_line(count: str) -> str:
    """Return a canonical line record with the given count text."""
    return f"C '\x01f\x02{ROOT}/m.sv\x01t\x02line' {count}"


@pytest.mark.parametrize(
    "tail",
    [
        "",
        coverage_report.HEADER,
        "C broken",
        _record("unknown", "m", "block", 3),
        _record("line", "m", "block", 3, recorded=""),
        *[_job_line(n) for n in ("", "-1", "+1", "1_0", "2x")],
    ],
)
def test_report_rejects_bad_peer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tail: str
) -> None:
    """A valid peer cannot supply a missing record or validate a second count."""
    valid = _job_line("3\n")
    first = _write(tmp_path / "a.dat", valid)
    other = tmp_path / "b.dat"
    other.write_text(valid + tail if tail.startswith("C ") else tail)
    output = tmp_path / "report"
    output.mkdir()
    stale = _write(output / "coverage.dat", valid)
    command = ["report", str(first), str(other), "--output-dir", str(output)]
    assert coverage_report.main(command) == 1
    assert str(other) in capsys.readouterr().err
    assert not stale.exists()


def test_report_distinguishes_invalid_key_bytes(tmp_path: Path) -> None:
    """A malformed field name must not match a valid replacement character."""
    record = _job_line("1\n").replace("line'", "line\x01\ufffd\x02extra'")
    first = _write(tmp_path / "a.dat", record)
    other = tmp_path / "b.dat"
    other.write_bytes(record.encode().replace("\ufffd".encode(), b"\xff"))
    assert coverage_report.report([first, other], tmp_path / "out") == 1


@pytest.mark.parametrize("open_error", [False, True])
def test_report_reads_one_file_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_error: bool
) -> None:
    """A report works with a single input descriptor and propagates I/O errors."""
    record = _job_line("3\n")
    first = _write(tmp_path / "a.dat", record)
    second = _write(tmp_path / "b.dat", record)
    output = tmp_path / "report"
    original = Path.open
    streams: list[IO[Any]] = []

    def limited_open(path: Path, *args: Any, **kwargs: Any) -> IO[Any]:
        if path == second:
            if any(not stream.closed for stream in streams):
                raise OSError(errno.EMFILE, "only one input descriptor")
            if open_error:
                raise OSError(errno.EIO, "injected open error")
        stream = original(path, *args, **kwargs)
        if path == first:
            streams.append(stream)
        return stream

    monkeypatch.setattr(Path, "open", limited_open)
    monkeypatch.setattr(coverage_report, "write_lcov", lambda *args: None)
    status = coverage_report.report([first, second], output)
    assert streams and all(stream.closed for stream in streams)
    merged = output / "coverage.dat"
    if open_error:
        assert len(streams) == 1
        assert status == 1
        assert not merged.exists()
    else:
        assert status == 0
        (point,) = coverage_report.read_points(merged)
        assert point.count == 6


@pytest.mark.skipif(
    shutil.which("verilator_coverage") is None,
    reason="verilator_coverage is in the frost image",
)
def test_report_merges_runs_and_writes_lcov(tmp_path: Path) -> None:
    """Two runs merge into one report whose lcov file has only line and branch data."""
    runs = tmp_path / "runs"
    runs.mkdir()
    _write(
        runs / "a.dat",
        _record("line", "lq", "block", 2),
        _record("user", "lq", "cover_a", 0, line=20),
        _record("toggle", "lq", "sig:0->1", 1, line=30),
    )
    _write(
        runs / "b.dat",
        _record("line", "lq", "block", 3),
        _record("user", "lq", "cover_a", 5, line=20),
        _record("branch", "lq", "if", 1, line=40, column=1),
        _record("branch", "lq", "else", 0, line=40, column=2),
    )
    report = tmp_path / "report"
    assert coverage_report.report([runs], report) == 0
    text = (report / "summary.md").read_text(encoding="utf-8")
    assert "Every cover point was hit." in text
    assert "| `lq` | `cover_a` | 5 |" in text
    info = (report / "coverage.info").read_text(encoding="utf-8")
    assert "SF:hw/rtl/lib/cache/frost_cache.sv\n" in info
    assert "DA:10,5" in info
    # A branch hit once counts as hit.
    assert "BRF:2\nBRH:1\n" in info
    # The toggle and cover points stay out of the lcov branch records.
    assert "DA:30" not in info and "DA:20" not in info
    assert not list(report.glob("*.lines.dat"))


def test_missing_source_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check absolute and relative paths from the annotation working directory."""
    monkeypatch.chdir(tmp_path)
    Path("present.sv").touch()
    first = str(tmp_path / "missing.sv")
    last = "other.sv"
    assert coverage_report.missing_source_paths([last, first, "present.sv", last]) == [
        first,
        last,
    ]


@pytest.mark.skipif(
    shutil.which("verilator_coverage") is None,
    reason="verilator_coverage is in the frost image",
)
def test_report_lists_all_missing_annotation_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """List missing sources from every point kind before running annotation."""
    toggle_source = str(tmp_path / "b.sv")
    user_source = str(tmp_path / "a.sv")
    data = _write(
        tmp_path / "run.dat",
        _record("line", "lq", "block", 1),
        _record("toggle", "lq", "sig:0->1", 1, source=toggle_source),
        _record("toggle", "lq", "sig:1->0", 0, source=toggle_source),
        _record("user", "lq", "cover_a", 0, source=user_source),
    )
    output = tmp_path / "report"
    assert coverage_report.report([data], output, annotate=True) == 1
    assert capsys.readouterr().err.splitlines() == [
        "Missing source files for coverage annotation",
        f"  {user_source}",
        f"  {toggle_source}",
    ]
    assert not (output / "annotated").exists()
    assert coverage_report.report([data], output) == 0


def test_canonical_source_resolves_each_recorded_path_form() -> None:
    """Relative, worker-directory, and absolute paths name the file they were built from."""
    root = Path("/repo")
    assert coverage_report.canonical_source("../verif/a.sv", root) == "/repo/verif/a.sv"
    assert (
        coverage_report.canonical_source("sim_build/g.sv", root)
        == "/repo/tests/sim_build/g.sv"
    )
    assert coverage_report.canonical_source("", root) == ""
    worker = "/repo/.ci-cocotb-w12-7_353518/sim_build/g.sv"
    assert (
        coverage_report.canonical_source(worker, root) == "/repo/tests/sim_build/g.sv"
    )
    # Other workers and run tags name the same regenerated file.
    other = "/repo/.ci-cocotb-w0-1_9/sim_build/g.sv"
    assert coverage_report.canonical_source(other, root) == "/repo/tests/sim_build/g.sv"
    # A relative worker path reaches the final form in one pass, and a second changes nothing.
    relative = "../.ci-cocotb-w0-7_9/sim_build/g.sv"
    once = coverage_report.canonical_source(relative, root)
    assert once == "/repo/tests/sim_build/g.sv"
    assert coverage_report.canonical_source(once, root) == once
    # Other absolute paths stay as recorded, including worker-shaped ones outside the root.
    for path in (
        "/repo/hw/rtl/a.sv",
        "/repo/.ci-cocotb-locks-1/a.sv",
        "/tmp/x.sv",
        "/tmp/vendor/.ci-cocotb-w0-unrelated/a.sv",
        "/repo/sub/.ci-cocotb-w0-7_9/a.sv",
    ):
        assert coverage_report.canonical_source(path, root) == path
    # A nested build directory maps to a file that make coverage-sources does not write.
    nested = "/repo/.ci-cocotb-w3-7_9/sim_build/nested/g.sv"
    assert (
        coverage_report.canonical_source(nested, root)
        == "/repo/tests/sim_build/nested/g.sv"
    )


def test_merge_sums_a_source_recorded_under_different_paths(tmp_path: Path) -> None:
    """Workers record one generated file under their own directories; a merge joins them."""
    runs = tmp_path / "runs"
    runs.mkdir()
    for index, source in enumerate(
        (
            f"{ROOT}/.ci-cocotb-w1-7_1/sim_build/g.sv",
            f"{ROOT}/.ci-cocotb-w2-8_2/sim_build/g.sv",
        )
    ):
        _write(runs / f"{index}.dat", _record("line", "g", "block", 2, recorded=source))
    _write(runs / "rel.dat", _record("line", "g", "rel", 1, recorded="../verif/a.sv"))
    merged = tmp_path / "merged.dat"
    coverage_report.merge([runs], merged)
    points = {point.file: point for point in coverage_report.read_points(merged)}
    assert points[f"{ROOT}/tests/sim_build/g.sv"].count == 4
    assert str(ROOT / "verif" / "a.sv") in points
    assert len(points) == 2


@pytest.mark.skipif(
    shutil.which("verilator_coverage") is None,
    reason="verilator_coverage is in the frost image",
)
def test_report_keeps_missing_canonical_sources_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A relative or worker-directory source that does not exist still fails the report."""
    data = _write(
        tmp_path / "run.dat",
        _record("line", "lq", "relative", 1, recorded="../no_such_dir/a.sv"),
        _record(
            "line",
            "lq",
            "worker",
            1,
            recorded=str(ROOT / ".ci-cocotb-w1-7_1" / "no_such_generated.sv"),
        ),
    )
    assert coverage_report.report([data], tmp_path / "report", annotate=True) == 1
    assert capsys.readouterr().err.splitlines() == [
        "Missing source files for coverage annotation",
        f"  {ROOT}/no_such_dir/a.sv",
        f"  {ROOT}/tests/no_such_generated.sv",
    ]


def test_annotation_groups_separate_sources_with_one_name() -> None:
    """Sources that share a file name never share a verilator_coverage run."""
    groups = coverage_report.annotation_groups(
        ["/r/tests/sim_build/p.sv", "/r/hw/p.sv", "/r/hw/q.sv", "/r/hw/p.sv"]
    )
    assert groups == [["/r/hw/p.sv", "/r/hw/q.sv"], ["/r/tests/sim_build/p.sv"]]
    for group in groups:
        assert len({Path(source).name for source in group}) == len(group)


@pytest.mark.skipif(
    shutil.which("verilator_coverage") is None,
    reason="verilator_coverage is in the frost image",
)
def test_annotation_keeps_sources_that_share_a_name(tmp_path: Path) -> None:
    """Two different sources with one base name each keep their annotation.

    Require annotations even for a fully covered source.
    """
    first = tmp_path / "a" / "pkg.sv"
    second = tmp_path / "b" / "pkg.sv"
    for source, text in (
        (first, "module m; // one\nendmodule\n"),
        (second, "module m; // two\nendmodule\n"),
    ):
        source.parent.mkdir()
        source.write_text(text, encoding="utf-8")
    data = _write(
        tmp_path / "run.dat",
        _record("line", "m", "x", 0, recorded=str(first), line=1),
        _record("line", "m", "y", 1, recorded=str(second), line=1),
    )
    output = tmp_path / "report"
    assert coverage_report.report([data], output, annotate=True) == 0
    annotated = output / "annotated"
    assert "one" in (annotated / "pkg.sv").read_text(encoding="utf-8")
    assert "two" in (annotated / "duplicate-1" / "pkg.sv").read_text(encoding="utf-8")


@pytest.mark.skipif(
    shutil.which("verilator_coverage") is None,
    reason="verilator_coverage is in the frost image",
)
def test_full_report_reuses_parsed_records_without_changing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare all report bytes to separate LCOV, annotation and summary passes."""
    first, second = (tmp_path / directory / "m.sv" for directory in ("a", "b"))
    for path in (first, second):
        path.parent.mkdir()
        path.write_text(
            f"module m; // {path.parent.name}\nendmodule\n", encoding="utf-8"
        )
    data = _write(
        tmp_path / "run.dat",
        _record("line", "m", "block", 3, recorded=str(first), line=1),
        _record("line", "m", "block", 2, recorded=str(first), line=1, top="bench"),
        _record("line", "m", "other", 0, recorded=str(first), line=2),
        _record("branch", "m", "if", 1, recorded=str(second), line=1),
        _record("line", "m", "miss", 0, recorded=str(second), line=2),
        _record("user", "m", "cover_a", 0, recorded=str(first), line=1),
        _record("toggle", "m", "q:0->1", 1, recorded=str(second), line=1, top="bench"),
    )
    reference = tmp_path / "reference"
    merged = reference / "coverage.dat"
    coverage_report.merge([data], merged)
    records = merged.read_bytes().splitlines(keepends=True)
    parse = coverage_report.parse_point
    part = tmp_path / "part.dat"
    with part.open("wb") as copy:
        for record in records:
            point = parse(record)
            if point is None or point.kind in ("line", "branch"):
                copy.write(record)
    coverage_report.write_lcov(part, reference / "coverage.info")
    annotated = reference / "annotated"
    for path, destination in ((first, annotated), (second, annotated / "duplicate-1")):
        with part.open("wb") as copy:
            for record in records:
                point = parse(record)
                if point is None or point.file == str(path):
                    copy.write(record)
        coverage_report.verilator_coverage(
            ["--annotate", str(destination), "--annotate-min", "1", str(part)]
        )
        assert (destination / path.name).is_file()
    summary = coverage_report.summary_markdown(
        coverage_report.read_points(merged), [data.name]
    )
    (reference / "summary.md").write_text(summary, encoding="utf-8")

    parsed: list[bytes] = []

    def track(record: bytes) -> coverage_report.CoveragePoint | None:
        parsed.append(record)
        return parse(record)

    def contents(directory: Path) -> dict[Path, bytes]:
        return {
            path.relative_to(directory): path.read_bytes()
            for path in directory.rglob("*")
            if path.is_file()
        }

    monkeypatch.setattr(coverage_report, "parse_point", track)
    output = tmp_path / "out"
    assert coverage_report.report([data], output, annotate=True) == 0
    assert parsed == records
    assert contents(output) == contents(reference)


def test_report_without_coverage_files_fails(tmp_path: Path) -> None:
    """A report with nothing to merge is an error, not an empty success."""
    (tmp_path / "runs").mkdir()
    assert coverage_report.report([tmp_path / "runs"], tmp_path / "report") == 1


@pytest.mark.parametrize("second", [None, "", coverage_report.HEADER, "C 'bad' 1\n"])
def test_missing_run_in_populated_job(tmp_path: Path, second: str | None) -> None:
    """One valid file must not hide a missing or corrupt sibling."""
    first, other = tmp_path / "a.dat", tmp_path / "b.dat"
    output = tmp_path / "merged.dat"
    command = ["merge", str(tmp_path), "--output", str(output), "--require-runs"]
    output.write_text("stale")
    assert coverage_report.main(command) == 1
    assert not output.exists()
    for path in (first, other):
        coverage_report.record_run(
            {"FROST_COVERAGE": "1", "FROST_COVERAGE_FILE": str(path)}
        )
    _write(first, _record("line", "m", "block", 1))
    if second is not None:
        other.write_text(second)
    assert coverage_report.main(command) == 1
    assert not output.exists()
    _write(other, _record("line", "n", "block", 0))
    assert coverage_report.main(command) == 0
    with pytest.raises(ValueError, match="Stale"):
        coverage_report.record_run(
            {"FROST_COVERAGE": "1", "FROST_COVERAGE_FILE": str(first)}
        )


@pytest.mark.parametrize("relative", [True, False])
def test_parallel_coverage_uses_one_custom_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: bool
) -> None:
    """A strict merge finds every worker beneath the requested coverage directory."""
    monkeypatch.setattr(ci_parallel, "ROOT", tmp_path)
    root = tmp_path / "custom"
    for index in range(2):
        env = {
            "FROST_COVERAGE": "1",
            "FROST_COVERAGE_DIR": "custom" if relative else str(root),
        }
        ci_parallel._worker_coverage(env, index)
        path = Path(env["FROST_COVERAGE_DIR"]) / "run.dat"
        coverage_report.record_run({**env, "FROST_COVERAGE_FILE": str(path)})
        _write(path, _record("line", "m", "block", 1))
    assert (root / "runs.txt").read_text().splitlines() == ["w0/run.dat", "w1/run.dat"]
    output = tmp_path / "merged.dat"
    assert len(coverage_report.merge([root], output, require_runs=True)) == 2
    (root / "w1/run.dat").unlink()
    with pytest.raises(ValueError, match="missing"):
        coverage_report.merge([root], output, require_runs=True)
