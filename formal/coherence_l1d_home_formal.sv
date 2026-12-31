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

`include "coherence_types.svh"

// Eight L1D endpoints share the home model used by coherence_home_grant.
// CPU inputs retain their existing contracts. Coherence inputs come from
// the real endpoints, home, arbiters and memory responder below.
module coherence_l1d_home_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_read_valid,
    input logic [2:0] i_read_id,
    input logic [1:0] i_read_kind,
    input logic [2:0] i_read_size,
    input logic [1:0] i_read_tag,
    input logic [31:0] i_address,
    input logic i_read_ready,
    input logic [7:0] i_write_mask,
    input logic [63:0] i_write_data,
    input logic i_write_atomic,
    input logic i_write_sc,
    input logic i_write_zero,
    input logic i_write_more,
    input logic i_next_same,
    input logic [1:0] i_write_tag,
    input logic i_atomic_protected,
    input logic i_sc_valid,
    input logic [31:0] i_sc_address,
    input logic [2:0] i_sc_size,
    input logic [1:0] i_sc_tag,
    input logic i_sc_commit,
    input logic i_sc_result_ready,
    input logic i_reservation_valid,
    input logic [31:0] i_reservation_addr,
    input logic [2:0] i_reservation_size,
    input logic i_maint_valid,
    input logic i_maint_line,
    input logic [31:0] i_maint_address,
    input logic i_cut_admit_ready,
    input logic i_cut_admit_clean,
    input logic i_cut_inval_done,
    input logic i_dma_req,
    input logic i_dma_write,
    input logic [31:0] i_dma_mask,
    input logic [255:0] i_dma_data,
    input logic [31:5] i_dma_sector,
    input logic i_dma_g_ready,
    input logic i_dma_c_valid,
    input logic i_dma_u_ready,
    input logic i_mem_req_ready,
    input logic i_mem_resp_go,
    input logic [4:0] i_mem_resp_rot,
    input logic i_mem_resp_error,
    input logic [511:0] i_mem_resp_data,
    input logic i_fatal_stop,
    input logic i_rvy_write_cap = 1'b0,
    input logic [63:0] i_rvy_write_hi = '0,
    input logic i_rvy_write_ctag = 1'b0,
    input logic [3:0] i_rvy_mem_resp_ctag = '0
);
  localparam int AddrWidth = 32, AddrBits = 32, LineBytes = 64, L1dMisses = 8;
  // The L1D's production store ring: eight ordered records.
  localparam int L1dStoreRecords = 8;
  localparam int L1dStoreIdxBits = $clog2(L1dStoreRecords);
  localparam int L1dStoreCountBits = $clog2(L1dStoreRecords + 1);
  `FROST_COHERENCE_TYPES(32)
  wire rst = i_rst;
  wire hart_fatal, home_fatal;
  wire fatal = i_fatal_stop || hart_fatal || home_fatal;
  wire hart_active = !rst && !fatal;
  logic [L1dMisses-1:0] l1d_d_valid, l1d_d_ready, l1d_c_valid, l1d_c_ready;
  logic [L1dMisses-1:0][AddrWidth+coherence_pkg::ChDBits-1:0] l1d_d;
  logic [L1dMisses-1:0][AddrWidth+coherence_pkg::ChCBits-1:0] l1d_c;
  logic l1d_p_valid, l1d_p_ready, l1d_r_valid, l1d_r_ready;
  logic l1d_w_valid, l1d_w_ready, l1d_wa_valid, l1d_wa_ready;
  logic l1d_g_valid, l1d_g_ready, l1d_u_valid, l1d_u_ready;
  logic [ AddrWidth+coherence_pkg::ChPBits-1:0] home_p;
  logic [ AddrWidth+coherence_pkg::ChRBits-1:0] l1d_r;
  logic [coherence_pkg::HomeResults-1:0][AddrWidth:0] l1d_r_key;
  logic [ AddrWidth+coherence_pkg::ChWBits-1:0] l1d_w;
  logic [AddrWidth+coherence_pkg::ChWaBits-1:0] home_wa;
  logic home_d_valid, home_d_ready, home_c_valid, home_c_ready;
  logic home_g_valid, home_g_ready, home_u_valid, home_u_ready;
  logic [AddrWidth+coherence_pkg::ChDBits-1:0] home_d;
  logic [AddrWidth+coherence_pkg::ChCBits-1:0] home_c;
  coh_g_t home_g;
  coh_u_t home_u;
  logic hart_read_valid, hart_read_ctag, hart_read_error;
  logic [2:0] hart_read_id;
  logic [63:0] hart_read_data, hart_read_hi;
