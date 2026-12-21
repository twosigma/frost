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

// Extend a registered copy of cdc_reset_pair's source reset until the
// destination has sampled it. The pair already holds the destination
// through three source edges. If the destination clock stops after its
// local chain clears, the source could otherwise release on its own.
//
// Return the missing acknowledgement through two source flops. Clear
// both while the registered reset is low so a late return cannot start
// another reset. The pair holds its request through at least three source
// edges, enough to fill both flops after the registered copy rises.
module cdc_reset_hold (
    input  logic i_src_clk,
    input  logic i_dst_clk,
    input  logic i_src_rst,
    output logic o_hold
);
  logic seen;
  cdc_sync observe (
      .i_clk  (i_dst_clk),
      .i_rst  (1'b0),
      .i_async(i_src_rst),
      .o_sync (seen)
  );
  cdc_sync acknowledge (
      .i_clk  (i_src_clk),
      .i_rst  (!i_src_rst),
      .i_async(!seen),
      .o_sync (o_hold)
  );
endmodule : cdc_reset_hold
