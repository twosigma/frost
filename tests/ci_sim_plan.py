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


"""Plan simulator artifacts from the test registry and CI job matrices."""

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import astuple, dataclass, replace
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from _pytest.mark.expression import Expression

from ci_config import (
    PROFILES,
    ConfigProfile,
    enabled_profiles,
    profile_verilator_args,
    resolve_profile,
    secondary_profile,
    tier2_profiles,
    validate_profiles,
)
from ci_matrix import expand_matrix, workflow, workflow_jobs
from ci_sim_models import (
    CACHE_SLOTS,
    IMAGE_DEFAULT_SIM_CXX,
    group,
    normalize_simulation_compiler,
    settings,
)
from ci_sim_reuse import Checkout, KeyMaker, SimulationJob, main_plan, push_context
from ci_verilator import (
    aperture_matrix,
    job_matrix,
    profile_job_costs,
    tier1_matrix,
    tier3_matrix,
)
from native_benchmark_runner import (
    native_model_key,
    native_model_spec,
    use_native_benchmark,
)
from rvv_ci import SLICES, matrix as rvv_matrix
from suite_guard import X3_VECTOR_ARGS
from test_run_cocotb import (
    DDR_TIER_EXCLUDE,
    REAL_PROGRAM_TEST_PARAMS,
    TEST_REGISTRY,
    UNIT_TEST_PARAMS,
    CocotbRunConfig,
    app_build_directory_name,
    misa_expectations,
)
from test_testrig import (
    DEFAULT_DDR_CAPACITY_LOG2_BYTES,
    simulator_config,
    wfi,
)


def shard_filter(shard: dict, tier: str) -> str:
    """Resolve the base selector and any tier-specific extension as in CI."""
    base: str = shard["pytest_filter"]
    extra = shard.get("pytest_filter_extra", {}).get(tier)
    return f"({base}) or ({extra})" if extra else base


@dataclass(frozen=True)
class Case:
    """A test that pytest collects for a Cocotb row."""

    name: str
    # The node id, the parameters, and each mark's name and arguments. The marks
    # of the test function and of its class are in the runner's code.
    node: str
    values: tuple[Any, ...]
    marks: tuple[Any, ...]
    # The test is collected, but skips itself in the row's memory tier.
    skipped: bool


_EXPR_TOKEN_RE = re.compile(r"(?:(\()|(\))|((?:\w|:|\+|-|\.|\[|\]|\\|/)+))")

_COLLECTION_MARKS = frozenset({"cocotb", "parametrize", "slow"})

_CompiledCaseEntry = tuple[
    str,
    frozenset[str],
    str,
    str,
    tuple[Any, ...],
    tuple[Any, ...],
    bool,
]


@functools.lru_cache(maxsize=1)
def _first_params() -> tuple[tuple[Any, ...], tuple[Any, ...], frozenset[str]]:
    """Keep the registry as the first selection reads it, to detect later edits."""
    return (
        tuple(REAL_PROGRAM_TEST_PARAMS),
        tuple(UNIT_TEST_PARAMS),
        frozenset(DDR_TIER_EXCLUDE),
    )


@functools.lru_cache(maxsize=512)
def _compile_expression(expr: str) -> Expression:
    """Compile and cache a pytest marker/keyword expression."""
    return Expression.compile(expr)


@functools.lru_cache(maxsize=512)
def compile_keyword_matcher(expr: str) -> Callable[[str], bool]:
    """Compile a pytest -k expression into a fast casefolded substring predicate.

    Falls back to ``_pytest.mark.expression.Expression`` whenever the input
    uses syntax beyond plain boolean combinations of identifiers (for example
    keyword-argument calls or malformed syntax).
    """
    tokens: list[tuple[str, str]] = []
    pos = 0
    length = len(expr)
    fallback = False
    while pos < length:
        if expr[pos] in (" ", "\t"):
            pos += 1
            continue
        match = _EXPR_TOKEN_RE.match(expr, pos)
        if match is None:
            fallback = True
            break
        pos = match.end()
        if match.group(1):
            tokens.append(("(", "("))
        elif match.group(2):
            tokens.append((")", ")"))
        else:
            word = match.group(3)
            if word in ("or", "and", "not"):
                tokens.append((word, word))
            else:
                tokens.append(("IDENT", word.casefold()))

    if not fallback:
        if not tokens:
            return lambda _text: False
        idx = 0

        def parse_or() -> tuple[str, Any] | None:
            nonlocal idx
            first = parse_and()
            if first is None:
                return None
            parts = [first]
            while idx < len(tokens) and tokens[idx][0] == "or":
                idx += 1
                nxt = parse_and()
                if nxt is None:
                    return None
                parts.append(nxt)
            if len(parts) == 1:
                return parts[0]
            return ("or", parts)

        def parse_and() -> tuple[str, Any] | None:
            nonlocal idx
            first = parse_not()
            if first is None:
                return None
            parts = [first]
            while idx < len(tokens) and tokens[idx][0] == "and":
                idx += 1
                nxt = parse_not()
                if nxt is None:
                    return None
                parts.append(nxt)
            if len(parts) == 1:
                return parts[0]
            return ("and", parts)

        def parse_not() -> tuple[str, Any] | None:
            nonlocal idx
            if idx >= len(tokens):
                return None
            kind, value = tokens[idx]
            if kind == "not":
                idx += 1
                inner = parse_not()
                return None if inner is None else ("not", inner)
            if kind == "(":
                idx += 1
                inner = parse_or()
                if inner is None or idx >= len(tokens) or tokens[idx][0] != ")":
                    return None
                idx += 1
                return inner
            if kind == "IDENT":
                idx += 1
                if idx < len(tokens) and tokens[idx][0] == "(":
                    return None
                return ("ident", value)
            return None

        tree = parse_or()
        if tree is not None and idx == len(tokens):

            def build(node: tuple[str, Any]) -> Callable[[str], bool]:
                kind, payload = node
                if kind == "ident":
                    needle: str = payload
                    return lambda text: needle in text
                if kind == "not":
                    sub = build(payload)
                    return lambda text: not sub(text)
                if kind == "and":
                    subs = tuple(build(child) for child in payload)
                    if len(subs) == 2:
                        left, right = subs
                        return lambda text: left(text) and right(text)
                    return lambda text: all(fn(text) for fn in subs)
                needles: list[str] = []
                others: list[Callable[[str], bool]] = []
                for child in payload:
                    if child[0] == "ident":
                        needles.append(child[1])
                    else:
                        others.append(build(child))
                if needles:
                    if len(needles) == 1:
                        only = needles[0]

                        def _match_single(text: str, _only: str = only) -> bool:
                            return _only in text

                        needle_fn: Callable[[str], bool] = _match_single
                    else:
                        search = re.compile(
                            "|".join(re.escape(n) for n in needles)
                        ).search

                        def _match_any(text: str, _search: Any = search) -> bool:
                            return _search(text) is not None

                        needle_fn = _match_any

                    if not others:
                        return needle_fn
                    others.insert(0, needle_fn)
                if len(others) == 2:
                    left_or, right_or = others
                    return lambda text: left_or(text) or right_or(text)
                or_subs = tuple(others)
                return lambda text: any(fn(text) for fn in or_subs)

            return build(tree)

    compiled = _compile_expression(expr)

    def _fallback_match(text: str) -> bool:
        def matches_name(k: str, /, **kwargs: str | int | bool | None) -> bool:
            return not kwargs and k.casefold() in text

        return compiled.evaluate(matches_name)

    return _fallback_match


