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

"""Top-level unit tests for the instruction-decode stage."""

from collections.abc import Mapping
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from config import MASK_XLEN, RVY, RVY_HYBRID, XLEN


from ..tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum
from cocotb_tests.cpu_structs import (
    PIPELINE_CTRL_FIELDS,
    PD_TO_ID_FIELDS,
    ID_TO_EX_FIELDS,
)
from utils.packed_structs import (
    pack_struct as _pack_struct,
    unpack_struct as _unpack_struct,
)

CLOCK_PERIOD_NS = 10

NOP_INSTR = 0x00000013
BASE_PC = 0x80001000

OPC_JAL = 0b1101111
OPC_JALR = 0b1100111
OPC_BRANCH = 0b1100011
OPC_AUIPC = 0b0010111
OPC_LOAD = 0b0000011
OPC_STORE = 0b0100011
OPC_OP = 0b0110011
OPC_OP_32 = 0b0111011
OPC_FMADD = 0b1000011
OPC_AMO = 0b0101111
OPC_LOAD_FP = 0b0000111
OPC_OP_FP = 0b1010011

# Parse instr_op_e from riscv_pkg.sv so the values follow enum insertions.
_INSTR_OPS = _parse_instr_op_enum()
ADD = _INSTR_OPS["ADD"]
ADDI = _INSTR_OPS["ADDI"]
JAL = _INSTR_OPS["JAL"]
JALR = _INSTR_OPS["JALR"]
BEQ = _INSTR_OPS["BEQ"]
AUIPC = _INSTR_OPS["AUIPC"]
LW = _INSTR_OPS["LOAD"]
SW = _INSTR_OPS["STORE"]
FMADD_S = _INSTR_OPS["FMADD_S"]
FENCE = _INSTR_OPS["FENCE"]
SFENCE_VMA = _INSTR_OPS["SFENCE_VMA"]
FLW = _INSTR_OPS["LOAD_FP"]
FADD_S = _INSTR_OPS["FADD_S"]
PAUSE = _INSTR_OPS["PAUSE"]
BSET = _INSTR_OPS["BSET"]
XPERM4 = _INSTR_OPS["XPERM4"]
XPERM8 = _INSTR_OPS["XPERM8"]

RS_INT = 0
RS_MEM = 2
RS_FP = 3
RS_NONE = 6


def _sign_extend(value: int, width: int) -> int:
    """Sign-extend a value and return it as an XLEN-masked integer."""
    sign_bit = 1 << (width - 1)
    mask = (1 << width) - 1
    value &= mask
    if value & sign_bit:
        value -= 1 << width
    return value & MASK_XLEN


def _pack_pipeline_ctrl(fields: Mapping[str, int | bool]) -> int:
    """Pack a pipeline_ctrl_t value."""
    return _pack_struct(PIPELINE_CTRL_FIELDS, fields)


def _pack_pd_to_id(fields: Mapping[str, int | bool]) -> int:
    """Pack a from_pd_to_id_t value."""
    return _pack_struct(PD_TO_ID_FIELDS, fields)


def _drive_pipeline_ctrl(dut: Any, fields: Mapping[str, int | bool]) -> None:
    """Drive packed pipeline control inputs."""
    dut.i_pipeline_ctrl.value = _pack_pipeline_ctrl(fields)


def _drive_pd_packet(
    dut: Any,
    fields: Mapping[str, int | bool],
    *,
    slot2: bool = False,
) -> None:
    """Drive one packed PD-to-ID input packet with idle-safe defaults."""
    instruction = int(fields.get("instruction", NOP_INSTR))
    packet = {
        "program_counter": 0,
        "instruction": instruction,
        "source_reg_1_early": (instruction >> 15) & 0x1F,
        "source_reg_2_early": (instruction >> 20) & 0x1F,
        "illegal_instruction": False,
        "btb_predicted_taken": False,
        "btb_predicted_target": 0,
        "ras_checkpoint_tos": 0,
        "ras_checkpoint_valid_count": 0,
        "ras_checkpoint_top": 0,
        "bp_dir_idx": 0,
    }
    packet.update(fields)
    value = _pack_pd_to_id(packet)
    if slot2:
        dut.i_from_pd_to_id_2.value = value
    else:
        dut.i_from_pd_to_id.value = value


def _read_id_packet(dut: Any, *, slot2: bool = False) -> dict[str, int | bool]:
    """Read and unpack one ID-to-EX output packet."""
    signal = dut.o_from_id_to_ex_2 if slot2 else dut.o_from_id_to_ex
    return _unpack_struct(ID_TO_EX_FIELDS, int(signal.value))


def _pack_i(*, imm: int, rs1: int, funct3: int, rd: int, opcode: int) -> int:
    """Pack an I-type instruction."""
    return (
        ((imm & 0xFFF) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 0x7) << 12)
        | ((rd & 0x1F) << 7)
        | (opcode & 0x7F)
    )


def _pack_s(*, imm: int, rs2: int, rs1: int, funct3: int, opcode: int) -> int:
    """Pack an S-type instruction."""
    return (
        (((imm >> 5) & 0x7F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 0x7) << 12)
        | ((imm & 0x1F) << 7)
        | (opcode & 0x7F)
    )


def _pack_b(*, imm: int, rs2: int, rs1: int, funct3: int, opcode: int) -> int:
    """Pack a B-type instruction."""
    offset = imm & 0x1FFF
    return (
        (((offset >> 12) & 0x1) << 31)
        | (((offset >> 5) & 0x3F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 0x7) << 12)
        | (((offset >> 1) & 0xF) << 8)
        | (((offset >> 11) & 0x1) << 7)
        | (opcode & 0x7F)
    )


def _pack_j(*, imm: int, rd: int, opcode: int) -> int:
    """Pack a J-type instruction."""
    offset = imm & 0x1FFFFF
    return (
        (((offset >> 20) & 0x1) << 31)
        | (((offset >> 1) & 0x3FF) << 21)
        | (((offset >> 11) & 0x1) << 20)
        | (((offset >> 12) & 0xFF) << 12)
        | ((rd & 0x1F) << 7)
        | (opcode & 0x7F)
    )


def _pack_r(
    *,
    funct7: int,
    rs2: int,
    rs1: int,
    funct3: int,
    rd: int,
    opcode: int,
) -> int:
    """Pack an R-type instruction."""
    return (
        ((funct7 & 0x7F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 0x7) << 12)
        | ((rd & 0x1F) << 7)
        | (opcode & 0x7F)
    )


def _pack_r4(
    *,
    rs3: int,
    fmt: int,
    rs2: int,
    rs1: int,
    rm: int,
    rd: int,
    opcode: int,
) -> int:
    """Pack an R4-type floating-point fused-operation instruction."""
    return (
        ((rs3 & 0x1F) << 27)
        | ((fmt & 0x3) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((rm & 0x7) << 12)
        | ((rd & 0x1F) << 7)
        | (opcode & 0x7F)
    )


async def _settle() -> None:
    """Let combinational outputs settle."""
    await Timer(1, unit="ns")


async def _advance_cycle(dut: Any) -> None:
    """Advance one clock edge and let registered outputs settle."""
    await RisingEdge(dut.i_clk)
    await _settle()


def _clear_inputs(dut: Any) -> None:
    """Drive all ID-stage inputs to safe idle values."""
    _drive_pipeline_ctrl(dut, {})
    _drive_pd_packet(dut, {})
    _drive_pd_packet(dut, {}, slot2=True)
    dut.i_pd_redirect.value = 0
    dut.i_pd_redirect_taken.value = 1
    dut.i_pd_redirect_target.value = 0
    dut.i_pd_redirect_slot2.value = 0
    dut.i_mstatus_fs_off.value = 0
    dut.i_mstatus_vs_off.value = 1
    dut.i_cbo_zero_illegal.value = 0
    dut.i_cbo_cf_illegal.value = 0
    dut.i_cbo_inval_illegal.value = 0
    dut.i_cbo_inval_flush.value = 0
    dut.i_wrs_nto_illegal.value = 0
    dut.i_priv_is_u.value = 0
    if RVY:
        dut.i_rvy_fetch_cheri.value = 0
        dut.i_rvy_fetch_cheri_2.value = 0
    if RVY_HYBRID:
        # Capability Pointer Mode with the Y enable set: the purecap decode.
        dut.i_rvy_int_mode.value = 0
        dut.i_rvy_y_enabled.value = 1


async def _setup_test(dut: Any) -> None:
    """Start the clock, reset the ID stage, and clear inputs."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    _drive_pipeline_ctrl(dut, {"reset": True})
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    _drive_pipeline_ctrl(dut, {})
    await _settle()


def _assert_control_nop(packet: Mapping[str, int | bool]) -> None:
    """Assert that an ID output packet has an idle decoded instruction."""
    assert packet["instruction"] == NOP_INSTR
    assert packet["instruction_operation"] == ADDI
    assert packet["is_load_instruction"] is False
    assert packet["is_branch_or_jump"] is False
    assert packet["is_jump_and_link"] is False
    assert packet["is_jump_and_link_register"] is False
    assert packet["is_illegal_instruction"] is False
    assert packet["btb_predicted_taken"] is False
    assert packet["has_int_dest"] is False
    assert packet["has_fp_dest"] is False
    assert packet["uses_int_rs1"] is False
    assert packet["uses_int_rs2"] is False
    assert packet["uses_fp_rs1"] is False
    assert packet["uses_fp_rs2"] is False
    assert packet["uses_fp_rs3"] is False
    assert packet["is_real"] is False


@cocotb.test()
async def test_reset_outputs_nops_and_clears_control_metadata(dut: Any) -> None:
    """Reset inserts decoded NOPs and clears valid control metadata in both slots."""
    await _setup_test(dut)

    _assert_control_nop(_read_id_packet(dut))
    _assert_control_nop(_read_id_packet(dut, slot2=True))


@cocotb.test()
async def test_add_decodes_int_sources(dut: Any) -> None:
    """ADD decodes as an integer op that reads rs1 and rs2."""
    await _setup_test(dut)
    instruction = _pack_r(funct7=0, rs2=12, rs1=11, funct3=0, rd=10, opcode=OPC_OP)

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": instruction,
        },
    )
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["program_counter"] == BASE_PC
    assert packet["instruction"] == instruction
    assert packet["instruction_operation"] == ADD
    assert packet["rs_type"] == RS_INT
    assert packet["has_int_dest"] is True
    assert packet["has_fp_dest"] is False
    assert packet["uses_int_rs1"] is True
    assert packet["uses_int_rs2"] is True
    assert packet["is_real"] is True


@cocotb.test()
async def test_load_and_slot2_store_decode_independently(dut: Any) -> None:
    """Slot 1 can decode a load while slot 2 independently decodes a store."""
    await _setup_test(dut)
    load = _pack_i(imm=-16, rs1=8, funct3=0b010, rd=9, opcode=OPC_LOAD)
    store = _pack_s(imm=20, rs2=6, rs1=5, funct3=0b010, opcode=OPC_STORE)

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": load,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": store,
        },
        slot2=True,
    )
    await _advance_cycle(dut)

    load_packet = _read_id_packet(dut)
    assert load_packet["instruction_operation"] == LW
    assert load_packet["immediate_i_type"] == _sign_extend(-16, 12)
    assert load_packet["is_load_instruction"] is True
    assert load_packet["is_load_unsigned"] is False
    assert load_packet["rs_type"] == RS_MEM
    assert load_packet["has_int_dest"] is True
    assert load_packet["uses_int_rs1"] is True
    assert load_packet["uses_int_rs2"] is False

    store_packet = _read_id_packet(dut, slot2=True)
    assert store_packet["program_counter"] == BASE_PC + 4
    assert store_packet["instruction_operation"] == SW
    assert store_packet["immediate_s_type"] == 20
    assert store_packet["rs_type"] == RS_MEM
    assert store_packet["is_int_store"] is True
    assert store_packet["has_int_dest"] is False
    assert store_packet["uses_int_rs1"] is True
    assert store_packet["uses_int_rs2"] is True


@cocotb.test()
async def test_integer_load_widths_in_both_slots(dut: Any) -> None:
    """ID carries the width in funct3 and rejects LOAD/111 despite its raw flags."""
    await _setup_test(dut)
    # LB, LH, LW, LD, LBU, LHU, LWU, reserved. Dispatch uses the low two
    # funct3 bits as log2(bytes) only for an instruction that survives ID.
    widths = (1, 2, 4, 8, 1, 2, 4, None)
    for first in range(8):
        pair = (first, 7 - first)
        for slot, funct3 in enumerate(pair):
            load = _pack_i(imm=-1, rs1=8, funct3=funct3, rd=9, opcode=OPC_LOAD)
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC + 4 * slot, "instruction": load},
                slot2=bool(slot),
            )
        await _advance_cycle(dut)
        for slot, funct3 in enumerate(pair):
            packet = _read_id_packet(dut, slot2=bool(slot))
            width = widths[funct3]
            assert packet["is_load_instruction"]
            assert packet["is_load_unsigned"] == (funct3 in (4, 5, 6, 7))
            assert packet["is_illegal_instruction"] == (width is None)
            assert packet["needs_lq"] == (width is not None)
            if width is not None:
                assert packet["instruction_operation"] == LW
                assert 1 << ((packet["instruction"] >> 12) & 3) == width


@cocotb.test()
async def test_program_nop_is_real_and_bubble_is_not(dut: Any) -> None:
    """A NOP in the program is a real instruction in both slots; a bubble is not.

    is_real decides dispatch, so a real NOP dispatches, retires, and counts in
    instret, while an inject_nop bubble never reaches the ROB.
    """
    await _setup_test(dut)
    _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": NOP_INSTR})
    _drive_pd_packet(
        dut, {"program_counter": BASE_PC + 4, "instruction": NOP_INSTR}, slot2=True
    )
    await _advance_cycle(dut)
    for slot2 in (False, True):
        packet = _read_id_packet(dut, slot2=slot2)
        assert packet["instruction"] == NOP_INSTR
        assert packet["is_real"] is True

    for slot2 in (False, True):
        _drive_pd_packet(
            dut,
            {
                "program_counter": BASE_PC + 8,
                "instruction": NOP_INSTR,
                "inject_nop": True,
            },
            slot2=slot2,
        )
    await _advance_cycle(dut)
    for slot2 in (False, True):
        assert _read_id_packet(dut, slot2=slot2)["is_real"] is False


@cocotb.test()
async def test_inject_nop_masks_non_nop_payload_identically_in_both_slots(
    dut: Any,
) -> None:
    """Both registered bubble markers substitute the same architectural NOP."""
    await _setup_test(dut)
    poison = _pack_s(imm=20, rs2=6, rs1=5, funct3=0b010, opcode=OPC_STORE)

    bubble = {
        "program_counter": BASE_PC + 4,
        "instruction": poison,
        "inject_nop": True,
        "is_compressed": True,
        "illegal_instruction": True,
        "fetch_fault": True,
        "fetch_fault_page": True,
        "fetch_fault_hi": True,
        "source_reg_1_early": 0,
        "source_reg_2_early": 0,
    }
    _drive_pd_packet(dut, bubble)
    _drive_pd_packet(dut, bubble, slot2=True)
    await _advance_cycle(dut)

    slot1_packet = _read_id_packet(dut)
    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet == slot1_packet
    assert slot2_packet["program_counter"] == BASE_PC + 4
    assert slot2_packet["instruction"] == NOP_INSTR
    assert slot2_packet["instruction_operation"] == ADDI
    assert slot2_packet["is_int_store"] is False
    assert slot2_packet["is_real"] is False
    assert slot2_packet["is_illegal_instruction"] is False
    assert slot2_packet["is_fetch_fault"] is False


@cocotb.test()
async def test_pd_redirect_overrides_slot1_btb_metadata_only(dut: Any) -> None:
    """The PD redirect BTB override applies to slot 1 and not slot 2."""
    await _setup_test(dut)
    branch = _pack_b(imm=-8, rs2=2, rs1=1, funct3=0, opcode=OPC_BRANCH)
    slot2_branch = _pack_b(imm=12, rs2=4, rs1=3, funct3=0, opcode=OPC_BRANCH)
    redirect_target = (BASE_PC - 8) & 0xFFFFFFFF

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": branch,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": slot2_branch,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0x12345678,
        },
        slot2=True,
    )
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = redirect_target
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction_operation"] == BEQ
    assert packet["is_branch_or_jump"] is True
    assert packet["branch_target_precomputed"] == redirect_target
    assert packet["btb_predicted_taken"] is True
    assert packet["btb_predicted_target"] == redirect_target
    assert packet["btb_correct_non_jalr"] is True

    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet["instruction_operation"] == BEQ
    assert slot2_packet["branch_target_precomputed"] == BASE_PC + 16
    assert slot2_packet["btb_predicted_taken"] is False
    assert slot2_packet["btb_predicted_target"] == 0x12345678


@cocotb.test()
async def test_slot2_pd_redirect_overrides_slot2_btb_metadata_only(dut: Any) -> None:
    """A slot-2 PD redirect gives slot 2 the taken prediction and leaves slot 1."""
    await _setup_test(dut)
    addi = 0x00108093  # addi x1, x1, 1
    slot2_jal = 0x0400006F  # jal x0, +64
    redirect_target = (BASE_PC + 4 + 64) & 0xFFFFFFFF

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": addi,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0x0BADF00C,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": slot2_jal,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0,
        },
        slot2=True,
    )
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = redirect_target
    dut.i_pd_redirect_slot2.value = 1
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["btb_predicted_taken"] is False
    assert packet["btb_predicted_target"] == 0x0BADF00C

    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet["is_jump_and_link"] is True
    assert slot2_packet["btb_predicted_taken"] is True
    assert slot2_packet["btb_predicted_target"] == redirect_target
    assert slot2_packet["btb_correct_non_jalr"] is True


@cocotb.test()
async def test_pd_not_taken_redirect_clears_slot1_btb_taken(dut: Any) -> None:
    """A not-taken PD redirect clears slot 1's taken flag and keeps its target.

    The redirect target is the fall-through, which only fetch uses; a branch
    predicted not taken never compares its target.
    """
    await _setup_test(dut)
    branch = _pack_b(imm=-8, rs2=2, rs1=1, funct3=0, opcode=OPC_BRANCH)
    btb_target = (BASE_PC - 8) & 0xFFFFFFFF

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": branch,
            "btb_predicted_taken": True,
            "btb_predicted_target": btb_target,
        },
    )
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_taken.value = 0
    dut.i_pd_redirect_target.value = BASE_PC + 4
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction_operation"] == BEQ
    assert packet["btb_predicted_taken"] is False
    assert packet["btb_predicted_target"] == btb_target


@cocotb.test()
async def test_slot2_pd_taken_branch_redirect_overrides_slot2_only(dut: Any) -> None:
    """A slot-2 taken conditional-branch PD redirect sets slot 2's target and taken flag."""
    await _setup_test(dut)
    addi = 0x00108093  # addi x1, x1, 1
    slot2_branch = _pack_b(imm=32, rs2=2, rs1=1, funct3=0, opcode=OPC_BRANCH)
    redirect_target = (BASE_PC + 4 + 32) & 0xFFFFFFFF

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": addi,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0x11112222,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": slot2_branch,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0x33334444,
        },
        slot2=True,
    )
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_taken.value = 1
    dut.i_pd_redirect_target.value = redirect_target
    dut.i_pd_redirect_slot2.value = 1
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["btb_predicted_taken"] is False
    assert packet["btb_predicted_target"] == 0x11112222

    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet["instruction_operation"] == BEQ
    assert slot2_packet["branch_target_precomputed"] == redirect_target
    assert slot2_packet["btb_predicted_taken"] is True
    assert slot2_packet["btb_predicted_target"] == redirect_target
    assert slot2_packet["btb_correct_non_jalr"] is True


