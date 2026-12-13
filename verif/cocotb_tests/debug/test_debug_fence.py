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

"""Check BRAM and cached code patches within Debug-Mode program-buffer commands."""

from collections import deque
from dataclasses import dataclass
import os
from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from encoders.instruction_encode import (
    Funct3,
    enc_b,
    enc_fence_i,
    enc_i,
    enc_i_jalr,
    enc_j,
    enc_r,
    enc_s,
)
from cocotb_tests.debug.jtag_dtm import (
    INSN_FENCE_I,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    load,
    store,
)
from cocotb_tests.debug.test_debug import DDR_SCRATCH_ADDR, _reset
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    cpu_clock,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)


@cocotb.test()
@takes_last_edge
async def test_debug_fence(dut: Any) -> None:
    """A fence drains both mirror words and invalidates a warm Normal fetch."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=4)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()
    patch = 0x1E000
    await dm.write_mem(patch, 8, addi(5, 0, 1) | (addi(5, 5, 2) << 32))
    await dm.write_mem(patch + 8, 4, 0x00008067)  # ret
    await dm.write_gpr(dm.S0, patch)
    await dm.write_gpr(dm.S1, addi(5, 0, 17) | (addi(5, 5, 23) << 32))
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    soc = dut.cpu_and_memory_subsystem.soc
    asynchronous = bool(os.environ.get("FROST_CPU_PERIOD_PS"))

    async def hold_mirror() -> None:
        for _ in range(200000):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if (
                int(soc.dbg_bram_store.value)
                and int(soc.dbg_bram_store_addr.value) == patch
            ):
                break
        else:
            raise AssertionError("program-buffer patch store did not arrive")
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_we.value = 0
        dut.i_instr_mem_en.value = 1
        waited = False
        for _ in range(96):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert not int(hart.fence_i_sync_done.value), (
                "fence passed an outstanding mirror"
            )
            if asynchronous:
                # The store holds B before the serializer can request a fence.
                assert not int(soc.local_resp_valid.value), (
                    "store response passed an outstanding mirror"
                )
                waited |= not int(soc.debug_store_done.value)
            else:
                waited |= bool(int(hart.fence_i_sync_req.value))
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_en.value = 0
        assert waited, "store drain or fence did not wait for the stalled mirror"
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(hart.fence_i_sync_done.value):
                assert int(soc.slice_all_done.value) and not int(
                    soc.slice_req_valid.value
                )
                return
        raise AssertionError("fence did not complete after mirror release")

    observer = cocotb.start_soon(hold_mirror())
    call_patch = (dm.S0 << 15) | (1 << 7) | 0x67  # jalr ra, 0(s0)
    # The first call warms fetch after GO. The second executes both patched words.
    await dm.exec_progbuf(
        [call_patch, store(dm.S1, dm.S0, 8), INSN_FENCE_I, call_patch]
    )
    await observer
    assert (await dm.read_gpr(5)) == 40, "stale instruction word survived FENCE.I"
    await ClockCycles(dut.i_clk, 10)


@cocotb.test()
@takes_last_edge
async def test_debug_fence_cached_patch(dut: Any) -> None:
    """A Debug-Mode fence publishes a patch after warming the L1I."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=4)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()

    patch = DDR_SCRATCH_ADDR
    await dm.write_mem(patch, 8, addi(5, 0, 1) | (addi(5, 5, 2) << 32))
    await dm.write_mem(patch + 8, 4, 0x00008067)
    await dm.write_gpr(dm.S0, patch)
    await dm.write_gpr(dm.S1, addi(5, 0, 17) | (addi(5, 5, 23) << 32))
    call_patch = (dm.S0 << 15) | (1 << 7) | 0x67
    await dm.exec_progbuf(
        [call_patch, store(dm.S1, dm.S0, 8), INSN_FENCE_I, call_patch]
    )
    assert (await dm.read_gpr(5)) == 40, "stale cached instructions survived FENCE.I"
    await ClockCycles(dut.i_clk, 10)


_BRAM_PATCH_ADDR = 0x1E000
_BRAM_QUEUE_BASE = 0x1E010
_BRAM_CASE_ADDR = 0x1E100
_BRAM_SLED_BASE = 0x1E200
_BRAM_SLED_COUNT = 96
_BRAM_SLED_END = _BRAM_SLED_BASE + (_BRAM_SLED_COUNT * 4)
_BRAM_RESULTS_ADDR = 0x1E400

