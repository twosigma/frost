# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Check paired RVY options in the builds and RTL."""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

STEER = "+define+FROST_MOV_LOAD_STEER=1"
HYBRID = "+define+FROST_RVY_HYBRID=1"
PAIR_MESSAGE = "FROST_RVY=1 needs FROST_RVY_HYBRID=1"


@pytest.mark.parametrize("makefile", ["tests", "hw/sim/native"])
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ("", ""),
        ("+define+FROST_RVY=1", PAIR_MESSAGE),
        (STEER, ""),
        ("-GVECTOR=1", ""),
        (f"+define+FROST_RVY=1 {STEER} +define+FROST_MOV_LOAD_STEER=0", PAIR_MESSAGE),
        (f"+define+FROST_RVY=1 {STEER}", PAIR_MESSAGE),
        (f"+define+FROST_RVY=1 {HYBRID} {STEER}", ""),
        ("-DFROST_RVY=1 -DFROST_RVY_HYBRID=1 -DFROST_MOV_LOAD_STEER=1", ""),
        ("-DFROST_RVY=1 -DFROST_MOV_LOAD_STEER=1 -Wno-fatal", PAIR_MESSAGE),
        ("+define+FROST_RVY=1 -GVECTOR=1", PAIR_MESSAGE),
    ],
)
def test_makefiles_refuse_options_with_rvy(
    makefile: str, arguments: str, message: str
) -> None:
    """Stop before Verilator, whose elaboration stop -Wno-fatal would hide."""
    result = subprocess.run(
        ["make", "-n", "-C", makefile, "print-rvy-options", "TOPLEVEL=frost"],
        cwd=REPO_ROOT,
        # The runner's "make clean" does not set ROOT for this checkout.
        env={
            **os.environ,
            "ROOT": "/nonexistent",
            "FROST_VERILATOR_EXTRA_ARGS": arguments,
        },
        text=True,
        capture_output=True,
        timeout=60,
    )
    if message:
        assert result.returncode != 0 and message in result.stderr, result.stderr
    else:
        assert "cannot be built" not in result.stderr, result.stderr
        assert "No rule to make target 'print-rvy-options'" in result.stderr, (
            result.stderr
        )


