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

"""Host unit tests for the multi-configuration CI profile registry and identity check."""

from __future__ import annotations

import ast
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

import ci_config
import ci_config_identity as identity
import ci_main_runs
import ci_reuse
import ci_sim_models
import ci_sim_plan
import native_benchmark_runner
import slang_frontend as slang

HYBRID_ARGS = ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_default_profiles_pass_validation() -> None:
    """Only the hybrid profile runs, with the ordinary simulation defaults."""
    ci_config.validate_profiles(ci_config.PROFILES)
    default = ci_config.default_profile()
    assert default.name == "rvy-hybrid"
    assert default.supports_vector is True
    assert default.verilator_extra_args == ()
    assert default.env == ()
    assert ci_config.secondary_profile() is None
    assert ci_config.tier2_profiles() == ()
    assert ci_config.enabled_profiles() == (default,)

    signature = ci_config.effective_build_signature(default)
    assert signature[0] == HYBRID_ARGS
    explicit = replace(default, env=(("FROST_RVY", "1"),))
    assert ci_config.effective_build_signature(explicit) == signature
    off = next(p for p in ci_config.PROFILES if p.name == "non-rvy")
    assert off.tier == 1 and not off.enabled
    assert off.verilator_extra_args == ()
    assert ci_config.profile_env(off) == {"FROST_RVY": "0"}
    args, settings = ci_config.effective_build_signature(off)
    assert args == ()
    assert dict(settings)["FROST_RVY"] == "0"


@pytest.mark.parametrize(
    ("profiles", "match"),
    [
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="non-rvy", display_name="non-RVY", tier=0, enabled=False
                ),
            ),
            "exactly 1 enabled Tier-0",
            id="zero-tier0",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a", display_name="A", tier=0, enabled=True
                ),
                ci_config.ConfigProfile(
                    name="b",
                    display_name="B",
                    tier=0,
                    enabled=True,
                    verilator_extra_args=("-GRVY=1",),
                ),
            ),
            "exactly 1 enabled Tier-0",
            id="two-tier0",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a", display_name="A", tier=0, enabled=True
                ),
                ci_config.ConfigProfile(
                    name="b",
                    display_name="B",
                    tier=1,
                    enabled=True,
                    verilator_extra_args=("-GRVY=1",),
                ),
                ci_config.ConfigProfile(
                    name="c",
                    display_name="C",
                    tier=1,
                    enabled=True,
                    verilator_extra_args=("-GRVY=2",),
                ),
            ),
            "at most 1 enabled Tier-1",
            id="two-tier1",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="dup", display_name="A", tier=0, enabled=True
                ),
                ci_config.ConfigProfile(
                    name="dup", display_name="B", tier=1, enabled=False
                ),
            ),
            "duplicate profile name",
            id="duplicate-name",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="Bad_Name", display_name="Bad", tier=0, enabled=True
                ),
            ),
            "invalid profile name",
            id="invalid-slug",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a", display_name="A", tier=0, enabled=True
                ),
                ci_config.ConfigProfile(
                    name="b",
                    display_name="B",
                    tier=1,
                    enabled=True,
                    env=(("FROST_SAIL_RISCV_SIM", "cheri_sail_riscv_sim"),),
                ),
            ),
            "same effective Verilator build signature",
            id="colliding-build-sig-non-makefile-env",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    verilator_extra_args=("-GA=1", "-GB=2"),
                ),
                ci_config.ConfigProfile(
                    name="b",
                    display_name="B",
                    tier=1,
                    enabled=True,
                    verilator_extra_args=("-GB=2", "-GA=1", "--assert"),
                ),
            ),
            "same effective Verilator build signature",
            id="colliding-build-sig-commuted-params",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a", display_name="A", tier=0, enabled=True
                ),
                ci_config.ConfigProfile(
                    name="pure",
                    display_name="Pure",
                    tier=2,
                    enabled=True,
                    software_abi="rv64gc",
                    verilator_extra_args=(
                        "+define+FROST_RVY=1",
                        "+define+FROST_RVY_HYBRID=1",
                        "-GVECTOR=0",
                    ),
                ),
            ),
            "software_abi='rv64y_purecap'",
            id="non-purecap-tier2",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a", display_name="A", tier=3, enabled=True
                ),
            ),
            "invalid tier",
            id="invalid-tier",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    env=(("FROST_SIM_CXX", "clang++"),),
                ),
            ),
            "reserved key 'FROST_SIM_CXX'",
            id="reserved-frost-sim-cxx",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    env=(("UNFORWARDED_KNOB", "1"),),
                ),
            ),
            "not forwarded by scripts/frost.py",
            id="unforwarded-profile-env",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    sail_config="verif/testrig/sail_custom.json",
                ),
            ),
            "missing sail_config",
            id="custom-sail-config-enabled",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    sail_config="verif/testrig/sail_frost_vlen256.json",
                ),
            ),
            "must use default sail_config",
            id="tier0-non-default-sail-config",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    slang_defines=(" ",),
                ),
            ),
            "blank entry in slang_defines",
            id="blank-slang-define",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    env=(("FROST_VEC_FP_ROLLING", "1"),),
                ),
            ),
            "runner-translated define env 'FROST_VEC_FP_ROLLING'",
            id="runner-translated-define-env",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    env=(("FROST_SAIL_RISCV_SIM", ""),),
                ),
            ),
            "must be non-empty",
            id="empty-sail-sim-env",
        ),
        pytest.param(
            (
                ci_config.ConfigProfile(
                    name="a",
                    display_name="A",
                    tier=0,
                    enabled=True,
                    env=(("FROST_DDR_MODEL_SEED", "1"),),
                ),
            ),
            "not an allowed profile env variable",
            id="disallowed-frost-internal-env",
        ),
    ],
)
def test_validate_profiles_rejects_bad_registries(
    profiles: tuple[ci_config.ConfigProfile, ...], match: str
) -> None:
    """Invalid profile registries fail closed with clear diagnostics."""
    with pytest.raises(ValueError, match=match):
        ci_config.validate_profiles(profiles)


def test_profile_env_forwarding_and_write_env_cli(tmp_path: Path) -> None:
    """ci_config env allowlist stays in sync with frost.py, ci_sim_models, and CocotbRunner."""
    frost_tree = ast.parse((identity.ROOT / "scripts/frost.py").read_text("utf-8"))
    frost_constants: dict[str, object] = {}
    for node in frost_tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in (
                "FORWARDED_ENV_PREFIXES",
                "FORWARDED_ENV_NAMES",
            ):
                frost_constants[target.id] = ast.literal_eval(node.value)
    assert (
        ci_config.FROST_FORWARDED_ENV_PREFIXES
        == frost_constants["FORWARDED_ENV_PREFIXES"]
    )
    assert isinstance(frost_constants["FORWARDED_ENV_NAMES"], set)
    assert ci_config.FROST_FORWARDED_ENV_NAMES <= frost_constants["FORWARDED_ENV_NAMES"]

    # Every allowed profile env key is forwarded by scripts/frost.py, and every
    # non-reserved Makefile build knob is allowed.
    for key in ci_config.ALLOWED_PROFILE_ENV_KEYS:
        assert ci_config.is_frost_forwarded_env(key), key
        assert key not in ci_config.RESERVED_PROFILE_ENV_KEYS, key
        assert key not in ci_config.RUNNER_TRANSLATED_DEFINE_ENV_KEYS, key
    non_reserved_makefile = (
        set(ci_sim_models.MAKEFILE_BUILD_VARIABLES)
        - ci_config.RESERVED_PROFILE_ENV_KEYS
    )
    assert non_reserved_makefile <= ci_config.ALLOWED_PROFILE_ENV_KEYS

    # Extract runner-translated define env keys directly from CocotbRunner._raw_arguments().
    cocotb_tree = ast.parse(
        (identity.ROOT / "tests/test_run_cocotb.py").read_text("utf-8")
    )
    translated_from_ast: set[str] = set()
    for node in cocotb_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "CocotbRunner":
            for method in node.body:
                if (
                    isinstance(method, ast.FunctionDef)
                    and method.name == "_raw_arguments"
                ):
                    for stmt in method.body:
                        if isinstance(stmt, ast.For) and isinstance(
                            stmt.iter, ast.Tuple
                        ):
                            items = ast.literal_eval(stmt.iter)
                            if (
                                isinstance(items, tuple)
                                and items
                                and all(
                                    isinstance(x, str) and x.startswith("FROST_")
                                    for x in items
                                )
                            ):
                                translated_from_ast.update(items)
    assert translated_from_ast == ci_config.RUNNER_TRANSLATED_DEFINE_ENV_KEYS
    assert translated_from_ast.isdisjoint(ci_config.ALLOWED_PROFILE_ENV_KEYS)

    gh_env = tmp_path / "github.env"
    docker_env = tmp_path / "docker.env"
    assert (
        ci_config.main(
            [
                "write-env",
                "--env-json",
                json.dumps(
                    {
                        "MISALIGNED_HW": "0",
                        "FROST_RVY": "0",
                        "FROST_SAIL_RISCV_SIM": "cheri_sail_riscv_sim",
                    }
                ),
                "--github-env",
                str(gh_env),
                "--docker-env-file",
                str(docker_env),
            ]
        )
        == 0
    )
    expected = (
        "FROST_RVY=0\nFROST_SAIL_RISCV_SIM=cheri_sail_riscv_sim\nMISALIGNED_HW=0\n"
    )
    assert gh_env.read_text("utf-8") == expected
    assert docker_env.read_text("utf-8") == expected

    # Empty profile env still creates an empty docker env-file for --env-file=.
    empty_docker_env = tmp_path / "empty.env"
    assert (
        ci_config.main(
            [
                "write-env",
                "--env-json",
                "{}",
                "--docker-env-file",
                str(empty_docker_env),
            ]
        )
        == 0
    )
    assert empty_docker_env.read_text("utf-8") == ""

    with pytest.raises(ValueError, match="reserved key"):
        ci_config.write_profile_env({"FROST_SIM_CXX": "g++"})
    with pytest.raises(ValueError, match="runner-translated define env"):
        ci_config.write_profile_env({"FROST_VEC_FP_ROLLING": "1"})
    with pytest.raises(ValueError, match="runner-translated define env"):
        ci_config.write_profile_env({"FROST_VEC_SUM_UNIT": "1"})
    with pytest.raises(ValueError, match="must be non-empty"):
        ci_config.write_profile_env({"FROST_SAIL_RISCV_SIM": "   "})
    with pytest.raises(ValueError, match="FROST_RVY must be 0 or 1"):
        ci_config.write_profile_env({"FROST_RVY": "2"})
    with pytest.raises(ValueError, match="invalid value"):
        ci_config.write_profile_env({"MISALIGNED_HW": "0\nINJECTED=1"})


