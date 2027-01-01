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

"""Shared whole-design timing and completed utilization report checks."""

from collections.abc import Mapping
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
try:
    from zvvm import Profile as ZvvmProfile
finally:
    sys.path.pop(0)

X3_NETLIST_CONFIG_NAME = "netlist_config.json"
X3_NETLIST_SCHEMA = "x3_netlist_config_v8"
X3_PLACE_LOG_NAME = "post_place_vivado.log"
X3_BASE_CLOCK = 322265625
GTY_RX_EQ_ENV = "FROST_GTY_RX_EQ"
GTY_RX_EQ_DEFAULT = "LPM"
GTY_RX_EQ_MODES = ("LPM", "DFE")

# Numeric vector and floating-point switches, with the values the RTL uses when
# they are unset. build.py records each from the environment, or that default,
# and build_step.tcl defines the same value for synthesis on both boards.
MUL_LANES_ENV = "FROST_VEC_MUL_LANES"
MUL_LANES_DEFAULT = 8
FP_SWITCHES = {
    "FROST_VEC_FP_ROLLING": 1,
    "FROST_VECTOR_DOT4": 1,
    "FROST_DOT_FP_PAIR": 1,
    "FROST_ZFBFMIN": 1,
    "FROST_VECTOR_ZVFBFMIN": 1,
    "FROST_VECTOR_ZVFBFWMA": 1,
    "FROST_VECTOR_BF16_ROLLING": 1,
    "FROST_VECTOR_ZVFH": 1,
    "FROST_VEC_EARLY_LOAD": 1,
    "FROST_VEC_STRIDE_SPAN": 1,
    "FROST_VEC_FAST_TURN": 1,
    "FROST_VEC_SUM_UNIT": 1,
    "FROST_VECTOR_ZVVM_STATE": 0,
    "FROST_VECTOR_ZVVM_TILE": 1,
    "FROST_VECTOR_ZVVM_INT": 1,
    "FROST_VECTOR_ZVVM_BF16": 1,
}

# Report prefix in the main work directory.
STEP_REPORT_PREFIX = {
    "synth": "post_synth",
    "opt": "post_opt",
    "place": "post_place",
    "post_place_physopt": "post_place_physopt",
    "route": "post_route",
    "post_route_physopt": "post_route_physopt",
    "second_route": "post_second_route",
    "post_second_route_physopt": "final",
}


class TimingSummary(TypedDict, total=False):
    """Parsed setup, hold and pulse-width fields from a Vivado timing report."""

    wns_ns: float
    tns_ns: float
    failing_endpoints: int
    total_endpoints: int
    whs_ns: float
    ths_ns: float
    hold_failing: int
    hold_total: int
    wpws_ns: float
    tpws_ns: float
    pulse_failing: int
    pulse_total: int


def parse_timing(report: str) -> TimingSummary:
    """Parse one design row, excluding per-clock tables and nonfinite fields."""
    header = re.search(
        r"(?m)^[ \t]*WNS\(ns\)[ \t]+TNS\(ns\)[^\n]*\n[ \t-]+\n[ \t]*([^\n]+)", report
    )
    if not header:
        return {}
    fields = header[1].split()
    if len(fields) not in (8, 12):
        return {}
    groups = []
    for index in range(0, len(fields), 4):
        worst, total, failures, endpoints = fields[index : index + 4]
        if (
            not all(
                re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", n) and math.isfinite(float(n))
                for n in (worst, total)
            )
            or not all(re.fullmatch(r"[0-9]{1,12}", n) for n in (failures, endpoints))
            or not 0 <= int(failures) <= int(endpoints)
            or not int(endpoints)
        ):
            return {}
        groups.append((float(worst), float(total), int(failures), int(endpoints)))
    result: TimingSummary = {}
    (
        result["wns_ns"],
        result["tns_ns"],
        result["failing_endpoints"],
        result["total_endpoints"],
    ) = groups[0]
    result["whs_ns"], result["ths_ns"], result["hold_failing"], result["hold_total"] = (
        groups[1]
    )
    # Earlier reports with no pulse-width columns are informational only.
    if len(groups) == 3:
        (
            result["wpws_ns"],
            result["tpws_ns"],
            result["pulse_failing"],
            result["pulse_total"],
        ) = groups[2]
    return result


