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

"""Inductive representation check for the compact queue and its IF consumer.

Every stored bit is paired or explicitly related; the relation is checked at
reset and after one arbitrary transition. The queue contract admits occupancies
0..16, metadata occupancies 0..8, pushes 0..4 with headroom, and arbitrary parcel
bits (including inconsistent raw/compression sideband and faults). Drain is
clamped exactly as in the reference. This is not an all-32-encoding equivalence
claim: the compact representation deliberately has no overflow encodings.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "sim_build/fetch_queue_refinement"
REFERENCE = "2c162d85ef7d04c591f8a1238ab6e58685209bc7"
QUEUE = "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv"
IF = "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv"
# Combine the scalar queue consumer with the registered F1 owner interface.
FRONTEND_REFERENCE = "9173f2a991a928cea75acc8d52ee9eb2a6076874"
SCALAR_DRAIN_REFERENCE = "0ada53f595328d074d83c487d42dd1b1cb53c904"
# Fast BTB index widths that if_stage accepts: 256 entries, the default, and 512.
FAST_BTB_BITS = (8, 9)
# Width used by the parcel control projection. Metadata comes from the instance.
PARCEL_BITS = 94
FAULT_BIT = 37  # BackingTargetBits + 6
REFERENCE_BY_PATH = {
    IF: FRONTEND_REFERENCE,
    "hw/rtl/cpu_top/frost_hart.sv": FRONTEND_REFERENCE,
    "hw/rtl/cpu_top/frost_fetch_owner.sv": FRONTEND_REFERENCE,
}
sys.path.insert(0, str(ROOT / "tests"))
from test_yosys_equivalence import (  # noqa: E402
    add_port,
    expose_transition,
    flop_bits,
    match_state,
    run_yosys,
)
from slang_frontend import top_cases, UNROLL_LIMIT  # noqa: E402


class GeometryError(AssertionError):
    """A side lacks the selected fast BTB size, so no miter is built."""

    def __init__(self, message, *, expected=None, measured=None):
        """Record the expected and measured fast BTB geometries."""
        super().__init__(message)
        self.expected = expected
        self.measured = measured


def expected_fast_btb_geometry(btb_bits):
    """Return the expected fast BTB geometry for btb_bits."""
    return {
        "valid_bits": [1 << (btb_bits - 1)] * 2,
        "even_row_bits": btb_bits - 1,
        "ram_address_bits": [btb_bits - 1],
        # PC[63:btb_bits+2] and PC[1].
        "ram_tag_bits": [63 - btb_bits],
    }


def mutated_fast_btb_bits(btb_bits):
    """Return the alternate fast BTB index width used by the btb_geometry mutation."""
    (other,) = set(FAST_BTB_BITS) - {btb_bits}
    return other


def fast_btb_geometry(module):
    """Measure the fast BTB of an elaborated IF from its state and RAM ports."""
    nets = module["netnames"]
    banks = [nets[f"u_fetch_btb_2w.btb_valid[{bank}]"]["bits"] for bank in range(2)]
    stored = {bit for bits in banks for bit in bits}
    assert len(stored) == sum(map(len, banks)) and stored <= set(flop_bits(module))

    def widths(pattern):
        return sorted(
            {
                len(port["bits"])
                for name, port in module["ports"].items()
                if re.fullmatch(r"u_fetch_btb_2w\.gen_bank\[[01]\]\." + pattern, name)
            }
        )

    return {
        "valid_bits": [len(bits) for bits in banks],
        "even_row_bits": len(nets["pc_controller_inst.pc_even_btb_idx_q"]["bits"]),
        "ram_address_bits": widths(r"\w+\.i_(?:read|write)_address"),
        "ram_tag_bits": widths(r"u_tag_\w+\.(?:i_write|o_read)_data"),
    }


def check_fast_btb_geometry(modules, btb_bits):
    """Require both sides to hold the fast BTB that btb_bits selects."""
    expected = expected_fast_btb_geometry(btb_bits)
    measured = {
        kind: fast_btb_geometry(module)
        for kind, module in zip(("gold", "gate"), modules, strict=True)
    }
    if any(geometry != expected for geometry in measured.values()):
        raise GeometryError(
            f"fast BTB geometry: expected {expected} on both sides, found {measured}",
            expected=expected,
            measured=measured,
        )
    return measured


def check_queue_widths(modules, prefix):
    """Reject mismatched reference layouts before constructing the state relation."""
    sizes = []
    for module in modules:
        wires = module["netnames"]
        sizes.append(
            (
                len(wires[prefix + "i_push_parcels"]["bits"]),
                len(wires[prefix + "i_push_meta"]["bits"]),
            )
        )
    if sizes[0] != sizes[1] or sizes[0][0] != 4 * PARCEL_BITS or not sizes[0][1]:
        raise ValueError(f"queue input widths differ or are invalid: {sizes}")


def git_source(path, btb_bits=FAST_BTB_BITS[0]):
    """Read pinned RTL, retaining independent IF fixes in both representations.

    For IF, use the current predictor interface around the pinned scalar
    consumer. Both instances select the requested fast BTB size.
    """
    reference = REFERENCE_BY_PATH.get(path, REFERENCE)
    source = subprocess.check_output(
        ["git", "show", f"{reference}:{path}"], cwd=ROOT
    ).decode()
    if path == IF:
        scalar = subprocess.check_output(
            ["git", "show", f"{SCALAR_DRAIN_REFERENCE}:{IF}"], cwd=ROOT
        ).decode()
        # Keep the reference scalar queue instance and full-parcel drain.
        # The registered window certificate governs availability on both sides.
        for begin, end in (
            ("  logic [2:0] q_pop_count;", "  // Derive drain availability"),
            ("  parcel_t view0,", "  wire _unused_if ="),
        ):
            source = (
                source[: source.index(begin)]
                + scalar[scalar.index(begin) : scalar.index(end)]
                + source[source.index(end) :]
            )
        # Share the fetch producer and prediction metadata, including both
        # history folds, halfword selection and full indirect targets. Keep
        # the reference queue instance, availability, raw parcel decoding,
        # slot validity, faults and pop count independent of prepared drain.
        live = (ROOT / IF).read_text()
        start = "  logic [2:0] q_pop_count;"
        # The producer now needs occupancy to distinguish a queued
        # prediction from the head of the arriving window. Reuse its
        # declaration with the scalar queue's independent output.
        count = "  logic [3:0] q_count_ge;"
        assert live[: live.index(start)].count(count) == 1
        scalar_drain = source[source.index(start) :]
        assert scalar_drain.count(count) == 1
        source = live[: live.index(start)] + scalar_drain.replace(count, "")
        for begin, end in (
            (
                "  logic [XLEN-1:0] s1_btb_target;",
                "  logic [riscv_pkg::PdTargetSplit:0] s1_native_sum;",
            ),
            ("  logic s2_uses_meta1_p2;", "  assign s2_fault_p2 ="),
            ("  assign s2_tage_valid_p2 =", "  logic [XLEN-1:0] s2_btb_target;"),
            # The scalar drain has its own slot validity. Keep its backing
            # hit independent of the implementation's arrival qualifiers.
            (
                "  // Outputs to PD Stage & Predictor Metadata",
                "  // Backing BTB outputs",
            ),
            ("  // TAGE and ITTAGE outputs", "  assign o_tage_lookup_hist ="),
        ):
            assert source.count(begin) == source.count(end) == 1
            assert live.count(begin) == live.count(end) == 1
            source = (
                source[: source.index(begin)]
                + live[live.index(begin) : live.index(end)]
                + source[source.index(end) :]
            )
        helper = "  function automatic riscv_pkg::tage_lookup_t tage_start_lookup("
        end = "  parcel_t s1_p;"
        assert live.count(helper) == live.count(end) == source.count(end) == 1
        source = source.replace(end, live[live.index(helper) : live.index(end)] + end)
        source = re.sub(r"\bslot2_start_valid\b", "slot2_start_nonctrl", source)
        edits = [
            (
                "s2_have_bytes && !s2_fault && s2_p.slot2_start_nonctrl;",
                "s2_have_bytes && !s2_fault && (s2_p.slot2_start_nonctrl || s2_p.is_control) && "
                "!(s1_p.is_control && s2_p.is_control);",
            ),
            (
                "o_tage_lookup_hist = s2_valid_raw ?",
                "o_tage_lookup_hist = s2_valid_raw && !s1_p.is_control ?",
            ),
            (
                "kill_class               = !s1_fault && s1_p.allows_slot2_after",
                "kill_class = !s1_fault && !s1_p.is_control && s1_p.allows_slot2_after",
            ),
            (
                "kill_window_limit = !s1_fault && s1_p.allows_slot2_after",
                "kill_window_limit = !s1_fault && !s1_p.is_control && s1_p.allows_slot2_after",
            ),
            (
                "kill_transient = s1_fault || (s1_p.allows_slot2_after",
                "kill_transient = s1_fault || (!s1_p.is_control && s1_p.allows_slot2_after",
            ),
            (
                "!s2_p.slot2_start_nonctrl;",
                "!(s2_p.slot2_start_nonctrl || s2_p.is_control);",
            ),
            (
                "parameter int unsigned FAST_BTB_INDEX_BITS = 8,",
                f"parameter int unsigned FAST_BTB_INDEX_BITS = {btb_bits},",
            ),
        ]
        for before, after in edits:
            assert source.count(before) == 1, before
            source = source.replace(before, after)
        # The BTB and the PC controller both take their size from that constant.
        assert source.count(".BTB_INDEX_BITS(FAST_BTB_INDEX_BITS),") == 2
    return source


def elaborate(
    work,
    kind,
    width=4,
    meta=4,
    integrated=False,
    actual=False,
    mutation=None,
    raw=False,
    native=False,
    btb_bits=FAST_BTB_BITS[0],
):
    """Lower the real RTL instance to an explicit state transition."""
    source = git_source(QUEUE) if kind == "gold" else (ROOT / QUEUE).read_text()
    if kind == "gold" and not integrated:
        source = source.replace(
            "input logic [2:0] i_pop_count,",
            """input logic [2:0] i_pop_count,
    input logic [2:0] i_push_count_notaken = 0,
    input logic [2:0] i_push_count_taken = 0,
    input logic i_push_taken = 0,
    input logic [4:0] i_drain_hot_np = 1,
    input logic [4:0] i_drain_hot_p = 1,""",
        )
        # Only bind the prepared interface. No reference state equation changes.
        start = source.index("  localparam int unsigned PtrBits")
        body = (
            source[start:]
            .replace("i_push_count", "bound_push")
            .replace("i_pop_count", "bound_pop")
        )
        source = (
            source[:start]
            + """  logic [2:0] bound_push, bound_pop;
  assign bound_push = i_push_taken ? i_push_count_taken : i_push_count_notaken;
  always_comb begin
    bound_pop = '0;
    for (int p = 0; p <= 4; p++) bound_pop |= 3'(p) &
        {3{i_push_valid ? i_drain_hot_p[p] : i_drain_hot_np[p]}};
  end
