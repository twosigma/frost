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

"""Verify opt-in RANDOM_START and DDR profile support in hw/sim/native."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "hw" / "sim" / "native"
NATIVE_MAKEFILE = NATIVE_DIR / "Makefile"
NATIVE_MAIN_CPP = NATIVE_DIR / "main.cpp"
NATIVE_VLT = NATIVE_DIR / "frost_native.vlt"
NATIVE_RANDOM_START_VLT = NATIVE_DIR / "frost_native_random_start.vlt"
NATIVE_CHECKPOINT_SERIALIZERS = NATIVE_DIR / "checkpoint_serializers.h"
SIM_ASSERTIONS_CPP = REPO_ROOT / "hw" / "sim" / "sim_assertions.cpp"

for _path in (REPO_ROOT / "verif", REPO_ROOT / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import ddr_timing  # noqa: E402

_ISOLATED_ENV_VARS = {
    "THREADS",
    "ASSERTIONS",
    "SAVABLE",
    "RANDOM_START",
    "RUNTIME_DDR",
    "PORTABLE",
    "STATIC_RUNTIME",
    "DDR_MODEL_BYTES",
    "DDR_MODEL_LATENCY",
    "DDR_MODEL_LATENCY_JITTER",
    "DDR_MODEL_REORDER",
    "DDR_MODEL_STRESS",
    "DDR_MODEL_MAX_STALL",
    "DDR_MODEL_WATCHDOG",
    "DDR_MODEL_SEED_RD",
    "DDR_MODEL_SEED_WR",
    "DDR_MODEL_SEED_AR",
    "DDR_MODEL_SEED_AW",
    "DDR_MODEL_SEED_W",
    "FROST_DDR_PROFILE_ARGS",
    "FROST_DDR_TIMING_ARGS",
    "FROST_DDR_MODEL_SEED",
    "FROST_RANDOM_START",
    "FROST_RANDOM_START_SEED",
    "FROST_RANDOM_START_VERILATOR_SEED",
    "FROST_RVY",
    "FROST_VERILATOR_EXTRA_ARGS",
    "EXTRA_RUN_ARGS",
}


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ISOLATED_ENV_VARS}
    if extra:
        env.update(extra)
    return env


def _inspect_make(
    sim_build: Path,
    cli_args: tuple[str, ...] = (),
    env_overrides: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return (MODEL_TAG, RUN_ARGS, .build-config contents) for hw/sim/native/Makefile."""
    env = _clean_env(env_overrides)
    probe = subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "--no-print-directory",
            f"SIM_BUILD={sim_build}",
            *cli_args,
            "--eval",
            "print-meta:; @printf 'TAG=%s\\nRUN=%s\\n' "
            "$(call shell_quote,$(MODEL_TAG)) $(call shell_quote,$(RUN_ARGS))",
            "print-meta",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    fields: dict[str, str] = {}
    for line in probe.stdout.splitlines():
        key, value = line.split("=", 1)
        fields[key] = value
    tag = fields["TAG"]
    stamp = sim_build / f"model_{tag}" / ".build-config"
    subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "--no-print-directory",
            f"SIM_BUILD={sim_build}",
            *cli_args,
            str(stamp),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return tag, fields["RUN"], stamp.read_text(encoding="utf-8")


