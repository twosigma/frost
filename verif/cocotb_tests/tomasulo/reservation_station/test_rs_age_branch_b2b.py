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

"""Unit tests for AGE_BRANCH_SCHED and B2B_PORT1 on 16-entry dual-issue INT_RS."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from .rs_interface import RSInterface, unpack_rs_issue
from ..fu_shims.fp_shim_interface import _parse_instr_op_enum

from config import RVY

OPS = _parse_instr_op_enum()


def read_issue2(dut: Any) -> dict:
    """Unpack o_issue_2."""
    return unpack_rs_issue(int(dut.o_issue_2.value))


async def setup_rs(dut: Any) -> RSInterface:
    """Start clock, reset DUT, and initialize B2B inputs."""
    Clock(dut.i_clk, 10, unit="ns").start()
    iface = RSInterface(dut)
    await iface.reset_dut()
    dut.i_b2b_allow.value = 1
    dut.i_b2b_allow_next.value = 1
    dut.i_b2b_value.value = 0
    dut.i_b2b_value_2.value = 0
    return iface


@cocotb.test()
async def test_branch_at_entry15_and_entry0_on_port1(dut: Any) -> None:
    """A ready branch at entry 15 preempts entry 0 on port 0 while entry 0 issues on port 1."""
    iface = await setup_rs(dut)
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0

    # Entry 0: oldest ready ALU.
    iface.drive_dispatch(
        rob_tag=1,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x1111,
        src2_ready=True,
        src2_value=0x2222,
    )
    await iface.step()
    iface.clear_dispatch()

    # Entries 1..14: unready ALUs parked on tag 31.
    for idx in range(1, 15):
        iface.drive_dispatch(
            rob_tag=idx + 1,
            op=OPS["ADD"],
            src1_ready=False,
            src1_tag=31,
            src2_ready=True,
            src2_value=idx,
        )
        await iface.step()
        iface.clear_dispatch()

    # Entry 15: youngest ready branch.
    iface.drive_dispatch(
        rob_tag=16,
        op=OPS["BEQ"],
        src1_ready=True,
        src1_value=0xAAAA,
        src2_ready=True,
        src2_value=0xAAAA,
    )
    await iface.step()
    iface.clear_dispatch()
    assert iface.count == 16

    # Release both issue ports: branch at entry 15 takes port 0; ALU at entry 0 takes port 1.
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await iface.step()

    p0 = iface.read_issue()
    p1 = read_issue2(dut)
    assert p0["valid"] and p0["rob_tag"] == 16 and p0["is_branch_class"], p0
    assert p1["valid"] and p1["rob_tag"] == 1 and not p1["is_branch_class"], p1
    assert p1["src1_value"] == 0x1111 and p1["src2_value"] == 0x2222, p1
    assert iface.count == 14


@cocotb.test()
async def test_oldest_beats_lowest_index(dut: Any) -> None:
    """Older ready entries at high indices beat younger ready entries at low indices."""
    iface = await setup_rs(dut)
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0

    # Fill entries 0..11 with ready ALUs, then entries 12 and 13 with unready ALUs.
    for idx in range(12):
        iface.drive_dispatch(
            rob_tag=idx + 1,
            op=OPS["ADD"],
            src1_ready=True,
            src1_value=idx,
            src2_ready=True,
            src2_value=1,
        )
        await iface.step()
        iface.clear_dispatch()

    for idx, tag in ((12, 13), (13, 14)):
        iface.drive_dispatch(
            rob_tag=tag,
            op=OPS["XOR"],
            src1_ready=False,
            src1_tag=30,
            src2_ready=True,
            src2_value=0x100 + idx,
        )
        await iface.step()
        iface.clear_dispatch()

    assert iface.count == 14

    # Drain the 12 ready entries (entries 0..11) so entries 12 and 13 remain oldest.
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    for _ in range(7):
        await iface.step()
    assert iface.count == 2

    # Park new younger ready entries in low slots 0 and 1.
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0
    await iface.step()
    iface.drive_dispatch(
        rob_tag=15,
        op=OPS["SUB"],
        src1_ready=True,
        src1_value=0x5000,
        src2_ready=True,
        src2_value=0x10,
    )
    iface.drive_dispatch_2(
        intent_1=True,
        rob_tag=16,
        op=OPS["OR"],
        src1_ready=True,
        src1_value=0x6000,
        src2_ready=True,
        src2_value=0x20,
    )
    await iface.step()
    iface.clear_dispatch()
    iface.clear_dispatch_2()
    assert iface.count == 4

    # Wake old entries 12 and 13 via CDB while enabling both ports.
    iface.drive_cdb(tag=30, value=0xDEAD_BEEF)
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await iface.step()
    iface.clear_cdb()

    p0 = iface.read_issue()
    p1 = read_issue2(dut)
    assert p0["valid"] and p0["rob_tag"] == 13 and p0["src1_value"] == 0xDEAD_BEEF, p0
    assert p1["valid"] and p1["rob_tag"] == 14 and p1["src1_value"] == 0xDEAD_BEEF, p1

    # Younger entries at slots 0 and 1 issue on the following cycle.
    await iface.step()
    p0_next = iface.read_issue()
    p1_next = read_issue2(dut)
    assert p0_next["valid"] and p0_next["rob_tag"] == 15, p0_next
    assert p1_next["valid"] and p1_next["rob_tag"] == 16, p1_next
    assert iface.empty


@cocotb.test()
async def test_two_wide_alloc_order_and_partial_flush(dut: Any) -> None:
    """Simultaneous 2-wide dispatch orders slot 1 before slot 2; partial flush keeps order."""
    iface = await setup_rs(dut)
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0

    # Part 1: 2-wide dispatch assigns slot 1 strictly older than slot 2.
    iface.drive_dispatch(
        rob_tag=1,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x10,
        src2_ready=True,
        src2_value=0x20,
    )
    iface.drive_dispatch_2(
        intent_1=True,
        rob_tag=2,
        op=OPS["SUB"],
        src1_ready=True,
        src1_value=0x30,
        src2_ready=True,
        src2_value=0x40,
    )
    await iface.step()
    iface.clear_dispatch()
    iface.clear_dispatch_2()

    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await iface.step()
    p0 = iface.read_issue()
    p1 = read_issue2(dut)
    assert p0["valid"] and p0["rob_tag"] == 1, p0
    assert p1["valid"] and p1["rob_tag"] == 2, p1
    assert iface.empty

    # Part 2: partial flush removes younger entries without clearing age_tri;
    # older surviving entry at high slot 6 still beats younger surviving entry at slot 0.
    await iface.reset_dut()
    dut.i_b2b_allow.value = 1
    dut.i_b2b_allow_next.value = 1
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0

    # Fill slots 0..5 with ready filler entries, then slot 6 with older survivor (tag 7).
    for idx in range(6):
        iface.drive_dispatch(
            rob_tag=idx + 1,
            op=OPS["ADD"],
            src1_ready=True,
            src2_ready=True,
        )
        await iface.step()
        iface.clear_dispatch()

    iface.drive_dispatch(
        rob_tag=7,
        op=OPS["ADD"],
        src1_ready=False,
        src1_tag=29,
        src2_ready=True,
        src2_value=0x77,
    )
    await iface.step()
    iface.clear_dispatch()

    # Drain slots 0..5 so slot 6 (tag 7) stays resident as the oldest entry.
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    for _ in range(4):
        await iface.step()
    assert iface.count == 1

    # Dispatch younger survivor (tag 8) into slot 0, and doomed entries (tags 9, 10) into slots 1, 2.
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0
    await iface.step()
    iface.drive_dispatch(
        rob_tag=8,
        op=OPS["XOR"],
        src1_ready=False,
        src1_tag=29,
        src2_ready=True,
        src2_value=0x88,
    )
    iface.drive_dispatch_2(
        intent_1=True,
        rob_tag=9,
        op=OPS["ADD"],
        src1_ready=False,
        src1_tag=29,
        src2_ready=True,
    )
    await iface.step()
    iface.clear_dispatch()
    iface.clear_dispatch_2()
    iface.drive_dispatch(
        rob_tag=10,
        op=OPS["ADD"],
        src1_ready=False,
        src1_tag=29,
        src2_ready=True,
    )
    await iface.step()
    iface.clear_dispatch()
    assert iface.count == 4

    # Partial flush with head=1, flush_tag=8 kills tags 9 and 10, keeping 7 (slot 6) and 8 (slot 0).
    iface.drive_partial_flush(flush_tag=8, head_tag=1)
    await iface.step()
    iface.clear_partial_flush()
    assert iface.count == 2

    # Wake both survivors and release both ports: tag 7 (slot 6) must beat tag 8 (slot 0).
    iface.drive_cdb(tag=29, value=0x1234)
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await iface.step()
    iface.clear_cdb()

    p0 = iface.read_issue()
    p1 = read_issue2(dut)
    assert p0["valid"] and p0["rob_tag"] == 7 and p0["src2_value"] == 0x77, p0
    assert p1["valid"] and p1["rob_tag"] == 8 and p1["src2_value"] == 0x88, p1
    assert p0["op"] == OPS["ADD"] and p1["op"] == OPS["XOR"], (p0, p1)
    assert p0["src1_value"] == p1["src1_value"] == 0x1234, (
        "surviving packets did not carry the wakeup value",
        p0,
        p1,
    )
    assert iface.empty


@cocotb.test()
async def test_port1_b2b_wakeup_both_lanes_src1_src2_and_shifts(dut: Any) -> None:
    """Port 1 wakes from both ALU0 and ALU1 lanes on src1, src2, and variable/imm shifts."""
    iface = await setup_rs(dut)

    val_lane0 = 0x1122_3344_5566_771B  # low 6 bits = 0x1B = 27
    val_lane1 = 0xAABB_CCDD_EEFF_002D  # low 6 bits = 0x2D = 45
    const_a = 0xCAFE_BABE_0000_0005
    const_b = 0x0123_4567_89AB_CD07

    cases = (
        # (op_name, src1_lane, src2_lane, imm_val, expected_shamt_from_imm)
        ("ADD", 0, None, 0, False),
        ("ADD", 1, None, 0, False),
        ("ADD", None, 0, 0, False),
        ("ADD", None, 1, 0, False),
        ("SLL", None, 0, 12, False),
        ("SRL", None, 1, 12, False),
        ("SRA", 0, 1, 12, False),
        ("SLLI", 1, None, 19, True),
    )

    for op_name, s1_lane, s2_lane, imm_val, shamt_from_imm in cases:
        await iface.reset_dut()
        dut.i_b2b_allow.value = 1
        dut.i_b2b_allow_next.value = 1
        dut.i_b2b_value.value = 0
        dut.i_b2b_value_2.value = 0
        dut.i_fu_ready.value = 0
        dut.i_fu_ready_2.value = 0

        # Dispatch two producers (tag 2 -> port 0 lane 0, tag 3 -> port 1 lane 1).
        iface.drive_dispatch(
            rob_tag=2,
            op=OPS["ADD"],
            src1_ready=True,
            src1_value=1,
            src2_ready=True,
            src2_value=2,
        )
        iface.drive_dispatch_2(
            intent_1=True,
            rob_tag=3,
            op=OPS["XOR"],
            src1_ready=True,
            src1_value=3,
            src2_ready=True,
            src2_value=4,
        )
        await iface.step()
        iface.clear_dispatch()
        iface.clear_dispatch_2()

        # Dispatch two consumers: tag 4 takes port 0 (ready now or woken on lane 0),
        # tag 5 takes port 1 (woken via B2B on requested lane/source).
        p0_tag_src = 2 if s1_lane != 0 else 3
        s1_tag = 2 if s1_lane == 0 else (3 if s1_lane == 1 else 0)
        s2_tag = 2 if s2_lane == 0 else (3 if s2_lane == 1 else 0)

        iface.drive_dispatch(
            rob_tag=4,
            op=OPS["ADD"],
            src1_ready=False,
            src1_tag=p0_tag_src,
            src2_ready=True,
            src2_value=0x99,
        )
        iface.drive_dispatch_2(
            intent_1=True,
            rob_tag=5,
            op=OPS[op_name],
            src1_ready=(s1_lane is None),
            src1_tag=s1_tag,
            src1_value=const_a,
            src2_ready=(s2_lane is None),
            src2_tag=s2_tag,
            src2_value=const_b,
            imm=imm_val,
            use_imm=shamt_from_imm,
        )
        await iface.step()
        iface.clear_dispatch()
        iface.clear_dispatch_2()
        assert iface.count == 4

        # Cycle 1: issue both producers (tag 2 -> stage2/lane 0, tag 3 -> stage2b/lane 1).
        dut.i_fu_ready.value = 1
        dut.i_fu_ready_2.value = 1
        await iface.step()
        prod0 = iface.read_issue()
        prod1 = read_issue2(dut)
        assert prod0["valid"] and prod0["rob_tag"] == 2, prod0
        assert prod1["valid"] and prod1["rob_tag"] == 3, prod1

        # Cycle 2: drive ALU results onto i_b2b_value / i_b2b_value_2. Both consumers
        # wake back-to-back and issue together (tag 4 -> port 0, tag 5 -> port 1).
        dut.i_b2b_value.value = val_lane0
        dut.i_b2b_value_2.value = val_lane1
        await iface.step()

        cons0 = iface.read_issue()
        cons1 = read_issue2(dut)
        assert cons0["valid"] and cons0["rob_tag"] == 4, (op_name, cons0)
        assert (
            cons1["valid"] and cons1["rob_tag"] == 5 and cons1["op"] == OPS[op_name]
        ), (
            op_name,
            cons1,
        )

        exp_s1 = val_lane0 if s1_lane == 0 else (val_lane1 if s1_lane == 1 else const_a)
        exp_s2 = val_lane0 if s2_lane == 0 else (val_lane1 if s2_lane == 1 else const_b)
        assert cons1["src1_value"] == exp_s1, (
            op_name,
            s1_lane,
            cons1["src1_value"],
            exp_s1,
        )
        assert cons1["src2_value"] == exp_s2, (
            op_name,
            s2_lane,
            cons1["src2_value"],
            exp_s2,
        )

        if op_name in {"SLL", "SRL", "SRA", "SLLI", "SRLI", "SRAI"}:
            exp_shamt = (imm_val & 0x3F) if shamt_from_imm else (exp_s2 & 0x3F)
            assert int(dut.o_issue_shift_amount_2.value) == exp_shamt, (
                op_name,
                s1_lane,
                s2_lane,
                int(dut.o_issue_shift_amount_2.value),
                exp_shamt,
            )
        assert iface.empty


if RVY:

    @cocotb.test()
    async def test_two_address_changes_and_dependents(dut: Any) -> None:
        """Hold both results for the tag check, then wake and preserve full values."""
        iface = await setup_rs(dut)
        for flush in (False, True):
            dut.i_fu_ready.value = 0
            dut.i_fu_ready_2.value = 0
            for tag, op0, op1 in ((2, "YADD", "YADDRW"), (4, "YMV", "YMV")):
                for port, send in enumerate(
                    (iface.drive_dispatch, iface.drive_dispatch_2)
                ):
                    send(
                        **({"intent_1": True} if port else {}),
                        rob_tag=tag + port,
                        op=OPS[op1 if port else op0],
                        src1_ready=tag == 2,
                        src1_tag=tag - 2 + port,
                        src1_value=0x11 + port,
                        src2_ready=True,
                        src2_value=0x22 + port,
                    )
                await iface.step()
                iface.clear_dispatch()
                iface.clear_dispatch_2()
            dut.i_fu_ready.value = 1
            dut.i_fu_ready_2.value = 1
            await iface.step()
            assert not iface.read_issue()["valid"] and not read_issue2(dut)["valid"]
            assert not int(dut.o_issue_staged.value) and not int(
                dut.o_issue_2_staged.value
            )
            assert iface.count == 2
            if flush:
                iface.drive_partial_flush(flush_tag=2, head_tag=1)
            await iface.step()
            iface.clear_partial_flush()
            p0, p1 = iface.read_issue(), read_issue2(dut)
            assert p0["valid"] and p0["rob_tag"] == 2
            if flush:
                assert not p1["valid"] and iface.empty
            else:
                assert p1["valid"] and p1["rob_tag"] == 3
                assert iface.count == 2
                # Hold both checked producers under adapter backpressure.
                dut.i_fu_ready.value = 0
                dut.i_fu_ready_2.value = 0
                await iface.step()
                assert iface.count == 2
                dut.i_fu_ready.value = 1
                dut.i_fu_ready_2.value = 1
                dut.i_b2b_value.value = (1 << 128) | 0x40
                dut.i_b2b_value_2.value = (1 << 128) | 0x80
                await iface.step()
                for port, pkt in enumerate((iface.read_issue(), read_issue2(dut))):
                    assert pkt["valid"] and pkt["rob_tag"] == 4 + port
                    assert pkt["src1_value"] == (1 << 128) | (0x40 << port)
            await iface.step()
            assert not iface.read_issue()["valid"] and not read_issue2(dut)["valid"]


@cocotb.test()
async def test_stage_admission_empty_refill_and_branch_hint(dut: Any) -> None:
    """Empty stage-2 slots refill without emitting, and stage-2 reports branch vs JALR hints."""
    iface = await setup_rs(dut)
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 0

    # Dispatch a pure conditional branch (BEQ), a JALR, and an ADD.
    iface.drive_dispatch(
        rob_tag=1,
        op=OPS["BEQ"],
        src1_ready=True,
        src1_value=0x1234,
        src2_ready=True,
        src2_value=0x1234,
        imm=0x200,
    )
    iface.drive_dispatch_2(
        intent_1=True,
        rob_tag=2,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x10,
        src2_ready=True,
        src2_value=0x20,
    )
    await iface.step()
    iface.clear_dispatch()
    iface.clear_dispatch_2()

    iface.drive_dispatch(
        rob_tag=3,
        op=OPS["JALR"],
        src1_ready=True,
        src1_value=0x8000,
        src2_ready=True,
        imm=0x4004,
        pc=0x4000,
        link_addr=0x4004,
    )
    await iface.step()
    iface.clear_dispatch()
    assert iface.count == 3
    assert int(dut.o_issue_staged.value) == 0
    assert int(dut.o_issue_2_staged.value) == 0

    # Empty stage2/stage2b refill when i_fu_ready/i_fu_ready_2 are high:
    # neither port emits o_issue.valid on the refill cycle itself.
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await Timer(1, unit="ps")
    assert not iface.read_issue()["valid"]
    assert not read_issue2(dut)["valid"]
    await iface.step()
    assert int(dut.o_issue_staged.value) == 1
    assert int(dut.o_issue_2_staged.value) == 1
    # Port 0 took BEQ (non-writing, non-JALR); port 1 took ADD (writer).
    assert int(dut.o_issue_writes_cdb_hint.value) == 0
    assert int(dut.o_issue_is_jalr.value) == 0
    assert int(dut.o_issue_writes_cdb_hint_2.value) == 1

    # Hold port 1 while port 0 consumes BEQ and refills JALR on the same cycle.
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 0
    await Timer(1, unit="ps")
    p0 = iface.read_issue()
    p1 = read_issue2(dut)
    assert p0["valid"] and p0["rob_tag"] == 1 and p0["op"] == OPS["BEQ"], p0
    assert not p1["valid"], p1
    await iface.step()

    # JALR is staged on port 0 (writes_cdb_hint=1, is_jalr=1); ADD remains held on port 1.
    assert int(dut.o_issue_staged.value) == 1
    assert int(dut.o_issue_2_staged.value) == 1
    assert int(dut.o_issue_writes_cdb_hint.value) == 1
    assert int(dut.o_issue_is_jalr.value) == 1

    # Hold port 0 (e.g., pending ALU adapter) and release port 1 to consume ADD.
    dut.i_fu_ready.value = 0
    dut.i_fu_ready_2.value = 1
    await Timer(1, unit="ps")
    assert not iface.read_issue()["valid"]
    add = read_issue2(dut)
    assert add["valid"] and add["rob_tag"] == 2 and add["op"] == OPS["ADD"], add
    assert (add["src1_value"], add["src2_value"]) == (0x10, 0x20), add
    await iface.step()
    assert int(dut.o_issue_staged.value) == 1
    assert int(dut.o_issue_2_staged.value) == 0
    assert int(dut.o_issue_is_jalr.value) == 1

    # Release port 0: JALR issues once and drains the station.
    dut.i_fu_ready.value = 1
    await Timer(1, unit="ps")
    p0_jalr = iface.read_issue()
    assert (
        p0_jalr["valid"] and p0_jalr["rob_tag"] == 3 and p0_jalr["op"] == OPS["JALR"]
    ), p0_jalr
    assert (
        p0_jalr["src1_value"],
        p0_jalr["pc"],
        p0_jalr["link_addr"],
    ) == (0x8000, 0x4000, 0x4004), p0_jalr
    assert not read_issue2(dut)["valid"]
    await iface.step()
    assert int(dut.o_issue_staged.value) == 0
    assert int(dut.o_issue_2_staged.value) == 0
    assert iface.empty


@cocotb.test()
@cocotb.parametrize(recovery=["cut", "reset", "drain"])
async def test_full_window_forward_then_recover(dut: Any, recovery: str) -> None:
    """Wake a branch and shift in the last two rows, then hold the shift."""
    port = await setup_rs(dut)
    dut.i_rob_head_tag.value = 16
    words = {16: 0x8000_0000_0000_1111, 17: 0xFFFF_0000_0000_2222}
    # Keep twelve older dependent adds asleep while both independent
    # producers and their two consumers enter rows 12 through 15.
    for tag in range(18, 30, 2):
        port.drive_dispatch(rob_tag=tag, op=OPS["ADD"], src1_tag=16, src2_tag=17)
        port.drive_dispatch_2(
            intent_1=True, rob_tag=tag + 1, op=OPS["ADD"], src1_tag=17, src2_tag=16
        )
        await port.step()
        port.clear_dispatch()
        port.clear_dispatch_2()
    a, b = 0xFFFF_0000_0000_0027, 0x8000_0000_0000_000D
    port.drive_dispatch(
        rob_tag=30,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=a,
        src2_ready=True,
        src2_value=4,
    )
    port.drive_dispatch_2(
        intent_1=True,
        rob_tag=31,
        op=OPS["XOR"],
        src1_ready=True,
        src1_value=b,
        src2_ready=True,
        src2_value=6,
    )
    await port.step()
    port.clear_dispatch()
    port.clear_dispatch_2()
    port.drive_dispatch(
        rob_tag=0,
        op=OPS["BEQ" if recovery == "drain" else "BNE"],
        src1_tag=30,
        src2_tag=31,
        pc=0x1000,
        imm=0x2000,
        has_checkpoint=True,
        checkpoint_id=2,
    )
    port.drive_dispatch_2(
        intent_1=True, rob_tag=1, op=OPS["SRA"], src1_tag=31, src2_tag=30
    )
    await port.step()
    port.clear_dispatch()
    port.clear_dispatch_2()
    assert port.count == 16 and port.full and port.full_for_2
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await port.step()
    producers = (port.read_issue(), read_issue2(dut))
    assert [p["rob_tag"] for p in producers if p["valid"]] == [30, 31]
    assert (port.count, port.full_for_2) == (14, False)
    first, second = a + 4, b ^ 6
    dut.i_b2b_value.value = first
    dut.i_b2b_value_2.value = second
    await port.step()
    assert port.count == 12
    dut.i_b2b_value.value = 0
    dut.i_b2b_value_2.value = 0
    dut.i_fu_ready_2.value = 0
    port.drive_cdb(30, first)
    port.drive_cdb_2(31, second)
    await Timer(1, unit="ns")
    branch = port.read_issue()
    assert branch["valid"] and branch["rob_tag"] == 0 and branch["is_branch_class"]
    assert (branch["src1_value"], branch["src2_value"]) == (first, second)
    assert not read_issue2(dut)["valid"] and dut.o_issue_2_staged.value
    await port.step()
    port.clear_cdb()
    port.clear_cdb_2()
    dut.i_fu_ready.value = 0
    await port.step()
    assert dut.o_issue_2_staged.value

    # The older producers broadcast in reverse order on the recovery edge.
    # A held wrong-path packet must not consume a tag after the cut.
    port.drive_cdb(17, words[17])
    port.drive_cdb_2(16, words[16])
    if recovery == "cut":
        port.drive_partial_flush(flush_tag=0, head_tag=16)
    elif recovery == "reset":
        dut.i_rst_n.value = 0
    await port.step()
    port.clear_cdb()
    port.clear_cdb_2()
    port.clear_partial_flush()
    dut.i_rst_n.value = 1
    assert bool(dut.o_issue_2_staged.value) == (recovery == "drain")
    assert port.count == (0 if recovery == "reset" else 12)
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await Timer(1, unit="ns")
    shift = read_issue2(dut)
    assert shift["valid"] == (recovery == "drain")
    if shift["valid"]:
        assert (shift["rob_tag"], shift["op"]) == (1, OPS["SRA"])
        assert (shift["src1_value"], shift["src2_value"]) == (second, first)
        assert int(dut.o_issue_shift_amount_2.value) == first % 64

    # Refill during the first selection after recovery. The replacement
    # has the discarded tag and different operands and operation.
    fresh = {"cut": 1, "reset": 0, "drain": 2}[recovery]
    port.drive_dispatch(
        rob_tag=fresh,
        op=OPS["SUB"],
        src1_ready=True,
        src1_value=9,
        src2_ready=True,
        src2_value=4,
    )
    expected = (
        []
        if recovery == "reset"
        else [
            (tag, OPS["ADD"], words[16 + tag % 2], words[17 - tag % 2])
            for tag in range(18, 30)
        ]
    )
    expected.append((fresh, OPS["SUB"], 9, 4))
    observed = []
    for _ in range(9):
        await port.step()
        port.clear_dispatch()
        for packet in (port.read_issue(), read_issue2(dut)):
            if packet["valid"]:
                observed.append(
                    tuple(
                        packet[k] for k in ("rob_tag", "op", "src1_value", "src2_value")
                    )
                )
    assert observed == expected
    assert (
        port.empty and not dut.o_issue_staged.value and not dut.o_issue_2_staged.value
    )


@cocotb.test()
async def test_four_wake_sources_on_one_edge(dut: Any) -> None:
    """Both ports capture ALU forwards and both CDB lanes on the same edge."""
    iface = await setup_rs(dut)
    mask = (1 << 64) - 1
    # Two producers issue first: tag 2 on port 0 (ALU lane 0) and tag 3 on
    # port 1 (lane 1). Tags 20 and 21 belong to units outside the station
    # and arrive on CDB lanes 0 and 1 on the edge after the producers issue.
    left = (0x7FFF_FFFF_0000_0010, 0x0123_4567_89AB_CDEF)
    right = (0x0000_0001_FFFF_FFF0, 0xF0F0_0F0F_1234_5678)
    words = {
        "b0": (left[0] + right[0]) & mask,
        "b1": left[1] ^ right[1],
        "c0": 0x8000_0000_C0C0_0000,
        "c1": 0x4000_0000_C1C1_0001,
    }
    tags = {"b0": 2, "b1": 3, "c0": 20, "c1": 21}
    order = ("b0", "b1", "c0", "c1")
    # Each source feeds each of the four operand positions once, beside a
    # different source. Two more cases wake both operands from one result.
    cases = [tuple(order[(k + n) % 4] for n in range(4)) for k in range(4)]
    cases += [("c1", "c1", "b0", "b0"), ("c0", "b1", "c0", "b1")]
    for case in cases:
        await iface.reset_dut()
        dut.i_b2b_allow.value = 1
        dut.i_b2b_allow_next.value = 1
        dut.i_rob_head_tag.value = 16
        dut.i_fu_ready.value = 0
        dut.i_fu_ready_2.value = 0
        iface.drive_dispatch(
            rob_tag=2,
            op=OPS["ADD"],
            src1_ready=True,
            src1_value=left[0],
            src2_ready=True,
            src2_value=right[0],
        )
        iface.drive_dispatch_2(
            intent_1=True,
            rob_tag=3,
            op=OPS["XOR"],
            src1_ready=True,
            src1_value=left[1],
            src2_ready=True,
            src2_value=right[1],
        )
        await iface.step()
        for drive, tag, (src1, src2) in (
            (iface.drive_dispatch, 4, case[:2]),
            (lambda **kw: iface.drive_dispatch_2(intent_1=True, **kw), 5, case[2:]),
        ):
            drive(
                rob_tag=tag,
                op=OPS["ADD"],
                src1_ready=False,
                src1_tag=tags[src1],
                src2_ready=False,
                src2_tag=tags[src2],
            )
        await iface.step()
        iface.clear_dispatch()
        iface.clear_dispatch_2()
        assert iface.count == 4

        dut.i_fu_ready.value = 1
        dut.i_fu_ready_2.value = 1
        await iface.step()
        assert iface.read_issue()["rob_tag"] == 2 and read_issue2(dut)["rob_tag"] == 3

        dut.i_b2b_value.value = words["b0"]
        dut.i_b2b_value_2.value = words["b1"]
        iface.drive_cdb(tags["c0"], words["c0"])
        iface.drive_cdb_2(tags["c1"], words["c1"])
        await iface.step()
        dut.i_b2b_value.value = 0
        dut.i_b2b_value_2.value = 0
        iface.clear_cdb()
        iface.clear_cdb_2()
        for packet, tag, (src1, src2) in (
            (iface.read_issue(), 4, case[:2]),
            (read_issue2(dut), 5, case[2:]),
        ):
            assert packet["valid"] and packet["rob_tag"] == tag, (case, packet)
            assert (packet["src1_value"], packet["src2_value"]) == (
                words[src1],
                words[src2],
            ), (case, tag, hex(packet["src1_value"]), hex(packet["src2_value"]))
        assert iface.empty
        await iface.step()
        assert not iface.issue_valid and not read_issue2(dut)["valid"]


@cocotb.test()
async def test_high_rows_repair_and_deferred_lane(dut: Any) -> None:
    """Combine deferred and repaired operands in the high rows across tag wrap."""
    iface = await setup_rs(dut)
    # Tags 10 through 16 are older producers outside this station. Tag 10
    # blocks the ROB and keeps rows 0 through 13 asleep.
    dut.i_rob_head_tag.value = 10
    for tag in range(17, 31, 2):
        iface.drive_dispatch(rob_tag=tag, op=OPS["ADD"], src1_tag=10, src2_tag=10)
        iface.drive_dispatch_2(
            intent_1=True, rob_tag=tag + 1, op=OPS["ADD"], src1_tag=10, src2_tag=10
        )
        await iface.step()
    assert iface.count == 14

    # Both first operands arrive on lane 1 at dispatch. The other two
    # producers completed earlier and will only be visible via repair.
    saved = 0x8123_4567_89AB_CDEF
    addend = 0x1234_5678_ABCD_0013
    amount = 0xFEDC_BA98_7654_0027
    iface.drive_cdb(16, 0x1616)
    iface.drive_cdb_2(11, saved)
    iface.drive_dispatch(rob_tag=31, op=OPS["ADD"], src1_tag=11, src2_tag=12)
    iface.drive_dispatch_2(
        intent_1=True, rob_tag=0, op=OPS["SRA"], src1_tag=11, src2_tag=13
    )
    await iface.step()
    iface.clear_dispatch()
    iface.clear_dispatch_2()
    assert iface.count == 16 and iface.full

    # Change both lanes during deferred delivery. Repair supplies the second
    # operands only, so both first operands must come from the saved lane.
    iface.drive_cdb(14, 0x1414)
    iface.drive_cdb_2(15, 0x1515)
    iface.drive_repair(2, 12, addend)
    iface.drive_repair(5, 13, amount)
    dut.i_fu_ready.value = 1
    dut.i_fu_ready_2.value = 1
    await iface.step()
    assert iface.count == 16 and not iface.issue_valid and not read_issue2(dut)["valid"]
    iface.clear_repairs()
    iface.clear_cdb()
    iface.clear_cdb_2()
    await iface.step()

    first, second = iface.read_issue(), read_issue2(dut)
    assert iface.count == 14
    assert first["valid"] and (first["rob_tag"], first["op"]) == (31, OPS["ADD"])
    assert second["valid"] and (second["rob_tag"], second["op"]) == (0, OPS["SRA"])
    assert (first["src1_value"], first["src2_value"]) == (saved, addend)
    assert (second["src1_value"], second["src2_value"]) == (saved, amount)
    assert int(dut.o_issue_shift_amount_2.value) == 39

    dut.i_fu_ready_2.value = 0
    await iface.step()
    assert not iface.issue_valid and not read_issue2(dut)["valid"]
    assert dut.o_issue_2_staged.value
    dut.i_fu_ready_2.value = 1
    await Timer(1, unit="ns")
    assert read_issue2(dut) == second
    assert int(dut.o_issue_shift_amount_2.value) == 39
    await iface.step()
    assert not iface.issue_valid and not read_issue2(dut)["valid"]