@cocotb.test()
async def test_slot2_pd_not_taken_veto_clears_slot2_taken_keeps_target(
    dut: Any,
) -> None:
    """A slot-2 not-taken PD redirect clears slot 2's taken flag, keeps its target, and leaves slot 1 untouched."""
    await _setup_test(dut)
    addi = 0x00108093  # addi x1, x1, 1
    slot2_branch = _pack_b(imm=-8, rs2=2, rs1=1, funct3=0, opcode=OPC_BRANCH)
    slot2_btb_target = (BASE_PC + 4 - 8) & 0xFFFFFFFF

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": addi,
            "btb_predicted_taken": False,
            "btb_predicted_target": 0x55556666,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": slot2_branch,
            "btb_predicted_taken": True,
            "btb_predicted_target": slot2_btb_target,
        },
        slot2=True,
    )
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_taken.value = 0
    dut.i_pd_redirect_target.value = BASE_PC + 8
    dut.i_pd_redirect_slot2.value = 1
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["btb_predicted_taken"] is False
    assert packet["btb_predicted_target"] == 0x55556666

    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet["instruction_operation"] == BEQ
    assert slot2_packet["btb_predicted_taken"] is False
    assert slot2_packet["btb_predicted_target"] == slot2_btb_target


@cocotb.test()
async def test_jal_and_slot2_jalr_ras_precompute(dut: Any) -> None:
    """JAL/JALR decode precomputes branch-prediction and RAS metadata."""
    await _setup_test(dut)
    jal = _pack_j(imm=0x100, rd=1, opcode=OPC_JAL)
    jalr_return = _pack_i(imm=0, rs1=1, funct3=0, rd=0, opcode=OPC_JALR)
    jal_target = BASE_PC + 0x100
    btb_target = 0x80003000

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": jal,
            "btb_predicted_taken": True,
            "btb_predicted_target": jal_target,
            "ras_checkpoint_tos": 11,
            "ras_checkpoint_valid_count": 12,
            "ras_checkpoint_top": 0x80004004,
        },
    )
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": jalr_return,
            "btb_predicted_taken": True,
            "btb_predicted_target": btb_target,
            "ras_checkpoint_tos": 13,
            "ras_checkpoint_valid_count": 16,
            "ras_checkpoint_top": 0x80005004,
        },
        slot2=True,
    )
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction_operation"] == JAL
    assert packet["rs_type"] == RS_NONE
    assert packet["is_jump_and_link"] is True
    assert packet["is_ras_call"] is True
    assert packet["jal_target_precomputed"] == jal_target
    assert packet["btb_correct_non_jalr"] is True
    assert packet["ras_checkpoint_tos"] == 11
    assert packet["ras_checkpoint_valid_count"] == 12
    assert packet["ras_checkpoint_top"] == 0x80004004

    slot2_packet = _read_id_packet(dut, slot2=True)
    assert slot2_packet["instruction_operation"] == JALR
    assert slot2_packet["is_jump_and_link_register"] is True
    assert slot2_packet["is_ras_return"] is True
    assert slot2_packet["is_ras_call"] is False
    assert slot2_packet["btb_predicted_target"] == btb_target
    assert slot2_packet["ras_checkpoint_tos"] == 13
    assert slot2_packet["ras_checkpoint_valid_count"] == 16
    assert slot2_packet["ras_checkpoint_top"] == 0x80005004


@cocotb.test()
async def test_illegal_pd_input_clears_operand_classification(dut: Any) -> None:
    """PD illegal indication is merged into ID illegal and clears operand flags."""
    await _setup_test(dut)
    instruction = _pack_r(funct7=0, rs2=12, rs1=11, funct3=0, rd=10, opcode=OPC_OP)

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": instruction,
            "illegal_instruction": True,
        },
    )
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction"] == instruction
    assert packet["is_illegal_instruction"] is True
    assert packet["rs_type"] == RS_INT
    assert packet["has_int_dest"] is False
    assert packet["has_fp_dest"] is False
    assert packet["uses_int_rs1"] is False
    assert packet["uses_int_rs2"] is False
    assert packet["uses_fp_rs1"] is False
    assert packet["uses_fp_rs2"] is False
    assert packet["uses_fp_rs3"] is False
    assert packet["is_real"] is True


# PAUSE is exactly 0x0100000F. The other words are FENCE encodings: four that
# differ from it in one field (fence r,0 = 0x0200000F with pred=R, fence 0,0,
# and pred=W with rd or rs1 nonzero), plus fence rw,rw and fence.tso.
PAUSE_INSTR = 0x0100000F
FENCE_LOOKALIKES = (
    0x0200000F,
    0x0330000F,
    0x8330000F,
    0x0000000F,
    0x0100008F,
    0x0100800F,
)


@cocotb.test()
async def test_only_exact_pause_decodes_as_pause(dut: Any) -> None:
    """0x0100000F is PAUSE, a no-operand INT_RS op; every other FENCE word is a FENCE."""
    await _setup_test(dut)

    for fence_word in FENCE_LOOKALIKES:
        for pause_slot2 in (False, True):
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC, "instruction": PAUSE_INSTR},
                slot2=pause_slot2,
            )
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC + 4, "instruction": fence_word},
                slot2=not pause_slot2,
            )
            await _advance_cycle(dut)

            pause = _read_id_packet(dut, slot2=pause_slot2)
            assert pause["instruction_operation"] == PAUSE
            assert pause["rs_type"] == RS_INT
            assert pause["is_fence"] is False
            assert pause["is_fence_i"] is False
            assert pause["is_illegal_instruction"] is False
            assert pause["has_int_dest"] is False
            assert pause["uses_int_rs1"] is False
            assert pause["uses_int_rs2"] is False
            assert pause["is_real"] is True

            fence = _read_id_packet(dut, slot2=not pause_slot2)
            assert fence["instruction_operation"] == FENCE, hex(fence_word)
            assert fence["rs_type"] == RS_MEM, hex(fence_word)
            assert fence["is_fence"] is True, hex(fence_word)
            assert fence["is_illegal_instruction"] is False, hex(fence_word)


@cocotb.test()
async def test_fetch_fault_with_nop_bytes_is_dispatched_in_either_slot(
    dut: Any,
) -> None:
    """A fetch fault reaches dispatch even when its bytes decode as a NOP, in either slot."""
    await _setup_test(dut)

    for fault_slot2 in (False, True):
        _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": NOP_INSTR})
        _drive_pd_packet(
            dut,
            {"program_counter": BASE_PC + 4, "instruction": NOP_INSTR},
            slot2=True,
        )
        _drive_pd_packet(
            dut,
            {
                "program_counter": BASE_PC + (4 if fault_slot2 else 0),
                "instruction": NOP_INSTR,
                "fetch_fault": True,
            },
            slot2=fault_slot2,
        )
        await _advance_cycle(dut)

        fault = _read_id_packet(dut, slot2=fault_slot2)
        assert fault["is_fetch_fault"] is True
        assert fault["is_real"] is True
        other = _read_id_packet(dut, slot2=not fault_slot2)
        assert other["is_fetch_fault"] is False
        assert other["is_real"] is True  # a NOP in the program is real


@cocotb.test()
async def test_fetch_fault_reads_no_source_register(dut: Any) -> None:
    """A fetch fault's garbage rs1 field creates no INT_RS source dependency."""
    await _setup_test(dut)
    add = _pack_r(funct7=0, rs2=12, rs1=11, funct3=0, rd=10, opcode=OPC_OP)

    for page_fault in (False, True):
        for slot2 in (False, True):
            _drive_pd_packet(
                dut,
                {
                    "program_counter": BASE_PC,
                    "instruction": add,
                    "fetch_fault": True,
                    "fetch_fault_page": page_fault,
                },
                slot2=slot2,
            )
            await _advance_cycle(dut)

            packet = _read_id_packet(dut, slot2=slot2)
            assert packet["is_fetch_fault"] is True
            assert packet["rs_type"] == RS_INT
            assert packet["has_int_dest"] is False
            assert packet["uses_int_rs1"] is False
            assert packet["uses_int_rs2"] is False
            assert packet["uses_fp_rs1"] is False
            _drive_pd_packet(dut, {}, slot2=slot2)