"""
            + body
        )
    if raw and kind == "gold" and not integrated:
        source = source.replace(
            "assign bound_push = i_push_taken ? i_push_count_taken : i_push_count_notaken;",
            "assign bound_push = i_push_count;",
        )
        begin = source.index("  always_comb begin\n    bound_pop = '0;")
        end = source.index("  localparam int unsigned PtrBits", begin)
        source = source[:begin] + "  assign bound_pop = i_pop_count;\n" + source[end:]
    if mutation == "btb_geometry":
        assert integrated, "only the integrated check compares the fast BTB"
        if kind == "gate":
            btb_bits = mutated_fast_btb_bits(btb_bits)
    elif mutation and kind == "gate":
        substitutions = {
            "thermometer": (
                "q_thermo_q <= update_d.thermo;",
                "q_thermo_q <= update_d.thermo ^ DEPTH'(1);",
            ),
            "head_refill": (
                "old_ctl[Index] | appended",
                "old_ctl[Index] ^ 6'b000010 | appended",
            ),
            "metadata": ("(STOP_META_THRESH - Arrives)", "STOP_META_THRESH"),
            "bank_cancel": (
                "if (added && !removed) prepared_value.bank_count[b]",
                "if (added) prepared_value.bank_count[b]",
            ),
            "arrival_wrap": (
                "i_push_parcels[2'(2'(k)+{1'b0, i_push_shift})]",
                "i_push_parcels[2'(k)+{1'b0, i_push_shift}]",
            ),
            "row_wrap": (
                "ring_q[b][RowBits'(rd_row_q[b]+RowBits'(1))]",
                "ring_q[b][rd_row_q[b]+RowBits'(1)]",
            ),
        }
        if mutation in ("arrival_wrap", "row_wrap"):
            assert native, "index-width mutations exercise native lowering"
        before, after = substitutions[mutation]
        assert source.count(before) == 1, (mutation, source.count(before))
        source = source.replace(before, after)
    qpath = work / f"{kind}_queue.sv"
    qpath.write_text(source)
    commands = []
    if actual or integrated:
        ifpath = work / f"{kind}_if.sv"
        isource = (
            git_source(IF, btb_bits) if kind == "gold" else (ROOT / IF).read_text()
        )
        if integrated:
            # Observe the registered BTB tuple without changing its equations.
            (work / f"{kind}_if_source.sv").write_text(isource)
            at = isource.rfind("endmodule")
            isource = (
                isource[:at]
                + """
  wire refinement_btb_taken_q = f1_req_q.btb_taken;
  wire refinement_btb_span_q = f1_req_q.btb_is_span;
  wire [1:0] refinement_btb_pos_q = f1_req_q.btb_pos;
  wire refinement_btb_comp_q = f1_req_q.btb_comp;
