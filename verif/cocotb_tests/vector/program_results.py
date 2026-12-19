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


"""UART contracts for the vector stream benchmark and the quick string shards."""

from collections.abc import Iterator
import re

from vector_string_shards import STRING_SHARDS, StringShard


def check_stream(output: str, width: int) -> None:
    """Require the configured width and one complete positive time per kernel and size."""
    lines = output.splitlines()
    headers = [line for line in lines if line.startswith("vec_stream_bench VLEN")]
    if headers != [f"vec_stream_bench VLEN={width}"]:
        raise ValueError(f"expected one VLEN={width} header, got {headers}")
    expected = {
        f"memcpy_{kernel}_{n}": (n // 16, "16B")
        for kernel in ("scalar", "m1_rvv", "m1x2_rvv", "m4_rvv", "m8_rvv")
        for n in (256, 4096)
    }
    expected.update(
        {
            f"add_i32_{kernel}_{n}": (n, "elem")
            for kernel in ("scalar", "rvv")
            for n in (64, 1024)
        }
    )
    for line in lines:
        if not line.startswith("BENCH"):
            continue
        row = re.fullmatch(r"BENCH (\w+): ([1-9][0-9]*) cyc \((.+)\)", line)
        if row is None or row[1] not in expected:
            raise ValueError(f"invalid or duplicate stream result {line!r}")
        units, unit = expected.pop(row[1])
        tenths = (10 * int(row[2]) + units // 2) // units
        if row[3] != f"{tenths // 10}.{tenths % 10} cyc/{unit}":
            raise ValueError(f"wrong rate or unit in {line!r}")
    if expected:
        raise ValueError(f"missing stream results {sorted(expected)}")


_SECTIONS = (
    "",
    "memcpy",
    "aligned_copy",
    "memmove",
    "memset",
    "memcmp",
    "strings",
    "page_end",
    "prefix",
    "page_cross",
    "dispatch",
)
_MASK = (1 << 64) - 1


def _cases(part: StringShard) -> Iterator[tuple[int, int, int]]:
    """Enumerate (length, variant, checks) from the registered quick grid."""
    section = part.section
    for n in range(part.first, part.last + 1):
        if section in (1, 4, 6, 7):
            if n % 7 or n > (200 if section == 7 else 300):
                continue
            variants, checks = {1: (4, 4), 4: (7, 2), 6: (3, 6 if n else 5), 7: (1, 4)}[
                section
            ]
            for variant in range(variants):
                yield n, variant, checks
        elif section == 2:
            if n in (0, 8, 16, 24, 64, 72, 128, 136, 256, 264, 512, 520, 1024):
                yield n, 0, 4
        elif section == 3:
            if n <= 20 or n in range(27, 196, 7) or n in (63, 64, 65):
                for displacement in range(21):
                    yield n, displacement, 1
        elif section == 5:
            if n < 80 or n in range(80, 301, 11):
                yield n, 0, 1 + len(range(0, n, 1 if n < 40 else 17))
        elif section == 8 and n <= 80:
            if n == 0 and part.sources & 1 and part.align_first == 0:
                if part.prefix_ops & 2:
                    yield n, 56, 4
                if part.prefix_ops & 4 and part.direction & 1:
                    yield n, 88, 1
            for offset in range(part.align_first, part.align_last + 1):
                for source in range(3):
                    if not part.sources & (1 << source):
                        continue
                    index = offset * 3 + source
                    if part.prefix_ops & 1:
                        yield n, index, n + 8
                    if part.prefix_ops & 2:
                        yield n, index + 32, n + 7
                    if part.prefix_ops & 4 and part.direction & 1:
                        yield n, index + 64, n + 2
                    if part.prefix_ops & 4 and part.direction & 2:
                        yield n, index + 96, n + 1
        elif section == 9 and n <= 80:
            for offset in range(8):
                yield n, offset, 16
        elif section == 10:
            if (
                n <= 9
                or n in (16, 17)
                or 255 <= n <= 265
                or any(
                    abs(n - edge) <= 1 for edge in (32, 64, 72, 80, 120, 128, 384, 512)
                )
            ):
                for offset in range(8):
                    yield n, offset, 12
                yield n, 8, n + 1
            if n == 0:
                yield n, 9, 5
            if n in range(0, 201, 7):
                yield n, 10, 4
            if n in (0, 1, 7, 8, 9, 127, 128, 129, 255, 256, 257, 264, 384, 512, 513):
                yield n, 11, 1


def string_totals(part: StringShard) -> tuple[int, int, int]:
    """Compute checks, cases and the additive 64-bit signature before reading UART."""
    checks = int(part.section in (7, 8, 9, 10))  # section-local trap assertion
    cases = signature = 0
    for length, variant, count in _cases(part):
        key = (part.section << 48) | (length << 16) | variant
        key = ((key ^ (key >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
        key = ((key ^ (key >> 27)) * 0x94D049BB133111EB) & _MASK
        signature = (signature + (key ^ (key >> 31))) & _MASK
        checks += count
        cases += 1
    if not cases:
        raise ValueError(f"empty string shard {part.name}")
    return checks, cases, signature


def check_string_shard(output: str, name: str) -> None:
    """Require exactly the selected section and all its case and check evidence."""
    part = next((p for p in STRING_SHARDS if p.name == name), None)
    if part is None:
        raise ValueError(f"unknown string shard {name}")
    section = _SECTIONS[part.section]
    checks, cases, signature = string_totals(part)
    records = [
        line for line in output.splitlines() if line.startswith(("BEGIN", "SECTION"))
    ]
    header = f"BEGIN {section} first={part.first} last={part.last}"
    result = (
        rf"SECTION {section} cycles=[0-9]+ checks={checks} cases={cases} "
        rf"signature=0x{signature:016x}"
    )
    if (
        len(records) != 2
        or records[0] != header
        or not re.fullmatch(result, records[1])
    ):
        raise ValueError(f"{name} expected {header!r} and {result!r}, got {records}")
