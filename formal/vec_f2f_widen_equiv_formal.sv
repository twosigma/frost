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

// Exact widening in one register stage against the nine-stage converter.
//
// Every register starts in an arbitrary state. The run follows the operand of
// its first cycle to the converter's result while all later inputs stay free,
// so its fixed length covers every operand of any stream, whatever surrounds
// it. The rounding mode reaches the reference only.
module vec_f2f_widen_equiv_formal (
    input logic i_clk,
    i_rst,
    i_valid,
    i_double,
    input logic [2:0] i_rm,
    input logic [31:0] i_a
);
  // Cycles since the followed operand entered both units.
  localparam int Due = 9;
  logic [3:0] age = 0;
  logic live, double_q, invalid, invalid_q;
  logic [31:0] a_q;
  logic [63:0] result, result_q;
  vec_f2f_widen dut (
      .i_clk,
      .i_double,
      .i_a,
      .o_result (result),
      .o_invalid(invalid)
  );
  logic half_valid, single_valid;
  logic [31:0] half_result;
  logic [63:0] single_result;
  logic [4:0] half_flags, single_flags;
  vec_f2f #(
      .SEXP (5),
      .SFRAC(10),
      .DEXP (8),
      .DFRAC(23)
  ) gold_half (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_rm,
      .i_a(i_a[15:0]),
      .o_valid(half_valid),
      .o_result(half_result),
      .o_flags(half_flags)
  );
  vec_f2f #(
      .SEXP (8),
      .SFRAC(23),
      .DEXP (11),
      .DFRAC(52)
  ) gold_single (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_rm,
      .i_a,
      .o_valid (single_valid),
      .o_result(single_result),
      .o_flags (single_flags)
  );
  wire snan = double_q ? (&a_q[30:23]) && !a_q[22] && (|a_q[21:0]) :
      (&a_q[14:10]) && !a_q[9] && (|a_q[8:0]);
  always @(posedge i_clk) begin
    if (age != '1) age <= age + 1'b1;
    if (age == 0) {double_q, a_q} <= {i_double, i_a};
    live <= !i_rst && (age == 0 ? i_valid : live);
    // The replacement answers after exactly one edge.
    if (age == 1) {result_q, invalid_q} <= {result, invalid};
    if (age == Due) begin
      assert (half_valid == live && single_valid == live);
      assert (invalid_q == snan);
      if (double_q)
        assert ({result_q, invalid_q, 4'b0} == {single_result, single_flags});
        else assert ({result_q, invalid_q, 4'b0} == {32'b0, half_result, half_flags});
      for (int d = 0; d < 2; d++) begin
        cover (live && double_q == d[0] && a_q[d == 1 ? 31 : 15] && invalid_q);
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'h7ff8000000000000 :
               64'h7fc00000) && !invalid_q);
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'hfff0000000000000 :
               64'hff800000));
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'h8000000000000000 :
               64'h80000000));
        // The least subnormal, the greatest, and the greatest finite value.
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'h36a0000000000000 :
               64'h33800000));
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'h380fffffc0000000 :
               64'h387fc000));
        cover (live && double_q == d[0] && result_q == (d == 1 ? 64'h47efffffe0000000 :
               64'h477fe000));
      end
    end
  end
endmodule