def timing_group_passes(
    wns: float | None, tns: float | None, failing_endpoints: int | None
) -> bool:
    """Require zero failed endpoints as well as nonnegative worst and total margins."""
    return (
        wns is not None
        and wns >= 0
        and tns is not None
        and tns >= 0
        and failing_endpoints == 0
    )


def timing_met(summary: TimingSummary) -> bool:
    """All three sets of endpoints must be present and clean."""
    return (
        summary.get("total_endpoints", 0) > 0
        and timing_group_passes(
            summary.get("wns_ns"),
            summary.get("tns_ns"),
            summary.get("failing_endpoints"),
        )
        and summary.get("hold_total", 0) > 0
        and timing_group_passes(
            summary.get("whs_ns"), summary.get("ths_ns"), summary.get("hold_failing")
        )
        and summary.get("pulse_total", 0) > 0
        and timing_group_passes(
            summary.get("wpws_ns"), summary.get("tpws_ns"), summary.get("pulse_failing")
        )
    )


def selected_fp_switches(
    env: Mapping[str, str],
    *,
    vector: bool | None = None,
    vlen: int | None = None,
    dot4: bool | None = None,
) -> dict[str, int]:
    """Read the switches in FP_SWITCHES with build_step.tcl's rule for each value."""
    if vector is None:
        vector = env.get("FROST_VECTOR", "") != "0"
    if vlen is None:
        raw_vlen = env.get("FROST_VLEN", "")
        vlen = int(raw_vlen) if raw_vlen.isdigit() else (256 if raw_vlen == "" else 0)
    fp_supported = bool(vector) and vlen in (256, 512)

    selected: dict[str, int] = {}
    for name, default in FP_SWITCHES.items():
        if name in env:
            value = env[name]
            if value not in ("0", "1"):
                raise ValueError(f"{name} must be 0 or 1, not {value!r}")
            selected[name] = int(value)
        else:
            selected[name] = default

    # Only the 512-bit vector configuration has a choice of lane count.
    if vector and vlen == 512:
        lanes = env.get(MUL_LANES_ENV, str(MUL_LANES_DEFAULT))
        if lanes not in ("4", "8"):
            raise ValueError(f"{MUL_LANES_ENV} must be 4 or 8, got {lanes!r}")
        selected[MUL_LANES_ENV] = int(lanes)

    if dot4 is not None and "FROST_VECTOR_DOT4" not in env:
        selected["FROST_VECTOR_DOT4"] = int(dot4)
    effective_dot4 = selected["FROST_VECTOR_DOT4"] == 1

    if "FROST_VEC_FP_ROLLING" not in env and not fp_supported:
        selected["FROST_VEC_FP_ROLLING"] = 0
    if "FROST_DOT_FP_PAIR" not in env and not (fp_supported and effective_dot4):
        selected["FROST_DOT_FP_PAIR"] = 0
    if "FROST_VECTOR_BF16_ROLLING" not in env:
        selected["FROST_VECTOR_BF16_ROLLING"] = (
            1 if fp_supported and selected["FROST_VECTOR_ZVFBFMIN"] == 1 else 0
        )
    # Scalar stamps may use zero as the absent width.
    matrix = ZvvmProfile.from_env(env, vector=vector, vlen=vlen if vector else 256)
    for definition in matrix.defines:
        key, value = definition.split("=")
        selected[key] = int(value)
    return selected