@cocotb.test()
async def test_fs_off_decodes_fp_instructions_as_illegal(dut: Any) -> None:
    """While mstatus.FS is Off, F/D instructions in either slot take the illegal class."""
    await _setup_test(dut)
    flw = _pack_i(imm=8, rs1=10, funct3=0b010, rd=3, opcode=OPC_LOAD_FP)
    fadd = _pack_r(funct7=0, rs2=2, rs1=1, funct3=0, rd=4, opcode=OPC_OP_FP)
    fmadd = _pack_r4(rs3=7, fmt=0, rs2=6, rs1=5, rm=0, rd=4, opcode=OPC_FMADD)
    add = _pack_r(funct7=0, rs2=12, rs1=11, funct3=0, rd=10, opcode=OPC_OP)

    for fp_instr in (flw, fadd, fmadd):
        for fp_slot2 in (False, True):
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC, "instruction": fp_instr},
                slot2=fp_slot2,
            )
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC + 4, "instruction": add},
                slot2=not fp_slot2,
            )
            dut.i_mstatus_fs_off.value = 1
            await _advance_cycle(dut)

            packet = _read_id_packet(dut, slot2=fp_slot2)
            assert packet["is_illegal_instruction"] is True, hex(fp_instr)
            assert packet["is_fp_instruction"] is True
            assert packet["rs_type"] == RS_INT
            assert packet["has_int_dest"] is False
            assert packet["has_fp_dest"] is False
            assert packet["has_fp_flags"] is False
            assert packet["uses_int_rs1"] is False
            assert packet["uses_fp_rs1"] is False
            assert packet["uses_fp_rs2"] is False
            assert packet["uses_fp_rs3"] is False
            assert packet["is_real"] is True
            # The FS=Off FLW takes no load-queue entry, so dispatch never
            # waits for one.
            assert packet["needs_lq"] is False and packet["needs_sq"] is False
            other = _read_id_packet(dut, slot2=not fp_slot2)
            assert other["is_illegal_instruction"] is False
            assert other["instruction_operation"] == ADD
            assert other["uses_int_rs1"] is True

    # FS on again: the same instructions decode normally.
    dut.i_mstatus_fs_off.value = 0
    _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": flw})
    _drive_pd_packet(
        dut, {"program_counter": BASE_PC + 4, "instruction": fadd}, slot2=True
    )
    await _advance_cycle(dut)
    load = _read_id_packet(dut)
    assert load["is_illegal_instruction"] is False
    assert load["instruction_operation"] == FLW
    assert load["rs_type"] == RS_MEM
    assert load["has_fp_dest"] is True
    assert load["uses_int_rs1"] is True
    assert load["needs_lq"] is True and load["needs_sq"] is False
    compute = _read_id_packet(dut, slot2=True)
    assert compute["is_illegal_instruction"] is False
    assert compute["instruction_operation"] == FADD_S
    assert compute["rs_type"] == RS_FP
    assert compute["has_fp_flags"] is True


@cocotb.test()
async def test_memory_queue_needs_follow_the_operand_class(dut: Any) -> None:
    """Loads, LR and AMOs need a load-queue entry, stores and SC a store-queue one.

    An illegal instruction, a fetch fault and a bubble take no entry,
    whatever their bytes decode as.
    """
    await _setup_test(dut)
    load = _pack_i(imm=-16, rs1=8, funct3=0b011, rd=9, opcode=OPC_LOAD)
    store = _pack_s(imm=20, rs2=6, rs1=5, funct3=0b011, opcode=OPC_STORE)
    lr_w = _pack_r(funct7=0b0001000, rs2=0, rs1=5, funct3=0b010, rd=6, opcode=OPC_AMO)
    sc_w = _pack_r(funct7=0b0001100, rs2=7, rs1=5, funct3=0b010, rd=6, opcode=OPC_AMO)
    amoadd_d = _pack_r(
        funct7=0b0000000, rs2=7, rs1=5, funct3=0b011, rd=6, opcode=OPC_AMO
    )
    cases: tuple[tuple[str, int, dict[str, bool], tuple[bool, bool]], ...] = (
        ("ld", load, {}, (True, False)),
        ("sd", store, {}, (False, True)),
        ("lr.w", lr_w, {}, (True, False)),
        ("sc.w", sc_w, {}, (False, True)),
        ("amoadd.d", amoadd_d, {}, (True, False)),
        ("illegal ld", load, {"illegal_instruction": True}, (False, False)),
        ("faulting sd", store, {"fetch_fault": True}, (False, False)),
        ("faulting lr.w", lr_w, {"fetch_fault": True}, (False, False)),
        ("faulting sc.w", sc_w, {"fetch_fault": True}, (False, False)),
        ("faulting amoadd.d", amoadd_d, {"fetch_fault": True}, (False, False)),
        ("bubble ld", load, {"inject_nop": True}, (False, False)),
    )
    for name, instruction, extra, (needs_lq, needs_sq) in cases:
        for slot2 in (False, True):
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC, "instruction": instruction, **extra},
                slot2=slot2,
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
            await _advance_cycle(dut)
            packet = _read_id_packet(dut, slot2=slot2)
            assert packet["needs_lq"] is needs_lq, f"{name} slot2={slot2}: needs_lq"
            assert packet["needs_sq"] is needs_sq, f"{name} slot2={slot2}: needs_sq"
            if extra.get("fetch_fault"):
                assert packet["is_real"] and packet["is_fetch_fault"]
                assert packet["instruction"] == NOP_INSTR
                assert packet["instruction_operation"] == ADDI
                assert not packet["is_amo_instruction"]
                assert not packet["is_lr"] and not packet["is_sc"]
            elif instruction & 0x7F == OPC_AMO:
                assert packet["is_amo_instruction"]


@cocotb.test()
async def test_cbo_zero_class_and_cbze_gate(dut: Any) -> None:
    """cbo.zero decodes as a store-queue store of rs1; the CBZE gate makes it illegal.

    With i_cbo_zero_illegal set, cbo.zero in either slot takes the neutral
    illegal class and no store-queue entry. Unassigned CBO encodings and a
    nonzero rd stay illegal whatever the gate.
    """
    await _setup_test(dut)
    cbo_zero = _pack_i(imm=4, rs1=5, funct3=0b010, rd=0, opcode=0b0001111)
    cbo_clean = _pack_i(imm=3, rs1=5, funct3=0b010, rd=0, opcode=0b0001111)
    cbo_zero_rd = _pack_i(imm=4, rs1=5, funct3=0b010, rd=3, opcode=0b0001111)
    cbo_op = _INSTR_OPS["CBO_ZERO"]

    for gate in (0, 1):
        for slot2 in (False, True):
            _drive_pd_packet(
                dut, {"program_counter": BASE_PC, "instruction": cbo_zero}, slot2=slot2
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
            dut.i_cbo_zero_illegal.value = gate
            await _advance_cycle(dut)
            packet = _read_id_packet(dut, slot2=slot2)
            if gate:
                assert packet["is_illegal_instruction"] is True, f"slot2={slot2}"
                assert packet["rs_type"] == RS_INT
                assert packet["is_int_store"] is False
                assert packet["needs_sq"] is False and packet["needs_lq"] is False
                assert packet["uses_int_rs1"] is False
            else:
                assert packet["is_illegal_instruction"] is False, f"slot2={slot2}"
                assert packet["instruction_operation"] == cbo_op
                assert packet["rs_type"] == RS_MEM
                assert packet["is_int_store"] is True
                assert packet["needs_sq"] is True and packet["needs_lq"] is False
                assert packet["uses_int_rs1"] is True
                assert packet["uses_int_rs2"] is False
                assert packet["has_int_dest"] is False

    dut.i_cbo_zero_illegal.value = 0
    for raw in (cbo_clean, cbo_zero_rd):
        _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": raw})
        _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=True)
        await _advance_cycle(dut)
        packet = _read_id_packet(dut)
        assert packet["is_illegal_instruction"] is True, hex(raw)
        assert packet["needs_sq"] is False


@cocotb.test()
async def test_fs_off_leaves_bubbles_legal(dut: Any) -> None:
    """A bubble whose raw bits are an F/D instruction decodes as the same NOP whatever FS is."""
    await _setup_test(dut)
    flw = _pack_i(imm=8, rs1=10, funct3=0b010, rd=3, opcode=OPC_LOAD_FP)
    fmadd = _pack_r4(rs3=7, fmt=0, rs2=6, rs1=5, rm=0, rd=4, opcode=OPC_FMADD)

    for raw in (flw, fmadd):
        packets = {}
        for fs_off in (1, 0):
            bubble = {
                "program_counter": BASE_PC,
                "instruction": raw,
                "inject_nop": True,
            }
            _drive_pd_packet(dut, bubble)
            _drive_pd_packet(
                dut, {**bubble, "program_counter": BASE_PC + 4}, slot2=True
            )
            dut.i_mstatus_fs_off.value = fs_off
            await _advance_cycle(dut)
            packets[fs_off] = (_read_id_packet(dut), _read_id_packet(dut, slot2=True))

        for packet in packets[1]:
            assert packet["instruction"] == NOP_INSTR, hex(raw)
            assert packet["instruction_operation"] == ADDI
            assert packet["is_illegal_instruction"] is False, hex(raw)
            assert packet["is_fp_instruction"] is False
            assert packet["is_fp_load"] is False
            assert packet["rs_type"] == RS_INT
            assert packet["has_int_dest"] is True
            assert packet["has_fp_dest"] is False
            assert packet["uses_int_rs1"] is True
            assert packet["uses_fp_rs1"] is False
            assert packet["is_real"] is False
        assert packets[1] == packets[0], hex(raw)
    dut.i_mstatus_fs_off.value = 0


@cocotb.test()
async def test_flush_clears_control_and_stall_holds_outputs(dut: Any) -> None:
    """Flush clears decoded control fields, and stall holds registered outputs."""
    await _setup_test(dut)
    add = _pack_r(funct7=0, rs2=12, rs1=11, funct3=0, rd=10, opcode=OPC_OP)
    load = _pack_i(imm=4, rs1=8, funct3=0b010, rd=9, opcode=OPC_LOAD)

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": add,
        },
    )
    await _advance_cycle(dut)
    held_packet = _read_id_packet(dut)

    _drive_pipeline_ctrl(dut, {"stall": True})
    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC + 4,
            "instruction": load,
        },
    )
    await _advance_cycle(dut)
    assert _read_id_packet(dut) == held_packet

    _drive_pipeline_ctrl(dut, {"flush": True})
    await _advance_cycle(dut)

    _assert_control_nop(_read_id_packet(dut))
    _assert_control_nop(_read_id_packet(dut, slot2=True))


@cocotb.test()
async def test_fp_fma_decodes_fp_sources(dut: Any) -> None:
    """FMADD.S decodes FP routing and reads three FP sources."""
    await _setup_test(dut)
    instruction = _pack_r4(
        rs3=7,
        fmt=0,
        rs2=6,
        rs1=5,
        rm=1,
        rd=4,
        opcode=OPC_FMADD,
    )

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": instruction,
        },
    )
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction_operation"] == FMADD_S
    assert packet["rs_type"] == RS_FP
    assert packet["is_fp_instruction"] is True
    assert packet["fp_rm"] == 1
    assert packet["has_fp_dest"] is True
    assert packet["has_fp_flags"] is True
    assert packet["uses_fp_rs1"] is True
    assert packet["uses_fp_rs2"] is True
    assert packet["uses_fp_rs3"] is True


@cocotb.test()
async def test_pc_relative_precompute_for_auipc_and_fetch_faults(dut: Any) -> None:
    """ID precomputes AUIPC's PC + imm_u and a fetch fault's xtval for the RS immediate."""
    await _setup_test(dut)
    xlen_mask = (1 << XLEN) - 1
    auipc = ((0xFFFFF & 0xFFFFF) << 12) | (3 << 7) | OPC_AUIPC  # imm_u = -4096
    _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": auipc})
    await _advance_cycle(dut)

    packet = _read_id_packet(dut)
    assert packet["instruction_operation"] == AUIPC
    assert packet["pc_relative_precomputed"] == (BASE_PC - 0x1000) & xlen_mask

    # Fetch-fault pseudo-op: the xtval is the PC, or PC + 2 when only the
    # second halfword of a page-straddling instruction faulted.
    for hi, expected in ((False, BASE_PC), (True, BASE_PC + 2)):
        _drive_pd_packet(
            dut,
            {
                "program_counter": BASE_PC,
                "instruction": auipc,
                "fetch_fault": True,
                "fetch_fault_hi": hi,
            },
        )
        await _advance_cycle(dut)
        packet = _read_id_packet(dut)
        assert packet["is_fetch_fault"] is True
        assert packet["pc_relative_precomputed"] == expected & xlen_mask

    # The fault substitutes a NOP for decode. Its B displacement is zero,
    # even when the fault address (second halfword) wraps to zero.
    pc = MASK_XLEN - 1
    for page in (False, True):
        for hi in (False, True):
            for prediction in (pc, 0):
                _drive_pd_packet(
                    dut,
                    {
                        "program_counter": pc,
                        "instruction": _pack_j(imm=-2, rd=1, opcode=OPC_JAL),
                        "fetch_fault": True,
                        "fetch_fault_page": page,
                        "fetch_fault_hi": hi,
                        "btb_predicted_target": prediction,
                    },
                )
                await _advance_cycle(dut)
                packet = _read_id_packet(dut)
                assert (
                    packet["is_fetch_fault"] and packet["is_fetch_fault_page"] == page
                )
                assert packet["pc_relative_precomputed"] == (0 if hi else pc)
                assert packet["btb_correct_non_jalr"] == (prediction == pc)


@cocotb.test()
async def test_btb_target_check_for_direct_branches(dut: Any) -> None:
    """The BTB prediction is compared against the precomputed direct target."""
    await _setup_test(dut)
    branch = _pack_b(imm=16, rs2=2, rs1=1, funct3=0, opcode=OPC_BRANCH)
    target = BASE_PC + 16

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": branch,
            "btb_predicted_taken": True,
            "btb_predicted_target": target,
        },
    )
    await _advance_cycle(dut)
    packet = _read_id_packet(dut)
    assert packet["branch_target_precomputed"] == target
    assert packet["btb_correct_non_jalr"] is True

    _drive_pd_packet(
        dut,
        {
            "program_counter": BASE_PC,
            "instruction": branch,
            "btb_predicted_taken": True,
            "btb_predicted_target": target + 8,
        },
    )
    await _advance_cycle(dut)
    packet = _read_id_packet(dut)
    assert packet["btb_correct_non_jalr"] is False


