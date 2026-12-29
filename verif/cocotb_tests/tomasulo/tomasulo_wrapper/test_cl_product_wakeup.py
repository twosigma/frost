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

"""Integer wakeup on carry-less products, a cycle ahead of the broadcast.

Dispatch takes cpu_ooo's form: one packet per station, in two slots.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    unpack_cdb_broadcast,
)
from cocotb_tests.tomasulo.fu_shims.int_muldiv_shim_interface import (
    carryless_latency,
    mul_low_latency,
    word_multiply_latency,
)
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
)

from cocotb_tests.tomasulo.fu_shims.test_int_muldiv_shim import MUL_LATENCIES

from .dispatch_routes import drive_hold
from .test_b2b_wakeup import (
    EXTERNAL,
    MASK,
    OPS,
    Op,
    evaluate,
    run_program,
    single_issues,
)
from .test_tomasulo_wrapper import (
    FU_DIV,
    RS_INT,
    RS_MEM,
    RS_MUL,
    make_int_req,
)
from .tomasulo_interface import TomasuloInterface

CARRYLESS = ("CLMUL", "CLMULH", "CLMULR")
# Cycles from a carry-less multiply's issue to its grant, to a consumer woken by
# the grant and to one woken by the registered broadcast.
GRANT = carryless_latency()
EARLY, REGISTERED = GRANT + 1, GRANT + 2
# A consumer's issue cycle by its dispatch cycle, up to the grant.
DISPATCHED = {**dict.fromkeys(range(GRANT), EARLY), GRANT: REGISTERED}
A, B = 0x8000_0000_0000_0003, 0xC3A5_0F1E_2D4B_6978
C, D = 0x0000_0001_0000_0101, 0x9E37_79B9_7F4A_7C15
WORD = evaluate({"p": Op("CLMUL", A, B)}, "p")


class SplitDispatch(TomasuloInterface):
    """Drive slot 1 on its station's own port, as cpu_ooo does."""

    def drive_rs_dispatch(self, rs_type: int = RS_INT, **kwargs: Any) -> None:
        """Drive one packet on the port of station ``rs_type``."""
        self.drive_split_rs_dispatch(rs_type, **kwargs)

    def clear_rs_dispatch(self) -> None:
        """Clear the slot-1 ports."""
        self.clear_split_rs_dispatch()


async def split_setup(dut: Any) -> SplitDispatch:
    """Start the clock and reset the wrapper."""
    Clock(dut.i_clk, 10, unit="ns").start()
    iface = SplitDispatch(dut)
    await iface.reset_dut()
    return iface


def drive_reader(iface: Any, tag: int, source: int, second: int = 7) -> None:
    """Dispatch an ADD of the result tagged ``source`` and ``second``."""
    iface.drive_rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag,
        op=OPS["ADD"],
        src1_ready=False,
        src1_tag=source,
        src2_ready=True,
        src2_value=second,
        src3_ready=True,
    )


def drive_clmul(iface: Any, tag: int, src1: int = A, src2: int = B) -> None:
    """Dispatch a CLMUL of two known values."""
    iface.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OPS["CLMUL"],
        src1_ready=True,
        src1_value=src1,
        src2_ready=True,
        src2_value=src2,
        src3_ready=True,
    )


def int_issues(iface: Any) -> list[tuple[str, dict[str, int]]]:
    """Return both INT issue ports that are valid this cycle."""
    ports = (
        ("int0", iface.read_rs_issue()),
        ("int1", iface.read_int_rs_issue_2()),
    )
    return [(name, issue) for name, issue in ports if issue["valid"]]


def broadcasts_now(dut: Any) -> list[Any]:
    """Return the CDB arbiter's broadcasts of this cycle.

    The stations' registered lanes carry them a cycle later.
    """
    packets = (
        unpack_cdb_broadcast(int(signal.value)) for signal in (dut.o_cdb, dut.o_cdb_2)
    )
    return [packet for packet in packets if packet.valid]


