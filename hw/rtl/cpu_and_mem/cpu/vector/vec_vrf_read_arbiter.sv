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
  logic [2:0] grant_d;
  always_comb begin
    grant_d = '0;
    if (i_request[2]) grant_d = 3'b100;
    else if (i_request[1]) grant_d = 3'b010;
    else if (i_request[0]) grant_d = 3'b001;
    if (|(i_read & o_grant)) grant_d = o_grant;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_grant <= '0;
    else o_grant <= grant_d;
  end
endmodule
