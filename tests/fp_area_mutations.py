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

"""Stage each negative control in a private tree.

The default performs only static checks of the edits and assertion anchors.
After qualification, use scripts/frost.py run python3 tests/fp_area_mutations.py
--run all --out <new directory>. A baseline BMC must pass at the same depth
and the mutation must fail the named assertion with a Yosys witness. Inspect
each trace for the intended operands and trigger before accepting it.
"""

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

import formal_process
import sby_config

ROOT = Path(__file__).resolve().parents[1]
RUN_TIMEOUT_S = 2500


@dataclass(frozen=True)
class Mutation:
    """One RTL change and the assertion that must catch it."""

    name: str
    target: str
    task: str
    module: str
    old: str
    new: str
    assertion: str

    @property
    def proof(self) -> Path:
        """Return the registered source script."""
        return ROOT / "formal" / (self.target + ".sby")

    @property
    def harness(self) -> str:
        """Select the shared dispatch observer for both dispatch tasks."""
        name = "dispatch_vfp_frm" if self.target == "restart_dispatch" else self.target
        return name + "_formal.sv"

    def edit(self, text: str) -> str:
        """Keep a single changed function even for a register move."""
        if text.count(self.old) != 1:
            raise ValueError(f"{self.name} expected exactly one RTL match")
        text = text.replace(self.old, self.new)
        if self.name.startswith("adjacent-"):
            # Use both live selector entries. An extra history flop would
            # need its own invariant in the unmodified induction.
            pair = (
                "  wire neighbours = select_valid_q[0] && select_q[0] == {3'd0, 2'd1, 2'd1} &&\n"
                "      select_valid_q[1] && select_q[1] == {3'd5, 2'd1, 2'd2};\n"
            )
            anchor = "  always_ff @(posedge i_clk) begin\n    if (i_rst) o_valid"
            if self.name == "adjacent-merge":
                # The conversion reads the flags before their declaration.
                decl = "  logic [ 4:0] fd_flags;\n"
                if text.count(decl) != 1:
                    raise ValueError(decl)
                text = text.replace(decl, "")
                pair = decl + pair
                anchor = "  logic [3:0] div_ready,"
            if text.count(anchor) != 1:
                raise ValueError(anchor)
            text = text.replace(anchor, pair + anchor)
        if self.name == "aes-dm":
            anchor = "added = ((s1_op == vec_pkg::VA_Z) ? s1_state : shifted) ^ s1_key;"
            if text.count(anchor) != 1:
                raise ValueError(anchor)
            text = text.replace(
                anchor, anchor + "\n    if (s1_op == vec_pkg::VA_DM) added = shifted;"
            )
        return text

    def debug_config(self, text: str) -> str:
        """Prepare the selected task for bounded replay and witness capture."""
        prefix = self.task + ": "
        mode = (
            "prove"
            if (self.task.endswith("prove") or self.target == "vec_crypto_bypass")
            else "bmc"
        )
        if text.count(prefix + "mode " + mode) != 1:
            raise ValueError(self.task)
        text = text.replace(prefix + "mode " + mode, prefix + "mode bmc")
        # The pinned aiw2yw converter cannot replay the ABC counterexample
        # when a folded input is absent from the AIG witness map. Use the
        # same BTOR engine for both sides of these private BMC replays.
        if self.target in {
            "vec_scalar_insert_vstart",
            "vec_int_mask_vstart",
            "vec_fp_ordered_more_xprop",
        }:
            text = text.replace(prefix + "abc bmc3 -g", prefix + "btor btormc")
        # Keep looking after helper-invariant or faster-path failures so the
        # original assertion is still mandatory and captured in the diagnostic log.
        if self.name in {
            "carry-high",
            "clmul-align",
            "cross-term",
            "crypto-interlock",
            "aes-interlock",
            "aes-early-data",
        }:
            text = text.replace(
                "smtbmc --nopresat boolector -- --noincr",
                "smtbmc --keep-going boolector",
            )
            text = text.replace("smtbmc boolector", "smtbmc --keep-going boolector")
        # Witnesses for long arithmetic may exceed a short induction horizon.
        suffix = "prove" if self.task.endswith("prove") else "bmc"
        cover = self.task.removesuffix(suffix) + "cover"
        depth = int(text.split(cover + ": depth ", 1)[1].split()[0])
        old = int(text.split(prefix + "depth ", 1)[1].split()[0])
        # These negative controls all have a first-transaction witness.
        # Include reset, launch and the observation edge. A half operation
        # also exercises ready prediction on the mixed-format divider.
        # Only the private BMC copies use these depths. The same assertion
        # location and a nonempty witness remain mandatory for each edit.
        latency = {
            "vec_int_lane_opt_equiv": 3,
            "vec_aes_group_equiv": 4,
            "vec_ghash_karatsuba_equiv": 5,
            "vec_fp_estimate_multi_equiv": 4,
            "vec_fdivsqrt_multi_equiv": 13,
        }.get(self.target)
        if latency is not None:
            depth = latency + 3
        elif self.target == "fp_engine_area_equiv":
            depth = {
                "i2f-fast": 6,
                "fcvtmod-extension": 32,
                "tininess": 48,
                "sqrt-sticky": 64,
            }[self.name]
        elif self.target == "vec_fp_lane_dead_ff_equiv":
            # Run the cover program with concrete arithmetic and Yosys
            # witness replay. The adjacent cases use 25 BMC frames here.
            # CI checks the symbolic leaf contracts separately by induction.
            lane = self.task.removesuffix("_prove")
            text = text.replace(
                f"{self.task} {lane} lane\n", f"{self.task} {lane} lane_example\n"
            )
            text = text.replace(prefix + "smtbmc boolector\n", "")
            depth = 25 if self.name.startswith("adjacent-") else 44
            command = next(
                line
                for line in text.splitlines()
                if line.startswith(prefix + "read_slang ")
            )
            text = text.replace(
                command, command.replace("-DSYNTHESIS", "-GCOVER_MODE=1 -DSYNTHESIS")
            )
        elif self.target == "vec_fixed_mul_div_equiv":
            # Restore the concrete datapath for the diagnostic transaction.
            width = self.task.split("_")[0]
            text = text.replace(
                f"{self.task} {width} products", f"{self.task} {width} replay"
            )
            text = text.replace("-GPRODUCTS=1 ", "")
            # A bad byte sign now also trips the input-extension check.
            # Continue until the architectural dot result fails as well.
            engine = (
                "smtbmc --keep-going boolector"
                if self.name == "byte-sign"
                else "btor btormc"
            )
            text = text.replace(prefix + "btor btormc --checkall", prefix + engine)
            # Keep the full divider response window in the diagnostic replay.
            depth = 96 if self.name == "div-zero" else 24
        elif self.target == "vec_crypto_bypass":
            depth = 20
        elif self.target == "vec_fp_ordered_more_xprop":
            # The first feedback sample is visible by cycle 13.
            depth = 16
        elif self.target == "fp_div_unit_opt_equiv":
            # Both probes observe the first radix digit or its successor.
            depth = 8
        elif self.name == "half-integer-limit":
            # The private replay adds one assumption for its directed input.
            check = "select -assert-count 4 t:$check r:FLAVOR=assume %i"
            if text.count(check) != 1:
                raise ValueError(f"{self.name} expected one assumption-count guard")
            text = text.replace(check, check.replace("count 4", "count 5"))
        elif self.target == "vec_mask_bit_equiv":
            depth = 12
        else:
            depth = max(old, depth)
        return text.replace(prefix + f"depth {old}\n", prefix + f"depth {depth}\n")

    def replay_inputs(self) -> str:
        """Drive the same diagnostic transaction in both private copies."""
        if self.target == "vec_fp_lane_dead_ff_equiv":
            pairs = int(self.name.startswith("adjacent-"))
            pick = {"wide-b": 23, "wide-nv": 22, "adjacent-merge": 12}.get(self.name, 6)
            return f"""always @(posedge i_clk)
    if (cycle == 0) assume (raw_i_signed == {pairs} && raw_i_a[7:0] == {pick});"""
        if self.target == "vec_fdivsqrt_multi_equiv":
            # Concrete half-precision transactions keep BMC fast on the
            # radix-4 recurrence while triggering each intended fault.
            sqrt, rm, lhs, rhs = {
                "sqrt-pair": (1, 0, "16'h4000", "16'h0000"),
                "div-count": (0, 0, "16'h3c00", "16'h4200"),
                "div-sticky": (0, 0, "16'h3c00", "16'h4200"),
                "div-carry": (1, 3, "16'h43ff", "16'h0000"),
                "last-busy": (0, 0, "16'h3c00", "16'h3c00"),
            }[self.name]
            return f"""always @(posedge i_clk) begin
    assume (i_rst == !seen && i_valid == (seen && !pending));
    assume (i_fmt == 1 && i_sqrt == {sqrt} && i_rm == {rm});
    assume (i_a == {lhs} && i_b == {rhs});
  end"""
        if self.target == "vec_fixed_mul_div_equiv":
            # Unsigned dot with bit 7 set, half an LSB rounded to even,
            # inactive saturating add, unsigned divide by zero.
            op, a, b = {
                "byte-sign": (40, 128, 1),
                "tie-even": (42, 1, 1),
                "masked-sat": (32, 255, 1),
                "div-zero": (32, 1, 0),
            }[self.name]
            fixed = int(self.name in {"tie-even", "masked-sat"})
            active = int(self.name != "masked-sat")
            return f"""always @(posedge clk) begin
    assume (f == {op} && !vx && integer_form == {fixed} && active == {active});
    assume (a == {a} && b == {b} && c == 0 && rm == 1);
  end"""
        if self.target == "vec_crypto_bypass":
            kind = 0 if self.name in {"aes-interlock", "aes-early-data"} else 1
            return f"""always @(posedge clk) begin
    assume (kind == {kind} && gap == 0 && lmul == 0 && vl == 4);
    assume (dependency == 1 && seed == 0 && key == 0);
  end"""
        if self.target == "fp_div_unit_opt_equiv":
            return """always @(posedge i_clk) begin
    assume (i_rst_n == seen && !i_kill && dbl && i_rm == 0);
    assume (i_src1 == 64'h3ff0000000000000 && i_src2 == 64'h4008000000000000);
  end"""
        if self.target == "vec_ghash_karatsuba_equiv":
            # Only the diagnostic replay fixes data and ownership. Use
            # concrete values for the partial products on both sides.
            carry = int(self.name != "cross-term")
            return f"""always @(posedge i_clk) begin
    assume (i_rst == !seen && i_valid == seen && i_carry == {carry});
    assume (i_high && i_c1_en);
    assume (i_a == 64'h8000000000000000 && i_b == i_a && i_a1 == i_a && i_b1 == i_b);
    // Quarter product [3][3] has bit 30 set and byte row 7 has bit 126 set.
    assume (g_rows.p == (512'd1 << 510) && g_rows.odd_rows == (512'd1 << 510));
    // Byte reversal moves bit 64 to bit 7 of the upper half in each operand.
    assume (i_vd == 128'h10000000000000000 && i_vs2 == i_vd && i_vs1 == 0);
    assume (ll == 0 && lh == 0 && hl == 0 && hh == (128'd1 << 14));
  end"""
        if self.name == "half-integer-limit":
            # RNE rounds 65584 to a nonzero fraction at the mutant's overflow
            # exponent, so the boxed value differs even when both flags match.
            return """always @(posedge i_clk) begin
    if (age == 0)
      assume (i_op == FCVT_S_W && i_half && i_rm == 0 && i_src1 == 64'd65584);
  end"""
        if self.target == "fp_engine_area_equiv":
            # Inexact root, nonzero integer, negative modular result and a
            # tiny inexact narrowing conversion. Launch once after reset.
            opcode, operand = {
                "sqrt-sticky": ("FSQRT_S", "ffffffff40000000"),
                "i2f-fast": ("FCVT_D_W", "0000000000000001"),
                "fcvtmod-extension": ("FCVTMOD_W_D", "bff0000000000000"),
                "tininess": ("FCVT_S_D", "3690000000000000"),
            }[self.name]
            return f"""logic kicked = 0;
  always @(posedge i_clk) begin
    assume (i_rst_n == seen && !kill);
    assume (i_rs_issue.valid == (seen && !kicked));
    assume (op == {opcode} && i_rs_issue.src1_value == 64'h{operand});
    assume (i_rs_issue.rm == 0);
    kicked <= seen;
  end"""
        return ""

    def inputs(self) -> tuple[Path, list[int]]:
        """Resolve inputs through the selected task, without invoking SBY."""
        cfg = sby_config.source(self.proof).task(self.task)
        rtl = self.proof.parent / cfg.files[self.module + ".sv"]
        self.edit(rtl.read_text())
        self.debug_config(self.proof.read_text())
        harness = self.proof.parent / cfg.files[self.harness]
        lines = [
            n
            for n, line in enumerate(harness.read_text().splitlines(), 1)
            if self.assertion in line and "assert" in line
        ]
        if not lines:
            raise ValueError(f"{self.name} missing expected assertion")
        return rtl.resolve().relative_to(ROOT), lines


