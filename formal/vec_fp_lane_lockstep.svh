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
(* keep *)wire [68:0] misc_data = extend_result(misc_value, dut.misc_fmt);
(* keep *)wire [68:0] div_data = extend_result(div_value, dut.div_fmt);
(* keep *)wire [68:0] estimate_data = extend_result(estimate_value, dut.estimate_fmt);
(* keep *)wire [68:0] f2i_data = extend_result(f2i_value, dut.f2i_iw);
(* keep *)wire [68:0] i2f_data = extend_result(i2f_value, dut.i2f_fmt);
// The widener task checks the concrete sum and flags seven stages
// after these exact FMA pins. All other valid results stay arbitrary.
(* keep *)wire [68:0] fd_data = add_b[16] ? 69'h40000000 : fd_value;
always @(posedge i_clk)
  if (seen) begin
    if (add_b[9]) begin
      assert (dut.u_fd_fma.i_valid && !dut.u_fd_fma.i_double &&
              dut.u_fd_fma.i_op == 2 && !dut.u_fd_fma.i_neg_prod &&
              !dut.u_fd_fma.i_neg_add && dut.u_fd_fma.i_a == 32'h3f800000 &&
              dut.u_fd_fma.i_b == 32'h3f800000 && dut.u_fd_fma.i_c == 32'h3f800000);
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
      assert (gold.entry_kind_q < 7);
      assert ((gold.entry_kind_q == 1) == dut.u_misc.i_valid);
      assert ((gold.entry_kind_q == 2) == dut.u_div.i_valid);
      assert ((gold.entry_kind_q == 3) == dut.u_f2i.i_valid);
      assert ((gold.entry_kind_q == 4) == dut.u_i2f.i_valid);
      assert ((gold.entry_kind_q == 6) == dut.u_estimate.i_valid);
    end
    assert (gold.u_fd_fma.i_valid == dut.u_fd_fma.i_valid);
    if (gold.u_fd_fma.i_valid) begin
      assert (gold.u_fd_fma.i_op == dut.u_fd_fma.i_op);
      assert (gold.u_fd_fma.i_neg_prod == dut.u_fd_fma.i_neg_prod);
      assert (gold.u_fd_fma.i_neg_add == dut.u_fd_fma.i_neg_add);
      assert (gold.u_fd_fma.i_rm == dut.u_fd_fma.i_rm);
      assert (gold.u_fd_fma.i_a == dut.u_fd_fma.i_a);
      assert (gold.u_fd_fma.i_b == dut.u_fd_fma.i_b);
      assert (gold.u_fd_fma.i_c == dut.u_fd_fma.i_c);
      assert (gold.u_fd_fma.i_double == dut.u_fd_fma.i_double);
    end
    `define REF_HALF gold.g_format[1].g_units.g_half_fma.u_fma
    `define DUT_HALF dut.g_format[1].g_units.g_half_fma.u_fma
    assert (`REF_HALF.i_valid == `DUT_HALF.i_valid);
    if (`REF_HALF.i_valid) begin
      assert (`REF_HALF.i_op == `DUT_HALF.i_op);
      assert (`REF_HALF.i_neg_prod == `DUT_HALF.i_neg_prod);
      assert (`REF_HALF.i_neg_add == `DUT_HALF.i_neg_add);
      assert (`REF_HALF.i_rm == `DUT_HALF.i_rm);
      assert (`REF_HALF.i_a == `DUT_HALF.i_a);
      assert (`REF_HALF.i_b == `DUT_HALF.i_b);
      assert (`REF_HALF.i_c == `DUT_HALF.i_c);
    end
    `undef REF_HALF
    `undef DUT_HALF
    if (dut.misc_v) assert (gold.misc_v == 4'd1 << dut.misc_fmt);
    if (dut.div_v) assert (gold.div_v == 4'd1 << dut.div_fmt);
    if (dut.estimate_v) assert (gold.estimate_v == 4'd1 << dut.estimate_fmt);
    if (dut.f2i_v) assert (gold.f2i_v == 16'd1 << {dut.f2i_fmt, dut.f2i_iw});
    if (dut.i2f_v) assert (gold.i2f_v == 16'd1 << {dut.i2f_iw, dut.i2f_fmt});
  end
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

// Link each iterative state to the unique outstanding return slot.
// A launch occupies the input register for one cycle. The final unit
// result is sampled one cycle before the output register becomes valid.
wire [3:0] ds = dut.u_div.state;
wire [2:0] es = dut.u_estimate.state;
always @(posedge i_clk)
  if (seen) begin
    assert (latest <= 65 && (due >> (latest + 1)) == 0);
    assert (!(exclusive && iter_out));
    if (exclusive) begin
      assert ($onehot(due[65:1]) && due[latest] && latest >= 2);
      if (gold.accept) begin
        assert (gold.entry_kind_q == 2 || gold.entry_kind_q == 6);
        assert (gold.entry_dw_q != 0);
        if (gold.entry_kind_q == 2)
          assert (latest == (gold.entry_dw_q == 1 ? 23 : gold.entry_dw_q == 2 ? 36 : 65));
          else assert (latest == (gold.entry_dw_q == 1 ? 15 : gold.entry_dw_q == 2 ? 28 : 57));
      end else begin
        assert (gold.kind_q == dut.kind_q && gold.dw_q == dut.dw_q && gold.dw_q != 0);
        assert (gold.kind_q == 2 || gold.kind_q == 6);
      end
    end else if (iter_out) begin
      assert (due[65:2] == 0 && due[1] && latest == 1 && !gold.accept);
      assert (gold.kind_q == dut.kind_q && gold.dw_q == dut.dw_q && gold.dw_q != 0);
      assert (gold.kind_q == 2 || gold.kind_q == 6);
    end else begin
      assert (latest <= 17);
      if (gold.accept) assert (gold.entry_kind_q != 2 && gold.entry_kind_q != 6);
    end
    assert (ds <= 10 && es <= 4);
    assert ((ds != 0) == (exclusive && !gold.accept && gold.kind_q == 2));
    assert ((es != 0) == (exclusive && !gold.accept && gold.kind_q == 6));
    assert (dut.div_v == (iter_out && gold.kind_q == 2));
    assert (dut.estimate_v == (iter_out && gold.kind_q == 6));
    if (ds || dut.div_v) assert (dut.u_div.fmt_q == gold.dw_q);
    if (es || dut.estimate_v) assert (dut.u_estimate.fmt_q == gold.dw_q);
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
      assert (gold.estimate_v[w] == (dut.estimate_v && gold.dw_q == w));
      assert (`BANK.u_div.state == (gold.dw_q == w ? ds : 0));
      assert (`BANK.u_estimate.state == (gold.dw_q == w ? es : 0));
      if (gold.dw_q == w && ds != 0) begin
        if (ds < 5)
          assert (latest == P + 12 - ds);
          else if (ds == 5) begin
            assert (dut.u_div.cnt <= P && dut.u_div.cnt == `BANK.u_div.cnt);
            assert (latest == P + 7 - dut.u_div.cnt);
          end else assert (latest == 12 - ds);
      end
      if (gold.dw_q == w && es != 0) begin
        if (es == 1) begin
          assert (dut.u_estimate.count_q <= P - 2);
          assert (dut.u_estimate.count_q == `BANK.u_estimate.count_q);
          assert (latest == P + 3 - dut.u_estimate.count_q);
        end else assert (latest == 6 - es);
      end
    end
  `undef BANK
end

// The reference selectors are the occupancy map, one edge before
// writeback. Check each valid stage against exactly its return slot.
wire [15:0] slots = gold.select_valid_q;
// Slot j holds the metadata of a result due in j+1 cycles.
// A captured entry is one cycle upstream from that array.
wire [16:0] queued = {1'b0, slots};
wire [16:0] entering = gold.accept ? (17'd1 << gold.accept_depth) : '0;
always @(posedge i_clk)
  if (seen) begin
    assert (due == 0 ? latest == 0 : due[latest]);
    if (exclusive || iter_out) begin
      assert (!slots);
    end else begin
      assert (due[17:1] == (queued | entering) && !(queued & entering));
      if (gold.accept) assert (gold.accept_depth > 0 && latest == gold.accept_depth + 1);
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
    if (!iter_out && !slots[0]) assert (!gold.result_valid && !dut.result_valid);
    if (gold.wide_valid_q[8] && gold.accept) assert (gold.entry_kind_q != 0 || gold.widening);
    if (KIND == 2) assert (add_b == 0);
    if (add_b[0])
      assert (gold.accept && gold.widening && gold.entry_aw_q==1 && gold.entry_bw_q==2 &&
      gold.entry_dw_q==2 && gold.entry_a_q==16'h3c00 && gold.entry_b_q==32'h3f800000 &&
      gold.entry_op_q==2 && !gold.entry_neg_prod_q && !gold.entry_neg_add_q);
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
  // The half FMA has 15 stages. F/D has seven, preceded by
  // nine additional stages only on widening operations.
  if (j < 15) begin : g_half
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.g_format[1].g_units.g_half_fma.u_fma.v[14-j] == half);
        assert (dut.g_format[1].g_units.g_half_fma.u_fma.v[14-j] == half);
        if (half) assert (gold.fma_extra_flags_q[14-j] == 0);
      end
  end
  if (j < 7) begin : g_fd
    localparam int A = 6 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.u_fd_fma.u_pipe.valid_q[A] == fd);
        assert (dut.u_fd_fma.u_pipe.valid_q[A] == fd);
        if (fd) begin
          assert (gold.u_fd_fma.double_q[A] == (dw == 3));
          assert (dut.u_fd_fma.double_q[A] == (dw == 3));
          assert (gold.fma_extra_flags_q[A] == {dut.wide_nv_q[A], 4'b0});
        end
        if (add_b[10+A]) assert (fd && dw == 2 && !dut.wide_nv_q[A]);
      end
  end else begin : g_wide
    localparam int A = 15 - j;
    always @(posedge i_clk)
      if (seen) begin
        assert (gold.wide_valid_q[A] == fd);
        if (fd) begin
          assert (gold.wide_dw_q[A] == dw && gold.wide_aw_q[A] == aw);
          assert ((aw+1==dw || aw==dw) && (gold.wide_bw_q[A]+1==dw || gold.wide_bw_q[A]==dw));
          assert (gold.wide_b_narrow_q[A] || gold.wide_a_narrow_q[A]);
          assert (gold.wide_a_narrow_q[A] == (aw != dw));
          assert (gold.wide_b_narrow_q[A] == (gold.wide_bw_q[A] != dw));
          assert (gold.wide_a_narrow_q[A] == dut.wide_a_narrow_q[A]);
          assert (gold.wide_dw_q[A] == dut.wide_dw_q[A]);
          assert (gold.wide_aw_q[A] == dut.wide_aw_q[A]);
          assert (gold.wide_neg_q[A] == dut.wide_neg_q[A]);
          assert (gold.wide_op_q[A] == dut.wide_op_q[A]);
          assert (gold.wide_rm_q[A] == dut.wide_rm_q[A]);
          assert (gold.wide_a_q[A] == dut.wide_a_q[A]);
          assert (gold.wide_c_q[A] == dut.wide_c_q[A]);
        end
        if (add_b[1+A])
          assert (fd && aw==1 && dw==2 && gold.wide_b_q[A]==32'h3f800000 &&
                !gold.wide_b_narrow_q[A] && gold.wide_op_q[A]==2 && !gold.wide_neg_q[A]);
      end
    if (KIND == 2) begin : g_short
      always @(posedge i_clk) if (seen && fd) assert (gold.wide_b_narrow_q[A]);
    end else begin : g_full
      always @(posedge i_clk)
        if (seen && fd) begin
          assert (gold.wide_b_narrow_q[A] == dut.g_general_b.narrow_q[A]);
          assert (gold.wide_b_q[A] == dut.g_general_b.wide_b_q[A]);
        end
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
            assert (dut.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
          end
        if (d > s)
          always @(posedge i_clk)
            if (seen && gold.wide_valid_q[8-j] && gold.wide_dw_q[8-j] == d) begin
              if (gold.wide_a_narrow_q[8-j]) begin
                assert (gold.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
                assert (dut.g_source[s].g_dest[d].g_f2f.u_convert.v[8-j]);
              end
              if (gold.wide_b_narrow_q[8-j]) begin
                assert (gold.g_widen_b[d].u_convert.v[8-j]);
                assert (dut.g_widen_b[d].u_convert.v[8-j]);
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
                    (to_int && aw==s && dw==d));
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
                    (to_fp && aw==s && dw==d));
    end
  end
end

// Both lanes instantiate the same adjacent-format converters.
// Each path has its own arbitrary payload. Check their actual
// sampling pins and valid ages. The widener task proves low flag
// bits are zero, and the half-to-single conversion of +1 for the
// explicit addition test. The launch checks below link that
// value to the exact operand and mode at age one.
(* keep *) wire [68:0] data0 = add_b[9] ? 69'h3f800000 : {cv_value[0][68], 4'b0, cv_value[0][63:0]};
`define REF_CV gold.g_source[1].g_dest[2].g_f2f.u_convert
`define DUT_CV dut.g_source[1].g_dest[2].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == `DUT_CV.i_valid);
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV

(* keep *) wire [68:0] data1 = {cv_value[1][68], 4'b0, cv_value[1][63:0]};
`define REF_CV gold.g_source[2].g_dest[3].g_f2f.u_convert
`define DUT_CV dut.g_source[2].g_dest[3].g_f2f.u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == `DUT_CV.i_valid);
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV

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

(* keep *) wire [68:0] data4 = {cv_value[4][68], 4'b0, cv_value[4][63:0]};
`define REF_CV gold.g_widen_b[2].u_convert
`define DUT_CV dut.g_widen_b[2].u_convert
always @(posedge i_clk)
  if (seen) begin
    assert (`REF_CV.i_valid == `DUT_CV.i_valid);
    if (`REF_CV.i_valid) assert ({`REF_CV.i_a, `REF_CV.i_rm} == {`DUT_CV.i_a, `DUT_CV.i_rm});
  end
`undef REF_CV
`undef DUT_CV

(* keep *) wire [68:0] data5 = {cv_value[5][68], 4'b0, cv_value[5][63:0]};
`define REF_CV gold.g_widen_b[3].u_convert
`define DUT_CV dut.g_widen_b[3].u_convert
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
          gold.g_source[1].g_dest[2].g_f2f.u_convert.i_a==16'h3c00 &&
          gold.g_source[1].g_dest[2].g_f2f.u_convert.i_rm==0);