_INSN_OLD0 = addi(5, 0, 1)
_INSN_OLD4 = addi(5, 5, 2)
_INSN_NEW0 = addi(5, 0, 17)
_INSN_NEW4 = addi(5, 5, 23)
_INSN_RET = 0x00008067
_INSN_POISON0 = addi(5, 0, 2047)
_INSN_POISON4 = addi(5, 5, 2047)
_POISON_DWORD = _INSN_POISON0 | (_INSN_POISON4 << 32)
_SW_NOP = 0x00000013


@dataclass
class _SiblingTrial:
    """Timing and outcome of one two-store sibling-mirror trial."""

    order: tuple[int, int]
    backlog: int
    k: int
    store1_push_cycle: int | None = None
    store1_fifo_occ: int = 0
    store1_inflight: int = 0
    store2_port_b_cycle: int | None = None
    d3_cycle: int | None = None
    d4_cycle: int | None = None
    phase: str | None = None
    poisoned_d4: bool = False
    poison_consumed: bool = False
    imem_write_data: int | None = None
    result_x5: int | None = None


class _MirrorPhaseMonitor:
    """Track debug_slice_writer mirror phases and dual-port BRAM collisions."""

    def __init__(self, dut: Any, inject_poison: bool) -> None:
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.writer = self.soc.u_slice_writer
        self.fifo = self.writer.u_req_fifo
        self.dmem = self.soc.data_memory
        self.inject_poison = inject_poison
        self.patch_word0 = _BRAM_PATCH_ADDR >> 2
        self.patch_word1 = (_BRAM_PATCH_ADDR + 4) >> 2
        self.patch_dword = _BRAM_PATCH_ADDR >> 3
        self.results_word = _BRAM_RESULTS_ADDR >> 2
        self.active_order: tuple[int, int] = (0, 4)
        self.active_backlog: int = 0
        self.next_k: int = 0
        self.sweep_phase = "IDLE"
        self.restore_seen = 0
        self.inject_trials: list[_SiblingTrial] = []
        self.current_trial: _SiblingTrial | None = None
        self.fifo_shadow: deque[tuple[str, _SiblingTrial | None]] = deque()
        self.reqs_accepted = 0
        self.imem_writes = 0
        self.exact_d4_collisions = 0
        self.in_window_collisions = 0
        self._running = False
        self._task: Any = None

    def begin_sweep(self, order: tuple[int, int], backlog: int, k_start: int) -> None:
        """Configure metadata for the next Debug-Mode sweep."""
        self.active_order = order
        self.active_backlog = backlog
        self.next_k = k_start
        self.sweep_phase = "RESTORE"
        self.restore_seen = 0
        self.current_trial = None

    def start(self) -> None:
        """Start the clock-edge monitor task."""
        self._running = True
        self._task = cocotb.start_soon(self._run())

    async def stop(self) -> None:
        """Stop the monitor task cleanly."""
        self._running = False
        if self._task is not None:
            await self._task
            self._task = None

    def _sample(self) -> dict[str, int]:
        return {
            "div4": int(self.dut.i_clk_div4.value),
            "req_valid": int(self.writer.i_req_valid.value),
            "req_ready": int(self.writer.o_req_ready.value),
            "req_mirror": int(self.writer.i_req_mirror.value),
            "req_word": int(self.writer.i_req_word_addr.value),
            "req_data": int(self.writer.i_req_data.value),
            "fifo_occ": int(self.fifo.write_occupancy.value),
            "req_cnt": int(self.writer.req_count_q.value),
            "done_cnt": int(self.writer.done_count_core.value),
            "state": int(self.writer.state_q.value),
            "port_busy": int(self.writer.i_port_busy.value),
            "imem_we": int(self.writer.o_imem_we.value),
            "port_a_addr": int(self.writer.o_port_a_byte_addr.value),
            "port_a_data": int(self.writer.o_port_a_data.value),
            "b_we": int(self.dmem.i_port_b_byte_write_enable.value),
            "a_word": int(self.dmem.port_a_word_address.value),
            "b_word": int(self.dmem.port_b_word_address.value),
        }

    async def _run(self) -> None:
        await ReadOnly()
        prev = self._sample()
        cycle = 0
        while self._running:
            await RisingEdge(self.dut.i_clk)
            cycle += 1
            need_poison = False

            # 1. Core-domain slice_writer push (same i_clk edge as BRAM Port B write).
            if prev["req_valid"] and prev["req_ready"]:
                self.reqs_accepted += 1
                off1, off2 = self.active_order
                word1 = self.patch_word0 if off1 == 0 else self.patch_word1
                word2 = self.patch_word0 if off2 == 0 else self.patch_word1
                if prev["req_mirror"] and prev["req_word"] in (
                    self.patch_word0,
                    self.patch_word1,
                ):
                    if self.sweep_phase == "RESTORE":
                        self.restore_seen += 1
                        if self.restore_seen >= 2:
                            self.sweep_phase = "TRIAL_S1"
                        self.fifo_shadow.append(("other", None))
                    elif self.sweep_phase == "TRIAL_S1" and prev["req_word"] == word1:
                        inflight = (prev["req_cnt"] - prev["done_cnt"]) & 0xFF
                        rec = _SiblingTrial(
                            order=self.active_order,
                            backlog=self.active_backlog,
                            k=self.next_k,
                            store1_push_cycle=cycle,
                            store1_fifo_occ=prev["fifo_occ"],
                            store1_inflight=inflight,
                        )
                        self.next_k += 1
                        self.current_trial = rec
                        self.inject_trials.append(rec)
                        self.sweep_phase = "TRIAL_S2"
                        self.fifo_shadow.append(("store1", rec))
                    elif (
                        self.sweep_phase == "TRIAL_S2"
                        and prev["req_word"] == word2
                        and self.current_trial is not None
                    ):
                        if prev["b_we"] != 0 and prev["b_word"] == self.patch_dword:
                            self.current_trial.store2_port_b_cycle = cycle
                        self.sweep_phase = "WAIT_RESULT"
                        self.fifo_shadow.append(("store2", self.current_trial))
                    else:
                        self.fifo_shadow.append(("other", None))
                elif prev["req_mirror"] and prev["req_word"] >= self.results_word:
                    if self.sweep_phase == "WAIT_RESULT":
                        self.sweep_phase = "RESTORE"
                        self.restore_seen = 0
                    self.fifo_shadow.append(("other", None))
                else:
                    self.fifo_shadow.append(("other", None))

            await ReadOnly()
            now = self._sample()

            # 2. div4-domain FSM transitions & data_memory Port A read/collision check.
            if prev["div4"] == 0 and now["div4"] == 1:
                head_kind, head_rec = (
                    self.fifo_shadow[0] if self.fifo_shadow else ("empty", None)
                )
                if prev["state"] == 0 and now["state"] == 1:
                    if head_kind == "store1" and head_rec is not None:
                        head_rec.d3_cycle = cycle
                elif prev["state"] == 1 and not prev["port_busy"] and now["state"] == 2:
                    same_word_b_now = (
                        prev["b_we"] != 0 and prev["b_word"] == prev["a_word"]
                    )
                    if head_kind == "store1" and head_rec is not None:
                        head_rec.d4_cycle = cycle
                        s2_cyc = head_rec.store2_port_b_cycle
                        if same_word_b_now or s2_cyc == cycle:
                            head_rec.phase = "colliding_d4"
                            self.exact_d4_collisions += 1
                            if self.inject_poison:
                                head_rec.poisoned_d4 = True
                                need_poison = True
                        elif (
                            s2_cyc is not None
                            and head_rec.d3_cycle is not None
                            and head_rec.d3_cycle <= s2_cyc < cycle
                        ):
                            head_rec.phase = "in_window"
                            self.in_window_collisions += 1
                        elif s2_cyc is not None and s2_cyc < cycle:
                            head_rec.phase = "before"
                        else:
                            head_rec.phase = "after"
                if prev["imem_we"] == 1:
                    self.imem_writes += 1
                    if self.fifo_shadow:
                        pop_kind, pop_rec = self.fifo_shadow.popleft()
                        if pop_kind == "store1" and pop_rec is not None:
                            pop_rec.imem_write_data = prev["port_a_data"]
                            poison_exp = (
                                _INSN_POISON4
                                if pop_rec.order[0] == 4
                                else _INSN_POISON0
                            )
                            pop_rec.poison_consumed = (
                                pop_rec.poisoned_d4
                                and prev["port_a_data"] == poison_exp
                            )

            if need_poison:
                # D5 is 4 i_clk cycles away; corrupt Port A's colliding read response before MirrorWrite consumes it.
                await FallingEdge(self.dut.i_clk)
                self.dmem.o_port_a_read_data.value = Immediate(_POISON_DWORD)

            prev = now


