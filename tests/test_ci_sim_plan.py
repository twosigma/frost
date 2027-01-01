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

"""Host unit tests for tiered multi-configuration simulation planning."""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
from typing import Any

import pytest

import ci_config
from ci_matrix import expand_matrix, workflow_jobs
import ci_sim_models as models
import ci_sim_plan
import ci_verilator
from test_run_cocotb import TEST_REGISTRY, CocotbRunner
from test_testrig import DEFAULT_DDR_CAPACITY_LOG2_BYTES, simulator_config, wfi


@pytest.mark.parametrize(
    "parameter_name", ["REAL_PROGRAM_TEST_PARAMS", "UNIT_TEST_PARAMS"]
)
def test_collection_cache_detects_in_place_parameter_changes(
    parameter_name: str,
) -> None:
    """A second selection must see additions even when the list identity stays fixed."""
    name = "synthetic_collection_case"
    row = {
        "mem_config": "bram",
        "shard": {"pytest_mark": "cocotb", "pytest_filter": name},
    }
    assert ci_sim_plan.registry_tests(row) == []
    params = {
        "REAL_PROGRAM_TEST_PARAMS": ci_sim_plan.REAL_PROGRAM_TEST_PARAMS,
        "UNIT_TEST_PARAMS": ci_sim_plan.UNIT_TEST_PARAMS,
    }[parameter_name]
    params.append(pytest.param(name, id=name))
    try:
        assert ci_sim_plan.registry_tests(row) == [name]
    finally:
        params.pop()
    assert ci_sim_plan.registry_tests(row) == []


def test_collection_cache_detects_in_place_ddr_exclusion() -> None:
    """Changing DDR eligibility invalidates a cached selection."""
    row = {
        "mem_config": "ddr",
        "shard": {"pytest_mark": "cocotb", "pytest_filter": "[hello_world]"},
    }
    assert ci_sim_plan.registry_tests(row) == ["hello_world"]
    ci_sim_plan.DDR_TIER_EXCLUDE.add("hello_world")
    try:
        assert ci_sim_plan.registry_tests(row) == []
    finally:
        ci_sim_plan.DDR_TIER_EXCLUDE.remove("hello_world")
    assert ci_sim_plan.registry_tests(row) == ["hello_world"]


def test_collection_cache_does_not_share_mark_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's mark edits belong to that one selection."""
    row = {
        "mem_config": "bram",
        "shard": {
            "pytest_mark": "cocotb_real_program",
            "pytest_filter": "[hello_world]",
        },
    }
    (first,) = ci_sim_plan.collected_cases(row)
    (_, _, kwargs), *_ = first.marks
    monkeypatch.setitem(kwargs, "changed_by_caller", True)
    (second,) = ci_sim_plan.collected_cases(row)
    assert all("changed_by_caller" not in kwargs for _, _, kwargs in second.marks)


def _synthetic_stage1_profiles(
    *, supports_vector: bool = False
) -> tuple[ci_config.ConfigProfile, ...]:
    return (
        ci_config.ConfigProfile(
            name="non-rvy",
            display_name="non-RVY",
            tier=0,
            enabled=True,
            env=(("FROST_RVY", "0"),),
            supports_vector=True,
        ),
        ci_config.ConfigProfile(
            name="rvy-hybrid",
            display_name="RVY hybrid",
            tier=1,
            enabled=True,
            verilator_extra_args=("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"),
            env=(("FROST_SAIL_RISCV_SIM", "cheri_sail_riscv_sim"),),
            supports_vector=supports_vector,
            tier1_unit_mark="cocotb_unit_rvy",
            identity_check=True,
        ),
        ci_config.ConfigProfile(
            name="rvy-purecap",
            display_name="RVY purecap",
            tier=2,
            enabled=True,
            verilator_extra_args=(
                "+define+FROST_RVY=1",
                "+define+FROST_RVY_HYBRID=1",
                "-GVECTOR=0",
            ),
            slang_defines=("FROST_RVY=1", "FROST_RVY_HYBRID=1"),
            supports_vector=False,
            software_abi="rv64y_purecap",
        ),
    )


def test_tier0_plan_invariants_and_inactive_secondary_tiers() -> None:
    """The default plan keeps shared and local builds disjoint with secondary tiers inactive."""
    jobs = workflow_jobs()
    vectors = ci_sim_plan.push_vectors()
    producers, consumers = ci_sim_plan.plan(
        True, vectors, toggle=False, event="push", image_root=Path("/workspace")
    )
    assert producers
    artifact_keys: dict[str, set[str]] = {}
    for bundle in producers:
        artifact = bundle["artifact"]
        assert artifact.startswith("sim-")
        assert not artifact.startswith(("sim-t1-", "sim-t3-"))
        assert bundle["models"]
        artifact_keys[artifact] = {model["key"] for model in bundle["models"]}
    shared_keys = {key for keys in artifact_keys.values() for key in keys}
    shared_models = sum(len(bundle["models"]) for bundle in producers)
    assert shared_models == len(shared_keys) > 0
    distinct_local = {
        key
        for job_rows in consumers.values()
        for selection in job_rows.values()
        for key in selection["local"]
    }
    assert distinct_local
    assert shared_keys.isdisjoint(distinct_local)
    for job_rows in consumers.values():
        for selection in job_rows.values():
            req_shared = set(selection["shared"])
            assert req_shared <= shared_keys
            expected_artifacts = {
                artifact
                for artifact, keys in artifact_keys.items()
                if keys & req_shared
            }
            assert set(selection.get("artifacts", ())) == expected_artifacts

    # Tier-0 default profile matches profile=None verbatim.
    base_env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
    assert ci_sim_plan.config_for(
        TEST_REGISTRY["coremark"], base_env
    ) == ci_sim_plan.config_for(
        TEST_REGISTRY["coremark"], base_env, profile=ci_config.default_profile()
    )

    # Tier-0 reuse jobs include only Tier-0 simulation matrices, never secondary jobs.
    reuse = ci_sim_plan.reuse_jobs(jobs, vectors)
    secondary_job_names = {
        "plan-configs",
        "check-config-identity",
        "build-sim-models-secondary",
        "test-verilator-tier1",
        "test-testrig-tier1",
        "record-config-identity",
        "test-rvy-unit",
        "test-purecap-elab",
    }
    assert all(job.job not in secondary_job_names for job in reuse)
    expected_verilator_reuse = sum(
        1
        for row in expand_matrix(ci_verilator.job_matrix(coverage_only=False))
        if not ci_sim_plan.calibration_row(row)
    )
    expected_reuse_total = (
        expected_verilator_reuse
        + len(ci_verilator.aperture_matrix()["include"])
        + sum(
            len(list(expand_matrix(jobs[name]["strategy"]["matrix"])))
            for name in (
                "test-arch-compliance",
                "test-riscv-tests",
                "test-riscv-benchmarks",
                "test-riscv-torture",
                "test-testrig-vector",
            )
        )
        + len(vectors)
    )
    assert len(reuse) == expected_reuse_total

    secondary = ci_sim_plan.plan_secondary(image_root=Path("/workspace"))
    assert secondary["tier1_active"] is False
    assert secondary["tier1_profile"] == ""
    assert secondary["tier1_identity_check"] is False
    for field in (
        "tier1_verilator_matrix",
        "tier1_testrig_matrix",
        "tier1_unit_matrix",
        "tier1_sim_matrix",
        "tier1_testrig_sim_matrix",
        "tier1_sim_consumers",
        "tier1_model_configs",
        "tier2_matrix",
    ):
        assert secondary[field] == {}, field

    tier3 = ci_sim_plan.plan_tier3(image_root=Path("/workspace"))
    assert tier3["tier3_active"] is False
    for field in (
        "tier3_sim_matrix",
        "tier3_sim_consumers",
        "tier3_verilator_matrix",
        "tier3_pa_width_matrix",
        "tier3_arch_matrix",
        "tier3_riscv_matrix",
        "tier3_testrig_matrix",
        "tier2_weekly_matrix",
        "tier3_profiles",
    ):
        assert tier3[field] == {}, field


