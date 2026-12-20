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

"""Check independent historical, topology and measured path populations."""

import argparse
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from .manifest import digest, local
from .variants import require

PREFIX = "subsystem/frost_processor/cpu_and_memory_subsystem/"
COUNTS = (
    0,
    6,
    3,
    81,
    3,
    1,
    15,
    27,
    27,
    1,
    8,
    1,
    1,
    3,
    1,
    1,
    1,
    32,
    32,
    54,
    1,
    2,
    2,
    1,
    54,
    48,
    1,
    8,
    96,
    11,
    8,
    8,
    16,
    4,
    1,
    17,
    1,
    1,
    1,
    8,
    1,
    8,
    3,
    1,
)
FP = {16, 17, 18, 20, 21, 22, 23}
IF = {3, 11, 12, 14, 28}
CPU = IF | FP | {6, 10, 13, 25, 33, 34, 35, 36, 37, 38, 40, 41, 42, 43}
ALL = set(range(1, 44))
FAMILIES = {
    1: {9, 14, 15, 19, 24},
    2: CPU,
    3: ALL - {32},
    4: ALL,
    5: CPU | {32},
    6: FP,
    7: ALL,
}
CLOCK = "clock_from_mmcm"
LITERAL_DIGESTS = (
    "18b81c2e07540cd84d181f3a45eb8500e2ee47d14e3111e7c93aace1dab621a3",
    "7de21624d3d7bb60ead1f2adeaee25711e7c249a23e12ff87e098ffbf7f2b4dc",
)
EXPORT = "slack_ns requirement_ns logic_delay_ns net_delay_ns logic_levels routes high_fanout startpoint endpoint start_clock end_clock path_group".split()


def number(value):
    """Parse a complete finite native decimal without a rounding allowance."""
    require(
        re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", str(value)
        ),
        f"NUMBER {value}",
    )
    val = Decimal(str(value))
    require(-307 <= val.adjusted() <= 307, "numeric overflow")
    return val


def exact(expected, actual, label):
    """Reject missing, extra and duplicate keys, including same-count substitutions."""
    a, b = Counter(expected), Counter(actual)
    require(
        a and a == b and max(a.values()) == 1,
        f"{label} missing={list(a - b)[:5]} unexpected={list(b - a)[:5]}",
    )


def rows(path, n, *, empty=False):
    """Read strict, headerless TSV without Tcl list interpretation."""
    data = [tuple(line.split("\t")) for line in path.read_text().splitlines()]
    require(
        (data or empty) and all(len(r) == n and all(r) for r in data),
        f"invalid table {path}",
    )
    return data


@dataclass(frozen=True)
class Reference:
    """One immutable identity and its twelve original printed fields."""

    family: int
    line: int
    fields: tuple[str, ...]

    @property
    def key(self):
        """Include the physical terminal and the launch clock pin."""
        return (f"F{self.family:02}", self.line, *self.fields[7:9])

    def project(self, h):
        """Project a historical pin into a cut without assuming survival."""
        require(self.family in FAMILIES[h], self.key)
        source, sink = (p.removeprefix(PREFIX) for p in self.fields[7:9])
        if h == 1:
            source = "outside_cut" if self.family == 15 else "pc_q_reg[13]/C"
            return source, sink.removeprefix("cpu/hart/").removeprefix(
                "cpu_inst/if_stage_inst/"
            )

        def rewrite(pin):
            if h in (2, 5):
                return pin.removeprefix("cpu/hart/").removeprefix("cpu/")
            if h == 3:
                return pin.removeprefix("cpu/")
            if h == 6:
                return pin.removeprefix("cpu/hart/cpu_inst/gen_vector_unit.")
            return ("platform/" if h == 7 else "") + pin

        return rewrite(source), rewrite(sink)


def oracle(root):
    """Join the two externally frozen dictionaries, independently of the export."""
    launch, capture = [local(root, n + ".tsv") for n in ("launch", "capture")]
    for path, sha in zip((launch, capture), LITERAL_DIGESTS, strict=True):
        require(digest(path.read_bytes()) == sha, f"dictionary {path}")
    sources = dict(rows(launch, 2)[1:])
    exact((f"L{i:02}" for i in range(1, 19)), sources.keys(), "launches")
    refs = []
    for line, family, key, sink, margin, logic, net, levels, routes, fanout in rows(
        capture, 10
    )[1:]:
        fields = (
            margin,
            "3.103",
            logic,
            net,
            levels,
            routes,
            fanout,
            PREFIX + sources[key],
            PREFIX + sink,
            CLOCK,
            CLOCK,
            CLOCK,
        )
        refs.append(Reference(int(family[1:]), int(line), fields))
    census(refs)
    return refs


