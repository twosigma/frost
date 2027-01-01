#    Copyright (c) 2026 John Goodacre.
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

"""A purecap-only bitstream takes the purecap BRAM program, others the integer one.

VCU118 scalar and RVY vector designs can select an MMCM setting with
--cpu-clock-hz. The vector design without RVY has one fixed clock.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
# Read before the fixture below clears it for the tests.
RVY_LLVM = os.environ.get("FROST_RVY_LLVM", "")


def _load_fpga_build() -> Any:
    """Load the standalone build script without adding it to mypy's graph."""
    module_path = REPO_ROOT / "fpga/build/build.py"
    spec = importlib.util.spec_from_file_location("frost_fpga_rvy_build", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fpga_build: Any = _load_fpga_build()


@pytest.fixture(autouse=True)
def _design_without_rvy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the design without RVY where a test names none.

    test_default_design restores the default and checks it.
    """
    monkeypatch.setattr(fpga_build, "DEFAULT_RVY", False)


@pytest.fixture(autouse=True)
def _restore_build_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start without the build's variables; main() writes them to os.environ."""
    for name in ("FROST_RVY", "FROST_PURECAP", "FROST_RVY_LLVM", "FROST_RVY_HYBRID"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for name in (
        "FROST_PERF_COUNTERS",
        "FROST_DDR_CAPACITY_LOG2_BYTES",
        "FROST_VCU118_CPU_CLK_HZ",
        "FROST_VECTOR",
        "FROST_VECTOR_FP_LANES",
        "FROST_DEBUG_ILA",
        "FROST_GTY_RX_EQ",
        *fpga_build.FP_SWITCHES,
        "FROST_VLEN",
        "FROST_MISALIGNED_HW",
    ):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.mark.parametrize(
    "rvy,requested,environment,expected",
    (
        (False, None, {}, "integer"),
        (False, "integer", {}, "integer"),
        (True, None, {}, "purecap"),
        (True, "purecap", {}, "purecap"),
        (False, None, {"FROST_RVY": "0", "FROST_PURECAP": "0"}, "integer"),
        (False, None, {"FROST_RVY": "", "FROST_PURECAP": ""}, "integer"),
        (True, None, {"FROST_RVY": "1", "FROST_PURECAP": "1"}, "purecap"),
    ),
)
def test_bram_program_follows_the_design(
    rvy: bool, requested: str | None, environment: dict[str, str], expected: str
) -> None:
    """The BRAM program is purecap exactly when the design is RVY."""
    build = fpga_build.resolve_bram_program_build(rvy, requested, environment)
    assert build == expected


@pytest.mark.parametrize(
    "rvy,requested,environment,message",
    (
        (True, "integer", {}, "--bram-program integer does not match an RVY design"),
        (False, "purecap", {}, "--bram-program purecap does not match a design"),
        (False, None, {"FROST_RVY": "1"}, "FROST_RVY=1 in the environment conflicts"),
        (True, None, {"FROST_RVY": "0"}, "FROST_RVY=0 in the environment conflicts"),
        (False, None, {"FROST_PURECAP": "1"}, "FROST_PURECAP=1 in the environment"),
        (True, None, {"FROST_PURECAP": "0"}, "FROST_PURECAP=0 in the environment"),
        (True, None, {"FROST_RVY": "2"}, "FROST_RVY must be 0 or 1"),
        (False, None, {"FROST_PURECAP": "yes"}, "FROST_PURECAP must be 0 or 1"),
    ),
)
def test_mismatched_design_and_bram_program_are_refused(
    rvy: bool, requested: str | None, environment: dict[str, str], message: str
) -> None:
    """Neither an option nor an inherited variable may pair the wrong program."""
    with pytest.raises(ValueError, match=message):
        fpga_build.resolve_bram_program_build(rvy, requested, environment)


@pytest.mark.parametrize(
    "board,app,options,purecap,rvy",
    (
        ("vcu118", "bootrom", [], "0", None),
        ("vcu118", "bootrom", ["--bram-program", "integer"], "0", None),
        ("vcu118", "bootrom", ["--rvy", "--no-rvy-hybrid"], "1", "1"),
        (
            "vcu118",
            "bootrom",
            ["--rvy", "--no-rvy-hybrid", "--bram-program", "purecap"],
            "1",
            "1",
        ),
        ("x3", "hello_world", [], "0", None),
        ("x3", "hello_world", ["--rvy", "--no-rvy-hybrid"], "1", "1"),
    ),
)
def test_build_exports_the_design_and_its_bram_program(
    board: str,
    app: str,
    options: list[str],
    purecap: str,
    rvy: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main() hands synthesis FROST_RVY and the software build FROST_PURECAP."""
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", board, "--stop-after", "synth", *options]
    )
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, _clock: int, app_name: str = "hello_world"
    ) -> bool:
        environment = fpga_build.os.environ
        observed.append(
            (app_name, environment["FROST_PURECAP"], environment.get("FROST_RVY"))
        )
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert observed == [(app, purecap, rvy)]


@pytest.mark.parametrize("hybrid", (False, True))
def test_rvy_design_takes_the_vector_unit(
    hybrid: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main hands synthesis both the VCU118 vector unit and RVY."""
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    options = ["--rvy", "--rvy-hybrid"] if hybrid else ["--rvy", "--no-rvy-hybrid"]
    monkeypatch.setattr(
        sys,
        "argv",
        ["build.py", "vcu118", "--stop-after", "synth", "--vector", *options],
    )
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, clock: int, app_name: str = "hello_world"
    ) -> bool:
        environment = fpga_build.os.environ
        observed.append(
            (
                app_name,
                clock,
                environment["FROST_VECTOR"],
                environment["FROST_RVY"],
                environment.get("FROST_RVY_HYBRID"),
            )
        )
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    clock = fpga_build.VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ
    assert observed == [("bootrom", clock, "1", "1", "1" if hybrid else None)]


def test_rvy_synthesis_keeps_the_vector_unit() -> None:
    """The synthesis step neither removes the unit from an RVY design nor refuses it."""
    step_tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text(encoding="utf-8")
    # Only --no-vector, on the X3, builds the design without the unit.
    assert step_tcl.count("-generic VECTOR=0") == 1
    assert "FROST_RVY=1 cannot be built with the vector unit" not in step_tcl


def test_x3_netlist_configuration_records_rvy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An RVY X3 checkpoint resumes only as RVY and is never the reference netlist."""
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    for name, value in (
        ("FROST_PERF_COUNTERS", "0"),
        ("FROST_CPU_CLK_DIV", "1"),
        ("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),
        ("FROST_NORMAL_FETCH_LINES", "256"),
    ):
        monkeypatch.setenv(name, value)
    for rvy in (False, True):
        if rvy:
            monkeypatch.setenv("FROST_RVY", "1")
        else:
            monkeypatch.delenv("FROST_RVY", raising=False)
        for suffix in (".dcp", *fpga_build.STAGE_REPORTS):
            (source / f"post_synth{suffix}").write_bytes(b"stage output")
        fpga_build.copy_results_to_main_work(
            source, dest, "post_synth.dcp", "post_synth"
        )
        config = json.loads((dest / fpga_build.X3_NETLIST_CONFIG_NAME).read_text())
        assert config.get("rvy", 0) == int(rvy)
        assert fpga_build.is_reference_x3_netlist(dest) == (not rvy)
        assert fpga_build.require_x3_netlist_configuration(dest, 1, 30, 256, rvy=rvy)
        assert not fpga_build.require_x3_netlist_configuration(
            dest, 1, 30, 256, rvy=not rvy
        )


@pytest.mark.parametrize(
    "options,environment,message",
    (
        (
            ["--rvy", "--no-rvy-hybrid", "--bram-program", "integer"],
            {},
            "does not match an RVY design",
        ),
        (["--bram-program", "purecap"], {}, "does not match a design without RVY"),
        ([], {"FROST_RVY": "1"}, "FROST_RVY=1 in the environment conflicts"),
        ([], {"FROST_PURECAP": "1"}, "FROST_PURECAP=1 in the environment conflicts"),
        (
            ["--rvy", "--no-rvy-hybrid"],
            {"FROST_PURECAP": "0"},
            "FROST_PURECAP=0 in the environment",
        ),
    ),
)
def test_build_refuses_a_mismatched_pair_before_compiling(
    options: list[str],
    environment: dict[str, str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mismatch stops the build as a usage error; nothing is compiled."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        sys, "argv", ["build.py", "vcu118", "--stop-after", "synth", *options]
    )

    def compile_firmware(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("the BRAM program was compiled")

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


def _write_generator(root: Path, *, rvy_mode: bool) -> None:
    """Write a stand-in predecode image generator, with or without --rvy."""
    script = root / fpga_build.IMEM_INIT_SCRIPT
    script.parent.mkdir(parents=True, exist_ok=True)
    option = 'parser.add_argument("--rvy", action="store_true")\n' if rvy_mode else ""
    script.write_text(f"import argparse\nparser = argparse.ArgumentParser()\n{option}")


@pytest.mark.parametrize("purecap", (False, True))
def test_bram_program_compile_selects_the_build(
    purecap: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make is told the build, and a purecap build gets the RVY LLVM."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=True)
    llvm = tmp_path / "rvy-llvm"
    (llvm / "bin").mkdir(parents=True)
    (llvm / "bin/clang").write_text("#!/bin/sh\n")
    (llvm / "bin/clang").chmod(0o755)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_PURECAP", "1" if purecap else "0")
    monkeypatch.setenv("FROST_RVY", "1" if purecap else "0")
    monkeypatch.setenv("FROST_RVY_LLVM", str(llvm))
    # A simulation's setting must not reach the generator of a bitstream's images.
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "+define+FROST_RVY=1")
    calls = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs["env"], kwargs["cwd"]))
        for assignment in command[2:]:
            _name, value = assignment.split("=", maxsplit=1)
            if "/" in value:  # an output file, not a setting such as MEM_CONFIG
                Path(value).write_text("generated\n")
        return fpga_build.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    output = tmp_path / "work/hello_world"
    assert fpga_build.compile_hello_world(tmp_path, output, 200_000_000, "bootrom")
    ((command, environment, directory),) = calls
    assert directory == tmp_path / "sw/apps/bootrom"
    assert command[0] == "make" and "FPGA_CPU_CLK_FREQ=200000000" in command
    assert environment["FROST_PURECAP"] == str(int(purecap))
    assert environment["FROST_RVY"] == str(int(purecap))
    assert "FROST_VERILATOR_EXTRA_ARGS" not in environment
    assert f"VERILOG_HEX_FILE={output / 'sw.mem'}" in command
    if purecap:
        assert environment["FROST_RVY_LLVM"] == str(llvm)
        assert environment["FROST_PURECAP_OBJCOPY"] == "riscv-none-elf-objcopy"
    else:
        assert "FROST_PURECAP_OBJCOPY" not in environment


def test_purecap_bram_program_needs_the_rvy_llvm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the RVY LLVM the purecap build fails; it never falls back."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=True)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_PURECAP", "1")
    monkeypatch.setenv("FROST_RVY", "1")

    def fake_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("make ran without the RVY LLVM")

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    assert not fpga_build.compile_hello_world(
        tmp_path, tmp_path / "work", 200_000_000, "bootrom"
    )
    assert "needs the RVY LLVM" in capsys.readouterr().err


@pytest.mark.parametrize("rvy,purecap", (("1", "0"), ("0", "1"), ("1", ""), ("", "1")))
def test_predecode_images_and_program_of_different_designs_are_refused(
    rvy: str,
    purecap: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """RV64Y images of an integer program, or the reverse, are never built."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=True)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_RVY", rvy)
    monkeypatch.setenv("FROST_PURECAP", purecap)

    def fake_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("make ran for a mismatched pair")

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    assert not fpga_build.compile_hello_world(
        tmp_path, tmp_path / "work", 200_000_000, "bootrom"
    )
    assert "RV64Y predecode images" in capsys.readouterr().err


def test_rvy_build_needs_a_generator_with_the_rvy_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A generator that writes RV64C images only cannot serve an RVY design."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=False)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_RVY", "1")
    monkeypatch.setenv("FROST_PURECAP", "1")

    def fake_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("make ran without an RV64Y image generator")

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    assert not fpga_build.imem_generator_has_rvy_mode(tmp_path)
    assert not fpga_build.compile_hello_world(
        tmp_path, tmp_path / "work", 200_000_000, "bootrom"
    )
    assert "writes RV64C predecode images only" in capsys.readouterr().err
    _write_generator(tmp_path, rvy_mode=True)
    assert fpga_build.imem_generator_has_rvy_mode(tmp_path)


