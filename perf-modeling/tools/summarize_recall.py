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

"""Summarize replacement-recall and admission observers from the pinned RTL.

All spans are edge differences, not inclusive cycle counts. These observers
are read-only; the stream capture's legacy TOTAL checker is ignored because
it recorded a selection candidate rather than an accepted operation.
"""

from __future__ import annotations

import argparse
from collections import Counter
import gzip
import hashlib
import heapq
import json
from pathlib import Path
from typing import Any


def records(path: Path):
    """Read tokenized observer records from a plain or compressed file."""
    with gzip.open(path, "rt") if path.suffix == ".gz" else path.open() as source:
        for line in source:
            yield line.split()


def summary(directory: Path, accepted_selection_check: bool = False) -> dict[str, Any]:
    """Check reply-driven recalls and retain distributions needed for comparison."""
    violations: list[str] = []
    spans: dict[str, Counter] = {}
    counts = Counter()

    def span(name: str, value: int) -> None:
        spans.setdefault(name, Counter())[value] += 1

    def check(condition: bool, message: str) -> None:
        if not condition:
            violations.append(message)

    def path(name: str) -> Path:
        plain = directory / (name + ".log")
        return plain if plain.exists() else plain.with_suffix(".log.gz")

    active = None
    turns: set[int] = set()
    for f in records(path("recall_l1d")):
        if not f:
            continue
        if f[0] == "TOTAL":
            if accepted_selection_check:
                counts["excluded_idle_edges"] = int(f[1])
                check(int(f[2]) == 0, "local selection during probe ownership")
            continue
        kind, cycle = f[0], int(f[1])
        if kind == "B":
            check(active is None, f"overlapping L1D probes at {cycle}")
            active = (cycle, f[2])
            counts["probe_captures"] += 1
            counts["probe_launches"] += int(f[4])
        elif kind == "E":
            check(active is not None and active[1] == f[2], f"unmatched R at {cycle}")
            if active is not None:
                span(
                    "capture_to_reply_dirty" if int(f[3]) else "capture_to_reply_clean",
                    cycle - active[0],
                )
            active = None
            counts["absorbed_replies"] += int(f[4])
            local, grant, store, look, read, credit = map(int, f[5:11])
            check(
                local == bool(grant or store or look or (read and credit == 3)),
                f"local credit mismatch at {cycle}",
            )
            if local:
                turns.add(cycle + 1)
        elif kind == "Y":
            check(cycle in turns, f"uncredited local turn at {cycle}")
            turns.discard(cycle)
            counts["local_turns"] += 1
            counts["local_read_turns"] += int(f[5])
        elif kind in {"W", "A"}:
            # W: hit, accepted, sampled conflict, P, retry, window, raw conflict.
            # A: accepted, sampled conflict, P, retry, raw conflict.
            accepted = int(f[4] if kind == "W" else f[3])
            conflict, offered, retry = map(int, f[5:8] if kind == "W" else f[4:7])
            check(
                not accepted or not (conflict or offered or retry),
                f"hint guard mismatch at {cycle}",
            )
            counts["hint_" + kind + "_probe_vetoes"] += offered
            counts["hint_" + kind + "_sample_differs"] += conflict != int(f[-1])
    check(not turns, "missing credited local turns")
    check(counts["probe_captures"] > 0, "no replacement probe evidence")
    if accepted_selection_check:
        check(counts["excluded_idle_edges"] > 0, "no accepted-selection evidence")

    fills = {}
    for f in records(path("recall_home")):
        kind, cycle = f[0], int(f[1])
        if kind == "F":
            index, phase, recall = map(int, f[2:5])
            if phase == 1 and recall == 0 and int(f[8]) == 0:
                fills[index] = dict(
                    begin=cycle, victim=int(f[6], 16), replies=[], detached=None
                )
            state = fills.get(index)
            if state is None:
                continue
            if phase == 2:
                check(
                    len(state["replies"]) == 2, f"detach without two replies at {cycle}"
                )
                check(f[9] == "1", f"detach without row data at {cycle}")
                counts["dirty_detaches" if int(f[10]) else "clean_detaches"] += 1
                span("recall_to_detach", cycle - state["begin"])
                if state["replies"]:
                    span("last_reply_to_detach", cycle - state["replies"][-1])
                state["detached"] = cycle
            elif phase == 5 and state["detached"] is not None:
                span("detach_to_memory", cycle - state["detached"])
                del fills[index]
        elif kind == "R":
            index = int(f[2]) - 24  # coherence_pkg::fill_base(1) at this revision
            state = fills.get(index)
            check(state is not None, f"reply without recall owner at {cycle}")
            if state is not None:
                check(
                    int(f[3], 16) == state["victim"] + 32 * len(state["replies"]),
                    f"wrong recall sector at {cycle}",
                )
                state["replies"].append(cycle)
        elif kind == "D" and f[3] == "1":
            counts["prefetch_decisions"] += 1
            if f[5] == "1":
                check(
                    f[4] == "0" and f[6] == "1",
                    f"invalid prefetch admission at {cycle}",
                )
                counts["prefetch_fills"] += 1
    check(
        counts["clean_detaches"] + counts["dirty_detaches"] > 0,
        "no home detach evidence",
    )

    # The W observer sees registered ownership on the edge after a Detach
    # or memory response clears the slot. Verify its lifetime independently
    # of the fill-phase records, including clean victims with no memory write.
    ownership_events = (
        (int(f[1]), 0, f) for f in records(path("home_probe")) if f[0] in {"W", "R"}
    )
    phase_events = (
        (int(f[1]), 1, f) for f in records(path("recall_home")) if f[0] == "F"
    )
    owners = {}
    expected_release = {}
    valid = 0
    for cycle, _source, f in heapq.merge(
        ownership_events, phase_events, key=lambda item: item[:2]
    ):
        if f[0] == "W":
            new_valid = int(f[2], 2)
            released = valid & ~new_valid
            for slot in range(2):
                if not (released & (1 << slot)):
                    continue
                owner = owners.pop(slot, None)
                check(owner is not None, f"slot release without owner at {cycle}")
                check(
                    expected_release.pop(slot, None) == cycle,
                    f"premature or delayed victim release at {cycle}",
                )
                if owner is not None:
                    counts[
                        "dirty_slot_releases"
                        if owner["dirty"]
                        else "clean_slot_releases"
                    ] += 1
                    span("victim_slot_residence", cycle - owner["begin"])
            valid = new_valid
        elif f[0] == "R" and int(f[2]) >= 16:
            slot = int(f[2]) - 16  # memory write identities at this revision
            owner = owners.get(slot)
            check(
                owner is not None and owner["dirty"] and owner["detached"],
                f"write response without detached dirty owner at {cycle}",
            )
            expected_release[slot] = cycle + 1
        elif f[0] == "F":
            index, phase, recall = map(int, f[2:5])
            slot = int(f[7])
            if phase == 1 and recall == 0 and int(f[8]) == 0:
                check(slot not in owners, f"victim slot reused at {cycle}")
                check(
                    bool(valid & (1 << slot)), f"recall without victim slot at {cycle}"
                )
                owners[slot] = dict(
                    begin=cycle, fill=index, detached=False, dirty=False
                )
                counts["victim_slot_allocations"] += 1
            elif phase == 2:
                owner = owners.get(slot)
                check(
                    owner is not None and owner["fill"] == index,
                    f"detach without victim slot at {cycle}",
                )
                check(bool(valid & (1 << slot)), f"slot freed before Detach at {cycle}")
                if owner is not None:
                    owner.update(detached=True, dirty=bool(int(f[10])))
                    if not owner["dirty"]:
                        expected_release[slot] = cycle + 1
    check(not expected_release, "missing victim slot releases")

    outstanding = {}
    for f in records(path("home_probe")):
        if f[0] == "T" and f[2] == "1" and f[7] == "1":
            check(
                f[11] == "1" and f[12] == "1",
                f"prefetch spent reserved fill/way at {f[1]}",
            )
            check(
                f[9] == "0" or f[10] == "1",
                f"prefetch spent last victim slot at {f[1]}",
            )
        elif f[0] == "M":
            outstanding[int(f[4])] = (int(f[1]), int(f[2]))
        elif f[0] == "R":
            ident = int(f[2])
            if ident in outstanding:
                begin, write = outstanding.pop(ident)
                span(
                    "memory_write_response" if write else "memory_read_response",
                    int(f[1]) - begin,
                )
    # Pair each prefetched line with its identity before it returns through U.
    # Older observers do not include L/Q/U, so retain an explicit count.
    agent_events = (
        (int(f[1]), 0, f)
        for f in records(path("agent_probe"))
        if f[0] in {"L", "Q", "D", "U"}
    )
    decision_events = (
        (int(f[1]), 1, f)
        for f in records(path("home_probe"))
        if f[0] == "T" and f[2] == "1"
    )
    table_requests = {}
    live = {}
    for cycle, _source, f in heapq.merge(
        agent_events, decision_events, key=lambda item: item[:2]
    ):
        kind = f[0]
        if kind == "L":
            table_requests[int(f[3])] = {"load": cycle}
            counts["prefetch_table_loads"] += 1
        elif kind == "Q":
            ident, address = int(f[3]), int(f[2], 16)
            state = table_requests.pop(ident, None)
            check(state is not None, f"endpoint request without table load at {cycle}")
            if state is None:
                continue
            # The L observer shifts a line-width value and loses high address
            # bits. Q records the full byte address for the same identity.
            state.update(address=address, endpoint=cycle)
            # Q includes requests dropped by the agent's live-line filter.
            # They never send D or receive U, and must not shadow a later
            # genuine request to the same address when pairing these records.
            if any(held["address"] == address for held in live.values()):
                counts["prefetch_duplicate_drops"] += 1
            else:
                check(ident not in live, f"live identity reused at {cycle}")
                live[ident] = state
        elif kind == "U":
            state = live.pop(int(f[2]), {})
            if "decision" in state:
                span(
                    "prefetch_decision_to_U_hit"
                    if state["hit"]
                    else "prefetch_decision_to_U_absent",
                    cycle - state["decision"],
                )
        else:
            address = int(f[2] if kind == "D" else f[3], 16)
            state = next((s for s in live.values() if s["address"] == address), None)
            if state is None:
                continue
            if kind == "D":
                check("D" not in state, f"duplicate D at {cycle}")
                span("prefetch_table_load_to_D", cycle - state["load"])
                state["D"] = cycle
            elif kind == "T" and "D" in state:
                span("prefetch_D_to_decision", cycle - state["D"])
                state["decision"], state["hit"] = cycle, int(f[6])
    return {
        "edge_difference_convention": True,
        "counts": dict(counts),
        "spans": {name: dict(sorted(values.items())) for name, values in spans.items()},
        "violations": violations[:20],
        "violation_count": len(violations),
        "log_sha256": {
            name: hashlib.sha256(path(name).read_bytes()).hexdigest()
            for name in ("recall_home", "recall_l1d", "home_probe", "agent_probe")
        },
    }


def main() -> int:
    """Write the evidence summary and fail on a nonvacuous invariant violation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--accepted-selection-check", action="store_true")
    args = parser.parse_args()
    result = summary(args.directory, args.accepted_selection_check)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return int(bool(result["violation_count"]))


if __name__ == "__main__":
    raise SystemExit(main())
