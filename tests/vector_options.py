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


"""Inventory the vector switches at CI proof and unit-bench boundaries.

Run as a script for JSON. A read of a package supplies its defines, not
evidence for every module in that read. Track the actual top and named DUT
parameters in the harness, excluding abstract modules. Width is reported
separately from the switch values so reduced-width proofs stay visible.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path

from slang_frontend import formal_cases
from test_run_cocotb import TEST_REGISTRY
from test_run_formal import FORMAL_TARGETS, all_formal_targets, registered_task_mode

ROOT = Path(__file__).resolve().parents[1]
CPU = ROOT / "hw/rtl/cpu_and_mem/cpu"
VEC = CPU / "vector"

# Package names are the common keys across -D, -G, chparam and named ports.
DEFINES = {
    "EarlyLoad": "FROST_VEC_EARLY_LOAD",
    "StrideSpan": "FROST_VEC_STRIDE_SPAN",
    "FastTurn": "FROST_VEC_FAST_TURN",
    "FpRolling": "FROST_VEC_FP_ROLLING",
    "FpSumUnit": "FROST_VEC_SUM_UNIT",
    "DotFpPair": "FROST_DOT_FP_PAIR",
    "VectorDot4": "FROST_VECTOR_DOT4",
    "Zfbfmin": "FROST_ZFBFMIN",
    "VectorZvfbfmin": "FROST_VECTOR_ZVFBFMIN",
    "VectorZvfbfwma": "FROST_VECTOR_ZVFBFWMA",
    "VectorBf16Rolling": "FROST_VECTOR_BF16_ROLLING",
}
PARAMETERS = {
    "EARLY_LOAD": "EarlyLoad",
    "STRIDE_SPAN": "StrideSpan",
    "FAST_TURN": "FastTurn",
    "FP_ROLLING": "FpRolling",
    "VEC_FP_ROLLING": "FpRolling",
    "SUM_UNIT": "FpSumUnit",
    "DOT_PAIR": "DotFpPair",
    "DOT_FP_PAIR": "DotFpPair",
    "VEC_DOT_FP_PAIR": "DotFpPair",
}


def package_defaults(vec: str, riscv: str) -> dict[str, int]:
    """Parse the fallback branches, including the dependent BF16 default."""
    result: dict[str, int] = {}
    for name, define in DEFINES.items():
        match = re.search(
            rf"`ifdef\s+{define}\b(?:(?!`endif).)*?`else(.*?)`endif",
            vec + riscv,
            re.S,
        )
        if not match:
            raise ValueError(f"missing default for {define}")
        value = re.search(rf"\b{name}(?:Setting)?\s*=\s*(.*?);", match[1])
        if not value:
            raise ValueError(f"unrecognized default for {define}")
        expr = value[1].strip()
        if expr == "VectorZvfbfmin ? 1 : 0":
            result[name] = result["VectorZvfbfmin"]
        else:
            result[name] = int(expr.removeprefix("1'b"))
        if result[name] not in (0, 1):
            raise ValueError(f"nonbinary {define}")
    return result


def shipped() -> dict[str, int]:
    """Read the current package settings with no build flags."""
    return package_defaults(
        (VEC / "vec_pkg.sv").read_text(), (CPU / "riscv_pkg.sv").read_text()
    )


@dataclass(frozen=True)
class Case:
    """One elaboration view of a proof task or unit simulation."""

    name: str
    mode: str
    top: str
    parameters: dict[str, str]
    defines: dict[str, int]
    modules: dict[str, dict[str, int]]
    ci: bool
    gated: dict[str, list[str]]

    def proves(self, module: str, defaults: dict[str, int]) -> bool:
        """Require a safety task with the switches actually enabled."""
        return self.matches(module, defaults) and not self.gated.get(module)

    def matches(self, module: str, defaults: dict[str, int]) -> bool:
        """Compare switch settings, including those on reduced-width proofs."""
        return (
            self.ci
            and self.mode in {"prove", "bmc"}
            and module in self.modules
            and all(
                value == defaults[key]
                for key, value in self.modules[module].items()
                if key != "VLEN"
            )
        )


@cache
def source(path: Path) -> str:
    """Read SystemVerilog without line or block comments."""
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", path.read_text(), flags=re.S)


@cache
def consumers() -> dict[str, Path]:
    """Find direct RTL consumers so another option-bearing top cannot hide."""
    users = {}
    switch = re.compile(
        r"\b(?:vec_pkg|riscv_pkg)::(?:" + "|".join(DEFINES) + r"|Bf16Mac)\b"
        r"|\bparameter\s+bit\s+(?:" + "|".join(PARAMETERS) + r")\b"
    )
    for path in (ROOT / "hw/rtl").rglob("*.sv"):
        if switch.search(source(path)):
            users[path.stem] = path
    return users


@cache
def declarations(path: Path) -> dict[str, str]:
    """Collect scalar defaults used in the named parameter bindings."""
    return dict(
        re.findall(
            r"\b(?:local)?param(?:eter)?\s+(?:int(?: unsigned)?|bit)\s+(\w+)\s*=\s*([^,;\n)]+)",
            source(path),
        )
    )


def options(defaults: dict[str, int], overrides: dict[str, str]) -> dict[str, int]:
    """Apply explicit compiler definitions and then the dependent default."""
    values = defaults.copy()
    for name, define in DEFINES.items():
        if define in overrides:
            values[name] = int(overrides[define])
        elif name == "VectorBf16Rolling":
            values[name] = defaults[name] and values["VectorZvfbfmin"]
    return values


@cache
def package_references(path: Path) -> set[str]:
    """Return the package switches directly referenced by an RTL source."""
    return (
        set(re.findall(r"\b(?:vec_pkg|riscv_pkg)::(\w+)", source(path)))
        & DEFINES.keys()
    )


def bindings(
    module: str,
    params: dict[str, str],
    values: dict[str, int],
) -> dict[str, int]:
    """Resolve the literals and package references used by these DUTs."""
    path = consumers()[module]
    declared = declarations(path)
    result = {key: values[key] for key in sorted(package_references(path))}
    if "riscv_pkg::Bf16Mac" in source(path):
        for key in ("Zfbfmin", "VectorZvfbfmin", "VectorZvfbfwma"):
            result[key] = values[key]
    for parameter, key in PARAMETERS.items():
        if parameter not in declared:
            continue
        value = params.get(parameter, declared[parameter])
        if value == f"vec_pkg::{key}":
            result[key] = values[key]
        elif value in {"0", "1", "1'b0", "1'b1"}:
            result[key] = int(value[-1])
        else:
            raise ValueError(f"unknown {module}.{parameter} = {value}")
    width = params.get("VLEN", declared.get("VLEN", ""))
    if width.isdigit():
        result["VLEN"] = int(width)
    return result


def gated_options(
    module: str, params: dict[str, str], bound: dict[str, int]
) -> list[str]:
    """Report requested FP features disabled by the consumer's local gates."""
    settings = declarations(consumers()[module]) | params

    def on(*keys: str) -> bool:
        return all(settings[key] in {"1", "1'b1"} for key in keys)

    full = bound.get("VLEN") == 256
    gates: dict[str, bool] = {}
    if module in {"cpu_ooo", "vec_unit", "vec_engine"}:
        if module == "cpu_ooo":
            full &= on("VECTOR")
        if module == "vec_engine":
            full &= on("SPLIT_ISSUE", "FP_PREDECODED_OVERLAP", "FP_REGISTERED_HAZARD")
        gates["FpRolling"] = full
        gates["DotFpPair"] = full and bool(bound["VectorDot4"])
    if module == "vec_fp_exec":
        two = settings["LANES"] == "2"
        registered = full and two and on("VRF_REG_DATA")
        gates["FpRolling"] = registered
        gates["DotFpPair"] = registered and on("EXTERNAL_READ_MUX", "REGISTERED_HAZARD")
        gates["FpSumUnit"] = two
        gates["VectorBf16Rolling"] = registered and bool(bound["VectorZvfbfmin"])
    return [key for key, active in gates.items() if bound[key] and not active]