async def wait_for_multiply(iface: Any) -> None:
    """Return in the cycle the multiply issues."""
    for _ in range(8):
        await Timer(1, unit="ps")
        if iface.read_rs_issue_for(RS_MUL)["valid"]:
            return
        await iface.step()
    raise AssertionError("the multiply never issued")


@cocotb.test()
async def test_consumer_issues_on_the_granted_product(dut: Any) -> None:
    """Both sources and ports take each product a cycle early, with its value."""
    iface = await split_setup(dut)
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
async def test_product_feeds_both_permutation_operands(dut: Any) -> None:
    """Cross both ALU results into the next pair after an early product wake."""
    iface = await split_setup(dut)
    # Multiplication by one preserves the sixteen distinct nibbles of the
    # external value. The index bytes select across both halves and include
    # two out-of-range indices. Port 1 needs all 64 bits, even with a
    # separate six-bit shift amount.
    indices = 0x0700_08FF_0205_0601
    for product in ("CLMUL", "MUL"):
        await iface.reset_dut()
        program = {
            "p": Op(product, -1, 1),
            "data": Op("XPERM4", "p", EXTERNAL[1]),
            "indices": Op("XOR", "p", EXTERNAL[1] ^ indices),
            "nibbles": Op("XPERM4", "indices", "data"),
            "bytes": Op("XPERM8", "data", "indices"),
            "join": Op("XOR", "bytes", "nibbles"),
        }
        issues, results, _ = await run_program(iface, dut, program, {1: 1})
        at = single_issues(issues)
        first = at["p"][0] + MUL_LATENCIES[product] + 1
        assert at["data"] == (first, "int0"), (product, at)
        assert at["indices"] == (first, "int1"), (product, at)
        assert at["nibbles"] == (first + 1, "int0"), (product, at)
        assert at["bytes"] == (first + 1, "int1"), (product, at)
        assert at["join"] == (first + 2, "int0"), (product, at)
        assert set(results) == set(program), (product, results)


@cocotb.test()
async def test_integer_multiplies_wake_early_and_mul_rs_waits(dut: Any) -> None:
    """Integer multiplies wake INT_RS early, while MUL_RS consumers wait."""
    iface = await split_setup(dut)
    for name, early_latency in (
        ("MULW", word_multiply_latency() + 1),
        ("MUL", mul_low_latency() + 1),
        *((name, MUL_LATENCIES[name] + 1) for name in ("MULH", "MULHSU", "MULHU")),
    ):
        await iface.reset_dut()
        program = {"p": Op(name, A, B), "x": Op("XOR", "p", 0x33)}
        issues, results, _ = await run_program(iface, dut, program, {})
        at = single_issues(issues)
        assert at["x"][0] == at["p"][0] + early_latency, (name, at)
        assert set(results) == set(program), (name, results)
    await iface.reset_dut()
    program = {"p": Op("CLMUL", 3, 5), "m": Op("MUL", "p", 7)}
    issues, _, _ = await run_program(iface, dut, program, {})
    at = single_issues(issues)
    assert at["m"][0] == at["p"][0] + REGISTERED, at


@cocotb.test()
async def test_occupied_lanes_refuse_the_product(dut: Any) -> None:
    """An idle lane 1 accepts early wakeup while lane 0 is busy; two busy lanes refuse it."""
    iface = await split_setup(dut)
    for name, grant_lat in (
        ("CLMULR", GRANT),
        ("MULW", word_multiply_latency()),
        ("MUL", mul_low_latency()),
    ):
        early_lat, reg_lat = grant_lat + 1, grant_lat + 2
        for when in range(-1, grant_lat + 2):
            await iface.reset_dut()
            program = {"p": Op(name, A, B), "x": Op("XOR", "p", 0x33)}
            probe, _, _ = await run_program(iface, dut, dict(program), {})
            start = single_issues(probe)["p"][0]
            # Single broadcast on lane 0 only: lane 1 remains idle, so early
            # multiply wakeup still fires even when when + 1 == grant_lat.
            await iface.reset_dut()
            issues, results, _ = await run_program(
                iface, dut, dict(program), {1: start + when}
            )
            at = single_issues(issues)
            assert at["p"][0] == start, (name, when, at)
            assert at["x"][0] == start + early_lat, (name, when, at)
            assert set(results) == set(program), (name, when, results)
        # Two simultaneous broadcasts at grant_lat - 1 occupy both registered
        # lanes in the grant cycle, forcing fallback to registered broadcast.
        await iface.reset_dut()
        program = {"p": Op(name, A, B), "x": Op("XOR", "p", 0x33)}
        probe, _, _ = await run_program(iface, dut, dict(program), {})
        start = single_issues(probe)["p"][0]
        await iface.reset_dut()
        issues, results, _ = await run_program(
            iface, dut, dict(program), {}, contend=(start + grant_lat - 1,)
        )
        at = single_issues(issues)
        assert at["p"][0] == start, (name, at)
        assert at["x"][0] == start + reg_lat, (name, at)
        assert set(results) == set(program), (name, results)