"""
                + isource[at:]
            )
        ifpath.write_text(isource)
        (unit,) = next(
            c.units
            for c in top_cases(ROOT)
            if c.name == "synthesis/generic/platform_top"
        )
        sources = [
            str(qpath)
            if Path(s) == ROOT / QUEUE
            else str(ifpath)
            if Path(s) == ROOT / IF
            else s
            for s in unit.sources
        ]
        argfile = work / f"{kind}.f"
        argfile.write_text(
            shlex.join(
                [
                    "--top",
                    "if_stage",
                    *([] if kind == "gold" else [f"-GFAST_BTB_INDEX_BITS={btb_bits}"]),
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
        commands = [
            f"read_slang -f {argfile}",
            "hierarchy -check -top if_stage",
            f"dump -o {work / (kind + '_instance.il')} if_stage/c:u_parcel_queue",
        ]
        if integrated:
            # Keep the PC controller and the two-word BTB controller. The PC
            # consumes the lower-priority prediction qualifiers only when its
            # higher-priority arms allow them; compare that complete behavior.
            # The BTB span output follows its bank outputs. Expose the banks
            # and other children only after flattening.
            tcl = work / f"{kind}_btb_cut.tcl"
            module_file = work / f"{kind}_btb.module"
            tcl.write_text(
                f"yosys tee -q -o {module_file} select -list-mod if_stage/c:u_fetch_btb_2w %M\n"
                f"set f [open {module_file}]\nset m [string trim [read $f]]\nclose $f\n"
                "yosys select -set banks $m/c:* %M\nyosys blackbox @banks\n"
                "yosys select -clear\n"
            )
            commands += [
                "proc -norom",
                "select -set children if_stage/c:* if_stage/c:u_parcel_queue if_stage/c:u_fetch_btb_2w %u if_stage/c:pc_controller_inst %u %d %M",
                "blackbox @children",
                f"tcl {tcl}",
                "flatten",
                "expose -evert if_stage/c:*",
                "select -clear",
                "hierarchy -top if_stage",
            ]
        else:
            tcl = work / f"{kind}_cut.tcl"
            tcl.write_text(
                f"yosys tee -q -o {work / (kind + '.module')} select -list-mod @queue\nset f [open {work / (kind + '.module')}]\nset m [string trim [read $f]]\nclose $f\nyosys copy $m queue_cut\n"
            )
            commands += [
                "select -set queue if_stage/c:u_parcel_queue %M",
                f"tcl {tcl}",
                "hierarchy -top queue_cut",
            ]
    else:
        parameters = f"-GPARCEL_WIDTH={width} -GMETA_WIDTH={meta}"
        if kind == "gate":
            parameters += f" -GPREPARED_DRAIN={int(not raw)}"
        commands = [
            f"read_slang --top fetch_parcel_queue --single-unit -DSYNTHESIS {parameters} {ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {qpath}",
            "hierarchy -top fetch_parcel_queue",
        ]
    if native and kind == "gate":
        assert not integrated and not actual
        commands = [
            f"read_verilog -sv -DSYNTHESIS {ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {qpath}",
            f"chparam -set PARCEL_WIDTH {width} -set META_WIDTH {meta} "
            f"-set PREPARED_DRAIN {int(not raw)} fetch_parcel_queue",
            "hierarchy -check -top fetch_parcel_queue",
        ]
    commands += [
        "proc",
        "flatten",
        "opt_clean",
        "memory_collect",
        "memory_map -keepdc",
        "dffunmap",
        "opt_expr -keepdc -undriven",
        "opt_clean",
        "check -assert",
        "select -assert-none t:$assert t:$assume t:$check",
        f"write_json {work / (kind + '.json')}",
    ]
    rc, tail = run_yosys(work, f"elaborate_{kind}", commands, ROOT, 900)
    assert rc == 0, tail
    mods = json.loads((work / f"{kind}.json").read_text())["modules"]
    live = {
        n: m for n, m in mods.items() if not m.get("attributes", {}).get("blackbox")
    }
    assert len(live) == 1, list(live)
    module = next(iter(live.values()))
    assert all(c["type"] not in mods for c in module["cells"].values())
    return module


def esc(name):
    """Quote a Verilog identifier including hierarchical punctuation."""
    return "\\" + name + " "


def probe(module, state, net, alias, next_state=False):
    """Expose a current or next state value for the representation relation."""
    bits = module["netnames"][net]["bits"]
    if next_state:
        assert all(b in state for b in bits), net
        bits = [state[b].data for b in bits]
    add_port(module, alias, "output", bits)
    return alias


def relation(
    gold, gate, states, prefix, parcel_width, fault, allows, start, rawlow, control
):
    """Return SV for complete current/next queue representation relations."""
    rel = {"q": [], "d": []}
    for when in rel:
        nxt = when == "d"

        def g(net):
            name = (
                f"r_{when}_{net}".replace("[", "_").replace("]", "").replace(".", "_")
            )
            probe(gold, states[0], prefix + net, name, nxt)
            return "g_" + name

        def c(net):
            name = (
                f"r_{when}_{net}".replace("[", "_").replace("]", "").replace(".", "_")
            )
            probe(gate, states[1], prefix + net, name, nxt)
            return "c_" + name

        cnt, head, tail = (g(n) for n in ("count_q", "head_q", "tail_q"))
        mc, mh, mt = (g(n) for n in ("meta_count_q", "meta_head_q", "meta_tail_q"))
        thermo, low = c("q_thermo_q"), c("q_low_oh_q")
        bc, ctl, mhot = c("bank_cnt_q"), c("head_ctl_q"), c("meta_count_hot_q")
        ge, eq1 = g("count_ge_q"), g("count_eq1_q")
        rd, wr, free = (g(n) for n in ("rd_row_q", "wr_row_q", "bank_free_q"))
        even, we = g("meta_head_even_idx_q"), g("meta_we_q")
        r = rel[when]
        r += [
            f"{cnt} <= 16",
            f"{mc} <= 8",
            f"{tail} == 4'({head} + {cnt})",
            f"{mt} == 3'({mh} + {mc})",
            f"{thermo} == ((16'b1 << {cnt}) - 1'b1)",
            f"{low} == (4'b1 << {cnt})",
            f"{mhot} == (9'b1 << {mc})",
            # Explicit consequences keep wide bypass equality from requiring
            # repeated rediscovery of the same count-decoding identities.
            f"{mhot}[0] == ({mc} == 0)",
            f"(|{mhot}[1:0]) == ({mc} <= 1)",
            f"{mhot}[8] == ({mc} == 8)",
            f"{ge} == {{({cnt} >= 4), ({cnt} >= 3), ({cnt} >= 2), ({cnt} >= 1)}}",
            f"{eq1} == ({cnt} == 1)",
            f"{even} == (3'({mh} + 1'b1) >> 1)",
            f"{we} == (({mc} < 8) ? (2'b1 << {mt}[0]) : 2'b0)",
        ]
        # Bank rows and the local occupancy encodings are part of the relation,
        # including empty/full and all head/tail wrap positions.
        for b in range(4):
            bank_count = f"(5'({cnt} >> 2) + 5'(2'(2'd{b} - {head}[1:0]) < {cnt}[1:0]))"
            r += [
                f"{bc}[{b * 5}+:5] == (5'b1 << {bank_count})",
                f"{free}[{b}] == ({bank_count} < 4)",
                f"{rd}[{b * 2}+:2] == 2'({head}[3:2] + (2'd{b} < {head}[1:0]))",
                f"{wr}[{b * 2}+:2] == 2'({tail}[3:2] + (2'd{b} < {tail}[1:0]))",
            ]
        # Slang names each physical word separately after memory mapping.
        names = [
            n
            for n in gold["netnames"]
            if re.fullmatch(re.escape(prefix) + r"ring_q\[\d+\]\[\d+\]", n)
        ]
        assert len(names) == 16, names
        ring = []
        for k in range(16):
            ring.append(g(f"ring_q[{k % 4}][{k // 4}]"))
        arr = "g_ring_" + when
        declarations = f"wire [{parcel_width}:0] {arr} [16];\n"
        declarations += "".join(
            f"assign {arr}[{k}] = {v};\n" for k, v in enumerate(ring)
        )
        marker_terms = [
            f"5'((4'(4'd{k} - {head}) < {cnt}) && {arr}[{k}][{parcel_width}])"
            for k in range(16)
        ]
        r += [f"{mc} >= (" + " + ".join(marker_terms) + ")"]
        for k in range(4):
            value = f"{arr}[4'({head} + 4'd{k})]"
            projection = f"{{{value}[{control}], ({value}[{rawlow}+:2] != 2'b11), {value}[{fault}], {value}[{allows}], {value}[{start}], {value}[{parcel_width}]}}"
            r += [f"({cnt} <= {k}) || ({ctl}[{k * 6}+:6] == {projection})"]
        rel[when] = (declarations, "(" + ") &&\n(".join(r) + ")")
    return rel


def partition_state(modules, prefix, count, head):
    """Fix the bits uniquely determined by a represented count/head pair.

    These are consequences of relation_q, not new assumptions. Splitting the
    common state input lets constant propagation remove the ring index muxes
    before SAT; the complete 17 by 16 partition still covers every state in
    the relation. The reset query remains completely unsliced.
    """
    values = {}

    def bind(module, name, value):
        for index, bit in enumerate(module["netnames"][prefix + name]["bits"]):
            wanted = (value >> index) & 1
            if isinstance(bit, str):
                assert bit == str(wanted), (name, bit, wanted)
                continue
            locations = [
                (n, p["bits"].index(bit))
                for n, p in module["ports"].items()
                if p["direction"] == "input" and bit in p["bits"]
            ]
            assert len(locations) == 1, (name, bit, locations)
            key = locations[0]
            assert key not in values or values[key] == wanted, (name, key)
            values[key] = wanted

    tail = (head + count) % 16
    banks = [(count >> 2) + (((b - head) % 4) < (count % 4)) for b in range(4)]
    for kind, module in enumerate(modules):
        bind(module, "head_q", head)
        bind(module, "tail_q", tail)
        bind(
            module,
            "rd_row_q",
            sum((((head >> 2) + (b < (head & 3))) % 4) << (2 * b) for b in range(4)),
        )
        bind(
            module,
            "wr_row_q",
            sum((((tail >> 2) + (b < (tail & 3))) % 4) << (2 * b) for b in range(4)),
        )
        bind(module, "bank_free_q", sum((n < 4) << b for b, n in enumerate(banks)))
        if kind == 0:
            bind(module, "count_q", count)
            bind(module, "count_ge_q", (1 << min(count, 4)) - 1)
            bind(module, "count_eq1_q", int(count == 1))
        else:
            bind(module, "q_thermo_q", (1 << count) - 1)
            bind(module, "q_low_oh_q", (1 << count) & 15)
            bind(
                module,
                "bank_cnt_q",
                sum((1 << n) << (5 * b) for b, n in enumerate(banks)),
            )
    commands = [
        "design -load mapped",
        "splitnets -ports -format _ refinement/w:frost_state_q",
    ]
    for (name, index), value in sorted(values.items()):
        assert name == "frost_state_q", name
        commands += [
            f"delete -input refinement/w:{name}_{index}",
            f"connect -set {name}_{index} 1'{value}",
        ]
    return commands + ["opt -full -keepdc -noff", "check -assert"]


def prove(
    name,
    width=4,
    meta=4,
    actual=False,
    integrated=False,
    mutation=None,
    reuse=False,
    raw=False,
    native=False,
    btb_bits=FAST_BTB_BITS[0],
):
    """Check reset, one-step closure and output equality with no unmatched state."""
    if reuse and mutation:
        raise ValueError(
            f"--reuse cannot be combined with --mutation {mutation}; "
            "cached models bypass the mutated elaboration"
        )
    work = TASK / name
    work.mkdir(parents=True, exist_ok=True)
    witness = work / "counterexample.json"
    # A run that stops early must not leave an earlier run's proof behind.
    for stale in ("transition.json", "miter.sv", "prove.log", "result.json"):
        (work / stale).unlink(missing_ok=True)
    witness.unlink(missing_ok=True)
    modules = []
    for kind in ("gold", "gate"):
        if reuse and (work / f"{kind}.json").exists():
            cached = json.loads((work / f"{kind}.json").read_text())["modules"]
            live = [
                m
                for m in cached.values()
                if not m.get("attributes", {}).get("blackbox")
            ]
            assert len(live) == 1
            modules.append(live[0])
        else:
            modules.append(
                elaborate(
                    work,
                    kind,
                    width,
                    meta,
                    integrated,
                    actual,
                    mutation,
                    raw,
                    native,
                    btb_bits,
                )
            )
    geometry = None
    if integrated:
        # The two BTB sizes predict differently by design, and the relation has
        # no term for an entry that only one side holds.
        try:
            geometry = check_fast_btb_geometry(modules, btb_bits)
        except GeometryError as error:
            expected_mismatch = mutation == "btb_geometry" and error.measured == {
                "gold": expected_fast_btb_geometry(btb_bits),
                "gate": expected_fast_btb_geometry(mutated_fast_btb_bits(btb_bits)),
            }
            record = dict(
                name=name,
                fast_btb_index_bits=btb_bits,
                fast_btb_geometry=error.measured,
                proved=False,
                mutation_caught=expected_mismatch,
                rejected=str(error),
                proof_queries=0,
                completed_queries=0,
            )
            (work / "result.json").write_text(json.dumps(record, indent=2) + "\n")
            print(json.dumps(record), flush=True)
            if not expected_mismatch:
                raise
            return
        assert mutation != "btb_geometry", "two fast BTB sizes were accepted"
    gold, gate = modules
    if actual or integrated:
        check_queue_widths(modules, "u_parcel_queue." if integrated else "")
    states = [flop_bits(m) for m in modules]
    paired = match_state(gold, gate, *states)
    free = [
        sorted(set(states[0]) - set(paired)),
        sorted(set(states[1]) - set(paired.values())),
    ]
    prefix = "u_parcel_queue." if integrated else ""
    if actual or integrated:
        width = PARCEL_BITS
        rawlow, fault, allows, start = width - 16, FAULT_BIT, width - 17, width - 18
    else:
        rawlow, fault, allows, start = 0, 2, 3, 3
    for m in modules:
        for b in range(4):
            packed = m["netnames"][prefix + f"ring_q[{b}]"]["bits"]
            for r in range(4):
                if len(packed) == 4 * (width + 1):
                    bits = packed[(3 - r) * (width + 1) : (4 - r) * (width + 1)]
                else:
                    assert len(packed) == width + 1
                    bits = m["netnames"][prefix + f"ring_q[{4 * b + r}]"]["bits"]
                m["netnames"][prefix + f"ring_q[{b}][{r}]"] = dict(
                    hide_name=0, attributes={}, bits=bits
                )
    paired = match_state(gold, gate, *states)
    free = [
        sorted(set(states[0]) - set(paired)),
        sorted(set(states[1]) - set(paired.values())),
    ]
    rel = relation(
        gold,
        gate,
        states,
        prefix,
        width,
        fault,
        allows,
        start,
        rawlow,
        width - 20 if actual or integrated else 3,
    )
    if integrated:
        for when in ("q", "d"):
            nxt = when == "d"
            for net, alias in [
                ("f1_req_valid_q", "request"),
                ("u_parcel_queue.stop_fetch_q", "stop"),
            ]:
                probe(gold, states[0], net, f"r_{when}_{alias}", nxt)
            count = f"g_r_{when}_count_q"
            meta_count = f"g_r_{when}_meta_count_q"
            extra = (
                f"(g_r_{when}_stop || ({count} < 8 && {meta_count} < 7)) && "
                f"(!g_r_{when}_request || ({count} <= 11 && {meta_count} <= 7))"
            )
            for field in ("taken", "span", "pos", "comp"):
                probe(
                    gold,
                    states[0],
                    f"refinement_btb_{field}_q",
                    f"r_{when}_btb_{field}",
                    nxt,
                )
            btb_range = (
                f"(!g_r_{when}_btb_taken || g_r_{when}_btb_pos != 3 || "
                f"g_r_{when}_btb_comp || g_r_{when}_btb_span)"
            )
            declarations, predicate = rel[when]
            rel[when] = (declarations, f"({predicate}) && ({extra}) && {btb_range}")
        probe(gold, states[0], "pqueue_flush", "r_queue_flush")
        probe(gold, states[0], "u_parcel_queue.i_rst", "r_reset")
    # All state bits must have either an exact partner or a next-state probe.
    covered = []
    for m, st in zip(modules, states, strict=True):
        pbits = set(
            bit
            for n, p in m["ports"].items()
            if n.startswith("r_q_")
            for bit in p["bits"]
        )
        covered.append(set(st) & pbits)
    assert set(free[0]) <= covered[0], (
        "gold unmatched",
        len(set(free[0]) - covered[0]),
    )
    assert set(free[1]) <= covered[1], (
        "gate unmatched",
        len(set(free[1]) - covered[1]),
    )
    for i, m in enumerate(modules):
        expose_transition(
            m,
            states[i],
            list(paired) if i == 0 else list(paired.values()),
            free[i],
            len(free[1 - i]),
            reference=i == 0,
        )
    # Queue-level control is compared where the original interface permits it.
    # o_ring_last is valid only for queued entries; every IF use has that gate.
    compare = [
        n
        for n, p in gold["ports"].items()
        if p["direction"] == "output" and not n.startswith("r_")
    ]
    if not integrated:
        compare.remove("o_ring_last")
    inputs = {
        n: len(p["bits"])
        for m in modules
        for n, p in m["ports"].items()
        if p["direction"] == "input"
    }
    assert all(n in gold["ports"] and n in gate["ports"] for n in inputs), set(
        gold["ports"]
    ) ^ set(gate["ports"])
    sv = (
        "module refinement(\n"
        + ",\n".join(f"input wire [{w - 1}:0] {esc(n)}" for n, w in inputs.items())
        + ",\noutput wire proof_base, output wire proof_step, output wire [4:0] proof_count, output wire [3:0] proof_head\n);\n"
    )
    for tag, m in zip(("g", "c"), modules, strict=True):
        connects = []
        for n, p in m["ports"].items():
            if p["direction"] == "input":
                connects.append(f".{esc(n)}({esc(n)})")
            else:
                sv += f"wire [{len(p['bits']) - 1}:0] {esc(tag + '_' + n)};\n"
                connects.append(f".{esc(n)}({esc(tag + '_' + n)})")
        sv += (
            ("gold" if tag == "g" else "gate")
            + " "
            + tag
            + " ("
            + ",\n".join(connects)
            + ");\n"
        )
    sv += rel["q"][0] + rel["d"][0]
    sv += (
        "wire relation_q = "
        + rel["q"][1]
        + ";\nwire relation_d = "
        + rel["d"][1]
        + ";\n"
    )
    if not integrated:
        sv += """wire [2:0] selected_push = i_push_taken ? i_push_count_taken : i_push_count_notaken;
