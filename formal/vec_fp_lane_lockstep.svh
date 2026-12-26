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

// vec_{fp_misc,fdivsqrt,fp_estimate,f2i,i2f}_multi_equiv prove the
// payload of each valid return against the per-format bank. Bind only
// payloads here. Check every launch including data, width and opcode,
// the one-hot request domain, and admission when all formats are idle.
// A new, independent arbitrary payload per unit and edge is sufficient:
// these leaves have one selected format at any valid return. Retain the
// actual valid and format pipelines, ready prediction, conversion into
// the FMA, extra exception delay and complete result mux.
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
// Direct FP16 FMA enters the shared seven-stage pipeline on accept, returning
// eight cycles ahead of the frozen 15-stage reference half FMA. Widening FMA
// enters the shared pipeline two cycles after accept, seven cycles ahead of the
// frozen nine-stage widening line. Hold each symbolic leaf return across its
// exact skew so both lanes receive identical arbitrary payloads.
logic [7:0][68:0] half_val_q;
always @(posedge i_clk) half_val_q <= {half_val_q[6:0], half_value};
(* keep *) wire [68:0] half_gold_data = half_val_q[7];
// The widener task checks the concrete sum and flags seven stages
// after these exact FMA pins. All other valid results stay arbitrary.
wire [68:0] wfma_val = add_b[9] ? 69'h40000000 : cv_value[4];
logic [6:0][68:0] wfma_val_q;
always @(posedge i_clk) wfma_val_q <= {wfma_val_q[5:0], wfma_val};
(* keep *) wire [68:0] gold_fd_data = gold_wfma_pipe[6] ? wfma_val_q[6] : fd_value;
(* keep *)
wire [68:0] dut_fd_data = dut.u_fd_fma.half_q[6] ?
    {half_value[68:64], 48'd0, half_value[15:0]} :
    dut_wfma_v[6] ? wfma_val : fd_value;
`define REF_HALF gold.g_format[1].g_units.g_half_fma.u_fma
always @(posedge i_clk)
  if (seen) begin
    if (add_b[2]) begin
      assert (dut.u_fd_fma.i_valid && !dut.u_fd_fma.i_double && !dut.u_fd_fma.i_half &&
              dut.u_fd_fma.i_op == 2 && !dut.u_fd_fma.i_neg_prod &&
              !dut.u_fd_fma.i_neg_add && dut.u_fd_fma.i_a == 32'h3f800000 &&
              dut.u_fd_fma.i_b == 32'h3f800000 && dut.u_fd_fma.i_c == 32'h3f800000);
    end
    if (add_b[9]) begin
      assert (gold.u_fd_fma.i_valid && !gold.u_fd_fma.i_double &&
              gold.u_fd_fma.i_op == 2 && !gold.u_fd_fma.i_neg_prod &&
              !gold.u_fd_fma.i_neg_add && gold.u_fd_fma.i_a == 32'h3f800000 &&
              gold.u_fd_fma.i_b == 32'h3f800000 && gold.u_fd_fma.i_c == 32'h3f800000);
    end
    if (gold.accept)
      assert ({gold.entry_kind_q,gold.entry_op_q,gold.entry_aw_q,gold.entry_bw_q,
               gold.entry_dw_q,gold.entry_signed_q,gold.entry_rm_q,
               gold.entry_a_q,gold.entry_b_q,gold.entry_c_q} ==
              {dut.entry_kind_q,dut.entry_op_q,dut.entry_aw_q,dut.entry_bw_q,
               dut.entry_dw_q,dut.entry_signed_q,dut.entry_rm_q,
               dut.entry_a_q,dut.entry_b_q,dut.entry_c_q});
    if (gold.accept && !i_rst) begin
      assert (&gold.div_ready[3:1] && &gold.estimate_ready[3:1]);
      assert (gold.entry_kind_q < 6);
      assert ((gold.entry_kind_q == 1) == dut.u_misc.i_valid);
      assert ((gold.entry_kind_q == 2) == dut.u_div.i_valid);
      assert ((gold.entry_kind_q == 3) == dut.u_f2i.i_valid);
      assert ((gold.entry_kind_q == 4) == dut.u_i2f.i_valid);
      assert (!dut.u_estimate.i_valid);
    end
    // Direct FP16 FMA launches into dut.u_fd_fma on the same accept edge as
    // gold's dedicated half FMA, discharging fp16_fma_fold_equiv at launch.
    assert ((dut.u_fd_fma.i_valid && dut.u_fd_fma.i_half) == `REF_HALF.i_valid);
    if (`REF_HALF.i_valid) begin
      assert (!dut.u_fd_fma.i_double);
      assert (dut.u_fd_fma.i_op == `REF_HALF.i_op);
      assert (dut.u_fd_fma.i_neg_prod == `REF_HALF.i_neg_prod);
      assert (dut.u_fd_fma.i_neg_add == `REF_HALF.i_neg_add);
      assert (dut.u_fd_fma.i_rm == `REF_HALF.i_rm);
      assert (dut.u_fd_fma.i_a[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_a));
      assert (dut.u_fd_fma.i_b[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_b));
      assert (dut.u_fd_fma.i_c[31:0] == vec_fp_format_pkg::half_fields(`REF_HALF.i_c));
    end
    // Direct FP32/FP64 FMA launches into both u_fd_fma units in lockstep.
    assert ((gold.u_fd_fma.i_valid && !gold.wide_valid_q[8]) ==
            (dut.u_fd_fma.i_valid && !dut.u_fd_fma.i_half && !dut.wide_valid_q[1]));
    if (gold.u_fd_fma.i_valid && !gold.wide_valid_q[8]) begin
      assert (gold.u_fd_fma.i_op == dut.u_fd_fma.i_op);
      assert (gold.u_fd_fma.i_neg_prod == dut.u_fd_fma.i_neg_prod);
      assert (gold.u_fd_fma.i_neg_add == dut.u_fd_fma.i_neg_add);
      assert (gold.u_fd_fma.i_rm == dut.u_fd_fma.i_rm);
      assert (gold.u_fd_fma.i_a == dut.u_fd_fma.i_a);
      assert (gold.u_fd_fma.i_b == dut.u_fd_fma.i_b);
      assert (gold.u_fd_fma.i_c == dut.u_fd_fma.i_c);
      assert (gold.u_fd_fma.i_double == dut.u_fd_fma.i_double);
    end
    if (dut.misc_v) assert (gold.misc_v == 4'd1 << dut.misc_fmt);
    if (dut.div_v) assert (gold.div_v == 4'd1 << dut.div_fmt);
    if (dut.estimate_v) assert (gold.estimate_v == 4'd1 << dut.estimate_fmt);
    if (dut.f2i_v) assert (gold.f2i_v == 16'd1 << {dut.f2i_fmt, dut.f2i_iw});
    if (dut.i2f_v) assert (gold.i2f_v == 16'd1 << {dut.i2f_iw, dut.i2f_fmt});
  end
`undef REF_HALF
for (genvar w = 1; w < 4; w++) begin : g_width
  localparam int W = 8 << w;
  `define BANK gold.g_format[w].g_units
  always @(posedge i_clk)
    if (seen) begin
      assert (`BANK.u_misc.i_valid == (dut.u_misc.i_valid && dut.u_misc.i_fmt == w));
      if (`BANK.u_misc.i_valid) begin
        assert (`BANK.u_misc.i_op == dut.u_misc.i_op);
        assert (`BANK.u_misc.i_a == dut.u_misc.i_a[W-1:0]);
        assert (`BANK.u_misc.i_b == dut.u_misc.i_b[W-1:0]);
      end
      assert (`BANK.u_div.i_valid == (dut.u_div.i_valid && dut.u_div.i_fmt == w));
      if (`BANK.u_div.i_valid) begin
        assert (`BANK.u_div.i_sqrt == dut.u_div.i_sqrt);
        assert (`BANK.u_div.i_rm == dut.u_div.i_rm);
        assert (`BANK.u_div.i_a == dut.u_div.i_a[W-1:0]);
        assert (`BANK.u_div.i_b == dut.u_div.i_b[W-1:0]);
      end
      assert (`BANK.u_estimate.i_valid == (dut.u_estimate.i_valid && dut.u_estimate.i_fmt == w));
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
                  (dut.u_f2i.i_valid && dut.u_f2i.i_fmt == s && dut.u_f2i.i_iw == d));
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
                  (dut.u_i2f.i_valid && dut.u_i2f.i_fmt == d && dut.u_i2f.i_iw == s));
          if (`BANK.i_valid)
            assert ({`BANK.i_a,`BANK.i_rm,`BANK.i_signed} ==
                    {dut.u_i2f.i_a[W-1:0],dut.u_i2f.i_rm,dut.u_i2f.i_signed});
        end
      `undef BANK
    end
  end
end

// Link the iterative divide state to the unique outstanding return slot.
// A launch occupies the input register for one cycle. The final unit
// result is sampled one cycle before the output register becomes valid.
wire [3:0] ds = dut.u_div.state;
always @(posedge i_clk)
  if (seen) begin
    assert (latest <= 65 && (due >> (latest + 1)) == 0);
    assert (dut_latest <= 65 && (dut_due >> (dut_latest + 1)) == 0);
    assert (dut_due == 0 ? dut_latest == 0 : dut_due[dut_latest]);
    assert ((skew7_due & ~dut_due[10:0]) == 0);
    assert ((skew8_due & ~dut_due[8:0]) == 0);
    assert ((skew7_due[8:0] & skew8_due) == 0);
    assert (!(exclusive && iter_out));
    if (exclusive) begin
      assert ($onehot(due[65:1]) && due[latest] && latest >= 2);
      assert (dut_due[65:1] == due[65:1] && dut_latest == latest);
      assert (skew7_due == 0 && skew8_due == 0);
      assert (s7_v[5:0] == 0 && s8_v[6:0] == 0);
      assert (dut_wfma_v == 0 && gold_wfma_pipe == 0);
      if (gold.accept) begin
        assert (gold.entry_kind_q == 2);
        assert (gold.entry_dw_q != 0);
        assert (latest == (gold.entry_dw_q == 1 ? 23 : gold.entry_dw_q == 2 ? 36 : 65));
      end else begin
        assert (!s7_v[6] && !s8_v[7] && !due[0] && !dut_due[0]);
        assert (gold.kind_q == dut.kind_q && gold.dw_q == dut.dw_q && gold.dw_q != 0);
        assert (gold.kind_q == 2);
      end
    end else if (iter_out) begin
      assert (due[65:2] == 0 && due[1] && latest == 1 && !gold.accept);
      assert (dut_due[65:1] == due[65:1] && dut_latest == latest);
      assert (skew7_due == 0 && skew8_due == 0 && s7_v == 0 && s8_v == 0);
      assert (dut_wfma_v == 0 && gold_wfma_pipe == 0);
      assert (gold.kind_q == dut.kind_q && gold.dw_q == dut.dw_q && gold.dw_q != 0);
      assert (gold.kind_q == 2);
    end else begin
      assert (latest <= 17 && dut_latest <= 10);
      if (gold.accept) assert (gold.entry_kind_q != 2 && gold.entry_kind_q != 6);
    end
    assert (ds <= 10);
    assert ((ds != 0) == (exclusive && !gold.accept && gold.kind_q == 2));
    assert (dut.u_estimate.valid_q == 3'b0);
    assert (dut.div_v == (iter_out && gold.kind_q == 2));
    assert (!dut.estimate_v);
    if (ds || dut.div_v) assert (dut.u_div.fmt_q == gold.dw_q);
    assert (gold.div_ready == dut.div_ready && gold.estimate_ready == dut.estimate_ready);
    assert (gold.div_ready_next == dut.div_ready_next &&
            gold.estimate_ready_next == dut.estimate_ready_next);
  end
for (genvar w = 1; w <= 3; w++) begin : g_progress
  localparam int P = w == 1 ? 11 : w == 2 ? 24 : 53;
  `define BANK gold.g_format[w].g_units
  always @(posedge i_clk)
    if (seen) begin
      assert (gold.div_v[w] == (dut.div_v && gold.dw_q == w));
      assert (!gold.estimate_v[w]);
      assert (`BANK.u_div.state == (gold.dw_q == w ? ds : 0));
      assert (`BANK.u_estimate.state == 0);
      if (gold.dw_q == w && ds != 0) begin
        if (ds < 5)
          assert (latest == P + 12 - ds);
          else if (ds == 5) begin
            assert (dut.u_div.cnt <= P && dut.u_div.cnt == `BANK.u_div.cnt);
            assert (latest == P + 7 - dut.u_div.cnt);
          end else assert (latest == 12 - ds);
      end
    end
  `undef BANK
end

// The selectors are the occupancy maps, one edge before writeback.
// Check every valid stage in both gold and dut against its return slot.
wire  [15:0] slots = gold.select_valid_q;
wire  [ 8:0] dut_slots = dut.select_valid_q;
wire  [16:0] queued = {1'b0, slots};
wire  [16:0] entering = gold.accept ? (17'd1 << gold.accept_depth) : '0;
wire  [ 9:0] dut_queued = {1'b0, dut_slots};
wire  [ 9:0] dut_entering = dut.accept ? (10'd1 << dut.accept_depth) : '0;
logic [ 8:0] skew7_queued;
logic [ 6:0] skew8_queued;
always_comb begin
  for (int i = 0; i < 9; i++) begin
    skew7_queued[i] = (i == 8 ? dut.wide_valid_q[0] :
                       i == 7 ? dut.wide_valid_q[1] : dut_wfma_v[6-i]) ||
        (i < 2 && dut_slots[i] && dut.select_q[i][6:4] == 3'd5 &&
         dut.select_q[i][3:2] < dut.select_q[i][1:0]);
  end
  for (int i = 0; i < 7; i++) begin
    skew8_queued[i] = dut_slots[i] && dut.select_q[i][6:4] == 3'd0 && dut.select_q[i][1:0] == 2'd1;
  end
end
wire [9:0] skew7_entering = (dut.accept && dut.widening) ? (10'd1 << 9) :
    (dut.accept && dut.entry_kind_q == 3'd5 && dut.entry_aw_q < dut.entry_dw_q) ?
    (10'd1 << 2) : 10'd0;
wire [7:0] skew8_entering = (dut.accept && dut.half) ? (8'd1 << 7) : 8'd0;
always @(posedge i_clk)
  if (seen) begin
    assert (due == 0 ? latest == 0 : due[latest]);
    if (exclusive || iter_out) begin
      assert (!slots && !dut_slots);
      assert (!gold.wide_valid_q && !dut.wide_valid_q);
    end else begin
      assert (due[17:1] == (queued | entering) && !(queued & entering));
      assert (dut_due[10:1] == (dut_queued | dut_entering) && !(dut_queued & dut_entering));
      assert (skew7_due[10:1] == ({1'b0, skew7_queued} | skew7_entering));
      assert (skew8_due[8:1] == ({1'b0, skew8_queued} | skew8_entering));
      if (gold.accept) begin
        assert (gold.accept_depth > 0 && latest == gold.accept_depth + 1);
        assert (dut.accept_depth > 0 && dut_latest == dut.accept_depth + 1);
      end
    end
    if (gold.accept) begin
      assert (gold.entry_neg_prod_q == dut.entry_neg_prod_q);
      assert (gold.entry_neg_add_q == dut.entry_neg_add_q);
      if (gold.entry_kind_q == 0) begin
        assert (gold.entry_dw_q != 0);
        if (gold.widening) begin
          assert (gold.entry_dw_q >= 2);
          assert (gold.entry_aw_q == gold.entry_dw_q || gold.entry_aw_q + 1 == gold.entry_dw_q);
          assert (gold.entry_bw_q == gold.entry_dw_q || gold.entry_bw_q + 1 == gold.entry_dw_q);
          if (KIND == 2) assert (gold.entry_bw_q != gold.entry_dw_q);
        end
      end
      if (gold.entry_kind_q == 1) assert (gold.entry_dw_q > 0);
      if (gold.entry_kind_q inside {3, 4, 5}) begin
        assert (gold.entry_aw_q + 1 >= gold.entry_dw_q && gold.entry_dw_q + 1 >= gold.entry_aw_q);
        if (gold.entry_kind_q != 4) assert (gold.entry_aw_q != 0);
        if (gold.entry_kind_q != 3) assert (gold.entry_dw_q != 0);
        if (gold.entry_kind_q == 5) assert (gold.entry_dw_q != gold.entry_aw_q);
      end
    end
    if (!iter_out && !slots[0]) assert (!gold.result_valid);
    if (!iter_out && !dut_slots[0]) assert (!dut.result_valid);
    assert (wide_pipe[0] == (dut.entry_valid_q && dut.widening));
    assert (wide_pipe[1] == dut.wide_valid_q[0]);
    if (gold.wide_valid_q[8] && gold.accept) assert (gold.entry_kind_q != 0 || gold.widening);
    if (dut.wide_valid_q[1] && dut.accept) assert (dut.entry_kind_q != 0 || dut.widening);
    if (KIND == 2) assert (add_b == 0);
    if (add_b[0])
      assert (gold.accept && gold.widening && gold.entry_aw_q == 1 && gold.entry_bw_q == 2 &&
              gold.entry_dw_q == 2 && gold.entry_a_q == 16'h3c00 &&
              gold.entry_b_q == 32'h3f800000 && gold.entry_op_q == 2 &&
              !gold.entry_neg_prod_q && !gold.entry_neg_add_q);
  end

// The design widens in one register stage beside stage 0. vec_f2f_widen_equiv
// shows that it gives the reference converter's result for an equal operand.
// Both converters read the entry register on accept; the design answers after
// one register stage while the frozen reference answers nine cycles after
// accept, so an eight-stage shift register aligns the arbitrary payload.
wire widen_double = dut.wide_dw_q[0] == 2'd3;
(* keep *) wire [64:0] widen_a_data = add_b[1] ? 65'h3f800000 :
    {cv_value[0][68], widen_double ? cv_value[0][63:32] : 32'd0, cv_value[0][31:0]};
(* keep *) wire [64:0] widen_b_data = {
  cv_value[1][68], widen_double ? cv_value[1][63:32] : 32'd0, cv_value[1][31:0]
};
logic [7:0][64:0] widen_a_q, widen_b_q;
always @(posedge i_clk) begin
  widen_a_q <= {widen_a_q[6:0], widen_a_data};
  widen_b_q <= {widen_b_q[6:0], widen_b_data};
end
(* keep *)wire [68:0] ref_widen_a = {widen_a_q[7][64], 4'b0, widen_a_q[7][63:0]};
(* keep *)wire [68:0] ref_widen_b = {widen_b_q[7][64], 4'b0, widen_b_q[7][63:0]};

// The held widening payloads keep the destination width they were formed with,
// and the skew queues carry exact design returns until gold completes.
always @(posedge i_clk)
  if (seen) begin
    for (int m = 0; m < 8; m++) begin
      if (gold.wide_valid_q[1+m] && gold.wide_dw_q[1+m] != 2'd3)
        assert (widen_a_q[m][63:32] == 0 && widen_b_q[m][63:32] == 0);
      if (slots[7-m] && gold.select_q[7-m] == {3'd5, 2'd1, 2'd2}) assert (widen_a_q[m][63:32] == 0);
      if (add_b[2+m]) assert (widen_a_q[m] == 65'h3f800000);
    end
    // Direct FP16 FMA skew-8 alignment at dv (gold slot 7) and s8_v[0..6] (gold slots 6..0).
    assert (skew8_due[0] == (slots[7] && gold.select_q[7][6:4] == 3'd0 &&
                             gold.select_q[7][1:0] == 2'd1));
    if (skew8_due[0]) assert (dv && {df, dy} == {half_val_q[0][68:64], 48'd0, half_val_q[0][15:0]});
    for (int k = 0; k < 7; k++) begin
      assert (s8_v[k] == (slots[6-k] && gold.select_q[6-k][6:4] == 3'd0 &&
                          gold.select_q[6-k][1:0] == 2'd1));
      if (s8_v[k]) assert (s8_out[k] == {half_val_q[k+1][68:64], 48'd0, half_val_q[k+1][15:0]});
    end
    // Widening FMA and widening f2f skew-7 alignment at dv (gold slot 6) and
    // s7_v[0..5] (gold slots 5..0).
    assert (skew7_due[0] == (slots[6] &&
                             (gold_wfma_pipe[0] ||
                              (gold.select_q[6][6:4] == 3'd5 &&
                               gold.select_q[6][3:2] < gold.select_q[6][1:0]))));
    if (skew7_due[0]) begin
      assert (dv);
      if (gold_wfma_pipe[0])
        assert ({df, dy} ==
                {wfma_val_q[0][68:64] | gold.fma_extra_flags_q[0], wfma_val_q[0][63:0]});
        else assert ({df, dy} == {widen_a_q[1][64], 4'b0, widen_a_q[1][63:0]});
    end
    for (int k = 0; k < 6; k++) begin
      assert (s7_v[k] == (slots[5-k] &&
                          (gold_wfma_pipe[k+1] ||
                           (gold.select_q[5-k][6:4] == 3'd5 &&
                            gold.select_q[5-k][3:2] < gold.select_q[5-k][1:0]))));
      if (s7_v[k]) begin
        if (gold_wfma_pipe[k+1])
          assert (s7_out[k] == {wfma_val_q[k+1][68:64] | gold.fma_extra_flags_q[k+1],
                                wfma_val_q[k+1][63:0]});
          else assert (s7_out[k] == {widen_a_q[k+2][64], 4'b0, widen_a_q[k+2][63:0]});
      end
    end
    for (int k = 0; k < 7; k++) begin
      if (add_b[10+k]) assert (gold_wfma_pipe[k] && wfma_val_q[k] == 69'h40000000);
    end
  end

// Reverse slot bijection: every live slot in dut matches its exact gold slot.
for (genvar i = 0; i < 9; i++) begin : g_dut_slot
  wire [6:0] dtag = dut.select_q[i];
  wire [2:0] dkind = dtag[6:4];
  wire [1:0] daw = dtag[3:2];
  wire [1:0] ddw = dtag[1:0];
  wire dlive = dut_slots[i];
  if (i < 7) begin : g_dut_lo
    always @(posedge i_clk)
      if (seen && dlive) begin
        if (skew8_due[i+1]) begin
          assert (dkind == 3'd0 && ddw == 2'd1);
          assert (slots[i+8] && gold.select_q[i+8] == dtag);
        end else if (skew7_due[i+1]) begin
          assert (slots[i+7] && gold.select_q[i+7] == dtag);
          assert ((dkind == 3'd0 && ddw >= 2'd2 && dut_wfma_v[6-i]) ||
                  (i < 2 && dkind == 3'd5 && daw < ddw && !dut_wfma_v[6-i]));
        end else begin
          assert (slots[i] && gold.select_q[i] == dtag);
          assert (!(dkind == 3'd0 && ddw == 2'd1));
          assert (!(dkind == 3'd5 && daw < ddw));
          assert (!gold_wfma_pipe[6-i] && !dut_wfma_v[6-i]);
        end
      end
  end else begin : g_dut_hi
    always @(posedge i_clk)
      if (seen && dlive) begin
        if (skew7_due[i+1]) begin
          assert (dkind == 3'd0 && ddw >= 2'd2);
          assert (slots[i+7] && gold.select_q[i+7] == dtag);
        end else begin
          assert (slots[i] && gold.select_q[i] == dtag);
          assert (dkind != 3'd0);
          assert (!(dkind == 3'd5 && daw < ddw));
        end
      end
  end
  if (i < 7) begin : g_dut_fd
    localparam int A = 6 - i;
    wire dhalf = dlive && dkind == 3'd0 && ddw == 2'd1;
    wire dfma = dlive && dkind == 3'd0;
    always @(posedge i_clk)
      if (seen) begin
        assert (dut.u_fd_fma.u_pipe.valid_q[A] == dfma);
        if (dfma) begin
          assert (dut.u_fd_fma.half_q[A] == dhalf);
          assert (dut.u_fd_fma.double_q[A] == (ddw == 2'd3));
        end
        if (!dut_wfma_v[A]) assert (!dut.wide_nv_q[A]);
      end
  end
end

for (genvar j = 0; j < 16; j++) begin : g_slot
  wire [6:0] tag = gold.select_q[j];
  wire [2:0] kind = tag[6:4];
  wire [1:0] aw = tag[3:2];
  wire [1:0] dw = tag[1:0];
  wire live = slots[j];
  wire misc = live && kind == 1;
  wire to_int = live && kind == 3;
  wire to_fp = live && kind == 4;
  wire cv = live && kind == 5;
  wire half = live && kind == 0 && dw == 1;
  wire fd = live && kind == 0 && dw >= 2;
  always @(posedge i_clk)
    if (seen && live) begin
      assert (misc || to_int || to_fp || cv || half || fd);
      if (misc) assert (j < 2 && dw > 0);
      if (to_int) assert (j < 6 && aw > 0 && aw + 1 >= dw && dw + 1 >= aw);
      if (to_fp) assert (j < 8 && dw > 0 && aw + 1 >= dw && dw + 1 >= aw);
      if (cv) assert (j < 9 && aw > 0 && dw > 0 && (aw + 1 == dw || aw == dw + 1));
      if (half) assert (j < 15);
    end
  if (j < 9) begin : g_same_slot
    always @(posedge i_clk)
      if (seen && (misc || to_int || to_fp || (cv && aw > dw))) begin
        assert (dut_slots[j] && dut.select_q[j] == tag && !skew7_due[j+1]);
        if (j < 7) assert (!skew8_due[j < 7 ? j + 1 : 0]);
      end
  end
  if (j < 2) begin : g_misc
    wire mv = j == 0 ? dut.misc_v : dut.u_misc.s0_valid;
    wire [1:0] mf = j == 0 ? dut.misc_fmt : dut.u_misc.fmt;
    always @(posedge i_clk)
      if (seen) begin
        assert (mv == misc);
        if (mv) assert (mf == dw);
      end
    for (genvar w = 1; w <= 3; w++) begin : g_width
      wire ref_mv = j == 0 ? gold.misc_v[w] : gold.g_format[w].g_units.u_misc.s0_valid;
      always @(posedge i_clk) if (seen) assert (ref_mv == (misc && dw == w));
    end
  end
  // The reference half FMA has 15 stages. The design uses the seven-stage
  // shared FMA immediately on accept and returns eight cycles earlier.
  if (j < 15) begin : g_half
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.g_format[1].g_units.g_half_fma.u_fma.v[14-j] == half);
        if (half) assert (gold.fma_extra_flags_q[14-j] == 0);
      end
    if (j >= 8) begin : g_half_dut
      always @(posedge i_clk)
        if (seen && half)
          assert (dut_slots[j-8] && dut.select_q[j-8] == tag && skew8_due[j-7]);
    end
  end
  if (j < 7) begin : g_fd
    localparam int A = 6 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.u_fd_fma.u_pipe.valid_q[A] == fd);
        if (gold_wfma_pipe[A]) assert (fd && gold.fma_extra_flags_q[A][3:0] == 0);
        if (fd) begin
          assert (gold.u_fd_fma.double_q[A] == (dw == 3));
          if (!gold_wfma_pipe[A]) begin
            assert (gold.fma_extra_flags_q[A] == 0);
            assert (dut_slots[j] && dut.select_q[j] == tag && !dut_wfma_v[A] &&
                    !skew7_due[j+1] && !skew8_due[j+1]);
          end
        end
        if (add_b[10+A]) assert (fd && dw == 2 && gold.fma_extra_flags_q[A] == 0);
      end
  end else begin : g_wide
    localparam int A = 15 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.wide_valid_q[A] == fd);
        if (fd) begin
          assert (dut_slots[j-7] && dut.select_q[j-7] == tag && skew7_due[j-6]);
          assert (gold.wide_dw_q[A] == dw && gold.wide_aw_q[A] == aw);
          assert ((aw+1==dw || aw==dw) && (gold.wide_bw_q[A]+1==dw || gold.wide_bw_q[A]==dw));
          assert (gold.wide_b_narrow_q[A] || gold.wide_a_narrow_q[A]);
          assert (gold.wide_a_narrow_q[A] == (aw != dw));
          assert (gold.wide_b_narrow_q[A] == (gold.wide_bw_q[A] != dw));
        end
        if (add_b[1+A])
          assert (fd && aw == 1 && dw == 2 && gold.wide_b_q[A] == 32'h3f800000 &&
                  !gold.wide_b_narrow_q[A] && gold.wide_op_q[A] == 2 && !gold.wide_neg_q[A]);
      end
    // Stages 0 and 1 live in dut.wide_*_q[0..1]; stages 2..8 live in
    // dut_wfma_pins[0..6] and dut.wide_nv_q[0..6] while gold traverses its
    // seven removed pad stages.
    if (A == 0) begin : g_raw0
      always @(posedge i_clk)
        if (seen && fd) begin
          assert (dut.wide_dw_q[0] == gold.wide_dw_q[0]);
          assert (dut.wide_neg_q[0] == gold.wide_neg_q[0]);
          assert (dut.wide_op_q[0] == gold.wide_op_q[0]);
          assert (dut.wide_rm_q[0] == gold.wide_rm_q[0]);
          assert (dut.wide_a_narrow_q == gold.wide_a_narrow_q[0]);
          assert (dut.wide_a_q[0] == gold.wide_a_q[0]);
          assert (dut.wide_b_q[0] == gold.wide_b_q[0]);
          assert (dut.wide_c_q[0] == gold.wide_c_q[0]);
        end
    end else if (A == 1) begin : g_conv1
      always @(posedge i_clk)
        if (seen && fd) begin
          assert (dut.wide_dw_q[1] == gold.wide_dw_q[1]);
          assert (dut.wide_neg_q[1] == gold.wide_neg_q[1]);
          assert (dut.wide_op_q[1] == gold.wide_op_q[1]);
          assert (dut.wide_rm_q[1] == gold.wide_rm_q[1]);
          assert (dut.wide_c_q[1] == gold.wide_c_q[1]);
          assert ({dut.wide_a_nv_q, dut.wide_a_q[1]} ==
                  (gold.wide_a_narrow_q[1] ? widen_a_q[0] : {1'b0, gold.wide_a_q[1]}));
          assert ({dut.wide_b_nv_q, dut.wide_b_q[1]} ==
                  (gold.wide_b_narrow_q[1] ? widen_b_q[0] : {1'b0, gold.wide_b_q[1]}));
        end
    end else begin : g_skew_wfma
      localparam int S = A - 2;
      always @(posedge i_clk)
        if (seen && fd) begin
          assert (dut_wfma_v[S]);
          assert (dut_wfma_pins[S] == {
            (gold.wide_a_narrow_q[A] ? widen_a_q[S+1][63:0] : gold.wide_a_q[A]),
            (gold.wide_b_narrow_q[A] ? widen_b_q[S+1][63:0] : gold.wide_b_q[A]),
            gold.wide_c_q[A],
            gold.wide_dw_q[A],
            gold.wide_op_q[A],
            gold.wide_neg_q[A],
            gold.wide_rm_q[A]
          });
          assert (dut.wide_nv_q[S] ==
                  ((gold.wide_a_narrow_q[A] && widen_a_q[S+1][64]) ||
                   (gold.wide_b_narrow_q[A] && widen_b_q[S+1][64])));
        end
    end
    if (KIND == 2) begin : g_short
      always @(posedge i_clk) if (seen && fd) assert (gold.wide_b_narrow_q[A]);
    end else if (A == 0) begin : g_full
      always @(posedge i_clk)
        if (seen && fd)
          assert (gold.wide_b_narrow_q[0] == dut.g_general_b.narrow_q);
    end
  end
  // A conversion launched for an FMA has no selector of its
  // own. Its valid must still accompany the original wide slot.
  if (j < 9) begin : g_formats
    for (genvar s = 1; s <= 3; s++) begin : g_s
      for (genvar d = 1; d <= 3; d++)
      if (s + 1 == d || d + 1 == s) begin : g_d
        always @(posedge i_clk)
          if (seen && cv && aw == s && dw == d) begin
            assert (gold.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
          end
        if (d < s) begin : g_narrow
          always @(posedge i_clk)
            if (seen && cv && aw == s && dw == d)
              assert (dut.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
        end else if (j == 8) begin : g_widen0
          always @(posedge i_clk)
            if (seen && cv && aw == s && dw == d) begin
              assert (dut_slots[1] && dut.select_q[1] == tag && skew7_due[2]);
              assert (dut.wide_a_narrow_q && dut.wide_dw_q[0] == d);
            end
        end else if (j == 7) begin : g_widen1
          always @(posedge i_clk)
            if (seen && cv && aw == s && dw == d) begin
              assert (dut_slots[0] && dut.select_q[0] == tag && skew7_due[1]);
              assert (dut.wide_dw_q[1] == d);
              assert ({dut.wide_a_nv_q, dut.wide_a_q[1]} == widen_a_q[0]);
            end
        end
        if (d > s)
          always @(posedge i_clk)
            if (seen && gold.wide_valid_q[8-j] && gold.wide_dw_q[8-j] == d) begin
              if (gold.wide_a_narrow_q[8-j]) begin
                assert (gold.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
              end
              if (gold.wide_b_narrow_q[8-j]) begin
                assert (gold.g_widen_b[d].u_convert.v[8-j]);
              end
            end
      end
    end
  end

  if (j < 6) begin : g_f2i
    if (j == 0) begin : g_out
      always @(posedge i_clk)
        if (seen) begin
          assert (dut.f2i_v == to_int);
          if (to_int) assert (dut.f2i_fmt == aw && dut.f2i_iw == dw);
        end
    end else begin : g_mid
      localparam int A = 5 - j;
      always @(posedge i_clk)
        if (seen) begin
          assert (dut.u_f2i.valid_q[A] == to_int);
          if (to_int) assert (dut.u_f2i.fmt_q[A] == aw && dut.u_f2i.iw_q[A] == dw);
        end
    end
    for (genvar s = 0; s <= 3; s++)
    for (genvar d = 0; d <= 3; d++)
    if (s > 0 && s + 1 >= d && s <= d + 1) begin : g_pair
      always @(posedge i_clk)
        if (seen)
          assert (gold.g_source[s].g_dest[d].g_f2i.u_convert.v[5-j] ==
                    (to_int && aw == s && dw == d));
    end
  end

  if (j < 8) begin : g_i2f
    if (j == 0) begin : g_out
      always @(posedge i_clk)
        if (seen) begin
          assert (dut.i2f_v == to_fp);
          if (to_fp) assert (dut.i2f_fmt == dw && dut.i2f_iw == aw);
        end
    end else begin : g_mid
      localparam int A = 7 - j;
      always @(posedge i_clk)
        if (seen) begin
          assert (dut.u_i2f.valid_q[A] == to_fp);
          if (to_fp) assert (dut.u_i2f.fmt_q[A] == dw && dut.u_i2f.iw_q[A] == aw);
        end
    end
    for (genvar s = 0; s <= 3; s++)
    for (genvar d = 0; d <= 3; d++)
    if (d > 0 && s + 1 >= d && s <= d + 1) begin : g_pair
      always @(posedge i_clk)
        if (seen)
          assert (gold.g_source[s].g_dest[d].g_i2f.u_convert.v[7-j] ==
                    (to_fp && aw == s && dw == d));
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
(* keep *) wire [68:0] data2 = cv_value[2];
`define REF_CV gold.g_source[2].g_dest[1].g_f2f.u_convert
`define DUT_CV dut.g_source[2].g_dest[1].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == `DUT_CV.i_valid);
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV

(* keep *) wire [68:0] data3 = cv_value[3];
`define REF_CV gold.g_source[3].g_dest[2].g_f2f.u_convert
`define DUT_CV dut.g_source[3].g_dest[2].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == `DUT_CV.i_valid);
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV
always @(posedge i_clk)
  if (seen && add_b[0])
    assert (gold.g_source[1].g_dest[2].g_f2f.u_convert.i_valid &&
            gold.g_source[1].g_dest[2].g_f2f.u_convert.i_a == 16'h3c00 &&
            gold.g_source[1].g_dest[2].g_f2f.u_convert.i_rm == 0);
