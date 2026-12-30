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

"""DMA coherence tests at the Tomasulo wrapper.

Drive the cache sequencer's admit, invalidate, and release handshakes against
coherence/lq_coherence_port.sv, the LQ, and the SC pending unit. Sweep cycle
alignments to check ordering with memory operations and flushes. The fixture
models CPU atomic protection and home handshakes. Its admission gate is
stimulus. The integrated debug and fault tests exercise the real CPU guard.
"""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import AllocationRequest
from cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper import (
    FU_FP_ADD,
    OP_ADD,
    OP_AMOSWAP_W,
    OP_LR_W,
    OP_LW,
    OP_SC_W,
    OP_SW,
    RS_INT,
    RS_MEM,
    make_int_req,
    make_store_req,
    setup_test,
    sext_word_to_xlen,
    wait_for_cdb,
    wait_for_commit,
    ybase,
)
from cocotb_tests.tomasulo.tomasulo_wrapper.tomasulo_interface import (
    Atomic,
    StoreWrite,
    TomasuloInterface,
)

# A cached-tier line (coherence applies to cached lines only) and a word in it.
LINE = 0x8000_4000
WORD = LINE + 8
SLOT = 0
EXC_MEM_REPLAY = 24
OBSERVE_CYCLES = 20


def _mem_rs(tag: int, op: int, addr: int, value: int = 0) -> dict[str, Any]:
    return dict(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=op,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=value,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=op in (OP_LW, OP_LR_W),
    )


def _present_admit(dut_if: TomasuloInterface, addr: int = LINE) -> None:
    dut_if.coherence_admit_requested = True
    dut_if.dut.i_coh_admit_slot.value = SLOT
    dut_if.dut.i_coh_admit_addr.value = addr
    dut_if.dut.i_coh_cut_capture_addr.value = addr
    if dut_if.model_coherent_cache:
        dut_if._drive_coherent_cache()
    else:
        dut_if.dut.i_coh_admit_valid.value = 1


def _drop_admit(dut_if: TomasuloInterface) -> None:
    dut_if.coherence_admit_requested = False
    if dut_if.model_coherent_cache:
        dut_if._drive_coherent_cache()
    else:
        dut_if.dut.i_coh_admit_valid.value = 0


async def _release(dut: Any, dut_if: TomasuloInterface) -> None:
    dut.i_coh_release_valid.value = 1
    dut.i_coh_release_slot.value = SLOT
    await dut_if.step()
    dut.i_coh_release_valid.value = 0


def _admitted(dut: Any, dut_if: TomasuloInterface) -> bool:
    """Check the mirror against sampled handshakes for this one-slot peer."""
    owned = dut_if.coherence_cut_owned
    assert bool(int(dut.u_coherence_port.adm_valid_q.value) >> SLOT & 1) == owned
    return owned


async def _wait_admitted(
    dut: Any, dut_if: TomasuloInterface, max_cycles: int = 16
) -> None:
    """Drop the request as soon as an edge accepted it."""
    for _ in range(max_cycles):
        if _admitted(dut, dut_if):
            _drop_admit(dut_if)
            return
        await dut_if.step()
    raise AssertionError("line never admitted")


async def _admit_now(dut: Any, dut_if: TomasuloInterface, max_cycles: int = 16) -> None:
    """Present an admission for LINE and return in the cycle after it fired."""
    _present_admit(dut_if)
    await dut_if.step()
    await _wait_admitted(dut, dut_if, max_cycles)


async def _invalidate_now(
    dut: Any,
    dut_if: TomasuloInterface,
    max_cycles: int = 16,
    *,
    require_cut_hold: bool = False,
) -> None:
    dut.i_coh_inval_valid.value = 1
    dut.i_coh_inval_slot.value = SLOT
    for _ in range(max_cycles):
        if require_cut_hold:
            assert int(dut.i_coherent_cut_hold.value)
        await dut_if.step()
        if require_cut_hold:
            assert int(dut.i_coherent_cut_hold.value)
        if int(dut.o_coh_inval_done.value):
            await dut_if.step()
            if require_cut_hold:
                assert int(dut.i_coherent_cut_hold.value)
            dut.i_coh_inval_valid.value = 0
            return
    raise AssertionError("invalidation never done")


