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

// Apply the core's Gray-coded mailbox commands in one MAC domain. Never
// derive clear from the local reset or the grant. On an interrupted exchange
// both endpoints must observe another clear and release before either opens.
module nic_pause_endpoint (
    input logic i_clk,
    input logic i_inhibit,
    input logic [1:0] i_phase,
    input logic i_grant,
    output logic [1:0] o_ack,
    output logic o_clear,
    output logic o_quiet,
    output logic o_authorized
);
  logic [1:0] phase;
  logic grant;
  cdc_sync #(
      .WIDTH(2)
  ) u_phase (
      .i_clk  (i_clk),
      .i_rst  (1'b0),
      .i_async(i_phase),
      .o_sync (phase)
  );
  cdc_sync u_grant (
      .i_clk  (i_clk),
      .i_rst  (1'b0),
      .i_async(i_grant),
      .o_sync (grant)
  );
  typedef enum logic [1:0] {
    Closed,
    Cleared,
    Dropped,
    Armed
  } state_t;
  state_t state_q;
  assign o_quiet = phase[1];
  assign o_clear = phase[0];
  assign o_authorized = state_q == Armed && phase == 2'b00 && grant && !i_inhibit;

  // An acknowledgement is registered on the same edge as the action.
  // Never report ARM (00) merely because local health dropped. Retain
  // the last application until a command can actually be honored. The
  // core discards stale samples during the restart fence.
  always_ff @(posedge i_clk) begin
    if (i_inhibit) begin
      state_q <= Closed;
    end else if (phase == 2'b10) begin
      if (grant) begin
        state_q <= Closed;
      end else begin
        state_q <= (state_q == Cleared || state_q == Dropped) ? Dropped : Closed;
        o_ack   <= 2'b10;
      end
    end else if (phase == 2'b11 && !grant) begin
      state_q <= Cleared;
      o_ack   <= 2'b11;
    end else if (phase == 2'b00 && ((state_q == Dropped && !grant) || state_q == Armed)) begin
      state_q <= Armed;
      o_ack   <= 2'b00;
    end else begin
      state_q <= Closed;
    end
  end
endmodule
