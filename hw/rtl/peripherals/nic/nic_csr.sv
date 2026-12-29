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

/*
 * nic_csr: the NIC's register file (nic_pkg for the map; the interrupt
 * block's registers live in nic_irq and are only read through here).
 *
 * Writes are byte-strobed 32-bit writes by window offset, reads return the
 * addressed 64-bit pair (counters are read whole). Configuration writes
 * are ignored while RESET is in progress; a CTRL write with RESET set
 * requests the reset and nothing else of that write applies.
 *
 * An enable is accepted only while the direction is READY and its ring is
 * valid (BASE 32-byte aligned, SIZE in range, the ring inside the
 * aperture); a refused enable sets *_CONFIG_ERR and raises DESC_ERR. A
 * direction that loses READY (its MAC domain resetting) is disabled. BASE
 * and SIZE are writable only while the direction is disabled and idle.
 * Writing either starts a new ring generation: TAIL returns to 0, and
 * o_*_restart resets the engine's HEAD and descriptor cache. RX_FIFO_LIMIT
 * follows the same write rule, and an RX enable is refused while its
 * crossing to the MAC clock is in flight (i_rx_fifo_limit_busy). Writes made meanwhile are sent
 * after it.
 *
 * i_soft_rst is the RESET's core-domain reset: it clears the enables, the
 * rings and the counters; the station address, PROMISC and PHY_CTRL survive.
 */
