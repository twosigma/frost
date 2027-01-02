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

"""Head translation cancellation, admission and retirement edge cases."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from cocotb_tests.rvy_pointers import rvy_pointer_operand
from cocotb_tests.vector.vector_options import vector_option
from config import RVY, RVY_HYBRID
from utils.packed_structs import pack_struct

INTEGER_POINTER_INPUTS: dict[str, int] = {}
if RVY_HYBRID:
    from .test_vec_head_mmu_rvy import Authority, ddc_view

    INTEGER_POINTER_INPUTS = {
        "i_rvy_int_mode": 1,
        "i_rvy_ddc_acc": ddc_view(Authority(0, 1 << 64)),
    }

IDLE, WAIT, DECODE = 0, 1, 2
# Where HM_DECODE sends a span whose addresses it registers: HM_SPAN2, or, with
# RVY, the capability check ahead of it (HM_RVY_SPAN).
SPAN_ADDRESSED = 49 if RVY else 6
CHECK_P0, WALK_WAIT_P0, CHECK_P1, WALK_WAIT_P1 = 11, 13, 14, 16
PARTIAL_ARM, PARTIAL_SETTLE, PARTIAL_RUN = 17, 18, 19
FAULT_ARM, FAULT_SETTLE, CDB_FAULT, WAIT_TRAP = 20, 21, 22, 23
COMMIT_ARM, COMMIT_SETTLE, CDB_OK, WAIT_RETIRE, FATAL = 24, 25, 26, 27, 28
STRIDE_RD, STRIDE_CAP = 29, 30
RUN_SEEK, RUN_ADDR, RUN_SPLIT = 31, 32, 33
RUN_ARM, RUN_SETTLE, RUN_LAUNCH, RUN_WAIT = 34, 35, 36, 37
RUN_IDX, RUN_IDX_CAP, RUN_IDX_ADD = 38, 39, 40
RUN_TRIM, RUN_TRIM_SETTLE = 41, 42
RUN_UNC_RD, RUN_UNC_PRE = 43, 44

# vlse32.v v8, (x1), x2. From a sector-aligned base, stride 12 executes
# one word at a time and stride 8 groups four words per 32-byte sector.
VLSE32 = (2 << 26) | (1 << 25) | (2 << 20) | (1 << 15) | (6 << 12) | (8 << 7) | 0x07
RUN_CASES = ((12, 1), (8, 4))  # byte stride, elements per full descriptor


class Bench:
    """Drive the head unit with an architectural head and an Sv39 walker."""

    def __init__(self, dut: Any) -> None:
        """Attach the input driver to the unit."""
        self.dut = dut
        self.stride_span = vector_option(dut, "STRIDE_SPAN")

    async def tick(self, **values: int) -> dict[str, int]:
        """Return the externally visible requests sampled on this edge."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        for name, value in values.items():
            if name == "i_rf_read_data":
                value = rvy_pointer_operand(value)
            getattr(dut, name).value = value
        await Timer(1, unit="ns")
        observed = {
            name: int(getattr(dut, name).value)
            for name in (
                "o_walk_req_valid",
                "o_vmt_range_valid",
                "o_desc_valid",
                "o_cdb_done",
                "o_rf_read_en",
                "o_vrf_read_en",
                "o_vmem_head_fault",
                "o_vmem_fault_vstart_valid",
                "o_vmem_fault_vstart",
                "o_retire_vload",
                "o_retire_vstore",
            )
        }
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        return observed

    async def reset(
        self,
        *,
        split: bool = False,
        fault: bool = False,
        insn: int = 0x02008407,
        vl: int = 4,
        vtype: int = 0,
        vstart: int = 0,
    ) -> None:
        """Reset with a cached-memory vector instruction at the head."""
        values = dict(
            i_rst=1,
            i_head_tag=3,
            i_rob_empty=0,
            i_head_safe=1,
            i_head_is_vmem=1,
            i_head_insn=insn,
            i_head_vmt_idx=0,
            i_flush_all=0,
            i_fatal_stop=0,
            i_commit_valid=0,
            i_commit_tag=3,
            i_commit_exception=0,
            i_vec_idle=1,
            i_prepare_enable=0,
            i_span_admit=0,
            i_older_vec_store_busy=0,
            i_vcfg_commit_valid=0,
            i_vl_trim_pending=0,
            i_flush_en=0,
            i_vrf_read_grant=1,
            i_csr_wb_pending=0,
            i_sq_committed_empty=1,
            i_int_take_armed=0,
            i_vl=vl,
            i_vtype=vtype,
            i_vstart=vstart,
            i_rf_read_data=0x80000FFE if split else 0x80000100,
            i_vrf_read_data=0,
            i_translate=int(fault),
            i_eff_priv_u=0,
            i_sum=0,
            i_mxr=0,
            i_pm_mode=0,
            i_tlb_invalidate=0,
            i_walk_req_ready=1,
            i_walk_resp_valid=0,
            i_walk_resp=0,
            i_grant=0,
            i_vmu_done=0,
            i_vmu_run_error=0,
            i_vmu_fatal=0,
            i_unc_port_ready=0,
            i_unc_resp_valid=0,
            i_unc_resp_error=0,
        )
        if RVY_HYBRID:
            values.update(i_rvy_int_mode=0, i_rvy_ddc_acc=0, i_rvy_ddc_settling=0)
        await self.tick(**values)
        await self.tick(i_rst=1)
        await self.tick(i_rst=0)

    async def reach(
        self,
        target: int,
        *,
        fault: bool = False,
        split: bool = False,
        insn: int = 0x02008407,
        vl: int = 4,
        vtype: int = 0,
    ) -> None:
        """Run the real state transitions, including successful and faulting walks."""
        await self.reset(fault=fault, split=split, insn=insn, vl=vl, vtype=vtype)
        for _ in range(100):
            state = int(self.dut.state_q.value)
            if state == target:
                return
            response = state in (WALK_WAIT_P0, WALK_WAIT_P1)
            vpn = int(self.dut.o_walk_vpn.value)
            leaf = pack_struct(
                PTW_RESP_FIELDS,
                {
                    "vpn": vpn,
                    "ppn": 0x80000,
                    "level": 0,
                    "fault_kind": 2
                    if fault and (not split or state == WALK_WAIT_P1)
                    else 0,
                    "perm_r": 1,
                    "perm_w": 1,
                    "perm_d": 1,
                },
            )
            await self.tick(
                i_walk_resp_valid=int(response),
                i_walk_resp=leaf,
                i_grant=int(target == WAIT_TRAP),
                i_vmu_done=int(state == PARTIAL_RUN and target != PARTIAL_RUN),
            )
        raise AssertionError(
            f"did not reach state {target}, at {int(self.dut.state_q.value)}"
        )

    def strided_operands(self, stride: int, vl: int) -> tuple[int, int, int]:
        """Return the base, vstart and vl of a load that runs in checked steps.

        With STRIDE_SPAN a stride-8 load from element 0 is a span while it
        stays inside one page. The nine-word case then ends in the next page,
        and the three-word case restarts at element 1.
        """
        if not (self.stride_span and stride == 8):
            return 0x80000100, 0, vl
        return (0x80000100, 1, 4) if vl == 3 else (0x80000FC0, 0, vl)

    async def reach_strided_settle(self, stride: int, *, vl: int = 3) -> None:
        """Drive x1 and x2 until the first cached load has armed."""
        base, vstart, end = self.strided_operands(stride, vl)
        # Keep the three-word case at e32,m1. At VLEN 128, e32,m4 fits
        # nine elements, leaving work after two full stride-8 sectors.
        await self.reset(
            insn=VLSE32, vl=end, vtype=0x10 if vl == 3 else 0x12, vstart=vstart
        )
        for _ in range(60):
            if int(self.dut.state_q.value) == RUN_SETTLE:
                assert int(self.dut.o_vmem_head_shield.value) == 1
                return
            rf_data = stride if int(self.dut.o_rf_read_addr.value) == 2 else base
            no_publication(await self.tick(i_rf_read_data=rf_data, i_grant=1))
        raise AssertionError("vlse32 did not reach first RUN_SETTLE")

    async def accept_strided(
        self, stride: int, first: int, last: int, *, vl: int = 9
    ) -> None:
        """Check the descriptor on the launch edge before supplying any response."""
        dut = self.dut
        assert int(dut.state_q.value) == RUN_LAUNCH
        assert int(dut.o_vmem_head_shield.value) == 1
        assert int(dut.o_vmem_fault_vstart_valid.value) == 0
        assert int(dut.o_desc_first_elem.value) == first
        assert int(dut.o_desc_last_elem.value) == last
        base = self.strided_operands(stride, vl)[0]
        assert int(dut.o_desc_page_offset.value) == (base + first * stride) % 4096
        assert int(dut.o_desc_run_sector.value) == (stride == 8)
        assert int(dut.o_desc_stride2.value) == (stride == 8)
        assert int(dut.o_desc_free_vmt_on_done.value) == 0
        sample = await self.tick()
        assert sample["o_desc_valid"] == 1
        assert sample["o_cdb_done"] == 0
        assert int(dut.state_q.value) == RUN_WAIT
        assert int(dut.run_started_q.value) == 1
        assert int(dut.o_vmem_head_shield.value) == 1
        assert int(dut.o_vmem_fault_vstart_valid.value) == 0

    async def start_strided_run(self, stride: int, count: int, *, vl: int = 9) -> None:
        """Accept the first descriptor and check its expected element count."""
        await self.reach_strided_settle(stride, vl=vl)
        no_publication(await self.tick())
        first = self.strided_operands(stride, vl)[1]
        await self.accept_strided(stride, first, first + count - 1, vl=vl)

    def check_boundary(self, next_elem: int) -> None:
        """Only an unfinished run exposes a restart index between descriptors."""
        assert int(self.dut.o_vmem_head_shield.value) == 0
        assert int(self.dut.o_vmem_fault_vstart_valid.value) == 1
        assert int(self.dut.o_vmem_fault_vstart.value) == next_elem

    async def reach_next_arm(self, next_elem: int, *, interrupt: bool = False) -> None:
        """Complete the accepted descriptor and check the whole restart window."""
        no_publication(await self.tick(i_vmu_done=1))
        assert int(self.dut.state_q.value) == RUN_SEEK
        self.check_boundary(next_elem)
        for _ in range(10):
            no_publication(
                await self.tick(i_vmu_done=0, i_int_take_armed=int(interrupt))
            )
            self.check_boundary(next_elem)
            if int(self.dut.state_q.value) == RUN_ARM:
                return
        raise AssertionError(f"vlse32 did not reach RUN_ARM for element {next_elem}")

    async def retire_run(self) -> None:
        """Grant one completion and check that retirement releases the shield and VMT."""
        dut = self.dut
        assert int(dut.state_q.value) == CDB_OK
        assert int(dut.o_vmem_head_shield.value) == 1
        assert int(dut.o_vmem_fault_vstart_valid.value) == 0
        sample = await self.tick(i_vmu_done=0, i_grant=1)
        assert sample["o_cdb_done"] == 1
        assert sample["o_desc_valid"] == 0
        no_publication(await self.tick())
        assert int(dut.state_q.value) == WAIT_RETIRE
        assert int(dut.o_vmem_head_shield.value) == 1
        assert int(dut.o_zero_vmt_done_valid.value) == 0
        sample = await self.tick(i_commit_valid=1)
        no_publication(sample)
        assert sample["o_retire_vload"] == 1
        assert sample["o_vmem_fault_vstart_valid"] == 0
        assert int(dut.state_q.value) == IDLE
        assert int(dut.o_vmem_head_shield.value) == 0
        assert int(dut.run_started_q.value) == 0
        assert int(dut.o_zero_vmt_done_valid.value) == 1


