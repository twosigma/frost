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

"""Check frontend comparison selection, coverage and workflow resource limits."""

from copy import deepcopy
import json
import math
import os
from pathlib import Path
import time
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import yosys_slang_equiv as frontend_equiv
from slang_frontend import PRIMITIVES
from test_run_yosys import _hierarchy_command
import test_yosys_equivalence as equivalence
from test_yosys_equivalence import (
    ELABORATION_SECONDS,
    LOWERING_SECONDS,
    MEMORY_LIMIT_BYTES,
    FRONTEND_EQUIV_SECONDS,
    FRONTEND_SAT_SECONDS,
    SECOND_STAGE_SECONDS,
    SECOND_STAGE_WORD_SECONDS,
    RETRY_MEMORY_BIT_LIMIT,
    UnsupportedModelError,
    abstract_memories,
    canonical_memory_ports,
    check_retry_memory_budget,
    constant_arithmetic_bits,
    drop_dead_write_ports,
    prove,
    run_yosys,
    sat_outcomes,
    unpack_memories,
)
from yosys_slang_equiv import (
    CASE_SECONDS,
    VIEWS,
    canonical_child_path,
    module_graph,
    paired_children,
    paired_modules,
    prove_cases,
    read_commands,
    select_cases,
    slang_filetask_sources,
)

from yosys_equivalence_shards import (
    JOB_MINUTES,
    MAX_PARALLEL,
    SETUP_SECONDS,
    WEEKLY_MAX_PARALLEL,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/yosys-equivalence.yml"
EXECUTION_WORKFLOW = ROOT / ".github/workflows/yosys-equivalence-run.yml"
WEEKLY_WORKFLOW = ROOT / ".github/workflows/yosys-equivalence-weekly.yml"


def graph() -> dict[str, Any]:
    """Provide two parameter sets and a repeated instance of a shared child."""
    return {
        "platform_top": dict(
            module="platform_top",
            source="hw/rtl/platform_top.sv",
            blackbox=False,
            children={"first": "a", "second": "b", "repeat": "a"},
        ),
        "a": dict(module="ram", source="ram.sv", blackbox=False, children={}),
        "b": dict(module="ram", source="ram.sv", blackbox=False, children={}),
    }


def test_inventory_covers_every_reachable_parameter_pair_once() -> None:
    """Do not drop a second specialization or repeat identical instances."""
    native, slang = graph(), graph()
    slang["new_name"] = slang.pop("b")
    slang["platform_top"]["children"]["second"] = "new_name"
    cases = paired_modules(native, slang)
    assert len(cases) == 3
    assert len({case["id"] for case in cases}) == 3
    assert {(c["native"], c["slang"]) for c in cases} == {
        ("platform_top", "platform_top"),
        ("a", "a"),
        ("b", "new_name"),
    }
    assert set(select_cases(cases, {"ram.sv"})) == {c["id"] for c in cases}
    assert len(select_cases(cases, {"hw/rtl/platform_top.sv"})) == 3
    assert len(select_cases(cases, {"shared_declarations.sv"})) == 3
    assert len(select_cases(cases, None)) == 3
    assert select_cases(cases, set()) == []


@pytest.mark.parametrize("spelling", ["absolute", "relative", "default-relative"])
@pytest.mark.parametrize("location", ["project", "vendor", "external"])
def test_module_graph_source_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str, location: str
) -> None:
    """Separate source ownership from the base used for relative metadata paths."""
    project = tmp_path / "project"
    cwd = project / "tests" if spelling == "default-relative" else tmp_path / "runner"
    cwd.mkdir(parents=True)
    sources = {
        "project": project / "hw/unit.sv",
        "vendor": tmp_path / "share/yosys/xilinx/cells_sim.v",
        "external": tmp_path / "outside/unit.sv",
    }
    source = sources[location]
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("module unit; endmodule\n")
    filename = str(source) if spelling == "absolute" else os.path.relpath(source, cwd)
    metadata = tmp_path / "hierarchy.json"
    metadata.write_text(
        json.dumps(
            {"modules": [{"name": "unit", "attributes": {"src": filename + ":1.1"}}]}
        )
    )
    metadata.with_name("boundaries.json").write_text('{"modules": {}}')
    monkeypatch.setattr(frontend_equiv, "ROOT", project)

    def load() -> dict[str, dict[str, Any]]:
        return (
            module_graph(metadata)
            if spelling == "default-relative"
            else module_graph(metadata, cwd=cwd)
        )

    if location == "external":
        with pytest.raises(ValueError, match="unexpected external source"):
            load()
    else:
        expected = "hw/unit.sv" if location == "project" else "yosys/xilinx/cells_sim.v"
        assert load()["unit"]["source"] == expected


@pytest.mark.parametrize("fault", ["missing", "identity", "blackbox", "added"])
def test_inventory_rejects_frontend_hierarchy_disagreement(fault: str) -> None:
    """Require both readers' graph, rather than trusting one reader's inventory."""
    native, slang = graph(), deepcopy(graph())
    if fault == "missing":
        slang["platform_top"]["children"].pop("second")
    elif fault == "added":
        slang["platform_top"]["children"]["extra"] = "a"
    elif fault == "identity":
        slang["a"]["module"] = "another_module"
    else:
        native["a"]["blackbox"] = slang["a"]["blackbox"] = True
    with pytest.raises(ValueError, match="disagree|unexpected blackbox"):
        paired_modules(native, slang)


def test_anonymous_generate_scopes_preserve_named_and_indexed_paths() -> None:
    """Normalize conditional wrappers without merging loop elements or leaf names."""
    assert canonical_child_path("gen_row[0].genblk2.genblk1.gen_macro.u_macro") == (
        "gen_row[0].gen_macro.u_macro"
    )
    assert canonical_child_path("genblk2[1].genblk3.u_macro") == "genblk2[1].u_macro"
    assert canonical_child_path("genblk_2.genblk3") == "genblk_2.genblk3"
    assert paired_children(
        {"genblk1.u": "a", "genblk2.u": "b"},
        {"genblk1.u": "a", "genblk2.u": "b"},
        "top",
    ) == {
        "genblk1.u": ("genblk1.u", "genblk1.u"),
        "genblk2.u": ("genblk2.u", "genblk2.u"),
    }
    assert paired_children(
        {"genblk1.u": "a", "genblk2.u": "b", "genblk3.v": "a"},
        {"genblk1.u": "a", "genblk2.u": "b", "genblk4.v": "a"},
        "top",
    ) == {
        "genblk1.u": ("genblk1.u", "genblk1.u"),
        "genblk2.u": ("genblk2.u", "genblk2.u"),
        "v": ("genblk3.v", "genblk4.v"),
    }


@pytest.mark.parametrize("fault", ["none", "identity", "parameter"])
def test_generate_path_matching_retains_type_and_parameter_checks(fault: str) -> None:
    """Only rename child paths; preserve every module and effective parameter check."""
    native = graph()
    native["platform_top"]["children"] = {"genblk2.genblk1.gen_macro.u_macro": "a"}
    native["platform_top"]["child_parameters"] = {
        "genblk2.genblk1.gen_macro.u_macro": {"INIT": "10010110"}
    }
    native["a"].update(module="LUT3", source="yosys/xilinx/cells_sim.v", blackbox=True)
    slang = deepcopy(native)
    slang["platform_top"]["children"] = {"gen_macro.u_macro": "a"}
    slang["platform_top"]["child_parameters"] = {
        "gen_macro.u_macro": {"INIT": "10010110"}
    }
    if fault == "identity":
        slang["a"]["module"] = "LUT4"
    elif fault == "parameter":
        slang["platform_top"]["child_parameters"]["gen_macro.u_macro"]["INIT"] = "0"
    if fault != "none":
        with pytest.raises(ValueError, match="disagree|disagreement"):
            paired_modules(native, slang)
    else:
        (parent, _) = paired_modules(native, slang)
        assert parent["cell_renames"] == {
            "native": {"genblk2.genblk1.gen_macro.u_macro": "gen_macro.u_macro"},
            "slang": {},
        }


@pytest.mark.parametrize(
    ("native", "slang"),
    [
        pytest.param(
            {"genblk1.u_macro": "a", "genblk2.u_macro": "a"},
            {"u_macro": "a"},
            id="unmatched-collapse",
        ),
        pytest.param(
            {"u_macro": "a", "genblk2.u_macro": "b"},
            {"u_macro": "a", "genblk3.u_macro": "b"},
            id="plain-exact-sibling",
        ),
        pytest.param(
            {"genblk1.u": "a", "genblk2.u": "b"},
            {"genblk2.u": "a", "genblk3.u": "b"},
            id="shifted-siblings",
        ),
        pytest.param(
            {"genblk1.u": "a", "genblk2.u": "b"},
            {"genblk1.u": "a", "genblk3.u": "b"},
            id="anonymous-exact-sibling",
        ),
        pytest.param(
            {"genblk1.u": "a", "genblk2.u": "b"},
            {"genblk1.u": "a", "u": "b"},
            id="anonymous-and-plain-sibling",
        ),
        pytest.param(
            {"genblk1.u": "a", "genblk2.u": "b"},
            {"genblk3.u": "a", "genblk4.u": "b"},
            id="both-unmatched-collapse",
        ),
        pytest.param(
            {"row[0].genblk1.genblk2.u": "a", "row[0].genblk3.u": "b"},
            {"row[0].genblk1.genblk2.u": "a", "row[0].genblk4.u": "b"},
            id="nested-scopes",
        ),
    ],
)
def test_ambiguous_generate_scope_matches_are_rejected(
    native: dict[str, str], slang: dict[str, str]
) -> None:
    """A canonical path must identify exactly one child in each frontend."""
    for ref, impl in ((native, slang), (slang, native)):
        with pytest.raises(ValueError, match="ambiguous canonical child path"):
            paired_children(ref, impl, "top")
        ref_graph, impl_graph = graph(), graph()
        ref_graph["platform_top"]["children"] = ref
        impl_graph["platform_top"]["children"] = impl
        with pytest.raises(ValueError, match="ambiguous canonical child path"):
            paired_modules(ref_graph, impl_graph)


def test_sv2v_receives_production_defines(tmp_path: Path) -> None:
    """Do not add YOSYS before the production sv2v conversion."""

    class Runner:
        root_dir = ROOT
        filelist = ROOT / "hw/rtl/frost.f"

        def parse_filelist(self, path: Path) -> list[str]:
            return [str(ROOT / "hw/rtl/platform_top.sv")]

        def convert_sv2v_sources(
            self, sources: list[str], directory: Path, defines: str, timeout: int
        ) -> list[str]:
            assert "-DYOSYS" not in defines.split()
            assert "-DSYNTHESIS" in defines.split()
            assert "-DFROST_DDR_CAPACITY_LOG2_BYTES=37" in defines.split()
            return sources

    (tmp_path / "native").mkdir()
    (tmp_path / "slang").mkdir()
    commands = read_commands(tmp_path, "pa37", Runner())  # type: ignore[arg-type]
    assert "-DYOSYS" in commands["native"][0]
    assert "-DYOSYS" in (tmp_path / "slang/read_slang.f").read_text()


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "connection", "parameter"])
def test_generate_scope_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Check chained scopes through both readers and reject changed child semantics."""
    view = tmp_path / "scope"
    view.mkdir()
    shim = tmp_path / "tests/slang/xilinx_primitives.sv"
    shim.parent.mkdir(parents=True)
    shim.write_text(PRIMITIVES.read_text())
    elaboration_cwd = ROOT / "tests"
    rtl = """module platform_top(input [1:0] i, output [1:0] o);
for (genvar row=0;row<2;row++) begin: gen_row
  if (0) begin: gen_macro
    LUT3 #(.INIT(8'h96)) u_macro(.I0(i[row]),.I1(1'b0),.I2(1'b0),.O(o[row]));
  end else if (0) begin: gen_macro
    LUT3 #(.INIT(8'h96)) u_macro(.I0(i[row]),.I1(1'b0),.I2(1'b0),.O(o[row]));
  end else if (1) begin: gen_macro
    LUT3 #(.INIT(8'h96)) u_macro(.I0(i[row]),.I1(1'b0),.I2(1'b0),.O(o[row]));
  end
