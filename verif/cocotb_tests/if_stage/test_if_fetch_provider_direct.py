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

"""Coupled if_stage + direct cached fetch_provider tests for the xRET hint."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

CLOCK_PERIOD_NS = 10

NOP_INSTR = 0x0000_0013  # addi x0, x0, 0
MRET_INSTR = 0x3020_0073
SRET_INSTR = 0x1020_0073
TARGET_INSTR = 0x1110_0513  # addi a0, zero, 0x111

XRET_OPCODES = (MRET_INSTR, SRET_INSTR)


def _pack_line(words: list[int]) -> int:
    assert len(words) == 8
    val = 0
    for idx, word in enumerate(words):
        val |= (word & 0xFFFF_FFFF) << (32 * idx)
    return val


def _encode_jal(offset: int, rd: int = 0) -> int:
    """Encode RV32I/RV64I JAL rd, offset."""
    assert (offset & 1) == 0 and -(1 << 20) <= offset < (1 << 20)
    imm = offset & 0x1F_FFFF
    return (
        (((imm >> 20) & 0x1) << 31)
        | (((imm >> 1) & 0x3FF) << 21)
        | (((imm >> 11) & 0x1) << 20)
        | (((imm >> 12) & 0xFF) << 12)
        | ((rd & 0x1F) << 7)
        | 0x6F
    )


def _clear_inputs(dut: Any, *, boot_addr: int) -> None:
    dut.i_rst.value = 0
    dut.i_boot_addr.value = boot_addr
    dut.i_disable_branch_prediction.value = 0
    dut.i_stall.value = 0
    dut.i_trap_taken.value = 0
    dut.i_mret_taken.value = 0
    dut.i_trap_target.value = 0
    dut.i_branch_taken.value = 0
    dut.i_branch_target.value = 0
    dut.i_pd_redirect.value = 0
    dut.i_pd_redirect_taken.value = 0
    dut.i_pd_redirect_target.value = 0
    dut.i_pd_redirect_ras_push.value = 0
    dut.i_pd_redirect_ras_pop.value = 0
    dut.i_fence_i_flush.value = 0
    dut.i_fence_i_target.value = 0
    dut.i_btb_invalidate.value = 0
    dut.i_btb_update.value = 0
    dut.i_btb_update_pc.value = 0
    dut.i_btb_update_target.value = 0
    dut.i_btb_update_taken.value = 0
    dut.i_btb_update_compressed.value = 0
    dut.i_btb_update_call.value = 0
    dut.i_btb_update_return.value = 0
    dut.i_btb_update_jump.value = 0
    # Bare mode so cached DDR addresses (0x8000_xxxx) resolve immediately.
    dut.i_fetch_translation_active.value = 0
    dut.i_fetch_priv_u.value = 0
    dut.i_fetch_asid.value = 0
    dut.i_tlb_invalidate.value = 0
    dut.i_walk_req_ready.value = 1
    dut.i_walk_resp_valid.value = 0
    dut.i_walk_resp_fault_kind.value = 0
    dut.i_walk_resp_vpn.value = 0
    dut.i_walk_resp_ppn.value = 0
    dut.i_walk_resp_level.value = 0
    dut.i_walk_resp_perm_r.value = 0
    dut.i_walk_resp_perm_w.value = 0
    dut.i_walk_resp_perm_x.value = 0
    dut.i_walk_resp_perm_u.value = 0
    dut.i_walk_resp_perm_d.value = 0
    dut.i_walk_resp_perm_g.value = 0
    dut.i_walk_resp_pbmt.value = 0
    dut.i_line_req_ready.value = 1
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0
    dut.i_line_resp_id.value = 0
    dut.i_line_resp_rdata.value = 0


async def _step(dut: Any) -> None:
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")


async def _reset_dut(dut: Any, *, boot_addr: int) -> None:
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut, boot_addr=boot_addr)
    dut.i_rst.value = 1
    for _ in range(3):
        await _step(dut)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")


class _LineResponder:
    """Deterministic per-line latency model on the L1I line port."""

    def __init__(
        self,
        mem_lines: dict[int, int],
        latencies: dict[int, int],
        default_latency: int = 2,
    ) -> None:
        self.mem_lines = mem_lines
        self.latencies = latencies
        self.default_latency = default_latency
        self.nop_line = _pack_line([NOP_INSTR] * 8)
        self.cycle = 0
        self.seq = 0
        self.pending: list[tuple[int, int, int, int]] = []  # (due, seq, id, addr)
        self.requests: list[tuple[int, int]] = []  # (id, addr)
        self.responses: list[tuple[int, int]] = []  # (id, addr)

    def tick(self, dut: Any) -> None:
        """Sample requests and drive one due response for the upcoming clock edge."""
        self.cycle += 1
        dut.i_line_resp_valid.value = 0
        dut.i_line_resp_error.value = 0

        due = [entry for entry in self.pending if entry[0] <= self.cycle]
        if due:
            entry = min(due)
            self.pending.remove(entry)
            _, _, rid, raddr = entry
            dut.i_line_resp_valid.value = 1
            dut.i_line_resp_id.value = rid
            dut.i_line_resp_rdata.value = self.mem_lines.get(raddr, self.nop_line)
            self.responses.append((rid, raddr))

        if int(dut.o_line_req_valid.value) and int(dut.i_line_req_ready.value):
            req_id = int(dut.o_line_req_id.value)
            req_addr = int(dut.o_line_req_addr.value)
            lat = self.latencies.get(req_addr, self.default_latency)
            self.pending.append((self.cycle + lat, self.seq, req_id, req_addr))
            self.seq += 1
            self.requests.append((req_id, req_addr))

    def is_inflight(self, addr: int) -> bool:
        return any(entry[3] == addr for entry in self.pending)

    def has_responded(self, addr: int) -> bool:
        return any(raddr == addr for _, raddr in self.responses)


def _emitted_pc_instr(dut: Any, want_pc: int) -> int | None:
    for slot in (1, 2):
        if (
            int(getattr(dut, f"o_s{slot}_valid").value)
            and int(getattr(dut, f"o_s{slot}_pc").value) == want_pc
        ):
            assert int(getattr(dut, f"o_s{slot}_fault").value) == 0
            return int(getattr(dut, f"o_s{slot}_instr").value)
    return None


@cocotb.test()
@cocotb.parametrize(xret_opcode=XRET_OPCODES)
async def test_plain_xret_borrows_opposite_engine(dut: Any, xret_opcode: int) -> None:
    """Plain xRET redirect still borrows the idle opposite engine behind a slow fill."""
    source_line = 0x8000_0200  # parity 0
    blocker_line = 0x8000_0220  # parity 1, prefetched after source_line
    target_line = 0x8000_0420  # parity 1, same parity as blocker_line

    mem_lines = {
        source_line: _pack_line([xret_opcode] + [NOP_INSTR] * 7),
        target_line: _pack_line([TARGET_INSTR] + [NOP_INSTR] * 7),
    }
    responder = _LineResponder(mem_lines, {blocker_line: 80}, default_latency=2)
    await _reset_dut(dut, boot_addr=source_line)

    xret_published = False
    xret_sent = False
    saw_xret_retarget = False
    got_target: int | None = None

    for _ in range(120):
        dut.i_mret_taken.value = 0
        dut.i_trap_target.value = 0

        if (
            not xret_published
            and int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == (source_line >> 2)
        ):
            xret_published = True

        if xret_sent and not saw_xret_retarget:
            assert int(dut.o_pc.value) == target_line
            assert int(dut.o_fetch_redirect.value) == 1
            assert int(dut.o_fetch_cached_retarget.value) == 1
            if hasattr(dut, "o_fetch_xret_retarget"):
                assert int(dut.o_fetch_xret_retarget.value) == 1
            saw_xret_retarget = True

        got = _emitted_pc_instr(dut, target_line)
        if got is not None:
            got_target = got
            break

        if (
            xret_published
            and not xret_sent
            and int(dut.u_fp.xret_seen_q.value) == 1
            and responder.is_inflight(blocker_line)
            and (int(dut.u_fp.fill_busy_q.value) == 0b10)
        ):
            dut.i_mret_taken.value = 1
            dut.i_trap_target.value = target_line
            xret_sent = True

        responder.tick(dut)
        await _step(dut)

    assert xret_published, "xRET window never published"
    assert xret_sent and saw_xret_retarget, "xRET redirect never fired"
    assert got_target == TARGET_INSTR, f"got {got_target:#x}, want {TARGET_INSTR:#x}"
    assert not responder.has_responded(blocker_line), (
        "plain xRET target waited for blocker_line instead of borrowing engine 0"
    )
    target_ids = [rid for rid, addr in responder.requests if addr == target_line]
    assert target_ids == [0], f"expected borrowed engine 0, got {target_ids}"


@cocotb.test()
@cocotb.parametrize(xret_opcode=XRET_OPCODES)
async def test_pd_redirect_leaves_xret_hint_for_xret_redirect(
    dut: Any, xret_opcode: int
) -> None:
    """An intervening PD redirect leaves the xRET hint for the xRET's own redirect."""
    source_line = 0x8000_0200  # parity 0
    blocker_line = 0x8000_0220  # parity 1, slow unrelated fill on engine 1
    pd_target_line = 0x8000_0320  # parity 1, missing behind blocker_line
    xret_target_line = 0x8000_0420  # parity 1, same parity as blocker_line

    mem_lines = {
        source_line: _pack_line([xret_opcode] + [NOP_INSTR] * 7),
        pd_target_line: _pack_line([NOP_INSTR] * 8),
        xret_target_line: _pack_line([TARGET_INSTR] + [NOP_INSTR] * 7),
    }
    responder = _LineResponder(mem_lines, {blocker_line: 80}, default_latency=2)
    await _reset_dut(dut, boot_addr=source_line)

    xret_published = False
    pd_sent = False
    pd_retarget_seen = False
    pd_post_checked = False
    pd_wait_cycles = 0
    xret_sent = False
    got_target: int | None = None

    for _ in range(140):
        dut.i_pd_redirect.value = 0
        dut.i_pd_redirect_taken.value = 0
        dut.i_pd_redirect_target.value = 0
        dut.i_mret_taken.value = 0
        dut.i_trap_target.value = 0

        if (
            not xret_published
            and int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == (source_line >> 2)
        ):
            xret_published = True

        if pd_sent and not pd_retarget_seen:
            assert int(dut.o_pc.value) == pd_target_line
            assert int(dut.o_fetch_redirect.value) == 1
            assert int(dut.o_fetch_cached_retarget.value) == 1
            if hasattr(dut, "o_fetch_xret_retarget"):
                assert int(dut.o_fetch_xret_retarget.value) == 0
            pd_retarget_seen = True
        elif pd_retarget_seen and not pd_post_checked:
            assert int(dut.u_fp.xret_seen_q.value) == 1, (
                "PD redirect spent xret_seen_q before the xRET redirect arrived"
            )
            assert int(dut.u_fp.xret_refill_priority_q.value) == 0, (
                "PD redirect armed xret_refill_priority_q"
            )
            pd_post_checked = True

        got = _emitted_pc_instr(dut, xret_target_line)
        if got is not None:
            got_target = got
            break

        if (
            xret_published
            and not pd_sent
            and int(dut.u_fp.xret_seen_q.value) == 1
            and responder.is_inflight(blocker_line)
            and (int(dut.u_fp.fill_busy_q.value) == 0b10)
        ):
            dut.i_pd_redirect.value = 1
            dut.i_pd_redirect_taken.value = 1
            dut.i_pd_redirect_target.value = pd_target_line
            pd_sent = True
        elif pd_post_checked and not xret_sent:
            # Give the PD target a few cycles to prove it does NOT borrow engine 0.
            assert not int(dut.u_fp.borrow_demand.value), (
                "PD redirect borrowed opposite engine using the xRET hint"
            )
            pd_wait_cycles += 1
            if pd_wait_cycles == 3:
                assert not any(addr == pd_target_line for _, addr in responder.requests)
                dut.i_mret_taken.value = 1
                dut.i_trap_target.value = xret_target_line
                xret_sent = True

        responder.tick(dut)
        await _step(dut)

    assert xret_published and pd_retarget_seen and pd_post_checked and xret_sent
    assert got_target == TARGET_INSTR, f"got {got_target:#x}, want {TARGET_INSTR:#x}"
    assert not responder.has_responded(blocker_line), (
        "xRET target waited for blocker_line instead of borrowing engine 0"
    )
    target_ids = [rid for rid, addr in responder.requests if addr == xret_target_line]
    assert target_ids == [0], f"expected borrowed engine 0, got {target_ids}"


