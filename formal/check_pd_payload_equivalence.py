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

All control and unchanged PD storage is shared. A bubble has no control-flow
class and cannot own the backing prediction. Check both properties on D.
Changed PD and ID payload may differ while invalid. The second fast-taken
bit is shared when either slot is valid because it feeds the first slot's
history. Compare all next-state bits and qualify only payload by its next
validity. Compare the PD packets and all eight ID packet views while valid,
plus PD redirect and history outputs under their actual enables. The
inductive relation includes reset validity and both independent stalls.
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
PAYLOAD_CHANGE = "cc822d4bc28eba243a2a53ce93f3da08141c61be"
LATER_CONTROLS = "eb3c2a8ef89eced06702b0c09f98a30d790ba8a0"
REFERENCE_HASHES = {
    PD: "3b8fa06e95777f50b568a494e4e1c3d70c26c90cd59ac89b950e0afab1ee172d",
    ID: "a3acbe560ad3aeec4545e32d769cffb88274e062d9d0719a7d264949f8e4f940",
}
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
            connections.append(f".{name}({name})")
    body.append("pd_stage #(.XLEN(XLEN)) u_pd (" + ",".join(connections) + ");")
    # The slot-2 PC stays paired even on a bubble. Compare it separately
    # so the output mask cannot hide a difference in the chosen target.
    extra.append("output wire [XLEN-1:0] relation_payload_pd1_pc")
    body.append(
        "assign relation_payload_pd1_pc = raw_o_from_pd_to_id_2.program_counter;"
    )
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


def reference_source(work: Path, path: str) -> str:
    """Replay later controls on the pre-split payload registers."""
    # The old reference lacks the cold-return register, fault decode and
    # ITTAGE push repair. Apply only the changes *after* the payload split.
    # Use the newer fault masks and PD assertion at the three overlaps.
    # Pin both results before adapting the target format. No candidate
    # source participates in constructing this side of the comparison.
    files = []
    for revision in (REFERENCE, PAYLOAD_CHANGE, LATER_CONTROLS):
        snapshot = work / f"{revision}_{Path(path).name}"
        snapshot.write_bytes(
            subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT)
        )
        files.append(snapshot)
    source = subprocess.check_output(
        ["git", "merge-file", "-p", "--theirs", *files], cwd=ROOT
    )
    assert hashlib.sha256(source).hexdigest() == REFERENCE_HASHES[path]
    return source.decode()


def with_full_indirect_targets(source: str) -> str:
    """Give the pre-payload reference the same ITTAGE pins and comparator state."""
    for suffix in ("i_itt_target,", "pd_itt_slot_target_r;"):
        old = "[riscv_pkg::PhysAddrBits-2:0] " + suffix
        assert source.count(old) == 1
        source = source.replace(old, old.replace("PhysAddrBits", "IttAddrBits"))
    source = source.replace(
        "IttTargetBits = riscv_pkg::PhysAddrBits - 1",
        "IttTargetBits = riscv_pkg::IttAddrBits - 1",
    ).replace(
        "[IttTargetBits-1:0] pd_backing_target_r",
        "[riscv_pkg::PhysAddrBits-2:0] pd_backing_target_r",
    )
    # Match each registered group. Check the ungrouped comparison separately
    # in pd_backing_redirect, including disagreement only in the region.
    source = source.replace("(IttTargetBits + 1) / 2", "(IttTargetBits + 2) / 3")
    start = source.index("    if (2 * c + 1 < IttTargetBits)")
    end = source.index("\n  end\n", start)
    source = (
        source[:start]
        + """    localparam int N = (c == IttEqChunks - 1) ? IttTargetBits - 3*c : 3;
    assign pd_itt_eq_chunk_next[0][c] =
        i_from_if_to_pd.btb_predicted_target[3*c+1+:N] == i_itt_target[0][3*c+:N];
    assign pd_itt_eq_chunk_next[1][c] =
        i_from_if_to_pd_2.btb_predicted_target[3*c+1+:N] == i_itt_target[1][3*c+:N];"""
        + source[end:]
    )
    for slot, suffix in enumerate(("", "_2")):
        old = (
            f"o_from_pd_to_id{suffix}.program_counter[XLEN-1:riscv_pkg::PhysAddrBits], "
            f"pd_itt_slot_target_r[{slot}]"
        )
        assert source.count(old) == 1
        target = f"pd_itt_slot_target_r[{slot}]"
        source = source.replace(
            old,
            "{(XLEN-riscv_pkg::IttAddrBits){"
            + target
            + "[IttTargetBits-1]}}, "
            + target,
        )
    return source


