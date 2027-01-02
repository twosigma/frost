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

"""Checkpoint-identity tests binding FROST_GTY_RX_EQ across FPGA build flows."""

from __future__ import annotations

from collections.abc import Iterator
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import zipfile

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FPGA_BUILD_DIR = REPO_ROOT / "fpga" / "build"
FPGA_COMMON_DIR = REPO_ROOT / "fpga" / "common"
TESTS_DIR = REPO_ROOT / "tests"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


for _dir in (FPGA_COMMON_DIR, FPGA_BUILD_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

_build_helpers = _load_module(
    "fpga_build_helpers_gty_test", TESTS_DIR / "test_fpga_build.py"
)
_managed_helpers = _load_module(
    "fpga_managed_helpers_gty_test", TESTS_DIR / "test_fpga_managed_flows.py"
)
fpga_build = _build_helpers.fpga_build
build_reports = _load_module(
    "fpga_build_reports_gty_test", FPGA_BUILD_DIR / "build_reports.py"
)
vcu118_meta = _load_module(
    "vcu118_metadata_gty_test", FPGA_COMMON_DIR / "vcu118_metadata.py"
)
programmer = _managed_helpers.programmer
timing_util_summary = _build_helpers.timing_util_summary


@pytest.fixture(autouse=True)
def _design_without_rvy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the build for the design without RVY where a test names no design."""
    monkeypatch.setattr(fpga_build, "DEFAULT_RVY", False)


@pytest.fixture(autouse=True)
def _clean_build_env() -> Iterator[None]:
    """Keep FP/GTY/board environment switches isolated from sibling test modules."""
    names = (
        *fpga_build.FP_SWITCHES,
        fpga_build.GTY_RX_EQ_ENV,
        "FROST_DDR_CAPACITY_LOG2_BYTES",
        "FROST_VECTOR",
        "FROST_VECTOR_FP_LANES",
        "FROST_VLEN",
        "FROST_MISALIGNED_HW",
        "FROST_MEMORY_LINK_STAGES",
        "FROST_SPLIT_CLUSTER_SLR1",
        "FROST_JOBS",
        "FROST_CPU_CLK_DIV",
        "FROST_PERF_COUNTERS",
        "FROST_DEBUG_ILA",
        "FROST_NORMAL_FETCH_LINES",
        "FROST_PLACE_QUICK_ROUTE_COUNT",
    )
    originals = {name: os.environ.get(name) for name in names}
    for name in names:
        os.environ.pop(name, None)
    try:
        yield
    finally:
        for name, original in originals.items():
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original


def _write_stage_reports(
    work: Path, prefix: str, *, setup: str = "0.050 0.000 0"
) -> None:
    _build_helpers._write_stage_utilization(work, prefix, 42)
    (work / f"{prefix}_timing.rpt").write_text(_build_helpers._timing_text(setup))


def _write_final_reports(work: Path) -> None:
    _write_stage_reports(work, "final")
    for name in ("final_drc.rpt", "final_bus_skew.rpt", "final_route_status.rpt"):
        (work / name).write_text("ok\n")
    (work / "image_status.txt").write_text("plain\n")


def _qualify_chain(
    work: Path, board: str, through: str, *, final: bool = False
) -> None:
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


def _write_x3_netlist(
    work: Path,
    *,
    schema: str = fpga_build.X3_NETLIST_SCHEMA,
    gty_rx_eq: Any = "LPM",
    include_gty: bool = True,
) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema": schema,
        "perf_counters": 0,
        "vector": True,
        "vector_fp_lanes": 4,
        "fp_switches": fpga_build.FP_SWITCHES,
        "debug_ila": False,
        "normal_fetch_lines": 256,
        "cpu_base_clock_hz": fpga_build.X3_BASE_CLOCK,
        "cpu_clock_div": 1,
        "ddr_capacity_log2_bytes": 30,
    }
    if include_gty:
        payload["gty_rx_eq"] = gty_rx_eq
    path = work / fpga_build.X3_NETLIST_CONFIG_NAME
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def _write_x3_place_gate(work: Path, margin: float = -0.1) -> None:
    _write_stage_reports(work, "post_place", setup=f"{margin:.3f} -1.000 1")
    os.environ["FROST_PLACE_QUICK_ROUTE_COUNT"] = "0"
    _build_helpers._write_place_gate(work, margin, bind=True)


def _setup_x3_fork_source(
    tmp_path: Path,
    *,
    gty_rx_eq: Any = "LPM",
    schema: str = fpga_build.X3_NETLIST_SCHEMA,
    include_gty: bool = True,
) -> tuple[Path, Path]:
    """Create a live X3 post-place phys-opt source suitable for snapshotting."""
    source = tmp_path / "src" / "work"
    _write_x3_netlist(
        source, schema=schema, gty_rx_eq=gty_rx_eq, include_gty=include_gty
    )
    opt_prefix = Path(fpga_build.STEP_PRODUCES_CHECKPOINT["opt"]).stem
    _write_stage_reports(source, opt_prefix, setup="0.050 0.000 0")
    (source / "post_place.dcp").write_text("qualified placement\n")
    _write_x3_place_gate(source)
    _qualify_chain(source, "x3", "place")
    worker = source.parent / "work_post_place_physopt_Sweep"
    worker.mkdir()
    consumed = fpga_build.capture_x3_input_lineage(source, "post_place.dcp")
    assert consumed is not None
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
        archive.writestr("netlist", "completed sweep")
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
    _write_stage_reports(worker, "phys_opt")
    return source, worker


def _tcl_extract_proc(tcl_path: Path, proc_name: str) -> str:
    text = tcl_path.read_text(encoding="utf-8")
    match = re.search(rf"(?m)^proc {re.escape(proc_name)} \{{[^}}]*\}}\s*\{{", text)
    assert match is not None, f"proc {proc_name} not found in {tcl_path}"
    depth = 0
    end = match.end() - 1
    for idx in range(match.end() - 1, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    return text[match.start() : end]


@pytest.mark.parametrize(
    "raw_env, expected",
    [
        (None, "LPM"),
        ("", "LPM"),
        ("LPM", "LPM"),
        ("DFE", "DFE"),
        ("lpm", None),
        ("dfe", None),
        (" LPM", None),
        ("LPM ", None),
        ("AUTO", None),
        ("0", None),
        ("1", None),
    ],
)
def test_selected_gty_rx_eq_matches_tcl_semantics(
    tmp_path: Path, raw_env: str | None, expected: str | None
) -> None:
    """Python FROST_GTY_RX_EQ parsing matches build_step.tcl + *_gty_ip.tcl exactly."""
    env: dict[str, str] = {}
    if raw_env is not None:
        env[fpga_build.GTY_RX_EQ_ENV] = raw_env
    if expected is None:
        with pytest.raises(ValueError, match="FROST_GTY_RX_EQ must be LPM or DFE"):
            fpga_build.selected_gty_rx_eq(env)
    else:
        assert fpga_build.selected_gty_rx_eq(env) == expected

    # Cross-check directly against the real Tcl getenv_default and GTY procs.
    getenv_proc = _tcl_extract_proc(FPGA_BUILD_DIR / "build_step.tcl", "getenv_default")
    script = tmp_path / "check_gty.tcl"
    for board in ("x3", "vcu118"):
        tcl_text = (FPGA_BUILD_DIR / f"{board}_gty_ip.tcl").read_text(encoding="utf-8")
        assert "if {$rx_eq_mode ni {LPM DFE}}" in tcl_text
        script.write_text(
            f"{getenv_proc}\n"
            "set mode [getenv_default FROST_GTY_RX_EQ LPM]\n"
            "if {$mode ni {LPM DFE}} {\n"
            "    error \"GTY RX equalization must be LPM or DFE (got '$mode')\"\n"
            "}\n"
            "puts $mode\n",
            encoding="utf-8",
        )
        run_env = {k: v for k, v in os.environ.items() if k != "FROST_GTY_RX_EQ"}
        if raw_env is not None:
            run_env["FROST_GTY_RX_EQ"] = raw_env
        proc = subprocess.run(
            ["tclsh", str(script)],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if expected is None:
            assert proc.returncode != 0
            assert "must be LPM or DFE" in proc.stderr
        else:
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout.strip() == expected


def test_board_has_gty_matches_build_step_tcl(tmp_path: Path) -> None:
    """Python BOARD_CONFIG has_gty agrees with build_step.tcl board_build_configs."""
    tcl_text = (FPGA_BUILD_DIR / "build_step.tcl").read_text(encoding="utf-8")
    match = re.search(
        r"set board_build_configs \[dict create \\\n(.*?)\n\]", tcl_text, re.DOTALL
    )
    assert match is not None
    script = tmp_path / "boards.tcl"
    script.write_text(
        f"set board_build_configs [dict create \\\n{match.group(1)}\n]\n"
        "dict for {b cfg} $board_build_configs {\n"
        '    puts "$b [dict get $cfg has_gty]"\n'
        "}\n",
        encoding="utf-8",
    )
    out = subprocess.check_output(["tclsh", str(script)], text=True, timeout=10)
    tcl_gty = {
        line.split()[0]: line.split()[1] == "1"
        for line in out.strip().splitlines()
        if line.strip()
    }
    assert set(tcl_gty) == set(fpga_build.BOARD_CONFIG)
    for board, has_gty in tcl_gty.items():
        assert fpga_build.board_has_gty(board) is has_gty


def test_gty_rx_eq_separate_from_fp_switches_and_tcl_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GTY RX EQ stays distinct from FP_SWITCHES; FP_SWITCHES match Tcl & RTL."""
    assert fpga_build.GTY_RX_EQ_ENV not in fpga_build.FP_SWITCHES
    tcl_text = (FPGA_BUILD_DIR / "build_step.tcl").read_text(encoding="utf-8")
    rolling_match = re.search(
        r"set rolling (\d+)\s+if \{\[info exists ::env\(FROST_VEC_FP_ROLLING\)\]\}",
        tcl_text,
    )
    assert rolling_match is not None
    tcl_defaults: dict[str, int] = {"FROST_VEC_FP_ROLLING": int(rolling_match.group(1))}
    table_match = re.search(
        r"foreach \{name default\} \{(.*?)\}\s*\{", tcl_text, re.DOTALL
    )
    assert table_match is not None
    tokens = table_match.group(1).split()
    assert len(tokens) % 2 == 0
    for idx in range(0, len(tokens), 2):
        tcl_defaults[tokens[idx]] = int(tokens[idx + 1])
    assert tcl_defaults == fpga_build.FP_SWITCHES
    # Confirm every active FP_SWITCHES entry is read by riscv_pkg.sv or vec_pkg.sv,
    # and that an unread non-default switch is refused.
    fpga_build.require_rtl_reads_fp_switches(fpga_build.FP_SWITCHES)
    monkeypatch.setitem(fpga_build.FP_SWITCHES, "FROST_SYNTHETIC_UNREAD_SWITCH", 0)
    with pytest.raises(ValueError, match="this RTL does not read it"):
        fpga_build.require_rtl_reads_fp_switches(
            {**fpga_build.FP_SWITCHES, "FROST_SYNTHETIC_UNREAD_SWITCH": 1}
        )


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize(
    "synth_env, resume_env, allowed",
    [
        (None, None, True),
        ("", "", True),
        (None, "", True),
        ("", None, True),
        ("LPM", None, True),
        (None, "LPM", True),
        ("LPM", "", True),
        ("LPM", "LPM", True),
        ("DFE", "DFE", True),
        ("LPM", "DFE", False),
        (None, "DFE", False),
        ("DFE", "LPM", False),
        ("DFE", None, False),
        ("DFE", "", False),
    ],
)
def test_gty_rx_eq_resume_matrix_across_boards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    synth_env: str | None,
    resume_env: str | None,
    allowed: bool,
) -> None:
    """Resume accepts matching effective GTY modes and rejects both cross-modes."""
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    launches: list[str] = []

    def fake_vivado(command: list[str], cwd: Path) -> int:
        step = command[command.index("-tclargs") + 2]
        launches.append(step)
        prefix = fpga_build.STEP_REPORT_PREFIX[step]
        (cwd / f"{prefix}.dcp").write_text(f"{board}-{step}")
        _write_stage_reports(cwd, prefix)
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", fake_vivado)
    if synth_env is None:
        monkeypatch.delenv(fpga_build.GTY_RX_EQ_ENV, raising=False)
    else:
        monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, synth_env)
    base_cmd = ["build.py", board, "--build-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*base_cmd, "--stop-after", "synth"])
    fpga_build.main()
    assert launches == ["synth"]
    expected_synth = synth_env if synth_env else "LPM"
    banner = capsys.readouterr().out
    assert (f"GTY RX equalization: {expected_synth}" in banner) == (
        expected_synth != "LPM"
    )
    work = tmp_path / "work"
    cfg_name = (
        fpga_build.X3_NETLIST_CONFIG_NAME
        if board == "x3"
        else fpga_build.VCU118_NETLIST_CONFIG_NAME
    )
    cfg = json.loads((work / cfg_name).read_text())
    assert cfg["gty_rx_eq"] == expected_synth
    if board == "x3":
        assert cfg["schema"] == fpga_build.X3_NETLIST_SCHEMA
        assert fpga_build.is_reference_x3_netlist(work) is (expected_synth == "LPM")
    else:
        assert cfg["schema"] == vcu118_meta.VCU118_NETLIST_SCHEMA

    # Place a published image sentinel so a rejected resume proves zero retirement.
    sentinel = work / f"{board}_frost.bit"
    sentinel.write_bytes(b"published-image")
    launches.clear()
    if resume_env is None:
        monkeypatch.delenv(fpga_build.GTY_RX_EQ_ENV, raising=False)
    else:
        monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, resume_env)
    monkeypatch.setattr(
        sys, "argv", [*base_cmd, "--start-at", "opt", "--stop-after", "opt"]
    )
    if allowed:
        fpga_build.main()
        assert launches == ["opt"]
    else:
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code in (1, 2)
        captured = capsys.readouterr()
        assert f"FROST_GTY_RX_EQ={expected_synth}" in captured.out + captured.err
        assert launches == []
        assert sentinel.read_bytes() == b"published-image"


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize("bad_env", ["lpm", "dfe", "AUTO", " LPM", "DFE "])
def test_malformed_gty_rx_eq_env_stops_before_tool_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    bad_env: str,
) -> None:
    """Malformed FROST_GTY_RX_EQ fails at CLI preflight with zero tool launches."""
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, bad_env)
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
    monkeypatch.setattr(
        fpga_build, "compile_hello_world", lambda *a, **k: pytest.fail("sw compiled")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", board, "--build-dir", str(tmp_path), "--stop-after", "synth"],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert "FROST_GTY_RX_EQ must be LPM or DFE" in capsys.readouterr().err


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize(
    "cli_mode, env_mode, allowed",
    [
        ("DFE", "LPM", False),
        ("LPM", "DFE", False),
        ("DFE", "DFE", True),
        ("DFE", None, True),
        ("DFE", "", True),
        ("LPM", None, True),
        ("LPM", "", True),
    ],
)
def test_cli_and_env_gty_rx_eq_agreement_and_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    cli_mode: str,
    env_mode: str | None,
    allowed: bool,
) -> None:
    """Conflicting --gty-rx-eq and FROST_GTY_RX_EQ fail before launching tools."""
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_k: True)
    monkeypatch.setitem(
        sys.modules, "extract_timing_and_util_summary", timing_util_summary
    )
    seen_env: list[str] = []

    def fake_vivado(command: list[str], cwd: Path) -> int:
        seen_env.append(os.environ.get(fpga_build.GTY_RX_EQ_ENV, ""))
        (cwd / "post_synth.dcp").write_text("synth")
        _write_stage_reports(cwd, "post_synth")
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", fake_vivado)
    if env_mode is None:
        monkeypatch.delenv(fpga_build.GTY_RX_EQ_ENV, raising=False)
    else:
        monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, env_mode)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            board,
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            "--gty-rx-eq",
            cli_mode,
        ],
    )
    if allowed:
        fpga_build.main()
        assert seen_env == [cli_mode]
        cfg_name = (
            fpga_build.X3_NETLIST_CONFIG_NAME
            if board == "x3"
            else fpga_build.VCU118_NETLIST_CONFIG_NAME
        )
        assert (
            json.loads((tmp_path / "work" / cfg_name).read_text())["gty_rx_eq"]
            == cli_mode
        )
    else:
        with pytest.raises(SystemExit) as stopped:
            fpga_build.main()
        assert stopped.value.code == 2
        assert "conflicts with FROST_GTY_RX_EQ" in capsys.readouterr().err
        assert seen_env == []


