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

"""Exercise instruction fetch and prediction with programs running on cpu_top."""

from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb_tests.cpu_structs import IF_TO_PD_FIELDS, PD_TO_ID_FIELDS, RS_ISSUE_FIELDS
from cocotb_tests.if_stage.branch_prediction.test_ittage_predictor import (
    _clear_rows,
    _word,
)
from cocotb_tests.integration.memory_order import NOP
from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from encoders.instruction_encode import (
    enc_b,
    enc_ecall,
    enc_fence_i,
    enc_i,
    enc_i_jalr,
    enc_j,
    enc_lui,
    enc_mret,
)
from utils.packed_structs import unpack_struct


@cocotb.test()
async def fence_i_refetches_both_pages(dut: Any) -> None:
    """Execute a warm, split ADDI after replacing both halves and fencing."""
    s = System(dut, boot=0x8000_0100)
    target = 0x8000_1FFE
    second_page = 0x8000_5000
    root, middle, leaves = 0x8000_6000, 0x8000_7000, 0x8000_8000

    def put64(address: int, value: int) -> None:
        s.program([value & 0xFFFF_FFFF, value >> 32], address)

    # Sv39 identity maps the MMIO superpage, caller and first target page.
    # The second halfword needs the translation of the next virtual page.
    put64(root + 8, (s.device_base >> 2) | 0xC7)  # V R W A D
    put64(root + 16, (middle >> 2) | 1)
    put64(middle, (leaves >> 2) | 1)
    for vpn, page in enumerate((0x8000_0000, 0x8000_1000, second_page)):
        put64(leaves + 8 * vpn, (page >> 2) | 0xCF)  # V R W X A D

    old = addi(10, 0, 1)
    new = addi(10, 9, 40)
    # Leave the old high half in the physically adjacent page as a decoy.
    # A mix of old and new halves uses x1 or x8 instead of x9.
    ret = enc_i_jalr(0, 1, 0)
    s.program([old, ret], target)
    s.program([old >> 16], second_page)
    s.program([ret], second_page + 2)
    put64(s.boot + 0x80, (8 << 60) | (root >> 12))
    put64(s.boot + 0x88, target)
    s.program([new], s.boot + 0x90)
    s.program(
        [
            0x0000_0317,  # auipc x6, 0
            load(7, 6, 0x80, 3),
            csr(0, 7, 0x180),  # satp
            0x1200_0073,  # sfence.vma
            addi(7, 0, 1),
            enc_i(11, 7, 1, 7),  # slli x7, x7, 11
            csr(0, 7, 0x300),  # mstatus.MPP = S
            addi(7, 6, 0x100),
            csr(0, 7, 0x341),  # mepc
            enc_mret(),
        ]
    )
    call = enc_i_jalr(0, 8, 1)
    s.program(
        [
            load(8, 6, 0x88, 3),
            addi(9, 0, 2),
            enc_lui(12, s.device_base >> 12),
            call,
            addi(11, 10, 0),  # save the warm result
            load(13, 6, 0x90, 5),  # lhu
            load(14, 6, 0x92, 5),
            store(13, 8, 0, 1),  # sh at page offset 0xffe
            store(14, 8, 2, 1),  # sh at page offset 0
            enc_fence_i(),
            call,
            store(11, 12, 0x10, 3),
            store(10, 12, 0x18, 3),
            enc_j(0, 0),
        ],
        s.boot + 0x100,
    )

    fetch = dut.hart.cached_fetch

    def observe() -> None:
        if int(fetch.i_invalidate.value):
            dut._log.info("cycle %d cached fetch invalidate", s.cycle)
        if int(fetch.o_line_req_valid.value) and int(fetch.i_line_req_ready.value):
            addr = int(fetch.o_line_req_addr.value)
            if addr in (target & ~31, second_page):
                dut._log.info("cycle %d fetch line %#x", s.cycle, addr)

    await s.reset()
    s.before_edge = observe
    after = await s.until_write(s.device_base + 0x18)
    before = next(v for _, a, v in s.effects if a == s.device_base + 0x10)
    dut._log.info("ADDI at %#x before=%#x after=%#x", target, before, after)
    assert before == 1, "failed to warm both instruction pages"
    assert after == 42, f"expected {new:#010x} after FENCE.I, got x10={after:#x}"


@cocotb.test()
@cocotb.parametrize(old_jump=["jal", "ret"])
async def fence_i_hides_old_jump_from_direction_history(
    dut: Any, old_jump: str
) -> None:
    """Check that an old entry adds no history bit while the backing BTB clears.

    Without a prediction a jump shifts 0 into the direction history. The two
    trials differ in the bit that the old entry holds for PD: bit 2 of its
    target, or of the top return address for an entry trained on a return.
    """
    pushed = {bit: await _rewritten_jump_bit(dut, old_jump, bit) for bit in (0, 1)}
    assert pushed == {0: 0, 1: 0}, f"history bit pushed for each old bit: {pushed}"


