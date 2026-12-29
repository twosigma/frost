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


"""Check the memory-order checker, the litmus tables and the solver.

The solver in ``smp/litmus`` and the checker in ``smp/order_check.py`` share no code, so
each one tests the other.  Every outcome table must match the solver, and the checker
must accept every execution that the solver allows.  It must reject the executions of
machines that leave out one ordering, and traces with a fault edited in, and name the
exact cycle or store that breaks an axiom.
"""

from __future__ import annotations

import ast
import doctest
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import slang_frontend

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))

from smp import order_check
from smp.litmus import herd, program, rvwmo, suite, trace_writer
from smp.litmus.cli import main as litmus_main
from smp.litmus.cli import table
from smp.litmus.program import Program, encode, parse, parse_instruction
from smp.litmus.rvwmo import RULES, RVWMO, Execution, Machine, executions, outcomes
from smp.litmus.suite import SUITE, Litmus, layout
from smp.litmus.trace_writer import Record
from smp.order_check import (
    EVENT_NAMES,
    Decoded,
    Event,
    Options,
    Report,
    TraceError,
    Violation,
    check,
    decode,
    read_events,
    read_rvfi,
)

ROOT = Path(__file__).resolve().parents[1]
LITMUS_README = ROOT / "verif/smp/litmus/README.md"
# RVWMO alone does not order stores as the log does and reserves only the loaded bytes.
RVWMO_ONLY = Options(visibility=False, reserve_sector=False)
MODES = (Options(), RVWMO_ONLY)
# A load from main memory behind the caches has no place in the traces.
TRACED = [
    name
    for name, test in SUITE.items()
    if all(ins.name != "ncread" for agent in test.program.agents for ins in agent)
]
X, Y = 0x8001_0000, 0x8001_0100


def block(event: Record) -> int:
    """Return the number of an event's cache block, or 0 without an address."""
    return int(str(event.get("addr", 0)), 0) // order_check.BLOCK_BYTES


class Trace:
    """The checker's inputs for one execution of a litmus test, open to edits."""

    def __init__(self, execution: Execution) -> None:
        """Record an execution."""
        self.execution = execution
        self.streams = trace_writer.rvfi_streams(execution)
        self.log = trace_writer.event_log(execution)

    def order(self, hart: int, text: str) -> int:
        """Return the RVFI order of the instruction with this text."""
        steps = self.execution.steps[hart]
        (place,) = [i for i, step in enumerate(steps) if step.ins.text == text]
        return len(self.streams[hart]) - len(steps) + place

    def retired(self, hart: int, text: str) -> Record:
        """Return the RVFI record of an instruction."""
        return self.streams[hart][self.order(hart, text)]

    def events(self, hart: int, text: str) -> list[Record]:
        """Return the L1D events of an instruction."""
        tag = self.order(hart, text)
        return [e for e in self.log if e.get("hart") == hart and e.get("tag") == tag]

    def move(self, event: Record, before: Record) -> None:
        """Let an event happen just before another one."""
        self.log.remove(event)
        self.log.insert(self.log.index(before), event)

    def crowd(self, rng: random.Random) -> None:
        """Let up to four events share a clock edge, and log those in any order.

        Events of one block keep their order.  A device's event has its own edge.
        """
        edges: list[list[Record]] = []
        for event in self.log:
            alone = event.get("src") == "dma"
            if not edges or alone or len(edges[-1]) == 4:
                edges.append([])
            edges[-1].append(event)
            if alone:
                edges.append([])
        self.log = []
        for edge in filter(None, edges):
            places = {block(event): rng.random() for event in edge}
            for event in sorted(edge, key=lambda event: places[block(event)]):
                event["t"] = edge[0]["t"]
                if "t0" in event:
                    event["t0"] = min(int(str(event["t0"])), int(str(event["t"])))
                self.log.append(event)

    def check(self, options: Options | None = None) -> Report:
        """Check the trace as it stands, its events and stores numbered in list order."""
        versions: Counter[int] = Counter()
        for number, event in enumerate(self.log):
            event["n"] = number
            if event.get("ver"):
                sector = int(str(event["addr"]), 0) // order_check.SECTOR_BYTES
                versions[sector] += 1
                event["ver"] = versions[sector]
        streams = {
            hart: read_rvfi(trace_writer.lines(records), hart)
            for hart, records in self.streams.items()
        }
        return check(streams, read_events(trace_writer.lines(self.log)), options)

    def failures(self, options: Options | None = None) -> list[tuple[str, str, str]]:
        """Return the axiom, the rule and the witness of each violation."""
        violations = self.check(options).violations
        return [(v.axiom, v.rule, self.show(v)) for v in violations]

    def failure(self, options: Options | None = None) -> tuple[str, str, str]:
        """Return the axiom, the rule and the witness of the trace's only violation."""
        (violation,) = self.failures(options)
        return violation

    def show(self, violation: Violation) -> str:
        """Return a witness with the text of each instruction."""
        shown = []
        for name, relation in violation.cycle:
            match = re.fullmatch(r"(\w+):(n?)(\d+)(.*)", name)
            if match is not None and match[1] == "dma":
                (device,) = self.execution.program.devices
                issued = self.log[int(match[3])]["t0"]
                step = self.execution.steps[device][int(str(issued)) // 10]
                name = f"D{device} {step.ins.text}"
            elif match is not None and not match[2]:
                steps = self.execution.steps[int(match[1])]
                first = len(self.streams[int(match[1])]) - len(steps)
                step = steps[int(match[3]) - first]
                name = f"P{match[1]} {step.ins.text}{match[4]}"
            shown.append(f"{name} --{relation}-->")
        return " ".join(shown)


def traces(
    test: Litmus | str, outcome: str | None = None, machine: Machine = RVWMO
) -> list[Trace]:
    """Return the traces of a test on a machine, of one outcome or of all."""
    litmus = SUITE[test] if isinstance(test, str) else test
    return [
        Trace(execution)
        for execution in executions(litmus.program, machine)
        if outcome in (None, litmus.show(execution.outcome(litmus.observed)))
    ]


def scratch(init: str, columns: list[str], condition: str) -> Litmus:
    """Return a test that is not in the suite."""
    return Litmus("scratch", "", layout("scratch", init, columns, condition), (), ())


# -- The tables, the solver and the checker against each other -----------------


@pytest.mark.parametrize("name", SUITE)
def test_table_matches_the_solver(name: str) -> None:
    """A table allows exactly what RVWMO allows and forbids every other outcome."""
    test = SUITE[name]
    solved = {test.show(outcome) for outcome in outcomes(test.program, test.observed)}
    assert solved == {test.show(outcome) for outcome in test.allowed}
    listed = {*test.allowed, *test.forbidden}
    values = [
        sorted({outcome[i] for outcome in listed}) for i in range(len(test.observed))
    ]
    assert set(itertools.product(*values)) == listed
    assert not set(test.allowed) & set(test.forbidden) and test.target in listed


@pytest.mark.parametrize("name", TRACED)
def test_allowed_executions_are_accepted(name: str) -> None:
    """The checker accepts every relaxed outcome and every way to reach it."""
    test, seen = SUITE[name], set()
    for recorded in traces(name):
        seen.add(recorded.execution.outcome(test.observed))
        reports = [recorded.check(options) for options in MODES]
        # RVFI records without tags and times leave the loads' samples unlinked.
        for record in itertools.chain(*recorded.streams.values()):
            del record["tag"], record["t"]
        reports += [recorded.check(options) for options in MODES]
        for report in reports:
            assert report.accepted, report.text()
            assert not report.counts["unattributed"], report.text()
    assert seen == set(test.allowed)


def without(*rules: int, **features: bool) -> Machine:
    """Return a machine that leaves out some rules of preserved program order."""
    return Machine(rules=RULES - set(rules), **features)


WEAKER = [
    *(without(rule) for rule in sorted(RULES - {9, 10, 12})),
    without(forwarding=False),
    without(atomicity=False),
    without(fetch_fence=False),
    without(translation_fence=False),
    without(cache_block_order=False),
    without(device_order=False),
    without(
        *RULES,
        forwarding=False,
        atomicity=False,
        fetch_fence=False,
        translation_fence=False,
        cache_block_order=False,
        device_order=False,
    ),
]


def observable(execution: Execution) -> Hashable:
    """Return what software could observe: load values, store order and branches."""
    writers, stores, control = execution.relations
    assert isinstance(writers, tuple)
    values = tuple((op, execution.accesses[op].read) for op, _ in writers)
    return values, stores, control


@pytest.mark.parametrize("name", TRACED)
def test_weaker_machines_are_judged_as_the_solver_judges_them(name: str) -> None:
    """The checker rejects an execution of a weaker machine unless RVWMO allows it."""
    test, rng = SUITE[name].program, random.Random(name)
    allowed = {observable(execution) for execution in executions(test)}
    seen = set()
    for execution in itertools.chain(*(executions(test, m) for m in WEAKER)):
        key = observable(execution)
        if key in seen:
            continue
        seen.add(key)
        recorded = Trace(execution)
        reports = [recorded.check(options) for options in MODES]
        # The order of events at one clock edge depends on the simulator.
        recorded.crowd(rng)
        reports += [recorded.check(options) for options in MODES]
        for report in reports:
            assert report.accepted == (key in allowed), report.text()


# -- Exact witnesses for each ordering that a machine can leave out ------------

COHERENCE, ORDER = "coherence", "global memory order"
# The test and its forbidden outcome, the machine that reaches it, the axiom and rule
# that this breaks, and the witness.
IGNORED: list[tuple[str, Machine, str, str, str]] = [
    # A stale read: the younger load goes first and keeps the old value.
    (
        "CoRR",
        without(2),
        COHERENCE,
        "CoRR",
        "P1 lw x7,0(x6) --fr--> P0 sw x5,0(x6) --rf--> P1 lw x5,0(x6) --po-->",
    ),
    (
        "CoWR",
        without(forwarding=False),
        COHERENCE,
        "CoWR",
        "P0 lw x7,0(x6) --fr--> P0 sw x5,0(x6) --po-->",
    ),
    (
        "CoRW",
        without(1),
        COHERENCE,
        "CoRW",
        "P0 lw x5,0(x6) --po--> P0 sw x7,0(x6) --co--> P1 sw x5,0(x6) --rf-->",
    ),
    (
        "CoRW1",
        without(1),
        COHERENCE,
        "CoRW",
        "P0 lw x5,0(x6) --po--> P0 sw x7,0(x6) --rf-->",
    ),
    (
        "CoWW",
        without(1),
        COHERENCE,
        "CoWW",
        "P0 sw x5,0(x6) --po--> P0 sw x7,0(x6) --co-->",
    ),
    # An ignored FENCE.
    (
        "MP+fence.w.w+fence.r.r",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence r,r--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "SB+fence.w.r+fence.rw.rw",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,r--> P0 lw x7,0(x8) --fr-->"
        " P1 sw x5,0(x6) --fence rw,rw--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "LB+fence.rw.rws",
        without(4),
        ORDER,
        "cycle",
        "P0 lw x5,0(x6) --fence rw,rw--> P0 sw x7,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence rw,rw--> P1 sw x7,0(x8) --rf-->",
    ),
    (
        "MP+fence.tsos",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence.tso--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence.tso--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "R+fence.rw.rws",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence rw,rw--> P0 sw x5,0(x8) --co-->"
        " P1 sw x5,0(x6) --fence rw,rw--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "S+fence.rw.rws",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence rw,rw--> P0 sw x7,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence rw,rw--> P1 sw x7,0(x8) --co-->",
    ),
    (
        "2+2W+fence.w.ws",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,w--> P0 sw x7,0(x8) --co-->"
        " P1 sw x5,0(x6) --fence w,w--> P1 sw x7,0(x8) --co-->",
    ),
    (
        "IRIW+fence.r.rs",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --rf--> P1 lw x5,0(x6) --fence r,r--> P1 lw x7,0(x8) --fr-->"
        " P2 sw x5,0(x6) --rf--> P3 lw x5,0(x6) --fence r,r--> P3 lw x7,0(x8) --fr-->",
    ),
    (
        "WRC+fence.r.w+fence.r.r",
        without(4),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --rf--> P1 lw x5,0(x6) --fence r,w--> P1 sw x7,0(x8) --rf-->"
        " P2 lw x5,0(x6) --fence r,r--> P2 lw x7,0(x8) --fr-->",
    ),
    # An ignored acquire, an ignored release, and both.
    (
        "MP+amoswap.w.rl+amoor.w.aq",
        without(5),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --rl--> P0 amoswap.w.rl x0,x5,(x8) --co-->"
        " P1 amoor.w.aq x5,x0,(x6) --aq--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "MP+amoswap.d.rl+amoor.d.aq",
        without(6),
        ORDER,
        "cycle",
        "P0 sd x5,0(x6) --rl--> P0 amoswap.d.rl x0,x5,(x8) --co-->"
        " P1 amoor.d.aq x5,x0,(x6) --aq--> P1 ld x7,0(x8) --fr-->",
    ),
    (
        "MP+amoswap.w.aqrl+amoor.w.aqrl",
        without(5, 6, 7),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --rl--> P0 amoswap.w.aqrl x0,x5,(x8) --co-->"
        " P1 amoor.w.aqrl x5,x0,(x6) --aq--> P1 lw x7,0(x8) --fr-->",
    ),
    (
        "SB+amoswap.d.aqrls",
        without(5, 7),
        ORDER,
        "cycle",
        "P0 amoswap.d.aqrl x0,x5,(x6) --aq--> P0 ld x7,0(x8) --fr-->"
        " P1 amoswap.d.aqrl x0,x5,(x6) --aq--> P1 ld x7,0(x8) --fr-->",
    ),
    (
        "SB+amoswap.w.rl-amoor.w.aqs",
        without(7),
        ORDER,
        "cycle",
        "P0 amoswap.w.rl x0,x5,(x6) --aq/rl--> P0 amoor.w.aq x7,x0,(x8) --co-->"
        " P1 amoswap.w.rl x0,x5,(x6) --aq/rl--> P1 amoor.w.aq x7,x0,(x8) --co-->",
    ),
    # Dependencies to a store.
    (
        "LB+ctrls",
        without(11),
        ORDER,
        "cycle",
        "P0 lw x5,0(x6) --ctrl--> P0 sw x7,0(x8) --rf-->"
        " P1 lw x5,0(x6) --ctrl--> P1 sw x7,0(x8) --rf-->",
    ),
    (
        "LB+fence.rw.rw+addr-po",
        without(13),
        ORDER,
        "cycle",
        "P0 lw x10,0(x8) --fence rw,rw--> P0 sd x18,0(x9) --rf-->"
        " P1 ld x11,0(x9) --addr--> P1 sw x6,0(x8) --rf-->",
    ),
    # An SC that succeeds after a peer's write.
    (
        "LRSC.w+W",
        without(atomicity=False),
        "atomicity",
        "LR/SC",
        "P0 lr.w x5,(x6) --fr--> P1 sw x9,0(x6) --co--> P0 sc.w x7,x8,(x6) --LR/SC-->",
    ),
    (
        "MP+sc.w.rl+lr.w.aq",
        without(5),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --rl--> P0 sc.w.rl x7,x5,(x8) --rf-->"
        " P1 lr.w.aq x5,(x6) --aq--> P1 lw x7,0(x8) --fr-->",
    ),
    # A reader that sees one half of a cbo.zero and misses the other.
    (
        "MP+cbo.zero-fence.w.w+fence.r.r",
        without(4),
        ORDER,
        "cycle",
        "P0 cbo.zero (x6).1 --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence r,r--> P1 lw x9,32(x8) --fr-->",
    ),
    (
        "SB+cbo.flush-fence.r.rs",
        without(cache_block_order=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --cbo--> P0 cbo.flush (x6) --cbo--> P0 lw x9,0(x6)"
        " --fence r,r--> P0 lw x7,0(x8) --fr-->"
        " P1 sw x5,0(x6) --cbo--> P1 cbo.flush (x6) --cbo--> P1 lw x9,0(x6)"
        " --fence r,r--> P1 lw x7,0(x8) --fr-->",
    ),
    # A page walk after SFENCE.VMA that misses a peer's page-table entry.
    (
        "PTE+fence.w.w+sfence.vma",
        without(translation_fence=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --sfence.vma--> P1 ptw x7,0(x8):ptw --fr-->",
    ),
    (
        "PTE.local+sfence.vma",
        without(translation_fence=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --sfence.vma--> P0 ptw x7,0(x6):ptw --fr-->",
    ),
    # A fetch after FENCE.I that misses a peer's code.
    (
        "CODE+fence.w.w+fence.i",
        without(fetch_fence=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence.i--> P1 ifetch x7,0(x8):if --fr-->",
    ),
    (
        "CODE.local+fence.i",
        without(fetch_fence=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence.i--> P0 ifetch x7,0(x6):if --fr-->",
    ),
    # Published data that arrives after its flag.
    (
        "MP+vse32-fence.w.w+fence.r.r-vle32",
        without(4),
        ORDER,
        "cycle",
        "P0 vse32.v v1,(x6).0 --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " P1 lw x5,0(x6) --fence r,r--> P1 vle32.v v2,(x8).0 --fr-->",
    ),
    (
        "DMA+fence.r.rs",
        without(device_order=False),
        ORDER,
        "cycle",
        "P1 lw x5,0(x6) --fence r,r--> P1 lw x7,0(x8) --fr-->"
        " D0 sw x5,0(x6) --DMA order--> D0 sw x5,0(x8) --rf-->",
    ),
    (
        "DMA.read+fence.w.w",
        without(device_order=False),
        ORDER,
        "cycle",
        "P0 sw x5,0(x6) --fence w,w--> P0 sw x5,0(x8) --rf-->"
        " D1 lw x5,0(x6) --DMA order--> D1 lw x7,0(x8) --fr-->",
    ),
]


@pytest.mark.parametrize(
    ("name", "machine", "axiom", "rule", "witness"),
    IGNORED,
    ids=[case[0] for case in IGNORED],
)
def test_ignored_ordering_is_rejected(
    name: str, machine: Machine, axiom: str, rule: str, witness: str
) -> None:
    """The witness names the forbidden outcome's own cycle, with or without the log."""
    test = SUITE[name]
    assert test.verdict == "forbidden"
    found = traces(name, test.show(test.target), machine)
    assert found
    for recorded in found:
        for options in MODES:
            assert recorded.failure(options) == (axiom, rule, witness)


# -- Faults that no ordering explains, edited into a trace ---------------------


def one(
    test: Litmus | str, outcome: str, edit: Callable[[Trace], object] | None = None
) -> Trace:
    """Return a trace of one outcome, with an edit."""
    recorded = traces(test, outcome)[0]
    if edit is not None:
        edit(recorded)
    return recorded


@pytest.mark.parametrize(
    ("name", "outcome", "amo", "peer"),
    [
        ("AMO+AMO.w", "102", "amoadd.w x5,x7,(x6)", "amoadd.w x5,x7,(x6)"),
        ("AMO+AMO.d", "102", "amoadd.d x5,x7,(x6)", "amoadd.d x5,x7,(x6)"),
        ("AMO+W.w", "23", "amoadd.w x5,x7,(x6)", "sw x7,0(x6)"),
        ("AMO+W.d", "23", "amoadd.d x5,x7,(x6)", "sd x7,0(x6)"),
    ],
)
def test_torn_amo_is_rejected(name: str, outcome: str, amo: str, peer: str) -> None:
    """An AMO that reads before a peer's store and writes after it loses the store."""

    def tear(recorded: Trace) -> None:
        recorded.events(0, amo)[0].update(old="0x0", data="0x1")
        recorded.retired(0, amo).update(rd_wdata="0x0", mem_wdata="0x1")

    recorded = one(name, outcome, tear)
    for options in MODES:
        assert recorded.failure(options) == (
            "atomicity",
            "AMO",
            f"P0 {amo} --fr--> P1 {peer} --co-->",
        )


def test_wrong_amo_result_is_rejected() -> None:
    """An AMO must write what its function gives for the value that it read."""
    amo = "amoadd.w x5,x7,(x6)"

    def corrupt(recorded: Trace) -> None:
        recorded.events(0, amo)[0]["data"] = "0x5"
        recorded.retired(0, amo)["mem_wdata"] = "0x5"

    failure = one("AMO+W.w", "02", corrupt).failure()
    assert failure == ("atomicity", "AMO result", f"P0 {amo} --wrote-->")


def test_amo_that_reads_an_unknown_value_is_rejected() -> None:
    """An AMO must read a value that its location held."""
    amo = "amoadd.w x5,x7,(x6)"

    def invent(recorded: Trace) -> None:
        recorded.events(0, amo)[0].update(old="0x7", data="0x8")
        recorded.retired(0, amo).update(rd_wdata="0x7", mem_wdata="0x8")

    recorded = one("AMO+W.w", "02", invent)
    for options in MODES:
        assert recorded.failure(options) == (
            "load value",
            "unknown value",
            f"P0 {amo} --rf-->",
        )


@pytest.mark.parametrize(
    ("window", "value", "accepted"),
    [
        # The peer's store came before the sample, and the LR returned it.
        ((1, 1), "0x2", True),
        # It came in the cycle of the sample.  The LR returned it or missed it.
        ((0, 1), "0x2", True),
        ((0, 1), "0x0", False),
        # It came after the sample.
        ((0, 0), "0x0", False),
    ],
)
def test_sc_after_a_recall(window: tuple[int, int], value: str, accepted: bool) -> None:
    """An SC may succeed only if its LR returned the last store of any other hart."""
    load, conditional = "lr.w x5,(x6)", "sc.w x7,x8,(x6)"
    recorded = one("LRSC.w+W", "201")
    sample = recorded.events(0, load)[0]
    sample.update(v0=window[0], v1=window[1], data=value)
    recorded.retired(0, load)["rd_wdata"] = value
    for options in MODES:
        if accepted:
            assert recorded.check(options).accepted
            continue
        assert recorded.failure(options) == (
            "atomicity",
            "LR/SC",
            f"P0 {load} --fr--> P1 sw x9,0(x6) --co--> P0 {conditional} --LR/SC-->",
        )


@pytest.mark.parametrize("agent", ["", "#"], ids=["hart", "device"])
def test_sc_after_a_store_elsewhere_in_the_reserved_sector(agent: str) -> None:
    """The reservation set covers the sector for a hart's store, but not a device's."""
    test = scratch(
        "0:x6=x; 1:x6=x;",
        ["li x8,1; lr.w x5,(x6); sc.w x7,x8,(x6)", f"{agent}li x9,2; sw x9,8(x6)"],
        "0:x5=0 /\\ 0:x7=0",
    )

    def between(recorded: Trace) -> None:
        (store,) = [
            e for e in recorded.log if e.get("mask") == "0xf" and e["data"] == "0x2"
        ]
        recorded.move(store, recorded.events(0, "sc.w x7,x8,(x6)")[0])
        recorded.events(0, "lr.w x5,(x6)")[0].update(v0=0, v1=0)

    recorded = one(test, "00", between)
    assert recorded.check(RVWMO_ONLY).accepted
    if agent:
        assert recorded.check().accepted
        return
    assert recorded.failure() == (
        "atomicity",
        "reservation set",
        "P0 lr.w x5,(x6) --sampled before--> P1 sw x9,8(x6) --visible before-->"
        " P0 sc.w x7,x8,(x6) --LR/SC-->",
    )


def test_sc_without_a_reservation_is_rejected() -> None:
    """The second SC of a pair has no LR."""
    second = "sc.w x9,x8,(x6)"

    def succeed(recorded: Trace) -> None:
        recorded.retired(0, second).update(
            rd_wdata="0x0", mem_addr=hex(X), mem_wmask="0xf", mem_wdata="0x1"
        )
        written = dict(recorded.events(0, "sc.w x7,x8,(x6)")[0])
        recorded.log.append(written | {"tag": recorded.order(0, second)})

    failure = one("LRSC+SC", "01", succeed).failure()
    assert failure == ("atomicity", "SC without LR", f"P0 {second} --no reservation-->")


def test_sc_outside_the_reserved_block_is_rejected() -> None:
    """An SC may succeed only in the block that its LR reserved."""
    rows = [
        f"li x6,0 = {X:#x}",
        "li x8,1 = 1",
        "lr.w x5,(x6) = 0",
        f"li x9,0 = {X + 64:#x}",
        "sc.w x7,x8,(x9) = 0 -> 1",
    ]
    log = [
        word(X, 0, ev="load", op="lr", hart=0, v0=0, v1=0),
        word(X + 64, 1, ev="sc", hart=0, ok=1, ver=1),
    ]
    (violation,) = report_of([stream(0, *rows)], log).violations
    assert (violation.axiom, violation.rule) == ("atomicity", "reservation set")
    assert violation.cycle == (("0:2", "LR/SC"), ("0:4", "outside"))
    rows[3] = f"li x9,0 = {X + 60:#x}"
    log[1]["addr"] = X + 60
    assert report_of([stream(0, *rows)], log).accepted


def test_lr_comes_before_an_sc_to_another_word() -> None:
    """The pair is ordered even if no address, dependency or fence orders it."""
    test = scratch(
        "0:x6=y; 0:x8=x; 1:x6=x; 1:x8=y;",
        [
            "li x11,1; addi x9,x8,8; lw x5,0(x6); fence r,r; lr.w x10,(x8);"
            " sc.w x7,x11,(x9)",
            "lw x5,8(x6); sw x5,0(x8)",
        ],
        "0:x5=1 /\\ 0:x7=0 /\\ 1:x5=1",
    )
    assert (1, 0, 1) not in outcomes(test.program, test.observed)
    found = traces(test, "101", without(8))
    assert found
    for recorded in found:
        for options in MODES:
            assert recorded.failure(options) == (
                ORDER,
                "cycle",
                "P0 lw x5,0(x6) --fence r,r--> P0 lr.w x10,(x8) --LR/SC-->"
                " P0 sc.w x7,x11,(x9) --rf--> P1 lw x5,8(x6) --data-->"
                " P1 sw x5,0(x8) --rf-->",
            )


STORE = "sd x5,0(x6)"
LOAD = "ld x7,0(x6)"
# One store with a different value in each half, and a load of both.
WIDE = scratch("int64_t x=0; 0:x6=x; 0:x5=4294967297; 1:x6=x;", [STORE, LOAD], "1:x7=0")


def split(recorded: Trace) -> None:
    """Let the halves of the wide store become visible one after the other."""
    (store,) = recorded.events(0, STORE)
    recorded.log.append(store | {"mask": "0xf0", "data": "0x100000000"})
    store.update(mask="0xf", data="0x1")


def lose(recorded: Trace) -> None:
    """Drop the wide store on its way to memory."""
    recorded.log.remove(recorded.events(0, STORE)[0])


def corrupt(recorded: Trace) -> None:
    """Change the wide store's data on its way to memory."""
    recorded.events(0, STORE)[0]["data"] = "0x100000003"


def repeat(recorded: Trace) -> None:
    """Let the wide store become visible twice."""
    recorded.log.append(dict(recorded.events(0, STORE)[0]))


def mix(recorded: Trace) -> None:
    """Let the load return half of the wide store."""
    recorded.retired(1, LOAD)["rd_wdata"] = "0x1"


def invent(recorded: Trace) -> None:
    """Let the load return a value from nowhere."""
    recorded.retired(1, LOAD)["rd_wdata"] = "0x7"


@pytest.mark.parametrize(
    ("edit", "axiom", "rule", "witness"),
    [
        (
            split,
            "atomicity",
            "torn store",
            "hart 0:n4 --visible before--> hart 0:n5 --visible before-->",
        ),
        (lose, "progress", "lost store", f"P0 {STORE} --not in the log-->"),
        (
            corrupt,
            "load value",
            "store data",
            f"P0 {STORE} --wrote--> hart 0:n4 --instead of-->",
        ),
        (repeat, "load value", "phantom store", "hart 0:n5 --no source-->"),
        (mix, "load value", "torn load", f"P1 {LOAD} --rf-->"),
        (invent, "load value", "unknown value", f"P1 {LOAD} --rf-->"),
    ],
)
def test_damaged_store_or_load_is_rejected(
    edit: Callable[[Trace], None], axiom: str, rule: str, witness: str
) -> None:
    """Every store must reach memory once, whole and unchanged, and every load too."""
    recorded = one(WIDE, "0", edit)
    expected = [(axiom, rule, witness)]
    if edit in (mix, invent):
        # The register differs from what the cache returned, too.
        unlike = f"P1 {LOAD} --rf--> sample n3 --differs-->"
        expected.insert(0, ("load value", "sample", unlike))
    for options in MODES:
        assert recorded.failures(options) == expected
    # The end of a log may cut off stores that are on their way.
    assert one(WIDE, "0", edit).check(Options(complete=False)).accepted == (
        edit is lose
    )


ZERO = "cbo.zero (x6)"


@pytest.mark.parametrize(
    ("change", "axiom", "rule", "witness"),
    [
        (None, "progress", "lost store", f"P0 {ZERO} --not in the log-->"),
        (
            {"mask": "0xffff"},
            "atomicity",
            "torn store",
            "hart 0:n6 --visible before-->",
        ),
        (
            {"data": hex(1 << 248)},
            "load value",
            "store data",
            f"P0 {ZERO} --wrote--> hart 0:n6 --instead of-->",
        ),
    ],
    ids=["lost", "partial", "dirty"],
)
def test_damaged_half_of_a_zeroed_block_is_rejected(
    change: Record | None, axiom: str, rule: str, witness: str
) -> None:
    """Each half of a cbo.zero must become visible, whole and zero."""

    def damage(recorded: Trace) -> None:
        upper = recorded.events(0, ZERO)[1]
        if change is None:
            recorded.log.remove(upper)
        else:
            upper.update(change)

    # The peer reads a zero from the lower half and the old one from the upper.
    assert one("CBO.ZERO+halves", "01").check().accepted
    recorded = one("CBO.ZERO+halves", "01", damage)
    for options in MODES:
        assert recorded.failure(options) == (axiom, rule, witness)


# -- What the log shows that software cannot see -------------------------------

FLAG_LOAD, DATA_LOAD = "lw x5,0(x6)", "lw x7,0(x8)"
DATA_STORE, FLAG_STORE = "sw x5,0(x6)", "sw x5,0(x8)"


def test_stale_cache_hit_is_rejected() -> None:
    """A load may not return data that was overwritten before the load was accepted.

    RVWMO allows the outcome of this test.  The log shows that no version in the
    load's window held the value.
    """

    def stale(recorded: Trace) -> None:
        recorded.events(1, DATA_LOAD)[0]["data"] = "0x0"
        recorded.retired(1, DATA_LOAD)["rd_wdata"] = "0x0"

    for options in MODES:
        assert one("MP", "11", stale).failure(options) == (
            "load value",
            "stale sample",
            f"sample n8 --fr--> P0 {DATA_STORE} --visible before-->",
        )


def test_sample_of_a_value_that_was_never_stored_is_rejected() -> None:
    """A sample must hold data that some store or the initial memory left there."""

    def invent(recorded: Trace) -> None:
        recorded.events(1, DATA_LOAD)[0]["data"] = "0x7"

    unlike = f"P1 {DATA_LOAD} --rf--> sample n8 --differs-->"
    assert one("MP", "11", invent).failures() == [
        ("load value", "unknown value", "sample n8 --rf-->"),
        ("load value", "sample", unlike),
    ]


def test_load_that_differs_from_its_sample_is_rejected() -> None:
    """The register result must be the data that the cache returned."""

    def differ(recorded: Trace) -> None:
        recorded.events(1, DATA_LOAD)[0].update(
            v0=0, data="0x0", order=recorded.order(1, DATA_LOAD)
        )

    failure = one("MP", "11", differ).failure()
    assert failure == (
        "load value",
        "sample",
        f"P1 {DATA_LOAD} --rf--> sample n8 --differs-->",
    )


def test_wrong_sign_extension_is_rejected() -> None:
    """A narrow load must extend its value to the register."""
    test = scratch("x=2147483648; 0:x6=x;", [FLAG_LOAD], "0:x5=0")
    (recorded,) = traces(test)
    assert recorded.check().accepted
    recorded.retired(0, FLAG_LOAD)["rd_wdata"] = "0x80000000"
    assert recorded.failure() == ("load value", "extension", f"P0 {FLAG_LOAD} --rf-->")


def test_sample_may_contain_the_harts_own_pending_store() -> None:
    """The store buffer merges into a load's answer before the store is visible.

    The peer's store takes the line in between, so its value is older than the
    forwarded one.
    """
    store, load = "sw x5,0(x6)", "lw x7,0(x6)"
    recorded = one("CoWR", "11")
    (own,), (peer,) = recorded.events(0, store), recorded.events(1, store)
    assert recorded.events(0, load) == [] and own["ver"] == 2 and peer["ver"] == 1
    sample = {
        **own,
        "ev": "load",
        "op": "load",
        "tag": recorded.order(0, load),
        "t0": 1,
        "t": 2,
        "v0": 0,
        "v1": 0,
    }
    del sample["ver"]
    recorded.log.insert(recorded.log.index(peer), sample)
    # The load retires once the cache has answered it.
    recorded.retired(0, load)["t"] = sample["t"]
    assert recorded.failure()[1] == "unknown value"
    # The store entered the store buffer before the cache answered the load.
    own["t0"] = 0
    for options in MODES:
        assert recorded.check(options).accepted
    # Once the recall is over, the peer's older value may not come back.
    recorded.move(sample, own)
    sample.update(data="0x2", v0=1, v1=1)
    recorded.retired(0, load)["rd_wdata"] = "0x2"
    assert recorded.failure() == (
        COHERENCE,
        "CoWR",
        f"P0 {load} --fr--> P0 {store} --po-->",
    )


def test_younger_load_that_goes_before_an_eviction() -> None:
    """A younger load may read first, unless a peer's write then reaches the older one."""
    older, younger = FLAG_LOAD, "lw x7,0(x6)"
    (recorded,) = traces("CoRR", "10", without(2))
    (early,), (late,) = recorded.events(1, younger), recorded.events(1, older)
    (store,) = recorded.events(0, "sw x5,0(x6)")
    places = [recorded.log.index(event) for event in (early, store, late)]
    assert places == sorted(places)
    assert recorded.failure() == (
        COHERENCE,
        "CoRR",
        f"P1 {younger} --fr--> P0 sw x5,0(x6) --rf--> P1 {older} --po-->",
    )
    # The older load may also have read before the peer's write.
    recorded.move(late, store)
    late.update(data="0x0", v0=0, v1=0)
    recorded.retired(1, older)["rd_wdata"] = "0x0"
    assert recorded.check().accepted


@pytest.mark.parametrize(
    ("name", "outcome", "first", "second"),
    [
        ("MP+fence.w.w+fence.r.r", "00", "sw x5,0(x6)", "sw x5,0(x8)"),
        ("MP+cbo.clean-fence.w.w+fence.r.r", "00", "cbo.clean (x6)", "sw x5,0(x8)"),
        ("MP+cbo.flush-fence.w.w+fence.r.r", "00", "cbo.flush (x6)", "sw x5,0(x8)"),
        ("MP+cbo.zero-fence.w.w+fence.r.r", "011", "cbo.zero (x6)", "sw x5,0(x8)"),
        ("MP+amoswap.w.rl+amoor.w.aq", "00", "sw x5,0(x6)", "amoswap.w.rl x0,x5,(x8)"),
    ],
)
def test_release_that_becomes_visible_too_early_is_rejected(
    name: str, outcome: str, first: str, second: str
) -> None:
    """The log shows a store that is late for a release, even if no hart noticed."""
    recorded = one(name, outcome)
    operations = [event for event in recorded.log if event["ev"] == "cmo"]
    late = max(
        operations or recorded.events(0, first), key=lambda event: str(event["addr"])
    )
    recorded.log.remove(late)
    recorded.log.append(late)
    assert recorded.check(RVWMO_ONLY).accepted
    part = ".1" if first.startswith("cbo.zero") else ""
    label = "rl" if ".rl" in second else "fence w,w"
    assert recorded.failure() == (
        ORDER,
        "visibility",
        f"P0 {first}{part} --{label}--> P0 {second} --visible before-->",
    )
    # A simulator may log the events of one clock edge in either order.
    late["t"] = recorded.events(0, second)[0]["t"]
    assert recorded.check().accepted


def test_lost_cache_block_operation_is_rejected() -> None:
    """A clean or flush must reach the home."""
    name = "MP+cbo.flush-fence.w.w+fence.r.r"

    def lose_flush(recorded: Trace) -> None:
        recorded.log.remove(next(e for e in recorded.log if e["ev"] == "cmo"))

    assert one(name, "11", lose_flush).failure() == (
        "progress",
        "lost cache-block operation",
        "P0 cbo.flush (x6) --not in the log-->",
    )


def test_load_of_data_that_was_cleaned_before_an_invalidate() -> None:
    """An invalidate after a clean discards nothing."""
    load = "lw x7,0(x6)"
    recorded = one("W+cbo.clean-cbo.inval+R", "1")
    recorded.retired(0, load)["rd_wdata"] = "0x0"
    assert recorded.failures() == [
        ("load value", "sample", f"P0 {load} --rf--> sample n6 --differs-->"),
        (COHERENCE, "CoWR", f"P0 {load} --fr--> P0 sw x5,0(x6) --po-->"),
    ]


@pytest.mark.parametrize(
    ("sequence", "expected"),
    [
        # A clean or flush after an invalidate cannot resurrect a discarded store.
        (
            "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); cbo.clean (x6); cbo.inval (x6); lw x7,0(x6)",
            {0, 1},
        ),
        (
            "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); cbo.flush (x6); cbo.inval (x6); lw x7,0(x6)",
            {0, 1},
        ),
        # A later store followed by another inval preserves the pre-clean 0 choice too.
        (
            "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); cbo.clean (x6); "
            "ori x8,x0,2; sw x8,0(x6); cbo.inval (x6); lw x7,0(x6)",
            {0, 1, 2},
        ),
        # A clean before any invalidate permanently commits 1; later inval; clean; inval cannot bring back 0.
        (
            "ori x5,x0,1; sw x5,0(x6); cbo.clean (x6); "
            "ori x8,x0,2; sw x8,0(x6); cbo.inval (x6); cbo.clean (x6); cbo.inval (x6); lw x7,0(x6)",
            {1, 2},
        ),
        # A store after inval that is then cleaned commits 2 permanently.
        (
            "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); "
            "ori x8,x0,2; sw x8,0(x6); cbo.clean (x6); cbo.inval (x6); lw x7,0(x6)",
            {2},
        ),
    ],
    ids=[
        "inval-clean-inval",
        "inval-flush-inval",
        "inval-clean-store-inval",
        "clean-store-inval-clean-inval",
        "inval-store-clean-inval",
    ],
)
def test_cbo_inval_clean_sequences_match_solver_and_checker(
    sequence: str, expected: set[int]
) -> None:
    """The RVWMO solver and trace checker agree on mixed inval/clean/flush sequences."""
    test = scratch("0:x6=x", [sequence], "0:x7=0")
    solved = {outcome[0] for outcome in outcomes(test.program, test.observed)}
    assert solved == expected

    seen_outcomes: set[int] = set()
    for execution in executions(test.program):
        value = execution.outcome(test.observed)[0]
        seen_outcomes.add(value)
        recorded = Trace(execution)
        for options in MODES:
            report = recorded.check(options)
            assert report.accepted, report.text()
    assert seen_outcomes == expected

    # Verify the checker rejects every value outside expected when forged on a trace.
    base_exec = next(iter(executions(test.program)))
    for forbidden in {0, 1, 2} - expected:
        forged = Trace(base_exec)
        forged.retired(0, "lw x7,0(x6)")["rd_wdata"] = hex(forbidden)
        for options in MODES:
            report = forged.check(options)
            assert not report.accepted, f"checker accepted forbidden {forbidden}"


@pytest.mark.parametrize(
    ("init", "columns", "condition", "expected"),
    [
        # Single-hart non-coherent read after inval; clean can observe initial 0 or 1.
        (
            "0:x6=x",
            [
                "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); cbo.clean (x6); ncread x7,0(x6)"
            ],
            "0:x7=0",
            {(0,), (1,)},
        ),
        # Ordered device reading y then ncread(x) after W(x,1); inval(x); clean(x); fence w,w; W(y,1)
        # can still observe (1, 0) because clean after inval cannot resurrect the discarded store.
        (
            "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x",
            [
                "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); cbo.clean (x6); fence w,w; sw x5,0(x8)",
                "#lw x5,0(x6); ncread x7,0(x8)",
            ],
            "1:x5=1 /\\ 1:x7=0",
            {(0, 0), (0, 1), (1, 0), (1, 1)},
        ),
    ],
    ids=["inval-clean-ncread", "ordered-device-inval-clean-ncread"],
)
def test_cbo_inval_clean_ncread_outcomes_in_solver(
    init: str,
    columns: list[str],
    condition: str,
    expected: set[tuple[int, ...]],
) -> None:
    """Solver-only ncread checks: clean after inval cannot resurrect a discarded store."""
    test = scratch(init, columns, condition)
    solved = set(outcomes(test.program, test.observed))
    assert solved == expected


def test_solver_lr_sc_after_peer_invalidation() -> None:
    """An LR may reserve an old value that an earlier invalidation restored."""
    test = scratch(
        "0:x6=x; 0:x8=y; 1:x6=x; 1:x8=y",
        [
            "lw x11,0(x8); fence r,r; lr.w x7,(x6); ori x5,x0,2; sc.w x10,x5,(x6)",
            "ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); fence w,w; sw x5,0(x8)",
        ],
        "0:x11=1 /\\ 0:x7=0 /\\ 0:x10=0",
    )
    assert (1, 0, 0) in set(outcomes(test.program, test.observed))


def test_solver_late_invalidation_cannot_hide_intervening_store() -> None:
    """An invalidation after LR cannot move where the reservation began."""
    test = scratch(
        "0:x6=x; 0:x8=y; 0:x9=z; 1:x6=x; 1:x8=y; 1:x9=z",
        [
            "ori x5,x0,1; lr.w x7,(x6); fence r,w; sw x5,0(x8); "
            "lw x11,0(x9); fence r,w; sc.w x10,x5,(x6)",
            "ori x5,x0,1; lw x12,0(x8); fence r,w; sw x5,0(x6); "
            "cbo.inval (x6); fence w,w; sw x5,0(x9)",
        ],
        "0:x11=1 /\\ 0:x7=0 /\\ 0:x10=0 /\\ 1:x12=1",
    )
    values = set(outcomes(test.program, test.observed))
    assert (1, 0, 0, 1) not in values
    assert (1, 0, 1, 1) in values


def test_solver_store_after_pre_lr_invalidation_keeps_lr_anchor() -> None:
    """An earlier invalidation cannot override the later store as the LR anchor."""
    test = scratch(
        "0:x6=x; 0:x8=y; 1:x6=x; 1:x8=y",
        [
            "lw x11,0(x8); fence r,r; lr.w x7,(x6); ori x5,x0,2; sc.w x10,x5,(x6)",
            "ori x5,x0,1; cbo.inval (x6); fence w,w; sw x5,0(x6); fence w,w; sw x5,0(x8)",
        ],
        "0:x11=1 /\\ 0:x7=1 /\\ 0:x10=0",
    )
    assert (1, 1, 0) in set(outcomes(test.program, test.observed))


def test_rule12_machine_matches_rvwmo() -> None:
    """PPO rule 12 always holds in the solver because forwarding needs store operands."""
    assert 12 not in {
        rule for m in WEAKER for rule in (RULES - m.rules) if len(RULES - m.rules) == 1
    }
    for name in ("LB+data+po", "MP+fence.w.w+addr", "CoWR"):
        program = SUITE[name].program
        assert {observable(e) for e in executions(program, without(12))} == {
            observable(e) for e in executions(program, RVWMO)
        }


def test_dependencies_come_from_the_instruction_words() -> None:
    """A register dependency forbids what the same accesses may do without it."""
    load, store = "lw x5,0(x6)", "sw x7,0(x8)"
    recorded = one("LB+data+po", "11")
    assert recorded.check().accepted
    word = encode(parse_instruction("ori x7,x5,1"))
    recorded.retired(1, "ori x7,x0,1")["insn"] = hex(word)
    for options in MODES:
        assert recorded.failure(options) == (
            ORDER,
            "cycle",
            f"P0 {load} --data--> P0 {store} --rf-->"
            f" P1 {load} --data--> P1 {store} --rf-->",
        )
    # A value predicted for an address cannot excuse the older data behind it.
    recorded = one("MP+fence.w.w+addr", "11")
    recorded.retired(1, DATA_LOAD)["rd_wdata"] = "0x0"
    recorded.events(1, DATA_LOAD)[0].update(data="0x0", v0=0, v1=0)
    for options in MODES:
        assert recorded.failure(options) == (
            ORDER,
            "cycle",
            f"P0 {DATA_STORE} --fence w,w--> P0 {FLAG_STORE} --rf-->"
            f" P1 {FLAG_LOAD} --addr--> P1 {DATA_LOAD} --fr-->",
        )


def test_address_that_depends_on_two_loads() -> None:
    """Both loads come before the access, whichever of them is the older one."""
    flag, other, stale = "lw x5,0(x6)", "lw x10,0(x11)", "lw x7,0(x9)"
    for loads in (f"{flag}; {other}", f"{other}; {flag}"):
        test = scratch(
            "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x; 1:x11=z;",
            [
                "li x5,1; sw x5,0(x6); fence w,w; sw x5,0(x8)",
                f"{loads}; and x9,x5,x10; add x9,x9,x8; {stale}",
            ],
            "1:x5=1 /\\ 1:x7=0",
        )
        recorded = one(test, "11")
        assert recorded.check().accepted
        recorded.retired(1, stale)["rd_wdata"] = "0x0"
        recorded.events(1, stale)[0].update(data="0x0", v0=0, v1=0)
        for options in MODES:
            assert recorded.failure(options) == (
                ORDER,
                "cycle",
                "P0 sw x5,0(x6) --fence w,w--> P0 sw x5,0(x8) --rf-->"
                f" P1 {flag} --addr--> P1 {stale} --fr-->",
            )


def test_swapped_identical_stores_are_told_apart_by_their_tags() -> None:
    """Without tags, two equal stores look the same in either order."""
    recorded = one(
        scratch("0:x6=x;", ["li x5,1; sw x5,0(x6); sw x5,0(x6)"], "x=1"), "1"
    )
    first, second = (event for event in recorded.log if event["ev"] == "store")
    recorded.move(second, first)
    (violation,) = recorded.check().violations
    assert (violation.axiom, violation.rule) == (COHERENCE, "CoWW")
    for record in recorded.streams[0]:
        del record["tag"]
    assert recorded.check().accepted


def whole_sector(recorded: Trace) -> None:
    """Merge the reads of a vector load's elements, as the vector unit makes them."""
    first, second = (e for e in recorded.log if e["ev"] == "read" and e["src"] == "vmu")
    assert first["v0"] == second["v0"]
    recorded.log.remove(second)
    elements = [int(str(event["data"]), 0) for event in (first, second)]
    first.update(
        addr=hex(X), mask="0xffffffff", data=hex(elements[0] | elements[1] << 32)
    )


def test_vector_access_as_whole_sectors() -> None:
    """The vector unit reads a sector at a time and writes several elements at once."""
    name = "MP+vse32-fence.w.w+fence.r.r-vle32"
    recorded = one(name, "111", whole_sector)
    first, second = (e for e in recorded.log if e["ev"] == "write")
    recorded.log.remove(second)
    first.update(addr=hex(X), mask="0xff", data="0x100000001")
    reads = [
        e for e in recorded.log if e["ev"] in ("read", "load") and e["addr"] == hex(X)
    ]
    for read in reads:
        read.update(v0=1, v1=1)
    report = recorded.check()
    assert report.accepted, report.text()
    assert not report.counts["unattributed"], report.text()
    assert not report.counts["vector loads without every sample"], report.text()

    (recorded,) = traces(name, "100", without(4))
    whole_sector(recorded)
    for options in MODES:
        assert recorded.failure(options) == (
            ORDER,
            "cycle",
            "P0 vse32.v v1,(x6).1 --fence w,w--> P0 sw x5,0(x8) --rf-->"
            " P1 lw x5,0(x6) --fence r,r--> P1 vle32.v v2,(x8).0 --fr-->",
        )
    # With one read for two loads, either load may have forwarded inside the core.
    vector_load = recorded.streams[1][-1]
    recorded.streams[1].append(vector_load | {"order": len(recorded.streams[1])})
    report = recorded.check(RVWMO_ONLY)
    assert report.accepted, report.text()
    assert report.counts["unattributed"] == 1
    assert report.counts["vector loads without every sample"] == 2


# -- Instruction streams and logs written by hand ------------------------------

CODE = 0x8000_0000


def stream(hart: int, *rows: str, pc: int = CODE) -> list[Record]:
    """Return the RVFI records of instructions written as text.

    A row is an instruction or a machine word.  These may follow in this order:
    ``= <result>``, ``-> <value that an AMO or SC writes>``, ``@ <time>`` and
    ``# <reorder-buffer tag>``.
    """
    registers, records = [0] * 32, []
    for order, row in enumerate(rows):
        row, _, tag = row.partition(" # ")
        row, _, time = row.partition(" @ ")
        row, _, written = row.partition(" -> ")
        text, _, result = row.partition(" = ")
        record: Record = {
            "hart": hart,
            "order": order,
            "pc_rdata": pc + 4 * order,
            "rd_addr": 0,
            "rd_wdata": 0,
            "mem_addr": 0,
            "mem_wmask": 0,
            "mem_wdata": 0,
        }
        record |= {"t": int(time)} if time else {}
        record |= {"tag": int(tag)} if tag else {}
        records.append(record)
        if text.startswith("0x"):
            record["insn"] = int(text, 0)
            continue
        ins = parse_instruction(text)
        record["insn"] = encode(ins)
        data = int(written, 0) if written else registers[ins.rs2 % 32]
        if written or ins.name in program.STORES:
            record["mem_addr"] = registers[ins.rs1] + ins.imm
            record["mem_wmask"] = (1 << ins.size) - 1
            record["mem_wdata"] = data & (1 << 8 * ins.size) - 1
        if ins.rd < 32 and result:
            record["rd_addr"], record["rd_wdata"] = ins.rd, int(result, 0)
            registers[ins.rd] = int(result, 0)
    return records


def report_of(
    streams: Sequence[list[Record]], log: list[Record], options: Options | None = None
) -> Report:
    """Check streams and a log written by hand."""
    versions: Counter[int] = Counter()
    for number, event in enumerate(log):
        event.setdefault("n", number)
        event.setdefault("t", 10 * number)
        if event["ev"] not in ("open", "init"):
            event.setdefault("t0", max(0, int(str(event["t"])) - 5))
        if event["ev"] in ("store", "amo", "sc", "write"):
            sector = int(str(event["addr"]), 0) // order_check.SECTOR_BYTES
            versions[sector] += 1
            event.setdefault("ver", versions[sector])
    return check(
        {
            hart: read_rvfi(trace_writer.lines(s), hart)
            for hart, s in enumerate(streams)
        },
        read_events(trace_writer.lines(log)),
        options,
    )


def home(line_bytes: int = 64) -> Record:
    """Return the open event of a home whose lines have this many bytes."""
    fields = {"ev": "open", "schema": 1, "site": "home", "hart": -1}
    return fields | {"line_bytes": line_bytes}


def word(address: int, data: int, **fields: object) -> Record:
    """Return the fields of an event that covers one word."""
    return {"addr": address, "mask": 0xF, "data": data, **fields}


NEW, OLD = (encode(parse_instruction(f"addi x10,x0,{i}")) for i in (2, 1))


@pytest.mark.parametrize("fence", ["fence.i", "fence rw,rw"])
@pytest.mark.parametrize("fetched", [NEW, OLD], ids=["new", "old"])
def test_code_that_a_peer_wrote(fence: str, fetched: int) -> None:
    """After FENCE.I a hart must execute what a peer wrote before the flag it read.

    The executed instruction word shows what the fetch returned.  The hart runs into
    the written word at the end of its stream.
    """
    writer = stream(
        0,
        f"li x6,0 = {X:#x}",
        f"li x8,0 = {Y:#x}",
        f"li x7,0 = {NEW:#x}",
        "sw x7,0(x6)",
        "fence w,w",
        "li x5,1 = 1",
        "sw x5,0(x8)",
    )
    reader = stream(
        1, f"li x6,0 = {Y:#x}", "lw x5,0(x6) = 1", fence, hex(fetched), pc=X - 12
    )
    log = [
        word(X, OLD, ev="init"),
        word(Y, 0, ev="init"),
        word(X, NEW, ev="store", op="store", hart=0, ver=1),
        word(Y, 1, ev="store", op="store", hart=0, ver=1),
        word(Y, 1, ev="load", op="load", hart=1, v0=1, v1=1),
    ]
    report = report_of([writer, reader], log)
    assert report.counts["fetches of stored code"] == 1
    if fetched == NEW or fence != "fence.i":
        assert report.accepted, report.text()
        return
    (violation,) = report.violations
    assert (violation.axiom, violation.rule) == (ORDER, "cycle")
    assert violation.cycle == (
        ("0:3", "fence w,w"),
        ("0:6", "rf"),
        ("1:1", "fence.i"),
        ("1:3:fetch", "fr"),
    )


def test_code_that_was_never_written_is_rejected() -> None:
    """An executed word must be one that its address held."""
    writer = stream(0, f"li x6,0 = {X:#x}", f"li x7,0 = {NEW:#x}", "sw x7,0(x6)")
    log = [
        word(X, OLD, ev="init"),
        word(X, NEW, ev="store", op="store", hart=0, ver=1),
    ]
    report = report_of([writer, stream(1, hex(NEW ^ 1 << 22), pc=X)], log)
    (violation,) = report.violations
    assert (violation.axiom, violation.rule) == ("load value", "unknown value")
    assert violation.cycle == (("1:0:fetch", "rf"),)


def test_instruction_that_ran_before_it_was_written_is_rejected() -> None:
    """An instruction is fetched before it accesses memory."""
    flag = encode(parse_instruction("sw x5,0(x6)"))
    writer = stream(
        0,
        f"li x6,0 = {Y:#x}",
        f"li x8,0 = {X:#x}",
        f"li x7,0 = {flag:#x}",
        "lw x5,0(x6) = 1",
        "fence r,w",
        "sw x7,0(x8)",
    )
    reader = stream(1, f"li x6,0 = {Y:#x}", "li x5,1 = 1", hex(flag), pc=X - 8)
    reader[-1].update(mem_addr=Y, mem_wmask=0xF, mem_wdata=1)
    log = [
        word(X, OLD, ev="init"),
        word(Y, 0, ev="init"),
        word(Y, 1, ev="store", op="store", hart=1, ver=1),
        word(Y, 1, ev="load", op="load", hart=0, v0=1, v1=1),
        word(X, flag, ev="store", op="store", hart=0, ver=1),
    ]
    for options in MODES:
        (violation,) = report_of([writer, reader], log, options).violations
        assert (violation.axiom, violation.rule) == (ORDER, "cycle")
        assert violation.cycle == (
            ("0:3", "fence r,w"),
            ("0:5", "rf"),
            ("1:2:fetch", "fetch"),
            ("1:2", "rf"),
        )


@pytest.mark.parametrize(
    ("issued", "accepted"), [(75, True), (95, False)], ids=["before", "after"]
)
def test_page_walk_is_placed_by_its_time(issued: int, accepted: bool) -> None:
    """A walk that starts after SFENCE.VMA retired must see the published entry.

    The log of the RTL names no instruction for a walk.  The entry here becomes visible
    after the flag, so its writer broke the fence, and a walk shows it.
    """
    writer = stream(
        0,
        f"li x6,0 = {X:#x} @ 1",
        f"li x8,0 = {Y:#x} @ 2",
        "li x5,1 = 1 @ 3",
        "sd x5,0(x6) @ 4",
        "fence w,w @ 5",
        "sw x5,0(x8) @ 6",
    )
    reader = stream(
        1,
        f"li x6,0 = {Y:#x} @ 7",
        "lw x5,0(x6) = 1 @ 70",
        "sfence.vma @ 90",
        "li x7,0 = 0 @ 200",
    )
    sector = {"addr": X, "mask": 0xFFFF_FFFF, "data": 0}
    log = [
        {**sector, "ev": "init"},
        word(Y, 0, ev="init"),
        word(Y, 1, ev="store", op="store", hart=0, ver=1),
        word(Y, 1, ev="load", op="load", hart=1, v0=1, v1=1),
        {**sector, "ev": "read", "src": "ptw", "hart": 1, "t0": issued, "t": issued + 5}
        | {"v0": 0, "v1": 0},
        {**sector, "ev": "store", "op": "store", "hart": 0, "ver": 1, "mask": 0xFF}
        | {"data": 1},
    ]
    report = report_of([writer, reader], log, RVWMO_ONLY)
    assert report.counts["page walks"] == 1
    if accepted:
        assert report.accepted, report.text()
        return
    (violation,) = report.violations
    assert violation.cycle == (
        ("0:3", "fence w,w"),
        ("0:5", "rf"),
        ("1:1", "sfence.vma"),
        ("1:3:ptw", "fr"),
    )


def test_misaligned_access_may_be_seen_in_parts() -> None:
    """The bytes of a misaligned access are separate operations."""
    value = 0x8877_6655_4433_2211
    writer = stream(0, f"li x6,0 = {X:#x}", f"li x5,0 = {value:#x}", "sd x5,28(x6)")
    reader = stream(1, f"li x6,0 = {X:#x}", f"ld x7,28(x6) = {value & 0xFFFF_FFFF:#x}")
    log = [
        {"ev": "init", "addr": X, "mask": (1 << 64) - 1, "data": 0},
        word(X + 28, value & 0xFFFF_FFFF, ev="write", src="ma", hart=0, ver=1),
        word(X + 32, value >> 32, ev="write", src="ma", hart=0, ver=1),
    ]
    report = report_of([writer, reader], log)
    assert report.accepted, report.text()
    report = report_of([writer, reader], log[:2])
    assert [violation.rule for violation in report.violations] == ["lost store"]


def test_instructions_without_a_logged_access() -> None:
    """A trapped store, an uncached store and a store by another path are not lost."""
    rows = [f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6)"]
    log = [word(X, 0, ev="init")]
    lost = report_of([stream(0, *rows)], log)
    assert [violation.rule for violation in lost.violations] == ["lost store"]
    trapped = stream(0, *rows)
    trapped[-1]["trap"] = 1
    assert report_of([trapped], log).accepted
    rows[0] = "li x6,0 = 0x40000000"
    assert report_of([stream(0, *rows)], log).accepted


def test_store_with_an_unknown_address() -> None:
    """The addresses of a strided vector store are not checked."""
    rows = [
        f"li x6,0 = {X:#x}",
        "li x7,8 = 8",
        "vsetivli x0,2,e32,m1,ta,ma",
        "0x0a7360a7",  # vsse32.v v1,(x6),x7
    ]
    log = [
        word(X + offset, 1, ev="write", src="vmu", hart=0, ver=version)
        for version, offset in enumerate((0, 8), start=1)
    ]
    report = report_of([stream(0, *rows)], log)
    assert report.accepted and report.counts["unattributed"] == 2, report.text()
    violations = report_of([stream(0, *rows[:-1])], log).violations
    assert [violation.rule for violation in violations] == ["phantom store"] * 2


def test_initial_value_beside_a_store() -> None:
    """A read shows the initial value of the bytes that no store has reached."""
    rows = [
        f"li x6,0 = {X:#x}",
        "li x5,1 = 1",
        "sw x5,0(x6)",
        "lw x7,4(x6) = 5",
        "lw x8,4(x6) = 5",
    ]
    log = [
        word(X, 1, ev="store", op="store", hart=0, ver=1),
        word(X + 4, 5, ev="load", op="load", hart=0, v0=1, v1=1),
    ]
    assert report_of([stream(0, *rows)], log).accepted
    rows[-1] = "lw x8,4(x6) = 6"
    (violation,) = report_of([stream(0, *rows)], log).violations
    assert (violation.axiom, violation.rule) == ("load value", "unknown value")
    assert violation.cycle == (("0:4", "rf"),)


@pytest.mark.parametrize(
    ("operations", "possible"),
    [
        ("1 inval", {0, 1}),
        ("1 clean inval", {1}),
        ("1 clean 2 3 inval", {1, 2, 3}),
        ("1 flush 2 inval 3", {3}),
        ("1 inval 2 inval", {0, 1, 2}),
        # The first invalidate may have left the initial value, which the clean keeps.
        ("1 inval clean 2 inval", {0, 1, 2}),
    ],
)
def test_load_after_an_invalidate(operations: str, possible: set[int]) -> None:
    """The load returns a value that the location held since its last clean."""
    rows, log = [f"li x6,0 = {X:#x}"], [home(), word(X, 0, ev="init")]
    for operation in operations.split():
        if operation.isdigit():
            rows += [f"li x5,{operation} = {operation}", "sw x5,0(x6)"]
            fields = {"ev": "store", "op": "store", "hart": 0, "ver": int(operation)}
            log.append(word(X, int(operation), **fields))
        else:
            rows.append(f"cbo.{operation} (x6)")
            log.append({"ev": "cmo", "op": operation, "hart": 0, "addr": X})
    for value in range(5):
        load = f"lw x7,0(x6) = {value}"
        report = report_of([stream(0, *rows, load)], log)
        assert report.accepted == (value in possible), report.text()


@pytest.mark.parametrize("starts", [(X,), (X, X + 32)], ids=["64", "32"])
def test_cache_block_operation_has_an_event_for_each_home_line(
    starts: tuple[int, ...],
) -> None:
    """A home line has 32 or 64 bytes, and an operation must reach all of its block."""
    rows = [f"li x6,0 = {X + 40:#x}", "cbo.flush (x6)", "cbo.clean (x6)"]
    log: list[Record] = [home(64 // len(starts))]
    log += [
        {"ev": "cmo", "op": op, "hart": 0, "addr": start}
        for op in ("flush", "clean")
        for start in starts
    ]
    report = report_of([stream(0, *rows)], log)
    assert report.accepted and not report.counts["unattributed"], report.text()
    (violation,) = report_of([stream(0, *rows)], log[:-1]).violations
    assert (violation.axiom, violation.rule, violation.cycle) == (
        "progress",
        "lost cache-block operation",
        (("0:2", "not in the log"),),
    )


def test_cache_block_operation_has_a_place_among_the_stores() -> None:
    """A flush before a fence comes before a store that a peer makes after the flag."""
    writer = stream(
        0,
        f"li x6,0 = {X:#x}",
        f"li x8,0 = {Y:#x}",
        "li x5,1 = 1",
        "cbo.flush (x6)",
        "fence w,w",
        "sw x5,0(x8)",
    )
    reader = stream(
        1,
        f"li x6,0 = {Y:#x}",
        f"li x8,0 = {X:#x}",
        "lw x5,0(x6) = 1",
        "sw x5,0(x8)",
    )
    flush: Record = {"ev": "cmo", "op": "flush", "hart": 0, "addr": X}
    flag = word(Y, 1, ev="store", op="store", hart=0, ver=1)
    load = word(Y, 1, ev="load", op="load", hart=1, v0=1, v1=1)
    store = word(X, 1, ev="store", op="store", hart=1, ver=1)
    init = [home(), word(X, 0, ev="init"), word(Y, 0, ev="init")]
    for options in MODES:
        log = [dict(event) for event in (*init, flush, flag, load, store)]
        assert report_of([writer, reader], log, options).accepted
        log = [dict(event) for event in (*init, store, flush, flag, load)]
        (violation,) = report_of([writer, reader], log, options).violations
        assert (violation.axiom, violation.rule) == (ORDER, "cycle")
        assert violation.cycle == (
            ("0:3", "fence w,w"),
            ("0:5", "rf"),
            ("1:2", "data"),
            ("1:3", "co"),
        )


def test_physical_address_of_a_load() -> None:
    """With a read mask, the record's physical address replaces the register's."""
    load = stream(0, "li x6,0 = 0x3000", "lw x5,0(x6) = 7")
    log = [
        word(X, 7, ev="init"),
        word(X, 9, ev="write", src="dma", hart=-1, ver=1),
        word(X, 9, ev="write", src="dma", hart=-1, ver=2),
    ]
    assert report_of([load], log).counts["loads"] == 0
    load[-1].update(mem_rmask="0xf", mem_addr=X)
    report = report_of([load], log)
    assert report.accepted and report.counts["loads"] == 1
    load[-1]["rd_wdata"] = 8
    assert not report_of([load], log).accepted


# -- What a log may claim ------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "value", "rules"),
    [
        ("sw x5,0(x6)", 1, []),
        ("sw x5,0(x6)", 2, ["store data"]),
        ("sw x5,4(x6)", 1, ["lost store", "phantom store"]),
        ("addi x0,x0,0", 1, ["phantom store"]),
        ("lw x7,0(x6) = 0", 1, ["phantom store"]),
    ],
)
def test_store_event_that_names_an_instruction(
    row: str, value: int, rules: list[str]
) -> None:
    """An event with an RVFI order belongs to that instruction only if it made it."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", row)
    store = word(X, value, ev="store", op="store", hart=0, ver=1, order=2)
    report = report_of([writer], [word(X, 0, ev="init"), store])
    assert sorted(violation.rule for violation in report.violations) == rules


def test_store_event_that_names_a_trapped_instruction() -> None:
    """A trapped instruction made no store, whatever its event claims."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6)")
    writer[-1]["trap"] = 1
    store = word(X, 1, ev="store", op="store", hart=0, ver=1, order=2)
    (violation,) = report_of([writer], [store]).violations
    assert violation.rule == "phantom store"


def test_store_event_with_the_tag_of_another_instruction() -> None:
    """An event with an instruction's order and another tag is not its own."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6) # 7")
    store = word(X, 1, ev="store", op="store", hart=0, ver=1, order=2, tag=5)
    report = report_of([writer], [word(X, 0, ev="init"), store])
    rules = sorted(violation.rule for violation in report.violations)
    assert rules == ["lost store", "phantom store"]


def test_trapped_vector_store_claims_no_write_that_names_it() -> None:
    """A vector store that trapped may have written elements before its fault."""
    writer = stream(0, f"li x6,0 = {X:#x}", "vse32.v v2,(x6)")
    writer[-1]["trap"] = 1
    write = word(X, 1, ev="write", src="vmu", hart=0, ver=1)
    for order in (1, 99):
        report = report_of([writer], [word(X, 0, ev="init"), write | {"order": order}])
        assert [v.rule for v in report.violations] == ["phantom store"]
    # A write that names no instruction may be one of the elements.
    report = report_of([writer], [word(X, 0, ev="init"), dict(write)])
    assert report.accepted and report.counts["unattributed"] == 1, report.text()


@pytest.mark.parametrize(
    ("writes", "rules"),
    [
        ([(X, 1)], []),
        ([(Y, 1)], []),
        ([(X, 2)], ["phantom store"]),
        ([(X, 1), (Y, 2)], ["phantom store"]),
        ([(X, 1), (Y, 1)], ["phantom store"]),
    ],
)
def test_store_at_an_unknown_address_makes_one_write(
    writes: list[tuple[int, int]], rules: list[str]
) -> None:
    """Its address is not known, but it has one size and one operand."""
    writer = stream(0, "li x7,1 = 1", "sw x7,0(x6)")
    writer[-1].update(mem_addr=0, mem_wmask=0, mem_wdata=0)
    log = [word(X, 0, ev="init"), word(Y, 0, ev="init")]
    log += [
        word(address, data, ev="store", op="store", hart=0, ver=1, order=1)
        for address, data in writes
    ]
    report = report_of([writer], log)
    assert [violation.rule for violation in report.violations] == rules


@pytest.mark.parametrize("trapped", [True, False], ids=["trapped", "unknown"])
def test_store_event_that_names_no_instruction(trapped: bool) -> None:
    """An event that names an order which the stream lacks has no source."""
    writer = stream(0, "li x7,1 = 1", "sw x7,0(x6)")
    writer[-1].update(mem_addr=0, mem_wmask=0, mem_wdata=0, trap=int(trapped))
    store = word(X, 1, ev="store", op="store", hart=0, ver=1, order=99)
    report = report_of([writer], [word(X, 0, ev="init"), store])
    assert [violation.rule for violation in report.violations] == ["phantom store"]


@pytest.mark.parametrize("named", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_cache_block_operation_events_need_not_all_name_it(
    named: tuple[int, int],
) -> None:
    """A clean makes an event for each home line, and each may name it or not."""
    program = stream(0, f"li x6,0 = {X:#x}", "cbo.clean (x6)")
    log = [home(32)]
    for start, names in zip((X, X + 32), named, strict=True):
        event: Record = {"ev": "cmo", "op": "clean", "hart": 0, "addr": start}
        log.append(event | ({"order": 1} if names else {}))
    report = report_of([program], log)
    assert report.accepted and not report.counts["unattributed"], report.text()


@pytest.mark.parametrize("named", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_misaligned_store_events_need_not_all_name_it(named: tuple[int, int]) -> None:
    """A store across a doubleword writes two pieces, each named or not."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,6(x6)")
    log = [word(X, 0, ev="init") | {"mask": 0xFFFF}]
    for piece, (names, data) in enumerate(zip(named, (1, 0), strict=True)):
        event: Record = {"ev": "write", "src": "ma", "hart": 0, "ver": piece + 1}
        event |= {"addr": X + 6 + 2 * piece, "mask": 0x3, "data": data}
        log.append(event | ({"order": 2} if names else {}))
    report = report_of([writer], log)
    assert report.accepted and not report.counts["unattributed"], report.text()


@pytest.mark.parametrize(
    ("writes", "rules"),
    [
        # The store that names it is its one access, so another write is an error.
        ([(X, 1, True), (Y, 2, False)], ["phantom store"]),
        ([(X, 1, True), (Y, 1, False)], ["phantom store"]),
        # With none that names it, one write may be its, and only one.
        ([(Y, 1, False)], []),
        ([(X, 1, False), (Y, 1, False)], ["phantom store"]),
        ([(Y, 2, False)], ["phantom store"]),
    ],
)
def test_unnamed_write_beside_an_unknown_address(
    writes: list[tuple[int, int, bool]], rules: list[str]
) -> None:
    """A store at an unknown address explains only what no event of its own has."""
    writer = stream(0, "li x7,1 = 1", "sw x7,0(x6)")
    writer[-1].update(mem_addr=0, mem_wmask=0, mem_wdata=0)
    log = [word(X, 0, ev="init"), word(Y, 0, ev="init")]
    for address, data, named in writes:
        event = word(address, data, ev="store", op="store", hart=0, ver=1)
        log.append(event | ({"order": 1} if named else {}))
    report = report_of([writer], log)
    assert [violation.rule for violation in report.violations] == rules
    assert report.counts["inferred addresses"] == 1 or rules


def test_unnamed_writes_go_to_the_stores_that_can_have_made_them() -> None:
    """The first store's operand is not known, so it must leave the 5 to the second."""
    writer = stream(0, "li x7,5 = 5", "sw x9,0(x6)", "sw x7,0(x8)")
    for record in writer[1:]:
        record.update(mem_addr=0, mem_wmask=0, mem_wdata=0)
    log = [
        word(address, data, ev="store", op="store", hart=0, ver=1)
        for address, data in ((X, 5), (Y, 7))
    ]
    report = report_of([writer], log)
    assert report.accepted and report.counts["inferred addresses"] == 2, report.text()
    assert not report.counts["unattributed"]


@pytest.mark.parametrize(
    ("lines", "rules"),
    [
        ([(X, True), (X + 32, False)], []),
        ([(X, False), (X + 32, False)], []),
        # The first line gives the block, whose other line is then missing.
        ([(X, True), (Y, False)], ["lost cache-block operation", "phantom store"]),
        ([(X, False), (Y, False)], ["lost cache-block operation", "phantom store"]),
    ],
)
def test_unnamed_lines_beside_an_unknown_block(
    lines: list[tuple[int, bool]], rules: list[str]
) -> None:
    """A clean at an unknown address explains the lines of one block."""
    program = stream(0, "cbo.clean (x6)")
    log = [home(32)]
    for start, named in lines:
        event: Record = {"ev": "cmo", "op": "clean", "hart": 0, "addr": start}
        log.append(event | ({"order": 0} if named else {}))
    report = report_of([program], log)
    assert [violation.rule for violation in report.violations] == rules


def message_passing(*, fence: bool = True) -> list[list[Record]]:
    """Return a writer of data and then a flag, and a reader that saw only the flag."""
    writer = [f"li x6,0 = {X:#x}", f"li x8,0 = {Y:#x}", "li x5,1 = 1", "sw x5,0(x6)"]
    writer += (["fence w,w"] if fence else []) + ["sw x5,0(x8)"]
    reader = [f"li x6,0 = {Y:#x}", f"li x8,0 = {X:#x}", "lw x5,0(x6) = 1"]
    reader += ["fence r,r", "lw x7,0(x8) = 0"]
    return [stream(0, *writer), stream(1, *reader)]


def flag_only() -> list[Record]:
    """Return a log in which the data never became visible."""
    init = [word(X, 0, ev="init"), word(Y, 0, ev="init")]
    return [*init, word(Y, 1, ev="store", op="store", hart=0, ver=1)]


@pytest.mark.parametrize("options", MODES, ids=["full", "rvwmo"])
def test_missing_store_keeps_its_place_in_program_order(options: Options) -> None:
    """A log that ends early cannot lose a store that a logged one had to follow."""
    incomplete = replace(options, complete=False)
    report = report_of(message_passing(), flag_only(), incomplete)
    assert [violation.axiom for violation in report.violations] == [ORDER]
    assert report.counts["stores not in the log"] == 1
    report = report_of(message_passing(fence=False), flag_only(), incomplete)
    assert report.accepted, report.text()
    # The fence orders the missing store even when no peer reads anything.
    writer = message_passing()[:1]
    report = report_of(writer, flag_only(), incomplete)
    assert [violation.axiom for violation in report.violations] == [ORDER]
    report = report_of(message_passing(fence=False)[:1], flag_only(), incomplete)
    assert report.accepted, report.text()
    # A complete log has every store.
    report = report_of(message_passing(), flag_only(), options)
    assert [violation.rule for violation in report.violations] == ["lost store"]


def test_missing_last_store() -> None:
    """Only its own hart can have read a store that is not in the log."""
    writer = stream(
        0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6)", "lw x7,0(x6) = 1"
    )
    reader = [f"li x6,0 = {X:#x}", "lw x7,0(x6) = 0"]
    log = [word(X, 0, ev="init")]
    incomplete = Options(complete=False)
    assert report_of([writer, stream(1, *reader)], log, incomplete).accepted
    reader[-1] = "lw x7,0(x6) = 1"
    report = report_of([writer, stream(1, *reader)], log, incomplete)
    assert [violation.rule for violation in report.violations] == ["unknown value"]


def test_missing_stores_of_two_harts_have_no_order() -> None:
    """Either hart's missing store to a location may come first."""
    first = stream(
        0,
        f"li x6,0 = {X:#x}",
        f"li x8,0 = {Y:#x}",
        "li x5,1 = 1",
        "sw x5,0(x6)",
        "sw x5,0(x8)",
        "fence w,r",
        "lw x7,0(x6) = 1",
    )
    second = stream(
        1,
        f"li x6,0 = {X:#x}",
        f"li x8,0 = {Y:#x}",
        "li x5,2 = 2",
        "sw x5,0(x6)",
        "fence w,r",
        "lw x7,0(x8) = 0",
    )
    log = [word(X, 0, ev="init"), word(Y, 0, ev="init")]
    for streams in ([first, second], [second, first]):
        for hart, records in enumerate(streams):
            for record in records:
                record["hart"] = hart
        report = report_of(streams, [dict(e) for e in log], Options(complete=False))
        assert report.accepted, report.text()
        assert report.counts["stores not in the log"] == 3


@pytest.mark.parametrize(
    ("result", "written", "accepted"),
    [(0, 1, True), (1, 2, True), (9, 10, False), (0, 2, False), (1, 1, False)],
)
def test_amo_that_is_not_in_the_log(result: int, written: int, accepted: bool) -> None:
    """It reads what the location holds or what a missing store gives it."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6)")
    adder = stream(
        1,
        f"li x6,0 = {X:#x}",
        "li x7,1 = 1",
        f"amoadd.w x5,x7,(x6) = {result} -> {written}",
    )
    log = [word(X, 0, ev="init")]
    report = report_of([writer, adder], log, Options(complete=False))
    assert report.accepted == accepted, report.text()


@pytest.mark.parametrize(("written", "accepted"), [(1, True), (10, False)])
def test_amo_without_a_result_that_is_not_in_the_log(
    written: int, accepted: bool
) -> None:
    """With rd x0 it still writes what some value of the location gives."""
    adder = stream(
        0,
        f"li x6,0 = {X:#x}",
        "li x7,1 = 1",
        f"amoadd.w x0,x7,(x6) -> {written}",
    )
    report = report_of([adder], [word(X, 0, ev="init")], Options(complete=False))
    assert report.accepted == accepted, report.text()


@pytest.mark.parametrize(("second", "accepted"), [(0, False), (1, True)])
def test_amos_that_are_not_in_the_log_take_turns(second: int, accepted: bool) -> None:
    """Two of them cannot both add to the initial value."""
    streams = [
        stream(
            hart,
            f"li x6,0 = {X:#x}",
            "li x7,1 = 1",
            f"amoadd.w x5,x7,(x6) = {result} -> {result + 1}",
        )
        for hart, result in enumerate((0, second))
    ]
    report = report_of(streams, [word(X, 0, ev="init")], Options(complete=False))
    assert report.accepted == accepted, report.text()


def test_amo_at_an_unknown_address() -> None:
    """The logged event places it."""
    adder = stream(0, "li x7,1 = 1", "amoadd.w x5,x7,(x6) = 0 -> 1")
    adder[-1].update(mem_addr=0, mem_wmask=0, mem_wdata=0)
    amo = word(X, 1, ev="amo", hart=0, old=0, ver=1, order=1)
    report = report_of([adder], [word(X, 0, ev="init"), amo])
    assert report.accepted, report.text()


@pytest.mark.parametrize("options", MODES, ids=["full", "rvwmo"])
@pytest.mark.parametrize("destination", ["x5", "x0"])
@pytest.mark.parametrize(
    ("read", "accepted"), [(1, True), (0x200, True), (0x201, True), (0x900, False)]
)
def test_missing_amo_reads_a_peer_store_before_or_after_its_own(
    read: int, accepted: bool, destination: str, options: Options
) -> None:
    """A peer's missing store has no order against the AMO hart's own missing one.

    Hart 1 stores a byte and adds to its word, which hart 0 stores.  The add reads 1
    where hart 0's store comes after it, 0x200 where that store comes between the
    two, and 0x201 where it comes before the byte.
    """
    add = f"amoadd.w {destination},x7,(x6)"
    add += f" = {read:#x}" if destination == "x5" else ""
    peer = stream(0, f"li x6,0 = {X:#x}", "li x5,512 = 512", "sw x5,0(x6)")
    adder = stream(
        1,
        f"li x6,0 = {X:#x}",
        "li x7,1 = 1",
        "sb x7,0(x6)",
        f"{add} -> {read + 1:#x}",
    )
    log = [word(X, 0, ev="init")]
    report = report_of([peer, adder], log, replace(options, complete=False))
    assert report.accepted == accepted, report.text()
    assert report.counts["stores not in the log"] == 3


@pytest.mark.parametrize("options", MODES, ids=["full", "rvwmo"])
@pytest.mark.parametrize("peers", [1, 2, 3])
@pytest.mark.parametrize(
    ("read", "fence", "accepted"),
    [
        (0x0100, "fence w,w", True),
        (0x0101, "fence w,w", True),
        (0x0000, "fence w,w", True),
        (0x0001, "fence r,r", True),
        (0x0001, "fence w,w", False),
        (0x0001, "fence.tso", False),
        (0x0002, "fence r,r", False),
    ],
)
def test_missing_amo_keeps_the_order_that_its_value_needs(
    read: int, fence: str, accepted: bool, peers: int, options: Options
) -> None:
    """Its value places a peer's store between two of its own hart's, in one way.

    Hart 1 stores the first byte of a halfword and then the second, and hart 0 stores
    zero to both at once.  Only the second store, then one of hart 0's, then the first
    leaves 0x0001, which a fence between hart 1's stores forbids.  Any of hart 0's
    stores may be the one between them, so no single one has a place for certain.
    """
    rows = [f"li x6,0 = {X:#x}", "li x5,1 = 1", "sb x5,0(x6)", fence]
    rows += ["sb x5,1(x6)", f"amoadd.w x7,x0,(x6) = {read:#x} -> {read:#x}"]
    peer = stream(0, f"li x6,0 = {X:#x}", *["sh x0,0(x6)"] * peers)
    log = [word(X, 0, ev="init")]
    report = report_of([peer, stream(1, *rows)], log, replace(options, complete=False))
    assert report.accepted == accepted, report.text()


@pytest.mark.parametrize(
    ("amo", "operand", "written", "initial", "accepted"),
    [
        # A swap writes its operand, whatever it read.
        ("amoswap.w", 1, 1, None, True),
        ("amoswap.w", 1, 2, None, False),
        ("amoswap.w", 1, 2, (0x1, 0), False),
        # One value read gives each sum and each exclusive or.
        ("amoadd.w", 1, 1, (0x1, 0), True),
        ("amoadd.w", 1, 10, (0x1, 0), False),
        ("amoadd.w", 1, 0x501, (0x2, 0x500), True),
        ("amoadd.w", 1, 0x900, (0x2, 0x500), False),
        ("amoxor.w", 1, 1, (0x1, 0), True),
        ("amoxor.w", 1, 0, (0x1, 0), False),
        # An OR keeps the operand's bits, and an AND only those.
        ("amoor.w", 1, 5, None, True),
        ("amoor.w", 1, 4, None, False),
        ("amoand.w", 1, 1, None, True),
        ("amoand.w", 1, 2, None, False),
        # A minimum or maximum is the value read or the operand.
        ("amomax.w", 1, 0x7FFF_FFFF, None, True),
        ("amomax.w", 1, 0xFFFF_FFFF, None, False),
        ("amomaxu.w", 1, 0xFFFF_FFFF, None, True),
        ("amomin.w", 1, 0xFFFF_FFFF, None, True),
        ("amomin.w", 1, 2, None, False),
        ("amominu.w", 1, 0, None, True),
        ("amominu.w", 1, 2, None, False),
        # With no operand, what was read still bounds the value written.
        ("amomaxu.w", None, 9, (0xF, 5), True),
        ("amomaxu.w", None, 3, (0xF, 5), False),
        ("amoor.w", None, 7, (0xF, 5), True),
        ("amoor.w", None, 2, (0xF, 5), False),
    ],
)
def test_amo_without_a_result_writes_what_the_known_bytes_allow(
    amo: str,
    operand: int | None,
    written: int,
    initial: tuple[int, int] | None,
    accepted: bool,
) -> None:
    """With rd x0 an unknown byte frees only the bytes of the result that use it."""
    rows = [f"li x6,0 = {X:#x}"]
    if operand is not None:
        rows.append(f"li x7,{operand} = {operand}")
    adder = stream(0, *rows, f"{amo} x0,x7,(x6) -> {written:#x}")
    log = []
    if initial is not None:
        log = [word(X, initial[1], ev="init") | {"mask": initial[0]}]
    report = report_of([adder], log, Options(complete=False))
    assert report.accepted == accepted, report.text()


@pytest.mark.parametrize(
    ("starts", "line_bytes", "rules"),
    [
        ([X], 64, []),
        ([X, X + 32], 32, []),
        ([X], 32, ["lost cache-block operation"]),
        ([X + 32], 32, ["lost cache-block operation"]),
    ],
)
def test_home_line_size(starts: list[int], line_bytes: int, rules: list[str]) -> None:
    """A missing event of a block does not change the size that the home gave."""
    program = stream(0, f"li x6,0 = {X:#x}", "cbo.clean (x6)")
    log = [{"ev": "cmo", "op": "clean", "hart": 0, "addr": a} for a in starts]
    for options, opened in (
        (Options(), [home(line_bytes)]),
        (Options(line_bytes=line_bytes), [home(96 - line_bytes)]),
        (Options(line_bytes=line_bytes), []),
    ):
        report = report_of([program], opened + [dict(e) for e in log], options)
        assert [violation.rule for violation in report.violations] == rules


def test_home_line_size_is_not_inferred() -> None:
    """A cache-block operation needs the size from the log or the caller."""
    program = stream(0, f"li x6,0 = {X:#x}", "cbo.clean (x6)")
    clean: Record = {"ev": "cmo", "op": "clean", "hart": 0, "addr": X}
    for streams, log in (([program], []), ([program], [clean]), ([], [clean])):
        with pytest.raises(TraceError, match="the size of a home line is unknown"):
            report_of(streams, [dict(e) for e in log])
    upper = clean | {"addr": X + 32}
    with pytest.raises(TraceError, match=f"{X + 32:#x} is not the start of a line"):
        report_of([program], [home(64), upper])
    with pytest.raises(TraceError, match="lines of different sizes"):
        report_of([program], [home(64), home(32) | {"site": "other"}])


def test_block_zero_needs_the_home_line_size() -> None:
    """A block zero is a cache-block operation, so its log needs the size too."""
    program = stream(0, f"li x6,0 = {X:#x}", "cbo.zero (x6)")
    zeros = [
        word(address, 0, ev="store", op="zero", hart=0, ver=1) | {"mask": 0xFFFF_FFFF}
        for address in (X, X + 32)
    ]
    with pytest.raises(TraceError, match="the size of a home line is unknown"):
        report_of([program], [dict(event) for event in zeros])
    for options, opened in ((Options(), [home()]), (Options(line_bytes=64), [])):
        log = opened + [dict(event) for event in zeros]
        report = report_of([program], log, options)
        assert report.accepted, report.text()


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"line_bytes": 128}, "line_bytes is 32 or 64 in an open event of hart -1"),
        ({"line_bytes": 64, "hart": 0}, "line_bytes is 32 or 64 in an open event"),
        ({"store_wbuf": 2}, "store_wbuf is 0 or 1 in an open event of hart -1"),
        ({"store_wbuf": 1, "hart": 0}, "store_wbuf is 0 or 1 in an open event"),
    ],
)
def test_malformed_open_event(fields: Record, message: str) -> None:
    """Only the home has a line size, and only it or a write buffer marks the log."""
    event: Record = {"ev": "open", "schema": 1, "site": "home", "hart": -1}
    event |= {"n": 0, "t": 0} | fields
    with pytest.raises(TraceError, match=message):
        read_events([json.dumps(event)])


@pytest.mark.parametrize(
    ("result", "rules"), [(0xFFFF_FFFF_8000_0000, []), (0x8000_0000, ["extension"])]
)
def test_word_amo_result_is_sign_extended(result: int, rules: list[str]) -> None:
    """RV64 sign-extends what a word AMO read."""
    program = stream(
        0,
        f"li x6,0 = {X:#x}",
        "li x7,1 = 1",
        f"amoadd.w x5,x7,(x6) = {result:#x} -> 0x80000001",
    )
    amo = word(X, 0x8000_0001, ev="amo", hart=0, old=0x8000_0000, ver=1)
    report = report_of([program], [word(X, 0x8000_0000, ev="init"), amo])
    assert [violation.rule for violation in report.violations] == rules


@pytest.mark.parametrize(
    ("before", "samples", "value", "rules", "aside"),
    [
        # A squashed instruction with the tag may have read, but then one of the
        # reads must be this load's.
        ([], [1], 1, [], 0),
        ([], [0, 1], 0, [], 0),
        ([], [1], 0, ["sample"], 0),
        ([], [1, 1], 0, ["sample"], 0),
        # The load forwards from the hart's own store.
        (["li x7,5 = 5", "sw x7,0(x6)"], [1], 5, [], 1),
        # The load queue's cache holds the doubleword of an earlier load.
        (["lw x7,4(x6) = 0 @ 6 # 3"], [1], 0, [], 1),
    ],
)
def test_load_that_differs_from_the_reads_with_its_tag(
    before: list[str], samples: list[int], value: int, rules: list[str], aside: int
) -> None:
    """A load's tag names its cache reads, and it must have returned one of them."""
    writer = stream(0, f"li x6,0 = {X:#x}", "li x5,1 = 1", "sw x5,0(x6) @ 3 # 7")
    load = f"lw x5,0(x6) = {value} @ 9 # 9"
    reader = stream(1, f"li x6,0 = {X:#x}", *before, load)
    log = [word(X, 0, ev="init"), word(X + 4, 0, ev="init")]
    log.append(word(X, 1, ev="store", op="store", hart=0, ver=1, tag=7, t=4))
    if any(row.startswith("sw") for row in before):
        log.append(word(X, 5, ev="store", op="store", hart=1, ver=2, t=5))
    if any(row.startswith("lw") for row in before):
        other = word(X + 4, 0, ev="load", op="load", hart=1, v0=0, v1=1, tag=3)
        log.append(other | {"t": 6})
    read = {"ev": "load", "op": "load", "hart": 1, "v0": 0, "v1": 1, "tag": 9}
    log += [word(X, data, **read, t=7 + i) for i, data in enumerate(samples)]
    report = report_of([writer, reader], log)
    assert [violation.rule for violation in report.violations] == rules
    assert report.counts["loads without their sample"] == aside


READ = {"ev": "load", "op": "load", "hart": 0, "v0": 0, "v1": 0, "t": 6}
NOP = "addi x0,x0,0"


@pytest.mark.parametrize(
    ("reads", "rules"),
    [
        ([], ["sample"]),
        # A read with the tag, of another doubleword.
        ([word(Y, 2, tag=9, **READ)], ["sample"]),
        # A read that names the load, with another tag.
        ([word(X, 1, order=1, tag=8, **READ)], ["sample"]),
        ([word(X, 1, order=1, tag=9, **READ)], []),
        ([word(X, 1, tag=9, **READ)], []),
        # The load queue's cache may hold the doubleword of an earlier read.
        ([word(X + 4, 0, tag=3, **READ)], []),
    ],
    ids=["none", "elsewhere", "other-tag", "named", "tagged", "earlier"],
)
def test_load_needs_a_read_or_an_earlier_source(
    reads: list[Record], rules: list[str]
) -> None:
    """A load with a tag and a time cannot pass without a source for its value."""
    reader = stream(0, f"li x6,0 = {X:#x}", "lw x5,0(x6) = 1 @ 9 # 9")
    log = [word(X, 1, ev="init") | {"mask": 0xFF}, word(Y, 2, ev="init")]
    report = report_of([reader], log + [dict(event) for event in reads])
    assert [violation.rule for violation in report.violations] == rules


def test_load_that_retired_after_the_log_ends_needs_no_read() -> None:
    """A log that ends early lacks the reads of the loads that retired later."""
    reader = stream(0, f"li x6,0 = {X:#x}", "lw x5,0(x6) = 1 @ 9 # 9")
    init = word(X, 1, ev="init")
    report = report_of([reader], [dict(init)], Options(complete=False))
    assert report.accepted, report.text()
    report = report_of([reader], [dict(init)])
    assert [violation.rule for violation in report.violations] == ["sample"]


def test_load_that_forwards_only_some_of_its_bytes() -> None:
    """The bytes from memory need a read, though the rest come from a store."""
    hart = stream(
        0,
        f"li x6,0 = {X:#x}",
        "li x5,1 = 1",
        "sw x5,0(x6) @ 1 # 1",
        f"ld x7,0(x6) = {0x2_0000_0001:#x} @ 9 # 2",
    )
    init = word(X, 0x2_0000_0000, ev="init") | {"mask": 0xFF}
    rest = word(X, 0x2_0000_0000, **READ, tag=2) | {"mask": 0xF0}
    store = word(X, 1, ev="store", op="store", hart=0, ver=1, tag=1, t=12)
    report = report_of([hart], [dict(init), dict(rest), dict(store)])
    assert report.accepted, report.text()
    report = report_of([hart], [dict(init), dict(store)])
    assert [violation.rule for violation in report.violations] == ["sample"]


@pytest.mark.parametrize("setup", [f"li x6,0 = {X:#x}", NOP], ids=["known", "unknown"])
@pytest.mark.parametrize(
    ("reads", "rules"),
    [
        ([(1, 9)], []),
        ([(1, 8)], ["sample"]),
        ([(2, 9)], ["sample"]),
        ([(1, 9), (1, 9)], []),
        # Another tag, in either order.
        ([(1, 8), (1, 9)], ["sample"]),
        ([(1, 9), (1, 8)], ["sample"]),
        # Another value, in either order.
        ([(2, 9), (1, 9)], ["sample"]),
        ([(1, 9), (2, 9)], ["sample"]),
    ],
)
def test_every_read_that_names_a_load_is_its_own(
    reads: list[tuple[int, int]], rules: list[str], setup: str
) -> None:
    """A later read does not hide an earlier one that is not the load's.

    That holds as well for a load whose address only the reads give.
    """
    reader = stream(0, setup, "lw x5,0(x6) = 1 @ 9 # 9")
    log = [word(X, 1, ev="init"), word(X, 2, ev="write", src="dma", hart=-1, ver=1)]
    for data, tag in reads:
        version = int(data == 2)
        read = {**READ, "v0": version, "v1": version, "order": 1, "tag": tag}
        log.append(word(X, data, **read))
    report = report_of([reader], log)
    assert [violation.rule for violation in report.violations] == rules
    assert report.counts["inferred addresses"] == int(setup == NOP)


@pytest.mark.parametrize("setup", [f"li x6,0 = {X:#x}", NOP], ids=["known", "unknown"])
@pytest.mark.parametrize("complete", [True, False], ids=["all", "incomplete"])
@pytest.mark.parametrize(
    "row",
    [
        "lw x5,0(x6) = 1",
        "ld x5,0(x6) = 1",
        "lw x0,0(x6)",
        "ld x0,0(x6)",
        "lr.w x5,(x6) = 1",
        "0x32287",  # flw f5,0(x6)
    ],
)
@pytest.mark.parametrize(
    ("own", "tags", "accepted"),
    [
        (None, (8, 8), True),
        (None, (8, None), True),
        (None, (None, 8), True),
        (None, (8, 9), False),
        (None, (9, 8), False),
        (None, (8, None, 9), False),
        (9, (9, None), True),
        (9, (8, 8), False),
        (9, (None, 8), False),
    ],
)
def test_reads_that_name_a_load_have_one_tag(
    own: int | None,
    tags: tuple[int | None, ...],
    accepted: bool,
    row: str,
    complete: bool,
    setup: str,
) -> None:
    """The reads must agree on a tag even if the record does not give it."""
    reader = stream(0, setup, row)
    reader[-1].update({"t": 9} | ({} if own is None else {"tag": own}))
    log = [word(X, 1, ev="init") | {"mask": 0xFF}]
    for tag in tags:
        read = word(X, 1, **READ, order=1) | {"mask": 0xFF}
        read["op"] = "lr" if row.startswith("lr") else "load"
        log.append(read | ({} if tag is None else {"tag": tag}))
    rules = rules_of([reader], log, Options(complete=complete))
    assert rules == ([] if accepted else ["sample"])


@pytest.mark.parametrize("setup", [f"li x6,0 = {X:#x}", NOP], ids=["known", "unknown"])
def test_reads_that_name_a_load_without_a_value_agree(setup: str) -> None:
    """With rd x0 the reads that name a load must still give one value."""
    reader = stream(0, setup, "lw x0,0(x6) @ 9 # 9")
    log = [word(X, 1, ev="init"), word(X, 2, ev="write", src="dma", hart=-1, ver=1)]
    log.append(word(X, 1, **{**READ, "order": 1}))
    report = report_of([reader], [dict(event) for event in log])
    assert report.accepted, report.text()
    log.append(word(X, 2, **{**READ, "v0": 1, "v1": 1, "order": 1}))
    report = report_of([reader], log)
    assert [violation.rule for violation in report.violations] == ["sample"]


@pytest.mark.parametrize("setup", [f"li x6,0 = {X:#x}", NOP], ids=["known", "unknown"])
@pytest.mark.parametrize(
    "reads", [[(X, 0xF)], [(X, 0xF), (Y, 0xFF)], [(X, 0xF), (X + 4, 0xF)]]
)
def test_reads_that_name_a_load_have_all_its_bytes(
    reads: list[tuple[int, int]], setup: str
) -> None:
    """A read of a part of the load, or of another place, is not its own."""
    reader = stream(0, setup, "ld x5,0(x6) = 0 @ 9 # 9")
    log = [word(first, 0, ev="init") | {"mask": 0xFF} for first in (X, Y)]
    report = report_of([reader], log + [word(X, 0, **READ, order=1) | {"mask": 0xFF}])
    assert report.accepted, report.text()
    named = [word(first, 0, **READ, order=1) | {"mask": mask} for first, mask in reads]
    report = report_of([reader], [*map(dict, log), *named])
    assert [violation.rule for violation in report.violations] == ["sample"]


@pytest.mark.parametrize(
    ("mask", "before", "reads", "rules"),
    [
        (0xF, [], [], ["sample"]),
        (0xF, [], [word(X, 1, tag=9, **READ)], []),
        (0xF, ["li x5,1 = 1", "sw x5,0(x6)"], [], []),
        # Without a read mask the record shows no access.
        (0, [], [], []),
        # The base register shows that the load has no bytes in another page.
        (0x3, [], [], ["sample"]),
    ],
    ids=["read-mask", "covered", "forwarded", "no-mask", "half-mask"],
)
def test_load_to_x0_needs_a_read_or_a_source(
    mask: int, before: list[str], reads: list[Record], rules: list[str]
) -> None:
    """A load to x0 with a read mask needs a sample or a source like any other."""
    reader = stream(0, f"li x6,0 = {X:#x}", *before, "lw x0,0(x6) @ 9 # 9")
    reader[-1].update(mem_rmask=mask, mem_addr=X)
    log = [word(X, 1, ev="init")]
    if before:
        log.append(word(X, 1, ev="store", op="store", hart=0, ver=1))
    report = report_of([reader], log + [dict(event) for event in reads])
    assert [violation.rule for violation in report.violations] == rules


@pytest.mark.parametrize("dependency", [True, False], ids=["addr", "po"])
def test_vector_load_depends_on_its_address(dependency: bool) -> None:
    """A vector load cannot read before the load that gives its address."""
    writer = stream(
        0,
        f"li x6,0 = {X:#x}",
        f"li x8,0 = {Y:#x}",
        "li x5,1 = 1",
        "sw x5,0(x6)",
        "fence w,w",
        "sw x5,0(x8)",
    )
    address = ["xor x9,x5,x5 = 0", f"add x8,x8,x9 = {X:#x}"] if dependency else []
    reader = stream(
        1,
        f"li x6,0 = {Y:#x}",
        f"li x8,0 = {X:#x}",
        "vsetivli x0,2,e32,m1,ta,ma",
        "lw x5,0(x6) = 1",
        *address,
        "vle32.v v2,(x8)",
    )
    log = [word(X, 0, ev="init"), word(Y, 0, ev="init")]
    log.append(word(X, 1, ev="store", op="store", hart=0, ver=1))
    log.append(word(Y, 1, ev="store", op="store", hart=0, ver=1))
    log.append(word(Y, 1, ev="load", op="load", hart=1, v0=1, v1=1))
    old = {"ev": "read", "src": "vmu", "hart": 1, "addr": X, "mask": 0xFF, "data": 0}
    log.append(old | {"v0": 0, "v1": 0})
    report = report_of([writer, reader], log)
    assert report.accepted != dependency, report.text()


def test_vector_read_that_names_a_load_of_other_bytes() -> None:
    """A named read must have some of the load's bytes."""
    reader = stream(
        0, f"li x6,0 = {X:#x}", "vsetivli x0,2,e32,m1,ta,ma", "vle32.v v2,(x6)"
    )
    read: Record = {"ev": "read", "src": "vmu", "hart": 0, "order": 2}
    read |= {"addr": X + 32, "mask": 0xFF, "data": 0, "v0": 0, "v1": 0}
    with pytest.raises(TraceError, match="which does not access its bytes"):
        report_of([reader], [read])


def test_store_write_buffer_log_is_refused() -> None:
    """A write buffer merges stores, so they cannot be matched to instructions.

    Here two byte stores reach the L1D as one.
    """
    rows = [f"li x6,0 = {X:#x}", "li x5,1 = 1", "sb x5,0(x6)", "sb x5,1(x6)"]
    merged = word(X, 0x0101, ev="store", op="store", hart=0, ver=1, mask=3)
    assert not report_of([stream(0, *rows)], [dict(merged)]).accepted
    marker: Record = {"ev": "open", "schema": 1, "site": "w", "hart": -1}
    log = [marker | {"store_wbuf": 1}, dict(merged)]
    with pytest.raises(TraceError, match="the core has a store write buffer"):
        report_of([stream(0, *rows)], log)
    assert report_of([], log).accepted


def test_vector_elements_are_not_sign_extended() -> None:
    """The element of a vector load stays as it is, unlike a scalar load's result."""
    assert not parse_instruction("vle32.v v2,(x6)").signed
    assert parse_instruction("lw x5,0(x6)").signed


@pytest.mark.parametrize(
    ("machine", "loaded"), [(RVWMO, {0}), (without(1), {0, 1})], ids=["rvwmo", "no-r1"]
)
def test_later_store_waits_for_a_load_whose_address_is_not_known(
    machine: Machine, loaded: set[int]
) -> None:
    """A store cannot go before an earlier load of its bytes, however late it resolves.

    The load's address depends on an instruction fetch.
    """
    column = "ifetch x10,0(x9); add x12,x8,x10; lw x5,0(x12); ori x7,x0,1; sw x7,0(x8)"
    test = scratch("0:x9=c; 0:x8=x;", [column], "0:x5=1")
    found = outcomes(test.program, ("0:x5",), machine)
    assert {value for (value,) in found} == loaded


def test_a_cycle_past_the_search_limit_is_found() -> None:
    """Every search may start between two cycles, on no cycle."""
    graph = order_check._Graph()
    between = [graph.node(is_op=True) for _ in range(graph.SEARCHES + 1)]
    cycles = [[graph.node(is_op=True) for _ in range(size)] for size in (3, 2)]
    for cycle in cycles:
        for a, b in zip(cycle, cycle[1:] + cycle[:1]):
            graph.edge(a, b)
    for a, b in itertools.pairwise([cycles[0][0], *between, cycles[1][0]]):
        graph.edge(a, b)
    found = graph.cycle()
    assert found is not None
    assert sorted(op for op, _ in found) in cycles


@pytest.mark.parametrize("before", [True, False])
def test_a_cycle_of_one_operation_is_the_shortest(before: bool) -> None:
    """An operation can be on a cycle with only a set of orderings beside it."""
    graph = order_check._Graph()
    alone = [graph.node(is_op=True)] if before else []
    first, second = graph.node(is_op=True), graph.node(is_op=True)
    graph.edge(first, second, "a")
    graph.edge(second, first, "b")
    assert graph.cycle() == [(first, "a"), (second, "b")]
    alone = alone or [graph.node(is_op=True)]
    ordering = graph.node()
    graph.edge(alone[0], ordering, "c")
    graph.edge(ordering, alone[0], "d")
    assert graph.cycle() == [(alone[0], "c+d")]


# -- Addresses that the streams do not give ------------------------------------


def blank(records: list[Record], *places: int) -> list[Record]:
    """Take the address of the access out of some records."""
    for place in places:
        records[place].update(mem_addr=0, mem_wmask=0, mem_wdata=0)
    return records


def stored(address: int, data: int = 0, size: int = 4, **fields: object) -> Record:
    """Return the event of a store of hart 0, with other fields if they are given."""
    event: Record = {"ev": "store", "op": "store", "hart": 0, "addr": address}
    return event | {"mask": (1 << size) - 1, "data": data, **fields}


def torn(address: int, data: int, size: int) -> Record:
    """Return the event of hart 0's write of some bytes of a misaligned store."""
    event = stored(address, data, size, ev="write", src="ma")
    del event["op"]
    return event


def reached(
    name: str, block: int, line_bytes: int = 64, **fields: object
) -> list[Record]:
    """Return the events of hart 0's cache-block operation on a whole block."""
    if name == "zero":
        return [stored(block + i, 0, 32, op="zero", **fields) for i in (0, 32)]
    event: Record = {"ev": "cmo", "op": name, "hart": 0, **fields}
    return [event | {"addr": block + i} for i in range(0, 64, line_bytes)]


def rules_of(
    streams: Sequence[list[Record]],
    log: Sequence[Record],
    options: Options | None = None,
) -> list[str]:
    """Return the broken rules, and leave the log as it is."""
    violations = report_of(streams, [dict(event) for event in log], options).violations
    return [violation.rule for violation in violations]


INCOMPLETE = Options(complete=False)
# A page of virtual addresses, and one of physical addresses that is far from X.
VIRTUAL, FAR = 0x4000_1000, 0x9000_3000


@pytest.mark.parametrize("logged", [True, False], ids=["logged", "not-logged"])
@pytest.mark.parametrize(
    ("row", "shown", "problem"),
    [
        ("sw x7,8(x6)", {"mem_wmask": 0x3}, "has write mask 0x3 instead of 0xf"),
        ("sw x7,8(x6)", {"mem_wmask": 0xFF}, "has write mask 0xff instead of 0xf"),
        ("sw x7,8(x6)", {"mem_wmask": 0xF0}, "has write mask 0xf0 instead of 0xf"),
        ("sw x7,8(x6)", {"mem_wdata": 6}, "wrote 0x6 instead of 0x4030201"),
        ("sw x7,8(x6)", {"mem_addr": X + 12}, "is not at 0x8 in its page"),
        # Address translation changes the rest of the address.
        ("sw x7,8(x6)", {"mem_addr": 0x9000_3008}, ""),
        (
            "sw x7,8(x6)",
            {"mem_addr": 0x9000_3008, "mem_wdata": 6},
            "instead of 0x4030201",
        ),
        # fsw f7,8(x6): the stream does not show what f7 holds.
        ("0x732427", {"mem_addr": X + 8, "mem_wmask": 0xF, "mem_wdata": 6}, ""),
        ("0x732427", {"mem_addr": X + 8, "mem_wmask": 0x1}, "0x1 instead of 0xf"),
        (
            "sc.w x5,x7,(x6) = 0 -> 0x4030201",
            {"mem_wmask": 0x1},
            "mask 0x1 instead of 0xf",
        ),
        (
            "sc.w x5,x7,(x6) = 0 -> 0x4030201",
            {"mem_wdata": 6},
            "wrote 0x6 instead of 0x4030201",
        ),
        ("sc.w x5,x7,(x6) = 1 -> 0x4030201", {}, "has write mask 0xf instead of 0x0"),
        ("sc.w x5,x7,(x6) = 1 -> 0x4030201", {"mem_wmask": 0}, ""),
        (
            "amoswap.w x5,x7,(x6) = 0 -> 0x4030201",
            {"mem_wmask": 0x1},
            "mask 0x1 instead of 0xf",
        ),
        (
            "amoswap.w x0,x7,(x6) -> 0x4030201",
            {"mem_wmask": 0x3},
            "mask 0x3 instead of 0xf",
        ),
        (
            "amoswap.w x0,x7,(x6) -> 0x4030201",
            {"mem_wmask": 0xFF},
            "mask 0xff instead of 0xf",
        ),
        (
            "amoswap.w x0,x7,(x6) -> 0x4030201",
            {"mem_addr": X + 4},
            "is not at 0x0 in its page",
        ),
        ("lw x5,8(x6) = 0", {"mem_addr": X + 8, "mem_rmask": 0xF}, ""),
        (
            "lw x5,8(x6) = 0",
            {"mem_addr": X + 4, "mem_rmask": 0xF},
            "at 0x8 in its page",
        ),
        ("lw x5,8(x6) = 0", {"mem_wmask": 0xF}, "has write mask 0xf instead of 0x0"),
    ],
)
def test_record_fits_its_instruction(
    row: str, shown: Record, problem: str, logged: bool
) -> None:
    """The log has what the record shows, so only the instruction tells an error."""
    rows = [f"li x6,0 = {X:#x}", "li x7,0 = 0x807060504030201", "lr.w x8,(x6) = 0"]
    program = stream(0, *rows, row)
    record = program[-1]
    record.update(shown)
    log = [word(X, 0, ev="init") | {"mask": 0xFFFF_FFFF}]
    if logged and record["mem_wmask"]:
        kind = {"am": "amo", "sc": "sc"}.get(row[:2], "store")
        event = {"addr": record["mem_addr"], "mask": record["mem_wmask"]}
        event |= {"ev": kind, "hart": 0, "data": record["mem_wdata"]}
        others: dict[str, Record] = {"amo": {"old": 0}, "sc": {"ok": 1}}
        log.append(event | others.get(kind, {"op": "store"}))
    violations = report_of([program], log, Options(complete=logged)).violations
    if not problem:
        assert not violations
        return
    # Its event may then have no instruction.
    first = violations[0]
    assert first.axiom == "load value" and first.text.endswith(problem)
    assert first.rule == ("address" if "page" in problem else "store data")


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize(
    ("row", "below", "above"),
    [
        ("sd", 4, 4),
        ("sd", 1, 7),
        ("sd", 7, 1),
        ("sw", 2, 2),
        ("sw", 3, 1),
        ("sh", 1, 1),
    ],
)
def test_translated_store_across_a_page_is_an_error(
    row: str, below: int, above: int, known: bool
) -> None:
    """Its record has only the bytes in the upper page, whatever the log has."""
    data = 0x0807_0605_0403_0201 & (1 << 8 * (below + above)) - 1
    lower, first = data & (1 << 8 * below) - 1, X + 0x1000 - below
    setup = f"li x6,0 = {first:#x}" if known else NOP
    program = stream(0, setup, f"li x7,0 = {data:#x}", f"{row} x7,0(x6)")
    mask, upper = (1 << above) - 1, data >> 8 * below
    program[2].update(mem_addr=FAR, mem_wmask=mask, mem_wdata=upper)
    pieces = [torn(first, lower, below), torn(FAR, upper, above)]
    # An L1D store of just the bytes that the record shows would lose the others.
    part = stored(FAR, upper, above)
    logs = [[], pieces, pieces[:1], pieces[1:], [part], [part | {"order": 2}]]
    problem = f"has write mask {mask:#x} instead of {(1 << below + above) - 1:#x}"
    for log, options in itertools.product(logs, (*MODES, INCOMPLETE)):
        log = [dict(event) for event in log]
        violation = report_of([program], log, options).violations[0]
        assert violation.rule == "store data" and violation.text.endswith(problem)


@pytest.mark.parametrize("base", ["written", "in data", "in a word of data"])
@pytest.mark.parametrize(
    ("row", "below", "above"),
    [
        ("sd", 4, 4),
        ("sd", 1, 7),
        ("sd", 7, 1),
        ("sw", 2, 2),
        ("sw", 3, 1),
        ("sw", 1, 3),
        ("sh", 1, 1),
    ],
)
def test_store_of_all_bytes_across_a_page(
    row: str, below: int, above: int, base: str
) -> None:
    """Its record gives one address, which two translated pages do not have."""
    data = 0x0807_0605_0403_0201 & (1 << 8 * (below + above)) - 1
    setup = {"written": NOP, "in data": "sd x6,0(x8)"}.get(base, "sw x6,0(x8)")
    # The base register's page, and what the store is away from the end of the page.
    for page, moved, accepted in (
        (X, 0, True),
        (VIRTUAL, 0, False),
        (X + 0x1000, 0, False),
        (VIRTUAL, -8, True),
    ):
        held, first = (start + 0x1000 - below + moved for start in (page, X))
        rows = [f"li x8,0 = {Y:#x}", setup, f"li x7,0 = {data:#x}", f"{row} x7,0(x6)"]
        log = []
        if base == "written":
            rows[1] = f"li x6,0 = {held:#x}"
        else:
            size = 8 if base == "in data" else 4
            log = [stored(Y, held & (1 << 8 * size) - 1, size)]
        program = stream(0, *rows)
        if log:
            program[1]["mem_wdata"] = log[0]["data"]
        program[3]["mem_addr"] = first
        lower, upper = data & (1 << 8 * below) - 1, data >> 8 * below
        pieces = [torn(first, lower, below), torn(first + below, upper, above)]
        for options in (*MODES, INCOMPLETE):
            assert (not rules_of([program], [*log, *pieces], options)) == accepted
            for some in ([], pieces[:1], pieces) if not accepted else ():
                logged = [dict(event) for event in (*log, *some)]
                violation = report_of([program], logged, options).violations[0]
                assert violation.rule == "address"
                text = f"{row} crosses a page of translated addresses"
                assert violation.text.endswith(text)
        if accepted:
            assert rules_of([program], [*log, pieces[0]])


@pytest.mark.parametrize("first", [True, False], ids=["before", "after"])
@pytest.mark.parametrize("masked", [True, False], ids=["mask", "no mask"])
def test_store_across_pages_that_another_record_shows(
    masked: bool, first: bool
) -> None:
    """If one of its pages is elsewhere, the store has two addresses."""
    store = [f"li x6,0 = {X + 0xFFE:#x}", "sw x7,0(x6)"]
    pieces = [torn(X + 0xFFE, 0x201, 2), torn(X + 0x1000, 0x403, 2)]
    for page, address, accepted in (
        (0, X, True),
        (1, X + 0x1000, True),
        (0, FAR, False),
        (1, FAR, False),
        # This says nothing about the two pages.  But without a mask the store has
        # only its base register, which then gives no physical address.
        (2, FAR, masked),
    ):
        other = [f"li x9,0 = {X + 0x1000 * page + 0x800:#x}", "sw x0,0(x9)"]
        rows = [*other, *store] if first else [*store, *other]
        program = stream(0, "li x7,0 = 0x4030201", *rows)
        program[2 if first else 4]["mem_addr"] = address + 0x800
        if not masked:
            blank(program, 4 if first else 2)
        seen = stored(address + 0x800)
        log = [seen, *pieces] if first else [*pieces, seen]
        for options in (*MODES, INCOMPLETE):
            assert (not rules_of([program], log, options)) == accepted, (page, address)
            assert accepted or rules_of([program], [seen], options)


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize(
    ("row", "size", "place"),
    [
        ("sd", 8, 0),
        ("sd", 8, 0xFF8),
        ("sd", 8, 0xFF4),
        ("sw", 4, 0xFFC),
        ("sw", 4, 0x7F1),
        ("sh", 2, 0xFFE),
        ("sh", 2, 0xFFD),
        ("sb", 1, 0xFFF),
    ],
)
def test_translated_store_within_a_page(
    row: str, size: int, place: int, known: bool
) -> None:
    """A store that crosses no page has one address, whether it is aligned or not."""
    data = 0x0807_0605_0403_0201 & (1 << 8 * size) - 1
    setup = f"li x6,0 = {VIRTUAL + place:#x}" if known else NOP
    program = stream(0, setup, f"li x7,0 = {data:#x}", f"{row} x7,0(x6)")
    program[2]["mem_addr"] = FAR + place
    event = (torn if place % size else stored)(FAR + place, data, size)
    for options in (*MODES, INCOMPLETE):
        assert not rules_of([program], [event], options)
        for wrong in ({"data": data ^ 1}, {"addr": X + place}):
            assert rules_of([program], [event | wrong], options)


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize(
    ("row", "below", "above"),
    [
        ("ld", 4, 4),
        ("ld", 1, 7),
        ("ld", 7, 1),
        ("lw", 2, 2),
        ("lw", 3, 1),
        ("lhu", 1, 1),
    ],
)
def test_translated_load_across_a_page_is_not_judged(
    row: str, below: int, above: int, known: bool
) -> None:
    """Its record has the bytes in one page and does not tell where the others are."""
    first, data = X + 0x1000 - below, 0x0807_0605_0403_0201
    data &= (1 << 8 * (below + above)) - 1
    setup = f"li x6,0 = {first:#x}" if known else NOP
    program = stream(0, setup, f"{row} x5,0(x6) = {data:#x} @ 9 # 9")
    # The memory after the first page is not what the load returned.
    log = [word(X + 0xFF8, 0, ev="init") | {"mask": 0xFFFF}]
    for place, size in ((first, below), (FAR, above)):
        program[1].update(mem_addr=place, mem_rmask=(1 << size) - 1)
        report = report_of([program], [dict(event) for event in log])
        assert report.accepted, report.text()
        assert report.counts["loads without an address"] == 1
    # A record with all the bytes gives one address for them.
    program[1].update(mem_addr=first, mem_rmask=(1 << below + above) - 1)
    assert rules_of([program], log)


@pytest.mark.parametrize("known", [True, False], ids=["written", "in data"])
@pytest.mark.parametrize(
    ("row", "place", "shown", "mask", "accepted"),
    [
        # A load within a page has the address of its base register, whatever the mask.
        ("lw x5,0(x6) = 0", 0x140, 0x140, 0x1, True),
        ("lw x5,0(x6) = 0", 0x140, 0x224, 0x1, False),
        ("lw x5,0(x6) = 0", 0x140, 0x000, 0x3, False),
        ("ld x5,0(x6) = 0", 0x140, 0xFFC, 0xF, False),
        ("lhu x5,0(x6) = 0", 0x140, 0xFFF, 0x1, False),
        ("ld x5,0(x6) = 0", 0xFF8, 0x000, 0x1, False),
        # One that crosses into the next page may have the bytes in either page.
        ("lw x5,0(x6) = 0", 0xFFE, 0xFFE, 0x3, True),
        ("lw x5,0(x6) = 0", 0xFFE, 0x000, 0x3, True),
        ("ld x5,0(x6) = 0", 0xFF9, 0xFF9, 0x7F, True),
        ("ld x5,0(x6) = 0", 0xFF9, 0x000, 0x1, True),
        ("ld x5,0(x6) = 0", 0xFFF, 0x000, 0x7F, True),
        ("lhu x5,0(x6) = 0", 0xFFF, 0x000, 0x1, True),
        ("lw x5,8(x6) = 0", 0xFF6, 0x000, 0x3, True),
        # These have too few or too many of them, or do not begin where they must.
        ("lw x5,0(x6) = 0", 0xFFE, 0x000, 0x1, False),
        ("lw x5,0(x6) = 0", 0xFFE, 0x000, 0x7, False),
        ("lw x5,0(x6) = 0", 0xFFE, 0x000, 0xF, False),
        ("lw x5,0(x6) = 0", 0xFFE, 0x000, 0x6, False),
        ("lw x5,0(x6) = 0", 0xFFE, 0x002, 0x3, False),
        ("lw x5,0(x6) = 0", 0xFFE, 0xFFD, 0x7, False),
        ("lhu x5,0(x6) = 0", 0xFFF, 0x001, 0x1, False),
        # No other access crosses a page and shows only a part of what it read.
        ("lr.w x5,(x6) = 0", 0x140, 0x224, 0x1, False),
        ("lr.w x5,(x6) = 0", 0xFFC, 0x000, 0x1, False),
        ("amoadd.w x5,x0,(x6) = 0", 0xFFC, 0x000, 0x1, False),
        ("sw x0,0(x6)", 0xFFE, 0x000, 0x3, False),
    ],
)
def test_record_with_a_part_of_the_bytes_read(
    row: str, place: int, shown: int, mask: int, accepted: bool, known: bool
) -> None:
    """Only a load that crosses a page may have another address than its first byte's."""
    held = VIRTUAL + place
    rows = [f"li x8,0 = {Y:#x}", f"li x6,0 = {held:#x}" if known else "sd x6,0(x8)"]
    program = stream(0, *rows, row)
    program[1].update({} if known else {"mem_wdata": held})
    program[2].update(mem_wmask=0, mem_wdata=0, mem_addr=FAR + shown, mem_rmask=mask)
    log = [] if known else [stored(Y, held, 8)]
    for options in (*MODES, INCOMPLETE):
        rules = rules_of([program], log, options)
        assert rules[:1] == ([] if accepted else ["address"])


@pytest.mark.parametrize("swapped", [False, True], ids=["part first", "part last"])
@pytest.mark.parametrize("count", [1, 2, 3])
def test_part_of_a_load_shows_where_it_begins(count: int, swapped: bool) -> None:
    """Some bytes at the start of a page are the last ones of a word, or its first."""
    for offset, page in ((4, FAR), (-4, X)):
        rows = ["lw x5,0(x6) = 0", f"lw x5,{offset}(x6) = 0"]
        program = stream(0, *(rows[::-1] if swapped else rows))
        part, other = program[::-1] if swapped else program
        part.update(mem_addr=FAR, mem_rmask=(1 << count) - 1)
        starts = {(start + offset) % 0x1000 for start in (count - 4, 0)}
        for place in (*range(9), *range(0xFF8, 0x1000)):
            other.update(mem_addr=page + place, mem_rmask=0xF)
            assert (not rules_of([program], [])) == (place in starts), hex(place)


@pytest.mark.parametrize(
    ("held", "shown", "mask", "offset", "places", "wrong"),
    [
        # The upper page is that of the store, so its address is known.
        (0xFFE, FAR, 0x3, 8, [FAR + 6], [FAR + 8, X + 0x1006]),
        # The lower one tells nothing about it.
        (0xFFE, X + 0xFFE, 0x3, 8, [FAR + 6, X + 0x1006], [FAR + 8, X + 0x1008]),
        (0xFFE, X + 0xFFE, 0x3, -8, [X + 0xFF6], [X + 0xFF4, FAR + 0xFF6]),
        (0xFFE, FAR, 0x3, -8, [X + 0xFF6, FAR + 0xFF6], [X + 0xFF4]),
        # With all the bytes there is no sign of a translation, nor within one page.
        (0xFFE, X + 0xFFE, 0xF, 8, [X + 0x1006], [FAR + 6, X + 0x1008]),
        (0x940, X + 0x940, 0x3, 0x7C0, [X + 0x1100], [FAR + 0x100, X + 0x1102]),
        # One byte is enough.
        (0xFFD, FAR, 0x1, 9, [FAR + 6], [FAR + 8, X + 0x1006]),
        (0xFFD, X + 0xFFD, 0x7, 9, [FAR + 6, X + 0x1006], [FAR + 8, X + 0x1008]),
    ],
)
def test_part_of_a_load_is_a_sign_of_address_translation(
    held: int, shown: int, mask: int, offset: int, places: list[int], wrong: list[int]
) -> None:
    """A store without a mask then has only the place in a page of its register."""
    for setup in (f"li x6,0 = {X + held:#x}", NOP):
        rows = [setup, "lw x5,0(x6) = 0", f"sh x0,{offset}(x6)"]
        program = blank(stream(0, *rows), 2)
        program[1].update(mem_addr=shown, mem_rmask=mask)
        # If nothing else gives the register, the load may begin with the page that its
        # record shows, and then there is no sign of a translation.
        itself = {shown + offset} if setup == NOP and not shown % 0x1000 else set()
        for place in {*places, *wrong, FAR + offset, X + offset}:
            event = (torn if place % 2 else stored)(place, 0, 2)
            accepted = place in {*places, *itself}
            assert (not rules_of([program], [event])) == accepted, hex(place)


@pytest.mark.parametrize("last", [False, True], ids=["before", "after"])
@pytest.mark.parametrize(
    ("row", "shown", "places"),
    [
        # The load may begin with the page or with the four bytes before it.
        (NOP, {}, {0, -4}),
        # A store of the register shows some of its bits.
        ("sb x6,0(x8)", {"mem_wdata": 0}, {0}),
        ("sb x6,0(x8)", {"mem_wdata": 0xFC}, {-4}),
        ("sh x6,0(x8)", {"mem_wdata": 0x5000}, {0}),
        ("sh x6,0(x8)", {"mem_wdata": 0x5FFC}, {-4}),
        ("sw x6,0(x8)", {"mem_wdata": VIRTUAL}, {0}),
        ("sd x6,0(x8)", {"mem_wdata": VIRTUAL - 4}, {-4}),
        # So does another access through it.
        ("lw x7,16(x6) = 0", {"mem_addr": 16, "mem_rmask": 0xF}, {0}),
        ("lw x7,16(x6) = 0", {"mem_addr": 12, "mem_rmask": 0xF}, {-4}),
        ("sw x0,-8(x6)", {"mem_addr": -8}, {0}),
        ("sw x0,-8(x6)", {"mem_addr": -12}, {-4}),
        # Another such load may leave both places or one.
        ("ld x7,0(x6) = 0", {"mem_addr": 0, "mem_rmask": 0xF}, {0, -4}),
        ("ld x7,0(x6) = 0", {"mem_addr": -4, "mem_rmask": 0xF}, {-4}),
        ("ld x7,-4(x6) = 0", {"mem_addr": 0, "mem_rmask": 0xF}, {0}),
        ("ld x7,4(x6) = 0", {"mem_addr": 0, "mem_rmask": 0xF}, {-4}),
        # Here the records do not agree.
        ("ld x7,8(x6) = 0", {"mem_addr": 0, "mem_rmask": 0xF}, set()),
        ("lw x7,16(x6) = 0", {"mem_addr": 20, "mem_rmask": 0xF}, set()),
        ("sb x6,0(x8)", {"mem_wdata": 0xF8}, set()),
    ],
)
def test_other_records_tell_where_a_part_of_a_load_begins(
    row: str, shown: dict[str, int], places: set[int], last: bool
) -> None:
    """A later store without a mask is where the load began, and only there."""
    page, middle = FAR + 0x5000, [row, "ld x5,0(x6) = 0"]
    rows = [f"li x8,0 = {Y:#x}", *SIGN, *(middle[::-1] if last else middle)]
    program = blank(stream(0, *rows, "sw x0,0(x6)"), len(rows))
    part, other = program[3:5] if last else program[4:2:-1]
    part.update(mem_addr=page, mem_rmask=0xF)
    other.update(shown | {"mem_addr": page + shown.get("mem_addr", Y - page)})
    program[2]["mem_addr"] = FAR + 0x2800
    log = [SIGNED]
    if other["mem_wmask"]:
        size = int(str(other["mem_wmask"])).bit_count()
        address, data = int(str(other["mem_addr"])), int(str(other["mem_wdata"]))
        log.append(stored(address, data, size))
    for place, options in itertools.product(
        (0, -4, 4, 8, -8, 0x100), (*MODES, INCOMPLETE)
    ):
        rules = rules_of([program], [*log, stored(page + place)], options)
        assert (not rules) == (place in places), (hex(place), rules)
        # The report has nothing about a place that another record rules out.
        assert ("address" in rules) == (not places)


@pytest.mark.parametrize("other", ["lw x7,8(x8) = 0", NOP], ids=["two", "one"])
def test_part_of_a_load_in_the_first_physical_page(other: str) -> None:
    """The other access to its page then has the address that both of them give."""
    rows = [f"li x6,0 = {VIRTUAL - 4:#x}", f"li x8,0 = {VIRTUAL:#x}"]
    program = stream(0, *rows, "ld x5,0(x6) = 0", other, "sw x0,4(x8)")
    program[2].update(mem_addr=0, mem_rmask=0xF)
    if other != NOP:
        program[3].update(mem_addr=8, mem_rmask=0xF)
    options = Options(cached=(0, 1 << 32))
    for place, accepted in ((4, True), (0xC, False), (0x1004, False), (X + 4, False)):
        rules = rules_of([blank(program, 4)], [stored(place)], options)
        assert (not rules) == accepted, hex(place)


@pytest.mark.parametrize("place", [X, X + 0x1000])
def test_part_of_a_load_across_the_highest_virtual_address(place: int) -> None:
    """The page after the last one is page 0."""
    rows = [f"li x6,0 = {(1 << 64) - 4:#x}", "ld x5,0(x6) = 0"]
    program = stream(0, *rows, "sw x0,8(x6)", "sw x0,8(x0)")
    program[1].update(mem_addr=X, mem_rmask=0xF)
    log = [stored(X + 4), stored(place + 8)]
    assert (not rules_of([blank(program, 2, 3)], log)) == (place == X)


@pytest.mark.parametrize("page", [0, 1])
def test_load_of_all_bytes_across_a_page(page: int) -> None:
    """Its pages count as adjacent, also if another record shows one elsewhere."""
    rows = [f"li x6,0 = {X + 0xFFE:#x}", "lw x5,0(x6) = 0"]
    rows += [f"li x9,0 = {X + 0x1000 * page + 0x800:#x}", "sw x0,0(x9)"]
    program = stream(0, *rows)
    program[1].update(mem_addr=X + 0xFFE, mem_rmask=0xF)
    program[3]["mem_addr"] = FAR + 0x800
    log = [word(first, 0, ev="init") for first in (X + 0xFFC, X + 0x1000)]
    log.append(stored(FAR + 0x800))
    assert not rules_of([program], log)
    program[1]["rd_wdata"] = 1 << 16
    assert rules_of([program], log) == ["unknown value"]


@pytest.mark.parametrize("setup", [NOP, f"li x6,0 = {X:#x}"], ids=["unknown", "known"])
@pytest.mark.parametrize(
    "row", ["lw x5,0(x6) = 0", "sw x0,0(x6)", "amoadd.w x5,x0,(x6) = 0 -> 0"]
)
def test_record_of_a_trapped_access_shows_no_address(row: str, setup: str) -> None:
    """Nothing in it is compared with the base register or with another access."""
    program = blank(stream(0, setup, row, "sw x0,8(x6)"), 2)
    program[1].update(trap=1, rd_addr=0, rd_wdata=0, mem_addr=FAR + 0x10, mem_rmask=0xF)
    assert not rules_of([program], [stored(X + 8)])


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("page", [X, FAR], ids=["physical", "translated"])
@pytest.mark.parametrize(
    "row",
    ["addi x7,x7,1", "lw x7,0(x6)", "sc.w x7,x6,(x6)", "amoadd.w x7,x6,(x7)"],
)
def test_trapped_instruction_writes_no_register(
    row: str, page: int, known: bool
) -> None:
    """Its record may name one, which keeps its value all the same."""
    held, sign = (X + 8, ()) if page == X else (VIRTUAL + 0x3008, SIGN)
    setup = [f"li x7,0 = {held:#x}" if known else NOP, *sign]
    offsets, last = (-4, 4, 0), len(setup) + 3
    ends = [f"li x7,0 = {X + 0xFFC:#x}" if known else NOP, row, "sd x0,0(x7)"]
    pieces = [torn(X + 0xFFC, 0, 4), torn(X + 0x1000, 0, 4)]
    for value, options in itertools.product((0, held, VIRTUAL + 0xFFC), MODES):
        trapped = {"trap": 1, "rd_addr": 7, "rd_wdata": value}
        # It comes before the first access through x7, or after one or two of them.
        for count in range(3):
            rows = [f"sw x0,{offset}(x7)" for offset in offsets]
            rows.insert(count, row)
            program = blank(stream(0, *setup, *rows), len(setup) + count, last)
            program[len(setup) + count].update(trapped)
            log = [stored(page + 4), stored(page + 12)]
            stores = [r for r in program[len(setup) : last] if r["mem_wmask"]]
            for record, event in zip(stores, log, strict=True):
                record["mem_addr"] = event["addr"]
            if sign:
                program[2]["mem_addr"] = SIGNED["addr"]
                log.insert(0, SIGNED)
            for place in (page + 8, page + 0x108, X + 0x2008):
                rules = rules_of([program], [*log, stored(place)], options)
                assert (not rules) == (place == page + 8), hex(place)
        # A store whose record has the bytes in two pages is not translated.
        program = blank(stream(0, *ends), 1)
        program[1].update(trapped)
        program[2].update(mem_addr=X + 0xFFC, mem_wmask=0xFF)
        assert not rules_of([program], pieces, options)


@pytest.mark.parametrize("setup", [NOP, f"li x6,0 = {X:#x}"], ids=["unknown", "known"])
@pytest.mark.parametrize("mask", [0xF, 0xFF])
def test_record_of_a_vector_access_shows_no_base_register(
    mask: int, setup: str
) -> None:
    """The first element that it accessed may lie anywhere, also without translation."""
    rows = [setup, "vsetivli x0,2,e32,m1,ta,ma", "vle32.v v2,(x6)", "sw x0,8(x6)"]
    program = blank(stream(0, *rows), 3)
    program[2].update(mem_addr=FAR + 0x100, mem_rmask=mask)
    for address, accepted in ((X + 8, True), (X + 0x18, False), (FAR + 8, False)):
        rules = rules_of([program], [stored(address)])
        assert (not rules) == (accepted or setup == NOP), hex(address)


@pytest.mark.parametrize(
    ("shown", "judged"),
    [
        ([(0, X + 0xFF8)], True),
        ([(0, X + 0xFF8), (8, X + 0x1000)], True),
        ([(0, X + 0xFF8), (8, FAR)], False),
    ],
)
def test_access_across_a_page_without_a_mask(
    shown: list[tuple[int, int]], judged: bool
) -> None:
    """Its pages are adjacent unless the records show an address translation."""
    rows = [f"sw x0,{offset}(x6)" for offset, _ in shown]
    program = stream(0, *rows, "lw x5,6(x6) = 1")
    for record, (_, address) in zip(program, shown, strict=False):
        record["mem_addr"] = address
    log = [word(X + 0xFF8, 0, ev="init") | {"mask": 0xFFFF}]
    report = report_of([program], [*log, *(stored(address) for _, address in shown)])
    assert report.accepted != judged, report.text()
    assert report.counts["loads without an address"] == (not judged)


@pytest.mark.parametrize("offset", [0, 16, -16])
@pytest.mark.parametrize("row", ["sb", "sh", "sw", "sd"])
def test_translated_store_without_a_mask_near_the_end_of_a_page(
    row: str, offset: int
) -> None:
    """It is an error only if its last byte is in the next page, whatever its events."""
    size = {"sb": 1, "sh": 2, "sw": 4, "sd": 8}[row]
    for place in range(0x1000 - size, 0x1000):
        setup = f"li x6,0 = {VIRTUAL + place - offset:#x}"
        program = hidden(setup, f"{row} x0,{offset}(x6)")
        event = torn if place % size else stored
        log = [SIGNED, event(FAR + 0x2000 + place, 0, size)]
        if place == 0x1000 - size:
            assert not rules_of([program], log)
        else:
            assert rules_of([program], log[:1], INCOMPLETE) == ["address"]


def test_record_shows_only_the_data_that_it_has() -> None:
    """A record of a store tells of its data register, but not of its first value."""
    rows = [f"li x8,0 = {Y:#x}", "sw x0,0(x7)", "li x7,5 = 5", "sw x7,0(x8)"]
    program = blank(stream(0, *rows), 1)
    assert not rules_of([program], [stored(X), stored(Y, 5)])
    # Without a write mask it has no data.
    program = blank(stream(0, f"li x6,0 = {X:#x}", "sw x7,0(x6)"), 1)
    program[1].update(mem_addr=X, mem_rmask=0xF)
    for data in (0, 5):
        assert not rules_of([program], [stored(X, data)])


def test_unknown_registers_have_pages_of_their_own() -> None:
    """The page that one of them shows is not the one of a store through another."""
    program = stream(0, "sw x0,0(x9)", "sd x0,0(x6)", "sw x0,0(x9)")
    for record, address in zip(program, (FAR, X + 0xFFC, FAR), strict=True):
        record["mem_addr"] = address
    log = [stored(FAR), torn(X + 0xFFC, 0, 4), torn(X + 0x1000, 0, 4), stored(FAR)]
    assert not rules_of([program], log)
    # Through one register the pages are as far apart as the offsets.
    program[1]["insn"] = encode(parse_instruction("sd x0,-4(x9)"))
    assert "address" in rules_of([program], log)


@pytest.mark.parametrize("result", [0, 0x100])
def test_x0_is_the_same_base_register_throughout(result: int) -> None:
    """No record changes it, whatever result it gives with register 0."""
    program = blank(stream(0, *SIGN, "sw x0,8(x0)", "sw x0,8(x0)"), 2, 3)
    program[1]["mem_addr"] = SIGNED["addr"]
    program[2]["rd_wdata"] = result
    for place in (FAR + 8, FAR + 0x108, FAR + 0x1008):
        rules = rules_of([program], [SIGNED, stored(FAR + 8), stored(place)])
        assert (not rules) == (place == FAR + 8), hex(place)


def test_register_from_before_the_stream_has_one_value_in_all_records() -> None:
    """Two stores show other data for a register that nothing has written."""
    rows = [f"li x6,0 = {X:#x}", "sw x9,0(x6)", "sw x9,4(x6)"]
    for second, rules in ((1, []), (2, ["store data"])):
        program = stream(0, *rows)
        program[1]["mem_wdata"], program[2]["mem_wdata"] = 1, second
        log = [stored(X, 1), stored(X + 4, second)]
        assert rules_of([program], log) == rules


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize(
    ("row", "size", "offset"),
    [
        ("sd x6,0(x6)", 8, 0),
        ("sw x6,0(x6)", 4, 0),
        ("sh x6,0(x6)", 2, 0),
        ("sb x6,0(x6)", 1, 0),
        ("sd x6,16(x6)", 8, 16),
        ("sw x6,-4(x6)", 4, -4),
        ("sc.d x5,x6,(x6) = 0", 8, 0),
        ("sc.w x5,x6,(x6) = 0", 4, 0),
    ],
)
def test_translated_store_of_its_own_base_register(
    row: str, size: int, offset: int, known: bool
) -> None:
    """The address gives only the place in a page of the value that is stored."""
    setup = f"li x6,0 = {VIRTUAL:#x}" if known else NOP
    pair = row.startswith("sc")
    load = f"lr.{row[3]} x9,(x6) = 0" if pair else NOP
    full = (1 << 8 * size) - 1
    for moved, change in itertools.product((0, 0x40, 0x100, 0x3000), (0, 0x18, 0x2000)):
        first, data = FAR + moved + offset, (VIRTUAL ^ change) & full
        program = stream(0, setup, load, row)
        program[2].update(mem_addr=first, mem_wmask=(1 << size) - 1, mem_wdata=data)
        if pair:
            program[1].update(mem_addr=first, mem_rmask=(1 << size) - 1)
        event = stored(first, data, size)
        if pair:
            event |= {"ev": "sc", "ok": 1}
            del event["op"]
        shared = full & 0xFFF
        fits = not (moved ^ change) & shared
        if known:
            fits = moved % 0x1000 == 0 and data == VIRTUAL & full
        for options in (*MODES, INCOMPLETE):
            log = [stored(first, 0, 8, ev="init"), event]
            del log[0]["op"], log[0]["hart"]
            assert (not rules_of([program], log, options)) == fits, (moved, change)


@pytest.mark.parametrize("swapped", [False, True], ids=["data first", "address first"])
@pytest.mark.parametrize(("row", "size"), [("sb", 1), ("sh", 2), ("sw", 4), ("sd", 8)])
def test_store_data_and_an_address_show_the_same_register(
    row: str, size: int, swapped: bool
) -> None:
    """The place in a page must agree with as much of a register as a store shows."""
    data = VIRTUAL + 0x128 & (1 << 8 * size) - 1
    for place, accepted in (
        (0x0128, True),
        (0x2128, True),
        (0x0028, size == 1),
        (0x012C, False),
    ):
        rows = [f"{row} x9,0(x6)", "sw x0,0(x9)"]
        program = stream(0, f"li x6,0 = {X:#x}", *(rows[::-1] if swapped else rows))
        shown, based = program[1:][::-1] if swapped else program[1:]
        shown["mem_wdata"] = data
        based["mem_addr"] = FAR + place
        log = [stored(X, data, size), stored(FAR + place)]
        for options in (*MODES, INCOMPLETE):
            assert (not rules_of([program], log, options)) == accepted, hex(place)


@pytest.mark.parametrize("base", ["address", "address and data", "written"])
@pytest.mark.parametrize(
    ("shown", "offset", "place"),
    [
        # In a page that a record shows.
        ([(0, X + 0xFF8)], -8, X + 0xFF0),
        ([(0, X + 0xFF8), (8, FAR)], 12, FAR + 4),
        ([(0, X + 0xFF8), (8, FAR)], -8, X + 0xFF0),
        ([(8, FAR)], 16, FAR + 8),
        # In the next one.  Without a sign of address translation that is adjacent.
        ([(0, X + 0xFF8)], 8, X + 0x1000),
        ([(8, FAR)], 0, FAR - 8),
    ],
)
def test_records_show_the_address_of_an_access_without_a_mask(
    shown: list[tuple[int, int]], offset: int, place: int, base: str
) -> None:
    """Accesses with one base register are as far apart as their offsets in a page."""
    setup = {
        "address and data": "sd x6,0(x8)",
        "written": f"li x6,0 = {VIRTUAL + 0xFF8:#x}",
    }.get(base, NOP)
    rows = [f"li x8,0 = {Y:#x}", setup, *(f"sw x0,{at}(x6)" for at, _ in shown)]
    log = [word(place, 7, ev="init")]
    if base == "address and data":
        log.append(stored(Y, VIRTUAL + 0xFF8, 8))
    log += [stored(address) for _, address in shown]

    def after(row: str) -> list[Record]:
        program = stream(0, *rows, row)
        if base == "address and data":
            program[1]["mem_wdata"] = VIRTUAL + 0xFF8
        for record, (_, address) in zip(program[2:], shown, strict=False):
            record["mem_addr"] = address
        return blank(program, len(rows))

    # The register's value does not give a physical address.
    pages = {address // 0x1000 for _, address in shown}
    hidden = base != "address" and place // 0x1000 not in pages
    for value in (7, 6):
        program = after(f"lw x5,{offset}(x6) = {value}")
        report = report_of([program], [dict(event) for event in log])
        assert report.accepted == (hidden or value == 7), report.text()
        assert report.counts["loads without an address"] == hidden
    program = after(f"sw x0,{offset}(x6)")
    assert not rules_of([program], [*log, stored(place)])
    assert rules_of([program], [*log, stored(place + 64)])
    for wrong in ([], [stored(place ^ 0x5000)]):
        assert bool(rules_of([program], [*log, *wrong])) != hidden


@pytest.mark.parametrize("known", [True, False], ids=["written", "in data"])
@pytest.mark.parametrize("line_bytes", [32, 64])
@pytest.mark.parametrize(
    "row",
    [
        "sw x0,0(x6)",
        "amoadd.w x0,x0,(x6)",
        "amoadd.w x5,x0,(x6) = 0",
        "cbo.zero (x6)",
        "cbo.clean (x6)",
        "cbo.flush (x6)",
        "cbo.inval (x6)",
    ],
)
def test_translated_access_without_a_mask(
    row: str, line_bytes: int, known: bool
) -> None:
    """Its page is that of another access to the same virtual page, or not known."""
    rows = [f"li x6,0 = {VIRTUAL:#x}" if known else NOP, f"li x8,0 = {Y:#x}"]
    rows += [NOP if known else "sd x6,0(x8)"]
    log = [] if known else [stored(Y, VIRTUAL, 8)]

    def made(first: int) -> list[Record]:
        if row.startswith("cbo"):
            return reached(row[4:].split()[0], first, line_bytes)
        if row.startswith("amo"):
            return [word(first, 0, ev="amo", hart=0, old=0)]
        return [stored(first)]

    for page, address in ((0, FAR), (0x2000, X)):
        other = [f"li x9,0 = {VIRTUAL + page + 0x800:#x}", "sw x0,0(x9)"]
        program = blank(stream(0, *rows, *other, row), len(rows) + 2)
        program[2]["mem_wdata"] = 0 if known else VIRTUAL
        program[len(rows) + 1]["mem_addr"] = address + 0x800
        start = [home(line_bytes), *log, stored(address + 0x800)]
        right = report_of([program], [dict(e) for e in (*start, *made(FAR))])
        assert right.accepted, right.text()
        assert right.counts["inferred addresses"] == 1
        assert rules_of([program], [*start, *made(FAR + 0x40)])
        for wrong in ([], made(FAR + 0x5000)):
            assert bool(rules_of([program], [*start, *wrong])) == (page == 0)


LOW = "sw x0,0(x6)"


@pytest.mark.parametrize(
    ("rows", "places", "accepted"),
    [
        # Two accesses in one virtual page have one physical page.
        (["li x6", "sw x0,-8(x6)", "sw x0,-4(x6)"], [X + 0xFF0, X + 0xFF4], True),
        (["li x6", "sw x0,-8(x6)", "sw x0,-4(x6)"], [X + 0xFF0, FAR + 0xFF4], False),
        # Those in two of them have any two.
        (["li x6", LOW, "sw x0,8(x6)"], [X + 0xFF8, FAR], True),
        (["li x6", LOW, "sw x0,8(x6)"], [X + 0xFF8, FAR + 4], False),
        # A register that nothing shows may have any place in a page.
        ([NOP, "sw x0,0(x7)", "sw x0,8(x7)"], [X + 0xFF8, FAR], True),
        # After a write to the register the page is another one, but not the place in it.
        (["li x6", LOW, "li x6+", LOW], [X + 0xFF8, FAR + 0xFF8], True),
        (["li x6", LOW, "li x6+", LOW], [X + 0xFF8, FAR], False),
        # Without the sign of a translation the value is the address.
        (["li x6", LOW], [FAR + 0xFF8], True),
        (["no sign", "li x6", LOW], [FAR + 0xFF8], False),
    ],
)
def test_pages_that_no_record_shows(
    rows: list[str], places: list[int], accepted: bool
) -> None:
    """Stores without a mask are placed by their events and their place in a page."""
    address = X + 0x2000 if "no sign" in rows else X + 0x7000
    sign = [f"li x9,0 = {X + 0x2000:#x}", "sw x0,0(x9)"]
    value = {"li x6": VIRTUAL + 0xFF8, "li x6+": VIRTUAL + 0x4FF8, "no sign": 0}
    rows = [f"li x6,0 = {value[row]:#x}" if row in value else row for row in rows]
    program = stream(0, *sign, *rows)
    program[1]["mem_addr"] = address
    blank(program, *(i for i, row in enumerate(rows, 2) if row.startswith("sw")))
    log = [stored(address), *(stored(place) for place in places)]
    assert (not rules_of([program], log)) == accepted


# A store that shows an address translation of its hart, and its event.
SIGN = (f"li x9,0 = {VIRTUAL + 0x800:#x}", "sw x0,0(x9)")
SIGNED = stored(FAR + 0x2800)


def hidden(*rows: str) -> list[Record]:
    """Return the stream of a hart with an address translation, and no masks after it."""
    program = blank(stream(0, *SIGN, *rows), *range(2, 2 + len(rows)))
    program[1]["mem_addr"] = SIGNED["addr"]
    return program


@pytest.mark.parametrize("low", [False, True], ids=["nothing shown", "8 bits shown"])
@pytest.mark.parametrize(
    ("offsets", "places", "accepted"),
    [
        ([0, 4], [X + 0x120, X + 0x124], True),
        ([0, 4], [X + 0x120, X + 0x224], False),
        ([0, 4], [X + 0x120, X + 0x120], False),
        ([-4, 0x7FC], [X + 0x120, X + 0x920], True),
        ([-4, 0x7FC], [X + 0x120, X + 0x91C], False),
        # Two accesses in one virtual page have one physical page.
        ([0, 4], [X + 0x120, FAR + 0x124], False),
        # Those in two of them have any two.
        ([0, 8], [X + 0xFF8, FAR], True),
        ([0, 8], [X + 0xFF8, X], True),
        ([0, 8], [X + 0xFF8, FAR + 8], False),
        ([0, 8, 16], [X + 0xFF8, FAR, FAR + 8], True),
        ([0, 8, 16], [X + 0xFF8, FAR, X + 8], False),
        ([16, 8, 0], [X + 8, FAR, X + 0xFF8], False),
        ([-0x800, 0, 0x7F8], [X + 0x808, FAR + 8, FAR + 0x800], True),
        ([-0x800, 0, 0x7F8], [X + 0x808, FAR + 8, X + 0x800], False),
    ],
)
def test_unknown_register_has_one_place_in_a_page(
    offsets: list[int], places: list[int], accepted: bool, low: bool
) -> None:
    """Only the events show where the register points, and they must agree on it."""
    held = places[0] - offsets[0] & 0xFF
    rows = [f"li x8,0 = {Y:#x}", "sb x7,0(x8)" if low else NOP]
    program = hidden(*rows, *(f"sw x0,{offset}(x7)" for offset in offsets))
    log = [SIGNED]
    if low:
        program[3].update(mem_addr=Y, mem_wmask=1, mem_wdata=held)
        log.append(stored(Y, held, 1))
    stores = [stored(place) for place in places]
    for events in (stores, stores[::-1]):
        for options in (*MODES, INCOMPLETE):
            assert (not rules_of([program], [*log, *events], options)) == accepted
    if low:
        # The stored byte is a part of the register too.
        program[3]["mem_wdata"] = log[1]["data"] = held ^ 4
        assert rules_of([program], [*log, *stores])


@pytest.mark.parametrize("line_bytes", [32, 64])
@pytest.mark.parametrize("name", ["zero", "clean", "flush", "inval"])
def test_unknown_register_of_an_operation_has_one_place_in_a_page(
    name: str, line_bytes: int
) -> None:
    """The event of a cache-block operation gives a block, and a store its place."""
    log = [home(line_bytes), SIGNED, *reached(name, X + 0x100, line_bytes)]
    for offset, inside in ((4, range(0x104, 0x144, 4)), (-8, range(0xF8, 0x138, 4))):
        program = hidden(f"cbo.{name} (x7)", f"sw x0,{offset}(x7)")
        for place in range(0xE0, 0x160, 4):
            assert (not rules_of([program], [*log, stored(X + place)])) == (
                place in inside
            ), hex(place)
        # It is certain that both are in one page.
        for place in (FAR + 0x110, X + 0x210):
            assert rules_of([program], [*log, stored(place)])
    # Two operations through the register have one block.
    program = hidden(f"cbo.{name} (x7)", "cbo.clean (x7)")
    for block, accepted in (
        (X + 0x100, True),
        (X + 0x140, False),
        (FAR + 0x100, False),
    ):
        events = [*log, *reached("clean", block, line_bytes)]
        assert (not rules_of([program], events)) == accepted


def test_store_and_an_operation_on_the_last_block_of_a_page() -> None:
    """Whether the store is in the same page depends on its place in the block."""
    program = hidden("cbo.clean (x7)", "sw x0,8(x7)")
    log = [home(), SIGNED, *reached("clean", X + 0xFC0)]
    for place in range(0xFC8, 0x1008, 4):
        for page in (X, FAR):
            store = stored(page + place - 0x1000 * (place >= 0x1000))
            accepted = page == X or place >= 0x1000
            assert (not rules_of([program], [*log, store])) == accepted, hex(place)
    # One through another register can have made an event in another page.
    program = hidden("cbo.clean (x7)", "sw x0,8(x7)", "sw x0,0(x8)")
    for places, accepted in (
        ((FAR + 0xFD0, X + 0xFCC), True),
        ((X + 0xFCC, FAR + 0xFD0), True),
        ((FAR + 0xFD0, FAR + 0xFCC), False),
    ):
        stores = [stored(place) for place in places]
        assert (not rules_of([program], [*log, *stores])) == accepted, places


def test_bytes_next_to_each_other_at_an_unknown_place() -> None:
    """Only at the end of a page can the second one have another physical page."""
    program = hidden("sb x0,0(x7)", "sb x0,1(x7)")
    for first, second, accepted in (
        (0xFFE, X + 0xFFF, True),
        (0xFFE, FAR + 0xFFF, False),
        (0xFFF, X + 0x1000, True),
        (0xFFF, FAR, True),
        (0xFFF, FAR + 1, False),
    ):
        log = [SIGNED, stored(X + first, size=1), stored(second, size=1)]
        assert (not rules_of([program], log)) == accepted, (first, second)


@pytest.mark.parametrize(
    ("offset", "accepted"), [(-2, False), (0, False), (2, True), (64, True)]
)
def test_store_near_the_last_block_of_an_unknown_page(
    offset: int, accepted: bool
) -> None:
    """Without an event it must lie in the next page, about which nothing is known."""
    program = hidden("cbo.clean (x7)", f"sh x0,{offset}(x7)")
    log = [home(), SIGNED, *reached("clean", X + 0xFC0)]
    for options in MODES:
        assert (not rules_of([program], log, options)) == accepted
    assert not rules_of([program], log, INCOMPLETE)


def test_load_through_an_unknown_register_has_its_place_in_a_page() -> None:
    """The event of a store, or a read that names a load, shows where others read."""
    program = hidden("sw x0,0(x7)", "lw x5,4(x7) = 7")
    log = [word(FAR + 0x124, 7, ev="init"), SIGNED, stored(FAR + 0x120)]
    assert not rules_of([program], log)
    program[3]["rd_wdata"] = 6
    assert rules_of([program], log) == ["unknown value"]
    program = hidden("lw x5,0(x7) = 0", "lw x5,8(x7) = 0")
    for places, accepted in (
        ((X + 0x120, X + 0x128), True),
        ((X + 0x120, X + 0x228), False),
        ((X + 0x120, FAR + 0x128), False),
        ((X + 0xFF8, FAR), True),
    ):
        reads = [READ | word(a, 0, order=i) for i, a in enumerate(places, start=2)]
        assert (not rules_of([program], [SIGNED, *reads])) == accepted, places


def test_unknown_places_in_a_page_are_as_good_as_some_place() -> None:
    """A trace is accepted if and only if one place of its register explains it."""
    rng, seen = random.Random(0), Counter[bool]()
    for _ in range(60):
        held = rng.choice((0, 0x3C, 0x120, 0xFC0, 0xFF4, 0xFFC))
        pages, rows, log = (
            [rng.choice((X, FAR)) for _ in range(2)],
            [],
            [home(), SIGNED],
        )
        for _ in range(rng.randint(2, 4)):
            name, offset = (
                rng.choice(("clean", "sw", "sh", "sw")),
                rng.choice((0, 4, 8)),
            )
            size = {"sw": 4, "sh": 2}.get(name, 0)
            place = held + (offset if size else 0)
            address = pages[place // 0x1000] + place % 0x1000
            if rng.random() < 0.15:
                address += rng.choice((4, 64, 0x1000))
            rows.append(f"{name} x0,{offset}(x7)" if size else f"cbo.{name} (x7)")
            if rng.random() < 0.1:
                continue
            block = address // 64 * 64
            log += [stored(address, size=size)] if size else reached(name, block)
        places = {0x800}
        for event in log[2:]:
            first = int(str(event["addr"]))
            near = range(64) if event["ev"] == "cmo" else (0, -4, -8)
            places |= {(first + offset) % 0x1000 for offset in near}

        def accepted(setup: str) -> bool:
            """Whether the trace is, with this instruction in front of the others."""
            return not rules_of([hidden(setup, *rows)], log)

        some = any(accepted(f"li x7,0 = {0x5000_0000 + place:#x}") for place in places)
        assert accepted(NOP) == some, (rows, log)
        seen[some] += 1
    assert min(seen[True], seen[False]) > 15, seen


def test_virtual_page_with_two_physical_ones() -> None:
    """If the records show two pages for an access, either may be right."""
    rows = [f"li x6,0 = {VIRTUAL:#x}", "sw x0,0(x6)", "sw x0,4(x6)", "sw x0,8(x6)"]
    program = blank(stream(0, *rows), 3)
    program[1]["mem_addr"], program[2]["mem_addr"] = FAR, X + 4
    log = [stored(FAR), stored(X + 4)]
    for place, accepted in ((FAR + 8, True), (X + 8, True), (X + 12, False)):
        assert (not rules_of([program], [*log, stored(place)])) == accepted
    # A translation on one hart says nothing about another one.
    other = blank(stream(1, f"li x6,0 = {X:#x}", "sw x0,12(x6)"), 1)
    log.append(stored(FAR + 8))
    for place, accepted in ((X + 12, True), (X + 0x500C, False)):
        events = [*log, stored(place, hart=1)]
        assert (not rules_of([program, other], events)) == accepted


@pytest.mark.parametrize(
    ("place", "size"),
    # Eight registers are the most that an access can have.
    [(0x100, 16), (0xFF8, 16), (0xF80, 128), (0xF88, 128)],
)
def test_translated_vector_store(place: int, size: int) -> None:
    """The pages of a vector store that may cross into another one are not known."""
    rows = [f"li x6,0 = {VIRTUAL + place:#x}", "sw x0,0(x6)"]
    rows += ["vsetivli x0,4,e32,m1,ta,ma", "vse32.v v2,(x6)"]
    program = stream(0, *rows)
    program[1]["mem_addr"] = X + place
    if size == 128:
        program[3]["insn"] = 0xE283_0427  # vs8r.v v8,(x6)
    across = place + size > 0x1000
    pieces = [X + place + i for i in range(0, size, 8)]
    if across:
        pieces[-1] = FAR
    log = [stored(X + place)]
    log += [
        word(first, 0, ev="write", src="vmu", hart=0, order=3) | {"mask": 0xFF}
        for first in pieces
    ]
    assert not rules_of([program], log)
    assert bool(rules_of([program], log[:-1])) != across


@pytest.mark.parametrize("complete", [True, False])
def test_log_without_a_stream_is_checked_on_its_own(complete: bool) -> None:
    """A read of a value that no store left is an error in the log itself."""
    read: Record = {"ev": "load", "op": "load", "hart": 0, "v0": 1, "v1": 1}
    options = Options(complete=complete)
    for value, rules in ((1, []), (2, ["unknown value"])):
        log = [stored(X, 1), word(X, value, **read)]
        assert rules_of([], log, options) == rules


@pytest.mark.parametrize("options", [Options(), INCOMPLETE], ids=["all", "incomplete"])
@pytest.mark.parametrize(
    ("tags", "accepted"),
    [
        ((None, None), True),
        ((8, 9), True),
        ((8, None), True),
        ((None, 8), True),
        # The first store's only event became visible after the second store's.
        ((9, 8), False),
        ((9, 9), False),
    ],
)
def test_known_store_leaves_an_earlier_one_its_event(
    tags: tuple[int | None, int | None], accepted: bool, options: Options
) -> None:
    """The older event goes to the earlier store, whose address is not known."""
    rows = [f"li x8,0 = {X:#x}", "li x7,1 = 1", "sw x7,0(x6) # 8", "sw x7,0(x8)"]
    log = [stored(X, 1) | ({} if tag is None else {"tag": tag}) for tag in tags]
    report = report_of([blank(stream(0, *rows), 2)], log, options)
    assert report.accepted == accepted, report.text()
    if accepted:
        assert report.counts["stores"] == 2 and not report.counts["unattributed"]


@pytest.mark.parametrize("unknown", [2, 4], ids=["older", "younger"])
def test_load_between_two_equal_stores_tells_them_apart(unknown: int) -> None:
    """The store before the load has the older event, whichever address is known."""
    rows = [f"li x8,0 = {X:#x}", "li x7,1 = 1", "sw x7,0(x8)", "lw x9,0(x8) = 2"]
    rows.append("sw x7,0(x8)")
    rows[unknown] = "sw x7,0(x6)"
    peer = stream(1, f"li x6,0 = {X:#x}", "li x7,2 = 2", "sw x7,0(x6)")
    load = word(X, 2, ev="load", op="load", hart=0, v0=2, v1=2)
    log = [word(X, 0, ev="init"), stored(X, 1), stored(X, 2, hart=1), load]
    log.append(stored(X, 1))
    assert not rules_of([blank(stream(0, *rows), unknown), peer], log)
    # Once both stores are before the load, it cannot read what came between them.
    rows[3], rows[4] = rows[4], rows[3]
    unknown = rows.index("sw x7,0(x6)")
    assert rules_of([blank(stream(0, *rows), unknown), peer], log) == ["CoWR"]


@pytest.mark.parametrize("name", ["zero", "clean", "flush", "inval"])
@pytest.mark.parametrize(
    ("blocks", "accepted"),
    [
        ([(X, {}), (Y, {})], True),
        ([(X, {}), (X, {})], True),
        # The first event names the second operation, so the first has the other one.
        ([(Y, {"order": 1}), (X, {})], True),
        ([(X, {}), (Y, {"order": 1})], True),
        ([(X, {"order": 0}), (Y, {"order": 1})], True),
        ([(Y, {"order": 1}), (X, {"order": 1})], False),
        ([(X, {}), (Y, {}), (X + 0x200, {})], False),
    ],
)
def test_unknown_blocks_go_to_the_operations_that_can_have_reached_them(
    blocks: list[tuple[int, Record]], accepted: bool, name: str
) -> None:
    """No operation takes the block that another one alone can have reached."""
    program = stream(0, f"cbo.{name} (x6)", f"cbo.{name} (x8)")
    for line_bytes in (32, 64):
        log = [home(line_bytes)]
        for start, fields in blocks:
            log += reached(name, start, line_bytes, **fields)
        for options in (Options(), INCOMPLETE):
            assert bool(rules_of([program], log, options)) != accepted


@pytest.mark.parametrize(("tags", "accepted"), [((9, 5), True), ((5, 5), False)])
def test_unknown_blocks_go_to_the_operations_with_their_tag(
    tags: tuple[int, int], accepted: bool
) -> None:
    """The second cbo.zero has a tag, and the first may have any."""
    program = stream(0, "cbo.zero (x6)", "cbo.zero (x8) # 9")
    log = [home(), *reached("zero", Y, tag=tags[0]), *reached("zero", X, tag=tags[1])]
    assert bool(rules_of([program], log)) != accepted


@pytest.mark.parametrize("options", [Options(), INCOMPLETE], ids=["all", "incomplete"])
@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("name", ["zero", "clean", "flush", "inval"])
@pytest.mark.parametrize("line_bytes", [32, 64])
def test_operation_reaches_all_of_the_block_that_an_event_gives(
    line_bytes: int, name: str, known: bool, options: Options
) -> None:
    """It needs the rest of its block just as if its record gave the address."""
    program = stream(0, f"li x6,0 = {X + 40:#x}" if known else NOP, f"cbo.{name} (x6)")
    events = reached(name, X, line_bytes, order=1)
    assert not rules_of([program], [home(line_bytes), *events], options)
    for one in events if len(events) > 1 else []:
        for event in (one, {k: v for k, v in one.items() if k != "order"}):
            rules = rules_of([program], [home(line_bytes), event], options)
            what = "store" if name == "zero" else "cache-block operation"
            assert rules == ([f"lost {what}"] if options.complete else [])


@pytest.mark.parametrize(
    "options",
    [Options(inval_as_flush=True), Options(complete=False, inval_as_flush=True)],
    ids=["all", "incomplete"],
)
@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("ordered", [True, False], ids=["ordered", "unordered"])
@pytest.mark.parametrize("line_bytes", [32, 64])
def test_cbo_inval_accepts_flush_events(
    line_bytes: int, ordered: bool, known: bool, options: Options
) -> None:
    """With inval_as_flush, cbo.inval expects flush events and rejects raw inval."""
    program = stream(0, f"li x6,0 = {X + 40:#x}" if known else NOP, "cbo.inval (x6)")
    fields = {"order": 1} if ordered else {}
    events = reached("flush", X, line_bytes, **fields)
    assert rules_of([program], [home(line_bytes), *events], options) == []
    raw_inval = reached("inval", X, line_bytes, **fields)
    assert "phantom store" in rules_of(
        [program], [home(line_bytes), *raw_inval], options
    )
    if line_bytes == 32:
        for half in events:
            rules = rules_of([program], [home(line_bytes), half], options)
            assert rules == (["lost cache-block operation"] if options.complete else [])


@pytest.mark.parametrize(
    "options",
    [Options(inval_as_flush=True), Options(complete=False, inval_as_flush=True)],
    ids=["all", "incomplete"],
)
@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("ordered", [True, False], ids=["ordered", "unordered"])
@pytest.mark.parametrize(
    "kinds",
    [("flush", "inval"), ("inval", "flush")],
    ids=["flush-inval", "inval-flush"],
)
def test_cbo_inval_refuses_mixed_flush_and_inval_split(
    kinds: tuple[str, str], ordered: bool, known: bool, options: Options
) -> None:
    """One cbo.inval cannot claim one 32-byte line as flush and the other as inval."""
    program = stream(0, f"li x6,0 = {X + 40:#x}" if known else NOP, "cbo.inval (x6)")
    fields = {"order": 1} if ordered else {}
    mixed = [
        reached(kinds[0], X, 32, **fields)[0],
        reached(kinds[1], X, 32, **fields)[1],
    ]
    rules = rules_of([program], [home(32), *mixed], options)
    assert "phantom store" in rules


@pytest.mark.parametrize(
    "options",
    [Options(inval_as_flush=True), Options(complete=False, inval_as_flush=True)],
    ids=["all", "incomplete"],
)
@pytest.mark.parametrize("line_bytes", [32, 64])
def test_cbo_inval_flush_events_enforce_flush_semantics_and_base_sharing(
    line_bytes: int, options: Options
) -> None:
    """With inval_as_flush, cbo.inval preserves dirty stores and shares unknown bases."""
    rows = [f"li x6,0 = {X:#x}", "li x7,1 = 1", "sw x7,0(x6)", "cbo.inval (x6)"]
    log = [
        home(line_bytes),
        word(X, 0, ev="init"),
        stored(X, 1),
        *reached("flush", X, line_bytes),
    ]
    assert rules_of([stream(0, *rows, "lw x5,0(x6) = 1")], log, options) == []
    assert rules_of([stream(0, *rows, "lw x5,0(x6) = 0")], log, options) == ["CoWR"]

    # Deferred cbo.inval under incomplete log also preserves the dirty store.
    if not options.complete:
        deferred_log = [home(line_bytes), word(X, 0, ev="init"), stored(X, 1)]
        assert (
            rules_of([stream(0, *rows, "lw x5,0(x6) = 1")], deferred_log, options) == []
        )
        assert rules_of(
            [stream(0, *rows, "lw x5,0(x6) = 0")], deferred_log, options
        ) == ["CoWR"]

    # An unknown base register shared with a store pins both to the same block.
    shared = blank(stream(0, "cbo.inval (x6)", "sw x0,0(x6)"), 1)
    for place, accepted in ((X, True), (X + 0x18, True), (Y + 0x18, False)):
        events = [home(line_bytes), *reached("flush", X, line_bytes), stored(place)]
        assert (not rules_of([shared], events, options)) == accepted, hex(place)


@pytest.mark.parametrize("bases", [("x6", "x8"), ("x8", "x6")])
@pytest.mark.parametrize("name", ["zero", "clean", "flush", "inval"])
def test_block_of_an_operation_does_not_give_the_place_in_it(
    name: str, bases: tuple[str, str]
) -> None:
    """The store may be anywhere in the block that its base register had.

    The other operation reached a block outside the checked range.
    """
    rows = [*(f"cbo.{name} ({base})" for base in bases), "sw x0,0(x6)"]
    program = blank(stream(0, *rows), 2)
    for place, accepted in ((X, True), (X + 0x18, True), (Y + 0x18, False)):
        log = [home(), *reached(name, X), stored(place)]
        for options in (Options(), INCOMPLETE):
            assert (not rules_of([program], log, options)) == accepted, hex(place)


def test_register_from_before_the_stream_has_one_value() -> None:
    """Accesses with one base register are as far apart as their offsets."""
    rows = ["sw x0,0(x6)", "sw x0,4(x6)", "cbo.clean (x6)"]
    program = blank(stream(0, *rows), 0, 1)
    clean = reached("clean", X)
    assert not rules_of([program], [home(), stored(X), stored(X + 4), *clean])
    for wrong in (
        [stored(X), stored(X + 8), *clean],
        [stored(Y), stored(Y + 4), *clean],
        [stored(X), stored(X + 4), *reached("clean", Y)],
    ):
        assert rules_of([program], [home(), *wrong])
    # The stream may write the register later.
    rows.insert(1, f"li x6,0 = {Y:#x}")
    log = [home(), stored(X), stored(Y + 4), *reached("clean", Y)]
    assert not rules_of([blank(stream(0, *rows), 0)], log)


@pytest.mark.parametrize("options", [Options(), INCOMPLETE], ids=["all", "incomplete"])
@pytest.mark.parametrize(
    ("row", "first", "sizes"),
    [
        ("sh", X + 7, (1, 1)),
        ("sw", X + 6, (2, 2)),
        ("sw", X + 29, (3, 1)),
        ("sd", X + 28, (4, 4)),
        ("sd", X + 7, (1, 7)),
        ("sd", X + 58, (6, 2)),
    ],
)
def test_misaligned_store_at_an_unknown_address(
    row: str, first: int, sizes: tuple[int, int], options: Options
) -> None:
    """Its two writes give the address, whether they name it or not."""
    size, data = sum(sizes), 0x8877_6655_4433_2211
    data &= (1 << 8 * size) - 1
    writer = blank(stream(0, f"li x7,0 = {data:#x}", f"{row} x7,0(x6)"), 1)

    def piece(low: int, high: int, change: int = 0, **fields: object) -> Record:
        """Return the write of the bytes from one offset to another."""
        value = (data << 8 >> 8 * (low + 1) ^ change) & (1 << 8 * (high - low)) - 1
        event = stored(first + low, value, high - low, **fields)
        return {k: v for k, v in event.items() if k != "op"} | {
            "ev": "write",
            "src": "ma",
        }

    cut = sizes[0]
    for names in itertools.product(({}, {"order": 1}), repeat=2):
        log = [piece(0, cut, **names[0]), piece(cut, size, **names[1])]
        for both in (log, log[::-1]):
            report = report_of([writer], [dict(event) for event in both], options)
            assert report.accepted, report.text()
            assert report.counts["inferred addresses"] == 1
            assert not report.counts["unattributed"]
        for wrong in (
            # Another value, a byte too many, another place, or a write too many.
            [piece(0, cut, change=1, **names[0]), log[1]],
            [log[0], piece(cut, size, change=1, **names[1])],
            [piece(-1, cut, **names[0]), log[1]],
            [log[0], piece(cut, size + 1, **names[1])],
            [log[0], log[1] | {"addr": first + cut + 64}],
            [*log, log[0]],
            [*log, log[1]],
        ):
            assert rules_of([writer], wrong, options)
        # A write that is missing is an error only in a complete log.
        for event in log:
            assert bool(rules_of([writer], [event], options)) == options.complete


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
@pytest.mark.parametrize(
    ("row", "size", "place", "accepted"),
    [
        ("sw", 4, X, True),
        ("sd", 8, X, True),
        ("sb", 1, X, False),
        ("sh", 2, X + 2, False),
        ("sw", 4, X + 4, False),
        ("sb", 1, Y, False),
        ("sd", 8, Y, False),
    ],
)
def test_store_supplies_only_the_bytes_of_its_event(
    row: str, size: int, place: int, accepted: bool, named: bool
) -> None:
    """Each byte of a load needs a source, even if the load shows no value."""
    rows = [f"li x8,0 = {X:#x}", f"{row} x0,0(x6) # 8", "lw x0,0(x8) @ 12 # 9"]
    program = blank(stream(0, *rows), 1)
    program[2].update(mem_addr=X, mem_rmask=0xF)
    store = stored(place, 0, size, tag=8) | ({"order": 1} if named else {})
    log = [word(X, 0, ev="init"), word(Y, 0, ev="init"), store]
    assert rules_of([program], log) == ([] if accepted else ["sample"])


@pytest.mark.parametrize(
    ("row", "value", "accepted"),
    [
        ("sb", 0x5, True),
        ("sb", 0x500, True),
        ("sb", 0x505, False),
        ("sb", 0x6, False),
        ("sh", 0x505, False),
        ("sh", 0x500, True),
        ("sw", 0x5, True),
        ("sw", 0x505, False),
    ],
)
def test_store_without_an_event_supplies_no_more_than_its_size(
    row: str, value: int, accepted: bool
) -> None:
    """In a log that ends early it may have any place, but one place only."""
    rows = [f"li x8,0 = {X:#x}", "li x7,5 = 5", f"{row} x7,0(x6)"]
    program = blank(stream(0, *rows, f"lw x9,0(x8) = {value}"), 2)
    log = [word(X, 0, ev="init")]
    assert bool(rules_of([program], log, INCOMPLETE)) != accepted
    # A complete log has the store's event if the store could supply anything.
    assert rules_of([program], log) == ["unknown value"]


def test_store_of_unknown_data_that_is_not_in_the_log() -> None:
    """A read of its own hart may show any value in its bytes, but not elsewhere."""
    for value, accepted in ((0x7, True), (0xFF, True), (0x700, False)):
        rows = [f"li x6,0 = {X:#x}", "sb x9,0(x6)", f"lw x5,0(x6) = {value} @ 9 # 9"]
        log = [word(X, 0, ev="init"), word(X, value, **READ, tag=9)]
        program = blank(stream(0, *rows), 1)
        assert bool(rules_of([program], log, INCOMPLETE)) != accepted


@pytest.mark.parametrize(
    ("place", "accepted"), [(X + 8, True), (X + 68, True), (X + 72, False), (X, False)]
)
def test_operation_gives_only_the_block_of_its_register(
    place: int, accepted: bool
) -> None:
    """Another access through the register is somewhere near, and only there."""
    program = stream(0, "li x7,1 = 1", "cbo.clean (x6)", "sw x7,8(x6)")
    log = [home(), *reached("clean", X, order=1)]
    program = blank(program, 2)
    assert bool(rules_of([program], [*log, stored(place, 1)])) != accepted
    # Wherever the store went, a complete log has its event.
    assert rules_of([program], log) == ["lost store"]
    assert not rules_of([program], log, INCOMPLETE)


def test_atomic_access_that_is_not_aligned() -> None:
    """It traps, so no register value can put one at such an address."""
    amo = stored(X + 2, 1, ev="amo", old=0)
    del amo["op"]
    adder = stream(
        0, f"li x6,0 = {X + 2:#x}", "li x7,1 = 1", "amoadd.w x5,x7,(x6) = 0 -> 1"
    )
    assert "alignment" in rules_of([adder], [amo])
    adder = blank(stream(0, "li x7,1 = 1", "amoadd.w x5,x7,(x6) = 0 -> 1"), 1)
    assert rules_of([adder], [amo])
    assert not rules_of([adder], [amo | {"addr": X + 4}])


@pytest.mark.parametrize("tagged", [True, False])
def test_store_event_with_another_tag_is_not_a_stores(tagged: bool) -> None:
    """The tag tells whose event it is, also where the event names no instruction."""
    row = "sw x7,0(x6) # 7" if tagged else "sw x7,0(x6)"
    for setup in (f"li x6,0 = {X:#x}", NOP):
        program = blank(stream(0, setup, "li x7,1 = 1", row), 2)
        assert not rules_of([program], [stored(X, 1, tag=7)])
        assert bool(rules_of([program], [stored(X, 1, tag=5)])) == tagged


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_both_halves_of_a_block_zero_have_one_tag(named: bool, known: bool) -> None:
    """This holds also for an instruction whose record has no tag."""
    setup = f"li x6,0 = {X:#x}" if known else NOP
    program = stream(0, setup, "cbo.zero (x6)")
    for tags, accepted in (((5, 5), True), ((None, 6), True), ((5, 6), False)):
        log = [home(), *reached("zero", X)]
        for event, tag in zip(log[1:], tags, strict=True):
            event |= {} if tag is None else {"tag": tag}
        log[1] |= {"order": 1} if named else {}
        for options in (Options(), INCOMPLETE):
            assert bool(rules_of([program], log, options)) != accepted


@pytest.mark.parametrize("ordered", [True, False], ids=["fences", "no fences"])
def test_store_between_an_lr_and_an_sc_to_other_bytes(ordered: bool) -> None:
    """Only the log's order of the two stores shows it, or else a chain of fences."""
    fences = ("fence w,w", "fence r,w") if ordered else (NOP, NOP)
    mine = ["lr.w x5,(x6) = 0", "lw x5,0(x8) = 1", fences[1]]
    mine.append("sc.w x12,x7,(x14) = 0")
    streams = [
        stream(0, *HELD, f"li x14,0 = {X + 4:#x}", *mine),
        stream(1, *HELD, "sb x7,3(x6)", fences[0], "sw x7,0(x8)"),
    ]
    sc = {k: v for k, v in stored(X + 4, 1, ev="sc", ok=1).items() if k != "op"}
    log = [*ZEROS, stored(X + 3, 1, 1, hart=1), stored(Y, 1, hart=1), sc]
    assert rules_of(streams, log) == ["LR/SC"]
    assert rules_of(streams, log, RVWMO_ONLY) == (["cycle"] if ordered else [])


@pytest.mark.parametrize(("time", "accepted"), [(29, False), (30, True), (31, True)])
def test_store_at_the_time_of_an_sc_to_another_sector(
    time: int, accepted: bool
) -> None:
    """Which of the two the log lists first tells nothing if they have one time."""
    rows = [f"li x14,0 = {X + 32:#x}", "lr.w x5,(x6) = 0", "sc.w x12,x7,(x14) = 0"]
    streams = [stream(0, *HELD, *rows), stream(1, *HELD, "sw x7,0(x6)")]
    lr = word(X, 0, **READ | {"op": "lr"}, order=len(HELD) + 1)
    sc = {k: v for k, v in stored(X + 32, 1, ev="sc", ok=1).items() if k != "op"}
    log = [word(X, 0, ev="init") | {"t": 0}, word(X + 32, 0, ev="init") | {"t": 0}]
    log += [lr, stored(X, 1, hart=1, t=time, t0=20), sc | {"t": 30, "t0": 20}]
    log.sort(key=lambda event: int(str(event["t"])))
    assert bool(rules_of(streams, log)) != accepted


def test_sc_follows_its_own_harts_store_that_its_lr_read() -> None:
    """This holds even if the SC writes other bytes."""
    rows = [f"li x14,0 = {X + 4:#x}", "sb x7,0(x6)", "lr.w x5,(x6) = 1"]
    program = stream(0, *HELD, *rows, "sc.w x12,x7,(x14) = 0")
    sc = {k: v for k, v in stored(X + 4, 1, ev="sc", ok=1).items() if k != "op"}
    assert not rules_of([program], [*ZEROS, stored(X, 1, 1), sc])
    assert rules_of([program], [*ZEROS, sc, stored(X, 1, 1)]) == ["visibility"]
    # An equal store of another hart may be the one that the LR read.
    streams, own = [program, stream(1, *HELD, "sb x7,0(x6)")], stored(X, 1, 1)
    other = own | {"hart": 1}
    for log, rules in (
        ([own, sc, other], []),
        ([other, sc, own], ["visibility"]),
        ([sc, own, other], ["visibility"]),
        ([sc, other, own], ["visibility"]),
    ):
        assert rules_of(streams, [*ZEROS, *log]) == rules


@pytest.mark.parametrize("options", MODES, ids=["complete", "rvwmo-only"])
def test_lr_follows_the_last_store_before_the_sc(options: Options) -> None:
    """An equal store that came before that one is not what the LR read."""
    dependent = ["xor x13,x5,x5 = 0", f"add x13,x13,x8 = {Y:#x}", "lw x14,0(x13) = 0"]
    sc = {k: v for k, v in stored(X, 2, ev="sc", ok=1).items() if k != "op"}
    ones, zero = [stored(X, 1, hart=1) for _ in range(2)], stored(X, 0, hart=1)
    pair = ["lr.w x5,(x6) = 1", "sc.w x12,x10,(x6) = 0"]
    rows = [*HELD, "sw x7,0(x6)", "sw x0,0(x6)", "sw x7,0(x8)", "fence w,w"]
    streams = [stream(0, *HELD, *pair, *dependent), stream(1, *rows, "sw x7,0(x6)")]
    flag = stored(Y, 1, hart=1)
    # It read the store that follows the one to y, which the later load then sees.
    log = [*ZEROS, ones[0], zero, flag, ones[1], sc]
    assert rules_of(streams, log, options) == ["cycle"]
    # An LR or an SC that trapped between the two makes no difference.
    for row in pair:
        mine = stream(0, *HELD, pair[0], row, pair[1], *dependent)
        blank(mine, len(HELD) + 1)[len(HELD) + 1].update(trap=1, rd_addr=0, rd_wdata=0)
        assert rules_of([mine, streams[1]], log, options) == ["cycle"], row
    # Without that load it could have read either, but not from before the zero.
    streams[0] = streams[0][:-1]
    assert not rules_of(streams, log, options)
    assert rules_of(streams, [*ZEROS, ones[0], zero, sc, flag, ones[1]], options)
    # A later load of the hart cannot have read an older store than the LR did.
    for value, rules in ((0, ["CoRR"]), (1, [])):
        rows = [pair[0], f"lw x15,0(x6) = {value}", pair[1]]
        assert rules_of([stream(0, *HELD, *rows), streams[1]], log, options) == rules
    # A load of another word between the two may have read any of its equal values.
    rows = ["lr.w x5,(x6) = 0", "lw x13,0(x8) = 0", "fence r,r", "lw x14,0(x9) = 0"]
    peer = stream(1, *HELD, "sw x7,0(x9)", "fence w,w", "sw x7,0(x8)", "sw x0,0(x8)")
    log = [*ZEROS, stored(THIRD, 1, hart=1), flag, stored(Y, 0, hart=1), sc]
    assert not rules_of([stream(0, *HELD, *rows, pair[1]), peer], log, options)


@pytest.mark.parametrize(
    ("place", "size"),
    [(X, 4), (X + 4, 4), (X + 4, 8)],
    ids=["same word", "other word", "wide stores"],
)
@pytest.mark.parametrize("values", [(1, 0, 1), (1, 1, 0)], ids=str)
def test_lr_read_the_last_store_that_can_precede_its_sc(
    values: tuple[int, ...], place: int, size: int
) -> None:
    """Hart 1 makes three stores to the word that hart 0's LR reads.

    It counts them in y, and a load of y before or after the LR limits which one the
    LR can have read.  The log orders the SC among them if they have bytes in common.
    If not, their times do, and with --rvwmo-only nothing does.  An SC that the log
    lacks follows them all.
    """
    held, names = (0, *values), ("x0", "x7", "x10", "x13", "x15")
    rows = [*HELD, "li x13,3 = 3", "li x15,4 = 4", "sw x7,0(x8)"]
    for count, value in enumerate(values, 2):
        rows += ["fence w,w", f"s{'w' if size == 4 else 'd'} {names[value]},0(x6)"]
        rows += ["fence w,w", f"sw {names[count]},0(x8)"]
    peer, zeros = stream(1, *rows), [event | {"t": 0} for event in ZEROS]
    sc = {k: v for k, v in stored(place, 1, ev="sc", ok=1, t=2).items() if k != "op"}
    # The times of the stores, how many of them the log has before the SC, whose time is
    # 2, and whether the times count.
    same = (2, 2, 2)
    cases: list[tuple[tuple[int, ...], int | None, bool]] = [
        (times, at, True)
        for times in ((1, 1, 3), (1, 2, 2), (1, 2, 3), same, (2, 2, 3))
        for at in range(times.count(1), 4 - times.count(3))
    ]
    cases += [(same, at, False) for at in range(4)]
    cases += [(same, None, True), (same, None, False)]
    for times, at, visibility in cases:
        log = [*zeros, stored(Y, 1, hart=1, t=1)]
        for count, (value, t) in enumerate(zip(values, times, strict=True), 2):
            log.append(stored(X, value, size, hart=1, t=t))
            log.append(stored(Y, count, hart=1, t=t))
        # The first and the last store that can be the last one before the SC.
        first, last = 0, 3
        if at is None:
            first = 3
        else:
            log.insert(len(zeros) + 2 * at + 1, sc)
            if place < X + size:
                first = last = at
            elif visibility:
                first, last = times.count(1), 3 - times.count(3)
        options = Options(visibility=visibility, complete=at is not None)
        for early, count, value in itertools.product((True, False), range(5), (0, 1)):
            mine = [f"li x14,0 = {place:#x}"]
            if early:
                mine += [f"lw x16,0(x8) = {count}", "fence r,r"]
            mine += [f"lr.w x5,(x6) = {value}", "sc.w x12,x7,(x14) = 0"]
            if not early:
                mine += ["xor x16,x5,x5 = 0", f"add x16,x16,x8 = {Y:#x}"]
                mine.append(f"lw x17,0(x16) = {count}")
            rules = rules_of([stream(0, *HELD, *mine), peer], log, options)
            low = max(first, count - 1) if early else first
            high = last if early else min(last, count)
            accepted = value in held[low : high + 1]
            assert (not rules) == accepted, (times, at, options, early, count, value)


@pytest.mark.parametrize(
    "later",
    ["", "lw x15,0(x6) = 0", "lw x15,4(x6) = 0"],
    ids=["no load", "stored half", "other half"],
)
def test_load_after_an_sc_leaves_the_limit_of_the_lr(later: str) -> None:
    """The load can have read a store that came too late for the LR.

    The LR follows hart 1's third store.  A zero then came from the fourth store, which
    must not be certainly later than the SC.  The SC stores to another doubleword.
    """
    rows = ["sw x7,0(x6)", "sw x0,0(x6)", "sw x7,0(x6)", "fence w,w", "sw x7,0(x8)"]
    peer = stream(1, *HELD, *rows, "sw x0,0(x6)")
    sc = {k: v for k, v in stored(X + 8, 1, ev="sc", ok=1, t=2).items() if k != "op"}
    for time, value in itertools.product((2, 3), (0, 1)):
        log = [event | {"t": 0} for event in ZEROS]
        log += [stored(X, stage % 2, hart=1, t=2) for stage in (1, 2, 3)]
        log += [stored(Y, 1, hart=1, t=2), sc, stored(X, 0, hart=1, t=time)]
        mine = [f"li x14,0 = {X + 8:#x}", "lw x16,0(x8) = 1", "fence r,r"]
        mine += [f"lr.d x5,(x6) = {value}", "sc.w x12,x7,(x14) = 0"]
        rules = rules_of([stream(0, *HELD, *mine, *filter(None, [later])), peer], log)
        assert rules == (["cycle"] if time == 3 and not value else []), (time, value)


def test_invalidate_between_an_lr_and_its_sc() -> None:
    """Another hart's cbo.inval is no store, and it hides none."""
    sc = {k: v for k, v in stored(X, 2, ev="sc", ok=1).items() if k != "op"}
    first, inval = stored(X, 1, hart=1), {"ev": "cmo", "op": "inval", "hart": 1}
    pair, flag = ["lr.w x5,(x6) = 1", "sc.w x12,x10,(x6) = 0"], stored(Y, 1)
    # A store after the cbo.inval came between the two.
    lr = word(X, 1, **READ | {"op": "lr", "v0": 1, "v1": 1})
    for later, rules in (([], []), ([stored(X, 2, hart=1)], ["LR/SC"])):
        rows = ["sw x7,0(x6)", "cbo.inval (x6)", *("sw x10,0(x6)" for _ in later)]
        streams = [stream(0, *HELD, *pair), stream(1, *HELD, *rows)]
        log = [home(), *ZEROS, first, lr, inval | {"addr": X}, *later, sc]
        for event in log:
            event.pop("t", None)
        assert rules_of(streams, log, RVWMO_ONLY) == rules
    for options in MODES:
        # The LR can have come before the cbo.inval.
        rows = ["sw x7,0(x6)", "lw x5,0(x8) = 1", "fence r,rw", "cbo.inval (x6)"]
        streams = [
            stream(0, *HELD, pair[0], "fence r,w", "sw x7,0(x8)", pair[1]),
            stream(1, *HELD, *rows),
        ]
        log = [home(), *ZEROS, first, flag, inval | {"addr": X}, sc]
        assert not rules_of(streams, log, options)
        # Here it follows the last store before the cbo.inval, and that one the flag.
        dependent = ["xor x13,x5,x5 = 0", f"add x13,x13,x8 = {Y:#x}"]
        dependent.append("lw x14,0(x13) = 0")
        rows = ["sw x7,0(x6)", "sw x0,0(x6)", "sw x7,0(x8)", "fence w,w"]
        rows += ["sw x7,0(x6)", "cbo.inval (x6)"]
        streams = [stream(0, *HELD, *pair, *dependent), stream(1, *HELD, *rows)]
        log = [home(), *ZEROS, first, stored(X, 0, hart=1), flag | {"hart": 1}]
        log += [first, inval | {"addr": X}, sc]
        assert rules_of(streams, log, options) == ["cycle"]


@pytest.mark.parametrize(
    ("base", "accepted"), [(None, True), (X + 4, True), (X + 8, False)]
)
def test_sc_without_an_address_may_have_made_the_event_of_another_one(
    base: int | None, accepted: bool
) -> None:
    """The LR before that other SC can then have read a store after the event."""
    setup = [NOP if base is None else f"li x30,0 = {base:#x}", f"li x14,0 = {X + 4:#x}"]
    first = ["lr.w x11,(x6) = 1", "sc.w x12,x7,(x30) = 0", "lw x13,0(x8) = 1"]
    second = ["fence r,r", "lr.w x5,(x6) = 1", "sc.w x15,x7,(x14) = 0"]
    mine = stream(0, *HELD, *setup, *first, *second)
    rows = ["sw x7,0(x6)", "sw x10,0(x6)", "sw x7,0(x6)", "fence w,w", "sw x7,0(x8)"]
    ones = [stored(X, 1, hart=1) for _ in range(2)]
    sc = {k: v for k, v in stored(X + 4, 1, ev="sc", ok=1).items() if k != "op"}
    log = [*ZEROS, ones[0], sc, stored(X, 2, hart=1), ones[1], stored(Y, 1, hart=1)]
    streams = [blank(mine, len(HELD) + 3), stream(1, *HELD, *rows)]
    assert (not rules_of(streams, log, INCOMPLETE)) == accepted


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
def test_sc_whose_record_does_not_show_its_success(known: bool) -> None:
    """With rd x0 and no mask an SC may have stored, which a later load may show."""
    setup = f"li x6,0 = {X:#x}" if known else NOP
    rows = [setup, "li x7,1 = 1", "lr.w x5,(x6) = 0", "sc.w x0,x7,(x6)"]
    lr = word(X, 0, **READ | {"op": "lr"}, order=2)
    sc = stored(X, 1, ev="sc", ok=1)
    del sc["op"]
    log = [word(X, 0, ev="init"), lr]
    for value, events, options, accepted in (
        (0, [], Options(), True),
        (1, [sc], Options(), True),
        (0, [sc], Options(), False),
        (1, [], Options(), False),
        (1, [], INCOMPLETE, True),
        (2, [], INCOMPLETE, False),
        (1, [sc | {"data": 2}], Options(), False),
    ):
        program = blank(stream(0, *rows, f"lw x9,0(x6) = {value}"), 3)
        assert bool(rules_of([program], [*log, *events], options)) != accepted


OPERATIONS = [f"amo{name}" for name in "swap add xor and or min max minu maxu".split()]


def swapped(address: int, old: int, new: int, size: int) -> Record:
    """Return the event of hart 0's AMO."""
    event = stored(address, new, size, ev="amo", old=old)
    del event["op"]
    return event


def extended(value: int, size: int) -> int:
    """Return what a register gets from a signed load of a value."""
    return value - (value >> 8 * size - 1 << 8 * size) & (1 << 64) - 1


@pytest.mark.parametrize("name", OPERATIONS)
def test_amo_can_write_what_some_operand_makes_of_its_read(name: str) -> None:
    """One byte is compared with every value read and every operand."""
    values = (0, 1, 2, 5, 0x0F, 0x7E, 0x7F, 0x80, 0x81, 0xF0, 0xFE, 0xFF)
    makes = {
        (old, operand): order_check._amo_result(name, old, operand, 1)
        for old in values
        for operand in range(256)
    }
    for old, new in itertools.product(values, repeat=2):
        some = any(makes[old, operand] == new for operand in range(256))
        assert order_check._amo_can_write(name, (old,), (None,), (new,)) == some
        for operand in values:
            made = makes[old, operand] == new
            assert order_check._amo_can_write(name, (old,), (operand,), (new,)) == made


@pytest.mark.parametrize("name", OPERATIONS)
def test_amo_results_are_those_of_some_inputs(name: str) -> None:
    """Each byte of what an AMO read, and of its operand, may have several values."""
    rng = random.Random(name)
    known: tuple[int, ...] = (0, 1, 0x7F, 0x80, 0xFF)

    def results(*inputs: Sequence[frozenset[int]]) -> set[int]:
        """Return every result, given the values of each byte of both inputs."""
        read, operand = (
            [low | high << 8 for low, high in itertools.product(*values)]
            for values in inputs
        )
        return {
            order_check._amo_result(name, a, b, 2)
            for a, b in itertools.product(read, operand)
        }

    for _ in range(60):
        values = [
            frozenset(rng.sample(known, rng.choice((1, 1, 2, 3)))) for _ in "1234"
        ]
        if rng.random() < 0.3:
            # Some bits of a byte are known, or none are.
            mask, held = rng.choice((0xF0, 0x81, 0x7F, 0)), rng.randrange(256)
            some = frozenset(x for x in range(256) if not (x ^ held) & mask)
            values[rng.randrange(4)] = some
        read, operand = (
            tuple(map(order_check._one_of, pair)) for pair in (values[:2], values[2:])
        )
        found = order_check._amo_results(name, read, operand)
        made = {
            low | high << 8
            for result in found
            for low, high in itertools.product(*map(order_check._options, result))
        }
        assert made == results(values[:2], values[2:]), (read, operand)


@pytest.mark.parametrize("record", ["logged", "missing", "no mask"])
@pytest.mark.parametrize("size", [4, 8])
@pytest.mark.parametrize("destination", ["x5", "x0"])
@pytest.mark.parametrize(
    ("name", "old", "written", "accepted"),
    [
        ("amoor", 0xFF, 0x00, False),
        ("amoor", 0xFF, 0xFE, False),
        ("amoor", 0xFF, 0x1FF, True),
        ("amoand", 0x0F, 0x10, False),
        ("amoand", 0x0F, 0x05, True),
        ("amomin", 5, 6, False),
        ("amomin", 5, -1, True),
        ("amomax", 5, -1, False),
        ("amomax", 5, 6, True),
        ("amominu", 5, -1, False),
        ("amominu", 5, 4, True),
        ("amomaxu", 5, 4, False),
        ("amomaxu", 5, -1, True),
        ("amoswap", 5, 9, True),
        ("amoadd", 5, 0, True),
        ("amoxor", 5, 9, True),
    ],
)
def test_amo_of_an_unknown_operand_writes_what_its_read_allows(
    name: str,
    old: int,
    written: int,
    accepted: bool,
    destination: str,
    size: int,
    record: str,
) -> None:
    """The operand is free, but the value that the AMO read is not."""
    written &= (1 << 8 * size) - 1
    letter = "w" if size == 4 else "d"
    row = f"{name}.{letter} {destination},x7,(x6)"
    row += f" = {old:#x}" if destination == "x5" else ""
    program = stream(0, f"li x6,0 = {X:#x}", f"{row} -> {written:#x}")
    if record == "no mask":
        # Only a load after the AMO shows what it wrote.
        load = f"l{letter} x9,0(x6) = {extended(written, size):#x}"
        rows = [f"li x6,0 = {X:#x}", row, "fence rw,rw", load]
        program = blank(stream(0, *rows), 1)
    log = [word(X, old, ev="init") | {"mask": 0xFF}]
    if record == "logged":
        log.append(swapped(X, old, written, size))
    for options in MODES:
        chosen = replace(options, complete=record == "logged")
        assert bool(rules_of([program], log, chosen)) != accepted


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("size", [4, 8])
@pytest.mark.parametrize("name", OPERATIONS)
def test_translated_amo_on_its_own_base_register(
    name: str, size: int, known: bool
) -> None:
    """The address shows where the operand lies in its page, but not in which one."""
    letter = "w" if size == 4 else "d"
    made, elsewhere = (
        order_check._amo_result(name, 5, VIRTUAL + page, size) for page in (0, 0x5000)
    )
    for written, accepted in (
        (made, True),
        (elsewhere, not known or elsewhere == made),
        (made ^ 1, False),
        (made ^ 0x100, False),
    ):
        setup = f"li x6,0 = {VIRTUAL:#x}" if known else NOP
        row = f"{name}.{letter} x5,x6,(x6) = 5 -> {written:#x}"
        program = stream(0, setup, row)
        program[1]["mem_addr"] = X
        log = [word(X, 5, ev="init") | {"mask": 0xFF}, swapped(X, 5, written, size)]
        assert (not rules_of([program], log)) == accepted, hex(written)
        assert (not rules_of([program], log[:1], INCOMPLETE)) == accepted


@pytest.mark.parametrize("size", [4, 8])
def test_amo_returns_what_its_event_read(size: int) -> None:
    """The record and the log show one value, also where the location may hold two."""
    letter, low = "w" if size == 4 else "d", 1 << 8 * size - 1
    for old, new in ((5, 5), (low, low), (5, 6), (low, low | 1)):
        row = f"amoor.{letter} x5,x0,(x6) = {extended(new, size):#x} -> {new:#x}"
        program = stream(0, f"li x6,0 = {X:#x}", row)
        amo = swapped(X, old, new, size)
        # Only the event gives the first value.
        assert rules_of([program], [amo]) == (["unknown value"] if old != new else [])
        # After the invalidate the location holds the first value or the store's.
        rows = [f"li x6,0 = {X:#x}", f"li x7,0 = {new:#x}", f"s{letter} x7,0(x6)"]
        program = stream(0, *rows, "cbo.inval (x6)", row)
        log = [home(), word(X, old, ev="init") | {"mask": 0xFF}, stored(X, new, size)]
        rules = rules_of([program], [*log, *reached("inval", X), amo])
        assert rules == (["sample"] if old != new else [])


def test_missing_amos_have_one_order_among_them() -> None:
    """Each of two swaps can have read what the other one wrote, but not both."""
    rows = [
        [f"li x6,0 = {X:#x}", "li x7,1 = 1", "amoswap.w x5,x7,(x6) = 2 -> 1"],
        [f"li x6,0 = {X:#x}", "li x7,2 = 2", "amoswap.w x5,x7,(x6) = 1 -> 2"],
    ]
    log = [word(X, 0, ev="init")]
    streams = [stream(hart, *program) for hart, program in enumerate(rows)]
    (violation,) = report_of(streams, log, INCOMPLETE).violations
    assert (violation.axiom, violation.rule) == (
        "global memory order",
        "missing stores",
    )
    assert violation.cycle == tuple(
        (f"{hart}:2.pending", "before or after") for hart in (0, 1)
    )
    # An AMO that fits is not a part of the report.
    third = [f"li x8,0 = {Y:#x}", "fence rw,rw", "amoadd.w x5,x0,(x8) = 0 -> 0"]
    streams[0] = stream(0, *rows[0], *third)
    (more,) = report_of(streams, [*log, word(Y, 0, ev="init")], INCOMPLETE).violations
    assert more == violation
    # Another store of either value makes room for both.
    rows[1].insert(2, "sw x7,0(x6)")
    streams = [stream(hart, *program) for hart, program in enumerate(rows)]
    assert not rules_of(streams, log, INCOMPLETE)


THIRD = X + 0x200
HELD = (
    f"li x6,0 = {X:#x}",
    f"li x8,0 = {Y:#x}",
    f"li x9,0 = {THIRD:#x}",
    "li x7,1 = 1",
    "li x10,2 = 2",
)
ZEROS = tuple(word(first, 0, ev="init") for first in (X, X + 4, Y, THIRD))


@pytest.mark.parametrize("fence", ["fence rw,rw", "fence w,w"])
def test_loads_agree_on_the_order_of_missing_stores(fence: str) -> None:
    """Each hart still sees its own store to x after the other hart's came before it."""
    rows = [
        ["sw x7,0(x6)", "fence w,r", "lw x5,0(x9) = 0", "sw x7,0(x8)", fence],
        ["sw x10,0(x6)", "fence w,r", "lw x5,0(x8) = 0", "sw x7,0(x9)", fence],
    ]
    rows[0].append("lw x11,0(x6) = 1")
    rows[1].append("lw x11,0(x6) = 2")
    streams = [stream(hart, *HELD, *row) for hart, row in enumerate(rows)]
    rules = [] if fence == "fence w,w" else ["missing stores"]
    assert rules_of(streams, ZEROS, INCOMPLETE) == rules


@pytest.mark.parametrize(("fence", "accepted"), [("fence rw,rw", False), (NOP, True)])
def test_load_and_missing_amo_agree_on_an_order(fence: str, accepted: bool) -> None:
    """The AMO replaced hart 0's store to x, but hart 0 still sees that one later."""
    streams = [
        stream(0, *HELD, "sw x7,0(x6)", "sw x7,0(x8)", fence, "lw x5,0(x6) = 1"),
        stream(1, *HELD, "amoswap.w x5,x10,(x6) = 1 -> 2", fence, "lw x5,0(x8) = 0"),
    ]
    assert bool(rules_of(streams, ZEROS, INCOMPLETE)) != accepted


@pytest.mark.parametrize(("fence", "accepted"), [("fence w,r", False), (NOP, True)])
def test_missing_sc_follows_the_store_that_its_lr_read(
    fence: str, accepted: bool
) -> None:
    """With the fence hart 1's store to x comes between that store and the SC."""
    mine = ["sw x7,0(x6)", fence, "lw x5,0(x8) = 0", "sw x7,0(x9)", "fence w,w"]
    mine += ["lr.w x11,(x6) = 1", "sc.w x12,x10,(x6) = 0"]
    other = ["sw x7,0(x8)", "fence w,w", "sw x10,0(x6)", "fence w,r", "lw x5,0(x9) = 0"]
    streams = [stream(0, *HELD, *mine), stream(1, *HELD, *other)]
    assert bool(rules_of(streams, ZEROS, INCOMPLETE)) != accepted


@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("pair", [True, False], ids=["LR/SC", "AMO"])
def test_missing_store_may_supply_what_orders_the_others(
    pair: bool, known: bool
) -> None:
    """A store of zero at an unknown address can stand for the initial value."""
    setup = f"li x13,0 = {X if pair else THIRD:#x}" if known else NOP
    if pair:
        # The LR read the initial value, or else the store, which may follow hart 1's.
        mine = ["sw x0,0(x13)", "sw x7,0(x9)", "fence w,w", "lr.w x11,(x6) = 0"]
        mine.append("sc.w x12,x10,(x6) = 0")
        other = ["sw x7,0(x6)", "fence w,r", "lw x5,0(x9) = 0"]
    else:
        # The load read the initial value, or else the store.
        mine = ["sw x0,0(x13)", "amoswap.w x5,x10,(x6) = 1 -> 2", "fence rw,rw"]
        mine.append("lw x5,0(x9) = 0")
        other = ["sw x7,0(x9)", "fence w,w", "sw x7,0(x6)"]
    program = stream(0, *HELD, setup, *mine)
    if not known:
        program = blank(program, len(HELD) + 1)
    peer = stream(1, *HELD, *other)
    assert not rules_of([program, peer], ZEROS, INCOMPLETE)
    program[len(HELD) + 1].update(insn=0x13)  # without the store
    assert rules_of([program, peer], ZEROS, INCOMPLETE)


@pytest.mark.parametrize(("value", "accepted"), [(0, True), (3, False)])
def test_store_of_unknown_data_may_not_have_its_event(
    value: int, accepted: bool
) -> None:
    """An earlier store at an unknown address made it if that one's data agrees."""
    rows = [f"li x8,0 = {X:#x}", f"li x7,{value} = {value}", "sw x7,0(x6)"]
    rows += ["sw x9,0(x8)", "lw x5,0(x8) = 0x1010101"]
    log = [word(X, 5, ev="init"), stored(X, 0)]
    program = blank(stream(0, *rows), 2, 3)
    assert bool(rules_of([program], log, INCOMPLETE)) != accepted


MISSING = pytest.mark.parametrize(
    "options",
    [replace(mode, complete=False) for mode in MODES],
    ids=["incomplete", "rvwmo-only"],
)


@MISSING
@pytest.mark.parametrize("destination", ["x0", "x5"])
@pytest.mark.parametrize("size", [4, 8])
@pytest.mark.parametrize("name", OPERATIONS)
def test_missing_amo_without_a_mask_leaves_its_result(
    name: str, size: int, destination: str, options: Options
) -> None:
    """The operand and what the location held give what comes after it reads."""
    letter, full = "w" if size == 4 else "d", (1 << 8 * size) - 1
    setup = f"li x6,0 = {X:#x}"
    for old, operand in ((0x0C, 0x0A), (5, -3 & full), (full, 1)):
        made = order_check._amo_result(name, old, operand, size)
        row = f"{name}.{letter} {destination},x7,(x6)"
        row += f" = {extended(old, size):#x}" if destination == "x5" else ""
        log = [stored(X, old, size, ev="init")]
        del log[0]["op"], log[0]["hart"]
        for value in {made, made ^ 1, made ^ 0x100, old, operand, 0}:
            shown = f"x9,0(x6) = {extended(value, size):#x}"
            amo = f"amoadd.{letter} {shown.replace(',0', ',x0,')} -> {value:#x}"
            for later in (f"l{letter} {shown}", amo):
                rows = [setup, f"li x7,0 = {operand:#x}", row, "fence rw,rw", later]
                program = blank(stream(0, *rows), 2)
                accepted = value == made
                assert (not rules_of([program], log, options)) == accepted, hex(value)
            # Another hart's AMO may also have come first.
            rows = [setup, f"li x7,0 = {operand:#x}", row]
            streams = [blank(stream(0, *rows), 2), stream(1, setup, amo)]
            accepted = value in (old, made)
            assert (not rules_of(streams, log, options)) == accepted, hex(value)


@MISSING
@pytest.mark.parametrize(
    ("name", "possible", "impossible"),
    [
        ("amoswap", [0x0F], [0x0E, 0x10F, 0]),
        ("amoadd", [0, 0x0F, -1], []),
        ("amoxor", [0, 0x0F, -1], []),
        ("amoor", [0x0F, 0x10F, -1], [0xF0, 0x0E, 0]),
        ("amoand", [0, 5, 0x0F], [0x10, -1]),
        ("amomin", [5, 0x0F, -1], [0x10]),
        ("amomax", [0x0F, 0x10], [5, -1]),
        ("amominu", [0, 0x0F], [0x10, -1]),
        ("amomaxu", [0x0F, 0x10, -1], [5]),
    ],
)
def test_missing_amo_over_an_unknown_value(
    name: str, possible: list[int], impossible: list[int], options: Options
) -> None:
    """The operand alone leaves some results out, whatever the location held."""
    for value in possible + impossible:
        rows = [f"li x6,0 = {X:#x}", "li x7,0 = 0xf", f"{name}.w x0,x7,(x6)"]
        rows += ["fence rw,rw", f"lw x9,0(x6) = {value & (1 << 64) - 1:#x}"]
        program = blank(stream(0, *rows), 2)
        accepted = value in possible
        assert (not rules_of([program], [home()], options)) == accepted, value


@pytest.mark.parametrize(
    ("amo", "rules"),
    [
        ("amoadd.w x5,x7,(x6) = 1 -> 2", []),
        ("amoadd.w x0,x7,(x6) -> 2", []),
        # The AMO would come between the LR and the SC.
        ("amoadd.w x5,x7,(x6) = 0 -> 1", ["missing stores"]),
        ("amoadd.w x0,x7,(x6) -> 1", ["missing stores"]),
        # No store gives what the AMO read.
        ("amoadd.w x5,x7,(x6) = 7 -> 8", ["unknown value"]),
        ("amoadd.w x0,x7,(x6) -> 8", ["AMO result"]),
    ],
)
def test_missing_amo_beside_a_missing_pair(amo: str, rules: list[str]) -> None:
    """The report tells a wrong value from one that only the order rules out."""
    pair = ["lr.w x5,(x6) = 0", "sc.w x5,x7,(x6) = 0"]
    streams = [stream(0, *HELD, amo), stream(1, *HELD, *pair)]
    assert rules_of(streams, ZEROS, INCOMPLETE) == rules


@MISSING
@pytest.mark.parametrize("line_bytes", [32, 64])
@pytest.mark.parametrize("logged", [True, False], ids=["logged", "missing"])
@pytest.mark.parametrize("reader", ["amoadd.w x5,x0,(x9)", "lw x5,0(x9)"])
@pytest.mark.parametrize(
    ("names", "possible"),
    [
        (["zero"], [0]),
        (["clean"], [0x0202]),
        (["flush"], [0x0202]),
        # Each byte may lose what was stored since the last clean or flush.
        (["inval"], [0, 2, 0x0200, 0x0202]),
        (["clean", "inval"], [0x0202]),
        (["flush", "inval"], [0x0202]),
        (["inval", "clean"], [0, 2, 0x0200, 0x0202]),
        (["inval", "inval"], [0, 2, 0x0200, 0x0202]),
        (["zero", "inval"], [0, 2, 0x0200, 0x0202]),
        (["clean", "zero", "inval"], [0, 2, 0x0200, 0x0202]),
        (["inval", "zero"], [0]),
    ],
)
def test_missing_operation_before_a_missing_access(
    names: list[str],
    possible: list[int],
    reader: str,
    logged: bool,
    line_bytes: int,
    options: Options,
) -> None:
    """Of the operations on a block cbo.zero and cbo.inval change what is read."""
    place = X + 36  # in the block's second half, which may be a line of its own
    rows = [f"li x6,0 = {X:#x}", f"li x9,0 = {place:#x}", "li x7,2 = 2"]
    rows += ["sb x7,0(x9)", "sb x7,1(x9)", *(f"cbo.{name} (x6)" for name in names)]
    log = [home(line_bytes), word(place, 0, ev="init")]
    log += [stored(place, 2, 1), stored(place + 1, 2, 1)] if logged else []
    for value in (0, 2, 0x0200, 0x0202, 0x0101):
        written = f" -> {value}" if reader.startswith("amo") else ""
        program = stream(0, *rows, f"{reader} = {value}{written}")
        accepted = value in possible
        assert (not rules_of([program], log, options)) == accepted, hex(value)


@pytest.mark.parametrize("line_bytes", [32, 64])
def test_missing_invalidate_changes_only_its_block(line_bytes: int) -> None:
    """It brings back what the block held before stores that came first."""
    rows = [f"li x6,0 = {X:#x}", "li x7,1 = 1", f"li x8,0 = {X + 64:#x}"]
    log = [home(line_bytes), word(X, 0, ev="init"), word(X + 64, 0, ev="init")]
    amo = "amoadd.w x5,x0,(x6)"
    for before, after, possible in (
        (["sw x7,0(x6)", "cbo.inval (x6)"], [], (0, 1)),
        (["sw x7,0(x6)", "cbo.inval (x8)"], [], (1,)),
        (["cbo.inval (x6)", "sw x7,0(x6)"], [], (1,)),
        # Nothing shows the block, or another access through the register does.
        (["sw x7,0(x6)", "cbo.inval (x10)"], [], (0, 1)),
        (["sw x7,0(x6)", "cbo.inval (x10)"], ["sw x0,0(x10)"], (1,)),
    ):
        for value in (0, 1, 2):
            program = stream(0, *rows, *before, f"{amo} = {value} -> {value}", *after)
            if after:
                program[-1]["mem_addr"] = X + 64
            accepted = value in possible
            assert (not rules_of([program], log, INCOMPLETE)) == accepted
    # What the location held at first may not be known either.
    program = stream(0, *rows, "sw x7,0(x6)", "cbo.inval (x6)", f"{amo} = 9 -> 9")
    assert not rules_of([program], log[:1], INCOMPLETE)


@pytest.mark.parametrize("first", [True, False], ids=["first line", "second line"])
def test_missing_invalidate_of_one_line(first: bool) -> None:
    """The log has the event for one 32-byte line of a block and not the other's."""
    rows = [f"li x6,0 = {X:#x}", f"li x8,0 = {X + 32:#x}", "li x7,1 = 1"]
    rows += ["sw x7,0(x6)", "sw x7,0(x8)", "cbo.inval (x6)"]
    log = [home(32), word(X, 0, ev="init"), word(X + 32, 0, ev="init")]
    log += [stored(X, 1), stored(X + 32, 1), reached("inval", X, 32)[not first]]
    for one, other in itertools.product((0, 1, 2), repeat=2):
        loads = [f"lw x5,0(x6) = {one}", f"lw x5,0(x8) = {other}"]
        rules = rules_of([stream(0, *rows, *loads)], log, INCOMPLETE)
        assert (not rules) == (2 not in (one, other)), (one, other)


@pytest.mark.parametrize(("fence", "accepted"), [("fence rw,rw", False), (NOP, True)])
def test_missing_invalidate_of_another_hart(fence: str, accepted: bool) -> None:
    """With the fence it came before hart 0's store, which it then cannot undo."""
    mine = ["amoadd.w x5,x0,(x8) = 2 -> 2", "fence rw,rw", "sw x7,0(x6)"]
    other = ["cbo.inval (x6)", fence, "amoswap.w x5,x10,(x8) = 0 -> 2"]
    log = [home(), *ZEROS]
    for value, allowed in ((1, True), (0, accepted)):
        amo = f"amoadd.w x5,x0,(x6) = {value} -> {value}"
        streams = [stream(0, *HELD, *mine, amo), stream(1, *HELD, *other)]
        assert (not rules_of(streams, log, INCOMPLETE)) == allowed


@pytest.mark.parametrize("logged", [False, True], ids=["missing", "logged"])
@pytest.mark.parametrize("dependent", [0, 1], ids=["first", "second"])
def test_loads_after_an_invalidate_keep_their_order(
    dependent: int, logged: bool
) -> None:
    """Two loads with different values are not reordered.

    One of them depends on an AMO that read what hart 1 stored last.  The other one came
    before hart 1's first store, because a load that depends on it still read a 0 there.
    So the other one came first.
    """
    setup = [*HELD, "sw x7,0(x6)", "cbo.inval (x6)", "fence rw,rw"]
    setup += ["amoadd.w x11,x0,(x8) = 2 -> 2", "xor x12,x11,x11 = 0"]
    setup += [f"add x12,x12,x6 = {X:#x}"]
    after = ["xor x13,x14,x14 = 0", f"add x13,x13,x9 = {THIRD:#x}"]
    after += ["lw x5,0(x13) = 0"]
    other = ["sw x7,0(x9)", "fence w,w", "amoswap.w x5,x10,(x8) = 0 -> 2"]
    peer, log = stream(1, *HELD, *other), [home(), *ZEROS]
    if logged:
        log += [stored(X, 1), *reached("inval", X), stored(THIRD, 1, hart=1)]
        for hart, old in ((1, 0), (0, 2)):
            log.append(word(Y, 2, ev="amo", hart=hart, old=old))
    modes = MODES if logged else [replace(mode, complete=False) for mode in MODES]
    for values, options in itertools.product(
        itertools.product((0, 1, 2), repeat=2), modes
    ):
        # The register and the base of the load that depends on the AMO come first.
        loads = [("x15", "x12"), ("x14", "x6")]
        rows = [
            f"lw {register},0({base}) = {value}"
            for (register, base), value in zip(
                loads[::-1] if dependent else loads, values, strict=True
            )
        ]
        streams = [stream(0, *setup, *rows, *after), peer]
        accepted = 2 not in values and (dependent == 1 or values[0] == values[1])
        assert (not rules_of(streams, log, options)) == accepted, values


@pytest.mark.parametrize("again", [False, True], ids=["AMO", "AMO and cbo.inval"])
def test_loads_agree_on_what_a_missing_amo_wrote(again: bool) -> None:
    """It added 2 to a 0 or to a 1, so no two loads can have read a 2 and a 3."""
    rows = [*HELD, "sw x7,0(x6)", "cbo.inval (x6)", "amoadd.w x0,x10,(x6)"]
    rows += ["cbo.inval (x6)"] if again else []
    for values in itertools.product(range(5), repeat=2):
        loads = [f"lw x5,0(x6) = {value}" for value in values]
        program = blank(stream(0, *rows, *loads), len(HELD) + 2)
        # The second cbo.inval may bring back what the AMO read.
        possible = ({0, 1, 2}, {0, 1, 3}) if again else ({2}, {3})
        accepted = any(both.issuperset(values) for both in possible)
        rules = rules_of([program], [home(), *ZEROS], INCOMPLETE)
        assert (not rules) == accepted, values


@MISSING
@pytest.mark.parametrize("size", [4, 8])
@pytest.mark.parametrize("count", [15, 16, 17, 60])
def test_loads_agree_on_one_of_many_amo_results(
    count: int, size: int, options: Options
) -> None:
    """After a cbo.inval the AMO read any value of each byte, but it wrote one word."""
    letter = "w" if size == 4 else "d"
    rows = [f"li x6,0 = {X:#x}"]
    for value in range(count):
        rows += [f"li x7,0 = {value * 0x101:#x}", f"s{letter} x7,0(x6)"]
    rows += ["cbo.inval (x6)", f"amoadd.{letter} x0,x0,(x6)"]
    log = [home(), *ZEROS]
    log += [stored(X, value * 0x101, size) for value in range(count)]
    whole = f"l{letter} x5,0(x6)"
    for reads, accepted in (
        ([f"{whole} = 0x101", f"{whole} = 0x101"], True),
        ([f"{whole} = 0x101", f"{whole} = 0x202"], False),
        ([f"{whole} = 0x10e", f"{whole} = 0x10e"], True),
        ([f"{whole} = 0x10e", f"{whole} = 0xe0e"], False),
        ([f"{whole} = 0xff"], False),
        ([f"{whole} = 0x10101"], False),
        (["lbu x5,0(x6) = 1", "lbu x5,1(x6) = 2", f"{whole} = 0x201"], True),
        (["lbu x5,0(x6) = 1", "lbu x5,1(x6) = 2", f"{whole} = 0x202"], False),
        # Another store between the two accounts for one byte.
        ([f"{whole} = 0x101", "sb x0,1(x6)", f"{whole} = 0x001"], True),
        ([f"{whole} = 0x101", "sb x0,1(x6)", f"{whole} = 0x002"], False),
        # So does another cbo.inval, after which any value may come back.
        ([f"{whole} = 0x101", "cbo.inval (x6)", f"{whole} = 0x202"], True),
    ):
        later = [row for read in reads for row in ("fence rw,rw", read)]
        program = blank(stream(0, *rows, *later), len(rows) - 1)
        assert (not rules_of([program], log, options)) == accepted, reads


@MISSING
@pytest.mark.parametrize("fence", ["fence rw,rw", NOP], ids=["fence", "no fence"])
@pytest.mark.parametrize("memory", [True, False], ids=["known", "unknown"])
@pytest.mark.parametrize("name", ["sw", *OPERATIONS])
def test_loads_agree_on_what_a_store_of_unknown_data_wrote(
    name: str, memory: bool, fence: str, options: Options
) -> None:
    """The first of them may have any value, and it tells what the others have."""
    row = "sw x9,0(x6)" if name == "sw" else f"{name}.w x0,x9,(x6)"
    held = {"sw": -1, "amoand": -1, "amominu": -1, "amomin": (1 << 31) - 1}.get(name, 0)
    log = [home(), *([word(X, held & 0xFFFF_FFFF, ev="init")] if memory else [])]
    word_1, word_2 = "lw x5,0(x6) = 0x101", "lw x5,0(x6) = 0x202"
    for reads, accepted in (
        ([word_1, word_1], True),
        ([word_1, word_2], False),
        ([word_1, "amoadd.w x5,x0,(x6) = 0x101 -> 0x101"], True),
        ([word_1, "amoadd.w x5,x0,(x6) = 0x202 -> 0x202"], False),
        (["lbu x5,1(x6) = 1", word_1], True),
        (["lbu x5,1(x6) = 1", word_2], False),
        ([word_1, "sb x0,0(x6)", "lw x5,0(x6) = 0x100"], True),
        ([word_1, "sb x0,0(x6)", "lw x5,0(x6) = 0x200"], False),
    ):
        rows = [f"li x6,0 = {X:#x}", row]
        rows += [each for read in reads for each in (fence, read)]
        program = blank(stream(0, *rows), 1)
        assert (not rules_of([program], log, options)) == accepted, reads


# Memory holds 0, x8 has a 1, and nothing shows what the other registers have.
@MISSING
@pytest.mark.parametrize(
    ("rows", "values", "accepted"),
    [
        (["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"], [], True),
        (["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"], [5], True),
        # They are the results of the two AMOs, in either order.
        (
            ["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"],
            [5, 6],
            True,
        ),
        (
            ["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"],
            [6, 0, 5],
            True,
        ),
        (
            ["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"],
            [5, 7],
            False,
        ),
        (
            ["amoswap.w x0,x9,(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"],
            [5, 6, 7],
            False,
        ),
        (["sw x9,0(x6)", "cbo.inval (x6)"], [5, 0, 5], True),
        (["sw x9,0(x6)", "cbo.inval (x6)"], [5, 7], False),
        (["sw x9,0(x6)", "cbo.clean (x6)", "cbo.inval (x6)"], [5, 0], False),
        (["sw x9,0(x6)", "sw x10,0(x6)", "cbo.inval (x6)"], [5, 7, 0], True),
        (["sw x9,0(x6)", "sw x10,0(x6)", "cbo.inval (x6)"], [5, 7, 9], False),
        (["sw x9,0(x6)", "amoadd.w x0,x8,(x6)", "cbo.inval (x6)"], [5, 6], True),
        (["sw x9,0(x6)", "lw x5,0(x6) = 5", "amoadd.w x0,x8,(x6)"], [6], True),
        (["sw x9,0(x6)", "lw x5,0(x6) = 5", "amoadd.w x0,x8,(x6)"], [7], False),
        # A load may show only one of the bytes.
        (["sw x9,0(x6)", "lbu x5,0(x6) = 5", "amoadd.w x0,x8,(x6)"], [0x106], True),
        (["sw x9,0(x6)", "lbu x5,0(x6) = 5", "amoadd.w x0,x8,(x6)"], [0x107], False),
    ],
)
def test_reads_of_unknown_values_after_an_invalidate(
    rows: list[str], values: list[int], accepted: bool, options: Options
) -> None:
    """Each store wrote one value, however many a later cbo.inval may bring back."""
    setup = [f"li x6,0 = {X:#x}", "li x8,1 = 1"]
    loads = [f"lw x5,0(x6) = {value}" for value in values]
    stores = [i for i, row in enumerate(rows, 2) if row.startswith(("sw", "amo"))]
    program = blank(stream(0, *setup, *rows, *loads), *stores)
    assert (not rules_of([program], [home(), *ZEROS], options)) == accepted


@MISSING
def test_unknown_data_are_as_good_as_some_value(options: Options) -> None:
    """A trace is accepted if and only if some data for its stores explain it."""
    rng, seen = random.Random(0), Counter[bool]()
    writes = ("sw {},0(x6)", *(f"{name}.w x0,{{}},(x6)" for name in OPERATIONS[:4]))
    for _ in range(60):
        rows: list[str] = []
        stores: list[int] = []
        registers = ["x9", "x10"]
        others = rng.choices(
            ("write", "read", "read", "cbo.inval"), k=rng.randint(1, 4)
        )
        for kind in ("write", *others, "read"):
            if kind == "write" and registers:
                stores.append(len(rows) + 3)
                rows.append(rng.choice(writes).format(registers.pop()))
            elif kind == "cbo.inval" and len(registers) == 1:
                # After two of the AMOs it can take too long to decide.
                rows.append("cbo.inval (x6)")
            else:
                rows.append(f"lw x5,0(x6) = {rng.choice((0, 1, 1, 2))}")

        def accepted(*data: int) -> bool:
            """Whether the trace is, with this data in the two registers."""
            setup = [f"li {r},0 = {v:#x}" for r, v in zip(("x9", "x10"), data)]
            setup += [NOP] * (2 - len(setup))
            program = stream(0, f"li x6,0 = {X:#x}", *setup, *rows)
            return not rules_of([blank(program, *stores)], [home(), *ZEROS], options)

        values = [value & (1 << 64) - 1 for value in range(-2, 4)]
        some = any(accepted(*data) for data in itertools.product(values, repeat=2))
        assert accepted() == some, rows
        seen[some] += 1
    assert min(seen[True], seen[False]) > 20, seen


@MISSING
@pytest.mark.parametrize(
    ("first", "value", "second", "last"),
    [
        ("amoxor.w x0,x8,(x6)", 0, "amomin.w x0,x9,(x6)", 5),
        ("amoxor.w x0,x8,(x6)", 0, "amominu.w x0,x9,(x6)", 5),
        ("amoadd.w x0,x8,(x6)", 9, "amomax.w x0,x9,(x6)", 5),
        ("amoadd.w x0,x8,(x6)", 9, "amomaxu.w x0,x9,(x6)", 5),
        ("amoadd.w x0,x8,(x6)", 9, "amoadd.w x0,x9,(x6)", 20),
    ],
)
def test_two_amos_that_read_one_unknown_value(
    first: str, value: int, second: str, last: int, options: Options
) -> None:
    """The first load tells what it was, which the checker does not work out.

    So it does not accept the second load, whose value no other source explains.
    """
    setup = [f"li x6,0 = {X:#x}", "li x8,1 = 1", "li x9,5 = 5"]
    rows = [*setup, first, f"lw x5,0(x6) = {value}", "cbo.inval (x6)", second]
    program = blank(stream(0, *rows, f"lw x5,0(x6) = {last}"), 3, 6)
    # A record may show the second result too, and one unknown byte is enough.
    record = blank(stream(0, *rows[:-1], f"{second} -> {last}"), 3)
    others = {"ev": "init", "addr": X, "mask": 0xE, "data": 0}
    for one, log in itertools.product((program, record), ([], [others])):
        with pytest.raises(TraceError, match="may have written too many values"):
            report_of([one], [home(), *log], options)
    # With the value in the log it is an error.
    before = value ^ 1 if "xor" in first else value - 1
    for held in (before, before + 7):
        log = [home(), word(X, held, ev="init")]
        assert rules_of([program], log, options) == ["missing stores"]
    # Nothing is open if the second AMO can have read what the first one wrote, or if
    # nothing shows what it wrote itself.
    operand = 5 if "add" in second else 0
    other = blank(stream(0, *rows, f"lw x5,0(x6) = {value + operand}"), 3, 6)
    if "min" in second or operand:
        assert not rules_of([other], [home()], options)
    assert not rules_of([program[:-1]], [home()], options)


@MISSING
@pytest.mark.parametrize(
    ("rows", "rule"),
    [
        (["amoadd.w x5,x9,(x7) = 1 -> 7"], "AMO result"),
        (["lw x5,0(x7) = 1", "lw x5,0(x7) = 7"], "unknown value"),
        (["amoswap.w x0,x10,(x7)", "lw x5,0(x7) = 1", "lw x5,0(x7) = 7"], "CoWR"),
        # The AMO made a 2, whatever else is open.
        (
            ["sw x8,0(x7)", "amoadd.w x0,x8,(x7)", "lw x5,0(x7) = 7"],
            "missing stores",
        ),
    ],
)
def test_error_beside_values_that_leave_the_order_open(
    rows: list[str], rule: str, options: Options
) -> None:
    """The checker reports it although it cannot decide about another location."""
    setup = [f"li x6,0 = {X:#x}", f"li x7,0 = {Y:#x}", "li x8,1 = 1", "li x9,5 = 5"]
    unclear = ["amoxor.w x0,x8,(x6)", "lw x5,0(x6) = 0", "cbo.inval (x6)"]
    unclear += ["amomin.w x0,x9,(x6)", "lw x5,0(x6) = 5"]
    for code in ([*unclear, *rows], [*rows, *unclear], unclear):
        bare = [i for i, row in enumerate(code, 4) if "x0," in row and "amo" in row]
        streams = [blank(stream(0, *setup, *code), *bare)]
        if code is unclear:
            with pytest.raises(TraceError, match="too many stores are missing"):
                report_of(streams, [home()], options)
        else:
            assert rules_of(streams, [home()], options) == [rule]


@MISSING
@pytest.mark.parametrize("known", [0, 3], ids=["no byte", "three bytes"])
@pytest.mark.parametrize("name", OPERATIONS)
def test_amo_over_the_result_of_two_that_read_one_unknown_value(
    name: str, known: int, options: Options
) -> None:
    """Some initial value explains each word that the last AMO can make of any other."""
    rows = [f"li x6,0 = {X:#x}", "li x8,1 = 1", "amoxor.w x0,x8,(x6)"]
    rows += ["cbo.inval (x6)", "amoxor.w x0,x8,(x6)", f"{name}.w x0,x0,(x6)"]
    log = [{"ev": "init", "addr": X, "mask": 0xE, "data": 0}] if known else []
    for value in (0, 1, 0xFFFF_FFFB):
        held = [0] if known and value > 0xFF else [0, value]
        results = [order_check._amo_result(name, old, 0, 4) for old in held]
        load = f"lw x5,0(x6) = {extended(value, 4):#x}"
        program = blank(stream(0, *rows, load), 2, 4, 5)
        accepted = value in results
        assert (not rules_of([program], [home(), *log], options)) == accepted, value


@MISSING
@pytest.mark.parametrize("row", ["sw x0,0(x6)", "amoswap.w x0,x0,(x6)"])
def test_store_of_known_data_over_an_unknown_value(row: str, options: Options) -> None:
    """The data do not depend on that value, which a cbo.inval may bring back."""
    rows = [f"li x6,0 = {X:#x}", "li x8,1 = 1", row, "cbo.inval (x6)"]
    rows.append("amoxor.w x0,x8,(x6)")
    for values, accepted in (([1], True), ([7], True), ([7, 7], True), ([7, 8], False)):
        loads = [f"lw x5,0(x6) = {value}" for value in values]
        program = blank(stream(0, *rows, *loads), 2, 4)
        assert (not rules_of([program], [home()], options)) == accepted, values


@MISSING
@pytest.mark.parametrize("name", OPERATIONS)
def test_missing_amo_over_the_value_that_it_returned(
    name: str, options: Options
) -> None:
    """A cbo.inval left a 0 or a 1, the record tells which, and any operand will do."""
    rows = [f"li x6,0 = {X:#x}", "li x7,1 = 1", "sw x7,0(x6)", "cbo.inval (x6)"]
    full = (1 << 32) - 1
    for read, value in itertools.product((0, 1), (0, 1, 2)):
        amo = f"{name}.w x5,x9,(x6) = {read}"
        program = blank(stream(0, *rows, amo, f"lw x5,0(x6) = {value}"), 2, 4)
        accepted = any(
            order_check._amo_result(name, read, operand & full, 4) == value
            for operand in range(-2, 4)
        )
        log = [home(), *ZEROS]
        assert (not rules_of([program], log, options)) == accepted, (read, value)


@MISSING
@pytest.mark.parametrize("name", OPERATIONS)
def test_missing_amo_reads_what_another_ones_record_shows(
    name: str, options: Options
) -> None:
    """The operand of the first AMO is not known, but the record has its result."""
    rows = [f"li x6,0 = {X:#x}", "li x8,1 = 1", f"{name}.w x0,x9,(x6) -> 5"]
    for written, accepted in ((6, True), (7, False), (1, False)):
        program = stream(0, *rows, f"amoadd.w x0,x8,(x6) -> {written}")
        assert (not rules_of([program], [home()], options)) == accepted, written


@MISSING
@pytest.mark.parametrize(
    ("amo", "written", "value", "accepted"),
    [
        ("amoadd.w x0,x8,(x6)", 6, 6, True),
        ("amoadd.w x0,x8,(x6)", 1, 1, True),
        ("amoadd.w x0,x8,(x6)", 6, 1, False),
        ("amoadd.w x0,x8,(x6)", 1, 6, False),
        ("amoadd.w x0,x8,(x6)", 2, 2, False),
        ("amoand.w x0,x0,(x6)", 0, 0, True),
        ("amoand.w x0,x0,(x6)", 0, 5, False),
    ],
)
def test_missing_amo_whose_record_shows_what_it_wrote(
    amo: str, written: int, value: int, accepted: bool, options: Options
) -> None:
    """It read a 5 or a 0 after a cbo.inval, and a load must have what it wrote."""
    rows = [f"li x6,0 = {X:#x}", "li x7,5 = 5", "li x8,1 = 1", "sw x7,0(x6)"]
    rows += ["cbo.inval (x6)", f"{amo} -> {written}", f"lw x5,0(x6) = {value}"]
    log = [home(), *ZEROS]
    assert (not rules_of([stream(0, *rows)], log, options)) == accepted


@MISSING
def test_unknown_bytes_of_many_missing_stores(options: Options) -> None:
    """However many values they may have written, each of them wrote only one."""
    for count in range(1, 5):
        stores = [f"sb x{20 + i},0(x6)" for i in range(count)]
        for shown, accepted in ((count, True), (count + 1, False)):
            loads = [f"lbu x5,0(x6) = {7 + i}" for i in range(shown)]
            rows = [f"li x6,0 = {X:#x}", *stores, "cbo.inval (x6)", *loads]
            program = blank(stream(0, *rows), *range(1, count + 1))
            log = [home(), *ZEROS]
            assert (not rules_of([program], log, options)) == accepted, (count, shown)


@MISSING
def test_loads_of_missing_stores_that_other_harts_overwrite(options: Options) -> None:
    """Each hart may read its own store before the others can see it."""
    mine = ["sw x7,0({0})", "lw x5,0({0}) = 1", "fence r,r", "lw x5,0({1}) = 0"]
    programs = [
        [row.format("x6", "x8") for row in mine],
        [row.format("x8", "x6") for row in mine],
        ["sw x9,0(x6)"],
        ["sw x9,0(x8)"],
    ]
    streams = [stream(hart, *HELD, *rows) for hart, rows in enumerate(programs)]
    assert not rules_of(streams, ZEROS, options)


@pytest.mark.parametrize("fence", ["fence rw,rw", NOP], ids=["fence", "no fence"])
def test_loads_agree_on_an_initial_value(fence: str) -> None:
    """The log need not have it, but a location had one value before every store."""
    setup = [f"li x6,0 = {X:#x}", "li x8,1 = 1"]
    load, amo = "lw x5,0(x6) = {}", "amoadd.w x5,x8,(x6) = {} -> {}"
    for rows, accepted in (
        ([load.format(5), load.format(5)], True),
        ([load.format(5), load.format(7)], False),
        ([load.format(5), "lbu x5,0(x6) = 5"], True),
        ([load.format(5), "lbu x5,1(x6) = 5"], False),
        ([load.format(5), amo.format(5, 6), load.format(6)], True),
        ([load.format(5), amo.format(6, 7), load.format(7)], False),
    ):
        program = stream(0, *setup, *(each for row in rows for each in (fence, row)))
        amos = [swapped(X, *values, 4) for values in ((5, 6), (6, 7))]
        log = [
            event for event in amos if amo.format(event["old"], event["data"]) in rows
        ]
        assert (not rules_of([program], [home(), *log])) == accepted, rows
        assert (not rules_of([program], [home()], INCOMPLETE)) == accepted, rows


@pytest.mark.parametrize(("value", "accepted"), [(1, True), (0, False)])
def test_missing_invalidate_may_leave_what_the_log_left(
    value: int, accepted: bool
) -> None:
    """A load after hart 1's cbo.inval can read the newest store, but none before it."""
    mine = ["sw x7,0(x6)", "amoadd.w x5,x0,(x8) = 2 -> 2", "fence rw,rw"]
    mine.append(f"lw x5,0(x6) = {value}")
    other = ["cbo.inval (x6)", "fence rw,rw", "amoswap.w x5,x10,(x8) = 0 -> 2"]
    streams = [stream(0, *HELD, *mine), stream(1, *HELD, *other)]
    log = [home(), *ZEROS, stored(X, 1)]
    assert (not rules_of(streams, log, INCOMPLETE)) == accepted


@pytest.mark.parametrize(
    ("rows", "value", "rules"),
    [
        (["sw x7,0(x6)", "cbo.inval (x6)"], 0, []),
        (["sw x7,0(x6)", "cbo.inval (x6)"], 7, ["unknown value"]),
        (["sw x7,0(x6)", "cbo.clean (x6)", "cbo.inval (x6)"], 0, ["CoWR"]),
        (["amoswap.w x0,x10,(x6)"], 2, []),
        (["amoswap.w x0,x10,(x6)"], 0, ["CoWR"]),
        (["amoswap.w x0,x10,(x6)"], 1, ["unknown value"]),
    ],
)
def test_report_of_a_load_after_missing_operations(
    rows: list[str], value: int, rules: list[str]
) -> None:
    """The report says that a value is too old, or that the location never held it."""
    program = stream(0, *HELD, *rows, f"lw x5,0(x6) = {value}")
    if rows[0].startswith("amo"):
        blank(program, len(HELD))
    assert rules_of([program], [home(), *ZEROS], INCOMPLETE) == rules


def test_incomplete_logs_match_the_solver() -> None:
    """Without any store in the log, a trace is judged as RVWMO judges its results."""
    rng, seen = random.Random(0), Counter[bool]()
    free = Machine(rules=frozenset(), atomicity=False, cache_block_order=False)

    def results(execution: Execution) -> tuple[object, ...]:
        return tuple(sorted(execution.results.items()))

    def explained(program: Program, machine: Machine) -> list[Execution]:
        """Return the executions in which no load has another hart's store."""
        return [
            execution
            for execution in executions(program, machine)
            if all(
                writer is None or writer[0] == op[0]
                for op, access in execution.accesses.items()
                if access.kind == "R"
                for _, writer in access.writers
            )
        ]

    for _ in range(24):
        columns = []
        for hart in range(2):
            # Each hart stores to x and reads it back.  In between it loads what the
            # other hart stores then.
            apart = ("x8", "x7") if hart else ("x7", "x8")
            rows = [f"sw x10,0({rng.choice(('x6', 'x6', 'x6', 'x7'))})"]
            rows += ["fence w,r", f"lw x20,0({apart[0]})", f"sw x11,0({apart[1]})"]
            rows.append(rng.choice(("fence rw,rw", "fence rw,rw", "fence w,w")))
            pair = "lr.w x21,(x6); sc.w x22,x12,(x6)"
            rows.append(rng.choice(("lw x21,0(x6)", "amoadd.w x21,x12,(x6)", pair)))
            columns.append("; ".join(rows))
        held = "; ".join(
            f"{hart}:x6=x; {hart}:x7=y; {hart}:x8=z; "
            + "; ".join(f"{hart}:x1{i}={1 << i + 3 * hart}" for i in range(3))
            for hart in range(2)
        )
        program = parse(layout("missing", f"{held};", columns, "x=0"))
        allowed = {results(execution) for execution in explained(program, RVWMO)}
        found = {
            results(execution): execution for execution in explained(program, free)
        }
        for shown in rng.sample(sorted(found), min(len(found), 12)):
            trace = Trace(found[shown])
            trace.log = [e for e in trace.log if e["ev"] in ("open", "init")]
            for record in itertools.chain(*trace.streams.values()):
                del record["tag"], record["t"]
            report = trace.check(INCOMPLETE)
            accepted = shown in allowed
            assert report.accepted == accepted, (program.source, report.text())
            seen[accepted] += 1
    assert min(seen[True], seen[False]) > 20, seen


def test_missing_stores_and_amos_match_every_order() -> None:
    """The search agrees with one that goes through all the orders of a few stores."""
    rng, seen = random.Random(0), Counter[bool]()

    def possible(program: list[list[tuple[str, int, int, int, int]]]) -> bool:
        """Whether some order gives each AMO its value, as (name, first, size, ...)."""
        ops = [
            (hart, i, *op)
            for hart, row in enumerate(program)
            for i, op in enumerate(row)
        ]
        for order in itertools.permutations(ops):
            place = {op[:2]: n for n, op in enumerate(order)}
            if any(
                place[a[:2]] > place[b[:2]]
                for a, b in itertools.combinations(ops, 2)
                if a[0] == b[0]
                and (
                    any(
                        op[2] == "fence"
                        for op in ops
                        if op[0] == a[0] and a[1] < op[1] < b[1]
                    )
                    or max(a[3], b[3]) < min(a[3] + a[4], b[3] + b[4])
                )
                and "fence" not in (a[2], b[2])
            ):
                continue
            memory = bytearray(2)
            for _, _, name, first, size, value, read in order:
                if name == "amo" and memory != read.to_bytes(2, "little"):
                    break
                if name != "fence":
                    memory[first : first + size] = value.to_bytes(size, "little")
            else:
                return True
        return False

    for _ in range(300):
        program: list[list[tuple[str, int, int, int, int]]] = []
        for _ in range(2):
            row: list[tuple[str, int, int, int, int]] = []
            for _ in range(rng.randint(1, 3)):
                size = rng.choice((1, 2))
                first, value = rng.randrange(0, 2, size), rng.choice((0, 1, 0x101))
                row.append(("store", first, size, value & (1 << 8 * size) - 1, 0))
                read = rng.choice((0, 1, 0x100, 0x101))
                row += rng.choice(
                    ([], [("fence", 0, 0, 0, 0)], [("amo", 0, 2, value, read)])
                )
            program.append(row[:3])
        if sum(map(len, program)) > 6 or not any(
            op[0] == "amo" for op in itertools.chain(*program)
        ):
            continue
        streams = []
        for hart, ops in enumerate(program):
            rows = [f"li x6,0 = {X:#x}"]
            for name, first, size, value, read in ops:
                if name == "fence":
                    rows.append("fence rw,rw")
                    continue
                rows.append(f"li x7,0 = {value}")
                if name == "amo":
                    rows.append(f"amoswap.w x5,x7,(x6) = {read} -> {value}")
                else:
                    rows.append(f"{'sb' if size == 1 else 'sh'} x7,{first}(x6)")
            streams.append(stream(hart, *rows))
        report = report_of(streams, [word(X, 0, ev="init")], INCOMPLETE)
        assert report.accepted == possible(program), (program, report.text())
        seen[report.accepted] += 1
    assert min(seen[True], seen[False]) > 20


# An operation on x: its hart, name, first byte, size and operand, and the number of
# fences before it in its hart.
Op = tuple[int, str, int, int, int, int]
# For each byte of x, the values that a read may give, and those that may come back.
Held = tuple[tuple[frozenset[int], frozenset[int]], ...]
# For each operation, what it read and wrote if it is an AMO.
Results = tuple[tuple[int, int] | None, ...]


def applied(op: Op, held: Held) -> list[tuple[Held, tuple[int, int] | None]]:
    """Return what x may hold after an operation, each with an AMO's result."""
    _, name, first, size, operand, _ = op
    if name.startswith("cbo"):
        kept = 1 if name == "cbo.inval" else 0
        return [(tuple((byte[kept], byte[kept]) for byte in held), None)]
    found: list[tuple[Held, tuple[int, int] | None]] = []
    is_amo = name.startswith("amo")
    for read in itertools.product(*(byte[0] for byte in held)) if is_amo else [()]:
        old = int.from_bytes(bytes(read), "little")
        new = order_check._amo_result(name, old, operand, 4) if is_amo else operand
        after = list(held)
        for i, value in enumerate(new.to_bytes(size, "little"), start=first):
            after[i] = frozenset((value,)), held[i][1] | {value}
        found.append((tuple(after), (old, new) if is_amo else None))
    return found


def in_every_order(ops: Sequence[Op]) -> list[Results]:
    """Return the results that the operations have in one of their orders.

    A hart's operations keep their order across a fence and if they have a byte in
    common.
    """
    before = {
        i: {
            j
            for j, other in enumerate(ops[:i])
            if other[0] == op[0]
            and (
                other[5] < op[5]
                or other[2] < op[2] + op[3]
                and op[2] < other[2] + other[3]
            )
        }
        for i, op in enumerate(ops)
    }
    # The operations that came first, what they leave, and their results.
    seen: set[tuple[frozenset[int], Held, Results]] = set()
    zero = frozenset((0,))
    seen.add((frozenset(), ((zero, zero),) * 4, (None,) * len(ops)))
    todo = list(seen)
    while todo:
        done, held, results = todo.pop()
        for i, op in enumerate(ops):
            if i in done or not before[i] <= done:
                continue
            for after, result in applied(op, held):
                state = done | {i}, after, (*results[:i], result, *results[i + 1 :])
                if state not in seen:
                    seen.add(state)
                    todo.append(state)
    return sorted(
        {results for done, _, results in seen if len(done) == len(ops)}, key=str
    )


def recorded(
    ops: Sequence[Op], results: Results, shows: Sequence[tuple[bool, bool]]
) -> list[list[Record]]:
    """Return the streams of both harts.

    An AMO's record shows what it read only with a destination, and what it wrote only
    with a mask.
    """
    streams = []
    for hart in range(2):
        rows, hidden, fences = [f"li x6,0 = {X:#x}"], [], 0
        for op, result, (read, wrote) in zip(ops, results, shows, strict=True):
            owner, name, first, size, operand, before = op
            if owner != hart:
                continue
            rows += ["fence rw,rw"] * (before - fences)
            rows.append(f"li x7,0 = {operand:#x}")
            fences = before
            if name.startswith("cbo"):
                rows.append(f"{name} (x6)")
            elif result is None:
                rows.append(f"{'sb' if size == 1 else 'sh'} x7,{first}(x6)")
            else:
                hidden += [] if wrote else [len(rows)]
                shown = f"x5,x7,(x6) = {extended(result[0], 4):#x}"
                rows.append(f"{name}.w {shown if read else 'x0,x7,(x6)'}")
                rows[-1] += f" -> {result[1]:#x}"
        streams.append(blank(stream(hart, *rows), *hidden))
    return streams


def test_missing_amos_and_invalidates_match_every_order() -> None:
    """The search agrees with one that applies the operations one by one."""
    rng, seen = random.Random(0), Counter[bool]()
    names = (*OPERATIONS, *["store"] * 5, *["cbo.inval"] * 4, "cbo.clean", "cbo.flush")
    for _ in range(150):
        ops: list[Op] = []
        for hart in range(2):
            fences = 0
            for _ in range(rng.randint(1, 3)):
                fences += rng.random() < 0.4
                name, operand = rng.choice(names), rng.choice((0, 1, 2, 0xFF, 0x101))
                first, size = 0, 4
                if name == "store":
                    size = rng.choice((1, 2))
                    first, operand = (
                        rng.randrange(0, 2, size),
                        operand % (1 << 8 * size),
                    )
                ops.append((hart, name, first, size, operand, fences))
        amos = [i for i, op in enumerate(ops) if op[1].startswith("amo")]
        possible = in_every_order(ops) if amos else []
        for _ in range(4 if amos else 0):
            results = list(rng.choice(possible))
            if rng.random() < 0.6:
                # One AMO read something else.
                i, read = rng.choice(amos), rng.choice((0, 1, 2, 0xFF, 0x100, 0x101))
                new = order_check._amo_result(ops[i][1], read, ops[i][4], 4)
                results[i] = read, new
            shows = [(rng.random() < 0.7, rng.random() < 0.6) for _ in ops]

            def visible(found: Sequence[tuple[int, int] | None]) -> list[object]:
                """Return the parts of the AMOs' results that the records show."""
                return [
                    value
                    for result, shown in zip(found, shows, strict=True)
                    for value, show in zip(result or (), shown, strict=False)
                    if show
                ]

            accepted = visible(results) in map(visible, possible)
            streams = recorded(ops, tuple(results), shows)
            log = [home(), word(X, 0, ev="init")]
            report = report_of(streams, log, INCOMPLETE)
            assert report.accepted == accepted, (ops, results, shows, report.text())
            seen[accepted] += 1
    assert min(seen[True], seen[False]) > 60, seen


@pytest.mark.parametrize("complete", [True, False], ids=["all", "incomplete"])
def test_unknown_registers_are_as_good_as_some_value(complete: bool) -> None:
    """A trace is accepted if and only if some values in the registers explain it."""
    rng, seen = random.Random(complete), Counter[bool]()
    options = Options(complete=complete)
    # Every value that puts an access at a word of the log, and one outside of it.
    places = (X - 4, X, X + 4, Y - 4, Y, Y + 4, 0x4000_0000)
    for _ in range(120):
        held = {"x6": rng.choice(places), "x8": X, "x9": rng.choice(places)}
        rows, stores = [], []
        for tag in range(rng.randint(2, 4)):
            row = rng.choice(("sw x7", "sw x7", "sb x7", "sw x5", "sw x0", "lw x4"))
            base, offset = rng.choice(list(held)), rng.choice((0, 0, 4))
            rows.append(f"{row},{offset}({base})")
            if row == "lw x4":
                rows[-1] += f" = {rng.randint(0, 1)}"
            elif held[base] > 0x8000_0000 and rng.random() < 0.9:
                size = 1 if row == "sb x7" else 4
                event = stored(held[base] + offset, int(row != "sw x0"), size)
                # The event may have another tag or name another instruction.
                for name, own in (("tag", tag), ("order", tag + 4)):
                    if rng.random() < 0.3:
                        event[name] = own + (rng.random() < 0.1)
                stores.append(event)
            rows[-1] += f" # {tag}" if rng.random() < 0.5 else ""
        if rng.random() < 0.2:
            rng.shuffle(stores)
        log = [word(first, 0, ev="init") | {"mask": 0xFFF} for first in (X, Y)]
        log += stores

        def accepted(*setup: str) -> bool:
            """Whether the trace is, with these instructions in front of it."""
            known = [f"li x8,0 = {X:#x}", "li x7,1 = 1", *setup]
            program = stream(0, *known, *rows)
            return not rules_of([blank(program, *range(4, len(program)))], log, options)

        some = any(
            accepted(f"li x6,0 = {first:#x}", f"li x9,0 = {second:#x}")
            for first, second in itertools.product(places, repeat=2)
        )
        assert accepted(NOP, NOP) == some, (rows, log)
        seen[some] += 1
    assert min(seen[True], seen[False]) > 20, seen


@pytest.mark.parametrize("name", TRACED)
def test_hidden_addresses_leave_an_allowed_execution_accepted(name: str) -> None:
    """The checker finds registers that explain it, whatever the streams leave out."""
    rng = random.Random(name)
    found = list(itertools.islice(executions(SUITE[name].program), 100))
    for execution in rng.sample(found, min(4, len(found))):
        recorded = Trace(execution)
        for hart, records in recorded.streams.items():
            first = len(records) - len(execution.steps[hart])
            hidden = {number for number in range(5, 32) if rng.random() < 0.7}
            for record in records[:first]:
                if record["rd_addr"] in hidden:
                    record.update(insn=0x13, rd_addr=0, rd_wdata=0)
            blank(records, *range(first, len(records)))
        for options in (*MODES, *(replace(mode, complete=False) for mode in MODES)):
            report = recorded.check(options)
            assert report.accepted, report.text()


@pytest.mark.parametrize("tagged", [True, False], ids=["tags", "offsets"])
def test_many_unknown_registers_need_few_checks(
    tagged: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stores through a register rule out nearly all of its values at once."""
    monkeypatch.setattr(order_check, "_CHECKS", 4)
    registers = [number for number in range(1, 32) if number != 7]
    rows, log = ["li x7,1 = 1"], []
    for turn in range(3 if tagged else 2):
        for number in random.Random(turn).sample(registers, len(registers)):
            # Without tags only the distance between a register's stores tells it.
            offset = 4 * turn if tagged else 4 * number * turn
            tag = len(rows) % 64
            rows.append(f"sw x7,{offset}(x{number})")
            log.append(stored(X + 256 * number + offset, 1))
            if tagged:
                rows[-1] += f" # {tag}"
                log[-1]["tag"] = tag
    program = blank(stream(0, *rows), *range(1, len(rows)))
    report = report_of([program], log)
    assert report.accepted, report.text()
    assert report.counts["inferred addresses"] == len(rows) - 1


def test_search_checks_no_values_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two registers that can both explain a load are tried in one order only."""
    checked: list[object] = []
    run = order_check._Checker.run

    def counted(self: order_check._Checker) -> Report:
        checked.append(tuple(sorted(self.known.items())))
        return run(self)

    monkeypatch.setattr(order_check._Checker, "run", counted)
    rows = [f"li x8,0 = {X:#x}", "li x7,1 = 1", "sb x7,0(x6)", "sb x7,0(x9)"]
    for value, accepted in ((0x101, True), (0x10101, False)):
        checked.clear()
        program = blank(stream(0, *rows, f"lw x5,0(x8) = {value}"), 2, 3)
        log = [word(X, 0, ev="init")]
        assert bool(rules_of([program], log, INCOMPLETE)) != accepted
        assert len(checked) == len(set(checked)) > 2


def test_searches_that_do_not_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A trace that takes too long to decide is neither accepted nor rejected."""
    monkeypatch.setattr(order_check, "_CHECKS", 2)
    rows = ["li x7,1 = 1", "sw x7,0(x6)", "sw x7,0(x8)"]
    log = [stored(X, 1), stored(Y, 1)]
    with pytest.raises(TraceError, match="too many instructions have an address"):
        report_of([blank(stream(0, *rows), 1, 2)], log, INCOMPLETE)
    monkeypatch.setattr(order_check, "_STATES", 2)
    rows = [f"li x6,0 = {X:#x}", "li x7,1 = 1", "sb x7,0(x6)", "sb x7,1(x6)"]
    log = [word(X, 0, ev="init")]
    # Only a store of another hart could matter for a load.
    load = ("fence rw,rw", "lh x5,0(x6) = 0x101")
    assert not rules_of([stream(0, *rows, *load)], log, INCOMPLETE)
    rows.append("amoadd.w x5,x7,(x6) = 0x101 -> 0x102")
    with pytest.raises(TraceError, match="too many stores are missing"):
        report_of([stream(0, *rows)], log, INCOMPLETE)


STRIDED, UNIT = 0x0A73_60A7, 0x0203_60A7  # vsse32.v v1,(x6),x7 and vse32.v v1,(x6)


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_load_after_a_vector_store_of_unknown_extent(named: bool) -> None:
    """It may forward from the store's own writes and from no other place."""
    rows = [f"li x6,0 = {X:#x}", "li x7,8 = 8", f"{STRIDED:#x}", f"li x8,0 = {Y:#x}"]
    log = [word(first, 0, ev="init") for first in (X, X + 4, X + 8, Y)]
    for offset in (0, 8):
        event = stored(X + offset, 3, ev="write", src="vmu")
        del event["op"]
        log.append(event | ({"order": 2} if named else {}))
    for row, options, rules in (
        ("lw x5,8(x6) = 3", Options(), []),
        ("lw x5,4(x6) = 0", Options(), ["sample"]),
        ("lw x5,0(x8) = 0", Options(), ["sample"]),
        # A store that is not in the log may have written anywhere.
        ("lw x5,4(x6) = 3", INCOMPLETE, []),
    ):
        program = stream(0, *rows, f"{row} @ 9 # 9")
        assert rules_of([program], log, options) == rules


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_load_that_takes_some_bytes_from_a_vector_store(named: bool) -> None:
    """The store may not be visible yet, and another hart's came between them."""
    rows = [f"li x6,0 = {X:#x}", "li x7,8 = 8", f"{STRIDED:#x}", "ld x5,0(x6) = 3"]
    peer = stream(1, f"li x6,0 = {X:#x}", "li x7,9 = 9", "sw x7,4(x6)")
    event = stored(X, 3, ev="write", src="vmu") | ({"order": 2} if named else {})
    del event["op"]
    log = [word(first, 0, ev="init") for first in (X, X + 4)]
    log += [stored(X + 4, 9, hart=1), event]
    assert not rules_of([stream(0, *rows), peer], log)


def test_vector_store_beside_one_of_unknown_extent() -> None:
    """A write that both may have made does not make up for one that only one can."""
    rows = [f"li x6,0 = {X:#x}", "li x7,8 = 8", "vsetivli x0,2,e32,m1,ta,ma"]
    rows += [f"{UNIT:#x}", f"{STRIDED:#x}"]
    program = stream(0, *rows)
    first, second, other = (
        {k: v for k, v in stored(a, 3, ev="write", src="vmu").items() if k != "op"}
        for a in (X, X + 4, X + 8)
    )
    assert not rules_of([program], [first, second, first, other])
    assert not rules_of([program], [first, second])
    assert not rules_of([program], [first, second, first | {"order": 4}])
    assert rules_of([program], [first, first, other]) == ["lost store"]
    assert rules_of([program], [first | {"order": 4}, second]) == ["lost store"]
    assert not rules_of([program], [first, first, other], INCOMPLETE)


# -- Loads with several possible sources ---------------------------------------


def dependent(register: str, base: str) -> str:
    """Return the code that copies a base to x20 and makes it depend on a register."""
    return f"xor x20,{register},{register}; add x20,x20,{base}"


# Programs that store a value more than once, with x, y and z in x6, x8 and x9, the word
# after x in x16, 1 in x7 and 2 in x10.
REPEATED = {
    # A load that reads its hart's own AMO, SC or dependent store follows it, or what
    # that store depends on.  It also follows any equal store that came later.
    "own AMO": [
        f"amoswap.w x0,x7,(x6); lw x5,0(x6); {dependent('x5', 'x8')}; lw x12,0(x20)",
        "sw x7,0(x8); fence rw,rw; lw x5,0(x6); fence rw,rw; sw x7,0(x6)",
    ],
    "own SC": [
        "lr.w x5,(x6); sc.w x13,x7,(x6); lw x5,0(x6); "
        f"{dependent('x5', 'x8')}; lw x12,0(x20)",
        "sw x7,0(x8); fence rw,rw; lw x5,0(x6); fence rw,rw; sw x7,0(x6)",
    ],
    "own dependent store": [
        "lw x5,0(x8); sw x5,0(x6); lw x11,0(x6); "
        f"{dependent('x11', 'x9')}; sw x7,0(x20)",
        "lw x5,0(x9); fence rw,rw; sw x7,0(x8); sw x7,0(x6)",
    ],
    # Another hart stores a 0 over a 0 in the other half of what the load reads.
    "wider load of an own AMO": [
        f"amoswap.w x0,x7,(x6); ld x5,0(x6); {dependent('x5', 'x8')}; lw x12,0(x20)",
        "sb x0,4(x6); sw x7,0(x8); fence rw,rw; lw x5,0(x6)",
    ],
    "wider load of an own SC": [
        "lr.w x5,(x6); sc.w x13,x7,(x6); ld x5,0(x6); "
        f"{dependent('x5', 'x8')}; lw x12,0(x20)",
        "sb x0,4(x6); sw x7,0(x8); fence rw,rw; lw x5,0(x6)",
    ],
    "wider load of an own dependent store": [
        "lw x5,0(x8); sw x5,0(x6); ld x11,0(x6); "
        f"{dependent('x11', 'x9')}; sw x7,0(x20)",
        "sb x0,4(x6); lw x5,0(x9); fence rw,rw; sw x7,0(x8)",
    ],
    # A load can have read nothing newer than what its hart's next access to the
    # location read or overwrote.
    "load before an own store": [
        "lw x5,0(x8); fence r,r; lw x11,0(x6); sw x10,0(x6)",
        "lw x5,0(x6); fence rw,rw; sw x7,0(x8)",
        "sw x0,0(x6)",
    ],
    "load before an own AMO": [
        "lw x5,0(x8); fence r,r; lw x11,0(x6); amoswap.w x0,x10,(x6)",
        "lw x5,0(x6); fence rw,rw; sw x7,0(x8)",
        "sw x0,0(x6)",
    ],
    "load before another load and a store": [
        "lw x5,0(x8); fence r,r; lw x11,0(x6); lw x12,0(x6); sw x10,0(x6)",
        "sw x7,0(x6); fence w,w; sw x7,0(x8)",
        "sw x0,0(x6)",
    ],
    # Two loads that returned different values keep their order.
    "loads of two values": [
        f"lw x5,0(x8); {dependent('x5', 'x6')}; lw x11,0(x20); lw x12,0(x6); "
        f"{dependent('x12', 'x9')}; lw x13,0(x20)",
        "sw x7,0(x9); fence w,w; sw x7,0(x8)",
        "sw x7,0(x6); sw x0,0(x6)",
    ],
    # The store that an LR read is the last one before the SC.
    "LR before an equal store": [
        "lr.w x5,(x6); sc.w x11,x10,(x6)",
        "sw x7,0(x6); sw x0,0(x6)",
    ],
    "LR after an equal store": [
        f"lr.w x5,(x6); sc.w x11,x10,(x6); {dependent('x5', 'x8')}; lw x13,0(x20)",
        "sw x7,0(x6); sw x7,0(x8); fence w,w; sw x0,0(x6)",
    ],
    # Hart 1 shows that its 0 came before the SC, whose place the log does not tell.
    "store between an LR and an SC to other bytes": [
        "lr.w x5,(x6); sw x7,0(x6); sc.w x11,x10,(x16)",
        "sw x7,0(x6); sw x0,0(x6); fence w,r; lw x5,0(x16)",
    ],
    "store after an SC to other bytes": [
        "lr.w x5,(x6); sc.w x11,x10,(x16); sw x7,0(x6)",
        "sw x7,0(x6); sw x0,0(x6); fence w,r; lw x5,0(x16)",
    ],
    "load between an LR and an SC to other bytes": [
        "lr.w x5,(x6); lw x12,0(x6); sc.w x11,x10,(x16)",
        "sw x7,0(x6); sw x0,0(x6); fence w,r; lw x5,0(x16)",
        "sw x7,0(x6)",
    ],
    "LR and an SC to other bytes": [
        f"lr.w x5,(x6); sc.w x11,x10,(x16); {dependent('x5', 'x8')}; lw x13,0(x20)",
        "sw x7,0(x6); sw x7,0(x8); fence w,w; sw x0,0(x6)",
    ],
}


@pytest.mark.parametrize("columns", REPEATED.values(), ids=REPEATED)
def test_value_with_several_sources_is_judged_as_the_solver_judges_it(
    columns: list[str],
) -> None:
    """What the harts did before and after a load can tell what the load read.

    RVWMO's own executions come first, because a weaker machine can reach the same
    values with an order of the stores that RVWMO does not allow.
    """
    held = {6: X, 8: Y, 9: THIRD, 16: X + 4, 7: 1, 10: 2}
    init = [f"int64_t {name}=0" for name in "xyz"]
    init += [f"{h}:x{n}={v}" for h in range(len(columns)) for n, v in held.items()]
    test = scratch("; ".join(init) + ";", columns, "x=0").program
    allowed = {observable(execution) for execution in executions(test)}
    seen = set()
    for execution in itertools.chain(*(executions(test, m) for m in (RVWMO, *WEAKER))):
        key = observable(execution)
        if key in seen:
            continue
        seen.add(key)
        recorded = Trace(execution)
        # Without the samples nothing but its value shows what a load read.
        for record in itertools.chain(*recorded.streams.values()):
            del record["tag"], record["t"]
        recorded.log = [event for event in recorded.log if event["ev"] != "load"]
        for options in MODES:
            report = recorded.check(options)
            assert report.accepted == (key in allowed), report.text()
    assert allowed < seen


@pytest.mark.parametrize(
    ("rows", "accepted"),
    [
        (["lw x11,0(x20) = 1"], True),
        (["lw x11,0(x20) = 0"], False),
        # The record does not show what these returned.
        (["lw x0,0(x20)"], True),
        (["0x000a2287"], True),  # flw f5,0(x20)
        # The 1 is from a store of the hart that lies between the loads, or can be.
        (["lw x11,0(x20) = 0", "sw x7,0(x6)"], True),
        (["lw x11,0(x20) = 0", "0x0a7360a7"], True),  # vsse32.v v1,(x6),x7
        # The other half that these read has a byte with two sources as well.
        (["ld x11,0(x20) = 0"], False),
        (["ld x11,0(x20) = 1"], True),
    ],
    ids=["1", "0", "x0", "flw", "store", "vector store", "ld 0", "ld 1"],
)
def test_loads_that_returned_different_values_keep_their_order(
    rows: list[str], accepted: bool
) -> None:
    """The first one follows the read of a flag, and a later load needs the second.

    Hart 2 stores a 0 over a 0 in two bytes, so the loads may have read either of them.
    """
    reader = stream(
        0,
        *HELD,
        "lw x5,0(x8) = 1",
        "xor x20,x5,x5 = 0",
        f"add x20,x20,x6 = {X:#x}",
        *rows,
        "lw x12,0(x6) = 1",
        "xor x20,x12,x12 = 0",
        f"add x20,x20,x9 = {THIRD:#x}",
        "lw x13,0(x20) = 0",
    )
    writer = stream(1, *HELD, "sw x7,0(x9)", "fence w,w", "sw x7,0(x8)")
    other = stream(2, *HELD, "sb x0,0(x6)", "sb x0,4(x6)", "sw x7,0(x6)")
    before = [home(), *ZEROS, stored(X, 0, 1, hart=2), stored(X + 4, 0, 1, hart=2)]
    flag = [stored(THIRD, 1, hart=1), stored(Y, 1, hart=1)]
    log = [*before, stored(X, 1, hart=2), *flag]
    if len(rows) > 1:
        # Hart 0 stores the 1 instead of hart 2.
        other = other[:-1]
        log = [*before, word(X, 1, ev="write", src="vmu", hart=0), *flag]
        if rows[1] == "sw x7,0(x6)":
            # This follows the first load, and that one the flag.
            log = [*before, *flag, stored(X, 1)]
    for options in (*MODES, INCOMPLETE):
        log = [dict(event) for event in log]
        rules = rules_of([reader, writer, other], log, options)
        assert rules == ([] if accepted else ["cycle"])


@pytest.mark.parametrize(
    ("between", "writer", "accepted"),
    [(NOP, 2, False), ("0x0a7360a7", 2, False), ("0x0a7360a7", 0, True)],
    ids=["no store", "store without a write", "store"],
)
def test_vector_loads_around_a_store_of_unknown_extent(
    between: str, writer: int, accepted: bool
) -> None:
    """If it made a write, it may have made it between them, and they have no order.

    The strided store is hart 0's.  That hart loads a flag, then a 0 with an address
    that depends on the flag, then a 1 with the 0 after it, and then a 1 in place of
    that 0.  Hart 1 stores a 2 there and then the flag.  The first load has two sources,
    the initial 0 and hart 2's.
    """
    mine = stream(
        0,
        *HELD,
        "lw x5,0(x8) = 1",
        "xor x20,x5,x5 = 0",
        f"add x20,x20,x6 = {X:#x}",
        "vsetivli x0,1,e32,m1,ta,ma",
        "vle32.v v2,(x20)",
        between,
        "vsetivli x0,2,e32,m1,ta,ma",
        "vle32.v v3,(x6)",
        "lw x5,4(x6) = 1",
    )
    peer = stream(1, *HELD, "sw x10,4(x6)", "fence w,w", "sw x7,0(x8)")
    late = "sw x7,0(x6)" if writer else NOP
    other = stream(2, *HELD, "sw x0,0(x6)", late, "sw x7,4(x6)")
    source = stored(X, 1, hart=writer)
    if not writer:
        source = word(X, 1, ev="write", src="vmu", hart=0)
    read: Record = {"ev": "read", "src": "vmu", "hart": 0}
    log = [
        home(),
        *ZEROS,
        stored(X, 0, hart=2),
        word(X, 0, **read, order=9, v0=0, v1=1),
        source,
        word(X, 1, **read, order=12, v0=2, v1=2) | {"mask": 0xFF},
        stored(X + 4, 1, hart=2),
        stored(X + 4, 2, hart=1),
        stored(Y, 1, hart=1),
    ]
    rules = rules_of([mine, peer, other], log, RVWMO_ONLY)
    assert rules == ([] if accepted else ["cycle"])


@pytest.mark.parametrize("options", MODES, ids=["complete", "rvwmo-only"])
@pytest.mark.parametrize(
    ("before", "after", "value", "accepted"),
    [
        (NOP, NOP, None, False),
        ("0x0a7360a7", NOP, 1, True),
        (NOP, "0x0a7360a7", 2, False),
    ],
    ids=["no vector store", "equal data", "other data"],
)
def test_vector_load_near_a_store_of_unknown_extent(
    before: str, after: str, value: int | None, accepted: bool, options: Options
) -> None:
    """If the store can have supplied the load, that one need not follow the hart's SC.

    The strided store is hart 0's, before or after its vector load.  Then hart 0 loads a
    0 from y, where hart 1 stored a 1 before it still loaded a 0 from x.
    """
    rows = ["lr.w x5,(x6) = 0", "sc.w x12,x7,(x6) = 0", before]
    rows += ["vsetivli x0,1,e32,m1,ta,ma", "vle32.v v3,(x6)", after]
    mine = stream(0, *HELD, *rows, "fence r,r", "lw x13,0(x8) = 0")
    peer = stream(1, *HELD, "sw x7,0(x8)", "fence rw,rw", "lw x5,0(x6) = 0")
    sc = {k: v for k, v in stored(X, 1, ev="sc", ok=1).items() if k != "op"}
    read = word(X, 1, ev="read", src="vmu", hart=0, order=len(HELD) + 4, v0=1, v1=1)
    log = [home(), *ZEROS, stored(Y, 1, hart=1), sc, read]
    if value is not None:
        log.append(word(X, value, ev="write", src="vmu", hart=0))
    if value == 1:
        log[-2:] = [log[-1], read | {"v1": 2}]
    rules = rules_of([mine, peer], log, options)
    assert rules == ([] if accepted else ["cycle"])


# A load whose address follows from the flag that hart 1 stored in y.
FLAGGED = ("lw x5,0(x8) = 1", "xor x20,x5,x5 = 0", f"add x20,x20,x6 = {X:#x}")


@MISSING
@pytest.mark.parametrize("last", [False, True], ids=["first hart", "last hart"])
@pytest.mark.parametrize(
    ("before", "row", "data", "after", "peers", "log"),
    [
        # The last load seems to have read hart 1's 2, and so the one before the store
        # to have read the 1 before that 2.
        (
            [*FLAGGED, "lw x11,0(x20) = 1"],
            "sw x29,0(x30)",
            2,
            ["lw x12,0(x6) = 2"],
            ["sw x7,0(x6); sw x10,0(x6); sw x7,0(x6); fence w,w; sw x7,0(x8)"],
            [
                stored(X, 1, hart=1),
                stored(X, 2, hart=1),
                stored(X, 1, hart=1),
                stored(Y, 1, hart=1),
            ],
        ),
        (
            ["lr.w x5,(x6) = 1"],
            "sw x29,0(x30)",
            2,
            ["lw x12,0(x6) = 2", "sc.w x13,x7,(x6) = 0"],
            ["sw x7,0(x6); sw x10,0(x6); sw x7,0(x6)"],
            [stored(X, 1, hart=1), stored(X, 2, hart=1), stored(X, 1, hart=1)],
        ),
        # The cbo.inval brought back hart 1's 2.
        (
            [*FLAGGED, "lb x11,0(x20) = 1"],
            "cbo.inval (x30)",
            0,
            ["lb x12,0(x6) = 2"],
            ["sb x7,0(x6); sb x10,0(x6); sb x7,0(x6); fence w,w; sw x7,0(x8)"],
            [
                stored(X, 1, 1, hart=1),
                stored(X, 2, 1, hart=1),
                stored(X, 1, 1, hart=1),
                stored(Y, 1, hart=1),
            ],
        ),
        # The store after the load seems to be the one in the log.
        (
            FLAGGED,
            "sb x29,0(x30)",
            3,
            ["lb x11,0(x20) = 1", "li x13,3 = 3", "sb x13,0(x6)"],
            ["sb x7,0(x6); sb x10,0(x6); fence w,w; sw x7,0(x8); sb x7,0(x6)"],
            [
                *(
                    stored(X, 1, 1, hart=1),
                    stored(X, 2, 1, hart=1),
                    stored(Y, 1, hart=1),
                ),
                *(stored(X, 3, 1, hart=0), stored(X, 1, 1, hart=1)),
            ],
        ),
        # The first load seems to have come after hart 1's store to its third byte, and
        # so the second one after the store before that.
        (
            [],
            "sb x29,2(x30)",
            5,
            [
                "lw x11,0(x6) = 0x50001",
                "lb x12,0(x6) = 1",
                "xor x20,x12,x12 = 0",
                f"add x20,x20,x8 = {Y:#x}",
                "sw x7,0(x20)",
            ],
            [
                "li x13,5 = 5; sb x7,0(x6); sb x10,0(x6); lw x5,0(x8) = 1; "
                "fence r,w; sb x7,0(x6); fence w,w; sb x13,2(x6)"
            ],
            [
                *(
                    stored(X, 1, 1, hart=1),
                    stored(X, 2, 1, hart=1),
                    stored(Y, 1, hart=0),
                ),
                *(stored(X, 1, 1, hart=1), stored(X + 2, 5, 1, hart=1)),
            ],
        ),
        # The load seems to show what the location held first, or what the store before
        # it wrote.
        (
            [],
            "sw x29,0(x30)",
            0x0202_0202,
            ["lw x12,0(x6) = 0x2020202"],
            ["lw x5,0(x6) = 0x5050505; sw x7,0(x6)"],
            [None, stored(X, 1, hart=1)],
        ),
        (
            [],
            "sw x29,0(x30)",
            0x0202_0202,
            ["lw x12,0(x6) = 0x2020202"],
            [
                "lw x5,0(x8) = 1; fence rw,rw; sw x7,0(x6)",
                "lw x5,0(x6) = 1; fence rw,rw; sw x7,0(x8)",
            ],
            [None, stored(Y, 1, hart=2), stored(X, 1, hart=1)],
        ),
        (
            ["sw x28,0(x6)"],
            "sw x29,0(x30)",
            0x0202_0202,
            ["lw x12,0(x6) = 0x2020202"],
            ["amoswap.w x5,x7,(x6) = 0x5050505"],
            [],
        ),
        # The sample of its cache read has the store's bytes.
        (
            [],
            "sw x29,0(x30)",
            0x0202_0202,
            [],
            ["lw x5,0(x6) = 0x5050505; sw x7,0(x6)"],
            [
                None,
                word(X, 0x0202_0202, ev="load", op="load", hart=0, v0=0, v1=0),
                stored(X, 1, hart=1),
            ],
        ),
        # Here a DMA read shows what the location held first.
        (
            [],
            "sw x29,0(x30)",
            0x0202_0202,
            [],
            ["sw x7,0(x6)"],
            [
                None,
                word(X, 0x0202_0202, ev="load", op="load", hart=0, v0=0, v1=0),
                word(X, 0x0505_0505, ev="read", src="dma", hart=-1, v0=0, v1=0),
                stored(X, 1, hart=1),
            ],
        ),
        # An AMO that the log lacks too read what the store wrote.
        (
            [],
            "sw x29,0(x30)",
            0x0202_0202,
            [],
            ["amoadd.w x5,x7,(x6) = 0x2020202"],
            [],
        ),
    ],
    ids=[
        *("later load", "later load before an SC", "cbo.inval", "later store"),
        *("earlier load", "first value", "first value that excludes another"),
        *("missing data", "sample", "sample before a DMA read", "missing AMO"),
    ],
)
def test_store_without_an_address_may_explain_another_access(
    before: Sequence[str],
    row: str,
    data: int,
    after: list[str],
    peers: list[str],
    log: list[Record | None],
    last: bool,
    options: Options,
) -> None:
    """What a load read can follow from what another one of the hart read.

    If a store with no known address supplied that one, the conclusion is wrong, also
    where the other load has no part in the error that follows.  The first rows are
    those of hart 0, or with ``last`` those of the last hart, after its peers.
    """
    zeros = ZEROS[1:] if None in log else ZEROS
    events = [home(), *zeros]
    for event in log:
        if event is not None:
            hart = int(str(event["hart"]))
            events.append(
                event | {"hart": len(peers) - hart if last and hart >= 0 else hart}
            )
    cases = [(None, data, True), (THIRD + 4, data, False), (None, 0x7777_7777, False)]
    # A cbo.inval has no data.
    for base, value, accepted in cases if "x29" in row else cases[:2]:
        place = NOP if base is None else f"li x30,0 = {base:#x}"
        mine = [f"li x29,0 = {value:#x}", place, *before, row, *after]
        columns = [mine, *(peer.split("; ") for peer in peers)]
        if last:
            columns.reverse()
        streams = [stream(hart, *HELD, *rows) for hart, rows in enumerate(columns)]
        own = streams[-1 if last else 0]
        blank(own, *(i for i, record in enumerate(own) if record["mem_wmask"]))
        rules = rules_of(streams, events, options)
        assert (not rules) == accepted, (base, value, rules)


def widen(recorded: Trace, rng: random.Random) -> int:
    """Let each LW read a doubleword that has a byte with two sources in its other half.

    One more hart stores a 0 to that byte, which had a 0.  Return the number of loads.
    """
    execution, places = recorded.execution, list[int]()
    used = {
        byte // 4
        for access in execution.accesses.values()
        for byte in range(access.address, access.address + access.size)
        if access.kind != "C"
    }
    for op, access in execution.accesses.items():
        ins, first = execution.steps[op[0]][op[1]].ins, access.address
        if op[0] not in recorded.streams or ins.name != "lw":
            continue
        if not first % 8 and first // 4 + 1 not in used:
            assert access.read is not None and not access.read >> 31
            record = recorded.streams[op[0]][trace_writer.order_of(execution, op)]
            record["insn"] = encode(parse_instruction(ins.text.replace("lw", "ld", 1)))
            places.append(first + 4)
    hart, rows = len(execution.steps), []
    kept = [i for i, e in enumerate(recorded.log) if e["ev"] in ("open", "init")]
    for place in sorted(set(places)):
        rows += [f"li x6,0 = {place:#x}", "sb x0,0(x6)"]
        at = rng.randint(kept[-1] + 1, len(recorded.log))
        time = recorded.log[at - 1]["t"]
        event = stored(place, 0, 1, hart=hart, t=time, t0=time, ver=1)
        recorded.log.insert(at, event)
        for read in recorded.log[at + 1 :]:
            if "v0" in read and block(read) == block(event):
                read["v0"] = read["v1"] = int(str(read["v0"])) + 1
    code = program.CODE_BASE + hart * program.CODE_STRIDE
    recorded.streams[hart] = stream(hart, *rows, pc=code)
    return len(places)


@pytest.mark.parametrize(
    "name",
    [
        "CoRR",
        "CoWR",
        "CoRW",
        "CoRW1",
        "SB+rfi-fence.r.rs",
        "SB+amoswap.w-rfi-fence.r.rs",
        "SB+lrsc-rfi-fence.r.rs",
        "MP+fence.w.w+ctrl-rfi-addr",
        "MP+fence.w.w+fre-rfi-addr",
        "MP+fence.w.w+data-rfi-addr",
        "MP+fence.w.w+data-coi-rfi-addr",
    ],
)
def test_byte_with_two_sources_leaves_the_verdict(name: str) -> None:
    """The other bytes of a load still show what their only source tells."""
    test, rng = SUITE[name].program, random.Random(name)
    seen, wider = set(), 0
    for execution in itertools.chain(*(executions(test, m) for m in WEAKER)):
        key = observable(execution)
        if key in seen:
            continue
        seen.add(key)
        recorded = Trace(execution)
        # Nothing but its value shows what a load read.
        for record in itertools.chain(*recorded.streams.values()):
            del record["tag"], record["t"]
        verdicts = [recorded.check(options).accepted for options in MODES]
        wider += widen(recorded, rng)
        for options, accepted in zip(MODES, verdicts, strict=True):
            report = recorded.check(options)
            assert report.accepted == accepted, report.text()
    assert wider


# Hart 1 stored a 0 over a 0 in two bytes of x, so a load may have read either.
ZEROED = ("sb x0,1(x6)", "sb x0,4(x6)")
SAME = [stored(X + i, 0, 1, hart=1) for i in (1, 4)]
FENCED = pytest.mark.parametrize(
    "fence", ["fence rw,rw", NOP], ids=["fence", "no fence"]
)
ANY_MODE = pytest.mark.parametrize(
    "options",
    [*MODES, INCOMPLETE],
    ids=["complete", "rvwmo-only", "incomplete"],
)


def loads_of(first: int, second: int) -> list[tuple[str, str]]:
    """Return two loads of x that returned these values, for several pairs of sizes."""
    return [
        (f"{one} x5,0(x6) = {first}", f"{other} x5,0(x6) = {second}")
        for one, other in (("lbu", "lw"), *itertools.product(("lw", "ld"), repeat=2))
    ]


@MISSING
@FENCED
@pytest.mark.parametrize(
    ("rows", "logged", "possible"),
    [
        # The AMO read the initial 0.
        (["amoadd.w x0,x7,(x6)"], [], [1]),
        # The cbo.inval may have brought back either store or the 0.
        (
            ["sw x7,0(x6)", "sw x10,0(x6)", "cbo.inval (x6)", "amoadd.w x0,x0,(x6)"],
            [stored(X, 1), stored(X, 2), *reached("inval", X)],
            [0, 1, 2],
        ),
        # Nothing but the loads shows x11.
        (["sb x11,0(x6)"], [], [0, 1, 0x99]),
        (["lr.w x5,(x6) = 0", "sc.w x12,x11,(x6) = 0"], [], [0, 1, 0x99]),
        (["amoswap.w x0,x11,(x6)"], [], [0, 1, 0x99]),
    ],
    ids=["amoadd", "amoadd after cbo.inval", "sb", "sc", "amoswap"],
)
def test_loads_of_any_size_agree_on_a_missing_store(
    rows: list[str],
    logged: list[Record],
    possible: list[int],
    fence: str,
    options: Options,
) -> None:
    """Each of them read it, whatever may have supplied their other bytes."""
    log, peer = [home(), *ZEROS, *logged, *SAME], stream(1, *HELD, *ZEROED)
    for first, second in itertools.product((0, 1, 0x99), repeat=2):
        accepted = first == second and first in possible
        for loads in loads_of(first, second):
            mine = stream(0, *HELD, *rows, fence, loads[0], fence, loads[1])
            blank(
                mine, *(i for i, r in enumerate(mine) if not logged and r["mem_wmask"])
            )
            assert (not rules_of([mine, peer], log, options)) == accepted, loads


@MISSING
@FENCED
@pytest.mark.parametrize("other", ["sb x13,0(x6)", "amoor.w x0,x13,(x6)"])
@pytest.mark.parametrize(
    "rows",
    [
        ["sb x11,0(x6)"],
        ["lr.w x5,(x6) = 0", "sc.w x12,x11,(x6) = 0"],
        ["amoswap.w x0,x11,(x6)"],
        ["amoor.w x0,x11,(x6)"],
    ],
    ids=["sb", "sc", "amoswap", "amoor"],
)
def test_no_load_reads_another_harts_missing_store(
    rows: list[str], other: str, fence: str, options: Options
) -> None:
    """A hart's loads agree on its own store, also beside one that wrote a 3."""
    peer = blank(stream(1, *HELD, "li x13,3 = 3", *ZEROED, other), len(HELD) + 3)
    for first, second in ((1, 1), (3, 3), (0, 1), (1, 3), (3, 1)):
        for loads in loads_of(first, second):
            mine = stream(0, *HELD, *rows, fence, loads[0], fence, loads[1])
            blank(mine, *(i for i, record in enumerate(mine) if record["mem_wmask"]))
            rules = rules_of([mine, peer], [home(), *ZEROS, *SAME], options)
            assert (not rules) == (first == second), loads


@MISSING
@pytest.mark.parametrize("own", ["sw x7,0(x6)", "amoswap.w x0,x7,(x6)"])
@pytest.mark.parametrize(
    ("load", "other", "accepted"),
    [
        ("lw x5,0(x6) = 1", "sw x10,0(x6)", False),
        # The records of these do not show what they returned.
        ("lw x0,0(x6)", "sw x10,0(x6)", False),
        ("0x00032287", "sw x10,0(x6)", False),  # flw f5,0(x6)
        ("lw x0,0(x6)", "sb x10,1(x6)", False),
        ("lbu x0,0(x6)", "sb x10,1(x6)", True),
        (NOP, "sw x10,0(x6)", True),
        # Without a fence before it hart 1's store may come before hart 0's.
        ("lw x5,0(x6) = 1", "early", True),
        ("lw x0,0(x6)", "early", True),
    ],
    ids=[
        *("shown", "x0", "flw", "one common byte", "no common byte", "no load"),
        *("shown, early store", "x0, early store"),
    ],
)
def test_no_missing_store_comes_between_another_harts_store_and_load(
    load: str, other: str, accepted: bool, own: str, options: Options
) -> None:
    """The load read its own hart's store, whether or not its record shows the value.

    Hart 1's AMO reads what hart 0's first one wrote after that store.  Before the load,
    hart 0 reads what hart 1 wrote after its own store.
    """
    mine = [own, "fence rw,rw", "amoswap.w x11,x7,(x9) = 0 -> 1", "fence rw,rw"]
    mine += ["amoadd.w x12,x0,(x8) = 2 -> 2", "fence rw,rw", load]
    peer = ["amoadd.w x11,x0,(x9) = 1 -> 1", "fence rw,rw", other]
    if other == "early":
        peer = ["sw x10,0(x6)", *peer[:2]]
    peer += ["fence rw,rw", "amoswap.w x12,x10,(x8) = 0 -> 2"]
    streams = [stream(0, *HELD, *mine), stream(1, *HELD, *peer)]
    rules = rules_of(streams, [home(), *ZEROS], options)
    assert rules == ([] if accepted else ["missing stores"])


@MISSING
@FENCED
@pytest.mark.parametrize("name", ["lbu", "lw", "ld"])
@pytest.mark.parametrize(
    "row", ["sw x7,0(x6)", "amoadd.w x0,x7,(x6)", "amoor.w x0,x7,(x6)"]
)
def test_no_load_reads_what_another_harts_missing_invalidate_left(
    row: str, name: str, fence: str, options: Options
) -> None:
    """The hart stored a 1 over a 0, and only its own cbo.inval gives it the 0 again."""
    invalidate = ["fence rw,rw", "cbo.inval (x6)"]
    for mine, others, possible in (
        ([], [], [1]),
        ([], invalidate, [1]),
        (invalidate, [], [0, 1]),
    ):
        for value in (0, 1, 2):
            rows = [row, *mine, fence, f"{name} x5,0(x6) = {value}"]
            streams = [stream(0, *HELD, *rows), stream(1, *HELD, *others)]
            blank(streams[0], len(HELD))
            rules = rules_of(streams, [home(), *ZEROS], options)
            assert (not rules) == (value in possible), (mine, others, value)


@ANY_MODE
@FENCED
@pytest.mark.parametrize("last", ["load", "AMO", "another hart's load"])
@pytest.mark.parametrize("again", [False, True], ids=["alone", "cbo.inval"])
def test_loads_of_any_size_agree_on_an_unknown_first_value(
    again: bool, last: str, fence: str, options: Options
) -> None:
    """The first byte of x has no initial value in the log, and the other seven are 0.

    With ``again`` a cbo.inval may bring that value back after a store of a 1.
    """
    rows = ["sw x7,0(x6)", "cbo.inval (x6)"] if again else []
    log = [home(), word(X, 0, ev="init", mask=0xFE), *SAME]
    log += [stored(X, 1), *reached("inval", X)] if again else []
    for first, second in itertools.product((1, 0x11, 0x22), repeat=2):
        # Only one value other than the store's can be the first one.
        accepted = len({first, second} - ({1} if again else set())) < 2
        for one, other in loads_of(first, second):
            code, events = [*HELD, *rows, one, fence], log
            peer = [*HELD, *ZEROED]
            if last == "load":
                code.append(other)
            elif last == "AMO":
                code.append(f"amoadd.w x5,x0,(x6) = {second} -> {second}")
                events = [*log, word(X, second, ev="amo", hart=0, old=second)]
            else:
                peer.append(other)
            streams = [stream(0, *code), stream(1, *peer)]
            assert (not rules_of(streams, events, options)) == accepted, (one, other)


@ANY_MODE
def test_amos_agree_on_an_unknown_first_value(options: Options) -> None:
    """A cbo.inval may bring it back for each of two AMOs, and it is one value."""
    for values in itertools.product((1, 0x11, 0x22), repeat=2):
        rows, log = ["sw x7,0(x6)"], [home(), word(X, 0, ev="init", mask=0xFE)]
        log.append(stored(X, 1))
        for value in values:
            rows += ["cbo.inval (x6)", f"amoadd.w x5,x0,(x6) = {value} -> {value}"]
            log += [*reached("inval", X), word(X, value, ev="amo", hart=0, old=value)]
        # The AMOs may also have read the store's 1.
        accepted = len({*values} - {1}) < 2
        rules = rules_of([stream(0, *HELD, *rows)], log, options)
        assert (not rules) == accepted, values


@pytest.mark.parametrize(
    ("line_bytes", "offset"),
    [(64, 0), (32, 0), (32, 32)],
    ids=["line64", "line32-lo", "line32-hi"],
)
@pytest.mark.parametrize("sampled", [False, True], ids=["unsampled", "sampled"])
@pytest.mark.parametrize(
    "options", [*MODES, INCOMPLETE], ids=["complete", "rvwmo", "incomplete"]
)
def test_logged_cbo_inval_limits_earlier_loads(
    line_bytes: int, offset: int, sampled: bool, options: Options
) -> None:
    """A load before a logged cbo.inval cannot read that invalidate's own entry."""
    target = X + offset
    setup = (*HELD, f"addi x16,x6,{offset} = {target:#x}")
    base_log = [
        home(line_bytes),
        word(target, 0, ev="init"),
        word(Y, 0, ev="init"),
        stored(target, 1, hart=1, t=10),
        stored(Y, 1, hart=1, t=20),
    ]
    writer = stream(1, *setup, "sw x7,0(x16)", "fence w,w", "sw x7,0(x8)")
    for seen_x, expected in ((0, ["cycle"]), (1, [])):
        reader = stream(
            0,
            *setup,
            "lw x5,0(x8) = 1",
            "fence r,r",
            f"lw x11,0(x16) = {seen_x}",
            "cbo.inval (x6)",
        )
        log = [*base_log, *reached("inval", X, line_bytes, hart=0, t=30)]
        if sampled:
            for index, record in enumerate(reader):
                record.update(tag=index, t=25 + index)
            for index, record in enumerate(writer):
                record.update(tag=index, t=1 + index)
            log[3]["tag"], log[4]["tag"] = 6, 8
            log.insert(
                5,
                word(
                    Y,
                    1,
                    ev="load",
                    op="load",
                    hart=0,
                    t0=21,
                    t=24,
                    v0=1,
                    v1=1,
                    tag=6,
                ),
            )
            log.insert(
                6,
                word(
                    target,
                    seen_x,
                    ev="load",
                    op="load",
                    hart=0,
                    t0=8,
                    t=26,
                    v0=0,
                    v1=1,
                    tag=8,
                ),
            )
        assert rules_of([reader, writer], log, options) == expected


@pytest.mark.parametrize("op", ["clean", "flush"])
@pytest.mark.parametrize("line_bytes", [64, 32], ids=["line64", "line32"])
@pytest.mark.parametrize(
    "options", [*MODES, INCOMPLETE], ids=["complete", "rvwmo", "incomplete"]
)
def test_logged_cbo_clean_or_flush_limits_earlier_loads(
    op: str, line_bytes: int, options: Options
) -> None:
    """A load before a logged cbo.clean or cbo.flush excludes later stores."""
    writer = stream(1, *HELD, "sw x7,0(x6)", "fence w,w", "sw x7,0(x8)")
    overwriter = stream(2, *HELD, "sw x0,0(x6)")
    log = [
        home(line_bytes),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        stored(Y, 1, hart=1, t=20),
        *reached(op, X, line_bytes, hart=0, t=30),
        stored(X, 0, hart=2, t=40),
    ]
    for seen_x, expected in ((0, ["cycle"]), (1, [])):
        reader = stream(
            0,
            *HELD,
            "lw x5,0(x8) = 1",
            "fence r,r",
            f"lw x11,0(x6) = {seen_x}",
            f"cbo.{op} (x6)",
        )
        assert rules_of([reader, writer, overwriter], log, options) == expected


@pytest.mark.parametrize("op", ["clean", "flush", "inval", "clean-inval"])
@pytest.mark.parametrize("line_bytes", [64, 32], ids=["line64", "line32"])
@pytest.mark.parametrize(
    "options", [*MODES, INCOMPLETE], ids=["complete", "rvwmo", "incomplete"]
)
def test_load_after_logged_cbo_respects_floor(
    op: str, line_bytes: int, options: Options
) -> None:
    """A logged cbo.clean or cbo.flush advances floor for later loads on that hart."""
    writer = stream(
        1,
        *HELD,
        "sw x7,0(x6)",
        "fence w,w",
        "sw x7,0(x8)",
        "fence w,w",
        "sw x0,0(x6)",
    )
    maint = (
        ["cbo.clean (x6)", "cbo.inval (x6)"]
        if op == "clean-inval"
        else [f"cbo.{op} (x6)"]
    )
    cmo_events = (
        [
            *reached("clean", X, line_bytes, hart=0, t=18),
            *reached("inval", X, line_bytes, hart=0, t=20),
        ]
        if op == "clean-inval"
        else reached(op, X, line_bytes, hart=0, t=20)
    )
    log = [
        home(line_bytes),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        *cmo_events,
        stored(Y, 1, hart=1, t=30),
        stored(X, 0, hart=1, t=40),
    ]
    bad = [] if op == "inval" else ["cycle"]
    for seen_y, expected in ((0, bad), (1, [])):
        reader = stream(
            0,
            *HELD,
            *maint,
            "lw x5,0(x6) = 0",
            "xor x20,x5,x5 = 0",
            f"add x20,x20,x8 = {Y:#x}",
            f"lw x11,0(x20) = {seen_y}",
        )
        assert rules_of([reader, writer], log, options) == expected


@pytest.mark.parametrize("op", ["clean", "flush"])
def test_logged_cbo_floor_reports_cowr_and_coww(op: str) -> None:
    """A stale load or earlier-visible store after a logged cmo breaks coherence."""
    peer = stream(1, *HELD, "sw x7,0(x6)")
    reader = stream(0, *HELD, f"cbo.{op} (x6)", "lw x5,0(x6) = 0")
    load_log = [home(), *ZEROS, stored(X, 1, hart=1, t=10), *reached(op, X, t=20)]
    load_report = report_of([reader, peer], load_log)
    assert [v.rule for v in load_report.violations] == ["CoWR"]
    assert "came before 0:" in load_report.violations[0].text

    writer = stream(0, *HELD, f"cbo.{op} (x6)", "sw x10,0(x6)")
    before_peer = [
        home(),
        *ZEROS,
        stored(X, 2, hart=0, t=10),
        stored(X, 1, hart=1, t=20),
        *reached(op, X, t=30),
    ]
    peer_report = report_of([writer, peer], before_peer)
    assert peer_report.violations[0].rule == "CoWW"
    assert "came before 0:" in peer_report.violations[0].text

    own_only = [home(), *ZEROS, stored(X, 2, hart=0, t=10), *reached(op, X, t=20)]
    own_report = report_of([writer], own_only)
    assert own_report.violations[0].rule == "CoWW"
    assert "earlier 0:" in own_report.violations[0].text


@pytest.mark.parametrize("options", MODES, ids=["complete", "rvwmo"])
def test_lr_before_logged_cbo_inval_and_sc_other_word(options: Options) -> None:
    """A logged cbo.inval between LR and an SC to another word preserves the cycle."""
    reader = stream(
        0,
        *HELD,
        f"addi x16,x6,4 = {X + 4:#x}",
        "lr.w x5,(x6) = 0",
        "cbo.inval (x6)",
        "sc.w x12,x7,(x16) = 0",
    )
    writer = stream(1, *HELD, "sw x7,0(x6)")
    bad_log = [
        home(),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        *reached("inval", X, hart=0, t=20),
        word(X + 4, 1, ev="sc", ok=1, hart=0, t=30),
    ]
    assert rules_of([reader, writer], bad_log, options)
    ok_log = [
        home(),
        *ZEROS,
        *reached("inval", X, hart=0, t=10),
        word(X + 4, 1, ev="sc", ok=1, hart=0, t=20),
        stored(X, 1, hart=1, t=30),
    ]
    assert rules_of([reader, writer], ok_log, options) == []


@pytest.mark.parametrize("line_bytes", [64, 32], ids=["line64", "line32"])
@pytest.mark.parametrize(
    "options", [*MODES, INCOMPLETE], ids=["complete", "rvwmo", "incomplete"]
)
def test_peer_cbo_inval_before_load_and_own_cbo_inval_accepted(
    line_bytes: int, options: Options
) -> None:
    """An earlier peer cbo.inval at the same stage remains readable by the load."""
    reader = stream(
        0,
        *HELD,
        "lw x5,0(x8) = 1",
        "fence r,r",
        "lw x11,0(x6) = 0",
        "cbo.inval (x6)",
    )
    writer = stream(
        1,
        *HELD,
        "sw x7,0(x6)",
        "cbo.inval (x6)",
        "fence w,w",
        "sw x7,0(x8)",
    )
    peer_first = [
        home(line_bytes),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        *reached("inval", X, line_bytes, hart=1, t=15),
        stored(Y, 1, hart=1, t=20),
        *reached("inval", X, line_bytes, hart=0, t=30),
    ]
    assert rules_of([reader, writer], peer_first, options) == []

    own_first = [
        home(line_bytes),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        *reached("inval", X, line_bytes, hart=0, t=15),
        *reached("inval", X, line_bytes, hart=1, t=20),
        stored(Y, 1, hart=1, t=30),
    ]
    assert rules_of([reader, writer], own_first, options) == ["cycle"]


def test_logged_cbo_inval_on_clean_line_excludes_later_store() -> None:
    """A clean-line cbo.inval without its own cell entry still excludes later stores."""
    reader = stream(
        0,
        *HELD,
        "lw x5,0(x8) = 1",
        "fence r,r",
        "lw x11,0(x6) = 0",
        "cbo.inval (x6)",
    )
    writer = stream(
        1,
        *HELD,
        "sw x7,0(x6)",
        "cbo.clean (x6)",
        "fence w,w",
        "sw x7,0(x8)",
    )
    overwriter = stream(2, *HELD, "sw x0,0(x6)")
    log = [
        home(),
        *ZEROS,
        stored(X, 1, hart=1, t=10),
        *reached("clean", X, hart=1, t=15),
        stored(Y, 1, hart=1, t=20),
        *reached("inval", X, hart=0, t=30),
        stored(X, 0, hart=2, t=40),
    ]
    for options in (*MODES, INCOMPLETE):
        assert rules_of([reader, writer, overwriter], log, options) == ["cycle"]


@ANY_MODE
@pytest.mark.parametrize("name", ["lbu", "lw", "ld"])
@pytest.mark.parametrize("swapped", [False, True], ids=["reader first", "writer first"])
def test_first_value_that_a_later_load_shows(
    swapped: bool, name: str, options: Options
) -> None:
    """It also counts for the reads before that load, of any hart.

    Hart 1 stores a 0x11 to x, and the other hart's loads are in order.
    """
    log = [word(X, 0, ev="init", mask=0xFE), word(Y, 0, ev="init")]
    for first, second, accepted in (
        (0x22, 0x11, True),
        (0x11, 0x11, True),
        (0x22, 0x22, True),
        # The store came before the first load, and nothing else made a 0x22.
        (0x11, 0x22, False),
        # Then the store was not yet visible for the first load.
        (0x33, 0x22, False),
    ):
        reads = [f"{name} x5,0(x6) = {first}", "fence rw,rw"]
        reads += [f"{name} x5,0(x6) = {second}"]
        writes = ["li x11,0x11 = 0x11", "sb x11,0(x6)"]
        streams = [stream(0, *HELD, *reads), stream(1, *HELD, *writes)]
        if swapped:
            streams = [stream(0, *HELD, *writes), stream(1, *HELD, *reads)]
        events = [*log, stored(X, 0x11, 1, hart=int(not swapped))]
        assert (not rules_of(streams, events, options)) == accepted, (first, second)
    # A load of the value that the writer stored does not show the first one.
    for held in (0x11, 0x22):
        reads = [f"{name} x5,0(x6) = 0x11"]
        writes = [f"{name} x5,0(x6) = {held}", "li x11,0x11 = 0x11", "sb x11,0(x6)"]
        streams = [stream(0, *HELD, *reads), stream(1, *HELD, *writes)]
        if swapped:
            streams = [stream(0, *HELD, *writes), stream(1, *HELD, *reads)]
        events = [*log, stored(X, 0x11, 1, hart=int(not swapped))]
        assert not rules_of(streams, events, options), held
    # The writer itself shows what its flag held first, in a load that it did last.
    for held in (0, 1, 5):
        reads = ["lw x5,0(x8) = 1", "fence rw,rw", "lw x5,0(x6) = 0"]
        writes = [f"lw x5,0(x8) = {held}", "sw x7,0(x6)", "fence rw,rw", "sw x7,0(x8)"]
        streams = [stream(0, *HELD, *reads), stream(1, *HELD, *writes)]
        if swapped:
            streams = [stream(0, *HELD, *writes), stream(1, *HELD, *reads)]
        writer = int(not swapped)
        events = [word(X, 0, ev="init"), stored(X, 1, hart=writer)]
        events.append(stored(Y, 1, hart=writer))
        rules = rules_of(streams, events, options)
        assert (not rules) == (held == 1), held


# -- Reading traces ------------------------------------------------------------

GOOD_RECORD = stream(0, "li x5,1 = 1")[0]
GOOD_EVENT = word(X, 1, n=0, t=5, ev="store", op="store", hart=0, t0=1, ver=1)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"insn": None}, "missing insn"),
        ({"insn": "nop"}, "insn is not an integer: 'nop'"),
        ({"insn": 1 << 32}, "insn is too large: 0x100000000"),
        ({"rd_addr": 32}, "rd_addr is too large: 0x20"),
        ({"pc_rdata": float("inf")}, "pc_rdata is not an integer: inf"),
        ({"mem_addr": -8}, "mem_addr is negative: -8"),
        ({"hart": 1}, "the record belongs to hart 1"),
    ],
)
def test_malformed_rvfi_record(change: Record, message: str) -> None:
    """An RVFI record that cannot be used stops the check."""
    record = {k: v for k, v in (GOOD_RECORD | change).items() if v is not None}
    with pytest.raises(TraceError, match=re.escape(f"hart 0 RVFI line 1: {message}")):
        read_rvfi([json.dumps(record)], 0)


@pytest.mark.parametrize("value", [True, False])
def test_true_and_false_are_no_integers(value: bool) -> None:
    """They are values only for the two fields that tell yes from no."""
    record = GOOD_RECORD | {"trap": 1, "mem_rmask": 0, "tag": 0, "t": 0}
    amo = GOOD_EVENT | {"ev": "amo", "old": 0}
    sc = GOOD_EVENT | {"ev": "sc", "ok": 1}
    load = GOOD_EVENT | {"ev": "load", "op": "load", "v0": 0, "v1": 0}
    opened: Record = {"n": 0, "t": 0, "ev": "open", "schema": 1, "site": "a", "hart": 0}
    for known, unused in ((amo, "op"), (sc, "op"), (load, "ver")):
        del known[unused]
    cases: list[tuple[Callable[[list[str]], Sequence[object]], Record]]
    cases = [(lambda lines: read_rvfi(lines, 0), record)]
    cases += [(read_events, e) for e in (GOOD_EVENT, amo, sc, load, opened | home())]
    for read, good in cases:
        assert read([json.dumps(good)])
        for name in good.keys() - {"ev", "op", "site"}:
            line = json.dumps(good | {name: value})
            if name in ("trap", "ok"):
                (result,) = read([line])
                assert getattr(result, name) == value
                continue
            with pytest.raises(
                TraceError, match=f"1: {name} is not an integer: {value}"
            ):
                read([line])


def test_missing_rvfi_record() -> None:
    """The retirement order must have no gap."""
    late = GOOD_RECORD | {"order": 2}
    with pytest.raises(TraceError, match="line 2: order 2 follows 0"):
        read_rvfi(trace_writer.lines([GOOD_RECORD, late]), 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"ev": "fill"}, "line 1: unknown event 'fill'"),
        ({"ev": []}, "line 1: unknown event []"),
        ({"ver": None}, "store is missing ['ver'] and has unknown []"),
        ({"v0": 0}, "store is missing [] and has unknown ['v0']"),
        ({"op": "lr"}, "line 1: unknown op 'lr'"),
        ({"data": "zero"}, "data is not an integer: 'zero'"),
        ({"data": 1.5}, "data is not an integer: 1.5"),
        ({"mask": "-0x1"}, "mask is negative: -0x1"),
        ({"addr": 1 << 64}, "line 1: addr is too large: 0x10000000000000000"),
        ({"hart": -2}, "hart is negative: -2"),
        ({"hart": -1}, "hart -1 is for DMA and only for DMA"),
        ({"ev": "write", "op": None, "src": "dma"}, "hart -1 is for DMA and only"),
        ({"addr": X + 30}, "the access crosses a sector"),
        (
            dict.fromkeys(("mask", "data", "ver"))
            | {"ev": "cmo", "op": "clean", "addr": X + 4},
            f"line 1: {X + 4:#x} is not the start of a line",
        ),
        ({"ver": 2}, f"event 0: version 2 of sector {X:#x} follows 0"),
        ({"mask": 0}, "line 1: store has no byte"),
        ({"line_bytes": 64}, "store is missing [] and has unknown ['line_bytes']"),
    ],
)
def test_malformed_event(change: Record, message: str) -> None:
    """An event that does not follow the schema stops the check."""
    event = {k: v for k, v in (GOOD_EVENT | change).items() if v is not None}
    with pytest.raises(TraceError, match=re.escape(message)):
        check({}, read_events([json.dumps(event)]))


def test_event_at_the_highest_address() -> None:
    """Its address and its data have as many bits as there can be."""
    address, full = (1 << 64) - 32, (1 << 256) - 1
    event = GOOD_EVENT | {"addr": address, "mask": (1 << 32) - 1, "data": full}
    (read,) = read_events([json.dumps(event)])
    assert read.addr == address and set(read.bytes.values()) == {0xFF}


def test_log_of_a_hart_without_a_stream() -> None:
    """The checker cannot judge the stores of a hart whose instructions are missing."""
    recorded = one("MP", "11")
    assert recorded.check().accepted
    del recorded.streams[0]
    with pytest.raises(TraceError, match="hart 0 has no instruction stream"):
        recorded.check()
    # The open event of an L1D alone names its hart.
    opened: Record = {"n": 0, "t": 0, "ev": "open", "schema": 1, "site": "a", "hart": 1}
    with pytest.raises(TraceError, match="hart 1 has no instruction stream"):
        report_of([stream(0, "li x5,1 = 1")], [opened])


def test_malformed_log() -> None:
    """A log must be one complete run of the schema that the checker knows."""
    opened: Record = {"n": 0, "t": 0, "ev": "open", "schema": 1, "site": "a", "hart": 0}
    again, gap = opened | {"n": 1, "t": 9}, opened | {"n": 2, "site": "b"}
    load = word(X, 1, n=1, t=5, ev="load", op="load", hart=0, t0=1, v0=0, v1=1)
    for log, message in (
        (["{"], "event log line 1: "),
        (["[" * 100_000 + "]" * 100_000], "event log line 1: "),
        ([f'{{"n": 1{"0" * 5000}}}'], "event log line 1: "),
        (["1"], "event log line 1: expected a JSON object"),
        (trace_writer.lines([opened | {"schema": 2}]), "schema 2, not 1"),
        (trace_writer.lines([opened, gap]), "event 1 is missing or repeated"),
        (trace_writer.lines([opened, opened]), "event 1 is missing or repeated"),
        (trace_writer.lines([opened, again]), "a left reset again; a log has one run"),
        (
            trace_writer.lines([opened, again | {"site": "b"}]),
            "b and a both trace hart 0",
        ),
        (trace_writer.lines([opened, load]), "event 1: no such versions: 0 to 1"),
    ):
        with pytest.raises(TraceError, match=re.escape(message)):
            check({}, read_events(log))
    # Threads of a simulator may write events out of order.
    assert [
        e.n
        for e in read_events(
            trace_writer.lines([again | {"site": "b", "hart": 1}, opened])
        )
    ] == [
        0,
        1,
    ]


def files_of(recorded: Trace, directory: Path) -> list[str]:
    """Write the files of a trace, and return the arguments that check them."""
    contents = {"events": recorded.log}
    contents |= {f"hart{hart}": rows for hart, rows in recorded.streams.items()}
    arguments = []
    for name, records in contents.items():
        path = directory / f"{name}.jsonl"
        path.write_text("\n".join(trace_writer.lines(records)))
        arguments += ["--events" if name == "events" else "--rvfi", str(path)]
    return arguments


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The exit status is 0 for an accepted trace, 1 for a rejected and 2 for a bad one."""

    def run(recorded: Trace, *options: str) -> int:
        return order_check.main([*options, *files_of(recorded, tmp_path)])

    name = "MP+fence.w.w+fence.r.r"
    assert run(one(name, "11")) == 0
    assert capsys.readouterr().out.startswith("accepted\n")
    assert run(traces(name, "10", without(4))[0]) == 1
    assert capsys.readouterr().out.splitlines()[:2] == [
        "REJECTED",
        "global memory order (cycle):"
        f" 0:12 store {X:#x}=0x1 --fence w,w--> 0:14 store {Y:#x}=0x1 --rf-->"
        f" 1:11 lw {Y:#x}=0x1 --fence r,r--> 1:13 lw {X:#x}=0x0 --fr--> 0:12",
    ]
    late = one(name, "00")
    late.log.append(late.log.pop(late.log.index(late.events(0, DATA_STORE)[0])))
    late.check()
    assert run(late) == 1 and run(late, "--rvwmo-only") == 0
    lost = one(name, "00", lambda t: t.log.remove(t.events(0, FLAG_STORE)[0]))
    lost.check()
    assert run(lost) == 1 and run(lost, "--incomplete") == 0
    del lost.log[2]
    assert run(lost) == 2
    assert "unreadable trace: event log: event 2 is" in capsys.readouterr().err

    # Command line expects flush events for cbo.inval unless --raw-inval is passed.
    rvfi = tmp_path / "cbo_hart0.jsonl"
    rvfi.write_text("\n".join(trace_writer.lines(stream(0, "cbo.inval (x6)"))))
    for op, default_rc, raw_rc in (("flush", 0, 1), ("inval", 1, 0)):
        ev_file = tmp_path / f"cbo_{op}.jsonl"
        events = [
            {"n": 0, "t": 0, **home()},
            {"n": 1, "t": 10, "t0": 5, **reached(op, X)[0]},
        ]
        ev_file.write_text("\n".join(trace_writer.lines(events)))
        args = ["--rvfi", str(rvfi), "--events", str(ev_file)]
        assert order_check.main(args) == default_rc
        assert order_check.main(["--raw-inval", *args]) == raw_rc
        capsys.readouterr()


@pytest.mark.parametrize("name", ["hart0", "hart1", "events"])
def test_files_that_cannot_be_read(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exit status is 2, and the message names the file."""
    arguments = files_of(one("MP+fence.w.w+fence.r.r", "11"), tmp_path)
    assert order_check.main(arguments) == 0
    path = tmp_path / f"{name}.jsonl"
    good = path.read_bytes()
    for bad in (
        b"\xff",
        b"\xff" + good,
        good + b"\n\xff\n",
        good + b"\xe2\x82",
        good.replace(b'"', b'"\x80', 1),
        good.decode().encode("utf-16"),
    ):
        path.write_bytes(bad)
        capsys.readouterr()
        assert order_check.main(arguments) == 2
        printed = capsys.readouterr()
        assert not printed.out
        assert printed.err.startswith(f"unreadable trace: {path}: 'utf-8' codec can't")
    path.unlink()
    assert order_check.main(arguments) == 2
    assert str(path) in capsys.readouterr().err


# -- Instruction words against the assembler -----------------------------------

RISCV_PREFIX = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
ARCHITECTURE = "rv64gcv_zfh_zcb_zicbom_zicboz"


def assemble(directory: Path, instructions: Sequence[str]) -> list[int]:
    """Return the machine words of instructions."""
    lines = []
    for text in instructions:
        # Without this the assembler compresses instructions by itself.
        option = "norelax" if text.startswith("c.") else "norvc"
        lines += [".option push", f".option {option}", text, ".option pop"]
    source, linked = directory / "code.s", directory / "code.o"
    source.write_text("\n".join([*lines, ""]))
    assembler = [f"{RISCV_PREFIX}as", f"-march={ARCHITECTURE}", "-mabi=lp64d"]
    subprocess.run([*assembler, "-o", linked, source], check=True)
    binary = directory / "code.bin"
    objcopy = [f"{RISCV_PREFIX}objcopy", "-O", "binary", "-j", ".text"]
    subprocess.run([*objcopy, linked, binary], check=True)
    code, words = binary.read_bytes(), []
    while code:
        size = 4 if code[0] & 3 == 3 else 2
        words.append(int.from_bytes(code[:size], "little"))
        code = code[size:]
    assert len(words) == len(instructions)
    return words


needs_assembler = pytest.mark.skipif(
    shutil.which(f"{RISCV_PREFIX}as") is None, reason="needs the RISC-V assembler"
)


@needs_assembler
def test_encoder_matches_the_assembler(tmp_path: Path) -> None:
    """The traces of litmus tests hold the machine words of their instructions."""
    texts = {
        ins.text: ins
        for test in SUITE.values()
        for agent in test.program.agents
        for ins in agent
        if ins.name not in (*program.IMPLICIT_READS, "ncread")
    }
    words = assemble(tmp_path, [text.replace("LC00", ".+8") for text in texts])
    assert dict(zip(texts, words, strict=True)) == {
        text: encode(ins, 8) for text, ins in texts.items()
    }


FP = order_check.FP
DECODED = {
    "lb x5,-1(x6)": Decoded("lb", "load", 5, base=6, imm=-1, size=1),
    "lbu x5,2047(x6)": Decoded(
        "lbu", "load", 5, base=6, imm=2047, size=1, signed=False
    ),
    "lh x5,2(x6)": Decoded("lh", "load", 5, base=6, imm=2, size=2),
    "lhu x5,2(x6)": Decoded("lhu", "load", 5, base=6, imm=2, size=2, signed=False),
    "lw x5,-4(x6)": Decoded("lw", "load", 5, base=6, imm=-4, size=4),
    "lwu x5,4(x6)": Decoded("lwu", "load", 5, base=6, imm=4, size=4, signed=False),
    "ld x31,8(x30)": Decoded("ld", "load", 31, base=30, imm=8, size=8),
    "flh f5,2(x6)": Decoded("flh", "load", FP + 5, base=6, imm=2, size=2),
    "flw f5,4(x6)": Decoded("flw", "load", FP + 5, base=6, imm=4, size=4),
    "fld f5,8(x6)": Decoded("fld", "load", FP + 5, base=6, imm=8, size=8),
    "sb x5,-1(x6)": Decoded("sb", "store", base=6, value=5, imm=-1, size=1),
    "sh x5,2(x6)": Decoded("sh", "store", base=6, value=5, imm=2, size=2),
    "sw x5,-2048(x6)": Decoded("sw", "store", base=6, value=5, imm=-2048, size=4),
    "sd x5,2040(x6)": Decoded("sd", "store", base=6, value=5, imm=2040, size=8),
    "fsw f5,4(x6)": Decoded("fsw", "store", base=6, value=FP + 5, imm=4, size=4),
    "fsd f5,8(x6)": Decoded("fsd", "store", base=6, value=FP + 5, imm=8, size=8),
    "lr.w.aq x5,(x6)": Decoded("lr.w", "lr", 5, base=6, size=4, aq=True),
    "lr.d x5,(x6)": Decoded("lr.d", "lr", 5, base=6, size=8),
    "sc.w.rl x5,x7,(x6)": Decoded("sc.w", "sc", 5, base=6, value=7, size=4, rl=True),
    "sc.d.aqrl x5,x7,(x6)": Decoded(
        "sc.d", "sc", 5, base=6, value=7, size=8, aq=True, rl=True
    ),
    "amoadd.w.aqrl x5,x7,(x6)": Decoded(
        "amoadd.w", "amo", 5, base=6, value=7, size=4, aq=True, rl=True
    ),
    "amoswap.d.rl x5,x7,(x6)": Decoded(
        "amoswap.d", "amo", 5, base=6, value=7, size=8, rl=True
    ),
    "amoxor.w x5,x7,(x6)": Decoded("amoxor.w", "amo", 5, base=6, value=7, size=4),
    "amoor.w x5,x7,(x6)": Decoded("amoor.w", "amo", 5, base=6, value=7, size=4),
    "amoand.w x5,x7,(x6)": Decoded("amoand.w", "amo", 5, base=6, value=7, size=4),
    "amomin.w x5,x7,(x6)": Decoded("amomin.w", "amo", 5, base=6, value=7, size=4),
    "amomax.d x5,x7,(x6)": Decoded("amomax.d", "amo", 5, base=6, value=7, size=8),
    "amominu.w x5,x7,(x6)": Decoded("amominu.w", "amo", 5, base=6, value=7, size=4),
    "amomaxu.d x5,x7,(x6)": Decoded("amomaxu.d", "amo", 5, base=6, value=7, size=8),
    "fence rw,w": Decoded("fence", "fence", pred="rw", succ="w"),
    "fence iorw,iorw": Decoded("fence", "fence", pred="iorw", succ="iorw"),
    "fence.tso": Decoded("fence.tso", "fence", pred="rw", succ="rw"),
    "fence.i": Decoded("fence.i", "fence.i"),
    "sfence.vma x5,x6": Decoded("sfence.vma", "sfence.vma"),
    "cbo.zero (x7)": Decoded("cbo.zero", "zero", base=7),
    "cbo.clean (x7)": Decoded("cbo.clean", "cmo", base=7),
    "cbo.flush (x7)": Decoded("cbo.flush", "cmo", base=7),
    "cbo.inval (x7)": Decoded("cbo.inval", "cmo", base=7),
    "addi x5,x6,1": Decoded("alu", "alu", 5, (6,)),
    "sraiw x5,x6,1": Decoded("alu", "alu", 5, (6,)),
    "sub x5,x6,x7": Decoded("alu", "alu", 5, (6, 7)),
    "mulw x5,x6,x7": Decoded("alu", "alu", 5, (6, 7)),
    "lui x5,1": Decoded("alu", "alu", 5),
    "auipc x5,1": Decoded("alu", "alu", 5),
    "beq x5,x6,.+8": Decoded("branch", "branch", sources=(5, 6)),
    "jalr x1,0(x6)": Decoded("jalr", "branch", 1, (6,)),
    "jal x1,.+8": Decoded("other", "other", 1),
    "csrrw x5,mscratch,x6": Decoded("other", "other", 5),
    "fadd.d f5,f6,f7": Decoded("other", "other", 5),
    "vsetvli x5,x6,e32,m1,ta,ma": Decoded("vsetvl", "vsetvl", 5, (6,), value=16),
    "vle32.v v2,(x6)": Decoded("vle32.v", "vload", base=6, size=4),
    "vse64.v v2,(x6)": Decoded("vse64.v", "vstore", base=6, size=8),
    "c.addi4spn x9,x2,8": Decoded("c.addi4spn", "alu", 9, (2,)),
    "c.fld f9,8(x10)": Decoded("c.fld", "load", FP + 9, base=10, imm=8, size=8),
    "c.lw x9,68(x10)": Decoded("c.lw", "load", 9, base=10, imm=68, size=4),
    "c.ld x9,200(x10)": Decoded("c.ld", "load", 9, base=10, imm=200, size=8),
    "c.lbu x9,3(x10)": Decoded(
        "c.lbu", "load", 9, base=10, imm=3, size=1, signed=False
    ),
    "c.lhu x9,2(x10)": Decoded(
        "c.lhu", "load", 9, base=10, imm=2, size=2, signed=False
    ),
    "c.lh x9,2(x10)": Decoded("c.lh", "load", 9, base=10, imm=2, size=2),
    "c.sb x9,1(x10)": Decoded("c.sb", "store", base=10, value=9, imm=1, size=1),
    "c.sh x9,2(x10)": Decoded("c.sh", "store", base=10, value=9, imm=2, size=2),
    "c.fsd f9,64(x10)": Decoded(
        "c.fsd", "store", base=10, value=FP + 9, imm=64, size=8
    ),
    "c.sw x9,124(x10)": Decoded("c.sw", "store", base=10, value=9, imm=124, size=4),
    "c.sd x9,248(x10)": Decoded("c.sd", "store", base=10, value=9, imm=248, size=8),
    "c.addi x5,1": Decoded("c.addi", "alu", 5, (5,)),
    "c.addiw x5,1": Decoded("c.addi", "alu", 5, (5,)),
    "c.li x5,1": Decoded("c.li", "alu", 5),
    "c.lui x5,1": Decoded("c.lui", "alu", 5),
    "c.addi16sp x2,32": Decoded("c.lui", "alu", 2, (2,)),
    "c.srli x9,1": Decoded("c.alu", "alu", 9, (9,)),
    "c.andi x9,1": Decoded("c.alu", "alu", 9, (9,)),
    "c.xor x9,x10": Decoded("c.alu", "alu", 9, (9, 10)),
    "c.subw x9,x10": Decoded("c.alu", "alu", 9, (9, 10)),
    "c.beqz x9,.+8": Decoded("c.branch", "branch", sources=(9,)),
    "c.bnez x9,.+8": Decoded("c.branch", "branch", sources=(9,)),
    "c.j .+8": Decoded("c.other"),
    "c.slli x5,1": Decoded("c.slli", "alu", 5, (5,)),
    "c.fldsp f5,8(x2)": Decoded("c.fldsp", "load", FP + 5, base=2, imm=8, size=8),
    "c.lwsp x5,196(x2)": Decoded("c.lwsp", "load", 5, base=2, imm=196, size=4),
    "c.ldsp x5,456(x2)": Decoded("c.ldsp", "load", 5, base=2, imm=456, size=8),
    "c.jr x5": Decoded("c.jr", "branch", 0, (5,)),
    "c.jalr x5": Decoded("c.jr", "branch", 1, (5,)),
    "c.mv x5,x6": Decoded("c.mv", "alu", 5, (6,)),
    "c.add x5,x6": Decoded("c.add", "alu", 5, (5, 6)),
    "c.ebreak": Decoded("c.other"),
    "c.fsdsp f5,264(x2)": Decoded(
        "c.fsdsp", "store", base=2, value=FP + 5, imm=264, size=8
    ),
    "c.swsp x5,132(x2)": Decoded("c.swsp", "store", base=2, value=5, imm=132, size=4),
    "c.sdsp x5,264(x2)": Decoded("c.sdsp", "store", base=2, value=5, imm=264, size=8),
}


@needs_assembler
def test_decoder_matches_the_assembler(tmp_path: Path) -> None:
    """The checker finds the registers, the address and the ordering of each word."""
    words = assemble(tmp_path, list(DECODED))
    assert {
        text: decode(value) for text, value in zip(DECODED, words, strict=True)
    } == DECODED


# -- herd7 logs, documentation and independence --------------------------------


def test_herd7_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The exported tests and log agree with the solver, and a changed log does not."""
    log = tmp_path / "solver.log"
    assert litmus_main(["export", str(tmp_path)]) == 0
    assert litmus_main(["compare", str(log)]) == 0
    assert litmus_main(["compare", str(log), str(tmp_path)]) == 0
    count = len(list(tmp_path.glob("*.litmus")))
    assert capsys.readouterr().out.endswith(f"{count} of {count} tests agree\n")
    log.write_text(
        "Test MP Required\nStates 3\n1:x5=0; 1:x7=0;\n1:x5=1; 1:x7=1;\n1:x5=2; 1:x7=0;\n"
        "Ok\n\nTest R Allowed\nStates 4\n1:x7=0; [y]=1;\n1:x7=0; [y]=2;\n1:x7=1; [y]=1;\n"
        "1:x7=1; [y]=2;\nOk\n\nTest Z Allowed\nStates 1\n0:x5=0;\nNo\n"
    )
    assert litmus_main(["compare", str(log)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "Z: not compared: no such test",
        "MP: 1:x5=2 1:x7=0 only in the log",
        "MP: 1:x5=0 1:x7=1 only from the solver",
        "MP: 1:x5=1 1:x7=0 only from the solver",
        "1 of 3 tests agree",
    ]


def test_documented_outcomes() -> None:
    """The outcome table in the README repeats the suite's own."""
    rows = [
        line
        for line in LITMUS_README.read_text().splitlines()
        if re.match(r"\| `[^`]+` \| `\S+:?\S*` ", line)
    ]
    names = [row.split("`")[1] for row in rows]
    assert len(names) > 40 and rows == table(SUITE[name] for name in names)[2:]


def test_examples_in_docstrings() -> None:
    """The examples in the docstrings hold."""
    for module in (order_check, program):
        results = doctest.testmod(module)
        assert results.attempted and not results.failed


def test_checker_and_solver_share_no_code() -> None:
    """Each side imports only the standard library and, for the litmus tests, itself."""
    for module in (order_check, program, rvwmo, suite, trace_writer, herd):
        assert module.__file__ is not None
        for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    assert node.level == 1 and module is not order_check
                    continue
                names = [node.module or ""]
            else:
                continue
            assert {name.partition(".")[0] for name in names} <= sys.stdlib_module_names


# -- The trace module ----------------------------------------------------------

TRACE_MODULE = str(ROOT / "hw/sim/frost_smp_trace.sv")
CACHE = ROOT / "hw/rtl/lib/cache"
CACHE_PACKAGE = str(CACHE / "coherence_pkg.sv")
Z, A, V, P, C, D, E, F = (0x8001_0200 + 0x100 * i for i in range(8))
WIDE_VALUE = 0x8877_6655_4433_2211
LINE = int.from_bytes(bytes(range(32)), "little")

# One cycle of the testbench ends at each step().  The first one after the reset has
# its clock edge at time 35 and each later one 10 later.
TESTBENCH = """
`include "coherence_types.svh"
module smp_trace_tb;
  `FROST_COHERENCE_TYPES(32)
  typedef logic [31:0] address_t;
  localparam address_t X = 'h80010000, Y = 'h80010100, Z = 'h80010200, A = 'h80010300;
  localparam address_t V = 'h80010400, P = 'h80010500, C = 'h80010600, D = 'h80010700;
  localparam address_t E = 'h80010800, F = 'h80010900;
  localparam logic [255:0] LINE =
      256'h1f1e1d1c1b1a191817161514131211100f0e0d0c0b0a09080706050403020100;

  typedef struct packed {
    logic read_valid;
    logic [2:0] read_id;
    logic [1:0] read_kind;
    logic [2:0] read_size;
    logic [6:0] read_tag;
    address_t read_addr;
    logic answer_valid;
    logic [2:0] answer_id;
    logic [63:0] answer_data;
    logic answer_error;
    logic store_valid;
    address_t store_addr;
    logic [7:0] store_mask;
    logic [63:0] store_data;
    logic store_zero;
    logic [6:0] store_tag;
    logic record_valid;
    address_t record_addr;
    logic [5:0] record_stores;
    logic record_upper_zero;
    logic sc_valid;
    address_t sc_addr;
    logic [6:0] sc_tag;
    logic sc_failed;
    logic atomic_valid;
    logic atomic_sc;
    logic [63:0] atomic_data;
    logic [6:0] atomic_tag;
  } l1d_t;

  logic clk = 0, rst = 1;
  l1d_t l1d[2];
  logic d_valid, fast_valid, g_valid;
  coh_d_t d, fast_d;
  coh_g_t g;
  logic [1:0] result_take;
  coh_g_t [1:0] result;

  for (genvar h = 0; h < 2; h++) begin : gen_l1d
    frost_smp_trace #(.HART(h)) smp_trace (
        .i_clk(clk),
        .i_rst(rst),
        .i_read_valid(l1d[h].read_valid),
        .i_read_id(l1d[h].read_id),
        .i_read_kind(l1d[h].read_kind),
        .i_read_size(l1d[h].read_size),
        .i_read_tag(l1d[h].read_tag),
        .i_read_addr(l1d[h].read_addr),
        .i_answer_valid(l1d[h].answer_valid),
        .i_answer_id(l1d[h].answer_id),
        .i_answer_data(l1d[h].answer_data),
        .i_answer_error(l1d[h].answer_error),
        .i_store_valid(l1d[h].store_valid),
        .i_store_addr(l1d[h].store_addr),
        .i_store_mask(l1d[h].store_mask),
        .i_store_data(l1d[h].store_data),
        .i_store_zero(l1d[h].store_zero),
        .i_store_tag(l1d[h].store_tag),
        .i_record_valid(l1d[h].record_valid),
        .i_record_addr(l1d[h].record_addr),
        .i_record_stores(l1d[h].record_stores),
        .i_record_upper_zero(l1d[h].record_upper_zero),
        .i_sc_valid(l1d[h].sc_valid),
        .i_sc_addr(l1d[h].sc_addr),
        .i_sc_size(3'd2),
        .i_sc_tag(l1d[h].sc_tag),
        .i_sc_failed(l1d[h].sc_failed),
        .i_atomic_valid(l1d[h].atomic_valid),
        .i_atomic_sc(l1d[h].atomic_sc),
        .i_atomic_addr(A + 4),
        .i_atomic_mask(8'hf0),
        .i_atomic_data(l1d[h].atomic_data),
        .i_atomic_tag(l1d[h].atomic_tag)
    );
  end
  frost_smp_trace #(.HART(-1), .D_DATA_LATE(1), .LINE_BYTES(64), .RESULTS(2)) smp_trace (
      .i_clk(clk),
      .i_rst(rst),
      .i_d_valid(d_valid),
      .i_d(d),
      .i_fast_valid(fast_valid),
      .i_fast_d(fast_d),
      .i_result_take(result_take),
      .i_result(result),
      .i_g_valid(g_valid),
      .i_g(g)
  );

  always #5 clk = !clk;

  // Let one clock edge pass, then clear every input.
  task step();
    @(negedge clk);
    l1d[0] = '0;
    l1d[1] = '0;
    {d_valid, fast_valid, g_valid, result_take} = '0;
    {d, fast_d, g, result} = '0;
  endtask

  // Kind 0 is a load, 1 an LR and 2 an AMO.
  task read(int h, int id, int kind, int size, int tag, address_t addr);
    l1d[h].read_valid = 1;
    l1d[h].read_id = 3'(id);
    l1d[h].read_kind = 2'(kind);
    l1d[h].read_size = 3'(size);
    l1d[h].read_tag = 7'(tag);
    l1d[h].read_addr = addr;
  endtask

  task answer_read(int h, int id, logic [63:0] data, logic error = 0);
    l1d[h].answer_valid = 1;
    l1d[h].answer_id = 3'(id);
    l1d[h].answer_data = data;
    l1d[h].answer_error = error;
  endtask

  task store(int h, address_t addr, logic [63:0] data, int tag, logic zero = 0);
    l1d[h].store_valid = 1;
    l1d[h].store_addr = addr;
    l1d[h].store_mask = 8'h0f;
    l1d[h].store_data = data;
    l1d[h].store_zero = zero;
    l1d[h].store_tag = 7'(tag);
  endtask

  task commit(int h, address_t addr, int stores, logic upper_zero = 0);
    l1d[h].record_valid = 1;
    l1d[h].record_addr = addr;
    l1d[h].record_stores = 6'(stores);
    l1d[h].record_upper_zero = upper_zero;
  endtask

  task store_conditional(int h, int tag);
    l1d[h].sc_valid = 1;
    l1d[h].sc_addr = A + 4;
    l1d[h].sc_tag = 7'(tag);
  endtask

  task commit_atomic(int h, logic sc, logic [63:0] data, int tag);
    l1d[h].atomic_valid = 1;
    l1d[h].atomic_sc = sc;
    l1d[h].atomic_data = data;
    l1d[h].atomic_tag = 7'(tag);
  endtask

  // The mask and the data of a write follow its request by one cycle.
  task request(int src, int kind, int id, coherence_pkg::d_opcode_t opcode, address_t addr);
    d_valid = 1;
    d.q = {2'(src), 2'(kind), 4'(id), 1'b1};
    d.opcode = opcode;
    d.addr = addr;
  endtask

  task request_fast(int src, int kind, coherence_pkg::d_opcode_t opcode, address_t addr);
    fast_valid = 1;
    fast_d.q = {2'(src), 2'(kind), 4'd0, 1'b0};
    fast_d.opcode = opcode;
    fast_d.addr = addr;
  endtask

  task write_data(logic [31:0] mask, logic [255:0] data);
    d.mask = mask;
    d.wdata = data;
  endtask

  // The home takes the result of a write's engine.
  task hand_off(int engine, int src, int kind, int id, logic error = 0);
    result_take[engine] = 1;
    result[engine].q = {2'(src), 2'(kind), 4'(id), 1'b1};
    result[engine].error = error;
  endtask

  task answer(int src, int kind, int id, logic [255:0] data = '0, logic error = 0);
    g_valid = 1;
    g.q = {2'(src), 2'(kind), 4'(id), 1'b1};
    g.data = data;
    g.error = error;
  endtask

  initial begin
    // A store during reset leaves nothing in the log.
    store(0, X, 9, 9);
    step();
    step();
    rst = 0;
    step();
    if ($test$plusargs("unmatched")) commit(0, X, 1);
    // Hart 0 stores data and then a flag.  Hart 1 reads both.  The flag's read is
    // accepted at the edge that makes the flag visible.
    store(0, X, 1, 10);
    step();
    commit(0, X, 1);
    step();
    store(0, Y, 1, 12);
    step();
    commit(0, Y, 1);
    read(1, 0, 0, 2, 20, Y);
    step();
    answer_read(1, 0, 64'hffff_ffff_0000_0001);
    step();
    read(1, 5, 0, 2, 21, X);
    step();
    answer_read(1, 5, 1);
    step();
    // A cbo.zero, an AMO, an LR, an SC that succeeds and one that fails.
    store(0, Z, 0, 13, 1);
    step();
    commit(0, Z, 1);
    step();
    commit(0, Z + 32, 0, 1);
    step();
    read(0, 1, 2, 2, 14, A + 4);
    step();
    answer_read(0, 1, 64'h5_0000_0007);
    step();
    commit_atomic(0, 0, 64'h6_0000_0000, 14);
    step();
    read(0, 2, 1, 2, 15, A + 4);
    step();
    answer_read(0, 2, 64'h6_0000_0007);
    step();
    store_conditional(0, 16);
    step();
    commit_atomic(0, 1, 64'h1_0000_0000, 16);
    step();
    store_conditional(0, 17);
    step();
    l1d[0].sc_failed = 1;
    step();
    // Cache-block operations.
    request(0, 3, 8, coherence_pkg::FlushBlock, X);
    step();
    answer(0, 3, 8);
    step();
    request(0, 3, 8, coherence_pkg::CleanBlock, Z);
    step();
    answer(0, 3, 8);
    step();
    request(0, 3, 8, coherence_pkg::InvalBlock, C);
    step();
    answer(0, 3, 8);
    step();
    // A misaligned store across two sectors, then a vector store.
    request(0, 3, 0, coherence_pkg::DMAWrite, Z);
    step();
    write_data(32'hf000_0000, 256'h44332211 << 224);
    request(0, 3, 1, coherence_pkg::DMAWrite, Z + 32);
    step();
    write_data(32'h0000_000f, 256'h88776655);
    step();
    hand_off(0, 0, 3, 0);
    answer(0, 3, 0);
    step();
    hand_off(1, 0, 3, 1);
    answer(0, 3, 1);
    step();
    request(0, 3, 2, coherence_pkg::DMAWrite, V);
    step();
    write_data(32'h0000_00ff, 256'h3_00000003);
    step();
    hand_off(0, 0, 3, 2);
    answer(0, 3, 2);
    step();
    // Hart 1: a vector load, a misaligned load, a page walk and a fetch.
    request(1, 3, 3, coherence_pkg::DMARead, V);
    step();
    answer(1, 3, 3, 256'h3_00000003);
    step();
    request(1, 3, 0, coherence_pkg::DMARead, Z);
    step();
    request(1, 3, 1, coherence_pkg::DMARead, Z + 32);
    answer(1, 3, 0, 256'h44332211 << 224);
    step();
    answer(1, 3, 1, 256'h88776655);
    step();
    request_fast(1, 2, coherence_pkg::ReadOncePTW, P);
    step();
    answer(1, 2, 0, LINE);
    step();
    request_fast(1, 1, coherence_pkg::ReadOnceIF, C);
    step();
    answer(1, 1, 0, LINE);
    step();
    // A device writes a sector and reads it back.
    request(2, 0, 1, coherence_pkg::DMAWrite, D);
    step();
    write_data('1, LINE);
    step();
    hand_off(1, 2, 0, 1);
    answer(2, 0, 1);
    step();
    request(2, 0, 2, coherence_pkg::DMARead, D);
    step();
    answer(2, 0, 2, LINE);
    step();
    // Two writes to a sector: the home takes A's result before B's, but answers
    // B first.
    request(2, 0, 4, coherence_pkg::DMAWrite, E);
    step();
    write_data(32'h0000_000f, 256'h1);
    step();
    hand_off(0, 2, 0, 4);
    step();
    request(2, 0, 5, coherence_pkg::DMAWrite, E);
    step();
    write_data(32'h0000_000f, 256'h2);
    step();
    hand_off(1, 2, 0, 5);
    step();
    answer(2, 0, 5);
    step();
    answer(2, 0, 4);
    step();
    request(2, 0, 10, coherence_pkg::DMARead, E);
    step();
    answer(2, 0, 10, 256'h2);
    step();
    // Two engines' results in one cycle.
    request(2, 0, 6, coherence_pkg::DMAWrite, E + 32);
    step();
    write_data(32'h0000_000f, 256'h3);
    request(2, 0, 7, coherence_pkg::DMAWrite, F);
    step();
    write_data(32'h0000_000f, 256'h4);
    step();
    hand_off(0, 2, 0, 6);
    hand_off(1, 2, 0, 7);
    step();
    answer(2, 0, 6);
    step();
    answer(2, 0, 7);
    step();
    // A write that fails and one with no byte have no event.
    request(2, 0, 8, coherence_pkg::DMAWrite, F + 32);
    step();
    write_data(32'h0000_000f, 256'h5);
    step();
    hand_off(0, 2, 0, 8, 1);
    answer(2, 0, 8, '0, 1);
    step();
    request(2, 0, 9, coherence_pkg::DMAWrite, F + 32);
    step();
    write_data('0, '0);
    step();
    hand_off(0, 2, 0, 9);
    answer(2, 0, 9);
    step();
    // An L1D's request to the home and reads that fail have no event.
    request(0, 0, 0, coherence_pkg::GetS, X);
    read(1, 3, 0, 3, 40, X);
    step();
    answer(0, 0, 0, LINE);
    answer_read(1, 3, 0, 1);
    step();
    request(2, 0, 3, coherence_pkg::DMARead, D);
    step();
    answer(2, 0, 3, LINE, 1);
    step();
    // The simulation ends before the window of the last read has closed.
    read(1, 6, 0, 3, 41, X);
    step();
    answer_read(1, 6, 1);
    step();
    if ($test$plusargs("again")) begin
      rst = 1;
      step();
      rst = 0;
      step();
    end
    $finish;
  end
endmodule
"""


def access(
    t: int, ev: str, hart: int, addr: int, mask: int, data: int, t0: int, **fields: Any
) -> Event:
    """Return an event that carries data."""
    return Event(0, t, ev, hart, addr=addr, mask=mask, data=data, t0=t0, **fields)


ALL = 0xFFFF_FFFF
LOGGED = [
    access(45, "store", 0, X, 0x0F, 1, 35, op="store", ver=1, tag=10),
    access(65, "store", 0, Y, 0x0F, 1, 55, op="store", ver=1, tag=12),
    access(75, "load", 1, Y, 0x0F, 1, 65, op="load", v0=0, v1=1, tag=20),
    access(95, "load", 1, X, 0x0F, 1, 85, op="load", v0=1, v1=1, tag=21),
    access(115, "store", 0, Z, ALL, 0, 105, op="zero", ver=1, tag=13),
    access(125, "store", 0, Z + 32, ALL, 0, 105, op="zero", ver=1, tag=13),
    access(155, "amo", 0, A, 0xF0, 6 << 32, 135, old=5 << 32, ver=1, tag=14),
    access(175, "load", 0, A, 0xF0, 6 << 32, 165, op="lr", v0=1, v1=1, tag=15),
    access(195, "sc", 0, A, 0xF0, 1 << 32, 185, ok=1, ver=2, tag=16),
    access(215, "sc", 0, A, 0xF0, 0, 205, ok=0, ver=0, tag=17),
    Event(0, 235, "cmo", 0, "flush", addr=X, t0=225),
    Event(0, 255, "cmo", 0, "clean", addr=Z, t0=245),
    Event(0, 275, "cmo", 0, "inval", addr=C, t0=265),
    access(315, "write", 0, Z, 0xF << 28, 0x4433_2211 << 224, 285, src="ma", ver=2),
    access(325, "write", 0, Z + 32, 0xF, 0x8877_6655, 295, src="ma", ver=2),
    access(355, "write", 0, V, 0xFF, 3 << 32 | 3, 335, src="vmu", ver=1),
    access(375, "read", 1, V, ALL, 3 << 32 | 3, 365, src="vmu", v0=1, v1=1),
    access(395, "read", 1, Z, ALL, 0x4433_2211 << 224, 385, src="ma", v0=2, v1=2),
    access(405, "read", 1, Z + 32, ALL, 0x8877_6655, 395, src="ma", v0=2, v1=2),
    access(425, "read", 1, P, ALL, LINE, 415, src="ptw"),
    access(445, "read", 1, C, ALL, LINE, 435, src="if"),
    access(475, "write", -1, D, ALL, LINE, 455, src="dma", ver=1),
    access(495, "read", -1, D, ALL, LINE, 485, src="dma", v0=1, v1=1),
    access(525, "write", -1, E, 0xF, 1, 505, src="dma", ver=1),
    access(555, "write", -1, E, 0xF, 2, 535, src="dma", ver=2),
    access(595, "read", -1, E, ALL, 2, 585, src="dma", v0=2, v1=2),
    access(635, "write", -1, E + 32, 0xF, 3, 605, src="dma", ver=1),
    access(635, "write", -1, F, 0xF, 4, 615, src="dma", ver=1),
    access(775, "load", 1, X, 0xFF, 1, 765, op="load", v0=1, v1=1, tag=41),
]
# What the two harts of the testbench would have retired.
RETIRED = [
    stream(
        0,
        f"li x6,0 = {X:#x} @ 1",
        "li x5,1 = 1 @ 1",
        "sw x5,0(x6) @ 34 # 10",
        "fence w,w @ 46",
        f"li x7,0 = {Y:#x} @ 46",
        "sw x5,0(x7) @ 54 # 12",
        f"li x8,0 = {Z:#x} @ 54",
        "cbo.zero (x8) @ 104 # 13",
        f"li x9,0 = {A + 4:#x} @ 104",
        "amoadd.w x10,x5,(x9) = 5 -> 6 @ 156 # 14",
        "lr.w x11,(x9) = 6 @ 176 # 15",
        "sc.w x12,x5,(x9) = 0 -> 1 @ 196 # 16",
        "sc.w x12,x5,(x9) = 1 @ 216 # 17",
        "cbo.flush (x6) @ 236",
        "cbo.clean (x8) @ 256",
        f"li x13,0 = {C:#x} @ 256",
        "cbo.inval (x13) @ 276",
        f"li x14,0 = {WIDE_VALUE:#x} @ 276",
        "sd x14,28(x8) @ 326",
        "vsetivli x0,2,e32,m1,ta,ma @ 326",
        f"li x15,0 = {V:#x} @ 326",
        "vse32.v v1,(x15) @ 356",
    ),
    stream(
        1,
        f"li x6,0 = {Y:#x} @ 1",
        "lw x5,0(x6) = 1 @ 76 # 20",
        "fence r,r @ 76",
        f"li x7,0 = {X:#x} @ 76",
        "lw x8,0(x7) = 1 @ 96 # 21",
        "vsetivli x0,2,e32,m1,ta,ma @ 96",
        f"li x9,0 = {V:#x} @ 96",
        "vle32.v v2,(x9) @ 376",
        f"li x10,0 = {Z:#x} @ 376",
        f"ld x11,28(x10) = {WIDE_VALUE:#x} @ 406",
        "sfence.vma @ 407",
        "fence.i @ 427",
        "ld x12,0(x7) = 1 @ 776 # 41",
    ),
]

needs_verilator = pytest.mark.skipif(
    shutil.which("verilator") is None, reason="needs Verilator"
)


@pytest.fixture(scope="module")
def trace_simulation(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the testbench of the trace module."""
    directory = tmp_path_factory.mktemp("smp_trace")
    (directory / "tb.sv").write_text(TESTBENCH)
    options = "--binary --assert --timing --timescale 1ns/1ps -j 2 -CFLAGS -O0"
    sources = [f"-I{CACHE}", CACHE_PACKAGE, TRACE_MODULE, "tb.sv"]
    command = ["verilator", *options.split(), "--top-module", "smp_trace_tb", *sources]
    subprocess.run(command, cwd=directory, check=True, timeout=300)
    return directory / "obj_dir/Vsmp_trace_tb"


def simulate(simulation: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the testbench."""
    return subprocess.run(
        [simulation, *arguments],
        cwd=simulation.parent,
        text=True,
        capture_output=True,
        timeout=60,
    )


@needs_verilator
def test_trace_module_writes_the_schema(trace_simulation: Path, tmp_path: Path) -> None:
    """The checker reads the module's log, accepts it and finds faults put into it."""
    path = tmp_path / "events.jsonl"
    result = simulate(trace_simulation, f"+frost_smp_trace={path}")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = path.read_text().splitlines()
    events = read_events(lines)
    opened, logged = events[:3], events[3:]
    assert {
        (e.ev, e.t, e.hart, e.site.split(".", 1)[-1], e.line_bytes) for e in opened
    } == {
        ("open", 25, 0, "gen_l1d[0].smp_trace", 0),
        ("open", 25, 1, "gen_l1d[1].smp_trace", 0),
        ("open", 25, -1, "smp_trace", 64),
    }
    assert [replace(event, n=0) for event in logged] == LOGGED
    # The testbench covers every kind of event, and the litmus traces have its fields.
    names = {(e.ev, e.op or e.src) for e in logged}
    assert names == {("amo", ""), ("sc", "")} | {
        (ev, name)
        for kinds in EVENT_NAMES.values()
        for ev, values in kinds.items()
        for name in values
    }
    # An L1D's open event has one field fewer than the home's.
    fields: defaultdict[str, list[set[str]]] = defaultdict(list)
    for record in map(json.loads, lines):
        fields[record["ev"]].append(set(record))
    for recorded in (
        one(name, SUITE[name].show(SUITE[name].allowed[0])) for name in TRACED
    ):
        for event in recorded.log:
            if event["ev"] != "init":
                assert set(event) - {"order"} in fields[str(event["ev"])], event

    for options in MODES:
        report = report_of(RETIRED, [json.loads(line) for line in lines], options)
        assert report.accepted, report.text()
        # Only the line reads of the misaligned load belong to no instruction.
        assert report.counts["unattributed"] == 2
        assert not report.counts["vector loads without every sample"]
        assert report.counts["page walks"] == report.counts["fetch reads"] == 1

    # Faults in the log of the RTL: a dropped flush, a zeroed half that is not zero, a
    # load of other data, and a flag that became visible before its data.
    zero, load = LOGGED[5], LOGGED[3]
    for edit, rules in (
        (lambda log: log.remove(log[13]), ["lost cache-block operation"]),
        (lambda log: log[8].update(data=1), ["store data"]),
        # The load's register then differs from its sample, too.
        (lambda log: log[6].update(data=0), ["unknown value", "sample"]),
        (lambda log: log.insert(3, log.pop(4)), ["visibility"]),
    ):
        log = [json.loads(line) for line in lines]
        assert log[8]["t"] == zero.t and log[6]["t"] == load.t
        assert log[13]["ev"] == "cmo" and log[4]["addr"] == hex(Y)
        edit(log)
        for number, event in enumerate(log):
            event["n"] = number
        report = report_of(RETIRED, log)
        assert [violation.rule for violation in report.violations] == rules


@needs_verilator
def test_trace_module_starts_and_stops(trace_simulation: Path, tmp_path: Path) -> None:
    """The log needs its argument, has one run and shows a store that was not accepted."""
    before = set(trace_simulation.parent.iterdir())
    assert simulate(trace_simulation).returncode == 0
    assert set(trace_simulation.parent.iterdir()) == before
    path = tmp_path / "events.jsonl"
    argument = f"+frost_smp_trace={path}"
    assert simulate(trace_simulation, argument, "+again").returncode == 0
    with pytest.raises(TraceError, match="left reset again; a log has one run"):
        read_events(path.read_text().splitlines())
    result = simulate(trace_simulation, argument, "+unmatched")
    assert result.returncode != 0
    assert "a store record holds a store that was not accepted" in result.stdout
    result = simulate(trace_simulation, f"+frost_smp_trace={tmp_path}/none/events")
    assert result.returncode != 0
    assert "frost_smp_trace: cannot write" in result.stdout


# The module's parameters on each kind of site.
SITES: dict[str, tuple[tuple[str, str], ...]] = {
    "l1d": (),
    "home": (
        ("HART", "-1"),
        ("D_DATA_LATE", "1"),
        ("LINE_BYTES", "64"),
        ("RESULTS", "8"),
    ),
    "store_wbuf": (("HART", "-1"), ("STORE_WBUF", "1")),
}
STORE_WBUF = ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_wbuf.sv"
CPU_PACKAGE = ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"


@needs_verilator
@pytest.mark.parametrize("site", SITES)
def test_trace_module_has_no_lint(site: str, tmp_path: Path) -> None:
    """The module passes every Verilator check.  It uses a part of its package."""
    waived = ("UNUSEDPARAM", "UNUSEDSIGNAL")
    (tmp_path / "package.vlt").write_text(
        "`verilator_config\n"
        + "".join(
            f'lint_off -rule {rule} -file "*/coherence_pkg.sv"\n' for rule in waived
        )
    )
    sources = [f"-I{CACHE}", "package.vlt", CACHE_PACKAGE, TRACE_MODULE]
    parameters = [f"-G{name}={value}" for name, value in SITES[site]]
    options = ["--lint-only", "-Wall", *parameters, "--top-module", "frost_smp_trace"]
    subprocess.run(
        ["verilator", *options, *sources], cwd=tmp_path, check=True, timeout=60
    )


def lint_bound(
    tmp_path: Path, top: str, sources: list[str], *options: str
) -> subprocess.CompletedProcess[str]:
    """Lint a hierarchy with the trace bound, every warning on in the module.

    The warnings of the other files are not this module's business.
    """
    waiver = tmp_path / "rtl.vlt"
    waiver.write_text('`verilator_config\nlint_off -file "*/hw/rtl/*"\n')
    lint = ["verilator", "--lint-only", "-Wall", "--top-module", top, str(waiver)]
    command = [*lint, "-DFROST_SMP_TRACE_BIND", *options, *sources, TRACE_MODULE]
    return subprocess.run(
        command, cwd=tmp_path, text=True, capture_output=True, timeout=120
    )


@needs_verilator
def test_trace_module_binds_to_the_caches(tmp_path: Path) -> None:
    """Every signal that the bind statements name exists in the L1D and the home."""
    sources = slang_frontend.expand_filelist(CACHE / "coherence_home.f")
    top, options = "coherence_cluster_test_harness", [f"-I{CACHE}"]
    result = lint_bound(tmp_path, top, sources, *options)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "%Warning" not in output and "%Error" not in output, output
    result = lint_bound(
        tmp_path, top, sources, *options, "-DFROST_SMP_TRACE_HART=no_such_name"
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0 and "no_such_name" in output, output


@needs_verilator
def test_trace_module_binds_to_the_store_write_buffer(tmp_path: Path) -> None:
    """The ports that the write buffer's bind statement names exist there."""
    sources = [str(CPU_PACKAGE), CACHE_PACKAGE, str(STORE_WBUF)]
    options = [f"-I{CACHE}", f"-I{CPU_PACKAGE.parent}", f"-I{STORE_WBUF.parent}"]
    result = lint_bound(tmp_path, "store_wbuf", sources, *options)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "%Warning" not in output and "%Error" not in output, output


# A store write buffer by name and ports only, which the bind statement reaches.
WBUF_TESTBENCH = """
module store_wbuf (
    input logic i_clk,
    input logic i_rst_n
);
endmodule
module wbuf_tb;
  logic clk = 0, rst_n = 0;
  store_wbuf wbuf (.i_clk(clk), .i_rst_n(rst_n));
  always #5 clk = !clk;
  initial begin
    repeat (2) @(negedge clk);
    rst_n = 1;
    repeat (2) @(negedge clk);
    $finish;
  end
endmodule
"""


@needs_verilator
def test_a_core_with_a_store_write_buffer_is_refused(tmp_path: Path) -> None:
    """The buffer's instance marks the log, and the checker then refuses the streams."""
    (tmp_path / "tb.sv").write_text(WBUF_TESTBENCH)
    options = "--binary --timing --timescale 1ns/1ps -j 2 -CFLAGS -O0"
    sources = [f"-I{CACHE}", CACHE_PACKAGE, "tb.sv", TRACE_MODULE]
    build = ["verilator", *options.split(), "-DFROST_SMP_TRACE_BIND", *sources]
    subprocess.run(
        [*build, "--top-module", "wbuf_tb"], cwd=tmp_path, check=True, timeout=300
    )
    path = tmp_path / "events.jsonl"
    result = simulate(tmp_path / "obj_dir/Vwbuf_tb", f"+frost_smp_trace={path}")
    assert result.returncode == 0, result.stdout + result.stderr
    events = read_events(path.read_text().splitlines())
    assert [(e.ev, e.hart, e.store_wbuf) for e in events] == [("open", -1, 1)]
    with pytest.raises(TraceError, match="store write buffer"):
        check({0: []}, events)
    assert check({}, events).accepted


def elaborate(
    top: str,
    sources: list[str],
    *options: str,
    parameters: tuple[tuple[str, str], ...] = (),
) -> slang_frontend.SlangResult:
    """Read the module in the strict slang frontend."""
    command = ["yosys", "-Q", "-T", "-p", "help read_slang"]
    if (
        shutil.which("yosys") is None
        or "No such command"
        in subprocess.run(command, text=True, capture_output=True).stdout
    ):
        pytest.skip("needs Yosys with slang")
    unit = slang_frontend.ReadUnit((f"-I{CACHE}", *options), (*sources, TRACE_MODULE))
    case = slang_frontend.SlangCase(f"simulation/{top}", top, (unit,), parameters)
    return slang_frontend.run_case(case)


@pytest.mark.parametrize("site", SITES)
def test_trace_module_elaborates_in_slang(site: str) -> None:
    """The slang frontend has no error and no warning for the module."""
    result = elaborate("frost_smp_trace", [CACHE_PACKAGE], parameters=SITES[site])
    assert result["returncode"] == 0, result["output"]
    assert "Build succeeded: 0 errors, 0 warnings" in result["output"]


def test_trace_module_binds_in_slang() -> None:
    """The slang frontend finds every name in the bind statements."""
    top = "coherence_cluster_test_harness"
    sources = slang_frontend.expand_filelist(CACHE / "coherence_home.f")
    # The write buffer's bind statement needs its module in the sources.
    sources += [str(CPU_PACKAGE), str(STORE_WBUF)]
    options = [f"-I{CPU_PACKAGE.parent}", f"-I{STORE_WBUF.parent}"]
    result = elaborate(top, sources, "-DFROST_SMP_TRACE_BIND", *options)
    assert result["returncode"] == 0, result["output"]
    assert "Build succeeded: 0 errors" in result["output"]
    hart = "-DFROST_SMP_TRACE_HART=no_such_name"
    result = elaborate(top, sources, "-DFROST_SMP_TRACE_BIND", hart, *options)
    assert result["returncode"] != 0
    assert any("no_such_name" in error for error in result["errors"]), result["output"]