@pytest.mark.parametrize("makefile", ["tests", "hw/sim/native"])
@pytest.mark.parametrize(
    ("extra_env", "extra_args"),
    [
        ({"FROST_RVY_HYBRID": "1"}, ()),
        ({"FROST_RVY_HYBRID": ""}, ()),
        ({}, ("FROST_RVY_HYBRID=1",)),
    ],
    ids=["env_one", "env_empty", "cmdline_one"],
)
def test_makefiles_refuse_ambient_rvy_hybrid(
    makefile: str, extra_env: dict[str, str], extra_args: tuple[str, ...]
) -> None:
    """Reject FROST_RVY_HYBRID from the environment or make command line."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_VERILATOR_EXTRA_ARGS")
    }
    env.update(ROOT="/nonexistent", **extra_env)
    result = subprocess.run(
        [
            "make",
            "-n",
            "-C",
            makefile,
            "print-rvy-options",
            "TOPLEVEL=frost",
            *extra_args,
        ],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "Use only FROST_RVY=0 or 1" in result.stderr, result.stderr


@pytest.mark.parametrize(
    ("defines", "expected"),
    [
        (["+define+FROST_RVY=1"], PAIR_MESSAGE),
        ([HYBRID], "FROST_RVY_HYBRID=1 needs FROST_RVY=1"),
        (
            ["+define+FROST_RVY=0"],
            "define FROST_RVY as 1 for RVY, or leave it undefined",
        ),
        (
            ["+define+FROST_RVY_HYBRID=0"],
            "define FROST_RVY_HYBRID as 1 for Zyhybrid, or leave it undefined",
        ),
        ([STEER], ""),
        (["+define+FROST_RVY=1", STEER], PAIR_MESSAGE),
        (["+define+FROST_RVY=1", HYBRID, STEER], ""),
    ],
    ids=[
        "rvy",
        "hybrid_only",
        "rvy_zero",
        "hybrid_zero",
        "steer",
        "rvy_steer",
        "hybrid_steer",
    ],
)
def test_design_requires_paired_rvy_defines(defines: list[str], expected: str) -> None:
    """Refuse partial or zero-valued RVY defines independently of move/load steering."""
    result = subprocess.run(
        [
            "verilator",
            "--lint-only",
            "-Wno-UNOPTFLAT",
            "-Wno-MODDUP",
            "--top-module",
            "frost",
            "-f",
            "hw/rtl/frost.f",
            *defines,
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "ROOT": str(REPO_ROOT)},
        text=True,
        capture_output=True,
        timeout=600,
    )
    output = result.stdout + result.stderr
    if expected:
        assert result.returncode != 0, output[-2000:]
        assert expected in output, output[-2000:]
    else:
        assert result.returncode == 0, output[-2000:]


@pytest.mark.parametrize(
    ("extra_env", "extra_args", "expected", "error"),
    [
        ({"FROST_RVY": "", "FROST_PURECAP": "1"}, (), ("1", "1", "--rvy", "1"), ""),
        ({"FROST_RVY": "", "FROST_PURECAP": "0"}, (), ("0", "0", "", ""), ""),
        ({}, ("FROST_RVY=", "FROST_PURECAP=1"), ("1", "1", "--rvy", "1"), ""),
        (
            {"FROST_RVY": "", "FROST_RVY_HYBRID": "0", "FROST_PURECAP": "1"},
            (),
            (),
            "FROST_RVY and FROST_RVY_HYBRID must match",
        ),
    ],
    ids=["env_empty_purecap", "env_empty_int", "cmdline_empty_purecap", "mismatch"],
)
def test_common_mk_defaults_empty_rvy(
    extra_env: dict[str, str],
    extra_args: tuple[str, ...],
    expected: tuple[str, ...],
    error: str,
) -> None:
    """Treat an explicitly empty FROST_RVY like an unset one in common.mk."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_PURECAP", "FROST_RVY_LLVM")
    }
    env.update(FROST_RVY_LLVM="/nonexistent", **extra_env)
    result = subprocess.run(
        [
            "make",
            "-s",
            "--no-print-directory",
            "-C",
            "sw/apps/hello_world",
            "-f",
            "Makefile",
            "-f",
            "-",
            "show-rvy",
            *extra_args,
        ],
        input=(
            "show-rvy:\n"
            "\t@echo '$(FROST_RVY)|$(FROST_RVY_HYBRID)|$(IMEM_INIT_RVY_FLAG)|$(FROST_TAG_TABLE)'\n"
        ),
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if error:
        assert result.returncode != 0 and error in result.stderr, result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "|".join(expected), result.stdout


@pytest.mark.parametrize(
    ("rvy", "hybrid", "present", "refused"),
    [
        ("1", "0", "", True),
        ("0", "1", "", True),
        ("0", "0", "FROST_MOV_LOAD_STEER=1", False),
        ("1", "0", "FROST_MOV_LOAD_STEER=0", True),
        ("1", "0", "FROST_MOV_LOAD_STEER=1", True),
        ("1", "0", "FROST_MOV_LOAD_STEER", True),
        ("1", "1", "FROST_MOV_LOAD_STEER=1", False),
    ],
)
def test_synthesis_requires_paired_rvy_defines(
    rvy: str, hybrid: str, present: str, refused: bool, tmp_path: Path
) -> None:
    """Check an existing FROST_MOV_LOAD_STEER define in the Vivado fileset."""
    tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    start = tcl.index("    set rvy [getenv_default FROST_RVY 0]\n")
    hybrid_start = tcl.index("    set rvy_hybrid ", start)
    block = tcl[start : tcl.index("    # build.py --", hybrid_start)]
    harness = tmp_path / "rvy.tcl"
    harness.write_text(
        f"set option(FROST_RVY) {rvy}\n"
        f"set option(FROST_RVY_HYBRID) {hybrid}\n"
        "proc getenv_default {name default} {return $::option($name)}\n"
        f"set current_verilog_defines [list {present}]\n{block}puts accepted\n"
    )
    result = subprocess.run(
        ["tclsh", str(harness)], text=True, capture_output=True, timeout=30
    )
    if refused:
        assert (
            result.returncode != 0
            and "FROST_RVY and FROST_RVY_HYBRID must match" in result.stderr
        )
    else:
        assert result.returncode == 0 and "accepted" in result.stdout, result.stderr


@pytest.mark.parametrize("setting", [None, "0", "1"])
def test_simulation_profile_agrees_with_both_makefiles(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    setting: str | None,
) -> None:
    """An off model has no RVY defines. Reusing resolved options adds none."""
    from sim_rvy import HYBRID_DEFINES, resolve_rvy_args, simulation_rvy_settings
    from test_run_cocotb import CocotbRunner

    monkeypatch.delenv("FROST_RVY", raising=False)
    monkeypatch.delenv("FROST_PURECAP", raising=False)
    if setting is not None:
        monkeypatch.setenv("FROST_RVY", setting)
    raw = "-GVECTOR=1 +define+FROST_RVY_EXTERNAL_TAGS=1"
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", raw)
    runner = CocotbRunner.for_test("hello_world")
    # The runner put this test's registry settings into the environment.
    request.addfinalizer(runner.restore_environment)
    enabled = setting != "0"
    args = resolve_rvy_args(raw, os.environ)
    assert args.split() == raw.split() + (list(HYBRID_DEFINES) if enabled else [])
    assert resolve_rvy_args(args, os.environ) == args
    assert runner._effective_rvy_profile() == ("hybrid" if enabled else "rvy0")
    assert not runner._purecap_app_build()
    assert simulation_rvy_settings(args, os.environ) == {
        "FROST_RVY": int(enabled),
        "FROST_RVY_HYBRID": int(enabled),
        "FROST_RVY_EXTERNAL_TAGS": 1,
    }
    for path in ("tests", "hw/sim/native"):
        result = subprocess.run(
            [
                "make",
                "-s",
                "--no-print-directory",
                "-C",
                path,
                "-f",
                "Makefile",
                "-f",
                "-",
                "show-sim-selection",
                f"ROOT={REPO_ROOT}",
                "TOPLEVEL=frost",
            ],
            input="show-sim-selection:\n\t@echo 'OPTIONS=$(FROST_VERILATOR_EXTRA_ARGS)'\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert f"OPTIONS={args}" in result.stdout.splitlines()
    monkeypatch.setenv("FROST_PURECAP", "1")
    if enabled:
        assert runner._purecap_app_build() and runner._hybrid_app_build()
    else:
        with pytest.raises(ValueError, match="needs RVY"):
            runner._purecap_app_build()


@pytest.mark.parametrize(
    ("setting", "args"),
    [
        ("yes", ""),
        ("0", "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"),
        ("1", "-DFROST_RVY=0"),
        ("1", "+define+OTHER+FROST_RVY_HYBRID=1"),
        ("1", "-UFROST_RVY"),
    ],
)
def test_refuse_mismatched_rvy_selection(setting: str, args: str) -> None:
    """An unsupported setting must fail before either program or model builds."""
    from sim_rvy import resolve_rvy_args

    with pytest.raises(ValueError, match="FROST_RVY"):
        resolve_rvy_args(args, {"FROST_RVY": setting})


def test_reader_options_use_the_same_pair() -> None:
    """Raw reader flags and the single environment choice cannot disagree."""
    from sim_rvy import reader_defines

    pair = ("-DFROST_RVY=1", "-DFROST_RVY_HYBRID=1")
    assert reader_defines((), {}) == pair
    assert reader_defines(pair, {"FROST_RVY": "1"}) == pair
    assert reader_defines(("-DOTHER",), {"FROST_RVY": "0"}) == ("-DOTHER",)
    for flags in (pair[:1], pair[1:], ("-DFROST_RVY=0",)):
        with pytest.raises(ValueError, match="FROST_RVY"):
            reader_defines(flags, {})
    with pytest.raises(ValueError, match="conflicts"):
        reader_defines(pair, {"FROST_RVY": "0"})
