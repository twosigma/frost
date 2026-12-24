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

"""Prove the composed PD/ID transition under the invalid-payload relation.

All control and unchanged PD storage is shared. Changed PD payload and ID
payload can differ arbitrarily while their packet is invalid. Compare every next
state bit, qualifying only packet payload by its *next* validity. Compare the
PD packets and all eight ID packet views while valid, plus PD redirect/history
outputs under their actual enables. This is an inductive relation, not a
bounded replay. Reset validity and both independent stall inputs are included.
"""

import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "sim_build/pd_payload_equivalence"
REFERENCE = "2c162d85ef7d04c591f8a1238ab6e58685209bc7"
PD = "hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.sv"
ID = "hw/rtl/cpu_and_mem/cpu/id_stage/id_stage.sv"
# PD inputs that the reference does not have, and the value that each one is held
# at. The two views share one interface, which leaves these ports out.
LATER_PD_INPUTS = {"i_jump_predict_ok": "1'b1"}
sys.path.insert(0, str(ROOT / "tests"))
from slang_frontend import UNROLL_LIMIT, top_cases  # noqa: E402
from test_yosys_equivalence import (  # noqa: E402
    add_port,
    check_interface,
    expose_transition,
    flop_bits,
    match_state,
    run_yosys,
)


def declarations(source, module):
    """Extract the real module header and typed ports, without guessing widths."""
    start = source.index("module " + module)
    end = source.index("\n);", start) + 3
    header = source[start:end]
    clean = re.sub(r"//[^\n]*", "", header)
    ports = re.findall(
        r"\b(input|output)\s+(.+?)\s+([io]_\w+)\s*(?:=[^,]*)?(?=,|\s*\n\);)",
        clean,
        re.S,
    )
    return header, [(d, " ".join(t.split()), n) for d, t, n in ports]


def wrapper(pd, decode, unmask=False):
    """Compose the actual modules and expose their consumer-qualified views."""
    header, pd_ports = declarations(pd, "pd_stage")
    _, id_ports = declarations(decode, "id_stage")
    header = header.replace("module pd_stage", "module pd_payload_view", 1)
    for name in LATER_PD_INPUTS:
        header = re.sub(rf"\n *input logic {name},", "", header)
    extra, body, connections = (
        ["input riscv_pkg::pipeline_ctrl_t i_id_pipeline_ctrl"],
        [],
        [],
    )
    for direction, kind, name in pd_ports:
        if direction == "output":
            body.append(f"{kind} raw_{name};")
            connections.append(f".{name}(raw_{name})")
        else:
            connections.append(f".{name}({LATER_PD_INPUTS.get(name, name)})")
    body.append("pd_stage #(.XLEN(XLEN)) u_pd (" + ",".join(connections) + ");")
    masks = {
        "o_pd_redirect_taken": "raw_o_pd_redirect",
        "o_pd_redirect_target": "raw_o_pd_redirect",
        "o_pd_redirect_slot2": "raw_o_pd_redirect",
        "o_pd_backing_refresh_pc": "raw_o_pd_backing_refresh",
        "o_pd_redirect_ras_link": "raw_o_pd_redirect_ras_push",
    }
    groups = []
    for direction, _, name in pd_ports:
        if direction != "output":
            continue
        if name in ("o_from_pd_to_id", "o_from_pd_to_id_2"):
            index = len(groups)
            ctl = f"relation_control_pd{index}"
            body.append(f"wire {ctl} = raw_{name}.inject_nop;")
            payload = f"relation_payload_pd{index}"
            fields = [
                "instruction",
                "is_compressed",
                "source_reg_1_early",
                "source_reg_2_early",
                "illegal_instruction",
                "fetch_fault",
                "fetch_fault_page",
                "fetch_fault_hi",
                "btb_predicted_taken",
            ]
            body.append(
                f"wire [47:0] {payload}={{"
                + ",".join(f"raw_{name}.{field}" for field in fields)
                + "};"
            )
            groups.append((payload, ctl, 1))
            body.append(
                f"always_comb begin {name}=raw_{name}; "
                + (
                    ""
                    if unmask
                    else f"if ({ctl}) begin {name}='0; {name}.inject_nop=1; end "
                )
                + "end"
            )
        elif name == "o_q_pred_taken":
            body.append(f"assign {name}=raw_{name} & raw_o_q_cf;")
        elif name in masks:
            body.append(f"assign {name}={masks[name]} ? raw_{name} : '0;")
        else:
            body.append(f"assign {name}=raw_{name};")
    connections = []
    for direction, kind, name in id_ports:
        if direction == "output":
            body.append(f"{kind} raw_id_{name};")
            extra.append(f"output {kind} view_{name}")
            body.append(
                f"assign view_{name}=raw_id_{name}.is_real ? raw_id_{name} : '0;"
            )
            connections.append(f".{name}(raw_id_{name})")
            if name in ("o_from_id_to_ex", "o_from_id_to_ex_2"):
                ctl = f"relation_control_id{len(groups) - 2}"
                body.append(f"wire {ctl}=raw_id_{name}.is_real;")
                groups.append(("raw_id_" + name, ctl, 0))
        elif name == "i_pipeline_ctrl":
            connections.append(".i_pipeline_ctrl(i_id_pipeline_ctrl)")
        elif name == "i_clk":
            connections.append(".i_clk(i_clk)")
        elif name.startswith("i_from_pd_to_id"):
            connections.append(f".{name}(raw_o_{name[2:]})")
        elif name.startswith("i_pd_redirect"):
            connections.append(f".{name}(raw_o_{name[2:]})")
        else:
            extra.append(f"input {kind} {name}")
            connections.append(f".{name}({name})")
    body.append(
        "id_stage #(.XLEN(XLEN),.VECTOR(VECTOR)) u_id (" + ",".join(connections) + ");"
    )
    header = header.replace(
        "parameter int unsigned XLEN = riscv_pkg::XLEN",
        "parameter int unsigned XLEN = riscv_pkg::XLEN, parameter bit VECTOR=0",
    )
    header = header[:-3] + ",\n" + ",\n".join(extra) + "\n);"
    return header + "\n" + "\n".join(body) + "\nendmodule\n", groups


