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

// Clock qualification and two-ended PAUSE mailbox recovery. Core monitors
// keep running during MAC resets. A separate TX observer can stop PAUSE and
// restart the PCS even if both RX and the core have stopped.
module nic_pause_recovery (
    input logic i_clk,
    input logic i_rst,
    input logic i_restart,
    input logic [1:0] i_pin_ok,
    input logic [1:0] i_ready,
    input logic i_tx_clk,
    input logic i_tx_rst,
    input logic i_rx_clk,
    input logic i_rx_rst,
    output logic [1:0] o_clk_ok,
    output logic o_rx_down_tx,
    output logic o_rx_progress_tx,
    output logic o_authorized_rx,
    output logic o_permit_tx,
    output logic o_drain_tx,
    output logic o_clear_rx,
    output logic o_clear_tx
);
  logic rx_live_core, tx_live_core, rx_live_tx;
  logic rx_progress, tx_progress;
  eth10g_clock_watch u_watch_rx_core (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_observed_clk(i_rx_clk),
      .o_live(rx_live_core),
      .o_progress(rx_progress)
  );
  eth10g_clock_watch u_watch_tx_core (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_observed_clk(i_tx_clk),
      .o_live(tx_live_core),
      .o_progress(tx_progress)
  );
  eth10g_clock_watch u_watch_rx_tx (
      .i_clk(i_tx_clk),
      .i_rst(i_tx_rst),
      .i_observed_clk(i_rx_clk),
      .o_live(rx_live_tx),
      .o_progress(o_rx_progress_tx)
  );

  // Keep an expiry visible to a parked core. After receipt keep the
  // endpoint inhibited until the entire four-phase exchange has returned
  // to idle. Losses inside this closed interval need no additional trip.
  logic trip_tx_q, trip_s, receipt_q, receipt_tx, previous_live_q;
  cdc_sync u_trip (
      .i_clk  (i_clk),
      .i_rst  (i_rst),
      .i_async(trip_tx_q),
      .o_sync (trip_s)
  );
  cdc_sync u_receipt (
      .i_clk  (i_tx_clk),
      .i_rst  (i_tx_rst),
      .i_async(receipt_q),
      .o_sync (receipt_tx)
  );
  always_ff @(posedge i_clk) receipt_q <= !i_rst && trip_s;
  always_ff @(posedge i_tx_clk) begin
    previous_live_q <= !i_tx_rst && rx_live_tx;
    if (i_tx_rst) trip_tx_q <= 0;
    else if (previous_live_q && !rx_live_tx) trip_tx_q <= 1;
    else if (receipt_tx && o_drain_tx && rx_live_tx) trip_tx_q <= 0;
  end
  assign o_clk_ok = {i_pin_ok[1] && rx_live_core && !trip_s, i_pin_ok[0] && tx_live_core};

  logic [1:0] phase_q, rx_ack, tx_ack, rx_applied, tx_applied;
  logic grant_q, authorized_tx;
  nic_pause_endpoint u_rx (
      .i_clk(i_rx_clk),
      .i_inhibit(i_rx_rst),
      .i_phase(phase_q),
      .i_grant(grant_q),
      .o_ack(rx_ack),
      .o_clear(o_clear_rx),
      .o_quiet(),
      .o_authorized(o_authorized_rx)
  );
  // Inhibit locally on the cancellation edge, even on a coincident
  // mailbox delivery. This level never leaves TX or resets a toggle.
  nic_pause_endpoint u_tx (
      .i_clk(i_tx_clk),
      .i_inhibit(i_tx_rst || !rx_live_tx || trip_tx_q || receipt_tx),
      .i_phase(phase_q),
      .i_grant(grant_q),
      .o_ack(tx_ack),
      .o_clear(o_clear_tx),
      .o_quiet(o_drain_tx),
      .o_authorized(authorized_tx)
  );
  always_ff @(posedge i_tx_clk) begin
    o_rx_down_tx <= !authorized_tx || !rx_live_tx || trip_tx_q;
  end
  assign o_permit_tx = authorized_tx && rx_live_tx && !trip_tx_q && !o_rx_down_tx;

  // Fence the last cancellation with actual alternating round trips on
  // BOTH legs. Twelve per side excludes stale grants and old commands even
  // if one clock stopped mid-clear. Discard the old ACK pipes, then wait for
  // both applied quiet responses. Later transitions each change one bit.
  localparam logic [3:0] Fence = 12;
  logic [3:0] rx_count_q, tx_count_q;
  wire fenced = rx_count_q == Fence && tx_count_q == Fence;
  cdc_sync #(
      .WIDTH(2)
  ) u_rx_ack (
      .i_clk  (i_clk),
      .i_rst  (!fenced),
      .i_async(rx_ack),
      .o_sync (rx_applied)
  );
  cdc_sync #(
      .WIDTH(2)
  ) u_tx_ack (
      .i_clk  (i_clk),
      .i_rst  (!fenced),
      .i_async(tx_ack),
      .o_sync (tx_applied)
  );
  // Commit must sample reset and loss directly. An extra register
  // here would grant one cycle of use on a canceled transaction.
  wire  cancel = i_rst || i_restart || !(&i_ready) || !(&o_clk_ok);
  logic clearing_done_q;
  always_ff @(posedge i_clk) begin
    if (cancel) begin
      phase_q <= 2'b10;
      grant_q <= 0;
      clearing_done_q <= 0;
      rx_count_q <= 0;
      tx_count_q <= 0;
    end else begin
      if (rx_progress && rx_count_q != Fence) rx_count_q <= rx_count_q + 1'b1;
      if (tx_progress && tx_count_q != Fence) tx_count_q <= tx_count_q + 1'b1;
      if (fenced && rx_applied == phase_q && tx_applied == phase_q) begin
        case (phase_q)
          2'b10:   phase_q <= clearing_done_q ? 2'b00 : 2'b11;
          2'b11: begin
            phase_q <= 2'b10;
            clearing_done_q <= 1;
          end
          2'b00:   grant_q <= 1;
          default: phase_q <= 2'b10;
        endcase
      end
    end
  end
endmodule