async def _rewritten_jump_bit(dut: Any, old_jump: str, bit: int) -> int:
    """Return the history bit PD pushes for a JAL fetched over an old jump's entry.

    The program trains the jump at 0x80000644, rewrites it and runs FENCE.I.
    Fetch then resumes at the ADDI before it, long before the clear reaches
    the jump's set, so PD receives the new JAL in slot 2 with the old entry
    still in the table.
    """
    s = System(dut, boot=0x8000_0500)
    site, landing, done = 0x8000_0640, 0x8000_0700, 0x8000_0780
    jump, fence = site + 4, site - 4
    returns = old_jump == "ret"
    old_target = landing if returns else landing + 4 * bit
    new = enc_j(0, done - jump)
    # The first fetch takes longer than the clear after reset, which drops
    # training. The other reads are short.
    s.fast_axi = True
    s.read_latency[s.boot] = 600
    s.program([new], s.boot + 0x40)
    s.program(
        [
            0x0000_0297,  # auipc x5, 0
            load(6, 5, 0x40, 2),
            enc_lui(12, s.device_base >> 12),
            addi(10, 0, 0),
            addi(1, 5, old_target - s.boot),
            enc_j(0, site - (s.boot + 20)),
        ]
    )
    old = enc_i_jalr(0, 1, 0) if returns else enc_j(0, old_target - jump)
    s.program([enc_fence_i(), addi(10, 10, 1), old], fence)
    # Three calls leave return addresses with one value of bit 2 on the stack.
    # A wrong-path return behind FENCE.I can pop one of them. It then stays in
    # the loop after that call.
    calls = 0x8000_0740 + (0 if returns and bit else 4)
    s.program(
        [NOP, store(6, 5, jump - s.boot, 2), enc_j(0, calls - (landing + 8))], landing
    )
    for call in (calls, calls + 8, calls + 16):
        s.program([enc_j(1, 8), enc_j(0, 0)], call)
    s.program([enc_j(0, fence - (calls + 24))], calls + 24)
    s.program([store(10, 12, 0x18, 3), enc_j(0, 0)], done)

    cpu = dut.hart.cpu_inst
    front, history = cpu.if_stage_inst, cpu.u_tage_history
    backing = front.u_backing_btb
    jump_set = (jump >> 2) & ((1 << len(backing.sweep_index)) - 1)
    assert jump_set == 401
    invalidated = accepted = False
    # Whether the old entry matched in the last cycle's lookup, and in the
    # lookup whose result F1 holds.
    lookup_match = held_match = False
    pushed: int | None = None

    def observe() -> None:
        nonlocal invalidated, accepted, lookup_match, held_match, pushed
        if pushed is not None:
            return
        if accepted:
            # PD's registered packet: only slot 2 jumps, and nothing restores.
            assert int(history.pd_dir_push.value)
            assert int(history.i_pd_q_cf.value) == 0b10
            assert int(history.dir_event_base.value) == 0
            pushed = int(history.pd_dir_bit.value)
            assert int(history.o_lookup_dir_hist.value) & 1 == pushed
            return
        invalidated |= bool(int(cpu.btb_invalidate.value))
        if not invalidated:
            return
        if int(front.f1_pred_fresh_q.value) and int(front.f1_win_pc.value) == site:
            held_match = lookup_match
        waiting = bool(int(front.backing_btb_clear.value)) or (
            bool(int(backing.sweep_active.value))
            and int(backing.sweep_index.value) < jump_set
        )
        # Halfword 2 of the window at the ADDI is the jump's first one.
        lookup_match = (
            waiting
            and int(front.pc.value) == site
            and bool(int(backing.f0_win_hit.value) & 0b100)
        )
        if not int(cpu.tage_pd_accept.value):
            return
        packet = unpack_struct(IF_TO_PD_FIELDS, int(cpu.from_if_to_pd_2.value))
        if packet["sel_nop"] or packet["program_counter"] != jump:
            return
        assert packet["effective_instr"] == new
        assert not packet["btb_predicted_taken"] and not int(front.o_backing_hit.value)
        assert held_match and waiting, "the clear reached the old entry first"
        if returns:
            assert packet["ras_checkpoint_valid_count"]
            assert (packet["ras_checkpoint_top"] >> 2) & 1 == bit
        dut._log.info(
            "cycle %d old %s bit %d, clear at set %d",
            s.cycle,
            old_jump,
            bit,
            int(backing.sweep_index.value),
        )
        accepted = True

    await s.reset()
    s.before_edge = observe
    # The ADDI ran before and after the rewrite.
    assert await s.until_write(s.device_base + 0x18) == 2
    assert pushed is not None, "PD never accepted the rewritten jump in slot 2"
    return pushed


@cocotb.test()
async def ittage_override_preserves_call_link(dut: Any) -> None:
    """Keep one copy of the call's link when ITTAGE corrects a taken BTB hit."""
    await _check_ittage_override(dut, call=True)


@cocotb.test()
async def ittage_override_preserves_stack_on_jump(dut: Any) -> None:
    """Leave the older link alone when ITTAGE corrects a taken JALR x0."""
    await _check_ittage_override(dut, call=False)


