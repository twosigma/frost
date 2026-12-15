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

"""Validate PAIR captures and retain raw records with repeatability statistics."""

import argparse
import hashlib
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


GROUPS = {
    "copy_pair_main_pairs": 6,
    "copy_pair_main_steady": 8,
    "copy_pair_main_chases": 3,
    "copy_pair_main_dma_cont": 6,
    "copy_pair_main_dma_periodic": 6,
    "copy_pair_main_strides": 2,
    "dram_timing_main_chases": 2,
    "dram_timing_main_rows": 2,
    "dram_timing_main_refresh": 1,
    "dram_timing_main_banks": 2,
}
MASKS = dict(zip(GROUPS, (0x7, 0x18, 0x20, 0x40, 0x80, 0x100, 0x3, 0xC, 0x10, 0x20)))

COPY_GROUPS = (
    ("copy_clean", "copy_dirty"),
    ("write_clean", "write_dirty"),
    ("read_clean", "read_dirty"),
    ("copy_steady_h1", "copy_steady_h2", "copy_offset_h1", "copy_offset_h2"),
    ("write_steady_h1", "write_steady_h2", "read_steady_h1", "read_steady_h2"),
    ("chase_l2", "chase_dram", "chase_dram_dirty"),
    (
        "copy_dma_h1",
        "copy_dma_h2",
        "read_dma_h1",
        "read_dma_h2",
        "stride16_dma",
        "stride32_dma",
    ),
    (
        "copy_dmap_h1",
        "copy_dmap_h2",
        "read_dmap_h1",
        "read_dmap_h2",
        "stride16_dmap",
        "stride32_dmap",
    ),
    ("stride16", "stride32"),
)
DRAM_GROUPS = (
    ("chase_dram",),
    ("chase_dram_dirty",),
    ("row_hits",),
    ("row_conflicts",),
    ("refresh_samples",),
    ("seven_banks", "one_bank"),
)

PERIODIC_CYCLES = 131072
PERIODIC_BYTES = 2048
PREFETCH_PAUSE_COUNTER = 139


def set_handler_bound(
    row: dict[str, Any], count: int, elapsed: int, source: str
) -> None:
    """Apply the same duty and reserve requirements to explicit upper bounds."""
    if elapsed < row["isr_cycles"] or bool(count) != bool(elapsed):
        raise ValueError("inconsistent interrupt observation")
    row["interrupts"] = count
    row["handler_duty_source"] = source
    row["handler_cycles_upper_bound"] = elapsed
    row["handler_duty_upper_bound"] = elapsed / row["cycles"]
    row["handler_steady_duty_upper_bound"] = (
        elapsed / (count * PERIODIC_CYCLES) if count else None
    )
    row["handler_duty_headroom"] = (
        1 - elapsed * 200 / (count * PERIODIC_CYCLES) if count else None
    )
    row["periodic_duty_valid"] = (
        count > 0
        and elapsed * 200 < row["cycles"]
        and elapsed * 250 <= count * PERIODIC_CYCLES
        and row["refused_starts"] == 0
    )


