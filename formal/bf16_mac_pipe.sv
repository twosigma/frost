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

// The fact that bf16_mac_equiv relies on with INDUCTION. The answer to a
// single-precision fused multiply-add depends only on its own operands and
// rounding mode, whatever single- or double-precision operations surround it
// and whatever the registers held at first. Two pipelines each take arbitrary
// operations of their own. Whenever both take the same multiply-add in one
// clock, their answers agree. Both pipelines are built as the vector lanes
// build them, with FP16 (ENABLE_FP16), and i_half stays low: a BF16
// multiply-add is a single-precision operation, and bf16_mac_equiv asserts
// that its lane has no FP16 operation in flight. FP16 operations around it are
// not covered here.
module bf16_mac_pipe (
    input logic clk,
    input riscv_pkg::instr_op_e [1:0] op,
    input logic [1:0][2:0] rm,
    input logic [1:0][63:0] src1,
    src2,
    src3
);
  localparam int Depth = riscv_pkg::FpPipeDepth;
  logic [Depth-1:0] same = 0;
  logic [1:0][63:0] result;
  riscv_pkg::fp_flags_t [1:0] flags;
  always_ff @(posedge clk)
    same <= {
      same[Depth-2:0],
      op[0] == riscv_pkg::FMADD_S && op[1] == op[0] && rm[1] == rm[0] &&
          src1[1] == src1[0] && src2[1] == src2[0] && src3[1] == src3[0]
    };
  for (genvar i = 0; i < 2; i++) begin : g_pipe
    fp_fma_pipe #(
        .BOXED_SOURCES(1),
        .ENABLE_FP16  (1'b1)
    ) pipeline (
        .i_clk(clk),
        .i_rst_n(1'b1),
        .i_valid(1'b1),
        .i_op(op[i]),
        .i_rm(rm[i]),
        .i_src1(src1[i]),
        .i_src2(src2[i]),
        .i_src3(src3[i]),
        .i_half(1'b0),
        .o_valid(),
        .o_result(result[i]),
        .o_flags(flags[i])
    );
  end
  always_comb begin
    if (same[Depth-1]) assert ({result[1], flags[1]} == {result[0], flags[0]});
    cover (same[Depth-1] && !same[Depth-2] && result[0] == 64'hffffffff3f7fffff && flags[0] == 1);
  end
endmodule
