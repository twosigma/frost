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

module vec_int_lane_opt_equiv_formal (
    input logic i_clk,
    i_rst,
    i_valid,
    input vec_pkg::int_op_e i_op,
    input vec_pkg::sew_e i_sew,
    input logic [63:0] i_a,
    i_b,
    input logic [7:0] i_mask
);
  logic seen = 0, killed = 0;
  logic [2:0] due, filled = 0;
  logic [103:0] r, y;
  logic v, rv;
  gold_vec_int_lane gold (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_sew,
      .i_a,
      .i_b,
      .i_mask,
      .o_valid (rv),
      .o_result(r[63:0]),
      .o_mask  (r[71:64]),
      .o_narrow(r[103:72])
  );
  vec_int_lane dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_sew,
      .i_a,
      .i_b,
      .i_mask,
      .o_valid (v),
      .o_result(y[63:0]),
      .o_mask  (y[71:64]),
      .o_narrow(y[103:72])
  );
  logic [2:0] witness;
  always @(posedge i_clk) begin
    witness <= {
      witness[1:0],
      i_valid && i_op == vec_pkg::VI_ADD && i_sew == vec_pkg::SEW16 && i_a == 1 && i_b == 9
    };
    // Compare the shift stage as soon as its two input stages have
    // filled, one edge before the corresponding result reaches the port.
    if (&filled[1:0]) assert (gold.s1_shift == dut.s1_shift);
    if (&filled) begin
      if (witness[2]) assert (y[79:72] == 8'h80);
      cover (witness[2] && v && y[79:72] == 8'h80);
    end
    if (seen && i_valid && !i_rst) begin
      cover (i_b == 0 && i_op == vec_pkg::VI_SLL);
      cover (i_b == '1 && i_op == vec_pkg::VI_SRA && i_a[7] != i_a[15]);
      cover (i_op == vec_pkg::VI_ROL && i_sew == 0 && i_b[2:0] != i_b[10:8]);
      cover (i_a == '1 && i_op == vec_pkg::VI_CPOP);
      cover (i_a == 0 && i_op == vec_pkg::VI_CLZ);
      cover (i_a == 0 && i_op == vec_pkg::VI_CTZ);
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