def census(refs):
    """Check accounting by family, pin, terminal and printed value."""
    require([r.line for r in refs] == list(range(2, 602)), "line order")
    require(
        Counter(r.family for r in refs) == dict(enumerate(COUNTS[1:], 1)),
        "family counts",
    )
    require(
        len({r.fields[7] for r in refs}) == 18
        and len({r.fields[8] for r in refs}) == 600,
        "physical population",
    )
    require(
        Counter(r.fields[8].split("/")[-1] for r in refs) == dict(D=400, CE=184, R=16),
        "terminal counts",
    )
    require(
        Counter(int(r.fields[4]) for r in refs)
        == {11: 83, 12: 223, 13: 278, 14: 1, 17: 8, 19: 7},
        "levels",
    )
    values = [number(r.fields[0]) for r in refs]
    low = [v for v in values if v < Decimal("-0.100")]
    require(
        (min(values), sum(values), len(low), sum(low))
        == (Decimal("-0.229"), Decimal("-43.710"), 166, Decimal("-26.050")),
        "printed population",
    )
    for h, (families, pins) in enumerate(
        ((5, 111), (26, 363), (42, 584), (43, 600), (27, 379), (7, 71), (43, 600)), 1
    ):
        selected = [r for r in refs if r.family in FAMILIES[h]]
        require(
            (len({r.family for r in selected}), len(selected)) == (families, pins),
            f"h{h}",
        )


def export(path):
    """Keep row order and all twelve fields exact, including printed precision."""
    data = rows(path, 12)
    require(list(data[0]) == EXPORT, "export heading")
    return data[1:]


def compare(refs, actual):
    """Report the first specific damaged identity, independently of totals."""
    for i, r in enumerate(refs):
        if len(actual) <= i or actual[i] != r.fields:
            if len(actual) <= i:
                code = "MISSING"
            elif actual[i][8] != r.fields[8]:
                code = (
                    "TERMINAL"
                    if actual[i][8].rsplit("/", 1)[0] == r.fields[8].rsplit("/", 1)[0]
                    else "MISSING"
                )
            elif actual[i][7] != r.fields[7]:
                code = "LAUNCH"
            else:
                code = "FIELD"
            raise ValueError(f"{code} {r.key}")
    require(len(actual) == len(refs), "EXTRA")


def historical_controls(refs, actual):
    """Require 2,400 isolated corruptions, family losses and a shared-sink reversal."""
    compare(refs, actual)
    launches = list(dict.fromkeys(r.fields[7] for r in refs))
    require(len(launches) == 18, "launch count")

    def reject(data, code, key):
        try:
            compare(refs, data)
        except ValueError as error:
            require(str(error) == f"{code} {key}", str(error))
        else:
            raise ValueError(f"undetected {code} {key}")
        compare(refs, actual)

    for i, r in enumerate(refs):
        fields = r.fields
        cell, term = fields[8].rsplit("/", 1)
        other = launches[(launches.index(fields[7]) + 1) % 18]
        reject(actual[:i] + actual[i + 1 :], "MISSING", r.key)
        for code, mutant in (
            ("MISSING", actual[(i + 1) % len(refs)]),
            ("LAUNCH", (*fields[:7], other, *fields[8:])),
            (
                "TERMINAL",
                (
                    *fields[:8],
                    cell + "/" + {"D": "CE", "CE": "R", "R": "D"}[term],
                    *fields[9:],
                ),
            ),
        ):
            reject(actual[:i] + [mutant] + actual[i + 1 :], code, r.key)
    for family in ALL:
        deleted = [r for r in refs if r.family == family]
        kept = [r.fields for r in refs if r.family != family]
        require(
            set(actual) - set(kept) == {r.fields for r in deleted}, "family omission"
        )
        reject(kept, "MISSING", deleted[0].key)
    shared = {r.family: r.fields[7] for r in refs if r.family in (4, 29)}
    swapped = [
        (*r.fields[:7], shared[33 - r.family], *r.fields[8:])
        if r.family in shared
        else r.fields
        for r in refs
    ]
    reject(swapped, "LAUNCH", next(r.key for r in refs if r.family in shared))
    return len(refs) * 4, len(ALL), 1


