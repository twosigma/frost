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

"""Integration tests for the decoupled parcel-queue IF-stage top level."""

from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
import importlib.util
from itertools import product
from pathlib import Path
import random
from typing import Any, NamedTuple

import cocotb
from cocotb.triggers import RisingEdge, Timer
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cpu_structs import (
    FROM_EX_FIELDS,
    IF_TO_PD_FIELDS,
    PIPELINE_CTRL_FIELDS,
    PTW_RESP_FIELDS,
    RAS_PTR_BITS,
    TAGE_LOOKUP_FIELDS,
)
from cocotb_tests.scalar_tage import (
    LOOP_ENTRY_BITS,
    TABLES,
    WORD_BITS,
    Lookup,
    Row,
    ScalarTage,
    loop_extract_set,
    loop_extract_tag,
    pc_word,
    predictor_loop_reader,
    predictor_row_reader,
    predictor_use_alt_reader,
    word_keys,
)
from config import XLEN
from utils.packed_structs import (
    pack_struct as _pack_struct,
    unpack_struct as _unpack_struct,
)


@lru_cache(maxsize=1)
def _predecode_model() -> Any:
    """Load the predecode generator matching riscv_pkg::imem_make_sideband."""
    path = (
        Path(__file__).resolve().parents[3]
        / "sw/common/generate_imem_predecode_init.py"
    )
    spec = importlib.util.spec_from_file_location("expanded_predecode_model", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLOCK_PERIOD_NS = 10
SIDEBAND_WIDTH = _predecode_model().SIDEBAND_WIDTH
SIDEBAND_MASK = (1 << SIDEBAND_WIDTH) - 1
WORD_MASK = (1 << (XLEN - 2)) - 1

# Executable BRAM addresses (in low executable PMA region 0x0000_0000..0x0003_FFFF)
BASE_PC = 0x00001000
BRANCH_TARGET = 0x00002000
TRAP_TARGET = 0x00003000
FENCE_TARGET = 0x00003400
PD_TARGET = 0x00002800

NOP_INSTR = 0x00000013  # addi x0, x0, 0
ADD_INSTR_A = 0x00B50533  # add x10, x10, x11
ADD_INSTR_B = 0x00C585B3  # add x11, x11, x12
ADD_INSTR_C = 0x00D60633  # add x12, x12, x13
ADD_INSTR_D = 0x00E686B3  # add x13, x13, x14
BRANCH_INSTR = 0x00000063  # beq x0, x0, 0
JAL_INSTR = 0x0000006F  # jal x0, 0
CALL_RA_INSTR = 0x000000EF  # jal ra, 0
RETURN_RA_INSTR = 0x00008067  # jalr x0, 0(ra)
COMPRESSED_NOP = 0x0001  # c.nop
COMPRESSED_ADDIW = 0x2221  # c.addiw x4, 8
COMPRESSED_ADDIW_EXPANDED = 0x0082021B
COMPRESSED_J = (0b101 << 13) | 0b01  # c.j 0

TRAP_CTRL_FIELDS = [
    ("trap_taken", 1),
    ("mret_taken", 1),
    ("trap_target", XLEN),
]


def _word(*, lo: int, hi: int) -> int:
    """Pack two 16-bit halfwords into one 32-bit word."""
    return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)


def _fetch_sideband(word0: int, word1: int) -> int:
    """Build the predecode sideband for a 64-bit window {word1, word0}."""
    model = _predecode_model()
    sb0 = model.make_sideband(word0 & 0xFFFF_FFFF) & SIDEBAND_MASK
    sb1 = model.make_sideband(word1 & 0xFFFF_FFFF) & SIDEBAND_MASK
    return (sb1 << SIDEBAND_WIDTH) | sb0


def _drive_pipeline_ctrl(dut: Any, fields: Mapping[str, int | bool]) -> None:
    dut.i_pipeline_ctrl.value = _pack_struct(PIPELINE_CTRL_FIELDS, fields)


def _drive_from_ex(dut: Any, fields: Mapping[str, int | bool]) -> None:
    dut.i_from_ex_comb.value = _pack_struct(FROM_EX_FIELDS, fields)
    dut.i_btb_late_update_pc.value = int(fields.get("btb_update_pc", 0))
    dut.i_btb_late_update_taken.value = int(fields.get("btb_update_taken", 0))


def _drive_trap_ctrl(dut: Any, fields: Mapping[str, int | bool]) -> None:
    dut.i_trap_ctrl.value = _pack_struct(TRAP_CTRL_FIELDS, fields)


def _drive_window(
    dut: Any,
    *,
    word0: int,
    word1: int = NOP_INSTR,
    served_pc: int | None = None,
    valid: int = 1,
    word1_ready: int = 1,
    fault0: int = 0,
    fault0_page: int = 0,
    fault1: int = 0,
    fault1_page: int = 0,
    served_high: int = 0,
) -> None:
    """Drive a 64-bit fetch window, its canonical sideband, and served-word tag."""
    fetch = ((word1 & 0xFFFF_FFFF) << 32) | (word0 & 0xFFFF_FFFF)
    dut.i_instr.value = fetch
    dut.i_instr_low_by_parity.value = 0 if served_high else fetch
    dut.i_instr_high.value = fetch if served_high else 0
    dut.i_instr_window_high.value = served_high
    dut.i_instr_sideband.value = _fetch_sideband(word0, word1)
    dut.i_instr_pc_metadata.value = 0
    dut.i_instr_pc_metadata_by_provider_parity.value = 0
    dut.i_pc_pairability_by_provider_parity.value = 0
    dut.i_slot2_start_valid_lo_by_provider_parity.value = 0
    dut.i_instr_pc_metadata_served_high.value = served_high
    dut.i_instr_bank_sel_r.value = 0
    dut.i_served_high.value = served_high
    dut.i_instr_valid.value = valid
    if hasattr(dut, "i_instr_word1_ready"):
        dut.i_instr_word1_ready.value = word1_ready
    dut.i_instr_fault0.value = fault0
    dut.i_instr_fault0_page.value = fault0_page
    dut.i_instr_fault1.value = fault1
    dut.i_instr_fault1_page.value = fault1_page
    if served_pc is not None:
        sw = (served_pc >> 2) & WORD_MASK
        for lane in ("low", "high"):
            getattr(dut, f"i_served_word_{lane}").value = sw
            getattr(dut, f"i_served_last_word_{lane}").value = (sw + 1) & WORD_MASK
            getattr(dut, f"i_served_prev_word_{lane}").value = (sw - 1) & WORD_MASK
            getattr(dut, f"i_served_prev_word_valid_{lane}").value = int(sw != 0)


def _read_packet(dut: Any, *, slot2: bool = False) -> dict[str, Any]:
    sig = dut.o_from_if_to_pd_2 if slot2 else dut.o_from_if_to_pd
    return _unpack_struct(IF_TO_PD_FIELDS, int(sig.value))


def _check_fetch_slots(dut: Any, *expected: tuple[int, int]) -> None:
    """Check both slots in order, using the raw parcel for compressed instructions."""
    for slot in range(2):
        packet = _read_packet(dut, slot2=slot == 1)
        if slot >= len(expected):
            assert packet["sel_nop"], (slot, packet)
            continue
        pc, instr = expected[slot]
        assert not packet["sel_nop"] and not packet["fetch_fault"], (slot, packet)
        assert packet["program_counter"] == pc
        compressed = instr & 3 != 3
        assert packet["sel_compressed"] == compressed
        assert packet["raw_parcel" if compressed else "effective_instr"] == instr


async def _settle() -> None:
    await Timer(1, unit="ns")


async def _step(dut: Any) -> None:
    await RisingEdge(dut.i_clk)
    await _settle()


async def _launch_empty_fetch(dut: Any, pc: int) -> None:
    """Launch a normal request with no prior response or queued instruction."""
    _drive_window(dut, word0=NOP_INSTR, served_pc=0)
    await _settle()
    assert int(dut.o_pc.value) == pc
    assert int(dut.f0_launch.value) and not int(dut.f1_push_valid.value)
    _check_fetch_slots(dut)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) and int(dut.f1_win_pc.value) == pc


async def _check_resteer(dut: Any, target: int) -> None:
    """Check F1's selected arm and the registered PC and direction bank index."""
    assert int(dut.npc_sel.value) == 1 << 5
    assert int(dut.f1_resteer_target.value) == target
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) and int(dut.o_pc.value) == target
    mask = (1 << len(dut.pc_even_dir_idx)) - 1
    expected_even = ((target >> 3) + ((target >> 2) & 1)) & mask
    assert int(dut.pc_even_dir_idx.value) == expected_even


def _clear_inputs(dut: Any, *, boot_addr: int = BASE_PC) -> None:
    dut.i_boot_addr.value = boot_addr
    _drive_from_ex(dut, {})
    dut.i_btb_early_update_active.value = 0
    dut.i_btb_early_update_pc.value = 0
    dut.i_btb_early_update_taken.value = 0
    dut.i_dir_update_valid.value = 0
    dut.i_dir_update_idx.value = 0
    dut.i_dir_update_taken.value = 0
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=boot_addr, valid=0)
    dut.i_fetch_translation_active.value = 0
    dut.i_fetch_priv_u.value = 0
    dut.i_fetch_asid.value = 0
    dut.i_tlb_invalidate.value = 0
    dut.i_tlb_flush.value = 0
    dut.i_walk_req_ready.value = 0
    dut.i_walk_resp_valid.value = 0
    dut.i_walk_resp.value = 0
    _drive_trap_ctrl(dut, {})
    dut.i_frontend_state_flush.value = 0
    dut.i_flush_all.value = 0
    dut.i_fence_i_flush.value = 0
    dut.i_fence_i_target.value = 0
    dut.i_btb_invalidate.value = 0
    dut.i_debug_mode.value = 0
    dut.i_disable_branch_prediction.value = 1
    dut.i_fetch_trap_hold.value = 0
    dut.i_pd_redirect.value = 0
    dut.i_pd_redirect_taken.value = 1
    dut.i_pd_redirect_target.value = 0
    dut.i_pd_redirect_ras_push.value = 0
    dut.i_pd_redirect_ras_pop.value = 0
    dut.i_pd_redirect_ras_link.value = 0
    dut.i_pd_backing_refresh.value = 0
    dut.i_pd_backing_refresh_pc.value = 0
    dut.i_pd_accept.value = 0
    dut.i_pd_redirect_slot2.value = 0
    dut.i_pd_q_cond_branch.value = 0
    dut.i_tage_hist.value = 0
    dut.i_itt_hist.value = 0
    dut.i_tage_train_valid.value = 0
    dut.i_tage_train_lookup.value = 0
    dut.i_tage_train_bank.value = 0
    dut.i_tage_train_alt_taken.value = 0
    dut.i_tage_train_taken.value = 0
    dut.i_tage_train_mispredicted.value = 0
    dut.i_itt_train_valid.value = 0
    dut.i_itt_train_lookup.value = 0
    dut.i_itt_train_bank.value = 0
    dut.i_itt_train_target.value = 0
    dut.i_itt_train_mispredicted.value = 0


async def _reset_dut(
    dut: Any,
    *,
    boot_addr: int = BASE_PC,
    enable_bp: bool = False,
) -> None:
    assert len(dut.i_instr_sideband) == 2 * SIDEBAND_WIDTH
    _clear_inputs(dut, boot_addr=boot_addr)
    dut.i_disable_branch_prediction.value = int(not enable_bp)
    reset = _pack_struct(PIPELINE_CTRL_FIELDS, {"reset": 1})
    start_clock_low(dut, CLOCK_PERIOD_NS, i_pipeline_ctrl=reset)
    await _step(dut)
    await _step(dut)
    _drive_pipeline_ctrl(dut, {"reset": 0})
    await _settle()


async def _recover_to_complete_entry(dut: Any, pc: int) -> None:
    """Enter through conditional recovery, which requests a complete first line."""
    _drive_pipeline_ctrl(dut, {"flush": 1})
    _drive_from_ex(
        dut,
        {"branch_taken": 1, "branch_target_address": pc, "btb_update_taken": 1},
    )
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_from_ex(dut, {})
    await _settle()


async def _train_btb(
    dut: Any,
    *,
    pc: int,
    target: int,
    taken: bool = True,
    compressed: bool = False,
    call: bool = False,
    ret: bool = False,
    jump: bool = False,
    repeats: int = 2,
) -> None:
    """Train the fast BTB (and optionally backing BTB) via EX feedback.

    With COLD_RETURN set, IF takes a jump update without a recovery as the
    install of a correct return. A jump then trains here with a recovery to the
    PC that fetch already holds.
    """
    recovers = jump and bool(int(dut.COLD_RETURN.value))
    for _ in range(repeats):
        _drive_from_ex(
            dut,
            {
                "branch_taken": int(recovers),
                "branch_target_address": int(dut.o_pc.value) if recovers else 0,
                "btb_update": 1,
                "btb_update_pc": pc,
                "btb_update_target": target,
                "btb_update_taken": int(taken),
                "btb_update_compressed": int(compressed),
                "btb_update_call": int(call),
                "btb_update_return": int(ret),
                "btb_update_jump": int(jump),
            },
        )
        await _step(dut)
    _drive_from_ex(dut, {})
    # Allow the 1-cycle registered BTB update flop to commit into the RAM.
    await _step(dut)


async def _evict_from_fast_btb(dut: Any, pc: int) -> None:
    """Replace pc's fast-BTB entry with that of a taken conditional branch.

    The branch one table size after pc has the same fast-BTB set and another
    tag. Only jumps train the backing BTB, so an entry for pc there stays.
    """
    alias = pc + 8 * _fast_btb_rows(dut)
    await _train_btb(dut, pc=alias, target=BRANCH_TARGET, repeats=1)


class _SimpleFetchMem:
    """One-cycle synchronous fetch-provider model keyed by 32-bit word address."""

    def __init__(self, words: Mapping[int, int]) -> None:
        self.words = dict(words)
        self.faults: dict[int, tuple[int, int]] = {}
        self.pending_pc: int | None = None

    def read_word(self, addr: int) -> int:
        return self.words.get(addr & ~3, NOP_INSTR)

    def read_fault(self, addr: int) -> tuple[int, int]:
        return self.faults.get(addr & ~3, (0, 0))

    def present(
        self,
        dut: Any,
        *,
        valid: int = 1,
        word1_ready: int = 1,
        override_served_pc: int | None = None,
    ) -> None:
        if self.pending_pc is None:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
            return
        base = self.pending_pc & ~3
        f0, f0p = self.read_fault(base)
        f1, f1p = self.read_fault(base + 4)
        _drive_window(
            dut,
            word0=self.read_word(base),
            word1=self.read_word(base + 4),
            served_pc=base if override_served_pc is None else override_served_pc,
            valid=valid,
            word1_ready=word1_ready,
            fault0=f0,
            fault0_page=f0p,
            fault1=f1,
            fault1_page=f1p,
        )

    def capture_request(self, dut: Any) -> None:
        self.pending_pc = int(dut.o_pc.value)


@cocotb.test()
async def test_reset_loads_boot_addr_and_clears_queue(dut: Any) -> None:
    """Reset loads o_pc from i_boot_addr and leaves both output slots as NOPs."""
    await _reset_dut(dut, boot_addr=BASE_PC)
    assert int(dut.o_pc.value) == BASE_PC
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is True
    assert s2["sel_nop"] is True
    assert int(dut.o_fetch_redirect.value) == 0


@cocotb.test()
async def test_zero_cycle_empty_bypass_native_pair(dut: Any) -> None:
    """An empty parcel queue bypasses an arriving 64-bit native window with zero latency."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: ADD_INSTR_B,
            BASE_PC + 8: ADD_INSTR_C,
            BASE_PC + 12: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Cycle 0: launch F0 request for BASE_PC while no window has returned yet (valid=1
    # launches immediately on a 1-cycle memory interface).
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # Cycle 1: BASE_PC window arrives in F1 while queue is empty -> 0-cycle empty bypass!
    assert int(dut.o_pc.value) == BASE_PC + 8
    mem.present(dut, valid=1)
    await _settle()

    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False
    assert s1["program_counter"] == BASE_PC
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s1["sel_compressed"] is False
    assert s2["sel_nop"] is False
    assert s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_B
    assert s2["sel_compressed"] is False

    mem.capture_request(dut)
    await _step(dut)

    # Cycle 2: next window (BASE_PC + 8, BASE_PC + 12) bypasses immediately as well.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 8
    assert s1["effective_instr"] == ADD_INSTR_C
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 12
    assert s2["effective_instr"] == ADD_INSTR_D


async def _present_later_boundary(dut: Any, mem: _SimpleFetchMem, pc: int) -> None:
    """Walk a protected odd-word entry line to the next short boundary."""
    await _recover_to_complete_entry(dut, pc - 32)
    await _launch_and_present(dut, mem)
    for _ in range(4):
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut)
        await _settle()
    assert mem.pending_pc == pc


@cocotb.test()
async def test_short_line_end_window_does_not_emit_unused_word(dut: Any) -> None:
    """A line-end window emits its one native instruction and waits for word 1."""
    pc = BASE_PC + 60
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: ADD_INSTR_B, pc + 8: ADD_INSTR_C})
    await _reset_dut(dut, boot_addr=pc - 32)
    await _present_later_boundary(dut, mem, pc)
    assert int(dut.o_pc.value) == pc + 4
    s1 = _read_packet(dut)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s1["effective_instr"] == ADD_INSTR_A
    assert _read_packet(dut, slot2=True)["sel_nop"] is True

    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut)
    await _settle()
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc + 4
    assert s1["effective_instr"] == ADD_INSTR_B
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 8
    assert s2["effective_instr"] == ADD_INSTR_C


@cocotb.test()
async def test_short_line_end_window_carries_native_across_line(dut: Any) -> None:
    """One or two arriving parcels cannot emit an instruction ending on the next line."""
    pc = BASE_PC + 60
    mem = _SimpleFetchMem(
        {
            pc: _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF),
            pc + 4: _word(lo=ADD_INSTR_A >> 16, hi=COMPRESSED_ADDIW),
            pc + 8: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=pc - 32)
    await _present_later_boundary(dut, mem, pc)
    assert int(dut.o_pc.value) == pc + 4
    s1 = _read_packet(dut)
    assert s1["sel_nop"] is False
    assert s1["program_counter"] == pc
    assert s1["sel_compressed"] is True
    assert s1["raw_parcel"] == COMPRESSED_NOP
    assert _read_packet(dut, slot2=True)["sel_nop"] is True

    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut)
    await _settle()
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc + 2
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 6
    assert s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED


@cocotb.test()
async def test_compressed_four_parcel_window_and_queue_draining(dut: Any) -> None:
    """Four 16-bit parcels bypass the first pair and drain the second pair from the queue."""
    w0 = _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_NOP)
    w1 = _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_NOP)
    mem = _SimpleFetchMem({BASE_PC: w0, BASE_PC + 4: w1})
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # First window arrives: slots 1+2 emit PC+0 and PC+2; PC+4 and PC+6 buffer in the queue.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["sel_compressed"] is True and s1["raw_parcel"] == COMPRESSED_ADDIW
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 2
    assert s2["sel_compressed"] is True and s2["raw_parcel"] == COMPRESSED_NOP
    assert s2["effective_instr"] == NOP_INSTR

    # Hold i_instr_valid=0 on the next cycle: the queue must still drain PC+4 and PC+6!
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 4
    assert s1["raw_parcel"] == COMPRESSED_ADDIW
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 6
    assert s2["raw_parcel"] == COMPRESSED_NOP


@cocotb.test()
async def test_spanning_32bit_instruction_and_partial_bypass(dut: Any) -> None:
    """A 32-bit instruction spanning window boundaries assembles via zero-cycle partial bypass."""
    # Window 0: [0]=C.NOP, [1..2]=ADD_INSTR_A, [3]=ADD_INSTR_B[15:0]
    # Window 1: [0]=ADD_INSTR_B[31:16], [1]=C.ADDIW, [2..3]=ADD_INSTR_C
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=ADD_INSTR_B & 0xFFFF)
    w2 = _word(lo=(ADD_INSTR_B >> 16) & 0xFFFF, hi=COMPRESSED_ADDIW)
    w3 = ADD_INSTR_C
    mem = _SimpleFetchMem(
        {BASE_PC: w0, BASE_PC + 4: w1, BASE_PC + 8: w2, BASE_PC + 12: w3}
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # Cycle 1: window 0 arrives -> emits C.NOP (PC+0) + ADD_INSTR_A (PC+2), leaving hw[3] queued.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 2
    assert s2["effective_instr"] == ADD_INSTR_A

    mem.capture_request(dut)
    await _step(dut)

    # Cycle 2: window 1 arrives while 1 halfword sits in the queue -> partial bypass
    # stitches ADD_INSTR_B (PC+6) and pairs C.ADDIW (PC+10) in the same cycle!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 6
    assert s1["sel_compressed"] is False and s1["effective_instr"] == ADD_INSTR_B
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 10
    assert (
        s2["sel_compressed"] is True
        and s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED
    )


@cocotb.test()
async def test_stall_buffers_in_parcel_queue_and_asserts_stop_fetch(dut: Any) -> None:
    """Back-end stall fills the parcel queue up to headroom, raises stop_fetch, then drains in order."""
    words = {
        BASE_PC + 4 * i: (ADD_INSTR_A if i % 2 == 0 else ADD_INSTR_B) for i in range(12)
    }
    mem = _SimpleFetchMem(words)
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # Stall PD while streaming windows into the parcel queue.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    saw_stop_fetch = False
    for _ in range(5):
        mem.present(dut, valid=1)
        await _settle()
        s1 = _read_packet(dut, slot2=False)
        assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
        if int(dut.u_parcel_queue.o_stop_fetch.value) == 1:
            saw_stop_fetch = True
        if int(dut.f0_launch.value) == 1:
            mem.capture_request(dut)
        await _step(dut)
    assert saw_stop_fetch, (
        "parcel queue must assert stop_fetch once occupancy reaches headroom"
    )

    # Release stall with i_instr_valid=0 and verify all buffered instructions drain in order.
    _drive_pipeline_ctrl(dut, {"stall": 0})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    drained_pcs: list[int] = []
    for _ in range(6):
        await _settle()
        s1 = _read_packet(dut, slot2=False)
        s2 = _read_packet(dut, slot2=True)
        if not s1["sel_nop"]:
            drained_pcs.append(s1["program_counter"])
        if not s2["sel_nop"]:
            drained_pcs.append(s2["program_counter"])
        await _step(dut)

    assert len(drained_pcs) >= 6
    assert drained_pcs == [BASE_PC + 4 * i for i in range(len(drained_pcs))]


@cocotb.test()
async def test_fetch_gap_and_collapsed_lead_accept(dut: Any) -> None:
    """Multi-cycle i_instr_valid gaps hold the launched request without duplicating or dropping parcels."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: ADD_INSTR_B,
            BASE_PC + 8: ADD_INSTR_C,
            BASE_PC + 12: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Arm collapsed lead by keeping i_instr_valid=0 on the first cycle after reset.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=BASE_PC, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # One more bubble cycle.
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC
    assert _read_packet(dut, slot2=False)["sel_nop"] is True

    # Window arrives -> collapsed-lead accept delivers BASE_PC and BASE_PC + 4 and advances PC.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_B
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8


@cocotb.test()
async def test_served_word_tag_mismatch_triggers_f1_resteer(dut: Any) -> None:
    """A mismatched served-word tag squashes the window, pulses redirect, and resteers o_pc."""
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8

    # Return a stale served tag (wrong word) for F1: must bubble and resteer to BASE_PC.
    mem.present(dut, valid=1, override_served_pc=BASE_PC + 0x40)
    await _settle()
    assert _read_packet(dut, slot2=False)["sel_nop"] is True
    assert int(dut.o_fetch_live_claim.value) == 0
    await _step(dut)

    assert int(dut.o_pc.value) == BASE_PC
    assert int(dut.o_fetch_redirect.value) == 1


