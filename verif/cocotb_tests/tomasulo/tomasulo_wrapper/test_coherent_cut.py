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

"""The coherent cut covers returned observations and delayed cached responses."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import AllocationRequest
from cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_coherence import (
    LINE,
    SLOT,
    WORD,
    _mem_rs,
    _admit_now,
    _invalidate_now,
    _release,
)
from cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper import (
    OP_LR_W,
    OP_LW,
    OP_SW,
    RS_MEM,
    make_int_req,
    make_store_req,
    setup_test,
    wait_for_cdb,
    wait_for_commit,
)
from cocotb_tests.tomasulo.tomasulo_wrapper.tomasulo_interface import TomasuloInterface


async def issue(
    dut_if: TomasuloInterface, tag: int, op: int, address: int, value: int = 0
) -> None:
    """Send a memory operation with ready operands to the reservation station."""
    dut_if.drive_rs_dispatch(**_mem_rs(tag, op, address, value))
    await dut_if.step()
    dut_if.clear_rs_dispatch()


async def request(dut_if: TomasuloInterface) -> dict:
    """Return the launched read and its cached slot after a bounded wait."""
    for _ in range(30):
        req = dut_if.read_lq_mem_request()
        if req["en"]:
            return req
        await dut_if.step()
    raise AssertionError("read did not launch")


async def cut(dut: Any, dut_if: TomasuloInterface) -> None:
    """Capture hold precedes admission and remains asserted through invalidation."""
    dut.i_coh_admit_addr.value = LINE
    dut.i_coh_cut_capture_addr.value = LINE
    dut.i_coherent_cut_hold.value = 1
    await _admit_now(dut, dut_if)
    assert int(dut.i_coherent_cut_hold.value)
    await _invalidate_now(dut, dut_if, require_cut_hold=True)
    dut.i_coherent_cut_hold.value = 0
    await _release(dut, dut_if)


@cocotb.test()
async def returned_l1_and_l0_observations(dut: Any) -> None:
    """Both returned L1 values and L0 hits remain replayable after LQ release."""
    dut_if, _ = await setup_test(dut)
    dut.i_coherent_store_ready.value = 1
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)
    first = await dut_if.dispatch(make_int_req(pc=0x3000, rd=5))
    await issue(dut_if, first, OP_LW, WORD)
    req = await request(dut_if)
    await dut_if.step()
    dut_if.drive_lq_mem_response(0x11223344, cached=True, slot=req["id"])
    cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == first and cdb.value == 0x11223344
    dut_if.clear_lq_mem_response()
    for _ in range(5):
        await dut_if.step()
    second = await dut_if.dispatch(make_int_req(pc=0x3004, rd=6))
    await issue(dut_if, second, OP_LW, WORD)
    for _ in range(30):
        assert not dut_if.read_lq_mem_request()["en"]
        cdb = dut_if.read_cdb_output()
        if cdb.valid and cdb.tag == second:
            assert cdb.value == 0x11223344
            break
        await dut_if.step()
    else:
        raise AssertionError("L0 hit did not return")
    for _ in range(5):
        await dut_if.step()
    assert int(dut.o_lq_count.value) == 0
    await cut(dut, dut_if)
    replay = int(dut.u_rob.rob_replay.value)
    assert replay & (1 << first) and replay & (1 << second)


@cocotb.test()
async def returned_forward_observation(dut: Any) -> None:
    """Check the coherent cut of a returned SQ forwarding value."""
    dut_if, _ = await setup_test(dut)
    dut.i_coherent_store_ready.value = 1
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)
    store = await dut_if.dispatch(make_store_req(pc=0x4000))
    await issue(dut_if, store, OP_SW, WORD, 0x55667788)
    for _ in range(8):
        await dut_if.step()
    load = await dut_if.dispatch(make_int_req(pc=0x4004, rd=7))
    await issue(dut_if, load, OP_LW, WORD)
    for _ in range(30):
        assert not dut_if.read_lq_mem_request()["en"]
        cdb = dut_if.read_cdb_output()
        if cdb.valid and cdb.tag == load:
            assert cdb.value == 0x55667788
            break
        await dut_if.step()
    else:
        raise AssertionError("forwarded value did not return")
    await cut(dut, dut_if)
    assert int(dut.u_rob.rob_replay.value) & (1 << load)


@cocotb.test()
async def delayed_lr_cannot_reserve_or_fill_after_cut(dut: Any) -> None:
    """Check reservation and L0 suppression for delayed LR responses."""
    dut_if, _ = await setup_test(dut)
    for delay in (0, 1, 4, 11):
        await dut_if.reset_dut()
        dut.i_coherent_store_ready.value = 1
        dut.i_coherent_cut_hold.value = 0
        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(True)
        lr = await dut_if.dispatch(
            AllocationRequest(pc=0x5000, dest_reg=5, dest_valid=True, is_lr=True)
        )
        await issue(dut_if, lr, OP_LR_W, WORD)
        req = await request(dut_if)
        await dut_if.step()
        await cut(dut, dut_if)
        for _ in range(delay):
            await dut_if.step()
        dut_if.drive_lq_mem_response(0x12345678, cached=True, slot=req["id"])
        await dut_if.step()
        dut_if.clear_lq_mem_response()
        for _ in range(8):
            await dut_if.step()
            assert not int(dut.o_coherent_reservation_valid.value)
        assert int(dut.u_rob.rob_replay.value) & (1 << lr)
        load = await dut_if.dispatch(make_int_req(pc=0x5004, rd=6))
        await issue(dut_if, load, OP_LW, WORD)
        fresh = await request(dut_if)
        assert fresh["addr"] == WORD
        await dut_if.step()
        dut_if.drive_lq_mem_response(0xCAFEBABE, cached=True, slot=fresh["id"])
        cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == load and cdb.value == 0xFFFFFFFFCAFEBABE
        dut_if.clear_lq_mem_response()


@cocotb.test()
async def unrelated_capture_preserves_lr_eligibility(dut: Any) -> None:
    """Keep an LR response eligible during a cut of another sector."""
    dut_if, _ = await setup_test(dut)
    dut.i_coherent_store_ready.value = 1
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)
    tag = await dut_if.dispatch(
        AllocationRequest(pc=0x5700, dest_reg=5, dest_valid=True, is_lr=True)
    )
    await issue(dut_if, tag, OP_LR_W, WORD)
    req = await request(dut_if)
    await dut_if.step()
    dut.i_coh_admit_addr.value = LINE + 32
    dut.i_coh_cut_capture_addr.value = LINE + 32
    dut.i_coherent_cut_hold.value = 1
    dut_if.drive_lq_mem_response(0x12345678, cached=True, slot=req["id"])
    await dut_if.step()
    dut_if.clear_lq_mem_response()
    assert int(dut.o_coherent_reservation_valid.value)
    dut.i_coherent_cut_hold.value = 0
    for _ in range(8):
        await dut_if.step()
        assert int(dut.o_coherent_reservation_valid.value)


@cocotb.test()
async def responses_cross_each_cut_edge(dut: Any) -> None:
    """Responses at capture, invalidation, compare and replay cannot escape poison."""
    dut_if, _ = await setup_test(dut)
    for is_lr in (False, True):
        for response_phase in (0, 1, 2, 3):
            await dut_if.reset_dut()
            dut.i_coherent_store_ready.value = 1
            dut.i_coherent_cut_hold.value = 0
            dut_if.set_fu_ready(RS_MEM, True)
            dut_if.set_commit_hold(True)
            tag = await dut_if.dispatch(
                AllocationRequest(pc=0x5800, dest_reg=5, dest_valid=True, is_lr=is_lr)
            )
            await issue(dut_if, tag, OP_LR_W if is_lr else OP_LW, WORD)
            req = await request(dut_if)
            await dut_if.step()
            dut.i_coh_admit_addr.value = LINE
            dut.i_coh_cut_capture_addr.value = LINE
            dut.i_coherent_cut_hold.value = 1
            if response_phase == 0:
                dut_if.drive_lq_mem_response(0x12345678, cached=True, slot=req["id"])
            await dut_if.step()
            dut_if.clear_lq_mem_response()
            if response_phase == 0 and is_lr:
                assert not int(dut.o_coherent_reservation_valid.value)
            await _admit_now(dut, dut_if)
            dut.i_coh_inval_valid.value = 1
            dut.i_coh_inval_slot.value = SLOT
            returned = response_phase == 0
            for _ in range(12):
                phase = int(dut.u_coherence_port.inval_phase_q.value)
                if response_phase != 0 and phase == response_phase:
                    dut_if.drive_lq_mem_response(
                        0x12345678, cached=True, slot=req["id"]
                    )
                    returned = True
                await dut_if.step()
                dut_if.clear_lq_mem_response()
                if phase == 3:
                    break
            else:
                raise AssertionError("invalidation did not reach the replay edge")
            dut.i_coh_inval_valid.value = 0
            await dut_if.step()
            assert returned
            assert int(dut.u_rob.rob_replay.value) & (1 << tag)
            dut.i_coherent_cut_hold.value = 0
            await _release(dut, dut_if)
            for _ in range(8):
                await dut_if.step()
                assert not int(dut.o_coherent_reservation_valid.value)
                assert int(dut.u_rob.rob_replay.value) & (1 << tag)
            following = await dut_if.dispatch(make_int_req(pc=0x5804, rd=6))
            await issue(dut_if, following, OP_LW, WORD)
            fresh = await request(dut_if)
            assert fresh["addr"] == WORD
            await dut_if.step()
            dut_if.drive_lq_mem_response(0xCAFEBABE, cached=True, slot=fresh["id"])
            cdb = await wait_for_cdb(dut_if)
            assert cdb.tag == following and cdb.value == 0xFFFFFFFFCAFEBABE
            dut_if.clear_lq_mem_response()


@cocotb.test()
async def pending_store_blocks_same_word_but_not_other_reads(dut: Any) -> None:
    """Park a conflicting load while the neighboring word makes progress."""
    for other_addr in (WORD + 4, LINE + 64):
        for holder in range(len(dut.i_coherent_block_valid)):
            dut_if, _ = await setup_test(dut)
            dut.i_coherent_store_ready.value = 0
            dut.i_coherent_store_pending.value = 1
            dut.i_coherent_block_valid.value = 1 << holder
            dut.i_coherent_block_addr.value = LINE << (64 * holder)
            dut.i_coherent_block_word_mask.value = 1 << (
                8 * holder + (WORD - LINE) // 4
            )
            dut_if.set_fu_ready(RS_MEM, True)
            dut_if.set_commit_hold(True)
            blocked = await dut_if.dispatch(make_int_req(pc=0x6000, rd=5))
            await issue(dut_if, blocked, OP_LW, WORD)
            for _ in range(8):
                await dut_if.step()
                assert not dut_if.read_lq_mem_request()["en"]
            other = await dut_if.dispatch(make_int_req(pc=0x6004, rd=6))
            await issue(dut_if, other, OP_LW, other_addr)
            req = await request(dut_if)
            assert req["addr"] == other_addr
            assert not int(dut.o_sq_committed_empty_trap.value)
            dut.i_coherent_store_pending.value = 0
            dut.i_coherent_block_valid.value = 0
            dut.i_coherent_store_ready.value = 1


@cocotb.test()
async def device_publication_waits_for_coherent_writes(dut: Any) -> None:
    """Check Device publication against both coherent write-drain owners."""
    dut_if, _ = await setup_test(dut)
    for sc_pending in (0, 1):
        await dut_if.reset_dut()
        dut.i_coherent_store_ready.value = 1
        dut.i_coherent_store_pending.value = 1 - sc_pending
        dut.i_coherent_sc_pending.value = sc_pending
        dut.i_coherent_block_valid.value = 0
        dut_if.set_fu_ready(RS_MEM, True)
        tag = await dut_if.dispatch(make_store_req(pc=0x7000))
        await issue(dut_if, tag, OP_SW, 0x40000010, 0x12345678)
        for _ in range(6):
            await dut_if.step()
        for _ in range(20):
            assert not dut_if.read_sq_mem_write()["en"]
            assert not dut_if.sq_committed_empty
            assert not int(dut.o_sq_committed_empty_trap.value)
            await dut_if.step()
        dut.i_coherent_store_pending.value = 0
        dut.i_coherent_sc_pending.value = 0
        for _ in range(30):
            write = dut_if.read_sq_mem_write()
            if write["en"]:
                assert write["addr"] == 0x40000010
                assert write["data"] & 0xFFFFFFFF == 0x12345678
                break
            await dut_if.step()
        else:
            raise AssertionError(
                "Device write did not drain after coherent publication"
            )
        await dut_if.step()
        dut_if.drive_sq_mem_write_done()
        await dut_if.step()
        dut_if.clear_sq_mem_write_done()


@cocotb.test()
async def old_word_response_crosses_two_store_handoff(dut: Any) -> None:
    """Reject stale L0 bytes when an old load crosses store capture or promotion."""
    dut_if, _ = await setup_test(dut)
    for response_edge in range(4):
        await dut_if.reset_dut()
        dut.i_coherent_store_ready.value = 1
        dut.i_coherent_store_pending.value = 0
        dut.i_coherent_block_valid.value = 0
        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(True)
        for offset, value in ((4, 0x55667788), (36, 0x99AABBCC)):
            tag = await dut_if.dispatch(make_store_req(pc=0x8000 + offset))
            await issue(dut_if, tag, OP_SW, WORD + offset, value)
            for _ in range(5):
                await dut_if.step()
        old = await dut_if.dispatch(make_int_req(pc=0x8040, rd=5))
        await issue(dut_if, old, OP_LW, WORD)
        old_request = await request(dut_if)
        await dut_if.step()
        dut_if.set_commit_hold(False)
        owned = []
        accepted = 0
        age = 0
        returned = False
        credit_turn = False
        saw_two = False
        saw_removal = False
        old_done = False
        # The private-cache contract acknowledges capture on the following edge.
        # Installation is delayed independently so both sector holds overlap.
        for _ in range(100):
            write = dut_if.read_sq_mem_write()
            capture = bool(write["en"])
            target = (
                (capture and accepted == 0)
                if response_edge == 0
                else (
                    accepted == 1 and age == 1
                    if response_edge == 1
                    else capture and accepted == 1
                    if response_edge == 2
                    else accepted == 2 and age == 10
                )
            )
            if target and not returned:
                dut_if.drive_lq_mem_response(
                    0xDEADBEEF11223344, dword=True, cached=True, slot=old_request["id"]
                )
                returned = True
            await dut_if.step()
            cdb = dut_if.read_cdb_output()
            if cdb.valid and cdb.tag == old:
                assert cdb.value == 0x11223344
                old_done = True
            dut_if.clear_lq_mem_response()
            dut_if.clear_sq_mem_write_done()
            if capture:
                owned.append(write["addr"] & ~31)
                accepted += 1
                age = 0
                dut_if.drive_sq_mem_write_done()
            else:
                age += 1
            if accepted == 2 and age == 10:
                assert len(owned) == 2
                owned.pop(0)
            if accepted == 2 and age == 18:
                owned.clear()
            dut.i_coherent_store_pending.value = int(bool(owned))
            dut.i_coherent_block_valid.value = (1 << len(owned)) - 1
            dut.i_coherent_block_addr.value = sum(
                addr << (64 * i) for i, addr in enumerate(owned)
            )
            # Grant credit on alternate cycles, so the two captures are at
            # least two cycles apart and each response edge falls where it
            # targets; the store queue may otherwise launch the second store
            # on the cycle after the first.
            credit_turn = not credit_turn
            dut.i_coherent_store_ready.value = int(len(owned) < 2 and credit_turn)
            saw_two |= len(owned) == 2
            saw_removal |= (
                accepted == 2 and int(dut.o_sq_count.value) == 0 and bool(owned)
            )
            if owned:
                assert not int(dut.o_sq_committed_empty_trap.value)
            if accepted == 2 and age >= 20 and old_done:
                break
        else:
            raise AssertionError("old load and buffered stores did not drain")
        assert returned and saw_two and saw_removal
        fresh_tag = await dut_if.dispatch(make_int_req(pc=0x8044, rd=6))
        await issue(dut_if, fresh_tag, OP_LW, WORD + 4)
        fresh = await request(dut_if)
        assert fresh["addr"] == WORD + 4
        await dut_if.step()
        dut_if.drive_lq_mem_response(
            0x5566778811223344, dword=True, cached=True, slot=fresh["id"]
        )
        cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == fresh_tag and cdb.value == 0x55667788
        dut_if.clear_lq_mem_response()


@cocotb.test()
async def old_word_response_crosses_back_to_back_store_capture(dut: Any) -> None:
    """Reject stale L0 bytes when two stores capture on consecutive cycles.

    With credit on every cycle the store queue launches the second cached store
    on the cycle after the first, as it drains a store stream. The old load's
    response lands on the first capture, on the second capture (also the cycle
    after the first), or when the first record is removed. The two captures
    carry the two stores in program order: address, byte lanes, the bytes in
    those lanes, and the store's reorder-buffer tag.
    """
    dut_if, _ = await setup_test(dut)
    for response_edge in range(3):
        await dut_if.reset_dut()
        dut.i_coherent_store_ready.value = 1
        dut.i_coherent_store_pending.value = 0
        dut.i_coherent_block_valid.value = 0
        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(True)
        expected = []
        for offset, value in ((4, 0x55667788), (36, 0x99AABBCC)):
            tag = await dut_if.dispatch(make_store_req(pc=0x8000 + offset))
            await issue(dut_if, tag, OP_SW, WORD + offset, value)
            # A word store at byte 4 of its double: lanes 4-7, low byte first.
            expected.append(
                (WORD + offset, 0xF0, list(value.to_bytes(4, "little")), tag)
            )
            for _ in range(5):
                await dut_if.step()
        old = await dut_if.dispatch(make_int_req(pc=0x8040, rd=5))
        await issue(dut_if, old, OP_LW, WORD)
        old_request = await request(dut_if)
        await dut_if.step()
        dut_if.set_commit_hold(False)
        owned = []
        captures = []
        written = []
        accepted = 0
        age = 0
        returned = False
        saw_two = False
        saw_removal = False
        old_done = False
        # The private-cache contract acknowledges capture on the following edge.
        for cycle in range(100):
            write = dut_if.read_sq_mem_write()
            capture = bool(write["en"])
            if capture:
                lanes = [
                    (write["data"] >> (8 * lane)) & 0xFF
                    for lane in range(8)
                    if (write["byte_en"] >> lane) & 1
                ]
                written.append(
                    (
                        write["addr"],
                        write["byte_en"],
                        lanes,
                        int(dut.o_coherent_sq_write_tag.value),
                    )
                )
            target = (
                capture and accepted == response_edge
                if response_edge < 2
                else accepted == 2 and age == 10
            )
            if target and not returned:
                dut_if.drive_lq_mem_response(
                    0xDEADBEEF11223344, dword=True, cached=True, slot=old_request["id"]
                )
                returned = True
            await dut_if.step()
            cdb = dut_if.read_cdb_output()
            if cdb.valid and cdb.tag == old:
                assert cdb.value == 0x11223344
                old_done = True
            dut_if.clear_lq_mem_response()
            dut_if.clear_sq_mem_write_done()
            if capture:
                captures.append(cycle)
                owned.append(write["addr"] & ~31)
                accepted += 1
                age = 0
                dut_if.drive_sq_mem_write_done()
            else:
                age += 1
            if accepted == 2 and age == 10:
                assert len(owned) == 2
                owned.pop(0)
            if accepted == 2 and age == 18:
                owned.clear()
            dut.i_coherent_store_pending.value = int(bool(owned))
            dut.i_coherent_block_valid.value = (1 << len(owned)) - 1
            dut.i_coherent_block_addr.value = sum(
                addr << (64 * i) for i, addr in enumerate(owned)
            )
            dut.i_coherent_store_ready.value = int(len(owned) < 2)
            saw_two |= len(owned) == 2
            saw_removal |= (
                accepted == 2 and int(dut.o_sq_count.value) == 0 and bool(owned)
            )
            if owned:
                assert not int(dut.o_sq_committed_empty_trap.value)
            if accepted == 2 and age >= 20 and old_done:
                break
        else:
            raise AssertionError("old load and buffered stores did not drain")
        assert len(captures) == 2 and captures[1] - captures[0] == 1, captures
        assert written == expected, (written, expected)
        assert returned and saw_two and saw_removal
        fresh_tag = await dut_if.dispatch(make_int_req(pc=0x8044, rd=6))
        await issue(dut_if, fresh_tag, OP_LW, WORD + 4)
        fresh = await request(dut_if)
        assert fresh["addr"] == WORD + 4
        await dut_if.step()
        dut_if.drive_lq_mem_response(
            0x5566778811223344, dword=True, cached=True, slot=fresh["id"]
        )
        cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == fresh_tag and cdb.value == 0x55667788
        dut_if.clear_lq_mem_response()


@cocotb.test()
async def adjacent_slot_returns_and_word_lanes(dut: Any) -> None:
    """Return younger first on consecutive edges, including killed owners and LWU."""
    b, _ = await setup_test(dut)
    for kill, unsigned in ((False, False), (False, True), (True, False)):
        await b.reset_dut()
        dut.i_coherent_store_ready.value = 1
        b.set_fu_ready(RS_MEM, True)
        b.set_commit_hold(True)
        for n, addr in enumerate((WORD, WORD + 36)):
            tag = await b.dispatch(make_int_req(0x9100 + 4 * n, 10 + n))
            assert tag == n
            args = _mem_rs(n, OP_LW, addr)
            args["mem_signed"] = not unsigned
            b.drive_rs_dispatch(**args)
            await b.step()
            b.clear_rs_dispatch()
            req = await request(b)
            assert (req["tag"], req["addr"], req["size"], req["kind"]) == (
                n,
                addr,
                2,
                0,
            )
            await b.step()
        assert len(b.reads) == 2
        if kill:
            b.drive_flush_all()
            await b.step()
            b.clear_flush_all()
        beats = (0x1122334487654321, 0xCAFEBABE55443322)
        expected = (
            [0x87654321, 0xCAFEBABE]
            if unsigned
            else [0xFFFFFFFF87654321, 0xFFFFFFFFCAFEBABE]
        )
        seen: set[int] = set()
        retired = 0
        for cycle in range(42):
            if cycle < 2:
                owner = b.read_history[1 - cycle]
                assert owner.dropped == kill and owner.cached
                b.drive_lq_mem_response(
                    beats[owner.tag], dword=True, slot=owner.slot, cached=True
                )
            elif cycle == 2:
                assert not b.reads and [r.beat for r in b.read_history] == list(beats)
                b.set_commit_hold(False)
            await Timer(1, unit="ps")
            for bus in (dut.o_cdb, dut.o_cdb_2):
                cdb = unpack_cdb_broadcast(int(bus.value))
                if cdb.valid:
                    assert not kill and not cdb.exception and cdb.tag not in seen
                    assert cdb.value == expected[cdb.tag]
                    seen.add(cdb.tag)
            for c in (b.read_commit(), b.read_commit_2()):
                if c["valid"]:
                    assert not kill and c["dest_valid"] and not c["exception"]
                    assert (c["tag"], c["value"], c["dest_reg"], c["pc"]) == (
                        retired,
                        expected[retired],
                        10 + retired,
                        0x9100 + 4 * retired,
                    )
                    retired += 1
            await b.step()
        assert retired == len(seen) == (0 if kill else 2)
    await b.reset_dut()
    b.set_fu_ready(RS_MEM, True)
    tag = await b.dispatch(
        AllocationRequest(pc=0x9200, dest_reg=5, dest_valid=True, is_lr=True)
    )
    await issue(b, tag, OP_LR_W, WORD + 4)
    req = await request(b)
    assert (req["tag"], req["addr"], req["size"], req["kind"], req["no_merge"]) == (
        0,
        WORD + 4,
        2,
        1,
        True,
    )
    await b.step()
    b.drive_lq_mem_response(0xCAFEBABE12345678, dword=True, cached=True, slot=req["id"])
    cdb = await wait_for_cdb(b)
    assert cdb.tag == 0 and cdb.value == 0xFFFFFFFFCAFEBABE and not cdb.exception
    commit = await wait_for_commit(b)
    assert commit["tag"] == 0 and commit["value"] == 0xFFFFFFFFCAFEBABE
