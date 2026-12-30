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
activity changes the availability of the early lanes. The squashed-producer
test follows one FP store from a partial flush through tag and row reuse,
younger loads, a stalled port and commit to its memory write. The wrap test
tracks full-width operands and writes through checkpoint restore and tag reuse.
"""

import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import RVY

from cocotb_tests.directed import CheckedBins, integer_edges
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    unpack_cdb_broadcast,
)
from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import unpack_fu_complete
from cocotb_tests.tomasulo.fu_shims.int_muldiv_shim_interface import mul_low_latency
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    BranchUpdate,
)

from models import alu_model, rvy_cap_model as cap

from .test_tomasulo_wrapper import (
    FU_ALU,
    FU_ALU2,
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
    ybase,
)

OPS = _parse_instr_op_enum()
MASK = (1 << 64) - 1
# Values of the external results; a source -k names external result k.
EXTERNAL = {1: 0x0123_4567_89AB_CDEF, 2: 0x0F1E_2D3C_4B5A_6978, 3: 0x1F00}
STATION = {
    "LOAD": RS_MEM,
    "STORE": RS_MEM,
    "YTAGR": RS_MUL,
    "MUL": RS_MUL,
    "MULH": RS_MUL,
    "MULHSU": RS_MUL,
    "MULHU": RS_MUL,
    "MULW": RS_MUL,
    "CLMUL": RS_MUL,
    "CLMULH": RS_MUL,
    "CLMULR": RS_MUL,
}
FP_STORE = AllocationRequest(rs_type=RS_MEM, is_fp_store=True, is_fp_instruction=True)
PORTS = {RS_INT: "int0", RS_MEM: "mem", RS_MUL: "mul"}
# Bounds on the wait of a ready MEM_RS entry: every other ROB entry and every
# other row may issue first, and the port blocks at most four cycles in a row.
MEM_ROWS = 8
ROB_ENTRIES = 32
MOST_PASSES = (ROB_ENTRIES - 1) + (MEM_ROWS - 1)
PORT_PERIOD = 5
MOST_CYCLES = (MOST_PASSES + 1) * PORT_PERIOD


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


def fp_store_scope(dut: Any) -> bool:
    """Return whether FP work closes the guard only while MEM_RS holds an FP store."""
    return bool(int(dut.MEM_RS_FP_STORE_SCOPE.value))


def fp_quiet_edges(dut: Any) -> int:
    """Return how many consecutive edges without overlap reopen the guard."""
    return 4 if int(dut.MEM_RS_FP_COOLDOWN_SHORT.value) else 16


def evaluate(program: dict[str, Op], label: str) -> int:
    """Return the result of a labelled integer or multiply operation."""
    op = program[label]

    def value(source: int | str) -> int:
        if isinstance(source, str):
            return evaluate(program, source)
        return EXTERNAL[-source] if source < 0 else source

    a = value(op.src1)
    b = op.imm if op.imm is not None else value(op.src2)
    if op.name == "YTAGR":
        return int(cap.tag_of(a))
    if op.name == "YMV":
        return a
    if op.name in ("YADD", "YADDRW", "YSH2ADD"):
        base = b if op.name == "YSH2ADD" else a
        addr, meta = cap.addr_of(base), cap.meta_of(base)
        delta = (a << 2) if op.name == "YSH2ADD" else b
        target = (b if op.name == "YADDRW" else addr + delta) & MASK
        tag = (
            cap.tag_of(base)
            and not (meta >> cap.CT_BIT) & 1
            and cap.representable(addr, target, meta)
        )
        return cap.pack(target, meta, tag)
    if op.name in ("ADD", "ADDI"):
        return (a + b) & MASK
    if op.name == "XOR":
        return a ^ b
    if op.name == "SRL":
        return a >> (b & 63)
    if op.name == "SLL":
        return (a << (b & 63)) & MASK
    if op.name in ("MUL", "MULH", "MULHSU", "MULHU", "XPERM4", "XPERM8"):
        return getattr(alu_model, op.name.lower())(a, b)
    if op.name == "MULW":
        low = (a * b) & 0xFFFF_FFFF
        return (low | (MASK ^ 0xFFFF_FFFF)) if low >> 31 else low
    if op.name in ("CLMUL", "CLMULH", "CLMULR"):
        product = 0
        for bit in range(64):
            if b >> bit & 1:
                product ^= a << bit
        return product >> {"CLMUL": 0, "CLMULH": 64, "CLMULR": 63}[op.name] & MASK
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
    """Both issue ports wake from either port's producer in the next cycle.

    The producers issue together, p on port 0 and q on port 1. In the next
    cycle c takes port 0 on one producer's lane, and d (a variable SRL whose
    shift amount comes from src2 via B2B) takes port 1 on the other producer's
    lane. The crossed run swaps the producers.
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
        assert first["d"] == (cycle + 1, "int1"), (crossed, first)
        assert set(results) == computed(program)


if RVY:

    @cocotb.test()
    async def test_two_dependent_capability_chains(dut: Any) -> None:
        """Cross checked values between ALU ports and read both tags via MUL_RS."""
        iface, _ = await setup_test(dut)
        # E=0 and bounds [0x80000100, 0x80001000). Replacing the address
        # with 0x1f00 loses the tag. The other chain stays in the root.
        meta = (cap.ROOT_META & ~0x7FF_FFFF) | (1 << 26) | 0x100
        small = cap.pack(0x8000_0100, meta)
        root = cap.pack(0x8000_0000)
        for crossed in (False, True):
            await iface.reset_dut()
            keep = Op("YADD", root, -3)
            lose = Op("YADDRW", small, -3)
            program = {
                "p": lose if crossed else keep,
                "q": keep if crossed else lose,
                "c": Op("YSH2ADD", 5, "q"),
                "d": Op("YADD", "p", 0, imm=17),
                "e": Op("YMV", "d", 0),
                "f": Op("YMV", "c", 0),
                "g": Op("YTAGR", "e", 0),
                "h": Op("YTAGR", "f", 0),
            }
            issues, results, _ = await run_program(iface, dut, program, releases={3: 1})
            first = single_issues(issues)
            start = first["p"][0]
            for offset, pair in ((0, "pq"), (2, "cd"), (3, "ef")):
                for port, label in enumerate(pair):
                    assert first[label] == (start + offset, f"int{port}"), first
            assert first["g"] == (start + 4, "mul"), first
            assert first["h"] == (start + 5, "mul"), first
            assert set(results) == computed(program)
            assert cap.tag_of(results["e"]) != crossed
            assert cap.tag_of(results["f"]) == crossed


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
    for name in ("LOAD", "STORE_FP" if fp_store_scope(dut) else "LOAD"):
        tag = await iface.dispatch(
            FP_STORE if name == "STORE_FP" else make_int_req(rd=4)
        )
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS[name],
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
    reopen = fp_quiet_edges(dut)
    quiet_cycles = 0
    for _ in range(40):
        await Timer(1, unit="ps")
        idle_before_edge = bool(dut.fp_all_idle.value)
        await iface.step()
        quiet_cycles = quiet_cycles + 1 if idle_before_edge else 0
        assert bool(dut.int_b2b_allow_q.value) == (quiet_cycles >= reopen), quiet_cycles
        active = bool(dut.fp_pipe_active.value)
        saw_pipeline |= active
        if active and bool(dut.o_fp_rs_empty.value):
            saw_empty_station_with_active_pipeline = True
            assert not int(dut.int_b2b_allow_q.value)
    assert saw_pipeline and saw_empty_station_with_active_pipeline
    assert int(dut.int_b2b_allow_q.value)
    cocotb.log.info("Verified %d idle cycles before early wakeup resumes", reopen)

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

    scoped = fp_store_scope(dut)
    memory_tags = []
    for count in (1, 2):
        tag = await iface.dispatch(FP_STORE if scoped else make_int_req(rd=3 + count))
        memory_tags.append(tag)
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS["STORE_FP" if scoped else "LOAD"],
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
        assert bool(dut.int_b2b_allow_q.value) == (quiet_cycles >= fp_quiet_edges(dut))