async def _dispatch_amo(dut_if: TomasuloInterface) -> int:
    req = AllocationRequest(pc=0xA000, dest_reg=8, dest_valid=True, is_amo=True)
    tag = await dut_if.dispatch(req)
    assert tag == 0
    dut_if.atomic = Atomic("amo", 0, WORD, 2, 1, req.pc, 8)
    dut_if.drive_rs_dispatch(**_mem_rs(tag, OP_AMOSWAP_W, WORD, value=1))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    return tag


async def _serve_amo(
    dut: Any, dut_if: TomasuloInterface, *, admit_presented: bool
) -> None:
    """Complete the AMO read and write; admission must wait until the write completes."""
    for label in ("before the AMO's response", "in the AMO's response cycle"):
        if admit_presented:
            assert not (dut_if.coherence_admit_ready() or _admitted(dut, dut_if)), (
                f"admitted {label}"
            )
        if label.startswith("in "):
            dut_if.drive_lq_mem_response(0x76543210_FEDCBA98, dword=True)
        await dut_if.step()
    dut_if.clear_lq_mem_response()
    for _ in range(12):
        if admit_presented:
            assert not (dut_if.coherence_admit_ready() or _admitted(dut, dut_if)), (
                "admitted with the AMO in flight"
            )
        if dut_if.read_amo_mem_write()["en"]:
            break
        await dut_if.step()
    else:
        raise AssertionError("AMO never requested its write")
    for _ in range(3):  # the write phase also refuses the admission
        await dut_if.step()
        if admit_presented:
            assert not (dut_if.coherence_admit_ready() or _admitted(dut, dut_if)), (
                "admitted in the AMO's write phase"
            )
    dut_if.drive_amo_mem_write_done()
    await dut_if.step()
    dut_if.clear_amo_mem_write_done()


async def _finish_amo(dut_if: TomasuloInterface, tag: int) -> None:
    """Require the one AMO result, its retirement, installation and home U."""
    assert dut_if.atomic and dut_if.atomic.tag == tag
    for _ in range(20):
        if dut_if.rob_empty and not dut_if.coherence_atomic_active:
            op = dut_if.atomic
            assert op and op.installed and op.committed
            assert op.result == 0xFFFFFFFFFEDCBA98 and dut_if.image[WORD] == 1
            return
        await dut_if.step()
    raise AssertionError("AMO never retired")


async def _amo_admission_trial(dut: Any, dut_if: TomasuloInterface, offset: int) -> str:
    await dut_if.reset_dut()
    dut_if.set_fu_ready(
        RS_MEM, True
    )  # stays up: the AMO issues to the queue on its own
    tag = await _dispatch_amo(dut_if)

    presented = False
    admit_seen: int | None = None
    launched_at: int | None = None
    for cyc in range(OBSERVE_CYCLES):
        if cyc == offset:
            _present_admit(dut_if)
            presented = True
        await dut_if.step()
        if presented and admit_seen is None and _admitted(dut, dut_if):
            admit_seen = cyc
            _drop_admit(dut_if)
        if dut_if.atomic and dut_if.atomic.read:
            launched_at = cyc
            break

    if launched_at is not None and (admit_seen is None or launched_at < admit_seen):
        # The AMO won: admission must wait for its write to complete.
        if admit_seen is not None:
            raise AssertionError(
                f"offset {offset}: admitted at {admit_seen} with the AMO in flight"
            )
        await _serve_amo(dut, dut_if, admit_presented=presented)
        if not presented:
            _present_admit(dut_if)
            await dut_if.step()
        # The edge monitor retains the AMO result throughout this wait.
        await _wait_admitted(dut, dut_if)
        await _release(dut, dut_if)
        await _finish_amo(dut_if, tag)
        return "amo-first"

    assert admit_seen is not None, f"offset {offset}: nothing happened"
    assert launched_at != admit_seen, (
        f"offset {offset}: AMO launched on the admission edge"
    )
    assert launched_at is None, (
        f"offset {offset}: AMO launched at {launched_at} after admission at {admit_seen}"
    )
    # Admitted first: the AMO stays staged until the release.
    for _ in range(OBSERVE_CYCLES):
        await dut_if.step()
        assert not dut_if.read_lq_mem_request()["en"], (
            f"offset {offset}: AMO launched on an admitted line"
        )
    await _release(dut, dut_if)
    for _ in range(12):
        await dut_if.step()
        if dut_if.read_lq_mem_request()["en"]:
            break
    else:
        raise AssertionError(f"offset {offset}: AMO never launched after the release")
    await _serve_amo(dut, dut_if, admit_presented=False)
    await _finish_amo(dut_if, tag)
    return "admit-first"