@cocotb.test()
async def test_fast_btb_taken_prediction_and_truncation(dut: Any) -> None:
    """A trained F0 fast-BTB hit steers o_pc immediately and marks the predicted branch."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: BRANCH_INSTR,
            BRANCH_TARGET: ADD_INSTR_C,
            BRANCH_TARGET + 4: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    # Train BTB at BASE_PC + 4 (slot 2 of the first 64-bit window) -> BRANCH_TARGET.
    await _train_btb(dut, pc=BASE_PC + 4, target=BRANCH_TARGET, taken=True)

    # Redirect cleanly to BASE_PC so fetch starts fresh at BASE_PC.
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})

    # Launch BASE_PC: F0 BTB hits at pos 2 (BASE_PC + 4) and steers o_pc -> BRANCH_TARGET!
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # Cycle 1: BASE_PC window arrives -> slot 1 = ADD_INSTR_A, slot 2 = BRANCH_INSTR (taken).
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["btb_predicted_taken"] is True
    assert s2["btb_predicted_target"] == BRANCH_TARGET

    mem.capture_request(dut)
    await _step(dut)

    # Cycle 2: BRANCH_TARGET window arrives with zero bubbles!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["program_counter"] == BRANCH_TARGET
    assert s1["effective_instr"] == ADD_INSTR_C


@cocotb.test()
async def test_false_btb_interior_halfword_triggers_resteer(dut: Any) -> None:
    """A fast-BTB hit on the interior halfword of a 32-bit instruction is cancelled and resteered."""
    # Put a 32-bit ADD_INSTR_A at BASE_PC, whose upper halfword at BASE_PC + 2
    # happens to match a stale BTB entry trained on an overlapping compressed path.
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    await _train_btb(
        dut, pc=BASE_PC + 2, target=BRANCH_TARGET, taken=True, compressed=True
    )

    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})

    # Launch BASE_PC: BTB speculatively steers o_pc -> BRANCH_TARGET.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # Window arrives in F1: interior halfword + non-control check cancels BTB hit,
    # emits ADD_INSTR_A/ADD_INSTR_B untaken, and resteers o_pc to BASE_PC + 8!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["effective_instr"] == ADD_INSTR_A and s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_B and s2["btb_predicted_taken"] is False
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8
    assert int(dut.o_fetch_redirect.value) == 1


@cocotb.test()
async def test_fetchq_f1_resteer_consumed_width(dut: Any) -> None:
    """A false hit skips only consumed parcels. A tag miss retries the original PC."""
    pc = 0x101E
    first, second, third = (pc, 0x0085), (pc + 2, 0x0105), (pc + 4, 0x0185)
    word0 = _word(lo=COMPRESSED_NOP, hi=first[1])
    word1 = _word(lo=second[1], hi=third[1])
    await _reset_dut(dut, boot_addr=pc, enable_bp=True)

    # Both predictions start in the upper half of word 0. Only the native
    # one needs word 1. The bytes actually encode three distinct C.ADDIs.
    for certified in (False, True):
        await _train_btb(
            dut, pc=pc, target=BRANCH_TARGET, compressed=not certified, jump=True
        )
        for bad_tag in (False, True):
            await _redirect_fence(dut, pc)
            assert int(dut.o_fetch_need_word1.value) == certified
            await _launch_empty_fetch(dut, pc)
            assert int(dut.o_pc.value) == BRANCH_TARGET
            assert int(dut.f1_src_btb_taken.value) and not int(
                dut.f1_src_btb_is_span.value
            )
            assert int(dut.f1_btb_pos.value) == 1

            if bad_tag:
                _drive_window(
                    dut,
                    word0=ADD_INSTR_A,
                    word1=ADD_INSTR_B,
                    served_pc=pc + 0x40,
                    word1_ready=int(certified),
                )
                await _settle()
                assert int(dut.f1_tag_resteer.value)
                assert not int(dut.f1_accept.value) and not int(dut.f1_push_valid.value)
                _check_fetch_slots(dut)
                await _check_resteer(dut, pc)
                assert not int(dut.q_count_ge.value)
                # A tag retry protects the complete window and inhibits the old hit.
                assert int(dut.o_fetch_need_word1.value)
                await _launch_empty_fetch(dut, pc)
                assert not int(dut.f1_src_btb_taken.value)

            full = certified or bad_tag
            _drive_window(
                dut,
                word0=word0,
                word1=word1 if full else ADD_INSTR_D,
                served_pc=pc,
                word1_ready=int(full),
            )
            await _settle()
            assert int(dut.f1_accept.value) and int(dut.f1_push_valid.value)
            assert int(dut.f1_short_win.value) == (not full)
            assert int(dut.f1_push_count.value) == (3 if full else 1)
            assert not _read_packet(dut)["btb_predicted_taken"]
            if full:
                _check_fetch_slots(dut, first, second)
            else:
                _check_fetch_slots(dut, first)

            if bad_tag:
                assert not int(dut.f1_resteer.value)
                assert int(dut.o_pc.value) == 0x1024
                await _step(dut)
            else:
                assert int(dut.f1_full_pred.value) == certified
                assert int(dut.f1_false_btb_resteer.value)
                await _check_resteer(dut, 0x1024 if certified else 0x1020)

            if not full:
                await _launch_empty_fetch(dut, 0x1020)
                _drive_window(dut, word0=word1, word1=ADD_INSTR_C, served_pc=0x1020)
                await _settle()
                _check_fetch_slots(dut, second, third)
                await _step(dut)
            _drive_window(dut, word0=NOP_INSTR, valid=0)
            await _settle()
            _check_fetch_slots(dut, third if full else (0x1024, ADD_INSTR_C))
            await _step(dut)
            assert not int(dut.q_count_ge.value)
            _check_fetch_slots(dut)


@cocotb.test()
async def test_spanning_btb_branch_fetches_second_word_then_steers(dut: Any) -> None:
    """A predicted branch at hw[3] steers to its target when the tail request launches."""
    # Window 0: [0]=C.NOP, [1..2]=ADD_INSTR_A, [3]=BRANCH_INSTR[15:0]
    # Window 1 (span_tail): [0]=BRANCH_INSTR[31:16]
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=BRANCH_INSTR & 0xFFFF)
    w2 = _word(lo=(BRANCH_INSTR >> 16) & 0xFFFF, hi=COMPRESSED_NOP)
    mem = _SimpleFetchMem(
        {
            BASE_PC: w0,
            BASE_PC + 4: w1,
            BASE_PC + 8: w2,
            BASE_PC + 12: NOP_INSTR,
            BRANCH_TARGET: ADD_INSTR_C,
            BRANCH_TARGET + 4: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(
        dut, pc=BASE_PC + 6, target=BRANCH_TARGET, taken=True, compressed=False
    )

    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})

    # Launch BASE_PC: spanning BTB hit advances sequentially to BASE_PC + 8 first.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8

    # Window 0 arrives; F0 launches span_tail (BASE_PC + 8) and now steers to BRANCH_TARGET.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["program_counter"] == BASE_PC
    assert s2["program_counter"] == BASE_PC + 2
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # Span tail arrives: stitches BRANCH_INSTR at BASE_PC + 6 with btb_predicted_taken=True!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 6
    assert s1["effective_instr"] == BRANCH_INSTR
    assert s1["btb_predicted_taken"] is True
    assert s1["btb_predicted_target"] == BRANCH_TARGET
    assert s2["sel_nop"] is True

    mem.capture_request(dut)
    await _step(dut)

    # Target window arrives immediately after span_tail.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["program_counter"] == BRANCH_TARGET
    assert s1["effective_instr"] == ADD_INSTR_C


async def _check_delayed_span(dut: Any, window: int, instr: int, *, jump: bool) -> None:
    """Compare a launched tail with one armed while the provider is idle."""
    pc, tail, target = window + 6, window + 8, window + 0x200
    head0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A)
    head1 = _word(lo=ADD_INSTR_A >> 16, hi=instr)
    await _reset_dut(dut, boot_addr=window, enable_bp=True)
    await _train_btb(dut, pc=pc, target=target, jump=jump)

    for collapsed in (False, True):
        await _redirect_fence(dut, window)
        _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=int(not collapsed))
        await _settle()
        assert int(dut.f0_launch.value) == (not collapsed)
        _check_fetch_slots(dut)
        await _step(dut)

        _drive_window(dut, word0=head0, word1=head1, served_pc=window)
        await _settle()
        assert int(dut.f1_collapsed_accept.value) == collapsed
        assert int(dut.f1_accept.value) == (not collapsed)
        assert int(dut.f1_valid_btb_taken.value) and int(dut.f1_src_btb_is_span.value)
        assert int(dut.f1_btb_pos.value) == 3
        marked_low = int(dut.f1_raw_p3.value)
        _check_fetch_slots(dut, (window, COMPRESSED_NOP), (window + 2, ADD_INSTR_A))
        assert int(dut.o_pc.value) == (window if collapsed else tail)
        assert int(dut.f0_launch.value) == (not collapsed)
        assert int(dut.npc_sel.value) == 1 << (13 if collapsed else 7)
        await _step(dut)

        _drive_window(dut, word0=NOP_INSTR, served_pc=tail, valid=0)
        await _settle()
        for cycle in range(3):
            assert int(dut.o_pc.value) == (tail if collapsed else target), cycle
            assert int(dut.fetch_pa_valid.value) and not int(dut.f0_stop_fetch.value)
            assert int(dut.f1_req_valid_q.value) == (not collapsed)
            assert int(dut.span_btb_valid_q.value) == collapsed
            # The first idle edge arms a collapsed request at the tail PC.
            assert int(dut.collapsed_armed_q.value) == (collapsed and cycle > 0)
            if not collapsed or cycle:
                assert int(dut.f1_win_pc.value) == tail
                assert int(dut.f1_is_span_tail.value)
            assert int(dut.f1_carry_hi_q.value) and int(dut.q_count_eq1.value)
            assert int(dut.q_ring_last.value) & 1 and int(dut.view0.value) == marked_low
            assert not int(dut.f1_push_valid.value) and not int(dut.q_pop_count.value)
            assert int(dut.npc_sel.value) == 1 << 6
            _check_fetch_slots(dut)
            await _step(dut)

        _drive_window(
            dut,
            word0=_word(lo=instr >> 16, hi=COMPRESSED_ADDIW),
            word1=ADD_INSTR_B,
            served_pc=tail,
        )
        await _settle()
        assert int(dut.o_pc.value) == (tail if collapsed else target)
        assert int(dut.f1_win_pc.value) == tail
        assert int(dut.f1_accept.value) == (not collapsed)
        assert int(dut.f1_collapsed_accept.value) == collapsed
        assert int(dut.f0_launch.value) == (not collapsed)
        assert int(dut.npc_sel.value) == 1 << (7 if collapsed else 13)
        assert int(dut.f1_push_valid.value) and int(dut.f1_push_count.value) == 1
        _check_fetch_slots(dut, (pc, instr))
        branch = _read_packet(dut)
        assert (
            branch["btb_predicted_taken"] and branch["btb_predicted_target"] == target
        )
        await _step(dut)
        assert not int(dut.q_count_ge.value) and not int(dut.f1_carry_hi_q.value)

        if collapsed:
            await _launch_empty_fetch(dut, target)
        _drive_window(dut, word0=ADD_INSTR_C, word1=ADD_INSTR_D, served_pc=target)
        await _settle()
        assert int(dut.f1_accept.value)
        _check_fetch_slots(dut, (target, ADD_INSTR_C), (target + 4, ADD_INSTR_D))
        await _step(dut)
        _drive_window(dut, word0=NOP_INSTR, valid=0)
        await _settle()
        _check_fetch_slots(dut)
        assert not int(dut.q_count_ge.value)


@cocotb.test()
async def test_span_tail_delayed_after_target_step(dut: Any) -> None:
    """A taken BEQ at W+6 retains its low parcel through three missing replies."""
    await _check_delayed_span(dut, BASE_PC, 0x1E52_8D63, jump=False)  # beq x5,x5,+506


@cocotb.test()
async def test_split_span_delayed_tail_pc(dut: Any) -> None:
    """A JAL split over a line steers on tail launch or collapsed acceptance."""
    await _check_delayed_span(dut, BASE_PC + 24, 0x1FA0_006F, jump=True)  # jal x0,+506


@cocotb.test()
async def test_ras_call_return_and_ex_restore(dut: Any) -> None:
    """F0 call pushes the link address, a trained return predicts from RAS, and EX restores it."""
    # Place the return at a distinct BTB index from BASE_PC so both entries coexist.
    ret_pc = BRANCH_TARGET + 0x20
    mem = _SimpleFetchMem(
        {
            BASE_PC: CALL_RA_INSTR,
            BASE_PC + 4: ADD_INSTR_A,
            ret_pc: RETURN_RA_INSTR,
            ret_pc + 4: NOP_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=ret_pc, taken=True, call=True, jump=True)
    # Train return with a stale BTB target; RAS must override it with BASE_PC + 4.
    await _train_btb(
        dut, pc=ret_pc, target=FENCE_TARGET, taken=True, ret=True, jump=True
    )

    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})

    # Cycle 0: launch call at BASE_PC -> pushes BASE_PC + 4, steers to ret_pc.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == ret_pc

    # Cycle 1: launch return at ret_pc -> RAS supplies BASE_PC + 4!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["program_counter"] == BASE_PC
    ckpt_tos = s1["ras_checkpoint_tos"]
    ckpt_cnt = s1["ras_checkpoint_valid_count"]
    ckpt_top = s1["ras_checkpoint_top"]
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 4

    # Cycle 2: verify return packet carries the RAS-predicted target BASE_PC + 4.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["program_counter"] == ret_pc
    assert s1["btb_predicted_taken"] is True
    assert s1["btb_predicted_target"] == BASE_PC + 4

    # Trigger an EX RAS restore and verify the registered restore commits cleanly.
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": TRAP_TARGET,
            "ras_misprediction": 1,
            "ras_restore_tos": ckpt_tos,
            "ras_restore_valid_count": ckpt_cnt,
            "ras_restore_top": ckpt_top,
            "ras_push_after_restore": 1,
            "ras_push_address_after_restore": BASE_PC + 0x20,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {"flush": 0})
    await _step(dut)
    assert int(dut.u_ras.o_nonempty.value) == 1
    assert int(dut.u_ras.o_top.value) == BASE_PC + 0x20


@cocotb.test()
async def test_fetch_faults_and_slot2_deferral(dut: Any) -> None:
    """Word-0 faults, spanning hi-half faults, and slot-2 fault deferral obey all fault contracts."""
    # Case 1: word-0 fault -> slot 1 faults (fetch_fault_hi=0), slot 2 is NOP.
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    mem.faults[BASE_PC] = (1, 1)
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["fetch_fault"] is True
    assert s1["fetch_fault_page"] is True and s1["fetch_fault_hi"] is False
    assert s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is True and s2["fetch_fault"] is False

    # Case 2: non-faulting word 0 + faulting word 1 -> slot 2 deferred, then delivered as slot 1.
    mem2 = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    mem2.faults[BASE_PC + 4] = (1, 0)
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem2.capture_request(dut)
    await _step(dut)
    mem2.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["fetch_fault"] is False
    assert s1["program_counter"] == BASE_PC
    assert s2["sel_nop"] is True and s2["fetch_fault"] is False

    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 4
    assert s1["fetch_fault"] is True and s1["fetch_fault_page"] is False

    # Case 3: upper-half 32-bit instruction straddling clean word 0 -> faulting word 1
    # must set fetch_fault_hi=True on slot 1.
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=COMPRESSED_NOP)
    mem3 = _SimpleFetchMem({BASE_PC: w0, BASE_PC + 4: w1})
    mem3.faults[BASE_PC + 4] = (1, 1)
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem3.capture_request(dut)
    await _step(dut)
    mem3.present(dut, valid=1)
    await _settle()
    # First cycle emits C.NOP at BASE_PC alone (straddling ADD_INSTR_A deferred due to fault).
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["fetch_fault"] is False and s2["sel_nop"] is True

    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 2
    assert s1["fetch_fault"] is True and s1["fetch_fault_hi"] is True
    assert s1["fetch_fault_page"] is True


@cocotb.test()
async def test_pd_redirect_trap_priority_and_fetch_trap_hold(dut: Any) -> None:
    """PD redirect waits for stall release, traps beat PD, and fetch_trap_hold pauses drain."""
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Stalled PD redirect must NOT redirect PC or pulse restore arm 4.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = PD_TARGET
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC
    assert int(dut.o_tage_hist_restore_arm.value) == 0

    # Release stall: PD redirect fires now!
    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    assert int(dut.o_pc.value) == PD_TARGET
    assert (int(dut.o_tage_hist_restore_arm.value) >> 3) & 1 == 1  # arm 4

    # Trap takes priority over simultaneous PD redirect and FENCE.I flush.
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = FENCE_TARGET
    _drive_trap_ctrl(dut, {"trap_taken": 1, "trap_target": TRAP_TARGET})
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    assert int(dut.o_pc.value) == TRAP_TARGET
    assert int(dut.o_tage_hist_restore_arm.value) & 1 == 1  # arm 1

    # Clear redirects and assert i_fetch_trap_hold: suppresses F0 launch and drain output.
    dut.i_pd_redirect.value = 0
    dut.i_fence_i_flush.value = 0
    _drive_trap_ctrl(dut, {})
    _drive_pipeline_ctrl(dut, {"flush": 0})
    dut.i_fetch_trap_hold.value = 1
    _drive_window(
        dut, word0=ADD_INSTR_A, word1=ADD_INSTR_B, served_pc=TRAP_TARGET, valid=1
    )
    await _step(dut)
    assert int(dut.o_pc.value) == TRAP_TARGET
    assert _read_packet(dut, slot2=False)["sel_nop"] is True


@cocotb.test()
async def test_btb_invalidate_four_cycle_hold(dut: Any) -> None:
    """i_btb_invalidate clears entries and blocks training writes during its four-cycle hold."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    # Pulse invalidate and attempt a BTB training write during the hold window.
    dut.i_btb_invalidate.value = 1
    await _step(dut)
    dut.i_btb_invalidate.value = 0

    _drive_from_ex(
        dut,
        {
            "btb_update": 1,
            "btb_update_pc": BASE_PC,
            "btb_update_target": BRANCH_TARGET,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_from_ex(dut, {})
    for _ in range(3):
        await _step(dut)

    # The write landed during the 4-cycle invalidate hold, so BASE_PC must miss.
    _drive_window(dut, word0=BRANCH_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    assert int(dut.btb_taken_raw.value) == 0

    # Training after the hold expires must install normally.
    await _train_btb(dut, pc=BASE_PC, target=BRANCH_TARGET, taken=True)
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})
    await _settle()
    assert int(dut.btb_taken_raw.value) == 1


def _fast_btb_rows(dut: Any) -> int:
    """Return the rows of each fast BTB bank, which FAST_BTB_INDEX_BITS selects."""
    rows = len(dut.u_fetch_btb_2w.btb_valid[0])
    assert 2 * rows == 1 << int(dut.FAST_BTB_INDEX_BITS.value)
    return rows


async def _look_up_fast_btb(dut: Any, pc: int) -> tuple[int, int] | None:
    """Redirect F0 to pc and return the predicted halfword PC and target, if any."""
    await _redirect_fence(dut, pc)
    assert int(dut.o_pc.value) == pc
    if not int(dut.btb_taken_raw.value):
        return None
    site = (pc & ~3) + 2 * int(dut.btb_taken_pos.value)
    return site, int(dut.f0_btb_eff_target.value)


@cocotb.test()
@cocotb.parametrize(second_word=(False, True))
async def test_fast_btb_holds_every_word_of_a_tag_block(
    dut: Any, second_word: bool
) -> None:
    """Every word of a block as large as the fast BTB keeps its own entry.

    With second_word set, each window starts one word earlier, so the other
    bank supplies the hit through the row index registered beside the PC.
    """
    await _reset_dut(dut, enable_bp=True)
    block, words = BASE_PC, 2 * _fast_btb_rows(dut)
    last = block + 4 * (words - 1)
    targets = {block + 4 * word: 0x8000 + 8 * word for word in range(words)}
    # Fill both banks together, or one at a time so the word a window starts
    # at cannot win over the word under test.
    for banks in ((0,), (1,)) if second_word else ((0, 1),):
        dut.i_btb_invalidate.value = 1
        await _step(dut)
        dut.i_btb_invalidate.value = 0
        for _ in range(4):
            await _step(dut)
        sites = [site for site in targets if (site >> 2) & 1 in banks]
        for site in sites:
            await _train_btb(dut, pc=site, target=targets[site], repeats=1)
        for site in sites:
            hit = await _look_up_fast_btb(dut, site - 4 if second_word else site)
            # The word before the block carries the previous block's tag.
            wraps = second_word and site == block
            assert hit == (None if wraps else (site, targets[site])), hex(site)
        # The window at the block's last word reads row 0 for its second word.
        # That row holds the block's first word, whose tag matches.
        if second_word:
            assert await _look_up_fast_btb(dut, last) == (
                None if banks == (0,) else (last, targets[last])
            )


@cocotb.test()
@cocotb.parametrize(offset=(0x000, 0x004, 0x3FA, 0x3FE))
async def test_fast_btb_alias_distance(dut: Any, offset: int) -> None:
    """Branches one table size apart share an entry, and half as far apart do not.

    The distance is 1 KiB with 256 entries and 2 KiB with 512.
    """
    await _reset_dut(dut, enable_bp=True)
    distance = 8 * _fast_btb_rows(dut)
    first = BASE_PC + offset
    neighbor = first + distance // 2
    alias = first + distance
    targets = {first: 0x8000, neighbor: 0x8010, alias: 0x8020}
    for site in (first, neighbor):
        await _train_btb(dut, pc=site, target=targets[site])
    for site in (first, neighbor):
        assert await _look_up_fast_btb(dut, site) == (site, targets[site])
    assert await _look_up_fast_btb(dut, alias) is None

    await _train_btb(dut, pc=alias, target=targets[alias])
    for site in (neighbor, alias):
        assert await _look_up_fast_btb(dut, site) == (site, targets[site])
    assert await _look_up_fast_btb(dut, first) is None


@cocotb.test()
@cocotb.parametrize(early=(False, True), bank=(0, 1))
async def test_fast_btb_last_row_counter(dut: Any, early: bool, bank: int) -> None:
    """The winning update steps its own saturating counter in the last row.

    The losing candidate asks for the other direction at an entry whose row
    differs only in the top index bit. Neither entry may take the other's count.
    """
    await _reset_dut(dut, enable_bp=True)
    rows = _fast_btb_rows(dut)
    site = BASE_PC + 8 * (rows - 1) + 4 * bank
    other = site - 4 * rows
    hits = {site: (site, 0x8000), other: (other, 0x8010)}
    await _train_btb(dut, pc=other, target=hits[other][1], repeats=1)

    # The first update allocates a weakly taken entry. Three taken updates
    # saturate it, so two others stop the prediction, and likewise downward.
    for taken, predicts in (
        (True, True),
        (True, True),
        (True, True),
        (False, True),
        (False, False),
        (False, False),
        (False, False),
        (True, False),
        (True, True),
    ):
        _drive_from_ex(
            dut,
            {
                "btb_update": 1,
                "btb_update_pc": site,
                "btb_update_target": hits[site][1],
                "btb_update_taken": int(taken),
            },
        )
        dut.i_btb_early_update_active.value = int(early)
        for path, pc, direction in (
            ("early" if early else "late", site, taken),
            ("late" if early else "early", other, not taken),
        ):
            getattr(dut, f"i_btb_{path}_update_pc").value = pc
            getattr(dut, f"i_btb_{path}_update_taken").value = int(direction)
        await _step(dut)
        _drive_from_ex(dut, {})
        dut.i_btb_early_update_active.value = 0
        await _step(dut)
        assert await _look_up_fast_btb(dut, site) == (hits[site] if predicts else None)
        assert await _look_up_fast_btb(dut, other) == hits[other]


@cocotb.test()
@cocotb.parametrize(bank=(0, 1))
async def test_fast_btb_last_row_clear(dut: Any, bank: int) -> None:
    """A target in another 4 GiB region and an invalidation each clear the row.

    A cross-region update clears the indexed row's valid bit without tag compare.
    """
    await _reset_dut(dut, enable_bp=True)
    site, target = BASE_PC + 8 * (_fast_btb_rows(dut) - 1) + 4 * bank, 0x8000
    # A same-region not-taken update would leave this entry predicting. Only the
    # other region explains the second miss.
    for region in (0, 1 << 32):
        await _train_btb(dut, pc=site, target=target)
        await _train_btb(dut, pc=site, target=region + target, taken=False, repeats=1)
        assert await _look_up_fast_btb(dut, site) == (
            None if region else (site, target)
        )

    # An update of the row reaches the table on the edge that clears it.
    await _train_btb(dut, pc=site, target=target)
    _drive_from_ex(
        dut,
        {
            "btb_update": 1,
            "btb_update_pc": site,
            "btb_update_target": target,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_from_ex(dut, {})
    dut.i_btb_invalidate.value = 1
    await _settle()
    table = dut.u_fetch_btb_2w
    assert int(table.i_update.value) and int(table.i_invalidate_all.value)
    await _step(dut)
    dut.i_btb_invalidate.value = 0
    assert not any(int(valid.value) for rows in table.btb_valid for valid in rows)
    assert await _look_up_fast_btb(dut, site) is None


@cocotb.test()
@cocotb.parametrize(early=(False, True), bank=(0, 1))
async def test_fast_btb_not_taken_miss_preserves_taken_entry(
    dut: Any, early: bool, bank: int
) -> None:
    """A same-region not-taken miss does not allocate or evict a resident taken entry."""
    await _reset_dut(dut, enable_bp=True)
    rows = _fast_btb_rows(dut)
    distance = 8 * rows
    site = BASE_PC + 8 * (rows - 1) + 4 * bank
    alias = site + distance
    empty = BASE_PC + 4 * bank
    empty_idx = (empty >> 3) & (rows - 1)
    site_target = 0x8000
    alias_target = 0x8040

    async def drive_update(pc: int, target: int, *, taken: bool) -> None:
        _drive_from_ex(
            dut,
            {
                "btb_update": 1,
                "btb_update_pc": pc,
                "btb_update_target": target,
                "btb_update_taken": int(taken),
            },
        )
        dut.i_btb_early_update_active.value = int(early)
        path = "early" if early else "late"
        other = "late" if early else "early"
        getattr(dut, f"i_btb_{path}_update_pc").value = pc
        getattr(dut, f"i_btb_{path}_update_taken").value = int(taken)
        getattr(dut, f"i_btb_{other}_update_pc").value = empty
        getattr(dut, f"i_btb_{other}_update_taken").value = int(not taken)
        await _step(dut)
        _drive_from_ex(dut, {})
        dut.i_btb_early_update_active.value = 0
        await _step(dut)

    # A not-taken miss in an empty slot does not install a valid entry.
    await drive_update(empty, alias_target, taken=False)
    table = dut.u_fetch_btb_2w
    assert not int(table.btb_valid[bank][empty_idx].value)

    # Train site strongly taken, then send repeated same-region not-taken misses for its alias.
    for _ in range(2):
        await drive_update(site, site_target, taken=True)
    for _ in range(3):
        await drive_update(alias, alias_target, taken=False)
        assert await _look_up_fast_btb(dut, site) == (site, site_target)

    # Site's counter must remain strongly taken: one not-taken hit leaves it
    # predicting taken, and a second stops the prediction.
    await drive_update(site, site_target, taken=False)
    assert await _look_up_fast_btb(dut, site) == (site, site_target)
    await drive_update(site, site_target, taken=False)
    assert await _look_up_fast_btb(dut, site) is None


@cocotb.test()
async def test_fast_btb_last_word_span(dut: Any) -> None:
    """A 32-bit jump in the table's last halfword takes its tail from the next block.

    A hit there on bytes that hold no jump is dropped, and fetch continues in
    sequence.
    """
    window = BASE_PC + 8 * (_fast_btb_rows(dut) - 1)
    pc, tail = window + 6, window + 8
    await _check_delayed_span(dut, window, 0x1FA0_006F, jump=True)  # jal x0,+506

    await _redirect_fence(dut, window)
    await _launch_empty_fetch(dut, window)
    assert int(dut.f1_src_btb_taken.value) and int(dut.f1_src_btb_is_span.value)
    _drive_window(
        dut,
        word0=_word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A),
        word1=_word(lo=ADD_INSTR_A >> 16, hi=COMPRESSED_ADDIW),
        served_pc=window,
    )
    await _settle()
    assert int(dut.f1_false_btb.value) and not int(dut.f1_resteer.value)
    _check_fetch_slots(dut, (window, COMPRESSED_NOP), (window + 2, ADD_INSTR_A))
    assert int(dut.o_pc.value) == tail and int(dut.f0_launch.value)
    assert int(dut.npc_sel.value) == 1 << 13
    await _step(dut)
    _drive_window(dut, word0=ADD_INSTR_B, word1=ADD_INSTR_C, served_pc=tail)
    await _settle()
    _check_fetch_slots(dut, (pc, COMPRESSED_ADDIW), (tail, ADD_INSTR_B))
    assert not _read_packet(dut)["btb_predicted_taken"]


@cocotb.test()
async def test_backing_btb_window_lookup_and_slot2_by_size(dut: Any) -> None:
    """After its reset sweep, backing_btb delivers window hits and per-size slot-2 outputs."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: CALL_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    # Let backing_btb finish its 512-set reset clear sweep.
    for _ in range(520):
        await _step(dut)

    # Train a jump at BASE_PC + 4 -> BRANCH_TARGET in both fast BTB and backing BTB,
    # then evict it from the fast BTB so only backing_btb predicts it.
    await _train_btb(
        dut,
        pc=BASE_PC + 4,
        target=BRANCH_TARGET,
        taken=True,
        call=True,
        jump=True,
        repeats=1,
    )
    await _evict_from_fast_btb(dut, BASE_PC + 4)
    # Wait 3 cycles for backing_btb's 3-stage update pipeline to commit.
    for _ in range(4):
        await _step(dut)

    # Fetch BASE_PC window and verify slot 2 carries the backing BTB hit and target.
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = BASE_PC
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    assert int(dut.u_fetch_btb_2w.o_w1_hit.value) == 0
    mem.capture_request(dut)
    await _step(dut)

    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert (int(dut.o_backing_hit.value) >> 1) & 1 == 1
    backing_tgt = int(dut.o_backing_target.value)
    tgt_bits = len(dut.o_backing_target) // 2
    s2_tgt = ((backing_tgt >> tgt_bits) & ((1 << tgt_bits) - 1)) << 1
    assert s2_tgt == BRANCH_TARGET

    # Hold the pair for one cycle. The same hit must now come from the
    # queue alone, and disappear on either a trap hold or a flush.
    assert dut.f1_push_valid.value
    _drive_pipeline_ctrl(dut, {"stall": 1})
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_window(dut, word0=NOP_INSTR, valid=0)
    await _settle()
    assert not dut.f1_push_valid.value
    assert not _read_packet(dut, slot2=True)["sel_nop"]
    assert int(dut.o_backing_hit.value) & 2

    dut.i_fetch_trap_hold.value = 1
    await _settle()
    assert _read_packet(dut, slot2=True)["sel_nop"]
    assert int(dut.o_backing_hit.value) & 2 == 0

    dut.i_fetch_trap_hold.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _settle()
    assert _read_packet(dut, slot2=True)["sel_nop"]
    assert int(dut.o_backing_hit.value) & 2 == 0


# =============================================================================
# Restored Front-End-Independent Contracts & Decoupled Edge-Case Coverage
# =============================================================================

JAL_X0_INSTR = 0x0000006F  # jal x0, 0
JALR_X0_X5_INSTR = 0x00028067  # jalr x0, 0(x5)
JALR_SWAP_RA_INSTR = 0x000080E7  # jalr ra, 0(ra) (call+return swap)
COMPRESSED_BEQZ = 0xC001  # c.beqz x8, 0
COMPRESSED_JR_X5 = 0x8282  # c.jr x5
COMPRESSED_JALR_X5 = 0x9282  # c.jalr x5
COMPRESSED_JR_RA = 0x8082  # c.jr ra
COMPRESSED_JALR_RA = 0x9082  # c.jalr ra
PAGE_END_WORD = 0x0001_3FFC
UNMAPPED_BARE_PC = 0x0004_0000  # above 128 KiB BRAM exec PMA, below DDR


async def _redirect_fence(dut: Any, target: int) -> None:
    """Redirect IF cleanly to target using FENCE.I flush."""
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = target
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {"flush": 0})
    await _settle()


def _ras_state(dut: Any) -> tuple[int, int, int]:
    """Return (nonempty, valid_count, top) from u_ras."""
    return (
        int(dut.u_ras.o_nonempty.value),
        int(dut.u_ras.o_valid_count.value),
        int(dut.u_ras.o_top.value),
    )


async def _launch_and_present(
    dut: Any,
    mem: _SimpleFetchMem,
    *,
    stall: int = 0,
    served_high: int = 0,
    valid: int = 1,
    override_served_pc: int | None = None,
) -> None:
    """Launch current o_pc on cycle 0 and present its window on cycle 1."""
    _drive_pipeline_ctrl(dut, {"stall": stall})
    _drive_window(
        dut,
        word0=NOP_INSTR,
        word1=NOP_INSTR,
        served_pc=0,
        valid=1,
        served_high=served_high,
    )
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    base = 0 if mem.pending_pc is None else (mem.pending_pc & ~3)
    f0, f0p = mem.read_fault(base)
    f1, f1p = mem.read_fault(base + 4)
    _drive_window(
        dut,
        word0=mem.read_word(base),
        word1=mem.read_word(base + 4),
        served_pc=base if override_served_pc is None else override_served_pc,
        valid=valid,
        fault0=f0,
        fault0_page=f0p,
        fault1=f1,
        fault1_page=f1p,
        served_high=served_high,
    )
    await _settle()


# -----------------------------------------------------------------------------
# Group A: Redirects during fetch gaps & stalls (no duplicates / no +2 desync)
# -----------------------------------------------------------------------------


@cocotb.test()
async def test_fetchq_redirect_split_instruction(dut: Any) -> None:
    """A stalled redirect discards a lone ADDI low half and its returning suffix."""
    tail = BASE_PC + 8
    head0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A)
    head1 = _word(lo=ADD_INSTR_A >> 16, hi=0x0093)
    suffix = _word(lo=0x4560, hi=COMPRESSED_NOP)
    old_hist, target_hist = 0x1234, 0x5678
    await _reset_dut(dut)

    for ex_wins in (False, True):
        target = (BRANCH_TARGET if ex_wins else PD_TARGET) + 2
        for late in (False, True):
            await _redirect_fence(dut, BASE_PC)
            dut.i_itt_hist.value = old_hist
            await _launch_empty_fetch(dut, BASE_PC)
            _drive_window(dut, word0=head0, word1=head1, served_pc=BASE_PC)
            await _settle()
            _check_fetch_slots(
                dut, (BASE_PC, COMPRESSED_NOP), (BASE_PC + 2, ADD_INSTR_A)
            )
            assert int(dut.o_tage_lookup_hist.value) == old_hist
            assert int(dut.f0_launch.value) and int(dut.o_pc.value) == tail
            old_low = int(dut.f1_raw_p3.value)
            await _step(dut)
            _drive_window(dut, word0=suffix, served_pc=tail, valid=0)
            await _settle()
            assert int(dut.q_count_eq1.value) and int(dut.f1_carry_hi_q.value)
            assert int(dut.view0.value) == old_low
            assert int(dut.u_parcel_queue.meta_count_q.value) == 1
            assert int(dut.f1_req_valid_q.value) and int(dut.f1_win_pc.value) == tail
            _check_fetch_slots(dut)

            # On the first clear edge a matching response can still be in
            # the bypass view. Neither slot may reach PD from that view.
            held_pc = int(dut.o_pc.value)
            dut.i_pd_redirect.value = 1
            dut.i_pd_redirect_target.value = PD_TARGET + 2
            for cycle in range(3):
                stalled = cycle < 2
                _drive_pipeline_ctrl(dut, {"stall": stalled})
                if not stalled and ex_wins:
                    _drive_from_ex(
                        dut, {"branch_taken": 1, "branch_target_address": target}
                    )
                dut.i_instr_valid.value = int(cycle == 0 and not late)
                await _settle()
                arm = 6 if stalled else (3 if ex_wins else 4)
                assert int(dut.npc_sel.value) == 1 << arm
                assert int(dut.pqueue_flush.value) and not int(dut.f1_accept.value)
                assert int(dut.f1_push_valid.value) == (cycle == 0 and not late)
                _check_fetch_slots(dut)
                await _step(dut)
                assert int(dut.o_pc.value) == (held_pc if stalled else target)
                assert not int(dut.q_count_ge.value) and not int(dut.q_stop_fetch.value)
                assert not int(dut.u_parcel_queue.meta_count_q.value)
                assert not int(dut.f1_carry_hi_q.value) and not int(
                    dut.f1_req_valid_q.value
                )

            dut.i_pd_redirect.value = 0
            _drive_from_ex(dut, {})
            dut.i_itt_hist.value = target_hist
            await _launch_empty_fetch(dut, target)
            if late:
                _drive_window(dut, word0=suffix, served_pc=tail)
                await _settle()
                assert int(dut.f1_tag_resteer.value) and not int(
                    dut.f1_push_valid.value
                )
                _check_fetch_slots(dut)
                await _check_resteer(dut, target)
                assert not int(dut.u_parcel_queue.meta_count_q.value)
                await _launch_empty_fetch(dut, target)

            _drive_window(
                dut,
                word0=_word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW),
                word1=ADD_INSTR_B,
                served_pc=target,
            )
            await _settle()
            assert int(dut.f1_accept.value) and int(dut.f1_start_off.value)
            _check_fetch_slots(
                dut, (target, COMPRESSED_ADDIW), (target + 2, ADD_INSTR_B)
            )
            assert int(dut.o_tage_lookup_hist.value) == target_hist
            await _step(dut)
            _drive_window(dut, word0=NOP_INSTR, valid=0)
            await _settle()
            _check_fetch_slots(dut)
            assert not int(dut.q_count_ge.value) and not int(
                dut.u_parcel_queue.meta_count_q.value
            )


@cocotb.test()
async def test_pd_redirect_during_fetch_gap_does_not_duplicate_target(
    dut: Any,
) -> None:
    """A PD redirect arriving during a fetch gap delivers the target stream once."""
    pd_target = BASE_PC + 0x104
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: BRANCH_INSTR,
            pd_target: ADD_INSTR_C,
            pd_target + 4: ADD_INSTR_D,
            pd_target + 8: ADD_INSTR_A,
            pd_target + 12: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC + 4, target=BRANCH_TARGET, taken=True)
    await _redirect_fence(dut, BASE_PC)

    # Launch BASE_PC so a fast-BTB prediction fires toward BRANCH_TARGET.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # PD redirect arrives during a fetch-invalid gap (i_instr_valid=0).
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = pd_target
    await _step(dut)
    dut.i_pd_redirect.value = 0
    assert int(dut.o_pc.value) == pd_target
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1

    # Hold i_instr_valid=0 across mixed stalled/unstalled gap cycles.
    for stalled in (False, True, True, False):
        _drive_pipeline_ctrl(dut, {"stall": int(stalled)})
        await _settle()
        assert _read_packet(dut, slot2=False)["sel_nop"] is True
        await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == pd_target

    # Stale response from the old path (BASE_PC) must be ignored by tag match.
    _drive_window(dut, word0=ADD_INSTR_A, word1=ADD_INSTR_B, served_pc=BASE_PC, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["sel_nop"] is True

    # Matching response for pd_target delivers pd_target and pd_target+4 once via collapsed
    # accept, then cycle 1 launches pd_target+8 and cycle 2 delivers pd_target+8,+12.
    presented: list[int] = []
    mem.pending_pc = pd_target
    for step_idx in range(4):
        if step_idx == 0:
            mem.present(dut, valid=1)
        elif step_idx == 1:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
            await _settle()
            mem.capture_request(dut)
        elif step_idx == 2:
            mem.present(dut, valid=1)
        else:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        for slot2 in (False, True):
            pkt = _read_packet(dut, slot2=slot2)
            if not pkt["sel_nop"]:
                presented.append(pkt["program_counter"])
        await _step(dut)

    assert presented == [pd_target, pd_target + 4, pd_target + 8, pd_target + 12]


@cocotb.test()
async def test_branch_redirect_lands_during_fetch_invalid(dut: Any) -> None:
    """EX branch redirect lands while i_instr_valid=0, holds across gaps, then emits target."""
    mem = _SimpleFetchMem(
        {
            BRANCH_TARGET: ADD_INSTR_C,
            BRANCH_TARGET + 4: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Sit in a fetch-invalid gap before EX branch recovery fires.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC

    _drive_from_ex(dut, {"branch_taken": 1, "branch_target_address": BRANCH_TARGET})
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {"flush": 0})
    assert int(dut.o_pc.value) == BRANCH_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1

    # Hold invalid for 2 more cycles: PC stays at BRANCH_TARGET and output bubbles.
    for _ in range(2):
        await _settle()
        assert int(dut.o_pc.value) == BRANCH_TARGET
        assert _read_packet(dut, slot2=False)["sel_nop"] is True
        await _step(dut)

    # First valid response with stale tag (BASE_PC) must bubble.
    _drive_window(dut, word0=ADD_INSTR_A, word1=ADD_INSTR_B, served_pc=BASE_PC, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["sel_nop"] is True

    # Matching response for BRANCH_TARGET delivers immediately via collapsed accept.
    mem.pending_pc = BRANCH_TARGET
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BRANCH_TARGET
    assert s1["effective_instr"] == ADD_INSTR_C
    assert s2["sel_nop"] is False and s2["program_counter"] == BRANCH_TARGET + 4
    assert s2["effective_instr"] == ADD_INSTR_D


@cocotb.test()
async def test_pd_redirect_with_stall_kills_btb_prediction_path(dut: Any) -> None:
    """A PD redirect colliding with an F0 BTB hit survives a multi-cycle stall without leaking."""
    stale_pred_target = BASE_PC + 0x5000
    pd_target = BASE_PC + 0x6000
    mem = _SimpleFetchMem(
        {
            pd_target: ADD_INSTR_A,
            pd_target + 4: ADD_INSTR_B,
            pd_target + 8: ADD_INSTR_C,
            pd_target + 12: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=stale_pred_target, taken=True)
    await _redirect_fence(dut, BASE_PC)

    # Collide PD redirect with an F0 BTB hit at BASE_PC.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = pd_target
    await _settle()
    assert int(dut.btb_taken_raw.value) == 1
    await _step(dut)
    dut.i_pd_redirect.value = 0
    dut.i_pd_redirect_target.value = 0

    assert int(dut.o_pc.value) == pd_target
    assert int(dut.o_fetch_cached_retarget.value) == 1

    # Immediate multi-cycle stall while provider responds for pd_target.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    mem.capture_request(dut)
    await _step(dut)
    for _ in range(3):
        mem.present(dut, valid=1)
        await _settle()
        s1 = _read_packet(dut, slot2=False)
        if not s1["sel_nop"]:
            assert s1["program_counter"] == pd_target
        if int(dut.f0_launch.value) == 1:
            mem.capture_request(dut)
        await _step(dut)

    # Release stall and verify every emitted PC stays strictly on pd_target path.
    _drive_pipeline_ctrl(dut, {"stall": 0})
    presented: list[int] = []
    for _ in range(5):
        mem.present(dut, valid=1)
        await _settle()
        for slot2 in (False, True):
            pkt = _read_packet(dut, slot2=slot2)
            if not pkt["sel_nop"]:
                presented.append(pkt["program_counter"])
        if int(dut.f0_launch.value) == 1:
            mem.capture_request(dut)
        await _step(dut)

    assert presented[:4] == [pd_target, pd_target + 4, pd_target + 8, pd_target + 12]
    assert len(presented) == len(set(presented)), f"duplicate PCs: {presented}"


@cocotb.test()
async def test_pd_redirect_btb_collision_stall_no_duplicate_on_release(
    dut: Any,
) -> None:
    """After a PD redirect + BTB collision + stall, release emits each target PC once."""
    stale_pred_target = BASE_PC + 0x5000
    pd_target = BASE_PC + 0x6200
    mem = _SimpleFetchMem(
        {
            pd_target + 4 * i: (ADD_INSTR_A if i % 2 == 0 else ADD_INSTR_B)
            for i in range(8)
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=stale_pred_target, taken=True)
    await _redirect_fence(dut, BASE_PC)

    # Collision cycle: unstalled PD redirect while F0 BTB hits.
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = pd_target
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    dut.i_pd_redirect.value = 0
    assert int(dut.o_pc.value) == pd_target

    # Next cycle: stall starts while i_instr_valid=0 for 3 cycles (arms collapsed lead).
    _drive_pipeline_ctrl(dut, {"stall": 1})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    for _ in range(3):
        await _step(dut)
        assert _read_packet(dut, slot2=False)["sel_nop"] is True

    # Release stall and serve pd_target window, then pd_target+8 window.
    _drive_pipeline_ctrl(dut, {"stall": 0})
    mem.pending_pc = pd_target
    presented: list[int] = []
    for cyc in range(4):
        if cyc == 0:
            mem.present(dut, valid=1)
        elif cyc == 1:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
            mem.capture_request(dut)
        elif cyc == 2:
            mem.present(dut, valid=1)
        else:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        for slot2 in (False, True):
            pkt = _read_packet(dut, slot2=slot2)
            if not pkt["sel_nop"]:
                presented.append(pkt["program_counter"])
        await _step(dut)

    assert presented == [pd_target, pd_target + 4, pd_target + 8, pd_target + 12]


@cocotb.test()
async def test_pd_redirect_stall_32bit_target_no_plus2_desync(dut: Any) -> None:
    """A stalled PD redirect colliding with a BTB hit never splits a 32-bit instruction."""
    pd_target = BASE_PC + 0x6400
    mem = _SimpleFetchMem(
        {
            pd_target + 4 * i: (ADD_INSTR_A if i % 2 == 0 else ADD_INSTR_B)
            for i in range(10)
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(
        dut, pc=BASE_PC, target=BASE_PC + 0x5202, taken=True, compressed=True
    )
    await _redirect_fence(dut, BASE_PC)

    # Hold PD redirect under stall for 3 cycles (flushing queue each cycle).
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = pd_target
    _drive_pipeline_ctrl(dut, {"stall": 1})
    for _ in range(3):
        await _step(dut)
        assert int(dut.o_pc.value) == BASE_PC
        assert int(dut.o_fetch_redirect.value) == 0

    # Release stall so PD redirect takes effect.
    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    dut.i_pd_redirect.value = 0
    assert int(dut.o_pc.value) == pd_target

    # Launch and stream 4 native 64-bit windows; every emitted PC must stay 4-byte aligned.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    pcs: list[int] = []
    for _ in range(4):
        mem.present(dut, valid=1)
        await _settle()
        for slot2 in (False, True):
            pkt = _read_packet(dut, slot2=slot2)
            assert pkt["sel_nop"] is False
            assert (pkt["program_counter"] & 0x2) == 0, (
                f"+2 desync at {pkt['program_counter']:#x}"
            )
            assert pkt["sel_compressed"] is False
            pcs.append(pkt["program_counter"])
        mem.capture_request(dut)
        await _step(dut)
    assert pcs == [pd_target + 4 * i for i in range(8)]


# -----------------------------------------------------------------------------
# Group B: RAS operations exactly once under stall, squash, restore, forwarding
# -----------------------------------------------------------------------------


@cocotb.test()
async def test_typed_call_pushes_once_when_stalled_and_drained(dut: Any) -> None:
    """A trained call pushes exactly once at F0 and never re-pushes while stalled in drain."""
    call_pc = BASE_PC
    callee = BASE_PC + 0x1000
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            call_pc + 4: NOP_INSTR,
            callee: ADD_INSTR_A,
            callee + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(dut, pc=call_pc, target=callee, taken=True, call=True, jump=True)
    await _redirect_fence(dut, call_pc)

    # Launch call window while PD is stalled: F0 pushes link ONCE on launch.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == callee

    # Present call window and hold PD stalled for 4 cycles: RAS count must stay 1.
    mem.present(dut, valid=1)
    await _settle()
    for cyc in range(4):
        if cyc > 0:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
            await _settle()
        s1 = _read_packet(dut, slot2=False)
        assert s1["sel_nop"] is False
        assert s1["program_counter"] == call_pc
        assert s1["btb_predicted_taken"] is True
        assert s1["btb_predicted_target"] == callee
        assert s1["ras_checkpoint_valid_count"] == 0  # pre-push checkpoint
        assert _ras_state(dut) == (1, 1, call_pc + 4)
        await _step(dut)

    # Release stall: call drains cleanly and RAS still holds exactly 1 copy of link.
    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    assert _ras_state(dut) == (1, 1, call_pc + 4)


@cocotb.test()
async def test_slot2_stalled_call_updates_ras_once(dut: Any) -> None:
    """A trained compressed call in slot 2 pushes its link once even across a multi-cycle stall."""
    slot1_pc = BASE_PC
    slot2_pc = BASE_PC + 2
    callee = BASE_PC + 0x1400
    w0 = _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_JALR_X5)
    mem = _SimpleFetchMem(
        {
            slot1_pc: w0,
            slot1_pc + 4: NOP_INSTR,
            callee: ADD_INSTR_A,
            callee + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=slot1_pc, enable_bp=True)
    await _train_btb(
        dut,
        pc=slot2_pc,
        target=callee,
        taken=True,
        compressed=True,
        call=True,
        jump=True,
    )
    await _redirect_fence(dut, slot1_pc)

    # Launch under stall: F0 steers to callee and pushes slot2_pc + 2 once.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == callee

    # Hold window in drain under stall for 4 cycles.
    mem.present(dut, valid=1)
    await _settle()
    for cyc in range(4):
        if cyc > 0:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
            await _settle()
        s2 = _read_packet(dut, slot2=True)
        assert s2["sel_nop"] is False
        assert s2["program_counter"] == slot2_pc
        assert s2["btb_predicted_taken"] is True
        assert s2["btb_predicted_target"] == callee
        assert s2["ras_checkpoint_valid_count"] == 0
        assert _ras_state(dut) == (1, 1, slot2_pc + 2)
        await _step(dut)

    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    assert _ras_state(dut) == (1, 1, slot2_pc + 2)


@cocotb.test()
async def test_slot2_stalled_return_preserves_ras_target(dut: Any) -> None:
    """A trained return in slot 2 preserves its RAS target across stalls and pops once."""
    call_pc = BASE_PC
    ret_win_pc = BASE_PC + 0x1200
    ret_pc = ret_win_pc + 4
    stale_target = BASE_PC + 0x2400
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            call_pc + 4: NOP_INSTR,
            ret_win_pc: ADD_INSTR_A,
            ret_pc: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(
        dut, pc=call_pc, target=ret_win_pc, taken=True, call=True, jump=True
    )
    await _train_btb(
        dut, pc=ret_pc, target=stale_target, taken=True, ret=True, jump=True
    )
    await _redirect_fence(dut, call_pc)

    # Launch call window -> pushes call_pc + 4 and steers to ret_win_pc.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == ret_win_pc

    # Present call window while launching ret_win_pc -> RAS predicts call_pc + 4 and pops once.
    mem.present(dut, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == call_pc + 4

    # Present ret_win_pc under multi-cycle stall: slot 2 keeps RAS target & pre-pop ckpt=1.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    mem.present(dut, valid=1)
    await _settle()
    for cyc in range(4):
        if cyc > 0:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
            await _settle()
        s2 = _read_packet(dut, slot2=True)
        assert s2["sel_nop"] is False
        assert s2["program_counter"] == ret_pc
        assert s2["btb_predicted_taken"] is True
        assert s2["btb_predicted_target"] == call_pc + 4
        assert s2["ras_checkpoint_valid_count"] == 1
        assert s2["ras_checkpoint_top"] == call_pc + 4
        assert _ras_state(dut)[:2] == (0, 0)
        await _step(dut)

    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_squashed_typed_call_leaves_ras_unchanged(dut: Any) -> None:
    """A redirect/flush coinciding with a trained F0 call drops its RAS push."""
    call_pc = BASE_PC
    callee = BASE_PC + 0x1000
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(dut, pc=call_pc, target=callee, taken=True, call=True, jump=True)

    for squash in ("pd_redirect", "flush"):
        await _redirect_fence(dut, call_pc)
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        if squash == "pd_redirect":
            dut.i_pd_redirect.value = 1
            dut.i_pd_redirect_target.value = BASE_PC + 0x40
        else:
            _drive_pipeline_ctrl(dut, {"flush": 1})
        await _settle()
        assert int(dut.btb_taken_raw.value) == 1
        assert int(dut.f0_ras_push.value) == 0, squash
        await _step(dut)
        dut.i_pd_redirect.value = 0
        _drive_pipeline_ctrl(dut, {})
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        assert int(dut.f0_ras_push_q.value) == 0, squash
        await _step(dut)
        assert _ras_state(dut)[:2] == (0, 0), squash


@cocotb.test()
async def test_pd_redirect_ras_operation_happens_once_under_stall(dut: Any) -> None:
    """A held PD redirect pushes or pops RAS exactly once when stall releases, and flush drops it."""
    link = BASE_PC + 0x204
    await _reset_dut(dut, boot_addr=BASE_PC)

    async def drive_pd_ras(
        *, push: bool, pop: bool, cycles: int, flush: bool = False
    ) -> None:
        dut.i_pd_redirect.value = 1
        dut.i_pd_redirect_target.value = BASE_PC + 0x400
        dut.i_pd_redirect_ras_push.value = int(push)
        dut.i_pd_redirect_ras_pop.value = int(pop)
        dut.i_pd_redirect_ras_link.value = link
        for cyc in range(cycles):
            last = cyc == cycles - 1
            _drive_pipeline_ctrl(dut, {"stall": int(not last), "flush": int(flush)})
            await _settle()
            if not last or flush:
                assert int(dut.pd_ras_restore.value) == 0
            await _step(dut)
            if not last or flush:
                assert int(dut.ras_restore_q.value) == 0
        dut.i_pd_redirect.value = 0
        dut.i_pd_redirect_ras_push.value = 0
        dut.i_pd_redirect_ras_pop.value = 0
        _drive_pipeline_ctrl(dut, {})
        await _step(dut)
        await _step(dut)

    # Push held across 3 stalled cycles -> commits exactly once on release.
    await drive_pd_ras(push=True, pop=False, cycles=3)
    assert _ras_state(dut) == (1, 1, link)

    # Flush beats PD redirect -> does NOT push a second time.
    await drive_pd_ras(push=True, pop=False, cycles=1, flush=True)
    assert _ras_state(dut) == (1, 1, link)

    # Pop held across 2 stalled cycles -> pops once leaving count=0.
    # Capture PD's checkpoint first so pd_ras_ckpt_cnt_q reflects count=1.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    mem = _SimpleFetchMem({int(dut.o_pc.value) - 8: ADD_INSTR_A})
    mem.pending_pc = int(dut.o_pc.value) - 8
    mem.present(dut, valid=1)
    await _step(dut)
    assert int(dut.pd_ras_ckpt_cnt_q.value) == 1

    await drive_pd_ras(push=False, pop=True, cycles=2)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_ras_restore_forwarding_non_pure_pop_and_swap(dut: Any) -> None:
    """Forwarded eff_ras_* on EX restore (+push, +swap nonempty/empty) matches u_ras next cycle."""
    ret_pc = BASE_PC + 0x1600
    link1 = BASE_PC + 0x208
    link2 = BASE_PC + 0x308
    mem = _SimpleFetchMem({ret_pc: RETURN_RA_INSTR, ret_pc + 4: NOP_INSTR})
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(
        dut, pc=ret_pc, target=FENCE_TARGET, taken=True, ret=True, jump=True
    )

    # Case 1: EX restore + push -> next cycle ras_restore_q=1 forwards eff_ras_top=link1,
    # allowing an immediate F0 return at ret_pc to predict link1 with zero bubble!
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": ret_pc,
            "ras_misprediction": 1,
            "ras_restore_tos": 0,
            "ras_restore_valid_count": 0,
            "ras_restore_top": 0,
            "ras_push_after_restore": 1,
            "ras_push_address_after_restore": link1,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})

    assert int(dut.o_pc.value) == ret_pc
    assert int(dut.ras_restore_q.value) == 1
    assert int(dut.eff_ras_nonempty.value) == 1
    assert int(dut.eff_ras_top.value) == link1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == link1

    # Case 2: EX restore + coroutine swap (push+pop) on nonempty stack (cnt=1 -> top=link2, cnt=1).
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": BASE_PC,
            "ras_misprediction": 1,
            "ras_restore_tos": 1,
            "ras_restore_valid_count": 1,
            "ras_restore_top": link1,
            "ras_push_after_restore": 1,
            "ras_pop_after_restore": 1,
            "ras_push_address_after_restore": link2,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    assert int(dut.eff_ras_nonempty.value) == 1
    assert int(dut.eff_ras_cnt.value) == 1
    assert int(dut.eff_ras_top.value) == link2
    await _step(dut)
    assert _ras_state(dut) == (1, 1, link2)

    # Case 3: EX restore + swap (push+pop) on EMPTY stack (cnt=0 stays empty).
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": BASE_PC,
            "ras_misprediction": 1,
            "ras_restore_tos": 0,
            "ras_restore_valid_count": 0,
            "ras_restore_top": 0,
            "ras_push_after_restore": 1,
            "ras_pop_after_restore": 1,
            "ras_push_address_after_restore": link2,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})
    await _settle()
    assert int(dut.eff_ras_nonempty.value) == 0
    assert int(dut.eff_ras_cnt.value) == 0
    await _step(dut)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_ras_pure_pop_restore_suppresses_f0_pred_and_uses_live_ckpt(
    dut: Any,
) -> None:
    """A pure-pop RAS restore disables F0 prediction for 1 cycle and captures live u_ras ckpt."""
    link1 = BASE_PC + 0x204
    link2 = BASE_PC + 0x208
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=BRANCH_TARGET, taken=True)

    # Seed RAS with 2 entries: bottom=link1 (tos=1), top=link2 (tos=2).
    for tos, cnt, top, link in ((0, 0, 0, link1), (1, 1, link1, link2)):
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": BASE_PC,
                "ras_misprediction": 1,
                "ras_restore_tos": tos,
                "ras_restore_valid_count": cnt,
                "ras_restore_top": top,
                "ras_push_after_restore": 1,
                "ras_push_address_after_restore": link,
            },
        )
        _drive_pipeline_ctrl(dut, {"flush": 1})
        await _step(dut)
        _drive_from_ex(dut, {})
        _drive_pipeline_ctrl(dut, {})
        await _step(dut)
    assert _ras_state(dut) == (1, 2, link2)

    # Pure-pop restore from (tos=2, cnt=2, top=link2) -> next cycle count=1, top=link1.
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": BASE_PC,
            "ras_misprediction": 1,
            "ras_restore_tos": 2,
            "ras_restore_valid_count": 2,
            "ras_restore_top": link2,
            "ras_pop_after_restore": 1,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})

    # On the pure-pop commit cycle, f0_pred_en is suppressed so BTB at BASE_PC must NOT fire.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    assert int(dut.ras_restore_pure_pop_q.value) == 1
    assert int(dut.f0_pred_en.value) == 0
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8  # sequential, NOT BRANCH_TARGET

    # Next cycle: u_ras holds (1, 1, link1) and F1's packet carries the exact live checkpoint!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["ras_checkpoint_valid_count"] == 1
    assert s1["ras_checkpoint_top"] == link1


async def _ex_ras_recovery(
    dut: Any, checkpoint: tuple[int, int, int], *, push: int | None = None
) -> None:
    """Restore (pointer, count, top) from EX, then replay a call to push, or a return."""
    tos, count, top = checkpoint
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": BASE_PC,
            "ras_misprediction": 1,
            "ras_restore_tos": tos,
            "ras_restore_valid_count": count,
            "ras_restore_top": top,
            "ras_push_after_restore": int(push is not None),
            "ras_pop_after_restore": int(push is None),
            "ras_push_address_after_restore": push or 0,
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})
    await _step(dut)


@cocotb.test()
async def test_ras_tier_bits_follow_every_entry(dut: Any) -> None:
    """Each entry keeps its own cached-region bit through a full stack and an overwrite.

    Entries half the stack apart always hold addresses in different regions, so
    a bit read or written at a truncated pointer disagrees with its entry.
    """
    depth = 1 << RAS_PTR_BITS
    half = depth // 2
    cached = [(i % half in (0, 1, 3, 6)) != (i >= half) for i in range(depth)]
    cached.append(not cached[0])  # Overwrites the oldest entry with the other region.
    links = [
        (0x80000000 if c else BASE_PC) + 0x400 + 4 * i for i, c in enumerate(cached)
    ]
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    async def check(count: int, newest: int) -> None:
        assert _ras_state(dut) == (1, count, links[newest])
        assert int(dut.ras_tos.value) == (newest + 1) % depth
        assert int(dut.ras_top_is_cached.value) == cached[newest], newest
        if count > 1:
            assert int(dut.ras_below_cached_q.value) == cached[newest - 1], newest

    checkpoint = (0, 0, 0)
    for newest, link in enumerate(links):
        await _ex_ras_recovery(dut, checkpoint, push=link)
        count = min(newest + 1, depth)
        await check(count, newest)
        checkpoint = ((newest + 1) % depth, count, link)

    for newest in range(depth - 1, 0, -1):
        await _ex_ras_recovery(dut, checkpoint)
        await check(newest, newest)
        checkpoint = ((newest + 1) % depth, newest, links[newest])
    await _ex_ras_recovery(dut, checkpoint)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_f1_false_btb_call_restores_ras(dut: Any) -> None:
    """A false fast-BTB call on a non-control instruction restores RAS and resteers."""
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(
        dut, pc=BASE_PC, target=BRANCH_TARGET, taken=True, call=True, jump=True
    )
    await _redirect_fence(dut, BASE_PC)

    # F0 speculatively pushes BASE_PC+4 and steers to BRANCH_TARGET.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # F1 sees ADD_INSTR_A (not a control instruction): triggers false-BTB resteer & RAS restore!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False and s1["btb_predicted_taken"] is False
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8
    assert int(dut.o_fetch_redirect.value) == 1
    await _step(dut)
    assert _ras_state(dut)[:2] == (0, 0)


# -----------------------------------------------------------------------------
# Group C: Page-end fault priority, PMA faults, and faulted BTB suppression
# -----------------------------------------------------------------------------


@cocotb.test()
async def test_first_word_fault_wins_for_crossing_fetch_shapes(dut: Any) -> None:
    """At a page end, a first-word fault keeps its exact cause and fetch_fault_hi=0."""
    await _reset_dut(dut, boot_addr=BASE_PC)
    for compressed in (False, True):
        owner = (
            _word(lo=COMPRESSED_NOP, hi=COMPRESSED_NOP) if compressed else ADD_INSTR_A
        )
        for offset in (0, 2):
            pc = PAGE_END_WORD + offset
            for served_high in (0, 1):
                for page in (0, 1):
                    await _redirect_fence(dut, pc)
                    mem = _SimpleFetchMem(
                        {PAGE_END_WORD: owner, PAGE_END_WORD + 4: ADD_INSTR_B}
                    )
                    mem.faults[PAGE_END_WORD] = (1, page)
                    mem.faults[PAGE_END_WORD + 4] = (1, 1 - page)
                    await _launch_and_present(dut, mem, served_high=served_high)
                    s1 = _read_packet(dut, slot2=False)
                    s2 = _read_packet(dut, slot2=True)
                    assert s1["sel_nop"] is False
                    assert s1["program_counter"] == pc
                    assert s1["fetch_fault"] is True
                    assert s1["fetch_fault_page"] is bool(page)
                    assert s1["fetch_fault_hi"] is False
                    assert s1["btb_predicted_taken"] is False
                    assert s2["sel_nop"] is True


@cocotb.test()
async def test_buffered_first_word_fault_keeps_priority_at_page_end(dut: Any) -> None:
    """A queued straddling instruction at page end retains word-0 fault cause over clean live bus."""
    owner = _word(lo=COMPRESSED_J, hi=ADD_INSTR_A & 0xFFFF)
    await _reset_dut(dut, boot_addr=BASE_PC)
    for served_high in (0, 1):
        for page in (0, 1):
            await _redirect_fence(dut, PAGE_END_WORD)
            mem = _SimpleFetchMem(
                {PAGE_END_WORD: owner, PAGE_END_WORD + 4: ADD_INSTR_B}
            )
            mem.faults[PAGE_END_WORD] = (1, page)
            mem.faults[PAGE_END_WORD + 4] = (1, 1 - page)
            await _launch_and_present(dut, mem, served_high=served_high)

            # Cycle 1: slot 1 emits compressed parcel at 0x13FFC with word-0 fault cause.
            s1 = _read_packet(dut, slot2=False)
            assert s1["sel_nop"] is False
            assert s1["program_counter"] == PAGE_END_WORD
            assert s1["fetch_fault"] is True
            assert s1["fetch_fault_page"] is bool(page)
            assert s1["fetch_fault_hi"] is False
            assert _read_packet(dut, slot2=True)["sel_nop"] is True

            # Cycle 2: live bus is clean/invalid, queued straddling parcel at 0x13FFE drains
            # and MUST preserve word-0's fault cause with fetch_fault_hi=False!
            await _step(dut)
            _drive_window(
                dut,
                word0=ADD_INSTR_B,
                word1=ADD_INSTR_C,
                served_pc=0,
                valid=0,
                fault0=0,
                fault1=0,
            )
            await _settle()
            s1_next = _read_packet(dut, slot2=False)
            assert s1_next["sel_nop"] is False
            assert s1_next["program_counter"] == PAGE_END_WORD + 2
            assert s1_next["fetch_fault"] is True
            assert s1_next["fetch_fault_page"] is bool(page)
            assert s1_next["fetch_fault_hi"] is False


@cocotb.test()
async def test_faulting_fetch_suppresses_trained_btb_redirect(dut: Any) -> None:
    """Word-0, word-1, and spanning second-word faults suppress trained BTB & RAS ops."""
    target = BASE_PC + 0x200
    pc_s1 = BASE_PC + 0x20
    pc_s2 = pc_s1 + 4
    pc_span = BASE_PC + 0x46
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    for train_pc in (pc_s1, pc_s2):
        await _train_btb(dut, pc=train_pc, target=target, taken=True)
    await _train_btb(
        dut,
        pc=pc_span,
        target=target,
        taken=True,
        compressed=False,
        call=True,
        jump=True,
    )

    # 1. Word-0 fault suppresses slot-1 BTB and triggers false-BTB / fault veto.
    await _redirect_fence(dut, pc_s1)
    mem1 = _SimpleFetchMem({pc_s1: BRANCH_INSTR, pc_s2: BRANCH_INSTR})
    mem1.faults[pc_s1] = (1, 1)
    await _launch_and_present(dut, mem1)
    pkt1 = _read_packet(dut, slot2=False)
    assert pkt1["fetch_fault"] is True and pkt1["fetch_fault_page"] is True
    assert pkt1["btb_predicted_taken"] is False
    assert _read_packet(dut, slot2=True)["sel_nop"] is True

    # 2. Word-1 fault suppresses slot-2 BTB (slot 2 is deferred to slot 1 as a fault).
    await _redirect_fence(dut, pc_s1)
    mem2 = _SimpleFetchMem({pc_s1: ADD_INSTR_A, pc_s2: BRANCH_INSTR})
    mem2.faults[pc_s2] = (1, 1)
    await _launch_and_present(dut, mem2)
    assert _read_packet(dut, slot2=False)["program_counter"] == pc_s1
    assert _read_packet(dut, slot2=True)["sel_nop"] is True
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    pkt_def = _read_packet(dut, slot2=False)
    assert pkt_def["program_counter"] == pc_s2
    assert pkt_def["fetch_fault"] is True and pkt_def["btb_predicted_taken"] is False

    # 3. Spanning 32-bit call at pc_span (hw[3] of window pc_span - 6): second-word
    #    fault on span_tail sets fetch_fault_hi, clears btb_predicted_taken, and restores RAS.
    win0_pc = pc_span - 6  # 0x1040
    w0 = _word(lo=COMPRESSED_NOP, hi=COMPRESSED_NOP)
    w1 = _word(lo=COMPRESSED_NOP, hi=CALL_RA_INSTR & 0xFFFF)
    w2 = _word(lo=(CALL_RA_INSTR >> 16) & 0xFFFF, hi=COMPRESSED_NOP)
    mem3 = _SimpleFetchMem({win0_pc: w0, win0_pc + 4: w1, win0_pc + 8: w2})
    mem3.faults[win0_pc + 8] = (1, 1)
    await _redirect_fence(dut, win0_pc)

    # Launch win0_pc (spanning call at hw[3] steps sequentially to win0_pc + 8).
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem3.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == win0_pc + 8

    # Present win0_pc and launch span_tail (win0_pc + 8) which pushes RAS speculatively.
    mem3.present(dut, valid=1)
    await _settle()
    mem3.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == target

    # Drain compressed pair at win0_pc + 4 while span_tail arrives with fault0=1!
    mem3.present(dut, valid=1)
    await _settle()
    await _step(dut)

    # Next cycle: spanning call at pc_span drains with fetch_fault_hi=True, taken=False,
    # and RAS is restored back to empty!
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    pkt_span = _read_packet(dut, slot2=False)
    assert pkt_span["sel_nop"] is False and pkt_span["program_counter"] == pc_span
    assert pkt_span["fetch_fault"] is True and pkt_span["fetch_fault_hi"] is True
    assert pkt_span["fetch_fault_page"] is True
    assert pkt_span["btb_predicted_taken"] is False
    await _step(dut)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_slot2_fault_suppresses_trained_call_and_defers_to_slot1(
    dut: Any,
) -> None:
    """A faulting slot-2 trained call neither redirects nor pushes RAS and defers to slot 1."""
    pc_s1 = BASE_PC + 0x60
    pc_s2 = pc_s1 + 4
    target = BASE_PC + 0x260
    await _reset_dut(dut, boot_addr=pc_s1, enable_bp=True)
    await _train_btb(dut, pc=pc_s2, target=target, taken=True, call=True, jump=True)
    await _redirect_fence(dut, pc_s1)

    mem = _SimpleFetchMem({pc_s1: ADD_INSTR_A, pc_s2: CALL_RA_INSTR})
    mem.faults[pc_s2] = (1, 1)
    await _launch_and_present(dut, mem)

    # F1 sees word-1 fault on the predicted slot-2 call -> cancels BTB & restores RAS!
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc_s1
    assert s1["fetch_fault"] is False
    assert s2["sel_nop"] is True and s2["fetch_fault"] is False
    await _step(dut)
    assert int(dut.o_pc.value) == pc_s1 + 8  # resteered away from target!

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _settle()
    s1_next = _read_packet(dut, slot2=False)
    assert s1_next["program_counter"] == pc_s2
    assert s1_next["fetch_fault"] is True and s1_next["btb_predicted_taken"] is False
    await _step(dut)
    assert _ras_state(dut)[:2] == (0, 0)


@cocotb.test()
async def test_bare_pma_bad_fetch_asserts_fault_and_blocks_btb(dut: Any) -> None:
    """A Bare-mode fetch outside executable PMA asserts o_fetch_fault0, blocks BTB, and faults."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=UNMAPPED_BARE_PC, target=BRANCH_TARGET, taken=True)
    await _redirect_fence(dut, UNMAPPED_BARE_PC)

    assert int(dut.o_pc.value) == UNMAPPED_BARE_PC
    assert int(dut.o_fetch_pa_valid.value) == 1
    assert int(dut.o_fetch_fault0.value) == 1
    assert int(dut.o_fetch_fault0_page.value) == 0
    assert int(dut.f0_pred_en.value) == 0

    # Launch with real IMMU fault outputs fed back into the window.
    f0 = int(dut.o_fetch_fault0.value)
    f1 = int(dut.o_fetch_fault1.value)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    assert int(dut.o_pc.value) == UNMAPPED_BARE_PC + 8  # BTB blocked by PMA fault

    _drive_window(
        dut,
        word0=BRANCH_INSTR,
        word1=NOP_INSTR,
        served_pc=UNMAPPED_BARE_PC,
        valid=1,
        fault0=f0,
        fault1=f1,
    )
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    assert s1["sel_nop"] is False
    assert s1["program_counter"] == UNMAPPED_BARE_PC
    assert s1["fetch_fault"] is True
    assert s1["fetch_fault_page"] is False
    assert s1["btb_predicted_taken"] is False


@cocotb.test()
async def test_fetch_fault_with_arbitrary_metadata_preserves_fault_tags(
    dut: Any,
) -> None:
    """Faulting windows preserve fault tags and suppress prediction with arbitrary metadata."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=BRANCH_TARGET, taken=True)
    await _redirect_fence(dut, BASE_PC)

    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    mem.faults[BASE_PC] = (1, 0)
    mem.faults[BASE_PC + 4] = (1, 0)
    await _launch_and_present(dut, mem)
    dut.i_instr_pc_metadata.value = 0xFF
    dut.i_instr_pc_metadata_by_provider_parity.value = 0xFFFF
    dut.i_pc_pairability_by_provider_parity.value = 0xFF
    dut.i_slot2_start_valid_lo_by_provider_parity.value = 0xF
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["fetch_fault"] is True and s1["fetch_fault_page"] is False
    assert s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is True


# -----------------------------------------------------------------------------
# Group D: Provider retarget pulses (o_fetch_redirect / o_fetch_cached_retarget)
# -----------------------------------------------------------------------------


@cocotb.test()
async def test_trap_mret_fence_ex_and_pd_redirect_pulse_both_retargets(
    dut: Any,
) -> None:
    """Every architectural/EX/PD redirect pulses both provider retargets for 1 cycle."""
    await _reset_dut(dut, boot_addr=BASE_PC)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 1. Trap redirect
    _drive_trap_ctrl(dut, {"trap_taken": 1, "trap_target": TRAP_TARGET})
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_trap_ctrl(dut, {})
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == TRAP_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 0
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 2. MRET / SRET / DRET (xRET) redirect
    _drive_trap_ctrl(dut, {"mret_taken": 1, "trap_target": BASE_PC + 0x100})
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_trap_ctrl(dut, {})
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == BASE_PC + 0x100
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 1
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 2b. Simultaneous trap + mret keeps trap priority (not an xRET retarget)
    _drive_trap_ctrl(
        dut, {"trap_taken": 1, "mret_taken": 1, "trap_target": TRAP_TARGET}
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_trap_ctrl(dut, {})
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == TRAP_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 0
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 3. FENCE.I redirect
    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = FENCE_TARGET
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == FENCE_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 0
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 4. EX branch redirect
    _drive_from_ex(dut, {"branch_taken": 1, "branch_target_address": BRANCH_TARGET})
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})
    assert int(dut.o_pc.value) == BRANCH_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 0
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    # 5. Stalled PD redirect must NOT pulse; unstalled PD redirect MUST pulse.
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_target.value = PD_TARGET
    _drive_pipeline_ctrl(dut, {"stall": 1})
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0

    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _step(dut)
    dut.i_pd_redirect.value = 0
    assert int(dut.o_pc.value) == PD_TARGET
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_xret_retarget.value) == 0
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0


@cocotb.test()
async def test_normal_f0_btb_and_sequential_fetch_do_not_pulse_retarget(
    dut: Any,
) -> None:
    """Normal sequential fetch and valid F0 BTB steering keep provider retarget pulses low."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: ADD_INSTR_B,
            BASE_PC + 8: BRANCH_INSTR,
            BASE_PC + 12: NOP_INSTR,
            BRANCH_TARGET: ADD_INSTR_C,
            BRANCH_TARGET + 4: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC + 8, target=BRANCH_TARGET, taken=True)
    await _redirect_fence(dut, BASE_PC)

    # Sequential F0 launch at BASE_PC -> BASE_PC + 8: no retarget pulse.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0

    # Valid F0 BTB steer at BASE_PC + 8 -> BRANCH_TARGET: no retarget pulse.
    mem.present(dut, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0

    # Target arrives cleanly, still no retarget pulse.
    mem.present(dut, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0


# -----------------------------------------------------------------------------
# Group E: Additional restored front-end-independent & decoupled contracts
# -----------------------------------------------------------------------------


@cocotb.test()
async def test_fetch_invalid_bubbles_holds_pc_and_resumes_compressed_pair(
    dut: Any,
) -> None:
    """Invalid fetch cycles emit NOPs when empty, hold PC, and resume with a compressed pair."""
    w0 = _word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem({BASE_PC: w0, BASE_PC + 4: ADD_INSTR_A})
    await _reset_dut(dut, boot_addr=BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    for _ in range(3):
        await _step(dut)
        assert int(dut.o_pc.value) == BASE_PC
        assert _read_packet(dut, slot2=False)["sel_nop"] is True
        assert _read_packet(dut, slot2=True)["sel_nop"] is True

    mem.pending_pc = BASE_PC
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["sel_compressed"] is True and s1["raw_parcel"] == COMPRESSED_NOP
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 2
    assert s2["sel_compressed"] is True and s2["raw_parcel"] == COMPRESSED_ADDIW
    assert s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED


@cocotb.test()
async def test_redirect_during_backing_read_discards_stale_backing_reads(
    dut: Any,
) -> None:
    """Back-to-back redirects discard in-flight and held backing_btb reads."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    backing = dut.u_backing_btb

    # Wait for backing_btb's 512-set reset clear sweep to finish without triggering
    # tag-mismatch resteers, then run two clean cycles so held_valid_q populates.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    for _ in range(600):
        if (
            int(backing.sweep_active.value) == 0
            and int(backing.held_valid_q.value) == 1
        ):
            break
        await _step(dut)
    assert int(backing.held_valid_q.value) == 1

    for offset in (0x100, 0x200):
        _drive_from_ex(
            dut, {"branch_taken": 1, "branch_target_address": BASE_PC + offset}
        )
        _drive_pipeline_ctrl(dut, {"flush": 1})
        await _step(dut)
        assert int(dut.o_pc.value) == BASE_PC + offset

    assert int(backing.held_valid_q.value) == 0
    assert int(backing.request_valid_q.value) == 0
    _drive_from_ex(dut, {})
    _drive_pipeline_ctrl(dut, {})
    await _step(dut)
    assert int(backing.request_valid_q.value) == 1


@cocotb.test()
async def test_high_half_target_ignores_preceding_low_half_btb_entry(
    dut: Any,
) -> None:
    """Entering an aligned word at PC+2 ignores a trained fast-BTB entry at PC+0."""
    target_odd = BASE_PC + 2
    w0 = _word(lo=COMPRESSED_J, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem(
        {
            BASE_PC: w0,
            BASE_PC + 4: ADD_INSTR_A,
            BASE_PC + 8: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(dut, pc=BASE_PC, target=BRANCH_TARGET, taken=True, compressed=True)
    await _redirect_fence(dut, target_odd)

    # F0 at BASE_PC + 2 must NOT take the low-halfword BTB entry at BASE_PC + 0!
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8

    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == target_odd
    assert s1["raw_parcel"] == COMPRESSED_ADDIW
    assert s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_A


@cocotb.test()
async def test_flushed_interior_halfword_entry_delivers_native_unchanged(
    dut: Any,
) -> None:
    """A trained BTB entry inside a native 32-bit instruction is suppressed after flush."""
    # Native 32-bit ADD_INSTR_A at BASE_PC; stale BTB entry trained at BASE_PC + 2 (native).
    mem = _SimpleFetchMem(
        {BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B, BASE_PC + 8: ADD_INSTR_C}
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    await _train_btb(
        dut, pc=BASE_PC + 2, target=BRANCH_TARGET, taken=True, compressed=False
    )
    await _redirect_fence(dut, BASE_PC)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET  # speculative F0 hit

    # F1 detects interior halfword -> delivers ADD_INSTR_A & ADD_INSTR_B unchanged, resteers!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["effective_instr"] == ADD_INSTR_A and s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_B and s2["btb_predicted_taken"] is False
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8


@cocotb.test()
async def test_slot1_control_classification_and_indirect_taps(dut: Any) -> None:
    """o_slot1_has_control_flow and o_slot1_is_indirect classify every control opcode exactly."""
    cases = [
        (ADD_INSTR_A, False, False),
        (BRANCH_INSTR, True, False),
        (JAL_X0_INSTR, True, False),
        (CALL_RA_INSTR, True, False),
        (JALR_X0_X5_INSTR, True, True),
        (JALR_SWAP_RA_INSTR, True, True),
        (_word(lo=COMPRESSED_NOP, hi=COMPRESSED_NOP), False, False),
        (_word(lo=COMPRESSED_J, hi=COMPRESSED_NOP), True, False),
        (_word(lo=COMPRESSED_BEQZ, hi=COMPRESSED_NOP), True, False),
        (_word(lo=COMPRESSED_JR_X5, hi=COMPRESSED_NOP), True, True),
        (_word(lo=COMPRESSED_JALR_X5, hi=COMPRESSED_NOP), True, True),
        (_word(lo=COMPRESSED_JR_RA, hi=COMPRESSED_NOP), True, True),
    ]
    await _reset_dut(dut, boot_addr=BASE_PC)
    for idx, (word0, want_ctrl, want_ind) in enumerate(cases):
        pc = BASE_PC + 0x100 + 8 * idx
        await _redirect_fence(dut, pc)
        mem = _SimpleFetchMem({pc: word0, pc + 4: NOP_INSTR})
        await _launch_and_present(dut, mem)
        s1 = _read_packet(dut, slot2=False)
        assert s1["sel_nop"] is False and s1["program_counter"] == pc
        assert bool(int(dut.o_slot1_has_control_flow.value)) is want_ctrl, hex(word0)
        assert bool(int(dut.o_slot1_is_indirect.value)) is want_ind, hex(word0)
        if want_ctrl:
            branch = word0 == BRANCH_INSTR or (word0 & 0xFFFF) == COMPRESSED_BEQZ
            assert _read_packet(dut, slot2=True)["sel_nop"] is not branch, hex(word0)


@cocotb.test()
async def test_parcel_queue_wraparound_and_headroom_stress(dut: Any) -> None:
    """Streaming mixed 16b/32b/spanning windows across stalls wraps the queue with zero loss."""
    # Build a 12-window stream of compressed + native + spanning instructions.
    stream_instrs: list[tuple[int, int, bool]] = []
    halfwords: list[int] = []
    pc_cur = BASE_PC
    pattern = [
        (COMPRESSED_NOP, True),
        (ADD_INSTR_A, False),
        (COMPRESSED_ADDIW, True),
        (ADD_INSTR_B, False),
        (ADD_INSTR_C, False),
        (COMPRESSED_NOP, True),
        (ADD_INSTR_D, False),
        (COMPRESSED_ADDIW, True),
    ]
    for rep in range(4):
        for val, comp in pattern:
            stream_instrs.append((pc_cur, val, comp))
            if comp:
                halfwords.append(val & 0xFFFF)
                pc_cur += 2
            else:
                halfwords.append(val & 0xFFFF)
                halfwords.append((val >> 16) & 0xFFFF)
                pc_cur += 4
    while len(halfwords) % 4 != 0:
        halfwords.append(COMPRESSED_NOP)

    words: dict[int, int] = {}
    for w_idx in range(len(halfwords) // 2):
        words[BASE_PC + 4 * w_idx] = _word(
            lo=halfwords[2 * w_idx], hi=halfwords[2 * w_idx + 1]
        )
    mem = _SimpleFetchMem(words)
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Initial F0 launch.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    observed: list[tuple[int, int, bool]] = []
    saw_stop = False
    end_addr = BASE_PC + 4 * len(words)
    stall_schedule = [1, 1, 1, 1, 0, 0, 1, 1, 1, 0, 0, 0, 1, 1, 0, 0]
    for cyc in range(64):
        stall = stall_schedule[cyc] if cyc < len(stall_schedule) else 0
        _drive_pipeline_ctrl(dut, {"stall": stall})
        # Model a 1-cycle synchronous memory: present the previously launched
        # window if one is in flight, or stay valid=1 to allow new F0 launches.
        if mem.pending_pc is not None and mem.pending_pc < end_addr:
            mem.present(dut, valid=1)
        elif int(dut.o_pc.value) < end_addr:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        else:
            _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        if int(dut.u_parcel_queue.o_stop_fetch.value) == 1:
            saw_stop = True
        if not stall:
            for slot2 in (False, True):
                pkt = _read_packet(dut, slot2=slot2)
                if not pkt["sel_nop"]:
                    val = (
                        pkt["raw_parcel"]
                        if pkt["sel_compressed"]
                        else pkt["effective_instr"]
                    )
                    observed.append(
                        (pkt["program_counter"], val, pkt["sel_compressed"])
                    )
        if int(dut.f0_launch.value) == 1:
            mem.capture_request(dut)
        elif int(dut.f1_accept.value) == 1 or int(dut.f1_collapsed_accept.value) == 1:
            mem.pending_pc = None
        await _step(dut)
        if len(observed) >= len(stream_instrs):
            break

    assert saw_stop, "stress pattern must exercise parcel-queue stop_fetch headroom"
    assert observed[: len(stream_instrs)] == stream_instrs


@cocotb.test()
async def test_fetch_trap_hold_pauses_drain_and_resumes_without_loss(dut: Any) -> None:
    """Asserting i_fetch_trap_hold bubbles drain and pauses F0, then resumes buffered stream."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_NOP),
            BASE_PC + 4: _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_NOP),
            BASE_PC + 8: ADD_INSTR_A,
            BASE_PC + 12: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Launch window 0 and let slots 1+2 (BASE_PC, BASE_PC+2) drain while BASE_PC+4,+6 queue.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    mem.present(dut, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["program_counter"] == BASE_PC
    assert _read_packet(dut, slot2=True)["program_counter"] == BASE_PC + 2
    mem.capture_request(dut)
    await _step(dut)

    # Assert i_fetch_trap_hold for 3 cycles: drain bubbles, F0 holds o_pc, and
    # next-line prefetch (o_fetch_line_after_ok) is suppressed.
    held_pc = int(dut.o_pc.value)
    dut.i_fetch_trap_hold.value = 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    for _ in range(3):
        await _settle()
        assert _read_packet(dut, slot2=False)["sel_nop"] is True
        assert _read_packet(dut, slot2=True)["sel_nop"] is True
        assert int(dut.o_fetch_line_after_ok.value) == 0
        await _step(dut)
        assert int(dut.o_pc.value) == held_pc

    # Drop i_fetch_trap_hold: buffered BASE_PC+4 and BASE_PC+6 resume intact,
    # and next-line prefetch re-enables.
    dut.i_fetch_trap_hold.value = 0
    await _settle()
    assert int(dut.o_fetch_line_after_ok.value) == 1
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 4
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 6


@cocotb.test()
async def test_tage_and_ittage_cross_window_slot2_metadata(dut: Any) -> None:
    """When slot 2 crosses into the next window, drain selects meta1 for TAGE/ITTAGE."""
    # Window 0: [0]=C.NOP, [1]=C.NOP, [2]=C.NOP, [3]=C.ADDIW (leaves 1 parcel in queue!)
    # Window 1: [0..1]=BRANCH_INSTR (slot 2 paired with window 0's hw[3]!)
    w0 = _word(lo=COMPRESSED_NOP, hi=COMPRESSED_NOP)
    w1 = _word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem(
        {
            BASE_PC: w0,
            BASE_PC + 4: w1,
            BASE_PC + 8: BRANCH_INSTR,
            BASE_PC + 12: NOP_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    # Launch window 0 with hist=0x1111, then window 1 with hist=0x2222.
    dut.i_itt_hist.value = 0x1111
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # Window 0 arrives: emits hw[0], hw[1], leaving hw[2], hw[3] queued; launches window 1.
    dut.i_itt_hist.value = 0x2222
    mem.present(dut, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["program_counter"] == BASE_PC
    assert _read_packet(dut, slot2=True)["program_counter"] == BASE_PC + 2
    mem.capture_request(dut)
    await _step(dut)

    # Stall 1 cycle while window 1 pushes into the queue (so hw[2], hw[3] are in ring,
    # followed by window 1 parcels in ring).
    _drive_pipeline_ctrl(dut, {"stall": 1})
    mem.present(dut, valid=1)
    await _step(dut)

    # Release stall: pop hw[2] (BASE_PC+4) + hw[3] (BASE_PC+6) OR force single-slot pop:
    # Actually hw[2]=C.NOP pairs with hw[3]=C.ADDIW; instead test cross-window pairing by
    # shifting window 0 to [0]=C.NOP, [1..2]=ADD_INSTR_A, [3]=C.ADDIW!
    w0_cw = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1_cw = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=COMPRESSED_ADDIW)
    mem_cw = _SimpleFetchMem(
        {
            BASE_PC: w0_cw,
            BASE_PC + 4: w1_cw,
            BASE_PC + 8: BRANCH_INSTR,
            BASE_PC + 12: NOP_INSTR,
        }
    )
    _drive_pipeline_ctrl(dut, {"stall": 0})
    await _redirect_fence(dut, BASE_PC)

    dut.i_itt_hist.value = 0x1234
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem_cw.capture_request(dut)
    await _step(dut)

    # Window 0 arrives -> emits BASE_PC (C.NOP) + BASE_PC+2 (ADD_INSTR_A), leaving hw[3]
    # (C.ADDIW at BASE_PC+6) as the single remaining parcel of window 0!
    dut.i_itt_hist.value = 0x5678
    mem_cw.present(dut, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["program_counter"] == BASE_PC
    assert _read_packet(dut, slot2=True)["program_counter"] == BASE_PC + 2
    mem_cw.capture_request(dut)
    await _step(dut)

    # Window 1 arrives -> slot 1 = C.ADDIW (BASE_PC+6, window 0), slot 2 = BRANCH_INSTR
    # (BASE_PC+8, window 1)! s2_uses_meta1 MUST be 1 and o_tage_lookup_hist MUST carry 0x5678!
    mem_cw.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 6
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 8
    assert s2["is_cond_branch"] is True
    assert int(dut.s2_uses_meta1.value) == 1
    assert int(dut.o_tage_slot_valid.value) == 0b11
    assert int(dut.o_tage_lookup_hist.value) == 0x5678


@cocotb.test()
async def test_queued_transfer_pair_and_target_ownership(dut: Any) -> None:
    """Only a validated transfer may consume the first instruction at its target."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    # Two short instructions leave the prediction at the queue head when
    # its target arrives. Train different source words to avoid stale hits.
    for index, (transfer, offset, partner, pairs) in enumerate(
        (
            (BRANCH_INSTR, 0, ADD_INSTR_A, True),
            (COMPRESSED_BEQZ, 2, COMPRESSED_ADDIW, True),
            (JAL_X0_INSTR, 2, ADD_INSTR_B, True),
            (COMPRESSED_J, 0, ADD_INSTR_C, True),
            (RETURN_RA_INSTR, 0, ADD_INSTR_D, True),
            (COMPRESSED_JR_RA, 2, COMPRESSED_NOP, True),
            (CALL_RA_INSTR, 0, ADD_INSTR_A, False),
            (0x0010_8067, 0, ADD_INSTR_A, False),  # jalr x0, 1(ra)
            (0x8000_8067, 2, ADD_INSTR_C, False),  # jalr x0, -2048(ra)
            (0x0001_8067, 0, ADD_INSTR_B, False),  # jalr x0, 0(gp)
            (0x8102, 0, COMPRESSED_NOP, False),  # c.jr sp
            (BRANCH_INSTR, 0, JAL_X0_INSTR, False),
            (COMPRESSED_J, 0, 0x0005_0593, False),  # mv a1, a0
            (COMPRESSED_J, 0, 0x00A0_05B3, False),  # add a1, zero, a0
            (COMPRESSED_J, 0, 0x00A5_05B3, True),  # add a1, a0, a0
            (COMPRESSED_J, 0, 0x0405_0593, True),  # addi a1, a0, 64
            (COMPRESSED_J, 2, 0x0005_0593, True),  # mv split across words
            (BRANCH_INSTR, 2, 0x85AA, False),  # c.mv a1, a0
        )
    ):
        pc = BASE_PC + index * 16
        target = BRANCH_TARGET + offset
        compressed = transfer & 3 != 3
        await _train_btb(
            dut,
            pc=pc + 4,
            target=target,
            compressed=compressed,
            jump=transfer not in (BRANCH_INSTR, COMPRESSED_BEQZ),
            call=transfer == CALL_RA_INSTR,
            ret=transfer in (RETURN_RA_INSTR, COMPRESSED_JR_RA),
        )
        await _redirect_fence(dut, pc)
        target_data = (partner << (8 * offset)) | (
            ADD_INSTR_D << (8 * offset + (16 if partner & 3 != 3 else 32))
        )
        mem = _SimpleFetchMem(
            {
                pc: _word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW),
                pc + 4: transfer,
                BRANCH_TARGET: target_data & 0xFFFF_FFFF,
                BRANCH_TARGET + 4: (target_data >> 32) & 0xFFFF_FFFF,
            }
        )
        dut.i_itt_hist.value = 0x1234
        await _launch_and_present(dut, mem)
        _check_fetch_slots(dut, (pc, COMPRESSED_NOP), (pc + 2, COMPRESSED_ADDIW))
        assert int(dut.o_pc.value) == target, index
        dut.i_itt_hist.value = 0x5678
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, valid=1)
        await _settle()
        first = _read_packet(dut)
        assert first["btb_predicted_taken"] and first["btb_predicted_target"] == target
        assert int(dut.o_tage_lookup_hist.value) == 0x1234
        # IF retains the sequential input to PD's branch adders. The PD
        # register takes the full target from the first packet.
        sequential = pc + (6 if compressed else 8)
        expected = [(pc + 4, transfer)]
        if pairs:
            expected.append((sequential, partner))
        _check_fetch_slots(dut, *expected)
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, valid=1)
        await _settle()
        following = _read_packet(dut)
        assert not following["sel_nop"]
        size = 2 if partner & 3 != 3 else 4
        assert following["program_counter"] == target + (size if pairs else 0)


@cocotb.test()
async def test_trapping_target_does_not_restore_returned_link(dut: Any) -> None:
    """A trap on the second instruction must leave the outer return on top."""
    outer = BASE_PC
    inner = BASE_PC + 0x120
    epilogue = BASE_PC + 0x250
    resume = BASE_PC + 0x368
    faulting_load = 0x0000_3283  # ld t0, 0(x0)
    mem = _SimpleFetchMem(
        {
            outer: CALL_RA_INSTR,
            inner: CALL_RA_INSTR,
            inner + 4: faulting_load,
            epilogue: _word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW),
            epilogue + 4: RETURN_RA_INSTR,
            resume: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=outer, enable_bp=True)
    for pc, target in ((outer, inner), (inner, epilogue)):
        await _train_btb(dut, pc=pc, target=target, call=True, jump=True)
    for pc in (epilogue + 4, resume):
        await _train_btb(dut, pc=pc, target=FENCE_TARGET, ret=True, jump=True)
    await _redirect_fence(dut, outer)
    await _launch_and_present(dut, mem)
    for pc in (inner, epilogue, inner + 4):
        assert int(dut.o_pc.value) == pc
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, valid=1)
        await _settle()

    _check_fetch_slots(
        dut, (epilogue + 4, RETURN_RA_INSTR), (epilogue + 8, faulting_load)
    )
    first = _read_packet(dut)
    second = _read_packet(dut, slot2=True)
    assert first["btb_predicted_target"] == inner + 4
    assert first["ras_checkpoint_valid_count"] == 2
    assert first["ras_checkpoint_top"] == inner + 4
    assert second["ras_checkpoint_valid_count"] == 1
    assert second["ras_checkpoint_top"] == outer + 4
    await _step(dut)

    # Model the committed return followed by a fault on the load at ROB
    # head. Restore the target's saved checkpoint through the flush port.
    _drive_from_ex(
        dut,
        {
            "ras_misprediction": 1,
            "ras_restore_tos": second["ras_checkpoint_tos"],
            "ras_restore_valid_count": second["ras_checkpoint_valid_count"],
            "ras_restore_top": second["ras_checkpoint_top"],
        },
    )
    _drive_pipeline_ctrl(dut, {"flush": 1})
    dut.i_flush_all.value = 1
    _drive_trap_ctrl(dut, {"trap_taken": 1, "trap_target": TRAP_TARGET})
    await _step(dut)
    assert int(dut.o_pc.value) == TRAP_TARGET
    _drive_from_ex(dut, {})
    _drive_trap_ctrl(dut, {"mret_taken": 1, "trap_target": resume})
    await _step(dut)
    dut.i_flush_all.value = 0
    _drive_trap_ctrl(dut, {})
    _drive_pipeline_ctrl(dut, {})
    await _settle()
    assert int(dut.o_pc.value) == resume
    assert _ras_state(dut) == (1, 1, outer + 4)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == outer + 4
    assert _read_packet(dut)["btb_predicted_target"] == outer + 4


@cocotb.test()
async def test_branch_pair_cross_window_history(dut: Any) -> None:
    """A branch at +6 owns history even if its partner uses the next window."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    for branch in (COMPRESSED_BEQZ, BRANCH_INSTR):
        await _redirect_fence(dut, BASE_PC)
        native = branch == BRANCH_INSTR
        second = (branch >> 16) | (ADD_INSTR_B << 16) if native else ADD_INSTR_B
        mem = _SimpleFetchMem(
            {
                BASE_PC: _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF),
                BASE_PC + 4: _word(lo=ADD_INSTR_A >> 16, hi=branch & 0xFFFF),
                BASE_PC + 8: second & 0xFFFF_FFFF,
                BASE_PC + 12: second >> 32,
            }
        )
        dut.i_itt_hist.value = 0x1234
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        await _settle()
        mem.capture_request(dut)
        await _step(dut)
        dut.i_itt_hist.value = 0x5678
        mem.present(dut, valid=1)
        await _settle()
        _check_fetch_slots(dut, (BASE_PC, COMPRESSED_NOP), (BASE_PC + 2, ADD_INSTR_A))
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, valid=1)
        await _settle()
        _check_fetch_slots(
            dut, (BASE_PC + 6, branch), (BASE_PC + (10 if native else 8), ADD_INSTR_B)
        )
        assert int(dut.s2_uses_meta1.value)
        assert int(dut.o_tage_lookup_hist.value) == 0x1234


@cocotb.test()
async def test_pd_split_target_candidates_slot1_and_slot2(dut: Any) -> None:
    """Native and compressed PD split-target sums match exact PC + imm in both slots."""
    # beq x0, x0, +24 (imm=24 -> 0x00000C63); c.beqz x8, -8 (imm=-8 -> 0xDC65)
    beq_plus24 = 0x00000C63
    cbeqz_minus8 = 0xDC65
    # Place slot 1 at 0x1FF8 so slot 2 (0x1FFC) + 24 carries across bit 13 (PdTargetSplit=13)!
    pc_carry = 0x0000_1FF8
    mem = _SimpleFetchMem(
        {
            pc_carry: ADD_INSTR_A,
            pc_carry + 4: beq_plus24,
            BASE_PC: _word(lo=COMPRESSED_ADDIW, hi=cbeqz_minus8),
            BASE_PC + 4: NOP_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=pc_carry)
    await _launch_and_present(dut, mem)
    s2 = _read_packet(dut, slot2=True)
    assert s2["sel_nop"] is False and s2["program_counter"] == pc_carry + 4
    assert s2["is_cond_branch"] is True
    # Reconstruct full native target from split low + high_select:
    # high_select = {sign, carry}; upper = pc[XLEN-1:13] + (carry - sign).
    split = 13
    mask = (1 << split) - 1
    s2_pc = s2["program_counter"]
    hi_sel = s2["pd_target_native_high_select"]
    sign = (hi_sel >> 1) & 1
    carry = hi_sel & 1
    rebuilt_nat = (((s2_pc >> split) + carry - sign) << split) | (
        s2["pd_target_native_low"] & mask
    )
    assert rebuilt_nat == s2_pc + 24

    # Compressed negative branch in slot 2 at BASE_PC + 2 with offset -8.
    await _redirect_fence(dut, BASE_PC)
    await _launch_and_present(dut, mem)
    s2_c = _read_packet(dut, slot2=True)
    assert s2_c["sel_nop"] is False and s2_c["program_counter"] == BASE_PC + 2
    assert s2_c["sel_compressed"] is True and s2_c["is_cond_branch"] is True
    hi_sel_c = s2_c["pd_target_compressed_high_select"]
    sign_c = (hi_sel_c >> 1) & 1
    carry_c = hi_sel_c & 1
    rebuilt_cmp = (((s2_c["program_counter"] >> split) + carry_c - sign_c) << split) | (
        s2_c["pd_target_compressed_low"] & mask
    )
    assert rebuilt_cmp == s2_c["program_counter"] - 8


@cocotb.test()
async def test_bimodal_dir_predictor_updates_and_exposes_bp_dir_taken(
    dut: Any,
) -> None:
    """Direction-predictor updates propagate to o_from_if_to_pd.bp_dir_taken and bp_dir_idx."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    idx_mask = (1 << len(dut.i_dir_update_idx)) - 1
    dir_idx = (BASE_PC >> 1) & idx_mask

    # Saturate taken (4 updates) and verify bp_dir_taken=True on emitted slot 1.
    for _ in range(4):
        dut.i_dir_update_valid.value = 1
        dut.i_dir_update_idx.value = dir_idx
        dut.i_dir_update_taken.value = 1
        await _step(dut)
    dut.i_dir_update_valid.value = 0

    mem = _SimpleFetchMem({BASE_PC: BRANCH_INSTR, BASE_PC + 4: NOP_INSTR})
    await _redirect_fence(dut, BASE_PC)
    await _launch_and_present(dut, mem)
    s1 = _read_packet(dut, slot2=False)
    assert s1["program_counter"] == BASE_PC
    assert s1["bp_dir_idx"] == dir_idx
    assert s1["bp_dir_taken"] is True

    # Saturate not-taken (4 updates) and verify bp_dir_taken=False.
    for _ in range(4):
        dut.i_dir_update_valid.value = 1
        dut.i_dir_update_idx.value = dir_idx
        dut.i_dir_update_taken.value = 0
        await _step(dut)
    dut.i_dir_update_valid.value = 0

    await _redirect_fence(dut, BASE_PC)
    await _launch_and_present(dut, mem)
    s1_nt = _read_packet(dut, slot2=False)
    assert s1_nt["program_counter"] == BASE_PC
    assert s1_nt["bp_dir_taken"] is False


@cocotb.test()
async def test_slot2_bimodal_bit_comes_from_its_own_halfword(dut: Any) -> None:
    """Slot 2 carries the bimodal bit of its own PC, and only with SLOT2_BIMODAL set.

    The three other halfwords of the window are trained the other way. The pair
    is read while it bypasses the empty queue under a stall, and from the queue.
    """
    fallback = bool(int(dut.SLOT2_BIMODAL.value))
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    idx_mask = (1 << len(dut.i_dir_update_idx)) - 1
    for compressed, branch, taken in product(
        (False, True), (BRANCH_INSTR, COMPRESSED_BEQZ), (True, False)
    ):
        first = COMPRESSED_NOP if compressed else ADD_INSTR_A
        slot2_pc = BASE_PC + (2 if compressed else 4)
        parcels = [first & 0xFFFF] if compressed else [first & 0xFFFF, first >> 16]
        parcels.append(branch & 0xFFFF)
        if branch == BRANCH_INSTR:
            parcels.append(branch >> 16)
        parcels += [COMPRESSED_NOP] * (4 - len(parcels))
        mem = _SimpleFetchMem(
            {
                BASE_PC: _word(lo=parcels[0], hi=parcels[1]),
                BASE_PC + 4: _word(lo=parcels[2], hi=parcels[3]),
            }
        )
        _drive_window(dut, word0=NOP_INSTR, valid=0)
        dut.i_dir_update_valid.value = 1
        for pc in range(BASE_PC, BASE_PC + 8, 2):
            dut.i_dir_update_idx.value = (pc >> 1) & idx_mask
            dut.i_dir_update_taken.value = taken == (pc == slot2_pc)
            for _ in range(4):
                await _step(dut)
        dut.i_dir_update_valid.value = 0

        await _redirect_fence(dut, BASE_PC)
        await _launch_and_present(dut, mem)
        _drive_pipeline_ctrl(dut, {"stall": 1})
        for queued in (False, True):
            await _settle()
            label = (compressed, branch, taken, queued)
            assert bool(dut.f1_push_valid.value) != queued, label
            _check_fetch_slots(dut, (BASE_PC, first), (slot2_pc, branch))
            slot1 = _read_packet(dut)
            slot2 = _read_packet(dut, slot2=True)
            assert slot2["is_cond_branch"], label
            assert slot2["bp_dir_idx"] == (slot2_pc >> 1) & idx_mask, label
            assert slot2["bp_dir_taken"] == (fallback and taken), label
            assert slot1["bp_dir_taken"] != taken, label
            assert int(dut.o_tage_base_taken.value) == (
                int(not taken) | (int(fallback and taken) << 1)
            ), label
            await _step(dut)
            _drive_window(dut, word0=ADD_INSTR_A, valid=0)


@cocotb.test()
@cocotb.parametrize(paired=(False, True))
async def test_queued_direction_across_stall_release_and_flush(
    dut: Any, paired: bool
) -> None:
    """A stalled branch keeps its launch prediction with either drain length."""
    await _reset_dut(dut, enable_bp=True)
    pc = 0x17F6  # Upper parcel of an odd word, with the branch spanning words.
    alias = pc + 0x800
    index = (pc >> 1) & 0x3FF
    # Only direction is trained. IF offers the sequential ADDIW for either
    # prediction, but a second control instruction must wait for slot 1.
    successor = COMPRESSED_ADDIW if paired else COMPRESSED_J

    def present_branch(site: int) -> None:
        _drive_window(
            dut,
            word0=_word(lo=COMPRESSED_NOP, hi=BRANCH_INSTR),
            word1=_word(lo=BRANCH_INSTR >> 16, hi=successor),
            served_pc=site,
        )

    def check_head(site: int, prediction: bool, *, stalled: bool) -> None:
        if paired:
            _check_fetch_slots(dut, (site, BRANCH_INSTR), (site + 4, successor))
        else:
            _check_fetch_slots(dut, (site, BRANCH_INSTR))
        packet = _read_packet(dut)
        assert packet["bp_dir_idx"] == index
        assert packet["bp_dir_taken"] is prediction
        assert int(dut.q_pop_count.value) == (0 if stalled else 2 + int(paired))

    for taken in (True, False):
        for discard in (False, True):
            _drive_window(dut, word0=NOP_INSTR, valid=0)
            dut.i_dir_update_idx.value = index
            dut.i_dir_update_valid.value = 1
            dut.i_dir_update_taken.value = taken
            for _ in range(3):
                await _step(dut)
            # Start one update from the threshold. The second opposing
            # update coincides with F0, so only the next lookup sees it.
            dut.i_dir_update_taken.value = not taken
            await _step(dut)
            dut.i_dir_update_valid.value = 0
            await _redirect_fence(dut, pc)
            dut.i_dir_update_valid.value = 1
            await _launch_empty_fetch(dut, pc)
            dut.i_dir_update_valid.value = 0
            _drive_pipeline_ctrl(dut, {"stall": 1})
            present_branch(pc)
            await _settle()
            assert dut.f1_accept.value and dut.f1_push_valid.value
            check_head(pc, taken, stalled=True)
            await _step(dut)

            _drive_window(dut, word0=ADD_INSTR_A, valid=0)
            await _settle()
            assert not dut.f1_push_valid.value
            check_head(pc, taken, stalled=True)
            await _step(dut)
            if not discard:
                _drive_pipeline_ctrl(dut, {})
                await _settle()
                check_head(pc, taken, stalled=False)
                await _step(dut)
                if paired:
                    _check_fetch_slots(dut)
                else:
                    _check_fetch_slots(dut, (pc + 4, successor))

            # Flush the held bundle or any remaining younger parcel.
            _drive_pipeline_ctrl(dut, {"stall": discard, "flush": True})
            dut.i_fence_i_flush.value = 1
            dut.i_fence_i_target.value = alias
            await _settle()
            _check_fetch_slots(dut)
            await _step(dut)
            assert not dut.q_count_ge.value
            _drive_pipeline_ctrl(dut, {})
            dut.i_fence_i_flush.value = 0
            await _launch_empty_fetch(dut, alias)
            present_branch(alias)
            await _settle()
            assert dut.f1_accept.value
            check_head(alias, not taken, stalled=False)
            await _step(dut)


@cocotb.test()
async def test_backing_btb_refresh_preserves_trained_jump_entry(dut: Any) -> None:
    """i_pd_backing_refresh updates replacement without clobbering a trained jump entry."""
    mem = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: CALL_RA_INSTR})
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    for _ in range(520):
        await _step(dut)

    await _train_btb(
        dut,
        pc=BASE_PC + 4,
        target=BRANCH_TARGET,
        taken=True,
        call=True,
        jump=True,
        repeats=1,
    )
    for _ in range(4):
        await _step(dut)

    # Pulse i_pd_backing_refresh for BASE_PC + 4, then evict the fast-BTB entry.
    dut.i_pd_backing_refresh.value = 1
    dut.i_pd_backing_refresh_pc.value = BASE_PC + 4
    await _step(dut)
    dut.i_pd_backing_refresh.value = 0
    await _evict_from_fast_btb(dut, BASE_PC + 4)
    for _ in range(4):
        await _step(dut)

    await _redirect_fence(dut, BASE_PC)
    assert int(dut.u_fetch_btb_2w.o_w1_hit.value) == 0
    await _launch_and_present(dut, mem)
    assert (int(dut.o_backing_hit.value) >> 1) & 1 == 1
    backing_tgt = int(dut.o_backing_target.value)
    tgt_bits = len(dut.o_backing_target) // 2
    s2_tgt = ((backing_tgt >> tgt_bits) & ((1 << tgt_bits) - 1)) << 1
    assert s2_tgt == BRANCH_TARGET


def _backing_sets(dut: Any) -> int:
    """Return the backing BTB's set count, one clearing cycle per set."""
    return 1 << len(dut.u_backing_btb.sweep_index)


async def _finish_backing_clear(dut: Any) -> int:
    """Step to the first cycle after the clearing walk and count its cycles."""
    cycles = 0
    while int(dut.u_backing_btb.sweep_active.value):
        cycles += 1
        assert cycles < 2 * _backing_sets(dut), "the clearing walk did not end"
        await _step(dut)
    return cycles


async def _reset_with_backing_btb(dut: Any) -> None:
    """Reset with prediction enabled and wait out the backing BTB's clear."""
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
    assert await _finish_backing_clear(dut) == _backing_sets(dut)


async def _invalidate_btbs(dut: Any, target: int = BASE_PC) -> None:
    """Invalidate both BTBs in a flush cycle, as FENCE.I does."""
    dut.i_btb_invalidate.value = 1
    await _redirect_fence(dut, target)
    dut.i_btb_invalidate.value = 0


async def _train_backing(
    dut: Any,
    pcs: list[int],
    *,
    target: int = BRANCH_TARGET,
    compressed: bool = False,
    ret: bool = False,
) -> None:
    """Train jumps in order, then leave them in the backing BTB only."""
    for pc in pcs:
        await _train_btb(
            dut,
            pc=pc,
            target=target,
            compressed=compressed,
            ret=ret,
            jump=True,
            repeats=1,
        )
    for pc in pcs:
        await _evict_from_fast_btb(dut, pc)
    # The last jump's update is past the backing BTB's three training stages.
    for _ in range(2):
        await _step(dut)


async def _backing_targets(dut: Any, pcs: list[int]) -> list[int | None]:
    """Fetch each PC and return its packet's backing-BTB target, None for a miss.

    Every fetch must miss in the fast BTB.
    """
    targets: list[int | None] = []
    target_bits = len(dut.o_backing_target) // 2
    for pc in pcs:
        await _redirect_fence(dut, pc)
        assert int(dut.u_fetch_btb_2w.o_w0_hit.value) == 0, hex(pc)
        await _launch_and_present(dut, _SimpleFetchMem({pc: JAL_INSTR}))
        packet = _read_packet(dut)
        assert not packet["sel_nop"] and packet["program_counter"] == pc
        target = (int(dut.o_backing_target.value) & ((1 << target_bits) - 1)) << 1
        targets.append(target if int(dut.o_backing_hit.value) & 1 else None)
    _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
    return targets


@cocotb.test()
async def test_btb_invalidate_clears_every_backing_btb_set(dut: Any) -> None:
    """One invalidation empties every backing-BTB set, and jumps train again."""
    await _reset_with_backing_btb(dut)
    backing = dut.u_backing_btb
    pcs = [BASE_PC + 4 * index for index in range(_backing_sets(dut))]
    await _train_backing(dut, pcs)
    assert await _backing_targets(dut, pcs) == [BRANCH_TARGET] * len(pcs)

    # Hold fetch in the last set to be cleared, which is then read every cycle.
    await _redirect_fence(dut, pcs[-1])
    for _ in range(4):
        await _step(dut)
        assert int(dut.o_pc.value) == pcs[-1]
        assert int(backing.o_win_hit.value) & 1

    # Offer a jump in each of the three cycles before the invalidation, so that
    # one is in each training stage, and another from the invalidation on.
    late = [pcs[-1] + 0x800, BASE_PC + 0x800, BASE_PC + 0x810, BASE_PC + 0x820]
    for pc in late:
        _drive_from_ex(
            dut,
            {
                "btb_update": 1,
                "btb_update_pc": pc,
                "btb_update_target": BRANCH_TARGET,
                "btb_update_taken": 1,
                "btb_update_jump": 1,
            },
        )
        if pc != late[-1]:
            await _step(dut)
    await _invalidate_btbs(dut, pcs[-1])
    walk = 0
    while int(backing.sweep_active.value):
        assert int(dut.o_pc.value) == pcs[-1]
        assert int(backing.o_win_hit.value) == 0, walk
        walk += 1
        await _step(dut)
    # The held invalidation keeps the walk at the first set for three cycles.
    assert walk == 3 + _backing_sets(dut)

    await _evict_from_fast_btb(dut, late[-1])
    assert await _backing_targets(dut, pcs + late) == [None] * len(pcs + late)
    await _train_backing(dut, pcs)
    assert await _backing_targets(dut, pcs) == [BRANCH_TARGET] * len(pcs)


# The backing BTB fields that IF gives PD: one lane for each slot, and in the
# last two one lane for each size of slot 1.
BACKING_FIELDS = (
    "o_backing_hit",
    "o_backing_compressed",
    "o_backing_return",
    "o_backing_target",
    "o_backing_slot2_return_by_size",
    "o_backing_slot2_target_by_size",
)
# Each lane's fields for an entry of _train_backing_pair, and after a clear.
BACKING_TRAINED = [1, 1, 1, BRANCH_TARGET >> 1, 1, BRANCH_TARGET >> 1]
BACKING_CLEARED = [0] * len(BACKING_FIELDS)


def _backing_fields(dut: Any, lane: int) -> list[int]:
    """Return one lane of every backing BTB field that IF gives PD."""
    values = []
    for name in BACKING_FIELDS:
        signal = getattr(dut, name)
        width = len(signal) // 2
        values.append((int(signal.value) >> (lane * width)) & ((1 << width) - 1))
    return values


async def _train_backing_pair(dut: Any) -> tuple[int, int]:
    """Train compressed returns that set every backing field of a pair.

    The pair's words are in the last two sets to be cleared. The entry in the
    first word's upper half is slot 2's when slot 1 is compressed.
    """
    second = BASE_PC + 4 * (_backing_sets(dut) - 1)
    first = second - 4
    await _train_backing(dut, [first, first + 2, second], compressed=True, ret=True)
    return first, second


@cocotb.test()
@cocotb.parametrize(debug_mode=[0, 1])
async def test_backing_btb_clear_hides_uncleared_entries(
    dut: Any, debug_mode: int
) -> None:
    """During the clear IF passes PD no field of an old entry.

    PD reads the return type and target of a jump that misses for its
    direction-history bit. Entry to Debug Mode clears the table too.
    """
    await _reset_with_backing_btb(dut)
    first, second = await _train_backing_pair(dut)

    async def fetch_pair() -> list[list[int]]:
        await _redirect_fence(dut, first)
        mem = _SimpleFetchMem({first: ADD_INSTR_A, second: JAL_INSTR})
        await _launch_and_present(dut, mem)
        _check_fetch_slots(dut, (first, ADD_INSTR_A), (second, JAL_INSTR))
        return [_backing_fields(dut, lane) for lane in range(2)]

    assert await fetch_pair() == [BACKING_TRAINED] * 2
    dut.i_debug_mode.value = debug_mode
    await _invalidate_btbs(dut, first)
    pairs = 0
    while int(dut.u_backing_btb.sweep_active.value):
        assert await fetch_pair() == [BACKING_CLEARED] * 2, pairs
        pairs += 1
    assert pairs > 100
    assert await fetch_pair() == [BACKING_CLEARED] * 2


@cocotb.test()
@cocotb.parametrize(queued=[False, True], collapsed=[False, True])
async def test_btb_invalidate_drops_waiting_backing_response(
    dut: Any, queued: bool, collapsed: bool
) -> None:
    """A response read before an invalidation reaches no packet after it.

    The response waits in F1 for its window or, queued, in the parcel queue
    behind an older jump. The next fetch then waits for its own window, either
    launched or, collapsed, still at F0 because the provider was not valid.
    """
    await _reset_with_backing_btb(dut)
    first, second = await _train_backing_pair(dut)
    older = JAL_INSTR if queued else ADD_INSTR_A

    async def look_up(launch: bool) -> None:
        """Look up first, whose window then stays away for three cycles."""
        _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=launch)
        await _settle()
        assert int(dut.f0_launch.value) == launch
        await _step(dut)
        _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        for _ in range(3):
            assert int(dut.f1_req_valid_q.value) == launch
            assert int(dut.collapsed_armed_q.value) == (not launch)
            _check_fetch_slots(dut)
            await _step(dut)

    async def present(expected: list[int]) -> None:
        """Present the window and check the fields of each instruction."""
        _drive_window(dut, word0=older, word1=JAL_INSTR, served_pc=first)
        await _settle()
        if not queued:
            _check_fetch_slots(dut, (first, older), (second, JAL_INSTR))
            assert [_backing_fields(dut, lane) for lane in range(2)] == [expected] * 2
            return
        # The first jump leaves alone. The queue keeps the second's response.
        _check_fetch_slots(dut, (first, older))
        assert _backing_fields(dut, 0) == expected
        await _step(dut)
        _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        _check_fetch_slots(dut, (second, JAL_INSTR))
        assert _backing_fields(dut, 0)[:4] == expected[:4]

    # Without an invalidation the waiting response carries the old entries.
    await _redirect_fence(dut, first)
    await look_up(True)
    await present(BACKING_TRAINED)
    if not queued:
        await _redirect_fence(dut, first)
        await look_up(True)
    await _invalidate_btbs(dut, first)
    _check_fetch_slots(dut)
    await look_up(not collapsed)
    await present(BACKING_CLEARED)
    assert int(dut.u_backing_btb.sweep_active.value)


@cocotb.test()
async def test_btb_invalidate_restarts_backing_btb_clear(dut: Any) -> None:
    """An invalidation during the walk, or in its last cycle, starts a full one."""
    await _reset_with_backing_btb(dut)
    backing = dut.u_backing_btb
    last = _backing_sets(dut) - 1
    pcs = [BASE_PC, BASE_PC + 4 * (last // 2), BASE_PC + 4 * last]
    for restart in (0, last // 2, last):
        await _train_backing(dut, pcs)
        assert await _backing_targets(dut, pcs) == [BRANCH_TARGET] * 3, restart
        await _invalidate_btbs(dut)
        for _ in range(3):
            assert int(backing.sweep_index.value) == 0
            await _step(dut)
        while int(backing.sweep_index.value) != restart:
            await _step(dut)
        assert int(backing.sweep_active.value)
        await _invalidate_btbs(dut)
        assert await _finish_backing_clear(dut) == 3 + _backing_sets(dut), restart
        assert await _backing_targets(dut, pcs) == [None] * 3, restart


@cocotb.test()
async def test_flush_without_btb_invalidate_keeps_backing_btb(dut: Any) -> None:
    """A FENCE-class flush alone, as an mstatus SUM or MXR write makes, clears nothing."""
    await _reset_with_backing_btb(dut)
    pcs = [BASE_PC, BASE_PC + 4 * (_backing_sets(dut) - 1)]
    await _train_backing(dut, pcs)
    for _ in range(3):
        await _redirect_fence(dut, BRANCH_TARGET)
        for _ in range(6):
            assert int(dut.u_backing_btb.sweep_active.value) == 0
            await _step(dut)
        assert await _backing_targets(dut, pcs) == [BRANCH_TARGET] * 2


@cocotb.test()
async def test_debug_mode_does_not_train_backing_btb(dut: Any) -> None:
    """In Debug Mode a jump's update allocates nothing and changes no entry."""
    await _reset_with_backing_btb(dut)
    known, unknown = BASE_PC + 8, BASE_PC + 0x20
    await _train_backing(dut, [known])
    dut.i_debug_mode.value = 1
    await _train_backing(dut, [known, unknown], target=PD_TARGET)
    dut.i_debug_mode.value = 0
    assert await _backing_targets(dut, [known, unknown]) == [BRANCH_TARGET, None]
    # Outside Debug Mode both updates take effect.
    await _train_backing(dut, [known, unknown], target=PD_TARGET)
    assert await _backing_targets(dut, [known, unknown]) == [PD_TARGET, PD_TARGET]


@cocotb.test()
@cocotb.parametrize(
    # Debug Mode in the cycle PD requests the refresh and in the next one, when
    # the registered request reaches the backing BTB.
    debug_mode=[(0, 0), (0, 1), (1, 0), (1, 1)],
)
async def test_debug_mode_does_not_refresh_backing_btb(
    dut: Any, debug_mode: tuple[int, int]
) -> None:
    """A refresh requested in Debug Mode, or just before it, is dropped."""
    await _reset_with_backing_btb(dut)
    # Three jumps in one set of two ways. The third replaces the first, unless
    # a refresh of the first made the second one the replacement victim.
    stride = 4 * _backing_sets(dut)
    first, second, third = (BASE_PC + 8 + way * stride for way in range(3))
    await _train_backing(dut, [first, second])

    dut.i_pd_backing_refresh.value = 1
    dut.i_pd_backing_refresh_pc.value = first
    dut.i_debug_mode.value = debug_mode[0]
    await _step(dut)
    dut.i_pd_backing_refresh.value = 0
    dut.i_debug_mode.value = debug_mode[1]
    await _step(dut)
    dut.i_debug_mode.value = 0
    for _ in range(4):
        await _step(dut)

    await _train_backing(dut, [third])
    victim = second if debug_mode == (0, 0) else first
    pcs = [first, second, third]
    assert await _backing_targets(dut, pcs) == [
        None if pc == victim else BRANCH_TARGET for pc in pcs
    ]


@cocotb.test()
async def test_branch_fallthrough_candidates(dut: Any) -> None:
    """IF offers complete sequential pairs and leaves a second control in the queue."""
    await _reset_dut(dut, boot_addr=BASE_PC)
    for branch in (BRANCH_INSTR, COMPRESSED_BEQZ, 0xE001):
        size = 4 if branch == BRANCH_INSTR else 2
        for second in (
            COMPRESSED_ADDIW,
            ADD_INSTR_B,
            0x0000_3503,
            0x00A0_3023,
            BRANCH_INSTR,
            COMPRESSED_BEQZ,
            COMPRESSED_J,
            COMPRESSED_JALR_RA,
            0x0080_006F,
            0x0000_8067,
            0x3000_2573,
            0x0000_000F,
            0x0000_302F,
            0x0000_0057,
            0x0000_0007,
        ):
            await _redirect_fence(dut, BASE_PC)
            bits = branch | (second << (8 * size))
            mem = _SimpleFetchMem(
                {BASE_PC: bits & 0xFFFF_FFFF, BASE_PC + 4: bits >> 32}
            )
            await _launch_and_present(dut, mem)
            first = (BASE_PC, branch)
            successor = (BASE_PC + size, second)
            if second in (COMPRESSED_ADDIW, ADD_INSTR_B, 0x0000_3503, 0x00A0_3023):
                _check_fetch_slots(dut, first, successor)
            else:
                _check_fetch_slots(dut, first)
                await _step(dut)
                packet = _read_packet(dut)
                assert (
                    not packet["sel_nop"] and packet["program_counter"] == successor[0]
                )
                assert packet["raw_parcel"] == second & 0xFFFF


@cocotb.test()
async def test_width_funnel_events_report_deliver_and_kills(dut: Any) -> None:
    """Registered o_width_events accurately counts 2-wide delivery and slot-2 kill causes."""
    await _reset_dut(dut, boot_addr=BASE_PC)

    # 1. Two-wide native pair -> deliver1=1, deliver2=1.
    mem1 = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    await _launch_and_present(dut, mem1)
    await _step(dut)
    ev1 = int(dut.o_width_events.value)
    assert ev1 != 0  # deliver1 & deliver2 asserted
    assert int(dut.width_events_q.value) == ev1
    # Check fields via registered width_events_q bit positions:
    # struct packed order (MSB..LSB): deliver1, deliver2, kill_s1_native_ctrl,
    # kill_s1_native_serialize, kill_slot1_ctrl, kill_class, kill_window_limit,
    # kill_transient, slot2_pred_taken.
    assert (ev1 >> 8) & 1 == 1  # deliver1
    assert (ev1 >> 7) & 1 == 1  # deliver2

    # 2. Two branches cannot share a bundle.
    await _redirect_fence(dut, BASE_PC)
    mem2 = _SimpleFetchMem({BASE_PC: BRANCH_INSTR, BASE_PC + 4: BRANCH_INSTR})
    await _launch_and_present(dut, mem2)
    await _step(dut)
    ev2 = int(dut.o_width_events.value)
    assert (ev2 >> 8) & 1 == 1  # deliver1
    assert (ev2 >> 7) & 1 == 0  # deliver2
    assert (ev2 >> 6) & 1 == 1  # kill_s1_native_ctrl

    # 3. Compressed control in slot 1 -> deliver1=1, deliver2=0, kill_slot1_ctrl=1.
    await _redirect_fence(dut, BASE_PC)
    mem3 = _SimpleFetchMem(
        {BASE_PC: _word(lo=COMPRESSED_J, hi=COMPRESSED_NOP), BASE_PC + 4: NOP_INSTR}
    )
    await _launch_and_present(dut, mem3)
    await _step(dut)
    ev3 = int(dut.o_width_events.value)
    assert (ev3 >> 8) & 1 == 1  # deliver1
    assert (ev3 >> 7) & 1 == 0  # deliver2
    assert (ev3 >> 4) & 1 == 1  # kill_slot1_ctrl

    # 4. Fault in word 0 -> deliver1=1, deliver2=0, kill_transient=1.
    await _redirect_fence(dut, BASE_PC)
    mem4 = _SimpleFetchMem({BASE_PC: ADD_INSTR_A, BASE_PC + 4: ADD_INSTR_B})
    mem4.faults[BASE_PC] = (1, 1)
    await _launch_and_present(dut, mem4)
    await _step(dut)
    ev4 = int(dut.o_width_events.value)
    assert (ev4 >> 8) & 1 == 1  # deliver1
    assert (ev4 >> 7) & 1 == 0  # deliver2
    assert (ev4 >> 1) & 1 == 1  # kill_transient


@cocotb.test()
async def test_odd_halfword_redirect_spanning_into_next_window(dut: Any) -> None:
    """Redirecting to PC+2 with a spanning 32-bit instruction at hw[3] assembles cleanly."""
    # Window 0 (start at BASE_PC + 2): hw[1..2]=ADD_INSTR_A, hw[3]=ADD_INSTR_B[15:0]
    # Window 1 (BASE_PC + 8): hw[0]=ADD_INSTR_B[31:16], hw[1]=COMPRESSED_ADDIW
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=ADD_INSTR_B & 0xFFFF)
    w2 = _word(lo=(ADD_INSTR_B >> 16) & 0xFFFF, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem(
        {BASE_PC: w0, BASE_PC + 4: w1, BASE_PC + 8: w2, BASE_PC + 12: NOP_INSTR}
    )
    await _reset_dut(dut, boot_addr=BASE_PC)
    await _redirect_fence(dut, BASE_PC + 2)
    assert int(dut.o_pc.value) == BASE_PC + 2

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8

    # Cycle 1: emits ADD_INSTR_A at BASE_PC+2, leaves hw[3] (ADD_INSTR_B[15:0]) queued.
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 2
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is True
    mem.capture_request(dut)
    await _step(dut)

    # Cycle 2: window 1 arrives -> partial bypass stitches ADD_INSTR_B at BASE_PC+6 and
    # pairs COMPRESSED_ADDIW at BASE_PC+10!
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 6
    assert s1["effective_instr"] == ADD_INSTR_B
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 10
    assert s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED


@cocotb.test()
async def test_tag_resteer_preserves_carry_hi_for_spanning_instruction(
    dut: Any,
) -> None:
    """A tag-mismatch resteer on window 1 preserves f1_carry_hi_q so hw[3] still stitches."""
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=ADD_INSTR_B & 0xFFFF)
    w2 = _word(lo=(ADD_INSTR_B >> 16) & 0xFFFF, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem(
        {BASE_PC: w0, BASE_PC + 4: w1, BASE_PC + 8: w2, BASE_PC + 12: NOP_INSTR}
    )
    await _reset_dut(dut, boot_addr=BASE_PC)

    # Launch window 0.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    # Deliver window 0 -> emits C.NOP + ADD_INSTR_A, leaves hw[3] queued & f1_carry_hi_q=1;
    # launches window 1 (BASE_PC+8).
    mem.present(dut, valid=1)
    await _settle()
    assert _read_packet(dut, slot2=False)["program_counter"] == BASE_PC
    assert _read_packet(dut, slot2=True)["program_counter"] == BASE_PC + 2
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.f1_carry_hi_q.value) == 1

    # Return a mismatched tag for window 1 -> tag resteer back to BASE_PC+8; carry_hi MUST stay 1!
    mem.present(dut, valid=1, override_served_pc=BASE_PC + 0x40)
    await _settle()
    assert _read_packet(dut, slot2=False)["sel_nop"] is True
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8
    assert int(dut.o_fetch_redirect.value) == 1
    assert int(dut.f1_carry_hi_q.value) == 1

    # Re-launch and deliver window 1 with matching tag -> ADD_INSTR_B stitches intact!
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)

    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 6
    assert s1["effective_instr"] == ADD_INSTR_B
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 10
    assert s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED


@cocotb.test()
async def test_collapsed_fetch_trap_hold_pause_preserves_fresh_prediction(
    dut: Any,
) -> None:
    """Holding i_fetch_trap_hold across a collapsed-fetch pause preserves fresh prediction state."""
    mem = _SimpleFetchMem(
        {
            BASE_PC: ADD_INSTR_A,
            BASE_PC + 4: ADD_INSTR_B,
            BASE_PC + 8: ADD_INSTR_C,
            BASE_PC + 12: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)

    # Wait out backing_btb's 512-set reset sweep, then train backing entries at
    # BASE_PC and BASE_PC + 8 and evict them from the fast BTB so only backing_btb hits.
    for _ in range(520):
        await _step(dut)
    await _train_btb(
        dut,
        pc=BASE_PC,
        target=BRANCH_TARGET,
        taken=True,
        jump=True,
        repeats=2,
    )
    await _train_btb(
        dut,
        pc=BASE_PC + 8,
        target=BRANCH_TARGET + 0x40,
        taken=True,
        jump=True,
        repeats=2,
    )
    for pc in (BASE_PC, BASE_PC + 8):
        await _evict_from_fast_btb(dut, pc)
    for _ in range(4):
        await _step(dut)

    await _redirect_fence(dut, BASE_PC)
    assert int(dut.u_fetch_btb_2w.o_w0_hit.value) == 0
    assert int(dut.f1_req_valid_q.value) == 0
    assert int(dut.collapsed_armed_q.value) == 0
    assert int(dut.f1_pred_fresh_q.value) == 0

    # 1) With no outstanding F1 request, i_instr_valid=0, fetch_pa_valid=1, and no
    #    stop, clock once -> collapsed_armed_q=1 and f1_pred_fresh_q=1.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=BASE_PC, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 0
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.f1_pred_fresh_q.value) == 1
    assert int(dut.o_pc.value) == BASE_PC

    # 2) Hold i_fetch_trap_hold=1 with i_instr_valid=0 for three clocks:
    #    f1_pred_fresh_q stays asserted while PC and predictors remain on BASE_PC.
    dut.i_fetch_trap_hold.value = 1
    for _ in range(3):
        await _step(dut)
        assert int(dut.collapsed_armed_q.value) == 1
        assert int(dut.f1_pred_fresh_q.value) == 1
        assert int(dut.o_pc.value) == BASE_PC
        assert _read_packet(dut, slot2=False)["sel_nop"] is True

    # Release i_fetch_trap_hold and present BASE_PC: collapsed accept emits the
    # window with its fresh backing-BTB hit intact and advances PC to BASE_PC + 8.
    dut.i_fetch_trap_hold.value = 0
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 4
    assert s2["effective_instr"] == ADD_INSTR_B
    assert int(dut.o_backing_hit.value) & 0b01 == 0b01
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 8

    # 3) Arm collapsed at BASE_PC + 8, pause with i_fetch_trap_hold=1 for two
    #    clocks, then present i_instr_valid=1 while still paused (drops
    #    f1_pred_fresh_q and retains f1_pred_hold_q), hold one more bubble cycle,
    #    then release and verify the held backing-BTB hit is still delivered.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=BASE_PC + 8, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.f1_pred_fresh_q.value) == 1

    dut.i_fetch_trap_hold.value = 1
    await _step(dut)
    await _step(dut)
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.f1_pred_fresh_q.value) == 1

    mem.present(dut, valid=1)
    await _step(dut)
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.f1_pred_fresh_q.value) == 0

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=BASE_PC + 8, valid=0)
    await _step(dut)
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.f1_pred_fresh_q.value) == 0

    dut.i_fetch_trap_hold.value = 0
    mem.present(dut, valid=1)
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == BASE_PC + 8
    assert s1["effective_instr"] == ADD_INSTR_C
    assert s2["sel_nop"] is False and s2["program_counter"] == BASE_PC + 12
    assert s2["effective_instr"] == ADD_INSTR_D
    assert int(dut.o_backing_hit.value) & 0b01 == 0b01
    await _step(dut)
    assert int(dut.o_pc.value) == BASE_PC + 16


@cocotb.test()
@cocotb.parametrize(compressed=(False, True))
async def test_entry_boundary_keeps_predicted_jump_pair(
    dut: Any, compressed: bool
) -> None:
    """Preserve the native return-target and compressed jump-table entry patterns."""
    pc = BASE_PC + 28
    entry = pc + (2 if compressed else 0)
    word0 = _word(lo=COMPRESSED_NOP, hi=COMPRESSED_ADDIW) if compressed else ADD_INSTR_A
    word1 = _word(lo=COMPRESSED_J, hi=COMPRESSED_NOP) if compressed else JAL_X0_INSTR
    mem = _SimpleFetchMem({pc: word0, pc + 4: word1})
    await _reset_dut(dut, boot_addr=entry, enable_bp=True)
    await _train_btb(
        dut, pc=pc + 4, target=BRANCH_TARGET, compressed=compressed, jump=True
    )
    await _launch_and_present(dut, mem)
    assert int(dut.f1_false_btb.value) == 0
    assert int(dut.f1_resteer.value) == 0
    assert int(dut.f1_ras_restore_comb.value) == 0
    assert int(dut.o_pc.value) == BRANCH_TARGET
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == entry
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 4
    assert s2["btb_predicted_taken"] is True


@cocotb.test()
async def test_entry_boundary_keeps_unpredicted_native_pair(dut: Any) -> None:
    """A conditional-branch destination keeps both native instructions at entry."""
    pc = BASE_PC + 28
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=pc)
    await _recover_to_complete_entry(dut, pc)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == pc + 8
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 4
    assert s2["effective_instr"] == ADD_INSTR_B


@cocotb.test()
async def test_entry_line_keeps_its_first_boundary_complete(dut: Any) -> None:
    """A branch block keeps its first line crossing after several sequential windows."""
    pc = BASE_PC + 28
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=BASE_PC + 4)
    await _recover_to_complete_entry(dut, BASE_PC + 4)
    await _launch_and_present(dut, mem)
    for _ in range(3):
        mem.capture_request(dut)
        if mem.pending_pc == pc:
            assert int(dut.o_fetch_need_word1.value) == 1
        await _step(dut)
        mem.present(dut)
        await _settle()
    assert mem.pending_pc == pc
    assert int(dut.f1_short_win.value) == 0
    assert int(dut.o_pc.value) == pc + 8
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 4
    assert s2["effective_instr"] == ADD_INSTR_B


