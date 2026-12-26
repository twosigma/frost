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
    i_c1_en,
    i_gmul,
    input logic [63:0] i_a,
    i_b,
    i_a1,
    i_b1,
    input logic [127:0] ll,
    lh,
    hl,
    hh,
    other_ll,
    other_mid,
    other_hh,
    input logic [127:0] i_vd,
    i_vs1,
    i_vs2
);
  // Only the cover task selects operands. The top bits exercise
  // product bit 126, and a zero multiplier witnesses a zero group.
  if (COVER_MODE) begin : g_examples
    always @(posedge i_clk) begin
      assume (i_a == 64'h8000000000000000 && i_b == 64'h8000000000000000);
      assume (i_a1 == 64'h8000000000000000 && i_b1 == 64'h8000000000000000);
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
  wire carry1 = i_valid && i_carry && i_c1_en;
  logic cv, cv1, cv5, gv, ref_gv, cv4_fast, gv_fast, ref_gv_fast;
  logic [127:0] gr, ref_gr, gr_fast, ref_gr_fast, cr, cr_fast, d1, d2;
  logic [63:0] raw, raw1;
  logic [1:0] eq;
  logic [4:0] groups, carries, carries1, high, gmul;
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
  gold_vec_ghash_group #(
      .REG_INPUT(1'b0)
  ) original_fast (
      .i_clk,
      .i_rst,
      .i_valid (group),
      .i_gmul,
      .i_vd,
      .i_vs2,
      .i_vs1,
      .o_valid (ref_gv_fast),
      .o_result(ref_gr_fast)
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
  gold_vec_clmul_lane separate1 (
      .i_clk,
      .i_rst,
      .i_valid  (carry1),
      .i_high,
      .i_a      (i_a1),
      .i_b      (i_b1),
      .o_valid  (cv1),
      .o_result (raw1),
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
      .i_c1_en,
      .i_a1,
      .i_b1,
      .o_valid(gv),
      .o_result(gr),
      .o_carry_valid(cv5),
      .o_carry(cr)
  );
  vec_ghash_shared #(
      .REG_INPUT(1'b0)
  ) shared_fast (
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
      .i_c1_en,
      .i_a1,
      .i_b1,
      .o_valid(gv_fast),
      .o_result(gr_fast),
      .o_carry_valid(cv4_fast),
      .o_carry(cr_fast)
  );
  // Prove both concrete lanes implement the carryless polynomial on
  // arbitrary inputs, including bubbles. Each byte row accumulates eight
  // shifted copies. The XOR of all rows is the product. Registration
  // and the choice of half are checked separately from the group cut.
  if (!COVER_MODE) begin : g_rows
    function automatic logic [127:0] row(input logic [63:0] a, input logic [7:0] b,
                                         input int offset);
      row = 0;
      for (int j = 0; j < 8; j++) if (b[j]) row = row ^ (128'(a) << (offset + j));
    endfunction
    logic [127:0] product;
    always_comb begin
      product = 0;
      for (int k = 0; k < 8; k++) product = product ^ gold.s1_part[k];
    end
    // A product coefficient is an XOR of single-bit products. Check
    // distributivity for every pair of one-bit terms. XOR over all
    // offsets and rows gives middle = ll ^ lh ^ hl ^ hh.
    wire [1:0] u = i_a[1:0];
    wire [1:0] vbit = i_b[1:0];
    always @(posedge i_clk) begin
      assert (((^u) & (^vbit)) == ((u[0]&vbit[0]) ^ (u[0]&vbit[1]) ^
                                    (u[1]&vbit[0]) ^ (u[1]&vbit[1])));
      if (seen) begin
        assert ({gold.s0_a, gold.s0_b, gold.s0_high} == $past({i_a, i_b, i_high}));
        assert ({dut.s0_a, dut.s0_b, dut.s0_high} == $past({i_a, i_b, i_high}));
        if (filled[1]) assert (gold.s1_high == $past(gold.s0_high));
        if (&filled) begin
          assert (r[127:0] == $past(product));
          assert (r[191:128] == $past(gold.s1_high ? product[127:64] : product[63:0]));
        end
      end
    end
    for (genvar g = 0; g < 8; g++) begin : g_byte
      wire [127:0] ref_part = row(gold.s0_a, gold.s0_b[8*g+:8], 8 * g);
      always @(posedge i_clk)
        if (seen && filled[1]) begin
          assert (gold.s1_part[g] == $past(ref_part));
          assert (gold.s1_part[g] == (128'(dut.s1_part[g]) << (8 * g)));
        end
    end
    // A three-register lane samples these pins at group age one for the
    // registered REG_INPUT=1 path (product cut at age four) and at launch
    // for the direct REG_INPUT=0 path (product cut at age three). Keep
    // both reduction cones and the registered carry path concrete, while
    // direct mode also cuts shared_fast.selected to the standalone lane
    // carry result (SBY line 36) after matching its launch inputs.
    wire [3:0][63:0] a = {
      original.u_hh.i_a, original.u_hl.i_a, original.u_lh.i_a, original.u_ll.i_a
    };
    wire [3:0][63:0] b = {
      original.u_hh.i_b, original.u_hl.i_b, original.u_lh.i_b, original.u_ll.i_b
    };
    wire matched = a[0] == a[1] && a[2] == a[3] && b[0] == b[2] && b[1] == b[3] &&
        shared.u_mid.i_a == (a[0] ^ a[3]) && shared.u_mid.i_b == (b[0] ^ b[3]) &&
        {shared.u_ll.i_a,shared.u_ll.i_b} == {a[0],b[0]} &&
        {shared.u_hh.i_a,shared.u_hh.i_b} == {a[3],b[3]};
    wire [3:0][63:0] af = {
      original_fast.u_hh.i_a, original_fast.u_hl.i_a, original_fast.u_lh.i_a, original_fast.u_ll.i_a
    };
    wire [3:0][63:0] bf = {
      original_fast.u_hh.i_b, original_fast.u_hl.i_b, original_fast.u_lh.i_b, original_fast.u_ll.i_b
    };
    wire matched_fast = af[0] == af[1] && af[2] == af[3] && bf[0] == bf[2] && bf[1] == bf[3] &&
        shared_fast.u_mid.i_a == (af[0] ^ af[3]) && shared_fast.u_mid.i_b == (bf[0] ^ bf[3]) &&
        {shared_fast.u_ll.i_a,shared_fast.u_ll.i_b} == {af[0],bf[0]} &&
        {shared_fast.u_hh.i_a,shared_fast.u_hh.i_b} == {af[3],bf[3]};
    logic [2:0] aligned, aligned_fast, carry_aligned_fast, carry_aligned1_fast;
    wire [127:0] carry_product = shared.u_ll.product;
    wire [127:0] carry1_product = shared.u_mid.product;
    wire carry_match_fast =
        {shared_fast.u_ll.i_valid, shared_fast.u_ll.i_high,
         shared_fast.u_ll.i_a, shared_fast.u_ll.i_b} ==
        {separate.i_valid, separate.i_high, separate.i_a, separate.i_b};
    wire carry_match1_fast =
        {shared_fast.u_mid.i_valid, shared_fast.u_mid.i_high,
         shared_fast.u_mid.i_a, shared_fast.u_mid.i_b} ==
        {separate1.i_valid, separate1.i_high, separate1.i_a, separate1.i_b};
    (* keep *) wire [127:0] low = aligned[2] ? ll : other_ll;
    (* keep *) wire [127:0] mid = aligned[2] ? ll ^ lh ^ hl ^ hh : other_mid;
    (* keep *) wire [127:0] upper = aligned[2] ? hh : other_hh;
    (* keep *) wire [127:0] low_fast = aligned_fast[2] ? ll : other_ll;
    (* keep *) wire [127:0] mid_fast = aligned_fast[2] ? ll ^ lh ^ hl ^ hh : other_mid;
    (* keep *) wire [127:0] upper_fast = aligned_fast[2] ? hh : other_hh;
    (* keep *) wire [63:0] sel_fast = carry_aligned_fast[2] ? raw : other_ll[63:0];
    (* keep *) wire [63:0] sel1_fast = carry_aligned1_fast[2] ? raw1 : other_mid[63:0];
    always @(posedge i_clk) begin
      aligned <= {aligned[1:0], matched};
      aligned_fast <= {aligned_fast[1:0], matched_fast};
      carry_aligned_fast <= {carry_aligned_fast[1:0], carry_match_fast};
      carry_aligned1_fast <= {carry_aligned1_fast[1:0], carry_match1_fast};
      if (seen) begin
        if (groups[0]) assert (matched);
        assert ((groups[3:1] & ~aligned) == 0);
        if (group) assert (matched_fast);
        assert ((groups[2:0] & ~aligned_fast) == 0);
        if (carry) assert (carry_match_fast && carry_match1_fast);
        assert ((carries[2:0] & ~carry_aligned_fast) == 0);
        assert ((carries[2:0] & ~carry_aligned1_fast) == 0);
      end
      if (!seen) assert (filled == 0);
      if (seen) begin
        assert (filled[0] && (!filled[2] || filled[1]));
        assert ((due & ~filled) == 0);
        assert ({gold.s1_valid, gold.s0_valid} == due[1:0]);
        assert ({dut.s1_valid, dut.s0_valid} == due[1:0]);
        assert ({original.lane_valid,original.u_ll.s1_valid,original.u_ll.s0_valid,
                 original.s0_valid} == groups[3:0]);
        assert ({original_fast.lane_valid,original_fast.u_ll.s1_valid,original_fast.u_ll.s0_valid}
                == groups[2:0]);
        assert ({eq[0], cv, separate.s1_valid, separate.s0_valid} == carries[3:0]);
        assert ({cv1, separate1.s1_valid, separate1.s0_valid} == carries1[2:0]);
        assert ({gold.s0_a, gold.s0_b, gold.s0_high} == {dut.s0_a, dut.s0_b, dut.s0_high});
        if (filled[1]) assert (gold.s1_high == dut.s1_high);
        if (carries[0]) begin
          assert ({separate.s0_a,separate.s0_b,separate.s0_high} ==
                  {shared.s0_s[63:0],shared.s0_h[63:0],shared.s0_high});
          assert ({separate1.s0_a,separate1.s0_b,separate1.s0_high,separate1.s0_valid} ==
                  {shared.s0_s[127:64],shared.s0_h[127:64],shared.s0_high,shared.s0_c1_en});
        end
        if (carries[1]) begin
          assert (separate.s1_high == shared.u_ll.s0_high);
          assert (separate1.s1_high == shared.u_mid.s0_high);
        end
        if (carries[2]) begin
          assert (raw == (shared.u_ll.s1_high ? carry_product[127:64] : carry_product[63:0]));
          assert (raw1 == (shared.u_mid.s1_high ? carry1_product[127:64] : carry1_product[63:0]));
          assert (raw == shared_fast.selected);
          assert (raw1 == shared_fast.selected1);
        end
        if (carries[3]) assert (d1 == {shared.selected1, shared.selected});
      end
    end
    for (genvar g = 0; g < 8; g++) begin : g_carry
      always @(posedge i_clk) begin
        if (seen && carries[1]) begin
          assert (separate.s1_part[g] == (128'(shared.u_ll.part[g]) << (8 * g)));
          assert (separate1.s1_part[g] == (128'(shared.u_mid.part[g]) << (8 * g)));
        end
      end
    end
  end

  always @(posedge i_clk) begin
    eq <= i_rst ? '0 : {eq[0], cv};
    d1 <= {raw1, raw};
    d2 <= d1;
    groups <= i_rst ? '0 : {groups[3:0], group};
    carries <= i_rst ? '0 : {carries[3:0], carry};
    carries1 <= i_rst ? '0 : {carries1[3:0], carry1};
    high <= {high[3:0], i_high};
    gmul <= {gmul[3:0], i_gmul};
    if (seen) begin
      assert (groups[3:0] == shared.g_valid_q && carries[3:0] == shared.c_valid_q);
      assert (groups[2:0] == shared_fast.g_valid_q && carries[2:0] == shared_fast.c_valid_q);
      assert (ref_gv == groups[4] && gv == ref_gv);
      assert (ref_gv_fast == groups[3] && gv_fast == ref_gv_fast);
      assert (eq[1] == carries[4] && cv5 == eq[1]);
      assert (eq[0] == carries[3] && cv4_fast == eq[0]);
      if (groups[3]) assert (original.full == shared.full);
      if (groups[2]) assert (original_fast.full == shared_fast.full);
      if (ref_gv) assert (gr == ref_gr);
      if (ref_gv_fast) assert (gr_fast == ref_gr_fast);
      if (eq[1]) assert (cr == d2);
      if (eq[0]) assert (cr_fast == d1);
      cover (gv && gmul[4] && carries[3]);
      cover (gv_fast && gmul[3] && carries[2]);
      cover (cv5 && high[4] && groups[3]);
      cover (cv4_fast && high[3] && groups[2]);
      cover (cv5 && !high[4]);
      cover (cv5 && carries1[4] && !high[4]);
      cover (cv4_fast && carries1[3] && high[3]);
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
