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

"""Dispatch unit tests."""

import os
from dataclasses import dataclass
from itertools import product
from random import Random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer
from config import RVY

from .dispatch_interface import (
    DispatchInterface,
    _INSTR_OPS,
    pack_rat_lookup,
    unpack_rs_dispatch,
    pack_instr_t,
    # Op codes
    ADD,
    SLT,
    MUL,
    LOAD,
    STORE,
    BEQ,
    JAL,
    MRET,
    WFI,
    SRET,
    DRET,
    FENCE,
    FENCE_I,
    FETCH_FAULT,
    FETCH_PAGE_FAULT,
    ECALL,
    EBREAK,
    ILLEGAL,
    SFENCE_VMA,
    ADDI,
    AUIPC,
    JALR,
    FADD_S,
    LOAD_FP,
    STORE_FP,
    FMUL_S,
    FDIV_S,
    FMADD_S,
    FSQRT_S,
    ADDW,
    ADDIW,
    MULW,
    LR,
    SC,
    AMOADD,
    FCVT_S_W,
    FMV_D_X,
    ANDI,
    CSR_REG,
    CSR_IMM,
    RS_INT,
    RS_MUL,
    RS_MEM,
    RS_FP,
    RS_NONE,
    MEM_SIZE_BYTE,
    MEM_SIZE_HALF,
    MEM_SIZE_WORD,
    MEM_SIZE_DOUBLE,
    FLI_S,
)

# Major opcodes (instruction bits [6:0]), values from opc_e in riscv_pkg.
# OPC_OP is the R-type integer form, OPC_OP_IMM the I-type immediate form.
OPC_OP = 0b0110011
OPC_OP_IMM = 0b0010011
OPC_OP_32 = 0b0111011
OPC_OP_IMM_32 = 0b0011011
OPC_AMO = 0b0101111
OPC_LOAD = 0b0000011
OPC_STORE = 0b0100011
OPC_BRANCH = 0b1100011
OPC_JAL = 0b1101111
OPC_JALR = 0b1100111
OPC_OP_FP = 0b1010011
OPC_LOAD_FP = 0b0000111
OPC_STORE_FP = 0b0100111


async def _setup(dut: Any) -> DispatchInterface:
    """Create clock, instantiate interface, and reset."""
    Clock(dut.i_clk, 10, unit="ns").start()
    dut_if = DispatchInterface(dut)
    expected_mode = int(os.environ.get("FROST_DISPATCH_RAW_INT_RF_VALUES", "0"))
    assert dut_if.raw_int_rf_values == expected_mode, "Wrong RAW_INT_RF_VALUES mode"
    await dut_if.reset_dut(cycles=5)
    # Default to accepting both slots with tags 0 and 1 and a checkpoint.
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=0, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=1, full=0)
    dut_if.drive_checkpoint(available=True, alloc_id=0)
    return dut_if


def _make_instr(
    dest_reg: int = 0,
    opcode: int = OPC_OP,
    funct3: int = 0,
    funct7: int = 0,
    source_reg_1: int = 0,
    source_reg_2: int = 0,
) -> int:
    """Pack an instruction word from individual fields."""
    return pack_instr_t(
        funct7=funct7,
        source_reg_2=source_reg_2,
        source_reg_1=source_reg_1,
        funct3=funct3,
        dest_reg=dest_reg,
        opcode=opcode,
    )


# =============================================================================
# Stall Tests
# =============================================================================


@cocotb.test()
async def test_stall_when_rob_full(dut: Any) -> None:
    """ROB full should stall dispatch and prevent alloc_valid."""
    dut_if = await _setup(dut)

    dut_if.set_rob_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()

    assert dut_if.stall, "Expected stall when ROB is full"
    req = dut_if.read_rob_alloc_req()
    assert req["alloc_valid"] == 0, "alloc_valid should be 0 when stalled"


@cocotb.test()
async def test_stall_when_rs_full(dut: Any) -> None:
    """Each RS type full should stall when that RS is targeted."""
    dut_if = await _setup(dut)

    # INT RS full + ADD (routes to INT RS)
    dut_if.set_int_rs_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when INT RS is full for ADD"

    # Clear and try MUL RS
    dut_if.set_int_rs_full(False)
    dut_if.set_mul_rs_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=MUL,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when MUL RS is full for MUL"

    # Clear and try MEM RS
    dut_if.set_mul_rs_full(False)
    dut_if.set_mem_rs_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b010),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when MEM RS is full for LW"

    # Alternate full and available while the same FP + integer pair waits.
    # Both slots and both queue strobes must agree on every edge.
    dut_if.set_mem_rs_full(False)
    dut_if.drive_instruction(
        instruction_operation=FADD_S,
        instruction=_make_instr(dest_reg=9, opcode=OPC_OP_FP),
    )
    dut_if.drive_instruction_2(
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=10, opcode=OPC_OP),
    )
    for blocked in (True, False, True):
        dut.i_fp_rs_full.value = (1 << len(dut.i_fp_rs_full)) - 1 if blocked else 0
        await dut_if.step()
        fire = int(not blocked)
        assert dut_if.stall == blocked
        assert dut_if.read_rob_alloc_req()["alloc_valid"] == fire
        assert dut_if.read_rob_alloc_req_2()["alloc_valid"] == fire
        assert dut_if.read_int_rs_dispatch_2()["valid"] == fire
        assert int(dut.o_rename_fire.value) == fire
        for strobes in (
            dut.o_queue_pop,
            dut.o_dir_fire,
            dut.o_ras_fire,
            dut.o_vector_fire,
        ):
            assert int(strobes.value) == 3 * fire


@cocotb.test()
async def test_stall_when_lq_full(dut: Any) -> None:
    """Load instruction + LQ full should stall."""
    dut_if = await _setup(dut)

    dut_if.set_lq_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b010),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when LQ is full for load"


@cocotb.test()
async def test_illegal_memory_ops_take_no_queue_entry(dut: Any) -> None:
    """An illegal or fetch-faulting memory op dispatches with the LQ and SQ full.

    It routes to INT_RS and never takes a queue entry, so it must not wait for
    one. A legal load still waits.
    """
    dut_if = await _setup(dut)
    dut_if.set_lq_full(True)
    dut_if.set_sq_full(True)
    for name, operation, flag in (
        ("FS=Off flw", LOAD_FP, "is_illegal_instruction"),
        ("illegal lw", LOAD, "is_illegal_instruction"),
        ("faulting sc.d", SC, "is_fetch_fault"),
        ("faulting amoadd.d", AMOADD, "is_fetch_fault"),
    ):
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=operation,
            instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b010),
            **{flag: 1},
        )
        await dut_if.step()
        assert not dut_if.stall, f"{name} waited for a full load or store queue"
        assert dut_if.read_rs_dispatch()["rs_type"] == RS_INT, name

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b010),
    )
    await dut_if.step()
    assert dut_if.stall, "a legal load must wait for a full load queue"


@cocotb.test()
async def id_fault_priority(dut: Any) -> None:
    """Fetch faults override illegal bytes, ECALL, EBREAK and allocation-time completion."""
    dut_if = await _setup(dut)
    dut_if.set_lq_full(True)
    dut_if.set_sq_full(True)
    dut_if.drive_checkpoint(available=False)
    dut_if.drive_int_src1(renamed=1, tag=6)
    dut_if.drive_int_src2(renamed=1, tag=7)
    dut_if.drive_int_src1_2(renamed=1, tag=6)
    dut_if.drive_int_source(2, 2, renamed=1, tag=7)

    pc = 0x1FFE
    # Without a fetch fault, FS Off makes FLW an illegal instruction.
    # An invalid ID image must not allocate even with both fault bits set.
    flw = 0x0080_A287
    for valid in (False, True):
        dut_if.drive_instruction(
            valid=valid,
            is_real=valid,
            instruction_operation=LOAD_FP,
            instruction=flw,
            insn_bits=flw,
            is_illegal_instruction=1,
            is_fetch_fault=not valid,
            program_counter=pc,
        )
        await dut_if.step()
        assert dut_if.read_rob_alloc_req()["alloc_valid"] == valid
        rs = dut_if.read_int_rs_dispatch()
        assert rs["valid"] == valid
        if valid:
            assert rs["op"] == ILLEGAL

    # ECALL and EBREAK have identical low halfwords. A fault on the
    # second parcel must win even when the other bytes form a valid trap.
    traps = ((ECALL, 0x0000_0073), (EBREAK, 0x0010_0073))
    for op, word in traps:
        for illegal in (False, True):
            dut_if.drive_instruction(
                instruction_operation=op,
                instruction=word,
                insn_bits=word,
                program_counter=pc,
                is_illegal_instruction=illegal,
            )
            await dut_if.step()
            rs = dut_if.read_int_rs_dispatch()
            assert rs["valid"] and rs["op"] == (ILLEGAL if illegal else op)

    cases = (
        *traps,
        (JAL, 0x0400_00EF),
        (JALR, 0x0080_82E7),
        (MRET, 0x3020_0073),
        (SRET, 0x1020_0073),
        (DRET, 0x7B20_0073),
        (WFI, 0x1050_0073),
        (FENCE, 0x0FF0_000F),
        (FENCE_I, 0x0000_100F),
        (CSR_REG, 0x3000_92F3),  # csrrw x5, mstatus, x1
        (STORE, 0x0020_B023),
        (SC, 0x1820_B2AF),
        (AMOADD, 0x0020_B2AF),
        (LOAD_FP, flw),
        (ILLEGAL, 0xFFFF_FFFF),
    )
    # IF normally defers a slot-2 fault. Exercise both dispatch ports locally
    # with a harmless older NOP whenever the marker is in the second slot.
    for slot2, illegal, page, high in product((False, True), repeat=4):
        if slot2:
            dut_if.drive_instruction(
                instruction_operation=ADDI, instruction=0x13, program_counter=pc - 4
            )
        drive = dut_if.drive_instruction_2 if slot2 else dut_if.drive_instruction
        xtval = pc + 2 if high else pc
        for op, word in cases:
            case = (hex(word), slot2, illegal, page, high)
            drive(
                instruction_operation=op,
                instruction=word,
                insn_bits=word,
                rs1_addr=(word >> 15) & 31,
                rs2_addr=(word >> 20) & 31,
                program_counter=pc,
                pc_relative_precomputed=xtval,
                link_address=pc + 4,
                jal_target_precomputed=pc + 64,
                is_fetch_fault=1,
                is_fetch_fault_page=page,
                is_illegal_instruction=illegal,
                # Also challenge the ROB masks directly. ID normally clears
                # the two fence qualifiers in its neutral operand class.
                is_fence=op == FENCE and not illegal,
                is_fence_i=op == FENCE_I and not illegal,
            )
            await dut_if.step()
            assert not dut_if.stall, case
            req = (
                dut_if.read_rob_alloc_req_2() if slot2 else dut_if.read_rob_alloc_req()
            )
            assert req["alloc_valid"] and req["pc"] == pc, case
            assert req["rs_type"] == RS_INT and not req["dest_valid"], case
            for flag in (
                "is_jal",
                "is_jalr",
                "is_fence",
                "is_fence_i",
                "is_wfi",
                "is_mret",
            ):
                assert not req[flag], (case, flag)
            rs = (
                dut_if.read_int_rs_dispatch_2()
                if slot2
                else dut_if.read_int_rs_dispatch()
            )
            assert rs["valid"] and rs["rs_type"] == RS_INT, case
            assert rs["op"] == (FETCH_PAGE_FAULT if page else FETCH_FAULT), case
            assert rs["imm"] == xtval and not rs["use_imm"], case
            assert rs["src1_ready"] and rs["src2_ready"] and rs["src3_ready"], case
            assert not rs["mem_needs_lq"] and not rs["mem_needs_sq"], case
            mem = (
                dut_if.read_mem_rs_dispatch_2()
                if slot2
                else unpack_rs_dispatch(int(dut.o_mem_rs_dispatch.value))
            )
            assert not mem["valid"], case
            assert not dut_if.rat_alloc_valid and not dut_if.rat_alloc_valid_2, case
            assert not rs["has_checkpoint"] and not dut_if.checkpoint_save, case
            assert not dut_if.checkpoint_save_for_slot2, case
            assert not dut_if.rob_checkpoint_valid, case


