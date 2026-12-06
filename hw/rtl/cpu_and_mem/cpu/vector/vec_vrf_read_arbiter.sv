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

// Port 4 owners: bit 2 is retired VMU store gather, bit 1 is head service,
// bit 0 is off-head vector-to-scalar. A read retains its owner for the next
// synchronous-data capture cycle. Requests may be presented one state early.
// VMU gather has priority at the next boundary without an outstanding read.
module vec_vrf_read_arbiter (
    input logic i_clk,
    input logic i_rst,
    input logic [2:0] i_request,
    input logic [2:0] i_read,
    output logic [2:0] o_grant
);
  logic [2:0] priority_d, priority_q, retained_q;
  // Request priority and the retained owner are sampled independently.
  // The late read decision writes one data bit; it never clears an owner
  // register. The output selects the same owner on the same edge as before.
  (* extract_reset = "no", extract_enable = "no" *) logic retain_q;
  always_comb begin
    priority_d = '0;
    if (i_request[2]) priority_d = 3'b100;
    else if (i_request[1]) priority_d = 3'b010;
    else if (i_request[0]) priority_d = 3'b001;
  end
  always_ff @(posedge i_clk) begin
    retained_q <= o_grant;
    priority_q <= i_rst ? 3'b000 : priority_d;
    retain_q   <= !i_rst && (|(i_read & o_grant));
  end
  assign o_grant = retain_q ? retained_q : priority_q;
endmodule
