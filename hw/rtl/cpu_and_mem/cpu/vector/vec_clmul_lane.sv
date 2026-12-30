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
  One 64-bit carry-less multiply lane of the vector unit (Zvbc vclmul and
  vclmulh, SEW 64): the 128-bit carry-less product of a and b, returned as its
  low half, or its high half when i_high is set, and whole on o_product for the
  GHASH block. Both results appear two cycles after input capture for every
  operand pair.
*/
module vec_clmul_lane (
    input  logic         i_clk,
    input  logic         i_rst,
    input  logic         i_valid,
    input  logic         i_high,
    input  logic [ 63:0] i_a,
    input  logic [ 63:0] i_b,
    output logic         o_valid,
    output logic [ 63:0] o_result,
    output logic [127:0] o_product
);

  logic s0_valid, s0_high;
  logic [63:0] s0_a, s0_b;
  always_ff @(posedge i_clk) begin
    if (i_rst) s0_valid <= 1'b0;
    else s0_valid <= i_valid;
    s0_high <= i_high;
    s0_a <= i_a;
    s0_b <= i_b;
  end

  // Two Karatsuba splits reduce the 64-bit product to nine 16-bit
  // products. At each split compute low, high and the product of the
  // half XORs. XORing all three gives the two cross terms.
  function automatic logic [31:0] multiply(input logic [15:0] a, input logic [15:0] b);
    multiply = '0;
    for (int j = 0; j < 16; j++) begin
      if (b[j]) multiply = multiply ^ (32'(a) << j);
    end
  endfunction

  logic s1_valid, s1_high;
  always_ff @(posedge i_clk) begin
    if (i_rst) s1_valid <= 1'b0;
    else s1_valid <= s0_valid;
    s1_high <= s0_high;
  end

  logic [31:0] a1[3], b1[3];
  assign a1[0] = s0_a[31:0];
  assign a1[1] = s0_a[63:32];
  assign a1[2] = a1[0] ^ a1[1];
  assign b1[0] = s0_b[31:0];
  assign b1[1] = s0_b[63:32];
  assign b1[2] = b1[0] ^ b1[1];

  logic [15:0] a2[9], b2[9];
  for (genvar g = 0; g < 3; g++) begin : g_split16
    assign a2[3*g]   = a1[g][15:0];
    assign a2[3*g+1] = a1[g][31:16];
    assign a2[3*g+2] = a2[3*g] ^ a2[3*g+1];
    assign b2[3*g]   = b1[g][15:0];
    assign b2[3*g+1] = b1[g][31:16];
    assign b2[3*g+2] = b2[3*g] ^ b2[3*g+1];
  end

  logic [31:0] part[9], s1_part[9];
  for (genvar g = 0; g < 9; g++) begin : g_part
    assign part[g] = multiply(a2[g], b2[g]);
    always_ff @(posedge i_clk) s1_part[g] <= part[g];
  end

  logic [63:0] p1[3];
  for (genvar g = 0; g < 3; g++) begin : g_join16
    logic [31:0] mid;
    assign mid   = s1_part[3*g] ^ s1_part[3*g+1] ^ s1_part[3*g+2];
    assign p1[g] = {s1_part[3*g+1], s1_part[3*g]} ^ (64'(mid) << 16);
  end

  logic [ 63:0] middle;
  logic [127:0] product;
  assign middle  = p1[0] ^ p1[1] ^ p1[2];
  assign product = {p1[1], p1[0]} ^ (128'(middle) << 32);

  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= s1_valid;
    o_result  <= s1_high ? product[127:64] : product[63:0];
    o_product <= product;
  end

endmodule