@pytest.mark.parametrize(
    "schema, gty_value, include_gty, diagnostic",
    [
        (
            "x3_netlist_config_v5",
            "LPM",
            True,
            "unsupported X3 netlist configuration schema",
        ),
        (
            "x3_netlist_config_v5",
            None,
            False,
            "unsupported X3 netlist configuration schema",
        ),
        (
            fpga_build.X3_NETLIST_SCHEMA,
            None,
            False,
            "does not record its GTY RX equalization mode",
        ),
        (
            fpga_build.X3_NETLIST_SCHEMA,
            "lpm",
            True,
            "gty_rx_eq record must be LPM or DFE",
        ),
        (
            fpga_build.X3_NETLIST_SCHEMA,
            1,
            True,
            "gty_rx_eq record must be LPM or DFE",
        ),
    ],
)
def test_x3_rejects_missing_stale_and_malformed_gty_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    gty_value: Any,
    include_gty: bool,
    diagnostic: str,
) -> None:
    """Missing or legacy X3 GTY identity is treated as unknown, never defaulted."""
    work = tmp_path / "work"
    _write_x3_netlist(work, schema=schema, gty_rx_eq=gty_value, include_gty=include_gty)
    _qualify_chain(work, "x3", "synth")
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--build-dir",
            str(tmp_path),
            "--start-at",
            "opt",
            "--stop-after",
            "opt",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert diagnostic in capsys.readouterr().out
    assert not fpga_build.is_reference_x3_netlist(work)


