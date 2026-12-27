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

/*
 * Pipelined integer multiplier for the RISC-V M extension.
 * The shared unsigned tiled core multiplies low XLEN bits; subtract a sign
 * correction from the upper half. Accept one operation per cycle with fixed
 * latency for MUL, MULH, MULHSU, and MULHU. MULW also uses this path when
 * int_muldiv_shim's SHORT_WORD_OPS=0; otherwise it uses a 32-bit tiled core,
 * or mul_low_half below when the shim's MULW_TWO_STAGE is set.
 *
 * For a = lo_a - sa*2^XLEN and b = lo_b - sb*2^XLEN:
 *   a*b = lo_a*lo_b - 2^XLEN*(sa*lo_b + sb*lo_a) + sa*sb*2^(2*XLEN).
 * The last term vanishes modulo 2^(2*XLEN), leaving the upper-half correction.
 *
 * Pipeline:
 *   S0:         register low operands and correction terms sb*lo_a, sa*lo_b.
 *   tiled core: multiply 32x32 tiles and reduce through registered pairwise
 *               sums. Sum correction terms on entry and delay alongside it.
 *               o_product_low_early taps the registered low XLEN bits here,
 *               two cycles before S_final alongside o_low_valid.
 *   align:      delay the full product for one cycle.
 *   S_final:    register the product with the upper-half correction applied.
 *
 * Latency is 1 + dsp_tiled_stages(XLEN, XLEN, 32, 32) + 2 cycles and must match
 * riscv_pkg::MulPipeDepth, which sizes the shim's tracker.
 *
 * Caller operand extensions to XLEN+1:
 *   MUL/MULW: zero-extend both operands.
 *   MULH:     sign-extend both operands.
 *   MULHSU:   sign-extend rs1, zero-extend rs2.
 *   MULHU:    zero-extend both operands.
 */
module multiplier #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,
    input logic signed [XLEN:0] i_operand_a,  // (XLEN+1)-bit signed input
    input logic signed [XLEN:0] i_operand_b,  // (XLEN+1)-bit signed input
    input logic i_valid_input,  // Start multiplication (1 cycle pulse)
    output logic [2*XLEN-1:0] o_product_result,  // 2*XLEN product (registered)
    output logic [XLEN-1:0] o_product_low_early,  // Low XLEN product (2 cycles early)
    output logic o_valid_output,  // Result ready (MulPipeDepth cycles after input)
    output logic o_low_valid,  // Aligned to o_product_low_early
    output logic o_completing_next_cycle  // 1 cycle before o_valid_output
);

  localparam int unsigned ProdW = 2 * XLEN;
  localparam int unsigned TiledStages = riscv_pkg::dsp_tiled_stages(XLEN, XLEN, 32, 32);

  // ---------------------------------------------------------------------------
  // Stage S0: low parts and correction terms
  // ---------------------------------------------------------------------------
  logic [XLEN-1:0] a_lo_s0_reg, b_lo_s0_reg;
  logic [XLEN-1:0] corr_a_s0_reg, corr_b_s0_reg;  // sb*lo_a and sa*lo_b
  logic vld_s0_reg;

  always_ff @(posedge i_clk) begin
    if (i_rst) vld_s0_reg <= 1'b0;
    else vld_s0_reg <= i_valid_input;
  end

  always_ff @(posedge i_clk) begin
    a_lo_s0_reg   <= i_operand_a[XLEN-1:0];
    b_lo_s0_reg   <= i_operand_b[XLEN-1:0];
    corr_a_s0_reg <= i_operand_b[XLEN] ? i_operand_a[XLEN-1:0] : '0;
    corr_b_s0_reg <= i_operand_a[XLEN] ? i_operand_b[XLEN-1:0] : '0;
  end

  // ---------------------------------------------------------------------------
  // Tiled unsigned multiply core (shared with the FP datapaths)
  // ---------------------------------------------------------------------------
  logic [ProdW-1:0] uprod;
  logic uprod_valid;

  dsp_tiled_multiplier_unsigned #(
      .A_WIDTH(XLEN),
      .B_WIDTH(XLEN),
      .A_TILE_WIDTH(32),
      .B_TILE_WIDTH(32)
  ) u_tiled (
      .i_clk,
      .i_rst,
      .i_valid_input(vld_s0_reg),
      .i_operand_a(a_lo_s0_reg),
      .i_operand_b(b_lo_s0_reg),
      .o_product_result(uprod),
      .o_valid_output(uprod_valid),
      .o_completing_next_cycle()
  );

  // The correction is summed on the edge that starts the core and then rides
  // its own shift register beside it. Only its low XLEN bits reach the result.
  logic [XLEN-1:0] corr_pipe[TiledStages+1];
  always_ff @(posedge i_clk) begin
    corr_pipe[0] <= corr_a_s0_reg + corr_b_s0_reg;
    for (int s = 1; s < TiledStages + 1; s++) begin
      corr_pipe[s] <= corr_pipe[s-1];
    end
  end
  logic [XLEN-1:0] corr_at_output;
  assign corr_at_output = corr_pipe[TiledStages];

  // ---------------------------------------------------------------------------
  // Stage S_final: subtract the correction from the upper half
  // ---------------------------------------------------------------------------
  logic [ProdW-1:0] prod_final_reg;
  logic vld_final_reg;
  // Retain the six-cycle high-product contract. The four tiles need
  // one fewer reduction level than the default tiling used to size it.
  logic [ProdW-1:0] aligned_product;
  always_ff @(posedge i_clk) begin
    aligned_product <= uprod;
    if (i_rst) o_completing_next_cycle <= 1'b0;
    else o_completing_next_cycle <= uprod_valid;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) vld_final_reg <= 1'b0;
    else vld_final_reg <= o_completing_next_cycle;
  end

  always_ff @(posedge i_clk) begin
    prod_final_reg <= {aligned_product[ProdW-1:XLEN] - corr_at_output, aligned_product[XLEN-1:0]};
  end

  assign o_product_result    = prod_final_reg;
  assign o_product_low_early = uprod[XLEN-1:0];
  assign o_valid_output      = vld_final_reg;
  assign o_low_valid         = uprod_valid;

