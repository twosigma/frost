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
    i_act
);
  logic seen = 0, killed = 0;
  logic [2:0] due, filled = 0;
  logic [63:0] r, y;
  logic v, rv;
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
    if (i_rst) full <= 0;
    else if (gold.count_q == VLEN || gold.index_q == VLEN) full <= 1;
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
    end
  end

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    filled <= {filled[1:0], 1'b1};
    due <= i_rst ? '0 : {due[1:0], i_valid};
    if (seen) begin
      assert (rv == due[2] && v == rv);
      if (rv) assert (y == r);
      if (i_rst && |due) killed <= 1;
      cover (killed && v);
      cover (&due && v);
      cover (!i_valid && !v && due[0]);
    end
  end
endmodule