@pytest.mark.parametrize(
    "schema, gty_value, include_gty, diagnostic",
    [
        ("vcu118_netlist_config_v1", None, False, "unexpected VCU118 metadata schema"),
        ("vcu118_netlist_config_v1", "LPM", True, "unexpected VCU118 metadata schema"),
        (
            vcu118_meta.VCU118_NETLIST_SCHEMA,
            None,
            False,
            "does not record its GTY RX equalization mode",
        ),
        (
            vcu118_meta.VCU118_NETLIST_SCHEMA,
            "dfe",
            True,
            "VCU118 gty_rx_eq must be LPM or DFE",
        ),
    ],
)
def test_vcu118_rejects_missing_stale_and_malformed_gty_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    gty_value: Any,
    include_gty: bool,
    diagnostic: str,
) -> None:
    """Missing or legacy VCU118 GTY identity is rejected before launching Vivado."""
    work = tmp_path / "work"
    work.mkdir()
    payload: dict[str, Any] = {
        "schema": schema,
        "board": "vcu118",
        "vector": False,
        "vlen": 0,
        "vector_fp_lanes": 0,
        "cpu_clock_hz": fpga_build.VCU118_SCALAR_CLOCK_FREQ,
        "misaligned_hw": True,
        "perf_counters": 0,
        "ddr_capacity_log2_bytes": 31,
        "fp_switches": fpga_build.FP_SWITCHES,
    }
    if include_gty:
        payload["gty_rx_eq"] = gty_value
    (work / fpga_build.VCU118_NETLIST_CONFIG_NAME).write_text(json.dumps(payload))
    _qualify_chain(work, "vcu118", "synth")
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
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
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_copied_manifest_with_other_checkpoint_hash_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    board: str,
) -> None:
    """Copying a valid LPM manifest onto a DFE checkpoint fails stage verification."""
    work_lpm = tmp_path / "lpm" / "work"
    work_dfe = tmp_path / "dfe" / "work"
    work_lpm.mkdir(parents=True)
    work_dfe.mkdir(parents=True)
    if board == "x3":
        _write_x3_netlist(work_lpm, gty_rx_eq="LPM")
        _write_x3_netlist(work_dfe, gty_rx_eq="DFE")
        cfg_name = fpga_build.X3_NETLIST_CONFIG_NAME
    else:
        fpga_build.write_vcu118_netlist_config(
            work_lpm,
            vector=False,
            vlen=0,
            cpu_clock_hz=fpga_build.VCU118_SCALAR_CLOCK_FREQ,
            misaligned_hw=True,
            ddr_capacity_log2_bytes=31,
            fp_switches=fpga_build.selected_fp_switches({}, vector=False, vlen=0),
            gty_rx_eq="LPM",
        )
        fpga_build.write_vcu118_netlist_config(
            work_dfe,
            vector=False,
            vlen=0,
            cpu_clock_hz=fpga_build.VCU118_SCALAR_CLOCK_FREQ,
            misaligned_hw=True,
            ddr_capacity_log2_bytes=31,
            fp_switches=fpga_build.selected_fp_switches({}, vector=False, vlen=0),
            gty_rx_eq="DFE",
        )
        cfg_name = fpga_build.VCU118_NETLIST_CONFIG_NAME
    (work_lpm / "post_synth.dcp").write_bytes(b"lpm-checkpoint-bytes")
    (work_dfe / "post_synth.dcp").write_bytes(b"dfe-checkpoint-bytes")
    _qualify_chain(work_lpm, board, "synth")
    _qualify_chain(work_dfe, board, "synth")

    # Transplant the LPM manifest AND its stage sidecar onto the DFE checkpoint.
    (work_dfe / cfg_name).write_bytes((work_lpm / cfg_name).read_bytes())
    (work_dfe / "post_synth.stage.json").write_bytes(
        (work_lpm / "post_synth.stage.json").read_bytes()
    )
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            board,
            "--build-dir",
            str(work_dfe.parent),
            "--start-at",
            "opt",
            "--stop-after",
            "opt",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2