@cocotb.test()
async def test_fp_guard_follows_memory_operation_class(dut: Any) -> None:
    """The guard follows the number and class of the resident memory operations.

    An FP operation stays queued throughout. Loads and an integer store share
    MEM_RS with an FP store that a partial flush removes with its producer,
    and with one that issues once its data arrives. Every edge compares the
    guard with the rule: closed after an edge on which FP work overlaps two
    memory operations, one of them an FP store when the scope is on, and open
    again after sixteen consecutive edges without that overlap, or four with
    the short cooldown.
    """
    iface, _ = await setup_test(dut)
    scoped = fp_store_scope(dut)
    iface.set_commit_hold(True)
    iface.set_all_fu_ready()
    waiting = await iface.dispatch(make_int_req(rd=1))
    queued = await iface.dispatch(make_fp_req(fd=2))
    loads = [await iface.dispatch(make_int_req(rd=3 + k)) for k in range(2)]
    integer_store = await iface.dispatch(make_store_req())
    data = await iface.dispatch(make_fp_req(fd=3))
    drained = await iface.dispatch(FP_STORE)
    squashed_data = await iface.dispatch(make_fp_req(fd=4))
    squashed = await iface.dispatch(FP_STORE)

    fp_stores: set[int] = set()
    issued = []
    reopen = fp_quiet_edges(dut)
    quiet = reopen
    closed_edges = 0

    async def step(count: int = 1) -> None:
        nonlocal quiet, closed_edges
        for _ in range(count):
            rows = iface.rs_count_for(RS_MEM)
            overlap = rows >= 2 and (bool(fp_stores) or not scoped)
            await iface.step()
            quiet = 0 if overlap else min(quiet + 1, reopen)
            closed_edges += overlap
            assert not bool(dut.o_fp_rs_empty.value)
            assert bool(dut.int_b2b_allow_q.value) == (quiet == reopen), (rows, quiet)
            issue = iface.read_rs_issue_for(RS_MEM)
            if issue["valid"]:
                issued.append((issue["rob_tag"], issue["src2_value"]))
                fp_stores.discard(issue["rob_tag"])

    async def enter(name: str, tag: int, source: int | None = None) -> None:
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OPS[name],
            src1_ready=source is not None,
            src1_tag=waiting,
            src1_value=0x2000,
            src2_ready=source is None,
            src2_tag=source or 0,
            src3_ready=True,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
        )
        await step()
        iface.clear_rs_dispatch()
        if name == "STORE_FP":
            fp_stores.add(tag)

    iface.drive_rs_dispatch(
        RS_FP,
        rob_tag=queued,
        op=OPS["FADD_D"],
        src1_ready=False,
        src1_tag=waiting,
        src2_ready=True,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    for tag in loads:
        await enter("LOAD", tag)
        await step(20)
    await enter("STORE", integer_store)
    await step(20)
    assert (closed_edges == 0) == scoped

    # The flush keeps the loads and the integer store. The FP store leaves
    # with the operation that would have produced its data.
    await enter("STORE_FP", squashed, source=squashed_data)
    await step(20)
    assert not int(dut.int_b2b_allow_q.value)
    iface.drive_flush_en(drained)
    await step()
    iface.clear_flush_en()
    fp_stores.clear()
    assert iface.rs_count_for(RS_MEM) == 3
    await step(20)
    assert bool(dut.int_b2b_allow_q.value) == scoped

    await enter("STORE_FP", drained, source=data)
    await step(20)
    assert not int(dut.int_b2b_allow_q.value) and not issued
    value = 0x4009_21FB_5444_2D18
    iface.drive_fu_complete(FU_DIV, data, value=value)
    await step()
    iface.clear_all_fu_completes()
    await step(30)
    assert issued == [(drained, value)]
    assert iface.rs_count_for(RS_MEM) == 3
    assert bool(dut.int_b2b_allow_q.value) == scoped


@cocotb.test()
@cocotb.parametrize(late=(-1, 0, 1))
async def test_live_integer_wake_at_fp_guard_reopen(dut: Any, late: int) -> None:
    """Restore the second MEM_RS row just before, on or after the reopening edge."""
    iface, _ = await setup_test(dut)
    reopen = fp_quiet_edges(dut)
    renew = reopen + late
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
            src1_value=ybase(0x2000 + 8 * tag),
            src2_ready=tag == ready,
            src2_tag=fp,
            src3_ready=True,
            use_imm=True,
        )

    # MUL issues mul_low_latency() + 2 edges before the reopening edge. Its
    # result reaches the registered CDB one edge before it, putting ADD on a
    # live lane on the reopening edge with XOR waiting.
    mul_dispatch = reopen - (mul_low_latency() + 3)
    chain = {
        mul_dispatch: (RS_MUL, mul, "MUL", None, 3),
        mul_dispatch + 1: (RS_INT, producer, "ADD", mul, 7),
        mul_dispatch + 2: (RS_INT, consumer, "XOR", producer, 0x55),
    }

    def enter_chain(edge: int) -> None:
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

    # Only the independent store leaves MEM_RS on edge 0. Keep the
    # square root in FP_RS for the first half of the quiet interval.
    # The shorter root then keeps the engine busy through all three
    # reopening offsets and the final eight edges of the check.
    # A short cooldown needs the chain before edge 0.
    release_fp = reopen // 2
    iface.set_fu_ready(RS_FP, False)
    iface.set_fu_ready(RS_MEM, min(chain) >= 0)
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
    for edge in range(min(0, *chain), 1):
        assert iface.rs_count_for(RS_MEM) == 2
        iface.set_fu_ready(RS_MEM, edge == 0)
        enter_chain(edge)
        await iface.step()
        iface.clear_rs_dispatch()
    assert iface.rs_count_for(RS_MEM) == 1 and not dut.int_b2b_allow_q.value
    assert int(dut.b2b_quiet_count_q.value) == 0

    product = EXTERNAL[1] * 3
    value = product + 7
    issues = []
    results = []
    for edge in range(1, reopen + 9):
        enter_chain(edge)
        iface.set_fu_ready(RS_FP, edge >= release_fp)
        if edge == renew:
            store(second)
        await iface.step()
        iface.clear_rs_dispatch()
        assert iface.rs_count_for(RS_FP) == int(edge < release_fp)
        assert bool(dut.fp_rs_issue_staged.value) == (edge == release_fp)
        assert bool(dut.fp_busy.value) == (edge > release_fp)
        assert iface.rs_count_for(RS_MEM) == 1 + (edge >= renew)
        # The guard samples the resident count before the edge.
        assert bool(dut.int_b2b_allow_q.value) == (reopen <= edge <= renew), edge
        if edge == reopen:
            assert iface.rs_count == 1
            assert int(dut.int_b2b_lane_valid.value) & 1
            assert bool(int(dut.int_b2b_lane_admitted.value) & 1) == (late >= 0)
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
    assert issues[0][0] == reopen, issues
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


