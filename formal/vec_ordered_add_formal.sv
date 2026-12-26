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

// Compare each ordered addition with the reference vector FMA's add operation.
// Every input bit and legal rounding mode is free. Delay only the new result
// to align the pipelines; neither arithmetic datapath is abstracted.
module vec_ordered_add_formal #(
    parameter int unsigned EXP = 8,
    parameter int unsigned FRAC = 23,
    localparam int unsigned W = 1 + EXP + FRAC
) (
    input logic i_clk
);
  localparam int Stages = FRAC > 23 ? 5 : (FRAC < 23 ? 3 : 4);
  localparam int Delay  = 15 - Stages;
  logic initial_reset = 1'b1;
  always_ff @(posedge i_clk) initial_reset <= 1'b0;
  (* anyseq *) logic reset, valid;
  (* anyseq *) logic [W-1:0] a, b;
  (* anyseq *) logic [2:0] rm;
  wire rst = initial_reset || reset;
  always_comb assume (rm < 5);

  logic new_valid, ref_valid;
  logic [W-1:0] new_result, ref_result;
  logic [4:0] new_flags, ref_flags;
  vec_ordered_add #(
      .EXP (EXP),
      .FRAC(FRAC)
  ) u_dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_rm(rm),
      .i_a(a),
      .i_b(b),
      .o_valid(new_valid),
      .o_result(new_result),
      .o_flags(new_flags)
  );
  vec_fma #(
      .EXP (EXP),
      .FRAC(FRAC)
  ) u_reference (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_rm(rm),
      .i_op(2'd2),
      .i_neg_prod(1'b0),
      .i_neg_add(1'b0),
      .i_a(a),
      .i_b({W{1'b0}}),
      .i_c(b),
      .o_valid(ref_valid),
      .o_result(ref_result),
      .o_flags(ref_flags)
  );
  logic [Delay-1:0] valid_q;
  logic [W-1:0] result_q[Delay];
  logic [4:0] flags_q[Delay];
  always_ff @(posedge i_clk) begin
    if (rst) valid_q <= '0;
    else valid_q <= {valid_q[Delay-2:0], new_valid};
    result_q[0] <= new_result;
    flags_q[0]  <= new_flags;
    for (int k = 1; k < Delay; k++) begin
      result_q[k] <= result_q[k-1];
      flags_q[k]  <= flags_q[k-1];
    end
    if (!initial_reset) begin
      p_valid : assert (valid_q[Delay-1] == ref_valid);
      if (ref_valid) begin
        p_result : assert (result_q[Delay-1] == ref_result);
        p_flags : assert (flags_q[Delay-1] == ref_flags);
      end
      c_result : cover (ref_valid);
      c_invalid : cover (ref_valid && ref_flags[4]);
      c_overflow : cover (ref_valid && ref_flags[2]);
      c_negative_zero : cover (ref_valid && ref_result == {1'b1, {(W - 1) {1'b0}}});
    end
  end
endmodule
