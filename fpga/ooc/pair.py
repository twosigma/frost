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

"""Bind independent discovery maps, seal original exits and compare reopened views."""

import argparse
import re
import shutil
from dataclasses import asdict
from pathlib import Path

from . import manifest as mf
from . import policy
from . import population as pop
from .variants import Case, comparisons, matrix, require

REPORTS = (
    "timing",
    "coverage",
    "clocks",
    "io_delays",
    "interaction.setup",
    "interaction.hold",
    "exceptions",
    "ignored",
    "exception_coverage",
    "util",
    "hierarchy",
    "controls",
    "fanout",
    "drc",
    "methodology",
    "min",
    "max",
)
TABLES = ("summary", "clocks", "io_pins", "cells", "primitive_pins")
MAPS = (
    "history",
    "objects",
    "routes",
    "roles",
    "blocks",
    "pins",
    "uses",
    "geometry",
    "issue",
    "absence",
    "review",
)
EXITS = ("plan", "launcher", "tool", "extraction")
STAGES = ("synth", "mapped")
PROOFS = (
    "source",
    "frontend",
    "functional",
    "cycles",
    "formal",
    "four_state",
    "mutation",
    "calibration",
    "constraints",
    "storage",
    "exceptions",
    "warnings",
    "cdc",
    "drc",
    "methodology",
    "effective_options",
)


def check_exits(root, action):
    """Require the original statuses even when a success marker survived."""
    record = mf.read_json(mf.local(root, "exits.json"))
    pop.exact(EXITS, record.keys(), "exit records")
    for k, v in record.items():
        require(type(v) is int and v == 0, f"nonzero exit {k}={v}")
    for marker, expected in (("DISCOVERED", "discover"), ("COMPLETE", "verify")):
        require(
            (root / marker).is_file() == (expected == action),
            f"stale or missing {marker}",
        )
    return record


def nonempty(root, files):
    """Check required artifact names and reject empty or linked substitutes."""
    for name in files:
        require(mf.local(root, name).stat().st_size > 0, name)


def stable(root, h):
    """Compare only deterministic stage data, excluding timestamps and run paths."""
    tables = TABLES + (("constraints", "skew_groups") if h == 7 else ())
    names = [t + ".tsv" for t in tables]
    nonempty(root, names)
    return {
        name: mf.digest(mf.lines(sorted((root / name).read_text().splitlines())))
        for name in names
    }


