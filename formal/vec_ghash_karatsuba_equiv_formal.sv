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

module vec_ghash_karatsuba_equiv_formal #(
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic i_high,
    i_carry,
    i_gmul,
    input logic [63:0] i_a,
    i_b,
    input logic [127:0] i_vd,
    i_vs1,
    i_vs2
);
  // Only the cover task selects operands. The top bits exercise
  // product bit 126, and a zero multiplier witnesses a zero group.
  if (COVER_MODE) begin : g_examples
    always @(posedge i_clk) begin
      assume (i_a == 64'h8000000000000000 && i_b == 64'h8000000000000000);
      assume (i_vs2 == 0 && i_vd == 0 && i_vs1 == 0);
    end
  end
  logic seen = 0, killed = 0;
  logic [2:0] due, filled = 0;
  logic [191:0] r, y;
  logic v, rv;
  // The full product and the selected half are unconditional ports.
  gold_vec_clmul_lane gold (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_high,
      .i_a,
      .i_b,
      .o_valid  (rv),
      .o_product(r[127:0]),
      .o_result (r[191:128])
  );
  vec_clmul_lane dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_high,
      .i_a,
      .i_b,
      .o_valid  (v),
      .o_product(y[127:0]),
      .o_result (y[191:128])
  );
  wire group = i_valid && !i_carry;
  wire carry = i_valid && i_carry;
  logic cv, cv5, gv, ref_gv;
  logic [127:0] gr, ref_gr;
  logic [63:0] cr, raw, d1, d2;
  logic [1:0] eq;
  logic [4:0] groups, carries, high, gmul;
  gold_vec_ghash_group original (
      .i_clk,
      .i_rst,
      .i_valid (group),
      .i_gmul,
      .i_vd,
      .i_vs2,
      .i_vs1,
      .o_valid (ref_gv),
      .o_result(ref_gr)
  );
  gold_vec_clmul_lane separate (
      .i_clk,
      .i_rst,
      .i_valid  (carry),
      .i_high,
      .i_a,
      .i_b,
      .o_valid  (cv),
      .o_result (raw),
      .o_product()
  );
  vec_ghash_shared shared (
      .i_clk,
      .i_rst,
      .i_valid(group),
      .i_gmul,
      .i_vd,
      .i_vs2,
      .i_vs1,
      .i_carry(carry),
      .i_high,
      .i_a,
      .i_b,
      .o_valid(gv),
      .o_result(gr),
      .o_carry_valid(cv5),
      .o_carry(cr)
  );
  always @(posedge i_clk) begin
    eq <= i_rst ? '0 : {eq[0], cv};
    d1 <= raw;
    d2 <= d1;
    groups <= i_rst ? '0 : {groups[3:0], group};
    carries <= i_rst ? '0 : {carries[3:0], carry};
    high <= {high[3:0], i_high};
    gmul <= {gmul[3:0], i_gmul};
    if (seen) begin
      assert (groups[3:0] == shared.g_valid_q && carries[3:0] == shared.c_valid_q);
      assert (ref_gv == groups[4] && gv == ref_gv);
      assert (eq[1] == carries[4] && cv5 == eq[1]);
      if (groups[3]) assert (original.full == shared.full);
      if (ref_gv) assert (gr == ref_gr);
      if (eq[1]) assert (cr == d2);
      cover (gv && gmul[4] && carries[3]);
      cover (cv5 && high[4] && groups[3]);
      cover (cv5 && !high[4]);
      cover (gv && !gmul[4] && gr == 0);
      cover (v && y[126]);
      for (int k = 0; k < 5; k++) cover (i_rst && (groups[k] || carries[k]));
    end
  end

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    filled <= {filled[1:0], 1'b1};
    due <= i_rst ? '0 : {due[1:0], i_valid};
    if (seen) begin
      assert (rv == due[2] && v == rv);
      if (rv || &filled) assert (y == r);
      if (i_rst && |due) killed <= 1;
      cover (killed && v);
      cover (&due && v);
      cover (!i_valid && !v && due[0]);
    end
  end
endmodule