def double(value: float) -> int:
    """Return the bits of a double-precision number."""
    return int.from_bytes(struct.pack(">d", value), "big")


async def allocate_and_dispatch(
    iface: Any,
    tick: Callable[[], Awaitable[None]],
    request: AllocationRequest,
    rs_type: int,
    op: str,
    **operands: Any,
) -> int:
    """Allocate and dispatch an operation on the edge that ``tick`` takes."""
    # The response follows the flush input, which may have just dropped.
    await Timer(1, unit="ps")
    ready, tag, _ = iface.read_alloc_response()
    assert ready
    iface.drive_alloc_request(request)
    if request.dest_valid:
        iface.drive_rat_rename(request.dest_rf, request.dest_reg, tag)
    iface.drive_rs_dispatch(
        rs_type, rob_tag=tag, op=OPS[op], src3_ready=True, **operands
    )
    await tick()
    iface.record_allocated_tags(tag)
    iface.clear_alloc_request()
    iface.clear_rat_rename()
    iface.clear_rs_dispatch()
    return tag


async def replace_squashed_fp_store(iface: Any, dut: Any, gap: int) -> tuple[int, bool]:
    """Squash an FP store and its producer ``gap`` cycles after the store enters.

    Follows the store that takes the same tags and row to its memory write.
    Returns how many squashed results reached the end of the FP pipeline under
    the reused tag while that store waited for its data, and whether the
    squashed store already had its own data when the flush came.
    """
    row = MEM_ROWS - 1
    load_base, store_base, pattern = 0x2000, 0x3000, 0x5A5A_1234_8765_A5A5
    station = dut.u_mem_rs
    pipe = dut.u_fp_shim.g_pipe
    last_stage = len(pipe.trk_tag) - 1
    selected: list[tuple[int, int]] = []
    accepted: list[dict[str, Any]] = []
    results: list[tuple[int, int]] = []
    retired: list[int] = []
    writes: list[tuple[int, int, int]] = []
    loads: dict[int, int] = {}
    stores = 0
    stale = 0
    # The surviving producer's tag and result, once its store holds the row.
    expected: tuple[int, int] | None = None

    def has_data() -> bool:
        woken = int(station.rs_src2_ready.value) | int(station.src2_cdb_pend.value)
        return bool(woken >> row & 1)

    async def tick() -> None:
        """Check and record one cycle, then answer its memory requests."""
        nonlocal stale
        await Timer(1, unit="ps")
        if expected is not None and expected not in results:
            assert not has_data(), (gap, results)
            stale += (
                bool(int(pipe.trk_flushed.value) >> last_stage & 1)
                and int(pipe.trk_tag[last_stage].value) == expected[0]
            )
        if station.issue_fire.value:
            index = int(station.issue_idx.value)
            selected.append((index, int(station.rs_rob_tag[index].value)))
        issue = iface.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            accepted.append(issue)
        for lane in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified):
            packet = unpack_cdb_broadcast(int(lane.value))
            if packet.valid:
                assert not packet.exception
                results.append((packet.tag, packet.value))
        for commit in (iface.read_commit(), iface.read_commit_2()):
            if commit["valid"]:
                assert not commit["exception"]
                retired.append(commit["tag"])
        write = iface.read_sq_mem_write()
        if write["en"]:
            writes.append((write["addr"], write["data"], write["byte_en"]))
        request = iface.read_lq_mem_request()
        await iface.step()
        iface.clear_sq_mem_write_done()
        if write["en"]:
            iface.drive_sq_mem_write_done()
        if request["en"]:
            iface.drive_lq_mem_response(request["addr"] ^ pattern, dword=True)

    enter = partial(allocate_and_dispatch, iface, tick)

    async def add(left: float, right: float, source: int | None = None) -> int:
        return await enter(
            make_fp_req(fd=3),
            RS_FP,
            "FADD_D",
            src1_ready=source is None,
            src1_tag=source or 0,
            src1_value=double(left),
            src2_ready=True,
            src2_value=double(right),
        )

    async def load(source: int | None = None) -> int:
        offset = 8 * len(loads)
        tag = await enter(
            make_int_req(rd=4),
            RS_MEM,
            "LOAD",
            src1_ready=source is None,
            src1_tag=source or 0,
            src1_value=0 if source is not None else ybase(load_base),
            src2_ready=True,
            use_imm=True,
            imm=offset,
            mem_size=3,
            mem_signed=False,
        )
        loads[tag] = load_base + offset
        return tag

    async def store(request: AllocationRequest, op: str, source: int) -> int:
        nonlocal stores
        offset = 8 * stores
        stores += 1
        return await enter(
            request,
            RS_MEM,
            op,
            src1_ready=True,
            src1_value=ybase(store_base),
            src2_ready=False,
            src2_tag=source,
            use_imm=True,
            imm=offset,
            mem_size=3,
            mem_signed=False,
        )

    async def complete(tag: int, value: int) -> None:
        iface.drive_fu_complete(FU_DIV, tag, value=value)
        await tick()
        iface.clear_all_fu_completes()

    # Older operations fill rows 0 to 6 and keep an FP operation queued.
    iface.set_commit_hold(True)
    iface.set_all_fu_ready(True)
    release = await iface.dispatch(make_int_req(rd=1))
    waiting = await iface.dispatch(make_int_req(rd=2))
    await add(0.0, 1.0, source=waiting)
    for _ in range(2):
        await load(release)
    older = [await store(make_store_req(), "STORE", waiting) for _ in range(row - 2)]
    assert iface.rs_count_for(RS_MEM) == row

    # With the port closed the first FP store stays in row 7, even after its
    # data arrives, until the flush removes it with its producer.
    iface.set_fu_ready(RS_MEM, False)
    squashed_data = await add(1.0, gap + 1.0)
    squashed = await store(FP_STORE, "STORE_FP", squashed_data)
    assert int(station.rs_rob_tag[row].value) == squashed
    for _ in range(gap):
        await tick()
    captured = has_data()
    assert captured == ((squashed_data, double(gap + 2.0)) in results), (gap, results)
    iface.drive_flush_en(older[-1])
    await tick()
    iface.clear_flush_en()
    assert iface.rs_count_for(RS_MEM) == row and not selected
    results.clear()
    data = await add(0.5, -gap - 4.0)
    value = double(-gap - 3.5)
    survivor = await store(FP_STORE, "STORE_FP", data)
    assert (data, survivor) == (squashed_data, squashed)
    assert int(station.rs_rob_tag[row].value) == survivor
    expected = (data, value)

    # The older loads leave rows 0 and 1 to two loads younger than the store.
    iface.set_fu_ready(RS_MEM, True)
    await complete(release, ybase(load_base))
    while iface.rs_count_for(RS_MEM) > MEM_ROWS - 2:
        await tick()
    iface.set_fu_ready(RS_MEM, False)
    younger = [await load(), await load()]
    for _ in range(40):
        if has_data():
            break
        await tick()
    assert has_data() and results.count(expected) == 1

    # One acceptance in five cycles, and a ready younger load for every row
    # that frees, until the ROB is full.
    served = len(selected)
    cycles = 0
    while (row, survivor) not in selected:
        assert not dut.int_b2b_allow_q.value
        iface.set_fu_ready(RS_MEM, cycles % PORT_PERIOD == PORT_PERIOD - 1)
        cycles += 1
        assert cycles <= MOST_CYCLES, (gap, selected)
        if iface.rob_full or iface.lq_full or iface.rs_count_for(RS_MEM) == MEM_ROWS:
            await tick()
        else:
            younger.append(await load())
    passes = selected[served:-1]
    assert iface.rob_full and len(passes) <= MOST_PASSES
    assert {index for index, _ in passes} == {0, 1}
    assert sorted(tag for _, tag in passes) == younger, (gap, passes, younger)
    assert min(younger) > survivor

    # A blocked port leaves the selected store in stage 2.
    iface.set_fu_ready(RS_MEM, False)
    for _ in range(PORT_PERIOD - 1):
        await tick()
        assert station.stage2_valid.value
        assert int(station.stage2_rob_tag.value) == survivor
    assert survivor not in [issue["rob_tag"] for issue in accepted]
    iface.set_fu_ready(RS_MEM, True)
    await tick()
    issue = accepted[-1]
    assert (issue["rob_tag"], issue["src2_value"]) == (survivor, value), (gap, issue)

    # Everything retires in order and the store writes memory once.
    word = 0x0BAD_CAFE_0000_0000 | gap
    await complete(waiting, word)
    iface.set_commit_hold(False)
    for _ in range(160):
        if iface.rob_empty and iface.sq_empty:
            break
        await tick()
    for _ in range(PORT_PERIOD):
        await tick()
    assert iface.rob_empty and iface.sq_empty and iface.lq_empty
    assert iface.rs_count_for(RS_MEM) == 0
    # Row 7 was selected once, for the surviving store, and the unit accepted
    # each memory operation once. The squashed store had the survivor's tag.
    assert [entry for entry in selected if entry[0] == row] == [(row, survivor)]
    issued = sorted(issue["rob_tag"] for issue in accepted)
    assert issued == sorted([*loads, *older, survivor]), (gap, issued)
    assert retired == list(range(ROB_ENTRIES)), (gap, retired)
    assert writes == [
        (store_base + 8 * index, word, 0xFF) for index in range(row - 2)
    ] + [(store_base + 8 * (stores - 1), value, 0xFF)], (gap, writes)
    assert [result for tag, result in results if tag == data] == [value]
    for tag, address in loads.items():
        assert results.count((tag, address ^ pattern)) == 1, (gap, tag)
    dut._log.info(
        "squash after %d cycles, data captured %d: %d stale results, "
        "%d younger loads first, %d cycles",
        gap,
        captured,
        stale,
        len(passes),
        cycles,
    )
    return stale, captured