def with_packet_history(source: str) -> str:
    """Replay the three history controls on the pre-split packet registers."""
    # Use only inputs and decode in the pinned reference. A stalled flush
    # holds the decoded class but invalidates both prediction sources.
    old = "  assign pd_hist_backing_slot1 = pd_bc_cand_r[0] && pd_reg_live[0];"
    assert source.count(old) == 1
    source = source.replace(
        old,
        """  wire hist_1 = !i_from_if_to_pd.sel_nop && !i_from_if_to_pd.fetch_fault &&
      !pd_slot1_illegal_rvc && !pd_redirect_r;
  wire hist_2 = !pd_slot2_nop && !i_from_if_to_pd_2.fetch_fault &&
      !i_from_if_to_pd_2.decomp_illegal && !pd_redirect_r;
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      o_q_cf <= 2'b00;
      pd_hist_backing_slot1 <= 1'b0;
    end else begin
      if (!i_pipeline_ctrl.stall) begin
        o_q_cf[0] <= !i_pipeline_ctrl.flush && hist_1 &&
            (pd_jump_raw_next[0] || pd_cond_branch_raw_next[0]);
        o_q_cf[1] <= !i_pipeline_ctrl.flush && hist_2 &&
            (pd_jump_raw_next[1] || pd_cond_branch_raw_next[1]);
        pd_hist_backing_slot1 <= hist_1 && !i_from_if_to_pd.btb_predicted_taken &&
            (i_backing_hit[0] ? (i_backing_compressed[0] == pd_sel_compressed) &&
             pd_jump_raw_next[0] : pd_cold_pre[0]);
      end
      if (i_pipeline_ctrl.flush) pd_hist_backing_slot1 <= 1'b0;
    end
  end""",
    )
    for slot in range(2):
        old = (
            f"  assign o_q_cf[{slot}] = (pd_cond_branch_raw_r[{slot}] || "
            f"pd_jump_raw_r[{slot}]) && pd_reg_live[{slot}];"
        )
        assert source.count(old) == 1
        source = source.replace(old, "")
    return source


def with_taken_pairs(source: str) -> str:
    """Apply the path choice to the frozen design before comparing payload enables."""
    # The frozen payload still has the old reset and bubble logic. Supply
    # its PC and annul condition from the original IF input pins. Preserve
    # the sequential positions used by the old branch arithmetic separately.
    changes = {
        "i_from_if_to_pd_2.sel_nop || pd_taken_candidate ||": (
            "i_from_if_to_pd_2.sel_nop || "
            "(i_from_if_to_pd.btb_predicted_taken && pd_not_taken_candidate) || "
            "(!i_from_if_to_pd.btb_predicted_taken && pd_taken_candidate) ||"
        ),
        "o_from_pd_to_id_2.program_counter <= i_from_if_to_pd_2.program_counter;": (
            "o_from_pd_to_id_2.program_counter <= i_from_if_to_pd.btb_predicted_taken ? "
            "i_from_if_to_pd.btb_predicted_target : i_from_if_to_pd_2.program_counter;"
        ),
        "assign pd_s2_ft_sum = {1'b0, o_from_pd_to_id_2.program_counter[": (
            "logic [PdTargetSplit:0] pd_sequential_s2_pc;\n"
            "  always_ff @(posedge i_clk) if (!i_pipeline_ctrl.stall) "
            "pd_sequential_s2_pc <= i_from_if_to_pd_2.program_counter[PdTargetSplit:0];\n"
            "  assign pd_s2_ft_sum = {1'b0, pd_sequential_s2_pc["
        ),
        "assign pd_reg_s2_pc_carry = o_from_pd_to_id_2.program_counter[": (
            "assign pd_reg_s2_pc_carry = pd_sequential_s2_pc["
        ),
    }
    for old, new in changes.items():
        assert source.count(old) == 1
        source = source.replace(old, new)
    return source


