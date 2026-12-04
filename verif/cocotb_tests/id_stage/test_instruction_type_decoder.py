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

"""Check the raw ID instruction classes independently of operation legality."""

from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import MASK_XLEN, RVY

# Classes are raw opcode properties. In particular, LOAD/111 keeps its
# unsigned flag and reserved AMOs keep their class until ID kills them.
_LOAD_UNSIGNED = (False, False, False, False, True, True, True, True)
_CSR_OPS = {1, 2, 3, 5, 6, 7}
_PRIVILEGED = {
    0x30200073: "mret",
    0x10200073: "sret",
    0x7B200073: "dret",
    0x10500073: "wfi",
}
_RESERVATION = {(2, 2): "lr", (2, 3): "lr", (3, 2): "sc", (3, 3): "sc"}
if RVY:  # Zabhlrsc: the byte and halfword forms
    _RESERVATION |= {(2, 0): "lr", (2, 1): "lr", (3, 0): "sc", (3, 1): "sc"}


async def _check(dut: Any, word: int, immediate: int | None = None) -> None:
    opcode = word & 0x7F
    rd = (word >> 7) & 31
    funct3 = (word >> 12) & 7
    rs1 = (word >> 15) & 31
    rs2 = (word >> 20) & 31
    if immediate is None:
        immediate = ((word >> 20) - ((word >> 31) << 12)) & MASK_XLEN
    dut.i_instruction.value = word
    dut.i_immediate_i_type.value = immediate
    await Timer(1, unit="ns")

    priv = _PRIVILEGED.get(word)
    # LR.Y, SC.Y and AMOSWAP.Y are the funct3 011 forms of custom-3.
    is_amo = opcode == 0x2F or (RVY and (opcode, funct3) == (0x7B, 3))
    reservation = _RESERVATION.get((word >> 27, funct3)) if is_amo else None
    jal = opcode == 0x6F
    jalr = (opcode, funct3) == (0x67, 0)
    expected = {
        "is_load_instruction": opcode == 0x03,
        "is_load_unsigned": opcode == 0x03 and _LOAD_UNSIGNED[funct3],
        "is_csr_instruction": opcode == 0x73 and funct3 in _CSR_OPS,
        "csr_address": word >> 20,
        "csr_imm": rs1,
        "is_amo_instruction": is_amo,
        "is_lr": reservation == "lr" and rs2 == 0,
        "is_sc": reservation == "sc",
        "is_mret": priv == "mret",
        "is_sret": priv == "sret",
        "is_dret": priv == "dret",
        "is_wfi": priv == "wfi",
        "is_jal": jal,
        "is_jalr": jalr,
        "is_ras_return": jalr and immediate == 0 and (rd, rs1) in {(0, 1), (5, 1)},
        "is_ras_call": (jal or jalr) and rd in {1, 5},
    }
    for field, want in expected.items():
        got = int(getattr(dut, f"o_{field}").value)
        assert got == want, f"{word=:#010x} {immediate=:#x} {field}: {got} != {want}"


@cocotb.test()
async def test_decode_table(dut: Any) -> None:
    """Exhaust the class fields and distinguish near misses of qualified encodings."""
    for opcode, funct3, funct5 in product(range(128), range(8), range(32)):
        # Vary rd and rs1 independently of their register roles. Keep rs2
        # zero here so both LR widths can hit in the full opcode sweep.
        word = (
            (funct5 << 27)
            | ((opcode & 31) << 15)
            | (funct3 << 12)
            | (funct5 << 7)
            | opcode
        )
        await _check(dut, word)

    for funct5, funct3, aqrl, rs2 in product(
        range(32), range(8), range(4), (0, 1, 2, 4, 8, 16, 31)
    ):
        await _check(
            dut, (funct5 << 27) | (aqrl << 25) | (rs2 << 20) | (funct3 << 12) | 0x2F
        )

    for address, source, funct3 in product(
        (0, 0x105, 0xC02, 0xFFF), range(32), range(8)
    ):
        await _check(dut, (address << 20) | (source << 15) | (funct3 << 12) | 0x73)

    for word in _PRIVILEGED:
        await _check(dut, word)
        for bit in range(32):
            await _check(dut, word ^ (1 << bit))

    for rd, rs1, offset in product((0, 1, 5, 7), (0, 1, 5, 7), (0, 1, 0xFFF)):
        word = (offset << 20) | (rs1 << 15) | (rd << 7)
        await _check(dut, word | 0x6F)
        await _check(dut, word | 0x67)
        await _check(dut, word | 0x1067)  # illegal JALR funct3
    # Only the return decision reads the separate full-width I input.
    await _check(dut, 0x00008067, 1 << 63)
    await _check(dut, 0xFFF082E7, 0)