@cache
def instances(path: Path) -> list[tuple[str, dict[str, str]]]:
    """Named instantiations in verification wrappers, before the port list."""
    pattern = r"\b(" + "|".join(consumers()) + r")\s*(?:#\s*\(([^;]*?)\))?\s+\w+\s*\("
    return [
        (name, dict(re.findall(r"\.(\w+)\s*\(\s*([^()]+?)\s*\)", args)))
        for name, args in re.findall(pattern, source(path))
    ]


def design(
    top: str,
    params: dict[str, str],
    values: dict[str, int],
    sources: set[Path],
    blackboxes: set[str],
) -> tuple[dict[str, dict[str, int]], dict[str, list[str]]]:
    """Resolve direct switch users in the top and its verification wrappers."""
    modules: dict[str, dict[str, int]] = {}
    gated: dict[str, list[str]] = {}

    def record(module: str, args: dict[str, str]) -> None:
        bound = bindings(module, args, values)
        modules[module] = bound
        disabled = gated_options(module, args, bound)
        if disabled:
            gated[module] = disabled

    if top in consumers():
        record(top, params)
    for path in sorted(sources):
        if path.suffix != ".sv" or (
            path.parent != ROOT / "formal" and path.stem != top
        ):
            continue
        env = declarations(path) | params
        if path.stem == "vec_fp_lane_dead_ff_equiv_formal" and top != path.stem:
            # The directed covers select a generate branch one level down.
            wrapper = next(p for p in sources if p.stem == top)
            (env["KIND"],) = re.findall(r"\.KIND\s*\((\d+)\)", source(wrapper))
        for name, args in instances(path):
            if consumers()[name] not in sources or name in blackboxes:
                continue
            if (
                name == "vec_unit"
                and top == "cpu_ooo"
                and env["VECTOR"] not in {"1", "1'b1"}
            ):
                continue
            if path.stem == "vec_fp_lane_dead_ff_equiv_formal":
                kinds = {
                    "vec_fp_exec": {"3"},
                    "vec_engine": {"4"},
                    "vec_fp_lane": {"1", "2"},
                }
                if env["KIND"] not in kinds[name]:
                    continue
            resolved = {k: env.get(v, v) for k, v in args.items()}
            if top == "cpu_ooo" and name == "vec_unit":
                for k in ("FP_ROLLING", "DOT_FP_PAIR"):
                    resolved[k] = env["VEC_" + k] if env["VLEN"] == "256" else "0"
            if top == "vec_unit" and name == "vec_engine":
                # Both signals are qualified by the production width.
                for k in ("FP_ROLLING", "DOT_FP_PAIR"):
                    resolved[k] = env[k] if env["VLEN"] == "256" else "0"
            if top == "vec_engine" and name == "vec_fp_exec":
                for k, parent in (
                    ("FP_ROLLING", "FP_ROLLING"),
                    ("DOT_PAIR", "DOT_FP_PAIR"),
                ):
                    resolved[k] = (
                        env[parent]
                        if env["VLEN"] == "256"
                        and all(
                            env[bit] in {"1", "1'b1"}
                            for bit in (
                                "SPLIT_ISSUE",
                                "FP_PREDECODED_OVERLAP",
                                "FP_REGISTERED_HAZARD",
                            )
                        )
                        else "0"
                    )
            record(name, resolved)
    return modules, gated


