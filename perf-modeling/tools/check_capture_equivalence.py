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

"""Prove capture instrumentation inert with PERF_COUNTERS=0 using Yosys/slang.

Child outputs become common arbitrary inputs; every child input is compared.
Memory parameters and all memory interfaces are checked. The source guard
establishes that other child implementations are unchanged. Explicit contracts
prove the added event fields zero at producers and irrelevant at consumers.
"""

import argparse
import copy
import hashlib
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from slang_frontend import UNROLL_LIMIT, top_cases  # noqa: E402

CHANGED_RTL = {
    "hw/rtl/lib/cache/cache_perf_pkg.sv",
    "hw/rtl/lib/cache/coherence_home.sv",
    "hw/rtl/cpu_top/frost_cluster_memory.sv",
    "hw/rtl/cpu_top/cpu_top.sv",
    "hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/perf_counter_aggregator.sv",
}


def digest(path: Path) -> str:
    """Identify an input or retained proof log."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_guard(base: str) -> None:
    """Require all unproved child implementations and the frontend unchanged."""
    changed = subprocess.check_output(
        [
            "git",
            "diff",
            "--name-only",
            base,
            "--",
            "hw/rtl",
            "tests/slang",
            "tests/slang_frontend.py",
        ],
        cwd=ROOT,
        text=True,
    ).splitlines()
    assert all(p in CHANGED_RTL or p.endswith(".md") for p in changed), changed
    path = "hw/rtl/lib/cache/cache_perf_pkg.sv"
    old = subprocess.check_output(
        ["git", "show", f"{base}:{path}"], cwd=ROOT, text=True
    )
    new = (ROOT / path).read_text()

    def tokens(value: str) -> str:
        return re.sub(r"\s+", "", re.sub(r"/\*.*?\*/|//[^\n]*", "", value, flags=re.S))

    fields = (
        "logic[MissOutstandingBits-1:0]wb_sent;"
        "logic[MissOutstandingBits-1:0]wb_valid;"
        "logic[MissOutstandingBits-1:0]wb_frozen;"
        "logicwb_alloc;logicprefetch_declined_wb;logicprefetch_pause;logicdma_accepted;"
    )
    assert tokens(new).replace(fields, "", 1) == tokens(old)


def yosys(script: str, stem: Path, expect_failure: bool = False) -> str:
    """Keep the complete input and log; reject undefined-driver substitution."""
    stem.with_suffix(".ys").write_text(script + "\n")
    with stem.with_suffix(".log").open("w") as log:
        result = subprocess.run(
            ["yosys", "-Q", "-T", "-s", str(stem.with_suffix(".ys"))],
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=ROOT,
        )
    text = stem.with_suffix(".log").read_text()
    assert "Setting undriven nets to undef" not in text, stem
    if expect_failure:
        assert result.returncode and re.search(r"ERROR: Found \d+ unproven", text), stem
    else:
        assert result.returncode == 0, stem
    return text


def contract(designs: dict[str, Any], name: str, out: Path, stem: str) -> Path:
    """Expose all child/memory boundaries and normalize only the added fields."""
    mods = {
        variant: copy.deepcopy(modules[name]) for variant, modules in designs.items()
    }
    for module in mods.values():
        assert not int(
            module.get("parameter_default_values", {}).get("PERF_COUNTERS", "0"), 2
        )
    children = {
        variant: {
            key: cell
            for key, cell in module["cells"].items()
            if not cell["type"].startswith("$") or cell["type"] == "$mem_v2"
        }
        for variant, module in mods.items()
    }
    assert children["gold"].keys() == children["gate"].keys(), name
    zero: dict[str, dict[int, str]] = {variant: {} for variant in mods}
    for instance, gold in children["gold"].items():
        gate = children["gate"][instance]
        assert (
            gold["type"] == gate["type"] and gold["parameters"] == gate["parameters"]
        ), instance
        kind = gold["type"].split("$")[0]
        if kind:
            pg = designs["gold"][gold["type"]].get("parameter_default_values", {})
            pn = dict(designs["gate"][gate["type"]].get("parameter_default_values", {}))
            if "PERF_COUNTERS" not in pg and "PERF_COUNTERS" in pn:
                assert not int(pn.pop("PERF_COUNTERS"), 2)
            assert pg == pn, (name, instance, "parameters")
        dirs = gold.get("port_directions") or {
            port: value["direction"]
            for port, value in designs["gold"][gold["type"]]["ports"].items()
        }
        ndirs = gate.get("port_directions") or {
            port: value["direction"]
            for port, value in designs["gate"][gate["type"]]["ports"].items()
        }
        assert dirs == ndirs
        for port, direction in dirs.items():
            bits = {v: children[v][instance]["connections"][port][:] for v in mods}
            if len(bits["gold"]) != len(bits["gate"]):
                if kind in ("cpu_ooo", "frost_hart") and port == "i_cache_perf_events":
                    assert direction == "input" and (
                        len(bits["gold"]),
                        len(bits["gate"]),
                    ) == (63, 82)
                    bits["gate"] = bits["gate"][:9] + bits["gate"][28:]
                elif (
                    kind in ("coherence_home", "frost_cluster_memory", "frost_cache")
                    and direction == "output"
                    and "perf" in port
                ):
                    assert (len(bits["gold"]), len(bits["gate"])) == (8, 27)
                    for bit in bits["gate"][8:]:
                        if isinstance(bit, int):
                            zero["gate"][bit] = "0"
                        else:
                            assert bit == "0"
                    bits["gate"] = bits["gate"][:8]
                else:
                    raise AssertionError((name, instance, port, "unexpected width"))
            assert len(bits["gold"]) == len(bits["gate"])
            cut = (
                "cut_" + hashlib.sha256(instance.encode()).hexdigest()[:16] + "_" + port
            )
            for variant in mods:
                selected = bits[variant]
                if direction == "output":
                    assert [
                        i for i, bit in enumerate(selected) if isinstance(bit, int)
                    ] == [
                        i for i, bit in enumerate(bits["gold"]) if isinstance(bit, int)
                    ]
                    assert [
                        (i, bit)
                        for i, bit in enumerate(selected)
                        if isinstance(bit, str)
                    ] == [
                        (i, bit)
                        for i, bit in enumerate(bits["gold"])
                        if isinstance(bit, str)
                    ]
                    selected = [bit for bit in selected if isinstance(bit, int)]
                if selected:
                    mods[variant]["ports"][cut] = {
                        "direction": "input" if direction == "output" else "output",
                        "bits": selected,
                    }
        for variant in mods:
            del mods[variant]["cells"][instance]
    for port, old in list(mods["gold"]["ports"].items()):
        new = mods["gate"]["ports"][port]
        if len(old["bits"]) == len(new["bits"]):
            continue
        if old["direction"] == "input" and port == "i_cache_perf_events":
            assert (len(old["bits"]), len(new["bits"])) == (63, 82)
            fresh = (
                max(
                    bit
                    for wire in mods["gold"]["netnames"].values()
                    for bit in wire["bits"]
                    if isinstance(bit, int)
                )
                + 1
            )
            old["bits"] = (
                old["bits"][:9] + list(range(fresh, fresh + 19)) + old["bits"][9:]
            )
        elif old["direction"] == "output" and "perf" in port:
            assert (len(old["bits"]), len(new["bits"])) == (8, 27)
            old["bits"] += ["0"] * 19
        else:
            raise AssertionError((name, port, "outer width"))
    for variant, module in mods.items():
        for group in (module["ports"], module["netnames"]):
            for value in group.values():
                value["bits"] = [zero[variant].get(bit, bit) for bit in value["bits"]]
        for cell in module["cells"].values():
            for port, bits in cell["connections"].items():
                cell["connections"][port] = [
                    zero[variant].get(bit, bit) for bit in bits
                ]
        for port, value in module["ports"].items():
            module["netnames"][port] = {
                "hide_name": 0,
                "bits": value["bits"],
                "attributes": {},
            }
        assert all(
            cell["type"].startswith("$") and cell["type"] != "$mem_v2"
            for cell in module["cells"].values()
        )
        module.pop("memories", None)
        (out / f"{stem}_{variant}.json").write_text(
            json.dumps({"modules": {variant: module}})
        )
    mismatches = [
        key
        for key, wire in mods["gold"]["netnames"].items()
        if key in mods["gate"]["netnames"]
        and len(wire["bits"]) != len(mods["gate"]["netnames"][key]["bits"])
    ]
    blacklist = out / f"{stem}.blacklist"
    blacklist.write_text("".join("\\" + key + "\n" for key in mismatches))
    return blacklist


def proof_script(
    out: Path, stem: str, blacklist: Path, gate: Path | None = None
) -> str:
    """Compare explicit interfaces and retained state without opaque children."""
    candidate = gate or out / f"{stem}_gate.json"
    return (
        f"read_json {out}/{stem}_gold.json\nread_json {candidate}\ncheck -assert\n"
        f"equiv_make -blacklist {blacklist} gold gate equiv\nhierarchy -top equiv\n"
        "equiv_struct -icells -maxiter 2\nequiv_simple\nequiv_induct -seq 2\nequiv_status -assert"
    )


def main() -> None:
    """Archive the chosen base, freshly elaborate all cases and save the proofs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    base = subprocess.check_output(
        ["git", "rev-parse", args.base], cwd=ROOT, text=True
    ).strip()
    source_guard(base)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    reference = out / "reference"
    reference.mkdir()
    archive = subprocess.check_output(
        ["git", "archive", base, "hw", "tests/slang"], cwd=ROOT
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(reference, filter="data")
    unit = next(
        case for case in top_cases(ROOT) if case.name == "synthesis/generic/cpu_top"
    ).units[0]
    cases = [
        ("home", "coherence_home", {}),
        ("cluster", "frost_cluster_memory", {}),
        ("cluster_coherent", "frost_cluster_memory", {"ENABLE_COHERENCE": 1}),
        ("cpu", "cpu_top", {}),
        ("cpu_coherent", "cpu_top", {"ENABLE_COHERENCE": 1}),
    ]
    checks = []
    absent = True
    for case, top, parameters in cases:
        designs = {}
        for variant, tree in (("gold", reference), ("gate", ROOT)):
            stem = out / f"{case}_{variant}_elaborate"
            options = [
                "--top",
                top,
                "--keep-hierarchy",
                "--ignore-initial",
                f"--unroll-limit={UNROLL_LIMIT}",
            ]
            options += [f"-G{key}={value}" for key, value in parameters.items()]
            options += [
                item.replace(str(ROOT), str(tree))
                for item in (*unit.options, *unit.sources)
            ]
            stem.with_suffix(".f").write_text(shlex.join(options) + "\n")
            flatten = "flatten cpu_top/link_events\n" if top == "cpu_top" else ""
            yosys(
                f"read_slang -f {stem}.f\nproc\nopt_clean\n{flatten}memory_collect\nwrite_json {stem}.json",
                stem,
            )
            designs[variant] = json.loads(stem.with_suffix(".json").read_text())[
                "modules"
            ]
            if top == "cpu_top":
                absent &= not any(
                    "perf_counter_aggregator" in name for name in designs[variant]
                )
        names = (
            [top]
            if top != "cpu_top"
            else [
                "frost_cache$cpu_top.hart.gen_coherent_tier.hart_cache.l1i",
                "coherence_home$cpu_top.cluster_memory.gen_coherent_tier.home",
                "frost_cluster_memory$cpu_top.cluster_memory",
                "cpu_ooo$cpu_top.hart.cpu_inst",
                "frost_hart$cpu_top.hart",
                "cpu_top",
            ]
        )
        for name in names:
            stem = case + "_" + name.replace("$", "__").replace(".", "_")
            blacklist = contract(designs, name, out, stem)
            log = yosys(proof_script(out, stem, blacklist), out / (stem + "_proof"))
            totals = re.findall(
                r"Of those cells (\d+) are proven and (\d+) are unproven", log
            )
            assert totals and int(totals[-1][1]) == 0
            checks.append(
                {
                    "component": name,
                    "configuration": case,
                    "proven": int(totals[-1][0]),
                    "unproven": 0,
                    "log_sha256": digest(out / (stem + "_proof.log")),
                }
            )
            print(case, name, "proven", flush=True)
    assert absent
    stem = "home_coherence_home"
    candidate = json.loads((out / (stem + "_gate.json")).read_text())
    module = candidate["modules"]["gate"]
    signal = module["ports"]["o_d_ready"]["bits"]
    fresh = (
        max(
            bit
            for wire in module["netnames"].values()
            for bit in wire["bits"]
            if isinstance(bit, int)
        )
        + 1
    )
    module["cells"]["negative_control"] = {
        "hide_name": 0,
        "type": "$not",
        "parameters": {
            "A_SIGNED": "0",
            "A_WIDTH": format(1, "032b"),
            "Y_WIDTH": format(1, "032b"),
        },
        "attributes": {},
        "port_directions": {"A": "input", "Y": "output"},
        "connections": {"A": signal, "Y": [fresh]},
    }
    module["ports"]["o_d_ready"]["bits"] = [fresh]
    module["netnames"]["o_d_ready"]["bits"] = [fresh]
    negative = out / "negative_control.json"
    negative.write_text(json.dumps(candidate))
    yosys(
        proof_script(out, stem, out / (stem + ".blacklist"), negative),
        out / "negative_control",
        expect_failure=True,
    )
    report = {
        "base_commit": base,
        "method": "Yosys/slang explicit component and memory interfaces; PERF_COUNTERS=0",
        "yosys": subprocess.check_output(["yosys", "-V"], text=True).strip(),
        "source_sha256": {path: digest(ROOT / path) for path in sorted(CHANGED_RTL)},
        "checks": checks,
        "aggregator_absent": absent,
        "unchanged_child_source_premise_checked": True,
        "negative_control": {
            "changed_output": "coherence_home.o_d_ready",
            "expected_failure": True,
            "log_sha256": digest(out / "negative_control.log"),
        },
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"Proven {len(checks)} component contracts; negative control rejected.",
        flush=True,
    )


if __name__ == "__main__":
    main()
