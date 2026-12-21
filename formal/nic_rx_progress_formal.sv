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

// Independent clocks for safety. For the long trace, hold both clock-OK
// pins high, park core and RX through TX expiry, then replay configuration.
module nic_rx_progress_formal #(
    parameter bit COVER_MODE = 0
) (
    (* gclk *) input logic gclk,
    input logic core_free,
    input logic tx_free,
    input logic rx_free,
    input logic rst,
    input logic restart,
    input logic [1:0] pin_ok,
    input logic busy,
    input logic tick,
    input logic service,
    input logic rx_valid,
    input logic wire_valid,
    input logic configure,
    input logic [71:0] symbols
);
  logic phase_q = 0;
  logic [9:0] cycle_q = 0;
  always_ff @(posedge gclk) begin
    phase_q <= !phase_q;
    if (phase_q) cycle_q <= cycle_q + 1'b1;
  end
  wire parked = cycle_q >= 180 && cycle_q < 336;
  wire core = COVER_MODE ? phase_q && !parked : core_free;
  wire rx = COVER_MODE ? phase_q && !parked : rx_free;
  wire tx = COVER_MODE ? phase_q : tx_free;
  logic [3:0] init_q = 0;
  always_ff @(posedge core) init_q <= {init_q[2:0], 1'b1};
  wire reset_core = !init_q[3] || (!COVER_MODE && rst);
  wire request = COVER_MODE ? cycle_q == 5 : restart;
  wire [1:0] ok = COVER_MODE ? 2'b11 : pin_ok;
  wire write_cfg = COVER_MODE ? cycle_q == 112 || cycle_q == 408 : configure;
  // Multicast PAUSE with a valid FCS, also used in the diagnostic harness.
  logic [71:0] frame;
  always_comb begin
    case (cycle_q)
      151, 458: frame = 72'h01_d555_5555_5555_55fb;
      152, 459: frame = 72'h00_0002_0100_00c2_8001;
      153, 460: frame = 72'h00_0100_0888_0100_0000;
      154, 461: frame = 72'h00_0000_0000_0000_0100;
      159, 466: frame = 72'h00_c1ae_e1a2_0000_0000;
      160, 467: frame = 72'hff_0707_0707_0707_07fd;
      default:  frame = 0;
    endcase
  end
  wire [71:0] raw = COVER_MODE ? frame : symbols;
  wire raw_valid = COVER_MODE ? ((cycle_q >= 151 && cycle_q <= 160) ||
                                 (cycle_q >= 458 && cycle_q <= 467)) : wire_valid;
  nic_mac_cdc #(
      .FIFO_DEPTH(16),
      .RX_FIFO_DEPTH(16),
      .MAX_FRAME_BYTES(64)
  ) dut (
      .i_clk(core),
      .i_rst(reset_core),
      .i_soft_rst(request),
      .i_restart(request),
      .i_station_mac('0),
      .i_pause_ctrl(2'b11),
      .i_pause_high_water(5'd3),
      .i_pause_low_water(5'd1),
      .i_pause_interval(16'd4),
      .i_rx_fifo_limit(5'd16),
      .i_rx_fifo_limit_wr(write_cfg),
      .i_rx_desc_starved(1'b0),
      .s_axis_tx_tvalid(1'b0),
      .s_axis_tx_tdata('0),
      .s_axis_tx_tkeep('0),
      .s_axis_tx_tlast(1'b0),
      .s_axis_tx_tuser(1'b0),
      .i_tx_csum('0),
      .m_axis_rx_tready(1'b0),
      .i_tx_clk(tx),
      .i_rx_clk(rx),
      .i_tx_clk_ok(ok[0]),
      .i_rx_clk_ok(ok[1]),
      .i_mac_tx_tready(COVER_MODE || service),
      .i_tx_tick(COVER_MODE ? !parked : tick),
      .i_tx_busy(COVER_MODE ? parked : busy),
      .i_tx_no_prefetch(1'b0),
      .i_mac_rx_tvalid(COVER_MODE ? (cycle_q >= 125 && cycle_q < 132) : rx_valid),
      .i_mac_rx_tdata('0),
      .i_mac_rx_tkeep('1),
      .i_mac_rx_tlast(1'b1),
      .i_mac_rx_tag('0),
      .i_rx_wire_data(raw[63:0]),
      .i_rx_wire_ctrl(raw[71:64]),
      .i_rx_wire_valid(raw_valid),
      .i_rx_locked(1'b1),
      .i_rx_high_ber(1'b0),
      .i_rx_local_fault(1'b0),
      .i_rx_remote_fault(1'b0),
      .i_rx_signal_ok(1'b1),
      .i_tx_link_ready(1'b1),
      .i_rx_overflow(1'b0),
      .i_rx_bad_frame(1'b0),
      .i_rx_bad_fcs(1'b0),
      .i_rx_bad_block(1'b0),
      .i_tx_drop(1'b0),
      .i_tx_bad_block(1'b0),
      .i_gmii_preamble_drop(1'b0),
      .i_gmii_rx_er_event(1'b0),
      .i_gmii_er_preamble_event(1'b0),
      .i_gmii_er_ext_event(1'b0),
      .i_gmii_short_ifg_event(1'b0),
      .i_gmii_pre_accept_event(1'b0),
      .i_pcs_event('0)
  );

  logic tx_history = 0, rx_history = 0, core_history = 0;
  wire delivered = dut.u_pause_tx.i_pause_ev;
  wire accepted = dut.u_pause_ev_mbx.i_src_valid && dut.pe_ready;
  wire [1:0] phase = dut.u_recovery.phase_q;
  wire grant = dut.u_recovery.grant_q;
  always_ff @(posedge core) begin
    core_history <= 1;
    if (core_history) begin
      if ($past(dut.u_recovery.cancel)) assert (!grant && phase == 2'b10);
      if (grant && !$past(grant)) begin
        assert ($past(phase == 0 && dut.u_recovery.fenced &&
            dut.u_recovery.rx_applied == 0 && dut.u_recovery.tx_applied == 0 &&
            dut.o_ready == 3 && !dut.u_recovery.cancel));
      end
      if (phase == 3 && $past(phase != 3))
        assert ($past(
            dut.u_recovery.fenced && dut.u_recovery.tx_applied == 2 &&
                      dut.u_recovery.rx_applied == 2 && !grant
        ));
    end
  end
  always_ff @(posedge rx) begin
    if (dut.rx_rst) rx_history <= 1;
    if (rx_history && accepted)
      assert (dut.authorized_rx && !dut.clear_rx && dut.u_recovery.u_rx.grant);
    if (rx_history && !$past(dut.authorized_rx)) assert (!dut.pend_q);
    if (rx_history && dut.eligible) assert (dut.pause_rx_ev && $past(dut.authorized_rx));
  end
  // Remember the application's clear, release and arm at the receiving
  // endpoint. A later return of grant by itself cannot restore credit.
  logic [1:0] credit = 0;
  wire [1:0] command = dut.u_recovery.u_tx.phase;
  wire inhibit = dut.u_recovery.u_tx.i_inhibit;
  wire permission = dut.u_recovery.u_tx.grant;
  always_ff @(posedge tx) begin
    if (dut.tx_rst) tx_history <= 1;
    if (inhibit) credit <= 0;
    else if (command == 3 && !permission) credit <= 1;
    else if (command == 2 && !permission && (credit == 1 || credit == 2)) credit <= 2;
    else if (command == 0 && ((credit == 2 && !permission) || credit == 3)) credit <= 3;
    else credit <= 0;
    if (tx_history) begin
      if (dut.consume) assert (credit == 3 && permission && !inhibit && command == 0);
      if (delivered) assert (dut.consume && !dut.clear_tx && dut.pause_ev_tx);
      if (!dut.permit_tx) begin
        assert (!dut.u_pause_tx.pend_pause && !delivered && !dut.u_pause_tx.i_rx_en &&
                !dut.u_pause_tx.i_tx_en && !dut.u_pause_tx.i_want_pause);
      end
      if (!$past(dut.permit_tx))
        assert (!dut.tx_paused && !dut.u_pause_tx.wait_end_q && !dut.rx_en_s &&
                !dut.tx_en_s && !dut.want_pause_s);
      if ($past(dut.t_valid && !dut.t_ready && !dut.tx_rst))
        assert (dut.t_valid && dut.t_word == $past(
            dut.t_word
        ) && dut.o_mac_tx_pause == $past(
            dut.o_mac_tx_pause
        ));
      if (dut.u_pause_tx.gen_q == 1 && $past(
              dut.u_pause_tx.gen_q == 0
          ) && !dut.u_pause_tx.kind_release_q)
        assert ($past(dut.consume && dut.txc_valid_q && dut.u_pause_tx.pend_pause));
      if ($past(!dut.u_recovery.rx_live_tx || dut.u_recovery.trip_tx_q)) assert (dut.o_rx_down_tx);
      if ($past(dut.u_recovery.trip_tx_q && !dut.tx_rst && !dut.u_recovery.receipt_tx))
        assert (dut.u_recovery.trip_tx_q);
    end
  end
  // Decompose provenance at the physical mailbox boundary. After an
  // RX clear the held request must stay zero until a new submission.
  // Once TX has sampled clear with that zero established, no valid can
  // emerge until TX has observed a new submission. Payload is unreset.
  logic empty_rx = 0, empty_tx = 0;
  always_ff @(posedge rx) begin
    if (dut.clear_rx) empty_rx <= 1;
    else if (accepted) empty_rx <= 0;
  end
  always_ff @(posedge tx) begin
    if (!empty_rx) empty_tx <= 0;
    else if (dut.clear_tx) empty_tx <= 1;
  end
  always_comb begin
    if (empty_rx) assert (!dut.u_pause_ev_mbx.request_q);
    if (empty_tx) assert (!dut.u_pause_ev_mbx.valid_q && !delivered);
    cover (tx_history && rx_history && empty_tx && !dut.clear_tx && dut.consume);
  end
  // Neither domain reset may clear just one toggle. Progress qualifies
  // the pin indications even if the board never reports clock loss.
  always_comb begin
    assert (dut.u_pause_ev_mbx.i_src_rst == dut.u_recovery.u_rx.phase[0]);
    assert (dut.u_pause_ev_mbx.i_dst_rst == command[0]);
    if (!dut.u_recovery.rx_live_core || dut.u_recovery.trip_s) assert (!dut.clk_ok[1]);
    if (!dut.u_recovery.tx_live_core) assert (!dut.clk_ok[0]);
  end
  logic sent = 0, received = 0, tripped = 0;
  always_ff @(posedge tx) begin
    if (tx_history && dut.tx_pause_ev && dut.want_pause) sent <= 1;
    if (tx_history && delivered && dut.u_pause_tx.i_rx_en) received <= 1;
    if (sent && received && dut.u_recovery.trip_tx_q) tripped <= 1;
  end
  always_comb begin
    cover (sent && received && dut.consume);
    cover (tripped && parked && cycle_q == 320 && dut.o_rx_down_tx && !dut.tx_paused);
    cover (tripped && dut.u_recovery.trip_s && !dut.clk_ok[1]);
    cover (tripped && cycle_q > 458 && dut.consume && delivered && dut.txc_valid_q);
  end
endmodule
