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
    name: str, summary: dict[str, Any], uart: bytes, *, drain: int, check: int
) -> None:
    """Verify a completed, checked run measured from cold reset through the drain."""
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
