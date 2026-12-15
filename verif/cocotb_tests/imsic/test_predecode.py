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

"""Compare CPU-shaped IMSIC files on every edge of a directed MSI burst."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.imsic.imsic_model import (
    EIDELIVERY,
    EIE0,
    EIP0,
    EITHRESHOLD,
    LEVELS,
    MASK64,
    InterruptFile,
)

SELECT_MASK = {EIDELIVERY: 1, EITHRESHOLD: 2, EIP0: 4, EIE0: 8}


@cocotb.test()
async def imsic_predecode_alignment(dut: Any) -> None:
    """Alternate levels and selects, then claim every delivered identity."""
    files = [InterruptFile(63, True) for _ in LEVELS]
    claims: list[list[int]] = [[], []]
    dut.i_clk.value = 0
    dut.i_rst.value = 1
    dut.i_write.value = dut.i_claim.value = dut.i_data.value = 0

    async def cycle(
        m: int,
        s: int,
        valid: int = 0,
        identity: int = 0,
        *,
        write: int | None = None,
        claim: int = 0,
    ) -> None:
        # Register this transaction's binary inputs and bitmaps. The files
        # consume them on the following edge, together with write/claim.
        dut.i_select.value = m | s << 8
        dut.i_valid.value = valid
        dut.i_id.value = identity
        await Timer(5, unit="ns")
        dut.i_clk.value = 1
        await Timer(5, unit="ns")
        dut.i_clk.value = 0
        dut.i_rst.value = 0
        dut.i_write.value = 3 if write is not None else 0
        dut.i_claim.value = claim
        dut.i_data.value = write or 0
        assert int(dut.o_select.value) == m | s << 8
        assert int(dut.o_valid.value) == valid
        assert int(dut.o_id.value) == identity
        for level, sel in enumerate((m, s)):
            f = files[level]
            hit = valid & (1 << level)
            bitmap = (1 << identity) if hit and 0 < identity <= 63 else 0
            assert (
                int(dut.o_select_mask.value) >> (4 * level)
            ) & 15 == SELECT_MASK.get(sel, 0)
            assert (int(dut.o_msi_mask.value) >> (64 * level)) & MASK64 == bitmap
            for index in (2 * level, 2 * level + 1):
                assert (int(dut.o_read.value) >> (64 * index)) & MASK64 == f.read(sel)
                assert (int(dut.o_top.value) >> (32 * index)) & 0xFFFFFFFF == f.topei()
                assert (int(dut.o_line.value) >> index) & 1 == f.line()
                assert (int(dut.o_illegal.value) >> index) & 1 == f.illegal(sel)
            top, line = f.top(), f.next_line(0)
            if claim & (1 << level):
                reported = int(dut.o_top.value) >> (32 * (2 * level + 1))
                claims[level].append(reported & 0x7FF)
                f.claim()
            if write is not None:
                f.write(sel, 0, write)
            if hit:
                f.msi(identity)
            f.top_q, f.line_q = top, line

    await cycle(EIE0, EIE0, write=MASK64)
    await cycle(EIDELIVERY, EIDELIVERY, write=1)
    for first, second in ((1, 2), (2, 1)):
        await cycle(0x70, 0x81, first, 1)
        await cycle(0x72, 0x70, second, 63)
        await cycle(0x80, 0x72, 0, 63)  # stale binary ID, neither file valid
        await cycle(0xC0, 0x80, first, 2)
        await cycle(0x81, 0xC0)
        await cycle(EIP0, EIP0)
        for mask in (first, second, first):
            await cycle(EIP0, EIP0, claim=mask)
            await cycle(EIP0, EIP0)
        await cycle(EIP0, EIP0)
        assert all(f.eip == f.top() == 0 for f in files)
    assert claims == [[1, 2, 63], [63, 1, 2]]
