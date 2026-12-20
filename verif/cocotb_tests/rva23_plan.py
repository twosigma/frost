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

"""Static route, stimulus and budget contracts for labeled userspace trials."""

from typing import Any

IRQ = (1 << 63) + 5
PLANS = {
    "rva23_u_state": (
        1,
        "23689",
        "RV64I F D Zicsr V Supm",
        19,
        24632,
        8,
        16128,
        600000,
    ),
}


def inputs(number: int) -> list[list[Any]]:
    """Specify operands, raw causes, privileged captures and recovery independently."""
    rows: list[list[Any]] = []

    def add(
        group: int,
        p: int,
        op: str,
        operand: int,
        causes: list[int],
        recovery: str = "terminal",
        assists: int = 0,
        size: int = 432,
    ) -> None:
        rows.append(
            [
                group,
                p,
                op,
                operand,
                causes + [9],
                causes[assists:] + [9],
                size,
                recovery,
            ]
        )

    if number == 1:
        for p in range(3):
            add(
                100,
                p,
                "rotate",
                p,
                [IRQ if p else 8] * 3 + [8],
                "same PC" if p else "+4",
                size=6832,
            )
        for p, op in enumerate(
            "vsetivli vlenb vle32 vadd vfadd fadd fadd vfadd".split()
        ):
            add(
                101,
                p,
                op,
                0x40000080,
                [8, 8] if p == 7 else [8] if p in (3, 6) else [2],
                "+4" if p == 7 else "terminal",
                size=272,
            )
        for p, tag in enumerate(
            (
                0,
                1 << 63,
                1 << 63,
                IRQ - 5 + (1 << 50),
                IRQ - 5 + (1 << 50),
                1 << 47,
                1 << 63,
                1 << 63,
            )
        ):
            add(
                102,
                p,
                "S LD" if p == 7 else "U LD",
                tag + (0x40000040 if p < 6 else 0x4000A040),
                [8 if p in (0, 2, 4) else 13],
                size=240,
            )
    return rows


def selection(key: str) -> dict[str, Any]:
    """Return a fresh closed selection for comparison with the public inventory."""
    number, _, _, count, size, spike, htif, limit = PLANS[key]
    return dict(
        suite=number,
        slice=0,
        records=count,
        bytes=size,
        backing_bytes=67108864,
        vlen=256,
        elen=64,
        watchdog=limit,
        spike_rows=spike,
        htif_bytes=htif,
        columns=[
            "id",
            "phase",
            "operation",
            "operand",
            "raw",
            "architectural",
            "length",
            "recovery",
        ],
        ordered_inputs=inputs(number),
    )
