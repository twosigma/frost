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

// A board's transceiver supervisor and the 10G MAC, connected as on the board.
// The transmitted raw words return on the receive clock. The test controls the
// clocks, the receive reset-done level and the core side of the MAC, and can
// hold the MAC's RX clock-OK high to delay its view of a fall.
module nic_gty_mac_harness (
    input logic i_clk,
    input logic i_free_clk,
    input logic i_tx_clk,
    input logic i_rx_clk,
    input logic i_rst,
    input logic i_restart,
    input logic i_tx_done,
    input logic i_rx_done,
    input logic i_rx_clk_ok_late,

    input  logic        s_axis_tx_tvalid,
    output logic        s_axis_tx_tready,
    input  logic [63:0] s_axis_tx_tdata,
    input  logic [ 7:0] s_axis_tx_tkeep,
    input  logic        s_axis_tx_tlast,
    output logic        m_axis_rx_tvalid,
    input  logic        m_axis_rx_tready,
    output logic [63:0] m_axis_rx_tdata,
    output logic [ 7:0] m_axis_rx_tkeep,
    output logic        m_axis_rx_tlast,

    output logic [1:0] o_ready,
    output logic [7:0] o_link,
    output logic       o_tx_clk_ok,
    output logic       o_rx_clk_ok,
    output logic       o_rx_signal_ok
);
  localparam int unsigned RxFifoDepth = 64;
  localparam int unsigned LimitBits   = $clog2(RxFifoDepth) + 1;
  logic block_lock;
  // Short timers. The lock retry is longer than any relock in the test.
  `GTY_SUPERVISOR #(
      .MS_CYCLES(8),
      .LOCK_RETRY_MS(10_000),
      .RESET_TIMEOUT_MS(20),
      .PULSE_CYCLES(2)
  ) supervisor (
      .i_clk(i_free_clk),
      .i_rx_clk(i_rx_clk),
      .i_power_good(1'b1),
      .i_pll_lock(1'b1),
      .i_rx_pcs_done(i_rx_done),
      .i_tx_done(i_tx_done),
      .i_rx_done(i_rx_done),
      .i_tx_active(1'b1),
      .i_rx_active(1'b1),
      .i_block_lock(block_lock),
      .i_phy_reset(1'b0),
      .i_pma_loopback(1'b0),
      .o_reset_all(),
      .o_reset_rx_datapath(),
      .o_rx_pcs_reset(),
      .o_pma_loopback(),
      .o_tx_clk_ok(o_tx_clk_ok),
      .o_rx_clk_ok(o_rx_clk_ok),
      .o_cdr_lock(),
      .o_gt_reset_done(),
      .o_rx_signal_ok(o_rx_signal_ok)
  );

  logic [63:0] tx_raw, rx_raw_q;
  logic tx_raw_valid, rx_raw_valid_q = 1'b0;
  always_ff @(posedge i_rx_clk) begin
    rx_raw_q <= tx_raw;
    rx_raw_valid_q <= tx_raw_valid;
  end

  nic_mac_10g #(
      .FIFO_DEPTH(64),
      .RX_FIFO_DEPTH(RxFifoDepth),
      .MAC_CLOCKS_SHARED(1'b0),
      .RAW_LOOPBACK(0)
  ) nic_mac (
      .i_clk,
      .i_rst,
      .i_soft_rst(1'b0),
      .i_restart,
      .o_ready,
      .o_link,
      .o_raw_loopback_en(),
      .i_mac_loopback(1'b0),
      .i_station_mac('0),
      .i_pause_ctrl('0),
      .i_pause_high_water('0),
      .i_pause_low_water('0),
      .i_pause_interval('1),
      .i_rx_fifo_limit(LimitBits'(RxFifoDepth)),
      .i_rx_fifo_limit_wr(1'b0),
      .o_rx_fifo_limit_busy(),
      .i_rx_desc_starved(1'b0),
      .o_totals(),
      .s_axis_tx_tvalid,
      .s_axis_tx_tready,
      .s_axis_tx_tdata,
      .s_axis_tx_tkeep,
      .s_axis_tx_tlast,
      .s_axis_tx_tuser(1'b0),
      .i_tx_csum('0),
      .m_axis_rx_tvalid,
      .m_axis_rx_tready,
      .m_axis_rx_tdata,
      .m_axis_rx_tkeep,
      .m_axis_rx_tlast,
      .i_tx_clk,
      .i_rx_clk,
      .i_tx_clk_ok(o_tx_clk_ok),
      .i_rx_clk_ok(o_rx_clk_ok || i_rx_clk_ok_late),
      .o_tx_raw_data(tx_raw),
      .o_tx_raw_valid(tx_raw_valid),
      .i_rx_raw_data(rx_raw_q),
      .i_rx_raw_valid(rx_raw_valid_q),
      .i_rx_signal_ok(o_rx_signal_ok),
      .o_rx_block_lock(block_lock)
  );
endmodule : nic_gty_mac_harness