def test_predecode_images_take_the_design_through_one_make_variable() -> None:
    """common.mk hands the generator --rvy for FROST_RVY=1 and nothing otherwise."""
    common_mk = (REPO_ROOT / "sw/common/common.mk").read_text()
    assert fpga_build.IMEM_INIT_SCRIPT == "sw/common/generate_imem_predecode_init.py"
    assert (
        "IMEM_INIT_RVY_FLAG :=\nifeq ($(FROST_RVY),1)\nifneq ($(FROST_PURECAP),1)\n"
        "ifneq ($(FROST_RVY_HYBRID),1)\n"
        "$(error FROST_RVY=1 writes the memory images of an RVY design" in common_mk
    )
    assert (
        f"IMEM_INIT_RVY_FLAG := {fpga_build.IMEM_INIT_RVY_OPTION}\nendif" in common_mk
    )
    assert (
        "python3 $(IMEM_INIT_SCRIPT) $(VERILOG_HEX_FILE) $(IMEM_INIT_RVY_FLAG) \\"
        in common_mk
    )
    # One generator call writes every instruction-memory image, and a change
    # of design rebuilds them.
    assert common_mk.count("python3 $(IMEM_INIT_SCRIPT)") == 1
    assert common_mk.count("IMEM_INIT_RVY_FLAG := --rvy") == 1
    assert "|IMEM_INIT_RVY_FLAG=$(IMEM_INIT_RVY_FLAG)" in common_mk
    # The Zyhybrid design's images also keep YMODESW from pairing.
    assert (
        "ifeq ($(FROST_RVY)-$(FROST_RVY_HYBRID),1-1)\n"
        "IMEM_INIT_RVY_FLAG += --rvy-hybrid\nendif" in common_mk
    )
    # Whether this checkout's generator has the mode decides whether an RVY
    # bitstream can be built from it at all.
    generator = (REPO_ROOT / fpga_build.IMEM_INIT_SCRIPT).read_text()
    assert fpga_build.imem_generator_has_rvy_mode(REPO_ROOT) == ('"--rvy"' in generator)


