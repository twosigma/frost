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
from cocotb_tests.cpu_structs import PD_TO_ID_FIELDS, RS_ISSUE_FIELDS
from cocotb_tests.if_stage.branch_prediction.test_ittage_predictor import (
    _clear_rows,
    _word,
)
from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from encoders.instruction_encode import (
    enc_b,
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
