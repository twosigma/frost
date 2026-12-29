/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// verilog_syntax: parse-as-module-body

// Only numerical payloads are substituted. The unit lemmas supply the
// function of the sampled pins. Keep every enable, format, selector, NV
// delay, FMA output width mux and lane output register in the comparison.
function automatic logic [68:0] extend_result(input logic [68:0] bits_in, input logic [1:0] fmt);
  case (fmt)
    0: extend_result = {bits_in[68:64], 56'd0, bits_in[7:0]};
    1: extend_result = {bits_in[68:64], 48'd0, bits_in[15:0]};
    2: extend_result = {bits_in[68:64], 32'd0, bits_in[31:0]};
    default: extend_result = bits_in;
  endcase
endfunction
(* keep *) wire [68:0] misc_data = extend_result(misc_value, dut.misc_fmt);
(* keep *) wire [68:0] div_data = extend_result(div_value, dut.div_fmt);
(* keep *) wire [68:0] estimate_data = extend_result(estimate_value, dut.estimate_fmt);
(* keep *) wire [68:0] f2i_data = extend_result(f2i_value, dut.f2i_iw);
(* keep *) wire [68:0] i2f_data = extend_result(i2f_value, dut.i2f_fmt);
(* keep *) wire [68:0] data2 = cv_value[2];
(* keep *) wire [68:0] data3 = cv_value[3];
(* keep *) wire [68:0] dut_fd_data = add_b[9] ? 69'h40000000 : fd_value;
(* keep *) wire [64:0] widen_a_data = add_b[1] ? 65'h3f800000 :
    {cv_value[0][68], dut.wide_dw_q[0] == 3 ? cv_value[0][63:32] : 32'd0, cv_value[0][31:0]};
(* keep *) wire [64:0] widen_b_data = {
  cv_value[1][68], dut.wide_dw_q[0] == 3 ? cv_value[1][63:32] : 32'd0, cv_value[1][31:0]
};
// Untagged neighbours get fresh values on every edge. Only the selected
// transaction needs a saved copy of a leaf answer for the later reference.
// Hold these across reset just like the actual sampled lane answer.
(* keep *) logic [68:0] saved_leaf;
logic [64:0] ca, cb;
logic nv;
always @(posedge i_clk) begin
  if (age == 2) begin
    ca <= widen_a_data;
    cb <= widen_b_data;
  end
  if (age == 3) nv <= (aw != dw && ca[64]) || (bw != dw && cb[64]);
  if (leaf_end) begin
    case (kind)
      2: saved_leaf <= div_data;
      6: saved_leaf <= estimate_data;
      default: saved_leaf <= extend_result(dut_fd_data, dw);
    endcase
  end
end
(* keep *) wire [68:0] ref_widen_a = {ca[64], 4'b0, ca[63:0]};
(* keep *) wire [68:0] ref_widen_b = {cb[64], 4'b0, cb[63:0]};
(* keep *) wire [68:0] half_gold_data = saved_leaf;
(* keep *) wire [68:0] gold_fd_data = w_wide ? saved_leaf : fd_value;

// A callee receives the captured operation, including otherwise free
// controls on a bubble. Its return payload is relevant only with valid.
wire entry = at_entry && kind != 7;
wire [6:0] tag = {kind, aw, dw};
wire early = w_half || w_wide || w_convert || kind == 2 || kind == 6;
always @(posedge i_clk)
  if (seen) begin
    if (active) begin
      assert (age <= last && lane_shape(KIND == 2, kind, aw, bw, dw));
      if (at_entry) begin
        assert (dut.accept && {dut.entry_kind_q, dut.entry_aw_q, dut.entry_bw_q, dut.entry_dw_q} ==
                {kind, aw, bw, dw});
        if (kind == 7) begin
          assert (dut.g_bf16.u_convert.i_valid);
          assert ({dut.g_bf16.u_convert.i_narrow, dut.g_bf16.u_convert.i_rm,
                   dut.g_bf16.u_convert.i_data} == $past(
              {i_op[0], i_rm, i_a[31:0]}
          ));
        end
      end
      if (kind != 2 && age < current) begin
        assert (due[to_dut]);
        if (age >= 2) assert (slots[to_dut-1] && dut.select_q[to_dut-1] == tag);
      end
      if (kind != 2 && age == current) assert (due[0]);
      if (early && returned) begin
        if (w_convert)
          assert (dut_matched == ref_widen_a);
          else begin
            assert (dut_matched == (saved_leaf | {w_wide && nv, 68'd0}));
            if (dw != 3) assert (saved_leaf[63:32] == 0);
            if (dw == 1) assert (saved_leaf[31:16] == 0);
          end
      end
    end
    if (dut.accept) begin
      assert (lane_shape(
          KIND == 2, dut.entry_kind_q, dut.entry_aw_q, dut.entry_bw_q, dut.entry_dw_q
      ));
      assert (dut.u_misc.i_valid == (dut.entry_kind_q == 1));
      assert (dut.u_div.i_valid == (dut.entry_kind_q == 2));
      assert (dut.u_f2i.i_valid == (dut.entry_kind_q == 3));
      assert (dut.u_i2f.i_valid == (dut.entry_kind_q == 4));
      assert (dut.u_estimate.i_valid == (dut.entry_kind_q == 6));
      assert (dut.g_bf16.u_convert.i_valid == (dut.entry_kind_q == 7));
      if (dut.entry_kind_q != 2)
        assert (dut.accept_depth > 0 && dut.accept_depth <= 9 && latest == dut.accept_depth + 1);
    end
    assert (dut.result_valid == (slots[0] || dut.div_v));
    if (entry) begin
      assert ({gold.entry_kind_q, gold.entry_op_q, gold.entry_aw_q, gold.entry_bw_q,
               gold.entry_dw_q, gold.entry_signed_q, gold.entry_rm_q, gold.entry_neg_prod_q,
               gold.entry_neg_add_q, gold.entry_a_q, gold.entry_b_q, gold.entry_c_q} ==
              {dut.entry_kind_q, dut.entry_op_q, dut.entry_aw_q, dut.entry_bw_q,
               dut.entry_dw_q, dut.entry_signed_q, dut.entry_rm_q, dut.entry_neg_prod_q,
               dut.entry_neg_add_q, dut.entry_a_q, dut.entry_b_q, dut.entry_c_q});
      assert (&gold.div_ready[3:1] && &gold.estimate_ready[3:1]);
    end
  end

// Compare actual leaf input ports, including the addend substitution
// for add/subtract. A widening FMA reaches the reference at age ten.
`define REF_HALF gold.g_format[1].g_units.g_half_fma.u_fma
always @(posedge i_clk)
  if (seen) begin
    assert (dut.fma_start == (dut.wide_valid_q[1] ||
            (dut.accept && dut.entry_kind_q == 0 && !dut.widening)));
    assert (gold.fma_start == (w_fma && (w_wide ? age == 10 : at_entry)));
    assert (`REF_HALF.i_valid == (entry && w_half));
    assert (gold.u_fd_fma.i_valid == (w_fma && !w_half && (w_wide ? age == 10 : at_entry)));
    if (gold.fma_start) assert (gold.fma_input_flags[3:0] == 0);
    if (entry && w_fma && !w_wide) begin
      assert (dut.u_fd_fma.i_valid && dut.u_fd_fma.i_half == w_half);
      if (w_half) begin
        assert (!dut.u_fd_fma.i_double);
        assert (dut.u_fd_fma.i_op == `REF_HALF.i_op);
        assert (dut.u_fd_fma.i_neg_prod == `REF_HALF.i_neg_prod);
        assert (dut.u_fd_fma.i_neg_add == `REF_HALF.i_neg_add);
        assert (dut.u_fd_fma.i_rm == `REF_HALF.i_rm);
        assert (dut.u_fd_fma.i_a[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_a));
        assert (dut.u_fd_fma.i_b[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_b));
        assert (dut.u_fd_fma.i_c[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_c));
      end else begin
        assert ({gold.fma_a, gold.fma_b, gold.fma_c, gold.fma_dw, gold.fma_op,
                 gold.fma_neg_prod, gold.fma_neg_add, gold.fma_rm} ==
                {dut.fma_a, dut.fma_b, dut.fma_c, dut.fma_dw, dut.fma_op,
                 dut.fma_neg_prod, dut.fma_neg_add, dut.fma_rm});
        assert ({gold.u_fd_fma.i_op, gold.u_fd_fma.i_neg_prod, gold.u_fd_fma.i_neg_add,
                 gold.u_fd_fma.i_rm, gold.u_fd_fma.i_a, gold.u_fd_fma.i_b, gold.u_fd_fma.i_c,
                 gold.u_fd_fma.i_double} ==
                {dut.u_fd_fma.i_op, dut.u_fd_fma.i_neg_prod, dut.u_fd_fma.i_neg_add,
                 dut.u_fd_fma.i_rm, dut.u_fd_fma.i_a, dut.u_fd_fma.i_b, dut.u_fd_fma.i_c,
                 dut.u_fd_fma.i_double});
      end
    end
    if (w_wide && age == 3)
      assert (dut.u_fd_fma.i_valid && !dut.u_fd_fma.i_half &&
              {dut.u_fd_fma.i_double, dut.u_fd_fma.i_op, dut.u_fd_fma.i_neg_prod,
               dut.u_fd_fma.i_neg_add, dut.u_fd_fma.i_rm, dut.u_fd_fma.i_a,
               dut.u_fd_fma.i_b, dut.u_fd_fma.i_c} ==
              {dw == 3, dut.fma_op[1:0], dut.fma_neg_prod, dut.fma_neg_add, dut.fma_rm,
               dut.fma_a, dut.fma_b, dut.fma_op[1:0] == 2 ? dut.fma_b : dut.fma_c});
    if (w_wide && age == 10)
      assert ({gold.u_fd_fma.i_double, gold.u_fd_fma.i_op, gold.u_fd_fma.i_neg_prod,
               gold.u_fd_fma.i_neg_add, gold.u_fd_fma.i_rm, gold.u_fd_fma.i_a,
               gold.u_fd_fma.i_b, gold.u_fd_fma.i_c} ==
              {dw == 3, gold.fma_op[1:0], gold.fma_neg_prod, gold.fma_neg_add, gold.fma_rm,
               gold.fma_a, gold.fma_b, gold.fma_op[1:0] == 2 ? gold.fma_b : gold.fma_c});
  end
`undef REF_HALF
for (genvar w = 1; w < 4; w++) begin : g_width
  localparam int W = 8 << w;
  `define BANK gold.g_format[w].g_units
  always @(posedge i_clk)
    if (seen) begin
      assert (`BANK.u_misc.i_valid == (entry && dut.u_misc.i_valid && dut.u_misc.i_fmt == w));
      if (`BANK.u_misc.i_valid) begin
        assert (`BANK.u_misc.i_op == dut.u_misc.i_op);
        assert (`BANK.u_misc.i_a == dut.u_misc.i_a[W-1:0]);
        assert (`BANK.u_misc.i_b == dut.u_misc.i_b[W-1:0]);
      end
      assert (`BANK.u_div.i_valid == (entry && dut.u_div.i_valid && dut.u_div.i_fmt == w));
      if (`BANK.u_div.i_valid) begin
        assert (`BANK.u_div.i_sqrt == dut.u_div.i_sqrt);
        assert (`BANK.u_div.i_rm == dut.u_div.i_rm);
        assert (`BANK.u_div.i_a == dut.u_div.i_a[W-1:0]);
        assert (`BANK.u_div.i_b == dut.u_div.i_b[W-1:0]);
      end
      assert (`BANK.u_estimate.i_valid ==
              (entry && dut.u_estimate.i_valid && dut.u_estimate.i_fmt == w));
      if (`BANK.u_estimate.i_valid) begin
        assert (`BANK.u_estimate.i_rsqrt == dut.u_estimate.i_rsqrt);
        assert (`BANK.u_estimate.i_rm == dut.u_estimate.i_rm);
        assert (`BANK.u_estimate.i_a == dut.u_estimate.i_a[W-1:0]);
      end
    end
  `undef BANK
end
for (genvar s = 0; s <= 3; s++) begin : g_src
  for (genvar d = 0; d <= 3; d++) begin : g_dst
    localparam int W = 8 << s;
    if (s >= 1 && d >= s - 1 && d <= s + 1) begin : g_f2i
      `define BANK gold.g_source[s].g_dest[d].g_f2i.u_convert
      always @(posedge i_clk)
        if (seen) begin
          assert (`BANK.i_valid ==
                  (entry && dut.u_f2i.i_valid && dut.u_f2i.i_fmt == s && dut.u_f2i.i_iw == d));
          if (`BANK.i_valid)
            assert ({`BANK.i_a,`BANK.i_rm,`BANK.i_signed} ==
                    {dut.u_f2i.i_a[W-1:0],dut.u_f2i.i_rm,dut.u_f2i.i_signed});
        end
      `undef BANK
    end
    if (d >= 1 && s >= d - 1 && s <= d + 1) begin : g_i2f
      `define BANK gold.g_source[s].g_dest[d].g_i2f.u_convert
      always @(posedge i_clk)
        if (seen) begin
          assert (`BANK.i_valid ==
                  (entry && dut.u_i2f.i_valid && dut.u_i2f.i_fmt == d && dut.u_i2f.i_iw == s));
          if (`BANK.i_valid)
            assert ({`BANK.i_a,`BANK.i_rm,`BANK.i_signed} ==
                    {dut.u_i2f.i_a[W-1:0],dut.u_i2f.i_rm,dut.u_i2f.i_signed});
        end
      `undef BANK
    end
  end
end

for (genvar d = 2; d <= 3; d++) begin : g_widened
  localparam int W = 4 << d;
  `define REF_A gold.g_source[d-1].g_dest[d].g_f2f.u_convert
  `define REF_B gold.g_widen_b[d].u_convert
  always @(posedge i_clk)
    if (seen) begin
      // Both gold's multi-stage widening converters and dut's single-stage
      // vec_f2f_widen units read the entry register directly on accept.
      assert (`REF_A.i_valid == (gold.accept && gold.entry_dw_q == d &&
                                 gold.entry_aw_q + 1 == d &&
                                 (gold.entry_kind_q == 5 || gold.widening)));
      if (`REF_A.i_valid) begin
        assert (`REF_A.i_a == gold.entry_a_q[W-1:0]);
        assert (dut.u_widen_a.i_double == (d == 3));
        assert (dut.u_widen_a.i_a[W-1:0] == gold.entry_a_q[W-1:0]);
      end
      assert (`REF_B.i_valid == (gold.accept && gold.widening && gold.entry_dw_q == d &&
                                 gold.entry_bw_q + 1 == d));
      if (`REF_B.i_valid) begin
        assert (`REF_B.i_a == gold.entry_b_q[W-1:0]);
        assert (dut.u_widen_b.i_double == (d == 3));
        assert (dut.u_widen_b.i_a[W-1:0] == gold.entry_b_q[W-1:0]);
      end
    end
  `undef REF_A
  `undef REF_B
end

// Both lanes instantiate the same narrowing converters. Each path has its own
// arbitrary payload. Check their actual sampling pins and valid ages.
`define REF_CV gold.g_source[2].g_dest[1].g_f2f.u_convert
`define DUT_CV dut.g_source[2].g_dest[1].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == (entry && `DUT_CV.i_valid));
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV
`define REF_CV gold.g_source[3].g_dest[2].g_f2f.u_convert
`define DUT_CV dut.g_source[3].g_dest[2].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == (entry && `DUT_CV.i_valid));
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV

// The current calendar covers the entire stream, including operations
// before and after the one being compared. Every valid stage has a slot
// of its own type and format. Widening converters share the FMA's slot.
for (genvar j = 0; j < 9; j++) begin : g_slot
  wire live = slots[j];
  wire [6:0] meta = dut.select_q[j];
  wire [2:0] k = meta[6:4];
  wire [1:0] a = meta[3:2];
  wire [1:0] d = meta[1:0];
  always @(posedge i_clk)
    if (seen && live) begin
      assert (k != 2);
      if (k == 0) assert (d != 0 && (j < 7 || d >= 2));
      if (k == 1) assert (j < 2 && d > 0);
      if (k == 6) assert (j < 4 && d > 0);
      if (k == 7) assert (j < 7);
      if (k inside {3, 4, 5}) begin
        assert (lane_shape(KIND == 2, k, a, a, d));
        assert (j < lane_cycles(k, a, a, d) - 2);
      end
    end
  if (j < 7) begin : g_pipe
    localparam int A = 6 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (dut.u_fd_fma.u_pipe.valid_q[A] == (live && k == 0));
        if (live && k == 0) begin
          assert (dut.u_fd_fma.half_q[A] == (d == 1));
          assert (dut.u_fd_fma.double_q[A] == (d == 3));
        end
        assert (dut.g_bf16.u_convert.valid_q[A] == (live && k == 7));
        if (age == 4 + A && w_wide) assert (dut.wide_nv_q[A] == nv);
        if (age == 2 + A && w_fma && !w_wide) assert (!dut.wide_nv_q[A]);
      end
  end else begin : g_wide
    localparam int A = 8 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (dut.wide_valid_q[A] == (live && k == 0));
        if (dut.wide_valid_q[A]) assert (dut.wide_dw_q[A] == d);
      end
  end
  if (j < 2) begin : g_misc
    wire v = j == 0 ? dut.misc_v : dut.u_misc.s0_valid;
    wire [1:0] fmt = j == 0 ? dut.misc_fmt : dut.u_misc.fmt;
    always @(posedge i_clk)
      if (seen) begin
        assert (v == (live && k == 1));
        if (v) assert (fmt == d);
        if (live && k == 5 && a < d) assert (dut.wide_dw_q[1-j] == d);
      end
  end
  if (j < 4) begin : g_estimate
    wire [3:0] valids = {dut.estimate_v, dut.u_estimate.valid_q};
    wire [3:0][1:0] fmts = {
      dut.estimate_fmt, dut.u_estimate.fmt_s2_q, dut.u_estimate.fmt_s1_q, dut.u_estimate.fmt_s0_q
    };
    always @(posedge i_clk)
      if (seen) begin
        assert (valids[3-j] == (live && k == 6));
        if (valids[3-j]) assert (fmts[3-j] == d);
      end
  end
  if (j < 6) begin : g_f2i
    wire [5:0] valids = {dut.f2i_v, dut.u_f2i.valid_q};
    always @(posedge i_clk) if (seen) assert (valids[5-j] == (live && k == 3));
    if (j == 0) begin : g_out
      always @(posedge i_clk) if (seen && dut.f2i_v) assert (dut.f2i_fmt == a && dut.f2i_iw == d);
    end else begin : g_inner
      always @(posedge i_clk)
        if (seen && live && k == 3)
          assert (dut.u_f2i.fmt_q[5-j] == a && dut.u_f2i.iw_q[5-j] == d);
    end
  end
  if (j < 8) begin : g_i2f
    wire [7:0] valids = {dut.i2f_v, dut.u_i2f.valid_q};
    always @(posedge i_clk) if (seen) assert (valids[7-j] == (live && k == 4));
    if (j == 0) begin : g_out
      always @(posedge i_clk) if (seen && dut.i2f_v) assert (dut.i2f_fmt == d && dut.i2f_iw == a);
    end else begin : g_inner
      always @(posedge i_clk)
        if (seen && live && k == 4)
          assert (dut.u_i2f.fmt_q[7-j] == d && dut.u_i2f.iw_q[7-j] == a);
    end
  end
  for (genvar s = 2; s <= 3; s++) begin : g_narrow
    always @(posedge i_clk)
      if (seen)
        assert (dut.g_source[s].g_dest[s-1].g_f2f.u_convert.v[8-j] ==
                (live && k == 5 && a == s && d == s-1));
  end
end

// Reference occupancy is a function of age alone. No assumption about
// the date, readiness or contents of a previous reference operation.
wire old_fixed = kind != 2 && kind != 6 && kind != 7;
always @(posedge i_clk)
  if (seen) begin
    if (entry) assert (gold.accept_depth == (old_fixed ? last - 2 : 0));
    assert (gold.result_valid == (active && kind != 7 && left == 1));
    if ((w_wide || w_convert) && age >= 3 && dw == 2) assert (!ca[63:32] && !cb[63:32]);
    if (w_convert && age == 2) assert (dut.wide_a_narrow_q);
    if (w_convert && age == 3) assert ({dut.wide_a_nv_q, dut.wide_a_q[1]} == ca);
  end
for (genvar j = 0; j < 16; j++) begin : g_reference
  wire live = old_fixed && age >= 2 && left == j + 1;
  always @(posedge i_clk)
    if (seen) begin
      assert (ref_slots[j] == live);
      if (live) assert (gold.select_q[j] == tag);
    end
  if (j < 2) begin : g_misc
    for (genvar w = 1; w <= 3; w++) begin : g_width
      wire v = j == 0 ? gold.misc_v[w] : gold.g_format[w].g_units.u_misc.s0_valid;
      always @(posedge i_clk) if (seen) assert (v == (live && kind == 1 && dw == w));
    end
  end
  if (j < 15) begin : g_half
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.g_format[1].g_units.g_half_fma.u_fma.v[14-j] == (live && w_half));
        if (live && w_half) assert (gold.fma_extra_flags_q[14-j] == 0);
      end
  end
  if (j < 7) begin : g_fd
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.u_fd_fma.u_pipe.valid_q[6-j] == (live && w_fma && !w_half));
        if (live && w_fma && !w_half) begin
          assert (gold.u_fd_fma.double_q[6-j] == (dw == 3));
          assert (gold.fma_extra_flags_q[6-j] == {w_wide && nv, 4'd0});
        end
      end
  end
  if (j < 9) begin : g_conv
    for (genvar s = 0; s <= 3; s++)
    for (genvar d = 0; d <= 3; d++) begin : g_pair
      if (j < 6 && s > 0 && s + 1 >= d && s <= d + 1)
        always @(posedge i_clk)
          if (seen)
            assert (gold.g_source[s].g_dest[d].g_f2i.u_convert.v[5-j] ==
                    (live && kind == 3 && aw == s && dw == d));
      if (j < 8 && d > 0 && s + 1 >= d && s <= d + 1)
        always @(posedge i_clk)
          if (seen)
            assert (gold.g_source[s].g_dest[d].g_i2f.u_convert.v[7-j] ==
                    (live && kind == 4 && aw == s && dw == d));
      if (s > 0 && d > 0 && (s + 1 == d || s == d + 1))
        always @(posedge i_clk)
          if (seen)
            assert (gold.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j] ==
                    (age == 10-j && aw == s && dw == d && (kind == 5 || w_wide)));
      if (s > 0 && s + 1 == d)
        always @(posedge i_clk)
          if (seen)
            assert (gold.g_widen_b[d].u_convert.v[8-j] ==
                    (age == 10-j && bw == s && dw == d && w_wide));
    end
  end
end

// Preserve both bypass choices and all three operands from the entry
// through the two current stages and the nine reference stages.
for (genvar j = 0; j < 9; j++) begin : g_wide
  wire live = w_wide && age == j + 2;
  always @(posedge i_clk)
    if (seen) begin
      assert (gold.wide_valid_q[j] == live);
      if (live) begin
        assert (gold.wide_aw_q[j] == aw && gold.wide_bw_q[j] == bw && gold.wide_dw_q[j] == dw);
        assert (gold.wide_a_narrow_q[j] == (aw != dw) && gold.wide_b_narrow_q[j] == (bw != dw));
      end
    end
  if (j < 2) begin : g_first
    always @(posedge i_clk)
      if (seen && live) begin
        assert (dut.wide_valid_q[j]);
        assert ({dut.wide_dw_q[j], dut.wide_op_q[j], dut.wide_neg_q[j], dut.wide_rm_q[j],
                 dut.wide_c_q[j]} == {dw, gold.wide_op_q[j], gold.wide_neg_q[j],
                                       gold.wide_rm_q[j], gold.wide_c_q[j]});
        if (j == 0) begin
          assert (dut.wide_a_narrow_q == (aw != dw) && dut.wide_b_narrow == (bw != dw));
          assert (dut.wide_a_q[0] == gold.wide_a_q[0] && dut.wide_b_q[0] == gold.wide_b_q[0]);
        end else begin
          assert ({dut.wide_a_nv_q, dut.wide_a_q[1]} == (aw == dw ? {1'b0, gold.wide_a_q[1]} : ca));
          assert ({dut.wide_b_nv_q, dut.wide_b_q[1]} == (bw == dw ? {1'b0, gold.wide_b_q[1]} : cb));
        end
      end
  end else begin : g_alignment
    always @(posedge i_clk)
      if (seen && live) begin
        assert (wide_pins == {aw == dw ? gold.wide_a_q[j] : ca[63:0],
                              bw == dw ? gold.wide_b_q[j] : cb[63:0],
                              gold.wide_c_q[j], dw, gold.wide_op_q[j],
                              gold.wide_neg_q[j], gold.wide_rm_q[j]});
        assert (nv == ((aw != dw && ca[64]) || (bw != dw && cb[64])));
      end
  end
end

// vec_fdivsqrt_multi_equiv proves the numerical result and unit date.
// Check progress here without assuming a fixed number of iterations.
// The longest path takes 13/20/34 unit clocks. A shortcut must reduce
// the remaining bound, keep the owner and pass through OUT exactly once.
wire [2:0] state = dut.u_div.state;
wire [5:0] limit = div_width == 1 ? 13 : div_width == 2 ? 20 : 34;
wire [5:0] rank = state == 0 ? 0 : state <= 3 ? limit-state :
    state == 4 ? 6'(dut.u_div.cnt)+4 : 8-state;
wire div_entry = dut.accept && dut.entry_kind_q == 2;
always @(posedge i_clk)
  if (seen) begin
    assert (div_busy == (div_entry || state != 0 || dut.div_v));
    assert ($onehot0({div_entry, state != 0, dut.div_v}));
    if (div_busy) begin
      assert (div_width != 0 && !due[10:1] && !slots);
      if (div_entry)
        assert (dut.entry_dw_q == div_width);
        else begin
          assert (!dut.accept && dut.div_fmt == div_width);
          assert (dut.kind_q == 2 && dut.dw_q == div_width);
        end
    end
    if (div_out) assert (!due[0]);
    // On immediate reuse the registered answer belongs to the old
    // operation while the entry and divider owner describe its successor.
    if ($past(seen && fire && iterative && dut.div_v)) begin
      assert (div_entry && div_out && dv && !dut.div_v);
      assert (div_width == $past(i_dw));
      assert ({df, dy} == $past(div_data));
    end
    if (state == 4) assert (dut.u_div.cnt <= limit - 8);
    if ($past(seen && !i_rst && state != 0)) begin
      assert (rank < $past(rank));
      assert (dut.div_v == ($past(state) == 7));
    end
    if (!active || kind != 2) assert (!divide_done && !divide_end);
    if (active && kind == 2) begin
      if (!divide_done) begin
        assert (div_busy && div_width == dw);
        assert (age == 1 ? div_entry : !div_entry);
        assert (age + 7'(rank) <= 7'(limit) + 1);
      end else assert (age >= 2);
      if (divide_end) assert (divide_done && div_out);
    end
    if (active && (kind == 2 || kind == 6) && age > 1)
      assert (gold.kind_q == kind && gold.dw_q == dw);
  end
for (genvar w = 1; w <= 3; w++) begin : g_iter
  localparam int F = w == 1 ? 10 : w == 2 ? 23 : 52;
  wire div = kind == 2 && dw == w;
  wire est = kind == 6 && dw == w;
  `define BANK gold.g_format[w].g_units
  always @(posedge i_clk)
    if (seen) begin
      assert (gold.div_v[w] == (div && left == 1));
      assert (gold.estimate_v[w] == (est && left == 1));
      if (div && age >= 2 && left >= 2) begin
        if (age < 6)
          assert (`BANK.u_div.state == age - 1);
          else if (left <= 6)
            assert (`BANK.u_div.state == 12 - left);
            else begin
              assert (`BANK.u_div.state == 5);
              assert (`BANK.u_div.cnt == age - 6);
            end
      end else assert (`BANK.u_div.state == 0);
      if (est && age >= 2 && left >= 2) begin
        if (age <= F + 1) begin
          assert (`BANK.u_estimate.state == 1);
          assert (`BANK.u_estimate.count_q == age - 2);
        end else assert (`BANK.u_estimate.state == 6 - left);
      end else assert (`BANK.u_estimate.state == 0);
    end
  `undef BANK
end

// The exact-one lemmas discharge the one concrete arithmetic value in
// the general lane. Keep the check on every such request, selected or not.
always @(posedge i_clk)
  if (seen) begin
    if (KIND == 2) assert (add_b == 0);
    if (add_b[0])
      assert (dut.accept && dut.widening && dut.entry_aw_q == 1 && dut.entry_bw_q == 2 &&
              dut.entry_dw_q == 2 && dut.entry_a_q == 16'h3c00 &&
              dut.entry_b_q == 32'h3f800000 && dut.entry_op_q == 2 &&
              !dut.entry_neg_prod_q && !dut.entry_neg_add_q);
    if (add_b[1])
      assert (dut.wide_valid_q[0] && dut.wide_dw_q[0] == 2 && dut.wide_a_narrow_q &&
              !dut.wide_b_narrow && dut.wide_b_q[0] == 32'h3f800000 &&
              dut.wide_op_q[0] == 2 && !dut.wide_neg_q[0]);
    if (add_b[2])
      assert (dut.wide_valid_q[1] && dut.fma_op == 2 && !dut.wide_a_nv_q && !dut.wide_b_nv_q &&
              dut.u_fd_fma.i_valid && !dut.u_fd_fma.i_double && !dut.u_fd_fma.i_half &&
              dut.u_fd_fma.i_op == 2 && !dut.u_fd_fma.i_neg_prod &&
              !dut.u_fd_fma.i_neg_add && dut.u_fd_fma.i_a == 32'h3f800000 &&
              dut.u_fd_fma.i_b == 32'h3f800000 && dut.u_fd_fma.i_c == 32'h3f800000);
    if (add_b[1]) assert (dut.select_q[8] == {3'd0, 2'd1, 2'd2});
    if (add_b[2]) assert (dut.select_q[7] == {3'd0, 2'd1, 2'd2});
    for (int n = 0; n < 7; n++)
    if (add_b[3+n])
      assert (slots[6-n] && dut.select_q[6-n] == {3'd0, 2'd1, 2'd2} && !dut.wide_nv_q[n]);
    if (active && ref_add) begin
      assert (w_wide && aw == 1 && bw == 2 && dw == 2);
      if (age <= 11) assert (add_b[age-1]);
      if (age >= 11) assert (dut_matched == 69'h40000000);
      if (age == 1)
        assert (gold.g_source[1].g_dest[2].g_f2f.u_convert.i_valid &&
                gold.g_source[1].g_dest[2].g_f2f.u_convert.i_a == 16'h3c00 &&
                gold.g_source[1].g_dest[2].g_f2f.u_convert.i_rm == 0);
      if (age >= 4 && age <= 10)
        assert (wide_pins[FmaPinW-1-:128] == {64'h3f800000, 64'h3f800000} &&
                wide_pins[8:3] == {4'd2, 2'b00});
      if (age == 10)
        assert (gold.u_fd_fma.i_valid && !gold.u_fd_fma.i_double &&
                gold.u_fd_fma.i_op == 2 && !gold.u_fd_fma.i_neg_prod &&
                !gold.u_fd_fma.i_neg_add && gold.u_fd_fma.i_a == 32'h3f800000 &&
                gold.u_fd_fma.i_b == 32'h3f800000 && gold.u_fd_fma.i_c == 32'h3f800000);
    end
    // BF16 is absent from the frozen bank. bf16_convert_equiv proves the
    // conversion. Check its actual pins at entry and all 69 output bits.
    if (sample_now && kind == 7) assert ({df, dy} == $past({dut.bf_flags, 32'd0, dut.bf_result}));
  end