@cocotb.test()
async def test_entry_boundary_native_upper_halfword(dut: Any) -> None:
    """A native instruction entered at the last halfword uses the complete response."""
    pc = BASE_PC + 28
    mem = _SimpleFetchMem(
        {
            pc: _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF),
            pc + 4: _word(lo=ADD_INSTR_A >> 16, hi=COMPRESSED_ADDIW),
        }
    )
    await _reset_dut(dut, boot_addr=pc + 2)
    await _recover_to_complete_entry(dut, pc + 2)
    await _launch_and_present(dut, mem)
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc + 2
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 6
    assert s2["effective_instr"] == COMPRESSED_ADDIW_EXPANDED


@cocotb.test()
async def test_return_to_boundary_keeps_jump_and_single_ras_pop(dut: Any) -> None:
    """A predicted return to the last word retains its following direct jump."""
    call_pc = BASE_PC + 24
    ret_pc = BASE_PC + 0x80
    entry = call_pc + 4
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            entry: ADD_INSTR_A,
            entry + 4: JAL_X0_INSTR,
            ret_pc: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(dut, pc=call_pc, target=ret_pc, call=True, jump=True)
    await _train_btb(dut, pc=ret_pc, target=entry, ret=True, jump=True)
    await _train_btb(dut, pc=entry + 4, target=BRANCH_TARGET, jump=True)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    assert int(dut.f0_ras_pop.value) == 1
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut)
    await _settle()
    assert int(dut.o_pc.value) == entry
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut)
    await _settle()
    assert int(dut.f1_false_btb.value) == 0
    assert int(dut.f1_ras_restore_comb.value) == 0
    assert int(dut.f0_ras_pop.value) == 0
    assert _read_packet(dut)["program_counter"] == entry
    assert _read_packet(dut, slot2=True)["btb_predicted_taken"] is True
    assert _ras_state(dut)[1] == 0


