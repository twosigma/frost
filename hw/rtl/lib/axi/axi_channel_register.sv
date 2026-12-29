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

// Two-entry AXI channel buffer with registered READY, VALID and payload.
module axi_channel_register #(
    parameter int unsigned WIDTH = 1
) (
    input  logic             i_clk,
    input  logic             i_rst,
    input  logic             i_valid,
    output logic             o_ready,
    input  logic [WIDTH-1:0] i_payload,
    output logic             o_valid,
    input  logic             i_ready,
    output logic [WIDTH-1:0] o_payload
);
  logic v0_q, v1_q, ready_q;
  logic [WIDTH-1:0] d0_q, d1_q;

  // Reset clears occupancy and READY. The payload holds its last value.
  wire push = i_valid && ready_q;
  wire pop = v0_q && i_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      v0_q    <= 1'b0;
      v1_q    <= 1'b0;
      ready_q <= 1'b0;
    end else begin
      case ({
        push, pop
      })
        2'b10: begin
          if (!v0_q) begin
            v0_q    <= 1'b1;
            d0_q    <= i_payload;
            ready_q <= 1'b1;
          end else begin
            v1_q    <= 1'b1;
            d1_q    <= i_payload;
            ready_q <= 1'b0;
          end
        end
        2'b01: begin
          if (v1_q) begin
            v0_q    <= 1'b1;
            d0_q    <= d1_q;
            v1_q    <= 1'b0;
            ready_q <= 1'b1;
          end else begin
            v0_q    <= 1'b0;
            ready_q <= 1'b1;
          end
        end
        2'b11: begin
          v0_q    <= 1'b1;
          d0_q    <= i_payload;
          ready_q <= 1'b1;
        end
        default: begin
          ready_q <= !v1_q;
        end
      endcase
    end
  end

  assign o_ready   = ready_q;
  assign o_valid   = v0_q;
  assign o_payload = d0_q;
endmodule : axi_channel_register