@cocotb.test()
async def test_second_product_in_a_row_wakes_on_idle_lane1(dut: Any) -> None:
    """Consecutive multiplies both wake early while lane 1 is free, else lane 1 blocks."""
    iface = await split_setup(dut)
    for op1, op2, grant_lat in (
        ("CLMUL", "CLMULH", GRANT),
        ("MULW", "MULW", word_multiply_latency()),
    ):
        early_lat, reg_lat = grant_lat + 1, grant_lat + 2
        await iface.reset_dut()
        program = {
            "p": Op(op1, -1, B),
            "q": Op(op2, -1, A),
            "x": Op("XOR", "p", 0x33),
            "y": Op("XOR", "q", 0x55),
        }
        issues, results, _ = await run_program(iface, dut, dict(program), {1: 1})
        at = single_issues(issues)
        assert at["q"][0] == at["p"][0] + 1, (op1, op2, at)
        assert at["x"][0] == at["p"][0] + early_lat, (op1, op2, at)
        assert at["y"][0] == at["q"][0] + early_lat, (op1, op2, at)
        assert set(results) == set(program), (op1, op2, results)

        # With a competing broadcast granted alongside p (occupying lane 1 in
        # q's grant cycle while p occupies lane 0), q falls back to REGISTERED.
        await iface.reset_dut()
        p_grant = at["p"][0] + grant_lat
        issues2, results2, _ = await run_program(
            iface, dut, dict(program), {1: 1, 2: p_grant}
        )
        at2 = single_issues(issues2)
        assert at2["q"][0] == at2["p"][0] + 1, (op1, op2, at2)
        assert at2["x"][0] == at2["p"][0] + early_lat, (op1, op2, at2)
        assert at2["y"][0] == at2["q"][0] + reg_lat, (op1, op2, at2)
        assert set(results2) == set(program), (op1, op2, results2)