def _assert_tier1_model_accounting(
    sec: dict[str, Any],
    profile: ci_config.ConfigProfile,
    expected_rows: list[dict[str, Any]],
    *,
    image_root: Path,
) -> dict[str, dict[str, str]]:
    """Independently verify Tier-1 identity, consumer, and artifact model maps."""
    checkout = Path(__file__).resolve().parents[1]
    plain_env = {
        "FROST_RANDOM_START": "1",
        "FROST_COVERAGE": "0",
        "FROST_COVERAGE_TOGGLE": "0",
    }

    def normalize(cfg: dict[str, str]) -> dict[str, str]:
        if image_root == checkout:
            return cfg
        return {
            key: value.replace(f"{checkout}/", f"{image_root}/")
            for key, value in cfg.items()
        }

    expected_configs: dict[str, dict[str, str]] = {}
    expected_native: dict[str, dict[str, Any]] = {}
    expected_row_keys: dict[str, set[str]] = {}
    counts: Counter[str] = Counter()
    for row in expected_rows:
        label = f"{row['mem_config']}/{row['shard']['name']}"
        row_env = {
            **plain_env,
            "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
        }
        row_seq: list[str] = []
        for name in ci_sim_plan.registry_tests(row):
            case = ci_sim_plan.plan_case_for(
                name, TEST_REGISTRY[name], row_env, profile=profile
            )
            if "native" in case:
                spec = dict(case["native"])
                key = ci_sim_plan.native_model_key(spec)
                expected_native[key] = spec
            else:
                cfg = normalize(case)
                key = models.group(cfg)
                expected_configs[key] = cfg
            row_seq.append(key)
        counts.update(
            key for idx, key in enumerate(row_seq) if not idx or row_seq[idx - 1] != key
        )
        expected_row_keys[label] = set(row_seq)

    expected_shared = {
        key
        for key, count in counts.items()
        if (key in expected_native and count >= 1)
        or (key in expected_configs and count > 1)
    }
    expected_local = {
        key for key, count in counts.items() if key in expected_configs and count == 1
    }
    assert expected_shared and expected_local
    assert expected_shared.isdisjoint(expected_local)
    assert expected_shared | expected_local == (
        set(expected_configs) | set(expected_native)
    )

    # Identity model list must match independently derived cocotb config map 1:1.
    identity_entries = sec["tier1_model_configs"]["models"]
    identity_models = {entry["key"]: entry["config"] for entry in identity_entries}
    assert len(identity_models) == len(identity_entries)
    assert identity_models == expected_configs

    # TestRIG base/wfi model configs independently verified against simulator_config().
    testrig_env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
    expected_tr_base = normalize(
        ci_sim_plan.config_for(
            simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None),
            testrig_env,
            profile=profile,
        )
    )
    expected_tr_base_key = models.group(expected_tr_base)
    expected_tr_wfi = normalize(
        ci_sim_plan.config_for(
            simulator_config(
                DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                None,
                wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
            ),
            testrig_env,
            profile=profile,
        )
    )
    expected_tr_wfi_key = models.group(expected_tr_wfi)
    assert expected_tr_base_key != expected_tr_wfi_key

    tr_bundles = sec["tier1_testrig_sim_matrix"]["include"]
    all_bundles = sec["tier1_sim_matrix"]["include"]
    assert len(tr_bundles) == 1
    assert tr_bundles[0]["models"] == [
        {"key": expected_tr_base_key, "config": expected_tr_base}
    ]
    tr_artifact = tr_bundles[0]["artifact"]
    assert [b for b in all_bundles if b["artifact"] == tr_artifact] == tr_bundles, (
        "combined Tier-1 TestRIG bundle differs from the TestRIG-only bundle"
    )
    prog_bundles = [b for b in all_bundles if b["artifact"] != tr_artifact]
    assert len(prog_bundles) + len(tr_bundles) == len(all_bundles)

    artifact_models: dict[str, dict[str, dict[str, Any]]] = {}
    for bundle in prog_bundles:
        art = bundle["artifact"]
        assert art not in artifact_models
        m_map = {
            m["key"]: (m["native"] if "native" in m else m["config"])
            for m in bundle["models"]
        }
        assert len(m_map) == len(bundle["models"])
        artifact_models[art] = m_map
    bundled_keys = {k for m_map in artifact_models.values() for k in m_map}
    assert bundled_keys == expected_shared
    for m_map in artifact_models.values():
        for key, payload in m_map.items():
            if key in expected_native:
                assert payload == expected_native[key]
            else:
                assert payload == expected_configs[key]

    # Per-shard DDR consumers must match exact derived shared/local/artifact sets.
    prog_consumers = sec["tier1_sim_consumers"]["test-verilator-tier1"]
    assert set(prog_consumers) == set(expected_row_keys)
    for label, row_keys in expected_row_keys.items():
        sel = prog_consumers[label]
        sel_shared = set(sel["shared"])
        sel_local = set(sel["local"])
        assert sel_shared.isdisjoint(sel_local)
        assert sel_shared == (row_keys & expected_shared), label
        assert sel_local == (row_keys & expected_local), label
        expected_arts = {
            art for art, m_map in artifact_models.items() if set(m_map) & sel_shared
        }
        assert set(sel.get("artifacts", ())) == expected_arts, label
        covered_shared = {
            key for art in sel.get("artifacts", ()) for key in artifact_models[art]
        }
        assert sel_shared <= covered_shared, label
        assert all(
            set(artifact_models[art]) & sel_shared for art in sel.get("artifacts", ())
        ), label

    # TestRIG consumers: 4 shards share base model; shard 1 adds local wfi model.
    tr_consumers = sec["tier1_sim_consumers"]["test-testrig-tier1"]
    assert set(tr_consumers) == {"1", "2", "3", "4"}
    assert tr_consumers["1"]["shared"] == [expected_tr_base_key]
    assert tr_consumers["1"]["local"] == [expected_tr_wfi_key]
    assert tr_consumers["1"]["artifacts"] == [tr_artifact]
    for shard in ("2", "3", "4"):
        assert tr_consumers[shard]["shared"] == [expected_tr_base_key]
        assert tr_consumers[shard]["local"] == []
        assert tr_consumers[shard]["artifacts"] == [tr_artifact]

    return expected_configs


