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

// Check the real product-valid pipelines as well as the shim's tracker.
module zkt_products_formal #(
    parameter bit CL_TWO_STAGE = 1'b0
) (
    input logic i_clk
);
  localparam int unsigned Full = riscv_pkg::MulPipeDepth;
  localparam int unsigned Word = riscv_pkg::dsp_tiled_stages(32, 32, 27, 35);
  localparam int unsigned Cl   = CL_TWO_STAGE ? 2 : 1;
  (* anyseq *) logic rst, valid, high, reverse;
  (* anyseq *) logic [1:0][64:0] a, b;
  logic [1:0] low_valid, fast_valid, full_valid, word_valid, cl_valid, full_next, word_next;
  logic [Full-1:0] expected;
  logic [Full-1:0] corner;
  logic [Cl-1:0] launched_reverse, launched_high;
  logic started = 1'b0;
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    multiplier dut (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid_input(valid),
        .i_operand_a(a[c]),
        .i_operand_b(b[c]),
        .o_product_result(),
        .o_product_low_early(),
        .o_low_valid(low_valid[c]),
        .o_valid_output(full_valid[c]),
        .o_completing_next_cycle(full_next[c])
    );
    mul_low_half fast_word (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid_input(valid),
        .i_operand_a(a[c][31:0]),
        .i_operand_b(b[c][31:0]),
        .o_product_low(),
        .o_valid_output(fast_valid[c])
    );
    dsp_tiled_multiplier_unsigned #(
        .A_WIDTH(32),
        .B_WIDTH(32),
        .INPUT_REGISTER(1'b1)
    ) word_dut (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid_input(valid),
        .i_operand_a(a[c][31:0]),
        .i_operand_b(b[c][31:0]),
        .o_product_result(),
        .o_valid_output(word_valid[c]),
        .o_completing_next_cycle(word_next[c])
    );
    cl_multiplier #(
        .TWO_STAGE(CL_TWO_STAGE)
    ) cl_dut (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid_input(valid),
        .i_operand_a(a[c][63:0]),
        .i_operand_b(b[c][63:0]),
        .i_reverse(reverse),
        .i_high(high),
        .o_result(),
        .o_valid_output(cl_valid[c])
    );
  end
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (rst);
    if (rst) expected <= '0;
    else expected <= {expected[Full-2:0], valid};
    corner <= {corner[Full-2:0], a[0] == 0 && a[1] == '1 && b[0] != b[1]};
    launched_reverse <= (launched_reverse << 1) | Cl'(reverse);
    launched_high <= (launched_high << 1) | Cl'(high);
    if (started) begin
      assert (low_valid[0] == low_valid[1]);
      assert (low_valid[0] == expected[Full-3]);
      assert (fast_valid[0] == fast_valid[1]);
      assert (fast_valid[0] == expected[0]);
      assert (full_valid[0] == full_valid[1]);
      assert (word_valid[0] == word_valid[1]);
      assert (cl_valid[0] == cl_valid[1]);
      assert (full_next[0] == full_next[1]);
      assert (word_next[0] == word_next[1]);
      assert (full_valid[0] == expected[Full-1]);
      assert (word_valid[0] == expected[Word-1]);
      assert (cl_valid[0] == expected[Cl-1]);
      assert (full_next[0] == expected[Full-2]);
      assert (word_next[0] == expected[Word-2]);
      cover (&expected && corner[Full-1]);
      cover (cl_valid[0] && launched_reverse[Cl-1] && launched_high[Cl-1]);
      cover (cl_valid[0] && launched_reverse[Cl-1] && !launched_high[Cl-1]);
      cover (cl_valid[0] && !launched_reverse[Cl-1]);
    end
  end
endmodule
