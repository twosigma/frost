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

"""Tests for the native FPGA build scripts and their dependencies."""

import importlib.util
import json
import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_fpga_build() -> Any:
    """Load the standalone build script without adding it to mypy's graph."""
    module_path = REPO_ROOT / "fpga/build/build.py"
    spec = importlib.util.spec_from_file_location("frost_fpga_build_test", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fpga_build: Any = _load_fpga_build()


@pytest.fixture(autouse=True)
def default_fp_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test without the caller's floating-point or GTY build switches."""
    for name in fpga_build.FP_SWITCHES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(fpga_build.MUL_LANES_ENV, raising=False)
    monkeypatch.delenv(fpga_build.GTY_RX_EQ_ENV, raising=False)


@pytest.fixture(autouse=True)
def _design_without_rvy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the tools for the design without RVY where a test names no design.

    tests/test_fpga_rvy_build.py checks the default design.
    """
    monkeypatch.setattr(fpga_build, "DEFAULT_RVY", False)


@pytest.fixture(autouse=True)
def restore_board_environment() -> Iterator[None]:
    """Keep build.py's board selection from leaking into later application tests."""
    names = ("FROST_DDR_CAPACITY_LOG2_BYTES", "FROST_VECTOR", "FROST_VECTOR_FP_LANES")
    originals = {name: os.environ.get(name) for name in names}
    yield
    for name, original in originals.items():
        if original is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = original


def _write_probe_outputs(work_dir: Path, prefix: str, wns: float = -0.1) -> None:
    """Write usable timing, a native complete-route status, and a clean tool log."""
    _write_stage_utilization(work_dir, prefix, 42)
    timing = work_dir / f"{prefix}_timing.rpt"
    timing.write_text(timing.read_text().replace("-0.100", f"{wns:.3f}"))
    (work_dir / f"{prefix}_status.rpt").write_text(
        (REPO_ROOT / "tests/fixtures/x3_quick_route_status_complete.rpt").read_text()
    )
    (work_dir / f"{prefix}_vivado.log").write_text(
        "route_design completed successfully\n"
    )


def _write_test_selection(work_dir: Path, wns: float) -> None:
    """Certify this test checkpoint as a selected, successfully probed placement."""
    checkpoint = work_dir / "post_place.dcp"
    _write_probe_outputs(work_dir, "post_place_quick_route")
    (work_dir / "post_place_selection.json").write_text(
        json.dumps(
            {
                "schema": "x3_place_selection_v1",
                "selected": "fixture",
                "quick_route_count": fpga_build.x3_quick_route_count(),
                "candidates": [
                    {
                        "label": "fixture",
                        "placed_wns_ns": wns,
                        "checkpoint_sha256": fpga_build.file_sha256(checkpoint)
                        if checkpoint.exists()
                        else None,
                        "quick_route_returncode": 0,
                        "quick_route_wns_ns": -0.1,
                        "quick_route_congestion_warning": False,
                    }
                ],
            }
        )
    )


def _write_place_gate(
    work_dir: Path,
    wns: float = -0.1,
    *,
    bind: bool = False,
    probe_input: bool = False,
    passed: bool | None = None,
) -> None:
    """Write post_place_gate.txt as x3_post_place_gate.tcl does; bind it if asked.

    ``passed`` overrides the native verdict, to write a record whose verdict
    contradicts its printed worst slack.
    """
    if passed is None:
        passed = wns >= -0.201
    (work_dir / "post_place_gate.txt").write_text(
        f"STATUS={'PASS' if passed else 'FAIL'}\n"
        "THRESHOLD_NS=-0.201\nCPU_PERIOD_NS=3.103\n"
        "USER_SETUP_UNCERTAINTY_NS=0.000\n"
        f"STRICT_BELOW_GATE_PATHS={0 if passed else 1}\n"
        f"WORST_SLACK_NS={wns}\n"
    )
    congestion = work_dir / "post_place_congestion.rpt"
    if not congestion.exists():
        congestion.write_text(
            (
                REPO_ROOT / "tests/fixtures/x3_post_place_congestion_clear.rpt"
            ).read_text()
        )
    if not probe_input:
        _write_test_selection(work_dir, wns)
    if bind:
        assert fpga_build.bind_x3_place_gate(work_dir, wns, probe_input=probe_input)


def _write_qualified_descendant(
    work_dir: Path, stage: str, *, final: bool = False
) -> Path:
    """Write a finished output of stage and record it with bind_x3_output_lineage()."""
    consumed = fpga_build.capture_x3_input_lineage(
        work_dir, fpga_build.STEP_REQUIRES_CHECKPOINT[stage]
    )
    assert consumed is not None
    source_dir = work_dir / f"fixture_{stage}"
    source_dir.mkdir(exist_ok=True)
    source = source_dir / f"{fpga_build._TCL_REPORT_PREFIX[stage]}.dcp"
    source.write_bytes(f"completed {stage}".encode())
    name = "final.dcp" if final else fpga_build.STEP_PRODUCES_CHECKPOINT[stage]
    output = work_dir / name
    output.write_bytes(source.read_bytes())
    assert fpga_build.bind_x3_output_lineage(work_dir, stage, name, source, consumed)
    return output


def _load_timing_util_summary() -> Any:
    """Load the README report formatter as a standalone module."""
    module_path = REPO_ROOT / "fpga/build/extract_timing_and_util_summary.py"
    spec = importlib.util.spec_from_file_location("frost_timing_util_test", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


timing_util_summary: Any = _load_timing_util_summary()


def _write_stage_utilization(work_dir: Path, stage: str, luts: int) -> None:
    """Write minimal parseable utilization and matching timing fixtures."""
    for suffix in ("_high_fanout.rpt", "_failing_paths.csv"):
        (work_dir / f"{stage}{suffix}").write_text("fixture\n")
    (work_dir / f"{stage}_util.rpt").write_text(
        f"| CLB LUTs | {luts} | 0 | 0 | 1000 | {luts / 10:.1f} |\n"
    )
    (work_dir / f"{stage}_timing.rpt").write_text(_timing_text())


def _timing_text(setup: str = "-0.100 -1.000 1", hold: int = 0, pulse: int = 0) -> str:
    """Model all three groups of the whole-design summary."""
    return (
        "WNS(ns) TNS(ns) Failing Total WHS THS Failing Total\n"
        "------- -------\n"
        f"{setup} 10 0.010 0.000 {hold} 10 0.1 0.0 {pulse} 10\n"
        "clock_from_mmcm {0.000 1.667} 3.103 322.266\n"
    )


def _record_stage(work: Path, stage: str) -> None:
    """Identify a reference build and its last completed stage."""
    (work / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(
        json.dumps(
            {
                "schema": fpga_build.X3_NETLIST_SCHEMA,
                "vector_fp_lanes": 4,
                "cpu_base_clock_hz": 322265625,
                "cpu_clock_div": 1,
                "ddr_capacity_log2_bytes": 30,
                "fp_switches": fpga_build.FP_SWITCHES,
                "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
            }
        )
    )
    (work / f"{stage}.dcp").write_text("fixture")
    fpga_build.record_reports(work, "x3", stage)


def _qualify_chain(
    work: Path, board: str, through: str, *, final: bool = False
) -> None:
    """Model a completed prefix of the production checkpoint chain."""
    for step in fpga_build.STEPS:
        name = (
            "final.dcp"
            if final and step == through
            else fpga_build.STEP_PRODUCES_CHECKPOINT[step]
        )
        dcp = work / name
        if not dcp.exists():
            dcp.write_text(f"fixture for {name}")
        record = fpga_build.stage_record(work, board, step, name)
        dcp.with_suffix(".stage.json").write_text(json.dumps(record))
        if step == through:
            return


def _image_reports(work: Path, *, status: str = "plain") -> None:
    """Model a successful image worker with newly generated final reports."""
    for name in fpga_build.FINAL_REPORTS:
        (work / name).write_text("fixture")
    _write_stage_utilization(work, "final", 42)
    timing = work / "final_timing.rpt"
    timing.write_text(timing.read_text().replace("-0.100 -1.000 1", "0.050 0.000 0"))
    (work / "image_status.txt").write_text(status)


@pytest.mark.parametrize("override_stage", (None, "post_opt", "post_place"))
@pytest.mark.parametrize("pin_refinement", (False, True))
def test_readme_stage_override_ignores_stale_later_reports(
    tmp_path: Path, override_stage: str | None, pin_refinement: bool
) -> None:
    """Explicit opt/place wins; default collection still prefers final."""
    work_dir = tmp_path / "x3/work"
    work_dir.mkdir(parents=True)
    for stage, luts in (
        ("post_route", 900),
        ("final", 999),
        ("post_opt", 40),
        ("post_place", 42),
    ):
        _write_stage_utilization(work_dir, stage, luts)
    refinement_marker = (
        "Applied two X3 PD target physical pin maps; logical function, "
        "location and fixed flags unchanged"
    )
    (work_dir / "post_place_vivado.log").write_text(
        "# Command line : vivado -tclargs x3 place ExtraNetDelay_high input.dcp 0\n"
        "Set x3 CPU setup clock uncertainty to 0.35 ns (place overconstraint)\n"
        "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
        f'# puts "{refinement_marker}"\n'
        + (f"{refinement_marker}\n" if pin_refinement else "")
    )
    _record_stage(work_dir, override_stage or "final")

    all_util = timing_util_summary.collect_all_board_utilization(
        tmp_path,
        stage_overrides={"x3": override_stage} if override_stage else None,
    )
    util = all_util["x3"]
    assert util["stage"] == (override_stage or "final")
    assert (
        util["luts_used"]
        == {None: 999, "post_opt": 40, "post_place": 42}[override_stage]
    )
    assert util["clock_freq_mhz"] == 322.266
    assert util["timing_met"] is False
    if override_stage == "post_place":
        provenance = (
            "`ExtraNetDelay_high`/0.350"
            " + LOW CELL_BLOAT_FACTOR on `*u_tomasulo/u_int_rs`"
        )
        if pin_refinement:
            provenance += " + PD target pin refinement"
        assert util["report_provenance"] == provenance
        assert provenance in timing_util_summary.format_readme_utilization_section(
            all_util
        )
    else:
        assert "report_provenance" not in util


@pytest.mark.parametrize("stage", ("post_opt", "post_place"))
@pytest.mark.parametrize("missing_report", ("util", "timing"))
def test_readme_missing_selected_report_never_falls_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stage: str, missing_report: str
) -> None:
    """A missing selected report warns instead of borrowing stale final data."""
    work_dir = tmp_path / "x3/work"
    work_dir.mkdir(parents=True)
    _write_stage_utilization(work_dir, "final", 999)
    _write_stage_utilization(work_dir, stage, 42)
    _record_stage(work_dir, stage)
    (work_dir / f"{stage}_{missing_report}.rpt").unlink()

    all_util = timing_util_summary.collect_all_board_utilization(
        tmp_path, stage_overrides={"x3": stage}
    )
    warning = capsys.readouterr().out
    assert "Warning: Selected" in warning
    assert f"{stage}_{missing_report}.rpt" in warning
    assert "x3" not in all_util


def test_readme_stage_override_omits_unverified_boards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrelated board cannot supply unverified reports."""
    monkeypatch.setitem(timing_util_summary.BOARD_INFO, "other", {})
    for board in ("x3", "other"):
        work_dir = tmp_path / board / "work"
        work_dir.mkdir(parents=True)
        _write_stage_utilization(work_dir, "final", 999)
        _write_stage_utilization(work_dir, "post_opt", 42)
    _record_stage(tmp_path / "x3/work", fpga_build.STEP_REPORT_PREFIX["opt"])
    all_util = timing_util_summary.collect_all_board_utilization(
        tmp_path, stage_overrides={"x3": "post_opt"}
    )
    assert all_util["x3"]["stage"] == "post_opt"
    assert "other" not in all_util


@pytest.mark.parametrize(
    ("step", "report_prefix", "report_available"),
    (
        ("opt", "post_opt", True),
        ("place", "post_place", True),
        ("route", "final", True),
        ("opt", "post_opt", False),
        ("place", "post_place", False),
    ),
)
def test_build_main_refreshes_actual_completed_report_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    report_prefix: str,
    report_available: bool,
) -> None:
    """The real CLI passes its returned report prefix, not a stale-file guess."""
    script_dir = tmp_path / "fpga/build"
    work_dir = _sweep_input(script_dir, step)
    _write_stage_utilization(work_dir, "post_route", 900)
    _write_stage_utilization(work_dir, "final", 999)
    monkeypatch.setattr(fpga_build, "__file__", str(script_dir / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", "x3", "--start-at", step, "--stop-after", step]
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )

    def complete_stage(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        if report_available:
            _write_stage_utilization(work_dir, report_prefix, 42)
            _record_stage(work_dir, report_prefix)
        return True, -0.1, report_prefix

    refreshed: list[dict[str, Any]] = []

    def capture_refresh(_script_dir: Path, all_util: dict[str, Any]) -> bool:
        refreshed.append(all_util)
        return True

    monkeypatch.setattr(fpga_build, "run_step", complete_stage)
    monkeypatch.setattr(fpga_build, "run_x3_default_place", complete_stage)
    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", complete_stage)
    monkeypatch.setattr(fpga_build, "generate_bitstream", lambda *_args: True)
    monkeypatch.setattr(
        timing_util_summary, "update_readme_utilization", capture_refresh
    )

    fpga_build.main()

    if report_available:
        assert len(refreshed) == 1
        assert refreshed[0]["x3"]["stage"] == report_prefix
        assert refreshed[0]["x3"]["luts_used"] == 42
    else:
        # No boards have data: main leaves the existing README untouched.
        assert not refreshed


@pytest.mark.parametrize(
    "guide_text",
    [
        pytest.param(None, id="no-guide"),
        pytest.param("# FPGA\n", id="no-markers"),
        pytest.param(
            f"{timing_util_summary.README_UTIL_END}\n"
            f"{timing_util_summary.README_UTIL_START}\n",
            id="reversed-markers",
        ),
    ],
)
def test_reference_build_reports_failed_utilization_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    guide_text: str | None,
) -> None:
    """A real table-write refusal stops the build's success path."""
    script_dir = tmp_path / "fpga/build"
    work_dir = _sweep_input(script_dir, "opt")
    guide = script_dir.parent / "README.md"
    if guide_text is not None:
        guide.write_text(guide_text)
    monkeypatch.setattr(fpga_build, "__file__", str(script_dir / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", "x3", "--start-at", "opt", "--stop-after", "opt"]
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )

    def complete_opt(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        report_prefix = fpga_build.STEP_REPORT_PREFIX["opt"]
        _write_stage_utilization(work_dir, report_prefix, 42)
        _record_stage(work_dir, report_prefix)
        return True, -0.1, report_prefix

    monkeypatch.setattr(fpga_build, "run_step", complete_opt)

    with pytest.raises(SystemExit) as failure:
        fpga_build.main()

    assert failure.value.code == 1
    captured = capsys.readouterr()
    assert "Could not update the FPGA utilization table." in captured.err
    assert "BUILD COMPLETE!" not in captured.out
    assert (guide.read_text() if guide.exists() else None) == guide_text


def test_x3_place_recipe_survives_readme_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generated utilization prose must retain the promoted placement recipe."""
    vivado_log = """\
# Command line       : vivado -mode batch -source build_step.tcl -nojournal -tclargs x3 place ExtraNetDelay_high input.dcp 0
Set x3 CPU setup clock uncertainty to 0.5 ns (place overconstraint)
"""
    work_dir = tmp_path / "x3/work"
    work_dir.mkdir(parents=True)
    _write_stage_utilization(work_dir, "post_place", 42)
    (work_dir / "post_place_vivado.log").write_text(vivado_log)
    _record_stage(work_dir, "post_place")
    monkeypatch.setattr(
        timing_util_summary,
        "extract_utilization",
        lambda _report: {"clock_freq_mhz": 322.266},
    )

    utilization = timing_util_summary.collect_all_board_utilization(tmp_path)
    provenance = utilization["x3"]["report_provenance"]
    assert provenance == "`ExtraNetDelay_high`/0.500"

    section = timing_util_summary.format_readme_utilization_section(utilization)
    assert (
        "**Alveo X3522PV** (UltraScale+ xcux35; "
        "`ExtraNetDelay_high`/0.500 post-place report)" in section
    )
    assert "Virtex" not in section
    assert "MHz" not in section

    # Editing post_place_vivado.log without re-recording invalidates the receipt.
    (work_dir / "post_place_vivado.log").write_text(
        vivado_log
        + "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
    )
    assert timing_util_summary.collect_all_board_utilization(tmp_path) == {}

    _record_stage(work_dir, "post_place")
    utilization = timing_util_summary.collect_all_board_utilization(tmp_path)
    provenance = utilization["x3"]["report_provenance"]
    assert provenance == (
        "`ExtraNetDelay_high`/0.500 + LOW CELL_BLOAT_FACTOR on `*u_tomasulo/u_int_rs`"
    )
    assert provenance in timing_util_summary.format_readme_utilization_section(
        utilization
    )


def test_collect_utilization_uses_verified_report_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Collector parses verified snapshot bytes, including post_place log and CRLF."""
    work_dir = tmp_path / "x3/work"
    work_dir.mkdir(parents=True)
    _write_stage_utilization(work_dir, "post_place", 42)
    # Use CRLF timing/util reports to verify universal newline normalization.
    passing_timing = _timing_text("0.050 0.000 0").replace("\n", "\r\n")
    (work_dir / "post_place_timing.rpt").write_bytes(passing_timing.encode("utf-8"))
    (work_dir / "post_place_util.rpt").write_bytes(
        (work_dir / "post_place_util.rpt").read_text().replace("\n", "\r\n").encode()
    )
    quick_log = (
        "# Command line : vivado -tclargs x3 place Quick input.dcp 0\r\n"
        "Set x3 CPU setup clock uncertainty to 0.35 ns (place overconstraint)\r\n"
    )
    (work_dir / "post_place_vivado.log").write_bytes(quick_log.encode("utf-8"))
    _record_stage(work_dir, "post_place")

    real_verify = timing_util_summary.completed_report_stage
    swapped = False

    def verify_then_swap(
        work: Path,
        board: str,
        requested: str | None,
        **options: dict[str, str] | None,
    ) -> str | None:
        nonlocal swapped
        stage = real_verify(work, board, requested, **options)
        if stage is not None:
            swapped = True
            _write_stage_utilization(work, "post_place", 999)
            (work / "post_place_vivado.log").write_text(
                "# Command line : vivado -tclargs x3 place Explore input.dcp 0\n"
            )
            cfg = json.loads((work / fpga_build.X3_NETLIST_CONFIG_NAME).read_text())
            cfg["vector"] = False
            cfg["vector_fp_lanes"] = 0
            (work / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(json.dumps(cfg))
        return stage

    monkeypatch.setattr(timing_util_summary, "completed_report_stage", verify_then_swap)
    all_util = timing_util_summary.collect_all_board_utilization(tmp_path)
    assert swapped is True
    assert all_util["x3"]["luts_used"] == 42
    assert all_util["x3"]["timing_met"] is True
    assert all_util["x3"]["report_provenance"] == "`Quick`/0.350"

    # A subsequent collection sees the mutated scalar netlist/report and rejects it.
    monkeypatch.setattr(timing_util_summary, "completed_report_stage", real_verify)
    assert timing_util_summary.collect_all_board_utilization(tmp_path) == {}


def test_readme_utilization_uses_xcux35_and_plain_formatting() -> None:
    """Generated README tables name UltraScale+ xcux35 without clock or em-dash."""
    assert timing_util_summary.BOARD_INFO["x3"] == {
        "name": "Alveo X3522PV",
        "family": "UltraScale+",
        "part": "xcux35",
    }
    section = timing_util_summary.format_readme_utilization_section(
        {
            "x3": {
                "stage": "post_synth",
                "clock_freq_mhz": 322.266,
                "luts_used": 405631,
                "luts_available": 1029600,
                "luts_percent": 39.4,
                "lut_distram_used": 30562,
                "lut_srl_used": 1618,
            }
        }
    )
    assert "**Alveo X3522PV** (UltraScale+ xcux35; post-synthesis report)" in section
    assert "|   LUT as Distributed RAM | 30,562 | - | - |" in section
    assert "|   LUT as Shift Register | 1,618 | - | - |" in section
    assert "Virtex" not in section
    assert "MHz" not in section
    assert "\u2014" not in section


@pytest.mark.parametrize("missing", ["", "START", "END", "both", "guide"])
def test_utilization_table_is_written_to_the_fpga_guide(
    tmp_path: Path, missing: str
) -> None:
    """Replace only the marked section, and change nothing if a marker is missing."""
    start = timing_util_summary.README_UTIL_START
    end = timing_util_summary.README_UTIL_END
    # The published guide has one section for the writer to replace.
    published = (REPO_ROOT / "fpga/README.md").read_text()
    assert published.count(start) == published.count(end) == 1
    assert published.index(start) < published.index(end)
    before = "# FPGA\n\n## Supported FPGA Boards\n\n| Board |\n| --- |\n| X3 |\n\n"
    after = "\n\n## Next\n"
    text = f"{before}{start}\nold\n{end}{after}"
    if missing in ("START", "both"):
        text = text.replace(start, "")
    if missing in ("END", "both"):
        text = text.replace(end, "")
    guide = tmp_path / "fpga/README.md"
    guide.parent.mkdir()
    front_page = tmp_path / "README.md"
    front_page.write_text(f"{start}\nfront\n{end}\n")
    if missing != "guide":
        guide.write_text(text)
    utilization = {"x3": {"stage": "final", "luts_used": 42, "luts_available": 100}}
    written = timing_util_summary.update_readme_utilization(
        tmp_path / "fpga/build", utilization
    )
    assert written is (missing == "")
    assert front_page.read_text() == f"{start}\nfront\n{end}\n"
    if missing == "guide":
        assert not guide.exists()
    elif missing:
        assert guide.read_text() == text
    else:
        section = timing_util_summary.format_readme_utilization_section(utilization)
        assert "| CLB LUTs | 42 | 100 |" in section
        assert guide.read_text() == before + section + after


def test_x3_place_provenance_records_manual_bloat_targets() -> None:
    """Provenance lists every manual cell-bloat pattern that matched cells."""
    log = (
        "# Command line : vivado -tclargs x3 place ExtraPostPlacementOpt input.dcp 0\n"
        "Set x3 CPU setup clock uncertainty to 0.45 ns (place overconstraint)\n"
        '# puts "Set CELL_BLOAT_FACTOR $cell_bloat on [llength $bloat_cells] cell(s)"\n'
        "Set CELL_BLOAT_FACTOR MEDIUM on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
        "Set CELL_BLOAT_FACTOR MEDIUM on 1 cell(s) matching '*u_tomasulo/u_mem_rs'\n"
        "WARNING: FROST_PLACE_CELL_BLOAT pattern '*missing' matched no cells\n"
    )
    assert timing_util_summary.extract_x3_place_provenance(log) == (
        "`ExtraPostPlacementOpt`/0.450"
        " + MEDIUM CELL_BLOAT_FACTOR on `*u_tomasulo/u_int_rs`"
        " + MEDIUM CELL_BLOAT_FACTOR on `*u_tomasulo/u_mem_rs`"
    )


@pytest.mark.parametrize("app", ["hello_world", "bootrom"])
def test_initial_firmware_build_leaves_prebuilt_application_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    """Exercise the real Make rules with separate app and synthesis outputs."""
    monkeypatch.delenv("MEM_CONFIG", raising=False)
    for directory in ("common", "lib"):
        shutil.copytree(REPO_ROOT / "sw" / directory, tmp_path / "sw" / directory)
    app_dir = tmp_path / "sw/apps" / app
    app_dir.mkdir(parents=True)
    for path in (REPO_ROOT / "sw/apps" / app).iterdir():
        if path.suffix in {".c", ".h", ".ld"} or path.name == "Makefile":
            shutil.copy2(path, app_dir / path.name)
    subprocess.run(
        ["make", "FPGA_CPU_CLK_FREQ=100000000"], cwd=app_dir, check=True, timeout=120
    )
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in app_dir.iterdir()}
    output = tmp_path / "work/hello_world"
    assert fpga_build.compile_hello_world(tmp_path, output, 200_000_000, app_name=app)
    assert {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in app_dir.iterdir()
    } == before
    stamp = ".frost-build-config.bin"
    assert "FPGA_CPU_CLK_FREQ=100000000|" in (app_dir / stamp).read_text()
    assert "FPGA_CPU_CLK_FREQ=200000000|" in (output / stamp).read_text()
    assert str(output / "sw.elf") in (output / ".frost-deps.o").read_text()
    for name in ("sw.elf", "sw.txt", "sw_ddr.mem", "sw_ddr.txt", "sw_ddr.bin"):
        assert (output / name).is_file()


def test_hello_world_compile_replaces_obsolete_init_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace obsolete init images with the scalar replicas used by the build."""
    app_dir = tmp_path / "sw/apps/hello_world"
    output_dir = tmp_path / "board-work/hello_world"
    app_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)

    obsolete_names = fpga_build.IMEM_OBSOLETE_INIT_IMAGE_NAMES
    assert "sw_imem_even_pc_metadata.mem" in obsolete_names
    assert "sw_imem_odd_pc_metadata_bit3.mem" in obsolete_names
    for name in obsolete_names:
        (output_dir / name).write_text("stale\n")

    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        assert "MEM_CONFIG=bram" in command
        for assignment in command[1:]:
            if assignment.startswith(("MEM_CONFIG=", "FPGA_CPU_CLK_FREQ=")):
                continue
            _name, output_path = assignment.split("=", maxsplit=1)
            Path(output_path).write_text("generated\n")
        return fpga_build.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)

    monkeypatch.setenv("MEM_CONFIG", "ddr")
    assert fpga_build.compile_hello_world(tmp_path, output_dir, 322_265_625)
    scalar_replicas = fpga_build.IMEM_SCALAR_REPLICA_NAMES
    assert scalar_replicas == (
        "is_compressed_lo",
        "is_compressed_hi",
        "even_local_pair_valid",
        "pairable_native_lo",
        "pairable_compressed_hi",
        "pairable_native_hi",
        "slot2_start_valid_lo",
    )
    new_init_names = tuple(
        f"sw_imem_{parity}_{name}.mem"
        for name in scalar_replicas
        for parity in ("even", "odd")
    )
    new_init_variables = tuple(
        f"IMEM_{parity.upper()}_{name.upper()}_FILE"
        for name in scalar_replicas
        for parity in ("even", "odd")
    )
    for name in new_init_names:
        assert (output_dir / name).is_file()
    for name in obsolete_names:
        assert not (output_dir / name).exists()

    common_mk = (REPO_ROOT / "sw/common/common.mk").read_text()
    clean_rule = common_mk[common_mk.index("clean:") :]
    for name in obsolete_names:
        assert name in clean_rule
    for variable, name in zip(new_init_variables, new_init_names, strict=True):
        assert f"{variable} := {name}" in common_mk
        assert (
            f"$({variable})"
            in common_mk[common_mk.index("IMEM_SCALAR_INIT_FILES :=") :]
        )
    assert "$(IMEM_SCALAR_INIT_FILES)" in clean_rule

    generator = (REPO_ROOT / "sw/common/generate_imem_predecode_init.py").read_text()
    generator_replicas = re.findall(r'\("([a-z0-9_]+)", SB_[A-Z0-9_]+\)', generator)
    assert tuple(generator_replicas) == scalar_replicas
    for name in scalar_replicas:
        option = name.replace("_", "-")
        assert f"--even-{option}" in common_mk
        assert f"--odd-{option}" in common_mk
    for retired_option in (
        "--even-compressed-hi",
        "--odd-compressed-hi",
        "--even-pc-metadata",
        "--odd-pc-metadata",
        "--even-pc-metadata-bit2",
        "--odd-pc-metadata-bit3",
    ):
        assert retired_option not in generator
        assert retired_option not in common_mk

    build_tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    tcl_replica_list = re.search(r"foreach scalar_replica \[list ([^\]]+)\]", build_tcl)
    assert tcl_replica_list is not None
    assert (
        tuple(tcl_replica_list.group(1).replace("\\", " ").split()) == scalar_replicas
    )
    assert (
        "read_mem [file join $software_mem_directory "
        "sw_imem_even_${scalar_replica}.mem]" in build_tcl
    )
    assert (
        "read_mem [file join $software_mem_directory "
        "sw_imem_odd_${scalar_replica}.mem]" in build_tcl
    )
    for obsolete_name in obsolete_names:
        assert obsolete_name not in build_tcl


def test_default_x3_place_sweep_retains_controls_and_adds_low_variants() -> None:
    """Give each LOW variant its own directory while retaining every control."""
    directives = fpga_build.X3_PLACER_SWEEP_DIRECTIVES
    uncertainties = fpga_build.make_x3_place_setup_uncertainties_ns(6)
    candidates = fpga_build.make_x3_place_sweep_candidates(
        directives, uncertainties, {}
    )
    controls = [
        candidate for candidate in candidates if candidate.cell_bloat_factor is None
    ]
    variants = [
        candidate for candidate in candidates if candidate.cell_bloat_factor is not None
    ]
    assert len(candidates) == len({candidate.label for candidate in candidates}) == 27
    assert [
        (candidate.directive, candidate.setup_uncertainty_ns) for candidate in controls
    ] == [
        (directive, uncertainty)
        for directive in directives
        for uncertainty in uncertainties
    ] + [("ExtraPostPlacementOpt", 0.425)]
    assert [candidate.label for candidate in variants] == [
        "ExtraNetDelay_high_u0.350_bloatLOW_intRS",
        "ExtraPostPlacementOpt_u0.450_bloatLOW_intRS",
    ]
    for variant in variants:
        assert variant.cell_bloat_factor == "LOW"
        assert variant.cell_bloat_cells == "*u_tomasulo/u_int_rs"


@pytest.mark.parametrize(
    ("directives", "uncertainties", "variant_labels"),
    (
        (["ExtraNetDelay_high"], [0.350], ["ExtraNetDelay_high_u0.350_bloatLOW_intRS"]),
        (
            ["ExtraPostPlacementOpt"],
            [0.450],
            ["ExtraPostPlacementOpt_u0.450_bloatLOW_intRS"],
        ),
        (["ExtraNetDelay_high"], [0.500], []),
        (["ExtraTimingOpt"], [0.350, 0.450], []),
    ),
)
def test_x3_low_variants_require_their_requested_grid_control(
    directives: list[str], uncertainties: list[float], variant_labels: list[str]
) -> None:
    """A narrowed grid gets a LOW variant only beside its control.

    It still gets the off-grid seed, exactly once.
    """
    candidates = fpga_build.make_x3_place_sweep_candidates(
        directives, uncertainties, {}
    )
    assert [
        candidate.label for candidate in candidates if candidate.cell_bloat_factor
    ] == variant_labels
    assert (
        sum(
            candidate.directive == "ExtraPostPlacementOpt"
            and candidate.setup_uncertainty_ns == 0.425
            for candidate in candidates
        )
        == 1
    )


@pytest.mark.parametrize(
    "manual_environment",
    (
        {"FROST_PLACE_CELL_BLOAT": ""},
        {"FROST_PLACE_CELL_BLOAT": "LOW"},
        {
            "FROST_PLACE_CELL_BLOAT": "MEDIUM",
            "FROST_PLACE_CELL_BLOAT_CELLS": "*u_mem_rs",
        },
        {"FROST_PLACE_CELL_BLOAT_CELLS": ""},
        {"FROST_PLACE_CELL_BLOAT_CELLS": "*u_mem_rs"},
    ),
)
def test_explicit_x3_bloat_environment_preserves_manual_sweep(
    manual_environment: dict[str, str],
) -> None:
    """Either bloat variable, even empty, disables automatic LOW variants.

    Every candidate inherits the caller's settings.
    """
    inherited = {"FROST_TEST_MARKER": "retained", **manual_environment}
    candidates = fpga_build.make_x3_place_sweep_candidates(
        fpga_build.X3_PLACER_SWEEP_DIRECTIVES,
        fpga_build.make_x3_place_setup_uncertainties_ns(6),
        inherited,
    )
    assert len(candidates) == 25
    assert all(candidate.cell_bloat_factor is None for candidate in candidates)
    for candidate in candidates:
        child_environment = candidate.environment(inherited)
        assert child_environment is not inherited
        for key, value in inherited.items():
            assert child_environment[key] == value
    assert "FROST_PLACE_SETUP_UNCERTAINTY" not in inherited


@pytest.mark.parametrize(
    "contents",
    (
        "",
        "WARNING: FROST_PLACE_CELL_BLOAT pattern '*u_tomasulo/u_int_rs' matched no cells\n",
        "Set CELL_BLOAT_FACTOR LOW on 0 cell(s) matching '*u_tomasulo/u_int_rs'\n",
        "Set CELL_BLOAT_FACTOR LOW on 2 cell(s) matching '*u_tomasulo/u_int_rs'\n",
        "Set CELL_BLOAT_FACTOR MEDIUM on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n",
        "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_mem_rs'\n",
        "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
        "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_mem_rs'\n",
    ),
)
def test_automatic_x3_bloat_match_validation_rejects_wrong_scope(
    tmp_path: Path, contents: str
) -> None:
    """A LOW variant counts only if its one bloat line sets LOW on one int-RS cell."""
    log = tmp_path / "vivado.log"
    assert not fpga_build.x3_place_cell_bloat_override_is_valid(
        log, "LOW", "*u_tomasulo/u_int_rs"
    )
    log.write_text(contents)
    assert not fpga_build.x3_place_cell_bloat_override_is_valid(
        log, "LOW", "*u_tomasulo/u_int_rs"
    )
    log.write_text(
        "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
    )
    assert fpga_build.x3_place_cell_bloat_override_is_valid(
        log, "LOW", "*u_tomasulo/u_int_rs"
    )


@pytest.mark.parametrize(
    ("memory_factor", "memory_count", "extra", "valid"),
    (
        ("MEDIUM", 1, "", True),
        ("MEDIUM", 0, "", False),
        ("MEDIUM", 2, "", False),
        ("LOW", 1, "", False),
        (None, 1, "", False),
        (
            "MEDIUM",
            1,
            "Set CELL_BLOAT_FACTOR MEDIUM on 1 cell(s) matching '*u_tomasulo/u_rob'\n",
            False,
        ),
    ),
)
def test_x3_bloat_requires_each_requested_hierarchy_exactly_once(
    tmp_path: Path,
    memory_factor: str | None,
    memory_count: int,
    extra: str,
    valid: bool,
) -> None:
    """A two-station recipe cannot silently spread only one or extra hierarchies."""
    log = tmp_path / "vivado.log"
    log.write_text(
        "Set CELL_BLOAT_FACTOR MEDIUM on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
        + (
            f"Set CELL_BLOAT_FACTOR {memory_factor} on {memory_count} cell(s) "
            "matching '*u_tomasulo/u_mem_rs'\n"
            if memory_factor is not None
            else ""
        )
        + extra
    )
    assert (
        fpga_build.x3_place_cell_bloat_override_is_valid(
            log, "MEDIUM", "*u_tomasulo/u_int_rs *u_tomasulo/u_mem_rs"
        )
        is valid
    )


@pytest.mark.parametrize(
    ("matches", "expected_matches", "valid"),
    (
        ((1, 2172), (1, None), True),
        ((1, 1), (1, None), True),
        ((1, 0), (1, None), False),
        ((2, 2172), (1, None), False),
        ((1, 2172), None, False),
        ((1, 2172), (1,), False),
    ),
)
def test_leaf_group_bloat_keeps_hierarchy_scope_strict(
    tmp_path: Path,
    matches: tuple[int, int],
    expected_matches: tuple[int | None, ...] | None,
    valid: bool,
) -> None:
    """Only an explicitly declared group may match multiple primitive cells."""
    patterns = ("*u_tomasulo/u_int_rs", "*u_tomasulo/u_mem_rs/rs_src2_value*")
    log = tmp_path / "vivado.log"
    log.write_text(
        "".join(
            f"Set CELL_BLOAT_FACTOR MEDIUM on {count} cell(s) matching '{pattern}'\n"
            for count, pattern in zip(matches, patterns)
        )
    )
    assert (
        fpga_build.x3_place_cell_bloat_override_is_valid(
            log, "MEDIUM", " ".join(patterns), expected_matches
        )
        is valid
    )


@pytest.mark.parametrize("bloat_match_valid", (True, False))
def test_x3_place_worker_isolates_and_validates_bloat_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bloat_match_valid: bool
) -> None:
    """Give bloat settings only to the LOW worker and require a match for promotion."""
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT", raising=False)
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT_CELLS", raising=False)
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    main_work = tmp_path / "x3/work"
    main_work.mkdir(parents=True)
    (main_work / "post_opt.dcp").write_text("input checkpoint\n")
    _write_stage_utilization(main_work, fpga_build.STEP_REPORT_PREFIX["opt"], 42)
    _record_stage(main_work, fpga_build.STEP_REPORT_PREFIX["opt"])
    _qualify_chain(main_work, "x3", "opt")
    launches: list[tuple[Path, dict[str, str]]] = []

    def fake_popen(_command: list[str], **kwargs: Any) -> Any:
        work_dir = kwargs["cwd"]
        environment = kwargs["env"]
        launches.append((work_dir, environment))
        (work_dir / "post_place.dcp").write_text(work_dir.name)
        _write_place_gate(work_dir, -0.1 if "bloatLOW" in str(work_dir) else -0.15)
        _write_stage_utilization(work_dir, "post_place", 42)
        (work_dir / "vivado.log").write_text("placement fixture\n")
        if environment.get("FROST_PLACE_CELL_BLOAT") == "LOW" and bloat_match_valid:
            kwargs["stdout"].write(
                "Set CELL_BLOAT_FACTOR LOW on 1 cell(s) matching '*u_tomasulo/u_int_rs'\n"
            )
        return SimpleNamespace(pid=len(launches), poll=lambda: 0)

    monkeypatch.setattr(fpga_build.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        fpga_build,
        "extract_timing_from_report",
        lambda path: fpga_build.parse_timing(
            _timing_text(
                "-0.100 -1.000 1" if "bloatLOW" in str(path) else "-0.150 -1.000 1"
            )
        ),
    )
    success, wns, prefix = fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "place",
        ["ExtraNetDelay_high"],
        "placer",
        "unused-vivado",
        keep_temps=True,
        setup_uncertainties_ns=[0.350],
    )
    assert success and prefix == "post_place"
    assert len(launches) == 3
    assert len({work_dir for work_dir, _environment in launches}) == 3
    assert len({id(environment) for _work_dir, environment in launches}) == 3
    for work_dir, environment in launches:
        if "bloatLOW" in work_dir.name:
            assert environment["FROST_PLACE_CELL_BLOAT"] == "LOW"
            assert environment["FROST_PLACE_CELL_BLOAT_CELLS"] == "*u_tomasulo/u_int_rs"
        else:
            assert "FROST_PLACE_CELL_BLOAT" not in environment
            assert "FROST_PLACE_CELL_BLOAT_CELLS" not in environment
    assert "FROST_PLACE_CELL_BLOAT" not in fpga_build.os.environ
    assert "FROST_PLACE_CELL_BLOAT_CELLS" not in fpga_build.os.environ
    promoted = (main_work / "post_place.dcp").read_text()
    assert ("bloatLOW" in promoted) is bloat_match_valid
    assert wns == (-0.1 if bloat_match_valid else -0.15)


def test_place_gate_evidence_is_promoted(tmp_path: Path) -> None:
    """Promote the gate report from the selected placement."""
    seed_work = tmp_path / "seed"
    main_work = tmp_path / "main"
    seed_work.mkdir()
    main_work.mkdir()
    (seed_work / "post_place.dcp").write_bytes(b"checkpoint")
    (seed_work / "post_place_gate_cpu.rpt").write_text("CPU control\n")
    _write_stage_utilization(seed_work, "post_place", 42)
    fpga_build.copy_results_to_main_work(
        seed_work,
        main_work,
        "post_place.dcp",
        "post_place",
        source_report_prefix="post_place",
    )

    assert (main_work / "post_place_gate_cpu.rpt").read_text() == "CPU control\n"


def test_non_guided_winner_clears_stale_guidance_evidence(tmp_path: Path) -> None:
    """Promoting an unguided placement deletes guidance audits left by an older one."""
    seed_work = tmp_path / "seed"
    main_work = tmp_path / "main"
    seed_work.mkdir()
    main_work.mkdir()
    (seed_work / "post_place.dcp").write_bytes(b"new checkpoint")
    (main_work / "post_place_group_audit.txt").write_text("stale audit\n")
    (main_work / "post_place_pin_swap_audit.txt").write_text("stale pin audit\n")
    (main_work / "post_place_flush_guidance_audit.tcldict").write_text(
        "stale flush audit\n"
    )
    (main_work / "post_place_pc_compressed_tail_timing.rpt").write_text(
        "stale compressed timing\n"
    )

    _write_stage_utilization(seed_work, "post_place", 42)
    fpga_build.copy_results_to_main_work(
        seed_work,
        main_work,
        "post_place.dcp",
        "post_place",
        source_report_prefix="post_place",
    )

    assert not (main_work / "post_place_group_audit.txt").exists()
    assert not (main_work / "post_place_pin_swap_audit.txt").exists()
    assert not (main_work / "post_place_pc_compressed_tail_timing.rpt").exists()

    assert not (main_work / "post_place_flush_guidance_audit.tcldict").exists()


def test_post_opt_promotion_clears_stale_audits(tmp_path: Path) -> None:
    """Every post-opt diagnostic must describe the newly promoted DCP."""
    step_work = tmp_path / "step"
    main_work = tmp_path / "main"
    step_work.mkdir()
    main_work.mkdir()
    (step_work / "post_opt.dcp").write_bytes(b"new checkpoint")

    stale_generic_audits = (
        "audit_post_opt_check_timing.rpt",
        "audit_post_opt_exception_coverage.rpt",
        "audit_post_opt_notes.txt",
    )
    for name in stale_generic_audits:
        (main_work / name).write_text("stale generic audit\n")
    stale_fence_diagnostic = "post_opt_fence_coverage_exceptions.rpt"
    (main_work / stale_fence_diagnostic).write_text("retired exception evidence\n")
    (main_work / "audit_post_place_check_timing.rpt").write_text("unrelated audit\n")

    _write_stage_utilization(step_work, fpga_build.STEP_REPORT_PREFIX["opt"], 42)
    fpga_build.copy_results_to_main_work(
        step_work,
        main_work,
        "post_opt.dcp",
        "post_opt",
        source_report_prefix="post_opt",
    )

    assert (main_work / "post_opt.dcp").read_bytes() == b"new checkpoint"
    for name in stale_generic_audits:
        assert not (main_work / name).exists()
    assert not (main_work / stale_fence_diagnostic).exists()
    assert (main_work / "audit_post_place_check_timing.rpt").read_text() == (
        "unrelated audit\n"
    )


def test_x3_opt_does_not_except_fence_deassertion() -> None:
    """FENCE deassertion remains timed through the served-window comparators."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "fence_i_committed_reg" not in tcl
    assert "apply_x3_fence_coverage_exception" not in tcl


def test_optional_predecode_metadata_uses_scalar_overlay() -> None:
    """Check the optional low-BRAM overlay and its fallback.

    Each predicate has a LUTRAM copy per parity in the low 64 KiB. Full-depth
    sideband BRAM provides the simulation reference. Outside the overlay, a
    repeated request loads redecoded predicates into the same output register.
    """
    imem = (REPO_ROOT / "hw/rtl/cpu_and_mem/imem_predecode.sv").read_text()
    assert len(re.findall(r"^module ", imem, re.M)) == 2
    assert "module imem_sideband_scalar_bank #(" in imem
    assert "parameter int unsigned PC_METADATA_OVERLAY_ADDR_WIDTH" in imem
    assert "parameter bit ENABLE_FETCH_METADATA = 1'b0" in imem
    assert "if (ENABLE_FETCH_METADATA) begin : gen_fetch_metadata" in imem
    assert "dont_touch" not in imem
    assert "(ADDR_WIDTH > 14) ? 13 : ADDR_WIDTH - 1" in imem
    assert "input logic i_read_overlay_hit" in imem
    assert "input logic i_slow_read_data" in imem
    assert re.search(
        r"read_q\s*<=\s*i_read_overlay_hit\s*\?\s*"
        r"memory_read_data\[0\]\s*:\s*i_slow_read_data;",
        imem,
    )
    scalar_banks = 2 * len(fpga_build.IMEM_SCALAR_REPLICA_NAMES)
    for predicate in fpga_build.IMEM_SCALAR_REPLICA_NAMES:
        sideband_name = "ImemSb" + "".join(
            word.capitalize() for word in predicate.split("_")
        )
        for parity in ("even", "odd"):
            assert f") u_{parity}_{predicate}_bank (" in imem
            assert f".o_read_data({parity}_{predicate})" in imem
            assert ".i_read_overlay_hit(pc_metadata_overlay_window_hit)" in imem
            assert re.search(
                rf"\.i_slow_read_data\(\s*"
                rf"{parity}_sideband_redecoded\[riscv_pkg::{sideband_name}\]\s*\)",
                imem,
            )
            assert re.search(
                rf"INIT_FILE_{parity.upper()}_{predicate.upper()} =\s*"
                rf'"sw_imem_{parity}_{predicate}\.mem"',
                imem,
            )
    assert (
        len(
            re.findall(
                r"^\s*(?:\(\* dont_touch = \"yes\" \*\) )?imem_sideband_scalar_bank #\(",
                imem,
                re.M,
            )
        )
        == scalar_banks
    )
    assert (
        imem.count(".STORAGE_ADDR_WIDTH(PC_METADATA_OVERLAY_ADDR_WIDTH)")
        == scalar_banks
    )
    assert (
        imem.count(".i_read_overlay_hit(pc_metadata_overlay_window_hit)")
        == scalar_banks
    )
    assert imem.count(".i_slow_read_data(") == scalar_banks
    assert "pc_metadata_overlay_window_hit_q <= pc_metadata_overlay_window_hit;" in imem
    assert "pc_metadata_response_ready_q <=" in imem
    assert "i_port_b_byte_address == pc_metadata_response_address_q" in imem
    assert "i_port_b_next_byte_address == pc_metadata_response_next_address_q" in imem
    assert "pc_metadata_response_history_valid_q <= 1'b0;" in imem
    for parity in ("even", "odd"):
        assert re.search(
            rf"riscv_pkg::imem_make_sideband\(\s*"
            rf"{parity}_read_data_with_fast_rvc_fields\s*\)",
            imem,
        )
    assert "_slow_q" not in imem
    assert "pc_metadata_overlay_window_hit_q ?" not in imem
    for retired in (
        "imem_pc_metadata_bank",
        "pc_metadata_bit2",
        "pc_metadata_bit3",
        "memory_even_slot2_start_valid_lo",
        "memory_odd_slot2_start_valid_lo",
        "INIT_FILE_EVEN_PC_METADATA",
        "INIT_FILE_ODD_PC_METADATA",
    ):
        assert retired not in imem
    for parity in ("even", "odd"):
        assert re.search(
            r"sdp_block_ram_dc_init #\(\s*\.ADDR_WIDTH\(ADDR_WIDTH - 1\),\s*"
            r"\.DATA_WIDTH\(FastLaneWidth\),\s*\.USE_INIT_FILE\(LoadBankImages\),\s*"
            r"\.SIM_EXTERNAL_INIT\(USE_INIT_FILE\),\s*"
            rf"\.INIT_FILE\(INIT_FILE_{parity.upper()}_COMPRESSED\)\s*\)\s*"
            rf"u_{parity}_compressed \(",
            imem,
        )
    assert "localparam int unsigned FastLaneWidth = 4;" in imem
    assert "even_fetch_sideband[1:0] = even_pc_metadata[1:0];" in imem
    assert "odd_fetch_sideband[1:0] = odd_pc_metadata[1:0];" in imem
    overwritten_predicates = {
        "ImemSbEvenLocalPairValid": "even_local_pair_valid",
        "ImemSbPairableNativeLo": "pairable_native_lo",
        "ImemSbPairableCompressedHi": "pc_metadata[2]",
        "ImemSbPairableNativeHi": "pc_metadata[3]",
        "ImemSbSlot2StartValidLo": "slot2_start_valid_lo",
    }
    for parity in ("even", "odd"):
        for sideband_name, source_name in overwritten_predicates.items():
            assert re.search(
                rf"{parity}_fetch_sideband"
                rf"\[riscv_pkg::{sideband_name}\]\s*=\s*"
                rf"{parity}_{re.escape(source_name)};",
                imem,
            )
    assert (
        "pc_metadata_compare_valid_q <= pc_metadata_reset_seen_q && !i_port_b_rst && i_port_b_enable;"
        in imem
    )
    for predicate in (
        "even_local_pair_valid",
        "pairable_native_lo",
        "slot2_start_valid_lo",
    ):
        for parity in ("even", "odd"):
            assert f"p_{parity}_{predicate}_matches_bram" in imem
    assert "p_even_pc_metadata_matches_canonical" in imem
    assert "p_odd_pc_metadata_matches_canonical" in imem
    assert "matches_bram :\n      assert (even_pc_metadata" not in imem

    generator = (REPO_ROOT / "sw/common/generate_imem_predecode_init.py").read_text()
    assert "def make_sideband_bit_replica(" in generator
    assert "FAST_REPLICA_WIDTH = 4" in generator
    assert "make_pc_metadata_bank_replica" not in generator
    assert "make_compressed_hi_replica" not in generator

    # Fetch metadata for the production CPU now comes from its two AXI-backed
    # providers. The fixed-latency presenter remains a TestRIG/unit fixture.
    hart = (REPO_ROOT / "hw/rtl/cpu_top/frost_hart.sv").read_text()
    fetch_provider = (REPO_ROOT / "hw/rtl/cpu_and_mem/fetch_provider.sv").read_text()
    assert "assign fetch_pa0_is_cached = riscv_pkg::pma_cached_ok(" in hart
    for port, signal in (
        ("o_pc_metadata_by_parity", "fetch_metadata[1]"),
        ("o_pc_pairability_by_parity", "fetch_pairability[1]"),
        (
            "o_slot2_start_valid_lo_by_parity",
            "fetch_slot2_valid[1]",
        ),
    ):
        assert f".{port}({signal})" in hart
    assert "pc_metadata_by_parity_q" in fetch_provider
    assert "pc_pairability_by_parity_q" in fetch_provider
    assert "slot2_start_valid_lo_by_parity_q" in fetch_provider

    presenter = (
        REPO_ROOT / "hw/rtl/cpu_and_mem/low_bram_fetch_presenter.sv"
    ).read_text()
    assert "input logic i_response_claim" in presenter
    assert "presented_owner_low_q && presented_pa_valid_q" in presenter
    repeat_condition = (
        r"\(\(!i_response_ready\s*&&\s*!slow_response_published_q\)\s*\|\|\s*"
        r"\(i_publish_hold\s*&&\s*!i_response_overlay_hit\)\)"
    )
    assert re.search(
        r"assign repeat_presented\s*=\s*presented_owner_low_q\s*&&\s*"
        r"presented_pa_valid_q\s*&&\s*!i_retarget\s*&&\s*" + repeat_condition + r";",
        presenter,
        re.S,
    )
    assert re.search(
        r"assign repeat_address\s*=\s*SEPARATE_ADDRESS_RETARGET\s*\?\s*"
        r"\(presented_owner_low_q\s*&&\s*presented_pa_valid_q\s*&&\s*"
        r"!i_address_retarget\s*&&\s*"
        + repeat_condition
        + r"\)\s*:\s*repeat_presented;",
        presenter,
        re.S,
    )
    assert re.search(
        r"assign o_response_valid\s*=\s*i_response_overlay_hit\s*\|\|\s*"
        r"\(presented_owner_low_q\s*&&\s*presented_pa_valid_q\s*&&\s*"
        r"i_response_ready\s*&&\s*!i_publish_hold\s*&&\s*"
        r"!slow_response_published_q\);",
        presenter,
        re.S,
    )
    assert "if (i_retarget) begin" in presenter
    assert "else if (!i_publish_hold) begin" in presenter
    assert "slow_response_published_q <= live_matches_presented;" in presenter
    assert re.search(
        r"o_response_valid\s*&&\s*i_response_claim\s*&&\s*"
        r"!i_response_overlay_hit\s*&&\s*live_matches_presented;",
        presenter,
    )
    assert "pins_match_presented" not in presenter
    assert "(i_pa0 == presented_pa0_q) && (i_pa1 == presented_pa1_q)" in presenter
    assert re.search(r"\bresponse_published_q\b", presenter) is None
    assert "assign o_fetch_pc = repeat_presented ? presented_pc_q : i_pc;" in presenter
    assert "assign o_fetch_address = o_fetch_pc[31:0];" in presenter
    for output_name, live_name, held_name in (
        ("o_fetch_pa_valid", "i_pa_valid", "presented_pa_valid_q"),
    ):
        assert (
            f"assign {output_name} = repeat_presented ? {held_name} : {live_name};"
            in presenter
        )
    # Only PA bits [15:0] take the separate address retarget; the VA, PA[31:16],
    # and the other outputs keep the full retarget.
    assert "parameter bit SEPARATE_ADDRESS_RETARGET = 1'b0" in presenter
    for pa in ("pa0", "pa1"):
        assert (
            f"repeat_presented ? presented_{pa}_q[31:16] : i_{pa}[31:16]" in presenter
        )
        assert f"repeat_address ? presented_{pa}_q[15:0] : i_{pa}[15:0]" in presenter
    assert "presented_pc_q          <= o_fetch_pc;" in presenter
    assert "i_response_ready && !i_retarget" not in presenter

    if_stage = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv").read_text()
    pc_block_match = re.search(r"fetch_pc_decoupled #\((.*?)\n  \);", if_stage, re.S)
    assert pc_block_match is not None
    pc_block = pc_block_match.group(1)
    assert ".i_clk," in pc_block
    for port, signal in (
        ("i_reset", "i_pipeline_ctrl.reset"),
        ("i_f1_resteer", "f1_resteer_raw"),
        ("i_f0_launch", "f0_launch_raw"),
        ("o_fetch_redirect", "o_fetch_redirect"),
        ("o_fetch_cached_retarget", "o_fetch_cached_retarget"),
    ):
        assert f".{port}({signal})" in pc_block
    fetch_pc_decoupled = (
        REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_pc_decoupled.sv"
    ).read_text()
    assert "o_fetch_redirect        <= |npc_sel[5:1];" in fetch_pc_decoupled
    assert (
        "o_fetch_cached_retarget <= (|npc_sel[5:1]) || collapsed_boundary_retarget;"
        in fetch_pc_decoupled
    )
    if_stage_files = (
        REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.f"
    ).read_text()
    assert "cpu_and_mem/cpu/if_stage/fetch_pc_decoupled.sv" in if_stage_files
    assert "cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv" in if_stage_files
    assert (
        "assign o_fetch_live_claim = !any_redirect && f1_push_valid && "
        "!f0_self_loop;" in if_stage
    )

    cpu_and_mem_files = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu_and_mem.f").read_text()
    assert "cpu_and_mem/low_bram_fetch_presenter.sv" in cpu_and_mem_files


def test_x3_flow_carries_no_timing_exceptions() -> None:
    """Reject false-path, multicycle, and max-delay exceptions in build_step.tcl.

    Board, IP, and clock-crossing constraints are outside this check. A pending
    prediction can start the cycle after buffer release, so the release control
    cannot be assumed stable for a false-path exception.
    """
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    for exception in ("set_false_path", "set_multicycle_path", "set_max_delay"):
        assert exception not in tcl
    assert "prediction_release" not in tcl


def test_x3_constraints_define_no_fetch_cluster_pblock() -> None:
    """x3.xdc defines no frost_fetch_cluster pblock."""
    xdc = (REPO_ROOT / "boards/x3/constr/x3.xdc").read_text()
    assert "frost_fetch_cluster" not in xdc


def test_board_ddr_generation_is_capability_gated() -> None:
    """A future BRAM-only board must not require a DDR block-design script."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    registry = tcl.index("set board_build_configs")
    capability = tcl.index(
        "set board_has_ddr [dict get $board_build_config has_ddr]", registry
    )
    guard = re.search(r"    if \{\$board_has_ddr\} \{\n(.*?)\n    \}", tcl, re.DOTALL)
    assert guard is not None
    assert registry < capability < guard.start()
    guarded_body = guard.group(1)
    for operation in (
        "${board_name}_ddr_bd.tcl",
        "create_${board_name}_ddr_bd",
        "get_files ddr_subsys.bd",
        "make_wrapper",
        "add_files -norecurse $ddr_subsys_wrapper",
    ):
        assert operation in guarded_body
    assert re.search(
        r"x3 \[dict create part_number xcux35-vsva1365-3-e has_ddr 1 has_gty 1\]", tcl
    )


def test_board_gty_generation_is_capability_gated() -> None:
    """Create GTY IP only on boards that declare it, before synth generates the IP."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    registry = tcl.index("set board_build_configs")
    capability = tcl.index(
        "set board_has_gty [dict get $board_build_config has_gty]", registry
    )
    guard = re.search(r"    if \{\$board_has_gty\} \{\n(.*?)\n    \}", tcl, re.DOTALL)
    assert guard is not None
    assert registry < capability < guard.start()
    guarded_body = guard.group(1)
    for operation in (
        "${board_name}_gty_ip.tcl",
        "create_${board_name}_gty_ip",
        "[getenv_default FROST_GTY_RX_EQ LPM]",
    ):
        assert operation in guarded_body
    generate = tcl.index("generate_target all [get_ips]")
    # The IP cores, GTY included, synthesize in their own project-mode runs after
    # generation: create_ip_run per core, then one launch per run, each with its own Tcl Store area.
    create_run = tcl.index("create_ip_run $ip_core_xci", generate)
    launch = tcl.index("frost_launch_ip_runs_isolated [list $run] 1", create_run)
    assert guard.end() < generate < create_run < launch

    gty = (REPO_ROOT / "fpga/build/x3_gty_ip.tcl").read_text()
    assert "proc create_x3_gty_ip {{rx_eq_mode LPM}}" in gty
    for setting in (
        "CONFIG.CHANNEL_ENABLE {X0Y28}",
        "CONFIG.TX_REFCLK_SOURCE {X0Y28 clk0}",
        "CONFIG.RX_REFCLK_SOURCE {X0Y28 clk0}",
        "CONFIG.TX_REFCLK_FREQUENCY {161.1328125}",
        "CONFIG.TX_DATA_ENCODING {RAW}",
        "CONFIG.RX_BUFFER_MODE {1}",
        "CONFIG.RX_OUTCLK_SOURCE {RXOUTCLKPMA}",
        "CONFIG.FREERUN_FREQUENCY {150}",
    ):
        assert setting in gty

    # The CPU clock's core: a CPLL-only channel (no COMMON, so the NIC core
    # keeps the quad's QPLL0) whose TXOUTCLK is 322.265625 MHz.
    assert "proc create_x3_cpu_clock_gty_ip {}" in gty
    assert gty.index("proc create_x3_cpu_clock_gty_ip") > gty.index(
        "  create_x3_cpu_clock_gty_ip\n"
    )
    for setting in (
        "CONFIG.CHANNEL_ENABLE {X0Y29}",
        "CONFIG.TX_REFCLK_SOURCE {X0Y29 clk0}",
        "CONFIG.TX_PLL_TYPE {CPLL}",
        "CONFIG.RX_PLL_TYPE {CPLL}",
        "CONFIG.TX_LINE_RATE {6.4453125}",
        "CONFIG.TX_INT_DATA_WIDTH {20}",
        "CONFIG.TX_OUTCLK_SOURCE {TXPROGDIVCLK}",
        "CONFIG.LOCATE_TX_USER_CLOCKING {EXAMPLE_DESIGN}",
    ):
        assert setting in gty

    files = (REPO_ROOT / "boards/x3/x3_frost.f").read_text()
    assert files.index("boards/x3/x3_nic_gty.sv") < files.index("boards/x3/x3_frost.sv")
    assert files.index("boards/x3/x3_cpu_clock_gty.sv") < files.index(
        "boards/x3/x3_frost.sv"
    )
    top = (REPO_ROOT / "boards/x3/x3_frost.sv").read_text()
    assert ".RAW_LOOPBACK(0)" in top
    assert "CLKOUT1" not in top
    xdc = (REPO_ROOT / "boards/x3/constr/x3.xdc").read_text()
    assert (
        "create_clock -period 6.206 -name nic_gty_refclk [get_ports i_nic_refclk_p]"
        in xdc
    )


def _extract_ip_launch_proc(tcl: str) -> str:
    """Extract frost_launch_ip_runs_isolated from build_step.tcl."""
    proc_start = tcl.index("proc frost_launch_ip_runs_isolated")
    proc_end = tcl.index("\n}\n", proc_start) + 3
    return tcl[proc_start:proc_end]


def test_synth_step_clears_project_dir_and_requires_ip_runs(tmp_path: Path) -> None:
    """Clear leftover synth state, clean IP Tcl Store areas, and check IP runs."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    delete_proj = tcl.index("file delete -force $work_directory/vivado_proj")
    delete_tclstore = tcl.index("file delete -force $work_directory/tclstore_ip")
    create_proj = tcl.index(
        "create_project -part $fpga_part_number -force tmp_proj $work_directory/vivado_proj"
    )
    assert delete_proj < delete_tclstore < create_proj
    assert "this flow never creates OOC IP runs" not in tcl

    start = tcl.index("    set ip_synth_runs [list]")
    end = tcl.index("\n    if {$board_has_ddr}", start)
    snippet = tcl[start:end]
    launch_proc = _extract_ip_launch_proc(tcl)
    parent_area = tmp_path / "parent_tclstore"
    parent_area.mkdir()
    (parent_area / "manifest.tcl").write_text("parent\n")

    for mode, expected_code, expected_text in (
        ("normal", 0, "LAUNCHED axi_bram_ctrl_0_synth_1"),
        ("serial", 0, "WAITED axi_bram_ctrl_0_synth_1"),
        ("missing", 1, "IP synthesis run axi_bram_ctrl_0_synth_1 was not created"),
        ("failed", 1, "jtag_axi_0_synth_1 did not complete: synth_design ERROR"),
        ("launch_error", 1, "simulated launch failure"),
    ):
        mode_dir = tmp_path / mode
        mode_dir.mkdir()
        harness = mode_dir / f"ip_runs_{mode}.tcl"
        harness.write_text(
            f"""set mode {mode}
set number_of_parallel_jobs {1 if mode == "serial" else 4}
proc get_ips {{}} {{return {{jtag_axi_0 axi_bram_ctrl_0}}}}
proc get_property {{prop obj}} {{
    global mode
    if {{$prop eq "NAME"}} {{return $obj}}
    if {{$prop eq "PROGRESS"}} {{return "100%"}}
    if {{$prop eq "STATUS"}} {{
        if {{$mode eq "failed"}} {{return "synth_design ERROR"}}
        return "synth_design Complete!"
    }}
    error "unexpected property $prop"
}}
proc get_files {{args}} {{
    set target [lindex $args end]
    if {{[string match *.xci $target]}} {{return $target}}
    return {{}}
}}
set created_runs [list]
proc get_runs {{args}} {{
    global created_runs
    set name [lindex $args end]
    if {{[lsearch -exact $created_runs $name] >= 0}} {{return [list $name]}}
    return {{}}
}}
proc create_ip_run {{xci}} {{
    global created_runs mode
    set base [file rootname $xci]
    if {{$base eq "axi_bram_ctrl_0" && $mode eq "missing"}} {{
        return
    }}
    lappend created_runs ${{base}}_synth_1
}}
proc launch_runs {{runs args}} {{
    global mode
    set area ""
    if {{[info exists ::env(XILINX_TCLSTORE_USERAREA)]}} {{
        set area $::env(XILINX_TCLSTORE_USERAREA)
    }}
    puts "LAUNCHED $runs AREA=$area EXISTS=[file isdirectory $area]"
    if {{$mode eq "launch_error" && $runs eq "axi_bram_ctrl_0_synth_1"}} {{
        error "simulated launch failure"
    }}
}}
proc wait_on_run {{run}} {{puts "WAITED $run"}}
"""
            + launch_proc
            + "\n"
            + snippet
            + """
if {[info exists ::env(XILINX_TCLSTORE_USERAREA)]} {
    puts "AFTER_AREA=$::env(XILINX_TCLSTORE_USERAREA)"
} else {
    puts "AFTER_AREA=<unset>"
}
"""
        )
        env = dict(os.environ)
        env["XILINX_TCLSTORE_USERAREA"] = str(parent_area)
        result = subprocess.run(
            ["tclsh", str(harness)],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=mode_dir,
            env=env,
        )
        assert result.returncode == expected_code, (mode, result.stdout, result.stderr)
        combined = result.stdout + result.stderr
        assert expected_text in combined
        if mode == "serial":
            assert combined.index("WAITED jtag_axi") < combined.index(
                "LAUNCHED axi_bram"
            )
        if mode == "normal":
            for run in ("jtag_axi_0_synth_1", "axi_bram_ctrl_0_synth_1"):
                expected_area = str((mode_dir / "tclstore_ip" / run).resolve())
                assert f"LAUNCHED {run} AREA={expected_area} EXISTS=1" in combined
            assert f"AFTER_AREA={parent_area}" in combined
            assert not (mode_dir / "tclstore_ip").exists()
        elif mode == "failed":
            assert "WAITED jtag_axi_0_synth_1" in combined
            assert "WAITED axi_bram_ctrl_0_synth_1" in combined
            assert not (mode_dir / "tclstore_ip").exists()
        elif mode == "launch_error":
            assert "WAITED jtag_axi_0_synth_1" in combined
            assert not (mode_dir / "tclstore_ip").exists()


@pytest.mark.parametrize("initial_env_set", (False, True))
@pytest.mark.parametrize("launch_fails", (False, True))
def test_isolated_ip_run_tclstore_env_assignment_and_restoration(
    tmp_path: Path, initial_env_set: bool, launch_fails: bool
) -> None:
    """Assign each IP run its own XILINX_TCLSTORE_USERAREA and restore it afterwards."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    launch_proc = _extract_ip_launch_proc(tcl)

    parent_area = tmp_path / "parent_tclstore"
    (parent_area / "catalog" / "2025.2").mkdir(parents=True)
    (parent_area / "catalog" / "2025.2" / "manifest.xml").write_text("v1\n")
    (parent_area / "manifest.tcl").write_text("root\n")

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    harness = work_dir / "env_check.tcl"
    fail_flag = 1 if launch_fails else 0
    harness.write_text(
        f"""set launch_fails {fail_flag}
proc launch_runs {{run args}} {{
    global launch_fails
    set area $::env(XILINX_TCLSTORE_USERAREA)
    set has_nested [file isfile [file join $area catalog 2025.2 manifest.xml]]
    set count [llength [glob -nocomplain -directory $area *]]
    puts "LAUNCH $run AREA=$area NESTED=$has_nested COUNT=$count"
    if {{$launch_fails && $run eq "axi_bram_ctrl_0_synth_1"}} {{
        error "launch boom"
    }}
}}
"""
        + launch_proc
        + """
set rc [catch {frost_launch_ip_runs_isolated {jtag_axi_0_synth_1 axi_bram_ctrl_0_synth_1} 4} msg]
puts "RC=$rc MSG=$msg"
if {[info exists ::env(XILINX_TCLSTORE_USERAREA)]} {
    puts "AFTER_EXISTS=1"
    puts "AFTER_VALUE=$::env(XILINX_TCLSTORE_USERAREA)"
} else {
    puts "AFTER_EXISTS=0"
}
"""
    )

    env = dict(os.environ)
    if initial_env_set:
        env["XILINX_TCLSTORE_USERAREA"] = str(parent_area)
    else:
        env.pop("XILINX_TCLSTORE_USERAREA", None)

    result = subprocess.run(
        ["tclsh", str(harness)],
        capture_output=True,
        text=True,
        timeout=10,
        cwd=work_dir,
        env=env,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    out = result.stdout
    expected_nested = 1 if initial_env_set else 0
    expected_count = 2 if initial_env_set else 0
    for run in ("jtag_axi_0_synth_1", "axi_bram_ctrl_0_synth_1"):
        expected_area = str((work_dir / "tclstore_ip" / run).resolve())
        assert (
            f"LAUNCH {run} AREA={expected_area} NESTED={expected_nested} COUNT={expected_count}"
            in out
        )
    if launch_fails:
        assert "RC=1 MSG=launch boom" in out
    else:
        assert "RC=0 MSG=" in out
    if initial_env_set:
        assert "AFTER_EXISTS=1" in out
        assert f"AFTER_VALUE={parent_area}" in out
    else:
        assert "AFTER_EXISTS=0" in out


def test_isolated_ip_run_tclstore_clears_stale_area_on_reuse(tmp_path: Path) -> None:
    """Clear stale or corrupt tclstore_ip/<run> state before reusing a work directory."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    launch_proc = _extract_ip_launch_proc(tcl)

    parent_area = tmp_path / "parent_tclstore"
    manifest = parent_area / "catalog" / "2025.2" / "manifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("fresh_v1\n")

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    harness = work_dir / "reuse.tcl"
    harness.write_text(
        "proc launch_runs {run args} {}\n"
        + launch_proc
        + "\nfrost_launch_ip_runs_isolated {jtag_axi_0_synth_1 axi_bram_ctrl_0_synth_1} 4\n"
    )

    runs = ("jtag_axi_0_synth_1", "axi_bram_ctrl_0_synth_1")

    env_with_parent = dict(os.environ)
    env_with_parent["XILINX_TCLSTORE_USERAREA"] = str(parent_area)
    first = subprocess.run(
        ["tclsh", str(harness)],
        capture_output=True,
        text=True,
        timeout=10,
        cwd=work_dir,
        env=env_with_parent,
    )
    assert first.returncode == 0, (first.stdout, first.stderr)
    for run in runs:
        copied = work_dir / "tclstore_ip" / run / "catalog" / "2025.2" / "manifest.xml"
        assert copied.read_text() == "fresh_v1\n"

    # Simulate corrupt/stale leftovers from an interrupted synthesis run.
    r1_dir = work_dir / "tclstore_ip" / runs[0]
    (r1_dir / "catalog" / "2025.2" / "manifest.xml").write_text("CORRUPT_TRUNCATED\n")
    (r1_dir / "catalog" / "stale.lock").write_text("lock\n")
    (r1_dir / "leftover.txt").write_text("stale\n")
    r2_dir = work_dir / "tclstore_ip" / runs[1]
    shutil.rmtree(r2_dir)
    r2_dir.write_text("stale file\n")
    manifest.write_text("fresh_v2\n")

    # Reuse with parent area set: stale files vanish and updated subdirectories copy cleanly.
    second = subprocess.run(
        ["tclsh", str(harness)],
        capture_output=True,
        text=True,
        timeout=10,
        cwd=work_dir,
        env=env_with_parent,
    )
    assert second.returncode == 0, (second.stdout, second.stderr)
    for run in runs:
        copied = work_dir / "tclstore_ip" / run / "catalog" / "2025.2" / "manifest.xml"
        assert copied.read_text() == "fresh_v2\n"
    assert not (r1_dir / "catalog" / "stale.lock").exists()
    assert not (r1_dir / "leftover.txt").exists()

    # Reuse with parent area unset: stale content from the prior run is cleared.
    env_unset = dict(os.environ)
    env_unset.pop("XILINX_TCLSTORE_USERAREA", None)
    third = subprocess.run(
        ["tclsh", str(harness)],
        capture_output=True,
        text=True,
        timeout=10,
        cwd=work_dir,
        env=env_unset,
    )
    assert third.returncode == 0, (third.stdout, third.stderr)
    for run in runs:
        run_dir = work_dir / "tclstore_ip" / run
        assert run_dir.is_dir()
        assert list(run_dir.iterdir()) == []


def test_isolated_ip_run_tclstore_propagates_copy_error(tmp_path: Path) -> None:
    """Propagate a failing file copy from the parent Tcl Store area and keep env intact."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    launch_proc = _extract_ip_launch_proc(tcl)

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    harness = work_dir / "copy_err.tcl"
    harness.write_text(
        'proc launch_runs {run args} {puts "LAUNCHED $run"}\n'
        + launch_proc
        + """
set rc [catch {frost_launch_ip_runs_isolated {jtag_axi_0_synth_1 axi_bram_ctrl_0_synth_1} 4} msg]
puts "RC=$rc MSG=$msg"
puts "AFTER_VALUE=$::env(XILINX_TCLSTORE_USERAREA)"
"""
    )

    with tempfile.TemporaryDirectory(prefix="ts_") as short_parent:
        sock_path = os.path.join(short_parent, "bad.sock")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(sock_path)
        finally:
            sock.close()

        env = dict(os.environ)
        env["XILINX_TCLSTORE_USERAREA"] = short_parent
        result = subprocess.run(
            ["tclsh", str(harness)],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=work_dir,
            env=env,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert "RC=1 MSG=error copying" in result.stdout
        assert "LAUNCHED" not in result.stdout
        assert f"AFTER_VALUE={short_parent}" in result.stdout


@pytest.mark.parametrize(
    "board,subsystem", [("x3", "subsystem"), ("vcu118", "u_frost_subsystem")]
)
@pytest.mark.parametrize("primitive", ["FDRE", "LDCE", "LDPE"])
def test_top_level_synthesis_guards(
    tmp_path: Path, board: str, subsystem: str, primitive: str
) -> None:
    """Promote diagnostics after IP runs and check subsystem cells after synthesis."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    synth_start = tcl.index('if {$step eq "synth"}')
    ip_wait = tcl.index("wait_on_run $ip_synth_run", synth_start)
    start = tcl.index("    set_msg_config -id ")
    top_synth = tcl.index("synth_design {*}$synth_args", start)
    end = tcl.index('    if {$board_name eq "x3"}', top_synth)
    assert ip_wait < start < top_synth < end < tcl.index('} elseif {$step eq "opt"}')
    harness = tmp_path / "synth_guards.tcl"
    harness.write_text(
        f"""
set board_name {board}
set synth_args [list -top {board}_frost]
proc set_msg_config {{args}} {{puts $args}}
proc synth_design {{args}} {{puts "SYNTH $args"}}
proc get_cells {{quiet hierarchical flag filter}} {{
    puts "CELLS $quiet $hierarchical $flag"
    if {{[string first {{NAME =~ "{subsystem}/*"}} $filter] >= 0 &&
        [string first {{REF_NAME =~ "{primitive}*"}} $filter] >= 0}} {{
        return {subsystem}/bad_latch
    }}
    return {{}}
}}
{tcl[start:end]}
puts DONE
"""
    )
    result = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, timeout=10
    )
    messages = ("8-11241", "8-6901", "8-605", "8-324", "8-327", "8-6859", "8-3352")
    is_latch = primitive in {"LDCE", "LDPE"}
    assert result.stdout.splitlines() == [
        *(f"-id {{Synth {message}}} -new_severity ERROR" for message in messages),
        f"SYNTH -top {board}_frost",
        "CELLS -quiet -hierarchical -filter",
        *([] if is_latch else ["DONE"]),
    ]
    assert result.returncode == int(is_latch), result.stderr
    if is_latch:
        assert (
            f"Unexpected latch in FROST subsystem: {subsystem}/bad_latch"
            in result.stderr
        )


def test_step_arm_state_is_declared_before_first_use() -> None:
    """Declare debug-step signals once, before use, to avoid implicit nets."""
    cpu = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv").read_text()
    first_uses = {
        "step_armed_q": "csr_debug_mode || step_armed_q",
        "step_armed_rob_q": "widen_commit_ok && !step_armed_rob_q",
        "step_done_q": "step_done_set, step_done_q",
        "step_done_set": "step_done_set, step_done_q",
    }
    for signal, first_use in first_uses.items():
        declarations = list(re.finditer(rf"\blogic\s+{signal}\s*;", cpu))
        assert len(declarations) == 1
        assert declarations[0].end() < cpu.index(first_use)


def test_mispredict_dispatch_recovery_has_one_structural_gate() -> None:
    """Dispatch takes the preflush candidates and applies the flush itself.

    No timing exception covers that path.
    """
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "apply_x3_mispredict_dispatch_false_path" not in tcl
    assert "mispredict-dispatch exception" not in tcl

    tracker = (
        REPO_ROOT
        / "hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/frontend_validity_tracker.sv"
    ).read_text()
    assert "output logic o_id_valid_preflush" in tracker
    assert "output logic o_id_valid_2_preflush" in tracker
    assert "assign id_valid_base_preflush = pd_valid_q &&" in tracker
    assert "i_csr_in_flight" not in tracker
    assert "logic                            csr_in_flight;" not in tracker
    assert "assign id_valid = id_valid_preflush && !dispatch_flush;" in tracker
    assert "assign id_valid_2 = id_valid_2_preflush && !dispatch_flush;" in tracker

    pipeline_control = (
        REPO_ROOT
        / "hw/rtl/cpu_and_mem/cpu/cpu_ooo/pipeline_control/ooo_pipeline_control.sv"
    ).read_text()
    assert (
        "else if (serializing_alloc_fire_comb) id_stall_q <= 1'b1;" in pipeline_control
    )
    assert "p_csr_alloc_is_successful_dispatch" in pipeline_control
    assert "p_csr_in_flight_owns_id_stall" in pipeline_control
    assert "p_id_stall_matches_legacy_owner" in pipeline_control
    assert "p_id_valid_gate_matches_legacy" in pipeline_control

    cpu = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv").read_text()
    assert ".o_id_valid_preflush(direct_id_valid_preflush)" in cpu
    assert "assign id_valid_preflush = direct_id_valid_preflush;" in cpu
    assert ".o_id_valid_2_preflush(direct_id_valid_2_preflush)" in cpu
    assert "assign id_valid_2_preflush = direct_id_valid_2_preflush;" in cpu
    assert ".i_valid(id_valid_preflush)" in cpu
    assert ".i_valid_2(id_valid_2_preflush)" in cpu
    assert ".i_flush(dispatch_flush)" in cpu
    assert "p_commit_recovery_dispatch_gate_is_direct" in cpu
    assert "p_commit_recovery_release_cannot_dispatch" in cpu

    dispatch = (
        REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv"
    ).read_text()
    assert "assign dispatch_valid = i_valid && !i_flush;" in dispatch
    assert "assign dispatch_valid_2 = i_valid_2 && !i_flush" in dispatch
    assert "p_flush_blocks_dispatch_side_effects" in dispatch


def test_store_queue_drain_fire_selects_parallel_priority_scans_late() -> None:
    """The address/tier fire result reaches only the final cursor mux."""
    sq = (
        REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv"
    ).read_text()
    assert "drain_mask_base[i] = sq_valid[i] && !sq_sent[i];" in sq
    assert "drain_mask_post_fire[i] =" in sq
    assert "drain_complete_fire_next ? drain_post_fire_idx_d : drain_base_idx_d" in sq
    assert "p_parallel_drain_scans_match_legacy" in sq


def test_route_directives_override_the_x3_router_sweep() -> None:
    """Accept legal explicit router directives in place of the default sweep."""
    full = fpga_build.resolve_x3_route_sweep_directives(None)
    assert full == [
        "Explore",
        "AggressiveExplore",
        "NoTimingRelaxation",
        "AlternateCLBRouting",
    ]
    assert full is not fpga_build.ROUTER_SWEEP_DIRECTIVES
    excluded = [
        "RuntimeOptimized",
        "Default",
        "AdvancedSkewModeling",
        "MoreGlobalIterations",
        "HigherDelayCost",
    ]
    assert fpga_build.resolve_x3_route_sweep_directives(
        [*excluded, "Explore", "RuntimeOptimized"]
    ) == [*excluded, "Explore"]
    with pytest.raises(ValueError):
        fpga_build.resolve_x3_route_sweep_directives(["NoSuchDirective"])


def test_functional_build_policy_leaves_full_rate_builds_alone() -> None:
    """A divider of 1 returns the caller's settings and the README refresh."""
    policy = fpga_build.resolve_functional_build_policy(
        1, 322_265_625, ["ExtraNetDelay_high"], 6, False, ["Explore"], False
    )
    assert policy.cpu_clock_div == 1
    assert policy.clock_freq == 322_265_625
    assert policy.place_directives == ["ExtraNetDelay_high"]
    assert policy.place_uncertainty_count == 6
    assert policy.include_extra_seeds
    assert policy.quick_route_count is None
    assert policy.route_directives == ["Explore"]
    assert policy.update_readme


def test_functional_build_policy_collapses_the_sweeps_at_half_clock() -> None:
    """--cpu-clock-div 2 builds for 161 MHz with single RuntimeOptimized runs."""
    policy = fpga_build.resolve_functional_build_policy(
        2,
        322_265_625,
        fpga_build.X3_PLACER_SWEEP_DIRECTIVES,
        fpga_build.X3_PLACE_DEFAULT_SETUP_UNCERTAINTY_COUNT,
        False,
        fpga_build.ROUTER_SWEEP_DIRECTIVES,
        False,
    )
    assert policy.clock_freq == 161_132_812
    assert policy.place_directives == ["RuntimeOptimized"]
    assert policy.place_uncertainty_count == 1
    assert not policy.include_extra_seeds
    assert policy.quick_route_count == 0
    assert policy.route_directives == ["RuntimeOptimized"]
    assert not policy.update_readme


def test_functional_build_policy_honors_explicit_sweep_overrides() -> None:
    """Explicit placer and router requests survive the divided-clock policy."""
    policy = fpga_build.resolve_functional_build_policy(
        2, 322_265_625, ["ExtraTimingOpt"], 2, True, ["Explore", "Default"], True
    )
    assert policy.place_directives == ["ExtraTimingOpt"]
    assert policy.place_uncertainty_count == 2
    assert policy.route_directives == ["Explore", "Default"]
    assert not policy.include_extra_seeds
    with pytest.raises(ValueError):
        fpga_build.resolve_functional_build_policy(
            5, 322_265_625, ["ExtraTimingOpt"], 1, True, ["Explore"], True
        )


def test_place_sweep_without_extra_seeds_is_exactly_the_grid() -> None:
    """Functional builds get the requested grid: no off-grid seed, no bloat."""
    grid = fpga_build.make_x3_place_sweep_candidates(
        ["RuntimeOptimized"], [0.5], {}, include_extra_seeds=False
    )
    assert [(c.directive, c.setup_uncertainty_ns) for c in grid] == [
        ("RuntimeOptimized", 0.5)
    ]
    assert all(c.cell_bloat_factor is None for c in grid)
    with_seeds = fpga_build.make_x3_place_sweep_candidates(
        ["RuntimeOptimized"], [0.5], {}
    )
    assert len(with_seeds) > len(grid)


def test_cpu_clock_divider_reaches_synthesis_and_the_block_design() -> None:
    """The divider reaches synthesis, the block design, and the board top."""
    script_dir = Path(__file__).resolve().parent.parent / "fpga" / "build"
    step_tcl = (script_dir / "build_step.tcl").read_text()
    assert "getenv_default FROST_CPU_CLK_DIV 1" in step_tcl
    assert "-generic CPU_CLK_DIV=$cpu_clk_div" in step_tcl
    bd_tcl = (script_dir / "x3_ddr_bd.tcl").read_text()
    assert "::env(FROST_CPU_CLK_DIV)" in bd_tcl
    assert "-freq_hz $cpu_clk_hz cpu_clk" in bd_tcl
    assert "[expr {$cpu_clk_hz / 4}] jtag_clk" in bd_tcl
    top = (
        Path(__file__).resolve().parent.parent / "boards" / "x3" / "x3_frost.sv"
    ).read_text()
    assert "parameter int unsigned CPU_CLK_DIV = 1" in top
    assert "localparam real CpuClkOutDivide = 4.0 * CPU_CLK_DIV;" in top
    assert "localparam int unsigned CpuClkHz = 322_265_625 / CPU_CLK_DIV;" in top
    assert ".CLKOUT0_DIVIDE_F(CpuClkOutDivide)" in top
    assert ".CLK_FREQ_HZ(CpuClkHz)," in top


# Model the interface properties set by the board scripts. Propagation to
# the SmartConnect input happens only when the design is validated.
_DDR_BD_STUBS = r"""
foreach cmd {create_bd_design create_bd_cell create_bd_intf_port create_bd_port
             get_bd_ports get_bd_pins get_bd_intf_ports get_bd_intf_pins
             get_bd_addr_segs get_bd_addr_spaces assign_bd_address exclude_bd_addr_seg
             connect_bd_intf_net connect_bd_net save_bd_design} {
    proc $cmd {args} {return [lindex $args end]}
}
proc set_property {key value obj} {
    if {$key eq "-dict"} {
        foreach {prop val} $value {set ::config($obj,$prop) $val}
    } else {
        set ::config($obj,$key) $value
    }
}
proc validate_bd_design {} {
    foreach key [array names ::config S00_AXI,*] {
        set ::config(ddr_smc/$key) $::config($key)
    }
    set ::validated 1
}
proc get_property {prop obj} {return $::config($obj,$prop)}
"""


@pytest.mark.parametrize("board", ("x3", "vcu118"))
def test_ddr_s00_concurrency(tmp_path: Path, board: str) -> None:
    """Reject missing, ambiguous or changed CPU interface settings before save."""
    harness = tmp_path / "ddr_s00.tcl"
    harness.write_text(
        _DDR_BD_STUBS
        + r"""
lassign $argv board target key value
source fpga/build/${board}_ddr_bd.tcl
proc connect_bd_intf_net {a b} {puts "NET $a $b"}
proc connect_bd_net {args} {puts "WIRE $args"}
proc lookup {kind obj} {
    if {[info exists ::validated]} {
        puts "LOOKUP $kind $obj"
        if {$obj eq $::target && $::key eq "lookup"} {return $::value}
    }
    return $obj
}
proc get_bd_intf_ports {args} {return [lookup port [lindex $args end]]}
proc get_bd_intf_pins {args} {return [lookup pin [lindex $args end]]}
proc get_property {prop obj} {
    if {![info exists ::validated]} {error "premature property check"}
    if {$obj eq $::target && $prop eq $::key} {
        if {$::value eq "absent"} {error "unknown property"}
        return $::value
    }
    puts "READ $obj $prop $::config($obj,$prop)"
    return $::config($obj,$prop)
}
proc save_bd_design {} {puts "SAVE"}
create_${board}_ddr_bd
foreach key [array names config] {puts "SET $key $config($key)"}
"""
    )

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tclsh", str(harness), board, *args],
            cwd=REPO_ROOT,
            env={**os.environ, "FROST_CPU_CLK_DIV": "1", "FROST_VECTOR": "0"},
            capture_output=True,
            text=True,
            timeout=10,
        )

    result = run()
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    before_save = lines[: lines.index("SAVE")]
    assert "NET S00_AXI ddr_smc/S00_AXI" in lines
    assert "NET ddr_smc/M00_AXI ddr4_0/C0_DDR4_S_AXI" in lines
    assert "WIRE cpu_clk ddr_smc/aclk" in lines
    assert "WIRE ddr4_0/c0_ddr4_ui_clk ddr_smc/aclk1" in lines
    assert "NET jtag_axi_ddr/M_AXI ddr_smc/S01_AXI" in lines
    if board == "x3":
        assert "NET ECC_AXI ddr_smc/S02_AXI" in lines
    for key, value in (
        ("PROTOCOL", "AXI4"),
        ("DATA_WIDTH", 512),
        ("ID_WIDTH", 5),
        ("MAX_BURST_LENGTH", 1),
    ):
        assert f"SET S00_AXI,CONFIG.{key} {value}" in lines
    assert "SET ddr4_0,CONFIG.C0.DDR4_AxiIDWidth 5" in lines
    assert "SET ddr4_0,CONFIG.C0.DDR4_AxiDataWidth 512" in lines
    for line in lines:
        if re.match(r"SET \S+,CONFIG\.NUM_(READ|WRITE)_(OUTSTANDING|THREADS) ", line):
            assert line.startswith(("SET S00_AXI,", "SET ddr_smc/S00_AXI,"))

    for kind, obj in (("port", "S00_AXI"), ("pin", "ddr_smc/S00_AXI")):
        assert f"LOOKUP {kind} {obj}" in before_save
        for invalid in ("", "one two"):
            failure = run(obj, "lookup", invalid)
            assert failure.returncode != 0 and obj in failure.stderr
            assert "SAVE" not in failure.stdout
        for direction, expected in (("READ", 16), ("WRITE", 8)):
            for field in ("OUTSTANDING", "THREADS"):
                prop = f"CONFIG.NUM_{direction}_{field}"
                assert f"READ {obj} {prop} {expected}" in before_save
                for invalid in ("absent", "", "2", "auto"):
                    failure = run(obj, prop, invalid)
                    assert failure.returncode != 0 and "SAVE" not in failure.stdout
                    assert prop in failure.stderr and obj in failure.stderr


@pytest.mark.parametrize(("board", "bits"), (("x3", 30), ("vcu118", 31)))
def test_ddr_jtag_guard(tmp_path: Path, board: str, bits: int) -> None:
    """RVY routes only JTAG through the loader interlock, with an independent response path."""
    harness = tmp_path / "ddr_guard.tcl"
    harness.write_text(
        _DDR_BD_STUBS
        + r"""
proc add_files {args} {if {![file exists [lindex $args end]]} {error "missing RTL"}}
proc create_bd_cell {args} {puts "CELL $args"; return [lindex $args end]}
proc connect_bd_intf_net {a b} {puts "NET $a $b"}
proc connect_bd_net {args} {puts "WIRE $args"}
proc assign_bd_address {args} {puts "MAP $args"}
set board [lindex $argv 0]
source fpga/build/${board}_ddr_bd.tcl
create_${board}_ddr_bd
foreach key [array names config] {puts "SET $key $config($key)"}
"""
    )
    result = subprocess.run(
        ["tclsh", str(harness), board],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "FROST_CPU_CLK_DIV": "1",
            "FROST_VECTOR": "0",
            "FROST_RVY": "1",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "NET jtag_axi_ddr/M_AXI ddr_smc/S01_AXI" not in lines
    assert "CELL -type module -reference xilinx_ddr_guard ddr_guard" in lines
    assert f"SET ddr_guard,CONFIG.DDR_BITS {bits}" in lines
    assert "NET jtag_axi_ddr/M_AXI ddr_guard/S_AXI" in lines
    assert "NET ddr_guard/M_AXI ddr_smc/S01_AXI" in lines
    assert "NET S00_AXI ddr_smc/S00_AXI" in lines
    assert "WIRE ddr4_0/c0_ddr4_ui_clk_sync_rst rst_inv/Op1 ui_reset" in lines
    assert "WIRE rst_inv/Res ddr4_0/c0_ddr4_aresetn" in lines
    assert "SET ui_reset,CONFIG.POLARITY ACTIVE_HIGH" in lines
    if board == "x3":
        assert "NET ECC_AXI ddr_smc/S02_AXI" in lines
    for name in ("load_enable", "load_busy", "jtag_clk", "jtag_aresetn"):
        assert f"WIRE {name} ddr_guard/{name}" in lines
    assert any("jtag_axi_ddr/Data ddr_guard/S_AXI" in line for line in lines)
    assert sum("ddr_guard/M_AXI ddr4_0/" in line for line in lines) == 2


def test_x3_ddr_ui_reset_wiring(tmp_path: Path) -> None:
    """Trace the reset of the controller's AXI ports out to the board wrapper."""
    harness = tmp_path / "ddr_reset.tcl"
    harness.write_text(
        _DDR_BD_STUBS
        + """
source fpga/build/x3_ddr_bd.tcl
proc create_bd_port {args} {
    set name [lindex $args end]
    set ::ports($name) $args
    return $name
}
proc get_bd_ports {name} {return [lindex $::ports($name) end]}
proc connect_bd_net {args} {puts $args}
create_x3_ddr_bd
if {[lsearch -exact $ports(ui_reset) O] < 0} {error "ui_reset must be an output"}
if {$config(ui_reset,CONFIG.POLARITY) ne "ACTIVE_HIGH"} {error "ui_reset must be active high"}
"""
    )
    result = subprocess.run(
        ["tclsh", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    nets = [set(line.split()) for line in result.stdout.splitlines()]
    assert {"ddr4_0/c0_ddr4_ui_clk_sync_rst", "rst_inv/Op1", "ui_reset"} in nets
    assert {"rst_inv/Res", "ddr4_0/c0_ddr4_aresetn"} in nets
    assert {"ddr4_0/c0_init_calib_complete", "mem_ok"} in nets
    assert {"sys_reset", "ddr4_0/sys_rst"} in nets


def test_x3_ddr_capacity_reaches_synthesis_without_board_truncation(
    tmp_path: Path,
) -> None:
    """The 1 GiB X3 map must select RTL width 30 before AXI reaches DDR."""
    design = REPO_ROOT / "fpga/build/x3_ddr_bd.tcl"
    assert fpga_build.board_ddr_capacity_log2_bytes(design) == 30
    for capacity_bytes, expected_log2 in ((1 << 36, 36), (1 << 37, 37)):
        variant = tmp_path / f"ddr_{expected_log2}.tcl"
        variant.write_text(
            design.read_text().replace(
                "-range 0x40000000 \\",
                f"-range 0x{capacity_bytes:x} \\",
                1,
            )
        )
        assert fpga_build.board_ddr_capacity_log2_bytes(variant) == expected_log2
    invalid = tmp_path / "invalid_ddr.tcl"
    invalid.write_text(
        design.read_text().replace("-range 0x40000000 \\", "-range 0x60000000 \\", 1)
    )
    with pytest.raises(ValueError, match="power-of-two"):
        fpga_build.board_ddr_capacity_log2_bytes(invalid)

    step = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "FROST_DDR_CAPACITY_LOG2_BYTES=$ddr_capacity_log2" in step
    top = (REPO_ROOT / "boards/x3/x3_frost.sv").read_text()
    subsystem = (REPO_ROOT / "boards/xilinx_frost_subsystem.sv").read_text()
    assert "riscv_pkg::DdrAxiAddrBits != X3DdrAxiAddrBits" in top
    assert "ddr_axi_awaddr[29:0]" not in top
    assert "ddr_axi_araddr[29:0]" not in top
    for signal in ("awaddr", "araddr"):
        assert re.search(
            rf"output logic\s+\[riscv_pkg::DdrAxiAddrBits-1:0\]\s+o_ddr_axi_{signal}",
            subsystem,
        )


def test_x3_build_rejects_conflicting_inherited_ddr_capacity(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stale shell setting cannot widen the RTL beyond the X3 DDR map."""
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "36")
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--stop-after", "synth"])
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert "conflicts with the board DDR map" in capsys.readouterr().err


@pytest.mark.parametrize("divider", (1, 2, 3, 4))
def test_x3_place_gate_requires_the_mmcm_cpu_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, divider: int
) -> None:
    """At each divider, the gate rejects the 300 MHz reference period times the divider.

    Only the MMCM-derived CPU period passes. The build policy's clock and README
    refresh follow the divider.
    """
    monkeypatch.setenv("FROST_CPU_CLK_DIV", str(divider))
    _write_place_gate(tmp_path)
    gate = tmp_path / "post_place_gate.txt"
    text = gate.read_text()
    gate.write_text(
        text.replace("CPU_PERIOD_NS=3.103", f"CPU_PERIOD_NS={3.333 * divider:.3f}")
    )
    assert not fpga_build.x3_place_gate_passes(gate)
    target_period = 3.333 * 8 * 4 * divider / 34.375
    gate.write_text(
        text.replace("CPU_PERIOD_NS=3.103", f"CPU_PERIOD_NS={target_period:.3f}")
    )
    assert fpga_build.x3_place_gate_passes(gate)
    policy = fpga_build.resolve_functional_build_policy(
        divider, 322_265_625, ["ExtraNetDelay_high"], 6, False, ["Explore"], False
    )
    assert policy.clock_freq == 322_265_625 // divider
    assert policy.update_readme is (divider == 1)


def test_only_post_place_physopt_overconstrains_by_default() -> None:
    """Placement and the post-place sweep add 0.5 ns; post-route stages add none.

    Every promoted report and checkpoint is taken at 0.000 ns regardless.
    """
    script_dir = Path(__file__).resolve().parent.parent / "fpga" / "build"
    step_tcl = (script_dir / "build_step.tcl").read_text()
    assert (
        '    if {$step eq "post_place_physopt"} {\n'
        "        set physopt_uncertainty_default 0.5\n"
        "    } else {\n"
        "        set physopt_uncertainty_default 0.0\n"
        "    }\n"
        "    set physopt_uncertainty [getenv_default "
        "FROST_PHYSOPT_SETUP_UNCERTAINTY $physopt_uncertainty_default]\n"
    ) in step_tcl
    assert 'set_x3_setup_uncertainty $board_name 0.0 "$step report"' in step_tcl
    # Placement keeps its own separate 0.5 ns seed-grid origin.
    assert "set x3_place_seed_baseline_uncertainty 0.5" in step_tcl
    # Routing never keeps an overconstraint.
    assert (
        "set_clock_uncertainty -from clock_from_mmcm -to clock_from_mmcm 0.0 -setup"
        in step_tcl
    )


# Model slack as zero-uncertainty slack minus the active setup uncertainty.
# Checkpoints retain that uncertainty so the sweep must restore it correctly.
PHYSOPT_SWEEP_MODEL = r"""
set true_wns [expr {double($::env(MODEL_TRUE_WNS))}]
set uncertainty 0.0
set checkpoint_uncertainty [dict create]
set checkpoint_state [dict create]
set write_incremental 1
set incremental_active [expr {[info exists ::env(MODEL_INCREMENTAL)] && $::env(MODEL_INCREMENTAL)}]
set initial_incremental $incremental_active
set progress_remaining 0
if {[info exists ::env(MODEL_PROGRESS)]} {set progress_remaining $::env(MODEL_PROGRESS)}
set optimizations 0
set tns_adjustment 0.0
set preservation_active 0
set placement_changed 0
set macro_bels_changed 0
set endpoint_attempts 0

# Exercise the downstream handoff independently of the native lock API, which
# has its own restoration tests. A bad release must stop before optimization.
rename source model_source
proc source {path} {
    if {[file tail $path] eq "x3_endpoint_physopt.tcl" &&
        [info exists ::env(MODEL_ENDPOINT_RESULT)]} {
        namespace eval frost_x3_endpoint_physopt {
            proc run {kind uncertainty {work_directory ""}} {
                record "endpoint_pass $kind"
                if {$kind ne "EndpointAggressive" || $::endpoint_attempts > 0} {return 0}
                incr ::endpoint_attempts
                set ::true_wns 0.010
                if {$::env(MODEL_ENDPOINT_RESULT) eq "error"} {
                    error "Endpoint disappeared during optimization"
                }
                return 1
            }
            proc candidate_is_legal {timing route skew} {
                return [expr {!$::endpoint_attempts || $::env(MODEL_ENDPOINT_RESULT) eq "legal"}]
            }
        }
        return
    }
    if {[file tail $path] ne "x3_local_placement.tcl" ||
        ![info exists ::env(MODEL_PRESERVATION)]} {
        return [uplevel 1 [list model_source $path]]
    }
    namespace eval frost_x3_local_placement {
        proc recover_unfixed_ports {checkpoint_path} {return 0}
        proc saved_constraints {} {
            if {$::preservation_active} {return saved}
            return {}
        }
        proc release {} {
            set ::preservation_active 0
            record release_preservation
            if {[info exists ::env(MODEL_BAD_RELEASE)]} {
                switch -- $::env(MODEL_BAD_RELEASE) {
                    timing {set ::true_wns [expr {$::true_wns - 0.1}]}
                    placement {set ::placement_changed 1}
                    macro_bel {set ::macro_bels_changed 1}
                }
            }
            return 1
        }
    }
}

proc record {line} {
    set fh [open $::env(MODEL_TRACE) a]
    puts $fh $line
    close $fh
}

proc model_wns {} {
    global true_wns uncertainty
    return [expr {$true_wns - $uncertainty}]
}

proc write_timing_summary {path} {
    global tns_adjustment
    set wns [model_wns]
    if {$wns < 0.0} {
        set negative [expr {[model_wns] * 4.0 + $tns_adjustment}]
        set failing 12
    } else {
        set negative 0.0
        set failing 0
    }
    set fh [open $path w]
    puts $fh "| WNS(ns) | TNS(ns) | TNS Failing Endpoints | TNS Total Endpoints |"
    puts $fh "| ------- | ------- | --------------------- | ------------------- |"
    puts $fh [format "| %.3f | %.3f | %d | 264000 | 0.1 0.0 0 100 0.1 0.0 0 100 |" [model_wns] $negative $failing]
    close $fh
}

proc unknown {cmd args} {
    global uncertainty checkpoint_uncertainty
    global checkpoint_state write_incremental incremental_active initial_incremental
    global true_wns progress_remaining optimizations tns_adjustment
    switch -- $cmd {
        current_design {return design}
        current_fileset {return fileset}
        list_property {return {}}
        get_clocks {return clock_from_mmcm}
        get_ports {return {}}
        get_cells {return primitive}
        get_bels {
            if {$::macro_bels_changed} {return {SITE/OUTINV OTHER_SITE/OUTBUF}}
            return {SITE/OUTINV SITE/OUTBUF}
        }
        close_design {return {}}
        report_incremental_reuse {
            if {$incremental_active} {return {| Incremental Directive | RuntimeOptimized |}}
            return {}
        }
        get_param {
            if {[lindex $args 0] ne "checkpoint.writeIncrFile"} {error "Unexpected parameter $args"}
            return $write_incremental
        }
        set_param {
            if {[lindex $args 0] ne "checkpoint.writeIncrFile"} {error "Unexpected parameter $args"}
            set write_incremental [lindex $args 1]
            record "write_incremental $write_incremental"
            return {}
        }
        set_clock_uncertainty {
            set index [lsearch -exact $args -setup]
            set uncertainty [expr {double([lindex $args [expr {$index - 1}]])}]
            record "uncertainty [format %.3f $uncertainty]"
            return {}
        }
        open_checkpoint {
            set path [lindex $args end]
            set ::preservation_active [expr {[info exists ::env(MODEL_PRESERVATION)] &&
                [file tail $path] eq "input.dcp"}]
            set uncertainty 0.0
            if {[dict exists $checkpoint_uncertainty $path]} {
                set uncertainty [dict get $checkpoint_uncertainty $path]
            }
            set incremental_active $initial_incremental
            if {[dict exists $checkpoint_state $path]} {
                lassign [dict get $checkpoint_state $path] true_wns tns_adjustment incremental_active
            }
            if {[file tail $path] eq "timing_input.dcp" && [info exists ::env(MODEL_BAD_CONVERSION)]} {
                if {$::env(MODEL_BAD_CONVERSION) eq "history"} {set incremental_active 1}
                if {$::env(MODEL_BAD_CONVERSION) eq "timing"} {set true_wns [expr {$true_wns - 0.1}]}
            }
            record "open [file tail $path] at [format %.3f $uncertainty]"
            return {}
        }
        write_checkpoint {
            set path [lindex $args end]
            dict set checkpoint_uncertainty $path $uncertainty
            dict set checkpoint_state $path [list $true_wns $tns_adjustment [expr {$incremental_active && $write_incremental}]]
            close [open $path w]
            record "checkpoint [file tail $path] at [format %.3f $uncertainty]"
            return {}
        }
        report_timing_summary {
            set path [lindex $args end]
            write_timing_summary $path
            set taken "report [file tail $path] at [format %.3f $uncertainty]"
            record "$taken wns [format %.3f [model_wns]]"
            return {}
        }
        report_route_status {
            set f [open [lindex $args end] w]
            set errors [expr {$::env(MODEL_ROUTE_ERROR) &&
                [file tail [lindex $args end]] eq "phys_opt_initial_timing_route.rpt"}]
            puts $f "# of nets with routing errors... : $errors\n# of routable nets... : 1\n# of fully routed nets... : 1"
            close $f
        }
        report_bus_skew {
            set f [open [lindex $args end] w]
            puts $f "1 1 path\nId: 1\nSlack (MET) : 0.1ns"
            close $f
        }
        get_nets {return {}}
        report_utilization - report_high_fanout_nets - report_design_analysis {
            close [open [lindex $args end] w]
            return {}
        }
        get_timing_paths {
            if {[lsearch -exact $args -slack_lesser_than] >= 0} {
                return [lrepeat [lindex $args [expr {[lsearch -exact $args -max_paths] + 1}]] path]
            }
            return worst_path
        }
        get_property {
            if {[lindex $args 0] eq "PART"} {return xcux35-vsva1365-3-e}
            if {[lindex $args 0] eq "TOP"} {return x3_frost}
            if {[lindex $args end] eq "path"} {return 0}
            if {[lindex $args 0] eq "SLACK"} {
                if {[info exists ::env(MODEL_ROUND_SLACK)]} {
                    return [format %.3f [model_wns]]
                }
                return [model_wns]
            }
            if {[lindex $args 0] eq "LOC" && $::placement_changed} {return changed_location}
            if {[lindex $args 0] eq "PRIMITIVE_LEVEL"} {
                return [expr {[info exists ::env(MODEL_MACRO_ALIAS)] ? "MACRO" : "LEAF"}]
            }
            if {[lindex $args 0] eq "BEL" && [info exists ::env(MODEL_MACRO_ALIAS)]} {
                return [expr {$::preservation_active ? "OUTINV" : "OUTBUF"}]
            }
            if {[lindex $args 0] in {NAME LOC BEL REF_NAME}} {return [lindex $args 0]}
            error "Unexpected property request $args"
        }
        phys_opt_design {
            record "phys_opt_design $args"
            if {[info exists ::env(MODEL_CLOSE_ROUNDED_TIE)]} {
                set true_wns 0.00004
                return {}
            }
            if {$incremental_active && [model_wns] >= -0.546} {
                record "setup_skipped"
                return {}
            }
            if {$progress_remaining > 0} {
                incr progress_remaining -1
                incr optimizations
                if {$optimizations <= 2} {set true_wns [expr {$true_wns + 0.015}]}
                set tns_adjustment [expr {$tns_adjustment + 0.005}]
                record "setup_optimized $optimizations"
            }
            return {}
        }
        route_design {
            if {$incremental_active} {error "Router inherited the incremental timing target"}
            record "route_design $args"
            return {}
        }
        default {error "Unexpected command $cmd $args"}
    }
}

set argv [list x3 $::env(MODEL_STEP) Sweep input.dcp 0]
set argc [llength $argv]
source $::env(MODEL_SOURCE)
"""


def _run_physopt_sweep_model(
    tmp_path: Path,
    step: str,
    true_wns: float,
    setup_uncertainty: str | None = None,
    launch_token: str | None = None,
    *,
    incremental: bool = False,
    progress: int = 0,
    bad_conversion: str | None = None,
    preservation: bool = False,
    bad_release: str | None = None,
    macro_alias: bool = False,
    endpoint_result: str | None = None,
    round_slack: bool = False,
    close_rounded_tie: bool = False,
    initial_route_error: bool = False,
    sweep_options: dict[str, str] | None = None,
) -> tuple[str, list[str], Path]:
    """Sweep one phys-opt stage; return its stdout, trace and main work dir."""
    model = tmp_path / "physopt_model.tcl"
    model.write_text(PHYSOPT_SWEEP_MODEL)
    work_dir = tmp_path / f"work_{step}_Sweep"
    work_dir.mkdir()
    if launch_token is not None:
        (work_dir / "phys_opt_launch.json").write_text(
            json.dumps({"run_id": launch_token})
        )
    trace = tmp_path / "physopt_trace.txt"
    trace.touch()
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    env.update(
        MODEL_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
        MODEL_TRACE=str(trace),
        MODEL_TRUE_WNS=str(true_wns),
        MODEL_STEP=step,
        MODEL_INCREMENTAL=str(int(incremental)),
        MODEL_PROGRESS=str(progress),
        MODEL_ROUTE_ERROR=str(int(initial_route_error)),
        # One directive plus the appended retime pass keeps the model short.
        FROST_PHYSOPT_SWEEP_ORDER="Explore",
    )
    if sweep_options:
        env.update(sweep_options)
    if setup_uncertainty is not None:
        env["FROST_PHYSOPT_SETUP_UNCERTAINTY"] = setup_uncertainty
    if bad_conversion is not None:
        env["MODEL_BAD_CONVERSION"] = bad_conversion
    if preservation:
        env["MODEL_PRESERVATION"] = "1"
    if bad_release is not None:
        env["MODEL_BAD_RELEASE"] = bad_release
    if macro_alias:
        env["MODEL_MACRO_ALIAS"] = "1"
    if round_slack:
        env["MODEL_ROUND_SLACK"] = "1"
    if close_rounded_tie:
        env["MODEL_CLOSE_ROUNDED_TIE"] = "1"
    if endpoint_result is not None:
        env["MODEL_ENDPOINT_RESULT"] = endpoint_result
        env["FROST_PHYSOPT_SWEEP_ORDER"] = ""
    result = subprocess.run(
        ["tclsh", str(model)],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if bad_release is not None:
        assert result.returncode != 0
        assert "Removing temporary placement constraints changed" in result.stderr
    elif bad_conversion is not None:
        assert result.returncode != 0
        assert "Incremental timing target survived" in result.stderr or (
            "Removing incremental history changed" in result.stderr
        )
    else:
        assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout, trace.read_text().splitlines(), tmp_path / "work"


@pytest.mark.parametrize(
    "step", [step for step in fpga_build.STEPS if step.endswith("_route_physopt")]
)
@pytest.mark.parametrize(
    "options,sweeps",
    [
        ({}, 2),
        ({"FROST_PHYSOPT_REPEAT_SWEEPS": "0"}, 1),
        ({"FROST_PHYSOPT_MAX_SWEEPS": "1"}, 1),
    ],
)
def test_physopt_repeats_once_on_repaired_route(
    tmp_path: Path, step: str, options: dict[str, str], sweeps: int
) -> None:
    """Repairing a route with unchanged setup earns a repeat within the sweep limit."""
    stdout, trace, _ = _run_physopt_sweep_model(
        tmp_path, step, -0.2, initial_route_error=True, sweep_options=options
    )
    assert stdout.count("restored legality") == 1
    assert sum(line.startswith("phys_opt_design") for line in trace) == 2 * sweeps
    assert sum(line.startswith("checkpoint phys_opt.dcp") for line in trace) == sweeps


@pytest.mark.parametrize("step", ("post_route_physopt", "post_second_route_physopt"))
@pytest.mark.parametrize("true_wns", (-0.00004, 0.0, 0.00004))
def test_physopt_closure_requires_zero_failing_setup_endpoints(
    tmp_path: Path, true_wns: float, step: str
) -> None:
    """Rounded zero WNS/TNS must not hide a remaining setup violation."""
    stdout, trace, work = _run_physopt_sweep_model(
        tmp_path, step, true_wns, round_slack=True
    )
    assert ("Timing met; stopping" in stdout) == (true_wns >= 0.0)
    passes = [line for line in trace if line.startswith("phys_opt_design")]
    assert len(passes) == (1 if true_wns >= 0.0 else 2)
    if step == "post_route_physopt":
        assert not (work / "final.dcp").exists()


def test_physopt_retains_closure_when_displayed_slack_ties(tmp_path: Path) -> None:
    """A sub-picosecond closure must survive restoring the best checkpoint."""
    stdout, trace, work = _run_physopt_sweep_model(
        tmp_path,
        "post_route_physopt",
        -0.00004,
        round_slack=True,
        close_rounded_tie=True,
    )
    assert "setup closure" in stdout
    assert "Timing met; stopping" in stdout
    assert sum(x.startswith("phys_opt_design") for x in trace) == 1
    report = tmp_path / f"work_{fpga_build.STEPS[5]}_Sweep/phys_opt_timing.rpt"
    assert "| 0.000 | 0.000 | 0 |" in report.read_text()
    assert not (work / "final.dcp").exists()


@pytest.mark.parametrize("endpoint_result", ("legal", "illegal", "error"))
def test_endpoint_fallback_waits_for_plateau_and_checks_legality(
    tmp_path: Path, endpoint_result: str
) -> None:
    """A promising setup result cannot bypass hold/routing acceptance."""
    stdout, trace, _ = _run_physopt_sweep_model(
        tmp_path,
        "post_second_route_physopt",
        -0.046,
        progress=2,
        endpoint_result=endpoint_result,
    )
    first_endpoint = trace.index("endpoint_pass EndpointAggressive")
    # The improving ordinary sweep finishes, then a full sweep stalls before
    # endpoint optimization is tried. No fallback runs during that first sweep.
    assert (
        sum(line.startswith("phys_opt_design") for line in trace[:first_endpoint]) == 20
    )
    if endpoint_result == "legal":
        assert "Timing met; stopping" in stdout
        assert "report phys_opt_timing.rpt at 0.000 wns 0.010" in trace
    else:
        assert "Timing met; stopping" not in stdout
        assert "report phys_opt_timing.rpt at 0.000 wns -0.016" in trace
        assert "endpoint_pass EndpointClockEnable" in trace
        assert "endpoint_pass EndpointClockIndividual" in trace
        assert "endpoint_pass EndpointPinRefine" in trace
        assert "endpoint_pass EndpointRouteRefine" in trace
        if endpoint_result == "error":
            assert "Rejecting failed EndpointAggressive" in stdout
        else:
            assert "Reverting non-improving" in stdout


@pytest.mark.parametrize("step", ("post_place_physopt", "route"))
@pytest.mark.parametrize("macro_alias", (False, True))
def test_downstream_releases_temporary_placement_before_optimization(
    tmp_path: Path, step: str, macro_alias: bool
) -> None:
    """Release preservation before physopt or route, allowing macro aliases."""
    stdout, trace, _ = _run_physopt_sweep_model(
        tmp_path, step, -0.193, preservation=True, macro_alias=macro_alias
    )
    assert "placement_preservation=off" in stdout
    optimization = next(
        i
        for i, line in enumerate(trace)
        if line.startswith(("phys_opt_design ", "route_design "))
    )
    assert trace.index("release_preservation") < optimization


@pytest.mark.parametrize("bad_release", ("timing", "placement", "macro_bel"))
def test_downstream_rejects_placement_release_changes(
    tmp_path: Path, bad_release: str
) -> None:
    """Reject a handoff that changes placement or timing before optimizing."""
    _, trace, _ = _run_physopt_sweep_model(
        tmp_path,
        "post_place_physopt",
        -0.193,
        preservation=True,
        bad_release=bad_release,
        macro_alias=bad_release == "macro_bel",
    )
    assert "release_preservation" in trace
    assert not any(line.startswith("phys_opt_design ") for line in trace)


@pytest.mark.parametrize(
    ("step", "probe_uncertainty", "probe_wns", "promoted"),
    (
        ("post_place_physopt", "0.500", "-0.488", "post_place_physopt"),
        ("post_route_physopt", "0.000", "0.012", "final"),
        ("post_second_route_physopt", "0.000", "0.012", "final"),
    ),
)
def test_physopt_sweep_uncertainty_is_stage_scoped(
    tmp_path: Path,
    step: str,
    probe_uncertainty: str,
    probe_wns: str,
    promoted: str,
) -> None:
    """Post-place probes 0.5 ns pessimistic; post-route decides at 0.000 ns.

    A design 0.012 ns inside closure at 0.000 ns reads -0.488 ns under the
    post-place overconstraint, so only the post-route stages see the real
    slack that ends their sweep early and promotes final.dcp.
    """
    stdout, trace, main_work = _run_physopt_sweep_model(tmp_path, step, 0.012)

    probes = [
        line
        for line in trace
        if line.startswith(("report phys_opt_initial", "report phys_opt_probe"))
    ]
    assert probes
    assert all(f"at {probe_uncertainty} wns {probe_wns}" in line for line in probes)
    assert ("0.500" in "\n".join(trace)) is (probe_uncertainty == "0.500")

    # The promoted report and the checkpoint handed on are always at 0.000.
    assert "report phys_opt_timing.rpt at 0.000 wns 0.012" in trace
    assert "checkpoint phys_opt.dcp at 0.000" in trace

    # The measured result controls early exit. The driver promotes completed stages.
    timing_met = probe_uncertainty == "0.000"
    assert (f"Timing met; stopping {step} sweep early" in stdout) is timing_met
    worker = tmp_path / f"work_{step}_Sweep"
    assert (worker / "phys_opt.dcp").exists()
    assert (worker / "phys_opt_timing.rpt").exists()
    assert not (main_work / f"{promoted}.dcp").exists()
    stale = {"post_place_physopt", "post_route_physopt", "final"} - {promoted}
    assert not any((main_work / f"{name}.dcp").exists() for name in stale)


def test_physopt_uncertainty_override_still_reaches_a_post_route_stage(
    tmp_path: Path,
) -> None:
    """FROST_PHYSOPT_SETUP_UNCERTAINTY overrides a stage default of 0.000 ns.

    Overconstrained, post-route phys-opt neither stops early nor promotes
    final.dcp for a design its own promoted report shows closing at 0.000.
    """
    stdout, trace, main_work = _run_physopt_sweep_model(
        tmp_path, "post_route_physopt", 0.012, setup_uncertainty="0.5"
    )

    assert "report phys_opt_initial_timing.rpt at 0.500 wns -0.488" in trace
    assert "report phys_opt_timing.rpt at 0.000 wns 0.012" in trace
    assert "Timing met" not in stdout
    assert (tmp_path / f"work_{fpga_build.STEPS[5]}_Sweep/phys_opt.dcp").exists()
    assert not (main_work / "final.dcp").exists()


@pytest.mark.parametrize(
    "step", ("post_place_physopt", "post_route_physopt", "post_second_route_physopt")
)
def test_physopt_continues_past_inherited_target_and_repeats_for_tns(
    tmp_path: Path, step: str
) -> None:
    """A stale negative target must not masquerade as sweep convergence."""
    stdout, trace, _ = _run_physopt_sweep_model(
        tmp_path, step, -0.046, incremental=True, progress=4
    )
    assert "setup_skipped" not in trace
    assert sum(line.startswith("setup_optimized") for line in trace) == 4
    assert sum(line.startswith("phys_opt_design") for line in trace) == 6
    assert "TNS tie-break" in stdout
    assert f"No WNS/TNS improvement during {step} sweep iteration 3" in stdout
    assert "FROST_TIMING_FLOW incremental=off" in stdout
    assert [line for line in trace if line.startswith("write_incremental")] == [
        "write_incremental 0",
        "write_incremental 1",
    ]


@pytest.mark.parametrize("step", ("quick_route", "route", "second_route"))
@pytest.mark.parametrize("incremental", (False, True))
def test_routing_resumes_with_the_normal_timing_target(
    tmp_path: Path, step: str, incremental: bool
) -> None:
    """Routing drops an inherited target and accepts ordinary checkpoints."""
    stdout, trace, _ = _run_physopt_sweep_model(
        tmp_path, step, -0.046, incremental=incremental
    )
    assert sum(line.startswith("route_design") for line in trace) == 1
    assert ("FROST_TIMING_FLOW incremental=off" in stdout) is incremental
    assert (tmp_path / f"work_{step}_Sweep/timing_input.dcp").exists() is incremental


@pytest.mark.parametrize("bad_conversion", ("history", "timing"))
def test_failed_incremental_conversion_stops_before_optimization(
    tmp_path: Path, bad_conversion: str
) -> None:
    """Reject conversion if it retains the target or changes input timing."""
    _, trace, _ = _run_physopt_sweep_model(
        tmp_path,
        "post_place_physopt",
        -0.046,
        incremental=True,
        bad_conversion=bad_conversion,
    )
    assert not any(line.startswith("phys_opt_design") for line in trace)


def test_perf_counters_generic_reaches_synthesis_and_the_cpu() -> None:
    """--perf-counters reaches synthesis and every level down to cpu_ooo."""
    root = Path(__file__).resolve().parent.parent
    step_tcl = (root / "fpga" / "build" / "build_step.tcl").read_text()
    assert "getenv_default FROST_PERF_COUNTERS 0" in step_tcl
    assert "-generic PERF_COUNTERS=1" in step_tcl
    for rel in (
        "boards/x3/x3_frost.sv",
        "boards/xilinx_frost_subsystem.sv",
        "hw/rtl/frost.sv",
        "hw/rtl/platform_top.sv",
        "hw/rtl/cpu_top/cpu_top.sv",
        "hw/rtl/cpu_top/frost_hart.sv",
    ):
        text = (root / rel).read_text()
        assert "parameter int unsigned PERF_COUNTERS = 0" in text, rel
        assert ".PERF_COUNTERS(PERF_COUNTERS)" in text, rel
    cpu = (
        root / "hw" / "rtl" / "cpu_and_mem" / "cpu" / "cpu_ooo" / "cpu_ooo.sv"
    ).read_text()
    assert "parameter int unsigned PERF_COUNTERS = 0" in cpu
    # The CSR file and the tomasulo_wrapper both take the option.
    assert cpu.count(".PERF_COUNTERS(PERF_COUNTERS)") == 2
    assert "if (PERF_COUNTERS != 0) begin : gen_perf_counters" in cpu


@pytest.mark.parametrize(
    "divider,override,expected",
    (
        (1, None, False),
        (2, None, False),
        (1, True, True),
        (2, True, True),
        (2, False, False),
    ),
)
def test_perf_counters_are_left_out_unless_requested(
    divider: int, override: bool | None, expected: bool
) -> None:
    """Counters are in only with --perf-counters, whatever the clock divider."""
    policy = fpga_build.resolve_functional_build_policy(
        divider,
        322_265_625,
        ["RuntimeOptimized"],
        1,
        False,
        ["RuntimeOptimized"],
        False,
        perf_counters=override,
    )
    assert policy.perf_counters is expected


def test_perf_counters_cli_default_overrides_stale_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full-rate build exports FROST_PERF_COUNTERS=0 despite an inherited 1."""
    monkeypatch.setenv("FROST_PERF_COUNTERS", "1")
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--stop-after", "place"])
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, clock: int, app_name: str = "hello_world"
    ) -> bool:
        assert app_name == "hello_world"
        observed.append((clock, fpga_build.os.environ["FROST_PERF_COUNTERS"]))
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert observed == [(322_265_625, "0")]


@pytest.mark.parametrize(
    "options,inherited,expected",
    [
        ([], "0", "1"),
        (["--misaligned-hw"], "0", "1"),
        (["--no-misaligned-hw"], "1", "0"),
    ],
)
def test_vcu118_misaligned_hw_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    inherited: str,
    expected: str,
) -> None:
    """The VCU118 CLI selects the synthesis setting even in a stale environment."""
    monkeypatch.setenv("FROST_MISALIGNED_HW", inherited)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            *options,
        ],
    )
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *args, **kwargs: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )

    def check_synthesis(*args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        assert args[1:3] == ("vcu118", "synth")
        assert os.environ["FROST_MISALIGNED_HW"] == expected
        return True, 0.0, "post_synth"

    monkeypatch.setattr(fpga_build, "run_step", check_synthesis)
    fpga_build.main()


def test_x3_rejects_disabling_misaligned_hw(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The X3 always includes the misaligned-access engine."""
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--no-misaligned-hw"])
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert "--no-misaligned-hw is only supported for vcu118" in capsys.readouterr().err


def test_vcu118_vector_wiring() -> None:
    """Opt-in VCU118 vector parameters, clock MMCM, and SLR1 pblock are wired consistently."""
    source = (REPO_ROOT / "boards/vcu118/vcu118_frost.sv").read_text()
    top = re.sub(r"//[^\n]*|/\*.*?\*/", "", source, flags=re.DOTALL)
    parameters = re.search(
        r"\bmodule\s+vcu118_frost\s*#\s*\((.*?)\)\s*\(", top, re.DOTALL
    )
    assert parameters is not None
    assert re.search(
        r"\bparameter\s+int\s+unsigned\s+CPU_CLK_HZ\s*=\s*200_000_000\b", parameters[1]
    )
    assert re.search(r"\bparameter\s+bit\s+VECTOR\s*=\s*1'b0\b", parameters[1])
    assert re.search(
        r"\bparameter\s+bit\s+VECTOR_ADVERTISE\s*=\s*1'b0\b", parameters[1]
    )
    subsystem = re.search(
        r"\bxilinx_frost_subsystem\s*#\s*\((.*?)\)\s*u_frost_subsystem\s*\(",
        top,
        re.DOTALL,
    )
    assert subsystem is not None
    assert re.search(r"\.CLK_FREQ_HZ\s*\(\s*CPU_CLK_HZ\s*\)", subsystem[1])
    assert re.search(r"\.VECTOR\s*\(\s*VECTOR\s*\)", subsystem[1])
    assert re.search(r"\.VLEN\s*\(\s*VLEN\s*\)", subsystem[1])
    assert re.search(r"\.VECTOR_FP_LANES\s*\(VECTOR_FP_LANES\)", subsystem[1])
    assert re.search(r"\bparameter\s+int\s+unsigned\s+VLEN\s*=\s*256\b", top)
    assert re.search(r"\.VECTOR_ADVERTISE\s*\(\s*VECTOR_ADVERTISE\s*\)", subsystem[1])

    clock_rtl = (REPO_ROOT / "boards/vcu118/vcu118_clock.sv").read_text()
    assert "162_500_000" in clock_rtl
    assert re.search(
        r"DivclkDiv\s*=.*?\(CPU_CLK_HZ\s*==\s*162_500_000\)\s*\?\s*3\b",
        clock_rtl,
        re.DOTALL,
    )
    assert re.search(
        r"ClkfboutMult\s*=.*?\(CPU_CLK_HZ\s*==\s*162_500_000\)\s*\?\s*13\.000\b",
        clock_rtl,
        re.DOTALL,
    )
    assert re.search(
        r"Clkout0Div\s*=.*?\(CPU_CLK_HZ\s*==\s*162_500_000\)\s*\?\s*8\.000\b",
        clock_rtl,
        re.DOTALL,
    )
    assert re.search(
        r"Clkout1Div\s*=.*?\(CPU_CLK_HZ\s*==\s*162_500_000\)\s*\?\s*32\b",
        clock_rtl,
        re.DOTALL,
    )
    # Verify XCVU9P MMCME4_ADV limits (PFD 10-450 MHz, VCO 800-1600 MHz).
    pfd_mhz = 300.0 / 3
    vco_mhz = pfd_mhz * 13.0
    assert 10.0 <= pfd_mhz <= 450.0
    assert 800.0 <= vco_mhz <= 1600.0
    assert fpga_build.VCU118_VECTOR_CLOCK_FREQ == 100_000_000
    assert int(round(vco_mhz / 8.0 * 1_000_000)) == 162_500_000
    assert int(round(vco_mhz / 32 * 1_000_000)) == 40_625_000

    vector_xdc = (REPO_ROOT / "boards/vcu118/constr/vcu118_vector.xdc").read_text()
    assert (
        'expr {[get_pblocks -quiet pblock_vec_slr1] eq "" '
        '? [create_pblock pblock_vec_slr1] : ""}' in vector_xdc
    )
    assert "resize_pblock pblock_vec_slr1 -add {SLR1}" in vector_xdc
    assert (
        'NAME =~ "u_frost_subsystem/*gen_vector_unit.u_vec_unit" && !IS_PRIMITIVE'
        in vector_xdc
    )
    assert "remove_cells_from_pblock [get_pblocks pblock_slr2]" in vector_xdc
    assert "add_cells_to_pblock [get_pblocks pblock_vec_slr1]" in vector_xdc


@pytest.mark.parametrize(
    "options,expected_vlen",
    [
        (["--vector"], "256"),
        (["--vector", "--vlen", "128"], "128"),
        (["--vector", "--vlen=512"], "512"),
        (["--vector", "--vector-fp-lanes", "4"], "256"),
        (["--vector", "--vlen=512", "--vector-fp-lanes", "4"], "512"),
    ],
)
def test_vcu118_vector_length_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected_vlen: str,
) -> None:
    """build.py --vlen sets the opt-in vector build's VLEN, banner, and metadata."""
    monkeypatch.setenv("FROST_VLEN", "64")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            "--perf-counters",
            *options,
        ],
    )
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *args, **kwargs: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )

    lanes = 4 if "--vector-fp-lanes" in options else 2
    expected_synth_vlen = [expected_vlen]

    def check_synthesis(command: list[str], work: Path) -> int:
        assert os.environ["FROST_VECTOR"] == "1"
        assert os.environ["FROST_VLEN"] == expected_synth_vlen[0]
        (work / "post_synth.dcp").write_text(expected_synth_vlen[0])
        _write_stage_utilization(work, "post_synth", 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", check_synthesis)
    fpga_build.main()
    stdout = capsys.readouterr().out
    assert f"Vector unit included (VLEN {expected_vlen}," in stdout
    netlist_cfg = json.loads((tmp_path / "work/vcu118_netlist_config.json").read_text())
    assert netlist_cfg["vector"] is True
    assert netlist_cfg["vlen"] == int(expected_vlen)
    assert netlist_cfg["vector_fp_lanes"] == lanes
    assert netlist_cfg["perf_counters"] == 1
    assert netlist_cfg["ddr_capacity_log2_bytes"] == 31
    monkeypatch.setenv("FROST_PERF_COUNTERS", "0")

    def resumed_opt(cmd: list[str], work: Path) -> int:
        assert os.environ["FROST_PERF_COUNTERS"] == "1"
        assert os.environ["FROST_VECTOR"] == "1"
        assert os.environ["FROST_VLEN"] == expected_vlen
        assert os.environ["FROST_VECTOR_FP_LANES"] == str(lanes)
        assert os.environ["FROST_JOBS"] == "1"
        prefix = fpga_build.STEP_REPORT_PREFIX["opt"]
        (work / f"{prefix}.dcp").write_text("optimized")
        _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", resumed_opt)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "opt",
            "--stop-after",
            "opt",
            "--jobs",
            "1",
        ],
    )
    fpga_build.main()
    assert "100,000,000 Hz" in capsys.readouterr().out
    assert not (tmp_path / "work" / fpga_build.X3_NETLIST_CONFIG_NAME).exists()

    # Generating a bitstream records vcu118_frost.bit.json from the synthesized VLEN,
    # even if resumed via --start-at bitstream without --vector/--vlen.
    _qualify_chain(tmp_path / "work", "vcu118", "route", final=True)

    def fake_bitstream(cmd: list[str], work: Path) -> int:
        _image_reports(work)
        (work / "vcu118_frost.bit").write_bytes(b"bit-" + expected_vlen.encode())
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", fake_bitstream)
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "vcu118", "--build-dir", str(tmp_path), "--start-at", "bitstream"],
    )
    resume_args = sys.argv
    with monkeypatch.context() as cli:
        cli.setattr(sys, "argv", [*resume_args, "--no-perf-counters"])
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 2
        assert "--perf-counters setting conflicts" in capsys.readouterr().err
    monkeypatch.setenv("FROST_PERF_COUNTERS", "0")
    fpga_build.main()
    assert os.environ["FROST_PERF_COUNTERS"] == "1"
    bit_meta = json.loads((tmp_path / "work/vcu118_frost.bit.json").read_text())
    assert bit_meta["vector"] is True
    assert bit_meta["vlen"] == int(expected_vlen)
    assert bit_meta["vector_fp_lanes"] == lanes
    completion = json.loads((tmp_path / "work/vcu118_frost.complete.json").read_text())
    assert completion["vector_fp_lanes"] == lanes
    with monkeypatch.context() as cli:
        cli.setattr(sys, "argv", [*resume_args, "--vector-fp-lanes", str(6 - lanes)])
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 2
        assert "--vector-fp-lanes conflicts" in capsys.readouterr().err

    metadata = tmp_path / "work" / fpga_build.VCU118_NETLIST_CONFIG_NAME
    original = metadata.read_bytes()
    metadata.unlink()
    with pytest.raises(SystemExit) as missing:
        fpga_build.main()
    assert missing.value.code == 2
    metadata.write_bytes(original)
    (tmp_path / "work/final.dcp").write_text("unrelated")
    with pytest.raises(SystemExit) as stale:
        fpga_build.main()
    assert stale.value.code == 1

    # Resuming with a conflicting --vlen is rejected before running Vivado.
    wrong_vlen = "512" if expected_vlen != "512" else "128"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "bitstream",
            "--vector",
            "--vlen",
            wrong_vlen,
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert "conflicts with synthesized VCU118 VLEN" in capsys.readouterr().err

    # Rebuilding archives the old image separately and preserves programmed state.
    monkeypatch.setattr(fpga_build, "run_vivado_step", check_synthesis)
    programmed = tmp_path / "work/programmed_bitstream.json"
    programmed.write_text(json.dumps(bit_meta))
    other_vlen = "512" if expected_vlen != "512" else "128"
    expected_synth_vlen[0] = other_vlen
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            "--vector",
            "--vlen",
            other_vlen,
        ],
    )
    fpga_build.main()
    assert not (tmp_path / "work/vcu118_frost.bit").exists()
    saved = next((tmp_path / "work").glob("previous-*/vcu118_frost.bit.json"))
    assert json.loads(saved.read_text()) == bit_meta
    assert json.loads(programmed.read_text()) == bit_meta

    # The previous final checkpoint cannot be reused under the new VLEN.
    monkeypatch.setattr(sys, "argv", resume_args)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert not (tmp_path / "work/final.dcp").exists()
    assert not (tmp_path / "work/final.stage.json").exists()
    assert "final.stage.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv,message",
    [
        (["build.py", "vcu118", "--vector-fp-lanes", "2"], "requires the vector unit"),
        (
            ["build.py", "x3", "--no-vector", "--vector-fp-lanes", "4"],
            "requires the vector unit",
        ),
        (
            [
                "build.py",
                "vcu118",
                "--vector",
                "--vlen",
                "128",
                "--vector-fp-lanes",
                "4",
            ],
            "VLEN 128 requires",
        ),
        (["build.py", "x3", "--vector-fp-lanes", "3"], "invalid choice"),
        (["build.py", "vcu118", "--vlen", "128"], "--vlen needs --vector"),
        (
            ["build.py", "x3", "--vlen", "128"],
            "X3 vector builds use a fixed length of 256 bits",
        ),
    ],
)
def test_vector_length_option_rejections(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    message: str,
) -> None:
    """Reject unsupported vector lengths and lane counts before synthesis."""
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv,message",
    [
        (["x3", "--memory-link-stages", "1"], "only supported for vcu118"),
        (["x3", "--memory-link-stages", "2"], "only supported for vcu118"),
        (["x3", "--split-cluster-slr1"], "only supported for vcu118"),
        (
            ["x3", "--memory-link-stages", "2", "--split-cluster-slr1"],
            "only supported for vcu118",
        ),
        (["vcu118", "--split-cluster-slr1"], "needs --memory-link-stages 2 or more"),
        (
            ["vcu118", "--memory-link-stages", "1", "--split-cluster-slr1"],
            "needs --memory-link-stages 2 or more",
        ),
        (["vcu118", "--memory-link-stages", "4"], "invalid choice"),
    ],
)
def test_memory_link_option_rejections(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    message: str,
) -> None:
    """X3 keeps direct links, and the split needs a register on each side."""
    monkeypatch.setattr(sys, "argv", ["build.py", *argv])
    monkeypatch.setattr(
        fpga_build, "run_step", lambda *a, **kw: pytest.fail("step ran")
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "options,selected,recorded",
    [
        ([], ("0", "0"), {}),
        (["--memory-link-stages", "1"], ("1", "0"), {"memory_link_stages": 1}),
        (
            ["--memory-link-stages", "2", "--split-cluster-slr1"],
            ("2", "1"),
            {"memory_link_stages": 2, "split_cluster_slr1": True},
        ),
    ],
)
def test_vcu118_memory_link_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    selected: tuple[str, str],
    recorded: dict[str, Any],
) -> None:
    """The link options reach synthesis and the netlist record, and resumes inherit them."""
    monkeypatch.setenv("FROST_MEMORY_LINK_STAGES", "3")
    monkeypatch.setenv("FROST_SPLIT_CLUSTER_SLR1", "1")
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *args, **kwargs: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    steps: list[str] = []

    def run_vivado(command: list[str], work: Path) -> int:
        assert (
            os.environ["FROST_MEMORY_LINK_STAGES"],
            os.environ["FROST_SPLIT_CLUSTER_SLR1"],
        ) == selected
        prefix = fpga_build.STEP_REPORT_PREFIX[["synth", "opt"][len(steps)]]
        steps.append(prefix)
        (work / f"{prefix}.dcp").write_text(prefix)
        _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run_vivado)
    base = ["build.py", "vcu118", "--build-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*base, "--stop-after", "synth", *options])
    fpga_build.main()
    record = json.loads((tmp_path / "work/vcu118_netlist_config.json").read_text())
    assert {
        name: value
        for name, value in record.items()
        if name in ("memory_link_stages", "split_cluster_slr1")
    } == recorded
    monkeypatch.setattr(
        sys, "argv", [*base, "--start-at", "opt", "--stop-after", "opt"]
    )
    fpga_build.main()
    assert len(steps) == 2
    banners = capsys.readouterr().out
    assert banners.count("Cluster memory links:") == (2 if selected[0] != "0" else 0)
    assert banners.count("Cluster memory in SLR1") == (2 if selected[1] == "1" else 0)


@pytest.mark.parametrize(
    "options,inherited,expected,expected_clock",
    [
        ([], "1", ("0", "1"), 200_000_000),
        (["--no-vector"], "1", ("0", "1"), 200_000_000),
        (["--no-vector", "--no-misaligned-hw"], "1", ("0", "0"), 200_000_000),
        (["--vector"], "0", ("1", "1"), 100_000_000),
        (["--vector", "--no-misaligned-hw"], "0", ("1", "0"), 100_000_000),
    ],
)
def test_vcu118_vector_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    inherited: str,
    expected: tuple[str, str],
    expected_clock: int,
) -> None:
    """Select the two VCU118 synthesis switches independently and match bootrom clock."""
    monkeypatch.setenv("FROST_VECTOR", inherited)
    monkeypatch.setenv("FROST_MISALIGNED_HW", "0" if expected[1] == "1" else "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            *options,
        ],
    )
    compiled_clocks: list[tuple[int, str]] = []

    def check_bootrom(
        _root: Path, _output: Path, clock: int, app_name: str = "hello_world"
    ) -> bool:
        compiled_clocks.append((clock, app_name))
        return True

    monkeypatch.setattr(fpga_build, "compile_hello_world", check_bootrom)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )

    def check_synthesis(*args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        assert args[1:3] == ("vcu118", "synth")
        assert (
            os.environ["FROST_VECTOR"],
            os.environ["FROST_MISALIGNED_HW"],
        ) == expected
        return True, 0.0, "post_synth"

    monkeypatch.setattr(fpga_build, "run_step", check_synthesis)
    fpga_build.main()
    assert compiled_clocks == [(expected_clock, "bootrom")]
    assert "--vector takes effect at synthesis" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "options, clock, exported",
    [
        ([], 200_000_000, None),
        (["--cpu-clock-hz", "100000000"], 100_000_000, "100000000"),
        (["--vector"], 100_000_000, None),
        (["--rvy", "--no-vector"], 100_000_000, "100000000"),
        (["--rvy", "--vector"], 125_000_000, "125000000"),
        (
            ["--rvy", "--no-rvy-hybrid", "--cpu-clock-hz", "162500000"],
            162_500_000,
            "162500000",
        ),
        (
            ["--rvy", "--rvy-hybrid", "--vector", "--cpu-clock-hz", "100000000"],
            100_000_000,
            None,
        ),
    ],
)
def test_vcu118_records_the_clock_it_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    clock: int,
    exported: str | None,
) -> None:
    """The netlist record, a resume and the bitstream metadata have one clock."""
    # main() sets the design's variables: have them restored for later tests.
    for name in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_PURECAP"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("FROST_VCU118_CPU_CLK_HZ", "")
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *args, **kwargs: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    steps: list[str] = []

    def run_vivado(command: list[str], work: Path) -> int:
        step = command[command.index("-tclargs") + 2]
        steps.append(step)
        # Synthesis and the final clock check both take the clock from here.
        assert os.environ.get("FROST_VCU118_CPU_CLK_HZ") == exported
        if step == "bitstream":
            _image_reports(work)
            (work / "vcu118_frost.bit").write_bytes(b"bitstream fixture")
        else:
            prefix = fpga_build._TCL_REPORT_PREFIX[step]
            (work / f"{prefix}.dcp").write_text(prefix)
            _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run_vivado)
    base = ["build.py", "vcu118", "--build-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*base, "--stop-after", "synth", *options])
    fpga_build.main()
    work = tmp_path / "work"
    record = json.loads((work / fpga_build.VCU118_NETLIST_CONFIG_NAME).read_text())
    assert record["cpu_clock_hz"] == clock
    rvy = "--rvy" in options
    hybrid = rvy and "--no-rvy-hybrid" not in options
    assert (record.get("rvy", False), record.get("rvy_hybrid", False)) == (rvy, hybrid)

    # A later start names no clock: it follows the netlist's.
    for name in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_PURECAP"):
        monkeypatch.delenv(name, raising=False)
    _qualify_chain(work, "vcu118", "post_second_route_physopt", final=True)
    monkeypatch.setenv("FROST_VCU118_CPU_CLK_HZ", "")
    monkeypatch.setattr(sys, "argv", [*base, "--start-at", "bitstream"])
    fpga_build.main()
    assert steps == ["synth", "bitstream"]
    metadata = json.loads((work / "vcu118_frost.bit.json").read_text())
    assert metadata["cpu_clock_hz"] == clock
    assert (metadata.get("rvy", False), metadata.get("rvy_hybrid", False)) == (
        rvy,
        hybrid,
    )

    # The design is the netlist's as well.
    design = "--no-rvy" if rvy else "--rvy"
    monkeypatch.setattr(sys, "argv", [*base, "--start-at", "opt", design])
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert "--rvy or --rvy-hybrid setting conflicts" in capsys.readouterr().err

    other = 200_000_000 if clock == 100_000_000 else 100_000_000
    monkeypatch.setattr(
        sys, "argv", [*base, "--start-at", "opt", "--cpu-clock-hz", str(other)]
    )
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert f"--cpu-clock-hz {other} conflicts" in capsys.readouterr().err


@pytest.mark.parametrize(
    "changes, options, reason",
    [
        ({"vector_fp_lanes": 2}, [], "vector_fp_lanes"),
        ({"perf_counters": 0}, ["--perf-counters"], "setting conflicts"),
        ({"perf_counters": 1}, ["--no-perf-counters"], "setting conflicts"),
        ({"perf_counters": True}, [], "perf_counters must be 0 or 1"),
        ({"perf_counters": "0"}, [], "perf_counters must be 0 or 1"),
        ({"perf_counters": 2}, [], "perf_counters must be 0 or 1"),
        ({"ddr_capacity_log2_bytes": 30}, [], "DDR map"),
        ({"ddr_capacity_log2_bytes": 31.0}, [], "ddr_capacity_log2_bytes"),
        ({"ddr_capacity_log2_bytes": None}, [], "ddr_capacity_log2_bytes"),
        ({"cpu_clock_hz": 125_000_000}, [], "cpu_clock_hz"),
        ({"cpu_clock_hz": 150_000_000}, [], "cpu_clock_hz"),
        ({"misaligned_hw": 1}, [], "misaligned_hw"),
        ({"misaligned_hw": False}, ["--misaligned-hw"], "setting conflicts"),
        ({"vlen": 128}, [], "scalar metadata"),
        ({"vector": 1}, [], "non-boolean vector"),
        ({}, ["--memory-link-stages", "2"], "--memory-link-stages 2 conflicts"),
        ({}, ["--split-cluster-slr1"], "setting conflicts"),
        (
            {"memory_link_stages": 2},
            ["--memory-link-stages", "0"],
            "--memory-link-stages 0 conflicts",
        ),
        (
            {"memory_link_stages": 2, "split_cluster_slr1": True},
            ["--no-split-cluster-slr1"],
            "setting conflicts",
        ),
        ({"memory_link_stages": 4}, [], "memory_link_stages must be in"),
        ({"memory_link_stages": True}, [], "memory_link_stages must be in"),
        (
            {"memory_link_stages": 2, "split_cluster_slr1": 1},
            [],
            "split_cluster_slr1 must be a boolean",
        ),
        ({"split_cluster_slr1": True}, [], "needs memory_link_stages of 2 or more"),
        ({"rvy": 1}, [], "rvy must be a boolean"),
        ({"rvy_hybrid": True}, [], "rvy_hybrid needs rvy"),
        ({"rvy": True}, ["--no-rvy"], "setting conflicts"),
        ({}, ["--rvy"], "setting conflicts"),
        (
            {},
            [],
            "the checkpoint does not record its vector and floating-point switches",
        ),
        (
            {
                "fp_switches": {
                    **fpga_build.selected_fp_switches({}, vector=False, vlen=0),
                    "FROST_VEC_FP_ROLLING": 1,
                }
            },
            [],
            "built with FROST_VEC_FP_ROLLING=1 (this run selects 0)",
        ),
    ],
)
def test_vcu118_resume_checks_synthesis_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    options: list[str],
    reason: str,
) -> None:
    """Configuration errors stop a resume even with matching ancestry hashes."""
    work = tmp_path / "work"
    stamp = fpga_build.write_vcu118_netlist_config(
        work,
        vector=False,
        vlen=0,
        cpu_clock_hz=fpga_build.VCU118_SCALAR_CLOCK_FREQ,
        misaligned_hw=True,
        ddr_capacity_log2_bytes=31,
    )
    stamp.write_text(json.dumps(json.loads(stamp.read_text()) | changes))
    _qualify_chain(work, "vcu118", "synth")
    image = work / "vcu118_frost.bit"
    image.write_bytes(b"published")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "opt",
            *options,
        ],
    )
    monkeypatch.setattr(
        fpga_build, "run_step", lambda *a, **kw: pytest.fail("step ran")
    )
    with pytest.raises(SystemExit) as rejected:
        fpga_build.main()
    assert rejected.value.code == 2
    assert reason in capsys.readouterr().err
    assert image.read_bytes() == b"published"


def test_vcu118_resume_preserves_earlier_v1_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unstamped counter choice cannot satisfy an explicit request."""
    work = tmp_path / "work"
    stamp = fpga_build.write_vcu118_netlist_config(
        work,
        vector=False,
        vlen=0,
        cpu_clock_hz=fpga_build.VCU118_SCALAR_CLOCK_FREQ,
        misaligned_hw=True,
        fp_switches=fpga_build.selected_fp_switches({}, vector=False, vlen=0),
    )
    record = json.loads(stamp.read_text())
    del record["perf_counters"]
    original = json.dumps(record).encode()
    stamp.write_bytes(original)
    _qualify_chain(work, "vcu118", "synth")
    argv = [
        "build.py",
        "vcu118",
        "--build-dir",
        str(tmp_path),
        "--start-at",
        "opt",
        "--stop-after",
        "opt",
    ]
    monkeypatch.setattr(sys, "argv", [*argv, "--no-perf-counters"])
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert "does not record --perf-counters" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(fpga_build, "run_step", lambda *a, **k: (True, 0.0, "opt"))
    fpga_build.main()
    assert stamp.read_bytes() == original
    fpga_build.verify_stage(work, "vcu118", "post_synth.dcp")


@pytest.mark.parametrize(
    "options,expected_route",
    [
        ([], "AggressiveExplore"),
        (["--no-vector"], "AggressiveExplore"),
        (["--vector"], "AggressiveExplore"),
        (
            ["--vector", "--route-directive", "AlternateCLBRouting"],
            "AlternateCLBRouting",
        ),
        (["--vector", "--route-directive", "Explore"], "Explore"),
    ],
)
def test_vcu118_vector_route_directive_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected_route: str,
) -> None:
    """VCU118 --vector uses AggressiveExplore, honors overrides, and scopes its resume note."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "post_place_physopt.dcp").touch()
    vector = "--vector" in options
    fpga_build.write_vcu118_netlist_config(
        work,
        vector=vector,
        vlen=256,
        cpu_clock_hz=100000000 if vector else 200000000,
        misaligned_hw=True,
        fp_switches=fpga_build.selected_fp_switches({}, vector=vector, vlen=256),
    )
    _qualify_chain(work, "vcu118", "post_place_physopt")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "vcu118",
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "route",
            "--stop-after",
            "route",
            *options,
        ],
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    seen: list[tuple[str, str]] = []

    def check_route(*args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        seen.append((args[2], args[3]))
        return True, 0.0, "route"

    monkeypatch.setattr(fpga_build, "run_step", check_route)
    fpga_build.main()
    assert seen == [("route", expected_route)]
    assert ("--vector takes effect at synthesis" in capsys.readouterr().out) == (
        "--vector" in options
    )


@pytest.mark.parametrize(
    "frost_vector,initial_errors,margins,expected_passes,expected_max_sweeps",
    [
        ("1", 0, ["-0.300", "-0.200", "-0.100", "-0.050"], 3, 3),
        ("1", 0, ["-0.300", "-0.200", "-0.200", "-0.100"], 2, 3),
        ("1", 0, ["-0.300", "0.010"], 1, 3),
        # Repair costs setup margin, then recovery stops at the cap or a tie.
        ("1", 1, ["-0.200", "-0.300", "-0.250", "-0.100", "-0.050"], 3, 3),
        ("1", 1, ["-0.200", "-0.300", "-0.300", "-0.100"], 2, 3),
        ("1", 1, ["-0.300", "0.010"], 1, 3),
        ("0", 0, ["-0.300"], 10, 0),
        ("0", 0, ["-0.300", "-0.300"], 20, 0),
    ],
)
def test_vcu118_vector_routed_physopt_policy(
    tmp_path: Path,
    frost_vector: str,
    initial_errors: int,
    margins: list[str],
    expected_passes: int,
    expected_max_sweeps: int,
) -> None:
    """VCU118 vector mode caps AggressiveExplore at three passes including repairs."""
    if shutil.which("tclsh") is None:
        pytest.skip("requires tclsh")
    step_name = fpga_build.STEPS[5]
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "in.dcp").touch()
    margin_list = " ".join(margins)
    harness = tmp_path / "physopt_policy.tcl"
    harness.write_text(
        f"""
set ::margins [list {margin_list}]
set ::margin_idx 0
set ::physopt_calls [list]
proc set_param {{args}} {{}}
proc current_design {{}} {{ return d0 }}
proc current_fileset {{}} {{return fileset}}
proc report_route_status {{args}} {{
    set f [open [lindex $args end] w]
    set errors [expr {{[llength $::physopt_calls] == 0 ? {initial_errors} : 0}}]
    puts $f "# of nets with routing errors... : $errors\\n# of routable nets... : 1\\n# of fully routed nets... : 1"
    close $f
}}
proc report_bus_skew {{args}} {{
    set f [open [lindex $args end] w]
    puts $f "1 1 path\\nId: 1\\nSlack (MET) : 0.1ns"
    close $f
}}
proc list_property {{args}} {{ return {{}} }}
proc get_ports {{args}} {{ return {{}} }}
proc get_nets {{args}} {{ return {{}} }}
proc report_incremental_reuse {{args}} {{ return "" }}
proc close_design {{}} {{}}
proc open_checkpoint {{path}} {{}}
proc write_checkpoint {{args}} {{
    set out [lindex $args end]
    set f [open $out w]; puts $f dcp; close $f
}}
proc report_utilization {{args}} {{
    set file_idx [lsearch -exact $args -file]
    if {{$file_idx >= 0}} {{
        set f [open [lindex $args [expr {{$file_idx + 1}}]] w]
        close $f
    }}
}}
proc report_high_fanout_nets {{args}} {{
    set file_idx [lsearch -exact $args -file]
    if {{$file_idx >= 0}} {{
        set f [open [lindex $args [expr {{$file_idx + 1}}]] w]
        close $f
    }}
}}
proc phys_opt_design {{args}} {{
    lappend ::physopt_calls $args
    if {{$::margin_idx + 1 < [llength $::margins]}} {{
        incr ::margin_idx
    }}
}}
proc get_timing_paths {{args}} {{
    if {{[lsearch -exact $args -slack_lesser_than] >= 0}} {{return [lrepeat 5 p0]}}
    return [list p0]
}}
proc get_property {{args}} {{
    set prop [lindex $args end-1]
    if {{$prop eq "PART"}} {{return xcvu9p-flga2104-2L-e}}
    if {{$prop eq "TOP"}} {{return vcu118_frost}}
    set prop_s [format "%s%s" SL ACK]
    if {{$prop eq $prop_s}} {{
        return [lindex $::margins $::margin_idx]
    }}
    return ""
}}
proc report_timing_summary {{args}} {{
    set file_idx [lsearch -exact $args -file]
    set path [lindex $args [expr {{$file_idx + 1}}]]
    set val [lindex $::margins $::margin_idx]
    set total_neg [expr {{$val >= 0.0 ? 0.0 : -10.0 + $::margin_idx}}]
    set fail [expr {{$val >= 0.0 ? 0 : 5}}]
    set hdr_w [format "%s%s" WN S]
    set hdr_t [format "%s%s" TN S]
    set f [open $path w]
    puts $f "    ${{hdr_w}}(ns)      ${{hdr_t}}(ns)  ${{hdr_t}} Failing Endpoints"
    puts $f "    -------      -------  ---------------------"
    puts $f [format "    %.3f        %.3f  %d 100 0.1 0.0 0 100 0.1 0.0 0 100" $val $total_neg $fail]
    close $f
}}
rename exit _real_exit
proc exit {{{{code 0}}}} {{
    puts "CALL_COUNT=[llength $::physopt_calls]"
    puts "CALLS=$::physopt_calls"
    puts "MAX_SWEEPS=$::max_sweeps"
    _real_exit $code
}}
set argv [list vcu118 {step_name} Sweep {tmp_path / "in.dcp"} 0]
set argc [llength $argv]
source {REPO_ROOT / "fpga/build/build_step.tcl"}
"""
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    env["FROST_VECTOR"] = frost_vector
    result = subprocess.run(
        ["tclsh", str(harness)],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    call_count = int(
        next(
            line.removeprefix("CALL_COUNT=")
            for line in result.stdout.splitlines()
            if line.startswith("CALL_COUNT=")
        )
    )
    calls_text = next(
        line.removeprefix("CALLS=")
        for line in result.stdout.splitlines()
        if line.startswith("CALLS=")
    )
    max_sweeps = int(
        next(
            line.removeprefix("MAX_SWEEPS=")
            for line in result.stdout.splitlines()
            if line.startswith("MAX_SWEEPS=")
        )
    )
    assert call_count == expected_passes
    assert max_sweeps == expected_max_sweeps
    if frost_vector == "1":
        assert calls_text == " ".join(
            ["{-directive AggressiveExplore}"] * expected_passes
        )
    else:
        assert "-retime" in calls_text


def _run_synthesis_arguments(
    tmp_path: Path, board: str, options: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the synthesis step's Tcl up to its synth_design call and print the inputs."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    env_proc = tcl.index("proc getenv_default {name default_value} {")
    env_end = tcl.index("\nproc frost_insert_fetch_", env_proc)
    xdc_start = tcl.index("    read_xdc $constraints_file")
    xdc_end = tcl.index("    set_property top ", xdc_start)
    synth_start = tcl.index("    set synth_args [list")
    synth_end = tcl.index("    set_msg_config -id {Synth 8-11241}", synth_start)
    harness = tmp_path / "synth_args.tcl"
    harness.write_text(
        f"""
set board_name {board}
set script_directory {{{REPO_ROOT / "fpga/build"}}}
set top_level_module_name {board}_frost
set fpga_part_number part0
set directive AlternateRoutability
set retiming 0
set constraints_file boards/{board}/constr/{board}.xdc
set vector_constraints_file boards/{board}/constr/{board}_vector.xdc
set rvy_vector_constraints_file boards/{board}/constr/{board}_rvy_vector.xdc
set read_xdc_files [list]
proc read_xdc {{path}} {{ lappend ::read_xdc_files $path }}
{tcl[env_proc:env_end]}
{tcl[xdc_start:xdc_end]}
{tcl[synth_start:synth_end]}
puts "XDC=$read_xdc_files"
puts "ARGS=$synth_args"
"""
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    return subprocess.run(
        ["tclsh", str(harness)],
        env=env | options,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("board", ("x3", "vcu118"))
@pytest.mark.parametrize("lanes", (2, 4))
def test_fp_lane_generics(tmp_path: Path, board: str, lanes: int) -> None:
    """Pass the selected width to the board top and reject unusable overrides."""
    options = {"FROST_VECTOR_FP_LANES": str(lanes), "FROST_VECTOR": "1"}
    result = _run_synthesis_arguments(tmp_path, board, options)
    assert result.returncode == 0, result.stderr
    assert f"-generic VECTOR_FP_LANES={lanes}" in result.stdout
    scalar = _run_synthesis_arguments(tmp_path, board, options | {"FROST_VECTOR": "0"})
    assert scalar.returncode and "requires the vector unit" in scalar.stderr
    if board == "vcu118" and lanes == 4:
        bad = _run_synthesis_arguments(tmp_path, board, options | {"FROST_VLEN": "128"})
        assert bad.returncode and "VLEN 128" in bad.stderr


@pytest.mark.parametrize(
    "board,misaligned,vector,vlen,generics,expect_vector_xdc",
    [
        ("vcu118", None, None, None, (), False),
        ("vcu118", "1", "0", None, (), False),
        ("vcu118", "0", "0", None, ("MISALIGNED_HW=0",), False),
        (
            "vcu118",
            "1",
            "1",
            None,
            ("CPU_CLK_HZ=100000000", "VECTOR=1", "VECTOR_ADVERTISE=1"),
            True,
        ),
        (
            "vcu118",
            "1",
            "1",
            "256",
            ("CPU_CLK_HZ=100000000", "VECTOR=1", "VECTOR_ADVERTISE=1"),
            True,
        ),
        (
            "vcu118",
            "1",
            "1",
            "128",
            ("CPU_CLK_HZ=100000000", "VECTOR=1", "VECTOR_ADVERTISE=1", "VLEN=128"),
            True,
        ),
        (
            "vcu118",
            "1",
            "1",
            "512",
            ("CPU_CLK_HZ=100000000", "VECTOR=1", "VECTOR_ADVERTISE=1", "VLEN=512"),
            True,
        ),
        ("vcu118", "1", "1", "64", None, True),
        (
            "vcu118",
            "0",
            "1",
            None,
            (
                "MISALIGNED_HW=0",
                "CPU_CLK_HZ=100000000",
                "VECTOR=1",
                "VECTOR_ADVERTISE=1",
            ),
            True,
        ),
        ("vcu118", "1", "invalid", None, None, False),
        ("x3", None, "1", None, (), False),
        ("x3", "0", "0", None, ("VECTOR=0", "VECTOR_ADVERTISE=0"), False),
        ("x3", "invalid", None, None, (), False),
        ("x3", "invalid", "invalid", None, None, False),
    ],
)
@pytest.mark.parametrize("normal_fetch_lines", (256, 512))
def test_synthesis_vector_generics(
    tmp_path: Path,
    board: str,
    misaligned: str | None,
    vector: str | None,
    vlen: str | None,
    generics: tuple[str, ...] | None,
    expect_vector_xdc: bool,
    normal_fetch_lines: int,
) -> None:
    """Evaluate the Tcl that selects generics and constraints for top-level synthesis."""
    options = {"FROST_NORMAL_FETCH_LINES": str(normal_fetch_lines)}
    if misaligned is not None:
        options["FROST_MISALIGNED_HW"] = misaligned
    if vector is not None:
        options["FROST_VECTOR"] = vector
    if vlen is not None:
        options["FROST_VLEN"] = vlen
    result = _run_synthesis_arguments(tmp_path, board, options)
    if generics is None:
        assert result.returncode != 0
        expected_err = (
            "FROST_VLEN must be 128, 256 or 512"
            if vlen == "64"
            else "FROST_VECTOR must be 0 or 1"
        )
        assert expected_err in result.stderr
        return
    assert result.returncode == 0, result.stderr
    xdc_line = next(
        line.removeprefix("XDC=")
        for line in result.stdout.splitlines()
        if line.startswith("XDC=")
    )
    args_line = next(
        line.removeprefix("ARGS=")
        for line in result.stdout.splitlines()
        if line.startswith("ARGS=")
    )
    expected_xdcs = [f"boards/{board}/constr/{board}.xdc"]
    if expect_vector_xdc:
        expected_xdcs.append(f"boards/{board}/constr/{board}_vector.xdc")
    assert xdc_line.split() == expected_xdcs
    if board == "x3" and normal_fetch_lines != 256:
        generics = (f"NORMAL_FETCH_LINES={normal_fetch_lines}", *generics)
    assert args_line.split() == [
        "-top",
        f"{board}_frost",
        "-part",
        "part0",
        "-directive",
        "AlternateRoutability",
        *(arg for value in generics for arg in ("-generic", value)),
    ]


@pytest.mark.parametrize(
    "board,vector,rvy,names",
    [
        ("vcu118", "0", None, ["vcu118"]),
        ("vcu118", "0", "1", ["vcu118"]),
        ("vcu118", "1", None, ["vcu118", "vcu118_vector"]),
        ("vcu118", "1", "0", ["vcu118", "vcu118_vector"]),
        ("vcu118", "1", "1", ["vcu118", "vcu118_vector", "vcu118_rvy_vector"]),
        ("x3", "1", "1", ["x3"]),
    ],
)
def test_synthesis_loads_the_rvy_vector_floorplan(
    tmp_path: Path, board: str, vector: str, rvy: str | None, names: list[str]
) -> None:
    """Synthesis reads the SoC floorplan last, and only for VCU118 RVY with vector."""
    options = {"FROST_VECTOR": vector}
    if rvy is not None:
        options["FROST_RVY"] = rvy
    result = _run_synthesis_arguments(tmp_path, board, options)
    assert result.returncode == 0, result.stderr
    files = " ".join(f"boards/{board}/constr/{name}.xdc" for name in names)
    assert f"XDC={files}" in result.stdout.splitlines()


@pytest.mark.parametrize("held_by_name", (True, False))
def test_rvy_vector_floorplan_moves_the_soc(tmp_path: Path, held_by_name: bool) -> None:
    """The SoC gets every SLR and its 10G MAC SLR2, on the first load and on a reload."""
    xdc = REPO_ROOT / "boards/vcu118/constr/vcu118_rvy_vector.xdc"
    # read_xdc skips Tcl control flow, so the file must have none.
    commands = [
        line.split()[0]
        for line in xdc.read_text().splitlines()
        if line and line[0] not in " #}"
    ]
    assert set(commands) <= {
        "expr",
        "set",
        "resize_pblock",
        "add_cells_to_pblock",
    }
    soc = "u_frost_subsystem/frost/cpu_and_memory_subsystem/soc"
    mac = f"{soc}/gen_cached_tier.gen_nic_mac_10g.nic_mac"
    members = f"{soc} {soc}/uart {mac}" if held_by_name else ""
    script = tmp_path / "floorplan.tcl"
    script.write_text(f"""
set region(pblock_slr2) [list u_frost_subsystem {members}]
proc create_pblock {{name}} {{
    if {{[info exists ::region($name)]}} {{error "$name exists"}}
    set ::region($name) {{}}
    return $name
}}
proc get_pblocks {{args}} {{
    set name [lindex $args end]
    if {{[info exists ::region($name)]}} {{return $name}}
    if {{"-quiet" ni $args}} {{error "no $name"}}
}}
proc resize_pblock {{name option slrs}} {{puts "RESIZE $name $slrs"}}
proc get_cells {{args}} {{
    set at [lsearch $args -of_objects]
    set is_mac [string match *gen_nic_mac_10g* $args]
    if {{$at < 0}} {{return [expr {{$is_mac ? "{mac}" : "{soc}"}}]}}
    set pattern [expr {{$is_mac ? "*gen_nic_mac_10g.nic_mac*" : "*/cpu_and_memory_subsystem/soc*"}}]
    lsearch -all -inline $::region([lindex $args $at+1]) $pattern
}}
proc remove_cells_from_pblock {{name cells}} {{
    if {{![llength $cells]}} {{error "no cells"}}
    set ::region($name) [lmap c $::region($name) {{expr {{$c in $cells ? [continue] : $c}}}}]
}}
proc add_cells_to_pblock {{name cells}} {{
    foreach c $cells {{if {{$c ni $::region($name)}} {{lappend ::region($name) $c}}}}
}}
source {{{xdc}}}
source {{{xdc}}}
puts "SLR2 $region(pblock_slr2)"
puts "ANY $region(pblock_soc_any)"
puts "MAC $region(pblock_nic_mac)"
""")
    result = subprocess.run(
        ["tclsh", str(script)], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        *["RESIZE pblock_soc_any SLR0 SLR1 SLR2", "RESIZE pblock_nic_mac SLR2"] * 2,
        "SLR2 u_frost_subsystem",
        f"ANY {soc}",
        f"MAC {mac}",
    ]


@pytest.mark.parametrize(
    "board,stages,split,arguments,error",
    [
        ("vcu118", "1", "0", ["-generic", "MEMORY_LINK_STAGES=1"], ""),
        (
            "vcu118",
            "2",
            "1",
            ["-generic", "MEMORY_LINK_STAGES=2", "-shreg_min_size", "5"],
            "",
        ),
        (
            "vcu118",
            "3",
            "1",
            ["-generic", "MEMORY_LINK_STAGES=3", "-shreg_min_size", "6"],
            "",
        ),
        ("vcu118", "1", "1", None, "needs FROST_MEMORY_LINK_STAGES 2 or 3"),
        ("vcu118", "4", "0", None, "FROST_MEMORY_LINK_STAGES must be 0, 1, 2 or 3"),
        ("vcu118", "2", "yes", None, "FROST_SPLIT_CLUSTER_SLR1 must be 0 or 1"),
        ("x3", "0", "0", [], ""),
        ("x3", "2", "0", None, "only supported for vcu118"),
        ("x3", "0", "1", None, "only supported for vcu118"),
    ],
)
def test_synthesis_memory_link_arguments(
    tmp_path: Path,
    board: str,
    stages: str,
    split: str,
    arguments: list[str] | None,
    error: str,
) -> None:
    """The step script refuses stray X3 settings and keeps split stages as registers."""
    result = _run_synthesis_arguments(
        tmp_path,
        board,
        {
            # Each board's default: X3 includes the vector unit, VCU118 omits it.
            "FROST_VECTOR": "1" if board == "x3" else "0",
            "FROST_MEMORY_LINK_STAGES": stages,
            "FROST_SPLIT_CLUSTER_SLR1": split,
        },
    )
    if arguments is None:
        assert result.returncode != 0
        assert error in result.stderr
        return
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    # The link registers do not exist yet, so synthesis reads no split floorplan.
    assert f"XDC=boards/{board}/constr/{board}.xdc" in lines
    default = f"-top {board}_frost -part part0 -directive AlternateRoutability"
    assert f"ARGS={' '.join([default, *arguments])}" in lines


def _step_script_steps() -> list[str]:
    """Return the steps that the step script dispatches on, from its branches."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    branches = re.findall(r"^(?:if|\} elseif) \{.*\$step.*\} \{$", tcl, re.M)
    steps = re.findall(r'"(\w+)\*?"', "\n".join(branches))
    assert len(steps) >= 11, steps
    return steps


@pytest.mark.parametrize("step", _step_script_steps())
@pytest.mark.parametrize(
    "board,stages,split,error",
    [
        ("x3", "2", "1", "only supported for vcu118"),
        ("vcu118", "1", "1", "needs FROST_MEMORY_LINK_STAGES 2 or 3"),
    ],
)
def test_step_script_refuses_link_settings(
    tmp_path: Path, board: str, step: str, stages: str, split: str, error: str
) -> None:
    """A direct call of any step refuses link settings that the board cannot build."""
    result = _run_step_script(tmp_path, board, step, stages, split)
    assert result.returncode != 0
    assert error in result.stderr
    # Vivado's commands do not exist here, so none was reached.
    assert "invalid command name" not in result.stderr


@pytest.mark.parametrize(
    "board,step,stages,split",
    [
        ("x3", "place", "0", "0"),
        ("vcu118", "route", "1", "0"),
        ("vcu118", "route", "2", "1"),
    ],
)
def test_step_script_accepts_link_settings(
    tmp_path: Path, board: str, step: str, stages: str, split: str
) -> None:
    """Settings the board can build reach the step's first Vivado command."""
    result = _run_step_script(tmp_path, board, step, stages, split)
    assert 'invalid command name "open_checkpoint"' in result.stderr


def _run_step_script(
    tmp_path: Path, board: str, step: str, stages: str, split: str
) -> subprocess.CompletedProcess[str]:
    """Call build_step.tcl as Vivado would, under tclsh, with the link settings."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(FROST_MEMORY_LINK_STAGES=stages, FROST_SPLIT_CLUSTER_SLR1=split)
    return subprocess.run(
        [
            "tclsh",
            str(REPO_ROOT / "fpga/build/build_step.tcl"),
            board,
            step,
            "Default",
            str(tmp_path / "checkpoint.dcp"),
            "0",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.fixture(scope="module")
def cluster_check_procedures(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Extract the cluster floorplan and crossing checks from the step script."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    procedures = tmp_path_factory.mktemp("cluster") / "checks.tcl"
    text = ""
    for first, last in (
        ("getenv_default", "vcu118_vector_enabled"),
        ("cluster_split_links", "check_cluster_crossings"),
    ):
        start = tcl.index(f"proc {first} {{")
        text += tcl[start : tcl.index("\n}\n", tcl.index(f"proc {last} {{")) + 3]
    procedures.write_text(text)
    return procedures


@pytest.mark.parametrize(
    "stages,case,expected,error",
    [
        (2, "registered", "registered=50 receive_lut=13", ""),
        (3, "registered", "registered=50 receive_lut=13", ""),
        (2, "boundary_registers", "transmit_registers=63 receive_registers=50", ""),
        (2, "merged_payload", "registered=48 receive_lut=13", ""),
        # A fabric LUT that drives a link register joins the links' region.
        (2, "fabric_lut_into_link", "registered=50 receive_lut=13", ""),
        (3, "fabric_lut_into_link", "registered=50 receive_lut=13", ""),
        # Global buffers and the vector unit's own crossings never fail.
        (2, "buffered_reset", "report_only global=1 vector=0", ""),
        (2, "vector", "report_only global=0 vector=2", ""),
        # Reset leaf replicas are reset leaves.
        (2, "replicated_leaf", "reset=22", ""),
        # Synthesis can fold the event link's tied-high valid bits away.
        (2, "events_folded", "registered=49 receive_lut=13", ""),
        (3, "events_folded", "registered=49 receive_lut=13", ""),
        # Stage register replicas take the data of the register they copy.
        (2, "replicated_stage", "registered=50 receive_lut=13", ""),
        (3, "replicated_stage", "registered=50 receive_lut=13", ""),
        (2, "replicated_event_stage", "registered=49 receive_lut=13", ""),
        # The whole 45-bit event vector at the RTL's width, and only its fill
        # event bit, which is all that a build without the counters might keep.
        (2, "events_full_width", "registered=92 receive_lut=13", ""),
        (3, "events_full_width", "registered=92 receive_lut=13", ""),
        (2, "fill_event_only", "registered=48 receive_lut=13", ""),
        (3, "fill_event_only", "registered=48 receive_lut=13", ""),
        (2, "shift_register", "", "merged into the shift register"),
        (2, "payload_logic", "", "link_g/payload_0 enters LUT2"),
        (3, "payload_logic", "", "link_g/payload_4 enters LUT3"),
        (2, "unregistered", "", "cluster_memory/alias_drain leaves LUT2"),
        (2, "shared_reset_logic", "", "link_d/valid_0 enters LUT2"),
        (2, "missing_link", "", "link_wa needs control registers in both SLRs"),
        (2, "unassigned_register", "", "link_c/skid_q_reg has no side"),
        (2, "moved_register", "", "link_wa has no registered valid crossing"),
        (2, "moved_logic", "", "link_d/valid_1_next leaves LUT2"),
        # A receive LUT and the register it drives share an SLR.
        (2, "receive_lut_split", "", "link_d/valid_0 enters LUT2"),
        # A link's crossing enters data inputs, and the receive LUT drives only
        # the next stage's data input.
        (2, "counter_enable", "", "link_d/valid_0 enters LUT2"),
        (2, "credit_gate", "", "link_d/credits enters LUT2"),
        (2, "enable_instead_of_data", "", "gen_stage[1].valid_q_reg[1]/CE"),
        (2, "payload_gate", "", "link_c/payload_1 enters LUT2"),
        (2, "enable_beside_data", "", "link_c/count_q_reg[0]/CE"),
        (
            2,
            "link_bit_into_cluster_enable",
            "",
            "gen_coherent_tier.home/state_q_reg/CE",
        ),
        (2, "cluster_bit_into_link_enable", "", "link_c/valid_q_reg[0]/CE"),
        (2, "lut_drives_stage_enable", "", "link_d/valid_0 enters LUT2"),
        (2, "hop_into_counter", "", "link_c has no registered valid crossing"),
        (2, "lut_shared_between_links", "", "link_d/valid_0 enters LUT2"),
        (3, "skipped_stage", "", "link_d/valid_0 enters LUT2"),
        (2, "events_valid_broken", "", "link_events has no registered valid crossing"),
        (
            2,
            "events_folded_no_hop",
            "",
            "link_events has no registered payload crossing",
        ),
        (2, "missing_events", "", "link_events needs payload registers in both SLRs"),
        (
            2,
            "events_valid_one_side",
            "",
            "link_events needs control registers in both SLRs",
        ),
        # Only a link's own registers carry its valid bit: not one in another
        # block, nor a replica while the register it copies loads other data.
        (2, "extra_monitor_load", "", "link_d/valid_0 enters LUT2"),
        (2, "monitor_only", "", "link_d/valid_0 enters LUT2"),
        (2, "nested_monitor", "", "link_d/valid_0 enters LUT2"),
        (2, "replica_only", "", "link_d has no registered valid crossing into "),
        (2, "sender_replica_only", "", "link_c sends valid from copies with different"),
        # Copies take data from one net, whether or not a cell drives it.
        (2, "sender_copy_of_constant", "", "link_c sends valid from copies with"),
        (2, "sender_copies_without_data", "", "link_c sends valid from copies with"),
        # A name with an unfamiliar suffix is a copy too, but only a replica may
        # take data from the receive LUT.
        (
            2,
            "receiver_copy_suffix",
            "",
            "link_c has no registered valid crossing into ",
        ),
        (3, "monitor_named_as_a_copy", "", "link_d/valid_0 enters LUT2"),
        (2, "monitor_nested_reg_suffix", "", "link_d/valid_0 enters LUT2"),
        (2, "monitor_nested_reg_replica_suffix", "", "link_d/valid_0 enters LUT2"),
        # A loop block holds only the signal and the stage that it is named for,
        # only in a link kind, credit mode and stage count where that block
        # exists, and two names for one stage stop the checks.
        (3, "monitor_in_stage_block", "", "link_d/valid_0 enters LUT2"),
        (3, "monitor_in_return_block", "", "link_d/valid_0 enters LUT2"),
        (3, "monitor_in_kind_block", "", "link_d has two registers for one stage"),
        (2, "sole_receiver_gen_middle", "", "link_d/valid_0 enters LUT2"),
        (2, "sole_receiver_gen_one_stage", "", "link_d/valid_0 enters LUT2"),
        # A lone unrecognized suffix cannot serve as crossing evidence, while a
        # recognized replica can.
        (2, "sole_direct_monitor", "", "link_c has no registered valid crossing"),
        (2, "sole_direct_replica1", "registered=50 receive_lut=13", ""),
        (2, "sole_direct_replica_1", "registered=50 receive_lut=13", ""),
        # KIND 0 links have no return channel, and a receive LUT requires a
        # base or recognized replica sender as well as matching copy data nets.
        (2, "kind0_return_lut", "", "link_events/aux0 enters LUT2"),
        (2, "kind0_bare_return_lut", "", "link_events/aux0 enters LUT2"),
        (2, "sole_return_sender_monitor", "", "link_d/return_0 enters LUT2"),
        (
            2,
            "sole_return_sender_nested_replica",
            "",
            "link_d/return_0 enters LUT2",
        ),
        (
            2,
            "return_sender_copy_mismatch",
            "",
            "link_d sends return from copies with different data",
        ),
        # A crossing starts in the first stage, not in whichever stage is left.
        (3, "valid_without_first_stage", "", "link_c has no registered valid crossing"),
        # The crossing runs in the link's direction.
        (3, "reverse_valid", "", "link_c has no registered valid crossing"),
        (2, "reversed_events", "", "link_events has no registered payload crossing"),
        (2, "cluster_cell_outside", "", "1 cells outside pblock_cluster_slr1"),
        (2, "fabric_cell_outside", "", "1 cells outside SLR2"),
        # A folded event link's payload crosses from the first stage of a lane
        # into the next, on the sending and receiving sides.
        (2, "same_stage_event", "", "link_events needs a registered payload crossing"),
        (3, "skipped_event_stage", "", "link_events needs a registered payload"),
        (3, "disconnected_event_stage", "", "link_events needs a registered payload"),
        (2, "swapped_event_sides", "", "link_events needs a registered payload"),
        (3, "pruned_event_stage", "", "link_events needs a registered payload"),
        (3, "fill_event_without_first_stage", "", "link_events needs a registered"),
        (
            3,
            "events_missing_start_gen_one_stage",
            "",
            "link_events needs a registered",
        ),
        (
            3,
            "events_missing_start_gen_stage0",
            "",
            "link_events has no registered valid crossing",
        ),
        (
            3,
            "events_missing_start_gen_middle0",
            "",
            "link_events needs a registered",
        ),
        (
            3,
            "events_missing_start_monitor_valid",
            "",
            "link_events needs a registered",
        ),
        # One malformed explicit loop or an untrusted top-index monitor beside
        # 44 valid lanes must still fail both floorplan and placed checks.
        (3, "event_bit45_gen_stage0", "", "link_events needs a registered payload"),
        (3, "event_bit45_gen_stage2", "", "link_events needs a registered payload"),
        (3, "event_bit45_gen_stage3", "", "link_events needs a registered payload"),
        (3, "event_bit45_gen_middle1", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_gen_stage0_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_gen_stage_neg1", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_gen_stage_neg1_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (
            3,
            "event_bit45_always_stage_neg1",
            "",
            "link_events needs a registered payload",
        ),
        (
            3,
            "event_bit45_always_stage_neg1_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_stage0_genblk1", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_stage0_genblk1_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_stage1_stage3", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_stage1_stage3_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_gen_wires", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_gen_wires_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_gen_invalid", "", "link_events needs a registered payload"),
        (
            3,
            "event_bit45_gen_invalid_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (3, "event_bit45_monitor_dot", "registered=92 receive_lut=13", ""),
        (3, "event_bit45_monitor_slash", "registered=92 receive_lut=13", ""),
        (2, "event_top_monitor_only", "", "link_events needs a registered payload"),
        (3, "event_top_monitor_only", "", "link_events needs a registered payload"),
        (
            2,
            "event_top_nested_replica_only",
            "",
            "link_events needs a registered payload",
        ),
        (2, "event_top_replica_only", "registered=92 receive_lut=13", ""),
        # The width is the RTL's, not what the surviving indexes suggest, and a
        # stage block's registers are at its stage.
        (2, "truncated_event_stages", "", "link_events needs a registered payload"),
        (2, "wider_event_stage", "", "link_events needs a registered payload"),
        (2, "events_narrower_than_the_rtl", "", "link_events needs a registered"),
        # Only the link's own valid registers show that they were not folded.
        (2, "same_stage_event_beside_control", "", "link_events needs a registered"),
        (
            2,
            "same_stage_event_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        (
            3,
            "skipped_event_stage_after_floorplan",
            "",
            "link_events has no registered payload crossing",
        ),
        # A name does not make a cell a reset leaf, and the look-ahead reset
        # feeds only reset leaves.
        (2, "named_reset_logic", "", "cluster_memory/alias_drain leaves LUT2"),
        (2, "named_reset_sink", "", "cluster_memory/alias_drain leaves LUT2"),
        (2, "named_reset_register", "", "cluster_memory/alias_drain enters LUT2"),
        (2, "leaf_named_logic", "", "cluster_memory/alias_drain leaves LUT2"),
        (2, "reset_into_register", "", "rst_mem leaves LUT2"),
        (2, "reset_into_leaf_enable", "", "rst_mem leaves LUT2"),
        (2, "reset_into_logic", "", "rst_mem leaves LUT2"),
    ],
)
def test_vcu118_cluster_split_checks(
    cluster_check_procedures: Path, stages: int, case: str, expected: str, error: str
) -> None:
    """Apply the real constraints to a model netlist and check its SLR crossings."""
    result = _run_cluster_model(cluster_check_procedures, stages, case, {})
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (not error), output
    assert expected in result.stdout
    assert error in output
    if not error:
        assert "failures=0" in result.stdout


@pytest.mark.parametrize(
    "options,required",
    [
        ({"FROST_MISALIGNED_HW": "0", "FROST_VECTOR": "0"}, False),
        ({"FROST_MISALIGNED_HW": "1", "FROST_VECTOR": "0"}, True),
        ({"FROST_MISALIGNED_HW": "0", "FROST_VECTOR": "1"}, True),
    ],
)
def test_vcu118_cluster_split_line_client_links(
    cluster_check_procedures: Path, options: dict[str, str], required: bool
) -> None:
    """The line client's links are required only by the units that use them."""
    result = _run_cluster_model(cluster_check_procedures, 2, "no_line_client", options)
    output = result.stdout + result.stderr
    assert (result.returncode != 0) == required, output
    if required:
        assert "link_line_d needs control registers in both SLRs" in output
    else:
        assert "failures=0" in result.stdout


def test_vcu118_cluster_split_always_needs_the_event_link(
    cluster_check_procedures: Path,
) -> None:
    """The L2 events cross even without the line client."""
    options = {"FROST_MISALIGNED_HW": "0", "FROST_VECTOR": "0"}
    result = _run_cluster_model(cluster_check_procedures, 2, "missing_events", options)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "link_events needs payload registers in both SLRs" in result.stderr


def _run_cluster_model(
    procedures: Path, stages: int, case: str, options: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one case of the cluster netlist model with the given build options."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    return subprocess.run(
        [
            "tclsh",
            str(REPO_ROOT / "tests/fixtures/vcu118/cluster_split_model.tcl"),
            str(procedures),
            str(REPO_ROOT / "boards/vcu118/constr/vcu118_cluster_slr1.xdc"),
            str(stages),
            case,
        ],
        env=environment | options,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_vcu118_cluster_stage_register_names(
    cluster_check_procedures: Path, tmp_path: Path
) -> None:
    """Stage registers match each link's kind, credit mode and configured stage count."""
    link_rtl = (REPO_ROOT / "hw/rtl/lib/cache/coherence_link.sv").read_text()
    synthesized = link_rtl.split("`ifdef COHERENCE_LINK_PROOF")[0]
    blocks = set(re.findall(r"begin : (gen_\w+)", synthesized)) - {
        "gen_invalid",
        "gen_wires",
    }
    assert blocks == {
        "gen_always",
        "gen_credit_one",
        "gen_credit",
        "gen_mirror",
        "gen_one_stage",
        "gen_stages",
        "gen_stage",
        "gen_middle",
        "gen_return",
    }
    # Verify per-kind loop signal assignments directly against coherence_link.sv.
    sections = {
        "always": synthesized.split("begin : gen_always", 1)[1].split(
            "end else if (KIND == 1 && CREDITS == 1)", 1
        )[0],
        "credit_one": synthesized.split("begin : gen_credit_one", 1)[1].split(
            "end else if (KIND == 1)", 1
        )[0],
        "credit": synthesized.split("begin : gen_credit\n", 1)[1].split(
            "end else begin : gen_mirror", 1
        )[0],
        "mirror": synthesized.split("begin : gen_mirror", 1)[1],
    }
    loop_signals: dict[str, dict[str, set[str]]] = {}
    for kind, text in sections.items():
        found: dict[str, set[str]] = {}
        for _, name, body in re.findall(
            r"^( *)for \(genvar [^\n]*begin : (gen_\w+)\n(.*?)^\1end$",
            text,
            re.MULTILINE | re.DOTALL,
        ):
            found[name] = set(re.findall(r"\b(\w+)_q(?:\[[^\]]*\])?\s*<=", body))
        loop_signals[kind] = found
    assert loop_signals == {
        "always": {"gen_stage": {"valid", "payload"}},
        "credit_one": {
            "gen_return": {"return"},
            "gen_middle": {"valid", "payload"},
        },
        "credit": {"gen_stage": {"valid", "return", "payload"}},
        "mirror": {"gen_stage": {"valid", "return", "payload", "seq_stage"}},
    }

    cases: list[tuple[int, str, str]] = [
        # Flattened and valid scoped names at depth 3.
        (3, "link_d/valid_q_reg[0]", "link_d valid 0"),
        (3, "link_d/gen_credit.valid_q_reg[1]", "link_d valid 1"),
        (3, "link_d/gen_credit.gen_stage[2].valid_q_reg[2]_replica", "link_d valid 2"),
        (
            3,
            "link_d/genblk2.genblk1.gen_credit.return_q_reg[1]_rep__0",
            "link_d return 1",
        ),
        # Unrecognized suffixes remain grouped as copies.
        (3, "link_d/valid_q_reg[1]_replica1", "link_d valid 1"),
        (3, "link_d/gen_credit.valid_q_reg[1]_monitor", "link_d valid 1"),
        (
            3,
            "link_d/gen_stage[1].valid_q_reg[1]_monitor_q_reg[0]",
            "link_d valid 1",
        ),
        # Flattened names on KIND 0 events and depth-3 stage loop.
        (3, "link_events/gen_always.payload_q_reg[61]", "link_events payload 61"),
        (3, "link_events/gen_stage[2].payload_q_reg[89]", "link_events payload 89"),
        (
            3,
            "cluster_memory/link_down_req/gen_credit.valid_q_reg[1]",
            "link_down_req valid 1",
        ),
        # Valid KIND 2 mirror and one-credit link_p scopes by stage count.
        (2, "link_w/gen_mirror.gen_stage[1].valid_q_reg[1]", "link_w valid 1"),
        (
            2,
            "link_p/gen_credit_one.gen_stages.valid_q_reg[1]",
            "link_p valid 1",
        ),
        (
            2,
            "link_p/gen_credit_one.gen_return[1].return_q_reg[1]",
            "link_p return 1",
        ),
        (
            3,
            "link_p/gen_credit_one.gen_stages.gen_middle[1].valid_q_reg[1]",
            "link_p valid 1",
        ),
        (1, "link_p/gen_credit_one.gen_one_stage.valid_q_reg[0]", "link_p valid 0"),
        # Wrong kind/mode/depth scopes and out-of-range loops must be rejected.
        (0, "link_d/valid_q_reg[0]", ""),
        (1, "link_p/gen_credit_one.gen_one_stage.valid_q_reg[1]", ""),
        (1, "link_p/gen_credit_one.gen_stages.valid_q_reg[0]", ""),
        (2, "link_d/gen_always.valid_q_reg[1]", ""),
        (2, "link_d/gen_mirror.valid_q_reg[1]", ""),
        (2, "link_d/gen_credit_one.valid_q_reg[1]", ""),
        (2, "link_d/gen_one_stage.valid_q_reg[1]", ""),
        (2, "link_d/gen_stages.valid_q_reg[1]", ""),
        (2, "link_d/gen_middle[1].valid_q_reg[1]", ""),
        (2, "link_d/gen_return[1].return_q_reg[1]", ""),
        (2, "link_d/gen_stage[0].valid_q_reg[0]", ""),
        (2, "link_d/gen_stage[2].valid_q_reg[2]", ""),
        (2, "link_d/gen_stage[2].valid_q_reg[1]", ""),
        (2, "link_d/gen_credit.gen_credit.valid_q_reg[1]", ""),
        (2, "link_w/gen_credit.valid_q_reg[1]", ""),
        (2, "link_events/gen_credit.valid_q_reg[1]", ""),
        (2, "link_events/gen_always.return_q_reg[1]", ""),
        (2, "link_events/gen_stage[1].return_q_reg[1]", ""),
        (2, "link_events/return_q_reg[0]", ""),
        (2, "link_r/return_q_reg[0]", ""),
        (3, "link_events/gen_one_stage.valid_q_reg[0]", ""),
        (3, "link_events/gen_one_stage.valid_q_reg[1]", ""),
        (3, "link_events/gen_stage[0].valid_q_reg[0]", ""),
        (3, "link_events/gen_middle[0].valid_q_reg[0]", ""),
        (2, "link_p/gen_one_stage.valid_q_reg[0]", ""),
        (2, "link_p/gen_middle[1].valid_q_reg[1]", ""),
        (2, "link_p/gen_stage[1].valid_q_reg[1]", ""),
        (2, "link_p/gen_stages.gen_return[1].return_q_reg[1]", ""),
        (3, "link_p/gen_middle[2].valid_q_reg[2]", ""),
        (3, "link_p/gen_middle[1].return_q_reg[1]", ""),
        # Non-link scopes, other signals, and LUTs are rejected.
        (2, "link_d/monitor.valid_q_reg[1]", ""),
        (2, "link_d/monitor/valid_q_reg[1]", ""),
        (2, "link_d/gen_credit.monitor.valid_q_reg[1]", ""),
        (2, "cluster_memory/link_d/valid_q_reg[1]", ""),
        (2, "link_down_req/valid_q_reg[1]", ""),
        (2, "link_d/seq_stage_q_reg[1]", ""),
        (2, "link_d/valid_q_reg[1]_i_1", ""),
        (2, "link_d/valid_q_reg[01]", ""),
    ]
    replicas = {
        "valid_q_reg[1]": 1,
        "valid_q_reg[1]_rep": 1,
        "valid_q_reg[1]_rep__0": 1,
        "valid_q_reg[1]_replica": 1,
        "valid_q_reg[1]_replica_2": 1,
        "valid_q_reg[1]_replica1": 1,
        "valid_q_reg[1]_monitor": 0,
        "valid_q_reg[1]_inv": 0,
        "valid_q_reg[1]_monitor_q_reg[0]": 0,
        "valid_q_reg[1]_monitor_q_reg[0]_replica1": 0,
        "cpu/link_d/gen_stage[1].valid_q_reg[1]_monitor_q_reg[0]": 0,
        "cpu/link_d/gen_stage[1].valid_q_reg[1]_monitor_q_reg[0]_replica1": 0,
    }
    harness = tmp_path / "names.tcl"
    harness.write_text(
        "proc get_cells {name} {return $name}\n"
        "proc get_property {property cell} {\n"
        "    return [expr {[string match *_i_1 $cell] ? {LUT2} : {FDRE}}]\n"
        "}\n"
        f"source {{{cluster_check_procedures}}}\n"
        "foreach {depth name} $argv {\n"
        "    set env(FROST_MEMORY_LINK_STAGES) $depth\n"
        "    puts [link_stage_register cpu cpu/$name]\n"
        "}\n"
        f"foreach name {{{' '.join(f'{{{name}}}' for name in replicas)}}} {{\n"
        "    puts [cluster_split_replica_name $name]\n"
        "}\n"
    )
    args = [item for depth, name, _ in cases for item in (str(depth), name)]
    result = subprocess.run(
        ["tclsh", str(harness), *args],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[:-1] == (
        [expected for _, _, expected in cases]
        + [str(value) for value in replicas.values()]
    )


def test_vcu118_cluster_floorplan_matches_the_links(
    cluster_check_procedures: Path,
) -> None:
    """The split constraints and check name each link, kind, register and reset leaf in the RTL."""
    into: dict[str, set[str]] = {"slr1": set(), "slr2": set()}
    kinds: dict[str, str] = {}
    for name in ("cpu_top", "frost_cluster_memory"):
        rtl = (REPO_ROOT / f"hw/rtl/cpu_top/{name}.sv").read_text()
        links = re.findall(
            r"\bcoherence_link #\((.*?)\n  \) link_(\w+) \((.*?)\n  \);", rtl, re.DOTALL
        )
        assert len(links) == rtl.count("coherence_link #(")
        for params, link, ports in links:
            assert link not in into["slr1"] | into["slr2"]
            if name == "cpu_top":
                # The cluster memory's own signals start with cm_.
                to_cluster = ".o_valid(cm_" in ports
                assert to_cluster != (
                    ".i_valid(cm_" in ports or ".i_payload({cm_" in ports
                )
            else:
                # The memory fabric's side of the down links starts with f_.
                to_cluster = ".i_valid(f_" in ports
                assert to_cluster != (".o_valid(f_" in ports)
            into["slr1" if to_cluster else "slr2"].add(link)
            kind_match = re.search(r"\.KIND\s*\((\d+)\)", params)
            credits_match = re.search(r"\.CREDITS\s*\((\d+)\)", params)
            assert kind_match is not None
            kind_num = int(kind_match[1])
            if kind_num == 0:
                kinds[f"link_{link}"] = "always"
            elif kind_num == 2:
                kinds[f"link_{link}"] = "mirror"
            elif credits_match and int(credits_match[1]) == 1:
                kinds[f"link_{link}"] = "credit_one"
            else:
                kinds[f"link_{link}"] = "credit"

    kind_query = subprocess.run(
        ["tclsh"],
        input=(
            f"source {{{cluster_check_procedures}}}\n"
            + "\n".join(
                f"puts [cluster_split_link_kind {link}]" for link in sorted(kinds)
            )
            + "\n"
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert kind_query.returncode == 0, kind_query.stderr
    assert kind_query.stdout.split("\n")[:-1] == [kinds[link] for link in sorted(kinds)]

    xdc = (REPO_ROOT / "boards/vcu118/constr/vcu118_cluster_slr1.xdc").read_text()
    for region, expected in into.items():
        named = re.search(rf"^set into_{region} \{{.*/link_\((\S+)\)/", xdc, re.M)
        assert named is not None
        assert sorted(named[1].split("|")) == sorted(expected)
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    required = tcl.split("proc cluster_split_links {} {", 1)[1].split("return", 1)[0]
    assert sorted(re.findall(r"link_(\w+)", required)) == sorted(
        into["slr1"] | into["slr2"]
    )
    # The crossing check takes each link's direction from the same split.
    toward = tcl.split("proc cluster_split_direction {link} {", 1)[1]
    toward = toward.split("return {SLR2 SLR1}", 1)[0]
    assert sorted(re.findall(r"link_(\w+)", toward)) == sorted(into["slr1"])
    # The check takes the event payload's width from its highest bit, which is
    # the L2 fill event: the first field of the first struct that link_events
    # carries. The width must be the RTL's: the bits of the two structs.
    cpu_top = (REPO_ROOT / "hw/rtl/cpu_top/cpu_top.sv").read_text()
    assert ".i_payload({cm_l2_perf_events, cm_l2_write_perf_events})," in cpu_top
    assert (
        ".WIDTH ($bits(cm_l2_perf_events) + $bits(cm_l2_write_perf_events))," in cpu_top
    )
    perf = (REPO_ROOT / "hw/rtl/lib/cache/cache_perf_pkg.sv").read_text()
    constants = dict(re.findall(r"localparam int unsigned (\w+) = (\d+);", perf))
    widths = {}
    for struct in ("cache_instance_perf_events_t", "cache_write_perf_events_t"):
        body = perf.split(f"}} {struct};")[0].rsplit("struct packed", 1)[1]
        names = []
        widths[struct] = 0
        for range_, declared in re.findall(
            r"^\s*logic\b(?:\s*\[(\w+)-1:0\])?\s*([\w\s,]+);", body, re.MULTILINE
        ):
            signals = [signal.strip() for signal in declared.split(",")]
            widths[struct] += int(constants.get(range_, range_ or 1)) * len(signals)
            names += signals
        if struct == "cache_instance_perf_events_t":
            assert names[0] == "fill"
    assert widths == {
        "cache_instance_perf_events_t": 18,
        "cache_write_perf_events_t": 27,
    }
    declared_width = re.search(
        r"proc cluster_split_event_widths \{\} \{\n    return (\d+)\n\}", tcl
    )
    assert declared_width and int(declared_width[1]) == sum(widths.values())

    # Every register of a synthesized link is in exactly one assignment pattern.
    link_rtl = (REPO_ROOT / "hw/rtl/lib/cache/coherence_link.sv").read_text()
    conditional = re.compile(
        r"`if(?:n?def)\b(?:(?!`if(?:n?def)\b).)*?`endif", re.DOTALL
    )
    while conditional.search(link_rtl):
        link_rtl = conditional.sub("", link_rtl)
    registers = set(re.findall(r"\b(\w+_q)(?:\[[^\]]*\])?\s*<=", link_rtl))
    assert {"valid_q", "payload_q", "return_q", "credits_q"} <= registers
    patterns = [
        re.search(rf"^set {name} \{{(.*)\}}$", xdc, re.M)
        for name in ("sending", "receiving", "payload")
    ]
    staged = {"valid_q", "return_q", "seq_stage_q", "payload_q"}
    for register in registers:
        for index in (0, 1, 2) if register in staged else (0,):
            cell = f"{register}_reg[{index}]"
            matches = [p for p in patterns if p and re.fullmatch(p[1], cell)]
            assert len(matches) == 1, cell

    # The memory fabric keeps its reset leaf when the cluster memory moves.
    leaves: dict[str, int] = {}
    cluster_rtl = (REPO_ROOT / "hw/rtl/cpu_top/frost_cluster_memory.sv").read_text()
    for leaf, base, offset in re.findall(
        r"localparam int unsigned (RstLeaf\w+)\s*= (?:(RstLeaf\w+) \+ )?(\d+);",
        cluster_rtl,
    ):
        leaves[leaf] = leaves.get(base, 0) + int(offset)
    assert re.search(
        r"\) memory_fabric \(\s*\.i_clk,\s*\.i_rst\(rst_leaf\[RstLeafFabric\]\)",
        cluster_rtl,
    )
    assert rf"rst_leaf_q_reg\[{leaves['RstLeafFabric']}\]" in xdc


def test_vcu118_button_exception_selects_the_cleared_registers() -> None:
    """Each reset pin pattern of the button exception matches a register in the top."""
    top = (REPO_ROOT / "boards/vcu118/vcu118_frost.sv").read_text()
    cleared = {
        register: clear
        for clear, register in re.findall(
            r"or negedge (\w+)(?:\[\d+\])?\) begin\s+if \(!\S+\) (?:begin\s+)?(\w+) <= '0;",
            top,
        )
    }
    xdc = (REPO_ROOT / "boards/vcu118/constr/vcu118.xdc").read_text()
    exception = xdc.split(
        "set_false_path -from [get_ports cpu_reset] -to [get_pins -hierarchical", 1
    )[1].split("}]", 1)[0]
    selected = re.findall(r'NAME =~ "([^"]*)"', exception)
    assert selected == [
        "ddr_init_rst_sync_q_reg*/CLR",
        "jtag_aresetn_synchronizer_reg*/CLR",
    ]
    registers = {name.removesuffix("_reg*/CLR") for name in selected}
    assert registers <= cleared.keys()
    # Without RVY, the button and clock lock drive this clear directly.
    # RVY clears the calibration samples on the synchronized release path.
    assert cleared["mem_ok_synchronizer"] == "cpu_clock_locked"
    assert "assign cpu_side_aresetn = cpu_clock_locked && !cpu_reset;" in top
    assert {
        register for register, clear in cleared.items() if clear == "cpu_side_aresetn"
    } <= registers


@pytest.mark.parametrize(
    "options, expected",
    [
        ([], "1"),
        (["--vector"], "1"),
        (["--vector-fp-lanes", "2"], "1"),
        (["--no-vector"], "0"),
    ],
)
def test_x3_vector_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected: str,
) -> None:
    """X3 synthesizes the vector unit unless --no-vector omits it."""
    # An inherited value never decides it.
    monkeypatch.setenv("FROST_VECTOR", "0" if expected == "1" else "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            *options,
        ],
    )
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    seen = []

    def check_synthesis(*args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        assert args[1:3] == ("x3", "synth")
        seen.append(os.environ["FROST_VECTOR"])
        return True, 0.0, "post_synth"

    monkeypatch.setattr(fpga_build, "run_step", check_synthesis)
    fpga_build.main()
    assert seen == [expected]
    expected_lanes = "2" if "--vector-fp-lanes" in options else "4"
    assert os.environ.get("FROST_VECTOR_FP_LANES") == (
        expected_lanes if expected == "1" else None
    )
    banner = "Vector unit omitted (--no-vector)" in capsys.readouterr().out
    assert banner is (expected == "0")


@pytest.mark.parametrize("stage", ["opt", None], ids=["stage", "final-image"])
@pytest.mark.parametrize(
    "recorded, options, diagnostic",
    [
        (False, [], "the checkpoint omits the vector unit; pass --no-vector"),
        (False, ["--vector"], "the checkpoint omits the vector unit"),
        (True, ["--no-vector"], "the checkpoint includes the vector unit"),
        (True, ["--vector-fp-lanes", "2"], "--vector-fp-lanes conflicts"),
    ],
)
def test_x3_resume_rejects_a_different_vector_setting(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str | None,
    recorded: bool,
    options: list[str],
    diagnostic: str,
) -> None:
    """A default X3 resume rejects a scalar checkpoint, and the reverse."""
    work = x3_final_resume
    stamp = work / fpga_build.X3_NETLIST_CONFIG_NAME
    record = json.loads(stamp.read_text())
    record["vector"] = recorded
    record["vector_fp_lanes"] = 4 if recorded else 0
    stamp.write_text(json.dumps(record))
    # The stage records match this checkpoint, so only the setting rejects it.
    _qualify_chain(work, "x3", "place")
    argv = sys.argv.copy()
    if stage:
        argv[-1:] = [stage]
    monkeypatch.setattr(sys, "argv", [*argv, *options])
    _assert_resume_rejection_preserves_files(
        work, published_x3_image, diagnostic, monkeypatch, capsys
    )


@pytest.mark.parametrize(
    "recorded, options",
    [
        (True, []),
        (True, ["--vector"]),
        (True, ["--vector-fp-lanes", "2"]),
        (False, ["--no-vector"]),
    ],
)
def test_x3_resume_continues_with_the_recorded_vector_setting(
    x3_final_resume: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: bool,
    options: list[str],
) -> None:
    """A resume that states the checkpoint's vector setting reaches Vivado."""
    work = x3_final_resume
    stamp = work / fpga_build.X3_NETLIST_CONFIG_NAME
    record = json.loads(stamp.read_text())
    record["vector"] = recorded
    lanes = 2 if "--vector-fp-lanes" in options else (4 if recorded else 0)
    record["vector_fp_lanes"] = lanes
    record["fp_switches"] = fpga_build.selected_fp_switches(
        {}, vector=recorded, vlen=256
    )
    stamp.write_text(json.dumps(record))
    _qualify_chain(work, "x3", "place")
    monkeypatch.setenv("FROST_VECTOR", "0" if recorded else "1")
    calls = []

    def run(command: list[str], worker: Path) -> int:
        calls.append(command)
        assert os.environ["FROST_VECTOR"] == ("1" if recorded else "0")
        _image_reports(worker)
        (worker / "x3_frost.bit").write_bytes(b"image")
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run)
    monkeypatch.setattr(sys, "argv", [*sys.argv, *options])
    fpga_build.main()
    assert len(calls) == 1
    completion = json.loads((work / "x3_frost.complete.json").read_text())
    assert completion["vector_fp_lanes"] == lanes
    assert json.loads(stamp.read_text()) == record


def _synthesis_fp_defines(
    tmp_path: Path,
    selected: dict[str, str],
    fileset: str = "",
    *,
    board: str = "x3",
    board_has_ddr: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run build_step.tcl's complete define block under tclsh and print the definitions."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    helpers_start = tcl.index("proc getenv_default ")
    helpers_end = tcl.index("\n# build.py --memory-link-stages", helpers_start)
    helpers = tcl[helpers_start:helpers_end]
    start = tcl.index("    set current_verilog_defines [get_property verilog_define")
    end_marker = (
        "    set_property verilog_define $current_verilog_defines [current_fileset]"
    )
    block = tcl[start : tcl.index(end_marker, start) + len(end_marker)]
    pre_ddr = block[: block.index("    if {$board_has_ddr} {")]
    names = set(re.findall(r"\bFROST_\w*?[A-Z0-9]\b", pre_ddr))
    assert {"FROST_VECTOR", "FROST_VLEN"} <= names
    names -= {"FROST_VECTOR", "FROST_VLEN"}
    # A switch that synthesis reads but no record names could not be checked.
    assert names - {"FROST_XILINX_PRIMS", "FROST_VIVADO_SYNTH"} == set(
        fpga_build.FP_SWITCHES
    )
    harness = tmp_path / "defines.tcl"
    harness.write_text(
        f"{helpers}\n"
        f"set board_name {board}\n"
        f"set board_has_ddr {int(board_has_ddr)}\n"
        "proc current_fileset {} {}\n"
        f"proc get_property {{args}} {{return {{{fileset}}}}}\n"
        'proc set_property {prop val obj} {if {$prop eq "verilog_define"} '
        "{set ::final_defines $val}}\n"
        f'{block}\nputs "DEFINES=$::final_defines"\n'
    )
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    return subprocess.run(
        ["tclsh", str(harness)],
        env=environment | selected,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _defined_switches(
    result: subprocess.CompletedProcess[str],
) -> dict[str, int]:
    """Return the numeric definitions that a run of the define block printed."""
    defines = result.stdout.split("DEFINES=")[1].split()
    return {
        key: int(value)
        for key, value in (item.split("=") for item in defines if "=" in item)
    }


@pytest.mark.parametrize("name", [None, *fpga_build.FP_SWITCHES])
def test_recorded_fp_switches_are_the_ones_synthesis_uses(
    tmp_path: Path, name: str | None
) -> None:
    """build_step.tcl defines each switch with the value the record gets."""
    selected = {} if name is None else {name: str(1 - fpga_build.FP_SWITCHES[name])}
    result = _synthesis_fp_defines(tmp_path, selected)
    assert result.returncode == 0, result.stderr
    used = _defined_switches(result)
    recorded = fpga_build.selected_fp_switches(selected)
    if name == "FROST_VECTOR_DOT4":
        assert "FROST_DOT_FP_PAIR" not in used
        assert (used | {"FROST_DOT_FP_PAIR": 0}) == recorded
    else:
        assert used == recorded
    assert name is None or recorded != fpga_build.FP_SWITCHES


@pytest.mark.parametrize("vector,vlen", [(0, 256), (1, 128), (1, 256), (1, 512)])
def test_matrix_switch_stamp(tmp_path: Path, vector: int, vlen: int) -> None:
    """The fileset and the checkpoint select the same matrix groups."""
    env = {"FROST_VECTOR": str(vector), "FROST_VLEN": str(vlen)}
    supported = bool(vector)
    for key in fpga_build.FP_SWITCHES:
        if not key.startswith("FROST_VECTOR_ZVVM_"):
            continue
        for setting in (None, "0", "1"):
            selected = env if setting is None else env | {key: setting}
            result = _synthesis_fp_defines(tmp_path, selected, board="vcu118")
            if setting == "1" and not supported:
                assert result.returncode and key in result.stderr
                with pytest.raises(ValueError, match="requires"):
                    fpga_build.selected_fp_switches(selected)
            else:
                assert result.returncode == 0, result.stderr
                expected = (
                    int(setting)
                    if setting
                    else int(supported and not key.endswith("STATE"))
                )
                assert _defined_switches(result)[key] == expected
                assert fpga_build.selected_fp_switches(selected)[key] == expected


def test_integer_mul_lanes(tmp_path: Path) -> None:
    """Synthesis and the checkpoint agree on the VLEN 512 product width."""
    name = fpga_build.MUL_LANES_ENV
    env = {"FROST_VECTOR": "1", "FROST_VLEN": "512"}
    for value in (None, "4", "8"):
        selected = env if value is None else env | {name: value}
        result = _synthesis_fp_defines(tmp_path, selected, board="vcu118")
        assert result.returncode == 0, result.stderr
        recorded = fpga_build.selected_fp_switches(selected)
        assert _defined_switches(result)[name] == recorded[name] == int(value or "8")
        fpga_build.require_rtl_reads_fp_switches(recorded)
        with pytest.raises(ValueError, match=name):
            fpga_build.require_fp_switches(
                {"fp_switches": recorded | {name: 12 - recorded[name]}}, recorded
            )
    for bad in ("", "1", "2", "6", "04", "4+4"):
        with pytest.raises(ValueError, match=name):
            fpga_build.selected_fp_switches(env | {name: bad})
        result = _synthesis_fp_defines(tmp_path, env | {name: bad}, board="vcu118")
        assert result.returncode != 0 and name in result.stderr
    for board, selected, fileset in (
        ("vcu118", env, f"{name}=4"),
        ("vcu118", env | {"FROST_VLEN": "256", name: "4"}, ""),
        ("x3", {name: "8"}, ""),
    ):
        result = _synthesis_fp_defines(tmp_path, selected, fileset, board=board)
        assert result.returncode != 0 and name in result.stderr


def test_fp_switch_auto_gating_and_explicit_preservation(tmp_path: Path) -> None:
    """Complete Tcl define block and selected_fp_switches agree across targets and filesets."""
    # 1. X3 vector + ZVFBFMIN=1 automatically activates BF16 rolling when unset,
    #    while preserving an explicit 0 override.
    res = _synthesis_fp_defines(tmp_path, {"FROST_VECTOR_ZVFBFMIN": "1"}, board="x3")
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_VECTOR_ZVFBFMIN"] == 1
    assert used["FROST_VECTOR_BF16_ROLLING"] == 1
    assert used == fpga_build.selected_fp_switches({"FROST_VECTOR_ZVFBFMIN": "1"})

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR_ZVFBFMIN": "1"},
        fileset="FROST_VECTOR_ZVFBFMIN=1",
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    assert _defined_switches(res)["FROST_VECTOR_BF16_ROLLING"] == 1

    env_opt_out = {
        "FROST_VECTOR_ZVFBFMIN": "1",
        "FROST_VECTOR_BF16_ROLLING": "0",
    }
    res = _synthesis_fp_defines(tmp_path, env_opt_out, board="x3")
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_VECTOR_BF16_ROLLING"] == 0
    assert used == fpga_build.selected_fp_switches(env_opt_out)

    # Check width-dependent defaults and preserve explicit BF16 read-ahead.
    for vlen in ("128", "512"):
        env_v = {
            "FROST_VECTOR": "1",
            "FROST_VLEN": vlen,
            "FROST_VECTOR_ZVFBFMIN": "1",
        }
        res = _synthesis_fp_defines(tmp_path, env_v, board="vcu118")
        assert res.returncode == 0, res.stderr
        used = _defined_switches(res)
        assert used.get("FROST_VEC_FP_ROLLING") == (1 if vlen == "512" else None)
        assert used.get("FROST_DOT_FP_PAIR") == (1 if vlen == "512" else None)
        assert used.get("FROST_VECTOR_BF16_ROLLING") == (1 if vlen == "512" else None)
        assert used["FROST_VEC_SUM_UNIT"] == 1
        assert used["FROST_VECTOR_ZVFBFMIN"] == 1
        recorded = fpga_build.selected_fp_switches(env_v)
        assert recorded["FROST_VEC_FP_ROLLING"] == int(vlen == "512")
        assert recorded["FROST_DOT_FP_PAIR"] == int(vlen == "512")
        assert recorded["FROST_VECTOR_BF16_ROLLING"] == int(vlen == "512")
        assert recorded["FROST_VEC_SUM_UNIT"] == 1

        res = _synthesis_fp_defines(
            tmp_path, env_v | {"FROST_VECTOR_BF16_ROLLING": "1"}, board="vcu118"
        )
        assert res.returncode == 0, res.stderr
        assert _defined_switches(res)["FROST_VECTOR_BF16_ROLLING"] == 1
        assert (
            fpga_build.selected_fp_switches(env_v | {"FROST_VECTOR_BF16_ROLLING": "1"})[
                "FROST_VECTOR_BF16_ROLLING"
            ]
            == 1
        )

        res = _synthesis_fp_defines(
            tmp_path, env_v, fileset="FROST_VECTOR_BF16_ROLLING=1", board="vcu118"
        )
        assert res.returncode == 0, res.stderr
        assert _defined_switches(res)["FROST_VECTOR_BF16_ROLLING"] == 1

    # 2. X3 scalar omits unset vector defaults but preserves pre-existing
    #    fileset and explicit env settings so cpu_ooo legality guards still fire.
    res = _synthesis_fp_defines(tmp_path, {"FROST_VECTOR": "0"}, board="x3")
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert "FROST_VEC_FP_ROLLING" not in used
    assert "FROST_DOT_FP_PAIR" not in used
    assert used["FROST_VEC_SUM_UNIT"] == 1
    recorded = fpga_build.selected_fp_switches({"FROST_VECTOR": "0"})
    assert recorded["FROST_VEC_FP_ROLLING"] == 0
    assert recorded["FROST_DOT_FP_PAIR"] == 0
    assert recorded["FROST_VECTOR_BF16_ROLLING"] == 0
    assert recorded["FROST_VEC_SUM_UNIT"] == 1

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR": "0"},
        fileset="FROST_VEC_FP_ROLLING=1",
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_VEC_FP_ROLLING"] == 1
    assert "FROST_DOT_FP_PAIR" not in used

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR": "0", "FROST_VEC_FP_ROLLING": "1"},
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    assert _defined_switches(res)["FROST_VEC_FP_ROLLING"] == 1
    assert (
        fpga_build.selected_fp_switches(
            {"FROST_VECTOR": "0", "FROST_VEC_FP_ROLLING": "1"}
        )["FROST_VEC_FP_ROLLING"]
        == 1
    )

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR": "0"},
        fileset="FROST_DOT_FP_PAIR=1",
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_DOT_FP_PAIR"] == 1
    assert "FROST_VEC_FP_ROLLING" not in used

    # Default scalar VCU118 also omits vector defaults, while VCU118 --vector
    # at VLEN=256 defines them.
    res = _synthesis_fp_defines(tmp_path, {}, board="vcu118")
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert "FROST_VEC_FP_ROLLING" not in used
    assert "FROST_DOT_FP_PAIR" not in used
    assert used["FROST_VEC_SUM_UNIT"] == 1
    res = _synthesis_fp_defines(
        tmp_path, {"FROST_VECTOR": "1", "FROST_VLEN": "256"}, board="vcu118"
    )
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_VEC_FP_ROLLING"] == 1
    assert used["FROST_DOT_FP_PAIR"] == 1
    assert used["FROST_VEC_SUM_UNIT"] == 1

    # 3. FROST_VECTOR_DOT4 uses the same numeric agreement rule as the other
    #    switches: contradictory, invalid, or unrecorded fileset-only overrides
    #    fail before synthesis, while env DOT4=0 omits unset FROST_DOT_FP_PAIR
    #    and preserves explicit FROST_DOT_FP_PAIR=1 (env or fileset).
    for bad_fileset in (
        "FROST_VECTOR_DOT4=0",
        "FROST_VECTOR_DOT4=0 FROST_VECTOR_DOT4=1",
        "FROST_VECTOR_DOT4=2",
        "FROST_VECTOR_DOT4",
        "FROST_VECTOR_DOT4=",
    ):
        assert (
            _synthesis_fp_defines(
                tmp_path, {}, fileset=bad_fileset, board="x3"
            ).returncode
            != 0
        ), bad_fileset

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR_DOT4": "0", "FROST_DDR_CAPACITY_LOG2_BYTES": "30"},
        board="x3",
        board_has_ddr=True,
    )
    assert res.returncode == 0, res.stderr
    used = _defined_switches(res)
    assert used["FROST_VECTOR_DOT4"] == 0
    assert used["FROST_DDR_CAPACITY_LOG2_BYTES"] == 30
    assert "FROST_DOT_FP_PAIR" not in used
    assert used["FROST_VEC_FP_ROLLING"] == 1
    assert used["FROST_VEC_SUM_UNIT"] == 1
    recorded = fpga_build.selected_fp_switches({"FROST_VECTOR_DOT4": "0"})
    assert recorded["FROST_VECTOR_DOT4"] == 0
    assert recorded["FROST_DOT_FP_PAIR"] == 0
    assert fpga_build.selected_fp_switches({}, dot4=False)["FROST_DOT_FP_PAIR"] == 0
    assert (
        _synthesis_fp_defines(
            tmp_path, {"FROST_VECTOR_DOT4": "yes"}, board="x3"
        ).returncode
        != 0
    )
    with pytest.raises(ValueError, match="FROST_VECTOR_DOT4 must be 0 or 1"):
        fpga_build.selected_fp_switches({"FROST_VECTOR_DOT4": "yes"})

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR_DOT4": "0"},
        fileset="FROST_VECTOR_DOT4=0 FROST_DOT_FP_PAIR=1",
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    assert _defined_switches(res)["FROST_DOT_FP_PAIR"] == 1

    res = _synthesis_fp_defines(
        tmp_path,
        {"FROST_VECTOR_DOT4": "0", "FROST_DOT_FP_PAIR": "1"},
        board="x3",
    )
    assert res.returncode == 0, res.stderr
    assert _defined_switches(res)["FROST_DOT_FP_PAIR"] == 1
    recorded_explicit = fpga_build.selected_fp_switches(
        {"FROST_VECTOR_DOT4": "0", "FROST_DOT_FP_PAIR": "1"}
    )
    assert recorded_explicit["FROST_VECTOR_DOT4"] == 0
    assert recorded_explicit["FROST_DOT_FP_PAIR"] == 1


@pytest.mark.parametrize(
    "board, vector_args, vlen",
    [
        ("x3", [], 256),
        ("vcu118", ["--vector", "--vlen", "256"], 256),
        ("vcu118", ["--vector", "--vlen", "128"], 128),
        ("vcu118", ["--vector", "--vlen", "512"], 512),
    ],
    ids=["x3-v256", "vcu118-v256", "vcu118-v128", "vcu118-v512"],
)
def test_dot4_checkpoint_identity_and_resume_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    vector_args: list[str],
    vlen: int,
) -> None:
    """FROST_VECTOR_DOT4 is recorded in checkpoint metadata and validated on resume."""
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    monkeypatch.setattr(fpga_build, "require_rtl_reads_fp_switches", lambda _s: None)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    fileset = ""
    compiled: list[dict[str, int]] = []
    steps: list[str] = []

    def run_vivado(command: list[str], work: Path) -> int:
        step = command[command.index("-tclargs") + 2]
        steps.append(step)
        if step == "synth":
            environment = {
                key: os.environ[key]
                for key in (
                    *fpga_build.FP_SWITCHES,
                    "FROST_VECTOR",
                    "FROST_VLEN",
                    "FROST_DDR_CAPACITY_LOG2_BYTES",
                )
                if key in os.environ
            }
            result = _synthesis_fp_defines(
                tmp_path, environment, fileset, board=board, board_has_ddr=True
            )
            if result.returncode:
                return result.returncode
            compiled.append(_defined_switches(result))
        prefix = fpga_build.STEP_REPORT_PREFIX[step]
        (work / f"{prefix}.dcp").write_text(prefix)
        _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run_vivado)
    record_name = (
        fpga_build.X3_NETLIST_CONFIG_NAME
        if board == "x3"
        else fpga_build.VCU118_NETLIST_CONFIG_NAME
    )

    # 1. Conflicting or unrecorded fileset DOT4 definitions fail before creating a checkpoint.
    for index, bad_fileset in enumerate(
        (
            "FROST_VECTOR_DOT4=0",
            "FROST_VECTOR_DOT4=0 FROST_VECTOR_DOT4=1",
            "FROST_VECTOR_DOT4=2",
        )
    ):
        fileset = bad_fileset
        monkeypatch.delenv("FROST_VECTOR_DOT4", raising=False)
        monkeypatch.delenv("FROST_DOT_FP_PAIR", raising=False)
        bad_dir = tmp_path / f"bad_{index}"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "build.py",
                board,
                *vector_args,
                "--build-dir",
                str(bad_dir),
                "--stop-after",
                "synth",
            ],
        )
        compiled.clear()
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 1
        assert not compiled
        assert not (bad_dir / "work" / record_name).exists()

    # 2. Synthesize with FROST_VECTOR_DOT4=0 (pair unset): Tcl omits pair and records DOT4=0.
    fileset = ""
    build_dir = tmp_path / "dot4_off"
    command = ["build.py", board, *vector_args, "--build-dir", str(build_dir)]
    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    monkeypatch.delenv("FROST_DOT_FP_PAIR", raising=False)
    monkeypatch.setattr(sys, "argv", [*command, "--stop-after", "synth"])
    compiled.clear()
    capsys.readouterr()
    fpga_build.main()
    synth_out = capsys.readouterr().out
    assert compiled[0]["FROST_VECTOR_DOT4"] == 0
    assert "FROST_DOT_FP_PAIR" not in compiled[0]
    stamp = build_dir / "work" / record_name
    recorded = json.loads(stamp.read_text())["fp_switches"]
    assert recorded["FROST_VECTOR_DOT4"] == 0
    assert recorded["FROST_DOT_FP_PAIR"] == 0
    expected_banner = (
        "# Vector and floating-point switches: FROST_VECTOR_DOT4=0 FROST_DOT_FP_PAIR=0\n"
        if vlen in (256, 512)
        else "# Vector and floating-point switches: FROST_VECTOR_DOT4=0\n"
    )
    assert expected_banner in synth_out

    # 3. Same-env resume succeeds cleanly.
    resume = [*command, "--start-at", "opt", "--stop-after", "opt"]
    monkeypatch.setattr(sys, "argv", resume)
    steps.clear()
    fpga_build.main()
    assert steps == ["opt"]

    # 4. Mismatched DOT4=1 + pair=0 (same pair=0, different DOT4 hardware) is rejected.
    monkeypatch.setenv("FROST_VECTOR_DOT4", "1")
    monkeypatch.setenv("FROST_DOT_FP_PAIR", "0")
    steps.clear()
    capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == (1 if board == "x3" else 2)
    captured = capsys.readouterr()
    assert (
        "the checkpoint was built with FROST_VECTOR_DOT4=0 (this run selects 1)"
        in captured.out + captured.err
    )
    assert not steps

    # 5. Default env (DOT4 unset -> 1, pair unset) is also rejected.
    monkeypatch.delenv("FROST_VECTOR_DOT4", raising=False)
    monkeypatch.delenv("FROST_DOT_FP_PAIR", raising=False)
    steps.clear()
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == (1 if board == "x3" else 2)
    assert not steps

    # 6. Legacy checkpoints predating the FROST_VECTOR_DOT4 key default to DOT4=1 on resume.
    legacy_dir = tmp_path / "legacy_dot4"
    legacy_cmd = ["build.py", board, *vector_args, "--build-dir", str(legacy_dir)]
    monkeypatch.setattr(sys, "argv", [*legacy_cmd, "--stop-after", "synth"])
    fpga_build.main()
    legacy_stamp = legacy_dir / "work" / record_name
    legacy_cfg = json.loads(legacy_stamp.read_text())
    del legacy_cfg["fp_switches"]["FROST_VECTOR_DOT4"]
    legacy_stamp.write_text(json.dumps(legacy_cfg))
    _qualify_chain(legacy_dir / "work", board, "synth")

    legacy_resume = [*legacy_cmd, "--start-at", "opt", "--stop-after", "opt"]
    monkeypatch.setattr(sys, "argv", legacy_resume)
    steps.clear()
    fpga_build.main()
    assert steps == ["opt"]

    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    steps.clear()
    capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == (1 if board == "x3" else 2)
    captured = capsys.readouterr()
    assert (
        "the checkpoint was built with FROST_VECTOR_DOT4=1 (this run selects 0)"
        in captured.out + captured.err
    )
    assert not steps


@pytest.mark.parametrize("value", ["", "2", "01", " 1", "true"])
@pytest.mark.parametrize("name", fpga_build.FP_SWITCHES)
def test_fp_switch_values_are_zero_or_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
) -> None:
    """build.py refuses what synthesis refuses, before it moves the last image."""
    assert _synthesis_fp_defines(tmp_path, {name: value}).returncode != 0
    image = tmp_path / "work/x3_frost.bit"
    image.parent.mkdir()
    image.write_bytes(b"previous image")
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--build-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert f"{name} must be 0 or 1, not {value!r}" in capsys.readouterr().err
    assert image.read_bytes() == b"previous image"


def test_fp_switch_defaults_match_the_rtl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defaults are the packages' own, and an unread switch cannot be selected."""
    cpu = REPO_ROOT / "hw/rtl/cpu_and_mem/cpu"
    packages = "".join(
        (cpu / name).read_text() for name in ("riscv_pkg.sv", "vector/vec_pkg.sv")
    )
    for name, default in fpga_build.FP_SWITCHES.items():
        branch = re.search(
            rf"`ifdef {name}\n(?:(?!`endif).)*`else\n(.*)\n", packages, re.S
        )
        opposite = fpga_build.FP_SWITCHES | {name: 1 - default}
        if branch is None:
            with pytest.raises(ValueError, match=f"{name}={1 - default} has no effect"):
                fpga_build.require_rtl_reads_fp_switches(opposite)
            continue
        default_line = branch[1].splitlines()[0]
        if name == "FROST_VECTOR_BF16_ROLLING" and re.search(
            r"= VectorZvfbfmin \? 1 : 0;$", default_line
        ):
            assert default == fpga_build.FP_SWITCHES["FROST_VECTOR_ZVFBFMIN"], name
        else:
            assert re.search(rf"= (?:1'b)?{default};$", default_line), name
        fpga_build.require_rtl_reads_fp_switches(opposite)

    # The same rule in a checkout whose packages read only one of the switches.
    rtl = tmp_path / "hw/rtl/cpu_and_mem/cpu"
    (rtl / "vector").mkdir(parents=True)
    (rtl / "riscv_pkg.sv").write_text("`ifdef FROST_ZFBFMIN\n`endif\n")
    vector_package = rtl / "vector/vec_pkg.sv"
    vector_package.write_text(
        "/* Example from a newer package:\n`ifdef FROST_DOT_FP_PAIR\n`endif\n*/\n"
    )
    monkeypatch.setattr(fpga_build, "BOARD_DESIGN_DIR", tmp_path / "fpga/build")
    fpga_build.require_rtl_reads_fp_switches(fpga_build.FP_SWITCHES)
    fpga_build.require_rtl_reads_fp_switches(
        fpga_build.FP_SWITCHES | {"FROST_ZFBFMIN": 0}
    )
    with pytest.raises(ValueError, match="FROST_DOT_FP_PAIR=0 has no effect"):
        fpga_build.require_rtl_reads_fp_switches(
            fpga_build.FP_SWITCHES | {"FROST_DOT_FP_PAIR": 0}
        )
    with vector_package.open("a") as source:
        source.write("/* preceding comment\n*/ `ifdef FROST_DOT_FP_PAIR\n`endif\n")
    fpga_build.require_rtl_reads_fp_switches(
        fpga_build.FP_SWITCHES | {"FROST_DOT_FP_PAIR": 0}
    )


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize("name", fpga_build.FP_SWITCHES)
def test_checkpoint_records_what_synthesis_compiled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    name: str,
) -> None:
    """A fileset definition cannot make synthesis differ from the record."""
    default = fpga_build.FP_SWITCHES[name]
    other = 1 - default
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    monkeypatch.setattr(fpga_build, "require_rtl_reads_fp_switches", lambda _s: None)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    fileset = ""
    compiled: list[dict[str, int]] = []
    steps: list[str] = []

    def run_vivado(command: list[str], work: Path) -> int:
        step = command[command.index("-tclargs") + 2]
        steps.append(step)
        if step == "synth":
            environment = {
                key: os.environ[key]
                for key in (*fpga_build.FP_SWITCHES, "FROST_VECTOR", "FROST_VLEN")
                if key in os.environ
            }
            result = _synthesis_fp_defines(tmp_path, environment, fileset, board=board)
            if result.returncode:
                return result.returncode
            compiled.append(_defined_switches(result))
        prefix = fpga_build.STEP_REPORT_PREFIX[step]
        (work / f"{prefix}.dcp").write_text(prefix)
        _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run_vivado)
    record = (
        fpga_build.X3_NETLIST_CONFIG_NAME
        if board == "x3"
        else fpga_build.VCU118_NETLIST_CONFIG_NAME
    )
    # The environment value, the fileset value, and the value that synthesis
    # compiles, or None where it must stop.
    cases = [
        (None, default, default),
        (None, other, None),
        (default, other, None),
        (other, default, None),
        (other, other, other),
    ]
    for index, (requested, present, expected) in enumerate(cases):
        if requested is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(requested))
        fileset = f"{name}={present}"
        work = tmp_path / str(index) / "work"
        command = ["build.py", board, "--build-dir", str(work.parent)]
        if board == "vcu118":
            command.append("--vector")
        monkeypatch.setattr(sys, "argv", [*command, "--stop-after", "synth"])
        compiled.clear()
        if expected is None:
            with pytest.raises(SystemExit) as stopped:
                fpga_build.main()
            assert stopped.value.code == 1
            assert not compiled
            assert not (work / record).exists()
            assert not (work / "post_synth.dcp").exists()
            continue
        fpga_build.main()
        assert compiled[0][name] == expected
        recorded_switches = json.loads((work / record).read_text())["fp_switches"]
        if name == "FROST_VECTOR_DOT4" and expected == 0:
            assert "FROST_DOT_FP_PAIR" not in compiled[0]
            assert recorded_switches == (compiled[0] | {"FROST_DOT_FP_PAIR": 0})
        else:
            assert recorded_switches == compiled[0]

        # A resume continues only with the compiled value.
        resume = [*command, "--start-at", "opt", "--stop-after", "opt"]
        monkeypatch.setattr(sys, "argv", resume)
        monkeypatch.setenv(name, str(expected))
        steps.clear()
        fpga_build.main()
        assert steps == ["opt"]
        monkeypatch.setenv(name, str(1 - expected))
        steps.clear()
        capsys.readouterr()
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == (1 if board == "x3" else 2)
        captured = capsys.readouterr()
        assert (
            f"the checkpoint was built with {name}={expected} "
            in captured.out + captured.err
        )
        assert not steps


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize("name", fpga_build.FP_SWITCHES)
def test_resume_needs_the_synthesized_fp_switches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    name: str,
) -> None:
    """A checkpoint continues only with the value each switch had at synthesis."""
    # Exercise both settings of each matrix switch on supported hardware.
    target_vector = board == "x3" or name.startswith("FROST_VECTOR_ZVVM_")
    target_defaults = fpga_build.selected_fp_switches(
        {}, vector=target_vector, vlen=256
    )
    default = target_defaults[name]
    other = 1 - default
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    # The dot-product pair can be selected only on RTL that has it.
    monkeypatch.setattr(fpga_build, "require_rtl_reads_fp_switches", lambda _s: None)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    steps: list[str] = []

    def run_vivado(command: list[str], work: Path) -> int:
        step = command[command.index("-tclargs") + 2]
        steps.append(step)
        prefix = fpga_build.STEP_REPORT_PREFIX[step]
        (work / f"{prefix}.dcp").write_text(prefix)
        _write_stage_utilization(work, prefix, 42)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run_vivado)
    command = ["build.py", board, "--build-dir", str(tmp_path)]
    if board == "vcu118" and target_vector:
        command.append("--vector")
    resume = [*command, "--start-at", "opt", "--stop-after", "opt"]
    stamp = (
        tmp_path
        / "work"
        / (
            fpga_build.X3_NETLIST_CONFIG_NAME
            if board == "x3"
            else fpga_build.VCU118_NETLIST_CONFIG_NAME
        )
    )
    for synthesized in (default, other):
        monkeypatch.setenv(name, str(synthesized))
        monkeypatch.setattr(sys, "argv", [*command, "--stop-after", "synth"])
        fpga_build.main()
        selected = fpga_build.selected_fp_switches(
            {name: str(synthesized)}, vector=target_vector, vlen=256
        )
        assert json.loads(stamp.read_text())["fp_switches"] == selected
        changed = " ".join(
            f"{key}={val}"
            for key, val in selected.items()
            if val != target_defaults[key]
        )
        banner = f"# Vector and floating-point switches: {changed}\n"
        assert (banner in capsys.readouterr().out) == bool(changed)

        original = stamp.read_bytes()
        monkeypatch.setattr(sys, "argv", resume)
        for requested in (str(default), str(other), None):
            if requested is None:
                monkeypatch.delenv(name)
            else:
                monkeypatch.setenv(name, requested)
            effective = default if requested is None else int(requested)
            steps.clear()
            if effective == synthesized:
                fpga_build.main()
                assert steps == ["opt"]
            else:
                with pytest.raises(SystemExit) as stopped:
                    fpga_build.main()
                assert stopped.value.code == (1 if board == "x3" else 2)
                captured = capsys.readouterr()
                assert (
                    f"the checkpoint was built with {name}={synthesized} "
                    f"(this run selects {effective})"
                ) in captured.out + captured.err
                assert not steps
            assert stamp.read_bytes() == original


@pytest.mark.parametrize("stage", ["opt", None], ids=["stage", "final-image"])
@pytest.mark.parametrize(
    "recorded, diagnostic",
    [
        (
            None,
            "the checkpoint does not record its vector and floating-point switches",
        ),
        (
            {"FROST_VEC_FP_ROLLING": 0},
            "fp_switches record must give an integer for each of FROST_VEC_FP_ROLLING",
        ),
        (
            {**fpga_build.FP_SWITCHES, "FROST_LATER_SWITCH": 0},
            "fp_switches record must give an integer",
        ),
        (
            {**fpga_build.FP_SWITCHES, "FROST_ZFBFMIN": False},
            "fp_switches record must give an integer",
        ),
        ([], "fp_switches record must give an integer"),
        (
            {**fpga_build.FP_SWITCHES, "FROST_VECTOR_ZVFH": 0, "FROST_ZFBFMIN": 0},
            "built with FROST_ZFBFMIN=0 (this run selects 1), "
            "FROST_VECTOR_ZVFH=0 (this run selects 1)",
        ),
    ],
    ids=["unrecorded", "partial", "unknown", "boolean", "list", "different"],
)
def test_x3_resume_rejects_unknown_fp_switches(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str | None,
    recorded: Any,
    diagnostic: str,
) -> None:
    """A record that does not show the same hardware stops before Vivado starts."""
    work = x3_final_resume
    stamp = work / fpga_build.X3_NETLIST_CONFIG_NAME
    record = json.loads(stamp.read_text())
    del record["fp_switches"]
    if recorded is not None:
        record["fp_switches"] = recorded
    stamp.write_text(json.dumps(record))
    # The stage records match this checkpoint, so only the switches reject it.
    _qualify_chain(work, "x3", "place")
    if stage:
        monkeypatch.setattr(sys, "argv", [*sys.argv[:-1], stage])
    _assert_resume_rejection_preserves_files(
        work, published_x3_image, diagnostic, monkeypatch, capsys
    )
    assert not fpga_build.is_reference_x3_netlist(work)


def test_vcu118_default_build_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check the default VCU118 build inputs and scalar selection."""
    import hashlib

    # Exact SHA-256 digests of the default VCU118 XDC and DTS.
    assert (
        hashlib.sha256(
            (REPO_ROOT / "boards/vcu118/constr/vcu118.xdc").read_bytes()
        ).hexdigest()
        == "189d5e96cd9b8bdad6b129be2c2e59740e1e1acc6d893836fd1b32cfa9098576"
    )
    assert (
        hashlib.sha256(
            (REPO_ROOT / "boards/vcu118/dts/frost_vcu118.dts").read_bytes()
        ).hexdigest()
        == "38254e788a6db2e1af802ad93d474927ec94b5cb9f8a81ed00df979f2349f43a"
    )
    assert fpga_build.BOARD_CONFIG["vcu118"] == {
        "clock_freq": 200000000,
        "is_ultrascale": True,
        "synth_directive": "AlternateRoutability",
    }

    # RTL top and MMCM default parameters stay scalar and 200 MHz.
    top_sv = (REPO_ROOT / "boards/vcu118/vcu118_frost.sv").read_text()
    assert "parameter int unsigned CPU_CLK_HZ = 200_000_000" in top_sv
    assert "parameter bit MISALIGNED_HW = 1'b1" in top_sv
    assert "parameter bit VECTOR = 1'b0" in top_sv
    assert "parameter bit VECTOR_ADVERTISE = 1'b0" in top_sv
    assert "parameter int unsigned MEMORY_LINK_STAGES = 0" in top_sv
    assert ".MEMORY_LINK_STAGES(MEMORY_LINK_STAGES)" in top_sv

    clock_sv = (REPO_ROOT / "boards/vcu118/vcu118_clock.sv").read_text()
    assert "parameter int unsigned CPU_CLK_HZ = 200_000_000" in clock_sv
    assert re.search(
        r"ClkfboutMult\s*=.*?\(CPU_CLK_HZ\s*==\s*200_000_000\)\s*\?\s*4\.000\b",
        clock_sv,
        re.DOTALL,
    )
    assert re.search(
        r"Clkout0Div\s*=.*?\(CPU_CLK_HZ\s*==\s*200_000_000\)\s*\?\s*6\.000\b",
        clock_sv,
        re.DOTALL,
    )
    assert re.search(
        r"Clkout1Div\s*=.*?\(CPU_CLK_HZ\s*==\s*200_000_000\)\s*\?\s*24\b",
        clock_sv,
        re.DOTALL,
    )

    # Default build.py vcu118 sets FROST_VECTOR=0, compiles bootrom at 200 MHz,
    # and passes zero extra generics or extra XDC files to synthesis.
    monkeypatch.setenv("FROST_VECTOR", "1")
    monkeypatch.setenv("FROST_MEMORY_LINK_STAGES", "2")
    monkeypatch.setenv("FROST_SPLIT_CLUSTER_SLR1", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "vcu118", "--build-dir", str(tmp_path), "--stop-after", "synth"],
    )
    bootrom_calls: list[tuple[int, str]] = []

    def capture_bootrom(
        _root: Path, _output: Path, clock: int, app_name: str = "hello_world"
    ) -> bool:
        bootrom_calls.append((clock, app_name))
        return True

    monkeypatch.setattr(fpga_build, "compile_hello_world", capture_bootrom)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    synth_env: dict[str, str] = {}

    def capture_synth(*args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        for key in (
            "FROST_VECTOR",
            "FROST_MISALIGNED_HW",
            "FROST_PERF_COUNTERS",
            "FROST_DDR_CAPACITY_LOG2_BYTES",
            "FROST_MEMORY_LINK_STAGES",
            "FROST_SPLIT_CLUSTER_SLR1",
        ):
            synth_env[key] = os.environ[key]
        return True, 0.0, "post_synth"

    monkeypatch.setattr(fpga_build, "run_step", capture_synth)
    fpga_build.main()
    assert bootrom_calls == [(200_000_000, "bootrom")]
    assert synth_env == {
        "FROST_VECTOR": "0",
        "FROST_MISALIGNED_HW": "1",
        "FROST_PERF_COUNTERS": "0",
        "FROST_DDR_CAPACITY_LOG2_BYTES": "31",
        "FROST_MEMORY_LINK_STAGES": "0",
        "FROST_SPLIT_CLUSTER_SLR1": "0",
    }


def test_read_log_tail_streams_appended_text_and_survives_truncation(
    tmp_path: Path,
) -> None:
    """The single-job stream reads only what Vivado appended since last time."""
    log = tmp_path / "build_step_stdout.log"
    assert fpga_build.read_log_tail(log, 0) == ("", 0)
    log.write_text("route_design\n")
    text, offset = fpga_build.read_log_tail(log, 0)
    assert text == "route_design\n"
    assert offset == len("route_design\n")
    assert fpga_build.read_log_tail(log, offset) == ("", offset)
    with log.open("a") as handle:
        handle.write("Phase 1 Build RT Design\n")
    text, offset = fpga_build.read_log_tail(log, offset)
    assert text == "Phase 1 Build RT Design\n"
    log.write_text("new\n")  # truncated: restart from the beginning at once
    assert fpga_build.read_log_tail(log, offset) == ("new\n", 4)
    log.write_bytes(b"new\nbad \xff byte\n")
    text, _ = fpga_build.read_log_tail(log, 4)
    assert "bad" in text and "byte" in text


def test_debug_ila_reaches_synthesis_and_the_bitstream_step() -> None:
    """--debug-ila defines the mirrors, inserts one ILA, and writes the probes."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "proc frost_insert_fetch_ila" in tcl
    assert "lappend current_verilog_defines FROST_DEBUG_FETCH_ILA" in tcl
    assert "frost_insert_fetch_ila main_clock" in tcl
    # Project-mode synthesis cannot implement the core; the opt step does.
    proc_body = tcl.split("proc frost_insert_fetch_ila")[1].split(
        "proc split_env_list"
    )[0]
    assert not any(
        line.strip().startswith("implement_debug_core")
        for line in proc_body.splitlines()
    )
    opt_step = tcl.split('$step eq "opt"')[1].split("write_checkpoint")[0]
    assert "implement_debug_core" in opt_step
    assert "write_debug_probes -force $work_directory/${board_name}_frost.ltx" in tcl
    for path in (
        "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv",
        "hw/rtl/cpu_and_mem/fetch_provider.sv",
        "hw/rtl/cpu_and_mem/cpu/mmu/immu.sv",
        "hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.sv",
        "hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv",
    ):
        text = (REPO_ROOT / path).read_text()
        assert "`ifdef FROST_DEBUG_FETCH_ILA" in text
        assert '(* mark_debug = "true" *)' in text
    assert (
        "dbg_ila_if_pd_fetch_fault;"
        in (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv").read_text()
    )


def test_ila_capture_trigger_value_masks_the_page_number() -> None:
    """The PC probe carries 16 bits; the trigger compares the page offset only."""
    spec = importlib.util.spec_from_file_location(
        "frost_capture_fetch_ila_test",
        REPO_ROOT / "fpga" / "debug" / "capture_fetch_ila.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.pc_trigger_value("5e4") == "eq16'hX5E4"
    assert module.pc_trigger_value("000") == "eq16'hX000"
    with pytest.raises(ValueError):
        module.pc_trigger_value("15e4")
    hook = module.arm_hook_tcl(Path("/w/x3_frost.ltx"), "eq16'hX5E4", 3072)
    assert "fetch_ila_procs.tcl" in hook
    assert "frost_ila_attach {/w/x3_frost.ltx}" in hook
    assert (
        "frost_ila_arm $frost_ila {*dbg_ila_if_pd_fetch_fault} {*dbg_ila_if_pd_pc*} {eq16'hX5E4} 3072"
        in hook
    )
    collect = module.collect_hook_tcl(Path("/w/fetch_ila.csv"), 3)
    assert "frost_ila_wait_and_collect $frost_ila {/w/fetch_ila.csv} 3" in collect
    loader = (REPO_ROOT / "fpga/load_software/load_software.tcl").read_text()
    assert "FROST_ILA_ARM_HOOK" in loader
    # The collect hook runs after the load sentinel so the regression's UART
    # capture starts on time, in the same session that armed the core.
    assert loader.index("FROST_LOAD_COMPLETE") < loader.index("FROST_ILA_COLLECT_HOOK")
    procs = (REPO_ROOT / "fpga/debug/fetch_ila_procs.tcl").read_text()
    for proc in ("frost_ila_attach", "frost_ila_arm", "frost_ila_wait_and_collect"):
        assert f"proc {proc} " in procs


def _run_as_popen(run: Any) -> Any:
    """Adapt a fake ``subprocess.run`` body to the Popen call of run_vivado_step."""

    def popen(command: list[str], **kwargs: Any) -> Any:
        kwargs.pop("start_new_session", None)
        returncode = run(command, **kwargs).returncode
        return SimpleNamespace(
            wait=lambda timeout=None: returncode,
            terminate=lambda: None,
            kill=lambda: None,
        )

    return popen


def _fake_vivado_run(monkeypatch: pytest.MonkeyPatch, run: Any) -> None:
    """Run each single Vivado step through ``run`` instead of a real process."""
    monkeypatch.setattr(fpga_build.subprocess, "Popen", _run_as_popen(run))


class _ScheduledVivado:
    """Fake Vivado process; the first job runs longest, exposing any batch barrier."""

    def __init__(self, fleet: "_VivadoFleet", index: int, stdout: Any) -> None:
        self.fleet = fleet
        self.index = index
        self.pid = 10000 + index
        self.stdout = stdout
        self.started = fleet.tick
        self.finish = fleet.tick + (4 if index == 0 else 1)
        if index in fleet.ignore_sigterm:
            self.finish = fleet.tick + 1000
        self.returncode: int | None = None
        self.reaped = False

    def poll(self) -> int | None:
        if self.returncode is None and self.fleet.tick >= self.finish:
            self.returncode = 1 if self.index in self.fleet.exit_failures else 0
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        result = self.poll()
        if result is None:
            raise fpga_build.subprocess.TimeoutExpired("unused-vivado", timeout)
        self.reaped = True
        return result


class _VivadoFleet:
    """Record actual overlap and make simulated jobs finish without sleeping."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
        self.cap = cap
        self.tick = 0
        self.max_active = 0
        self.attempts: list[Path] = []
        self.processes: list[_ScheduledVivado] = []
        self.launch_failures: set[int] = set()
        self.exit_failures: set[int] = set()
        self.ignore_sigterm: set[int] = set()
        self.signals: list[tuple[int, int]] = []
        self.handles: list[Any] = []
        self.interrupt = False
        monkeypatch.setattr(fpga_build.subprocess, "Popen", self.popen)
        monkeypatch.setattr(fpga_build.time, "sleep", self.sleep)
        monkeypatch.setattr(fpga_build.time, "monotonic", lambda: float(self.tick))
        monkeypatch.setattr(fpga_build.os, "killpg", self.killpg)

    def popen(self, command: list[str], **kwargs: Any) -> _ScheduledVivado:
        assert kwargs["start_new_session"] is True
        work_dir: Path = kwargs["cwd"]
        index = len(self.attempts)
        self.attempts.append(work_dir)
        self.handles.append(kwargs["stdout"])
        if index in self.launch_failures:
            raise OSError("synthetic launch failure")
        process = _ScheduledVivado(self, index, kwargs["stdout"])
        self.processes.append(process)
        active = sum(p.poll() is None for p in self.processes)
        self.max_active = max(self.max_active, active)
        assert active <= self.cap, "the build exceeded its Vivado job limit"
        step = command[command.index("-tclargs") + 2]
        prefix = "quick_route" if step == "quick_route" else f"post_{step}"
        (work_dir / f"{prefix}.dcp").write_text(work_dir.name)
        margin = round((-0.1 if step == "place" else -1.0) + index / 100.0, 3)
        _write_stage_utilization(work_dir, prefix, 42)
        (work_dir / f"{prefix}_timing.rpt").write_text(
            _timing_text(f"{margin:.3f} -1.000 1")
        )
        if step == "place":
            _write_place_gate(work_dir, margin)
        elif step == "quick_route":
            _write_probe_outputs(work_dir, "quick_route", margin)
        (work_dir / "vivado.log").write_text("synthetic Vivado output\n")
        return process

    def sleep(self, _seconds: float) -> None:
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt
        self.tick += 1
        assert self.tick < 100, "the sweep stopped making progress"

    def killpg(self, pid: int, signum: int) -> None:
        self.signals.append((pid, signum))
        for process in self.processes:
            if process.pid == pid:
                if (
                    process.index in self.ignore_sigterm
                    and signum == fpga_build.signal.SIGTERM
                ):
                    return
                process.returncode = -signum
                return
        raise ProcessLookupError(pid)


def _sweep_input(script_dir: Path, step: str) -> Path:
    """Create a checkpoint and the evidence required to resume the given step."""
    work_dir = script_dir / "x3/work"
    work_dir.mkdir(parents=True)
    (work_dir / fpga_build.STEP_REQUIRES_CHECKPOINT[step]).write_text("input\n")
    (work_dir / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(
        json.dumps(
            {
                "schema": fpga_build.X3_NETLIST_SCHEMA,
                "vector_fp_lanes": 4,
                "cpu_base_clock_hz": 322265625,
                "cpu_clock_div": 1,
                "ddr_capacity_log2_bytes": 30,
                "fp_switches": fpga_build.FP_SWITCHES,
                "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
            }
        )
    )
    if fpga_build.STEPS.index(step) > fpga_build.STEPS.index("place"):
        (work_dir / "post_place.dcp").write_text("qualified placement\n")
        _write_place_gate(work_dir, bind=True)
        for previous_stage in fpga_build.STEPS[
            fpga_build.STEPS.index("place") + 1 : fpga_build.STEPS.index(step)
        ]:
            _write_qualified_descendant(work_dir, previous_stage)
    _qualify_chain(
        work_dir, "x3", fpga_build.STEPS[min(2, fpga_build.STEPS.index(step) - 1)]
    )
    if step == "place":
        prefix = fpga_build.STEP_REPORT_PREFIX["opt"]
        (work_dir / f"{prefix}_timing.rpt").write_text(_timing_text("0.000 0.000 0"))
    return work_dir


@pytest.mark.parametrize("max_jobs", (None, 1, 2))
@pytest.mark.parametrize("step", ("place", "route", "second_route"))
def test_sweep_limits_overlap_and_replenishes_without_a_batch_barrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    max_jobs: int | None,
    step: str,
) -> None:
    """Every candidate competes; a slow first job cannot stall all other slots."""
    cap = 12 if max_jobs is None else max_jobs
    fleet = _VivadoFleet(monkeypatch, cap)
    main_work = _sweep_input(tmp_path, step)
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    if step == "place":
        select_place = fpga_build.select_x3_place_best_run

        def select_with_cap(
            script_dir: Path, runs: list[Any], vivado_path: str, max_jobs: int = 12
        ) -> Any:
            assert max_jobs == cap
            return select_place(script_dir, runs, vivado_path, max_jobs=max_jobs)

        monkeypatch.setattr(fpga_build, "select_x3_place_best_run", select_with_cap)
    directives = [f"Candidate{index}" for index in range(15)]
    options = {} if max_jobs is None else {"max_jobs": max_jobs}
    result = fpga_build.run_x3_step_directive_sweep(
        tmp_path, step, directives, "test", "unused-vivado", keep_temps=True, **options
    )
    assert result == (True, 0.04 if step == "place" else -0.86, f"post_{step}")
    assert [path.name for path in fleet.attempts] == [
        f"work_{step}_{directive}" for directive in directives
    ]
    assert fleet.max_active == cap
    if cap > 1:
        assert fleet.processes[cap].started < fleet.processes[0].finish
    assert (main_work / f"post_{step}.dcp").read_text() == fleet.attempts[-1].name
    if step != "place":
        assert (
            fpga_build.capture_x3_input_lineage(main_work, f"post_{step}.dcp")
            is not None
        )
    assert all(handle.closed for handle in fleet.handles)
    assert all(process.poll() == 0 for process in fleet.processes)


def test_sweep_failures_release_slots_and_preserve_failed_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed launch and a nonzero exit neither deadlock nor win the sweep."""
    fleet = _VivadoFleet(monkeypatch, 2)
    fleet.launch_failures = {1}
    fleet.exit_failures = {4}
    main_work = _sweep_input(tmp_path, "route")
    result = fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "route",
        [f"Candidate{index}" for index in range(5)],
        "router",
        "unused-vivado",
        max_jobs=2,
    )
    assert result == (True, -0.97, "post_route")
    assert len(fleet.attempts) == 5
    assert (main_work / "post_route.dcp").read_text() == fleet.attempts[3].name
    assert [path.exists() for path in fleet.attempts] == [
        False,
        True,
        False,
        False,
        True,
    ]
    assert all(handle.closed for handle in fleet.handles)


def test_sweep_interrupt_terminates_active_groups_without_launching_queued_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C leaves queued candidates untouched and closes both active logs."""
    fleet = _VivadoFleet(monkeypatch, 2)
    fleet.interrupt = True
    main_work = _sweep_input(tmp_path, "route")
    with pytest.raises(SystemExit) as interrupted:
        fpga_build.run_x3_step_directive_sweep(
            tmp_path,
            "route",
            [f"Candidate{index}" for index in range(5)],
            "router",
            "unused-vivado",
            max_jobs=2,
        )
    assert interrupted.value.code == 130
    assert len(fleet.attempts) == 2
    assert fleet.signals == [
        (process.pid, fpga_build.signal.SIGTERM) for process in fleet.processes
    ]
    assert all(handle.closed for handle in fleet.handles)
    assert all(process.poll() is not None for process in fleet.processes)
    assert not (main_work / "post_route.dcp").exists()
    assert not (tmp_path / "x3/work_route_Candidate2").exists()


def _quick_route_candidates(script_dir: Path, count: int = 15) -> list[Any]:
    """Make complete placement seeds for the real quick-route scheduler."""
    candidates = []
    for index in range(count):
        work_dir = script_dir / f"work_place_Candidate{index}"
        work_dir.mkdir()
        (work_dir / "post_place.dcp").write_text(f"placement {index}\n")
        wns = round(-0.1 + index / 100.0, 3)
        _write_place_gate(work_dir, wns, bind=True, probe_input=True)
        candidates.append(
            fpga_build.DirectiveSweepRun(
                directive=f"Candidate{index}",
                label=f"Candidate{index}",
                work_dir=work_dir,
                stdout_path=work_dir / "build_step_stdout.log",
                returncode=0,
                wns=wns,
            )
        )
    return candidates


@pytest.mark.parametrize("max_jobs", (None, 1, 2))
def test_quick_route_probes_share_the_job_cap_and_replenish_free_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_jobs: int | None
) -> None:
    """Quick-routing all selected seeds cannot bypass the placement job cap."""
    cap = 12 if max_jobs is None else max_jobs
    fleet = _VivadoFleet(monkeypatch, cap)
    candidates = _quick_route_candidates(tmp_path)
    options = {} if max_jobs is None else {"max_jobs": max_jobs}
    fpga_build.run_x3_place_quick_route_probes(
        tmp_path, candidates, "unused-vivado", **options
    )
    assert fleet.max_active == cap
    assert fleet.attempts == [run.work_dir for run in candidates]
    if cap > 1:
        assert fleet.processes[cap].started < fleet.processes[0].finish
    assert [run.quick_route_returncode for run in candidates] == [0] * len(candidates)
    assert all(run.quick_route_wns is not None for run in candidates)
    assert all(handle.closed for handle in fleet.handles)
    assert [(run.work_dir / "post_place.dcp").read_text() for run in candidates] == [
        f"placement {index}\n" for index in range(len(candidates))
    ]


def test_quick_route_missing_input_and_failures_do_not_consume_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipped, unlaunchable, and failed probes leave later seeds runnable."""
    fleet = _VivadoFleet(monkeypatch, 2)
    fleet.launch_failures = {1}
    fleet.exit_failures = {2}
    candidates = _quick_route_candidates(tmp_path, 5)
    (candidates[0].work_dir / "post_place.dcp").unlink()
    fpga_build.run_x3_place_quick_route_probes(
        tmp_path, candidates, "unused-vivado", max_jobs=2
    )
    assert fleet.attempts == [run.work_dir for run in candidates[1:]]
    assert [run.quick_route_returncode for run in candidates] == [-1, 0, -1, 1, 0]
    assert [run.quick_route_wns is not None for run in candidates] == [
        False,
        True,
        False,
        False,
        True,
    ]
    assert all(handle.closed for handle in fleet.handles)


@pytest.mark.parametrize("stubborn_worker", (False, True))
def test_quick_route_interrupt_terminates_active_groups_and_leaves_queue_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stubborn_worker: bool
) -> None:
    """A quick-route interrupt cannot leave processes or start queued probes."""
    fleet = _VivadoFleet(monkeypatch, 2)
    fleet.interrupt = True
    if stubborn_worker:
        fleet.ignore_sigterm = {0}
    candidates = _quick_route_candidates(tmp_path, 5)
    for index, run in enumerate(candidates):
        run.elapsed_s = 31.0 + index
    placement_metrics = [(run.returncode, run.elapsed_s) for run in candidates]
    with pytest.raises(SystemExit) as interrupted:
        fpga_build.run_x3_place_quick_route_probes(
            tmp_path, candidates, "unused-vivado", max_jobs=2
        )
    assert interrupted.value.code == 130
    assert len(fleet.attempts) == 2
    expected_signals = [
        (process.pid, fpga_build.signal.SIGTERM) for process in fleet.processes
    ]
    if stubborn_worker:
        expected_signals.append((fleet.processes[0].pid, fpga_build.signal.SIGKILL))
    assert fleet.signals == expected_signals
    assert all(handle.closed for handle in fleet.handles)
    assert all(process.poll() is not None for process in fleet.processes)
    assert all(process.reaped for process in fleet.processes)
    assert all(run.quick_route_returncode is None for run in candidates[2:])
    assert [(run.returncode, run.elapsed_s) for run in candidates] == placement_metrics


def test_placement_selection_forwards_job_limit_to_quick_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selection stage preserves the caller's cap while scoring seeds."""
    candidates = _quick_route_candidates(tmp_path, 3)
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    received: list[int] = []

    def score_probes(
        _script_dir: Path, runs: list[Any], _vivado_path: str, max_jobs: int
    ) -> None:
        received.append(max_jobs)
        for index, run in enumerate(runs):
            run.quick_route_returncode = 0
            run.quick_route_wns = float(index)

    monkeypatch.setattr(fpga_build, "run_x3_place_quick_route_probes", score_probes)
    winner = fpga_build.select_x3_place_best_run(
        tmp_path, candidates, "unused-vivado", max_jobs=1
    )
    assert received == [1]
    assert winner is candidates[0]


@pytest.mark.parametrize("step", ("place", "route", "second_route"))
@pytest.mark.parametrize(
    "options, expected", (([], 12), (["--jobs", "2"], 2), (["-j", "1"], 1))
)
def test_build_cli_forwards_job_limit_to_every_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    options: list[str],
    expected: int,
) -> None:
    """The default, long flag, and short flag all reach each native sweep."""
    _sweep_input(tmp_path, step)
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--start-at",
            step,
            "--stop-after",
            step,
            *options,
            *(["--num-uncertainties", "1"] if step == "place" else []),
        ],
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    received: list[int] = []

    def finish_sweep(*_args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        received.append(kwargs["max_jobs"])
        return True, -1.0, f"post_{step}"

    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", finish_sweep)
    monkeypatch.setattr(
        timing_util_summary, "update_readme_utilization", lambda *_args: False
    )
    fpga_build.main()
    assert received == [expected]


@pytest.mark.parametrize("jobs", ("0", "-1", "1.5", "unlimited"))
def test_build_cli_rejects_invalid_job_limits_before_starting_work(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], jobs: str
) -> None:
    """A malformed limit must fail argument parsing, before any tool launch."""
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--jobs", jobs])
    monkeypatch.setattr(
        fpga_build,
        "compile_hello_world",
        lambda *_args: pytest.fail("invalid --jobs started a software build"),
    )
    with pytest.raises(SystemExit) as rejected:
        fpga_build.main()
    assert rejected.value.code == 2
    assert "--jobs" in capsys.readouterr().err


def test_build_help_quotes_the_defaults_the_build_uses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The help's job limit, post-place gate, veto level and probe count follow the code."""
    monkeypatch.setattr(fpga_build, "DEFAULT_MAX_JOBS", 7)
    monkeypatch.setattr(fpga_build, "X3_POST_PLACE_GATE_NS", Decimal("-0.321"))
    monkeypatch.setattr(fpga_build, "X3_PLACE_CONGESTION_VETO_LEVEL_DEFAULT", 4)
    monkeypatch.setattr(fpga_build, "X3_PLACE_QUICK_ROUTE_COUNT_DEFAULT", 2)
    monkeypatch.setattr(sys, "argv", ["build.py", "--help"])
    with pytest.raises(SystemExit):
        fpga_build.main()
    text = capsys.readouterr().out
    assert "processes per build (default 7)." in text
    assert "-0.321 ns" in text and "-0.201" not in text
    assert "FROST_PLACE_CONGESTION_VETO_LEVEL (default 4)" in text
    assert "(default 2) quick-routes" in text


@pytest.mark.parametrize("max_jobs", (0, -1))
def test_sweep_apis_reject_nonpositive_limits_before_creating_work(
    tmp_path: Path, max_jobs: int
) -> None:
    """Programmatic callers cannot request a queue that will never advance."""
    with pytest.raises(ValueError, match="positive"):
        fpga_build.run_x3_step_directive_sweep(
            tmp_path, "route", ["Explore"], "router", "unused-vivado", max_jobs=max_jobs
        )
    with pytest.raises(ValueError, match="positive"):
        fpga_build.run_x3_place_quick_route_probes(
            tmp_path, [], "unused-vivado", max_jobs=max_jobs
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "wns,passed,valid",
    (
        (-0.201, True, True),
        (-0.202, False, True),
        (-0.201, False, False),
        (-0.202, True, False),
    ),
)
def test_native_gate_matches_the_printed_boundary(
    tmp_path: Path, wns: float, passed: bool, valid: bool
) -> None:
    """A PASS prints -0.201 or better and a FAIL -0.202 or worse; a mix is invalid."""
    _write_place_gate(tmp_path, wns, passed=passed)
    gate = tmp_path / "post_place_gate.txt"
    if valid:
        assert fpga_build.read_x3_place_gate(gate, wns).passed is passed
    else:
        with pytest.raises(ValueError, match="contradicts"):
            fpga_build.read_x3_place_gate(gate, wns)
    assert fpga_build.x3_place_gate_passes(gate, wns) is (passed and valid)


@pytest.mark.parametrize(
    "old,new",
    (
        ("STATUS=PASS", "STATUS=FAIL"),
        ("STATUS=PASS", "STATUS=UNKNOWN"),
        ("THRESHOLD_NS=-0.201", "THRESHOLD_NS=-0.200"),
        ("CPU_PERIOD_NS=3.103", "CPU_PERIOD_NS=6.205"),
        ("CPU_PERIOD_NS=3.103", "CPU_PERIOD_NS=3.104"),
        ("CPU_PERIOD_NS=3.103", "CPU_PERIOD_NS=NaN"),
        ("USER_SETUP_UNCERTAINTY_NS=0.000", "USER_SETUP_UNCERTAINTY_NS=0.500"),
        ("STRICT_BELOW_GATE_PATHS=0", "STRICT_BELOW_GATE_PATHS=2"),
        ("WORST_SLACK_NS=-0.1", "WORST_SLACK_NS=-0.202"),
        ("WORST_SLACK_NS=-0.1", "WORST_SLACK_NS=Infinity"),
        ("WORST_SLACK_NS=-0.1\n", ""),
        ("STATUS=PASS", "STATUS=PASS\nSTATUS=PASS"),
        ("STATUS=PASS", "STATUS=PASS\nEXTRA=1"),
        ("STATUS=PASS", "STATUS PASS"),
    ),
)
def test_native_gate_rejects_invalid_or_wrong_clock_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    """A malformed gate file fails, as does one for another clock or threshold.

    A gate taken with added uncertainty fails too, and none of these files can be
    bound to the placement.
    """
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    _write_place_gate(tmp_path)
    gate = tmp_path / "post_place_gate.txt"
    gate.write_text(gate.read_text().replace(old, new))
    assert not fpga_build.x3_place_gate_passes(gate)
    (tmp_path / "post_place.dcp").write_bytes(b"placement checkpoint")
    assert not fpga_build.bind_x3_place_gate(tmp_path)
    assert not (tmp_path / "post_place_gate_binding.json").exists()


@pytest.mark.parametrize(
    "divider,period,valid",
    (
        (2, "6.205", True),
        (2, "6.206", True),
        (2, "6.207", False),
        (3, "9.308", True),
        (4, "12.411", True),
        (4, "12.413", False),
    ),
)
def test_gate_checks_actual_divided_cpu_period(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    divider: int,
    period: str,
    valid: bool,
) -> None:
    """A divided clock's reported CPU period may be off by at most 1 ps."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", str(divider))
    _write_place_gate(tmp_path)
    gate = tmp_path / "post_place_gate.txt"
    gate.write_text(
        gate.read_text().replace("CPU_PERIOD_NS=3.103", f"CPU_PERIOD_NS={period}")
    )
    assert fpga_build.x3_place_gate_passes(gate) is valid


@pytest.mark.parametrize("changed", ("checkpoint", "gate", "binding", "unbound"))
@pytest.mark.parametrize("wns", (-0.1, -0.199))
def test_promoted_gate_is_bound_to_exact_checkpoint_and_gate(
    tmp_path: Path,
    changed: str,
    wns: float,
) -> None:
    """Reject changed checkpoints, gate files, or bindings, and missing bindings."""
    checkpoint = tmp_path / "post_place.dcp"
    checkpoint.write_bytes(b"qualified checkpoint")
    _write_place_gate(tmp_path, wns, bind=True)
    assert fpga_build.require_x3_post_place_gate(tmp_path)
    if changed == "checkpoint":
        checkpoint.write_bytes(b"different checkpoint")
    elif changed == "gate":
        with (tmp_path / "post_place_gate.txt").open("a") as stream:
            stream.write("\n")  # Same values, different bytes.
    elif changed == "binding":
        (tmp_path / "post_place_gate_binding.json").write_text("{}")
    else:
        (tmp_path / "post_place_gate_binding.json").unlink()
    assert not fpga_build.require_x3_post_place_gate(tmp_path)
    if changed == "unbound":
        assert not (tmp_path / "post_place_gate_binding.json").exists()


@pytest.mark.parametrize("stage", ("post_synth", "post_opt", "post_place"))
def test_new_checkpoint_promotion_cannot_retain_old_gate(
    tmp_path: Path,
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Promoting a new synth, opt, or place checkpoint deletes the old place gate."""
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (dest / "post_place.dcp").write_bytes(b"old qualified placement")
    _write_place_gate(dest, bind=True)
    (source / f"{stage}.dcp").write_bytes(b"new checkpoint")
    (source / "stale_post_place_gate.txt").write_text("not this checkpoint")
    _write_stage_utilization(source, stage, 42)
    fpga_build.copy_results_to_main_work(source, dest, f"{stage}.dcp", stage)
    assert not (dest / "post_place_gate.txt").exists()
    assert not (dest / "post_place_gate_binding.json").exists()


@pytest.mark.parametrize(
    ("warnings", "routed_wns", "routed_tns", "expected"),
    (
        ((False, False), (-0.1, -0.3), (-4.0, -2.0), 0),
        ((True, False), (-0.1, -0.3), (-4.0, -2.0), 1),
        ((False, True), (-0.3, -0.1), (-4.0, -2.0), 0),
        ((True, True), (-0.1, -0.3), (-4.0, -2.0), 0),
        ((True, True), (-0.1, -0.1), (-4.0, -2.0), 1),
    ),
)
def test_place_defaults_to_route_probes_and_ranks_warning_wns_tns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings: tuple[bool, bool],
    routed_wns: tuple[float, float],
    routed_tns: tuple[float, float],
    expected: int,
) -> None:
    """Warnings lower rank without preventing an all-warning slate from winning."""
    monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT", raising=False)
    candidates = _quick_route_candidates(tmp_path, 2)
    candidates[1].setup_uncertainty_ns = 0.5
    assert fpga_build.directive_sweep_rank_wns(candidates[1]) == -0.09
    assert fpga_build.placement_seed_wns(candidates[1]) == pytest.approx(-0.59)
    received = []

    def probes(_script: Path, runs: list[Any], _vivado: str, **_kwargs: Any) -> None:
        received.extend(runs)
        for run in runs:
            index = candidates.index(run)
            run.quick_route_returncode = 0
            run.quick_route_warning = warnings[index]
            run.quick_route_wns = routed_wns[index]
            run.quick_route_tns = routed_tns[index]

    monkeypatch.setattr(fpga_build, "run_x3_place_quick_route_probes", probes)
    assert (
        fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
        is candidates[expected]
    )
    assert received == [candidates[1], candidates[0]]


def test_explicit_quick_route_only_receives_native_passing_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A better displayed score cannot bypass a missing native gate."""
    candidates = _quick_route_candidates(tmp_path, 3)
    # The best displayed score has no valid native decision and cannot compete.
    (candidates[2].work_dir / "post_place_gate.txt").unlink()
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    received = []

    def probes(_script: Path, runs: list[Any], _vivado: str, **_kwargs: Any) -> None:
        received.extend(runs)
        for run in runs:
            run.quick_route_returncode = 0
            run.quick_route_wns = run.wns

    monkeypatch.setattr(fpga_build, "run_x3_place_quick_route_probes", probes)
    assert (
        fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
        is candidates[1]
    )
    assert received == [candidates[1], candidates[0]]


@pytest.mark.parametrize("sweep", (False, True))
def test_below_threshold_place_cannot_promote_or_start_physopt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sweep: bool,
) -> None:
    """Neither a sweep nor a single worker may qualify a failing placement."""
    fleet = _VivadoFleet(monkeypatch, 1)
    original_popen = fleet.popen

    def failed_place(command: list[str], **kwargs: Any) -> Any:
        if "stdout" not in kwargs:
            return single_step(command, **kwargs)
        process = original_popen(command, **kwargs)
        work_dir = kwargs["cwd"]
        margin = -0.21 if len(fleet.attempts) == 1 else -0.202
        (work_dir / "post_place_timing.rpt").write_text(
            _timing_text(f"{margin} -1.0 1")
        )
        _write_place_gate(work_dir, margin)
        return process

    monkeypatch.setattr(fpga_build.subprocess, "Popen", failed_place)
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    calls = []

    def complete(command: list[str], *, cwd: Path) -> Any:
        step = command[command.index("-tclargs") + 2]
        calls.append(step)
        prefix = fpga_build._TCL_REPORT_PREFIX[step]
        margin = -0.202 if step == "place" else -0.1
        _write_stage_utilization(cwd, prefix, 42)
        (cwd / f"{prefix}.dcp").write_text(cwd.name)
        (cwd / f"{prefix}_timing.rpt").write_text(_timing_text(f"{margin} -1.0 1"))
        if step == "place":
            _write_place_gate(cwd, margin)
        return SimpleNamespace(returncode=0)

    single_step = _run_as_popen(complete)
    main_work = _sweep_input(tmp_path, "place")
    if sweep:
        result = fpga_build.run_x3_step_directive_sweep(
            tmp_path,
            "place",
            ["First", "Better"],
            "placer",
            "unused",
            max_jobs=1,
        )
    else:
        result = fpga_build.run_step(tmp_path, "x3", "place", "Better", "unused")
    assert not result[0]
    assert len(fleet.attempts) == (2 if sweep else 0)
    assert not (main_work / "post_place_gate_binding.json").exists()
    assert "Error:" in capsys.readouterr().out
    assert not fpga_build.run_step(
        tmp_path, "x3", "post_place_physopt", "Sweep", "unused"
    )[0]
    assert calls == ([] if sweep else ["place"])
    assert (
        fpga_build.capture_x3_input_lineage(main_work, "post_place_physopt.dcp") is None
    )


@pytest.mark.parametrize("step", ("post_place_physopt", "route", "second_route"))
def test_downstream_resume_rejects_stale_gate_before_native_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """Every resumed downstream entry point validates the placement binding."""
    work = _sweep_input(tmp_path, step)
    (work / "post_place.dcp").write_bytes(b"overwritten checkpoint")
    monkeypatch.setattr(
        fpga_build.subprocess,
        "run",
        lambda *_a, **_k: pytest.fail("stale gate launched"),
    )
    monkeypatch.setattr(
        fpga_build.subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("stale gate launched"),
    )
    if step == "post_place_physopt":
        result = fpga_build.run_step(tmp_path, "x3", step, "Sweep", "unused")
    else:
        result = fpga_build.run_x3_step_directive_sweep(
            tmp_path, step, ["Explore"], "router", "unused"
        )
    assert not result[0]
    assert not fpga_build.generate_bitstream(tmp_path, "x3", "unused")


def test_quick_route_rejects_stale_placement_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe cannot consume a changed placement under an old PASS record."""
    candidates = _quick_route_candidates(tmp_path, 1)
    (candidates[0].work_dir / "post_place.dcp").write_bytes(b"changed")
    monkeypatch.setattr(
        fpga_build.subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("stale probe launched"),
    )
    fpga_build.run_x3_place_quick_route_probes(tmp_path, candidates, "unused")
    assert candidates[0].quick_route_returncode == -1


@pytest.mark.parametrize("divider", (1, 2, 3, 4))
def test_cpu_cli_controls_clock_before_software_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    divider: int,
) -> None:
    """Pass the selected clock to software and RTL despite inherited environment values."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "2")
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    arguments = ["build.py", "x3", "--stop-after", "place"]
    if divider != 1:
        arguments += ["--cpu-clock-div", str(divider)]
    monkeypatch.setattr(sys, "argv", arguments)
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, clock: int, app_name: str = "hello_world"
    ) -> bool:
        assert app_name == "hello_world"
        observed.append((clock, fpga_build.os.environ["FROST_CPU_CLK_DIV"]))
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert observed == [(322_265_625 // divider, str(divider))]


@pytest.mark.parametrize("source", ("flag", "environment"))
def test_cpu_base_clock_selector_is_rejected_before_building(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    """Reject --cpu-base-clock-hz and FROST_CPU_BASE_CLK_HZ before building."""
    arguments = ["build.py", "x3"]
    if source == "flag":
        arguments += ["--cpu-base-clock-hz", "300000000"]
    else:
        monkeypatch.setenv("FROST_CPU_BASE_CLK_HZ", "300000000")
    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(
        fpga_build,
        "compile_hello_world",
        lambda *_: pytest.fail("rejected clock selector launched a build"),
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    message = capsys.readouterr().err
    assert (
        "--cpu-base-clock-hz" in message
        if source == "flag"
        else "no longer supported" in message
    )


def test_place_gate_cannot_qualify_a_fallback_checkpoint(tmp_path: Path) -> None:
    """A stray DCP cannot replace the checkpoint named by a native place gate."""
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (source / "stray.dcp").write_bytes(b"unrelated checkpoint")
    _write_place_gate(source)
    fpga_build.copy_results_to_main_work(
        source, dest, "post_place.dcp", "post_place", source_report_prefix="post_place"
    )
    assert not (dest / "post_place.dcp").exists()
    assert not (dest / "post_place_gate.txt").exists()
    assert not fpga_build.bind_x3_place_gate(dest)


def test_promoted_opt_checkpoint_survives_worker_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optimized checkpoint reaches main work before the worker is removed."""
    work = _sweep_input(tmp_path, "opt")

    def complete_opt(_command: list[str], *, cwd: Path) -> Any:
        (cwd / "post_opt.dcp").write_bytes(b"new optimized checkpoint")
        _write_stage_utilization(cwd, "post_opt", 42)
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, complete_opt)
    assert fpga_build.run_step(tmp_path, "x3", "opt", "Explore", "unused") == (
        True,
        -0.1,
        "post_opt",
    )
    assert not (tmp_path / "x3/work_opt_Explore").exists()
    assert (work / "post_opt.dcp").read_bytes() == b"new optimized checkpoint"


@pytest.mark.parametrize("bloat_scope", ("default", "integer", "hierarchies", "leaf"))
@pytest.mark.parametrize(
    "failure",
    (
        None,
        "reference_checkpoint",
        "verification",
        "gate_changed",
        "checkpoint_changed",
        "target_missed",
        "post_opt_changed",
        "reference_changed",
        "reference_bloat",
        "guided_bloat",
    ),
)
def test_guided_candidate_uses_fresh_reference_without_qualifying_itself(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
    bloat_scope: str,
) -> None:
    """Measuring and verifying local guidance never bypasses shared selection."""
    work = _sweep_input(tmp_path, "place")
    (work / "post_opt.dcp").write_bytes(b"current post-opt")
    _write_stage_utilization(work, "post_opt", 42)
    timing = work / "post_opt_timing.rpt"
    timing.write_text(timing.read_text().replace("-0.100", "0.009"))
    (work / "post_place_reference.dcp").write_bytes(b"stale reference")
    (work / "post_place.dcp").write_bytes(b"stale placement")
    _write_place_gate(work, bind=True)
    stages = []
    bloat_cells = "*u_tomasulo/u_int_rs"
    options: dict[str, Any] = {}
    if bloat_scope == "default":
        bloat_cells += " *u_tomasulo/u_mem_rs/rs_src2_value*"
    elif bloat_scope == "hierarchies":
        bloat_cells += " *u_tomasulo/u_mem_rs"
        options["cell_bloat_cells"] = bloat_cells
    elif bloat_scope == "leaf":
        bloat_cells += " *u_tomasulo/u_mem_rs/rs_src2_value*"
        options["cell_bloat_cells"] = bloat_cells
        options["cell_bloat_matches"] = (1, None)
    else:
        options["cell_bloat_cells"] = bloat_cells

    def run(command: list[str], *, cwd: Path, env: dict[str, str]) -> Any:
        assert cwd == work
        assert env["FROST_PLACE_SETUP_UNCERTAINTY"] == "0.325"
        assert env["FROST_PLACE_CELL_BLOAT"] == "MEDIUM"
        assert env["FROST_PLACE_CELL_BLOAT_CELLS"] == bloat_cells
        args = command[command.index("-tclargs") + 1 :]
        stage = args[6] if args[1] == "place" else args[1]
        stages.append(stage)
        if args[1] == "place":
            (work / command[command.index("-log") + 1]).write_text(
                "missing requested bloat\n"
                if failure == f"{stage}_bloat"
                else "".join(
                    f"Set CELL_BLOAT_FACTOR MEDIUM on "
                    f"{(2184 if stage == 'reference' else 2172) if pattern.endswith('value*') else 1} "
                    f"cell(s) matching '{pattern}'\n"
                    for pattern in bloat_cells.split()
                )
            )
        assert not (work / "post_place_gate_binding.json").exists()
        if stage == "verify_place":
            assert Path(args[3]) == work / "post_place.dcp"
            assert not (work / "post_place_gate.txt").exists()
            if failure == "verification":
                return SimpleNamespace(returncode=1)
            if failure == "checkpoint_changed":
                (work / "post_place.dcp").write_bytes(b"changed during verification")
            slack = -0.202 if failure == "target_missed" else -0.189
            _write_place_gate(work, -0.180 if failure == "gate_changed" else slack)
        else:
            assert not (work / "post_place.dcp").exists()
            if stage == "reference":
                assert Path(args[3]) == work / "post_opt.dcp"
                assert Path(args[3]).read_bytes() == b"current post-opt"
                assert args[2] == "ExtraNetDelay_high"
                assert not (work / "post_place_reference.dcp").exists()
            else:
                assert stage == "guided"
                assert Path(args[3]) == work / "post_place_reference.dcp"
                assert args[2] == "Quick"
                assert (work / "post_place_reference.dcp").read_bytes() == b"reference"
                (work / "post_place_guidance.tcldict").write_text(
                    "fresh measured guidance"
                )
                if failure == "reference_changed":
                    (work / "post_place_reference.dcp").write_bytes(
                        b"changed reference"
                    )
            slack = (
                -0.222
                if stage == "reference"
                else -0.202
                if failure == "target_missed"
                else -0.189
            )
            _write_stage_utilization(work, "post_place", 42)
            path = work / "post_place_timing.rpt"
            path.write_text(path.read_text().replace("-0.100", f"{slack:.3f}"))
            _write_place_gate(work, slack)
            if failure != "reference_checkpoint" or stage != "reference":
                (work / "post_place.dcp").write_bytes(stage.encode())
            if failure == "post_opt_changed" and stage == "reference":
                (work / "post_opt.dcp").write_bytes(b"changed mid-run")
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, run)
    success, wns, prefix = fpga_build.run_x3_guided_place_candidate(
        tmp_path, "unused", **options
    )
    assert stages == (
        ["reference"]
        if failure in {"reference_checkpoint", "post_opt_changed", "reference_bloat"}
        else ["reference", "guided"]
        if failure == "guided_bloat"
        else ["reference", "guided", "verify_place"]
    )
    assert success is (failure in {None, "target_missed"})
    if success:
        assert (wns, prefix) == (
            -0.202 if failure == "target_missed" else -0.189,
            "post_place",
        )
        assert not fpga_build.require_x3_post_place_gate(work)
        record = json.loads((work / "post_place_recipe.json").read_text())
        assert record["cell_bloat_cells"] == bloat_cells
        assert record["cell_bloat_matches"] == list(
            (1, None)
            if bloat_scope == "default"
            else options.get("cell_bloat_matches", (1,) * len(bloat_cells.split()))
        )
        assert record["post_opt_sha256"] == fpga_build.file_sha256(
            work / "post_opt.dcp"
        )
        assert record["reference_sha256"] == fpga_build.file_sha256(
            work / "post_place_reference.dcp"
        )
    else:
        assert not (work / "post_place_recipe.json").exists()
    assert not (work / "post_place_gate_binding.json").exists()
    assert list((tmp_path / "x3").iterdir()) == [work]


def test_default_place_stops_on_failing_post_opt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never place an unclosed post-opt netlist or retain an older qualification."""
    work = _sweep_input(tmp_path, "place")
    _write_stage_utilization(work, "post_opt", 42)
    (work / "post_place.dcp").write_bytes(b"old placement")
    _write_place_gate(work, bind=True)
    monkeypatch.setattr(
        fpga_build.subprocess,
        "run",
        lambda *_a, **_kw: pytest.fail("placed unclosed post-opt"),
    )
    assert not fpga_build.run_x3_default_place(tmp_path, "unused")[0]
    assert not (work / "post_place_gate_binding.json").exists()


@pytest.mark.parametrize("stage", ("post_synth", "post_opt", "post_place"))
def test_replaced_placement_removes_default_recipe_records(
    tmp_path: Path, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New checkpoints cannot inherit a prior default placement's verification files."""
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    source = tmp_path / "source"
    source.mkdir()
    main = tmp_path / "work"
    main.mkdir()
    (source / f"{stage}.dcp").write_bytes(b"replacement")
    stale_names = (
        "post_place_reference.dcp",
        "post_place_reference_gate.txt",
        "post_place_recipe.json",
        "post_place_incremental_reuse.rpt",
        "post_place_verification_timing.rpt",
        "post_place_route_status.rpt",
    )
    for name in stale_names:
        (main / name).write_text("obsolete")
    _write_stage_utilization(source, stage, 42)
    fpga_build.copy_results_to_main_work(source, main, f"{stage}.dcp", stage)
    assert not any((main / name).exists() for name in stale_names)
    assert (main / f"{stage}.dcp").read_bytes() == b"replacement"


@pytest.mark.parametrize(
    ("options", "bloat", "expected"),
    (
        ([], None, "default"),
        (["--num-uncertainties", "1"], None, "sweep"),
        (["--directives", "ExtraNetDelay_high"], None, "sweep"),
        ([], "", "sweep"),
        (["--cpu-clock-div", "2"], None, "sweep"),
    ),
)
def test_cli_selects_default_place_without_explicit_sweep_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    bloat: str | None,
    expected: str,
) -> None:
    """Ordinary builds use the recipe; explicit controls and divided clocks keep sweeps."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PERF_COUNTERS", "0")
    work = _sweep_input(tmp_path, "place")
    if expected == "sweep":
        (work / f"{fpga_build.STEP_REPORT_PREFIX['opt']}_timing.rpt").unlink()
    if "--cpu-clock-div" in options:
        path = work / fpga_build.X3_NETLIST_CONFIG_NAME
        config = json.loads(path.read_text())
        config["cpu_clock_div"] = 2
        path.write_text(json.dumps(config))
        _qualify_chain(work, "x3", "opt")
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT_CELLS", raising=False)
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT", raising=False)
    if bloat is not None:
        monkeypatch.setenv("FROST_PLACE_CELL_BLOAT", bloat)
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "x3", "--start-at", "place", "--stop-after", "place", *options],
    )
    calls = []

    def finish_default(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        calls.append("default")
        return True, -0.189, "post_place"

    def finish_sweep(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        calls.append("sweep")
        return True, -0.1, "post_place"

    monkeypatch.setattr(fpga_build, "run_x3_default_place", finish_default)
    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", finish_sweep)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    monkeypatch.setattr(
        timing_util_summary, "collect_all_board_utilization", lambda *_a, **_kw: {}
    )
    fpga_build.main()
    assert calls == [expected]


def test_missing_placement_checkpoint_cannot_defeat_complete_passing_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate file without its output checkpoint is not a usable sweep result."""
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    candidates = _quick_route_candidates(tmp_path, 2)
    (candidates[1].work_dir / "post_place.dcp").unlink()
    assert (
        fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
        is candidates[0]
    )
    (candidates[0].work_dir / "post_place.dcp").unlink()
    assert fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused") is None


@pytest.mark.parametrize("extras", [False, True])
def test_unused_placement_switches_cannot_add_or_modify_candidates(
    extras: bool,
) -> None:
    """Drop unused flush-guidance and pin-swap switches from candidate environments.

    They must add no candidates or alter manual bloat settings.
    """
    inherited = {
        "FROST_PLACE_FLUSH_INCREMENTAL": "1",
        "FROST_X3_PD_TARGET_PIN_SWAPS": "auto",
        "FROST_PLACE_CELL_BLOAT": "LOW",
        "FROST_PLACE_CELL_BLOAT_CELLS": "manual_target",
    }
    candidates = fpga_build.make_x3_place_sweep_candidates(
        ["ExtraNetDelay_high"], [0.300], inherited, include_extra_seeds=extras
    )
    assert [candidate.label for candidate in candidates] == (
        ["ExtraNetDelay_high_u0.300", "ExtraPostPlacementOpt_u0.425"]
        if extras
        else ["ExtraNetDelay_high_u0.300"]
    )
    for candidate in candidates:
        environment = candidate.environment(inherited)
        assert "FROST_PLACE_FLUSH_INCREMENTAL" not in environment
        assert "FROST_X3_PD_TARGET_PIN_SWAPS" not in environment
        assert environment["FROST_PLACE_CELL_BLOAT"] == "LOW"
        assert environment["FROST_PLACE_CELL_BLOAT_CELLS"] == "manual_target"
    assert inherited["FROST_PLACE_FLUSH_INCREMENTAL"] == "1"


def test_unused_placement_switches_do_not_launch_an_extra_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run only the requested and off-grid seeds; neither inherits unused switches."""
    monkeypatch.setenv("FROST_PLACE_FLUSH_INCREMENTAL", "1")
    monkeypatch.setenv("FROST_X3_PD_TARGET_PIN_SWAPS", "1")
    monkeypatch.setenv("FROST_PLACE_CELL_BLOAT", "LOW")
    monkeypatch.setenv("FROST_PLACE_CELL_BLOAT_CELLS", "manual_target")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    fleet = _VivadoFleet(monkeypatch, 1)
    popen = fleet.popen
    launches = []

    def record(command: list[str], **kwargs: Any) -> Any:
        launches.append((command, kwargs["cwd"], kwargs["env"]))
        return popen(command, **kwargs)

    monkeypatch.setattr(fpga_build.subprocess, "Popen", record)
    main_work = _sweep_input(tmp_path, "place")
    result = fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "place",
        ["ExtraNetDelay_high"],
        "placer",
        "unused",
        setup_uncertainties_ns=[0.300],
        max_jobs=1,
        keep_temps=True,
    )
    assert result[0]
    assert len(launches) == 2
    for command, _, environment in launches:
        args = command[command.index("-tclargs") + 1 :]
        assert args[0:2] == ["x3", "place"]
        assert args[3] == str(main_work / "post_opt.dcp")
        assert "FROST_PLACE_FLUSH_INCREMENTAL" not in environment
        assert "FROST_X3_PD_TARGET_PIN_SWAPS" not in environment
        assert environment["FROST_PLACE_CELL_BLOAT"] == "LOW"
        assert environment["FROST_PLACE_CELL_BLOAT_CELLS"] == "manual_target"
    assert not (main_work / "post_place_flush_guidance_audit.tcldict").exists()
    assert not (main_work / "post_place_pin_swap_audit.txt").exists()


def test_new_placement_gate_cannot_requalify_the_previous_physopt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new placement's gate cannot requalify a phys-opt checkpoint of the old one."""
    work = tmp_path / "x3/work"
    work.mkdir(parents=True)
    (work / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(
        json.dumps(
            {
                "schema": fpga_build.X3_NETLIST_SCHEMA,
                "vector_fp_lanes": 4,
                "cpu_base_clock_hz": 322265625,
                "cpu_clock_div": 1,
                "ddr_capacity_log2_bytes": 30,
                "fp_switches": fpga_build.FP_SWITCHES,
                "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
            }
        )
    )
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "2")
    (work / "post_place.dcp").write_bytes(b"161 MHz placement")
    _write_place_gate(work)
    gate = work / "post_place_gate.txt"
    gate.write_text(
        gate.read_text().replace("CPU_PERIOD_NS=3.103", "CPU_PERIOD_NS=6.205")
    )
    assert fpga_build.bind_x3_place_gate(work)
    child = _write_qualified_descendant(work, "post_place_physopt")
    report = work / "post_place_physopt_timing.rpt"
    report.write_text("preserved 161 MHz report")
    old_child, old_report = child.read_bytes(), report.read_bytes()
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    (work / "post_place.dcp").write_bytes(b"new 322 MHz placement")
    _write_place_gate(work, bind=True)
    assert fpga_build.require_x3_post_place_gate(work)
    monkeypatch.setattr(
        fpga_build.subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("stale descendant launched"),
    )
    assert not fpga_build.run_x3_step_directive_sweep(
        tmp_path, "route", ["Explore"], "router", "unused"
    )[0]
    assert "Rerun from post_place_physopt" in capsys.readouterr().out
    assert child.read_bytes() == old_child and report.read_bytes() == old_report


@pytest.mark.parametrize(
    "change", ("missing", "child_bytes", "parent_bytes", "wrong_stage", "gate_bytes")
)
def test_downstream_chain_rejects_missing_or_changed_provenance(
    tmp_path: Path, change: str
) -> None:
    """Keep but disqualify checkpoints with missing or changed provenance."""
    work = _sweep_input(tmp_path, "post_route_physopt")
    child = work / "post_route.dcp"
    record_path = child.with_suffix(".lineage.json")
    assert fpga_build.capture_x3_input_lineage(work, child.name) is not None
    if change == "missing":
        record_path.unlink()
    elif change == "child_bytes":
        child.write_bytes(b"replacement route")
    elif change == "parent_bytes":
        (work / "post_place_physopt.dcp").write_bytes(b"replacement parent")
    elif change == "gate_bytes":
        with (work / "post_place_gate.txt").open("a") as stream:
            stream.write("\n")
        assert fpga_build.bind_x3_place_gate(work)
    else:
        record = json.loads(record_path.read_text())
        record["stage"] = "synth"
        record_path.write_text(json.dumps(record))
    assert fpga_build.capture_x3_input_lineage(work, child.name) is None
    assert child.exists()


@pytest.mark.parametrize(
    "stage",
    ("route", "post_route_physopt", "second_route", "post_second_route_physopt"),
)
@pytest.mark.parametrize("custom_directory", (False, True))
def test_completed_final_producer_binds_chain_and_bitstream_checks_actual_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, custom_directory: bool
) -> None:
    """Record final.dcp's provenance and reject later changes before bitstream output."""
    work = _sweep_input(tmp_path, stage)
    script_dir = tmp_path / "scripts" if custom_directory else tmp_path
    options = {"build_dir": work.parent} if custom_directory else {}
    calls = []

    def complete(command: list[str], *, cwd: Path) -> Any:
        assert command[command.index("-source") + 1] == str(
            script_dir / "build_step.tcl"
        )
        assert cwd == work or cwd.parent == work.parent
        native_step = command[command.index("-tclargs") + 2]
        calls.append(native_step)
        if native_step == "bitstream":
            _image_reports(cwd)
            assert command[command.index("-tclargs") + 4] == str(work / "final.dcp")
            (cwd / "x3_frost.bit").write_bytes(b"bitstream fixture")
        else:
            prefix = fpga_build._TCL_REPORT_PREFIX[stage]
            (cwd / f"{prefix}.dcp").write_bytes(b"completed final checkpoint")
            _write_stage_utilization(cwd, prefix, 42)
            report = cwd / f"{prefix}_timing.rpt"
            report.write_text(
                report.read_text().replace("-0.100 -1.000 1", "0.050 0.000 0")
            )
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, complete)
    assert fpga_build.run_step(
        script_dir, "x3", stage, "Explore", "unused", **options
    ) == (
        True,
        0.05,
        "final",
    )
    assert fpga_build.capture_x3_input_lineage(work, "final.dcp") is not None
    assert fpga_build.generate_bitstream(script_dir, "x3", "unused", **options)
    assert calls == [stage, "bitstream"]
    (work / "final.dcp").write_bytes(b"different final checkpoint")
    assert not fpga_build.generate_bitstream(script_dir, "x3", "unused", **options)
    assert calls == [stage, "bitstream"]


@pytest.mark.parametrize("stage", sorted(fpga_build.FINAL_ELIGIBLE_STEPS))
@pytest.mark.parametrize(
    ("wns", "tns", "failing", "closed"),
    ((0.0, 0.0, 1, False), (0.0, 0.0, 0, True), (0.01, -0.1, 1, False)),
)
def test_stage_promotion_requires_complete_setup_closure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    wns: float,
    tns: float,
    failing: int,
    closed: bool,
) -> None:
    """Rounded WNS alone must not promote a routed checkpoint to final."""
    work = _sweep_input(tmp_path, stage)

    def complete(_command: list[str], *, cwd: Path) -> Any:
        prefix = fpga_build._TCL_REPORT_PREFIX[stage]
        (cwd / f"{prefix}.dcp").write_bytes(b"completed checkpoint")
        _write_stage_utilization(cwd, prefix, 42)
        report = cwd / f"{prefix}_timing.rpt"
        report.write_text(
            report.read_text().replace(
                "-0.100 -1.000 1", f"{wns:.3f} {tns:.3f} {failing}"
            )
        )
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, complete)
    expected = "final" if closed else fpga_build.STEP_REPORT_PREFIX[stage]
    assert fpga_build.run_step(tmp_path, "x3", stage, "Explore", "unused") == (
        True,
        wns,
        expected,
    )
    assert (work / "final.dcp").exists() is closed


@pytest.mark.parametrize("stage", sorted(fpga_build.FINAL_ELIGIBLE_STEPS))
def test_final_promotion_clears_routing_checkpoints_and_reports(
    tmp_path: Path, stage: str
) -> None:
    """Promoting final.dcp clears previous outputs from the producing stage onward."""
    work = tmp_path / "work"
    worker = tmp_path / "worker"
    work.mkdir()
    worker.mkdir()
    source_prefix = fpga_build._TCL_REPORT_PREFIX[stage]
    (worker / f"{source_prefix}.dcp").write_bytes(b"new checkpoint")
    _write_stage_utilization(worker, source_prefix, 42)
    parent = work / fpga_build.STEP_REQUIRES_CHECKPOINT[stage]
    parent.write_bytes(b"parent checkpoint")
    stale_stages = fpga_build.STEPS[fpga_build.STEPS.index(stage) : -1]
    stale_outputs = [
        (work / fpga_build.STEP_PRODUCES_CHECKPOINT[stale_stage]).with_suffix(suffix)
        for stale_stage in stale_stages
        for suffix in (".dcp", ".stage.json", ".lineage.json")
    ]
    stale_outputs.extend(
        work / f"{fpga_build.STEP_REPORT_PREFIX[stale_stage]}{suffix}"
        for stale_stage in stale_stages
        for suffix in (*fpga_build.STAGE_REPORTS, "_congestion.rpt", "_vivado.log")
    )
    for path in stale_outputs:
        path.write_bytes(b"stale artifact")

    assert fpga_build.copy_results_to_main_work(
        worker, work, "final.dcp", "final", source_prefix, step=stage
    )
    assert (work / "final.dcp").read_bytes() == b"new checkpoint"
    assert (work / "final_util.rpt").read_bytes() == (
        worker / f"{source_prefix}_util.rpt"
    ).read_bytes()
    assert parent.read_bytes() == b"parent checkpoint"
    assert not [path for path in stale_outputs if path.exists()]


@pytest.mark.parametrize("quick_route_count", (0, 3))
@pytest.mark.parametrize("failing", (0, 1))
def test_route_sweep_does_not_promote_rounded_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: int,
    quick_route_count: int,
) -> None:
    """The directive sweep uses the same closure rule as a single run."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", str(quick_route_count))
    _VivadoFleet(monkeypatch, 1)
    work = _sweep_input(tmp_path, "route")
    real_extract = fpga_build.extract_timing_from_report
    route_report = f"{fpga_build.STEP_REPORT_PREFIX['route']}_timing.rpt"
    delegated_paths: list[Path] = []
    faked_paths: list[Path] = []

    def timing(path: Path) -> Any:
        if path.name != route_report or not path.parent.name.startswith("work_route_"):
            delegated_paths.append(path)
            return real_extract(path)
        faked_paths.append(path)
        return fpga_build.parse_timing(_timing_text(f"-0.000 -0.000 {failing}"))

    monkeypatch.setattr(fpga_build, "extract_timing_from_report", timing)
    expected_prefix = (
        "final" if failing == 0 else fpga_build.STEP_REPORT_PREFIX["route"]
    )
    assert fpga_build.run_x3_step_directive_sweep(
        tmp_path, "route", ["Explore"], "router", "unused", max_jobs=1
    ) == (True, 0.0, expected_prefix)
    assert (work / "final.dcp").exists() == (failing == 0)
    assert len(faked_paths) == 1
    if quick_route_count:
        assert work / "post_place_quick_route_timing.rpt" in delegated_paths
    else:
        assert delegated_paths == []


@pytest.mark.parametrize("configured_probes", (None, "3"))
def test_route_sweep_rejects_mismatched_route_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured_probes: str | None,
) -> None:
    """Delegating probe parsing keeps mismatched route-probe evidence rejected."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    if configured_probes is None:
        monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT", raising=False)
    else:
        monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", configured_probes)
    fleet = _VivadoFleet(monkeypatch, 1)
    work = _sweep_input(tmp_path, "route")
    probe_timing = work / "post_place_quick_route_timing.rpt"
    probe_timing.write_text(probe_timing.read_text().replace("-0.100", "-0.250"))
    real_extract = fpga_build.extract_timing_from_report
    route_report = f"{fpga_build.STEP_REPORT_PREFIX['route']}_timing.rpt"

    def timing(path: Path) -> Any:
        if path.name != route_report or not path.parent.name.startswith("work_route_"):
            return real_extract(path)
        return fpga_build.parse_timing(_timing_text("-0.000 -0.000 0"))

    monkeypatch.setattr(fpga_build, "extract_timing_from_report", timing)
    assert fpga_build.run_x3_step_directive_sweep(
        tmp_path, "route", ["Explore"], "router", "unused", max_jobs=1
    ) == (False, None, "")
    assert fleet.attempts == []
    assert not (work / "final.dcp").exists()
    assert "selected route probe does not match its evidence" in capsys.readouterr().out


def test_cli_keeps_routing_after_zero_wns_without_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-final stage result must continue even when WNS displays zero."""
    work = _sweep_input(tmp_path, "route")
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--start-at",
            "route",
            "--stop-after",
            "second_route",
            "--build-dir",
            str(work.parent),
        ],
    )
    calls = []

    def complete(*args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        stage = args[1] if args[1] in fpga_build.STEPS else args[2]
        calls.append(stage)
        prefix = fpga_build.STEP_REPORT_PREFIX[stage]
        _write_stage_utilization(work, prefix, 42)
        return True, 0.0, prefix

    monkeypatch.setattr(fpga_build, "run_step", complete)
    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", complete)
    fpga_build.main()
    assert calls == ["route", "post_route_physopt", "second_route"]


@pytest.mark.parametrize(
    "options",
    [
        ["vcu118", "--vlen", "128"],
        ["x3", "--num-uncertainties", "0"],
        ["x3", "--start-at", "route", "--stop-after", "place"],
    ],
)
def test_build_usage_error_preserves_programmer_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    """Invalid arguments do not start a build or move the previous image."""
    work = tmp_path / "work"
    work.mkdir()
    image = work / f"{options[0]}_frost.bit"
    image.write_bytes(b"previous image")
    monkeypatch.setattr(
        sys, "argv", ["build.py", *options, "--build-dir", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert image.read_bytes() == b"previous image"
    assert not list(work.glob("previous-*"))


@pytest.fixture
def x3_final_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Path:
    """Set up the final-stage CLI with a qualified X3 checkpoint."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    probe_count = getattr(request, "param", None)
    if probe_count is not None:
        monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", str(probe_count))
    stage = "post_second_route_physopt"
    work = _sweep_input(tmp_path, stage)
    _write_qualified_descendant(work, stage, final=True)
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(sys, "argv", ["build.py", "x3", "--start-at", "bitstream"])
    return work


@pytest.mark.parametrize("stage", ["opt", None], ids=["stage", "final-image"])
@pytest.mark.parametrize("counters", [0, 1])
def test_x3_resume_inherits_and_checks_counters(
    x3_final_resume: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str | None,
    counters: int,
) -> None:
    """Resume checks both explicit choices and exports the saved settings."""
    work = x3_final_resume
    stamp = work / fpga_build.X3_NETLIST_CONFIG_NAME
    record = json.loads(stamp.read_text())
    record.update(perf_counters=counters, debug_ila=True)
    stamp.write_text(json.dumps(record))
    _qualify_chain(work, "x3", "place")
    argv = sys.argv.copy()
    if stage:
        argv[-1:] = [stage, "--stop-after", stage]
    option = "--perf-counters" if counters else "--no-perf-counters"
    opposite = "--no-perf-counters" if counters else "--perf-counters"
    monkeypatch.setenv("FROST_PERF_COUNTERS", str(1 - counters))
    monkeypatch.setenv("FROST_DEBUG_ILA", "0")
    calls = []

    def run(command: list[str], worker: Path) -> int:
        calls.append(command)
        assert os.environ["FROST_PERF_COUNTERS"] == str(counters)
        assert os.environ["FROST_DEBUG_ILA"] == "1"
        if stage:
            prefix = fpga_build.STEP_REPORT_PREFIX[stage]
            (worker / f"{prefix}.dcp").write_text("output")
            _write_stage_utilization(worker, prefix, 42)
        else:
            _image_reports(worker, status="probes")
            (worker / "x3_frost.bit").write_bytes(b"image")
            (worker / "x3_frost.ltx").write_bytes(b"probes")
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", run)
    monkeypatch.setattr(sys, "argv", [*argv, opposite])
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert "--perf-counters setting conflicts" in capsys.readouterr().out
    assert not calls
    monkeypatch.setattr(sys, "argv", argv)
    fpga_build.main()
    monkeypatch.setattr(sys, "argv", [*argv, option, fpga_build.X3_DEBUG_ILA_OPTION])
    fpga_build.main()
    assert len(calls) == 2
    assert json.loads(stamp.read_text()) == record


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize("contents", ["[1]", "null", "{"])
def test_resume_reports_invalid_config_before_debug_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    contents: str,
) -> None:
    """Malformed metadata cannot be treated as a plain checkpoint."""
    work = tmp_path / "work"
    work.mkdir()
    name = (
        fpga_build.X3_NETLIST_CONFIG_NAME
        if board == "x3"
        else fpga_build.VCU118_NETLIST_CONFIG_NAME
    )
    (work / name).write_text(contents)
    _qualify_chain(work, board, "synth")
    options = [fpga_build.X3_DEBUG_ILA_OPTION] if board == "x3" else []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            board,
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "opt",
            *options,
        ],
    )
    with pytest.raises(SystemExit):
        fpga_build.main()
    captured = capsys.readouterr()
    expected = "Expecting property name" if contents == "{" else "JSON object"
    assert expected in captured.out + captured.err


@pytest.fixture
def published_x3_image(
    x3_final_resume: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, bytes]:
    """Publish an image with probes, reports and a completion record."""
    image = x3_final_resume / "x3_frost.bit"
    probes = image.with_suffix(".ltx")

    def complete(_command: list[str], worker: Path) -> int:
        _image_reports(worker, status="probes")
        (worker / image.name).write_bytes(b"current image")
        (worker / probes.name).write_bytes(b"current probes")
        return 0

    with monkeypatch.context() as publish:
        publish.setattr(fpga_build, "run_vivado_step", complete)
        fpga_build.main()
    products = (image.name, probes.name, image.with_suffix(".complete.json").name)
    return {
        name: (x3_final_resume / name).read_bytes()
        for name in (*products, *fpga_build.FINAL_REPORTS)
    }


def _assert_resume_rejection_preserves_files(
    work: Path,
    expected_files: dict[str, bytes],
    diagnostic: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Require a CLI error before launching Vivado or retiring an image."""
    monkeypatch.setattr(
        fpga_build.subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("rejected resume launched Vivado"),
    )

    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert diagnostic in captured.out + captured.err
    assert not list(work.glob("previous-*"))
    assert {
        name: (work / name).read_bytes() for name in expected_files
    } == expected_files


@pytest.mark.parametrize(
    "step", [*fpga_build.STEPS[1:], pytest.param(None, id="final-image")]
)
@pytest.mark.parametrize(
    "missing_checkpoint",
    (True, False),
    ids=("missing-checkpoint", "incompatible-config"),
)
def test_x3_resume_rejection_preserves_published_image(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str | None,
    missing_checkpoint: bool,
) -> None:
    """Reject an invalid resume before launching Vivado or moving the image."""
    work = x3_final_resume
    argv = sys.argv.copy()
    if step is not None:
        argv[-1] = step
    if missing_checkpoint:
        name = (
            "final.dcp" if step is None else fpga_build.STEP_REQUIRES_CHECKPOINT[step]
        )
        assert name is not None
        (work / name).unlink()
        diagnostic = (
            "Unqualified X3 final checkpoint"
            if step is None
            else "Required checkpoint not found"
        )
    else:
        argv.extend(["--normal-fetch-lines", "512"])
        diagnostic = "checkpoint configuration differs from the X3 build"
    monkeypatch.setattr(sys, "argv", argv)
    _assert_resume_rejection_preserves_files(
        work, published_x3_image, diagnostic, monkeypatch, capsys
    )


@pytest.mark.parametrize("x3_final_resume", [0], indirect=True)
@pytest.mark.parametrize(
    "step",
    [
        *fpga_build.STEPS[fpga_build.STEPS.index("place") + 1 :],
        pytest.param(None, id="final-image"),
    ],
)
@pytest.mark.parametrize(
    "fault", ("missing-binding", "stale-binding", "omitted-probe-override")
)
def test_x3_resume_rejects_invalid_placement_evidence_before_retirement(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str | None,
    fault: str,
) -> None:
    """Require the placement binding and any probe waiver on downstream resumes."""
    work = x3_final_resume
    if step is not None:
        monkeypatch.setattr(sys, "argv", [*sys.argv[:-1], step])
    binding = work / "post_place_gate_binding.json"
    if fault == "missing-binding":
        binding.unlink()
        diagnostic = "post_place_gate_binding.json is missing"
    elif fault == "stale-binding":
        record = json.loads(binding.read_text())
        record["gate_sha256"] = "0" * 64
        binding.write_text(json.dumps(record))
        diagnostic = "binding changed"
    else:
        monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT")
        diagnostic = "placement skipped route probes"

    _assert_resume_rejection_preserves_files(
        work, published_x3_image, diagnostic, monkeypatch, capsys
    )


@pytest.mark.parametrize(
    "step",
    [
        *fpga_build.STEPS[fpga_build.STEPS.index("route") :],
        pytest.param(None, id="final-image"),
    ],
)
@pytest.mark.parametrize(
    "missing", (True, False), ids=("missing-record", "stale-ancestor")
)
def test_x3_resume_rejects_invalid_lineage_before_retirement(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str | None,
    missing: bool,
) -> None:
    """Validate the resume checkpoint and its downstream ancestors before retirement."""
    work = x3_final_resume
    if step is not None:
        monkeypatch.setattr(sys, "argv", [*sys.argv[:-1], step])
    if missing:
        name = (
            "final.dcp" if step is None else fpga_build.STEP_REQUIRES_CHECKPOINT[step]
        )
        assert name is not None
        lineage = (work / name).with_suffix(".lineage.json")
        lineage.unlink()
        diagnostic = f"has no {lineage.name}"
    else:
        lineage = work / "post_place_physopt.lineage.json"
        record = json.loads(lineage.read_text())
        record["checkpoint_sha256"] = "0" * 64
        lineage.write_text(json.dumps(record))
        diagnostic = "checkpoint, parent, or placement lineage changed"

    _assert_resume_rejection_preserves_files(
        work, published_x3_image, diagnostic, monkeypatch, capsys
    )


@pytest.mark.parametrize(
    "missing", (True, False), ids=("missing-report", "negative-margin")
)
def test_x3_default_place_resume_preserves_image_on_timing_rejection(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: bool,
) -> None:
    """Reject unqualified timing before replacing an image or its placement evidence."""
    work = x3_final_resume
    monkeypatch.setattr(sys, "argv", [*sys.argv[:-1], "place"])
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT", raising=False)
    monkeypatch.delenv("FROST_PLACE_CELL_BLOAT_CELLS", raising=False)
    report = work / f"{fpga_build.STEP_REPORT_PREFIX['opt']}_timing.rpt"
    if missing:
        report.unlink(missing_ok=True)
    else:
        report.write_text(_timing_text())
    evidence = {
        name: (work / name).read_bytes()
        for name in ("post_place_gate.txt", "post_place_gate_binding.json")
    }

    _assert_resume_rejection_preserves_files(
        work,
        published_x3_image | evidence,
        "default X3 placement requires the current",
        monkeypatch,
        capsys,
    )


def test_x3_resumed_step_failure_retires_published_image(
    x3_final_resume: Path,
    published_x3_image: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resumed stage that fails in Vivado leaves the old image archived."""
    work = x3_final_resume
    image = work / "x3_frost.bit"
    products = (image, image.with_suffix(".ltx"), image.with_suffix(".complete.json"))
    launched = False

    def fail(command: list[str], _worker: Path) -> int:
        nonlocal launched
        assert command[command.index("-tclargs") + 2] == "opt"
        assert not any(path.exists() for path in products)
        launched = True
        return 1

    monkeypatch.setattr(sys, "argv", [*sys.argv[:-1], "opt"])
    monkeypatch.setattr(fpga_build, "run_vivado_step", fail)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert launched
    assert not any(path.exists() for path in products)
    (retired,) = work.glob("previous-*")
    assert {name: (retired / name).read_bytes() for name in published_x3_image} == (
        published_x3_image
    )


@pytest.mark.parametrize(
    ("options", "exit_code", "diagnostic"),
    (
        (
            ["--normal-fetch-lines", "512"],
            1,
            "checkpoint configuration differs from the X3 build",
        ),
        (
            ["--num-uncertainties", "2"],
            2,
            "placer sweep overrides require a run that includes place",
        ),
        (
            ["--directives", "ExtraTimingOpt"],
            2,
            "placer sweep overrides require a run that includes place",
        ),
    ),
)
def test_x3_final_resume_preserves_image_on_preflight_failure(
    x3_final_resume: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    exit_code: int,
    diagnostic: str,
) -> None:
    """Preflight leaves a published image intact and a corrected run replaces it."""
    work = x3_final_resume
    image = work / "x3_frost.bit"
    probes = image.with_suffix(".ltx")
    completion = image.with_suffix(".complete.json")
    launches = 0

    def complete(_command: list[str], *, cwd: Path) -> Any:
        nonlocal launches
        launches += 1
        assert not any(path.exists() for path in (image, probes, completion))
        _image_reports(cwd, status="probes")
        (cwd / image.name).write_text(f"image {launches}")
        (cwd / probes.name).write_text(f"probes {launches}")
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, complete)
    fpga_build.main()
    products = (image.name, probes.name, completion.name, *fpga_build.FINAL_REPORTS)
    previous = {name: (work / name).read_bytes() for name in products}
    with monkeypatch.context() as cli:
        cli.setattr(sys, "argv", [*sys.argv, *options])
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
    assert stopped.value.code == exit_code
    captured = capsys.readouterr()
    assert diagnostic in captured.out + captured.err
    assert launches == 1
    assert not list(work.glob("previous-*"))
    assert {name: (work / name).read_bytes() for name in products} == previous

    fpga_build.main()
    assert launches == 2
    (retired,) = work.glob("previous-*")
    assert {name: (retired / name).read_bytes() for name in products} == previous
    assert image.read_text() == "image 2"
    assert probes.read_text() == "probes 2"
    record = json.loads(completion.read_text())
    for path in (image, probes):
        assert record[path.name] == fpga_build.file_sha256(path)


def test_x3_final_resume_checks_checkpoint_lineage(
    x3_final_resume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A final-stage resume requires a qualified checkpoint."""
    work = x3_final_resume
    final = work / "final.dcp"
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "2")
    calls = []

    def bitgen(command: list[str], *, cwd: Path) -> Any:
        assert cwd != work and cwd.parent == work.parent
        _image_reports(cwd)
        assert command[command.index("-tclargs") + 2] == "bitstream"
        assert command[command.index("-tclargs") + 4] == str(final)
        calls.append(command)
        (cwd / "x3_frost.bit").write_bytes(b"bitstream fixture")
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, bitgen)
    fpga_build.main()
    assert len(calls) == 1
    assert os.environ["FROST_CPU_CLK_DIV"] == "1"
    image = work / "x3_frost.bit"
    completion = image.with_suffix(".complete.json")
    record = json.loads(completion.read_text())
    assert record[image.name] == fpga_build.file_sha256(image)
    assert record["final.dcp"] == fpga_build.file_sha256(final)
    image.with_suffix(".ltx").write_text("old probes")

    def incomplete(cmd: list[str], cwd: Path) -> int:
        if mode != "absent":
            _image_reports(
                cwd, status="probes" if mode == "missing probes" else "plain"
            )
            (cwd / image.name).write_text("unqualified")
            if mode == "failed hold":
                (cwd / "final_timing.rpt").write_text(_timing_text("0 0 0", hold=1))
        return int(mode == "failed launch")

    monkeypatch.setattr(fpga_build, "run_vivado_step", incomplete)
    for mode in ("absent", "failed launch", "missing probes", "failed hold"):
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 1
        assert not image.exists() and not image.with_suffix(".ltx").exists()
        assert not completion.exists()
    assert len(list(work.glob("previous-*/x3_frost.bit"))) == 1
    _fake_vivado_run(monkeypatch, bitgen)
    final.write_bytes(b"changed checkpoint")
    with pytest.raises(SystemExit) as error:
        fpga_build.main()
    assert error.value.code == 1
    assert len(calls) == 1


def test_intermediate_physopt_publication_cannot_inherit_prior_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leave partial phys-opt output unqualified after failure.

    Also disqualify final.dcp built from the preceding output.
    """
    work = _sweep_input(tmp_path, "route")
    _write_qualified_descendant(work, "route", final=True)
    assert fpga_build.capture_x3_input_lineage(work, "final.dcp") is not None
    report = work / "post_place_physopt_timing.rpt"

    def interrupted(_command: list[str], *, cwd: Path) -> Any:
        assert not (work / "post_place_physopt.lineage.json").exists()
        (work / "post_place_physopt.dcp").write_bytes(b"intermediate native checkpoint")
        report.write_bytes(b"intermediate native report")
        assert fpga_build.capture_x3_input_lineage(work, "final.dcp") is None
        return SimpleNamespace(returncode=1)

    _fake_vivado_run(monkeypatch, interrupted)
    assert not fpga_build.run_step(
        tmp_path, "x3", "post_place_physopt", "Sweep", "unused"
    )[0]
    assert (
        work / "post_place_physopt.dcp"
    ).read_bytes() == b"intermediate native checkpoint"
    assert report.read_bytes() == b"intermediate native report"
    assert (work / "final.dcp").exists()
    assert fpga_build.capture_x3_input_lineage(work, "post_place_physopt.dcp") is None


@pytest.mark.parametrize(
    "change", ("parent", "missing_worker_output", "promoted_output")
)
def test_downstream_completion_rechecks_prelaunch_parent_and_promoted_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Clean process exit cannot qualify changed inputs or an unrelated promoted DCP."""
    work = _sweep_input(tmp_path, "route")

    def complete(_command: list[str], *, cwd: Path) -> Any:
        output_name = (
            "stray.dcp" if change == "missing_worker_output" else "post_route.dcp"
        )
        (cwd / output_name).write_bytes(b"completed route")
        _write_stage_utilization(cwd, "post_route", 42)
        if change == "parent":
            consumed = fpga_build.capture_x3_input_lineage(work, "post_place.dcp")
            source = work / "replacement/phys_opt.dcp"
            source.parent.mkdir()
            source.write_bytes(b"new valid parent from same qualified placement")
            (work / "post_place_physopt.dcp").write_bytes(source.read_bytes())
            assert fpga_build.bind_x3_output_lineage(
                work, "post_place_physopt", "post_place_physopt.dcp", source, consumed
            )
        return SimpleNamespace(returncode=0)

    _fake_vivado_run(monkeypatch, complete)
    if change == "promoted_output":
        original = fpga_build.copy_results_to_main_work

        def corrupt(*args: Any, **kwargs: Any) -> bool:
            assert original(*args, **kwargs)
            (work / "post_route.dcp").write_bytes(b"wrong promoted bytes")
            return True

        monkeypatch.setattr(fpga_build, "copy_results_to_main_work", corrupt)
    assert not fpga_build.run_step(tmp_path, "x3", "route", "Explore", "unused")[0]
    route = work / fpga_build.STEP_PRODUCES_CHECKPOINT["route"]
    assert route.exists() == (change != "missing_worker_output")
    assert not (work / "post_route.lineage.json").exists()
    assert (tmp_path / "x3/work_route_Explore").exists()


# Vivado report_design_analysis -congestion fixtures retain the original
# tables; only Host/Command headers are rewritten. They include X3 Long/Short
# level 5, genesys2 Global level 6, and no-window reports. Check real tables
# so a regex that silently matches no rows cannot disable the veto.
CONGESTION_FIXTURES = REPO_ROOT / "tests/fixtures"


@pytest.mark.parametrize(
    ("fixture", "expected_levels", "expected_max"),
    (
        ("x3_post_place_congestion.rpt", [5, 5, 5], 5),
        ("genesys2_post_place_congestion.rpt", [6, 6], 6),
        ("x3_post_place_congestion_clear.rpt", [], 0),
    ),
)
def test_congestion_regex_reads_real_vivado_reports(
    tmp_path: Path, fixture: str, expected_levels: list[int], expected_max: int
) -> None:
    """Real report rows still yield their Level column, and only those rows."""
    report = CONGESTION_FIXTURES / fixture
    text = report.read_text()
    assert [
        int(match.group(1)) for match in fpga_build._CONGESTION_ROW_RE.finditer(text)
    ] == expected_levels
    # Parse the table independently so a regex that drifts into matching the
    # header, a separator or the "no congestion windows" line is caught too.
    table_rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("|") and line.rstrip().endswith("|")
    ]
    data_rows = [
        row
        for row in table_rows
        if row[0] in {"North", "South", "East", "West"} and row[2].isdigit()
    ]
    assert [int(row[2]) for row in data_rows] == expected_levels
    assert all(row[1] in {"Global", "Long", "Short"} for row in data_rows)
    copied = tmp_path / "post_place_congestion.rpt"
    copied.write_text(text)
    assert fpga_build.extract_max_congestion_level(copied) == expected_max
    assert fpga_build.extract_max_congestion_level(tmp_path / "absent.rpt") is None


@pytest.mark.parametrize("wns", (-0.3, -0.202, -0.1))
def test_completed_placement_still_reports_a_timing_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wns: float,
) -> None:
    """Vivado's zero exit code must not label a timing-rejected placement OK."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    candidates = _quick_route_candidates(tmp_path, 2)
    passing, rejected = candidates
    rejected.wns = wns
    _write_place_gate(rejected.work_dir, wns)
    if wns == -0.1:
        (rejected.work_dir / "post_place_gate.txt").unlink()
    selected = fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
    assert selected is passing
    assert passing.timing_gate_passed is True
    assert rejected.timing_gate_passed is False
    fpga_build.print_x3_directive_sweep_matrix(candidates, selected, "Placement")
    row = next(
        line for line in capsys.readouterr().out.splitlines() if rejected.label in line
    )
    assert "TIMEVETO" in row


def test_placement_at_the_printed_gate_qualifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A WNS printed as -0.201 qualifies and one printed as -0.202 does not."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    candidates = _quick_route_candidates(tmp_path, 2)
    boundary, failing = candidates
    for run, wns in ((boundary, -0.201), (failing, -0.202)):
        run.wns = wns
        _write_place_gate(run.work_dir, wns)
    selected = fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
    assert selected is boundary
    assert boundary.timing_gate_passed is True
    assert failing.timing_gate_passed is False


def test_congestion_veto_decides_on_real_report_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Genuine level-5 and level-6 reports are vetoed; the clear seed wins."""
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    monkeypatch.delenv("FROST_PLACE_CONGESTION_VETO_LEVEL", raising=False)
    candidates = _quick_route_candidates(tmp_path, 3)
    for run, fixture in zip(
        candidates,
        (
            "x3_post_place_congestion_clear.rpt",
            "x3_post_place_congestion.rpt",
            "genesys2_post_place_congestion.rpt",
        ),
    ):
        (run.work_dir / "post_place_congestion.rpt").write_text(
            (CONGESTION_FIXTURES / fixture).read_text()
        )
    # The congested seeds hold the better displayed WNS (-0.09 and -0.08).
    assert (
        fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
        is candidates[0]
    )
    assert [run.congestion_level for run in candidates] == [0, 5, 6]
    assert [run.congestion_vetoed for run in candidates] == [False, True, True]
    assert (
        "Congestion veto (level >= 5) removed 2/3 place seeds"
        in capsys.readouterr().out
    )
    # Raising the threshold admits the level-5 report and its better WNS.
    monkeypatch.setenv("FROST_PLACE_CONGESTION_VETO_LEVEL", "6")
    assert (
        fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
        is candidates[1]
    )
    assert [run.congestion_vetoed for run in candidates] == [False, False, True]


@pytest.mark.parametrize(
    ("period", "valid"),
    (
        ("3.103", True),
        # A clock object carrying more precision than the report prints.
        ("3.10272", True),
        ("3.1027", True),
        # A different printed period is rejected.
        ("3.104", False),
        ("3.102", False),
    ),
)
def test_full_rate_gate_period_allows_only_display_rounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, period: str, valid: bool
) -> None:
    """A 322 MHz build cannot fail on digits Vivado never printed."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    _write_place_gate(tmp_path)
    gate = tmp_path / "post_place_gate.txt"
    gate.write_text(
        gate.read_text().replace("CPU_PERIOD_NS=3.103", f"CPU_PERIOD_NS={period}")
    )
    assert fpga_build.x3_place_gate_passes(gate) is valid


@pytest.mark.parametrize(
    ("native", "reported", "valid"),
    (
        (-0.1, -0.1, True),
        # The native SLACK property and the timing summary round the same
        # path differently in the last printed digit.
        (-0.1004, -0.1, True),
        (-0.0996, -0.1, True),
        (-0.101, -0.1, False),
        (-0.1, -0.15, False),
    ),
)
def test_gate_and_timing_report_agree_within_display_rounding(
    tmp_path: Path, native: float, reported: float, valid: bool
) -> None:
    """Gate and timing-report WNS may differ by display rounding, and no more."""
    _write_place_gate(tmp_path, native)
    gate = tmp_path / "post_place_gate.txt"
    assert fpga_build.x3_place_gate_passes(gate, reported) is valid
    assert fpga_build.x3_place_gate_passes(gate) is True


def test_missing_lineage_sidecar_names_the_file_and_the_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A checkpoint copied in without its sidecar fails readably, not by errno."""
    work = _sweep_input(tmp_path, "post_route_physopt")
    sidecar = work / "post_route.lineage.json"
    assert fpga_build.capture_x3_input_lineage(work, "post_route.dcp") is not None
    sidecar.unlink()
    assert fpga_build.capture_x3_input_lineage(work, "post_route.dcp") is None
    message = capsys.readouterr().out
    assert "post_route.dcp has no post_route.lineage.json" in message
    assert "Rerun from post_place_physopt" in message
    assert "*.lineage.json" in message
    # The placement's own binding sidecar reports itself by name too.
    (work / "post_place_gate_binding.json").unlink()
    assert not fpga_build.require_x3_post_place_gate(work)
    assert "post_place_gate_binding.json is missing" in capsys.readouterr().out


@pytest.mark.parametrize("perf_counters", ("0", "1"))
@pytest.mark.parametrize("divider", ("1", "2"))
@pytest.mark.parametrize("normal_fetch_lines", (256, 512))
def test_post_synth_promotion_stamps_the_netlist_perf_counters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    perf_counters: str,
    divider: str,
    normal_fetch_lines: int,
) -> None:
    """Synthesis options are recorded once with their checkpoint."""
    monkeypatch.setenv("FROST_PERF_COUNTERS", perf_counters)
    monkeypatch.setenv("FROST_CPU_CLK_DIV", divider)
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    monkeypatch.setenv("FROST_NORMAL_FETCH_LINES", str(normal_fetch_lines))
    monkeypatch.setenv("FROST_VECTOR", "1")
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (source / "post_synth.dcp").write_bytes(b"synthesized netlist")
    _write_stage_utilization(source, "post_synth", 42)
    fpga_build.copy_results_to_main_work(source, dest, "post_synth.dcp", "post_synth")
    stamp = dest / fpga_build.X3_NETLIST_CONFIG_NAME
    assert json.loads(stamp.read_text()) == {
        "schema": fpga_build.X3_NETLIST_SCHEMA,
        "vector_fp_lanes": 4,
        "perf_counters": int(perf_counters),
        "vector": True,
        "fp_switches": fpga_build.FP_SWITCHES,
        "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
        "debug_ila": False,
        "normal_fetch_lines": normal_fetch_lines,
        "cpu_base_clock_hz": 322265625,
        "cpu_clock_div": int(divider),
        "ddr_capacity_log2_bytes": 30,
    }
    # Later stages inherit the netlist, so they must not restamp it: a resumed
    # run's environment says nothing about the checkpoint it was handed.
    monkeypatch.setenv("FROST_PERF_COUNTERS", "1" if perf_counters == "0" else "0")
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "123")
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "36")
    monkeypatch.setenv("FROST_NORMAL_FETCH_LINES", "128")
    (source / "post_opt.dcp").write_bytes(b"optimized netlist")
    _write_stage_utilization(source, fpga_build.STEP_REPORT_PREFIX["opt"], 42)
    fpga_build.copy_results_to_main_work(source, dest, "post_opt.dcp", "post_opt")
    assert json.loads(stamp.read_text())["perf_counters"] == int(perf_counters)
    assert json.loads(stamp.read_text())["cpu_base_clock_hz"] == 322265625
    assert json.loads(stamp.read_text())["cpu_clock_div"] == int(divider)
    assert json.loads(stamp.read_text())["ddr_capacity_log2_bytes"] == 30
    assert json.loads(stamp.read_text())["normal_fetch_lines"] == normal_fetch_lines
    assert fpga_build.require_x3_netlist_configuration(
        dest, int(divider), 30, normal_fetch_lines
    )
    assert not fpga_build.require_x3_netlist_configuration(
        dest, int(divider), 30, 768 - normal_fetch_lines
    )


@pytest.mark.parametrize("vector", ("0", "1"))
def test_x3_netlist_records_the_vector_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vector: str
) -> None:
    """Synthesis records the vector setting, and only a vector build is a reference."""
    monkeypatch.setenv("FROST_VECTOR", vector)
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    monkeypatch.delenv("FROST_CPU_CLK_DIV", raising=False)
    monkeypatch.delenv("FROST_PERF_COUNTERS", raising=False)
    monkeypatch.delenv("FROST_DEBUG_ILA", raising=False)
    monkeypatch.delenv("FROST_NORMAL_FETCH_LINES", raising=False)
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    (source / "post_synth.dcp").write_bytes(b"synthesized netlist")
    _write_stage_utilization(source, "post_synth", 42)
    fpga_build.copy_results_to_main_work(source, dest, "post_synth.dcp", "post_synth")
    stamp = dest / fpga_build.X3_NETLIST_CONFIG_NAME
    record = json.loads(stamp.read_text())
    assert record["vector"] is (vector == "1")
    assert record["vector_fp_lanes"] == (4 if vector == "1" else 0)
    matching = vector == "1"
    assert record["fp_switches"] == fpga_build.selected_fp_switches(
        {}, vector=matching, vlen=256
    )
    assert fpga_build.require_x3_netlist_configuration(dest, 1, 30, vector=matching)
    assert not fpga_build.require_x3_netlist_configuration(
        dest, 1, 30, vector=not matching
    )
    assert fpga_build.is_reference_x3_netlist(dest) is matching

    # A record without the key is from a build that included the unit.
    legacy = {**record, "fp_switches": fpga_build.FP_SWITCHES}
    del legacy["vector"]
    legacy["vector_fp_lanes"] = 4
    stamp.write_text(json.dumps(legacy))
    assert fpga_build.require_x3_netlist_configuration(dest, 1, 30)
    assert fpga_build.is_reference_x3_netlist(dest)
    stamp.write_text(json.dumps({**legacy, "vector": 1}))
    assert not fpga_build.require_x3_netlist_configuration(dest, 1, 30)
    assert not fpga_build.is_reference_x3_netlist(dest)


@pytest.mark.parametrize("board", ("x3", "vcu118"))
def test_new_synthesis_removes_old_resume_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str
) -> None:
    """A changed fetch capacity or vector setting cannot relabel old checkpoints."""
    work = tmp_path / board / "work"
    work.mkdir(parents=True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "post_synth.dcp").write_bytes(b"new synthesis")
    _write_stage_utilization(source, "post_synth", 42)
    (work / "unrelated.dcp").write_bytes(b"user copy")
    old_outputs = [
        name
        for step in fpga_build.STEPS[1:]
        for name in (
            fpga_build.STEP_PRODUCES_CHECKPOINT[step],
            fpga_build.STEP_REPORT_PREFIX[step] + ".lineage.json",
            fpga_build.STEP_REPORT_PREFIX[step] + "_timing.rpt",
        )
    ]
    for name in old_outputs:
        (work / name).write_bytes(b"previous build")
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    monkeypatch.setenv("FROST_NORMAL_FETCH_LINES", "512")
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    if board == "vcu118":
        fpga_build.write_vcu118_netlist_config(
            work, vector=False, vlen=0, cpu_clock_hz=200_000_000, misaligned_hw=True
        )
    assert fpga_build.copy_results_to_main_work(
        source, work, "post_synth.dcp", "post_synth", board=board
    )
    assert (work / "post_synth.dcp").read_bytes() == b"new synthesis"
    assert (work / "unrelated.dcp").read_bytes() == b"user copy"
    assert not any((work / name).exists() for name in old_outputs)
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a: pytest.fail("used an old checkpoint")
    )
    if board == "x3":
        assert fpga_build.require_x3_netlist_configuration(work, 1, 30, 512)
        assert not fpga_build.run_step(tmp_path, board, "place", "Default", "unused")[0]
    else:
        assert fpga_build.read_vcu118_netlist_config(work) is None
        fpga_build.write_vcu118_netlist_config(
            work, vector=True, vlen=512, cpu_clock_hz=100_000_000, misaligned_hw=True
        )
        assert not (work / "final.dcp").exists()


def test_missing_synthesis_output_cannot_reuse_a_retained_worker_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty successful worker cannot replace a previously valid build."""
    worker = tmp_path / "vcu118/work_synth_Default"
    worker.mkdir(parents=True)
    work = tmp_path / "vcu118/work"
    work.mkdir()
    (worker / "post_synth.dcp").write_bytes(b"old synthesis")
    (worker / "stray.dcp").write_bytes(b"other")
    (work / "final.dcp").write_bytes(b"previous build")
    monkeypatch.setattr(fpga_build, "run_vivado_step", lambda *a: 0)
    assert not fpga_build.run_step(tmp_path, "vcu118", "synth", "Default", "unused")[0]
    assert not (work / "post_synth.dcp").exists()
    assert (work / "final.dcp").read_bytes() == b"previous build"


def test_failed_synthesis_leaves_the_previous_netlist_stamp(tmp_path: Path) -> None:
    """Without a promoted checkpoint, no netlist config is written."""
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    fpga_build.copy_results_to_main_work(source, dest, "post_synth.dcp", "post_synth")
    assert not (dest / fpga_build.X3_NETLIST_CONFIG_NAME).exists()


def _live_physopt_fixture(tmp_path: Path, **settings: Any) -> tuple[Path, Path]:
    """Model a running producer with a complete sweep and no stage sidecar."""
    source = _sweep_input(tmp_path, "post_place_physopt")
    worker = source.parent / "work_post_place_physopt_Sweep"
    worker.mkdir()
    consumed = fpga_build.capture_x3_input_lineage(source, "post_place.dcp")
    token = "a" * 32
    (worker / "phys_opt_launch.json").write_text(
        json.dumps(
            {
                "schema": "x3_physopt_launch_v1",
                "run_id": token,
                "parent": consumed.parent,
                "placement": consumed.placement,
            }
        )
    )
    with zipfile.ZipFile(worker / "phys_opt.dcp", "w") as archive:
        archive.writestr("netlist", "first completed sweep")
    (worker / "phys_opt_iteration.json").write_text(
        json.dumps(
            {
                "schema": "x3_physopt_iteration_v1",
                "run_id": token,
                "sweep": 1,
                "checkpoint_sha256": fpga_build.file_sha256(worker / "phys_opt.dcp"),
            }
        )
    )
    _write_stage_utilization(worker, "phys_opt", 42)
    stamp = source / fpga_build.X3_NETLIST_CONFIG_NAME
    config = json.loads(stamp.read_text())
    config["perf_counters"] = 0
    config.update(settings)
    stamp.write_text(json.dumps(config))
    _qualify_chain(source, "x3", "place")
    return source, worker


def test_physopt_tcl_publishes_completed_sweep_identity(tmp_path: Path) -> None:
    """The real Tcl producer binds its launch token to the exact finished DCP."""
    token = "b" * 32
    _run_physopt_sweep_model(tmp_path, "post_place_physopt", 0.012, launch_token=token)
    worker = tmp_path / "work_post_place_physopt_Sweep"
    record = json.loads((worker / "phys_opt_iteration.json").read_text())
    assert record == {
        "schema": "x3_physopt_iteration_v1",
        "run_id": token,
        "sweep": 1,
        "checkpoint_sha256": fpga_build.file_sha256(worker / "phys_opt.dcp"),
    }
    assert not (worker / "phys_opt_iteration.json.tmp").exists()
    assert not (tmp_path / "work/post_place_physopt.dcp.tmp").exists()


def test_live_physopt_snapshot_survives_source_replacement(tmp_path: Path) -> None:
    """Snapshot a completed sweep while its producer runs, without changing the source.

    Later source changes must not affect the snapshot.
    """
    source, worker = _live_physopt_fixture(tmp_path)
    before = {p: p.read_bytes() for p in source.parent.rglob("*") if p.is_file()}
    fork = tmp_path / "early_route"
    assert fpga_build.snapshot_x3_physopt(source, fork)
    assert all(p.read_bytes() == contents for p, contents in before.items())
    assert not (source / "post_place_physopt.lineage.json").exists()
    consumed = fpga_build.capture_x3_input_lineage(
        fork / "work", "post_place_physopt.dcp"
    )
    assert consumed is not None
    assert json.loads((fork / "work/physopt_snapshot.json").read_text())["sweep"] == 1
    assert (fork / "work/netlist_config.json").read_bytes() == (
        source / "netlist_config.json"
    ).read_bytes()
    (worker / "phys_opt.dcp").write_bytes(b"next sweep being written")
    (source / "post_place.dcp").write_bytes(b"a later placement")
    assert (
        fpga_build.capture_x3_input_lineage(fork / "work", "post_place_physopt.dcp")
        == consumed
    )


@pytest.mark.parametrize(
    "change",
    (
        "missing_launch",
        "missing_iteration",
        "wrong_token",
        "wrong_parent",
        "wrong_clock",
        "changed_config",
        "changed_checkpoint",
        "broken_zip",
        "existing_destination",
    ),
)
def test_physopt_snapshot_rejects_unqualified_or_incomplete_input(
    tmp_path: Path,
    change: str,
) -> None:
    """Require a completed sweep of the current placement and clock.

    Invalid input or an existing destination must fail without creating files.
    """
    source, worker = _live_physopt_fixture(tmp_path)
    fork = tmp_path / "early_route"
    if change == "missing_launch":
        (worker / "phys_opt_launch.json").unlink()
    elif change == "missing_iteration":
        (worker / "phys_opt_iteration.json").unlink()
    elif change == "wrong_token":
        path = worker / "phys_opt_iteration.json"
        path.write_text(path.read_text().replace("a" * 32, "b" * 32))
    elif change == "wrong_parent":
        (source / "post_place.dcp").write_bytes(b"new placement")
        _write_place_gate(source, bind=True)
    elif change == "wrong_clock":
        gate = source / "post_place_gate.txt"
        gate.write_text(gate.read_text().replace("3.103", "6.205"))
    elif change == "changed_config":
        stamp = source / fpga_build.X3_NETLIST_CONFIG_NAME
        stamp.write_text(
            json.dumps(json.loads(stamp.read_text()) | {"debug_ila": True})
        )
    elif change in ("changed_checkpoint", "broken_zip"):
        (worker / "phys_opt.dcp").write_bytes(b"incomplete ZIP data")
        if change == "broken_zip":
            path = worker / "phys_opt_iteration.json"
            record = json.loads(path.read_text())
            record["checkpoint_sha256"] = fpga_build.file_sha256(
                worker / "phys_opt.dcp"
            )
            path.write_text(json.dumps(record))
    else:
        fork.mkdir()
        (fork / "keep.txt").write_text("existing user output")
    assert not fpga_build.snapshot_x3_physopt(source, fork)
    if change == "existing_destination":
        assert (fork / "keep.txt").read_text() == "existing user output"
    else:
        assert not fork.exists()
    assert not (source / "post_place_physopt.lineage.json").exists()


@pytest.mark.parametrize("change", ("checkpoint", "iteration", "placement"))
def test_physopt_snapshot_detects_publication_during_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """A sweep, iteration record, or placement published mid-copy fails the snapshot."""
    source, worker = _live_physopt_fixture(tmp_path)
    fork = tmp_path / "early_route"
    original = fpga_build.shutil.copy2

    def copy_then_publish(src: Path, dst: Path) -> Any:
        result = original(src, dst)
        if src == worker / "phys_opt.dcp":
            if change == "checkpoint":
                src.write_bytes(b"new sweep")
            elif change == "iteration":
                path = worker / "phys_opt_iteration.json"
                path.write_text(path.read_text() + "\n")
            else:
                (source / "post_place.dcp").write_bytes(b"new placement")
                _write_place_gate(source, bind=True)
        return result

    monkeypatch.setattr(fpga_build.shutil, "copy2", copy_then_publish)
    assert not fpga_build.snapshot_x3_physopt(source, fork)
    assert not fork.exists()


def test_completed_physopt_stage_can_be_snapshotted_without_launch_manifest(
    tmp_path: Path,
) -> None:
    """A completed stage with valid provenance needs no launch record for a snapshot."""
    source, worker = _live_physopt_fixture(tmp_path)
    consumed = fpga_build.capture_x3_input_lineage(source, "post_place.dcp")
    (source / "post_place_physopt.dcp").write_bytes(
        (worker / "phys_opt.dcp").read_bytes()
    )
    assert fpga_build.bind_x3_output_lineage(
        source,
        "post_place_physopt",
        "post_place_physopt.dcp",
        worker / "phys_opt.dcp",
        consumed,
    )
    (worker / "phys_opt_launch.json").unlink()
    fork = tmp_path / "early_route"
    assert fpga_build.snapshot_x3_physopt(source, fork)
    assert (
        fpga_build.capture_x3_input_lineage(fork / "work", "post_place_physopt.dcp")
        is not None
    )


def test_route_sweep_uses_only_custom_build_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route sweep given build_dir runs its workers and writes its outputs there."""
    source, _worker = _live_physopt_fixture(tmp_path)
    fork = tmp_path / "early_route"
    assert fpga_build.snapshot_x3_physopt(source, fork)
    fleet = _VivadoFleet(monkeypatch, 2)
    result = fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "route",
        ["Explore", "Default"],
        "router",
        "unused",
        build_dir=fork,
        max_jobs=2,
        keep_temps=True,
    )
    assert result[0]
    assert all(path.parent == fork for path in fleet.attempts)
    assert (
        fpga_build.capture_x3_input_lineage(fork / "work", "post_route.dcp") is not None
    )
    assert not (source / "post_route.dcp").exists()


@pytest.mark.parametrize(
    "debug, counters, options",
    [
        (False, 0, []),
        (True, 1, []),
        (True, 0, [fpga_build.X3_DEBUG_ILA_OPTION, "--no-perf-counters"]),
        (False, 1, ["--perf-counters"]),
    ],
)
def test_snapshot_cli_isolates_route_bitstream_and_readme(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    debug: bool,
    counters: int,
    options: list[str],
) -> None:
    """--snapshot-physopt-from with --build-dir routes and writes the bitstream there.

    It builds no software and leaves the README alone.
    """
    source, _worker = _live_physopt_fixture(
        tmp_path, debug_ila=debug, perf_counters=counters
    )
    monkeypatch.setenv("FROST_DEBUG_ILA", str(int(not debug)))
    monkeypatch.setenv("FROST_PERF_COUNTERS", str(1 - counters))
    fork = tmp_path / "early_route"
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--start-at",
            "route",
            "--stop-after",
            "route",
            "--snapshot-physopt-from",
            str(source),
            "--build-dir",
            str(fork),
            *options,
        ],
    )
    calls = []

    def route(*_args: Any, **kwargs: Any) -> tuple[bool, float, str]:
        assert kwargs["build_dir"] == fork
        assert os.environ["FROST_DEBUG_ILA"] == str(int(debug))
        assert os.environ["FROST_PERF_COUNTERS"] == str(counters)
        assert (
            fpga_build.capture_x3_input_lineage(fork / "work", "post_place_physopt.dcp")
            is not None
        )
        calls.append("route")
        return True, 0.05, "final"

    def bitstream(*_args: Any, **kwargs: Any) -> bool:
        assert kwargs["build_dir"] == fork
        assert os.environ["FROST_DEBUG_ILA"] == str(int(debug))
        assert os.environ["FROST_PERF_COUNTERS"] == str(counters)
        calls.append("bitstream")
        return True

    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", route)
    monkeypatch.setattr(fpga_build, "generate_bitstream", bitstream)
    monkeypatch.setattr(
        fpga_build,
        "compile_hello_world",
        lambda *_: pytest.fail("unexpected software rebuild"),
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    monkeypatch.setattr(
        timing_util_summary,
        "update_readme_utilization",
        lambda *_: pytest.fail("reference README changed"),
    )
    fpga_build.main()
    assert calls == ["route", "bitstream"]


@pytest.mark.parametrize(
    "settings, options, diagnostic",
    [
        (
            {"debug_ila": False},
            [fpga_build.X3_DEBUG_ILA_OPTION],
            "requires a checkpoint",
        ),
        ({"debug_ila": 1}, [], "debug_ila must be a boolean"),
        ({"perf_counters": True}, [], "integer perf_counters"),
        ({"perf_counters": 2}, [], "perf_counters must be 0 or 1"),
        ({"perf_counters": 1}, ["--no-perf-counters"], "setting conflicts"),
        ({"perf_counters": 0}, ["--perf-counters"], "setting conflicts"),
        ({"normal_fetch_lines": 512}, [], "configuration differs"),
        ({"ddr_capacity_log2_bytes": 31}, [], "configuration differs"),
    ],
)
def test_snapshot_rejects_incompatible_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settings: dict[str, Any],
    options: list[str],
    diagnostic: str,
) -> None:
    """A qualified snapshot must also match the requested synthesis options."""
    source, _ = _live_physopt_fixture(tmp_path, **settings)
    fork = tmp_path / "fork"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--start-at",
            "route",
            "--snapshot-physopt-from",
            str(source),
            "--build-dir",
            str(fork),
            *options,
        ],
    )
    monkeypatch.setattr(
        fpga_build,
        "run_x3_step_directive_sweep",
        lambda *a, **k: pytest.fail("route ran"),
    )
    with pytest.raises(SystemExit):
        fpga_build.main()
    captured = capsys.readouterr()
    assert diagnostic in captured.out + captured.err
    assert not fork.exists()


def test_snapshot_reports_malformed_saved_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The saved configuration error takes precedence over a probe mismatch."""
    source, _ = _live_physopt_fixture(tmp_path)
    (source / fpga_build.X3_NETLIST_CONFIG_NAME).write_text("[]")
    _qualify_chain(source, "x3", "place")
    argv = ["build.py", "x3", "--start-at", "route", fpga_build.X3_DEBUG_ILA_OPTION]
    argv.extend(
        ["--snapshot-physopt-from", str(source), "--build-dir", str(tmp_path / "fork")]
    )
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert "must be a JSON object" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["phys_opt_launch.json", "phys_opt_iteration.json"])
def test_snapshot_rejects_non_object_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """Reject malformed producer records before copying any checkpoint."""
    source, worker = _live_physopt_fixture(tmp_path)
    (worker / name).write_text("[]")
    fork = tmp_path / "fork"
    assert not fpga_build.snapshot_x3_physopt(source, fork)
    assert "must be JSON objects" in capsys.readouterr().out
    assert not fork.exists()


def test_physopt_launch_allows_fork_only_after_this_runs_completed_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write a fresh launch record and require its completed sweep for a snapshot."""
    source, worker = _live_physopt_fixture(tmp_path)
    consumed = fpga_build.capture_x3_input_lineage(source, "post_place.dcp")
    fork = tmp_path / "early_route"

    def running(_command: list[str], *, cwd: Path) -> Any:
        assert cwd == worker
        launch = json.loads((cwd / "phys_opt_launch.json").read_text())
        assert launch["run_id"] != "a" * 32
        assert launch["parent"] == consumed.parent
        assert launch["placement"] == consumed.placement
        assert not (cwd / "phys_opt_iteration.json").exists()
        assert not fpga_build.snapshot_x3_physopt(source, fork)
        assert not (cwd / "phys_opt.dcp").exists()
        with zipfile.ZipFile(cwd / "phys_opt.dcp", "w") as archive:
            archive.writestr("netlist", "new completed sweep")
        (cwd / "phys_opt_iteration.json").write_text(
            json.dumps(
                {
                    "schema": "x3_physopt_iteration_v1",
                    "run_id": launch["run_id"],
                    "sweep": 1,
                    "checkpoint_sha256": fpga_build.file_sha256(cwd / "phys_opt.dcp"),
                }
            )
        )
        assert fpga_build.snapshot_x3_physopt(source, fork)
        # A failure after this sweep leaves the fork valid, and the main
        # directory's unfinished stage without provenance.
        return SimpleNamespace(returncode=1)

    _fake_vivado_run(monkeypatch, running)
    assert not fpga_build.run_step(
        tmp_path, "x3", "post_place_physopt", "Sweep", "unused"
    )[0]
    assert not (source / "post_place_physopt.lineage.json").exists()
    assert (
        fpga_build.capture_x3_input_lineage(fork / "work", "post_place_physopt.dcp")
        is not None
    )


def test_single_core_performance_flag_is_not_an_option(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--single-core-performance is not an option."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "x3", "--stop-after", "synth", "--single-core-performance"],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert (
        "unrecognized arguments: --single-core-performance" in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "overrides, publish",
    [
        ({}, True),
        ({"schema": "x3_netlist_config_v7"}, False),
        ({"schema": "x3_netlist_config_v6"}, False),
        ({"schema": "x3_netlist_config_v5"}, False),
        ({"schema": "x3_netlist_config_v4"}, False),
        ({"schema": "x3_netlist_config_v2", "single_core_performance": 0}, False),
        ({"schema": "x3_netlist_config_v2", "single_core_performance": 1}, False),
        ({"cpu_base_clock_hz": 300000000}, False),
        ({"cpu_clock_div": 2}, False),
        ({"ddr_capacity_log2_bytes": 36}, False),
        ({"debug_ila": True}, False),
        ({"perf_counters": 1}, False),
        ({"vector": False}, False),
        ({"vector_fp_lanes": 2}, False),
        ({"vector_fp_lanes": "4"}, False),
        ({"vector_fp_lanes": None}, False),
        ({"fp_switches": {**fpga_build.FP_SWITCHES, "FROST_ZFBFMIN": 0}}, False),
        ({"fp_switches": None}, False),
        ({"gty_rx_eq": "DFE"}, False),
        ({"gty_rx_eq": None}, False),
        ({"schema": "x3_netlist_config_v1"}, False),
        (None, False),
    ],
)
def test_resumed_build_uses_recorded_configuration_for_readme(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict | None,
    publish: bool,
) -> None:
    """The README refresh uses the netlist config recorded at synthesis.

    An older schema, missing config, or mismatched clock/DDR capacity stops
    the build before place or route.
    """
    work = _sweep_input(tmp_path, "place")
    if overrides is not None:
        config = {
            "schema": fpga_build.X3_NETLIST_SCHEMA,
            "vector_fp_lanes": 4,
            "cpu_base_clock_hz": 322265625,
            "cpu_clock_div": 1,
            "ddr_capacity_log2_bytes": 30,
            "fp_switches": fpga_build.FP_SWITCHES,
            "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
            **overrides,
        }
        (work / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(json.dumps(config))
    else:
        (work / fpga_build.X3_NETLIST_CONFIG_NAME).unlink()
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "x3", "--start-at", "place", "--stop-after", "place"],
    )
    monkeypatch.setattr(
        fpga_build,
        "run_x3_step_directive_sweep",
        lambda *_args, **_kwargs: (True, -1.0, "post_place"),
    )
    monkeypatch.setattr(
        fpga_build,
        "run_x3_default_place",
        lambda *_args, **_kwargs: (True, -1.0, "post_place"),
    )
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    calls: list[str] = []

    def record_publication(*_args: Any) -> bool:
        calls.append("publish")
        return True

    monkeypatch.setattr(
        timing_util_summary,
        "collect_all_board_utilization",
        lambda *_args, **_kwargs: {"x3": {}},
    )
    monkeypatch.setattr(
        timing_util_summary, "update_readme_utilization", record_publication
    )
    incompatible_configuration = overrides is None or any(
        key in overrides
        for key in (
            "schema",
            "cpu_base_clock_hz",
            "cpu_clock_div",
            "ddr_capacity_log2_bytes",
            "vector",
            "vector_fp_lanes",
            "fp_switches",
            "gty_rx_eq",
        )
    )
    if not incompatible_configuration:
        _qualify_chain(work, "x3", "opt")
    if incompatible_configuration:
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 1
    else:
        fpga_build.main()
    assert bool(calls) is publish


@pytest.mark.parametrize("evidence", ("congested", "missing", "malformed"))
def test_no_placement_falls_back_past_congestion_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    """Even the only timing-passing seed must have acceptable congestion evidence."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    candidates = _quick_route_candidates(tmp_path, 1)
    report = candidates[0].work_dir / "post_place_congestion.rpt"
    if evidence == "congested":
        report.write_text(
            (CONGESTION_FIXTURES / "x3_post_place_congestion.rpt").read_text()
        )
    elif evidence == "missing":
        report.unlink()
    else:
        report.write_text("not a Vivado congestion report\n")
    monkeypatch.setattr(
        fpga_build,
        "run_x3_place_quick_route_probes",
        lambda *_a, **_kw: pytest.fail("unqualified placement reached routing"),
    )
    assert fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused") is None
    assert candidates[0].congestion_vetoed
    assert not fpga_build.bind_x3_place_gate(candidates[0].work_dir)
    assert not fpga_build.require_x3_post_place_gate(candidates[0].work_dir)


@pytest.mark.parametrize(
    "wns,passed", ((-0.202, False), (-0.201, True), (-0.200, True), (-0.199, True))
)
def test_full_rate_qualification_follows_the_native_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wns: float, passed: bool
) -> None:
    """A WNS printed as -0.201 or better is bound; one printed as -0.202 is not."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    (tmp_path / "post_place.dcp").write_bytes(b"placement")
    _write_place_gate(tmp_path, wns, passed=passed)
    assert fpga_build.bind_x3_place_gate(tmp_path) is passed
    assert fpga_build.require_x3_post_place_gate(tmp_path) is passed


@pytest.mark.parametrize("change", ("bytes", "missing", "legacy_binding"))
def test_resume_requires_bound_congestion_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Resume must reject changed congestion reports and timing-only bindings."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    candidate = _quick_route_candidates(tmp_path, 1)[0]
    work = candidate.work_dir
    _write_place_gate(work, candidate.wns, bind=True)
    assert fpga_build.require_x3_post_place_gate(work)
    report = work / "post_place_congestion.rpt"
    if change == "bytes":
        report.write_text(report.read_text() + "\n")
    elif change == "missing":
        report.unlink()
    else:
        binding = work / "post_place_gate_binding.json"
        record = json.loads(binding.read_text())
        record["schema"] = "x3_post_place_gate_binding_v1"
        record.pop("congestion_sha256")
        record.pop("congestion_veto_level")
        binding.write_text(json.dumps(record))
    assert not fpga_build.require_x3_post_place_gate(work)


@pytest.mark.parametrize("result", ("pass", "error", "no_timing", "congestion"))
def test_single_survivor_must_complete_the_default_route_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    """A lone candidate gets the same probe requirement as a larger slate."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT", raising=False)
    candidates = _quick_route_candidates(tmp_path, 1)
    received = []

    def probe(_script: Path, runs: list[Any], _vivado: str, **_kw: Any) -> None:
        received.extend(runs)
        runs[0].quick_route_returncode = 1 if result == "error" else 0
        runs[0].quick_route_wns = None if result == "no_timing" else -0.15
        runs[0].quick_route_warning = result == "congestion"

    monkeypatch.setattr(fpga_build, "run_x3_place_quick_route_probes", probe)
    winner = fpga_build.select_x3_place_best_run(tmp_path, candidates, "unused")
    assert received == candidates
    assert winner is (candidates[0] if result in {"pass", "congestion"} else None)


@pytest.mark.parametrize(
    ("guided_congestion", "guided_route", "probe_warnings", "expected"),
    (
        (5, -0.05, (False, False), "Ordinary"),
        (0, -0.3, (False, False), "Ordinary"),
        (0, -0.05, (False, False), "LocalGuidance"),
        (0, -0.05, (True, False), "Ordinary"),
        (0, -0.05, (True, True), "LocalGuidance"),
        (0, -0.3, (True, True), "Ordinary"),
    ),
)
def test_default_guidance_competes_under_the_shared_congestion_and_route_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guided_congestion: int,
    guided_route: float,
    probe_warnings: tuple[bool, bool],
    expected: str,
) -> None:
    """The normal entry point cannot privilege the guided candidate's placed WNS."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT", raising=False)
    _VivadoFleet(monkeypatch, 2)
    work = _sweep_input(tmp_path, "place")

    def guidance(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        (work / "post_place.dcp").write_bytes(b"guided placement")
        _write_stage_utilization(work, "post_place", 42)
        (work / "post_place_timing.rpt").write_text(_timing_text("-0.05 -1.0 1"))
        (work / "post_place_vivado.log").write_text("guided Vivado log")
        (work / "post_place_recipe.json").write_text(
            json.dumps(
                {"post_opt_sha256": fpga_build.file_sha256(work / "post_opt.dcp")}
            )
        )
        (work / "post_place_reference.dcp").write_bytes(b"fresh reference")
        _write_place_gate(work, -0.05)
        if guided_congestion:
            (work / "post_place_congestion.rpt").write_text(
                (CONGESTION_FIXTURES / "x3_post_place_congestion.rpt").read_text()
            )
        return True, -0.05, "post_place"

    monkeypatch.setattr(fpga_build, "run_x3_guided_place_candidate", guidance)
    monkeypatch.setattr(
        fpga_build,
        "make_x3_place_sweep_candidates",
        lambda *_a, **_kw: [fpga_build.DirectiveSweepCandidate("Ordinary", 0.3)],
    )
    probed = []

    def probe(_script: Path, runs: list[Any], _vivado: str, *, max_jobs: int) -> None:
        assert max_jobs == 2
        for run in runs:
            probed.append(run.label)
            run.quick_route_returncode = 0
            run.quick_route_wns = guided_route if run.label == "LocalGuidance" else -0.1
            run.quick_route_warning = probe_warnings[
                0 if run.label == "LocalGuidance" else 1
            ]
            _write_probe_outputs(run.work_dir, "quick_route", run.quick_route_wns)
            if run.quick_route_warning:
                with (run.work_dir / "quick_route_vivado.log").open("a") as stream:
                    stream.write(fpga_build._ROUTER_CONGESTION_WARNING + "\n")

    monkeypatch.setattr(fpga_build, "run_x3_place_quick_route_probes", probe)
    success, wns, prefix = fpga_build.run_x3_default_place(
        tmp_path, "unused", max_jobs=2, keep_temps=True
    )
    assert success and prefix == "post_place"
    assert fpga_build.require_x3_post_place_gate(work)
    selection = json.loads((work / "post_place_selection.json").read_text())
    assert selection["selected"].startswith(expected)
    assert all(run["timing_gate_passed"] is True for run in selection["candidates"])
    assert ("LocalGuidance" in probed) is (guided_congestion < 5)
    assert (work / "post_place_recipe.json").exists() is (expected == "LocalGuidance")
    assert wns == (-0.05 if expected == "LocalGuidance" else -0.1)


@pytest.mark.parametrize(
    "damage",
    (
        None,
        "missing_log",
        "empty_log",
        "warning",
        "missing_status",
        "incomplete",
        "conflict",
        "ambiguous",
        "missing_timing",
        "checkpoint",
        "stale",
    ),
)
def test_route_probe_requires_complete_fresh_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str | None
) -> None:
    """Successful process exit cannot substitute for actual complete routing."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    fleet = _VivadoFleet(monkeypatch, 1)
    candidate = _quick_route_candidates(tmp_path, 1)[0]
    work = candidate.work_dir
    _write_probe_outputs(work, "quick_route")

    def probe(command: list[str], **kwargs: Any) -> Any:
        for name in ("timing.rpt", "status.rpt", "vivado.log"):
            assert not (work / f"quick_route_{name}").exists()
        process = fleet.popen(command, **kwargs)
        log = work / "quick_route_vivado.log"
        status = work / "quick_route_status.rpt"
        timing = work / "quick_route_timing.rpt"
        if damage in {"missing_log", "stale"}:
            log.unlink()
        elif damage == "empty_log":
            log.write_text("")
        elif damage == "warning":
            log.write_text(fpga_build._ROUTER_CONGESTION_WARNING)
        elif damage == "missing_status":
            status.unlink()
        elif damage == "incomplete":
            status.write_text(
                status.read_text().replace(
                    "# of fully routed nets............. :      274811",
                    "# of fully routed nets............. :      274810",
                )
            )
        elif damage == "conflict":
            status.write_text(
                status.read_text().replace(
                    "# of nets with routing errors.......... :           0",
                    "# of nets with routing errors.......... :           1",
                )
            )
        elif damage == "ambiguous":
            status.write_text(status.read_text() * 2)
        elif damage == "missing_timing":
            timing.unlink()
        elif damage == "checkpoint":
            (work / "post_place.dcp").write_bytes(b"changed during probe")
        return process

    monkeypatch.setattr(fpga_build.subprocess, "Popen", probe)
    fpga_build.run_x3_place_quick_route_probes(tmp_path, [candidate], "unused")
    accepted = damage in {None, "warning"}
    assert candidate.quick_route_returncode == (0 if accepted else -1)
    assert (candidate.quick_route_wns is not None) is accepted
    assert candidate.quick_route_warning is (damage == "warning")
    # Even a completed probe is only an input to selection, not a winner.
    assert not fpga_build.require_x3_post_place_gate(work)


@pytest.mark.parametrize(
    ("recorded_warning", "log_warning", "accepted"),
    (
        (False, False, True),
        (True, True, True),
        (False, True, False),
        (True, False, False),
        (None, False, False),
        (0, False, False),
    ),
)
def test_selected_probe_warning_must_match_its_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_warning: bool | int | None,
    log_warning: bool,
    accepted: bool,
) -> None:
    """A warning is allowed on resume, but the selected evidence must record it."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    (tmp_path / "post_place.dcp").write_bytes(b"selected placement")
    _write_place_gate(tmp_path)
    selection_path = tmp_path / "post_place_selection.json"
    selection = json.loads(selection_path.read_text())
    selection["candidates"][0]["quick_route_congestion_warning"] = recorded_warning
    selection_path.write_text(json.dumps(selection))
    if log_warning:
        with (tmp_path / "post_place_quick_route_vivado.log").open("a") as stream:
            stream.write(fpga_build._ROUTER_CONGESTION_WARNING + "\n")
    assert fpga_build.bind_x3_place_gate(tmp_path) is accepted
    assert fpga_build.require_x3_post_place_gate(tmp_path) is accepted


@pytest.mark.parametrize(
    "name",
    (
        "post_place_selection.json",
        "post_place_quick_route_timing.rpt",
        "post_place_quick_route_status.rpt",
        "post_place_quick_route_vivado.log",
    ),
)
@pytest.mark.parametrize("missing", (False, True))
def test_selected_placement_requires_unchanged_probe_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, missing: bool
) -> None:
    """Lost or replaced selection/probe bytes invalidate downstream resume."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "3")
    (tmp_path / "post_place.dcp").write_bytes(b"selected placement")
    _write_place_gate(tmp_path, bind=True)
    assert fpga_build.require_x3_post_place_gate(tmp_path)
    path = tmp_path / name
    if missing:
        path.unlink()
    else:
        path.write_text(path.read_text() + "\n")
    assert not fpga_build.require_x3_post_place_gate(tmp_path)


def test_disabled_probes_need_explicit_override_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior probe waiver cannot silently become the default next time."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", "0")
    (tmp_path / "post_place.dcp").write_bytes(b"unprobed placement")
    _write_place_gate(tmp_path, bind=True)
    assert fpga_build.require_x3_post_place_gate(tmp_path)
    monkeypatch.delenv("FROST_PLACE_QUICK_ROUTE_COUNT")
    assert not fpga_build.require_x3_post_place_gate(tmp_path)


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("FROST_PLACE_QUICK_ROUTE_COUNT", "-1"),
        ("FROST_PLACE_QUICK_ROUTE_COUNT", "bad"),
        ("FROST_PLACE_CONGESTION_VETO_LEVEL", "4"),
        ("FROST_PLACE_CONGESTION_VETO_LEVEL", "bad"),
    ),
)
def test_invalid_selection_settings_fail_before_build(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """Configuration errors must not cost a native implementation run."""
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["build.py", "x3"])
    monkeypatch.setattr(
        fpga_build, "compile_hello_world", lambda *_a: pytest.fail("build started")
    )
    with pytest.raises(SystemExit) as error:
        fpga_build.main()
    assert error.value.code == 2


def test_placement_sweep_rejects_changed_post_opt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Candidates cannot compete after the shared input changes mid-sweep."""
    fleet = _VivadoFleet(monkeypatch, 1)
    work = _sweep_input(tmp_path, "place")

    def place(command: list[str], **kwargs: Any) -> Any:
        process = fleet.popen(command, **kwargs)
        (work / "post_opt.dcp").write_bytes(b"replacement netlist")
        return process

    monkeypatch.setattr(fpga_build.subprocess, "Popen", place)
    assert not fpga_build.run_x3_step_directive_sweep(
        tmp_path, "place", ["Explore"], "placer", "unused", max_jobs=1
    )[0]
    assert not (work / "post_place_gate_binding.json").exists()


@pytest.mark.parametrize("divider", ("1", "2"))
@pytest.mark.parametrize("vector", (None, "0", "1", "invalid"))
def test_vcu118_ddr_clock_and_capacity_contract(
    tmp_path: Path, divider: str, vector: str | None
) -> None:
    """Execute the BD script and compare its clocks and aperture with the build."""
    harness = tmp_path / "bd.tcl"
    harness.write_text(
        _DDR_BD_STUBS
        + r"""
proc create_bd_port {args} {
    set index [lsearch -exact $args -freq_hz]
    if {$index >= 0} {puts "CLOCK [lindex $args end] [lindex $args [expr {$index+1}]]"}
    return [lindex $args end]
}
proc assign_bd_address {args} {
    set index [lsearch -exact $args -target_address_space]
    if {[lindex $args [expr {$index+1}]] eq "S00_AXI"} {
        set index [lsearch -exact $args -range]
        puts "CAPACITY [lindex $args [expr {$index+1}]]"
    }
}
source [lindex $argv 0]
create_vcu118_ddr_bd
"""
    )
    design = REPO_ROOT / "fpga/build/vcu118_ddr_bd.tcl"
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("FROST_CPU_CLK_DIV", "FROST_VECTOR")
    }
    env["FROST_CPU_CLK_DIV"] = divider
    if vector is not None:
        env["FROST_VECTOR"] = vector
    result = subprocess.run(
        ["tclsh", str(harness), str(design)],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    if divider != "1":
        assert result.returncode != 0
        assert "fixed CPU clock" in result.stderr
        return
    if vector == "invalid":
        assert result.returncode != 0
        assert "FROST_VECTOR must be 0 or 1" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    clock = (
        fpga_build.VCU118_VECTOR_CLOCK_FREQ
        if vector == "1"
        else fpga_build.BOARD_CONFIG["vcu118"]["clock_freq"]
    )
    assert f"CLOCK cpu_clk {clock}\n" in result.stdout
    assert f"CLOCK jtag_clk {clock // 4}\n" in result.stdout
    capacity = fpga_build.board_ddr_capacity_log2_bytes(design)
    assert capacity == 31
    assert f"CAPACITY 0x{1 << capacity:08x}\n" in result.stdout


@pytest.mark.parametrize(
    "options", (["--cpu-clock-div", "2"], ["--clock-freq", "240000000"])
)
def test_vcu118_rejects_unsupported_clock_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
) -> None:
    """Unsupported clock selections fail before starting Vivado."""
    monkeypatch.delenv("FROST_DDR_CAPACITY_LOG2_BYTES", raising=False)
    monkeypatch.setattr(sys, "argv", ["build.py", "vcu118", *options])
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    expected = (
        "only supported for x3"
        if options[0] == "--cpu-clock-div"
        else "unrecognized arguments"
    )
    assert expected in capsys.readouterr().err


@pytest.fixture(params=("groups", "no_groups"))
def platform(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a test with and without POSIX process groups and signal names."""
    if request.param == "no_groups":
        monkeypatch.delattr(fpga_build.os, "killpg", raising=False)
        monkeypatch.delattr(fpga_build.signal, "SIGHUP", raising=False)
        monkeypatch.delattr(fpga_build.signal, "SIGKILL", raising=False)
    return str(request.param)


class _StuckLauncher:
    """A Vivado launcher process that does not exit until it is signalled."""

    def __init__(
        self,
        waits_before_exit: int | None = None,
        *,
        exit_code: int = 0,
        ignores_terminate: bool = False,
        pid: int | None = None,
    ) -> None:
        self.waits_before_exit = waits_before_exit
        self.exit_code = exit_code
        self.ignores_terminate = ignores_terminate
        if pid is not None:
            self.pid = pid
        self.waits = 0
        self.terminated = False
        self.killed = False
        self.returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.waits += 1
        if self.killed:
            self.returncode = -9
        elif self.terminated and not self.ignores_terminate:
            self.returncode = -15
        elif self.waits_before_exit is not None and self.waits > self.waits_before_exit:
            self.returncode = self.exit_code
        if self.returncode is None:
            raise subprocess.TimeoutExpired("vivado", timeout or 0)
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def _launch_stuck_vivado(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launcher: _StuckLauncher,
    log_text: str,
) -> int:
    """Run run_vivado_step against a fake launcher, advancing 60 s per clock read."""
    clock = iter(range(0, 10_000, 60))

    def popen(*_args: Any, **_kwargs: Any) -> _StuckLauncher:
        (tmp_path / "vivado.log").write_text(log_text)
        return launcher

    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    monkeypatch.setattr(fpga_build.time, "monotonic", lambda: float(next(clock)))
    return fpga_build.run_vivado_step(["vivado"], tmp_path)


def test_stuck_launcher_is_given_two_minutes_before_it_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grace period after the session's exit line, on a simulated clock."""
    # Each wait on the launcher moves the clock a second. The exit after 4,000
    # waits only ends the loop if the launcher is never signalled.
    launcher = _StuckLauncher(waits_before_exit=4000)
    original_wait = launcher.wait
    now = 0.0

    def wait(timeout: float | None = None) -> int:
        nonlocal now
        now += 1.0
        return original_wait(timeout)

    def popen(*_args: Any, **_kwargs: Any) -> _StuckLauncher:
        (tmp_path / "vivado.log").write_text(_DONE_LOG)
        return launcher

    launcher.wait = wait  # type: ignore[method-assign]
    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    monkeypatch.setattr(fpga_build, "time", SimpleNamespace(monotonic=lambda: now))
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 0
    # The first wait sees the exit line; the launcher is ended just over two
    # minutes of the clock later.
    assert launcher.terminated or launcher.killed
    assert 121 < now <= 125


@pytest.mark.parametrize(("marker", "expected"), (("** DONE", 0), ("", 1)))
def test_launcher_outliving_vivado_is_terminated_and_judged_by_done_marker(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    marker: str,
    expected: int,
) -> None:
    """A launcher alive long after "Exiting Vivado" is ended; "** DONE" decides."""
    launcher = _StuckLauncher()
    log = f"{marker}\nINFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n"
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, log) == expected
    assert launcher.terminated or launcher.killed
    assert "launcher did not exit" in capsys.readouterr().out


def test_exit_marker_cleared_by_a_log_rewrite_restarts_the_grace_period(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker from an earlier step that Vivado overwrites does not start the clock."""
    log = tmp_path / "vivado.log"
    stale = "** DONE\nINFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n"
    launcher = _StuckLauncher(waits_before_exit=5)

    original_wait = launcher.wait

    def wait(timeout: float | None = None) -> int:
        if launcher.waits == 1:
            log.write_text("Running route\n")
        if launcher.waits == 3:
            log.write_text(stale)
        return original_wait(timeout)

    launcher.wait = wait  # type: ignore[method-assign]
    clock = iter(range(0, 10_000, 100))

    def popen(*_args: Any, **_kwargs: Any) -> _StuckLauncher:
        log.write_text(stale)
        return launcher

    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    monkeypatch.setattr(fpga_build.time, "monotonic", lambda: float(next(clock)))
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 0
    assert not launcher.terminated and not launcher.killed


def test_echoed_done_command_does_not_count_as_done(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Vivado echoes the script's puts command behind a hash; only a real line counts."""
    launcher = _StuckLauncher()
    log = (
        '#     puts "** DONE - synthesis complete"\n'
        "INFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n"
    )
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, log) == 1
    assert launcher.terminated or launcher.killed


def test_real_launcher_group_is_ended_with_its_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrapper that spawns Vivado without exec leaves nothing running."""
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "launcher.sh"
    script.write_text(
        "#!/bin/bash\n"
        "trap '' TERM\n"
        f"sleep 300 & echo $! > {pid_file}\n"
        "printf '** DONE\\nINFO: Exiting Vivado at now...\\n' > vivado.log\n"
        "wait\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(fpga_build, "VIVADO_EXIT_GRACE_S", 0.0)
    monkeypatch.setattr(fpga_build, "VIVADO_POLL_S", 0.3)
    assert fpga_build.run_vivado_step([str(script)], tmp_path) == 0
    child = int(pid_file.read_text())
    try:
        child_fd = os.pidfd_open(child)
    except ProcessLookupError:
        return
    try:
        if not select.select([child_fd], [], [], 30)[0]:
            fpga_build.signal.pidfd_send_signal(child_fd, fpga_build.signal.SIGKILL)
            pytest.fail("the launcher's descendant survived")
    finally:
        os.close(child_fd)


def test_launcher_still_running_before_vivado_exits_is_left_alone(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without "Exiting Vivado" in the log a long step keeps its launcher."""
    launcher = _StuckLauncher(waits_before_exit=50)
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, "Running route\n") == 0
    assert not launcher.terminated and not launcher.killed


def test_launcher_exiting_within_the_grace_period_is_not_terminated(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launcher that follows Vivado out promptly keeps its own exit code."""
    launcher = _StuckLauncher(waits_before_exit=1)
    log = "** DONE\nINFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n"
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, log) == 0
    assert not launcher.terminated and not launcher.killed


def test_interrupted_vivado_step_kills_its_launcher(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C during a step stops the launcher, as subprocess.run() does."""

    class Interrupted(_StuckLauncher):
        def wait(self, timeout: float | None = None) -> int:
            if not self.killed:
                raise KeyboardInterrupt
            return -9

    launcher = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        _launch_stuck_vivado(tmp_path, monkeypatch, launcher, "Running route\n")
    assert launcher.killed


_DONE_LOG = "** DONE\nINFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n"


def test_without_groups_a_launcher_that_ignores_terminate_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without process groups the launcher is terminated first, then killed."""
    monkeypatch.delattr(fpga_build.os, "killpg", raising=False)
    launcher = _StuckLauncher(ignores_terminate=True)
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, _DONE_LOG) == 0
    assert launcher.terminated and launcher.killed


def test_without_groups_a_launcher_that_obeys_terminate_is_not_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launcher that exits on terminate() needs no kill()."""
    monkeypatch.delattr(fpga_build.os, "killpg", raising=False)
    launcher = _StuckLauncher()
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, _DONE_LOG) == 0
    assert launcher.terminated and not launcher.killed


def test_with_groups_the_group_is_killed_before_the_launcher_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The group signal is sent while the launcher still owns its process id."""
    launcher = _StuckLauncher(pid=4242)
    calls: list[tuple[int, int, int | None]] = []

    def killpg(pid: int, sig: int) -> None:
        calls.append((pid, sig, launcher.returncode))
        launcher.killed = True

    monkeypatch.setattr(fpga_build.os, "killpg", killpg, raising=False)
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, _DONE_LOG) == 0
    assert calls == [(4242, fpga_build.signal.SIGKILL, None)]


def test_interrupt_after_the_launcher_was_reaped_signals_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reaped launcher's process id may belong to another process by then."""
    launcher = _StuckLauncher(pid=4242)
    calls: list[int] = []

    def killpg(pid: int, _sig: int) -> None:
        calls.append(pid)

    def reaped_then_interrupted(process: Any, *_args: Any) -> int:
        process.returncode = 0
        raise KeyboardInterrupt

    monkeypatch.setattr(fpga_build.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(fpga_build, "_wait_for_vivado", reaped_then_interrupted)
    monkeypatch.setattr(fpga_build.subprocess, "Popen", lambda *_a, **_k: launcher)
    with pytest.raises(KeyboardInterrupt):
        fpga_build.run_vivado_step(["vivado"], tmp_path)
    assert calls == []
    assert not launcher.killed


def _keep_log_in_place(monkeypatch: pytest.MonkeyPatch, log: Path) -> None:
    """Make removing ``log`` fail, as when another process holds it open."""
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == log:
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_log_that_cannot_be_removed_does_not_decide_the_step(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markers in an old log that stays in place do not count while it is unchanged."""
    log = tmp_path / "vivado.log"
    log.write_text(_DONE_LOG)
    _keep_log_in_place(monkeypatch, log)
    launcher = _StuckLauncher(waits_before_exit=40, exit_code=1)
    clock = iter(range(0, 100_000, 60))
    monkeypatch.setattr(fpga_build.subprocess, "Popen", lambda *_a, **_k: launcher)
    monkeypatch.setattr(fpga_build.time, "monotonic", lambda: float(next(clock)))
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 1
    assert not launcher.terminated and not launcher.killed


def test_rewritten_log_decides_the_step_after_a_failed_removal(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once Vivado has rewritten the log its own markers count again."""
    log = tmp_path / "vivado.log"
    log.write_text(_DONE_LOG)
    _keep_log_in_place(monkeypatch, log)
    launcher = _StuckLauncher()
    original_wait = launcher.wait

    def wait(timeout: float | None = None) -> int:
        if launcher.waits == 2:
            log.write_text("Running opt\n" + _DONE_LOG)
        return original_wait(timeout)

    launcher.wait = wait  # type: ignore[method-assign]
    clock = iter(range(0, 100_000, 60))
    monkeypatch.setattr(fpga_build.subprocess, "Popen", lambda *_a, **_k: launcher)
    monkeypatch.setattr(fpga_build.time, "monotonic", lambda: float(next(clock)))
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 0
    assert launcher.terminated or launcher.killed


def _fail_vivado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_text: str, returncode: int = 1
) -> int:
    """Run run_vivado_step against a launcher that exits at once with a failure."""
    launcher = SimpleNamespace(wait=lambda timeout=None: returncode)

    def popen(*_args: Any, **_kwargs: Any) -> Any:
        (tmp_path / "vivado.log").write_text(log_text)
        return launcher

    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    return fpga_build.run_vivado_step(["vivado"], tmp_path)


def test_failed_step_without_error_or_exit_line_reports_abnormal_end(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A log that stops mid-run names the abnormal end and its last line."""
    log = "Running route\nPhase 4 Rip-up And Reroute\n\n"
    assert _fail_vivado(tmp_path, monkeypatch, log) == 1
    output = capsys.readouterr().out
    assert "ended abnormally" in output
    assert "exited with code 1" in output
    assert "Phase 4 Rip-up And Reroute" in output


@pytest.mark.parametrize(
    "log",
    (
        "Running route\nERROR: [Route 35-1] Router failed\n",
        "Running route\nINFO: Exiting Vivado at Tue Nov  3 13:37:14 2026...\n",
    ),
)
def test_failed_step_with_error_or_exit_line_is_not_called_abnormal(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    log: str,
) -> None:
    """Vivado's own error or exit line explains the failure; add nothing."""
    assert _fail_vivado(tmp_path, monkeypatch, log) == 1
    assert "ended abnormally" not in capsys.readouterr().out


def test_successful_step_prints_no_abnormal_end_note(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only a non-zero exit triggers the log check."""
    assert _fail_vivado(tmp_path, monkeypatch, "Running route\n", returncode=0) == 0
    assert capsys.readouterr().out == ""


def test_normal_step_starts_a_session_only_where_there_are_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """A step that exits at once works with and without process groups."""
    seen: dict[str, Any] = {}

    def popen(command: list[str], **kwargs: Any) -> Any:
        seen.update(kwargs)
        return SimpleNamespace(wait=lambda timeout=None: 0)

    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 0
    assert seen.get("start_new_session", False) == (platform == "groups")


def test_failed_step_with_unreadable_log_says_so(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing log still yields a message instead of an exception."""
    launcher = SimpleNamespace(wait=lambda timeout=None: 1)
    monkeypatch.setattr(fpga_build.subprocess, "Popen", lambda *_a, **_k: launcher)
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 1
    assert "cannot be read" in capsys.readouterr().out


def test_child_run_exit_line_does_not_end_the_vivado_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child run's ``Exiting Vivado`` copied into the parent log is not the parent's exit."""
    child_echo = (
        "INFO: [Common 17-206] Exiting Vivado at Fri Nov 13 15:07:46 2026...\n"
        "[Fri Nov 13 15:07:47 2026] axi_bram_ctrl_0_synth_1 finished\n"
        "[Fri Nov 13 15:07:47 2026] Waiting for ddr4_c2_synth_1 to finish...\n"
    )
    assert not fpga_build.vivado_log_ends_with_exit(child_echo)
    parent_log = (
        child_echo
        + "** DONE\nINFO: [Common 17-206] Exiting Vivado at Fri Nov 13 16:00:00 2026...\n\n"
    )
    assert fpga_build.vivado_log_ends_with_exit(parent_log)
    assert not fpga_build.vivado_log_ends_with_exit("")

    # The launcher runs through several watchdog polls, each a grace period
    # apart, before returning the parent session's own exit status.
    log = tmp_path / "vivado.log"
    launcher = _StuckLauncher(waits_before_exit=3, exit_code=7)
    original_wait = launcher.wait

    def wait(timeout: float | None = None) -> int:
        if launcher.waits == launcher.waits_before_exit:
            log.write_text(parent_log)
        return original_wait(timeout)

    def popen(*_args: Any, **_kwargs: Any) -> _StuckLauncher:
        log.write_text(child_echo)
        return launcher

    launcher.wait = wait  # type: ignore[method-assign]
    grace = fpga_build.VIVADO_EXIT_GRACE_S
    monkeypatch.setattr(fpga_build.subprocess, "Popen", popen)
    monkeypatch.setattr(
        fpga_build,
        "time",
        SimpleNamespace(monotonic=lambda: launcher.waits * (grace + 1)),
    )
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == 7
    assert not launcher.terminated and not launcher.killed


def test_caught_error_before_done_succeeds_under_stuck_launcher(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caught placement ERROR lines before ``** DONE`` do not fail a stuck launcher."""
    log = (
        "Phase 4.1 Post Commit Optimization\n"
        "ERROR: [Vivado 12-1409] Cannot set LOC and BEL property of instance(s)\n"
        "FROST_LOCAL_PLACE pair=9 attempts=21 legal=5 no qualifying move\n"
        "** DONE - place_design complete with directive: ExtraTimingOpt\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:10:00 2026...\n"
    )
    launcher = _StuckLauncher()
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, log) == 0
    assert launcher.terminated or launcher.killed


def test_live_parent_session_with_trailing_child_exit_line_is_not_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live parent session is not killed when a child exit line sits at EOF."""
    if not Path("/proc").is_dir():
        pytest.skip("requires /proc process inspection")
    child_exit = "INFO: [Common 17-206] Exiting Vivado at child end...\n"
    release = tmp_path / "release"
    script = tmp_path / "parent_session.py"
    script.write_text(
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "signal.alarm(120)\n"
        "with open('vivado.log', 'w') as log:\n"
        f"    log.write({child_exit!r})\n"
        "    log.flush()\n"
        f"    while not Path({release.name!r}).exists():\n"
        "        time.sleep(0.02)\n"
        "    log.write('** DONE\\nINFO: [Common 17-206] Exiting Vivado at parent end...\\n')\n"
        "    log.flush()\n"
        "sys.exit(7)\n"
    )
    session_is_alive = fpga_build._vivado_session_is_alive
    grace: float = fpga_build.VIVADO_EXIT_GRACE_S
    observations = 0

    def observe_session(
        process: subprocess.Popen[bytes], log_path: Path
    ) -> bool | None:
        nonlocal observations
        at_child_exit = (
            observations < 3
            and log_path.is_file()
            and log_path.read_text() == child_exit
        )
        alive: bool | None = session_is_alive(process, log_path)
        if at_child_exit:
            observations += 1
            if observations == 3:
                release.touch()
        return alive

    # Leave the child marker at EOF through two checks a grace period apart.
    # After release, the watchdog's clock advances at its normal rate.
    monkeypatch.setattr(fpga_build, "_vivado_session_is_alive", observe_session)
    monkeypatch.setattr(
        fpga_build,
        "time",
        SimpleNamespace(
            monotonic=lambda: time.monotonic() + (grace + 1) * observations
        ),
    )
    monkeypatch.setattr(fpga_build, "VIVADO_POLL_S", 0.02)
    assert fpga_build.run_vivado_step([sys.executable, str(script)], tmp_path) == 7


def test_crashed_parent_session_under_stuck_launcher_terminates_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the parent session exits without an exit marker, a stuck wrapper is ended."""
    if not Path("/proc").is_dir():
        pytest.skip("requires /proc process inspection")
    ready = tmp_path / "ready"
    child = tmp_path / "session.py"
    child.write_text(
        "import signal, sys\n"
        "from pathlib import Path\n"
        "signal.alarm(60)\n"
        "with open('vivado.log', 'w') as log:\n"
        "    log.write('Running synth\\n')\n"
        "    log.flush()\n"
        f"    Path({ready.name!r}).touch()\n"
        "    sys.stdin.buffer.read(1)\n"
        "sys.exit(7)\n"
    )
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text('#!/bin/bash\n"$1" "$2"\nread -r -t 60\nexit 7\n')
    wrapper.chmod(0o755)

    session_is_alive = fpga_build._vivado_session_is_alive
    saw_ready_alive = False

    def observe_session(
        process: subprocess.Popen[bytes], log_path: Path
    ) -> bool | None:
        nonlocal saw_ready_alive
        alive: bool | None = session_is_alive(process, log_path)
        if alive is True and ready.exists() and not saw_ready_alive:
            saw_ready_alive = True
            assert process.stdin is not None
            process.stdin.write(b"\n")
            process.stdin.flush()
        return alive

    real_popen = fpga_build.subprocess.Popen
    launched: list[subprocess.Popen[bytes]] = []

    def record_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(
            *args, stdin=subprocess.PIPE, **kwargs
        )
        launched.append(proc)
        return proc

    monkeypatch.setattr(fpga_build, "_vivado_session_is_alive", observe_session)
    monkeypatch.setattr(fpga_build.subprocess, "Popen", record_popen)
    grace = fpga_build.VIVADO_EXIT_GRACE_S
    clock = iter(range(10))
    monkeypatch.setattr(
        fpga_build, "time", SimpleNamespace(monotonic=lambda: next(clock) * (grace + 1))
    )
    monkeypatch.setattr(fpga_build, "VIVADO_POLL_S", 0.02)
    try:
        assert (
            fpga_build.run_vivado_step(
                [str(wrapper), sys.executable, str(child)], tmp_path
            )
            == 1
        )
    finally:
        for proc in launched:
            if proc.poll() is None:
                fpga_build._signal_launcher(proc, kill=True)
                proc.wait(timeout=60)
            assert proc.stdin is not None
            proc.stdin.close()
    assert saw_ready_alive
    assert len(launched) == 1
    assert launched[0].returncode == -fpga_build.signal.SIGKILL


@pytest.mark.parametrize("exit_code", (1, 2))
def test_non_zero_process_exit_is_preserved_even_with_done_and_exit_markers(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
) -> None:
    """A launcher that exits non-zero is never turned into success by log markers."""
    assert _fail_vivado(tmp_path, monkeypatch, _DONE_LOG, returncode=exit_code) == (
        exit_code
    )


@pytest.mark.parametrize(
    "failure_log",
    (
        "Running synth\nERROR: [Synth 8-605] undriven pin\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:00 2026...\n",
        "** DONE\nERROR: [DRC 23-20] Rule violation\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:00 2026...\n",
        "** DONE\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:00 2026...\n"
        "[Sun Nov 15 08:00:01 2026] jtag_axi_0_synth_1 finished\n"
        "Command: synth_design -top x3_frost\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:05:00 2026...\n",
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:00 2026...\n"
        "[Sun Nov 15 08:00:01 2026] jtag_axi_0_synth_1 finished\n"
        "ERROR: [Common 17-69] Command failed: IP synthesis run x3_nic_gty_wiz_synth_1 "
        "did not complete: synth_design ERROR!\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:02 2026...\n",
        "Command: synth_design -top x3_frost\n"
        "ERROR: [Common 17-345] A valid license was not found for feature 'Synthesis'\n"
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:03 2026...\n",
    ),
)
def test_error_tcl_and_license_failures_fail_under_normal_and_stuck_launchers(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_log: str,
) -> None:
    """Post-DONE ERROR lines, Tcl errors, license failures and child DONEs fail."""
    assert _fail_vivado(tmp_path, monkeypatch, failure_log, returncode=1) == 1
    assert "ended abnormally" not in capsys.readouterr().out

    launcher = _StuckLauncher()
    assert _launch_stuck_vivado(tmp_path, monkeypatch, launcher, failure_log) == 1
    assert launcher.terminated or launcher.killed
    assert "ended abnormally" not in capsys.readouterr().out


def test_killed_process_after_child_ip_exit_reports_abnormal_end(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A SIGKILL mid-synthesis after child IP runs still reports an abnormal end."""
    log = (
        "INFO: [Common 17-206] Exiting Vivado at Sun Nov 15 08:00:00 2026...\n"
        "[Sun Nov 15 08:00:01 2026] jtag_axi_0_synth_1 finished\n"
        "Start Technology Mapping\n"
    )
    assert _fail_vivado(tmp_path, monkeypatch, log, returncode=-9) == -9
    output = capsys.readouterr().out
    assert "ended abnormally" in output
    assert "exited with code -9" in output
    assert "Start Technology Mapping" in output


def test_killed_process_before_rewriting_stale_log_reports_abnormal_end(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unrewritten stale log does not suppress the abnormal-end note."""
    log = tmp_path / "vivado.log"
    log.write_text(_DONE_LOG)
    _keep_log_in_place(monkeypatch, log)
    launcher = SimpleNamespace(wait=lambda timeout=None: -9)
    monkeypatch.setattr(fpga_build.subprocess, "Popen", lambda *_a, **_k: launcher)
    assert fpga_build.run_vivado_step(["vivado"], tmp_path) == -9
    output = capsys.readouterr().out
    assert "before rewriting" in output
    assert "ended abnormally" in output


@pytest.mark.parametrize("sig_name", ("SIGTERM", "SIGHUP"))
def test_step_timeout_signal_kills_launcher_group_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig_name: str
) -> None:
    """SIGTERM and SIGHUP timeouts kill the step's process group and raise SystemExit."""
    sig = getattr(fpga_build.signal, sig_name)
    original_handler = fpga_build.signal.getsignal(sig)
    killpg_calls: list[tuple[int, int, int | None]] = []

    class TimedOut(_StuckLauncher):
        def wait(self, timeout: float | None = None) -> int:
            if not self.killed:
                os.kill(os.getpid(), sig)
            return -9

    launcher = TimedOut(pid=5150)

    def killpg(pid: int, sent_sig: int) -> None:
        killpg_calls.append((pid, sent_sig, launcher.returncode))
        launcher.killed = True

    monkeypatch.setattr(fpga_build.os, "killpg", killpg, raising=False)
    with pytest.raises(SystemExit) as stopped:
        _launch_stuck_vivado(tmp_path, monkeypatch, launcher, "Running synth\n")
    assert stopped.value.code == 128 + int(sig)
    assert killpg_calls == [(5150, fpga_build.signal.SIGKILL, None)]
    assert fpga_build.signal.getsignal(sig) == original_handler


@pytest.fixture
def dtm_constraint_model(tmp_path: Path) -> Path:
    """Model the register, clock and constraint queries of the debug transport."""
    if shutil.which("tclsh") is None:
        pytest.skip("requires tclsh")
    harness = tmp_path / "run_boundary.tcl"
    harness.write_text(
        r"""
set case_name [lindex $argv 0]
set target_tcl [lindex $argv 1]

array set cell_ref {}
array set pin_cell {}
array set pin_ref {}
array set pin_clk {}
array set clk_period {cpu_clk 3.103 soc_clk 6.206 dbg_hub_tck 33.333}

proc add_cell {name {ref FDRE}} {
    global cell_ref
    set cell_ref($name) $ref
}
proc add_pin {name cell ref {clk ""}} {
    global pin_cell pin_ref pin_clk
    set pin_cell($name) $cell
    set pin_ref($name) $ref
    if {$clk ne ""} { set pin_clk($name) $clk }
}
proc add_flop {name clk} {
    add_cell $name FDRE
    add_pin "$name/C" $name C $clk
    add_pin "$name/D" $name D ""
}

# Unrelated debug-hub BSCANE2 must never be matched by the DTM clock lookup.
add_cell "dbg_hub/inst/bscan_inst" BSCANE2
add_pin "dbg_hub/inst/bscan_inst/INTERNAL_TCK" "dbg_hub/inst/bscan_inst" INTERNAL_TCK dbg_hub_tck

if {$case_name ne "zero_bscan"} {
    add_cell "sub/bscan_dtmcs" BSCANE2
    if {$case_name ne "zero_internal_tck"} {
        add_pin "sub/bscan_dtmcs/INTERNAL_TCK" "sub/bscan_dtmcs" INTERNAL_TCK ""
    }
    if {$case_name ne "one_bscan"} {
        add_cell "sub/bscan_dmi" BSCANE2
        if {$case_name ne "zero_internal_tck"} {
            add_pin "sub/bscan_dmi/INTERNAL_TCK" "sub/bscan_dmi" INTERNAL_TCK ""
        }
    }
}
if {$case_name eq "many_bscan"} {
    add_cell "dup/bscan_dmi" BSCANE2
    add_pin "dup/bscan_dmi/INTERNAL_TCK" "dup/bscan_dmi" INTERNAL_TCK ""
}
if {$case_name eq "many_internal_tck"} {
    add_pin "sub/bscan_dmi/INTERNAL_TCK_2" "sub/bscan_dmi" INTERNAL_TCK ""
}

set dtm "sub/frost/soc/u_dtm"
if {$case_name ne "zero_req_toggle_pin"} {
    add_flop "$dtm/req_toggle_q_reg" ""
}
if {$case_name in {partial_tck wrong_period}} {
    set pin_clk(sub/bscan_dtmcs/INTERNAL_TCK) existing
    set pin_clk($dtm/req_toggle_q_reg/C) existing
    set clk_period(existing) 100.0
    if {$case_name eq "wrong_period"} {
        set pin_clk(sub/bscan_dmi/INTERNAL_TCK) existing
        set clk_period(existing) 101.0
    }
}
if {$case_name eq "many_req_toggle_pin"} {
    add_flop "dup/u_dtm/req_toggle_q_reg" ""
}
if {$case_name ne "zero_req_seen_pin"} {
    add_flop "$dtm/req_seen_q_reg" cpu_clk
}
if {$case_name eq "many_req_seen_pin"} {
    add_flop "dup/u_dtm/req_seen_q_reg" cpu_clk
}
if {$case_name ne "zero_req_sync1"} {
    add_flop "$dtm/req_sync1_reg" cpu_clk
}
add_flop "$dtm/ack_toggle_q_reg" cpu_clk
add_flop "$dtm/ack_sync1_reg" ""
if {$case_name eq "many_ack_sync1"} {
    add_flop "dup/u_dtm/ack_sync1_reg" ""
}

foreach {name clock} {cancel_q {} cancel_sync1 cpu_clk cancel_sync2 cpu_clk cancel_ack_sync1 {}} {
    if {$case_name ne "zero_$name"} {
        add_flop "$dtm/${name}_reg" $clock
    }
    if {$case_name eq "many_$name"} {
        add_flop "dup/u_dtm/${name}_reg" $clock
    }
    if {$case_name eq "replicated_cancel" && $name in {cancel_q cancel_sync2}} {
        add_flop "$dtm/${name}_reg_replica" $clock
    }
}

for {set i 0} {$i < 2} {incr i} { add_flop "$dtm/req_op_q_reg\[$i\]" "" }
for {set i 0} {$i < 7} {incr i} { add_flop "$dtm/req_addr_q_reg\[$i\]" "" }
set req_data_n [expr {$case_name eq "missing_req_payload" ? 31 : ($case_name eq "extra_req_payload" ? 33 : 32)}]
for {set i 0} {$i < $req_data_n} {incr i} { add_flop "$dtm/req_data_q_reg\[$i\]" "" }

set resp_data_n [expr {$case_name eq "missing_resp_payload" ? 31 : 32}]
for {set i 0} {$i < $resp_data_n} {incr i} { add_flop "$dtm/resp_data_q_reg\[$i\]" cpu_clk }
set resp_op_n [expr {$case_name eq "common_clock_with_resp_op" ? 2 : ($case_name eq "many_resp_op" ? 3 : 0)}]
for {set i 0} {$i < $resp_op_n} {incr i} { add_flop "$dtm/resp_op_q_reg\[$i\]" cpu_clk }

if {$case_name in {async_cpu_boundary bad_async_pair_pres zero_async_ar_valid many_async_ar_valid}} {
    add_cell "sub/frost/soc/gen_memory_cdc/u_fifo" LUT6
    add_flop "sub/frost/soc/rst_core_reg" soc_clk
    add_flop "sub/frost/soc/rst_core_reg_replica" soc_clk
    if {$case_name in {async_cpu_boundary bad_async_pair_pres}} {
        set skip_one [expr {$case_name eq "bad_async_pair_pres"}]
        foreach pair {fabric_reset debug_reset sysreset_reset ndmreset_reset} {
            foreach chain {reset_a reset_b peer_a peer_b} {
                for {set s 0} {$s < 5} {incr s} {
                    if {$skip_one} { set skip_one 0; continue }
                    set cname "sub/frost/soc/gen_clock_resets.$pair/$chain/chain_q_reg\[$s\]"
                    add_cell $cname FDPE
                    add_pin "$cname/PRE" $cname PRE ""
                }
            }
        }
    }
    if {$case_name ne "zero_async_ar_valid"} {
        add_flop "sub/frost/cpu/cluster_memory/memory_fabric/master/ar_valid_q_reg" cpu_clk
    }
    if {$case_name eq "many_async_ar_valid"} {
        add_flop "dup/cpu/cluster_memory/memory_fabric/master/ar_valid_q_reg" cpu_clk
    }
}

proc eval_filter {props expr_text} {
    dict with props {
        set rewritten $expr_text
        regsub -all {([A-Z_]+)\s*=~\s*"([^"]*)"} $rewritten {[string match "\2" $\1]} rewritten
        regsub -all {([A-Z_]+)\s*==\s*"([^"]*)"} $rewritten {($\1 eq "\2")} rewritten
        regsub -all {([A-Z_]+)\s*==\s*([A-Za-z0-9_]+)} $rewritten {($\1 eq "\2")} rewritten
        return [expr $rewritten]
    }
}

proc get_cells {args} {
    global cell_ref
    set filt ""
    for {set i 0} {$i < [llength $args]} {incr i} {
        if {[lindex $args $i] eq "-filter"} { incr i; set filt [lindex $args $i] }
    }
    set out [list]
    foreach name [lsort [array names cell_ref]] {
        set props [dict create NAME $name REF_NAME $cell_ref($name)]
        if {$filt eq "" || [eval_filter $props $filt]} { lappend out $name }
    }
    return $out
}

proc get_pins {args} {
    global pin_cell pin_ref
    set filt ""
    set objs ""
    set has_objs 0
    for {set i 0} {$i < [llength $args]} {incr i} {
        set a [lindex $args $i]
        if {$a eq "-filter"} { incr i; set filt [lindex $args $i] }
        if {$a eq "-of_objects"} { incr i; set objs [lindex $args $i]; set has_objs 1 }
    }
    set out [list]
    foreach name [lsort [array names pin_cell]] {
        if {$has_objs && [lsearch -exact $objs $pin_cell($name)] < 0} { continue }
        set props [dict create NAME $name REF_PIN_NAME $pin_ref($name)]
        if {$filt eq "" || [eval_filter $props $filt]} { lappend out $name }
    }
    return $out
}

proc get_clocks {args} {
    global pin_clk
    set objs [lindex $args end]
    set out [list]
    foreach p $objs {
        if {[info exists pin_clk($p)] && $pin_clk($p) ne ""} {
            if {[lsearch -exact $out $pin_clk($p)] < 0} { lappend out $pin_clk($p) }
        }
    }
    return $out
}

proc create_clock {args} {
    global pin_cell pin_clk clk_period
    set idx_n [lsearch -exact $args -name]
    set name [lindex $args [expr {$idx_n + 1}]]
    set idx_p [lsearch -exact $args -period]
    set period [lindex $args [expr {$idx_p + 1}]]
    set pins [lindex $args end]
    set clk_period($name) $period
    foreach p $pins { set pin_clk($p) $name }
    foreach p [array names pin_cell] {
        if {[string match "*/u_dtm/*" $p] && [string match "*/C" $p] && ![info exists pin_clk($p)]} {
            set pin_clk($p) $name
        }
    }
    puts "CREATE_CLOCK $name $period PINS=[lsort $pins]"
}

proc get_property {prop obj} {
    global clk_period
    if {$prop eq "PERIOD"} { return $clk_period($obj) }
    error "unsupported property $prop"
}

proc set_max_delay {args} {
    set idx_f [lsearch -exact $args -from]
    set from_v [lindex $args [expr {$idx_f + 1}]]
    set idx_t [lsearch -exact $args -to]
    set to_v [lindex $args [expr {$idx_t + 1}]]
    set datapath [lsearch -exact $args -datapath_only]
    if {$datapath < 0} {error "Missing -datapath_only on a boundary delay"}
    set val [lindex $args [expr {$datapath + 1}]]
    puts [format "MAX_DELAY %.4f FROM_N=%d TO_N=%d FROM=%s TO=%s" $val [llength $from_v] [llength $to_v] $from_v $to_v]
    if {$to_v eq "cpu_dtm_tck" && [llength $from_v] > 1} {
        puts "RESP_PAYLOAD_COUNT=[llength $from_v]"
    }
}

proc set_false_path {args} {
    puts "FALSE_PATH $args"
}

source $target_tcl
"""
    )
    return harness


@pytest.mark.parametrize(
    "case, ok, expected_substr",
    (
        ("common_clock", True, "MAX_DELAY 4.6545"),
        ("common_clock_with_resp_op", True, "RESP_PAYLOAD_COUNT=34"),
        (
            "async_cpu_boundary",
            True,
            "MAX_DELAY 2.4824 FROM_N=1 TO_N=1 FROM=cpu_clk TO=soc_clk",
        ),
        ("bad_async_pair_pres", False, "expected 80 async reset pair PRE pins"),
        ("zero_req_toggle_pin", False, "req_toggle_q_reg/C"),
        ("many_req_toggle_pin", False, "req_toggle_q_reg/C"),
        ("zero_req_seen_pin", False, "req_seen_q_reg/C"),
        ("many_req_seen_pin", False, "req_seen_q_reg/C"),
        ("partial_tck", False, "shared 100 ns"),
        ("wrong_period", False, "shared 100 ns"),
        ("zero_bscan", False, "two BSCANE2 cells"),
        ("one_bscan", False, "two BSCANE2 cells"),
        ("many_bscan", False, "two BSCANE2 cells"),
        ("zero_internal_tck", False, "two BSCANE2 INTERNAL_TCK pins"),
        ("many_internal_tck", False, "two BSCANE2 INTERNAL_TCK pins"),
        ("zero_req_sync1", False, "one toggle flop and one sync1/D pin"),
        ("many_ack_sync1", False, "one toggle flop and one sync1/D pin"),
        *(
            (f"{count}_{name}", False, "one cancel source and one sync1/D pin")
            for name in ("cancel_q", "cancel_sync1", "cancel_sync2", "cancel_ack_sync1")
            for count in ("zero", "many")
        ),
        ("missing_req_payload", False, "2 req_op_q, 7 req_addr_q, and 32 req_data_q"),
        ("extra_req_payload", False, "2 req_op_q, 7 req_addr_q, and 32 req_data_q"),
        ("missing_resp_payload", False, "32 resp_data_q cells"),
        ("many_resp_op", False, "at most 2 resp_op_q"),
        ("zero_async_ar_valid", False, "ar_valid_q_reg/C"),
        ("many_async_ar_valid", False, "ar_valid_q_reg/C"),
    ),
)
def test_x3_cpu_clock_boundary_tcl_constraints_and_loud_lookup_failures(
    dtm_constraint_model: Path, case: str, ok: bool, expected_substr: str
) -> None:
    """X3 cpu_clock_boundary.tcl bounds toggles vs payloads and fails on bad lookups."""
    boundary_tcl = REPO_ROOT / "boards/x3/constr/cpu_clock_boundary.tcl"
    result = subprocess.run(
        ["tclsh", str(dtm_constraint_model), case, str(boundary_tcl)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if ok:
        assert result.returncode == 0, (case, result.stdout, result.stderr)
        assert expected_substr in result.stdout
        assert (
            "CREATE_CLOCK cpu_dtm_tck 100.0 "
            "PINS={sub/bscan_dmi/INTERNAL_TCK sub/bscan_dtmcs/INTERNAL_TCK}"
            in result.stdout
            or "CREATE_CLOCK cpu_dtm_tck 100.0 "
            "PINS=sub/bscan_dmi/INTERNAL_TCK sub/bscan_dtmcs/INTERNAL_TCK"
            in result.stdout
        )
        assert "MAX_DELAY 2.4824 FROM_N=1 TO_N=1" in result.stdout
        for src, dst in (
            ("cancel_q", "cancel_sync1"),
            ("cancel_sync2", "cancel_ack_sync1"),
        ):
            dtm = "sub/frost/soc/u_dtm"
            assert (
                f"MAX_DELAY 2.4824 FROM_N=1 TO_N=1 FROM={dtm}/{src}_reg "
                f"TO={dtm}/{dst}_reg/D"
            ) in result.stdout
        assert "MAX_DELAY 4.6545 FROM_N=41 TO_N=1" in result.stdout
        assert "FALSE_PATH -hold" not in result.stdout
        if case == "async_cpu_boundary":
            assert "FALSE_PATH -to " in result.stdout
            assert (
                "gen_clock_resets.fabric_reset/reset_a/chain_q_reg[0]/PRE"
                in result.stdout
            )
    else:
        assert result.returncode != 0, (case, result.stdout, result.stderr)
        assert expected_substr in (result.stdout + result.stderr)


def test_dtm_handshake_bounds_match_on_both_boards(
    tmp_path: Path, dtm_constraint_model: Path
) -> None:
    """Both boards bound every first-stage DTM handshake input from its RTL driver."""
    rtl = (REPO_ROOT / "hw/rtl/cpu_and_mem/debug/dtm_core.sv").read_text()
    first_stages = set(
        re.findall(r'\(\* ASYNC_REG = "TRUE" \*\) logic (\w+_sync1)\b', rtl)
    )
    crossings = {
        (launch, capture)
        for capture, launch in re.findall(r"(?m)^\s*(\w+) <= (\w+);", rtl)
        if capture in first_stages
    }
    assert first_stages and {capture for _, capture in crossings} == first_stages
    expected = sorted(("2.4824", launch, capture) for launch, capture in crossings)

    vcu118_xdc = (REPO_ROOT / "boards/vcu118/constr/vcu118.xdc").read_text()
    start = vcu118_xdc.index("set fast_period ")
    end = vcu118_xdc.index(
        "set_max_delay -datapath_only [expr {1.5 * $fast_period}]", start
    )
    vcu118_bounds = tmp_path / "vcu118_dtm.tcl"
    vcu118_bounds.write_text(
        "set core_clk cpu_clk\nset tck cpu_dtm_tck\nset clk_period(cpu_dtm_tck) 50.0\n"
        + vcu118_xdc[start:end]
    )
    for bounds in (
        REPO_ROOT / "boards/x3/constr/cpu_clock_boundary.tcl",
        vcu118_bounds,
    ):
        result = subprocess.run(
            [
                "tclsh",
                str(dtm_constraint_model),
                "common_clock",
                str(bounds),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        observed = re.findall(
            r"(?m)^MAX_DELAY (\S+) FROM_N=1 TO_N=1 "
            r"FROM=\S*/u_dtm/(\w+)_reg TO=\S*/u_dtm/(\w+)_reg/D$",
            result.stdout,
        )
        assert sorted(observed) == expected, bounds.name

    # Implementation can replicate the cancel launch registers.
    result = subprocess.run(
        ["tclsh", str(dtm_constraint_model), "replicated_cancel", str(vcu118_bounds)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr

    def parse_replicated_cancel(output: str) -> dict[str, set[str]]:
        delay_lines = [
            line
            for line in output.splitlines()
            if line.startswith("MAX_DELAY 2.4824 FROM_N=2 TO_N=1 ")
        ]
        assert len(delay_lines) == 2, output
        sources_by_dest: dict[str, set[str]] = {}
        for line in delay_lines:
            match = re.fullmatch(
                r"MAX_DELAY 2\.4824 FROM_N=2 TO_N=1 "
                r"FROM=\{?([^}]+)\}?\s+TO=(\S+)",
                line,
            )
            assert match is not None, line
            sources_by_dest[match.group(2)] = set(match.group(1).split())
        return sources_by_dest

    dtm = "sub/frost/soc/u_dtm"
    expected_replicated = {
        f"{dtm}/cancel_sync1_reg/D": {
            f"{dtm}/cancel_q_reg",
            f"{dtm}/cancel_q_reg_replica",
        },
        f"{dtm}/cancel_ack_sync1_reg/D": {
            f"{dtm}/cancel_sync2_reg",
            f"{dtm}/cancel_sync2_reg_replica",
        },
    }
    assert parse_replicated_cancel(result.stdout) == expected_replicated
    reversed_output = (
        "MAX_DELAY 2.4824 FROM_N=2 TO_N=1 "
        f"FROM={{{dtm}/cancel_q_reg_replica {dtm}/cancel_q_reg}} "
        f"TO={dtm}/cancel_sync1_reg/D\n"
        "MAX_DELAY 2.4824 FROM_N=2 TO_N=1 "
        f"FROM={{{dtm}/cancel_sync2_reg_replica {dtm}/cancel_sync2_reg}} "
        f"TO={dtm}/cancel_ack_sync1_reg/D\n"
    )
    assert parse_replicated_cancel(reversed_output) == expected_replicated
    wrong_hierarchy = reversed_output.replace(
        f"{dtm}/cancel_q_reg_replica", "sub/other/u_dtm/cancel_q_reg_replica"
    )
    assert parse_replicated_cancel(wrong_hierarchy) != expected_replicated


def test_utilization_cli_distinguishes_empty_from_rejected_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject stray files and a stale completion record without updating the README."""
    work = tmp_path / "x3/work"
    work.mkdir(parents=True)
    assert timing_util_summary.main(tmp_path) == 0
    assert "No utilization reports found" in capsys.readouterr().out
    _write_stage_utilization(work, "post_place", 42)
    assert timing_util_summary.main(tmp_path) == 1
    assert "Cannot verify utilization reports" in capsys.readouterr().err
    _record_stage(work, "post_place")
    (work / "post_place_util.rpt").unlink()
    assert timing_util_summary.main(tmp_path) == 1
    assert "Cannot verify utilization reports" in capsys.readouterr().err


@pytest.mark.parametrize("stage", fpga_build.STEP_REPORT_PREFIX.values())
def test_standalone_utilization_uses_completed_stage(
    tmp_path: Path, stage: str
) -> None:
    """Only matching products from the reference build can update the table."""
    work = tmp_path / "x3/work"
    work.mkdir(parents=True)
    _write_stage_utilization(work, "final", 999)
    _write_stage_utilization(work, stage, 42)
    _record_stage(work, stage)
    collect = timing_util_summary.collect_all_board_utilization
    assert collect(tmp_path)["x3"]["luts_used"] == 42
    (work / f"{stage}.dcp").write_text("unrelated")
    assert not collect(tmp_path)
    config = work / fpga_build.X3_NETLIST_CONFIG_NAME
    config.write_text(
        json.dumps({**json.loads(config.read_text()), "cpu_clock_div": 2})
    )
    fpga_build.record_reports(work, "x3", stage)
    assert not collect(tmp_path)


@pytest.mark.parametrize("quick_route_count", (0, 3))
@pytest.mark.parametrize("problem", ["setup", "hold", "pulse"])
def test_route_tie_prefers_clean_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    quick_route_count: int,
) -> None:
    """Rounded equal values cannot hide a failing endpoint in any group."""
    monkeypatch.setenv("FROST_CPU_CLK_DIV", "1")
    monkeypatch.setenv("FROST_PLACE_QUICK_ROUTE_COUNT", str(quick_route_count))
    _VivadoFleet(monkeypatch, 2)
    work = _sweep_input(tmp_path, "route")
    real_extract = fpga_build.extract_timing_from_report
    route_report = f"{fpga_build.STEP_REPORT_PREFIX['route']}_timing.rpt"
    delegated_paths: list[Path] = []
    faked_paths: list[Path] = []

    def timing(path: Path) -> Any:
        if path.name != route_report or not path.parent.name.startswith("work_route_"):
            delegated_paths.append(path)
            return real_extract(path)
        faked_paths.append(path)
        first = "Aggressive" not in str(path)
        return fpga_build.parse_timing(
            _timing_text(
                f"-0.000 -0.000 {int(first and problem == 'setup')}",
                hold=int(first and problem == "hold"),
                pulse=int(first and problem == "pulse"),
            )
        )

    monkeypatch.setattr(fpga_build, "extract_timing_from_report", timing)
    assert fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "route",
        ["Explore", "AggressiveExplore"],
        "router",
        "unused",
        max_jobs=2,
    ) == (True, 0.0, "final")
    assert "AggressiveExplore" in (work / "final.dcp").read_text()
    assert len(faked_paths) == 2
    if quick_route_count:
        assert work / "post_place_quick_route_timing.rpt" in delegated_paths
    else:
        assert delegated_paths == []


def test_router_reaps_launcher_after_session_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead session with a stuck launcher must release its worker slot."""
    fleet = _VivadoFleet(monkeypatch, 2)
    fleet.ignore_sigterm.add(0)
    monkeypatch.setattr(fpga_build, "VIVADO_EXIT_GRACE_S", 1)
    monkeypatch.setattr(
        fpga_build, "_vivado_session_is_alive", lambda *_: fleet.tick == 0
    )
    _sweep_input(tmp_path, "route")
    assert fpga_build.run_x3_step_directive_sweep(
        tmp_path,
        "route",
        ["Explore", "AggressiveExplore"],
        "router",
        "unused",
        max_jobs=2,
    )[0]
    assert fleet.signals == [(fleet.processes[0].pid, fpga_build.signal.SIGKILL)]
    assert fleet.processes[0].reaped


def test_retry_cannot_reuse_worker_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful launcher without fresh files cannot publish an old result."""
    work = _sweep_input(tmp_path, "opt")
    worker = work.parent / "work_opt_Default"
    worker.mkdir()
    prefix = fpga_build.STEP_REPORT_PREFIX["opt"]
    _write_stage_utilization(worker, prefix, 42)
    (worker / f"{prefix}.dcp").write_text("old")
    (worker / "phys_opt_best.dcp").write_text("old")

    def empty(_command: list[str], cwd: Path) -> int:
        assert not list(cwd.iterdir())
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", empty)
    assert not fpga_build.run_step(tmp_path, "x3", "opt", "Default", "unused")[0]
    assert not (work / f"{prefix}.dcp").exists()


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_replaced_synthesis_invalidates_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str
) -> None:
    """Replacing the root must invalidate downstream products on either board."""
    work = tmp_path / "work"
    worker = tmp_path / "worker"
    worker.mkdir()
    work.mkdir()
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    name = (
        fpga_build.X3_NETLIST_CONFIG_NAME
        if board == "x3"
        else fpga_build.VCU118_NETLIST_CONFIG_NAME
    )
    (work / name).write_text("old")
    _qualify_chain(work, board, "route", final=True)
    fpga_build.verify_stage(work, board, "final.dcp")
    (work / "post_synth.dcp").write_text("changed")
    with pytest.raises(ValueError):
        fpga_build.verify_stage(work, board, "final.dcp")
    (worker / "post_synth.dcp").write_text("new")
    _write_stage_utilization(worker, "post_synth", 42)
    assert fpga_build.copy_results_to_main_work(
        worker, work, "post_synth.dcp", "post_synth", board=board
    )
    assert list(work.glob("*.dcp")) == [work / "post_synth.dcp"]
    assert not list(work.glob("*.stage.json"))


@pytest.mark.parametrize("failing", [0, 1])
def test_timing_summary_matches_the_rounded_endpoint_decision(failing: int) -> None:
    """Both consumers must honor endpoint counts when all margins display zero."""
    report = _timing_text(f"-0.000 -0.000 {failing}")
    assert fpga_build.timing_met(fpga_build.parse_timing(report)) == (failing == 0)
    assert timing_util_summary.extract_timing_summary(report)["timing_met"] == (
        failing == 0
    )


def _run_timing_check(
    tmp_path: Path, model: str, case: str, expected_error: str | None
) -> None:
    """Run a build check with mock Vivado objects and require the intended outcome."""
    harness = tmp_path / "timing_check.tcl"
    harness.write_text(
        r"""
set case [lindex $argv 0]
proc timing_path {pin {bound 0.0} {margin 0.125}} {
    set id path[incr ::path_count]
    set ::property_ENDPOINT_PIN($id) $pin
    set ::property_REQUIREMENT($id) $bound
    set ::property_SLACK($id) $margin
    return $id
}
proc get_property {name object} {
    if {$name eq "NAME"} {return $object}
    return [set ::property_${name}($object)]
}
"""
        + model
    )
    result = subprocess.run(
        ["tclsh", str(harness), case],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if expected_error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0, result.stdout
        assert expected_error in result.stderr


@pytest.mark.parametrize(
    "case, expected_error",
    [
        ("valid", None),
        ("missing_raw", "Missing raw protection on gate4"),
        ("missing_transport", "Missing transport protection on gate4"),
        ("extra_load", "Unapproved transitive DDR mask fanout"),
        ("missing_min", "Incomplete DDR min paths from s1"),
        ("missing_max", "Incomplete DDR max paths from dist1"),
        ("tied_enable", None),
        ("checked_enable", None),
        ("untied_enable", "Incomplete DDR min paths from dist1"),
        ("lone_enable", "Incomplete DDR min paths from dist1"),
    ],
)
def test_ddr_isolation_tcl(
    tmp_path: Path, case: str, expected_error: str | None
) -> None:
    """Check both boards with five gates split across two distribution registers.

    The enable cases give one distribution register a block RAM write enable
    whose upper bit has no setup or hold arc, as in a RAMB36E2 written one bit
    wide. That pin may go untimed only when it shares the net of a checked pin
    of the same cell; a pin with a check is always timed.
    """
    model = r"""
source fpga/build/ddr_isolation.tcl
proc get_cells {args} {
    if {[lindex $args 0] eq "-of_objects"} {return [file dirname [lindex $args 1]]}
    switch -glob -- [lindex $args end] {
        *frost_processor/ddr_boundary* {return boundary}
        *mask_q_reg* {return raw}
        *release_q_reg* {return {r0 r1 r2 r3}}
        *sample_q_reg* {return {s0 s1}}
        *distribution_q_reg* {return {dist0 dist1}}
        *ddr_hold_q_reg* {return {h0 h1 h2 h3 h4 h5 h6 h7 h8 h9 h10 h11 h12 h13 h14 h15}}
        default {error "Unexpected cells $args"}
    }
}
proc filter {objects condition} {
    switch -- $condition {
        {NAME =~ "*sample_q_reg[0]"} {return [lindex $objects 0]}
        {NAME =~ "*sample_q_reg[1]"} {return [lindex $objects 1]}
        {NAME !~ "*release_q_reg[0]/D"} {return [lrange $objects 1 end]}
        default {error "Unexpected filter $condition"}
    }
}
array set direct {raw/Q {s0/D lut/I} s0/Q s1/D s1/Q {dist0/D dist1/D}}
array set net {}
proc get_nets {args} {
    set object [lindex $args end]
    if {[info exists ::net($object)]} {return $::net($object)}
    return $object
}
proc get_clocks {option pin} {
    return [dict get {raw/C cpu divided_clock_by_4 div4} $pin]
}
proc get_ports {port} {return $port}
proc set_false_path {kind source to pins} {
    if {$::env(FROST_RVY) && $::board eq "vcu118"} {
        if {$to ne "-to" || [llength $pins] != 16 || ![string match h0/CLR [lindex $pins 0]]} {
            error "Incorrect hold exception $pins"
        }
        lappend ::async $source
    }
}
proc get_pins {args} {
    if {$args eq "u_clock_gen/u_mmcm/LOCKED"} {return $args}
    if {$args eq "gen_real_ddr.ddr_subsystem/ddr_subsys_i/ui_reset"} {return ui_reset}
    set cells [lindex $args end-2]
    switch -- [lindex $args end] {
        {REF_PIN_NAME =~ "o_controls[*]"} {return {gate0 gate1 gate2 gate3 gate4}}
        {DIRECTION == IN} {return $::direct($cells)}
        {REF_PIN_NAME == CLR || REF_PIN_NAME == PRE} {return {raw/PRE r0/CLR r1/CLR r2/CLR r3/CLR}}
        {REF_PIN_NAME == D && NAME !~ "*ddr_hold_q_reg[0]/D"} {
            return [lmap cell [lrange $cells 1 end] {format %s/D $cell}]
        }
        default {
            if {![regexp {^REF_PIN_NAME == (D|Q|C|CLR)$} [lindex $args end] -> pin]} {
                error "Unexpected pins $args"
            }
            return [lmap cell $cells {format %s/%s $cell $pin}]
        }
    }
}

array set drivers {
    gate0 {raw dist0} gate1 {raw dist0} gate2 {raw dist0}
    gate3 {raw dist1} gate4 {raw dist1}
}
if {$case eq "missing_raw"} {set drivers(gate4) dist1}
if {$case eq "missing_transport"} {set drivers(gate4) raw}
proc all_fanin {args} {
    if {"-to" in $args || "-flat" ni $args || "-startpoints_only" ni $args} {
        error "Invalid all_fanin arguments $args"
    }
    set cells $::drivers([lindex $args end])
    if {"-only_cells" in $args} {return $cells}
    return [lmap cell $cells {format %s/C $cell}]
}
array set leaves {
    gate0 a/D gate1 b/D gate2 c/D gate3 d/D gate4 e/D
    raw/Q {s0/D a/D b/D c/D d/D e/D}
    dist0/Q {a/D b/D c/D} dist1/Q {d/D e/D}
}
if {$case eq "extra_load"} {lappend leaves(raw/Q) extra/D}
array set unchecked {}
set enables {d/D e/D}
if {[string match *_enable $case]} {
    if {$case ne "lone_enable"} {lappend leaves(dist1/Q) {ram/WEA[0]}}
    lappend leaves(dist1/Q) {ram/WEA[1]}
    set net(ram/WEA\[0\]) we
    set net(ram/WEA\[1\]) [expr {$case eq "untied_enable" ? "other" : "we"}]
    if {$case ne "checked_enable"} {set unchecked(ram/WEA\[1\]) 1}
    set enables $leaves(dist1/Q)
    if {$case eq "tied_enable"} {set enables {d/D e/D {ram/WEA[0]}}}
}
# One object stands for the arc collection; its TYPE is the list of types.
proc get_timing_arcs {args} {
    if {[lindex $args end-1] ne "-to"} {error "Invalid get_timing_arcs arguments $args"}
    set pin [lindex $args end]
    set arcs arcs[incr ::arc_count]
    set ::property_TYPE($arcs) [expr {
        [info exists ::unchecked($pin)] ? "wire wire" : "wire setup hold"}]
    return $arcs
}
proc all_fanout {args} {
    if {"-from" in $args || "-flat" ni $args || "-endpoints_only" ni $args} {
        error "Invalid all_fanout arguments $args"
    }
    return $::leaves([lindex $args end])
}
proc get_timing_paths {args} {
    set options [lsearch -all -inline -not -exact $args -quiet]
    set from [dict get $options -from]
    set sinks [dict get $options -to]
    set delay [dict get $options -delay_type]
    if {[string match */Q $from]} {error "Invalid timing startpoint $from"}
    set source [regsub {/C$} $from ""]
    if {$source ni {raw s0 s1 dist0 dist1 cpu div4}} {error "Unexpected launch $source"}
    set ::checked($source,$delay) [lsort $sinks]
    # A pin without a setup or hold arc never ends a path.
    set sinks [lmap pin $sinks {expr {[info exists ::unchecked($pin)] ? [continue] : $pin}}]
    if {($::case eq "missing_min" && $source eq "s1" && $delay eq "min") ||
        ($::case eq "missing_max" && $source eq "dist1" && $delay eq "max")} {
        set sinks [lrange $sinks 1 end]
    }
    return [lmap pin $sinks {timing_path $pin}]
}
foreach {board ::env(FROST_RVY)} {x3 0 vcu118 0 vcu118 1} {
    set async {}
    foreach stage {link opt final} {
        array unset checked
        frost_ddr::check $board $stage
        if {$::env(FROST_RVY) && ([lsort $async] ne {cpu_reset u_clock_gen/u_mmcm/LOCKED ui_reset} ||
            [llength $checked(div4,max)] != 15 || [llength $checked(cpu,min)] == 0)} {
            error "Incomplete VCU118 reset checks"
        }
        foreach {source sinks} [list \
            raw s0/D s0 s1/D s1 {dist0/D dist1/D} dist0 {a/D b/D c/D} dist1 $enables
        ] {
            foreach delay {min max} {
                if {$checked($source,$delay) ne $sinks} {error "Wrong $source $delay endpoints"}
            }
        }
    }
}
"""
    _run_timing_check(tmp_path, model, case, expected_error)


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_nic_recovery_launch_groups(board: str) -> None:
    """Match the board selectors to the linked first-stage inventories."""
    checks = (REPO_ROOT / "fpga/build/nic_recovery.tcl").read_text()
    table = checks.split("variable controls {", 1)[1].split("}", 1)[0].split()
    items = list(zip(*[iter(table)] * 3, strict=True))
    widths = {name: int(width) for _, name, width in items}
    assert len(widths) == len(items) and sum(widths.values()) == 18
    xdc = (REPO_ROOT / f"boards/{board}/constr/{board}.xdc").read_text()
    assert "u_rx_rst_to_tx" not in xdc and "u_tx_rst_to_rx" not in xdc
    for group in ["nic", "gmii"] if board == "vcu118" else ["nic"]:
        limits = (
            {"core": 9, "tx": 5, "rx": 4} if group == "nic" else {"core": 9, "pcs": 7}
        )
        for launch, count in limits.items():
            clock = ("nic_" if board == "x3" or launch in ("tx", "rx") else "") + launch
            marker = f"set_max_delay -datapath_only 3.0 -from ${clock}_clk -to [filter ${group}_levels {{"
            assert xdc.count(marker) == 1
            selectors = xdc.split(marker)[1].split("}]")[0]
            paths = re.findall(r'NAME =~ "\*/u_cdc/u_recovery/([\w/]+)/\*"', selectors)
            expected = [
                name
                for source, name, _ in items
                if source == launch
                or (
                    launch == "pcs"
                    and source != "core"
                    and not name.startswith("u_watch_rx_tx/")
                )
            ]
            assert sorted(paths) == sorted(expected)
            assert sum(widths[name] for name in paths) == count
    if board == "x3":
        linked = (REPO_ROOT / "boards/x3/constr/x3_cdc.tcl").read_text()
        first = 2 * (10 + 6 + 14) + 10 * 8 + 42 + sum(widths.values()) + 2
        timed = first - 2 + 44 + 48 + 64 + 16
        assert f'"NIC first stages" $stages {first}' in linked
        assert f'"timed NIC first stages and mailbox bits" $paths {timed}' in linked
        # Each asynchronously set chain in the supervisor has two preset pins.
        wrapper = (REPO_ROOT / "boards/x3/x3_nic_gty.sv").read_text()
        supervisor = wrapper[: wrapper.index("endmodule")]
        chains = re.findall(r"^  cdc_reset_sync (\w+) \(", supervisor, re.MULTILINE)
        assert sorted(chains) == [
            "u_rx_done_inhibit",
            "u_rx_lost",
            "u_rx_permit_inhibit",
        ]
        assert f'"NIC receive inhibit presets" $inhibits {2 * len(chains)}' in linked


@pytest.mark.parametrize(
    "case, expected_error",
    [
        ("valid", None),
        ("missing_loss_chain", "expected 6 NIC receive inhibit presets"),
        ("loose_loss_preset", "missing 2.0 ns bound on nic_transceiver"),
        ("loose_clear", "missing 1.0 ns bound on nic_transceiver"),
        ("loose_sample", "missing 1.5 ns bound on nic_mac"),
        ("false_tx_preset", "expected 4 timed NIC TX reset presets, found 3"),
        ("untimed_request", "missing 1.0 ns bound on nic_mac"),
        ("missing_core_hold", "expected 3 NIC TX core hold presets, found 2"),
        ("fast_core", "reach two core clocks"),
        ("fast_tx", "reach one TX clock"),
        ("loose_first_stage", "missing 3.0 ns bound on nic_mac/u_cdc/u_rx_fifo"),
    ],
)
def test_x3_cdc_assertion_bounds(
    tmp_path: Path, case: str, expected_error: str | None
) -> None:
    """x3_cdc.tcl requires every segment and keeps the other first-stage bounds."""
    model = r"""
set file [open boards/x3/constr/x3_cdc.tcl]
set text [read $file]
close $file
proc between {from to} {
    set a [string first $from $::text]
    return [string range $::text $a [string first $to $::text $a]-1]
}
eval [between "proc x3_require_count" "proc x3_check_nic"]

set sup nic_transceiver/u_supervisor
set tx nic_mac/u_cdc/u_tx_reset
set pins {}
foreach i {0 1} {
    foreach chain {u_tx_reset/sync_core u_tx_reset/sync_req u_rx_reset/sync_core
                   u_rx_reset/sync_req} {
        lappend pins nic_mac/u_cdc/$chain/chain_q_reg\[$i\]/PRE
    }
    foreach chain {u_rx_done_inhibit u_rx_permit_inhibit u_rx_lost} {
        lappend pins $sup/$chain/chain_q_reg\[$i\]/PRE
    }
    lappend pins nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg\[0\]\[$i\]/D
    lappend pins $tx/req_sample_q_reg\[$i\]/D $tx/core_sample_q_reg\[$i\]/D
}
lappend pins $sup/rx_clk_ok_q_reg/CLR
foreach i {0 1 2} {lappend pins $tx/core_hold_q_reg\[$i\]/PRE}
set cells [list $sup/u_rx_lost/chain_q_reg\[0\] $sup/u_rx_lost/chain_q_reg\[1\] \
    $sup/rx_clk_ok_q_reg $tx/sync_req/chain_q_reg\[1\] $tx/sync_core/chain_q_reg\[1\] \
    $tx/core_hold_q_reg\[2\]]

# The XDC bound of each segment, by its launch and capture.
set segments [list \
    permit free $sup/u_rx_permit_inhibit/* 3.0 \
    loss rx $sup/u_rx_lost/* 2.0 \
    clear $sup/u_rx_lost/chain_q_reg\[1\] $sup/rx_clk_ok_q_reg/CLR 1.0 \
    sample $sup/rx_clk_ok_q_reg nic_mac/u_cdc/u_clk_ok_sync/* 1.5 \
    preset core $tx/sync_*/PRE 3.0 \
    request $tx/sync_req/chain_q_reg\[1\] $tx/req_sample_q_reg*/D 1.0 \
    hold $tx/sync_core/chain_q_reg\[1\] $tx/core_hold_q_reg*/PRE 1.0 \
    core_sample $tx/core_hold_q_reg\[2\] $tx/core_sample_q_reg*/D 1.0]
set ::property_PERIOD(core) 3.103
set ::property_PERIOD(tx) 6.206
set loose {}
switch -- $case {
    missing_loss_chain {set pins [lsearch -all -inline -not -glob $pins */u_rx_lost/*]}
    loose_loss_preset {set loose loss}
    loose_clear {set loose clear}
    loose_sample {set loose sample}
    missing_core_hold {set pins [lsearch -all -inline -not -glob $pins */core_hold_q_reg?0?/PRE]}
    fast_core {set ::property_PERIOD(core) 2.0}
    fast_tx {set ::property_PERIOD(tx) 4.5}
}
proc matching {items condition} {
    regexp {NAME =~ "([^"]+)"} $condition -> pattern
    set pattern [string map {{[} {\[} {]} {\]}} $pattern]
    return [lsearch -all -inline -glob $items $pattern]
}
proc filter {items condition} {return [matching $items $condition]}
proc get_pins {args} {return [matching $::pins [lindex $args end]]}
proc get_cells {args} {return [matching $::cells [lindex $args end]]}
proc get_timing_paths {args} {
    array set option $args
    set launch [lindex $option(-from) 0]
    set paths {}
    foreach pin $option(-to) {
        foreach {name from to bound} $::segments {
            if {$launch ne $from || ![string match $to $pin]} {continue}
            if {$::case eq "false_tx_preset" && [string match */sync_req/*0?/PRE $pin]} {
                continue
            }
            set margin [expr {$::case eq "untimed_request" && $name eq "request" ? "" : 0.125}]
            lappend paths [timing_path $pin [expr {$::loose eq $name ? 3.5 : $bound}] $margin]
        }
    }
    return $paths
}
set clocks {core tx rx free}
set cpu_clk_div 1
# The first-stage loop: two clock-OK samples, one of them the end of the
# receive loss path, and one FIFO pointer stage.
set stage nic_mac/u_cdc/u_rx_fifo/sync_wptr/stage_q_reg\[0\]\[0\]/D
set paths [list \
    [timing_path nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg\[0\]\[1\]/D 1.5] \
    [timing_path nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg\[0\]\[0\]/D 3.0] \
    [timing_path $stage [expr {$case eq "loose_first_stage" ? 3.5 : 3.0}]]]
set loop [between "  x3_require_count \"timed NIC first stages" "  set presets \[get_pins"]
eval [string range $loop [string first "\n" $loop] end]
eval [between "  set presets \[get_pins" "  # The MMCM variants omit"]
"""
    _run_timing_check(tmp_path, model, case, expected_error)


def _xdc_commands(xdc: str, name: str) -> list[str]:
    """Return each command that starts with name, its continuation lines joined."""
    commands: list[str] = []
    command, depth = "", 0
    for line in xdc.splitlines():
        if command or line.startswith(f"{name} "):
            command += line + "\n"
            depth += line.count("[") + line.count("{")
            depth -= line.count("]") + line.count("}")
            if not depth:
                commands.append(command)
                command = ""
    return commands


@pytest.mark.parametrize(
    "board, core_mhz, tx_clock_ns",
    [("x3", 322.265625, (6.206,)), ("vcu118", 280.0, (6.206, 8.0))],
)
def test_nic_assertion_path_bounds(
    board: str, core_mhz: float, tx_clock_ns: tuple[float, ...]
) -> None:
    """The bounds on the paths through presets and clears meet their deadlines.

    Vivado does not time through a preset or a clear, so the XDCs bound these
    paths segment by segment. A receive loss must reach the core's clock-OK
    sampler within two core clocks, and a TX reset its samplers within one TX
    clock. Leave 1 ns of each budget for the preset and clear delays.
    """
    xdc = (REPO_ROOT / f"boards/{board}/constr/{board}.xdc").read_text()
    delays = _xdc_commands(xdc, "set_max_delay")

    def bound(target: str, datapath_only: bool) -> float:
        [command] = [text for text in delays if f'{target}"' in text]
        assert ("-datapath_only" in command) == datapath_only, target
        if board == "vcu118" and "u_tx_reset" in target:
            assert f'*nic_1g_mac/u_cdc/{target}"' in command
        value = re.match(r"set_max_delay (?:-datapath_only )?([\d.]+) ", command)
        assert value is not None
        return float(value.group(1))

    loss = (
        bound("u_rx_lost/chain_q_reg*/PRE", True)
        + bound("rx_clk_ok_q_reg/CLR", False)
        + bound("u_clk_ok_sync/stage_q_reg[0][1]/D", True)
    )
    assert loss + 1.0 < 2 * 1000 / core_mhz
    preset = bound("u_tx_reset/sync_*/chain_q_reg*/PRE", True)
    request = preset + bound("u_tx_reset/req_sample_q_reg[0]/D", False)
    core = (
        preset
        + bound("u_tx_reset/core_hold_q_reg*/PRE", False)
        + bound("u_tx_reset/core_sample_q_reg[0]/D", False)
    )
    assert max(request, core) + 1.0 < min(tx_clock_ns)
    # A false path would override these bounds.
    cuts = [
        re.findall(r'NAME =~ "([^"]*/u_cdc/[^"]*)"', text)
        for text in _xdc_commands(xdc, "set_false_path")
        if "chain_q_reg*/PRE" in text
    ]
    assert cuts and all("/u_rx_reset/" in name for names in cuts for name in names)


@pytest.mark.parametrize(
    "case, expected_error",
    [
        ("valid", None),
        ("cdc_bound", "NIC recovery max requirement"),
        ("wrong_hold", "NIC recovery min requirement"),
        ("early", "NIC recovery invalid min margin"),
        ("late", "NIC recovery invalid max margin"),
        ("untimed", "NIC recovery invalid max margin"),
        ("infinite", "NIC recovery invalid min margin"),
        ("duplicate", "NIC recovery min launch mismatch"),
    ],
)
def test_nic_recovery_gmii_paths(
    tmp_path: Path, case: str, expected_error: str | None
) -> None:
    """Require resolved pins and ordinary local setup and hold for both GMII paths."""
    model = r"""
source fpga/build/nic_recovery.tcl
array set property_PERIOD {core 6.154 TXUSRCLK2 6.206 RXUSRCLK2 6.206 pcs 8.0}
set stages {u_eth1g/u_boot_reset/chain_q_reg[0]/PRE u_eth1g/u_boot_reset/chain_q_reg[1]/PRE}
foreach mac {nic_mac nic_1g_mac} {
    foreach {source instance width} $frost_nic::controls {
        for {set i 0} {$i < $width} {incr i} {
            lappend stages [format {%s/u_cdc/u_recovery/%s/stage_q_reg[0][%d]/D} $mac $instance $i]
        }
    }
}
foreach {instance bit} {startup_request 0 startup_reply 0 fault_sync 0 fault_sync 1} {
    lappend stages [format {nic_mac/u_mac/u_recovery/%s/stage_q_reg[0][%d]/D} $instance $bit]
}
proc filter {pins condition} {
    regexp {NAME =~ "([^"]+)"} $condition -> pattern
    return [lsearch -all -inline -glob $pins [string map {{[} {\[} {]} {\]}} $pattern]]
}
proc get_cells {args} {return channel}
proc get_clocks {option pin} {return $pin}
proc get_pins {args} {
    switch -glob -- [lindex $args 0] {
        -hierarchical {return [filter $::stages [lindex $args end]]}
        -of_objects {return [lindex [lindex $args end] end]}
        u_clock_gen/* {return core}
        u_eth1g/* {return pcs}
        default {return [list collection [lindex $args 0]]}
    }
}
proc get_timing_paths {args} {
    lassign [dict get $args -to] tag pins
    if {$tag ne "collection"} {error "Expected a pin collection"}
    set delay [dict get $args -delay_type]
    set paths {}
    foreach pin $pins {
        set bound 3.0
        set margin [expr {$::stage eq "final" ? 0.0 : -0.125}]
        if {[string match nic_1g_mac/*/u_watch_rx_tx/* $pin]} {
            if {[dict get $args -from] ne "pcs"} {error "Wrong GMII launch clock"}
            incr ::local($delay)
            set bound [expr {$delay eq "min" ? 0.0 : 8.0}]
            if {$::stage eq "final" && [string match */u_echo/* $pin]} {
                switch -- "$::case/$delay" {
                    cdc_bound/max - wrong_hold/min {set bound 3.0}
                    early/min - late/max {set margin -0.125}
                    untimed/max {set margin ""}
                    infinite/min {set margin Inf}
                    duplicate/min {set pin [lindex $pins 0]}
                }
            }
        }
        lappend paths [timing_path $pin $bound $margin]
    }
    return $paths
}
foreach stage {link opt final} {
    array set local {min 0 max 0}
    frost_nic::check vcu118 $stage
    if {$local(min) != 2 || $local(max) != 2} {error "Incomplete local GMII checks"}
}
"""
    _run_timing_check(tmp_path, model, case, expected_error)
