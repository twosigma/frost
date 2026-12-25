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

package fp_equiv_stimulus_pkg;

  // Build an FP operand from raw bits and a class code. ref_exp is the biased
  // exponent the correlated classes stay near (the first operand's, or the
  // product's for an FMA addend). box_raw leaves a single-precision value's
  // upper half random (an improperly boxed register).
  function automatic logic [63:0] shape_fp(input logic [63:0] raw, input logic [3:0] class_sel,
                                           input logic is_double, input logic [11:0] ref_exp,
                                           input logic [51:0] ref_frac, input logic box_raw,
                                           input logic pipe);
    logic sign;
    logic [11:0] exp_w;
    logic [51:0] frac;
    logic [10:0] exp_d;
    logic [7:0] exp_s;
    logic [5:0] bit_pos;
    logic [63:0] value;
    begin
      sign = raw[63];
      exp_d = raw[62:52];
      exp_s = raw[62:55];
      frac = raw[51:0];
      bit_pos = raw[5:0];
      exp_w = is_double ? {1'b0, exp_d} : {4'b0, exp_s};

      case (class_sel)
        // Exponent near the bias.
        4'd1: exp_w = (is_double ? 12'd1023 : 12'd127) + {{7{raw[36]}}, raw[36:32]};
        // Toggle a bit that survives packing. Add/subtract and fused
        // cancellation cases below also choose the effective signs.
        4'd2: begin
          exp_w = ref_exp;
          frac  = ref_frac ^ (52'd1 << (is_double ? 0 : 29));
        end
        4'd3: exp_w = ref_exp + {{8{raw[35]}}, raw[35:32]};
        // Subnormal, random fraction.
        4'd4: begin
          exp_w = '0;
          frac[is_double ? 0 : 29] = 1'b1;
        end
        // Subnormal, single bit.
        4'd5: begin
          exp_w = '0;
          frac  = 52'd1 << (is_double ? (bit_pos % 6'd52) : (bit_pos % 6'd23 + 6'd29));
        end
        4'd6: begin
          exp_w = '0;
          frac  = '0;
        end
        4'd7: begin
          exp_w = is_double ? 12'h7FF : 12'hFF;
          frac  = '0;
        end
        // Quiet and signalling NaN.
        4'd8: begin
          exp_w = is_double ? 12'h7FF : 12'hFF;
          frac  = {1'b1, raw[50:0]};
        end
        4'd9: begin
          exp_w = is_double ? 12'h7FF : 12'hFF;
          frac[51] = 1'b0;
          frac[is_double ? 0 : 29] = 1'b1;
        end
        // Largest finite, smallest normal, exponent extremes.
        4'd10: begin
          exp_w = is_double ? 12'h7FE : 12'hFE;
          frac  = raw[33] ? '1 : frac;
        end
        4'd11: begin
          exp_w = raw[34] ? 12'd1 : 12'd2;
          frac  = raw[33] ? '0 : frac;
        end
        // Exact power of two, and ties.
        4'd12: frac = '0;
        4'd13: frac = {raw[51:30], raw[29] ? 30'h0 : 30'h3FFF_FFFF};
        4'd14: begin
          if (pipe) begin
            // Products and sums near the subnormal range.
            exp_w = is_double ? {7'b0, raw[36:32]} + 12'd480 : {6'b0, raw[37:32]};
          end else if (raw[38]) begin
            // Both sides of signed/unsigned RV32 and RV64 clipping.
            exp_w = (is_double ? 12'd1023 : 12'd127) +
                (raw[37] ? 12'd62 : 12'd30) + {10'b0, raw[36:35]};
          end else begin
            exp_w = (is_double ? 12'd1023 : 12'd127) + {6'b0, raw[37:32]} - 12'd2;
          end
        end
        default: ;  // classes 0 and 15 keep the raw bits
      endcase

      // Keep the exponent in range (correlated classes can wrap).
      if (is_double) begin
        if (exp_w[11]) exp_w = 12'd1;
        else if (exp_w > 12'h7FF) exp_w = 12'h7FE;
        value = {sign, exp_w[10:0], frac};
      end else begin
        if (exp_w[11]) exp_w = 12'd1;
        else if (exp_w > 12'hFF) exp_w = 12'hFE;
        value = {
          box_raw ? raw[31:0] ^ 32'h1234_5678 : 32'hFFFF_FFFF, sign, exp_w[7:0], frac[51:29]
        };
      end
      shape_fp = value;
    end
  endfunction

  function automatic logic is_fused(input riscv_pkg::instr_op_e op);
    return op inside {riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S,
                      riscv_pkg::FNMSUB_S, riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
                      riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D};
  endfunction

  function automatic logic cancel_class(input riscv_pkg::instr_op_e op, input logic [63:0] choice);
    if (is_fused(op)) return choice[19:16] == 2;
    return choice[15:12] == 2 &&
        op inside {riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FADD_D, riscv_pkg::FSUB_D};
  endfunction

  // Exact cancellation operand before perturbation. For fused operations
  // multiply two signed, normalized values in [1,2) in magnitude. Limiting
  // the significands to 26 or 12 bits makes the product exactly representable.
  function automatic logic [63:0] cancel_center(input riscv_pkg::instr_op_e op, input logic d,
                                                input logic [63:0] a, input logic [63:0] b);
    logic [51:0] product;
    logic [23:0] small_product;
    logic subtract, sign_bit;
    subtract = op inside {riscv_pkg::FSUB_S, riscv_pkg::FSUB_D, riscv_pkg::FMSUB_S,
                          riscv_pkg::FMSUB_D, riscv_pkg::FNMSUB_S, riscv_pkg::FNMSUB_D};
    sign_bit = (d ? a[63] : a[31]) ^ !subtract;
    if (!is_fused(op)) begin
      return d ? {sign_bit, a[62:0]} : {32'hffff_ffff, sign_bit, a[30:0]};
    end
    sign_bit ^= d ? b[63] : b[31];
    product = {1'b1, a[51:27]} * {1'b1, b[51:27]};
    small_product = {1'b1, a[22:12]} * {1'b1, b[22:12]};
    if (d) begin
      if (product[51]) return {sign_bit, 11'd1024, product[50:0], 1'b0};
      return {sign_bit, 11'd1023, product[49:0], 2'b0};
    end
    if (small_product[23]) return {32'hffff_ffff, sign_bit, 8'd128, small_product[22:0]};
    return {32'hffff_ffff, sign_bit, 8'd127, small_product[21:0], 1'b0};
  endfunction

  function automatic logic [191:0] near_cancel(input riscv_pkg::instr_op_e op, input logic d,
                                               input logic [63:0] x, input logic [63:0] y,
                                               input logic [63:0] z);
    logic [63:0] a, b, center, neighbor;
    a = d ? {x[63], 11'd1023, x[51:27], 27'b0} : {32'hffff_ffff, x[63], 8'd127, x[22:12], 12'b0};
    b = d ? {y[63], 11'd1023, y[51:27], 27'b0} : {32'hffff_ffff, y[63], 8'd127, y[22:12], 12'b0};
    center = cancel_center(op, d, a, b);
    // Increment the packed magnitude, including exponent carry or borrow.
    neighbor = z[0] ? center + 64'd1 : center - 64'd1;
    if (is_fused(op)) return {a, b, neighbor};
    return {a, neighbor, z};
  endfunction

  // Count only actual, boxed, nonzero differences on the final operands.
  function automatic logic [7:0] cancel_bin(input riscv_pkg::instr_op_e op, input logic d,
                                            input logic [63:0] a, input logic [63:0] b,
                                            input logic [63:0] c);
    logic [63:0] center, neighbor;
    center   = cancel_center(op, d, a, b);
    neighbor = is_fused(op) ? c : b;
    if (!d && (a[63:32] != '1 || b[63:32] != '1 || neighbor[63:32] != '1)) return 0;
    if (neighbor != center + 1 && neighbor != center - 1) return 0;
    return 8'd1 << {d, is_fused(op), neighbor > center};
  endfunction

  // ===========================================================================
  // Half precision
  // ===========================================================================
  // riscv_pkg names an operation of these by its single-precision member and
  // selects half precision with a separate format bit.
  function automatic logic has_half(input riscv_pkg::instr_op_e op);
    return op inside {
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FMUL_S, riscv_pkg::FDIV_S,
      riscv_pkg::FSQRT_S, riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S,
      riscv_pkg::FNMSUB_S, riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S, riscv_pkg::FLTQ_S,
      riscv_pkg::FLEQ_S, riscv_pkg::FCLASS_S, riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S,
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S, riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S,
      riscv_pkg::FCVT_S_W, riscv_pkg::FCVT_S_WU, riscv_pkg::FCVT_S_L, riscv_pkg::FCVT_S_LU
    };
  endfunction

  // Name of the operation for the reference: FADD_H, FCVT_W_H, FCVT_H_W.
  function automatic string ref_name(input riscv_pkg::instr_op_e op, input logic half);
    string name;
    name = op.name();
    if (half) begin
      if (name.substr(0, 6) == "FCVT_S_") name = {"FCVT_H_", name.substr(7, name.len() - 1)};
      else name = {name.substr(0, name.len() - 2), "H"};
    end
    return name;
  endfunction

  // Half-precision operand: raw bits, or a forced zero/subnormal, inf/NaN or
  // extreme-exponent field. box_raw leaves the upper 48 bits random (an
  // improperly boxed register).
  function automatic logic [63:0] shape_h(input logic [63:0] raw, input logic [3:0] class_sel,
                                          input logic box_raw);
    logic [15:0] h;
    begin
      h = raw[15:0];
      case (class_sel)
        4'd12:   h[14:10] = 5'd0;  // zero or subnormal
        4'd13:   h[14:10] = 5'd31;  // infinity or NaN
        4'd14:   h[14:10] = raw[20] ? 5'd30 : 5'd1;  // largest or smallest normal binade
        default: ;
      endcase
      shape_h = {box_raw ? raw[63:16] ^ 48'h1234_5678_9ABC : 48'hFFFF_FFFF_FFFF, h};
    end
  endfunction

  // Half-precision operands whose sum cancels all but the last places. The
  // second term is the first one, or the truncated product, with the opposite
  // effective sign and z[1:0] units away (0, +1, -1 or 0).
  function automatic logic [191:0] near_cancel_h(input riscv_pkg::instr_op_e op,
                                                 input logic [63:0] x, input logic [63:0] y,
                                                 input logic [63:0] z);
    logic [15:0] a, b, near;
    logic [21:0] product;
    logic subtract;
    logic [4:0] exponent;
    subtract = op inside {riscv_pkg::FSUB_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMSUB_S};
    a = x[15:0];
    b = y[15:0];
    if (is_fused(op)) begin
      // Factors in [2^-7, 2), so the product is a normal number.
      a[14:10] = 5'd8 + {2'b0, x[12:10]};
      b[14:10] = 5'd8 + {2'b0, y[12:10]};
      product = {1'b1, a[9:0]} * {1'b1, b[9:0]};
      exponent = a[14:10] + b[14:10] - 5'd15 + {4'b0, product[21]};
      near = {a[15] ^ b[15] ^ !subtract, exponent, product[21] ? product[20:11] : product[19:10]};
    end else begin
      near = {a[15] ^ !subtract, a[14:0]};
    end
    if (z[1:0] == 2'd1) near[14:0] = near[14:0] + 15'd1;
    if (z[1:0] == 2'd2) near[14:0] = near[14:0] - 15'd1;
    if (is_fused(op))
      return {48'hFFFF_FFFF_FFFF, a, 48'hFFFF_FFFF_FFFF, b, 48'hFFFF_FFFF_FFFF, near};
    return {48'hFFFF_FFFF_FFFF, a, 48'hFFFF_FFFF_FFFF, near, z};
  endfunction
endpackage
