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

// Free clocks for safety. For reachability run a trained link, stop RX,
// inject one stray edge and resume without resetting TX.
module eth10g_stop_fault_formal #(
    parameter bit COVER_MODE = 0
) (
    (* gclk *) input logic gclk,
    input logic free_tx,
    input logic free_rx,
    input logic reset_tx,
    input logic reset_rx,
    input logic restart,
    input logic enable,
    input logic local_fault,
    input logic remote_fault,
    input logic [63:0] data,
    input logic [7:0] ctrl
);
  logic phase_q = 0;
  logic [9:0] cycle_q = 0;
  always_ff @(posedge gclk) begin
    phase_q <= !phase_q;
    if (phase_q) cycle_q <= cycle_q + 1'b1;
  end
  // Register the freely chosen levels so the global scoreboard tags
  // the same pre-edge samples as the independently clocked flops.
  logic tx = 0, rx = 0;
  wire tx_next = COVER_MODE ? phase_q : free_tx;
  wire run_rx = cycle_q < 120 || cycle_q == 275 || cycle_q >= 300;
  wire rx_next = COVER_MODE ? phase_q && run_rx : free_rx;
  logic sampled_tx = 0, sampled_rx = 0;
  wire tx_rst = !sampled_tx || (!COVER_MODE && reset_tx);
  wire rx_rst = !sampled_rx || (!COVER_MODE && reset_rx);
  always_ff @(posedge tx) sampled_tx <= 1;
  always_ff @(posedge rx) sampled_rx <= 1;
  logic live, progress, fault, remote, ready;
  wire down = !live || (!COVER_MODE && restart);
  eth10g_clock_watch watch_rx (
      .i_clk(tx),
      .i_rst(tx_rst),
      .i_observed_clk(rx),
      .o_live(live),
      .o_progress(progress)
  );
  eth10g_rx_recovery startup (
      .i_tx_clk(tx),
      .i_tx_rst(tx_rst),
      .i_rx_clk(rx),
      .i_rx_rst(rx_rst),
      .i_down(down),
      .i_progress(progress),
      .i_local_fault(!COVER_MODE && local_fault),
      .i_remote_fault(!COVER_MODE && remote_fault),
      .o_local_fault(fault),
      .o_remote_fault(remote)
  );
  localparam logic [71:0] Idle = 72'hff_0707070707070707;
  localparam logic [71:0] Response = 72'h11_0200009c0200009c;
  wire [71:0] offered = COVER_MODE ? Idle : {ctrl, data};
  wire tick = COVER_MODE || enable;
  logic [71:0] sending;
  eth10g_tx_reconcile reconcile (
      .i_clk(tx),
      .i_rst(tx_rst),
      .i_enable(tick),
      .i_local_fault(fault),
      .i_remote_fault(remote),
      .i_xgmii_data(offered[63:0]),
      .i_xgmii_ctrl(offered[71:64]),
      .o_link_ready(ready),
      .o_xgmii_data(sending[63:0]),
      .o_xgmii_ctrl(sending[71:64])
  );

  logic boundary = 0;
  always_ff @(posedge tx) begin
    if (tx_rst || fault || remote) boundary <= 0;
    else if (tick && offered == Idle) boundary <= 1;
    if (sampled_tx) begin
      if ($past(startup.hold_low)) begin
        assert (!startup.tx_request_q && startup.tx_reply);
        assert (startup.local_fault_s && !remote);
      end
      if ($past(!tx_rst && watch_rx.age_q == 127 && !watch_rx.matched))
        assert (!live && watch_rx.age_q == 128);
      if ($past(!tx_rst && !watch_rx.matched))
        assert (watch_rx.challenge_q == $past(watch_rx.challenge_q));
      if ($past(!tx_rst && watch_rx.matched))
        assert (watch_rx.challenge_q != $past(watch_rx.challenge_q));
    end
  end
  // TX synchronizes the two registered fault bits separately. Only one may
  // change per RX edge, and both clear only after a healthy RX sample. The
  // link never reports both faults at once, but the inputs here are free.
  wire local_q = startup.rx_local_fault_q;
  wire remote_q = startup.rx_remote_fault_q;
  always_ff @(posedge rx) begin
    if (sampled_rx) begin
      if ($past(rx_rst)) assert (local_q && (!remote_q || !$past(local_q)));
      if (!$past(!rx_rst && local_fault && remote_fault))
        assert (local_q == $past(local_q) || remote_q == $past(remote_q));
      if (!local_q && !remote_q) assert (!$past(rx_rst || local_fault || remote_fault));
    end
  end
  // Tag actual RX observations in this epoch. A reset-filled return or
  // an old high in the startup pipe supplies neither observation.
  wire rx_edge = rx_next && !rx;
  wire tx_edge = tx_next && !tx;
  logic low_seen = 0, high_seen = 0, trained = 0, expired = 0;
  logic [7:0] silence = 0;
  // A live receiver cannot time out if it services the held challenge
  // twice and allows two return samples before the deadline. Separately
  // tag six actual RX edges after the most recent TX restart. This exceeds
  // two request stages, one late capture and a local application edge.
  logic [1:0] observations = 0, returns = 0;
  logic [2:0] fresh = 0;
  always_ff @(posedge gclk) begin
    if (tx_edge && (tx_rst || watch_rx.matched)) begin
      observations <= 0;
      returns <= 0;
    end else begin
      if (rx_edge && observations < 2) observations <= observations + 1'b1;
      if (tx_edge && observations == 2 && returns < 2) returns <= returns + 1'b1;
    end
    if (tx_edge && (tx_rst || down)) fresh <= 0;
    else if (rx_edge && fresh < 6) fresh <= fresh + 1'b1;
  end
  always_ff @(posedge gclk) begin
    rx <= rx_next;
    tx <= tx_next;
    if (tx_edge && (tx_rst || down)) begin
      low_seen  <= 0;
      high_seen <= 0;
    end else if (rx_edge) begin
      // Count a real RX edge under a held low request even while RX
      // reset clocks a zero into its sampler. High requires reset release.
      if (!startup.tx_request_q) low_seen <= 1;
      else if (low_seen && !rx_rst) high_seen <= 1;
    end
    if (rx_edge || !sampled_tx || tx_rst) silence <= 0;
    else if (tx_edge && silence < 135) silence <= silence + 1'b1;
    if (ready) trained <= 1;
    if (trained && silence == 135 && fault) expired <= 1;
  end
  always_comb begin
    if (sampled_tx) begin
      if (down || tx_rst || startup.local_fault_s || !startup.tx_reply || !startup.tx_request_q)
        assert (fault && !ready);
      if (fault) assert (sending == Response);
      if (!fault && remote) assert (sending == Idle && !ready);
      if (ready) assert (boundary && low_seen && high_seen && sending == offered);
      if (returns == 2) assert (watch_rx.matched);
      if (!startup.hold_low) assert (fresh == 6);
      // After the two echo stages and a final possible match, no
      // alternating response is possible with the observed clock parked.
      if (silence >= 4) assert (!watch_rx.matched);
      if (silence >= 5 && live) assert (watch_rx.age_q >= silence - 5);
      if (silence >= 134) assert (!live && fault && !ready);
    end
    cover (trained && silence == 135 && sending == Response);
    cover (expired && ready && low_seen && high_seen);
    cover (expired && cycle_q == 297 && !ready && fault);
  end
endmodule