def inventory(*, focused: bool = False) -> list[Case]:
    """List all views, or just proofs staging an option user for the guard."""
    defaults = shipped()
    ci = {
        f"{target.sby_file}:{task}"
        for target in FORMAL_TARGETS
        for task in target.tasks
    }
    registered = {
        f"{target.sby_file}:{task}": target.name
        for target in all_formal_targets()
        for task in target.tasks
    }
    rows = []
    files = frozenset(path.name for path in consumers().values()) if focused else None
    for case in formal_cases(readers_of=files):
        params = dict(case.parameters)
        sources = {Path(f) for unit in case.units for f in unit.sources}
        # Some harnesses include the production DUT next to a model of
        # one of its children. Staging a file alone does not select it.
        for path in tuple(sources):
            if path.parent == ROOT / "formal" and path.suffix == ".sv":
                for name in re.findall(r'`include\s+"(\w+\.sv)"', source(path)):
                    if Path(name).stem in consumers():
                        sources.add(dict(case.staged_files)[name])
        blackboxes = set(case.abstracts).union(*(u.blackboxes for u in case.units))
        defines: dict[str, str] = {}
        for unit in case.units:
            if any(
                Path(f).name in {"vec_pkg.sv", "riscv_pkg.sv"} for f in unit.sources
            ):
                for flag in unit.options:
                    if flag.startswith("-D") and "=" in flag:
                        key, value = flag[2:].split("=", 1)
                        defines[key] = value
        values = options(defaults, defines)
        modules, gated = design(case.top, params, values, sources, blackboxes)
        packages = {path.name for path in sources}
        active = {
            name: values[key]
            for key, name in DEFINES.items()
            if (
                "vec_pkg.sv"
                if name.startswith(("FROST_VEC_", "FROST_DOT_"))
                else "riscv_pkg.sv"
            )
            in packages
        }
        for key in case.tasks:
            target = registered[key]
            task = key.split(":")[1]
            mode = registered_task_mode(task, target)
            rows.append(
                Case(
                    f"{target}:{task}",
                    mode,
                    case.top,
                    params,
                    active,
                    modules,
                    key in ci,
                    gated,
                )
            )
    for name, bench in TEST_REGISTRY.items():
        if bench.app_name is not None:
            continue
        top = bench.hdl_toplevel_module
        params = {}
        defines = dict(bench.extra_env)
        for flag in bench.verilator_extra_args:
            if flag.startswith("-G"):
                key, value = flag[2:].split("=", 1)
                params[key] = value
            elif flag.startswith(("-D", "+define+")):
                for item in flag.removeprefix("-D").removeprefix("+define+").split("+"):
                    key, _, value = item.partition("=")
                    defines[key] = value
        values = options(defaults, defines)
        modules, gated = design(top, params, values, set(), set())
        active = {
            DEFINES[k]: values[k]
            for k in DEFINES
            if k in modules.get(top, {}) or DEFINES[k] in defines
        }
        ci_unit = bench.include_in_pytest
        rows.append(Case(name, "unit", top, params, active, modules, ci_unit, gated))
    if not focused:
        expected = {f"{registered[key]}:{key.partition(':')[2]}" for key in ci}
        assert expected == {r.name for r in rows if r.ci and r.mode != "unit"}
    return rows


