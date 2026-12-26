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
 *   tiled core: multiply 27x35 tiles and reduce through registered pairwise
 *               sums. Sum correction terms on entry and delay alongside it.
 *               o_product_low_early taps the registered low XLEN bits here,
 *               one cycle ahead of S_final alongside o_completing_next_cycle.
 *   S_final:    register the product with the upper-half correction applied.
 *
 * Latency is 1 + dsp_tiled_stages(XLEN, XLEN, 27, 35) + 1 cycles and must match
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
    output logic [XLEN-1:0] o_product_low_early,  // Low XLEN product (1 cycle early)
    output logic o_valid_output,  // Result ready (MulPipeDepth cycles after input)
    output logic o_completing_next_cycle  // 1 cycle before o_valid_output
);

  localparam int unsigned ProdW = 2 * XLEN;
  localparam int unsigned TiledStages = riscv_pkg::dsp_tiled_stages(XLEN, XLEN, 27, 35);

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
      .B_WIDTH(XLEN)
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
  logic [XLEN-1:0] corr_pipe[TiledStages];
  always_ff @(posedge i_clk) begin
    corr_pipe[0] <= corr_a_s0_reg + corr_b_s0_reg;
    for (int s = 1; s < TiledStages; s++) begin
      corr_pipe[s] <= corr_pipe[s-1];
    end
  end
  logic [XLEN-1:0] corr_at_output;
  assign corr_at_output = corr_pipe[TiledStages-1];

  // ---------------------------------------------------------------------------
  // Stage S_final: subtract the correction from the upper half
  // ---------------------------------------------------------------------------
  logic [ProdW-1:0] prod_final_reg;
  logic vld_final_reg;

  always_ff @(posedge i_clk) begin
    if (i_rst) vld_final_reg <= 1'b0;
    else vld_final_reg <= uprod_valid;
  end

  always_ff @(posedge i_clk) begin
    prod_final_reg <= {uprod[ProdW-1:XLEN] - corr_at_output, uprod[XLEN-1:0]};
  end

  assign o_product_result        = prod_final_reg;
  assign o_product_low_early     = uprod[XLEN-1:0];
  assign o_valid_output          = vld_final_reg;
  assign o_completing_next_cycle = uprod_valid;

`ifndef SYNTHESIS
  // The shim sizes its tracker from riscv_pkg::MulPipeDepth, so this
  // module's real depth has to match it exactly.
  initial begin
    p_mul_pipe_depth_matches :
`ifdef FROST_SIM_ASSERTIONS
    if (!((1 + TiledStages + 1) == riscv_pkg::MulPipeDepth))
      $fatal(
          1,
          "multiplier depth %0d != riscv_pkg::MulPipeDepth %0d",
          1 + TiledStages + 1,
          riscv_pkg::MulPipeDepth
      );
`else
    assert ((1 + TiledStages + 1) == riscv_pkg::MulPipeDepth)
    else
      $fatal(
          1,
          "multiplier depth %0d != riscv_pkg::MulPipeDepth %0d",
          1 + TiledStages + 1,
          riscv_pkg::MulPipeDepth
      );
`endif
  end
`endif

endmodule : multiplier

/*
 * Low 32 bits of a 32x32 product, in two cycles, one operation per cycle.
 *
 * For a = a1*2^16 + a0 and b = b1*2^16 + b0:
 *   a*b mod 2^32 = a0*b0 + 2^16*((a0*b1 + a1*b0) mod 2^16).
 * a1*b1 starts at bit 32, so three 16x16 products are enough, and only the low
 * half of two of them. The result is the same for signed and unsigned operands.
 *
 * Pipeline:
 *   S0:      register the three products, formed from the unregistered inputs.
 *   S_final: register their sum.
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

  (* use_dsp = "yes" *) logic [31:0] low_low_s0_reg;
  (* use_dsp = "yes" *) logic [15:0] low_high_s0_reg;
  (* use_dsp = "yes" *) logic [15:0] high_low_s0_reg;
  logic vld_s0_reg;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      vld_s0_reg     <= 1'b0;
      o_valid_output <= 1'b0;
    end else begin
      vld_s0_reg     <= i_valid_input;
      o_valid_output <= vld_s0_reg;
    end
  end

  always_ff @(posedge i_clk) begin
    low_low_s0_reg <= i_operand_a[15:0] * i_operand_b[15:0];
    low_high_s0_reg <= 16'(i_operand_a[15:0] * i_operand_b[31:16]);
    high_low_s0_reg <= 16'(i_operand_a[31:16] * i_operand_b[15:0]);
    o_product_low <= {
      low_low_s0_reg[31:16] + low_high_s0_reg + high_low_s0_reg, low_low_s0_reg[15:0]
    };
  end

endmodule : mul_low_half
