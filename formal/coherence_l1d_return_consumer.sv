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

// Compose the producer guarantee at the cached response pins. The ID is
// common even on idle cycles. The invalid payload can change on every edge.
// All consumer register outputs are free, including fast_read_valid, slot
// ownership, pending kills, CDB occupancy and the retained AMO state.
module coherence_l1d_return_consumer (
    input logic i_clk,
    input logic i_rst,
    input logic cached,
    input logic [2:0] id,
    input logic [63:0] live_data,
    input logic live_error,
    input logic [63:0] idle_data,
    input logic idle_error,
    input logic [63:0] fast_data,
    input logic uncached,
    input logic [63:0] uncached_data,
    input logic [1:0] status,
    input logic early,
    trap,
    flush,
    input logic flush_all,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] head_tag,
    flush_tag,
    input logic accepted,
    input logic invalidate,
    block,
    snoop,
    cut,
    input logic [63:0] store_addr,
    snoop_addr,
    cut_addr
);
  wire ready, held, valid, error, from_slot;
  wire [63:0] data;
  wire [ 2:0] slot;
  data_mem_request_router #(
      .VARIABLE_UNCACHED(1)
  ) router (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_flush_all(flush_all),
      .i_data_mem_rd_data(fast_data),
      .i_uncached_read_valid(uncached),
      .i_uncached_read_data(uncached_data),
      .i_uncached_read_status(status),
      .i_cached_read_valid(cached),
      .i_cached_read_id(id),
      .i_cached_read_data(cached ? live_data : idle_data),
      .i_cached_read_error(cached ? live_error : idle_error),
      .o_cached_read_ready(ready),
      .o_cached_read_held(held),
      .o_lq_mem_read_valid(valid),
      .o_lq_mem_read_error(error),
      .o_lq_mem_read_data(data),
      .o_lq_mem_read_id(slot),
      .o_lq_mem_read_is_cached(from_slot)
  );

  load_queue #(
      .MEM_RESPONSE_ERRORS(1),
      .CACHE_UNCACHED_DATA(0),
      .CACHE_NORMAL_MEMORY(1),
      .PROBE_LAUNCH(1)
  ) lq (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_rob_head_tag(head_tag),
      .i_flush_tag(flush_tag),
      .i_early_recovery_flush(early),
      .i_trap_misaligned_accesses(trap),
      .i_flush_en(flush),
      .i_flush_all(flush_all),
      .i_result_accepted(accepted),
      .i_cache_invalidate_valid(invalidate),
      .i_cache_invalidate_block(block),
      .i_cache_invalidate_addr(store_addr),
      .i_coh_inval_valid(snoop),
      .i_coh_inval_addr(snoop_addr),
      .i_coherent_cut_hold(cut),
      .i_coherent_cut_capture_addr(cut_addr),
      .i_cached_resp_held(held),
      .i_mem_read_valid(valid),
      .i_mem_read_id(slot),
      .i_mem_read_data(data),
      .i_mem_read_error(error),
      .i_mem_read_is_cached(from_slot)
  );

  // No reference term uses the raw idle bus. Higher-priority winners
  // supply their own value even if a cached packet is waiting.
  wire fast = router.fast_read_valid;
  wire ref_valid = fast || uncached || cached;
  wire ref_cached = cached && !(fast || uncached);
  wire ref_error = !fast && (uncached ? |status : cached && live_error);
  wire [63:0] ref_data = fast ? fast_data : uncached ? uncached_data : live_data;
  wire live = ref_cached ? lq.cs_valid[id] && !lq.cs_drop[id] && !lq.cs_spec[id] &&
      lq.lq_valid[lq.cs_idx[id]] : lq.mem_outstanding && !lq.drop_mem_response_pending &&
      lq.lq_valid[lq.fast_idx];
  wire accept = ref_valid && live && !flush_all && !lq.issued_entry_flushed;
  wire publish = accept && !ref_error && !lq.issued_is_amo && !flush &&
      lq.cdb_stage_slot_available && !lq.issue_cdb_fire;

  wire [63:0] extracted;
  load_unit reference_lane (
      .i_is_load_byte(lq.lu_is_byte),
      .i_is_load_halfword(lq.lu_is_half),
      .i_is_load_unsigned(lq.lu_is_unsigned),
      .i_data_memory_address(lq.issued_addr),
      .i_data_memory_read_data(ref_data),
      .o_data_loaded_from_memory(extracted)
  );
  wire wide = lq.issued_size == riscv_pkg::MEM_SIZE_DOUBLE;
  wire [63:0] result = wide ? ref_data : extracted;
  wire [63:0] boxed = lq.issued_size == riscv_pkg::MEM_SIZE_HALF ?
      {48'hffffffffffff, extracted[15:0]} : {32'hffffffff, extracted[31:0]};
  wire [31:0] amo_word = lq.issued_addr[2] ? ref_data[63:32] : ref_data[31:0];

  always_comb begin
    p_ready : assert (ready == !(fast || uncached) && held == (cached && !ready));
    p_route :
    assert (valid == ref_valid && error == ref_error &&
        from_slot == ref_cached && lq.resp_slot == id && lq.resp_from_slot == ref_cached);
    if (valid || ref_valid) p_beat : assert (data == ref_data);
    if (!ref_valid)
      p_idle :
      assert (!lq.cache_fill_valid && !lq.cdb_value_select_response &&
          !lq.drop_mem_response_now && !lq.full_flush_response_drain);
    p_accept : assert (lq.accept_mem_response == accept);
    p_write : assert (lq.lq_data_we[0] == (accept && !lq.issued_is_amo));
    if (lq.lq_data_we[0]) p_result : assert (lq.lq_data_wd[0] == result);
    p_fill :
    assert (lq.cache_fill_write == (ref_valid && !ref_error &&
        (ref_cached ? lq.cache_fill_if_slot : lq.cache_fill_if_fast)));
    if (lq.cache_fill_write) p_fill_data : assert (lq.cache_fill_data == ref_data);
    p_bypass : assert (lq.resp_bypass_fire == publish);
    if (publish) p_cdb : assert (lq.cdb_value_next == (lq.issued_is_fp && !wide ? boxed : result));
    p_amo :
    assert (lq.amo_response_capture ==
        (accept && !ref_error && lq.issued_is_amo && lq.amo_state == 0));
    if (lq.amo_response_capture)
      p_operand :
      assert (lq.amo_response_old_value == (wide ? ref_data : {{32{amo_word[31]}}, amo_word}));
    p_reservation :
    assert (lq.reservation_set == (accept && !ref_error &&
        lq.issued_is_lr && !lq.issued_is_amo && !lq.issued_lr_suppressed));
  end
endmodule