@cocotb.test()
@cocotb.parametrize(fault=(False, True))
async def test_later_boundary_complete_prediction_fault_ownership(
    dut: Any, fault: bool
) -> None:
    """A later predicted window can expand, while a word-1 fault still vetoes it."""
    pc = BASE_PC + 60
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: JAL_X0_INSTR})
    if fault:
        mem.faults[pc + 4] = (1, 1)
    await _reset_dut(dut, boot_addr=pc - 32, enable_bp=True)
    await _train_btb(dut, pc=pc + 4, target=BRANCH_TARGET, jump=True)
    await _present_later_boundary(dut, mem, pc)
    assert int(dut.f1_full_pred.value) == 1
    assert int(dut.f1_short_win.value) == 0
    assert int(dut.f1_false_btb.value) == int(fault)
    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s1["fetch_fault"] is False
    assert s2["sel_nop"] is fault
    if not fault:
        assert s2["btb_predicted_taken"] is True
    else:
        assert int(dut.f1_resteer_target.value) == pc + 8
        await _step(dut)
        _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
        await _settle()
        s1 = _read_packet(dut)
        assert s1["program_counter"] == pc + 4
        assert s1["fetch_fault"] is True
        assert s1["fetch_fault_page"] is True


@cocotb.test()
@cocotb.parametrize(collapsed=(False, True))
async def test_uncertified_complete_boundary_rejected_and_retried(
    dut: Any, collapsed: bool
) -> None:
    """Reject a complete boundary response with word1_ready=0 and fault0=0."""
    pc = BASE_PC + 28
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=pc)
    await _recover_to_complete_entry(dut, pc)
    assert int(dut.o_fetch_need_word1.value) == 1

    if not collapsed:
        # Normal F0 launch into F1 with short_win=0 at boundary pc.
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        await _settle()
        mem.capture_request(dut)
        await _step(dut)
        assert int(dut.f1_req_valid_q.value) == 1
        assert int(dut.f1_short_win.value) == 0

        # Deliver matching served_pc with stale word1 and word1_ready=0: F1 must
        # reject it, push nothing, and resteer back to pc with cached retarget.
        _drive_window(
            dut,
            word0=ADD_INSTR_A,
            word1=ADD_INSTR_D,
            served_pc=pc,
            valid=1,
            word1_ready=0,
        )
        await _settle()
        assert int(dut.f1_accept.value) == 0
        assert int(dut.f1_push_valid.value) == 0
        assert int(dut.f1_resteer.value) == 1
        assert int(dut.f1_resteer_target.value) == pc
        assert _read_packet(dut)["sel_nop"] is True
        assert _read_packet(dut, slot2=True)["sel_nop"] is True

        await _step(dut)
        assert int(dut.o_pc.value) == pc
        assert int(dut.o_fetch_cached_retarget.value) == 1
        assert int(dut.o_fetch_need_word1.value) == 1

        # Retry with word1_ready=1 succeeds cleanly with the real word1.
        await _launch_and_present(dut, mem)
    else:
        # Arm collapsed_armed_q with short_win=0 at boundary pc.
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=pc, valid=0)
        await _settle()
        mem.capture_request(dut)
        await _step(dut)
        assert int(dut.collapsed_armed_q.value) == 1
        assert int(dut.f1_req_valid_q.value) == 0
        assert int(dut.f1_short_win.value) == 0

        # Deliver matching served_pc with stale word1 and word1_ready=0: must not
        # accept via collapsed path or emit stale bytes.
        _drive_window(
            dut,
            word0=ADD_INSTR_A,
            word1=ADD_INSTR_D,
            served_pc=pc,
            valid=1,
            word1_ready=0,
        )
        await _settle()
        assert int(dut.f1_collapsed_accept.value) == 0
        assert int(dut.f1_push_valid.value) == 0
        assert _read_packet(dut)["sel_nop"] is True
        assert _read_packet(dut, slot2=True)["sel_nop"] is True

        # F0 launches into F1 so the provider reloads need_word1=1; delivering
        # the certified response completes cleanly.
        await _step(dut)
        assert int(dut.f1_req_valid_q.value) == 1
        mem.present(dut, valid=1, word1_ready=1)
        await _settle()

    s1, s2 = _read_packet(dut), _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s1["effective_instr"] == ADD_INSTR_A
    assert s2["sel_nop"] is False and s2["program_counter"] == pc + 4
    assert s2["effective_instr"] == ADD_INSTR_B


