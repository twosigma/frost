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

// Vector elements adapted to the shared seven-stage multiply-add pipeline.
// A destination-format tag follows every accepted operation. i_half selects
// FP16, whose operands carry their fields at the FP32 positions
// (vec_fp_format_pkg::half_fields); i_double selects FP64. Bits above an
// FP32 or FP16 operand are ignored. The result is a raw element,
// zero-extended. FP16 exists only with riscv_pkg::VectorZvfh.
module vec_fd_fma (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic i_double,
    input logic i_half = 1'b0,
    input logic [1:0] i_op,
    input logic i_neg_prod,
    input logic i_neg_add,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    input logic [63:0] i_b,
    input logic [63:0] i_c,
    output logic o_valid,
    output logic o_double,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  localparam int Depth = riscv_pkg::FpPipeDepth;
  riscv_pkg::instr_op_e op;
  logic [63:0] a, b, src1, src2, src3, result;
  riscv_pkg::fp_flags_t flags;
  logic [Depth-1:0] double_q, half_q;

  always_comb begin
    case (i_op)
      2'd1: op = i_double ? riscv_pkg::FMUL_D : riscv_pkg::FMUL_S;
      2'd2: begin
        if (i_neg_add) op = i_double ? riscv_pkg::FSUB_D : riscv_pkg::FSUB_S;
        else op = i_double ? riscv_pkg::FADD_D : riscv_pkg::FADD_S;
      end
      default: begin
        case ({
          i_neg_prod, i_neg_add
        })
          2'b00:   op = i_double ? riscv_pkg::FMADD_D : riscv_pkg::FMADD_S;
          2'b01:   op = i_double ? riscv_pkg::FMSUB_D : riscv_pkg::FMSUB_S;
          2'b10:   op = i_double ? riscv_pkg::FNMSUB_D : riscv_pkg::FNMSUB_S;
          2'b11:   op = i_double ? riscv_pkg::FNMADD_D : riscv_pkg::FNMADD_S;
          default: op = riscv_pkg::FMADD_S;
        endcase
      end
    endcase
  end

  // Multiply has no addend, including for signed-zero and exceptional inputs.
  // Add/subtract consumes c as the scalar core's second source and ignores b.
  assign a = i_a ^ ((i_op == 2'd1 && i_neg_prod) ?
      (i_double ? 64'h8000000000000000 : 64'h0000000080000000) : 64'd0);
  assign b = i_op == 2'd2 ? i_c : i_b;
  assign src1 = i_double ? a : {32'hffffffff, a[31:0]};
  assign src2 = i_double ? b : {32'hffffffff, b[31:0]};
  assign src3 = i_double ? i_c : {32'hffffffff, i_c[31:0]};
  always_ff @(posedge i_clk) begin
    double_q <= {double_q[Depth-2:0], i_double};
    half_q   <= {half_q[Depth-2:0], i_half};
  end

  fp_fma_pipe #(
      .BOXED_SOURCES(1'b1),
      .ENABLE_FP16  (riscv_pkg::VectorZvfh)
  ) u_pipe (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_valid(i_valid),
      .i_op(op),
      .i_rm(i_rm),
      .i_src1(src1),
      .i_src2(src2),
      .i_src3(src3),
      .i_half(i_half),
      .o_valid(o_valid),
      .o_result(result),
      .o_flags(flags)
  );
  assign o_double = double_q[Depth-1];
  assign o_result = o_double ? result :
      {32'd0, half_q[Depth-1] ? 16'd0 : result[31:16], result[15:0]};
  assign o_flags = flags;
endmodule
