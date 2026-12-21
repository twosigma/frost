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

// An interlocked challenge makes aliasing impossible even when the observed
// clock is much faster than the reference. Neither data activity nor a
// MAC-domain reset is needed for the observed side to make progress.
module eth10g_clock_watch #(
    parameter int unsigned LIMIT = 128
) (
    input  logic i_clk,
    input  logic i_rst,
    input  logic i_observed_clk,
    output logic o_live,
    output logic o_progress
);
  localparam int unsigned Bits = $clog2(LIMIT + 1);
  logic [Bits-1:0] age_q;
  logic [1:0] refill_q, matches_q;
  logic challenge_q, echo, reply;
  cdc_sync u_request (
      .i_clk  (i_observed_clk),
      .i_rst  (1'b0),
      .i_async(challenge_q),
      .o_sync (echo)
  );
  cdc_sync #(
      .RESET_VALUE(1'b1)
  ) u_echo (
      .i_clk  (i_clk),
      .i_rst  (i_rst),
      .i_async(echo),
      .o_sync (reply)
  );
  // Exclude reset fill, discard the priming comparison, then require two
  // opposite round trips. An expired request stays outstanding.
  wire matched = refill_q[1] && reply == challenge_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      challenge_q <= 0;
      age_q <= '0;
      refill_q <= '0;
      matches_q <= '0;
      o_progress <= 0;
      o_live <= 0;
    end else begin
      refill_q   <= {refill_q[0], 1'b1};
      o_progress <= matched && matches_q != 0;
      if (matched) begin
        challenge_q <= !challenge_q;
        age_q <= '0;
        if (matches_q == 2) o_live <= 1;
        else matches_q <= matches_q + 1'b1;
      end else if (age_q < Bits'(LIMIT)) begin
        age_q <= age_q + 1'b1;
        if (age_q == Bits'(LIMIT - 1)) begin
          matches_q <= 0;
          o_live <= 0;
        end
      end
    end
  end
endmodule
