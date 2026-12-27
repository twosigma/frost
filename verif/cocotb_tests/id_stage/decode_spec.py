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


"""RV64 ID operation tables from the Spike headers in the project image.

The allowlist selects the extensions of the core. Group names describe the
operation carried into dispatch. Register numbers, width, CSR address and
other operands travel separately. These tables check fixed encoding legality
before execution-time CSR, privilege or vector group checks.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from models.zvvm_ref import decode_matrix, decode_tile


class Encoding(NamedTuple):
    """One architectural encoding and its expected dispatch operation."""

    match: int
    mask: int
    operation: str

    def accepts(self, word: int) -> bool:
        """Check fixed bits and, where present, the static rounding mode."""
        if word & self.mask != self.match:
            return False
        # The Spike masks leave rm variable even for widening conversions.
        # FROST rejects static 5 and 6. Suboperations such as FLTQ have fixed
        # funct3 and must be accepted even when that field is 5.
        has_rm = word & 127 in (0x43, 0x47, 0x4B, 0x4F, 0x53) and not self.mask & 0x7000
        return not has_rm or (word >> 12) & 7 not in (5, 6)


def _scalar_names() -> Iterator[tuple[str, str]]:
    """Yield Spike instruction names and the corresponding ID operation names."""
    for name in """
        LUI AUIPC JAL JALR BEQ BNE BLT BGE BLTU BGEU
        ADDI SLTI SLTIU XORI ORI ANDI SLLI SRLI SRAI
        ADD SUB SLL SLT SLTU XOR SRL SRA OR AND
        ADDIW SLLIW SRLIW SRAIW ADDW SUBW SLLW SRLW SRAW
        MUL MULH MULHSU MULHU DIV DIVU REM REMU MULW DIVW DIVUW REMW REMUW
        ADD_UW SH1ADD SH2ADD SH3ADD SH1ADD_UW SH2ADD_UW SH3ADD_UW SLLI_UW
        ANDN ORN XNOR CLZ CTZ CPOP CLZW CTZW CPOPW MAX MAXU MIN MINU
        SEXT_B SEXT_H ROL ROR RORI ROLW RORW RORIW ORC_B REV8
        BCLR BCLRI BEXT BEXTI BINV BINVI BSET BSETI CLMUL CLMULH CLMULR
        PACK PACKH PACKW BREV8 XPERM4 XPERM8 CZERO_EQZ CZERO_NEZ
        PAUSE FENCE FENCE_I CBO_INVAL CBO_CLEAN CBO_FLUSH CBO_ZERO
        ECALL EBREAK MRET SRET DRET WFI SFENCE_VMA
        FMV_X_W FMV_X_D FMV_X_H FMV_W_X FMV_D_X FMV_H_X
        FCVT_S_D FCVT_D_S FCVT_S_H FCVT_H_S FCVT_D_H FCVT_H_D
        FCVT_S_BF16 FCVT_BF16_S FCVTMOD_W_D FLI_H FLI_S FLI_D
    """.split():
        yield name, name
    for op, forms in {
        "LOAD": "LB LBU LH LHU LW LWU LD",
        "STORE": "SB SH SW SD",
        "LOAD_FP": "FLH FLW FLD",
        "STORE_FP": "FSH FSW FSD",
        "CSR_REG": "CSRRW CSRRS CSRRC",
        "CSR_IMM": "CSRRWI CSRRSI CSRRCI",
        "SFENCE_VMA": "SINVAL_VMA",
        "FENCE": "SFENCE_W_INVAL SFENCE_INVAL_IR",
        "PAUSE": "WRS_NTO WRS_STO",
    }.items():
        for name in forms.split():
            yield name, op
    for op in (
        "LR SC AMOSWAP AMOADD AMOXOR AMOAND AMOOR AMOMIN AMOMAX AMOMINU AMOMAXU".split()
    ):
        for width in ("W", "D"):
            yield f"{op}_{width}", op
    for kind, count in (("R", 32), ("RR", 8)):
        for i in range(count):
            yield f"MOP_{kind}_{i}", "MOP"
    for fmt in ("H", "S", "D"):
        # Half uses the single-precision operation with its format bit.
        operation_fmt = "D" if fmt == "D" else "S"
        for op in """
            FADD FSUB FMUL FDIV FSQRT FMADD FMSUB FNMADD FNMSUB
            FSGNJ FSGNJN FSGNJX FMIN FMAX FMINM FMAXM FEQ FLT FLE
            FLTQ FLEQ FCLASS FROUND FROUNDNX
        """.split():
            yield f"{op}_{fmt}", f"{op}_{operation_fmt}"
        for integer in ("W", "WU", "L", "LU"):
            yield f"FCVT_{integer}_{fmt}", f"FCVT_{integer}_{operation_fmt}"
            yield f"FCVT_{fmt}_{integer}", f"FCVT_{operation_fmt}_{integer}"


def _spike_constants() -> dict[str, int]:
    header = Path("/usr/local/include/riscv/encoding.h").read_text()
    return {
        key: int(value, 16)
        for key, value in re.findall(
            r"^#define ((?:MATCH|MASK)_\w+)\s+(0x[\da-fA-F]+)", header, re.MULTILINE
        )
    }


def scalar_cases() -> dict[int, str | None]:
    """Classify legal seeds and neighbors with FS enabled and VS off."""
    constants = _spike_constants()
    by_opcode: dict[int, list[Encoding]] = defaultdict(list)
    words: set[int] = set()
    for name, op in _scalar_names():
        encoding = Encoding(constants[f"MATCH_{name}"], constants[f"MASK_{name}"], op)
        by_opcode[encoding.match & 127].append(encoding)
        # Try every one-bit change to a fixed field, including the opcode.
        # Keep the low two bits native. A neighbor may be a different legal
        # operation, e.g. the two Zfa quiet comparisons.
        seed = encoding.match | (0xA5B5_88D3 & ~encoding.mask)
        words.update(
            (encoding.match, seed, encoding.match | (~encoding.mask & 0xFFFF_FFFF))
        )
        words.update(
            seed ^ (1 << bit) for bit in range(2, 32) if encoding.mask >> bit & 1
        )
        if seed & 127 in (0x43, 0x47, 0x4B, 0x4F, 0x53):
            words.update((seed & ~0x7000) | rm << 12 for rm in range(8))

    # Sweep the OP and OP-32 function tables including all unassigned rows.
    for opcode in (0x33, 0x3B):
        for funct7 in range(128):
            for funct3 in range(8):
                words.add(
                    funct7 << 25 | 12 << 20 | 11 << 15 | funct3 << 12 | 10 << 7 | opcode
                )
    words.add(0x0000_4027)  # FSQ requires the unsupported Q extension.
    words.update(range(3, 128, 4))
    # More specific encodings win, notably PAUSE over the generic FENCE.
    for group in by_opcode.values():
        group.sort(key=lambda e: e.mask.bit_count(), reverse=True)
    return {
        word: next(
            (e.operation for e in by_opcode[word & 127] if e.accepts(word)), None
        )
        for word in sorted(words)
    }


def vector_cases(matrix_forms: frozenset[str]) -> dict[int, str | None]:
    """Classify OP-V, OP-VE and vector memory before vtype checks."""
    constants = _spike_constants()
    forms = Path(__file__).resolve().parents[3] / "hw/sim/vector_reference"
    names = {
        "VSETVL",
        "VSETVLI",
        "VSETIVLI",
        "VFWCVTBF16_F_F_V",
        "VFNCVTBF16_F_F_W",
        "VFWMACCBF16_VV",
        "VFWMACCBF16_VF",
    }
    for kind in ("integer", "fp", "crypto"):
        for form in json.loads((forms / f"{kind}_forms.json").read_text()):
            # Aliases of VMSLT[U].VV with exchanged operands.
            if form not in ("vmsgt.vv", "vmsgtu.vv"):
                names.add(form.upper().replace(".", "_"))

    encodings: list[Encoding] = []
    for name in sorted(names):
        match = constants[f"MATCH_{name}"]
        if name.startswith("VSET"):
            operation = name
        elif name in ("VMV_X_S", "VCPOP_M", "VFIRST_M"):
            operation = "VTOX"
        elif name == "VFMV_F_S":
            operation = "VTOF"
        elif match & 127 == 0x77:
            operation = "VARITH_C"
        elif name.endswith(("_VX", "_WX", "_VXM", "_S_X", "_V_X")):
            operation = "VARITH_X"
        elif name.endswith(("_VF", "_WF", "_VFM", "_S_F", "_V_F")):
            operation = "VARITH_F"
        else:
            operation = "VARITH"
        encodings.append(Encoding(match, constants[f"MASK_{name}"], operation))

    # Packed dot products use the OP-V integer and scalar operand forms.
    for match in (0xA0002057, 0xA8002057, 0xB0002057):
        encodings.append(Encoding(match, 0xFC00707F, "VARITH"))
    for match in (0xA0006057, 0xA8006057, 0xB0006057, 0xB8006057):
        encodings.append(Encoding(match, 0xFC00707F, "VARITH_X"))

    words: set[int] = set()
    for e in encodings:
        seed = e.match | (0x02C8_0C00 & ~e.mask)
        words.update((e.match, seed))
        words.update(seed ^ (1 << bit) for bit in range(12, 32) if e.mask >> bit & 1)
    for opcode in (0x57, 0x77):
        for funct7 in range(128):
            for funct3 in range(8):
                words.add(
                    funct7 << 25 | 12 << 20 | 16 << 15 | funct3 << 12 | 24 << 7 | opcode
                )
    cases: dict[int, str | None] = {}
    for word in sorted(words):
        matches = {e.operation for e in encodings if e.accepts(word)}
        if decode_matrix(word) in matrix_forms:
            matches.add("VARITH_M")
        assert len(matches) <= 1, (hex(word), matches)
        cases[word] = next(iter(matches), None)

    # Memory fields are shared with scalar FP. Use all four vector widths,
    # both masks and all unit-stride suboperations at every field count.
    for opcode, operation in ((7, "VLOAD"), (0x27, "VSTORE")):
        for width in (0, 5, 6, 7):
            for nf in range(8):
                for vm in (0, 1):
                    for field in range(32):
                        word = (
                            nf << 29
                            | vm << 25
                            | field << 20
                            | 16 << 15
                            | width << 12
                            | 24 << 7
                            | opcode
                        )
                        allowed = (
                            field == 0
                            or (field == 16 and opcode == 7)
                            or (
                                field == 8
                                and vm
                                and nf + 1 in (1, 2, 4, 8)
                                and (width == 0 or opcode == 7)
                            )
                            or (field == 11 and vm and width == nf == 0)
                        )
                        cases[word] = operation if allowed else None
                        extended = word | 1 << 28
                        cases[extended] = (
                            operation if decode_tile(extended) in matrix_forms else None
                        )
                    for mop in (1, 2, 3):
                        addressed = (
                            nf << 29
                            | mop << 26
                            | vm << 25
                            | 8 << 20
                            | 16 << 15
                            | width << 12
                            | 24 << 7
                            | opcode
                        )
                        cases[addressed] = operation
                        extended = addressed | 1 << 28
                        cases[extended] = (
                            operation if decode_tile(extended) in matrix_forms else None
                        )
    return cases
