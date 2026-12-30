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

"""Integer ALU shim tests.

Address changes get one preparation cycle before issue. All results are
sampled in the issue cycle.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from .fp_shim_interface import _parse_instr_op_enum
from .int_alu_shim_interface import IntAluShimInterface
from config import MASK_XLEN, RVY
from models import alu_model, rvy_cap_model

CLOCK_PERIOD_NS = 10

MASK32 = 0xFFFF_FFFF

# ---------------------------------------------------------------------------
# Parse instr_op_e from riscv_pkg.sv so op values track the RTL source.
# ---------------------------------------------------------------------------
_INSTR_OPS = _parse_instr_op_enum()


def _op(name: str) -> int:
    """Look up an instr_op_e value by name, raising KeyError on mismatch."""
    return _INSTR_OPS[name]


# ---------------------------------------------------------------------------
# Common setup helper
# ---------------------------------------------------------------------------
async def setup(dut: Any) -> IntAluShimInterface:
    """Start clock, reset DUT, and return the interface."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    iface = IntAluShimInterface(dut)
    await iface.reset()
    return iface


# ============================================================================
# After reset, outputs are idle
# ============================================================================
@cocotb.test()
async def test_reset_state(dut: Any) -> None:
    """After reset: o_fu_complete.valid=0, o_fu_busy=0."""
    iface = await setup(dut)

    result = iface.read_fu_complete()
    assert result["valid"] is False, "fu_complete.valid should be 0 after reset"
    assert iface.read_busy() is False, "fu_busy should be 0 after reset"


# ============================================================================
# ADD basic (10 + 20 = 30)
# ============================================================================
@cocotb.test()
async def test_add_basic(dut: Any) -> None:
    """ADD: 10 + 20 = 30 (register + register, use_imm=False)."""
    iface = await setup(dut)

    rob_tag = 1
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("ADD"),
        src1_value=10,
        src2_value=20,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 30, f"Expected 30, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# ADDI basic (100 + imm 50 = 150)
# ============================================================================
@cocotb.test()
async def test_addi_basic(dut: Any) -> None:
    """ADDI: 100 + imm(50) = 150 (use_imm=True)."""
    iface = await setup(dut)

    rob_tag = 2
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("ADDI"),
        src1_value=100,
        src2_value=0,
        imm=50,
        use_imm=True,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 150, f"Expected 150, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# SUB basic (50 - 30 = 20)
# ============================================================================
@cocotb.test()
async def test_sub_basic(dut: Any) -> None:
    """SUB: 50 - 30 = 20."""
    iface = await setup(dut)

    rob_tag = 3
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("SUB"),
        src1_value=50,
        src2_value=30,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 20, f"Expected 20, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# SLLI (1 << 4 = 16)
# ============================================================================
@cocotb.test()
async def test_slli(dut: Any) -> None:
    """SLLI: 1 << 4 = 16 (use_imm=True, shift amount in imm[5:0])."""
    iface = await setup(dut)

    rob_tag = 4
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("SLLI"),
        src1_value=1,
        src2_value=0,
        imm=4,
        use_imm=True,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 16, f"Expected 16, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# LUI (loads upper immediate)
