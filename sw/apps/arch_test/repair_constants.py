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

"""Prepare local copies of pinned riscv-arch-test sources for both builds.

Malformed `NAN_BOXED(value,width,FLEN)` entries append decimal digits to
the intended hex value, omitting the first decimal digit: 0x7f7fffff
(2139095039) appears as 0x7f7fffff139095039. The assembler truncates the value
to the field width with a warning, so the test loads different operands and
some special cases never run.

A value wider than its field is split into the hex prefix that fits the field
and a suffix that must be a leading part of the prefix's decimal digits, less
the first (one entry carries only the first suffix digit). Require exactly
one split; stop with an error if none or several match. Values that fit are
left alone.

For 16-bit inputs the pinned NAN_BOXED macro emits both a halfword and
a doubleword before padding. Use its 32-bit path with the inner 16-bit
box already in place. Each operand then occupies one FLEN slot.

The arch_test Makefile for FROST and generate_references.py for Spike also
request register fixes for the counted Zvk shards. Leave the upstream files
and the standalone VLEN 128 reference inputs intact.

    ./repair_constants.py <test.S> <repaired.S> [--zvk]
"""

import re
import sys
from pathlib import Path

_NAN_BOXED = re.compile(r"NAN_BOXED\(0x([0-9a-fA-F]+),(\d+),FLEN\)")
_HALF = re.compile(r"NAN_BOXED\((0x[0-9a-fA-F]+|[0-9]+),16,FLEN\)")


def _repair_value(digits: str, width: int) -> str:
    """Return the intended hex digits of one oversized NAN_BOXED value."""
    splits = []
    for cut in range(1, len(digits)):
        head, tail = digits[:cut], digits[cut:]
        value = int(head, 16)
        if value < (1 << width) and str(value)[1:].startswith(tail):
            splits.append(head)
    if len(splits) != 1:
        raise ValueError(
            f"0x{digits} ({width}-bit field): {len(splits)} candidate values"
        )
    return splits[0]


def repair(text: str) -> tuple[str, int]:
    """Repair every oversized NAN_BOXED value in `text`; return it and the count."""
    count = 0

    def fix(match: re.Match[str]) -> str:
        nonlocal count
        digits, width = match.group(1), int(match.group(2))
        if int(digits, 16) < (1 << width):
            return match.group(0)
        count += 1
        return f"NAN_BOXED(0x{_repair_value(digits, width)},{width},FLEN)"

    return _NAN_BOXED.sub(fix, text), count


def _box_half(match: re.Match[str]) -> str:
    """Set the inner box bits and let NAN_BOXED supply the rest up to FLEN."""
    value = int(match[1], 0)
    if value >= 1 << 16:
        raise ValueError(f"{match[1]} exceeds the 16-bit field")
    return f"NAN_BOXED(0xffff{value:04x},32,FLEN)"


def source_text(source: Path, *, counted_zvk: bool) -> str:
    """Prepare the floating-point inputs or the counted Zvk register assignments."""
    text = source.read_text()
    if not counted_zvk:
        return _HALF.sub(_box_half, repair(text)[0])

    fixes: dict[str, str] = {}
    if source.name in ("vandn.vx-01.S", "vrol.vx-01.S", "vror.vx-01.S"):
        # The 1x64 and 2x64 loads into x3 and x5 would destroy the data
        # pointer and the length used by subsequent skip branches. All RS1
        # operands in these files are odd. Keep them and use two spare GPRs.
        fixes = {
            "#define DATA_BASE x3": "#define DATA_BASE x8",
            "#define VLENB_CACHE x5": "#define VLENB_CACHE x10",
        }
    elif source.name in (
        "vsha2ch-e32.vv-01.S",
        "vsha2cl-e32.vv-01.S",
        "vsha2ch-e64.vv-01.S",
        "vsha2cl-e64.vv-01.S",
        "vsha2ms-e64.vv-01.S",
    ):
        # inst_8 aliases vd and vs1. Follow the legal e32 MS allocation.
        # TEST_CASE_WVV loads vd from the same offset as before.
        sew = 64 if "-e64" in source.name else 32
        size = sew // 8
        case = f"TEST_CASE_WVV(4, {sew}, VINST, v16, 0*{size}, v17, 4*{size}, v16, 0*{size})"
        fixes = {case: case.replace("v16", "v18", 1)}
    for old, new in fixes.items():
        text, count = re.subn(rf"^{re.escape(old)}$", new, text, flags=re.M)
        if count != 1:
            raise ValueError(f"{source.name}: expected exactly one {old}")
    return text


def main() -> int:
    """Write a repaired copy of one test source."""
    if len(sys.argv) < 3 or sys.argv[3:] not in ([], ["--zvk"]):
        print(__doc__, file=sys.stderr)
        return 2
    source, destination = Path(sys.argv[1]), Path(sys.argv[2])
    destination.write_text(source_text(source, counted_zvk=len(sys.argv) == 4))
    return 0


if __name__ == "__main__":
    sys.exit(main())
