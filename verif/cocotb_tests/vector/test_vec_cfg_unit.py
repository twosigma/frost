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
import sys
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import Timer

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fpga.common.zvvm import Profile as ZvvmProfile  # noqa: E402

from ..tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum  # noqa: E402

# The reserved LMUL code has no capacity. Fractional groups require
# SEW <= LMUL * ELEN regardless of the implementation's VLEN.
LMUL = (1, 2, 4, 8, 0, Fraction(1, 8), Fraction(1, 4), Fraction(1, 2))
TYPE_BITS = {"VSETVLI": 11, "VSETIVLI": 10, "VSETVL": 64}


def capacity(
    vlen: int, vtype: int, zvvm_state: bool = False, op: str = "VSETVLI"
) -> int:
    """Compute VLMAX with rational register sizes, or zero for vill."""
    reserved_mask = (
        ((1 << 63) | (((1 << 49) - 1) << 8))
        if (zvvm_state and op == "VSETVL")
        else ~0xFF
    )
    sew = 8 << ((vtype >> 3) & 7)
    group = LMUL[vtype & 7]
    if (vtype & reserved_mask) or sew > 64 or sew > 64 * group:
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
        # Include both ends of the strip-mining interval and every result
        # that can be reused as an AVL. Exercise zero and one even with vill.
        for avl in range(max(2, 2 * limit + 1)):
            yield 31, avl
        for avl in (1 << 16, 1 << 63, (1 << 64) - 1):
            yield 31, avl


async def _check_format_grants(dut: Any, vlen: int, state: bool) -> None:
    """Check that the six matrix bits leave ordinary vector lengths unchanged."""
    # Each legal low byte admits every requested lambda, block size and
    # input format combination when Zvvm state exists. An illegal low
    # byte still sets vill, even if all the upper fields are supported.
    dut.i_imm.value = 0x81F
    dut.i_rs1_field.value = 31
    dut.i_avl.value = (1 << 64) - 1
    legal = 0
    for low in range(256):
        limit = capacity(vlen, low)
        for upper in range(64):
            request = (upper << 57) | low
            dut.i_vtype.value = request
            await Timer(1, unit="ns")
            grant = limit if state or not upper else 0
            written = bool(grant and state)
            legal += bool(grant)
            expected = (
                not grant,
                low if grant else 0,
                written,
                upper & 7 if written else 0,
                grant,
                grant,
            )
            actual = (
                int(dut.o_vill.value),
                int(dut.o_vtype.value),
                int(dut.o_written.value),
                int(dut.o_bs.value) << 2
                | int(dut.o_altfmt_a.value) << 1
                | int(dut.o_altfmt_b.value),
                int(dut.o_vlmax.value),
                int(dut.o_vl.value),
            )
            assert actual == expected, (
                "vsetvl grant",
                vlen,
                hex(request),
                actual,
                expected,
            )
    assert legal == 88 * (64 if state else 1)
    dut._log.info(
        "VLEN=%d matrix state=%d vsetvl grants=%d of 16384", vlen, state, legal
    )


@cocotb.test()
async def configuration_matrix(dut: Any) -> None:
    """Cross every low byte with each AVL form, then set each reserved bit alone."""
    vlen = int(os.environ["FROST_TEST_VLEN"])
    ops = _parse_instr_op_enum()
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    zvvm_state = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    ).has_state
    for op, bits in TYPE_BITS.items():
        dut.i_op.value = ops[op]
        legal = set()
        checked = 0
        types = [*range(256), *(0xC0 | (1 << bit) for bit in range(8, bits))]
        for vtype in types:
            limit = capacity(vlen, vtype, zvvm_state=zvvm_state, op=op)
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
                written = int(zvvm_state and op == "VSETVL" and limit != 0)
                expected = (
                    limit == 0,
                    (vtype & 0xFF) if limit else 0,
                    written,
                    ((vtype >> 59) & 1) if written else 0,
                    ((vtype >> 58) & 1) if written else 0,
                    ((vtype >> 57) & 1) if written else 0,
                    x0,
                    limit,
                    limit if x0 else min(avl, limit),
                )
                await Timer(1, unit="ns")
                actual = (
                    int(dut.o_vill.value) ^ int(negative and vtype >= 256),
                    int(dut.o_vtype.value),
                    int(dut.o_written.value),
                    int(dut.o_bs.value),
                    int(dut.o_altfmt_a.value),
                    int(dut.o_altfmt_b.value),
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
        # Four integral groups at each SEW and three fractional stair steps;
        # ZvvmState adds bits 57..62 on vsetvl (88 off vs 94 on).
        expected_legal = 4 * (4 * 4 + 3 + 2 + 1) + (
            6 if (zvvm_state and op == "VSETVL") else 0
        )
        assert len(legal) == expected_legal
        if op == "VSETIVLI":
            assert checked == (256 + bits - 8) * 32
        else:
            # Nine probes for x0, source selection and large AVLs, then
            # 0..2*VLMAX for legal types or just 0 and 1 for illegal ones.
            extra = sum(
                2 * capacity(vlen, t, zvvm_state=zvvm_state, op=op) - 1 for t in legal
            )
            assert checked == 11 * (256 + bits - 8) + extra
        dut._log.info(
            "%s VLEN=%d zvvm=%d checked=%d legal types=%d",
            op,
            vlen,
            int(zvvm_state),
            checked,
            len(legal),
        )
    dut.i_op.value = ops["VSETVL"]
    await _check_format_grants(dut, vlen, zvvm_state)
    if zvvm_state:
        dut.i_imm.value = 0x81F
        dut.i_rs1_field.value = 31
        dut.i_avl.value = 8
        for vtype, want_vill, want_bs, want_a, want_b in (
            (0x6C00000000000010, 0, 1, 1, 0),
            (0x0600000000000010, 0, 0, 1, 1),
            (0x7E00000000000000, 0, 1, 1, 1),
            (0x4000000000000110, 1, 0, 0, 0),
            (0x4100000000000010, 1, 0, 0, 0),
            (0xC000000000000010, 1, 0, 0, 0),
        ):
            dut.i_vtype.value = vtype
            await Timer(1, unit="ns")
            assert (
                int(dut.o_vill.value),
                int(dut.o_written.value),
                int(dut.o_bs.value),
                int(dut.o_altfmt_a.value),
                int(dut.o_altfmt_b.value),
            ) == (want_vill, 1 - want_vill, want_bs, want_a, want_b), hex(vtype)