wire protocol = (!i_push_valid || (selected_push >= 1 && selected_push <= 4 &&
    (6'(g_r_q_count_q) + 6'(selected_push) <= 16) && (g_r_q_meta_count_q < 8))) &&
    $onehot(i_drain_hot_np) && $onehot(i_drain_hot_p);
wire reset = i_rst || i_flush;
"""
    else:
        sv += "wire protocol = 1;\nwire reset = g_r_reset;\n"
    if raw:
        sv = sv.replace("selected_push >= 1 && ", "")
        sv = sv.replace(
            "i_push_taken ? i_push_count_taken : i_push_count_notaken", "i_push_count"
        )
        sv = sv.replace(
            "$onehot(i_drain_hot_np) && $onehot(i_drain_hot_p)", "i_pop_count <= 4"
        )
    comparisons = [f"({esc('g_' + n)} == {esc('c_' + n)})" for n in compare]
    if not integrated:
        comparisons += [
            f"(!g_o_count_ge[{k}] || (g_o_ring_last[{k}] == c_o_ring_last[{k}]))"
            for k in range(2)
        ]
    sv += "wire equal = " + " &&\n".join(comparisons) + ";\n"
    base_relation = (
        "(c_r_q_meta_count_hot_q[0] == (g_r_q_meta_count_q == 0))"
        if integrated
        else "1'b1"
    )
    sv += f"wire base_relation = {base_relation};\n"
    sv += """assign proof_count = g_r_q_count_q;
