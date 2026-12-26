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

"""Validate single-context CoreMark measurements from bare metal and Debian."""

from dataclasses import asdict, dataclass
import re

from sw.apps import coremark_report as port


@dataclass(frozen=True)
class CoreMarkReport(port.CoreMarkReport):
    """Keep the iteration-dependent checksum alongside the four reference CRCs."""

    final_crc: str


def parse_linux_coremark_report(chunk: str, seed_set: str) -> CoreMarkReport:
    """Check the POSIX timer, throughput and upstream validation for one run."""
    lines = chunk.splitlines()
    if port._FAILURE.search(chunk) or lines.count(port.VALIDATION_LINE) != 1:
        raise ValueError("CoreMark did not validate")
    ticks = port._count(chunk, "Total ticks")
    iterations = port._count(chunk, "Iterations")
    if ticks < 10000:
        raise ValueError("CoreMark must execute for at least 10 seconds")
    if port._field(chunk, "Total time (secs)") != f"{ticks / 1000:.6f}":
        raise ValueError("CoreMark elapsed time disagrees with POSIX ticks")
    if port._field(chunk, "Iterations/Sec") != f"{iterations / (ticks / 1000):.6f}":
        raise ValueError("CoreMark throughput disagrees with POSIX ticks")
    if port._count(chunk, "CoreMark Size") != 666 or (
        f"2K {seed_set} run parameters for coremark." not in lines
    ):
        raise ValueError(f"expected the standard 2K {seed_set} data set")
    crcs = tuple(port._field(chunk, name).lower() for name in port._CRC_FIELDS)
    if crcs != tuple("0x" + crc for crc in port.CRCS.get(seed_set, ())):
        raise ValueError(f"unexpected CoreMark CRCs for {seed_set}: {crcs}")
    final_crc = port._field(chunk, "[0]crcfinal").lower()
    if not re.fullmatch(r"0x[0-9a-f]{4}", final_crc) or (
        iterations == 1 and final_crc != crcs[1]
    ):
        raise ValueError(f"invalid CoreMark final CRC: {final_crc!r}")
    return CoreMarkReport(
        seed_set=seed_set,
        ticks=ticks,
        clock_hz=1000,
        iterations=iterations,
        crcs=tuple(crc[2:] for crc in crcs),
        final_crc=final_crc[2:],
        compiler=port._field(chunk, "Compiler version"),
        flags=port._field(chunk, "Compiler flags"),
        memory_location=port._field(chunk, "Memory location"),
    )


def parse_bare_coremark_report(log: str, seed_set: str) -> CoreMarkReport:
    """Keep the final CRC that the shared bare-metal parser validates."""
    (report,) = port.parse_coremark_reports(log, seed_set=seed_set)
    final_crc = port._field(log, "[0]crcfinal").lower()
    return CoreMarkReport(**asdict(report), final_crc=final_crc[2:])