async def _write_bram_words(dm: DebugModule, base_addr: int, words: list[int]) -> None:
    """Write a sequence of 32-bit words into BRAM via 64-bit progbuf stores."""
    padded = list(words)
    if len(padded) & 1:
        padded.append(_SW_NOP)
    await dm.write_gpr(dm.S0, base_addr)
    for idx in range(0, len(padded), 2):
        dword = (padded[idx] & 0xFFFFFFFF) | ((padded[idx + 1] & 0xFFFFFFFF) << 32)
        await dm.write_gpr(dm.S1, dword)
        await dm.exec_progbuf([store(dm.S1, dm.S0, 8), addi(dm.S0, dm.S0, 8)])


async def _install_sibling_mirror_helper(dm: DebugModule) -> None:
    """Install the Debug-Mode delay sled and two-store runner in low BRAM."""
    # Patch word 2 holds ret so jalr x1, s0 executes offsets 0 and 4 and returns.
    await _write_bram_words(dm, _BRAM_PATCH_ADDR + 8, [_INSN_RET, _SW_NOP])

    # Fill 96 consecutive dependent xor t1, t1, t1 words at _BRAM_SLED_BASE.
    await dm.write_gpr(dm.S0, _BRAM_SLED_BASE)
    await dm.write_gpr(dm.S1, _BRAM_SLED_END)
    await dm.write_gpr(10, enc_r(0, 6, 6, Funct3.XOR, 6))
    await dm.exec_progbuf(
        [
            store(10, dm.S0, 4, 0),
            addi(dm.S0, dm.S0, 4),
            enc_fence_i(),
            enc_b(dm.S1, dm.S0, Funct3.BLT, -12),
        ]
    )
    sled_tail = [
        enc_r(0, 6, 12, Funct3.ADD_SUB, 30),  # 0x00: add t5, a2, t1
        enc_b(0, 31, Funct3.BEQ, 8),  # 0x04: beqz t6, +8 -> 0x0C (skip sw on warmup)
        enc_s(11, 30, Funct3.WORD, 0),  # 0x08: sw a1, 0(t5) (Store 2)
        enc_i_jalr(0, 1, 0),  # 0x0C: ret
    ]
    await _write_bram_words(dm, _BRAM_SLED_END, sled_tail)

    run_case_words = [
        enc_s(19, 8, Funct3.WORD, 0),  # 0x00: sw s3, 0(s0) (old0)
        enc_s(20, 8, Funct3.WORD, 4),  # 0x04: sw s4, 4(s0) (old4)
        enc_fence_i(),  # 0x08: fence.i
        enc_i(0, 0, Funct3.ADD_SUB, 6),  # 0x0C: addi t1, x0, 0
        enc_i(0, 0, Funct3.ADD_SUB, 31),  # 0x10: addi t6, x0, 0 (warmup mode)
        enc_i(-(_BRAM_SLED_COUNT * 4), 16, Funct3.ADD_SUB, 28),  # 0x14: t3 = sled_base
        enc_i_jalr(0, 28, 1),  # 0x18: warm entire sled L1I lines
        enc_i(1, 0, Funct3.ADD_SUB, 31),  # 0x1C: addi t6, x0, 1 (live Store 2)
        enc_i(2, 14, Funct3.SLL, 28),  # 0x20: slli t3, a4, 2
        enc_r(0x20, 28, 16, Funct3.ADD_SUB, 28),  # 0x24: sub t3, a6, t3
        enc_i(0, 29, Funct3.ADD_SUB, 30),  # 0x28: addi t5, t4, 0 (phase p)
        enc_b(0, 30, Funct3.BEQ, 12),  # 0x2C: beqz t5, +12 -> 0x38
        enc_i(-1, 30, Funct3.ADD_SUB, 30),  # 0x30: addi t5, t5, -1
        enc_b(0, 30, Funct3.BNE, -4),  # 0x34: bnez t5, -4 -> 0x30
        enc_r(0, 30, 10, Funct3.ADD_SUB, 10),  # 0x38: add a0, a0, t5 (phase sync)
        enc_r(0, 30, 18, Funct3.ADD_SUB, 18),  # 0x3C: add s2, s2, t5 (phase sync)
        enc_b(0, 13, Funct3.BEQ, 32),  # 0x40: beqz a3, +32 -> 0x60
        enc_i(1, 0, Funct3.ADD_SUB, 30),  # 0x44: addi t5, x0, 1
        enc_b(30, 13, Funct3.BEQ, 20),  # 0x48: beq a3, t5, +20 -> 0x5C
        enc_s(21, 10, Funct3.WORD, 32),  # 0x4C: sw s5, 32(a0)
        enc_s(21, 10, Funct3.WORD, 24),  # 0x50: sw s5, 24(a0)
        enc_s(21, 10, Funct3.WORD, 16),  # 0x54: sw s5, 16(a0)
        enc_s(21, 10, Funct3.WORD, 8),  # 0x58: sw s5, 8(a0)
        enc_s(21, 10, Funct3.WORD, 0),  # 0x5C: sw s5, 0(a0)
        enc_b(0, 14, Funct3.BLT, 20),  # 0x60: blt a4, x0, +20 -> 0x74
        enc_s(9, 18, Funct3.WORD, 0),  # 0x64: sw s1, 0(s2) (Store 1)
        enc_i_jalr(0, 28, 1),  # 0x68: jalr ra, t3, 0
        enc_j(0, 16),  # 0x6C: j +16 -> 0x7C
        _SW_NOP,  # 0x70: nop
        enc_s(9, 18, Funct3.WORD, 0),  # 0x74: sw s1, 0(s2) (zero-gap Store 1)
        enc_s(11, 12, Funct3.WORD, 0),  # 0x78: sw a1, 0(a2) (zero-gap Store 2)
        enc_fence_i(),  # 0x7C: fence.i
        enc_i_jalr(0, 8, 1),  # 0x80: jalr ra, s0, 0
        enc_s(5, 17, Funct3.WORD, 0),  # 0x84: sw x5, 0(a7)
        enc_i(4, 17, Funct3.ADD_SUB, 17),  # 0x88: addi a7, a7, 4
        enc_i(1, 14, Funct3.ADD_SUB, 14),  # 0x8C: addi a4, a4, 1
        enc_b(15, 14, Funct3.BLT, -144),  # 0x90: blt a4, a5, -144 -> 0x00
        enc_i_jalr(0, 22, 0),  # 0x94: jalr x0, s6, 0
    ]
    await _write_bram_words(dm, _BRAM_CASE_ADDR, run_case_words)
    await dm.fence_i()
    # Set sweep-invariant arguments once.
    await dm.write_gpr(10, _BRAM_QUEUE_BASE)
    await dm.write_gpr(16, _BRAM_SLED_END)
    await dm.write_gpr(19, _INSN_OLD0)
    await dm.write_gpr(20, _INSN_OLD4)
    await dm.write_gpr(21, _SW_NOP)
    await dm.write_gpr(23, _BRAM_CASE_ADDR)


