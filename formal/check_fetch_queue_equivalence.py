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

"""Check queue transitions and IF count selection against the precomputed-queue base.

Run in the repository image with:
    ./scripts/frost.py run python3 formal/check_fetch_queue_equivalence.py

The reference adapter adds only the optional input ports and binds the selected
push and pop counts; it preserves the reference state equations. All state and input bits
are arbitrary, including unused count encodings. The separate IF proof compares
source-extracted expressions and checks the adapter's arrival-case binding.
"""

import hashlib
import json
import pathlib
import subprocess
import sys
import shlex
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASK = ROOT / "sim_build/fetch_queue_equivalence"
sys.path.insert(0, str(ROOT / "tests"))
from test_yosys_equivalence import check_interface, paired_transition, run_yosys  # noqa: E402
from slang_frontend import top_cases, UNROLL_LIMIT  # noqa: E402

REFERENCE = "e7efd159497fd22ea0abdcb8d9729c661c85ba4d"
RTL = "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv"


def prove(
    name,
    parameters="",
    mutation=False,
    candidate_path=None,
    actual_instance=False,
    native=False,
    precomputed=False,
    precomputed_push=False,
):
    """Compare arbitrary queue states and inputs, requiring exact state pairing."""
    work = TASK / "equivalence" / name
    work.mkdir(parents=True, exist_ok=True)
    original = subprocess.check_output(["git", "show", f"{REFERENCE}:{RTL}"], cwd=ROOT)
    candidate_source = pathlib.Path(candidate_path) if candidate_path else ROOT / RTL
    current = candidate_source.read_bytes()
    if mutation:
        if mutation == "stop":
            needle = b"assign stop_fetch_np_cand[p] = stop_parcel_np_cand[p] || stop_meta_np;"
            replacement = b"assign stop_fetch_np_cand[p] = stop_parcel_np_cand[p] && stop_meta_np;"
        else:
            needle = b"assign head_np_cand[p] = head_q + PtrBits'(pop_np);"
            replacement = b"assign head_np_cand[p] = head_q + PtrBits'(pop_np) + 1'b1;"
        assert needle in current
        current = current.replace(needle, replacement)
    # Adapt the reference interface only. Its state equations are unchanged.
    original_bound = original.replace(
        b"parameter int unsigned STOP_META_THRESH = 6",
        b"parameter int unsigned STOP_META_THRESH = 6, "
        b"parameter bit PRECOMPUTED_POP_COUNT = 1'b0, "
        b"parameter bit PRECOMPUTED_PUSH_COUNT = 1'b0",
    )
    port = b"input logic [2:0] i_pop_count,"
    assert original_bound.count(port) == 1
    original_bound = original_bound.replace(
        port,
        port
        + b"\n input logic [2:0] i_pop_without_push = 3'd0,\n input logic [2:0] i_pop_with_push = 3'd0,"
        + b"\n input logic [2:0] i_push_count_notaken = 3'd0,\n input logic [2:0] i_push_count_taken = 3'd0,"
        + b"\n input logic i_push_taken = 1'b0,",
    )
    idx = original_bound.index(b"  localparam int unsigned PtrBits")
    original_bound = (
        original_bound[:idx]
        + (
            b"  wire [2:0] bound_pop_count = PRECOMPUTED_POP_COUNT ? "
            b"(i_push_valid ? i_pop_with_push : i_pop_without_push) : i_pop_count;\n"
            b"  wire [2:0] bound_push_count = PRECOMPUTED_PUSH_COUNT ? "
            b"(i_push_taken ? i_push_count_taken : i_push_count_notaken) : i_push_count;\n"
        )
        + original_bound[idx:]
        .replace(b"i_pop_count", b"bound_pop_count")
        .replace(b"i_push_count", b"bound_push_count")
    )
    if precomputed:
        parameters += " -GPRECOMPUTED_POP_COUNT=1"
    if precomputed_push:
        parameters += " -GPRECOMPUTED_PUSH_COUNT=1"
    modules = []
    for kind, source in [("gold", original_bound), ("gate", current)]:
        source_path = work / f"{kind}.sv"
        source_path.write_bytes(source)
        model = work / f"{kind}.json"
        prefix = []
        if actual_instance:
            (unit,) = next(
                case.units
                for case in top_cases(ROOT)
                if case.name == "synthesis/generic/platform_top"
            )
            sources = [
                str(source_path) if pathlib.Path(source) == ROOT / RTL else source
                for source in unit.sources
            ]
            assert str(source_path) in sources
            arguments = work / f"{kind}.f"
            arguments.write_text(
                shlex.join(
                    [
                        "--top",
                        "if_stage",
                        "--no-synthesis-define",
                        "--no-proc",
                        "--best-effort-hierarchy",
                        f"--unroll-limit={UNROLL_LIMIT}",
                        *unit.options,
                        *sources,
                    ]
                )
                + "\n"
            )
            copy = work / f"copy_{kind}.tcl"
            copy.write_text(
                "yosys tee -q -o "
                + str(work / f"{kind}.module")
                + " select -list-mod @queue\nset f [open "
                + str(work / f"{kind}.module")
                + "]\nset m [string trim [read $f]]\nclose $f\nyosys copy $m queue_cut\n"
            )
            prefix = [
                f"read_slang -f {arguments}",
                "hierarchy -check -top if_stage",
                f"dump -o {work / (kind + '_instance.il')} if_stage/c:u_parcel_queue",
                "select -assert-count 1 if_stage/c:u_parcel_queue",
                "select -set queue if_stage/c:u_parcel_queue %M",
                "select -assert-mod-count 1 @queue",
                f"tcl {copy}",
                "hierarchy -check -top queue_cut",
            ]
        elif native:
            overrides = " ".join(
                parameters.replace("-G", "-set ").replace("=", " ").split()
            )
            prefix = [
                f"read_verilog -DSYNTHESIS -sv {ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {source_path}",
                f"chparam {overrides} fetch_parcel_queue",
                "hierarchy -check -top fetch_parcel_queue",
            ]
        else:
            prefix = [
                f"read_slang --top fetch_parcel_queue --single-unit -DSYNTHESIS {parameters} "
                f"{ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {source_path}",
                "hierarchy -check -top fetch_parcel_queue",
            ]
        commands = [
            *prefix,
            "proc",
            "flatten",
            "opt_clean",
            "check -assert",
            "memory_collect",
            "memory_map -keepdc",
            "dffunmap",
            "opt_expr -keepdc -undriven",
            "opt_clean",
            "check -assert",
            "select -assert-none t:$assume t:$assert t:$check t:$any*",
            f"write_json {model}",
        ]
        rc, tail = run_yosys(work, f"elaborate_{kind}", commands, ROOT, 900)
        assert rc == 0, tail
        if actual_instance:
            instance = (work / (kind + "_instance.il")).read_text()
            for port, signal in (
                ("i_push_valid", "f1_push_valid"),
                ("i_push_count", "f1_push_count"),
                ("i_push_count_notaken", "f1_push_count_notaken"),
                ("i_push_count_taken", "f1_push_count_taken"),
                ("i_push_taken", "f1_push_taken"),
                ("i_pop_count", "q_pop_count"),
                ("i_pop_without_push", "q_pop_without_push"),
                ("i_pop_with_push", "q_pop_with_push"),
            ):
                assert f"connect \\{port} \\{signal}\n" in instance, (port, signal)
            fetch_source = (
                ROOT / "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv"
            ).read_text()
            assert re.search(r"\.PRECOMPUTED_POP_COUNT\(1'b1\)", fetch_source)
            assert re.search(r"\.PRECOMPUTED_PUSH_COUNT\(1'b1\)", fetch_source)
        models = json.loads(model.read_text())["modules"]
        assert len(models) == 1, list(models)
        modules.append(next(iter(models.values())))
    gold, gate = modules
    outputs = check_interface(gold, gate)
    paired, unpaired_gold, unpaired_gate = paired_transition(gold, gate)
    assert paired > 0 and unpaired_gold == 0 and unpaired_gate == 0, (
        paired,
        unpaired_gold,
        unpaired_gate,
    )
    transition = work / "transition.json"
    transition.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    witness = work / "counterexample.json"
    witness.unlink(missing_ok=True)
    commands = [
        f"read_json {transition}",
        "miter -equiv -flatten -make_assert gold gate miter",
        "hierarchy -top miter",
        "check -assert",
        "select -assert-count 1 t:$assert",
        "select -assert-none t:$assume t:$check t:$any*",
        "select -assert-none t:$mem* t:$ff t:$*dff* t:$*latch* t:$sr",
        "opt_merge -keepdc",
        "opt_expr -keepdc",
        "opt_clean",
        "xprop -required -formal -assume-def-inputs",
        "setattr -unset keep",
        "opt_expr -keepdc",
        "opt_merge -keepdc",
        "opt_clean -purge",
        "techmap",
        "opt -fast -keepdc -noff",
        "abc -g simple",
        "opt_clean",
        "check -assert",
        "select -assert-count 1 t:$assert",
        "sat -verify -prove-asserts -set-assumes -show-inputs -show-outputs "
        f"-dump_json {witness} miter",
    ]
    rc, tail = run_yosys(work, "prove", commands, ROOT, 420)
    proved = (
        rc == 0
        and "SAT proof finished - no model found: SUCCESS!" in tail
        and not witness.exists()
    )
    if mutation:
        assert not proved and witness.exists(), tail
    else:
        assert proved, tail
    result = dict(
        name=name,
        reference=REFERENCE,
        source=RTL,
        candidate_source=str(candidate_source),
        reference_sha256=hashlib.sha256(original).hexdigest(),
        candidate_sha256=hashlib.sha256(current).hexdigest(),
        parameters=parameters,
        outputs=outputs,
        paired_state_bits=paired,
        actual_instance=actual_instance,
        native=native,
        unpaired_gold=unpaired_gold,
        unpaired_gate=unpaired_gate,
        proved=proved,
        mutation_detected=mutation and witness.exists(),
    )
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


