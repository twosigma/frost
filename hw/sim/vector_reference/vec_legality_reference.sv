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

module vec_legality_reference #(
    parameter int unsigned VLEN = 256
) (
    input logic [31:0] i_insn,
    input logic [8:0] i_vtype,
    // Architectural vl, vstart, and Zvvm input formats judged at the ROB head
    input logic [15:0] i_vl,
    input logic [15:0] i_vstart,
    input logic [1:0] i_altfmt = 2'b00,
    output logic [31:0] o_vlen,
    output logic o_decode_illegal,
    output logic o_load,
    output logic o_store,
    output logic o_illegal
);
  assign o_vlen = VLEN;
  riscv_pkg::instr_op_e op;
  instr_decoder #(
      .VLEN  (VLEN),
      .VECTOR(1'b1)
  ) decoder (
      .i_instr(riscv_pkg::instr_t'(i_insn)),
      .i_cbo_inval_flush(1'b0),
      .o_instr_op(op),
      .o_illegal(o_decode_illegal)
  );
  assign o_load  = op == riscv_pkg::VLOAD;
  assign o_store = op == riscv_pkg::VSTORE;
  logic arith_illegal;
  vec_arith_legality #(
      .VLEN(VLEN)
  ) legality (
      .i_vtype  (i_vtype),
      .i_insn   (i_insn),
      .i_vl     (i_vl),
      .i_vstart (i_vstart),
      .o_illegal(arith_illegal)
  );
  always_comb begin
    o_illegal = o_decode_illegal;
    case (op)
      riscv_pkg::VARITH, riscv_pkg::VARITH_X, riscv_pkg::VARITH_F, riscv_pkg::VARITH_C,
      riscv_pkg::VTOF:
      o_illegal |= arith_illegal || riscv_pkg::vector_partial_group(
          i_insn[6:0], i_vl[1:0], i_vstart[1:0]
      );
      riscv_pkg::VARITH_M:
      o_illegal |= arith_illegal || riscv_pkg::matrix_head_illegal(
          i_insn, i_vl[2:0], i_vtype[1:0], |i_vstart, i_altfmt
      );
      riscv_pkg::VTOX: o_illegal |= i_vtype[8];
      default: o_illegal = 1'b1;
    endcase
  end
endmodule
