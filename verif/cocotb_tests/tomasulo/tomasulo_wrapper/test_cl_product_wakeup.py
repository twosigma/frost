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

"""Integer wakeup on carry-less products, a cycle ahead of the broadcast."""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    unpack_cdb_broadcast,
)

from .test_b2b_wakeup import MASK, OPS, Op, evaluate, run_program, single_issues
from .test_tomasulo_wrapper import RS_INT, RS_MUL, make_int_req, setup_test

CARRYLESS = ("CLMUL", "CLMULH", "CLMULR")
# Cycles from a carry-less multiply's issue to its consumer's.
EARLY, REGISTERED = 4, 5
A, B = 0x8000_0000_0000_0003, 0xC3A5_0F1E_2D4B_6978


@cocotb.test()
async def test_consumer_issues_on_the_granted_product(dut: Any) -> None:
    """Both sources and ports take each product a cycle early, with its value."""
    iface, _ = await setup_test(dut)
    for name in CARRYLESS:
        for swapped in (False, True):
            await iface.reset_dut()
            first = ("p", 0x33) if not swapped else (0x33, "p")
            # Every row is resident before the external result starts the chain.
            program = {
                "p": Op(name, -1, B),
                "x": Op("XOR", *first),
                "s": Op("SRL", *(("p", 9) if not swapped else (A, "p"))),
                "chain": Op("ADD", "x", 5),
            }
            issues, results, _ = await run_program(iface, dut, program, {1: 1})
            at = single_issues(issues)
            start = at["p"][0]
            context = (name, swapped, at)
            assert at["x"] == (start + EARLY, "int0"), context
            assert at["s"] == (start + EARLY, "int1"), context
            # The early consumer still feeds the next ALU operation directly.
            assert at["chain"] == (start + EARLY + 1, "int0"), context
            assert set(results) == set(program), context


@cocotb.test()
async def test_other_multiplies_wait_for_the_broadcast(dut: Any) -> None:
    """Integer multiplies wake INT_RS, and products other stations, as before."""
    iface, _ = await setup_test(dut)
    for name, latency in (("MULW", REGISTERED), ("MUL", REGISTERED + 3)):
        await iface.reset_dut()
        program = {"p": Op(name, A, B), "x": Op("XOR", "p", 0x33)}
        issues, _, _ = await run_program(iface, dut, program, {})
        at = single_issues(issues)
        assert at["x"][0] == at["p"][0] + latency, (name, at)
    await iface.reset_dut()
    program = {"p": Op("CLMUL", 3, 5), "m": Op("MUL", "p", 7)}
    issues, _, _ = await run_program(iface, dut, program, {})
    at = single_issues(issues)
    assert at["m"][0] == at["p"][0] + REGISTERED, at


@cocotb.test()
async def test_occupied_lanes_and_staged_loads_refuse_the_product(dut: Any) -> None:
    """A registered broadcast in the grant cycle leaves the ordinary wakeup."""
    iface, _ = await setup_test(dut)
    for when in range(-1, 6):
        await iface.reset_dut()
        program = {"p": Op("CLMULR", A, B), "x": Op("XOR", "p", 0x33)}
        # The DIV slot's result is granted `when` cycles after the issue, so
        # its registered broadcast is a cycle later.
        probe, _, _ = await run_program(iface, dut, dict(program), {})
        start = single_issues(probe)["p"][0]
        await iface.reset_dut()
        issues, _, _ = await run_program(iface, dut, program, {1: start + when})
        at = single_issues(issues)
        blocked = when + 1 == EARLY - 1
        assert at["p"][0] == start, (when, at)
        assert at["x"][0] == start + (REGISTERED if blocked else EARLY), (when, at)


@cocotb.test()
async def test_second_product_in_a_row_uses_its_broadcast(dut: Any) -> None:
    """The first product's broadcast holds lane 0 when the second is granted."""
    iface, _ = await setup_test(dut)
    program = {
        "p": Op("CLMUL", -1, B),
        "q": Op("CLMULH", -1, A),
        "x": Op("XOR", "p", 0x33),
        "y": Op("XOR", "q", 0x55),
    }
    issues, _, _ = await run_program(iface, dut, program, {1: 1})
    at = single_issues(issues)
    assert at["q"][0] == at["p"][0] + 1, at
    assert at["x"][0] == at["p"][0] + EARLY, at
    assert at["y"][0] == at["q"][0] + REGISTERED, at


