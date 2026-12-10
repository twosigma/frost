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

"""Coupled if_stage + fetch_provider tests for word-1 certification and bare access-fault suppression."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

CLOCK_PERIOD_NS = 10

LINE_OTHER = 0x8000_0060  # parity 1, unrelated fill held in flight
LINE_JUNK = 0x8000_0FC0  # parity 0, holds stale word 0 in slot[0]
LINE_L0 = 0x8000_0FE0  # parity 1, last line of page 0
LINE_L1 = 0x8000_1000  # parity 0, first line of page 1

PC_ENTRY_JUNK = 0x8000_0FDC  # word 7 of LINE_JUNK -> walks +8 to 0x8000_0FFC
PC_BOUNDARY = 0x8000_0FFC  # word 7 of LINE_L0, crosses 4 KiB page boundary
PC_NEXT_PAGE = 0x8000_1000  # word 0 of LINE_L1

NOP_INSTR = 0x0000_0013  # addi x0, x0, 0
STALE_INSTR = 0x5550_0513  # addi a0, zero, 0x555 (at LINE_JUNK word 0)
TRUE_INSTR = 0x1110_0513  # addi a0, zero, 0x111 (at LINE_L1 word 0)
# word 7 of LINE_L0: lo = c.beqz a0, 0 (0xc101), hi = c.addi a1, 1 (0x0585)
BOUNDARY_WORD = (0x0585 << 16) | 0xC101


def _pack_line(words: list[int]) -> int:
    assert len(words) == 8
    val = 0
    for idx, word in enumerate(words):
        val |= (word & 0xFFFF_FFFF) << (32 * idx)
    return val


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
    dut.i_fetch_translation_active.value = 1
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


@cocotb.test()
@cocotb.parametrize(l1_error=(False, True))
async def test_collapsed_boundary_self_loop_eviction_requires_word1(
    dut: Any, l1_error: bool
) -> None:
    """Reproduce the Sv39 page-crossing eviction + collapsed-lead self-loop bug.

    At a 4 KiB page boundary (0x8000_0ffc) with realign allowed:
    1. L_junk (0x8000_0fc0, word 0 = STALE_INSTR) sits in slot[0], L0
       (0x8000_0fe0, word 7 = {c.addi a1,1, c.beqz a0,0}) sits in slot[1],
       and an earlier retargeted fill for L_other (0x8000_0060, parity 1)
       is still in flight on slot 1.
    2. Reaching 0x8000_0ffc misses Page 1 in iTLB, drops o_instr_valid,
       walks Page 1, and arms collapsed_armed_q with short_win=1.
    3. On the exact cycle fetch_provider publishes 0x8000_0ffc (word1_ready=0),
       L_other returns on slot 1 and evicts L0 to the victim store.
    4. On the next cycle, f1_collapsed_accept takes the trained self-loop at
       0x8000_0ffc (clearing pc_realign_allowed <= 0), while present0==0 drops
       o_instr_valid. A retiring not-taken BTB update immediately flips the
       branch to not-taken while L1 (0x8000_1000) is still delayed.
    5. Both ends must prevent stale L_junk bytes from executing at 0x8000_1000:
       - fetch_pc_decoupled pulses o_fetch_cached_retarget so fetch_provider
         reloads ask_need_word1_q <= 1 immediately;
       - if_stage never accepts a complete boundary window with
         o_instr_word1_ready == 0 && !o_served_fault0;
       - once L1 returns (clean data or bus error), 0x8000_1000 emits
         TRUE_INSTR (or an instruction access fault when l1_error=True).
    """
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut, boot_addr=PC_ENTRY_JUNK)

    nop_line = _pack_line([NOP_INSTR] * 8)
    mem_lines = {
        LINE_OTHER: nop_line,
        LINE_JUNK: _pack_line([STALE_INSTR] + [NOP_INSTR] * 7),
        LINE_L0: _pack_line([NOP_INSTR] * 7 + [BOUNDARY_WORD]),
        LINE_L1: _pack_line([TRUE_INSTR] + [NOP_INSTR] * 7),
    }

    dut.i_rst.value = 1
    for _ in range(3):
        await _step(dut)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")

    # Track pending PTW walk and L1I line fills.
    ptw_queue: list[tuple[int, int]] = []  # (cycles_left, vpn)
    pending_other: tuple[int, int] | None = None  # (id, addr)
    pending_l1: tuple[int, int] | None = None
    auto_lines: list[tuple[int, int, int]] = []  # (cycles_left, id, addr)

    # State machine for driving the exact sequence.
    # phase 0: train BTB at 0x8000_0ffc (taken, compressed, self-loop), wait for
    #          L_junk in slot[0] and L0 in slot[1].
    # phase 1: redirect to LINE_OTHER (starts fill_busy_q[1] for L_other).
    # phase 2: wait for LINE_OTHER req, then redirect back to PC_ENTRY_JUNK.
    # phase 3: walk 0xfdc -> 0xffc; hold L_other until publication edge of 0xffc
    #          (collapsed_armed_q && pc == 0xffc && window_ready && !o_instr_valid).
    # phase 4: wait for f1_collapsed_accept at 0xffc (self-loop), fire not-taken
    #          BTB update, verify o_fetch_cached_retarget reloads ask_need_word1_q,
    #          hold L1 for 15 cycles, then release L1 and verify 0x8000_1000.
    phase = 0
    btb_trained = False
    l_other_released = False
    collapsed_self_loop_seen = False
    saw_collapsed_retarget_reload = False
    btb_nt_sent = False
    hold_l1_cycles = 0
    l1_released = False
    emitted_next_page: tuple[int, int, int] | None = None  # (instr, fault, fault_page)

    def _drive_walk_resp(vpn: int) -> None:
        dut.i_walk_resp_valid.value = 1
        dut.i_walk_resp_fault_kind.value = 0
        dut.i_walk_resp_vpn.value = vpn
        dut.i_walk_resp_ppn.value = vpn  # identity map
        dut.i_walk_resp_level.value = 0  # 4 KiB leaf
        dut.i_walk_resp_perm_r.value = 1
        dut.i_walk_resp_perm_w.value = 0
        dut.i_walk_resp_perm_x.value = 1
        dut.i_walk_resp_perm_u.value = 0
        dut.i_walk_resp_perm_d.value = 1
        dut.i_walk_resp_perm_g.value = 0
        dut.i_walk_resp_pbmt.value = 0

    for cyc in range(160):
        # Clear single-cycle pulses before sampling / driving this cycle.
        dut.i_branch_taken.value = 0
        dut.i_branch_target.value = 0
        dut.i_btb_update.value = 0
        dut.i_walk_resp_valid.value = 0
        dut.i_line_resp_valid.value = 0
        dut.i_line_resp_error.value = 0

        # Sample current registered state after clock edge.
        pc = int(dut.o_pc.value)
        fp_v = int(dut.o_instr_valid.value)
        w1r = int(dut.o_instr_word1_ready.value)
        f0 = int(dut.o_served_fault0.value)
        retarget = int(dut.o_fetch_cached_retarget.value)
        need1 = int(dut.o_fetch_need_word1.value)

        col_armed = int(dut.u_if.collapsed_armed_q.value)
        f1_acc = int(dut.u_if.f1_accept.value)
        col_acc = int(dut.u_if.f1_collapsed_accept.value)
        f1_short = int(dut.u_if.f1_short_win.value)
        f1_win_pc = int(dut.u_if.f1_win_pc.value)
        realign = int(dut.u_if.pc_realign_allowed.value)
        fp_win_ready = int(dut.u_fp.window_ready.value)
        fp_ask_n1 = int(dut.u_fp.ask_need_word1_q.value)
        slot0_v = int(dut.u_fp.slot_valid_q.value) & 1
        slot1_v = (int(dut.u_fp.slot_valid_q.value) >> 1) & 1
        line_bits = len(dut.u_fp.slot_line_q) // 2
        line_mask = (1 << line_bits) - 1
        slot_lines = int(dut.u_fp.slot_line_q.value)
        slot0_line = (slot_lines & line_mask) << 5
        slot1_line = ((slot_lines >> line_bits) & line_mask) << 5

        # Invariant: IF must NEVER accept a complete boundary window without
        # word 1 certified or word 0 faulting.
        if (f1_acc or col_acc) and ((f1_win_pc & 0x1C) == 0x1C) and not f1_short:
            assert w1r or f0, (
                f"cyc={cyc}: accepted complete boundary window at {f1_win_pc:#x} "
                f"with o_instr_word1_ready=0, o_served_fault0=0 (ask_need_word1_q={fp_ask_n1})"
            )

        # Observe emitted instructions at PC_NEXT_PAGE (0x8000_1000).
        for slot in (1, 2):
            v = int(getattr(dut, f"o_s{slot}_valid").value)
            spc = int(getattr(dut, f"o_s{slot}_pc").value)
            sinstr = int(getattr(dut, f"o_s{slot}_instr").value)
            sfault = int(getattr(dut, f"o_s{slot}_fault").value)
            sfpage = int(getattr(dut, f"o_s{slot}_fault_page").value)
            if v and spc == PC_NEXT_PAGE:
                assert sinstr != STALE_INSTR or sfault, (
                    f"cyc={cyc}: silent instruction corruption at {PC_NEXT_PAGE:#x}: "
                    f"emitted stale {sinstr:#x} from LINE_JUNK instead of "
                    f"{'fault' if l1_error else hex(TRUE_INSTR)}"
                )
                emitted_next_page = (sinstr, sfault, sfpage)

        if emitted_next_page is not None:
            break

        # Deliver PTW response queued from an earlier cycle.
        if ptw_queue:
            rem, vpn = ptw_queue[0]
            if rem <= 1:
                ptw_queue.pop(0)
                _drive_walk_resp(vpn)
            else:
                ptw_queue[0] = (rem - 1, vpn)

        # Capture any new PTW walk request (accepted on this clock edge).
        if int(dut.o_walk_req_valid.value) and int(dut.i_walk_req_ready.value):
            vpn = int(dut.o_walk_vpn.value)
            if not any(v == vpn for _, v in ptw_queue):
                delay = 2 if vpn == (PC_NEXT_PAGE >> 12) else 1
                ptw_queue.append((delay, vpn))

        # Deliver automatic line fills queued from an earlier cycle when the
        # response bus isn't reserved for L_other or L1.
        auto_resp: tuple[int, int] | None = None
        if auto_lines:
            rem, rid, raddr = auto_lines[0]
            if rem <= 1:
                auto_lines.pop(0)
                auto_resp = (rid, raddr)
            else:
                auto_lines[0] = (rem - 1, rid, raddr)

        # Capture any new L1I line request (accepted on this clock edge).
        if int(dut.o_line_req_valid.value) and int(dut.i_line_req_ready.value):
            req_id = int(dut.o_line_req_id.value)
            req_addr = int(dut.o_line_req_addr.value)
            if req_addr == LINE_OTHER:
                pending_other = (req_id, req_addr)
            elif req_addr == LINE_L1:
                pending_l1 = (req_id, req_addr)
            else:
                auto_lines.append((1, req_id, req_addr))

        # Phase control.
        resp_driven = False
        if phase == 0:
            if not btb_trained:
                dut.i_btb_update.value = 1
                dut.i_btb_update_pc.value = PC_BOUNDARY
                dut.i_btb_update_target.value = PC_BOUNDARY
                dut.i_btb_update_taken.value = 1
                dut.i_btb_update_compressed.value = 1
                btb_trained = True
            if (
                slot0_v
                and slot1_v
                and slot0_line == LINE_JUNK
                and slot1_line == LINE_L0
            ):
                # Both L_junk and L0 are installed; redirect to LINE_OTHER to start
                # an in-flight fill on slot 1 while keeping L0 in slot[1].
                dut.i_branch_taken.value = 1
                dut.i_branch_target.value = LINE_OTHER
                dut.i_btb_update_taken.value = 0
                phase = 1
        elif phase == 1:
            if pending_other is not None:
                # Recover a conditional fall-through to select a complete entry.
                # L_other is now in flight on slot 1; redirect back to PC_ENTRY_JUNK
                # to walk sequentially to 0x8000_0ffc with realign_allowed=1.
                dut.i_branch_taken.value = 1
                dut.i_branch_target.value = PC_ENTRY_JUNK
                dut.i_btb_update_taken.value = 0
                phase = 2
        elif phase == 2:
            # Release L_other on the exact publication edge of 0x8000_0ffc so L0
            # is evicted to the victim store while o_instr_valid becomes 1.
            if (
                not l_other_released
                and pending_other is not None
                and pc == PC_BOUNDARY
                and realign == 1
                and col_armed == 1
                and fp_win_ready == 1
                and fp_v == 0
            ):
                rid, raddr = pending_other
                dut.i_line_resp_valid.value = 1
                dut.i_line_resp_id.value = rid
                dut.i_line_resp_rdata.value = mem_lines[raddr]
                resp_driven = True
                l_other_released = True
                phase = 3
        elif phase == 3:
            if col_acc and pc == PC_BOUNDARY and realign == 1:
                collapsed_self_loop_seen = True
                # Immediately train the branch not-taken so the next fetch of
                # 0x8000_0ffc falls through to 0x8000_1000.
                dut.i_btb_update.value = 1
                dut.i_btb_update_pc.value = PC_BOUNDARY
                dut.i_btb_update_target.value = PC_BOUNDARY
                dut.i_btb_update_taken.value = 0
                dut.i_btb_update_compressed.value = 1
                btb_nt_sent = True
                phase = 4
        elif phase == 4:
            if (
                retarget
                and not int(dut.o_fetch_redirect.value)
                and pc == PC_BOUNDARY
                and need1
            ):
                saw_collapsed_retarget_reload = True
            # Hold L1 for 15 cycles after the self-loop so any stale-window bug
            # immediately publishes and corrupts 0x8000_1000 before L1 arrives.
            if pending_l1 is not None and not l1_released:
                hold_l1_cycles += 1
                if hold_l1_cycles >= 15:
                    rid, raddr = pending_l1
                    dut.i_line_resp_valid.value = 1
                    dut.i_line_resp_error.value = int(l1_error)
                    dut.i_line_resp_id.value = rid
                    dut.i_line_resp_rdata.value = mem_lines[raddr]
                    resp_driven = True
                    l1_released = True

        if not resp_driven and auto_resp is not None:
            rid, raddr = auto_resp
            dut.i_line_resp_valid.value = 1
            dut.i_line_resp_id.value = rid
            dut.i_line_resp_rdata.value = mem_lines.get(raddr, nop_line)

        await _step(dut)

    assert l_other_released, "scenario never reached 0x8000_0ffc eviction edge"
    assert collapsed_self_loop_seen, "scenario never executed collapsed-lead self-loop"
    assert btb_nt_sent, "not-taken BTB update never fired"
    assert saw_collapsed_retarget_reload, (
        "collapsed-lead transfer clearing pc_realign_allowed onto boundary did not "
        "pulse o_fetch_cached_retarget to reload ask_need_word1_q"
    )
    assert l1_released, "L1 line fill never requested/released"
    assert emitted_next_page is not None, "PC 0x8000_1000 was never emitted"
    sinstr, sfault, sfpage = emitted_next_page
    if l1_error:
        assert sfault == 1 and sfpage == 0, (
            f"expected instruction access fault at {PC_NEXT_PAGE:#x}, "
            f"got instr={sinstr:#x} fault={sfault} page={sfpage}"
        )
    else:
        assert sfault == 0 and sinstr == TRUE_INSTR, (
            f"expected clean {TRUE_INSTR:#x} at {PC_NEXT_PAGE:#x}, "
            f"got instr={sinstr:#x} fault={sfault}"
        )


@cocotb.test()
async def test_bare_cross_tier_pd_call_above_phys_addr_faults_without_fetching(
    dut: Any,
) -> None:
    """A bare-mode PD call redirect above PhysAddrBits faults and fetches nothing.

    Even when the truncated physical address bits land in the cached DDR
    boundary range (activating pd_redirect_protect and o_fetch_need_word1),
    the full-width bare PMA check must raise an instruction access fault and
    suppress every L1I line request and page-table walk.
    """
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    uncached_pc = 0x0000_0000
    high_tgt = (
        1 << 32
    ) | 0x8000_001C  # above 32-bit PhysAddrBits; low 32b = DDR boundary
    _clear_inputs(dut, boot_addr=uncached_pc)
    dut.i_fetch_translation_active.value = 0

    dut.i_rst.value = 1
    for _ in range(3):
        await _step(dut)
    dut.i_rst.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_pc.value) == uncached_pc

    # Drive a bare-mode cross-tier pure PD call redirect to high_tgt.
    dut.i_pd_redirect.value = 1
    dut.i_pd_redirect_taken.value = 1
    dut.i_pd_redirect_target.value = high_tgt
    dut.i_pd_redirect_ras_push.value = 1
    dut.i_pd_redirect_ras_pop.value = 0
    await _step(dut)
    dut.i_pd_redirect.value = 0
    dut.i_pd_redirect_taken.value = 0
    dut.i_pd_redirect_target.value = 0
    dut.i_pd_redirect_ras_push.value = 0
    dut.i_pd_redirect_ras_pop.value = 0
    await Timer(1, unit="ns")

    assert int(dut.o_pc.value) == high_tgt
    assert int(dut.u_if.pc_realign_allowed.value) == 0
    assert int(dut.o_fetch_need_word1.value) == 1
    assert int(dut.u_if.o_fetch_fault0.value) == 1
    assert int(dut.u_if.o_fetch_fault0_page.value) == 0
    assert int(dut.u_if.o_fetch_fault1.value) == 1

    emitted_fault = False
    for _ in range(16):
        assert int(dut.o_line_req_valid.value) == 0, (
            f"unexpected L1I line fetch to {int(dut.o_line_req_addr.value):#x} "
            f"for above-PhysAddrBits target {high_tgt:#x}"
        )
        assert int(dut.o_walk_req_valid.value) == 0, "unexpected PTW walk in bare mode"
        if int(dut.o_s1_valid.value) and int(dut.o_s1_pc.value) == high_tgt:
            assert int(dut.o_s1_fault.value) == 1
            assert int(dut.o_s1_fault_page.value) == 0
            emitted_fault = True
        await _step(dut)

    assert emitted_fault, f"expected instruction access fault packet at {high_tgt:#x}"
