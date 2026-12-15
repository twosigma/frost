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

// One AXI channel. While empty, pass the beat through in the same cycle.
// A stalled beat has already been accepted, so save it and stop the source
// until it drains. The next beat can pass through on the following cycle.
// Both flags are low on reset and arm on the first edge after release.
module axi_channel_skid #(
    parameter int unsigned WIDTH = 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    output logic o_ready,
    input logic [WIDTH-1:0] i_payload,
    output logic o_valid,
    input logic i_ready,
    output logic [WIDTH-1:0] o_payload
);
  logic full_q;
  logic [WIDTH-1:0] payload_q;

  assign o_valid   = full_q || (o_ready && i_valid);
  assign o_payload = full_q ? payload_q : i_payload;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      full_q  <= 1'b0;
      o_ready <= 1'b0;
    end else begin
      full_q  <= o_valid && !i_ready;
      o_ready <= !o_valid || i_ready;
    end
    // Sample the bus whenever the registered input slot is open. Only a
    // stalled transfer sets full_q and exposes this copy on the next cycle.
    // Downstream arbitration then drives the flags alone.
    if (o_ready) payload_q <= i_payload;
  end

`ifdef FORMAL
  // Check conservation at the two boundaries without assuming a well-behaved
  // source. Every accepted beat either bypasses or remains the sole offer.
  reg f_past_valid = 1'b0;
  always @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (f_past_valid) begin
      if ($past(i_rst)) begin
        p_reset : assert (!o_ready && !o_valid);
      end else if ($past(o_valid && !i_ready)) begin
        p_saved : assert (!o_ready && o_valid && $stable(o_payload));
      end else begin
        p_empty : assert (o_ready && o_valid == i_valid && (!i_valid || o_payload == i_payload));
      end
    end
  end
`endif
endmodule : axi_channel_skid