def assignment(source, name):
    """Extract a continuous assignment from the original source."""
    return re.search(r"  assign " + re.escape(name) + r"\s*=.*?;", source, re.S).group()


def flatten_ports(source):
    """Expose the struct fields used by the drain cone as scalar inputs."""
    for a, b in {
        "i_pipeline_ctrl.stall": "stall",
        "s1_p.allows_slot2_after": "allows_slot2_after",
        "s2_p.slot2_start_valid": "slot2_start_valid",
    }.items():
        source = source.replace(a, b)
    return source


def prove_drain_cofactor():
    """Check the IF drain cofactor against the original expressions, without assumptions."""
    root = ROOT
    reference = REFERENCE
    rtl = "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv"
    old = subprocess.check_output(
        ["git", "show", reference + ":" + rtl], cwd=root, text=True
    )
    new = (root / rtl).read_text()
    work = TASK / "pop_cofactor"
    work.mkdir(parents=True, exist_ok=True)
    ports = """(
        input [3:0] q_count_ge,
        input f1_push_valid, f1_is_span_tail, f1_start_off,
        input stall, i_fetch_trap_hold,
        input s1_need_2, s1_comp, s2_comp, s1_fault, s2_fault,
        input allows_slot2_after, slot2_start_valid,
        output [2:0] q_pop_count
    );\n"""
    gold = (
        "module gold"
        + ports
        + """
    logic [3:0] q_avail_ge_drain;
    logic s1_have_bytes, s1_valid_raw, s2_have_bytes, s2_valid_raw;
    logic [2:0] s1_pop_hw, s2_pop_hw;
    """
    )
    gold += "\n".join(assignment(old, f"q_avail_ge_drain[{i}]") for i in range(4))
    gold += (
        "\n" + assignment(old, "s1_have_bytes") + "\n" + assignment(old, "s1_valid_raw")
    )
    match = re.search(
        r"  always_comb begin\s+unique case \(\{\s+s1_comp, s2_comp\s+\}\).*?endcase\s+end",
        old,
        re.S,
    )
    assert match
    gold += "\n" + match.group()
    gold += (
        "\n"
        + "\n".join(
            assignment(old, n)
            for n in ("s2_valid_raw", "s1_pop_hw", "s2_pop_hw", "q_pop_count")
        )
        + "\nendmodule\n"
    )
    gate = (
        "module gate"
        + ports
        + "logic [3:0] q_avail_ge_with_push;\nlogic [2:0] q_pop_without_push, q_pop_with_push;\n"
    )
    gate += "\n".join(assignment(new, f"q_avail_ge_with_push[{i}]") for i in range(4))
    start = new.index("  function automatic logic [2:0] pop_count_for_availability(")
    end = new.index(
        "  // ===========================================================================",
        start,
    )
    gate += "\n" + new[start:end] + "\nendmodule\n"
    gold, gate = flatten_ports(gold), flatten_ports(gate)
    (work / "gold.sv").write_text(gold)
    (work / "gate.sv").write_text(gate)
    results = []
    for mutation in (False, True):
        name = "mutation" if mutation else "prove"
        source = gate
        if mutation:
            needle = "f1_push_valid ? q_pop_with_push : q_pop_without_push"
            assert source.count(needle) == 1
            source = source.replace(
                needle, "f1_push_valid ? q_pop_without_push : q_pop_with_push"
            )
        candidate = work / (name + ".sv")
        candidate.write_text(source)
        witness = work / (name + "_counterexample.json")
        witness.unlink(missing_ok=True)
        commands = [
            f"read_verilog -sv -formal {work}/gold.sv {candidate}",
            "proc",
            "miter -equiv -flatten -make_assert gold gate miter",
            "hierarchy -top miter",
            "opt_clean",
            "check -assert",
            "select -assert-count 1 t:$assert",
            "select -assert-none t:$assume t:$*dff* t:$mem*",
            f"sat -verify -prove-asserts -show-inputs -show-outputs -dump_json {witness} miter",
        ]
        rc, tail = run_yosys(work, name, commands, root, 60)
        passed = (
            rc == 0
            and "SAT proof finished - no model found: SUCCESS!" in tail
            and not witness.exists()
        )
        assert (not passed and witness.exists()) if mutation else passed, tail
        results.append(
            {
                "name": name,
                "proved": passed,
                "mutation_detected": mutation and witness.exists(),
            }
        )
    result = {
        "reference": reference,
        "source": rtl,
        "reference_sha256": hashlib.sha256(old.encode()).hexdigest(),
        "candidate_sha256": hashlib.sha256(new.encode()).hexdigest(),
        "inputs": "all binary inputs; no protocol assumptions",
        "results": results,
    }
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