@cocotb.test()
async def test_stall_when_sq_full(dut: Any) -> None:
    """Store instruction + SQ full should stall."""
    dut_if = await _setup(dut)

    dut_if.set_sq_full(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=STORE,
        instruction=_make_instr(opcode=OPC_STORE, funct3=0b010),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when SQ is full for store"


@cocotb.test()
async def test_stall_when_no_checkpoint(dut: Any) -> None:
    """Branch with no checkpoint available should stall."""
    dut_if = await _setup(dut)

    dut_if.drive_checkpoint(available=False, alloc_id=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        instruction=_make_instr(opcode=OPC_BRANCH),
    )
    await dut_if.step()
    assert dut_if.stall, "Expected stall when no checkpoint for branch"


@cocotb.test()
async def test_no_stall_when_invalid(dut: Any) -> None:
    """Invalid instruction should not stall even if resources are full."""
    dut_if = await _setup(dut)

    dut_if.set_rob_full(True)
    dut_if.set_int_rs_full(True)
    dut_if.drive_instruction(
        valid=False,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()
    assert not dut_if.stall, "Invalid instruction should not stall"


# =============================================================================
# RS Routing Tests
# =============================================================================


@cocotb.test()
async def test_add_dispatches_to_int_rs(dut: Any) -> None:
    """ADD instruction should route to INT_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1, "RS dispatch should be valid"
    assert rs["rs_type"] == RS_INT, f"Expected RS_INT, got {rs['rs_type']}"


@cocotb.test()
async def test_mul_dispatches_to_mul_rs(dut: Any) -> None:
    """MUL instruction should route to MUL_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=MUL,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_MUL, f"Expected RS_MUL, got {rs['rs_type']}"


@cocotb.test()
async def test_load_dispatches_to_mem_rs(dut: Any) -> None:
    """LW instruction should route to MEM_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b010),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_MEM, f"Expected RS_MEM, got {rs['rs_type']}"


@cocotb.test()
async def test_fadd_dispatches_to_fp_rs(dut: Any) -> None:
    """FADD_S instruction should route to FP_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FADD_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_FP, f"Expected RS_FP, got {rs['rs_type']}"


@cocotb.test()
async def test_fmul_dispatches_to_fp_rs(dut: Any) -> None:
    """FMUL_S instruction should route to FP_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FMUL_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_FP, f"Expected RS_FP, got {rs['rs_type']}"


@cocotb.test()
async def test_fdiv_dispatches_to_fp_rs(dut: Any) -> None:
    """FDIV_S instruction should route to FP_RS."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FDIV_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_FP, f"Expected RS_FP, got {rs['rs_type']}"


@cocotb.test()
async def test_fp_rs_packet_carries_fma_source3(dut: Any) -> None:
    """FP_RS takes all three FMA sources and leaves an unused source ready.

    FMADD_S reads FP rs1, rs2, and rs3; FSQRT_S reads only rs1, so its
    sources 2 and 3 must dispatch ready whatever the RAT reports for them.
    Check the registered repair requests alongside each accepted packet.
    """
    dut_if = await _setup(dut)

    dut_if.drive_fp_src(1, renamed=0, value=0x1111)
    dut_if.drive_fp_src(2, renamed=1, tag=5)
    dut_if.drive_fp_src(3, renamed=1, tag=9, value=0x3333)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FMADD_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    fp = dut_if.read_fp_rs_dispatch()
    assert fp["valid"] == 1
    assert fp["rs_type"] == RS_FP, f"Expected RS_FP, got {fp['rs_type']}"
    assert (fp["src1_ready"], fp["src1_value"]) == (1, 0x1111)
    assert (fp["src2_ready"], fp["src2_tag"]) == (0, 5)
    assert (fp["src3_ready"], fp["src3_tag"]) == (0, 9)
    assert int(dut.o_bypass_valid_1.value) == 0
    assert int(dut.o_bypass_valid_2.value) == 1
    assert int(dut.o_bypass_tag_2.value) == 5
    assert int(dut.o_bypass_valid_3.value) == 1
    assert int(dut.o_bypass_tag_3.value) == 9

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FSQRT_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=4, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    fp = dut_if.read_fp_rs_dispatch()
    assert fp["valid"] == 1
    assert (fp["src1_ready"], fp["src1_value"]) == (1, 0x1111)
    assert fp["src2_ready"] == 1, "FSQRT_S source 2 must dispatch ready"
    assert fp["src3_ready"] == 1, "FSQRT_S source 3 must dispatch ready"
    assert int(dut.o_bypass_valid_1.value) == 0
    assert int(dut.o_bypass_valid_2.value) == 0
    assert int(dut.o_bypass_valid_3.value) == 0

    # A renamed first operand on the same unary op needs only channel 1.
    dut_if.drive_fp_src(1, renamed=1, tag=17)
    await dut_if.step()
    fp = dut_if.read_fp_rs_dispatch()
    assert fp["valid"] and (fp["src1_ready"], fp["src1_tag"]) == (0, 17)
    assert int(dut.o_bypass_valid_1.value) == 1
    assert int(dut.o_bypass_tag_1.value) == 17
    assert int(dut.o_bypass_valid_2.value) == 0
    assert int(dut.o_bypass_valid_3.value) == 0


@cocotb.test()
async def test_wfi_no_rs_dispatch(dut: Any) -> None:
    """WFI dispatches to ROB only (RS_NONE), RS dispatch valid=0."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=WFI,
        is_wfi=1,
        instruction=_make_instr(opcode=0b1110011),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 0, "WFI should not dispatch to RS (RS_NONE)"
    req = dut_if.read_rob_alloc_req()
    assert req["alloc_valid"] == 1, "WFI should still allocate ROB entry"
    assert req["is_wfi"] == 1


@cocotb.test()
async def test_privileged_auto_predecode_routes(dut: Any) -> None:
    """The packet helper mirrors ID routing for xRET and SFENCE.VMA."""
    dut_if = await _setup(dut)

    for operation, subtype_field in ((SRET, "is_sret"), (DRET, "is_dret")):
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=operation,
            instruction=_make_instr(opcode=0b1110011),
        )
        await dut_if.step()

        req = dut_if.read_rob_alloc_req()
        assert req["alloc_valid"] == 1
        assert req["rs_type"] == RS_NONE
        assert req["is_mret"] == 1
        assert req[subtype_field] == 1
        assert dut_if.read_rs_dispatch()["valid"] == 0

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=SFENCE_VMA,
        instruction=_make_instr(opcode=0b1110011),
    )
    await dut_if.step()

    req = dut_if.read_rob_alloc_req()
    assert req["alloc_valid"] == 1
    assert req["rs_type"] == RS_MEM
    assert req["is_fence_i"] == 1
    assert req["is_sfence_vma"] == 1
    rs = dut_if.read_rs_dispatch()
    assert rs["valid"] == 1
    assert rs["rs_type"] == RS_MEM
    assert rs["mem_needs_lq"] == 0
    assert rs["mem_needs_sq"] == 0


@cocotb.test()
async def test_sfence_vma_carries_operands_and_register_flags(dut: Any) -> None:
    """SFENCE.VMA waits for rs1/rs2 and flags which of them is not x0.

    The immediate carries the flags the ROB needs to pick the flush form:
    bit 0 is set when rs1 is a register other than x0 (a page is named), bit 1
    when rs2 is one (an ASID is named).
    """
    dut_if = await _setup(dut)
    page, asid = 0x0000_0040_0000_3000, 0x2A5
    for rs1, rs2 in ((0, 0), (5, 0), (0, 6), (5, 6)):
        dut_if.drive_int_src1(value=page if rs1 else 0)
        dut_if.drive_int_src2(value=asid if rs2 else 0)
        dut_if.drive_instruction(
            valid=True,
            rs1_addr=rs1,
            rs2_addr=rs2,
            instruction_operation=SFENCE_VMA,
            instruction=_make_instr(
                opcode=0b1110011, source_reg_1=rs1, source_reg_2=rs2
            ),
        )
        await dut_if.step()
        rs = dut_if.read_rs_dispatch()
        assert rs["valid"] == 1 and rs["rs_type"] == RS_MEM
        assert rs["imm"] == (int(rs2 != 0) << 1) | int(rs1 != 0), (rs1, rs2)
        assert rs["src1_ready"] == 1 and rs["src2_ready"] == 1
        assert rs["src1_value"] == (page if rs1 else 0)
        assert rs["src2_value"] == (asid if rs2 else 0)


# =============================================================================
# Source Operand Resolution Tests
# =============================================================================


@dataclass(frozen=True)
class _IntRead:
    reg: int
    rat_value: int
    rf_value: int
    older_tag: int | None

    def value(self, raw: bool) -> int:
        """Return the port value selected by the configuration."""
        return self.rf_value if raw else self.rat_value


_INT_PORTS = ((1, 1), (1, 2), (2, 1), (2, 2))
_INT_REPAIR_CHANNELS = (1, 2, 4, 5)
_INT_SOURCE_OPS = {
    ADD: ("int", OPC_OP, 0, 0),
    MUL: ("mul", OPC_OP, 0, 1),
    STORE: ("mem", OPC_STORE, 0b011, 0),
    FMV_D_X: ("fp", OPC_OP_FP, 0, 0b1111001),
}


def _int_reads(
    addresses: tuple[int, ...], producers: dict[int, int], rng: Random | None = None
) -> tuple[_IntRead, ...]:
    reads = []
    for port, address in enumerate(addresses, 1):
        rat_bits = rng.getrandbits(56) if rng else 0x51
        rf_bits = rng.getrandbits(56) if rng else 0xA2
        port_bits = port << 56
        reads.append(
            _IntRead(
                address,
                (0x5000_0000_0000_0000 | port_bits | rat_bits) if address else 0,
                0xA000_0000_0000_0000 | port_bits | rf_bits,
                producers.get(address),
            )
        )
    return tuple(reads)


async def _check_int_reads(
    dut_if: DispatchInterface,
    label: str,
    reads: tuple[_IntRead, ...],
    stations: tuple[str, str],
    first_write: tuple[int, int],
    *,
    copy_base: bool = False,
    slot2_issues: bool = True,
    unused_ports: tuple[tuple[int, int], ...] = (),
) -> int:
    """Check the read muxes, split packets and registered repair requests."""
    dut = dut_if.dut
    raw = dut_if.raw_int_rf_values
    for (slot, operand), read in zip(_INT_PORTS, reads, strict=True):
        dut_if.drive_int_source(
            slot,
            operand,
            read.older_tag is not None,
            read.older_tag or 0,
            read.rat_value,
            rf_value=read.rf_value,
        )
    # Probe the combinational paths with distinct data. At an active clock
    # edge the split packets' assertions require the core's shared RF data.
    await Timer(1, unit="ns")

    first_rd, first_tag = first_write
    # A normal read in slot 2 sees slot 1's rename. The paired load reads the
    # old mapping of the copy's source, at the same point as slot 1.
    writes_before_slot: tuple[dict[int, int], dict[int, int]] = (
        {},
        {first_rd: first_tag} if first_rd else {},
    )
    origins = (0, 1, 0, 3) if copy_base else (0, 1, 2, 3)

    split_packets = tuple(
        unpack_rs_dispatch(int(getattr(dut, f"o_{station}_rs_dispatch{suffix}").value))
        for station, suffix in zip(stations, ("", "_2"), strict=True)
    )
    combined = dut_if.read_rs_dispatch()
    repairs = []
    for (slot, operand), origin in zip(_INT_PORTS, origins, strict=True):
        source = reads[origin]
        read_slot, _ = _INT_PORTS[origin]
        recent_tag = writes_before_slot[read_slot - 1].get(source.reg)
        producer = source.older_tag if recent_tag is None else recent_tag
        read_value = source.value(raw)
        read_ok = recent_tag is None and (not raw or source.reg != 0)
        context = f"{label}: RAW_INT_RF_VALUES={int(raw)}, slot {slot} rs{operand}"
        suffix = "" if slot == 1 else "_2"
        read_name = f"int_src{operand}{suffix}_read"
        actual = int(getattr(dut, read_name).value)
        assert actual == read_value, (
            f"{context} {read_name}: got {actual:#018x}, expected {read_value:#018x}"
        )
        actual_ok = int(getattr(dut, f"{read_name}_ok").value)
        assert actual_ok == read_ok, (
            f"{context} {read_name}_ok: got {actual_ok}, expected {int(read_ok)}"
        )

        used = (slot, operand) not in unused_ports
        issues = slot == 1 or slot2_issues
        packet = split_packets[slot - 1]
        assert packet["valid"] == issues, context
        ready = not used or producer is None
        assert packet[f"src{operand}_ready"] == ready, context
        if used and producer is not None:
            assert packet[f"src{operand}_tag"] == producer, context
        if (used and (ready or recent_tag is not None)) or (
            not used and stations[slot - 1] != "mul"
        ):
            expected = read_value if used and read_ok else 0
            actual = packet[f"src{operand}_value"]
            assert actual == expected, (
                f"{context} packet value: got {actual:#018x}, expected {expected:#018x}"
            )
        if slot == 1:
            assert combined["valid"], context
            assert combined[f"src{operand}_value"] == (
                source.rat_value if used else 0
            ), context
        repairs.append(producer if used and issues else None)

    # Model the single register file seen by both dispatch and the RAT for
    # the clocked repair checks, including different ports reading one register.
    register_values: dict[int, int] = {}
    for (slot, operand), read in zip(_INT_PORTS, reads, strict=True):
        value = register_values.setdefault(read.reg, read.value(raw)) if read.reg else 0
        dut_if.drive_int_source(
            slot, operand, read.older_tag is not None, read.older_tag or 0, value
        )
    await dut_if.step()
    checked = 0
    for channel, tag in zip(_INT_REPAIR_CHANNELS, repairs, strict=True):
        assert int(getattr(dut, f"o_bypass_valid_{channel}").value) == (
            tag is not None
        ), (
            label,
            channel,
        )
        if tag is not None:
            assert int(getattr(dut, f"o_bypass_tag_{channel}").value) == tag, (
                label,
                channel,
                tag,
            )
        checked += 1
    return checked


async def _check_int_source_pair(
    dut_if: DispatchInterface,
    label: str,
    ops: tuple[int, int],
    reads: tuple[_IntRead, ...],
    first_rd: int = 9,
) -> int:
    first_tag = 24
    dut_if.drive_rob_alloc_resp(alloc_tag=first_tag)
    dut_if.drive_rob_alloc_resp_2(alloc_tag=25)
    stations = []
    for index, (drive, rd, op) in enumerate(
        zip(
            (dut_if.drive_instruction, dut_if.drive_instruction_2),
            (first_rd, 10),
            ops,
            strict=True,
        )
    ):
        station, opcode, funct3, funct7 = _INT_SOURCE_OPS[op]
        stations.append(station)
        rs1, rs2 = (read.reg for read in reads[2 * index : 2 * index + 2])
        drive(
            rs1_addr=rs1,
            rs2_addr=rs2,
            instruction_operation=op,
            instruction=_make_instr(
                dest_reg=0 if op == STORE else rd,
                opcode=opcode,
                funct3=funct3,
                funct7=funct7,
                source_reg_1=rs1,
                source_reg_2=rs2,
            ),
        )
    return await _check_int_reads(
        dut_if,
        label,
        reads,
        (stations[0], stations[1]),
        (0 if ops[0] in (STORE, FMV_D_X) else first_rd, first_tag),
        # FP compute in slot 2 is serialized, but its operand mux still settles.
        slot2_issues=ops[1] != FMV_D_X,
        unused_ports=tuple(
            (slot, 2) for slot, op in enumerate(ops, 1) if op == FMV_D_X
        ),
    )


@cocotb.test()
async def test_directed_int_reads(dut: Any) -> None:
    """Exercise each value port, its x0 mask and its producer priority."""
    dut_if = await _setup(dut)
    checked = {}
    cases: tuple[tuple[str, int, tuple[int, ...], dict[int, int]], ...] = (
        ("independent", ADD, (1, 2, 3, 4), {}),
        ("same-bundle over ready", ADD, (1, 2, 3, 9), {}),
        ("same-bundle over renamed", ADD, (9, 2, 9, 4), {9: 7}),
        ("x0 in slot 1 rs1", ADD, (0, 2, 3, 4), {}),
        ("x0 in slot 1 rs2", ADD, (1, 0, 3, 4), {}),
        ("x0 in slot 2 rs1", ADD, (1, 2, 0, 4), {}),
        ("x0 in slot 2 rs2", ADD, (1, 2, 3, 0), {}),
        ("older producer", ADD, (1, 2, 3, 4), {1: 7, 2: 8, 3: 9, 4: 10}),
        ("multiply", MUL, (1, 2, 3, 4), {}),
        ("store", STORE, (1, 2, 3, 4), {}),
    )
    for label, op, addresses, producers in cases:
        checked[label] = await _check_int_source_pair(
            dut_if, label, (op, op), _int_reads(addresses, producers)
        )
    checked["integer to FP in slot 1"] = await _check_int_source_pair(
        dut_if, "integer to FP in slot 1", (FMV_D_X, ADD), _int_reads((1, 0, 3, 4), {})
    )
    checked["integer to FP in slot 2"] = await _check_int_source_pair(
        dut_if, "integer to FP in slot 2", (ADD, FMV_D_X), _int_reads((1, 2, 3, 0), {})
    )
    assert len(checked) == 12 and set(checked.values()) == {4}, checked
    dut._log.info(
        "RAW_INT_RF_VALUES=%d directed INT port checks: %s",
        dut_if.raw_int_rf_values,
        checked,
    )


@cocotb.test()
async def test_random_int_reads(dut: Any) -> None:
    """Check two-slot reads across repeatable mixes of registers and producers."""
    dut_if = await _setup(dut)
    seed = 0xD15A
    rng = Random(seed)
    ops = (ADD, MUL, STORE)
    checked = 0
    for cycle in range(128):
        first_rd = rng.randrange(32)
        addresses = tuple(
            rng.choice((0, first_rd, rng.randrange(1, 32))) for _ in _INT_PORTS
        )
        producers = {
            reg: rng.randrange(1, 24)
            for reg in dict.fromkeys(addresses)
            if reg and rng.getrandbits(1)
        }
        checked += await _check_int_source_pair(
            dut_if,
            f"seed {seed:#x}, bundle {cycle}",
            (rng.choice(ops), rng.choice(ops)),
            _int_reads(addresses, producers, rng),
            first_rd=first_rd,
        )
    assert checked == 512
    dut._log.info(
        "RAW_INT_RF_VALUES=%d seed %#x random INT port checks: %d",
        dut_if.raw_int_rf_values,
        seed,
        checked,
    )


@cocotb.test()
async def test_source_ready_from_regfile(dut: Any) -> None:
    """RAT not renamed -> src_ready=1, value from regfile."""
    dut_if = await _setup(dut)

    dut_if.drive_int_src1(renamed=0, tag=0, value=0xDEADBEEF)
    dut_if.drive_int_src2(renamed=0, tag=0, value=0xCAFEBABE)

    dut_if.drive_instruction(
        valid=True,
        rs1_addr=1,
        rs2_addr=2,
        instruction_operation=ADD,
        instruction=_make_instr(
            dest_reg=5, opcode=OPC_OP, source_reg_1=1, source_reg_2=2
        ),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["src1_ready"] == 1, "src1 should be ready (not renamed)"
    assert rs["src1_value"] == 0xDEADBEEF, f"src1_value mismatch: {rs['src1_value']:#x}"
    assert rs["src2_ready"] == 1, "src2 should be ready (not renamed)"
    assert rs["src2_value"] == 0xCAFEBABE, f"src2_value mismatch: {rs['src2_value']:#x}"

    reads = _int_reads((1, 2), {})
    for operand, read in enumerate(reads, 1):
        dut_if.drive_int_source(
            1, operand, value=read.rat_value, rf_value=read.rf_value
        )
    await Timer(1, unit="ns")
    split = dut_if.read_int_rs_dispatch()
    assert split["valid"] and not dut_if.read_int_rs_dispatch_2()["valid"]
    checked = 0
    for operand, read in enumerate(reads, 1):
        assert split[f"src{operand}_ready"] == 1, operand
        expected = read.value(dut_if.raw_int_rf_values)
        actual = split[f"src{operand}_value"]
        assert actual == expected, f"slot 1 rs{operand}: {actual:#x} != {expected:#x}"
        dut_if.drive_int_source(1, operand, value=read.rat_value)
        checked += 1
    await dut_if.step()
    assert checked == 2
    dut._log.info(
        "RAW_INT_RF_VALUES=%d single-slot INT port checks: %d",
        dut_if.raw_int_rf_values,
        checked,
    )


@cocotb.test()
async def test_source_not_ready_renamed(dut: Any) -> None:
    """RAT renamed -> src_ready=0, tag set."""
    dut_if = await _setup(dut)

    dut_if.drive_int_src1(renamed=1, tag=7, value=0)
    dut_if.drive_int_src2(renamed=0, tag=0, value=42)

    dut_if.drive_instruction(
        valid=True,
        rs1_addr=1,
        rs2_addr=2,
        instruction_operation=ADD,
        instruction=_make_instr(
            dest_reg=5, opcode=OPC_OP, source_reg_1=1, source_reg_2=2
        ),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["src1_ready"] == 0, "src1 should not be ready (renamed)"
    assert rs["src1_tag"] == 7, f"src1_tag mismatch: {rs['src1_tag']}"
    assert rs["src2_ready"] == 1, "src2 should be ready"


# =============================================================================
# Slot-2 Bundle Tests
# =============================================================================


@cocotb.test()
async def test_slot2_dual_int_dispatches_and_renames(dut: Any) -> None:
    """Slot 1 and slot 2 can dispatch integer ops in one cycle."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=6, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=7, full=0)
    dut_if.drive_int_src1(renamed=0, tag=0, value=0x11)
    dut_if.drive_int_src2(renamed=0, tag=0, value=0x22)
    dut_if.drive_int_src1_2(renamed=0, tag=0, value=0x33)

    dut_if.drive_instruction(
        valid=True,
        rs1_addr=1,
        rs2_addr=2,
        instruction_operation=ADD,
        program_counter=0x1000,
        instruction=_make_instr(
            dest_reg=5,
            opcode=OPC_OP,
            source_reg_1=1,
            source_reg_2=2,
        ),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=3,
        instruction_operation=ADDI,
        immediate_i_type=12,
        program_counter=0x1004,
        instruction=_make_instr(
            dest_reg=6,
            opcode=OPC_OP_IMM,
            source_reg_1=3,
        ),
    )
    await dut_if.step()

    assert not dut_if.stall, "Dual integer bundle should fire"
    req1 = dut_if.read_rob_alloc_req()
    req2 = dut_if.read_rob_alloc_req_2()
    assert req1["alloc_valid"] == 1, "Slot 1 should allocate ROB"
    assert req2["alloc_valid"] == 1, "Slot 2 should allocate ROB"
    assert req2["pc"] == 0x1004
    assert req2["dest_valid"] == 1
    assert req2["dest_reg"] == 6

    assert dut_if.rat_alloc_valid, "Slot 1 should rename x5"
    assert dut_if.rat_alloc_dest_reg == 5
    assert dut_if.rat_alloc_rob_tag == 6
    assert dut_if.rat_alloc_valid_2, "Slot 2 should rename x6"
    assert dut_if.rat_alloc_dest_reg_2 == 6
    assert dut_if.rat_alloc_rob_tag_2 == 7

    slot1_rs = dut_if.read_int_rs_dispatch()
    slot2_rs = dut_if.read_int_rs_dispatch_2()
    assert slot1_rs["valid"] == 1
    assert slot1_rs["rs_type"] == RS_INT
    assert slot1_rs["rob_tag"] == 6
    assert slot2_rs["valid"] == 1
    assert slot2_rs["rs_type"] == RS_INT
    assert slot2_rs["rob_tag"] == 7
    assert slot2_rs["use_imm"] == 1
    assert slot2_rs["imm"] == 12
    assert slot2_rs["src1_ready"] == 1
    assert slot2_rs["src1_value"] == 0x33


@cocotb.test()
async def test_slot2_raw_source_uses_slot1_rob_tag(dut: Any) -> None:
    """Slot-2 source matching slot-1 dest should use slot-1's ROB tag."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=12, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=13, full=0)
    dut_if.drive_int_src1_2(renamed=0, tag=0, value=0xCAFE)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=9, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=9,
        instruction_operation=ADDI,
        immediate_i_type=1,
        instruction=_make_instr(dest_reg=10, opcode=OPC_OP_IMM, source_reg_1=9),
    )
    await dut_if.step()

    assert not dut_if.stall
    slot2_rs = dut_if.read_int_rs_dispatch_2()
    assert slot2_rs["valid"] == 1
    assert slot2_rs["src1_ready"] == 0, "RAW source should wait on slot-1 tag"
    assert slot2_rs["src1_tag"] == 12, f"Expected tag 12, got {slot2_rs['src1_tag']}"


@cocotb.test()
async def test_pair_reads_before_writes_and_retries(dut: Any) -> None:
    """Score both RS packets and registered repair reads in program order."""
    port = await _setup(dut)
    # An older x9 is pending. Slot 1 reads it and writes x9, then slot 2
    # reads zero, one or two copies of that result and overwrites x9 again.
    # x6 names a different producer. x7 has already retired.
    older = {9: 26, 6: 27}
    values = {9: 0x91, 6: 0x61, 7: 0xA000_0000_0000_0007}
    port.drive_rob_alloc_resp(alloc_tag=31)
    port.drive_rob_alloc_resp_2(alloc_tag=0)
    port.drive_int_src1(1, older[9], values[9])
    port.drive_int_src2(1, older[6], values[6])
    port.drive_instruction(
        rs1_addr=9,
        rs2_addr=6,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=9, source_reg_1=9, source_reg_2=6),
    )
    for op, left, right in product((ADD, MUL), (9, 6, 7), (9, 6, 7)):
        port.drive_int_src1_2(int(left in older), older.get(left, 31), values[left])
        port.drive_int_source(
            2, 2, int(right in older), older.get(right, 31), values[right]
        )
        port.drive_instruction_2(
            rs1_addr=left,
            rs2_addr=right,
            instruction_operation=op,
            instruction=_make_instr(
                dest_reg=9, source_reg_1=left, source_reg_2=right, funct7=int(op == MUL)
            ),
        )
        # One free INT row blocks a pair of adds. An independently full
        # multiplier blocks the mixed pair. Neither admits a lone writer.
        for blocked in (True, False):
            port.set_int_rs_full_for_2(blocked)
            port.set_mul_rs_full(blocked and op == MUL)
            port.set_mul_rs_full_for_2(blocked and op == MUL)
            await port.step()
            assert port.stall == blocked
            assert port.rat_alloc_valid == port.rat_alloc_valid_2 == (not blocked)
            first = port.read_int_rs_dispatch()
            second = (
                port.read_mul_rs_dispatch_2()
                if op == MUL
                else port.read_int_rs_dispatch_2()
            )
            assert first["valid"] == second["valid"] == (not blocked)
            repair_ports = {
                1: (dut.o_bypass_valid_1, dut.o_bypass_tag_1),
                2: (dut.o_bypass_valid_2, dut.o_bypass_tag_2),
                4: (dut.o_bypass_valid_4, dut.o_bypass_tag_4),
                5: (dut.o_bypass_valid_5, dut.o_bypass_tag_5),
            }
            writers = older.copy()
            for packet, tag, sources, base in (
                (first, 31, (9, 6), 1),
                (second, 0, (left, right), 4),
            ):
                for n, reg in enumerate(sources, 1):
                    channel = base + n - 1
                    expected = writers.get(reg)
                    valid, repair = repair_ports[channel]
                    assert int(valid.value) == (not blocked and expected is not None)
                    if blocked:
                        continue
                    assert packet["rob_tag"] == tag
                    assert packet[f"src{n}_ready"] == (expected is None)
                    if expected is None:
                        assert packet[f"src{n}_value"] == values[reg]
                    else:
                        assert packet[f"src{n}_tag"] == int(repair.value) == expected
                writers[9] = tag
            assert not dut.o_bypass_valid_3.value and not dut.o_bypass_valid_6.value
            if not blocked:
                assert (port.rat_alloc_rob_tag, port.rat_alloc_rob_tag_2) == (31, 0)
                assert port.rat_alloc_dest_reg == port.rat_alloc_dest_reg_2 == 9


@cocotb.test()
async def test_pair_forwards_only_within_register_file(dut: Any) -> None:
    """Slot 2 waits for slot 1 only on a register of slot 1's own file."""
    port = await _setup(dut)
    # x9 and f9 each have an older pending producer. Slot 1 writes one of
    # them and slot 2 reads both numbers 9, so only the family decides.
    old_x9, old_f9 = 26, 20
    port.drive_rob_alloc_resp(alloc_tag=31)
    port.drive_rob_alloc_resp_2(alloc_tag=0)
    port.drive_int_src1_2(1, old_x9, 0)
    port.drive_int_source(2, 2, 1, old_x9)
    dut.i_fp_src2_2.value = pack_rat_lookup(1, old_f9, 0)
    for slot1_fp in (True, False):
        if slot1_fp:
            # FADD.S f9 then ADD x10, x9, x9: both reads keep x9's producer.
            port.drive_instruction(
                rs1_addr=1,
                rs2_addr=2,
                instruction_operation=FADD_S,
                instruction=_make_instr(
                    dest_reg=9, opcode=OPC_OP_FP, source_reg_1=1, source_reg_2=2
                ),
            )
            port.drive_instruction_2(
                rs1_addr=9,
                rs2_addr=9,
                instruction_operation=ADD,
                instruction=_make_instr(dest_reg=10, source_reg_1=9, source_reg_2=9),
            )
            expected = {1: old_x9, 2: old_x9}
        else:
            # ADD x9 then FSD f9, 0(x9): the base waits for slot 1, the data
            # keeps f9's producer.
            port.drive_instruction(
                rs1_addr=1,
                rs2_addr=2,
                instruction_operation=ADD,
                instruction=_make_instr(dest_reg=9, source_reg_1=1, source_reg_2=2),
            )
            port.drive_instruction_2(
                rs1_addr=9,
                rs2_addr=9,
                instruction_operation=STORE_FP,
                is_fp_store=1,
                instruction=_make_instr(
                    opcode=OPC_STORE_FP, funct3=0b011, source_reg_1=9, source_reg_2=9
                ),
            )
            expected = {1: 31, 2: old_f9}
        await port.step()
        assert not port.stall
        assert port.rat_alloc_valid and port.rat_alloc_dest_reg == 9
        assert port.rat_alloc_dest_rf == int(slot1_fp)
        packet = (
            port.read_int_rs_dispatch_2() if slot1_fp else port.read_mem_rs_dispatch_2()
        )
        assert packet["valid"] and packet["rob_tag"] == 0, (slot1_fp, packet)
        for n, channel in ((1, dut.o_bypass_tag_4), (2, dut.o_bypass_tag_5)):
            assert not packet[f"src{n}_ready"], (slot1_fp, n, packet)
            assert packet[f"src{n}_tag"] == expected[n], (slot1_fp, n, packet)
            assert int(channel.value) == expected[n], (slot1_fp, n)
        assert dut.o_bypass_valid_4.value and dut.o_bypass_valid_5.value


@cocotb.test()
async def test_copy_ld_pre_rename_base(dut: Any) -> None:
    """The LD overwrites the copy source. Both slots read its old mapping."""
    dut_if = await _setup(dut)
    dut_if.drive_instruction(
        valid=True,
        rs1_addr=9,
        instruction_operation=ADDI,
        instruction=_make_instr(dest_reg=21, opcode=OPC_OP_IMM, source_reg_1=9),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=21,
        instruction_operation=LOAD,
        instruction=_make_instr(
            dest_reg=9, opcode=OPC_LOAD, funct3=0b011, source_reg_1=21
        ),
    )
    checked = {}
    for label, copy_base, producers in (
        ("copy ready", True, {21: 6}),
        ("copy renamed", True, {9: 31, 21: 6}),
        ("copy disabled", False, {9: 31, 21: 6}),
    ):
        dut.i_copy_ld.value = int(copy_base)
        checked[label] = await _check_int_reads(
            dut_if,
            label,
            _int_reads((9, 0, 21, 0), producers),
            ("int", "mem"),
            (21, 0),
            copy_base=copy_base,
            unused_ports=((1, 2), (2, 2)),
        )
        assert dut_if.rat_alloc_dest_reg == 21 and dut_if.rat_alloc_dest_reg_2 == 9
    assert len(checked) == 3 and set(checked.values()) == {4}, checked
    dut._log.info(
        "RAW_INT_RF_VALUES=%d copy/load INT port checks: %s",
        dut_if.raw_int_rf_values,
        checked,
    )


@cocotb.test()
async def test_steered_ld_reads_move_source(dut: Any) -> None:
    """ADD x21,x0,x9 / LD x9,0(x21) with x9 on the slot-2 read index.

    cpu_ooo's MOV_LOAD_STEER replaces only i_rs1_addr_2. The LD then follows
    x9's mapping, as the move's rs2 does, and its instruction word still names
    x21. With the move onto itself the index is the move's destination and the
    LD waits for the move.
    """
    dut_if = await _setup(dut)
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=12, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=13, full=0)
    dut.i_copy_ld.value = 0
    checked = {}
    for source in (9, 21):
        dut_if.drive_instruction(
            valid=True,
            rs2_addr=source,
            instruction_operation=ADD,
            instruction=_make_instr(dest_reg=21, opcode=OPC_OP, source_reg_2=source),
        )
        dut_if.drive_instruction_2(
            valid=True,
            rs1_addr=source,
            instruction_operation=LOAD,
            instruction=_make_instr(
                dest_reg=9, opcode=OPC_LOAD, funct3=0b011, source_reg_1=21
            ),
        )
        for renamed in (0, 1):
            label = f"move x{source} to x21, renamed={renamed}"
            checked[label] = await _check_int_reads(
                dut_if,
                label,
                _int_reads((0, source, source, 0), {source: 31} if renamed else {}),
                ("int", "mem"),
                (21, 12),
                unused_ports=((2, 2),),
            )
            assert dut_if.rat_alloc_dest_reg == 21 and dut_if.rat_alloc_dest_reg_2 == 9
    assert len(checked) == 4 and set(checked.values()) == {4}, checked
    dut._log.info(
        "RAW_INT_RF_VALUES=%d move/load INT port checks: %s",
        dut_if.raw_int_rf_values,
        checked,
    )


@cocotb.test()
async def test_slot2_same_rs_full_for_2_stalls_bundle(dut: Any) -> None:
    """Same-RS bundles should stall when the room-for-2 signal is full."""
    dut_if = await _setup(dut)

    dut_if.set_int_rs_full_for_2(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=ADDI,
        instruction=_make_instr(dest_reg=6, opcode=OPC_OP_IMM),
    )
    await dut_if.step()

    assert dut_if.stall, "INT/INT bundle should stall when INT RS lacks room for 2"
    assert dut_if.read_rob_alloc_req()["alloc_valid"] == 0
    assert dut_if.read_rob_alloc_req_2()["alloc_valid"] == 0
    assert dut_if.read_int_rs_dispatch()["valid"] == 0
    assert dut_if.read_int_rs_dispatch_2()["valid"] == 0


@cocotb.test()
async def test_slot2_different_rs_ignores_unrelated_full_for_2(dut: Any) -> None:
    """Different-RS bundles should use plain fullness for the slot-2 RS."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=4, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=5, full=0)
    dut_if.set_int_rs_full_for_2(True)
    dut_if.set_mul_rs_full_for_2(True)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=MUL,
        instruction=_make_instr(dest_reg=6, opcode=OPC_OP),
    )
    await dut_if.step()

    assert not dut_if.stall, "INT/MUL should ignore unrelated room-for-2 flags"
    slot1_rs = dut_if.read_int_rs_dispatch()
    slot2_rs = dut_if.read_mul_rs_dispatch_2()
    assert slot1_rs["valid"] == 1
    assert slot2_rs["valid"] == 1
    assert slot2_rs["rs_type"] == RS_MUL
    assert slot2_rs["rob_tag"] == 5


@cocotb.test()
async def test_slot1_branch_pair_admission(dut: Any) -> None:
    """A paired transfer owns the only checkpoint, including across tag wrap."""
    dut_if = await _setup(dut)
    dut_if.drive_checkpoint(available=True, alloc_id=3)
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=31)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=0)
    for first, code, taken in (
        (BEQ, OPC_BRANCH, 0),
        (BEQ, OPC_BRANCH, 1),
        (JAL, OPC_JAL, 1),
        (JALR, OPC_JALR, 1),
    ):
        dut_if.drive_instruction(
            instruction_operation=first,
            instruction=_make_instr(opcode=code, source_reg_1=int(first == JALR)),
            btb_predicted_taken=taken,
            btb_predicted_target=0x2002,
            ras_checkpoint_top=0x1234,
        )
        for op, opcode in ((ADD, OPC_OP), (LOAD, OPC_LOAD), (STORE, OPC_STORE)):
            dut_if.drive_instruction_2(
                instruction_operation=op,
                instruction=_make_instr(dest_reg=5, opcode=opcode),
                ras_checkpoint_top=0x5678,
            )
            await dut_if.step()
            assert not dut_if.stall and dut_if.checkpoint_save
            assert not dut_if.checkpoint_save_for_slot2
            assert dut_if.checkpoint_branch_tag == 31 and dut_if.checkpoint_id == 3
            assert dut_if.ras_top_out == 0x1234
            assert dut_if.read_rob_alloc_req()["alloc_valid"]
            assert dut_if.read_rob_alloc_req_2()["alloc_valid"]
            assert not dut_if.rat_alloc_valid
            assert dut_if.rat_alloc_valid_2 == (op != STORE)
            if op != STORE:
                assert (
                    dut_if.rat_alloc_dest_reg_2 == 5 and dut_if.rat_alloc_rob_tag_2 == 0
                )

    for first, code in ((JAL, OPC_JAL), (JALR, OPC_JALR)):
        dut_if.drive_instruction(
            instruction_operation=first,
            instruction=_make_instr(dest_reg=1, opcode=code),
            btb_predicted_taken=1,
        )
        dut_if.drive_instruction_2(instruction_operation=ADD)
        await dut_if.step()
        assert dut_if.stall and not dut_if.checkpoint_save
        assert not dut_if.read_rob_alloc_req()["alloc_valid"]
        assert not dut_if.read_rob_alloc_req_2()["alloc_valid"]

    for first, taken, second in (
        (BEQ, 1, BEQ),
        (JAL, 1, FENCE),
        (JALR, 1, JAL),
        (JAL, 0, ADD),
        (JALR, 0, ADD),
        (BEQ, 0, BEQ),
        (BEQ, 0, JAL),
        (BEQ, 0, JALR),
        (BEQ, 0, FENCE),
        (BEQ, 0, CSR_REG),
        (BEQ, 0, AMOADD),
    ):
        dut_if.drive_instruction(instruction_operation=first, btb_predicted_taken=taken)
        dut_if.drive_instruction_2(instruction_operation=second)
        await dut_if.step()
        assert dut_if.stall, (first, taken, second)
        assert not dut_if.read_rob_alloc_req()["alloc_valid"]
        assert not dut_if.read_rob_alloc_req_2()["alloc_valid"]
        assert not dut_if.checkpoint_save


@cocotb.test()
async def test_slot2_branch_saves_slot2_checkpoint(dut: Any) -> None:
    """Slot-2 branches should save a checkpoint using slot-2 metadata."""
    dut_if = await _setup(dut)

    dut_if.drive_checkpoint(available=True, alloc_id=5)
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=2, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=3, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=8, opcode=OPC_OP),
        ras_checkpoint_tos=1,
        ras_checkpoint_valid_count=2,
        ras_checkpoint_top=0x1111_0000_0000_1000,
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=1,
        rs2_addr=2,
        instruction_operation=BEQ,
        program_counter=0x2004,
        branch_target_precomputed=0x2080,
        btb_predicted_taken=1,
        btb_predicted_target=0x2070,
        ras_checkpoint_tos=14,
        ras_checkpoint_valid_count=16,
        ras_checkpoint_top=0x2222_0000_0000_2000,
        instruction=_make_instr(
            opcode=OPC_BRANCH,
            source_reg_1=1,
            source_reg_2=2,
        ),
    )
    await dut_if.step()

    assert not dut_if.stall
    req2 = dut_if.read_rob_alloc_req_2()
    assert req2["alloc_valid"] == 1
    assert req2["is_branch"] == 1
    assert req2["branch_target"] == 0x2080
    assert req2["predicted_taken"] == 1
    assert req2["predicted_target"] == 0x2070

    assert dut_if.checkpoint_save, "Slot-2 branch should save checkpoint"
    assert dut_if.checkpoint_save_for_slot2
    assert dut_if.checkpoint_id == 5
    assert dut_if.checkpoint_branch_tag == 3
    assert dut_if.ras_tos_out == 14
    assert dut_if.ras_valid_count_out == 16
    assert dut_if.ras_top_out == 0x2222_0000_0000_2000
    assert dut_if.rob_checkpoint_valid
    assert dut_if.rob_checkpoint_id == 5

    slot2_rs = dut_if.read_int_rs_dispatch_2()
    assert slot2_rs["valid"] == 1
    assert slot2_rs["has_checkpoint"] == 1
    assert slot2_rs["checkpoint_id"] == 5


@cocotb.test()
async def test_slot2_fp_compute_serializes_off(dut: Any) -> None:
    """Slot-2 FP compute ops should not allocate while slot 1 fires."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=FADD_S,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    assert not dut_if.stall, "Serialized slot-2 FP op should not block slot 1"
    assert dut_if.read_rob_alloc_req()["alloc_valid"] == 1
    assert dut_if.read_rob_alloc_req_2()["alloc_valid"] == 0
    assert not dut_if.rat_alloc_valid_2
    assert dut_if.read_int_rs_dispatch()["valid"] == 1
    assert dut_if.read_fp_rs_dispatch_2()["valid"] == 0


@cocotb.test()
async def test_slot2_memory_routes_to_mem_rs(dut: Any) -> None:
    """Slot-2 loads and stores should route to MEM_RS with LQ/SQ intent."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=8, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=9, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=1, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=2,
        instruction_operation=LOAD,
        immediate_i_type=16,
        instruction=_make_instr(
            dest_reg=5, opcode=OPC_LOAD, funct3=0b010, source_reg_1=2
        ),
    )
    await dut_if.step()

    load_req = dut_if.read_rob_alloc_req_2()
    load_rs = dut_if.read_mem_rs_dispatch_2()
    assert load_req["alloc_valid"] == 1
    assert load_req["dest_valid"] == 1
    assert load_req["dest_reg"] == 5
    assert load_rs["valid"] == 1
    assert load_rs["rs_type"] == RS_MEM
    assert load_rs["mem_needs_lq"] == 1
    assert load_rs["mem_needs_sq"] == 0
    assert load_rs["use_imm"] == 1
    assert load_rs["imm"] == 16

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=10, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=11, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=4,
        rs2_addr=5,
        instruction_operation=STORE,
        immediate_s_type=32,
        instruction=_make_instr(
            opcode=OPC_STORE,
            funct3=0b010,
            source_reg_1=4,
            source_reg_2=5,
        ),
    )
    await dut_if.step()

    store_req = dut_if.read_rob_alloc_req_2()
    store_rs = dut_if.read_mem_rs_dispatch_2()
    assert store_req["alloc_valid"] == 1
    assert store_req["is_store"] == 1
    assert store_req["dest_valid"] == 0
    assert store_rs["valid"] == 1
    assert store_rs["rs_type"] == RS_MEM
    assert store_rs["mem_needs_lq"] == 0
    assert store_rs["mem_needs_sq"] == 1
    assert store_rs["use_imm"] == 1
    assert store_rs["imm"] == 32
    assert not dut_if.rat_alloc_valid_2


# =============================================================================
# RAT Rename Tests
# =============================================================================


@cocotb.test()
async def test_int_dest_rename(dut: Any) -> None:
    """ADD with rd=x5 should trigger RAT rename: dest_rf=0, dest_reg=5."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=3, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    await dut_if.step()

    assert dut_if.rat_alloc_valid, "RAT alloc should be valid for ADD with rd=x5"
    assert dut_if.rat_alloc_dest_rf == 0, "dest_rf should be 0 (INT)"
    assert dut_if.rat_alloc_dest_reg == 5, f"dest_reg={dut_if.rat_alloc_dest_reg}"
    assert dut_if.rat_alloc_rob_tag == 3, f"rob_tag={dut_if.rat_alloc_rob_tag}"


@cocotb.test()
async def test_fp_dest_rename(dut: Any) -> None:
    """FADD_S with rd=f3 should trigger RAT rename: dest_rf=1, dest_reg=3."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=10, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FADD_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    assert dut_if.rat_alloc_valid, "RAT alloc should be valid for FP dest"
    assert dut_if.rat_alloc_dest_rf == 1, "dest_rf should be 1 (FP)"
    assert dut_if.rat_alloc_dest_reg == 3


@cocotb.test()
async def test_store_no_dest_rename(dut: Any) -> None:
    """SW has no destination register -> rat_alloc_valid=0."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=STORE,
        instruction=_make_instr(dest_reg=0, opcode=OPC_STORE, funct3=0b010),
    )
    await dut_if.step()

    assert not dut_if.rat_alloc_valid, "SW should not rename a destination"