end
endmodule
"""
    for route in ("native", "slang"):
        work = view / route
        work.mkdir()
        source = work / "top.sv"
        text = rtl
        if route == "native":
            if fault == "connection":
                text = text.replace(".I0(i[row])", ".I0(~i[row])")
            elif fault == "parameter":
                text = text.replace("8'h96", "8'h69")
        source.write_text(text)
        read = (
            [
                "read_verilog -lib +/xilinx/cells_sim.v",
                "blackbox =*",
                "setattr -mod -unset whitebox =*",
                f"read_verilog -sv -defer {source}",
            ]
            if route == "native"
            else [f"read_slang --no-proc --top platform_top {shim} {source}"]
        )
        status, tail = run_yosys(
            work,
            "elaborate",
            [
                *read,
                "hierarchy -check -top platform_top",
                f"write_jny -no-connections {work / 'hierarchy.json'}",
                f"write_rtlil {work / 'design.il'}",
                "select -set boundaries =A:blackbox",
                "setattr -mod -unset blackbox @boundaries",
                "proc -norom @boundaries",
                "select @boundaries",
                f"write_json -selected {work / 'boundaries.json'}",
            ],
            elaboration_cwd,
            LOWERING_SECONDS,
        )
        assert status == 0, tail
    with monkeypatch.context() as project:
        project.setattr(frontend_equiv, "ROOT", tmp_path)
        graphs = [
            module_graph(view / route / "hierarchy.json", cwd=elaboration_cwd)
            for route in ("native", "slang")
        ]
    if fault == "parameter":
        with pytest.raises(ValueError, match="external cell parameters disagree"):
            paired_modules(*graphs)
        return
    cases = paired_modules(*graphs)
    assert cases[0]["cell_renames"]["native"]
    (view / "inventory.json").write_text(json.dumps(cases))
    if fault == "connection":
        with pytest.raises(RuntimeError, match="frontend equivalence failed"):
            prove_cases(tmp_path, "scope", [case["id"] for case in cases])
        assert (view / cases[0]["id"] / "counterexample.json").exists()
    else:
        prove_cases(tmp_path, "scope", [case["id"] for case in cases])


def test_touched_parent_selects_a_previously_visited_shared_child() -> None:
    """Parameter changes must reach descendants even when another path found them first."""
    model = graph()
    model["platform_top"]["children"] = {"first": "a", "later": "b"}
    model["b"]["source"] = "parent.sv"
    model["b"]["children"] = {"shared": "a"}
    cases = paired_modules(model, model)
    selected = select_cases(cases, {"parent.sv"})
    assert {c["native"] for c in cases if c["id"] in selected} == {
        "platform_top",
        "a",
        "b",
    }


def test_integration_ancestors_do_not_select_unaffected_siblings() -> None:
    """Check changed port conversions without recursively selecting sibling trees."""
    model = graph()
    model["a"]["source"] = "changed.sv"
    cases = paired_modules(model, model)
    selected = select_cases(cases, {"changed.sv"})
    assert {case["native"] for case in cases if case["id"] in selected} == {
        "platform_top",
        "a",
    }


def test_external_parameters_are_compared_on_every_instance() -> None:
    """A repeated opaque cell must not hide a changed INIT or another parameter."""
    native = graph()
    native["a"].update(
        module="LUT3",
        source="yosys/xilinx/cells_sim.v",
        blackbox=True,
        parameters={"INIT": "00000000"},
    )
    native["platform_top"]["child_parameters"] = {
        "first": {"INIT": "10010110"},
        "repeat": {"INIT": "00000000"},
    }
    slang = deepcopy(native)
    slang["a"]["source"] = "tests/slang/xilinx_primitives.sv"
    # Slang emits the effective parameter values on its opaque cell instances.
    slang["a"]["parameters"] = {}
    assert len(paired_modules(native, slang)) == 3
    slang["platform_top"]["child_parameters"]["repeat"]["INIT"] = "00000001"
    with pytest.raises(ValueError, match="repeat: external cell parameters disagree"):
        paired_modules(native, slang)


def test_synthesis_views_follow_the_production_top_parameters() -> None:
    """Require explicit updates when either production synthesis flow changes."""
    assert VIEWS["generic"].parameters == ()
    command = _hierarchy_command("synth_xilinx -family xcup")
    for name, value in VIEWS["xilinx"].parameters:
        assert f"chparam -set {name} {value} platform_top" in command
    config = (ROOT / "asic/config.mk").read_text()
    params = " ".join(f"{name} {value}" for name, value in VIEWS["asic"].parameters)
    assert f"export VERILOG_TOP_PARAMS = {params}\n" in config
    assert {
        "MEM_SIZE_BYTES": "262144",
        "MAC_CLOCKS_SHARED": "0",
        "RAW_LOOPBACK": "0",
    }.items() <= dict(VIEWS["asic"].parameters).items()
    assert dict(VIEWS["vector"].parameters) == {"VECTOR": "1", "VLEN": "256"}
    assert VIEWS["pa37"].defines == ("-DFROST_DDR_CAPACITY_LOG2_BYTES=37",)


@pytest.mark.parametrize(
    ("filename", "contents", "complete"),
    [
        ("README.md", "", False),
        (".github/workflows/ci.yml", "", False),
        ("hw/leaf.sv", "module leaf; endmodule", False),
        ("hw/inputs.f", "", True),
        ("hw/defs.svh", "", True),
        ("hw/defs.vh", "", True),
        ("hw/types_pkg.sv", "", True),
        ("hw/shared.sv", "package shared; endpackage", True),
        ("hw/bus.sv", "interface bus; endinterface", True),
        ("asic/config.mk", "", True),
        ("Dockerfile", "", True),
        ("tests/yosys_slang_equiv.py", "", True),
        ("tests/slang_frontend.py", "", True),
        ("tests/test_run_yosys.py", "", True),
        ("tests/ci_reuse.py", "", True),
        ("tests/sby_config.py", "", True),
        ("tests/slang/xilinx_primitives.sv", "", True),
        ("scripts/frost.py", "", True),
        ("docker_entrypoint.py", "", True),
        ("scripts/prepare_sail.py", "", True),
        (".dockerignore", "", True),
        *[
            (f".github/workflows/yosys-equivalence{suffix}.yml", "", True)
            for suffix in ("", "-weekly", "-run", "-prove")
        ],
        ("tests/test_yosys_equivalence.py", "", True),
        ("tests/yosys_equivalence_shards.py", "", True),
        ("tests/fixtures/ci_yosys_equivalence_shards.json", "", True),
        ("tests/fixtures/ci_yosys_equivalence_shards/generic.json", "", True),
    ],
)
def test_changed_sources_keeps_shared_file_and_no_rtl_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    contents: str,
    complete: bool,
) -> None:
    """Distinguish shared RTL/checker inputs from ordinary RTL and non-RTL edits."""
    path = tmp_path / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    monkeypatch.setattr(frontend_equiv, "ROOT", tmp_path)
    monkeypatch.setattr(
        frontend_equiv.subprocess,
        "run",
        lambda args, **kwargs: frontend_equiv.subprocess.CompletedProcess(
            args, 0, stdout=filename + "\0"
        ),
    )
    expected = None if complete else {filename} if filename.endswith(".sv") else set()
    assert frontend_equiv.changed_sources("base") == expected


def test_no_rtl_selection_skips_elaboration_and_stays_empty_when_replanned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged RTL baseline must produce zero shards without invoking tools."""
    monkeypatch.setattr(frontend_equiv, "changed_sources", lambda base: set())

    def unexpected_runner() -> None:
        pytest.fail("empty selection started elaboration")

    monkeypatch.setattr(frontend_equiv, "YosysRunner", unexpected_runner)
    frontend_equiv.prepare(tmp_path, list(VIEWS), "base", [])
    frontend_equiv.verify_plan(tmp_path, "base")
    frontend_equiv.plan_existing(tmp_path)
    frontend_equiv.verify_plan(tmp_path, "base")
    with pytest.raises(ValueError):
        frontend_equiv.verify_plan(tmp_path, None)
    (tmp_path / "matrix.json").write_text('{"include": []}')
    with pytest.raises(ValueError):
        frontend_equiv.verify_plan(tmp_path, "base")


def test_replanning_preserves_only_the_saved_selection(tmp_path: Path) -> None:
    """Rebalancing a partial run must not turn it into a complete pass."""
    view = tmp_path / "generic"
    view.mkdir()
    (view / "inventory.json").write_text(
        json.dumps([{"id": "selected"}, {"id": "other"}])
    )
    target = tmp_path / "matrix.json"
    target.write_text(
        json.dumps({"include": [{"view": "generic", "cases": ["selected"]}]})
    )
    frontend_equiv.plan_existing(tmp_path)
    rows = json.loads(target.read_text())["include"]
    assert len(rows) == 1 and rows[0]["cases"] == ["selected"]
    target.write_text(
        json.dumps({"include": [{"view": "generic", "cases": ["absent"]}]})
    )
    with pytest.raises(ValueError, match="absent from inventory"):
        frontend_equiv.plan_existing(tmp_path)


