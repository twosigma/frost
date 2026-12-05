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

"""Check home and L1D schedule observations at the historical revision.

Spans count edge differences. Observed minima are evidence for the source
stage derivation, not latency parameters supplied to the performance model.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import heapq
import json
from pathlib import Path


def records(path: Path, source: str):
    """Yield ordered records with their channel name."""
    with gzip.open(path, "rt") if path.suffix == ".gz" else path.open() as stream:
        for line in stream:
            fields = line.split()
            yield int(fields[1]), source, fields


def summarize(directory: Path) -> dict:
    """Pair transaction identities and reject violations of source stage bounds."""
    spans = defaultdict(Counter)
    counts = Counter()
    violations = []
    witnesses = {}

    def check(condition, message):
        if not condition and len(violations) < 100:
            violations.append(message)

    def span(name, begin, end, minimum=0, exact=None):
        value = end - begin
        spans[name][value] += 1
        check(value >= minimum, f"{name}: {begin} -> {end}, minimum {minimum}")
        if exact is not None:
            check(value == exact, f"{name}: {begin} -> {end}, required {exact}")

    paths = {}
    for name in ("schedule_home", "schedule_l1d", "home_probe"):
        path = directory / (name + ".log")
        paths[name] = path if path.exists() else path.with_suffix(".log.gz")

    live, tags, rows, updates, puts, memory, filling = {}, {}, {}, {}, {}, {}, {}
    reads = {}

    def forward_install(r):
        if "G" in r and "Z" in r and not r.get("checked"):
            r["checked"] = True
            spans["primary_G_to_array_update"][r["Z"] - r["G"]] += 1
            counts["primary_G_before_array_update"] += r["G"] < r["Z"]
            if r["G"] < r["Z"]:
                witnesses.setdefault("forward_before_install", dict(r))

    events = heapq.merge(
        records(paths["schedule_home"], "home"),
        records(paths["home_probe"], "memory"),
        key=lambda record: record[0],
    )
    for cycle, source, f in events:
        kind = f[0]
        if source == "memory":
            if kind == "M":
                write, addr, ident = int(f[2]), int(f[3], 16), int(f[4])
                check(ident not in memory, f"memory ID reused at {cycle}")
                memory[ident] = (cycle, write, addr)
                if not write:
                    reads[addr] = {"M": cycle}
                    if addr in filling:
                        decision, tid, generation = filling.pop(addr)
                        span("fill_decision_to_memory", decision, cycle, 2)
                        reads[addr]["tid"] = tid
                        reads[addr]["generation"] = generation
            elif kind == "R":
                ident = int(f[2])
                check(ident in memory, f"unmatched memory response at {cycle}")
                if ident in memory:
                    begin, write, addr = memory.pop(ident)
                    span("memory_write" if write else "memory_read", begin, cycle)
                    if not write:
                        reads[addr]["R"] = cycle
            continue
        if kind == "D":
            tid = int(f[2])
            check(tid not in live, f"completion reused before U at {cycle}")
            predecessors = int(f[7], 16)
            live[tid] = {
                "D": cycle,
                "addr": int(f[3], 16),
                "op": int(f[4]),
                "before": {
                    (i, s["D"]) for i, s in live.items() if predecessors & (1 << i)
                },
            }
            counts["accepted_D"] += 1
            counts[f"source_{int(f[5])}"] += 1
            counts["ordered_D"] += bool(live[tid]["before"])
        elif kind == "W":
            tid = int(f[2])
            check(tid in live, f"work without D at {cycle}")
            if tid in live:
                s = live[tid]
                check(
                    not any(
                        i in live and live[i]["D"] == gen for i, gen in s["before"]
                    ),
                    f"work before predecessor U at {cycle}",
                )
                counts["work_order_checks"] += 1
                counts["ordered_work_checks"] += bool(s["before"])
                s["W"] = cycle
                if "first_W" not in s:
                    s["first_W"] = cycle
                    span(
                        "D_to_first_work_prefetch"
                        if s["op"] == 9
                        else "D_to_first_work_demand",
                        s["D"],
                        cycle,
                        3 if s["op"] == 9 else 2,
                    )
        elif kind == "T":
            tags[int(f[2])] = cycle
        elif kind == "L":
            token, tid = int(f[2]), int(f[3])
            check(token in tags, f"reply without tag request at {cycle}")
            if token in tags:
                span("tag_request_to_reply", tags.pop(token), cycle, exact=5)
            if token < 8 and tid in live:
                s = live[tid]
                s["L"], s["hit"] = cycle, int(f[6])
                span("work_to_decision", s["W"], cycle, 7)
                if "first_L" not in s:
                    s["first_L"] = cycle
                    span(
                        "D_to_first_decision_prefetch"
                        if s["op"] == 9
                        else "D_to_first_decision_demand",
                        s["D"],
                        cycle,
                        10 if s["op"] == 9 else 9,
                    )
                if int(f[7]):
                    filling[int(f[4], 16) & ~63] = (cycle, tid, s["D"])
        elif kind == "R":
            rows[int(f[2])] = cycle
        elif kind == "V":
            token = int(f[2])
            check(token in rows, f"row response without request at {cycle}")
            if token in rows:
                span("row_request_to_reply", rows.pop(token), cycle, exact=7)
        elif kind == "A":
            addr = int(f[3], 16) & ~63
            updates[int(f[2])] = (cycle, addr)
            if 8 <= int(f[2]) < 16 and addr in reads:
                reads[addr]["A"] = cycle
        elif kind == "Z":
            token = int(f[2])
            check(token in updates, f"update response without request at {cycle}")
            if token in updates:
                begin, addr = updates.pop(token)
                span("update_request_to_reply", begin, cycle, exact=3)
                if 8 <= token < 16 and addr in reads:
                    reads[addr]["Z"] = cycle
                    forward_install(reads[addr])
        elif kind == "F":
            addr = int(f[3], 16) & ~63
            if addr in reads and "R" in reads[addr]:
                r = reads[addr]
                r["F"] = cycle
                span("memory_response_to_forward", r["R"], cycle, 1)
                counts["forwarded_fills"] += 1
        elif kind in {"G", "C", "U"}:
            tid = int(f[2])
            check(tid in live, f"{kind} without live completion at {cycle}")
            if tid not in live:
                continue
            s = live[tid]
            s[kind] = cycle
            if kind == "G":
                span(f"D_to_G_op{s['op']}", s["D"], cycle)
                if "L" in s:
                    span(f"decision_to_G_op{s['op']}_hit{s['hit']}", s["L"], cycle)
                addr = s["addr"] & ~63
                r = reads.get(addr, {})
                if r.get("tid") == tid and r.get("generation") == s["D"] and "F" in r:
                    r["G"] = cycle
                    span("forward_to_primary_G", r["F"], cycle, 2)
                    span("memory_response_to_primary_G", r["R"], cycle, 3)
                    witnesses.setdefault(
                        "primary_forward",
                        {**r, "D": s["D"], "L": s["L"], "G": cycle, "addr": hex(addr)},
                    )
                    forward_install(r)
            elif kind == "C" and "G" in s:
                span(f"G_to_C_op{s['op']}", s["G"], cycle)
            elif kind == "U":
                check("C" in s, f"U without C at {cycle}")
                if "C" in s:
                    span("C_to_U", s["C"], cycle, exact=2)
                counts["completed_D_G_C_U"] += 1
                del live[tid]
        elif kind == "S":
            pins = int(f[3], 16)
            for tid, s in live.items():
                if "G" in s and s["op"] in (0, 1):
                    counts["pin_until_U_checks"] += 1
                    check(pins & (1 << tid), f"pin lost before U at {cycle}")
        elif kind == "B":
            ident = int(f[3])
            check(ident not in puts, f"Put ID reused at {cycle}")
            puts[ident] = (cycle, f[2])
        elif kind == "K":
            ident = int(f[3])
            check(ident in puts, f"WA without W at {cycle}")
            if ident in puts:
                begin, addr = puts.pop(ident)
                check(addr == f[2], f"WA address mismatch at {cycle}")
                span("home_W_to_WA", begin, cycle, 14)

    acquisitions, endpoints, installs, lookups = {}, {}, {}, {}
    lookup_start = None
    for cycle, _, f in records(paths["schedule_l1d"], "l1d"):
        kind = f[0]
        if kind == "S" and int(f[2]) == 1:
            lookup_start = (cycle, int(f[3]), f[4])
        elif kind == "L":
            op, addr = int(f[2]), f[3]
            lookups[op, addr] = (cycle, int(f[4]), int(f[5]))
            if op == 2:
                candidates = [a for a in acquisitions.values() if a["addr"] == addr]
                if len(candidates) == 1 and candidates[0]["lookup"] is not None:
                    a = candidates[0]
                    counts["grant_victim_comparisons"] += 1
                    if a["lookup"][2] != int(f[5]):
                        counts["grant_victim_changed"] += 1
                        witnesses.setdefault(
                            "late_victim",
                            {
                                "addr": addr,
                                "acquisition_lookup": a["lookup"],
                                "grant_lookup": (cycle, int(f[4]), int(f[5])),
                            },
                        )
        elif kind == "A":
            op, addr, ep = int(f[2]), f[3], int(f[4])
            acquisitions[ep] = {
                "A": cycle,
                "op": op,
                "addr": addr,
                "lookup": lookups.get((op, addr)),
            }
            if op == 0 and lookup_start is not None and lookup_start[1:] == (op, addr):
                # Lookup is visible one edge after the Idle selection.
                span("read_selection_to_A", lookup_start[0] - 1, cycle, 4)
        elif kind == "D" and int(f[2]) in acquisitions:
            a = acquisitions[int(f[2])]
            span("L1D_A_to_D", a["A"], cycle, 3)
        elif kind == "G":
            endpoints[int(f[2])] = cycle
        elif kind == "I":
            ep = int(f[2], 16).bit_length() - 1
            installs[ep] = cycle
            if ep in endpoints:
                span("L1D_G_to_grant_selection", endpoints[ep], cycle, 1)
        elif kind == "N":
            ep = int(f[2])
            if ep in installs:
                span("L1D_grant_selection_to_install", installs[ep], cycle, 6)
            installs[ep] = cycle
        elif kind == "C" and int(f[2]) in installs:
            span("L1D_install_to_C", installs[int(f[2])], cycle, 4)
        elif kind == "U":
            ep = int(f[2])
            if ep in installs:
                span("L1D_install_to_U", installs.pop(ep), cycle, 6)
            acquisitions.pop(ep, None)

    required = (
        "tag_request_to_reply",
        "row_request_to_reply",
        "update_request_to_reply",
        "D_to_first_decision_demand",
        "fill_decision_to_memory",
        "memory_response_to_primary_G",
        "home_W_to_WA",
        "read_selection_to_A",
    )
    for name in required:
        check(bool(spans[name]), f"vacuous observation: {name}")
    check(counts["grant_victim_changed"] > 0, "no late victim counterexample")
    check(counts["source_2"] == 0, "DMA handoff is outside this observer check")
    return {
        "passed": not violations,
        "violations": violations,
        "counts": dict(counts),
        "spans": {
            name: {
                "samples": sum(hist.values()),
                "min": min(hist) if hist else None,
                "max": max(hist) if hist else None,
                "histogram": dict(sorted(hist.items())),
            }
            for name, hist in sorted(spans.items())
        },
        "witnesses": witnesses,
        "logs_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths.values()
        },
        "notes": [
            "Records cover initialization and measured loops; minima are not fitted constants.",
            "End-of-run live requests are allowed; reused identities before release are rejected.",
            "The W masks are sampled at dispatch, not the previous selector edge; this does not validate round-robin choice.",
        ],
    }


def main() -> int:
    """Write a reproducible schedule summary and fail on an invariant violation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = summarize(args.directory)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
