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

// Raw BF16 <-> binary32 conversion. The scalar caller owns NaN boxing.
// Both directions accept one element per clock. The final four registers
// align the result with the direct single-precision FMA.
module bf16_convert (
    input  logic        i_clk,
    input  logic        i_rst,
    input  logic        i_valid,
    input  logic        i_narrow,
    input  logic [ 2:0] i_rm,
    input  logic [31:0] i_data,
    output logic        o_valid,
    output logic [31:0] o_result,
    output logic [ 4:0] o_flags
);
  function automatic logic increment(input logic [2:0] rm, input logic sign, input logic lsb,
                                     input logic guard_bit, input logic sticky);
    case (rm)
      0: increment = guard_bit && (lsb || sticky);
      2: increment = sign && (guard_bit || sticky);
      3: increment = !sign && (guard_bit || sticky);
      4: increment = guard_bit;
      default: increment = 1'b0;
    endcase
  endfunction

  logic [ 6:0] valid_q;
  logic [31:0] x;
  logic [16:0] top_q;
  logic [ 2:0] rm_q;
  logic narrow_q, special_q, nan_q, tiny_candidate_q, carry_candidate_q;
  logic guard_q, sticky_q;
  assign x = i_narrow ? i_data : {i_data[15:0], 16'd0};
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= {valid_q[5:0], i_valid};

    // Classify before discarding any payload bits.
    top_q <= x[31:15];
    rm_q <= i_rm;
    narrow_q <= i_narrow;
    special_q <= &x[30:23];
    nan_q <= (&x[30:23]) && (|x[22:0]);
    tiny_candidate_q <= !(|x[30:23]);
    carry_candidate_q <= &x[22:15];
    guard_q <= x[14];
    sticky_q <= |x[13:0];
  end

  logic [15:0] magnitude_q, raw_q;
  logic trunc_q, exceptional_q, is_nan_q, tiny_q, discarded_q;
  always_ff @(posedge i_clk) begin
    raw_q <= top_q[16:1];
    trunc_q <= narrow_q;
    exceptional_q <= special_q;
    is_nan_q <= nan_q;
    magnitude_q <= {1'b0, top_q[15:1]} + 16'(increment(
        rm_q, top_q[16], top_q[1], top_q[0], guard_q || sticky_q
    ));
    // At the normal boundary, unrestricted precision-8 rounding uses
    // bit 14 as guard. Storage uses bit 15. Only the former decides UF.
    tiny_q <= tiny_candidate_q && !(carry_candidate_q && increment(
        rm_q, top_q[16], top_q[0], guard_q, sticky_q
    ));
    discarded_q <= top_q[0] || guard_q || sticky_q;
  end

  logic [36:0] pipe_q[5];
  always_ff @(posedge i_clk) begin
    if (is_nan_q) pipe_q[0] <= {trunc_q ? 32'h00007fc0 : 32'h7fc00000, !raw_q[6], 4'b0};
    else if (!trunc_q) pipe_q[0] <= {raw_q, 16'd0, 5'b0};
    else if (exceptional_q) pipe_q[0] <= {16'd0, raw_q, 5'b0};
    else if (magnitude_q >= 16'h7f80) pipe_q[0] <= {16'd0, raw_q[15], 15'h7f80, 5'b00101};
    else
      pipe_q[0] <= {16'd0, raw_q[15], magnitude_q[14:0], 3'd0, tiny_q && discarded_q, discarded_q};
    for (int i = 1; i < 5; i++) pipe_q[i] <= pipe_q[i-1];
  end

  assign o_valid = valid_q[6];
  assign {o_result, o_flags} = pipe_q[4];
endmodule