@cocotb.test()
async def test_fp_store_reusing_squashed_tags_issues_once(dut: Any) -> None:
    """Only its own producer supplies an FP store that reuses a squashed store's tags.

    Seven older memory operations fill MEM_RS below an FP store in row 7, and
    an FP operation stays queued. A partial flush removes the store and the FP
    addition it waits for. The next addition and store take the same ROB tags,
    and the store takes row 7. The flush moves across the squashed addition's
    whole latency, from its station through the FP pipeline, the result FIFO,
    the adapter and the CDB, so its result can reach the end of the pipeline
    under a tag that the surviving addition owns. The last flushes follow its
    broadcast, so the surviving store enters a row that already had its data
    and must still wait for its own.

    Ready loads younger than the store then take every row that frees below
    it. The store must be selected within the station's bounds, stay in stage 2
    while the port is blocked, issue once with the surviving result, retire
    once and write memory once. Every other memory operation also issues once.
    """
    iface, _ = await setup_test(dut)
    stale = []
    captured = []
    for gap in range(13):
        await iface.reset_dut()
        ended, had_data = await replace_squashed_fp_store(iface, dut, gap)
        stale.append(ended)
        captured.append(had_data)
    # A flush in the first cycle removes the addition before the pipeline. The
    # next five catch it inside, so its result ends beside the waiting store.
    assert stale == [0] + [1] * 5 + [0] * 7, stale
    # The sweep reaches past the broadcast that woke the squashed store.
    assert captured == [False] * 11 + [True] * 2, captured