@cocotb.test()
async def test_amo_never_splits_across_admission(dut: Any) -> None:
    """Sweep the admission across the AMO's dispatch-to-launch window."""
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    outcomes = []
    for offset in range(0, 10):
        outcomes.append(await _amo_admission_trial(dut, dut_if, offset))
    cocotb.log.info(f"outcomes by offset: {outcomes}")
    assert "admit-first" in outcomes and "amo-first" in outcomes, outcomes


async def _lr_then_sc(
    dut: Any, dut_if: TomasuloInterface, admit_before: int = 0
) -> int:
    """Run an LR to WORD to completion and dispatch an SC to it; return the SC's tag.

    With admit_before > 0 the admission is presented that many cycles before
    the SC's dispatch (after the LR retired).
    """
    dut_if.set_fu_ready(RS_MEM, True)
    req_lr = AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
    tag_lr = await dut_if.dispatch(req_lr)
    assert tag_lr == 0
    dut_if.atomic = Atomic("lr", 0, WORD, 2, 0, req_lr.pc, 5)
    dut_if.image[WORD] = 0x80000005
    dut_if.drive_rs_dispatch(**_mem_rs(tag_lr, OP_LR_W, WORD))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for _ in range(12):
        if dut_if.read_lq_mem_request()["en"]:
            break
        await dut_if.step()
    else:
        raise AssertionError("LR never launched")
    await dut_if.step()
    dut_if.drive_lq_mem_response(dut_if.image[WORD])
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_lr and cdb.value == 0xFFFFFFFF80000005
    dut_if.check_reservation()
    commit = await wait_for_commit(dut_if)
    assert commit["tag"] == tag_lr
    if admit_before:
        _present_admit(dut_if)
        for _ in range(admit_before):
            await dut_if.step()

    req_sc = AllocationRequest(
        pc=0x8004, dest_reg=6, dest_valid=True, is_sc=True, is_store=True
    )
    dut_if.drive_alloc_request(req_sc)
    ready, tag_sc, _ = dut_if.read_alloc_response()
    assert ready and tag_sc == 1
    dut_if.atomic = Atomic("sc", 1, WORD, 2, 7, req_sc.pc, 6)
    dut_if.stores[1] = StoreWrite(WORD, 2, 7, sc=True)
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(**_mem_rs(tag_sc, OP_SC_W, WORD, value=0x7))
    await dut_if.step()
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()
    return tag_sc


async def _drain_one_store(
    dut: Any, dut_if: TomasuloInterface, max_cycles: int = 16
) -> None:
    for _ in range(max_cycles):
        if dut_if.write_outstanding is not None:
            break
        await dut_if.step()
    else:
        raise AssertionError("no accepted tagged store to acknowledge")
    dut_if.drive_sq_mem_write_done()
    await dut_if.step()
    dut_if.clear_sq_mem_write_done()
    await dut_if.step()
    for _ in range(8):
        if not dut_if.coherence_home_live:
            return
        assert not dut_if.coherence_admit_ready()
        await dut_if.step()
    raise AssertionError("home U never released the store")