MUTATIONS = (
    Mutation(
        "restart-bit",
        "restart_pkg",
        "bmc",
        "riscv_pkg",
        "vector_restart_ok[0] = vector_dot4(insn)",
        "vector_restart_ok[0] = f == 6'h10 || vector_dot4(insn)",
        "!ok[0]",
    ),
    Mutation(
        "restart-local",
        "restart_dispatch",
        "q0r0_bmc",
        "dispatch",
        "((slot1_is_varith && !(VECTOR",
        "((slot1_is_varith && i_from_id_to_ex.insn_bits[31:26] != 6'h10 && !(VECTOR",
        "req.vec_illegal",
    ),
    Mutation(
        "restart-queue",
        "restart_dispatch",
        "q1r1_bmc",
        "dispatch",
        "(i_vec_restart_forbidden && i_vec_vstart_nonzero);",
        "1'b0;",
        "req.vec_illegal",
    ),
    Mutation(
        "restart-registered",
        "restart_dispatch",
        "q0r1_bmc",
        "dispatch",
        "!i_vec_restart_ok[0];",
        "1'b0;",
        "req.vec_illegal",
    ),
    Mutation(
        "fp-insert",
        "vec_scalar_insert_vstart",
        "insert_fp_bmc",
        "vec_fp_exec",
        "idx_q == 0 && vl_q != 0",
        "idx_q < vl_q",
        "assert (insert)",
    ),
    Mutation(
        "int-insert",
        "vec_scalar_insert_vstart",
        "insert_int_bmc",
        "vec_int_exec",
        "vstart_q == 0 && vl_q != 0",
        "vstart_q < vl_q",
        "assert (insert)",
    ),
    Mutation(
        "frm-static",
        "dispatch_vfp_frm",
        "bmc",
        "riscv_pkg",
        "6, 7, 10, 11, 12, 14, 15, 21, 22, 23: vector_fp_uses_frm",
        "7, 10, 11, 12, 14, 15, 21, 22, 23: vector_fp_uses_frm",
        "req.fp_dyn_rm",
    ),
    Mutation(
        "frm-dynamic",
        "dispatch_vfp_frm",
        "bmc",
        "riscv_pkg",
        "insn[19:15] == 0 || insn[19:15] == 5;",
        "insn[19:15] == 0;",
        "req.fp_dyn_rm",
    ),
    Mutation(
        "continuation",
        "vec_fp_ordered_more_xprop",
        "bmc",
        "vec_fp_exec",
        "if (i_rst || accept_instruction) ordered_more_q <= 1'b0;",
        "if (1'b0) ordered_more_q <= 1'b0;",
        "!dut.feedback_q",
    ),
    Mutation(
        "suffix",
        "vec_int_mask_vstart",
        "bmc",
        "vec_int_exec",
        ".i_first(ms_first_q)",
        ".i_first(ms_first_q && (vstart_q == 16'd0))",
        "assert (suffix_matches)",
    ),
    Mutation(
        "byte-sign",
        "vec_fixed_mul_div_equiv",
        "w32_bmc",
        "vec_mul_lane",
        "x_signed <= i_op[3] ? i_op[1]",
        "x_signed <= i_op[3] ? !i_op[1]",
        "assert (dut.mul_result",
    ),
    Mutation(
        "tie-even",
        "vec_fixed_mul_div_equiv",
        "w16_bmc",
        "vec_int_exec",
        "guard_bit && (sticky || odd)",
        "guard_bit",
        "assert (dut.fx_result",
    ),
    Mutation(
        "masked-sat",
        "vec_fixed_mul_div_equiv",
        "w8_bmc",
        "vec_int_exec",
        "      o_sat <= gm_sat || (fx_valid_q && (|(fx_sat & fx_be_q)));",
        "      o_sat <= gm_sat || (fx_valid_q && (|fx_sat));",
        "assert (active && first",
    ),
    Mutation(
        "div-zero",
        "vec_fixed_mul_div_equiv",
        "w32_bmc",
        "vec_div_lane",
        "if (is_div_by_zero) o_result <= rem_q ? signed_mag : '1;",
        "if (is_div_by_zero) o_result <= rem_q ? signed_mag : '0;",
        "assert (dut.div_result",
    ),
    Mutation(
        "group-fast",
        "vec_opve_head_bounds",
        "bmc",
        "vec_unit",
        "assign group_fast = group_head && varith_commit_only;",
        "assign group_fast = group_head;",
        "assert (dut.group_fast",
    ),
    Mutation(
        "aes-early-data",
        "vec_crypto_bypass",
        "v128_bmc",
        "vec_crypto_exec",
        "aes_now[p] = {active[2], active[0]};",
        "aes_now[p] = {active[2], 1'b0};",
        "assert (match_aes)",
    ),
    Mutation(
        "aes-interlock",
        "vec_crypto_bypass",
        "v128_bmc",
        "vec_unit",
        "crypto_left_q[i] <= crypto_next.valid ? (crypto_aes ? 3'd5 : 3'd7) : 3'd0;",
        "crypto_left_q[i] <= crypto_next.valid ? (crypto_aes ? 3'd6 : 3'd7) : 3'd0;",
        "assert (viq.crypto_left_q[0] < 6)",
    ),
    Mutation(
        "crypto-interlock",
        "vec_crypto_bypass",
        "v128_bmc",
        "vec_unit",
        "crypto_left_q[i] <= crypto_next.valid ? (crypto_aes ? 3'd5 : 3'd7) : 3'd0;",
        "crypto_left_q[i] <= crypto_next.valid ? (crypto_aes ? 3'd5 : 3'd6) : 3'd0;",
        "assert (cycle - first_cycle",
    ),
    Mutation(
        "sqrt-sticky",
        "fp_engine_area_equiv",
        "full_prove",
        "fp_engine",
        ": r_nonzero;",
        ": 1'b0;",
        "assert (gold.rem_nz_q",
    ),
    Mutation(
        "i2f-fast",
        "fp_engine_area_equiv",
        "full_prove",
        "fp_engine",
        "state_d = ST_I2F_NORM;",
        "state_d = ST_I2F_ROUND;",
        "assert (gold.state_q ==",
    ),
    Mutation(
        "fcvtmod-extension",
        "fp_engine_area_equiv",
        "specialized_prove",
        "fp_engine",
        "{{32{r_q[79]}}, r_q[79:48]}",
        "{(dec_q.alt ? 32'b0 : {32{r_q[79]}}), r_q[79:48]}",
        "assert ({gr, gf}",
    ),
    Mutation(
        "tininess",
        "fp_engine_area_equiv",
        "full_prove",
        "fp_engine",
        "flags_d.uf = tiny_q && inexact_q;",
        "flags_d.uf = !tiny_q && inexact_q;",
        "assert ({gr, gf}",
    ),
    Mutation(
        "adjacent-flags",
        "vec_fp_lane_dead_ff_equiv",
        "specialized_prove",
        "vec_fp_lane",
        "o_flags  <= flags;",
        "o_flags  <= neighbours ? flags | {widen_a_nv, 4'b0} : flags;",
        "assert ({gy, gf}",
    ),
    Mutation(
        "adjacent-width",
        "vec_fp_lane_dead_ff_equiv",
        "specialized_prove",
        "vec_fp_lane",
        "o_result <= result;",
        "o_result <= neighbours && select_q[1][1:0] == 2 ? {32'hffffffff, result[31:0]} : result;",
        "assert ({gy, gf}",
    ),
    Mutation(
        "adjacent-hold",
        "vec_fp_lane_dead_ff_equiv",
        "specialized_prove",
        "vec_fp_lane",
        "o_result <= result;",
        "if (!neighbours) o_result <= result;",
        "assert ({gy, gf}",
    ),
    Mutation(
        "adjacent-merge",
        "vec_fp_lane_dead_ff_equiv",
        "specialized_prove",
        "vec_fp_lane",
        "wide_a_nv_q <= wide_a_narrow_q && widen_a_nv;",
        "wide_a_nv_q <= (wide_a_narrow_q && widen_a_nv) || (neighbours && fd_flags[4]);",
        "assert ({gy, gf}",
    ),
    Mutation(
        "wide-b",
        "vec_fp_lane_dead_ff_equiv",
        "general_prove",
        "vec_fp_lane",
        "wide_b_narrow = narrow_q",
        "wide_b_narrow = 1'b1",
        "assert ({gold.fma_a",
    ),
    Mutation(
        "wide-nv",
        "vec_fp_lane_dead_ff_equiv",
        "specialized_prove",
        "vec_fp_lane",
        "wide_nv_q[riscv_pkg::FpPipeDepth-1]",
        "wide_nv_q[riscv_pkg::FpPipeDepth-2]",
        "assert ({gy, gf}",
    ),
    Mutation(
        "f2i-tiny",
        "vec_f2i_multi_equiv",
        "prove",
        "vec_f2i_multi",
        "assign tiny = e < -15'sd1;",
        "assign tiny = 1'b0;",
        "assert (dut.discard",
    ),
    Mutation(
        "f2i-big",
        "vec_f2i_multi_equiv",
        "prove",
        "vec_f2i_multi",
        "assign big = !special && e > imax;",
        "assign big = 1'b0;",
        "assert (dut.discard",
    ),
    Mutation(
        "f2i-fit",
        "vec_f2i_multi_equiv",
        "prove",
        "vec_f2i_multi",
        "rounded < limit) :",
        "rounded <= limit) :",
        "assert (result ==",
    ),
    Mutation(
        "f2i-tag",
        "vec_f2i_multi_equiv",
        "prove",
        "vec_f2i_multi",
        "o_fmt <= fmt_q[4];",
        "o_fmt <= fmt_q[3];",
        "assert (fmt ==",
    ),
    Mutation(
        "i2f-sign",
        "vec_i2f_multi_equiv",
        "prove",
        "vec_i2f_multi",
        "signed_q && raw[7]",
        "1'b0",
        "dut.magnitude ==",
    ),
    Mutation(
        "i2f-guard",
        "vec_i2f_multi_equiv",
        "prove",
        "vec_i2f_multi",
        "win[63:53], win[52]",
        "win[63:53], win[51]",
        "assert (result ==",
    ),
    Mutation(
        "i2f-carry",
        "vec_i2f_multi_equiv",
        "prove",
        "vec_i2f_multi",
        "carry = rounded[11];",
        "carry = rounded[12];",
        "assert (result ==",
    ),
    Mutation(
        "sqrt-pair",
        "vec_fdivsqrt_multi_equiv",
        "half_prove",
        "vec_fdivsqrt_multi",
        "rad   <= exp_a[0] ? {sig_a, 1'b0} : {1'b0, sig_a};",
        "rad   <= exp_a[0] ? {1'b0, sig_a} : {sig_a, 1'b0};",
        "assert (dut.rad",
    ),
    Mutation(
        "div-count",
        "vec_fdivsqrt_multi_equiv",
        "half_prove",
        "vec_fdivsqrt_multi",
        "if (cnt == 5'd0) state <= POST;",
        "if (cnt == 5'd1) state <= POST;",
        "assert (dut.state == g_state);",
    ),
    Mutation(
        "div-sticky",
        "vec_fdivsqrt_multi_equiv",
        "half_prove",
        "vec_fdivsqrt_multi",
        "rem_nz = (rem != '0) || (fmt_q == 2'd2 && q_shifted[0]);",
        "rem_nz = 1'b0;",
        "assert ((dut.win[0] || dut.xsticky)",
    ),
    Mutation(
        "div-carry",
        "vec_fdivsqrt_multi_equiv",
        "half_prove",
        "vec_fdivsqrt_multi",
        "carry ? ef1 :",
        "1'b0 ? ef1 :",
        "assert (result == oracle_res",
    ),
    Mutation(
        "last-busy",
        "vec_fdivsqrt_multi_equiv",
        "mixed_prove",
        "vec_fdivsqrt_multi",
        ": state == OUT;",
        ": 1'b0;",
        "assert (ready ==",
    ),
    Mutation(
        "estimate-parity",
        "vec_fp_estimate_multi_equiv",
        "half_prove",
        "vec_fp_estimate_multi",
        "{exp_s1_q[0], sig7_s1_q[6:1]}",
        "{!exp_s1_q[0], sig7_s1_q[6:1]}",
        "assert (fmt == exp_fmt[3]",
    ),
    Mutation(
        "estimate-stop",
        "vec_fp_estimate_multi_equiv",
        "half_prove",
        "vec_fp_estimate_multi",
        "else if (out_exp_s2_q > max_exp_s3) begin",
        "else if (out_exp_s2_q >= max_exp_s3) begin",
        "assert (fmt == exp_fmt[3]",
    ),
    Mutation(
        "estimate-overflow",
        "vec_fp_estimate_multi_equiv",
        "half_prove",
        "vec_fp_estimate_multi",
        "overflow_fp(fmt_s2_q, sign_s2_q, rm_s2_q)",
        "overflow_fp(fmt_s2_q, sign_s2_q, 3'd0)",
        "assert (fmt == exp_fmt[3]",
    ),
    Mutation(
        "zero-tie",
        "vec_fp_misc_multi_equiv",
        "prove",
        "vec_fp_misc_multi",
        "a.zero && b.zero && a.sign",
        "a.zero && b.zero && !a.sign",
        "assert (result ==",
    ),
    Mutation(
        "compare-nan",
        "vec_fp_misc_multi_equiv",
        "prove",
        "vec_fp_misc_multi",
        "nv = unordered;",
        "nv = invalid;",
        "assert (result ==",
    ),
    Mutation(
        "clmul-align",
        "vec_ghash_karatsuba_equiv",
        "prove",
        "vec_clmul_lane",
        "{p1[1], p1[0]}",
        "{p1[1] >> 1, p1[0]}",
        "assert (y == r)",
    ),
    Mutation(
        "cross-term",
        "vec_ghash_karatsuba_equiv",
        "prove",
        "vec_ghash_shared",
        "p_mid ^ p_ll ^ p_hh",
        "p_mid ^ p_ll",
        "assert (original.full",
    ),
    Mutation(
        "carry-high",
        "vec_ghash_karatsuba_equiv",
        "prove",
        "vec_ghash_shared",
        "s0_high <= i_high;",
        "s0_high <= !i_high;",
        "assert (cr == d2)",
    ),
    Mutation(
        "carry-delay",
        "vec_ghash_karatsuba_equiv",
        "prove",
        "vec_ghash_shared",
        "o_carry_valid <= !i_rst && c_valid_q[3];",
        "o_carry_valid <= !i_rst && c_valid_q[2];",
        "assert (eq[1]",
    ),
    Mutation(
        "aes-top",
        "vec_aes_group_equiv",
        "prove",
        "vec_aes_group",
        "sub_input[127:96] = i_key[127:96]",
        "sub_input[127:96] = i_state[127:96]",
        "assert (dut.s1_sub[127:96]",
    ),
    Mutation(
        "aes-round",
        "vec_aes_group_equiv",
        "prove",
        "vec_aes_group",
        "s1_rnd[0] ? s1_key_sub",
        "!s1_rnd[0] ? s1_key_sub",
        "assert (result == gold.s2_sched)",
    ),
    Mutation(
        "aes-dm",
        "vec_aes_group_equiv",
        "prove",
        "vec_aes_group",
        "VA_DM: o_result <= inv_mixed;",
        "VA_DM: o_result <= inv_mixed ^ s1_key;",
        "assert (result == gold.inv_mixed)",
    ),
    Mutation(
        "id-inactive",
        "vec_mask_bit_equiv",
        "v128_prove",
        "vec_mask_bit",
        "CountBits'(s1_op == vec_pkg::VK_ID)",
        "CountBits'(s1_op == vec_pkg::VK_ID && s1_act)",
        "assert ({dut.count_q",
    ),
    Mutation(
        "mask-first",
        "vec_mask_bit_equiv",
        "v128_prove",
        "vec_mask_bit",
        "s1_first <= s0_first;",
        "s1_first <= i_first;",
        "assert (gold.s1_first",
    ),
    Mutation(
        "rotate-default",
        "vec_int_lane_opt_equiv",
        "prove",
        "vec_int_lane",
        "s0_shift_rot && r",
        "(s0_op == vec_pkg::VI_ROR) && r",
        "assert (gold.s1_shift",
    ),
    Mutation(
        "wrap",
        "vec_int_lane_opt_equiv",
        "prove",
        "vec_int_lane",
        "P + D >= W ? fill_r",
        "P + D > W ? fill_r",
        "assert (gold.s1_shift",
    ),
    Mutation(
        "count-halves",
        "vec_int_lane_opt_equiv",
        "prove",
        "vec_int_lane",
        "s1_lz8[2*i+1] == 8",
        "s1_lz8[2*i] == 8",
        "assert (y == r)",
    ),
    Mutation(
        "divider-setup",
        "fp_div_unit_opt_equiv",
        "prove",
        "fp_div_unit",
        "assign bias_ew = is_d ? EW'(1023) : (is_h ? EW'(15) : EW'(127));",
        "assign bias_ew = is_d ? EW'(1022) : (is_h ? EW'(15) : EW'(127));",
        "assert (dut.exp_diff_q ==",
    ),
    Mutation(
        "divider-digit",
        "fp_div_unit_opt_equiv",
        "prove",
        "fp_div_unit",
        "trial[0] = {1'b0, rem16};",
        "trial[0] = '0;",
        "assert (gold.digit",
    ),
    Mutation(
        "half-bias",
        "fp16_fma_fold_equiv",
        "half_bmc",
        "fp_fma_pipe",
        "r1_half ? ExpW'(15)",
        "r1_half ? ExpW'(14)",
        "assert (dut.u_pipe.r5_bt ==",
    ),
    Mutation(
        "half-round",
        "fp16_fma_fold_equiv",
        "half_bmc",
        "fp_fma_pipe",
        "assign rnd  = r6_top[44];",
        "assign rnd  = r6_top[43];",
        "assert (dut_result == 64'(gold_result)",
    ),
    Mutation(
        "half-tail-box",
        "fp16_fma_fold_equiv",
        "scalar_fp16_bmc",
        "fp_fma_pipe",
        "joined ? {48'hFFFF_FFFF_FFFF, result} : x6_result;",
        "joined ? {48'h0, result} : x6_result;",
        "assert (dut_result == gold_result);",
    ),
    Mutation(
        "half-tail-format",
        "fp16_fma_fold_equiv",
        "scalar_fp16_bmc",
        "fp_fma_pipe",
        "joined ? {48'hFFFF_FFFF_FFFF, result} : x6_result;",
        "joined ? {48'hFFFF_FFFF_FFFF, result ^ 16'(!x0_half)} : x6_result;",
        "assert (dut_result == gold_result);",
    ),
    Mutation(
        "wide-tail-format",
        "fp16_fma_fold_equiv",
        "scalar_bmc",
        "fp_fma_pipe",
        "joined ? {48'hFFFF_FFFF_FFFF, result} : x6_result;",
        "joined ? {48'hFFFF_FFFF_FFFF, result} : (x6_result ^ 64'(x0_half));",
        "assert (dut_result == gold_result);",
    ),
    Mutation(
        "half-integer-limit",
        "fp_engine_half",
        "bmc",
        "fp_engine",
        "fast_i2f_h_overflow = (fast_i2f_lz_q < 6'd48);",
        "fast_i2f_h_overflow = (fast_i2f_lz_q < 6'd47);",
        "assert (result == held.value)",
    ),
    Mutation(
        "widen-bias",
        "vec_f2f_widen_equiv",
        "bmc",
        "vec_f2f_widen",
        "11'd896 : 11'd112",
        "11'd896 : 11'd113",
        "assert ({result_q, invalid_q, 4'b0} ==",
    ),
    Mutation(
        "ordered-format",
        "vec_ordered_sum_equiv",
        "request_bmc",
        "vec_ordered_sum",
        ".i_double(i_dw == 2'd3)",
        ".i_double(i_dw != 2'd3)",
        "u_add.i_a == (wide ? dut_add_a_q",
    ),
)