@cocotb.test()
@cocotb.parametrize(cooldown=(True, False))
async def test_ready_fp_store_wait_is_bounded_as_guard_reopens(
    dut: Any, cooldown: bool
) -> None:
    """Younger loads pass a ready FP store until the ROB is full, then it issues.

    Seven older loads hold the lower rows when the store enters row 7 with its
    data, and the memory port accepts one operation in five cycles. A ready
    younger load takes each row that frees. With the guard open, an integer
    addition supplies the address base to a dependent load on its issue
    edge. An FP addition then closes the guard.

    The store's bounds come from the ROB and the fixed issue order. The guard
    only delays early wakeups, so the length of its quiet interval must not
    matter to them. The second run keeps the quiet counter full, which reopens
    the guard on the first edge without overlap, and checks the same bounds.
    """
    iface, _ = await setup_test(dut)
    scoped = fp_store_scope(dut)
    row = MEM_ROWS - 1
    load_base, store_base, value = 0x2000, 0x3000, double(-2.75)
    station = dut.u_mem_rs
    reopen = fp_quiet_edges(dut)
    quiet = reopen
    selected: list[int] = []
    requests: list[int] = []
    writes: list[tuple[int, int, int]] = []
    # The producer tag for each dependent load.
    consumers: dict[int, int] = {}
    tag_bits = (ROB_ENTRIES - 1).bit_length()
    store: int | None = None
    loads = cycles = closings = early_openings = bypassed_first = 0

    async def tick() -> None:
        """Pace the port, check the guard and answer one cycle's requests."""
        nonlocal quiet, cycles, closings, early_openings, bypassed_first
        waiting = store is not None and store not in selected
        cycles += waiting
        iface.set_fu_ready(
            RS_MEM, cycles % PORT_PERIOD == 0 if waiting else store is not None
        )
        if not cooldown:
            dut.b2b_quiet_count_q.value = reopen - 1
        await Timer(1, unit="ps")
        overlap = (
            not dut.fp_all_idle.value
            and iface.rs_count_for(RS_MEM) >= 2
            and (waiting or not scoped)
        )
        if station.issue_fire.value:
            tag = int(station.rs_rob_tag[int(station.issue_idx.value)].value)
            selected.append(tag)
            producer = consumers.pop(tag, None)
            if waiting and producer is not None:
                lane0 = bool(station.issue_src1_b2b_0.value)
                lane1 = bool(station.issue_src1_b2b_1.value)
                if lane0 or lane1:
                    assert lane0 != lane1
                    tags = int(station.i_b2b_lane_tag.value)
                    lane_tag = (tags >> (tag_bits * lane1)) & (ROB_ENTRIES - 1)
                    assert lane_tag == producer, (tag, lane_tag, producer)
                    bypassed_first += 1
        write = iface.read_sq_mem_write()
        if write["en"]:
            writes.append((write["addr"], write["data"], write["byte_en"]))
        request = iface.read_lq_mem_request()
        was_open = bool(dut.int_b2b_allow_q.value)
        await iface.step()
        iface.clear_sq_mem_write_done()
        if write["en"]:
            iface.drive_sq_mem_write_done()
        if request["en"]:
            requests.append(request["addr"])
            iface.drive_lq_mem_response(request["addr"], dword=True)
        quiet = 0 if overlap else min(quiet + 1, reopen)
        is_open = bool(dut.int_b2b_allow_q.value)
        assert is_open == (quiet == reopen if cooldown else quiet > 0), (cycles, quiet)
        closings += was_open and not is_open
        early_openings += is_open and quiet < reopen

    enter = partial(allocate_and_dispatch, iface, tick)

    async def load(source: int | None = None) -> int:
        nonlocal loads
        offset = 8 * loads
        loads += 1
        return await enter(
            make_int_req(rd=4),
            RS_MEM,
            "LOAD",
            src1_ready=source is None,
            src1_tag=source or 0,
            src1_value=ybase(load_base) if source is None else 0,
            src2_ready=True,
            use_imm=True,
            imm=offset,
            mem_size=3,
            mem_signed=False,
        )

    iface.set_all_fu_ready()
    for _ in range(row):
        await load()
    store = await enter(
        FP_STORE,
        RS_MEM,
        "STORE_FP",
        src1_ready=True,
        src1_value=ybase(store_base),
        src2_ready=True,
        src2_value=value,
        use_imm=True,
        mem_size=3,
        mem_signed=False,
    )
    assert int(station.rs_rob_tag[row].value) == store

    paired = False
    while store not in selected:
        assert cycles <= MOST_CYCLES, selected
        is_open = bool(dut.int_b2b_allow_q.value)
        if iface.rob_full:
            await tick()
        elif is_open and paired:
            paired = False
            await enter(
                make_fp_req(fd=3),
                RS_FP,
                "FADD_D",
                src1_ready=True,
                src1_value=double(1.0),
                src2_ready=True,
                src2_value=double(2.0),
            )
            await tick()
        elif iface.lq_full or iface.rs_count_for(RS_MEM) == MEM_ROWS:
            await tick()
        elif is_open and iface.rob_count < ROB_ENTRIES - 1:
            # Align the dependent load with a ready edge. YADD holds
            # the lane for one extra cycle to check representability.
            if cycles % PORT_PERIOD != PORT_PERIOD - (3 + int(RVY)):
                await tick()
                continue
            paired = True
            addition = await enter(
                make_int_req(rd=5),
                RS_INT,
                "YADD" if RVY else "ADD",
                src1_ready=True,
                src1_value=ybase(load_base - row),
                src2_ready=True,
                src2_value=row,
            )
            consumers[await load(addition)] = addition
        else:
            await load()
    passes = len(selected) - 1
    dut._log.info(
        "%d loads first, %d of them selected a lane operand, in %d cycles; "
        "guard closed %d times and opened early on %d edges",
        passes,
        bypassed_first,
        cycles,
        closings,
        early_openings,
    )
    # Nothing younger retires before the store, so the ROB ends the loads.
    assert iface.rob_full
    assert cycles <= MOST_CYCLES and passes <= MOST_PASSES
    assert closings >= 3
    assert bypassed_first >= 3, f"only {bypassed_first} loads selected an early operand"
    assert bool(early_openings) != cooldown

    # The store writes memory once, and each load reads its own address once.
    for _ in range(300):
        if iface.rob_empty and iface.sq_empty:
            break
        await tick()
    assert iface.rob_empty and iface.sq_empty and iface.lq_empty
    assert len(selected) == loads + 1
    assert writes == [(store_base, value, 0xFF)]
    assert sorted(requests) == [load_base + 8 * index for index in range(loads)]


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