async def _run_sibling_sweep(
    dm: DebugModule,
    mon: _MirrorPhaseMonitor,
    order: tuple[int, int],
    backlog: int,
    k_start: int,
    k_end: int,
    phase_p: int = 0,
) -> list[_SiblingTrial]:
    """Execute one calibrated Debug-Mode sweep and return recorded trial metadata."""
    off1, off2 = order
    val1 = _INSN_NEW0 if off1 == 0 else _INSN_NEW4
    val2 = _INSN_NEW0 if off2 == 0 else _INSN_NEW4
    k_start_u64 = k_start & 0xFFFFFFFFFFFFFFFF
    await dm.write_gpr(dm.S0, _BRAM_PATCH_ADDR)
    await dm.write_gpr(dm.S1, val1)
    await dm.write_gpr(11, val2)
    await dm.write_gpr(12, _BRAM_PATCH_ADDR + off2)
    await dm.write_gpr(13, backlog)
    await dm.write_gpr(14, k_start_u64)
    await dm.write_gpr(15, k_end)
    await dm.write_gpr(17, _BRAM_RESULTS_ADDR)
    await dm.write_gpr(18, _BRAM_PATCH_ADDR + off1)
    await dm.write_gpr(29, phase_p)

    start_idx = len(mon.inject_trials)
    mon.begin_sweep(order, backlog, k_start)
    await dm.exec_progbuf([enc_i_jalr(0, 23, 22)])
    await dm.fence_i()

    sweep_trials = mon.inject_trials[start_idx:]
    expected_count = k_end - k_start
    if len(sweep_trials) != expected_count:
        raise RuntimeError(
            f"UNDECIDED: expected {expected_count} sibling-store trials for "
            f"order={order} backlog={backlog}, saw {len(sweep_trials)}"
        )

    read_indices: set[int]
    if expected_count <= 4:
        read_indices = set(range(expected_count))
    else:
        read_indices = {0, len(sweep_trials) - 1}
        for want_phase in ("before", "colliding_d4", "after"):
            for idx, rec in enumerate(sweep_trials):
                if rec.phase == want_phase:
                    read_indices.add(idx)
                    if want_phase != "colliding_d4":
                        break

    await dm.write_gpr(dm.S0, _BRAM_RESULTS_ADDR)
    for idx in sorted(read_indices):
        await dm.exec_progbuf([load(dm.S1, dm.S0, 4, imm=idx * 4, unsigned=True)])
        sweep_trials[idx].result_x5 = await dm.read_gpr(dm.S1)
    return sweep_trials