def test_frontend_workflow_keeps_coverage_and_runner_budget() -> None:
    """Keep selection, baseline, outer queue policy and nested artifact contracts."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    execution = yaml.safe_load(EXECUTION_WORKFLOW.read_text())
    jobs = execution["jobs"]
    reusable = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-prove.yml").read_text()
    )
    proof = reusable["jobs"]["prove"]
    assert proof["timeout-minutes"] == JOB_MINUTES
    assert CASE_SECONDS + 60 < JOB_MINUTES * 60 - SETUP_SECONDS
    # Each view has one sv2v conversion and two independent Yosys readers.
    preparation = (len(VIEWS) * 3 + 1) * ELABORATION_SECONDS + SETUP_SECONDS
    assert preparation < jobs["prepare"]["timeout-minutes"] * 60 * 0.8
    assert MEMORY_LIMIT_BYTES <= 14_000_000_000
    assert jobs["prepare"]["runs-on"] == proof["runs-on"] == "ubuntu-26.04"
    expected_ref = (
        "${{ github.event_name == 'workflow_run' && "
        "github.event.workflow_run.head_sha || '' }}"
    )
    comparison = jobs["compare"]
    assert comparison["with"]["ref"] == expected_ref
    assert comparison["uses"] == "./.github/workflows/yosys-equivalence-prove.yml"
    assert comparison["strategy"]["max-parallel"] == "${{ inputs.parallel_jobs }}"
    assert comparison["strategy"]["fail-fast"] is False
    assert "strategy" not in proof
    assert set(jobs) == {
        "supported",
        "image",
        "prepare",
        "compare",
        "record",
        "cleanup",
    }
    events = workflow.get("on", workflow.get(True))
    assert "schedule" not in events
    assert events["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    assert "push" not in events
    assert events["pull_request"]["types"] == ["labeled"]
    assert events["workflow_dispatch"] is None
    assert workflow["concurrency"] == {
        "group": (
            "${{ github.workflow }}-${{ github.event.pull_request.number || "
            "github.ref }}${{ github.event_name == 'pull_request' && "
            "github.event.label.name != 'run-ci' && '-label' || '' }}"
            "${{ github.event_name == 'workflow_run' && "
            "(github.event.workflow_run.conclusion == 'cancelled' || "
            "github.event.workflow_run.event == 'pull_request') && "
            "format('-skip-{0}', github.run_id) || '' }}"
        ),
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    image_if = str(jobs["supported"]["if"])
    assert workflow["jobs"]["run"]["if"] == jobs["supported"]["if"]
    assert jobs["image"]["if"].startswith(
        "${{ needs.supported.outputs.supported == 'true' &&"
    )
    assert "github.event_name != 'workflow_run'" in image_if
    assert "github.event.workflow_run.conclusion != 'cancelled'" in image_if
    assert "github.event.workflow_run.event != 'pull_request'" in image_if
    for job_name in ("image", "prepare"):
        checkouts = [
            step
            for step in jobs[job_name]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        assert len(checkouts) == 1
        assert checkouts[0]["with"]["ref"] == expected_ref
        if job_name == "prepare":
            assert checkouts[0]["with"]["fetch-depth"] == 0
    reusable_events = reusable.get("on", reusable.get(True))
    assert reusable_events["workflow_call"]["inputs"]["ref"] == {
        "type": "string",
        "default": "",
    }
    prove_checkouts = [
        step
        for step in proof["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(prove_checkouts) == 1
    assert prove_checkouts[0]["with"]["ref"] == "${{ inputs.ref }}"
    preparation_script = "\n".join(s.get("run", "") for s in jobs["prepare"]["steps"])
    assert 'args=(--base "$(git merge-base "$BASE" HEAD)")' in preparation_script
    assert 'git merge-base --is-ancestor "$BEFORE" HEAD' in preparation_script
    assert 'args=(--base "$BEFORE")' in preparation_script
    assert ".yfe-last-commit/sha" in preparation_script
    assert "--only" not in preparation_script
    proof_script = "\n".join(s.get("run", "") for s in proof["steps"])
    assert "--memory 14000000000 --memory-swap 14000000000 --cpus 4" in proof_script
    assert "yosys_slang_equiv.py shard" in proof_script
    assert "--shard" in proof_script
    assert any(s.get("if") == "always()" for s in proof["steps"])
    restore = next(
        s
        for s in jobs["prepare"]["steps"]
        if s.get("name") == "Restore last passing commit"
    )
    assert restore["if"] == "github.event_name == 'workflow_run'"
    assert restore["with"]["restore-keys"] == "yfe-last-passed-"
    for view in VIEWS:
        upload = next(
            s
            for s in jobs["prepare"]["steps"]
            if s.get("with", {}).get("name") == f"frontend-designs-{view}"
        )
        assert upload["if"] == f"steps.matrix.outputs.{view}_selected == 'true'"
    record = jobs["record"]
    assert record["needs"] == ["prepare", "compare", "cleanup"]
    assert "!cancelled()" in record["if"]
    assert "needs.prepare.result == 'success'" in record["if"]
    assert "needs.cleanup.result == 'success'" in record["if"]
    assert (
        "needs.prepare.outputs.selected == 'true' && needs.compare.result == 'success'"
        in record["if"]
    )
    assert "needs.prepare.outputs.reason == 'no-relevant-change'" in record["if"]
    assert "needs.prepare.outputs.selected == 'false'" in record["if"]
    assert "verify-plan" in preparation_script
    assert "github.event_name == 'workflow_run'" in record["if"]
    assert (
        "github.event_name == 'schedule' && github.ref == 'refs/heads/main'"
        in record["if"]
    )
    assert (
        "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
        in record["if"]
    )
    assert (
        record["steps"][1]["with"]["key"]
        == "yfe-last-passed-${{ github.run_id }}-${{ github.run_attempt }}"
    )


def test_frontend_execution_groups_bound_all_overlapping_runners() -> None:
    """Include setup and teardown when bounding arbitrary PR and manual overlaps."""
    ordinary = yaml.safe_load(WORKFLOW.read_text())
    weekly = yaml.safe_load(WEEKLY_WORKFLOW.read_text())
    execution = yaml.safe_load(EXECUTION_WORKFLOW.read_text())
    proof = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-prove.yml").read_text()
    )
    # Calls need no runner of their own. Every hosted job must be inside the
    # reusable pipeline while its calling job/workflow holds the shared group.
    for caller in (ordinary, weekly):
        assert set(caller["jobs"]) == {"run"}
        assert (
            caller["jobs"]["run"]["uses"]
            == "./.github/workflows/yosys-equivalence-run.yml"
        )
        assert "runs-on" not in caller["jobs"]["run"]
    ordinary_group = ordinary["jobs"]["run"]["concurrency"]
    weekly_group = weekly["concurrency"]
    assert ordinary_group == {
        "group": "frontend-equivalence-execution-ordinary",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert weekly_group == {
        "group": "frontend-equivalence-execution-weekly",
        "cancel-in-progress": False,
        "queue": "max",
    }
    # Neither group depends on a branch, PR number, label, run ID or caller
    # name. Many distinct outer queues therefore still admit one pipeline each.
    assert ordinary_group["group"] != weekly_group["group"]
    assert "concurrency" not in execution
    assert "concurrency" not in proof
    assert set(proof["jobs"]) == {"prove"}
    assert "strategy" not in proof["jobs"]["prove"]
    assert "concurrency" not in proof["jobs"]["prove"]
    events = execution.get("on", execution.get(True))
    assert set(events) == {"workflow_call"}
    assert events["workflow_call"]["inputs"] == {
        "parallel_jobs": {"type": "number", "required": True}
    }
    jobs = execution["jobs"]
    assert set(jobs) == {
        "supported",
        "image",
        "prepare",
        "compare",
        "record",
        "cleanup",
    }
    assert all("concurrency" not in job for job in jobs.values())
    assert "needs" not in jobs["supported"]
    assert jobs["image"]["needs"] == "supported"
    assert jobs["prepare"]["needs"] == "image"
    assert jobs["compare"]["needs"] == "prepare"
    assert jobs["record"]["needs"] == ["prepare", "compare", "cleanup"]
    assert jobs["cleanup"]["needs"] == ["image", "prepare", "compare"]
    for name in ("image", "prepare", "record", "cleanup"):
        assert "strategy" not in jobs[name]
        assert jobs[name]["runs-on"] == "ubuntu-26.04"
    assert jobs["compare"]["uses"] == "./.github/workflows/yosys-equivalence-prove.yml"
    assert jobs["compare"]["strategy"]["max-parallel"] == "${{ inputs.parallel_jobs }}"
    ordinary_limit = ordinary["jobs"]["run"]["with"]["parallel_jobs"]
    weekly_limit = weekly["jobs"]["run"]["with"]["parallel_jobs"]
    assert ordinary_limit == MAX_PARALLEL == 6
    assert weekly_limit == WEEKLY_MAX_PARALLEL == 2
    # Setup, marker and cleanup jobs are serial before/after each matrix, never
    # beside its proofs. Check every pair of phases, including weekly overlap.
    overlaps = [a + b for a in (0, 1, ordinary_limit) for b in (0, 1, weekly_limit)]
    assert max(overlaps) == 8
    # New callers must not bypass the two execution groups.
    callers = {
        path.name
        for path in WORKFLOW.parent.glob("*.yml")
        if "uses: ./.github/workflows/yosys-equivalence-run.yml" in path.read_text()
    }
    assert callers == {WORKFLOW.name, WEEKLY_WORKFLOW.name}


def test_weekly_pass_has_an_independent_non_replacing_queue() -> None:
    """Ordinary traffic cannot replace a scheduled complete pass or consume its queue."""
    weekly = yaml.safe_load(WEEKLY_WORKFLOW.read_text())
    events = weekly.get("on", weekly.get(True))
    assert events == {"schedule": [{"cron": "23 4 * * 0"}]}
    assert "if" not in weekly["jobs"]["run"]
    assert weekly["concurrency"]["cancel-in-progress"] is False
    assert weekly["concurrency"]["queue"] == "max"
    execution = yaml.safe_load(EXECUTION_WORKFLOW.read_text())
    step = next(
        step
        for step in execution["jobs"]["prepare"]["steps"]
        if step.get("name") == "Select changed RTL or the complete pass"
    )
    assert step["env"]["EVENT"] == "${{ github.event_name }}"
    assert "args=()" in step["run"]
    assert 'if [ "$EVENT" = pull_request ]' in step["run"]
    assert 'elif [ "$EVENT" = workflow_run ]' in step["run"]
    assert '"${args[@]}"' in step["run"]
    assert "schedule" not in step["run"]


def test_frontend_process_limits_have_measured_margin() -> None:
    """Guard hosted receipts and margins for stages without a fallback."""
    fixture = json.loads(
        (ROOT / "tests/fixtures/ci_yosys_slang_equiv_budgets.json").read_text()
    )
    limits = {
        "elaboration": ELABORATION_SECONDS,
        "lowering": LOWERING_SECONDS,
        "equivalence": FRONTEND_EQUIV_SECONDS,
        "proof": FRONTEND_SAT_SECONDS,
        "second_stage": SECOND_STAGE_SECONDS,
    }
    measurements = fixture["measurements"]
    for view in VIEWS:
        sample = fixture["sources"][view + "_sample"]
        assert sample["view"] == view
        assert 0 < sample["proven_module_variants"] <= sample["module_variants"]
        assert (
            sample["proven_canonicalized_variants"]
            == sample["canonicalized_module_variants"]
        )
        assert {
            view + "_native_elaboration",
            view + "_slang_elaboration",
        } <= measurements.keys()
    assert {
        "vector_native",
        "vector_slang",
        "largest_extraction",
        "largest_memory_lowering",
        "fma_equivalence",
        "executor_transition_sat",
        "largest_second_stage",
    } <= measurements.keys()
    hosted_phases = {
        "hosted_nic_conversion": "elaboration",
        "hosted_sram_interfaces": "elaboration",
        "hosted_native_elaboration": "elaboration",
        "hosted_slang_elaboration": "elaboration",
        "hosted_largest_extraction": "lowering",
        "hosted_native_lowering": "lowering",
        "hosted_slang_lowering": "lowering",
        "hosted_memory_lowering": "lowering",
        "hosted_equivalence": "equivalence",
        "hosted_unproven_equivalence": "equivalence",
        "hosted_word_level_sat": "proof",
        "hosted_longest_second_stage": "second_stage",
        "hosted_peak_memory": "second_stage",
    }
    for name, phase in hosted_phases.items():
        assert name in measurements, name
        assert measurements[name]["source"] == "complete_hosted", name
        assert measurements[name]["phase"] == phase, name
    for name, record in measurements.items():
        seconds = record["seconds"]
        assert math.isfinite(seconds) and seconds > 0, name
        assert record["source"] in fixture["sources"], name
        limit = limits[record["phase"]]
        # Both preliminary attempts pass unfinished work to the next proof on timeout.
        if record["phase"] not in {"equivalence", "proof"}:
            assert limit * 5 >= seconds * 11, name
        if peak := record.get("yosys_peak_mb"):
            assert peak * 1024**2 < MEMORY_LIMIT_BYTES, name
        source_meta = fixture["sources"][record["source"]]
        artifacts = record.get("artifacts") or (
            [record["artifact"]] if "artifact" in record else []
        )
        assert artifacts, name
        if "view" in source_meta or "views" in source_meta:
            allowed_views = (
                {source_meta["view"]}
                if "view" in source_meta
                else set(source_meta.get("views", ()))
                | set(source_meta.get("partial_views", ()))
            )
            assert all(Path(a).parts[0] in allowed_views for a in artifacts), name
        if record["phase"] == "second_stage" and seconds > SECOND_STAGE_WORD_SECONDS:
            assert any(a.endswith("/sat_second.log") for a in artifacts), name
            assert any(a.endswith("/sat_bitlevel.log") for a in artifacts), name
    assert {"largest_second_stage_memory", "largest_lowering"} <= measurements.keys()


def test_filename_conversion_preserves_initialization_and_logic(tmp_path: Path) -> None:
    """Only make the filename argument's implicit string conversion explicit."""
    source = tmp_path / "tdp_bram_dc_byte_en.sv"
    original = "initial $readmemh(INIT_FILE, memory);\nassign y = x & ~16'(1);\n"
    source.write_text(original)
    destination = tmp_path / "projected"
    destination.mkdir()
    (converted,) = slang_filetask_sources((str(source),), destination)
    text = Path(converted).read_text()
    assert text == f'`line 1 "{source}" 0\n' + original.replace(
        "$readmemh(INIT_FILE,", "$readmemh(string'(INIT_FILE),"
    )


@pytest.mark.synthesis
@pytest.mark.parametrize(
    "fault",
    ["signed_comparison", "cast_16", "cast_xlen", "struct_array", "primitive_array"],
)
def test_frontend_known_misreads(tmp_path: Path, fault: str) -> None:
    """Reject each original faulty spelling and prove its corrected spelling."""
    sources = []
    expose: list[str] = []
    libraries: list[str] = []
    if fault == "signed_comparison":
        module = "vec_fma"
        text = (ROOT / "hw/rtl/cpu_and_mem/cpu/vector/vec_fma.sv").read_text()
        correct = "($signed(s8_head) < $signed(XW'(-(S + 2))))"
        wrong = "(s8_head < -XW'(S + 2))"
        assert text.count(correct) == 1
    elif fault == "cast_xlen":
        module = "branch_jump_unit"
        sources = [str(ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv")]
        text = (
            ROOT / "hw/rtl/cpu_and_mem/cpu/ex_stage/branch_jump_unit.sv"
        ).read_text()
        # Accept either prerequisite state; always prove the corrected form.
        text = text.replace("~XLEN'(1)", "~(XLEN'(1))")
        correct, wrong = "~(XLEN'(1))", "~XLEN'(1)"
        assert text.count(correct) == 1
    elif fault == "struct_array":
        module = "struct_array"
        # tomasulo_wrapper's vector-config records: native read_verilog drops
        # the array dimension of a variable declared with a packed struct type.
        text = """package struct_array_pkg;
typedef struct packed { logic [3:0] kind; logic last; } record_t;
endpackage
module struct_array(input logic clk, write, input logic [1:0] write_index,
read_index, input struct_array_pkg::record_t record,
output struct_array_pkg::record_t selected);
logic [$bits(record)-1:0] records[4];
always_ff @(posedge clk) if (write) records[write_index] <= record;
assign selected = records[read_index];
endmodule
"""
        correct = "logic [$bits(record)-1:0] records[4];"
        wrong = "struct_array_pkg::record_t records[4];"
    elif fault == "primitive_array":
        module = "primitive_array"
        # coherence_read_select's choice arrays and store_queue's per-entry write
        # addresses: native read_verilog drops a parameterized blackbox
        # primitive's output connected to an element of an unpacked array.
        primitive = tmp_path / "primitive.v"
        primitive.write_text(
            "(* blackbox *)\nmodule PRIMITIVE_AND #(parameter [3:0] INIT = 4'h0)\n"
            "(input I0, input I1, output O);\nendmodule\n"
        )
        # Native reads library cells first, as the platform flow does.
        sources = [str(primitive)]
        libraries = [f"read_verilog -lib {primitive}"]
        text = """module primitive_array(input logic [1:0] a, b, output logic [1:0] y);
logic [1:0][0:0] choice;
for (genvar index = 0; index < 2; index++) begin : gen_choice
  PRIMITIVE_AND #(.INIT(4'h8)) u_and (.I0(a[index]), .I1(b[index]),
                                      .O(choice[index][0]));
end
assign y = {choice[1][0], choice[0][0]};
endmodule
"""
        correct, wrong = "logic [1:0][0:0] choice;", "logic [0:0] choice[2];"
        expose = ["expose -evert t:PRIMITIVE_AND"]
    else:
        module = "cast_16"
        # Both expressions occur in the pending vector executor correction:
        # stream beat alignment and the next broadcast group, at VLEN=256.
        text = """module cast_16 #(
parameter LANES = 2, Bytes = 32
)(input [15:0] idx_q, broadcast_byte_q, output [15:0] beat_idx, broadcast_next);
assign beat_idx = idx_q & ~(16'(LANES - 1));
assign broadcast_next = (broadcast_byte_q & ~(16'(Bytes - 1))) + 16'(Bytes);
endmodule
"""
        correct, wrong = "~(16'(", "~16'("

    for defective in (False, True):
        directory = tmp_path / ("reverted" if defective else "corrected")
        directory.mkdir()
        rtl = directory / f"{module}.sv"
        if fault == "cast_16" and defective:
            version = text.replace("~(16'(LANES - 1))", "~16'(LANES - 1)").replace(
                "~(16'(Bytes - 1))", "~16'(Bytes - 1)"
            )
        else:
            version = text.replace(correct, wrong) if defective else text
        rtl.write_text(version)
        for frontend in ("native", "slang"):
            work = directory / frontend
            work.mkdir()
            (work / f"{module}.module").write_text(module)
            files = " ".join([*sources, str(rtl)])
            if frontend == "native" and libraries:
                files = str(rtl)
            read = (
                f"read_slang --no-proc --top {module} "
                + ("-GEXP=5 -GFRAC=10 " if fault == "signed_comparison" else "")
                + files
                if frontend == "slang"
                else f"read_verilog -sv -defer {files}"
            )
            status, tail = run_yosys(
                work,
                "elaborate",
                [
                    *(libraries if frontend == "native" else []),
                    read,
                    *(
                        ["chparam -set EXP 5 -set FRAC 10 vec_fma"]
                        if frontend == "native" and fault == "signed_comparison"
                        else []
                    ),
                    f"hierarchy -check -top {module}",
                    "proc -norom",
                    # A primitive is a boundary: its pins become cut ports.
                    *expose,
                    f"rename {module} frost_equiv_cut",
                    "select frost_equiv_cut",
                    f"write_rtlil -selected {work / (module + '.il')}",
                ],
                ROOT / "tests",
                180,
            )
            assert status == 0, tail
        if defective:
            with pytest.raises(pytest.fail.Exception, match="unproven"):
                prove(directory, module, partitioned=True)
            assert (directory / module / "counterexample.json").exists()
            assert (
                "SAT proof finished - model found: FAIL!"
                in (directory / module / "sat_fallback.log").read_text()
            )
        else:
            prove(directory, module, partitioned=True)


@pytest.mark.synthesis
@pytest.mark.parametrize(
    "fault",
    ["none", "read_address", "write_address", "data", "enable", "clock", "initial"],
)
def test_symbolic_memory_equivalence(tmp_path: Path, fault: str) -> None:
    """Prove a large RAM symbolically and reject changes to its complete behavior."""
    module = "memory_transition"
    # A clock mismatch uses a small explicit fallback model. The positive case
    # keeps 16,384 words symbolic, instead of introducing 131,072 state bits.
    depth = 16 if fault == "clock" else 16384
    source = f"""module memory_transition(
input clk, write, input [13:0] addr, input [7:0] data, output [7:0] q);
reg [7:0] ram [{depth}];
initial ram[0] = 8'h35;
always @(posedge clk) if (write) ram[addr] <= data;
assign q = ram[addr];
endmodule
"""
    mutations = {
        "none": ("", ""),
        "read_address": ("q = ram[addr]", "q = ram[addr ^ 14'd1]"),
        "write_address": ("ram[addr] <=", "ram[addr ^ 14'd1] <="),
        "data": ("<= data", "<= ~data"),
        "enable": ("if (write)", "if (!write)"),
        "clock": ("posedge clk", "negedge clk"),
        "initial": ("8'h35", "8'h36"),
    }
    for frontend in ("native", "slang"):
        work = tmp_path / frontend
        work.mkdir()
        text = source
        if frontend == "native" and fault != "none":
            before, after = mutations[fault]
            assert text.count(before) == 1
            text = text.replace(before, after)
        rtl = work / "memory.sv"
        rtl.write_text(text)
        (work / f"{module}.module").write_text(module)
        read = (
            f"read_slang --no-proc --top {module} {rtl}"
            if frontend == "slang"
            else f"read_verilog -sv {rtl}"
        )
        status, tail = run_yosys(
            work,
            "elaborate",
            [
                read,
                f"hierarchy -check -top {module}",
                "proc -norom",
                f"rename {module} frost_equiv_cut",
                f"write_rtlil {work / (module + '.il')}",
            ],
            ROOT / "tests",
            180,
        )
        assert status == 0, tail
    if fault in ("clock", "initial"):
        with pytest.raises(UnsupportedModelError, match="flop controls|initialization"):
            prove(tmp_path, module, partitioned=True)
    elif fault != "none":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
    else:
        prove(tmp_path, module, partitioned=True)
        models = json.loads((tmp_path / module / "transition.json").read_text())
        for model in models["modules"].values():
            assert not any(
                cell["type"] == "$mem_v2" for cell in model["cells"].values()
            )
            assert "frost_state_q" not in model["ports"]
            assert any(name.startswith("frost_memory_") for name in model["ports"])


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "read_swap", "write_swap"])
def test_dual_port_memory_order(tmp_path: Path, fault: str) -> None:
    """Accept a port permutation while rejecting a changed read or write route."""
    module = "memory_order"
    source = """module memory_order(
input ca, cb, input [3:0] aa, ab, input [1:0] ea, eb,
input [15:0] da, db, output reg [15:0] qa, qb);
reg [15:0] ram [16];
initial ram[0] = 16'h3a5c;
always @(posedge ca) for(integer b=0;b<2;b=b+1) begin
  if(ea[b]) ram[aa][8*b+:8] <= da[8*b+:8];
  qa[8*b+:8] <= ram[aa][8*b+:8];
end
always @(posedge cb) for(integer b=0;b<2;b=b+1) begin
  if(eb[b]) ram[ab][8*b+:8] <= db[8*b+:8];
  qb[8*b+:8] <= ram[ab][8*b+:8];
end
endmodule
"""
    for frontend in ("native", "slang"):
        directory = tmp_path / frontend
        directory.mkdir()
        text = source
        if frontend == "native" and fault != "none":
            if fault == "read_swap":
                text = (
                    text.replace("<= ram[aa]", "<= ram[TEMP]")
                    .replace("<= ram[ab]", "<= ram[aa]")
                    .replace("<= ram[TEMP]", "<= ram[ab]")
                )
            else:
                text = (
                    text.replace("ram[aa][8*b+:8] <=", "ram[TEMP][8*b+:8] <=")
                    .replace("ram[ab][8*b+:8] <=", "ram[aa][8*b+:8] <=")
                    .replace("ram[TEMP][8*b+:8] <=", "ram[ab][8*b+:8] <=")
                )
        rtl = directory / "memory.sv"
        rtl.write_text(text)
        (directory / f"{module}.module").write_text(module)
        read = (
            f"read_slang --no-proc --top {module} {rtl}"
            if frontend == "slang"
            else f"read_verilog -sv -defer {rtl}"
        )
        status, tail = run_yosys(
            directory,
            "elaborate",
            [
                read,
                f"hierarchy -check -top {module}",
                "proc -norom",
                f"rename {module} frost_equiv_cut",
                f"write_rtlil {directory / (module + '.il')}",
            ],
            ROOT / "tests",
            180,
        )
        assert status == 0, tail
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "read_route", "write_data"])
def test_packed_memory_state_relation(tmp_path: Path, fault: str) -> None:
    """Prove differently packed word state and reject an altered transaction."""
    module = "packed_memory"
    source = """module packed_memory(
input clk, write, bank, input [1:0] addr, input [7:0] data, output [7:0] q);
reg [7:0] ram [2][4];
always @(posedge clk) if(write) ram[bank][addr] <= data;
assign q = ram[bank][addr];
endmodule
"""
    for frontend in ("native", "slang"):
        directory = tmp_path / frontend
        directory.mkdir()
        text = source
        if frontend == "native":
            if fault == "read_route":
                text = text.replace("q = ram[bank]", "q = ram[!bank]")
            elif fault == "write_data":
                text = text.replace("<= data", "<= ~data")
        rtl = directory / "memory.sv"
        rtl.write_text(text)
        (directory / f"{module}.module").write_text(module)
        read = (
            f"read_slang --no-proc --top {module} {rtl}"
            if frontend == "slang"
            else f"read_verilog -sv -defer {rtl}"
        )
        status, tail = run_yosys(
            directory,
            "elaborate",
            [
                read,
                f"hierarchy -check -top {module}",
                "proc -norom",
                f"rename {module} frost_equiv_cut",
                f"write_rtlil {directory / (module + '.il')}",
            ],
            ROOT / "tests",
            180,
        )
        assert status == 0, tail
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "read_route", "write_data"])
def test_descending_packed_memory_state_relation(tmp_path: Path, fault: str) -> None:
    """Relate native wide words to slang flat words and reject changed accesses.

    store_wbuf's data_q has a descending packed dword dimension. The native
    reader keeps one wide word per entry while slang exposes each dword as
    its own memory word. Every data bit must be paired in the transition.
    """
    module = "descending_memory"
    source = """module descending_memory(
input clk, write, bank, input [1:0] addr, input [7:0] data, output [7:0] q);
logic [3:0][7:0] ram [2];
always @(posedge clk) if(write) ram[bank][addr] <= data;
assign q = ram[bank][addr];
endmodule
"""
    native = source.replace("[3:0][7:0]", "[31:0]").replace(
        "ram[bank][addr]", "ram[bank][8 * addr +: 8]"
    )
    if fault == "read_route":
        native = native.replace("q = ram[bank]", "q = ram[!bank]")
    elif fault == "write_data":
        native = native.replace("<= data", "<= ~data")
    elaborate_pair(tmp_path, module, {"slang": source, "native": native})
    if fault != "none":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        assert len(model["ports"]["frost_state_q"]["bits"]) == 64
        assert (
            sum(
                len(port["bits"])
                for name, port in model["ports"].items()
                if name.startswith("frost_state_d_")
            )
            == 64
        )