async def _check_ittage_override(dut: Any, *, call: bool) -> None:
    """Train one JALR with targets A, B, A above a distinct outer link."""
    # ITTAGE entries survive reset. Use different lookup rows for the two
    # tests while preserving the low bits that feed the path history.
    s = System(dut, boot=0x8000_0000 if call else 0x8000_0200)
    entry, via, site = s.boot + 0x24, s.boot + 0x80, s.boot + 0x100
    a, b = s.boot + 0x184, s.boot + 0x1C0
    link, outer, tail_pc = site + 4, s.boot + 4, a + 8
    jalr = enc_i_jalr(0, 7, 1 if call else 0)

    # A missing push would steer RET to the outer link. In the jump case
    # keep that link in ra too, so the final store checks that ra survived.
    s.program([enc_j(5 if call else 1, entry - s.boot), enc_j(0, 0)])
    s.program(
        [
            0x0000_0397,  # auipc x7, 0
            addi(7, 7, a - entry),
            addi(10, 0, 0),
            addi(11, 0, 3),
            enc_lui(12, s.device_base >> 12),
            enc_j(0, via - (entry + 20)),
        ],
        entry,
    )
    # ITTAGE's shortest history holds four taken targets' bits [3:2].
    # At the JALR these are 00 01 00 00 (entry, via, site with zero padding),
    # 01 01 00 00 (A, link, via, site), then 00 01 00 00 (B, link, via, site).
    # The third JALR can thus reuse A's entry while the fast BTB predicts B.
    s.program([enc_j(0, site - via)], via)
    s.program(
        [
            jalr,
            addi(11, 11, -1),
            enc_b(0, 11, 0, 12),  # beqz x11, done
            enc_i(a ^ b, 7, 4, 7),  # xori x7, x7, A ^ B
            enc_j(0, via - (site + 16)),
            store(1, 12, 0x10, 3),  # done
            store(10, 12, 0x18, 3),
            enc_j(0, 0),
        ],
        site,
    )
    # Each target appends a hex digit to x10. A, B, A must produce 0x121.
    for target, digit in ((a, 1), (b, 2)):
        # A direct jump back keeps the same target history without a pop.
        tail = enc_i_jalr(0, 1, 0) if call else enc_j(0, link - (target + 8))
        s.program([enc_i(4, 10, 1, 10), addi(10, 10, digit), tail], target)

    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    pd = cpu.pd_stage_inst
    ex = cpu.branch_resolution_inst
    trained: list[int] = []
    fast_hit: tuple[int, int | None] | None = None
    restore_push: bool | None = None
    stack: tuple[int, int] | None = None
    resolved: dict[int, tuple[int, int, bool]] = {}

    def observe() -> None:
        nonlocal fast_hit, restore_push, stack
        if int(cpu.itt_train_valid.value):
            trained.append(int(cpu.itt_train_target.value) << 1)
            dut._log.info("cycle %d ITTAGE train %#x", s.cycle, trained[-1])

        if restore_push is None:
            if (
                int(front.f0_launch.value)
                and int(front.f0_btb_steer_now.value)
                and int(front.pc.value) == site
            ):
                assert not int(front.f0_ras_pop.value)
                pushed = (
                    int(front.f0_ras_link.value)
                    if int(front.f0_ras_push.value)
                    else None
                )
                fast_hit = (int(front.f0_btb_eff_target.value), pushed)
                dut._log.info(
                    "cycle %d fast target=%#x link=%s",
                    s.cycle,
                    fast_hit[0],
                    hex(pushed) if pushed is not None else "none",
                )
            # pd_ras_restore qualifies the redirect against stalls and flushes.
            if not (
                int(front.pd_ras_restore.value) and int(pd.pd_itt_redirect_r.value)
            ):
                return
            packet = unpack_struct(PD_TO_ID_FIELDS, int(cpu.from_pd_to_id.value))
            assert packet["program_counter"] == site and packet["instruction"] == jalr
            assert packet["btb_predicted_taken"] and packet["btb_predicted_target"] == b
            assert int(cpu.pd_redirect_target.value) == a and trained == [a, b]
            assert fast_hit == (b, link if call else None)
            assert packet["ras_checkpoint_valid_count"] == 1
            assert packet["ras_checkpoint_top"] == outer
            assert not int(cpu.pd_redirect_ras_pop.value)
            restore_push = bool(int(cpu.pd_redirect_ras_push.value))
            if restore_push:
                assert int(cpu.pd_redirect_ras_link.value) == link
            dut._log.info(
                "cycle %d ITTAGE redirects %#x from %#x to %#x, restore push=%d",
                s.cycle,
                site,
                b,
                a,
                restore_push,
            )

        # Inspect the restored stack before the RET or direct jump back.
        if (
            stack is None
            and int(front.f0_launch.value)
            and int(front.pc.value) == tail_pc
        ):
            stack = (int(front.ras_valid_count.value), int(front.ras_top.value))
            dut._log.info("cycle %d tail fetch count=%d top=%#x", s.cycle, *stack)
            assert bool(int(front.f0_ras_pop.value)) is call

        if int(ex.o_is_jalr_issue.value):
            issue = unpack_struct(RS_ISSUE_FIELDS, int(ex.i_rs_issue_int.value))
            pc = issue["pc"]
            if pc in (site, tail_pc) and pc not in resolved:
                assert issue["predicted_taken"]
                resolved[pc] = (
                    issue["predicted_target"],
                    int(ex.o_branch_target_resolved.value),
                    bool(int(ex.branch_mispredicted.value)),
                )
                dut._log.info(
                    "cycle %d JALR pc=%#x predicted=%#x actual=%#x wrong=%d",
                    s.cycle,
                    pc,
                    *resolved[pc],
                )

    await s.reset()
    # The ITTAGE tables have no reset. Under random start a usefulness bit can
    # push the first allocation into a longer-history table, where the third
    # lookup reads a different row, or a row can match by chance. Clear the
    # rows the JALR reads up to the override: under the histories of its three
    # runs, and of the wrong path fetched behind the second, which reaches the
    # JALR again before recovery. Other rows keep their power-up values.
    for hist in (0x10, 0x1050, 0x105050, 0x105010):
        _clear_rows(front.u_ittage_predictor, _word(site), hist)
    s.before_edge = observe
    signature = await s.until_write(s.device_base + 0x18)
    ra = next(v for _, addr, v in s.effects if addr == s.device_base + 0x10)
    dut._log.info("architectural ra=%#x callee signature=%#x", ra, signature)
    assert (ra, signature) == (link if call else outer, 0x121)
    assert restore_push is not None, "no accepted ITTAGE override"
    assert restore_push is call
    assert resolved.get(site) == (a, a, False), "JALR needed execution recovery"
    if call:
        assert stack == (2, link)
        assert resolved.get(tail_pc) == (link, link, False)
    else:
        assert stack == (1, outer)


