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


class LostIttageCallLinkError(AssertionError):
    """The taken call's ITTAGE redirect loses its push and RET uses the older link."""


@cocotb.xfail(
    raises=LostIttageCallLinkError,
    reason="ITTAGE overrides a taken call and restores the pre-call RAS without its push",
)
@cocotb.test()
async def ittage_override_preserves_call_link(dut: Any) -> None:
    """Keep an indirect call's RAS push when ITTAGE corrects a taken BTB hit."""
    s = System(dut, boot=0x8000_0000)
    entry, via, call = s.boot + 0x24, s.boot + 0x80, s.boot + 0x100
    a, b = s.boot + 0x184, s.boot + 0x1C0
    link, outer, ret_pc = call + 4, s.boot + 4, a + 8
    jalr = enc_i_jalr(0, 7, 1)  # jalr ra, 0(x7)
    ret = enc_i_jalr(0, 1, 0)

    # Keep a distinct older link on the stack so a lost push steers RET
    # to the wrong PC even though its BTB entry remembers the right target.
    s.program([enc_j(5, entry - s.boot), enc_j(0, 0)])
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
    # At the JALR these are 00 01 00 00 (entry, via, call with zero padding),
    # 01 01 00 00 (A, link, via, call), then 00 01 00 00 (B, link, via, call).
    # The third call can thus reuse A's entry while the fast BTB predicts B.
    s.program([enc_j(0, call - via)], via)
    s.program(
        [
            jalr,
            addi(11, 11, -1),
            enc_b(0, 11, 0, 12),  # beqz x11, done
            enc_i(a ^ b, 7, 4, 7),  # xori x7, x7, A ^ B
            enc_j(0, via - (call + 16)),
            store(1, 12, 0x10, 3),  # done
            store(10, 12, 0x18, 3),
            enc_j(0, 0),
        ],
        call,
    )
    # Each callee appends a hex digit to x10. A, B, A must produce 0x121.
    for target, digit in ((a, 1), (b, 2)):
        s.program([enc_i(4, 10, 1, 10), addi(10, 10, digit), ret], target)

    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    pd = cpu.pd_stage_inst
    ex = cpu.branch_resolution_inst
    trained: list[int] = []
    fast_push: tuple[int, int] | None = None
    restore_push: bool | None = None
    stack: tuple[int, int] | None = None
    resolved: dict[int, tuple[int, int, bool]] = {}

    def observe() -> None:
        nonlocal fast_push, restore_push, stack
        if int(cpu.itt_train_valid.value):
            trained.append(int(cpu.itt_train_target.value) << 1)
            dut._log.info("cycle %d ITTAGE train %#x", s.cycle, trained[-1])

        if restore_push is None:
            if int(front.f0_ras_push.value) and int(front.pc.value) == call:
                fast_push = (
                    int(front.f0_btb_eff_target.value),
                    int(front.f0_ras_link.value),
                )
                dut._log.info("cycle %d fast target=%#x push=%#x", s.cycle, *fast_push)
            # pd_ras_restore qualifies the redirect against stalls and flushes.
            if not (
                int(front.pd_ras_restore.value) and int(pd.pd_itt_redirect_r.value)
            ):
                return
            packet = unpack_struct(PD_TO_ID_FIELDS, int(cpu.from_pd_to_id.value))
            assert packet["program_counter"] == call and packet["instruction"] == jalr
            assert packet["btb_predicted_taken"] and packet["btb_predicted_target"] == b
            assert int(cpu.pd_redirect_target.value) == a and trained == [a, b]
            assert fast_push == (b, link)
            assert packet["ras_checkpoint_valid_count"] == 1
            assert packet["ras_checkpoint_top"] == outer
            restore_push = bool(int(cpu.pd_redirect_ras_push.value))
            dut._log.info(
                "cycle %d ITTAGE redirects %#x from %#x to %#x, restore push=%d",
                s.cycle,
                call,
                b,
                a,
                restore_push,
            )

        # Sample the restored stack at the matching RET, before its pop.
        if (
            stack is None
            and int(front.f0_launch.value)
            and int(front.pc.value) == ret_pc
        ):
            stack = (int(front.ras_valid_count.value), int(front.ras_top.value))
            dut._log.info("cycle %d RET fetch count=%d top=%#x", s.cycle, *stack)
            assert int(front.f0_ras_pop.value)

        if int(ex.o_is_jalr_issue.value):
            issue = unpack_struct(RS_ISSUE_FIELDS, int(ex.i_rs_issue_int.value))
            pc = issue["pc"]
            if pc in (call, ret_pc) and pc not in resolved:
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
    s.before_edge = observe
    signature = await s.until_write(s.device_base + 0x18)
    ra = next(v for _, addr, v in s.effects if addr == s.device_base + 0x10)
    dut._log.info("architectural ra=%#x callee signature=%#x", ra, signature)
    assert (ra, signature) == (link, 0x121)
    assert restore_push is not None, "no accepted ITTAGE override"
    assert resolved.get(call) == (a, a, False), "call needed execution recovery"

    # Only the observed lost push and corresponding wrong prediction are
    # expected. Missing training, coverage and architectural errors still fail.
    if (
        not restore_push
        and stack == (1, outer)
        and resolved.get(ret_pc) == (outer, link, True)
    ):
        raise LostIttageCallLinkError(
            f"RAS and RET prediction used outer link {outer:#x} instead of {link:#x}"
        )
    assert stack == (2, link)
    assert resolved.get(ret_pc) == (link, link, False)
