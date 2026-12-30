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

"""Guard the scope, baseline and observations of the INT station proof."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
import sby_config
from rs_int_equiv_check import check_config, check_model

ROOT = Path(__file__).resolve().parents[1]


def test_rs_int_reference_is_frozen() -> None:
    """The reference is the unmodified station at the implementation's parent."""
    data = (
        ROOT / "formal/rs_int_reference/reservation_station.reference.sv"
    ).read_bytes()
    digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    assert digest == "4e000551acbc6d848589558b4f70b239dbd9639c"


def test_rs_int_equiv_compares_every_output() -> None:
    """Adding an RS output requires extending the same-cycle comparison."""
    rtl = (
        ROOT
        / "hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv"
    ).read_text()
    header = rtl.split("\n);", 1)[0]
    header = re.sub(r"//[^\n]*", "", header)
    # The frozen reference is the option-off station. Every output
    # present in that build still needs its original paired assertion.
    common = re.sub(r"`ifdef FROST_RVY\b.*?`endif", "", header, flags=re.S)
    outputs = set(re.findall(r"\bo_\w+", common))
    harness = (ROOT / "formal/rs_int_equiv_harness.sv").read_text()
    compared = set(re.findall(r"p_(o_\w+)\s*:\s*assert \(g_\1 == c_\1\)", harness))
    assert outputs == compared

    # Each additional output is checked against the same-cycle packet
    # on its own station. Check that both proof profiles enable the
    # comparison, including the one with hybrid register semantics.
    extra = set(re.findall(r"\bo_\w+", header)) - outputs
    checked = set()
    for target in ("rvy_rs_shift", "rvy_mem_bounds"):
        define = target.upper() + "_PROOF"
        block = rtl.split("`ifdef " + define, 1)[1].split("`endif", 1)[0]
        assertions = re.findall(
            r"p_(o_\w+)\s*:\s*assert\s*\(\1\s*==\s*(.*?)\);", block, re.S
        )
        assert len(assertions) == 1
        name, expected = assertions[0]
        assert "o_issue." in expected and name not in expected
        checked.add(name)
        proof = sby_config.source(ROOT / f"formal/{target}.sby")
        for task in ("prove", "hybrid_prove"):
            commands = proof.task(task).commands(ROOT / "formal")
            (read,) = [cmd for cmd in commands if cmd[0] == "read_slang"]
            assert "reservation_station.sv" in read
            assert "-D" + define in read and "-DFROST_RVY=1" in read
            assert ("-DFROST_RVY_HYBRID=1" in read) == (task == "hybrid_prove")
    assert extra == checked


def test_rs_int_equiv_configuration_and_commands() -> None:
    """Both compiled copies use the shipping station's size and enabled paths."""
    source = sby_config.source(ROOT / "formal/rs_int_equiv.sby")
    expected = {
        "DEPTH": "16",
        "ISSUE2_WINDOW": "8",
        "ISSUE_CDB_TAG_BANKS": "4",
        "B2B_LANE_EXPORTS": "2",
        "B2B_WAKEUP": "1",
        "DUAL_ISSUE": "1",
        "SPECULATIVE_DATA_WRITES": "1",
        "BROADCAST_FREE_SOURCE_VALUES": "1",
        "TRACK_INT_WRITEBACK_HINT": "1",
        "TAG_INDEXED_BRANCH_PAYLOAD": "1",
        "PREPARE_ISSUE_CONTROLS": "1",
        "ALLOC_INDEXED_REPAIR": "1",
        "ISSUE_REPAIR_BYPASS": "0",
        "DISPATCH_REPAIR_BYPASS": "0",
        "HAS_SRC3": "0",
        "ISSUE_CDB_TAG_SHADOW": "1",
        "ISSUE_CDB_META_ANCHORS": "1",
        "CAPTURE_PRIMARY_EFFECTIVE_OPERANDS": "1",
        "BRANCH_PREDICATE_TAG_ANCHOR": "1",
        "TRUST_DISPATCH_VALID": "1",
    }
    for task in ("prove", "cover"):
        config = source.task(task)
        parsed = config.parsed(ROOT / "formal")
        assert parsed
        lines = [
            line for line in config.commands(ROOT / "formal") if line[0] == "chparam"
        ]
        assert len(lines) == 2
        for line in lines:
            params = {
                line[i + 1]: line[i + 2]
                for i, word in enumerate(line)
                if word == "-set"
            }
            assert all(params.get(k) == v for k, v in expected.items())


@pytest.mark.parametrize(
    ("task", "measured_s", "allowance_s"),
    [("prove", 559, 1800), ("cover", 403.127, 1020)],
)
def test_rs_int_equiv_measured_limits(
    task: str, measured_s: float, allowance_s: int
) -> None:
    """Keep each task's allowance above 2.42 times its successful measurement."""
    from test_run_formal import formal_task_timeout_s

    cfg = sby_config.source(ROOT / "formal/rs_int_equiv.sby").task(task)
    assert int(cfg.options["timeout"]) == allowance_s
    assert formal_task_timeout_s("rs_int_equiv", task) == allowance_s
    assert 100 * allowance_s >= 242 * measured_s


def test_rs_int_equiv_rejects_missing_model(tmp_path: Path) -> None:
    """A successful solver verdict cannot substitute for the compiled pair."""
    path = tmp_path / "pair.json"
    path.write_text('{"modules": {}}')
    with pytest.raises(KeyError):
        check_model(path)