def _mop_r(n: int, rd: int, rs1: int) -> int:
    """Encode Zimop MOP.R.n: 1 n[4] 00 n[3:2] 0111 n[1:0] rs1 100 rd 1110011."""
    funct12 = (
        (1 << 11)
        | (((n >> 4) & 1) << 10)
        | (((n >> 2) & 3) << 6)
        | (0b0111 << 2)
        | (n & 3)
    )
    return _pack_i(imm=funct12, rs1=rs1, funct3=0b100, rd=rd, opcode=0b1110011)


def _mop_rr(n: int, rd: int, rs1: int, rs2: int) -> int:
    """Encode Zimop MOP.RR.n: 1 n[2] 00 n[1:0] 1 rs2 rs1 100 rd 1110011."""
    funct7 = (1 << 6) | (((n >> 2) & 1) << 5) | ((n & 3) << 1) | 1
    return _pack_r(
        funct7=funct7, rs2=rs2, rs1=rs1, funct3=0b100, rd=rd, opcode=0b1110011
    )


@cocotb.test()
async def test_zimop_and_zihintntl_decode(dut: Any) -> None:
    """MOP.R.n and MOP.RR.n write zero to rd from INT_RS without operands or CSR access.

    Their funct3=100 SYSTEM neighbours (the hypervisor loads and near misses of
    the MOP masks) stay illegal, and the Zihintntl hints are ADD x0 writes.
    """
    await _setup_test(dut)
    mops = [(f"mop.r.{n}", _mop_r(n, 10, 11)) for n in range(32)]
    mops += [(f"mop.rr.{n}", _mop_rr(n, 12, 13, 14)) for n in range(8)]
    for name, instruction in mops:
        for slot2 in (False, True):
            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC, "instruction": instruction},
                slot2=slot2,
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
            await _advance_cycle(dut)
            packet = _read_id_packet(dut, slot2=slot2)
            where = f"{name} slot2={slot2}"
            assert packet["is_illegal_instruction"] is False, where
            assert packet["instruction_operation"] == _INSTR_OPS["MOP"], where
            assert packet["is_csr_instruction"] is False, where
            assert packet["rs_type"] == RS_INT, where
            assert packet["has_int_dest"] is True, where
            assert packet["uses_int_rs1"] is False, where
            assert packet["uses_int_rs2"] is False, where
            assert packet["needs_sq"] is False and packet["needs_lq"] is False, where

    for name, bad in (
        ("hlv.b", 0x6005C573),
        ("mop.r with bit 28", _mop_r(0, 10, 11) | (1 << 28)),
        ("mop.r with bits 25:22 = 0110", _mop_r(0, 10, 11) & ~(1 << 22)),
        ("mop.rr with bit 31 clear", _mop_rr(0, 10, 11, 12) & ~(1 << 31)),
    ):
        _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": bad})
        _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=True)
        await _advance_cycle(dut)
        packet = _read_id_packet(dut)
        assert packet["is_illegal_instruction"] is True, name
        assert packet["is_csr_instruction"] is False, name

    for rs2, name in ((2, "ntl.p1"), (3, "ntl.pall"), (4, "ntl.s1"), (5, "ntl.all")):
        instruction = _pack_r(
            funct7=0, rs2=rs2, rs1=0, funct3=0, rd=0, opcode=0b0110011
        )
        _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": instruction})
        _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=True)
        await _advance_cycle(dut)
        packet = _read_id_packet(dut)
        assert packet["is_illegal_instruction"] is False, name
        assert packet["instruction_operation"] == _INSTR_OPS["ADD"], name


@cocotb.test()
async def test_extension_encodings_and_operands(dut: Any) -> None:
    """Zfh, Zfa and their adjacent F/D encodings select the right registers.

    Half-precision operations without a member of their own decode to their
    single-precision member, and the I-immediate keeps the format bit.
    """
    await _setup_test(dut)
    # name, funct7, rs2, funct3, first source (f/i/none), second source, FP dest
    cases = [
        ("FMV_X_H", 0x72, 0, 0, "f", False, False),
        ("FMV_H_X", 0x7A, 0, 0, "i", False, True),
        ("FCVT_S_H", 0x20, 2, 0, "f", False, True),
        ("FCVT_D_H", 0x21, 2, 0, "f", False, True),
        ("FCVT_H_S", 0x22, 0, 0, "f", False, True),
        ("FCVT_H_D", 0x22, 1, 0, "f", False, True),
        ("FLI_S", 0x78, 1, 0, "", False, True),
        ("FLI_D", 0x79, 1, 0, "", False, True),
        ("FCVTMOD_W_D", 0x61, 8, 1, "f", False, False),
        ("FMV_X_W", 0x70, 0, 0, "f", False, False),
        ("FMV_X_D", 0x71, 0, 0, "f", False, False),
        ("FMV_W_X", 0x78, 0, 0, "i", False, True),
        ("FMV_D_X", 0x79, 0, 0, "i", False, True),
        ("FCVT_S_D", 0x20, 1, 0, "f", False, True),
        ("FCVT_D_S", 0x21, 0, 0, "f", False, True),
        ("FCVT_W_D", 0x61, 0, 1, "f", False, False),
        ("FLI_H", 0x7A, 1, 0, "", False, True),
        ("FSQRT_S", 0x2E, 0, 0, "f", False, True),
        ("FCLASS_S", 0x72, 0, 1, "f", False, False),
    ]
    for op, base in (("FADD", 0x02), ("FSUB", 0x06), ("FMUL", 0x0A), ("FDIV", 0x0E)):
        cases.append((f"{op}_S", base, 2, 0, "f", True, True))
    for op, sub in (("FSGNJ", 0), ("FSGNJN", 1), ("FSGNJX", 2)):
        cases.append((f"{op}_S", 0x12, 2, sub, "f", True, True))
    for rs2, integer in enumerate(("W", "WU", "L", "LU")):
        cases.append((f"FCVT_{integer}_S", 0x62, rs2, 1, "f", False, False))
        cases.append((f"FCVT_S_{integer}", 0x6A, rs2, 0, "i", False, True))
    for fmt, bit in (("S", 0), ("D", 1), ("S", 2)):
        for op, sub in (("FMIN", 0), ("FMAX", 1), ("FMINM", 2), ("FMAXM", 3)):
            cases.append((f"{op}_{fmt}", 0x14 | bit, 2, sub, "f", True, True))
        for op, sub in (("FLE", 0), ("FLT", 1), ("FEQ", 2), ("FLEQ", 4), ("FLTQ", 5)):
            cases.append((f"{op}_{fmt}", 0x50 | bit, 2, sub, "f", True, False))
        for op, rs2 in (("FROUND", 4), ("FROUNDNX", 5)):
            cases.append((f"{op}_{fmt}", 0x20 | bit, rs2, 0, "f", False, True))
    for slot2 in (False, True):
        for name, funct7, rs2, funct3, first, second, fp_dest in cases:
            word = _pack_r(
                funct7=funct7, rs2=rs2, rs1=8, funct3=funct3, rd=3, opcode=OPC_OP_FP
            )
            for fs_off in (False, True):
                dut.i_mstatus_fs_off.value = fs_off
                _drive_pd_packet(dut, {}, slot2=not slot2)
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
                )
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                assert packet["is_illegal_instruction"] == fs_off, (name, slot2)
                assert packet["has_fp_dest"] == (fp_dest and not fs_off), name
                assert packet["has_int_dest"] == (not fp_dest and not fs_off), name
                assert packet["uses_fp_rs1"] == (first == "f" and not fs_off), name
                assert packet["uses_int_rs1"] == (first == "i" and not fs_off), name
                assert packet["uses_fp_rs2"] == (second and not fs_off), name
                assert not packet["uses_int_rs2"] and not packet["uses_fp_rs3"], name
                if not fs_off:
                    assert packet["instruction_operation"] == _INSTR_OPS[name], name
                    assert packet["rs_type"] == RS_FP, name
                    half = (packet["immediate_i_type"] >> 6) & 1
                    assert half == (funct7 >> 1) & 1, name
    dut.i_mstatus_fs_off.value = 0

    # Reserved neighbors of the half encodings: funct7, rs2, funct3.
    reserved = (
        (0x2E, 1, 0),  # FSQRT.H with rs2 != 0
        (0x22, 2, 0),  # FCVT.H.H
        (0x22, 3, 0),  # FCVT.H.Q
        (0x62, 4, 0),  # FCVT to integer with rs2 > 3
        (0x62, 8, 1),  # FCVTMOD.W.H
        (0x6A, 4, 0),  # FCVT from integer with rs2 > 3
        (0x12, 2, 3),  # FSGNJ.H, FMIN.H and FEQ.H with a reserved funct3
        (0x16, 2, 4),
        (0x52, 2, 3),
        (0x72, 1, 1),  # FCLASS.H with rs2 != 0
        (0x7A, 1, 1),  # FLI.H with funct3 != 0
        (0x7A, 1, 7),
        (0x7A, 2, 0),
    )
    for slot2 in (False, True):
        for funct7, rs2, funct3 in reserved:
            word = _pack_r(
                funct7=funct7, rs2=rs2, rs1=16, funct3=funct3, rd=3, opcode=OPC_OP_FP
            )
            _drive_pd_packet(dut, {}, slot2=not slot2)
            _drive_pd_packet(
                dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
            )
            await _advance_cycle(dut)
            packet = _read_id_packet(dut, slot2=slot2)
            context = (slot2, funct7, rs2, funct3)
            assert packet["is_illegal_instruction"] is True, context
            assert packet["has_fp_dest"] is False, context
            assert packet["has_int_dest"] is False, context
            assert packet["rs_type"] == RS_INT, context


@cocotb.test()
async def test_packed_dots_require_vector(dut: Any) -> None:
    """With VS enabled, VECTOR=0 must reject both mask settings in both slots."""
    await _setup_test(dut)
    dut.i_mstatus_vs_off.value = 0
    for slot2 in (False, True):
        for match in (
            0xA0002057,
            0xA8002057,
            0xB0002057,
            0xB8002057,  # reserved even with vector support
            0xA0006057,
            0xA8006057,
            0xB0006057,
            0xB8006057,
        ):
            for vm in (0, 1):
                word = match | (vm << 25) | (8 << 20) | (16 << 15) | (24 << 7)
                _drive_pd_packet(dut, {}, slot2=not slot2)
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
                )
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                assert packet["is_illegal_instruction"] is True, (slot2, hex(word))
                assert not packet["has_int_dest"] and not packet["has_fp_dest"]


@cocotb.test()
async def test_cbo_mgmt_class_and_gates(dut: Any) -> None:
    """cbo.clean/flush/inval decode as store-queue entries of rs1, gated in ID.

    i_cbo_cf_illegal makes clean and flush illegal, i_cbo_inval_illegal makes
    inval illegal, each with the neutral class and no store-queue entry; the
    gates do not cross. i_cbo_inval_flush decodes inval as CBO_FLUSH. Encodings
    with rd != 0 or funct12 0x003 stay illegal.
    """
    await _setup_test(dut)
    raw = {
        "CBO_INVAL": _pack_i(imm=0, rs1=9, funct3=0b010, rd=0, opcode=0b0001111),
        "CBO_CLEAN": _pack_i(imm=1, rs1=9, funct3=0b010, rd=0, opcode=0b0001111),
        "CBO_FLUSH": _pack_i(imm=2, rs1=9, funct3=0b010, rd=0, opcode=0b0001111),
    }
    for cf_gate, inval_gate, inval_flush in (
        (0, 0, 0),
        (1, 0, 0),
        (0, 1, 0),
        (0, 0, 1),
        (1, 1, 1),
    ):
        for name, instruction in raw.items():
            for slot2 in (False, True):
                _drive_pd_packet(
                    dut,
                    {"program_counter": BASE_PC, "instruction": instruction},
                    slot2=slot2,
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                dut.i_cbo_cf_illegal.value = cf_gate
                dut.i_cbo_inval_illegal.value = inval_gate
                dut.i_cbo_inval_flush.value = inval_flush
                dut.i_cbo_zero_illegal.value = 1
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                where = f"{name} cf={cf_gate} inval={inval_gate} flush={inval_flush} slot2={slot2}"
                illegal = inval_gate if name == "CBO_INVAL" else cf_gate
                if illegal:
                    assert packet["is_illegal_instruction"] is True, where
                    assert packet["rs_type"] == RS_INT, where
                    assert (
                        packet["needs_sq"] is False and packet["needs_lq"] is False
                    ), where
                    continue
                want = "CBO_FLUSH" if (name == "CBO_INVAL" and inval_flush) else name
                assert packet["is_illegal_instruction"] is False, where
                assert packet["instruction_operation"] == _INSTR_OPS[want], where
                assert packet["rs_type"] == RS_MEM, where
                assert packet["is_int_store"] is True, where
                assert packet["needs_sq"] is True and packet["needs_lq"] is False, where
                assert packet["uses_int_rs1"] is True, where
                assert packet["uses_int_rs2"] is False, where
                assert packet["has_int_dest"] is False, where

    for gate in (0, 1):
        dut.i_cbo_cf_illegal.value = gate
        dut.i_cbo_inval_illegal.value = gate
        dut.i_cbo_zero_illegal.value = gate
        for bad in (
            _pack_i(imm=1, rs1=9, funct3=0b010, rd=4, opcode=0b0001111),
            _pack_i(imm=0x3, rs1=9, funct3=0b010, rd=0, opcode=0b0001111),
            _pack_i(imm=0x22, rs1=9, funct3=0b010, rd=0, opcode=0b0001111),
        ):
            _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": bad})
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=True)
            await _advance_cycle(dut)
            packet = _read_id_packet(dut)
            assert packet["is_illegal_instruction"] is True, hex(bad)
            assert packet["needs_sq"] is False
    dut.i_cbo_cf_illegal.value = 0
    dut.i_cbo_inval_illegal.value = 0
    dut.i_cbo_inval_flush.value = 0
    dut.i_cbo_zero_illegal.value = 0