@cocotb.test()
async def cold_return_after_ecall_uses_the_restored_stack(dut: Any) -> None:
    """Return from a system-call stub that neither BTB has seen.

    The return waits behind an ECALL whose handler makes a call of its own.
    MRET restores the return stack, so PD sends the return to its caller once,
    and not before the trap. A build with ColdReturnRedirect cleared leaves
    both returns to execute.
    """
    s = System(dut, boot=0x8000_0A00)
    handler, helper, stub = s.boot + 0x100, s.boot + 0x180, s.boot + 0x200
    ret = enc_i_jalr(0, 1, 0)
    s.program(
        [
            0x0000_0297,  # auipc x5, 0
            addi(6, 5, handler - s.boot),
            csr(0, 6, 0x305),  # mtvec
            enc_lui(12, s.device_base >> 12),
            addi(10, 0, 0),
            enc_j(1, stub - (s.boot + 20)),
            store(10, 12, 0x18, 3),
            enc_j(0, 0),
        ]
    )
    s.program([addi(10, 10, 1), enc_ecall(), ret], stub)
    s.program(
        [
            addi(8, 1, 0),
            enc_j(1, helper - (handler + 4)),
            addi(1, 8, 0),
            csr(7, 0, 0x341, 2),  # csrr x7, mepc
            addi(7, 7, 4),
            csr(0, 7, 0x341),
            enc_mret(),
        ],
        handler,
    )
    s.program([addi(10, 10, 16), ret], helper)
    # Where each return lies, and where it goes.
    returns = {helper + 4: handler + 8, stub + 8: s.boot + 24}

    cpu = dut.hart.cpu_inst
    front, pd, ex = cpu.if_stage_inst, cpu.pd_stage_inst, cpu.branch_resolution_inst
    events: list[tuple[str, int, int]] = []
    resolved: dict[int, tuple[int, bool]] = {}

    def observe() -> None:
        for name in ("trap_taken", "mret_taken"):
            if int(getattr(cpu, name).value):
                events.append((name, 0, 0))
        # pd_ras_restore qualifies the redirect against stalls and flushes.
        if int(front.pd_ras_restore.value):
            second = int(cpu.pd_redirect_slot2.value)
            packet = cpu.from_pd_to_id_2 if second else cpu.from_pd_to_id
            pc = unpack_struct(PD_TO_ID_FIELDS, int(packet.value))["program_counter"]
            events.append(("redirect", pc, int(cpu.pd_redirect_target.value)))
            dut._log.info("cycle %d PD redirect %#x to %#x", s.cycle, *events[-1][1:])
        if int(ex.o_is_jalr_issue.value):
            issue = unpack_struct(RS_ISSUE_FIELDS, int(ex.i_rs_issue_int.value))
            if issue["pc"] in returns:
                resolved[issue["pc"]] = (
                    int(ex.o_branch_target_resolved.value),
                    bool(int(ex.branch_mispredicted.value)),
                )

    await s.reset()
    s.before_edge = observe
    assert await s.until_write(s.device_base + 0x18) == 17
    enabled = bool(int(pd.COLD_RETURN.value))
    redirects = [("redirect", pc, target) for pc, target in returns.items()]
    expected = [("trap_taken", 0, 0), ("mret_taken", 0, 0)]
    if enabled:
        expected = [expected[0], redirects[0], expected[1], redirects[1]]
    assert events == expected
    assert resolved == {pc: (target, not enabled) for pc, target in returns.items()}


def _unpack_from_ex_ras(raw: int) -> dict[str, int]:
    """Extract the return-stack recovery fields from packed from_ex_comb_t."""
    return {
        "ras_push_address_after_restore": raw & ((1 << 64) - 1),
        "ras_push_after_restore": (raw >> 64) & 1,
        "ras_pop_after_restore": (raw >> 65) & 1,
        "ras_restore_top": (raw >> 66) & ((1 << 64) - 1),
        "ras_restore_valid_count": (raw >> 130) & 0x1F,
        "ras_restore_tos": (raw >> 135) & 0xF,
        "ras_misprediction": (raw >> 139) & 1,
    }


