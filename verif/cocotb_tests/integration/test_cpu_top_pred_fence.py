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

"""Check which parcels count and serialize as indirect jumps on cpu_top.

Reserved 0x8002 expands to a JALR and a faulted JALR keeps its opcode, but both
trap. Legal C.JR controls take the same paths and must still count and stall.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb_tests.cpu_structs import ID_TO_EX_FIELDS, PD_TO_ID_FIELDS
from cocotb_tests.integration.test_cpu_top import (
    System,
    addi,
    load,
    store,
    trap_program,
    trap_setup,
)
from utils.packed_structs import assert_port_width, unpack_struct

CONTROL_FLOW_SERIALIZE = 6
PRED_FENCE_INDIRECT = 22

C_NOP = 0x0001
C_JR_X0 = 0x8002  # reserved
C_JR_X8 = 0x8402
AUIPC_X8 = 0x0000_0417
BEQ_X3_X0 = 0x0001_8463  # beq x3, x0, +8


@contextmanager
def _branches_predicted_not_taken(dut: Any) -> Iterator[None]:
    """Hold both direction predictors low.

    i_disable_branch_prediction leaves them active in PD, and with a random
    start their tables could steer fetch around the instruction under test.
    """
    front = dut.hart.cpu_inst.if_stage_inst
    front.dir_taken_f0.value = Force(0)
    front.f1_tage_cov.value = Force(0)
    try:
        yield
    finally:
        front.dir_taken_f0.value = Release()
        front.f1_tage_cov.value = Release()


async def _run(dut: Any, *, reserved: bool) -> tuple[int, int]:
    s = System(dut, coherence=True)
    # Counter 22 counts cycles. For the control only, an untaken BNE in ID
    # wins over C.JR in PD, leaving exactly one eligible cycle in ID.
    prefix = 0x0001_0001 if reserved else 0x0000_1463  # c.nop pair or bne x0,x0,+8
    word = (C_NOP << 16) | (C_JR_X0 if reserved else C_JR_X8)
    body = trap_program(s, [AUIPC_X8, addi(8, 8, 0x80), prefix, word])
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
    with _branches_predicted_not_taken(dut):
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
        assert trap == (2, pc, C_JR_X0)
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


@cocotb.test()
async def reserved_c_jr_does_not_count_as_indirect_jump(dut: Any) -> None:
    """Trap on 0x8002 without stalling or counting an indirect jump."""
    before, after = await _run(dut, reserved=True)
    assert after == before, f"PRED_FENCE_INDIRECT {before} -> {after}"


@cocotb.test()
async def legal_c_jr_counts_once(dut: Any) -> None:
    """Count C.JR x8 once in its single eligible cycle and reach its target."""
    before, after = await _run(dut, reserved=False)
    assert after == before + 1


async def _run_queued(dut: Any, *, reserved: bool, slot: int) -> tuple[int, int, int]:
    """Hold a C.JR in the decoded queue behind an unresolved branch.

    Return the queued cycles, those with an indirect jump pending in the queue,
    and those counted as control-flow serialization over the whole program.
    """
    s = System(dut, coherence=True)
    cpu = dut.hart.cpu_inst
    control = cpu.ooo_pipeline_control_inst
    queue = cpu.gen_decoded_queue.u_queue
    perf = cpu.gen_perf_counters.perf_counter_aggregator_inst
    jump = C_JR_X0 if reserved else C_JR_X8
    word = (C_NOP << 16) | jump if slot == 1 else (jump << 16) | C_NOP
    # Every branch waits for the device read. One more branch than there are
    # checkpoints blocks dispatch with the C.JR's bundle behind it.
    branches = [BEQ_X3_X0] * (len(control.i_checkpoint_in_use) + 1)
    body = trap_program(
        s, [AUIPC_X8, addi(8, 8, 0x80), load(3, 1, 4, 4), *branches, word]
    )
    pc = body + 4 * (3 + len(branches)) + 2 * (slot - 1)
    s.program([addi(2, 0, 0x55), store(2, 1, 0x28, 3), 0x6F], body + 0x80)
    s.read_latency[0x4000_0004] = 200
    await s.reset()
    dut.i_disable_branch_prediction.value = 1
    packet = cpu.decoded_packet if slot == 1 else cpu.decoded_packet_2

    in_id: list[int] = []
    queued: list[int] = []
    pending: list[int] = []
    stalled: list[int] = []

    def observe() -> None:
        if in_id and control.branch_unresolved.value and int(queue.count_q.value) >= 2:
            queued.append(s.cycle)
        if cpu.decoded_queue_indirect_pending.value:
            pending.append(s.cycle)
        if control.o_front_end_cf_serialize_stall.value:
            stalled.append(s.cycle)
        if not in_id and cpu.pd_valid_q.value:
            decoded = unpack_struct(ID_TO_EX_FIELDS, int(packet.value))
            if decoded["is_real"] and decoded["program_counter"] == pc:
                in_id.append(s.cycle)
                assert decoded["insn_bits"] == jump
                assert decoded["is_illegal_instruction"] == reserved
                assert decoded["is_jump_and_link_register"]

    s.before_edge = observe
    with _branches_predicted_not_taken(dut):
        await s.until_write(0x4000_0020 if reserved else 0x4000_0028, timeout=2000)
    values = {addr: value for _, addr, value in s.effects}
    assert 0x4000_0008 not in values, "unexpected fall-through"
    if reserved:
        assert (
            values[0x4000_0010],
            values[0x4000_0018],
            values[0x4000_0020],
        ) == (2, pc, C_JR_X0)
    else:
        assert values[0x4000_0028] == 0x55
    serialize = int(perf.perf_top_live[CONTROL_FLOW_SERIALIZE].value)
    indirect = int(perf.perf_top_live[PRED_FENCE_INDIRECT].value)
    dut._log.info(
        "slot %d %#06x: queued %d cycles, queue pending %d, stalled %d, "
        "CONTROL_FLOW_SERIALIZE %d, PRED_FENCE_INDIRECT %d",
        slot,
        jump,
        len(queued),
        len(pending),
        len(stalled),
        serialize,
        indirect,
    )
    assert len(queued) > 50, "the C.JR did not wait in the queue"
    assert serialize == len(stalled)
    return len(pending), serialize, indirect


@cocotb.test()
@cocotb.parametrize(slot=[1, 2])
async def queued_reserved_c_jr_does_not_serialize(dut: Any, slot: int) -> None:
    """Queue 0x8002 behind an unresolved branch without holding the front end."""
    assert await _run_queued(dut, reserved=True, slot=slot) == (0, 0, 0)


@cocotb.test()
@cocotb.parametrize(slot=[1, 2])
async def queued_legal_c_jr_serializes(dut: Any, slot: int) -> None:
    """Hold the front end while a legal C.JR waits behind an unresolved branch."""
    pending, serialize, _ = await _run_queued(dut, reserved=False, slot=slot)
    assert pending > 50 and serialize > 50


@cocotb.test()
async def faulted_jalr_does_not_count_as_indirect_jump(dut: Any) -> None:
    """Trap on a JALR whose upper half faults without counting it."""
    s = System(dut, coherence=True)
    boundary = s.boot + 0x40
    pc = boundary - 2
    # C.NOPs fill the first block up to the low half of jalr x0, 0(x8).
    fill = 0x40 // 4 - 1 - len(trap_setup())
    body = trap_program(s, [0x0001_0001] * fill + [0x0067_0001])
    assert body + 4 * (fill + 1) == boundary
    s.error_reads.add(boundary)
    await s.reset()
    dut.i_disable_branch_prediction.value = 1
    cpu = dut.hart.cpu_inst
    perf = cpu.gen_perf_counters.perf_counter_aggregator_inst
    pd_cycles: list[int] = []

    def observe() -> None:
        pd = unpack_struct(PD_TO_ID_FIELDS, int(cpu.from_pd_to_id.value))
        if (
            cpu.if_valid_q.value
            and not pd["inject_nop"]
            and pd["program_counter"] == pc
        ):
            pd_cycles.append(s.cycle)
            assert pd["fetch_fault"] and pd["fetch_fault_hi"]
            assert int(pd["instruction"]) & 0x7F == 0x67

    s.before_edge = observe
    await s.until_write(0x4000_0020, timeout=2000)
    values = {addr: value for _, addr, value in s.effects}
    assert (
        values[0x4000_0010],
        values[0x4000_0018],
        values[0x4000_0020],
    ) == (1, pc, boundary)
    count = int(perf.perf_top_live[PRED_FENCE_INDIRECT].value)
    dut._log.info("faulted JALR in PD %s, PRED_FENCE_INDIRECT %d", pd_cycles, count)
    assert pd_cycles
    assert count == 0
