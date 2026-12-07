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

"""Check frontend comparison coverage, selection and complete resource budgets."""

from copy import deepcopy
import json
import math
import os
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import yosys_slang_equiv as frontend_equiv
from slang_frontend import PRIMITIVES
from test_run_yosys import _hierarchy_command
from test_yosys_equivalence import (
    ELABORATION_SECONDS,
    LOWERING_SECONDS,
    MEMORY_LIMIT_BYTES,
    FRONTEND_EQUIV_SECONDS,
    FRONTEND_SAT_SECONDS,
    UnsupportedModelError,
    prove,
    run_yosys,
)
from yosys_slang_equiv import (
    CASE_SECONDS,
    CASES_PER_SHARD,
    JOB_MINUTES,
    SETUP_SECONDS,
    VIEWS,
    canonical_child_path,
    module_graph,
    paired_children,
    paired_modules,
    prove_cases,
    proof_matrix,
    read_commands,
    select_cases,
    slang_filetask_sources,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/yosys-equivalence.yml"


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
    """Do not add YOSYS before the production NIC/MAC conversion."""

    class Runner:
        root_dir = ROOT
        filelist = ROOT / "hw/rtl/frost.f"

        def parse_filelist(self, path: Path) -> list[str]:
            return [str(ROOT / "hw/rtl/platform_top.sv")]

        def convert_nic_sources(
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


def test_proof_pages_preserve_every_variant_and_job_bound() -> None:
    """Cover a selection larger than one hosted matrix without enlarging a job."""
    selected = [str(index) for index in range(2 * 256 * CASES_PER_SHARD + 1)]
    pages = proof_matrix(selected)["include"]
    assert len(pages) == 3
    assert [page["page"] for page in pages] == [0, 1, 2]
    shards = [shard for page in pages for shard in page["proofs"]["include"]]
    assert all(len(page["proofs"]["include"]) <= 256 for page in pages)
    assert all(0 < len(shard["cases"]) <= CASES_PER_SHARD for shard in shards)
    assert [case for shard in shards for case in shard["cases"]] == selected
    assert proof_matrix([]) == {"include": []}


def test_synthesis_views_follow_the_production_top_parameters() -> None:
    """Require explicit updates when either production synthesis flow changes."""
    assert VIEWS["generic"].parameters == ()
    command = _hierarchy_command("synth_xilinx -family xcup")
    for name, value in VIEWS["xilinx"].parameters:
        assert f"chparam -set {name} {value} platform_top" in command
    config = (ROOT / "asic/config.mk").read_text()
    params = " ".join(f"{name} {value}" for name, value in VIEWS["asic"].parameters)
    assert f"export VERILOG_TOP_PARAMS = {params}\n" in config
    assert dict(VIEWS["vector"].parameters) == {"VECTOR": "1", "VLEN": "256"}
    assert VIEWS["pa37"].defines == ("-DFROST_DDR_CAPACITY_LOG2_BYTES=37",)


def test_frontend_jobs_fit_all_subprocess_allowances() -> None:
    """Count every extraction, lowering and proof with strict job headroom."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    jobs = workflow["jobs"]
    reusable = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-prove.yml").read_text()
    )
    proof = reusable["jobs"]["prove"]
    assert proof["timeout-minutes"] == JOB_MINUTES
    assert CASES_PER_SHARD * CASE_SECONDS + SETUP_SECONDS < JOB_MINUTES * 60 * 0.8
    # Each view has one sv2v conversion and two independent Yosys readers.
    preparation = (len(VIEWS) * 3 + 1) * ELABORATION_SECONDS + SETUP_SECONDS
    assert preparation < jobs["prepare"]["timeout-minutes"] * 60 * 0.8
    assert MEMORY_LIMIT_BYTES <= 14_000_000_000
    assert jobs["prepare"]["runs-on"] == proof["runs-on"] == "ubuntu-26.04"
    expected_ref = (
        "${{ github.event_name == 'workflow_run' && "
        "github.event.workflow_run.head_sha || '' }}"
    )
    for view in VIEWS:
        assert jobs[view]["with"]["view"] == view
        assert jobs[view]["with"]["ref"] == expected_ref
        assert jobs[view]["uses"] == "./.github/workflows/yosys-equivalence-prove.yml"
    events = workflow.get("on", workflow.get(True))
    assert events["schedule"]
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
            "${{ github.event_name == 'schedule' && '-schedule' || '' }}"
            "${{ github.event_name == 'workflow_run' && "
            "(github.event.workflow_run.conclusion == 'cancelled' || "
            "github.event.workflow_run.event == 'pull_request') && "
            "format('-skip-{0}', github.run_id) || '' }}"
        ),
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    image_if = str(jobs["image"]["if"])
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
    assert set(jobs["record"]["needs"]) == {"prepare", *VIEWS}
    preparation_script = "\n".join(s.get("run", "") for s in jobs["prepare"]["steps"])
    assert '--base "$BEFORE"' in preparation_script
    assert 'git merge-base "$BASE" HEAD' in preparation_script
    assert "--only" not in preparation_script
    assert proof["strategy"]["fail-fast"] is False


def test_frontend_process_limits_have_measured_margin() -> None:
    """Keep at least 2.2 times each completed representative stage measurement."""
    fixture = json.loads(
        (ROOT / "tests/fixtures/ci_yosys_slang_equiv_budgets.json").read_text()
    )
    limits = {
        "elaboration": ELABORATION_SECONDS,
        "lowering": LOWERING_SECONDS,
        "equivalence": FRONTEND_EQUIV_SECONDS,
        "proof": FRONTEND_SAT_SECONDS,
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
    } <= measurements.keys()
    for name, record in measurements.items():
        seconds = record["seconds"]
        assert math.isfinite(seconds) and seconds > 0, name
        assert record["source"] in fixture["sources"], name
        assert limits[record["phase"]] * 5 >= seconds * 11, name
        if peak := record.get("yosys_peak_mb"):
            assert peak * 1024**2 < MEMORY_LIMIT_BYTES, name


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
@pytest.mark.parametrize("fault", ["signed_comparison", "cast_16", "cast_xlen"])
def test_frontend_known_misreads(tmp_path: Path, fault: str) -> None:
    """Reject each original faulty spelling and prove its corrected spelling."""
    sources = []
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
                    read,
                    *(
                        ["chparam -set EXP 5 -set FRAC 10 vec_fma"]
                        if frontend == "native" and fault == "signed_comparison"
                        else []
                    ),
                    f"hierarchy -check -top {module}",
                    "proc -norom",
                    f"rename {module} frost_equiv_cut",
                    f"write_rtlil {work / (module + '.il')}",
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