@cocotb.test()
@cocotb.parametrize(kind=["csrw_mstatus", "sfence_vma", "fence_i"])
async def empty_rob_full_flush_restores_retired_ras(dut: Any, kind: str) -> None:
    """Undo a speculative front-end RAS pop when a full flush finds the ROB empty.

    Iteration 1 warms the fast BTB on the return at inner+0x20. Before
    iteration 2, four conflict lines evict inner+0x20 from L1I; F0 hits the
    warm fast-BTB return and speculatively pops the RAS while the slow L1I
    refill holds the return out of the ROB, so the serializing flush
    instruction retires and fires flush_all with head_valid=0, restoring the
    architectural retired RAS pointer, depth (2), and top return address
    (inner_link). For csrw_mstatus (which preserves the BTBs), the test also
    verifies zero mispredictions on the two post-flush returns (inner and
    outer); sfence_vma and fence_i invalidate both BTBs, so they check the
    restored RAS state and completion result.
    """
    boot_map = {
        "csrw_mstatus": 0x8000_0C00,
        "sfence_vma": 0x8000_1000,
        "fence_i": 0x8000_1400,
    }
    s = System(dut, boot=boot_map[kind])
    # Delay the initial boot fetch by 300 cycles before the warm-up trip.
    s.fast_axi = True
    s.read_latency[s.boot] = 300
    outer, inner = s.boot + 0x100, s.boot + 0x200
    ret = enc_i_jalr(0, 1, 0)
    flush_op = {
        "csrw_mstatus": csr(0, 8, 0x300),
        "sfence_vma": 0x1200_0073,
        "fence_i": enc_fence_i(),
    }[kind]

    # Four conflict lines 1 KiB apart at the same L1I set as inner+0x20 evict
    # the return's line before trip 2 so the F0 fast-BTB hit pops RAS while
    # the L1I refill keeps the return out of the ROB until flush_all fires.
    evict_base = s.boot + 0x400
    for k in range(4):
        line = evict_base + k * 0x400 + 0x20
        nxt = evict_base + (k + 1) * 0x400 + 0x20 if k < 3 else outer
        s.program([enc_j(0, nxt - line)], line)
    s.read_latency[inner + 0x20] = 60

    main_code = [
        csr(8, 0, 0x300, 2),
        enc_lui(12, s.device_base >> 12),
        addi(10, 0, 0),
        addi(19, 0, 1),  # s3 = 1: warm-up trip
        enc_j(1, outer - (s.boot + 16)),  # trip 1: warm BTB on ret
        addi(19, 0, 0),  # s3 = 0: flush trip
        enc_j(1, evict_base + 0x20 - (s.boot + 24)),  # evict ret line -> outer
        store(10, 12, 0x18, 3),
        enc_j(0, 0),
    ]
    outer_link = s.boot + 28
    s.program(main_code)

    outer_code = [
        addi(18, 1, 0),  # mv s2, ra
        enc_j(1, inner - (outer + 4)),  # jal ra, inner
        *([NOP] * 8),  # keep wrong-path F0 from looping around and re-pushing
        addi(10, 10, 2),
        addi(1, 18, 0),  # mv ra, s2
        ret,
    ]
    inner_link = outer + 8
    outer_ret_pc = outer + 4 * (len(outer_code) - 1)
    s.program(outer_code, outer)

    # Place flush_op at end of cache line 0 (inner+0x1c) and ret at start of
    # cache line 1 (inner+0x20).
    inner_code = [
        enc_b(0, 19, 1, 32),  # bnez s3, inner + 0x20 (ret)
        *([NOP] * 6),
        flush_op,  # inner + 0x1c
        ret,  # inner + 0x20
    ]
    inner_ret_pc = inner + 0x20
    pop_win_pc = inner + 0x20
    s.program(inner_code, inner)

    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    ex = cpu.branch_resolution_inst
    saw_spec_pop = False
    empty_flush_cycle: int | None = None
    ras_after_flush: tuple[int, int] | None = None
    resolved_after_flush: dict[int, tuple[int, bool]] = {}

    def observe() -> None:
        nonlocal saw_spec_pop, empty_flush_cycle, ras_after_flush
        if (
            empty_flush_cycle is None
            and int(front.f0_ras_pop.value)
            and int(front.pc.value) == pop_win_pc
        ):
            saw_spec_pop = True
        if (
            saw_spec_pop
            and empty_flush_cycle is None
            and int(cpu.flush_all.value)
            and not int(cpu.head_valid.value)
        ):
            empty_flush_cycle = s.cycle
            synth = _unpack_from_ex_ras(int(cpu.from_ex_comb_synth.value))
            assert synth["ras_misprediction"] == 1
            assert synth["ras_push_after_restore"] == 0
            assert synth["ras_pop_after_restore"] == 0
            assert synth["ras_restore_valid_count"] == 2
            assert synth["ras_restore_top"] == inner_link
        elif (
            empty_flush_cycle is not None
            and ras_after_flush is None
            and s.cycle == empty_flush_cycle + 2
        ):
            ras_after_flush = (
                int(front.ras_valid_count.value),
                int(front.ras_top.value),
            )
        if empty_flush_cycle is not None and int(ex.o_is_jalr_issue.value):
            issue = unpack_struct(RS_ISSUE_FIELDS, int(ex.i_rs_issue_int.value))
            pc = issue["pc"]
            if pc in (inner_ret_pc, outer_ret_pc) and pc not in resolved_after_flush:
                resolved_after_flush[pc] = (
                    int(ex.o_branch_target_resolved.value),
                    bool(int(ex.branch_mispredicted.value)),
                )

    await s.reset()
    s.before_edge = observe
    assert await s.until_write(s.device_base + 0x18) == 4
    assert saw_spec_pop, f"{kind}: fast BTB never speculatively popped RAS behind flush"
    assert empty_flush_cycle is not None, f"{kind}: never hit flush_all && !head_valid"
    assert ras_after_flush == (2, inner_link), (
        f"{kind}: RAS after empty-ROB full flush={ras_after_flush}, expected (2, {inner_link:#x})"
    )
    if kind == "csrw_mstatus":
        assert resolved_after_flush == {
            inner_ret_pc: (inner_link, False),
            outer_ret_pc: (outer_link, False),
        }, (
            f"unexpected return mispredict after csrw mstatus flush: {resolved_after_flush}"
        )