def test_fork_validates_gty_before_copying_and_binds_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """snapshot_x3_physopt rejects mismatched/stale GTY before creating fork dir."""
    source_dfe, _ = _setup_x3_fork_source(tmp_path / "dfe_case", gty_rx_eq="DFE")
    fork_bad = tmp_path / "fork_bad"
    # Default env selects LPM against a DFE checkpoint: rejected pre-copy.
    assert not fpga_build.snapshot_x3_physopt(source_dfe, fork_bad)
    assert "FROST_GTY_RX_EQ=DFE (this run selects LPM)" in capsys.readouterr().out
    assert not fork_bad.exists()

    # CLI path with --snapshot-physopt-from also rejects before creating fork dir.
    monkeypatch.setattr(
        fpga_build,
        "run_x3_step_directive_sweep",
        lambda *a, **k: pytest.fail("sweep ran"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--start-at",
            "route",
            "--snapshot-physopt-from",
            str(source_dfe),
            "--build-dir",
            str(fork_bad),
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert not fork_bad.exists()

    # Stale v5 source is rejected before creating destination directory.
    source_v5, _ = _setup_x3_fork_source(
        tmp_path / "v5_case", schema="x3_netlist_config_v5", include_gty=False
    )
    fork_v5 = tmp_path / "fork_v5"
    assert not fpga_build.snapshot_x3_physopt(source_v5, fork_v5)
    assert not fork_v5.exists()

    # Matching DFE succeeds and binds gty_rx_eq + netlist_config_sha256.
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "DFE")
    fork_ok = tmp_path / "fork_ok"
    assert fpga_build.snapshot_x3_physopt(source_dfe, fork_ok)
    snap = json.loads((fork_ok / "work" / "physopt_snapshot.json").read_text())
    assert snap["gty_rx_eq"] == "DFE"
    assert snap["netlist_config_sha256"] == fpga_build.file_sha256(
        source_dfe / fpga_build.X3_NETLIST_CONFIG_NAME
    )


@pytest.mark.parametrize("sweep", [False, True], ids=["step", "sweep"])
def test_missing_resume_config_leaves_no_work_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sweep: bool
) -> None:
    """An invalid direct resume leaves the build directory untouched."""
    monkeypatch.setattr(
        fpga_build,
        "run_vivado_step",
        lambda *a, **k: pytest.fail("unexpected tool launch"),
    )
    build = tmp_path / "absent"
    if sweep:
        result = fpga_build.run_x3_step_directive_sweep(
            FPGA_BUILD_DIR, "opt", ["Default"], "opt", "unused", build_dir=build
        )
    else:
        result = fpga_build.run_step(
            FPGA_BUILD_DIR, "x3", "opt", "Default", "unused", build_dir=build
        )

    assert result == (False, None, "")
    assert not build.exists()