def prove_arrival_cofactor():
    """Check both arrival counts and their selector against the original IF cone."""
    rtl = "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv"
    old = subprocess.check_output(
        ["git", "show", REFERENCE + ":" + rtl], cwd=ROOT, text=True
    )
    new = (ROOT / rtl).read_text()
    work = TASK / "arrival_cofactor"
    work.mkdir(parents=True, exist_ok=True)
    ports = """(
        input [1:0] f1_src_btb_pos,
        input f1_src_btb_comp, f1_start_off, f1_is_span_tail,
        input f1_btb_taken_raw, f1_src_btb_is_span,
        output [2:0] f1_push_count, f1_push_count_taken, f1_push_count_notaken
    );
    logic [1:0] btb_end_hw;
    """
    names = (
        "btb_end_hw",
        "f1_push_count_taken",
        "f1_push_count_notaken",
        "f1_push_count",
    )
    gold = (
        "module gold"
        + ports
        + "\n".join(assignment(old, n) for n in names)
        + "\nendmodule\n"
    )
    gate = (
        "module gate"
        + ports
        + "logic f1_push_taken;\n"
        + "\n".join(assignment(new, n) for n in (*names, "f1_push_taken"))
        + "\nendmodule\n"
    )
    (work / "gold.sv").write_text(gold)
    results = []
    for mutation in (False, True):
        name = "mutation" if mutation else "prove"
        source = gate
        if mutation:
            needle = "f1_push_taken ? f1_push_count_taken : f1_push_count_notaken"
            assert source.count(needle) == 1
            source = source.replace(
                needle, "f1_push_taken ? f1_push_count_notaken : f1_push_count_taken"
            )
        candidate = work / (name + ".sv")
        candidate.write_text(source)
        witness = work / (name + "_counterexample.json")
        witness.unlink(missing_ok=True)
        commands = [
            f"read_verilog -sv -formal {work}/gold.sv {candidate}",
            "proc",
            "miter -equiv -flatten -make_assert gold gate miter",
            "hierarchy -top miter",
            "opt_clean",
            "check -assert",
            "select -assert-count 1 t:$assert",
            "select -assert-none t:$assume t:$*dff* t:$mem*",
            f"sat -verify -prove-asserts -show-inputs -show-outputs -dump_json {witness} miter",
        ]
        rc, tail = run_yosys(work, name, commands, ROOT, 60)
        passed = (
            rc == 0
            and "SAT proof finished - no model found: SUCCESS!" in tail
            and not witness.exists()
        )
        assert (not passed and witness.exists()) if mutation else passed, tail
        results.append(
            dict(
                name=name,
                proved=passed,
                mutation_detected=mutation and witness.exists(),
            )
        )
    result = dict(
        reference=REFERENCE,
        source=rtl,
        reference_sha256=hashlib.sha256(old.encode()).hexdigest(),
        candidate_sha256=hashlib.sha256(new.encode()).hexdigest(),
        inputs="all binary inputs; no protocol assumptions",
        results=results,
    )
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    prove("actual_instance", actual_instance=True)
    prove("default")
    prove("reduced", "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4")
    prove("precomputed_default", precomputed=True, precomputed_push=True)
    prove(
        "precomputed_reduced",
        "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4",
        precomputed=True,
        precomputed_push=True,
    )
    prove("pop_only_reduced", "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4", precomputed=True)
    prove("push_only_reduced", "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4", precomputed_push=True)
    prove(
        "mutation",
        "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4",
        mutation=True,
        precomputed=True,
        precomputed_push=True,
    )
    prove("native_reduced", "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4", native=True)
    prove(
        "stop_mutation",
        "-GPARCEL_WIDTH=4 -GMETA_WIDTH=4",
        mutation="stop",
        precomputed=True,
        precomputed_push=True,
    )
    prove_drain_cofactor()
    prove_arrival_cofactor()
