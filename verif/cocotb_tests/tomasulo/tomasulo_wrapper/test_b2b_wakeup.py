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

"""Back-to-back issue of operations that depend on single-cycle integer results.

INT_RS port 0, MEM_RS and MUL_RS wake from both of INT_RS's stage-2 registers.
The program runner schedules external results on the DIV slot and checks
operands, broadcasts, issue cycles and ports against the program model.
The guard tests also exercise a live MUL/ADD/XOR chain while FP and memory
activity changes the availability of the early lanes. The wrap test tracks
full-width operands and writes through checkpoint restore and tag reuse.
"""

from dataclasses import dataclass
from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.directed import CheckedBins, integer_edges
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    unpack_cdb_broadcast,
)
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    BranchUpdate,
)

from .test_tomasulo_wrapper import (
    FU_DIV,
    FU_MEM,
    FU_MUL,
    RS_FP,
    RS_INT,
    RS_MEM,
    RS_MUL,
    _parse_instr_op_enum,
    make_branch_req,
    make_fp_req,
    make_int_req,
    make_store_req,
    setup_test,
)

OPS = _parse_instr_op_enum()
MASK = (1 << 64) - 1
# Values of the external results; a source -k names external result k.
EXTERNAL = {1: 0x0123_4567_89AB_CDEF, 2: 0x0F1E_2D3C_4B5A_6978, 3: 0x1F00}
STATION = {"LOAD": RS_MEM, "STORE": RS_MEM, "MUL": RS_MUL}
PORTS = {RS_INT: "int0", RS_MEM: "mem", RS_MUL: "mul"}


@dataclass
class Op:
    """An operation; each source is a constant, -k for external k, or a label."""

    name: str
    src1: int | str
    src2: int | str
    imm: int | None = None
    tag: int = -1

    @property
    def station(self) -> int:
        """Return the station the operation waits in."""
        return STATION.get(self.name, RS_INT)

    @property
    def reads_src2(self) -> bool:
        """Return whether src2 is an operand: no immediate, or a store's data."""
        return self.imm is None or self.name == "STORE"


def evaluate(program: dict[str, Op], label: str) -> int:
    """Return the result of a labelled integer or multiply operation."""
    op = program[label]

    def value(source: int | str) -> int:
        if isinstance(source, str):
            return evaluate(program, source)
        return EXTERNAL[-source] if source < 0 else source

    a = value(op.src1)
    b = op.imm if op.imm is not None else value(op.src2)
    if op.name in ("ADD", "ADDI"):
        return (a + b) & MASK
    if op.name == "XOR":
        return a ^ b
    if op.name == "SRL":
        return a >> (b & 63)
    if op.name == "SLL":
        return (a << (b & 63)) & MASK
    if op.name == "MUL":
        return (a * b) & MASK
    raise ValueError(op.name)


