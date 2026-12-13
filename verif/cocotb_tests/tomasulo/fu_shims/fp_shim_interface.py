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

"""FP shim interface and shared rs_issue_t packing and instr_op_e helpers."""

import re
from pathlib import Path
from typing import Any

from cocotb.triggers import FallingEdge, RisingEdge
from config import (
    FLEN,
    INSTR_OP_WIDTH,
    MASK32,
    MASK_VAL,
    MASK_XLEN,
    RVY,
    RVY_HYBRID,
    VAL_W,
    XLEN,
)

# =============================================================================
# Width constants from riscv_pkg
# =============================================================================
ROB_TAG_WIDTH = 5

MASK_TAG = (1 << ROB_TAG_WIDTH) - 1  # 0x1F
MASK64 = (1 << FLEN) - 1

# instr_op_e: 8-bit two-state unsigned enum in riscv_pkg
OP_WIDTH = INSTR_OP_WIDTH
MASK_OP = (1 << OP_WIDTH) - 1

# rs_type_e: 3 bits
RS_TYPE_WIDTH = 3

# mem_size_e: 2 bits
MEM_SIZE_WIDTH = 2

# exc_cause_t: 5 bits
EXC_CAUSE_WIDTH = 5

# fp_flags_t: 5 bits
FP_FLAGS_WIDTH = 5

# checkpoint_id_t: NumCheckpoints=12 -> 4 bits
CHECKPOINT_ID_WIDTH = 4

# fu_complete_t total width
FU_COMPLETE_WIDTH = FP_FLAGS_WIDTH + EXC_CAUSE_WIDTH + 1 + VAL_W + ROB_TAG_WIDTH + 1

# NaN-boxing mask: upper 32 bits all-ones for single-precision in FLEN=64
NAN_BOX_MASK = 0xFFFF_FFFF_0000_0000

# Bit of jalr_imm that selects half precision (riscv_pkg::FpHalfFmtBit)
FP_HALF_FMT_BIT = 6


# =============================================================================
# Struct Packing/Unpacking
# =============================================================================
# SystemVerilog packed structs put the first declared field at the highest
# bits, so packing runs from LSB to MSB in reverse declaration order.


def pack_rs_issue(
    valid: bool = False,
    rob_tag: int = 0,
    op: int = 0,
    src1_value: int = 0,
    src2_value: int = 0,
    src3_value: int = 0,
    imm: int = 0,
    use_imm: bool = False,
    jalr_imm: int = 0,
    rm: int = 0,
    predicted_taken: bool = False,
    predicted_target: int = 0,
    predicted_target_ok: bool = False,
    is_compressed: bool = False,
    is_fp_mem: bool = False,
    mem_needs_lq: bool = False,
    mem_needs_sq: bool = False,
    mem_size: int = 0,
    mem_signed: bool = False,
    csr_addr: int = 0,
    csr_imm: int = 0,
    pc: int = 0,
    link_addr: int = 0,
    has_checkpoint: bool = False,
    checkpoint_id: int = 0,
    is_call: bool = False,
    is_return: bool = False,
    is_branch_class: bool = False,
    is_jal: bool = False,
    is_jalr: bool = False,
    branch_op: int = 7,  # riscv_pkg::NULL
) -> int:
    """Pack rs_issue_t fields into a bit vector for driving i_rs_issue.

    rs_issue_t is the struct issued from the RS to the FU, not rs_dispatch_t.
    It has no rs_type, src*_tag, or src*_ready fields.

    Field order (LSB to MSB, reverse of struct declaration):
    branch_op(3) | is_jalr(1) | is_jal(1) | is_branch_class(1) |
    is_return(1) | is_call(1) | checkpoint_id(3) | has_checkpoint(1) |
    link_addr(XLEN) | pc(XLEN) | csr_imm(5) | csr_addr(12) | mem_signed(1) |
    mem_size(2) | mem_needs_sq(1) | mem_needs_lq(1) | is_fp_mem(1) |
    is_compressed(1) | predicted_target_ok(1) | predicted_target(XLEN) |
    predicted_taken(1) | rm(3) | jalr_imm(12) | use_imm(1) | imm(XLEN) |
    src3_value(VAL_W) | src2_value(VAL_W) | src1_value(VAL_W) |
    op(INSTR_OP_WIDTH) | rob_tag(5) | valid(1)
    """
    val = 0
    bit = 0

    val |= (branch_op & 0x7) << bit
    bit += 3
    val |= (1 if is_jalr else 0) << bit
    bit += 1
    val |= (1 if is_jal else 0) << bit
    bit += 1
    val |= (1 if is_branch_class else 0) << bit
    bit += 1
    val |= (1 if is_return else 0) << bit
    bit += 1
    val |= (1 if is_call else 0) << bit
    bit += 1
    val |= (checkpoint_id & ((1 << CHECKPOINT_ID_WIDTH) - 1)) << bit
    bit += CHECKPOINT_ID_WIDTH
    val |= (1 if has_checkpoint else 0) << bit
    bit += 1
    val |= (link_addr & MASK_XLEN) << bit
    bit += XLEN
    val |= (pc & MASK_XLEN) << bit
    bit += XLEN
    val |= (csr_imm & 0x1F) << bit
    bit += 5
    val |= (csr_addr & 0xFFF) << bit
    bit += 12
    val |= (1 if mem_signed else 0) << bit
    bit += 1
    val |= (mem_size & 0x3) << bit
    bit += MEM_SIZE_WIDTH
    val |= (1 if mem_needs_sq else 0) << bit
    bit += 1
    val |= (1 if mem_needs_lq else 0) << bit
    bit += 1
    val |= (1 if is_fp_mem else 0) << bit
    bit += 1
    val |= (1 if is_compressed else 0) << bit
    bit += 1
    val |= (1 if predicted_target_ok else 0) << bit
    bit += 1
    val |= (predicted_target & MASK_XLEN) << bit
    bit += XLEN
    val |= (1 if predicted_taken else 0) << bit
    bit += 1
    val |= (rm & 0x7) << bit
    bit += 3
    val |= (jalr_imm & 0xFFF) << bit
    bit += 12
    val |= (1 if use_imm else 0) << bit
    bit += 1
    val |= (imm & MASK_XLEN) << bit
    bit += XLEN
    val |= (src3_value & MASK_VAL) << bit
    bit += VAL_W
    val |= (src2_value & MASK_VAL) << bit
    bit += VAL_W
    val |= (src1_value & MASK_VAL) << bit
    bit += VAL_W
    val |= (op & MASK_OP) << bit
    bit += OP_WIDTH
    val |= (rob_tag & MASK_TAG) << bit
    bit += ROB_TAG_WIDTH
    val |= (1 if valid else 0) << bit
    bit += 1

    return val


