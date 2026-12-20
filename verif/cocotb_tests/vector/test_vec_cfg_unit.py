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

"""Check the combinational vset result before the CSR file applies rd=x0."""

import os
from collections.abc import Iterator
from fractions import Fraction
from typing import Any

import cocotb
from cocotb.triggers import Timer

from ..tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum

# The reserved LMUL code has no capacity. Fractional groups require
# SEW <= LMUL * ELEN regardless of the implementation's VLEN.
LMUL = (1, 2, 4, 8, 0, Fraction(1, 8), Fraction(1, 4), Fraction(1, 2))
TYPE_BITS = {"VSETVLI": 11, "VSETIVLI": 10, "VSETVL": 64}


def capacity(vlen: int, vtype: int) -> int:
    """Compute VLMAX with rational register sizes, or zero for vill."""
    sew = 8 << ((vtype >> 3) & 7)
    group = LMUL[vtype & 7]
    if vtype >= 256 or sew > 64 or sew > 64 * group:
        return 0
    return int((vlen * group) // sew)


def avls(op: str, limit: int) -> Iterator[tuple[int, int]]:
    """Return rs1 field and register data, poisoning unused data."""
    if op == "VSETIVLI":
        for immediate in range(32):
            yield immediate, (1 << 64) - 1
    else:
        yield 0, 0
        for bit in range(5):
            yield 1 << bit, 0
        for avl in (
            0,
            1,
            max(0, limit - 1),
            limit,
            limit + 1,
            1 << 16,
            1 << 63,
            (1 << 64) - 1,
        ):
            yield 31, avl


@cocotb.test()
async def configuration_matrix(dut: Any) -> None:
    """Cross every low byte with each AVL form, then set each reserved bit alone."""
    vlen = int(os.environ["FROST_TEST_VLEN"])
    ops = _parse_instr_op_enum()
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    for op, bits in TYPE_BITS.items():
        dut.i_op.value = ops[op]
        legal = set()
        checked = 0
        types = [*range(256), *(0xC0 | (1 << bit) for bit in range(8, bits))]
        for vtype in types:
            limit = capacity(vlen, vtype)
            if limit:
                legal.add(vtype)
            # Both bits 31:30 belong to the opcode for the immediate AVL.
            dut.i_imm.value = (
                0x81F if op == "VSETVL" else vtype | (0xC00 if op == "VSETIVLI" else 0)
            )
            dut.i_vtype.value = vtype if op == "VSETVL" else (1 << 64) - 1
            for field, data in avls(op, limit):
                dut.i_rs1_field.value = field
                dut.i_avl.value = data
                x0 = op != "VSETIVLI" and field == 0
                avl = field if op == "VSETIVLI" else data
                expected = (
                    limit == 0,
                    vtype if limit else 0,
                    x0,
                    limit,
                    limit if x0 else min(avl, limit),
                )
                await Timer(1, unit="ns")
                actual = (
                    int(dut.o_vill.value) ^ int(negative and vtype >= 256),
                    int(dut.o_vtype.value),
                    int(dut.o_rs1_x0.value),
                    int(dut.o_vlmax.value),
                    int(dut.o_vl.value),
                )
                assert actual == expected, (
                    op,
                    vlen,
                    hex(vtype),
                    field,
                    data,
                    actual,
                    expected,
                )
                checked += 1
        # Four integral groups at each SEW and three fractional stair steps.
        assert len(legal) == 4 * (4 * 4 + 3 + 2 + 1)
        assert checked == (256 + bits - 8) * (32 if op == "VSETIVLI" else 14)
        dut._log.info(
            "%s VLEN=%d checked=%d legal types=%d", op, vlen, checked, len(legal)
        )