async def product_run(
    iface: Any,
    dut: Any,
    dispatch_at: int | None = None,
    flush: tuple[int, str] | None = None,
    slot2: bool = False,
) -> tuple[list[tuple[int, int]], int, list[int]]:
    """Issue one product and observe its consumer, by cycle from the issue.

    ``dispatch_at`` dispatches the consumer in that cycle rather than before
    the product. ``flush`` gives a cycle and the flush kind. Returns the
    consumer's issues with their operand, the early packets seen and the
    consumer's broadcast values.
    """
    await iface.reset_dut()
    for station in (RS_INT, RS_MUL):
        iface.set_fu_ready(station, True)
    iface.set_commit_hold(True)
    older = await iface.dispatch(make_int_req(rd=1))
    producer = await iface.dispatch(make_int_req(rd=4))
    consumer = await iface.dispatch(make_int_req(rd=5))
    word = evaluate({"p": Op("CLMUL", A, B)}, "p")

    def drive_consumer() -> None:
        iface.drive_rs_dispatch(
            rs_type=RS_INT,
            rob_tag=consumer,
            op=OPS["ADD"],
            src1_ready=False,
            src1_tag=producer,
            src2_ready=True,
            src2_value=7,
            src3_ready=True,
        )

    if dispatch_at is None:
        drive_consumer()
        await iface.step()
    iface.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=producer,
        op=OPS["CLMUL"],
        src1_ready=True,
        src1_value=A,
        src2_ready=True,
        src2_value=B,
        src3_ready=True,
    )
    await iface.step()
    iface.clear_rs_dispatch()
    for _ in range(8):
        await Timer(1, unit="ps")
        if iface.read_rs_issue_for(RS_MUL)["valid"]:
            break
        await iface.step()
    else:
        raise AssertionError("the multiply never issued")
    issues: list[tuple[int, int]] = []
    broadcasts: list[int] = []
    early = 0
    for cycle in range(16):
        iface.clear_rs_dispatch()
        if cycle == dispatch_at:
            drive_consumer()
        if flush is not None and cycle == flush[0]:
            if flush[1] == "full":
                iface.drive_flush_all()
            else:
                iface.drive_flush_en(
                    {"producer": older, "consumer": producer}[flush[1]]
                )
        await Timer(1, unit="ps")
        early += int(dut.int_cl_injected.value)
        issue = iface.read_rs_issue()
        if issue["valid"] and issue["rob_tag"] == consumer:
            assert issue["src1_value"] == word, (cycle, flush)
            issues.append((cycle, issue["src1_value"]))
        for signal in (dut.o_cdb, dut.o_cdb_2):
            packet = unpack_cdb_broadcast(int(signal.value))
            if packet.valid and packet.tag == consumer:
                broadcasts.append(packet.value)
        await iface.step()
        iface.clear_flush_all()
        iface.clear_flush_en()
    return issues, early, broadcasts


@cocotb.test()
async def test_dispatch_beside_the_product_keeps_its_cycle(dut: Any) -> None:
    """A source dispatched in the grant cycle waits for the broadcast itself.

    It must not defer to the early lane: that would deliver the value a cycle
    later than the broadcast it can issue on.
    """
    iface, _ = await setup_test(dut)
    expected = {0: EARLY, 1: EARLY, 2: EARLY, 3: REGISTERED}
    word = evaluate({"p": Op("CLMUL", A, B)}, "p")
    for dispatch_at, issue_at in expected.items():
        issues, _, broadcasts = await product_run(iface, dut, dispatch_at)
        assert [cycle for cycle, _ in issues] == [issue_at], (dispatch_at, issues)
        assert broadcasts == [(word + 7) & MASK], (dispatch_at, broadcasts)


@cocotb.test()
async def test_flush_around_the_grant(dut: Any) -> None:
    """A killed consumer never issues; a survivor issues once with the product."""
    iface, _ = await setup_test(dut)
    word = evaluate({"p": Op("CLMUL", A, B)}, "p")
    for cycle in range(7):
        for kind in ("full", "producer", "consumer"):
            issues, early, broadcasts = await product_run(
                iface, dut, None, (cycle, kind)
            )
            context = (cycle, kind, issues, early, broadcasts)
            # The grant is in cycle 3; a flush in or before it stops the packet
            # unless only the consumer is killed.
            if cycle <= EARLY:
                assert not broadcasts, context
            if cycle < EARLY:
                assert not issues, context
            if kind != "consumer" and cycle < EARLY:
                assert early == 0, context
            assert len(issues) <= 1 and len(broadcasts) <= 1, context
            if broadcasts:
                assert broadcasts == [(word + 7) & MASK], context


@cocotb.test()
async def test_random_programs_match_the_reference(dut: Any) -> None:
    """Random dependent programs with competing completions keep every value."""
    iface, _ = await setup_test(dut)
    rng = random.Random(0xC1_0B5)
    early = 0
    names = ("ADD", "XOR", "SRL", "SLL", "MULW", "MUL", *CARRYLESS, *CARRYLESS)
    for _ in range(60):
        await iface.reset_dut()
        program: dict[str, Op] = {}
        multiplies = 0
        for index in range(8):
            name = rng.choice(names)
            if name in ("MULW", "MUL", *CARRYLESS):
                multiplies += 1
                if multiplies > 4:
                    name = "XOR"
            # Each operation waits, through its first source, for an external
            # result, so it cannot issue before the program is resident.
            waits: list[int | str] = [*program, -1, -2]
            other: list[int | str] = [*waits, rng.getrandbits(64)]
            program[f"n{index}"] = Op(name, rng.choice(waits), rng.choice(other))
        # An external result needs a free lane in its cycle, so both come before
        # the program's own results can compete.
        releases = dict(zip(rng.sample((1, 2), 2), (1, 2)))
        issues, results, _ = await run_program(iface, dut, program, releases, cycles=64)
        at = single_issues(issues)
        assert set(results) == set(program), (program, results)
        for label, op in program.items():
            if op.station != RS_INT:
                continue
            for source in (op.src1, op.src2):
                if isinstance(source, str) and program[source].name in CARRYLESS:
                    gap = at[label][0] - at[source][0]
                    assert gap >= EARLY, (label, source, at)
                    early += gap == EARLY
    assert early >= 10, early