async def _read_after_sc(b: TomasuloInterface, expected: int) -> None:
    """Read the final image through a new LW after all protection has drained."""
    assert b.atomic and b.atomic.committed and not b.coherence_home_live
    assert b.write_outstanding is None and b.image[WORD] == expected
    b.atomic = None
    await b.step()
    assert not b.coherence_atomic_active
    assert await b.dispatch(make_int_req(pc=0x8008, rd=7)) == 2
    b.drive_rs_dispatch(**_mem_rs(2, OP_LW, WORD))
    await b.step()
    b.clear_rs_dispatch()
    served = False
    value = sext_word_to_xlen(expected)
    for _ in range(40):
        cdb = b.read_cdb_output()
        if cdb.valid:
            assert not cdb.exception and cdb.tag == 2 and cdb.value == value
            break
        req = b.read_lq_mem_request()
        await b.step()
        if req["en"]:
            assert not served and (req["tag"], req["addr"], req["size"]) == (2, WORD, 2)
            b.drive_lq_mem_response(b.image[WORD], cached=True, slot=req["id"])
            served = True
    else:
        raise AssertionError("post-SC load did not return")
    packet = await wait_for_commit(b)
    assert (packet["tag"], packet["value"], packet["dest_reg"], packet["pc"]) == (
        2,
        value,
        7,
        0x8008,
    )
    assert packet["dest_valid"] and not packet["exception"] and not b.reads


async def _sc_admission_trial(
    dut: Any, dut_if: TomasuloInterface, offset: int, *, invalidate: bool = True
) -> str:
    """Run one SC trial with the admission presented at the given offset.

    A negative offset presents the admission that many cycles before the SC
    is dispatched, so the line can be admitted while the SC's address is not
    yet known at the head.
    """
    await dut_if.reset_dut()
    tag_sc = await _lr_then_sc(dut, dut_if, admit_before=max(0, -offset))

    presented = offset < 0
    admit_seen: int | None = None
    fired_at: int | None = None
    if presented and _admitted(dut, dut_if):
        admit_seen = -1
        _drop_admit(dut_if)
    for cyc in range(OBSERVE_CYCLES):
        if cyc == offset:
            _present_admit(dut_if)
            presented = True
        await dut_if.step()
        if presented and admit_seen is None and _admitted(dut, dut_if):
            admit_seen = cyc
            _drop_admit(dut_if)
        if dut_if.sc_fired:
            fired_at = cyc
            break

    if fired_at is not None and (admit_seen is None or fired_at < admit_seen):
        # The SC won: its window keeps the line refused until its store drains.
        if admit_seen is not None:
            raise AssertionError(
                f"offset {offset}: admitted at {admit_seen} inside the SC window"
            )
        commit = await wait_for_commit(dut_if)
        assert commit["tag"] == tag_sc and commit["value"] == 0
        if not presented:
            _present_admit(dut_if)
        for _ in range(4):
            await dut_if.step()
            assert not dut_if.coherence_admit_ready(), (
                f"offset {offset}: admitted before the SC's store drained"
            )
        await _drain_one_store(dut, dut_if)
        assert dut_if.image[WORD] == 7 and dut_if.atomic and dut_if.atomic.installed
        await _wait_admitted(dut, dut_if)
        await _release(dut, dut_if)
        await _read_after_sc(dut_if, 7)
        return "sc-first"

    assert admit_seen is not None, f"offset {offset}: nothing happened"
    assert fired_at != admit_seen, f"offset {offset}: SC fired on the admission edge"
    assert fired_at is None, (
        f"offset {offset}: SC fired at {fired_at} after admission at {admit_seen}"
    )
    for _ in range(OBSERVE_CYCLES):
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        assert not (cdb.valid and cdb.tag == tag_sc), (
            f"offset {offset}: SC fired on an admitted line"
        )
    assert dut_if.cut_clean is False
    if invalidate:
        await _invalidate_now(dut, dut_if, require_cut_hold=True)
        dut_if.check_reservation()
        assert dut_if.reservation is None
        # The write may even restore the old value. Either write breaks LR.
        dut_if.image[WORD] = 0xDEADBEEF if offset % 2 else 0x80000005
    final = dut_if.image[WORD]
    await _release(dut, dut_if)
    # An invalidated SC can fail locally during the invalidate/release
    # handshake. The peer records both pulses even inside those helpers.
    op = dut_if.atomic
    assert op and op.tag == tag_sc
    for _ in range(40):
        if op.committed:
            break
        await dut_if.step()
    assert op.committed and op.result == int(invalidate), op
    if invalidate:
        for _ in range(16):
            await dut_if.step()
            assert dut_if.write_outstanding is None
        assert dut_if.sq_empty and dut_if.image[WORD] == final
    else:
        await _drain_one_store(dut, dut_if)
        assert dut_if.image[WORD] == 7
    await _read_after_sc(dut_if, final if invalidate else 7)
    return "admit-first"