def test_slang_frontend_profile_defines_reach_read_slang(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Profile --top and --define=-D... CLI arguments propagate into read_slang options."""
    captured_options: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        script = cmd[cmd.index("-p") + 1]
        opt_file = Path(script.split("read_slang -f ", 1)[1].split(";", 1)[0])
        captured_options.append(opt_file.read_text("utf-8"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(slang.shutil, "which", lambda _name: "/usr/bin/yosys")
    monkeypatch.setattr(slang.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "slang_frontend.py",
            "--top",
            "frost",
            "--define=-DTEST_ENABLE",
            "--define=+define+TEST_WIDTH=1",
        ],
    )
    assert slang.main() == 0
    assert len(captured_options) == 3
    for opts in captured_options:
        assert "--top frost" in opts
        assert "-DTEST_ENABLE" in opts
        assert "-DTEST_WIDTH=1" in opts

    with pytest.raises(ValueError, match="invalid --define"):
        slang.normalize_define("BAD DEFINE")
    with pytest.raises(ValueError, match="invalid --top"):
        slang.profile_top_cases("../bad")


def test_resolve_profile_defaults_and_rejects_unknown_or_disabled() -> None:
    """Resolve empty names to Tier 0 and reject disabled and unknown profiles."""
    assert ci_config.resolve_profile(None, {}).name == "rvy-hybrid"
    assert ci_config.resolve_profile("", {}).name == "rvy-hybrid"
    blank = {"FROST_CI_PROFILE": "   "}
    assert ci_config.resolve_profile(None, blank).name == "rvy-hybrid"
    assert ci_config.resolve_profile("rvy-hybrid").name == "rvy-hybrid"
    with pytest.raises(ValueError, match="disabled"):
        ci_config.resolve_profile("non-rvy")
    with pytest.raises(ValueError, match="disabled"):
        ci_config.resolve_profile("rvy-purecap")
    with pytest.raises(ValueError, match="unknown configuration profile"):
        ci_config.resolve_profile("unknown-arch")


def test_stage1_and_stage3_synthetic_profiles_validate() -> None:
    """Either simulation design can be the default in a synthetic registry."""
    stage1 = (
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
            verilator_extra_args=HYBRID_ARGS,
            env=(("FROST_SAIL_RISCV_SIM", "cheri_sail_riscv_sim"),),
            supports_vector=False,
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
            supports_vector=False,
            software_abi="rv64y_purecap",
        ),
    )
    ci_config.validate_profiles(stage1)
    assert ci_config.default_profile(stage1).name == "non-rvy"
    sec1 = ci_config.secondary_profile(stage1)
    assert sec1 is not None and sec1.name == "rvy-hybrid"
    assert [p.name for p in ci_config.tier2_profiles(stage1)] == ["rvy-purecap"]

    stage3 = (
        ci_config.ConfigProfile(
            name="rvy-hybrid",
            display_name="RVY hybrid",
            tier=0,
            enabled=True,
            supports_vector=True,
        ),
        ci_config.ConfigProfile(
            name="non-rvy",
            display_name="non-RVY",
            tier=1,
            enabled=True,
            env=(("FROST_RVY", "0"),),
            sail_config="verif/testrig/sail_frost_vlen256.json",
            supports_vector=True,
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
            supports_vector=True,
            software_abi="rv64y_purecap",
        ),
    )
    ci_config.validate_profiles(stage3)
    assert ci_config.default_profile(stage3).name == "rvy-hybrid"
    sec3 = ci_config.secondary_profile(stage3)
    assert sec3 is not None and sec3.name == "non-rvy"

    bad_stage3 = (
        ci_config.ConfigProfile(
            name="rvy-hybrid",
            display_name="RVY hybrid",
            tier=0,
            enabled=True,
            sail_config="verif/testrig/sail_frost_vlen256.json",
            supports_vector=True,
        ),
        stage3[1],
        stage3[2],
    )
    with pytest.raises(ValueError, match="must use default sail_config"):
        ci_config.validate_profiles(bad_stage3)


def test_identity_normalization_ignores_verilator_locations_preserves_user_strings() -> (
    None
):
    """Location-only Verilator shifts normalize equal; user strings never get stripped."""
    src_a = """\
// DESCRIPTION: Verilator output generated at 2026-12-25
#line 12 "/workspace/hw/rtl/cpu.sv"
void eval() {
    /* block comment cpu.sv:100 */
    VL_STOP_MT("/workspace/hw/rtl/cpu.sv", 123, ""); // inline comment
    VL_FATAL_MT("/workspace/hw/rtl/cpu.sv", 456, "top", "invariant broken");
    VL_WRITEF_NX("diagnostic at cpu.sv:42 // keep this literal\\n");
}
"""
    src_b = """\
// DESCRIPTION: Verilator output generated at 2026-12-26
#line 99 "/workspace/hw/rtl/cpu.sv"
void eval() {
    VL_STOP_MT("/other/path/cpu.sv", 999, "");
    VL_FATAL_MT("/other/path/cpu.sv", 888, "top", "invariant broken");
    VL_WRITEF_NX("diagnostic at cpu.sv:42 // keep this literal\\n");
}
"""
    assert identity.normalize_verilator_cpp(src_a) == identity.normalize_verilator_cpp(
        src_b
    )

    # Changing a user string literal or fatal message MUST change the output.
    src_literal_edit = src_a.replace("cpu.sv:42", "cpu.sv:43")
    src_msg_edit = src_a.replace("invariant broken", "other message")
    assert identity.normalize_verilator_cpp(
        src_literal_edit
    ) != identity.normalize_verilator_cpp(src_a)
    assert identity.normalize_verilator_cpp(
        src_msg_edit
    ) != identity.normalize_verilator_cpp(src_a)

    # C++ raw string literals with #line directives or embedded quote + '//'
    # MUST be preserved verbatim and remain distinct.
    raw_line_a = 'const char *s = R"tag(\n#line 10 "a.sv"\n)tag";\n'
    raw_line_b = 'const char *s = R"tag(\n#line 20 "b.sv"\n)tag";\n'
    assert identity.normalize_verilator_cpp(
        raw_line_a
    ) != identity.normalize_verilator_cpp(raw_line_b)
    assert '#line 10 "a.sv"' in identity.normalize_verilator_cpp(raw_line_a)

    raw_quote_comment_a = 'const char *s = R"(quote " // keep me)";\n'
    raw_quote_comment_b = 'const char *s = R"(quote " // keep other)";\n'
    norm_raw_a = identity.normalize_verilator_cpp(raw_quote_comment_a)
    assert "// keep me" in norm_raw_a
    assert norm_raw_a != identity.normalize_verilator_cpp(raw_quote_comment_b)

    # Encoding-prefixed raw string literals and ordinary strings containing
    # VL_STOP_MT or #line are also preserved verbatim.
    u8_raw_a = 'const char *u = u8R"d(\n#line 1 "x.sv"\nVL_STOP_MT("x.sv", 1, ""))d";\n'
    u8_raw_b = 'const char *u = u8R"d(\n#line 2 "y.sv"\nVL_STOP_MT("y.sv", 2, ""))d";\n'
    assert identity.normalize_verilator_cpp(
        u8_raw_a
    ) != identity.normalize_verilator_cpp(u8_raw_b)

    str_vl_a = 'const char *m = "VL_STOP_MT(\\"a.sv\\", 10, \\"\\")";\n'
    str_vl_b = 'const char *m = "VL_STOP_MT(\\"b.sv\\", 20, \\"\\")";\n'
    assert identity.normalize_verilator_cpp(
        str_vl_a
    ) != identity.normalize_verilator_cpp(str_vl_b)


def test_production_tier1_budgets_extract_non_empty_entries(tmp_path: Path) -> None:
    """Production ci_real_program_budgets.json extracts non-empty DDR budgets and fails closed."""
    extracted = identity.extract_tier1_budgets(
        identity.ROOT,
        test_names=["hello_world", "coremark"],
        shard_names=["Real Programs (CoreMark)"],
    )
    assert extracted["case_seconds"]["hello_world"] > 0
    assert extracted["case_seconds"]["coremark"] > 0
    assert extracted["job_overhead_seconds"]["CoreMark"] > 0

    bad_repo = tmp_path / "bad_budgets"
    (bad_repo / "tests/fixtures").mkdir(parents=True)
    budget_file = bad_repo / "tests/fixtures/ci_real_program_budgets.json"
    budget_file.write_text('{"measurements": {}}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="missing 'case_seconds'"):
        identity.extract_tier1_budgets(bad_repo, test_names=["hello_world"])

    # Partial fixtures missing a selected test or shard overhead must fail closed.
    budget_file.write_text(
        json.dumps(
            {
                "case_seconds": {"ddr": {"hello_world": 14}},
                "job_overhead_seconds": {"ddr": {"CoreMark": 129}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing from case_seconds.ddr"):
        identity.extract_tier1_budgets(
            bad_repo,
            test_names=["hello_world", "coremark"],
            shard_names=["Real Programs (CoreMark)"],
        )
    with pytest.raises(ValueError, match="missing from job_overhead_seconds.ddr"):
        identity.extract_tier1_budgets(
            bad_repo,
            test_names=["hello_world"],
            shard_names=["Real Programs (CoreMark)", "Real Programs (Interrupts)"],
        )


def test_tier1_non_rtl_closure_covers_ddr_runtime_inputs() -> None:
    """All external Makefile C/C++ sources and runtime Python imports are in the closure."""
    covered = set(
        identity._git_ls_tree(
            identity.ROOT,
            [
                *identity.CORE_NON_RTL_FILES,
                *identity.CORE_NON_RTL_TREES,
                *identity.TIER1_SUBMODULES,
            ],
        )
    )
    assert set(identity.CORE_NON_RTL_FILES) <= covered

    # External C/C++/vlt/Python helper inputs referenced by tests/Makefile
    # and hw/sim/native/Makefile.
    makefile_text = (identity.ROOT / "tests/Makefile").read_text("utf-8")
    for rel in (
        "hw/sim/rvy_options.mk",
        "hw/sim/ddr_line_monitor.sv",
        "hw/sim/sim_assertions.cpp",
        "hw/sim/fp_softfloat_ref.c",
        "hw/sim/frost_cocotb_visibility.vlt",
        "hw/sim/fix_verilator_mtask_ids.py",
        "tests/coverage_toggle.py",
    ):
        assert rel in makefile_text
        assert rel in covered, rel

    native_makefile_text = (identity.ROOT / "hw/sim/native/Makefile").read_text("utf-8")
    for rel in (
        *identity.NATIVE_NON_RTL_FILES,
        "hw/sim/rvy_options.mk",
        "hw/sim/ddr_line_monitor.sv",
        "hw/sim/sim_assertions.cpp",
        "hw/sim/fix_verilator_mtask_ids.py",
    ):
        assert rel in covered, rel
        if rel != "hw/sim/native/Makefile":
            assert rel in native_makefile_text, rel

    # Every local repo Python module directly imported by the DDR runtime stack.
    local_py: dict[str, str] = {}
    for base in ("tests", "verif", "sw/apps", "fpga/common"):
        for path in (identity.ROOT / base).glob("*.py"):
            relative = path.relative_to(identity.ROOT)
            qualified = ".".join(relative.with_suffix("").parts)
            local_py[path.stem] = relative.as_posix()
            local_py[qualified] = relative.as_posix()
    runtime_roots = (
        identity.ROOT / "tests/test_run_cocotb.py",
        identity.ROOT / "tests/conftest.py",
        identity.ROOT / "tests/ci_parallel.py",
        identity.ROOT / "tests/ci_parallel_worker.py",
        identity.ROOT / "tests/native_benchmark_runner.py",
        identity.ROOT / "tests/native_result.py",
        identity.ROOT / "sw/apps/compile_app.py",
        identity.ROOT / "verif/cocotb_tests/test_real_program.py",
    )
    for src in runtime_roots:
        tree = ast.parse(src.read_text("utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
                names.extend(f"{node.module}.{alias.name}" for alias in node.names)
            for mod in names:
                if mod in local_py:
                    assert local_py[mod] in covered, (src.name, local_py[mod])

    # Native harness source digest runs cleanly on the live repository checkout.
    assert len(identity.digest_native_harness_sources(identity.ROOT)) == 64

    # Every tests/fixtures/ JSON/config file read by core runtime helpers is covered.
    for rel in (
        "tests/fixtures/ci_unit_budgets.json",
        "tests/fixtures/irq_take_latency_fill_controls.json",
        "tests/fixtures/irq_take_latency_profile.json",
        "tests/fixtures/vector_string_shards.json",
    ):
        assert rel in covered, rel
    assert re.search(
        r"native_result",
        (identity.ROOT / "verif/cocotb_tests/test_real_program.py").read_text("utf-8"),
    )
    assert "tests/native_result.py" in covered


def _make_git_repo_for_non_rtl(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for rel in identity.CORE_NON_RTL_FILES:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {rel}\n", encoding="utf-8")
    for tree in identity.CORE_NON_RTL_TREES:
        target = repo / tree / "sample.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {tree}\n", encoding="utf-8")
    (repo / "verif/cocotb_tests/README.md").write_text("# doc\n", encoding="utf-8")
    (repo / "hw/sim/native/README.md").write_text("# native doc\n", encoding="utf-8")
    (repo / "sw/apps/hello_world").mkdir(parents=True, exist_ok=True)
    (repo / "sw/apps/hello_world/main.c").write_text(
        "int main(void) { return 0; }\n", encoding="utf-8"
    )
    budgets = repo / "tests/fixtures/ci_real_program_budgets.json"
    budgets.parent.mkdir(parents=True, exist_ok=True)
    budgets.write_text(
        json.dumps(
            {
                "case_seconds": {"ddr": {"hello_world": 14}},
                "job_overhead_seconds": {"ddr": {"CoreMark": 129, "Interrupts": 178}},
                "capped_plan_seconds": {"ddr": {}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    # Register synthetic 160000 submodule gitlinks for all three Tier-1 submodules.
    for idx, sub in enumerate(identity.TIER1_SUBMODULES, start=1):
        sub_sha = f"{idx:040x}"
        _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},{sub}")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.mark.parametrize("subdirectory", ["hw", "hw/sim", "hw/sim/native"])
def test_native_harness_rejects_symlinked_root_chain(
    tmp_path: Path, subdirectory: str
) -> None:
    """Reject relocation of the harness tree through a directory symlink."""
    repo = _make_git_repo_for_non_rtl(tmp_path)
    assert identity.digest_native_harness_sources(repo)
    original = repo / subdirectory
    moved = tmp_path / "moved"
    original.rename(moved)
    original.symlink_to(moved, target_is_directory=True)

    with pytest.raises(
        ValueError, match=re.escape(f"symlinked native directory: {original}")
    ):
        identity.digest_native_harness_sources(repo)


def _attempt(
    attempt_id: int,
    status: str,
    conclusion: str | None,
    started: str = "2026-12-25T01:00:00Z",
    completed: str | None = "2026-12-25T01:05:00Z",
) -> ci_main_runs.Attempt:
    return ci_main_runs.Attempt(
        id=attempt_id,
        status=status,
        conclusion=conclusion,
        started=started,
        completed=completed,
    )


def test_identity_digest_multi_model_and_fail_closed(tmp_path: Path) -> None:
    """Multi-model digest catches edits in any model/input and fails closed on history."""
    profile = ci_config.ConfigProfile(
        name="rvy-hybrid",
        display_name="RVY hybrid",
        tier=1,
        enabled=True,
        verilator_extra_args=HYBRID_ARGS,
        supports_vector=False,
        identity_check=True,
    )
    # Build 23 synthetic sim_build directories for the mutation checks below.
    builds_root = tmp_path / "builds"
    digests: dict[str, str] = {}
    for idx in range(23):
        key = f"{idx:024x}"
        build_dir = builds_root / key
        build_dir.mkdir(parents=True)
        (build_dir / "Vtop.cpp").write_text(
            f"// generated line {idx}\nint model_{idx}() {{ return {idx}; }}\n",
            encoding="utf-8",
        )
        (build_dir / "Vtop__vm_classes.cpp").write_text(
            f"int cls_{idx} = {idx};\n",
            encoding="utf-8",
        )
        digests[key] = identity.digest_sim_build_cpp(build_dir)

    repo = _make_git_repo_for_non_rtl(tmp_path)
    matrix = {
        "include": [
            {
                "mem_config": "ddr",
                "shard": {"name": "Real Programs (CoreMark)"},
                "config_profile": "rvy-hybrid",
            },
            {
                "mem_config": "ddr",
                "shard": {"name": "Real Programs (Interrupts)"},
                "config_profile": "rvy-hybrid",
            },
        ]
    }
    base_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    base_env = {
        "VERILATOR_VERSION": "5.054",
        "FROST_SIM_CXX": "clang++",
        "FROST_VERILATOR_THREADS": "1",
        "FROST_RANDOM_START": "1",
    }
    base_key = identity.compute_identity_key(
        profile,
        tools_id="image-" + "a" * 64,
        models_cpp_digests=digests,
        non_rtl_digest=base_non_rtl,
        main_lifetime="1000",
        main_block="100",
        env=base_env,
    )

    # 1-line C++ diff in ANY model (including last model's *_vm_classes.cpp) busts key.
    for target_idx in (0, 11, 22):
        target_key = f"{target_idx:024x}"
        target_file = (
            builds_root
            / target_key
            / ("Vtop__vm_classes.cpp" if target_idx == 22 else "Vtop.cpp")
        )
        original = target_file.read_text(encoding="utf-8")
        target_file.write_text(original + "int extra = 1;\n", encoding="utf-8")
        mutated = dict(digests)
        mutated[target_key] = identity.digest_sim_build_cpp(builds_root / target_key)
        assert (
            identity.compute_identity_key(
                profile,
                tools_id="image-" + "a" * 64,
                models_cpp_digests=mutated,
                non_rtl_digest=base_non_rtl,
                main_lifetime="1000",
                main_block="100",
                env=base_env,
            )
            != base_key
        )
        target_file.write_text(original, encoding="utf-8")

    # Compiler, flags, and block changes bust identity_key.
    for env_override in (
        {"FROST_SIM_CXX": "g++"},
        {"CXXFLAGS": "-O2"},
        {"OPT_FAST": "-O3"},
        {"VERILATOR_VERSION": "5.056"},
    ):
        assert (
            identity.compute_identity_key(
                profile,
                tools_id="image-" + "a" * 64,
                models_cpp_digests=digests,
                non_rtl_digest=base_non_rtl,
                main_lifetime="1000",
                main_block="100",
                env={**base_env, **env_override},
            )
            != base_key
        )
    assert (
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests=digests,
            non_rtl_digest=base_non_rtl,
            main_lifetime="1000",
            main_block="110",
            env=base_env,
        )
        != base_key
    )

    # Changing only the filter Make include must invalidate a passing result.
    (repo / "tests/cocotb_test_filter.mk").write_text(
        "# updated filter recipe\n", encoding="utf-8"
    )
    _git(repo, "add", "tests/cocotb_test_filter.mk")
    _git(repo, "commit", "-q", "-m", "edit filter include")
    filter_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert filter_non_rtl != base_non_rtl

    # App source, compiler helper, runtime tree, budget, and submodule edits all bust digest.
    (repo / "sw/apps/hello_world/main.c").write_text(
        "int main(void) { return 1; }\n", encoding="utf-8"
    )
    _git(repo, "add", "sw/apps/hello_world/main.c")
    _git(repo, "commit", "-q", "-m", "edit app")
    app_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert app_non_rtl != filter_non_rtl

    helper_non_rtl = app_non_rtl
    for helper in ("sw/apps/compile_app.py", "fpga/common/zvvm.py"):
        (repo / helper).write_text("# build settings change\n", encoding="utf-8")
        _git(repo, "add", helper)
        _git(repo, "commit", "-q", "-m", f"edit {helper}")
        previous = helper_non_rtl
        helper_non_rtl = identity.tier1_non_rtl_inputs_digest(
            repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
        )
        assert helper_non_rtl != previous, helper

    (repo / "tests/native_result.py").write_text(
        "COREMARK_CHECK_CYCLES = 513\n", encoding="utf-8"
    )
    _git(repo, "add", "tests/native_result.py")
    _git(repo, "commit", "-q", "-m", "edit native_result")
    native_res_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert native_res_non_rtl != helper_non_rtl

    (repo / "hw/sim/sim_assertions.cpp").write_text(
        "// updated assertion hook\n", encoding="utf-8"
    )
    _git(repo, "add", "hw/sim/sim_assertions.cpp")
    _git(repo, "commit", "-q", "-m", "edit sim_assertions")
    sim_assert_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert sim_assert_non_rtl != native_res_non_rtl

    (repo / "tests/fixtures/ci_real_program_budgets.json").write_text(
        json.dumps(
            {
                "case_seconds": {"ddr": {"hello_world": 99}},
                "job_overhead_seconds": {"ddr": {"CoreMark": 129, "Interrupts": 178}},
                "capped_plan_seconds": {"ddr": {}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", "tests/fixtures/ci_real_program_budgets.json")
    _git(repo, "commit", "-q", "-m", "edit budget")
    budget_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert budget_non_rtl != sim_assert_non_rtl

    _git(
        repo,
        "update-index",
        "--cacheinfo",
        f"160000,{'f' * 40},{identity.TIER1_SUBMODULES[0]}",
    )
    _git(repo, "commit", "-q", "-m", "bump submodule")
    sub_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    assert sub_non_rtl != budget_non_rtl

    # Verify fail-closed decision + skipped-attempt neutral history semantics.
    expected_jobs = identity.tier1_job_names("rvy-hybrid", matrix)
    marker = identity.build_marker(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        run_id=5000,
        run_number=101,
        run_attempt=1,
        commit="a" * 40,
        main_lifetime="1000",
        main_block="100",
        tier1_verilator_matrix=matrix,
    )
    matched = identity.cache_key("rvy-hybrid", base_key, "5000", "1")
    # Pick a commit SHA that does not trigger the 1-in-20 canary.
    non_canary_commit = next(
        f"{i:040x}"
        for i in range(1, 100)
        if not identity.canary_triggered("rvy-hybrid", base_key, f"{i:040x}")
    )

    def make_history(
        later_conclusion: str | None = "SKIPPED",
        later_status: str = "COMPLETED",
        origin_conclusion: str = "SUCCESS",
        include_current: bool = True,
        intervening_attempts: bool = True,
    ) -> dict[str, dict[int, ci_main_runs.Run]]:
        record_runs: dict[int, ci_main_runs.Run] = {
            100: ci_main_runs.Run(
                id=4999,
                number=100,
                push=True,
                commit="0" * 40,
                marked=False,
                attempts=(),
            ),
            101: ci_main_runs.Run(
                id=5000,
                number=101,
                push=True,
                commit="a" * 40,
                marked=False,
                attempts=(_attempt(1, "COMPLETED", "SUCCESS"),),
            ),
            102: ci_main_runs.Run(
                id=5001,
                number=102,
                push=True,
                commit="b" * 40,
                marked=False,
                attempts=(),
            ),
        }
        if include_current:
            record_runs[103] = ci_main_runs.Run(
                id=5002,
                number=103,
                push=True,
                commit=non_canary_commit,
                marked=False,
                attempts=(),
            )
        per_job: dict[str, dict[int, ci_main_runs.Run]] = {
            identity.RECORD_JOB_NAME: record_runs
        }
        aid = 10
        for job_name in expected_jobs:
            later_att = _attempt(
                aid + 1,
                later_status,
                later_conclusion,
                started="2026-12-25T02:00:00Z",
                completed=(
                    "2026-12-25T02:01:00Z" if later_status == "COMPLETED" else None
                ),
            )
            runs_map: dict[int, ci_main_runs.Run] = {
                100: ci_main_runs.Run(
                    id=4999,
                    number=100,
                    push=True,
                    commit="0" * 40,
                    marked=False,
                    attempts=(),
                ),
                101: ci_main_runs.Run(
                    id=5000,
                    number=101,
                    push=True,
                    commit="a" * 40,
                    marked=False,
                    attempts=(_attempt(aid, "COMPLETED", origin_conclusion),),
                ),
                102: ci_main_runs.Run(
                    id=5001,
                    number=102,
                    push=True,
                    commit="b" * 40,
                    marked=False,
                    attempts=(later_att,) if intervening_attempts else (),
                ),
            }
            if include_current:
                runs_map[103] = ci_main_runs.Run(
                    id=5002,
                    number=103,
                    push=True,
                    commit=non_canary_commit,
                    marked=False,
                    attempts=(),
                )
            per_job[job_name] = runs_map
            aid += 10
        return per_job

    clean = make_history(later_conclusion="SKIPPED")
    decision_hit = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="1",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: clean[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert decision_hit.run_programs is False

    # Empty main_run, missing current run in GitHub listing, or silent
    # missing-attempt intervening run all fail closed.
    dec_empty_main_run = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: clean[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert dec_empty_main_run.run_programs is True

    absent_current = make_history(include_current=False)
    dec_absent_current = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="1",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: absent_current[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert dec_absent_current.run_programs is True

    silent_intervening = make_history(intervening_attempts=False)
    dec_silent_intervening = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="1",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: silent_intervening[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert dec_silent_intervening.run_programs is True

    # PRs fail closed (main_block/main_lifetime are absent on pull_request).
    decision_pr = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="pull_request",
        gate_reuse=True,
        main_run="",
        main_lifetime="",
        main_block="",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: clean[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert decision_pr.run_programs is True

    # Force flags and FULL_RUN_PERIOD boundary force execution.
    for extra in (
        {"force_reuse": True},
        {"force_sim_reuse": True},
        {"main_run": str(ci_reuse.FULL_RUN_PERIOD)},
    ):
        decision_forced = identity.decide_run_programs(
            profile_name="rvy-hybrid",
            identity_key=base_key,
            event_name="push",
            gate_reuse=True,
            main_run=str(extra.get("main_run", "1")),
            main_lifetime="1000",
            main_block="100",
            no_rtl=False,
            force_reuse=bool(extra.get("force_reuse", False)),
            force_sim_reuse=bool(extra.get("force_sim_reuse", False)),
            commit=non_canary_commit,
            marker=marker,
            matched_key=matched,
            expected_job_names=expected_jobs,
            list_runs=lambda name: clean[name],
            current_run_id=5002,
            current_run_number=103,
        )
        assert decision_forced.run_programs is True

    # Failed, cancelled, timed-out, or in-progress later attempts fail closed.
    for status, conclusion in (
        ("COMPLETED", "FAILURE"),
        ("COMPLETED", "CANCELLED"),
        ("COMPLETED", "TIMED_OUT"),
        ("IN_PROGRESS", None),
    ):
        bad = make_history(later_conclusion=conclusion, later_status=status)
        dec = identity.decide_run_programs(
            profile_name="rvy-hybrid",
            identity_key=base_key,
            event_name="push",
            gate_reuse=True,
            main_run="1",
            main_lifetime="1000",
            main_block="100",
            no_rtl=False,
            force_reuse=False,
            force_sim_reuse=False,
            commit=non_canary_commit,
            marker=marker,
            matched_key=matched,
            expected_job_names=expected_jobs,
            list_runs=lambda name: bad[name],
            current_run_id=5002,
            current_run_number=103,
        )
        assert dec.run_programs is True, (status, conclusion)

    # Originating run with a skipped Tier-1 shard fails closed.
    skipped_origin = make_history(origin_conclusion="SKIPPED")
    dec_origin = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="1",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=lambda name: skipped_origin[name],
        current_run_id=5002,
        current_run_number=103,
    )
    assert dec_origin.run_programs is True

    # GitHub API errors fail closed.
    def failing_list(_name: str) -> dict[int, ci_main_runs.Run]:
        raise ci_main_runs.RunListError("API timeout")

    dec_api = identity.decide_run_programs(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        event_name="push",
        gate_reuse=True,
        main_run="1",
        main_lifetime="1000",
        main_block="100",
        no_rtl=False,
        force_reuse=False,
        force_sim_reuse=False,
        commit=non_canary_commit,
        marker=marker,
        matched_key=matched,
        expected_job_names=expected_jobs,
        list_runs=failing_list,
        current_run_id=5002,
        current_run_number=103,
    )
    assert dec_api.run_programs is True


def test_config_build_variables_match_sim_models() -> None:
    """Profile build-signature validation tracks ci_sim_models.MAKEFILE_BUILD_VARIABLES."""
    assert ci_config._makefile_build_variables() == tuple(
        ci_sim_models.MAKEFILE_BUILD_VARIABLES
    )


def _synthetic_hybrid_profiles(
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
            verilator_extra_args=HYBRID_ARGS,
            env=(("FROST_SAIL_RISCV_SIM", "cheri_sail_riscv_sim"),),
            supports_vector=supports_vector,
            tier1_unit_mark="cocotb_unit_rvy",
            identity_check=True,
        ),
    )


def _sample_native_spec(
    *,
    threads: int = 4,
    verilator_extra_args: str = " ".join(("-GPERF_COUNTERS=1", *HYBRID_ARGS)),
    cxx: str = "clang++",
    sim_fast_maint: int = 1,
) -> tuple[str, dict[str, object]]:
    spec: dict[str, object] = {
        "threads": threads,
        "assertions": 1,
        "random_start": 1,
        "runtime_ddr": 1,
        "portable": 1,
        "static_runtime": 1,
        "sim_mem_size_bytes": 262144,
        "sim_fast_maint": sim_fast_maint,
        "memory_link_stages": 0,
        "ddr_model_bytes": 67108864,
        "enable_cached_tier": 1,
        "misaligned_hw": 1,
        "verilator_extra_args": verilator_extra_args,
        "cxx": cxx,
    }
    return native_benchmark_runner.native_model_key(spec), spec


def test_tier1_identity_resolves_native_and_cocotb_in_both_native_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier-1 identity covers every shared and local cocotb/native model for native=0 and 1."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    for supports_vector in (False, True):
        profiles = _synthetic_hybrid_profiles(supports_vector=supports_vector)
        profile = ci_config.secondary_profile(profiles)
        assert profile is not None

        for native_flag in ("1", "0"):
            monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", native_flag)
            monkeypatch.setenv("FROST_SIM_CXX", "clang++")
            monkeypatch.setenv("FROST_NATIVE_CXX", "clang++")
            env = {
                "FROST_NATIVE_BENCHMARKS": native_flag,
                "FROST_SIM_CXX": "clang++",
                "FROST_NATIVE_CXX": "clang++",
            }
            sec = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
            prog_consumers = sec["tier1_sim_consumers"]["test-verilator-tier1"]
            consumed_keys = {
                key
                for sel in prog_consumers.values()
                for key in (*sel["shared"], *sel["local"])
            }

            resolved = identity.resolve_tier1_models(
                profile,
                sec["tier1_model_configs"],
                sec["tier1_verilator_matrix"],
                env=env,
                image_root=Path("/workspace"),
            )
            covered_keys = set(resolved.cocotb_models) | set(resolved.native_models)
            assert covered_keys == consumed_keys
            for row in prog_consumers.values():
                for model in ci_sim_models.local_lookup(row):
                    assert model["key"] in resolved.cocotb_models
                    assert model["key"] not in resolved.native_models
            assert set(resolved.cocotb_models).isdisjoint(set(resolved.native_models))

            sim_native = {
                m["key"]: m["native"]
                for bundle in sec["tier1_sim_matrix"]["include"]
                for m in bundle["models"]
                if "native" in m
            }
            # The three 64 KiB L1I programs share one additional hardware
            # sweep configuration in both native modes.
            # Vector jobs also separate standard and matrix vtype profiles.
            if native_flag == "1":
                assert len(resolved.native_models) == 2
                assert resolved.native_models == sim_native
                assert len(resolved.cocotb_models) == (26 if supports_vector else 24)
            else:
                assert resolved.native_models == {}
                assert sim_native == {}
                assert len(resolved.cocotb_models) == (27 if supports_vector else 25)

            # Typed payloads carrying explicit native entries in either "models"
            # or "native_models" reconcile identically.
            native_entries = [
                {"key": key, "native": spec}
                for key, spec in sorted(resolved.native_models.items())
            ]
            combined_payload = {
                **sec["tier1_model_configs"],
                "models": [*sec["tier1_model_configs"]["models"], *native_entries],
            }
            separate_payload = {
                **sec["tier1_model_configs"],
                "native_models": native_entries,
            }
            assert (
                identity.resolve_tier1_models(
                    profile,
                    combined_payload,
                    sec["tier1_verilator_matrix"],
                    env=env,
                    image_root=Path("/workspace"),
                )
                == resolved
            )
            assert (
                identity.resolve_tier1_models(
                    profile,
                    separate_payload,
                    sec["tier1_verilator_matrix"],
                    env=env,
                    image_root=Path("/workspace"),
                )
                == resolved
            )

    # Local (single-test) native specs are also planned and covered, not just shared ones.
    profiles_scalar = _synthetic_hybrid_profiles(supports_vector=False)
    profile_scalar = ci_config.secondary_profile(profiles_scalar)
    assert profile_scalar is not None
    single_native_matrix = {
        "include": [
            {
                "mem_config": "ddr",
                "verilator_threads": 1,
                "config_profile": "rvy-hybrid",
                "verilator_extra_args": " ".join(HYBRID_ARGS),
                "profile_env": {"FROST_SAIL_RISCV_SIM": "cheri_sail_riscv_sim"},
                "shard": {
                    "name": "Real Programs (Single native)",
                    "pytest_mark": "cocotb_real_program",
                    "pytest_filter": "test_real_program and [strings_test]",
                },
            }
        ]
    }
    planned_single = identity.plan_tier1_models(
        profile_scalar,
        single_native_matrix,
        env={
            "FROST_NATIVE_BENCHMARKS": "1",
            "FROST_SIM_CXX": "clang++",
            "FROST_NATIVE_CXX": "clang++",
        },
    )
    assert planned_single.cocotb_models == {}
    assert len(planned_single.native_models) == 1
    assert planned_single.test_names == ["strings_test"]
    planned_single_off = identity.plan_tier1_models(
        profile_scalar,
        single_native_matrix,
        env={
            "FROST_NATIVE_BENCHMARKS": "0",
            "FROST_SIM_CXX": "clang++",
            "FROST_NATIVE_CXX": "clang++",
        },
    )
    assert len(planned_single_off.cocotb_models) == 1
    assert planned_single_off.native_models == {}


def test_tier1_identity_native_mutations_bust_digest_and_prevent_false_skip(
    tmp_path: Path,
) -> None:
    """Editing main.cpp, native harness/Makefile/vlt, compiler, or native spec busts identity."""
    profile = _synthetic_hybrid_profiles(supports_vector=False)[1]
    repo = _make_git_repo_for_non_rtl(tmp_path)
    matrix = {
        "include": [
            {
                "mem_config": "ddr",
                "shard": {"name": "Real Programs (CoreMark)"},
                "config_profile": "rvy-hybrid",
            },
            {
                "mem_config": "ddr",
                "shard": {"name": "Real Programs (Interrupts)"},
                "config_profile": "rvy-hybrid",
            },
        ]
    }
    native_k1, native_s1 = _sample_native_spec()
    native_k2, native_s2 = _sample_native_spec(
        threads=1, verilator_extra_args=" ".join(HYBRID_ARGS)
    )
    native_models = {native_k1: native_s1, native_k2: native_s2}
    cocotb_key = "a" * 24

    base_env = {
        "VERILATOR_VERSION": "5.054",
        "FROST_SIM_CXX": "clang++",
        "FROST_NATIVE_CXX": "clang++",
        "FROST_NATIVE_BENCHMARKS": "1",
        "FROST_VERILATOR_THREADS": "1",
        "FROST_RANDOM_START": "1",
    }
    base_non_rtl = identity.tier1_non_rtl_inputs_digest(
        repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
    )
    base_harness = identity.digest_native_harness_sources(repo)
    base_digests = {
        cocotb_key: "1" * 64,
        native_k1: ci_reuse.canonical_digest(
            {"kind": "native", "harness": base_harness, "cpp": "2" * 64}
        ),
        native_k2: ci_reuse.canonical_digest(
            {"kind": "native", "harness": base_harness, "cpp": "3" * 64}
        ),
    }
    base_key = identity.compute_identity_key(
        profile,
        tools_id="image-" + "a" * 64,
        models_cpp_digests=base_digests,
        native_models=native_models,
        non_rtl_digest=base_non_rtl,
        main_lifetime="1000",
        main_block="100",
        env=base_env,
    )
    assert identity.cache_key_prefix(profile.name, base_key).startswith(
        "ci-config-id-v2-rvy-hybrid-"
    )

    # Prepare a valid passing main-history marker for base_key.
    expected_jobs = identity.tier1_job_names("rvy-hybrid", matrix)
    marker = identity.build_marker(
        profile_name="rvy-hybrid",
        identity_key=base_key,
        run_id=5000,
        run_number=101,
        run_attempt=1,
        commit="a" * 40,
        main_lifetime="1000",
        main_block="100",
        tier1_verilator_matrix=matrix,
    )
    assert marker["schema"] == 2
    matched_key = identity.cache_key("rvy-hybrid", base_key, "5000", "1")
    non_canary_commit = next(
        f"{i:040x}"
        for i in range(1, 100)
        if not identity.canary_triggered("rvy-hybrid", base_key, f"{i:040x}")
    )
    clean_history: dict[str, dict[int, ci_main_runs.Run]] = {
        identity.RECORD_JOB_NAME: {
            100: ci_main_runs.Run(4999, 100, True, "0" * 40, False, ()),
            101: ci_main_runs.Run(
                5000, 101, True, "a" * 40, False, (_attempt(1, "COMPLETED", "SUCCESS"),)
            ),
            102: ci_main_runs.Run(5001, 102, True, non_canary_commit, False, ()),
        },
        **{
            job: {
                100: ci_main_runs.Run(4999, 100, True, "0" * 40, False, ()),
                101: ci_main_runs.Run(
                    5000,
                    101,
                    True,
                    "a" * 40,
                    False,
                    (_attempt(10 + idx, "COMPLETED", "SUCCESS"),),
                ),
                102: ci_main_runs.Run(5001, 102, True, non_canary_commit, False, ()),
            }
            for idx, job in enumerate(expected_jobs)
        },
    }
    assert (
        identity.decide_run_programs(
            profile_name="rvy-hybrid",
            identity_key=base_key,
            event_name="push",
            gate_reuse=True,
            main_run="1",
            main_lifetime="1000",
            main_block="100",
            no_rtl=False,
            force_reuse=False,
            force_sim_reuse=False,
            commit=non_canary_commit,
            marker=marker,
            matched_key=matched_key,
            expected_job_names=expected_jobs,
            list_runs=lambda name: clean_history[name],
            current_run_id=5001,
            current_run_number=102,
        ).run_programs
        is False
    )

    # Legacy schema=1 / v1 marker is refused fail-closed.
    legacy_marker = {**marker, "schema": 1}
    legacy_matched = f"ci-config-id-v1-rvy-hybrid-{base_key}-5000-1"
    assert (
        identity.validate_marker(
            legacy_marker,
            profile_name="rvy-hybrid",
            identity_key=base_key,
            main_lifetime="1000",
            main_block="100",
            matched_key=legacy_matched,
            expected_job_names=expected_jobs,
        )
        != ""
    )

    # Editing ONLY hw/sim/native/README.md does NOT bust non-RTL or harness digests.
    (repo / "hw/sim/native/README.md").write_text("# updated doc\n", encoding="utf-8")
    _git(repo, "add", "hw/sim/native/README.md")
    _git(repo, "commit", "-q", "-m", "edit native readme")
    assert (
        identity.tier1_non_rtl_inputs_digest(
            repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
        )
        == base_non_rtl
    )
    assert identity.digest_native_harness_sources(repo) == base_harness

    # Editing ANY tracked native source or adding a new native header busts BOTH
    # tier1_non_rtl_inputs_digest and digest_native_harness_sources, preventing a skip.
    prev_non_rtl = base_non_rtl
    prev_harness = base_harness
    for rel in (
        "hw/sim/native/main.cpp",
        "hw/sim/native/Makefile",
        "hw/sim/native/coremark_report.h",
        "hw/sim/native/checkpoint_serializers.h",
        "hw/sim/native/frost_native.vlt",
        "hw/sim/native/frost_native_random_start.vlt",
        "hw/sim/native/tag_adapter.h",
        "hw/sim/rvy_options.mk",
        "tests/sim_rvy.py",
        "hw/sim/ddr_line_monitor.sv",
    ):
        target = repo / rel
        target.write_text(f"// mutated {rel}\n", encoding="utf-8")
        _git(repo, "add", rel)
        _git(repo, "commit", "-q", "-m", f"edit {rel}")
        new_non_rtl = identity.tier1_non_rtl_inputs_digest(
            repo, matrix, app_dirs=["hello_world"], test_names=["hello_world"]
        )
        new_harness = identity.digest_native_harness_sources(repo)
        assert new_non_rtl != prev_non_rtl, rel
        assert new_harness != prev_harness, rel
        new_key = identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests=base_digests,
            native_models=native_models,
            non_rtl_digest=new_non_rtl,
            main_lifetime="1000",
            main_block="100",
            env=base_env,
        )
        assert new_key != base_key, rel
        # Even if the old marker were restored, decide_run_programs must refuse skip.
        assert (
            identity.decide_run_programs(
                profile_name="rvy-hybrid",
                identity_key=new_key,
                event_name="push",
                gate_reuse=True,
                main_run="1",
                main_lifetime="1000",
                main_block="100",
                no_rtl=False,
                force_reuse=False,
                force_sim_reuse=False,
                commit=non_canary_commit,
                marker=marker,
                matched_key=matched_key,
                expected_job_names=expected_jobs,
                list_runs=lambda name: clean_history[name],
                current_run_id=5001,
                current_run_number=102,
            ).run_programs
            is True
        )
        prev_non_rtl = new_non_rtl
        prev_harness = new_harness

    # Mutating a native model's generated C++ digest alone busts identity_key.
    mutated_digests = {**base_digests, native_k2: "9" * 64}
    assert (
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests=mutated_digests,
            native_models=native_models,
            non_rtl_digest=base_non_rtl,
            main_lifetime="1000",
            main_block="100",
            env=base_env,
        )
        != base_key
    )

    # Mutating a native spec field (e.g. sim_fast_maint) busts identity_key.
    alt_k2, alt_s2 = _sample_native_spec(
        threads=1, verilator_extra_args=" ".join(HYBRID_ARGS), sim_fast_maint=0
    )
    assert alt_k2 != native_k2
    assert (
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests={
                cocotb_key: base_digests[cocotb_key],
                native_k1: base_digests[native_k1],
                alt_k2: base_digests[native_k2],
            },
            native_models={native_k1: native_s1, alt_k2: alt_s2},
            non_rtl_digest=base_non_rtl,
            main_lifetime="1000",
            main_block="100",
            env=base_env,
        )
        != base_key
    )

    # Native compiler and flag overrides bust identity_key.
    for env_override in (
        {"FROST_NATIVE_CXX": "g++"},
        {"CXX_OPT_FAST": "-O2"},
        {"CXX_OPT_SLOW": "-O1"},
        {"CXX_OPT_GLOBAL": "-O3"},
        {"NATIVE_LDFLAGS": "-Wl,--gc-sections"},
    ):
        assert (
            identity.compute_identity_key(
                profile,
                tools_id="image-" + "a" * 64,
                models_cpp_digests=base_digests,
                native_models=native_models,
                non_rtl_digest=base_non_rtl,
                main_lifetime="1000",
                main_block="100",
                env={**base_env, **env_override},
            )
            != base_key
        )

    # Switching FROST_NATIVE_BENCHMARKS from 1 to 0 produces a distinct key.
    non_native_key = identity.compute_identity_key(
        profile,
        tools_id="image-" + "a" * 64,
        models_cpp_digests={cocotb_key: base_digests[cocotb_key]},
        native_models={},
        non_rtl_digest=base_non_rtl,
        main_lifetime="1000",
        main_block="100",
        env={**base_env, "FROST_NATIVE_BENCHMARKS": "0"},
    )
    assert non_native_key != base_key


def test_tier1_identity_fails_closed_on_unrecognized_or_mismatched_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown descriptors, spec tampering, flag drift, and missing specs fail closed."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    native_key, native_spec = _sample_native_spec()

    # Unrecognized or malformed descriptors fail closed in both parser and elaborator.
    bad_descriptor = "unsupported or malformed model descriptor"
    bad_entries: list[tuple[dict[str, object], str]] = [
        ({"key": "rvv-256", "vlen": 256}, bad_descriptor),
        ({"key": "unknown-1", "custom": {"a": "b"}}, bad_descriptor),
        ({"key": "missing-payload"}, bad_descriptor),
        (
            {"key": native_key, "config": {"TOPLEVEL": "frost"}, "native": native_spec},
            bad_descriptor,
        ),
        (
            {"key": "a" * 24, "config": {"TOPLEVEL": "frost"}, "extra": 1},
            bad_descriptor,
        ),
        ({"key": native_key, "native": native_spec, "extra": 1}, bad_descriptor),
        (
            {"key": "wrong-native-key", "native": native_spec},
            "native model key mismatch",
        ),
        (
            {"key": native_key, "native": {**native_spec, "unknown_field": 1}},
            "unexpected=['unknown_field']",
        ),
        (
            {
                "key": native_key,
                "native": {k: v for k, v in native_spec.items() if k != "cxx"},
            },
            "missing=['cxx']",
        ),
        (
            {"key": native_key, "native": {**native_spec, "threads": 0}},
            "field 'threads' must be >= 1",
        ),
        (
            {"key": native_key, "native": {**native_spec, "assertions": True}},
            "field 'assertions' must be a non-negative int",
        ),
        (
            {"key": native_key, "native": {**native_spec, "cxx": " clang++ "}},
            "non-normalized cxx",
        ),
    ]
    work = tmp_path / "work"
    for bad, diagnostic in bad_entries:
        with pytest.raises(ValueError, match=re.escape(diagnostic)):
            identity.parse_model_configs_payload([bad])
        with pytest.raises(ValueError, match=re.escape(diagnostic)):
            identity.elaborate_all_models(
                [bad],
                work,
                elaborator=lambda *_: pytest.fail(
                    "invalid cocotb model reached elaboration"
                ),
                native_elaborator=lambda *_: pytest.fail(
                    "invalid native model reached elaboration"
                ),
            )
        assert not work.exists()

    # Unknown top-level keys and duplicate model keys fail closed.
    with pytest.raises(ValueError, match="top-level keys"):
        identity.parse_model_configs_payload({"models": [], "rvv_models": []})
    for field in ("apps", "tests"):
        with pytest.raises(ValueError, match=f"'{field}' must be a list of strings"):
            identity.parse_model_configs_payload({"models": [], field: ["valid", 42]})
    with pytest.raises(ValueError, match="duplicate"):
        identity.parse_model_configs_payload(
            {
                "models": [{"key": native_key, "native": native_spec}],
                "native_models": [{"key": native_key, "native": native_spec}],
            }
        )
    with pytest.raises(ValueError, match="unsupported or malformed"):
        identity.parse_model_configs_payload(
            {
                "models": [],
                "native_models": [{"key": "a" * 24, "config": {"TOPLEVEL": "frost"}}],
            }
        )

    # Reconcile rejects flag drift, explicit empty native_models, or missing native specs.
    profiles = _synthetic_hybrid_profiles(supports_vector=False)
    profile = ci_config.secondary_profile(profiles)
    assert profile is not None
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_SIM_CXX", "clang++")
    monkeypatch.setenv("FROST_NATIVE_CXX", "clang++")
    sec_on = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "0")
    sec_off = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))

    # Plan created with native=1 evaluated under native=0 (and vice versa) fails closed.
    with pytest.raises(ValueError, match="cocotb models do not match"):
        identity.resolve_tier1_models(
            profile,
            sec_on["tier1_model_configs"],
            sec_on["tier1_verilator_matrix"],
            env={"FROST_NATIVE_BENCHMARKS": "0", "FROST_SIM_CXX": "clang++"},
            image_root=Path("/workspace"),
        )
    with pytest.raises(ValueError, match="cocotb models do not match"):
        identity.resolve_tier1_models(
            profile,
            sec_off["tier1_model_configs"],
            sec_off["tier1_verilator_matrix"],
            env={"FROST_NATIVE_BENCHMARKS": "1", "FROST_SIM_CXX": "clang++"},
            image_root=Path("/workspace"),
        )

    # Explicit native_models: [] under native=1 fails closed instead of silently skipping.
    with pytest.raises(ValueError, match="native models do not match"):
        identity.resolve_tier1_models(
            profile,
            {**sec_on["tier1_model_configs"], "native_models": []},
            sec_on["tier1_verilator_matrix"],
            env={"FROST_NATIVE_BENCHMARKS": "1", "FROST_SIM_CXX": "clang++"},
            image_root=Path("/workspace"),
        )

    # compute_identity_key rejects missing/extra native digests or native models under flag=0.
    with pytest.raises(ValueError, match="missing from models_cpp_digests"):
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests={"a" * 24: "1" * 64},
            native_models={native_key: native_spec},
            non_rtl_digest="0" * 64,
            main_lifetime="1000",
            main_block="100",
            env={"FROST_NATIVE_BENCHMARKS": "1"},
        )
    with pytest.raises(ValueError, match="native_models mapping is required"):
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests={native_key: "1" * 64},
            non_rtl_digest="0" * 64,
            main_lifetime="1000",
            main_block="100",
            env={"FROST_NATIVE_BENCHMARKS": "1"},
        )
    with pytest.raises(
        ValueError, match="must be empty when FROST_NATIVE_BENCHMARKS=0"
    ):
        identity.compute_identity_key(
            profile,
            tools_id="image-" + "a" * 64,
            models_cpp_digests={native_key: "1" * 64},
            native_models={native_key: native_spec},
            non_rtl_digest="0" * 64,
            main_lifetime="1000",
            main_block="100",
            env={"FROST_NATIVE_BENCHMARKS": "0"},
        )

    # Symlinks in or at the native source directory and missing files fail closed.
    sym_repo = _make_git_repo_for_non_rtl(tmp_path / "sym")
    native = sym_repo / "hw/sim/native"
    moved = tmp_path / "native-sources"
    for directory in (native, native.parent, native.parent.parent):
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
        with pytest.raises(ValueError, match="symlinked native directory"):
            identity.digest_native_harness_sources(sym_repo)
        directory.unlink()
        moved.rename(directory)
    (sym_repo / "hw/sim/native/evil.h").symlink_to(sym_repo / "hw/sim/native/main.cpp")
    with pytest.raises(ValueError, match="symlinked"):
        identity.digest_native_harness_sources(sym_repo)
    (sym_repo / "hw/sim/native/evil.h").unlink()
    (sym_repo / "hw/sim/native/main.cpp").unlink()
    with pytest.raises(ValueError, match="missing required native simulator files"):
        identity.digest_native_harness_sources(sym_repo)

    # Profile mismatch and unknown plan_case_for descriptor fail closed in plan_tier1_models.
    bad_profile_matrix = {
        "include": [
            {
                **sec_on["tier1_verilator_matrix"]["include"][0],
                "config_profile": "wrong-profile",
            }
        ]
    }
    with pytest.raises(ValueError, match="targets profile"):
        identity.plan_tier1_models(profile, bad_profile_matrix)

    bad_extra_matrix = {
        "include": [
            {
                **sec_on["tier1_verilator_matrix"]["include"][0],
                "verilator_extra_args": "+define+WRONG",
            }
        ]
    }
    with pytest.raises(ValueError, match="verilator_extra_args"):
        identity.plan_tier1_models(profile, bad_extra_matrix)

    bad_mem_matrix = {
        "include": [
            {
                **sec_on["tier1_verilator_matrix"]["include"][0],
                "mem_config": "bram",
            }
        ]
    }
    with pytest.raises(ValueError, match="non-DDR"):
        identity.plan_tier1_models(profile, bad_mem_matrix)

    bad_cov_row = sec_on["tier1_verilator_matrix"]["include"][0]
    bad_cov_matrix = {
        "include": [
            {
                **bad_cov_row,
                "shard": {**bad_cov_row["shard"], "coverage": ["ddr"]},
            }
        ]
    }
    with pytest.raises(ValueError, match="enables coverage"):
        identity.plan_tier1_models(profile, bad_cov_matrix)

    one_row_matrix = {"include": [sec_on["tier1_verilator_matrix"]["include"][0]]}
    with monkeypatch.context() as mp:
        mp.setattr(
            ci_sim_plan,
            "plan_case_for",
            lambda *_args, **_kwargs: {"vlen": 256},
        )
        with pytest.raises(ValueError, match="unrecognized descriptor keys"):
            identity.plan_tier1_models(profile, one_row_matrix)
    with monkeypatch.context() as mp:
        mp.setattr(
            ci_sim_plan,
            "plan_case_for",
            lambda *_args, **_kwargs: {"native": native_spec, "extra": 1},
        )
        with pytest.raises(ValueError, match="unrecognized native descriptor keys"):
            identity.plan_tier1_models(profile, one_row_matrix)


def test_elaborate_native_model_invokes_vtop_mk_and_normalizes_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """elaborate_native_model targets Vtop.mk without C++ compile and catches main.cpp edits."""
    repo = _make_git_repo_for_non_rtl(tmp_path / "repo")
    native_key, native_spec = _sample_native_spec()
    commands: list[list[str]] = []

    def fake_run(
        cmd: list[str], *, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[str]:
        assert check is True
        assert "THREADS" not in env
        assert "CXX" not in env
        assert env.get("FROST_SKIP_SUBMODULE_INIT") == "1"
        commands.append(list(cmd))
        vtop_mk = Path(cmd[3])
        assert vtop_mk.name == "Vtop.mk"
        model_dir = vtop_mk.parent
        model_dir.mkdir(parents=True, exist_ok=True)
        vtop_mk.write_text("# generated Vtop.mk\n", encoding="utf-8")
        (model_dir / ".build-config").write_text(
            f"--Mdir {model_dir} -f {repo}/hw/rtl/frost.f|CXX=clang++|OPT_FAST=-O3\n",
            encoding="utf-8",
        )
        (model_dir / "Vtop.cpp").write_text(
            '// DESCRIPTION: generated\n#line 10 "frost.sv"\nint eval() { return 1; }\n',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(identity.subprocess, "run", fake_run)

    key_a, digest_a = identity.elaborate_native_model(
        native_key,
        native_spec,
        tmp_path / "work_a",
        root=repo,
        base_env={"FROST_NATIVE_CXX": "clang++", "THREADS": "99", "CXX": "bad"},
    )
    key_b, digest_b = identity.elaborate_native_model(
        native_key,
        native_spec,
        tmp_path / "work_b",
        root=repo,
        base_env={"FROST_NATIVE_CXX": "clang++"},
    )
    assert key_a == key_b == native_key
    assert digest_a == digest_b
    assert commands[0][:3] == ["make", "-C", str((repo / "hw/sim/native").resolve())]

    # Working-tree edit to hw/sim/native/main.cpp immediately changes the native digest.
    (repo / "hw/sim/native/main.cpp").write_text("// changed main\n", encoding="utf-8")
    _, digest_c = identity.elaborate_native_model(
        native_key,
        native_spec,
        tmp_path / "work_c",
        root=repo,
        base_env={"FROST_NATIVE_CXX": "clang++"},
    )
    assert digest_c != digest_a

    # Missing Vtop.mk or .build-config from native elaboration fails closed.
    def fake_run_missing_stamp(
        cmd: list[str], *, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[str]:
        del env, check
        vtop_mk = Path(cmd[3])
        vtop_mk.parent.mkdir(parents=True, exist_ok=True)
        vtop_mk.write_text("# Vtop.mk without .build-config\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(identity.subprocess, "run", fake_run_missing_stamp)
    with pytest.raises(ValueError, match="did not produce Vtop.mk and .build-config"):
        identity.elaborate_native_model(
            native_key,
            native_spec,
            tmp_path / "work_missing",
            root=repo,
            base_env={"FROST_NATIVE_CXX": "clang++"},
        )


def test_tier1_identity_cli_compute_end_to_end_both_native_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI compute covers all cocotb + native models under native=1 and cocotb-only under 0."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    profiles = _synthetic_hybrid_profiles(supports_vector=False)
    orig_resolve = ci_config.resolve_profile
    monkeypatch.setattr(
        ci_config,
        "resolve_profile",
        lambda name=None, env=None: orig_resolve(name, env, profiles=profiles),
    )

    seen_cocotb: list[str] = []
    seen_native: list[str] = []

    def fake_cocotb(
        model_key: str,
        config: dict[str, str],
        _work_dir: Path,
        *,
        root: Path = identity.ROOT,
        base_env: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        del root, base_env
        seen_cocotb.append(model_key)
        return model_key, ci_reuse.canonical_digest(
            {"cocotb": model_key, "cfg": config}
        )

    def fake_native(
        model_key: str,
        spec: dict[str, object],
        _work_dir: Path,
        *,
        root: Path = identity.ROOT,
        base_env: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        del root, base_env
        seen_native.append(model_key)
        return model_key, ci_reuse.canonical_digest({"native": model_key, "spec": spec})

    monkeypatch.setattr(identity, "elaborate_model_config", fake_cocotb)
    monkeypatch.setattr(identity, "elaborate_native_model", fake_native)
    monkeypatch.setenv("FROST_SIM_CXX", "clang++")
    monkeypatch.setenv("FROST_NATIVE_CXX", "clang++")

    outputs: dict[str, dict[str, str]] = {}
    for native_flag in ("1", "0"):
        seen_cocotb.clear()
        seen_native.clear()
        monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", native_flag)
        sec = ci_sim_plan.plan_secondary(profiles, image_root=Path("/workspace"))
        models_file = tmp_path / f"models_{native_flag}.json"
        matrix_file = tmp_path / f"matrix_{native_flag}.json"
        out_file = tmp_path / f"compute_{native_flag}.out"
        models_file.write_text(json.dumps(sec["tier1_model_configs"]), encoding="utf-8")
        matrix_file.write_text(
            json.dumps(sec["tier1_verilator_matrix"]), encoding="utf-8"
        )
        command = [
            "compute",
            "--profile",
            "rvy-hybrid",
            "--tools-id",
            "image-" + "a" * 64,
            "--model-configs-file",
            str(models_file),
            "--verilator-matrix-file",
            str(matrix_file),
            "--main-lifetime",
            "1000",
            "--main-block",
            "100",
            "--verilator-version",
            "5.054",
            "--workers",
            "2",
            "--image-root",
            "/workspace",
            "--output-file",
            str(out_file),
        ]
        rc = identity.main(command)
        assert rc == 0
        parsed_out = dict(
            line.split("=", 1)
            for line in out_file.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        assert parsed_out["cache_prefix"].startswith("ci-config-id-v2-rvy-hybrid-")
        outputs[native_flag] = parsed_out
        if native_flag == "1":
            assert len(seen_cocotb) == 24
            assert len(seen_native) == 2
        else:
            assert len(seen_cocotb) == 25
            assert len(seen_native) == 0

            # Keep every other input fixed. Only --root's Sail base changes.
            monkeypatch.setattr(
                identity, "tier1_non_rtl_inputs_digest", lambda *args, **kwargs: "same"
            )
            sail = tmp_path / profiles[1].sail_config
            sail.parent.mkdir(parents=True)
            keys = []
            for value in (1, 2, 1):
                sail.write_text(json.dumps({"probe": value}))
                out_file.unlink()
                assert identity.main([*command, "--root", str(tmp_path)]) == 0
                values = dict(
                    line.split("=", 1) for line in out_file.read_text().splitlines()
                )
                keys.append(values["identity_key"])
            assert keys[0] == keys[2] != keys[1]
            sail.unlink()
            with pytest.raises(ValueError, match="sail_config"):
                identity.main([*command, "--root", str(tmp_path)])

    assert outputs["1"]["identity_key"] != outputs["0"]["identity_key"]


def test_profile_sail_file_reaches_runner_and_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Follow the selected file through matrix selection, TestRIG and reuse."""
    import ci_testrig
    import test_testrig

    directory = tmp_path / "verif" / "testrig"
    directory.mkdir(parents=True)
    config = test_testrig.load_sail_json(test_testrig.SAIL_CONFIG)
    (directory / "sail_frost.json").write_text(json.dumps(config))
    original = test_testrig.SAIL_CONFIG
    overlay = original.with_name("sail_frost_wfi.json")
    (directory / overlay.name).write_bytes(overlay.read_bytes())
    path = directory / "custom.json"
    config["probe"] = 37
    path.write_text(json.dumps(config))
    monkeypatch.setattr(ci_config, "__file__", str(tmp_path / "tests" / "ci_config.py"))
    base, hybrid = _synthetic_hybrid_profiles()
    hybrid = replace(hybrid, sail_config="verif/testrig/custom.json")
    purecap = replace(
        ci_config.PROFILES[2],
        enabled=True,
        verilator_extra_args=(
            "+define+FROST_RVY=1",
            "+define+FROST_RVY_HYBRID=1",
            "-GVECTOR=0",
        ),
        sail_config=hybrid.sail_config,
    )
    profiles = (base, hybrid, purecap)
    push = ci_sim_plan.plan_secondary(profiles)
    weekly = ci_sim_plan.plan_tier3(profiles)
    resolve = ci_config.resolve_profile
    monkeypatch.setattr(
        ci_config, "resolve_profile", lambda: resolve(profiles=profiles)
    )

    def probe() -> int:
        output = test_testrig.write_sail_config(31, tmp_path, wfi_mode=True)
        actual = test_testrig.load_sail_json(output)
        assert actual["probe"] == 37
        assert any(
            region["size"]["value"] == "0x80000000"
            for region in actual["memory"]["regions"]
        )
        return 17

    monkeypatch.setattr(test_testrig, "main", probe)
    monkeypatch.delenv("FROST_CI_PROFILE", raising=False)
    with pytest.raises(ValueError, match="requires FROST_CI_PROFILE"):
        ci_testrig.main()
    for matrix in (
        push["tier1_testrig_matrix"],
        weekly["tier3_testrig_matrix"],
        weekly["tier2_weekly_matrix"],
    ):
        for row in matrix["include"]:
            monkeypatch.setenv("FROST_CI_PROFILE", row["config_profile"])
            monkeypatch.setenv("FROST_SAIL_CONFIG", row["sail_config"])
            assert ci_testrig.main() == 17
            assert test_testrig.SAIL_CONFIG == original
    monkeypatch.setenv("FROST_SAIL_CONFIG", ci_config.DEFAULT_SAIL_CONFIG)
    with pytest.raises(ValueError, match="disagrees"):
        ci_testrig.main()

    def key() -> str:
        return identity.compute_identity_key(
            hybrid,
            tools_id="tools",
            models_cpp_digests={"model": "cpp"},
            non_rtl_digest="inputs",
            main_lifetime="20",
            main_block="2",
        )

    before = key()
    config["probe"] = 42
    path.write_text(json.dumps(config))
    assert key() != before
    assert ci_config.effective_build_signature(
        hybrid
    ) == ci_config.effective_build_signature(
        replace(hybrid, sail_config=ci_config.DEFAULT_SAIL_CONFIG)
    )
    for invalid in (
        "../custom.json",
        "verif/testrig/../testrig/custom.json",
        str(path),
    ):
        with pytest.raises(ValueError, match="sail_config"):
            ci_config.validate_profiles((base, replace(hybrid, sail_config=invalid)))
    with pytest.raises(ValueError, match="ordinary programs"):
        ci_config.validate_profiles(
            (base, replace(hybrid, software_abi="rv64y_purecap"))
        )
    with pytest.raises(ValueError, match="reserved"):
        ci_config.validate_profile_env_mapping(
            {"FROST_SAIL_CONFIG": hybrid.sail_config}
        )