def check_stage(root, case, verify):
    """Reconcile each stage separately and materialize physical distributions."""
    h = case["shape"]["h"]
    nonempty(
        root,
        ["effective.xdc"]
        + [
            x + ".rpt"
            for x in REPORTS + (("cdc", "skew", "skew.normalized") if h == 7 else ())
        ],
    )
    summary = dict(pop.rows(root / "summary.tsv", 2))
    require(len(pop.rows(root / "summary.tsv", 2)) == 12, "summary fields")
    clean = policy.summary(summary)
    ports = pop.rows(root / "io_pins.tsv", 6)
    expected = {
        name: (direction, clk, edge)
        for direction, name, clk, edge in (r.split() for r in case["plan"]["ports"])
    }
    require({p.split("[")[0] for p, *_ in ports} == expected.keys(), "port census")
    pop.exact((r[4] for r in ports), (r[4] for r in ports), "sampler pins")
    for p, d, clk, edge, pin, cell in ports:
        require(
            expected[p.split("[")[0]] == (d, clk, edge)
            and pin == cell + ("/D" if d == "input" else "/Q"),
            "port clock",
        )
    require(
        [len({r[0] for r in ports if r[1] == d}) for d in ("input", "output")]
        == case["plan"]["counts"][2:],
        "packed width",
    )
    if verify:
        measured = pop.checked_paths(root)
        watches = watch_values(root)
        clean = clean and min(measured.values()) >= 0 and min(watches.values()) >= 0
        roles = pop.read_routes(root / "roles.tsv")
        trials = pop.live_controls(roles)
        (root / "mutations.json").write_bytes(mf.canonical(trials))
        records = pop.rows(root / "population.tsv", 12)
        pop.connected(root, records, roles)
        whole, crossings = pop.populations(records)
        policy.reconcile(summary, whole)
        require(crossings, "missing inter-block coverage")
        with (root / "crossings.tsv").open("x") as f:
            for block, items in sorted(crossings.items()):
                for name, value in items:
                    print(block, name, value, sep="\t", file=f)
        with (root / "groups.tsv").open("x") as f:
            for kind in ("max", "min"):
                values = {pin: v for (pin, k), v in whole.items() if k == kind}
                for limit, members in pop.bins(values).items():
                    for pin in sorted(members):
                        print(kind, limit, pin, values[pin], sep="\t", file=f)
        for name in MAPS + (("cache_history",) if h in (3, 4, 7) else ()):
            require(
                (root / (name + ".tsv")).read_bytes()
                == (root.parent / "maps" / root.name / (name + ".tsv")).read_bytes(),
                f"changed map {name}",
            )
        nonempty(
            root,
            (
                "by_source.tsv",
                "watches.tsv",
                "inventory.tsv",
                "resources.tsv",
                "checks.tsv",
            ),
        )
        for key, expected_value, actual in pop.rows(root / "checks.tsv", 3):
            require(expected_value == actual, f"check {key}")
    return dict(clean=clean, stable=stable(root, h), summary=summary)


def seal(root, approved):
    """Seal a discovery or verification, keeping negative timing results diagnostic."""
    case, manifest = mf.inventory(root, approved)
    action = manifest["action"]
    verify = action == "verify"
    exits = check_exits(root, action)
    nonempty(
        root,
        (
            "version.txt",
            "console.txt",
            "command.txt",
            "usage.txt",
            "mapped.dcp",
            "synth.dcp",
        ),
    )
    require("SW Build 6299465" in (root / "version.txt").read_text(), "vendor version")
    require(
        not re.search(
            r"(?mi)^\s*(CRITICAL WARNING|ERROR):", (root / "console.txt").read_text()
        ),
        "tool diagnostics",
    )
    stages = {}
    for stage in STAGES:
        stages[stage] = check_stage(root / stage, case, verify)
        if verify:
            require(
                stages[stage]["stable"]
                == manifest["discovery"]["stages"][stage]["stable"],
                f"reopen mismatch {stage}",
            )
    if not verify:
        if case["shape"]["h"] == 7:
            pop.exact(
                (
                    (name, str(root / name), sha)
                    for name, sha in case["plan"]["image_hashes"].items()
                ),
                pop.rows(root / "memory.tsv", 3),
                "opened images",
            )
        require(
            check_stage(root / "reopened", case, False)["stable"]
            == stages["mapped"]["stable"],
            "mapped reopen",
        )
    outputs = [
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and str(p.relative_to(root)) not in manifest["files"]
    ]
    require("receipts.json" not in outputs, "already sealed")
    if verify:
        verify_proofs(root, case)
    receipt = dict(
        format=2,
        action=action,
        case=case["id"],
        approval=approved,
        map_id=manifest["map_id"],
        exits=exits,
        stages=stages,
        outputs=mf.hashes(root, outputs),
    )
    mf.validate_schema("receipt", receipt)
    data = mf.canonical(receipt)
    with (root / "receipts.json").open("xb") as f:
        f.write(data)
    print(root, mf.digest(data))


