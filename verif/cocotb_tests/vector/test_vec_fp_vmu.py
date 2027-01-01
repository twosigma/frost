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

"""Committed FP admission against real active VMU load/store masks."""

import os
from typing import Any

import cocotb

from .test_vec_engine import start_clock_in_reset
from .test_vec_fp_exec import has_sum_unit
from .test_vec_fp_overlap import Instruction
from .test_vec_unit_offhead import (
    VecUnitBench,
    enc_vfmv_fs,
    enc_vle32,
    enc_vmv_xs,
    enc_vse32,
    make_vtype,
)
from .vector_options import vector_option


def enc_vle64(vd: int, rs1: int = 10) -> int:
    """Encode vle64.v vd, (rs1) (unmasked unit-stride e64 load)."""
    return (
        (0x00 << 26)
        | (1 << 25)
        | (0 << 20)
        | (rs1 << 15)
        | (7 << 12)
        | (vd << 7)
        | 0x07
    )


def enc_vfmacc_vv(vd: int, vs1: int, vs2: int) -> int:
    """Encode vfmacc.vv vd, vs1, vs2 (unmasked OPFVV fused multiply-add)."""
    return (
        (0x2C << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (1 << 12)
        | (vd << 7)
        | 0x57
    )


def enc_vfwmacc_vv(vd: int, vs1: int, vs2: int) -> int:
    """Encode vfwmacc.vv vd, vs1, vs2 (unmasked OPFVV widening fused multiply-add)."""
    return (
        (0x3C << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (1 << 12)
        | (vd << 7)
        | 0x57
    )


def enc_vfmin_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode vfmin.vv vd, vs2, vs1 (unmasked OPFVV minimum)."""
    return (
        (0x04 << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (1 << 12)
        | (vd << 7)
        | 0x57
    )


def _held_by_fp_read(dut: Any, early: bool) -> bool:
    """Return whether only an FP source reservation holds the younger load.

    The load's descriptor waits outside the memory unit. With EARLY_LOAD the
    load reads memory at once, and only its register write waits.
    """
    held = 0
    if early:
        if int(dut.vmu_wb_hold.value):
            held = int(dut.vmu_load_mask.value)
    elif int(dut.vmem_desc_valid_q.value) and int(dut.desc_arith_hazard.value):
        held = int(dut.vmem_desc_mask_q.value)
    writes = int(dut.arith_res_wr_q.value)
    reads = int(dut.arith_res_rd_q.value)
    return (held & writes) == 0 and (held & reads) != 0


def _load_is_active(dut: Any, early: bool) -> bool:
    """Return whether a load runs past the FP reservations in this cycle.

    A load never writes a register that an FP instruction still reserves.
    With EARLY_LOAD it may read memory beside them, so only its register
    writes count.
    """
    writes = bool(int(dut.vmu_xw_en.value))
    if writes:
        reserved = int(dut.arith_res_wr_q.value) | int(dut.arith_res_rd_q.value)
        assert not (reserved >> int(dut.vmu_xw_addr.value)) & 1, (
            "a load wrote a register that an FP instruction reserves"
        )
    return writes if early else bool(int(dut.vmu_busy_q.value))


@cocotb.test()
async def memory_hazards(dut: Any) -> None:
    """Hold memory replies while independent FP runs and conflicting FP waits."""
    start_clock_in_reset(dut, 10)
    b = VecUnitBench(dut)
    fast = vector_option(dut, "FAST_TURN")
    for load, relation in (
        (True, "disjoint"),
        (True, "read"),
        (True, "write"),
        (False, "disjoint"),
        (False, "read"),
        (False, "write"),
    ):
        await b.reset()
        for reg in (4, 8, 24):
            await b.write_vreg_splat(reg, 0x3F800000, sew=32)
        vtype = make_vtype(32)
        b.set_state(i_head_tag=0, i_rob_empty=0, i_vl=b.vlen // 32, i_vtype=vtype)
        source = 4 if relation == "read" else 8
        dest = 4 if relation == "write" else 16
        fp = 1 << 25 | source << 20 | 24 << 15 | 1 << 12 | dest << 7 | 0x57
        await b.tick(
            i_alloc=1,
            i_alloc_tag=0,
            i_alloc_is_vmem=1,
            i_alloc_is_vload=int(load),
            i_alloc_vmt_idx=0,
            i_alloc_vtype=vtype,
            i_alloc_insn=enc_vle32(4) if load else enc_vse32(4),
        )
        await b.tick(
            i_alloc=1,
            i_alloc_tag=1,
            i_alloc_is_varith=1,
            i_alloc_vtype=vtype,
            i_alloc_insn=fp,
        )
        responses: list[int] = []
        stored_bytes = bytearray(b.vlen // 8)
        memory_cdb = -1
        memory_retired = fp_retired = False
        overlap = blocked = completed_early = False
        blocked_by_store_capture = False
        last_write = load_done = first_active = -1
        for cycle in range(500):
            pulses: dict[str, int] = {}
            if memory_cdb >= 0 and cycle == memory_cdb + 2:
                pulses.update(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
                memory_retired = True
            elif memory_retired and not fp_retired:
                pulses.update(
                    i_commit_valid=1, i_commit_tag=1, i_head_tag=2, i_rob_empty=1
                )
                fp_retired = True
            if cycle >= 150 and responses:
                pulses.update(
                    i_lc_resp_valid=1,
                    i_lc_resp_id=responses.pop(0),
                    i_lc_resp_data=0x4000000040000000,
                )
            req_write = int(dut.o_lc_req_write.value)
            req_addr = int(dut.o_lc_req_addr.value)
            req_data = int(dut.o_lc_req_data.value)
            req_mask = int(dut.o_lc_req_mask.value)
            sample = await b.tick(**pulses)
            if sample["o_lc_req_valid"]:
                responses.append(sample["o_lc_req_id"])
                if req_write:
                    off = (req_addr & 0xFFF) - 0x100
                    for byte_idx in range(32):
                        if (req_mask >> byte_idx) & 1:
                            idx = off + byte_idx
                            assert 0 <= idx < len(stored_bytes)
                            stored_bytes[idx] = (req_data >> (8 * byte_idx)) & 0xFF
            if sample["comp"]["valid"]:
                assert sample["comp"]["tag"] == 0 and not sample["comp"]["exception"]
                memory_cdb = cycle
            active = bool(int(dut.u_engine.u_fp_exec.context_busy.value))
            memory_active = bool(int(dut.vmu_busy_q.value))
            store_mask = int(dut.vmu_store_mask.value)
            load_mask = int(dut.vmu_load_mask.value)
            if int(dut.vmu_xw_en.value):
                last_write = cycle
            if load and int(dut.vmu_done.value):
                assert load_done < 0
                load_done = cycle
            if active and first_active < 0:
                first_active = cycle
            if not load and relation == "write":
                assert not (active and ((store_mask >> 4) & 1))
                blocked_by_store_capture |= (
                    fp_retired
                    and bool((store_mask >> 4) & 1)
                    and bool(int(dut.count_q.value))
                    and not active
                )
            elif load and relation != "disjoint":
                assert not (active and ((load_mask >> 4) & 1))
            overlap |= active and memory_active
            blocked |= (
                fp_retired
                and memory_active
                and bool(int(dut.count_q.value))
                and not active
            )
            if cycle < 150 and int(dut.u_engine.u_fp_exec.context_done.value):
                completed_early = True
            if fp_retired and sample["o_idle"] and not responses:
                break
        else:
            raise AssertionError(f"VMU completion timeout: {load=} {relation=}")
        # Posted stores release their source register mask once captured into
        # the VMU store buffer, allowing a conflicting FP write to overlap
        # while the store still awaits its line-client acknowledgement.
        independent = relation == "disjoint" or not load
        assert completed_early == independent
        # A conflicting FP operation starts one cycle after the VMU done
        # pulse. FAST_TURN advances both by one cycle for a retired load.
        assert overlap == independent, f"{load=} {relation=} {overlap=}"
        if load and relation != "disjoint":
            assert blocked
            assert last_write >= 0
            assert load_done - last_write == (1 if fast else 2)
            assert first_active == load_done + 1
        if not load and relation == "write":
            assert blocked_by_store_capture
            assert stored_bytes == b"\x00\x00\x80\x3f" * (b.vlen // 32)
        result = await b.run_vtox_expect(enc_vfmv_fs(dest), sew=32, vl=1, tag=2)
        expected = 0x40400000 if load and relation == "read" else 0x40000000
        assert result == 0xFFFFFFFF00000000 | expected
    dut._log.info("VMU FP admission: six disjoint/RAW/WAW/WAR load/store cases passed")


@cocotb.test()
async def pending_fp_scalar_read(dut: Any) -> None:
    """Release a scalar read after its owner writes while another FP owner drains."""
    start_clock_in_reset(dut, 10)
    b = VecUnitBench(dut)
    await b.reset()
    for reg, value in (
        (8, 0x3F800000),
        (24, 0x40000000),
        (16, 0),
        (12, 0x3F800000),
        (28, 0x40000000),
        (20, 0),
    ):
        await b.write_vreg_splat(reg, value, sew=32)
    vtype = make_vtype(32)
    b.set_state(i_head_tag=0, i_rob_empty=0, i_vtype=vtype, i_vl=b.vlen // 32)
    mul = 0x24 << 26 | 1 << 25 | 8 << 20 | 24 << 15 | 1 << 12 | 16 << 7 | 0x57
    wide = 0x38 << 26 | 1 << 25 | 12 << 20 | 28 << 15 | 1 << 12 | 20 << 7 | 0x57
    for tag, insn in ((0, mul), (1, wide)):
        await b.tick(
            i_alloc=1,
            i_alloc_tag=tag,
            i_alloc_is_varith=1,
            i_alloc_vtype=vtype,
            i_alloc_insn=insn,
        )
    await b.tick(
        i_alloc=1,
        i_alloc_tag=2,
        i_alloc_is_vtox=1,
        i_alloc_vtype=vtype,
        i_alloc_insn=enc_vfmv_fs(16),
    )
    await b.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
    await b.tick(i_commit_valid=1, i_commit_tag=1, i_head_tag=2)
    saw_owned_mask = False
    for _ in range(400):
        mask_before = int(dut.eng_wr_mask.value)
        saw_owned_mask |= bool(mask_before & (1 << 16))
        sample = await b.tick()
        if sample["comp"]["valid"]:
            assert sample["comp"]["tag"] == 2
            assert not sample["comp"]["exception"]
            assert sample["comp"]["value"] == 0xFFFFFFFF40000000
            assert not mask_before & (1 << 16), "read escaped its pending FP write"
            assert mask_before & (1 << 20), "read waited for unrelated FP completion"
            break
    else:
        raise AssertionError("pending FP scalar read did not complete")
    assert saw_owned_mask
    await b.tick(i_commit_valid=1, i_commit_tag=2, i_head_tag=3, i_rob_empty=1)
    await b.wait_idle()
    dut._log.info(
        "Pending FP scalar read: owned mask blocked stale data and released independently"
    )


@cocotb.test()
async def overlapping_fp_csr_pending(dut: Any) -> None:
    """Keep retired effects pending across two owners and their ordered flags."""
    start_clock_in_reset(dut, 10)
    b = VecUnitBench(dut)
    await b.reset()
    for reg, value in (
        (8, 0x7C01),  # Signaling NaN raises NV in the older FMA.
        (24, 0x3C00),
        (16, 0),
        (12, 0x7BFF),
        (28, 0x4000),
        (20, 0),
    ):
        await b.write_vreg_splat(reg, value, sew=16)
    vtype = make_vtype(16)
    b.set_state(i_head_tag=0, i_rob_empty=0, i_vtype=vtype, i_vl=b.vlen // 16)
    instructions = (
        Instruction("macc", sew=16, vl=b.vlen // 16),
        Instruction("mv_v_f", sew=16, vl=b.vlen // 16, vd=4, vs2=0),
        Instruction("macc", sew=16, vl=b.vlen // 16, vd=20, vs2=12, vs1=28),
    )
    expected = [0x10, 0, 0x05]
    completed: list[int] = []
    overlap = False

    async def tick(**pulses: int) -> None:
        nonlocal overlap
        await b.tick(**pulses)
        fp = dut.u_engine.u_fp_exec
        pending = int(dut.o_csr_pending.value)
        valid = int(dut.o_fp_flags_valid.value)
        owners = int(fp.u_contexts.valid_q.value)
        overlap |= owners == 3
        if owners or valid:
            assert pending == 2, "live FP effect escaped the CSR fence"
        if int(fp.context_done.value):
            assert len(completed) < len(expected), "duplicate FP completion"
            flags = expected[len(completed)]
            assert int(dut.o_fp_flags.value) == flags
            assert valid == bool(flags), "flags crossed instruction ownership"
            completed.append(flags)
        else:
            assert not valid, "flags without an instruction completion"

    for tag, insn in enumerate(instructions):
        pins, _ = insn.encoded(b.vlen)
        await tick(
            i_alloc=1,
            i_alloc_tag=tag,
            i_alloc_is_varith=1,
            i_alloc_vtype=vtype,
            i_alloc_insn=pins["i_insn"],
        )
    for tag in range(len(instructions)):
        await tick(
            i_commit_valid=1,
            i_commit_tag=tag,
            i_commit_value=0xFFFFFFFFFFFF3C00,
            i_head_tag=tag + 1,
            i_rob_empty=int(tag == len(instructions) - 1),
        )
        assert int(dut.o_csr_pending.value) == 2
    for _ in range(500):
        await tick()
        if int(dut.o_idle.value):
            break
    else:
        raise AssertionError("overlapping FP work did not drain")
    assert overlap, "the test never had two live FP owners"
    assert completed == expected
    # The retired-effect register releases on the first edge sampling idle.
    await tick()
    assert int(dut.o_csr_pending.value) == 0, "drained FP effects held the CSR fence"
    for _ in range(4):
        await tick()
        assert int(dut.o_csr_pending.value) == 0


@cocotb.test()
async def overlapping_fp_load_war(dut: Any) -> None:
    """Keep WAR read reservations for both live FP contexts against overlapping loads.

    With the sum unit an FP instruction reserves its sources only until it has
    read them all.
    """
    start_clock_in_reset(dut, 10)
    b = VecUnitBench(dut)
    early = vector_option(dut, "EARLY_LOAD")
    sum_unit = has_sum_unit(dut.u_engine.u_fp_exec)
    f64_one = 0x3FF0000000000000
    f64_two = 0x4000000000000000
    f64_three = 0x4008000000000000
    f64_four = 0x4010000000000000
    f64_twelve = 0x4028000000000000
    f64_ninety_nine = 0x4058C00000000000
    f64_198 = 0x4068C00000000000
    line_99 = sum(f64_ninety_nine << (64 * i) for i in range(4))
    vtype = make_vtype(64, lmul_code=1)  # SEW=64, LMUL=2 (two registers per group)
    vl = 2 * (b.vlen // 64)
    fp0 = enc_vfmacc_vv(vd=16, vs1=24, vs2=8)  # 2.0 per element
    fp1 = enc_vfmacc_vv(vd=20, vs1=28, vs2=12)  # 12.0 per element

    # Two overlapping FP ops are followed by a unit-stride vector load
    # targeting the older FP context's read-only source (v8..9), the younger FP
    # context's read-only source (v12..13), or disjoint registers (starting at v4).
    for case, load_vd in (
        ("older_source", 8),
        ("younger_source", 12),
        ("disjoint", 4),
    ):
        await b.reset()
        # At VLEN 256 a register of doubles takes a single four-lane
        # beat. Keep four beats live in the disjoint case, and widen single
        # precision because that takes two clocks longer, so that the load
        # can reach the write port before either owner retires. The
        # capability check of an RVY build delays the load by one clock.
        widen = case == "disjoint" and b.vlen == 256
        groups = 4 if widen else 2
        fp_type = make_vtype(32 if widen else 64, lmul_code=1)
        first, second = (
            (
                enc_vfwmacc_vv(vd=16, vs1=24, vs2=8),
                enc_vfwmacc_vv(vd=20, vs1=28, vs2=12),
            )
            if widen
            else (fp0, fp1)
        )
        one, two, three, four = (
            (0x3F800000, 0x40000000, 0x40400000, 0x40800000)
            if widen
            else (f64_one, f64_two, f64_three, f64_four)
        )
        for base, value in (
            (4, 0),
            (8, one),
            (24, two),
            (16, 0),
            (12, three),
            (28, four),
            (20, 0),
        ):
            for reg in range(base, base + groups):
                await b.write_vreg_splat(reg, value, sew=32 if widen else 64)
        b.set_state(
            i_head_tag=0, i_rob_empty=0, i_vl=groups * (b.vlen // 64), i_vtype=fp_type
        )
        await b.tick(
            i_alloc=1,
            i_alloc_tag=0,
            i_alloc_is_varith=1,
            i_alloc_vtype=fp_type,
            i_alloc_insn=first,
        )
        await b.tick(
            i_alloc=1,
            i_alloc_tag=1,
            i_alloc_is_varith=1,
            i_alloc_vtype=fp_type,
            i_alloc_insn=second,
        )
        await b.tick(
            i_alloc=1,
            i_alloc_tag=2,
            i_alloc_is_vmem=1,
            i_alloc_is_vload=1,
            i_alloc_vmt_idx=0,
            i_alloc_vtype=fp_type,
            i_alloc_insn=enc_vle64(load_vd),
        )
        await b.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
        await b.tick(i_commit_valid=1, i_commit_tag=1, i_head_tag=2)

        pending_ids: list[int] = []
        vle_cdb = -1
        vle_retired = False
        saw_two_fp = False
        saw_war_hold_only_rd = False
        saw_disjoint_overlap = False
        saw_older_release_beside_younger = False
        finished = 0
        held_by_finished = False

        for cycle in range(600):
            pulses: dict[str, int] = {}
            if vle_cdb >= 0 and cycle == vle_cdb + 2 and not vle_retired:
                pulses.update(
                    i_commit_valid=1, i_commit_tag=2, i_head_tag=3, i_rob_empty=1
                )
                vle_retired = True
            if pending_ids:
                pulses.update(
                    i_lc_resp_valid=1,
                    i_lc_resp_id=pending_ids.pop(0),
                    i_lc_resp_data=line_99,
                )
            sample = await b.tick(**pulses)
            if sample["o_lc_req_valid"]:
                pending_ids.append(sample["o_lc_req_id"])
            if sample["comp"]["valid"]:
                assert sample["comp"]["tag"] == 2 and not sample["comp"]["exception"]
                vle_cdb = cycle
            owners = int(dut.u_engine.u_fp_exec.u_contexts.valid_q.value)
            saw_two_fp |= owners == 3
            # Read-only source WAR: held purely by arith_res_rd_q, not arith_res_wr_q.
            held = _held_by_fp_read(dut, early)
            saw_war_hold_only_rd |= held
            # The reservation registers follow an owner's finish by one clock.
            held_by_finished |= held and bool(finished & 1)
            finished = int(dut.u_engine.u_fp_exec.u_contexts.finished_q.value)
            load_active = _load_is_active(dut, early)
            if owners == 3 and load_active:
                saw_disjoint_overlap = True
            if case == "older_source" and owners == 2 and load_active:
                saw_older_release_beside_younger = True
            if vle_retired and sample["o_idle"] and not pending_ids:
                break
        else:
            raise AssertionError(f"WAR overlap timeout: {case=}")

        assert saw_two_fp, f"{case}: never reached two simultaneous FP contexts"
        if case == "older_source" and sum_unit:
            # Once the older instruction has issued its last beat, only its
            # destination is reserved. An early load arrives before that.
            assert early or not saw_war_hold_only_rd, f"{case}: a reader held the load"
            assert not held_by_finished, f"{case}: a finished reader held the load"
            assert saw_disjoint_overlap or saw_older_release_beside_younger, (
                f"{case}: load did not run beside FP work"
            )
        elif case in ("older_source", "younger_source"):
            assert saw_war_hold_only_rd, (
                f"{case}: load was not held by FP read reservation"
            )
            assert not saw_disjoint_overlap, (
                f"{case}: conflicting load overlapped both FP contexts"
            )
            if case == "older_source":
                assert saw_older_release_beside_younger, (
                    "older_source load did not release beside younger FP context"
                )
        else:
            assert saw_disjoint_overlap, (
                "disjoint load did not overlap two live FP contexts"
            )

        for base, expected in (
            (16, f64_two),
            (20, f64_twelve),
            (load_vd, f64_ninety_nine),
        ):
            for reg in range(base, base + groups):
                got = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=64, vl=1, tag=4)
                assert got == expected, (
                    f"{case}: v{reg} got {got:#x}, expected {expected:#x}"
                )

    # A unit-stride vector load overlaps two independent FP contexts. A third FP
    # instruction waits on vmu_hazard_q before reading the load's destination.
    await b.reset()
    for reg, value in (
        (4, f64_one),
        (5, f64_one),
        (8, f64_one),
        (9, f64_one),
        (24, f64_two),
        (25, f64_two),
        (16, 0),
        (17, 0),
        (12, f64_three),
        (13, f64_three),
        (28, f64_four),
        (29, f64_four),
        (20, 0),
        (21, 0),
        (2, 0),
        (3, 0),
    ):
        await b.write_vreg_splat(reg, value, sew=64)
    b.set_state(i_head_tag=0, i_rob_empty=0, i_vl=vl, i_vtype=vtype)
    fp2 = enc_vfmacc_vv(vd=2, vs1=24, vs2=4)  # reads loaded v4..5 -> 2 * 99 = 198.0
    await b.tick(
        i_alloc=1,
        i_alloc_tag=0,
        i_alloc_is_vmem=1,
        i_alloc_is_vload=1,
        i_alloc_vmt_idx=0,
        i_alloc_vtype=vtype,
        i_alloc_insn=enc_vle64(4),
    )
    for tag, insn in ((1, fp0), (2, fp1), (3, fp2)):
        await b.tick(
            i_alloc=1,
            i_alloc_tag=tag,
            i_alloc_is_varith=1,
            i_alloc_vtype=vtype,
            i_alloc_insn=insn,
        )
    pending_ids = []
    vle_cdb = -1
    committed = 0
    saw_two_fp_beside_vle = False
    saw_fp2_blocked_by_vmu_hazard_q = False
    for cycle in range(600):
        pulses = {}
        if committed == 0 and vle_cdb >= 0 and cycle == vle_cdb + 2:
            pulses.update(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
            committed = 1
        elif 1 <= committed < 4:
            pulses.update(
                i_commit_valid=1,
                i_commit_tag=committed,
                i_head_tag=committed + 1,
                i_rob_empty=int(committed == 3),
            )
            committed += 1
        # Hold the VMU load response long enough for fp0 and fp1 to overlap
        # while fp2 sits at VIQ head blocked by vmu_hazard_q.
        if cycle >= 120 and pending_ids:
            pulses.update(
                i_lc_resp_valid=1,
                i_lc_resp_id=pending_ids.pop(0),
                i_lc_resp_data=line_99,
            )
        sample = await b.tick(**pulses)
        if sample["o_lc_req_valid"]:
            pending_ids.append(sample["o_lc_req_id"])
        if sample["comp"]["valid"]:
            assert sample["comp"]["tag"] == 0 and not sample["comp"]["exception"]
            vle_cdb = cycle
        owners = int(dut.u_engine.u_fp_exec.u_contexts.valid_q.value)
        vmu_busy = bool(int(dut.vmu_busy_q.value))
        if owners == 3 and vmu_busy:
            saw_two_fp_beside_vle = True
        if (
            vmu_busy
            and int(dut.count_q.value) == 1
            and int(dut.e_insn.value) == fp2
            and bool(int(dut.vmu_hazard_q.value))
            and not bool(int(dut.pop_fp_exec.value))
        ):
            saw_fp2_blocked_by_vmu_hazard_q = True
        if committed == 4 and sample["o_idle"] and not pending_ids:
            break
    else:
        raise AssertionError("active VMU load + overlapping FP timeout")
    assert saw_two_fp_beside_vle, "two FP contexts did not overlap active VMU load"
    assert saw_fp2_blocked_by_vmu_hazard_q, (
        "dependent FP instruction was not held by registered vmu_hazard_q"
    )
    for reg, expected in (
        (16, f64_two),
        (17, f64_two),
        (20, f64_twelve),
        (21, f64_twelve),
        (2, f64_198),
        (3, f64_198),
    ):
        got = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=64, vl=1, tag=5)
        assert got == expected, f"part2: v{reg} got {got:#x}, expected {expected:#x}"
    dut._log.info(
        "Overlapping FP/VMU WAR: older/younger source holds, disjoint overlap, and vmu_hazard_q passed"
    )


@cocotb.test()
async def overlapping_fp_load_war_data_hazard(dut: Any) -> None:
    """Delay younger FP source reads past an overlapping load so a missing WAR hold corrupts data."""
    start_clock_in_reset(dut, 10)
    b = VecUnitBench(dut)
    early = vector_option(dut, "EARLY_LOAD")
    f32_one = 0x3F800000
    f32_two = 0x40000000
    f32_ten = 0x41200000
    f32_twenty = 0x41A00000
    f32_neg5 = 0xC0A00000
    f64_two = 0x4000000000000000
    line_neg5 = sum(f32_neg5 << (32 * i) for i in range(8))
    # SEW=32, LMUL=4: older widening FMA occupies the lanes with high latency
    # (EMUL=8 destination v16..23), while the younger short-latency vfmin.vv
    # (v4..7 = min(v12..15, v28..31)) stalls behind the older lane return and
    # reads its later sources across multiple register steps. Without the FP
    # read reservation, the fast-replying vle32.v into v12..15 overwrites them
    # before vfmin.vv reads them: v14..15 at VLEN 128 and 256 (corrupting
    # v6..7) and v13..15 at VLEN 512 (corrupting v5..7), to -5.0 instead of
    # 10.0. The load's writes land about 6 to 16 cycles before those reads, so
    # the data check catches the missing hold only while a load's VRF writes
    # follow its line reply by less than about 13 extra cycles; past that the
    # hold-flag checks below still fail.
    vtype = make_vtype(32, lmul_code=2)
    vl = 4 * (b.vlen // 32)
    fp0 = enc_vfwmacc_vv(vd=16, vs1=24, vs2=8)
    fp1 = enc_vfmin_vv(vd=4, vs2=12, vs1=28)

    await b.reset()
    for reg in range(4, 8):
        await b.write_vreg_splat(reg, 0, sew=32)
    for reg in range(8, 12):
        await b.write_vreg_splat(reg, f32_one, sew=32)
    for reg in range(12, 16):
        await b.write_vreg_splat(reg, f32_ten, sew=32)
    for reg in range(16, 24):
        await b.write_vreg_splat(reg, 0, sew=64)
    for reg in range(24, 28):
        await b.write_vreg_splat(reg, f32_two, sew=32)
    for reg in range(28, 32):
        await b.write_vreg_splat(reg, f32_twenty, sew=32)

    b.set_state(i_head_tag=0, i_rob_empty=0, i_vl=vl, i_vtype=vtype)
    await b.tick(
        i_alloc=1,
        i_alloc_tag=0,
        i_alloc_is_varith=1,
        i_alloc_vtype=vtype,
        i_alloc_insn=fp0,
    )
    await b.tick(
        i_alloc=1,
        i_alloc_tag=1,
        i_alloc_is_varith=1,
        i_alloc_vtype=vtype,
        i_alloc_insn=fp1,
    )
    await b.tick(
        i_alloc=1,
        i_alloc_tag=2,
        i_alloc_is_vmem=1,
        i_alloc_is_vload=1,
        i_alloc_vmt_idx=0,
        i_alloc_vtype=vtype,
        i_alloc_insn=enc_vle32(12),
    )
    await b.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
    await b.tick(i_commit_valid=1, i_commit_tag=1, i_head_tag=2)

    pending_ids: list[int] = []
    vle_cdb = -1
    vle_retired = False
    saw_two_fp = False
    saw_war_hold_only_rd = False
    saw_disjoint_overlap = False

    for cycle in range(800):
        pulses: dict[str, int] = {}
        if vle_cdb >= 0 and cycle == vle_cdb + 2 and not vle_retired:
            pulses.update(i_commit_valid=1, i_commit_tag=2, i_head_tag=3, i_rob_empty=1)
            vle_retired = True
        if pending_ids:
            pulses.update(
                i_lc_resp_valid=1,
                i_lc_resp_id=pending_ids.pop(0),
                i_lc_resp_data=line_neg5,
            )
        sample = await b.tick(**pulses)
        if sample["o_lc_req_valid"]:
            pending_ids.append(sample["o_lc_req_id"])
        if sample["comp"]["valid"]:
            assert sample["comp"]["tag"] == 2 and not sample["comp"]["exception"]
            vle_cdb = cycle
        owners = int(dut.u_engine.u_fp_exec.u_contexts.valid_q.value)
        saw_two_fp |= owners == 3
        saw_war_hold_only_rd |= _held_by_fp_read(dut, early)
        if _load_is_active(dut, early) and owners == 3:
            saw_disjoint_overlap = True
        if vle_retired and sample["o_idle"] and not pending_ids:
            break
    else:
        raise AssertionError("delayed-read WAR overlap timeout")

    # Check architectural results before white-box observation flags so a
    # missing FP read reservation fails directly on corrupted data.
    for reg in range(4, 8):
        got = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=32, vl=1, tag=4)
        expected = 0xFFFFFFFF00000000 | f32_ten
        assert got == expected, (
            f"delayed WAR younger result v{reg} got {got:#x}, expected {expected:#x}"
        )
    for reg in range(16, 24):
        got = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=64, vl=1, tag=4)
        assert got == f64_two, (
            f"delayed WAR older result v{reg} got {got:#x}, expected {f64_two:#x}"
        )
    for reg in range(12, 16):
        got = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=32, vl=1, tag=4)
        expected = 0xFFFFFFFF00000000 | f32_neg5
        assert got == expected, (
            f"delayed WAR loaded v{reg} got {got:#x}, expected {expected:#x}"
        )

    assert saw_two_fp, "delayed WAR case never reached two simultaneous FP contexts"
    assert saw_war_hold_only_rd, (
        "delayed WAR load was not held purely by FP read reservation"
    )
    assert not saw_disjoint_overlap, (
        "delayed WAR conflicting load overlapped both FP contexts"
    )
    dut._log.info(
        "Overlapping FP/VMU delayed-read WAR: architectural data and read-reservation hold passed"
    )


if os.getenv("FROST_TEST_FP_LANES"):

    @cocotb.test()
    async def bf16_lane_width(dut: Any) -> None:
        """Widen v8..9 into v16..19, then accumulate v8..9 times v4..5."""
        start_clock_in_reset(dut, 10)
        b = VecUnitBench(dut)
        await b.reset()
        fp = dut.u_engine.u_fp_exec
        lanes = int(os.environ["FROST_TEST_FP_LANES"])
        assert int(fp.LANES.value) == lanes, (
            f"expected {lanes} FP lanes at the executor"
        )
        for reg, value in ((4, 0x4000), (5, 0x4040), (8, 0x3F80), (9, 0x4000)):
            await b.write_vreg_splat(reg, value, sew=16)
        vt = make_vtype(16, lmul_code=1)
        vl = 2 * b.vlen // 16
        for word, width, values in (
            (0x4A869857, 2, (0x3F800000, 0x40000000)),  # widen 1 and 2
            (0xEE821857, lanes, (0x40400000, 0x41000000)),  # 1+1*2 and 2+2*3
        ):
            b.set_state(i_head_tag=0, i_rob_empty=0, i_vl=vl, i_vtype=vt)
            await b.tick(
                i_alloc=1,
                i_alloc_tag=0,
                i_alloc_is_varith=1,
                i_alloc_vtype=vt,
                i_alloc_insn=word,
            )
            await b.tick()
            await b.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1, i_rob_empty=1)
            launches = written = 0
            dedicated = general = False
            for _ in range(200):
                sample = await b.tick()
                dedicated |= bool(int(fp.bf_roll_take.value))
                general |= bool(int(fp.roll_swap.value))
                assert not int(fp.o_flags_valid.value)
                if int(fp.lane_launch.value):
                    assert int(fp.lane_launch.value) == (1 << width) - 1
                    launches += 1
                if int(fp.o_we.value):
                    base = int(fp.o_waddr.value) - 16
                    assert 0 <= base < 4
                    byte_en = int(fp.o_wbe.value)
                    assert byte_en.bit_count() == 4 * width
                    for index in range(b.vlen // 32):
                        enable = byte_en >> (4 * index) & 15
                        if enable:
                            pos = base * (b.vlen // 32) + index
                            assert enable == 15 and not (written >> pos & 1)
                            assert (
                                int(fp.o_wdata.value) >> (32 * index) & 0xFFFFFFFF
                                == values[base // 2]
                            )
                            written |= 1 << pos
                if sample["o_idle"] and written:
                    break
            else:
                raise AssertionError("BF16 instruction did not drain")
            assert launches == vl // width and written == (1 << vl) - 1
            assert dedicated == (b.vlen in (256, 512) and lanes == 2)
            assert general == (b.vlen in (256, 512) and lanes == 4)


if os.getenv("FROST_TEST_BF16"):

    @cocotb.test()
    async def narrow_high_source(dut: Any) -> None:
        """Protect v23 until source release and read back both operations."""
        start_clock_in_reset(dut, 10)
        for whole in (True, False):
            await _check_high_source(dut, whole=whole)
        # With vl=1 the sole pair can finish before the load descriptor
        # arrives. Keep the reader live through that conflict as well.
        await _check_high_source(dut, whole=False, full=True)

    async def _check_high_source(dut: Any, *, whole: bool, full: bool = False) -> None:
        bench = VecUnitBench(dut)
        await bench.reset()
        fp = dut.u_engine.u_fp_exec
        release = has_sum_unit(fp)
        early = vector_option(dut, "EARLY_LOAD")
        vl = 4 * bench.vlen // 16 if full else 1
        vt = make_vtype(16, lmul_code=2)
        # Distinct, exactly representable powers of two cover both halves
        # of each destination register. Seed the inactive tails as well.
        sources = [0x3F800000 + (index << 23) for index in range(8)]
        tail = 0xC120
        for reg, value in enumerate(sources, 16):
            await bench.write_vreg_splat(reg, value, sew=32)
        for reg in range(8, 12):
            await bench.write_vreg_splat(reg, tail, sew=16)
        # The aligned load has a distinct byte at every position. Returning
        # the first line twice must fail the upper half of the readback.
        load_data = bytes(range(1, bench.vlen // 8 + 1))
        bench.set_state(i_head_tag=0, i_rob_empty=0, i_vl=vl, i_vtype=vt)
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=0,
            i_alloc_is_varith=1,
            i_alloc_insn=0x4B0E9457,
            i_alloc_vtype=vt,
        )
        # vl1re8.v waits for backend idle before decode. To exercise a
        # descriptor hazard as well, use vsetivli zero, 1, e16, m1 and an
        # ordinary vle16.v. Both loads target only v23.
        load_vt = vt if whole else make_vtype(16)
        load_tag = 1 if whole else 2
        if not whole:
            await bench.tick(
                i_alloc=1,
                i_alloc_tag=1,
                i_alloc_is_vcfg=1,
                i_alloc_insn=0xC0007057 | (load_vt << 20) | (1 << 15),
                i_alloc_vtype=vt,
            )
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=load_tag,
            i_alloc_is_vmem=1,
            i_alloc_is_vload=1,
            i_alloc_vmt_idx=0,
            i_alloc_vtype=load_vt,
            i_alloc_insn=(0x02800007 if whole else 0x02005007) | (10 << 15) | (23 << 7),
        )
        await bench.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
        if not whole:
            await bench.tick(
                i_commit_valid=1, i_commit_tag=1, i_head_tag=2, i_vcfg_commit_valid=1
            )
            bench.set_state(i_vtype=load_vt, i_vl=1)
        pairs = (vl + 1) // 2
        launched = registered = requested = written = 0
        target = 1 << 23
        # The memory path moves 256 bits, half of a 512-bit register.
        beats = max(1, bench.vlen // 256) if whole else 1
        saw_desc = saw_conflict = held_request = False
        response: list[tuple[int, int]] = []
        offsets: set[int] = set()
        commit_at = -1
        for cycle in range(200):
            pulses: dict[str, int] = {}
            if response:
                tag, line = response.pop(0)
                pulses.update(i_lc_resp_valid=1, i_lc_resp_id=tag, i_lc_resp_data=line)
            if cycle == commit_at:
                pulses.update(
                    i_commit_valid=1,
                    i_commit_tag=load_tag,
                    i_head_tag=load_tag + 1,
                    i_rob_empty=1,
                )
            # tick samples the memory interface before the edge. The
            # descriptor and reservation pins below are post-edge.
            offset = int(dut.o_lc_req_addr.value) & 63
            reserved = int(dut.arith_res_rd_q.value) & target
            hold = int(dut.vmu_wb_hold.value)
            if early and not whole and _held_by_fp_read(dut, early):
                assert int(dut.vmu_load_mask.value) == target
                assert reserved
            sources_free = launched == pairs and (
                release or not int(fp.u_contexts.valid_q.value)
            )
            sample = await bench.tick(**pulses)
            owners = int(fp.u_contexts.valid_q.value)
            desc = int(dut.vmem_desc_valid_q.value)
            assert int(dut.arith_res_rd_q.value) == registered
            assert int(dut.arith_res_wr_q.value) == registered & 0xF00
            assert int(fp.o_wr_mask.value) == (0xF00 if owners else 0)
            # The eight source registers are reserved even at vl=1.
            # Only the four destinations remain after the last issue
            # when source release is enabled. Memory sees this one clock later.
            rw = 0
            if owners:
                finished = launched == pairs
                assert bool(int(fp.u_contexts.finished_q.value) & owners) == finished
                rw = 0xF00 if release and finished else 0x00FF0F00
                if whole:
                    assert not desc and not sample["o_lc_req_valid"]
            assert int(fp.o_rw_mask.value) == rw
            if int(fp.stream_launch.value):
                assert owners and launched < pairs
                launched += 1
            if desc:
                saw_desc = True
                assert int(dut.vmem_desc_mask_q.value) == target
                conflict = bool(registered & target)
                assert bool(int(dut.desc_arith_hazard.value)) == conflict
                if conflict:
                    saw_conflict = True
                    assert early or not int(dut.vmu_accept.value)
            registered = rw
            if sample["o_lc_req_valid"]:
                assert saw_desc and requested < beats
                assert offset in range(0, beats * 32, 32) and offset not in offsets
                offsets.add(offset)
                requested += 1
                line = int.from_bytes(load_data[offset : offset + 32], "little")
                response.append((sample["o_lc_req_id"], line))
            if requested and reserved:
                # An early load can fetch the data, but its register
                # write has to wait through the last reserved cycle.
                assert early and hold
                held_request = True
            if sample["vmu_xw_en"]:
                assert written < requested and not reserved
                assert sources_free
                assert sample["vmu_xw_addr"] == 23
                written += 1
            if sample["comp"]["valid"]:
                assert (
                    sample["comp"]["tag"] == load_tag
                    and not sample["comp"]["exception"]
                )
                commit_at = cycle + 2
            if 0 < commit_at < cycle and sample["o_idle"]:
                break
        else:
            raise AssertionError("BF16 and younger load did not drain")
        assert launched == pairs and requested == written == beats
        assert saw_conflict == (not whole and (full or not release))
        if full:
            assert held_request == early

        vl_bytes = bench.vlen // 8
        narrowed = b"".join(
            (value >> 16).to_bytes(2, "little") * (bench.vlen // 32)
            for value in sources
        )
        tail_count = len(narrowed) // 2 - vl
        dest = narrowed[: 2 * vl] + tail.to_bytes(2, "little") * tail_count
        loaded_bytes = vl_bytes if whole else 2
        old_source = sources[-1].to_bytes(4, "little") * (bench.vlen // 32)
        expected = {
            reg: dest[index * vl_bytes : (index + 1) * vl_bytes]
            for index, reg in enumerate(range(8, 12))
        }
        expected[23] = load_data[:loaded_bytes] + old_source[loaded_bytes:]
        for reg, data in expected.items():
            for word in range(bench.vlen // 64):
                got = await _read_register_word(bench, reg, word)
                want = int.from_bytes(data[8 * word : 8 * (word + 1)], "little")
                assert got == want, (
                    f"BF16/VMU {whole=} {full=} v{reg} word {word}: "
                    f"got {got:#018x}, expected {want:#018x}"
                )

    async def _read_register_word(bench: VecUnitBench, reg: int, word: int) -> int:
        """Move one 64-bit word to element zero for a scalar readback."""
        tag = 4
        if word:
            scratch = 24
            vt = make_vtype(64)
            # vslidedown.vi puts the requested element in v24[0].
            slide = (0x0F << 26) | (1 << 25) | (reg << 20) | (word << 15)
            slide |= (3 << 12) | (scratch << 7) | 0x57
            bench.set_state(i_head_tag=tag, i_rob_empty=0, i_vl=1, i_vtype=vt)
            await bench.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_is_varith=1,
                i_alloc_vtype=vt,
                i_alloc_insn=slide,
            )
            await bench.tick()
            await bench.tick(
                i_commit_valid=1, i_commit_tag=tag, i_head_tag=tag + 1, i_rob_empty=1
            )
            await bench.wait_idle()
            reg = scratch
            tag += 1
        return await bench.run_vtox_expect(enc_vmv_xs(reg), sew=64, vl=1, tag=tag)
