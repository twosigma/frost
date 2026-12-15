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

// Standalone full-duplex MAC/PCS with a raw 64-bit PMA-facing interface.
// TX and RX clocks are independent, nominally 161.1328125 MHz. AXIS TX is
// synchronous to i_tx_clk and AXIS RX to i_rx_clk. Packet data never crosses
// clocks here. Registered RX fault levels cross to TX. A startup handshake
// qualifies them after each TX reset. All crossings use cdc_sync.
module eth10g_mac_pcs #(
    parameter int MAX_FRAME_BYTES = 9216,
    parameter int unsigned BER_WINDOW_CYCLES = 20142
) (
    input logic i_tx_clk,
    input logic i_tx_rst,
    input logic i_rx_clk,
    input logic i_rx_rst,
    // TX clock domain. Tie both low without an external PAUSE controller.
    input logic i_paused,
    input logic i_tx_pause,
    input logic [63:0] s_axis_tdata,
    input logic [7:0] s_axis_tkeep,
    input logic s_axis_tvalid,
    output logic s_axis_tready,
    input logic s_axis_tlast,
    input logic s_axis_tuser,
    // Transmit checksum offload request, see eth10g_mac_tx. Off when i_csum_en is zero.
    input logic i_csum_en,
    input logic [7:0] i_csum_start,
    input logic [7:0] i_csum_offset,
    output logic [63:0] m_axis_tdata,
    output logic [7:0] m_axis_tkeep,
    output logic m_axis_tvalid,
    input logic m_axis_tready,
    output logic m_axis_tlast,
    output logic m_axis_tuser,
    output logic [63:0] o_tx_raw_data,
    output logic o_tx_raw_valid,
    output logic o_tx_link_ready,
    // One XGMII word time, including the PCS/gearbox enable gaps, for external protocol timers.
    output logic o_tx_word_tick,
    output logic o_tx_busy,
    output logic o_tx_no_prefetch,
    input logic [63:0] i_rx_raw_data,
    input logic i_rx_raw_valid,
    input logic i_rx_signal_ok,
    // Decoded PCS words before the receive packet buffer, for MAC-control observers.
    output logic [63:0] o_rx_xgmii_data,
    output logic [7:0] o_rx_xgmii_ctrl,
    output logic o_rx_xgmii_valid,
    // Observer tag sampled at RX commit and returned with every packet beat.
    input logic [1:0] i_rx_commit_tag,
    output logic [1:0] o_rx_packet_tag,
    output logic o_rx_locked,
    output logic o_rx_high_ber,
    output logic o_rx_local_fault,
    output logic o_rx_remote_fault,
    output logic o_tx_drop,
    output logic o_rx_bad_frame,
    output logic o_rx_bad_fcs,
    output logic o_rx_overflow,
    output logic o_tx_bad_block,
    output logic o_rx_bad_block
);
  logic [63:0] mac_tx_data, rs_tx_data, rx_data;
  logic [7:0] mac_tx_ctrl, rs_tx_ctrl, rx_ctrl;
  logic tx_enable, rx_enable, mac_tx_ready;
  assign o_rx_xgmii_data  = rx_data;
  assign o_rx_xgmii_ctrl  = rx_ctrl;
  assign o_rx_xgmii_valid = rx_enable;
  logic [65:0] tx_block, rx_block;
  logic tx_block_valid, tx_block_ready, rx_block_valid, rx_slip;
  // Register RX fault levels before synchronization. TX resets to local fault.
  logic rx_local_fault_q, rx_remote_fault_q, local_fault_s, tx_local_fault, tx_remote_fault;
  always_ff @(posedge i_rx_clk) begin
    rx_local_fault_q  <= o_rx_local_fault;
    rx_remote_fault_q <= o_rx_remote_fault;
  end
  cdc_sync #(
      .WIDTH(2),
      .RESET_VALUE(2'b01)
  ) fault_sync (
      .i_clk  (i_tx_clk),
      .i_rst  (i_tx_rst),
      .i_async({rx_remote_fault_q, rx_local_fault_q}),
      .o_sync ({tx_remote_fault, local_fault_s})
  );
  // Require a low then a high from RX. Reset the return synchronizer
  // high so its reset value cannot count as the low. Neither a cold 0
  // nor a 1 left over from an earlier run can qualify a stopped RX clock.
  logic tx_request_q, rx_reply, tx_reply;
  always_ff @(posedge i_tx_clk) begin
    if (i_tx_rst) tx_request_q <= 1'b0;
    else if (!tx_reply) tx_request_q <= 1'b1;
  end
  cdc_sync startup_request (
      .i_clk  (i_rx_clk),
      .i_rst  (i_rx_rst),
      .i_async(tx_request_q),
      .o_sync (rx_reply)
  );
  // Give a fault sampled on the replying RX edge a head start into TX.
  cdc_sync #(
      .STAGES(3),
      .RESET_VALUE(1'b1)
  ) startup_reply (
      .i_clk  (i_tx_clk),
      .i_rst  (i_tx_rst),
      .i_async(rx_reply),
      .o_sync (tx_reply)
  );
  assign tx_local_fault = local_fault_s || !tx_request_q || !tx_reply;

  // Let MAC frames finish internally during a fault. The mux truncates a
  // frame on the wire, as RS fault signaling requires; it never pauses one.
  eth10g_tx_reconcile reconcile_tx (
      .i_clk(i_tx_clk),
      .i_rst(i_tx_rst),
      .i_enable(tx_enable),
      .i_local_fault(tx_local_fault),
      .i_remote_fault(tx_remote_fault),
      .i_xgmii_data(mac_tx_data),
      .i_xgmii_ctrl(mac_tx_ctrl),
      .o_xgmii_data(rs_tx_data),
      .o_xgmii_ctrl(rs_tx_ctrl),
      .o_link_ready(o_tx_link_ready)
  );
  // Backpressure ingress until the TX-domain fault response has recovered.
  // Frames accepted before a later link failure can still be lost on the wire.
  assign s_axis_tready = mac_tx_ready && o_tx_link_ready;
  assign o_tx_word_tick = tx_enable;
  // /S/ is in lane zero. A word with data there still carries frame
  // bytes, even if /T/ occupies a later lane. /T/ in lane zero is idle time.
  assign o_tx_busy = !rs_tx_ctrl[0] || rs_tx_data[7:0] == 8'hfb;
  eth10g_mac_tx #(
      .MAX_FRAME_BYTES(MAX_FRAME_BYTES)
  ) mac_tx (
      .i_clk(i_tx_clk),
      .i_rst(i_tx_rst),
      .i_enable(tx_enable),
      .i_paused(i_paused),
      .i_tx_pause(i_tx_pause),
      .o_tx_no_prefetch(o_tx_no_prefetch),
      .s_axis_tdata(s_axis_tdata),
      .s_axis_tkeep(s_axis_tkeep),
      .s_axis_tvalid(s_axis_tvalid && o_tx_link_ready),
      .s_axis_tready(mac_tx_ready),
      .s_axis_tlast(s_axis_tlast),
      .s_axis_tuser(s_axis_tuser),
      .i_csum_en(i_csum_en),
      .i_csum_start(i_csum_start),
      .i_csum_offset(i_csum_offset),
      .o_xgmii_data(mac_tx_data),
      .o_xgmii_ctrl(mac_tx_ctrl),
      .o_drop(o_tx_drop)
  );
  eth10g_pcs_tx pcs_tx (
      .i_clk(i_tx_clk),
      .i_rst(i_tx_rst),
      .i_xgmii_data(rs_tx_data),
      .i_xgmii_ctrl(rs_tx_ctrl),
      .o_xgmii_ready(tx_enable),
      .o_block(tx_block),
      .o_block_valid(tx_block_valid),
      .i_block_ready(tx_block_ready),
      .o_bad_block(o_tx_bad_block)
  );
  eth10g_tx_gearbox tx_gearbox (
      .i_clk(i_tx_clk),
      .i_rst(i_tx_rst),
      .i_block(tx_block),
      .i_block_valid(tx_block_valid),
      .o_block_ready(tx_block_ready),
      .o_raw_data(o_tx_raw_data),
      .o_raw_valid(o_tx_raw_valid)
  );
  eth10g_rx_gearbox rx_gearbox (
      .i_clk(i_rx_clk),
      // Loss of signal restarts block alignment at run time.
      .i_rst(i_rx_rst || !i_rx_signal_ok),
      .i_raw_data(i_rx_raw_data),
      .i_raw_valid(i_rx_raw_valid),
      .i_slip(rx_slip),
      .o_block(rx_block),
      .o_block_valid(rx_block_valid)
  );
  eth10g_pcs_rx #(
      .BER_WINDOW_CYCLES(BER_WINDOW_CYCLES)
  ) pcs_rx (
      .i_clk(i_rx_clk),
      .i_rst(i_rx_rst),
      .i_signal_ok(i_rx_signal_ok),
      .i_block(rx_block),
      .i_block_valid(rx_block_valid),
      .o_slip(rx_slip),
      .o_xgmii_data(rx_data),
      .o_xgmii_ctrl(rx_ctrl),
      .o_xgmii_valid(rx_enable),
      .o_locked(o_rx_locked),
      .o_high_ber(o_rx_high_ber),
      .o_bad_block(o_rx_bad_block)
  );
  eth10g_fault_monitor fault_monitor (
      .i_clk(i_rx_clk),
      .i_rst(i_rx_rst),
      .i_enable(rx_enable),
      .i_pcs_ok(i_rx_signal_ok && o_rx_locked && !o_rx_high_ber),
      .i_xgmii_data(rx_data),
      .i_xgmii_ctrl(rx_ctrl),
      .o_local_fault(o_rx_local_fault),
      .o_remote_fault(o_rx_remote_fault)
  );
  eth10g_mac_rx #(
      .MAX_FRAME_BYTES(MAX_FRAME_BYTES)
  ) mac_rx (
      .i_clk(i_rx_clk),
      .i_rst(i_rx_rst),
      .i_enable(rx_enable),
      .i_xgmii_data(rx_data),
      .i_xgmii_ctrl(rx_ctrl),
      .i_commit_tag(i_rx_commit_tag),
      .o_packet_tag(o_rx_packet_tag),
      .m_axis_tdata(m_axis_tdata),
      .m_axis_tkeep(m_axis_tkeep),
      .m_axis_tvalid(m_axis_tvalid),
      .m_axis_tready(m_axis_tready),
      .m_axis_tlast(m_axis_tlast),
      .m_axis_tuser(m_axis_tuser),
      .o_bad_frame(o_rx_bad_frame),
      .o_bad_fcs(o_rx_bad_fcs),
      .o_overflow(o_rx_overflow)
  );
endmodule