def missing(rows: list[Case], defaults: dict[str, int]) -> list[str]:
    """Find consumers without a CI safety check at all shipped values together."""
    return sorted(
        module
        for module in consumers()
        if not any(row.proves(module, defaults) for row in rows)
    )


def missing_by_target(
    rows: list[Case], defaults: dict[str, int]
) -> dict[str, list[str]]:
    """Show gaps at a particular proof boundary even if a parent covers it."""
    gaps: dict[str, set[str]] = {}
    for row in rows:
        if row.mode != "unit":
            gaps.setdefault(row.name.partition(":")[0], set()).update(row.modules)
    for row in rows:
        if row.mode != "unit":
            for module in row.modules:
                if row.proves(module, defaults):
                    gaps[row.name.partition(":")[0]].discard(module)
    return {name: sorted(users) for name, users in sorted(gaps.items()) if users}


if __name__ == "__main__":
    cases = inventory()
    shipping = shipped()
    print(
        json.dumps(
            {
                "shipped": shipping,
                "defines": DEFINES,
                "parameters": {
                    module: {
                        k: key
                        for k, key in PARAMETERS.items()
                        if k in declarations(path)
                    }
                    for module, path in sorted(consumers().items())
                },
                "missing_by_target": missing_by_target(cases, shipping),
                "missing_ci_proof": missing(cases, shipping),
                "cases": [asdict(case) for case in cases],
            },
            indent=2,
        )
    )
