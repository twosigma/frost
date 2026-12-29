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

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import re

import pytest

import run_vec_fp_v512 as fp512
import sby_config
import slang_frontend as slang
import test_vec_fp_options_mutations as planted
from test_run_cocotb import CocotbRunner, TEST_REGISTRY

SWITCH = "FROST_VEC_FP_ROLLING"
PAIR = "FROST_DOT_FP_PAIR"
DOTS_OFF = "FROST_VECTOR_DOT4=0"
BF16 = "FROST_VECTOR_ZVFBFMIN=1"
BF16_OFF = ("FROST_VECTOR_ZVFBFMIN=0", "FROST_VECTOR_ZVFBFWMA=0")
BF16_ROLLING = "FROST_VECTOR_BF16_ROLLING"


@contextmanager
def _runner(key: str) -> Iterator[CocotbRunner]:
    """Inspect options without leaving a registry width set for the next test."""
    runner = CocotbRunner.for_test(key)
    try:
        yield runner
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    "value", ["", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1"]
)
@pytest.mark.parametrize("switch", [SWITCH, PAIR])
def test_bad_rolling_values(
    monkeypatch: pytest.MonkeyPatch, switch: str, value: str
) -> None:
    """Reject invalid settings before they can silently select a schedule."""
    with _runner("vec_fp_random") as runner:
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
        with _runner("vec_fp_vmu_v256") as runner:
            runner._verilator_extra_args_string()


def test_rolling_mode_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both schedules must compile the same selectors with distinct cache keys."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("FROST_TEST_VLEN", raising=False)
    for key in (
        "vec_fp_random",
        "vec_fp_roll_stall",
        "vec_fp_refill_identity",
        "vec_fp_roll_unit",
        "vec_fp_random_v512",
        "vec_fp_roll_stall_v512",
        "vec_fp_refill_identity_v512",
        "vec_fp_roll_unit_v512",
    ):
        assert "--assert" in TEST_REGISTRY[key].verilator_extra_args
        with _runner(key) as runner:
            assert SWITCH not in runner._verilator_extra_args_string()
        signatures = set()
        for value in ("0", "1"):
            monkeypatch.setenv(SWITCH, value)
            with _runner(key) as runner:
                assert (
                    f"-D{SWITCH}={value}"
                    in runner._verilator_extra_args_string().split()
                )
                signatures.add(runner._verilator_build_signature())
        assert len(signatures) == 2
        monkeypatch.delenv(SWITCH)
        assert "FROST_TEST_VLEN" not in os.environ
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{SWITCH}=0")
    with pytest.raises(ValueError, match=SWITCH):
        with _runner("vec_fp_exec_v256") as runner:
            runner._verilator_extra_args_string()


