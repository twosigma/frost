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

"""Source-width rules for masks, vector operands and widening accumulators."""

import os
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def operand_widths(dut: Any) -> None:
    """Check legal mask aliases and reject sources read at different EEWs."""
    dut.i_vl.value = 0
    dut.i_vstart.value = 0
    cases = []
    for subop, name in ((1, "vmsbf"), (2, "vmsof"), (3, "vmsif"), (16, "viota")):
        for vt in (0, 8, 16, 24):
            cases.append((name + " mask source v0", vt, 0x14, 0, 0, subop, 2, 8, False))
    cases.extend(
        (
            ("OPIVV vs1 mask alias", 16, 0, 0, 8, 0, 0, 16, True),
            ("OPMVV vs1 mask alias", 16, 0x25, 0, 8, 0, 2, 16, True),
            ("OPMVV reduction seed alias", 16, 0, 0, 8, 0, 2, 16, True),
            ("scalar x0 is not v0", 16, 0, 0, 8, 0, 4, 16, False),
            ("unmasked OPMVV v0", 16, 0x25, 1, 8, 0, 2, 16, False),
            ("single-width accumulator alias", 16, 0x2D, 1, 16, 8, 2, 16, False),
            ("widening add upper overlap", 16, 0x30, 1, 17, 8, 2, 16, False),
        )
    )
    # All vtype bits, including fractional/reserved LMULs, vill and policies.
    for f3 in (2, 6):
        for f6 in range(0x28, 0x30 if f3 == 6 else 0x2E, 2):
            for vt in range(512):
                ok = vt < 256 and (vt >> 3) & 7 == 2 and vt & 7 in (0, 1, 2, 3, 7)
                cases.append(("packed dot", vt, f6, 1, 8, 16, f3, 24, not ok))
            for vd, a, b in (
                (9, 16, 24),
                (8, 17, 24),
                (8, 16, 25),
                (0, 16, 24),
                (8, 0, 24),
                (8, 16, 0),
            ):
                bad = vd != 8 or a != 16 or f3 == 2
                cases.append(("masked dot m8", 19, f6, 0, a, b, f3, vd, bad))
    for funct6 in (0x3C, 0x3D, 0x3F):
        cases.append(
            ("wide integer accumulator vs2", 16, funct6, 1, 17, 8, 2, 16, True)
        )
        cases.append(
            ("wide integer accumulator vs1", 16, funct6, 1, 8, 17, 2, 16, True)
        )
        cases.append(("wide integer disjoint", 16, funct6, 1, 8, 24, 2, 16, False))
    for funct6 in (0x3C, 0x3D, 0x3E, 0x3F):
        cases.append(
            ("wide integer scalar accumulator", 16, funct6, 1, 17, 8, 6, 16, True)
        )
    if os.getenv("FROST_VECTOR_TEST_FP"):
        cases.extend(
            (
                ("OPFVV vs1 mask alias", 16, 0, 0, 8, 0, 1, 16, True),
                ("FP reduction seed alias", 16, 3, 0, 8, 0, 1, 16, True),
                ("scalar f0 is not v0", 16, 0, 0, 8, 0, 5, 16, False),
                ("FP widening add upper overlap", 16, 0x30, 1, 17, 8, 1, 16, False),
            )
        )
        for funct6 in (0x3C, 0x3D, 0x3E, 0x3F):
            cases.append(("wide FP accumulator vs2", 16, funct6, 1, 17, 8, 1, 16, True))
            cases.append(("wide FP accumulator vs1", 16, funct6, 1, 8, 17, 1, 16, True))
            cases.append(
                ("wide FP scalar accumulator", 16, funct6, 1, 17, 8, 5, 16, True)
            )
            cases.append(("wide FP disjoint", 16, funct6, 1, 8, 24, 1, 16, False))
    # Each result row holds VLEN / 32 words. The square accumulator
    # therefore spans that many registers, even with LMUL 2 sources.
    rows = int(dut.VLEN.value) // 32
    dst = rows
    left, right = dst - 2, (dst + rows) % 32
    for f6, f3 in ((0x39, 0), (0x3A, 0), (0x3B, 0), (0x15, 1)):
        cases.extend(
            (
                ("matrix disjoint", 17, f6, 1, left, right, f3, dst, False),
                ("matrix alias vs2", 17, f6, 1, dst, right, f3, dst, True),
                ("matrix alias vs1", 17, f6, 1, left, dst + rows - 2, f3, dst, True),
                ("matrix misaligned C", 17, f6, 1, 0, right, f3, dst // 2, True),
                ("matrix misaligned A", 17, f6, 1, left - 1, right, f3, dst, True),
                ("matrix misaligned B", 17, f6, 1, left, right + 1, f3, dst, True),
                ("matrix fractional", 23, f6, 1, left, right, f3, dst, True),
                ("matrix wrong SEW", 9, f6, 1, left, right, f3, dst, True),
            )
        )
    for name, vt, f6, vm, vs2, vs1, f3, vd, illegal in cases:
        dut.i_insn.value = (
            (f6 << 26)
            | (vm << 25)
            | (vs2 << 20)
            | (vs1 << 15)
            | (f3 << 12)
            | (vd << 7)
            | 0x57
        )
        dut.i_vtype.value = vt
        await Timer(1, unit="ns")
        got = int(dut.o_illegal.value)
        assert got == illegal, (name, vt, hex(int(dut.i_insn.value)), got, illegal)
    dut._log.info("Checked %d operand-width cases", len(cases))


@cocotb.test()
async def dot_bounds(dut: Any) -> None:
    """Check lengths including values outside the architectural CSR range."""
    for f3 in (2, 6):
        for f6 in range(0x28, 0x30 if f3 == 6 else 0x2E, 2):
            dut.i_insn.value = (
                (f6 << 26)
                | (1 << 25)
                | (8 << 20)
                | (16 << 15)
                | (f3 << 12)
                | (24 << 7)
                | 0x57
            )
            for m in (7, 0, 1, 2, 3):
                limit = (int(dut.VLEN.value) // 64) << ((m + 1) % 8)
                dut.i_vtype.value = 16 | m
                for vl in (0, 1, limit - 1, limit, limit + 1, 65535):
                    for start in (0, 1, limit - 1, limit, limit + 1, 65535):
                        dut.i_vl.value = vl
                        dut.i_vstart.value = start
                        await Timer(1, unit="ns")
                        assert int(dut.o_illegal.value) == (
                            vl > limit or start >= limit
                        ), (f3, f6, m, vl, start)


if os.getenv("FROST_TEST_BF16"):

    @cocotb.test()
    async def bf16_geometry(dut: Any) -> None:
        """Factor all register triples, vtype bytes and 16-bit boundary values."""
        from itertools import product
        from models.bf16_ref import GROUPS, geometry

        async def check(word: int, vt: int, vl: int = 1, start: int = 0) -> None:
            dut.i_insn.value = word
            dut.i_vtype.value = vt
            dut.i_vl.value = vl
            dut.i_vstart.value = start
            await Timer(1, unit="ns")
            expected = geometry(word, vt, vl, start, int(dut.VLEN.value)) is None
            assert int(dut.o_illegal.value) == expected, (hex(word), vt, vl, start)

        for raw in (0x48069057, 0x480E9057, 0xEC001057, 0xEC005057):
            bits = raw | 8 << 20 | 16 << 7 | (4 << 15 if raw >> 31 else 0)
            for vt in range(512):
                await check(bits, vt)
            for lm, (_, _, scale) in GROUPS.items():
                n = scale * (int(dut.VLEN.value) // 64)
                for vl, start in product(
                    (*range(n + 2), 65535), (*range(n + 1), 255, 65535)
                ):
                    await check(bits, 8 | lm, vl, start)
                for d, a, b, vm in product(
                    range(32), range(32), range(32 if raw >> 31 else 1), range(2)
                ):
                    await check(raw | vm << 25 | a << 20 | b << 15 | d << 7, 8 | lm)