def no_publication(sample: dict[str, int]) -> None:
    """Check that the head requested no walk and published no range, descriptor or completion."""
    for name in ("o_walk_req_valid", "o_vmt_range_valid", "o_desc_valid", "o_cdb_done"):
        assert sample[name] == 0, (name, sample)


@cocotb.test()
async def test_flush_each_precommit_state(dut: Any) -> None:
    """Flush pulses inhibit the sampling edge and the delayed cleanup cycle."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    checked = 0
    for target in range(WAIT_RETIRE):
        fault = target in range(11, 24)
        split = target in range(7, 11) or target in range(14, 20)
        # Ordinary unmasked spans bypass the two mask encoder stages.
        insn = 0x00008407 if target in (3, 4) else 0x02008407
        await b.reach(target, fault=fault, split=split, insn=insn)
        s0 = await b.tick(i_flush_all=1, i_head_safe=0, i_grant=1)
        no_publication(s0)
        assert s0["o_vrf_read_en"] == 0, (target, s0)
        s1 = await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0)
        no_publication(s1)
        assert s1["o_vrf_read_en"] == 0, (target, s1)
        assert int(dut.state_q.value) == IDLE, target
        checked += 1

    # Strided setup and indexed run states, including HM_RUN_IDX_ADD.
    vluxei32 = 0x07056407
    run_targets: tuple[tuple[int, int], ...] = (
        (STRIDE_RD, VLSE32),
        (STRIDE_CAP, VLSE32),
        (RUN_SEEK, vluxei32),
        (RUN_IDX, vluxei32),
        (RUN_IDX_CAP, vluxei32),
        (RUN_IDX_ADD, vluxei32),
        (RUN_ADDR, vluxei32),
        (RUN_SPLIT, vluxei32),
        (RUN_ARM, vluxei32),
        (RUN_SETTLE, vluxei32),
        (RUN_LAUNCH, vluxei32),
    )
    for target, insn in run_targets:
        await b.reach(target, insn=insn, vl=3, vtype=0x10)
        s0 = await b.tick(i_flush_all=1, i_head_safe=0, i_grant=1)
        no_publication(s0)
        assert s0["o_vrf_read_en"] == 0, (target, s0)
        s1 = await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0)
        no_publication(s1)
        assert s1["o_vrf_read_en"] == 0, (target, s1)
        assert int(dut.state_q.value) == IDLE, target
        checked += 1

    dut._log.info(f"flush checked in all {checked} pre-retirement states")


@cocotb.test()
async def test_flush_settle_window(dut: Any) -> None:
    """A one-cycle cancellation must survive until an armed launch is discarded."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for arm, settle, fault, split in (
        (COMMIT_ARM, COMMIT_SETTLE, False, False),
        (PARTIAL_ARM, PARTIAL_SETTLE, True, True),
        (FAULT_ARM, FAULT_SETTLE, True, False),
    ):
        await b.reach(arm, fault=fault, split=split)
        no_publication(await b.tick(i_flush_all=1))
        # The local state receives the flush on the following edge.
        assert int(dut.state_q.value) == settle
        no_publication(await b.tick(i_flush_all=0))
        assert int(dut.state_q.value) == IDLE