@cocotb.test()
async def test_memory_dispatch_to_register_zero(dut: Any) -> None:
    """Keep memory effects for x0 and rename f0 normally in either slot."""
    dut_if = await _setup(dut)
    cases = [(LOAD, OPC_LOAD, f3, 0) for f3 in range(7)]
    cases += [(LOAD_FP, OPC_LOAD_FP, f3, 0) for f3 in (1, 2, 3)]
    for name, funct5 in (
        ("LR", 2),
        ("SC", 3),
        ("AMOSWAP", 1),
        ("AMOADD", 0),
        ("AMOXOR", 4),
        ("AMOAND", 12),
        ("AMOOR", 8),
        ("AMOMIN", 16),
        ("AMOMAX", 20),
        ("AMOMINU", 24),
        ("AMOMAXU", 28),
    ):
        for f3 in (2, 3):
            cases.append((_INSTR_OPS[name], OPC_AMO, f3, funct5 << 2))

    for op, opcode, funct3, funct7 in cases:
        rs2 = 2 if opcode == OPC_AMO and op != LR else 0
        word = _make_instr(
            opcode=opcode,
            funct3=funct3,
            funct7=funct7,
            source_reg_1=1,
            source_reg_2=rs2,
        )
        for second in (False, True):
            if second:
                dut_if.drive_instruction(
                    valid=True,
                    instruction_operation=ADD,
                    instruction=_make_instr(dest_reg=6),
                )
            else:
                dut_if.drive_instruction_2(valid=False)
            drive = dut_if.drive_instruction_2 if second else dut_if.drive_instruction
            drive(
                valid=True,
                rs1_addr=1,
                rs2_addr=rs2,
                instruction_operation=op,
                instruction=word,
            )
            await dut_if.step()

            case = (hex(word), second)
            fp = op == LOAD_FP
            req = (
                dut_if.read_rob_alloc_req_2() if second else dut_if.read_rob_alloc_req()
            )
            renamed = dut_if.rat_alloc_valid_2 if second else dut_if.rat_alloc_valid
            assert req["alloc_valid"] and req["dest_reg"] == 0, case
            assert req["dest_valid"] == renamed == fp, case
            assert req["is_lr"] == (op == LR), case
            assert req["is_sc"] == (op == SC), case
            assert req["is_amo"] == (opcode == OPC_AMO), case

            rs = (
                dut_if.read_mem_rs_dispatch_2()
                if second
                else unpack_rs_dispatch(int(dut.o_mem_rs_dispatch.value))
            )
            assert rs["valid"] and rs["op"] == op, case
            assert rs["mem_size"] == funct3 & 3, case
            assert rs["is_fp_mem"] == fp, case
            assert rs["mem_needs_lq"] == (op != SC), case
            assert rs["mem_needs_sq"] == (op == SC), case


