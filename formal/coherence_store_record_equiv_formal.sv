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

// Compare live records and service outputs under the access and push
// restrictions below. Readiness can differ starting with the fourth push.
// This unbounded check complements the 14-frame L1D miter below. In
// coherence_store_boundary.sby the deep tasks run on four store records under
// the three/four-store harness envelope, while eight records are checked
// directly to 70, 80 and 85 frames and covered to 120.
module coherence_store_buffer_equiv_formal #(
    parameter int unsigned MAX_PUSHES = 3,
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned TAG_BITS   = 7,
    parameter int unsigned EP_BITS    = 3
) (
    input logic i_clk,
    input logic i_push,
    input logic [ADDR_WIDTH-1:0] i_addr,
    input logic [63:0] i_data,
    input logic [7:0] i_mask,
    input logic [TAG_BITS-1:0] i_tag,
    input logic i_pop,
    input logic i_seal,
    input logic [1:0] i_seal_index,
    input logic i_acquire,
    input logic [1:0] i_acquire_index,
    input logic [EP_BITS-1:0] i_acquire_ep,
    input logic i_acquire_pair,
    input logic i_merge_claim,
    input logic i_head_miss,
    input logic [1:0] i_read_index
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  logic past_q = 1'b0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1'b1;

  logic [2:0] push_count_q = 3'd0;
  logic [2:0] alloc_count_q = 3'd0;
  logic [2:0] pop_count_q = 3'd0;

  logic ready4, done4, combined4, twin_pend4, twin_alloc4;
  logic [2:0] count4;
  logic [1:0] head4, next4, twin_idx4;
  logic [3:0] valid4, sealed4, acq4, zero4, twin4, full4, upper4;
  logic [3:0][ADDR_WIDTH-1:0] addr4;
  logic [3:0][7:0] words4;
  logic [3:0][5:0] contrib4;
  logic [3:0][EP_BITS-1:0] ep4;
  logic [255:0] head_data4;
  logic [31:0] head_mask4, read_mask4;
  logic [  TAG_BITS-1:0] head_tag4;
  logic [ADDR_WIDTH-1:0] twin_addr4;

  logic ready8, done8, combined8, twin_pend8, twin_alloc8;
  logic [3:0] count8;
  logic [2:0] head8, next8, twin_idx8;
  logic [7:0] valid8, sealed8, acq8, zero8, twin8, full8, upper8;
  logic [7:0][ADDR_WIDTH-1:0] addr8;
  logic [7:0][7:0] words8;
  logic [7:0][5:0] contrib8;
  logic [7:0][EP_BITS-1:0] ep8;
  logic [255:0] head_data8;
  logic [31:0] head_mask8, read_mask8;
  logic [  TAG_BITS-1:0] head_tag8;
  logic [ADDR_WIDTH-1:0] twin_addr8;

  coherence_store_buffer #(
      .ZERO_LINE(1'b1),
      .FULL_LINE(1'b1),
      .RECORDS(4),
      .ADDR_WIDTH(ADDR_WIDTH),
      .TAG_BITS(TAG_BITS),
      .EP_BITS(EP_BITS)
  ) u4 (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_push(i_push),
      .i_addr(i_addr),
      .i_data(i_data),
      .i_mask(i_mask),
      .i_zero(1'b0),
      .i_tag(i_tag),
      .i_pop(i_pop),
      .i_seal(i_seal),
      .i_seal_index(i_seal_index),
      .i_acquire(i_acquire),
      .i_acquire_index(i_acquire_index),
      .i_acquire_ep(i_acquire_ep),
      .i_acquire_pair(i_acquire_pair),
      .i_merge_claim(i_merge_claim),
      .i_head_miss(i_head_miss),
      .i_read_index(i_read_index),
      .o_ready(ready4),
      .o_done(done4),
      .o_combined(combined4),
      .o_count(count4),
      .o_head(head4),
      .o_next(next4),
      .o_valid(valid4),
      .o_sealed(sealed4),
      .o_acquired(acq4),
      .o_addr(addr4),
      .o_block_word_mask(words4),
      .o_head_data(head_data4),
      .o_head_mask(head_mask4),
      .o_read_mask(read_mask4),
      .o_head_tag(head_tag4),
      .o_contributors(contrib4),
      .o_ep(ep4),
      .o_zero(zero4),
      .o_twin(twin4),
      .o_full(full4),
      .o_upper(upper4),
      .o_twin_pending(twin_pend4),
      .o_twin_alloc(twin_alloc4),
      .o_twin_index(twin_idx4),
      .o_twin_addr(twin_addr4)
  );

  coherence_store_buffer #(
      .ZERO_LINE(1'b1),
      .FULL_LINE(1'b1),
      .RECORDS(8),
      .ADDR_WIDTH(ADDR_WIDTH),
      .TAG_BITS(TAG_BITS),
      .EP_BITS(EP_BITS)
  ) u8 (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_push(i_push),
      .i_addr(i_addr),
      .i_data(i_data),
      .i_mask(i_mask),
      .i_zero(1'b0),
      .i_tag(i_tag),
      .i_pop(i_pop),
      .i_seal(i_seal),
      .i_seal_index({1'b0, i_seal_index}),
      .i_acquire(i_acquire),
      .i_acquire_index({1'b0, i_acquire_index}),
      .i_acquire_ep(i_acquire_ep),
      .i_acquire_pair(i_acquire_pair),
      .i_merge_claim(i_merge_claim),
      .i_head_miss(i_head_miss),
      .i_read_index({1'b0, i_read_index}),
      .o_ready(ready8),
      .o_done(done8),
      .o_combined(combined8),
      .o_count(count8),
      .o_head(head8),
      .o_next(next8),
      .o_valid(valid8),
      .o_sealed(sealed8),
      .o_acquired(acq8),
      .o_addr(addr8),
      .o_block_word_mask(words8),
      .o_head_data(head_data8),
      .o_head_mask(head_mask8),
      .o_read_mask(read_mask8),
      .o_head_tag(head_tag8),
      .o_contributors(contrib8),
      .o_ep(ep8),
      .o_zero(zero8),
      .o_twin(twin8),
      .o_full(full8),
      .o_upper(upper8),
      .o_twin_pending(twin_pend8),
      .o_twin_alloc(twin_alloc8),
      .o_twin_index(twin_idx8),
      .o_twin_addr(twin_addr8)
  );

  // Interface envelope: at most MAX_PUSHES non-zero stores, valid pop/acquire/seal
  // only on occupied records, and no pair acquisition wrapping to slot 0.
  // The idle read selector can still point to a previously popped row.
  always_comb begin
    if (!rst) begin
      assume (push_count_q <= 3'(MAX_PUSHES));
      if (push_count_q >= 3'(MAX_PUSHES)) assume (!i_push);
      if (i_pop) assume (count4 != 3'd0);
      if (i_seal) assume (valid4[i_seal_index]);
      if (i_acquire) begin
        assume (valid4[i_acquire_index]);
        if (i_acquire_pair) assume (i_acquire_index != 2'd3);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (rst) begin
      push_count_q  <= 3'd0;
      alloc_count_q <= 3'd0;
      pop_count_q   <= 3'd0;
    end else begin
      if (i_push) push_count_q <= push_count_q + 3'd1;
      if (i_push && !combined4) alloc_count_q <= alloc_count_q + 3'd1;
      if (i_pop) pop_count_q <= pop_count_q + 3'd1;
    end
  end

  // The fourth push can expose different credit for a fifth. With
  // three records still present, slots 1 and 2 are the last two
  // allocations. A page change between them rules out a line run.
  // A miss on the preceding edge also rules out quiet credit.
  if (MAX_PUSHES == 4) begin : gen_fourth_credit
    always @(posedge i_clk) begin
      if (!rst && count4 == 3 && i_push && !i_merge_claim &&
          addr4[1][ADDR_WIDTH-1:12] != addr4[2][ADDR_WIDTH-1:12] &&
          $past(
              !rst && i_head_miss
          ))
        p_no_deep_credit : assert (!ready4 && !ready8);
    end
  end

  // Inductive lockstep invariant + output equivalence.
  always_ff @(posedge i_clk) begin
    if (!rst) begin
      // Ghost counter invariants
      p_inv_alloc_le_push : assert (alloc_count_q <= push_count_q);
      p_inv_pop_le_alloc : assert (pop_count_q <= alloc_count_q);
      p_inv_count_exact : assert (count4 == alloc_count_q - pop_count_q);
      p_inv_head_exact : assert (head8 == pop_count_q);
      p_inv_next_exact : assert (next8 == alloc_count_q);
      p_inv_head_mod : assert (head4 == head8[1:0]);
      p_inv_next_mod : assert (next4 == next8[1:0]);
      p_inv_count_eq : assert (count8 == {1'b0, count4});
      p_inv_no_twin : assert (!twin_pend4 && !twin_pend8 && !twin_alloc4 && !twin_alloc8);
      p_inv_zero_empty : assert (zero4 == 4'b0 && zero8 == 8'b0);
      p_inv_upper_slot0 : assert (!upper4[0] && !upper8[0]);
      p_inv_high_slots_empty :
      assert (
          valid8[7:4] == 4'b0 &&
          sealed8[7:4] == 4'b0 &&
          acq8[7:4] == 4'b0 &&
          twin8[7:4] == 4'b0 &&
          full8[7:4] == 4'b0 &&
          upper8[7:4] == 4'b0
      );
      p_inv_slot_range :
      assert (
          (valid4[0] == (pop_count_q <= 3'd0 && alloc_count_q > 3'd0)) &&
          (valid4[1] == (pop_count_q <= 3'd1 && alloc_count_q > 3'd1)) &&
          (valid4[2] == (pop_count_q <= 3'd2 && alloc_count_q > 3'd2)) &&
          (valid4[3] == (pop_count_q <= 3'd3 && alloc_count_q > 3'd3))
      );
      p_inv_low_meta_eq :
      assert (
          valid4 == valid8[3:0] &&
          sealed4 == sealed8[3:0] &&
          acq4 == acq8[3:0] &&
          twin4 == twin8[3:0] &&
          full4 == full8[3:0] &&
          upper4 == upper8[3:0]
      );
      for (int s = 0; s < 4; s++) begin
        if (valid4[s]) begin
          assert (addr4[s] == addr8[s] && contrib4[s] == contrib8[s] &&
                  ep4[s] == ep8[s] && words4[s] == words8[s]);
        end
      end
      // Output equivalence
      p_out_done_eq : assert (done4 == done8);
      p_out_combined_eq : assert (combined4 == combined8);
      if (count4 != 3'd0) begin
        p_out_head_meta_eq :
        assert (head_mask4 == head_mask8 && head_tag4 == head_tag8 &&
                (!valid4[i_read_index] || read_mask4 == read_mask8));
        for (int b = 0; b < 32; b++) begin
          if (head_mask4[b]) assert (head_data4[8*b+:8] == head_data8[8*b+:8]);
        end
      end
      // Readiness matches whenever another store can still arrive (push_count < 4
      // and not currently executing the 4th push). For MAX_PUSHES=3 this holds
      // unconditionally on every cycle.
      if (MAX_PUSHES <= 3 || (push_count_q < 3'd4 && !(push_count_q == 3'd3 && i_push))) begin
        p_out_ready_eq : assert (ready4 == ready8);
      end
    end
  end
endmodule

// Bounded equivalence miter of two full coherence_l1d instances matching
// coherence_store_boundary's geometry: STORE_RECORDS=4/STREAM_COUNT=1 vs
// STORE_RECORDS=8/STREAM_COUNT=4 under free non-zero inputs with at most
// MAX_PUSHES ordinary stores.
// verilog_lint: waive module-filename
module coherence_l1d_record_equiv_formal #(
    parameter int unsigned MAX_PUSHES  = 3,
    parameter int unsigned CACHE_BYTES = 64,
    parameter int unsigned MISSES      = 1,
    parameter int unsigned ADDR_WIDTH  = 32,
    parameter int unsigned TAG_BITS    = 7
) (
    input logic i_clk,
    input logic i_read_valid,
    input logic [2:0] i_read_id,
    input logic [1:0] i_read_kind,
    input logic [2:0] i_read_size,
    input logic [TAG_BITS-1:0] i_read_tag,
    input logic [ADDR_WIDTH-1:0] i_address,
    input logic i_read_ready,
    input logic [7:0] i_write_mask,
    input logic [63:0] i_write_data,
    input logic i_write_atomic,
    input logic i_write_sc,
    input logic i_write_more,
    input logic i_next_same,
    input logic [TAG_BITS-1:0] i_write_tag,
    input logic i_atomic_protected,
    input logic i_sc_valid,
    input logic [ADDR_WIDTH-1:0] i_sc_address,
    input logic [2:0] i_sc_size,
    input logic [TAG_BITS-1:0] i_sc_tag,
    input logic i_sc_commit,
    input logic i_sc_result_ready,
    input logic i_reservation_valid,
    input logic [ADDR_WIDTH-1:0] i_reservation_addr,
    input logic [2:0] i_reservation_size,
    input logic i_cut_admit_ready,
    input logic i_cut_admit_clean,
    input logic i_cut_inval_done,
    input logic [MISSES-1:0] i_d_ready,
    input logic i_p_valid,
    input logic [ADDR_WIDTH+29:0] i_p,
    input logic i_r_ready,
    input logic i_w_ready,
    input logic i_wa_valid,
    input logic [ADDR_WIDTH+10:0] i_wa,
    input logic i_g_valid,
    input logic [ADDR_WIDTH+274:0] i_g,
    input logic [MISSES-1:0] i_c_ready,
    input logic i_u_valid,
    input logic [ADDR_WIDTH+14:0] i_u
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  logic past_q = 1'b0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1'b1;

  // Outputs of u4 (STORE_RECORDS=4, STREAM_COUNT=1)
  logic read_valid4, read_error4, write_done4, write_inflight4, store_ready4;
  logic twin_push4, pending_store4, sc_write_pending4, atomic_live4;
  logic sc_ready4, sc_result_valid4, sc_success4, sc_error4, sc_write_done4;
  logic maint_done4, cut_hold4, cut_admit_valid4, cut_inval_valid4, cut_release4;
  logic p_ready4, r_valid4, w_valid4, wa_ready4, g_ready4, u_ready4, fatal4;
  logic [ 2:0] read_id4;
  logic [63:0] read_data4;
  logic [ADDR_WIDTH-1:0] twin_push_addr4, cut_address4, fatal_addr4;
  logic [3:0] block_valid4;
  logic [3:0][ADDR_WIDTH-1:0] block_addr4;
  logic [3:0][7:0] block_words4;
  logic [TAG_BITS-1:0] sc_write_tag4;
  logic [MISSES-1:0] d_valid4, c_valid4;
  logic [MISSES-1:0][ADDR_WIDTH+311:0] d4;
  logic [MISSES-1:0][ADDR_WIDTH+17:0] c4;
  logic [ADDR_WIDTH+274:0] r4;
  logic [ADDR_WIDTH+259:0] w4;
  cache_perf_pkg::cache_instance_perf_events_t perf4;

  wire ordinary_write = |i_write_mask && !atomic_live4;
  logic [2:0] push_count_q = 3'd0;
  always_comb begin
    if (!rst) begin
      if (push_count_q >= 3'(MAX_PUSHES)) assume (!ordinary_write);
    end
  end
  always_ff @(posedge i_clk) begin
    if (rst) push_count_q <= 3'd0;
    else if (ordinary_write && push_count_q < 3'd7) push_count_q <= push_count_q + 3'd1;
  end

  // Outputs of u8 (STORE_RECORDS=8, STREAM_COUNT=4)
  logic read_valid8, read_error8, write_done8, write_inflight8, store_ready8;
  logic twin_push8, pending_store8, sc_write_pending8, atomic_live8;
  logic sc_ready8, sc_result_valid8, sc_success8, sc_error8, sc_write_done8;
  logic maint_done8, cut_hold8, cut_admit_valid8, cut_inval_valid8, cut_release8;
  logic p_ready8, r_valid8, w_valid8, wa_ready8, g_ready8, u_ready8, fatal8;
  logic [ 2:0] read_id8;
  logic [63:0] read_data8;
  logic [ADDR_WIDTH-1:0] twin_push_addr8, cut_address8, fatal_addr8;
  logic [7:0] block_valid8;
  logic [7:0][ADDR_WIDTH-1:0] block_addr8;
  logic [7:0][7:0] block_words8;
  logic [TAG_BITS-1:0] sc_write_tag8;
  logic [MISSES-1:0] d_valid8, c_valid8;
  logic [MISSES-1:0][ADDR_WIDTH+311:0] d8;
  logic [MISSES-1:0][ADDR_WIDTH+17:0] c8;
  logic [ADDR_WIDTH+274:0] r8;
  logic [ADDR_WIDTH+259:0] w8;
  cache_perf_pkg::cache_instance_perf_events_t perf8;
  coh_r_t rv4, rv8;
  assign rv4 = r4;
  assign rv8 = r8;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_d_equiv
    coh_d_t dv4, dv8;
    assign dv4 = d4[ep];
    assign dv8 = d8[ep];
    always_ff @(posedge i_clk) begin
      if (!rst) begin
        if (d_valid4[ep]) begin
          assert (
              dv4.opcode == dv8.opcode &&
              dv4.q == dv8.q &&
              dv4.addr == dv8.addr &&
              dv4.offset == dv8.offset &&
              dv4.size == dv8.size &&
              dv4.mask == dv8.mask &&
              dv4.aq == dv8.aq &&
              dv4.non_alloc == dv8.non_alloc &&
              dv4.maintenance == dv8.maintenance
          );
          for (int b = 0; b < 32; b++) begin
            if (dv4.mask[b]) assert (dv4.wdata[8*b+:8] == dv8.wdata[8*b+:8]);
          end
        end
        if (c_valid4[ep]) assert (c4[ep] == c8[ep]);
      end
    end
  end

  coherence_l1d #(
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(1),
      .MISSES(MISSES),
      .STORE_RECORDS(4),
      .STREAM_COUNT(1),
      .TAG_BITS(TAG_BITS)
  ) u4 (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_read_valid(i_read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(i_read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(i_read_tag),
      .i_address(i_address),
      .o_read_valid(read_valid4),
      .i_read_ready(i_read_ready),
      .o_read_id(read_id4),
      .o_read_data(read_data4),
      .o_read_error(read_error4),
      .i_write_mask(i_write_mask),
      .i_write_data(i_write_data),
      .i_write_atomic(i_write_atomic),
      .i_write_sc(i_write_sc),
      .i_write_zero(1'b0),
      .i_write_more(i_write_more),
      .i_next_same(i_next_same),
      .i_write_tag(i_write_tag),
      .o_write_done(write_done4),
      .o_write_inflight(write_inflight4),
      .o_store_ready(store_ready4),
      .o_twin_push(twin_push4),
      .o_twin_push_addr(twin_push_addr4),
      .o_pending_store(pending_store4),
      .o_sc_write_pending(sc_write_pending4),
      .o_atomic_live(atomic_live4),
      .o_block_valid(block_valid4),
      .o_block_addr(block_addr4),
      .o_block_word_mask(block_words4),
      .i_atomic_protected(i_atomic_protected),
      .i_sc_valid(i_sc_valid),
      .o_sc_ready(sc_ready4),
      .i_sc_address(i_sc_address),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(i_sc_commit),
      .o_sc_result_valid(sc_result_valid4),
      .i_sc_result_ready(i_sc_result_ready),
      .o_sc_success(sc_success4),
      .o_sc_error(sc_error4),
      .o_sc_write_done(sc_write_done4),
      .o_sc_write_tag(sc_write_tag4),
      .i_reservation_valid(i_reservation_valid),
      .i_reservation_addr(i_reservation_addr),
      .i_reservation_size(i_reservation_size),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address('0),
      .o_maint_done(maint_done4),
      .o_cut_hold(cut_hold4),
      .o_cut_admit_valid(cut_admit_valid4),
      .i_cut_admit_ready(1'b0),
      .i_cut_admit_clean(1'b0),
      .o_cut_address(cut_address4),
      .o_cut_inval_valid(cut_inval_valid4),
      .i_cut_inval_done(1'b0),
      .o_cut_release(cut_release4),
      .o_d_valid(d_valid4),
      .i_d_ready(i_d_ready),
      .o_d(d4),
      .i_p_valid(1'b0),
      .o_p_ready(p_ready4),
      .i_p('0),
      .o_r_valid(r_valid4),
      .i_r_ready(1'b0),
      .o_r(r4),
      .o_w_valid(w_valid4),
      .i_w_ready(1'b0),
      .o_w(w4),
      .i_wa_valid(1'b0),
      .o_wa_ready(wa_ready4),
      .i_wa('0),
      .i_g_valid(i_g_valid),
      .o_g_ready(g_ready4),
      .i_g(i_g),
      .o_c_valid(c_valid4),
      .i_c_ready(i_c_ready),
      .o_c(c4),
      .i_u_valid(i_u_valid),
      .o_u_ready(u_ready4),
      .i_u(i_u),
      .o_probe_filter_events(),
      .o_perf_events(perf4),
      .o_fatal(fatal4),
      .o_fatal_addr(fatal_addr4)
  );

  coherence_l1d #(
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(1),
      .MISSES(MISSES),
      .STORE_RECORDS(8),
      .STREAM_COUNT(4),
      .TAG_BITS(TAG_BITS)
  ) u8 (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_read_valid(i_read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(i_read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(i_read_tag),
      .i_address(i_address),
      .o_read_valid(read_valid8),
      .i_read_ready(i_read_ready),
      .o_read_id(read_id8),
      .o_read_data(read_data8),
      .o_read_error(read_error8),
      .i_write_mask(i_write_mask),
      .i_write_data(i_write_data),
      .i_write_atomic(i_write_atomic),
      .i_write_sc(i_write_sc),
      .i_write_zero(1'b0),
      .i_write_more(i_write_more),
      .i_next_same(i_next_same),
      .i_write_tag(i_write_tag),
      .o_write_done(write_done8),
      .o_write_inflight(write_inflight8),
      .o_store_ready(store_ready8),
      .o_twin_push(twin_push8),
      .o_twin_push_addr(twin_push_addr8),
      .o_pending_store(pending_store8),
      .o_sc_write_pending(sc_write_pending8),
      .o_atomic_live(atomic_live8),
      .o_block_valid(block_valid8),
      .o_block_addr(block_addr8),
      .o_block_word_mask(block_words8),
      .i_atomic_protected(i_atomic_protected),
      .i_sc_valid(i_sc_valid),
      .o_sc_ready(sc_ready8),
      .i_sc_address(i_sc_address),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(i_sc_commit),
      .o_sc_result_valid(sc_result_valid8),
      .i_sc_result_ready(i_sc_result_ready),
      .o_sc_success(sc_success8),
      .o_sc_error(sc_error8),
      .o_sc_write_done(sc_write_done8),
      .o_sc_write_tag(sc_write_tag8),
      .i_reservation_valid(i_reservation_valid),
      .i_reservation_addr(i_reservation_addr),
      .i_reservation_size(i_reservation_size),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address('0),
      .o_maint_done(maint_done8),
      .o_cut_hold(cut_hold8),
      .o_cut_admit_valid(cut_admit_valid8),
      .i_cut_admit_ready(1'b0),
      .i_cut_admit_clean(1'b0),
      .o_cut_address(cut_address8),
      .o_cut_inval_valid(cut_inval_valid8),
      .i_cut_inval_done(1'b0),
      .o_cut_release(cut_release8),
      .o_d_valid(d_valid8),
      .i_d_ready(i_d_ready),
      .o_d(d8),
      .i_p_valid(1'b0),
      .o_p_ready(p_ready8),
      .i_p('0),
      .o_r_valid(r_valid8),
      .i_r_ready(1'b0),
      .o_r(r8),
      .o_w_valid(w_valid8),
      .i_w_ready(1'b0),
      .o_w(w8),
      .i_wa_valid(1'b0),
      .o_wa_ready(wa_ready8),
      .i_wa('0),
      .i_g_valid(i_g_valid),
      .o_g_ready(g_ready8),
      .i_g(i_g),
      .o_c_valid(c_valid8),
      .i_c_ready(i_c_ready),
      .o_c(c8),
      .i_u_valid(i_u_valid),
      .o_u_ready(u_ready8),
      .i_u(i_u),
      .o_probe_filter_events(),
      .o_perf_events(perf8),
      .o_fatal(fatal8),
      .o_fatal_addr(fatal_addr8)
  );

  always_ff @(posedge i_clk) begin
    if (!rst) begin
      p_l1d_block_high_zero : assert (block_valid8[7:4] == 4'b0);
      p_l1d_block_valid_eq : assert (block_valid4 == block_valid8[3:0]);
      for (int s = 0; s < 4; s++) begin
        if (block_valid4[s])
          assert (block_addr4[s] == block_addr8[s] && block_words4[s] == block_words8[s]);
      end
      p_l1d_ctrl_out_eq :
      assert (
          read_valid4 == read_valid8 &&
          write_done4 == write_done8 &&
          write_inflight4 == write_inflight8 &&
          twin_push4 == twin_push8 &&
          pending_store4 == pending_store8 &&
          sc_write_pending4 == sc_write_pending8 &&
          atomic_live4 == atomic_live8 &&
          sc_ready4 == sc_ready8 &&
          sc_result_valid4 == sc_result_valid8 &&
          sc_write_done4 == sc_write_done8 &&
          maint_done4 == maint_done8 &&
          cut_hold4 == cut_hold8 &&
          cut_admit_valid4 == cut_admit_valid8 &&
          cut_inval_valid4 == cut_inval_valid8 &&
          cut_release4 == cut_release8 &&
          d_valid4 == d_valid8 &&
          p_ready4 == p_ready8 &&
          r_valid4 == r_valid8 &&
          w_valid4 == w_valid8 &&
          wa_ready4 == wa_ready8 &&
          g_ready4 == g_ready8 &&
          c_valid4 == c_valid8 &&
          u_ready4 == u_ready8 &&
          fatal4 == fatal8
      );
      if (MAX_PUSHES <= 3 ||
          (push_count_q < 3'd4 && !(push_count_q == 3'd3 && ordinary_write))) begin
        p_l1d_store_ready_eq : assert (store_ready4 == store_ready8);
      end
      if (read_valid4) begin
        p_l1d_read_payload_eq :
        assert (read_id4 == read_id8 && read_data4 == read_data8 && read_error4 == read_error8);
      end
      if (sc_result_valid4) begin
        p_l1d_sc_payload_eq : assert (sc_success4 == sc_success8 && sc_error4 == sc_error8);
      end
      if (sc_write_done4) begin
        p_l1d_sc_tag_eq : assert (sc_write_tag4 == sc_write_tag8);
      end
      if (cut_admit_valid4 || cut_inval_valid4) begin
        p_l1d_cut_addr_eq : assert (cut_address4 == cut_address8);
      end
      if (r_valid4) begin
        p_l1d_r_header_eq :
        assert (
            rv4.opcode == rv8.opcode &&
            rv4.tid == rv8.tid &&
            rv4.epoch == rv8.epoch &&
            rv4.hart == rv8.hart &&
            rv4.addr == rv8.addr &&
            rv4.state == rv8.state &&
            rv4.clear == rv8.clear &&
            rv4.data_valid == rv8.data_valid &&
            rv4.absorbed == rv8.absorbed &&
            rv4.put_id == rv8.put_id &&
            rv4.put_epoch == rv8.put_epoch &&
            rv4.sc_valid == rv8.sc_valid &&
            rv4.error == rv8.error
        );
        if (rv4.data_valid) p_l1d_r_data_eq : assert (rv4.data == rv8.data);
      end
      if (w_valid4) p_l1d_w_payload_eq : assert (w4 == w8);
      if (fatal4) p_l1d_fatal_addr_eq : assert (fatal_addr4 == fatal_addr8);
    end
  end
endmodule