def test_sweep_promoted_report_and_final_handoff_bind_gty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sweep, completed_reports.json, and .complete.json enforce and record GTY mode."""
    work = tmp_path / "x3" / "work"
    _write_x3_netlist(work, gty_rx_eq="LPM")
    opt_dcp = fpga_build.STEP_PRODUCES_CHECKPOINT["opt"]
    (work / opt_dcp).write_text("opt\n")
    _write_stage_reports(work, Path(opt_dcp).stem)
    (work / "post_place.dcp").write_text("place\n")
    _write_x3_place_gate(work)
    _qualify_chain(work, "x3", "place")
    gate_before = (work / "post_place_gate.txt").read_bytes()

    # Direct sweep entrypoints refuse cross-mode with zero Vivado launches or unlinks.
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "DFE")
    assert fpga_build.run_x3_step_directive_sweep(
        tmp_path, "place", ["Explore"], "placer", "unused", max_jobs=1
    ) == (False, None, "")
    assert fpga_build.run_x3_default_place(tmp_path, "unused") == (False, None, "")
    assert (work / "post_place_gate.txt").read_bytes() == gate_before

    # Promoted report identity binds gty_rx_eq and rejects DFE / tampered records.
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "LPM")
    _write_stage_reports(work, "final")
    (work / "final.dcp").write_text("final-lpm\n")
    fpga_build.record_reports(work, "x3", "final")
    completed = json.loads((work / "completed_reports.json").read_text())
    assert completed["gty_rx_eq"] == "LPM"
    assert completed[fpga_build.X3_NETLIST_CONFIG_NAME] == fpga_build.file_sha256(
        work / fpga_build.X3_NETLIST_CONFIG_NAME
    )
    assert build_reports.completed_report_stage(work, "x3", "final") == "final"

    # Tampering completed_reports.json's gty_rx_eq invalidates report promotion.
    completed["gty_rx_eq"] = "DFE"
    (work / "completed_reports.json").write_text(json.dumps(completed))
    assert build_reports.completed_report_stage(work, "x3", "final") is None

    # Final FPGA image handoff refuses cross-mode and binds gty_rx_eq when valid.
    consumed_place = fpga_build.capture_x3_input_lineage(work, "post_place.dcp")
    assert consumed_place is not None
    worker_phys = tmp_path / "worker_phys"
    worker_phys.mkdir()
    (work / "post_place_physopt.dcp").write_text("physopt-lpm\n")
    (worker_phys / "phys_opt.dcp").write_bytes(
        (work / "post_place_physopt.dcp").read_bytes()
    )
    assert fpga_build.bind_x3_output_lineage(
        work,
        "post_place_physopt",
        "post_place_physopt.dcp",
        worker_phys / "phys_opt.dcp",
        consumed_place,
    )
    consumed_phys = fpga_build.capture_x3_input_lineage(work, "post_place_physopt.dcp")
    assert consumed_phys is not None
    source_final = tmp_path / "worker_final"
    source_final.mkdir()
    route_dcp = fpga_build.STEP_PRODUCES_CHECKPOINT["route"]
    (source_final / route_dcp).write_bytes((work / "final.dcp").read_bytes())
    assert fpga_build.bind_x3_output_lineage(
        work, "route", "final.dcp", source_final / route_dcp, consumed_phys
    )

    # Cross-mode switch before image generation stops without launching Vivado.
    def _route_then_flip(*_args: Any, **_kwargs: Any) -> tuple[bool, float, str]:
        monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "DFE")
        return True, 0.05, "final"

    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", _route_then_flip)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--build-dir",
            str(tmp_path / "x3"),
            "--start-at",
            "route",
            "--vivado-path",
            "unused",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert "FROST_GTY_RX_EQ=LPM" in capsys.readouterr().err

    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "LPM")
    monkeypatch.setattr(
        fpga_build,
        "run_x3_step_directive_sweep",
        lambda *a, **k: (True, 0.05, "final"),
    )

    def fake_image_step(_cmd: list[str], cwd: Path) -> int:
        _write_final_reports(cwd)
        (cwd / "x3_frost.bit").write_bytes(b"x3-lpm-image")
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", fake_image_step)
    fpga_build.main()
    image = work / "x3_frost.bit"
    handoff = json.loads(image.with_suffix(".complete.json").read_text())
    assert handoff["gty_rx_eq"] == "LPM"
    assert handoff[fpga_build.X3_NETLIST_CONFIG_NAME] == fpga_build.file_sha256(
        work / fpga_build.X3_NETLIST_CONFIG_NAME
    )
    programmer.check_image_completion(image, "x3")

    # Corrupted gty_rx_eq in .complete.json is rejected by programmer verification.
    handoff["gty_rx_eq"] = "AUTO"
    image.with_suffix(".complete.json").write_text(json.dumps(handoff))
    with pytest.raises(ValueError, match="invalid GTY RX equalization mode"):
        programmer.check_image_completion(image, "x3")


def test_vcu118_metadata_finds_clock_table_through_a_symlink(tmp_path: Path) -> None:
    """Read the clock table beside the module's source file."""
    link = tmp_path / "vcu118_metadata.py"
    link.symlink_to(FPGA_COMMON_DIR / link.name)
    metadata = _load_module("vcu118_metadata_symlink_test", link)
    assert metadata.VCU118_VECTOR_CLOCK_FREQ == vcu118_meta.VCU118_VECTOR_CLOCK_FREQ


