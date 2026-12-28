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

"""Verify the numeric option that turns a vector memory context around faster."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from test_run_cocotb import CocotbRunner, TEST_REGISTRY

ROOT = Path(__file__).resolve().parents[1]
VECTOR = ROOT / "hw/rtl/cpu_and_mem/cpu/vector"
SWITCH = "FROST_VEC_FAST_TURN"
PAIR = "FROST_DOT_FP_PAIR"
BAD_VALUES = ("", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1")


@pytest.fixture(autouse=True)
def restore_environment() -> Iterator[None]:
    """Keep the settings of a registry entry from leaking into later tests."""
    with patch.dict(os.environ):
        yield


@pytest.fixture(autouse=True)
def no_ambient_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without either option in the environment."""
    for name in (SWITCH, PAIR, "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(name, raising=False)


def defines(key: str) -> list[str]:
    """Return the Verilator definitions of the two options for one run."""
    arguments = CocotbRunner.for_test(key)._verilator_extra_args_string().split()
    return [arg for arg in arguments if arg.startswith((f"-D{SWITCH}", f"-D{PAIR}"))]


@pytest.mark.parametrize("value", BAD_VALUES)
def test_bad_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Reject every setting other than one digit, 0 or 1."""
    monkeypatch.setenv(SWITCH, value)
    with pytest.raises(ValueError, match=SWITCH):
        defines("vec_unit_memorder_v256")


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
        defines("vec_unit_memorder_v256")


def test_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Either value reaches the package and gives the run its own build."""
    for key in ("vec_unit_memorder_v256", "vec_perf_bench_v128"):
        assert defines(key) == []
        signatures = {CocotbRunner.for_test(key)._verilator_build_signature()}
        for value in ("0", "1"):
            monkeypatch.setenv(SWITCH, value)
            assert defines(key) == [f"-D{SWITCH}={value}"]
            signatures.add(CocotbRunner.for_test(key)._verilator_build_signature())
        assert len(signatures) == 3
        monkeypatch.delenv(SWITCH)


def test_both_vector_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """The option and the shared FP ports are set and checked independently."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(PAIR, "0")
    assert sorted(defines("vec_unit_memorder_v256")) == [f"-D{PAIR}=0", f"-D{SWITCH}=1"]
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{SWITCH}=0")
    with pytest.raises(ValueError, match=SWITCH):
        defines("vec_unit_memorder_v256")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{PAIR}=1")
    with pytest.raises(ValueError, match=PAIR):
        defines("vec_unit_memorder_v256")


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_unit_bench(vlen: int) -> None:
    """The option-on bench differs from the ordinary one only in the parameter."""
    ordinary = TEST_REGISTRY[f"vec_vmu_v{vlen}"]
    option = TEST_REGISTRY[f"vec_vmu_fast_turn_v{vlen}"]
    assert option.python_test_module == ordinary.python_test_module
    assert option.hdl_toplevel_module == ordinary.hdl_toplevel_module
    assert option.verilator_extra_args == (
        *ordinary.verilator_extra_args,
        "-GFAST_TURN=1",
    )
    assert ordinary.include_in_pytest and not option.include_in_pytest


def test_parameter_path() -> None:
    """The package defaults to 1 and reaches the memory unit via vec_unit."""
    package = (VECTOR / "vec_pkg.sv").read_text()
    unit = (VECTOR / "vec_unit.sv").read_text()
    memory = (VECTOR / "vec_vmu.sv").read_text()
    option = package[package.index(f"`ifdef {SWITCH}\n") :]
    default = option[option.index("`else\n") : option.index("`endif\n")]
    assert default.split("\n")[1] == "  localparam bit FastTurn = 1'b1;"
    assert re.search(r"parameter +bit +FAST_TURN += vec_pkg::FastTurn,", unit)
    assert re.search(r"parameter +bit +FAST_TURN += 1'b0,", memory)
    # The out-of-context variants find this instance by its last parameter.
    parameters = unit[unit.index("  vec_vmu #(") : unit.index("  ) u_vmu (")]
    names = re.findall(r"^ +\.(\w+) *\(", parameters, re.M)
    assert "FAST_TURN" in names[:-1] and names[-1] == "PREDECODED_MASK"


@pytest.mark.skipif(shutil.which("verilator") is None, reason="requires Verilator")
@pytest.mark.parametrize(
    "module, earlier",
    [("vec_vmu", "256, 1, 1, 0, 1"), ("vec_unit", "256, 1, 1, 0, 0")],
)
def test_positional_overrides(tmp_path: Path, module: str, earlier: str) -> None:
    """New parameters follow the older ones, so positional overrides keep meaning."""
    names = ("EARLY_LOAD", "STRIDE_SPAN", "FAST_TURN")
    probe = tmp_path / "positional_probe.sv"
    # One instance per parameter: earlier values, then a one-hot mask over names.
    probe.write_text(
        "module positional_probe;\n"
        + "".join(
            f"  {module} #({earlier}, "
            f"{', '.join('0' * i + '1' + '0' * (len(names) - 1 - i))}) u_{name} ();\n"
            for i, name in enumerate(names)
        )
        + "endmodule\n"
    )
    result = subprocess.run(
        [
            "verilator",
            "--json-only",
            "-Wno-fatal",
            "--top-module",
            "positional_probe",
            "--Mdir",
            str(tmp_path),
            "-f",
            str(ROOT / "hw/rtl/cpu_top/cpu_top.f"),
            str(probe),
        ],
        cwd=tmp_path,
        env={**os.environ, "ROOT": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    tree = json.loads((tmp_path / "Vpositional_probe.tree.json").read_text())
    modules = {node["addr"]: node for node in tree["modulesp"]}
    (top,) = (m for m in modules.values() if m["origName"] == "positional_probe")
    cells = [node for node in top["stmtsp"] if node["type"] == "CELL"]
    assert [cell["name"] for cell in cells] == [f"u_{name}" for name in names]
    for name, cell in zip(names, cells):
        values = {
            node["name"]: node["valuep"][0]["name"]
            for node in modules[cell["modp"]]["stmtsp"]
            if node["type"] == "VAR" and node["varType"] == "GPARAM"
        }
        assert {key: values[key] for key in names} == {
            key: f"1'h{int(key == name)}" for key in names
        }


# The options that share the FPGA build's numeric-option loop. Each takes 0 or 1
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
    """The FPGA build defaults to fast turnaround and checks explicit values."""
    script = (ROOT / "fpga/build/build_step.tcl").read_text()
    loops = re.findall(
        r"(?ms)^    foreach \{name default\} \{FROST_ZFBFMIN .*?^    \}$", script
    )
    assert len(loops) == 1
    words = loops[0].split("{name default} {")[1].split("}")[0].split()
    defaults = dict(zip(words[::2], words[1::2]))
    assert set(LOOP_SWITCHES) <= defaults.keys()
    assert defaults[SWITCH] == "1", "The FPGA must enable fast turnaround by default"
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
