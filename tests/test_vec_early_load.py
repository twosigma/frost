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

"""Verify the numeric build option for early retired vector loads."""

import os
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from test_run_cocotb import CocotbRunner, TEST_REGISTRY

SWITCH = "FROST_VEC_EARLY_LOAD"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def restore_environment() -> Iterator[None]:
    """Keep the settings of a registry entry from leaking into later tests."""
    with patch.dict(os.environ):
        yield


@pytest.mark.parametrize(
    "value", ["", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1"]
)
def test_bad_early_load_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Reject invalid settings before they can silently select a load order."""
    runner = CocotbRunner.for_test("vec_unit_memorder_v256")
    monkeypatch.setenv(SWITCH, value)
    with pytest.raises(ValueError, match=SWITCH):
        runner._verilator_extra_args_string()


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
def test_bad_early_load_arguments(
    monkeypatch: pytest.MonkeyPatch, argument: str
) -> None:
    """Audit raw Verilator definitions as well as the environment."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", argument)
    with pytest.raises(ValueError, match=SWITCH):
        CocotbRunner.for_test("vec_fp_vmu_v256")._verilator_extra_args_string()


def test_early_load_mode_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both settings compile the same selectors with distinct cache keys."""
    other = "FROST_VEC_FP_ROLLING"
    for name in (SWITCH, other, "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(name, raising=False)
    for key in (
        "vec_unit_memorder_v256",
        "vec_unit_offhead_v256",
        "vec_fp_vmu_v256",
        "vec_perf_bench_v256",
    ):
        assert key in TEST_REGISTRY
        assert (
            SWITCH not in CocotbRunner.for_test(key)._verilator_extra_args_string()
        ), key
        signatures = set()
        for value in ("0", "1"):
            monkeypatch.setenv(SWITCH, value)
            runner = CocotbRunner.for_test(key)
            assert (
                f"-D{SWITCH}={value}" in runner._verilator_extra_args_string().split()
            )
            signatures.add(runner._verilator_build_signature())
        assert len(signatures) == 2, key
        monkeypatch.delenv(SWITCH)
    # The options are independent of each other.
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(other, "0")
    arguments = CocotbRunner.for_test("vec_fp_vmu_v256")._verilator_extra_args_string()
    assert {f"-D{SWITCH}=1", f"-D{other}=0"} <= set(arguments.split())
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{SWITCH}=0")
    with pytest.raises(ValueError, match=SWITCH):
        CocotbRunner.for_test("vec_fp_vmu_v256")._verilator_extra_args_string()


def test_early_load_is_off_by_default() -> None:
    """The package and the FPGA build default to 0 and check the value."""
    package = (ROOT / "hw/rtl/cpu_and_mem/cpu/vector/vec_pkg.sv").read_text()
    block = re.search(rf"`ifdef {SWITCH}\n(.*?)`endif", package, re.S)
    assert block is not None
    default = block[1].split("`else\n")[1]
    assert default.strip() == "localparam bit EarlyLoad = 1'b0;"
    synthesis = (ROOT / "fpga/build/build_step.tcl").read_text()
    options = re.search(
        r"foreach \{name default\} \{([^}]*)\} \{\n(.*?)\n    \}\n", synthesis, re.S
    )
    assert options is not None
    words = options[1].split()
    assert dict(zip(words[::2], words[1::2]))[SWITCH] == "0"
    assert "if {$value ni {0 1}} {error" in options[2]
