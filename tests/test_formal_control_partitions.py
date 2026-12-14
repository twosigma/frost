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


def partition_suffix(cfg: sby_config.TaskConfig, contract: dict[str, Any]) -> list[str]:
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
        assert actual == baseline[section], section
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
    prefix = (
        "coh_l1d_control_" if target == "coherence_l1d" else "bmc_probe_kept_other_"
    )
    assert {name for name in source.tasks if name.startswith(prefix)} == set(groups)
    configs = {name: source.task(name) for name in groups}
    suffixes = {name: partition_suffix(cfg, contract) for name, cfg in configs.items()}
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


def test_vector_csr_assertion_union(tmp_path: Path) -> None:
    """Compare the complete vector CSR model and check cells across both proofs."""
    proof = ROOT / "formal/csr_file.sby"
    source = sby_config.source(proof)
    parent = source.task("vector_presat_bmc")
    original_script = parent.sections(proof.parent)["[script]"]
    cover = source.task("vector_cover")
    cover_script = cover.sections(proof.parent)["[script]"]
    assert parent.files == cover.files
    assert original_script[: len(cover_script)] == cover_script
    assert all(
        line.startswith("select -assert-count ")
        for line in original_script[len(cover_script) :]
    )
    for dest, relative in parent.files.items():
        shutil.copyfile(proof.parent / relative, tmp_path / dest)

    commands = [
        *original_script,
        "design -save original",
        "design -load original",
        "write_rtlil -sort original.il",
    ]
    groups = {
        "vector_bmc": (188, "bmc", ["abc bmc3 -c"]),
        "vector_rmw_prove": (2, "prove", ["abc pdr"]),
    }
    for task, (_, mode, engines) in groups.items():
        child = source.task(task)
        sections = child.sections(proof.parent)
        assert child.files == parent.files
        assert child.options["mode"] == mode
        assert child.options.get("depth") == ("20" if mode == "bmc" else None)
        assert sections["[engines]"] == engines
        script = sections["[script]"]
        assert script[: len(original_script)] == original_script
        commands.extend(("design -load original", *script[len(original_script) :]))
        commands.append(f"write_rtlil -sort {task}.il")

    (tmp_path / "union.ys").write_text("\n".join(commands) + "\n")
    subprocess.run(
        ["yosys", "-Q", "-q", "-s", "union.ys"], cwd=tmp_path, timeout=60, check=True
    )
    models: dict[str, str] = {}
    assertions: dict[str, dict[str, str]] = {}
    other_checks: dict[str, dict[str, str]] = {}
    check_cell = re.compile(
        r"^(?:  attribute [^\n]*\n)*  cell \$check (\S+)\n(?:    [^\n]*\n)*  end\n",
        re.M,
    )
    for name in ("original", *groups):
        model = (tmp_path / f"{name}.il").read_text()
        models[name] = check_cell.sub("", model)
        assertions[name] = {}
        other_checks[name] = {}
        for cell in check_cell.finditer(model):
            checks = (
                assertions[name]
                if '    parameter \\FLAVOR "assert"\n' in cell[0]
                else other_checks[name]
            )
            checks[cell[1].removeprefix("\\")] = cell[0]

    assert len(assertions["original"]) == 190
    original_others = "".join(other_checks["original"].values())
    assert original_others.count('    parameter \\FLAVOR "assume"\n') == 30
    assert original_others.count('    parameter \\FLAVOR "cover"\n') == 51
    assert len(other_checks["original"]) == 81
    for task, (count, _, _) in groups.items():
        assert models[task] == models["original"]
        assert other_checks[task] == other_checks["original"]
        assert len(assertions[task]) == count
        assert all(
            assertions["original"].get(name) == cell
            for name, cell in assertions[task].items()
        )
    check_union(
        set(assertions["original"]),
        [set(assertions[task]) for task in groups],
    )
    assert set(assertions["vector_rmw_prove"]) == {
        "p_csr_local_rmw_matches_generic",
        "p_mtvec_local_rmw_matches_generic",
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
        partition_suffix(cfg, contract)
