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

module vec_aes_group_equiv_formal (
    input logic i_clk,
    i_rst,
    i_valid,
    input vec_pkg::aes_op_e i_op,
    input logic [3:0] i_rnd,
    input logic [127:0] i_state,
    i_key
);
  logic seen = 0, killed = 0;
  logic [3:0] due, filled = 0;
  logic [127:0] r, y;
  logic v, rv;
  gold_vec_aes_group gold (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_rnd,
      .i_state,
      .i_key,
      .o_valid (rv),
      .o_result(r)
  );
  vec_aes_group dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_op,
      .i_rnd,
      .i_state,
      .i_key,
      .o_valid (v),
      .o_result(y)
  );
  logic [11:0] ops;
  logic [15:0] rounds;
  always @(posedge i_clk) begin
    if (i_valid) assume (i_op <= vec_pkg::VA_KF2);
    ops <= {ops[8:0], i_op};
    rounds <= {rounds[11:0], i_rnd};
    if (seen) begin
      assert ({dut.s2_valid, dut.s1_valid, dut.s0_valid} == due[2:0]);
      assert ({gold.s2_valid, gold.s1_valid, gold.s0_valid} == due[2:0]);
      // Data advances on bubbles too. Relate every populated stage so the
      // unqualified comparison after pipeline fill is inductive.
      if (due[0] || filled[0]) begin
        assert ({dut.s0_op, dut.s0_rnd} == {gold.s0_op, gold.s0_rnd});
        assert ({dut.s0_state, dut.s0_key} == {gold.s0_state, gold.s0_key});
      end
      if (due[1] || filled[1]) begin
        assert ({dut.s1_state, dut.s1_key} == {gold.s1_state, gold.s1_key});
        assert ({dut.s1_op, dut.s1_rnd} == {gold.s1_op, gold.s1_rnd});
        case (gold.s1_op)
          vec_pkg::VA_KF1, vec_pkg::VA_KF2: assert (dut.s1_sub[127:96] == gold.s1_key_sub);
          vec_pkg::VA_DM, vec_pkg::VA_DF: assert (dut.s1_sub == gold.s1_inv);
          default: assert (dut.s1_sub == gold.s1_fwd);
        endcase
      end
      if (due[2] || filled[2]) begin
        assert (dut.s2_op == gold.s2_op && dut.s2_key == gold.s2_key);
        case (gold.s2_op)
          vec_pkg::VA_EM: assert (dut.s2_data == gold.s2_shifted);
          vec_pkg::VA_KF1, vec_pkg::VA_KF2: assert (dut.s2_data == gold.s2_sched);
          default: assert (dut.s2_data == gold.s2_added);
        endcase
      end
      cover (&due && ops == {vec_pkg::VA_KF1, vec_pkg::VA_EM, vec_pkg::VA_KF2, vec_pkg::VA_DM});
      cover (&due[3:1] && ops[11:3] == {vec_pkg::VA_DF, vec_pkg::VA_Z, vec_pkg::VA_EF});
    end
  end
  for (genvar op = 0; op < 7; op++) begin : g_op
    for (genvar rnd = 0; rnd < 16; rnd++) begin : g_rnd
      always @(posedge i_clk)
        cover (seen && rv && v && ops[11:9] == 3'(op) && rounds[15:12] == 4'(rnd));
    end
  end

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    if (!seen) assert (filled == 0);
    seen <= 1;
    filled <= {filled[2:0], 1'b1};
    due <= i_rst ? '0 : {due[2:0], i_valid};
    if (seen) begin
      assert (rv == due[3] && v == rv);
      if (rv || &filled) assert (y == r);
      if (i_rst && |due) killed <= 1;
      cover (killed && v);
      cover (&due && v);
      cover (!i_valid && !v && due[0]);
    end
  end
endmodule
