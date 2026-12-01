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