@cocotb.test()
async def test_complete_boundary_fault0_accepts_without_word1_ready(dut: Any) -> None:
    """A word-0 fault on a complete boundary window accepts even when word1_ready=0."""
    pc = BASE_PC + 28
    mem = _SimpleFetchMem({pc: ADD_INSTR_A, pc + 4: ADD_INSTR_B})
    mem.faults[pc] = (1, 0)
    await _reset_dut(dut, boot_addr=pc)
    await _recover_to_complete_entry(dut, pc)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=pc, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.collapsed_armed_q.value) == 1

    mem.present(dut, valid=1, word1_ready=0)
    await _settle()
    assert int(dut.f1_collapsed_accept.value) == 1
    s1 = _read_packet(dut)
    assert s1["sel_nop"] is False and s1["program_counter"] == pc
    assert s1["fetch_fault"] is True and s1["fetch_fault_page"] is False


@cocotb.test()
async def test_collapsed_boundary_self_loop_pulses_cached_retarget(dut: Any) -> None:
    """Clearing pc_realign_allowed onto a boundary in collapsed mode pulses retarget."""
    pc = BASE_PC + 60  # word 7 of second line (after entry line BASE_PC + 28)
    self_loop_word = _word(lo=0xC101, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem({pc: self_loop_word, pc + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=pc - 32, enable_bp=True)
    await _recover_to_complete_entry(dut, pc - 32)
    await _train_btb(dut, pc=pc, target=pc, taken=True, compressed=True, repeats=1)

    # Walk from entry line to pc so pc_realign_allowed == 1.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    while int(dut.o_pc.value) != pc:
        mem.present(dut, valid=1, word1_ready=1)
        await _settle()
        mem.capture_request(dut)
        await _step(dut)

    # Drain in-flight F1 for pc-8 while dropping valid, then arm collapsed at pc.
    mem.present(dut, valid=1, word1_ready=1)
    await _settle()
    dut.i_fetch_trap_hold.value = 1
    await _step(dut)
    dut.i_fetch_trap_hold.value = 0
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=pc, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 0
    assert int(dut.collapsed_armed_q.value) == 1
    assert int(dut.pc_realign_allowed.value) == 1

    # Collapsed-lead accept takes the self-loop onto boundary pc, clearing
    # pc_realign_allowed and pulsing o_fetch_cached_retarget (not o_fetch_redirect).
    mem.present(dut, valid=1, word1_ready=0)
    await _settle()
    assert int(dut.f1_collapsed_accept.value) == 1
    await _step(dut)
    assert int(dut.o_pc.value) == pc
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.o_fetch_cached_retarget.value) == 1
    assert int(dut.o_fetch_redirect.value) == 0
    assert int(dut.o_fetch_xret_retarget.value) == 0


@cocotb.test()
@cocotb.parametrize(cached=(False, True), recovered_not_taken=(False, True))
async def test_conditional_recovery_selects_entry_width(
    dut: Any, cached: bool, recovered_not_taken: bool
) -> None:
    """Weak cached conditionals always protect; uncached ones follow path recovery."""
    region = 0x80000000 if cached else BASE_PC
    source = region + 0x80
    entry = region + 28
    mem = _SimpleFetchMem(
        {source: BRANCH_INSTR, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B}
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=1)
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    complete = True if cached else not recovered_not_taken
    assert int(dut.o_fetch_need_word1.value) == int(complete)
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=int(complete))
    await _settle()
    assert int(dut.o_pc.value) == entry + (8 if complete else 4)
    first, second = _read_packet(dut), _read_packet(dut, slot2=True)
    assert not first["sel_nop"] and first["program_counter"] == entry
    assert first["effective_instr"] == ADD_INSTR_A
    assert second["sel_nop"] is not complete
    if complete:
        assert second["program_counter"] == entry + 4
        assert second["effective_instr"] == ADD_INSTR_B