def prove(vector, mutation=None):
    """Prove one arbitrary-state transition and its observable outputs."""
    name = f"vector{vector}" + ("_" + mutation if mutation else "")
    work = TASK / name
    work.mkdir(parents=True, exist_ok=True)
    old = {path: reference_source(work, path) for path in (PD, ID)}
    old[PD] = with_taken_pairs(with_full_indirect_targets(old[PD]))
    old[PD] = with_packet_history(old[PD])
    if mutation == "lost_push":
        # Restore the two fast-taken vetoes from before call replay.
        start = old[PD].index("  assign o_pd_redirect_ras_push =")
        end = old[PD].index(";", start)
        push = old[PD][start:end]
        for suffix in ("", "_2"):
            redirect = f"pd_itt_redirect{suffix}_r"
            veto = f"({redirect} && !o_from_pd_to_id{suffix}.btb_predicted_taken)"
            assert push.count(redirect) == 1
            push = push.replace(redirect, veto)
        old[PD] = old[PD][:start] + push + old[PD][end:]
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

        def share_input(position):
            shared = allocate()[0]
            module["ports"]["frost_state_q"]["bits"][position] = shared
            module["netnames"]["frost_state_q"]["bits"][position] = shared
            return shared

        def drive_q(bit, value):
            module["cells"][f"payload_alias_{bit}"] = dict(
                type="$pos",
                parameters={"A_SIGNED": "0", "A_WIDTH": "1", "Y_WIDTH": "1"},
                attributes={},
                port_directions={"A": "input", "Y": "output"},
                connections={"A": [value], "Y": [bit]},
            )

        # The last field of relation_payload_pd1 is btb_predicted_taken.
        # Even when slot 2 is a bubble, its cold-return candidate selects a
        # history bit for an unpredicted slot-1 jump. The reference clears
        # that bit only on reset or a squash of both slots. Pair it whenever
        # either slot is valid, and prove this same condition on the next D.
        names = module["netnames"]
        # Bubbles have no control-flow class or backing ownership. This
        # used to follow combinationally from inject_nop. Establish the
        # relation on Q and prove it on D, including stalls and flushes.
        # The three control D bits and both invalid D bits are also
        # compared unconditionally between the two sides.
        history = list(enumerate(names["raw_o_q_cf"]["bits"]))
        (owner,) = names["u_pd.pd_hist_backing_slot1"]["bits"]
        history.append((0, owner))
        bad_history = []
        for slot, bit in history:
            bubble = names[f"relation_control_pd{slot}"]["bits"][0]
            assert bit in state and bit not in payload and bubble not in payload
            shared = share_input(order.index(bit))
            drive_q(bit, mux(shared, "0", bubble))
            bad_history.append(mux("0", state[bit].data, state[bubble].data))
        assert len(bad_history) == 3
        add_port(
            module,
            "history_on_bubble",
            "output",
            bad_history if side == "gate" else ["0"] * len(bad_history),
        )
        slot2_taken = names["relation_payload_pd1"]["bits"][0]
        slot1_invalid = names["relation_control_pd0"]["bits"][0]
        assert slot2_taken in payload and slot1_invalid in state
        free = allocate(free_count)
        add_port(module, "invalid_payload_free", "input", free)
        index = 0
        for position, bit in enumerate(order):
            if bit not in payload:
                continue
            ctl, invalid = payload[bit]
            next_ctl = state[ctl].data
            if bit == slot2_taken:
                assert invalid == 1 and ctl == names["relation_control_pd1"]["bits"][0]
                ctl = mux("0", ctl, slot1_invalid)
                next_ctl = mux("0", next_ctl, state[slot1_invalid].data)
            d = state[bit].data
            masked_d = mux(d, "0", next_ctl) if invalid else mux("0", d, next_ctl)
            module["ports"]["frost_state_d"]["bits"][position] = masked_d
            module["netnames"]["frost_state_d"]["bits"][position] = masked_d
            if side == "gate":
                shared = share_input(position)
                result = (
                    mux(shared, free[index], ctl)
                    if invalid
                    else mux(free[index], shared, ctl)
                )
                drive_q(bit, result)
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
        controls=LATER_CONTROLS,
        reference_id_sha256=hashlib.sha256(old[ID].encode()).hexdigest(),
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
        relation=(
            "A bubble has no control-flow class or backing ownership. "
            "Invalid payload may differ. "
            "Slot 2 fast-taken may differ only "
            "when both PD slots are invalid. Apply the same relation to next state."
        ),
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