def elaborate_pair(directory: Path, module: str, sources: dict[str, str]) -> None:
    """Read each frontend's source and save it as the cut prove() loads."""
    for frontend, text in sources.items():
        work = directory / frontend
        work.mkdir()
        rtl = work / f"{module}.sv"
        rtl.write_text(text)
        (work / f"{module}.module").write_text(module)
        read = (
            f"read_slang --no-proc --top {module} {rtl}"
            if frontend == "slang"
            else f"read_verilog -sv -defer {rtl}"
        )
        status, tail = run_yosys(
            work,
            "elaborate",
            [
                read,
                f"hierarchy -check -top {module}",
                "proc -norom",
                f"rename {module} frost_equiv_cut",
                f"write_rtlil {work / (module + '.il')}",
            ],
            ROOT / "tests",
            LOWERING_SECONDS,
        )
        assert status == 0, tail


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "output"])
def test_hierarchy_attribute_does_not_stop_the_sat_miter(
    tmp_path: Path, fault: str
) -> None:
    """Flatten a keep_hierarchy cut in the SAT fallback and still reject a change."""
    module = "kept"
    template = """(* keep_hierarchy = "yes" *)
module kept(input a, b, c, output y);
  (* keep *) wire t = {internal};
  assign y = {output};
endmodule
"""
    # The kept internal wire differs, so only the SAT fallback can decide y.
    elaborate_pair(
        tmp_path,
        module,
        {
            "slang": template.format(internal="a & b", output="t ^ c"),
            "native": template.format(
                internal="~(a & b)", output="~t ^ c" if fault == "none" else "t ^ c"
            ),
        },
    )
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "sat_fallback.log").exists()
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()


def memory_cell(addresses: list[list[str | int]]) -> dict[str, Any]:
    """Model an asynchronous memory whose read ports have the given addresses."""
    count = len(addresses)
    return {
        "type": "$mem_v2",
        "parameters": {
            "MEMID": "\\packet_q",
            "WIDTH": format(2, "032b"),
            "ABITS": format(2, "032b"),
            "SIZE": format(4, "032b"),
            "OFFSET": format(0, "032b"),
            "RD_PORTS": format(count, "032b"),
            "WR_PORTS": format(0, "032b"),
            "RD_CLK_ENABLE": "0" * count,
            "RD_TRANSPARENCY_MASK": "",
            "RD_COLLISION_X_MASK": "",
            "RD_WIDE_CONTINUATION": "0" * count,
            "WR_PRIORITY_MASK": "",
            "WR_WIDE_CONTINUATION": "",
        },
        "connections": {
            "RD_ADDR": [bit for address in addresses for bit in address],
            "RD_DATA": list(range(100, 100 + 2 * count)),
            "RD_CLK": ["x"] * count,
            "RD_EN": ["1"] * count,
        },
    }


@pytest.mark.parametrize("named", [False, True])
def test_memory_ports_align_around_an_internal_address(named: bool) -> None:
    """Order constant-address ports even when another port's address is internal.

    coherence_dma_ingress reads its packet array at each slot's constant index
    and at a queue entry's index. slang placed that indexed port last and
    native read_verilog first, so pairing ports by position compared different
    words. Both orders still keep the indexed port distinguishable.
    """
    queue: list[str | int] = [10, 11] if named else [20, 21]
    gold = {
        "netnames": {"head": {"hide_name": 0, "bits": [10, 11]}} if named else {},
        "cells": {"ram": memory_cell([["0", "0"], ["1", "0"], queue])},
    }
    gate_queue: list[str | int] = [10, 11] if named else [30, 31]
    gate = {
        "netnames": {"head": {"hide_name": 0, "bits": [10, 11]}} if named else {},
        "cells": {"ram": memory_cell([gate_queue, ["0", "0"], ["1", "0"]])},
    }
    canonical_memory_ports(gold, gate, gold["cells"]["ram"], gate["cells"]["ram"])
    ports = [model["cells"]["ram"]["connections"]["RD_ADDR"] for model in (gold, gate)]
    assert [port[:4] for port in ports] == [["0", "0", "1", "0"]] * 2
    assert ports[0][4:] == queue and ports[1][4:] == gate_queue
    data = [model["cells"]["ram"]["connections"]["RD_DATA"] for model in (gold, gate)]
    assert data == [list(range(100, 106)), [102, 103, 104, 105, 100, 101]]


def sum_cell(offset: int, index: list[str | int], output: list[int]) -> dict[str, Any]:
    """Model native read_verilog's address: a constant offset plus an index."""
    return {
        "type": "$add",
        "parameters": {
            "A_SIGNED": format(0, "032b"),
            "B_SIGNED": format(0, "032b"),
            "A_WIDTH": format(len(output), "032b"),
            "B_WIDTH": format(len(index), "032b"),
            "Y_WIDTH": format(len(output), "032b"),
        },
        "port_directions": {"A": "input", "B": "input", "Y": "output"},
        "connections": {
            "A": list(reversed(format(offset, f"0{len(output)}b"))),
            "B": index,
            "Y": output,
        },
    }