@cocotb.test()
async def test_decoupled_stage_admission_both_adapters_pending(dut: Any) -> None:
    """Empty stage-2 refill, pure conditional branch issue, same-cycle refill, and B2B hold.

    With both ALU result adapters pending behind MUL/MEM CDB contention:
    - Empty stage-2 slots on both ports refill without emitting a spurious issue.
    - A staged pure conditional branch (BEQ) issues on port 0 without touching
      either pending adapter and refills stage 2 with the next ready ALU op on
      the same clock edge.
    - A staged writer on port 0 holds until adapter capacity frees while port 1
      refills its empty slot and B2B wakeup supplies the held writer's consumer.
    """
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_INT, False)

    blockers = [await iface.dispatch(make_int_req(rd=2)) for _ in range(12)]
    blocker_pairs = iter(zip(blockers[0::2], blockers[1::2], strict=True))
    p0_old = await iface.dispatch(make_int_req(rd=3))
    p1_old = await iface.dispatch(make_int_req(rd=4))
    back = await iface.dispatch(make_int_req(rd=8))
    w1 = await iface.dispatch(make_int_req(rd=6))
    br_cond = await iface.dispatch(
        make_branch_req(pc=0x2000, predicted_taken=True, predicted_target=0x2040)
    )
    w0 = await iface.dispatch(make_int_req(rd=5))
    dep_w0 = await iface.dispatch(make_int_req(rd=7))

    # Insert in ROB order. Hold w1 on the multiply result at T+2 so that it
    # becomes ready alongside the dependent without displacing the branch.
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p0_old,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x1000,
        src2_ready=True,
        src2_value=0x11,
        src3_ready=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p1_old,
        op=OPS["XOR"],
        src1_ready=True,
        src1_value=0x2000,
        src2_ready=True,
        src2_value=0x22,
        src3_ready=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=back,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x5000,
        src2_ready=True,
        src2_value=0x55,
        src3_ready=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=w1,
        op=OPS["XOR"],
        src1_ready=False,
        src1_tag=blockers[6],
        src2_ready=True,
        src2_value=0x44,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    iface.set_fu_ready(RS_INT, True)
    await iface.step()

    # The first pair loses both CDB lanes. The third writer enters port 0.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0xA001)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xA002)
    await Timer(1, unit="ps")
    assert iface.read_rs_issue()["valid"] and iface.read_rs_issue()["rob_tag"] == p0_old
    assert (
        iface.read_int_rs_issue_2()["valid"]
        and iface.read_int_rs_issue_2()["rob_tag"] == p1_old
    )
    assert not (iface.read_cdb_grant() & ((1 << FU_ALU) | (1 << FU_ALU2)))
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T: port 0 spills into the available back slot behind p1_old.
    # Dispatch ready BEQ into INT_RS on the same cycle.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0xB001)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xB002)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=br_cond,
        op=OPS["BEQ"],
        src1_ready=True,
        src1_value=0x42,
        src2_ready=True,
        src2_value=0x42,
        src3_ready=True,
        imm=0x2040,
        predicted_taken=True,
        predicted_target=0x2040,
        predicted_target_ok=True,
    )
    await Timer(1, unit="ps")
    assert iface.read_rs_issue()["valid"] and iface.read_rs_issue()["rob_tag"] == back
    assert int(dut.alu2_adapter_result_pending.value)
    assert not int(dut.alu2_adapter_full.value)
    assert int(dut.alu_result_via_alu2.value)
    assert unpack_fu_complete(int(dut.alu2_adapter_in.value))["valid"]
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T+1: both adapters full, both empty stage-2 slots allow refill
    # without emitting valid issue packets or touching either pending adapter.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0xB003)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xB004)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=w0,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x3000,
        src2_ready=True,
        src2_value=0x33,
        src3_ready=True,
    )
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_full.value) == 1
    assert int(dut.int_rs_issue_staged.value) == 0
    assert int(dut.int_rs_issue_2_staged.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 1
    assert int(dut.int_rs_fu_ready_2.value) == 1
    assert not iface.read_rs_issue()["valid"]
    assert not iface.read_int_rs_issue_2()["valid"]
    assert not unpack_fu_complete(int(dut.alu_adapter_in.value))["valid"]
    assert not unpack_fu_complete(int(dut.alu2_adapter_in.value))["valid"]
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T+2: BEQ is staged on port 0 while both adapters remain pending.
    # Port 0 issues BEQ and refills w0 into stage 2 on the same clock edge.
    # Insert its consumer now so the held writer can wake it on the next cycle.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0x4000)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xB006)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=dep_w0,
        op=OPS["ADD"],
        src1_ready=False,
        src1_tag=w0,
        src2_ready=True,
        src2_value=0x7,
        src3_ready=True,
    )
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_full.value) == 1
    assert int(dut.int_rs_issue_staged.value) == 1
    assert int(dut.int_rs_issue_writes_cdb_hint.value) == 0
    assert int(dut.int_rs_issue_is_jalr.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 1
    p0 = iface.read_rs_issue()
    assert p0["valid"] and p0["rob_tag"] == br_cond
    assert p0["src1_value"] == 0x42 and p0["src2_value"] == 0x42
    assert not unpack_fu_complete(int(dut.alu_adapter_in.value))["valid"]
    assert not unpack_fu_complete(int(dut.alu2_adapter_in.value))["valid"]
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T+3: w0 refilled stage 2 on the same edge BEQ consumed. Both
    # adapters remain pending: port 0 holds writer w0 (whose B2B lane wakes
    # dep_w0 in INT_RS) while empty port 1 can take a ready writer.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0xB007)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xB008)
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_full.value) == 1
    assert int(dut.int_rs_issue_staged.value) == 1
    assert iface.read_rs_issue()["rob_tag"] == w0
    assert int(dut.int_rs_issue_writes_cdb_hint.value) == 1
    assert int(dut.int_rs_issue_2_staged.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 0
    assert int(dut.int_rs_fu_ready_2.value) == 1
    assert not iface.read_rs_issue()["valid"]
    assert not iface.read_int_rs_issue_2()["valid"]
    await iface.step()
    iface.clear_all_fu_completes()

    # Cycle T+4: w0 staged on port 0 and the second ready op staged on port 1;
    # both ports hold while both adapters remain pending.
    mul_t, mem_t = next(blocker_pairs)
    iface.drive_fu_complete(FU_MUL, mul_t, value=0xB009)
    iface.drive_fu_complete(FU_MEM, mem_t, value=0xB00A)
    await Timer(1, unit="ps")
    assert int(dut.int_rs_issue_staged.value) == 1
    assert int(dut.int_rs_issue_2_staged.value) == 1
    assert int(dut.int_rs_fu_ready.value) == 0
    assert int(dut.int_rs_fu_ready_2.value) == 0
    assert not iface.read_rs_issue()["valid"]
    assert not iface.read_int_rs_issue_2()["valid"]
    await iface.step()
    iface.clear_all_fu_completes()

    # Release contention and collect all CDB broadcasts and dependent issue.
    watched = {p0_old, p1_old, back, br_cond, w0, w1, dep_w0}
    broadcasts: dict[int, list[int]] = {tag: [] for tag in watched}
    dep_operands: list[tuple[int, int]] = []
    for _ in range(12):
        await Timer(1, unit="ps")
        for issue in (iface.read_rs_issue(), iface.read_int_rs_issue_2()):
            if issue["valid"] and issue["rob_tag"] == dep_w0:
                dep_operands.append((issue["src1_value"], issue["src2_value"]))
        for sig in (dut.o_cdb, dut.o_cdb_2):
            pkt = unpack_cdb_broadcast(int(sig.value))
            if pkt.valid and pkt.tag in watched:
                assert not pkt.exception
                broadcasts[pkt.tag].append(pkt.value)
        await iface.step()

    assert broadcasts[p0_old] == [0x1011], broadcasts
    assert broadcasts[p1_old] == [0x2022], broadcasts
    assert broadcasts[back] == [0x5055], broadcasts
    assert broadcasts[br_cond] == [], broadcasts
    assert broadcasts[w0] == [0x3033], broadcasts
    assert broadcasts[w1] == [0x4044], broadcasts
    assert broadcasts[dep_w0] == [0x303A], broadcasts
    assert dep_operands == [(0x3033, 0x7)], dep_operands


@cocotb.test()
async def test_decoupled_jalr_excluded_and_recovery_hold(dut: Any) -> None:
    """JALR stays held behind a pending ALU adapter, and recovery hold blocks refill/issue."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_INT, False)

    # Part 1: JALR refills empty stage 2 while ALU adapter is pending, then stays
    # held even though ALU2 is idle and port 1 is empty, and finally uses FU_ALU.
    blockers = [await iface.dispatch(make_int_req(rd=2)) for _ in range(4)]
    p0_old = await iface.dispatch(make_int_req(rd=3))
    jalr_tag = await iface.dispatch(
        AllocationRequest(
            pc=0x4000,
            is_branch=True,
            is_jalr=True,
            predicted_taken=True,
            predicted_target=0x8000,
            dest_valid=True,
            dest_reg=1,
        )
    )
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p0_old,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x100,
        src2_ready=True,
        src2_value=0x5,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    iface.set_fu_ready(RS_INT, True)
    await iface.step()

    # p0_old loses to MUL+MEM; dispatch ready JALR into INT_RS.
    iface.drive_fu_complete(FU_MUL, blockers[0], value=0x11)
    iface.drive_fu_complete(FU_MEM, blockers[1], value=0x22)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=jalr_tag,
        op=OPS["JALR"],
        src1_ready=True,
        src1_value=0x8000,
        src2_ready=True,
        # With RVY, dispatch supplies the whole link capability in rs2.
        src2_value=ybase(0x4004) if RVY else 0,
        src3_ready=True,
        imm=0x4004,
        predicted_taken=True,
        predicted_target=0x8000,
        predicted_target_ok=True,
        pc=0x4000,
        link_addr=0x4004,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Keep ALU adapter pending for one more cycle while empty stage 2 refills JALR.
    iface.drive_fu_complete(FU_MUL, blockers[2], value=0x33)
    iface.drive_fu_complete(FU_MEM, blockers[3], value=0x44)
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_result_pending.value) == 0
    assert int(dut.int_rs_issue_staged.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 1
    await iface.step()
    iface.clear_all_fu_completes()

    # JALR is staged on port 0 while ALU adapter holds p0_old; ALU2 and port 1 are idle.
    # JALR must remain held (no spill through ALU2).
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_result_pending.value) == 0
    assert int(dut.int_rs_issue_staged.value) == 1
    assert int(dut.int_rs_issue_2_staged.value) == 0
    assert int(dut.int_rs_issue_is_jalr.value) == 1
    assert int(dut.alu_result_via_alu2.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 0
    assert not iface.read_rs_issue()["valid"]
    assert not unpack_fu_complete(int(dut.alu2_adapter_in.value))["valid"]

    seen: list[tuple[int, int, int]] = []
    for _ in range(6):
        await Timer(1, unit="ps")
        for sig in (dut.o_cdb, dut.o_cdb_2):
            pkt = unpack_cdb_broadcast(int(sig.value))
            if pkt.valid and pkt.tag in (p0_old, jalr_tag):
                seen.append((pkt.fu_type, pkt.tag, pkt.value))
        await iface.step()
    assert seen == [(FU_ALU, p0_old, 0x105), (FU_ALU, jalr_tag, ybase(0x4004))], seen

    # Part 2: recovery hold blocks both empty-slot refill and staged pure conditional issue.
    await iface.reset_dut()
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_INT, False)
    br_hold = await iface.dispatch(
        make_branch_req(pc=0x5000, predicted_taken=True, predicted_target=0x5040)
    )
    alu_hold = await iface.dispatch(make_int_req(rd=4))
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=br_hold,
        op=OPS["BEQ"],
        src1_ready=True,
        src1_value=0x11,
        src2_ready=True,
        src2_value=0x11,
        src3_ready=True,
        imm=0x5040,
        predicted_taken=True,
        predicted_target=0x5040,
        predicted_target_ok=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=alu_hold,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x200,
        src2_ready=True,
        src2_value=0x3,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()

    # Assert recovery hold with empty stage-2 slots and i_fu_ready=1: refill must stay blocked.
    iface.set_fu_ready(RS_INT, True)
    dut.i_backend_recovery_hold.value = 1
    dut.i_station_backend_recovery_hold.value = 0xF
    await Timer(1, unit="ps")
    assert int(dut.int_rs_fu_ready.value) == 0
    assert int(dut.int_rs_fu_ready_2.value) == 0
    assert not iface.read_rs_issue()["valid"]
    assert not iface.read_int_rs_issue_2()["valid"]
    await iface.step()
    assert int(dut.int_rs_issue_staged.value) == 0
    assert int(dut.int_rs_issue_2_staged.value) == 0

    # Release recovery hold for one edge so BEQ enters stage 2 and ADD enters stage 2b.
    dut.i_backend_recovery_hold.value = 0
    dut.i_station_backend_recovery_hold.value = 0
    await iface.step()
    assert int(dut.int_rs_issue_staged.value) == 1
    assert int(dut.int_rs_issue_2_staged.value) == 1

    # Re-assert recovery hold while pure conditional BEQ is staged: both ports must hold.
    dut.i_backend_recovery_hold.value = 1
    dut.i_station_backend_recovery_hold.value = 0xF
    await Timer(1, unit="ps")
    assert int(dut.int_rs_issue_writes_cdb_hint.value) == 0
    assert int(dut.int_rs_fu_ready.value) == 0
    assert int(dut.int_rs_fu_ready_2.value) == 0
    assert not iface.read_rs_issue()["valid"]
    assert not iface.read_int_rs_issue_2()["valid"]
    await iface.step()
    assert int(dut.int_rs_issue_staged.value) == 1
    assert int(dut.int_rs_issue_2_staged.value) == 1

    # Drop recovery hold: BEQ and ADD issue immediately and ADD broadcasts once.
    dut.i_backend_recovery_hold.value = 0
    dut.i_station_backend_recovery_hold.value = 0
    await Timer(1, unit="ps")
    assert (
        iface.read_rs_issue()["valid"] and iface.read_rs_issue()["rob_tag"] == br_hold
    )
    assert (
        iface.read_int_rs_issue_2()["valid"]
        and iface.read_int_rs_issue_2()["rob_tag"] == alu_hold
    )
    got: list[int] = []
    for _ in range(5):
        await Timer(1, unit="ps")
        for sig in (dut.o_cdb, dut.o_cdb_2):
            pkt = unpack_cdb_broadcast(int(sig.value))
            if pkt.valid and pkt.tag == alu_hold:
                got.append(pkt.value)
        await iface.step()
    assert got == [0x203], got


@cocotb.test()
async def test_decoupled_flush_ages_across_wrap(dut: Any) -> None:
    """Partial flush across ROB tag wrap preserves older held ALU result and kills younger ones."""
    iface, _ = await setup_test(dut)
    # Advance ROB head to tag 24 so blockers (24..29), surviving ADD (30), and
    # flush branch (31) sit before the wrap while killed entries wrap to 0, 1, 2.
    for tag in range(24):
        assert (
            await iface.dispatch(AllocationRequest(pc=0x1000 + 4 * tag, is_fence=True))
            == tag
        )
    for _ in range(3):
        await iface.step()
    assert iface.rob_empty and iface.head_tag == 24

    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_INT, False)
    blockers = [await iface.dispatch(make_int_req(rd=2)) for _ in range(6)]
    assert blockers == [24, 25, 26, 27, 28, 29]
    p_surv = await iface.dispatch(make_int_req(rd=3))
    cp = iface.checkpoint_alloc_id
    br_cut = await iface.dispatch(
        make_branch_req(pc=0x5000, predicted_taken=False), checkpoint_save=True
    )
    p_kill0 = await iface.dispatch(make_int_req(rd=4))
    br_kill1 = await iface.dispatch(
        make_branch_req(pc=0x5008, predicted_taken=True, predicted_target=0x5080)
    )
    p_kill2 = await iface.dispatch(make_int_req(rd=5))
    assert (p_surv, br_cut, p_kill0, br_kill1, p_kill2) == (30, 31, 0, 1, 2)

    # Stage p_surv (30) on port 0 and p_kill0 (0) on port 1.
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p_surv,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x500,
        src2_ready=True,
        src2_value=0x5,
        src3_ready=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p_kill0,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x600,
        src2_ready=True,
        src2_value=0x6,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    iface.set_fu_ready(RS_INT, True)
    await iface.step()

    # Cycle T: p_surv (30) and p_kill0 (0) lose CDB to older blockers 24/25;
    # dispatch younger wrapped BEQ (tag 1).
    iface.drive_fu_complete(FU_MUL, blockers[0], value=0x101)
    iface.drive_fu_complete(FU_MEM, blockers[1], value=0x102)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=br_kill1,
        op=OPS["BEQ"],
        src1_ready=True,
        src1_value=0x9,
        src2_ready=True,
        src2_value=0x9,
        src3_ready=True,
        imm=0x5080,
        predicted_taken=True,
        predicted_target=0x5080,
        predicted_target_ok=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T+1: both adapters pending; br_kill1 refills empty stage 2 while
    # younger wrapped p_kill2 (tag 2) dispatches into INT_RS.
    iface.drive_fu_complete(FU_MUL, blockers[2], value=0x103)
    iface.drive_fu_complete(FU_MEM, blockers[3], value=0x104)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=p_kill2,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0x700,
        src2_ready=True,
        src2_value=0x7,
        src3_ready=True,
    )
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_result_pending.value) == 1
    await iface.step()
    iface.clear_rs_dispatch()
    iface.clear_all_fu_completes()

    # Cycle T+2: partial flush at tag 31 across the 31->0 wrap while older
    # blockers 28/29 keep both ALU adapters pending across the flush edge.
    iface.drive_fu_complete(FU_MUL, blockers[4], value=0x105)
    iface.drive_fu_complete(FU_MEM, blockers[5], value=0x106)
    iface.drive_flush_en(br_cut)
    iface.drive_checkpoint_restore(cp)
    await iface.step()
    iface.clear_flush_en()
    iface.clear_checkpoint_restore()
    iface.clear_all_fu_completes()

    # Older surviving tag 30 stays in ALU adapter; younger wrapped tag 0 (ALU2),
    # tag 1 (stage 2), and tag 2 (RS/stage 2b) are all flushed.
    await Timer(1, unit="ps")
    assert int(dut.alu_adapter_result_pending.value) == 1
    assert int(dut.alu2_adapter_result_pending.value) == 0
    assert int(dut.int_rs_issue_staged.value) == 0
    assert int(dut.int_rs_issue_2_staged.value) == 0
    assert iface.rs_count == 0

    # Surviving tag 30 broadcasts once; flushed tags 0/1/2 never broadcast.
    seen_before_reuse: dict[int, list[int]] = {t: [] for t in (30, 0, 1, 2)}
    for _ in range(5):
        await Timer(1, unit="ps")
        for sig in (dut.o_cdb, dut.o_cdb_2):
            pkt = unpack_cdb_broadcast(int(sig.value))
            if pkt.valid and pkt.tag in seen_before_reuse:
                seen_before_reuse[pkt.tag].append(pkt.value)
        await iface.step()
    assert seen_before_reuse == {30: [0x505], 0: [], 1: [], 2: []}, seen_before_reuse

    # Reallocate wrapped tags 0 and 1 and verify both execute cleanly.
    re0 = await iface.dispatch(make_int_req(pc=0x6000, rd=6))
    re1 = await iface.dispatch(make_int_req(pc=0x6004, rd=7))
    assert (re0, re1) == (0, 1)
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=re0,
        op=OPS["ADD"],
        src1_ready=True,
        src1_value=0xA00,
        src2_ready=True,
        src2_value=0xA,
        src3_ready=True,
    )
    await iface.step()
    iface.drive_rs_dispatch(
        RS_INT,
        rob_tag=re1,
        op=OPS["XOR"],
        src1_ready=True,
        src1_value=0xB00,
        src2_ready=True,
        src2_value=0xB,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    seen_after_reuse: dict[int, list[int]] = {0: [], 1: []}
    for _ in range(6):
        await Timer(1, unit="ps")
        for sig in (dut.o_cdb, dut.o_cdb_2):
            pkt = unpack_cdb_broadcast(int(sig.value))
            if pkt.valid and pkt.tag in seen_after_reuse:
                seen_after_reuse[pkt.tag].append(pkt.value)
        await iface.step()
    assert seen_after_reuse == {0: [0xA0A], 1: [0xB0B]}, seen_after_reuse