@cocotb.test()
async def empty_rob_interrupt_restores_retired_ras(dut: Any) -> None:
    """Restore retired RAS when an interrupt fires with an empty ROB after an F0 pop."""
    s = System(dut, boot=0x8000_1800)
    s.fast_axi = True
    s.read_latency[s.boot] = 300
    outer, inner = s.boot + 0x100, s.boot + 0x200
    handler, helper = s.boot + 0x300, s.boot + 0x380
    evict_base = inner + 0x10000
    ret = enc_i_jalr(0, 1, 0)

    # Evict inner+0x40 (ret, on its own 64-byte L2 line and 32-byte L1I line)
    # from cached_fetch, L1I, and the hashed 4-way L2 (stride 64 KiB preserves
    # bits [15:6], matching both L1I and L2's XORed set index, while +0x48 stays
    # in the same 32-byte line without aliasing inner+0x40's fast-BTB set).
    for k in range(6):
        line = evict_base + k * 0x10000 + 0x48
        nxt = evict_base + (k + 1) * 0x10000 + 0x48 if k < 5 else outer
        s.program([enc_j(0, nxt - line)], line)
    for off in range(0, 64, 8):
        s.read_latency[inner + 0x40 + off] = 100

    main_code = [
        0x0000_0297,  # auipc t0, 0
        addi(6, 5, handler - s.boot),
        csr(0, 6, 0x305),  # csrw mtvec, t1
        addi(6, 0, 0x80),
        csr(0, 6, 0x304),  # csrw mie, MTIE
        addi(6, 0, 0x8),
        csr(0, 6, 0x300),  # csrw mstatus, MIE
        enc_lui(12, s.device_base >> 12),
        addi(10, 0, 0),
        enc_j(1, outer - (s.boot + 36)),  # trip 1: warm BTB on ret
        enc_j(1, evict_base + 0x48 - (s.boot + 40)),  # trip 2: evict ret line -> outer
        store(10, 12, 0x18, 3),
        enc_j(0, 0),
    ]
    outer_link = s.boot + 44
    s.program(main_code)

    outer_code = [
        addi(18, 1, 0),
        enc_j(1, inner - (outer + 4)),
        *([NOP] * 8),
        addi(10, 10, 2),
        addi(1, 18, 0),
        ret,
    ]
    inner_link = outer + 8
    outer_ret_pc = outer + 4 * (len(outer_code) - 1)
    s.program(outer_code, outer)

    inner_code = [
        *([NOP] * 16),  # 64-byte line 0 (inner .. inner + 0x3c)
        ret,  # 64-byte line 1 (inner + 0x40)
    ]
    inner_ret_pc = inner + 0x40
    s.program(inner_code, inner)

    s.program(
        [
            addi(28, 1, 0),  # mv t3, ra
            enc_j(1, helper - (handler + 4)),
            addi(1, 28, 0),  # mv ra, t3
            enc_mret(),
        ],
        handler,
    )
    s.program([addi(10, 10, 16), ret], helper)

    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    ex = cpu.branch_resolution_inst
    in_trip2 = False
    saw_spec_pop = False
    empty_streak = 0
    irq_raised = False
    empty_trap_cycle: int | None = None
    ras_after_trap: tuple[int, int] | None = None
    mret_seen = False
    resolved_after_mret: dict[int, tuple[int, bool]] = {}

    def observe() -> None:
        nonlocal in_trip2, saw_spec_pop, empty_streak, irq_raised
        nonlocal empty_trap_cycle, ras_after_trap, mret_seen
        pc_now = int(front.pc.value)
        if not in_trip2 and pc_now == evict_base + 0x48:
            in_trip2 = True
        if (
            in_trip2
            and not saw_spec_pop
            and int(front.f0_ras_pop.value)
            and pc_now == inner + 0x40
        ):
            saw_spec_pop = True
        # Wait until the ROB stays empty for 10 consecutive cycles (all 16 NOPs
        # retired while ret waits on its 100-cycle AXI refill), then raise MTIP.
        if saw_spec_pop:
            empty_streak = 0 if int(cpu.head_valid.value) else empty_streak + 1
        if empty_streak >= 10 and not irq_raised:
            irq_raised = True
            dut.i_interrupts.value = 2
        if int(cpu.trap_taken_reg.value):
            dut.i_interrupts.value = 0
            if irq_raised and empty_trap_cycle is None:
                assert int(cpu.flush_all.value) == 1
                assert int(cpu.head_valid.value) == 0, (
                    "expected empty-ROB interrupt flush"
                )
                empty_trap_cycle = s.cycle
                synth = _unpack_from_ex_ras(int(cpu.from_ex_comb_synth.value))
                assert synth["ras_misprediction"] == 1
                assert synth["ras_push_after_restore"] == 0
                assert synth["ras_pop_after_restore"] == 0
                assert synth["ras_restore_valid_count"] == 2
                assert synth["ras_restore_top"] == inner_link
        if (
            empty_trap_cycle is not None
            and ras_after_trap is None
            and s.cycle == empty_trap_cycle + 2
        ):
            ras_after_trap = (
                int(front.ras_valid_count.value),
                int(front.ras_top.value),
            )
        if empty_trap_cycle is not None and int(cpu.mret_taken_reg.value):
            mret_seen = True
        if mret_seen and int(ex.o_is_jalr_issue.value):
            issue = unpack_struct(RS_ISSUE_FIELDS, int(ex.i_rs_issue_int.value))
            pc = issue["pc"]
            if pc in (inner_ret_pc, outer_ret_pc) and pc not in resolved_after_mret:
                resolved_after_mret[pc] = (
                    int(ex.o_branch_target_resolved.value),
                    bool(int(ex.branch_mispredicted.value)),
                )

    await s.reset()
    s.before_edge = observe
    assert await s.until_write(s.device_base + 0x18) == 20
    dut.i_interrupts.value = 0
    assert saw_spec_pop, "fast BTB never speculatively popped RAS on inner ret"
    assert empty_trap_cycle is not None, "MTIP did not fire on an empty ROB"
    assert ras_after_trap == (2, inner_link), (
        f"RAS after empty-ROB interrupt={ras_after_trap}, expected (2, {inner_link:#x})"
    )
    assert resolved_after_mret == {
        inner_ret_pc: (inner_link, False),
        outer_ret_pc: (outer_link, False),
    }, f"unexpected return mispredict after empty-ROB interrupt: {resolved_after_mret}"


