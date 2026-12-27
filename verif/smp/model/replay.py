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

"""Replay a log of the home's packets as steps of the two-hart protocol model.

A log holds one JSON object per line: a cycle, a packet that was transferred at
the home in that cycle, and the packet's fields. README.md lists them. Every
64-byte line is replayed on its own. The packets of a cycle can be taken in any
order, and the replay fails at the first cycle for which it finds no allowed
order.
"""

import argparse
import itertools
import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, NamedTuple

HERE = Path(__file__).resolve().parent
MODEL = HERE / "sim_build" / "home_model"

HARTS = (0, 1)
AGENTS = (0, 1, "dma", "cbo")
SLOTS = (0, 1)
REQUESTS = (
    "GetS GetM GetMZero LoadReserved StoreConditional CleanBlock FlushBlock "
    "DMARead DMAWrite"
).split()
GRANTS = "GrantS GrantM GrantMZero GrantData GrantAck GrantFail".split()
PROBES = "ProbeRead ProbeInvalidate ProbeSnapshot CheckSC".split()
NAMED = ("absorbed", "wait_put")  # answers that name a Put slot
ANSWERS = ("none", "data", *NAMED, "sc_valid", "sc_invalid")

# The values of each field of each packet, in the order of the model's words.
FIELDS: dict[str, dict[str, Sequence[Any]]] = {
    "D": {"agent": AGENTS, "op": REQUESTS, "addr": ()},
    "G": {"agent": AGENTS, "addr": (), "op": GRANTS},
    "C": {"agent": AGENTS, "addr": ()},
    "U": {"agent": AGENTS, "addr": ()},
    "P": {"hart": HARTS, "addr": (), "op": PROBES, "for": (0, 1, "dma", "fill")},
    "R": {"hart": HARTS, "addr": (), "answer": ANSWERS},
    "W": {"hart": HARTS, "addr": (), "slot": SLOTS},
    "WA": {
        "hart": HARTS,
        "addr": (),
        "slot": SLOTS,
        "kind": ("applied", "absorbed"),
    },
    "FILL": {"addr": ()},
    "WRITE": {"addr": ()},
    "B": {"addr": ()},
    "END": {},
}
WHOLE_LINE = {"FILL", "WRITE", "B"}
# These configurations place their two sectors in two lines.
TWO_LINES = {"c5", "c5x"}
# Their evictions leave out the probes of a line's other half, which a log has.
WITHOUT_LOG = {"c3", "c4"}
# The packets of one DMA or management request, in order.
PHASES = "DGCU"


class LogError(Exception):
    """A log line that is malformed or that the protocol does not allow."""

    def __init__(self, number: int, reason: str) -> None:
        """Name the line of the log."""
        super().__init__(f"line {number}: {reason}")
        self.number = number


class Packet(NamedTuple):
    """One packet of a log."""

    number: int  # its line in the log
    cycle: int
    line: int | None  # the 64-byte line, or None for END
    text: str  # as the model writes it
    fields: dict[str, Any]


def address(value: Any) -> int:
    """Return an address given as a number or as a string such as "0x80"."""
    if isinstance(value, str):
        value = int(value, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"no address: {value!r}")
    return value


def known(value: Any, allowed: Sequence[Any]) -> bool:
    """Return whether value is in allowed with its JSON type: 0.0 and true are not."""
    return any(type(value) is type(item) and value == item for item in allowed)