`ifdef FROST_RVY
  wire rvy_write_cap = i_rvy_write_cap && (i_write_mask == 8'hff) && (i_address[3:0] == 4'd0);
  wire [63:0] rvy_write_hi = i_rvy_write_hi;
  wire rvy_write_ctag = i_rvy_write_ctag;
`else
  wire rvy_write_cap = 1'b0;
  wire [63:0] rvy_write_hi = 64'd0;
  wire rvy_write_ctag = 1'b0;
`endif

  // Single-slot legal DMA agent (source 2) issuing both DMARead and DMAWrite.
  typedef enum logic [2:0] {
    DmaIdle,
    DmaDemand,
    DmaWaitG,
    DmaHoldC,
    DmaSendC,
    DmaWaitU
  } dma_phase_t;
  dma_phase_t dma_phase_q;
  localparam logic [8:0] DmaKey = {2'd2, 2'd3, 4'd0, 1'b0};
  coh_d_t dma_d_q;
  coh_c_t dma_c_q;
  logic dma_d_ready, dma_c_ready;
  wire dma_d_valid = hart_active && dma_phase_q == DmaDemand;
  wire dma_c_valid = hart_active && dma_phase_q == DmaSendC;
  wire dma_g_hit = home_g_valid && home_g.q.src == 2'd2;
  wire dma_u_hit = home_u_valid && home_u.q.src == 2'd2;
  wire dma_g_ready = dma_phase_q == DmaWaitG && i_dma_g_ready;
  wire dma_u_ready = dma_phase_q == DmaWaitU && i_dma_u_ready;

  always_ff @(posedge i_clk) begin
    if (rst) begin
      dma_phase_q <= DmaIdle;
      dma_d_q <= '0;
      dma_c_q <= '0;
    end else if (!fatal) begin
      case (dma_phase_q)
        DmaIdle:
        if (i_dma_req) begin
          dma_d_q <= '0;
          dma_d_q.opcode <= i_dma_write ? coherence_pkg::DMAWrite : coherence_pkg::DMARead;
          dma_d_q.q <= DmaKey;
          dma_d_q.addr <= {{(AddrWidth - AddrBits) {1'b0}}, i_dma_sector, 5'b0};
          dma_d_q.size <= 3'd5;
          dma_d_q.mask <= i_dma_write ? i_dma_mask : 32'b0;
          dma_d_q.wdata <= i_dma_data;
          dma_phase_q <= DmaDemand;
        end
        DmaDemand: if (dma_d_valid && dma_d_ready) dma_phase_q <= DmaWaitG;
        DmaWaitG:
        if (dma_g_hit && dma_g_ready) begin
          dma_c_q <= '0;
          dma_c_q.q <= DmaKey;
          dma_c_q.tid <= home_g.tid;
          dma_c_q.addr <= home_g.addr;
          dma_c_q.status <= coherence_pkg::Consumed;
          dma_phase_q <= i_dma_c_valid ? DmaSendC : DmaHoldC;
        end
        DmaHoldC:  if (i_dma_c_valid) dma_phase_q <= DmaSendC;
        DmaSendC:  if (dma_c_valid && dma_c_ready) dma_phase_q <= DmaWaitU;
        DmaWaitU:  if (dma_u_hit && dma_u_ready) dma_phase_q <= DmaIdle;
        default:   dma_phase_q <= DmaIdle;
      endcase
    end
  end

  coherence_l1d #(
      .CACHE_BYTES(64),
      .WAYS(1),
      .TAG_BITS(2),
      .MISSES(8),
      .STORE_RECORDS(L1dStoreRecords),
      .HOME_CACHE_BYTES(128),
      .HOME_WAYS(1),
      .HOME_LINE_BYTES(64),
      .STREAM_PREFETCH(1),
      .ZERO_LINE(1),
      .FULL_LINE(1),
      .PREFETCH_PORT(1),
      .GRANT_LAUNCH(1),
      .WITHDRAW_ABSORBED_W(0)
  ) hart (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(fatal),
      .i_read_valid(i_read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(i_read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(i_read_tag),
      .i_address(i_address),
      .o_read_valid(hart_read_valid),
      .i_read_ready(i_read_ready),
      .o_read_id(hart_read_id),
      .o_read_data(hart_read_data),
      .o_read_hi(hart_read_hi),
      .o_read_ctag(hart_read_ctag),
      .o_read_error(hart_read_error),
      .i_write_mask(i_write_mask),
      .i_write_data(i_write_data),
      .i_write_cap(rvy_write_cap),
      .i_write_hi(rvy_write_hi),
      .i_write_ctag(rvy_write_ctag),
      .i_write_atomic(i_write_atomic),
      .i_write_sc(i_write_sc),
      .i_write_zero(i_write_zero),
      .i_write_more(i_write_more),
      .i_next_same(i_next_same),
      .i_write_tag(i_write_tag),
      .o_write_done(),
      .o_write_inflight(),
      .o_store_ready(),
      .o_twin_push(),
      .o_twin_push_addr(),
      .o_pending_store(),
      .o_sc_write_pending(),
      .o_atomic_live(),
      .o_block_valid(),
      .o_block_addr(),
      .o_block_word_mask(),
      .i_atomic_protected(i_atomic_protected),
      .i_sc_valid(i_sc_valid),
      .o_sc_ready(),
      .i_sc_address(i_sc_address),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(i_sc_commit),
      .o_sc_result_valid(),
      .i_sc_result_ready(i_sc_result_ready),
      .o_sc_success(),
      .o_sc_error(),
      .o_sc_write_done(),
      .o_sc_write_tag(),
      .i_reservation_valid(i_reservation_valid),
      .i_reservation_addr(i_reservation_addr),
      .i_reservation_size(i_reservation_size),
      .i_maint_valid(i_maint_valid),
      .i_maint_line(i_maint_line),
      .i_maint_address(i_maint_address),
      .o_maint_done(),
      .o_cut_hold(),
      .o_cut_admit_valid(),
      .i_cut_admit_ready(i_cut_admit_ready),
      .i_cut_admit_clean(i_cut_admit_clean),
      .o_cut_address(),
      .o_cut_inval_valid(),
      .i_cut_inval_done(i_cut_inval_done),
      .o_cut_release(),
      .o_d_valid(l1d_d_valid),
      .i_d_ready(l1d_d_ready),
      .o_d(l1d_d),
      .i_p_valid(l1d_p_valid),
      .o_p_ready(l1d_p_ready),
      .i_p(home_p),
      .o_r_valid(l1d_r_valid),
      .i_r_ready(l1d_r_ready),
      .o_r(l1d_r),
      .o_r_key(l1d_r_key),
      .o_w_valid(l1d_w_valid),
      .i_w_ready(l1d_w_ready),
      .o_w(l1d_w),
      .i_wa_valid(l1d_wa_valid),
      .o_wa_ready(l1d_wa_ready),
      .i_wa(home_wa),
      .i_g_valid(l1d_g_valid),
      .o_g_ready(l1d_g_ready),
      .i_g(home_g),
      .o_c_valid(l1d_c_valid),
      .i_c_ready(l1d_c_ready),
      .o_c(l1d_c),
      .i_u_valid(l1d_u_valid),
      .o_u_ready(l1d_u_ready),
      .i_u(home_u),
      .o_probe_filter_events(),
      .o_perf_events(),
      .o_fatal(hart_fatal),
      .o_fatal_addr()
  );
  assign l1d_g_valid  = home_g_valid && home_g.q.src == 2'd0;
  assign l1d_u_valid  = home_u_valid && home_u.q.src == 2'd0;
  assign home_g_ready = home_g.q.src == 2'd2 ? dma_g_ready : l1d_g_ready;
  assign home_u_ready = home_u.q.src == 2'd2 ? dma_u_ready : l1d_u_ready;

  coherence_d_arbiter #(
      .WIDTH(AddrWidth + coherence_pkg::ChDBits),
      .PORTS(L1dMisses + 1)
  ) d_arbiter (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid({dma_d_valid, l1d_d_valid}),
      .o_ready({dma_d_ready, l1d_d_ready}),
      .i_payload({dma_d_q, l1d_d}),
      .o_valid(home_d_valid),
      .o_selected(),
      .i_service_stop(fatal),
      .i_ready(home_d_ready),
      .o_payload(home_d)
  );
  coherence_d_arbiter #(
      .WIDTH(AddrWidth + coherence_pkg::ChCBits),
      .PORTS(L1dMisses + 1),
      .HOLD_VALID(1)
  ) c_arbiter (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid({dma_c_valid, l1d_c_valid}),
      .o_ready({dma_c_ready, l1d_c_ready}),
      .i_payload({dma_c_q, l1d_c}),
      .o_valid(home_c_valid),
      .o_selected(),
      .i_service_stop(fatal),
      .i_ready(home_c_ready),
      .o_payload(home_c)
  );

  // Free-latency out-of-order memory responder with arbitrary response errors.
  logic mem_req_valid, mem_req_write;
  logic [4:0] mem_req_id;
  logic [31:0] mem_pend_q;
  logic [4:0] mem_resp_id;
  logic mem_resp_valid;
  always_comb begin
    mem_resp_id = 5'd0;
    for (int k = 0; k < 32; k++) begin
      logic [4:0] idx;
      idx = i_mem_resp_rot + 5'(k);
      if (mem_pend_q[idx]) mem_resp_id = idx;
    end
    mem_resp_valid = !rst && i_mem_resp_go && (|mem_pend_q);
  end
  always_ff @(posedge i_clk) begin
    if (rst) mem_pend_q <= 32'b0;
    else begin
      if (mem_req_valid && i_mem_req_ready) mem_pend_q[mem_req_id] <= 1'b1;
      if (mem_resp_valid) mem_pend_q[mem_resp_id] <= 1'b0;
    end
  end

  coherence_home_grant_formal #(
      .LINE_BYTES(64),
      .WAYS(1),
      .FILLS(2),
      .PREFETCH_RESERVE(0),
      .ULTRA(0),
      .PREFETCH_SLOTS(0),
      .FAST_TAG_LAUNCH(0),
      .COVER_MODE(0)
  ) foundation (
      .i_clk(i_clk),
      .i_case(3'b0),
      .i_endpoint(3'b0),
      .i_rst(rst),
      .i_stop(fatal),
      .i_d_valid(home_d_valid),
      .i_d(home_d),
      .i_p_ready(l1d_p_ready),
      .i_r_valid(l1d_r_valid),
      .i_r(l1d_r),
      .i_w_valid(l1d_w_valid),
      .i_w(l1d_w),
      .i_wa_ready(l1d_wa_ready),
      .i_g_ready(home_g_ready),
      .i_c_valid(home_c_valid),
      .i_c(home_c),
      .i_u_ready(home_u_ready),
      .i_mem_ready(i_mem_req_ready),
      .i_mem_valid(mem_resp_valid),
      .i_mem_id(mem_resp_id),
      .i_mem_error(i_mem_resp_error),
`ifdef FROST_RVY
      .i_mem_ctag(i_rvy_mem_resp_ctag),
`endif
      .i_mem_data(i_mem_resp_data)
  );
  assign home_d_ready = foundation.home.o_d_ready;
  assign l1d_p_valid = foundation.home.o_p_valid;
  assign home_p = foundation.home.o_p;
  assign l1d_r_ready = foundation.home.o_r_ready;
  assign l1d_w_ready = foundation.home.o_w_ready;
  assign l1d_wa_valid = foundation.home.o_wa_valid;
  assign home_wa = foundation.home.o_wa;
  assign home_g_valid = foundation.home.o_g_valid;
  assign home_g = foundation.home.o_g;
  assign home_c_ready = foundation.home.o_c_ready;
  assign home_u_valid = foundation.home.o_u_valid;
  assign home_u = foundation.home.o_u;
  assign mem_req_valid = foundation.home.o_mem_req_valid;
  assign mem_req_write = foundation.home.o_mem_req_write;
  assign mem_req_id = foundation.home.o_mem_req_id;
  wire [3:0] mem_req_ctag = foundation.home_mem_req_ctag;
  assign home_fatal = foundation.home.o_fatal;
  `include "coherence_l1d_home_properties.svh"
endmodule