def test_rvy_reaches_synthesis_as_a_define_of_one() -> None:
    """Synthesis defines FROST_RVY=1 for --rvy and nothing otherwise."""
    step_tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "set rvy [getenv_default FROST_RVY 0]" in step_tcl
    assert "lappend current_verilog_defines FROST_RVY=1" in step_tcl
    # The design is RVY whenever the macro is defined, so 0 is never defined,
    # and the board keeps the internal tag setup.
    assert "FROST_RVY=0" not in step_tcl
    assert "FROST_RVY=$" not in step_tcl
    assert "lappend current_verilog_defines FROST_RVY_EXTERNAL_TAGS" not in step_tcl
    package = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
    assert "`ifdef FROST_RVY\n  `define FROST_RVY_ON 1" in package
    top = (REPO_ROOT / "hw/rtl/cpu_top/cpu_top.sv").read_text()
    assert "define FROST_RVY as 1 for RVY, or leave it undefined" in top
    # The software switch the BRAM program build reads.
    common_mk = (REPO_ROOT / "sw/common/common.mk").read_text()
    assert "ifeq ($(FROST_PURECAP),1)" in common_mk
    # The purecap linker scripts of the two BRAM programs.
    expected_ddr = (
        "DDR  (rwx) : ORIGIN = 0x80000000, "
        "LENGTH = DEFINED(__frost_ddr_usable_bytes) ? __frost_ddr_usable_bytes : 1024M"
    )
    for linker in sorted((REPO_ROOT / "sw").rglob("link_purecap.ld")):
        text = linker.read_text(encoding="utf-8")
        assert expected_ddr in text, linker
        assert "LENGTH = 2048M" not in text, linker


def test_vcu118_clock_choices_are_board_mmcm_settings() -> None:
    """The RVY vector build can use each setting below the scalar rating."""
    clock_rtl = (REPO_ROOT / "boards/vcu118/vcu118_clock.sv").read_text()
    case = re.search(r"case \(CPU_CLK_HZ\)\s*\n\s*([0-9_,\s]+):", clock_rtl)
    assert case is not None
    settings = {int(value.replace("_", "")) for value in case[1].split(",")}
    rated = fpga_build.BOARD_CONFIG["vcu118"]["clock_freq"]
    choices = fpga_build.VCU118_CPU_CLOCK_HZ_CHOICES
    vector = fpga_build.VCU118_VECTOR_CLOCK_FREQ
    assert vector in settings
    rvy_vector = fpga_build.VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES
    assert set(choices) == {100_000_000, rated}
    assert set(choices) <= settings
    assert set(rvy_vector) == {hz for hz in settings if hz < rated}
    # The loader accepts the same clocks for FROST_CPU_CLK_HZ.
    loader = _load_loader()
    assert loader.VCU118_CPU_CLOCK_HZ_CHOICES == choices
    assert loader.VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES == rvy_vector