def check_service_capture(
    case: str, text: str, records: list[dict[str, Any]], periodic: bool
) -> dict[str, int]:
    """Check a routed simulation against the shift-3 workload and DMA contract."""
    service = re.findall(
        r"^CAPTURE_SERVICE paused=(\d+) unpaused=(\d+) timer_handler=([01])$",
        text,
        re.M,
    )
    if len(service) != 1:
        raise ValueError(f"{case}: require one service monitor report")
    paused, unpaused, timer_handler = map(int, service[0])
    dma = case in {"copy_pair_main_dma_cont", "copy_pair_main_dma_periodic"}
    if not unpaused or bool(paused) != dma:
        raise ValueError(f"{case}: wrong prefetch pause activity")
    if bool(timer_handler) != periodic:
        raise ValueError(f"{case}: wrong timer handler for this image")
    for row in records:
        kernel = row["kernel"]
        if kernel in {"seven_banks", "one_bank"}:
            # Full groups of seven, with the last four of 2048 loads omitted.
            payload, moved = 2044, 2044 * 8
        elif case.startswith("dram_timing_") or case == "copy_pair_main_chases":
            payload, moved = 2048, 2048 * 8
        else:
            payload = (64 if case == "copy_pair_main_pairs" else 512) * 1024
            moved = payload
            if kernel.startswith("copy_"):
                moved *= 2
            elif kernel.startswith("stride16"):
                moved //= 2
            elif kernel.startswith("stride32"):
                moved //= 4
        if (row["bytes"], row["moved"]) != (payload, moved):
            raise ValueError(f"{case}:{kernel}: wrong payload or movement")
        if row["observed_instret"] < moved // 8:
            raise ValueError(f"{case}:{kernel}: too few retirements for the work")
        pause_cycles = row["pc"][PREFETCH_PAUSE_COUNTER]
        if dma and (not row["dma_lines"] or not pause_cycles):
            raise ValueError(f"{case}:{kernel}: no DMA progress or pause in the window")
        if not dma and (row["dma_lines"] or row["dma_busy_end"] or pause_cycles):
            raise ValueError(f"{case}:{kernel}: unexpected DMA activity")
        if periodic and (
            not row.get("interrupts")
            or not row.get("observed_request_cycles")
            or row["handler_duty_source"] != "deadline_resume_v1"
            or not row.get("observer_handler_cycles_upper_bound")
        ):
            raise ValueError(f"{case}:{kernel}: missing periodic interrupt evidence")
    return {"paused": paused, "unpaused": unpaused, "timer_handler": timer_handler}


