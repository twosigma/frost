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
    "rva23_u_mem": (
        2,
        "3456",
        "RV64I A F V Ziccif Zicclsm Ziccrse Ziccamoa Za64rs Zic64b Zicbom Zicbop Zicboz Zawrs",
        52,
        22504,
        28,
        5984,
        800000,
    ),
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
    if number == 2:
        base = 0x40000080
        addresses = (
            base + 1,
            base + 29,
            base + 61,
            0x40000FFD,
            base + 1,
            base + 29,
            base + 29,
            0x40006001,
            0x40006001,
            0x40000FFD,
        )
        for p, op in enumerate(
            "LHU/SH LW/SW LD/SD LD/SD FLW/FSW VLE32 VSE32 LD SD SD".split()
        ):
            path = (
                [4, 6, 8] if p < 5 else {7: [4, 4], 8: [6, 6], 9: [6, 15]}.get(p, [8])
            )
            add(
                200,
                p,
                op,
                addresses[p],
                path,
                "assisted successors" if p < 5 else "terminal",
                len(path) - 1,
            )
        for p in range(18):
            add(
                201,
                p,
                "AMO"
                + "SWAP ADD XOR AND OR MIN MAX MINU MAXU".split()[p // 2]
                + "."
                + "WD"[p % 2],
                0x7FFFFFFF,
                [8],
            )
        for p, op in enumerate(
            "LR/SC.W LR/SC.D SC.D-twice LR.D SC.D AMOADD.D WRS.NTO alias".split()
        ):
            add(202, p, op, base + int(3 <= p <= 5), [{3: 4, 4: 6, 5: 6}.get(p, 8)])
        for p, op in enumerate(
            "ZERO ZERO ZERO ZERO CLEAN FLUSH INVAL INVAL ZERO FLUSH INVAL PREFETCH".split()
        ):
            add(
                203,
                p,
                op,
                base + ((0, 31, 32, 63)[p] if p < 4 else 0),
                [2 if 8 <= p <= 10 else 8],
            )
        for p, op in enumerate(("release/acquire", "COPY", "FILL", "publish twice")):
            add(
                204,
                p,
                op,
                (base, 0x81120000, 0x81121000, 0x40002000)[p],
                [8],
                "M readback and ACK" if p == 1 else "terminal",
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