@cocotb.test()
async def test_head_move_and_interrupt_at_admission(dut: Any) -> None:
    """Head moves and interrupts cannot publish a stale candidate."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for target, settled in (
        (WAIT, False),
        (WAIT, True),
        (DECODE, False),
        (COMMIT_ARM, False),
        (PARTIAL_ARM, False),
        (FAULT_ARM, False),
    ):
        for event in ("head", "interrupt"):
            await b.reach(
                target,
                fault=target in (PARTIAL_ARM, FAULT_ARM),
                split=target == PARTIAL_ARM,
            )
            if settled:
                await b.tick()
            change = (
                dict(i_head_tag=4, i_head_is_vmem=0)
                if event == "head"
                else dict(
                    i_int_take_armed=1,
                    i_head_safe=0,
                )
            )
            no_publication(await b.tick(**change))
            for _ in range(30):
                no_publication(await b.tick())
            assert int(dut.state_q.value) == IDLE, (target, event)


@cocotb.test()
async def test_trap_sideband_and_retired_head_move(dut: Any) -> None:
    """The trap consumes vstart on its flush edge; retirement uses the saved tag."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for acknowledged in (False, True):
        await b.reach(CDB_FAULT, fault=True, split=True)
        sample = await b.tick(i_grant=1)
        assert sample["o_cdb_done"] == 1
        assert sample["o_vmem_head_fault"] == 1
        if acknowledged:
            sample = await b.tick()
            assert sample["o_cdb_done"] == 0
            assert sample["o_vmem_head_fault"] == 1
            assert int(dut.state_q.value) == WAIT_TRAP
        # Exercise the acknowledgement cycle and the settled trap wait.
        sample = await b.tick(i_flush_all=1, i_head_safe=0)
        assert sample["o_vmem_head_fault"] == 1
        assert sample["o_vmem_fault_vstart_valid"] == 1
        assert sample["o_vmem_fault_vstart"] == 2
        no_publication(sample)
        sample = await b.tick(i_flush_all=0, i_head_tag=4, i_head_is_vmem=0)
        assert sample["o_vmem_head_fault"] == 0
        assert int(dut.state_q.value) == IDLE
        assert int(dut.o_vmem_head_fault.value) == 0
    # A pending fault flag applies only to its matching ROB head.
    await b.reach(WAIT_TRAP, fault=True, split=True)
    assert int(dut.o_vmem_head_fault.value) == 1
    await b.tick(i_head_tag=4, i_head_is_vmem=0)
    assert int(dut.o_vmem_head_fault.value) == 0
    await b.reach(CDB_OK)
    sample = await b.tick(i_grant=1)
    assert sample["o_cdb_done"] == 1
    assert sample["o_vmem_head_fault"] == 0
    assert int(dut.state_q.value) == CDB_OK
    sample = await b.tick(i_head_tag=4, i_head_is_vmem=0)
    assert sample["o_cdb_done"] == 0, (
        "acknowledgement must suppress duplicate completion"
    )
    assert sample["o_vmem_head_fault"] == 0
    assert int(dut.state_q.value) == WAIT_RETIRE
    assert int(dut.o_vmem_head_shield.value) == 1
    assert int(dut.o_vmem_head_fault.value) == 0
    sample = await b.tick(i_commit_valid=1, i_grant=0)
    assert sample["o_vmem_head_fault"] == 0
    assert sample["o_desc_valid"] == 1 and sample["o_retire_vload"] == 1
    assert int(dut.state_q.value) == IDLE
    assert int(dut.o_vmem_head_fault.value) == 0


@cocotb.test()
async def test_fatal_in_settle(dut: Any) -> None:
    """A fatal input suppresses publication before the local state stops."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for stop in ("i_fatal_stop", "i_vmu_fatal"):
        await b.reach(PARTIAL_SETTLE, fault=True, split=True)
        no_publication(await b.tick(**{stop: 1}))
        no_publication(await b.tick(**{stop: 0}))
        # A pulse must leave the unit stopped even after the sampled
        # fatal input clears and the head remains eligible.
        for _ in range(3):
            no_publication(await b.tick(i_grant=1, i_span_admit=1))
            assert int(dut.state_q.value) == FATAL
            assert int(dut.o_vmem_head_shield.value)


@cocotb.test()
async def test_head_snapshot_keeps_tag_and_instruction_together(dut: Any) -> None:
    """Reject a candidate whose head moves between sampling and admission."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    await b.reset()
    await b.tick(i_rst=1, i_head_is_vmem=0)
    await b.tick(i_rst=0, i_head_is_vmem=1, i_head_tag=3)
    assert int(dut.state_q.value) == IDLE, "admission uses the sampled candidate"
    await b.tick(i_head_is_vmem=0, i_head_tag=4, i_head_insn=0)
    assert int(dut.state_q.value) == WAIT
    for _ in range(6):
        sample = await b.tick()
        assert sample["o_rf_read_en"] == 0, (
            "tag and instruction came from different heads"
        )
        no_publication(sample)
    assert int(dut.state_q.value) == IDLE


