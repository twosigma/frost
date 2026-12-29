#!/usr/bin/env python3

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

"""Check the two-hart coherence protocol model in verif/smp/model.

The small configurations and the reversed rules must give the results in the
tables of the model's README.md. The replay must accept the packets of legal
runs, in any order within a cycle, and refuse forged, repeated and missing ones.
"""

import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "verif/smp/model"
README = (DIRECTORY / "README.md").read_text(encoding="utf-8")
THREADS = min(4, os.cpu_count() or 1)

# Steps that no small configuration takes: those of DMA, of evictions and of
# other sets, and those that only a reversed rule or a packet log has.
RARE_STEPS = {
    "C taken",
    "DMA request",
    "late absorb",
    "line evicted",
    "other set frees a slot",
    "other set takes a slot",
    "retry blocked",
    "slot refused",
    "stray response",
}


def table(title: str) -> list[list[str]]:
    """Return the rows of the README table whose first column has this title."""
    lines = iter(README.splitlines())
    assert any(line.startswith(f"| {title} |") for line in lines), title
    next(lines)
    rows = itertools.takewhile(lambda line: line.startswith("|"), lines)
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]


CONFIGURATIONS = table("Configuration")
RULES = table("Rule")


def load_replay() -> Any:
    """Import replay.py, whose directory is not a package."""
    spec = importlib.util.spec_from_file_location("replay", DIRECTORY / "replay.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = load_replay()


def make(*arguments: str) -> str:
    """Run make in the model's directory and return what it prints."""
    command = ["make", "--no-print-directory", "-C", str(DIRECTORY), *arguments]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def run(model: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the model."""
    command = [str(model), "--threads", str(THREADS), *arguments]
    return subprocess.run(command, capture_output=True, text=True)


@pytest.fixture(scope="module")
def model(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the model with its Makefile, outside the source tree."""
    out = tmp_path_factory.mktemp("smp_model")
    make(f"OUT={out}")
    return out / "home_model"


@pytest.fixture(scope="module")
def small(model: Path) -> str:
    """Run the small configurations and count each kind of step."""
    program = f"{model} --threads {THREADS} --coverage"
    return make("small", f"OUT={model.parent}", f"RUN={program}")


@pytest.fixture(scope="module")
def reversed_rules(model: Path) -> dict[str, list[str]]:
    """Reverse every rule. Return the last columns of the README's table."""
    output = make("mutants", f"OUT={model.parent}", f"THREADS={THREADS}")
    pattern = re.compile(
        r"^(\S+)(?: \(invariant (\d+) only\))?\n"
        r"(\w+) S=(\d): \d+ states, .*\n"
        r"\3 S=\4: (?:invariant (\d+) fails \(.*\), (\d+) steps"
        r"(?:, then a cycle of (\d+))?|invariants 1 to 11 hold)$",
        re.MULTILINE,
    )
    results = {}
    for rule, only, config, stages, fails, steps, cycle in pattern.findall(output):
        steps = f"{steps} + {cycle}" if cycle else steps
        name = f"{rule} (only {only})" if only else rule
        results[name] = [config, stages, fails or "none", steps or "none"]
    return results


def name_of(row: list[str]) -> str:
    """Name a case after the first columns of its row."""
    return f"{row[0]}-S{row[1]}" if row in CONFIGURATIONS else row[0]


@pytest.mark.parametrize(
    "row", [row for row in CONFIGURATIONS if row[-1] == "small"], ids=name_of
)
def test_small_configuration(small: str, row: list[str]) -> None:
    """Every invariant holds, and the README has the number of states."""
    name, stages = row[:2]
    states, transitions, depth = (count.replace(",", "") for count in row[2:5])
    lines = [
        line for line in small.splitlines() if line.startswith(f"{name} S={stages}")
    ]
    assert lines == [
        f"{name} S={stages}: {states} states, {transitions} transitions, depth {depth}",
        f"{name} S={stages}: invariants 1 to 11 hold",
    ]


def test_small_configurations_take_every_kind_of_step(small: str) -> None:
    """Every explored transition appears in the per-kind report for its run."""
    taken: dict[str, int] = {}
    sections = re.split(
        r"^(\w+ S=\d+): \d+ states, (\d+) transitions, depth \d+\n",
        small,
        flags=re.MULTILINE,
    )
    for case, total, report in zip(
        sections[1::3], sections[2::3], sections[3::3], strict=True
    ):
        rows = re.findall(r"^  (.+): (\d+)$", report, re.MULTILINE)
        by_kind = {name: int(count) for name, count in rows}
        assert len(by_kind) == len(rows), f"{case} repeated a step count"
        assert sum(by_kind.values()) == int(total), (
            f"{case} step counts do not cover all transitions"
        )
        for kind, count in by_kind.items():
            taken[kind] = taken.get(kind, 0) + count
    assert {kind for kind, count in taken.items() if not count} == RARE_STEPS


def test_targets_run_the_rows_of_the_readme() -> None:
    """The Makefile runs each configuration that the README lists for a target."""
    listed: dict[str, list[tuple[str, str]]] = {"small": [], "full": []}
    for name, stages, *_, target in CONFIGURATIONS:
        listed[target].append((name, stages))
    listed["full"] += listed["small"]
    for target, rows in listed.items():
        planned: list[tuple[str, str]] = []
        for line in make("-n", target).splitlines():
            configs = re.findall(r"--config (\w+)", line)
            planned += itertools.product(configs, re.findall(r"--stages (\d)", line))
        assert sorted(planned) == sorted(rows), target


@pytest.mark.parametrize("row", RULES, ids=name_of)
def test_reversed_rule(reversed_rules: dict[str, list[str]], row: list[str]) -> None:
    """Without the rule, the invariant in the README's table fails."""
    assert reversed_rules.get(row[0]) == row[2:]


def test_readme_lists_every_rule(
    model: Path, reversed_rules: dict[str, list[str]]
) -> None:
    """Every rule of the program is reversed, and the README describes it."""
    usage = run(model).stderr.partition("rules, and what")[2]
    rules = set(re.findall(r"^  (\S+): ", usage, re.MULTILINE))
    assert rules and rules == {row[0].partition(" ")[0] for row in RULES}
    assert list(reversed_rules) == [row[0] for row in RULES]


def test_counterexample_in_the_readme(model: Path) -> None:
    """A failing invariant comes with every step that leads to it."""
    before, _, after = README.partition("` prints:\n\n```text\n")
    arguments = before.rpartition("`")[2].split()
    result = run(model, *arguments)
    assert result.stdout == after.partition("```")[0]
    assert result.returncode == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["--config", "c6", "--stages", "1"],
        ["--config", "c6", "--reverse", "lr-sample", "--dump"],
        ["--config", "c1", "--stages", "1", "--reverse", "link-wins"],
    ],
    ids=["holds", "starves", "fails"],
)
def test_result_does_not_depend_on_threads(model: Path, arguments: list[str]) -> None:
    """The counts and the counterexample are the same with one thread and four."""
    outputs = [run(model, *arguments, "--threads", n).stdout for n in ("1", "4")]
    assert outputs[0] and outputs[0] == outputs[1]


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        (["--config", "c9"], 2),
        (["--config", "c1", "--reverse", "nothing"], 2),
        (["--config", "c1", "--stages", "x"], 2),
        (["--config"], 2),
        (["--config", "c1", "--only", "12"], 2),
        (["--config", "c1", "--only", "11", "--no-progress"], 2),
        (["--config", "c6", "--limit", "1000"], 3),
    ],
)
def test_exit_status(model: Path, arguments: list[str], status: int) -> None:
    """A wrong command and a stopped search do not look like a pass."""
    assert run(model, *arguments).returncode == status


