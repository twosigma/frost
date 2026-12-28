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

"""Verify the numeric option that gives vector FP sums their own unit."""

import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from test_run_cocotb import CocotbRunner, TEST_REGISTRY

ROOT = Path(__file__).resolve().parents[1]
VECTOR = ROOT / "hw/rtl/cpu_and_mem/cpu/vector"
SWITCH = "FROST_VEC_SUM_UNIT"
PAIR = "FROST_DOT_FP_PAIR"
ROLLING = "FROST_VEC_FP_ROLLING"
OPTIONS = (SWITCH, PAIR, ROLLING)
BAD_VALUES = ("", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1")


@pytest.fixture(autouse=True)
def no_ambient_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without a vector FP option in the environment."""
    for name in (*OPTIONS, "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(name, raising=False)


@contextmanager
def bench_runner(key: str) -> Iterator[CocotbRunner]:
    """Give a bench's runner, then undo the environment settings it applied."""
    runner = CocotbRunner.for_test(key)
    try:
        yield runner
    finally:
        runner.restore_environment()


def defines(key: str) -> list[str]:
    """Return the Verilator definitions of the vector FP options for one run."""
    with bench_runner(key) as runner:
        arguments = runner._verilator_extra_args_string().split()
    return sorted(
        arg for arg in arguments if arg.startswith(tuple(f"-D{n}" for n in OPTIONS))
    )


def signature(key: str) -> str:
    """Return the signature that tells whether one run can reuse a build."""
    with bench_runner(key) as runner:
        return runner._verilator_build_signature()


@pytest.mark.parametrize("value", BAD_VALUES)
def test_bad_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Reject every setting other than one digit, 0 or 1."""
    monkeypatch.setenv(SWITCH, value)
    with pytest.raises(ValueError, match=SWITCH):
        defines("vec_fp_vmu_v256")


@pytest.mark.parametrize(
    "argument",
    [
        f"-D{SWITCH}",
        f"-D{SWITCH}=",
        f"+define+{SWITCH}",
        f"+define+X+{SWITCH}=z",
        f"-D{SWITCH}=1 -D{SWITCH}=0",
        f"-D{SWITCH}=1 +define+{SWITCH}=0",
    ],
)
def test_bad_arguments(monkeypatch: pytest.MonkeyPatch, argument: str) -> None:
    """Audit raw Verilator definitions as well as the environment."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", argument)
    with pytest.raises(ValueError, match=SWITCH):
        defines("vec_fp_vmu_v256")


def test_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Either value reaches the package and gives the run its own build."""
    for key in ("vec_fp_vmu_v256", "vec_fp_exec_reg_v256", "vec_perf_bench_v128"):
        assert defines(key) == []
        signatures = {signature(key)}
        for value in ("0", "1"):
            monkeypatch.setenv(SWITCH, value)
            assert defines(key) == [f"-D{SWITCH}={value}"]
            signatures.add(signature(key))
        assert len(signatures) == 3
        monkeypatch.delenv(SWITCH)


def test_independent_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vector FP options are set and checked independently of each other."""
    monkeypatch.setenv(SWITCH, "1")
    for name in (PAIR, ROLLING):
        monkeypatch.setenv(name, "0")
        assert defines("vec_fp_vmu_v256") == sorted([f"-D{SWITCH}=1", f"-D{name}=0"])
        monkeypatch.delenv(name)
    monkeypatch.setenv(PAIR, "1")
    for name in (SWITCH, PAIR):
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{name}=0")
        with pytest.raises(ValueError, match=name):
            defines("vec_fp_vmu_v256")


# Each bench with the option on, the ordinary bench it repeats and the argument
# that turns the option on.
OPTION_BENCHES = [
    *(
        (f"vec_fp_{bench}_sum_v{vlen}", f"vec_fp_{bench}_{base}v{vlen}", argument)
        for bench, base, argument in (
            ("exec", "reg_", "-GSUM_UNIT=1"),
            ("overlap", "reg_", "-GSUM_UNIT=1"),
            ("vmu", "", f"-D{SWITCH}=1"),
        )
        for vlen in (128, 256, 512)
    ),
    ("vec_dot_fp_pair_sum", "vec_dot_fp_pair", f"-D{SWITCH}=1"),
    ("vec_dot_fp_pair_sum_v512", "vec_dot_fp_pair_v512", f"-D{SWITCH}=1"),
]


@pytest.mark.parametrize(("option_key", "ordinary_key", "argument"), OPTION_BENCHES)
def test_unit_bench(
    monkeypatch: pytest.MonkeyPatch, option_key: str, ordinary_key: str, argument: str
) -> None:
    """A bench with the option on differs from the ordinary one only in it."""
    option, ordinary = TEST_REGISTRY[option_key], TEST_REGISTRY[ordinary_key]
    assert option.python_test_module == ordinary.python_test_module
    assert option.hdl_toplevel_module == ordinary.hdl_toplevel_module
    assert option.extra_env == ordinary.extra_env
    assert option.verilator_extra_args == (*ordinary.verilator_extra_args, argument)
    assert not option.include_in_pytest
    # A bench that sets the package option rejects the other value.
    if argument.startswith("-D"):
        assert defines(option_key) == sorted([*defines(ordinary_key), argument])
        monkeypatch.setenv(SWITCH, "0")
        with pytest.raises(ValueError, match=SWITCH):
            defines(option_key)


