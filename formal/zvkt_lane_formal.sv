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

module zvkt_lane_formal (
    input logic i_clk
);
  (* anyseq *) logic rst, valid;
  (* anyseq *) vec_pkg::int_op_e op;
  (* anyseq *) vec_pkg::sew_e sew;
  (* anyseq *) logic [1:0][63:0] a, b;
  (* anyseq *) logic [1:0][7:0] mask;
  logic [1:0] out_valid;
  logic [2:0] expected;
  vec_pkg::int_op_e launched_op[3];
  logic [2:0] different;
  logic started = 1'b0;
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    vec_int_lane dut (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid(valid),
        .i_op(op),
        .i_sew(sew),
        .i_a(a[c]),
        .i_b(b[c]),
        .i_mask(mask[c]),
        .o_valid(out_valid[c]),
        .o_result(),
        .o_narrow(),
        .o_mask()
    );
  end
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (rst);
    if (rst) expected <= '0;
    else expected <= {expected[1:0], valid};
    launched_op[0] <= op;
    launched_op[1] <= launched_op[0];
    launched_op[2] <= launched_op[1];
    different <= {different[1:0], a[0] != a[1] && b[0] != b[1] && mask[0] != mask[1]};
    if (started) begin
      assert (out_valid[0] == out_valid[1]);
      assert (out_valid[0] == expected[2]);
      for (int k = 0; k < 32; k++) begin
        cover (&expected && launched_op[2] == vec_pkg::int_op_e'(k));
      end
      cover (&expected && different[2]);
    end
  end
endmodule