@cocotb.test()
@cocotb.parametrize(xret_opcode=XRET_OPCODES)
async def test_f1_resteer_leaves_xret_hint_for_xret_redirect(
    dut: Any, xret_opcode: int
) -> None:
    """An intervening F1 false-BTB resteer leaves the xRET hint for the xRET redirect."""
    source_line = 0x8000_0200  # parity 0: word0=xRET, word2=NOP (falsely trained)
    false_btb_pc = 0x8000_0208
    false_btb_target = 0x8000_0300  # parity 0
    blocker_line = 0x8000_0220  # parity 1, prefetched after source_line
    xret_target_line = 0x8000_0420  # parity 1, same parity as blocker_line

    mem_lines = {
        source_line: _pack_line([xret_opcode] + [NOP_INSTR] * 7),
        false_btb_target: _pack_line([NOP_INSTR] * 8),
        xret_target_line: _pack_line([TARGET_INSTR] + [NOP_INSTR] * 7),
    }
    responder = _LineResponder(mem_lines, {blocker_line: 80}, default_latency=2)
    await _reset_dut(dut, boot_addr=0x8000_0100)

    # Train a false taken fast-BTB entry at false_btb_pc, then flush to source_line.
    dut.i_btb_update.value = 1
    dut.i_btb_update_pc.value = false_btb_pc
    dut.i_btb_update_target.value = false_btb_target
    dut.i_btb_update_taken.value = 1
    dut.i_btb_update_compressed.value = 0
    await _step(dut)
    dut.i_btb_update.value = 0

    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = source_line
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    dut.i_fence_i_target.value = 0

    xret_published = False
    f1_resteer_fired = False
    f1_retarget_seen = False
    f1_post_checked = False
    xret_sent = False
    got_target: int | None = None

    for _ in range(140):
        dut.i_mret_taken.value = 0
        dut.i_trap_target.value = 0

        if (
            not xret_published
            and int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == (source_line >> 2)
        ):
            xret_published = True

        if xret_published and not f1_resteer_fired and int(dut.u_if.f1_resteer.value):
            assert int(dut.u_if.f1_false_btb.value) == 1
            f1_resteer_fired = True
        elif f1_resteer_fired and not f1_retarget_seen:
            assert int(dut.o_pc.value) == false_btb_pc + 8
            assert int(dut.o_fetch_redirect.value) == 1
            assert int(dut.o_fetch_cached_retarget.value) == 1
            if hasattr(dut, "o_fetch_xret_retarget"):
                assert int(dut.o_fetch_xret_retarget.value) == 0
            f1_retarget_seen = True
        elif f1_retarget_seen and not f1_post_checked:
            assert int(dut.u_fp.xret_seen_q.value) == 1, (
                "F1 resteer spent xret_seen_q before the xRET redirect arrived"
            )
            assert int(dut.u_fp.xret_refill_priority_q.value) == 0, (
                "F1 resteer armed xret_refill_priority_q"
            )
            f1_post_checked = True

        got = _emitted_pc_instr(dut, xret_target_line)
        if got is not None:
            got_target = got
            break

        if (
            f1_post_checked
            and not xret_sent
            and responder.is_inflight(blocker_line)
            and (int(dut.u_fp.fill_busy_q.value) == 0b10)
        ):
            dut.i_mret_taken.value = 1
            dut.i_trap_target.value = xret_target_line
            xret_sent = True

        responder.tick(dut)
        await _step(dut)

    assert xret_published, "xRET window never published"
    assert f1_resteer_fired, "false fast-BTB hit never triggered F1 resteer"
    assert f1_retarget_seen and f1_post_checked and xret_sent
    assert got_target == TARGET_INSTR, f"got {got_target:#x}, want {TARGET_INSTR:#x}"
    assert not responder.has_responded(blocker_line), (
        "xRET target waited for blocker_line instead of borrowing engine 0"
    )
    target_ids = [rid for rid, addr in responder.requests if addr == xret_target_line]
    assert target_ids == [0], f"expected borrowed engine 0, got {target_ids}"