def test_vcu118_mmcm_makes_each_clock_exactly() -> None:
    """Every CPU clock and its CPU/4 clock are exact, within the MMCM's limits."""
    clock_rtl = (REPO_ROOT / "boards/vcu118/vcu118_clock.sv").read_text()

    def setting(name: str, clock: int) -> Fraction:
        chain = re.search(rf"\b{name}\s*=(.*?);", clock_rtl, re.DOTALL)
        assert chain is not None
        chosen = {
            int(hz.replace("_", "")): value
            for hz, value in re.findall(
                r"CPU_CLK_HZ == ([0-9_]+)\) \? ([0-9.]+)", chain[1]
            )
        }
        default = chain[1].split(":")[-1].strip()
        return Fraction(chosen.get(clock, default))

    clocks = {
        *fpga_build.VCU118_CPU_CLOCK_HZ_CHOICES,
        *fpga_build.VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES,
    }
    for clock in clocks:
        pfd = Fraction(300_000_000) / setting("DivclkDiv", clock)
        vco = pfd * setting("ClkfboutMult", clock)
        assert 10_000_000 <= pfd <= 450_000_000, clock
        assert 800_000_000 <= vco <= 1_600_000_000, clock
        assert vco / setting("Clkout0Div", clock) == clock
        assert vco / setting("Clkout1Div", clock) == Fraction(clock, 4)


@pytest.mark.parametrize(
    "options,environment,clock,exported",
    (
        ([], {}, 200_000_000, None),
        ([], {"FROST_VCU118_CPU_CLK_HZ": ""}, 200_000_000, None),
        (["--cpu-clock-hz", "200000000"], {}, 200_000_000, None),
        (["--cpu-clock-hz", "100000000"], {}, 100_000_000, "100000000"),
        (["--rvy", "--cpu-clock-hz", "100000000"], {}, 100_000_000, None),
        (
            ["--cpu-clock-hz", "100000000"],
            {"FROST_VCU118_CPU_CLK_HZ": "100000000"},
            100_000_000,
            "100000000",
        ),
        # The RVY vector build exports any override of the fixed vector clock.
        (["--rvy", "--vector"], {}, 125_000_000, "125000000"),
        (["--rvy", "--no-vector"], {}, 100_000_000, "100000000"),
        (
            ["--rvy", "--no-vector", "--cpu-clock-hz", "200000000"],
            {},
            200_000_000,
            None,
        ),
        *(
            (
                ["--rvy", *hybrid, "--vector", "--cpu-clock-hz", str(hz)],
                {},
                hz,
                None if hz == fpga_build.VCU118_VECTOR_CLOCK_FREQ else str(hz),
            )
            for hz in (100_000_000, 125_000_000, 150_000_000, 162_500_000)
            for hybrid in (["--no-rvy-hybrid"], ["--rvy-hybrid"])
        ),
        # The vector build keeps its fixed clock and exports nothing.
        (["--vector"], {}, 100_000_000, None),
        (
            ["--vector"],
            {"FROST_VCU118_CPU_CLK_HZ": "100000000"},
            100_000_000,
            None,
        ),
    ),
)
def test_vcu118_cpu_clock_reaches_the_boot_rom_and_synthesis(
    options: list[str],
    environment: dict[str, str],
    clock: int,
    exported: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthesis receives a clock override only when the default changes."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", "vcu118", "--stop-after", "synth", *options]
    )
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, clock_hz: int, app_name: str = "hello_world"
    ) -> bool:
        observed.append(
            (app_name, clock_hz, fpga_build.os.environ.get("FROST_VCU118_CPU_CLK_HZ"))
        )
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert observed == [("bootrom", clock, exported)]


