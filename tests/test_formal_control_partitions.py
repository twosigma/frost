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

"""Check independent control proofs against their original prepared models."""

import json
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import sby_config

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = json.loads(
    (ROOT / "tests/fixtures/formal_control_partitions.json").read_text()
)["models"]


def partition_suffix(
    task: str, cfg: sby_config.TaskConfig, contract: dict[str, Any]
) -> list[str]:
    """Require the original model followed only by assertion selection checks."""
    sections = cfg.sections(ROOT / "formal")
    baseline = contract["original_config"]
    assert sections.keys() == baseline.keys()
    for section in sections:
        if section == "[script]":
            continue
        actual = sections[section]
        if section == "[options]":
            actual = [line for line in actual if not line.startswith("timeout ")]
        expected = baseline[section]
        if section == "[engines]":
            expected = contract.get("group_engines", {}).get(task, expected)
        assert actual == expected, section
    script = sections["[script]"]
    prefix = baseline["[script]"]
    assert script[: len(prefix)] == prefix, "partition changed the original model"
    suffix = script[len(prefix) :]
    assert suffix, "partition must select its own assertions"
    for line in suffix:
        assert line.startswith(
            (
                "select -assert-count ",
                "select -assert-none ",
                "chformal -assert -remove ",
            )
        ), line
    return suffix


def check_union(original: set[str], groups: list[set[str]]) -> None:
    """Require a disjoint union with no missing or extra original assertion."""
    assert all(groups), "empty assertion group"
    assert sum(map(len, groups)) == len(set.union(*groups)), "overlapping groups"
    assert set.union(*groups) == original, "assertion union differs from original"


@pytest.mark.parametrize("target", CONTRACTS)
def test_control_partition_assertion_union(target: str, tmp_path: Path) -> None:
    """Elaborate once and compare every group's actual assertion selection."""
    contract = CONTRACTS[target]
    proof = ROOT / "formal" / f"{target}.sby"
    source = sby_config.source(proof)
    groups = contract["groups"]
    prefix = {
        "coherence_l1d": "coh_l1d_control_",
        "coherence_store_boundary": "bmc_probe_kept_other_",
        "load_queue": "bmc_core_config_",
    }[target]
    assert {name for name in source.tasks if name.startswith(prefix)} == set(groups)
    configs = {name: source.task(name) for name in groups}
    suffixes = {
        name: partition_suffix(name, cfg, contract) for name, cfg in configs.items()
    }
    representative = next(iter(configs.values()))
    for dest, relative in representative.files.items():
        staged = tmp_path / dest
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(proof.parent / relative, staged)
    commands = [*contract["original_config"]["[script]"], "design -save original"]
    kinds = {
        "assertions": "t:$check r:FLAVOR=assert %i",
        "assumptions": "t:$check r:FLAVOR=assume %i",
        "covers": "t:$check r:FLAVOR=cover %i",
    }
    for name in ("original", *groups):
        commands.append("design -load original")
        if name != "original":
            commands.extend(suffixes[name])
        for kind, selection in kinds.items():
            commands.append(f"select -write {name}-{kind}.txt {selection}")
    (tmp_path / "union.ys").write_text("\n".join(commands) + "\n")
    with (tmp_path / "union.log").open("w") as log:
        result = subprocess.run(
            ["yosys", "-s", "union.ys"],
            cwd=tmp_path,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )
    assert result.returncode == 0, (tmp_path / "union.log").read_text()[-12000:]

    def selected(name: str, kind: str) -> set[str]:
        """Read the actual selected cells from the common prepared design."""
        return set((tmp_path / f"{name}-{kind}.txt").read_text().splitlines())

    for kind in kinds:
        assert len(selected("original", kind)) == contract[kind]
        # Ignore generated numeric suffixes while retaining every source
        # identity and its multiplicity across elaborated instances.
        identities = sorted(
            re.sub(r"\$\d+$", "", cell) for cell in selected("original", kind)
        )
        assert identities == contract["property_cells"][kind], (
            f"original {kind} identities changed"
        )
    check_union(
        selected("original", "assertions"),
        [selected(name, "assertions") for name in groups],
    )
    for name, count in groups.items():
        assert len(selected(name, "assertions")) == count
        for kind in ("assumptions", "covers"):
            assert selected(name, kind) == selected("original", kind)
    if target == "coherence_store_boundary":
        assert selected("bmc_probe_kept_other_value", "assertions") == {
            "coherence_store_boundary_formal/p_load_value"
        }


@pytest.mark.parametrize(
    "fault", ["missing", "extra", "replacement", "overlap", "empty"]
)
def test_control_partition_union_rejects_lost_coverage(fault: str) -> None:
    """Exercise omissions, accidental additions and overlapping selections."""
    original = {"ownership", "grant", "value"}
    groups = [{"ownership", "grant"}, {"value"}]
    if fault == "missing":
        groups[0].remove("grant")
    elif fault == "extra":
        groups[0].add("unrelated")
    elif fault == "replacement":
        groups[0].remove("grant")
        groups[0].add("unrelated")
    elif fault == "overlap":
        groups[0].add("value")
    else:
        groups[1].clear()
    with pytest.raises(AssertionError):
        check_union(original, groups)


@pytest.mark.parametrize("target", CONTRACTS)
@pytest.mark.parametrize("fault", ["depth", "assumption", "model"])
def test_control_partition_rejects_changed_model(target: str, fault: str) -> None:
    """Reject altered bounds, extra assumptions and changed original commands."""
    contract = CONTRACTS[target]
    task = next(iter(contract["groups"]))
    cfg = sby_config.source(ROOT / "formal" / f"{target}.sby").task(task)
    sections = cfg.sections(ROOT / "formal")
    if fault == "depth":
        cfg = replace(cfg, options={**cfg.options, "depth": "1"})
    else:
        script = sections["[script]"]
        if fault == "assumption":
            script.append("chformal -assert2assume c:p_load_value")
        else:
            script.insert(0, "connect -set i_rst 1'b0")
        cfg = sby_config.TaskConfig.from_raw(
            script=script,
            files=cfg.files,
            inline={},
            options=cfg.options,
            engines=cfg.engines,
        )
    with pytest.raises(AssertionError):
        partition_suffix(task, cfg, contract)


def test_queue_partition_rejects_original_engine() -> None:
    """Catch a return to the solver that exceeds the queue task's budget."""
    contract = CONTRACTS["load_queue"]
    task = "bmc_core_config_queue"
    cfg = sby_config.source(ROOT / "formal/load_queue.sby").task(task)
    original = [line.split() for line in contract["original_config"]["[engines]"]]
    with pytest.raises(AssertionError, match="engines"):
        partition_suffix(task, replace(cfg, engines=original), contract)