def sealed(root, sha, action):
    """Revalidate all staged and generated hashes against a separately pinned receipt."""
    require(
        mf.digest(mf.local(root, "receipts.json").read_bytes()) == sha, "receipt digest"
    )
    receipt = mf.read_json(root / "receipts.json")
    mf.validate_schema("receipt", receipt)
    case, manifest = mf.inventory(root, receipt["approval"])
    require(
        receipt["format"] == 2
        and receipt["case"] == case["id"]
        and action == receipt["action"] == manifest["action"],
        "receipt binding",
    )
    require(
        check_exits(root, action) == receipt["exits"]
        and receipt["map_id"] == manifest["map_id"],
        "exit binding",
    )
    require(mf.hashes(root, receipt["outputs"]) == receipt["outputs"], "stale outputs")
    actual = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    require(
        actual
        == manifest["files"].keys() | receipt["outputs"].keys() | {"receipts.json"},
        "unsealed artifact",
    )
    return case, manifest, receipt


def bind(args, root):
    """Prepare an independent, verification-only directory with both original DCPs."""
    source = args.discovery.resolve()
    case, manifest, receipt = sealed(source, args.approved, "discover")
    h = case["shape"]["h"]
    require(h in pop.FAMILIES, f"h{h} is discovery only: it has no path families")
    refs = pop.oracle(args.dictionary.resolve())
    pop.compare(refs, pop.export(args.archive))
    out = mf.fresh(args.out, root)
    paths = []
    for stage in STAGES:
        approved = (args.map / stage).resolve()
        pop.review_map(approved, refs, case, stage)
        required = set(MAPS)
        if case["shape"]["h"] in (3, 4, 7):
            required.add("cache_history")
        pop.exact(
            required, (p.stem for p in approved.glob("*.tsv")), f"{stage} map files"
        )
        for name in required:
            path = mf.local(approved, name + ".tsv")
            target = out / "maps" / stage / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            paths.append(str(target.relative_to(out)))
        shutil.copyfile(source / (stage + ".dcp"), out / (stage + ".dcp"))
    current = mf.normalized_case(case, source)
    for name in manifest["files"]:
        if name in ("action", "variant.json", *mf.projections(current, "verify")):
            continue
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, path)
    print(
        out,
        mf.freeze(
            out,
            case,
            "verify",
            paths,
            dict(receipt=args.approved, stages=receipt["stages"]),
        ),
    )


def watch_values(stage):
    """Preserve every physical endpoint in each named watch."""
    data = pop.rows(stage / "watches.tsv", 10)
    result = {}
    totals = {}
    inventory = pop.rows(stage / "inventory.tsv", 5)
    for group, n, matched, timed, sync in inventory[1:]:
        require(
            group not in totals
            and int(n) > 0
            and n == matched == timed
            and sync in ("0", n),
            f"coverage {group}",
        )
        totals[group] = int(n)
    observed = {}
    for index, (key, start, sink, value, a, b, *_) in enumerate(data[1:], 1):
        name = (key, a, b, sink)
        observed[key] = observed.get(key, 0) + 1
        require(key.endswith((".max", ".min")), key)
        report = mf.local(stage, f"probes/{index:09}.rpt").read_text()
        require(
            len(re.findall(r"(?m)^\s*Source:", report)) == 1
            and "unconstrained" not in report.lower()
            and start in report
            and sink in report,
            f"unbound watch {name}",
        )
        require(name not in result, f"duplicate watch {name}")
        result[name] = pop.number(value)
    require(result and observed == totals, "watch populations")
    return result