@dataclass(frozen=True)
class Route:
    """One reviewed, single-edge path alternative in a stage-specific map."""

    key: str
    source: str
    output: str
    via: tuple[str, ...]
    sink: str
    launch: str
    capture: str
    group: str
    analysis: str
    edge: str
    requirement: str

    def validate(self, actual):
        """Validate raw start, propagating pin, order, terminal and scope."""
        require(
            (self.source, self.output) == (actual.source, actual.output),
            f"WRONG_LAUNCH {self.key} {self.source}/{self.output} {actual.source}/{actual.output}",
        )
        require(
            self.via == actual.via,
            f"WRONG_ORDERED_ARC {self.key} {self.via} {actual.via}",
        )
        require(
            abs(number(self.requirement) - number(actual.requirement))
            <= Decimal("0.0006"),
            f"REQUIREMENT {self.key}",
        )
        require(
            self == replace(actual, requirement=self.requirement), f"ROUTE {self.key}"
        )


def violations(expected, observed, exceptions=()):
    """Collect missing restricted routes even in the presence of an applied cut."""
    errors = [f"UNAPPROVED_SETUP_EXCEPTION {key}" for key in exceptions]
    seen = set()
    for path in observed:
        if path.key in seen or path.key not in expected:
            errors.append(f"EXTRA {path.key}")
            continue
        seen.add(path.key)
        try:
            expected[path.key].validate(path)
        except ValueError as error:
            errors.append(str(error))
    for key in expected.keys() - seen:
        errors.append(f"MISSING_RESTRICTED_{expected[key].analysis.upper()} {key}")
    return errors


def consumers(edges, required):
    """Trace real use after the first load in both directions."""
    forward = defaultdict(set)
    reverse = defaultdict(set)
    for a, b in edges:
        forward[a].add(b)
        reverse[b].add(a)

    def reachable(graph, start):
        seen = set()
        todo = [start]
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(graph[node] - seen)
        return seen

    require(required, "no functional uses")
    for pin, output, sink in required:
        downstream = reachable(forward, output)
        upstream = reachable(reverse, sink)
        require(
            sink in downstream
            and output in upstream
            and pin in upstream
            and output in reachable(forward, pin),
            f"DEAD_CONSUMER {pin} {output} {sink}",
        )