def require_fp_switches(config: Mapping[str, Any], selected: Mapping[str, int]) -> None:
    """Reject a netlist whose recorded switches are missing or not the selected ones."""
    recorded = config.get("fp_switches")
    if recorded is None:
        raise ValueError(
            "the checkpoint does not record its vector and floating-point switches"
        )
    if not isinstance(recorded, Mapping):
        raise ValueError(
            "the checkpoint's fp_switches record must give an integer for each of "
            + ", ".join(selected)
        )
    # Legacy checkpoints written before FROST_VECTOR_DOT4 was recorded built
    # with its RTL default (1). Fill that default in memory only when all other
    # switch keys match.
    effective_recorded: Mapping[str, Any] = recorded
    if (
        "FROST_VECTOR_DOT4" in selected
        and "FROST_VECTOR_DOT4" not in recorded
        and recorded.keys() == selected.keys() - {"FROST_VECTOR_DOT4"}
    ):
        effective_recorded = {**recorded, "FROST_VECTOR_DOT4": 1}
    if effective_recorded.keys() != selected.keys() or any(
        type(value) is not int for value in effective_recorded.values()
    ):
        raise ValueError(
            "the checkpoint's fp_switches record must give an integer for each of "
            + ", ".join(selected)
        )
    conflicts = [
        f"{name}={effective_recorded[name]} (this run selects {value})"
        for name, value in selected.items()
        if effective_recorded[name] != value
    ]
    if conflicts:
        raise ValueError("the checkpoint was built with " + ", ".join(conflicts))


def selected_gty_rx_eq(env: Mapping[str, str], *, cli_value: str | None = None) -> str:
    """Resolve FROST_GTY_RX_EQ with build_step.tcl's unset/empty and case rules.

    Unset or empty environment values select ``LPM`` (matching Tcl's
    ``getenv_default FROST_GTY_RX_EQ LPM``). Any non-empty value must match
    ``LPM`` or ``DFE`` case-sensitively. When ``cli_value`` is also provided,
    an explicit conflicting environment value is rejected.
    """
    raw_env = env.get(GTY_RX_EQ_ENV)
    env_explicit = raw_env is not None and raw_env != ""
    if env_explicit and raw_env not in GTY_RX_EQ_MODES:
        raise ValueError(f"{GTY_RX_EQ_ENV} must be LPM or DFE, not {raw_env!r}")
    if cli_value is not None and cli_value not in GTY_RX_EQ_MODES:
        raise ValueError(f"--gty-rx-eq must be LPM or DFE, not {cli_value!r}")
    if cli_value is not None and env_explicit and cli_value != raw_env:
        raise ValueError(
            f"--gty-rx-eq {cli_value} conflicts with {GTY_RX_EQ_ENV}={raw_env}"
        )
    if cli_value is not None:
        return cli_value
    return raw_env if env_explicit else GTY_RX_EQ_DEFAULT


def require_gty_rx_eq(config: Mapping[str, Any], selected: str) -> str:
    """Reject a checkpoint whose GTY RX equalization mode is missing or differs."""
    if selected not in GTY_RX_EQ_MODES:
        raise ValueError(f"{GTY_RX_EQ_ENV} must be LPM or DFE, not {selected!r}")
    recorded = config.get("gty_rx_eq")
    if recorded is None:
        raise ValueError("the checkpoint does not record its GTY RX equalization mode")
    if not isinstance(recorded, str) or recorded not in GTY_RX_EQ_MODES:
        raise ValueError(
            f"the checkpoint's gty_rx_eq record must be LPM or DFE, not {recorded!r}"
        )
    if recorded != selected:
        raise ValueError(
            f"the checkpoint was built with {GTY_RX_EQ_ENV}={recorded} "
            f"(this run selects {selected})"
        )
    return recorded