def test_default_build_config_and_model_tag_unchanged_with_ambient_cocotb_env(
    tmp_path: Path,
) -> None:
    """Default RANDOM_START=0/RUNTIME_DDR=0 ignores ambient cocotb seed/profile env."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    clean_sb = tmp_path / "clean"
    ambient_sb = tmp_path / "ambient"
    clean_tag, clean_run, clean_cfg = _inspect_make(clean_sb)
    ambient_tag, ambient_run, ambient_cfg = _inspect_make(
        ambient_sb,
        env_overrides={
            "FROST_RANDOM_START": "1",
            "FROST_RANDOM_START_SEED": "job-ambient-123",
            "FROST_RANDOM_START_VERILATOR_SEED": "98765",
            "FROST_DDR_MODEL_SEED": "4",
            "FROST_DDR_TIMING_ARGS": (
                "-GDDR_MODEL_LATENCY=41 -GDDR_MODEL_LATENCY_JITTER=31 "
                "-GDDR_MODEL_REORDER=1"
            ),
            "FROST_DDR_PROFILE_ARGS": (
                "+ddr_stress=1 +ddr_max_stall=3 +ddr_watchdog=1024 "
                "+ddr_rd_seed=30540 +ddr_wr_seed=44607 +ddr_ar_seed=8135 "
                "+ddr_aw_seed=27430 +ddr_w_seed=49253"
            ),
        },
    )

    assert clean_tag == "t1_a1_s0_host"
    assert ambient_tag == clean_tag
    assert "-DFROST_NATIVE_CACHED_START" in clean_cfg
    assert "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1" in clean_cfg
    assert ambient_cfg.replace(str(ambient_sb), str(clean_sb)) == clean_cfg
    assert ambient_run.replace(str(ambient_sb), str(clean_sb)) == clean_run
    for absent in (
        "--x-assign",
        "--x-initial",
        "--x-initial-edge",
        "FROST_RANDOM_START",
        "FROST_RUNTIME_DDR",
        "DDR_MODEL_LATENCY_JITTER",
        "DDR_MODEL_REORDER",
        "frost_native_random_start.vlt",
    ):
        assert absent not in clean_cfg
        assert absent not in ambient_cfg
    for absent_run in ("+verilator+", "+ddr_", "+DDR_MODEL_"):
        assert absent_run not in clean_run
        assert absent_run not in ambient_run


def test_random_start_and_runtime_ddr_makefile_flags_and_tags(tmp_path: Path) -> None:
    """Opt-in RANDOM_START=1 and DDR profile knobs emit expected tags, flags, and plusargs."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    sb = tmp_path / "sb"
    tag_r1_s1, run_r1_s1, cfg_r1_s1 = _inspect_make(
        sb,
        cli_args=("RANDOM_START=1", "FROST_RANDOM_START_SEED=parity-seed-1"),
    )
    tag_r1_s2, run_r1_s2, cfg_r1_s2 = _inspect_make(
        sb,
        cli_args=("RANDOM_START=1", "FROST_RANDOM_START_SEED=parity-seed-2"),
    )
    assert tag_r1_s1 == "t1_a1_s0_r1_host"
    assert tag_r1_s2 == tag_r1_s1
    # Changing only the startup seed must reuse the compiled model without churn.
    assert cfg_r1_s2 == cfg_r1_s1
    assert "-DFROST_NATIVE_CACHED_START" in cfg_r1_s1
    _, _, direct = _inspect_make(
        sb, cli_args=("RANDOM_START=1", "ENABLE_CACHED_TIER=0")
    )
    assert "-DFROST_NATIVE_CACHED_START" not in direct
    for required in (
        "frost_native_random_start.vlt",
        "--x-assign unique --x-initial unique --x-initial-edge +define+FROST_RANDOM_START",
        "-DFROST_NATIVE_RANDOM_START",
    ):
        assert required in cfg_r1_s1
    assert "+define+FROST_RUNTIME_DDR" not in cfg_r1_s1

    expected_seed_1 = random.Random("parity-seed-1").randint(1, 2**31 - 1)
    expected_seed_2 = random.Random("parity-seed-2").randint(1, 2**31 - 1)
    assert f"+verilator+rand+reset+2 +verilator+seed+{expected_seed_1}" in run_r1_s1
    assert f"+verilator+rand+reset+2 +verilator+seed+{expected_seed_2}" in run_r1_s2

    # Explicit Verilator seed takes precedence over string seed.
    _, run_explicit_seed, _ = _inspect_make(
        sb,
        cli_args=(
            "RANDOM_START=1",
            "FROST_RANDOM_START_SEED=parity-seed-1",
            "FROST_RANDOM_START_VERILATOR_SEED=0042",
        ),
    )
    assert "+verilator+rand+reset+2 +verilator+seed+42" in run_explicit_seed

    # RANDOM_START=1 without a seed still enables mode 2 unless EXTRA_RUN_ARGS overrides it.
    _, run_unseeded, _ = _inspect_make(sb, cli_args=("RANDOM_START=1",))
    assert "+verilator+rand+reset+2" in run_unseeded
    assert "+verilator+seed+" not in run_unseeded

    _, run_override, _ = _inspect_make(
        sb,
        cli_args=("RANDOM_START=1", "EXTRA_RUN_ARGS=+verilator+rand+reset+0"),
    )
    assert run_override.count("+verilator+rand+reset") == 1
    assert "+verilator+rand+reset+0" in run_override

    # Compile-time DDR jitter and reorder overrides without runtime DDR stay on default tag.
    tag_g, _, cfg_g = _inspect_make(
        sb,
        cli_args=("DDR_MODEL_LATENCY_JITTER=08", "DDR_MODEL_REORDER=1"),
    )
    assert tag_g == "t1_a1_s0_host"
    assert "-GDDR_MODEL_LATENCY_JITTER=8 -GDDR_MODEL_REORDER=1" in cfg_g
    assert "+define+FROST_RUNTIME_DDR" not in cfg_g

    # Standalone DDR_MODEL_LATENCY boundary values (0 and 65535) pass validation.
    for valid_lat in ("0", "65535"):
        tag_lat, _, cfg_lat = _inspect_make(
            sb,
            cli_args=(f"DDR_MODEL_LATENCY={valid_lat}",),
        )
        assert tag_lat == "t1_a1_s0_host"
        assert f"-GDDR_MODEL_LATENCY={valid_lat}" in cfg_lat

    # Textual FROST_RANDOM_START_SEED preserves internal whitespace (including
    # embedded newlines) after edge trimming, matching Python's str.strip() in
    # tests/test_run_cocotb.py.
    for raw_seed, expected_seed in (
        ("  two  spaces  ", 1035033127),
        ("two\nspaces", 2076941226),
    ):
        assert random.Random(raw_seed.strip()).randint(1, 2**31 - 1) == expected_seed
        _, run_ws_env, _ = _inspect_make(
            sb,
            cli_args=("RANDOM_START=1",),
            env_overrides={"FROST_RANDOM_START_SEED": raw_seed},
        )
        _, run_ws_cli, _ = _inspect_make(
            sb,
            cli_args=("RANDOM_START=1", f"FROST_RANDOM_START_SEED={raw_seed}"),
        )
        assert f"+verilator+rand+reset+2 +verilator+seed+{expected_seed}" in run_ws_env
        assert f"+verilator+rand+reset+2 +verilator+seed+{expected_seed}" in run_ws_cli

    for blank_seed in ("   ", "\n  \t\n"):
        _, run_ws_only, _ = _inspect_make(
            sb,
            cli_args=("RANDOM_START=1",),
            env_overrides={"FROST_RANDOM_START_SEED": blank_seed},
        )
        assert "+verilator+rand+reset+2" in run_ws_only
        assert "+verilator+seed+" not in run_ws_only

    # Explicit stress/seed knobs auto-enable RUNTIME_DDR (_d1) and emit matching plusargs.
    tag_stress, run_stress, cfg_stress = _inspect_make(
        sb,
        cli_args=(
            "RANDOM_START=1",
            "DDR_MODEL_STRESS=1",
            "DDR_MODEL_MAX_STALL=03",
            "DDR_MODEL_WATCHDOG=2048",
            "DDR_MODEL_SEED_RD=30540",
            "DDR_MODEL_SEED_WR=44607",
            "DDR_MODEL_SEED_AR=8135",
            "DDR_MODEL_SEED_AW=27430",
            "DDR_MODEL_SEED_W=49253",
        ),
    )
    assert tag_stress == "t1_a1_s0_r1_d1_host"
    assert "+define+FROST_RUNTIME_DDR" in cfg_stress
    for plusarg in (
        "+ddr_stress=1",
        "+ddr_max_stall=3",
        "+ddr_watchdog=2048",
        "+ddr_rd_seed=30540",
        "+ddr_wr_seed=44607",
        "+ddr_ar_seed=8135",
        "+ddr_aw_seed=27430",
        "+ddr_w_seed=49253",
    ):
        assert plusarg in run_stress

    # RUNTIME_DDR=1 forwards verif/ddr_timing.py Profile plusargs and timing args cleanly.
    profile = ddr_timing.Profile.resolve(
        {
            "FROST_DDR_MODEL_SEED": "4",
            "FROST_VERILATOR_EXTRA_ARGS": (
                "-GDDR_MODEL_LATENCY=41 -GDDR_MODEL_LATENCY_JITTER=31 "
                "-GDDR_MODEL_REORDER=1"
            ),
        },
        "frost",
    )
    timing_args = " ".join(f"-G{k}={v}" for k, v in profile.timing.items())
    tag_prof, run_prof, cfg_prof = _inspect_make(
        sb,
        cli_args=("RUNTIME_DDR=1",),
        env_overrides={
            "FROST_DDR_TIMING_ARGS": timing_args,
            "FROST_DDR_PROFILE_ARGS": profile.plusargs(),
        },
    )
    assert tag_prof == "t1_a1_s0_d1_host"
    assert "+define+FROST_RUNTIME_DDR" in cfg_prof
    assert "+DDR_MODEL_LATENCY=41" in run_prof
    assert "+DDR_MODEL_LATENCY_JITTER=31" in run_prof
    assert "+DDR_MODEL_REORDER=1" in run_prof
    assert profile.plusargs() in run_prof