@cocotb.test()
async def test_run_async_boundary_and_settle_flush(dut: Any) -> None:
    """A successful run exposes vstart between descriptors. Flush cancels launch or trim."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)

    # Three words eight bytes apart share a single checked sector.
    # Its one completion finishes the instruction under the retirement shield.
    await b.start_strided_run(8, 3, vl=3)
    no_publication(await b.tick(i_vmu_done=1))
    await b.retire_run()

    for stride, count in RUN_CASES:
        # The armed interrupt holds the next descriptor at RUN_ARM.
        await b.start_strided_run(stride, count)
        await b.reach_next_arm(count, interrupt=True)
        for _ in range(3):
            no_publication(await b.tick())
            assert int(dut.state_q.value) == RUN_ARM
            b.check_boundary(count)

        # vstart must survive the trap-taking edge, then clear on cleanup.
        sample = await b.tick(i_flush_all=1, i_head_safe=0, i_int_take_armed=0)
        no_publication(sample)
        assert sample["o_vmem_fault_vstart_valid"] == 1
        assert sample["o_vmem_fault_vstart"] == count
        sample = await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0)
        no_publication(sample)
        assert int(dut.state_q.value) == IDLE
        assert int(dut.run_started_q.value) == 0
        assert sample["o_vmem_fault_vstart_valid"] == 0
        assert int(dut.o_vmem_fault_vstart_valid.value) == 0

        # A one-cycle flush on RUN_ARM -> RUN_LAUNCH cancels publication.
        await b.start_strided_run(stride, count)
        await b.reach_next_arm(count)
        no_publication(await b.tick(i_flush_all=1))
        assert int(dut.state_q.value) == RUN_LAUNCH
        no_publication(await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0))
        assert int(dut.state_q.value) == IDLE
        assert int(dut.run_started_q.value) == 0

    # One-cycle flush arriving on RUN_TRIM -> CDB_OK (FoF element 1 faults).
    vle32ff = (
        (0 << 26) | (1 << 25) | (0x10 << 20) | (1 << 15) | (6 << 12) | (8 << 7) | 0x07
    )
    await b.reset(fault=True, insn=vle32ff, vl=3, vtype=0x10)
    elem0_done = False
    for _ in range(100):
        state = int(dut.state_q.value)
        if state == RUN_TRIM:
            break
        resp = state in (WALK_WAIT_P0, WALK_WAIT_P1)
        vpn = int(dut.o_walk_vpn.value)
        leaf = pack_struct(
            PTW_RESP_FIELDS,
            {
                "vpn": vpn,
                "ppn": 0x80000,
                "level": 0,
                "fault_kind": 2 if elem0_done else 0,
                "perm_r": 1,
                "perm_w": 1,
                "perm_d": 1,
            },
        )
        done = int(state == RUN_WAIT)
        if done:
            elem0_done = True
        await b.tick(
            i_walk_resp_valid=int(resp),
            i_walk_resp=leaf,
            i_vmu_done=done,
            i_rf_read_data=0x80000FFC,
        )
    else:
        raise AssertionError("vle32ff did not reach RUN_TRIM")
    b.check_boundary(1)
    no_publication(
        await b.tick(i_flush_all=1, i_walk_resp_valid=0, i_vmu_done=0, i_grant=1)
    )
    assert int(dut.state_q.value) == CDB_OK
    no_publication(
        await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0, i_grant=1)
    )
    assert int(dut.state_q.value) == IDLE
    assert int(dut.run_started_q.value) == 0


@cocotb.test()
async def test_fault_arm_irq_pause_after_started_elem(dut: Any) -> None:
    """An interrupt armed in HM_FAULT_ARM after started elements pauses unshielded."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    # vlse32.v v8, (x1), x2: unmasked strided load, vl=3, stride=0x1000.
    # Element 0 is on page 0x80000 (valid); element 1 is on page 0x80001 (fault).

    async def reach_elem1_fault_arm() -> None:
        await b.reset(fault=True)
        await b.tick(
            i_rst=1,
            i_head_insn=VLSE32,
            i_vl=3,
            i_vtype=0x10,
            i_vstart=0,
            i_rf_read_data=0x80000100,
            i_translate=1,
        )
        await b.tick(i_rst=0)
        elem0_done = False
        for _ in range(100):
            state = int(dut.state_q.value)
            if elem0_done and state == FAULT_ARM:
                return
            resp = state in (WALK_WAIT_P0, WALK_WAIT_P1)
            vpn = int(dut.o_walk_vpn.value)
            leaf = pack_struct(
                PTW_RESP_FIELDS,
                {
                    "vpn": vpn,
                    "ppn": 0x80000,
                    "level": 0,
                    "fault_kind": 2 if elem0_done else 0,
                    "perm_r": 1,
                    "perm_w": 1,
                    "perm_d": 1,
                },
            )
            done = int(state == RUN_WAIT)
            if done:
                elem0_done = True
            rf_data = 0x1000 if int(dut.o_rf_read_addr.value) == 2 else 0x80000100
            await b.tick(
                i_walk_resp_valid=int(resp),
                i_walk_resp=leaf,
                i_vmu_done=done,
                i_rf_read_data=rf_data,
                i_int_take_armed=0,
            )
        raise AssertionError(
            f"vlse32 did not reach FAULT_ARM for element 1, at {int(dut.state_q.value)}"
        )

    # 1. Pause in HM_FAULT_ARM while interrupt is armed, then take and flush to IDLE.
    await reach_elem1_fault_arm()
    assert int(dut.run_started_q.value) == 1
    for _ in range(3):
        sample = await b.tick(
            i_walk_resp_valid=0,
            i_vmu_done=0,
            i_int_take_armed=1,
            i_grant=1,
        )
        no_publication(sample)
        assert sample["o_vmem_fault_vstart_valid"] == 1
        assert sample["o_vmem_fault_vstart"] == 1
        assert int(dut.state_q.value) == FAULT_ARM
        assert int(dut.o_vmem_head_shield.value) == 0
        assert int(dut.run_started_q.value) == 1

    # Flush edge simulates interrupt take: sideband stays valid on the take edge,
    # then clears with local state on the cleanup edge.
    sample = await b.tick(i_flush_all=1, i_head_safe=0, i_int_take_armed=0, i_grant=1)
    no_publication(sample)
    assert sample["o_vmem_fault_vstart_valid"] == 1
    assert sample["o_vmem_fault_vstart"] == 1
    sample = await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0, i_grant=1)
    no_publication(sample)
    assert int(dut.state_q.value) == IDLE
    assert int(dut.run_started_q.value) == 0
    assert int(dut.o_vmem_head_shield.value) == 0
    assert sample["o_vmem_fault_vstart_valid"] == 0
    assert int(dut.o_vmem_fault_vstart_valid.value) == 0

    # 2. Pause in HM_FAULT_ARM, then withdraw interrupt -> shield rises and
    #    synchronous fault completes on CDB with vstart == 1.
    await reach_elem1_fault_arm()
    for _ in range(2):
        sample = await b.tick(
            i_walk_resp_valid=0, i_vmu_done=0, i_int_take_armed=1, i_grant=1
        )
        no_publication(sample)
        assert int(dut.state_q.value) == FAULT_ARM
        assert int(dut.o_vmem_head_shield.value) == 0
        assert sample["o_vmem_fault_vstart_valid"] == 1
        assert sample["o_vmem_fault_vstart"] == 1

    # Lose the head on entry to FAULT_SETTLE. The earlier element already
    # ran, so preserve the precise fault until the original head returns.
    no_publication(await b.tick(i_int_take_armed=0, i_grant=1, i_head_safe=0))
    for safe in (0, 1):
        assert int(dut.state_q.value) == FAULT_SETTLE
        sample = await b.tick(i_head_safe=safe)
        no_publication(sample)
        # No asynchronous restart while shielded. The precise index
        # becomes valid with the fault on the CDB.
        assert not sample["o_vmem_fault_vstart_valid"]
        assert not sample["o_vmem_head_fault"]
        assert int(dut.o_vmem_head_shield.value)
    assert int(dut.state_q.value) == FAULT_SETTLE
    assert int(dut.o_vmem_head_shield.value) == 1
    no_publication(await b.tick(i_int_take_armed=0, i_grant=1))
    assert int(dut.state_q.value) == CDB_FAULT
    assert int(dut.o_vmem_head_shield.value) == 1
    sample = await b.tick(i_int_take_armed=0, i_grant=1)
    assert sample["o_cdb_done"] == 1
    assert sample["o_vmem_fault_vstart_valid"] == 1
    assert sample["o_vmem_fault_vstart"] == 1
    # Next cycle moves to WAIT_TRAP; synchronous trap flush clears back to IDLE.
    sample = await b.tick(i_grant=0)
    assert int(dut.state_q.value) == WAIT_TRAP
    assert int(dut.o_vmem_head_shield.value) == 1
    sample = await b.tick(i_flush_all=1, i_head_safe=0)
    no_publication(sample)
    assert sample["o_vmem_fault_vstart_valid"] == 1
    assert sample["o_vmem_fault_vstart"] == 1
    no_publication(await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0))
    assert int(dut.state_q.value) == IDLE
    assert int(dut.run_started_q.value) == 0
    assert int(dut.o_vmem_head_shield.value) == 0