def read_capture(path: Path, *, service_case: str | None = None) -> dict[str, Any]:
    """Require a successful program and complete, nonzero measured windows."""
    text = path.read_text(errors="replace").replace("\r", "\n")
    if not re.search(r"^<<PASS>>", text, re.M):
        raise ValueError(f"{path.name}: no final success marker")
    if re.search(r"<<FAIL>>|ERROR word=|trap=", text):
        raise ValueError(f"{path.name}: failed data or trap check")
    counts = re.findall(r"CAPTURE pc_count=(\d+) framing=2$", text, re.M)
    if counts != ["141"]:
        raise ValueError(
            f"{path.name}: require one framing=2 execution with 141 counters"
        )
    headers = re.findall(
        r"^(COPY_PAIR|DRAM_TIMING) shift=(\d+) kernels=([0-9a-fA-F]+)\b", text, re.M
    )
    if len(headers) != 1:
        raise ValueError(f"{path.name}: missing or duplicate program header")
    app, shift, mask_text = headers[0]
    dma_lengths = re.findall(r"^COPY_PAIR .* dma_len_shift=(\d+)$", text, re.M)
    dma_len_shift = int(dma_lengths[0]) if dma_lengths else 0
    if dma_len_shift > 3 or len(dma_lengths) > 1:
        raise ValueError(f"{path.name}: invalid DMA length setting")
    groups = COPY_GROUPS if app == "COPY_PAIR" else DRAM_GROUPS
    mask = int(mask_text, 16)
    if not 0 <= int(shift) <= 3 or not 0 < mask < (1 << len(groups)):
        raise ValueError(f"{path.name}: invalid scale or kernel mask")
    schedule = re.findall(r"^DMA_PERIODIC period=(\d+) bytes=(\d+)$", text, re.M)
    periodic = app == "COPY_PAIR" and bool(mask & (1 << 7))
    if schedule != ([(str(PERIODIC_CYCLES), str(PERIODIC_BYTES))] if periodic else []):
        raise ValueError(f"{path.name}: missing or unsupported periodic schedule")
    expected_names = [
        name for bit, group in enumerate(groups) if mask & (1 << bit) for name in group
    ]
    records = []
    names = set()
    for raw in re.findall(r"^PAIR [^\n]+", text, re.M):
        fields = dict(part.split("=", 1) for part in raw.split()[1:])
        name = fields.pop("kernel")
        if name in names:
            raise ValueError(f"{path.name}: duplicate window {name}")
        names.add(name)
        pc = [int(x) for x in fields.pop("pc", "").split(",") if x]
        if len(pc) != int(counts[0]):
            raise ValueError(f"{path.name}: truncated profiling counters")
        row: dict[str, Any] = {key: int(value) for key, value in fields.items()}
        required = {
            "bytes",
            "moved",
            "cycles",
            "instret",
            "hpm3",
            "hpm4",
            "hpm5",
            "hpm6",
            "hpm7",
            "hpm8",
            "dma_lines",
            "dma_busy_end",
            "isr_cycles",
            "refused_starts",
        }
        if row.keys() != required or any(value < 0 for value in row.values()):
            raise ValueError(f"{path.name}: incomplete or invalid numeric fields")
        if not row["cycles"] or not row["bytes"]:
            raise ValueError(f"{path.name}: zero-length window")
        row.update(kernel=name, pc=pc, raw=raw)
        row["continuous_overlap_valid"] = not (
            "_dma" in name and "_dmap" not in name
        ) or bool(row["dma_busy_end"])
        # The executable's interrupt save/restore and return cost is additional.
        row["handler_body_duty"] = row["isr_cycles"] / row["cycles"]
        row["periodic_duty_valid"] = (
            (False if row["handler_body_duty"] >= 0.005 else None)
            if "_dmap" in name
            else True
        )
        records.append(row)
    if [row["kernel"] for row in records] != expected_names:
        raise ValueError(f"{path.name}: missing, unexpected or reordered kernels")
    interrupts = re.findall(
        r"^CAPTURE_ISR window=(\d+) interrupts=(\d+) cycles=(\d+)$", text, re.M
    )
    if interrupts:
        if [int(row[0]) for row in interrupts] != list(range(len(records))):
            raise ValueError(f"{path.name}: incomplete interrupt observations")
        for row, (_, count, elapsed) in zip(records, interrupts):
            if "_dmap" not in row["kernel"]:
                if int(count) or int(elapsed) or row["isr_cycles"]:
                    raise ValueError(f"{path.name}: inconsistent interrupt observation")
                continue
            set_handler_bound(row, int(count), int(elapsed), "retirement_observer")
    duty = re.findall(
        r"^CAPTURE_DUTY kernel=(\w+) method=deadline_resume_v1 "
        r"interrupts=(\d+) cycles=(\d+) clock_ok=1$",
        text,
        re.M,
    )
    duty_lines = re.findall(r"^CAPTURE_DUTY[^\n]*", text, re.M)
    periodic_rows = [row for row in records if "_dmap" in row["kernel"]]
    if duty_lines:
        if len(duty_lines) != len(duty) or [item[0] for item in duty] != [
            row["kernel"] for row in periodic_rows
        ]:
            raise ValueError(f"{path.name}: incomplete or invalid firmware duty bounds")
        for row, (_, count, elapsed) in zip(periodic_rows, duty):
            if interrupts:
                if row["interrupts"] != int(count):
                    raise ValueError(
                        f"{path.name}: firmware and observer counts differ"
                    )
                row["observer_handler_cycles_upper_bound"] = row[
                    "handler_cycles_upper_bound"
                ]
            set_handler_bound(row, int(count), int(elapsed), "deadline_resume_v1")
    requests = re.findall(
        r"^CAPTURE_IRQ window=(\d+) interrupts=(\d+) cycles=(\d+)$", text, re.M
    )
    if requests:
        if [int(item[0]) for item in requests] != list(range(len(records))):
            raise ValueError(f"{path.name}: incomplete request observations")
        for row, (_, count, elapsed) in zip(records, requests):
            if "_dmap" not in row["kernel"]:
                if int(count) or int(elapsed):
                    raise ValueError(f"{path.name}: unexpected timer request")
                continue
            if int(count) != row.get("interrupts"):
                raise ValueError(f"{path.name}: request and handler counts differ")
            row["observed_request_cycles"] = int(elapsed)
            if duty and row["handler_cycles_upper_bound"] < int(elapsed):
                raise ValueError(f"{path.name}: firmware bound misses interrupt work")
    windows = re.findall(r"^CAPTURE_WINDOW window=(\d+) instret=(\d+)$", text, re.M)
    quiet = re.findall(r"^CAPTURE_QUIESCENT checks=(\d+)$", text, re.M)
    if windows or quiet:
        if (
            [int(row[0]) for row in windows] != list(range(len(records)))
            or len(quiet) != 1
            or int(quiet[0]) < len(records)
        ):
            raise ValueError(
                f"{path.name}: incomplete quiescence or retirement observations"
            )
        for row, (_, retired) in zip(records, windows):
            # Allow the short CSR/marker boundary, never a profiling-bank readout.
            if abs(row["instret"] - int(retired)) > 256:
                raise ValueError(f"{path.name}: instruction window contains extra work")
            row["observed_instret"] = int(retired)
    samples = None
    if "refresh_samples" in expected_names:
        hist = re.findall(r"^HIST bins=512 overflow=(\d+) values=([\d,]+)$", text, re.M)
        delta = re.findall(r"^DELTAS count=(\d+) values=([\d,]+)$", text, re.M)
        if len(hist) != 1 or len(delta) != 1 or int(hist[0][0]):
            raise ValueError(f"{path.name}: missing samples or sample overflow")
        bins = [int(n) for n in hist[0][1].split(",")]
        values = [int(n) for n in delta[0][1].split(",")]
        hops = 16384 >> int(shift)
        if (
            len(bins) != 512
            or sum(bins) != hops
            or int(delta[0][0]) != min(hops, 4096)
            or len(values) != min(hops, 4096)
            or any(n > 65535 for n in values)
        ):
            raise ValueError(f"{path.name}: incomplete histogram or delta sequence")
        samples = {"histogram": bins, "deltas": values}
    matched = re.fullmatch(r"(.+)_L(38|80|160)\.log", path.name)
    group = service_case or (matched[1] if matched and matched[1] in GROUPS else None)
    if group is not None:
        if (
            not windows
            or len(records) != GROUPS[group]
            or mask != MASKS[group]
            or app.lower() != group.split("_main_")[0]
            or int(shift) != 3
        ):
            raise ValueError(f"{path.name}: wrong simulation group or scale")
    capture = {
        "log": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "latency": int(matched[2]) if matched else None,
        "application": app.lower(),
        "shift": int(shift),
        "kernel_mask": mask,
        "dma_len_shift": dma_len_shift,
        "periodic_period": PERIODIC_CYCLES if periodic else None,
        "periodic_bytes": PERIODIC_BYTES if periodic else None,
        "periodic_measurement": (
            "deadline_resume_v1"
            if duty
            else "retirement_observer"
            if interrupts
            else "body_only"
        )
        if periodic
        else None,
        "framing": 2,
        "quiescent_checks": int(quiet[0]) if quiet else None,
        "records": records,
        "samples": samples,
    }
    if service_case is not None:
        capture["service"] = check_service_capture(
            service_case, text, records, periodic
        )
    return capture