def test_unit_benches_are_complete() -> None:
    """Every bench that turns the option on is compared with its ordinary one."""
    turned_on = {
        key
        for key, config in TEST_REGISTRY.items()
        if {"-GSUM_UNIT=1", f"-D{SWITCH}=1"} & set(config.verilator_extra_args)
    }
    assert turned_on == {key for key, _, _ in OPTION_BENCHES}


def parameters(module: str) -> list[tuple[str, str]]:
    """Return the names and defaults of a vector module's parameters in order."""
    text = re.sub(r"//.*", "", (VECTOR / f"{module}.sv").read_text())
    header = text[text.index(f"module {module} #(") : text.index("\n) (\n")]
    return re.findall(r"parameter\s+[\w\s]*?\b(\w+)\s*=\s*([^,\n]+)", header)


def test_parameter_path() -> None:
    """The option is on by default and reaches the executor from the package."""
    package = (VECTOR / "vec_pkg.sv").read_text()
    option = package[package.index(f"`ifdef {SWITCH}\n") :]
    default = option[option.index("`else\n") : option.index("`endif\n")]
    assert default == "`else\n  localparam bit FpSumUnit = 1'b1;\n"
    # Both parameters come last, so positional overrides keep their meaning.
    assert parameters("vec_fp_exec")[-1] == ("SUM_UNIT", "vec_pkg::FpSumUnit")
    assert parameters("vec_fp_contexts")[-1] == ("SOURCE_RELEASE", "1'b0")
    # The engine leaves the choice to the package, as vec_unit's decode does.
    assert "SUM_UNIT" not in (VECTOR / "vec_engine.sv").read_text()
    assert "vec_pkg::FpSumUnit &&" in (VECTOR / "vec_unit.sv").read_text()


# Options that share the FPGA build's numeric-option loop. Each takes 0 or 1
# from the environment, or its default, and a fileset definition must agree.
LOOP_SWITCHES = (SWITCH, PAIR, "FROST_ZFBFMIN")


def loop_cases(name: str, default: str) -> list[tuple[str | None, str, str]]:
    """Return (environment value or None, fileset definitions, expected result)."""
    other = "0" if default == "1" else "1"
    conflict = f"error: Conflicting or invalid {name} definition"
    cases: list[tuple[str | None, str, str]] = [
        # Without the environment variable the default is defined, and a
        # fileset definition must agree with it.
        (None, "", f"{name}={default}"),
        (None, f"{name}={default}", f"{name}={default}"),
        (
            None,
            f"{name}={default} {name}={default}",
            f"{name}={default} {name}={default}",
        ),
        (None, f"{name}={other}", conflict),
        (None, name, conflict),
        (None, f"{name}=", conflict),
        (None, f"{name}=2", conflict),
        (None, f"{name}=01", conflict),
        (None, f"{name}={default} {name}={other}", conflict),
        # Other definitions, also with a longer name, pass through.
        (None, f"OTHER {name}X=2", f"OTHER {name}X=2 {name}={default}"),
        (other, "OTHER", f"OTHER {name}={other}"),
        # With the environment variable both sources must agree.
        ("0", "", f"{name}=0"),
        ("1", "", f"{name}=1"),
        (other, f"{name}={other}", f"{name}={other}"),
        (other, f"{name}={default}", conflict),
        (default, f"{name}={other}", conflict),
        (other, name, conflict),
        (other, f"{name}={other} {name}={default}", conflict),
    ]
    cases += [(value, "", f"error: {name} must be 0 or 1") for value in BAD_VALUES]
    return cases


@pytest.mark.parametrize("name", LOOP_SWITCHES)
def test_fpga_build_option(tmp_path: Path, name: str) -> None:
    """The FPGA build defines the chosen value and stops on any other."""
    script = (ROOT / "fpga/build/build_step.tcl").read_text()
    loops = re.findall(
        r"(?ms)^    foreach \{name default\} \{FROST_ZFBFMIN .*?^    \}$", script
    )
    assert len(loops) == 1
    words = loops[0].split("{name default} {")[1].split("}")[0].split()
    defaults = dict(zip(words[::2], words[1::2]))
    assert set(LOOP_SWITCHES) <= defaults.keys()
    cases = loop_cases(name, defaults[name])
    harness = tmp_path / "options.tcl"
    harness.write_text(
        f"proc apply_options {{current_verilog_defines}} {{\n    set matrix_supported 1\n{loops[0]}\n"
        "    return $current_verilog_defines\n}\n"
        "foreach name [array names env FROST_*] {unset env($name)}\n"
        + "".join(
            (
                f"unset -nocomplain env({name})\n"
                if value is None
                else f"set env({name}) {{{value}}}\n"
            )
            + f'if {{[catch {{apply_options {{{present}}}}} got]}} {{puts "error: $got"}} '
            "else {puts $got}\n"
            for value, present, _ in cases
        )
    )
    result = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, check=True, timeout=10
    )
    lines = result.stdout.split("\n")
    assert lines.pop() == ""
    others = [f"{key}={value}" for key, value in defaults.items() if key != name]
    for index, line in enumerate(lines):
        if not line.startswith("error: "):
            # Every other switch is defined once, with its default.
            definitions = line.split()
            for definition in others:
                assert definitions.count(definition) == 1, line
                definitions.remove(definition)
            lines[index] = " ".join(definitions)
    assert lines == [want for _, _, want in cases]
