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

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

import pytest

from subprocess_workers import bounded_subprocess_workers
import sby_config

ROOT = Path(__file__).resolve().parents[1]
FAST_PYTHON_CPU_SLOTS = 4
FAST_PYTHON_WEIGHT = 90.0
CONTRACTS = json.loads(
    (ROOT / "tests/fixtures/formal_control_partitions.json").read_text()
)["models"]
BUSY_PORT_CONTRACT = json.loads(
    (ROOT / "tests/fixtures/load_queue_no_prepare_busy_partition.json").read_text()
)


def partition_suffix(
    cfg: sby_config.TaskConfig, baseline: dict[str, list[str]]
) -> list[str]:
    """Require the original model followed only by assertion selection checks."""
    sections = cfg.sections(ROOT / "formal")
    assert sections.keys() == baseline.keys()
    for section in sections:
        if section == "[script]":
            continue
        actual = sections[section]
        expected = baseline[section]
        if section == "[options]":
            actual = [line for line in actual if not line.startswith("timeout ")]
            expected = [line for line in expected if not line.startswith("timeout ")]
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


def compile_partition_selections(
    proof: Path,
    tmp_path: Path,
    baseline: dict[str, list[str]],
    configs: dict[str, sby_config.TaskConfig],
    group_engines: dict[str, list[str]] | None = None,
) -> dict[str, dict[str, set[str]]]:
    """Elaborate a common model and apply each task's assertion selection."""
    suffixes = {}
    for name, cfg in configs.items():
        expected = baseline
        if group_engines and name in group_engines:
            expected = {**baseline, "[engines]": group_engines[name]}
        suffixes[name] = partition_suffix(cfg, expected)
    representative = next(iter(configs.values()))
    for dest, relative in representative.files.items():
        staged = tmp_path / dest
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(proof.parent / relative, staged)
    commands = [*baseline["[script]"], "design -save original"]
    kinds = {
        "assertions": "t:$check r:FLAVOR=assert %i",
        "assumptions": "t:$check r:FLAVOR=assume %i",
        "covers": "t:$check r:FLAVOR=cover %i",
    }
    for name in ("original", *configs):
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

    return {
        name: {
            kind: set((tmp_path / f"{name}-{kind}.txt").read_text().splitlines())
            for kind in kinds
        }
        for name in ("original", *configs)
    }


def _compile_contract_target(
    target: str, work_dir: Path
) -> dict[str, dict[str, set[str]]]:
    """Compile one control-partition target against its stored contract."""
    work_dir.mkdir(parents=True, exist_ok=True)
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
    return compile_partition_selections(
        proof,
        work_dir,
        contract["original_config"],
        configs,
        contract.get("group_engines"),
    )


def _compile_busy_port_target(work_dir: Path) -> dict[str, dict[str, set[str]]]:
    """Compile the load_queue no-prepare-busy partition contract."""
    work_dir.mkdir(parents=True, exist_ok=True)
    proof = ROOT / "formal" / "load_queue.sby"
    source = sby_config.source(proof)
    groups = BUSY_PORT_CONTRACT["groups"]
    prefix = f"{BUSY_PORT_CONTRACT['original_task']}_"
    assert {name for name in source.tasks if name.startswith(prefix)} == set(groups)
    configs = {name: source.task(name) for name in groups}
    return compile_partition_selections(
        proof,
        work_dir,
        BUSY_PORT_CONTRACT["original_config"],
        configs,
        BUSY_PORT_CONTRACT.get("group_engines"),
    )