async def product_run(
    iface: Any,
    dut: Any,
    dispatch_at: int | None = None,
    flush: tuple[int, str] | None = None,
    stall: tuple[str, int, int] | None = None,
) -> tuple[list[tuple[int, int]], int, list[int], list[tuple[int, str]]]:
    """Issue one product and observe its consumer, by cycle from the issue.

    ``dispatch_at`` dispatches the consumer in that cycle rather than before
    the product. ``flush`` gives a cycle and the flush kind; a ``younger``
    flush cuts behind the consumer and kills a second reader of the product.
    ``stall`` blocks issue from its first to its last cycle: ``fu`` drops the
    INT units' ready and ``hold`` raises the backend recovery hold. Returns the
    consumer's issues with their operand, the early packets seen, the
    consumer's broadcast values and what the younger reader did.
    """
    await iface.reset_dut()
    for station in (RS_INT, RS_MUL):
        iface.set_fu_ready(station, True)
    iface.set_commit_hold(True)
    older = await iface.dispatch(make_int_req(rd=1))
    producer = await iface.dispatch(make_int_req(rd=4))
    consumer = await iface.dispatch(make_int_req(rd=5))
    younger = None
    if flush is not None and flush[1] == "younger":
        younger = await iface.dispatch(make_int_req(rd=6))

    if dispatch_at is None:
        drive_reader(iface, consumer, producer)
        await iface.step()
    if younger is not None:
        drive_reader(iface, younger, producer, second=9)
        await iface.step()
    drive_clmul(iface, producer)
    await iface.step()
    iface.clear_rs_dispatch()
    await wait_for_multiply(iface)
    issues: list[tuple[int, int]] = []
    broadcasts: list[int] = []
    behind: list[tuple[int, str]] = []
    early = 0
    for cycle in range(16):
        iface.clear_rs_dispatch()
        if cycle == dispatch_at:
            drive_reader(iface, consumer, producer)
        if stall is not None:
            stalled = stall[1] <= cycle <= stall[2]
            if stall[0] == "fu":
                iface.set_fu_ready(RS_INT, not stalled)
            else:
                drive_hold(dut, int(stalled))
        if flush is not None and cycle == flush[0]:
            if flush[1] == "full":
                iface.drive_flush_all()
            else:
                iface.drive_flush_en(
                    {"producer": older, "consumer": producer, "younger": consumer}[
                        flush[1]
                    ]
                )
        await Timer(1, unit="ps")
        early += int(dut.int_cl_injected.value)
        for _, issue in int_issues(iface):
            if issue["rob_tag"] == consumer:
                assert issue["src1_value"] == WORD, (cycle, flush, stall)
                issues.append((cycle, issue["src1_value"]))
            elif issue["rob_tag"] == younger:
                behind.append((cycle, "issue"))
        for packet in broadcasts_now(dut):
            if packet.tag == consumer:
                broadcasts.append(packet.value)
            elif packet.tag == younger:
                behind.append((cycle, "broadcast"))
        await iface.step()
        iface.clear_flush_all()
        iface.clear_flush_en()
    return issues, early, broadcasts, behind


@cocotb.test()
async def test_dispatch_beside_the_product_keeps_its_cycle(dut: Any) -> None:
    """A source dispatched in the grant cycle waits for the broadcast itself.

    It must not defer to the early lane: that would deliver the value a cycle
    later than the broadcast it can issue on.
    """
    iface = await split_setup(dut)
    for dispatch_at, issue_at in DISPATCHED.items():
        issues, _, broadcasts, _ = await product_run(iface, dut, dispatch_at)
        assert [cycle for cycle, _ in issues] == [issue_at], (dispatch_at, issues)
        assert broadcasts == [(WORD + 7) & MASK], (dispatch_at, broadcasts)


@cocotb.test()
async def test_flush_around_the_grant(dut: Any) -> None:
    """A killed consumer never issues; a survivor issues once with the product."""
    iface = await split_setup(dut)
    for cycle in range(7):
        for kind in ("full", "producer", "consumer"):
            issues, early, broadcasts, _ = await product_run(
                iface, dut, None, (cycle, kind)
            )
            context = (cycle, kind, issues, early, broadcasts)
            # A flush in the grant cycle drops the product as it is offered,
            # and its consumer with it. An earlier one leaves nothing to offer.
            assert early == int(kind == "consumer" or cycle >= GRANT), context
            if cycle <= EARLY:
                assert not broadcasts, context
            if cycle < EARLY:
                assert not issues, context
            assert len(issues) <= 1 and len(broadcasts) <= 1, context
            if broadcasts:
                assert broadcasts == [(WORD + 7) & MASK], context


@cocotb.test()
async def test_flush_behind_the_consumer_keeps_the_pair(dut: Any) -> None:
    """A cut behind the consumer keeps it and its producer: one result."""
    iface = await split_setup(dut)
    for cycle in range(7):
        issues, early, broadcasts, behind = await product_run(
            iface, dut, None, (cycle, "younger")
        )
        context = (cycle, issues, early, broadcasts, behind)
        # INT_RS selects nothing in the cut's own cycle. The consumer keeps a
        # product offered then and issues a cycle later.
        issue_at = REGISTERED if cycle == GRANT else EARLY
        assert [at for at, _ in issues] == [issue_at], context
        assert broadcasts == [(WORD + 7) & MASK], context
        assert early == 1, context
        if cycle <= EARLY:
            assert not [seen for seen in behind if seen[1] == "broadcast"], context
        if cycle < EARLY:
            assert not behind, context