WRS_NTO = 0x00D00073
WRS_STO = 0x01D00073


@cocotb.test()
async def test_zawrs_decode_and_tw_gate(dut: Any) -> None:
    """wrs.nto and wrs.sto retire as PAUSE; the TW gate makes only wrs.nto illegal.

    i_wrs_nto_illegal (mstatus.TW below M) turns wrs.nto into the neutral
    illegal class in either slot and leaves wrs.sto alone. Nonzero rs1 or rd,
    and the neighbouring funct12 values, are illegal.
    """
    await _setup_test(dut)
    for slot2 in (False, True):
        for raw in (WRS_NTO, WRS_STO):
            for gate in (0, 1):
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": raw}, slot2=slot2
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                dut.i_wrs_nto_illegal.value = gate
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                name = f"{raw:#x} gate={gate} slot2={slot2}"
                illegal = bool(gate) and raw == WRS_NTO
                assert packet["is_illegal_instruction"] is illegal, name
                assert packet["rs_type"] == RS_INT, name
                assert packet["has_int_dest"] is False, name
                assert (
                    packet["uses_int_rs1"] is False and packet["uses_int_rs2"] is False
                )
                assert packet["is_fence"] is False and packet["is_fence_i"] is False, (
                    name
                )
                if not illegal:
                    assert packet["instruction_operation"] == PAUSE, name

    reserved = (
        WRS_NTO | (5 << 15),  # rs1 != 0
        WRS_STO | (1 << 7),  # rd != 0
        0x00C00073,  # funct12 0x00C
        0x00E00073,  # funct12 0x00E
        0x02D00073,  # funct12 0x02D
    )
    for raw in reserved:
        _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": raw})
        _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=True)
        await _advance_cycle(dut)
        packet = _read_id_packet(dut)
        assert packet["is_illegal_instruction"] is True, hex(raw)
        assert packet["rs_type"] == RS_INT, hex(raw)


@cocotb.test()
async def test_zicbop_prefetches_decode_as_ori_to_x0(dut: Any) -> None:
    """prefetch.i/r/w are ORI with rd = x0: legal in either slot, no memory class.

    They take ORI's INT_RS class (rs1 read, x0 destination), never the
    illegal or load/store classes, so they cannot fault.
    """
    await _setup_test(dut)
    ori_op = _INSTR_OPS["ORI"]
    for low in (0b00000, 0b00001, 0b00011):  # prefetch.i, .r, .w
        for offset in (0, 64, -64, 2016, -2048):
            raw = _pack_i(
                imm=offset | low, rs1=10, funct3=0b110, rd=0, opcode=0b0010011
            )
            for slot2 in (False, True):
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": raw}, slot2=slot2
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                name = f"{raw:#010x} slot2={slot2}"
                assert packet["is_illegal_instruction"] is False, name
                assert packet["instruction_operation"] == ori_op, name
                assert packet["rs_type"] == RS_INT, name
                assert packet["needs_lq"] is False and packet["needs_sq"] is False, name
                assert packet["is_load_instruction"] is False, name


SINVAL_VMA_X0_X0 = 0x16000073
SINVAL_VMA_S0_A6 = (0b0001011 << 25) | (16 << 20) | (8 << 15) | 0x73
SFENCE_W_INVAL = 0x18000073
SFENCE_INVAL_IR = 0x18100073


@cocotb.test()
async def test_svinval_decode_and_u_mode_fence_gate(dut: Any) -> None:
    """sinval.vma uses SFENCE_VMA; sfence.w.inval and sfence.inval.ir gate on U-mode.

    sinval.vma (funct7 = 0x0B, rd = 0) decodes as SFENCE_VMA with rs1/rs2 read
    and RS_MEM + is_fence_i + is_sfence_vma (the ROB applies U-mode and TVM).
    sfence.w.inval and sfence.inval.ir decode as FENCE in M/S modes (i_priv_is_u
    clear) and become neutral RS_INT illegal instructions in U-mode (i_priv_is_u
    set) in either slot. Reserved register fields are illegal regardless of mode.
    """
    await _setup_test(dut)
    for slot2 in (False, True):
        for raw in (SINVAL_VMA_X0_X0, SINVAL_VMA_S0_A6):
            for priv_is_u in (0, 1):
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": raw}, slot2=slot2
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                dut.i_priv_is_u.value = priv_is_u
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                where = f"{raw:#010x} u={priv_is_u} slot2={slot2}"
                assert packet["is_illegal_instruction"] is False, where
                assert packet["instruction_operation"] == SFENCE_VMA, where
                assert packet["rs_type"] == RS_MEM, where
                assert packet["is_fence"] is False, where
                assert packet["is_fence_i"] is True, where
                assert packet["is_sfence_vma"] is True, where
                assert packet["uses_int_rs1"] is True, where
                assert packet["uses_int_rs2"] is True, where
                assert packet["has_int_dest"] is False, where

        for raw in (SFENCE_W_INVAL, SFENCE_INVAL_IR):
            for priv_is_u in (0, 1):
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": raw}, slot2=slot2
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                dut.i_priv_is_u.value = priv_is_u
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                where = f"{raw:#010x} u={priv_is_u} slot2={slot2}"
                if priv_is_u:
                    assert packet["is_illegal_instruction"] is True, where
                    assert packet["rs_type"] == RS_INT, where
                    assert packet["is_fence"] is False, where
                    assert packet["is_fence_i"] is False, where
                    assert packet["is_sfence_vma"] is False, where
                else:
                    assert packet["is_illegal_instruction"] is False, where
                    assert packet["instruction_operation"] == FENCE, where
                    assert packet["rs_type"] == RS_MEM, where
                    assert packet["is_fence"] is True, where
                    assert packet["is_fence_i"] is False, where
                    assert packet["is_sfence_vma"] is False, where
                assert packet["uses_int_rs1"] is False, where
                assert packet["uses_int_rs2"] is False, where
                assert packet["has_int_dest"] is False, where

    bad_encodings = [
        SINVAL_VMA_S0_A6 | (1 << 7),  # sinval.vma with rd != 0
        SFENCE_W_INVAL | (1 << 15),  # sfence.w.inval with rs1 != 0
        SFENCE_INVAL_IR | (3 << 7),  # sfence.inval.ir with rd != 0
        0x22000073,  # hfence.vvma x0, x0
        0x62000073,  # hfence.gvma x0, x0
        0x26000073,  # hinval.vvma x0, x0
        0x66000073,  # hinval.gvma x0, x0
        0x22A40073,  # hfence.vvma s0, a0
        0x66A40073,  # hinval.gvma s0, a0
    ] + [(0x0C << 25) | (rs2 << 20) | 0x73 for rs2 in range(2, 32)]

    for slot2 in (False, True):
        for priv_is_u in (0, 1):
            dut.i_priv_is_u.value = priv_is_u
            for bad in bad_encodings:
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": bad}, slot2=slot2
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                await _advance_cycle(dut)
                packet = _read_id_packet(dut, slot2=slot2)
                where = f"{bad:#010x} u={priv_is_u} slot2={slot2}"
                assert packet["is_illegal_instruction"] is True, where
                assert packet["rs_type"] == RS_INT, where
                assert packet["is_fence"] is False and packet["is_fence_i"] is False, (
                    where
                )
                assert packet["is_sfence_vma"] is False, where
    dut.i_priv_is_u.value = 0


@cocotb.test()
async def test_mop_r_and_sinval_vma_back_to_back(dut: Any) -> None:
    """mop.r and sinval.vma share OPC_CSR and decode cleanly back to back in each order."""
    await _setup_test(dut)
    mop_word = _mop_r(0, rd=10, rs1=8)
    sinval_word = SINVAL_VMA_S0_A6

    def _check_mop(packet: dict[str, Any], where: str) -> None:
        assert packet["is_illegal_instruction"] is False, where
        assert packet["instruction_operation"] == _INSTR_OPS["MOP"], where
        assert packet["is_csr_instruction"] is False, where
        assert packet["rs_type"] == RS_INT, where
        assert packet["has_int_dest"] is True, where
        assert packet["uses_int_rs1"] is False, where
        assert packet["uses_int_rs2"] is False, where
        assert packet["is_fence"] is False and packet["is_fence_i"] is False, where
        assert packet["is_sfence_vma"] is False, where

    def _check_sinval(packet: dict[str, Any], where: str) -> None:
        assert packet["is_illegal_instruction"] is False, where
        assert packet["instruction_operation"] == SFENCE_VMA, where
        assert packet["is_csr_instruction"] is False, where
        assert packet["rs_type"] == RS_MEM, where
        assert packet["has_int_dest"] is False, where
        assert packet["uses_int_rs1"] is True, where
        assert packet["uses_int_rs2"] is True, where
        assert packet["is_fence"] is False and packet["is_fence_i"] is True, where
        assert packet["is_sfence_vma"] is True, where

    # Back-to-back across consecutive cycles in both orders and both slots.
    for slot2 in (False, True):
        for first, check_first, second, check_second, label in (
            (mop_word, _check_mop, sinval_word, _check_sinval, "mop->sinval"),
            (sinval_word, _check_sinval, mop_word, _check_mop, "sinval->mop"),
        ):
            _drive_pd_packet(
                dut, {"program_counter": BASE_PC, "instruction": first}, slot2=slot2
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
            await _advance_cycle(dut)
            check_first(
                _read_id_packet(dut, slot2=slot2), f"{label} first slot2={slot2}"
            )

            _drive_pd_packet(
                dut,
                {"program_counter": BASE_PC + 8, "instruction": second},
                slot2=slot2,
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 12}, slot2=not slot2)
            await _advance_cycle(dut)
            check_second(
                _read_id_packet(dut, slot2=slot2), f"{label} second slot2={slot2}"
            )

    # Same-cycle dual-slot presentation in both orders.
    _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": mop_word})
    _drive_pd_packet(
        dut, {"program_counter": BASE_PC + 4, "instruction": sinval_word}, slot2=True
    )
    await _advance_cycle(dut)
    _check_mop(_read_id_packet(dut, slot2=False), "bundle mop->sinval slot1")
    _check_sinval(_read_id_packet(dut, slot2=True), "bundle mop->sinval slot2")

    _drive_pd_packet(dut, {"program_counter": BASE_PC + 8, "instruction": sinval_word})
    _drive_pd_packet(
        dut, {"program_counter": BASE_PC + 12, "instruction": mop_word}, slot2=True
    )
    await _advance_cycle(dut)
    _check_sinval(_read_id_packet(dut, slot2=False), "bundle sinval->mop slot1")
    _check_mop(_read_id_packet(dut, slot2=True), "bundle sinval->mop slot2")


@cocotb.test()
async def test_system_priv_reserved_register_fields_are_illegal(dut: Any) -> None:
    """SYSTEM funct3=000 reserved rd/rs1 fields trap without raising xRET/WFI flags."""
    await _setup_test(dut)
    malformed = (
        0x120000F3,  # sfence.vma with rd = x1
        0x00008073,  # ecall with rs1 = x1
        0x000000F3,  # ecall with rd = x1
        0x00108073,  # ebreak with rs1 = x1
        0x001000F3,  # ebreak with rd = x1
        0x30208073,  # mret with rs1 = x1
        0x302000F3,  # mret with rd = x1
        0x10208073,  # sret with rs1 = x1
        0x102000F3,  # sret with rd = x1
        0x10508073,  # wfi with rs1 = x1
        0x105000F3,  # wfi with rd = x1
        0x7B208073,  # dret with rs1 = x1
        0x7B2000F3,  # dret with rd = x1
    )
    for slot2 in (False, True):
        for raw in malformed:
            _drive_pd_packet(
                dut, {"program_counter": BASE_PC, "instruction": raw}, slot2=slot2
            )
            _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
            await _advance_cycle(dut)
            packet = _read_id_packet(dut, slot2=slot2)
            where = f"{raw:#010x} slot2={slot2}"
            assert packet["is_illegal_instruction"] is True, where
            assert packet["rs_type"] == RS_INT, where
            assert packet["is_mret"] is False, where
            assert packet["is_sret"] is False, where
            assert packet["is_dret"] is False, where
            assert packet["is_wfi"] is False, where
            assert packet["is_sfence_vma"] is False, where
            assert packet["is_fence_i"] is False, where


