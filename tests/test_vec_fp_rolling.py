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

"""Verify the numeric vector FP options and coverage of the registered FP caller."""

import re

import pytest

import slang_frontend as slang
from test_run_cocotb import CocotbRunner, TEST_REGISTRY

SWITCH = "FROST_VEC_FP_ROLLING"
PAIR = "FROST_DOT_FP_PAIR"
DOTS_OFF = "FROST_VECTOR_DOT4=0"
BF16 = "FROST_VECTOR_ZVFBFMIN=1"
BF16_OFF = ("FROST_VECTOR_ZVFBFMIN=0", "FROST_VECTOR_ZVFBFWMA=0")
BF16_ROLLING = "FROST_VECTOR_BF16_ROLLING"


@pytest.mark.parametrize(
    "value", ["", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1"]
)
@pytest.mark.parametrize("switch", [SWITCH, PAIR])
def test_bad_rolling_values(
    monkeypatch: pytest.MonkeyPatch, switch: str, value: str
) -> None:
    """Reject invalid settings before they can silently select a schedule."""
    runner = CocotbRunner.for_test("vec_fp_random")
    monkeypatch.setenv(switch, value)
    with pytest.raises(ValueError, match=switch):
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
def test_bad_rolling_arguments(monkeypatch: pytest.MonkeyPatch, argument: str) -> None:
    """Audit raw Verilator definitions as well as the environment."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", argument)
    with pytest.raises(ValueError, match=SWITCH):
        CocotbRunner.for_test("vec_fp_vmu_v256")._verilator_extra_args_string()


def test_rolling_mode_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both schedules must compile the same selectors with distinct cache keys."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    for key in (
        "vec_fp_random",
        "vec_fp_roll_stall",
        "vec_fp_refill_identity",
        "vec_fp_roll_unit",
    ):
        assert "--assert" in TEST_REGISTRY[key].verilator_extra_args
        runner = CocotbRunner.for_test(key)
        assert SWITCH not in runner._verilator_extra_args_string()
        signatures = set()
        for value in ("0", "1"):
            monkeypatch.setenv(SWITCH, value)
            runner = CocotbRunner.for_test(key)
            assert (
                f"-D{SWITCH}={value}" in runner._verilator_extra_args_string().split()
            )
            signatures.add(runner._verilator_build_signature())
        assert len(signatures) == 2
        monkeypatch.delenv(SWITCH)
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{SWITCH}=0")
    with pytest.raises(ValueError, match=SWITCH):
        CocotbRunner.for_test("vec_fp_exec_v256")._verilator_extra_args_string()


def test_pair_mode_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both options reach Verilator together, each with its own value."""
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    signatures = set()
    for rolling in ("0", "1"):
        for pair in ("0", "1"):
            monkeypatch.setenv(SWITCH, rolling)
            monkeypatch.setenv(PAIR, pair)
            runner = CocotbRunner.for_test("vec_unit_offhead_v256")
            arguments = runner._verilator_extra_args_string().split()
            assert arguments.count(f"-D{SWITCH}={rolling}") == 1
            assert arguments.count(f"-D{PAIR}={pair}") == 1
            signatures.add(runner._verilator_build_signature())
    assert len(signatures) == 4
    monkeypatch.setenv(PAIR, "1")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{PAIR}=0")
    with pytest.raises(ValueError, match=PAIR):
        CocotbRunner.for_test("vec_unit_offhead_v256")._verilator_extra_args_string()
    for key, value in (("vec_dot_fp_pair", 1), ("vec_dot_fp_serial", 0)):
        fixed = TEST_REGISTRY[key].verilator_extra_args
        assert "--assert" in fixed and f"-GDOT_FP_PAIR={value}" in fixed


def core_errors(vector: int, vlen: int, defines: tuple[str, ...]) -> list[str]:
    """Elaborate the out-of-order core and list the messages that stop it."""
    entries = slang.expand_filelist(slang.ROOT / "hw/rtl/cpu_top/cpu_top.f")
    options = [x for x in entries if x.startswith("-I")]
    options += ["-DSYNTHESIS", *(f"-D{x}" for x in defines)]
    unit = slang.ReadUnit(
        tuple(options), tuple(x for x in entries if not x.startswith("-I"))
    )
    parameters = (("VECTOR", str(vector)), ("VLEN", str(vlen)))
    result = slang.run_case(
        slang.SlangCase("options/cpu_ooo", "cpu_ooo", (unit,), parameters)
    )
    messages = re.findall(r"\$fatal encountered: (.*)", result["output"])
    # The front end adds one summary line to the errors it has reported.
    assert len(result["errors"]) == len(messages) + bool(messages), result["errors"]
    assert bool(result["returncode"]) == bool(messages), result["output"]
    return sorted(messages)


@pytest.mark.parametrize("vector,vlen", [(0, 256), (1, 128), (1, 512)])
def test_options_need_vlen_256(vector: int, vlen: int) -> None:
    """Auto-gate defaults on other cores, while rejecting explicit overrides."""
    assert core_errors(vector, vlen, ()) == []
    if vector:
        assert core_errors(vector, vlen, (BF16,)) == []
    assert core_errors(vector, vlen, (f"{SWITCH}=0", f"{PAIR}=0")) == []
    for name in (SWITCH, PAIR, BF16_ROLLING):
        errors = core_errors(vector, vlen, (f"{name}=1",))
        own = [x for x in errors if x.startswith(f"{name}=1 requires")]
        assert len(own) == 1, errors
        assert len(errors) == 1, errors


def test_option_prerequisites() -> None:
    """At VLEN 256, auto-gate defaults and reject explicit missing prerequisites."""
    assert core_errors(1, 256, ()) == []
    assert core_errors(1, 256, (DOTS_OFF,)) == []
    assert core_errors(1, 256, (BF16,)) == []
    assert core_errors(1, 256, (BF16, f"{BF16_ROLLING}=0")) == []
    both = (f"{SWITCH}=1", f"{PAIR}=1")
    assert core_errors(1, 256, (f"{BF16_ROLLING}=1",)) == []
    assert core_errors(1, 256, (*both, BF16, f"{BF16_ROLLING}=1")) == []
    assert core_errors(1, 256, (f"{SWITCH}=1", DOTS_OFF)) == []
    (error,) = core_errors(1, 256, (*both, DOTS_OFF))
    assert error.startswith(f"{PAIR}=1 requires packed dots")
    (error,) = core_errors(1, 256, (*BF16_OFF, f"{BF16_ROLLING}=1"))
    assert error.startswith("Invalid BF16 switches")