def _case_keywords(nodeid: str, marks: frozenset[str]) -> str:
    """Make the registry node and its pytest marker names searchable by -k."""
    return "\0".join((nodeid, *sorted(marks))).casefold()


@functools.cache
def _default_param_entries() -> tuple[_CompiledCaseEntry, ...]:
    """Precompute immutable collection metadata for the default registry params."""
    entries: list[_CompiledCaseEntry] = []
    real_programs, unit_tests, ddr_exclude = _first_params()
    for params, node in (
        (real_programs, "TestRealPrograms::test_real_program"),
        (unit_tests, "TestUnitTests::test_unit"),
    ):
        for param in params:
            name = str(param.values[0])
            marks = _COLLECTION_MARKS.union(m.name for m in param.marks)
            nodeid = f"tests/test_run_cocotb.py::{node}[{param.id}]"
            entries.append(
                (
                    name,
                    marks,
                    nodeid,
                    _case_keywords(nodeid, marks),
                    tuple(param.values),
                    tuple((m.name, m.args, deepcopy(m.kwargs)) for m in param.marks),
                    name in ddr_exclude,
                )
            )
    return tuple(entries)


def _mark_set_matches(mark_expr: str, marks: frozenset[str]) -> bool:
    compiled = _compile_expression(mark_expr)

    def matches_mark(k: str, /, **kwargs: str | int | bool | None) -> bool:
        return not kwargs and k in marks

    return compiled.evaluate(matches_mark)


@functools.lru_cache(maxsize=512)
def _collected_default_cases(
    tier: str, mark_expr: str, filter_expr: str
) -> tuple[Case, ...]:
    """Evaluate a row's selectors against the unmodified default registry."""
    keyword_match = compile_keyword_matcher(filter_expr)
    mark_cache: dict[frozenset[str], bool] = {}
    is_ddr = tier == "ddr"
    cases: list[Case] = []
    for (
        name,
        marks,
        nodeid,
        text,
        values,
        param_marks,
        ddr_excluded,
    ) in _default_param_entries():
        mark_ok = mark_cache.get(marks)
        if mark_ok is None:
            mark_ok = _mark_set_matches(mark_expr, marks)
            mark_cache[marks] = mark_ok
        if mark_ok and keyword_match(text):
            cases.append(
                Case(
                    name,
                    nodeid,
                    values,
                    param_marks,
                    is_ddr and ddr_excluded,
                )
            )
    return tuple(cases)


def collected_cases(row: dict) -> list[Case]:
    """Apply the row's pytest expressions to registry IDs and markers in order."""
    tier, shard = row["mem_config"], row["shard"]
    mark_expr = shard["pytest_mark"]
    filter_expr = shard_filter(shard, tier)
    if (
        tuple(REAL_PROGRAM_TEST_PARAMS),
        tuple(UNIT_TEST_PARAMS),
        DDR_TIER_EXCLUDE,
    ) == _first_params():
        # The cached entries own their mark arguments. Consumers can edit the
        # metadata from one selection without changing a later selection.
        return [
            replace(case, marks=deepcopy(case.marks))
            for case in _collected_default_cases(tier, mark_expr, filter_expr)
        ]
    keyword_match = compile_keyword_matcher(filter_expr)
    mark_cache: dict[frozenset[str], bool] = {}
    cases = []
    for params, node in (
        (REAL_PROGRAM_TEST_PARAMS, "TestRealPrograms::test_real_program"),
        (UNIT_TEST_PARAMS, "TestUnitTests::test_unit"),
    ):
        for param in params:
            name = str(param.values[0])
            marks = _COLLECTION_MARKS.union(m.name for m in param.marks)
            mark_ok = mark_cache.get(marks)
            if mark_ok is None:
                mark_ok = _mark_set_matches(mark_expr, marks)
                mark_cache[marks] = mark_ok
            if not mark_ok:
                continue
            nodeid = f"tests/test_run_cocotb.py::{node}[{param.id}]"
            if keyword_match(_case_keywords(nodeid, marks)):
                cases.append(
                    Case(
                        name,
                        nodeid,
                        tuple(param.values),
                        tuple(
                            (m.name, m.args, deepcopy(m.kwargs)) for m in param.marks
                        ),
                        tier == "ddr" and name in DDR_TIER_EXCLUDE,
                    )
                )
    return cases


def registry_tests(row: dict) -> list[str]:
    """Return the tests that a Cocotb row runs."""
    return [case.name for case in collected_cases(row) if not case.skipped]


def config_for(
    test: CocotbRunConfig,
    env: dict[str, str],
    *,
    profile: ConfigProfile | None = None,
) -> dict[str, str]:
    """Apply the registry (and optional configuration profile) overrides to env.

    The plan runs outside the image, so it names the compiler instead of
    looking for one on PATH: FROST_SIM_CXX, or clang++ when unset or empty.
    When ``profile`` is supplied, ``profile.verilator_extra_args`` is appended
    after ``test.verilator_extra_args`` to match ``CocotbRunner._raw_arguments``
    verbatim when CI exports ``FROST_VERILATOR_EXTRA_ARGS`` for the profile.
    """
    merged = (
        {**env, **dict(test.extra_env)}
        if profile is None
        else {**dict(profile.env), **env, **dict(test.extra_env)}
    )
    if "FROST_RVY" not in merged and "FROST_RVY" in os.environ:
        merged["FROST_RVY"] = os.environ["FROST_RVY"]
    raw_compiler = merged.get("FROST_SIM_CXX", os.environ.get("FROST_SIM_CXX", ""))
    if isinstance(raw_compiler, str) and not raw_compiler.strip(" \t\n\r\v\f"):
        compiler = IMAGE_DEFAULT_SIM_CXX
    else:
        compiler = normalize_simulation_compiler(raw_compiler)
    merged["FROST_SIM_CXX"] = compiler
    if profile is None:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (*test.verilator_extra_args, merged.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        ).strip()
    else:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (
                *test.verilator_extra_args,
                *profile.verilator_extra_args,
                merged.get("FROST_VERILATOR_EXTRA_ARGS", ""),
            )
        ).strip()
    return settings(test.hdl_toplevel_module, merged)


def plan_case_for(
    name: str,
    test: CocotbRunConfig,
    env: dict[str, str],
    *,
    profile: ConfigProfile | None = None,
    calibration_test: str = "",
) -> dict[str, Any]:
    """Return a native model descriptor for eligible benchmarks, else a cocotb config."""
    merged = (
        {**env, **dict(test.extra_env)}
        if profile is None
        else {**dict(profile.env), **env, **dict(test.extra_env)}
    )
    for inherited in (
        "FROST_NATIVE_BENCHMARKS",
        "FROST_NATIVE_CXX",
        "FROST_RVY",
        "FROST_SIM_CXX",
    ):
        if inherited not in merged and inherited in os.environ:
            merged[inherited] = os.environ[inherited]
    if calibration_test:
        merged["FROST_CALIBRATION_TEST"] = calibration_test
    if profile is None:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (*test.verilator_extra_args, merged.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        ).strip()
    else:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (
                *test.verilator_extra_args,
                *profile.verilator_extra_args,
                merged.get("FROST_VERILATOR_EXTRA_ARGS", ""),
            )
        ).strip()
    if test.hdl_toplevel_module == "frost":
        merged.update(misa_expectations(merged["FROST_VERILATOR_EXTRA_ARGS"]))
    if use_native_benchmark(
        name,
        hdl_toplevel_module=test.hdl_toplevel_module,
        python_test_module=test.python_test_module,
        app_name=test.app_name,
        nic_mac_clocks=test.nic_mac_clocks,
        env=merged,
    ):
        return {"native": native_model_spec(merged)}
    return config_for(test, env, profile=profile)


