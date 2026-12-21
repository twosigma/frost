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
IRQ_SEI = (1 << 63) + 9
IRQ_LCOFI = (1 << 63) + 13
LCOFI = (1 << 63) + 13
PLANS = {
    "rva23_dma_progress": (
        5,
        "1468",
        "Sstc A Ziccamoa Ziccrse Zihpm",
        8,
        5544,
        0,
        0,
        250000,
    ),
    "operand_retirement": (
        7,
        ("6", "8", "10"),
        "Sscounterenw Sscofpmf Zkt Zvkt Zicsr Zicntr Zihpm",
        26,
        22568,
        0,
        0,
        500000,
    ),
    "parcel_publish_16_32": (
        4,
        "14567",
        "Zifencei Svpbmt Ziccif Zic64b Zicbom Zicboz Zicbop",
        34,
        20168,
        0,
        0,
        650000,
    ),
    "walk_epoch_cross": (
        6,
        "4679",
        "Ss1p13 Svbare Sv39 Svade Ssccptr Sstvecd Sstvala Svinval Svnapot Ssnpm Ssu64xl "
        "C Zicsr V Supm",
        15,
        5280,
        0,
        0,
        450000,
    ),
    "rva23_u_edge": (
        3,
        "123678",
        "RV64I C F Zicsr V Zcmop",
        31,
        13432,
        9,
        704,
        1000000,
    ),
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
    if number == 3:
        for p, op in enumerate(
            "ECALL C.EBREAK illegal reserved sstatus LD SD M-illegal split S-EBREAK".split()
        ):
            cause = (8, 3, 2, 2, 2, 13, 15, 2, 12, 3)[p]
            operand = (
                0,
                0x9002,
                0,
                4,
                0x100022F3,
                0x4000A040,
                0x40001000,
                0,
                0x40004FFE,
                0x100073,
            )[p]
            add(
                300,
                p,
                op,
                operand,
                [cause, 8] if p in (1, 2, 3, 4, 7, 8) else [cause],
                (
                    "+2"
                    if p in (1, 2, 3, 7)
                    else "+4"
                    if p == 4
                    else "repair RX"
                    if p == 8
                    else "terminal"
                ),
            )
        for p in range(4):
            add(
                301,
                p,
                "VSE32" if p == 1 else "VLE32",
                0x40006000 if p == 3 else 0x40000080,
                [8],
            )
        for p, op in enumerate("VLE32 VSE32 masked FOF FOF VLSE32".split()):
            add(
                302,
                p,
                op,
                0x40000000 if p == 5 else 0x40001000 if p == 4 else 0x40000FF4,
                [[13, 8], [15, 8], [8], [8], [13], [IRQ, 8]][p],
                "1..16 IRQs, partial retry"
                if p == 5
                else "same PC"
                if p < 2
                else "terminal",
            )
        for p, word in enumerate(
            (
                0x6081,
                0x285,
                0x20D053,
                0x20E053,
                0x20F053,
                0x20F053,
                0x20F053,
                0x20F053,
                0x110,
                0x10,
                0x2320157,
            )
        ):
            add(
                303,
                p,
                (
                    "C.MOP.1 C.ADDI rm5 rm6 frm5 frm6 frm7 frm0 vill e32 vstart1".split()[
                        p
                    ]
                ),
                word,
                [8 if p in (0, 1, 7, 9) else 2],
            )
    if number == 6:
        # Slice 0, the bounded default. Operands are the stimulus, written without reference to the
        # program: root changes, the satp attempt, the sixteen-entry group or its scope, the PTE
        # flags that stay unrepaired, the preset enables, the pointer-masking field.
        add(600, 0, "root change", 4, [3], size=336)
        for p in range(2):
            add(600, 1 + p, "satp mode 9 and 10", p, [3], size=256)
        add(601, 0, "napot read", 16, [3], size=400)
        for p in range(2):
            add(601, 1 + p, "napot change", p, [3], size=624)
        for p, access in enumerate((13, 15)):
            add(602, p, "svade", (0x8F, 0x4F)[p], [access, 3], "same PC", size=496)
        for p in range(2):
            add(603, p, "nested fault", p, [13, 9, 2], "same PC", size=336)
        add(603, 2, "split fetch", 0, [12], size=248)
        add(604, 0, "mret to M", 0, [8], size=208)
        add(604, 1, "user load of supervisor page", 0, [13], size=208)
        for p, cause in enumerate((8, 13)):
            add(605, p, "tagged load", (2, 0)[p], [cause], size=208)
    if number == 4:
        # Slice 0, the bounded default. Operands are the physical site address, the grant, the block
        # offset, the page attribute or the fence selection, written without reference to the program.
        for p, (page, off) in enumerate(
            (page, off)
            for page in (0x81100000, 0x83FFF000)
            for off in (30, 4094, 32, 4092)
        ):
            add(
                400,
                p,
                "pubh" if off in (30, 4094) else "pubw",
                page + off,
                [8],
                size=592,
            )
        for p in range(2):
            add(401, p, "split", p, [12] if p == 0 else [8], size=592)
        for p in range(8):
            add(
                402,
                p,
                "cbo." + ("clean", "flush", "inval", "zero")[p & 3],
                (0x400, 0xFC0)[p >> 2],
                [8],
                size=592,
            )
        for p, attribute in enumerate((0, 1, 2, 0, 0, 2, 1, 0)):
            add(403, p, "attr", attribute, [8], size=592)
        for p, (attribute, cause) in enumerate(((1, 13), (3, 13), (1, 7), (2, 5))):
            add(404, p, "attr fault", attribute, [cause], size=592)
        for p, fence in enumerate((2, 0, 1)):
            add(405, p, "doorbell", fence, [8], size=592)
        add(406, 0, "prefetch", 0, [8], size=592)
    if number == 5:
        for p in range(2):
            add(500, p, "handoff", 4 * p, [3], size=688)
        # Dotted mnemonics are joined from parts so the DUT-path scan in
        # tests/test_frost_signal_visibility.py does not read them as signals.
        for p, suffix in enumerate(("w", "d")):
            add(501, p, "lr." + suffix, p, [13, 3], "same PC", size=688)
        for group, user in ((502, 0), (503, 1)):
            for p in range(2):
                add(
                    group,
                    p,
                    "rendezvous",
                    user,
                    [IRQ_SEI, IRQ, IRQ_LCOFI, 8 if user else 3],
                    "same PC",
                    size=688,
                )
    if number == 7:
        # Slice 0, the bounded default. Operands are the overflow mask, the seed distance or the
        # counter CSR read, written without reference to the program. The launcher records end in
        # their own environment calls, so no supervisor return follows them.
        def launched(
            group: int,
            p: int,
            op: str,
            operand: int,
            causes: list[int],
            size: int,
            recovery: str = "terminal",
        ) -> None:
            rows.append([group, p, op, operand, causes, list(causes), size, recovery])

        launched(720, 0, "enable writes", 0x7FF, [9, 2], 448)
        launched(700, 0, "wrap in S", 0x408, [9] * 12, 1680)
        launched(700, 1, "wrap in U", 0x408, [8, 2, 2, 2, 2] + [8] * 7, 1680)
        launched(
            701, 0, "overflow interrupt", 5, [LCOFI, 9, 9, LCOFI, 9], 400, "same PC"
        )
        for p, (op, operand, cause) in enumerate(
            (
                ("U read", 0xC03, 8),
                ("U read", 0xC0A, 2),
                ("U read", 0xC0A, 2),
                ("U read", 0xC0A, 8),
                ("U read", 0xC03, 2),
                ("U read", 0xC0B, 2),
                ("U read", 0xDA0, 2),
                ("S read", 0xC03, 3),
                ("S read", 0xC0A, 2),
                ("S read", 0xC0A, 3),
                ("S read", 0xC0B, 2),
                ("S read", 0xDA0, 3),
                ("S read", 0xDA0, 3),
                ("S read", 0xDA0, 3),
                ("S read", 0xDA0, 3),
            )
        ):
            add(710, p, op, operand, [cause], size=240)
        # Matched-timing windows: twelve launches per chain, each ending in an environment call, and
        # the revoke case: the overflow wrap, the denied claim (illegal instruction), the retry.
        for c, op in enumerate(
            (
                "xor then add",
                "multiply then xor",
                "vector add then vector xor",
                "mask xor then mask or",
                "element move then add",
            )
        ):
            launched(730, c, op, 12, [9] * 12, 16 + 8 * 28 * 12)
        for p, op in enumerate(
            ("revoke, message-raised identity", "revoke, APLIC-raised identity")
        ):
            launched(740, p, op, 24, [9, 2, 9], 16 + 8 * 73)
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


def grants() -> tuple[int, int]:
    """Predict the companion's ordered rd checksum independently of its C decoder."""
    # Columns use raw LMUL encodings m1..m8, reserved, mf8, mf4 and mf2.
    capacity = (
        (32, 64, 128, 256, 0, 4, 8, 16),
        (16, 32, 64, 128, 0, 0, 4, 8),
        (8, 16, 32, 64, 0, 0, 0, 4),
        (4, 8, 16, 32, 0, 0, 0, 0),
    )
    count, checksum = 0, 0
    for policy in range(4):
        for sew in range(8):
            for mul in range(8):
                vt = (policy << 6) | (sew << 3) | mul
                top = capacity[sew][mul] if sew < 4 else 0
                avls = [
                    0,
                    1,
                    3,
                    top - 1 if top else 2,
                    top,
                    top + 1,
                    2 * top + 5,
                    (1 << 64) - 1,
                ]
                if top:
                    avls.extend((2 * top - 1, 2 * top))
                for avl in avls:
                    checksum = ((checksum * 257 + vt) * 257 + min(avl, top)) % (1 << 64)
                    count += 1
    return count + 6, checksum


def check_grants(output: str) -> None:
    """Check only the 256-bit companion and preserve the alternate widths."""
    import re

    widths = re.findall(r"^VLEN (\d+)\s*$", output, re.M)
    assert widths in (["128"], ["256"], ["512"]), (
        "missing or duplicate vector configuration"
    )
    if widths == ["256"]:
        count, checksum = grants()
        assert re.findall(r"^vsetvl cases (\d+)\s*$", output, re.M) == [str(count)]
        assert [
            int(x, 16)
            for x in re.findall(r"^vsetvl grants ([\da-fA-F]+)\s*$", output, re.M)
        ] == [checksum]