@cocotb.test()
async def test_illegal_amo_clears_rob_is_amo(dut: Any) -> None:
    """Check that illegal and fetch-fault OPC_AMO encodings clear is_amo."""
    dut_if = await _setup(dut)
    illegal_amo = 0x2800202F  # OPC_AMO with reserved funct5=5'b00101, funct3=2
    for flag in ("is_illegal_instruction", "is_fetch_fault"):
        for second in (False, True):
            if second:
                dut_if.drive_instruction(
                    valid=True,
                    instruction_operation=ADD,
                    instruction=_make_instr(dest_reg=6),
                )
            else:
                dut_if.drive_instruction_2(valid=False)
            drive = dut_if.drive_instruction_2 if second else dut_if.drive_instruction
            drive(
                valid=True,
                instruction_operation=ILLEGAL,
                instruction=illegal_amo,
                is_amo_instruction=1,
                **{flag: 1},
            )
            await dut_if.step()
            req = (
                dut_if.read_rob_alloc_req_2() if second else dut_if.read_rob_alloc_req()
            )
            assert req["alloc_valid"], (flag, second)
            assert not req["is_amo"], (flag, second, req)


@cocotb.test()
async def test_x0_dest_no_rename(dut: Any) -> None:
    """ADD with rd=x0 should not rename (x0 is hardwired zero)."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=0, opcode=OPC_OP),
    )
    await dut_if.step()

    assert not dut_if.rat_alloc_valid, "ADD with rd=x0 should not trigger RAT rename"


# =============================================================================
# Checkpoint Tests
# =============================================================================


@cocotb.test()
async def test_branch_saves_checkpoint(dut: Any) -> None:
    """BEQ should trigger checkpoint save."""
    dut_if = await _setup(dut)

    dut_if.drive_checkpoint(available=True, alloc_id=2)
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=7, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        instruction=_make_instr(opcode=OPC_BRANCH),
        ras_checkpoint_tos=11,
        ras_checkpoint_valid_count=12,
        ras_checkpoint_top=0x8000_0000_0000_1234,
    )
    await dut_if.step()

    assert dut_if.checkpoint_save, "BEQ should save checkpoint"
    assert dut_if.checkpoint_id == 2
    assert dut_if.checkpoint_branch_tag == 7
    # The RAS state saved with it is the branch's own recovery point.
    assert dut_if.ras_tos_out == 11
    assert dut_if.ras_valid_count_out == 12
    assert dut_if.ras_top_out == 0x8000_0000_0000_1234


@cocotb.test()
async def test_jal_saves_checkpoint(dut: Any) -> None:
    """JAL should trigger checkpoint save."""
    dut_if = await _setup(dut)

    dut_if.drive_checkpoint(available=True, alloc_id=1)
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=4, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=JAL,
        is_jump_and_link=1,
        instruction=_make_instr(dest_reg=1, opcode=OPC_JAL),
    )
    await dut_if.step()

    assert dut_if.checkpoint_save, "JAL should save checkpoint"
    assert dut_if.checkpoint_id == 1
    assert dut_if.checkpoint_branch_tag == 4


# =============================================================================
# Immediate Tests
# =============================================================================


@cocotb.test()
async def test_immediate_i_type(dut: Any) -> None:
    """ADDI should carry I-type immediate to RS dispatch."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADDI,
        immediate_i_type=42,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP_IMM),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 1, "ADDI should use immediate"
    assert rs["imm"] == 42, f"Expected imm=42, got {rs['imm']}"