@cocotb.test()
async def test_flh_fsh_decode_as_load_store_fp(dut: Any) -> None:
    """Flh and fsh decode to LOAD_FP and STORE_FP with halfword funct3 and immediates."""
    await _setup_test(dut)
    load_fp = _INSTR_OPS["LOAD_FP"]
    store_fp = _INSTR_OPS["STORE_FP"]
    opc_store_fp = 0b0100111

    for offset in (0, 6, -6, 2046, -2048):
        flh_word = _pack_i(imm=offset, rs1=2, funct3=0b001, rd=1, opcode=OPC_LOAD_FP)
        if offset == 0:
            assert flh_word == 0x00011087
        fsh_word = _pack_s(imm=offset, rs2=4, rs1=2, funct3=0b001, opcode=opc_store_fp)
        exp_imm = _sign_extend(offset, 12)
        for slot2 in (False, True):
            for fs_off in (False, True):
                dut.i_mstatus_fs_off.value = fs_off
                _drive_pd_packet(
                    dut,
                    {"program_counter": BASE_PC, "instruction": flh_word},
                    slot2=slot2,
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                await _advance_cycle(dut)
                pkt = _read_id_packet(dut, slot2=slot2)
                assert pkt["is_illegal_instruction"] is fs_off
                if not fs_off:
                    assert pkt["instruction_operation"] == load_fp
                    assert pkt["rs_type"] == RS_MEM
                    assert ((int(pkt["instruction"]) >> 12) & 0x3) == 0b01
                    assert pkt["immediate_i_type"] == exp_imm
                    assert pkt["is_fp_load"] is True and pkt["is_fp_store"] is False
                    assert pkt["has_fp_dest"] is True and pkt["has_int_dest"] is False
                    assert pkt["uses_int_rs1"] is True and pkt["uses_fp_rs2"] is False
                    assert pkt["needs_lq"] is True and pkt["needs_sq"] is False

                _drive_pd_packet(
                    dut,
                    {"program_counter": BASE_PC, "instruction": fsh_word},
                    slot2=slot2,
                )
                _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
                await _advance_cycle(dut)
                pkt = _read_id_packet(dut, slot2=slot2)
                assert pkt["is_illegal_instruction"] is fs_off
                if not fs_off:
                    assert pkt["instruction_operation"] == store_fp
                    assert pkt["rs_type"] == RS_MEM
                    assert ((int(pkt["instruction"]) >> 12) & 0x3) == 0b01
                    assert pkt["immediate_s_type"] == exp_imm
                    assert pkt["is_fp_store"] is True and pkt["is_fp_load"] is False
                    assert pkt["has_fp_dest"] is False and pkt["has_int_dest"] is False
                    assert pkt["uses_int_rs1"] is True and pkt["uses_fp_rs2"] is True
                    assert pkt["needs_sq"] is True and pkt["needs_lq"] is False
    dut.i_mstatus_fs_off.value = 0


@cocotb.test()
async def test_lr_nonzero_rs2_is_illegal(dut: Any) -> None:
    """LR.W and LR.D require rs2 == 0; nonzero rs2 encodings are illegal."""
    await _setup_test(dut)
    lr_op = _INSTR_OPS["LR"]
    opc_amo = 0b0101111

    for funct3 in (0b010, 0b011):
        for aqrl in (0b00, 0b01, 0b10, 0b11):
            funct7 = (0b00010 << 2) | aqrl
            for rs2 in (0, 1, 2, 16, 31):
                word = _pack_r(
                    funct7=funct7, rs2=rs2, rs1=2, funct3=funct3, rd=1, opcode=opc_amo
                )
                if funct3 == 0b010 and aqrl == 0 and rs2 == 1:
                    assert word == 0x101120AF
                for slot2 in (False, True):
                    _drive_pd_packet(
                        dut,
                        {"program_counter": BASE_PC, "instruction": word},
                        slot2=slot2,
                    )
                    _drive_pd_packet(
                        dut, {"program_counter": BASE_PC + 4}, slot2=not slot2
                    )
                    await _advance_cycle(dut)
                    pkt = _read_id_packet(dut, slot2=slot2)
                    name = f"{word:#010x} rs2={rs2} slot2={slot2}"
                    if rs2 == 0:
                        assert pkt["is_illegal_instruction"] is False, name
                        assert pkt["instruction_operation"] == lr_op, name
                        assert pkt["is_lr"] is True, name
                        assert pkt["is_amo_instruction"] is True, name
                        assert pkt["rs_type"] == RS_MEM, name
                        assert pkt["needs_lq"] is True and pkt["needs_sq"] is False, (
                            name
                        )
                        assert pkt["has_int_dest"] is True, name
                        assert (
                            pkt["uses_int_rs1"] is True and pkt["uses_int_rs2"] is False
                        ), name
                    else:
                        assert pkt["is_illegal_instruction"] is True, name
                        assert pkt["is_lr"] is False, name
                        assert pkt["rs_type"] == RS_INT, name
                        assert pkt["needs_lq"] is False and pkt["needs_sq"] is False, (
                            name
                        )
                        assert pkt["has_int_dest"] is False, name
                        assert (
                            pkt["uses_int_rs1"] is False
                            and pkt["uses_int_rs2"] is False
                        ), name


# Zbkx shares funct7 0010100 with Zbs BSET (funct3 001).
_FUNCT7_ZBKX = 0b0010100


async def _decode_in_slot(dut: Any, word: int, *, slot2: bool) -> dict:
    """Decode one word in a slot, with a NOP in the other."""
    _drive_pd_packet(
        dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
    )
    _drive_pd_packet(dut, {"program_counter": BASE_PC + 4}, slot2=not slot2)
    await _advance_cycle(dut)
    return _read_id_packet(dut, slot2=slot2)


@cocotb.test()
async def test_rv64_shift_and_unary_encodings(dut: Any) -> None:
    """Check bit 25 as a shift bit, a reserved bit, or part of a fixed key."""
    await _setup_test(dut)

    async def check(opcode: int, funct3: int, imm: int, name: str | None) -> None:
        word = _pack_i(imm=imm, rs1=7, funct3=funct3, rd=13, opcode=opcode)
        for slot2 in (False, True):
            packet = await _decode_in_slot(dut, word, slot2=slot2)
            where = (hex(word), name, slot2)
            assert packet["is_real"], where
            assert packet["is_illegal_instruction"] == (name is None), where
            assert packet["rs_type"] == RS_INT, where
            assert packet["has_int_dest"] == (name is not None), where
            assert packet["uses_int_rs1"] == (name is not None), where
            assert not packet["uses_int_rs2"], where
            if name is not None:
                assert packet["instruction_operation"] == _INSTR_OPS[name], where
                assert packet["instruction"] == word, where

    # SLLI.UW uses the word opcode but shifts a zero-extended word by 0..63.
    for amount in range(64):
        for funct3, base, name in (
            (1, 0x000, "SLLI"),
            (5, 0x000, "SRLI"),
            (5, 0x400, "SRAI"),
            (5, 0x600, "RORI"),
            (1, 0x280, "BSETI"),
            (1, 0x480, "BCLRI"),
            (1, 0x680, "BINVI"),
            (5, 0x480, "BEXTI"),
        ):
            await check(0x13, funct3, base | amount, name)
        await check(0x1B, 1, 0x080 | amount, "SLLI_UW")
        for funct3, base, name in (
            (1, 0x000, "SLLIW"),
            (5, 0x000, "SRLIW"),
            (5, 0x400, "SRAIW"),
            (5, 0x600, "RORIW"),
        ):
            await check(0x1B, funct3, base | amount, name if amount < 32 else None)

    # The rs2 field selects a unary operation. In particular the RV32 REV8
    # key (0x698) is reserved here, while 0x687 selects BREV8.
    for opcode, funct3, base, ops in (
        (0x13, 1, 0x600, {0: "CLZ", 1: "CTZ", 2: "CPOP", 4: "SEXT_B", 5: "SEXT_H"}),
        (0x1B, 1, 0x600, {0: "CLZW", 1: "CTZW", 2: "CPOPW"}),
        (0x13, 5, 0x280, {7: "ORC_B"}),
        (0x13, 5, 0x680, {7: "BREV8"}),
        (0x13, 5, 0x6A0, {24: "REV8"}),
    ):
        for key in range(32):
            await check(opcode, funct3, base | key, ops.get(key))
    for funct3 in (1, 5):  # ZIP and UNZIP are RV32-only.
        await check(0x13, funct3, 0x08F, None)


@cocotb.test()
async def test_fence_ignored_fields(dut: Any) -> None:
    """Both slots ignore reserved fields without turning them into operands."""
    await _setup_test(dut)
    # FENCE.TSO and the reserved modes use the ordinary FENCE path. Include
    # empty ordering sets, and isolate each ignored field of FENCE.I.
    fences = [(fm << 8 | 0x33, 31, 29) for fm in range(16)]
    fences += [(0x8FF, 0, 0), (0x001, 0, 7), (0x010, 8, 0), (0xF00, 0, 0)]
    syncs = [(0, 0, 0), (0xFFF, 0, 0), (0, 31, 0), (0, 0, 31), (0xFFF, 31, 31)]
    for funct3, cases, op in ((0, fences, FENCE), (1, syncs, _INSTR_OPS["FENCE_I"])):
        for imm, rs1, rd in cases:
            word = _pack_i(imm=imm, rs1=rs1, funct3=funct3, rd=rd, opcode=0x0F)
            for slot2 in (False, True):
                packet = await _decode_in_slot(dut, word, slot2=slot2)
                where = (hex(word), slot2)
                assert packet["is_real"] and not packet["is_illegal_instruction"], where
                assert packet["instruction_operation"] == op, where
                assert packet["rs_type"] == RS_MEM, where
                assert packet["is_fence"] == (funct3 == 0), where
                assert packet["is_fence_i"] == (funct3 == 1), where
                assert not packet["is_sfence_vma"], where
                for field in (
                    "uses_int_rs1",
                    "uses_int_rs2",
                    "has_int_dest",
                    "has_fp_dest",
                    "needs_lq",
                    "needs_sq",
                ):
                    assert not packet[field], (where, field)


@cocotb.test()
async def test_rv64i_computational_hints(dut: Any) -> None:
    """Standard and custom HINTs keep their x0 ALU operation in both slots."""
    await _setup_test(dut)
    hints = [
        ("LUI", 0xFFFFF037),
        ("AUIPC", 0xFFFFF017),
        ("SLLI", 0x01F01013),  # Semihosting entry
        ("SRAI", 0x40705013),  # Semihosting exit
        ("ADD", 0x01F00033),  # rs1 = x0, outside the NTL range
    ]
    for opcode, names in (
        (0x13, "ADDI SLLI SLTI SLTIU XORI SRLI ORI ANDI"),
        (0x1B, "ADDIW SLLIW - - - SRLIW"),
        (OPC_OP, "ADD SLL SLT SLTU XOR SRL OR AND"),
        (OPC_OP_32, "ADDW SLLW - - - SRLW"),
    ):
        for funct3, name in enumerate(names.split()):
            if name == "-":
                continue
            word = _pack_i(imm=31, rs1=7, funct3=funct3, rd=0, opcode=opcode)
            hints.append((name, word))
            if name in ("SRLI", "SRLIW", "SRL", "SRLW", "ADD", "ADDW"):
                alt = name.replace("SRL", "SRA").replace("ADD", "SUB")
                hints.append((alt, word | (1 << 30)))
    for name, word in hints:
        for slot2 in (False, True):
            packet = await _decode_in_slot(dut, word, slot2=slot2)
            where = (name, hex(word), slot2)
            assert packet["instruction"] == word, where
            assert packet["is_real"] and not packet["is_illegal_instruction"], where
            assert packet["instruction_operation"] == _INSTR_OPS[name], where
            assert packet["rs_type"] == RS_INT and packet["has_int_dest"], where
            assert (
                not packet["is_branch_or_jump"] and not packet["is_csr_instruction"]
            ), where
            assert not packet["needs_lq"] and not packet["needs_sq"], where


@cocotb.test()
async def test_zbkx_decodes_in_both_slots(dut: Any) -> None:
    """XPERM4/XPERM8 are INT_RS ops reading rs1 and rs2, for any registers."""
    await _setup_test(dut)
    # (rd, rs1, rs2): distinct, rd = x0, rd = rs1, rs1 = rs2, all equal.
    registers = ((1, 2, 3), (0, 11, 12), (11, 11, 12), (10, 12, 12), (7, 7, 7))
    for funct3, operation in ((0b010, XPERM4), (0b100, XPERM8)):
        for rd, rs1, rs2 in registers:
            word = _pack_r(
                funct7=_FUNCT7_ZBKX,
                rs2=rs2,
                rs1=rs1,
                funct3=funct3,
                rd=rd,
                opcode=OPC_OP,
            )
            if (rd, rs1, rs2) == (1, 2, 3):
                assert word == {XPERM4: 0x283120B3, XPERM8: 0x283140B3}[operation]
            for slot2 in (False, True):
                packet = await _decode_in_slot(dut, word, slot2=slot2)
                name = f"{word:#010x} slot2={slot2}"
                assert packet["instruction"] == word, name
                assert packet["instruction_operation"] == operation, name
                assert packet["is_illegal_instruction"] is False, name
                assert packet["rs_type"] == RS_INT, name
                assert packet["has_int_dest"] is True, name
                assert packet["has_fp_dest"] is False, name
                assert packet["uses_int_rs1"] is True, name
                assert packet["uses_int_rs2"] is True, name
                assert packet["is_real"] is True, name


@cocotb.test()
async def test_zbkx_encodings_do_not_alias(dut: Any) -> None:
    """Only two {funct7, funct3} pairs of OP decode as XPERM4 or XPERM8.

    Under funct7 0010100, OP keeps BSET (funct3 001) and the other funct3
    values stay illegal; OP-32 has no operation there.
    """
    await _setup_test(dut)
    case = 0
    for opcode in (OPC_OP, OPC_OP_32):
        for funct7 in range(128):
            for funct3 in range(8):
                word = _pack_r(
                    funct7=funct7, rs2=3, rs1=2, funct3=funct3, rd=1, opcode=opcode
                )
                slot2 = bool(case & 1)
                case += 1
                packet = await _decode_in_slot(dut, word, slot2=slot2)
                name = f"{word:#010x} slot2={slot2}"
                legal = packet["is_illegal_instruction"] is False
                operation = packet["instruction_operation"]
                key = (opcode, funct7, funct3)
                assert (legal and operation == XPERM4) == (
                    key == (OPC_OP, _FUNCT7_ZBKX, 0b010)
                ), name
                assert (legal and operation == XPERM8) == (
                    key == (OPC_OP, _FUNCT7_ZBKX, 0b100)
                ), name
                if funct7 != _FUNCT7_ZBKX:
                    continue
                if opcode == OPC_OP and funct3 in (0b001, 0b010, 0b100):
                    assert legal, name
                    if funct3 == 0b001:
                        assert operation == BSET, name
                else:
                    assert not legal, name
                    assert packet["rs_type"] == RS_INT, name
                    assert packet["has_int_dest"] is False, name
                    assert packet["uses_int_rs1"] is False, name
                    assert packet["uses_int_rs2"] is False, name


@cocotb.test()
async def test_scalar_encodings_and_neighbors(dut: Any) -> None:
    """Compare both registered ID slots with Spike's fixed instruction masks."""
    from .decode_spec import scalar_cases

    await _setup_test(dut)
    dut.i_mstatus_vs_off.value = 1
    if RVY_HYBRID:
        # Spike's scalar table describes the integer instruction set.
        dut.i_rvy_int_mode.value = 1
        dut.i_rvy_y_enabled.value = 0
    cases = scalar_cases()
    assert len(set(cases.values()) - {None}) == 215
    if RVY:
        cases = {word: _rvy_scalar_neighbor(word, op) for word, op in cases.items()}
    await _check_encodings(dut, cases)
    # Revisit the accepted words. FS affects both directions of an
    # integer/FP transfer as well as loads, stores and arithmetic.
    accepted = {word: op for word, op in cases.items() if op is not None}
    dut.i_mstatus_fs_off.value = 1
    await _check_encodings(
        dut,
        {
            word: None if word & 127 in (7, 0x27, 0x43, 0x47, 0x4B, 0x4F, 0x53) else op
            for word, op in accepted.items()
        },
    )


async def _check_encodings(dut: Any, cases: dict[int, str | None]) -> None:
    words = list(cases)
    reserved = sum(op is None for op in cases.values())
    assert words and reserved
    dut._log.info(
        "Words per slot: %d legal, %d rejected, %d operations",
        len(words) - reserved,
        reserved,
        len(set(cases.values()) - {None}),
    )
    # Offset the two streams to catch a slot borrowing controls from its peer.
    offset = len(words) // 2
    for pair in zip(words, words[offset:] + words[:offset], strict=True):
        for slot, word in enumerate(pair):
            _drive_pd_packet(
                dut,
                {"instruction": word, "program_counter": BASE_PC + 4 * slot},
                slot2=bool(slot),
            )
        await _advance_cycle(dut)
        for slot, word in enumerate(pair):
            expected = cases[word]
            packet = _read_id_packet(dut, slot2=bool(slot))
            where = f"slot {slot + 1}, word {word:#010x}, expected {expected}"
            assert packet["instruction"] == word and packet["is_real"], where
            assert packet["is_illegal_instruction"] == (expected is None), where
            if expected is not None:
                assert packet["instruction_operation"] == _INSTR_OPS[expected], where
            else:
                assert packet["rs_type"] == RS_INT, where
                for flag in (
                    "has_int_dest",
                    "has_fp_dest",
                    "uses_int_rs1",
                    "uses_int_rs2",
                    "uses_fp_rs1",
                    "uses_fp_rs2",
                    "uses_fp_rs3",
                    "needs_lq",
                    "needs_sq",
                ):
                    assert not packet[flag], (where, flag)


# ============================================================================
# Without RVY the byte and halfword LR/SC (Zabhlrsc) are not decoded.
# ============================================================================
if not RVY:

    @cocotb.test()
    async def test_zabhlrsc_illegal_without_rvy(dut: Any) -> None:
        """LR.B, LR.H, SC.B and SC.H are illegal in the build without RVY."""
        await _setup_test(dut)
        for word in (0x1005852F, 0x1005952F, 0x18C5852F, 0x18C5952F):
            _clear_inputs(dut)
            _drive_pd_packet(dut, {"program_counter": BASE_PC, "instruction": word})
            await _advance_cycle(dut)
            packet = _read_id_packet(dut)
            assert packet["is_illegal_instruction"] is True, f"{word:#010x}"


# ============================================================================
# RVY: capability operation decode
# ============================================================================
if RVY:
    RS_MUL = 1

    # (assembly, encoding, operation, station, reads rs1, reads rs2). The
    # encodings of the first group are the RVY assembler's (llvm-mc, riscv64,
    # +y, ABI l64pc128); a0 is x10, a1 x11, a2 x12.
    _RVY_ASSEMBLED = (
        ("ymv a0, a1", 0x0605857B, "YMV", RS_INT, True, False),
        ("yadd a0, a1, a2", 0x06C5857B, "YADD", RS_INT, True, True),
        ("yaddi a0, a1, -5", 0xFFB5C57B, "YADD", RS_INT, True, False),
        ("yaddrw a0, a1, a2", 0x16C5857B, "YADDRW", RS_INT, True, True),
        ("ypermc a0, a1, a2", 0x26C5857B, "YPERMC", RS_MUL, True, True),
        ("yhiw a0, a1, a2", 0x02C5857B, "YHIW", RS_MUL, True, True),
        ("ybndsw a0, a1, a2", 0x36C5857B, "YBNDSW", RS_MUL, True, True),
        ("ybndsrw a0, a1, a2", 0x46C5857B, "YBNDSRW", RS_MUL, True, True),
        ("ybndswi a0, a1, 37", 0xE255D57B, "YBNDSW", RS_MUL, True, False),
        ("yeq a0, a1, a2", 0x0CC5857B, "YEQ", RS_MUL, True, True),
        ("yss a0, a1, a2", 0x1CC5857B, "YSS", RS_MUL, True, True),
        ("yunseals a0, a1, a2", 0x0EC5857B, "YUNSEALS", RS_MUL, True, True),
        ("ybld a0, a1, a2", 0x1EC5857B, "YBLD", RS_MUL, True, True),
        ("yseale a0, a2", 0x2EC0057B, "YSEALE", RS_MUL, False, True),
        ("ybaser a0, a1", 0xF405857B, "YBASER", RS_MUL, True, False),
        ("ypermr a0, a1", 0xF415857B, "YPERMR", RS_MUL, True, False),
        ("ytopr a0, a1", 0xF425857B, "YTOPR", RS_MUL, True, False),
        ("ylenr a0, a1", 0xF435857B, "YLENR", RS_MUL, True, False),
        ("ytagr a0, a1", 0xF445857B, "YTAGR", RS_MUL, True, False),
        ("ytyper a0, a1", 0xF455857B, "YTYPER", RS_MUL, True, False),
        ("yamask a0, a1", 0xF005857B, "YAMASK", RS_MUL, True, False),
        ("yhir a0, a1", 0xF475857B, "YHIR", RS_MUL, True, False),
    )
    # Zyhybrid's mode read and write, decoded only by the hybrid build (the
    # assembler's encodings with +zyhybrid).
    _RVY_HYBRID_ASSEMBLED = (
        ("ymoder a0, a1", 0xF465857B, "YMODER", RS_MUL, True, False),
        ("ymodew a0, a1, a2", 0x56C5857B, "YMODEW", RS_MUL, True, True),
    )

    OPC_RVY_A = 0b1111011

    def _rvy_r(funct7: int, rs2: int = 12, rs1: int = 11, rd: int = 10) -> int:
        return _pack_r(
            funct7=funct7, rs2=rs2, rs1=rs1, funct3=0, rd=rd, opcode=OPC_RVY_A
        )

    # The assembler has no mnemonic for these; the funct7 values are those of
    # the specification's encoding table (rvy_instruction_encodings.py: the
    # index in bits 6:3, and 101 in bits 2:0 for a capability rs2 and rd).
    _RVY_SHIFT_ADD = tuple(
        (f"ysh{n}add{suffix} a0, a1, a2", _rvy_r(funct7), f"YSH{n}ADD{op_suffix}")
        for funct7, n, suffix, op_suffix in (
            (0b0000101, 1, "", ""),
            (0b0001101, 2, "", ""),
            (0b0010101, 3, "", ""),
            (0b0011101, 4, "", ""),
            (0b0100101, 1, ".uw", "_UW"),
            (0b0101101, 2, ".uw", "_UW"),
            (0b0110101, 3, ".uw", "_UW"),
            (0b0111101, 4, ".uw", "_UW"),
        )
    )

    def _rvy_scalar_neighbor(word: int, operation: str | None) -> str | None:
        """Classify scalar sweep words whose base decoding changes with RVY."""
        opcode, funct3 = word & 127, (word >> 12) & 7
        rs1, rs2, atomic = (word >> 15) & 31, (word >> 20) & 31, word >> 27
        memory_base = opcode in (0x03, 0x07, 0x23, 0x27, OPC_AMO) or (
            opcode == 0x0F and funct3 == 2
        )
        cap_memory_base = opcode == OPC_RVY_A and funct3 in (1, 2, 3)
        if not RVY_HYBRID and rs1 == 0 and (memory_base or cap_memory_base):
            return None
        if opcode == OPC_AMO and funct3 in (0, 1):
            return _rvy_neighbor_atomic(atomic, rs2)
        # The hybrid sweep runs with Y disabled, so custom-3 stays reserved.
        if RVY_HYBRID or opcode != OPC_RVY_A:
            return operation
        if funct3 == 3:
            return "AMOSWAP" if atomic == 1 else _rvy_neighbor_atomic(atomic, rs2)
        if funct3 in (1, 2, 4):
            return {1: "LOAD", 2: "STORE", 4: "YADD"}[funct3]
        if funct3 == 5:
            return "YBNDSW" if word >> 29 == 7 else None
        if funct3 == 0:
            # Use the assembler examples and fixed operand fields as masks.
            for _, example, op, _, reads_rs1, reads_rs2 in _RVY_ASSEMBLED:
                mask = 0xFE00_707F
                if not reads_rs1:
                    mask |= 31 << 15
                if not reads_rs2:
                    mask |= 31 << 20
                if example & mask == word & mask:
                    return op
            for _, example, op in _RVY_SHIFT_ADD:
                if example & 0xFE00_707F == word & 0xFE00_707F:
                    return op
        return None

    def _rvy_neighbor_atomic(funct5: int, rs2: int) -> str | None:
        if funct5 == 2 and rs2 == 0:
            return "LR"
        return "SC" if funct5 == 3 else None

    # Zyhybrid's mode switches (the assembler's encodings with +zyhybrid):
    # the hybrid build decodes them as FENCE.I (cpu_ooo installs the mode at
    # their commit).
    _RVY_MODESW = (
        ("ymodeswy", 0x5600007B),
        ("ymodeswi", 0x5610007B),
    )

    # Encodings of the opcode that must not decode. YMODEW's funct7 with
    # rd = x0 is YMODESW's, whose other fields are fixed.
    _RVY_ILLEGAL = (
        *(
            ()
            if RVY_HYBRID
            else (
                ("ymodew (Zyhybrid)", _rvy_r(0b0101011)),
                ("ymoder (Zyhybrid)", _rvy_r(0b1111010, rs2=6)),
                *_RVY_MODESW,
            )
        ),
        ("ymodew to x0", _rvy_r(0b0101011, rd=0)),
        ("ymodesw with rs2 = 2", _rvy_r(0b0101011, rs2=2, rs1=0, rd=0)),
        ("ymodesw with rs1 != 0", _rvy_r(0b0101011, rs2=0, rs1=1, rd=0)),
        ("yunsealt (Zyseal)", _rvy_r(0b0011111)),
        ("ybndsrdw (Zybndsrdw)", _rvy_r(0b0110011)),
        ("yseale with rs1 != 0", _rvy_r(0b0010111, rs1=11)),
        ("yamask with funct5 != 0", _rvy_r(0b1111000, rs2=1)),
        ("one-operand funct5 8", _rvy_r(0b1111010, rs2=8)),
        ("unallocated funct7", _rvy_r(0b1000011)),
        ("ybndswi without 111 in bits 31:29", 0xC255D57B),
        ("funct3 110", 0x0005E57B),
        ("funct3 111", 0x0005F57B),
        # funct3 011 holds LR.Y, SC.Y and AMOSWAP.Y only: no other AMO has a
        # capability form, and LR.Y's rs2 field is 0.
        ("funct3 011, funct5 00000 (no amoadd.y)", 0x00C5B57B),
        ("funct3 011, funct5 11100 (no amomaxu.y)", 0xE0C5B57B),
        ("lr.y with rs2 != 0", 0x10C5B57B),
        # A capability load, store or atomic with base x0 is reserved.
        ("ly a0, 0(x0)", 0x0000157B),
        ("sy a0, 0(x0)", 0x00A0207B),
        ("lr.y a0, (x0)", 0x1000357B),
        ("sc.y a0, a2, (x0)", 0x18C0357B),
        ("amoswap.y a0, a2, (x0)", 0x08C0357B),
    )

    async def _decode(
        dut: Any, word: int, *, slot2: bool, int_mode: int = 0, y_enabled: int = 1
    ) -> dict[str, int | bool]:
        _clear_inputs(dut)
        if RVY_HYBRID:
            dut.i_rvy_int_mode.value = int_mode
            dut.i_rvy_y_enabled.value = y_enabled
        _drive_pd_packet(
            dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
        )
        await _advance_cycle(dut)
        return _read_id_packet(dut, slot2=slot2)

    @cocotb.test()
    async def test_rvy_refused_fetch_classes(dut: Any) -> None:
        """A PCC refusal leaves only a real fault packet, whatever the bytes."""
        await _setup_test(dut)
        for slot2 in (False, True):
            for word in (0x0072A32F, 0x18C5B57B, 0x30011073, 0x10200073, 0x00353027, 0):
                _clear_inputs(dut)
                _drive_pd_packet(
                    dut, {"program_counter": BASE_PC, "instruction": word}, slot2=slot2
                )
                refusal = dut.i_rvy_fetch_cheri_2 if slot2 else dut.i_rvy_fetch_cheri
                refusal.value = 1
                await _advance_cycle(dut)
                fault = _read_id_packet(dut, slot2=slot2)
                assert fault["is_real"] and fault["is_fetch_fault"]
                assert fault["instruction"] == NOP_INSTR
                assert fault["instruction_operation"] == ADDI
                for field in (
                    "is_illegal_instruction",
                    "is_amo_instruction",
                    "is_lr",
                    "is_sc",
                    "is_csr_instruction",
                    "is_sret",
                    "is_fp_store",
                    "is_fp_instruction",
                    "needs_lq",
                    "needs_sq",
                ):
                    assert not fault[field], (hex(word), slot2, field)

    @cocotb.test()
    async def test_rvy_capability_operations_decode(dut: Any) -> None:
        """Each implemented encoding gives its operation, station and operands."""
        await _setup_test(dut)
        cases = (
            _RVY_ASSEMBLED
            + tuple(
                (asm, word, op, RS_INT, True, True) for asm, word, op in _RVY_SHIFT_ADD
            )
            + (_RVY_HYBRID_ASSEMBLED if RVY_HYBRID else ())
        )
        for index, (asm, word, op, rs_type, rs1, rs2) in enumerate(cases):
            packet = await _decode(dut, word, slot2=bool(index & 1))
            assert packet["is_illegal_instruction"] is False, asm
            assert packet["instruction_operation"] == _INSTR_OPS[op], asm
            assert packet["rs_type"] == rs_type, asm
            assert packet["has_int_dest"] is True, asm
            assert packet["has_fp_dest"] is False, asm
            assert packet["uses_int_rs1"] is rs1, asm
            assert packet["uses_int_rs2"] is rs2, asm
            assert packet["needs_lq"] is False and packet["needs_sq"] is False, asm
        # YADD with rs2 = x0 is YMV for every rs1 and rd.
        packet = await _decode(dut, _rvy_r(0b0000011, rs2=0, rs1=3, rd=4), slot2=False)
        assert packet["instruction_operation"] == _INSTR_OPS["YMV"]

    @cocotb.test()
    async def test_rvy_unimplemented_encodings_are_illegal(dut: Any) -> None:
        """Encodings of other extensions and reserved fields decode as illegal."""
        await _setup_test(dut)
        for index, (name, word) in enumerate(_RVY_ILLEGAL):
            packet = await _decode(dut, word, slot2=bool(index & 1))
            assert packet["is_illegal_instruction"] is True, name
            assert packet["has_int_dest"] is False, name
            assert packet["uses_int_rs1"] is False, name
            assert packet["uses_int_rs2"] is False, name
            assert packet["rs_type"] == RS_INT, name

    if RVY_HYBRID:

        @cocotb.test()
        async def test_rvy_hybrid_modesw_decodes_as_fence_i(dut: Any) -> None:
            """YMODESW is a FENCE.I: no operands, no result, a full flush."""
            await _setup_test(dut)
            for int_mode in (0, 1):
                for index, (name, word) in enumerate(_RVY_MODESW):
                    packet = await _decode(
                        dut, word, slot2=bool(index & 1), int_mode=int_mode
                    )
                    where = f"{name} int_mode={int_mode}"
                    assert packet["is_illegal_instruction"] is False, where
                    assert packet["instruction_operation"] == _INSTR_OPS["FENCE_I"], (
                        where
                    )
                    assert packet["is_fence_i"] is True, where
                    assert packet["is_fence"] is False, where
                    assert packet["rs_type"] == RS_MEM, where
                    assert packet["has_int_dest"] is False, where
                    assert packet["uses_int_rs1"] is False, where
                    assert packet["uses_int_rs2"] is False, where

        # With the Y enable clear the opcode is custom-3 again and the CSRs
        # RVY adds do not exist: mtidc (0x37F), stidc (0x17F), utidc (0x07F),
        # drootcsel (0x7BD) and drootc (0x7BE) by csrrs a0, csr, x0.
        _RVY_ADDED_CSRS = (0x37F, 0x17F, 0x07F, 0x7BD, 0x7BE)

        @cocotb.test()
        async def test_rvy_hybrid_y_disabled_decode(dut: Any) -> None:
            """The Y enable gates the opcode and the RVY CSRs, not mscratch."""
            await _setup_test(dut)
            words = [w for _, w, *_ in _RVY_ASSEMBLED] + [w for _, w in _RVY_MODESW]
            for y_enabled in (1, 0):
                mode = {"int_mode": 1 - y_enabled, "y_enabled": y_enabled}
                for index, word in enumerate(words):
                    packet = await _decode(dut, word, slot2=bool(index & 1), **mode)
                    assert packet["is_illegal_instruction"] is (y_enabled == 0), hex(
                        word
                    )
                for index, csr in enumerate(_RVY_ADDED_CSRS + (0x340,)):
                    word = (csr << 20) | (0b010 << 12) | (10 << 7) | 0b1110011
                    packet = await _decode(dut, word, slot2=bool(index & 1), **mode)
                    illegal = y_enabled == 0 and csr != 0x340
                    assert packet["is_illegal_instruction"] is illegal, hex(csr)

        # Loads, stores and atomics with base x0, legal in Integer Pointer
        # Mode only: lw a0, 0(x0); sw a0, 0(x0); ly a0, 0(x0); sy a0, 0(x0);
        # amoswap.w a0, a2, (x0); cbo.zero (x0).
        _BASE_X0 = (
            0x00002503,
            0x00A02023,
            0x0000157B,
            0x00A0207B,
            0x08C0252F,
            0x0040200F,
        )

        @cocotb.test()
        async def test_rvy_hybrid_base_x0_by_mode(dut: Any) -> None:
            """rs1 = x0 memory forms are reserved in Capability Pointer Mode only."""
            await _setup_test(dut)
            for int_mode in (0, 1):
                for index, word in enumerate(_BASE_X0):
                    packet = await _decode(
                        dut, word, slot2=bool(index & 1), int_mode=int_mode
                    )
                    assert packet["is_illegal_instruction"] is (int_mode == 0), (
                        hex(word),
                        int_mode,
                    )

    @cocotb.test()
    async def test_rvy_capability_load_and_store_decode(dut: Any) -> None:
        """LY and SY are the LOAD and STORE operations with their own classes."""
        await _setup_test(dut)
        for slot2 in (False, True):
            # ly a0, -16(a1): a load-queue resident with a register result.
            load = await _decode(dut, 0xFF05957B, slot2=slot2)
            assert load["is_illegal_instruction"] is False
            assert load["instruction_operation"] == _INSTR_OPS["LOAD"]
            assert load["rs_type"] == RS_MEM
            assert load["has_int_dest"] is True and load["has_fp_dest"] is False
            assert load["uses_int_rs1"] is True and load["uses_int_rs2"] is False
            assert load["needs_lq"] is True and load["needs_sq"] is False
            assert load["is_int_store"] is False
            assert load["immediate_i_type"] == _sign_extend(-16, 12)
            # sy a2, 20(a1): a store-queue resident with no result.
            store = await _decode(dut, 0x00C5AA7B, slot2=slot2)
            assert store["is_illegal_instruction"] is False
            assert store["instruction_operation"] == _INSTR_OPS["STORE"]
            assert store["rs_type"] == RS_MEM
            assert store["has_int_dest"] is False and store["has_fp_dest"] is False
            assert store["uses_int_rs1"] is True and store["uses_int_rs2"] is True
            assert store["needs_lq"] is False and store["needs_sq"] is True
            assert store["is_int_store"] is True
            assert store["immediate_s_type"] == 20

    # (assembly, encoding, operation, reads rs2, LR, SC, load queue). The
    # encodings are the RVY assembler's (llvm-mc, riscv64, +y), with aq and rl
    # set in the last two.
    _RVY_ATOMICS = (
        ("lr.y a0, (a1)", 0x1005B57B, "LR", False, True, False, True),
        ("sc.y a0, a2, (a1)", 0x18C5B57B, "SC", True, False, True, False),
        ("amoswap.y a0, a2, (a1)", 0x08C5B57B, "AMOSWAP", True, False, False, True),
        ("lr.y.aqrl a0, (a1)", 0x1605B57B, "LR", False, True, False, True),
        (
            "amoswap.y.aqrl a0, a2, (a1)",
            0x0EC5B57B,
            "AMOSWAP",
            True,
            False,
            False,
            True,
        ),
    )

    @cocotb.test()
    async def test_rvy_capability_atomics_decode(dut: Any) -> None:
        """LR.Y, SC.Y and AMOSWAP.Y are LR, SC and AMOSWAP with AMO classes."""
        await _setup_test(dut)
        for slot2 in (False, True):
            for asm, word, op, rs2, is_lr, is_sc, lq in _RVY_ATOMICS:
                packet = await _decode(dut, word, slot2=slot2)
                assert packet["is_illegal_instruction"] is False, asm
                assert packet["instruction_operation"] == _INSTR_OPS[op], asm
                assert packet["rs_type"] == RS_MEM, asm
                assert packet["has_int_dest"] is True, asm
                assert packet["has_fp_dest"] is False, asm
                assert packet["uses_int_rs1"] is True, asm
                assert packet["uses_int_rs2"] is rs2, asm
                assert packet["needs_lq"] is lq and packet["needs_sq"] is (not lq), asm
                assert packet["is_int_store"] is False, asm
                assert packet["is_amo_instruction"] is True, asm
                assert packet["is_lr"] is is_lr and packet["is_sc"] is is_sc, asm

    @cocotb.test()
    async def test_rvy_illegal_atomic_classes(dut: Any) -> None:
        """Reserved encodings and disabled Y operations have no atomic effects."""
        await _setup_test(dut)
        for slot2 in (False, True):
            cases = [
                (word, 0, 1) for _, word in _RVY_ILLEGAL if (word & 0x707F) == 0x307B
            ]
            if RVY_HYBRID:
                cases.extend((word, 1, 0) for _, word, *_ in _RVY_ATOMICS)
            for word, int_mode, enabled in cases:
                packet = await _decode(
                    dut, word, slot2=slot2, int_mode=int_mode, y_enabled=enabled
                )
                assert packet["is_illegal_instruction"] and packet["rs_type"] == RS_INT
                for field in (
                    "is_amo_instruction",
                    "is_lr",
                    "is_sc",
                    "needs_lq",
                    "needs_sq",
                ):
                    assert not packet[field], (hex(word), slot2, field)

    # Zabhlrsc (required with RVY and Zalrsc): LR.B, LR.H, SC.B and SC.H are
    # the LR and SC operations at byte and halfword size; the Zabha byte and
    # halfword AMOs stay illegal.
    _ZABHLRSC = (
        ("lr.b a0, (a1)", 0x1005852F, "LR", False, True, False, True),
        ("lr.h a0, (a1)", 0x1005952F, "LR", False, True, False, True),
        ("sc.b a0, a2, (a1)", 0x18C5852F, "SC", True, False, True, False),
        ("sc.h a0, a2, (a1)", 0x18C5952F, "SC", True, False, True, False),
    )
    _ZABHA_ILLEGAL = (
        ("amoswap.b a0, a2, (a1)", 0x08C5852F),
        ("amoadd.h a0, a2, (a1)", 0x00C5952F),
        ("lr.b with rs2 != 0", 0x1015852F),
        ("lr.h a0, (x0)", 0x1000152F),
    )

    @cocotb.test()
    async def test_rvy_zabhlrsc_decode(dut: Any) -> None:
        """LR.B, LR.H, SC.B and SC.H decode; byte and halfword AMOs do not."""
        await _setup_test(dut)
        for slot2 in (False, True):
            for asm, word, op, rs2, is_lr, is_sc, lq in _ZABHLRSC:
                packet = await _decode(dut, word, slot2=slot2)
                assert packet["is_illegal_instruction"] is False, asm
                assert packet["instruction_operation"] == _INSTR_OPS[op], asm
                assert packet["rs_type"] == RS_MEM, asm
                assert packet["uses_int_rs1"] is True, asm
                assert packet["uses_int_rs2"] is rs2, asm
                assert packet["needs_lq"] is lq and packet["needs_sq"] is (not lq), asm
                assert packet["is_amo_instruction"] is True, asm
                assert packet["is_lr"] is is_lr and packet["is_sc"] is is_sc, asm
            for name, word in _ZABHA_ILLEGAL:
                packet = await _decode(dut, word, slot2=slot2)
                assert packet["is_illegal_instruction"] is True, name

    # Memory accesses with their base register x0 and with a1 (word, with x0).
    _RVY_MEM_BASE = (
        ("lw a0, 0(x0)", 0x00002503),
        ("sd a2, 8(x0)", 0x00C03423),
        ("lr.d a0, (x0)", 0x1000352F),
        ("sc.d a0, a2, (x0)", 0x18C0352F),
        ("amoswap.w a0, a2, (x0)", 0x08C0252F),
    )
    _RVY_FP_MEM_BASE_X0 = (
        ("fld fa0, 0(x0)", 0x00003507),
        ("fsw fa2, 0(x0)", 0x00C02027),
    )

    @cocotb.test()
    async def test_rvy_memory_access_with_base_x0_is_illegal(dut: Any) -> None:
        """A load, store or atomic whose base register is x0 is reserved."""
        await _setup_test(dut)
        for index, (name, word) in enumerate(_RVY_MEM_BASE):
            packet = await _decode(dut, word, slot2=bool(index & 1))
            assert packet["is_illegal_instruction"] is True, name
            # The same instruction with base a1 is legal.
            packet = await _decode(dut, word | (11 << 15), slot2=bool(index & 1))
            assert packet["is_illegal_instruction"] is False, name
        for index, (name, word) in enumerate(_RVY_FP_MEM_BASE_X0):
            packet = await _decode(dut, word, slot2=bool(index & 1))
            assert packet["is_illegal_instruction"] is True, name

    # The cache-block operations with base x0, and the
    # prefetch hints, which stay legal no-ops with base x0.
    _RVY_CBO_BASE_X0 = (
        ("cbo.inval (x0)", 0x0000200F),
        ("cbo.clean (x0)", 0x0010200F),
        ("cbo.flush (x0)", 0x0020200F),
        ("cbo.zero (x0)", 0x0040200F),
    )
    _PREFETCH_BASE_X0 = (
        ("prefetch.i 0(x0)", 0x00006013),
        ("prefetch.r 0(x0)", 0x00106013),
        ("prefetch.w 0(x0)", 0x00306013),
    )

    @cocotb.test()
    async def test_rvy_cbo_with_base_x0_is_illegal(dut: Any) -> None:
        """CBO.CLEAN, FLUSH, INVAL and ZERO with base x0 are reserved; prefetch is not."""
        await _setup_test(dut)
        for slot2 in (False, True):
            for name, word in _RVY_CBO_BASE_X0:
                packet = await _decode(dut, word, slot2=slot2)
                assert packet["is_illegal_instruction"] is True, name
                packet = await _decode(dut, word | (11 << 15), slot2=slot2)
                assert packet["is_illegal_instruction"] is False, name
            for name, word in _PREFETCH_BASE_X0:
                packet = await _decode(dut, word, slot2=slot2)
                assert packet["is_illegal_instruction"] is False, name
