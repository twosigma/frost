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

"""Generate Vivado-friendly init files for imem_predecode.sv.

The instruction memory is split into even and odd word banks, and each bank's
data into a 28-bit cold block-RAM image and a four-bit frontend-hot image of
word bits ``{15, 10, 7, 6}``. Each word also has an 86-bit predecode sideband:
eighteen fetch-control predicates plus, for each halfword, the full 32-bit RVC
expansion, its illegal flag, and an indirect-jump flag. Expansion bits
[19:15] (rs1) are split between the source-hot lane (rs1[2:1]) and the
rs1-rest lane. Bits [24:20] have their own lane; RVC-extra holds the rest,
so no bit is stored twice.
The sideband and the four-lane high-parcel block-RAM replica each get their
own image, and every sideband predicate the IF next-PC logic reads
(``SCALAR_REPLICA_BITS``) gets one scalar LUTRAM overlay image per parity bank.
The generator writes the full overlay image; the RTL reads the prefix selected
by ``PC_METADATA_OVERLAY_ADDR_WIDTH``.

Simulation derives these memories from sw.mem, except that simulations of
the ASIC flow's SRAM macros load the block-RAM images into the macros.
Vivado uses a separate init file for each synthesized memory. The predecode
functions mirror those in riscv_pkg, including ``imem_make_sideband`` and
``imem_rvc_expand``.

An RVY build decodes 16-bit instructions in RV64Y capability mode
(riscv-cheri, "Zca"), so its images differ: ``--rvy`` selects them here, and
a simulation bench that imports this module gets the mode of its build from
the ``FROST_RVY`` define in ``FROST_VERILATOR_EXTRA_ARGS`` (``CAP_MODE``). A
Zyhybrid build (``--rvy-hybrid``, or the ``FROST_RVY_HYBRID`` define: ``HYBRID``)
also keeps its mode switch, YMODESW, from pairing.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path


def _verilog_define(name: str) -> str | None:
    """Return the value FROST_VERILATOR_EXTRA_ARGS defines for name, or None.

    Both +define+NAME[=VALUE] and -DNAME[=VALUE] are recognized; the last
    wins, and a define without a value returns the empty string.
    """
    value = None
    for argument in os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split():
        match = re.fullmatch(rf"(?:\+define\+|-D){name}(?:=(\S*))?", argument)
        if match:
            value = match.group(1) or ""
    return value


# The compressed decode mode of the build (riscv_pkg::RVY): RV64Y capability
# mode when FROST_RVY is defined and not 0, RV64C otherwise.
CAP_MODE = _verilog_define("FROST_RVY") not in (None, "0")
HYBRID = CAP_MODE and _verilog_define("FROST_RVY_HYBRID") not in (None, "0")
# riscv_pkg::RvyCAddiZeroIllegal: in capability mode C.ADDI rd, 0 with
# rd != x0 is illegal unless FROST_RVY_C_ADDI_ZERO_NOP is defined.
C_ADDI_ZERO_ILLEGAL = _verilog_define("FROST_RVY_C_ADDI_ZERO_NOP") is None

OPC_RVY_A = 0b1111011

OPC_MISC_MEM = 0b0001111
OPC_CSR = 0b1110011
OPC_AMO = 0b0101111
OPC_FMADD = 0b1000011
OPC_FMSUB = 0b1000111
OPC_FNMSUB = 0b1001011
OPC_FNMADD = 0b1001111
OPC_OP_FP = 0b1010011
OPC_OP_V = 0b1010111
OPC_OP_VE = 0b1110111
OPC_LOAD_FP = 0b0000111
OPC_STORE_FP = 0b0100111
OPC_BRANCH = 0b1100011
OPC_JAL = 0b1101111
OPC_JALR = 0b1100111
SIDEBAND_WIDTH = 86
FAST_REPLICA_WIDTH = 4
PC_METADATA_REPLICA_WIDTH = 4
COLD_DATA_WIDTH = 28
FRONTEND_HOT_WIDTH = 4
SB_IS_COMPRESSED_LO = 0
SB_IS_COMPRESSED_HI = 1
SB_EVEN_LOCAL_PAIR_VALID = 2
SB_PAIRABLE_NATIVE_LO = 3
SB_NATIVE_SERIALIZE_LO = 4
SB_NATIVE_SERIALIZE_HI = 5
SB_PAIRABLE_COMPRESSED_HI = 6
SB_PAIRABLE_NATIVE_HI = 7
SB_ALLOWS_SLOT2_AFTER_LO = 8
SB_ALLOWS_SLOT2_AFTER_HI = 9
SB_SLOT2_START_VALID_LO = 10
SB_SLOT2_START_VALID_HI = 11
SB_RVC_SOURCE_HOT_LO_LSB = 12
SB_RVC_SOURCE_HOT_HI_LSB = 14
SB_RVC_BITS24_20_LO_LSB = 16
SB_RVC_BITS24_20_HI_LSB = 21
SB_RVC_RS1_REST_LO_LSB = 26
SB_RVC_RS1_REST_HI_LSB = 29
SB_IS_INDIRECT_LO = 78
SB_IS_INDIRECT_HI = 79
SB_IS_CONTROL_LO = 80
SB_IS_CONTROL_HI = 81
SB_COND_BRANCH_LO = 82
SB_COND_BRANCH_HI = 83
SB_SLOT2_START_NONCTRL_LO = 84
SB_SLOT2_START_NONCTRL_HI = 85
# Sideband predicates mirrored into per-parity scalar LUTRAM overlays
# (imem_sideband_scalar_bank); the image is ``sw_imem_<parity>_<name>.mem``.
SCALAR_REPLICA_BITS = (
    ("is_compressed_lo", SB_IS_COMPRESSED_LO),
    ("is_compressed_hi", SB_IS_COMPRESSED_HI),
    ("even_local_pair_valid", SB_EVEN_LOCAL_PAIR_VALID),
    ("pairable_native_lo", SB_PAIRABLE_NATIVE_LO),
    ("pairable_compressed_hi", SB_PAIRABLE_COMPRESSED_HI),
    ("pairable_native_hi", SB_PAIRABLE_NATIVE_HI),
    ("slot2_start_valid_lo", SB_SLOT2_START_VALID_LO),
)


def parse_verilog_hex(path: Path) -> dict[int, int]:
    """Parse an objcopy --verilog-data-width 4 file as word-addressed data."""
    words: dict[int, int] = {}
    address = 0

    for raw_line in path.read_text().splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue

        for token in line.split():
            if token.startswith("@"):
                address = int(token[1:], 16)
                continue

            words[address] = int(token, 16) & 0xFFFF_FFFF
            address += 1

    return words


# Mirrors riscv_pkg's RV64 predecode functions (RV64C has no C.JAL: the
# q01/funct3=001 slot is C.ADDIW, so it is not control flow).
def compressed_control(parcel: int) -> bool:
    """Return whether a compressed parcel is control-flow-like."""
    funct3 = (parcel >> 13) & 0x7
    funct4 = (parcel >> 12) & 0xF
    rs1 = (parcel >> 7) & 0x1F
    rs2 = (parcel >> 2) & 0x1F
    op = parcel & 0x3

    q01_control = {0b101, 0b110, 0b111}
    return (op == 0b01 and funct3 in q01_control) or (
        op == 0b10 and rs2 == 0 and rs1 != 0 and funct4 in {0b1000, 0b1001}
    )


def conditional_branch(parcel: int) -> bool:
    """Identify C.BEQZ, C.BNEZ and the six defined native branch conditions."""
    return (parcel & 0xC003) == 0xC001 or (
        (parcel & 0x7F) == OPC_BRANCH and ((parcel >> 12) & 7) not in (2, 3)
    )


def indirect_parcel(parcel: int) -> bool:
    """Return whether an indirect jump (JALR, C.JR, C.JALR) starts at a parcel."""
    rs1 = (parcel >> 7) & 0x1F
    rs2 = (parcel >> 2) & 0x1F
    funct4 = (parcel >> 12) & 0xF
    return (parcel & 0x7F) == OPC_JALR or (
        (parcel & 0x3) == 0b10 and rs2 == 0 and rs1 != 0 and funct4 in {0b1000, 0b1001}
    )


def native_serialize(parcel: int, cap_mode: bool | None = None) -> bool:
    """Return whether a native instruction's first parcel prevents pairing.

    In an RVY build (the default is ``CAP_MODE``) the capability atomics
    LR.Y, SC.Y and AMOSWAP.Y (OPC_RVY_A, funct3 011) are AMOs too. In a
    Zyhybrid build (``HYBRID``) so is YMODESW, which decodes as FENCE.I: the
    parcel shows funct3 000 and rd x0.
    """
    opcode = parcel & 0x7F
    funct3 = (parcel >> 12) & 7
    rvy_serialize = (CAP_MODE if cap_mode is None else cap_mode) and (
        opcode == OPC_RVY_A
        and (funct3 == 0b011 or (HYBRID and funct3 == 0 and (parcel >> 7) & 31 == 0))
    )
    return (
        opcode in {OPC_MISC_MEM, OPC_AMO}
        or (opcode == OPC_CSR and funct3 != 4)
        or rvy_serialize
    )


def native_fp_compute(opcode: int) -> bool:
    """Return whether a native instruction never pairs as slot 2 (FP compute or vector)."""
    return opcode in {
        OPC_OP_FP,
        OPC_FMADD,
        OPC_FMSUB,
        OPC_FNMSUB,
        OPC_FNMADD,
        OPC_OP_V,
        OPC_OP_VE,
    }


def vector_mem(parcel: int) -> bool:
    """Return whether a native parcel is a vector load or store.

    These are LOAD-FP and STORE-FP with a vector width (funct3 000, 101, 110 or
    111) and, like OP-V and OP-VE, never pair as slot 2.
    """
    return (parcel & 0x7F) in {OPC_LOAD_FP, OPC_STORE_FP} and ((parcel >> 12) & 7) in {
        0b000,
        0b101,
        0b110,
        0b111,
    }


def native_control(opcode: int) -> bool:
    """Return whether a native instruction opcode is control flow."""
    return opcode in {OPC_BRANCH, OPC_JAL, OPC_JALR}


def zcb_unary_bits24_20(sel: int) -> int:
    """Return bits [24:20] of a Zcb unary expansion selected by bits [4:2].

    C.ZEXT.B and C.NOT carry the immediates 0xff and -1, C.SEXT.B and C.SEXT.H
    the funct12 low bits, C.ZEXT.H and C.ZEXT.W x0; the reserved selectors 110
    and 111 expand to zero. Mirrors ``riscv_pkg::imem_rvc_zcb_unary_bits24_20``.
    """
    return {0b000: 0b11111, 0b101: 0b11111, 0b001: 0b00100, 0b011: 0b00101}.get(sel, 0)


def rvc_expand(raw: int, cap_mode: bool | None = None) -> tuple[int, bool]:
    """Return the expansion of one parcel and its reserved flag.

    This is the RV64C expansion (with Zcb and Zcmop), or with ``cap_mode`` the
    RV64Y capability-mode expansion; the default is the build's ``CAP_MODE``.
    Mirrors ``riscv_pkg::imem_rvc_expand``, which applies the capability forms
    after the RV64C table in the same way.
    """
    expanded, illegal = _rvc_expand_rv64c(raw)
    if not (CAP_MODE if cap_mode is None else cap_mode):
        return expanded, illegal

    def field(hi: int, lo: int) -> int:
        return (raw >> lo) & ((1 << (hi - lo + 1)) - 1)

    q, f = raw & 3, (raw >> 13) & 7
    rd, rs2 = field(11, 7), field(6, 2)
    rp, sp = 8 | field(4, 2), 8 | field(9, 7)
    shamt = (field(12, 12) << 5) | rs2

    def with_op(funct3: int) -> int:
        """Return the RV64C expansion with a capability opcode and funct3."""
        return (expanded & ~0x707F) | (funct3 << 12) | OPC_RVY_A

    def load(imm: int, base: int, dest: int) -> int:
        return (imm << 20) | (base << 15) | (0b001 << 12) | (dest << 7) | OPC_RVY_A

    def store(imm: int, src: int, base: int) -> int:
        return (
            ((imm >> 5) << 25)
            | (src << 20)
            | (base << 15)
            | (0b010 << 12)
            | ((imm & 31) << 7)
            | OPC_RVY_A
        )

    # C.LY/C.SY offset[8|7:6|5:4] is in bits [10], [6:5], [12:11].
    ly = (field(10, 10) << 8) | (field(6, 5) << 6) | (field(12, 11) << 4)
    if q == 0:
        if f == 0:  # C.ADDI4SPN = YADDI rd', sp, nzuimm
            return with_op(0b100), illegal
        if f == 1:  # C.LY
            return load(ly, sp, rp), False
        if f == 5:  # C.SY
            return store(ly, rp, sp), False
    elif q == 1:
        if f == 0 and rd != 0 and shamt == 0:  # C.ADDI rd != x0, 0: reserved
            if C_ADDI_ZERO_ILLEGAL:
                return expanded, True
            return expanded & ~0xF80, False  # ADDI x0, rd, 0
        if f == 3 and rd == 2:  # C.ADDI16SP = YADDI sp, sp, nzimm
            return with_op(0b100), illegal
        if f == 4 and field(11, 11) == 0 and shamt == 0:  # C.SRLI/C.SRAI by 0
            return expanded, True
    elif q == 2:
        if f == 0 and rd != 0 and shamt == 0:  # C.SLLI rd != x0 by 0
            return expanded, True
        if f == 1:  # C.LYSP: offset[9:6|5|4] in bits [5:2], [12], [6]
            imm = (field(5, 2) << 6) | (field(12, 12) << 5) | (field(6, 6) << 4)
            return load(imm, 2, rd), rd == 0
        if f == 4 and not field(12, 12) and rs2 != 0 and rd != 0:  # C.YMV
            return (0b0000011 << 25) | (rs2 << 15) | (rd << 7) | OPC_RVY_A, False
        if f == 5:  # C.SYSP: offset[9:6|5:4] in bits [10:7], [12:11]
            return store((field(10, 7) << 6) | (field(12, 11) << 4), rs2, 2), False
    return expanded, illegal


def _rvc_expand_rv64c(raw: int) -> tuple[int, bool]:
    """Return the complete RV64C expansion (with Zcb and Zcmop) and reserved flag."""
    q, f = raw & 3, raw >> 13

    def bit(n: int) -> int:
        return (raw >> n) & 1

    rd, rs2 = (raw >> 7) & 31, (raw >> 2) & 31
    rp, sp = 8 | ((raw >> 2) & 7), 8 | ((raw >> 7) & 7)
    sign = bit(12)

    def i(imm: int, rs1: int, funct3: int, dest: int, op: int) -> int:
        return ((imm & 4095) << 20) | (rs1 << 15) | (funct3 << 12) | (dest << 7) | op

    def r(f7: int, src2: int, src1: int, f3: int, dest: int, op: int) -> int:
        return (f7 << 25) | (src2 << 20) | (src1 << 15) | (f3 << 12) | (dest << 7) | op

    def store(imm: int, src2: int, src1: int, f3: int, op: int) -> int:
        return r((imm >> 5) & 127, src2, src1, f3, imm & 31, op)

    ci = (-32 if sign else 0) | rs2
    ld = (((raw >> 5) & 3) << 6) | (((raw >> 10) & 7) << 3)
    lw = (bit(5) << 6) | (((raw >> 10) & 7) << 3) | (bit(6) << 2)
    if q == 0:
        if f == 0:
            imm = (
                (((raw >> 7) & 15) << 6)
                | (((raw >> 11) & 3) << 4)
                | (bit(5) << 3)
                | (bit(6) << 2)
            )
            return i(imm, 2, 0, rp, 0x13), imm == 0
        if f in (1, 2, 3):
            return i(
                lw if f == 2 else ld, sp, 2 if f == 2 else 3, rp, 7 if f == 1 else 3
            ), False
        if f in (5, 6, 7):
            return store(
                lw if f == 6 else ld,
                rp,
                sp,
                2 if f == 6 else 3,
                0x27 if f == 5 else 0x23,
            ), False
        if f == 4 and not sign:
            # Zcb: C.LBU, C.LHU / C.LH, C.SB, C.SH; uimm[1] is bit 5, and
            # uimm[0] is bit 6 for the byte forms.
            sub = (raw >> 10) & 3
            byte_imm = (bit(5) << 1) | bit(6)
            half_imm = bit(5) << 1
            if sub == 0:
                return i(byte_imm, sp, 4, rp, 0x03), False
            if sub == 1:
                return i(half_imm, sp, 1 if bit(6) else 5, rp, 0x03), False
            if sub == 2:
                return store(byte_imm, rp, sp, 0, 0x23), False
            if not bit(6):
                return store(half_imm, rp, sp, 1, 0x23), False
        return 0, True
    if q == 1:
        if f in (0, 1, 2):
            return i(
                ci, 0 if f == 2 else rd, 0, rd, 0x1B if f == 1 else 0x13
            ), f == 1 and rd == 0
        if f == 3:
            if rd == 2:
                imm = (
                    (-512 if sign else 0)
                    | (((raw >> 3) & 3) << 7)
                    | (bit(5) << 6)
                    | (bit(2) << 5)
                    | (bit(6) << 4)
                )
                return i(imm, 2, 0, 2, 0x13), imm == 0
            if ci == 0 and rd < 16 and rd & 1:
                return 0x00000013, False  # Zcmop C.MOP.n: writes no register
            return ((ci & 0xFFFFF) << 12) | (rd << 7) | 0x37, ci == 0
        if f == 4:
            sub = (raw >> 10) & 3
            if sub < 2:
                return i((sub << 10) | (sign << 5) | rs2, sp, 5, sp, 0x13), False
            if sub == 2:
                return i(ci, sp, 7, sp, 0x13), False
            op = (raw >> 5) & 3
            if sign and op == 2:  # Zcb C.MUL
                return r(1, rp, sp, 0, sp, 0x33), False
            if sign and op == 3:  # Zcb unary forms
                sel = (raw >> 2) & 7
                if sel == 0:  # C.ZEXT.B = andi rd', rd', 0xff
                    return i(0xFF, sp, 7, sp, 0x13), False
                if sel == 1:  # C.SEXT.B
                    return i(0x604, sp, 1, sp, 0x13), False
                if sel == 2:  # C.ZEXT.H = zext.h (RV64 encoding)
                    return i(0x080, sp, 4, sp, 0x3B), False
                if sel == 3:  # C.SEXT.H
                    return i(0x605, sp, 1, sp, 0x13), False
                if sel == 4:  # C.ZEXT.W = add.uw rd', rd', x0
                    return i(0x080, sp, 0, sp, 0x3B), False
                if sel == 5:  # C.NOT = xori rd', rd', -1
                    return i(0xFFF, sp, 4, sp, 0x13), False
                return 0, True
            return r(
                0x20 if op == 0 else 0,
                rp,
                sp,
                0 if sign else (0, 4, 6, 7)[op],
                sp,
                0x3B if sign else 0x33,
            ), False
        if f == 5:
            imm = (
                (-2048 if sign else 0)
                | (bit(8) << 10)
                | (((raw >> 9) & 3) << 8)
                | (bit(6) << 7)
                | (bit(7) << 6)
                | (bit(2) << 5)
                | (bit(11) << 4)
                | (((raw >> 3) & 7) << 1)
            )
            return (sign << 31) | (((imm >> 1) & 1023) << 21) | (sign << 20) | (
                (255 if sign else 0) << 12
            ) | 0x6F, False
        imm = (
            (sign << 8)
            | (((raw >> 5) & 3) << 6)
            | (bit(2) << 5)
            | (((raw >> 10) & 3) << 3)
            | (((raw >> 3) & 3) << 1)
        )
        return (sign << 31) | ((7 if sign else 0) << 28) | (((imm >> 5) & 7) << 25) | (
            sp << 15
        ) | ((f & 1) << 12) | (((imm >> 1) & 15) << 8) | (sign << 7) | 0x63, False
    if q == 2:
        if f == 0:
            return i((sign << 5) | rs2, rd, 1, rd, 0x13), False
        if f in (1, 2, 3):
            imm = (
                (((raw >> 2) & 3) << 6) | (sign << 5) | (((raw >> 4) & 7) << 2)
                if f == 2
                else (((raw >> 2) & 7) << 6) | (sign << 5) | (((raw >> 5) & 3) << 3)
            )
            return i(
                imm, 2, 2 if f == 2 else 3, rd, 7 if f == 1 else 3
            ), f != 1 and rd == 0
        if f == 4:
            if rs2:
                return r(0, rs2, rd if sign else 0, 0, rd, 0x33), False
            if sign and rd == 0:
                return 0x00100073, False
            return i(0, rd, 0, sign, 0x67), not sign and rd == 0
        imm = (
            (((raw >> 7) & 3) << 6) | (((raw >> 9) & 15) << 2)
            if f == 6
            else (((raw >> 7) & 7) << 6) | (((raw >> 10) & 7) << 3)
        )
        return store(imm, rs2, 2, 2 if f == 6 else 3, 0x27 if f == 5 else 0x23), False
    return raw, False


def rvc_extra(raw: int) -> int:
    """Return {illegal, expanded[31:25], expanded[14:0]} for the sideband."""
    expanded, illegal = rvc_expand(raw)
    return (int(illegal) << 22) | ((expanded >> 25) << 15) | (expanded & 0x7FFF)


def rvc_bits24_20(parcel: int, cap_mode: bool | None = None) -> int:
    """Return bits [24:20] of one RVC parcel's expansion in a decode mode.

    The RV64C value, except in capability mode (the default is ``CAP_MODE``)
    for the 16-scaled offsets of C.LY and C.LYSP and the empty rs2 field of
    C.YMV. Mirrors ``riscv_pkg::imem_rvc_bits24_20``.
    """
    c = parcel & 0xFFFF
    if CAP_MODE if cap_mode is None else cap_mode:
        key = (c & 3, c >> 13)
        if key == (0, 0b001):
            return ((c >> 11) & 1) << 4
        if key == (2, 0b001):
            return ((c >> 6) & 1) << 4
        if _is_c_ymv(c):
            return 0
    return _rvc_bits24_20_rv64c(c)


def _is_c_ymv(parcel: int) -> bool:
    """Return whether a parcel is C.YMV in capability mode: C.MV with rd != x0."""
    return (
        (parcel & 3) == 2
        and (parcel >> 12) == 0b1000
        and ((parcel >> 2) & 31) != 0
        and ((parcel >> 7) & 31) != 0
    )


def _rvc_bits24_20_rv64c(parcel: int) -> int:
    """Return bits [24:20] of one RVC parcel's 32-bit expansion.

    This is rs2 for register formats and immediate bits otherwise, and zero for
    the reserved encodings that expand to zero. It mirrors
    ``riscv_pkg::imem_rvc_bits24_20`` and equals bits [24:20] of
    ``rvc_decompressor``'s expansion. A native (quadrant 3) parcel returns zero.
    """
    c = parcel & 0xFFFF

    def bits(hi: int, lo: int) -> int:
        return (c >> lo) & ((1 << (hi - lo + 1)) - 1)

    def bit(i: int) -> int:
        return (c >> i) & 1

    quadrant = bits(1, 0)
    funct3 = bits(15, 13)
    if quadrant == 0:
        if funct3 == 0b000:
            return (bit(11) << 4) | (bit(5) << 3) | (bit(6) << 2)
        if funct3 in (0b001, 0b011):
            return bits(11, 10) << 3
        if funct3 == 0b010:
            return (bits(11, 10) << 3) | (bit(6) << 2)
        if funct3 in (0b101, 0b110, 0b111):
            return 0b01000 | bits(4, 2)
        if funct3 == 0b100 and not bit(12):  # Zcb loads and stores
            if not bit(11):
                return (bit(5) << 1) | (bit(6) & (1 - bit(10)))
            if not bit(10) or not bit(6):
                return 0b01000 | bits(4, 2)
        return 0
    if quadrant == 1:
        if funct3 in (0b000, 0b001, 0b010):
            return bits(6, 2)
        if funct3 == 0b011:
            if bits(11, 7) == 2:
                return bit(6) << 4
            return 0b11111 if bit(12) else 0
        if funct3 == 0b100:
            if bit(12) and bits(11, 10) == 0b11 and bits(6, 5) == 0b11:
                return zcb_unary_bits24_20(bits(4, 2))
            if bits(11, 10) == 0b11:
                return 0b01000 | bits(4, 2)
            return bits(6, 2)
        if funct3 == 0b101:
            return (bit(11) << 4) | (bits(5, 3) << 1) | bit(12)
        return 0
    if quadrant == 2:
        if funct3 in (0b001, 0b011):
            return bits(6, 5) << 3
        if funct3 == 0b010:
            return bits(6, 4) << 2
        if funct3 == 0b100:
            ebreak = bit(12) and bits(11, 7) == 0 and bits(6, 2) == 0
            return (bits(6, 3) << 1) | (1 if (bit(2) or ebreak) else 0)
        return bits(6, 2)
    return 0


def rvc_source_fields(parcel: int, cap_mode: bool | None = None) -> tuple[int, int]:
    """Return rs1 and an rs2 value whose bit 1 matches the expansion in a mode.

    The RV64C fields, except in capability mode (the default is ``CAP_MODE``)
    for C.YMV, whose rs1 field holds the source. Mirrors
    ``riscv_pkg::imem_rvc_source_fields``.
    """
    parcel &= 0xFFFF
    if (CAP_MODE if cap_mode is None else cap_mode) and _is_c_ymv(parcel):
        return (parcel >> 2) & 0x1F, 0
    return _rvc_source_fields_rv64c(parcel)


def _rvc_source_fields_rv64c(parcel: int) -> tuple[int, int]:
    """Return rs1 and an rs2 value whose bit 1 matches the RVC expansion.

    All rs1 bits and rs2[1] are exact literal instruction fields, including
    unused fields and reserved encodings. The other rs2 bits are unspecified;
    use ``rvc_bits24_20`` for the complete rs2 field.
    This mirrors ``riscv_pkg::imem_rvc_source_fields``.
    """
    parcel &= 0xFFFF
    quadrant = parcel & 0x3
    funct3 = (parcel >> 13) & 0x7
    rd_full = (parcel >> 7) & 0x1F
    rs2_full = (parcel >> 2) & 0x1F
    rs1_prime = 0x8 | ((parcel >> 7) & 0x7)
    rs2_prime = 0x8 | ((parcel >> 2) & 0x7)
    shamt = rs2_full

    imm_addi4spn = (
        (((parcel >> 7) & 0xF) << 6)
        | (((parcel >> 11) & 0x3) << 4)
        | (((parcel >> 5) & 1) << 3)
        | (((parcel >> 6) & 1) << 2)
    )
    imm_lw_sw = (
        (((parcel >> 5) & 1) << 6)
        | (((parcel >> 10) & 0x7) << 3)
        | (((parcel >> 6) & 1) << 2)
    )
    imm_ld_sd = (((parcel >> 5) & 0x3) << 6) | (((parcel >> 10) & 0x7) << 3)
    imm_ci = (
        (0xFC0 if ((parcel >> 12) & 1) else 0)
        | (((parcel >> 12) & 1) << 5)
        | ((parcel >> 2) & 0x1F)
    )
    imm_addi16sp = (
        (0xE00 if ((parcel >> 12) & 1) else 0)
        | (((parcel >> 3) & 0x3) << 7)
        | (((parcel >> 5) & 1) << 6)
        | (((parcel >> 2) & 1) << 5)
        | (((parcel >> 6) & 1) << 4)
    )
    sign = (parcel >> 12) & 1
    imm_lui = (0xFFFC0 if sign else 0) | (sign << 5) | ((parcel >> 2) & 0x1F)
    imm_j = (
        (sign << 11)
        | (((parcel >> 8) & 1) << 10)
        | (((parcel >> 9) & 0x3) << 8)
        | (((parcel >> 6) & 1) << 7)
        | (((parcel >> 7) & 1) << 6)
        | (((parcel >> 2) & 1) << 5)
        | (((parcel >> 11) & 1) << 4)
        | (((parcel >> 3) & 0x7) << 1)
    )
    imm_lwsp = (
        (((parcel >> 2) & 0x3) << 6)
        | (((parcel >> 12) & 1) << 5)
        | (((parcel >> 4) & 0x7) << 2)
    )
    imm_ldsp = (
        (((parcel >> 2) & 0x7) << 6)
        | (((parcel >> 12) & 1) << 5)
        | (((parcel >> 5) & 0x3) << 3)
    )

    rs1 = 0
    rs2 = 0
    if quadrant == 0b00:
        if funct3 == 0b000:  # C.ADDI4SPN
            rs1, rs2 = 2, imm_addi4spn & 0x1F
        elif funct3 in {0b010, 0b011}:  # C.LW / C.LD
            rs1, rs2 = rs1_prime, imm_lw_sw & 0x1F
        elif funct3 == 0b001:  # C.FLD
            rs1, rs2 = rs1_prime, imm_ld_sd & 0x1F
        elif funct3 in {0b101, 0b110, 0b111}:  # C.FSD / C.SW / C.SD
            rs1, rs2 = rs1_prime, rs2_prime
        elif funct3 == 0b100 and not sign:  # Zcb; reserved forms stay zero
            if not (parcel >> 11) & 1:  # C.LBU / C.LHU / C.LH
                rs1 = rs1_prime
                rs2 = (((parcel >> 5) & 1) << 1) | (
                    ((parcel >> 6) & 1) & (1 - ((parcel >> 10) & 1))
                )
            elif not (parcel >> 10) & 1 or not (parcel >> 6) & 1:  # C.SB / C.SH
                rs1, rs2 = rs1_prime, rs2_prime
    elif quadrant == 0b01:
        if funct3 == 0b000:  # C.ADDI / C.NOP
            rs1, rs2 = rd_full, imm_ci & 0x1F
        elif funct3 == 0b001:  # C.ADDIW (rd is also rs1)
            rs1, rs2 = rd_full, imm_ci & 0x1F
        elif funct3 == 0b101:  # C.J
            rs1 = 0x1F if (imm_j >> 11) & 1 else 0
            rs2 = (((imm_j >> 1) & 0xF) << 1) | ((imm_j >> 11) & 1)
        elif funct3 == 0b010:  # C.LI
            rs1, rs2 = 0, imm_ci & 0x1F
        elif funct3 == 0b011:
            if rd_full == 2:  # C.ADDI16SP
                rs1, rs2 = 2, imm_addi16sp & 0x1F
            else:  # C.LUI
                rs1, rs2 = (imm_lui >> 3) & 0x1F, (imm_lui >> 8) & 0x1F
        elif funct3 == 0b100:
            subop = (parcel >> 10) & 0x3
            if subop != 0b11:  # C.SRLI / C.SRAI / C.ANDI
                rs1, rs2 = rs1_prime, shamt
            elif not sign or ((parcel >> 5) & 3) != 0b11:
                # C.SUB family; with bit12=1, C.SUBW/C.ADDW/C.MUL at
                # [6:5]=00/01/10 share the register shape.
                rs1, rs2 = rs1_prime, rs2_prime
            elif ((parcel >> 3) & 3) != 0b11:
                # Zcb unary forms; [4:2]=110/111 stay reserved (zero).
                rs1, rs2 = rs1_prime, zcb_unary_bits24_20((parcel >> 2) & 7)
        elif funct3 in {0b110, 0b111}:  # C.BEQZ / C.BNEZ
            rs1, rs2 = rs1_prime, 0
    elif quadrant == 0b10:
        if funct3 == 0b000:  # C.SLLI
            rs1, rs2 = rd_full, shamt
        elif funct3 in {0b010, 0b011}:  # C.LWSP / C.LDSP
            rs1, rs2 = 2, imm_lwsp & 0x1F
        elif funct3 == 0b001:  # C.FLDSP
            rs1, rs2 = 2, imm_ldsp & 0x1F
        elif funct3 == 0b100:
            if not sign:
                if rs2_full == 0:  # C.JR
                    rs1, rs2 = rd_full, 0
                else:  # C.MV
                    rs1, rs2 = 0, rs2_full
            elif rs2_full == 0:
                if rd_full == 0:  # C.EBREAK (literal instruction fields)
                    rs1, rs2 = 0, 1
                else:  # C.JALR
                    rs1, rs2 = rd_full, 0
            else:  # C.ADD
                rs1, rs2 = rd_full, rs2_full
        elif funct3 in {0b101, 0b110, 0b111}:  # C.FSDSP / C.SWSP / C.SDSP
            rs1, rs2 = 2, rs2_full

    return rs1, rs2


def rvc_source_hot(parcel: int) -> int:
    """Return {rs2[1], rs1[2:1]} from the exact RVC expansion fields."""
    rs1, rs2 = rvc_source_fields(parcel)
    return (((rs2 >> 1) & 1) << 2) | ((rs1 >> 1) & 0x3)


def rvc_rs1_rest(parcel: int) -> int:
    """Return the remaining rs1 field bits {rs1[4:3], rs1[0]}."""
    rs1, _ = rvc_source_fields(parcel)
    return ((rs1 >> 2) & 0x6) | (rs1 & 1)


def make_sideband(word: int) -> int:
    """Return predecode sideband bits for one instruction-memory word."""
    sideband = 0
    lo = word & 0xFFFF
    hi = (word >> 16) & 0xFFFF
    opcode_lo = word & 0x7F
    opcode_hi = (word >> 16) & 0x7F

    compressed_lo = (lo & 0x3) != 0b11
    compressed_hi = (hi & 0x3) != 0b11
    compressed_control_lo = compressed_control(lo)
    compressed_control_hi = compressed_control(hi)
    native_serialize_lo = native_serialize(lo)
    native_serialize_hi = native_serialize(hi)
    native_fp_compute_lo = native_fp_compute(opcode_lo) or vector_mem(lo)
    native_fp_compute_hi = native_fp_compute(opcode_hi) or vector_mem(hi)

    allows_slot2_after_lo = (compressed_lo and not compressed_control_lo) or (
        not compressed_lo and not native_control(opcode_lo) and not native_serialize_lo
    )
    allows_slot2_after_hi = (compressed_hi and not compressed_control_hi) or (
        not compressed_hi and not native_control(opcode_hi) and not native_serialize_hi
    )
    slot2_start_valid_lo = compressed_lo or not (
        native_serialize_lo or native_fp_compute_lo
    )
    slot2_start_valid_hi = compressed_hi or not (
        native_serialize_hi or native_fp_compute_hi
    )

    if compressed_lo:
        sideband |= 1 << SB_IS_COMPRESSED_LO
    if compressed_hi:
        sideband |= 1 << SB_IS_COMPRESSED_HI
    if native_serialize_lo:
        sideband |= 1 << SB_NATIVE_SERIALIZE_LO
    if native_serialize_hi:
        sideband |= 1 << SB_NATIVE_SERIALIZE_HI
    # AllowsSlot2After: compressed non-control, or native non-control
    # non-serialize (mirrors riscv_pkg::imem_make_sideband).
    if allows_slot2_after_lo:
        sideband |= 1 << SB_ALLOWS_SLOT2_AFTER_LO
    if allows_slot2_after_hi:
        sideband |= 1 << SB_ALLOWS_SLOT2_AFTER_HI
    if slot2_start_valid_lo:
        sideband |= 1 << SB_SLOT2_START_VALID_LO
    if slot2_start_valid_hi:
        sideband |= 1 << SB_SLOT2_START_VALID_HI

    # Word-local PC/bundle predicates. With an RVC instruction in the low
    # parcel, slot 2 starts in the same word, so EVEN_LOCAL_PAIR_VALID also
    # checks slot 2's start. The other three bits precompute slot 1's size and
    # allows-slot-2 term; fetch combines them with the next word's slot-2 check.
    if compressed_lo and allows_slot2_after_lo and slot2_start_valid_hi:
        sideband |= 1 << SB_EVEN_LOCAL_PAIR_VALID
    if not compressed_lo and allows_slot2_after_lo:
        sideband |= 1 << SB_PAIRABLE_NATIVE_LO
    if compressed_hi and allows_slot2_after_hi:
        sideband |= 1 << SB_PAIRABLE_COMPRESSED_HI
    if not compressed_hi and allows_slot2_after_hi:
        sideband |= 1 << SB_PAIRABLE_NATIVE_HI
    sideband |= (rvc_source_hot(lo) & 3) << SB_RVC_SOURCE_HOT_LO_LSB
    sideband |= (rvc_source_hot(hi) & 3) << SB_RVC_SOURCE_HOT_HI_LSB
    sideband |= rvc_bits24_20(lo) << SB_RVC_BITS24_20_LO_LSB
    sideband |= rvc_bits24_20(hi) << SB_RVC_BITS24_20_HI_LSB
    sideband |= rvc_rs1_rest(lo) << SB_RVC_RS1_REST_LO_LSB
    sideband |= rvc_rs1_rest(hi) << SB_RVC_RS1_REST_HI_LSB

    sideband |= rvc_extra(lo) << 32
    sideband |= rvc_extra(hi) << 55
    sideband |= int(indirect_parcel(lo)) << SB_IS_INDIRECT_LO
    sideband |= int(indirect_parcel(hi)) << SB_IS_INDIRECT_HI
    control_lo = compressed_control_lo or native_control(opcode_lo)
    control_hi = compressed_control_hi or native_control(opcode_hi)
    sideband |= int(control_lo) << SB_IS_CONTROL_LO
    sideband |= int(control_hi) << SB_IS_CONTROL_HI
    sideband |= int(conditional_branch(lo)) << SB_COND_BRANCH_LO
    sideband |= int(conditional_branch(hi)) << SB_COND_BRANCH_HI
    sideband |= (
        int(slot2_start_valid_lo and not control_lo) << SB_SLOT2_START_NONCTRL_LO
    )
    sideband |= (
        int(slot2_start_valid_hi and not control_hi) << SB_SLOT2_START_NONCTRL_HI
    )
    return sideband


def make_fast_replica(word: int, sideband: int | None = None) -> int:
    """Return the four-lane high-parcel block-RAM replica for one word.

    The packed order is ``{allows-slot2-after-hi, word[29], word[28],
    word[31]}``.
    """
    if sideband is None:
        sideband = make_sideband(word)
    return (
        (((sideband >> SB_ALLOWS_SLOT2_AFTER_HI) & 1) << 3)
        | (((word >> 28) & 0b11) << 1)
        | ((word >> 31) & 1)
    )


def make_pc_metadata_replica(word: int, sideband: int | None = None) -> int:
    """Return one word's four-bit PC metadata, as packed on o_port_b_pc_metadata.

    The packed order is ``{pairable-native-hi, pairable-compressed-hi,
    compressed-hi, compressed-lo}``.
    """
    if sideband is None:
        sideband = make_sideband(word)
    return (
        (((sideband >> SB_PAIRABLE_NATIVE_HI) & 1) << 3)
        | (((sideband >> SB_PAIRABLE_COMPRESSED_HI) & 1) << 2)
        | (sideband & 0b11)
    )


def make_sideband_bit_replica(
    word: int, sideband_bit: int, sideband: int | None = None
) -> int:
    """Return one scalar-overlay bit for the selected sideband predicate."""
    if sideband is None:
        sideband = make_sideband(word)
    return (sideband >> sideband_bit) & 1


def write_word_file(path: Path, values: list[int], width_hex_digits: int) -> None:
    """Write one fixed-width hexadecimal value per line."""
    with path.open("w") as output:
        for value in values:
            output.write(f"{value:0{width_hex_digits}X}\n")


def pack_frontend_hot(word: int) -> int:
    """Pack ``{word[15], word[10], word[7], word[6]}`` into bits ``[3:0]``."""
    word &= 0xFFFF_FFFF
    return (
        (((word >> 15) & 1) << 3)
        | (((word >> 10) & 1) << 2)
        | (((word >> 7) & 1) << 1)
        | ((word >> 6) & 1)
    )


def pack_cold_data(word: int) -> int:
    """Pack all architectural word bits except ``{15, 10, 7, 6}``."""
    word &= 0xFFFF_FFFF
    return (
        (((word >> 16) & 0xFFFF) << 12)
        | (((word >> 11) & 0xF) << 8)
        | (((word >> 8) & 0x3) << 6)
        | (word & 0x3F)
    )


def join_data_banks(cold: int, frontend_hot: int) -> int:
    """Reconstruct one architectural word from its cold and hot images."""
    cold &= (1 << COLD_DATA_WIDTH) - 1
    frontend_hot &= (1 << FRONTEND_HOT_WIDTH) - 1
    return (
        (((cold >> 12) & 0xFFFF) << 16)
        | (((frontend_hot >> 3) & 1) << 15)
        | (((cold >> 8) & 0xF) << 11)
        | (((frontend_hot >> 2) & 1) << 10)
        | (((cold >> 6) & 0x3) << 8)
        | (((frontend_hot >> 1) & 1) << 7)
        | ((frontend_hot & 1) << 6)
        | (cold & 0x3F)
    )


def split_words(
    words: dict[int, int], depth_words: int, image_words: int | None = None
) -> tuple[list[int], list[int]]:
    """Split word-addressed memory contents into even and odd banks.

    The instruction memory holds the first ``depth_words`` words of a low-BRAM
    image of ``image_words`` words (default ``depth_words``). Words between the
    two belong to the data memory alone and are dropped; words past the image
    are an error.
    """
    if depth_words <= 0 or depth_words % 2 != 0:
        raise ValueError("--depth-words must be a positive even integer")
    if image_words is None:
        image_words = depth_words
    if image_words < depth_words:
        raise ValueError("--image-words must be at least --depth-words")

    highest_word = max(words, default=-1)
    if highest_word >= image_words:
        raise ValueError(
            f"input word address 0x{highest_word:X} exceeds image size 0x{image_words:X}"
        )

    even_words = [0] * (depth_words // 2)
    odd_words = [0] * (depth_words // 2)
    for address, word in words.items():
        if address >= depth_words:
            continue
        bank_index = address >> 1
        if address & 1:
            odd_words[bank_index] = word
        else:
            even_words[bank_index] = word
    return even_words, odd_words


def main() -> int:
    """Run the command-line init-file generator."""
    parser = argparse.ArgumentParser(
        description="Generate split instruction-memory init files"
    )
    parser.add_argument("sw_mem", type=Path)
    parser.add_argument(
        "--depth-words",
        type=int,
        default=32768,
        help="instruction-memory depth in 32-bit words (the 128 KiB code region)",
    )
    parser.add_argument(
        "--image-words",
        type=int,
        default=None,
        help=(
            "low-BRAM image size in words; words from --depth-words up to it are "
            "data only and skipped (default: --depth-words)"
        ),
    )
    parser.add_argument("--even-cold", type=Path, required=True)
    parser.add_argument("--odd-cold", type=Path, required=True)
    parser.add_argument("--even-frontend-hot", type=Path, required=True)
    parser.add_argument("--odd-frontend-hot", type=Path, required=True)
    parser.add_argument("--even-sideband", type=Path, required=True)
    parser.add_argument("--odd-sideband", type=Path, required=True)
    parser.add_argument("--even-compressed", type=Path, required=True)
    parser.add_argument("--odd-compressed", type=Path, required=True)
    for replica_name, _ in SCALAR_REPLICA_BITS:
        option = replica_name.replace("_", "-")
        parser.add_argument(f"--even-{option}", type=Path, required=True)
        parser.add_argument(f"--odd-{option}", type=Path, required=True)
    parser.add_argument(
        "--rvy",
        action="store_true",
        help=(
            "write the images of an RVY build, whose 16-bit instructions expand "
            "in RV64Y capability mode (default: RV64C, or FROST_RVY in "
            "FROST_VERILATOR_EXTRA_ARGS)"
        ),
    )
    parser.add_argument(
        "--rvy-hybrid",
        action="store_true",
        help=(
            "write the images of a Zyhybrid build (implies --rvy; default: "
            "FROST_RVY_HYBRID in FROST_VERILATOR_EXTRA_ARGS)"
        ),
    )
    args = parser.parse_args()
    global CAP_MODE, HYBRID
    if args.rvy or args.rvy_hybrid:
        CAP_MODE = True
        HYBRID = HYBRID or args.rvy_hybrid

    words = parse_verilog_hex(args.sw_mem)
    even_words, odd_words = split_words(words, args.depth_words, args.image_words)

    cold_hex_digits = (COLD_DATA_WIDTH + 3) // 4
    frontend_hot_hex_digits = (FRONTEND_HOT_WIDTH + 3) // 4
    write_word_file(
        args.even_cold,
        [pack_cold_data(word) for word in even_words],
        cold_hex_digits,
    )
    write_word_file(
        args.odd_cold,
        [pack_cold_data(word) for word in odd_words],
        cold_hex_digits,
    )
    write_word_file(
        args.even_frontend_hot,
        [pack_frontend_hot(word) for word in even_words],
        frontend_hot_hex_digits,
    )
    write_word_file(
        args.odd_frontend_hot,
        [pack_frontend_hot(word) for word in odd_words],
        frontend_hot_hex_digits,
    )
    sideband_hex_digits = (SIDEBAND_WIDTH + 3) // 4
    fast_replica_hex_digits = (FAST_REPLICA_WIDTH + 3) // 4
    even_sideband = [make_sideband(word) for word in even_words]
    odd_sideband = [make_sideband(word) for word in odd_words]
    write_word_file(args.even_sideband, even_sideband, sideband_hex_digits)
    write_word_file(args.odd_sideband, odd_sideband, sideband_hex_digits)
    # Despite their name, the *_compressed.mem images hold the four-lane
    # high-parcel block-RAM replica (see make_fast_replica).
    write_word_file(
        args.even_compressed,
        [
            make_fast_replica(word, sideband)
            for word, sideband in zip(even_words, even_sideband, strict=True)
        ],
        fast_replica_hex_digits,
    )
    write_word_file(
        args.odd_compressed,
        [
            make_fast_replica(word, sideband)
            for word, sideband in zip(odd_words, odd_sideband, strict=True)
        ],
        fast_replica_hex_digits,
    )
    # Every scalar LUTRAM overlay mirrors one predicate for one parity. Emit the
    # full predicate image; imem_predecode reads only its configured prefix.
    for replica_name, sideband_bit in SCALAR_REPLICA_BITS:
        for parity, bank_words, bank_sideband in (
            ("even", even_words, even_sideband),
            ("odd", odd_words, odd_sideband),
        ):
            write_word_file(
                getattr(args, f"{parity}_{replica_name}"),
                [
                    make_sideband_bit_replica(word, sideband_bit, sideband)
                    for word, sideband in zip(bank_words, bank_sideband, strict=True)
                ],
                1,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
