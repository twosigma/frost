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

"""Validate the UART report from FROST's single-context 2K CoreMark port."""

import re
from dataclasses import dataclass

# Seed CRC followed by the three reference algorithm CRCs from core_main.c.
CRCS = {
    "performance": ("e9f5", "e714", "1fd7", "8e3a"),
    "validation": ("18f2", "e3c1", "0747", "8d84"),
}
VALIDATION_LINE = (
    "Correct operation validated. See README.md for run and reporting rules."
)
START = re.compile(r"^Baremetal Coremark\b", re.M)
_CLOCK_BANNER = re.compile(
    r"^Baremetal Coremark ([0-9]+) iterations, assuming ([0-9]+) Hz FPGA clock\.\r?$",
    re.M,
)
_FAILURE = re.compile(
    r"<<FAIL>>|<<TRAP>>|\bERROR\b|^Errors detected\b|^Cannot validate operation\b",
    re.M,
)
_CRC_FIELDS = ("seedcrc", "[0]crclist", "[0]crcmatrix", "[0]crcstate")


@dataclass(frozen=True)
class CoreMarkReport:
    """Timing and identity from one validated report."""

    seed_set: str
    ticks: int
    clock_hz: int
    iterations: int
    crcs: tuple[str, ...]
    compiler: str
    flags: str
    memory_location: str


def _field(chunk: str, name: str) -> str:
    values = re.findall(rf"^{re.escape(name)}[ \t]*:([^\r\n]*)\r?$", chunk, re.M)
    if len(values) != 1 or not values[0].strip():
        raise ValueError(f"expected one complete CoreMark {name!r} field")
    return values[0].strip()


def _count(chunk: str, name: str) -> int:
    value = _field(chunk, name)
    if not re.fullmatch(r"[0-9]{1,20}", value) or not 0 < int(value) < 2**64:
        raise ValueError(f"invalid CoreMark {name!r} count: {value!r}")
    return int(value)


def _parse_report(chunk: str, expected_seed_set: str | None) -> CoreMarkReport:
    lines = chunk.splitlines()
    if lines.count("<<PASS>>") != 1 or _FAILURE.search(chunk):
        raise ValueError("CoreMark did not finish successfully")
    if lines.count(VALIDATION_LINE) != 1:
        raise ValueError("CoreMark validation success line missing or corrupt")
    if lines.index(VALIDATION_LINE) > lines.index("<<PASS>>"):
        raise ValueError("CoreMark validation success printed after the pass marker")

    banner = _CLOCK_BANNER.match(chunk)
    if banner is None or int(banner[2]) <= 0:
        raise ValueError("invalid CoreMark clock banner")
    if _count(chunk, "CoreMark Size") != 666:
        raise ValueError("expected the standard 2K CoreMark data set")
    crcs = tuple(_field(chunk, name).lower() for name in _CRC_FIELDS)
    seed_set = next(
        (
            name
            for name, expected in CRCS.items()
            if crcs == tuple("0x" + crc for crc in expected)
        ),
        None,
    )
    if seed_set is None or expected_seed_set not in (None, seed_set):
        raise ValueError(
            f"unexpected CoreMark CRCs for {expected_seed_set or '2K'}: {crcs}"
        )
    if f"2K {seed_set} run parameters for coremark." not in lines:
        raise ValueError(f"missing CoreMark 2K {seed_set} banner")

    ticks = _count(chunk, "Total 64-bit ticks")
    if ticks != _count(chunk, "Total ticks"):
        raise ValueError("CoreMark tick counts disagree")
    iterations = _count(chunk, "Iterations")
    # A zero in the startup banner selects upstream's iteration calibration.
    if int(banner[1]) not in (0, iterations):
        raise ValueError("CoreMark iteration count disagrees with its startup banner")
    final_crc = _field(chunk, "[0]crcfinal").lower()
    if not re.fullmatch(r"0x[0-9a-f]{4}", final_crc) or (
        iterations == 1 and final_crc != crcs[1]
    ):
        raise ValueError(f"invalid CoreMark final CRC: {final_crc!r}")

    return CoreMarkReport(
        seed_set=seed_set,
        ticks=ticks,
        clock_hz=int(banner[2]),
        iterations=iterations,
        crcs=tuple(crc[2:] for crc in crcs),
        compiler=_field(chunk, "Compiler version"),
        flags=_field(chunk, "Compiler flags"),
        memory_location=_field(chunk, "Memory location"),
    )


def parse_coremark_reports(
    log: str, *, seed_set: str | None = None, runs: int = 1
) -> list[CoreMarkReport]:
    """Require complete, independently validated reports for all expected runs."""
    starts = [match.start() for match in START.finditer(log)]
    if len(starts) != runs:
        raise ValueError(f"expected {runs} CoreMark report(s), found {len(starts)}")
    return [
        _parse_report(log[start:end], seed_set)
        for start, end in zip(starts, [*starts[1:], len(log)])
    ]


def parse_coremark_simulation_reports(
    log: str, *, seed_set: str, runs: int = 1
) -> list[CoreMarkReport]:
    """Check the report from each single-iteration simulation."""
    reports = parse_coremark_reports(log, seed_set=seed_set, runs=runs)
    if any(report.iterations != 1 for report in reports):
        raise ValueError("expected one simulated iteration")
    return reports