@cocotb.test()
async def test_stalled_consumer_keeps_the_product(dut: Any) -> None:
    """A consumer that cannot issue keeps the value and issues once.

    The early packet is offered with the INT units busy and under a backend
    recovery hold alike, and the resident row stores it. The consumer issues as
    soon as the stall ends.
    """
    iface = await split_setup(dut)
    for kind, first, last in (
        ("fu", 1, 8),
        ("fu", GRANT, GRANT),
        ("fu", GRANT, GRANT + 3),
        ("fu", EARLY, EARLY),
        ("hold", 1, 8),
        ("hold", GRANT, GRANT),
        ("hold", GRANT, GRANT + 3),
        ("hold", EARLY, EARLY),
        ("hold", EARLY, EARLY + 3),
    ):
        issues, early, broadcasts, _ = await product_run(
            iface, dut, stall=(kind, first, last)
        )
        context = (kind, first, last, issues, early, broadcasts)
        # A stall in the grant cycle also delays the station's selection.
        issue_at = last + (2 if first <= GRANT else 1)
        assert [at for at, _ in issues] == [issue_at], context
        assert broadcasts == [(WORD + 7) & MASK], context
        assert early == 1, context


@cocotb.test()
async def test_product_behind_a_dropped_one_is_early(dut: Any) -> None:
    """A dropped product leaves lane 0 idle, so the next one is early as well.

    The younger product issues first. A cut between the two in its grant cycle
    drops it with its reader, and the older one is granted a cycle later.
    """
    iface = await split_setup(dut)
    for station in (RS_INT, RS_MUL):
        iface.set_fu_ready(station, True)
    iface.set_commit_hold(True)
    older = await iface.dispatch(make_int_req(rd=4))
    survivor = await iface.dispatch(make_int_req(rd=5))
    younger = await iface.dispatch(make_int_req(rd=6))
    killed = await iface.dispatch(make_int_req(rd=7))
    for reader, source in ((survivor, older), (killed, younger)):
        drive_reader(iface, reader, source)
        await iface.step()
    drive_clmul(iface, younger, C, D)
    await iface.step()
    drive_clmul(iface, older)
    issued: dict[int, int] = {}
    issues: list[tuple[int, int, int]] = []
    broadcasts: list[tuple[int, int]] = []
    early: list[int] = []
    for cycle in range(20):
        if younger in issued and cycle == issued[younger] + GRANT:
            iface.drive_flush_en(survivor)
        await Timer(1, unit="ps")
        multiply = iface.read_rs_issue_for(RS_MUL)
        if multiply["valid"]:
            issued[multiply["rob_tag"]] = cycle
        if int(dut.int_cl_injected.value):
            early.append(cycle)
        issues += [
            (cycle, issue["rob_tag"], issue["src1_value"])
            for _, issue in int_issues(iface)
        ]
        broadcasts += [(packet.tag, packet.value) for packet in broadcasts_now(dut)]
        await iface.step()
        iface.clear_rs_dispatch()
        iface.clear_flush_en()
    context = (issued, early, issues, broadcasts)
    assert issued[older] == issued[younger] + 1, context
    grant = issued[younger] + GRANT
    assert early == [grant, grant + 1], context
    assert issues == [(grant + 2, survivor, WORD)], context
    assert broadcasts == [(older, WORD), (survivor, (WORD + 7) & MASK)], context


def drive_load(iface: Any, tag: int, address: int) -> None:
    """Dispatch a doubleword load of ``address``."""
    iface.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OPS["LOAD"],
        mem_size=3,
        mem_signed=False,
        src1_ready=True,
        src1_value=address,
        src2_ready=True,
        src3_ready=True,
        use_imm=True,
        imm=0,
    )