def test_tier1_matrix_selects_strict_scalar_and_full_ddr_rows() -> None:
    """Tier-1 respects supports_vector on DDR rows and plans TestRIG wfi models."""
    image_root = Path("/workspace")
    base_rows = ci_verilator.job_matrix(coverage_only=False)["include"]
    expected_ddr_vec = [
        row
        for row in base_rows
        if row["mem_config"] == "ddr" and "vector" not in row["shard"]["name"].lower()
    ]
    expected_ddr_scalar = [
        row for row in expected_ddr_vec if not ci_verilator.row_uses_vector(row)
    ]

    stage1_scalar = _synthetic_stage1_profiles(supports_vector=False)
    scalar_profile = ci_config.secondary_profile(stage1_scalar)
    assert scalar_profile is not None
    sec_scalar = ci_sim_plan.plan_secondary(stage1_scalar, image_root=image_root)
    assert sec_scalar["tier1_active"] is True
    assert sec_scalar["tier1_profile"] == "rvy-hybrid"
    assert sec_scalar["tier1_identity_check"] is True

    rows_scalar = sec_scalar["tier1_verilator_matrix"]["include"]
    assert rows_scalar
    assert [row["shard"]["name"] for row in rows_scalar] == [
        row["shard"]["name"] for row in expected_ddr_scalar
    ]
    assert all(row["mem_config"] == "ddr" for row in rows_scalar)
    assert all(row["shard"]["coverage"] == [] for row in rows_scalar)
    assert all("calibration_test" not in row["shard"] for row in rows_scalar)
    assert "Real Programs (RVA23 privilege properties)" not in {
        row["shard"]["name"] for row in rows_scalar
    }
    tests_scalar = [
        name for row in rows_scalar for name in ci_sim_plan.registry_tests(row)
    ]
    expected_tests_scalar = [
        name for row in expected_ddr_scalar for name in ci_sim_plan.registry_tests(row)
    ]
    assert tests_scalar == expected_tests_scalar
    assert tests_scalar
    assert all(
        not ci_verilator.test_uses_vector(TEST_REGISTRY[t]) for t in tests_scalar
    )

    # Independently verify every Tier-1 DDR/TestRIG identity, bundle, and consumer model.
    scalar_models = _assert_tier1_model_accounting(
        sec_scalar, scalar_profile, expected_ddr_scalar, image_root=image_root
    )
    tr_artifact = sec_scalar["tier1_testrig_sim_matrix"]["include"][0]["artifact"]
    missing_model = {
        **sec_scalar,
        "tier1_sim_matrix": {
            "include": [
                {**bundle, "models": []}
                if bundle["artifact"] == tr_artifact
                else bundle
                for bundle in sec_scalar["tier1_sim_matrix"]["include"]
            ]
        },
    }
    with pytest.raises(AssertionError, match="combined Tier-1 TestRIG bundle"):
        _assert_tier1_model_accounting(
            missing_model, scalar_profile, expected_ddr_scalar, image_root=image_root
        )

    # Tier-2 elaboration matrix carries profile_env and slang_defines; no dead sail_config.
    assert len(sec_scalar["tier2_matrix"]["include"]) == 1
    t2_row = sec_scalar["tier2_matrix"]["include"][0]
    assert t2_row["config_profile"] == "rvy-purecap"
    assert t2_row["slang_defines"] == "FROST_RVY=1 FROST_RVY_HYBRID=1"
    assert t2_row["profile_env"] == {}
    for row in rows_scalar:
        assert row["profile_env"] == {"FROST_SAIL_RISCV_SIM": "cheri_sail_riscv_sim"}
    for row in sec_scalar["tier1_testrig_matrix"]["include"]:
        assert row["profile_env"] == {"FROST_SAIL_RISCV_SIM": "cheri_sail_riscv_sim"}
        assert row["sail_config"] == scalar_profile.sail_config

    # Step 2 (supports_vector=True): promotes RVA23 privilege properties row & tests.
    stage2 = _synthetic_stage1_profiles(supports_vector=True)
    vec_profile = ci_config.secondary_profile(stage2)
    assert vec_profile is not None
    sec_vec = ci_sim_plan.plan_secondary(stage2, image_root=image_root)
    rows_vec = sec_vec["tier1_verilator_matrix"]["include"]
    assert [row["shard"]["name"] for row in rows_vec] == [
        row["shard"]["name"] for row in expected_ddr_vec
    ]
    assert len(rows_vec) > len(rows_scalar)
    assert "Real Programs (RVA23 privilege properties)" in {
        row["shard"]["name"] for row in rows_vec
    }
    tests_vec = [name for row in rows_vec for name in ci_sim_plan.registry_tests(row)]
    expected_tests_vec = [
        name for row in expected_ddr_vec for name in ci_sim_plan.registry_tests(row)
    ]
    assert tests_vec == expected_tests_vec
    assert len(tests_vec) > len(tests_scalar)
    vec_models = _assert_tier1_model_accounting(
        sec_vec, vec_profile, expected_ddr_vec, image_root=image_root
    )
    assert set(scalar_models) < set(vec_models)


