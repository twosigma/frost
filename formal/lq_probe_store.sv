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

// An older committed store has left the SQ for the write buffer. A younger
// load misses the L0 and probes the buffer before the drain. The L1D hit
// response can still contain the old beat. Program order and byte overlap
// determine which answer may be used, independently of the LQ verdict.
module lq_probe_store (
    input logic i_clk
);
  localparam logic [63:0] Addr = 64'h8000_0000;
  localparam logic [riscv_pkg::ReorderBufferTagWidth-1:0] LoadTag = 2;
  localparam logic [3:0] Launch = 7;
  localparam logic [3:0] Answer = Launch + 4;
  localparam int unsigned Slots = riscv_pkg::CachedLoadSlots;
  localparam int unsigned SlotBits = riscv_pkg::CachedLoadSlotBits;
  (* anyconst *) logic [1:0] delay_cycles;
  (* anyconst *) logic [63:0] old_beat, store_data;
  (* anyconst *) logic byte_load, partial_store;
  // LD after SD forwards all bytes. LD after SB must wait. LBU after
  // SB to the next byte can use the old low byte of the same word.
  wire [7:0] store_mask = byte_load ? 8'h02 : partial_store ? 8'h01 : 8'hff;
  wire [7:0] load_mask = byte_load ? 8'h01 : 8'hff;
  wire disjoint = !(|(load_mask & store_mask));
  wire complete = (load_mask & store_mask) == load_mask;
  wire partial = !disjoint && !complete;
  wire [63:0] expected = disjoint ? {56'b0, old_beat[7:0]} : store_data;
  logic [3:0] cycle = '0;
  wire rst = cycle == 0;
  wire [3:0] arrival = Launch + 1 + 4'(delay_cycles);
  always_ff @(posedge i_clk) cycle <= cycle + 1'b1;

  // One registered SQ write. Its acknowledgement precedes allocation of
  // the load. There are no other SQ entries, so only the buffer can match.
  // Supply downstream credit one edge before the selected drain cycle.
  logic sq_done, write_done, credit, push, empty, pending;
  logic blocked, capture, veto, exclude_block;
  logic [15:0] present_a, present_b;
  logic [63:0] check_addr, write_addr, write_data;
  logic [7:0] write_mask;
  logic [2:0] index_lo;
  logic [7:0] holders;
  logic [7:0][31:0] sectors;
  logic [7:0][7:0] words;
  riscv_pkg::mem_size_e check_size;
  riscv_pkg::sq_forward_result_t forward;
  store_wbuf buffer (
      .i_clk,
      .i_rst_n(!rst),
      .i_fence(1'b0),
      .i_sq_write_en(cycle == 2),
      .i_sq_write_addr(Addr + 64'(byte_load)),
      .i_sq_write_data(store_data),
      .i_sq_write_byte_en(store_mask),
      .i_sq_write_size(complete ? riscv_pkg::MEM_SIZE_DOUBLE : riscv_pkg::MEM_SIZE_BYTE),
      .i_sq_write_buffered(1'b1),
      .i_sq_write_is_cached(1'b1),
      .i_sq_write_is_mmio(1'b0),
      .i_sq_write_sc(1'b0),
      .i_sq_write_zero(1'b0),
      .i_sq_write_more(1'b0),
      .i_sq_write_tag('0),
      .o_sq_write_done(sq_done),
      .o_sq_store_pending(pending),
      .i_l1d_store_ready(credit && cycle >= arrival - 1),
      .i_l1d_store_pending(|holders),
      .o_write_en(push),
      .o_write_addr(write_addr),
      .o_write_data(write_data),
      .o_write_byte_en(write_mask),
      .o_drain_index_lo(index_lo),
      .i_write_done(write_done),
      .i_write_error(1'b0),
      .i_check_capture_valid(capture),
      .i_check_addr(check_addr),
      .i_check_size(check_size),
      .o_forward(forward),
      .o_fill_veto(veto),
      .i_lq_launch_blocked(blocked),
      .o_empty(empty),
      .o_exclude_present_a(present_a),
      .o_exclude_present_b(present_b),
      .o_exclude_block(exclude_block)
  );

  // The L1D accepts the drain and holds its record through the response.
  // As in the core, a plain push occupies the memory port on that edge.
  coherence_store_buffer records (
      .i_clk,
      .i_rst(rst),
      .i_push(push),
      .i_addr(write_addr[31:0]),
      .i_data(write_data),
      .i_mask(write_mask),
      .i_tag('0),
      .i_pop(1'b0),
      .i_seal(1'b0),
      .i_seal_index('0),
      .i_acquire(1'b0),
      .i_acquire_index('0),
      .i_acquire_ep('0),
      .o_ready(credit),
      .o_done(write_done),
      .o_valid(holders),
      .o_addr(sectors),
      .o_block_word_mask(words)
  );
  logic [7:0][63:0] holder_addr;
  for (genvar h = 0; h < 8; h++) begin : gen_addr
    assign holder_addr[h] = 64'(sectors[h]);
  end

  riscv_pkg::lq_alloc_req_t   alloc;
  riscv_pkg::lq_addr_update_t update;
  always_comb begin
    alloc = '0;
    alloc.valid = cycle == Launch - 3;
    alloc.rob_tag = LoadTag;
    alloc.size = byte_load ? riscv_pkg::MEM_SIZE_BYTE : riscv_pkg::MEM_SIZE_DOUBLE;
    update = '0;
    update.valid = cycle == Launch - 1;
    update.rob_tag = LoadTag;
    update.address = Addr;
  end

  // A hit uses the request, stage 2, stage 3 and output registers of
  // coherence_l1d. Return even a dropped request under its original ID.
  logic read_en, launch, verdict, kept, held, hit, fill, captured_q, owed_q;
  logic [Slots-1:0] live;
  logic [SlotBits-1:0] read_id, slot_q;
  logic [63:0] read_addr;
  wire response = cycle == Answer && owed_q;
  riscv_pkg::fu_complete_t result;
  always_ff @(posedge i_clk) begin
    captured_q <= !rst && capture;
    owed_q <= !rst && (read_en || (owed_q && !response));
    if (read_en) slot_q <= read_id;
  end
  load_queue #(
      .CACHE_NORMAL_MEMORY(1'b1),
      .PREISSUE_CANDIDATES(1'b1),
      .PREISSUE_SEL_WIDTH(3),
      .PREISSUE_READY_PICK(1'b1),
      .PREISSUE_READY_ONEHOT(1'b1),
      .L0_CACHE_DEPTH(riscv_pkg::NormalLqL0Depth),
      .L0_STORE_INDEX_IN(1'b1),
      .L0_STORE_DEFER(1'b1),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1),
      .MEM_RESPONSE_ERRORS(1'b1),
      .CACHE_UNCACHED_DATA(1'b0),
      .REGISTERED_SECTOR_MATCH(1'b1),
      .STORE_STRB_PMA_CHECKED(1'b1),
      .PROBE_LAUNCH(1'b1)
  ) dut (
      .i_clk,
      .i_rst_n(!rst),
      .fv_launch(launch),
      .fv_verdict(verdict),
      .fv_keep(kept),
      .fv_hold(held),
      .fv_live(live),
      .i_coherent_block_valid(holders),
      .i_coherent_block_addr(holder_addr),
      .i_coherent_block_word_mask(words),
      .i_coherent_store_push(push),
      .i_coherent_store_push_addr(write_addr),
      .i_alloc(alloc),
      .i_alloc_2('0),
      .i_addr_update(update),
      .i_pre_issue_rob_tag(LoadTag),
      .i_pre_issue_rob_tags({8{LoadTag}}),
      .i_pre_issue_sel('0),
      .i_pre_issue_needs_lq(cycle == Launch - 2),
      .i_pre_issue_ready('0),
      .i_pre_issue_entry_tags('0),
      .i_pre_issue_direct(1'b1),
      .i_pre_issue_direct_tag(LoadTag),
      .o_sq_check_capture_valid(capture),
      .o_sq_check_addr(check_addr),
      .o_sq_check_size(check_size),
      .i_sq_all_older_addrs_known(captured_q),
      .i_sq_forward(forward),
      .i_sq_empty(empty),
      .i_sq_committed_empty(!pending),
      .i_wbuf_present_a(present_a),
      .i_wbuf_present_b(present_b),
      .i_wbuf_block(exclude_block),
      .i_wbuf_fill_veto(veto),
      .i_mem_read_data(old_beat),
      .i_mem_read_valid(response),
      .i_mem_read_is_cached(1'b1),
      .i_mem_read_id(slot_q),
      .i_mem_bus_busy(push),
      .i_mem_request_pending(1'b0),
      .i_cached_resp_held(1'b0),
      .o_mem_read_en(read_en),
      .o_mem_read_addr(read_addr),
      .o_mem_read_id(read_id),
      .o_mem_launch_blocked(blocked),
      .o_l0_hit(hit),
      .o_l0_fill(fill),
      .o_fu_complete(result),
      .i_result_accepted(result.valid),
      .i_adapter_result_pending(1'b0),
      .i_rob_head_tag(LoadTag),
      .i_sc_clear_reservation(1'b0),
      .i_reservation_snoop_invalidate(1'b0),
      .i_trap_misaligned_accesses(1'b0),
      .i_amo_mem_write_done(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_flush_all(1'b0),
      .i_full_flush(1'b0),
      .i_early_recovery_flush(1'b0),
      .i_cache_invalidate_valid(push),
      .i_cache_invalidate_addr(write_addr),
      .i_cache_drain(push),
      .i_cache_drain_addr(write_addr),
      .i_cache_invalidate_index_lo(index_lo),
      .i_cache_store_data(write_data),
      .i_cache_store_strb(push ? write_mask : '0),
      .i_l0_hit_allowed(1'b1),
      .i_coh_inval_valid(1'b0),
      .i_coh_inval_addr('0),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse(1'b0),
      .i_coh_query_addr('0)
  );

  // The FV041 slot monitor tracks the fixed address and ROB tag above.
  // Even when the requested byte is safe, the whole beat cannot fill L0.
  wire expect_live = disjoint && cycle > Launch + 1 && cycle <= Answer;
  logic [3:0] pushed_at_q;
  logic done_q, launched_q, answered_q, kept_q;
  always_ff @(posedge i_clk) begin
    if (rst) pushed_at_q <= '0;
    else if (push && launched_q && |write_mask) pushed_at_q <= cycle - Launch;
    done_q <= !rst && (done_q || result.valid);
    launched_q <= !rst && (launched_q || (launch && read_en && capture));
    answered_q <= !rst && (answered_q || response);
    kept_q <= !rst && (kept_q || kept);
    if (!rst) begin
      p_store :
      assert (sq_done == (cycle == 3) && push == (cycle == arrival) &&
          (!push || (write_mask == store_mask && write_data == store_data && write_addr == Addr)));
      p_record :
      assert (write_done == (cycle == arrival + 1) &&
          holders == 8'(cycle > arrival) && (!holders[0] ||
          (holder_addr[0] == Addr && words[0] == (complete ? 8'h03 : 8'h01))));
      p_launch :
      assert (read_en == (cycle == Launch) && launch == read_en &&
          (!read_en || (capture && veto && !empty && !held && read_addr == Addr)));
      p_verdict : assert (verdict == (cycle == Launch + 1) && kept == (verdict && disjoint));
      if (verdict)
        p_buffer :
        assert (!held && captured_q && forward.match == !disjoint &&
            forward.can_forward == complete && (!complete || forward.data == store_data));
      p_slot : assert (live == (expect_live ? Slots'(1) << slot_q : '0));
      p_no_l0 : assert (!hit && !fill);
      if (result.valid)
        p_result :
        assert (!done_q && !result.exception && result.tag == LoadTag &&
            ((complete && cycle > Launch + 1 && cycle < Answer) ||
             (disjoint && answered_q)) && result.value == expected);
      if (cycle == Answer + 3) p_progress : assert (answered_q && done_q == !partial);
    end
  end

  // Witness every push position, including the verdict and the response.
  wire witness = cycle == Answer + 3 && launched_q && answered_q && holders[0];
  wire saw_keep = witness && disjoint && kept_q && done_q && old_beat[15:8] != store_data[15:8];
  wire saw_forward = witness && complete && !kept_q && done_q && old_beat != store_data;
  wire saw_wait = witness && partial && !kept_q && !done_q && held &&
      old_beat[7:0] != store_data[7:0];
  always_ff @(posedge i_clk) begin
    c_keep_1 : cover (saw_keep && pushed_at_q == 1);
    c_keep_2 : cover (saw_keep && pushed_at_q == 2);
    c_keep_3 : cover (saw_keep && pushed_at_q == 3);
    c_keep_4 : cover (saw_keep && pushed_at_q == 4);
    c_forward_1 : cover (saw_forward && pushed_at_q == 1);
    c_forward_2 : cover (saw_forward && pushed_at_q == 2);
    c_forward_3 : cover (saw_forward && pushed_at_q == 3);
    c_forward_4 : cover (saw_forward && pushed_at_q == 4);
    c_wait_1 : cover (saw_wait && pushed_at_q == 1);
    c_wait_2 : cover (saw_wait && pushed_at_q == 2);
    c_wait_3 : cover (saw_wait && pushed_at_q == 3);
    c_wait_4 : cover (saw_wait && pushed_at_q == 4);
  end
endmodule