@pytest.mark.parametrize("offset", [0, 1])
def test_memory_ports_pair_on_constant_sum_bits(offset: int) -> None:
    """Pair bank reads by the bank bits of native read_verilog's address sum.

    slang's unpacked layout of fetch_provider's direct_data_q reads each bank
    with unnamed element bits and the bank in constant bits. Native
    read_verilog adds the bank's offset to the element index, and the readers
    list the reads in different orders. With an offset whose carry into the
    bank bits depends on the index, there are not enough constant bank bits to
    align the ports, and the order stays.
    """
    banks = range(4)
    gold = {
        "netnames": {},
        "cells": {
            "ram": memory_cell(
                [
                    [20 + 2 * bank, 21 + 2 * bank, str(bank & 1), str(bank >> 1)]
                    for bank in banks
                ]
            )
        },
    }
    # Gate port p reads bank 3 - p.
    cells = {
        f"sum{port}": sum_cell(
            4 * (3 - port) + offset, [30, 31], [40 + 4 * port + bit for bit in range(4)]
        )
        for port in banks
    }
    cells["ram"] = memory_cell(
        [cells[f"sum{port}"]["connections"]["Y"] for port in banks]
    )
    gate = {"netnames": {}, "cells": cells}
    for model in (gold, gate):
        model["cells"]["ram"]["parameters"]["ABITS"] = format(4, "032b")
    canonical_memory_ports(gold, gate, gold["cells"]["ram"], gate["cells"]["ram"])
    data = [
        model["cells"]["ram"]["connections"]["RD_DATA"][::2] for model in (gold, gate)
    ]
    gold_banks = [(bit - 100) // 2 for bit in data[0]]
    gate_banks = [3 - (bit - 100) // 2 for bit in data[1]]
    if offset:
        assert (gold_banks, gate_banks) == ([0, 1, 2, 3], [3, 2, 1, 0])
    else:
        assert gold_banks == gate_banks and sorted(gold_banks) == [0, 1, 2, 3]


@pytest.mark.parametrize("stride", [3, 5, 6, 8])
def test_memory_ports_pair_on_constant_stride_products(stride: int) -> None:
    """Fold bank * stride before its address sum, without assuming a power of two.

    Keep the product after its consumer to exercise propagation independent
    of cell order. The two-bit inner index leaves distinct signatures; a
    full-width index need not do so. These are pairing hints; transaction proofs
    still check the full addresses, including carries between bank ranges.
    """
    models = []
    for route in range(2):
        cells = {}
        for port in range(4):
            bank = port if route == 0 else 3 - port
            address = list(range(200 + 6 * port, 206 + 6 * port))
            cells[f"sum{port}"] = sum_cell(bank * stride, [20, 21], address)
            if route:
                offset = list(range(400 + 6 * port, 406 + 6 * port))
                cells[f"sum{port}"]["connections"]["A"] = offset
                product = sum_cell(bank, list(reversed(format(stride, "06b"))), offset)
                product["type"] = "$mul"
                cells[f"product{port}"] = product
        cells["ram"] = memory_cell(
            [cells[f"sum{port}"]["connections"]["Y"] for port in range(4)]
        )
        cells["ram"]["parameters"].update(
            ABITS=format(6, "032b"), SIZE=format(4 * stride, "032b")
        )
        models.append({"netnames": {}, "cells": cells})
    gold, gate = models
    assert canonical_memory_ports(
        gold, gate, gold["cells"]["ram"], gate["cells"]["ram"]
    )
    paired = [
        [
            (bit - 100) // 2
            for bit in model["cells"]["ram"]["connections"]["RD_DATA"][::2]
        ]
        for model in models
    ]
    assert paired[0] == [3 - port for port in paired[1]]


@pytest.mark.parametrize("banks", [4, 6])
def test_odd_stride_full_inner_index_keeps_port_order(banks: int) -> None:
    """Stride 5 and a three-bit index lose the bank-2/bank-3 signatures.

    The pairing hint does not assume the index is below the five-entry row's
    bound. Both ambiguous ports keep their original order in each reader.
    """
    models = []
    for route in range(2):
        cells = {}
        for port in range(banks):
            bank = port if route == 0 else banks - 1 - port
            address = list(range(200 + 5 * port, 205 + 5 * port))
            cells[f"sum{bank}"] = sum_cell(5 * bank, [20, 21, 22], address)
            if route:
                offset = list(range(400 + 5 * port, 405 + 5 * port))
                cells[f"sum{bank}"]["connections"]["A"] = offset
                product = sum_cell(bank, ["1", "0", "1"], offset)
                product["type"] = "$mul"
                cells[f"product{bank}"] = product
        cells["ram"] = memory_cell(
            [
                cell["connections"]["Y"]
                for cell in cells.values()
                if cell["type"] == "$add"
            ]
        )
        cells["ram"]["parameters"].update(
            ABITS=format(5, "032b"), SIZE=format(banks * 5, "032b")
        )
        models.append({"netnames": {}, "cells": cells})
    before = deepcopy(models)
    for model in models:
        constants = constant_arithmetic_bits(model)
        for bank in (2, 3):
            assert not constants.keys() & set(
                model["cells"][f"sum{bank}"]["connections"]["Y"]
            )
    gold, gate = models
    assert not canonical_memory_ports(
        gold, gate, gold["cells"]["ram"], gate["cells"]["ram"]
    )
    assert models == before


@pytest.mark.parametrize("stride", [3, 5])
def test_odd_stride_full_variable_bank_keeps_port_order(stride: int) -> None:
    """An odd product of a full-width bank has no invariant address bits."""
    models = []
    for route in range(2):
        product = sum_cell(stride, list(range(30, 35)), list(range(80, 85)))
        product["type"] = "$mul"
        cells = {
            f"sum{port}": sum_cell(
                port if route == 0 else 1 - port,
                product["connections"]["Y"],
                list(range(200 + 5 * port, 205 + 5 * port)),
            )
            for port in range(2)
        }
        cells["product"] = product
        cells["ram"] = memory_cell(
            [cells[f"sum{port}"]["connections"]["Y"] for port in range(2)]
        )
        cells["ram"]["parameters"].update(
            ABITS=format(5, "032b"), SIZE=format(32, "032b")
        )
        models.append({"netnames": {}, "cells": cells})
    before = deepcopy(models)
    assert all(not constant_arithmetic_bits(model) for model in models)
    gold, gate = models
    assert not canonical_memory_ports(
        gold, gate, gold["cells"]["ram"], gate["cells"]["ram"]
    )
    assert models == before


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("unknown", [False, True])
def test_constant_stride_product_signedness(signed: bool, unknown: bool) -> None:
    """Keep only invariant bits of signed, unsigned and variable stride products."""
    cell = sum_cell(0, ["1", "1"], list(range(20, 26)))
    cell["type"] = "$mul"
    cell["connections"]["A"] = ["0", 10 if unknown else "1"]
    cell["parameters"].update(
        A_SIGNED=str(int(signed)), B_SIGNED=str(int(signed)), A_WIDTH=format(2, "032b")
    )
    constants = constant_arithmetic_bits({"cells": {"product": cell}})
    if unknown:
        assert constants[20] == "0"
        factor = -1 if signed else 3
        for bit, constant in constants.items():
            assert all(
                str((operand * factor >> (bit - 20)) & 1) == constant
                for operand in (0, -2 if signed else 2)
            )
    else:
        # Signed -2 * -1 = 2; unsigned 2 * 3 = 6.
        value = sum(int(constants[20 + bit]) << bit for bit in range(6))
        assert value == (2 if signed else 6)


@pytest.mark.parametrize("stride", [6, 10])
def test_memory_ports_pair_on_variable_bank_stride(stride: int) -> None:
    """Fold a variable bank times an even, non-power-of-two stride before adding a row."""
    addresses: list[list[str | int]] = []
    for row in range(2):
        address: list[str | int] = [str(row)]
        address.extend(20 if (stride >> bit) & 1 else "0" for bit in range(1, 6))
        addresses.append(address)
    gold = {
        "netnames": {},
        "cells": {"ram": memory_cell(addresses)},
    }
    product = sum_cell(stride, [30], list(range(80, 86)))
    product["type"] = "$mul"
    cells = {
        f"sum{port}": sum_cell(
            1 - port,
            product["connections"]["Y"],
            list(range(200 + 6 * port, 206 + 6 * port)),
        )
        for port in range(2)
    }
    cells["product"] = product
    cells["ram"] = memory_cell(
        [cells[f"sum{port}"]["connections"]["Y"] for port in range(2)]
    )
    gate = {"netnames": {}, "cells": cells}
    for model in (gold, gate):
        model["cells"]["ram"]["parameters"].update(
            ABITS=format(6, "032b"), SIZE=format(2 * stride, "032b")
        )
    assert canonical_memory_ports(
        gold, gate, gold["cells"]["ram"], gate["cells"]["ram"]
    )
    data = [
        model["cells"]["ram"]["connections"]["RD_DATA"][::2] for model in (gold, gate)
    ]
    assert data[0] == list(reversed(data[1]))


@pytest.mark.parametrize("frontend", [0, 1])
@pytest.mark.parametrize("fault", ["none", "word", "port", "aggregate"])
def test_retry_memory_budget(frontend: int, fault: str) -> None:
    """Accept the inclusive limit, count port width and sum all remaining memories."""
    cell = memory_cell([[20, 21]])
    cell["parameters"]["SIZE"] = format(RETRY_MEMORY_BIT_LIMIT // 4, "032b")
    if fault == "word":
        cell["parameters"]["SIZE"] = format(RETRY_MEMORY_BIT_LIMIT // 4 + 1, "032b")
    if fault == "port":
        cell["parameters"]["RD_PORTS"] = format(2, "032b")
    cells = {"ram": cell}
    if fault == "aggregate":
        cells["second"] = deepcopy(cell)
        cells["second"]["parameters"].update(MEMID="\\second", SIZE=format(1, "032b"))
    models: tuple[dict[str, Any], dict[str, Any]] = ({"cells": {}}, {"cells": {}})
    models[frontend]["cells"] = cells
    before = deepcopy(models)
    mapped = frozenset(cell["parameters"]["MEMID"] for cell in cells.values())
    if fault == "none":
        check_retry_memory_budget(models, "budget", mapped)
    else:
        name = "second" if fault == "aggregate" else "packet_q"
        with pytest.raises(UnsupportedModelError, match=rf"{name}.*> .*retry limit"):
            check_retry_memory_budget(models, "budget", mapped)
    assert models == before


@pytest.mark.parametrize("frontend", [0, 1])
@pytest.mark.parametrize("difference", ["layout", "ports", "missing"])
def test_retry_memory_budget_names_mapping_reason(
    frontend: int, difference: str
) -> None:
    """A small unaligned retry must not mislabel another memory's mapping reason."""
    small = memory_cell([[20, 21]])
    small["parameters"].update(MEMID="\\a_unaligned", SIZE=format(1, "032b"))
    large = deepcopy(small)
    large["parameters"].update(
        MEMID="\\z_remaining", SIZE=format(RETRY_MEMORY_BIT_LIMIT // 4, "032b")
    )
    other = deepcopy(large)
    if difference == "layout":
        other["parameters"]["SIZE"] = format(1, "032b")
    elif difference == "ports":
        other["parameters"]["RD_PORTS"] = format(0, "032b")
    models = (
        {"cells": {"small": deepcopy(small)}},
        {"cells": {"small": deepcopy(small)}},
    )
    models[frontend]["cells"]["large"] = large
    if difference != "missing":
        models[1 - frontend]["cells"]["large"] = other
    before = deepcopy(models)
    with pytest.raises(UnsupportedModelError) as failure:
        check_retry_memory_budget(models, "budget", frozenset({"\\a_unaligned"}))
    message = str(failure.value)
    reader = ("slang", "native")[frontend]
    reason = {
        "layout": "memory layouts differ between readers",
        "ports": "memory port semantics differ between readers",
        "missing": "memory layout differs: array exists only in this reader",
    }[difference]
    assert f"{reader} memory \\z_remaining: {reason}" in message
    assert "unaligned ports" not in message
    assert f"{('native', 'slang')[frontend]} memory" not in message
    assert models == before


def test_retry_memory_budget_reports_both_readers() -> None:
    """Report both oversized readers and include memories after the crossing point."""
    small = memory_cell([[20, 21]])
    small["parameters"].update(MEMID="\\a_unaligned", SIZE=format(1, "032b"))
    large = deepcopy(small)
    large["parameters"].update(
        MEMID="\\z_remaining", SIZE=format(RETRY_MEMORY_BIT_LIMIT // 4, "032b")
    )
    tail = deepcopy(small)
    tail["parameters"]["MEMID"] = "\\zz_tail"
    models = tuple(
        {
            "cells": {
                "small": deepcopy(small),
                "large": deepcopy(large),
                "tail": deepcopy(tail),
            }
        }
        for _ in range(2)
    )
    models[1]["cells"]["large"]["parameters"]["WIDTH"] = format(4, "032b")
    before = deepcopy(models)
    with pytest.raises(UnsupportedModelError) as failure:
        check_retry_memory_budget(
            (models[0], models[1]), "budget", frozenset({"\\a_unaligned"})
        )
    message = str(failure.value)
    for reader, total in (("slang", 262152), ("native", 524296)):
        assert f"{reader} memory \\z_remaining: memory layouts differ" in message
        assert f"({total} total > {RETRY_MEMORY_BIT_LIMIT} retry limit)" in message
    assert models == before


@pytest.mark.parametrize("frontend", [0, 1])
def test_retry_memory_budget_counts_cells_with_the_same_memid(frontend: int) -> None:
    """Charge every remaining cell even when memory names are duplicated."""
    cell = memory_cell([[20, 21]])
    cell["parameters"]["SIZE"] = format(RETRY_MEMORY_BIT_LIMIT // 8 + 1, "032b")
    models: tuple[dict[str, Any], dict[str, Any]] = ({"cells": {}}, {"cells": {}})
    models[frontend]["cells"].update(first=cell, second=deepcopy(cell))
    before = deepcopy(models)
    reader = ("slang", "native")[frontend]
    with pytest.raises(UnsupportedModelError, match=rf"{reader} memory.*262152 total"):
        check_retry_memory_budget(models, "budget", frozenset({"\\packet_q"}))
    assert models == before


def test_sat_outcomes_leave_unfinished_comparisons_open(tmp_path: Path) -> None:
    """A timed-out or interrupted comparison is neither a pass nor a failure."""
    log = tmp_path / "sat.log"
    log.write_text(
        "Import proof-constraint: \\cmp_frost_observe_0 = 1'1\n"
        "SAT proof finished - no model found: SUCCESS!\n"
        "Import proof-constraint: \\cmp_frost_observe_1 = 1'1\n"
        "Interrupted SAT solver: TIMEOUT!\n"
        "Import proof-constraint: \\cmp_frost_observe_2 = 1'1\n"
        "SAT proof finished - model found: FAIL!\n"
        "Import proof-constraint: \\cmp_frost_observe_3 = 1'1\n"
    )
    assert sat_outcomes(log) == {
        "frost_observe_0": "pass",
        "frost_observe_1": "open",
        "frost_observe_2": "fail",
        "frost_observe_3": "open",
    }


def test_observation_groups_combine_large_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group a large family's ports by width once a cut has many ports."""
    monkeypatch.setattr(equivalence, "OBSERVATION_GROUP_THRESHOLD", 10)
    monkeypatch.setattr(equivalence, "OBSERVATION_FAMILY_MIN", 3)
    monkeypatch.setattr(equivalence, "OBSERVATION_GROUP_BITS", 4)
    small = {f"pin[{index}].I0": 1 for index in range(10)}
    assert equivalence.observation_groups(small) == [[name] for name in sorted(small)]
    widths = {
        **{f"lut[{index}].I0": 1 for index in range(9)},
        **{f"wide[{index}].D": 3 for index in range(4)},
        "state_a": 64,
        "state_b": 2,
    }
    groups = equivalence.observation_groups(widths)
    assert sorted(name for group in groups for name in group) == sorted(widths)
    assert [len(group) for group in groups if group[0].startswith("lut")] == [4, 4, 1]
    # A port wider than the group size stays on its own.
    assert [group for group in groups if group[0].startswith("wide")] == [
        [f"wide[{index}].D"] for index in range(4)
    ]
    assert ["state_a"] in groups and ["state_b"] in groups


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "pin"])
def test_grouped_observations_still_reject_one_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Prove grouped observations, and find a change to one port of a group.

    The Xilinx view's coherence_home observes thousands of single LUT pins;
    their families are compared in groups, which must still reject a single
    pin that the readers drive differently.
    """
    module = "pins"
    ports = ", ".join(f"output \\p[{index}].x " for index in range(24))
    body = "\n".join(
        f"assign \\p[{index}].x = a[{index}] & b[{index}];" for index in range(24)
    )
    source = f"module pins(input [23:0] a, b, {ports});\n{body}\nendmodule\n"
    faulty = source.replace(
        "assign \\p[13].x = a[13] & b[13];", "assign \\p[13].x = a[13] | b[13];"
    )
    elaborate_pair(
        tmp_path,
        module,
        {"slang": source, "native": faulty if fault == "pin" else source},
    )
    monkeypatch.setattr(equivalence, "OBSERVATION_GROUP_THRESHOLD", 16)
    monkeypatch.setattr(equivalence, "OBSERVATION_FAMILY_MIN", 4)
    monkeypatch.setattr(equivalence, "OBSERVATION_GROUP_BITS", 8)
    # Skip ordinary equivalence so the comparisons reach the SAT stage.
    monkeypatch.setattr(equivalence, "FRONTEND_EQUIV_SECONDS", 0)
    work = tmp_path / module
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
    observations = json.loads((work / "observations.json").read_text())
    assert sorted(len(group) for group in observations.values()) == [8, 8, 8]
    outcomes = sat_outcomes(work / "sat_fallback.log")
    if fault == "none":
        assert outcomes == dict.fromkeys(observations, "pass")
    else:
        (failed,) = [
            target for target, outcome in outcomes.items() if outcome == "fail"
        ]
        assert "p[13].x" in observations[failed]
        assert (work / "counterexample.json").exists()


def force_bit_level_stage(monkeypatch: pytest.MonkeyPatch, groups: int) -> None:
    """Send every comparison to the bit-level stage."""
    for name in (
        "FRONTEND_EQUIV_SECONDS",
        "FRONTEND_SAT_SECONDS",
        "SECOND_STAGE_WORD_SECONDS",
    ):
        monkeypatch.setattr(equivalence, name, 0)
    monkeypatch.setattr(equivalence, "BIT_LEVEL_GROUPS", groups)


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "offset"])
def test_bit_level_stage_proves_offset_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Prove the bit-level write cone and reject an incorrect offset.

    The masked DMA merge in coherence_home_engine selects a sector at run
    time. Word-level SAT keeps each variable shift whole. In this reduced
    example, bit-level mapping folds the offsets before ABC compares them.
    """
    module = "byte_write"
    source = """module byte_write(input upper, input [3:0] mask, input [31:0] wdata,
input [63:0] image, output reg [63:0] next, output wire echo);
assign echo = upper;
always @* begin
  next = image;
  for (integer b = 0; b < 4; b = b + 1)
    if (mask[b]) next[(upper ? 32 : 0) + 8 * b +: 8] = wdata[8 * b +: 8];
end
endmodule
"""
    elaborate_pair(
        tmp_path,
        module,
        {
            "slang": source,
            "native": source.replace("+ 8 * b", "+ 8 * b + 1")
            if fault == "offset"
            else source,
        },
    )
    force_bit_level_stage(monkeypatch, groups=1)
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven.*bit-level"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
    work = tmp_path / module
    assert json.loads((work / "observations.json").read_text()) == {
        "frost_observe_0": "echo",
        "frost_observe_1": "next",
    }
    for prefix in ("ok_", "cmp_"):
        assert sat_outcomes(work / "sat_bitlevel.log", prefix) == {
            "frost_observe_0": "pass"
        }
    assert sat_outcomes(work / "sat_bitlevel_1.log", "ok_") == {
        "frost_observe_1": "pass"
    }
    assert sat_outcomes(work / "sat_bitlevel_1.log") == {
        "frost_observe_1": "fail" if fault == "offset" else "pass"
    }


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "value", "skipped_partition"])
def test_bit_level_stage_proves_open_comparisons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Require both checks of the output in a trailing partial partition."""
    module = "m"
    source = """module m(input [7:0] a, b, output [7:0] oa, ob, oc);
  assign oa = a ^ b;
  assign ob = a & b;
  assign oc = a + b;
endmodule
"""
    elaborate_pair(
        tmp_path,
        module,
        {
            "slang": source,
            "native": source.replace("a + b;", "a + b + (a == 8'h3c);")
            if fault != "none"
            else source,
        },
    )
    force_bit_level_stage(monkeypatch, groups=2)
    work = tmp_path / module
    if fault == "skipped_partition":

        def drop_trailing_partition(*args: int) -> range:
            # Shorten the three-group partition loop to its full batch.
            if args == (0, 3, 2):
                start, stop, step = args
                return range(start, stop - stop % step, step)
            return range(*args)

        monkeypatch.setattr(
            equivalence, "range", drop_trailing_partition, raising=False
        )
        with pytest.raises(
            pytest.fail.Exception, match="bit-level stage skipped comparisons"
        ):
            prove(tmp_path, module, partitioned=True)
    elif fault == "value":
        with pytest.raises(pytest.fail.Exception, match="unproven.*bit-level"):
            prove(tmp_path, module, partitioned=True)
        assert (work / "counterexample.json").exists()
    else:
        prove(tmp_path, module, partitioned=True)

    assert json.loads((work / "observations.json").read_text()) == {
        "frost_observe_0": "oa",
        "frost_observe_1": "ob",
        "frost_observe_2": "oc",
    }
    for prefix in ("ok_", "cmp_"):
        assert sat_outcomes(work / "sat_bitlevel.log", prefix) == {
            "frost_observe_0": "pass",
            "frost_observe_1": "pass",
        }
    trailing = work / "sat_bitlevel_1.log"
    if fault == "skipped_partition":
        assert not trailing.exists()
        return
    assert sat_outcomes(trailing, "ok_") == {"frost_observe_2": "pass"}
    assert sat_outcomes(trailing) == {
        "frost_observe_2": "fail" if fault == "value" else "pass"
    }


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "sum"])
def test_packed_memory_relation_skips_removed_words(tmp_path: Path, fault: str) -> None:
    """Relate the flat words left after native optimization removes unread ones.

    dsp_tiled_multiplier_unsigned's adder tree clears and never reads some
    stage words; native read_verilog drops their registers, leaving gaps in
    its flat word numbering that the packed relation must accept.
    """
    module = "pipe_terms"
    source = """module pipe_terms(input clk, input [7:0] a, b, output [7:0] q);
logic [7:0] pipe [3][2];
always_ff @(posedge clk) begin
  pipe[0][0] <= a;
  pipe[0][1] <= b;
  pipe[1][0] <= pipe[0][0] + pipe[0][1];
  pipe[1][1] <= '0;
  pipe[2][0] <= pipe[1][0];
  pipe[2][1] <= '0;
end
assign q = pipe[2][0];
endmodule
"""
    elaborate_pair(
        tmp_path,
        module,
        {
            "slang": source,
            "native": source.replace("+ pipe[0][1]", "- pipe[0][1]")
            if fault == "sum"
            else source,
        },
    )
    if fault == "sum":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        # Native words 0, 1, 2 and 4 remain; all four pair with slang's.
        assert len(model["ports"]["frost_state_d_0"]["bits"]) == 32
        assert "frost_state_d_32" not in model["ports"]


@pytest.mark.synthesis
@pytest.mark.parametrize("declaration", ["implicit", "explicit"])
def test_two_state_registers_state_their_initial_value(
    tmp_path: Path, declaration: str
) -> None:
    """Slang applies a two-state register's zero initial value; native Yosys does not.

    IEEE 1800 starts bit and two-state enum variables at zero. The register
    initializers in reservation_station state that value for both readers.
    """
    module = "two_state"
    initial = " = 3'd0" if declaration == "explicit" else ""
    source = f"""module two_state(input clk, input [2:0] d, output [2:0] q);
bit [2:0] r{initial};
always_ff @(posedge clk) r <= d;
assign q = r;
endmodule
"""
    elaborate_pair(tmp_path, module, {"slang": source, "native": source})
    if declaration == "implicit":
        with pytest.raises(UnsupportedModelError, match="different initialization"):
            prove(tmp_path, module, partitioned=True)
    else:
        prove(tmp_path, module, partitioned=True)


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "live"])
def test_dead_write_port_keeps_memory_symbolic(tmp_path: Path, fault: str) -> None:
    """Ignore a write port that never writes, and reject one that does.

    In the 37-bit view, sdp_packed_tag_uram's last two write granules are
    never enabled. Native read_verilog kept them as a separate port with an
    undefined address; slang merged them into the live port. The differing
    port counts left 2 x 8192 72-bit rows to explicit mapping.
    """
    module = "dead_port"
    source = """module dead_port(input clk, write, input [3:0] addr, other,
input [7:0] data, output [7:0] q);
reg [7:0] ram [16];
always @(posedge clk) if (write) ram[addr] <= data;
assign q = ram[addr];
endmodule
"""
    # The native copy gets a second write port: never enabled, or live.
    enable = "write" if fault == "live" else "1'b0"
    extra = f"wire never = {enable};\n"
    extra += "always @(posedge clk) if (never) ram[other] <= ~data;\n"
    elaborate_pair(
        tmp_path,
        module,
        {"slang": source, "native": source.replace("assign q", extra + "assign q")},
    )
    if fault == "live":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        assert not any(cell["type"] == "$mem_v2" for cell in model["cells"].values())
        assert "frost_state_q" not in model["ports"]
        assert any(name.startswith("frost_memory_") for name in model["ports"])


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "slot"])
def test_indexed_read_port_keeps_slot_ports_aligned(tmp_path: Path, fault: str) -> None:
    """Pair constant-index reads beside a read indexed by another memory's word.

    The readers order the constant-index ports differently, and the indexed
    port's address is unnamed internal logic in both, as in
    coherence_dma_ingress.
    """
    module = "slot_reads"
    source = """module slot_reads(input logic clk, we, input logic [1:0] wa, head,
input logic [7:0] wd, output logic [7:0] q0, q1, q2, q3, qd);
  logic [7:0] packet_q [4];
  logic [1:0] queue_q [4];
  logic [7:0] slot_data [4];
  always_ff @(posedge clk) if (we) begin
    packet_q[wa] <= wd;
    queue_q[wa] <= wa + 2'd1;
  end
  assign qd = packet_q[queue_q[head]];
  for (genvar s = 0; s < 4; s++) begin : gen_slot
    logic [7:0] request;
    assign request = packet_q[s];
    assign slot_data[s] = request;
  end
  assign q0 = slot_data[0];
  assign q1 = slot_data[1];
  assign q2 = slot_data[2];
  assign q3 = slot_data[3];
endmodule
"""
    native = source
    if fault == "slot":
        native = source.replace("packet_q[s]", "packet_q[3 - s]")
    elaborate_pair(tmp_path, module, {"slang": source, "native": native})
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
        models = json.loads((tmp_path / module / "transition.json").read_text())
        for model in models["modules"].values():
            # Both arrays stay symbolic: five packet reads and one queue read.
            reads = [
                port
                for name, port in model["ports"].items()
                if name.startswith("frost_memory_") and name.endswith("_read")
            ]
            assert sorted(len(port["bits"]) for port in reads) == [2, 40]
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "index"])
def test_memory_address_widths_differ_between_readers(
    tmp_path: Path, fault: str
) -> None:
    """Keep a memory symbolic when the readers size its address ports differently.

    Native read_verilog sizes the ports from the index expression and zero
    fills a size cast; slang uses the array depth. axi_behavioral_memory's
    2^24-word array has 30 and 24 address bits, and mapping it exhausted the
    memory limit.
    """
    module = "cast_index"
    source = """module cast_index(input logic clk, input logic [7:0] a, d,
input logic [3:0] ra, output logic [7:0] q);
  logic [7:0] mem [16];
  always_ff @(posedge clk) mem[4'(a + 8'd1)] <= d;
  assign q = mem[ra];
endmodule
"""
    native = source.replace("8'd1", "8'd2") if fault == "index" else source
    elaborate_pair(tmp_path, module, {"slang": source, "native": native})
    if fault == "index":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        assert "frost_state_q" not in model["ports"]
        assert any(name.startswith("frost_memory_") for name in model["ports"])


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "shift"])
def test_whole_array_register_relates_to_native_words(
    tmp_path: Path, fault: str
) -> None:
    """Relate an array register that slang keeps as one vector to native's words.

    async_fifo assigns its two-entry skid array whole. slang makes one
    136-bit register, element 0 in the upper half; native read_verilog makes
    one register per element. Pairing by name alone left element 1 unpaired.
    """
    module = "skid"
    source = """module skid(input logic clk, pop, push, input logic [7:0] d,
output logic [7:0] q);
  logic [7:0] data_q [2];
  logic [7:0] data_n [2];
  always_comb begin
    data_n = data_q;
    if (pop) data_n[0] = data_q[1];
    if (push) data_n[1] = d;
  end
  always_ff @(posedge clk) data_q <= data_n;
  assign q = data_q[0];
endmodule
"""
    native = source.replace("= data_q[1]", "= d") if fault == "shift" else source
    elaborate_pair(tmp_path, module, {"slang": source, "native": native})
    if fault == "shift":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        # Both elements pair; neither reader keeps independent state.
        assert len(model["ports"]["frost_state_d_0"]["bits"]) == 16
        assert len(model["ports"]["frost_state_q"]["bits"]) == 16


CRC_SOURCE = """module crc_step(input logic clk, go, input logic [31:0] word,
output logic [31:0] q);
  function automatic logic [31:0] crc32_byte(input logic [31:0] seed, input logic [7:0] data);
    logic [31:0] value;
    value = seed;
    for (int b = 0; b < 8; b++)
      value = (value >> 1) ^ ((value[0] ^ data[b]) ? 32'hedb88320 : 32'h0);
    crc32_byte = value;
  endfunction
  function automatic logic [31:0] crc32_advance(input logic [31:0] seed,
                                               input int unsigned count);
    logic [31:0] value;
    value = seed;
    for (int step = 0; step < 8; step++) if (step < count) value = crc32_byte(value, 8'h00);
    crc32_advance = value;
  endfunction
  logic [31:0] crc, next_crc;
  always_comb begin
    next_crc = crc;
    if (go) next_crc = crc32_advance(crc, 8) ^ word;
  end
  always_ff @(posedge clk) crc <= next_crc;
  assign q = crc;
endmodule
"""


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "polynomial"])
def test_bit_level_stage_refines_undefined_function_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Prove a CRC chain that native read_verilog interleaves with undefined values.

    Native read_verilog makes each function result inside the calling branch
    undefined outside it, so its CRC chain shares no structure with slang's
    and SAT on the combined comparison does not finish. eth10g_mac_rx and
    nic_pause_rx_wire update their CRCs this way. The second stage compares
    the values of a refined gate and checks undefined bits apart, at word
    level.
    """
    module = "crc_step"
    native = CRC_SOURCE
    if fault == "polynomial":
        native = CRC_SOURCE.replace("32'hedb88320", "32'hedb88321")
    elaborate_pair(tmp_path, module, {"slang": CRC_SOURCE, "native": native})
    monkeypatch.setattr(equivalence, "FRONTEND_EQUIV_SECONDS", 0)
    if fault == "polynomial":
        # Word-level SAT finds the different polynomial's counterexample.
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    monkeypatch.setattr(equivalence, "FRONTEND_SAT_SECONDS", 0)
    # Without the refinement, this stage runs to its limit.
    monkeypatch.setattr(equivalence, "SECOND_STAGE_SECONDS", 120)
    prove(tmp_path, module, partitioned=True)
    log = (tmp_path / module / "sat_second.log").read_text()
    assert "Import proof-constraint: \\ok_" in log
    assert not (tmp_path / module / "sat_bitlevel.log").exists()


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "undefined"])
def test_bit_level_stage_rejects_undefined_gate_bits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Reject a gate bit that is undefined where gold is defined.

    Refining the gate's undefined mux input to its other input would match
    gold here, so only the separate undefined-bit check can fail.
    """
    module = "leak"
    gold = """module leak(input logic go, keep, input logic [7:0] a, b,
output logic [7:0] y);
  always_comb begin
    if (go) y = a;
    else y = b;
  end
endmodule
"""
    gate = gold
    if fault == "undefined":
        gate = gold.replace("else y = b;", "else if (keep) y = b;\n    else y = 'x;")
    elaborate_pair(tmp_path, module, {"slang": gold, "native": gate})
    monkeypatch.setattr(equivalence, "FRONTEND_EQUIV_SECONDS", 0)
    monkeypatch.setattr(equivalence, "FRONTEND_SAT_SECONDS", 0)
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
        return
    with pytest.raises(pytest.fail.Exception, match="unproven.*second-stage"):
        prove(tmp_path, module, partitioned=True)
    log = (tmp_path / module / "sat_second.log").read_text()
    assert "Import proof-constraint: \\ok_frost_observe_0 = " in log
    assert "SAT proof finished - model found: FAIL!" in log
    assert (tmp_path / module / "counterexample.json").exists()


def write_memory(enables: list[list[str | int]], continuation: str) -> dict[str, Any]:
    """Return a 4 x 2 $mem_v2 cell with one asynchronous read and these writes."""
    count, width = len(enables), 2
    bits = iter(range(100, 1000))

    def take(size: int) -> list[str | int]:
        return [next(bits) for _ in range(size)]

    def number(value: int) -> str:
        return format(value, "032b")

    return {
        "hide_name": 1,
        "type": "$mem_v2",
        "attributes": {},
        "parameters": {
            "MEMID": "\\ram",
            "WIDTH": number(width),
            "SIZE": number(4),
            "ABITS": number(2),
            "OFFSET": number(0),
            "INIT": "x" * 4 * width,
            "RD_PORTS": number(1),
            "RD_CLK_ENABLE": "0",
            "RD_CLK_POLARITY": "0",
            "RD_CE_OVER_SRST": "0",
            "RD_WIDE_CONTINUATION": "0",
            "RD_TRANSPARENCY_MASK": "0" * count,
            "RD_COLLISION_X_MASK": "0" * count,
            "RD_ARST_VALUE": "x" * width,
            "RD_SRST_VALUE": "x" * width,
            "RD_INIT_VALUE": "x" * width,
            "WR_PORTS": number(count),
            "WR_CLK_ENABLE": "1" * count,
            "WR_CLK_POLARITY": "1" * count,
            "WR_PRIORITY_MASK": "0" * count * count,
            "WR_WIDE_CONTINUATION": continuation,
        },
        "port_directions": {"RD_DATA": "output"},
        "connections": {
            "RD_ADDR": take(2),
            "RD_DATA": take(width),
            "RD_EN": ["1"],
            "RD_CLK": ["x"],
            "RD_ARST": ["0"],
            "RD_SRST": ["0"],
            "WR_ADDR": take(2 * count),
            "WR_DATA": take(width * count),
            "WR_EN": [bit for enable in enables for bit in enable],
            "WR_CLK": [7] * count,
        },
    }


@pytest.mark.parametrize("continuation", ["1110", "0000"])
def test_dead_part_of_a_wide_write_stays(continuation: str) -> None:
    """Keep the dead parts of a wide write, whose places set the live parts' addresses."""
    enables: list[list[str | int]] = [[5, 5], ["0", "0"], [7, 7], ["0", "0"]]
    cell = write_memory(enables, continuation)
    original = deepcopy(cell)
    drop_dead_write_ports(cell)
    if continuation == "0000":
        assert int(cell["parameters"]["WR_PORTS"], 2) == 2
        assert cell["connections"]["WR_EN"] == [5, 5, 7, 7]
    else:
        assert cell == original


def test_unabstracted_memories_keep_their_ports() -> None:
    """Map a memory the abstraction does not take with its original ports."""
    gold = {
        "ports": {},
        "netnames": {},
        "cells": {"ram": write_memory([[5, 5], ["0", "0"]], "00")},
    }
    gate = deepcopy(gold)
    gate["cells"]["ram"]["parameters"]["RD_CLK_POLARITY"] = "1"
    originals = deepcopy((gold, gate))
    assert abstract_memories(gold, gate) == {}
    assert (gold, gate) == originals


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "observer"])
def test_second_stage_does_not_refine_undefined_observers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Compare a gate that tests for an undefined value without refining it.

    Giving the undefined constant in s === 1'bx the value 0 would turn the
    test into s == 0 and match gold, although the gate always selects b.
    """
    module = "observer"
    gold = """module observer(input logic s, input logic [7:0] a, b,
output logic [7:0] y);
  assign y = (s == 1'b0) ? a : b;
endmodule
"""
    constant = "1'bx" if fault == "observer" else "1'b0"
    gate = gold.replace("(s == 1'b0)", f"(s === {constant})")
    elaborate_pair(tmp_path, module, {"slang": gold, "native": gate})
    monkeypatch.setattr(equivalence, "FRONTEND_EQUIV_SECONDS", 0)
    monkeypatch.setattr(equivalence, "FRONTEND_SAT_SECONDS", 0)
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
        return
    with pytest.raises(pytest.fail.Exception, match="unproven.*second-stage"):
        prove(tmp_path, module, partitioned=True)
    log = (tmp_path / module / "sat_second.log").read_text()
    assert "setundef" not in (tmp_path / module / "sat_second.ys").read_text()
    assert "SAT proof finished - model found: FAIL!" in log


PACKED_ARRAY_SOURCE = """module banks(input logic clk, we, input logic [1:0] bank,
input logic [2:0] widx, ridx0, ridx1, input logic [7:0] wdata,
output logic [7:0] q0, q1);
  logic [7:0] mem [2][8];
  always_ff @(posedge clk)
    for (int w = 0; w < 2; w++)
      if (we && bank[w]) mem[w][widx] <= wdata;
  assign q0 = mem[0][ridx0];
  assign q1 = mem[1][ridx1];
endmodule
"""


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "element"])
def test_packed_array_memory_relates_to_native_words(
    tmp_path: Path, fault: str
) -> None:
    """Unpack slang's word per outer index and keep the memory symbolic.

    slang stores mem[w] as one 64-bit word and selects each element with
    $bmux and $demux; native read_verilog stores 16 bytes. fetch_provider's
    direct-mapped arrays hold 256 elements per word, which the check pass and
    explicit mapping could not finish. A read of the wrong element fails.
    """
    module = "banks"
    native = PACKED_ARRAY_SOURCE
    if fault == "element":
        native = native.replace("mem[1][ridx1]", "mem[1][ridx1 ^ 3'd1]")
    elaborate_pair(tmp_path, module, {"slang": PACKED_ARRAY_SOURCE, "native": native})
    if fault == "element":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        assert not any(cell["type"] == "$mem_v2" for cell in model["cells"].values())
        assert "frost_state_q" not in model["ports"]
        assert any(name.startswith("frost_memory_") for name in model["ports"])


BANK_READS_SOURCE = """module bank_reads(input logic clk, we, input logic [3:0] bank,
input logic [2:0] widx, ridx0, ridx1, input logic [7:0] wdata,
output logic [31:0] q);
  logic [7:0] mem [4][8];
  always_ff @(posedge clk)
    for (int w = 0; w < 4; w++)
      if (we && bank[w]) mem[w][widx] <= wdata;
  assign q[7:0] = mem[0][ridx1];
  assign q[15:8] = mem[1][ridx0];
  assign q[23:16] = mem[2][ridx0];
  assign q[31:24] = mem[3][ridx0];
endmodule
"""


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "index"])
@pytest.mark.parametrize("depth", [3, 8, 2048])
def test_bank_reads_pair_without_names(tmp_path: Path, fault: str, depth: int) -> None:
    """Pair each bank's read of a packed array that the readers list differently.

    As in fetch_provider's direct_data_q, no address bit has a name in both
    readers: slang's element bits come from the logic that unpacking adds,
    and native read_verilog sums the bank's offset and the index. Native
    lists the reads in reverse. Power-of-two banks stay symbolic, including
    one above the retry budget. A non-power-of-two packed layout maps in the
    first attempt. A read at the wrong index fails in either layout.
    """
    module = "bank_reads"
    source = BANK_READS_SOURCE.replace("[4][8]", f"[4][{depth}]").replace(
        "[2:0]", f"[{(depth - 1).bit_length() - 1}:0]"
    )
    assigns = [line for line in source.splitlines(keepends=True) if "assign" in line]
    native = source.replace("".join(assigns), "".join(reversed(assigns)))
    assert len(assigns) == 4 and native != source
    if fault == "index":
        native = native.replace("mem[2][ridx0]", "mem[2][ridx1]")
    if depth == 3:
        # Keep every index in range: native's flattened out-of-range write
        # would otherwise reach the following bank, unlike slang's layout.
        for index in ("widx", "ridx0", "ridx1"):
            source = source.replace(f"[{index}]", f"[{index} % {depth}]")
            native = native.replace(f"[{index}]", f"[{index} % {depth}]")
    elaborate_pair(tmp_path, module, {"slang": source, "native": native})
    if fault == "index":
        if depth == 2048:
            with pytest.raises(
                UnsupportedModelError, match="refusing whole-memory retry"
            ):
                prove(tmp_path, module, partitioned=True)
            assert (tmp_path / f"{module}.abstracted" / "counterexample.json").exists()
            return
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
        return
    prove(tmp_path, module, partitioned=True)
    assert not (tmp_path / f"{module}.abstracted").exists()
    models = json.loads((tmp_path / module / "transition.json").read_text())
    for model in models["modules"].values():
        if depth == 3:
            assert len(model["ports"]["frost_state_q"]["bits"]) == 4 * depth * 8
            continue
        assert "frost_state_q" not in model["ports"]
        reads = [
            port
            for name, port in model["ports"].items()
            if name.startswith("frost_memory_") and name.endswith("_read")
        ]
        assert [len(port["bits"]) for port in reads] == [32]


def packed_memory_module(gated: bool) -> dict[str, Any]:
    """Return a memory that slang's element reads and writes would build.

    Two 8-bit words hold four 2-bit elements each. Each read selects one
    element, and each write enables one with a $demux, optionally gated by a
    $mux. The write data differs in every slot, so the slot's own bits count.
    """
    widths = {"clk": 1, "ra": 1, "rs": 2, "wa": 1, "ws": 2, "en": 2, "go": 1, "wd": 8}
    ports: dict[str, dict[str, Any]] = {}
    netnames: dict[str, dict[str, Any]] = {}
    bits: dict[str, list[str | int]] = {}
    next_bit = 2
    for name, width in [*widths.items(), ("q", 2)]:
        bits[name] = list(range(next_bit, next_bit + width))
        next_bit += width
        direction = "output" if name == "q" else "input"
        ports[name] = {"direction": direction, "bits": bits[name]}
        netnames[name] = {"hide_name": 0, "bits": bits[name], "attributes": {}}
    data, slots, enable = (
        list(range(next_bit + offset, next_bit + offset + 8)) for offset in (0, 8, 16)
    )

    def cell(kind: str, connections: dict[str, Any], **params: str) -> dict[str, Any]:
        return {
            "hide_name": 1,
            "type": kind,
            "parameters": params,
            "attributes": {},
            "port_directions": {
                port: "output" if port in ("Y", "RD_DATA") else "input"
                for port in connections
            },
            "connections": connections,
        }

    cells = {
        "read": cell(
            "$bmux",
            {"A": data, "S": bits["rs"], "Y": bits["q"]},
            WIDTH=format(2, "032b"),
            S_WIDTH=format(2, "032b"),
        ),
        "slot": cell(
            "$demux",
            {"A": bits["en"], "S": bits["ws"], "Y": slots},
            WIDTH=format(2, "032b"),
            S_WIDTH=format(2, "032b"),
        ),
        "ram": cell(
            "$mem_v2",
            {
                "RD_ADDR": bits["ra"],
                "RD_DATA": data,
                "RD_EN": ["1"],
                "RD_CLK": ["x"],
                "RD_ARST": ["0"],
                "RD_SRST": ["0"],
                "WR_ADDR": bits["wa"],
                "WR_DATA": bits["wd"],
                "WR_EN": enable if gated else slots,
                "WR_CLK": bits["clk"],
            },
            MEMID="\\ram",
            WIDTH=format(8, "032b"),
            SIZE=format(2, "032b"),
            ABITS=format(1, "032b"),
            OFFSET=format(0, "032b"),
            INIT="0" * 16,
            RD_PORTS=format(1, "032b"),
            RD_CLK_ENABLE="0",
            RD_CLK_POLARITY="0",
            RD_CE_OVER_SRST="0",
            RD_WIDE_CONTINUATION="0",
            RD_TRANSPARENCY_MASK="0",
            RD_COLLISION_X_MASK="0",
            RD_ARST_VALUE="x" * 8,
            RD_SRST_VALUE="x" * 8,
            RD_INIT_VALUE="x" * 8,
            WR_PORTS=format(1, "032b"),
            WR_CLK_ENABLE="1",
            WR_CLK_POLARITY="1",
            WR_PRIORITY_MASK="0",
            WR_WIDE_CONTINUATION="0",
        ),
    }
    if gated:
        cells["gate"] = cell(
            "$mux",
            {"A": ["0"] * 8, "B": slots, "S": bits["go"], "Y": enable},
            WIDTH=format(8, "032b"),
        )
    return {"attributes": {}, "ports": ports, "cells": cells, "netnames": netnames}


@pytest.mark.synthesis
@pytest.mark.parametrize("variant", ["gated", "direct", "fault"])
def test_unpacked_memory_keeps_every_read(tmp_path: Path, variant: str) -> None:
    """Prove the unpacked memory returns the packed memory's reads.

    A bounded check over six cycles compares the two from equal contents for
    any write and read sequence. The fault reverses the read port's element
    order, which a write and a read of different elements expose.
    """
    packed = packed_memory_module(gated=variant != "direct")
    flat = deepcopy(packed)
    assert unpack_memories(flat) == 1
    memory = flat["cells"]["ram"]
    assert int(memory["parameters"]["WIDTH"], 2) == 2
    assert int(memory["parameters"]["SIZE"], 2) == 8
    if variant == "fault":
        reversal = next(
            cell for cell in flat["cells"].values() if cell["type"] == "$not"
        )
        memory["connections"]["RD_ADDR"][:2] = reversal["connections"]["A"]
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"modules": {"packed": packed, "flat": flat}}))
    status, tail = run_yosys(
        tmp_path,
        "bounded",
        [
            f"read_json {models}",
            "memory_map",
            "opt_clean",
            "miter -equiv -flatten -make_assert packed flat miter",
            "hierarchy -top miter",
            "sat -verify -prove-asserts -seq 6 -set-init-zero -show-inputs miter",
        ],
        tmp_path,
        LOWERING_SECONDS,
    )
    log = (tmp_path / "bounded.log").read_text()
    if variant == "fault":
        assert status != 0 and "SAT proof finished - model found: FAIL!" in log, tail
    else:
        assert status == 0 and "SAT proof finished - no model found: SUCCESS!" in log, (
            tail
        )


PORT_ORDER_SOURCE = """module order(input logic clk, input logic [1:0] we,
input logic [1:0][1:0] wrow, input logic [1:0][1:0] rrow, input logic [7:0] wdata,
output logic [1:0][7:0] rd, output logic [1:0][7:0] nx);
  logic [7:0] ring_q[2][4];
  for (genvar b = 0; b < 2; b++) begin : gen_bank
    assign rd[b] = ring_q[b][rrow[b]];
    assign nx[b] = ring_q[b][2'(rrow[b] + 2'd1)];
    always_ff @(posedge clk) if (we[b]) ring_q[b][wrow[b]] <= wdata;
  end
