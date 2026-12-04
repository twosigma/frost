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

from typing import Any

import cocotb
from cocotb.clock import Clock

from .test_vec_fp_overlap import Instruction
from .test_vec_unit_offhead import (
    VecUnitBench,
    enc_vfmv_fs,
    enc_vle32,
    enc_vse32,
    make_vtype,
)


@cocotb.test()
async def memory_hazards(dut: Any) -> None:
    """Hold memory replies while independent FP runs and conflicting FP waits."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = VecUnitBench(dut)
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
        memory_cdb = -1
        memory_retired = fp_retired = False
        overlap = blocked = completed_early = False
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
            sample = await b.tick(**pulses)
            if sample["o_lc_req_valid"]:
                responses.append(sample["o_lc_req_id"])
            if sample["comp"]["valid"]:
                assert sample["comp"]["tag"] == 0 and not sample["comp"]["exception"]
                memory_cdb = cycle
            active = bool(int(dut.u_engine.u_fp_exec.context_busy.value))
            memory_active = bool(int(dut.vmu_busy_q.value))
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
        independent = relation == "disjoint" or (not load and relation == "read")
        assert overlap == independent, f"{load=} {relation=} {overlap=}"
        assert completed_early == independent
        if not independent:
            assert blocked
        result = await b.run_vtox_expect(enc_vfmv_fs(dest), sew=32, vl=1, tag=2)
        expected = 0x40400000 if load and relation == "read" else 0x40000000
        assert result == 0xFFFFFFFF00000000 | expected
    dut._log.info("VMU FP admission: six disjoint/RAW/WAW/WAR load/store cases passed")


@cocotb.test()
async def pending_fp_scalar_read(dut: Any) -> None:
    """Release a scalar read after its owner writes while another FP owner drains."""
    Clock(dut.i_clk, 10, unit="ns").start()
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
    Clock(dut.i_clk, 10, unit="ns").start()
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