async def run_program(
    iface: Any,
    dut: Any,
    program: dict[str, Op],
    releases: dict[int, int],
    contend: tuple[int, ...] = (),
    flush: tuple[int, str] | None = None,
    cycles: int = 24,
) -> tuple[dict[str, list[tuple[int, str]]], dict[str, int], list[dict[str, int]]]:
    """Dispatch a program in entry order, then run it for ``cycles`` cycles.

    ``releases`` maps external k to the cycle the DIV slot broadcasts it, at
    most one per cycle.
    Each cycle in ``contend`` fills both CDB lanes with MUL and MEM results,
    so an ALU result of that cycle waits in its adapter. ``flush`` gives a
    cycle and the label whose tag is the partial-flush point. Returns each
    operation's issues as (cycle, port), its broadcast results, and per-cycle
    samples of port 0's stage-2 and ready state.
    """
    assert len(set(releases.values())) == len(releases), releases
    for station in PORTS:
        iface.set_fu_ready(station, True)
    iface.set_commit_hold(True)
    external = {k: await iface.dispatch(make_int_req(rd=1)) for k in EXTERNAL}
    fillers = [await iface.dispatch(make_int_req(rd=2)) for _ in range(2)]
    for index, op in enumerate(program.values()):
        request = make_store_req() if op.name == "STORE" else make_int_req(rd=3 + index)
        op.tag = await iface.dispatch(request)

    def source(value: int | str) -> tuple[bool, int, int]:
        if isinstance(value, str):
            return False, 0, program[value].tag
        if value < 0:
            return False, 0, external[-value]
        return True, value, 0

    for op in program.values():
        ready1, value1, tag1 = source(op.src1)
        ready2, value2, tag2 = source(op.src2)
        iface.drive_rs_dispatch(
            rs_type=op.station,
            rob_tag=op.tag,
            op=OPS[op.name],
            src1_ready=ready1,
            src1_value=value1,
            src1_tag=tag1,
            src2_ready=ready2 or not op.reads_src2,
            src2_value=value2,
            src2_tag=tag2,
            src3_ready=True,
            use_imm=op.imm is not None,
            imm=op.imm or 0,
            mem_size=3,
            mem_signed=False,
        )
        await iface.step()
    iface.clear_rs_dispatch()

    def operand(op: Op, field: str) -> int:
        source_value = op.src1 if field == "src1_value" else op.src2
        if isinstance(source_value, str):
            return evaluate(program, source_value)
        return EXTERNAL[-source_value] if source_value < 0 else source_value

    issues: dict[str, list[tuple[int, str]]] = {label: [] for label in program}
    results: dict[str, int] = {}
    port0: list[dict[str, int]] = []
    by_tag = {op.tag: label for label, op in program.items()}
    for cycle in range(cycles):
        iface.clear_all_fu_completes()
        iface.clear_flush_en()
        for k, at in releases.items():
            if cycle == at:
                iface.drive_fu_complete(FU_DIV, external[k], value=EXTERNAL[k])
        if cycle in contend:
            iface.drive_fu_complete(FU_MUL, fillers[0], value=0xBAD0)
            iface.drive_fu_complete(FU_MEM, fillers[1], value=0xBAD1)
        if flush is not None and cycle == flush[0]:
            iface.drive_flush_en(program[flush[1]].tag)
        await Timer(1, unit="ps")
        port0.append(
            {
                "staged": int(dut.int_rs_issue_staged.value),
                "ready": int(dut.int_rs_fu_ready.value),
                "tag": iface.read_rs_issue()["rob_tag"],
            }
        )
        for port, issue in (
            ("int0", iface.read_rs_issue()),
            ("int1", iface.read_int_rs_issue_2()),
            ("mem", iface.read_rs_issue_for(RS_MEM)),
            ("mul", iface.read_rs_issue_for(RS_MUL)),
        ):
            if issue["valid"] and issue["rob_tag"] in by_tag:
                label = by_tag[issue["rob_tag"]]
                op = program[label]
                assert issue["src1_value"] == operand(op, "src1_value"), (label, cycle)
                if op.reads_src2:
                    assert issue["src2_value"] == operand(op, "src2_value"), (
                        label,
                        cycle,
                    )
                    if port == "int1" and op.name in ("SRL", "SLL"):
                        shift = int(dut.int_rs_issue_shift_amount_2.value)
                        assert shift == issue["src2_value"] & 63, (label, cycle)
                issues[label].append((cycle, port))
        for signal in (dut.o_cdb, dut.o_cdb_2):
            packet = unpack_cdb_broadcast(int(signal.value))
            if packet.valid and packet.tag in by_tag:
                label = by_tag[packet.tag]
                if program[label].station == RS_MEM:
                    continue
                assert label not in results, (label, cycle)
                assert packet.value == evaluate(program, label), (label, cycle)
                results[label] = packet.value
        await iface.step()
    iface.clear_all_fu_completes()
    iface.clear_flush_en()
    return issues, results, port0


def single_issues(
    issues: dict[str, list[tuple[int, str]]],
) -> dict[str, tuple[int, str]]:
    """Return each operation's only issue."""
    for label, seen in issues.items():
        assert len(seen) == 1, (label, seen)
    return {label: seen[0] for label, seen in issues.items()}


def computed(program: dict[str, Op]) -> set[str]:
    """Return the labels of the operations that broadcast a checked result."""
    return {label for label, op in program.items() if op.station != RS_MEM}


@cocotb.test()
async def test_dependent_chain_issues_back_to_back(dut: Any) -> None:
    """A resident chain of five dependent operations issues on consecutive cycles."""
    iface, _ = await setup_test(dut)
    program = {
        "a": Op("ADD", -1, 0x11),
        "b": Op("XOR", "a", 0xF0F0),
        "c": Op("ADDI", "b", 0, imm=0x7FF),
        "d": Op("SLL", "c", 3),
        "e": Op("ADD", "d", "a"),
    }
    issues, results, _ = await run_program(iface, dut, program, releases={1: 1})
    first = single_issues(issues)
    start = first["a"][0]
    for offset, label in enumerate(program):
        assert first[label] == (start + offset, "int0"), first
    assert set(results) == computed(program)