def compared(left, right, allowed):
    """Report exact semantic differences before comparing any metrics."""

    def flatten(item, prefix=""):
        if isinstance(item, dict) and item:
            return {
                k: v
                for name, value in item.items()
                for k, v in flatten(value, prefix + "/" + name).items()
            }
        return {prefix: item}

    a, b = map(flatten, (left, right))
    differences = {k for k in a.keys() | b.keys() if a.get(k, ...) != b.get(k, ...)}
    require(
        left["shape"]["div"] == right["shape"]["div"]
        and left["top"] == right["top"]
        and left["build"] == right["build"]
        and left["harness"] == right["harness"],
        "incomparable cases",
    )
    for axis in (
        "split",
        "dual",
        "por",
        "width",
        "beat",
        "misses",
        "trap",
        "strict",
        "ddr",
    ):
        require(left["shape"][axis] == right["shape"][axis], axis)
    if left["top"] == "h7_bus":
        a, b = left["plan"], right["plan"]
        require(a["elf"] == b["elf"], "different program")
        exception = set()
        if left["effective"]["sideband"] != right["effective"]["sideband"]:
            exception = {"sw_imem_even_sideband.mem", "sw_imem_odd_sideband.mem"}
        for name, value in a["image_hashes"].items():
            require(
                name in exception or b["image_hashes"][name] == value,
                f"different image {name}",
            )
    require(
        differences == set(allowed) and len(allowed) == len(differences),
        f"unapproved changes {differences ^ set(allowed)}",
    )


def verify_proofs(root, case):
    """Bind separate functional, review and rejection receipts to the exact case."""
    records = mf.read_json(mf.local(root, "evidence.json"))
    pop.exact(PROOFS, records.keys(), "evidence")
    for key, entry in records.items():
        data = mf.local(root, entry["path"])
        require(mf.digest(data.read_bytes()) == entry["sha256"], key)
        result = mf.read_json(data)
        if key == "mutation":
            check_controls(result["trials"])
        require(
            result["case"] == case["id"]
            and result["result"] == "pass"
            and result["check"] == key
            and isinstance(result["witnesses"], list)
            and result["witnesses"]
            and all(isinstance(w, str) and w.strip() for w in result["witnesses"]),
            key,
        )


def check_controls(trials):
    """Require a single isolated change with intact competitors and exact replay."""
    required = {
        "dead_branch": {"DEAD_CONSUMER"},
        "lost_load": {"DEAD_CONSUMER"},
        "setup_cut": {"UNAPPROVED_SETUP_EXCEPTION", "MISSING_RESTRICTED_MAX"},
        "other_launch": {"WRONG_LAUNCH"},
        "removed_launch": {"WRONG_LAUNCH"},
        "other_arc": {"WRONG_ORDERED_ARC"},
        "ignored_option": {"EFFECTIVE_OWNER_MISMATCH"},
    }
    pop.exact(required.keys(), trials.keys(), "instrument controls")
    for name, expected in required.items():
        trial = trials[name]
        original, mutant, replay = (
            trial[k] for k in ("baseline", "mutant", "restored")
        )
        require(
            original == replay
            and original["exit"] == 0
            and original["diagnostics"] == []
            and mutant["exit"] == 1,
            name,
        )
        require(
            trial["key"]
            and len(trial["changes"]) == 1
            and original["preserved"]
            and original["preserved"] == mutant["preserved"],
            f"lost competing evidence {name}",
        )
        require(
            original["digest"] != mutant["digest"]
            and all(
                re.fullmatch("[a-f0-9]{64}", row["digest"])
                for row in (original, mutant)
            ),
            name,
        )
        pop.exact(expected, mutant["diagnostics"], f"rejection {name}")


def align_watches(before, after, relations):
    """Match continuing alternatives, permitting only reviewed physical changes."""
    aligned = {key: before[key] for key in after.keys() & before.keys()}
    covered = set(aligned)
    seen = set()
    for record in relations:
        key = tuple(record["candidate"])
        prior = [tuple(k) for k in record["predecessors"]]
        require(
            key in after
            and key not in seen
            and len(prior) == len(set(prior))
            and re.fullmatch("[a-f0-9]{64}", record["proof"]),
            f"unreviewed successor {key}",
        )
        seen.add(key)
        if key in before:
            require(key in prior and len(prior) > 1, f"masked survivor {key}")
        for old in prior:
            require(
                old in before
                and old[1:3] == key[1:3]
                and old[0].split(".")[-1] == key[0].split(".")[-1],
                f"incompatible predecessor {old}",
            )
        # Preserve the tightest applicable parent when copies merge.
        # A genuinely new alternative still owes its full absolute floor.
        aligned[key] = max((before[old] for old in prior), default=pop.number(0))
        covered.update(prior)
    pop.exact(before.keys(), covered, "lost physical alternatives")
    pop.exact(after.keys(), aligned.keys(), "unmapped physical alternatives")
    return aligned


