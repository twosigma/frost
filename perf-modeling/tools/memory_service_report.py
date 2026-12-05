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

"""Apply the published capture and regression gates without promoting a profile."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import statistics
from typing import Any

PERF = Path(__file__).resolve().parents[1]


def residual(predicted: float, measured: float) -> float | None:
    """Keep an undefined relative error explicit when the observed count is zero."""
    return predicted / measured - 1 if measured else None


def cause(name: str, prediction: dict[str, Any], measured: dict[str, Any]) -> str:
    """Attribute failures only as far as the retained counters support."""
    if name == "chase_l2":
        hops = measured["cycles"] / measured["cycles_per_unit"]
        reads = measured["memory_reads_per_unit"] * hops
        return (
            f"The warmed chase emits {prediction['memory_reads']} memory reads versus {reads:g} "
            f"over {hops:,.0f} hops. Preparation and counter brackets are not instruction-exact; "
            "the transaction discrepancy has not been localized. The relative traffic gate "
            "is retained rather than replacing it with an endpoint fit."
        )
    if name == "refresh_samples":
        return (
            "The scalar body omits the sampled CSR brackets and histogram updates. "
            "The endpoint histogram is a different observable and cannot validate the sampled tail."
        )
    if name in {"seven_banks", "one_bank"}:
        return (
            "The candidate has row delays and a shared bus, but no ACT/column command scheduler "
            "or controller queue policy; the seven-load body is representative arithmetic."
        )
    busy = prediction["l1d"].get("controller_busy_cycles", 0)
    if busy > measured["cycles"]:
        return (
            f"Nominal L1D controller service sums to {busy} cycles against the measured "
            f"{measured['cycles']} cycle window. This diagnostic can include overlapping spans "
            "and is not a lower bound. Lookup/replay/probe scheduling remains approximate. "
            "The candidate retains the historical controller-based hint lookup; current RTL "
            "enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. "
            "The independently measured endpoint cannot absorb these errors."
        )
    if "_dma" in name:
        return (
            "Mandatory absent-sector probes and pause are represented; DMA transport and home "
            "arbitration remain approximate. Dirty DMA-line retention and prefetch traffic also "
            "depend on victim selection: current RTL uses NRU/1-in-128 insertion, while the candidate "
            "uses historical tree-PLRU/1-in-32. Interrupt instructions are omitted. "
            "Compare the DMA pair separately; the individual traffic causes are not isolated."
        )
    if name.startswith(("copy", "write")):
        return (
            "Full-line eligibility is represented, but SQ launch, source-load replay, late victim "
            "selection and home completion arbitration remain approximations. Traffic and pair gates "
            "below distinguish this from a fixed service-mean error."
        )
    return (
        "The remaining CPU/home stages and representative instruction dependencies are not "
        "validated to this accuracy; independent endpoint constraints cannot be refitted to this holdout."
    )


def assess(
    captures: dict[str, Any], rtl: dict[str, Any], study: dict[str, Any]
) -> dict[str, Any]:
    """Retain every failed metric, every pair, and every historical residual."""
    constraints = json.loads(
        (PERF / "results/x3_copy_pair/service_calibration.json").read_text()
    )
    points = dict(captures["points"])
    for name in ("chase_dram", "chase_dram_dirty"):
        if name in points:
            points["dram_timing/" + name] = dict(
                model=points[name]["model"],
                measured=constraints["groups"]["dram_timing/" + name]["median"],
                reused_prediction=name,
            )
    native = {}
    for name, point in points.items():
        p, o = point["model"], point["measured"]
        units = o["cycles"] / o["cycles_per_unit"]
        write = name.startswith("write")
        gates = {}
        values = [
            ("cycles", p["cycles"], o["cycles"], 0.10, False),
            (
                "reads_per_unit",
                p["memory_reads"] / units,
                o["memory_reads_per_unit"],
                0.02 if write else 0.10,
                write,
            ),
            (
                "writebacks_per_unit",
                p["memory_writes"] / units,
                o["writebacks_per_unit"],
                0.10,
                False,
            ),
        ]
        if not write and o["prefetch_share"] is not None:
            values.append(
                ("prefetch_share", p["prefetch_share"], o["prefetch_share"], 0.10, True)
            )
        for metric, predicted, observed, tolerance, absolute in values:
            delta = predicted - observed
            error = delta if absolute else residual(predicted, observed)
            passed = abs(error) <= tolerance if error is not None else delta == 0
            gates[metric] = dict(
                measured=observed,
                model=predicted,
                error=error,
                tolerance=tolerance,
                absolute=absolute,
                passed=passed,
            )
        native[name] = dict(
            passed=all(g["passed"] for g in gates.values()),
            gates=gates,
            cause=cause(name, p, o),
            reused_prediction=point.get("reused_prediction"),
            pause=dict(
                measured=o["pause_to_cycle_bracket_ratio"], model=p["pause_fraction"]
            ),
            dma=dict(
                measured=o["dma_accepted"],
                model=p["dma"].get("accepted", 0),
                measured_cycles_per_accept=o["cycles"] / o["dma_accepted"]
                if o["dma_accepted"]
                else None,
                model_cycles_per_accept=p["cycles"] / p["dma"].get("accepted", 1)
                if p["dma"].get("accepted")
                else None,
                measured_pause_cycles_per_accept=o["pause_to_cycle_bracket_ratio"]
                * o["cycles"]
                / o["dma_accepted"]
                if o["dma_accepted"]
                else None,
                model_pause_cycles_per_accept=p["pause_fraction"]
                * p["cycles"]
                / p["dma"].get("accepted", 1)
                if p["dma"].get("accepted")
                else None,
            ),
        )
    pairs = {}
    names = [
        ("copy_dirty", "copy_clean"),
        ("write_dirty", "write_clean"),
        ("read_dirty", "read_clean"),
        ("copy_steady_h2", "copy_steady_h1"),
        ("write_steady_h2", "write_steady_h1"),
        ("read_steady_h2", "read_steady_h1"),
        ("copy_offset_h1", "copy_steady_h1"),
        ("copy_offset_h2", "copy_steady_h2"),
        ("copy_offset_h2", "copy_offset_h1"),
    ]
    for base in (
        "copy_steady_h1",
        "copy_steady_h2",
        "read_steady_h1",
        "read_steady_h2",
        "stride16",
        "stride32",
    ):
        for suffix in ("dma", "dmap"):
            derived = (
                base.replace("steady", suffix)
                if "steady" in base
                else base + "_" + suffix
            )
            names.append((derived, base))
    for changed, base in names:
        if changed not in captures["points"] or base not in captures["points"]:
            continue
        a, b = captures["points"][changed], captures["points"][base]
        model_ratio = a["model"]["cycles"] / b["model"]["cycles"]
        measured_ratio = a["measured"]["cycles"] / b["measured"]["cycles"]
        tolerance = 0.05 if "_dma" in changed else 0.10
        error = model_ratio / measured_ratio - 1
        pairs[changed + "/" + base] = dict(
            model_ratio=model_ratio,
            measured_ratio=measured_ratio,
            residual=error,
            tolerance=tolerance,
            passed=abs(error) <= tolerance,
        )
    before = json.loads(
        (PERF / "results/vcu118_sync10i/residual_study.json").read_text()
    )
    ceilings = {
        p["name"]: abs(p["residual"]) + 0.05
        for p in before["cases"]["baseline"]["points"]
    }
    previous = json.loads((PERF / "results/x3_copy_pair/checks.json").read_text())[
        "published_residuals"
    ]
    published = {}
    for point in study["cases"]["baseline"]["points"]:
        name = point["name"]
        error = point["residual"]
        published[name] = dict(
            measured=point["measured"],
            model=point["figure"],
            unit=point["unit"],
            before=previous[name]["after"],
            after=error,
            ceiling=ceilings[name],
            passed=abs(error) <= ceilings[name],
            within_ten_percent=abs(error) <= 0.10,
        )
    historical = [
        dict(
            kernel=p["kernel"],
            latency=p["latency"],
            rtl=p["rtl_cycles"],
            model=p["cycles"],
            residual=p["residual"],
            passed=abs(p["residual"]) <= 0.05,
            cause="Historical controller/replay and home arbitration remain incomplete; the controlled DDR latency cannot be refitted.",
        )
        for p in rtl["points"]
    ]
    endpoint_tail = {}
    refresh = captures["points"].get("refresh_samples")
    if refresh:
        hist = {
            int(k): v for k, v in refresh["model"]["read_service_histogram"].items()
        }
        if hist:
            mode = max(hist, key=hist.get)
            total = sum(hist.values())
            endpoint_tail = dict(
                mode=mode,
                count=total,
                tail_rate=sum(v for k, v in hist.items() if k > mode + 20) / total,
                comparable_to_sampled_interval=False,
            )
    endpoints = {}
    for direction, kernel in [("read", "chase_dram"), ("write", "read_dirty")]:
        if kernel in captures["points"]:
            observed = constraints["calibration"][direction + "_parameter_cycles"]
            predicted = captures["points"][kernel]["model"][direction + "_service_mean"]
            endpoints[direction] = dict(
                measured=observed,
                model=predicted,
                absolute_error=predicted - observed,
                absolute_tolerance_cycles=0.5,
                passed=abs(predicted - observed) <= 0.5,
            )
    contrasts = {}
    for label, a, b in [
        ("row_conflict", "row_conflicts", "row_hits"),
        ("bank_group", "one_bank", "seven_banks"),
    ]:
        if a in captures["points"] and b in captures["points"]:
            x, y = captures["points"][a], captures["points"][b]
            measured = (
                x["measured"]["cycles_per_unit"] - y["measured"]["cycles_per_unit"]
            )
            predicted = x["model"]["cycles"] / (
                x["measured"]["cycles"] / x["measured"]["cycles_per_unit"]
            ) - y["model"]["cycles"] / (
                y["measured"]["cycles"] / y["measured"]["cycles_per_unit"]
            )
            contrasts[label] = dict(
                measured=measured,
                model=predicted,
                residual=residual(predicted, measured),
                used_to_fit=False,
            )
    all_native = len(native) == 38 and all(p["passed"] for p in native.values())
    identities = {}
    for group, sources in (
        ("capture", captures["source_sha256"]),
        ("measurement", captures["measurement_sources"]),
        ("historical", rtl["sources"]),
        ("published", study["sources"]),
    ):
        identities[group] = {
            name: hashlib.sha256((PERF / name).read_bytes()).hexdigest() == digest
            for name, digest in sources.items()
        }
    acceptance = dict(
        source_identities=all(all(group.values()) for group in identities.values()),
        endpoint_means=len(endpoints) == 2
        and all(p["passed"] for p in endpoints.values()),
        native_windows=all_native,
        pairs=len(pairs) == 21 and all(p["passed"] for p in pairs.values()),
        historical_rtl=len({(p["kernel"], p["latency"]) for p in historical}) == 10
        and all(p["passed"] for p in historical),
        published_budgets=len(published) == 10
        and all(p["passed"] for p in published.values()),
        sequential_read_tolerance=published.get("sequential_read", {}).get(
            "within_ten_percent", False
        ),
        sampled_interval_supported=False,
    )
    return dict(
        passed=all(acceptance.values()),
        acceptance=acceptance,
        source_identities=identities,
        default_adopted=False,
        fit=captures.get("fit"),
        native=native,
        pairs=pairs,
        historical_rtl=historical,
        published=published,
        endpoints=endpoints,
        contrasts=contrasts,
        sampled_tail=dict(
            measured=statistics.median(
                p["tail_rate"] for p in constraints["refresh"]["measured"]
            ),
            model=None,
            relative_tolerance=0.20,
            passed=False,
            cause="CSR sample interval and histogram writes are not represented.",
        ),
        endpoint_tail_diagnostic=endpoint_tail,
    )


def markdown(report: dict[str, Any]) -> str:
    """Render complete numerical tables, including failures and their causes."""
    lines = [
        "# Candidate acceptance gates",
        "",
        "**BLOCKED. The candidate is not the default.** Positive cycle residuals mean the model is slower.",
        "",
        "## Independent service constraints",
        "",
        "| Endpoint | Measured cycles | Model mean cycles | Absolute error | Half-cycle gate |",
        "|---|---:|---:|---:|---|",
    ]
    for name, p in report["endpoints"].items():
        lines.append(
            f"| {name} | {p['measured']:.5f} | {p['model']:.5f} | {p['absolute_error']:+.5f} | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "The recorded search uses only occupied-slot means. Integer-cycle response edges and deterministic refresh phase produce discontinuous means; failed constraints are retained without widening the gate or fitting jitter.",
        "",
        "| Contrast | Measured cycles/unit | Model cycles/unit |",
        "|---|---:|---:|",
    ]
    for name, p in report["contrasts"].items():
        lines.append(f"| {name} | {p['measured']:.5f} | {p['model']:.5f} |")
    tail = report["sampled_tail"]
    diagnostic = report["endpoint_tail_diagnostic"]
    lines += [
        "",
        f"The measured sampled tail above mode + 20 is {100 * tail['measured']:.5f}%. Its model prediction is unsupported: {tail['cause']}",
        f"The endpoint-only histogram diagnostic is {json.dumps(diagnostic, sort_keys=True)}; it measures a different interval and is not a tail validation.",
        "",
        "## Native capture windows",
        "",
        "| Window | Measured cycles | Model cycles | Cycle error | All capture gates |",
        "|---|---:|---:|---:|---|",
    ]
    for name, p in report["native"].items():
        g = p["gates"]["cycles"]
        lines.append(
            f"| {name} | {g['measured']:,.0f} | {g['model']:,.0f} | {100 * g['error']:+.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "The two `dram_timing/chase_*` rows reuse the identical scalar body and addresses from the copy application; these are 36 executions compared with all 38 measured groups. Traffic is counted after draining; the retirement snapshot is also retained in the input record. Every failed metric follows.",
        "",
    ]
    for name, p in report["native"].items():
        failed = {k: g for k, g in p["gates"].items() if not g["passed"]}
        if not failed:
            continue
        values = "; ".join(
            f"{k}: measured {g['measured']:.6g}, model {g['model']:.6g}"
            for k, g in failed.items()
        )
        lines.append(f"- **{name}** — {values}. {p['cause']}")
    lines += [
        "",
        "## Pair and DMA ratios",
        "",
        "| Changed / baseline | Measured ratio | Model ratio | Ratio error | Gate |",
        "|---|---:|---:|---:|---|",
    ]
    for name, p in report["pairs"].items():
        lines.append(
            f"| {name} | {p['measured_ratio']:.5f} | {p['model_ratio']:.5f} | {100 * p['residual']:+.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "Failed dirty/clean and stream pairs retain the home victim/writeback and store/load scheduling discrepancies visible in their component windows. Failed DMA ratios additionally retain approximate probe, transport, array/result arbitration and instruction schedules. The interval-level pause and separately constrained endpoint means cannot be used as per-kernel throughput corrections.",
    ]
    lines += [
        "",
        "| DMA window | Measured pause / cycle bracket | Model pause / cycle window |",
        "|---|---:|---:|",
    ]
    for name, p in report["native"].items():
        if "_dma" in name:
            lines.append(
                f"| {name} | {100 * p['pause']['measured']:.3f}% | {100 * p['pause']['model']:.3f}% |"
            )
    lines += [
        "",
        "| DMA window | Measured accepts | Model accepts | Measured cycles/accept | Model cycles/accept |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, p in report["native"].items():
        if "_dma" in name:
            d = p["dma"]
            lines.append(
                f"| {name} | {d['measured']:.0f} | {d['model']} | {d['measured_cycles_per_accept']:.3f} | {d['model_cycles_per_accept']:.3f} |"
            )
    lines += [
        "",
        "| DMA window | Measured pause cycles/accept | Model pause cycles/accept |",
        "|---|---:|---:|",
    ]
    for name, p in report["native"].items():
        if "_dma" in name:
            d = p["dma"]
            lines.append(
                f"| {name} | {d['measured_pause_cycles_per_accept']:.3f} | {d['model_pause_cycles_per_accept']:.3f} |"
            )
    lines += [
        "",
        "These products and quotients of median counter/cycle brackets are diagnostics, not individual transaction latencies. The captured counter bracket is wider than its cycle bracket; its pause fraction is retained even when it exceeds 100%. The measured/programmed DMA source is not replaced with a fitted pause percentage.",
    ]
    lines += [
        "",
        "## Historical RTL controls",
        "",
        "| Kernel | DDR input | RTL cycles | Model cycles | Cycle error | 5% gate |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for p in report["historical_rtl"]:
        lines.append(
            f"| {p['kernel']} | {p['latency']} | {p['rtl']:,} | {p['model']:,} | {100 * p['residual']:+.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "The failed historical cases retain the incomplete controller/replay and home arbitration. Full-line stores are disabled for this pre-feature RTL revision; replacing its controlled DDR input with a native service fit would invalidate the experiment.",
        "",
        "## Published residual budgets",
        "",
        "| Kernel | Unit | Measured | Model | Before | After | Absolute ceiling | Gate |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, p in report["published"].items():
        lines.append(
            f"| {name} | {p['unit']} | {p['measured']:.3f} | {p['model']:.3f} | {100 * p['before']:+.2f}% | {100 * p['after']:+.2f}% | {100 * p['ceiling']:.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "Sequential read also retains its separate 10% tolerance and passes it. Memcpy remains outside the 10% closure target; passing its regression ceiling does not close U08.",
        "",
        "The four budget failures are unchanged. Stride-64 is sensitive to the modeled shared home/replay schedule; write and memset retain historical GetM acquisition; the translated DRAM fit combines memory and unmodeled page-walk service. The new native endpoint does not isolate the old translation cost.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    """Save a numerical audit independently of implementation/test pass counts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--captures", type=Path, required=True)
    parser.add_argument("--rtl", type=Path, required=True)
    parser.add_argument(
        "--study",
        type=Path,
        default=PERF / "results/vcu118_sync10i/residual_study.json",
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--markdown", type=Path, required=True)
    args = parser.parse_args()
    inputs = [args.captures, args.rtl, args.study]
    report = assess(*(json.loads(p.read_text()) for p in inputs))
    report["input_sha256"] = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs
    }
    report["report_source_sha256"] = hashlib.sha256(
        Path(__file__).read_bytes()
    ).hexdigest()
    report["gate_reference_sha256"] = {
        name: hashlib.sha256((PERF / name).read_bytes()).hexdigest()
        for name in (
            "results/x3_copy_pair/service_calibration.json",
            "results/l1d_lookahead_r2/before.json",
            "results/x3_copy_pair/checks.json",
        )
    }
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    args.markdown.write_text(markdown(report).rstrip() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
