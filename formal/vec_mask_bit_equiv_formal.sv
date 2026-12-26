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

module vec_mask_bit_equiv_formal #(
    parameter int VLEN = 128,
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input vec_pkg::mask_op_e i_op,
    input logic i_first,
    i_a,
    i_act,
    input vec_pkg::sew_e i_p_sew,
    input logic [63:0] i_p_a,
    input logic [63:0] i_p_act
);
  localparam int unsigned CountBits = $clog2(VLEN + 1);

  logic seen = 0, killed = 0;
  logic [2:0] due, filled = 0;
  logic [63:0] r, y, pr;
  logic v, rv, pv;
  vec_mask_unit #(
      .MAX_BITS(VLEN)
  ) gold (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_first,
      .i_sew(vec_pkg::SEW64),
      .i_a(64'(i_a)),
      .i_act(64'(i_act)),
      .i_b('0),
      .o_valid(rv),
      .o_result(r),
      .o_scalar()
  );
  vec_mask_bit #(
      .MAX_BITS(VLEN)
  ) dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_first,
      .i_a,
      .i_act,
      .o_valid (v),
      .o_result(y)
  );
  // Production 64-bit packed vec_mask_unit exercised across all SEWs
  // (SEW8/16/32/64), all 5 mask ops (vmsbf/vmsif/vmsof/viota/vid), arbitrary
  // 64-bit source/active masks, i_first reseeding, and multi-beat carries.
  vec_mask_unit #(
      .MAX_BITS(VLEN)
  ) u_packed (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_first,
      .i_sew(i_p_sew),
      .i_a(i_p_a),
      .i_act(i_p_act),
      .i_b('0),
      .o_valid(pv),
      .o_result(pr),
      .o_scalar()
  );

  // Independent per-bit / per-element RVV 1.0 reference model for u_packed.
  logic p0_valid, p1_valid, p0_first, p1_first, ref_valid_q;
  vec_pkg::mask_op_e p0_op, p1_op;
  vec_pkg::sew_e p0_sew, p1_sew;
  logic [63:0] p0_a, p1_a, p0_act, p1_act;
  logic ref_found_q;
  logic [CountBits-1:0] ref_count_q, ref_index_q;
  logic [63:0] ref_res_q;

  logic ref_f_cur, ref_s1_any;
  logic [CountBits-1:0] ref_c_cur, ref_idx_cur;
  logic [63:0] ref_res_next, ref_s1_lowest, ref_s1_below;
  logic [3:0] ref_s1_prefix[8];
  logic [3:0] ref_s1_wpop;
  always_comb begin
    logic hit;
    logic [63:0] x1;
    logic [3:0] run;
    logic [CountBits:0] c_wide, idx_wide;
    ref_f_cur = p1_first ? 1'b0 : ref_found_q;
    c_wide = {1'b0, p1_first ? CountBits'(0) : ref_count_q};
    idx_wide = {1'b0, p1_first ? CountBits'(0) : ref_index_q};
    ref_res_next = 64'd0;
    hit = 1'b0;
    x1 = p1_a & p1_act;
    ref_s1_any = 1'b0;
    ref_s1_lowest = 64'd0;
    ref_s1_below = 64'd0;
    for (int j = 0; j < 64; j++) begin
      ref_s1_below[j]  = !ref_s1_any && !x1[j];
      ref_s1_lowest[j] = !ref_s1_any && x1[j];
      if (x1[j]) ref_s1_any = 1'b1;
    end
    run = 4'd0;
    for (int k = 0; k < 8; k++) begin
      ref_s1_prefix[k] = run;
      if (k < (8 >> p1_sew) && x1[k]) run = run + 4'd1;
    end
    ref_s1_wpop = run;
    case (p1_op)
      vec_pkg::VK_SBF, vec_pkg::VK_SIF, vec_pkg::VK_SOF: begin
        for (int j = 0; j < 64; j++) begin
          hit = p1_act[j] && p1_a[j];
          if (!ref_f_cur) begin
            if (p1_op == vec_pkg::VK_SBF) ref_res_next[j] = p1_act[j] && !hit;
            else if (p1_op == vec_pkg::VK_SIF) ref_res_next[j] = p1_act[j];
            else ref_res_next[j] = hit;
          end
          if (hit) ref_f_cur = 1'b1;
        end
      end
      vec_pkg::VK_IOTA: begin
        case (p1_sew)
          vec_pkg::SEW8: begin
            for (int k = 0; k < 8; k++) begin
              ref_res_next[8*k+:8] = c_wide[7:0];
              if (p1_act[k] && p1_a[k]) c_wide = c_wide + (CountBits + 1)'(1);
            end
          end
          vec_pkg::SEW16: begin
            for (int k = 0; k < 4; k++) begin
              ref_res_next[16*k+:16] = 16'(c_wide);
              if (p1_act[k] && p1_a[k]) c_wide = c_wide + (CountBits + 1)'(1);
            end
          end
          vec_pkg::SEW32: begin
            for (int k = 0; k < 2; k++) begin
              ref_res_next[32*k+:32] = 32'(c_wide);
              if (p1_act[k] && p1_a[k]) c_wide = c_wide + (CountBits + 1)'(1);
            end
          end
          default: begin
            ref_res_next = 64'(c_wide[CountBits-1:0]);
            if (p1_act[0] && p1_a[0]) c_wide = c_wide + (CountBits + 1)'(1);
          end
        endcase
      end
      default: begin  // vec_pkg::VK_ID
        case (p1_sew)
          vec_pkg::SEW8: begin
            for (int k = 0; k < 8; k++) begin
              ref_res_next[8*k+:8] = idx_wide[7:0];
              idx_wide = idx_wide + (CountBits + 1)'(1);
            end
          end
          vec_pkg::SEW16: begin
            for (int k = 0; k < 4; k++) begin
              ref_res_next[16*k+:16] = 16'(idx_wide);
              idx_wide = idx_wide + (CountBits + 1)'(1);
            end
          end
          vec_pkg::SEW32: begin
            for (int k = 0; k < 2; k++) begin
              ref_res_next[32*k+:32] = 32'(idx_wide);
              idx_wide = idx_wide + (CountBits + 1)'(1);
            end
          end
          default: begin
            ref_res_next = 64'(idx_wide[CountBits-1:0]);
            idx_wide = idx_wide + (CountBits + 1)'(1);
          end
        endcase
      end
    endcase
    ref_c_cur   = c_wide[CountBits-1:0];
    ref_idx_cur = idx_wide[CountBits-1:0];
  end

  // Witness both long runs with uninterrupted IOTA or ID. Leave the
  // first few clocks and the post-run reseed free for the short covers.
  // The induction task has no such stimulus restrictions.
  if (COVER_MODE) begin : g_stream
    int unsigned cycle = 0;
    always @(posedge i_clk) begin
      cycle <= cycle + 1;
      if (cycle >= 5 && cycle < VLEN + 5) begin
        assume (!i_rst && i_valid && i_act && i_a);
        assume (i_first == (cycle == 5));
        assume (i_op == vec_pkg::VK_IOTA || i_op == vec_pkg::VK_ID);
        if (cycle > 5) assume ($stable(i_op));
      end
    end
  end
  logic full;
  always @(posedge i_clk) begin
    if (i_valid) assume (i_op >= vec_pkg::VK_SBF && i_op <= vec_pkg::VK_ID);
    if (i_rst) begin
      full <= 0;
      p0_valid <= 1'b0;
      p1_valid <= 1'b0;
      ref_valid_q <= 1'b0;
      ref_found_q <= 1'b0;
      ref_count_q <= '0;
      ref_index_q <= '0;
    end else begin
      if (gold.count_q == VLEN || gold.index_q == VLEN) full <= 1;
      p0_valid <= i_valid;
      p1_valid <= p0_valid;
      ref_valid_q <= p1_valid;
      if (p1_valid) begin
        ref_found_q <= ref_f_cur;
        ref_count_q <= ref_c_cur;
        ref_index_q <= ref_idx_cur;
      end
    end
    p0_first <= i_first;
    p0_op <= i_op;
    p0_sew <= i_p_sew;
    p0_a <= i_p_a;
    p0_act <= i_p_act;
    p1_first <= p0_first;
    p1_op <= p0_op;
    p1_sew <= p0_sew;
    p1_a <= p0_a;
    p1_act <= p0_act;
    ref_res_q <= ref_res_next;

    if (seen) begin
      assert ({dut.count_q, dut.index_q, dut.found_q} ==
              {gold.count_q, gold.index_q, gold.found_q});
      assert ({dut.s0_valid, dut.s1_valid} == {gold.s0_valid, gold.s1_valid});
      if (dut.s0_valid) assert (gold.s0_first == dut.s0_first && gold.s0_op == dut.s0_op);
      if (dut.s1_valid) begin
        assert (gold.s1_first == dut.s1_first && gold.s1_op == dut.s1_op);
        cover (dut.s1_first && !dut.s1_act && dut.found_q);
        cover (full && dut.s1_first && !dut.s1_act);
      end
      cover (gold.count_q == VLEN && v);
      cover (gold.index_q == VLEN && v);

      // Full 64-bit packed vec_mask_unit equivalence against per-element RVV 1.0 reference.
      assert ({u_packed.s0_valid, u_packed.s1_valid, pv} == {p0_valid, p1_valid, ref_valid_q});
      assert ({u_packed.count_q, u_packed.index_q, u_packed.found_q} ==
              {ref_count_q, ref_index_q, ref_found_q});
      if (p0_valid) begin
        assert (p0_op >= vec_pkg::VK_SBF && p0_op <= vec_pkg::VK_ID);
        assert ({u_packed.s0_first, u_packed.s0_op, u_packed.s0_sew, u_packed.s0_a, u_packed.s0_act}
                == {p0_first, p0_op, p0_sew, p0_a, p0_act});
      end
      if (p1_valid) begin
        assert (p1_op >= vec_pkg::VK_SBF && p1_op <= vec_pkg::VK_ID);
        assert ({u_packed.s1_first, u_packed.s1_op, u_packed.s1_sew, u_packed.s1_act} ==
                {p1_first, p1_op, p1_sew, p1_act});
        assert (u_packed.s1_any == ref_s1_any);
        assert (u_packed.s1_lowest == ref_s1_lowest);
        assert (u_packed.s1_below == ref_s1_below);
        for (int k = 0; k < 8; k++) assert (u_packed.s1_prefix[k] == ref_s1_prefix[k]);
        assert (u_packed.s1_word_pop == ref_s1_wpop);
        cover (!p1_first && ref_found_q &&
               (p1_op == vec_pkg::VK_SBF || p1_op == vec_pkg::VK_SIF || p1_op == vec_pkg::VK_SOF));
        cover (!p1_first && p1_op == vec_pkg::VK_IOTA && p1_sew == vec_pkg::SEW8 &&
               ref_count_q >= CountBits'(8));
        cover (!p1_first && p1_op == vec_pkg::VK_ID && p1_sew == vec_pkg::SEW8 &&
               ref_index_q >= CountBits'(8));
      end
      if (pv) assert (pr == ref_res_q);
    end
  end

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    filled <= {filled[1:0], 1'b1};
    due <= i_rst ? '0 : {due[1:0], i_valid};
    if (seen) begin
      assert (rv == due[2] && v == rv && pv == rv);
      if (rv) assert (y == r);
      if (i_rst && |due) killed <= 1;
      cover (killed && v);
      cover (&due && v);
      cover (!i_valid && !v && due[0]);
    end
  end
endmodule