def cocotb_jobs(
    jobs: dict,
    *,
    full: bool = True,
    toggle: bool = False,
    event: str = "push",
    pa_width_sweep: bool = False,
) -> Iterator[tuple[str, str, list[dict[str, Any]]]]:
    """List the elaborations requested by each selected CI cocotb job."""
    if full or toggle:
        # First use determines bundle names, model order and download lists.
        # A scheduling refresh must leave these identical.
        rows = expand_matrix(job_matrix(coverage_only=toggle))
        for row in sorted(rows, key=lambda row: row["artifact_index"]):
            tier, shard = row["mem_config"], row["shard"]
            unit = shard["name"].startswith("Unit Tests")
            covered = tier in shard["coverage"]
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(int(covered)),
                "FROST_COVERAGE_TOGGLE": str(int(unit or (toggle and covered))),
                "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
            }
            cal = str(shard.get("calibration_test", "")) if tier == "bram" else ""
            yield (
                "test-verilator",
                f"{tier}/{shard['name']}",
                [
                    plan_case_for(name, TEST_REGISTRY[name], env, calibration_test=cal)
                    for name in registry_tests(row)
                ],
            )
    if not full:
        return
    for row in aperture_matrix(sweep=pa_width_sweep)["include"]:
        capacity, shard = row["capacity_gib"], row["shard"]
        env = {
            "FROST_RANDOM_START": str(int(shard["name"] != "Unit boundaries")),
            "FROST_COVERAGE": str(int(capacity in shard["coverage"])),
            "SIM_FAST_MAINT": str(int((capacity, shard["name"]) != (1, "Bare access"))),
        }
        yield (
            "test-pa-width",
            f"{capacity}/{shard['name']}",
            [config_for(TEST_REGISTRY[name], env) for name in row["tests"]],
        )
    default = CocotbRunConfig("cocotb_tests.test_real_program", "frost")
    for job in (
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
    ):
        for index, row in enumerate(expand_matrix(jobs[job]["strategy"]["matrix"])):
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            if row.get("extensions") == "Zfa_H":
                env["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(X3_VECTOR_ARGS)
            yield job, str(index), [config_for(default, env)]
    for row in expand_matrix(jobs["test-testrig"]["strategy"]["matrix"]):
        env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": str(row["coverage"])}
        cases = [
            config_for(simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None), env)
        ]
        if row["shard"] == 1:
            cases.append(
                config_for(
                    simulator_config(
                        DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                        None,
                        wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                    ),
                    env,
                )
            )
        yield "test-testrig", str(row["shard"]), cases
    if event in ("push", "pull_request"):
        for row in expand_matrix(jobs["test-testrig-vector"]["strategy"]["matrix"]):
            env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
            yield (
                "test-testrig-vector",
                f"{row['vlen']}/{row['shard']}",
                [
                    config_for(
                        simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, row["vlen"]),
                        env,
                    )
                ],
            )
    yield (
        "test-native",
        "live",
        [
            config_for(TEST_REGISTRY[name], {})
            for name in ("hello_world", "hello_world", "coremark")
        ],
    )


MAX_BATCH_MODELS = CACHE_SLOTS
MAX_BATCH_MIB = 80.0
MAX_BATCH_SECONDS = 300.0
_SOC_TOPLEVELS = frozenset({"frost", "platform_top", "soc_top"})
_MEDIUM_TOPLEVELS = frozenset(
    {
        "vec_unit",
        "vec_fp_exec",
        "vec_engine",
        "tomasulo_wrapper",
        "tomasulo_coherent_cut_test_harness",
    }
)
_PINNED_SINGLE_MODEL_JOBS = frozenset({"test-testrig-vector"})