# ============================================================================
@cocotb.test()
async def test_lui(dut: Any) -> None:
    """LUI: loads upper immediate value directly as result."""
    iface = await setup(dut)

    rob_tag = 5
    imm_val = 0x12345000
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("LUI"),
        src1_value=0,
        src2_value=0,
        imm=imm_val,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == imm_val, (
        f"Expected 0x{imm_val:08X}, got 0x{result['value']:016X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# AUIPC (PC + upper immediate, precomputed and carried in imm)
# ============================================================================
@cocotb.test()
async def test_auipc(dut: Any) -> None:
    """AUIPC: the immediate carries PC + imm_u precomputed in ID; the ALU forwards it."""
    iface = await setup(dut)

    rob_tag = 6
    pc_val = 0x0000_1000
    imm_val = 0x0000_2000
    # ID precomputes the PC-relative value and dispatch places it in imm; the
    # ALU does not read the packet's pc.
    expected = (pc_val + imm_val) & MASK_XLEN
    # RVY: dispatch builds AUIPC's capability result from the PCC and hands it
    # over in the unused rs1 operand; the ALU passes it through whole.
    if RVY:
        expected = (1 << 128) | (0xF01F_E800_0000_0000 << 64) | expected

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("AUIPC"),
        src1_value=expected if RVY else 0,
        src2_value=0,
        imm=expected,
        pc=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == expected, (
        f"Expected 0x{expected:08X}, got 0x{result['value']:016X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# JAL and JALR return the link address carried in imm
# ============================================================================
@cocotb.test()
async def test_jal_link(dut: Any) -> None:
    """JAL/JALR return the pre-computed link address, which dispatch places in imm."""
    iface = await setup(dut)

    pc_val = 0x0000_0100
    link_addr = (pc_val + 4) & MASK32

    for rob_tag, op_name in ((7, "JAL"), (8, "JALR")):
        # RVY: a JALR's link capability (a sentry made from the PCC) comes from
        # dispatch in the unused rs2 operand; the ALU passes it through whole.
        link_value = link_addr
        if RVY and op_name == "JALR":
            link_value = (
                (1 << 128) | ((0xF01F_E800_0000_0000 | (1 << 27)) << 64) | link_addr
            )
        iface.drive_issue(
            valid=True,
            rob_tag=rob_tag,
            op=_op(op_name),
            src1_value=0x1234,
            src2_value=link_value if op_name == "JALR" else 0,
            imm=link_addr,
            pc=pc_val,
        )
        await iface.step()

        result = iface.read_fu_complete()
        assert result["valid"] is True, "Expected valid completion"
        assert result["tag"] == rob_tag, (
            f"tag mismatch: got {result['tag']}, expected {rob_tag}"
        )
        assert result["value"] == link_value, (
            f"{op_name}: expected 0x{link_value:08X}, got 0x{result['value']:016X}"
        )
        assert result["exception"] is False, "unexpected exception"
        iface.clear_issue()


# ============================================================================
# SEXT_H sign-extends low 16 bits
# ============================================================================
@cocotb.test()
async def test_sext_h(dut: Any) -> None:
    """SEXT_H: sign-extend the low halfword to XLEN."""
    iface = await setup(dut)

    rob_tag = 8
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("SEXT_H"),
        src1_value=0x0000_8001,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = alu_model.sext_h(0x0000_8001)
    assert result["value"] == expected, (
        f"Expected 0x{expected:X}, got 0x{result['value']:X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# PACK with rs2=0 zero-extends the low word (RV64 zext.h is PACKW)
# ============================================================================
@cocotb.test()
async def test_pack_rs2_zero(dut: Any) -> None:
    """PACK with rs2=0 zero-extends the low word of rs1, dropping its upper word."""
    iface = await setup(dut)

    rob_tag = 9
    # Every upper-word bit is set, so any bit of it that reaches rd shows.
    src1 = 0xFFFF_FFFF_AABB_CCDD
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("PACK"),
        src1_value=src1,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = alu_model.pack(src1, 0)
    assert expected == 0xAABB_CCDD, f"model gave 0x{expected:X}"
    assert result["value"] == expected, (
        f"Expected 0x{expected:X}, got 0x{result['value']:X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# SH2ADD computes rs2 + (rs1 << 2)
# ============================================================================
@cocotb.test()
async def test_sh2add(dut: Any) -> None:
    """SH2ADD: rs2 + (rs1 << 2)."""
    iface = await setup(dut)

    rob_tag = 10
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("SH2ADD"),
        src1_value=3,
        src2_value=4,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 16, f"Expected 16, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# REV8 reverses byte order
# ============================================================================
@cocotb.test()
async def test_rev8(dut: Any) -> None:
    """REV8: reverse the byte order of the full XLEN-wide value."""
    iface = await setup(dut)

    rob_tag = 11
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REV8"),
        src1_value=0x1122_3344,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = alu_model.rev8(0x1122_3344)
    assert result["value"] == expected, (
        f"Expected 0x{expected:X}, got 0x{result['value']:X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# BREV8 reverses bits within each byte
# ============================================================================
@cocotb.test()
async def test_brev8(dut: Any) -> None:
    """BREV8: reverse bits within each byte independently."""
    iface = await setup(dut)

    rob_tag = 12
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("BREV8"),
        src1_value=0x0123_4567,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 0x80C4_A2E6, (
        f"Expected 0x80C4A2E6, got 0x{result['value']:08X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# BEXTI extracts a single immediate-selected bit
# ============================================================================
@cocotb.test()
async def test_bexti(dut: Any) -> None:
    """BEXTI: extract the selected bit into bit 0."""
    iface = await setup(dut)

    rob_tag = 13
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("BEXTI"),
        src1_value=0x0000_0080,
        src2_value=0,
        imm=7,
        use_imm=True,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 1, f"Expected 1, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# CZERO.EQZ zeros the value when rs2 is zero
# ============================================================================
@cocotb.test()
async def test_czero_eqz(dut: Any) -> None:
    """CZERO.EQZ: rd=0 when rs2 == 0, else rd=rs1."""
    iface = await setup(dut)

    rob_tag = 14
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("CZERO_EQZ"),
        src1_value=0x1234_5678,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 0, f"Expected 0, got 0x{result['value']:08X}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# CZERO.NEZ zeros the value when rs2 is nonzero
# ============================================================================
@cocotb.test()
async def test_czero_nez(dut: Any) -> None:
    """CZERO.NEZ: rd=0 when rs2 != 0, else rd=rs1."""
    iface = await setup(dut)

    rob_tag = 15
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("CZERO_NEZ"),
        src1_value=0x89AB_CDEF,
        src2_value=5,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 0, f"Expected 0, got 0x{result['value']:08X}"
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# PACK packs the low words of rs1 and rs2
# ============================================================================
@cocotb.test()
async def test_pack_general(dut: Any) -> None:
    """PACK: upper word from the low word of rs2, lower word from the low word of rs1."""
    iface = await setup(dut)

    rob_tag = 16
    # Each upper word is the complement of its low word, so taking either
    # operand's upper word in place of its low word flips every bit.
    src1 = 0x5544_3322_AABB_CCDD
    src2 = 0xEEDD_CCBB_1122_3344
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("PACK"),
        src1_value=src1,
        src2_value=src2,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = alu_model.pack(src1, src2)
    assert expected == 0x1122_3344_AABB_CCDD, f"model gave 0x{expected:X}"
    assert result["value"] == expected, (
        f"Expected 0x{expected:X}, got 0x{result['value']:X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


# ============================================================================
# busy is always 0 (ALU is single-cycle)
# ============================================================================
@cocotb.test()
async def test_never_busy(dut: Any) -> None:
    """ALU shim busy is always 0 regardless of input."""
    iface = await setup(dut)

    assert iface.read_busy() is False, "busy should be 0 after reset"

    iface.drive_issue(
        valid=True,
        rob_tag=8,
        op=_op("ADD"),
        src1_value=1,
        src2_value=2,
    )
    await iface.step()
    assert iface.read_busy() is False, "busy should be 0 even during valid issue"

    iface.clear_issue()
    await iface.step()
    assert iface.read_busy() is False, "busy should be 0 after clearing issue"


# ============================================================================
# Branch ops (BEQ) produce valid=0 (no writeback)
# ============================================================================
@cocotb.test()
async def test_branch_no_valid(dut: Any) -> None:
    """Branch ops (BEQ) do not produce a valid writeback."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=13,
        op=_op("BEQ"),
        src1_value=42,
        src2_value=42,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is False, (
        "BEQ should not produce valid writeback (branch resolution is separate)"
    )
    iface.clear_issue()


# ============================================================================
# CSRRS completes with its write operand (rs1)
# ============================================================================
@cocotb.test()
async def test_csr_read(dut: Any) -> None:
    """CSRRS: ALU shim passes through src1_value (rs1) for register CSR ops."""
    iface = await setup(dut)

    rob_tag = 14
    rs1_val = 0x0000_00A5

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("CSR_REG"),
        src1_value=rs1_val,
        src2_value=0,
    )
    await iface.step()

    result = iface.read_fu_complete()
    assert result["valid"] is True, "Expected valid completion for CSRRS"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == rs1_val, (
        f"Expected 0x{rs1_val:08X}, got 0x{result['value']:016X}"
    )
    assert result["exception"] is False, "unexpected exception"
    iface.clear_issue()


@cocotb.test()
async def test_side_results_and_exception_packets(dut: Any) -> None:
    """Check the entire completion on consecutive traps and ordinary issues."""
    iface = await setup(dut)
    rs1 = 0x8000_0000_0000_00A5
    fault_va = 0xFFFF_FFFF_8123_4000
    # ECALL carries the M cause here. Commit adjusts it for U and S.
    # Use distinct, nonzero operands even when the instruction ignores them.
    cases = (
        ("FETCH_FAULT", fault_va + 6, 1),
        ("FETCH_PAGE_FAULT", fault_va, 12),
        ("CSR_IMM", 0x15, 0),
        ("ILLEGAL", 0, 2),
        ("SLTU", 0, 0),
        ("EBREAK", 0, 3),
        ("VARITH_X", rs1, 0),
        ("ECALL", 0, 11),
        ("CSR_REG", rs1, 0),
        ("MOP", 0, 0),
        ("ADD", rs1 + 1, 0),
    )
    for tag, (name, value, cause) in enumerate(cases):
        iface.drive_issue(
            valid=True,
            rob_tag=tag,
            op=_op(name),
            src1_value=rs1,
            src2_value=1,
            imm=fault_va + 6 if name == "FETCH_FAULT" else fault_va,
            csr_imm=0x15,
        )
        await iface.step()
        assert iface.read_fu_complete() == {
            "valid": True,
            "tag": tag,
            "value": value,
            "exception": cause != 0,
            "exc_cause": cause,
            "fp_flags": 0,
        }, name
        assert not iface.read_busy(), name
    iface.clear_issue()


# ============================================================================
# RV64 vectors: ops and operand patterns that exist or matter only at
# XLEN=64.
# ============================================================================
async def _check_op(
    dut: Any,
    op_name: str,
    src1: int,
    src2: int,
    expected: int,
    imm: int | None = None,
) -> None:
    """Drive one op through the shim and compare against the model value."""
    iface = await setup(dut)
    if imm is not None:
        iface.drive_issue(
            valid=True,
            rob_tag=7,
            op=_op(op_name),
            src1_value=src1,
            src2_value=src2,
            imm=imm,
            use_imm=True,
        )
    else:
        iface.drive_issue(
            valid=True,
            rob_tag=7,
            op=_op(op_name),
            src1_value=src1,
            src2_value=src2,
        )
    await iface.step()
    result = iface.read_fu_complete()
    assert result["valid"] is True, f"{op_name}: expected valid completion"
    assert result["value"] == expected, (
        f"{op_name}: expected 0x{expected:X}, got 0x{result['value']:X}"
    )
    iface.clear_issue()


@cocotb.test()
async def test_rv64_sll_shamt40(dut: Any) -> None:
    """64-bit SLL with shamt 40 (bit 5 of rs2 live)."""
    await _check_op(dut, "SLL", 0x1F, 40, alu_model.sll(0x1F, 40))


@cocotb.test()
async def test_rv64_srai_shamt6(dut: Any) -> None:
    """SRAI with a 6-bit immediate shamt (imm[5] set)."""
    await _check_op(
        dut,
        "SRAI",
        0x8000_0000_0000_0000,
        0,
        alu_model.sra(0x8000_0000_0000_0000, 63),
        imm=63,
    )


@cocotb.test()
async def test_rv64_addw_wrap(dut: Any) -> None:
    """ADDW wraps at 32 bits and sign-extends."""
    await _check_op(dut, "ADDW", 0x7FFF_FFFF, 1, alu_model.addw(0x7FFF_FFFF, 1))


@cocotb.test()
async def test_rv64_add_uw(dut: Any) -> None:
    """ADD.UW zero-extends rs1's low word before the 64-bit add."""
    await _check_op(
        dut,
        "ADD_UW",
        0xFFFF_FFFF_FFFF_FFFF,
        8,
        alu_model.add_uw(0xFFFF_FFFF_FFFF_FFFF, 8),
    )


@cocotb.test()
async def test_rv64_slli_uw(dut: Any) -> None:
    """SLLI.UW with a 6-bit shamt crossing bit 32."""
    await _check_op(
        dut, "SLLI_UW", 0xFFFF_FFFF, 0, alu_model.slli_uw(0xFFFF_FFFF, 33), imm=33
    )


@cocotb.test()
async def test_rv64_sh3add_uw(dut: Any) -> None:
    """SH3ADD.UW shift-add on the zero-extended word."""
    await _check_op(
        dut,
        "SH3ADD_UW",
        0x8000_0001,
        0x10,
        alu_model.sh3add_uw(0x8000_0001, 0x10),
    )


@cocotb.test()
async def test_rv64_rorw(dut: Any) -> None:
    """RORW rotates the low word and sign-extends bit 31."""
    await _check_op(dut, "RORW", 1, 1, alu_model.rorw(1, 1))


@cocotb.test()
async def test_rv64_rori_shamt6(dut: Any) -> None:
    """64-bit RORI with shamt 40 (6-bit immediate)."""
    await _check_op(dut, "RORI", 0xDEAD_BEEF, 0, alu_model.ror(0xDEAD_BEEF, 40), imm=40)


@cocotb.test()
async def test_rv64_bexti_bit40(dut: Any) -> None:
    """BEXTI with a 6-bit index reaching the high word."""
    await _check_op(dut, "BEXTI", 1 << 40, 0, alu_model.bext(1 << 40, 40), imm=40)


@cocotb.test()
async def test_rv64_clzw(dut: Any) -> None:
    """CLZW counts within the low word only."""
    await _check_op(
        dut, "CLZW", 0xFFFF_FFFF_0000_0001, 0, alu_model.clzw(0xFFFF_FFFF_0000_0001)
    )


@cocotb.test()
async def test_rv64_cpop64(dut: Any) -> None:
    """CPOP counts all 64 bits."""
    await _check_op(
        dut, "CPOP", 0xF0F0_F0F0_F0F0_F0F0, 0, alu_model.cpop(0xF0F0_F0F0_F0F0_F0F0)
    )


@cocotb.test()
async def test_rv64_packw(dut: Any) -> None:
    """PACKW: pack the low halfwords into a sext32 word (zext.h when rs2=0)."""
    await _check_op(dut, "PACKW", 0x8000, 0xBEEF, alu_model.packw(0x8000, 0xBEEF))


async def _sweep_shift_rotate_amounts(dut: Any, *, word: bool) -> None:
    """Exercise shared-barrel modes without relying on opcode/use_imm agreement."""
    iface = await setup(dut)
    if word:
        operations = (
            ("SLLW", alu_model.sllw, False),
            ("SLLIW", alu_model.sllw, True),
            ("SRLW", alu_model.srlw, False),
            ("SRLIW", alu_model.srlw, True),
            ("SRAW", alu_model.sraw, False),
            ("SRAIW", alu_model.sraw, True),
            ("ROLW", alu_model.rolw, False),
            ("RORW", alu_model.rorw, False),
            ("RORIW", alu_model.rorw, True),
        )
    else:
        operations = (
            ("SLL", alu_model.sll, False),
            ("SLLI", alu_model.sll, True),
            ("SRL", alu_model.srl, False),
            ("SRLI", alu_model.srl, True),
            ("SRA", alu_model.sra, False),
            ("SRAI", alu_model.sra, True),
            ("ROL", alu_model.rol, False),
            ("ROR", alu_model.ror, False),
            ("RORI", alu_model.ror, True),
        )
    # A full one-hot basis checks every source-bit connection through each
    # shift/rotate amount; the mixed patterns also exercise signed fill.
    operands = (
        0,
        MASK_XLEN,
        0x8000_0000_0000_0000,
        0x0000_0000_8000_0001,
        0xFFFF_FFFF_7FFF_FFFF,
        0x0123_4567_89AB_CDEF,
    ) + tuple(1 << bit for bit in range(64))
    case_index = 0
    # Each op takes every six-bit amount from its own source (rs2 or the
    # immediate) while the other source holds the complement; W forms must
    # ignore bit 5.
    for amount in range(64):
        for operand in operands:
            for op_name, model, immediate in operations:
                expected = model(operand, amount)
                for use_imm in (False, True):
                    tag = case_index & 0x1F
                    case_index += 1
                    iface.drive_issue(
                        valid=True,
                        rob_tag=tag,
                        op=_op(op_name),
                        src1_value=operand,
                        src2_value=0xDEAD_BEEF_0000_0000
                        | ((amount ^ 63) if immediate else amount),
                        imm=0x12340 | (amount if immediate else (amount ^ 63)),
                        use_imm=use_imm,
                    )
                    await iface.step()
                    result = iface.read_fu_complete()
                    context = (
                        f"{op_name} a={operand:#018x} amount={amount} use_imm={use_imm}"
                    )
                    assert result["valid"] is True, context
                    assert result["tag"] == tag, context
                    assert result["exception"] is False, context
                    assert result["value"] == expected, (
                        f"{context}: got {result['value']:#018x}, "
                        f"expected {expected:#018x}"
                    )
                    assert iface.read_busy() is False, context
    iface.clear_issue()


@cocotb.test()
async def test_full_shift_rotate_amount_sweep(dut: Any) -> None:
    """Full-width shifts/rotates preserve all amounts and mode transitions."""
    await _sweep_shift_rotate_amounts(dut, word=False)


@cocotb.test()
async def test_word_shift_rotate_amount_sweep(dut: Any) -> None:
    """Word shifts/rotates ignore amount bit 5 and sign-extend bit 31."""
    await _sweep_shift_rotate_amounts(dut, word=True)


# ============================================================================
# Zbkx: each nibble (XPERM4) or byte (XPERM8) of rs2 selects the element of rs1
# at that index, and an index past the last element gives zero.
# ============================================================================
async def _issue_and_check(
    iface: IntAluShimInterface,
    op_name: str,
    src1: int,
    src2: int,
    expected: int,
    rob_tag: int,
) -> None:
    """Issue one register-register op and compare its completion."""
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op(op_name),
        src1_value=src1,
        src2_value=src2,
    )
    await iface.step()
    result = iface.read_fu_complete()
    context = f"{op_name} rs1={src1:#018x} rs2={src2:#018x}"
    assert result["valid"] is True, context
    assert result["tag"] == rob_tag, context
    assert result["value"] == expected, (
        f"{context}: got {result['value']:#018x}, expected {expected:#018x}"
    )


@cocotb.test()
async def test_xperm_known_answers(dut: Any) -> None:
    """XPERM4/XPERM8 identity, reversal, broadcast and out-of-range vectors."""
    iface = await setup(dut)
    a = 0x0123_4567_89AB_CDEF
    cases = (
        ("XPERM4", a, 0xFEDC_BA98_7654_3210, a),
        ("XPERM4", a, a, 0xFEDC_BA98_7654_3210),
        ("XPERM4", a, 0, MASK_XLEN),
        ("XPERM4", a, 0x1111_1111_1111_1111, 0xEEEE_EEEE_EEEE_EEEE),
        ("XPERM4", a, MASK_XLEN, 0),
        ("XPERM8", a, 0x0706_0504_0302_0100, a),
        ("XPERM8", a, 0x0001_0203_0405_0607, 0xEFCD_AB89_6745_2301),
        ("XPERM8", a, 0, 0xEFEF_EFEF_EFEF_EFEF),
        ("XPERM8", a, 0x0808_0808_0808_0808, 0),
        ("XPERM8", a, MASK_XLEN, 0),
        ("XPERM8", a, 0x8007_4006_2005_1004, 0x0001_0023_0045_0067),
        ("XPERM8", a, a, 0xCD00_0000_0000_0000),
    )
    for tag, (op_name, src1, src2, expected) in enumerate(cases):
        await _issue_and_check(iface, op_name, src1, src2, expected, tag)
    iface.clear_issue()


@cocotb.test()
async def test_xperm_every_index_at_every_position(dut: Any) -> None:
    """Each output element takes each index value while the others stay put."""
    iface = await setup(dut)
    operands = (0x0123_4567_89AB_CDEF, 0xFEDC_BA98_7654_3210)
    case = 0
    for op_name, width, identity in (
        ("XPERM4", 4, 0xFEDC_BA98_7654_3210),
        ("XPERM8", 8, 0x0706_0504_0302_0100),
    ):
        mask = (1 << width) - 1
        for position in range(64 // width):
            keep = MASK_XLEN ^ (mask << (position * width))
            for index in range(1 << width):
                src2 = (identity & keep) | (index << (position * width))
                for src1 in operands:
                    element = 0
                    if index < 64 // width:
                        element = (src1 >> (index * width)) & mask
                    expected = (src1 & keep) | (element << (position * width))
                    await _issue_and_check(
                        iface, op_name, src1, src2, expected, case & 0x1F
                    )
                    case += 1
    iface.clear_issue()


@cocotb.test()
async def test_xperm_random_with_neighbors(dut: Any) -> None:
    """Random XPERM4/XPERM8 interleaved with ops that share the ALU merges."""
    iface = await setup(dut)
    models = {
        "XPERM4": alu_model.xperm4,
        "XPERM8": alu_model.xperm8,
        "ORC_B": lambda a, b: alu_model.orc_b(a),
        "REV8": lambda a, b: alu_model.rev8(a),
        "XOR": alu_model.xor,
        "ADD": alu_model.add,
    }
    # The permutations come up twice as often as each neighbor.
    names = (*models, "XPERM4", "XPERM8")
    for case in range(1500):
        op_name = random.choice(names)
        src1 = random.getrandbits(64)
        # Half the XPERM8 index bytes are in range.
        src2 = random.getrandbits(64)
        if op_name == "XPERM8":
            for byte in range(8):
                if random.getrandbits(1):
                    src2 &= MASK_XLEN ^ (0xF8 << (byte * 8))
        expected = models[op_name](src1, src2)
        await _issue_and_check(iface, op_name, src1, src2, expected, case & 0x1F)
    iface.clear_issue()


# ============================================================================
# RVY: capability address arithmetic
# ============================================================================
if RVY:
    _cap = rvy_cap_model

    async def _alu(
        iface: IntAluShimInterface,
        name: str,
        src1: int,
        src2: int = 0,
        imm: int | None = None,
    ) -> int:
        """Issue one operation and return its whole result."""

        def drive(valid: bool) -> None:
            iface.drive_issue(
                valid=valid,
                rob_tag=7,
                op=_op(name),
                src1_value=src1,
                src2_value=src2,
                imm=imm or 0,
                use_imm=imm is not None,
            )

        if name.startswith(("YADD", "YSH")):
            drive(False)
            await iface.step()
            assert not iface.read_fu_complete()["valid"]
        drive(True)
        await Timer(1, unit="ps")
        result = iface.read_fu_complete()
        await iface.step()
        iface.clear_issue()
        assert result["valid"] is True and result["tag"] == 7
        assert result["exception"] is False
        return int(result["value"])

    def _moved(cap: int, new_addr: int) -> int:
        """Return the reference result of moving cap's address to new_addr."""
        addr, meta = _cap.addr_of(cap), _cap.meta_of(cap)
        sealed = bool((meta >> _cap.CT_BIT) & 1)
        tag = (
            _cap.tag_of(cap) and not sealed and _cap.representable(addr, new_addr, meta)
        )
        return _cap.pack(new_addr, meta, tag)

    @cocotb.test()
    async def test_rvy_address_arithmetic(dut: Any) -> None:
        """Every address form moves the address and applies the tag rule."""
        iface = await setup(dut)
        rng = random.Random(cocotb.RANDOM_SEED)
        root = _cap.pack(0x8000_0000)
        # A small object with exponent-0 bounds built directly: EF = 1,
        # B = 0x0100 and T = 0x1000, whose top two bits the decode restores.
        b_field, t_field = 0x0100, 0x1000
        small_meta = (
            (_cap.ROOT_META & ~0x7FF_FFFF)
            | (1 << 26)
            | (((t_field >> 3) & 0x1FF) << 17)
            | ((t_field & 7) << 14)
            | ((b_field >> 3) << 3)
            | (b_field & 7)
        )
        small = _cap.pack(0x8000_0100, small_meta)
        d = _cap.decode(0x8000_0100, small_meta)
        assert (d.base, d.top, d.malformed) == (0x8000_0100, 0x8000_1000, False)
        sealed = _cap.pack(0x8000_0100, small_meta | (1 << _cap.CT_BIT))
        untagged = small ^ (1 << 128)
        malformed = _cap.pack(0x8000_0100, small_meta | (1 << 30))
        integer = 0x1234_5678_9ABC_DEF0

        for cap in (root, small, sealed, untagged, malformed, integer):
            addr = _cap.addr_of(cap)
            # YMV copies every bit, sealed or not.
            assert await _alu(iface, "YMV", cap, integer) == cap
            deltas = [
                0,
                1,
                0xFFF,
                0x1000,
                0x3000,
                -1,
                -0x101,
                1 << 20,
                1 << 40,
                -(1 << 62),
            ]
            deltas += [rng.getrandbits(64) for _ in range(4)]
            for delta in deltas:
                want = _moved(cap, (addr + delta) & MASK_XLEN)
                got = await _alu(iface, "YADD", cap, delta & MASK_XLEN)
                assert got == want, f"YADD {cap:#x} + {delta:#x}: {got:#x} != {want:#x}"
                got = await _alu(iface, "YADDRW", cap, (addr + delta) & MASK_XLEN)
                assert got == want, f"YADDRW {cap:#x}: {got:#x} != {want:#x}"
            for imm in (0, 1, 0x7FF, -1, -0x800):
                want = _moved(cap, (addr + imm) & MASK_XLEN)
                got = await _alu(iface, "YADD", cap, 0, imm & MASK_XLEN)
                assert got == want, f"YADDI {cap:#x} {imm}: {got:#x} != {want:#x}"
            # The shifted forms take the capability from rs2 and the index,
            # which may itself be a capability, from rs1.
            for index in (0, 3, 0x1_0000_0005, small, MASK_XLEN):
                for n in (1, 2, 3, 4):
                    low = _cap.addr_of(index)
                    want = _moved(cap, (addr + (low << n)) & MASK_XLEN)
                    got = await _alu(iface, f"YSH{n}ADD", index, cap)
                    assert got == want, f"YSH{n}ADD: {got:#x} != {want:#x}"
                    want = _moved(cap, (addr + ((low & MASK32) << n)) & MASK_XLEN)
                    got = await _alu(iface, f"YSH{n}ADD_UW", index, cap)
                    assert got == want, f"YSH{n}ADD_UW: {got:#x} != {want:#x}"

    @cocotb.test()
    async def test_rvy_integer_result_drops_metadata(dut: Any) -> None:
        """An integer operation on capability operands returns a scalar."""
        iface = await setup(dut)
        cap = _cap.pack(0x8000_0000)
        assert await _alu(iface, "ADD", cap, cap) == 0x1_0000_0000
        assert await _alu(iface, "ADDI", cap, 0, 5) == 0x8000_0005
        assert await _alu(iface, "SH1ADD", cap, cap) == 0x1_8000_0000