def run(mutation: Mutation, folder: Path) -> None:
    """Reject parse errors, timeouts, unrelated failures and empty witnesses."""
    relative, lines = mutation.inputs()
    folder.mkdir(parents=True, exist_ok=False)
    proof = sby_config.stage_proof(mutation.proof, ROOT, folder)
    proof.write_text(mutation.debug_config(proof.read_text()))
    if stimulus := mutation.replay_inputs():
        # Append after all assertions so the checked line numbers stay fixed.
        harness = proof.with_name(mutation.harness)
        body, end, tail = harness.read_text().rpartition("endmodule")
        if not end or tail.strip():
            raise ValueError(mutation.harness)
        harness.write_text(body + "  " + stimulus + "\nendmodule" + tail)
    for label in ("baseline", "mutant"):
        if label == "mutant":
            rtl = folder / relative
            rtl.write_text(mutation.edit(rtl.read_text()))
        dest = folder / label
        log = folder / (label + ".log")
        with log.open("w") as output:
            result = formal_process.run(
                ["sby", "-f", "-d", str(dest), proof.name, mutation.task],
                cwd=proof.parent,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=RUN_TIMEOUT_S,
                check=False,
            )
        text = log.read_text()
        if label == "baseline":
            if result.returncode != 0 or "DONE (PASS, rc=0)" not in text:
                raise RuntimeError(f"baseline failure in {log}")
            continue
        failures = [
            line
            for line in text.splitlines()
            if "failed assertion " in line or "Assert failed in " in line
        ]
        expected = re.compile(
            re.escape(mutation.harness) + r":(?:" + "|".join(map(str, lines)) + r")\b"
        )
        if (
            result.returncode != 2
            or "DONE (FAIL, rc=2)" not in text
            or not any(expected.search(line) for line in failures)
            or not any(
                trace.stat().st_size for trace in dest.glob("engine_*/trace*.yw")
            )
        ):
            raise RuntimeError(f"missing intended counterexample in {log}")
        print(mutation.name, log, flush=True)


def main() -> None:
    """Validate the inventory or collect counterexamples in separate directories."""
    choices = {m.name: m for m in MUTATIONS}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", choices=["all", *choices])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.run:
        for m in MUTATIONS:
            m.inputs()
        print(f"Checked {len(choices)} mutations without executing proofs")
        return
    if args.out is None:
        parser.error("choose an output directory with --out")
    for m in MUTATIONS if args.run == "all" else [choices[args.run]]:
        run(m, args.out.resolve() / m.name)


if __name__ == "__main__":
    main()