def test_tier3_unit_filter_rewriting_retains_all_scalar_unit_tests() -> None:
    """Tier-3 omits all-vector unit shards, rewrites mixed shards, and gates Zfa_H."""
    jobs = workflow_jobs()
    base_rows = ci_verilator.job_matrix(coverage_only=False)["include"]
    all_unit_rows = [
        row for row in base_rows if row["shard"]["name"].startswith("Unit Tests")
    ]
    base_unit_by_name = {row["shard"]["name"]: row for row in all_unit_rows}
    expected_scalar_unit_shards = [
        row
        for row in all_unit_rows
        if any(
            not ci_verilator.test_uses_vector(TEST_REGISTRY[t])
            for t in ci_sim_plan.registry_tests(row)
        )
    ]
    expected_all_vector_unit_shards = {
        row["shard"]["name"]
        for row in all_unit_rows
        if all(
            ci_verilator.test_uses_vector(TEST_REGISTRY[t])
            for t in ci_sim_plan.registry_tests(row)
        )
    }
    expected_scalar_units = [
        name
        for row in all_unit_rows
        for name in ci_sim_plan.registry_tests(row)
        if not ci_verilator.test_uses_vector(TEST_REGISTRY[name])
    ]
    expected_bram_prog_vec = [
        row
        for row in base_rows
        if row["mem_config"] == "bram"
        and not row["shard"]["name"].startswith("Unit Tests")
        and "vector" not in row["shard"]["name"].lower()
    ]
    expected_bram_prog_scalar = [
        row for row in expected_bram_prog_vec if not ci_verilator.row_uses_vector(row)
    ]
    expected_ddr_prog_vec = [
        row
        for row in base_rows
        if row["mem_config"] == "ddr" and "vector" not in row["shard"]["name"].lower()
    ]
    expected_ddr_prog_scalar = [
        row for row in expected_ddr_prog_vec if not ci_verilator.row_uses_vector(row)
    ]

    stage1 = _synthetic_stage1_profiles(supports_vector=False)
    t3 = ci_sim_plan.plan_tier3(stage1, image_root=Path("/workspace"))
    assert t3["tier3_active"] is True

    v_rows = t3["tier3_verilator_matrix"]["include"]
    unit_rows = [r for r in v_rows if r["shard"]["name"].startswith("Unit Tests")]
    bram_prog = [
        r
        for r in v_rows
        if r["mem_config"] == "bram" and not r["shard"]["name"].startswith("Unit Tests")
    ]
    ddr_prog = [r for r in v_rows if r["mem_config"] == "ddr"]
    assert [r["shard"]["name"] for r in unit_rows] == [
        r["shard"]["name"] for r in expected_scalar_unit_shards
    ]
    assert "Unit Tests J" in expected_all_vector_unit_shards
    assert expected_all_vector_unit_shards.isdisjoint(
        {r["shard"]["name"] for r in unit_rows}
    )
    assert [r["shard"]["name"] for r in bram_prog] == [
        r["shard"]["name"] for r in expected_bram_prog_scalar
    ]
    assert [r["shard"]["name"] for r in ddr_prog] == [
        r["shard"]["name"] for r in expected_ddr_prog_scalar
    ]
    assert len(v_rows) == len(unit_rows) + len(bram_prog) + len(ddr_prog)

    collected_units: list[str] = []
    for row in unit_rows:
        tests = ci_sim_plan.registry_tests(row)
        assert tests, row
        base_tests = ci_sim_plan.registry_tests(base_unit_by_name[row["shard"]["name"]])
        has_vec = any(
            ci_verilator.test_uses_vector(TEST_REGISTRY[t]) for t in base_tests
        )
        if has_vec:
            assert row["shard"]["pytest_filter"].startswith("test_unit and not (")
        else:
            assert row["shard"]["pytest_filter"] == "test_unit"
        collected_units.extend(tests)
    assert collected_units == expected_scalar_units
    assert collected_units
    assert all(
        not ci_verilator.test_uses_vector(TEST_REGISTRY[name])
        for name in collected_units
    )

    tier0_arch = list(expand_matrix(jobs["test-arch-compliance"]["strategy"]["matrix"]))
    expected_arch_scalar = [r for r in tier0_arch if r.get("extensions") != "Zfa_H"]
    arch_rows = t3["tier3_arch_matrix"]["include"]
    assert len(arch_rows) == len(expected_arch_scalar)
    assert all(row.get("extensions") != "Zfa_H" for row in arch_rows)
    assert len(t3["tier3_pa_width_matrix"]["include"]) == len(
        ci_verilator.aperture_matrix(sweep=False)["include"]
    )
    expected_riscv_count = sum(
        len(list(expand_matrix(jobs[name]["strategy"]["matrix"])))
        for name in (
            "test-riscv-tests",
            "test-riscv-benchmarks",
            "test-riscv-torture",
        )
    )
    assert len(t3["tier3_riscv_matrix"]["include"]) == expected_riscv_count
    assert len(t3["tier3_testrig_matrix"]["include"]) == len(
        list(expand_matrix(jobs["test-testrig"]["strategy"]["matrix"]))
    )
    assert all(
        r["sail_config"] == ci_config.DEFAULT_SAIL_CONFIG
        for r in t3["tier3_testrig_matrix"]["include"]
    )
    assert len(t3["tier2_weekly_matrix"]["include"]) == 1
    t2_weekly_row = t3["tier2_weekly_matrix"]["include"][0]
    assert t2_weekly_row["slang_defines"] == "FROST_RVY=1 FROST_RVY_HYBRID=1"
    assert t2_weekly_row["sail_config"] == ci_config.DEFAULT_SAIL_CONFIG
    for key in (
        "tier3_verilator_matrix",
        "tier3_pa_width_matrix",
        "tier3_arch_matrix",
        "tier3_riscv_matrix",
        "tier3_testrig_matrix",
        "tier2_weekly_matrix",
    ):
        assert all("profile_env" in row for row in t3[key]["include"]), key

    # When supports_vector=True, all non-empty unit shards (including Unit Tests J),
    # their exact base unit-test lists, vector-enabled program rows, and Zfa_H are included.
    expected_all_units = [
        name for row in all_unit_rows for name in ci_sim_plan.registry_tests(row)
    ]
    stage2 = _synthetic_stage1_profiles(supports_vector=True)
    t3_vec = ci_sim_plan.plan_tier3(stage2, image_root=Path("/workspace"))
    vec_v_rows = t3_vec["tier3_verilator_matrix"]["include"]
    vec_unit_rows = [
        r for r in vec_v_rows if r["shard"]["name"].startswith("Unit Tests")
    ]
    assert [r["shard"]["name"] for r in vec_unit_rows] == [
        r["shard"]["name"] for r in all_unit_rows
    ]
    assert "Unit Tests J" in {r["shard"]["name"] for r in vec_unit_rows}
    vec_collected_units: list[str] = []
    for row in vec_unit_rows:
        base_row = base_unit_by_name[row["shard"]["name"]]
        row_tests = ci_sim_plan.registry_tests(row)
        base_tests = ci_sim_plan.registry_tests(base_row)
        assert row_tests == base_tests, row["shard"]["name"]
        assert row["shard"]["pytest_filter"] == base_row["shard"]["pytest_filter"]
        vec_collected_units.extend(row_tests)
    assert vec_collected_units == expected_all_units
    assert len(vec_collected_units) > len(collected_units)
    assert len(vec_v_rows) == (
        len(all_unit_rows) + len(expected_bram_prog_vec) + len(expected_ddr_prog_vec)
    )
    assert len(t3_vec["tier3_arch_matrix"]["include"]) == len(tier0_arch)
    assert any(
        row.get("extensions") == "Zfa_H"
        for row in t3_vec["tier3_arch_matrix"]["include"]
    )