@cocotb.test()
async def test_immediate_s_type(dut: Any) -> None:
    """SW should carry S-type immediate to RS dispatch."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=STORE,
        immediate_s_type=100,
        instruction=_make_instr(opcode=OPC_STORE, funct3=0b010),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 1, "SW should use immediate"
    assert rs["imm"] == 100, f"Expected imm=100, got {rs['imm']}"


@cocotb.test()
async def test_zfhmin_half_memory_ops(dut: Any) -> None:
    """FLH and FSH dispatch via LOAD_FP and STORE_FP as halfword accesses in both slots."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD_FP,
        immediate_i_type=6,
        is_fp_load=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD_FP, funct3=1),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["rs_type"] == RS_MEM, f"FLH rs_type {rs['rs_type']}"
    assert rs["mem_size"] == MEM_SIZE_HALF, f"FLH mem_size {rs['mem_size']}"
    assert rs["use_imm"] == 1, "FLH use_imm"
    assert rs["imm"] == 6, f"FLH imm {rs['imm']}"
    assert rs["mem_signed"] == 0, "FLH is not a sign-extending load"
    assert rs["is_fp_mem"] == 1 and rs["mem_needs_lq"] == 1, "FLH flags"

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=STORE_FP,
        immediate_s_type=10,
        is_fp_store=1,
        instruction=_make_instr(opcode=OPC_STORE_FP, funct3=1, source_reg_2=4),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["rs_type"] == RS_MEM, f"FSH rs_type {rs['rs_type']}"
    assert rs["mem_size"] == MEM_SIZE_HALF, f"FSH mem_size {rs['mem_size']}"
    assert rs["use_imm"] == 1, "FSH use_imm"
    assert rs["imm"] == 10, f"FSH imm {rs['imm']}"
    assert rs["mem_signed"] == 0, "FSH mem_signed"
    assert rs["is_fp_mem"] == 1 and rs["mem_needs_sq"] == 1, "FSH flags"

    # Slot-2 half-precision load and store beside a word-funct3 slot-1 op.
    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=2, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=3, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=SLT,
        instruction=_make_instr(dest_reg=2, opcode=OPC_OP, funct3=0b010),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=LOAD_FP,
        immediate_i_type=14,
        is_fp_load=1,
        instruction=_make_instr(dest_reg=6, opcode=OPC_LOAD_FP, funct3=1),
    )
    await dut_if.step()
    rs2 = dut_if.read_mem_rs_dispatch_2()
    assert rs2["valid"] == 1 and rs2["mem_size"] == MEM_SIZE_HALF
    assert rs2["use_imm"] == 1 and rs2["imm"] == 14 and rs2["mem_signed"] == 0

    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=STORE_FP,
        immediate_s_type=18,
        is_fp_store=1,
        instruction=_make_instr(opcode=OPC_STORE_FP, funct3=1, source_reg_2=4),
    )
    await dut_if.step()
    rs2 = dut_if.read_mem_rs_dispatch_2()
    assert rs2["valid"] == 1 and rs2["mem_size"] == MEM_SIZE_HALF
    assert rs2["use_imm"] == 1 and rs2["imm"] == 18 and rs2["mem_signed"] == 0