@cocotb.test()
async def test_uncached_settle_flush_no_launch(dut: Any) -> None:
    """A flush arriving in HM_RUN_ARM or HM_RUN_SETTLE suppresses any uncached beat."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    vle32 = (1 << 25) | (1 << 15) | (6 << 12) | (8 << 7) | 0x07
    vse32 = (1 << 25) | (1 << 15) | (6 << 12) | (8 << 7) | 0x27
    for insn in (vle32, vse32):
        for flush_state in (RUN_ARM, RUN_SETTLE):
            await b.reset(fault=False, split=False)
            await b.tick(
                i_rst=1,
                i_head_insn=insn,
                i_vl=2,
                i_vtype=0x10,
                i_rf_read_data=0x40000008,
                i_vrf_read_data=(1 << len(dut.i_vrf_read_data)) - 1,
                i_translate=0,
                i_sq_committed_empty=1,
                i_unc_port_ready=1,
                i_unc_resp_valid=0,
            )
            await b.tick(i_rst=0)
            for _ in range(40):
                if int(dut.state_q.value) == flush_state:
                    break
                assert int(dut.o_unc_req_valid.value) == 0
                await b.tick()
            else:
                raise AssertionError(
                    f"did not reach state {flush_state}, at {int(dut.state_q.value)}"
                )
            sample = await b.tick(i_flush_all=1, i_head_safe=0)
            no_publication(sample)
            assert int(dut.o_unc_req_valid.value) == 0
            for _ in range(4):
                sample = await b.tick(i_flush_all=0, i_rob_empty=1, i_head_is_vmem=0)
                no_publication(sample)
                assert int(dut.o_unc_req_valid.value) == 0
            assert int(dut.state_q.value) == IDLE


@cocotb.test()
async def test_uncached_store_head_and_grant_loss(dut: Any) -> None:
    """Abandon a first store, but preserve a later store and reread its data."""
    start_clock_low(dut, 10)
    b = Bench(dut)
    vse32 = (1 << 25) | (1 << 15) | (6 << 12) | (8 << 7) | 0x27
    data = 0xCAFEBABE_12345678
    base = 0x40000008
    for pred, target in (
        (CHECK_P0, RUN_ARM),
        (RUN_ARM, RUN_SETTLE),
        (RUN_SETTLE, RUN_UNC_RD),
        (RUN_UNC_RD, RUN_UNC_PRE),
    ):
        for later in (False, True):
            await b.reset(insn=vse32, vl=2, vtype=0x10)
            sent: list[int] = []
            respond = False
            for _ in range(80):
                state = int(dut.state_q.value)
                if state == pred and bool(sent) == later and int(dut.run_q.value):
                    break
                request = bool(int(dut.o_unc_req_valid.value))
                if request:
                    assert later and not sent
                    sent.append(int(dut.o_unc_req_addr.value))
                    assert sent == [base]
                    assert int(dut.o_unc_req_wdata.value) == 0x12345678_12345678
                no_publication(
                    await b.tick(
                        i_rf_read_data=base,
                        i_vrf_read_data=data,
                        i_unc_port_ready=1,
                        i_unc_resp_valid=int(respond),
                        i_unc_resp_error=0,
                    )
                )
                respond = request
            else:
                raise AssertionError((pred, later, sent, int(dut.state_q.value)))

            # head_matches_q samples the head on entry to the target state.
            no_publication(await b.tick(i_head_safe=0))
            assert int(dut.state_q.value) == target
            assert int(dut.head_matches_q.value) == 0
            for edge in range(3):
                assert int(dut.o_unc_req_valid.value) == 0
                sample = await b.tick(
                    i_vrf_read_data=0, i_head_safe=int(later and edge == 2)
                )
                no_publication(sample)
                if later:
                    assert sample["o_vrf_read_en"] == 0
                    assert int(dut.state_q.value) == target
                else:
                    assert int(dut.state_q.value) == IDLE
                shield = later and target != RUN_ARM
                assert int(dut.o_unc_bus_hold.value) == shield
                assert int(dut.o_vmem_head_shield.value) == shield
            if not later:
                continue

            # A denied VRF read supplies garbage. Even on regrant the RAM
            # needs one edge before its result belongs to this store.
            if target == RUN_ARM:
                no_publication(await b.tick())
            if target in (RUN_ARM, RUN_SETTLE):
                no_publication(await b.tick())
            for _ in range(2):
                sample = await b.tick(i_vrf_read_grant=0)
                assert sample["o_vrf_read_en"] == 0
                assert int(dut.o_unc_req_valid.value) == 0
            assert (await b.tick(i_vrf_read_grant=1))["o_vrf_read_en"] == 1
            assert int(dut.o_unc_req_valid.value) == 0
            no_publication(await b.tick(i_vrf_read_data=data))
            assert int(dut.o_unc_req_valid.value) == 1
            assert int(dut.o_unc_req_addr.value) == base + 4
            assert int(dut.o_unc_req_wstrb.value) == 0xF0
            assert int(dut.o_unc_req_wdata.value) == 0xCAFEBABE_CAFEBABE
            no_publication(await b.tick())
            assert int(dut.o_unc_req_valid.value) == 0
            no_publication(await b.tick(i_unc_resp_valid=1))
            assert int(dut.state_q.value) == CDB_OK
            assert int(dut.o_unc_bus_hold.value) == 0


@cocotb.test()
async def test_index_register_boundary_head_mismatch(dut: Any) -> None:
    """An indexed load preserves a returning index through a head mismatch."""
    start_clock_low(dut, 10)
    b = Bench(dut)
    # Cross from the last index in v16 to the first in v17. Only v17's
    # response cycle carries the index that splits the word across pages.
    second = len(dut.i_vrf_read_data) // 32
    for pred, target in (
        (RUN_SEEK, RUN_IDX),
        (RUN_IDX, RUN_IDX_CAP),
        (RUN_IDX_CAP, RUN_IDX_ADD),
        (RUN_IDX_ADD, RUN_ADDR),
        (RUN_ADDR, RUN_SPLIT),
        (RUN_SPLIT, CHECK_P0),
        (CHECK_P0, CHECK_P1),
    ):
        await b.reset(insn=0x07056407, vl=second + 1, vtype=0x11, vstart=second - 1)
        for _ in range(60):
            if int(dut.state_q.value) == RUN_LAUNCH:
                break
            no_publication(await b.tick())
        assert int(dut.o_desc_first_elem.value) == second - 1
        assert (await b.tick())["o_desc_valid"] == 1
        no_publication(await b.tick(i_vmu_done=1))
        b.check_boundary(second)
        held = False
        reads = 0
        delay = 0
        response = False
        for _ in range(32):
            state = int(dut.state_q.value)
            if state == RUN_LAUNCH:
                break
            if state == target and not held:
                held = True
                assert int(dut.head_matches_q.value) == 0
                delay = 3
            elif state != target:
                delay = 0
            # A mismatch on the capture edge must preserve the result
            # even when the shared port supplies unrelated data later.
            data = 0xEFE if response else 0x20
            sample = await b.tick(
                i_head_safe=int(state != pred and delay <= 1),
                i_vrf_read_data=data,
                i_vmu_done=0,
            )
            response = bool(sample["o_vrf_read_en"])
            reads += int(response)
            no_publication(sample)
            if delay:
                assert not response
                assert int(dut.state_q.value) == target
                b.check_boundary(second)
                delay -= 1
        assert held and reads == 1
        assert int(dut.o_desc_first_elem.value) == second
        assert int(dut.o_desc_page_offset.value) == 0xFFE
        assert int(dut.o_desc_ppn0.value) == 0x80000
        assert int(dut.o_desc_ppn1.value) == 0x80001
        assert (await b.tick())["o_desc_valid"] == 1
        no_publication(await b.tick(i_vmu_done=1))
        await b.retire_run()


@cocotb.test()
async def test_optional_mask_read_and_grant(dut: Any) -> None:
    """Unmasked forms ignore v0 and its grant; masked forms wait for capture."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for insn in (0x02056407, 0x02808407, 0x02B08407):
        await b.reset(insn=insn, vl=4, vtype=0x10)
        saw_base = False
        for _ in range(10):
            sample = await b.tick(i_vrf_read_grant=0, i_vrf_read_data=0)
            saw_base |= bool(sample["o_rf_read_en"])
            assert sample["o_vrf_read_en"] == 0
            assert int(dut.o_vrf_read_req.value) == 0
        assert saw_base, "Base capture depended on an unused vector read grant"
    await b.reset(insn=0x00056407, vl=4, vtype=0x10)
    for _ in range(9):
        sample = await b.tick(i_vrf_read_grant=0, i_vrf_read_data=0)
        assert sample["o_vrf_read_en"] == 0
        no_publication(sample)
    assert int(dut.state_q.value) == WAIT
    sample = await b.tick(i_vrf_read_grant=1, i_vrf_read_data=5)
    assert sample["o_vrf_read_en"] == 1 and sample["o_rf_read_en"] == 1
    await b.tick()
    assert int(dut.active_mask_q.value) == 5


# The four states of the RVY capability check stand before HM_PREPARED.
PREPARED = 53 if RVY else 49
WALK_REQ_P0, WALK_REQ_P1 = 12, 15
WALK_EVAL_P0, WALK_EVAL_P1 = 47, 48


def leaf_reply(vpn: int, *, fault: bool = False, uncached: bool = False) -> int:
    """Return a valid cached/NC leaf, or a page fault, for an owned walk."""
    return pack_struct(
        PTW_RESP_FIELDS,
        dict(
            vpn=vpn,
            ppn=0x80000,
            level=0,
            fault_kind=2 if fault else 0,
            perm_r=1,
            perm_w=1,
            perm_d=1,
            pbmt=int(uncached),
        ),
    )


def no_prepared_effect(sample: dict[str, int], dut: Any) -> None:
    """Allow translation during preparation while forbidding architectural effects."""
    for name in (
        "o_vmt_range_valid",
        "o_desc_valid",
        "o_cdb_done",
        "o_vmem_head_fault",
        "o_vmem_fault_vstart_valid",
        "o_retire_vload",
        "o_retire_vstore",
    ):
        assert not sample[name], (name, sample)
    for name in ("o_vmem_head_shield", "o_unc_req_valid", "o_vrf_write_en"):
        assert not int(getattr(dut, name).value), name