@cocotb.test(
    expect_fail=True,
    skip=bool(os.environ.get("FROST_CPU_PERIOD_PS")),
)
@takes_last_edge
async def test_debug_mirror_sibling_store_phases_sync(dut: Any) -> None:
    """Siblings stored around MirrorRead corrupt the earlier half in common-clock mode."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()

    await _install_sibling_mirror_helper(dm)

    mon = _MirrorPhaseMonitor(dut, inject_poison=True)
    mon.start()

    sweeps = (
        (0, -1, 10, (0, 1)),
        (1, 10, 26, (0, 1)),
        (5, 50, 66, (0, 1)),
    )
    all_trials: list[_SiblingTrial] = []
    for order in ((0, 4), (4, 0)):
        for backlog, k_start, k_end, phases_p in sweeps:
            group_trials: list[_SiblingTrial] = []
            for p_idx in phases_p:
                group_trials.extend(
                    await _run_sibling_sweep(
                        dm, mon, order, backlog, k_start, k_end, phase_p=p_idx
                    )
                )
                seen_phases = {t.phase for t in group_trials}
                if {"before", "colliding_d4", "after"}.issubset(seen_phases):
                    break
            all_trials.extend(group_trials)

    await mon.stop()
    await ClockCycles(dut.i_clk, 16)

    soc = dut.cpu_and_memory_subsystem.soc
    if int(soc.u_slice_writer.o_all_done.value) != 1:
        raise RuntimeError("UNDECIDED: debug_slice_writer never reached o_all_done")
    if mon.fifo_shadow:
        raise RuntimeError(
            f"UNDECIDED: {len(mon.fifo_shadow)} slice_writer requests unpopped"
        )

    # Verify precondition coverage across both orders and all FIFO backlogs.
    zero_gap = [t for t in all_trials if t.backlog == 0 and t.k == -1]
    min_spacing = [
        (t.order, t.store2_port_b_cycle - t.store1_push_cycle, t.phase, t.d4_cycle)
        for t in zero_gap
        if t.store1_push_cycle is not None and t.store2_port_b_cycle is not None
    ]
    cocotb.log.info(f"Minimum CPU 0-gap Debug-Mode sw spacing: {min_spacing}")

    missing_msg: str | None = None
    for order in ((0, 4), (4, 0)):
        for backlog in (0, 1, 5):
            group = [t for t in all_trials if t.order == order and t.backlog == backlog]
            phases = {t.phase for t in group}
            occs = {t.store1_fifo_occ for t in group}
            inflights = {t.store1_inflight for t in group}
            colliders = [t for t in group if t.phase == "colliding_d4"]
            deltas = [
                (
                    t.k,
                    (t.store2_port_b_cycle or 0) - (t.store1_push_cycle or 0),
                    (t.d3_cycle or 0) - (t.store1_push_cycle or 0),
                    (t.d4_cycle or 0) - (t.store1_push_cycle or 0),
                    t.phase,
                )
                for t in group[:16]
            ]
            cocotb.log.info(
                f"order={order} backlog={backlog}: phases={sorted(str(p) for p in phases)}, "
                f"fifo_occs={sorted(occs)}, inflight={sorted(inflights)}, "
                f"sample_deltas={deltas}, "
                f"colliders={[(t.k, t.store1_push_cycle, t.d4_cycle, t.store2_port_b_cycle, hex(t.imem_write_data or 0), t.result_x5) for t in colliders]}"
            )
            if backlog == 0 and 0 not in occs and missing_msg is None:
                missing_msg = (
                    f"UNDECIDED: order={order} backlog=0 missed fifo_occ==0 ({occs})"
                )
            if (
                backlog == 1
                and 1 not in occs
                and 1 not in inflights
                and missing_msg is None
            ):
                missing_msg = f"UNDECIDED: order={order} backlog=1 missed queued request ({occs}, {inflights})"
            if backlog == 5 and not any(o >= 2 for o in occs) and missing_msg is None:
                missing_msg = f"UNDECIDED: order={order} backlog=5 missed multiple queued requests ({occs})"
            if (
                not {"before", "colliding_d4", "after"}.issubset(phases)
                and missing_msg is None
            ):
                missing_msg = f"UNDECIDED: order={order} backlog={backlog} missed phases ({phases})"
            if not all(t.poison_consumed for t in colliders) and missing_msg is None:
                missing_msg = f"UNDECIDED: order={order} backlog={backlog} colliding read did not reach imem"

    if missing_msg is not None:
        raise RuntimeError(missing_msg)

    if mon.reqs_accepted != mon.imem_writes:
        raise RuntimeError(
            f"UNDECIDED: mirror completion mismatch accepted={mon.reqs_accepted} imem_writes={mon.imem_writes}"
        )
    checked = [t for t in all_trials if t.result_x5 is not None]
    if not checked:
        raise RuntimeError(
            "UNDECIDED: no sampled results read back from results buffer"
        )
    non_colliding_bad = [
        t for t in checked if t.phase != "colliding_d4" and t.result_x5 != 40
    ]
    if non_colliding_bad:
        raise RuntimeError(
            f"UNDECIDED: unexpected non-colliding failure: {non_colliding_bad[0]}"
        )
    stale = [t for t in checked if t.result_x5 != 40]
    assert not stale, (
        f"colliding MirrorRead left one half stale in {len(stale)} cases; "
        f"example order={stale[0].order} backlog={stale[0].backlog} k={stale[0].k} x5={stale[0].result_x5}"
    )


@cocotb.test(skip=not bool(os.environ.get("FROST_CPU_PERIOD_PS")))
@takes_last_edge
async def test_debug_mirror_sibling_store_phases_async(dut: Any) -> None:
    """Asynchronous CPU clock serializes Debug-Mode stores and prevents MirrorRead collision."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=2)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()

    await _install_sibling_mirror_helper(dm)

    mon = _MirrorPhaseMonitor(dut, inject_poison=True)
    mon.start()

    all_trials: list[_SiblingTrial] = []
    for order in ((0, 4), (4, 0)):
        for backlog in (0, 1, 5):
            all_trials.extend(await _run_sibling_sweep(dm, mon, order, backlog, -1, 2))

    await mon.stop()
    await ClockCycles(dut.i_clk, 16)

    soc = dut.cpu_and_memory_subsystem.soc
    if not all_trials:
        raise RuntimeError("UNDECIDED: no async sibling-store trials recorded")
    if int(soc.u_slice_writer.o_all_done.value) != 1:
        raise RuntimeError("UNDECIDED: debug_slice_writer never reached o_all_done")
    assert mon.reqs_accepted == mon.imem_writes
    assert mon.exact_d4_collisions == 0 and mon.in_window_collisions == 0
    for t in all_trials:
        assert t.store1_fifo_occ == 0 and t.store1_inflight == 0, (
            f"unexpected queued FIFO entry under ASYNC_CPU_CLOCK=1: {t}"
        )
        assert t.d4_cycle is not None and t.store2_port_b_cycle is not None
        assert t.store2_port_b_cycle > t.d4_cycle, (
            f"Store 2 bypassed MirrorRead in async mode: {t}"
        )
        assert t.result_x5 == 40, f"bad instruction result x5={t.result_x5} in {t}"