@pytest.mark.parametrize("direction", ["input", "output"])
def test_rs_int_equiv_rejects_incomplete_port_wiring(
    tmp_path: Path, direction: str
) -> None:
    """Common truncation or a disconnected comparison must fail the audit."""
    name = "i_value" if direction == "input" else "o_value"
    ports = {name: {"direction": direction, "bits": [2, 3]}}
    nets = (
        {name: {"bits": [8]}}
        if direction == "input"
        else {"g_" + name: {"bits": [10, 11]}, "c_" + name: {"bits": [8, 9]}}
    )
    pair = {
        "modules": {
            "gold": {"ports": ports},
            "gate": {"ports": ports},
            "rs_int_equiv_harness": {
                "cells": {
                    instance: {"connections": {name: [8, 9]}}
                    for instance in ("u_gold", "u_gate")
                },
                "netnames": nets,
            },
        }
    }
    path = tmp_path / "pair.json"
    path.write_text(json.dumps(pair))
    with pytest.raises(AssertionError, match=name):
        check_model(path)


@pytest.mark.parametrize("task", ["prove", "cover"])
def test_rs_int_equiv_assertion_contract(task: str) -> None:
    """The sequential pair cannot silently become an assumed or cut comparison."""
    directory = ROOT / "formal"
    config = sby_config.source(directory / "rs_int_equiv.sby").task(task)
    commands = [
        " ".join(command.args)
        for command in config.parsed(directory, keep_script_entries=True)
        if "free_undefined.ys" not in command.included_from
        and (command.form.id != "script" or command.args[1] == "free_undefined.ys")
    ]
    check_config(task, directory, config, commands)
    with pytest.raises(sby_config.ConfigError, match="script or assertions changed"):
        check_config(task, directory, config, commands + ["chformal -assert -remove"])
    config.options["mode"] = "bmc"
    with pytest.raises(sby_config.ConfigError, match="options changed"):
        check_config(task, directory, config, commands)


def test_stage_admission_matches_wrapper() -> None:
    """Both proof modes must use the wrapper's readiness and write equations."""
    wrapper = (
        ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv"
    ).read_text()
    proof = (ROOT / "formal/rs_int_stage_admission_formal.sv").read_text()
    comb, seq = proof.split("begin : gen_seq_conservation")
    # Map identifiers to the names used by the integrated station proof.
    rtl_names = {
        "int_rs_issue_ready_base": "base",
        "int_rs_issue_staged": "v0",
        "int_rs_issue_2_staged": "v1",
        "int_rs_issue_writes_cdb_hint": "wr0",
        "int_rs_issue_writes_cdb_hint_2": "wr1",
        "int_rs_issue_is_jalr": "is_jalr0",
        "alu_adapter_result_pending": "pending0",
        "alu2_adapter_full": "full1",
        "int_rs_port0_admit_ready": "port0_admit_ready",
        "int_rs_issue_w": "issue_w",
    }
    comb_names = {
        "ready0": "int_rs_fu_ready",
        "ready1": "int_rs_fu_ready_2",
        "staged_ready0": "int_rs_issue_staged_ready",
        "issue0_w_valid": "issue_w.valid",
        "alu_writes": "alu_issue_staged_writes_cdb",
        "alu2_writes": "alu2_issue_staged_writes_cdb",
        "alu2_from_p0": "alu2_input_from_port0",
        "alu_in": "alu_adapter_in",
        "alu2_in": "alu2_adapter_in",
        "alu_shim": "alu_shim_out",
        "alu2_shim": "alu2_shim_out",
    }
    for signal in ("pending0", "full1", "v0", "v1", "wr0", "wr1", "is_jalr0"):
        comb_names[f"i_{signal}"] = signal

    def equations(source: str, names: dict[str, str]) -> dict[str, str]:
        source = re.sub(r"//[^\n]*|/\*.*?\*/", "", source, flags=re.DOTALL)
        source = re.sub(r"\b\w+\b", lambda m: names.get(m[0], m[0]), source)
        result = {}
        for name in (
            "base",
            "alu_result_via_alu2",
            "port0_admit_ready",
            "int_rs_fu_ready",
            "int_rs_fu_ready_2",
            "int_rs_issue_staged_ready",
            "issue_w.valid",
            "alu_issue_staged_writes_cdb",
            "alu2_issue_staged_writes_cdb",
            "alu2_input_from_port0",
            "alu_adapter_in.valid",
            "alu2_adapter_in",
            "alu2_adapter_in.valid",
        ):
            (rhs,) = re.findall(
                rf"(?<![.\w]){re.escape(name)}\s*=(?!=)([^;]+);", source
            )
            result[name] = "".join(rhs.split())
        return result

    actual = equations(wrapper, rtl_names)
    assert equations(comb, comb_names) == actual
    assert equations(seq, {}) == actual


def test_age_insertions_match_station() -> None:
    """Check both the transitivity proof and the selector cover against the RTL."""
    station = ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station"
    proof = ROOT / "formal/rs_age_branch_selector_formal.sv"

    def insertions(path: Path) -> list[str]:
        source = re.sub(r"//[^\n]*|/\*.*?\*/", "", path.read_text(), flags=re.S)
        # Include slot priority, both loop bounds and the triangular index.
        loops = re.findall(
            r"for\(inti=1;i<int'\(DEPTH\);i\+\+\)begin"
            r"for\(intj=0;j<i;j\+\+\)begin"
            r"(if\(age_d2_oh\[i\]\).*?)endend",
            "".join(source.split()),
        )
        for body in loops:
            assert body.count("age_tri[") == 4
        return loops

    (update,) = insertions(station / "reservation_station.sv")
    assert insertions(proof) == [update, update]