@pytest.mark.parametrize(
    "board,options,environment,message",
    (
        ("x3", ["--cpu-clock-hz", "100000000"], {}, "only supported for vcu118"),
        (
            "vcu118",
            [],
            {"FROST_VCU118_CPU_CLK_HZ": "100000000"},
            "FROST_VCU118_CPU_CLK_HZ=100000000 in the environment conflicts",
        ),
        ("vcu118", ["--cpu-clock-hz", "150000000"], {}, "unsupported VCU118"),
        ("vcu118", ["--cpu-clock-hz", "162500000"], {}, "unsupported VCU118"),
        ("vcu118", ["--cpu-clock-hz", "133000000"], {}, "invalid choice"),
        (
            "vcu118",
            ["--rvy", "--no-vector", "--cpu-clock-hz", "125000000"],
            {},
            "unsupported VCU118 CPU clock",
        ),
        (
            "vcu118",
            ["--rvy", "--vector", "--cpu-clock-hz", "200000000"],
            {},
            "unsupported VCU118 CPU clock",
        ),
        (
            "vcu118",
            ["--vector", "--cpu-clock-hz", "100000000"],
            {},
            "--cpu-clock-hz is for the scalar build",
        ),
        (
            "vcu118",
            ["--vector", "--cpu-clock-hz", "200000000"],
            {},
            "--cpu-clock-hz is for the scalar build",
        ),
        (
            "vcu118",
            ["--vector"],
            {"FROST_VCU118_CPU_CLK_HZ": "162500000"},
            "FROST_VCU118_CPU_CLK_HZ=162500000 in the environment conflicts",
        ),
    ),
)
def test_vcu118_cpu_clock_refuses_other_boards_clocks_and_conflicts(
    board: str,
    options: list[str],
    environment: dict[str, str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing is compiled when the clock request cannot be built."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        sys, "argv", ["build.py", board, "--stop-after", "synth", *options]
    )

    def compile_firmware(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("the BRAM program was compiled")

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


def test_vcu118_cpu_clock_override_reaches_vivado_once() -> None:
    """Synthesis and the block design change only when the variable is set."""
    step_tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert 'set vcu118_cpu_clk_hz [getenv_default FROST_VCU118_CPU_CLK_HZ ""]' in (
        step_tcl
    )
    guarded = step_tcl.index('if {$vcu118_cpu_clk_hz ne ""} {')
    generic = step_tcl.index(
        "lappend synth_args -generic CPU_CLK_HZ=$vcu118_cpu_clk_hz"
    )
    assert guarded < generic
    assert step_tcl.count("-generic CPU_CLK_HZ=$vcu118_cpu_clk_hz") == 1
    # The vector build's own CPU_CLK_HZ is the only other one.
    assert step_tcl.count("-generic CPU_CLK_HZ=") == 2
    vector_generic = "-generic CPU_CLK_HZ=$vector_clock_hz\n"
    assert step_tcl.count(vector_generic) == 1
    own = step_tcl.index('if {$vector_clock_hz eq ""} {')
    assert own < step_tcl.index("vcu118_vector_cpu_clock_hz.txt", own)
    assert own < step_tcl.index("set vector_clock_hz [string trim [read $clock_file]]")
    assert own < step_tcl.index(vector_generic)
    vector_refused = step_tcl.index("the vector build's CPU clock is fixed", guarded)
    assert guarded < vector_refused < generic
    bd_tcl = (REPO_ROOT / "fpga/build/vcu118_ddr_bd.tcl").read_text()
    assert "set cpu_clk_hz 200000000" in bd_tcl
    assert "vcu118_vector_cpu_clock_hz.txt" in bd_tcl
    assert "set cpu_clk_hz [string trim [read $clock_file]]" in bd_tcl
    assert "set cpu_clk_hz $::env(FROST_VCU118_CPU_CLK_HZ)" in bd_tcl
    top = (REPO_ROOT / "boards/vcu118/vcu118_frost.sv").read_text()
    assert "parameter int unsigned CPU_CLK_HZ = 200_000_000," in top


_BD_HARNESS = r"""
proc create_bd_port {args} {
    set index [lsearch -exact $args -freq_hz]
    if {$index >= 0} {puts "CLOCK [lindex $args end] [lindex $args [expr {$index+1}]]"}
    return [lindex $args end]
}
# The interface limits the design checks after validation.
proc get_property {prop args} {expr {[string match CONFIG.NUM_READ_* $prop] ? 16 : 8}}
proc unknown {cmd args} {
    switch -- $cmd {
        create_bd_design - create_bd_cell - create_bd_intf_port -
        get_bd_ports - get_bd_pins - get_bd_intf_ports - get_bd_intf_pins -
        get_bd_addr_spaces - get_bd_addr_segs {return [lindex $args end]}
        set_property - connect_bd_net - connect_bd_intf_net - assign_bd_address -
        exclude_bd_addr_seg - validate_bd_design - save_bd_design {return}
        add_files {
            # Only the DDR guard of a design with RVY is added to the project.
            if {$args eq [list -norecurse [lindex $::argv 1]]} {
                puts "ADDED [lindex $args end]"
                return
            }
            error "Unexpected command $cmd $args"
        }
        default {error "Unexpected command $cmd $args"}
    }
}
source [lindex $argv 0]
create_vcu118_ddr_bd
"""


@pytest.mark.parametrize(
    "vector,rvy,clock_env,expected",
    (
        (None, None, None, 200_000_000),
        ("0", None, None, 200_000_000),
        ("1", None, None, 100_000_000),
        (None, None, "100000000", 100_000_000),
        ("0", None, "100000000", 100_000_000),
        ("1", None, "100000000", "the vector build's CPU clock is fixed"),
        ("1", "0", "125000000", "the vector build's CPU clock is fixed"),
        ("1", None, "162500000", "the vector build's CPU clock is fixed"),
        (None, None, "100000001", "divisible by 4"),
        ("1", "1", None, 100_000_000),
        ("1", "1", "100000000", 100_000_000),
        ("1", "1", "125000000", 125_000_000),
        ("1", "1", "150000000", 150_000_000),
        ("1", "1", "162500000", 162_500_000),
    ),
)
def test_vcu118_block_design_takes_the_selected_cpu_clock(
    tmp_path: Path,
    vector: str | None,
    rvy: str | None,
    clock_env: str | None,
    expected: int | str,
) -> None:
    """The clocks follow the override, and only an RVY design adds the DDR guard."""
    harness = tmp_path / "bd.tcl"
    harness.write_text(_BD_HARNESS)
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "FROST_CPU_CLK_DIV",
            "FROST_RVY",
            "FROST_VECTOR",
            "FROST_VCU118_CPU_CLK_HZ",
        )
    }
    if rvy is not None:
        env["FROST_RVY"] = rvy
    if vector is not None:
        env["FROST_VECTOR"] = vector
    if clock_env is not None:
        env["FROST_VCU118_CPU_CLK_HZ"] = clock_env
    guard = REPO_ROOT / "boards/xilinx_ddr_guard.v"
    result = subprocess.run(
        ["tclsh", str(harness), str(REPO_ROOT / "fpga/build/vcu118_ddr_bd.tcl")]
        + [str(guard)],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    if isinstance(expected, str):
        assert result.returncode != 0
        assert expected in result.stderr
        return
    assert result.returncode == 0, result.stderr
    assert f"CLOCK cpu_clk {expected}\n" in result.stdout
    assert f"CLOCK jtag_clk {expected // 4}\n" in result.stdout
    added = [line for line in result.stdout.splitlines() if line.startswith("ADDED ")]
    assert added == ([f"ADDED {guard}"] if rvy == "1" else [])


def _load_loader() -> Any:
    """Load the software loader without leaving its import paths installed."""
    module_path = REPO_ROOT / "fpga/load_software/load_software.py"
    spec = importlib.util.spec_from_file_location("frost_rvy_loader", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module


@pytest.mark.parametrize(
    "vector,clock,accepted",
    (
        (None, "100000000", True),
        (False, "100000000", True),
        # The supported RVY vector settings.
        (True, "100000000", True),
        (True, "125000000", True),
        (True, "150000000", True),
        (None, "125000000", False),
        (None, "200000000", True),
        (False, "200000000", True),
        (True, "200000000", False),
        # The highest RVY vector setting is also unavailable on scalar builds.
        (None, "162500000", False),
        (True, "162500000", True),
        (False, "162500000", False),
        (None, "150000000", False),
        (False, "150000000", False),
    ),
)
def test_loader_takes_the_scalar_and_vector_clocks(
    vector: bool | None, clock: str, accepted: bool
) -> None:
    """FROST_CPU_CLK_HZ names a --cpu-clock-hz clock of the scalar or vector build."""
    loader = _load_loader()
    environment = {"FROST_CPU_CLK_HZ": clock}
    if accepted:
        assert loader.board_clock_freq("vcu118", environment, vector=vector) == (
            int(clock),
            True,
        )
    else:
        with pytest.raises(ValueError, match="fixed CPU clock"):
            loader.board_clock_freq("vcu118", environment, vector=vector)


def test_loader_keeps_the_vector_clock_without_rvy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A VCU118 vector build without RVY has its one clock, however it is named."""
    loader = _load_loader()
    environment = {"FROST_CPU_CLK_HZ": "125000000"}
    with pytest.raises(ValueError, match="without RVY use a fixed CPU clock"):
        loader.board_clock_freq("vcu118", environment, vector=True, rvy=False)
    for design in ({"rvy": True}, {"rvy_hybrid": True}, {}):
        assert loader.board_clock_freq(
            "vcu118", environment, vector=True, **design
        ) == (125_000_000, True)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    monkeypatch.setattr(loader, "read_vcu118_bitstream_metadata", lambda _root: None)
    for name in ("EXTRA_CFLAGS", "FROST_PURECAP", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FROST_CPU_CLK_HZ", "125000000")
    argv = ["load", "vcu118", "hello_world", "--no-rvy-hybrid", "--vector"]
    monkeypatch.setattr(sys, "argv", [*argv, "--build-only"])
    with pytest.raises(SystemExit):
        loader.main()
    assert "without RVY use a fixed CPU clock" in capsys.readouterr().err


# The programs that this repository ports to purecap code: the boot stages and
# the test programs. A later change to one of them can break that build alone.
PURECAP_PROGRAMS = (
    *("bootrom", "fsbl", "fsbl_standin_opensbi", "fsbl_standin_uboot"),
    *("cap_test", "csr_rmw_test", "csr_test", "ddr_test", "fpu_test"),
    *("hello_world", "imsic_csr_test", "isa_test", "l2_capacity_chase"),
    *("memory_test", "rv64_amo_test", "smode_test", "sscofpmf_test", "sstc_test"),
    *("sstvala_fault_test", "sstvala_test", "tomasulo_perf", "tomasulo_test"),
    *("umode_test", "vec_mem_test", "zihpm_test"),
)


@pytest.mark.skipif(not RVY_LLVM, reason="FROST_RVY_LLVM is not set")
@pytest.mark.parametrize("app", PURECAP_PROGRAMS)
def test_purecap_programs_compile(app: str, tmp_path: Path) -> None:
    """The ported programs build as purecap code."""
    for part in ("common", "lib", f"apps/{app}"):
        shutil.copytree(REPO_ROOT / "sw" / part, tmp_path / "sw" / part)
    if app == "tomasulo_perf":
        shutil.copytree(
            REPO_ROOT / "sw/apps/tomasulo_test", tmp_path / "sw/apps/tomasulo_test"
        )
    objcopy = f"{fpga_build.default_riscv_prefix(REPO_ROOT)}objcopy"
    result = subprocess.run(
        ["make", "FROST_PURECAP=1", f"FROST_PURECAP_OBJCOPY={objcopy}", "sw.elf"],
        cwd=tmp_path / "sw/apps" / app,
        env=os.environ | {"FROST_RVY_LLVM": RVY_LLVM, "GENERATE_IMEM_INIT": "0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert (tmp_path / "sw/apps" / app / "sw.elf").is_file()


def test_no_program_gives_a_pointer_to_an_integer_operand() -> None:
    """A purecap compiler refuses a pointer in an inline-assembly "r" operand.

    PTR_ASM_REG (sw/lib/include/ptr_asm.h) is the operand for both builds. This
    source check works even when no RVY compiler is installed.
    """
    wrong = re.compile(r'"r"\s*\(\s*frost_ptr\s*\(')
    found = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "sw").rglob("*.[ch]")
        if "arch_test" not in path.parts
        and wrong.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert not found


def test_purecap_firmware_tree_follows_the_cpu_clock() -> None:
    """The purecap firmware's tree is the committed one at the rated clock only."""
    purecap_mk = (REPO_ROOT / "sw/uboot/purecap.mk").read_text()
    assert "call vcu118_metadata,m.VCU118_SCALAR_CLOCK_FREQ" in purecap_mk
    assert (
        "ifeq ($(DTS_VARIANT) $(strip $(FPGA_CPU_CLK_FREQ)),purecap "
        "$(VCU118_RATED_CLOCK))" in purecap_mk
    )
    assert "--cpu-clock-hz $(strip $(FPGA_CPU_CLK_FREQ))" in purecap_mk


# Zyhybrid (--rvy-hybrid): the RVY design with FROST_RVY_HYBRID=1, which leaves
# reset in Integer Pointer Mode and takes the integer BRAM program with the
# RV64Y predecode images its instruction memory holds.


@pytest.mark.parametrize(
    "requested,environment",
    (
        (None, {}),
        ("integer", {}),
        (None, {"FROST_RVY": "1", "FROST_PURECAP": "0", "FROST_RVY_HYBRID": "1"}),
    ),
)
def test_hybrid_bram_program_is_the_integer_build(
    requested: str | None, environment: dict[str, str]
) -> None:
    """A Zyhybrid design takes the integer program."""
    build = fpga_build.resolve_bram_program_build(True, requested, environment, True)
    assert build == "integer"


@pytest.mark.parametrize(
    "rvy,hybrid,requested,environment,message",
    (
        (True, True, "purecap", {}, "does not match a Zyhybrid design"),
        (True, False, None, {"FROST_RVY_HYBRID": "1"}, "FROST_RVY_HYBRID=1 in the"),
        (False, False, None, {"FROST_RVY_HYBRID": "1"}, "FROST_RVY_HYBRID=1 in the"),
        (True, True, None, {"FROST_RVY_HYBRID": "0"}, "FROST_RVY_HYBRID=0 in the"),
        (True, True, None, {"FROST_PURECAP": "1"}, "FROST_PURECAP=1 in the"),
        (True, True, None, {"FROST_RVY_HYBRID": "yes"}, "FROST_RVY_HYBRID must be"),
    ),
)
def test_mismatched_hybrid_design_and_program_are_refused(
    rvy: bool,
    hybrid: bool,
    requested: str | None,
    environment: dict[str, str],
    message: str,
) -> None:
    """Neither an option nor an inherited variable may change the hybrid pairing."""
    with pytest.raises(ValueError, match=message):
        fpga_build.resolve_bram_program_build(rvy, requested, environment, hybrid)


@pytest.mark.parametrize(
    "board,app,options",
    (
        ("vcu118", "bootrom", ["--rvy", "--rvy-hybrid"]),
        ("vcu118", "bootrom", ["--rvy", "--rvy-hybrid", "--bram-program", "integer"]),
        ("x3", "hello_world", ["--rvy", "--rvy-hybrid"]),
    ),
)
def test_build_exports_the_hybrid_design_and_its_bram_program(
    board: str,
    app: str,
    options: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main() hands synthesis FROST_RVY and FROST_RVY_HYBRID, the program integer."""
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", board, "--stop-after", "synth", *options]
    )
    observed = []

    def compile_firmware(
        _root: Path, _output: Path, _clock: int, app_name: str = "hello_world"
    ) -> bool:
        environment = fpga_build.os.environ
        observed.append(
            (
                app_name,
                environment["FROST_PURECAP"],
                environment.get("FROST_RVY"),
                environment.get("FROST_RVY_HYBRID"),
            )
        )
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 1
    assert observed == [(app, "0", "1", "1")]


@pytest.mark.parametrize("options", (["--rvy", "--no-rvy-hybrid"], []))
def test_build_without_hybrid_exports_no_hybrid_define(
    options: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --rvy-hybrid nothing defines FROST_RVY_HYBRID."""
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", "vcu118", "--stop-after", "synth", *options]
    )
    observed = []

    def compile_firmware(*_args: Any, **_kwargs: Any) -> bool:
        observed.append(fpga_build.os.environ.get("FROST_RVY_HYBRID"))
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert observed == [None]


@pytest.mark.parametrize(
    "options,message",
    (
        (["--rvy-hybrid"], "--rvy-hybrid needs --rvy"),
        (
            ["--rvy", "--rvy-hybrid", "--bram-program", "purecap"],
            "does not match a Zyhybrid design",
        ),
    ),
)
@pytest.mark.parametrize("board", ("vcu118", "x3"))
def test_hybrid_build_refuses_wrong_combinations(
    board: str,
    options: list[str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--rvy-hybrid needs --rvy and takes the integer program."""
    monkeypatch.setattr(
        sys, "argv", ["build.py", board, "--stop-after", "synth", *options]
    )

    def compile_firmware(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("the BRAM program was compiled")

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit) as stopped:
        fpga_build.main()
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "board, options, design, vector, clock",
    (
        ("vcu118", [], ("1", "1"), "1", 125_000_000),
        ("vcu118", ["--no-vector"], ("1", "1"), "0", 100_000_000),
        ("vcu118", ["--no-rvy-hybrid"], ("1", None), "1", 125_000_000),
        ("vcu118", ["--no-rvy"], (None, None), "0", 200_000_000),
        ("vcu118", ["--no-rvy", "--vector"], (None, None), "1", 100_000_000),
        ("x3", [], ("1", "1"), "1", 322_265_625),
        ("x3", ["--no-rvy-hybrid"], ("1", None), "1", 322_265_625),
        ("x3", ["--cpu-clock-div", "1"], ("1", "1"), "1", 322_265_625),
        ("x3", ["--no-rvy"], (None, None), "1", 322_265_625),
    ),
)
def test_default_design(
    board: str,
    options: list[str],
    design: tuple[str | None, str | None],
    vector: str,
    clock: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default is RVY with Zyhybrid and vector; --no-rvy restores the rest."""
    default = sys.modules["vcu118_metadata"].DEFAULT_RVY
    monkeypatch.setattr(fpga_build, "DEFAULT_RVY", default)
    monkeypatch.setattr(fpga_build, "__file__", str(tmp_path / "build.py"))
    monkeypatch.setattr(
        sys, "argv", ["build.py", board, "--stop-after", "synth", *options]
    )
    observed: list[tuple[Any, ...]] = []

    def compile_firmware(_root: Path, _output: Path, hz: int, **_: Any) -> bool:
        environment = fpga_build.os.environ
        rvy = environment.get("FROST_RVY"), environment.get("FROST_RVY_HYBRID")
        observed.append((rvy, environment["FROST_VECTOR"], hz))
        if board == "x3":
            assert environment["FROST_CPU_CLK_DIV"] == "1"
        return False

    monkeypatch.setattr(fpga_build, "compile_hello_world", compile_firmware)
    with pytest.raises(SystemExit):
        fpga_build.main()
    assert observed == [(design, vector, clock)]


def test_x3_netlist_configuration_records_hybrid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Zyhybrid X3 checkpoint records rvy_hybrid and resumes only as Zyhybrid."""
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    for name, value in (
        ("FROST_PERF_COUNTERS", "0"),
        ("FROST_CPU_CLK_DIV", "1"),
        ("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),
        ("FROST_NORMAL_FETCH_LINES", "256"),
        ("FROST_RVY", "1"),
    ):
        monkeypatch.setenv(name, value)
    for hybrid in (False, True):
        if hybrid:
            monkeypatch.setenv("FROST_RVY_HYBRID", "1")
        else:
            monkeypatch.delenv("FROST_RVY_HYBRID", raising=False)
        for suffix in (".dcp", *fpga_build.STAGE_REPORTS):
            (source / f"post_synth{suffix}").write_bytes(b"stage output")
        fpga_build.copy_results_to_main_work(
            source, dest, "post_synth.dcp", "post_synth"
        )
        config = json.loads((dest / fpga_build.X3_NETLIST_CONFIG_NAME).read_text())
        assert config["rvy"] == 1
        assert ("rvy_hybrid" in config) == hybrid
        assert config.get("rvy_hybrid", 0) == int(hybrid)
        assert not fpga_build.is_reference_x3_netlist(dest)
        assert fpga_build.require_x3_netlist_configuration(
            dest, 1, 30, 256, rvy=True, rvy_hybrid=hybrid
        )
        assert not fpga_build.require_x3_netlist_configuration(
            dest, 1, 30, 256, rvy=True, rvy_hybrid=not hybrid
        )


def test_hybrid_bram_program_compile_takes_integer_code_with_rv64y_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make gets FROST_RVY=1, FROST_PURECAP=0 and FROST_RVY_HYBRID=1; no RVY LLVM."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=True)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_PURECAP", "0")
    monkeypatch.setenv("FROST_RVY", "1")
    monkeypatch.setenv("FROST_RVY_HYBRID", "1")
    calls = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs["env"]))
        for assignment in command[2:]:
            _name, value = assignment.split("=", maxsplit=1)
            if "/" in value:  # an output file, not a setting such as MEM_CONFIG
                Path(value).write_text("generated\n")
        return fpga_build.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    assert fpga_build.compile_hello_world(
        tmp_path, tmp_path / "work", 200_000_000, "bootrom"
    )
    ((_command, environment),) = calls
    assert environment["FROST_PURECAP"] == "0"
    assert environment["FROST_RVY"] == "1"
    assert environment["FROST_RVY_HYBRID"] == "1"
    assert "FROST_PURECAP_OBJCOPY" not in environment


@pytest.mark.parametrize("rvy,purecap", (("0", "0"), ("1", "1"), ("", "0")))
def test_hybrid_bram_program_of_another_design_is_refused(
    rvy: str,
    purecap: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FROST_RVY_HYBRID=1 goes only with FROST_RVY=1 and FROST_PURECAP=0."""
    (tmp_path / "sw/apps/bootrom").mkdir(parents=True)
    _write_generator(tmp_path, rvy_mode=True)
    monkeypatch.setenv("RISCV_PREFIX", "riscv-none-elf-")
    monkeypatch.setenv("FROST_RVY", rvy)
    monkeypatch.setenv("FROST_PURECAP", purecap)
    monkeypatch.setenv("FROST_RVY_HYBRID", "1")

    def fake_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("make ran for a mismatched hybrid design")

    monkeypatch.setattr(fpga_build.subprocess, "run", fake_run)
    assert not fpga_build.compile_hello_world(
        tmp_path, tmp_path / "work", 200_000_000, "bootrom"
    )
    assert "a Zyhybrid design takes the integer program" in capsys.readouterr().err


def test_hybrid_reaches_synthesis_as_a_define_of_one() -> None:
    """Synthesis defines FROST_RVY_HYBRID=1 for --rvy-hybrid, only with FROST_RVY."""
    step_tcl = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    assert "set rvy_hybrid [getenv_default FROST_RVY_HYBRID 0]" in step_tcl
    assert "lappend current_verilog_defines FROST_RVY_HYBRID=1" in step_tcl
    assert 'error "FROST_RVY_HYBRID=1 needs FROST_RVY=1"' in step_tcl
    assert "FROST_RVY_HYBRID=0" not in step_tcl
    assert step_tcl.index("set rvy [getenv_default FROST_RVY 0]") < step_tcl.index(
        "set rvy_hybrid [getenv_default FROST_RVY_HYBRID 0]"
    )
    package = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
    assert "`ifdef FROST_RVY_HYBRID\n  `define FROST_RVY_HYBRID_ON 1" in package