def test_replay_self_test(model: Path) -> None:
    """The replay accepts a legal log and refuses each forged version of it."""
    command = [sys.executable, str(DIRECTORY / "replay.py"), "--self-test"]
    result = subprocess.run(
        [*command, "--model", str(model)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.fullmatch(r"\d\d forgeries and \d{3} edits .* refused\n", result.stdout)


@pytest.mark.parametrize("stages", [0, 2])
@pytest.mark.parametrize("config", ["c1", "c2", "c2x", "c5", "c5x", "c6", "line"])
def test_replay_accepts_runs_of_the_model(
    model: Path, config: str, stages: int
) -> None:
    """A run of any configuration is legal, whatever the link stages."""
    records = replay.record_walk(model, config, 300, 7, stages)
    assert len(records) > 50
    assert replay.refused(model, records) == ""


def test_replay_command(model: Path, tmp_path: Path) -> None:
    """The command names the packet that it refuses, as the README shows."""
    records = [json.loads(line) for line in replay.EXAMPLE.splitlines()]
    log = tmp_path / "log.jsonl"
    command = [sys.executable, str(DIRECTORY / "replay.py"), str(log)]
    command += ["--model", str(model)]
    log.write_text("".join(json.dumps(record) + "\n" for record in records))
    result = subprocess.run(command, capture_output=True, text=True)
    assert (result.returncode, result.stderr) == (0, "")
    replay.forget(records)
    log.write_text("".join(json.dumps(record) + "\n" for record in records))
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    shown = result.stderr.splitlines()[0]
    assert shown.startswith("refused: line 11: ") and shown in README


# Two lines, for logs in which a Put slot passes from one line to another.
X, Y = 0x8000_0000, 0x8000_0040
Packets = list[dict[str, Any]]


def store(line: int) -> Packets:
    """Return the packets that give hart 0 a sector Modified."""
    return [
        {"packet": "D", "agent": 0, "op": "GetM", "addr": line},
        {"packet": "P", "hart": 1, "op": "ProbeInvalidate", "addr": line, "for": 0},
        {"packet": "R", "hart": 1, "addr": line, "answer": "none"},
        {"packet": "G", "agent": 0, "addr": line, "op": "GrantM"},
        {"packet": "C", "agent": 0, "addr": line},
        {"packet": "U", "agent": 0, "addr": line},
    ]


def put(line: int, slot: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the W of a Put of hart 0 and the WA that acknowledges it."""
    w = {"packet": "W", "hart": 0, "addr": line, "slot": slot}
    return w, {**w, "packet": "WA", "kind": "applied"}


def absorbed(line: int) -> tuple[Packets, dict[str, Any], Packets]:
    """Return a read by hart 1 of a line whose Put in slot 0 the probe absorbs.

    These are the packets before the reply, the reply, and the packets after it.
    """
    reply = {"packet": "R", "hart": 0, "addr": line, "answer": "absorbed", "slot": 0}
    before = [
        {"packet": "D", "agent": 1, "op": "GetS", "addr": line},
        {"packet": "P", "hart": 0, "op": "ProbeRead", "addr": line, "for": 1},
    ]
    after = [
        {"packet": "WA", "hart": 0, "addr": line, "slot": 0, "kind": "absorbed"},
        {"packet": "G", "agent": 1, "addr": line, "op": "GrantS"},
        {"packet": "C", "agent": 1, "addr": line},
        {"packet": "U", "agent": 1, "addr": line},
    ]
    return before, reply, after


def log(*cycles: Any) -> Packets:
    """Give each packet, or list of packets, the next cycle, and end the log."""
    records: Packets = []
    for number, cycle in enumerate(cycles, 1):
        packets = cycle if isinstance(cycle, list) else [cycle]
        records += [{"cycle": number, **packet} for packet in packets]
    return [*records, {"cycle": len(cycles) + 1, "packet": "END"}]


def shared_cycles() -> dict[str, tuple[Packets, Packets, Packets]]:
    """Return logs as the packets before one cycle, the cycle and those after."""
    w_x, wa_x = put(X)
    w_y, wa_y = put(Y)
    w_high, wa_high = put(X + 32)
    read, reply, rest = absorbed(Y)
    return {
        "a WA and the next Put": ([*store(X), w_x, *store(Y)], [wa_x, w_y], [wa_y]),
        "a WA and an absorbed Put": (
            [*store(X), w_x, *store(Y), *read],
            [wa_x, reply],
            rest,
        ),
        "a Put, its WA and the next Put": (
            [*store(X), *store(Y)],
            [w_x, wa_x, w_y],
            [wa_y],
        ),
        "a WA and the next Put of the line": (
            [*store(X), w_x, *store(X + 32)],
            [wa_x, w_high],
            [wa_high],
        ),
    }


SHARED_CYCLES = shared_cycles()


@pytest.mark.parametrize("name", SHARED_CYCLES)
def test_replay_takes_a_cycle_of_put_packets_in_any_order(
    model: Path, name: str
) -> None:
    """The order in which a log lists the packets of a cycle does not matter."""
    before, cycle, after = SHARED_CYCLES[name]
    for order in itertools.permutations(cycle):
        records = log(*before, list(order), *after)
        assert replay.refused(model, records) == "", [p["packet"] for p in order]


def bad_slots() -> dict[str, tuple[Packets, str]]:
    """Return illegal uses of a Put slot and the refusal of each."""
    w_x, wa_x = put(X)
    w_y, wa_y = put(Y)
    both = [*store(X), *store(Y)]  # lines 1 to 12
    return {
        "a Put into a busy slot": (
            log(*both, w_x, w_y, wa_x, wa_y),
            "line 14: Put slot (0, 0) is not free",
        ),
        "two Puts in one cycle": (
            log(*both, [w_x, w_y], wa_x, wa_y),
            "line 14: Put slot (0, 0) is not free",
        ),
        "a WA before its Put": (
            log(*both, wa_x, w_x),
            "line 13: WA matches no Put",
        ),
        "a WA for another line": (
            log(*both, w_x, wa_y),
            "line 14: WA matches no Put",
        ),
        "a WA for a free slot": (
            log(*both, [wa_x, w_y], wa_y),
            "line 13: WA matches no Put",
        ),
    }


BAD_SLOTS = bad_slots()


@pytest.mark.parametrize("name", BAD_SLOTS)
def test_replay_refuses_a_bad_use_of_a_put_slot(model: Path, name: str) -> None:
    """A slot serves one Put at a time, whatever its line."""
    records, reason = BAD_SLOTS[name]
    assert replay.refused(model, records) == reason


def test_replay_refuses_lines_that_exchange_slots(model: Path) -> None:
    """Whole lines cannot give two slots to each other in one cycle."""
    w_x, wa_x = put(X, 0)
    w_y, wa_y = put(Y, 1)
    w_next_y, wa_next_y = put(Y + 32, 0)
    w_next_x, wa_next_x = put(X + 32, 1)
    stores = [*store(X), *store(Y), w_x, w_y, *store(X + 32), *store(Y + 32)]
    exchange = [wa_x, wa_y, w_next_y, w_next_x]
    after = [wa_next_y, wa_next_x]
    # Each packet in its own cycle is a legal log.
    assert replay.refused(model, log(*stores, *exchange, *after)) == ""
    assert replay.refused(model, log(*stores, exchange, *after)) == (
        "line 27: the replay cannot order the lines that share Put slots in this cycle"
    )


def completion(records: Packets, agent: str) -> tuple[int, Packets]:
    """Return the place and the packets of the first G, C and U of an agent."""
    for start, record in enumerate(records):
        if record["packet"] == "G" and record.get("agent") == agent:
            group = records[start : start + 3]
            assert [packet["packet"] for packet in group] == ["G", "C", "U"]
            assert len({packet["cycle"] for packet in group}) == 1
            return start, group
    raise AssertionError(f"no grant of {agent}")


@pytest.mark.parametrize("agent", ["dma", "cbo"])
def test_replay_takes_a_completion_in_any_order(model: Path, agent: str) -> None:
    """A log may list the G, C and U of one cycle in any order."""
    records = replay.record_walk(model, "line", 100, 7, 2)
    start, group = completion(records, agent)
    for order in itertools.permutations(group):
        moved = [*records[:start], *order, *records[start + 3 :]]
        assert replay.refused(model, moved) == "", [p["packet"] for p in order]


@pytest.mark.parametrize("kind", ["C", "U"])
def test_replay_refuses_a_completion_for_the_other_sector(
    model: Path, kind: str
) -> None:
    """The C and U of a DMA request name the address of its D."""
    records = replay.record_walk(model, "line", 100, 7, 2)
    start, group = completion(records, "dma")
    other = hex(int(group[0]["addr"], 16) ^ 32)
    for order in itertools.permutations(group):
        forged = [
            {**packet, "addr": other} if packet["packet"] == kind else packet
            for packet in order
        ]
        reason = replay.refused(
            model, [*records[:start], *forged, *records[start + 3 :]]
        )
        assert f"{kind} of dma is for {other}, but its request is for" in reason


def read(records: Packets) -> Any:
    """Parse records as a log."""
    return replay.read_log(json.dumps(record) for record in records)


def test_replay_takes_the_request_that_ends_first() -> None:
    """Of two requests of one agent for a line, the one with a U goes first."""

    def dma(cycle: int, packet: str, addr: int, **fields: str) -> dict[str, Any]:
        record = {"cycle": cycle, "packet": packet, "agent": "dma", "addr": addr}
        return {**record, **fields}

    records = [
        dma(1, "D", X + 32, op="DMARead"),
        dma(1, "D", X, op="DMARead"),
        dma(1, "G", X, op="GrantData"),
        dma(1, "C", X),
        dma(1, "U", X),
        dma(2, "G", X + 32, op="GrantData"),
        dma(2, "C", X + 32),
        dma(2, "U", X + 32),
    ]
    replay.check_shared(read(records))


def test_replay_ends_a_log_when_nothing_is_outstanding() -> None:
    """END may share a cycle with the packet that finishes the last work."""
    w, wa = put(X)
    end = {"packet": "END"}
    for last in ([wa, end], [end, wa]):
        replay.check_shared(
            read([{"cycle": 1, **w}, *({"cycle": 2, **p} for p in last)])
        )
    with pytest.raises(replay.LogError, match="END with a packet outstanding"):
        replay.check_shared(read([{"cycle": 1, **w}, {"cycle": 2, **end}]))


def cbo(packet: str, **fields: str) -> dict[str, Any]:
    """Return a packet of a cbo of line X."""
    return {"packet": packet, "agent": "cbo", "addr": X, **fields}


CBO_G, CBO_C, CBO_U = cbo("G", op="GrantAck"), cbo("C"), cbo("U")


def cbo_clean() -> Packets:
    """Return the D of a cbo.clean of line X and its probes with their replies.

    Each takes one cycle of a log, so a G that follows them is in cycle 10. An
    eviction of the line sends the same probes.
    """
    packets = [cbo("D", op="CleanBlock")]
    for addr in (X, X + 32):
        for hart in (0, 1):
            probe = {"packet": "P", "hart": hart, "op": "ProbeRead", "addr": addr}
            reply = {"packet": "R", "hart": hart, "addr": addr, "answer": "none"}
            packets += [{**probe, "for": "fill"}, reply]
    return packets


def dma_read() -> Packets:
    """Return the packets of a DMA read of sector X that no hart holds."""
    request = {"agent": "dma", "addr": X}
    probes = []
    for hart in (0, 1):
        probe = {"packet": "P", "hart": hart, "op": "ProbeSnapshot", "addr": X}
        reply = {"packet": "R", "hart": hart, "addr": X, "answer": "none"}
        probes += [{**probe, "for": "dma"}, reply]
    return [
        {"packet": "D", "op": "DMARead", **request},
        *probes,
        {"packet": "G", "op": "GrantData", **request},
        {"packet": "C", **request},
        {"packet": "U", **request},
    ]


def test_replay_holds_a_cbo_line_until_its_release(model: Path) -> None:
    """A request behind a cbo waits for the cbo's U, not only for its G."""
    request, *service = store(X)  # the D, then P, R, G, C and U
    early = log(*cbo_clean(), CBO_G, request, *service, CBO_C, CBO_U)
    assert replay.refused(model, early) == (
        "line 12: the home serves another request of 64-byte line 0x80000000 "
        "between the G and U of its cbo"
    )
    # The request may be admitted while the cbo holds the line, and another line
    # is not held.
    for records in (
        log(*cbo_clean(), CBO_G, CBO_C, CBO_U, request, *service),
        log(*cbo_clean(), CBO_G, request, CBO_C, CBO_U, *service),
        log(*cbo_clean(), CBO_G, *store(Y), CBO_C, CBO_U),
    ):
        assert replay.refused(model, records) == ""


@pytest.mark.parametrize(
    "packets",
    [
        store(X)[:2],
        [store(X)[0], store(X)[3]],
        [store(X)[0], {"packet": "FILL", "addr": X}],
        dma_read()[:2],
        [dma_read()[0], dma_read()[5]],
    ],
    ids=["probe", "grant", "fill", "dma-probe", "dma-grant"],
)
def test_replay_refuses_every_service_of_a_held_line(packets: Packets) -> None:
    """Between the G and U of a cbo, the line gets no probe, grant or fill."""
    records = log(*cbo_clean(), CBO_G, *packets, CBO_C, CBO_U)
    with pytest.raises(replay.LogError, match="^line 12: the home serves another"):
        replay.check_shared(read(records))


def test_replay_takes_a_cbo_release_and_a_later_grant_in_one_cycle(
    model: Path,
) -> None:
    """The G, C and U of a cbo and the grant behind it may share a cycle."""
    request, probe, reply, grant, *rest = store(X)
    for order in itertools.permutations((grant, CBO_G, CBO_C, CBO_U)):
        records = log(*cbo_clean(), request, [probe, reply, *order], *rest)
        assert replay.refused(model, records) == "", [p["packet"] for p in order]
    # With the U in a later cycle, no order of the cycle serves the request.
    orders = [
        [probe, reply, *order]
        for order in itertools.permutations((grant, CBO_G, CBO_C))
    ]
    orders.append([CBO_G, probe, reply, grant, CBO_C])
    for late_order in orders:
        records = log(*cbo_clean(), request, late_order, CBO_U, *rest)
        reason = replay.refused(model, records)
        assert reason.startswith("line 11: "), [p["packet"] for p in late_order]
        assert "the cbo's G is taken after the rest" in reason


def test_replay_takes_service_ahead_of_a_cbo_in_the_cycle_of_its_grant(
    model: Path,
) -> None:
    """A request admitted before a cbo may be granted in the cycle of its G."""
    request, *probes, grant, completion, release = dma_read()
    demand, *recall = cbo_clean()
    records = log(
        request,
        *probes,
        demand,
        [grant, *recall, CBO_G],
        completion,
        release,
        CBO_C,
        CBO_U,
    )
    assert replay.refused(model, records) == ""


def test_replay_delays_a_cbo_grant_only_for_a_cycle_that_serves_its_line(
    model: Path,
) -> None:
    """An eviction of the line may follow the G within its cycle."""
    first, *others = cbo_clean()[1:]  # as the probes of an eviction
    split = log(*cbo_clean(), CBO_G, first, CBO_C, CBO_U, *others)
    merged = log(*cbo_clean(), [CBO_G, first], CBO_C, CBO_U, *others)
    for records in (split, merged):
        assert replay.refused(model, records) == ""


def test_replay_releases_a_dma_request_at_its_grant(model: Path) -> None:
    """A hart may be served between the G and the U of a DMA request."""
    *probed, grant, completion, release = dma_read()
    # The G of the read is in cycle 10, the grant of the hart in cycle 14, and
    # the C and U of the read in cycles 17 and 18.
    records = log(*probed, [], [], [], [], grant, *store(X), completion, release)
    assert replay.refused(model, records) == ""


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("W", "line 2: Expecting value"),
        ('{"cycle": 9, "packet": "X"}', "line 2: no known packet"),
        ('{"cycle": 9, "packet": "B"}', "line 2: B has other fields"),
        ('{"cycle": 9, "packet": "B", "addr": 32}', "line 2: 0x20 is not aligned"),
        ('{"cycle": 9, "packet": "B", "addr": "z"}', "line 2: "),
        ('{"cycle": 7, "packet": "B", "addr": 64}', "line 2: cycle 7 is in the past"),
        ('{"cycle": -1, "packet": "B", "addr": 64}', "line 2: no cycle"),
        (
            '{"cycle": 9, "packet": "C", "agent": 2, "addr": 64}',
            "line 2: C cannot have agent 2",
        ),
        ('{"cycle": 9, "packet": []}', "line 2: no known packet"),
        ('{"cycle": 9, "packet": {}}', "line 2: no known packet"),
        ("[9]", "line 2: no known packet"),
        ('{"cycle": 9.0, "packet": "B", "addr": 64}', "line 2: no cycle"),
        ('{"cycle": true, "packet": "B", "addr": 64}', "line 2: no cycle"),
        ('{"cycle": 9, "packet": "B", "addr": 64.0}', "line 2: no address"),
        ('{"cycle": 9, "packet": "B", "addr": []}', "line 2: no address"),
        (
            '{"cycle": 9, "packet": "C", "agent": 0.0, "addr": 64}',
            "line 2: C cannot have agent 0.0",
        ),
        (
            '{"cycle": 9, "packet": "C", "agent": [], "addr": 64}',
            "line 2: C cannot have agent []",
        ),
        (
            '{"cycle": 9, "packet": "W", "hart": true, "addr": 64, "slot": 0}',
            "line 2: W cannot have hart True",
        ),
        (
            '{"cycle": 9, "packet": "W", "hart": 0, "addr": 64, "slot": 0.0}',
            "line 2: W cannot have slot 0.0",
        ),
        pytest.param("9" * 5000, "line 2: ", id="a number too long to read"),
        pytest.param("[" * 100_000, "line 2: ", id="a value too deep to read"),
    ],
)
def test_replay_refuses_a_malformed_log(line: str, reason: str) -> None:
    """A log that does not follow the format is no evidence."""
    first = '{"cycle": 8, "packet": "D", "agent": 0, "op": "GetS", "addr": 64}'
    with pytest.raises(replay.LogError) as error:
        replay.read_log([first, line])
    assert str(error.value).startswith(reason)


def test_readme_describes_the_packets() -> None:
    """The README lists the fields of every packet that a log can hold."""
    fields = {name: ", ".join(known) or "none" for name, known in replay.FIELDS.items()}
    assert {row[0]: row[1] for row in table("Packet")} == fields