@cocotb.test()
async def test_port0_wakes_from_both_lanes(dut: Any) -> None:
    """Port 0 issues a consumer of either port's producer in the next cycle.

    The producers issue together, p on port 0 and q on port 1. In the next
    cycle c takes port 0 on one producer's lane; d, which reads the other, is
    ready only through a lane, so port 1 leaves it and it issues a cycle
    later from the CDB. The crossed run swaps the producers.
    """
    iface, _ = await setup_test(dut)
    for crossed in (False, True):
        await iface.reset_dut()
        program = {
            "p": Op("ADD", -1, 5),
            "q": Op("XOR", -1, 0x55),
            "c": Op("ADD", "q" if crossed else "p", 9),
            "d": Op("SRL", 0xFFFF_0000_FFFF_0000, "p" if crossed else "q"),
        }
        issues, results, _ = await run_program(iface, dut, program, releases={1: 1})
        first = single_issues(issues)
        cycle = first["p"][0]
        assert first["p"] == (cycle, "int0"), (crossed, first)
        assert first["q"] == (cycle, "int1"), (crossed, first)
        assert first["c"] == (cycle + 1, "int0"), (crossed, first)
        assert first["d"][0] == cycle + 2, (crossed, first)
        assert set(results) == computed(program)


@cocotb.test()
async def test_port1_takes_entry_beside_lane_wake(dut: Any) -> None:
    """Port 1 issues the oldest other ready entry when port 0 takes a lane wake.

    b is ready only through a's lane and sits below c, which the CDB wakes in
    the same cycle. Port 0 takes b; port 1 takes c, as it excludes port 0's
    pick and not c, the lowest entry ready without the lanes.
    """
    iface, _ = await setup_test(dut)
    program = {
        "a": Op("ADD", -1, 1),
        "b": Op("ADD", "a", 2),
        "c": Op("XOR", -2, 3),
    }
    issues, results, _ = await run_program(iface, dut, program, releases={1: 1, 2: 2})
    first = single_issues(issues)
    cycle = first["a"][0]
    assert first["a"] == (cycle, "int0"), first
    assert first["b"] == (cycle + 1, "int0"), first
    assert first["c"] == (cycle + 1, "int1"), first
    assert set(results) == computed(program)


@cocotb.test()
async def test_memory_operands_issue_back_to_back(dut: Any) -> None:
    """MEM_RS issues a load or store the cycle after its integer producer.

    A two-operation chain computes a load's base; a third operation, on port 1
    beside the chain's start, computes a store's data.
    """
    iface, _ = await setup_test(dut)
    program = {
        "a": Op("ADD", -3, 0x80),
        "q": Op("XOR", -3, 0x77),
        "b": Op("ADDI", "a", 0, imm=0x80),
        "load": Op("LOAD", "b", 0, imm=8),
        "store": Op("STORE", 0x4000, "q", imm=0),
    }
    issues, results, _ = await run_program(iface, dut, program, releases={3: 1})
    first = single_issues(issues)
    cycle = first["a"][0]
    assert first["a"] == (cycle, "int0") and first["q"] == (cycle, "int1"), first
    assert first["b"] == (cycle + 1, "int0"), first
    assert first["store"] == (cycle + 1, "mem"), first
    assert first["load"] == (cycle + 2, "mem"), first
    assert set(results) == computed(program)


@cocotb.test()
async def test_multiply_issues_back_to_back(dut: Any) -> None:
    """MUL_RS issues a multiply the cycle after its integer producers.

    p and q issue together on the two ports and m reads both, so its operands
    come from both lanes; the crossed run swaps its sources.
    """
    iface, _ = await setup_test(dut)
    for crossed in (False, True):
        await iface.reset_dut()
        program = {
            "p": Op("ADD", -1, 3),
            "q": Op("XOR", -1, 0x9),
            "m": Op("MUL", "q", "p") if crossed else Op("MUL", "p", "q"),
        }
        issues, results, _ = await run_program(
            iface, dut, program, releases={1: 1}, cycles=32
        )
        first = single_issues(issues)
        cycle = first["p"][0]
        assert first["p"] == (cycle, "int0"), (crossed, first)
        assert first["q"] == (cycle, "int1"), (crossed, first)
        assert first["m"] == (cycle + 1, "mul"), (crossed, first)
        assert set(results) == computed(program)