class Memory:
    """Answer each load queue request the cycle after it is made."""

    def __init__(self, iface: Any, data: dict[int, int]) -> None:
        """Serve the words of ``data``."""
        self.iface = iface
        self.data = data
        self.pending: int | None = None

    async def settle(self) -> None:
        """Drive this cycle's response, settle and take this cycle's request."""
        self.iface.clear_lq_mem_response()
        if self.pending is not None:
            self.iface.drive_lq_mem_response(self.data[self.pending], dword=True)
            self.pending = None
        await Timer(1, unit="ps")
        # A request is a one-cycle pulse, possibly beside the previous response.
        request = self.iface.read_lq_mem_request()
        if request["en"]:
            self.pending = request["addr"]


@cocotb.test()
async def test_loads_around_the_grant_keep_the_lane(dut: Any) -> None:
    """A load staged, being taken or broadcasting keeps lane 1.

    Three loads are dispatched in consecutive cycles at every offset around
    the product, from memory and again from the load queue's cache, where
    their results are staged back to back. The product is offered exactly
    when no load was staged or taken a cycle before and both lanes are idle,
    and every value arrives once.
    """
    iface = await split_setup(dut)
    addresses = (0x2000, 0x2008, 0x2010)
    data = {address: 0x1234_5678_0000_0000 | address for address in addresses}
    refused = taken_early = refills = 0
    for offset, warm in [(o, w) for w in (False, True) for o in range(-8, 4)]:
        await iface.reset_dut()
        for station in (RS_INT, RS_MUL, RS_MEM):
            iface.set_fu_ready(station, True)
        iface.set_commit_hold(True)
        await iface.dispatch(make_int_req(rd=1))
        memory = Memory(iface, data)
        if warm:
            for index, address in enumerate(addresses):
                tag = await iface.dispatch(make_int_req(rd=2 + index))
                drive_load(iface, tag, address)
                await iface.step()
                iface.clear_rs_dispatch()
                for _ in range(12):
                    await memory.settle()
                    await iface.step()
        producer = await iface.dispatch(make_int_req(rd=8))
        consumer = await iface.dispatch(make_int_req(rd=9))
        loads = {
            await iface.dispatch(make_int_req(rd=10 + i)): address
            for i, address in enumerate(addresses)
        }
        drive_reader(iface, consumer, producer)
        await iface.step()
        iface.clear_rs_dispatch()

        # One station takes a packet each cycle: the multiply in cycle 8, the
        # loads in the free cycles from 8 + offset.
        free = [c for c in range(8 + offset, 24) if c != 8]
        schedule = dict(zip(free, loads))
        multiply = None
        issues: list[int] = []
        seen: dict[int, list[int]] = {tag: [] for tag in (consumer, *loads)}
        history: list[tuple[int, int, int, int]] = []
        for cycle in range(48):
            iface.clear_rs_dispatch()
            if cycle == 8:
                drive_clmul(iface, producer)
            elif cycle in schedule:
                drive_load(iface, schedule[cycle], loads[schedule[cycle]])
            await memory.settle()
            if multiply is None and iface.read_rs_issue_for(RS_MUL)["valid"]:
                multiply = cycle
            for _, issue in int_issues(iface):
                if issue["rob_tag"] == consumer:
                    assert issue["src1_value"] == WORD, (offset, warm, cycle)
                    issues.append(cycle)
            packets = broadcasts_now(dut)
            for packet in packets:
                if packet.tag in seen:
                    seen[packet.tag].append(packet.value)
            history.append(
                (
                    int(dut.lq_fu_complete_staged.value),
                    int(dut.lq_fu_complete_tag_fire.value),
                    len(packets),
                    int(dut.int_cl_injected.value),
                )
            )
            await iface.step()

        assert multiply is not None, (offset, warm)
        grant = multiply + GRANT
        staged_before, fired_before, broadcast_before, _ = history[grant - 1]
        injected = history[grant][3]
        busy = bool(staged_before or fired_before or broadcast_before >= 2)
        context = (offset, warm, multiply, issues, history[grant - 1 : grant + 1])
        assert injected == int(not busy), context
        assert sum(entry[3] for entry in history) == injected, context
        assert issues == [multiply + (REGISTERED if busy else EARLY)], context
        assert seen[consumer] == [(WORD + 7) & MASK], context
        for tag, address in loads.items():
            assert seen[tag] == [data[address]], context
        refused += bool(staged_before or fired_before)
        taken_early += not busy
        refills += any(a[1] and b[1] for a, b in zip(history, history[1:]))
    assert refused and taken_early and refills, (refused, taken_early, refills)


