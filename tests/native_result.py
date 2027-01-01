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


"""Evidence shared by the native runner's parity and vector checks."""

import hashlib
import json
from pathlib import Path
from typing import Any

CAPTURE_UART = "cpu.uart"
CAPTURE_SUMMARY = "summary.json"
IMAGE_FILES = ("sw.mem", "sw64.mem", "sw_ddr.mem")
RESET_CYCLES = 20
# Cycles that --startup-smoke runs after reset.
STARTUP_SMOKE_CYCLES = 600
# Run 1 counts from the reset-release edge. Native includes the preceding edges.
RESET_PREFIX = RESET_CYCLES - 1
# Keep the measured PASS edge separate from the check for immediate late writes.
VERDICT_CHECK_CYCLES = 32
# CoreMark uses formatted output and takes longer to write its closing CRLF.
COREMARK_CHECK_CYCLES = 512
HELLO_LINE = b"[     0 s] Frost: Hello, world!\r\n"


def image_hash(directory: Path) -> str:
    """Hash the three memory files in load order with unambiguous boundaries."""
    digest = hashlib.sha256()
    for name in IMAGE_FILES:
        data = (directory / name).read_bytes()
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def read_summary(path: Path) -> dict[str, Any]:
    """Read exactly one JSON object, rejecting ambiguous repeated fields."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError(f"{path}: duplicate summary field")
        return fields

    summary = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if not isinstance(summary, dict):
        raise ValueError(f"{path}: expected one summary object")
    return summary


def require(condition: bool, message: str) -> None:
    """Keep CLI checks active under python -O as well as in pytest."""
    if not condition:
        raise AssertionError(message)


def check_completion(
    name: str,
    summary: dict[str, Any],
    uart: bytes,
    *,
    drain: int,
    check: int,
    expected_runs: int = 1,
) -> None:
    """Verify a completed, checked run measured from cold reset through the drain."""
    require(
        type(expected_runs) is int and expected_runs >= 1,
        f"{name}: invalid expected_runs={expected_runs!r}",
    )
    require(
        summary.get("stop_reason") == "marker"
        and summary.get("passed") is True
        and summary.get("failed") is False,
        f"{name}: no successful marker stop ({summary.get('stop_reason')!r})",
    )
    require(
        summary.get("assertions_armed") is True, f"{name}: assertions_armed is not true"
    )
    for key in (
        "reset_cycles",
        "cycles",
        "marker_cycle",
        "drain_cycles",
        "verdict_check_cycles",
        "uart_bytes",
    ):
        require(
            type(summary.get(key)) is int, f"{name}: invalid {key}={summary.get(key)!r}"
        )
    require(summary["reset_cycles"] == RESET_CYCLES, f"{name}: unexpected reset_cycles")
    require(summary["drain_cycles"] == drain, f"{name}: unexpected drain_cycles")
    require(
        summary["verdict_check_cycles"] == check, f"{name}: incomplete verdict check"
    )
    marker = summary["marker_cycle"]
    require(
        marker > RESET_CYCLES and summary["cycles"] == marker + drain,
        f"{name}: cycles must equal marker_cycle after reset plus drain_cycles",
    )
    require(
        bool(uart) and summary["uart_bytes"] == len(uart),
        f"{name}: uart_bytes does not match nonempty CPU UART capture",
    )
    for failure in (b"<<FAIL>>", b"<<TRAP>>", b"ERROR!"):
        require(failure not in uart, f"{name}: UART contained {failure!r}")

    multiboot_keys = ("runs_requested", "runs_completed", "total_cycles", "boots")
    if expected_runs > 1 or any(key in summary for key in multiboot_keys):
        for key in ("runs_requested", "runs_completed", "total_cycles"):
            require(
                type(summary.get(key)) is int,
                f"{name}: invalid {key}={summary.get(key)!r}",
            )
        require(
            summary["runs_requested"] == expected_runs,
            f"{name}: runs_requested ({summary['runs_requested']}) != {expected_runs}",
        )
        require(
            summary["runs_completed"] == expected_runs,
            f"{name}: runs_completed ({summary['runs_completed']}) != {expected_runs}",
        )
        boots = summary.get("boots")
        if not isinstance(boots, list):
            raise AssertionError(
                f"{name}: expected {expected_runs} boot entries, got {boots!r}"
            )
        require(
            len(boots) == expected_runs,
            f"{name}: expected {expected_runs} boot entries, got {boots!r}",
        )
        total_boot_cycles = 0
        total_uart_bytes = 0
        for run_index, boot in enumerate(boots, start=1):
            require(
                isinstance(boot, dict), f"{name}: boot {run_index} is not an object"
            )
            require(
                type(boot.get("run")) is int and boot["run"] == run_index,
                f"{name}: unexpected boot run index {boot.get('run')!r}",
            )
            require(
                boot.get("passed") is True,
                f"{name}: boot {run_index} did not pass ({boot!r})",
            )
            for key in ("cycles", "marker_cycle", "verdict_check_cycles", "uart_bytes"):
                require(
                    type(boot.get(key)) is int,
                    f"{name}: boot {run_index} invalid {key}={boot.get(key)!r}",
                )
            require(
                boot["marker_cycle"] > RESET_CYCLES
                and boot["cycles"] == boot["marker_cycle"] + drain,
                f"{name}: boot {run_index} cycles must equal marker_cycle + drain",
            )
            require(
                boot["verdict_check_cycles"] == check,
                f"{name}: boot {run_index} incomplete verdict check",
            )
            require(
                boot["uart_bytes"] > 0,
                f"{name}: boot {run_index} produced empty UART capture",
            )
            total_boot_cycles += boot["cycles"]
            total_uart_bytes += boot["uart_bytes"]
        require(
            total_uart_bytes == len(uart),
            f"{name}: UART capture does not match sum of boot lengths",
        )
        require(
            summary["total_cycles"] == total_boot_cycles,
            f"{name}: total_cycles ({summary['total_cycles']}) != sum(boots) ({total_boot_cycles})",
        )
        last_boot = boots[-1]
        for key in ("cycles", "marker_cycle", "verdict_check_cycles"):
            require(
                last_boot[key] == summary[key],
                f"{name}: final boot {key} ({last_boot[key]}) != top-level ({summary[key]})",
            )