@cocotb.test()
async def interrupt_coinciding_with_commit_jump_miss_suppresses_freed_checkpoint(
    dut: Any,
) -> None:
    """Delay the cold JAL's recovery so its commit miss meets MTIP."""
    await _interrupt_at_cold_call(dut, defer_jal=True)


@cocotb.test()
async def interrupt_after_early_jump_recovery_restores_retired_ras(dut: Any) -> None:
    """Let the JAL recover past the unresolved branch before MTIP."""
    await _interrupt_at_cold_call(dut, defer_jal=False)


async def _interrupt_at_cold_call(dut: Any, *, defer_jal: bool) -> None:
    """Take MTIP at a cold call and restore only the retired outer link.

    The device read shields MTIP while a branch waits for the loaded
    byte. The younger JAL can recover past that branch. To exercise the
    commit fallback, keep the two conditional predictions on the
    fall-through path and hold the early JAL slot empty from the cold
    call until the flush. The ROB, interrupt and RAS paths run normally.
    """
    s = System(dut, boot=0x8000_1C00)
    s.fast_axi = True
    s.read_latency[s.boot] = 300
    outer, d2 = s.boot + 0x100, s.boot + 0x200
    callee, handler = s.boot + 0x280, s.boot + 0x300
    ret = enc_i_jalr(0, 1, 0)
    blocker = 0x600  # Independent BRAM doubleword.

    main_code = [
        0x0000_0297,  # auipc t0, 0
        addi(6, 5, handler - s.boot),
        csr(0, 6, 0x305),  # csrw mtvec, t1
        enc_lui(12, s.device_base >> 12),
        NOP,
        NOP,  # Keep the outer link at the next cache line.
        addi(10, 0, 0),
        enc_j(1, outer - (s.boot + 28)),  # jal ra, outer (depth 1)
        store(10, 12, 0x18, 3),
        enc_j(0, 0),
    ]
    outer_link = s.boot + 32
    s.program(main_code)

    device = s.device_base + 8
    # Warm d2's return on trip 1 (s3=1), enable MTIP, then run trip 2
    # (s3=0) with the older load held until the cold JAL launches.
    # Both branches target the next instruction, so either direction
    # of the older branch reaches the same JAL.
    outer_prefix = [
        addi(18, 1, 0),  # mv s2, ra
        addi(19, 0, 1),  # s3 = 1 (warm-up d2 ret)
        enc_j(1, d2 - (outer + 8)),  # warm call to d2
        addi(6, 0, 0x80),
        csr(0, 6, 0x304),  # csrw mie, MTIE
        addi(6, 0, 0x8),
        csr(0, 6, 0x300),  # csrw mstatus, MIE
        addi(19, 0, 0),  # s3 = 0 (load in d2)
        enc_j(1, d2 - (outer + 32)),  # call d2
        NOP,  # align {lbu, beqz} and {jal, lbu} to 8-byte windows
        load(13, 12, 8, 4),  # lbu a3, 8(a2): device read
        enc_b(0, 13, 0, 4),  # beqz a3
    ]
    jal_pc = outer + 4 * len(outer_prefix)
    outer_suffix = [
        enc_j(1, callee - jal_pc),  # cold JAL call
        # Give the younger branch its own Device read. It cannot take
        # the recovery port from the call when the older byte arrives.
        load(14, 12, 0, 4),  # lbu a4, 0(a2)
        enc_b(0, 14, 1, 4),  # bnez a4
        addi(10, 10, 2),
        addi(1, 18, 0),  # mv ra, s2
        ret,
    ]
    s.program(outer_prefix + outer_suffix, outer)

    # Warm the return prediction on trip 1. On trip 2 the return holds
    # checkpoint zero while the branch and call allocate other slots.
    s.program(
        [
            enc_b(0, 19, 1, 28),  # bnez s3, d2 + 28 (ret)
            *([NOP] * 4),
            load(23, 0, blocker, 3),
            NOP,
            ret,
        ],
        d2,
    )
    s.program([addi(10, 10, 1), ret], callee)
    s.program([addi(10, 10, 16), enc_mret()], handler)

    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    recovery = cpu.early_misprediction_recovery_inst
    trap = cpu.trap_unit_inst
    launched = irq_raised = held = saw_early = False
    trap_cycle: int | None = None
    ras_after_trap: tuple[int, int] | None = None

    def observe() -> None:
        nonlocal launched, irq_raised, held, saw_early, trap_cycle, ras_after_trap
        if trap_cycle is None:
            if (
                int(recovery.i_jal_launch.value)
                and int(recovery.i_jal_pc.value) == jal_pc
            ):
                assert int(recovery.i_checkpoint_unresolved.value)
                launched = True
                if defer_jal:
                    recovery.jal_q_valid.value = Force(0)
                    held = True
            if (
                int(cpu.early_mispredict_active.value)
                and int(cpu.early_mispredict_pc.value) == jal_pc
            ):
                assert not defer_jal and not saw_early
                assert int(cpu.early_mispredict_is_jal.value)
                assert int(cpu.early_mispredict_is_call.value)
                assert int(cpu.early_mispredict_redirect_pc.value) == callee
                saw_early = True
        if (
            int(dut.o_axi_arvalid.value)
            and int(dut.i_axi_arready.value)
            and int(dut.o_axi_araddr.value) == device
        ):
            rob = cpu.u_tomasulo.u_rob
            assert not irq_raised and int(cpu.head_valid.value)
            assert int(rob.head_pc.value) == jal_pc - 8
            assert int(rob.head_next_valid.value)
            assert int(rob.head_next_pc.value) == jal_pc - 4
            # System samples the device byte just after this callback.
            # Make the older BEQZ correct even with random predictor RAM.
            # An older redirect would squash the call under test.
            predicted = bool(int(rob.head_next_predicted_taken.value))
            if defer_jal:
                assert not predicted
            dut._log.info("Older branch predicted taken=%d", predicted)
            s.memory[device] = 0 if predicted else 0xA5

            irq_raised = True
            dut.i_interrupts.value = 2
        if int(cpu.trap_taken.value):
            assert irq_raised and trap_cycle is None
            assert int(trap.o_trap_save_m.value)
            assert int(trap.o_trap_cause.value) == (1 << 63) | 7
            assert int(trap.o_trap_pc.value) == jal_pc
            assert int(cpu.head_valid.value)
            assert int(cpu.u_tomasulo.u_rob.head_pc.value) == jal_pc
            assert int(cpu.rob_commit_misprediction_raw.value) == defer_jal
            assert held == defer_jal and saw_early != defer_jal
            trap_cycle = s.cycle
        if trap_cycle is not None and s.cycle == trap_cycle + 1:
            dut.i_interrupts.value = 0
            if held:
                recovery.jal_q_valid.value = Release()
                held = False
            assert int(cpu.trap_taken_reg.value)
            assert int(cpu.flush_all.value)
            assert int(cpu.mispredict_recovery_pending.value) == defer_jal
            assert int(cpu.checkpoint_restore.value) == 0
            assert int(cpu.checkpoint_restore_id.value) == 0
            raw_in = _unpack_from_ex_ras(int(cpu.from_ex_branch_recovery.value))
            synth = _unpack_from_ex_ras(int(cpu.from_ex_comb_synth.value))
            dut._log.info(
                "MTIP at cycle %d, early JAL=%d, commit miss=%d, raw=%s, restore=%s",
                trap_cycle,
                saw_early,
                int(cpu.mispredict_recovery_pending.value),
                raw_in,
                synth,
            )
            assert raw_in["ras_misprediction"] == defer_jal
            assert raw_in["ras_push_after_restore"] == defer_jal
            assert raw_in["ras_pop_after_restore"] == 0
            if defer_jal:
                # A freed checkpoint and squashed push must both be ignored.
                assert int(cpu.head_valid.value)
                # The raw commit advanced the head. Its successor can
                # have the same snapshot as the retired stack, so check
                # the restore selection as well as the resulting link.
                flush = cpu.gen_full_flush_ras
                assert int(flush.ras_flush_commit_raw_q.value)
                assert not int(flush.u_ras_flush_checkpoint.i_restore_head.value)
                assert raw_in["ras_restore_tos"] == 0
                assert raw_in["ras_restore_valid_count"] == 0
                # An empty checkpoint exposes an unwritten RAM word.
                # Only the restored, nonempty stack has a defined top.
                assert raw_in["ras_push_address_after_restore"] == jal_pc + 4
            assert synth["ras_misprediction"] == 1
            assert synth["ras_push_after_restore"] == 0
            assert synth["ras_pop_after_restore"] == 0
            assert synth["ras_restore_valid_count"] == 1
            assert synth["ras_restore_top"] == outer_link
        if trap_cycle is not None and s.cycle == trap_cycle + 3:
            # Sample two clocks after the registered flush.
            ras_after_trap = (
                int(front.ras_valid_count.value),
                int(front.ras_top.value),
            )

    await s.reset()
    s.before_edge = observe
    try:
        if defer_jal:
            # Keep the fall-through path and its checkpoints in the ROB.
            front.dir_taken_f0.value = Force(0)
            front.f1_tage_cov.value = Force(0)
        # Release the older load on launch in both paths. Waiting for
        # recovery here would block the commit miss we want to exercise.
        deadline = s.cycle + 20000
        reply = None
        while s.cycle < deadline and not (launched and reply):
            await s.step()
            if s.accepted_read and s.accepted_read[0] == blocker:
                assert reply is None
                reply = s.reads.pop()
                assert reply[1] == s.accepted_read[1]
        assert launched and reply, (launched, reply, s.transactions[-10:])
        s.reads.append(reply)
        assert await s.until_write(s.device_base + 0x18, deadline - s.cycle) == 19
    finally:
        if defer_jal:
            front.dir_taken_f0.value = Release()
            front.f1_tage_cov.value = Release()
        if held:
            recovery.jal_q_valid.value = Release()
        dut.i_interrupts.value = 0
    assert trap_cycle is not None, "did not observe MTIP at the cold JAL"
    younger_reads = [
        n
        for n, op, addr, *_ in s.transactions
        if op == "read" and addr == s.device_base
    ]
    assert len(younger_reads) == 1 and younger_reads[0] > trap_cycle, younger_reads
    assert ras_after_trap == (1, outer_link), (
        f"RAS after MTIP={ras_after_trap}, expected (1, {outer_link:#x})"
    )


@cocotb.test()
async def mixed_width_retirement_and_training(dut: Any) -> None:
    """Check the complete retirement stream and commit-time branch updates."""
    from .frontend_stream import check_frontend_stream

    await check_frontend_stream(dut)


@cocotb.test()
async def aliasing_branches_and_alternate_links(dut: Any) -> None:
    """Follow bounded loops through register dependencies and coroutine calls."""
    from .frontend_random import program
    from .frontend_stream import check_stream

    for seed in (0x5EED, 0xB1A5):
        dut._log.info("Branch stream seed %d", seed)
        counts = await check_stream(dut, program(seed))
        assert all(
            counts[k]
            for k in ("aliases", "redirect", "dual", "swap", "pop", "overflow")
        ), seed


@cocotb.test()
async def branches_to_fallthrough(dut: Any) -> None:
    """Check direction from operands when both branch paths rejoin immediately."""
    from .frontend_stream import check_overlapping_branches

    await check_overlapping_branches(dut)