endmodule
"""


@pytest.mark.synthesis
@pytest.mark.parametrize("fault", ["none", "row"])
def test_unaligned_memory_ports_retry_with_mapping(tmp_path: Path, fault: str) -> None:
    """Map a memory whose unaligned read ports the readers list differently.

    slang lists each bank's row and next-row reads together; native
    read_verilog lists all row reads, then all next-row reads. Paired in
    order, they differ. The proof runs again with the memory mapped to
    explicit state, which still rejects a read of the wrong row.
    """
    module = "order"
    native = PORT_ORDER_SOURCE
    if fault == "row":
        native = native.replace("rrow[b] + 2'd1", "rrow[b] + 2'd2")
    elaborate_pair(tmp_path, module, {"slang": PORT_ORDER_SOURCE, "native": native})
    if fault == "row":
        with pytest.raises(pytest.fail.Exception, match="unproven"):
            prove(tmp_path, module, partitioned=True)
    else:
        prove(tmp_path, module, partitioned=True)
        models = json.loads((tmp_path / module / "transition.json").read_text())
        for model in models["modules"].values():
            assert not any(name.startswith("frost_memory_") for name in model["ports"])
    # The first attempt abstracted the memory and found its ports paired wrongly.
    first = tmp_path / (module + ".abstracted")
    assert (first / "counterexample.json").exists()


@pytest.mark.synthesis
def test_large_unaligned_memory_fails_before_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse a real 65,536-bit misaligned memory before starting memory_map."""
    module = "order"
    source = (
        PORT_ORDER_SOURCE.replace("[7:0]", "[127:0]")
        .replace("[1:0][1:0]", "[1:0][7:0]")
        .replace("[2][4]", "[2][256]")
        .replace("2'(rrow[b] + 2'd1)", "8'(rrow[b] + 8'd1)")
    )
    elaborate_pair(tmp_path, module, {"slang": source, "native": source})
    original = equivalence.lower_remaining_memories

    def forbid_expansion(
        model: dict[str, Any], work: Path, frontend: str, name: str
    ) -> dict[str, Any]:
        # A removed guard must fail this test without expanding the large array.
        assert not any(cell["type"] == "$mem_v2" for cell in model["cells"].values())
        return original(model, work, frontend, name)

    monkeypatch.setattr(equivalence, "lower_remaining_memories", forbid_expansion)
    with pytest.raises(
        UnsupportedModelError,
        match=r"refusing whole-memory retry.*ring_q.*unaligned ports.*262144 retry limit",
    ):
        prove(tmp_path, module, partitioned=True)
    first = tmp_path / (module + ".abstracted")
    assert (first / "counterexample.json").exists()
    for frontend in ("slang", "native"):
        assert not (tmp_path / module / f"memory_{frontend}.ys").exists()
    assert equivalence.DEADLINE is None