def test_registry_keyword_selects_a_marker_on_a_real_program(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword can select a program by an additional marker."""
    monkeypatch.setattr(
        ci_sim_plan,
        "REAL_PROGRAM_TEST_PARAMS",
        [
            pytest.param(
                "hello_world",
                id="hello_world",
                marks=(
                    pytest.mark.skip,
                    pytest.mark.xfail,
                ),
            ),
            pytest.param("coremark", id="coremark", marks=pytest.mark.skip),
        ],
    )
    monkeypatch.setattr(ci_sim_plan, "UNIT_TEST_PARAMS", [])
    row = {
        "mem_config": "bram",
        "shard": {"pytest_mark": "skip", "pytest_filter": "xfail"},
    }
    assert ci_sim_plan.registry_tests(row) == ["hello_world"]


def test_tier3_matrix_drops_empty_unit_shards_in_both_vector_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Genuinely empty unit shards are omitted in both scalar and vector modes."""
    base_units = {
        row["shard"]["name"]: row
        for row in ci_verilator.job_matrix(coverage_only=False)["include"]
        if row["shard"]["name"].startswith("Unit Tests")
    }
    row_g = base_units["Unit Tests G"]
    row_j = base_units["Unit Tests J"]
    empty_row = {
        **row_g,
        "shard": {
            **row_g["shard"],
            "name": "Unit Tests EMPTY",
            "pytest_filter": "test_unit and [no-such-registry-test]",
        },
    }
    assert ci_sim_plan.registry_tests(empty_row) == []
    expected_g_tests = ci_sim_plan.registry_tests(row_g)
    expected_j_tests = ci_sim_plan.registry_tests(row_j)
    assert expected_g_tests and expected_j_tests

    monkeypatch.setattr(
        ci_verilator,
        "job_matrix",
        lambda *, coverage_only=False: {"include": [empty_row, row_g, row_j]},
    )

    scalar_profile = ci_config.ConfigProfile(
        name="rvy-hybrid",
        display_name="RVY hybrid",
        tier=1,
        enabled=True,
        verilator_extra_args=("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"),
        supports_vector=False,
    )
    scalar_rows = ci_verilator.tier3_matrix(scalar_profile)["include"]
    assert [r["shard"]["name"] for r in scalar_rows] == ["Unit Tests G"]
    assert scalar_rows[0]["shard"]["pytest_filter"] == row_g["shard"]["pytest_filter"]
    assert ci_sim_plan.registry_tests(scalar_rows[0]) == expected_g_tests

    vec_profile = ci_config.ConfigProfile(
        name="rvy-hybrid",
        display_name="RVY hybrid",
        tier=1,
        enabled=True,
        verilator_extra_args=("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"),
        supports_vector=True,
    )
    vec_rows = ci_verilator.tier3_matrix(vec_profile)["include"]
    assert [r["shard"]["name"] for r in vec_rows] == ["Unit Tests G", "Unit Tests J"]
    assert vec_rows[0]["shard"]["pytest_filter"] == row_g["shard"]["pytest_filter"]
    assert vec_rows[1]["shard"]["pytest_filter"] == row_j["shard"]["pytest_filter"]
    assert ci_sim_plan.registry_tests(vec_rows[0]) == expected_g_tests
    assert ci_sim_plan.registry_tests(vec_rows[1]) == expected_j_tests


@pytest.mark.parametrize(
    ("profile_args", "profile_env"),
    [
        pytest.param(
            ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), (), id="plusdefine"
        ),
        pytest.param(("-GRVY=1",), (), id="param-g"),
        pytest.param(
            ("-DFROST_RVY=1", "-DFROST_RVY_HYBRID=1", "-GVECTOR=1"),
            (),
            id="mixed-define-g",
        ),
        pytest.param(
            (),
            (("MISALIGNED_HW", "0"),),
            id="env-misaligned-hw-0",
        ),
        pytest.param(
            ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"),
            (("MISALIGNED_HW", "0"), ("SIM_MEM_SIZE_BYTES", "134217728")),
            id="args-plus-tracked-env",
        ),
    ],
)
def test_config_for_matches_runtime_cocotb_runner_argument_order(
    monkeypatch: pytest.MonkeyPatch,
    profile_args: tuple[str, ...],
    profile_env: tuple[tuple[str, str], ...],
) -> None:
    """config_for() matches unmodified CocotbRunner._raw_arguments() across args and env profiles."""
    profile = ci_config.ConfigProfile(
        name="rvy-hybrid",
        display_name="RVY hybrid",
        tier=1,
        enabled=True,
        verilator_extra_args=profile_args,
        env=profile_env,
        supports_vector=True,
    )
    rows = ci_verilator.tier1_matrix(profile)["include"]
    assert rows
    g_tests = 0
    non_g_tests = 0
    base_env = {
        "FROST_RANDOM_START": "1",
        "FROST_COVERAGE": "0",
        "FROST_COVERAGE_TOGGLE": "0",
    }
    profile_arg_str = ci_config.profile_verilator_args(profile)

    # Clear ambient build/seed variables, then export profile_env + base_env +
    # FROST_VERILATOR_EXTRA_ARGS exactly as the workflow jobs do.
    for key in (
        *models.MAKEFILE_BUILD_VARIABLES,
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_DDR_MODEL_SEED",
        "FROST_RANDOM_START_SEED",
        "FROST_RANDOM_START",
        "FROST_SIM_MODELS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FROST_SIM_CXX", models.IMAGE_DEFAULT_SIM_CXX)
    for key, value in (*profile.env, *base_env.items()):
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", profile_arg_str)

    for row in rows:
        for name in ci_sim_plan.registry_tests(row):
            cfg = TEST_REGISTRY[name]
            if any(a.startswith("-G") for a in cfg.verilator_extra_args):
                g_tests += 1
            if any(not a.startswith("-G") for a in cfg.verilator_extra_args):
                non_g_tests += 1

            planned = ci_sim_plan.config_for(cfg, base_env, profile=profile)
            runner = CocotbRunner.from_config(cfg)
            try:
                runtime_env = {
                    **os.environ,
                    "FROST_VERILATOR_EXTRA_ARGS": runner._raw_arguments(),
                }
                runtime_cfg = models.settings(cfg.hdl_toplevel_module, runtime_env)
            finally:
                runner.restore_environment()
            assert models.group(planned) == models.group(runtime_cfg), name
            assert planned == runtime_cfg, name

    assert g_tests >= 52
    assert non_g_tests >= 11

    # Also verify TestRIG base and shard-1 wfi configurations match runtime order.
    for wfi_cycles in (0, wfi.DUT_TIMEOUT_CYCLES):
        tr_cfg = simulator_config(
            DEFAULT_DDR_CAPACITY_LOG2_BYTES, None, wfi_timeout_cycles=wfi_cycles
        )
        planned = ci_sim_plan.config_for(tr_cfg, base_env, profile=profile)
        runner = CocotbRunner.from_config(tr_cfg)
        try:
            runtime_env = {
                **os.environ,
                "FROST_VERILATOR_EXTRA_ARGS": runner._raw_arguments(),
            }
            runtime_cfg = models.settings(tr_cfg.hdl_toplevel_module, runtime_env)
        finally:
            runner.restore_environment()
        assert models.group(planned) == models.group(runtime_cfg)
        assert planned == runtime_cfg