@cocotb.test()
async def test_pair_dispatched_beside_the_product(dut: Any) -> None:
    """Slot 2 reads slot 1's result, not the product both slots arrive beside.

    Slot 1 reads the product and writes over its register, and slot 2 reads
    that register and the product.
    """
    iface = await split_setup(dut)
    first_value = (WORD + 7) & MASK
    for dispatch_at, issue_at in DISPATCHED.items():
        await iface.reset_dut()
        for station in (RS_INT, RS_MUL):
            iface.set_fu_ready(station, True)
        iface.set_commit_hold(True)
        await iface.dispatch(make_int_req(rd=1))
        producer = await iface.dispatch(make_int_req(rd=4))
        first = await iface.dispatch(make_int_req(rd=4))
        second = await iface.dispatch(make_int_req(rd=5))
        drive_clmul(iface, producer)
        await iface.step()
        iface.clear_rs_dispatch()
        await wait_for_multiply(iface)
        issues: dict[int, list[tuple[int, int, int]]] = {first: [], second: []}
        results: dict[int, list[int]] = {first: [], second: []}
        for cycle in range(16):
            iface.clear_rs_dispatch()
            iface.clear_split_rs_dispatch_2()
            if cycle == dispatch_at:
                drive_reader(iface, first, producer)
                iface.drive_split_rs_dispatch_2(
                    RS_INT,
                    rob_tag=second,
                    op=OPS["XOR"],
                    src1_ready=False,
                    src1_tag=first,
                    src2_ready=False,
                    src2_tag=producer,
                    src3_ready=True,
                )
            await Timer(1, unit="ps")
            for _, issue in int_issues(iface):
                if issue["rob_tag"] in issues:
                    issues[issue["rob_tag"]].append(
                        (cycle, issue["src1_value"], issue["src2_value"])
                    )
            for packet in broadcasts_now(dut):
                if packet.tag in results:
                    results[packet.tag].append(packet.value)
            await iface.step()
        context = (dispatch_at, issues, results)
        assert issues[first] == [(issue_at, WORD, 7)], context
        assert issues[second] == [(issue_at + 1, first_value, WORD)], context
        assert results[first] == [first_value], context
        assert results[second] == [first_value ^ WORD], context


async def advance_tags(iface: Any, count: int) -> None:
    """Allocate, complete and retire ``count`` instructions."""
    iface.set_commit_hold(False)
    for index in range(count):
        tag = await iface.dispatch(make_int_req(rd=1))
        iface.drive_fu_complete(FU_DIV, tag, value=index)
        await iface.step()
        iface.clear_all_fu_completes()
        for _ in range(4):
            await iface.step()
    assert iface.rob_empty
    iface.set_commit_hold(True)