def resolve_max_builders(
    cli_value: int | None = None, env: Mapping[str, str] | None = None
) -> int | None:
    """Resolve optional builder batch cap from CLI or FROST_SIM_MAX_BUILDERS."""
    if cli_value is not None:
        if cli_value < 0:
            raise ValueError(f"max_builders must be >= 0, got {cli_value}")
        return cli_value
    env_map = os.environ if env is None else env
    raw = env_map.get("FROST_SIM_MAX_BUILDERS", "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError as error:
        raise ValueError(
            f"FROST_SIM_MAX_BUILDERS must be an integer >= 0, got {raw!r}"
        ) from error
    if parsed < 0:
        raise ValueError(f"FROST_SIM_MAX_BUILDERS must be >= 0, got {parsed}")
    return parsed


def _model_batch_cost(model: dict[str, Any]) -> tuple[float, float]:
    """Estimate (uncompressed_mib, clang_build_seconds) for greedy batch packing."""
    if "vlen" in model:
        return (14.0, 90.0)
    if "native" in model:
        extra = str(model["native"].get("verilator_extra_args", ""))
        if "-GVECTOR=1" in extra.split():
            return (14.0, 90.0)
        return (13.5, 62.5)
    config = model.get("config", {})
    top = str(config.get("TOPLEVEL", ""))
    covered = config.get("FROST_COVERAGE") == "1"
    if top in _SOC_TOPLEVELS:
        return (16.0, 68.0 if covered else 58.0)
    if top in _MEDIUM_TOPLEVELS:
        return (8.0, 40.0)
    return (5.0, 25.0)


def _model_dep_class(model: dict[str, Any]) -> str:
    """Classify a model by its RTL dependency group to improve cache locality."""
    if "vlen" in model:
        return "rvv"
    if "native" in model:
        extra = str(model["native"].get("verilator_extra_args", ""))
        return "native-vector" if "-GVECTOR=1" in extra.split() else "native-scalar"
    top = str(model.get("config", {}).get("TOPLEVEL", ""))
    if top in ("coherence_cluster_test_harness", "coherence_prefetch_test_harness"):
        return "coherence"
    if top == "frost_cache_test_harness":
        return "cache"
    if top in ("tomasulo_wrapper", "tomasulo_coherent_cut_test_harness"):
        return "tomasulo"
    return "soc"


def _consumer_cohort(users: frozenset[tuple[str, str]]) -> str:
    """Group models by consumer family so unrelated jobs avoid extra downloads."""
    jobs = {job for job, _ in users}
    if jobs <= {"test-pa-width", "test-pa-width-tier3"}:
        return "pa-width"
    if all(
        job in ("test-verilator", "test-verilator-tier3") and "Unit Tests" in label
        for job, label in users
    ):
        return "unit"
    return "programs"


def _batch_artifact_name(artifact_prefix: str, models: list[dict[str, Any]]) -> str:
    """Name a single-model artifact by key and a multi-model batch by key digest."""
    if len(models) == 1:
        return f"{artifact_prefix}{models[0]['key']}"
    digest = hashlib.sha256(
        json.dumps(sorted(str(m["key"]) for m in models)).encode()
    ).hexdigest()[:16]
    return f"{artifact_prefix}batch-{digest}"


def _pack_model_batches(
    producers: list[dict[str, Any]],
    user_map: dict[str, frozenset[tuple[str, str]]],
    *,
    max_models: int = MAX_BATCH_MODELS,
    max_mib: float = MAX_BATCH_MIB,
    max_seconds: float = MAX_BATCH_SECONDS,
    max_builders: int | None = None,
    reserved_builders: int = 0,
) -> list[list[dict[str, Any]]]:
    """Pack shared models into balanced builder batches with consumer affinity."""
    if max_models < 1:
        raise ValueError(f"max_models must be >= 1, got {max_models}")
    if max_mib <= 0:
        raise ValueError(f"max_mib must be > 0, got {max_mib}")
    if max_seconds <= 0:
        raise ValueError(f"max_seconds must be > 0, got {max_seconds}")
    if reserved_builders < 0:
        raise ValueError(f"reserved_builders must be >= 0, got {reserved_builders}")
    for model in producers:
        mib, sec = _model_batch_cost(model)
        if mib > max_mib or sec > max_seconds:
            raise ValueError(
                f"model {model['key']!r} estimated cost ({mib:g} MiB, {sec:g}s) "
                f"exceeds batch bounds (<= {max_mib:g} MiB, <= {max_seconds:g}s)"
            )
    pinned: list[list[dict[str, Any]]] = []
    rvv_models: list[dict[str, Any]] = []
    native_models: list[dict[str, Any]] = []
    by_cohort: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for model in producers:
        users = user_map[str(model["key"])]
        if any(job in _PINNED_SINGLE_MODEL_JOBS for job, _ in users):
            pinned.append([model])
        elif "vlen" in model:
            rvv_models.append(model)
        elif "native" in model:
            native_models.append(model)
        else:
            by_cohort[_consumer_cohort(users)].append(model)

    # Pack native RVV widths respecting model-count, size, and duration bounds.
    rvv_bins: list[dict[str, Any]] = []
    for model in rvv_models:
        mib, sec = _model_batch_cost(model)
        placed = False
        for entry in rvv_bins:
            if (
                len(entry["models"]) < max_models
                and entry["mib"] + mib <= max_mib
                and entry["sec"] + sec <= max_seconds
            ):
                entry["models"].append(model)
                entry["mib"] += mib
                entry["sec"] += sec
                placed = True
                break
        if not placed:
            rvv_bins.append({"models": [model], "mib": mib, "sec": sec})
    rvv_batches: list[list[dict[str, Any]]] = [entry["models"] for entry in rvv_bins]

    # Pack prebuilt frost-native benchmark models separately from cocotb builds.
    # Group by dependency class and consumer fanout so multi-shard cohorts
    # (such as the 15 Vector strings shards) share a single artifact bundle.
    native_bins: list[dict[str, Any]] = []
    for model in sorted(
        native_models,
        key=lambda m: (
            _model_dep_class(m),
            -len(user_map.get(str(m["key"]), ())),
            -_model_batch_cost(m)[1],
            str(m["key"]),
        ),
    ):
        mib, sec = _model_batch_cost(model)
        placed = False
        for entry in native_bins:
            if (
                len(entry["models"]) < max_models
                and entry["mib"] + mib <= max_mib
                and entry["sec"] + sec <= max_seconds
            ):
                entry["models"].append(model)
                entry["mib"] += mib
                entry["sec"] += sec
                placed = True
                break
        if not placed:
            native_bins.append({"models": [model], "mib": mib, "sec": sec})
    native_batches: list[list[dict[str, Any]]] = [
        sorted(entry["models"], key=lambda m: str(m["key"])) for entry in native_bins
    ]

    all_bins: list[dict[str, Any]] = []
    for cohort in ("programs", "pa-width", "unit"):
        cohort_models = by_cohort.get(cohort, [])
        exact_groups: dict[frozenset[tuple[str, str]], list[dict[str, Any]]] = (
            defaultdict(list)
        )
        for model in cohort_models:
            exact_groups[user_map[str(model["key"])]].append(model)
        ordered: list[dict[str, Any]] = []
        for users in sorted(
            exact_groups,
            key=lambda u: (-len(exact_groups[u]), -len(u), sorted(u)),
        ):
            ordered.extend(
                sorted(
                    exact_groups[users],
                    key=lambda m: (
                        _model_dep_class(m),
                        -_model_batch_cost(m)[1],
                        str(m["key"]),
                    ),
                )
            )
        bins: list[dict[str, Any]] = []
        for model in ordered:
            mib, sec = _model_batch_cost(model)
            users = user_map[str(model["key"])]
            dep = _model_dep_class(model)
            best_idx: int | None = None
            best_score: tuple[int, int, float, int, int, float] | None = None
            for idx, entry in enumerate(bins):
                if len(entry["models"]) >= max_models:
                    continue
                if entry["mib"] + mib > max_mib or entry["sec"] + sec > max_seconds:
                    continue
                exact = int(entry["users"] == users)
                overlap = len(entry["users"] & users)
                union = len(entry["users"] | users) or 1
                jaccard = overlap / union
                same_dep = int(dep in entry["deps"])
                score = (
                    exact,
                    same_dep if exact else 0,
                    round(jaccard, 6),
                    overlap,
                    same_dep,
                    -entry["sec"],
                )
                if best_score is None or score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is None:
                bins.append(
                    {
                        "cohort": cohort,
                        "models": [model],
                        "users": set(users),
                        "mib": mib,
                        "sec": sec,
                        "deps": {dep},
                    }
                )
            else:
                target = bins[best_idx]
                target["models"].append(model)
                target["users"].update(users)
                target["mib"] += mib
                target["sec"] += sec
                target["deps"].add(dep)
        all_bins.extend(bins)

    # Merge tiny leftover bins across cohorts only when it eliminates a builder
    # while staying within the per-batch model, size, and build-time bounds.
    all_bins.sort(key=lambda entry: (-entry["sec"], -len(entry["models"])))
    merged: list[dict[str, Any]] = []
    for entry in all_bins:
        if len(entry["models"]) <= 2:
            best_idx = None
            best_merge_score: tuple[int, int, float] | None = None
            for idx, target in enumerate(merged):
                if len(target["models"]) + len(entry["models"]) > max_models:
                    continue
                if (
                    target["mib"] + entry["mib"] > max_mib
                    or target["sec"] + entry["sec"] > max_seconds
                ):
                    continue
                same_cohort = int(target["cohort"] == entry["cohort"])
                overlap = len(target["users"] & entry["users"])
                merge_score = (same_cohort, overlap, -target["sec"])
                if best_merge_score is None or merge_score > best_merge_score:
                    best_merge_score = merge_score
                    best_idx = idx
            if best_idx is not None:
                target = merged[best_idx]
                target["models"].extend(entry["models"])
                target["users"].update(entry["users"])
                target["mib"] += entry["mib"]
                target["sec"] += entry["sec"]
                target["deps"].update(entry["deps"])
                continue
        merged.append(entry)

    # Optional explicit upper bound on total builders. Never violate the
    # per-batch model-count, size, or build-time bounds; if the cap cannot be
    # satisfied after all bound-preserving greedy merges, fail closed reporting
    # the greedy batch count.
    if max_builders is not None and max_builders > 0:
        while (
            reserved_builders
            + len(pinned)
            + len(rvv_batches)
            + len(native_batches)
            + len(merged)
            > max_builders
        ):
            best_pair: tuple[int, int] | None = None
            best_pair_score: tuple[int, int, float, int] | None = None
            for i in range(len(merged)):
                left = merged[i]
                for j in range(i + 1, len(merged)):
                    right = merged[j]
                    combined_models = len(left["models"]) + len(right["models"])
                    combined_mib = left["mib"] + right["mib"]
                    combined_sec = left["sec"] + right["sec"]
                    if (
                        combined_models > max_models
                        or combined_mib > max_mib
                        or combined_sec > max_seconds
                    ):
                        continue
                    same_cohort = int(left["cohort"] == right["cohort"])
                    overlap = len(left["users"] & right["users"])
                    pair_score = (
                        same_cohort,
                        overlap,
                        -combined_sec,
                        -combined_models,
                    )
                    if best_pair_score is None or pair_score > best_pair_score:
                        best_pair_score = pair_score
                        best_pair = (i, j)
            if best_pair is None:
                break
            left_idx, right_idx = best_pair
            right = merged.pop(right_idx)
            target = merged[left_idx]
            target["models"].extend(right["models"])
            target["users"].update(right["users"])
            target["mib"] += right["mib"]
            target["sec"] += right["sec"]
            target["deps"].update(right["deps"])

        total_builders = (
            reserved_builders
            + len(pinned)
            + len(rvv_batches)
            + len(native_batches)
            + len(merged)
        )
        if total_builders > max_builders:
            parts = [
                f"pinned={len(pinned)}",
                f"native={len(rvv_batches) + len(native_batches)}",
                f"cocotb={len(merged)}",
            ]
            if reserved_builders:
                parts.append(f"reserved={reserved_builders}")
            raise ValueError(
                f"max_builders={max_builders} could not be satisfied under batch "
                f"bounds (<= {max_models} models, <= {max_mib:g} MiB, "
                f"<= {max_seconds:g}s); greedy packing produced "
                f"{total_builders} batches ({', '.join(parts)})"
            )

    cocotb_batches = [
        sorted(entry["models"], key=lambda m: str(m["key"]))
        for entry in sorted(
            merged,
            key=lambda entry: (
                -entry["sec"],
                min(str(m["key"]) for m in entry["models"]),
            ),
        )
    ]
    return [*pinned, *rvv_batches, *native_batches, *cocotb_batches]


def plan(
    full: bool,
    vectors: list[dict],
    *,
    toggle: bool = False,
    event: str = "push",
    pa_width_sweep: bool = False,
    image_root: Path | None = None,
    max_builders: int | None = None,
) -> tuple[list[dict], dict]:
    """Group repeated builds into balanced artifacts downloaded by consumers."""
    jobs = workflow_jobs()
    matrix, consumers, _ = _bundle_model_jobs(
        cocotb_jobs(
            jobs, full=full, toggle=toggle, event=event, pa_width_sweep=pa_width_sweep
        ),
        artifact_prefix="sim-",
        image_root=image_root,
        vectors=vectors,
        max_builders=max_builders,
    )
    return matrix, consumers


def calibration_row(row: dict) -> bool:
    """Return whether a Cocotb row captures the calibration trace of its commit."""
    return row["mem_config"] == "bram" and "calibration_test" in row["shard"]


def reuse_rows(
    jobs: dict[str, Any], vectors: list[dict]
) -> Iterator[tuple[str, str, dict]]:
    """List the rows of a push that can reuse a pass.

    Each one is the job's whole matrix row, which the job checks.
    """
    for row in expand_matrix(job_matrix(coverage_only=False)):
        if not calibration_row(row):
            label = f"{row['mem_config']}/{row['shard']['name']}"
            yield "test-verilator", label, row
    for row in aperture_matrix()["include"]:
        yield "test-pa-width", f"{row['capacity_gib']}/{row['shard']['name']}", row
    for job in (
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
    ):
        for index, row in enumerate(expand_matrix(jobs[job]["strategy"]["matrix"])):
            yield job, str(index), row
    for row in expand_matrix(jobs["test-testrig-vector"]["strategy"]["matrix"]):
        yield "test-testrig-vector", f"{row['vlen']}/{row['shard']}", row
    for row in vectors:
        yield "test-rvv", f"{row['vlen']}-{row['mode']}-{row['part']}", row


def keyed_row(job: str, row: dict, index: int) -> dict:
    """Return the part of a matrix row that enters its key."""
    if job == "test-verilator":
        # The artifact name does not change what the job simulates.
        return {k: v for k, v in row.items() if k != "artifact_index"}
    # The report finds each vector shard's archive by its index.
    return {**row, "index": index} if job == "test-rvv" else row


def reuse_jobs(jobs: dict[str, Any], vectors: list[dict]) -> list[SimulationJob]:
    """Describe the jobs of a push that can reuse a pass."""
    builds = {(job, label): cases for job, label, cases in cocotb_jobs(jobs)}
    positions: Counter[str] = Counter()
    found = []
    for job, label, row in reuse_rows(jobs, vectors):
        # The aperture rows start the runner for each of their tests. Pytest
        # collects the tests of the Cocotb rows.
        cases = collected_cases(row) if job == "test-verilator" else []
        tests = [case.name for case in cases if not case.skipped]
        if job == "test-pa-width":
            tests = row["tests"]
        found.append(
            SimulationJob(
                job,
                label,
                keyed_row(job, row, positions[job]),
                builds.get((job, label), []),
                {name: TEST_REGISTRY[name] for name in tests},
                frozenset(
                    app_build_directory_name(app)
                    for name in tests
                    if (app := TEST_REGISTRY[name].app_name)
                ),
                collected=tuple(astuple(case) for case in cases),
                skipped={
                    case.name: TEST_REGISTRY[case.name]
                    for case in cases
                    if case.skipped
                },
                matrix=row,
            )
        )
        positions[job] += 1
    return found


def push_vectors() -> list[dict]:
    """Return the vector shards of a push."""
    return rvv_matrix("rotation", 0, "", SLICES)


def key_maker(checkout: Checkout, context: dict[str, Any]) -> KeyMaker:
    """Read the checkout's workflow and registry for the keys of a push."""
    return KeyMaker(checkout, workflow(), context, TEST_REGISTRY)


def reuse_plan(
    vectors: list[dict], context: dict[str, Any], reuse: bool
) -> dict[str, Any]:
    """Return what each job sees, and its key and seed if it can reuse passes."""
    maker = key_maker(Checkout(Path(__file__).resolve().parents[1]), context)
    fresh = [
        f"test-verilator/{row['mem_config']}/{row['shard']['name']}"
        for row in expand_matrix(job_matrix(coverage_only=False))
        if calibration_row(row)
    ]
    jobs = reuse_jobs(maker.workflow["jobs"], vectors)
    return main_plan(maker, jobs, fresh, reuse)


def parse_vectors(value: str) -> list[dict]:
    """Decode the rvv_ci matrix JSON, or treat an empty skipped output as none."""
    if not value.strip():
        return []
    return list(json.loads(value)["include"])


def _bundle_model_jobs(
    job_cases: Iterable[tuple[str, str, list[dict[str, Any]]]],
    *,
    artifact_prefix: str,
    image_root: Path | None = None,
    vectors: Sequence[dict[str, Any]] = (),
    max_builders: int | None = None,
    reserved_builders: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Group shared simulator models into balanced or exact-user builder artifacts."""
    if max_builders is not None and max_builders < 0:
        raise ValueError(f"max_builders must be >= 0, got {max_builders}")
    checkout = Path(__file__).resolve().parents[1]
    configs: dict[str, dict[str, str]] = {}
    native_specs: dict[str, dict[str, Any]] = {}
    consumers: dict[str, dict[str, Any]] = defaultdict(dict)
    counts: Counter[str] = Counter()
    for job, label, cases in job_cases:
        keys: list[str] = []
        for case in cases:
            if "native" in case:
                spec = dict(case["native"])
                key = native_model_key(spec)
                native_specs[key] = spec
                keys.append(key)
                continue
            config = case
            # TestRIG embeds absolute HDL paths in the Verilator arguments.
            # Hash and export the paths seen by both builders and consumers.
            if image_root is not None and image_root != checkout:
                config = {
                    key: value.replace(f"{checkout}/", f"{image_root}/")
                    for key, value in config.items()
                }
            key = group(config)
            configs[key] = config
            keys.append(key)
        # Each native comparison cleans first. Other jobs keep matching builds
        # between cases, including unit benches that only run in their own job.
        counts.update(
            key
            for index, key in enumerate(keys)
            if job == "test-native" or not index or keys[index - 1] != key
        )
        consumers[job][label] = sorted(set(keys))

    producers: list[dict[str, Any]] = [
        {"key": key, "config": config}
        for key, config in configs.items()
        if counts[key] > 1
    ]
    for key, spec in native_specs.items():
        if counts[key] >= 1:
            producers.append({"key": key, "native": spec})
    shared_keys = {str(model["key"]) for model in producers}
    for job, job_rows in consumers.items():
        for label, keys in job_rows.items():
            job_rows[label] = {
                "shared": [key for key in keys if key in shared_keys],
                "local": [key for key in keys if key not in shared_keys],
            }

            if (
                job
                in {"test-verilator", "test-verilator-tier1", "test-verilator-tier3"}
                and "/Real Programs" in label
                and os.environ.get("FROST_LOCAL_SIM_MODEL_CACHE") != "0"
            ):
                local = job_rows[label]["local"]
                eligible = [key for key in local if configs[key]["TOPLEVEL"] == "frost"]
                if eligible:
                    job_rows[label]["lookup"] = [
                        {"key": key, "config": configs[key]}
                        for key in eligible[:CACHE_SLOTS]
                    ]

    # The Spike corner shards each build an assertion-enabled simulator locally.
    if vectors:
        regular_counts = Counter(
            row["vlen"] for row in vectors if row.get("mode") != "corners"
        )
        for width in dict.fromkeys(row["vlen"] for row in vectors):
            count = regular_counts[width]
            key = f"rvv-{width}"
            consumers["test-rvv"][str(width)] = {
                "shared": [key] if count > 1 else [],
                "local": [],
            }
            if count > 1:
                producers.append({"key": key, "vlen": width})

    user_tuples: dict[str, tuple[tuple[str, str], ...]] = {}
    for model in producers:
        mkey = str(model["key"])
        user_tuples[mkey] = tuple(
            (job, label)
            for job, labels in consumers.items()
            for label, request in labels.items()
            if mkey in request["shared"]
        )

    matrix: list[dict[str, Any]] = []
    if max_builders == 0:
        # Rollback mode: emit exact-user-set bundles without batch packing.
        bundles: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = defaultdict(
            list
        )
        for model in producers:
            bundles[user_tuples[str(model["key"])]].append(model)
        for users, models in bundles.items():
            artifact = f"{artifact_prefix}{models[0]['key']}"
            for job, label in users:
                consumers[job][label].setdefault("artifacts", []).append(artifact)
            matrix.append({"artifact": artifact, "models": models})
    else:
        user_sets = {key: frozenset(users) for key, users in user_tuples.items()}
        batches = _pack_model_batches(
            producers,
            user_sets,
            max_builders=max_builders,
            reserved_builders=reserved_builders,
        )
        for models in batches:
            artifact = _batch_artifact_name(artifact_prefix, models)
            batch_users: list[tuple[str, str]] = []
            seen_users: set[tuple[str, str]] = set()
            for model in models:
                for user in user_tuples[str(model["key"])]:
                    if user not in seen_users:
                        seen_users.add(user)
                        batch_users.append(user)
            for job, label in batch_users:
                consumers[job][label].setdefault("artifacts", []).append(artifact)
            matrix.append({"artifact": artifact, "models": models})

    distinct_models = [{"key": key, "config": configs[key]} for key in sorted(configs)]
    return matrix, dict(consumers), distinct_models


def plan_secondary(
    profiles: Sequence[ConfigProfile] = PROFILES,
    *,
    image_root: Path | None = None,
    max_builders: int | None = None,
) -> dict[str, Any]:
    """Plan Tier-1 secondary regression and Tier-2 elaboration outputs."""
    validate_profiles(profiles)
    t1 = secondary_profile(profiles)
    t2 = tier2_profiles(profiles)

    t2_rows = [
        {
            "config_profile": profile.name,
            "display_name": profile.display_name,
            "elab_top": profile.elab_top,
            "verilator_extra_args": profile_verilator_args(profile),
            "slang_defines": " ".join(profile.slang_defines).strip(),
            "profile_env": dict(profile.env),
        }
        for profile in t2
    ]
    tier2_matrix: dict[str, Any] = {"include": t2_rows} if t2_rows else {}

    if t1 is None:
        return {
            "tier1_active": False,
            "tier1_profile": "",
            "tier1_identity_check": False,
            "tier1_verilator_matrix": {},
            "tier1_testrig_matrix": {},
            "tier1_unit_matrix": {},
            "tier1_sim_matrix": {},
            "tier1_testrig_sim_matrix": {},
            "tier1_sim_consumers": {},
            "tier1_model_configs": {},
            "tier2_matrix": tier2_matrix,
        }

    t1_verilator = tier1_matrix(t1)
    t1_extra = profile_verilator_args(t1)
    t1_env = dict(t1.env)
    t1_sail = t1_env.get("FROST_SAIL_RISCV_SIM", "")
    t1_testrig_rows = [
        {
            "shard": shard,
            "coverage": 0,
            "config_profile": t1.name,
            "verilator_extra_args": t1_extra,
            "profile_env": t1_env,
            "sail_sim": t1_sail,
            "sail_config": t1.sail_config,
        }
        for shard in (1, 2, 3, 4)
    ]
    t1_unit_rows = (
        [
            {
                "config_profile": t1.name,
                "verilator_extra_args": t1_extra,
                "profile_env": t1_env,
                "pytest_mark": t1.tier1_unit_mark,
            }
        ]
        if t1.tier1_unit_mark
        else []
    )

    plain_env = {
        "FROST_RANDOM_START": "1",
        "FROST_COVERAGE": "0",
        "FROST_COVERAGE_TOGGLE": "0",
    }
    program_jobs = [
        (
            "test-verilator-tier1",
            f"{row['mem_config']}/{row['shard']['name']}",
            [
                plan_case_for(
                    name,
                    TEST_REGISTRY[name],
                    {
                        **plain_env,
                        "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
                    },
                    profile=t1,
                )
                for name in registry_tests(row)
            ],
        )
        for row in sorted(
            t1_verilator["include"], key=lambda item: item["artifact_index"]
        )
    ]
    testrig_env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
    testrig_jobs = []
    for row in t1_testrig_rows:
        cases = [
            config_for(
                simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None),
                testrig_env,
                profile=t1,
            )
        ]
        if row["shard"] == 1:
            cases.append(
                config_for(
                    simulator_config(
                        DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                        None,
                        wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                    ),
                    testrig_env,
                    profile=t1,
                )
            )
        testrig_jobs.append(("test-testrig-tier1", str(row["shard"]), cases))

    prefix = f"sim-t1-{t1.name}-"
    tr_matrix, tr_consumers, _ = _bundle_model_jobs(
        testrig_jobs,
        artifact_prefix=prefix,
        image_root=image_root,
        max_builders=max_builders,
    )
    prog_matrix, prog_consumers, prog_distinct = _bundle_model_jobs(
        program_jobs,
        artifact_prefix=prefix,
        image_root=image_root,
        max_builders=max_builders,
        reserved_builders=len(tr_matrix),
    )

    t1_apps = sorted(
        {
            app_build_directory_name(app)
            for row in t1_verilator["include"]
            for name in registry_tests(row)
            if (app := TEST_REGISTRY[name].app_name)
        }
    )
    t1_tests = sorted(
        {name for row in t1_verilator["include"] for name in registry_tests(row)}
    )
    combined_sim = [*prog_matrix, *tr_matrix]
    return {
        "tier1_active": True,
        "tier1_profile": t1.name,
        "tier1_identity_check": t1.identity_check,
        "tier1_verilator_matrix": t1_verilator if t1_verilator["include"] else {},
        "tier1_testrig_matrix": {"include": t1_testrig_rows},
        "tier1_unit_matrix": {"include": t1_unit_rows} if t1_unit_rows else {},
        "tier1_sim_matrix": {"include": combined_sim} if combined_sim else {},
        "tier1_testrig_sim_matrix": {"include": tr_matrix} if tr_matrix else {},
        "tier1_sim_consumers": {**prog_consumers, **tr_consumers},
        "tier1_model_configs": {
            "models": prog_distinct,
            "apps": t1_apps,
            "tests": t1_tests,
        },
        "tier2_matrix": tier2_matrix,
    }


def plan_tier3(
    profiles: Sequence[ConfigProfile] = PROFILES,
    *,
    config_profile: str = "all",
    include_purecap: bool = True,
    image_root: Path | None = None,
    max_builders: int | None = None,
) -> dict[str, Any]:
    """Plan the standalone weekly/manual Tier-3 and Tier-2 sweep matrices."""
    validate_profiles(profiles)
    selected = config_profile.strip() or "all"
    if selected == "all":
        scalar_profiles = [p for p in enabled_profiles(profiles) if p.tier == 1]
        purecap_profiles = (
            [p for p in enabled_profiles(profiles) if p.tier == 2]
            if include_purecap
            else []
        )
    else:
        chosen = resolve_profile(selected, profiles=profiles)
        if chosen.tier == 2:
            scalar_profiles = []
            purecap_profiles = [chosen] if include_purecap else []
        else:
            scalar_profiles = [chosen]
            purecap_profiles = []

    jobs = workflow_jobs()
    tier0_arch = list(expand_matrix(jobs["test-arch-compliance"]["strategy"]["matrix"]))
    tier0_riscv_tests = list(
        expand_matrix(jobs["test-riscv-tests"]["strategy"]["matrix"])
    )
    tier0_riscv_bench = list(
        expand_matrix(jobs["test-riscv-benchmarks"]["strategy"]["matrix"])
    )
    tier0_riscv_torture = list(
        expand_matrix(jobs["test-riscv-torture"]["strategy"]["matrix"])
    )
    tier0_testrig = list(expand_matrix(jobs["test-testrig"]["strategy"]["matrix"]))

    verilator_rows: list[dict[str, Any]] = []
    pa_width_rows: list[dict[str, Any]] = []
    arch_rows: list[dict[str, Any]] = []
    riscv_rows: list[dict[str, Any]] = []
    testrig_rows: list[dict[str, Any]] = []
    sim_matrix: list[dict[str, Any]] = []
    sim_consumers: dict[str, dict[str, Any]] = defaultdict(dict)

    default_program = CocotbRunConfig("cocotb_tests.test_real_program", "frost")
    zfa_h_program = CocotbRunConfig(
        "cocotb_tests.test_real_program",
        "frost",
        verilator_extra_args=X3_VECTOR_ARGS,
    )

    for profile in scalar_profiles:
        extra = profile_verilator_args(profile)
        p_env = dict(profile.env)
        sail = p_env.get("FROST_SAIL_RISCV_SIM", "")
        profile_job_cases: list[tuple[str, str, list[dict[str, Any]]]] = []

        # 1. Tier-3 Verilator (BRAM scalar + DDR scalar + non-empty unit shards)
        t3_verilator = tier3_matrix(profile)["include"]
        verilator_rows.extend(t3_verilator)
        for row in sorted(t3_verilator, key=lambda item: item["artifact_index"]):
            tier, shard = row["mem_config"], row["shard"]
            unit = shard["name"].startswith("Unit Tests")
            covered = tier in shard["coverage"]
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(int(covered)),
                "FROST_COVERAGE_TOGGLE": str(int(unit)),
                "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
            }
            profile_job_cases.append(
                (
                    "test-verilator-tier3",
                    f"{profile.name}/{tier}/{shard['name']}",
                    [
                        plan_case_for(name, TEST_REGISTRY[name], env, profile=profile)
                        for name in registry_tests(row)
                    ],
                )
            )

        # 2. Tier-3 PA boundary aperture rows (15 rows)
        for row in aperture_matrix(sweep=False)["include"]:
            capacity, shard = row["capacity_gib"], row["shard"]
            pa_width_rows.append(
                {
                    **row,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": str(int(shard["name"] != "Unit boundaries")),
                "FROST_COVERAGE": str(int(capacity in shard["coverage"])),
                "SIM_FAST_MAINT": str(
                    int((capacity, shard["name"]) != (1, "Bare access"))
                ),
            }
            profile_job_cases.append(
                (
                    "test-pa-width-tier3",
                    f"{profile.name}/{capacity}/{shard['name']}",
                    [
                        config_for(TEST_REGISTRY[name], env, profile=profile)
                        for name in row["tests"]
                    ],
                )
            )

        # 3. Tier-3 Architecture compliance (10 scalar rows; 11 if supports_vector)
        filtered_arch = [
            row
            for row in tier0_arch
            if profile.supports_vector or row.get("extensions") != "Zfa_H"
        ]
        for idx, row in enumerate(filtered_arch):
            arch_rows.append(
                {
                    **row,
                    "row_index": idx,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            cfg = zfa_h_program if row.get("extensions") == "Zfa_H" else default_program
            profile_job_cases.append(
                (
                    "test-arch-tier3",
                    f"{profile.name}/{idx}",
                    [config_for(cfg, env, profile=profile)],
                )
            )

        # 4. Tier-3 riscv-tests (5) + benchmarks (4) + torture (3) = 12 rows
        combined_riscv = [
            *[
                {
                    **row,
                    "kind": "tests",
                    "display": f"riscv-tests ({row.get('label') or row['suites']} / {row['mem_config']} / {row['env']})",
                }
                for row in tier0_riscv_tests
            ],
            *[
                {
                    **row,
                    "kind": "benchmarks",
                    "coverage": 0,
                    "display": f"riscv-benchmarks ({row['benchmarks']} / {row['mem_config']})",
                }
                for row in tier0_riscv_bench
            ],
            *[
                {
                    **row,
                    "kind": "torture",
                    "display": f"riscv-torture ({row['mem_config']}{' / paged' if row.get('paged') else ''})",
                }
                for row in tier0_riscv_torture
            ],
        ]
        for idx, row in enumerate(combined_riscv):
            riscv_rows.append(
                {
                    **row,
                    "row_index": idx,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            profile_job_cases.append(
                (
                    "test-riscv-tier3",
                    f"{profile.name}/{idx}",
                    [config_for(default_program, env, profile=profile)],
                )
            )

        # 5. Tier-3 scalar TestRIG (4 shards, 3 covered, base + shard-1 wfi)
        for row in tier0_testrig:
            testrig_rows.append(
                {
                    **row,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                    "sail_sim": sail,
                    "sail_config": profile.sail_config,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row["coverage"]),
            }
            cases = [
                config_for(
                    simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None),
                    env,
                    profile=profile,
                )
            ]
            if row["shard"] == 1:
                cases.append(
                    config_for(
                        simulator_config(
                            DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                            None,
                            wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                        ),
                        env,
                        profile=profile,
                    )
                )
            profile_job_cases.append(
                ("test-testrig-tier3", f"{profile.name}/{row['shard']}", cases)
            )

        p_matrix, p_consumers, _ = _bundle_model_jobs(
            profile_job_cases,
            artifact_prefix=f"sim-t3-{profile.name}-",
            image_root=image_root,
            max_builders=max_builders,
            reserved_builders=len(sim_matrix),
        )
        sim_matrix.extend(p_matrix)
        for job_name, labels in p_consumers.items():
            sim_consumers[job_name].update(labels)

    tier2_weekly_rows = [
        {
            "config_profile": profile.name,
            "display_name": profile.display_name,
            "elab_top": profile.elab_top,
            "verilator_extra_args": profile_verilator_args(profile),
            "slang_defines": " ".join(profile.slang_defines).strip(),
            "profile_env": dict(profile.env),
            "software_abi": profile.software_abi,
            "sail_sim": dict(profile.env).get("FROST_SAIL_RISCV_SIM", ""),
            "sail_config": profile.sail_config,
        }
        for profile in purecap_profiles
    ]
    profile_rows = [
        {"config_profile": profile.name, "display_name": profile.display_name}
        for profile in scalar_profiles
    ]

    return {
        "tier3_active": bool(scalar_profiles or purecap_profiles),
        "tier3_sim_matrix": {"include": sim_matrix} if sim_matrix else {},
        "tier3_sim_consumers": dict(sim_consumers),
        "tier3_verilator_matrix": {"include": verilator_rows} if verilator_rows else {},
        "tier3_pa_width_matrix": {"include": pa_width_rows} if pa_width_rows else {},
        "tier3_arch_matrix": {"include": arch_rows} if arch_rows else {},
        "tier3_riscv_matrix": {"include": riscv_rows} if riscv_rows else {},
        "tier3_testrig_matrix": {"include": testrig_rows} if testrig_rows else {},
        "tier2_weekly_matrix": (
            {"include": tier2_weekly_rows} if tier2_weekly_rows else {}
        ),
        "tier3_profiles": {"include": profile_rows} if profile_rows else {},
    }


def _report_job_costs(matrix: dict[str, Any]) -> None:
    """Keep diagnostics separate from the workflow's key=value output."""
    if rows := matrix.get("include"):
        print(
            "Ordinary simulation estimates (whole shards, alternative totals):",
            json.dumps(profile_job_costs(rows), sort_keys=True),
            file=sys.stderr,
        )


def _emit_github_outputs(values: Iterable[tuple[str, Any]]) -> None:
    """Print GitHub Actions key=value output lines with compact JSON for objects."""
    for name, value in values:
        if isinstance(value, bool):
            encoded = "true" if value else "false"
        elif isinstance(value, str):
            encoded = value
        else:
            encoded = json.dumps(value, separators=(",", ":"))
        print(f"{name}={encoded}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--secondary",
        action="store_true",
        help="Plan Tier-1 secondary and Tier-2 elaboration outputs",
    )
    mode.add_argument(
        "--tier3",
        action="store_true",
        help="Plan standalone weekly/manual Tier-3 and Tier-2 sweep outputs",
    )
    parser.add_argument("--full", choices=["true", "false"], default=None)
    parser.add_argument("--toggle", choices=["true", "false"], default="false")
    parser.add_argument("--event", default="push")
    parser.add_argument("--vectors", default="")
    parser.add_argument("--pa-width-sweep", choices=["true", "false"], default="false")
    parser.add_argument(
        "--image-root", type=Path, help="Checkout path in the build image"
    )
    parser.add_argument(
        "--reuse",
        choices=["true", "false"],
        default="false",
        help="Reuse main's passes",
    )
    parser.add_argument("--tools-id", default="")
    parser.add_argument("--main-lifetime", default="")
    parser.add_argument("--main-block", default="")
    parser.add_argument(
        "--config-profile",
        default="all",
        help="Target profile slug or 'all' for --tier3",
    )
    parser.add_argument(
        "--include-purecap",
        choices=["true", "false"],
        default="true",
        help="Include enabled Tier-2 purecap profiles for --tier3",
    )
    parser.add_argument(
        "--max-builders",
        type=int,
        default=None,
        help="Cap builder batches (0 disables batching for rollback)",
    )
    args = parser.parse_args()
    max_builders = resolve_max_builders(args.max_builders)
    if args.secondary:
        planned_secondary = plan_secondary(
            image_root=args.image_root, max_builders=max_builders
        )
        _report_job_costs(planned_secondary["tier1_verilator_matrix"])
        _emit_github_outputs(planned_secondary.items())
    elif args.tier3:
        planned_tier3 = plan_tier3(
            config_profile=args.config_profile,
            include_purecap=args.include_purecap == "true",
            image_root=args.image_root,
            max_builders=max_builders,
        )
        _report_job_costs(planned_tier3["tier3_verilator_matrix"])
        _emit_github_outputs(planned_tier3.items())
    else:
        if args.full is None:
            parser.error("--full is required unless --secondary or --tier3 is set")
        pa_width_sweep = (
            args.full == "true"
            and args.event == "workflow_dispatch"
            and args.toggle == "false"
            and args.pa_width_sweep == "true"
        )
        matrix, consumers = plan(
            args.full == "true",
            parse_vectors(args.vectors),
            toggle=args.toggle == "true",
            event=args.event,
            pa_width_sweep=pa_width_sweep,
            image_root=args.image_root,
            max_builders=max_builders,
        )
        keys: dict[str, Any] = {"planned": False, "enabled": False}
        reuse = args.reuse == "true"
        if reuse and (args.event != "push" or args.full != "true"):
            parser.error("--reuse applies only to a push that runs the full set")
        if args.full == "true" and args.event in ("push", "pull_request"):
            # The jobs of a pull request see the same files as those of main.
            context = push_context(
                *(
                    (args.tools_id, args.main_lifetime, args.main_block)
                    if reuse
                    else ("none", "none", "0")
                )
            )
            keys = reuse_plan(parse_vectors(args.vectors), context, reuse)
        for name, value in (
            ("pa_width_matrix", aperture_matrix(sweep=pa_width_sweep)),
            ("sim_matrix", {"include": matrix} if matrix else {}),
            ("sim_consumers", consumers),
            ("sim_keys", keys),
        ):
            print(f"{name}=" + json.dumps(value, separators=(",", ":")))
