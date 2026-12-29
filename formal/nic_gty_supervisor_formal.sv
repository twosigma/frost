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

// Both supervisors use the same pin contract. Sample RX on the free-running
// edges here. The wizard simulations exercise independent recovered clocks.
module nic_gty_supervisor_formal (
    input logic clk,
    input logic power_good,
    input logic pll_lock,
    input logic pcs_done,
    input logic tx_done,
    input logic rx_done,
    input logic tx_active,
    input logic rx_active,
    input logic block_lock,
    input logic phy_reset,
    input logic loop_req
);
  logic full, datapath, pcs, loopback, tx_ok, rx_ok, cdr, done, signal_ok;
  `GTY_SUPERVISOR #(
      .MS_CYCLES(4),
      .LOCK_RETRY_MS(1),
      .LOCK_RETRIES_PER_RX_RESET(3),
      .RESET_TIMEOUT_MS(2),
      .PULSE_CYCLES(2)
  ) dut (
      .i_clk(clk),
      .i_rx_clk(clk),
      .i_power_good(power_good),
      .i_pll_lock(pll_lock),
      .i_rx_pcs_done(pcs_done),
      .i_tx_done(tx_done),
      .i_rx_done(rx_done),
      .i_tx_active(tx_active),
      .i_rx_active(rx_active),
      .i_block_lock(block_lock),
      .i_phy_reset(phy_reset),
      .i_pma_loopback(loop_req),
      .o_reset_all(full),
      .o_reset_rx_datapath(datapath),
      .o_rx_pcs_reset(pcs),
      .o_pma_loopback(loopback),
      .o_tx_clk_ok(tx_ok),
      .o_rx_clk_ok(rx_ok),
      .o_cdr_lock(cdr),
      .o_gt_reset_done(done),
      .o_rx_signal_ok(signal_ok)
  );

  // Predict reset deadlines from external events. No state, counter or
  // synchronizer taps from the implementation participate in the checks.
  typedef struct packed {
    logic power, pll, pcs, tx, rx, tx_active, rx_active, locked, reset, loopback;
  } sample_t;
  sample_t first = '0, s = '0;
  always_ff @(posedge clk) begin
    first <= {
      power_good,
      pll_lock,
      pcs_done,
      tx_done,
      rx_done,
      tx_active,
      rx_active,
      block_lock,
      phy_reset,
      loop_req
    };
    s <= first;
  end

  typedef enum logic [1:0] {
    Idle,
    Full,
    Datapath,
    Pcs
  } request_t;
  request_t outstanding = Full, request;
  logic cold = 1;
  logic [2:0] lead = 0;
  logic [1:0] width_left = 0;
  logic [3:0] age = 0;
  logic [2:0] misses = 0;
  logic [1:0] pcs_attempts = 0;
  logic expected_loop = 0;
  logic tx_low = 0, rx_low = 0, pcs_low = 0;
  wire running = outstanding == Idle;
  wire waiting = !cold && !running && lead == 0 && width_left == 0;
  wire change = s.loopback != expected_loop;
  wire retry_due = &misses;
  wire done_levels = s.tx && s.rx && (outstanding == Pcs ?
      (s.pcs && (pcs_low || age >= 4)) : rx_low);
  wire acknowledged = s.pll && done_levels;
  wire collateral_loss = outstanding != Full && (!s.pll || !s.tx || (outstanding == Pcs && !s.rx));

  // Remember a full reset request sampled while a narrower reset is
  // already on the pins. Its last sample must still count in WAIT.
  logic pulse_loss = 0;
  always_ff @(posedge clk) begin
    pulse_loss <= width_left != 0 && outstanding != Full &&
        (pulse_loss || s.reset || collateral_loss);
  end

  // A new command reserves four drain edges. Only a datapath command
  // reserves two more for the PMA mode to settle. A pulse already on the
  // pins finishes before another command can start.
  always_comb begin
    request = Idle;
    if (running) begin
      if (s.reset || !s.pll || !s.tx || !s.rx) request = Full;
      else if (change || (retry_due && !s.locked && pcs_attempts == 2)) request = Datapath;
      else if (retry_due && !s.locked) request = Pcs;
    end else if (lead != 0 && outstanding != Full) begin
      if (s.reset || collateral_loss) request = Full;
      else if (outstanding == Pcs && change) request = Datapath;
    end else if (waiting) begin
      if (s.reset || collateral_loss || pulse_loss || (!acknowledged && age == 8)) request = Full;
      else if (acknowledged && change) request = Datapath;
    end
  end

  always_ff @(posedge clk) begin
    misses <= {misses[1:0], running && !s.locked};
    if (s.locked || cold || request == Full || request == Datapath) pcs_attempts <= 0;
    else if (request == Pcs) pcs_attempts <= pcs_attempts + 1'b1;

    if (cold) cold <= !s.power;
    else if (request != Idle) begin
      outstanding <= request;
      lead <= request == Datapath ? 6 : 4;
    end else if (lead != 0) begin
      lead <= lead - 1'b1;
      if (outstanding == Datapath && lead == 3) expected_loop <= s.loopback;
      if (lead == 1) begin
        if (outstanding == Full && !s.power) cold <= 1;
        else begin
          width_left <= 2;
          if (outstanding == Full) expected_loop <= s.loopback;
        end
      end
    end else if (width_left != 0) begin
      if (outstanding == Full) expected_loop <= s.loopback;
      if (outstanding != Full || width_left == 2 || (!s.reset && s.power))
        width_left <= width_left - 1'b1;
    end else if (waiting && acknowledged) outstanding <= Idle;

    age <= waiting ? age + 1'b1 : 0;
    // Collect fresh acknowledgements from the first pulse sample. For a
    // full reset only an RX low *after* the TX low/high handshake counts.
    if (waiting || width_left != 0) begin
      if (!s.tx) tx_low <= 1;
      if (!s.rx && (outstanding != Full || (tx_low && s.tx))) rx_low <= 1;
      if (!s.pcs) pcs_low <= 1;
    end else begin
      tx_low  <= 0;
      rx_low  <= 0;
      pcs_low <= 0;
    end
  end

  // The five most recent eligible samples must all be high. A PCS
  // command keeps both clocks eligible. RUN and RX done each take five RX
  // edges to raise the signal pin. A loss of either takes three to clear it.
  // A loss of RX done also clears RX clock-OK without an edge and restarts
  // its stretch.
  logic [4:0] tx_history = 0, rx_history = 0;
  logic [4:0] permit = 0;
  logic [6:0] raw_done = 0;
  logic expected_cdr = 0, expected_done = 0;
  always_ff @(posedge clk) begin
    tx_history <= {tx_history[3:0], s.tx_active && outstanding != Full};
    rx_history <= {rx_history[3:0], s.rx_active && (running || outstanding == Pcs)};
    permit <= {permit[3:0], running};
    raw_done <= {raw_done[5:0], rx_done};
    expected_cdr <= s.rx;
    expected_done <= s.rx && s.tx;

    p_full : assert (full == (outstanding == Full && width_left != 0));
    p_datapath : assert (datapath == (outstanding == Datapath && width_left != 0));
    p_pcs : assert (pcs == (outstanding == Pcs && width_left != 0));
    p_mode : assert (loopback == expected_loop);
    p_tx : assert (tx_ok == &tx_history);
    p_rx : assert (rx_ok == (rx_done && (&raw_done) && (&rx_history)));
    p_status : assert ({cdr, done} == {expected_cdr, expected_done});
    p_signal : assert (signal_ok == ((&permit[4:2]) && (&raw_done[4:2])));
    p_suppressed : assert (!(signal_ok && (full || datapath || pcs)));
  end

  // Witness two complete PCS pulses, escalation and a fresh first retry,
  // with no intervening lock, loopback change, reset request or fault.
  logic [1:0] consecutive = 0;
  logic prev_pcs = 0, prev_datapath = 0;
  logic escalated = 0, preempted = 0, collision = 0;
  logic phy_wait = 0, pll_wait = 0, retry_timeout = 0;
  always_ff @(posedge clk) begin
    prev_pcs <= pcs;
    prev_datapath <= datapath;
    if (s.locked || s.reset || change || !s.pll || !s.tx || full || cold) begin
      consecutive <= 0;
      escalated   <= 0;
    end else begin
      if (prev_pcs && !pcs) consecutive <= consecutive + 1'b1;
      if (prev_datapath && !datapath && consecutive == 2) escalated <= 1;
    end
    if (request == Full) begin
      preempted <= outstanding == Datapath && lead == 1 && s.reset &&
                   consecutive == 2 && !s.locked && !change;
      phy_wait <= waiting && outstanding == Pcs && s.reset;
      pll_wait <= waiting && outstanding == Datapath && !s.pll && !s.reset &&
                  s.tx && !done_levels && age < 8;
      retry_timeout <= waiting && outstanding == Datapath && !s.reset &&
                       s.tx && s.pll && !acknowledged && age == 8;
      collision <= running && retry_due && pcs_attempts == 2 && !s.pll &&
                   s.power && !s.reset && s.tx && s.rx && !change && !s.locked;
    end
    if (cold || full) begin
      preempted <= 0;
      phy_wait <= 0;
      pll_wait <= 0;
      retry_timeout <= 0;
      collision <= 0;
    end
    c_threshold : cover (escalated && pcs && !s.locked);
    c_phy_preempt : cover (preempted && full);
    c_phy_wait : cover (phy_wait && full);
    c_pll_wait : cover (pll_wait && full);
    c_retry_timeout : cover (retry_timeout && full);
    c_pll_priority : cover (collision && full && !datapath && !pcs);
    c_pcs_keeps_clocks : cover (pcs && tx_ok && rx_ok && !signal_ok);
    c_held_reset : cover (full && width_left == 1 && s.reset && s.power);
  end

  // Hold a new loopback request while the helper stalls. On completion
  // there must be one RX restart with no intervening RUN permission.
  // Also witness timeout, adoption by full reset, and fresh recovery.
  logic queued = 0, restarted = 0, timeout_pending = 0, timed_out = 0;
  logic full_seen = 0, previous_loop = 0;
  always_ff @(posedge clk) begin
    previous_loop <= s.loopback;
    if (cold || running) full_seen <= 0;
    else if (full) full_seen <= 1;
    if (!s.loopback || s.reset || !s.pll || !s.locked || cold) begin
      queued <= 0;
      restarted <= 0;
      timeout_pending <= 0;
      timed_out <= 0;
    end else begin
      if (full_seen && waiting && outstanding == Full && age >= 3 &&
          !acknowledged && change && !previous_loop)
        queued <= 1;
      if (queued && datapath && !prev_datapath) begin
        queued <= 0;
        restarted <= 1;
      end
      if (request != Idle) restarted <= 0;
      if (request == Full) begin
        timeout_pending <= queued && waiting && age == 8 && !acknowledged;
        queued <= 0;
      end
      if (full && timeout_pending) timed_out <= 1;
      if (request != Idle) timed_out <= 0;
    end
    if (queued) p_no_gap : assert (!signal_ok && !rx_ok && !full && !pcs);
    c_one_restart : cover (restarted && loopback && running && rx_ok && signal_ok);
    c_timeout_recovery : cover (timed_out && loopback && running && tx_ok && rx_ok && signal_ok);
  end

  // Check the decision directly, separately from its pipelined RX effect.
  // Only the observations here tap the DUT. The predictor above is pin-only.
  logic history = 0;
  wire  healthy = s.pll && s.tx && s.rx && !s.reset && !change;
  wire  boundary = running && retry_due && s.locked && healthy;
  wire  collision_done = waiting && done_levels && !s.pll && !s.reset && !change;
  always_ff @(posedge clk) begin
    history <= 1;
    p_permission : assert (dut.sig_permit_q == running);
    if (history && running) begin
      p_health : assert ($past(healthy));
      if (!$past(running)) begin
        p_fresh :
        assert ($past(waiting && acknowledged && (outstanding != Full || (tx_low && rx_low))));
      end
    end
    if (history && $past(boundary)) begin
      p_cancel : assert (running && !full && !datapath && !pcs);
      c_cancel_pcs : cover ($past(pcs_attempts == 0) && running);
      c_cancel_rx : cover ($past(pcs_attempts == 2) && running);
    end
    c_unlocked_timeout :
    cover (collision_done && outstanding == Full && age == 8 && request == Full);
    c_final_lock :
    cover (history && $past(
        collision_done && outstanding == Full
    ) && waiting && age == 8 && healthy && acknowledged);
    if (history && $past(collision_done && outstanding == Datapath)) begin
      c_rx_dip : cover (s.pll && outstanding == Full);
      c_rx_lost : cover (!s.pll && outstanding == Full);
    end
    if (history && $past(collision_done && outstanding == Pcs)) begin
      c_pcs_dip : cover (s.pll && outstanding == Full);
      c_pcs_lost : cover (!s.pll && outstanding == Full);
    end
  end
endmodule