@cocotb.test()
async def test_zfa_fli_index_in_imm(dut: Any) -> None:
    """FLI.S reads no register and carries its rs1-field index in imm."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FLI_S,
        instruction=_make_instr(
            dest_reg=3,
            opcode=OPC_OP_FP,
            funct7=0b1111000,
            source_reg_1=29,
            source_reg_2=1,
        ),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["rs_type"] == RS_FP, f"FLI.S rs_type {rs['rs_type']}"
    assert rs["imm"] == 29, f"FLI.S imm {rs['imm']}"
    assert rs["src1_ready"] == 1, "FLI.S has no register source"


# =============================================================================
# Memory Attribute Tests
# =============================================================================


@cocotb.test()
async def test_memory_size_byte(dut: Any) -> None:
    """LB should set mem_size=MEM_SIZE_BYTE."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b000),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["mem_size"] == MEM_SIZE_BYTE, (
        f"Expected MEM_SIZE_BYTE, got {rs['mem_size']}"
    )


@cocotb.test()
async def test_memory_signed(dut: Any) -> None:
    """LB sets mem_signed=1, LBU sets mem_signed=0."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b000),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["mem_signed"] == 1, "LB should have mem_signed=1"

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        is_load_instruction=1,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b100),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["mem_signed"] == 0, "LBU should have mem_signed=0"


@cocotb.test()
async def test_rv64_ops_dispatch_with_decoded_flags(dut: Any) -> None:
    """Check RV64 routing, operands, and memory size using ID's derived flags."""
    dut_if = await _setup(dut)
    # Both INT sources are renamed, so a source the op reads is not ready.
    dut_if.drive_int_src1(renamed=1, tag=7, value=0)
    dut_if.drive_int_src2(renamed=1, tag=9, value=0)

    # name, op, opcode, funct3, station, writes rd, reads rs2, memory size
    cases = (
        ("LD", LOAD, OPC_LOAD, 0b011, RS_MEM, True, False, MEM_SIZE_DOUBLE),
        ("LWU", LOAD, OPC_LOAD, 0b110, RS_MEM, True, False, MEM_SIZE_WORD),
        ("SD", STORE, OPC_STORE, 0b011, RS_MEM, False, True, MEM_SIZE_DOUBLE),
        ("ADDW", ADDW, OPC_OP_32, 0b000, RS_INT, True, True, None),
        ("ADDIW", ADDIW, OPC_OP_IMM_32, 0b000, RS_INT, True, False, None),
        ("MULW", MULW, OPC_OP_32, 0b000, RS_MUL, True, True, None),
        ("LR_D", LR, OPC_AMO, 0b011, RS_MEM, True, False, MEM_SIZE_DOUBLE),
        ("SC_D", SC, OPC_AMO, 0b011, RS_MEM, True, True, MEM_SIZE_DOUBLE),
        ("AMOADD_D", AMOADD, OPC_AMO, 0b011, RS_MEM, True, True, MEM_SIZE_DOUBLE),
    )
    for name, op, opcode, funct3, station, writes_rd, reads_rs2, size in cases:
        dut_if.drive_instruction(
            valid=True,
            rs1_addr=1,
            rs2_addr=2,
            instruction_operation=op,
            instruction=_make_instr(
                dest_reg=5, opcode=opcode, funct3=funct3, source_reg_1=1, source_reg_2=2
            ),
        )
        await dut_if.step()

        rs = dut_if.read_rs_dispatch()
        assert rs["valid"] == 1, name
        assert rs["rs_type"] == station, f"{name}: rs_type {rs['rs_type']}"
        assert dut_if.rat_alloc_valid == writes_rd, f"{name}: RAT rename"
        assert rs["src1_ready"] == 0 and rs["src1_tag"] == 7, f"{name}: src1"
        assert rs["src2_ready"] == (0 if reads_rs2 else 1), f"{name}: src2"
        if size is not None:
            assert rs["mem_size"] == size, f"{name}: mem_size {rs['mem_size']}"

    # LWU zero-extends; LD needs no extension.
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=LOAD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_LOAD, funct3=0b110),
    )
    await dut_if.step()
    assert dut_if.read_rs_dispatch()["mem_signed"] == 0, "LWU should zero-extend"

    # An illegal instruction and a fetch fault take ID's neutral class: INT_RS,
    # no destination, and no source to wait for.
    for flag in ("is_illegal_instruction", "is_fetch_fault"):
        dut_if.drive_instruction(
            valid=True,
            rs1_addr=1,
            rs2_addr=2,
            instruction_operation=ADD,
            instruction=_make_instr(
                dest_reg=5, opcode=OPC_OP, source_reg_1=1, source_reg_2=2
            ),
            **{flag: 1},
        )
        await dut_if.step()

        rs = dut_if.read_rs_dispatch()
        assert rs["valid"] == 1, flag
        assert rs["rs_type"] == RS_INT, flag
        assert not dut_if.rat_alloc_valid, f"{flag}: no destination"
        assert rs["src1_ready"] == 1 and rs["src2_ready"] == 1, f"{flag}: sources"


# =============================================================================
# Flush Test
# =============================================================================


@cocotb.test()
async def test_flush_prevents_dispatch(dut: Any) -> None:
    """A flush blocks every dispatch output of a valid bundle without stalling."""
    dut_if = await _setup(dut)

    dut_if.set_flush(True)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=5, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=6, opcode=OPC_OP),
    )
    await dut_if.step()

    assert not dut_if.stall, "Flush should not cause stall"
    assert dut_if.read_rob_alloc_req()["alloc_valid"] == 0
    assert dut_if.read_rob_alloc_req_2()["alloc_valid"] == 0
    assert dut_if.read_rs_dispatch()["valid"] == 0
    assert dut_if.read_int_rs_dispatch()["valid"] == 0
    assert dut_if.read_int_rs_dispatch_2()["valid"] == 0
    assert not dut_if.rat_alloc_valid
    assert not dut_if.rat_alloc_valid_2
    assert not dut_if.checkpoint_save
    assert not dut_if.checkpoint_save_for_slot2
    assert not dut_if.rob_checkpoint_valid


# =============================================================================
# CSR Info Test
# =============================================================================


@cocotb.test()
async def test_csr_info_in_rob_alloc(dut: Any) -> None:
    """CSR instruction stores csr_addr and csr_op in ROB alloc request."""
    dut_if = await _setup(dut)

    csr_addr_val = 0x300  # mstatus
    funct3_val = 0b001  # CSRRW

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=CSR_REG,
        is_csr_instruction=1,
        csr_address=csr_addr_val,
        instruction=_make_instr(dest_reg=5, opcode=0b1110011, funct3=funct3_val),
    )
    await dut_if.step()

    req = dut_if.read_rob_alloc_req()
    assert req["alloc_valid"] == 1
    assert req["is_csr"] == 1, "Should be marked as CSR"
    assert req["csr_addr"] == csr_addr_val, f"csr_addr mismatch: {req['csr_addr']:#x}"
    assert req["csr_op"] == funct3_val, f"csr_op mismatch: {req['csr_op']}"


@cocotb.test()
async def test_csr_write_intent_from_encoding(dut: Any) -> None:
    """CSR set/clear with rs1/uimm=0 is a pure read in either slot.

    It clears csr_write_intent and csr_op[1:0], preserving funct3[2].
    A nonzero rs1 field denotes a write regardless of the register value.
    CSRRW and CSRRWI always write. Immediate forms pass a zero-extended
    five-bit operand. Register forms await the value from the CDB.
    """
    dut_if = await _setup(dut)

    forms = [
        (CSR_REG, 0b001),
        (CSR_REG, 0b010),
        (CSR_REG, 0b011),
        (CSR_IMM, 0b101),
        (CSR_IMM, 0b110),
        (CSR_IMM, 0b111),
    ]
    for slot in (1, 2):
        for op, funct3 in forms:
            for rs1 in range(32):
                writes = (funct3 & 0b011) == 0b001 or rs1 != 0
                want_op = funct3 if writes else funct3 & 0b100
                csr = {
                    "instruction_operation": op,
                    "csr_address": 0xB02,  # minstret
                    "csr_imm": rs1,
                    "instruction": _make_instr(
                        dest_reg=5, opcode=0b1110011, funct3=funct3, source_reg_1=rs1
                    ),
                }
                if slot == 1:
                    dut_if.drive_instruction(valid=True, rs1_addr=rs1, **csr)
                    dut_if.drive_instruction_2(valid=False)
                else:
                    dut_if.drive_instruction(
                        valid=True,
                        instruction_operation=ADD,
                        instruction=_make_instr(dest_reg=6, opcode=OPC_OP),
                    )
                    dut_if.drive_instruction_2(valid=True, rs1_addr=rs1, **csr)
                await dut_if.step()

                req = (
                    dut_if.read_rob_alloc_req()
                    if slot == 1
                    else dut_if.read_rob_alloc_req_2()
                )
                case = f"slot {slot}, funct3={funct3:03b}, rs1/uimm={rs1}"
                assert req["alloc_valid"] == 1, f"{case}: no allocation"
                assert req["is_csr"] == 1, f"{case}: not marked as a CSR"
                assert req["csr_write_intent"] == int(writes), (
                    f"{case}: csr_write_intent={req['csr_write_intent']}, want {int(writes)}"
                )
                assert req["csr_op"] == want_op, (
                    f"{case}: csr_op={req['csr_op']:03b}, want {want_op:03b}"
                )
                expected = rs1 if op == CSR_IMM else 0
                assert req["csr_write_data"] == expected, (
                    f"{case}: csr_write_data={req['csr_write_data']:#x}, want {expected:#x}"
                )