@cocotb.test()
async def test_restarted_trim_loses_head_before_publication(dut: Any) -> None:
    """Drop an unstarted fault-only-first trim when the head goes away."""
    start_clock_low(dut, 10)
    b = Bench(dut)
    # Test the zero-page walk. With x0, the nonzero register-port value
    # must be ignored. Capability-only mode supplies a tagged x1 at address 0.
    rs1 = 1 if RVY and not RVY_HYBRID else 0
    insn = (1 << 25) | (0x10 << 20) | (rs1 << 15) | (6 << 12) | (8 << 7) | 0x07
    operands = {"i_rf_read_data": 0} if rs1 else INTEGER_POINTER_INPUTS
    for before, target in ((WALK_WAIT_P0, RUN_TRIM), (RUN_TRIM, RUN_TRIM_SETTLE)):
        await b.reset(fault=True, insn=insn, vl=3, vtype=0x10, vstart=1)
        for cycle in range(40):
            state = int(dut.state_q.value)
            if state == WALK_REQ_P0:
                break
            no_publication(await b.tick(**operands))
        else:
            raise AssertionError(
                f"no restarted element walk by cycle {cycle}: {state=}"
            )
        assert int(dut.o_walk_vpn.value) == 0
        assert (await b.tick())["o_walk_req_valid"]
        assert int(dut.state_q.value) == WALK_WAIT_P0
        no_publication(
            await b.tick(
                i_walk_resp_valid=1,
                i_walk_resp=leaf_reply(0, fault=True),
                i_head_safe=int(before != WALK_WAIT_P0),
            )
        )
        assert int(dut.state_q.value) == RUN_TRIM
        if before == RUN_TRIM:
            no_publication(await b.tick(i_walk_resp_valid=0, i_head_safe=0))
        assert int(dut.state_q.value) == target
        assert not int(dut.run_started_q.value)
        for _ in range(3):
            no_publication(await b.tick(i_walk_resp_valid=0, i_grant=1))
            assert int(dut.state_q.value) == IDLE
            assert not int(dut.o_vmem_head_shield.value)
            assert not int(dut.o_vl_trim_valid.value)


@cocotb.test()
async def test_split_run_remap_while_head_absent(dut: Any) -> None:
    """A held split element must recheck both pages after a mapping change."""
    start_clock_low(dut, 10)
    b = Bench(dut)
    # Both words straddle pages. No translation is shared between them.
    for target in (WALK_EVAL_P0, WALK_REQ_P1, WALK_EVAL_P1):
        await b.reset(insn=VLSE32, fault=True, vl=2, vtype=0x10)
        issued: list[int] = []
        launched: list[int] = []
        held = blocked = False
        for _ in range(120):
            state = int(dut.state_q.value)
            if state == CDB_OK:
                break
            vpn = int(dut.o_walk_vpn.value)
            response = state in (WALK_WAIT_P0, WALK_WAIT_P1)
            if state == target and len(launched) == 1 and not held:
                assert int(dut.head_matches_q.value) == 0
                for edge in range(3):
                    no_publication(
                        await b.tick(
                            i_walk_resp_valid=0,
                            i_tlb_invalidate=int(edge == 0),
                            i_head_safe=int(edge == 2),
                        )
                    )
                    assert int(dut.state_q.value) == target
                held = True
            if state == CHECK_P1 and len(launched) == 1 and not blocked:
                # An older store still owns the walk port on entry.
                no_publication(
                    await b.tick(i_walk_resp_valid=0, i_older_vec_store_busy=0)
                )
                assert int(dut.state_q.value) == CHECK_P1
                blocked = True
            stale_fault = (
                held
                and target == WALK_REQ_P1
                and issued == [0x400, 0x401, 0x402, 0x403]
            )
            lose = (
                len(launched) == 1
                and not held
                and state
                == {
                    WALK_EVAL_P0: WALK_WAIT_P0,
                    WALK_REQ_P1: CHECK_P1,
                    WALK_EVAL_P1: WALK_WAIT_P1,
                }[target]
            )
            leaf = leaf_reply(vpn, fault=stale_fault, uncached=lose and response)
            base_or_stride = 0x2000 if int(dut.o_rf_read_addr.value) == 2 else 0x400FFE
            assert not int(dut.o_unc_req_valid.value)
            first = int(dut.o_desc_first_elem.value)
            sample = await b.tick(
                i_rf_read_data=base_or_stride,
                i_walk_resp_valid=int(response),
                i_walk_resp=leaf,
                i_older_vec_store_busy=int(
                    len(launched) == 1
                    and not blocked
                    and state == WALK_WAIT_P0
                    and not lose
                ),
                i_head_safe=int(not lose),
                i_tlb_invalidate=0,
                i_vmu_done=int(state == RUN_WAIT),
            )
            if sample["o_walk_req_valid"]:
                issued.append(vpn)
            if sample["o_desc_valid"]:
                launched.append(first)
            assert sample["o_vmem_head_fault"] == 0
        else:
            raise AssertionError((target, state, issued, launched))
        assert held and blocked
        assert launched == [0, 1]
        retry = [0x402] if target == WALK_EVAL_P0 else [0x402, 0x403]
        assert issued == [0x400, 0x401, *retry, 0x402, 0x403], (target, issued)


async def reach_preparation(
    b: Bench,
    target: int,
    *,
    split: bool = False,
    translated: bool = False,
    fault: bool = False,
    uncached: bool = False,
) -> None:
    """Overlap real span/translation work with a deliberately busy backend."""
    await b.reset(split=split, fault=translated, insn=0x0200E407, vtype=0x10)
    await b.tick(
        i_prepare_enable=1,
        i_vec_idle=0,
        i_rf_read_data=0x80000FF8 if split else 0x80000100,
    )
    for _ in range(90):
        state = int(b.dut.state_q.value)
        if state == target:
            assert int(b.dut.preparing_q.value)
            return
        response = state in (WALK_WAIT_P0, WALK_WAIT_P1)
        sample = await b.tick(
            i_walk_resp_valid=int(response),
            i_walk_resp=leaf_reply(
                int(b.dut.o_walk_vpn.value),
                fault=fault and (not split or state == WALK_WAIT_P1),
                uncached=uncached,
            ),
        )
        no_prepared_effect(sample, b.dut)
    raise AssertionError(f"preparation did not reach {target}: {state}")


@cocotb.test()
async def test_preparation_cancellation_every_phase(dut: Any) -> None:
    """Invalidate unpublished work at every span, walk and holding phase."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    phases = [(state, False, False) for state in (WAIT, DECODE, 5, 6, 11)]
    phases += [(state, True, True) for state in (7, 8, 9, 10, 12, 13, 14, 15, 16)]
    phases += [(PREPARED, False, False), (PREPARED, True, True)]
    events = (
        "i_flush_all",
        "i_flush_en",
        "i_head_tag",
        "i_vcfg_commit_valid",
        "i_vl_trim_pending",
        "i_csr_wb_pending",
        "i_tlb_invalidate",
        "i_int_take_armed",
        "i_vl",
        "i_vtype",
        "i_vstart",
        "i_translate",
        "i_eff_priv_u",
        "i_sum",
        "i_mxr",
        "i_pm_mode",
    )
    checked = 0
    for target, split, translated in phases:
        for event in events:
            # WAIT has not sampled the context yet. Context changes here are
            # captured as the new context; explicit commit events still cancel.
            if target == WAIT and event in (
                "i_vl",
                "i_vtype",
                "i_vstart",
                "i_translate",
                "i_eff_priv_u",
                "i_sum",
                "i_mxr",
                "i_pm_mode",
            ):
                continue
            await reach_preparation(b, target, split=split, translated=translated)
            old = int(getattr(dut, event).value)
            replacement = (
                4 if event == "i_head_tag" else 2 if event == "i_pm_mode" else old ^ 1
            )
            sample = await b.tick(**{event: replacement}, i_walk_resp_valid=0)
            no_prepared_effect(sample, dut)
            # Head equality and full-flush cleanup are registered locally.
            if event in ("i_head_tag", "i_flush_all"):
                sample = await b.tick()
                no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == IDLE, (target, event)
            checked += 1
    dut._log.info("Preparation cancellation checked at %d phase/event pairs", checked)


@cocotb.test()
async def test_prepared_fault_and_fallback_wait_for_drain(dut: Any) -> None:
    """Held metadata is inert and resumes through the original arm/settle path."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for fault, uncached, split, resume in (
        (False, False, False, COMMIT_ARM),
        (True, False, False, FAULT_ARM),
        (True, False, True, PARTIAL_ARM),
        (False, True, False, RUN_SEEK),
    ):
        await reach_preparation(
            b,
            PREPARED,
            translated=True,
            fault=fault,
            uncached=uncached,
            split=split,
        )
        assert int(dut.prepared_resume_q.value) == resume
        for _ in range(12):
            sample = await b.tick(i_walk_resp_valid=0, i_grant=1)
            no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == PREPARED
            assert not int(dut.fault_pending_q.value)
        sample = await b.tick(i_vec_idle=1)
        assert not sample["o_cdb_done"]
        assert (
            int(dut.state_q.value)
            == {
                COMMIT_ARM: COMMIT_SETTLE,
                FAULT_ARM: FAULT_SETTLE,
                PARTIAL_ARM: PARTIAL_SETTLE,
                RUN_SEEK: RUN_ADDR,
            }[resume]
        )
        if fault and not split:
            assert not int(dut.o_vmem_head_fault.value)
            await b.tick()
            assert int(dut.state_q.value) == CDB_FAULT
            assert int(dut.o_vmem_head_fault.value)