def unpack_fu_complete(raw: int) -> dict:
    """Unpack a fu_complete_t bit vector into a dict.

    Field order (LSB to MSB):
    fp_flags(5) | exc_cause(5) | exception(1) | value(64) | tag(5) | valid(1)
    """
    bit = 0

    fp_flags = (raw >> bit) & 0x1F
    bit += FP_FLAGS_WIDTH
    exc_cause = (raw >> bit) & 0x1F
    bit += EXC_CAUSE_WIDTH
    exception = bool((raw >> bit) & 1)
    bit += 1
    value = (raw >> bit) & MASK_VAL
    bit += VAL_W
    tag = (raw >> bit) & MASK_TAG
    bit += ROB_TAG_WIDTH
    valid = bool((raw >> bit) & 1)

    return {
        "valid": valid,
        "tag": tag,
        "value": value,
        "exception": exception,
        "exc_cause": exc_cause,
        "fp_flags": fp_flags,
    }


# =============================================================================
# NaN-boxing helper
# =============================================================================
def nan_box_f32(f32_bits: int) -> int:
    """Set the upper 32 bits to ones, per the RISC-V NaN-boxing convention."""
    return NAN_BOX_MASK | (f32_bits & MASK32)


# =============================================================================
# Parse instr_op_e from riscv_pkg.sv
# =============================================================================


def _parse_instr_op_enum() -> dict[str, int]:
    """Return instr_op_e names and values from riscv_pkg.sv.

    Accept implicit values and assignments such as FOO = 5 or
    BAR = 32'HDEAD_BEEF. Raise RuntimeError on a parse failure to avoid
    silently misnumbering operations.
    """
    pkg_path = (
        Path(__file__).resolve().parents[4]
        / "hw"
        / "rtl"
        / "cpu_and_mem"
        / "cpu"
        / "riscv_pkg.sv"
    )
    text = pkg_path.read_text()
    # Accept either an implicit enum base or a one-line bit/logic base.
    m = re.search(
        r"typedef\s+enum"
        r"(?:\s+(?:bit|logic)(?:\s+(?:signed|unsigned))?(?:\s*\[[^\r\n]+?\])?)?"
        r"\s*\{([^}]*)\}\s*instr_op_e\s*;",
        text,
        re.DOTALL,
    )
    if not m:
        raise RuntimeError("Could not find instr_op_e enum in riscv_pkg.sv")
    body = m.group(1)
    result: dict[str, int] = {}
    next_val = 0
    built = {"`ifdef FROST_RVY": RVY, "`ifdef FROST_RVY_HYBRID": RVY_HYBRID}
    skipped: list[bool] = []
    for line in body.splitlines():
        line = re.sub(r"//.*", "", line)  # strip comments
        line = re.sub(r"/\*.*?\*/", "", line)  # strip inline /* */
        line = line.strip().rstrip(",")
        if not line:
            continue
        # The capability operations are members of an RVY build only,
        # Zyhybrid's of the hybrid build only.
        if line in built:
            skipped.append(not built[line])
            continue
        if line == "`endif" and skipped:
            skipped.pop()
            continue
        if any(skipped):
            continue
        # NAME = VALUE  (explicit assignment)
        # Supports: plain decimal (5), sized (8'd5, 32'hFF), unsized ('hFF),
        # octal (8'o17), binary (4'b1010), with optional _ separators.
        em = re.fullmatch(
            r"([A-Z_][A-Z0-9_]*)\s*=\s*(?:\d*'s?[bBdDhHoO])?([0-9a-fA-F_]+)",
            line,
        )
        if em:
            digits = em.group(2).replace("_", "")
            base = 10
            bm = re.search(r"'s?([bBdDhHoO])", line)
            if bm:
                base = {"b": 2, "d": 10, "h": 16, "o": 8}[bm.group(1).lower()]
            try:
                next_val = int(digits, base)
            except ValueError as exc:
                raise RuntimeError(f"Cannot parse instr_op_e value: {line!r}") from exc
            result[em.group(1)] = next_val
            next_val += 1
            continue
        # NAME  (implicit sequential)
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", line):
            result[line] = next_val
            next_val += 1
            continue
        raise RuntimeError(f"Cannot parse instr_op_e entry: {line!r}")
    if not result:
        raise RuntimeError("instr_op_e enum body is empty")
    return result