async def _drive_fetch_wait_and_redirect(
    dut: Any, target: int, wait_cycles: int, *, wait_pc: int | None = None
) -> None:
    """Launch one F1 request, hold i_instr_valid=0 for wait_cycles, then EX-redirect."""
    if wait_pc is not None:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": wait_pc,
                "btb_update_jump": 1,
                "btb_update_taken": 1,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    for _ in range(wait_cycles):
        await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    _drive_pipeline_ctrl(dut, {"flush": 1})
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": target,
            "btb_update_jump": 1,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_from_ex(dut, {})
    await _settle()


@cocotb.test()
@cocotb.parametrize(miss_active=(False, True), recovered_not_taken=(False, True))
async def test_cached_strong_conditional_line_end_miss_policy(
    dut: Any, miss_active: bool, recovered_not_taken: bool
) -> None:
    """A strongly-taken cached conditional at offset 28 realigns only during fetch misses."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 28
    mem = _SimpleFetchMem(
        {source: BRANCH_INSTR, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B}
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)
    if miss_active:
        await _drive_fetch_wait_and_redirect(
            dut, source, wait_cycles=3, wait_pc=region + 0x100
        )
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(miss_active)
    assert int(dut.o_fetch_need_word1.value) == int(not miss_active)


@cocotb.test()
@cocotb.parametrize(miss_active=(False, True), recovered_not_taken=(False, True))
async def test_cached_strong_conditional_interior_miss_policy(
    dut: Any, miss_active: bool, recovered_not_taken: bool
) -> None:
    """A strongly-taken cached conditional to an interior word protects unless misses are active."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 20
    boundary = region + 28
    mem = _SimpleFetchMem(
        {
            source: BRANCH_INSTR,
            entry: ADD_INSTR_A,
            entry + 4: ADD_INSTR_B,
            boundary: ADD_INSTR_A,
            boundary + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)
    if miss_active:
        await _drive_fetch_wait_and_redirect(
            dut, source, wait_cycles=3, wait_pc=region + 0x100
        )
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(miss_active)

    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=1)
    await _settle()
    assert int(dut.o_pc.value) == boundary
    assert int(dut.pc_realign_allowed.value) == int(miss_active)
    assert int(dut.o_fetch_need_word1.value) == int(not miss_active)


@cocotb.test()
@cocotb.parametrize(miss_active=(False, True), recovered_not_taken=(False, True))
async def test_cached_strong_conditional_protects_offset30_target(
    dut: Any, miss_active: bool, recovered_not_taken: bool
) -> None:
    """A strongly-taken cached conditional targeting offset 30 keeps a complete first line."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 30
    boundary = region + 28
    mem = _SimpleFetchMem(
        {source: BRANCH_INSTR, boundary: ADD_INSTR_A, boundary + 4: ADD_INSTR_B}
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)
    if miss_active:
        await _drive_fetch_wait_and_redirect(
            dut, source, wait_cycles=3, wait_pc=region + 0x100
        )
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1


@cocotb.test()
@cocotb.parametrize(
    cached=(False, True), call=(False, True), recovered_not_taken=(False, True)
)
async def test_cached_jumps_and_calls_protect_while_uncached_realign(
    dut: Any, cached: bool, call: bool, recovered_not_taken: bool
) -> None:
    """Cached jumps/calls always protect; uncached ones follow conditional path recovery."""
    region = 0x80000000 if cached else BASE_PC
    source = region + 0x80
    entry = region + 28
    instr = CALL_RA_INSTR if call else JAL_INSTR
    mem = _SimpleFetchMem({source: instr, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(
        dut, pc=source, target=entry, taken=True, call=call, jump=True, repeats=1
    )
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    await _launch_and_present(dut, mem)
    protect = True if cached else not recovered_not_taken
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(not protect)
    assert int(dut.o_fetch_need_word1.value) == int(protect)


@cocotb.test()
@cocotb.parametrize(miss_active=(False, True), target_offset=(20, 28, 30))
async def test_collapsed_cached_strong_conditional_line_end_rule(
    dut: Any, miss_active: bool, target_offset: int
) -> None:
    """Collapsed cached strong conditionals realign word-aligned targets only on fetch misses."""
    region = 0x80000000
    pc = region + 0x80
    entry = region + target_offset
    boundary = region + 28
    mem = _SimpleFetchMem(
        {
            pc: BRANCH_INSTR,
            region + 20: ADD_INSTR_A,
            region + 24: ADD_INSTR_B,
            boundary: ADD_INSTR_A,
            boundary + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=pc, enable_bp=True)
    await _train_btb(dut, pc=pc, target=entry, taken=True, jump=False, repeats=2)
    if miss_active:
        await _drive_fetch_wait_and_redirect(
            dut, pc, wait_cycles=3, wait_pc=region + 0x100
        )

    # Hold F0 launch with i_fetch_trap_hold so the request collapses at pc.
    dut.i_fetch_trap_hold.value = 1
    await _step(dut)
    dut.i_fetch_trap_hold.value = 0
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=pc, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 0
    assert int(dut.collapsed_armed_q.value) == 1

    mem.present(dut, valid=1, word1_ready=1)
    await _settle()
    assert int(dut.f1_collapsed_accept.value) == 1
    await _step(dut)
    short = miss_active and (target_offset in (20, 28))
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(short)
    if target_offset in (28, 30):
        assert int(dut.o_fetch_need_word1.value) == int(not short)


@cocotb.test()
@cocotb.parametrize(
    strong=(False, True), miss_active=(False, True), target_offset=(20, 28, 30)
)
async def test_spanning_cached_conditional_entry_width(
    dut: Any, strong: bool, miss_active: bool, target_offset: int
) -> None:
    """Spanning cached conditionals propagate strength, halfword alignment, and miss state."""
    region = 0x80000000
    pc = region + 0x80
    entry = region + target_offset
    boundary = region + 28
    w0 = _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF)
    w1 = _word(lo=(ADD_INSTR_A >> 16) & 0xFFFF, hi=BRANCH_INSTR & 0xFFFF)
    w2 = _word(lo=(BRANCH_INSTR >> 16) & 0xFFFF, hi=COMPRESSED_NOP)
    mem = _SimpleFetchMem(
        {
            pc: w0,
            pc + 4: w1,
            pc + 8: w2,
            pc + 12: NOP_INSTR,
            region + 20: ADD_INSTR_A,
            region + 24: ADD_INSTR_B,
            boundary: ADD_INSTR_C,
            boundary + 4: ADD_INSTR_D,
        }
    )
    await _reset_dut(dut, boot_addr=pc, enable_bp=True)
    await _train_btb(
        dut,
        pc=pc + 6,
        target=entry,
        taken=True,
        jump=False,
        compressed=False,
        repeats=2 if strong else 1,
    )

    if miss_active:
        await _drive_fetch_wait_and_redirect(
            dut, pc, wait_cycles=3, wait_pc=region + 0x100
        )
    else:
        # Flush back to pc (preserving BTB) and launch the window with the spanning branch.
        dut.i_fence_i_flush.value = 1
        dut.i_fence_i_target.value = pc
        _drive_pipeline_ctrl(dut, {"flush": 1})
        await _step(dut)
        dut.i_fence_i_flush.value = 0
        _drive_pipeline_ctrl(dut, {"flush": 0})

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.o_pc.value) == pc + 8
    assert int(dut.span_btb_valid_q.value) == 1

    # Window 0 arrives; F0 launches span_tail (pc + 8) and steers to entry via early_entry_protect.
    mem.present(dut, valid=1, word1_ready=1)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    short = strong and miss_active and (target_offset in (20, 28))
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(short)
    if target_offset in (28, 30):
        assert int(dut.o_fetch_need_word1.value) == int(not short)


@cocotb.test()
@cocotb.parametrize(
    cached=(False, True), call=(False, True), recovered_not_taken=(False, True)
)
async def test_collapsed_cached_jumps_and_calls_protect_while_uncached_realign(
    dut: Any, cached: bool, call: bool, recovered_not_taken: bool
) -> None:
    """Collapsed cached jumps/calls protect; uncached ones follow conditional path recovery."""
    region = 0x80000000 if cached else BASE_PC
    pc = region + 0x80
    entry = region + 28
    instr = CALL_RA_INSTR if call else JAL_INSTR
    mem = _SimpleFetchMem({pc: instr, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B})
    await _reset_dut(dut, boot_addr=pc, enable_bp=True)
    await _train_btb(
        dut, pc=pc, target=entry, taken=True, call=call, jump=True, repeats=1
    )
    if recovered_not_taken:
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": pc,
                "btb_update_taken": 0,
                "btb_update_jump": 0,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    dut.i_fetch_trap_hold.value = 1
    await _step(dut)
    dut.i_fetch_trap_hold.value = 0
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=pc, valid=0)
    await _settle()
    mem.capture_request(dut)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 0
    assert int(dut.collapsed_armed_q.value) == 1

    mem.present(dut, valid=1, word1_ready=1)
    await _settle()
    assert int(dut.f1_collapsed_accept.value) == 1
    await _step(dut)
    protect = True if cached else not recovered_not_taken
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(not protect)
    assert int(dut.o_fetch_need_word1.value) == int(protect)


@cocotb.test()
@cocotb.parametrize(recovered_call=(False, True))
async def test_cached_return_follows_call_recovery_not_jump_protect(
    dut: Any, recovered_call: bool
) -> None:
    """Cached returns follow call_recovery_q rather than cached jump protection."""
    region = 0x80000000
    call_pc = region + 24
    entry = call_pc + 4
    ret_pc = region + 0x80
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            entry: ADD_INSTR_A,
            entry + 4: ADD_INSTR_B,
            ret_pc: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(
        dut,
        pc=call_pc,
        target=ret_pc,
        call=True,
        jump=True,
        repeats=2 if recovered_call else 1,
    )
    await _train_btb(dut, pc=ret_pc, target=entry, ret=True, jump=True, repeats=2)

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=1)
    await _settle()
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(not recovered_call)
    assert int(dut.o_fetch_need_word1.value) == int(recovered_call)


@cocotb.test()
async def test_non_retargeting_flush_drops_boundary_protection(dut: Any) -> None:
    """A bare flush without a redirect drops boundary protection."""
    pc = BASE_PC + 28
    await _reset_dut(dut, boot_addr=pc)
    await _recover_to_complete_entry(dut, pc)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    await _settle()
    assert int(dut.o_pc.value) == pc
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0
    assert int(dut.o_fetch_cached_retarget.value) == 0


@cocotb.test()
async def test_return_entry_uses_available_predicted_word0_prefix(dut: Any) -> None:
    """A cached stable return consumes its compressed prefix without waiting for word 1."""
    region = 0x80000000
    call_pc = region + 24
    entry = call_pc + 4
    ret_pc = region + 0x80
    target = region + 0x200
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            entry: _word(lo=COMPRESSED_ADDIW, hi=0xC101),
            entry + 4: ADD_INSTR_D,
            ret_pc: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(dut, pc=call_pc, target=ret_pc, call=True, jump=True, repeats=1)
    await _train_btb(dut, pc=ret_pc, target=entry, ret=True, jump=True, repeats=1)
    await _train_btb(dut, pc=entry + 2, target=target, compressed=True, repeats=1)
    # Arm the miss detector so the weak line-end cached return realigns while
    # return_recovery_q stays 0, letting the compressed prefix steer without word 1.
    await _drive_fetch_wait_and_redirect(
        dut, call_pc, wait_cycles=3, wait_pc=region + 0x100
    )
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut)
    await _settle()
    assert int(dut.o_pc.value) == entry
    assert int(dut.o_fetch_need_word1.value) == 0
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=0)
    await _settle()
    first, second = _read_packet(dut), _read_packet(dut, slot2=True)
    assert not first["sel_nop"] and first["program_counter"] == entry
    assert first["sel_compressed"] and first["raw_parcel"] == COMPRESSED_ADDIW
    assert not second["sel_nop"] and second["program_counter"] == entry + 2
    assert second["btb_predicted_taken"]
    assert int(dut.o_pc.value) == target
    assert int(dut.f1_false_btb.value) == 0
    assert int(dut.f1_ras_restore_comb.value) == 0
    assert _ras_state(dut)[1] == 0


@cocotb.test()
async def test_cached_miss_wait_threshold_and_decay_policy(dut: Any) -> None:
    """Two-cycle waits keep cached protection; 3-cycle waits enable word-aligned realignment until decay."""
    region = 0x80000000
    source_int = region + 0x80
    source_end = region + 0xA0
    source_hw = region + 0xC0
    entry_int = region + 20
    entry_end = region + 28
    entry_hw = region + 30
    mem = _SimpleFetchMem(
        {
            source_int: BRANCH_INSTR,
            source_end: BRANCH_INSTR,
            source_hw: BRANCH_INSTR,
            entry_int: ADD_INSTR_A,
            entry_int + 4: ADD_INSTR_B,
            entry_end: ADD_INSTR_A,
            entry_end + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=source_int, enable_bp=True)
    await _train_btb(
        dut, pc=source_int, target=entry_int, taken=True, jump=False, repeats=2
    )
    await _train_btb(
        dut, pc=source_end, target=entry_end, taken=True, jump=False, repeats=2
    )
    await _train_btb(
        dut, pc=source_hw, target=entry_hw, taken=True, jump=False, repeats=2
    )

    # A 2-cycle wait must NOT arm fetch_miss_active_q; both offset 28 and interior protect.
    await _drive_fetch_wait_and_redirect(
        dut, source_end, wait_cycles=2, wait_pc=region + 0x100
    )
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry_end
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # A 3-cycle wait arms realignment for word-aligned interior targets while protecting offset 30.
    await _drive_fetch_wait_and_redirect(
        dut, source_int, wait_cycles=3, wait_pc=region + 0x100
    )
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry_int
    assert int(dut.pc_realign_allowed.value) == 1

    await _drive_fetch_wait_and_redirect(
        dut, source_hw, wait_cycles=3, wait_pc=region + 0x100
    )
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry_hw
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Served requests decay the miss window back to protected cached conditionals
    # (the EX-redirect cycle already consumed 1 of the 11 counts while valid=1).
    decay_base = region + 0x200
    decay_mem = _SimpleFetchMem({decay_base + 4 * i: NOP_INSTR for i in range(32)})
    await _drive_fetch_wait_and_redirect(
        dut, decay_base, wait_cycles=3, wait_pc=region + 0x100
    )
    assert int(dut.fetch_miss_active_q.value) == 1
    assert int(dut.miss_decay_q.value) == 10
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    decay_mem.capture_request(dut)
    await _step(dut)
    for _ in range(9):
        decay_mem.present(dut, valid=1, word1_ready=1)
        await _settle()
        decay_mem.capture_request(dut)
        await _step(dut)
    assert int(dut.fetch_miss_active_q.value) == 1
    assert int(dut.miss_decay_q.value) == 1
    decay_mem.present(dut, valid=1, word1_ready=1)
    await _settle()
    decay_mem.capture_request(dut)
    await _step(dut)
    assert int(dut.miss_decay_q.value) == 0
    assert int(dut.fetch_miss_active_q.value) == 0
    _drive_pipeline_ctrl(dut, {"flush": 1})
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": source_int,
            "btb_update_jump": 1,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_from_ex(dut, {})
    await _settle()
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry_int
    assert int(dut.pc_realign_allowed.value) == 0


@cocotb.test()
async def test_separate_short_f1_waits_do_not_arm_miss_detector(dut: Any) -> None:
    """Separate 2-cycle F1 waits must reset f1_wait_q and never accumulate into a 3-cycle miss."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 28
    wait_pc = region + 0x100
    decay_base = region + 0x200
    mem = _SimpleFetchMem(
        {
            source: BRANCH_INSTR,
            entry: ADD_INSTR_A,
            entry + 4: ADD_INSTR_B,
            wait_pc: NOP_INSTR,
            wait_pc + 4: NOP_INSTR,
            wait_pc + 8: NOP_INSTR,
            wait_pc + 12: NOP_INSTR,
            wait_pc + 16: NOP_INSTR,
            wait_pc + 20: NOP_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=wait_pc, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)

    # First 2-cycle wait with an in-flight F1 request.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    await _step(dut)

    # One served cycle separates the two short waits without flushing.
    _drive_window(
        dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=wait_pc, valid=1, word1_ready=1
    )
    await _step(dut)

    # A second 2-cycle wait must not add onto the first wait to arm the detector.
    assert int(dut.f1_req_valid_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    _drive_pipeline_ctrl(dut, {"flush": 1})
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": source,
            "btb_update_jump": 1,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_from_ex(dut, {})
    await _settle()

    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.f1_wait_q.value) == 0
    assert int(dut.fetch_miss_active_q.value) == 0

    # Arm with a real 3-cycle miss, let the 11-request decay expire, and confirm a
    # subsequent 2-cycle wait still does not re-arm the detector.
    decay_mem = _SimpleFetchMem({decay_base + 4 * i: NOP_INSTR for i in range(32)})
    await _drive_fetch_wait_and_redirect(
        dut, decay_base, wait_cycles=3, wait_pc=wait_pc
    )
    assert int(dut.fetch_miss_active_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    decay_mem.capture_request(dut)
    await _step(dut)
    for _ in range(10):
        decay_mem.present(dut, valid=1, word1_ready=1)
        await _settle()
        decay_mem.capture_request(dut)
        await _step(dut)
    assert int(dut.miss_decay_q.value) == 0
    assert int(dut.fetch_miss_active_q.value) == 0
    assert int(dut.f1_wait_q.value) == 0

    await _drive_fetch_wait_and_redirect(dut, source, wait_cycles=2, wait_pc=wait_pc)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.fetch_miss_active_q.value) == 0
    assert int(dut.f1_wait_q.value) == 0


@cocotb.test()
@cocotb.parametrize(clear_kind=("bare_flush", "trap", "mret", "fence_i"))
async def test_non_branch_flushes_clear_fetch_miss_detector(
    dut: Any, clear_kind: str
) -> None:
    """Bare flushes, traps, mret, and fence.i all clear the fetch-miss wait detector."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 28
    wait_pc = region + 0x100
    mem = _SimpleFetchMem(
        {source: BRANCH_INSTR, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B}
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)

    # Arm the miss detector and confirm realignment is active before the clearing event.
    await _drive_fetch_wait_and_redirect(dut, source, wait_cycles=3, wait_pc=wait_pc)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 1

    # Re-arm and build a partial 2-cycle wait so wait count, decay count, and active flag
    # are all non-zero when the non-branch clearing event arrives.
    await _drive_fetch_wait_and_redirect(dut, wait_pc, wait_cycles=3, wait_pc=wait_pc)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    await _step(dut)

    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    if clear_kind == "bare_flush":
        _drive_pipeline_ctrl(dut, {"flush": 1})
    elif clear_kind == "trap":
        _drive_trap_ctrl(dut, {"trap_taken": 1, "trap_target": source})
    elif clear_kind == "mret":
        _drive_trap_ctrl(dut, {"mret_taken": 1, "trap_target": source})
    elif clear_kind == "fence_i":
        dut.i_fence_i_flush.value = 1
        dut.i_fence_i_target.value = source
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_trap_ctrl(dut, {})
    dut.i_fence_i_flush.value = 0
    dut.i_fence_i_target.value = 0
    await _settle()

    if clear_kind == "bare_flush":
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": source,
                "btb_update_jump": 1,
                "btb_update_taken": 1,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()

    assert int(dut.o_pc.value) == source
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.f1_wait_q.value) == 0
    assert int(dut.miss_decay_q.value) == 0
    assert int(dut.fetch_miss_active_q.value) == 0


@cocotb.test()
@cocotb.parametrize(cached=(False, True))
async def test_uncached_returns_and_return_recovery_word1_policy(
    dut: Any, cached: bool
) -> None:
    """Uncached returns stay complete and do not suppress word-1 waits on return recovery."""
    region = 0x80000000 if cached else BASE_PC
    call_pc = region + 24
    entry = call_pc + 4
    ret_pc = region + 0x80
    target = region + 0x200
    mem = _SimpleFetchMem(
        {
            call_pc: CALL_RA_INSTR,
            entry: ADD_INSTR_A,
            entry + 4: JAL_X0_INSTR,
            ret_pc: RETURN_RA_INSTR,
        }
    )
    await _reset_dut(dut, boot_addr=call_pc, enable_bp=True)
    await _train_btb(dut, pc=call_pc, target=ret_pc, call=True, jump=True, repeats=1)
    await _train_btb(dut, pc=ret_pc, target=entry, ret=True, jump=True, repeats=1)
    await _train_btb(dut, pc=entry + 4, target=target, jump=True, repeats=1)

    # Weak call (call_recovery_q == 0) to a line-end return with no active
    # fetch waits: both uncached and cached weak line-end returns keep a
    # complete first window.
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=1)
    await _settle()
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # With active fetch waits and a weak return (return_recovery_q == 0),
    # uncached returns still protect while cached returns realign (yet still
    # request word 1 because the BTB hit at entry + 4 needs word 1).
    await _drive_fetch_wait_and_redirect(
        dut, call_pc, wait_cycles=3, wait_pc=region + 0x100
    )
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=1)
    await _settle()
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == int(cached)
    assert int(dut.o_fetch_need_word1.value) == 1

    # Train a strong return and fence to call_pc so call_recovery_q=0 when stepping
    # call -> ret -> entry with return_recovery_q=1 on entry. For cached, the entry
    # realigns and return_recovery_q suppresses o_fetch_need_word1; for uncached,
    # the return stays protected and o_fetch_need_word1 remains asserted.
    await _train_btb(dut, pc=ret_pc, target=entry, ret=True, jump=True, repeats=2)
    await _redirect_fence(dut, call_pc)
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == ret_pc
    mem.capture_request(dut)
    await _step(dut)
    mem.present(dut, word1_ready=1)
    await _settle()
    assert int(dut.o_pc.value) == entry
    assert int(dut.return_recovery_q.value) == 1
    assert int(dut.pc_realign_allowed.value) == int(cached)
    assert int(dut.o_fetch_need_word1.value) == int(not cached)

    # Also verify uncached return_recovery_q does not suppress o_fetch_need_word1 even when
    # pc_realign_allowed=1 (reached by stepping past an entry line after EX return recovery).
    if not cached:
        walk_start = region + 0x11C  # word 7 of clean line; crossing clears protection
        entry2 = walk_start + 32  # word 7 of the following fetch line
        walk_mem = _SimpleFetchMem({walk_start + 4 * i: NOP_INSTR for i in range(12)})
        await _train_btb(dut, pc=entry2 + 4, target=target, jump=True, repeats=1)
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": walk_start,
                "btb_update_return": 1,
                "btb_update_jump": 1,
                "btb_update_taken": 1,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()
        assert int(dut.return_recovery_q.value) == 1
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        await _settle()
        walk_mem.capture_request(dut)
        await _step(dut)
        while int(dut.o_pc.value) != entry2:
            walk_mem.present(dut, valid=1, word1_ready=1)
            await _settle()
            walk_mem.capture_request(dut)
            await _step(dut)
        assert int(dut.o_pc.value) == entry2
        assert int(dut.pc_realign_allowed.value) == 1
        assert int(dut.return_recovery_q.value) == 1
        assert int(dut.o_fetch_need_word1.value) == 1

        # Verify uncached returns keep a complete first line even with path_recovery_q=1
        # on both the live F0 path and the collapsed early-entry path.
        for collapsed in (False, True):
            _drive_pipeline_ctrl(dut, {"flush": 1})
            _drive_from_ex(
                dut,
                {
                    "branch_taken": 1,
                    "branch_target_address": ret_pc,
                    "btb_update_taken": 0,
                    "btb_update_jump": 0,
                },
            )
            await _step(dut)
            _drive_pipeline_ctrl(dut, {})
            _drive_from_ex(dut, {})
            await _settle()
            assert int(dut.path_recovery_q.value) == 1
            if not collapsed:
                await _launch_and_present(dut, mem)
            else:
                dut.i_fetch_trap_hold.value = 1
                await _step(dut)
                dut.i_fetch_trap_hold.value = 0
                _drive_window(
                    dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=ret_pc, valid=0
                )
                await _settle()
                mem.capture_request(dut)
                await _step(dut)
                assert int(dut.f1_req_valid_q.value) == 0
                assert int(dut.collapsed_armed_q.value) == 1
                mem.present(dut, valid=1, word1_ready=1)
                await _settle()
                assert int(dut.f1_collapsed_accept.value) == 1
                await _step(dut)
            assert int(dut.o_pc.value) == entry
            assert int(dut.pc_realign_allowed.value) == 0
            assert int(dut.o_fetch_need_word1.value) == 1


@cocotb.test()
@cocotb.parametrize(entry_offset=(4, 28, 30))
async def test_unprotected_entry_realigns_at_its_first_boundary(
    dut: Any, entry_offset: int
) -> None:
    """An unprotected entry does not retain the follow-up's full first crossing."""
    entry = BASE_PC + entry_offset
    boundary = BASE_PC + 28
    # Native leading words drain at the incoming rate, keeping the boundary
    # response at the queue head when its short width is observed.
    words = {pc: NOP_INSTR for pc in range(BASE_PC, BASE_PC + 64, 4)}
    words[boundary] = _word(lo=COMPRESSED_ADDIW, hi=COMPRESSED_ADDIW)
    mem = _SimpleFetchMem(words)
    await _reset_dut(dut, boot_addr=entry)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    for _ in range(8):
        live_pc = int(dut.o_pc.value)
        if live_pc >= boundary:
            assert int(dut.o_fetch_need_word1.value) == 0
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, word1_ready=int(live_pc < boundary))
        await _settle()
        if live_pc >= boundary:
            first = _read_packet(dut)
            assert not first["sel_nop"] and first["program_counter"] == live_pc
            assert int(dut.o_pc.value) == BASE_PC + 32
            assert int(dut.f1_push_count.value) == (1 if live_pc & 2 else 2)
            break
    else:
        raise AssertionError("did not reach the first fetch-line boundary")