@cocotb.test()
async def test_admitted_span_arms_beside_older_work(dut: Any) -> None:
    """Only a fault-free cached span arms on admission; others wait to drain."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for fault, uncached, split, resume in (
        (False, False, False, COMMIT_ARM),
        (False, False, True, COMMIT_ARM),
        (True, False, False, FAULT_ARM),
        (True, False, True, PARTIAL_ARM),
        (False, True, False, RUN_SEEK),
    ):
        await reach_preparation(
            b,
            PREPARED,
            translated=True,
            fault=fault,
            uncached=uncached,
            split=split,
        )
        assert int(dut.prepared_resume_q.value) == resume
        if resume == COMMIT_ARM:
            # The admitted span arms on the next edge with the backend busy,
            # publishes its range under the shield and completes.
            sample = await b.tick(i_walk_resp_valid=0, i_span_admit=1)
            assert not sample["o_cdb_done"]
            assert int(dut.state_q.value) == COMMIT_SETTLE
            assert int(dut.o_vmem_head_shield.value) and not int(dut.preparing_q.value)
            sample = await b.tick(i_span_admit=0, i_grant=1)
            assert sample["o_vmt_range_valid"]
            assert int(dut.state_q.value) == CDB_OK
            continue
        for _ in range(8):
            sample = await b.tick(i_walk_resp_valid=0, i_span_admit=1, i_grant=1)
            no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == PREPARED, (resume, int(dut.state_q.value))
        sample = await b.tick(i_span_admit=0, i_vec_idle=1)
        assert int(dut.state_q.value) != PREPARED
    # A span admitted before it reaches its arm state never holds.
    await b.reset(fault=True, insn=0x0200E407, vtype=0x10)
    await b.tick(i_prepare_enable=1, i_vec_idle=0, i_span_admit=1)
    for _ in range(90):
        state = int(dut.state_q.value)
        assert state != PREPARED
        if state == COMMIT_SETTLE:
            break
        response = state in (WALK_WAIT_P0, WALK_WAIT_P1)
        await b.tick(
            i_walk_resp_valid=int(response),
            i_walk_resp=leaf_reply(int(dut.o_walk_vpn.value)),
        )
    else:
        raise AssertionError("admitted span did not arm")


@cocotb.test()
async def test_preparation_walk_owner_drain_and_store_order(dut: Any) -> None:
    """Delayed obsolete replies drain before reuse; every older store blocks walks."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for cancelled_by in ("i_vcfg_commit_valid", "i_flush_all", "i_tlb_invalidate"):
        await b.reset(fault=True, insn=0x0200E407, vtype=0x10)
        await b.tick(
            i_prepare_enable=1,
            i_vec_idle=0,
            i_older_vec_store_busy=1,
            i_sq_committed_empty=0,
        )
        for _ in range(25):
            sample = await b.tick()
            no_prepared_effect(sample, dut)
            assert not sample["o_walk_req_valid"]
        assert int(dut.state_q.value) == 11
        # Scalar drain alone cannot release a walk behind a vector store.
        for _ in range(8):
            sample = await b.tick(i_sq_committed_empty=1)
            assert not sample["o_walk_req_valid"]
        await b.tick(i_older_vec_store_busy=0)
        for _ in range(6):
            if int(dut.state_q.value) == WALK_WAIT_P0:
                break
            await b.tick()
        assert int(dut.state_q.value) == WALK_WAIT_P0
        epoch = int(dut.prepare_epoch_q.value)
        vpn = int(dut.o_walk_vpn.value)
        assert int(dut.walk_owner_pending_q.value)
        await b.tick(**{cancelled_by: 1})
        await b.tick(**{cancelled_by: 0}, i_head_is_vmem=0, i_prepare_enable=0)
        for _ in range(2):
            await b.tick()
        assert int(dut.state_q.value) == IDLE
        if cancelled_by != "i_tlb_invalidate":
            # Retain ownership even across full flush; no same-VPN request
            # or epoch reuse can precede this old response.
            for _ in range(10):
                sample = await b.tick(i_head_is_vmem=1, i_prepare_enable=1)
                assert not sample["o_walk_req_valid"]
                assert int(dut.prepare_epoch_q.value) == epoch
                assert int(dut.state_q.value) == IDLE
            sample = await b.tick(
                i_walk_resp_valid=1, i_walk_resp=leaf_reply(vpn, fault=True)
            )
            no_prepared_effect(sample, dut)
            assert not int(dut.walk_owner_pending_q.value)
            await b.tick(i_walk_resp_valid=0)
        else:
            # This event also discards the shared walker; no old reply follows.
            assert not int(dut.walk_owner_pending_q.value)
            await b.tick(i_head_is_vmem=1, i_prepare_enable=1)
        for _ in range(30):
            if int(dut.state_q.value) == WALK_WAIT_P0:
                break
            await b.tick()
        assert int(dut.state_q.value) == WALK_WAIT_P0
        assert int(dut.prepare_epoch_q.value) != epoch
        await b.tick(i_walk_resp_valid=1, i_walk_resp=leaf_reply(vpn))
        for _ in range(3):
            await b.tick(i_walk_resp_valid=0)
        assert int(dut.state_q.value) == PREPARED
        assert int(dut.prepared_resume_q.value) == COMMIT_ARM