@pytest.mark.parametrize("kind", ("netlist", "image"))
@pytest.mark.parametrize(
    "vlen,lanes",
    ((128, 4), (0, 2), (0, False), (256, 0), (256, 3), (512, 8), (512, "2")),
)
def test_vcu118_metadata_rejects_invalid_fp_lanes(
    tmp_path: Path, kind: str, vlen: int, lanes: object
) -> None:
    """Mutate a published record independently of command-line validation."""
    if kind == "netlist":
        path = vcu118_meta.write_vcu118_netlist_config(
            tmp_path,
            vector=bool(vlen),
            vlen=vlen,
            cpu_clock_hz=(
                vcu118_meta.VCU118_VECTOR_CLOCK_FREQ
                if vlen
                else vcu118_meta.VCU118_SCALAR_CLOCK_FREQ
            ),
            misaligned_hw=True,
        )
    else:
        image = _managed_helpers._write_vcu118_image(tmp_path, vlen)
        path = image.with_suffix(".bit.json")
    record = json.loads(path.read_text())
    record["vector_fp_lanes"] = lanes
    with pytest.raises(ValueError, match="vector_fp_lanes"):
        vcu118_meta.validate_vcu118_metadata(
            record, expected_schemas=(record["schema"],)
        )


def test_vcu118_legacy_image_without_fp_lanes(tmp_path: Path) -> None:
    """An older image without a lane count still has a valid profile."""
    image = _managed_helpers._write_vcu118_image(tmp_path, 256)
    path = image.with_suffix(".bit.json")
    record = json.loads(path.read_text())
    del record["vector_fp_lanes"]
    path.write_text(json.dumps(record))
    assert programmer.read_image_sidecar(path) == record


