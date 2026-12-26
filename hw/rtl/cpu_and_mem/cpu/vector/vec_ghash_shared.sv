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

// GHASH and raw carry-less multiply share LL and MID. The two independent owner
// pipes track prep (when REG_INPUT=1) and all three product registers,
// including bubbles. When REG_INPUT=0, the caller supplies registered inputs
// directly into the carry-less multiplier input registers (four stages total).
module vec_ghash_shared #(
    parameter bit REG_INPUT = 1'b1
) (
    input  logic         i_clk,
    input  logic         i_rst,
    input  logic         i_valid,
    input  logic         i_gmul,          // vgmul.vv (no X); vghsh.vv otherwise
    input  logic [127:0] i_vd,
    input  logic [127:0] i_vs2,
    input  logic [127:0] i_vs1,
    input  logic         i_carry,
    i_high,
    input  logic [ 63:0] i_a,
    i_b,
    input  logic         i_c1_en = 1'b0,
    input  logic [ 63:0] i_a1 = '0,
    input  logic [ 63:0] i_b1 = '0,
    output logic         o_carry_valid,
    output logic [127:0] o_carry,
    output logic         o_valid,
    output logic [127:0] o_result
);

  // Reverse the bits of every byte.
  function automatic logic [127:0] brev8(input logic [127:0] x);
    for (int i = 0; i < 16; i++) for (int j = 0; j < 8; j++) brev8[8*i+j] = x[8*i+7-j];
  endfunction

  // Stage 0: the operands in coefficient order (registered when REG_INPUT=1,
  // or folded into the multiplier input registers when REG_INPUT=0).
  localparam int unsigned ValidW = REG_INPUT ? 4 : 3;
  logic [ValidW-1:0] g_valid_q, c_valid_q;
  logic s0_g_valid, s0_c_valid, s0_c1_en, s0_high;
  logic [127:0] gh_s, gh_h;
  logic [127:0] s0_s, s0_h;
  logic [63:0] mid_a, mid_b, hh_a, hh_b;
  assign gh_s = brev8(i_gmul ? i_vd : (i_vd ^ i_vs1));
  assign gh_h = brev8(i_vs2);

  if (REG_INPUT) begin : g_reg_input
    always_ff @(posedge i_clk) begin
      g_valid_q <= i_rst ? '0 : {g_valid_q[2:0], i_valid};
      c_valid_q <= i_rst ? '0 : {c_valid_q[2:0], i_carry};
      s0_s <= i_carry ? {i_a1, i_a} : gh_s;
      s0_h <= i_carry ? {i_b1, i_b} : gh_h;
      s0_high <= i_high;
      s0_c1_en <= i_c1_en;
    end
    assign s0_g_valid = g_valid_q[0];
    assign s0_c_valid = c_valid_q[0];
    assign mid_a = s0_c_valid ? s0_s[127:64] : (s0_s[63:0] ^ s0_s[127:64]);
    assign mid_b = s0_c_valid ? s0_h[127:64] : (s0_h[63:0] ^ s0_h[127:64]);
    assign hh_a = s0_s[127:64];
    assign hh_b = s0_h[127:64];
  end else begin : g_direct_input
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        g_valid_q <= '0;
        c_valid_q <= '0;
      end else begin
        g_valid_q <= {g_valid_q[1:0], i_valid};
        c_valid_q <= {c_valid_q[1:0], i_carry};
      end
    end
    assign s0_s = i_carry ? 128'(i_a) : gh_s;
    assign s0_h = i_carry ? 128'(i_b) : gh_h;
    assign s0_high = i_high;
    assign s0_g_valid = i_valid;
    assign s0_c_valid = i_carry;
    assign s0_c1_en = i_c1_en;
    // u_mid shares carry lane 1 with GHASH Karatsuba; u_hh serves GHASH/GMUL only.
    assign mid_a = i_carry ? i_a1 : (gh_s[63:0] ^ gh_s[127:64]);
    assign mid_b = i_carry ? i_b1 : (gh_h[63:0] ^ gh_h[127:64]);
    assign hh_a = gh_s[127:64];
    assign hh_b = gh_h[127:64];
  end

  logic [127:0] p_ll, p_mid, p_hh;
  logic [63:0] selected, selected1;
  vec_clmul_lane u_ll (
      .i_clk,
      .i_rst,
      .i_valid(s0_g_valid || s0_c_valid),
      .i_high(s0_high),
      .i_a(s0_s[63:0]),
      .i_b(s0_h[63:0]),
      .o_valid(),
      .o_result(selected),
      .o_product(p_ll)
  );
  vec_clmul_lane u_mid (
      .i_clk,
      .i_rst,
      .i_valid(s0_g_valid || (s0_c_valid && s0_c1_en)),
      .i_high(s0_high),
      .i_a(mid_a),
      .i_b(mid_b),
      .o_valid(),
      .o_result(selected1),
      .o_product(p_mid)
  );
  vec_clmul_lane u_hh (
      .i_clk,
      .i_rst,
      .i_valid(s0_g_valid),
      .i_high(1'b0),
      .i_a(hh_a),
      .i_b(hh_b),
      .o_valid(),
      .o_result(),
      .o_product(p_hh)
  );

  // Fold the 256-bit product modulo x^128 + x^7 + x^2 + x + 1: each set bit
  // at or above 128 clears itself and adds x^7 + x^2 + x + 1 shifted to it.
  logic [255:0] full, folded;
  always_comb begin
    full   = {p_hh, p_ll} ^ {64'b0, p_mid ^ p_ll ^ p_hh, 64'b0};
    folded = full;
    for (int i = 255; i >= 128; i--) begin
      folded[i-128] = folded[i-128] ^ folded[i];
      folded[i-127] = folded[i-127] ^ folded[i];
      folded[i-126] = folded[i-126] ^ folded[i];
      folded[i-121] = folded[i-121] ^ folded[i];
    end
  end

  if (REG_INPUT) begin : g_reg_output
    always_ff @(posedge i_clk) begin
      o_valid <= !i_rst && g_valid_q[3];
      o_carry_valid <= !i_rst && c_valid_q[3];
      o_carry <= {selected1, selected};
      o_result <= brev8(folded[127:0]);
    end
  end else begin : g_direct_output
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        o_valid <= 1'b0;
        o_carry_valid <= 1'b0;
      end else begin
        o_valid <= g_valid_q[2];
        o_carry_valid <= c_valid_q[2];
      end
      o_carry  <= {selected1, selected};
      o_result <= brev8(folded[127:0]);
    end
  end

endmodule