assign proof_head = g_r_q_head_q;
assign proof_base = !(reset && base_relation) ||
    (relation_d && (g_frost_state_d == c_frost_state_d));
assign proof_step = !(protocol && relation_q) || (relation_d && equal);
endmodule
"""
    (work / "miter.sv").write_text(sv)
    (work / "transition.json").write_text(
        json.dumps({"modules": {"gold": gold, "gate": gate}})
    )
    (work / "map.abc").write_text("strash; dc2; map\n")
    cmds = [
        f"read_json {work / 'transition.json'}",
        f"read_slang --top refinement --single-unit {work / 'miter.sv'}",
        "hierarchy -top refinement",
        "prep -flatten -top refinement",
        "opt_clean",
        "check -assert",
        "select -assert-none t:$*dff* t:$mem*",
        "setattr -unset keep",
        "xprop -required -formal -assume-def-inputs",
        "opt_expr -keepdc",
        "opt_merge -keepdc",
        "opt_clean -purge",
        "techmap",
        "opt -fast -keepdc -noff",
        f"abc -g simple -script {work / 'map.abc'}",
        "opt_clean",
    ]
    sat = "sat -verify -set-assumes -show-inputs -show-outputs "
    cmds.append(sat + f"-prove proof_base 1 -dump_json {witness} refinement")
    cmds.append("design -save mapped")
    for occupancy in range(17):
        for head in range(16):
            cmds += partition_state(modules, prefix, occupancy, head)
            cmds.append(sat + f"-prove proof_step 1 -dump_json {witness} refinement")
    rc, tail = run_yosys(work, "prove", cmds, ROOT, 30000)
    proved = rc == 0 and "SUCCESS!" in tail and not witness.exists()
    record = dict(
        name=name,
        reference=REFERENCE,
        reference_objects={
            path: REFERENCE_BY_PATH.get(path, REFERENCE)
            for path in ([QUEUE, IF] if actual or integrated else [QUEUE])
        },
        reference_scalar_drain=SCALAR_DRAIN_REFERENCE if actual or integrated else None,
        fast_btb_index_bits=btb_bits if actual or integrated else None,
        fast_btb_geometry=geometry,
        paired_state_bits=len(paired),
        related_gold_bits=len(free[0]),
        related_gate_bits=len(free[1]),
        unmatched_gold=0,
        unmatched_gate=0,
        proved=proved,
        mutation_caught=bool(mutation and witness.exists()),
        domain=(
            "all represented IF states and arbitrary IF inputs; caller headroom is inductive"
            if integrated
            else "all represented queue states and input data under explicit queue protocol"
        ),
        proof_queries=273,
        completed_queries=(work / "prove.log").read_text().count("SUCCESS!"),
        exit_code=rc,
        counterexample=str(witness) if witness.exists() else None,
        source_sha256={
            p: hashlib.sha256((work / source).read_bytes()).hexdigest()
            for p, source in [(QUEUE, "gate_queue.sv")]
            + (
                [(IF, "gate_if_source.sv" if integrated else "gate_if.sv")]
                if actual or integrated
                else []
            )
        },
        reference_source_sha256={
            p: hashlib.sha256((work / source).read_bytes()).hexdigest()
            for p, source in [(QUEUE, "gold_queue.sv")]
            + (
                [(IF, "gold_if_source.sv" if integrated else "gold_if.sv")]
                if actual or integrated
                else []
            )
        },
    )
    (work / "result.json").write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps(record), flush=True)
    if mutation:
        assert not proved and witness.exists(), tail
    else:
        assert proved, tail


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", default="reduced")
    p.add_argument("--width", type=int, default=4)
    p.add_argument("--meta", type=int, default=4)
    p.add_argument("--actual", action="store_true")
    p.add_argument("--integrated", action="store_true")
    p.add_argument(
        "--reuse",
        action="store_true",
        help="reuse cached gold/gate elaborations (disallowed with --mutation)",
    )
    p.add_argument("--raw", action="store_true")
    p.add_argument("--native", action="store_true")
    p.add_argument(
        "--mutation",
        choices=[
            "thermometer",
            "head_refill",
            "metadata",
            "bank_cancel",
            "arrival_wrap",
            "row_wrap",
            "btb_geometry",
        ],
    )
    p.add_argument(
        "--fast-btb-index-bits",
        type=int,
        choices=FAST_BTB_BITS,
        default=FAST_BTB_BITS[0],
        help="fast BTB size of both IFs: 8 for 256 entries, 9 for 512",
    )
    a = p.parse_args()
    if a.reuse and a.mutation:
        p.error(f"--reuse cannot be combined with --mutation {a.mutation}")
    prove(
        a.name,
        a.width,
        a.meta,
        a.actual,
        a.integrated,
        a.mutation,
        a.reuse,
        a.raw,
        a.native,
        a.fast_btb_index_bits,
    )