@cocotb.test()
async def test_unread_and_read_products_across_the_tag_wrap(dut: Any) -> None:
    """A product of x0 takes the last tag and the next product the first one.

    The reader of the second product never takes the first one's value, whether
    the two are granted back to back or apart.
    """
    iface = await split_setup(dut)
    word = evaluate({"p": Op("CLMUL", C, D)}, "p")
    for gap, latency in ((0, EARLY), (1, EARLY), (3, EARLY)):
        await iface.reset_dut()
        for station in (RS_INT, RS_MUL):
            iface.set_fu_ready(station, True)
        await advance_tags(iface, 30)
        await iface.dispatch(make_int_req(rd=1))
        unread = await iface.dispatch(
            AllocationRequest(pc=0x1000, dest_reg=0, dest_valid=False)
        )
        producer = await iface.dispatch(make_int_req(rd=4))
        consumer = await iface.dispatch(make_int_req(rd=5))
        assert (unread, producer, consumer) == (31, 0, 1)
        drive_reader(iface, consumer, producer)
        await iface.step()
        schedule = {0: (unread, A, B), 1 + gap: (producer, C, D)}
        issued: dict[int, int] = {}
        issues: list[tuple[int, int]] = []
        results: list[int] = []
        for cycle in range(20):
            iface.clear_rs_dispatch()
            if cycle in schedule:
                drive_clmul(iface, *schedule[cycle])
            await Timer(1, unit="ps")
            multiply = iface.read_rs_issue_for(RS_MUL)
            if multiply["valid"]:
                issued[multiply["rob_tag"]] = cycle
            for _, issue in int_issues(iface):
                if issue["rob_tag"] == consumer:
                    issues.append((cycle, issue["src1_value"]))
            results += [p.value for p in broadcasts_now(dut) if p.tag == consumer]
            await iface.step()
        context = (gap, issued, issues, results)
        assert issues == [(issued[producer] + latency, word)], context
        assert results == [(word + 7) & MASK], context


@cocotb.test()
async def test_tags_reused_after_a_cut_take_the_new_product(dut: Any) -> None:
    """A product killed in flight never reaches the next owner of its tag."""
    iface = await split_setup(dut)
    word = evaluate({"p": Op("CLMUL", C, D)}, "p")
    for cut in range(6):
        await iface.reset_dut()
        for station in (RS_INT, RS_MUL):
            iface.set_fu_ready(station, True)
        iface.set_commit_hold(True)
        older = await iface.dispatch(make_int_req(rd=1))
        killed = await iface.dispatch(make_int_req(rd=4))
        drive_clmul(iface, killed)
        await iface.step()
        iface.clear_rs_dispatch()
        await wait_for_multiply(iface)
        for _ in range(cut):
            await iface.step()
        iface.drive_flush_en(older)
        await iface.step()
        iface.clear_flush_en()
        await Timer(1, unit="ps")
        producer = await iface.dispatch(make_int_req(rd=4))
        consumer = await iface.dispatch(make_int_req(rd=5))
        assert producer == killed, cut
        drive_reader(iface, consumer, producer)
        await iface.step()
        multiply = None
        issues: list[tuple[int, int]] = []
        results: list[int] = []
        for cycle in range(20):
            iface.clear_rs_dispatch()
            if cycle == 0:
                drive_clmul(iface, producer, C, D)
            await Timer(1, unit="ps")
            if multiply is None and iface.read_rs_issue_for(RS_MUL)["valid"]:
                multiply = cycle
            for _, issue in int_issues(iface):
                if issue["rob_tag"] == consumer:
                    issues.append((cycle, issue["src1_value"]))
            results += [p.value for p in broadcasts_now(dut) if p.tag == consumer]
            await iface.step()
        context = (cut, multiply, issues, results)
        assert multiply is not None, context
        assert len(issues) == 1 and issues[0][1] == word, context
        assert issues[0][0] - multiply in (EARLY, REGISTERED), context
        assert results == [(word + 7) & MASK], context


@cocotb.test()
async def test_random_programs_match_the_reference(dut: Any) -> None:
    """Random dependent programs with competing completions keep every value."""
    iface = await split_setup(dut)
    rng = random.Random(0xC1_0B5)
    early_cl = 0
    early_int_mul = 0
    mul_early_gap = {
        **dict.fromkeys(CARRYLESS, EARLY),
        "MULW": word_multiply_latency() + 1,
        "MUL": mul_low_latency() + 1,
    }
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
                if isinstance(source, str) and program[source].name in mul_early_gap:
                    src_name = program[source].name
                    min_gap = mul_early_gap[src_name]
                    gap = at[label][0] - at[source][0]
                    assert gap >= min_gap, (label, source, src_name, at)
                    if gap == min_gap:
                        if src_name in CARRYLESS:
                            early_cl += 1
                        else:
                            early_int_mul += 1
    assert early_cl >= 10 and early_int_mul >= 5, (early_cl, early_int_mul)