def prove(vector, mutation=None):
    """Prove one arbitrary-state transition and its observable outputs."""
    name = f"vector{vector}" + ("_" + mutation if mutation else "")
    work = TASK / name
    work.mkdir(parents=True, exist_ok=True)
    old = {
        path: subprocess.check_output(
            ["git", "show", f"{REFERENCE}:{path}"], cwd=ROOT, text=True
        )
        for path in [PD, ID]
    }
    # The pre-payload reference predates ITTAGE call replay. Remove just
    # its two fast-taken vetoes, keeping the original registers and masks.
    # Comparing the uncorrected reference must expose the lost push.
    if mutation != "lost_push":
        for suffix in ("", "_2"):
            redirect = f"pd_itt_redirect{suffix}_r"
            veto = f"({redirect} && !o_from_pd_to_id{suffix}.btb_predicted_taken)"
            assert old[PD].count(veto) == 1
            old[PD] = old[PD].replace(veto, redirect)
    new = {path: (ROOT / path).read_text() for path in [PD, ID]}
    if mutation == "payload":
        needle = r"o_from_pd_to_id_2\.is_compressed\s*<=\s*pd_sel_compressed_2;"
        assert re.search(needle, new[PD])
        new[PD] = re.sub(
            needle, "o_from_pd_to_id_2.is_compressed <= !pd_sel_compressed_2;", new[PD]
        )
    if mutation == "valid":
        needle = r"o_from_pd_to_id_2\.inject_nop\s*<=\s*1'b1;"
        assert re.search(needle, new[PD])
        new[PD] = re.sub(needle, "o_from_pd_to_id_2.inject_nop <= 1'b0;", new[PD])
    (unit,) = next(
        c.units for c in top_cases(ROOT) if c.name == "synthesis/generic/platform_top"
    )
    modules = []
    for side, sources in [("gold", old), ("gate", new)]:
        overrides = {}
        for relative, source in sources.items():
            path = work / (side + "_" + Path(relative).name)
            path.write_text(source)
            overrides[str(ROOT / relative)] = str(path)
        wrapper_source, groups = wrapper(sources[PD], sources[ID], mutation == "unmask")
        wrapper_path = work / (side + "_view.sv")
        wrapper_path.write_text(wrapper_source)
        args = work / (side + ".f")
        args.write_text(
            shlex.join(
                [
                    "--top",
                    "pd_payload_view",
                    "--no-synthesis-define",
                    "--no-proc",
                    "--best-effort-hierarchy",
                    f"--unroll-limit={UNROLL_LIMIT}",
                    f"-GVECTOR={vector}",
                    *unit.options,
                    *(overrides.get(s, s) for s in unit.sources),
                    str(wrapper_path),
                ]
            )
            + "\n"
        )
        model = work / (side + ".json")
        rc, tail = run_yosys(
            work,
            "elaborate_" + side,
            [
                f"read_slang -f {args}",
                "hierarchy -check -top pd_payload_view",
                "proc",
                "setattr -mod -unset keep_hierarchy",
                "setattr -unset keep_hierarchy",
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
            ],
            ROOT,
            900,
        )
        assert rc == 0, tail
        models = json.loads(model.read_text())["modules"]
        assert len(models) == 1, list(models)
        modules.append(next(iter(models.values())))
    gold, gate = modules
    check_interface(gold, gate)
    states = [flop_bits(m) for m in modules]
    pairs = match_state(gold, gate, *states)
    assert len(pairs) == len(states[0]) == len(states[1]), (
        len(pairs),
        *map(len, states),
    )
    relation = []
    for module, state in zip(modules, states):
        group_bits = {}
        for raw, control, invalid in groups:
            ctl = module["netnames"][control]["bits"][0]
            assert ctl in state
            for bit in module["netnames"][raw]["bits"]:
                if bit in state and bit != ctl:
                    entry = (ctl, invalid)
                    assert bit not in group_bits or group_bits[bit] == entry
                    group_bits[bit] = entry
        relation.append(group_bits)
    assert all(
        (rhs in relation[1]) == (lhs in relation[0]) for lhs, rhs in pairs.items()
    )
    free_count = len(relation[1])
    for side, module, state, order, payload in zip(
        ["gold", "gate"], modules, states, [list(pairs), list(pairs.values())], relation
    ):
        expose_transition(module, state, order, [], 0, reference=side == "gold")
        next_bit = (
            max(
                b
                for n in module["netnames"].values()
                for b in n["bits"]
                if isinstance(b, int)
            )
            + 1
        )

        def allocate(count=1):
            nonlocal next_bit
            bits = list(range(next_bit, next_bit + count))
            next_bit += count
            return bits

        def mux(a, b, select):
            out = allocate()[0]
            module["cells"][f"payload_mux_{out}"] = dict(
                type="$mux",
                parameters={"WIDTH": "1"},
                attributes={},
                port_directions={
                    "A": "input",
                    "B": "input",
                    "S": "input",
                    "Y": "output",
                },
                connections={"A": [a], "B": [b], "S": [select], "Y": [out]},
            )
            return out

        free = allocate(free_count)
        add_port(module, "invalid_payload_free", "input", free)
        index = 0
        for position, bit in enumerate(order):
            if bit not in payload:
                continue
            ctl, invalid = payload[bit]
            next_ctl = state[ctl].data
            d = state[bit].data
            masked_d = mux(d, "0", next_ctl) if invalid else mux("0", d, next_ctl)
            module["ports"]["frost_state_d"]["bits"][position] = masked_d
            module["netnames"]["frost_state_d"]["bits"][position] = masked_d
            if side == "gate":
                shared = allocate()[0]
                module["ports"]["frost_state_q"]["bits"][position] = shared
                module["netnames"]["frost_state_q"]["bits"][position] = shared
                # Restore the original Q net as the conditional relation value.
                result = (
                    mux(shared, free[index], ctl)
                    if invalid
                    else mux(free[index], shared, ctl)
                )
                module["cells"][f"payload_alias_{bit}"] = dict(
                    type="$pos",
                    parameters={"A_SIGNED": "0", "A_WIDTH": "1", "Y_WIDTH": "1"},
                    attributes={},
                    port_directions={"A": "input", "Y": "output"},
                    connections={"A": [result], "Y": [bit]},
                )
                index += 1
        assert side != "gate" or index == free_count
    transition = work / "transition.json"
    transition.write_text(json.dumps({"modules": {"gold": gold, "gate": gate}}))
    witness = work / "counterexample.json"
    witness.unlink(missing_ok=True)
    commands = [
        f"read_json {transition}",
        "miter -equiv -flatten -make_outputs -make_assert gold gate miter",
        "hierarchy -top miter",
        "check -assert",
        "opt_clean",
        "xprop -required -formal -assume-def-inputs",
        "setattr -unset keep",
        "opt_expr -keepdc",
        "opt_merge -keepdc",
        "techmap",
        "opt -fast -keepdc -noff",
        "abc -g simple",
        "opt_clean",
        "check -assert",
        f"sat -verify -prove-asserts -set-assumes -show-inputs -show-outputs -dump_json {witness} miter",
    ]
    rc, tail = run_yosys(work, "prove", commands, ROOT, 600)
    passed = (
        rc == 0
        and "SAT proof finished - no model found: SUCCESS!" in tail
        and not witness.exists()
    )
    assert (not passed and witness.exists()) if mutation else passed, tail
    result = dict(
        reference=REFERENCE,
        reference_pd_sha256=hashlib.sha256(old[PD].encode()).hexdigest(),
        vector=vector,
        mutation=mutation,
        proved=passed,
        mutation_detected=bool(mutation and witness.exists()),
        paired_state_bits=len(pairs),
        unmatched_state_bits=0,
        independently_invalid_payload_bits=free_count,
        hashes={
            p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in [PD, ID]
        },
        relation="payload independent only while its own packet is invalid; next payload compared when next valid; all other state exact",
    )
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    prove(0)
    prove(1)
    prove(1, "payload")
    prove(1, "valid")
    prove(1, "unmask")
    prove(1, "lost_push")