def test_tier1_and_tier3_matrices_stay_below_github_256_job_limit() -> None:
    """Every emitted Tier-1, Tier-2, and Tier-3 matrix stays well under GitHub's 256 cap."""
    profiles = _synthetic_stage1_profiles(supports_vector=True)
    sec = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
    t3 = ci_sim_plan.plan_tier3(profiles, image_root=Path("/workspace"))
    for key in (
        "tier1_verilator_matrix",
        "tier1_testrig_matrix",
        "tier1_unit_matrix",
        "tier1_sim_matrix",
        "tier1_testrig_sim_matrix",
        "tier2_matrix",
    ):
        assert len(sec[key]["include"]) <= 256, key
    for key in (
        "tier3_sim_matrix",
        "tier3_verilator_matrix",
        "tier3_pa_width_matrix",
        "tier3_arch_matrix",
        "tier3_riscv_matrix",
        "tier3_testrig_matrix",
        "tier2_weekly_matrix",
        "tier3_profiles",
    ):
        assert len(t3[key]["include"]) <= 256, key


def test_tier1_and_tier3_bundle_artifacts_never_collide_with_tier0() -> None:
    """Tier-1 (sim-t1-) and Tier-3 (sim-t3-) artifact names are disjoint from Tier-0 (sim-)."""
    profiles = _synthetic_stage1_profiles(supports_vector=False)
    t0_producers, _ = ci_sim_plan.plan(
        True, ci_sim_plan.push_vectors(), event="push", image_root=Path("/workspace")
    )
    sec = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
    t3 = ci_sim_plan.plan_tier3(profiles, image_root=Path("/workspace"))

    t0_names = {b["artifact"] for b in t0_producers}
    t1_names = {b["artifact"] for b in sec["tier1_sim_matrix"]["include"]}
    t3_names = {b["artifact"] for b in t3["tier3_sim_matrix"]["include"]}
    assert all(name.startswith("sim-t1-rvy-hybrid-") for name in t1_names)
    assert all(name.startswith("sim-t3-rvy-hybrid-") for name in t3_names)
    assert t0_names.isdisjoint(t1_names)
    assert t0_names.isdisjoint(t3_names)
    assert t1_names.isdisjoint(t3_names)


def test_profile_model_keys_never_collide_across_configs() -> None:
    """Distinct enabled profiles yield pairwise-disjoint model keys; matching builds share keys."""
    profiles = _synthetic_stage1_profiles(supports_vector=False)
    base_cfg = TEST_REGISTRY["coremark"]
    env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
    keys = {
        p.name: models.group(ci_sim_plan.config_for(base_cfg, env, profile=p))
        for p in profiles
    }
    assert len(set(keys.values())) == len(profiles)

    # Tier 1 and Tier 3 planning the same plain rvy-hybrid build compute identical keys.
    sec = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
    t3 = ci_sim_plan.plan_tier3(profiles, image_root=Path("/workspace"))
    t1_plain_keys = {
        m["key"] for b in sec["tier1_sim_matrix"]["include"] for m in b["models"]
    }
    t3_keys = {m["key"] for b in t3["tier3_sim_matrix"]["include"] for m in b["models"]}
    assert keys["rvy-hybrid"] in t1_plain_keys
    assert keys["rvy-hybrid"] in t3_keys