def compare_pair(sides, budget, changes, allowed, successors):
    """Screen both stages against immediate and frozen matched parents."""
    left, ref, trial = sides
    for base, diff in zip((left, ref), allowed, strict=True):
        compared(base[1], trial[1], diff)
    for root, case, _ in sides:
        verify_proofs(root, case)
    for stage in STAGES:
        for _, case, receipt in sides:
            require(receipt["stages"][stage]["clean"], f"diagnostic {case['id']}")
        for base in (left, ref):
            require(
                pop.number(trial[2]["stages"][stage]["summary"][policy.SUMMARY[0]])
                >= pop.number(base[2]["stages"][stage]["summary"][policy.SUMMARY[0]]),
                "overall regression",
            )
        watches = [watch_values(s[0] / stage) for s in sides]
        require(successors.keys() <= set(STAGES), "unknown stage")
        relations = successors.get(stage, {})
        require(relations.keys() <= {"parent", "reference"}, "unknown reference")
        for i, side in enumerate(("parent", "reference")):
            watches[i] = align_watches(watches[i], watches[2], relations.get(side, []))
        for prefix in changes:
            require(
                any(
                    k[0].startswith(prefix + ".") or k[0] == prefix for k in watches[2]
                ),
                f"unknown watch {prefix}",
            )
        for key, v in watches[2].items():
            group = key[0]
            floor = (
                max(policy.minimum(group, w[key], changes) for w in watches[:2])
                if group.endswith(".max")
                else 0
            )
            if (
                group.endswith(".max")
                and trial[1]["shape"]["h"] == 4
                and group.split(".")[0]
                in {
                    "phaseReady",
                    "ready",
                    "flags",
                    "look",
                    "lookup",
                    "nru",
                    "control",
                    "H137",
                    "H75",
                }
            ):
                floor = max(floor, watches[0][key], watches[1][key])
            require(v >= floor, f"timing {key} {v} < {floor}")
        resources = []
        for side in sides:
            table = {}
            for scope, *values in pop.rows(
                side[0] / stage / "resources.tsv", len(policy.RESOURCES) + 1
            ):
                require(scope not in table, scope)
                table[scope] = dict(
                    zip(policy.RESOURCES, map(pop.number, values), strict=True)
                )
            require("whole" in table and "glue" in table, "resource scope")
            resources.append(table)
        for before in resources[:2]:
            pop.exact(before.keys(), resources[2].keys(), "resource scopes")
            for scope in before:
                policy.resources(
                    before[scope], resources[2][scope], budget, whole=scope == "whole"
                )


def price(sides, stage):
    """Use the unrecovered port, original pricing parent and actual recovered side."""
    port, base, trial = sides
    require(
        base[1]["role"] == "branch" and base[1]["shape"]["probe"] is None,
        "pricing reference",
    )

    def lut(side):
        rows = pop.rows(side[0] / stage / "resources.tsv", len(policy.RESOURCES) + 1)
        values = [pop.number(r[1]) for r in rows if r[0] == "whole"]
        require(len(values) == 1, "pricing totals")
        return values[0]

    b, u, x = map(lut, (base, port, trial))
    policy.recovery(b, u, x)
    return dict(port=u - b, recovered=x - b, saved=u - x)


def edge_key(name, parent, candidate):
    """Keep all feature requests in both sides of the comparison key."""
    return name, Case(**parent), Case(**candidate)


