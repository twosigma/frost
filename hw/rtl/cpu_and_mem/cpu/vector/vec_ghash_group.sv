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
  The GHASH block of the vector unit (Zvkg) for one 128-bit element group:
  vghsh.vv computes (Y ^ X) * H and vgmul.vv computes Y * H in GF(2^128) with
  the GCM polynomial x^128 + x^7 + x^2 + x + 1, where Y is i_vd, H is i_vs2 and
  X is i_vs1. As the specification defines, each byte's bits are reversed on
  the way in and out, so bit i of a reversed operand is the coefficient of x^i.

  Three carry-less multiply lanes form the Karatsuba products of the
  128-bit operands, and one cycle folds the 256-bit product back to 128 bits.
  The result appears a fixed four cycles after the cycle that takes the input,
  for any data (Zvkt).
*/
module vec_ghash_group (
    input  logic         i_clk,
    input  logic         i_rst,
    input  logic         i_valid,
    input  logic         i_gmul,   // vgmul.vv (no X); vghsh.vv otherwise
    input  logic [127:0] i_vd,
    input  logic [127:0] i_vs2,
    input  logic [127:0] i_vs1,
    output logic         o_valid,
    output logic [127:0] o_result
);

  vec_ghash_shared u_shared (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_gmul,
      .i_vd,
      .i_vs2,
      .i_vs1,
      .i_carry(1'b0),
      .i_high(1'b0),
      .i_a('0),
      .i_b('0),
      .o_valid,
      .o_result,
      .o_carry_valid(),
      .o_carry()
  );
endmodule
