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

"""Separate completeness, timing and resource vetoes for like-for-like views."""

from decimal import Decimal

from .population import exact, number
from .variants import require

# Native report order, with the same four statistics for each analysis.
SUMMARY = [
    field
    for analysis in ("setup", "hold", "pulse")
    for field in (
        analysis + "_worst",
        analysis + "_sum",
        analysis + "_failing",
        analysis + "_total",
    )
]
LIMITS = {
    "translation": (200, 160),
    "lookahead": (750, 512),
    "reset": (96, 192),
    "exclusion": (350, 192),
    "branch": (600, 384),
    "filter": (999, 512),
    "prefix": (1396, 1056),
    "combined": (3050, 2432),
    "cumulative": (4500, 3500),
    "repair": (1000, 1500),
    "cache_repair": (300, 350),
    "front_repair": (300, 400),
    "vector_repair": (160, 350),
    "load_repair": (140, 300),
    "phase_repair": (100, 100),
    "overlap": (400, 640),
    "rolling": (550, 384),
    "pairing": (1500, 1024),
}
FLOORS = {
    ".050": "fetch fresh span recover translation",
    ".100": "lookahead home service agent vmu vrf vmt vector exclusion bypass cleared lq sq flags l0 defer filter parcel branch rat ras rob dispatch commit",
    ".150": "rolling pairing overlap reset bus nic dma bram dtm",
    ".300": "cutHold",
    ".400": "r172",
    ".450": "parcel",
}
HARD = ("ramb18", "ramb36", "tiles", "uram", "dsp")
RESOURCES = ("lut", "ff", "registers", "control_sets", *HARD)


def summary(row):
    """Require exact signed native summaries and positive denominators."""
    exact(SUMMARY, row.keys(), "summary")
    for offset in range(0, 12, 4):
        worst, total, count, size = (
            number(row[k]) for k in SUMMARY[offset : offset + 4]
        )
        require(
            count == int(count)
            and size == int(size)
            and size > 0
            and 0 <= count <= size,
            "denominator",
        )
        require(
            (count == 0 and worst >= 0 and total == 0)
            or (count > 0 and worst <= 0 and total <= 0),
            "sign/count",
        )
    return all(number(row[SUMMARY[i]]) == 0 for i in (2, 6, 10))


def reconcile(row, whole):
    """Match physical failing counts and extrema without allocating rounding residuals."""
    summary(row)
    for kind, offset in (("max", 0), ("min", 4)):
        values = [v for (_, k), v in whole.items() if k == kind]
        worst, _, count, size = (number(row[k]) for k in SUMMARY[offset : offset + 4])
        require(
            len(values) == size
            and sum(v < 0 for v in values) == count
            and abs(min(values) - worst) <= Decimal(".0005"),
            f"native {kind}",
        )


def minimum(label, parent, changes=()):
    """Use all applicable floors and preserve the tighter reference."""
    roots = set(label.split("."))
    # A feature floor applies only to the affected alternative. Entries map
    # a concrete watch (or its domain) to extra applicable policies.
    if changes:
        require(isinstance(changes, dict), "per-watch changes required")
        for selector, policies in changes.items():
            if label == selector or label.startswith(selector + "."):
                require(
                    isinstance(policies, list)
                    and all(
                        p in LIMITS or p in ("criticalL1D", "overall") for p in policies
                    ),
                    selector,
                )
                roots.update(policies)
    bounds = [Decimal(0), number(parent) - Decimal(".025")]
    bounds.extend(
        Decimal(limit)
        for limit, names in FLOORS.items()
        if roots.intersection(names.split())
    )
    if roots.intersection(("criticalL1D", "overall")):
        bounds.append(number(parent))
    return max(bounds)


def timing(parent, reference, candidate, changes=()):
    """Apply both immediate and fixed-reference screens to each alternative."""
    for base in (parent, reference):
        exact(base.keys(), candidate.keys(), "changed watches")
        for key, value in candidate.items():
            floor = minimum(key, base[key], changes)
            require(number(value) >= floor, f"{key} below {floor}")


def progress(parent, reference, candidate):
    """Allow diagnostic progress only for a strictly shrinking failing set."""
    for base in (parent, reference):
        exact(base.keys(), candidate.keys(), "diagnostic alternatives")
        before = {k: number(v) for k, v in base.items() if number(v) < 0}
        after = {k: number(v) for k, v in candidate.items() if number(v) < 0}
        require(
            after.keys() < before.keys()
            and all(v >= before[k] for k, v in after.items()),
            "no repair progress",
        )
        require(
            min(map(number, candidate.values())) >= min(map(number, base.values()))
            and sum(after.values()) >= sum(before.values()),
            "worse aggregate",
        )


def resources(parent, candidate, budget, *, whole=True):
    """Charge each matched scope separately, with no implicit storage waivers."""
    for row in (parent, candidate):
        exact(RESOURCES, row.keys(), "resources")
        for key, value in row.items():
            count = number(value) * (2 if key == "tiles" else 1)
            require(count >= 0 and count == int(count), f"invalid resource count {key}")
        require(row["ff"] <= row["registers"], "register counts")
        if whole:
            require(
                all(row[k] > 0 for k in ("lut", "ff", "control_sets")), "empty design"
            )
    for field, limit in zip(("lut", "ff"), LIMITS[budget], strict=True):
        require(candidate[field] - parent[field] <= limit, f"{budget} {field}")
    for field in HARD:
        require(candidate[field] <= parent[field], field)
        if field == "uram" or "repair" in budget:
            require(candidate[field] == parent[field], field)
    if "repair" in budget:
        require(
            100 * candidate["control_sets"] <= 101 * parent["control_sets"],
            "control sets",
        )


def recovery(parent, unrecovered, candidate):
    """Distinguish cost compliance from a measured joint recovery claim."""
    require(candidate - parent <= 999, "filter cost")
    require(
        unrecovered - candidate >= max(1269, unrecovered - parent - 999),
        "insufficient recovery",
    )


def interaction(base, branch, filtered, joint):
    """Return the cross term in a matched four-way comparison."""
    return (number(joint) - number(branch)) - (number(filtered) - number(base))