@pytest.mark.synthesis
def test_load_cut_checks_mapped_netlist_once(tmp_path: Path) -> None:
    """Run check -assert once after lowering instead of duplicating it before memory_share."""
    module = "check_once"
    source = "module check_once(input logic a, output logic y);\n  assign y = a;\nendmodule\n"
    elaborate_pair(tmp_path, module, {"slang": source, "native": source})
    prove(tmp_path, module, partitioned=True)
    for frontend in ("slang", "native"):
        commands = (tmp_path / module / f"map_{frontend}.ys").read_text().splitlines()
        assert commands.count("check -assert") == 1
        assert commands[-2] == "check -assert"


def test_unpack_memories_ignores_synthesized_cells() -> None:
    """Do not let a synthesized $bmux unpack a memory whose RD_DATA feeds WR_DATA."""
    module = packed_memory_module(gated=False)
    dst_ram = module["cells"]["ram"]
    mid_bits = list(range(200, 208))
    src_en = list(range(208, 216))
    dst_ram["connections"]["WR_DATA"] = mid_bits
    src_ports = module["ports"]
    # Reorder cells so dst_ram is unpacked before src_ram is visited.
    reordered = {
        "read": module["cells"]["read"],
        "slot": module["cells"]["slot"],
        "src_slot": {
            "hide_name": 1,
            "type": "$demux",
            "parameters": dict(module["cells"]["slot"]["parameters"]),
            "attributes": {},
            "port_directions": {"A": "input", "S": "input", "Y": "output"},
            "connections": {
                "A": src_ports["en"]["bits"],
                "S": src_ports["ws"]["bits"],
                "Y": src_en,
            },
        },
        "ram": dst_ram,
        "src_ram": {
            "hide_name": 1,
            "type": "$mem_v2",
            "parameters": {
                **dst_ram["parameters"],
                "MEMID": "\\src_ram",
            },
            "attributes": {},
            "port_directions": {"RD_DATA": "output"},
            "connections": {
                "RD_ADDR": src_ports["ra"]["bits"],
                "RD_DATA": mid_bits,
                "RD_EN": ["1"],
                "RD_CLK": ["x"],
                "RD_ARST": ["0"],
                "RD_SRST": ["0"],
                "WR_ADDR": src_ports["wa"]["bits"],
                "WR_DATA": src_ports["wd"]["bits"],
                "WR_EN": src_en,
                "WR_CLK": src_ports["clk"]["bits"],
            },
        },
    }
    module["cells"] = reordered
    assert unpack_memories(module) == 1
    assert int(module["cells"]["src_ram"]["parameters"]["WIDTH"], 2) == 8
    assert any(
        name.startswith("$frost_unpack$") and cell["type"] == "$bmux"
        for name, cell in module["cells"].items()
    )