@cocotb.test()
async def test_sc_never_fires_across_admission(dut: Any) -> None:
    """Sweep the admission across the SC's dispatch-to-fire window."""
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    outcomes = []
    for offset in range(-4, 12):
        outcomes.append(await _sc_admission_trial(dut, dut_if, offset))
    cocotb.log.info(f"outcomes by offset: {outcomes}")
    assert "admit-first" in outcomes and "sc-first" in outcomes, outcomes


@cocotb.test()
async def test_sc_hold_only_and_clean_unrelated(dut: Any) -> None:
    """An artificial hold without invalidation and an unrelated clean cut preserve LR."""
    b, _ = await setup_test(dut)
    b.model_coherent_cache = True
    held = [
        await _sc_admission_trial(dut, b, n, invalidate=False) for n in range(-4, 12)
    ]
    assert "admit-first" in held and "sc-first" in held
    for unrelated in (False, True):
        await b.reset_dut()
        if unrelated:
            # Admit a different line after the LR, before SC can arm.
            await _lr_then_sc(dut, b, admit_before=0)
            _present_admit(b, LINE + 0x100)
            await _wait_admitted(dut, b)
            assert b.cut_clean
            await _release(dut, b)
        else:
            await _lr_then_sc(dut, b)
        cdb = await wait_for_cdb(b)
        assert cdb.tag == 1 and cdb.value == 0
        assert (await wait_for_commit(b))["value"] == 0
        await _drain_one_store(dut, b)
        assert b.image[WORD] == 7 and not b.stores
        await _read_after_sc(b, 7)


@cocotb.test()
async def test_flushed_sc_leaves_line_admittable(dut: Any) -> None:
    """Defer a requested flush through protected SC completion and admit a probe."""
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    for delay in range(0, 12):
        await dut_if.reset_dut()
        tag_sc = await _lr_then_sc(dut, dut_if)
        owner = dut_if.atomic
        assert owner and owner.tag == tag_sc
        for _ in range(delay):
            await dut_if.step()
        # CPU protection defers unrelated flushes through selected SC completion.
        for _ in range(40):
            if not dut_if.coherence_atomic_active:
                break
            if dut_if.write_outstanding is not None:
                await _drain_one_store(dut, dut_if)
            else:
                await dut_if.step()
        else:
            raise AssertionError(f"flush delay {delay}: protected SC never completed")
        dut_if.drive_flush_all()
        await dut_if.step()
        dut_if.clear_flush_all()
        dut_if.set_fu_ready(RS_MEM, False)

        # Drain any store committed before the flush; a squashed SC has none.
        # In either case, the line must become admittable.
        _present_admit(dut_if)
        for _ in range(40):
            if dut_if.write_outstanding is not None:
                await _drain_one_store(dut, dut_if)
            if _admitted(dut, dut_if) or dut_if.coherence_admit_ready():
                break
            await dut_if.step()
        else:
            raise AssertionError(
                f"flush delay {delay} (committed={owner.committed}): line never admittable"
            )
        await _wait_admitted(dut, dut_if)
        await _release(dut, dut_if)
        assert owner.installed == owner.committed
        assert dut_if.image[WORD] == (7 if owner.committed else 0x80000005)