def fp_operation(ops: dict[str, int], name: str) -> tuple[int, int]:
    """Return the instr_op_e value and the format bit of FP operation *name*.

    instr_op_e has no member for half-precision arithmetic, comparisons and
    integer conversions. The format bit selects them beside the
    single-precision member: FADD_S for FADD_H, FCVT_S_W for FCVT_H_W and
    FCVT_W_S for FCVT_W_H.
    """
    if name in ops:
        return ops[name], 0
    if name.startswith("FCVT_H_"):
        return ops["FCVT_S_" + name.removeprefix("FCVT_H_")], 1
    if name.endswith("_H"):
        return ops[name[:-1] + "S"], 1
    raise KeyError(name)


# =============================================================================
# DUT Interface Class
# =============================================================================


class FpShimInterface:
    """Drive FP issues and flushes; read completions and busy."""

    def __init__(self, dut: Any) -> None:
        """Initialize interface with DUT handle."""
        self.dut = dut

    @property
    def clock(self) -> Any:
        """Return clock signal."""
        return self.dut.i_clk

    def _init_inputs(self) -> None:
        """Drive all inputs to zero."""
        self.dut.i_rs_issue.value = 0
        self.dut.i_flush.value = 0
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_rob_head_tag.value = 0

    async def reset(self, cycles: int = 3) -> None:
        """Clear inputs, pulse active-low reset, and return at a falling edge."""
        self._init_inputs()
        self.dut.i_rst_n.value = 0

        for _ in range(cycles):
            await RisingEdge(self.clock)

        self.dut.i_rst_n.value = 1
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    async def step(self) -> None:
        """Advance one cycle: rising edge then falling edge."""
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    def drive_issue(
        self,
        valid: bool,
        rob_tag: int,
        op: int,
        src1_value: int,
        src2_value: int,
        src3_value: int = 0,
        imm: int = 0,
        rm: int = 0,
        jalr_imm: int = 0,
    ) -> None:
        """Pack and drive an rs_issue_t onto i_rs_issue.

        Other fields take pack_rs_issue's defaults (zero, except branch_op =
        NULL). rs_issue_t carries operand values rather than tags, so there is
        no readiness to drive.
        """
        packed = pack_rs_issue(
            valid=valid,
            rob_tag=rob_tag,
            op=op,
            src1_value=src1_value,
            src2_value=src2_value,
            src3_value=src3_value,
            imm=imm,
            rm=rm,
            jalr_imm=jalr_imm,
        )
        self.dut.i_rs_issue.value = packed

    def clear_issue(self) -> None:
        """Clear i_rs_issue (drive to zero / invalid)."""
        self.dut.i_rs_issue.value = 0

    def read_fu_complete(self) -> dict:
        """Read and unpack the o_fu_complete output."""
        raw = int(self.dut.o_fu_complete.value)
        return unpack_fu_complete(raw)

    def read_busy(self) -> bool:
        """Read o_fu_busy."""
        return bool(int(self.dut.o_fu_busy.value))

    def drive_flush(self) -> None:
        """Assert i_flush (full pipeline flush)."""
        self.dut.i_flush.value = 1

    def clear_flush(self) -> None:
        """Deassert i_flush."""
        self.dut.i_flush.value = 0

    def drive_partial_flush(self, flush_tag: int, head_tag: int) -> None:
        """Assert i_flush_en with tag and ROB head for age comparison."""
        self.dut.i_flush_en.value = 1
        self.dut.i_flush_tag.value = flush_tag & MASK_TAG
        self.dut.i_rob_head_tag.value = head_tag & MASK_TAG

    def clear_partial_flush(self) -> None:
        """Deassert i_flush_en and clear tag signals."""
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_rob_head_tag.value = 0
