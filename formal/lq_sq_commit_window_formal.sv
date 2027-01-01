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

// Program order across a store's retirement, with the production load queue,
// store queue and write buffer.
//
// The ROB head passes a retiring store one cycle before the queues receive its
// registered commit. Cached loads may probe, launch and take their verdict in
// any cycle around that window. The program is two stores and two loads in the
// first two dwords of one 32-byte sector. Each store can also be an aligned
// capability spanning both dwords. Loads are scalar. Sizes, offsets and data
// are free within the natural alignment of each operation. The loads follow
// the stores, or the first load precedes them and warms the L0. Dispatch and
// store issue are fixed. Load issue, retirement (one or two operations) and
// every memory latency are free. Each load must return the bytes
// that program order gives it, checked through one byte of the two dwords. The
// dword and the byte lane are symbolic.
//
// The L1D is a model. A write is pushed into one of two store records, which
// holds its words until it reaches memory in a later, free cycle. A read of the
// checked dword samples the byte in any cycle from its launch to its response,
// from memory or from a live record, and every other returned byte is
// unconstrained. The model answers any launch the load queue makes, so the load
// queue's own holds and fill rules must keep a stale byte out of the results and
// the L0.
//
// A load can also skip the probe, when neither the store queue nor the write
// buffer holds its beat as its address arrives. The check behind that shortcut
// must see each store without a gap while it moves from the store queue to the
// buffer to an L1D record, so its beat is checked to be named in every cycle.
module lq_sq_commit_window_formal #(
    // 0: stores drain through the write buffer. 1: the direct L1D route.
    parameter bit DIRECT = 1'b0,
    // 0: both loads follow the stores. 1: the first load precedes them.
    parameter bit WARM = 1'b0,
    // The program's first ROB tag. The default wraps the tags mid-program.
    parameter int unsigned FIRST_TAG = 30
) (
    input logic i_clk
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned SlotW = riscv_pkg::CachedLoadSlotBits;
  localparam int unsigned Slots = riscv_pkg::CachedLoadSlots;
  localparam int unsigned LqDepth = 2;
  localparam int unsigned SqDepth = 2;
  localparam int unsigned L0Depth = 8;
  localparam logic [XLEN-1:0] Sector = XLEN'(riscv_pkg::DdrBase + 64'h1040);
  // Program positions of the two loads and the two stores.
  localparam logic [1:0] LoadA = WARM ? 2'd0 : 2'd2;
  localparam logic [1:0] LoadB = 2'd3;
  localparam logic [1:0] StoreA = WARM ? 2'd1 : 2'd0;
  localparam logic [1:0] StoreB = WARM ? 2'd2 : 2'd1;
  localparam logic [3:0] IsStore = WARM ? 4'b0110 : 4'b0011;

  logic past_q = 1'b0;
  wire  rst = !past_q;
  always_ff @(posedge i_clk) past_q <= 1'b1;

  // ===========================================================================
  // Program
  // ===========================================================================
  (* anyconst *) logic [3:0][2:0] any_offset;
  (* anyconst *) logic [3:0][1:0] any_size;
  (* anyconst *) logic [3:0] any_dword;
  (* anyconst *) logic [3:0] any_cap;
  (* anyconst *) logic [63:0] store_a_hi, store_b_hi;
  (* anyconst *) logic store_a_tag, store_b_tag;
  wire [3:0] op_cap = riscv_pkg::RVY ? any_cap & IsStore : '0;
  wire [3:0] op_dword = any_dword & ~op_cap;
  logic [3:0][1:0] op_size;
  (* anyconst *) logic [63:0] store_a_value, store_b_value;
  (* anyconst *) logic watch_dword;
  (* anyconst *) logic [2:0] watch_lane;
  (* anyconst *) logic [7:0] initial_byte;

  logic [3:0][2:0] op_offset;
  logic [3:0] op_covers;
  for (genvar op = 0; op < 4; op++) begin : gen_op
    // A granule uses the doubleword size code and starts at dword zero.
    assign op_size[op]   = op_cap[op] ? riscv_pkg::MEM_SIZE_DOUBLE : any_size[op];
    assign op_offset[op] = any_offset[op] & ~(3'((4'd1 << op_size[op]) - 4'd1));
    wire [7:0] strobe = riscv_pkg::mem_strobe_for(op_size[op], op_offset[op]);
    assign op_covers[op] = op_cap[op] || (op_dword[op] == watch_dword && strobe[watch_lane]);
  end
  wire [2:0] store_a_byte = watch_lane - op_offset[StoreA];
  wire [2:0] store_b_byte = watch_lane - op_offset[StoreB];
  wire [7:0] store_a_checked = op_cap[StoreA] && watch_dword ?
      store_a_hi[watch_lane*8+:8] : store_a_value[store_a_byte*8+:8];
  wire [7:0] store_b_checked = op_cap[StoreB] && watch_dword ?
      store_b_hi[watch_lane*8+:8] : store_b_value[store_b_byte*8+:8];
  wire [7:0] after_a = op_covers[StoreA] ? store_a_checked : initial_byte;
  wire [7:0] after_b = op_covers[StoreB] ? store_b_checked : after_a;

  // ===========================================================================
  // Dispatch, issue and retirement
  // ===========================================================================
  (* anyseq *) logic offer_a, offer_b, permit_retire, permit_second;
  logic [2:0] cycle_q;
  logic [3:0] issued_q, done_q;
  logic issue_valid_q;
  logic [1:0] issue_q;
  logic [2:0] retired_q;
  wire dispatch = !rst && cycle_q == 3'd0;
  // Both stores deliver address and data in the first cycles after dispatch.
  wire issue_store_a = !rst && cycle_q == 3'd1;
  wire issue_store_b = !rst && cycle_q == 3'd2;
  wire stores_issue = issue_store_a || issue_store_b;
  wire issue_a = !rst && !dispatch && !stores_issue && offer_a && !issued_q[LoadA];
  wire issue_b = !rst && !dispatch && !stores_issue && !issue_a && offer_b && !issued_q[LoadB];
  wire issue = stores_issue || issue_a || issue_b;
  wire [1:0] pick = issue_store_a ? StoreA : issue_store_b ? StoreB : issue_a ? LoadA : LoadB;

  wire [TagW-1:0] head_tag = TagW'(FIRST_TAG) + TagW'(retired_q);
  wire [1:0] head_op = retired_q[1:0];
  wire [1:0] second_op = head_op + 2'd1;
  wire retire = !rst && permit_retire && !retired_q[2] && done_q[head_op];
  wire retire_second = retire && permit_second && head_op != 2'd3 && done_q[second_op];
  // The raw store commits coincide with the head on the store. The registered
  // ones follow a cycle later, when the head has moved on.
  wire raw_commit = retire && IsStore[head_op];
  wire raw_commit_2 = retire_second && IsStore[second_op];
  logic commit_q, commit_2_q;
  logic [TagW-1:0] commit_tag_q, commit_tag_2_q;

  riscv_pkg::fu_complete_t lq_complete;
  wire [TagW-1:0] complete_distance = lq_complete.tag - TagW'(FIRST_TAG);
  wire [1:0] complete_op = complete_distance[1:0];
  always_ff @(posedge i_clk) begin
    if (rst) begin
      cycle_q <= '0;
      issued_q <= '0;
      done_q <= '0;
      issue_valid_q <= 1'b0;
      retired_q <= '0;
      commit_q <= 1'b0;
      commit_2_q <= 1'b0;
    end else begin
      if (cycle_q != 3'd7) cycle_q <= cycle_q + 3'd1;
      issue_valid_q <= issue;
      if (issue) issued_q[pick] <= 1'b1;
      if (issue_valid_q && IsStore[issue_q]) done_q[issue_q] <= 1'b1;
      if (lq_complete.valid) done_q[complete_op] <= 1'b1;
      retired_q  <= retired_q + 3'(retire) + 3'(retire_second);
      commit_q   <= raw_commit;
      commit_2_q <= raw_commit_2;
    end
    issue_q <= pick;
    commit_tag_q <= head_tag;
    commit_tag_2_q <= head_tag + TagW'(1);
  end

  riscv_pkg::lq_alloc_req_t load_alloc, load_alloc_2;
  riscv_pkg::sq_alloc_req_t store_alloc, store_alloc_2;
  always_comb begin
    load_alloc = '0;
    load_alloc.valid = dispatch;
    load_alloc.rob_tag = TagW'(FIRST_TAG) + TagW'(LoadA);
    load_alloc.size = riscv_pkg::mem_size_e'(op_size[LoadA]);
    load_alloc_2 = '0;
    load_alloc_2.valid = dispatch;
    load_alloc_2.rob_tag = TagW'(FIRST_TAG) + TagW'(LoadB);
    load_alloc_2.size = riscv_pkg::mem_size_e'(op_size[LoadB]);
    store_alloc = '0;
    store_alloc.valid = dispatch;
    store_alloc.rob_tag = TagW'(FIRST_TAG) + TagW'(StoreA);
    store_alloc.size = riscv_pkg::mem_size_e'(op_size[StoreA]);
    store_alloc_2 = '0;
    store_alloc_2.valid = dispatch;
    store_alloc_2.rob_tag = TagW'(FIRST_TAG) + TagW'(StoreB);
    store_alloc_2.size = riscv_pkg::mem_size_e'(op_size[StoreB]);
  end

  // The look-ahead tag precedes the address packet by one cycle.
  wire [TagW-1:0] pick_tag = TagW'(FIRST_TAG) + TagW'(pick);
  wire [TagW-1:0] issue_tag = TagW'(FIRST_TAG) + TagW'(issue_q);
  wire [XLEN-1:0] issue_addr = Sector | XLEN'({op_dword[issue_q], op_offset[issue_q]});
  riscv_pkg::lq_addr_update_t load_address;
  riscv_pkg::sq_addr_update_t store_address;
  riscv_pkg::sq_data_update_t store_data;
  always_comb begin
    load_address = '0;
    load_address.valid = issue_valid_q && !IsStore[issue_q];
    load_address.rob_tag = issue_tag;
    load_address.address = issue_addr;
    store_address = '0;
    store_address.valid = issue_valid_q && IsStore[issue_q];
    store_address.rob_tag = issue_tag;
    store_address.address = issue_addr;
    store_data = '0;
    store_data.valid = issue_valid_q && IsStore[issue_q];
    store_data.rob_tag = issue_tag;
    store_data.data = issue_q == StoreA ?
        riscv_pkg::ValW'({store_a_tag, store_a_hi, store_a_value}) :
        riscv_pkg::ValW'({store_b_tag, store_b_hi, store_b_value});
  end

  // ===========================================================================
  // Store queue and write buffer, joined as tomasulo_wrapper joins them
  // ===========================================================================
  logic check_capture_valid, check_valid, all_older_known;
  logic [XLEN-1:0] check_addr, check_addr_b, check_addr_c, check_addr_d;
  logic [TagW-1:0] check_tag;
  riscv_pkg::mem_size_e check_size;
  riscv_pkg::sq_forward_result_t sq_result, buffer_result, forward;
  logic sq_wr_en, sq_wr_buffered, sq_wr_is_mmio, sq_wr_is_cached, sq_wr_sc, sq_wr_zero, sq_wr_more;
  logic sq_wr_next_same, sq_waits_drain, sq_wr_done, sq_store_ready, sq_store_pending;
  logic [XLEN-1:0] sq_wr_addr, sq_inval_addr;
  logic [63:0] sq_wr_data, sq_wr_hi;
  logic sq_wr_cap, sq_wr_ctag, check_cap;
  logic [7:0] sq_wr_strb;
  riscv_pkg::mem_size_e sq_wr_size;
  logic [TagW-1:0] sq_wr_tag;
  logic sq_inval_valid, sq_inval_block, sq_inval_writethrough;
  logic [2:0] sq_inval_index_lo;
  logic sq_empty, committed_empty_lq;
  logic [SqDepth-1:0] exclude_live, exclude_single;
  logic [SqDepth*6-1:0] exclude_key;
  logic l1d_ready, l1d_pending, write_done;
  logic fill_veto;

  store_queue #(
      .DEPTH(SqDepth),
      .CACHE_NORMAL_MEMORY(1'b1),
      .CMO_HOME(1'b1),
      .PRECISE_UNCACHED(1'b1),
      .TRUST_DISPATCH_VALID(1'b1),
      .L0_HASH_LSB(3 + $clog2(L0Depth))
  ) sq (
      .o_cmo_valid(),
      .o_cmo_kind(),
      .o_cmo_addr(),
      .i_cmo_ready(1'b0),
      .i_cmo_done(1'b0),
      .i_coherent_store_pending(sq_store_pending),
      .i_coherent_store_ready(sq_store_ready),
      .i_coherent_sc_pending(1'b0),
      .i_coherent_sc_tag('0),
      .o_coherent_write_sc(sq_wr_sc),
      .o_coherent_write_zero(sq_wr_zero),
      .o_coherent_write_more(sq_wr_more),
      .o_coherent_next_same(sq_wr_next_same),
      .o_cursor_waits_drain(sq_waits_drain),
      .o_coherent_write_tag(sq_wr_tag),
      .i_clk,
      .i_rst_n(!rst),
      .i_alloc(store_alloc),
      .i_alloc_2(store_alloc_2),
      .i_alloc_cap(op_cap[StoreA]),
      .i_alloc_cap_2(op_cap[StoreB]),
      .o_full(),
      .o_full_for_2(),
      .o_dispatch_full(),
      .o_dispatch_full_for_2(),
      .i_early_addr_update('0),
      .i_early_addr_update_2('0),
      .i_early_addr_hi('0),
      .i_early_addr_hi_2('0),
      .i_early_addr_capture_valid(1'b0),
      .i_early_addr_capture_valid_2(1'b0),
      .i_addr_update(store_address),
      .i_vmt('0),
      .i_addr_update_capture_valid(store_address.valid),
      .i_data_update(store_data),
      .i_data_update_capture_valid(store_data.valid),
      .i_commit_valid(commit_q),
      .i_commit_rob_tag(commit_tag_q),
      .i_commit_valid_comb(raw_commit),
      .i_commit_valid_2(commit_2_q),
      .i_commit_rob_tag_2(commit_tag_2_q),
      .i_commit_valid_comb_2(raw_commit_2),
      .i_commit_valid_scan(commit_q),
      .i_commit_valid_scan_2(commit_2_q),
      .i_sq_check_capture_valid(check_capture_valid),
      .i_sq_check_addr(check_addr),
      .i_sq_check_addr_b(check_addr_b),
      .i_sq_check_addr_c(check_addr_c),
      .i_sq_check_addr_d(check_addr_d),
      .i_sq_check_rob_tag(check_tag),
      .i_sq_check_size(check_size),
      .i_sq_check_cap(check_cap),
      .o_sq_all_older_addrs_known(all_older_known),
      .o_sq_forward(sq_result),
      .o_mem_write_en(sq_wr_en),
      .o_mem_write_addr(sq_wr_addr),
      .o_mem_write_data(sq_wr_data),
      .o_mem_write_cap(sq_wr_cap),
      .o_mem_write_hi(sq_wr_hi),
      .o_mem_write_ctag(sq_wr_ctag),
      .o_mem_write_byte_en(sq_wr_strb),
      .o_mem_write_size(sq_wr_size),
      .o_mem_write_buffered(sq_wr_buffered),
      .o_mem_write_is_mmio(sq_wr_is_mmio),
      .o_mem_write_is_cached(sq_wr_is_cached),
      .i_mem_write_done(sq_wr_done),
      .i_mem_write_error(1'b0),
      .o_uncached_store_pending(),
      .i_uncached_store_shield(1'b0),
      .i_head_side_effects_allowed(1'b0),
      .i_uncached_sc_success(1'b0),
      .i_uncached_sc_tag('0),
      .o_uncached_store_complete(),
      .o_uncached_store_wakeup_valid(),
      .i_uncached_store_result_ready(1'b0),
      .o_cache_invalidate_valid(sq_inval_valid),
      .o_cache_invalidate_addr(sq_inval_addr),
      .o_cache_invalidate_index_lo(sq_inval_index_lo),
      .o_cache_invalidate_block(sq_inval_block),
      .o_cache_store_writethrough(sq_inval_writethrough),
      .i_rob_head_tag(head_tag),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_flush_all(1'b0),
      .i_flush_after_head_commit(1'b0),
      .i_sc_discard(1'b0),
      .i_sc_discard_rob_tag('0),
      .o_empty(),
      .o_dispatch_empty(sq_empty),
      .o_exclude_live(exclude_live),
      .o_exclude_single(exclude_single),
      .o_exclude_key(exclude_key),
      .o_committed_empty(),
      .o_committed_empty_rob(),
      .o_committed_empty_trap(),
      .o_committed_empty_lq(committed_empty_lq),
      .o_count(),
      .o_dispatch_count()
  );

  logic buffer_ready, buffer_done, buffer_empty, drain_write, drain_writethrough, launch_blocked;
  logic [15:0] buffer_present_a, buffer_present_b;
  logic buffer_block;
  logic [2:0] drain_index_lo;
  logic [XLEN-1:0] drain_addr, write_addr;
  logic [63:0] write_data, write_hi;
  logic write_cap;
  logic [7:0] write_strb;
  logic write_buffered, write_is_mmio, write_is_cached, write_sc, write_zero;
  wire gather_store = sq_wr_is_cached && !sq_wr_sc && !sq_wr_is_mmio;
  wire write_en = drain_write || (sq_wr_en && (DIRECT || !gather_store));
  assign sq_wr_done = DIRECT ? write_done : buffer_done;
  assign sq_store_ready = DIRECT ? l1d_ready : buffer_ready;
  // One idle cycle of gathering. The model's free store credit covers every
  // longer wait before a drain.
  store_wbuf #(
      .DEPTH(2),
      .GATHER(1),
      .L0_HASH_LSB(3 + $clog2(L0Depth))
  ) wbuf (
      .i_clk,
      .i_rst_n(!rst),
      .i_fence(1'b0),
      .i_sq_write_en(sq_wr_en && !DIRECT),
      .i_sq_write_addr(sq_wr_addr),
      .i_sq_write_data(sq_wr_data),
      .i_sq_write_cap(sq_wr_cap),
      .i_sq_write_hi(sq_wr_hi),
      .i_sq_write_ctag(sq_wr_ctag),
      .i_sq_write_byte_en(sq_wr_strb),
      .i_sq_write_size(sq_wr_size),
      .i_sq_write_buffered(sq_wr_buffered),
      .i_sq_write_is_mmio(sq_wr_is_mmio),
      .i_sq_write_is_cached(sq_wr_is_cached),
      .i_sq_write_sc(sq_wr_sc),
      .i_sq_write_zero(sq_wr_zero),
      .i_sq_write_more(sq_wr_more),
      .i_sq_write_tag(sq_wr_tag),
      .i_sq_waits_drain(sq_waits_drain),
      .o_sq_write_done(buffer_done),
      .o_sq_write_error(),
      .o_sq_store_ready(buffer_ready),
      .o_sq_store_pending(sq_store_pending),
      .i_l1d_store_ready(l1d_ready),
      .i_l1d_store_pending(l1d_pending),
      .o_write_en(),
      .o_write_addr(write_addr),
      .o_write_data(write_data),
      .o_write_cap(write_cap),
      .o_write_hi(write_hi),
      .o_write_ctag(),
      .o_write_byte_en(write_strb),
      .o_write_size(),
      .o_write_buffered(write_buffered),
      .o_write_is_mmio(write_is_mmio),
      .o_write_is_cached(write_is_cached),
      .o_write_sc(write_sc),
      .o_write_zero(write_zero),
      .o_write_more(),
      .o_next_same(),
      .o_write_tag(),
      .i_write_done(write_done && !DIRECT),
      .i_write_error(1'b0),
      .i_check_capture_valid(check_capture_valid),
      .i_check_addr(check_addr),
      .i_check_size(check_size),
      .i_check_cap(check_cap),
      .o_forward(buffer_result),
      .o_fill_veto(fill_veto),
      .i_lq_launch_blocked(launch_blocked),
      .o_empty(buffer_empty),
      .o_count(),
      .o_drain_write(drain_write),
      .o_drain_addr(drain_addr),
      .o_drain_index_lo(drain_index_lo),
      .o_drain_writethrough(drain_writethrough),
      .o_exclude_present_a(buffer_present_a),
      .o_exclude_present_b(buffer_present_b),
      .o_exclude_block(buffer_block)
  );
  assign forward.match = sq_result.match || buffer_result.match;
  assign forward.can_forward = sq_result.match ? sq_result.can_forward : buffer_result.can_forward;
  assign forward.data = sq_result.match ? sq_result.data : buffer_result.data;
  wire l0_inval_valid = drain_write || (sq_inval_valid && !(sq_wr_en && !DIRECT && gather_store));
  wire l0_writethrough = drain_write ? drain_writethrough : sq_inval_writethrough;
  wire l0_update = l0_writethrough ||
      (riscv_pkg::NormalL0CachedStoreUpdate && riscv_pkg::l0_cached_store_update_ok(
      write_is_cached, write_is_mmio, write_sc, write_zero, 1'b0
  ));

  // ===========================================================================
  // L1D model
  // ===========================================================================
  (* anyseq *) logic offer_credit, offer_done, offer_drain, merge_record, port_busy;
  (* anyseq *) logic offer_response;
  (* anyseq *) logic [SlotW-1:0] response_slot;
  (* anyseq *) logic [63:0] other_bytes;
  (* anyseq *) logic [Slots-1:0] sample_again;
  (* anyseq *) logic sample_record;
  // Two records in push order. The oldest is record 0.
  logic [1:0] record_valid_q, record_byte_valid_q;
  logic [1:0][7:0] record_mask_q, record_byte_q;
  logic [7:0] memory_byte_q;
  logic [1:0] owed_q;
  wire [3:0] dword_words = {2'b0, |write_strb[7:4], |write_strb[3:0]};
  wire [7:0] push_words = write_cap ? 8'h0f :
      {4'b0, write_addr[3] ? dword_words << 2 : dword_words};
  wire push_byte = write_en && (write_cap || write_addr[3] == watch_dword) &&
      write_strb[watch_lane];
  wire [7:0] push_value = write_cap && watch_dword ?
      write_hi[watch_lane*8+:8] : write_data[watch_lane*8+:8];
  // A record cannot drain before it is visible to the holds.
  wire record_drain = record_valid_q[0] && offer_drain;
  wire youngest = record_valid_q[1];
  wire record_merge = write_en && merge_record && |record_valid_q &&
      !(record_drain && !record_valid_q[1]);
  wire [1:0] records_used = 2'(record_valid_q[0]) + 2'(record_valid_q[1]) + 2'(write_en);
  assign l1d_ready   = offer_credit && records_used < 2'd2;
  assign l1d_pending = |record_valid_q || write_en;
  assign write_done  = offer_done && owed_q != 2'd0;
  logic [1:0] record_valid_n, record_byte_valid_n;
  logic [1:0][7:0] record_mask_n, record_byte_n;
  always_comb begin
    record_valid_n = record_valid_q;
    record_byte_valid_n = record_byte_valid_q;
    record_mask_n = record_mask_q;
    record_byte_n = record_byte_q;
    if (record_merge) begin
      record_mask_n[youngest] = record_mask_q[youngest] | push_words;
      if (push_byte) begin
        record_byte_valid_n[youngest] = 1'b1;
        record_byte_n[youngest] = push_value;
      end
    end
    if (record_drain) begin
      record_valid_n = {1'b0, record_valid_n[1]};
      record_byte_valid_n = {1'b0, record_byte_valid_n[1]};
      record_mask_n[0] = record_mask_n[1];
      record_byte_n[0] = record_byte_n[1];
    end
    if (write_en && !record_merge) begin
      record_byte_valid_n[record_valid_n[0]] = push_byte;
      record_mask_n[record_valid_n[0]] = push_words;
      record_byte_n[record_valid_n[0]] = push_value;
      record_valid_n[record_valid_n[0]] = 1'b1;
    end
  end
  always_ff @(posedge i_clk) begin
    if (rst) begin
      record_valid_q <= '0;
      record_byte_valid_q <= '0;
      owed_q <= '0;
      memory_byte_q <= initial_byte;
    end else begin
      record_valid_q <= record_valid_n;
      record_byte_valid_q <= record_byte_valid_n;
      owed_q <= owed_q + 2'(write_en) - 2'(write_done);
      if (record_drain && record_byte_valid_q[0]) memory_byte_q <= record_byte_q[0];
    end
    record_mask_q <= record_mask_n;
    record_byte_q <= record_byte_n;
  end

  logic read_en;
  logic [XLEN-1:0] read_addr;
  logic [SlotW-1:0] read_id;
  logic [Slots-1:0] read_live_q;
  logic [Slots-1:0][7:0] read_byte_q;
  // The slot's read is of the dword that is not checked.
  logic [Slots-1:0] read_other_q;
  wire [7:0] newest_record_byte = record_byte_valid_q[1] ? record_byte_q[1] : record_byte_q[0];
  wire [7:0] sampled_byte = sample_record && |record_byte_valid_q ? newest_record_byte :
      memory_byte_q;
  wire response_valid = !rst && offer_response && read_live_q[response_slot];
  logic [63:0] response_data;
  always_comb begin
    response_data = other_bytes;
    if (!read_other_q[response_slot]) response_data[watch_lane*8+:8] = read_byte_q[response_slot];
  end
  always_ff @(posedge i_clk) begin
    for (int slot = 0; slot < int'(Slots); slot++) begin
      if (rst) read_live_q[slot] <= 1'b0;
      else if (read_en && read_id == SlotW'(slot)) read_live_q[slot] <= 1'b1;
      else if (response_valid && response_slot == SlotW'(slot)) read_live_q[slot] <= 1'b0;
      if (read_en && read_id == SlotW'(slot)) read_other_q[slot] <= read_addr[3] != watch_dword;
      if ((read_en && read_id == SlotW'(slot)) || sample_again[slot])
        read_byte_q[slot] <= sampled_byte;
    end
  end

  // ===========================================================================
  // Load queue
  // ===========================================================================
  // The load queue's proof observation ports: a read launched during the probe,
  // and the verdict that keeps it.
  logic probe_read, read_kept;
  load_queue #(
      .CACHE_NORMAL_MEMORY(1'b1),
      .DEPTH(LqDepth),
      .PREISSUE_CANDIDATES(1'b1),
      .PREISSUE_SEL_WIDTH(3),
      .PREISSUE_READY_PICK(1'b1),
      .PREISSUE_READY_ONEHOT(1'b1),
      .PREISSUE_RS_DEPTH(riscv_pkg::MemRsDepth),
      .L0_CACHE_DEPTH(L0Depth),
      .L0_STORE_INDEX_IN(1'b1),
      .L0_STORE_DEFER(riscv_pkg::NormalLqL0StoreDefer),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1),
      .MEM_RESPONSE_ERRORS(1'b1),
      .CACHE_UNCACHED_DATA(1'b0),
      .REGISTERED_SECTOR_MATCH(1'b1),
      .STORE_STRB_PMA_CHECKED(1'b1),
      .PROBE_LAUNCH(1'b1)
  ) lq (
      .fv_pre(),
      .fv_launch(probe_read),
      .fv_verdict(),
      .fv_keep(read_kept),
      .fv_hold(),
      .fv_new_match(),
      .fv_live(),
      .i_coherent_cut_hold(1'b0),
      .i_coherent_cut_addr('0),
      .i_coherent_cut_capture_addr('0),
      .i_coherent_block_valid({6'b0, record_valid_q}),
      .i_coherent_block_word_mask({48'b0, record_mask_q}),
      .i_coherent_block_addr({8{Sector}}),
      .i_coherent_store_push(write_en),
      .i_coherent_store_push_addr(write_addr),
      .i_coherent_atomic_live(1'b0),
      .i_coherent_atomic_protected(1'b0),
      .o_coherent_arm_valid(),
      .o_coherent_arm_tag(),
      .o_coherent_read_kind(),
      .o_coherent_read_tag(),
      .o_coherent_write_tag(),
      .o_reservation_size(),
      .i_clk,
      .i_rst_n(!rst),
      .i_alloc(load_alloc),
      .i_alloc_2(load_alloc_2),
      .o_full(),
      .o_full_for_2(),
      .o_dispatch_full(),
      .o_dispatch_full_for_2(),
      .i_addr_update(load_address),
      .i_addr_update_pbmt_io(1'b0),
      .i_vmt('0),
      .i_pre_issue_rob_tag(pick_tag),
      .i_pre_issue_rob_tags({8{pick_tag}}),
      .i_pre_issue_sel('0),
      .i_pre_issue_needs_lq(issue && !IsStore[pick]),
      .i_pre_issue_ready({8{8'b0000_0001}}),
      .i_pre_issue_entry_tags({{7 * TagW{1'b0}}, pick_tag}),
      .i_pre_issue_direct(1'b0),
      .i_pre_issue_direct_tag('0),
      .o_sq_check_valid(check_valid),
      .o_sq_check_capture_valid(check_capture_valid),
      .o_sq_check_result_ready(),
      .o_sq_check_addr(check_addr),
      .o_sq_check_addr_b(check_addr_b),
      .o_sq_check_addr_c(check_addr_c),
      .o_sq_check_addr_d(check_addr_d),
      .o_sq_check_rob_tag(check_tag),
      .o_sq_check_size(check_size),
      .o_sq_check_cap(check_cap),
      .i_sq_all_older_addrs_known(all_older_known),
      .i_sq_forward(forward),
      .o_mem_read_en(read_en),
      .o_mem_addr_valid(),
      .o_mem_read_addr(read_addr),
      .o_mem_read_size(),
      .o_mem_read_id(read_id),
      .o_mem_read_no_merge(),
      .i_mem_read_data(response_data),
      .i_mem_read_valid(response_valid),
      .i_mem_read_error(1'b0),
      .i_mem_read_is_cached(1'b1),
      .i_mem_read_id(response_slot),
      .i_mem_bus_busy(write_en || port_busy),
      .i_mem_request_pending(1'b0),
      .i_cached_resp_held(1'b0),
      .o_fu_complete(lq_complete),
      .o_fu_complete_bus_error(),
      .o_fu_complete_staged(),
      .o_fu_complete_tag_next(),
      .o_fu_complete_tag_fire(),
      .o_fu_complete_tag_fired(),
      .i_adapter_result_pending(1'b0),
      .i_result_accepted(lq_complete.valid),
      .i_rob_head_tag(head_tag),
      .i_read_fence_valid(1'b0),
      .i_read_fence_tag('0),
      .o_reservation_valid(),
      .o_reservation_addr(),
      .i_sc_clear_reservation(1'b0),
      .i_reservation_snoop_invalidate(1'b0),
      .i_sq_empty(sq_empty && buffer_empty),
      .i_sq_exclude_live({{(riscv_pkg::SqDepth - SqDepth) {1'b0}}, exclude_live}),
      .i_sq_exclude_single({{(riscv_pkg::SqDepth - SqDepth) {1'b0}}, exclude_single}),
      .i_sq_exclude_key({{6 * (riscv_pkg::SqDepth - SqDepth) {1'b0}}, exclude_key}),
      .i_wbuf_present_a(buffer_present_a),
      .i_wbuf_present_b(buffer_present_b),
      .i_wbuf_block(buffer_block),
      .i_wbuf_fill_veto(fill_veto),
      .i_sq_committed_empty(committed_empty_lq),
      .i_trap_misaligned_accesses(1'b0),
      .o_amo_mem_write_en(),
      .o_amo_mem_write_addr(),
      .o_amo_mem_write_data(),
      .o_amo_mem_write_is_dword(),
      .o_amo_mem_write_is_cached(),
      .i_amo_mem_write_done(1'b0),
      .i_amo_mem_write_error(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_flush_all(1'b0),
      .i_full_flush(1'b0),
      .i_early_recovery_flush(1'b0),
      .i_cache_invalidate_valid(l0_inval_valid),
      .i_cache_invalidate_addr(sq_inval_addr),
      .i_cache_drain(drain_write),
      .i_cache_drain_addr(drain_addr),
      .i_cache_invalidate_index_lo(drain_write ? drain_index_lo : sq_inval_index_lo),
      .i_cache_invalidate_block(drain_write ? (write_zero || write_cap) : sq_inval_block),
      .i_cache_invalidate_cap(write_cap),
      .i_cache_store_data(write_data),
      .i_cache_store_strb(l0_update ? write_strb : 8'b0),
      .i_l0_hit_allowed(!(write_en && !write_buffered &&
          !(write_is_cached && !write_sc && !write_zero))),
      .i_sc_fault_valid(1'b0),
      .i_sc_fault_addr('0),
      .i_vec_inval_valid(1'b0),
      .i_vec_inval_addr('0),
      .i_coh_inval_valid(1'b0),
      .i_coh_inval_addr('0),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse(1'b0),
      .i_coh_query_addr('0),
      .o_coh_query_busy(),
      .o_coh_query_held(),
      .o_coh_observe_valid(),
      .o_coh_observe_rob_tag(),
      .o_coh_observe_addr(),
      .o_empty(),
      .o_dispatch_empty(),
      .o_count(),
      .o_dispatch_count(),
      .o_l0_hit(),
      .o_l0_fill(),
      .o_mem_outstanding(),
      .o_head_load_addr_pending(),
      .o_head_load_sq_disambig(),
      .o_head_load_bus_blocked(),
      .o_head_load_cdb_wait(),
      .o_head_load_post_lq(),
      .o_head_load_bb_bus_busy(),
      .o_mem_launch_blocked(launch_blocked),
      .o_head_load_bb_sq_wait(),
      .o_head_load_bb_staging(),
      .o_head_load_bbs_other_in_staging(),
      .o_head_load_bbs_launch_gated(),
      .o_head_load_bbs_capture_gap()
  );

  // ===========================================================================
  // Checks
  // ===========================================================================
  // Check the two registered store outputs by ROB tag, including wrap.
  // The scalar loads below observe bytes but cannot observe a capability tag.
`ifdef FROST_RVY
  wire [TagW-1:0] write_distance = sq_wr_tag - TagW'(FIRST_TAG);
  wire writing_a = write_distance == TagW'(StoreA);
  wire writing_b = write_distance == TagW'(StoreB);
  always_ff @(posedge i_clk)
    if (!rst && sq_wr_en)
      p_granule_write :
      assert ((writing_a || writing_b) &&
          sq_wr_cap == (writing_a ? op_cap[StoreA] : op_cap[StoreB]) &&
          (sq_wr_cap ? {sq_wr_ctag, sq_wr_hi, sq_wr_data} ==
           (writing_a ? {store_a_tag, store_a_hi, store_a_value} :
            {store_b_tag, store_b_hi, store_b_value}) : !sq_wr_ctag));
`endif
  wire [2:0] result_lane = watch_lane - op_offset[complete_op];
  wire [7:0] result_byte = lq_complete.value[result_lane*8+:8];
  wire [7:0] program_byte = WARM && complete_op == LoadA ? initial_byte : after_b;
  always_ff @(posedge i_clk) begin
    if (!rst && lq_complete.valid) begin
      p_completes_issued_load :
      assert (complete_distance < TagW'(4) && issued_q[complete_op] && !IsStore[complete_op] &&
              !done_q[complete_op] && !lq_complete.exception);
      p_load_bytes_in_program_order :
      assert (!op_covers[complete_op] || result_byte == program_byte);
    end
  end

  // Observe the high dword after one widest store survives a disjoint
  // second store, then after two overlap. Keep both values distinct
  // from the initial byte and from the low halves of granule stores.
  wire wide_a = op_cap[StoreA] == riscv_pkg::RVY && op_covers[StoreA] &&
      op_size[StoreA] == riscv_pkg::MEM_SIZE_DOUBLE &&
      (!op_cap[StoreA] || after_a != store_a_value[watch_lane*8+:8]);
  wire wide_b = op_cap[StoreB] == riscv_pkg::RVY && op_covers[StoreB] &&
      op_size[StoreB] == riscv_pkg::MEM_SIZE_DOUBLE &&
      (!op_cap[StoreB] || after_b != store_b_value[watch_lane*8+:8]);
  always_ff @(posedge i_clk) begin
    if (!rst && lq_complete.valid && complete_op == LoadB && watch_dword && wide_a &&
        op_covers[LoadB] && result_byte == program_byte && after_a != initial_byte) begin
      c_high_a : cover (!op_covers[StoreB]);
      c_high_b : cover (wide_b && after_a != after_b && after_b != initial_byte);
    end
  end

  // From the first cycle in which a load's address can arrive until the cycle
  // that pushes the checked byte into an L1D record, the shortcut's inputs name
  // the store's beat: the store queue's slots of the cycle before, or the
  // buffer's two sets, or its veto. The two stores take the slots in order.
  logic exclude_ready_q;
  logic [1:0] recorded_q, slot_names_q;
  logic [1:0] sets_name, unnamed;
  wire [1:0][1:0] store_op = {StoreB, StoreA};
  // A push that carries the second store's byte also records the first store.
  wire pushes_b = push_byte && op_covers[StoreB] && push_value == store_b_checked;
  wire pushes_a = push_byte && op_covers[StoreA] && push_value == store_a_checked;
  always_ff @(posedge i_clk) begin
    exclude_ready_q <= !rst && cycle_q != 3'd0;
    if (rst) recorded_q <= '0;
    else recorded_q <= recorded_q | {pushes_b, pushes_a || pushes_b};
  end
  for (genvar st = 0; st < 2; st++) begin : gen_named
    // A capability store must be named for either choice of watched
    // dword. Its starting address only names the lower one.
    wire [5:0] key = {Sector[8:4], watch_dword};
    assign sets_name[st] = buffer_present_a[key[3:0]] && buffer_present_b[{key[5:4], key[2:1]}];
    always_ff @(posedge i_clk)
      slot_names_q[st] <= exclude_live[st] && (!exclude_single[st] || exclude_key[6*st+:6] == key);
    assign unnamed[st] = op_covers[store_op[st]] && !recorded_q[st] &&
        !slot_names_q[st] && !sets_name[st] && !buffer_block;
  end
  always_ff @(posedge i_clk)
    if (!rst && exclude_ready_q)
      p_store_beat_named : assert (unnamed == '0);
  if (DIRECT) begin : gen_direct_named
    // The slot stays live until the direct write's completion.
    always_ff @(posedge i_clk)
      if (!rst)
        c_slot_names_pushed_store : cover (push_byte && slot_names_q[0] && op_covers[StoreA]);
  end else begin : gen_buffer_named
    // A load's address arrives while the sets alone name a store that has left
    // the store queue.
    wire arrives_beside = load_address.valid && op_covers[StoreA] && !recorded_q[0] &&
        sets_name[0] && !slot_names_q[0] && !buffer_block;
    if (WARM) begin : gen_warm
      always_ff @(posedge i_clk) if (!rst) c_arrives_beside_buffered_store : cover (arrives_beside);
    end else begin : gen_after_stores
      // That load then reads the other dword without ever probing. The store has
      // not drained yet, so an empty buffer cannot be the reason.
      logic [3:0] beside_q, probed_q;
      wire [1:0] staged_op = 2'(check_tag - TagW'(FIRST_TAG));
      always_ff @(posedge i_clk) begin
        if (rst) begin
          beside_q <= '0;
          probed_q <= '0;
        end else begin
          if (load_address.valid) beside_q[issue_q] <= arrives_beside;
          if (check_valid) probed_q[staged_op] <= 1'b1;
          c_read_beside_buffered_store :
          cover (read_en && !check_valid && beside_q[staged_op] && !probed_q[staged_op] &&
                 !recorded_q[0] && read_addr[3] != watch_dword);
        end
      end
    end
  end

  // The loads after the stores probe the SQ, launch their reads and take their
  // verdicts in the cycle of a registered store commit.
  localparam logic [1:0] Watched = WARM ? LoadB : LoadA;
  wire commit_cycle = commit_q || commit_2_q;
  wire [TagW-1:0] watched_tag = TagW'(FIRST_TAG) + TagW'(Watched);
  wire watched_checks = check_tag == watched_tag;
  logic probe_q, commit_cycle_q, watched_q, forwarded_q, forward_on_commit_q;
  logic forward_after_commit_q;
  wire forwards = probe_q && all_older_known && forward.can_forward && watched_q &&
      op_covers[Watched];
  logic [SlotW-1:0] probe_slot_q;
  // A read of the first load, launched beside a store's commit and kept, until
  // its response. The store covers the checked byte, and the load reads another
  // byte of its dword. The flag records a push of the checked byte in that
  // interval.
  logic kept_live_q, kept_pushed_q, kept_returned_q;
  logic [SlotW-1:0] kept_slot_q;
  wire kept_response = kept_live_q && response_valid && response_slot == kept_slot_q;
  always_ff @(posedge i_clk) begin
    probe_q <= !rst && check_valid;
    watched_q <= watched_checks;
    probe_slot_q <= read_id;
    commit_cycle_q <= !rst && commit_cycle;
    // Only the load's first forwarding verdict counts. The queue may still show
    // later ones while the load's result waits behind the other load's.
    if (rst) forwarded_q <= 1'b0;
    else if (forwards) forwarded_q <= 1'b1;
    forward_on_commit_q <= !rst && forwards && !forwarded_q && commit_cycle;
    forward_after_commit_q <= !rst && forwards && !forwarded_q && commit_cycle_q;
    if (rst) begin
      kept_live_q <= 1'b0;
      kept_pushed_q <= 1'b0;
      kept_returned_q <= 1'b0;
    end else begin
      if (read_kept && commit_cycle_q && watched_q && op_covers[StoreA] && !op_covers[LoadA] &&
          op_dword[LoadA] == watch_dword) begin
        kept_live_q   <= 1'b1;
        kept_slot_q   <= probe_slot_q;
        kept_pushed_q <= push_byte;
      end else if (kept_response) kept_live_q <= 1'b0;
      else if (kept_live_q && push_byte) kept_pushed_q <= 1'b1;
      if (kept_response && kept_pushed_q) kept_returned_q <= 1'b1;
    end
    if (!rst) begin
      // The probe, or the read it launches, meets the registered commit.
      c_probe_on_commit : cover (check_valid && commit_q && !commit_2_q && watched_checks);
      c_probe_on_paired_commit :
      cover (check_valid && commit_q && commit_2_q && watched_checks && op_covers[StoreA] &&
             op_covers[StoreB] && op_covers[Watched]);
      c_kept_after_commit : cover (read_kept && commit_cycle_q && watched_q);
      // The verdict or the forwarded value is used on the registered commit.
      c_kept_on_commit : cover (read_kept && commit_cycle && !commit_cycle_q && watched_q);
      c_forward_on_commit :
      cover (forward_on_commit_q && lq_complete.valid && complete_op == Watched);
      c_forward_after_commit :
      cover (forward_after_commit_q && lq_complete.valid && complete_op == Watched);
    end
  end
  if (WARM) begin : gen_warm
    // The store retires as the second operation of the first load's cycle.
    always_ff @(posedge i_clk)
      if (!rst)
        c_probe_on_second_commit : cover (check_valid && !commit_q && commit_2_q && watched_checks);
  end else begin : gen_after_stores
    // The stored byte reaches the L1D while the kept read is in flight, and the
    // second load then returns it.
    always_ff @(posedge i_clk)
      if (!rst)
        c_kept_read_across_drain :
        cover (kept_returned_q && lq_complete.valid && complete_op == LoadB && op_covers[LoadB] &&
               !op_covers[StoreB] && initial_byte != after_b);
  end
endmodule
