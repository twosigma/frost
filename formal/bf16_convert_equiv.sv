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

module bf16_convert_equiv (
    input logic clk,
    rst,
    valid,
    narrow,
    kill,
    input logic [2:0] rm,
    input logic [63:0] src
);
  import bf16_spec::*;
  logic past_valid = 0;
  logic [6:0] live;
  logic [3:0] scalar_live;
  answer_t pipeline[7], expected, boxed;
  logic [68:0] scalar_expected;
  logic [31:0] result, fast_result, operand;
  logic [63:0] scalar_result;
  logic [4:0] flags, fast_flags;
  riscv_pkg::fp_flags_t scalar_flags;
  logic done, fast_done, idle, scalar_done;

  bf16_convert dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_narrow(narrow),
      .i_rm(rm),
      .i_data(src[31:0]),
      .o_valid(done),
      .o_result(result),
      .o_flags(flags)
  );
  bf16_convert #(
      .EXTRA_PIPE(0)
  ) fast_dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_narrow(narrow),
      .i_rm(rm),
      .i_data(src[31:0]),
      .o_valid(fast_done),
      .o_result(fast_result),
      .o_flags(fast_flags)
  );
  fp_engine scalar (
      .i_clk(clk),
      .i_rst_n(!rst),
      .i_start(valid),
      .i_kill(kill),
      .i_op(narrow ? riscv_pkg::FCVT_BF16_S : riscv_pkg::FCVT_S_BF16),
      .i_rm(rm),
      .i_src1(src),
      .i_src2('0),
      .i_src3('0),
      .i_fli_index('0),
      .o_idle(idle),
      .o_done(scalar_done),
      .o_result(scalar_result),
      .o_flags(scalar_flags)
  );

  // With a pipelined shim the engine excludes the FMA and divider.
  logic pipe_idle, pipe_done;
  logic [63:0] pipe_result;
  riscv_pkg::fp_flags_t pipe_flags;
  fp_engine #(
      .ENABLE_FMA_DIV(1'b0)
  ) specialized (
      .i_clk(clk),
      .i_rst_n(!rst),
      .i_start(valid),
      .i_kill(kill),
      .i_op(narrow ? riscv_pkg::FCVT_BF16_S : riscv_pkg::FCVT_S_BF16),
      .i_rm(rm),
      .i_src1(src),
      .i_src2('0),
      .i_src3('0),
      .i_fli_index('0),
      .o_idle(pipe_idle),
      .o_done(pipe_done),
      .o_result(pipe_result),
      .o_flags(pipe_flags)
  );

  always_comb begin
    if (!past_valid) assume (rst);
    assume (rm <= 4);
    operand = narrow ? ((&src[63:32]) ? src[31:0] : 32'h7fc00000) :
        ((&src[63:16]) ? src[31:0] : 32'h7fc0);
    expected = convert(src[31:0], narrow, rm);
    boxed = convert(operand, narrow, rm);
    // Exactly eight representative residues for each high half. Also
    // check the extra low-bit sticky decision at the minimum normal.
    if (narrow) assert (expected == convert({src[31:14], 13'd0, |src[13:0]}, 1, rm));
    if (!narrow && src[14:7] != 255) assert (expected == {src[15:0], 21'd0});
  end
  always_ff @(posedge clk) begin
    past_valid <= 1;
    live <= rst ? '0 : {live[5:0], valid};
    scalar_live <= rst || (kill && |scalar_live) ? '0 :
        {scalar_live[2:0], valid && !(|scalar_live)};
    if (valid && !(|scalar_live))
      scalar_expected <= narrow ? {48'hffffffffffff, boxed[20:0]} : {32'hffffffff, boxed};
    pipeline[0] <= expected;
    for (int i = 1; i < 7; i++) pipeline[i] <= pipeline[i-1];
    if (past_valid) begin
      assert (live[6] == done);
      if (done) assert ({result, flags} == pipeline[6]);
      assert (live[2] == fast_done);
      if (fast_done) assert ({fast_result, fast_flags} == pipeline[2]);
      assert (idle == !(|scalar_live) && scalar_done == scalar_live[3]);
      if (scalar_done) assert ({scalar_result, scalar_flags} == scalar_expected);
      assert (pipe_idle == idle && pipe_done == scalar_done);
      if (pipe_done) assert ({pipe_result, pipe_flags} == scalar_expected);
      cover (scalar_done && scalar_result == 64'hffffffffffff7fc0 && scalar_flags == 0);
      cover (scalar_done && scalar_result == 64'hffffffff7fc00000 && scalar_flags == 16);
      cover (done && result == 128 && flags == 3);
      cover (done && result == 128 && flags == 1);
      cover (fast_done && fast_result == 128 && fast_flags == 3);
      cover (kill && scalar_live[2] && !rst);
      cover (rst && &live);
    end
  end
endmodule