def test_run_yosys_fails_when_deadline_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not grant 1 s to run_yosys when DEADLINE has already passed."""
    monkeypatch.setattr(equivalence, "DEADLINE", time.monotonic() - 1.0)
    with pytest.raises(pytest.fail.Exception, match="deadline"):
        run_yosys(tmp_path, "expired", ["help"], tmp_path, 60)
    log = (tmp_path / "expired.log").read_text()
    assert "deadline" in log.lower()
    assert "End of script." not in log


@pytest.mark.synthesis
def test_retry_stops_when_prove_deadline_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not launch a partitioned retry once PROVE_SECONDS has already elapsed."""
    module = "order"
    elaborate_pair(
        tmp_path, module, {"slang": PORT_ORDER_SOURCE, "native": PORT_ORDER_SOURCE}
    )
    monkeypatch.setattr(equivalence, "PROVE_SECONDS", 0)
    with pytest.raises(pytest.fail.Exception):
        prove(tmp_path, module, partitioned=True)
    assert not (tmp_path / (module + ".abstracted")).exists()


@pytest.mark.synthesis
@pytest.mark.parametrize("cell_kind", ["div", "shiftx", "pmux"])
@pytest.mark.parametrize("fault", ["none", "defined_vs_x", "value"])
def test_second_stage_rejects_mismatches_with_x_producing_cells(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cell_kind: str,
    fault: str,
) -> None:
    """Cells outside UNDEFINED_OBSERVERS that can produce x cannot hide a mismatch.

    $div (division by zero), $shiftx (out-of-range slice), and $pmux
    (overlapping parallel_case selects) are monotonic under Yosys xprop, so
    second-stage refinement remains sound: equivalent cuts pass while both
    value mismatches and gate-x vs gold-defined cases fail.
    """
    module = f"xcell_{cell_kind}"
    if cell_kind == "div":
        base = (
            "module xcell_div(input logic [1:0] sel, input logic [3:0] a, b, "
            "output logic [3:0] y);\n"
            "  assign y = a / b;\n"
            "endmodule\n"
        )
        gold_src = (
            base.replace("a / b", "(b == 4'd0) ? 4'd0 : (a / b)")
            if fault == "defined_vs_x"
            else base
        )
        gate_src = base.replace("a / b", "(a / b) ^ 4'h1") if fault == "value" else base
    elif cell_kind == "shiftx":
        base = (
            "module xcell_shiftx(input logic [1:0] sel, input logic [3:0] a, b, "
            "output logic [3:0] y);\n"
            "  assign y = a[sel +: 4];\n"
            "endmodule\n"
        )
        gold_src = (
            base.replace("a[sel +: 4]", "(sel == 2'd0) ? a : 4'h0")
            if fault == "defined_vs_x"
            else base
        )
        gate_src = (
            base.replace("a[sel +: 4]", "a[sel +: 4] ^ 4'h1")
            if fault == "value"
            else base
        )
    else:
        base = (
            "module xcell_pmux(input logic [1:0] sel, input logic [3:0] a, b, "
            "output logic [3:0] y);\n"
            "  always_comb begin\n"
            "    y = 4'h0;\n"
            "    (* parallel_case *)\n"
            "    case (1'b1)\n"
            "      sel[0]: y = a;\n"
            "      sel[1]: y = b;\n"
            "    endcase\n"
            "  end\n"
            "endmodule\n"
        )
        gold_src = (
            "module xcell_pmux(input logic [1:0] sel, input logic [3:0] a, b, "
            "output logic [3:0] y);\n"
            "  always_comb begin\n"
            "    if (sel[0]) y = a;\n"
            "    else if (sel[1]) y = b;\n"
            "    else y = 4'h0;\n"
            "  end\n"
            "endmodule\n"
            if fault == "defined_vs_x"
            else base
        )
        gate_src = (
            base.replace("sel[1]: y = b;", "sel[1]: y = ~b;")
            if fault == "value"
            else base
        )
    elaborate_pair(tmp_path, module, {"slang": gold_src, "native": gate_src})
    monkeypatch.setattr(equivalence, "FRONTEND_EQUIV_SECONDS", 0)
    monkeypatch.setattr(equivalence, "FRONTEND_SAT_SECONDS", 0)
    if fault == "none":
        prove(tmp_path, module, partitioned=True)
    else:
        with pytest.raises(pytest.fail.Exception, match="unproven.*second-stage"):
            prove(tmp_path, module, partitioned=True)
        assert (tmp_path / module / "counterexample.json").exists()
    second_ys = (tmp_path / module / "sat_second.ys").read_text()
    assert "setundef -zero gate_refined" in second_ys
    gate_model = json.loads((tmp_path / module / "native.json").read_text())["modules"][
        "frost_equiv_cut"
    ]
    assert any(cell["type"] == f"${cell_kind}" for cell in gate_model["cells"].values())
    assert f"${cell_kind}" not in equivalence.UNDEFINED_OBSERVERS


def test_frontend_artifacts_require_both_designs_and_all_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching selection file cannot substitute for a missing design."""
    monkeypatch.setattr(frontend_equiv, "changed_sources", lambda base: None)
    selections = {view: ["leaf"] for view in VIEWS}
    for view in VIEWS:
        work = tmp_path / view
        for route in ("native", "slang"):
            destination = work / route
            destination.mkdir(parents=True)
            for filename in ("boundaries.json", "design.il", "elaborate.log"):
                (destination / filename).write_text("{}")
        (work / "inventory.json").write_text('[{"id":"leaf"}]')
    matrix = frontend_equiv.proof_matrix(selections, frontend_equiv.CASE_SECONDS)
    (tmp_path / "matrix.json").write_text(json.dumps(matrix))
    frontend_equiv.verify_plan(tmp_path, None)
    (tmp_path / "vector/slang/design.il").unlink()
    with pytest.raises(ValueError, match="Missing frontend input"):
        frontend_equiv.verify_plan(tmp_path, None)