@pytest.mark.parametrize(
    ("board", "config_name"),
    (
        ("x3", fpga_build.X3_NETLIST_CONFIG_NAME),
        ("vcu118", fpga_build.VCU118_NETLIST_CONFIG_NAME),
    ),
)
def test_completion_checks_available_netlist_identity(
    tmp_path: Path, board: str, config_name: str
) -> None:
    """Reject stale bytes or a different mode while accepting a copied image."""
    image = tmp_path / f"{board}_frost.bit"
    image.write_bytes(b"image")
    config = tmp_path / config_name
    config.write_text('{"gty_rx_eq": "DFE"}\n')
    completion = image.with_suffix(".complete.json")
    record = {
        "board": board,
        image.name: programmer.file_sha256(image),
        "gty_rx_eq": "DFE",
        config_name: programmer.file_sha256(config),
    }
    completion.write_text(json.dumps(record))
    profile = programmer.check_image_completion(image, board)
    assert profile == ({"gty_rx_eq": "DFE"} if board == "x3" else None)

    config.write_text('{"gty_rx_eq": "DFE"}\n ')
    with pytest.raises(ValueError, match=f"SHA-256 mismatch for {config_name}"):
        programmer.check_image_completion(image, board)

    config.write_text('{"gty_rx_eq": "LPM"}\n')
    record[config_name] = programmer.file_sha256(config)
    completion.write_text(json.dumps(record))
    with pytest.raises(ValueError, match=f"gty_rx_eq disagrees with {config_name}"):
        programmer.check_image_completion(image, board)

    config.rename(tmp_path / "archived.json")
    assert programmer.check_image_completion(image, board) is None