def summarize(captures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute spread within each kernel and service setting, preserving all runs."""
    groups: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for capture in captures:
        setting = tuple(
            capture[key]
            for key in (
                "application",
                "shift",
                "kernel_mask",
                "dma_len_shift",
                "latency",
            )
        )
        setting += (
            capture.get("periodic_period"),
            capture.get("periodic_bytes"),
            capture.get("periodic_measurement"),
        )
        for row in capture["records"]:
            groups[(*setting, row["kernel"])].append(row["cycles"])
    result = []
    for setting, values in sorted(groups.items(), key=lambda item: str(item[0])):
        (
            application,
            shift,
            mask,
            dma_len_shift,
            latency,
            period,
            burst,
            method,
            kernel,
        ) = setting
        median = statistics.median(values)
        spread = (max(values) - min(values)) / median
        result.append(
            {
                "application": application,
                "shift": shift,
                "kernel_mask": mask,
                "dma_len_shift": dma_len_shift,
                "periodic_period": period,
                "periodic_bytes": burst,
                "periodic_measurement": method,
                "kernel": kernel,
                "latency": latency,
                "runs": len(values),
                "median_cycles": median,
                "spread": spread,
                "more_repetitions": spread > (0.01 if "chase" in kernel else 0.02),
            }
        )
    return result


def assess(captures: list[dict[str, Any]], min_runs: int) -> dict[str, Any]:
    """Keep failures, repeat requests and missing duty bounds distinct from acceptance."""
    failed, repeat, unmeasured = [], [], []
    for capture in captures:
        for row in capture["records"]:
            label = f"{capture['log']}:{row['kernel']}"
            if not row["continuous_overlap_valid"]:
                failed.append(f"{label}: continuous DMA ended early")
            if row["refused_starts"]:
                failed.append(f"{label}: refused DMA start")
            if row["periodic_duty_valid"] is False:
                failed.append(
                    f"{label}: whole-handler duty limit or 20% steady reserve "
                    "failed, or no interrupt"
                )
            elif row["periodic_duty_valid"] is None:
                unmeasured.append(f"{label}: whole-handler duty is unmeasured")
    for row in summarize(captures):
        label = f"{row['application']}:{row['kernel']}:{row['latency']}"
        if row["runs"] < min_runs:
            repeat.append(f"{label}: need at least {min_runs} identical executions")
        elif row["more_repetitions"]:
            if row["runs"] < 15:
                repeat.append(f"{label}: spread exceeds limit; retain 15 executions")
            else:
                failed.append(f"{label}: spread exceeds limit after 15 executions")
    code = 1 if failed else 3 if repeat else 4 if unmeasured else 0
    return {
        "exit_code": code,
        "failed": failed,
        "repeat": repeat,
        "unmeasured": unmeasured,
    }


def main() -> None:
    """Write validated records or fail before any calibration consumes them."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--service-case", choices=GROUPS, help="check one named BRAM service capture"
    )
    parser.add_argument("--require-matrix", action="store_true")
    parser.add_argument(
        "--check-gates",
        action="store_true",
        help="exit 1 on failed gates, 3 for repeats, 4 for unmeasured duty",
    )
    parser.add_argument("--min-runs", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.min_runs <= 15:
        parser.error("--min-runs must be between 1 and 15")
    if args.service_case is not None and (len(args.logs) != 1 or args.require_matrix):
        parser.error("--service-case requires exactly one capture log")
    if args.require_matrix:
        required = {
            f"{entry}_L{latency}.log" for entry in GROUPS for latency in (38, 80, 160)
        }
        missing = required - {path.name for path in args.logs}
        if missing:
            parser.error("missing simulations: " + ", ".join(sorted(missing)))
    try:
        captures = [
            read_capture(path, service_case=args.service_case) for path in args.logs
        ]
    except ValueError as error:
        parser.error(str(error))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    gates = assess(captures, args.min_runs)
    args.out.write_text(
        json.dumps(
            {"captures": captures, "summary": summarize(captures), "gates": gates},
            indent=2,
        )
        + "\n"
    )
    print(
        f"Recorded {len(captures)} executions, {sum(len(c['records']) for c in captures)} windows"
    )
    if args.check_gates:
        for group in ("failed", "repeat", "unmeasured"):
            for reason in gates[group]:
                print(f"{group}: {reason}")
        sys.exit(gates["exit_code"])


if __name__ == "__main__":
    main()