@cocotb.test()
@cocotb.parametrize(xret_opcode=XRET_OPCODES)
async def test_collapsed_boundary_retarget_leaves_xret_hint_for_xret_redirect(
    dut: Any, xret_opcode: int
) -> None:
    """A collapsed-boundary retarget past xRET leaves the hint for the xRET redirect."""
    source_line = 0x8000_0200  # parity 0: word0=xRET, then NOPs to line end
    jump_line = 0x8000_0220  # parity 1: misses to arm collapsed_armed_q, JAL->boundary
    boundary_pc = 0x8000_031C  # last word of parity-0 line 0x8000_0300
    boundary_line0 = 0x8000_0300  # parity 0, fast fill so engine 0 goes idle
    blocker_line = 0x8000_0320  # parity 1, word-1 straddle fill held slow on engine 1
    xret_target_line = 0x8000_0420  # parity 1, same parity as blocker_line

    jal_to_boundary = _encode_jal(boundary_pc - jump_line, rd=0)
    mem_lines = {
        source_line: _pack_line([xret_opcode] + [NOP_INSTR] * 7),
        jump_line: _pack_line([jal_to_boundary] + [NOP_INSTR] * 7),
        boundary_line0: _pack_line([NOP_INSTR] * 8),
        blocker_line: _pack_line([NOP_INSTR] * 8),
        xret_target_line: _pack_line([TARGET_INSTR] + [NOP_INSTR] * 7),
    }
    responder = _LineResponder(
        mem_lines,
        {jump_line: 24, blocker_line: 80},
        default_latency=2,
    )
    await _reset_dut(dut, boot_addr=0x8000_0100)

    # Train a cached JAL at jump_line targeting boundary_pc so early_entry_protect=1.
    dut.i_btb_update.value = 1
    dut.i_btb_update_pc.value = jump_line
    dut.i_btb_update_target.value = boundary_pc
    dut.i_btb_update_taken.value = 1
    dut.i_btb_update_compressed.value = 0
    dut.i_btb_update_jump.value = 1
    await _step(dut)
    dut.i_btb_update.value = 0
    dut.i_btb_update_jump.value = 0

    dut.i_fence_i_flush.value = 1
    dut.i_fence_i_target.value = source_line
    await _step(dut)
    dut.i_fence_i_flush.value = 0
    dut.i_fence_i_target.value = 0

    xret_published = False
    stall_released = False
    collapsed_armed_seen = False
    collapsed_retarget_seen = False
    collapsed_post_checked = False
    xret_sent = False
    got_target: int | None = None

    for _ in range(180):
        dut.i_mret_taken.value = 0
        dut.i_trap_target.value = 0

        if (
            not xret_published
            and int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == (source_line >> 2)
        ):
            xret_published = True

        # After 0x8000_0200 drains through PD, hold back-end stall while
        # 0x208 and 0x210 fill the parcel queue past STOP_PARCEL_THRESH (8),
        # so F1 drains cleanly with f1_req_valid_q=0 right at jump_line (0x220).
        if (
            xret_published
            and not stall_released
            and int(dut.o_pc.value) == source_line + 8
        ):
            dut.i_stall.value = 1

        if (
            xret_published
            and not stall_released
            and int(dut.o_pc.value) == jump_line
            and int(dut.u_if.f1_req_valid_q.value) == 0
        ):
            dut.i_stall.value = 0
            stall_released = True

        if (
            xret_published
            and not collapsed_armed_seen
            and int(dut.o_pc.value) == jump_line
            and int(dut.u_if.collapsed_armed_q.value) == 1
            and int(dut.u_if.pc_realign_allowed.value) == 1
        ):
            collapsed_armed_seen = True

        if (
            collapsed_armed_seen
            and not collapsed_retarget_seen
            and int(dut.o_fetch_cached_retarget.value) == 1
        ):
            assert int(dut.o_pc.value) == boundary_pc
            assert int(dut.o_fetch_redirect.value) == 0, (
                "expected collapsed-boundary retarget (o_fetch_redirect=0)"
            )
            assert int(dut.o_fetch_need_word1.value) == 1
            if hasattr(dut, "o_fetch_xret_retarget"):
                assert int(dut.o_fetch_xret_retarget.value) == 0
            collapsed_retarget_seen = True
        elif collapsed_retarget_seen and not collapsed_post_checked:
            assert int(dut.u_fp.xret_seen_q.value) == 1, (
                "collapsed-boundary retarget spent xret_seen_q before xRET redirect"
            )
            assert int(dut.u_fp.xret_refill_priority_q.value) == 0, (
                "collapsed-boundary retarget armed xret_refill_priority_q"
            )
            collapsed_post_checked = True

        got = _emitted_pc_instr(dut, xret_target_line)
        if got is not None:
            got_target = got
            break

        if (
            collapsed_post_checked
            and not xret_sent
            and responder.is_inflight(blocker_line)
            and (int(dut.u_fp.fill_busy_q.value) == 0b10)
        ):
            dut.i_mret_taken.value = 1
            dut.i_trap_target.value = xret_target_line
            xret_sent = True

        responder.tick(dut)
        await _step(dut)

    assert xret_published, "xRET window never published"
    assert collapsed_armed_seen, "miss at jump_line never armed collapsed_armed_q"
    assert collapsed_retarget_seen, "collapsed-boundary retarget never pulsed"
    assert collapsed_post_checked and xret_sent
    assert got_target == TARGET_INSTR, f"got {got_target:#x}, want {TARGET_INSTR:#x}"
    assert not responder.has_responded(blocker_line), (
        "xRET target waited for blocker_line instead of borrowing engine 0"
    )
    target_ids = [rid for rid, addr in responder.requests if addr == xret_target_line]
    assert target_ids == [0], f"expected borrowed engine 0, got {target_ids}"
