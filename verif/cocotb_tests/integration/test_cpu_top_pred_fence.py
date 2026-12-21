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

"""Measure PRED_FENCE_INDIRECT on reserved and legal slot-1 C.JR encodings."""

from typing import Any

import cocotb
from cocotb_tests.cpu_structs import ID_TO_EX_FIELDS, PD_TO_ID_FIELDS
from cocotb_tests.integration.test_cpu_top import System, addi, store, trap_program
from utils.packed_structs import assert_port_width, unpack_struct

PRED_FENCE_INDIRECT = 22


class ReservedIndirectJumpError(AssertionError):
    """The reserved halfword incremented the indirect-jump counter."""


async def _run(dut: Any, *, reserved: bool) -> tuple[int, int]:
    s = System(dut, coherence=True)
    # Counter 22 counts cycles. For the control only, an untaken BNE in ID
    # wins over C.JR in PD, leaving exactly one eligible cycle in ID.
    prefix = 0x0001_0001 if reserved else 0x0000_1463  # c.nop pair or bne x0,x0,+8
    word = 0x0001_8002 if reserved else 0x0001_8402  # c.jr x0/x8, c.nop
    body = trap_program(
        s,
        [
            0x0000_0417,  # auipc x8, 0
            addi(8, 8, 0x80),
            prefix,
            word,
        ],
    )
    pc = body + 12
    assert (pc - 4) % 8 == 0
    s.program([addi(2, 0, 0x55), store(2, 1, 0x28, 3), 0x6F], body + 0x80)
    await s.reset()
    dut.i_disable_branch_prediction.value = 1
    cpu = dut.hart.cpu_inst
    control = cpu.ooo_pipeline_control_inst
    perf = cpu.gen_perf_counters.perf_counter_aggregator_inst
    counter = perf.perf_top_live[PRED_FENCE_INDIRECT]
    assert_port_width(cpu.from_pd_to_id, PD_TO_ID_FIELDS)
    assert_port_width(cpu.decoded_packet, ID_TO_EX_FIELDS)

    pd_cycles: list[int] = []
    id_cycles: list[int] = []
    events: list[int] = []
    counts: dict[int, int] = {}

    def observe() -> None:
        pd = unpack_struct(PD_TO_ID_FIELDS, int(cpu.from_pd_to_id.value))
        decoded = unpack_struct(ID_TO_EX_FIELDS, int(cpu.decoded_packet.value))
        in_pd = (
            cpu.if_valid_q.value
            and not pd["inject_nop"]
            and pd["program_counter"] == pc
        )
        in_id = (
            cpu.pd_valid_q.value
            and decoded["is_real"]
            and decoded["program_counter"] == pc
        )
        if cpu.prediction_fence_indirect.value:
            assert in_pd or in_id, f"unrelated indirect jump at cycle {s.cycle}"
            events.append(s.cycle)
        if in_pd:
            pd_cycles.append(s.cycle)
            assert pd["raw_parcel"] == word & 0xFFFF
            assert pd["is_compressed"] and not pd["fetch_fault"]
            assert not pd["btb_predicted_taken"]
            assert pd["illegal_instruction"] == reserved
            assert cpu.pd_valid_q.value and decoded["is_real"]
            assert decoded["program_counter"] == pc - 4
            if reserved:
                slot2 = unpack_struct(ID_TO_EX_FIELDS, int(cpu.decoded_packet_2.value))
                assert slot2["is_real"] and slot2["program_counter"] == pc - 2
                assert decoded["insn_bits"] == slot2["insn_bits"] == 1
            else:
                assert decoded["insn_bits"] == prefix
                assert cpu.prediction_fence_branch.value
        if in_id:
            id_cycles.append(s.cycle)
            assert decoded["insn_bits"] == word & 0xFFFF
            assert decoded["is_compressed"] and not decoded["is_fetch_fault"]
            assert decoded["is_illegal_instruction"] == reserved
            assert not decoded["btb_predicted_taken"]

        # The counter registers its input, then adds it on the next edge.
        if in_pd or in_id or (id_cycles and s.cycle <= id_cycles[-1] + 2):
            counts[s.cycle] = int(counter.value)
        if in_pd or in_id:
            assert not cpu.flush_pipeline.value and not control.i_flush_pipeline.value
            assert not cpu.pd_redirect.value
            dut._log.info(
                "cycle %d %s pc=%#x pending=%d queued=%d unresolved=%d request=%d stall=%d",
                s.cycle,
                "PD" if in_pd else "ID",
                pc,
                int(control.i_front_end_indirect_control_flow_pending.value),
                int(cpu.decoded_queue_indirect_pending.value),
                int(control.branch_unresolved.value),
                int(control.front_end_cf_serialize_stall_comb.value),
                int(control.o_front_end_cf_serialize_stall.value),
            )
            if reserved:
                assert not control.branch_unresolved.value
                assert not control.front_end_cf_serialize_stall_comb.value
                assert not control.o_front_end_cf_serialize_stall.value
        if reserved and id_cycles and s.cycle == id_cycles[-1] + 1:
            assert not control.o_front_end_cf_serialize_stall.value

    # Sample before each rising edge through the trap handler or target store.
    s.before_edge = observe
    await s.until_write(0x4000_0020 if reserved else 0x4000_0028, timeout=1000)
    assert len(pd_cycles) == 1 and id_cycles == [pd_cycles[0] + 1], (
        pd_cycles,
        id_cycles,
    )
    values = {addr: value for _, addr, value in s.effects}
    assert 0x4000_0008 not in values, "unexpected fall-through"
    if reserved:
        trap = (values[0x4000_0010], values[0x4000_0018], values[0x4000_0020])
        dut._log.info("mcause=%d mepc=%#x mtval=%#x", *trap)
        assert trap == (2, pc, 0x8002)
    else:
        assert values[0x4000_0028] == 0x55
        assert events == id_cycles

    dut._log.info(
        "PRED_FENCE_INDIRECT event cycles %s, live totals by cycle %s", events, counts
    )
    before = counts[pd_cycles[0]]
    after = counts[id_cycles[0] + 2]
    assert int(counter.value) == after
    return before, after


@cocotb.test(expect_error=ReservedIndirectJumpError)
async def reserved_c_jr_does_not_count_as_indirect_jump(dut: Any) -> None:
    """Trap on 0x8002 without stalling or counting an indirect jump."""
    before, after = await _run(dut, reserved=True)
    if after != before:
        raise ReservedIndirectJumpError(f"PRED_FENCE_INDIRECT {before} -> {after}")


@cocotb.test()
async def legal_c_jr_counts_once(dut: Any) -> None:
    """Count C.JR x8 once in its single eligible cycle and reach its target."""
    before, after = await _run(dut, reserved=False)
    assert after == before + 1