@pytest.mark.parametrize(
    ("cli_args", "error_substr"),
    [
        (("RANDOM_START=2",), "RANDOM_START must be 0 or 1"),
        (("RANDOM_START=yes",), "RANDOM_START must be 0 or 1"),
        (("RANDOM_START=0\n",), "RANDOM_START must be 0 or 1"),
        (("RUNTIME_DDR=2",), "RUNTIME_DDR must be 0 or 1"),
        (("RUNTIME_DDR=1\n",), "RUNTIME_DDR must be 0 or 1"),
        (("DDR_MODEL_LATENCY=65536",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=abc",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=-1",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=80 ",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=80\n",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY=80\n9",), "DDR_MODEL_LATENCY"),
        (("DDR_MODEL_LATENCY_JITTER=-1",), "DDR_MODEL_LATENCY_JITTER"),
        (("DDR_MODEL_LATENCY_JITTER=8\n",), "DDR_MODEL_LATENCY_JITTER"),
        (("DDR_MODEL_LATENCY_JITTER=65536",), "DDR_MODEL_LATENCY_JITTER"),
        (("DDR_MODEL_LATENCY_JITTER=abc",), "DDR_MODEL_LATENCY_JITTER"),
        ((r"DDR_MODEL_LATENCY_JITTER=\061",), "DDR_MODEL_LATENCY_JITTER"),
        (("DDR_MODEL_REORDER=2",), "DDR_MODEL_REORDER"),
        (("DDR_MODEL_LATENCY=65530", "DDR_MODEL_REORDER=1"), "exceeds 65535"),
        (("DDR_MODEL_LATENCY=65535", "DDR_MODEL_LATENCY_JITTER=1"), "exceeds 65535"),
        (("DDR_MODEL_STRESS=2",), "DDR_MODEL_STRESS"),
        (("DDR_MODEL_STRESS=1\n",), "DDR_MODEL_STRESS"),
        (("DDR_MODEL_MAX_STALL=65536",), "DDR_MODEL_MAX_STALL"),
        (("DDR_MODEL_WATCHDOG=4294967296",), "DDR_MODEL_WATCHDOG"),
        (("DDR_MODEL_SEED_RD=0",), "DDR_MODEL_SEED_RD"),
        (("DDR_MODEL_SEED_WR=0",), "DDR_MODEL_SEED_WR"),
        (("DDR_MODEL_SEED_AR=65536",), "DDR_MODEL_SEED_AR"),
        (("DDR_MODEL_SEED_AW=-1",), "DDR_MODEL_SEED_AW"),
        (("DDR_MODEL_SEED_W=0",), "DDR_MODEL_SEED_W"),
        (("RUNTIME_DDR=0", "DDR_MODEL_STRESS=1"), "require RUNTIME_DDR=1"),
        (
            (
                "RUNTIME_DDR=1",
                "FROST_DDR_PROFILE_ARGS=+ddr_stress=1",
                "DDR_MODEL_STRESS=1",
            ),
            "not both",
        ),
        (
            ("RANDOM_START=1", "FROST_RANDOM_START_VERILATOR_SEED=0"),
            "FROST_RANDOM_START_VERILATOR_SEED",
        ),
        (
            ("RANDOM_START=1", "FROST_RANDOM_START_VERILATOR_SEED=42\n"),
            "FROST_RANDOM_START_VERILATOR_SEED",
        ),
        (
            ("RANDOM_START=1", "FROST_RANDOM_START_VERILATOR_SEED=2147483648"),
            "FROST_RANDOM_START_VERILATOR_SEED",
        ),
    ],
)
def test_makefile_rejects_invalid_random_start_and_ddr_parameters(
    tmp_path: Path,
    cli_args: tuple[str, ...],
    error_substr: str,
) -> None:
    """Invalid RANDOM_START, RUNTIME_DDR, or DDR_MODEL_* inputs fail closed."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    res = subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "-n",
            f"SIM_BUILD={tmp_path / 'bad'}",
            *cli_args,
            "build",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, (cli_args, res.stdout, res.stderr)
    assert error_substr in res.stderr, (cli_args, res.stderr)


@pytest.mark.parametrize(
    ("env_overrides", "cli_args", "error_substr"),
    [
        ({"DDR_MODEL_LATENCY": " 80"}, (), "DDR_MODEL_LATENCY"),
        ({"DDR_MODEL_LATENCY": " 80 "}, (), "DDR_MODEL_LATENCY"),
        ({"DDR_MODEL_LATENCY": "80\n"}, (), "DDR_MODEL_LATENCY"),
        ({"DDR_MODEL_LATENCY": "80\n9"}, (), "DDR_MODEL_LATENCY"),
        ({"DDR_MODEL_LATENCY": "\n80"}, (), "DDR_MODEL_LATENCY"),
        ({"DDR_MODEL_LATENCY_JITTER": "8\n"}, (), "DDR_MODEL_LATENCY_JITTER"),
        ({"DDR_MODEL_STRESS": "1\n"}, (), "DDR_MODEL_STRESS"),
        ({"RANDOM_START": "0\n"}, (), "RANDOM_START must be 0 or 1"),
        ({"RUNTIME_DDR": "1\n"}, (), "RUNTIME_DDR must be 0 or 1"),
        (
            {"FROST_RANDOM_START_VERILATOR_SEED": "42\n"},
            ("RANDOM_START=1",),
            "FROST_RANDOM_START_VERILATOR_SEED",
        ),
    ],
)
def test_makefile_rejects_whitespace_contaminated_env_parameters(
    tmp_path: Path,
    env_overrides: dict[str, str],
    cli_args: tuple[str, ...],
    error_substr: str,
) -> None:
    """Leading whitespace or embedded newlines in env-supplied numeric knobs fail closed."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    res = subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "-n",
            f"SIM_BUILD={tmp_path / 'bad_env'}",
            *cli_args,
            "build",
        ],
        env=_clean_env(env_overrides),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2, (env_overrides, cli_args, res.stdout, res.stderr)
    assert error_substr in res.stderr, (env_overrides, res.stderr)


def test_makefile_undefines_internal_probe_var_after_validation(
    tmp_path: Path,
) -> None:
    """Internal _FROST_MAKE_VAL scratch variable is undefined after validation and seeding."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    probe = subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "--no-print-directory",
            f"SIM_BUILD={tmp_path / 'origin_chk'}",
            "RANDOM_START=1",
            "DDR_MODEL_LATENCY=41",
            "DDR_MODEL_STRESS=1",
            "--eval",
            "print-origin:; @printf 'ORIGIN=%s\\n' '$(origin _FROST_MAKE_VAL)'",
            "print-origin",
        ],
        env=_clean_env({"FROST_RANDOM_START_SEED": "two\nspaces"}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "ORIGIN=undefined", probe.stdout


def test_frost_native_random_start_vlt_exposes_only_image_and_probe_signals() -> None:
    """Random starts expose image reload and assertion probes."""
    text = NATIVE_RANDOM_START_VLT.read_text(encoding="utf-8")
    assert "`verilator_config" in text
    exposed: set[tuple[str, str, str]] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped == "`verilator_config":
            continue
        match = re.match(
            r'^(public\w*)\s+-module\s+"([^"]+)"\s+-var\s+"([^"]+)"\s*$',
            stripped,
        )
        assert match is not None, f"unexpected verilator_config rule: {stripped}"
        rule, module, signal = match.groups()
        assert "*" not in signal, f"wildcard exposure forbidden: {stripped}"
        exposed.add((rule, module, signal))
    assert exposed == {
        ("public_flat_rw", "tdp_bram_dc_byte_en", "sim_load_image"),
        ("public_flat_rw", "axi_behavioral_memory", "sim_load_image"),
        ("public_flat_rd", "imem_predecode", "init_mem"),
        ("public_flat_rw", "sdp_block_ram_dc_init", "ram"),
        ("public_flat_rw", "line_port_axi_bridge", "sim_assertion_probe"),
        ("public_flat_rw", "nic_engine", "sim_assertion_probe"),
    }


def test_main_cpp_command_args_precedes_model_construction_and_hashes_plusargs() -> (
    None
):
    """CommandArgs runs before Vtop construction and plusargs enter checkpoint runtime_digest."""
    text = NATIVE_MAIN_CPP.read_text(encoding="utf-8")
    rand_reset_idx = text.index("ctx->randReset(2);")
    cmd_args_idx = text.index(
        "ctx->commandArgs(static_cast<int>(verilator_args.size()), verilator_args.data());"
    )
    vtop_idx = text.index('auto top = std::make_unique<Vtop>(ctx.get(), "");')
    assert rand_reset_idx < cmd_args_idx < vtop_idx
    assert "runtime_digest(threads_u64, numa_assign, verilator_args)" in text
    assert "kRandomStartMinCheckpointCycle = kArmCycle + 1" in text
    assert "if (*p < '0' || *p > '9')" in text
    assert "saved.cycles < kRandomStartMinCheckpointCycle" in text


_IMEM_SOURCES = (
    "cpu_and_mem/cpu/riscv_pkg.sv",
    "lib/ram/sdp_block_ram_dc_init.sv",
    "lib/ram/sdp_dist_ram_init.sv",
    "cpu_and_mem/imem_predecode.sv",
)

_SYNTHETIC_RANDOM_START_SV = """\
module reorder_buffer (
    input logic i_clk
);
  integer retire_trace_fd;
  logic [5:0] count = 6'd0;
  logic [63:0] head_pc = 64'h0;
  logic [63:0] head_next_pc = 64'h0;
  initial retire_trace_fd = $fopen("retire_trace.log", "w");
endmodule

module sub_tomasulo (input logic i_clk);
  reorder_buffer u_rob (.i_clk(i_clk));
endmodule

module cpu_ooo (input logic i_clk);
  logic dbg_trap_taken_q /* verilator public_flat_rd */ = 1'b0;
  logic dbg_rob_commit_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic dbg_rob_commit_2_reg_valid /* verilator public_flat_rd */ = 1'b0;
  logic [63:0] dbg_rob_commit_reg_pc /* verilator public_flat_rd */ = 64'h4;
  logic [63:0] dbg_rob_commit_2_reg_pc /* verilator public_flat_rd */ = 64'h0;
  logic [1:0] csr_priv = 2'd3;
  logic [1:0] instruction_retired_count = 2'd1;
  logic [1:0] commit_branch_retired_count = 2'd0;
  logic [1:0] commit_branch_mispredict_count = 2'd0;
  sub_tomasulo u_tomasulo (.i_clk(i_clk));
endmodule

module sub_hart (input logic i_clk);
  cpu_ooo cpu_inst (.i_clk(i_clk));
endmodule

module sub_cpu (input logic i_clk);
  sub_hart hart (.i_clk(i_clk));
endmodule

module tdp_bram_dc_byte_en (
    input logic i_clk,
    output logic [63:0] o_word0
);
  logic [63:0] memory [0:1];
  logic sim_load_image = 1'b0;
  initial $readmemh("sw64.mem", memory);
  always @(posedge sim_load_image) $readmemh("sw64.mem", memory);
  int unsigned edge_count = 0;
  always_ff @(posedge i_clk) begin
    edge_count <= edge_count + 1;
    // Simulate a pre-reset spurious write on cycle 1 that cycle-18 reload must heal.
    if (edge_count == 1) begin
      memory[0] <= 64'hBAD0_BAD0_BAD0_BAD0;
    end
  end
  assign o_word0 = memory[0];
endmodule

module soc_top (
    input logic i_clk,
    output logic [63:0] o_word0
);
  wire reset_request_soc = !frost.i_rst_n;
  logic nic_access_q = 1'b0;
  tdp_bram_dc_byte_en data_memory (.i_clk(i_clk), .o_word0(o_word0));

  // Invert every word of the real instruction memory before the cycle-18
  // reload, then fetch all of them. The image also covers higher words.
  logic [31:0] image [0:31];
  int unsigned cycle_q = 0;
  logic [3:0] fetch_q;
  logic [63:0] fetched;
  logic [31:0] readback;
  initial begin
    for (int i = 0; i < 32; i++) image[i] = '0;
    $readmemh("sw.mem", image);
  end
  /* verilator lint_off PINMISSING */
  imem_predecode #(
      .ADDR_WIDTH(4),
      .INIT_ADDR_WIDTH(5)
  ) instruction_memory (
      .i_port_a_clk(i_clk),
      .i_port_a_rst(1'b0),
      .i_port_a_enable(1'b1),
      .i_port_a_byte_address(4 * cycle_q),
      .i_port_a_write_data(~image[cycle_q[4:0]]),
      .i_port_a_write_enable(cycle_q < 16),
      .o_port_a_read_data(readback),
      .i_port_b_clk(i_clk),
      .i_port_b_rst(1'b0),
      .i_port_b_enable(1'b1),
      .i_port_b_byte_address(4 * cycle_q),
      .i_port_b_next_byte_address(4 * cycle_q + 4),
      .o_port_b_read_data(fetched)
  );
  /* verilator lint_on PINMISSING */
  always_ff @(posedge i_clk) begin
    cycle_q <= cycle_q + 1;
    fetch_q <= cycle_q[3:0];
    if (cycle_q > 19) begin
      assert (fetched == {image[{1'b0, fetch_q + 4'd1}], image[{1'b0, fetch_q}]})
      else $error("cycle-18 instruction_memory reload did not restore sw.mem");
      // Port B takes three instruction bits from the compressed shadow.
      // Port A reads the complete backing word without that substitution.
      assert (readback == image[{1'b0, fetch_q}])
      else $error("cycle-18 instruction_memory reload left cold bank data corrupt");
    end
  end
endmodule

module sub_subsystem (
    input logic i_clk,
    output logic [63:0] o_word0
);
  sub_cpu cpu (.i_clk(i_clk));
  soc_top soc (.i_clk(i_clk), .o_word0(o_word0));
endmodule

module frost (
    input logic        i_clk,
    input logic        i_cpu_clk,
    input logic        i_clk_div4,
    input logic        i_rst_n,
    input logic        i_power_on_rst,
    input logic        i_instr_mem_en,
    input logic [ 3:0] i_instr_mem_we,
    input logic [31:0] i_instr_mem_addr,
    input logic [31:0] i_instr_mem_wrdata,
    input logic        i_uart_rx,
    input logic        i_external_interrupt,
    input logic        i_ecc_present,
    input logic        i_ecc_ue_valid,
    input logic [ 1:0] i_ddr_status,
    input logic        i_jtag_tck,
    input logic        i_jtag_tms,
    input logic        i_jtag_tdi,
    input logic        i_jtag_trst_n,
    input logic        i_ddr_axi_rst_n,
    input logic        i_nic_tx_clk,
    input logic        i_nic_rx_clk,
    input logic        i_nic_tx_clk_ok,
    input logic        i_nic_rx_clk_ok,
    input logic [ 4:0] i_nic_phy_status,
    input logic        i_nic_rx_raw_valid,
    input logic [63:0] i_nic_rx_raw_data,
    input logic        i_nic_rx_signal_ok,
    input logic        i_nic_1g_tx_clk,
    input logic        i_nic_1g_rx_clk,
    input logic        i_nic_1g_tx_clk_ok,
    input logic        i_nic_1g_rx_clk_ok
);
  logic [2:0] reset_synchronizer_shift_register;
  logic       reset_synchronized;
  logic [2:0] reset_div4_synchronizer_shift_register;
  logic       uart_write_enable_from_cpu;
  logic [7:0] uart_write_data_from_cpu;
  assign reset_synchronized = !i_rst_n;

  logic [63:0] data_word0;
  sub_subsystem cpu_and_memory_subsystem (.i_clk(i_clk), .o_word0(data_word0));

  // Uninitialized state randomized by --x-initial unique + +verilator+seed+<N>.
  logic [63:0] rand_state_q;
  int unsigned step = 0;

  function automatic logic [7:0] hex_char(input logic [3:0] nib);
    return (nib < 4'd10) ? (8'd48 + {4'd0, nib}) : (8'd97 + {4'd0, nib - 4'd10});
  endfunction

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      step <= 0;
      uart_write_enable_from_cpu <= 1'b0;
      uart_write_data_from_cpu <= 8'h00;
    end else begin
      assert (!i_ecc_present && !i_ecc_ue_valid && i_ddr_status == 2'b11)
      else $error("optional idle input port was not initialized");
      assert (data_word0 == 64'hCAFE_BABE_1234_5678)
      else $error("cycle-18 data_memory reload did not restore sw64.mem");
      step <= step + 1;
      uart_write_enable_from_cpu <= 1'b0;
      if (step < 16) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= hex_char(rand_state_q[(15 - step)*4 +: 4]);
      end else if (step == 16) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= 8'h0a;
      end else if (step >= 17 && step < 25) begin
        automatic string tag = "<<PASS>>";
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= tag[step - 17];
      end else if (step == 25) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= 8'h0a;
      end
    end
  end
endmodule
"""


def _build_synthetic_random_start(
    tmp_path: Path, *, savable: bool
) -> tuple[Path, Path]:
    """Build the real instruction-memory model and write independent input images."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")

    harness_sv = tmp_path / "rand_harness.sv"
    harness_sv.write_text(_SYNTHETIC_RANDOM_START_SV, encoding="utf-8")
    mdir = tmp_path / "obj_dir"
    mdir.mkdir()
    (mdir / "checkpoint_build.h").write_text(
        '#define FROST_SOURCE_SHA256 "' + "a" * 64 + '"\n'
        '#define FROST_MODEL_SHA256 "' + "b" * 64 + '"\n',
        encoding="utf-8",
    )
    cxx = "clang++" if shutil.which("clang++") else "g++"
    extra_cflags = (
        "-Wno-unknown-warning-option -Wno-parentheses-equality"
        if cxx == "clang++"
        else ""
    )
    save_options = (
        ["--savable", "-FI", str(NATIVE_CHECKPOINT_SERIALIZERS)] if savable else []
    )
    save_cflag = "-DFROST_NATIVE_SAVABLE" if savable else ""
    subprocess.run(
        [
            "verilator",
            "--cc",
            "--exe",
            "--top-module",
            "frost",
            "--prefix",
            "Vtop",
            "-o",
            "frost-native-rand-test",
            "--Mdir",
            str(mdir),
            str(NATIVE_VLT),
            str(NATIVE_RANDOM_START_VLT),
            *(str(REPO_ROOT / "hw" / "rtl" / source) for source in _IMEM_SOURCES),
            str(harness_sv),
            "--timescale",
            "1ns/1ps",
            "--assert",
            "+define+FROST_SIM_ASSERTIONS",
            "--x-assign",
            "unique",
            "--x-initial",
            "unique",
            "--x-initial-edge",
            "+define+FROST_RANDOM_START",
            *save_options,
            "-Wno-UNUSED",
            "-LDFLAGS",
            "-lcrypto",
            "-CFLAGS",
            f"-std=c++17 -DFROST_COMPILED_THREADS=1 -DFROST_NATIVE_ASSERTIONS "
            f"-DFROST_NATIVE_RANDOM_START {save_cflag} {extra_cflags}",
            str(NATIVE_MAIN_CPP),
            str(SIM_ASSERTIONS_CPP),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    make_cmd = [
        "make",
        "-C",
        str(mdir),
        "-f",
        "Vtop.mk",
        "-j2",
        f"CXX={cxx}",
        f"LINK={cxx}",
    ]
    if cxx == "clang++":
        make_cmd.extend(["CFG_CXXFLAGS_PCH_I=-include-pch", "CFG_GCH_IF_CLANG=.gch"])
    subprocess.run(make_cmd, cwd=tmp_path, check=True, capture_output=True, text=True)
    binary = mdir / "frost-native-rand-test"

    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    # Leave the last word of the instruction memory to its zero padding, and
    # place one word above it.
    words = random.Random(18)
    (mem_dir / "sw.mem").write_text(
        "".join(f"{words.getrandbits(32):08x}\n" for _ in range(15))
        + "@00000010\ndeadbeef\n",
        encoding="utf-8",
    )
    (mem_dir / "sw64.mem").write_text(
        "cafebabe12345678\n0000000000000000\n", encoding="utf-8"
    )
    (mem_dir / "sw_ddr.mem").write_text("00000000\n", encoding="utf-8")
    return binary, mem_dir


def test_synthetic_startup_smoke_reloads_instruction_memory_without_savable(
    tmp_path: Path,
) -> None:
    """The smoke branch restores the banks in a build with no checkpoint support."""
    binary, mem_dir = _build_synthetic_random_start(tmp_path, savable=False)
    summary_path = tmp_path / "smoke.json"
    proc = subprocess.run(
        [
            str(binary),
            "--startup-smoke",
            "--mem-dir",
            str(mem_dir),
            "--summary-json",
            str(summary_path),
            "+verilator+seed+101",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STARTUP_SMOKE_PASS" in proc.stdout
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["passed"] is True and summary["assertions_armed"] is True


def test_synthetic_random_start_seeding_determinism_reload_and_checkpoint_isolation(
    tmp_path: Path,
) -> None:
    """Verify live Verilator random-start seeding, cycle-18 reload, and checkpoint checks."""
    binary, mem_dir = _build_synthetic_random_start(tmp_path, savable=True)

    def run_once(tag: str, *extra: str) -> tuple[str, dict[str, object]]:
        uart_path = tmp_path / f"{tag}.uart"
        summary_path = tmp_path / f"{tag}.json"
        proc = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                "200",
                "--uart-out",
                str(uart_path),
                "--summary-json",
                str(summary_path),
                "--quiet-summary",
                *extra,
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["passed"] is True
        assert summary["assertions_armed"] is True
        lines = uart_path.read_text(encoding="utf-8").splitlines()
        assert lines[1] == "<<PASS>>", lines
        return lines[0], summary

    # Identical seeds repeat bit-for-bit; distinct seeds produce distinct power-up state.
    s101_a, _ = run_once("s101_a", "+verilator+rand+reset+2", "+verilator+seed+101")
    s101_b, _ = run_once("s101_b", "+verilator+rand+reset+2", "+verilator+seed+101")
    s202, _ = run_once("s202", "+verilator+rand+reset+2", "+verilator+seed+202")
    s303, _ = run_once("s303", "+verilator+rand+reset+2", "+verilator+seed+303")
    assert s101_a == s101_b
    assert len({s101_a, s202, s303}) == 3
    assert s101_a != "0000000000000000"

    # Default randReset(2) in RANDOM_START=1 builds works even when +verilator+rand+reset+2 is omitted.
    s101_default_mode, _ = run_once("s101_default", "+verilator+seed+101")
    assert s101_default_mode == s101_a

    # Explicit +verilator+rand+reset+0 still overrides the mode-2 default.
    s_zero, _ = run_once("s_zero", "+verilator+rand+reset+0")
    assert s_zero == "0000000000000000"

    # Malformed Verilator random-start plusargs fail closed with status 2.
    for bad_arg in (
        "+verilator+seed=101",
        "+verilator+rand+reset=2",
        "+verilator+seed+notanumber",
        "+verilator+seed+",
        "+verilator+seed+2147483648",
        "+verilator+seed+ -18446744073709551615",
        "+verilator+seed+ -0",
        "+verilator+seed+ +1",
        "+verilator+seed+ 1",
        "+verilator+seed++1",
        "+verilator+seed+-0",
        "+verilator+rand+reset+3",
        "+verilator+rand+reset+",
        "+verilator+rand+reset+ -18446744073709551615",
        "+verilator+rand+reset+ -0",
        "+verilator+rand+reset+ +1",
        "+verilator+rand+reset+ 1",
    ):
        bad = subprocess.run(
            [str(binary), "--mem-dir", str(mem_dir), "--max-cycles", "50", bad_arg],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode == 2, (bad_arg, bad.returncode, bad.stderr)

    # Pre-reload random-start checkpoint cuts (cycle <= 18) fail closed before simulation.
    for pre_cycle in ("10", "18"):
        early_ckpt = tmp_path / f"early_{pre_cycle}.ckpt"
        early_cut = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                pre_cycle,
                "--stop",
                "",
                "--save",
                str(early_ckpt),
                "--save-at",
                pre_cycle,
                "--quiet-summary",
                "+verilator+rand+reset+2",
                "+verilator+seed+101",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert early_cut.returncode == 2, (pre_cycle, early_cut.stderr)
        assert "cycle >= 19" in early_cut.stderr, early_cut.stderr
        assert not early_ckpt.exists()

        early_implicit = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                pre_cycle,
                "--stop",
                "",
                "--save",
                str(early_ckpt),
                "--quiet-summary",
                "+verilator+rand+reset+2",
                "+verilator+seed+101",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert early_implicit.returncode == 2, (pre_cycle, early_implicit.stderr)
        assert "--max-cycles >= 19" in early_implicit.stderr, early_implicit.stderr
        assert not early_ckpt.exists()

    # Exact post-reload boundary (cycle 19) saves and restores cleanly; forged
    # pre-reload checkpoints (cycles 10 and 18) are rejected on --restore.
    ckpt19 = tmp_path / "cut_19.ckpt"
    subprocess.run(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "19",
            "--stop",
            "",
            "--save",
            str(ckpt19),
            "--save-at",
            "19",
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+101",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    restored19_uart = tmp_path / "restored19.uart"
    restored19_summary = tmp_path / "restored19.json"
    subprocess.run(
        [
            str(binary),
            "--restore",
            str(ckpt19),
            "--max-cycles",
            "200",
            "--uart-out",
            str(restored19_uart),
            "--summary-json",
            str(restored19_summary),
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+101",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert restored19_uart.read_text(encoding="utf-8").splitlines() == [
        s101_a,
        "<<PASS>>",
    ]
    assert json.loads(restored19_summary.read_text(encoding="utf-8"))["passed"] is True

    raw19 = ckpt19.read_bytes()
    header_start = len(raw19) - 32 - 376
    assert struct.unpack_from("<Q", raw19, header_start + 304)[0] == 0  # In reset
    assert struct.unpack_from("<Q", raw19, header_start + 312)[0] == 19
    assert struct.unpack_from("<Q", raw19, header_start + 320)[0] == 1501 + 18 * 3000
    assert raw19[header_start + 13] == 1  # armed
    for forged_cycle, forged_armed in ((10, 0), (18, 1)):
        forged_buf = bytearray(raw19[:-32])
        forged_buf[header_start + 13] = forged_armed
        struct.pack_into("<Q", forged_buf, header_start + 312, forged_cycle)
        struct.pack_into(
            "<Q", forged_buf, header_start + 320, 1501 + (forged_cycle - 1) * 3000
        )
        forged_path = tmp_path / f"forged_{forged_cycle}.ckpt"
        forged_path.write_bytes(bytes(forged_buf) + hashlib.sha256(forged_buf).digest())
        bad_restore = subprocess.run(
            [
                str(binary),
                "--restore",
                str(forged_path),
                "--max-cycles",
                "200",
                "--quiet-summary",
                "+verilator+rand+reset+2",
                "+verilator+seed+101",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_restore.returncode == 2, (forged_cycle, bad_restore.stderr)
        assert "saved cycle >= 19" in bad_restore.stderr, bad_restore.stderr

    # Checkpoint saves hash +verilator+seed+<N> into runtime_digest and reject mismatched seeds.
    ckpt = tmp_path / "cut.ckpt"
    subprocess.run(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "25",
            "--stop",
            "",
            "--save",
            str(ckpt),
            "--save-at",
            "25",
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+101",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    mismatch = subprocess.run(
        [
            str(binary),
            "--restore",
            str(ckpt),
            "--max-cycles",
            "200",
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+202",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch.returncode == 2
    assert "runtime controls mismatch" in mismatch.stderr

    restored_uart = tmp_path / "restored.uart"
    restored_summary = tmp_path / "restored.json"
    subprocess.run(
        [
            str(binary),
            "--restore",
            str(ckpt),
            "--max-cycles",
            "200",
            "--uart-out",
            str(restored_uart),
            "--summary-json",
            str(restored_summary),
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+101",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert restored_uart.read_text(encoding="utf-8").splitlines() == [
        s101_a,
        "<<PASS>>",
    ]
    assert json.loads(restored_summary.read_text(encoding="utf-8"))["passed"] is True


_SYNTHETIC_MULTIBOOT_AND_SMOKE_SV = """\
module reorder_buffer (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc,
    output logic [1:0] o_retired_next
);
  integer retire_trace_fd;
  logic [5:0] count = 6'd0;
  logic [63:0] head_pc = 64'h0;
  logic [63:0] head_next_pc = 64'h0;
  int unsigned post_reset_cycles = 0;
  initial retire_trace_fd = $fopen("retire_trace.log", "w");
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_stuck_reset) begin
      post_reset_cycles <= 0;
      head_pc <= 64'h0;
      head_next_pc <= 64'h0;
      o_retired_next <= 2'd0;
    end else begin
      post_reset_cycles <= post_reset_cycles + 1;
      head_pc <= i_trap_pc ? 64'h8000_0004 : 64'h0;
      head_next_pc <= 64'h0;
      o_retired_next <= (!i_hang_retire && post_reset_cycles >= 2) ? 2'd1 : 2'd0;
    end
  end
endmodule

module sub_tomasulo (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc,
    output logic [1:0] o_retired_next
);
  reorder_buffer u_rob (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(i_stuck_reset),
      .i_hang_retire(i_hang_retire),
      .i_trap_pc(i_trap_pc),
      .o_retired_next(o_retired_next)
  );
endmodule

module cpu_ooo (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc
);
  logic dbg_trap_taken_q /* verilator public_flat_rd */ = 1'b0;
  logic dbg_rob_commit_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic dbg_rob_commit_2_reg_valid /* verilator public_flat_rd */ = 1'b0;
  logic [63:0] dbg_rob_commit_reg_pc /* verilator public_flat_rd */ = 64'h4;
  logic [63:0] dbg_rob_commit_2_reg_pc /* verilator public_flat_rd */ = 64'h0;
  logic [1:0] csr_priv = 2'd3;
  logic [1:0] instruction_retired_count = 2'd0;
  logic [1:0] commit_branch_retired_count = 2'd0;
  logic [1:0] commit_branch_mispredict_count = 2'd0;
  // Separate one reset PC per program boot from the smoke test's JAL loop.
  always_ff @(posedge i_clk)
    dbg_rob_commit_reg_pc <= (frost.step == 5) ? 0 : 64'h4;
  logic [1:0] retired_next;
  bit trap_pending;
  sub_tomasulo u_tomasulo (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(i_stuck_reset),
      .i_hang_retire(i_hang_retire),
      .i_trap_pc(i_trap_pc),
      .o_retired_next(retired_next)
  );
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_stuck_reset) begin
      instruction_retired_count <= 2'd0;
      // NOP at 0 followed by an illegal instruction at 4 traps back to 0.
      trap_pending <= frost.data_word0 == 64'h13;
      dbg_trap_taken_q <= 1'b0;
    end else if (trap_pending && instruction_retired_count != 0) begin
      trap_pending <= 1'b0;
      dbg_trap_taken_q <= 1'b1;
      instruction_retired_count <= 2'd0;
    end else begin
      dbg_trap_taken_q <= 1'b0;
      instruction_retired_count <= retired_next;
    end
  end
endmodule

module sub_hart (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc
);
  cpu_ooo cpu_inst (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(i_stuck_reset),
      .i_hang_retire(i_hang_retire),
      .i_trap_pc(i_trap_pc)
  );
endmodule

module sub_cpu (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc
);
  sub_hart hart (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(i_stuck_reset),
      .i_hang_retire(i_hang_retire),
      .i_trap_pc(i_trap_pc)
  );
endmodule

module tdp_bram_dc_byte_en (
    input logic i_clk,
    input logic i_mutate,
    output logic [63:0] o_word0
);
  logic [63:0] memory [0:1];
  logic sim_load_image = 1'b0;
  initial $readmemh("sw64.mem", memory);
  always @(posedge sim_load_image) $readmemh("sw64.mem", memory);
  always_ff @(posedge i_clk) begin
    if (i_mutate) begin
      memory[0] <= memory[0] + 64'd1;
    end
  end
  assign o_word0 = memory[0];
endmodule

package riscv_pkg;
  localparam int DdrAxiAddrBits = 32;
endpackage

// The runner reloads these banks after cold reset. Nothing fetches here.
module sdp_block_ram_dc_init #(parameter int DATA_WIDTH = 4) ();
  logic [DATA_WIDTH-1:0] ram [0:0];
endmodule

module imem_predecode ();
  logic [31:0] init_mem [0:1];
  sdp_block_ram_dc_init #(28) u_even_cold (), u_odd_cold ();
  sdp_block_ram_dc_init u_even_frontend_hot (), u_odd_frontend_hot ();
  sdp_block_ram_dc_init u_even_compressed (), u_odd_compressed ();
endmodule

module nic_dma_front(input logic i_clk, i_rst);
  // Deliberately stale until the harness clears history after settling.
  bit reset_seen_q = 1'b1;
  always_ff @(posedge i_clk)
    if (i_rst && !$test$plusargs("MISS_NIC_RESET")) reset_seen_q <= 1'b1;
endmodule

module nic_engine(input logic i_clk, i_rst);
  nic_dma_front u_front (.*);
endmodule

module soc_top (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_mutate,
    output logic [63:0] o_word0
);
  wire reset_request_soc = !i_rst_n;
  if (1) begin : gen_cached_tier
    nic_engine nic (.i_clk, .i_rst(reset_request_soc));
  end
  imem_predecode instruction_memory ();
  logic nic_access_q;
  logic [43:0] delayed_access;
  always_ff @(posedge i_clk) begin
    delayed_access <= i_rst_n ? {delayed_access[42:0], i_mutate} : '0;
    nic_access_q <= (i_mutate && $test$plusargs("NIC_ACCESS")) ||
                    (delayed_access[15] && $test$plusargs("LATE_ACCESS")) ||
                    // Cold mutation at rise 21, then warm reset scheduled at rise 65.
                    (delayed_access[43] && $test$plusargs("WARM_ACCESS"));
  end

  // An accepted transfer with one invalid sideband must stop the model.
  localparam int L2_LINE_BYTES = 64, DdrAxiIdBits = 5;
  wire soc_axi_rst = !i_rst_n;
  wire axi_awvalid = i_mutate, axi_arvalid = i_mutate, axi_wvalid = i_mutate;
  wire axi_awready = 1, axi_arready = 1, axi_wready = 1;
  wire [4:0] axi_awid = 0, axi_arid = 0;
  wire [31:0] axi_awaddr = 0, axi_araddr = 0;
  wire [7:0] axi_awlen = 0, axi_arlen = 0;
  wire [2:0] axi_awsize = $test$plusargs("BAD_SIZE") ? 5 : 6, axi_arsize = 6;
  wire [1:0] axi_awburst = 1, axi_arburst = $test$plusargs("BAD_BURST") ? 0 : 1;
  wire [511:0] axi_wdata = 0;
  wire [63:0] axi_wstrb = '1;
  wire axi_wlast = !$test$plusargs("BAD_WLAST");
  tdp_bram_dc_byte_en data_memory (
      .i_clk(i_clk),
      .i_mutate(i_mutate),
      .o_word0(o_word0)
  );
endmodule

module sub_subsystem (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_stuck_reset,
    input logic i_hang_retire,
    input logic i_trap_pc,
    input logic i_mutate,
    output logic [63:0] o_word0
);
  sub_cpu cpu (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(i_stuck_reset),
      .i_hang_retire(i_hang_retire),
      .i_trap_pc(i_trap_pc)
  );
  soc_top soc (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_mutate(i_mutate),
      .o_word0(o_word0)
  );
endmodule

module frost #(
    parameter int MEM_SIZE_BYTES, ENABLE_CACHED_TIER, DDR_MODEL_BYTES,
    DDR_MODEL_LATENCY, SIM_FAST_MAINT, MEMORY_LINK_STAGES, MISALIGNED_HW
) (
    input logic        i_clk,
    input logic        i_cpu_clk,
    input logic        i_clk_div4,
    input logic        i_rst_n,
    input logic        i_power_on_rst,
    input logic        i_instr_mem_en,
    input logic [ 3:0] i_instr_mem_we,
    input logic [31:0] i_instr_mem_addr,
    input logic [31:0] i_instr_mem_wrdata,
    input logic        i_uart_rx,
    input logic        i_external_interrupt,
    input logic        i_jtag_tck,
    input logic        i_jtag_tms,
    input logic        i_jtag_tdi,
    input logic        i_jtag_trst_n,
    input logic        i_ddr_axi_rst_n,
    input logic        i_nic_tx_clk,
    input logic        i_nic_rx_clk,
    input logic        i_nic_tx_clk_ok,
    input logic        i_nic_rx_clk_ok,
    input logic [ 4:0] i_nic_phy_status,
    input logic        i_nic_rx_raw_valid,
    input logic [63:0] i_nic_rx_raw_data,
    input logic        i_nic_rx_signal_ok,
    input logic        i_nic_1g_tx_clk,
    input logic        i_nic_1g_rx_clk,
    input logic        i_nic_1g_tx_clk_ok,
    input logic        i_nic_1g_rx_clk_ok
);
  timeunit 1ps;
  timeprecision 1ps;
  logic [2:0] reset_synchronizer_shift_register;
  logic       reset_synchronized;
  logic [2:0] reset_div4_synchronizer_shift_register;
  logic       uart_write_enable_from_cpu;
  logic [7:0] uart_write_data_from_cpu;

  int unsigned mac_rises = 0;
  always @(posedge i_nic_tx_clk) begin
    if ($time > 0) begin
      if (!i_nic_rx_clk || !i_nic_tx_clk_ok || !i_nic_rx_clk_ok ||
          $time != 1 + 5250 * mac_rises) $error("misaligned NIC clocks");
      mac_rises <= mac_rises + 1;
    end
  end
  always @(posedge i_clk) begin
    if ($test$plusargs("CHECK_MAC") && i_rst_n && mac_rises < 12)
      $error("missing NIC clocks during reset");
  end

  bit fail_boot2;
  bit error_boot2;
  bit stuck_reset;
  bit hang_retire;
  bit trap_pc;
  initial begin
    fail_boot2 = $test$plusargs("FAIL_BOOT2");
    error_boot2 = $test$plusargs("ERROR_BOOT2");
    stuck_reset = $test$plusargs("STUCK_RESET");
    hang_retire = $test$plusargs("HANG_RETIRE");
    trap_pc = $test$plusargs("TRAP_PC");
  end

  logic [63:0] data_word0;
  int unsigned boot_count = 0;
  int unsigned step = 0;
  logic        prev_rst_n = 1'b0;
  logic        prev_div4;
  logic        mutate_word0;
  assign mutate_word0 = (i_rst_n && step == 1);

  sub_subsystem cpu_and_memory_subsystem (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_stuck_reset(stuck_reset),
      .i_hang_retire(hang_retire),
      .i_trap_pc(trap_pc),
      .i_mutate(mutate_word0),
      .o_word0(data_word0)
  );

  always_ff @(posedge i_clk) begin
    prev_rst_n <= i_rst_n;
    prev_div4 <= i_clk_div4;
    if (!i_rst_n) begin
      reset_synchronized <= 1'b1;
      step <= step + 1;
      // Emit spurious bytes during reset to check UART suppression on each boot.
      uart_write_enable_from_cpu <= (step < 10);
      uart_write_data_from_cpu <= 8'h58; // 'X'
      if (prev_rst_n) begin
        step <= 1;
        boot_count <= boot_count + 1;
        // Check the clock sampled on the preceding rise that scheduled reset.
        if ($test$plusargs("CHECK_PHASES")) begin
          assert (prev_div4 == boot_count[0]) else $error("wrong divided clock phase");
        end
        // Warm reset must never reassert cold i_power_on_rst.
        assert (!i_power_on_rst) else $error("warm reset asserted i_power_on_rst");
      end
    end else begin
      reset_synchronized <= stuck_reset;
      // Each earlier boot increments the first BRAM word once.
      if (boot_count >= 1 && !prev_rst_n) begin
        assert (data_word0 == 64'h6f + 64'(boot_count))
        else $error("warm reset unexpectedly reloaded BRAM image");
      end
      if (!prev_rst_n) begin
        step <= 1;
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= 8'd48 + boot_count[7:0];
      end else begin
        step <= step + 1;
        uart_write_enable_from_cpu <= 1'b0;
        if (boot_count >= 1 && fail_boot2) begin
          automatic string tag = "\\n<<FAIL>>";
          if (step >= 1 && step < 10) begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= tag[step - 1];
          end
        end else if (boot_count >= 1 && error_boot2) begin
          automatic string tag = "\\nERROR!\\n<<PASS>>\\n";
          if (step >= 1 && step < 18) begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= tag[step - 1];
          end
        end else begin
          automatic string tag = "\\n<<PASS>>\\n";
          if (step >= 1 && step < 11) begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= tag[step - 1];
          end
        end
      end
    end
  end
endmodule
"""


@pytest.mark.parametrize("random_start", [0, 1])
def test_synthetic_native_multiboot_runs_and_startup_smoke(
    tmp_path: Path, random_start: int
) -> None:
    """Check program reset history in both modes and seeded startup controls."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    import native_result

    harness_sv = tmp_path / "multiboot_smoke.sv"
    harness_sv.write_text(_SYNTHETIC_MULTIBOOT_AND_SMOKE_SV, encoding="utf-8")
    # Use the production Makefile, visibility and bind with a tiny RTL file list.
    rtl = tmp_path / "hw/rtl"
    rtl.mkdir(parents=True)
    (rtl / "frost.f").write_text(f"{harness_sv}\n")
    (tmp_path / "hw/sim").symlink_to(NATIVE_DIR.parent, target_is_directory=True)
    subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "build",
            f"ROOT={tmp_path}",
            f"SIM_BUILD={tmp_path}",
            "NUMBER_OF_CPU_CORES=2",
            f"RANDOM_START={random_start}",
            "CXX_OPT_FAST=-O0",
        ],
        env=_clean_env(),
        check=True,
        timeout=120,
    )
    mdir = tmp_path / (
        "model_t1_a1_s0_r1_host" if random_start else "model_t1_a1_s0_host"
    )
    binary = mdir / "frost-native"
    assert "ddr_line_monitor.sv" in (mdir / "Vtop__ver.d").read_text()

    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "sw.mem").write_text("@00000000\n0000006F\n", encoding="utf-8")
    (mem_dir / "sw64.mem").write_text("@00000000\n000000000000006F\n", encoding="utf-8")
    (mem_dir / "sw_ddr.mem").write_text("00000000\n", encoding="utf-8")

    missed = tmp_path / "reset.json"
    result = subprocess.run(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "200",
            "--summary-json",
            str(missed),
            "+MISS_NIC_RESET",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1 and "reset_seen_q is low" in result.stderr
    assert json.loads(missed.read_text())["stop_reason"] == "nic_reset"

    # --runs 2 passes both boots, suppresses reset UART, preserves BRAM across warm reset.
    uart2 = tmp_path / "runs2.uart"
    sum2 = tmp_path / "runs2.json"
    res2 = subprocess.run(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "200",
            "--runs",
            "2",
            "--uart-out",
            str(uart2),
            "--summary-json",
            str(sum2),
            "--quiet-summary",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    uart_bytes = uart2.read_bytes()
    assert b"X" not in uart_bytes
    assert uart_bytes == b"0\n<<PASS>>\n1\n<<PASS>>\n"
    summary2 = json.loads(sum2.read_text(encoding="utf-8"))
    native_result.check_completion(
        "synthetic_runs2", summary2, uart_bytes, drain=0, check=32, expected_runs=2
    )
    # The warm boot starts with the edge that schedules reset assertion.
    # Both boots then sample reset low 20 times and emit equal-length lines.
    cold, warm = summary2["boots"]
    assert warm["marker_cycle"] == cold["marker_cycle"] + 1

    # A 34-cycle drain puts the two warm scheduling rises at global edges
    # 65 and 131. The RTL checks that the divided clock is low, then high.
    uart3 = tmp_path / "runs3.uart"
    sum3 = tmp_path / "runs3.json"
    three = [
        str(binary),
        "--mem-dir",
        str(mem_dir),
        "--max-cycles",
        "200",
        "--runs",
        "3",
        "--drain",
        "34",
        "--uart-out",
        str(uart3),
        "--summary-json",
        str(sum3),
        "+CHECK_PHASES",
    ]
    subprocess.run(three, check=True, timeout=10)
    capture = uart3.read_bytes()
    assert capture == uart_bytes + b"2\n<<PASS>>\n"
    summary3 = json.loads(sum3.read_text())
    native_result.check_completion(
        "synthetic_runs3", summary3, capture, drain=34, check=0, expected_runs=3
    )
    assert [boot["cycles"] for boot in summary3["boots"]] == [65, 66, 66]
    result = subprocess.run(
        [*three, "+WARM_ACCESS"], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1 and "boot 2 cycle 1" in result.stderr, result.stderr
    failure = json.loads(sum3.read_text())
    assert failure["stop_reason"] == "nic_access" and failure["runs_completed"] == 1

    if not random_start:
        return

    for flag, reason, diagnostic in (
        ("+BAD_WLAST", "hdl_error", "DDR W without WLAST"),
        ("+BAD_SIZE", "hdl_error", "DDR AW expected aligned 64-byte INCR"),
        ("+BAD_BURST", "hdl_error", "DDR AR expected aligned 64-byte INCR"),
        (
            "+NIC_ACCESS",
            "nic_access",
            "soc.nic_access_q asserted without NIC MAC clocks",
        ),
        ("+LATE_ACCESS", "nic_access", "boot 1 cycle 38"),
        ("+MISS_NIC_RESET", "startup_smoke_failed", "nic.u_front.reset_seen_q is low"),
    ):
        summary = tmp_path / f"{flag[1:]}.json"
        options = (
            ["--startup-smoke"]
            if flag == "+MISS_NIC_RESET"
            else ["--max-cycles", "200"]
        )
        if flag == "+LATE_ACCESS":
            options.extend(["--drain", "10000"])
        result = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--summary-json",
                str(summary),
                *options,
                flag,
            ],
            env={**os.environ, "FROST_NIC_MAC_CLOCKS": "0"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = result.stdout + result.stderr
        print(flag, result.returncode, output)
        assert result.returncode == 1 and diagnostic in output, output
        failure = json.loads(summary.read_text())
        assert failure["failed"] and not failure["passed"]
        assert failure["stop_reason"] == reason
        if flag == "+NIC_ACCESS":
            assert "boot 1 cycle 22" in output and "<<PASS>>" not in output
        if flag == "+LATE_ACCESS":
            assert "<<PASS>>" in result.stdout
        if flag == "+MISS_NIC_RESET":
            assert failure["cycles"] < 20 and failure["reset_synchronized"] == 1

    # Boot 2 failures (<<FAIL>> and ERROR!) fail closed with runs_completed == 1.
    for plusarg in ("+FAIL_BOOT2", "+ERROR_BOOT2"):
        bad_sum = tmp_path / f"bad_{plusarg[1:]}.json"
        bad_res = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                "200",
                "--runs",
                "2",
                "--summary-json",
                str(bad_sum),
                "--quiet-summary",
                plusarg,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_res.returncode == 1
        bad_data = json.loads(bad_sum.read_text(encoding="utf-8"))
        assert bad_data["runs_requested"] == 2
        assert bad_data["runs_completed"] == 1
        assert bad_data["passed"] is False and bad_data["failed"] is True

    # --startup-smoke passes on clean startup and fails closed on hang/trap/stuck reset.
    smoke_ok = tmp_path / "smoke_ok.json"
    res_smoke = subprocess.run(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--startup-smoke",
            "--summary-json",
            str(smoke_ok),
            "+CHECK_MAC",
            "--quiet-summary",
            "+verilator+rand+reset+2",
            "+verilator+seed+42",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_smoke.returncode == 0, res_smoke.stderr
    assert "STARTUP_SMOKE_PASS" in res_smoke.stdout
    ok_data = json.loads(smoke_ok.read_text(encoding="utf-8"))
    assert ok_data["stop_reason"] == "startup_smoke"
    assert ok_data["passed"] is True and ok_data["failed"] is False
    assert ok_data["assertions_armed"] is True
    assert ok_data["reset_synchronized"] == 0
    assert ok_data["total_retired"] >= 2
    assert ok_data["retired_pcs"][:2] == [0, 0]

    for bad_mode in ("+STUCK_RESET", "+HANG_RETIRE", "+TRAP_PC"):
        smoke_bad = tmp_path / f"smoke_{bad_mode[1:]}.json"
        res_bad = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--startup-smoke",
                "--summary-json",
                str(smoke_bad),
                "--quiet-summary",
                bad_mode,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad.returncode == 1, bad_mode
        bad_s = json.loads(smoke_bad.read_text(encoding="utf-8"))
        assert bad_s["passed"] is False and bad_s["failed"] is True

    # A trap has no retirement of its own. Both sampled PCs can be zero.
    (mem_dir / "sw.mem").write_text("@00000000\n00000013\n00000000\n")
    (mem_dir / "sw64.mem").write_text("@00000000\n0000000000000013\n")
    trapped = subprocess.run(res_smoke.args, capture_output=True, text=True, timeout=10)
    assert trapped.returncode == 1 and "trap" in trapped.stderr, trapped
    failure = json.loads(smoke_ok.read_text())
    assert failure["retired_pcs"] == [0, 0]
    assert failure["failed"] and not failure["passed"]
    assert failure["stop_reason"] == "startup_smoke_failed"

    # Invalid options and missing control probes must fail closed.
    for bad_cli in (
        ("--runs", "0"),
        ("--runs", "101"),
        ("--runs", "2", "--stop", ""),
        ("--runs", "2", "--stats", str(tmp_path / "s.log")),
        ("--runs", "2", "--startup-smoke"),
        ("--startup-smoke", "--no-assert"),
        ("--startup-control", "bridge"),
        ("--startup-smoke", "--startup-control", "unknown"),
        ("--startup-smoke", "--startup-control", "bridge-withheld", "--no-assert"),
        (
            "--startup-smoke",
            "--startup-control",
            "bridge-withheld",
            "+frost_startup_assertion_control=nic_reset",
        ),
        # No NIC probes in this synthetic model, so even a reverse control fails.
        ("--startup-smoke", "--startup-control", "bridge-withheld"),
        ("--startup-smoke", "+verilator+noassert"),
        ("--startup-smoke", "--expect", "coremark"),
    ):
        res_cli = subprocess.run(
            [str(binary), "--mem-dir", str(mem_dir), *bad_cli],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_cli.returncode == 2, (bad_cli, res_cli.returncode, res_cli.stderr)