@cocotb.test()
async def test_consumer_takes_word_from_held_producer(dut: Any) -> None:
    """A load issues on the result of a producer that port 0 holds.

    Both CDB lanes carry MUL and MEM results in the cycle ``first`` executes,
    so its result waits in the ALU adapter. With ``busy`` in port 1's stage 2,
    port 0 then holds ``held``. ``user`` issues on MEM_RS with held's result
    before held executes, and the broadcasts check that held delivers the
    same word.
    """
    iface, _ = await setup_test(dut)
    program = {
        "first": Op("ADD", -3, 0x100),
        "held": Op("ADD", "first", 8),
        "busy": Op("ADD", -2, 4),
        "user": Op("LOAD", "held", 0, imm=0),
    }
    issues, results, port0 = await run_program(
        iface, dut, program, releases={3: 1, 2: 2}, contend=(3,)
    )
    first = single_issues(issues)
    held_cycle, held_port = first["held"]
    user_cycle, user_port = first["user"]
    assert held_port == "int0" and user_port == "mem", first
    assert user_cycle == held_cycle, first
    # Port 0 held the producer, staged but not ready, while user issued.
    sample = port0[held_cycle - 1]
    assert sample["staged"] and not sample["ready"], (first, sample)
    assert sample["tag"] == program["held"].tag, (first, sample)
    assert set(results) == computed(program)


@cocotb.test()
async def test_partial_flush_blocks_and_removes_consumers(dut: Any) -> None:
    """Nothing issues in a flush cycle, and killed consumers never issue.

    The chain a, b, c issues from cycle 3 without a flush, c on INT_RS in one
    run and a load on MEM_RS in the other. A flush in cycle 3, as b would
    issue, keeps the operations up to the flush point; a surviving b then
    waits for a's broadcast.
    """
    iface, _ = await setup_test(dut)
    for last in ("ADD", "LOAD"):
        for point in ("a", "b", "c"):
            await iface.reset_dut()
            if last == "ADD":
                program = {
                    "a": Op("ADD", -1, 1),
                    "b": Op("ADD", "a", 2),
                    "c": Op("ADD", "b", 3),
                }
            else:
                program = {
                    "a": Op("ADD", -3, 0x100),
                    "b": Op("ADD", "a", 8),
                    "c": Op("LOAD", "b", 0, imm=0),
                }
            issues, results, _ = await run_program(
                iface,
                dut,
                program,
                releases={1 if last == "ADD" else 3: 1},
                flush=(3, point),
            )
            survivors = list(program)[: list(program).index(point) + 1]
            assert issues["a"] == [(3, "int0")], (last, point, issues)
            for label in program:
                if label in survivors:
                    assert len(issues[label]) == 1, (last, point, issues)
                    if label in computed(program):
                        assert results.get(label) == evaluate(program, label), (
                            last,
                            point,
                            results,
                        )
                else:
                    assert issues[label] == [], (last, point, issues)
                    assert label not in results, (last, point, results)
            assert all(cycle != 4 for seen in issues.values() for cycle, _ in seen), (
                last,
                point,
                issues,
            )
            if "b" in survivors:
                assert issues["b"] == [(5, "int0")], (last, point, issues)
            if "c" in survivors:
                port = "int0" if last == "ADD" else "mem"
                assert issues["c"] == [(6, port)], (last, point, issues)