def _parse_x3_netlist_config(raw: bytes) -> dict[str, Any]:
    """Validate synthesis settings from JSON bytes and fill optional defaults."""
    config = json.loads(raw.decode("utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"{X3_NETLIST_CONFIG_NAME} must be a JSON object")
    if config.get("schema") != X3_NETLIST_SCHEMA:
        raise ValueError("unsupported X3 netlist configuration schema")
    config.setdefault("normal_fetch_lines", 256)
    config.setdefault("perf_counters", 0)
    config.setdefault("debug_ila", False)
    config.setdefault("vector", True)
    config.setdefault("rvy", 0)
    config.setdefault("rvy_hybrid", 0)
    for key in (
        "cpu_base_clock_hz",
        "cpu_clock_div",
        "ddr_capacity_log2_bytes",
        "normal_fetch_lines",
        "perf_counters",
    ):
        if type(config.get(key)) is not int:
            raise ValueError(f"X3 netlist configuration requires an integer {key}")
    for key in ("rvy", "rvy_hybrid"):
        if type(config[key]) is not int or config[key] not in (0, 1):
            raise ValueError(f"X3 {key} must be 0 or 1")
    if config["rvy"] != config["rvy_hybrid"]:
        raise ValueError("X3 rvy and rvy_hybrid must match")
    if config["perf_counters"] not in (0, 1):
        raise ValueError("X3 perf_counters must be 0 or 1")
    if not isinstance(config["debug_ila"], bool):
        raise ValueError("X3 debug_ila must be a boolean")
    if not isinstance(config["vector"], bool):
        raise ValueError("X3 vector must be a boolean")
    lanes = config.get("vector_fp_lanes")
    if type(lanes) is not int or lanes not in ((2, 4) if config["vector"] else (0,)):
        raise ValueError("X3 vector_fp_lanes must be 2 or 4 with vectors and 0 without")
    gty_rx_eq = config.get("gty_rx_eq")
    if gty_rx_eq is None:
        raise ValueError("the checkpoint does not record its GTY RX equalization mode")
    if not isinstance(gty_rx_eq, str) or gty_rx_eq not in GTY_RX_EQ_MODES:
        raise ValueError(
            f"the checkpoint's gty_rx_eq record must be LPM or DFE, not {gty_rx_eq!r}"
        )
    return config


def read_x3_netlist_config(main_work: Path) -> dict[str, Any]:
    """Validate synthesis settings and fill optional defaults in memory only."""
    return _parse_x3_netlist_config((main_work / X3_NETLIST_CONFIG_NAME).read_bytes())


def _is_reference_x3_config(config: Mapping[str, Any]) -> bool:
    """Return True when parsed X3 synthesis settings match the reference build."""
    try:
        require_fp_switches(config, FP_SWITCHES)
        require_gty_rx_eq(config, GTY_RX_EQ_DEFAULT)
    except ValueError:
        return False
    return (
        config["cpu_base_clock_hz"] == X3_BASE_CLOCK
        and config["cpu_clock_div"] == 1
        and config["ddr_capacity_log2_bytes"] == 30
        and config["normal_fetch_lines"] == 256
        and config["perf_counters"] == 0
        and config["vector"]
        and config["vector_fp_lanes"] == 4
        and not config["debug_ila"]
        # An RVY netlist is not the reference design.
        and config["rvy"] == 0
        and config["rvy_hybrid"] == 0
    )


def is_reference_x3_netlist(main_work: Path) -> bool:
    """Only a default X3 build, with the vector unit and no probes or counters.

    Its vector, floating-point, and GTY RX equalization settings must be
    recorded and have their defaults.
    """
    try:
        config = read_x3_netlist_config(main_work)
    except (OSError, ValueError):
        return False
    return _is_reference_x3_config(config)


def _normalize_report_text(raw: bytes) -> str:
    """Decode verified report bytes with universal newline normalization."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _build_report_identity(
    work: Path,
    board: str,
    stage: str,
    *,
    config_bytes: bytes | None = None,
    util_bytes: bytes | None = None,
    timing_bytes: bytes | None = None,
    place_log_bytes: bytes | None = None,
    include_place_log: bool | None = None,
) -> dict[str, str]:
    """Build the verified report receipt from bytes read once."""
    if stage not in STEP_REPORT_PREFIX.values():
        raise ValueError("Unknown report stage")
    record = {"board": board, "stage": stage}
    cfg_raw = (
        (work / X3_NETLIST_CONFIG_NAME).read_bytes()
        if config_bytes is None
        else config_bytes
    )
    if board == "x3":
        config = _parse_x3_netlist_config(cfg_raw)
        record["gty_rx_eq"] = config["gty_rx_eq"]
    record[X3_NETLIST_CONFIG_NAME] = hashlib.sha256(cfg_raw).hexdigest()
    with (work / f"{stage}.dcp").open("rb") as handle:
        record[f"{stage}.dcp"] = hashlib.file_digest(handle, "sha256").hexdigest()
    util_raw = (
        (work / f"{stage}_util.rpt").read_bytes() if util_bytes is None else util_bytes
    )
    timing_raw = (
        (work / f"{stage}_timing.rpt").read_bytes()
        if timing_bytes is None
        else timing_bytes
    )
    record[f"{stage}_util.rpt"] = hashlib.sha256(util_raw).hexdigest()
    record[f"{stage}_timing.rpt"] = hashlib.sha256(timing_raw).hexdigest()
    if board == "x3" and stage == "post_place":
        log_path = work / X3_PLACE_LOG_NAME
        bind_log = (
            log_path.is_file() if include_place_log is None else include_place_log
        )
        if bind_log:
            log_raw = (
                log_path.read_bytes() if place_log_bytes is None else place_log_bytes
            )
            record[X3_PLACE_LOG_NAME] = hashlib.sha256(log_raw).hexdigest()
    return record


def report_identity(work: Path, board: str, stage: str) -> dict[str, str]:
    """Tie the selected reports to the exact producing checkpoint and configuration."""
    return _build_report_identity(work, board, stage)


def record_reports(work: Path, board: str, stage: str) -> None:
    """Publish only after completing and qualifying the stage."""
    if board == "x3":
        data = report_identity(work, board, stage)
        (work / "completed_reports.json").write_text(json.dumps(data, indent=2) + "\n")


def completed_report_stage(
    work: Path,
    board: str,
    requested: str | None,
    *,
    report_text: dict[str, str] | None = None,
) -> str | None:
    """Verify the completed reference stage and optionally snapshot its reports."""
    if board != "x3":
        return None
    try:
        config_bytes = (work / X3_NETLIST_CONFIG_NAME).read_bytes()
        config = _parse_x3_netlist_config(config_bytes)
    except (OSError, ValueError):
        return None
    if not _is_reference_x3_config(config):
        return None
    try:
        data = json.loads((work / "completed_reports.json").read_text())
        if not isinstance(data, dict) or not isinstance(
            stage := data.get("stage"), str
        ):
            return None
        if stage not in STEP_REPORT_PREFIX.values():
            return None
        if requested is not None and requested != stage:
            return None
        util_bytes = (work / f"{stage}_util.rpt").read_bytes()
        timing_bytes = (work / f"{stage}_timing.rpt").read_bytes()
        has_place_log = (
            board == "x3" and stage == "post_place" and X3_PLACE_LOG_NAME in data
        )
        place_log_bytes = (
            (work / X3_PLACE_LOG_NAME).read_bytes() if has_place_log else None
        )
        expected = _build_report_identity(
            work,
            board,
            stage,
            config_bytes=config_bytes,
            util_bytes=util_bytes,
            timing_bytes=timing_bytes,
            place_log_bytes=place_log_bytes,
            include_place_log=has_place_log,
        )
        if data == expected:
            if report_text is not None:
                report_text["util"] = _normalize_report_text(util_bytes)
                report_text["timing"] = _normalize_report_text(timing_bytes)
                if place_log_bytes is not None:
                    report_text["place_log"] = _normalize_report_text(place_log_bytes)
            return stage
    except (OSError, ValueError) as error:
        print(f"Warning: Selected reports could not be verified: {error}")
    return None