@pytest.mark.parametrize("altered_mode", (None, "LPM"))
def test_completion_binds_gty_to_vcu118_image_profile(
    tmp_path: Path, altered_mode: str | None
) -> None:
    """The profile and completion record must report the same receiver mode."""
    image = _managed_helpers._write_vcu118_image(tmp_path, 256)
    sidecar = image.with_suffix(".bit.json")
    profile = json.loads(sidecar.read_text())
    profile["gty_rx_eq"] = "DFE"
    sidecar.write_text(json.dumps(profile))
    completion = image.with_suffix(".complete.json")
    record = {
        "board": "vcu118",
        image.name: programmer.file_sha256(image),
        sidecar.name: programmer.file_sha256(sidecar),
        "gty_rx_eq": "DFE",
    }
    completion.write_text(json.dumps(record))
    assert programmer.check_image_completion(image, "vcu118") == profile
    if altered_mode is None:
        del record["gty_rx_eq"]
    else:
        record["gty_rx_eq"] = altered_mode
    completion.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="gty_rx_eq disagrees with"):
        programmer.check_image_completion(image, "vcu118")


@pytest.mark.parametrize("lanes", (False, 2.0, "2", None, 1, 99))
def test_completion_rejects_invalid_fp_lanes(tmp_path: Path, lanes: object) -> None:
    """A malformed optional lane count invalidates the completion record."""
    image = tmp_path / "x3_frost.bit"
    image.write_bytes(b"image")
    record = {
        "board": "x3",
        image.name: fpga_build.file_sha256(image),
        "vector_fp_lanes": lanes,
    }
    image.with_suffix(".complete.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="invalid vector_fp_lanes"):
        programmer.check_image_completion(image, "x3")


def test_vcu118_image_handoff_binds_dfe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VCU118 final handoff propagates gty_rx_eq into .bit.json and .complete.json."""
    work = tmp_path / "work"
    fpga_build.write_vcu118_netlist_config(
        work,
        vector=False,
        vlen=0,
        cpu_clock_hz=fpga_build.VCU118_SCALAR_CLOCK_FREQ,
        misaligned_hw=True,
        ddr_capacity_log2_bytes=31,
        fp_switches=fpga_build.selected_fp_switches({}, vector=False, vlen=0),
        gty_rx_eq="DFE",
    )
    _qualify_chain(work, "vcu118", "route", final=True)
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "DFE")
    monkeypatch.setattr(fpga_build, "run_step", lambda *a, **k: (True, 0.05, "final"))

    def fake_image_step(_cmd: list[str], cwd: Path) -> int:
        _write_final_reports(cwd)
        (cwd / "vcu118_frost.bit").write_bytes(b"vcu118-dfe-image")
        return 0

    monkeypatch.setattr(fpga_build, "run_vivado_step", fake_image_step)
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
            "--vivado-path",
            "unused",
        ],
    )
    fpga_build.main()
    image = work / "vcu118_frost.bit"
    sidecar = json.loads((image.parent / f"{image.name}.json").read_text())
    assert sidecar["gty_rx_eq"] == "DFE"
    vcu118_meta.validate_vcu118_metadata(sidecar, expected_schemas=(sidecar["schema"],))
    handoff = json.loads(image.with_suffix(".complete.json").read_text())
    assert handoff["gty_rx_eq"] == "DFE"
    assert handoff[fpga_build.VCU118_NETLIST_CONFIG_NAME] == fpga_build.file_sha256(
        work / fpga_build.VCU118_NETLIST_CONFIG_NAME
    )
    assert programmer.check_image_completion(image, "vcu118") == sidecar
    assert handoff["vector_fp_lanes"] == sidecar["vector_fp_lanes"] == 0
    handoff["vector_fp_lanes"] = 2
    image.with_suffix(".complete.json").write_text(json.dumps(handoff))
    with pytest.raises(ValueError, match="vector_fp_lanes disagrees"):
        programmer.check_image_completion(image, "vcu118")


def test_non_gty_board_acquires_no_gty_identity_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A board without GTY IP does not require FROST_GTY_RX_EQ and rejects --gty-rx-eq."""
    monkeypatch.setitem(
        fpga_build.BOARD_CONFIG,
        "bram_only",
        {
            "clock_freq": 100_000_000,
            "is_ultrascale": True,
            "synth_directive": "Default",
        },
    )
    monkeypatch.setitem(fpga_build.BOARD_HAS_GTY, "bram_only", False)
    assert not fpga_build.board_has_gty("bram_only")
    work = tmp_path / "work"
    work.mkdir()
    # Even with an unrelated/malformed FROST_GTY_RX_EQ in env, non-GTY board skips check.
    monkeypatch.setenv(fpga_build.GTY_RX_EQ_ENV, "NOT_A_GTY_MODE")
    assert fpga_build.require_board_gty_rx_eq(work, "bram_only") is None

    # Explicitly passing --gty-rx-eq for a board without GTY IP is rejected cleanly.
    monkeypatch.setattr(
        fpga_build, "run_vivado_step", lambda *a, **k: pytest.fail("tool launched")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "bram_only",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "synth",
            "--gty-rx-eq",
            "DFE",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert "--gty-rx-eq is only supported for boards with a GTY transceiver" in (
        capsys.readouterr().err
    )