@cocotb.test()
async def test_fp_memory_overlap_keeps_cdb_wakeup_and_restores_early_issue(
    dut: Any,
) -> None:
    """FP activity with two resident memory rows defers lanes but retains CDB delivery."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_FP, True)
    producer = await iface.dispatch(make_int_req(rd=1))
    fp_tag = await iface.dispatch(make_fp_req(fd=2))
    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=fp_tag,
        op=OPS["FADD_D"],
        src1_ready=False,
        src1_tag=producer,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    memory_source = await iface.dispatch(make_int_req(rd=3))
    for _ in range(2):
        tag = await iface.dispatch(make_int_req(rd=4))
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS["LOAD"],
            src1_ready=False,
            src1_tag=memory_source,
            src2_ready=True,
            src3_ready=True,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
        )
        await iface.step()
        iface.clear_rs_dispatch()
    for _ in range(4):
        await iface.step()
    assert not int(dut.int_b2b_allow_q.value)

    delayed = {
        "a": Op("ADD", -1, 0x11),
        "b": Op("XOR", "a", 0xF0F0),
        "c": Op("ADDI", "b", 0, imm=0x7FF),
        "store": Op("STORE", "a", 0xCAFE, imm=0),
        "multiply": Op("MUL", "a", 3),
    }
    issues, results, _ = await run_program(iface, dut, delayed, releases={1: 1})
    first = single_issues(issues)
    assert first["b"][0] == first["a"][0] + 2
    assert first["c"][0] == first["b"][0] + 2
    for name in ("store", "multiply"):
        assert first[name][0] >= first["a"][0] + 2
    assert set(results) == computed(delayed)
    assert not int(dut.int_b2b_allow_q.value)

    iface.drive_fu_complete(FU_DIV, producer, value=0x3FF0_0000_0000_0000)
    await iface.step()
    iface.clear_all_fu_completes()
    saw_pipeline = False
    saw_empty_station_with_active_pipeline = False
    quiet_cycles = 0
    for _ in range(40):
        await Timer(1, unit="ps")
        idle_before_edge = bool(dut.fp_all_idle.value)
        await iface.step()
        quiet_cycles = quiet_cycles + 1 if idle_before_edge else 0
        assert bool(dut.int_b2b_allow_q.value) == (quiet_cycles >= 16), quiet_cycles
        active = bool(dut.fp_pipe_active.value)
        saw_pipeline |= active
        if active and bool(dut.o_fp_rs_empty.value):
            saw_empty_station_with_active_pipeline = True
            assert not int(dut.int_b2b_allow_q.value)
    assert saw_pipeline and saw_empty_station_with_active_pipeline
    assert int(dut.int_b2b_allow_q.value)
    cocotb.log.info("Verified 16 idle cycles before early wakeup resumes")

    resumed = {
        "a": Op("ADD", -1, 0x11),
        "b": Op("XOR", "a", 0xF0F0),
        "c": Op("ADDI", "b", 0, imm=0x7FF),
    }
    issues, results, _ = await run_program(iface, dut, resumed, releases={1: 1})
    first = single_issues(issues)
    start = first["a"][0]
    for offset, label in enumerate(resumed):
        assert first[label] == (start + offset, "int0")
    assert set(results) == computed(resumed)


@cocotb.test()
async def test_fp_guard_reopens_below_two_memory_rows(dut: Any) -> None:
    """FP stays queued through zero, one, two and one resident memory rows."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    producer = await iface.dispatch(make_int_req(rd=1))
    fp_tag = await iface.dispatch(make_fp_req(fd=2))
    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=fp_tag,
        op=OPS["FADD_D"],
        src1_ready=False,
        src1_tag=producer,
        src2_ready=True,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    for _ in range(20):
        await iface.step()
        assert not bool(dut.o_fp_rs_empty.value)
        assert bool(dut.int_b2b_allow_q.value)

    memory_tags = []
    for count in (1, 2):
        tag = await iface.dispatch(make_int_req(rd=3 + count))
        memory_tags.append(tag)
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS["LOAD"],
            src1_ready=False,
            src1_tag=producer,
            src2_ready=True,
            src3_ready=True,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
        )
        await iface.step()
        iface.clear_rs_dispatch()
        for _ in range(20):
            await iface.step()
            assert iface.rs_count_for(RS_MEM) == count
            assert bool(dut.int_b2b_allow_q.value) == (count < 2)

    iface.drive_flush_en(memory_tags[0])
    await iface.step()
    iface.clear_flush_en()
    assert iface.rs_count_for(RS_MEM) == 1
    for quiet_cycles in range(1, 18):
        await iface.step()
        assert not bool(dut.o_fp_rs_empty.value)
        assert iface.rs_count_for(RS_MEM) == 1
        assert bool(dut.int_b2b_allow_q.value) == (quiet_cycles >= 16)