def test_pair_mode_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both options reach Verilator together, each with its own value."""
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    signatures = set()
    for rolling in ("0", "1"):
        for pair in ("0", "1"):
            monkeypatch.setenv(SWITCH, rolling)
            monkeypatch.setenv(PAIR, pair)
            with _runner("vec_unit_offhead_v256") as runner:
                arguments = runner._verilator_extra_args_string().split()
                assert arguments.count(f"-D{SWITCH}={rolling}") == 1
                assert arguments.count(f"-D{PAIR}={pair}") == 1
                signatures.add(runner._verilator_build_signature())
    assert len(signatures) == 4
    monkeypatch.setenv(PAIR, "1")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"+define+{PAIR}=0")
    with pytest.raises(ValueError, match=PAIR):
        with _runner("vec_unit_offhead_v256") as runner:
            runner._verilator_extra_args_string()
    for key, value in (("vec_dot_fp_pair", 1), ("vec_dot_fp_serial", 0)):
        for suffix in ("", "_v512"):
            fixed = TEST_REGISTRY[key + suffix].verilator_extra_args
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


@pytest.mark.parametrize("vector,vlen", [(0, 256), (0, 512), (1, 128)])
def test_options_without_hardware(vector: int, vlen: int) -> None:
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


def test_fp_options_at_512() -> None:
    """Elaborate the default and each explicit setting at VLEN 512."""
    assert core_errors(1, 512, ()) == []
    assert core_errors(1, 512, (f"{SWITCH}=1", DOTS_OFF)) == []
    assert core_errors(1, 512, (f"{SWITCH}=0",)) == []
    assert core_errors(1, 512, (f"{PAIR}=1",)) == []
    (error,) = core_errors(1, 512, (f"{PAIR}=1", DOTS_OFF))
    assert error.startswith(f"{PAIR}=1 requires packed dots")
    assert core_errors(1, 512, (f"{BF16_ROLLING}=1",)) == []
    (error,) = core_errors(1, 512, (*BF16_OFF, f"{BF16_ROLLING}=1"))
    assert error.startswith("Invalid BF16 switches")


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


@pytest.mark.parametrize("target", fp512.TARGETS)
def test_v512_proof_width(target: str, tmp_path: Path) -> None:
    """Check every selected top in the staged proof, including mixed task files."""
    assert fp512.tasks(target)
    path = fp512.stage(target, tmp_path)
    if target == "bf16_owners_v256":
        cpu = sby_config.source(path).task("bf16_ports_bmc")
        assert cpu.options["depth"] == "256"
    if target == "vec_fp_exclusive":
        script = path.read_text()
        assert "select -assert-count 7 t:$check r:FLAVOR=cover %i" in script
        assert "select -assert-count 16 t:$check r:FLAVOR=assert %i" in script
    if target == "vec_fp_roll_csr":
        script = path.read_text()
        assert "select -assert-count 16 t:$check r:FLAVOR=assert %i" in script
        assert "rolling: select -assert-count 9 t:$check r:FLAVOR=cover %i" in script
        assert "original: select -assert-count 8 t:$check r:FLAVOR=cover %i" in script
    if target.startswith("vec_fp_roll"):
        source = sby_config.source(fp512.ROOT / f"formal/{target}.sby")
        replay = sby_config.source(path)
        for task in fp512.tasks(target):
            before, after = source.task(task), replay.task(task)
            assert int(after.options["depth"]) >= int(before.options["depth"])
            assert after.options["mode"] == before.options["mode"]
            word_bmc = after.options["mode"] == "bmc" and target != "vec_fp_roll_csr"
            word_cover = after.options["mode"] == "cover" and target in (
                "vec_fp_roll",
                "vec_fp_roll_lanes4",
            )
            if task.endswith("zero_bmc") or (word_bmc and target == "vec_fp_roll_sum"):
                assert after.engines == before.engines
                assert after.engines == [["btor", "btormc", "--checkall"]]
                assert after.options["vcd_sim"] == "on"
            elif word_bmc or word_cover:
                assert after.engines == [["btor", "btormc"]]
                assert after.options["vcd_sim"] == "on"
            else:
                assert after.engines == before.engines
            if target == "vec_fp_roll_unit":
                zeros = [
                    args
                    for args in after.commands(path.parent)
                    if args[0] == "connect" and "u.u_engine.rf_rdata" in args
                ]
                if after.options["mode"] == "cover" or task.endswith("zero_bmc"):
                    assert len(zeros) == 1 and zeros[0][-1] == "2560'b0"
                else:
                    assert not zeros
    if target == "vec_fp_pair":
        fp512.stage(target, tmp_path / "panel", two_rows=True)


def test_v512_hosted_limits(tmp_path: Path) -> None:
    """Give every hosted 512-bit task its own solver limit."""
    for number, (case, seconds) in enumerate(fp512.HOSTED.items()):
        target, name = case.split("-")
        directory = tmp_path / str(number)
        directory.mkdir()
        path = fp512.stage(target, directory, seconds)
        task = sby_config.source(path).task(name)
        assert int(task.options["timeout"]) == seconds, case
        alt_dir = directory / "alt"
        alt_dir.mkdir()
        alt_path = fp512.stage(target, alt_dir, seconds + 1)
        alt_task = sby_config.source(alt_path).task(name)
        assert int(alt_task.options["timeout"]) == seconds + 1, case


def test_v512_idle_replay() -> None:
    """Replay the default pair once and preserve the width-specific tasks."""
    assert fp512.tasks("vec_int_idle") == ["prove", "cover"]


@pytest.mark.parametrize("bug", planted.MUTATIONS_512)
def test_v512_mutation_script(tmp_path: Path, bug: str) -> None:
    """Require a 512-bit bounded check with the requested timeout."""
    path = planted.stage_mutation(tmp_path, bug, 512, 420)
    task = sby_config.source(path).task("prove")
    assert task.options["mode"] == "bmc"
    assert int(task.options["depth"]) == planted.MUTATIONS_512[bug].depth
    assert task.options["timeout"] == "420"
    (read,) = [cmd for cmd in task.commands(path.parent) if cmd[0] == "read_slang"]
    assert "-GVLEN=512" in read
    assert "-GVLEN=256" not in read
