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

// Bounded composed check of the StoreConditional GrantM writeback-exclusion
// obligation in a general multi-endpoint, multi-way, multi-fill configuration
// with reads (ordinary/LR/AMO), zero/full-line stores, maintenance, stream
// prefetch, cut_admit_clean, DMAWrite/DMARead, and memory response errors.
module coherence_sc_wa_general_formal #(
    parameter int unsigned ADDR_BITS = 9
) (
    input logic i_clk,
    input logic [ADDR_BITS-1:0] i_cpu_addr,
    input logic i_read_req,
    input logic [2:0] i_read_id,
    input logic [1:0] i_read_kind,
    input logic [2:0] i_read_size,
    input logic i_read_ready,
    input logic i_store_req,
    input logic [7:0] i_store_mask,
    input logic i_write_zero_req,
    input logic i_write_more,
    input logic i_next_same,
    input logic i_atomic_write_req,
    input logic [7:0] i_atomic_write_mask,
    input logic i_atomic_protected_extra,
    input logic i_sc_req,
    input logic [ADDR_BITS-1:0] i_sc_addr,
    input logic [2:0] i_sc_size,
    input logic i_sc_commit_req,
    input logic i_sc_result_ready,
    input logic i_res_valid,
    input logic [ADDR_BITS-1:0] i_res_addr,
    input logic [2:0] i_res_size,
    input logic i_maint_req,
    input logic i_maint_line,
    input logic [ADDR_BITS-1:0] i_maint_addr,
    input logic i_cut_admit_ready,
    input logic i_cut_admit_clean,
    input logic i_cut_inval_done,
    input logic i_dma_req,
    input logic i_dma_write,
    input logic [ADDR_BITS-1:5] i_dma_sector,
    input logic i_dma_g_ready,
    input logic i_dma_c_valid,
    input logic i_dma_u_ready,
    input logic i_mem_req_ready,
    input logic i_mem_resp_go,
    input logic [4:0] i_mem_resp_rot,
    input logic i_mem_resp_error
);
  localparam int unsigned AddrWidth = 32;
  localparam int unsigned LineBytes = 64;
  localparam int unsigned L1dMisses = 2;
  `FROST_COHERENCE_TYPES(AddrWidth)

  logic past_q = 1'b0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1'b1;

  logic store_credit_q;
  logic hart_fatal, home_fatal;
  wire fatal = hart_fatal || home_fatal;
  wire hart_active = !rst && !fatal;

  logic o_read_valid, o_read_error;
  logic [2:0] o_read_id;
  logic o_write_done, o_write_inflight, o_store_ready, o_pending_store;
  logic o_sc_write_pending, o_atomic_live, o_sc_ready, o_sc_result_valid, o_sc_success, o_sc_error;
  logic o_sc_write_done, o_maint_done;

  wire atomic_q = hart.atomic_q;
  wire atomic_sc_q = hart.atomic_sc_q;
  wire atomic_granted_q = hart.atomic_granted_q;
  wire atomic_written_q = hart.atomic_written_q;
  wire atomic_write_q = hart.atomic_write_q;
  wire sc_committed_q = hart.sc_committed_q;
  wire amo_waiting = hart.amo_waiting;
  wire [AddrWidth-1:0] atomic_addr_q = hart.atomic_addr_q;
  wire [2:0] atomic_size_q = hart.atomic_size_q;
  wire [1:0] atomic_tag_q = hart.atomic_tag_q;

  // Legal maintenance handshake (hold line/address stable while active).
  logic maint_live_q, maint_line_q;
  logic [AddrWidth-1:0] maint_addr_q;
  wire maint_start = hart_active && !maint_live_q && i_maint_req &&
      !atomic_q && !amo_waiting && !o_pending_store;
  wire maint_valid = maint_live_q || maint_start;
  wire maint_line = maint_live_q ? maint_line_q : i_maint_line;
  wire [AddrWidth-1:0] maint_addr = maint_live_q ? maint_addr_q :
      {{(AddrWidth - ADDR_BITS) {1'b0}}, i_maint_addr[ADDR_BITS-1:5], 5'b0};

  // Legal read ID tracking.
  logic [7:0] rd_busy_q;

  wire [AddrWidth-1:0] full_cpu_addr = {{(AddrWidth - ADDR_BITS) {1'b0}}, i_cpu_addr};
  wire [AddrWidth-1:0] full_sc_addr = {{(AddrWidth - ADDR_BITS) {1'b0}}, i_sc_addr};
  wire [AddrWidth-1:0] full_res_addr = {{(AddrWidth - ADDR_BITS) {1'b0}}, i_res_addr};

  wire sc_valid = hart_active && i_sc_req && !atomic_q && !amo_waiting && !maint_valid;
  wire sc_fire = sc_valid && o_sc_ready;

  wire atomic_write_ok = hart_active && i_atomic_write_req && (|i_atomic_write_mask) &&
      atomic_q && atomic_granted_q && !atomic_written_q && !atomic_write_q &&
      (!atomic_sc_q || sc_committed_q);

  wire ordinary_store_ok = hart_active && !atomic_write_ok && !sc_fire && !maint_valid &&
      i_store_req && store_credit_q && !atomic_q && !amo_waiting && (|i_store_mask);

  wire do_write_zero = ordinary_store_ok && i_write_zero_req && (full_cpu_addr[5:0] == 6'b0);
  wire [7:0] write_mask = atomic_write_ok ? i_atomic_write_mask :
      do_write_zero ? 8'hff : ordinary_store_ok ? i_store_mask : 8'h0;
  wire write_atomic = atomic_write_ok;
  wire write_sc = atomic_write_ok && atomic_sc_q;
  wire write_more = ordinary_store_ok && !do_write_zero && i_write_more;
  wire next_same = ordinary_store_ok && !do_write_zero && i_next_same;
  wire [1:0] write_tag = atomic_write_ok ? atomic_tag_q : 2'b0;

  wire read_valid = hart_active && !atomic_write_ok && !ordinary_store_ok && !sc_fire &&
      !maint_valid && i_read_req && !rd_busy_q[i_read_id];
  wire [1:0] read_kind = ((i_read_kind <= 2'd2) && !atomic_q && !amo_waiting &&
      (rd_busy_q == 8'b0)) ? i_read_kind : 2'd0;

  wire [AddrWidth-1:0] cpu_address = atomic_write_ok ? atomic_addr_q : full_cpu_addr;
  wire sc_commit = hart_active && i_sc_commit_req && atomic_q && atomic_sc_q && atomic_granted_q;
  wire sc_hold_res = atomic_q && atomic_sc_q && atomic_granted_q && !atomic_written_q;
  wire res_valid = sc_hold_res ? 1'b1 : i_res_valid;
  wire [AddrWidth-1:0] res_addr = sc_hold_res ? atomic_addr_q : full_res_addr;
  wire [2:0] res_size = sc_hold_res ? atomic_size_q : i_res_size;
  wire atomic_protected = atomic_q ||
      (hart.request_live && hart.acquisition_q.opcode == coherence_pkg::Atomic) ||
      i_atomic_protected_extra;

  always_ff @(posedge i_clk) begin
    if (rst) begin
      store_credit_q <= 1'b0;
      rd_busy_q <= 8'b0;
      maint_live_q <= 1'b0;
      maint_line_q <= 1'b0;
      maint_addr_q <= '0;
    end else begin
      store_credit_q <= o_store_ready;
      if (o_read_valid && i_read_ready) rd_busy_q[o_read_id] <= 1'b0;
      if (read_valid) rd_busy_q[i_read_id] <= 1'b1;
      if (maint_start && !o_maint_done) begin
        maint_live_q <= 1'b1;
        maint_line_q <= i_maint_line;
        maint_addr_q <= {{(AddrWidth - ADDR_BITS) {1'b0}}, i_maint_addr[ADDR_BITS-1:5], 5'b0};
      end else if (o_maint_done) begin
        maint_live_q <= 1'b0;
      end
    end
  end

  logic [L1dMisses-1:0] l1d_d_valid, l1d_d_ready, l1d_c_valid, l1d_c_ready;
  logic [L1dMisses-1:0][AddrWidth+311:0] l1d_d;
  logic [L1dMisses-1:0][ AddrWidth+17:0] l1d_c;
  logic l1d_p_valid, l1d_p_ready, l1d_r_valid, l1d_r_ready;
  logic l1d_w_valid, l1d_w_ready, l1d_wa_valid, l1d_wa_ready;
  logic l1d_g_valid, l1d_g_ready, l1d_u_valid, l1d_u_ready;
  logic [AddrWidth+29:0] home_p;
  logic [AddrWidth+274:0] l1d_r;
  logic [coherence_pkg::HomeResults-1:0][AddrWidth:0] l1d_r_key;
  logic [AddrWidth+259:0] l1d_w;
  logic [AddrWidth+10:0] home_wa;
  logic home_d_valid, home_d_ready, home_c_valid, home_c_ready;
  logic home_g_valid, home_g_ready, home_u_valid, home_u_ready;
  logic [AddrWidth+311:0] home_d;
  logic [AddrWidth+17:0] home_c;
  coh_g_t home_g;
  coh_u_t home_u;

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
          dma_d_q.addr <= {{(AddrWidth - ADDR_BITS) {1'b0}}, i_dma_sector, 5'b0};
          dma_d_q.size <= 3'd5;
          dma_d_q.mask <= i_dma_write ? 32'hffff_ffff : 32'b0;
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
      .ADDR_WIDTH(AddrWidth),
      .CACHE_BYTES(256),
      .WAYS(4),
      .TAG_BITS(2),
      .MISSES(L1dMisses),
      .HOME_CACHE_BYTES(512),
      .HOME_WAYS(4),
      .HOME_LINE_BYTES(LineBytes),
      .ZERO_LINE(1'b1),
      .FULL_LINE(1'b1),
      .STREAM_PREFETCH(1'b1),
      .WITHDRAW_ABSORBED_W(1'b0)
  ) hart (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(fatal),
      .i_read_valid(read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(2'b0),
      .i_address(cpu_address),
      .o_read_valid(o_read_valid),
      .i_read_ready(i_read_ready),
      .o_read_id(o_read_id),
      .o_read_data(),
      .o_read_error(o_read_error),
      .i_write_mask(write_mask),
      .i_write_data(64'b0),
      .i_write_atomic(write_atomic),
      .i_write_sc(write_sc),
      .i_write_zero(do_write_zero),
      .i_write_more(write_more),
      .i_next_same(next_same),
      .i_write_tag(write_tag),
      .o_write_done(o_write_done),
      .o_write_inflight(o_write_inflight),
      .o_store_ready(o_store_ready),
      .o_twin_push(),
      .o_twin_push_addr(),
      .o_pending_store(o_pending_store),
      .o_sc_write_pending(o_sc_write_pending),
      .o_atomic_live(o_atomic_live),
      .o_block_valid(),
      .o_block_addr(),
      .o_block_word_mask(),
      .i_atomic_protected(atomic_protected),
      .i_sc_valid(sc_valid),
      .o_sc_ready(o_sc_ready),
      .i_sc_address(full_sc_addr),
      .i_sc_size(i_sc_size),
      .i_sc_tag(2'b0),
      .i_sc_commit(sc_commit),
      .o_sc_result_valid(o_sc_result_valid),
      .i_sc_result_ready(i_sc_result_ready),
      .o_sc_success(o_sc_success),
      .o_sc_error(o_sc_error),
      .o_sc_write_done(o_sc_write_done),
      .o_sc_write_tag(),
      .i_reservation_valid(res_valid),
      .i_reservation_addr(res_addr),
      .i_reservation_size(res_size),
      .i_maint_valid(maint_valid),
      .i_maint_line(maint_line),
      .i_maint_address(maint_addr),
      .o_maint_done(o_maint_done),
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
      .WIDTH(AddrWidth + 312),
      .PORTS(L1dMisses + 1)
  ) d_arbiter (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid({dma_d_valid, l1d_d_valid}),
      .o_ready({dma_d_ready, l1d_d_ready}),
      .i_payload({dma_d_q, l1d_d}),
      .o_valid(home_d_valid),
      .o_selected(),
      .i_ready(home_d_ready),
      .o_payload(home_d)
  );
  coherence_d_arbiter #(
      .WIDTH(AddrWidth + 18),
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
      if (mem_resp_valid) mem_pend_q[mem_resp_id] <= 1'b0;
      if (mem_req_valid && i_mem_req_ready) mem_pend_q[mem_req_id] <= 1'b1;
    end
  end

  coherence_home #(
      .ADDR_WIDTH(AddrWidth),
      .LINE_BYTES(LineBytes),
      .CACHE_BYTES(512),
      .WAYS(4),
      .NUM_WB(2),
      .COMPLETIONS(4),
      .RESULTS(2),
      .FILLS(2),
      .PREFETCH_RESERVE(0),
      .PREFETCH_SLOTS(1),
      .ULTRA(1'b0),
      .PARALLEL_READ(1'b0)
  ) home (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(fatal),
      .i_d_valid(home_d_valid),
      .o_d_ready(home_d_ready),
      .i_d(home_d),
      .i_fast_valid(1'b0),
      .o_fast_ready(),
      .i_fast_d('0),
      .o_p_valid(l1d_p_valid),
      .i_p_ready(l1d_p_ready),
      .o_p(home_p),
      .i_r_valid(l1d_r_valid),
      .o_r_ready(l1d_r_ready),
      .i_r(l1d_r),
      .i_r_key(l1d_r_key[1:0]),
      .i_w_valid(l1d_w_valid),
      .o_w_ready(l1d_w_ready),
      .i_w(l1d_w),
      .o_wa_valid(l1d_wa_valid),
      .i_wa_ready(l1d_wa_ready),
      .o_wa(home_wa),
      .o_g_valid(home_g_valid),
      .i_g_ready(home_g_ready),
      .o_g(home_g),
      .i_c_valid(home_c_valid),
      .o_c_ready(home_c_ready),
      .i_c(home_c),
      .o_u_valid(home_u_valid),
      .i_u_ready(home_u_ready),
      .o_u(home_u),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(mem_req_valid),
      .i_mem_req_ready(i_mem_req_ready),
      .o_mem_req_write(mem_req_write),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(mem_req_id),
      .i_mem_resp_valid(mem_resp_valid),
      .i_mem_resp_id(mem_resp_id),
      .i_mem_resp_data('0),
      .i_mem_resp_error(i_mem_resp_error),
      .o_perf_events(),
      .o_write_perf_events(),
      .o_fatal(home_fatal),
      .o_fatal_addr()
  );

  wire sc_ep0_grantm = !rst && l1d_g_valid && hart.ep_g_ready[0] &&
      !home_g.error &&
      (hart.acquisition_q.opcode == coherence_pkg::StoreConditional) &&
      (home_g.opcode == coherence_pkg::GrantM);
  wire wb0_same_grant = hart.wb_live[0] &&
      (hart.wb_addr[0][AddrWidth-1:5] == home_g.addr[AddrWidth-1:5]);
  wire wb1_same_grant = hart.wb_live[1] &&
      (hart.wb_addr[1][AddrWidth-1:5] == home_g.addr[AddrWidth-1:5]);

`ifdef SC_WA_OVERLAP
  `include "coherence_sc_wa_overlap.svh"
`endif

  logic read_seen_q, zero_seen_q, dma_wr_seen_q, err_seen_q, multi_ep_seen_q;
  logic lr_amo_seen_q, maint_seen_q, full_line_hint_seen_q;

  // Remember only stalls during the current SC and invalidations
  // accepted from the DMA write that is still in progress at GrantM.
  coh_p_t probe;
  assign probe = home_p;
  wire dma_probe = dma_phase_q == DmaWaitG && dma_d_q.opcode == coherence_pkg::DMAWrite &&
      l1d_p_valid && l1d_p_ready && probe.addr == dma_d_q.addr &&
      probe.requester == 2'd2 && probe.opcode == coherence_pkg::ProbeInvalidate;
  wire stalled = (mem_req_valid && !i_mem_req_ready) || (o_read_valid && !i_read_ready) ||
      (dma_g_hit && !dma_g_ready) || (dma_u_hit && !dma_u_ready);
  logic sc_stall_q, dma_probe_q;
  always_ff @(posedge i_clk) begin
    if (rst || (!sc_fire && !(atomic_q && atomic_sc_q))) begin
      sc_stall_q  <= 1'b0;
      dma_probe_q <= 1'b0;
    end else begin
      sc_stall_q  <= stalled || (!sc_fire && sc_stall_q);
      dma_probe_q <= dma_probe || (!sc_fire && dma_phase_q != DmaIdle && dma_probe_q);
    end
  end

  always_ff @(posedge i_clk) begin
    if (rst) begin
      read_seen_q <= 1'b0;
      zero_seen_q <= 1'b0;
      dma_wr_seen_q <= 1'b0;
      err_seen_q <= 1'b0;
      multi_ep_seen_q <= 1'b0;
      lr_amo_seen_q <= 1'b0;
      maint_seen_q <= 1'b0;
      full_line_hint_seen_q <= 1'b0;
    end else begin
      if (read_valid) read_seen_q <= 1'b1;
      if (read_valid && (read_kind != 2'd0)) lr_amo_seen_q <= 1'b1;
      if (do_write_zero) zero_seen_q <= 1'b1;
      if (maint_valid) maint_seen_q <= 1'b1;
      if (ordinary_store_ok && (write_more || next_same)) full_line_hint_seen_q <= 1'b1;
      if (dma_d_valid && dma_d_ready && dma_d_q.opcode == coherence_pkg::DMAWrite)
        dma_wr_seen_q <= 1'b1;
      if (mem_resp_valid && i_mem_resp_error) err_seen_q <= 1'b1;
      if (&hart.live) multi_ep_seen_q <= 1'b1;
      if (sc_ep0_grantm) begin
        p_gen_sc_grantm_no_wb0 : assert (!wb0_same_grant);
        p_gen_sc_grantm_no_wb1 : assert (!wb1_same_grant);
      end
      // Two results precede two fill clients. The put slots start at four.
      p_gen_engine_put_token_excl :
      assert (!(home.array_response && home.decision_engine &&
                (home.array_token_onehot[2] || home.array_token_onehot[3])));
      p_gen_engine_put_slot_excl :
      assert (!(home.array_response && home.decision_engine && |home.array_token_onehot[7:4]));
      c_gen_sc_grantm : cover (sc_ep0_grantm);
      c_gen_multi_ep_read_zero : cover (multi_ep_seen_q && read_seen_q && zero_seen_q);
      c_gen_sc_dma_write_probe :
      cover (sc_ep0_grantm && atomic_q && atomic_sc_q && dma_probe_q &&
             dma_phase_q != DmaIdle && dma_d_q.opcode == coherence_pkg::DMAWrite);
      c_gen_sc_with_mem_error : cover (sc_ep0_grantm && err_seen_q && dma_wr_seen_q);
      c_gen_sc_with_lr_amo : cover (sc_ep0_grantm && lr_amo_seen_q);
      c_gen_sc_with_maint : cover (sc_ep0_grantm && maint_seen_q);
      c_gen_multi_ep_full_line_hints :
      cover (multi_ep_seen_q && full_line_hint_seen_q && !o_pending_store);
      c_gen_sc_with_backpressure : cover (sc_ep0_grantm && atomic_q && atomic_sc_q && sc_stall_q);
    end
  end
endmodule

// Primary-input witness wrapper for sc_wa_general_cover. Drives only the
// external input ports of coherence_sc_wa_general_formal with no internal
// shortcuts, so every witness trace is a valid trace of sc_wa_general_bmc.
module coherence_sc_wa_general_cover_wrapper #(
    parameter int unsigned ADDR_BITS = 9
) (
    input logic i_clk,
    input logic [2:0] i_mode_sel,
    input logic i_sc_req,
    input logic i_mem_resp_error
);
  // Latched scenario selector drives only external top-level ports of
  // coherence_sc_wa_general_formal across ordinary/write-zero, LR/AMO,
  // maintenance, full-line hints, and active backpressure scenarios. The
  // backpressure scenario stalls one channel in each phase of a four-cycle
  // rotation, phased so that a stalled channel meets a presented message
  // within the cover's depth.
  logic [5:0] cyc_q = 6'd0;
  logic [2:0] mode_sel_q = 3'd0;
  always_ff @(posedge i_clk) begin
    if (cyc_q == 6'd0) mode_sel_q <= i_mode_sel;
    if (cyc_q != 6'd63) cyc_q <= cyc_q + 6'd1;
  end

  wire mode_lr = (mode_sel_q == 3'd1);
  wire mode_maint = (mode_sel_q == 3'd2);
  wire mode_hints = (mode_sel_q == 3'd3);
  wire mode_bp = (mode_sel_q == 3'd4);

  coherence_sc_wa_general_formal #(
      .ADDR_BITS(ADDR_BITS)
  ) dut (
      .i_clk(i_clk),
      .i_cpu_addr((cyc_q == 6'd2 && !mode_hints) || (mode_hints && (cyc_q == 6'd3)) ? 9'h080 :
                  (mode_hints && (cyc_q == 6'd6)) ? 9'h048 : 9'h040),
      .i_read_req(mode_hints ? (cyc_q == 6'd3) : (!mode_maint && (cyc_q == 6'd2))),
      .i_read_id(3'd0),
      .i_read_kind(mode_lr ? 2'd1 : 2'd0),
      .i_read_size(3'd3),
      .i_read_ready(!mode_bp || (cyc_q[1:0] != 2'd1)),
      .i_store_req(mode_hints ? ((cyc_q == 6'd2) || (cyc_q == 6'd6)) :
                   (!mode_maint && (cyc_q == 6'd3))),
      .i_store_mask(8'hff),
      .i_write_zero_req(!mode_hints),
      .i_write_more(mode_hints && (cyc_q == 6'd2)),
      .i_next_same(mode_hints && (cyc_q == 6'd2)),
      .i_atomic_write_req(1'b1),
      .i_atomic_write_mask(8'hff),
      .i_atomic_protected_extra(1'b1),
      .i_sc_req(i_sc_req),
      .i_sc_addr(9'h000),
      .i_sc_size(3'd3),
      .i_sc_commit_req(1'b1),
      .i_sc_result_ready(1'b1),
      .i_res_valid(1'b1),
      .i_res_addr(9'h000),
      .i_res_size(3'd3),
      .i_maint_req(mode_maint && (cyc_q == 6'd1)),
      .i_maint_line(mode_maint),
      .i_maint_addr(9'h000),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b1),
      .i_cut_inval_done(1'b1),
      .i_dma_req(!mode_maint && !mode_hints && (cyc_q == 6'd6)),
      .i_dma_write(1'b1),
      .i_dma_sector(4'h8),
      .i_dma_g_ready(!mode_bp || (cyc_q[1:0] != 2'd2)),
      .i_dma_c_valid(1'b0),
      .i_dma_u_ready(!mode_bp || (cyc_q[1:0] != 2'd3)),
      .i_mem_req_ready(!mode_bp || (cyc_q[1:0] != 2'd0)),
      .i_mem_resp_go(1'b1),
      .i_mem_resp_rot(5'd0),
      .i_mem_resp_error(i_mem_resp_error)
  );
endmodule
