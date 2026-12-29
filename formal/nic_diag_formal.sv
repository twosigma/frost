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

module nic_diag_formal #(
    parameter bit COVER_MODE = 1'b0
) (
    (* gclk *) input logic gclk,

    input logic              i_free_clk,
    input logic              i_free_rx_clk,
    input logic              i_free_tx_clk,
    input logic              i_free_rst,
    input logic              i_free_soft_rst,
    input logic              i_free_restart,
    input logic              i_free_use_live_totals,
    input logic [ 1:0]       i_pause_ctrl,
    input logic [ 4:0]       i_free_pause_high_water,
    input logic [ 4:0]       i_free_pause_low_water,
    input logic [15:0]       i_pause_interval,
    input logic              s_axis_tx_tvalid,
    input logic [63:0]       s_axis_tx_tdata,
    input logic [ 7:0]       s_axis_tx_tkeep,
    input logic              s_axis_tx_tlast,
    input logic              s_axis_tx_tuser,
    input logic              i_mac_tx_tready,
    input logic              i_tx_tick,
    input logic              i_tx_busy,
    input logic              i_tx_no_prefetch,
    input logic              i_mac_rx_tvalid,
    input logic [63:0]       i_mac_rx_tdata,
    input logic [ 7:0]       i_mac_rx_tkeep,
    input logic              i_mac_rx_tlast,
    input logic [ 1:0]       i_mac_rx_tag,
    input logic [63:0]       i_free_rx_wire_data,
    input logic [ 7:0]       i_free_rx_wire_ctrl,
    input logic              i_free_rx_wire_valid,
    input logic [ 5:0]       i_free_common_events,
    input logic [ 5:0]       i_free_gmii_events,
    input logic [ 4:0]       i_free_pcs_events,
    input logic              i_free_desc_starved,
    input logic [20:0][63:0] i_mac_totals,
    input logic [11:0]       i_free_offset,
    input logic [32:0]       i_free_phy_sample
);
  // The safety proof uses the free inputs. For the diagnostic covers,
  // drive all clocks in phase through restart, then send a complete
  // multicast PAUSE frame (one quantum, including its FCS) after release.
  logic phase_q = 1'b0;
  logic [7:0] cycle_q = '0;
  always_ff @(posedge gclk) begin
    phase_q <= !phase_q;
    if (phase_q) cycle_q <= cycle_q + 1'b1;
  end
  // Give reachability a concrete stimulus. Toggle two PHY samples, read
  // both PHY slots and inject a descriptor-starved overflow after READY.
  // Safety keeps every input free.
  wire i_use_live_totals = COVER_MODE ? 1'b1 : i_free_use_live_totals;
  wire [5:0] i_common_events = COVER_MODE ? 6'(cycle_q == 62) : i_free_common_events;
  wire [5:0] i_gmii_events = COVER_MODE ? '0 : i_free_gmii_events;
  wire [4:0] i_pcs_events = COVER_MODE ? '0 : i_free_pcs_events;
  wire i_desc_starved = COVER_MODE ? 1'b1 : i_free_desc_starved;
  wire [32:0] sample = {cycle_q >= 10 && cycle_q < 18, 32'h12345678};
  wire [11:0] slot = cycle_q == 11 ? 12'h190 : cycle_q == 24 ? 12'h198 : 12'h0d0;
  wire [32:0] i_phy_sample = COVER_MODE ? sample : i_free_phy_sample;
  wire [11:0] i_offset = COVER_MODE ? slot : i_free_offset;
  wire [4:0] i_pause_high_water = COVER_MODE ? '0 : i_free_pause_high_water;
  wire [4:0] i_pause_low_water = COVER_MODE ? '0 : i_free_pause_low_water;
  wire i_clk = COVER_MODE ? phase_q : i_free_clk;
  wire i_rx_clk = COVER_MODE ? phase_q : i_free_rx_clk;
  wire i_tx_clk = COVER_MODE ? phase_q : i_free_tx_clk;
  wire i_rst = COVER_MODE ? cycle_q < 4 : i_free_rst;
  wire i_restart = COVER_MODE ? cycle_q == 5 : i_free_restart;
  wire i_soft_rst = COVER_MODE ? cycle_q >= 5 && cycle_q < 9 : i_free_soft_rst;
  // {control, data}, starting at lane 0. The default supplies zero padding.
  logic [71:0] word;
  always_comb begin
    case (cycle_q)
      148: word = 72'h01_d555_5555_5555_55fb;
      149: word = 72'h00_0002_0100_00c2_8001;
      150: word = 72'h00_0100_0888_0100_0000;
      151: word = 72'h00_0000_0000_0000_0100;
      156: word = 72'h00_c1ae_e1a2_0000_0000;
      157: word = 72'hff_0707_0707_0707_07fd;
      default: word = '0;
    endcase
  end
  wire [63:0] i_rx_wire_data = COVER_MODE ? word[63:0] : i_free_rx_wire_data;
  wire [7:0] i_rx_wire_ctrl = COVER_MODE ? word[71:64] : i_free_rx_wire_ctrl;
  wire i_rx_wire_valid = COVER_MODE ? cycle_q >= 148 && cycle_q <= 157 : i_free_rx_wire_valid;

  logic clear;
  assign clear = i_rst || i_soft_rst;

  // The PHY receiver has two synchronizer stages, then acknowledges the observed
  // toggle and accumulates its payload on the following core edge.
  logic [3:0] reset_history_q = '0;
  logic [2:0] toggle_q;
  logic [31:0] payload_q;
  logic pending_q;
  logic [4:0][63:0] phy_ref_q;
  always_ff @(posedge i_clk) begin
    reset_history_q <= {reset_history_q[2:0], 1'b1};
    toggle_q <= {toggle_q[1:0], i_phy_sample[32]};
    if (clear) begin
      pending_q <= 1'b0;
      payload_q <= '0;
      phy_ref_q <= '0;
    end else begin
      pending_q <= toggle_q[1] != toggle_q[2];
      if (toggle_q[1] != toggle_q[2]) payload_q <= i_phy_sample[31:0];
      if (pending_q) begin
        phy_ref_q[0] <= 64'(payload_q[15:0]);
        phy_ref_q[1] <= phy_ref_q[1] + 64'(payload_q[15:0]);
        phy_ref_q[2] <= 64'(payload_q[31:16]);
        phy_ref_q[3] <= phy_ref_q[3] + 64'(payload_q[31:16]);
        phy_ref_q[4] <= phy_ref_q[4] + 64'd1;
      end
    end
  end
  always_comb begin
    // The cover driver already supplies these four reset edges.
    if (!COVER_MODE && !reset_history_q[3]) assume (i_rst);
    assert ((reset_history_q[3:1] & ~reset_history_q[2:0]) == '0);
  end

  typedef logic [20:0][63:0] totals_t;
  for (genvar mode = 0; mode < 2; mode++) begin : g_mode
    localparam bit Gmii = mode != 0;
    totals_t totals;
    logic phy_ack;
    logic [63:0] rd;
    nic_mac_cdc #(
        .FIFO_DEPTH(16),
        .RX_FIFO_DEPTH(16),
        .MAX_FRAME_BYTES(64),
        .GMII_MODE(Gmii)
    ) u_mac (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_soft_rst(i_soft_rst),
        .i_restart(i_restart),
        .i_station_mac('0),
        .i_pause_ctrl(COVER_MODE ? 2'b01 : i_pause_ctrl),
        .i_pause_high_water(i_pause_high_water),
        .i_pause_low_water(i_pause_low_water),
        .i_pause_interval(COVER_MODE ? 16'd4 : i_pause_interval),
        .i_rx_fifo_limit(5'd16),
        .i_rx_fifo_limit_wr(COVER_MODE && cycle_q == 110),
        .i_rx_desc_starved(i_desc_starved),
        .o_totals(totals),
        .s_axis_tx_tvalid(COVER_MODE ? 1'b0 : s_axis_tx_tvalid),
        .s_axis_tx_tdata(COVER_MODE ? '0 : s_axis_tx_tdata),
        .s_axis_tx_tkeep(COVER_MODE ? '0 : s_axis_tx_tkeep),
        .s_axis_tx_tlast(COVER_MODE ? '0 : s_axis_tx_tlast),
        .s_axis_tx_tuser(COVER_MODE ? '0 : s_axis_tx_tuser),
        .i_tx_csum('0),
        .m_axis_rx_tready(1'b0),
        .i_tx_clk(i_tx_clk),
        .i_rx_clk(i_rx_clk),
        .i_tx_clk_ok(1'b1),
        .i_rx_clk_ok(1'b1),
        .o_rx_down_tx(),
        .o_rx_progress_tx(),
        .i_mac_tx_tready(COVER_MODE ? 1'b1 : i_mac_tx_tready),
        .i_tx_tick(COVER_MODE ? 1'b1 : i_tx_tick),
        .i_tx_busy(COVER_MODE ? 1'b0 : i_tx_busy),
        .i_tx_no_prefetch(COVER_MODE ? 1'b0 : i_tx_no_prefetch),
        .i_mac_rx_tvalid(COVER_MODE ? 1'b0 : i_mac_rx_tvalid),
        .i_mac_rx_tdata(COVER_MODE ? '0 : i_mac_rx_tdata),
        .i_mac_rx_tkeep(COVER_MODE ? '0 : i_mac_rx_tkeep),
        .i_mac_rx_tlast(COVER_MODE ? '0 : i_mac_rx_tlast),
        .i_mac_rx_tag(COVER_MODE ? '0 : i_mac_rx_tag),
        .i_rx_wire_data(i_rx_wire_data),
        .i_rx_wire_ctrl(i_rx_wire_ctrl),
        .i_rx_wire_valid(i_rx_wire_valid),
        .i_rx_locked(1'b0),
        .i_rx_high_ber(1'b0),
        .i_rx_local_fault(1'b0),
        .i_rx_remote_fault(1'b0),
        .i_rx_signal_ok(1'b0),
        .i_tx_link_ready(1'b0),
        .i_rx_overflow(i_common_events[0]),
        .i_rx_bad_frame(i_common_events[1]),
        .i_rx_bad_fcs(i_common_events[2]),
        .i_rx_bad_block(i_common_events[3]),
        .i_tx_drop(i_common_events[4]),
        .i_tx_bad_block(i_common_events[5]),
        .i_gmii_preamble_drop(i_gmii_events[0]),
        .i_gmii_rx_er_event(i_gmii_events[1]),
        .i_gmii_er_preamble_event(i_gmii_events[2]),
        .i_gmii_er_ext_event(i_gmii_events[3]),
        .i_gmii_short_ifg_event(i_gmii_events[4]),
        .i_gmii_pre_accept_event(i_gmii_events[5]),
        .i_pcs_event(i_pcs_events)
    );
    nic_csr #(
        .RX_FIFO_DEPTH  (16),
        .ENABLE_PHY_DIAG(Gmii)
    ) u_csr (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_soft_rst(i_soft_rst),
        .i_wr_en(1'b0),
        .i_wr_offset('0),
        .i_wr_data('0),
        .i_wr_strb('0),
        .i_wr64_en(1'b0),
        .i_wr64_data('0),
        .i_rd_offset(i_offset),
        .o_rd_pair(rd),
        .i_irq_status('0),
        .i_irq_mask('0),
        .i_rx_coalesce('0),
        .i_tx_coalesce('0),
        .i_tick('0),
        .i_rx_head('0),
        .i_tx_head('0),
        .i_rx_idle(1'b0),
        .i_tx_idle(1'b0),
        .i_reset_busy(1'b0),
        .i_rx_fifo_empty(1'b0),
        .i_rx_fifo_limit_busy(1'b0),
        .i_rx_ready(1'b0),
        .i_tx_ready(1'b0),
        .i_link('0),
        .i_phy_status('0),
        .i_phy_diag(i_phy_sample),
        .o_phy_diag_ack(phy_ack),
        .i_rx_desc_err(1'b0),
        .i_rx_complete(1'b0),
        .i_rx_complete_flags('0),
        .i_rx_complete_bytes('0),
        .i_rx_filtered(1'b0),
        .i_tx_desc_err(1'b0),
        .i_tx_complete(1'b0),
        .i_tx_complete_flags('0),
        .i_tx_complete_bytes('0),
        .i_segment_err(1'b0),
        .i_mac_totals(i_use_live_totals ? totals : i_mac_totals)
    );

    // In the free-input profile check the common TX writer on real FIFO pins.
    // An accepted first beat must move both FIFOs, a continuation only data.
    if (!COVER_MODE) begin : g_tx_writer
      wire  clear_tx_write = i_rst || u_mac.core_rst_dom[0];
      logic first_q;
      wire  ready = u_mac.u_tx_fifo.o_ready && (!first_q || u_mac.u_tx_csum_fifo.o_ready);
      wire  accepted = s_axis_tx_tvalid && ready;
      always_ff @(posedge i_clk) begin
        if (clear_tx_write) first_q <= 1'b1;
        else if (accepted) first_q <= s_axis_tx_tlast || s_axis_tx_tuser;
      end
      // A core clock edge need not occur in an induction window.
      // Keep the state relation active between edges as well.
      always_comb begin
        if (reset_history_q[0]) begin
          p_tx_writer :
          assert (u_mac.u_tx_fifo.i_rst == clear_tx_write &&
                  u_mac.u_tx_csum_fifo.i_rst == clear_tx_write &&
                  u_mac.tx_wr_first_q == first_q && u_mac.s_axis_tx_tready == ready &&
                  (u_mac.u_tx_fifo.i_valid && u_mac.u_tx_fifo.o_ready) == accepted &&
                  (u_mac.u_tx_csum_fifo.i_valid && u_mac.u_tx_csum_fifo.o_ready) ==
                  (accepted && first_q));
        end
      end
    end

    // Compare the counters at their CDC boundary using the ABI slot order.
    logic [20:0] events;
    assign events = {
      i_pcs_events,
      i_common_events[0] && u_mac.u_desc_starved_sync.o_sync,
      i_gmii_events[5:2],
      u_mac.tx_paused,
      u_mac.tx_pause_ev,
      u_mac.pause_rx_ev,
      i_gmii_events[1:0],
      i_common_events
    };
    always_comb begin
      assert (u_mac.u_desc_starved_sync.i_clk == i_rx_clk);
      assert (u_mac.u_desc_starved_sync.i_async == i_desc_starved);
    end
    for (genvar e = 0; e < 21; e++) begin : g_count
      localparam bit GmiiOnly = (e >= 6 && e <= 7) || (e >= 11 && e <= 14) || e >= 16;
      localparam bit TxDomain = e == 4 || e == 5 || e == 9 || e == 10;
      localparam logic [11:0] Offset = (e <= 10) ? 12'h0d0 + 12'(8 * e) :
          12'h140 + 12'(8 * (e - 11));
      if (Gmii || !GmiiOnly) begin : g_live
        always_comb begin
          assert (u_mac.g_events[e].u_count.i_src_clk == (TxDomain ? i_tx_clk : i_rx_clk));
          assert (u_mac.g_events[e].u_count.i_src_rst == (TxDomain ? u_mac.tx_rst : u_mac.rx_rst));
          assert (u_mac.g_events[e].u_count.i_src_event == events[e]);
          assert (u_mac.g_events[e].u_count.i_dst_clk == i_clk);
          assert (u_mac.g_events[e].u_count.i_dst_rst == clear);
          assert (u_mac.g_events[e].u_count.i_dst_rebase == u_mac.core_rst_dom[TxDomain ? 0 : 1]);
          assert (totals[e] == u_mac.g_events[e].u_count.o_dst_total);
        end
      end else begin : g_disabled
        always_comb assert (totals[e] == '0);
      end
      // The decoder holds for both live MAC totals and arbitrary boundary totals.
      always_comb
        if (i_offset[11:3] == Offset[11:3])
          assert (rd == (i_use_live_totals ? totals[e] : i_mac_totals[e]));
    end

    always_comb begin : c_mac_totals_live
      cover (reset_history_q[3] && !clear && i_use_live_totals && (u_mac.o_ready == 2'b11) &&
             (totals[0] != 64'd0) && (totals[15] != 64'd0) && (i_offset == 12'h0d0) &&
             (rd == totals[0]));
    end
    // Restrict the witnesses to this frame, excluding arbitrary power-on
    // values or backend traffic before the scheduled start.
    always_comb begin : c_pause_events_live
      cover (phase_q && cycle_q >= 158 && reset_history_q[3] && !clear &&
             (u_mac.o_ready == 2'b11) &&
             (u_mac.pause_rx_ev || u_mac.tx_pause_ev || u_mac.tx_paused));
      cover (phase_q && cycle_q >= 163 && reset_history_q[3] && !clear && u_mac.consume &&
             u_mac.u_pause_tx.i_rx_en && u_mac.u_pause_tx.i_pause_ev &&
             u_mac.u_pause_tx.i_pause_interval == 1);
    end

    if (Gmii) begin : g_phy_present
      // Compare each stage once a reset edge establishes its state.
      always_comb begin
        if (reset_history_q[0]) begin
          assert (u_csr.g_phy_diag.u_diag_tog_sync.stage_q[0] == toggle_q[0]);
          assert (u_csr.g_phy_diag.phy_diag_valid_q == pending_q);
          assert (u_csr.g_phy_diag.phy_diag_sample_q == payload_q);
          assert (u_csr.phy_rxerr_last_q == phy_ref_q[0]);
          assert (u_csr.phy_rxerr_sum_q == phy_ref_q[1]);
          assert (u_csr.phy_fcs_last_q == phy_ref_q[2]);
          assert (u_csr.phy_fcs_sum_q == phy_ref_q[3]);
          assert (u_csr.phy_polls_q == phy_ref_q[4]);
        end
        if (reset_history_q[1]) assert (u_csr.g_phy_diag.diag_tog_s == toggle_q[1]);
        if (reset_history_q[2]) assert (phy_ack == toggle_q[2]);
        if (reset_history_q[3])
          cover (phy_ref_q[4] == 2 && phy_ref_q[1] != 0 && i_offset == 12'h198);
      end
    end else begin : g_phy_absent
      always_comb begin
        assert (!phy_ack);
        if (reset_history_q[3])
          cover (i_offset == 12'h190 && i_phy_sample[32] && |i_phy_sample[15:0]);
      end
    end
    for (genvar p = 0; p < 5; p++) begin : g_phy_read
      localparam logic [11:0] Offset = 12'h190 + 12'(8 * p);
      always_comb
        if ((!Gmii || reset_history_q[3]) && i_offset[11:3] == Offset[11:3])
          assert (rd == (Gmii ? phy_ref_q[p] : '0));
    end
  end
endmodule : nic_diag_formal
