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

// Common raw vector formats. The fraction is left aligned on unpack,
// right aligned on pack. No scalar NaN boxing occurs at this boundary.
package vec_fp_format_pkg;
  typedef logic signed [14:0] exp_t;
  typedef struct packed {
    logic sign, nan, snan, infinite, zero;
    logic [10:0] ef;
    logic [52:0] sig;
  } operand_t;

  function automatic exp_t bias(input logic [1:0] fmt);
    bias = fmt == 1 ? 15'sd15 : fmt == 2 ? 15'sd127 : 15'sd1023;
  endfunction

  function automatic logic [5:0] precision_bits(input logic [1:0] fmt);
    precision_bits = fmt == 1 ? 6'd11 : fmt == 2 ? 6'd24 : 6'd53;
  endfunction

  function automatic operand_t decode_fp(input logic [1:0] fmt, input logic [63:0] bits);
    operand_t a;
    logic special;
    case (fmt)
      1: begin
        a.sign = bits[15];
        a.ef = 11'(bits[14:10]);
        a.sig = {|bits[14:10], bits[9:0], 42'b0};
        special = &bits[14:10];
      end
      2: begin
        a.sign = bits[31];
        a.ef = 11'(bits[30:23]);
        a.sig = {|bits[30:23], bits[22:0], 29'b0};
        special = &bits[30:23];
      end
      default: begin
        a.sign = bits[63];
        a.ef = bits[62:52];
        a.sig = {|bits[62:52], bits[51:0]};
        special = &bits[62:52];
      end
    endcase
    a.zero = a.sig == 0;
    a.nan = special && |a.sig[51:0];
    a.infinite = special && !a.nan;
    a.snan = a.nan && !a.sig[51];
    decode_fp = a;
  endfunction

  function automatic exp_t exponent(input operand_t a, input logic [1:0] fmt);
    exponent = (a.ef == 0 ? 15'sd1 : exp_t'(a.ef)) - bias(fmt);
  endfunction

  function automatic logic [63:0] encode_fp(input logic [1:0] fmt, input logic sign,
                                            input logic [10:0] ef, input logic [51:0] frac);
    case (fmt)
      1: encode_fp = 64'({sign, ef[4:0], frac[9:0]});
      2: encode_fp = 64'({sign, ef[7:0], frac[22:0]});
      default: encode_fp = {sign, ef, frac};
    endcase
  endfunction

  // An FP16 element with its fields at the FP32 positions, the exponent
  // zero-extended and the fraction left aligned.
  function automatic logic [31:0] half_fields(input logic [15:0] bits);
    half_fields = {bits[15], 3'b0, bits[14:0], 13'b0};
  endfunction

  function automatic logic [63:0] canonical(input logic [1:0] fmt);
    canonical = fmt == 1 ? 64'h7e00 : fmt == 2 ? 64'h7fc00000 : 64'h7ff8000000000000;
  endfunction

  function automatic logic [63:0] overflow_fp(input logic [1:0] fmt, input logic sign,
                                              input logic [2:0] rm);
    if (rm == 1 || (rm == 2 && !sign) || (rm == 3 && sign))
      overflow_fp = encode_fp(fmt, sign, 11'h7fe, '1);
    else overflow_fp = encode_fp(fmt, sign, '1, '0);
  endfunction

  function automatic logic increment(input logic [2:0] rm, input logic sign, input logic lsb,
                                     input logic guard, input logic sticky);
    case (rm)
      0: increment = guard && (lsb || sticky);
      2: increment = sign && (guard || sticky);
      3: increment = !sign && (guard || sticky);
      4: increment = guard;
      default: increment = 1'b0;
    endcase
  endfunction

  // Four independent 16-bit priority encoders followed by a block selector.
  function automatic logic [19:0] lz_blocks(input logic [63:0] x);
    logic [19:0] blocks;
    for (int b = 0; b < 4; b++) begin
      blocks[5*b+:5] = 5'd16;
      for (int j = 0; j < 16; j++) if (x[16*b+j]) blocks[5*b+:5] = 5'(15 - j);
    end
    lz_blocks = blocks;
  endfunction

  function automatic logic [5:0] lz_total(input logic [19:0] blocks);
    lz_total = '0;
    for (int b = 0; b < 4; b++) if (!blocks[5*b+4]) lz_total = 6'(48 - 16 * b) + 6'(blocks[5*b+:4]);
  endfunction
endpackage
