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

// Both domains remain in reset until each has clocked its release chain.
// The peer-release synchronizers prevent traffic while a stopped peer has
// not clocked its synchronous state through reset. Assertion is asynchronous.
// o_a_rst_next and o_b_rst_next rise with o_a_rst and o_b_rst and fall one edge
// of their own clock earlier (see cdc_reset_sync's o_rst_next).
module cdc_reset_pair #(
    parameter int unsigned STAGES = 3
) (
    input  logic i_arst,
    input  logic i_a_clk,
    input  logic i_b_clk,
    output logic o_a_rst,
    output logic o_b_rst,
    output logic o_a_rst_next,
    output logic o_b_rst_next
);
  localparam int unsigned Stages = STAGES;
  logic a_reset, b_reset;
  cdc_reset_sync #(
      .STAGES(Stages)
  ) reset_a (
      .i_clk     (i_a_clk),
      .i_arst    (i_arst),
      .o_rst     (a_reset),
      .o_rst_next()
  );
  cdc_reset_sync #(
      .STAGES(Stages)
  ) reset_b (
      .i_clk     (i_b_clk),
      .i_arst    (i_arst),
      .o_rst     (b_reset),
      .o_rst_next()
  );
  // Each peer chain asserts asynchronously through the other clock's
  // reset flop. It cannot start shifting until that clock has run, then
  // still needs all STAGES local edges. This covers the local chain too
  // and leaves a single flop driving each reset and its early tap.
  cdc_reset_sync #(
      .STAGES(Stages)
  ) peer_b (
      .i_clk     (i_a_clk),
      .i_arst    (b_reset),
      .o_rst     (o_a_rst),
      .o_rst_next(o_a_rst_next)
  );
  cdc_reset_sync #(
      .STAGES(Stages)
  ) peer_a (
      .i_clk     (i_b_clk),
      .i_arst    (a_reset),
      .o_rst     (o_b_rst),
      .o_rst_next(o_b_rst_next)
  );
endmodule : cdc_reset_pair