def parse(number: int, record: Any) -> Packet:
    """Check one record and translate it for the model."""
    kind = record.get("packet") if isinstance(record, dict) else None
    if not isinstance(kind, str) or kind not in FIELDS:
        raise LogError(number, f"no known packet: {record!r}")
    fields = dict(FIELDS[kind])
    if record.get("answer") in NAMED:
        fields["slot"] = SLOTS
    wrong = record.keys() ^ {"cycle", "packet", *fields}
    if wrong:
        raise LogError(number, f"{kind} has other fields: {sorted(wrong)}")
    cycle = record["cycle"]
    if isinstance(cycle, bool) or not isinstance(cycle, int) or cycle < 0:
        raise LogError(number, f"no cycle: {cycle!r}")
    words, line = [kind], None
    for name, allowed in fields.items():
        value = record[name]
        if name != "addr":
            if not known(value, allowed):
                raise LogError(number, f"{kind} cannot have {name} {value!r}")
            words.append(str(value))
            continue
        try:
            base = address(value)
        except ValueError as error:
            raise LogError(number, str(error)) from error
        whole = kind in WHOLE_LINE or record.get("agent") == "cbo"
        whole |= record.get("op") in ("GetMZero", "GrantMZero")
        if base % (64 if whole else 32):
            raise LogError(number, f"{base:#x} is not aligned for {kind}")
        line = base // 64
        words.append(str(base // 32 % 2))
    return Packet(number, cycle, line, " ".join(words), record)


def read_log(lines: Iterable[str]) -> list[Packet]:
    """Parse a log. Cycles never decrease."""
    packets: list[Packet] = []
    for number, text in enumerate(lines, 1):
        if not text.strip():
            continue
        try:
            record = json.loads(text)
        except (ValueError, RecursionError) as error:  # also too long or too deep
            raise LogError(number, str(error)) from error
        packet = parse(number, record)
        if packets and packet.cycle < packets[-1].cycle:
            raise LogError(number, f"cycle {packet.cycle} is in the past")
        packets.append(packet)
    return packets


def sector_of(packet: Packet) -> int:
    """Return the address that a packet names."""
    return address(packet.fields["addr"])


def slot_of(packet: Packet) -> tuple[int, int] | None:
    """Return the hart and Put slot that a packet takes or frees, or None."""
    fields = packet.fields
    if fields["packet"] in ("W", "WA") or fields.get("answer") == "absorbed":
        return fields["hart"], fields["slot"]
    return None


def follow_slot(
    slot: tuple[int, int], held: int | None, packets: Sequence[Packet]
) -> int | None:
    """Return the sector that a Put slot serves after the packets of a cycle.

    held is the sector that it serves before them, or None if it is free. W, or
    the answer that absorbs the Put, takes a free slot, and WA of that sector
    frees it. The packets can be taken in any order.
    """
    takes = [p for p in packets if p.fields["packet"] != "WA"]
    acks = [p for p in packets if p.fields["packet"] == "WA"]
    busy = f"Put slot {slot} is not free"
    if held is not None:
        # The WA of the sector in the slot comes before every other packet.
        freed = next((p for p in acks if sector_of(p) == held), None)
        if freed is None:
            first = packets[0]
            reason = "WA matches no Put" if first.fields["packet"] == "WA" else busy
            raise LogError(first.number, reason)
        acks.remove(freed)
    for ack in acks:
        take = next((p for p in takes if sector_of(p) == sector_of(ack)), None)
        if take is None:
            raise LogError(ack.number, "WA matches no Put")
        takes.remove(take)
    if len(takes) > 1:
        raise LogError(takes[1].number, busy)
    return sector_of(takes[0]) if takes else None


def order_lines(
    on_slot: dict[tuple[int, int], list[Packet]],
    before: dict[tuple[int, int], int],
    after: dict[tuple[int, int], int],
) -> None:
    """Check that whole lines can be taken in an order that serves every slot.

    Each line of a cycle is replayed in any order of its packets, so where lines
    share a slot, the line that holds it before the cycle goes first and the line
    that holds it afterwards goes last. A cycle for which that gives a circle is
    refused, although packets of two lines in turns might serve it.
    """
    order: TopologicalSorter[int | None] = TopologicalSorter()
    for slot, packets in on_slot.items():
        lines = {p.line for p in packets}
        if slot in before:
            first = before[slot] // 64
            for line in lines - {first}:
                order.add(line, first)
        if slot in after:
            last = after[slot] // 64
            for line in lines - {last}:
                order.add(last, line)
    try:
        order.prepare()
    except CycleError as error:
        number = min(p.number for packets in on_slot.values() for p in packets)
        reason = "the replay cannot order the lines that share Put slots in this cycle"
        raise LogError(number, reason) from error


def follow_request(
    agent: str, last: str, sector: int, packets: Sequence[Packet]
) -> tuple[str, int]:
    """Return the last packet and the address of a DMA or management request.

    A line has one request of each agent at a time, and its D, G, C and U name
    one address. last and sector describe it before the packets of a cycle, which
    can be taken in any order. A request that ends in the cycle goes before one
    that stays open.
    """
    left = list(packets)
    while left:
        kind = PHASES[(PHASES.index(last) + 1) % len(PHASES)]
        found = [p for p in left if p.fields["packet"] == kind]
        if kind == "D":
            ended = {sector_of(p) for p in left if p.fields["packet"] == "U"}
            fit = sorted(found, key=lambda p: sector_of(p) not in ended)
        else:
            fit = [p for p in found if sector_of(p) == sector]
        if fit:
            last, sector = kind, sector_of(fit[0])
            left.remove(fit[0])
        elif found:
            raise LogError(
                found[0].number,
                f"{kind} of {agent} is for {sector_of(found[0]):#x}, "
                f"but its request is for {sector:#x}",
            )
        else:
            raise LogError(
                left[0].number,
                f"{left[0].fields['packet']} of {agent} is out of order; the model "
                "has one DMA and one management request per line at a time",
            )
    return last, sector


def serves(packet: Packet) -> bool:
    """Return whether the home serves a hart or DMA request with this packet."""
    kind = packet.fields["packet"]
    if kind == "P":
        return packet.fields["for"] != "fill"
    return kind == "FILL" or (kind == "G" and packet.fields["agent"] != "cbo")


def check_shared(
    packets: Iterable[Packet], late_grants: set[int] | None = None
) -> None:
    """Check what one line alone cannot show, and the completions of agents.

    A Put slot serves one sector from W, or from the answer that absorbed it, to
    WA, whatever the line. The model takes C and U of the DMA and management
    agents together with their G, so their order and addresses are checked here.
    Each slot and each request takes the packets of a cycle in an order that it
    allows.

    A DMA request hands over its sector at its G, but a cbo keeps the requests
    behind it waiting until its U, although the model releases it at G. In a
    cycle between the two, the home serves no other request of the line. Where
    a cycle serves the line and has the G of a cbo but not its U, what it
    serves has to go first, so the log line of that G is added to late_grants.
    """
    slots: dict[tuple[int, int], int] = {}  # the sector in each busy Put slot
    requests: dict[tuple[str, int | None], tuple[str, int]] = {}  # last packet, sector
    unreleased: set[int | None] = set()  # lines with a cbo past G and before U
    for _, cycle in itertools.groupby(packets, key=lambda packet: packet.cycle):
        group = list(cycle)
        on_slot: dict[tuple[int, int], list[Packet]] = {}
        on_request: dict[tuple[str, int | None], list[Packet]] = {}
        end = None
        for packet in group:
            if slot := slot_of(packet):
                on_slot.setdefault(slot, []).append(packet)
            elif packet.fields.get("agent") in ("dma", "cbo"):
                key = packet.fields["agent"], packet.line
                on_request.setdefault(key, []).append(packet)
            elif packet.fields["packet"] == "END":
                end = packet
        # END is taken where nothing is outstanding: every busy slot has a packet
        # in its cycle, and every open request has the packets that complete it.
        if end and (
            slots.keys() - on_slot.keys()
            or any(
                len(on_request.get(key, [])) < len(PHASES) - 1 - PHASES.index(last)
                for key, (last, _) in requests.items()
            )
        ):
            raise LogError(end.number, "END with a packet outstanding")
        before = dict(slots)
        for slot, found in on_slot.items():
            held = follow_slot(slot, slots.pop(slot, None), found)
            if held is not None:
                slots[slot] = held
        order_lines(on_slot, before, slots)
        for key, found in on_request.items():
            state = requests.get(key, ("U", 0))
            requests[key] = follow_request(key[0], *state, found)
        # A U of this cycle can be taken before the rest, so it holds nothing back.
        closing = {
            p.line
            for p in group
            if p.fields["packet"] == "U" and p.fields["agent"] == "cbo"
        }
        for packet in group:
            if packet.line in unreleased - closing and serves(packet):
                raise LogError(
                    packet.number,
                    "the home serves another request of 64-byte line "
                    f"{sector_of(packet) // 64 * 64:#x} between the G and U of its cbo",
                )
        unreleased = {
            line
            for (agent, line), (last, _) in requests.items()
            if agent == "cbo" and last in ("G", "C")
        }
        if late_grants is not None:
            # Of two cbo Gs of a line in one cycle, one goes last: they read the
            # same to the model.
            grants = {
                p.line: p.number
                for p in group
                if p.fields["packet"] == "G" and p.fields["agent"] == "cbo"
            }
            served = {p.line for p in group if serves(p)}
            late_grants.update(
                number for line, number in grants.items() if line in unreleased & served
            )


def replay(model: Path, packets: Sequence[Packet]) -> dict[int, str]:
    """Replay each line of a log. Return the model's summary per line."""
    errors = []
    late_grants: set[int] = set()  # cbo grants to take last in a cycle, by log line
    try:
        check_shared(packets, late_grants)
    except LogError as error:
        errors.append(error)
    summaries = {}
    for line in sorted({p.line for p in packets if p.line is not None}):
        # The model releases a cbo at G. A late grant goes after the rest of its
        # cycle, so what that cycle serves was admitted ahead of the cbo.
        chosen = sorted(
            (
                p
                for p in packets
                if p.line in (line, None)
                and not (p.fields.get("agent") in ("dma", "cbo") and p.text[0] in "CU")
            ),
            key=lambda p: (p.cycle, p.number in late_grants),
        )
        # To the model, a cycle with a "+" is a cycle of its own.
        text = "".join(
            f"{p.cycle}{'+' if p.number in late_grants else ''} {p.text}\n"
            for p in chosen
        )
        result = subprocess.run(
            [model.resolve(), "--replay"], input=text, capture_output=True, text=True
        )
        if result.returncode == 1:
            place, _, rest = result.stdout.strip().partition(": ")
            refused = chosen[int(place.split()[1]) - 1]
            reason, newline, allowed = rest.replace("+:", ":", 1).partition("\n")
            if refused.cycle in {p.cycle for p in chosen if p.number in late_grants}:
                reason += "; the cbo's G is taken after the rest, as its U comes later"
            reason = f"64-byte line {line * 64:#x}, {reason}{newline}{allowed}"
            # The model can split a cycle. Point to its start in the original
            # log, even if projection omitted or moved that first packet.
            first = min(
                p.number
                for p in packets
                if p.cycle == refused.cycle and p.line in (line, None)
            )
            errors.append(LogError(first, reason))
        elif result.returncode:
            raise RuntimeError(f"{model} failed: {result.stdout}{result.stderr}")
        summaries[line] = result.stdout.strip()
    if errors:
        raise min(errors, key=lambda error: error.number)
    return summaries


def record_walk(
    model: Path, config: str, steps: int, seed: int, stages: int
) -> list[dict[str, Any]]:
    """Return the log of a pseudo-random legal run of the model."""
    command = [str(model.resolve()), "--config", config, "--stages", str(stages)]
    command += ["--walk", str(steps), "--seed", str(seed)]
    text = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    base, apart = 0x8000_0000, 64 if config in TWO_LINES else 32
    records = []
    for line in text.splitlines():
        cycle, kind, *words = line.split()
        record: dict[str, Any] = {"cycle": int(cycle), "packet": kind}
        names = [*FIELDS[kind], *(["slot"] if len(words) > len(FIELDS[kind]) else [])]
        for name, word in zip(names, words, strict=True):
            step = 64 if kind in WHOLE_LINE else apart
            value: Any = int(word) if word.isdigit() else word
            record[name] = hex(base + step * int(word)) if name == "addr" else value
        records.append(record)
        if kind == "G" and record["agent"] in ("dma", "cbo"):
            rest = {k: v for k, v in record.items() if k in ("agent", "addr")}
            for later in ("C", "U"):
                records.append({"cycle": int(cycle), "packet": later, **rest})
    return records


# A store of hart 0 misses in L2. Hart 0 then evicts the line and sends its Put
# just before the probe for a load of hart 1 arrives, so its answer names the Put.
EXAMPLE = """\
{"cycle": 1, "packet": "D", "agent": 0, "op": "GetM", "addr": "0x80000040"}
{"cycle": 2, "packet": "FILL", "addr": "0x80000040"}
{"cycle": 3, "packet": "P", "hart": 1, "op": "ProbeInvalidate", "addr": "0x80000040", "for": 0}
{"cycle": 4, "packet": "R", "hart": 1, "addr": "0x80000040", "answer": "none"}
{"cycle": 5, "packet": "G", "agent": 0, "addr": "0x80000040", "op": "GrantM"}
{"cycle": 6, "packet": "C", "agent": 0, "addr": "0x80000040"}
{"cycle": 7, "packet": "U", "agent": 0, "addr": "0x80000040"}
{"cycle": 8, "packet": "D", "agent": 1, "op": "GetS", "addr": "0x80000040"}
{"cycle": 9, "packet": "P", "hart": 0, "op": "ProbeRead", "addr": "0x80000040", "for": 1}
{"cycle": 10, "packet": "W", "hart": 0, "addr": "0x80000040", "slot": 0}
{"cycle": 11, "packet": "R", "hart": 0, "addr": "0x80000040", "answer": "wait_put", "slot": 0}
{"cycle": 12, "packet": "WA", "hart": 0, "addr": "0x80000040", "slot": 0, "kind": "applied"}
{"cycle": 13, "packet": "G", "agent": 1, "addr": "0x80000040", "op": "GrantS"}
{"cycle": 14, "packet": "C", "agent": 1, "addr": "0x80000040"}
{"cycle": 15, "packet": "U", "agent": 1, "addr": "0x80000040"}
{"cycle": 16, "packet": "END"}
"""

Records = list[dict[str, Any]]


def changed(number: int, **fields: Any) -> Callable[[Records], None]:
    """Forge fields of one record, counted from one."""
    return lambda records: records[number - 1].update(fields)


def swapped(number: int) -> Callable[[Records], None]:
    """Exchange a record with the next one."""

    def forge(records: Records) -> None:
        first, second = records[number - 1 : number + 1]
        first["cycle"], second["cycle"] = second["cycle"], first["cycle"]
        records[number - 1 : number + 1] = second, first

    return forge


def dropped(number: int, count: int = 1) -> Callable[[Records], None]:
    """Remove records."""
    return lambda records: records.__delitem__(slice(number - 1, number - 1 + count))


def inserted(number: int, **record: Any) -> Callable[[Records], None]:
    """Add a record in front of another one."""
    return lambda records: records.insert(
        number - 1, {"cycle": records[number - 1]["cycle"], **record}
    )


def forget(records: Records) -> None:
    """Let hart 0 answer without its Put, which is on the way."""
    records[10]["answer"] = "none"
    del records[10]["slot"]


# Forged versions of the example, each with the line that must be refused.
FORGERIES: dict[str, tuple[Callable[[Records], None], int]] = {
    "a grant before the peer has answered": (swapped(4), 4),
    "a grant without a probe of the peer": (dropped(3, 2), 3),
    "a grant before the named Put is acknowledged": (swapped(12), 12),
    "a grant to the other hart": (changed(13, agent=0), 13),
    "a release before the completion": (swapped(6), 6),
    "a request before the line is released": (
        inserted(7, packet="D", agent=0, op="GetM", addr="0x80000040"),
        7,
    ),
    "data from a hart without a copy": (changed(4, answer="data"), 4),
    "an absorbed answer for a Put that was sent": (changed(11, answer="absorbed"), 11),
    "an answer that forgets the Put": (forget, 11),
    "a grant without the peer's answer": (dropped(11), 12),
    "an answer that names the other slot": (changed(11, slot=1), 11),
    "an acknowledgement for the other slot": (changed(12, slot=1), 12),
    "an acknowledgement of the other kind": (changed(12, kind="absorbed"), 12),
    "a Put that was never sent": (dropped(10), 10),
    "a write response without a write": (
        inserted(9, packet="B", addr="0x80000040"),
        9,
    ),
    "a read probe for a store": (changed(3, op="ProbeRead"), 3),
    "an end with a request outstanding": (dropped(13, 3), 13),
}


def refused(model: Path, records: Records) -> str:
    """Return why a log is refused, or an empty string."""
    try:
        replay(model, read_log(json.dumps(record) for record in records))
    except LogError as error:
        return str(error)
    return ""


def self_test(model: Path) -> str:
    """Check that legal logs are accepted and forged ones are refused."""
    example = [json.loads(line) for line in EXAMPLE.splitlines()]
    if reason := refused(model, example):
        raise AssertionError(f"the example is refused: {reason}")
    for name, (forge, number) in FORGERIES.items():
        forged = [dict(record) for record in example]
        forge(forged)
        reason = refused(model, forged)
        if not reason.startswith(f"line {number}:"):
            raise AssertionError(f"{name}: {reason or 'accepted'}")
    # Every packet has a partner, so a run is illegal with one packet twice or
    # missing. Only a FILL may be missing: L2 may hold the line at the start.
    walk = record_walk(model, "line", 260, 5, 2)
    if reason := refused(model, walk):
        raise AssertionError(f"a run of the model is refused: {reason}")
    edits = 0
    for index, record in enumerate(walk[:-1]):
        before, after = walk[:index], walk[index + 1 :]
        if not refused(model, [*before, record, record, *after]):
            raise AssertionError(f"accepted twice: {record}")
        if record["packet"] != "FILL" and not refused(model, before + after):
            raise AssertionError(f"accepted without: {record}")
        edits += 1 + (record["packet"] != "FILL")
    return f"{len(FORGERIES)} forgeries and {edits} edits of a run are refused"


def main(argv: Sequence[str] | None = None) -> int:
    """Replay a log, print one, or test the replay itself."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", nargs="?", help="a log, or - for standard input")
    parser.add_argument("--model", type=Path, default=MODEL, help="the built model")
    parser.add_argument("--self-test", action="store_true", help="test the replay")
    parser.add_argument(
        "--make-log",
        metavar="CONFIG",
        help="print a legal log of a configuration other than c3 and c4",
    )
    parser.add_argument("--steps", type=int, default=200, help="steps for --make-log")
    parser.add_argument("--seed", type=int, default=1, help="seed for --make-log")
    parser.add_argument("--stages", type=int, default=2, help="S for --make-log")
    arguments = parser.parse_args(argv)
    if not arguments.model.is_file():
        parser.error(f"no model at {arguments.model}: run make in {HERE}")
    if arguments.self_test:
        print(self_test(arguments.model))
        return 0
    if arguments.make_log in WITHOUT_LOG:
        parser.error(f"{arguments.make_log} leaves out packets that a log has")
    if arguments.make_log:
        for record in record_walk(
            arguments.model,
            arguments.make_log,
            arguments.steps,
            arguments.seed,
            arguments.stages,
        ):
            print(json.dumps(record))
        return 0
    if not arguments.log:
        parser.error("no log")
    try:
        if arguments.log == "-":
            packets = read_log(sys.stdin)
        else:
            with open(arguments.log) as stream:
                packets = read_log(stream)
        summaries = replay(arguments.model, packets)
    except LogError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    for line, summary in summaries.items():
        print(f"line {line * 64:#x}: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