def schedule(planned, full):
    """Check the proposed multiset before dispatch or reading any measured side."""
    index = {}
    actual = []
    identifiers = set()
    for entry in planned:
        key = edge_key(entry["comparison"], entry["parent_shape"], entry["shape"])
        require(
            key not in index and entry["id"] not in identifiers,
            f"duplicate schedule entry {key}",
        )
        identifiers.add(entry["id"])
        index[key] = entry["id"]
        actual.append(key[2].div)
    require(index and actual == sorted(actual, reverse=True), "rate order")
    required = {}
    if full:
        for shape in matrix():
            for row in comparisons(shape):
                key = edge_key(row["comparison"], row["parent_shape"], row["shape"])
                required[key] = (row["parent"], row["candidate"])
        require(
            required.keys() <= index.keys(), "missing integration or control comparison"
        )
    # Extra comparisons (e.g. a hierarchy experiment) require their own
    # independently specified schedule and both rates.
    for name in {key[0] for key in index}:
        shapes = {candidate for label, _, candidate in index if label == name}
        require({s.div for s in shapes} == {1, 2}, f"missing rate {name}")
        if not full:
            require(set(matrix()) <= shapes, f"missing base shapes {name}")
    return required


def main():
    """Validate an independently approved comparison multiset before ranking."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schedule", type=Path)
    parser.add_argument(
        "results",
        type=Path,
        nargs="?",
        help="omit to check the schedule before dispatch",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="also require the full integration and control graph",
    )
    args = parser.parse_args()
    planned = mf.read_json(args.schedule)
    required = schedule(planned, args.full)
    if args.results is None:
        print("Planned comparisons", len(planned))
        return
    results = mf.read_json(args.results)
    pop.exact((r["id"] for r in planned), (r["id"] for r in results), "comparison IDs")
    index = {entry["id"]: entry for entry in results}
    revisions = {}
    prices = {}
    for record in planned:
        sides = []
        for side in ("parent", "reference", "candidate"):
            entry = index[record["id"]][side]
            root = Path(entry["root"]).resolve()
            case, _, receipt = sealed(root, entry["sha256"], "verify")
            require(
                case["id"] == record[side]
                and case["comparison"] == record["comparison"],
                "unplanned case",
            )
            sides.append((root, case, receipt))
        name = record["comparison"]
        key = edge_key(name, record["parent_shape"], record["shape"])
        left, trial = sides[0][1], sides[-1][1]
        require(
            (left["side"], trial["side"]) == ("parent", "candidate")
            and asdict(key[1]) == left["shape"]
            and asdict(key[2]) == trial["shape"],
            "planned sides",
        )
        if key in required:
            require((left["role"], trial["role"]) == required[key], "planned roles")
            for case in (left, trial):
                sha = case["receiver"]["revision"]
                require(
                    revisions.setdefault(case["role"], sha) == sha,
                    "inconsistent receiver",
                )
            if left["role"] != trial["role"]:
                require(
                    left["receiver"]["revision"] != trial["receiver"]["revision"],
                    "aliased receivers",
                )
        if key in required:
            budget = {
                "lookahead": "lookahead",
                "reset": "reset",
                "exclusion": "exclusion",
                "translation": "translation",
                "prefix": "prefix",
                "branch": "branch",
                "interaction-2": "branch",
                "plain-cost-2": "filter",
                "pair1-cost-2": "filter",
                "pair1-recovery-2": "filter",
            }.get(name)
            if budget:
                require(record["budget"] == budget, f"wrong budget {name}")
        compare_pair(
            sides,
            record["budget"],
            record["changes"],
            record["allowed"],
            record.get("successors", {}),
        )
        if args.full and name == "pair1-recovery-2":
            for stage in STAGES:
                prices[stage, key[2]] = price(sides, stage)
    for (stage, shape), values in prices.items():
        print("Recovery", stage, shape, values)
    print("Matched screens passed", len(planned))


if __name__ == "__main__":
    main()