@cocotb.test()
async def test_run_launch_head_mismatch(dut: Any) -> None:
    """A suppressed later descriptor waits for the same head, then launches once."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    for stride, count in RUN_CASES:
        await b.start_strided_run(stride, count)
        await b.reach_next_arm(count)
        assert int(dut.run_started_q.value) == 1
        no_publication(await b.tick(i_head_safe=0))
        assert int(dut.state_q.value) == RUN_LAUNCH
        assert int(dut.head_matches_q.value) == 0

        # Advancing to RUN_WAIT without a descriptor would wait forever.
        for _ in range(4):
            no_publication(await b.tick())
            assert int(dut.state_q.value) == RUN_LAUNCH
        no_publication(await b.tick(i_head_safe=1))
        await b.accept_strided(stride, count, 2 * count - 1)
        no_publication(await b.tick(i_vmu_done=1))
        assert int(dut.state_q.value) == RUN_SEEK
        b.check_boundary(2 * count)

        # A suppressed first launch has no accepted descriptor to preserve.
        await b.reach_strided_settle(stride)
        no_publication(await b.tick(i_head_safe=0))
        assert int(dut.state_q.value) == RUN_LAUNCH
        assert int(dut.run_started_q.value) == 0
        no_publication(await b.tick())
        assert int(dut.state_q.value) == IDLE
        assert int(dut.o_vmem_head_shield.value) == 0


@cocotb.test()
async def test_run_wait_head_mismatch_drains_accepted_element(dut: Any) -> None:
    """An accepted element or sector drains under mismatch. New work waits for the head."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)

    async def drain_with_mismatch() -> None:
        no_publication(await b.tick(i_head_safe=0))
        assert int(dut.head_matches_q.value) == 0
        for _ in range(3):
            no_publication(await b.tick())
            assert int(dut.state_q.value) == RUN_WAIT
            assert int(dut.o_vmem_head_shield.value) == 1
            assert int(dut.o_vmem_fault_vstart_valid.value) == 0
        no_publication(await b.tick(i_vmu_done=1))

    for stride, count in RUN_CASES:
        await b.start_strided_run(stride, count)
        await drain_with_mismatch()
        assert int(dut.state_q.value) == RUN_SEEK
        b.check_boundary(count)
        for _ in range(3):
            no_publication(await b.tick(i_vmu_done=0))
            assert int(dut.state_q.value) == RUN_SEEK
            b.check_boundary(count)
        no_publication(await b.tick(i_head_safe=1))
        assert int(dut.state_q.value) == RUN_SEEK
        no_publication(await b.tick())
        assert int(dut.state_q.value) == RUN_ADDR
        b.check_boundary(count)

    # With no remaining elements the hold point is CDB_OK. Even with a
    # grant, the final sector cannot publish completion under the wrong head.
    await b.start_strided_run(8, 3, vl=3)
    await drain_with_mismatch()
    for _ in range(3):
        assert int(dut.state_q.value) == CDB_OK
        assert int(dut.o_vmem_head_shield.value) == 1
        assert int(dut.o_vmem_fault_vstart_valid.value) == 0
        no_publication(await b.tick(i_vmu_done=0))
    no_publication(await b.tick(i_head_safe=1))
    await b.retire_run()


@cocotb.test()
async def test_cached_decode_admission_and_cancellation(dut: Any) -> None:
    """A warm ordinary descriptor reads and decodes in two cycles beside older work."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    changes = [None, "head", "vtype", "flush", "interrupt", "x0"]
    if RVY:
        changes.append("capability x0")
    for change in changes:
        await reach_preparation(b, PREPARED, translated=False)
        assert int(dut.decode_valid_q.value) & 1
        # Cancel the unpublished attempt; the decoded attributes remain valid.
        epoch = int(dut.prepare_epoch_q.value)
        # Reuse the decoded shape with x0 as the new base. The scalar
        # port still carries the previous cached address.
        use_x0 = change in ("x0", "capability x0")
        insn = 0x02006407 if use_x0 else 0x0200E407
        mode = INTEGER_POINTER_INPUTS if change == "x0" else {}
        await b.tick(i_flush_en=1, i_head_insn=insn, **mode)
        assert int(dut.state_q.value) == IDLE
        await b.tick(i_flush_en=0)
        assert int(dut.state_q.value) == WAIT
        assert int(dut.wait_q.value) and int(dut.cached_decode_q.value)
        assert int(dut.prepare_epoch_q.value) == (epoch + 1) % 4
        if change == "head":
            await b.tick(i_head_tag=4, i_head_is_vmem=0)
            for _ in range(5):
                sample = await b.tick()
                no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == IDLE
        elif change in ("flush", "interrupt"):
            signal = "i_flush_en" if change == "flush" else "i_int_take_armed"
            sample = await b.tick(**{signal: 1})
            assert not sample["o_rf_read_en"]
            no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == IDLE
        elif change == "vtype":
            await b.tick(i_vtype=0x100)
            assert int(dut.state_q.value) == DECODE
            assert not int(dut.use_cached_decode.value)
            await b.tick()
            assert int(dut.state_q.value) == FAULT_ARM
            sample = await b.tick()
            no_prepared_effect(sample, dut)
            assert int(dut.state_q.value) == PREPARED
        else:
            sample = await b.tick()
            assert sample["o_rf_read_en"]
            assert int(dut.state_q.value) == DECODE
            assert int(dut.use_cached_decode.value)
            sample = await b.tick()
            # The addresses are already registered.
            assert int(dut.state_q.value) == SPAN_ADDRESSED
            no_prepared_effect(sample, dut)
            for _ in range(20):
                sample = await b.tick()
                no_prepared_effect(sample, dut)
                if int(dut.state_q.value) == PREPARED:
                    break
            else:
                raise AssertionError("cached span failed to reach its admission wait")
            if use_x0:
                assert int(dut.va_first_q.value) == 0
                assert int(dut.prepared_resume_q.value) == RUN_SEEK
                if change == "capability x0":
                    for _ in range(40):
                        assert not int(dut.o_unc_req_valid.value)
                        await b.tick(i_vec_idle=1, i_unc_port_ready=1)
                        if int(dut.state_q.value) == FAULT_ARM:
                            break
                    else:
                        raise AssertionError("x0 did not raise a capability load fault")
                    assert int(dut.fault_cause_q.value) == 17
                    assert int(dut.fault_tval_q.value) == 0
                    continue
                for _ in range(40):
                    no_publication(await b.tick(i_vec_idle=1, i_unc_port_ready=1))
                    if int(dut.o_unc_req_valid.value):
                        break
                else:
                    raise AssertionError("no uncached load from x0")
                assert not int(dut.o_unc_req_write.value)
                assert int(dut.o_unc_req_addr.value) == 0
                continue
            await b.tick(i_span_admit=1)
            assert int(dut.state_q.value) == COMMIT_SETTLE
            await b.tick()
            assert int(dut.state_q.value) == CDB_OK


@cocotb.test()
async def test_ordinary_span_control_interval(dut: Any) -> None:
    """Bound a ready single-page span through its retirement handoff."""
    Clock(dut.i_clk, 10, unit="ns").start()
    b = Bench(dut)
    await b.reset(insn=0x0200E407, vl=4, vtype=0x10)
    await b.tick(i_rst=1, i_head_is_vmem=0)
    await b.tick(i_rst=0, i_prepare_enable=1, i_span_admit=1, i_grant=1, i_vec_idle=0)
    for tag in (4, 5, 6):
        seen_wait = None
        seen_span = None
        seen_addresses = None
        states: list[int] = []
        # The third span uses a different scalar base and vector destination.
        insn = (
            0x0200E407
            if tag != 6
            else (1 << 25) | (7 << 15) | (6 << 12) | (12 << 7) | 0x07
        )
        base = 0x80000100 if tag != 6 else 0x80000380
        await b.tick(
            i_head_is_vmem=1,
            i_head_tag=tag,
            i_head_vmt_idx=tag - 4,
            i_head_insn=insn,
            i_rf_read_data=base,
        )
        for cycle in range(60):
            state = int(dut.state_q.value)
            if state == WAIT and seen_wait is None:
                seen_wait = cycle
            if (
                state in (5, SPAN_ADDRESSED) and seen_span is None
            ):  # address formation or its registered result
                seen_span = cycle
            if state == DECODE and tag == 6:
                assert int(dut.use_cached_decode.value)
                assert int(dut.o_rf_read_addr.value) == 7
            if state == SPAN_ADDRESSED and seen_addresses is None:
                assert int(dut.va_first_q.value) == base
                seen_addresses = cycle
            if seen_wait is not None:
                states.append(state)
            sample = await b.tick(
                i_commit_valid=int(state == WAIT_RETIRE), i_commit_tag=tag
            )
            if sample["o_desc_valid"]:
                assert seen_wait is not None and seen_span is not None
                assert seen_addresses is not None
                address_cycles = seen_addresses - seen_wait
                control_cycles = cycle - seen_wait + 1
                assert address_cycles <= (3 if tag == 4 else 2), states
                # RVY decodes the capability and checks the span in two cycles.
                check = 2 if RVY else 0
                assert control_cycles <= (8 if tag == 4 else 7) + check, states
                dut._log.info(
                    "Ordinary span tag=%d admission=%d addresses=%d control=%d states=%s",
                    tag,
                    seen_span - seen_wait,
                    address_cycles,
                    control_cycles,
                    states,
                )
                break
        else:
            raise AssertionError("ordinary span did not retire")
        await b.tick(i_head_is_vmem=0, i_commit_valid=0)
        await b.tick()
