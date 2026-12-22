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

// Extend a registered source reset until the destination clock has sampled
// both the source and destination resets asserted together, even if the two
// clocks stop in turn. Each rising edge of i_src_rst flips a source-domain
// request toggle; the destination acknowledges that exact toggle only once
// it samples both resets asserted together. Using a toggle avoids stale
// overlap from an earlier reset and eliminates late-clear re-assertions
// during release, while never deadlocking when the source releases first.
// Power-on resets clear every flop asynchronously so four-state simulation
// never propagates X into the reset register.
module cdc_reset_hold (
    input  logic i_src_clk,
    input  logic i_dst_clk,
    input  logic i_src_rst,
    input  logic i_dst_rst,
    input  logic i_por_src,
    input  logic i_por_dst,
    output logic o_hold
);
  /* verilator lint_off PROCASSINIT */
  logic src_rst_prev_q = 1'b0;
  logic req_toggle_q = 1'b0;
  (* ASYNC_REG = "TRUE" *) logic [1:0] ack_sync_q = 2'b00;
  (* ASYNC_REG = "TRUE" *) logic [1:0] observe_q = 2'b00;
  (* ASYNC_REG = "TRUE" *) logic [1:0] req_sync_q = 2'b00;
  logic ack_toggle_q = 1'b0;
  /* verilator lint_on PROCASSINIT */

  always_ff @(posedge i_src_clk or posedge i_por_src) begin
    if (i_por_src) begin
      src_rst_prev_q <= 1'b0;
      req_toggle_q   <= 1'b0;
      ack_sync_q     <= 2'b00;
    end else begin
      src_rst_prev_q <= i_src_rst;
      if (i_src_rst && !src_rst_prev_q) req_toggle_q <= ~req_toggle_q;
      ack_sync_q <= {ack_sync_q[0], ack_toggle_q};
    end
  end

  always_ff @(posedge i_dst_clk or posedge i_por_dst) begin
    if (i_por_dst) begin
      observe_q    <= 2'b00;
      req_sync_q   <= 2'b00;
      ack_toggle_q <= 1'b0;
    end else begin
      observe_q  <= {observe_q[0], i_src_rst};
      req_sync_q <= {req_sync_q[0], req_toggle_q};
      if ((req_sync_q[1] != ack_toggle_q) && observe_q[1] && i_dst_rst) begin
        ack_toggle_q <= req_sync_q[1];
      end
    end
  end

  assign o_hold = req_toggle_q ^ ack_sync_q[1];
endmodule : cdc_reset_hold
