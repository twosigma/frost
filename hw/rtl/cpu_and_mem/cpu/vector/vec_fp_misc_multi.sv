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

// Two stages. Compare effective magnitudes without including upper lane bits.
module vec_fp_misc_multi (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_fmt,
    input logic [3:0] i_op,
    input logic [63:0] i_a,
    i_b,
    output logic o_valid,
    output logic [1:0] o_fmt,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic s0_valid;
  logic [1:0] fmt;
  logic [3:0] op;
  logic [63:0] raw_a, raw_b, mag_a, mag_b, mask, sign_mask, aa, bb;
  vec_fp_format_pkg::operand_t a, b;
  logic mag_lt, mag_eq, eq, lt, unordered, invalid, pick_a;
  logic [9:0] classes;
  logic [63:0] result;
  logic nv;
  always_comb begin
    a = vec_fp_format_pkg::decode_fp(fmt, raw_a);
    b = vec_fp_format_pkg::decode_fp(fmt, raw_b);
    sign_mask = vec_fp_format_pkg::encode_fp(fmt, 1'b1, '0, '0);
    mask = sign_mask - 1'b1;
    mag_a = raw_a & mask;
    mag_b = raw_b & mask;
    aa = raw_a & (mask | sign_mask);
    bb = raw_b & (mask | sign_mask);
    unordered = a.nan || b.nan;
    invalid = a.snan || b.snan;
    mag_lt = mag_a < mag_b;
    mag_eq = mag_a == mag_b;
    eq = !unordered && mag_eq && (a.sign == b.sign || a.zero);
    lt = !unordered && !(a.zero && b.zero) &&
        (a.sign != b.sign ? a.sign : a.sign ? !mag_lt && !mag_eq : mag_lt);
    pick_a = lt || (a.zero && b.zero && a.sign);
    classes = '0;
    if (a.nan) classes[a.snan ? 8 : 9] = 1'b1;
    else if (a.infinite) classes[a.sign ? 0 : 7] = 1'b1;
    else if (a.zero) classes[a.sign ? 3 : 4] = 1'b1;
    else if (a.ef == 0) classes[a.sign ? 2 : 5] = 1'b1;
    else classes[a.sign ? 1 : 6] = 1'b1;
    nv = 1'b0;
    case (op)
      0: begin
        result = 64'(eq);
        nv = invalid;
      end
      1, 2: begin
        result = 64'(lt || (op == 2 && eq));
        nv = unordered;
      end
      3, 4: begin
        nv = invalid;
        if (a.nan && b.nan) result = vec_fp_format_pkg::canonical(fmt);
        else if (a.nan) result = bb;
        else if (b.nan) result = aa;
        else result = pick_a == (op == 3) ? aa : bb;
      end
      5: result = mag_a | (b.sign ? sign_mask : '0);
      6: result = mag_a | (b.sign ? '0 : sign_mask);
      7: result = mag_a | (a.sign ^ b.sign ? sign_mask : '0);
      default: result = 64'(classes);
    endcase
  end
  always_ff @(posedge i_clk) begin
    s0_valid <= !i_rst && i_valid;
    fmt <= i_fmt;
    op <= i_op;
    raw_a <= i_a;
    raw_b <= i_b;
    o_valid <= !i_rst && s0_valid;
    o_fmt <= fmt;
    o_result <= result;
    o_flags <= {nv, 4'b0};
  end
endmodule