module nic_csr #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter logic [63:0] APERTURE_BASE = 64'h8000_0000,
    parameter logic [63:0] APERTURE_BYTES = 64'h4000_0000,
    parameter int unsigned RX_FIFO_DEPTH = 512,
    parameter bit ENABLE_PHY_DIAG = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_soft_rst,

    // Register access.
    input  logic        i_wr_en,
    input  logic [11:0] i_wr_offset,
    input  logic [31:0] i_wr_data,
    input  logic [ 3:0] i_wr_strb,
    input  logic        i_wr64_en,
    input  logic [63:0] i_wr64_data,
    /* verilator lint_off UNUSEDSIGNAL */  // reads are 64-bit aligned: bits 2:0 are ignored
    input  logic [11:0] i_rd_offset,
    /* verilator lint_on UNUSEDSIGNAL */
    output logic [63:0] o_rd_pair,

    // The interrupt block's registers.
    input logic [31:0] i_irq_status,
    input logic [31:0] i_irq_mask,
    input logic [31:0] i_rx_coalesce,
    input logic [31:0] i_tx_coalesce,
    input logic [31:0] i_tick,

    // Control.
    output logic                           o_rx_en,
    output logic                           o_tx_en,
    output logic                           o_wide_mode,
    output logic                           o_rx_csum_en,
    output logic                           o_promisc,
    output logic [                   47:0] o_mac,
    output logic                           o_reset_req,
    output logic [         ADDR_WIDTH-1:0] o_rx_base,
    output logic [         ADDR_WIDTH-1:0] o_tx_base,
    output logic [                    4:0] o_rx_size_log2,
    output logic [                    4:0] o_tx_size_log2,
    output logic [                   15:0] o_rx_tail,
    output logic [                   15:0] o_tx_tail,
    output logic                           o_rx_restart,
    output logic                           o_tx_restart,
    output logic [                    3:0] o_phy_ctrl,
    output logic [$clog2(RX_FIFO_DEPTH):0] o_rx_fifo_limit,
    output logic                           o_rx_fifo_limit_wr,
    output logic [                    1:0] o_pause_ctrl,
    output logic [$clog2(RX_FIFO_DEPTH):0] o_pause_high_water,
    output logic [$clog2(RX_FIFO_DEPTH):0] o_pause_low_water,
    output logic [                   15:0] o_pause_interval,

    // Status.
    input  logic [                    15:0] i_rx_head,
    input  logic [                    15:0] i_tx_head,
    input  logic                            i_rx_idle,
    input  logic                            i_tx_idle,
    input  logic                            i_reset_busy,
    input  logic                            i_rx_fifo_empty,
    input  logic                            i_rx_fifo_limit_busy,
    input  logic                            i_rx_ready,
    input  logic                            i_tx_ready,
    // {rx_clk_ok, tx_clk_ok, rx_signal_ok, tx_link_ready, rx_remote_fault,
    //  rx_local_fault, rx_high_ber, rx_locked}
    input  logic [                     7:0] i_link,
    input  logic [                     4:0] i_phy_status,
    // PHY management payload {toggle, reserved FCS field, RECR}, asynchronous to i_clk.
    // The DP83867 source zeros FCS and holds the payload and toggle until acknowledged.
    input  logic [nic_pkg::PhyDiagBits-1:0] i_phy_diag,
    output logic                            o_phy_diag_ack,

    // Error counts are independent of completion, which requires a successful status write.
    input logic i_rx_desc_err,
    input logic i_rx_complete,
    input logic [2:0] i_rx_complete_flags,  // {ABORT, ERR, TRUNC}
    input logic [15:0] i_rx_complete_bytes,
    input logic i_rx_filtered,
    input logic i_tx_desc_err,
    input logic i_tx_complete,
    input logic [2:0] i_tx_complete_flags,
    input logic [15:0] i_tx_complete_bytes,
    input logic i_segment_err,  // the segment stage dropped or repaired a frame
    // MAC-domain totals in counter order: rx_overflow, rx_bad_frame,
    // rx_bad_fcs, rx_bad_block, tx_drop, tx_bad_block, gmii_preamble_drop, gmii_rx_er,
    // rx_pause, tx_pause, tx_paused_cycles, then nic_pkg CntRxGmiiErPreamble .. CntPcsRxnotintable.
    input logic [nic_pkg::NumMacTotals-1:0][63:0] i_mac_totals,

    // Events for the interrupt block (one-cycle pulses).
    output logic o_link_change,
    output logic o_desc_err,
    output logic o_rx_drop
);
  // ---- state -----------------------------------------------------------------------
  logic rx_en_q, tx_en_q, promisc_q, rx_cfg_err_q, tx_cfg_err_q;
  logic wide_mode_q, rx_csum_q;
  logic [47:0] mac_q;
  logic [ 3:0] phy_ctrl_q;
  logic [ADDR_WIDTH-1:0] rx_base_q, tx_base_q;
  logic [4:0] rx_size_q, tx_size_q;
  localparam int unsigned LimitBits = $clog2(RX_FIFO_DEPTH) + 1;
  localparam int unsigned LimitBytes = (LimitBits + 7) / 8;
  localparam logic [LimitBits-1:0] LimitDefault =
      LimitBits'((nic_pkg::RxFifoLimitDefault < RX_FIFO_DEPTH) ?
      nic_pkg::RxFifoLimitDefault : RX_FIFO_DEPTH);
  logic [LimitBits-1:0] rx_limit_q, pause_high_water_q, pause_low_water_q;
  logic cfg_pend_q;  // a write to the limit or pause registers has not been sent yet
  logic [1:0] pause_ctrl_q;
  logic [15:0] pause_interval_q;
  assign o_pause_ctrl = pause_ctrl_q;
  assign o_pause_high_water = pause_high_water_q;
  assign o_pause_low_water = pause_low_water_q;
  assign o_pause_interval = pause_interval_q;
  logic [15:0] rx_tail_q, tx_tail_q;
  logic [63:0] cnt_q[10];
  logic carrier_q;
  logic [63:0] rx_overflow_seen_q;

  assign o_rx_en = rx_en_q;
  assign o_tx_en = tx_en_q;
  assign o_wide_mode = wide_mode_q;
  assign o_rx_csum_en = rx_csum_q;
  assign o_promisc = promisc_q;
  assign o_mac = mac_q;
  assign o_rx_base = rx_base_q;
  assign o_tx_base = tx_base_q;
  assign o_rx_size_log2 = rx_size_q;
  assign o_tx_size_log2 = tx_size_q;
  assign o_rx_tail = rx_tail_q;
  assign o_tx_tail = tx_tail_q;
  assign o_phy_ctrl = phy_ctrl_q;
  assign o_rx_fifo_limit = rx_limit_q;

  localparam logic [64:0] PortEnd = 65'd1 << ADDR_WIDTH;
  localparam logic [64:0] ApertureEnd = 65'(APERTURE_BASE) + 65'(APERTURE_BYTES);
  localparam logic [64:0] ReachEnd = (ApertureEnd < PortEnd) ? ApertureEnd : PortEnd;
  function automatic logic ring_ok(input logic [ADDR_WIDTH-1:0] base, input logic [4:0] size);
    logic [64:0] end_addr;
    end_addr = 65'(base) + (65'd16 << size);
    ring_ok  = (base[4:0] == 5'b0) && (size >= 5'(nic_pkg::RingSizeLog2Min)) &&
        (size <= 5'(nic_pkg::RingSizeLog2Max)) && (64'(base) >= APERTURE_BASE) &&
        (end_addr <= ReachEnd);
  endfunction

  // ---- writes ------------------------------------------------------------------------
  // RESET reads back busy from the cycle after its write (o_reset_req is the
  // registered request; the controller is busy the cycle after that).
  logic reset_busy;
  assign reset_busy = i_reset_busy || o_reset_req;
  logic wr;  // a configuration write (none while RESET is in progress)
  assign wr = i_wr_en && !reset_busy;
  logic wr_ctrl, wr_abi;
  assign wr_ctrl = wr && (i_wr_offset == nic_pkg::CtrlOffset);
  assign wr_abi = wr && i_wr_strb[0] && (i_wr_offset == nic_pkg::AbiCtrlOffset) &&
      !rx_en_q && !tx_en_q && i_rx_idle && i_tx_idle;
  logic reset_write;
  assign reset_write = wr_ctrl && i_wr_strb[1] && i_wr_data[nic_pkg::CtrlBitReset];
  logic wr_ctrl_config;
  assign wr_ctrl_config = wr_ctrl && i_wr_strb[0] && !reset_write;
  logic rx_enable_try, tx_enable_try, rx_enable_ok, tx_enable_ok;
  assign rx_enable_try = wr_ctrl_config && i_wr_data[nic_pkg::CtrlBitRxEn] && !rx_en_q;
  assign tx_enable_try = wr_ctrl_config && i_wr_data[nic_pkg::CtrlBitTxEn] && !tx_en_q;
  assign rx_enable_ok = ring_ok(
      rx_base_q, rx_size_q
  ) && i_rx_ready && !i_rx_fifo_limit_busy && !o_rx_fifo_limit_wr && !cfg_pend_q;
  assign tx_enable_ok = ring_ok(tx_base_q, tx_size_q) && i_tx_ready;
  logic rx_ring_writable, tx_ring_writable;
  assign rx_ring_writable = !reset_busy && (i_wr_en || i_wr64_en) && !rx_en_q && i_rx_idle;
  assign tx_ring_writable = !reset_busy && (i_wr_en || i_wr64_en) && !tx_en_q && i_tx_idle;

  logic [31:0] wr_mask, wr_data;
  for (genvar lane = 0; lane < 4; lane++) begin : gen_wr_mask
    assign wr_mask[8*lane+:8] = {8{i_wr_strb[lane]}};
  end
  assign wr_data = i_wr_data & wr_mask;
  wire wr_limit_byte = |i_wr_strb[LimitBytes-1:0];

  // Range and alignment checks use the value after merging the selected bytes.
  wire [31:0] rx_base_write = (32'(rx_base_q) & ~wr_mask) | wr_data;
  wire [31:0] tx_base_write = (32'(tx_base_q) & ~wr_mask) | wr_data;
  wire [31:0] rx_limit_write = (32'(rx_limit_q) & ~wr_mask) | wr_data;
  wire [31:0] pause_high_write = (32'(pause_high_water_q) & ~wr_mask) | wr_data;
  wire [31:0] pause_low_write = (32'(pause_low_water_q) & ~wr_mask) | wr_data;
  wire [15:0] pause_interval_write = (pause_interval_q & ~wr_mask[15:0]) | wr_data[15:0];

  // ---- link ------------------------------------------------------------------------------
  // A stopped clock can leave lock and link-ready frozen high. Wait for
  // both reset handshakes as well as clock presence before reporting carrier.
  logic carrier;
  assign carrier = i_rx_ready && i_tx_ready &&
      i_link[nic_pkg::LinkBitRxClkOk] && i_link[nic_pkg::LinkBitTxClkOk] &&
      i_link[nic_pkg::LinkBitRxLocked] && !i_link[nic_pkg::LinkBitRxHighBer] &&
      !i_link[nic_pkg::LinkBitRxLocalFault] && !i_link[nic_pkg::LinkBitRxRemoteFault] &&
      i_link[nic_pkg::LinkBitTxLinkReady];

  // ---- counters and events ----------------------------------------------------------
  logic rx_err, rx_abort, rx_trunc, tx_err, tx_abort;
  assign rx_abort = i_rx_complete && i_rx_complete_flags[nic_pkg::FlagAbort];
  assign rx_err = i_rx_complete && i_rx_complete_flags[nic_pkg::FlagErr] && !rx_abort;
  assign rx_trunc = i_rx_complete && i_rx_complete_flags[nic_pkg::FlagTrunc] && !rx_err &&
      !rx_abort;
  assign tx_abort = i_tx_complete && i_tx_complete_flags[nic_pkg::FlagAbort];
  assign tx_err = i_tx_complete && i_tx_complete_flags[nic_pkg::FlagErr] && !tx_abort;
  logic rx_clean;
  assign rx_clean = i_rx_complete && !rx_abort && !rx_err && !rx_trunc;
  logic mac_overflow_event;
  assign mac_overflow_event = i_mac_totals[0] != rx_overflow_seen_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      promisc_q  <= 1'b0;
      mac_q      <= '0;
      phy_ctrl_q <= '0;
    end else if (wr_ctrl_config) begin
      promisc_q <= i_wr_data[nic_pkg::CtrlBitPromisc];
    end else begin
      if (wr && (i_wr_offset == nic_pkg::MacLoOffset))
        mac_q[31:0] <= (mac_q[31:0] & ~wr_mask) | wr_data;
      if (wr && (i_wr_offset == nic_pkg::MacHiOffset))
        mac_q[47:32] <= (mac_q[47:32] & ~wr_mask[15:0]) | wr_data[15:0];
      if (wr && i_wr_strb[0] && (i_wr_offset == nic_pkg::PhyCtrlOffset))
        phy_ctrl_q <= i_wr_data[3:0];
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_soft_rst) begin
      rx_en_q            <= 1'b0;
      tx_en_q            <= 1'b0;
      rx_cfg_err_q       <= 1'b0;
      tx_cfg_err_q       <= 1'b0;
      rx_base_q          <= '0;
      tx_base_q          <= '0;
      wide_mode_q        <= 1'b0;
      rx_csum_q          <= 1'b0;
      rx_size_q          <= '0;
      tx_size_q          <= '0;
      rx_limit_q         <= LimitDefault;
      pause_ctrl_q       <= '0;
      pause_high_water_q <= '0;
      pause_low_water_q  <= '0;
      pause_interval_q   <= nic_pkg::PauseIntervalDefault;
      o_rx_fifo_limit_wr <= 1'b0;
      cfg_pend_q         <= 1'b0;
      rx_tail_q          <= '0;
      tx_tail_q          <= '0;
      o_rx_restart       <= 1'b0;
      o_tx_restart       <= 1'b0;
      o_reset_req        <= 1'b0;
      o_link_change      <= 1'b0;
      o_desc_err         <= 1'b0;
      o_rx_drop          <= 1'b0;
      carrier_q          <= 1'b0;
      rx_overflow_seen_q <= '0;
      for (int i = 0; i < 10; i++) cnt_q[i] <= '0;
    end else begin
      o_rx_restart <= 1'b0;
      o_tx_restart <= 1'b0;
      // A register written while an earlier value is still crossing is sent once that has landed.
      o_rx_fifo_limit_wr <= 1'b0;
      if (cfg_pend_q && !i_rx_fifo_limit_busy && !o_rx_fifo_limit_wr) begin
        o_rx_fifo_limit_wr <= 1'b1;
        cfg_pend_q         <= 1'b0;
      end
      // An RX-only reset clears the mailbox and the MAC-side configuration, while the CSRs
      // survive. Replay their current values when the domain returns, before accepting RX_EN.
      if (!i_rx_ready) cfg_pend_q <= 1'b1;
      o_reset_req <= reset_write;
      o_link_change <= carrier != carrier_q;
      carrier_q <= carrier;
      o_desc_err    <= i_rx_desc_err || i_tx_desc_err || rx_abort || tx_abort || i_segment_err ||
          (rx_enable_try && !rx_enable_ok) ||
          (tx_enable_try && !tx_enable_ok);
      o_rx_drop <= i_rx_filtered || rx_err || rx_abort || mac_overflow_event;
      rx_overflow_seen_q <= i_mac_totals[0];

      // Enables.
      if (rx_enable_try) begin
        rx_en_q      <= rx_enable_ok;
        rx_cfg_err_q <= !rx_enable_ok;
      end else if (wr_ctrl_config && !i_wr_data[nic_pkg::CtrlBitRxEn]) begin
        rx_en_q      <= 1'b0;
        rx_cfg_err_q <= 1'b0;
      end
      if (tx_enable_try) begin
        tx_en_q      <= tx_enable_ok;
        tx_cfg_err_q <= !tx_enable_ok;
      end else if (wr_ctrl_config && !i_wr_data[nic_pkg::CtrlBitTxEn]) begin
        tx_en_q      <= 1'b0;
        tx_cfg_err_q <= 1'b0;
      end
      // A direction whose MAC domain is not READY is disabled.
      if (!i_rx_ready) rx_en_q <= 1'b0;
      if (!i_tx_ready) tx_en_q <= 1'b0;

      // ABI_CTRL bit 2: the RX checksum, changed only while both directions are idle.
      if (wr_abi) rx_csum_q <= i_wr_data[2];
      // Rings.
      if (wr_abi && (i_wr_data[0] != wide_mode_q)) begin
        wide_mode_q  <= i_wr_data[0];
        rx_base_q    <= '0;
        tx_base_q    <= '0;
        rx_size_q    <= '0;
        tx_size_q    <= '0;
        rx_tail_q    <= '0;
        tx_tail_q    <= '0;
        o_rx_restart <= 1'b1;
        o_tx_restart <= 1'b1;
      end
      if (rx_ring_writable && i_wr_en && !wide_mode_q &&
          (i_wr_offset == nic_pkg::RxBaseOffset)) begin
        rx_base_q    <= ADDR_WIDTH'({rx_base_write[31:5], 5'b0});
        rx_tail_q    <= '0;
        o_rx_restart <= 1'b1;
      end
      if (rx_ring_writable && wide_mode_q && i_wr64_en &&
          (i_wr_offset == nic_pkg::RxBase64Offset) &&
          (i_wr64_data[4:0] == 5'b0) &&
          ((ADDR_WIDTH == 64) || ((i_wr64_data >> ADDR_WIDTH) == 0))) begin
        rx_base_q    <= ADDR_WIDTH'({i_wr64_data[63:5], 5'b0});
        rx_tail_q    <= '0;
        o_rx_restart <= 1'b1;
      end
      if (rx_ring_writable && i_wr_en && i_wr_strb[0] &&
          (i_wr_offset == nic_pkg::RxSizeOffset)) begin
        rx_size_q    <= i_wr_data[4:0];
        rx_tail_q    <= '0;
        o_rx_restart <= 1'b1;
      end
      // A write to an implemented byte applies the FIFO range check. A write
      // while a value crosses to the MAC stays pending until the crossing is free.
      if (rx_ring_writable && i_wr_en && wr_limit_byte &&
          (i_wr_offset == nic_pkg::RxFifoLimitOffset)) begin
        if (rx_limit_write > 32'(RX_FIFO_DEPTH)) rx_limit_q <= LimitBits'(RX_FIFO_DEPTH);
        else if (rx_limit_write < 32'(nic_pkg::RxFifoLimitMin))
          rx_limit_q <= LimitBits'(nic_pkg::RxFifoLimitMin);
        else rx_limit_q <= LimitBits'(rx_limit_write);
        cfg_pend_q <= 1'b1;
      end
      // The 802.3x registers follow the same rule and share the mailbox with the limit. A
      // threshold of 0 keeps its default; others are clamped to the FIFO depth.
      if (rx_ring_writable && i_wr_en) begin
        if (i_wr_strb[0] && (i_wr_offset == nic_pkg::PauseCtrlOffset)) begin
          pause_ctrl_q <= i_wr_data[1:0];
          cfg_pend_q   <= 1'b1;
        end
        if (wr_limit_byte && (i_wr_offset == nic_pkg::PauseHighWaterOffset)) begin
          pause_high_water_q <= LimitBits'(
              (pause_high_write > 32'(RX_FIFO_DEPTH)) ? 32'(RX_FIFO_DEPTH) : pause_high_write);
          cfg_pend_q <= 1'b1;
        end
        if (wr_limit_byte && (i_wr_offset == nic_pkg::PauseLowWaterOffset)) begin
          pause_low_water_q <= LimitBits'(
              (pause_low_write > 32'(RX_FIFO_DEPTH)) ? 32'(RX_FIFO_DEPTH) : pause_low_write);
          cfg_pend_q <= 1'b1;
        end
        if ((|i_wr_strb[1:0]) && (i_wr_offset == nic_pkg::PauseIntervalOffset)) begin
          pause_interval_q <= (pause_interval_write == 16'h0) ? 16'h1 : pause_interval_write;
          cfg_pend_q       <= 1'b1;
        end
      end
      if (wr && (i_wr_offset == nic_pkg::RxTailOffset))
        rx_tail_q <= (rx_tail_q & ~wr_mask[15:0]) | wr_data[15:0];
      if (tx_ring_writable && i_wr_en && !wide_mode_q &&
          (i_wr_offset == nic_pkg::TxBaseOffset)) begin
        tx_base_q    <= ADDR_WIDTH'({tx_base_write[31:5], 5'b0});
        tx_tail_q    <= '0;
        o_tx_restart <= 1'b1;
      end
      if (tx_ring_writable && wide_mode_q && i_wr64_en &&
          (i_wr_offset == nic_pkg::TxBase64Offset) &&
          (i_wr64_data[4:0] == 5'b0) &&
          ((ADDR_WIDTH == 64) || ((i_wr64_data >> ADDR_WIDTH) == 0))) begin
        tx_base_q    <= ADDR_WIDTH'({i_wr64_data[63:5], 5'b0});
        tx_tail_q    <= '0;
        o_tx_restart <= 1'b1;
      end
      if (tx_ring_writable && i_wr_en && i_wr_strb[0] &&
          (i_wr_offset == nic_pkg::TxSizeOffset)) begin
        tx_size_q    <= i_wr_data[4:0];
        tx_tail_q    <= '0;
        o_tx_restart <= 1'b1;
      end
      if (wr && (i_wr_offset == nic_pkg::TxTailOffset))
        tx_tail_q <= (tx_tail_q & ~wr_mask[15:0]) | wr_data[15:0];

      // Counters.
      if (rx_clean) begin
        cnt_q[nic_pkg::CntRxFrames] <= cnt_q[nic_pkg::CntRxFrames] + 64'd1;
        cnt_q[nic_pkg::CntRxBytes]  <= cnt_q[nic_pkg::CntRxBytes] + 64'(i_rx_complete_bytes);
      end
      if (i_rx_filtered) cnt_q[nic_pkg::CntRxFiltered] <= cnt_q[nic_pkg::CntRxFiltered] + 64'd1;
      if (rx_trunc) cnt_q[nic_pkg::CntRxTruncated] <= cnt_q[nic_pkg::CntRxTruncated] + 64'd1;
      if (i_rx_desc_err) cnt_q[nic_pkg::CntRxDescErr] <= cnt_q[nic_pkg::CntRxDescErr] + 64'd1;
      if (rx_abort) cnt_q[nic_pkg::CntRxAborted] <= cnt_q[nic_pkg::CntRxAborted] + 64'd1;
      // Each acknowledged DONE write counts once with its descriptor length,
      // including errors and aborts. A parameter descriptor contributes zero bytes.
      if (i_tx_complete) begin
        cnt_q[nic_pkg::CntTxFrames] <= cnt_q[nic_pkg::CntTxFrames] + 64'd1;
        cnt_q[nic_pkg::CntTxBytes]  <= cnt_q[nic_pkg::CntTxBytes] + 64'(i_tx_complete_bytes);
      end
      if (i_tx_desc_err) cnt_q[nic_pkg::CntTxDescErr] <= cnt_q[nic_pkg::CntTxDescErr] + 64'd1;
      if (tx_abort) cnt_q[nic_pkg::CntTxAborted] <= cnt_q[nic_pkg::CntTxAborted] + 64'd1;
    end
  end

  // ---- reads ---------------------------------------------------------------------------
  logic [31:0] status_word, link_word;
  assign status_word = {
    24'b0,
    tx_cfg_err_q,
    rx_cfg_err_q,
    i_tx_ready,
    i_rx_ready,
    i_rx_fifo_empty,
    reset_busy,
    i_tx_idle,
    i_rx_idle
  };
  assign link_word = {23'b0, carrier, i_link};

  function automatic logic [31:0] reg_word(input logic [11:0] off);
    case (off)
      nic_pkg::IdOffset: reg_word = nic_pkg::IdValue;
      nic_pkg::CtrlOffset: reg_word = {23'b0, reset_busy, 5'b0, promisc_q, tx_en_q, rx_en_q};
      nic_pkg::StatusOffset: reg_word = status_word;
      nic_pkg::MacLoOffset: reg_word = mac_q[31:0];
      nic_pkg::MacHiOffset: reg_word = {16'b0, mac_q[47:32]};
      nic_pkg::RxFifoLimitOffset: reg_word = 32'(rx_limit_q);
      nic_pkg::PauseCtrlOffset: reg_word = 32'(pause_ctrl_q);
      nic_pkg::PauseHighWaterOffset: reg_word = 32'(pause_high_water_q);
      nic_pkg::PauseLowWaterOffset: reg_word = 32'(pause_low_water_q);
      nic_pkg::PauseIntervalOffset: reg_word = 32'(pause_interval_q);
      nic_pkg::RxFifoDepthOffset: reg_word = 32'(RX_FIFO_DEPTH);
      nic_pkg::RxBaseOffset: reg_word = rx_base_q[31:0];
      nic_pkg::RxSizeOffset: reg_word = {27'b0, rx_size_q};
      nic_pkg::RxTailOffset: reg_word = {16'b0, rx_tail_q};
      nic_pkg::RxHeadOffset: reg_word = {16'b0, i_rx_head};
      nic_pkg::TxBaseOffset: reg_word = tx_base_q[31:0];
      nic_pkg::AbiCtrlOffset:
      reg_word = {25'b0, 1'b1, 1'b1, 1'b1, 1'b1, rx_csum_q, 1'b1, wide_mode_q};
      nic_pkg::RxBase64Offset: reg_word = 32'(rx_base_q);
      nic_pkg::RxBase64HiOffset: reg_word = 32'(64'(rx_base_q) >> 32);
      nic_pkg::TxBase64Offset: reg_word = 32'(tx_base_q);
      nic_pkg::TxBase64HiOffset: reg_word = 32'(64'(tx_base_q) >> 32);
      nic_pkg::TxSizeOffset: reg_word = {27'b0, tx_size_q};
      nic_pkg::TxTailOffset: reg_word = {16'b0, tx_tail_q};
      nic_pkg::TxHeadOffset: reg_word = {16'b0, i_tx_head};
      nic_pkg::IrqStatusOffset: reg_word = i_irq_status;
      nic_pkg::IrqMaskOffset: reg_word = i_irq_mask;
      nic_pkg::RxCoalesceOffset: reg_word = i_rx_coalesce;
      nic_pkg::TxCoalesceOffset: reg_word = i_tx_coalesce;
      nic_pkg::TickOffset: reg_word = i_tick;
      nic_pkg::LinkOffset: reg_word = link_word;
      nic_pkg::PhyCtrlOffset: reg_word = {28'b0, phy_ctrl_q};
      nic_pkg::PhyStatusOffset: reg_word = {27'b0, i_phy_status};
      default: reg_word = '0;
    endcase
  endfunction

  // ---- PHY receive-error samples and the reserved FCS slots --------------------------------
  // The source holds the payload and toggle until the acknowledgement returns.
  // Capture the payload after the two-stage toggle synchronizer, then accumulate locally.
  // During reset the toggle is followed and acknowledged without counting the sample.
  logic [63:0] phy_rxerr_last_q, phy_rxerr_sum_q, phy_fcs_last_q, phy_fcs_sum_q, phy_polls_q;
  if (ENABLE_PHY_DIAG) begin : g_phy_diag
    logic diag_tog_s, diag_tog_q;
    logic [31:0] phy_diag_sample_q;
    logic phy_diag_valid_q;
    assign o_phy_diag_ack = diag_tog_q;
    cdc_sync u_diag_tog_sync (
        .i_clk  (i_clk),
        .i_rst  (1'b0),
        .i_async(i_phy_diag[nic_pkg::PhyDiagBits-1]),
        .o_sync (diag_tog_s)
    );
    always_ff @(posedge i_clk) begin
      diag_tog_q <= diag_tog_s;
      phy_diag_valid_q <= diag_tog_s != diag_tog_q;
      if (diag_tog_s != diag_tog_q) phy_diag_sample_q <= i_phy_diag[31:0];
      if (i_rst || i_soft_rst) begin
        phy_diag_valid_q  <= 1'b0;
        phy_diag_sample_q <= '0;
        phy_rxerr_last_q  <= '0;
        phy_rxerr_sum_q   <= '0;
        phy_fcs_last_q    <= '0;
        phy_fcs_sum_q     <= '0;
        phy_polls_q       <= '0;
      end else if (phy_diag_valid_q) begin
        phy_rxerr_last_q <= 64'(phy_diag_sample_q[15:0]);
        phy_rxerr_sum_q  <= phy_rxerr_sum_q + 64'(phy_diag_sample_q[15:0]);
        phy_fcs_last_q   <= 64'(phy_diag_sample_q[31:16]);
        phy_fcs_sum_q    <= phy_fcs_sum_q + 64'(phy_diag_sample_q[31:16]);
        phy_polls_q      <= phy_polls_q + 64'd1;
      end
    end
  end else begin : g_no_phy_diag
    assign o_phy_diag_ack = 1'b0;
    assign {phy_rxerr_last_q, phy_rxerr_sum_q, phy_fcs_last_q, phy_fcs_sum_q, phy_polls_q} = '0;
  end

  logic [63:0] counters[nic_pkg::NumCounters];
  always_comb begin
    for (int i = 0; i < 10; i++) counters[i] = cnt_q[i];
    for (int i = 0; i < nic_pkg::NumMacTotals; i++) counters[10+i] = i_mac_totals[i];
    counters[nic_pkg::CntPhyRxErrLast] = phy_rxerr_last_q;
    counters[nic_pkg::CntPhyRxErrSum] = phy_rxerr_sum_q;
    counters[nic_pkg::CntPhyFcsLast] = phy_fcs_last_q;
    counters[nic_pkg::CntPhyFcsSum] = phy_fcs_sum_q;
    counters[nic_pkg::CntPhyPolls] = phy_polls_q;
  end

  // The counters are 8 bytes apart from CounterBaseOffset.
  logic [8:0] counter_index, counter_ext_index;
  assign counter_index = i_rd_offset[11:3] - 9'(nic_pkg::CounterBaseOffset >> 3);
  assign counter_ext_index = i_rd_offset[11:3] - 9'(nic_pkg::CounterExtBaseOffset >> 3);
  always_comb begin
    if (i_rd_offset[11:3] >= 9'(nic_pkg::CounterBaseOffset >> 3) &&
        counter_index < 9'(nic_pkg::NumBaseCounters)) begin
      o_rd_pair = counters[counter_index[5:0]];
    end else if (i_rd_offset[11:3] >= 9'(nic_pkg::CounterExtBaseOffset >> 3) &&
        counter_ext_index < 9'(nic_pkg::NumCounters - nic_pkg::NumBaseCounters)) begin
      o_rd_pair = counters[6'(counter_ext_index[5:0])+6'(nic_pkg::NumBaseCounters)];
    end else begin
      o_rd_pair = {reg_word({i_rd_offset[11:3], 3'b100}), reg_word({i_rd_offset[11:3], 3'b000})};
    end
  end
endmodule : nic_csr