@cocotb.test()
async def test_cached_stall_clears_miss_detector_and_holds_cooldown(dut: Any) -> None:
    """Back-end stalls clear the fetch-miss detector and hold a 15-cycle cooldown."""
    region = 0x80000000
    source = region + 0x80
    entry = region + 28
    wait_pc = region + 0x100
    mem = _SimpleFetchMem(
        {source: BRANCH_INSTR, entry: ADD_INSTR_A, entry + 4: ADD_INSTR_B}
    )
    await _reset_dut(dut, boot_addr=source, enable_bp=True)
    await _train_btb(dut, pc=source, target=entry, taken=True, jump=False, repeats=2)

    # Arm fetch_miss_active_q and build a partial wait count so all three fields
    # are non-zero when a back-end stall arrives.
    await _drive_fetch_wait_and_redirect(dut, wait_pc, wait_cycles=3, wait_pc=wait_pc)
    assert int(dut.fetch_miss_active_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _step(dut)
    assert int(dut.f1_req_valid_q.value) == 1
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    assert int(dut.f1_wait_q.value) == 1

    # A single back-end stall cycle clears the detector and starts the cooldown.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    await _settle()
    assert int(dut.f1_wait_q.value) == 0
    assert int(dut.miss_decay_q.value) == 0
    assert int(dut.fetch_miss_active_q.value) == 0
    assert int(dut.stall_cool_q.value) == 15

    # Immediately after the stall, a strongly-taken word-aligned conditional protects.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    _drive_pipeline_ctrl(dut, {"flush": 1})
    _drive_from_ex(
        dut,
        {
            "branch_taken": 1,
            "branch_target_address": source,
            "btb_update_jump": 1,
            "btb_update_taken": 1,
        },
    )
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    _drive_from_ex(dut, {})
    await _settle()
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # During the cooldown, a 4-cycle F1 wait must not re-arm fetch_miss_active_q.
    assert int(dut.stall_cool_q.value) > 6
    await _drive_fetch_wait_and_redirect(dut, source, wait_cycles=4, wait_pc=wait_pc)
    assert int(dut.fetch_miss_active_q.value) == 0
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Once the cooldown drains to 0, a 3-cycle wait arms the detector normally.
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    for _ in range(20):
        if int(dut.stall_cool_q.value) == 0:
            break
        await _step(dut)
    assert int(dut.stall_cool_q.value) == 0
    await _drive_fetch_wait_and_redirect(dut, source, wait_cycles=3, wait_pc=wait_pc)
    assert int(dut.fetch_miss_active_q.value) == 1
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == entry
    assert int(dut.pc_realign_allowed.value) == 1

    # A non-branch flush clears stall_cool_q alongside the wait detector.
    _drive_pipeline_ctrl(dut, {"stall": 1})
    await _step(dut)
    assert int(dut.stall_cool_q.value) == 15
    _drive_pipeline_ctrl(dut, {"flush": 1})
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    await _settle()
    assert int(dut.stall_cool_q.value) == 0


@cocotb.test()
@cocotb.parametrize(collapsed=(False, True))
async def test_cached_weak_return_protection_policy(dut: Any, collapsed: bool) -> None:
    """Cached weak returns protect while idle (line-end and interior); miss-active and strong realign."""
    region = 0x80000000
    call_end = region + 24
    entry_end = call_end + 4  # offset 28 (line-end)
    ret_end = region + 0x80
    call_int = region + 0x50
    entry_int = call_int + 4  # offset 20 (interior)
    ret_int = region + 0xA0
    mem = _SimpleFetchMem(
        {
            call_end: CALL_RA_INSTR,
            entry_end: ADD_INSTR_A,
            entry_end + 4: ADD_INSTR_B,
            ret_end: RETURN_RA_INSTR,
            call_int: CALL_RA_INSTR,
            entry_int: ADD_INSTR_A,
            entry_int + 4: ADD_INSTR_B,
            ret_int: RETURN_RA_INSTR,
        }
    )

    async def _run_call_ret(call_pc: int, ret_pc: int, expected_entry: int) -> None:
        await _launch_and_present(dut, mem)
        assert int(dut.o_pc.value) == ret_pc
        if not collapsed:
            mem.capture_request(dut)
            await _step(dut)
            mem.present(dut, word1_ready=1)
            await _settle()
        else:
            dut.i_fetch_trap_hold.value = 1
            await _step(dut)
            dut.i_fetch_trap_hold.value = 0
            _drive_window(
                dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=ret_pc, valid=0
            )
            await _settle()
            mem.capture_request(dut)
            await _step(dut)
            assert int(dut.f1_req_valid_q.value) == 0
            assert int(dut.collapsed_armed_q.value) == 1
            mem.present(dut, valid=1, word1_ready=1)
            await _settle()
            assert int(dut.f1_collapsed_accept.value) == 1
            await _step(dut)
            await _settle()
        assert int(dut.o_pc.value) == expected_entry

    await _reset_dut(dut, boot_addr=call_end, enable_bp=True)
    await _train_btb(dut, pc=call_end, target=ret_end, call=True, jump=True, repeats=1)
    await _train_btb(dut, pc=ret_end, target=entry_end, ret=True, jump=True, repeats=1)
    await _train_btb(dut, pc=call_int, target=ret_int, call=True, jump=True, repeats=1)
    await _train_btb(dut, pc=ret_int, target=entry_int, ret=True, jump=True, repeats=1)

    # Weak line-end cached return with no active fetch waits: protects.
    await _run_call_ret(call_end, ret_end, entry_end)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Weak interior cached return with no active fetch waits: also protects.
    await _redirect_fence(dut, call_int)
    await _run_call_ret(call_int, ret_int, entry_int)
    assert int(dut.pc_realign_allowed.value) == 0

    # Weak interior cached return while fetch_miss_active_q=1: realigns.
    await _drive_fetch_wait_and_redirect(
        dut, call_int, wait_cycles=3, wait_pc=region + 0x100
    )
    assert int(dut.fetch_miss_active_q.value) == 1
    await _run_call_ret(call_int, ret_int, entry_int)
    assert int(dut.pc_realign_allowed.value) == 1

    # Weak line-end cached return while fetch_miss_active_q=1: realigns.
    await _drive_fetch_wait_and_redirect(
        dut, call_end, wait_cycles=3, wait_pc=region + 0x100
    )
    assert int(dut.fetch_miss_active_q.value) == 1
    await _run_call_ret(call_end, ret_end, entry_end)
    assert int(dut.pc_realign_allowed.value) == 1

    # Strong line-end cached return with fetch_miss_active_q=0: realigns.
    await _train_btb(dut, pc=ret_end, target=entry_end, ret=True, jump=True, repeats=2)
    await _redirect_fence(dut, call_end)
    assert int(dut.fetch_miss_active_q.value) == 0
    await _run_call_ret(call_end, ret_end, entry_end)
    assert int(dut.pc_realign_allowed.value) == 1


@cocotb.test()
async def test_cross_tier_pd_call_redirect_protection_policy(dut: Any) -> None:
    """Uncached-to-cached PD pure calls protect; same-tier pure PD calls realign."""
    cached_src = 0x80000000
    cached_tgt = cached_src + 28
    uncached_src = BASE_PC
    uncached_tgt = uncached_src + 28

    async def _pd_redirect(
        src: int,
        tgt: int,
        *,
        ras_push: bool,
        ras_pop: bool,
        translation_active: bool = False,
    ) -> None:
        await _reset_dut(dut, boot_addr=src, enable_bp=True)
        dut.i_fetch_translation_active.value = int(translation_active)
        dut.i_pd_redirect.value = 1
        dut.i_pd_redirect_target.value = tgt
        dut.i_pd_redirect_ras_push.value = int(ras_push)
        dut.i_pd_redirect_ras_pop.value = int(ras_pop)
        dut.i_pd_redirect_ras_link.value = src + 4
        await _step(dut)
        dut.i_pd_redirect.value = 0
        dut.i_pd_redirect_target.value = 0
        dut.i_pd_redirect_ras_push.value = 0
        dut.i_pd_redirect_ras_pop.value = 0
        dut.i_pd_redirect_ras_link.value = 0
        await _settle()
        assert int(dut.o_pc.value) == tgt

    # Cross-tier uncached -> cached pure PD call in bare mode: protects.
    await _pd_redirect(uncached_src, cached_tgt, ras_push=True, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Under virtual-address translation, pure PD calls realign even when the
    # truncated low bits fall in the bare cached range.
    await _pd_redirect(
        uncached_src,
        cached_tgt,
        ras_push=True,
        ras_pop=False,
        translation_active=True,
    )
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0

    # Same-tier uncached -> uncached pure PD call: realigns.
    await _pd_redirect(uncached_src, uncached_tgt, ras_push=True, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0

    # Same-tier cached -> cached pure PD call: realigns.
    await _pd_redirect(cached_src, cached_tgt, ras_push=True, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0

    # Cross-tier cached -> uncached pure PD call: realigns.
    await _pd_redirect(cached_src, uncached_tgt, ras_push=True, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0

    # Non-call and push+pop PD redirects continue to protect.
    await _pd_redirect(cached_src, cached_tgt, ras_push=False, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    await _pd_redirect(cached_src, cached_tgt, ras_push=True, ras_pop=True)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Bare-mode PD call redirect above PhysAddrBits whose truncated low bits
    # lie in cached DDR still raises bare access faults on words 0 and 1,
    # suppresses BTB prediction (f0_pred_en=0), and forwards a provider fault
    # packet cleanly (no-fetch suppression is checked in test_if_fetch_provider).
    high_tgt = (1 << 32) | cached_tgt
    await _pd_redirect(uncached_src, high_tgt, ras_push=True, ras_pop=False)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.o_fetch_fault0.value) == 1
    assert int(dut.o_fetch_fault0_page.value) == 0
    assert int(dut.o_fetch_fault1.value) == 1
    assert int(dut.f0_pred_en.value) == 0
    await _step(dut)
    _drive_window(
        dut,
        word0=NOP_INSTR,
        word1=NOP_INSTR,
        served_pc=high_tgt,
        valid=1,
        word1_ready=0,
        fault0=1,
        fault0_page=0,
        fault1=1,
        fault1_page=0,
    )
    await _settle()
    s1 = _read_packet(dut, slot2=False)
    s2 = _read_packet(dut, slot2=True)
    assert s1["sel_nop"] is False
    assert s1["program_counter"] == high_tgt
    assert s1["fetch_fault"] is True
    assert s1["fetch_fault_page"] is False
    assert s1["btb_predicted_taken"] is False
    assert s2["sel_nop"] is True


@cocotb.test()
async def test_cached_ex_call_redirect_halfword_alignment_policy(dut: Any) -> None:
    """Cached EX call redirects protect halfword targets while word-aligned and uncached realign."""
    cached_src = 0x80000000
    cached_hw_tgt = cached_src + 30
    cached_word_tgt = cached_src + 28
    uncached_src = BASE_PC
    uncached_hw_tgt = uncached_src + 30

    async def _ex_call_redirect(src: int, tgt: int) -> None:
        await _reset_dut(dut, boot_addr=src, enable_bp=True)
        _drive_pipeline_ctrl(dut, {"flush": 1})
        _drive_from_ex(
            dut,
            {
                "branch_taken": 1,
                "branch_target_address": tgt,
                "btb_update_call": 1,
                "btb_update_return": 0,
                "btb_update_jump": 1,
                "btb_update_taken": 1,
            },
        )
        await _step(dut)
        _drive_pipeline_ctrl(dut, {})
        _drive_from_ex(dut, {})
        await _settle()
        assert int(dut.o_pc.value) == tgt

    # Cached EX call redirect to halfword target (target[1] == 1): protects.
    await _ex_call_redirect(cached_src, cached_hw_tgt)
    assert int(dut.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1

    # Cached EX call redirect to word-aligned target (target[1] == 0): realigns.
    await _ex_call_redirect(cached_src, cached_word_tgt)
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0

    # Uncached EX call redirect to halfword target: realigns.
    await _ex_call_redirect(uncached_src, uncached_hw_tgt)
    assert int(dut.pc_realign_allowed.value) == 1
    assert int(dut.o_fetch_need_word1.value) == 0


def _tage_matches(lookup: Lookup) -> list[int]:
    """Return a tagged lookup's matching tables, longest history first."""
    return [n for n in reversed(TABLES) if lookup[f"hit{n}"]]


class _TageStart(NamedTuple):
    """An instruction IF delivered, with the lookup it carries for training."""

    pc: int
    slot: int
    fault: bool
    lookup: Lookup | None  # None when the lookup did not cover its word
    owner: int | None  # PC that had allocated its provider's entry at the lookup

    @property
    def saved(self) -> Lookup:
        """The lookup of a start whose word was covered."""
        assert self.lookup is not None
        return self.lookup


class _TageStream:
    """Fetches from a one-cycle memory and checks every tagged lookup.

    Each clock offers the direction predictor its own history. The indirect
    predictor's history input numbers the clocks instead, and every window
    keeps that number with its lookup. So a delivered instruction is compared
    with a scalar lookup of its PC in the clock that looked up its window. The
    same clock records which PC had allocated each lookup's providing entry.
    """

    def __init__(self, dut: Any, words: Mapping[int, int]) -> None:
        """Start with an empty pipeline and the tables' power-up contents."""
        self.dut = dut
        self.mem = _SimpleFetchMem(words)
        self.predictor = dut.u_tage_predictor
        self.halfword_key = bool(int(dut.TAGE_HALFWORD_KEY.value))
        self.model = ScalarTage(
            self.halfword_key,
            predictor_row_reader(self.predictor),
            alloc_max=int(self.predictor.ALLOC_MAX.value),
            update_alt_on_weak=bool(int(self.predictor.UPDATE_ALT_ON_WEAK.value)),
            use_alt_on_na=bool(int(self.predictor.USE_ALT_ON_NA.value)),
            read_use_alt=predictor_use_alt_reader(self.predictor),
            loop_pred_en=bool(int(self.predictor.LOOP_PRED_EN.value)),
            read_loop_row=predictor_loop_reader(self.predictor),
        )
        self.captures: list[dict[int, Lookup]] = []
        self.bases: list[int] = []  # each capture's first window word
        # The PC whose training allocated each tagged entry: what lookups see,
        # what the last training has yet to write, and each capture's providers.
        self.entry_owners: dict[tuple[int, int, int], int] = {}
        self._landing_owners: dict[tuple[int, int, int], int] = {}
        self.capture_owners: list[dict[int, int | None]] = []
        self.seen: Counter[str] = Counter()

    async def clock(
        self,
        hist: int,
        *,
        valid: bool = True,
        stall: bool = False,
        redirect: int | None = None,
        training: tuple[_TageStart, dict[str, bool]] | None = None,
        uncover: int = 0,
    ) -> list[_TageStart]:
        """Run one clock and return the instructions PD accepts in it.

        Bit w of uncover makes the captured lookup miss the window's word w.
        """
        dut = self.dut
        if valid:
            self.mem.present(dut)
        else:
            _drive_window(dut, word0=NOP_INSTR, served_pc=0, valid=0)
        flush = redirect is not None
        _drive_pipeline_ctrl(dut, {"stall": stall, "flush": flush})
        dut.i_fence_i_flush.value = int(flush)
        dut.i_fence_i_target.value = redirect or 0
        dut.i_tage_hist.value = hist
        dut.i_itt_hist.value = len(self.captures)
        dut.i_tage_train_valid.value = int(training is not None)
        if training is not None:
            start, outcome = training
            dut.i_tage_train_lookup.value = _pack_struct(
                TAGE_LOOKUP_FIELDS, start.saved
            )
            dut.i_tage_train_bank.value = pc_word(start.pc) & 1
            for name, value in outcome.items():
                getattr(dut, f"i_tage_train_{name}").value = int(value)
        await _settle()

        starts = [] if flush else self._check_slots()
        self.seen["held by a stall"] += stall and bool(starts)
        first = int(dut.pc_tage_lookup.value) << 2
        lookups = {pc: self.model.lookup(pc, hist) for pc in range(first, first + 8, 2)}
        owners = {pc: self._provider_owner(pc, found) for pc, found in lookups.items()}
        # The previous training's rows, and who owns them, land on this edge.
        self.model.land()
        self.entry_owners.update(self._landing_owners)
        self._landing_owners.clear()
        if training is not None:
            bank = pc_word(start.pc) & 1
            self.model.train(start.saved, bank, **outcome)
            # Only entries this training allocated are the branch's own. Longer
            # tables can hold the tag already, and a correct prediction writes none.
            for table in self.model.allocated_tables:
                entry = (table, bank, int(start.saved[f"index{table}"]))
                self._landing_owners[entry] = start.pc
        if valid or not int(dut.f1_req_valid_q.value):
            self.mem.capture_request(dut)
        await _step(dut)
        # An uncovered word: change the address the predictor says it looked up.
        captured = self.predictor.lookup_fresh_q
        for word in (0, 1):
            if uncover >> word & 1:
                # The two words are the register's most significant fields.
                top_bit = len(captured) - 1 - word * WORD_BITS
                captured.value = int(captured.value) ^ (1 << top_bit)
                await _settle()
                del lookups[first + 4 * word], lookups[first + 4 * word + 2]
        self.captures.append(lookups)
        self.capture_owners.append(owners)
        self.bases.append(first)
        return [] if stall else starts

    def _provider_owner(self, pc: int, lookup: Lookup) -> int | None:
        """Return the PC whose training allocated a lookup's providing entry."""
        tables = _tage_matches(lookup)
        if not tables:
            return None
        index = int(lookup[f"index{tables[0]}"])
        return self.entry_owners.get((tables[0], pc_word(pc) & 1, index))

    async def fetch(self, hist: int, pc: int, *, stall: int = 0) -> list[_TageStart]:
        """Redirect to pc and return the instructions of the next few windows.

        A stall lets them queue first instead of bypassing the queue.
        """
        await self.clock(hist, redirect=pc)
        starts = []
        for clock in range(stall + 6):
            starts += await self.clock(hist, stall=clock < stall)
        return starts

    async def train(
        self, start: _TageStart, *, taken: bool, mispredicted: bool, alt_taken: bool
    ) -> None:
        """Commit one branch and let lookups see its writes."""
        outcome = {"taken": taken, "mispredicted": mispredicted, "alt_taken": alt_taken}
        await self.clock(0, training=(start, outcome))
        await self.clock(0)

    def plant(self, word: int, hist: int, table: int, row: Row) -> None:
        """Write the row that a word's lookup reads in one table."""
        index = int(word_keys(word, hist)[f"index{table}"])
        storage = self.predictor.gen_bank[word & 1].gen_table[table - 1]
        for name in ("lookup", "train"):
            getattr(storage, f"u_{name}_copy").ram[index].value = row.pack()
            self.model.rows[name, table, word & 1, index] = row

    def _check_slots(self) -> list[_TageStart]:
        """Compare both slots with the scalar lookups of their own starts."""
        dut = self.dut
        starts = []
        for slot, (packet_signal, saved_signal, window) in enumerate(
            (
                (dut.o_from_if_to_pd, dut.o_tage_slot_lookup, dut.s1_m),
                (dut.o_from_if_to_pd_2, dut.o_tage_slot_lookup_2, dut.s2_m),
            )
        ):
            packet = _unpack_struct(IF_TO_PD_FIELDS, int(packet_signal.value))
            if packet["sel_nop"]:
                continue
            pc = int(packet["program_counter"])
            number = int(window.value) & 0xFFFF_FFFF_FFFF_FFFF
            expected = self.captures[number].get(pc)
            context = f"slot {slot + 1} at {pc:#x}, lookup {number}"
            assert bool(int(dut.o_tage_slot_valid.value) >> slot & 1) == (
                expected is not None
            ), context
            if expected is None:
                assert not packet["tage_valid"], context
            else:
                saved = _unpack_struct(TAGE_LOOKUP_FIELDS, int(saved_signal.value))
                assert saved == expected, context
                matched = bool(_tage_matches(expected))
                last_parcel = pc if packet["sel_compressed"] else pc + 2
                fault = any(self.mem.read_fault(a)[0] for a in (pc, last_parcel))
                assert packet["fetch_fault"] == fault, context
                assert packet["tage_valid"] == (matched and not fault), context
                assert packet["tage_taken"] == expected["taken"], context
                self.seen["fault on a match"] += matched and fault
            owner = None if expected is None else self.capture_owners[number][pc]
            fault = bool(packet["fetch_fault"])
            starts.append(_TageStart(pc, slot, fault, expected, owner))
            self._count(slot, packet, number, expected)
        return starts

    def _count(
        self, slot: int, packet: dict[str, Any], number: int, expected: Lookup | None
    ) -> None:
        """Count the situations this instruction shows."""
        dut = self.dut
        name = f"slot {slot + 1}"
        if expected is None:
            self.seen[f"{name}: uncovered"] += 1
            return
        pc = int(packet["program_counter"])
        second_word = self.bases[number] != pc & ~3
        half = "upper" if pc & 2 else "lower"
        bank = pc >> 2 & 1
        self.seen[f"{name}: {half} half, bank {bank}, word {second_word + 1}"] += 1
        if not packet["sel_compressed"] and pc & 2:
            self.seen[
                f"{name}: native across {'windows' if second_word else 'words'}"
            ] += 1
        tables = _tage_matches(expected)
        if tables and not expected["taken"]:
            self.seen[f"{name}: tagged not taken"] += 1
        if expected["alt_tagged"]:
            self.seen[f"{name}: shorter alternate"] += 1
        if pc & 2:
            lower = _tage_matches(self.captures[number][pc & ~3])
            if lower and not tables:
                self.seen[f"{name}: only the lower half matches"] += 1
            if tables and not lower:
                self.seen[f"{name}: only the upper half matches"] += 1
            if tables and lower:
                self.seen[f"{name}: the lower half predicts the opposite"] += (
                    expected["taken"] != self.captures[number][pc & ~3]["taken"]
                )
        if not int(dut.q_count_ge2.value):
            source = "partial" if int(dut.q_count_eq1.value) else "empty"
            self.seen[f"{name}: {source} bypass"] += 1
            if int(dut.f1_collapsed_accept.value):
                self.seen[f"{name}: bypass of an unlaunched request"] += 1
            elif not int(dut.f1_pred_fresh_q.value):
                self.seen[f"{name}: bypass of a held lookup"] += 1
        else:
            windows = "two windows" if int(dut.s2_uses_meta1.value) else "one window"
            self.seen[f"{name}: queued, {windows}"] += 1
            queue = dut.u_parcel_queue
            if int(queue.tail_q.value) < int(queue.head_q.value):
                self.seen[f"{name}: wrapped queue"] += 1


def _tage_program(rng: random.Random, start: int, words: int) -> dict[int, int]:
    """Return random instructions by PC, mostly conditional branches."""
    program: dict[int, int] = {}
    pc = start
    while pc < start + 4 * words:
        instr = rng.choices(
            (COMPRESSED_BEQZ, BRANCH_INSTR, COMPRESSED_ADDIW, ADD_INSTR_A),
            weights=(5, 2, 2, 2),
        )[0]
        program[pc] = instr
        pc += 2 if instr & 3 != 3 else 4
    return program


def _program_words(program: Mapping[int, int]) -> dict[int, int]:
    """Return a program's memory words, with c.nop between instructions."""
    parcels: dict[int, int] = {}
    for pc, instr in program.items():
        parcels[pc] = instr & 0xFFFF
        if instr & 3 == 3:
            parcels[pc + 2] = instr >> 16
    return {
        pc & ~3: _word(
            lo=parcels.get(pc & ~3, COMPRESSED_NOP),
            hi=parcels.get(pc | 2, COMPRESSED_NOP),
        )
        for pc in parcels
    }


@cocotb.test()
async def test_tage_lookups_match_a_scalar_predictor(dut: Any) -> None:
    """Every delivered instruction carries and trains the lookup of its own start.

    Two short programs whose words share table rows run through random waits,
    stalls and redirects. Their branches train later, in order. Neighbouring
    branches have opposite outcomes, so entries are allocated, used and lost
    all the time.
    """
    rng = random.Random(0x1F5)
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    # PC bits 13 and 4 cancel in every table's index and change the tag.
    regions = (BASE_PC, BASE_PC ^ (1 << 13))
    program: dict[int, int] = {}
    for region in regions:
        program.update(_tage_program(rng, region, 12))
    stream = _TageStream(dut, _program_words(program))
    model, seen = stream.model, stream.seen
    hists = [rng.getrandbits(128) for _ in range(2)]
    waiting: list[_TageStart] = []
    gap_rate = stall_rate = train_rate = 0.0
    finished = False

    for clock in range(12000):
        if clock % 64 == 0:
            gap_rate = rng.choice((0.0, 0.0, 0.3, 0.6))
            stall_rate = rng.choice((0.0, 0.0, 0.4, 0.9))
            train_rate = rng.choice((0.0, 0.3, 1.0))
        redirect = None
        if finished or rng.random() < 0.05:
            redirect = rng.choice(list(program))
            seen["flush of a full queue"] += bool(int(dut.f0_stop_fetch.value))
            faulting = rng.choice(list(program)) & ~3
            stream.mem.faults = {faulting: (1, 1)} if rng.random() < 0.3 else {}

        training = None
        if waiting and rng.random() < train_rate:
            start = waiting.pop(0)
            lookup = start.saved
            tables = _tage_matches(lookup)
            bank = pc_word(start.pc) & 1
            for n in tables[:1]:
                row = model.row("train", n, bank, int(lookup[f"index{n}"]))
                lost = not row.valid or row.tag != lookup[f"tag{n}"]
                seen["provider lost before training"] += lost
                seen["provider lost to the other half"] += (
                    lost and row.tag == int(lookup[f"tag{n}"]) ^ 1
                )
            base = bool(start.pc & 4)
            taken = bool(start.pc >> 1 & 1) ^ bool(start.pc >> 4 & 1)
            taken ^= rng.random() < 0.3
            alternate = lookup["alt_tagged_taken"] if lookup["alt_tagged"] else base
            outcome = {
                "taken": taken,
                "mispredicted": taken != (lookup["taken"] if tables else base),
                "alt_taken": bool(alternate),
            }
            training = (start, outcome)

        accepted = await stream.clock(
            rng.choice(hists),
            valid=rng.random() >= gap_rate,
            stall=rng.random() < stall_rate,
            redirect=redirect,
            training=training,
            uncover=rng.randrange(1, 4) if rng.random() < 0.03 else 0,
        )
        if training is not None and model.allocated is not None:
            half = "upper" if start.pc & 2 else "lower"
            seen[f"{half} half allocated after a miss"] += not tables
        finished = any(start.pc not in program for start in accepted)
        for start in accepted:
            if start.lookup is None:
                continue
            if start.owner == start.pc:
                half = "upper" if start.pc & 2 else "lower"
                seen[f"{half} half predicted by its own entry"] += 1
            branch = program.get(start.pc) in (COMPRESSED_BEQZ, BRANCH_INSTR)
            if branch and not start.fault and len(waiting) < 32:
                waiting.append(start)

    for _ in range(2):
        await stream.clock(0, valid=False)
    read_row = predictor_row_reader(stream.predictor)
    for key, row in model.rows.items():
        assert read_row(*key) == row.pack(), key
    for event, count in sorted(seen.items()):
        dut._log.info("%6d  %s", count, event)

    required = {
        f"slot {slot}: {half} half, bank {bank}, word {word}"
        for slot in (1, 2)
        for half in ("lower", "upper")
        for bank in (0, 1)
        for word in (1, 2)
    }
    required |= {
        f"slot {slot}: {event}"
        for slot in (1, 2)
        for event in (
            "native across words",
            "native across windows",
            "empty bypass",
            "partial bypass",
            "bypass of a held lookup",
            "bypass of an unlaunched request",
            "queued, one window",
            "queued, two windows",
            "wrapped queue",
            "tagged not taken",
            "shorter alternate",
            "uncovered",
        )
    }
    required |= {
        "held by a stall",
        "flush of a full queue",
        "fault on a match",
        "lower half allocated after a miss",
        "upper half allocated after a miss",
        "lower half predicted by its own entry",
        "upper half predicted by its own entry",
        "provider lost before training",
    }
    if stream.halfword_key:
        required |= {
            "slot 1: only the lower half matches",
            "slot 1: only the upper half matches",
            "slot 2: only the lower half matches",
            "slot 2: only the upper half matches",
            "slot 1: the lower half predicts the opposite",
            "provider lost to the other half",
        }
    assert not (missing := sorted(event for event in required if not seen[event])), (
        missing
    )


@cocotb.test()
async def test_opposite_compressed_branches_of_one_word(dut: Any) -> None:
    """Two compressed branches of one word learn opposite directions.

    With the halfword key each of them misses, allocates and then hits an
    entry of its own. Without it the second branch's entry provides for both.
    """
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    for word_pc in (BASE_PC + 8, BASE_PC + 12):
        for lower_taken in (True, False):
            stream = _TageStream(
                dut,
                _program_words(
                    {word_pc: COMPRESSED_BEQZ, word_pc + 2: COMPRESSED_BEQZ}
                ),
            )
            key = stream.halfword_key
            word = pc_word(word_pc)
            hist = 0x5A5_0F0F * (1 + lower_taken)
            keys = word_keys(word, hist)
            for n in TABLES:
                stream.plant(word, hist, n, Row(0, 0, 0, 0))

            async def branches(
                stream: _TageStream = stream, hist: int = hist, word_pc: int = word_pc
            ) -> list[_TageStart]:
                """Fetch both branches: the lower one in slot 2, then the upper one."""
                starts = await stream.fetch(hist, word_pc - 2)
                assert [start.pc - word_pc for start in starts[:3]] == [-2, 0, 2]
                assert [start.slot for start in starts[:3]] == [0, 1, 0]
                return starts[1:3]

            # Both miss. Each saves its own tag in every table.
            lower, upper = await branches()
            for start, tag_flip in ((lower, 0), (upper, int(key))):
                assert not _tage_matches(start.saved)
                for n in TABLES:
                    assert start.saved[f"tag{n}"] == int(keys[f"tag{n}"]) ^ tag_flip

            # The lower branch allocates T1 and T2, and its T2 provider becomes useful.
            await stream.train(
                lower, taken=lower_taken, mispredicted=True, alt_taken=not lower_taken
            )
            lower, upper = await branches()
            assert _tage_matches(lower.saved) == [2, 1]
            assert lower.saved["taken"] == lower_taken
            assert _tage_matches(upper.saved) == ([] if key else [2, 1])
            await stream.train(
                lower, taken=lower_taken, mispredicted=False, alt_taken=not lower_taken
            )

            # With HALFWORD_KEY=1, upper allocates T1 and T3 (skipping useful T2);
            # without it, upper shares T2 as provider and allocates T3 and T4.
            await stream.train(
                upper, taken=not lower_taken, mispredicted=True, alt_taken=lower_taken
            )
            lower, upper = await branches()
            assert _tage_matches(upper.saved) == ([3, 1] if key else [4, 3, 2, 1])
            assert upper.saved["taken"] != lower_taken
            assert _tage_matches(lower.saved) == ([2] if key else [4, 3, 2, 1])
            assert (lower.saved["taken"] == lower_taken) == key
            if not key:
                continue

            # The lower branch mispredicts and takes the T3 (and T4) row before
            # the upper branch commits, so that commit leaves the T3 row alone.
            await stream.train(
                lower,
                taken=not lower_taken,
                mispredicted=True,
                alt_taken=lower_taken,
            )
            row = stream.model.row("train", 3, word & 1, int(keys["index3"]))
            assert row.valid and row.tag == keys["tag3"]
            await stream.train(
                upper, taken=not lower_taken, mispredicted=False, alt_taken=lower_taken
            )
            assert row == stream.model.row("train", 3, word & 1, int(keys["index3"]))
            lower, upper = await branches()
            assert _tage_matches(upper.saved) == [1]
            assert _tage_matches(lower.saved) == [4, 3, 2]
            assert lower.saved["taken"] != lower_taken
            assert lower.saved["alt_tagged_taken"] != lower_taken


@cocotb.test()
async def test_slot_two_predicts_from_its_own_halfword(dut: Any) -> None:
    """Slot 2's prediction is that of the halfword its instruction starts in.

    IF selects it for a compressed and for a native slot 1 before it knows
    which one applies. The branch's word has a T1 entry for its lower half and
    an opposite T2 entry for its upper half.
    """
    await _reset_dut(dut, boot_addr=BASE_PC, enable_bp=True)
    hist = 0xC3C3_1234
    for window_pc in (BASE_PC, BASE_PC + 4):
        for first_offset, first_instr in (
            (0, COMPRESSED_ADDIW),
            (2, COMPRESSED_ADDIW),
            (0, ADD_INSTR_A),
            (2, ADD_INSTR_A),
        ):
            first_pc = window_pc + first_offset
            branch_pc = first_pc + (2 if first_instr == COMPRESSED_ADDIW else 4)
            upper = bool(branch_pc & 2)
            for branch in (COMPRESSED_BEQZ, BRANCH_INSTR):
                for lower_taken in (True, False):
                    for stall in (0, 3):
                        stream = _TageStream(
                            dut,
                            _program_words({first_pc: first_instr, branch_pc: branch}),
                        )
                        key = stream.halfword_key
                        word = pc_word(branch_pc)
                        keys = word_keys(word, hist)
                        for n, tag_flip, taken in (
                            (1, 0, lower_taken),
                            (2, 1, not lower_taken),
                        ):
                            tag = int(keys[f"tag{n}"]) ^ tag_flip
                            ctr = 7 if taken else 0
                            stream.plant(word, hist, n, Row(1, tag, ctr, 0))
                        for n in (3, 4):
                            stream.plant(word, hist, n, Row(0, 0, 0, 0))

                        starts = await stream.fetch(hist, first_pc, stall=stall)
                        assert [start.pc for start in starts[:2]] == [
                            first_pc,
                            branch_pc,
                        ]
                        if starts[1].slot == 0:
                            # The branch's second parcel came with a later window.
                            assert branch == BRANCH_INSTR and not stall
                        lookup = starts[1].saved
                        own_entry = key and upper
                        assert _tage_matches(lookup) == ([2] if own_entry else [1])
                        assert lookup["taken"] == (lower_taken != own_entry)


async def _ghr_setup(dut: Any) -> None:
    """Map the test page, complete the scrub and clear both bimodal bits."""
    await _reset_dut(dut, enable_bp=True)
    dut.i_fetch_translation_active.value = 1
    dut.i_walk_req_ready.value = 1
    for _ in range(16):
        await _settle()
        if dut.o_walk_req_valid.value:
            break
        await _step(dut)
    assert dut.o_walk_req_valid.value
    vpn = int(dut.o_walk_vpn.value)
    assert vpn == BASE_PC >> 12
    await _step(dut)
    dut.i_walk_resp.value = _pack_struct(
        PTW_RESP_FIELDS, {"vpn": vpn, "ppn": vpn, "perm_r": 1, "perm_x": 1}
    )
    dut.i_walk_resp_valid.value = 1
    await _step(dut)
    dut.i_walk_resp_valid.value = 0
    for _ in range(260):
        await _step(dut)
    assert dut.o_fetch_pa_valid.value and not dut.o_fetch_fault0.value
    assert int(dut.o_fetch_pa0.value) == BASE_PC
    dut.i_dir_update_valid.value = 1
    for pc in (BASE_PC, BASE_PC + 4):
        dut.i_dir_update_idx.value = (pc >> 1) & 0x3FF
        for _ in range(4):
            await _step(dut)
    dut.i_dir_update_valid.value = 0
    await _step(dut)


async def _ghr_window(dut: Any, first: int, second: int) -> None:
    """Launch an empty, translated window, then present its tagged response."""
    _drive_window(dut, word0=NOP_INSTR, valid=0)
    await _recover_to_complete_entry(dut, BASE_PC)
    for _ in range(8):
        if dut.o_fetch_pa_valid.value:
            break
        await _step(dut)
    assert dut.o_fetch_pa_valid.value
    await _launch_empty_fetch(dut, BASE_PC)
    _drive_window(dut, word0=first, word1=second, served_pc=BASE_PC)
    await _settle()


# bne x0, x0, +16. Both the branch and its target are on the mapped page.
_GHR_BRANCH = 0x00001863


def _base_direction(dut: Any, slot: int) -> bool:
    """Return the PC-only direction of the slot that holds the branch.

    Only the branch's bit matters when no shorter tagged entry matches.
    An invalid second slot can show the next fetch's bimodal prediction.
    """
    return bool((int(dut.o_tage_base_taken.value) >> slot) & 1)


async def _ghr_train_opposite(dut: Any, slot: int, raw: bool) -> None:
    """Hold the PC counter fixed across two opposite TAGE redirects."""
    pc = BASE_PC + 4 * slot
    await _train_btb(dut, pc=pc, target=pc + 16, repeats=2 if raw else 1)
    if not raw:
        await _train_btb(dut, pc=pc, target=pc + 16, taken=False, repeats=1)
    keys = word_keys(pc_word(pc), 0)
    for t in range(4):
        storage = dut.u_tage_predictor.gen_bank[slot].gen_table[t]
        idx = int(keys[f"index{t + 1}"])
        entry = Row(1, int(keys["tag1"]), 2 if raw else 5, 0).pack() if t == 0 else 0
        storage.u_lookup_copy.ram[idx].value = entry
        storage.u_train_copy.ram[idx].value = entry
    loop_set = loop_extract_set(int(keys["index1"]), int(keys["tag1"]))
    dut.u_tage_predictor.gen_loop.u_loop_predictor.gen_bank[slot].set_ram[
        loop_set
    ].value = 0

    for _ in range(2):
        await _ghr_window(
            dut,
            ADD_INSTR_A if slot else _GHR_BRANCH,
            _GHR_BRANCH if slot else NOP_INSTR,
        )
        pkt = _read_packet(dut, slot2=bool(slot))
        assert not pkt["sel_nop"] and pkt["program_counter"] == pc
        assert pkt["tage_valid"] and pkt["tage_taken"] != raw
        assert pkt["btb_predicted_taken"] == raw
        assert _base_direction(dut, slot) == raw
        dut.i_pd_accept.value = 1
        await _step(dut)
        dut.i_pd_accept.value = 0
        dut.i_pd_q_cond_branch.value = 1 << slot
        dut.i_pd_redirect.value = 1
        dut.i_pd_redirect_slot2.value = slot
        dut.i_pd_redirect_taken.value = int(not raw)
        dut.i_pd_redirect_target.value = pc + (4 if raw else 16)
        _drive_window(dut, word0=NOP_INSTR, valid=0)
        await _step(dut)
        dut.i_pd_redirect.value = 0
        dut.i_pd_redirect_slot2.value = 0
        dut.i_pd_q_cond_branch.value = 0
        for _ in range(3):
            await _step(dut)


@cocotb.test()
@cocotb.parametrize(slot=(0, 1))
async def test_ghr_training_once_per_live_pd_branch(dut: Any, slot: int) -> None:
    """A held branch trains once. A flush discards the pending update."""
    await _ghr_setup(dut)
    # Install a matching entry so even training without allocation writes it.
    await _ghr_train_opposite(dut, slot, raw=True)
    writes = dut.u_fetch_btb_2w.ghr_s2_we_q
    for flush in (False, True):
        await _ghr_window(
            dut,
            ADD_INSTR_A if slot else _GHR_BRANCH,
            _GHR_BRANCH if slot else NOP_INSTR,
        )
        branch = _read_packet(dut, slot2=bool(slot))
        assert not branch["sel_nop"] and branch["program_counter"] == BASE_PC + 4 * slot
        assert branch["tage_valid"] and not branch["btb_predicted_taken"]
        dut.i_pd_accept.value = 1
        await _step(dut)

        # PD presents the decoded branch one cycle after acceptance.
        dut.i_pd_accept.value = 0
        _drive_window(dut, word0=NOP_INSTR, valid=0)
        dut.i_pd_q_cond_branch.value = 1 << slot
        _drive_pipeline_ctrl(dut, {"stall": not flush, "flush": flush})
        await _step(dut)
        assert int(writes.value) == 0
        if flush:
            dut.i_pd_q_cond_branch.value = 0
            _drive_pipeline_ctrl(dut, {})

        # Keep the stalled decode live through both training stages.
        # Only the first presentation may write the branch's bank.
        await _step(dut)
        assert int(writes.value) == (0 if flush else 1 << slot)
        await _step(dut)
        assert int(writes.value) == 0
        dut.i_pd_q_cond_branch.value = 0
        _drive_pipeline_ctrl(dut, {})


@cocotb.test()
@cocotb.parametrize(slot=(0, 1), raw=(False, True))
async def test_ghr_pc_only_alternate_and_usefulness(
    dut: Any, slot: int, raw: bool
) -> None:
    """Opposite steering must leave a lone correct provider useful in either slot."""
    await _ghr_setup(dut)
    await _ghr_train_opposite(dut, slot, raw)
    pc = BASE_PC + 4 * slot
    await _ghr_window(
        dut, ADD_INSTR_A if slot else _GHR_BRANCH, _GHR_BRANCH if slot else NOP_INSTR
    )
    assert int(dut.o_pc.value) == (BASE_PC + 8 if raw else pc + 16)
    _drive_pipeline_ctrl(dut, {"stall": 1})
    for queued in (False, True):
        await _settle()
        assert bool(dut.f1_push_valid.value) != queued
        pkt = _read_packet(dut, slot2=bool(slot))
        assert not pkt["sel_nop"] and pkt["program_counter"] == pc
        assert not pkt["bp_dir_taken"] and pkt["btb_predicted_taken"] != raw
        assert _base_direction(dut, slot) == raw
        if not queued:
            await _step(dut)
            _drive_window(dut, word0=NOP_INSTR, valid=0)

    # Replay the FTQ payload on IF's training pins. The history bench
    # separately checks the real FTQ write, retirement and alternate mux.
    assert int(dut.o_tage_slot_valid.value) & (1 << slot)
    saved = int((dut.o_tage_slot_lookup_2 if slot else dut.o_tage_slot_lookup).value)
    lookup = _unpack_struct(TAGE_LOOKUP_FIELDS, saved)
    assert _tage_matches(lookup) == [1] and not lookup["alt_tagged"]
    assert lookup["taken"] != raw
    alternate = int(_base_direction(dut, slot))
    # Start the loop table empty, including when a previous test trained
    # this PC. A correct provider needs no new loop entry.
    predictor = dut.u_tage_predictor
    assert int(predictor.LOOP_PRED_EN.value)
    loop_set = loop_extract_set(int(lookup["index1"]), int(lookup["tag1"]))
    loop_tag = loop_extract_tag(int(lookup["index1"]), int(lookup["tag1"]))
    for bank in range(2):
        predictor.gen_loop.u_loop_predictor.gen_bank[bank].set_ram[loop_set].value = 0
    read_loop = predictor_loop_reader(predictor)
    _drive_pipeline_ctrl(dut, {})
    await _step(dut)
    dut.i_tage_train_lookup.value = saved
    dut.i_tage_train_bank.value = slot
    dut.i_tage_train_alt_taken.value = alternate
    dut.i_tage_train_taken.value = int(not raw)
    dut.i_tage_train_valid.value = 1
    await _step(dut)
    dut.i_tage_train_valid.value = 0
    await _step(dut)
    storage = dut.u_tage_predictor.gen_bank[slot].gen_table[0]
    for copy in (storage.u_lookup_copy, storage.u_train_copy):
        row = Row.unpack(int(copy.ram[int(lookup["index1"])].value))
        assert row == Row(1, int(lookup["tag1"]), 1 if raw else 6, 1)
    assert read_loop(slot, loop_set) == 0

    # Train three retired instances with the same saved lookup. The first
    # actual direction agrees with the PC-only alternate but disagrees with
    # the final direction. Two consecutive hits must see the pending write.
    model = ScalarTage(
        bool(int(dut.TAGE_HALFWORD_KEY.value)),
        predictor_row_reader(predictor),
        read_loop_row=read_loop,
        read_use_alt=predictor_use_alt_reader(predictor),
    )
    for actual in (raw, not raw, not raw):
        missed = actual != bool(lookup["taken"])
        model.train(
            lookup, slot, taken=actual, mispredicted=missed, alt_taken=bool(alternate)
        )
        dut.i_tage_train_valid.value = 1
        dut.i_tage_train_taken.value = int(actual)
        dut.i_tage_train_mispredicted.value = int(missed)
        await _step(dut)
    dut.i_tage_train_valid.value = 0
    dut.i_tage_train_mispredicted.value = 0
    await _step(dut)
    way0, way1 = model.loop_row(slot, loop_set)
    assert way0.valid and way0.tag == loop_tag and way0.cur == 2
    assert read_loop(slot, loop_set) == (way0.pack() | (way1.pack() << LOOP_ENTRY_BITS))
    assert read_loop(1 - slot, loop_set) == 0


@cocotb.test()
async def test_ghr_suppressed_w0_keeps_priority_over_promoted_w1(dut: Any) -> None:
    """W1 steers, but only W0 carries the PC-only prediction."""
    await _ghr_setup(dut)
    await _ghr_train_opposite(dut, 1, False)
    await _ghr_train_opposite(dut, 0, True)
    await _ghr_window(dut, _GHR_BRANCH, _GHR_BRANCH)
    assert int(dut.o_pc.value) == BASE_PC + 4 + 16
    assert int(dut.f1_btb_pos.value) == 2 and dut.f1_btb_taken_raw.value
    assert int(dut.o_tage_base_taken.value) == 0b01
    # Two controls drain separately. Check W1's bit again as a live start.
    _check_fetch_slots(dut, (BASE_PC, _GHR_BRANCH))
    assert not _read_packet(dut)["btb_predicted_taken"]
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, valid=0)
    await _settle()
    _check_fetch_slots(dut, (BASE_PC + 4, _GHR_BRANCH))
    assert _read_packet(dut)["btb_predicted_taken"]
    assert not (int(dut.o_tage_base_taken.value) & 1)


@cocotb.test()
async def test_ghr_slot2_miss_uses_raw_bimodal(dut: Any) -> None:
    """A slot-2 tag miss steps a matching entry even with PD fallback off."""
    await _ghr_setup(dut)
    await _ghr_train_opposite(dut, 1, True)
    pc = BASE_PC + 4
    storage = dut.u_tage_predictor.gen_bank[1].gen_table[0]
    idx = int(word_keys(pc_word(pc), 0)["index1"])
    storage.u_lookup_copy.ram[idx].value = 0
    storage.u_train_copy.ram[idx].value = 0
    dut.i_dir_update_valid.value = 1
    dut.i_dir_update_idx.value = (pc >> 1) & 0x3FF
    dut.i_dir_update_taken.value = 1
    for _ in range(4):
        await _step(dut)
    dut.i_dir_update_valid.value = 0
    await _step(dut)

    await _ghr_window(dut, ADD_INSTR_A, _GHR_BRANCH)
    pkt = _read_packet(dut, slot2=True)
    assert not pkt["sel_nop"] and not pkt["tage_valid"]
    assert not pkt["btb_predicted_taken"]
    assert pkt["bp_dir_taken"] == bool(dut.SLOT2_BIMODAL.value)
    dut.i_pd_accept.value = 1
    await _step(dut)
    dut.i_pd_accept.value = 0
    dut.i_pd_q_cond_branch.value = 2
    _drive_window(dut, word0=NOP_INSTR, valid=0)
    await _step(dut)
    dut.i_pd_q_cond_branch.value = 0
    for _ in range(3):
        await _step(dut)
    # The raw T sample weakens the strong NT entry, so W1 steers again.
    await _ghr_window(dut, ADD_INSTR_A, _GHR_BRANCH)
    assert int(dut.o_pc.value) == pc + 16
    assert _read_packet(dut, slot2=True)["btb_predicted_taken"]


@cocotb.test()
async def test_ghr_suppressed_base_validates_its_own_start(dut: Any) -> None:
    """A rejected PC-only W0 blocks W1 and cannot mark a stale start."""
    await _ghr_setup(dut)
    await _ghr_train_opposite(dut, 0, True)
    await _train_btb(dut, pc=BASE_PC + 4, target=BASE_PC + 20)
    # W0 is suppressed. W1 steers and validates, but W0 was an ALU op.
    await _ghr_window(dut, ADD_INSTR_A, _GHR_BRANCH)
    assert _read_packet(dut, slot2=True)["btb_predicted_taken"]
    assert int(dut.o_tage_base_taken.value) == 0
    # Replace W0 with a compressed control while its BTB size stays native.
    await _ghr_window(dut, _word(lo=COMPRESSED_BEQZ, hi=COMPRESSED_NOP), _GHR_BRANCH)
    assert not _read_packet(dut)["sel_nop"]
    assert not (int(dut.o_tage_base_taken.value) & 1)
    await _ghr_window(dut, _GHR_BRANCH, _GHR_BRANCH)
    _drive_window(
        dut, word0=_GHR_BRANCH, word1=_GHR_BRANCH, served_pc=BASE_PC, fault0=1
    )
    await _settle()
    assert _read_packet(dut)["fetch_fault"]
    assert not (int(dut.o_tage_base_taken.value) & 1)


@cocotb.test()
async def test_f0_ghr_override_strong_confidence_and_pc_only_base_taken(
    dut: Any,
) -> None:
    """F0 GHR override requires 2-sample confirmation, tracks GHR, and preserves PC-only base_taken."""
    branch_pc = BASE_PC
    hist_a = 0x00A5_3C1F
    hist_b = 0x005A_C3E0

    mem = _SimpleFetchMem(
        {
            branch_pc: BRANCH_INSTR,
            branch_pc + 4: NOP_INSTR,
            branch_pc + 8: NOP_INSTR,
            BRANCH_TARGET: ADD_INSTR_A,
            BRANCH_TARGET + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=branch_pc, enable_bp=True)

    # Wait for the 256-cycle reset scrub of the F0 GHR override table to finish.
    assert int(dut.u_fetch_btb_2w.ghr_scrub_active_q.value) == 1
    for _ in range(260):
        await _step(dut)
    assert int(dut.u_fetch_btb_2w.ghr_scrub_active_q.value) == 0

    # Train bimodal (fetch_dir_4b) down to StronglyNotTaken for branch_pc so
    # the bimodal bit cannot mask the PC-only BTB result.
    dut.i_dir_update_valid.value = 1
    dut.i_dir_update_idx.value = (branch_pc >> 1) & 0x3FF
    dut.i_dir_update_taken.value = 0
    for _ in range(4):
        await _step(dut)
    dut.i_dir_update_valid.value = 0
    await _step(dut)

    # Install a conditional branch into the fast BTB, then step it down to
    # WeaklyNotTaken (2'b01) so the PC-only BTB counter predicts not-taken.
    await _train_btb(
        dut, pc=branch_pc, target=BRANCH_TARGET, taken=True, jump=False, repeats=1
    )
    await _train_btb(
        dut, pc=branch_pc, target=BRANCH_TARGET, taken=False, jump=False, repeats=1
    )

    # Helper to plant a TAGE Table-1 entry for (branch_pc, hist) predicting taken/not-taken.
    def plant_tage_t1(hist: int, *, valid: int, taken: bool) -> None:
        word = pc_word(branch_pc)
        keys = word_keys(word, hist)
        row = Row(valid, int(keys["tag1"]), 7 if taken else 0, 0)
        storage = dut.u_tage_predictor.gen_bank[word & 1].gen_table[0]
        idx = int(keys["index1"])
        storage.u_lookup_copy.ram[idx].value = row.pack()
        storage.u_train_copy.ram[idx].value = row.pack()
        for t in (1, 2, 3):
            st = dut.u_tage_predictor.gen_bank[word & 1].gen_table[t]
            ti = int(keys[f"index{t + 1}"])
            st.u_lookup_copy.ram[ti].value = 0
            st.u_train_copy.ram[ti].value = 0

    async def visit_branch(
        hist: int, *, pd_redirect: bool, expect_f0_steer: bool, expect_base_taken: bool
    ) -> None:
        dut.i_tage_hist.value = hist
        dut.i_itt_hist.value = hist
        await _recover_to_complete_entry(dut, branch_pc)
        # One extra cycle so u_fetch_btb_2w's local fold flops reflect hist.
        dut.i_pd_accept.value = 0
        dut.i_pd_redirect.value = 0
        dut.i_pd_q_cond_branch.value = 0
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _step(dut)

        # Launch F0 request at branch_pc (valid=1 lets F0 launch immediately).
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        await _settle()
        mem.capture_request(dut)
        assert int(dut.o_pc.value) == branch_pc
        await _step(dut)

        # Next cycle: o_pc reflects F0 fast-BTB steering; present branch window at F1
        # and accept into PD on this clock edge.
        next_pc = int(dut.o_pc.value)
        if expect_f0_steer:
            assert next_pc == BRANCH_TARGET, f"expected F0 steer, got {next_pc:#x}"
        else:
            assert next_pc == branch_pc + 8, f"expected sequential +8, got {next_pc:#x}"

        mem.present(dut, valid=1)
        dut.i_pd_accept.value = 1
        await _settle()
        pkt = _read_packet(dut, slot2=False)
        assert not pkt["sel_nop"] and pkt["program_counter"] == branch_pc
        assert pkt["btb_predicted_taken"] is expect_f0_steer
        assert bool(int(dut.o_tage_base_taken.value) & 1) is expect_base_taken
        await _step(dut)

        # Cycle after PD accept: drive PD decode outputs (and optional redirect)
        # to train the tagged F0 GHR table.
        dut.i_pd_accept.value = 0
        dut.i_pd_q_cond_branch.value = 0b01
        dut.i_pd_redirect.value = int(pd_redirect)
        dut.i_pd_redirect_taken.value = 1
        dut.i_pd_redirect_target.value = BRANCH_TARGET
        dut.i_pd_redirect_slot2.value = 0
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _step(dut)

        # Clear PD training inputs and let the 2-stage GHR training write commit.
        dut.i_pd_redirect.value = 0
        dut.i_pd_q_cond_branch.value = 0
        for _ in range(3):
            await _step(dut)

    # 1. A PD redirect when tage_valid == 0 must NOT allocate a GHR entry.
    plant_tage_t1(hist_a, valid=0, taken=True)
    await visit_branch(
        hist_a, pd_redirect=True, expect_f0_steer=False, expect_base_taken=False
    )
    await visit_branch(
        hist_a, pd_redirect=True, expect_f0_steer=False, expect_base_taken=False
    )

    # 2. First TAGE-hit PD redirect under hist_a allocates WeaklyTaken (2'b10):
    #    must NOT override F0 yet on the next visit.
    plant_tage_t1(hist_a, valid=1, taken=True)
    await visit_branch(
        hist_a, pd_redirect=True, expect_f0_steer=False, expect_base_taken=False
    )
    # 3. Second visit confirms WeaklyTaken -> StronglyTaken (2'b11).
    await visit_branch(
        hist_a, pd_redirect=True, expect_f0_steer=False, expect_base_taken=False
    )
    # 4. Third visit under hist_a: strong entry overrides NT BTB counter to TAKEN,
    #    while the branch's PC-only bit o_tage_base_taken[0] stays 0.
    await visit_branch(
        hist_a, pd_redirect=False, expect_f0_steer=True, expect_base_taken=False
    )
    # 5. Under distinct history hist_b, tag/index miss -> falls back to NT BTB counter.
    plant_tage_t1(hist_b, valid=0, taken=False)
    await visit_branch(
        hist_b, pd_redirect=False, expect_f0_steer=False, expect_base_taken=False
    )
    # 6. One TAGE disagreement (taken=False) under hist_a steps 2'b11 -> 2'b10 and
    #    immediately disarms the override on the following visit.
    plant_tage_t1(hist_a, valid=1, taken=False)
    await visit_branch(
        hist_a, pd_redirect=True, expect_f0_steer=True, expect_base_taken=False
    )
    await visit_branch(
        hist_a, pd_redirect=False, expect_f0_steer=False, expect_base_taken=False
    )


@cocotb.test()
async def test_f0_ghr_override_invalidate_scrub_and_jump_protection(
    dut: Any,
) -> None:
    """i_btb_invalidate arms the scrub sweep and jumps never accept GHR overrides."""
    branch_pc = BASE_PC
    hist = 0x0012_3456

    mem = _SimpleFetchMem(
        {
            branch_pc: BRANCH_INSTR,
            branch_pc + 4: NOP_INSTR,
            BRANCH_TARGET: ADD_INSTR_A,
            BRANCH_TARGET + 4: ADD_INSTR_B,
        }
    )
    await _reset_dut(dut, boot_addr=branch_pc, enable_bp=True)
    for _ in range(260):
        await _step(dut)
    assert int(dut.u_fetch_btb_2w.ghr_scrub_active_q.value) == 0

    # Directly train a strong NT (2'b00) GHR entry for (branch_pc, hist) via
    # a TAGE-hit NT conditional branch, then reinstall the same PC as a JAL
    # jump and confirm the jump still steers taken.
    await _train_btb(
        dut, pc=branch_pc, target=BRANCH_TARGET, taken=True, jump=False, repeats=2
    )
    word = pc_word(branch_pc)
    keys = word_keys(word, hist)
    row_nt = Row(1, int(keys["tag1"]), 0, 0)
    storage = dut.u_tage_predictor.gen_bank[word & 1].gen_table[0]
    idx = int(keys["index1"])
    storage.u_lookup_copy.ram[idx].value = row_nt.pack()
    storage.u_train_copy.ram[idx].value = row_nt.pack()

    dut.i_tage_hist.value = hist
    dut.i_itt_hist.value = hist
    for _ in range(2):
        await _recover_to_complete_entry(dut, branch_pc)
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _step(dut)
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
        await _settle()
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut, valid=1)
        dut.i_pd_accept.value = 1
        await _step(dut)
        dut.i_pd_accept.value = 0
        dut.i_pd_q_cond_branch.value = 0b01
        dut.i_pd_redirect.value = 1
        dut.i_pd_redirect_taken.value = 0
        dut.i_pd_redirect_target.value = branch_pc + 4
        _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
        await _step(dut)
        dut.i_pd_redirect.value = 0
        dut.i_pd_q_cond_branch.value = 0
        for _ in range(3):
            await _step(dut)

    # Confirm the conditional branch is now overridden to NT (sequential +8).
    await _recover_to_complete_entry(dut, branch_pc)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    await _step(dut)
    assert int(dut.o_pc.value) == branch_pc + 8

    # Overwrite the fast-BTB entry as a jump (is_jump=1): the strong NT GHR
    # entry at the exact same PC+GHR must NOT suppress the jump's steering.
    await _train_btb(
        dut, pc=branch_pc, target=BRANCH_TARGET, taken=True, jump=True, repeats=2
    )
    await _recover_to_complete_entry(dut, branch_pc)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET

    # Trigger i_btb_invalidate: scrub must arm immediately and clear the entry.
    dut.i_btb_invalidate.value = 1
    await _step(dut)
    dut.i_btb_invalidate.value = 0
    await _step(dut)
    assert int(dut.u_fetch_btb_2w.ghr_scrub_active_q.value) == 1
    for _ in range(265):
        await _step(dut)
    assert int(dut.u_fetch_btb_2w.ghr_scrub_active_q.value) == 0

    # Re-install conditional branch as taken: scrubbed GHR table must not override.
    await _train_btb(
        dut, pc=branch_pc, target=BRANCH_TARGET, taken=True, jump=False, repeats=2
    )
    await _recover_to_complete_entry(dut, branch_pc)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=0)
    await _step(dut)
    _drive_window(dut, word0=NOP_INSTR, word1=NOP_INSTR, served_pc=0, valid=1)
    await _settle()
    await _step(dut)
    assert int(dut.o_pc.value) == BRANCH_TARGET


@cocotb.test()
async def test_live_reset_drops_stalled_windows_and_partial_instructions(
    dut: Any,
) -> None:
    """Replace buffered code with a different stream at an odd halfword."""
    old = _SimpleFetchMem(
        {
            BASE_PC: _word(lo=COMPRESSED_NOP, hi=ADD_INSTR_A & 0xFFFF),
            BASE_PC + 4: _word(lo=ADD_INSTR_A >> 16, hi=ADD_INSTR_B & 0xFFFF),
            BASE_PC + 8: _word(lo=ADD_INSTR_B >> 16, hi=COMPRESSED_ADDIW),
        }
    )
    await _reset_dut(dut)
    await _launch_empty_fetch(dut, BASE_PC)
    old.pending_pc = BASE_PC
    old.present(dut)
    await _settle()
    _check_fetch_slots(dut, (BASE_PC, COMPRESSED_NOP), (BASE_PC + 2, ADD_INSTR_A))
    old.capture_request(dut)
    await _step(dut)
    assert int(dut.q_count_eq1.value)  # first half of ADD_INSTR_B

    # Reset with the missing half in flight. Restart at the same PC and
    # hold PD until the queue tells fetch to stop.
    old.present(dut)
    _drive_pipeline_ctrl(dut, {"reset": 1})
    await _step(dut)
    assert not int(dut.f1_carry_hi_q.value)
    _drive_pipeline_ctrl(dut, {})
    await _launch_empty_fetch(dut, BASE_PC)
    old.pending_pc = BASE_PC
    _drive_pipeline_ctrl(dut, {"stall": 1})
    for _ in range(8):
        old.present(dut)
        await _settle()
        _check_fetch_slots(dut, (BASE_PC, COMPRESSED_NOP), (BASE_PC + 2, ADD_INSTR_A))
        if int(dut.f0_launch.value):
            old.capture_request(dut)
        await _step(dut)
        if int(dut.q_stop_fetch.value):
            break
    assert int(dut.q_stop_fetch.value)

    # A second single-edge reset at the stop threshold changes the boot
    # address. Neither the head nor any later metadata may survive it.
    boot = BRANCH_TARGET + 2
    dut.i_boot_addr.value = boot
    _drive_pipeline_ctrl(dut, {"reset": 1, "stall": 1})
    await _step(dut)
    _drive_pipeline_ctrl(dut, {})
    await _launch_empty_fetch(dut, boot)
    assert not int(dut.q_stop_fetch.value)

    # Both native ADDIs have upper halves that alone would be C.JR or
    # C.JALR. The 14-byte stride puts each transition at every line offset.
    tile = [COMPRESSED_NOP, COMPRESSED_ADDIW, 0x8082_0413, 0x9082_0493, COMPRESSED_NOP]
    stream = tile * 32
    image = bytearray(boot % 4)
    expected = []
    for instr in stream + [NOP_INSTR]:
        expected.append(((boot & ~3) + len(image), instr))
        image.extend(instr.to_bytes(4 if instr & 3 == 3 else 2, "little"))
    mem = _SimpleFetchMem(
        {
            (boot & ~3) + i: int.from_bytes(image[i : i + 4], "little")
            for i in range(0, len(image), 4)
        }
    )
    mem.pending_pc = boot
    index = 0
    pairs = set()
    expanded = {COMPRESSED_NOP: NOP_INSTR, COMPRESSED_ADDIW: COMPRESSED_ADDIW_EXPANDED}
    for cycle in range(500):
        stall = cycle % 11 in (3, 4, 5)
        _drive_pipeline_ctrl(dut, {"stall": stall})
        mem.present(dut, valid=int(cycle % 7 != 2))
        await _settle()
        first, second = _read_packet(dut), _read_packet(dut, slot2=True)
        count = int(not first["sel_nop"]) + int(not second["sel_nop"])
        _check_fetch_slots(dut, *expected[index : index + count])
        for slot, packet in enumerate((first, second)[:count]):
            pc, raw = expected[index + slot]
            assert packet["bp_dir_idx"] == pc >> 1 & 1023
            # Slot 1 expands its compressed instruction in PD. IF already
            # supplies the expanded second instruction beside its parcel.
            if slot == 1:
                assert packet["effective_instr"] == expanded.get(raw, raw)
        if int(dut.f0_launch.value):
            mem.capture_request(dut)
        if not stall:
            index += count
            if count == 2:
                pairs.add((first["sel_compressed"], second["sel_compressed"]))
        await _step(dut)
        if index >= len(stream):
            break
    assert index >= len(stream), index
    assert len(pairs) == 4, pairs