@cocotb.test()
@cocotb.parametrize(renew=(15, 16, 17))
async def test_live_integer_wake_at_fp_guard_reopen(dut: Any, renew: int) -> None:
    """Restore the second MEM_RS row just before, on or after the reopening edge."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready()
    fp = await iface.dispatch(
        AllocationRequest(
            rs_type=RS_FP,
            is_fp_instruction=True,
            has_fp_flags=True,
            dest_valid=True,
            dest_rf=1,
            dest_reg=1,
        )
    )
    fsd = AllocationRequest(rs_type=RS_MEM, is_fp_store=True, is_fp_instruction=True)
    first = await iface.dispatch(fsd)
    ready = await iface.dispatch(fsd)
    mul = await iface.dispatch(
        AllocationRequest(rs_type=RS_MUL, dest_valid=True, dest_reg=1)
    )
    producer = await iface.dispatch(make_int_req(rd=2))
    consumer = await iface.dispatch(make_int_req(rd=3))
    second = await iface.dispatch(fsd)

    def store(tag: int) -> None:
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS["STORE_FP"],
            mem_size=3,
            src1_ready=True,
            src1_value=0x2000 + 8 * tag,
            src2_ready=tag == ready,
            src2_tag=fp,
            src3_ready=True,
            use_imm=True,
        )

    # The square root stays busy throughout. Only the store with independent
    # data leaves MEM_RS, starting the quiet interval with one row occupied.
    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=fp,
        op=OPS["FSQRT_D"],
        src1_ready=True,
        src1_value=0x4000_0000_0000_0000,
        src2_ready=True,
        src3_ready=True,
    )
    await iface.step()
    for tag in (first, ready):
        store(tag)
        await iface.step()
    iface.clear_rs_dispatch()
    assert iface.rs_count_for(RS_MEM) == 2
    await iface.step()
    assert iface.rs_count_for(RS_MEM) == 1 and not dut.int_b2b_allow_q.value
    assert int(dut.b2b_quiet_count_q.value) == 0

    # MUL issues on edge 8. Its six-stage result reaches the registered CDB
    # on edge 15, putting ADD on a live lane on edge 16 with XOR waiting.
    chain = {
        7: (RS_MUL, mul, "MUL", None, 3),
        8: (RS_INT, producer, "ADD", mul, 7),
        9: (RS_INT, consumer, "XOR", producer, 0x55),
    }
    product = EXTERNAL[1] * 3
    value = product + 7
    issues = []
    results = []
    for edge in range(1, 25):
        if edge in chain:
            station, tag, op, source, constant = chain[edge]
            iface.drive_rs_dispatch(
                station,
                rob_tag=tag,
                op=OPS[op],
                src1_ready=source is None,
                src1_tag=source or 0,
                src1_value=EXTERNAL[1] if source is None else 0,
                src2_ready=True,
                src2_value=constant,
                src3_ready=True,
            )
        if edge == renew:
            store(second)
        await iface.step()
        iface.clear_rs_dispatch()
        assert dut.fp_busy.value
        assert iface.rs_count_for(RS_MEM) == 1 + (edge >= renew)
        # The guard samples the resident count before the edge.
        assert bool(dut.int_b2b_allow_q.value) == (16 <= edge <= renew), edge
        if edge == 16:
            assert iface.rs_count == 1
            assert int(dut.int_b2b_lane_valid.value) & 1
            assert bool(int(dut.int_b2b_lane_admitted.value) & 1) == (renew >= 16)
        for issue in (iface.read_rs_issue(), iface.read_int_rs_issue_2()):
            if issue["valid"]:
                issues.append((edge, issue["rob_tag"]))
                if issue["rob_tag"] == consumer:
                    assert (issue["src1_value"], issue["src2_value"]) == (value, 0x55)
        for signal in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            packet = unpack_cdb_broadcast(int(signal.value))
            if packet.valid:
                assert not packet.exception
                results.append((packet.tag, packet.value))
    assert [tag for _, tag in issues] == [producer, consumer], issues
    assert issues[0][0] == 16, issues
    assert iface.rs_empty
    assert results == [(mul, product), (producer, value), (consumer, value ^ 0x55)], (
        results
    )
    dut._log.info(
        "MEM_RS renewed on edge %d, issues %s, results %s", renew, issues, results
    )


@cocotb.test()
async def test_memory_issue_keeps_index_order_under_sq_pressure(dut: Any) -> None:
    """MEM_RS stays in index order through SQ pressure, low-row reuse and a partial flush."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready(True)
    first_source = await iface.dispatch(make_int_req(rd=1))
    shared_source = await iface.dispatch(make_int_req(rd=2))
    older_stores = [
        await iface.dispatch(make_store_req(pc=0x2000 + 4 * i)) for i in range(8)
    ]
    loads = [await iface.dispatch(make_int_req(rd=4 + i)) for i in range(4)]
    younger_stores = [
        await iface.dispatch(make_store_req(pc=0x3000 + 4 * i)) for i in range(8)
    ]
    # SQ allocation occurs at MEM dispatch, separately from ROB allocation.
    # Ready stores leave the station but remain in the SQ while commit is held.
    for index, tag in enumerate(older_stores + younger_stores):
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS["STORE"],
            src1_ready=True,
            src1_value=0x4000 + 8 * index,
            src2_ready=True,
            src2_value=index,
            src3_ready=True,
            use_imm=True,
            imm=0,
            mem_size=3,
            mem_signed=False,
        )
        await iface.step()
        iface.clear_rs_dispatch()
    for _ in range(3):
        await iface.step()
    assert bool(iface.sq_full)
    assert iface.rs_count_for(RS_MEM) == 0
    # Keep loads in the LQ while checking station issue order. Fast-memory
    # requests otherwise require a response on the cycle after their launch.
    dut.i_slow_write_inflight.value = 1

    async def insert_load(index: int, source_tag: int) -> None:
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=loads[index],
            op=OPS["LOAD"],
            src1_ready=False,
            src1_tag=source_tag,
            src2_ready=True,
            src3_ready=True,
            use_imm=True,
            imm=8 * index,
            mem_size=3,
            mem_signed=False,
        )
        await iface.step()
        iface.clear_rs_dispatch()

    await insert_load(0, first_source)
    await insert_load(1, shared_source)
    await insert_load(2, shared_source)
    iface.drive_fu_complete(FU_DIV, first_source, value=0x2000)
    await iface.step()
    iface.clear_all_fu_completes()
    first = []
    for _ in range(12):
        await Timer(1, unit="ps")
        issue = iface.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            first.append(issue)
        assert not iface.read_lq_mem_request()["en"]
        await iface.step()
    assert [issue["rob_tag"] for issue in first] == [loads[0]], first
    assert first[0]["src1_value"] == 0x2000
    assert iface.rs_count_for(RS_MEM) == 2

    # Entry zero is free again, while entries one and two retain older loads.
    await insert_load(3, shared_source)
    # Remove later SQ allocations, retaining these three ready candidates.
    iface.drive_flush_en(loads[3])
    await iface.step()
    iface.clear_flush_en()
    for _ in range(3):
        await iface.step()
    assert not bool(iface.sq_full)
    assert not bool(iface.sq_empty)

    iface.drive_fu_complete(FU_DIV, shared_source, value=0x2400)
    await iface.step()
    iface.clear_all_fu_completes()
    observed = []
    for _ in range(18):
        await Timer(1, unit="ps")
        issue = iface.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            observed.append(issue)
        assert not iface.read_lq_mem_request()["en"]
        await iface.step()
    expected = [3, 1, 2]
    assert [issue["rob_tag"] for issue in observed] == [loads[i] for i in expected], (
        observed
    )
    for issue, index in zip(observed, expected, strict=True):
        assert issue["src1_value"] == 0x2400
        assert issue["imm"] == 8 * index
    assert iface.rs_count_for(RS_MEM) == 0

    iface.drive_flush_all()
    await iface.step()
    iface.clear_flush_all()
    dut.i_slow_write_inflight.value = 0
    for _ in range(3):
        await iface.step()
    assert bool(iface.sq_empty)