@pytest.fixture(scope="module")
def _compiled_partition_selections(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[str, dict[str, dict[str, set[str]]] | BaseException]:
    """Run all selected Yosys partition elaborations concurrently."""
    wanted: list[str] = []
    for item in request.session.items:
        nodeid = item.nodeid
        if "::test_control_partition_assertion_union[" in nodeid:
            target = nodeid.rsplit("[", 1)[-1].removesuffix("]")
            if target in CONTRACTS and target not in wanted:
                wanted.append(target)
        elif nodeid.endswith("::test_load_queue_no_prepare_busy_assertion_union"):
            if "__busy__" not in wanted:
                wanted.append("__busy__")
    if not wanted:
        return {}
    root = tmp_path_factory.mktemp("control_partitions")
    workers = bounded_subprocess_workers(len(wanted))

    def _run_one(
        key: str,
    ) -> tuple[str, dict[str, dict[str, set[str]]] | BaseException]:
        try:
            if key == "__busy__":
                return key, _compile_busy_port_target(root / "busy")
            return key, _compile_contract_target(key, root / key)
        except BaseException as exc:  # noqa: BLE001
            return key, exc

    results: dict[str, dict[str, dict[str, set[str]]] | BaseException] = {}
    if workers > 1 and len(wanted) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for key, outcome in pool.map(_run_one, wanted):
                results[key] = outcome
    else:
        for key in wanted:
            _, outcome = _run_one(key)
            results[key] = outcome
    return results


@pytest.mark.parametrize("target", CONTRACTS)
def test_control_partition_assertion_union(
    target: str,
    _compiled_partition_selections: dict[
        str, dict[str, dict[str, set[str]]] | BaseException
    ],
) -> None:
    """Elaborate once and compare every group's actual assertion selection."""
    contract = CONTRACTS[target]
    groups = contract["groups"]
    outcome = _compiled_partition_selections[target]
    if isinstance(outcome, BaseException):
        raise outcome
    selections = outcome
    original = selections["original"]
    for kind, cells in original.items():
        assert len(cells) == contract[kind]
        # Ignore generated numeric suffixes while retaining every source
        # identity and its multiplicity across elaborated instances.
        identities = sorted(re.sub(r"\$\d+$", "", cell) for cell in cells)
        assert identities == contract["property_cells"][kind], (
            f"original {kind} identities changed"
        )
    check_union(
        original["assertions"],
        [selections[name]["assertions"] for name in groups],
    )
    for name, count in groups.items():
        assert len(selections[name]["assertions"]) == count
        for kind in ("assumptions", "covers"):
            assert selections[name][kind] == original[kind]
    if target == "coherence_store_boundary":
        assert selections["bmc_probe_kept_other_value"]["assertions"] == {
            "coherence_store_boundary_formal/p_load_value"
        }


def test_scalar_csr_bmc_keeps_assumption_check() -> None:
    """The PMM run must check satisfiability on the same scalar CSR model."""
    from test_run_formal import FORMAL_TARGETS

    target = next(t for t in FORMAL_TARGETS if t.name == "csr_file")
    assert {"bmc", "pm_mode_bmc"} <= set(target.tasks)
    proof = ROOT / "formal/csr_file.sby"
    source = sby_config.source(proof)
    safety = source.task("bmc")
    pmm = source.task("pm_mode_bmc")
    assert safety.files == pmm.files
    assert safety.files == {
        "riscv_pkg.sv": "../hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv",
        "rvy_csr_caps.sv": "../hw/rtl/cpu_and_mem/cpu/csr/rvy_csr_caps.sv",
        "csr_file.sv": "../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv",
        "free_undefined.ys": "free_undefined.ys",
    }
    assert pmm.options == {"mode": "bmc", "depth": "20"}
    assert {k: v for k, v in safety.options.items() if k != "timeout"} == {
        **pmm.options,
        "aigsmt": "boolector",
    }
    assert safety.engines == [["abc", "bmc3", "-c"]]
    assert pmm.engines == [["smtbmc", "boolector"]]

    # Only the assertions may be filtered after preparing the shared model.
    def commands(cfg: sby_config.TaskConfig) -> list[str]:
        parsed = cfg.parsed(proof.parent, expand_opening=False)
        return [" ".join(cmd.args) for cmd in parsed]

    setup = [
        "read -formal -sv riscv_pkg.sv",
        "read -formal -sv rvy_csr_caps.sv csr_file.sv",
        "hierarchy -top csr_file",
        "script free_undefined.ys",
        "prep -top csr_file",
    ]
    assert commands(safety) == [
        *setup,
        "select -assert-count 186 t:$check r:FLAVOR=assert %i",
        "select -assert-count 31 t:$check r:FLAVOR=cover %i",
    ]
    assert commands(pmm) == [
        *setup,
        "chformal -assert -remove t:$check r:FLAVOR=assert %i "
        "c:p_pm_mode_exact c:p_pm_mode_not_reserved c:p_pmm_not_reserved %u %u %d",
        "select -assert-count 3 t:$check r:FLAVOR=assert %i",
    ]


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


def test_load_queue_no_prepare_busy_assertion_union(
    _compiled_partition_selections: dict[
        str, dict[str, dict[str, set[str]]] | BaseException
    ],
) -> None:
    """Compare both depth-12 groups with the full busy-port-disabled model."""
    groups = BUSY_PORT_CONTRACT["groups"]
    outcome = _compiled_partition_selections["__busy__"]
    if isinstance(outcome, BaseException):
        raise outcome
    selections = outcome
    original = selections["original"]
    for kind, cells in original.items():
        assert len(cells) == BUSY_PORT_CONTRACT[kind]
    check_union(
        original["assertions"],
        [selections[name]["assertions"] for name in groups],
    )
    for name, count in groups.items():
        assert len(selections[name]["assertions"]) == count
        assert selections[name]["assumptions"] == original["assumptions"]
        assert selections[name]["covers"] == original["covers"]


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


@pytest.mark.parametrize(
    ("target", "task", "baseline"),
    [
        pytest.param(
            target,
            next(iter(contract["groups"])),
            contract["original_config"],
            id=target,
        )
        for target, contract in CONTRACTS.items()
    ]
    + [
        pytest.param(
            "load_queue",
            task,
            {
                **BUSY_PORT_CONTRACT["original_config"],
                "[engines]": BUSY_PORT_CONTRACT.get("group_engines", {}).get(
                    task, BUSY_PORT_CONTRACT["original_config"]["[engines]"]
                ),
            },
            id=task,
        )
        for task in BUSY_PORT_CONTRACT["groups"]
    ],
)
@pytest.mark.parametrize("fault", ["depth", "assumption", "model"])
def test_control_partition_rejects_changed_model(
    target: str, task: str, baseline: dict[str, list[str]], fault: str
) -> None:
    """Reject altered bounds, extra assumptions and changed original commands."""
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
        partition_suffix(cfg, baseline)


@pytest.mark.parametrize(
    ("contract", "task"),
    [
        pytest.param(
            CONTRACTS["load_queue"],
            "bmc_core_config_queue",
            id="bmc_core_config_queue",
        ),
        pytest.param(
            BUSY_PORT_CONTRACT,
            "bmc_no_prepare_busy_queue",
            id="bmc_no_prepare_busy_queue",
        ),
    ],
)
def test_queue_partition_rejects_original_engine(
    contract: dict[str, Any], task: str
) -> None:
    """Catch a return to the solver that exceeds the queue task's budget."""
    cfg = sby_config.source(ROOT / "formal/load_queue.sby").task(task)
    baseline = contract["original_config"]
    expected = {**baseline, "[engines]": contract["group_engines"][task]}
    original = [line.split() for line in baseline["[engines]"]]
    with pytest.raises(AssertionError, match="engines"):
        partition_suffix(replace(cfg, engines=original), expected)