def main():
    """Audit an external twelve-column export with optional mutation replay."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dictionary", type=Path)
    parser.add_argument("export", type=Path)
    parser.add_argument("--controls", action="store_true")
    args = parser.parse_args()
    refs = oracle(args.dictionary.resolve())
    data = export(args.export)
    compare(refs, data)
    if args.controls:
        print("rejected", *historical_controls(refs, data))
    print("verified", len(refs), "pins in", len(ALL), "families")


def read_routes(path):
    """Read only literal single-arc role keys, with distinct min and max rows."""
    data = {}
    for key, start, out, via, end, a, b, group, kind, edge, req in rows(path, 11):
        points = tuple(via.split(",")) if via != "-" else ()
        require(
            key not in data
            and kind in ("max", "min")
            and edge in ("rise-rise", "rise-fall", "fall-rise", "fall-fall"),
            key,
        )
        require(
            start.rsplit("/", 1)[0] == out.rsplit("/", 1)[0]
            and start != out
            and all(
                v and v != "-" and "*" not in v and "?" not in v
                for v in (start, out, end, *points)
            ),
            key,
        )
        require(number(req) > 0 or kind == "min", key)
        data[key] = Route(key, start, out, points, end, a, b, group, kind, edge, req)
    return data


def review_map(root, refs, case, stage):
    """Bind every old line, including modeled and destination-only credit, to live roles."""
    h = case["shape"]["h"]
    expected = {r.line: r for r in refs if r.family in FAMILIES[h]}
    history = rows(root / "history.tsv", 10)
    exact(expected.keys(), (int(row[1]) for row in history), "HISTORY")
    paths = read_routes(root / "roles.tsv")
    uses = rows(root / "uses.tsv", 4)
    exact(uses, uses, "uses")
    used = {p for p, _, _, _ in uses}
    objects = rows(root / "objects.tsv", 3)
    exact(objects, objects, "resolver")
    pins = rows(root / "pins.tsv", 6)
    exact(((r[1], r[4]) for r in pins), ((r[1], r[4]) for r in pins), "pin map")
    terminals = {p for _, role, _, _, p, _ in pins if role == "D"}
    starts = {p for _, role, _, _, p, _ in pins if role == "S"}
    names = {n for _, _, n in objects}
    for d, out, branch, sink in uses:
        require(
            {d, out, branch, sink} <= names
            and d in terminals
            and sink in terminals
            and out.rsplit("/", 1)[0] == d.rsplit("/", 1)[0]
            and d != out
            and sink != d,
            f"DEAD_CONSUMER {d} {branch} {sink}",
        )
    domains = {(r[1], r[4]): r[2] for r in pins}
    pairs = {
        (p.source, p.output, p.via, p.sink, p.launch, p.capture, p.group, p.analysis)
        for p in paths.values()
    }
    require(len(pairs) == len(paths), "duplicate physical role")
    reviews = {}
    for owner, phase, role, logical, update, request, proof, witness, decision in rows(
        root / "review.tsv", 9
    ):
        require(
            owner == case["id"]
            and phase == stage
            and role not in reviews
            and decision == "accepted",
            f"review {role}",
        )
        require(
            "-" not in (logical, update, request, proof, witness),
            f"unproved role {role}",
        )
        reviews[role] = (proof, witness)
    exact(paths.keys(), reviews.keys(), "reviewed roles")
    for p in paths.values():
        require(
            p.source in starts
            and p.sink in terminals
            and {p.source, p.output, p.sink, *p.via} <= names,
            f"RESOLVER {p.key}",
        )
        require(
            (p.launch, p.capture) == (domains["S", p.source], domains["D", p.sink]),
            f"DOMAIN {p.key}",
        )
        if p.launch == p.capture or {p.launch, p.capture} == {"sys", "prog"}:
            require(
                (
                    p.source,
                    p.output,
                    p.via,
                    p.sink,
                    p.launch,
                    p.capture,
                    p.group,
                    "min" if p.analysis == "max" else "max",
                )
                in pairs,
                f"missing companion {p.key}",
            )
    for (
        family,
        line,
        launch,
        sink,
        claim,
        keys,
        proof,
        witness,
        owner,
        phase,
    ) in history:
        r = expected[int(line)]
        require((family, int(line), launch, sink) == r.key, f"HISTORICAL_KEY {r.key}")
        require(phase == stage and owner == case["id"], f"stale {line}")
        require(proof != "-" and witness != "-", f"unproved {line}")
        src, dst = r.project(h)
        require(
            claim in ("same", "successor", "merged", "outside_cut", "eliminated"), line
        )
        require(
            (claim == "outside_cut") == (src == "outside_cut"), f"launch credit {line}"
        )
        keys = keys.split(",")
        exact(keys, keys, line)
        require(
            all(reviews.get(k) == (proof, witness) for k in keys),
            f"unreviewed history {line}",
        )
        live = [paths[k] for k in keys]
        require(
            all(p.analysis == "max" and p.sink in used for p in live),
            f"DEAD_CONSUMER {line}",
        )
        if claim == "same":
            require(
                all(p.source == src and p.sink == dst for p in live),
                f"WRONG_LAUNCH {line}",
            )
        if claim == "outside_cut":
            require(
                all(p.sink == dst and "span_btb" not in p.source for p in live), line
            )
        if claim == "eliminated":
            require(
                case["shape"]["strict"]
                or case["shape"]["misses"] != 8
                or case["shape"]["cached_tier"] == 0,
                "unexercised production role",
            )
        for path in live:
            if path.sink.rsplit("/", 1)[-1] != dst.rsplit("/", 1)[-1]:
                require(
                    claim in ("successor", "merged", "eliminated")
                    and path.via
                    and any(
                        p.sink == path.sink and p.source != path.source
                        for p in paths.values()
                    ),
                    f"missing data/control {line}",
                )
    represented = {p.sink for p in paths.values() if p.analysis == "max"}
    require(used <= represented, "unmapped consumer")
    return paths


def checked_paths(root):
    """Check membership and the raw timing report bound to each returned path."""
    expected = read_routes(root / "roles.tsv")
    measured = {}
    files = set()
    for key, start, out, via, sink, a, b, group, kind, edge, req, value, report in rows(
        root / "paths.tsv", 13
    ):
        require(key in expected and key not in measured and report not in files, key)
        files.add(report)
        p = Route(
            key,
            start,
            out,
            tuple(via.split(",")) if via != "-" else (),
            sink,
            a,
            b,
            group,
            kind,
            edge,
            req,
        )
        expected[key].validate(p)
        detail = local(root, report).read_text()
        require(
            len(re.findall(r"(?m)^\s*Source:", detail)) == 1
            and "unconstrained" not in detail.lower(),
            key,
        )
        fields = [line.split()[-1] for line in detail.splitlines() if line.split()]
        index = -1
        for point in (start, out, *p.via, p.sink):
            require(point in fields[index + 1 :], f"WRONG_ORDERED_ARC {key} {point}")
            index = fields.index(point, index + 1)
        measured[key] = number(value)
    exact(expected.keys(), measured.keys(), "paths")
    exact(rows(root / "uses.tsv", 4), rows(root / "consumers.tsv", 4), "DEAD_CONSUMER")
    return measured


def connected(root, records, roles):
    """Bind copy membership to the approved pin map and independent path export."""
    owners = {
        (role, name): (block, clk, kind, logical)
        for block, role, clk, kind, name, logical in rows(root / "pins.tsv", 6)
    }
    blocks = dict(rows(root / "blocks.tsv", 2))
    expected = {
        (p.source, p.sink, p.launch, p.capture, p.analysis) for p in roles.values()
    }
    actual = []
    copies = []
    for scope, block, target, a, b, src, dst, pin, logical, kind, val, start in records:
        if scope != "copy":
            continue
        launch, la, skind, _ = owners["S", start]
        capture, cb, dkind, bit = owners["D", pin]
        require(
            (block, target, a, b, src, dst, logical)
            == (launch, capture, la, cb, blocks[launch], blocks[capture], bit),
            f"copy owner {start} {pin}",
        )
        if skind == dkind == "P":
            actual.append((start, pin, a, b, kind))
        copies.append((block + "." + kind, start, pin, number(val), a, b))
    exact(expected, actual, "connected copies")
    detail = rows(root / "by_source.tsv", 10)
    exact(
        copies,
        (
            (group, start, pin, number(value), a, b)
            for group, start, pin, value, a, b, *_ in detail[1:]
        ),
        "copy report",
    )


def populations(records):
    """Reconcile physical copy, block, clock pair and global minima before ranking."""
    copy = defaultdict(list)
    banks = {}
    pairs = {}
    whole = {}
    seen = set()
    crossings = defaultdict(dict)
    measured = {}
    winners = []
    for scope, block, target, a, b, src, dst, pin, logical, kind, val, start in records:
        key = (scope, block, pin, a, b, kind, start if scope == "copy" else "-")
        require(key not in seen and kind in ("min", "max"), f"duplicate {key}")
        seen.add(key)
        value = number(val)
        k = (block, target, a, b, pin, logical, kind)
        identity = (start, target, a, b, dst, pin, logical, kind)
        if scope == "copy":
            require(identity not in measured, f"duplicate copy {identity}")
            measured[identity] = (block, value)
            copy[k].append(value)
            continue
        winners.append((identity, block, value, scope))
        if scope == "bank":
            banks[k] = value
            if (
                block != target
                and src == dst == "DUT"
                and kind == "max"
                and (a == b or {a, b} == {"sys", "prog"})
            ):
                crossings[block][pin] = min(value, crossings[block].get(pin, value))
        elif scope == "pair":
            pairs[k[1:]] = value
        else:
            require(scope == "global" and (pin, kind) not in whole, scope)
            whole[pin, kind] = value
    for identity, block, value, scope in winners:
        require(
            identity in measured
            and value == measured[identity][1]
            and (scope != "bank" or block == measured[identity][0]),
            f"WRONG_LAUNCH {scope} {identity}",
        )
    require(whole and {k: min(v) for k, v in copy.items()} == banks, "bank census")
    group = defaultdict(list)
    raw = defaultdict(list)
    for k, value in banks.items():
        group[k[1:]].append(value)
        raw[k[4], k[6]].append(value)
    require(
        {k: min(v) for k, v in group.items()} == pairs
        and {k: min(v) for k, v in raw.items()} == whole,
        "pair census",
    )
    return whole, {
        k: sorted(v.items(), key=lambda x: (x[1], x[0]))[:10]
        for k, v in crossings.items()
    }


def bins(values):
    """Keep every physical endpoint strictly below each named bound."""
    return {
        limit: {pin for pin, v in values.items() if v < Decimal(limit)}
        for limit in ("0", ".150", ".400", ".700", "1.000")
    }


def live_controls(expected):
    """Exercise each approved key in isolation while retaining the other evidence."""
    require(expected, "empty role map")
    trials = Counter()
    for key, path in expected.items():
        frozen = {key: path}
        require(not violations(frozen, [path]), key)
        changes = [
            ([], f"MISSING_RESTRICTED_{path.analysis.upper()}"),
            ([path, path], "EXTRA"),
            ([replace(path, launch="wrong_domain")], "ROUTE"),
            ([replace(path, output="wrong_output")], "WRONG_LAUNCH"),
        ]
        if path.via:
            changes.append(([replace(path, via=path.via[1:])], "WRONG_ORDERED_ARC"))
        for fault, code in changes:
            result = violations(frozen, fault)
            require(
                len(result) == 1 and result[0].startswith(f"{code} {key}"),
                f"inconclusive {key} {code}",
            )
            trials[code] += 1
        require(not violations(frozen, [path]), f"restore {key}")
    return trials


if __name__ == "__main__":
    main()
