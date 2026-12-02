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

"""Prove selected BTB arrival sizes, including the unused zero-size case."""

import json
from pathlib import Path
import shlex
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "formal"))
from check_fetch_queue_refinement import (  # noqa: E402
    add_port,
    esc,
    expose_transition,
    flop_bits,
    probe,
    run_yosys,
    top_cases,
    UNROLL_LIMIT,
)

TASK = ROOT / "sim_build/fetchqredesign/shape_range"


def lower(top, source_path, observations):
    """Expose direct children and all flops of the production controller."""
    work = TASK / top
    work.mkdir(parents=True, exist_ok=True)
    source = (ROOT / source_path).read_text()
    tail = source.rfind("endmodule")
    source = source[:tail] + observations + source[tail:]
    copy = work / "observed.sv"
    copy.write_text(source)
    (unit,) = next(
        c.units for c in top_cases(ROOT) if c.name == "synthesis/generic/platform_top"
    )
    argfile = work / "source.f"
    argfile.write_text(
        shlex.join(
            [
                "--top",
                top,
                "--no-synthesis-define",
                "--no-proc",
                "--best-effort-hierarchy",
                f"--unroll-limit={UNROLL_LIMIT}",
                *unit.options,
                *[
                    str(copy) if Path(s) == ROOT / source_path else s
                    for s in unit.sources
                ],
            ]
        )
        + "\n"
    )
    rc, tail = run_yosys(
        work,
        "elaborate",
        [
            f"read_slang -f {argfile}",
            f"hierarchy -top {top}",
            "proc -norom",
            f"expose -evert {top}/c:*",
            f"hierarchy -top {top}",
            "flatten",
            "opt_clean",
            "memory_collect",
            "memory_map -keepdc",
            "dffunmap",
            "opt_clean",
            "check -assert",
            f"write_json {work}/rtl.json",
        ],
        ROOT,
        600,
    )
    assert rc == 0, tail
    module = json.loads((work / "rtl.json").read_text())["modules"][top]
    state = flop_bits(module)
    return work, module, state


def prove(work, module, state, expressions):
    """Check the expressions over all parent storage and child outputs."""
    expose_transition(module, state, sorted(state), [], 0, reference=True)
    inputs = {
        n: len(p["bits"])
        for n, p in module["ports"].items()
        if p["direction"] == "input"
    }
    sv = "module proof(\n" + ",\n".join(
        f"input wire [{w - 1}:0] {esc(n)}" for n, w in inputs.items()
    )
    sv += "," + ",".join(f"output wire {n}" for n in expressions) + ");\n"
    connects = []
    for n, p in module["ports"].items():
        if p["direction"] == "output":
            sv += f"wire [{len(p['bits']) - 1}:0] {esc('out_' + n)};\n"
            connects.append(f".{esc(n)}({esc('out_' + n)})")
        else:
            connects.append(f".{esc(n)}({esc(n)})")
    sv += "shape_design dut(" + ",\n".join(connects) + ");\n"
    for n, e in expressions.items():
        sv += f"assign {n} = {e};\n"
    sv += "endmodule\n"
    (work / "miter.sv").write_text(sv)
    (work / "transition.json").write_text(
        json.dumps({"modules": {"shape_design": module}})
    )
    rc, tail = run_yosys(
        work,
        "prove",
        [
            f"read_json {work}/transition.json",
            f"read_slang --top proof --single-unit {work}/miter.sv",
            "prep -top proof -flatten",
            "check -assert",
            "select -assert-none t:$*dff* t:$mem*",
            "xprop -required -formal -assume-def-inputs",
            "opt -full -keepdc",
            *[
                f"sat -verify -set-assumes -prove {n} 1 -show-inputs -show-outputs proof"
                for n in expressions
            ],
        ],
        ROOT,
        900,
    )
    assert rc == 0, tail
    (work / "result.json").write_text(
        json.dumps(dict(proved=True, properties=list(expressions))) + "\n"
    )
    print(work.name, list(expressions), "PASS", flush=True)


def main():
    """Compose the actual BTB range property with the actual F1 capture."""
    work, module, state = lower(
        "fetch_btb_2w",
        "hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/fetch_btb_2w.sv",
        "",
    )
    prove(
        work,
        module,
        state,
        dict(
            span="!(out_o_taken && out_o_taken_pos == 3 && !out_o_compressed) || out_o_is_span"
        ),
    )
    work, module, state = lower(
        "if_stage",
        "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv",
        """
  wire shape_taken_q = f1_req_q.btb_taken;
  wire shape_span_q = f1_req_q.btb_is_span;
  wire [1:0] shape_pos_q = f1_req_q.btb_pos;
  wire shape_comp_q = f1_req_q.btb_comp;
  wire shape_reset = i_pipeline_ctrl.reset;
""",
    )
    for name in ("taken", "span", "pos", "comp"):
        for nxt, suffix in ((False, "q"), (True, "d")):
            probe(module, state, f"shape_{name}_q", f"observed_{name}_{suffix}", nxt)
    for net in ("f1_push_taken", "f1_push_count_taken", "f1_start_off", "shape_reset"):
        add_port(module, "observed_" + net, "output", module["netnames"][net]["bits"])
    current = "(!out_observed_taken_q || out_observed_pos_q != 3 || out_observed_comp_q || out_observed_span_q)"
    future = "(!out_observed_taken_d || out_observed_pos_d != 3 || out_observed_comp_d || out_observed_span_d)"
    child = "(!\\u_fetch_btb_2w.o_taken  || \\u_fetch_btb_2w.o_taken_pos  != 3 || \\u_fetch_btb_2w.o_compressed  || \\u_fetch_btb_2w.o_is_span )"
    selected = "(!out_observed_f1_push_taken || ((out_observed_f1_push_count_taken >= 1) && (out_observed_f1_push_count_taken <= (out_observed_f1_start_off ? 3 : 4))))"
    prove(
        work,
        module,
        state,
        dict(
            reset=f"!out_observed_shape_reset || {future}",
            induction=f"!({current} && {child}) || {future}",
            selected_range=f"!{current} || {selected}",
        ),
    )


if __name__ == "__main__":
    main()