`ifndef SYNTHESIS
  // The shim sizes its tracker from riscv_pkg::MulPipeDepth, so this
  // module's real depth has to match it exactly.
  initial begin
    p_mul_pipe_depth_matches :
`ifdef FROST_SIM_ASSERTIONS
    if (!((1 + TiledStages + 2) == riscv_pkg::MulPipeDepth))
      $fatal(
          1,
          "multiplier depth %0d != riscv_pkg::MulPipeDepth %0d",
          1 + TiledStages + 2,
          riscv_pkg::MulPipeDepth
      );
`else
    assert ((1 + TiledStages + 2) == riscv_pkg::MulPipeDepth)
    else
      $fatal(
          1,
          "multiplier depth %0d != riscv_pkg::MulPipeDepth %0d",
          1 + TiledStages + 2,
          riscv_pkg::MulPipeDepth
      );
`endif
  end
`endif

endmodule : multiplier

/*
 * Register the word product in one cycle. Bits above 31 are discarded.
 * Split at bit 17 to fit the low product in one unsigned DSP multiply.
 * Only 15 bits of each cross product contribute. The high product starts
 * at bit 34. The three terms reduce to a sum and a shifted carry.
 */
module mul_low_half (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid_input,
    input logic [31:0] i_operand_a,
    input logic [31:0] i_operand_b,
    output logic [31:0] o_product_low,
    output logic o_valid_output
);
  (* use_dsp = "yes" *) logic [31:0] ll;
  (* use_dsp = "yes" *) logic [14:0] lh, hl;
  assign ll = 32'(i_operand_a[16:0] * i_operand_b[16:0]);
  assign lh = 15'(i_operand_a[14:0] * i_operand_b[31:17]);
  assign hl = 15'(i_operand_a[31:17] * i_operand_b[14:0]);

  logic [14:0] sum, carry, high;
  assign sum   = ll[31:17] ^ lh ^ hl;
  assign carry = {((ll[30:17] & lh[13:0]) | (ll[30:17] & hl[13:0]) | (lh[13:0] & hl[13:0])), 1'b0};
  // Carry bit 0 is zero. Split the other 14 bits into two groups of
  // seven. Compute both upper sums in parallel to bound the carry chain.
  // Complementing both inputs and the result adds one modulo 2^7.
  logic [7:0] low_sum;
  logic [6:0] hi_sum, hi_inc;
  assign low_sum = 8'(sum[7:1]) + 8'(carry[7:1]);
  assign hi_sum = sum[14:8] + carry[14:8];
  assign hi_inc = ~((~sum[14:8]) + (~carry[14:8]));
  assign high = {low_sum[7] ? hi_inc : hi_sum, low_sum[6:0], sum[0]};
  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid_output <= 1'b0;
    else o_valid_output <= i_valid_input;
    o_product_low <= {high, ll[16:0]};
  end
endmodule : mul_low_half