@cocotb.test()
async def test_non_csr_instruction_keeps_funct3_in_csr_op(dut: Any) -> None:
    """A non-CSR instruction reaches the ROB with its funct3 unchanged in csr_op.

    Only a CSR with no write intent has csr_op[1:0] cleared. FP ops with
    rm = DYN (111) and an f0 or x0 rs1, and ANDI from x0, keep 111.
    """
    dut_if = await _setup(dut)

    cases = [
        (1, "fadd.s rm=dyn, rs1=f0", FADD_S, OPC_OP_FP),
        (1, "fcvt.s.w rm=dyn, rs1=x0", FCVT_S_W, OPC_OP_FP),
        (1, "andi rs1=x0", ANDI, OPC_OP_IMM),
        (2, "andi rs1=x0", ANDI, OPC_OP_IMM),
    ]
    for slot, name, op, opcode in cases:
        packet = {
            "instruction_operation": op,
            "instruction": _make_instr(
                dest_reg=5, opcode=opcode, funct3=0b111, source_reg_1=0
            ),
        }
        if slot == 1:
            dut_if.drive_instruction(valid=True, rs1_addr=0, **packet)
            dut_if.drive_instruction_2(valid=False)
        else:
            dut_if.drive_instruction(
                valid=True,
                instruction_operation=ADD,
                instruction=_make_instr(dest_reg=6, opcode=OPC_OP),
            )
            dut_if.drive_instruction_2(valid=True, rs1_addr=0, **packet)
        await dut_if.step()

        req = (
            dut_if.read_rob_alloc_req() if slot == 1 else dut_if.read_rob_alloc_req_2()
        )
        case = f"slot {slot}, {name}"
        assert req["alloc_valid"] == 1, f"{case}: no allocation"
        assert req["is_csr"] == 0, f"{case}: marked as a CSR"
        assert req["csr_op"] == 0b111, (
            f"{case}: csr_op={req['csr_op']:03b}, want funct3 111"
        )


# =============================================================================
# FP Flags Test
# =============================================================================


@cocotb.test()
async def test_fp_flags_for_compute(dut: Any) -> None:
    """FP compute instruction should set has_fp_flags=1 in ROB alloc."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FADD_S,
        is_fp_instruction=1,
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    req = dut_if.read_rob_alloc_req()
    assert req["has_fp_flags"] == 1, "FP compute should have has_fp_flags=1"


# =============================================================================
# Prediction Passthrough Test
# =============================================================================


@cocotb.test()
async def test_predicted_target_from_btb(dut: Any) -> None:
    """BTB prediction should pass through to RS dispatch."""
    dut_if = await _setup(dut)

    btb_target = 0x1000_0100
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        btb_predicted_taken=1,
        btb_predicted_target=btb_target,
        instruction=_make_instr(opcode=OPC_BRANCH),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["predicted_taken"] == 1, "predicted_taken should be 1"
    assert rs["predicted_target"] == btb_target, (
        f"predicted_target mismatch: {rs['predicted_target']:#x}"
    )


# =============================================================================
# Dynamic Rounding Mode Test
# =============================================================================


@cocotb.test()
async def test_dynamic_rounding_mode(dut: Any) -> None:
    """FP instruction with rm=7 (DYN) should resolve from frm_csr."""
    dut_if = await _setup(dut)

    dut_if.set_frm_csr(0b010)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=FADD_S,
        is_fp_instruction=1,
        fp_rm=0b111,  # DYN
        instruction=_make_instr(dest_reg=3, opcode=OPC_OP_FP),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["rm"] == 0b010, f"Expected resolved rm=0b010 (RDN), got {rs['rm']:#05b}"


@cocotb.test()
async def test_fp_dyn_rm_predecode(dut: Any) -> None:
    """Both slots identify F/D instructions with funct3=DYN, even with rs1=0.

    Static rounding and integer ops with funct3=111 leave fp_dyn_rm clear.
    Slot 2 carries this pre-decode even though it cannot allocate FP compute.
    """
    dut_if = await _setup(dut)

    cases = (
        ("fadd.s dyn", FADD_S, 1, 0b111, 1, 1),
        ("fadd.s dyn, rs1 field 0", FADD_S, 1, 0b111, 0, 1),
        ("fadd.s rmm", FADD_S, 1, 0b100, 1, 0),
        ("integer op with funct3 111", ADDI, 0, 0b111, 1, 0),
    )
    for name, op, is_fp, funct3, rs1_field, expected in cases:
        instruction = _make_instr(
            dest_reg=3,
            opcode=OPC_OP_FP if is_fp else OPC_OP_IMM,
            funct3=funct3,
            source_reg_1=rs1_field,
            source_reg_2=2,
        )
        for drive in (dut_if.drive_instruction, dut_if.drive_instruction_2):
            drive(
                valid=True,
                instruction_operation=op,
                is_fp_instruction=is_fp,
                fp_rm=funct3,
                instruction=instruction,
            )
        await dut_if.step()

        assert dut_if.read_rob_alloc_req()["fp_dyn_rm"] == expected, f"slot 1: {name}"
        assert dut_if.read_rob_alloc_req_2()["fp_dyn_rm"] == expected, f"slot 2: {name}"


# =============================================================================
# PC-derived immediates
# =============================================================================


@cocotb.test()
async def test_branch_target_rides_immediate(dut: Any) -> None:
    """A conditional branch carries its precomputed target in imm with use_imm clear."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        branch_target_precomputed=0x8000_2080,
        immediate_i_type=0x7FF,
        btb_predicted_taken=1,
        btb_predicted_target=0x8000_2080,
        btb_correct_non_jalr=1,
        instruction=_make_instr(opcode=OPC_BRANCH),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 0, "branches never use the immediate as an ALU operand"
    assert rs["imm"] == 0x8000_2080, f"imm should carry the target, got {rs['imm']:#x}"
    assert rs["predicted_taken"] == 1
    assert rs["predicted_target"] == 0x8000_2080
    assert rs["predicted_target_ok"] == 1, "BTB target matched the precomputed target"


@cocotb.test()
async def test_predicted_target_ok_follows_the_btb_compare(dut: Any) -> None:
    """predicted_target_ok forwards ID's compare of the BTB target."""
    dut_if = await _setup(dut)

    # BTB-predicted branch whose BTB target is stale: the bit is clear.
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        branch_target_precomputed=0x8000_2080,
        btb_predicted_taken=1,
        btb_predicted_target=0x8000_2070,
        btb_correct_non_jalr=0,
        instruction=_make_instr(opcode=OPC_BRANCH),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["predicted_target"] == 0x8000_2070
    assert rs["predicted_target_ok"] == 0, "a stale BTB target must clear the bit"

    # A matching BTB target sets it.
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=BEQ,
        branch_target_precomputed=0x8000_2080,
        btb_predicted_taken=1,
        btb_predicted_target=0x8000_2080,
        btb_correct_non_jalr=1,
        instruction=_make_instr(opcode=OPC_BRANCH),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["predicted_target"] == 0x8000_2080
    assert rs["predicted_target_ok"] == 1


@cocotb.test()
async def test_jalr_link_in_imm_and_offset_in_jalr_imm(dut: Any) -> None:
    """JALR carries its link address in imm and its 12-bit offset in jalr_imm."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=JALR,
        link_address=0x8000_1004,
        immediate_i_type=0xFFFF_FFFF_FFFF_FF13,  # sign-extended -0xED
        instruction=_make_instr(dest_reg=1, source_reg_1=5, opcode=OPC_JALR),
    )
    await dut_if.step()

    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 1
    assert rs["imm"] == 0x8000_1004, (
        f"imm should carry the link address, got {rs['imm']:#x}"
    )
    assert rs["jalr_imm"] == 0xF13, (
        f"jalr_imm should carry imm_i[11:0], got {rs['jalr_imm']:#x}"
    )


@cocotb.test()
async def test_auipc_and_fetch_fault_immediates_are_precomputed(dut: Any) -> None:
    """AUIPC and the fetch-fault pseudo-op carry ID's PC-relative value in imm."""
    dut_if = await _setup(dut)

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=AUIPC,
        immediate_u_type=0x0000_5000,
        pc_relative_precomputed=0x8000_6000,
        instruction=_make_instr(dest_reg=3, opcode=0b0010111),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 1, "AUIPC materializes its immediate like LUI"
    assert rs["imm"] == 0x8000_6000, (
        f"AUIPC imm should be PC + imm_u, got {rs['imm']:#x}"
    )

    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        is_fetch_fault=1,
        pc_relative_precomputed=0x8000_1002,
        instruction=_make_instr(opcode=OPC_OP),
    )
    await dut_if.step()
    rs = dut_if.read_rs_dispatch()
    assert rs["use_imm"] == 0
    assert rs["imm"] == 0x8000_1002, (
        f"fetch-fault imm should be the xtval, got {rs['imm']:#x}"
    )


@cocotb.test()
async def test_is_compressed_forwarded_to_rs(dut: Any) -> None:
    """The instruction-size bit reaches the RS packet for the BTB training image."""
    dut_if = await _setup(dut)

    for compressed in (1, 0):
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=BEQ,
            is_compressed=compressed,
            branch_target_precomputed=0x8000_2000,
            instruction=_make_instr(opcode=OPC_BRANCH),
        )
        await dut_if.step()
        rs = dut_if.read_rs_dispatch()
        assert rs["is_compressed"] == compressed


@cocotb.test()
async def test_slot2_precomputed_immediates(dut: Any) -> None:
    """Slot 2 carries the same precomputed values in imm as slot 1 (AUIPC, then a branch)."""
    dut_if = await _setup(dut)

    dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=4, full=0)
    dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=5, full=0)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=8, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        instruction_operation=AUIPC,
        immediate_u_type=0x0000_7000,
        pc_relative_precomputed=0x8000_7004,
        instruction=_make_instr(dest_reg=9, opcode=0b0010111),
    )
    await dut_if.step()
    slot2_rs = dut_if.read_int_rs_dispatch_2()
    assert slot2_rs["valid"] == 1
    assert slot2_rs["use_imm"] == 1
    assert slot2_rs["imm"] == 0x8000_7004

    dut_if.drive_checkpoint(available=True, alloc_id=2)
    dut_if.drive_instruction(
        valid=True,
        instruction_operation=ADD,
        instruction=_make_instr(dest_reg=8, opcode=OPC_OP),
    )
    dut_if.drive_instruction_2(
        valid=True,
        rs1_addr=1,
        rs2_addr=2,
        instruction_operation=BEQ,
        program_counter=0x2004,
        branch_target_precomputed=0x2080,
        immediate_i_type=0x7C,
        btb_predicted_taken=1,
        btb_predicted_target=0x2080,
        btb_correct_non_jalr=1,
        is_compressed=1,
        instruction=_make_instr(opcode=OPC_BRANCH, source_reg_1=1, source_reg_2=2),
    )
    await dut_if.step()
    slot2_rs = dut_if.read_int_rs_dispatch_2()
    assert slot2_rs["valid"] == 1
    assert slot2_rs["use_imm"] == 0
    assert slot2_rs["imm"] == 0x2080, (
        f"slot-2 branch imm should be the target, got {slot2_rs['imm']:#x}"
    )
    assert slot2_rs["predicted_target_ok"] == 1
    assert slot2_rs["is_compressed"] == 1


@cocotb.test()
async def test_folded_mem_sizes_and_signs_slot1(dut: Any) -> None:
    """LOAD_FP/STORE_FP, halfword accesses, and .w atomics take size/sign from funct3."""
    dut_if = await _setup(dut)

    # Choose register/funct7 fields whose [1:0] bits differ from funct3[1:0], and
    # drive a conflicting funct3 on inactive slot 2 so any wrong width source fails.
    cases = (
        ("FLH", LOAD_FP, OPC_LOAD_FP, 0b001, 0, 3, 3, 0, MEM_SIZE_HALF, 0, 16, 0, True),
        ("FLW", LOAD_FP, OPC_LOAD_FP, 0b010, 0, 3, 3, 0, MEM_SIZE_WORD, 0, 24, 0, True),
        (
            "FLD",
            LOAD_FP,
            OPC_LOAD_FP,
            0b011,
            0,
            1,
            1,
            0,
            MEM_SIZE_DOUBLE,
            0,
            32,
            0,
            True,
        ),
        (
            "FSH",
            STORE_FP,
            OPC_STORE_FP,
            0b001,
            0,
            3,
            3,
            3,
            MEM_SIZE_HALF,
            0,
            0,
            20,
            True,
        ),
        (
            "FSW",
            STORE_FP,
            OPC_STORE_FP,
            0b010,
            0,
            3,
            3,
            3,
            MEM_SIZE_WORD,
            0,
            0,
            28,
            True,
        ),
        (
            "FSD",
            STORE_FP,
            OPC_STORE_FP,
            0b011,
            0,
            1,
            1,
            1,
            MEM_SIZE_DOUBLE,
            0,
            0,
            40,
            True,
        ),
        ("LH", LOAD, OPC_LOAD, 0b001, 0, 3, 3, 0, MEM_SIZE_HALF, 1, 12, 0, True),
        ("LHU", LOAD, OPC_LOAD, 0b101, 0, 3, 3, 0, MEM_SIZE_HALF, 0, 14, 0, True),
        ("SH", STORE, OPC_STORE, 0b001, 0, 3, 3, 3, MEM_SIZE_HALF, 0, 0, 18, True),
        (
            "LR_W",
            LR,
            OPC_AMO,
            0b010,
            0b00010_00,
            3,
            3,
            0,
            MEM_SIZE_WORD,
            1,
            0,
            0,
            False,
        ),
        (
            "SC_W",
            SC,
            OPC_AMO,
            0b010,
            0b00011_00,
            3,
            3,
            3,
            MEM_SIZE_WORD,
            0,
            0,
            0,
            False,
        ),
        (
            "AMOADD_W",
            AMOADD,
            OPC_AMO,
            0b010,
            0b00000_00,
            3,
            3,
            3,
            MEM_SIZE_WORD,
            0,
            0,
            0,
            False,
        ),
    )
    for (
        name,
        op,
        opcode,
        funct3,
        funct7,
        rd,
        rs1,
        rs2,
        exp_size,
        exp_signed,
        imm_i,
        imm_s,
        exp_use_imm,
    ) in cases:
        other_funct3 = (funct3 ^ 0b011) & 0x7
        dut_if.drive_instruction_2(
            valid=False,
            instruction_operation=ADD,
            instruction=_make_instr(dest_reg=2, opcode=OPC_OP, funct3=other_funct3),
        )
        dut_if.drive_instruction(
            valid=True,
            rs1_addr=rs1,
            rs2_addr=rs2,
            instruction_operation=op,
            immediate_i_type=imm_i,
            immediate_s_type=imm_s,
            instruction=_make_instr(
                dest_reg=rd,
                opcode=opcode,
                funct3=funct3,
                funct7=funct7,
                source_reg_1=rs1,
                source_reg_2=rs2,
            ),
        )
        await dut_if.step()

        rs = dut_if.read_rs_dispatch()
        assert rs["valid"] == 1, name
        assert rs["rs_type"] == RS_MEM, name
        assert rs["mem_size"] == exp_size, (
            f"{name}: expected mem_size={exp_size}, got {rs['mem_size']}"
        )
        assert rs["mem_signed"] == exp_signed, (
            f"{name}: expected mem_signed={exp_signed}, got {rs['mem_signed']}"
        )
        assert rs["use_imm"] == int(exp_use_imm), f"{name}: use_imm"
        if exp_use_imm:
            exp_imm = imm_s if op in (STORE, STORE_FP) else imm_i
            assert rs["imm"] == exp_imm, f"{name}: imm {rs['imm']} != {exp_imm}"