def test_tier0_batching_consolidates_builders_and_supports_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier-0, Tier-1, and Tier-3 share bounded batch packing with instant rollback."""
    image_root = Path("/workspace")
    vectors = ci_sim_plan.push_vectors()

    batched, batched_consumers = ci_sim_plan.plan(
        True, vectors, toggle=False, event="push", image_root=image_root
    )
    unbatched, unbatched_consumers = ci_sim_plan.plan(
        True,
        vectors,
        toggle=False,
        event="push",
        image_root=image_root,
        max_builders=0,
    )

    # Batching sharply reduces builder jobs while preserving the exact shared model set.
    assert len(batched) <= 18
    assert len(unbatched) >= 40
    assert len(batched) < len(unbatched) // 2

    batched_models = {m["key"]: m for b in batched for m in b["models"]}
    unbatched_models = {m["key"]: m for b in unbatched for m in b["models"]}
    assert batched_models == unbatched_models

    # Every batch respects the per-model cache slot cap and naming rules.
    rvv_batches = []
    for entry in batched:
        art = entry["artifact"]
        mods = entry["models"]
        assert 1 <= len(mods) <= ci_sim_plan.MAX_BATCH_MODELS
        if len(mods) == 1:
            assert art == f"sim-{mods[0]['key']}"
        else:
            assert art.startswith("sim-batch-")
            assert len(art.removeprefix("sim-batch-")) == 16
        if any("vlen" in m for m in mods):
            assert all("vlen" in m for m in mods)
            rvv_batches.append(entry)
        else:
            est_mib = sum(ci_sim_plan._model_batch_cost(m)[0] for m in mods)
            est_sec = sum(ci_sim_plan._model_batch_cost(m)[1] for m in mods)
            assert est_mib <= ci_sim_plan.MAX_BATCH_MIB
            assert est_sec <= ci_sim_plan.MAX_BATCH_SECONDS
    assert len(rvv_batches) == 1
    assert {m["vlen"] for m in rvv_batches[0]["models"]} == {128, 256, 512}

    # test-testrig-vector models remain unbatched so receive() keeps its exact guard.
    for width in ("128", "256", "512"):
        sel = batched_consumers["test-testrig-vector"][f"{width}/core"]
        assert len(sel["shared"]) == 1
        assert sel["artifacts"] == [f"sim-{sel['shared'][0]}"]

    # Rollback (max_builders=0) emits exact-user-set bundles without batch artifacts.
    assert not any("-batch-" in b["artifact"] for b in unbatched)
    unbatched_map = {b["artifact"]: [m["key"] for m in b["models"]] for b in unbatched}
    for shards in unbatched_consumers.values():
        for sel in shards.values():
            assert sorted(sel["shared"]) == sorted(
                k for art in sel.get("artifacts", ()) for k in unbatched_map[art]
            )

    # Tier-1 and Tier-3 also pack through _bundle_model_jobs() and honor rollback.
    profiles = _synthetic_stage1_profiles(supports_vector=False)
    sec_batched = ci_sim_plan.plan_secondary(profiles, image_root=image_root)
    sec_rollback = ci_sim_plan.plan_secondary(
        profiles, image_root=image_root, max_builders=0
    )
    assert len(sec_batched["tier1_sim_matrix"]["include"]) == 3
    assert len(sec_batched["tier1_testrig_sim_matrix"]["include"]) == 1
    assert len(sec_rollback["tier1_sim_matrix"]["include"]) > len(
        sec_batched["tier1_sim_matrix"]["include"]
    )

    t3_batched = ci_sim_plan.plan_tier3(profiles, image_root=image_root)
    t3_rollback = ci_sim_plan.plan_tier3(
        profiles, image_root=image_root, max_builders=0
    )
    assert len(t3_batched["tier3_sim_matrix"]["include"]) <= 12
    assert len(t3_batched["tier3_sim_matrix"]["include"]) < len(
        t3_rollback["tier3_sim_matrix"]["include"]
    )

    # resolve_max_builders honors CLI precedence, env fallback, and rejects negatives.
    monkeypatch.setenv("FROST_SIM_MAX_BUILDERS", "0")
    assert ci_sim_plan.resolve_max_builders(None) == 0
    assert ci_sim_plan.resolve_max_builders(12) == 12
    monkeypatch.setenv("FROST_SIM_MAX_BUILDERS", "-1")
    with pytest.raises(ValueError, match=">= 0"):
        ci_sim_plan.resolve_max_builders(None)
    with pytest.raises(ValueError, match=">= 0"):
        ci_sim_plan.resolve_max_builders(-2)


def test_positive_max_builders_enforces_hard_bounds_and_rejects_infeasible_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive --max-builders never breaks model, size, or duration limits."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    image_root = Path("/workspace")
    vectors = ci_sim_plan.push_vectors()

    # On full Tier 0, cocotb models need >= 10 builders under <= 5 models/batch,
    # plus 1 native RVV batch, 1 native scalar benchmark batch, 3 native vector
    # benchmark batches, and 3 pinned vector TestRIG builders -> 18 minimum.
    for infeasible in (1, 10, 16, 17):
        with pytest.raises(ValueError, match="greedy packing produced 18 batches"):
            ci_sim_plan.plan(
                True,
                vectors,
                toggle=False,
                event="push",
                image_root=image_root,
                max_builders=infeasible,
            )

    feasible_t0, _ = ci_sim_plan.plan(
        True,
        vectors,
        toggle=False,
        event="push",
        image_root=image_root,
        max_builders=18,
    )
    assert len(feasible_t0) == 18

    # Tier 1 reserves the scalar TestRIG builder when enforcing positive max_builders.
    profiles = _synthetic_stage1_profiles(supports_vector=False)
    with pytest.raises(ValueError, match="greedy packing produced 3 batches"):
        ci_sim_plan.plan_secondary(profiles, image_root=image_root, max_builders=1)
    sec_cap3 = ci_sim_plan.plan_secondary(
        profiles, image_root=image_root, max_builders=3
    )
    assert len(sec_cap3["tier1_sim_matrix"]["include"]) == 3

    # Tier 3 rejects infeasible positive caps cleanly.
    with pytest.raises(ValueError, match="could not be satisfied"):
        ci_sim_plan.plan_tier3(profiles, image_root=image_root, max_builders=5)

    # Synthetic multi-cohort producers: feasible positive cap merges only within bounds,
    # and a tighter cap raises instead of violating max_models / max_mib / max_seconds.
    producers = [
        {"key": f"p{i}", "config": {"TOPLEVEL": "frost", "FROST_COVERAGE": "0"}}
        for i in range(6)
    ]
    user_map = {
        "p0": frozenset({("test-verilator", "bram/ProgA")}),
        "p1": frozenset({("test-verilator", "bram/ProgA")}),
        "p2": frozenset({("test-verilator", "bram/ProgA")}),
        "p3": frozenset({("test-pa-width", "1/Bare")}),
        "p4": frozenset({("test-pa-width", "1/Bare")}),
        "p5": frozenset({("test-pa-width", "1/Bare")}),
    }
    # Default keeps cohorts separated (2 bins of 3 models each = 48 MiB / 174 s).
    unconstrained = ci_sim_plan._pack_model_batches(producers, user_map)
    assert len(unconstrained) == 2
    # Cap of 1 would require 6 models (96 MiB, 348 s) -> rejected under hard bounds.
    with pytest.raises(ValueError, match="greedy packing produced 2 batches"):
        ci_sim_plan._pack_model_batches(producers, user_map, max_builders=1)

    # Three intact cohort bins of 3 models cannot merge pairwise under <= 5 models;
    # diagnostic reports the greedy count rather than claiming a global minimum.
    nine_models = [
        {"key": f"m{i}", "config": {"TOPLEVEL": "frost_cache_test_harness"}}
        for i in range(9)
    ]
    nine_users = {
        **{f"m{i}": frozenset({("test-verilator", "bram/ProgA")}) for i in range(0, 3)},
        **{f"m{i}": frozenset({("test-pa-width", "1/Bare")}) for i in range(3, 6)},
        **{
            f"m{i}": frozenset({("test-verilator", "bram/Unit Tests A")})
            for i in range(6, 9)
        },
    }
    with pytest.raises(ValueError, match="greedy packing produced 3 batches"):
        ci_sim_plan._pack_model_batches(nine_models, nine_users, max_builders=2)

    # Custom bounds also reject singletons whose own estimated cost exceeds them.
    with pytest.raises(ValueError, match="exceeds batch bounds"):
        ci_sim_plan._pack_model_batches(
            [{"key": "u0", "config": {"TOPLEVEL": "frost_cache_test_harness"}}],
            {"u0": frozenset({("test-verilator", "bram/ProgA")})},
            max_seconds=20,
            max_builders=1,
        )
    with pytest.raises(ValueError, match="exceeds batch bounds"):
        ci_sim_plan._pack_model_batches(
            [{"key": "rvv-128", "vlen": 128}],
            {"rvv-128": frozenset({("test-rvv", "128")})},
            max_seconds=20,
            max_builders=1,
        )

    # Small unit benches across cohorts CAN merge under a feasible cap of 2 -> 1.
    unit_producers = [
        {"key": f"u{i}", "config": {"TOPLEVEL": "frost_cache_test_harness"}}
        for i in range(5)
    ]
    unit_users = {
        "u0": frozenset({("test-verilator", "bram/ProgA")}),
        "u1": frozenset({("test-verilator", "bram/ProgA")}),
        "u2": frozenset({("test-verilator", "bram/ProgA")}),
        "u3": frozenset({("test-pa-width", "1/Bare")}),
        "u4": frozenset({("test-pa-width", "1/Bare")}),
    }
    packed_one = ci_sim_plan._pack_model_batches(
        unit_producers, unit_users, max_builders=1
    )
    assert len(packed_one) == 1
    assert len(packed_one[0]) == 5

    # Native RVV packing enforces the duration cap (4 widths = 360 s > 300 s -> 2 batches).
    four_rvv: list[dict[str, Any]] = [
        {"key": f"rvv-{w}", "vlen": w} for w in (128, 256, 512, 1024)
    ]
    rvv_users: dict[str, frozenset[tuple[str, str]]] = {
        str(m["key"]): frozenset({("test-rvv", str(m["vlen"]))}) for m in four_rvv
    }
    rvv_batches = ci_sim_plan._pack_model_batches(four_rvv, rvv_users)
    assert [len(b) for b in rvv_batches] == [3, 1]
    for batch in rvv_batches:
        assert sum(ci_sim_plan._model_batch_cost(m)[1] for m in batch) <= (
            ci_sim_plan.MAX_BATCH_SECONDS
        )


def test_real_program_lookups_leave_all_tier_selections_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only Real Programs rows request sorted local frost models, up to five."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    profiles = _synthetic_stage1_profiles()
    root = Path("/workspace")
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_SIM_CXX", "clang++")
    monkeypatch.setenv("FROST_NATIVE_CXX", "clang++")

    def plans() -> list[tuple[list[dict], dict]]:
        secondary = ci_sim_plan.plan_secondary(profiles, image_root=root)
        sweep = ci_sim_plan.plan_tier3(profiles, image_root=root)
        return [
            ci_sim_plan.plan(True, ci_sim_plan.push_vectors(), image_root=root),
            (
                secondary["tier1_sim_matrix"]["include"],
                secondary["tier1_sim_consumers"],
            ),
            (sweep["tier3_sim_matrix"]["include"], sweep["tier3_sim_consumers"]),
        ]

    monkeypatch.setenv("FROST_LOCAL_SIM_MODEL_CACHE", "0")
    off = plans()
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE")
    enabled = plans()
    lookups = []
    for (builders, rows), counts in zip(
        enabled,
        [(18, 27, 52, 52, 27), (3, 13, 21, 21, 0), (8, 21, 41, 41, 22)],
        strict=True,
    ):
        selected = {}
        jobs = total = covered = 0
        for job, consumers in rows.items():
            for label, row in consumers.items():
                if (
                    not job.startswith("test-verilator")
                    or "/Real Programs" not in label
                ):
                    assert "lookup" not in row
                    continue
                lookup = models.local_lookup(row)
                assert [m["key"] for m in lookup] == sorted(row["local"])[:5]
                jobs += bool(lookup)
                total += len(row["local"])
                covered += sum(m["config"].get("FROST_COVERAGE") == "1" for m in lookup)
                selected.update({m["key"]: m for m in lookup})
                row.pop("lookup", None)
        assert (len(builders), jobs, total, len(selected), covered) == counts
        lookups.append(selected)
    assert enabled == off
    _, push, sweep = lookups
    shared = {m["key"]: m for b in enabled[2][0] for m in b["models"]}
    assert len(push.keys() & sweep.keys()) == 13
    assert len(push.keys() & shared.keys()) == 8
    # The DDR-only profile looks up the X3 hardware sweep locally.
    # The weekly run shares that build between BRAM and DDR.
    x3_size = "-GL1I_CACHE_BYTES=65536"
    x3_keys = [
        key
        for key, model in push.items()
        if x3_size in model["config"]["FROST_VERILATOR_EXTRA_ARGS"].split()
    ]
    assert len(x3_keys) == 1
    assert x3_keys[0] in shared
    assert shared[x3_keys[0]]["config"]["SIM_FAST_MAINT"] == "0"
    for key, model in push.items():
        assert (sweep | shared)[key] == model


def test_profile_costs_follow_selected_shards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Charge each selected row once and reject stale budget entries."""
    for attribute, data in (
        ("REAL_PROGRAM_BUDGET_FILE", {"shard_planned_seconds": {"ddr": {"A": 42}}}),
        ("UNIT_BUDGET_FILE", {"shard_planned_seconds": {"Unit Tests A": 60}}),
        (
            "HOSTED_SECONDS_FILE",
            {"cocotb": {"bram": {"Unit Tests A": 26}, "ddr": {"A": 17}}},
        ),
    ):
        path = tmp_path / attribute
        path.write_text(json.dumps(data))
        monkeypatch.setattr(ci_verilator, attribute, path)
    unit = {
        "config_profile": "a",
        "mem_config": "bram",
        "shard": {"name": "Unit Tests A"},
    }
    program = {
        "config_profile": "a",
        "mem_config": "ddr",
        "shard": {"name": "Real Programs (A)"},
    }
    assert ci_verilator.profile_job_costs(
        [unit, program, {**program, "config_profile": "b"}]
    ) == {
        "a": {"jobs": 2, "planned_seconds": 102, "hosted_seconds": 43},
        "b": {"jobs": 1, "planned_seconds": 42, "hosted_seconds": 17},
    }
    with pytest.raises(ValueError, match="duplicate profile job"):
        ci_verilator.profile_job_costs([program, program])
    with pytest.raises(ValueError, match="missing profile job cost"):
        ci_verilator.profile_job_costs(
            [{**program, "shard": {"name": "Real Programs (B)"}}]
        )