@cocotb.test()
async def test_wrap_recovery_wakeup(dut: Any) -> None:
    """Reuse tags 0 and 1 following an early redirect at 31.

    A surviving and a wrong-path writer to x5 broadcast together. The
    registered results reach the stations on the restore edge. Reallocate
    tag 0 on the first free edge or one later, meeting the older writer's
    commit decision or its registered RAT clear respectively.
    """
    iface, _ = await setup_test(dut)
    cases = list(product(integer_edges(64), (0, 1)))
    bins = CheckedBins("wrap recovery", cases)
    bins.rng.shuffle(cases)
    high = 0xFFFFFFFF00000000
    pc = 0xFFFF_FFFF_8000_1002  # canonical high VA, second halfword
    target = pc + 8
    for key in cases:
        fresh, gap = key
        stale = fresh ^ high
        salt = (bins.rng.getrandbits(30) + 1) << 32
        older = fresh ^ salt
        await iface.reset_dut()
        # Advance the actual tail rather than depositing a wrapped index.
        for tag in range(30):
            assert (
                await iface.dispatch(AllocationRequest(pc=tag * 4, is_fence=True))
                == tag
            )
        for _ in range(3):
            await iface.step()
        assert iface.rob_empty and iface.head_tag == 30
        iface.set_commit_hold()
        iface.set_rs_fu_ready(True)
        iface.set_int_src1(5, stale)
        iface.set_int_src2(0, fresh)
        assert await iface.dispatch(make_int_req(pc, 5)) == 30
        cp = iface.checkpoint_alloc_id
        branch = make_branch_req(pc + 4, predicted_target=pc + 256)
        assert await iface.dispatch(branch, checkpoint_save=True) == 31
        assert await iface.dispatch(make_int_req(pc + 256, 5)) == 0
        # A killed consumer would issue a different opcode on reused tag 1.
        iface.drive_rs_dispatch(
            op=OPS["ADD"],
            rob_tag=1,
            src1_ready=False,
            src1_tag=0,
            src2_ready=False,
            src2_tag=0,
            src3_ready=True,
        )
        iface.drive_branch_update(BranchUpdate(31, False, target, True))
        assert await iface.dispatch(make_int_req(pc + 260, 6)) == 1
        iface.clear_branch_update()
        iface.clear_rs_dispatch()
        before = iface.read_int_src1()
        assert before.renamed and before.tag == 0 and before.value == stale, key

        iface.drive_fu_complete(FU_DIV, 30, older)
        iface.drive_fu_complete(FU_MUL, 0, stale)
        dut.i_early_recovery_en.value = 1
        dut.i_early_recovery_tag.value = 31
        await Timer(1, unit="ps")
        assert iface.read_cdb_grant() == (1 << FU_DIV) | (1 << FU_MUL), key
        await iface.step()
        iface.clear_all_fu_completes()
        dut.i_early_recovery_en.value = 0
        iface.drive_flush_en(31)
        iface.drive_checkpoint_restore(cp)
        await Timer(1, unit="ps")
        lanes = [
            unpack_cdb_broadcast(int(signal.value))
            for signal in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified)
        ]
        assert {p.tag: p.value for p in lanes if p.valid} == {30: older, 0: stale}, key
        assert not iface.read_alloc_response()[0] and not iface.commit_valid
        assert (
            not iface.read_rs_issue()["valid"]
            and not iface.read_int_rs_issue_2()["valid"]
        )
        await iface.step()
        iface.clear_flush_en()
        iface.clear_checkpoint_restore()
        iface.set_commit_hold(False)
        await Timer(1, unit="ps")
        restored = iface.read_int_src1()
        assert restored.renamed and restored.tag == 30 and restored.value == stale, key
        assert iface.rob_count == 2 and iface.read_alloc_response()[:2] == (True, 0)
        source = await iface.read_rob_entry_value(30)
        assert source == older and iface.rob_entry_done(30), key

        retired = []
        issued = []
        broadcasts = []
        for cycle in range(16):
            if cycle == gap:
                iface.drive_alloc_request(make_int_req(target, 5))
                iface.drive_rat_rename(0, 5, 0)
                iface.drive_rs_dispatch(
                    op=OPS["XOR"],
                    rob_tag=0,
                    src1_ready=True,
                    src1_value=source,
                    src2_ready=True,
                    src2_value=salt,
                    src3_ready=True,
                )
            if cycle == gap + 1:
                iface.drive_alloc_request(make_int_req(target + 4, 6))
                iface.drive_rat_rename(0, 6, 1)
                iface.drive_rs_dispatch(
                    op=OPS["OR"],
                    rob_tag=1,
                    src1_ready=False,
                    src1_tag=0,
                    src2_ready=False,
                    src2_tag=0,
                    src3_ready=True,
                )
            await Timer(1, unit="ps")
            if cycle in (gap, gap + 1):
                assert iface.read_alloc_response()[:2] == (True, cycle - gap), key
            if cycle in (gap + 1, gap + 2):
                renamed = iface.read_int_src1()
                assert renamed.renamed and renamed.tag == 0
                assert not iface.rob_entry_done(0)
            if cycle == 1:
                assert (
                    dut.u_rat.i_commit_valid.value
                    and int(dut.u_rat.i_commit_tag.value) == 30
                )
            for issue in (iface.read_rs_issue(), iface.read_int_rs_issue_2()):
                if issue["valid"]:
                    issued.append(
                        (
                            cycle,
                            issue["rob_tag"],
                            issue["op"],
                            issue["src1_value"],
                            issue["src2_value"],
                        )
                    )
            for signal in (dut.o_cdb, dut.o_cdb_2):
                packet = unpack_cdb_broadcast(int(signal.value))
                if packet.valid:
                    assert not packet.exception
                    broadcasts.append((packet.tag, packet.value))
            for commit in (iface.read_commit(), iface.read_commit_2()):
                if commit["valid"]:
                    assert not commit["exception"]
                    if commit["tag"] == 31:
                        assert commit["is_branch"] and not commit["dest_valid"]
                        # The commit packet retains the original miss even after recovery.
                        assert commit["early_recovered"] and commit["misprediction"]
                    else:
                        assert commit["dest_valid"] and not commit["dest_rf"]
                    retired.append(
                        (
                            commit["tag"],
                            commit["pc"],
                            commit["dest_reg"],
                            commit["value"] if commit["dest_valid"] else None,
                        )
                    )
            if cycle == 0:
                assert retired == [(30, pc, 5, older)], (key, retired)
            await iface.step()
            if cycle in (gap, gap + 1):
                iface.record_allocated_tags(cycle - gap)
                iface.clear_alloc_request()
                iface.clear_rat_rename()
                iface.clear_rs_dispatch()
                if cycle == gap + 1:
                    bins.accept(key)
        assert iface.rob_empty and not iface.read_int_src1().renamed
        iface.set_int_src1(5, fresh)
        await Timer(1, unit="ps")
        assert iface.read_int_src1().value == fresh
        assert iface.read_int_src2().value == 0
        assert len(issued) == 2, (key, issued)
        first = issued[0][0]
        assert issued == [
            (first, 0, OPS["XOR"], older, salt),
            (first + 1, 1, OPS["OR"], fresh, fresh),
        ], (key, issued)
        assert broadcasts == [(0, fresh), (1, fresh)], (key, broadcasts)
        bins.check(
            key,
            retired,
            [
                (30, pc, 5, older),
                (31, pc + 4, 0, None),
                (0, target, 5, fresh),
                (1, target + 4, 6, fresh),
            ],
        )
    bins.finish()