@cocotb.test()
async def test_forwarded_load_is_validated(dut: Any) -> None:
    """A load that took its value from the store queue is replayed by a DMA write to its line."""
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    dut_if.set_fu_ready(RS_MEM, True)

    # Hold an SW to WORD uncommitted in the store queue.
    tag_sw = await dut_if.dispatch(make_store_req(pc=0x3000))
    assert tag_sw == 0
    dut_if.stores[0] = StoreWrite(WORD, 2, 0x11112222)
    dut_if.drive_rs_dispatch(**_mem_rs(tag_sw, OP_SW, WORD, value=0x1111_2222))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for _ in range(6):
        if dut_if.read_rs_issue_for(RS_MEM)["valid"]:
            break
        await dut_if.step()
    else:
        raise AssertionError("SW never issued")

    # A younger LW to WORD forwards from it without reading memory.
    # Commits are held so both stay in flight while the DMA write lands.
    dut_if.set_commit_hold(True)
    tag_lw = await dut_if.dispatch(make_int_req(pc=0x3004, rd=7))
    dut_if.drive_rs_dispatch(**_mem_rs(tag_lw, OP_LW, WORD))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for _ in range(20):
        await dut_if.step()
        assert not dut_if.read_lq_mem_request()["en"], (
            "the load should forward, not launch"
        )
        cdb = dut_if.read_cdb_output()
        if cdb.valid and cdb.tag == tag_lw:
            assert cdb.value == 0x1111_2222
            break
    else:
        raise AssertionError("forwarded load never completed")

    # A DMA write to the line: the forwarded load must be flagged for replay.
    await _admit_now(dut, dut_if)
    await _invalidate_now(dut, dut_if)
    assert (int(dut.u_rob.rob_replay.value) >> tag_lw) & 1, "forwarded load not flagged"
    assert (int(dut.u_rob.rob_exception.value) >> tag_lw) & 1, (
        "flag did not make the entry exceptional"
    )
    await _release(dut, dut_if)

    # Let the store commit and drain; the load then reaches the head as a replay.
    dut_if.set_commit_hold(False)
    if not dut_if.head_done:
        dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_sw, value=0)
        await dut_if.step()
        dut_if.clear_fu_complete(FU_FP_ADD)
    commit = await wait_for_commit(dut_if)
    assert commit["tag"] == tag_sw
    await _drain_one_store(dut, dut_if)
    for _ in range(20):
        if int(dut.o_trap_pending.value):
            break
        await dut_if.step()
    else:
        raise AssertionError("replay never reached the trap output")
    assert int(dut.o_trap_cause.value) == EXC_MEM_REPLAY