@cocotb.test()
async def test_slot2_non_word_loads_and_stores(dut: Any) -> None:
    """Slot-2 non-word loads and stores read slot 2's own funct3 size and sign."""
    dut_if = await _setup(dut)

    # Slot 1 carries SLT (funct3 = 0b010 -> 2'b10 = WORD) so reading slot 1's
    # funct3 or defaulting to MEM_SIZE_WORD fails every slot-2 case below.
    load_cases = (
        ("LB", 0b000, 3, 3, MEM_SIZE_BYTE, 1, 10),
        ("LBU", 0b100, 3, 3, MEM_SIZE_BYTE, 0, 12),
        ("LH", 0b001, 3, 3, MEM_SIZE_HALF, 1, 20),
        ("LHU", 0b101, 3, 3, MEM_SIZE_HALF, 0, 22),
        ("LD", 0b011, 5, 1, MEM_SIZE_DOUBLE, 1, 24),
    )
    for name, funct3, rd, rs1, exp_size, exp_signed, imm_i in load_cases:
        dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=2, full=0)
        dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=3, full=0)
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=SLT,
            instruction=_make_instr(dest_reg=2, opcode=OPC_OP, funct3=0b010),
        )
        dut_if.drive_instruction_2(
            valid=True,
            rs1_addr=rs1,
            instruction_operation=LOAD,
            immediate_i_type=imm_i,
            instruction=_make_instr(
                dest_reg=rd,
                opcode=OPC_LOAD,
                funct3=funct3,
                source_reg_1=rs1,
            ),
        )
        await dut_if.step()

        rs2_pkt = dut_if.read_mem_rs_dispatch_2()
        assert rs2_pkt["valid"] == 1, name
        assert rs2_pkt["mem_size"] == exp_size, (
            f"slot2 {name}: expected mem_size={exp_size}, got {rs2_pkt['mem_size']}"
        )
        assert rs2_pkt["mem_signed"] == exp_signed, (
            f"slot2 {name}: expected mem_signed={exp_signed}, got {rs2_pkt['mem_signed']}"
        )
        assert rs2_pkt["use_imm"] == 1 and rs2_pkt["imm"] == imm_i, name

    store_cases = (
        ("SB", 0b000, 3, 3, MEM_SIZE_BYTE, 11),
        ("SH", 0b001, 3, 3, MEM_SIZE_HALF, 18),
        ("SD", 0b011, 1, 1, MEM_SIZE_DOUBLE, 32),
    )
    for name, funct3, rs1, rs2, exp_size, imm_s in store_cases:
        dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=4, full=0)
        dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=5, full=0)
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=SLT,
            instruction=_make_instr(dest_reg=2, opcode=OPC_OP, funct3=0b010),
        )
        dut_if.drive_instruction_2(
            valid=True,
            rs1_addr=rs1,
            rs2_addr=rs2,
            instruction_operation=STORE,
            immediate_s_type=imm_s,
            instruction=_make_instr(
                dest_reg=3,
                opcode=OPC_STORE,
                funct3=funct3,
                source_reg_1=rs1,
                source_reg_2=rs2,
            ),
        )
        await dut_if.step()

        rs2_pkt = dut_if.read_mem_rs_dispatch_2()
        assert rs2_pkt["valid"] == 1, name
        assert rs2_pkt["mem_size"] == exp_size, (
            f"slot2 {name}: expected mem_size={exp_size}, got {rs2_pkt['mem_size']}"
        )
        assert rs2_pkt["mem_signed"] == 0, f"slot2 {name}: mem_signed"
        assert rs2_pkt["use_imm"] == 1 and rs2_pkt["imm"] == imm_s, name


@cocotb.test()
async def test_extension_unused_sources_are_ready(dut: Any) -> None:
    """Both slots ignore stale RAT tags on every unused Zfhmin/Zfa/Zimop source."""
    dut_if = await _setup(dut)
    cases = [
        ("FLH", "i", False, RS_MEM),
        ("FSH", "i", True, RS_MEM),
        ("FMV_H_X", "i", False, RS_FP),
        ("FMV_X_H", "f", False, RS_FP),
        *[
            (name, "f", False, RS_FP)
            for name in (
                "FCVT_S_H",
                "FCVT_S_BF16",
                "FCVT_BF16_S",
                "FCVT_D_H",
                "FCVT_H_S",
                "FCVT_H_D",
                "FROUND_S",
                "FROUND_D",
                "FROUNDNX_S",
                "FROUNDNX_D",
                "FCVTMOD_W_D",
            )
        ],
        *[
            (name, "f", True, RS_FP)
            for name in (
                "FMINM_S",
                "FMINM_D",
                "FMAXM_S",
                "FMAXM_D",
                "FLEQ_S",
                "FLEQ_D",
                "FLTQ_S",
                "FLTQ_D",
            )
        ],
        ("FLI_S", "", False, RS_FP),
        ("FLI_D", "", False, RS_FP),
        ("FLI_H", "", False, RS_FP),
        ("MOP", "", False, RS_INT),
    ]
    for slot2 in (False, True):
        suffix = "_2" if slot2 else ""
        slot, other = (2, 1) if slot2 else (1, 2)
        for operand in (1, 2):
            dut_if.drive_int_source(slot, operand, renamed=1, tag=17, value=0xDEAD)
            dut_if.drive_int_source(other, operand)
        for src in ("fp_src1", "fp_src2", "fp_src3"):
            signal = getattr(dut, "i_" + src + suffix, None)
            if signal is not None:
                signal.value = pack_rat_lookup(1, 17, 0xDEAD)
        for name, first, second, station in cases:
            # Slot 1's harmless integer operation supplies no sibling rename.
            dut_if.drive_instruction(
                valid=True,
                instruction_operation=ADDI,
                instruction=_make_instr(opcode=OPC_OP_IMM),
            )
            dut_if.drive_instruction_2(valid=False)
            drive = dut_if.drive_instruction_2 if slot2 else dut_if.drive_instruction
            op_val = (
                LOAD_FP
                if name == "FLH"
                else (STORE_FP if name == "FSH" else _INSTR_OPS[name])
            )
            opcode = (
                OPC_LOAD_FP
                if name == "FLH"
                else (
                    OPC_STORE_FP
                    if name == "FSH"
                    else (0b1110011 if name == "MOP" else OPC_OP_FP)
                )
            )
            funct3 = (
                0b001 if name in ("FLH", "FSH") else (0b100 if name == "MOP" else 0)
            )
            drive(
                valid=True,
                instruction_operation=op_val,
                rs1_addr=8,
                rs2_addr=9,
                immediate_i_type=6 if name == "FLH" else 0x5A5,
                immediate_s_type=10 if name == "FSH" else 0,
                is_fp_instruction=int(name != "MOP"),
                is_fp_load=int(name == "FLH"),
                is_fp_store=int(name == "FSH"),
                instruction=_make_instr(
                    dest_reg=3,
                    source_reg_1=8,
                    source_reg_2=9,
                    funct3=funct3,
                    opcode=opcode,
                ),
            )
            await dut_if.step()
            port_name = (
                "o_fp_rs_dispatch"
                if station == RS_FP
                else ("o_mem_rs_dispatch" if station == RS_MEM else "o_int_rs_dispatch")
            )
            signal = getattr(dut, port_name + suffix)
            packet = unpack_rs_dispatch(int(signal.value))
            # FP compute in slot 2 waits to become slot 1 before allocation.
            assert bool(packet["valid"]) == (not slot2 or station != RS_FP), (
                name,
                slot2,
            )
            if name in ("FLH", "FSH"):
                assert packet["mem_size"] == MEM_SIZE_HALF, (name, slot2)
                assert packet["use_imm"] == 1, (name, slot2)
                assert packet["imm"] == (6 if name == "FLH" else 10), (name, slot2)
            if station == RS_FP:
                # fp_shim reads the half-precision format from these bits.
                assert packet["jalr_imm"] == 0x5A5, (name, slot2)
            expected = (int(not first), int(not second), 1)
            actual = tuple(packet[f"src{n}_ready"] for n in (1, 2, 3))
            assert actual == expected, (name, slot2, actual, expected)
            for n, ready in enumerate(expected, 1):
                if not ready:
                    assert packet[f"src{n}_tag"] == 17, (name, slot2, n)


# =============================================================================
# RVY: LY and SY are LOAD and STORE at capability width
# =============================================================================
OPC_RVY_A = 0b1111011


@cocotb.test(skip=not RVY)
async def test_rvy_capability_width_mark(dut: Any) -> None:
    """LY and SY are doubleword accesses marked in the rm field; LD and SD are not."""
    dut_if = await _setup(dut)
    cases = (
        ("LY", LOAD, OPC_RVY_A, 0b001, 1),
        ("SY", STORE, OPC_RVY_A, 0b010, 1),
        ("LH", LOAD, OPC_LOAD, 0b001, 0),
        ("LD", LOAD, OPC_LOAD, 0b011, 0),
        ("SD", STORE, OPC_STORE, 0b011, 0),
    )
    for name, op, opcode, funct3, cap in cases:
        size = MEM_SIZE_HALF if name == "LH" else MEM_SIZE_DOUBLE
        instr = _make_instr(dest_reg=5, opcode=opcode, funct3=funct3, source_reg_1=3)
        # Slot 1. The rounding-mode bits ID takes from funct3 are not the mark.
        dut_if.drive_instruction(
            valid=True, rs1_addr=3, instruction_operation=op, instruction=instr, fp_rm=1
        )
        await dut_if.step()
        rs = dut_if.read_rs_dispatch()
        assert rs["rs_type"] == RS_MEM, name
        assert rs["mem_size"] == size, f"{name}: mem_size {rs['mem_size']}"
        assert rs["rm"] == cap, f"{name}: rm {rs['rm']}"
        # Slot 2, beside an integer operation in slot 1.
        dut_if.drive_rob_alloc_resp(alloc_ready=1, alloc_tag=2, full=0)
        dut_if.drive_rob_alloc_resp_2(alloc_ready=1, alloc_tag=3, full=0)
        dut_if.drive_instruction(
            valid=True,
            instruction_operation=SLT,
            instruction=_make_instr(dest_reg=2, opcode=OPC_OP, funct3=0b010),
        )
        dut_if.drive_instruction_2(
            valid=True, rs1_addr=3, instruction_operation=op, instruction=instr, fp_rm=1
        )
        await dut_if.step()
        rs2 = dut_if.read_mem_rs_dispatch_2()
        assert rs2["valid"] == 1, name
        assert rs2["mem_size"] == size, f"slot 2 {name}: mem_size {rs2['mem_size']}"
        assert rs2["rm"] == cap, f"slot 2 {name}: rm {rs2['rm']}"
        dut_if.drive_instruction_2(valid=False)
