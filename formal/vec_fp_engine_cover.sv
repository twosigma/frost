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

// Feed the existing full-engine comparison through its external VRF fill
// and issue a new operation at each idle boundary. Keep reading v16 through
// the writes. A 65-bit mask visits two packed beats even at VLEN 128.
module vec_fp_engine_cover #(
    parameter int VLEN = 128
) (
    input logic i_clk
);
  logic rst = 1;
  logic [3:0] step = 0;
  wire issue = !rst && !model.g_integration.g_engine.loading &&
      model.g_integration.g_engine.gold.o_idle && step < 7;
  always @(posedge i_clk) begin
    rst <= 0;
    if (issue) step <= step + 1'b1;
  end
  logic [31:0] word;
  always_comb begin
    case (step)
      0: word = {6'h14, 1'b1, 5'd8, 5'd1, 3'd2, 5'd16, 7'h57};  // vmsbf.m
      1: word = {6'h19, 1'b1, 5'd8, 5'd24, 3'd2, 5'd16, 7'h57};  // vmand.mm
      2: word = {6'h2c, 1'b1, 5'd8, 5'd24, 3'd0, 5'd16, 7'h57};  // vnsrl.wv
      3: word = 32'hb28c2877;  // vghsh.vv
      4: word = {6'h0c, 1'b1, 5'd8, 5'd24, 3'd2, 5'd16, 7'h57};  // vclmul.vv
      5: word = 32'ha2812877;  // vaesem.vv
      default: word = {6'h0, 1'b1, 5'd8, 5'd24, 3'd1, 5'd16, 7'h57};  // vfadd.vv
    endcase
  end
  wire [ 1:0] sew = step < 3 ? 0 : step == 4 ? 3 : 2;
  wire [15:0] vl = step == 1 ? 65 : (step == 3 || step == 5) ? 4 : 1;
  localparam logic [VLEN-1:0] Seed = {VLEN / 32{32'h7f800001}};
  vec_fp_lane_dead_ff_equiv_formal #(
      .KIND(4),
      .VLEN(VLEN)
  ) model (
      .i_clk,
      .raw_i_rst(rst),
      .raw_i_valid(issue),
      .i_prepare('0),
      .raw_i_signed('0),
      .raw_i_neg_prod('0),
      .raw_i_neg_add('0),
      .raw_i_kind('0),
      .raw_i_rm('0),
      .lmul(step == 1 ? 3'd3 : 3'd0),
      .raw_i_op('0),
      .raw_i_aw(sew),
      .raw_i_bw('0),
      .raw_i_dw('0),
      .raw_i_a('0),
      .raw_i_b(64'd16),
      .raw_i_c('0),
      .vl,
      .start('0),
      .word,
      .rw('0),
      .wr('0),
      .next_rw('0),
      .next_wr('0),
      .next_a('0),
      .next_b('0),
      .data({{3 * VLEN{1'b0}}, Seed})
  );
endmodule