@cocotb.test()
async def test_flushed_forward_is_not_observed(dut: Any) -> None:
    """A partial flush must remove a killed load's forwarding observation.

    Reuse its tag for an ALU operation that creates no memory observation.
    A DMA write to the old line must not flag the reused tag. Sweep the
    flush across the forwarding cycle and require both early kills and an
    observed store-to-load forward.
    """
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    forwarded = set()
    for offset in range(5):
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(True)
        tag_sw = await dut_if.dispatch(make_store_req(pc=0x3000))
        dut_if.drive_rs_dispatch(**_mem_rs(tag_sw, OP_SW, WORD, value=0x3333_4444))
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(6):
            issue = dut_if.read_rs_issue_for(RS_MEM)
            if issue["valid"]:
                assert issue["rob_tag"] == tag_sw and issue["op"] == OP_SW
                assert (
                    issue["src1_value"] == ybase(WORD)
                    and issue["src2_value"] == 0x3333_4444
                )
                break
            await dut_if.step()
        else:
            raise AssertionError(f"offset {offset}: SW never issued")
        tag_lw = await dut_if.dispatch(make_int_req(pc=0x3004, rd=7))
        dut_if.drive_rs_dispatch(**_mem_rs(tag_lw, OP_LW, WORD))
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        # Sample the actual SQ forward and its coherence observation before
        # each edge, including the edge that kills the load before broadcast.
        for cycle in range(offset + 1):
            if cycle == offset:
                dut_if.drive_flush_en(tag_sw)
            await Timer(1, unit="ps")
            assert not dut_if.read_lq_mem_request()["en"], "LW went to memory"
            if int(dut.u_lq.sq_do_forward.value):
                assert int(dut.coh_observe_valid.value)
                assert int(dut.coh_observe_rob_tag.value) == tag_lw
                assert int(dut.coh_observe_addr.value) == WORD
                assert int(dut.u_lq.fwd_bypass_value.value) == 0x3333_4444
                forwarded.add(offset)
            await dut_if.step()
        dut_if.clear_flush_en()
        await dut_if.step()

        # The freed tag is reused by an ALU op, which observes no memory: a
        # stale entry for the tag would flag it (a load would have replaced
        # the entry with its own observation and hidden the stale one).
        tag_new = await dut_if.dispatch(make_int_req(pc=0x3008, rd=8))
        assert tag_new == tag_lw, f"offset {offset}: expected tag reuse, got {tag_new}"
        dut_if.drive_rs_dispatch(
            rs_type=RS_INT,
            rob_tag=tag_new,
            op=OP_ADD,
            src1_ready=True,
            src1_value=1,
            src2_ready=True,
            src2_value=2,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        await dut_if.step()

        await _admit_now(dut, dut_if)
        await _invalidate_now(dut, dut_if)
        assert not ((int(dut.u_rob.rob_replay.value) >> tag_new) & 1), (
            f"offset {offset}: the flushed forward's observation flagged the reused tag"
        )
        await _release(dut, dut_if)
        dut_if.set_commit_hold(False)
        dut_if.set_fu_ready(RS_MEM, False)

    assert forwarded, "No killed LW forwarded before or during the flush sweep"
    assert 0 not in forwarded, "First offset should kill the LW before forwarding"


@cocotb.test()
async def test_surviving_forward_is_observed(dut: Any) -> None:
    """A forward completing in the cycle a partial flush kills a younger op is still validated.

    Store S, load L (forwards from S), ALU op B; a partial flush at L's tag
    kills B only, swept across L's forward cycle. A DMA write to L's line
    must flag L whichever cycle the flush landed in.
    """
    dut_if, _ = await setup_test(dut)
    dut_if.model_coherent_cache = True
    await dut_if.reset_dut()
    for offset in range(0, 5):
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut_if.set_commit_hold(True)
        tag_sw = await dut_if.dispatch(make_store_req(pc=0x3000))
        dut_if.drive_rs_dispatch(**_mem_rs(tag_sw, OP_SW, WORD, value=0x5555_6666))
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(6):
            if dut_if.read_rs_issue_for(RS_MEM)["valid"]:
                break
            await dut_if.step()
        tag_lw = await dut_if.dispatch(make_int_req(pc=0x3004, rd=7))
        dut_if.drive_rs_dispatch(**_mem_rs(tag_lw, OP_LW, WORD))
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        tag_b = await dut_if.dispatch(make_int_req(pc=0x3008, rd=8))
        assert tag_b != tag_lw

        def _lw_completed() -> bool:
            cdb = dut_if.read_cdb_output()
            if cdb.valid and cdb.tag == tag_lw:
                assert cdb.value == 0x5555_6666
                return True
            return False

        # The load may complete before, during or after the flush cycle.
        completed = _lw_completed()
        for _ in range(offset):
            await dut_if.step()
            completed = completed or _lw_completed()
        dut_if.drive_flush_en(tag_lw)  # kills B, L survives
        await dut_if.step()
        completed = completed or _lw_completed()
        dut_if.clear_flush_en()
        for _ in range(20):
            if completed:
                break
            await dut_if.step()
            completed = completed or _lw_completed()
        else:
            raise AssertionError(f"offset {offset}: the surviving load never completed")

        await _admit_now(dut, dut_if)
        await _invalidate_now(dut, dut_if)
        assert (int(dut.u_rob.rob_replay.value) >> tag_lw) & 1, (
            f"offset {offset}: the surviving forwarded load was not validated"
        )
        await _release(dut, dut_if)
        dut_if.set_commit_hold(False)
        dut_if.set_fu_ready(RS_MEM, False)
