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

"""Separate measured gaps, conditional model effects and unidentified contributions."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

PERF = Path(__file__).resolve().parents[1]


def copy_cycles(mbps: float) -> float:
    """Convert 128 moved bytes per line at 200 CPU cycles/us to cycle cost."""
    return 128 * 200 / mbps


def audit(study: dict, rtl: dict, instructions: dict) -> dict[str, Any]:
    """Do not turn a cross-target sensitivity into a causal share of U08."""
    cases = {
        name: {p["name"]: p for p in case["points"]}
        for name, case in study["cases"].items()
    }
    base = cases["baseline"]["memcpy"]
    modeled, measured = copy_cycles(base["figure"]), copy_cycles(base["measured"])
    gap = modeled - measured
    prior = json.loads((PERF / "results/memory_service_r5/acceptance.json").read_text())
    captures = json.loads(
        (PERF / "results/memory_service_r5/captures.json").read_text()
    )
    for hashes in (
        study["sources"],
        rtl["sources"],
        instructions["sources"],
        captures["source_sha256"],
        captures["measurement_sources"],
    ):
        if any(
            hashlib.sha256((PERF / path).read_bytes()).hexdigest() != digest
            for path, digest in hashes.items()
        ):
            raise ValueError(
                "source identity changed; retained predictions need re-evaluation"
            )
    if (
        json.loads((PERF / "configs/ddr4_service_experiment.json").read_text())["ddr"]
        != captures["configuration"]["ddr"]
    ):
        raise ValueError(
            "optional controller profile differs from the recorded experiment"
        )
    historical = []
    for p in rtl["points"]:
        units = p["cycles"] / p["cycles_per_unit"]
        historical.append(
            dict(
                kernel=p["kernel"],
                latency=p["latency"],
                rtl_cycles=p["rtl_cycles"],
                model_cycles=p["cycles"],
                excess_cycles_per_unit=(p["cycles"] - p["rtl_cycles"]) / units,
                residual=p["residual"],
                passed=abs(p["residual"]) <= 0.05,
                transferable_to_u08=False,
            )
        )
    published = {}
    for name, point in cases["baseline"].items():
        old = prior["published"][name]
        published[name] = dict(
            measured=point["measured"],
            unit=point["unit"],
            model=point["figure"],
            before=old["after"],
            after=point["residual"],
            ceiling=old["ceiling"],
            passed=abs(point["residual"]) <= old["ceiling"],
        )
    effects = {}
    for name in (
        "hit_path_control",
        "hints_disabled_control",
        "prefetch_disabled_control",
        "cpu_clock_control",
    ):
        point = cases[name]["memcpy"]
        cycles = copy_cycles(point["figure"])
        effects[name] = dict(
            model_mb_s=point["figure"],
            cycles_per_line=cycles,
            cycles_removed=modeled - cycles,
            fraction_of_gap=(modeled - cycles) / gap,
            residual=point["residual"],
            causal_measured_attribution=False,
            sequential_read_residual=cases[name]["sequential_read"]["residual"],
        )
    points = instructions["points"]
    native = {name: p["cycles"] for name, p in points.items()}
    native_rtl = instructions["reference"]["cycles"]
    before = native["full_line/representative"]
    after = native["full_line/trace_frontend"]
    native_gap = before - native_rtl
    ordinary_effect = (
        native["ordinary/representative"] - native["ordinary/trace_frontend"]
    )
    full_effect = before - after
    target_shift = copy_cycles(171.5) - measured

    def identity(path: str) -> str:
        return hashlib.sha256((PERF / path).read_bytes()).hexdigest()

    return dict(
        closed=False,
        new_default=False,
        reason="The historical components and measurement noise are not identified; conditional effects on another target cannot close U08.",
        historical_gap=dict(
            model_mb_s=base["figure"],
            measured_mb_s=base["measured"],
            before_residual=prior["published"]["memcpy"]["after"],
            after_residual=base["residual"],
            model_cycles_per_line=modeled,
            measured_cycles_per_line=measured,
            excess_cycles_per_line=gap,
            cycle_residual=modeled / measured - 1,
            instruction_target_adjustment=dict(
                measured_integer_copy_mb_s=171.5,
                cycles_per_line=copy_cycles(171.5),
                gap_removed=target_shift,
                fraction_of_gap=target_shift / gap,
                remaining_gap=modeled - copy_cycles(171.5),
                note="Observed benchmark-target difference, not an isolated instruction-mechanism effect.",
            ),
            empirical_noise=None,
            noise_note="Only a best result is retained; rounded throughput is not a repeated-run noise estimate.",
        ),
        historical_component_attribution={
            "GetMZero": dict(cycles=0, reason="Absent from the historical RTL target."),
            "PREFETCH_PORT": dict(
                cycles=0,
                reason="The newer hint port is absent from the historical RTL target.",
            ),
            "sampled_CSR_and_histogram_instructions": dict(
                cycles=0,
                reason="These belong to the separate refresh sampler, not memcpy.",
            ),
            "home_schedule": dict(
                cycles=None,
                reason="RTL spans overlap CPU work and recalls; their sums are not critical-path excess.",
            ),
            "hint_and_controller_schedule": dict(
                cycles=None,
                reason="Equal-service controls measure a joint discrepancy, not independent component interventions.",
            ),
            "historical_compiled_copy": dict(
                cycles=None,
                reason="The retained binary-bound trace is from a different executable and RTL revision.",
            ),
            "historical_memory_service_and_translation": dict(
                cycles=None,
                reason="The new physical-service capture does not decompose the older translated 148-cycle fit.",
            ),
        },
        single_factor_model_controls=effects,
        instruction_experiment=dict(
            rtl_cycles=native_rtl,
            representative_cycles=before,
            replay_cycles=after,
            representative_excess=native_gap,
            removed_cycles=full_effect,
            removed_fraction=full_effect / native_gap,
            remaining_cycles=after - native_rtl,
            remaining_fraction=(after - native_rtl) / native_gap,
            stages={
                name: points["full_line/" + name]["cycles"]
                for name in (
                    "representative",
                    "trace_graph",
                    "trace_execution",
                    "trace_frontend",
                )
            },
            instruction_effect_without_full_line=ordinary_effect,
            instruction_effect_with_full_line=full_effect,
            interaction_cycles=full_effect - ordinary_effect,
            measured_ddr_reads=instructions["reference"]["totals"]["ddr_reads"],
            measured_reads_by_region=instructions["reference_reads_by_region"],
            replay_reads_by_region=points["full_line/trace_frontend"][
                "reads_by_region_at_retirement"
            ],
            replay_ddr_reads=points["full_line/trace_frontend"]["counts_at_retirement"][
                0
            ]["reads"],
            attributable_to_historical_u08=False,
            scope="Conditional model experiment on the newer isolated copy window, with scalar preparation and empty initial CPU queues.",
        ),
        historical_rtl=historical,
        published=published,
        unchanged_experimental_results=dict(
            source="results/memory_service_r5/acceptance.json",
            note="Retained predictions with verified unchanged source identities; no new native replay claimed.",
            U04_periodic_read_half2=prior["pairs"]["read_dmap_h2/read_steady_h2"],
            U07_endpoints=prior["endpoints"],
            U07_contrasts=prior["contrasts"],
            U07_sampled_tail=prior["sampled_tail"],
            native_failed=sum(not p["passed"] for p in prior["native"].values()),
            native_count=len(prior["native"]),
            pairs_failed=sum(not p["passed"] for p in prior["pairs"].values()),
            pairs_count=len(prior["pairs"]),
        ),
        release_gates=dict(
            historical_rtl=len(historical) == 10
            and all(p["passed"] for p in historical),
            published_budgets=len(published) == 10
            and all(p["passed"] for p in published.values()),
            sequential_read=abs(published["sequential_read"]["after"]) <= 0.10,
            unchanged_published=all(
                p["before"] == p["after"] for p in published.values()
            ),
        ),
        source_sha256={
            p: identity(p)
            for p in (
                "tools/u08_gap_audit.py",
                "configs/ddr4_service_experiment.json",
                "configs/l1d_full_line_experiment.json",
                "results/memory_service_r6/rule_scope.json",
                "results/memory_service_r5/acceptance.json",
                "results/vcu118_sync10i/manifest.json",
                "results/vcu118_sync10i/measurements.json",
                "results/l1d_lookahead_r3/schedule_L80_stream.json",
                "results/l1d_lookahead_r3/schedule_L160_copy.json",
            )
        },
    )


def markdown(r: dict[str, Any]) -> str:
    """Present amounts in cycles before interpreting throughput residuals."""
    g, n = r["historical_gap"], r["instruction_experiment"]
    lines = [
        "# U08 attribution and release audit",
        "",
        "**BLOCKED. U08 is not closed as an explained discrepancy; no new default is adopted.**",
        "",
        f"The historical model is {g['model_mb_s']:.3f} versus {g['measured_mb_s']:.3f} MB/s ({100 * g['after_residual']:+.2f}%). This is {g['model_cycles_per_line']:.5f} versus {g['measured_cycles_per_line']:.5f} cycles per copied line: **{g['excess_cycles_per_line']:.5f} excess cycles**, or {100 * g['cycle_residual']:.2f}% extra cycles. Throughput percentage points are not additive cycle shares.",
        "",
        "## What the historical evidence identifies",
        "",
        "| Mechanism | Identified excess cycles/line | Evidence or limitation |",
        "|---|---:|---|",
    ]
    for name, p in r["historical_component_attribution"].items():
        value = "unidentified" if p["cycles"] is None else str(p["cycles"])
        lines.append(f"| {name} | {value} | {p['reason']} |")
    t = g["instruction_target_adjustment"]
    lines += [
        "",
        f"The measured integer-copy target is 171.5 MB/s. Using that target removes {t['gap_removed']:.5f} cycles/line ({100 * t['fraction_of_gap']:.2f}% of the gap), leaving **{t['remaining_gap']:.5f} cycles/line**. This is a benchmark-target difference, not a causal decomposition. {g['noise_note']}",
        "",
        "The old target has different CPU/home periods, software, replacement behavior, address placement and memory service from the new acquisition. Neither a transfer coefficient nor a historical run-to-run noise estimate is measured. The remaining components cannot be ranked by a defensible share of historical U08.",
        "",
        "## Newer binary-bound copy experiment",
        "",
        f"On the same newer simulation window, RTL takes {n['rtl_cycles']:,} cycles. The representative body takes {n['representative_cycles']:,}; instruction replay takes {n['replay_cycles']:,}. The representation change removes **{n['removed_cycles']:,} cycles ({100 * n['removed_fraction']:.2f}% of this window's excess)** and leaves **{n['remaining_cycles']:,} ({100 * n['remaining_fraction']:.2f}%)**. These amounts are not transferred to the historical -18.92%.",
        "",
        "| Representation | Model cycles |",
        "|---|---:|",
    ]
    lines += [f"| {name} | {cycles:,} |" for name, cycles in n["stages"].items()]
    lines += [
        "",
        f"Recorded order/dependencies, scalar execution and fetch are successive conditional changes. With full-line acquisition disabled the same instruction replacement removes {n['instruction_effect_without_full_line']:,} cycles; enabled it removes {n['instruction_effect_with_full_line']:,}. Their **{n['interaction_cycles']:,}-cycle interaction** disproves adding separately measured effects as independent contributions. Replay still issues {n['replay_ddr_reads']:,} DDR reads versus {n['measured_ddr_reads']:,} captured in the reference window. Thus fixing instruction representation alone does not validate home/L1D service or traffic.",
        "",
        f"By operand region, measured reads are {n['measured_reads_by_region']}; replay reads are {n['replay_reads_by_region']}. These are accepted transactions at the same window boundary, not a decomposition of elapsed cycles. Destination acquisition/retention must be investigated separately from source traffic; neither read-count excess nor isolated full-line eligibility tests measure its critical-path cycle cost.",
        "",
        "## Historical model sensitivities",
        "",
        "These use the repository's existing switches. They are conditional predictions, not measured causal allocations of the remaining gap.",
        "",
        "| Control | Copy MB/s | Cycles/line removed | Share of remaining gap | Sequential-read error |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, p in r["single_factor_model_controls"].items():
        lines.append(
            f"| {name} | {p['model_mb_s']:.3f} | {p['cycles_removed']:+.5f} | {100 * p['fraction_of_gap']:+.2f}% | {100 * p['sequential_read_residual']:+.2f}% |"
        )
    lines += [
        "",
        "The sourced hit-port switch improves copy slightly, but violates the sequential-read 10% limit. Disabling existing hints is an ablation of a present mechanism. Changing the CPU/home ratio changes the target. None is an accepted correction or a way to choose a new default.",
        "",
        "## Every historical comparison",
        "",
        "| Kernel | DDR input | RTL cycles | Model cycles | Excess cycles/unit | Error | Gate |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for p in r["historical_rtl"]:
        lines.append(
            f"| {p['kernel']} | {p['latency']} | {p['rtl_cycles']:,} | {p['model_cycles']:,} | {p['excess_cycles_per_unit']:+.5f} | {100 * p['residual']:+.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "The copy deficits at the two controlled memory settings are joint CPU/L1D/home errors. The probe spans establish scheduling requirements, but do not isolate how much of those deficits each requirement causes. Their different CPU/home ratio prevents subtracting them from the historical calibration's gap.",
        "",
        "## Every published budget",
        "",
        "| Kernel | Unit | Measured | Model | Before | After | Ceiling | Gate |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, p in r["published"].items():
        lines.append(
            f"| {name} | {p['unit']} | {p['measured']:.3f} | {p['model']:.3f} | {100 * p['before']:+.2f}% | {100 * p['after']:+.2f}% | {100 * p['ceiling']:.2f}% | {'pass' if p['passed'] else 'FAIL'} |"
        )
    lines += [
        "",
        "All before/after values are unchanged. Unchanged failures are still failures: optional-feature noninterference does not satisfy the requested all-pass release gate. Existing home/controller and translation limitations remain; no baseline, ceiling or failed reference is replaced.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    """Write the gap ledger and all unchanged acceptance failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("study", "rtl", "instructions", "out", "markdown"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    paths = [args.study, args.rtl, args.instructions]
    report = audit(*(json.loads(p.read_text()) for p in paths))
    report["input_sha256"] = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths
    }
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    args.markdown.write_text(markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
