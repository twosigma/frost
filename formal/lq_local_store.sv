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

// One aligned LD to the dword of two committed stores. The first allocates
// the L0 line. The second drains with an arbitrary mask around address issue.
// The holder stays live throughout, including while the load result stalls.
module lq_local_store (
    input logic i_clk,
    input logic i_recover,
    input logic i_accept
);
  localparam int unsigned TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned HashLsb  = 3 + $clog2(riscv_pkg::NormalLqL0Depth);
  (* anyconst *) logic [TagWidth-1:0] head;
  (* anyconst *) logic [1:0] dword;
  (* anyconst *) logic [63:0] first_data, second_data, forward_data;
  (* anyconst *)logic [7:0] mask;
  (* anyconst *)logic [1:0] delay_cycles;
  (* anyconst *) logic sq_match, sq_complete, unrelated;
  wire [TagWidth-1:0] load_tag = head + TagWidth'(2);
  wire [63:0] addr = riscv_pkg::DdrBase + 64'h1a40 + 64'({dword, 3'b000});
  wire [2:0] index_lo = addr[5:3] ^ addr[HashLsb+:3];
  wire [1:0] words = {|mask[7:4], |mask[3:0]};
  wire [7:0] word_mask = 8'(words) << {dword, 1'b0};
  logic [63:0] merged;
  for (genvar b = 0; b < 8; b++) begin : gen_bytes
    assign merged[8*b+:8] = mask[b] ? second_data[8*b+:8] : first_data[8*b+:8];
  end

  logic [3:0] cycle = '0;
  wire rst = cycle == 0;
  wire warm = cycle == 1;
  wire drain = cycle == 3 + 4'(delay_cycles);
  wire push = warm || drain;
  logic drained_q, writing_q;
  logic [7:0] holder_mask_q;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    drained_q <= !rst && (drained_q || drain);
    writing_q <= drain;
    if (rst) holder_mask_q <= '0;
    else if (warm) holder_mask_q <= 8'h03 << {dword, 1'b0};
    else if (drain) holder_mask_q <= holder_mask_q | word_mask;
  end

  riscv_pkg::lq_alloc_req_t   alloc;
  riscv_pkg::lq_addr_update_t update;
  always_comb begin
    alloc = '0;
    alloc.valid = cycle == 2;
    alloc.rob_tag = load_tag;
    alloc.size = riscv_pkg::MEM_SIZE_DOUBLE;
    update = '0;
    update.valid = cycle == 4;
    update.rob_tag = load_tag;
    update.address = addr;
  end

  // A third, older SQ store may overlap the load. Its registered verdict
  // either supplies the whole LD or prevents both forms of completion.
  // A disjoint older store can share address bits [8:3] with the load.
  // It forces a real probe even though its full address does not match.
  // Until the drain the buffer also vetoes exclusion at capture.
  wire sq_live = sq_match || unrelated;
  wire sq_empty = drained_q && !sq_live;
  logic capture, probed_q;
  always_ff @(posedge i_clk) probed_q <= !rst && capture;
  wire known = probed_q && drained_q;
  riscv_pkg::sq_forward_result_t forward;
  always_comb begin
    forward = '0;
    forward.match = probed_q && sq_match;
    forward.can_forward = forward.match && sq_complete;
    forward.data = forward_data;
  end

  // Early recovery at the head kills the younger load, including a result
  // already waiting for the adapter. Acceptance can stall on any cycle.
  riscv_pkg::fu_complete_t result;
  logic accepted_q, killed_q;
  wire kill = cycle >= 4 && !accepted_q && !killed_q && i_recover;
  wire accept = result.valid && i_accept;
  always_ff @(posedge i_clk) begin
    accepted_q <= !rst && (accepted_q || accept);
    killed_q   <= !rst && (killed_q || kill);
  end

  logic held, read_en, hit, observe, staged;
  logic [TagWidth-1:0] observed_tag;
  logic [63:0] observed_addr;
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
      .fv_hold(held),
      .i_coherent_block_valid({7'b0, |holder_mask_q}),
      .i_coherent_block_addr({8{addr}}),
      .i_coherent_block_word_mask({56'b0, holder_mask_q}),
      .i_coherent_store_push(push),
      .i_coherent_store_push_addr(addr),
      .i_alloc(alloc),
      .i_alloc_2('0),
      .i_addr_update(update),
      .i_pre_issue_rob_tag(load_tag),
      .i_pre_issue_rob_tags({8{load_tag}}),
      .i_pre_issue_sel('0),
      .i_pre_issue_needs_lq(cycle == 3),
      .i_pre_issue_ready('0),
      .i_pre_issue_entry_tags('0),
      .i_pre_issue_direct(1'b1),
      .i_pre_issue_direct_tag(load_tag),
      .o_sq_check_capture_valid(capture),
      .i_sq_all_older_addrs_known(known),
      .i_sq_forward(forward),
      .i_sq_empty(sq_empty),
      .i_sq_committed_empty(drained_q),
      .i_sq_exclude_live(riscv_pkg::SqDepth'(sq_live)),
      .i_sq_exclude_single(riscv_pkg::SqDepth'(sq_live)),
      .i_sq_exclude_key((6 * riscv_pkg::SqDepth)'(addr[8:3])),
      .i_wbuf_block(!drained_q),
      .i_mem_read_data('0),
      .i_mem_read_valid(1'b0),
      .i_mem_read_is_cached(1'b1),
      .i_mem_read_id('0),
      .i_mem_bus_busy(push),
      .i_mem_request_pending(1'b0),
      .i_cached_resp_held(1'b0),
      .o_mem_read_en(read_en),
      .o_l0_hit(hit),
      .o_coh_observe_valid(observe),
      .o_coh_observe_rob_tag(observed_tag),
      .o_coh_observe_addr(observed_addr),
      .o_fu_complete(result),
      .o_fu_complete_staged(staged),
      .i_result_accepted(accept),
      .i_adapter_result_pending(1'b0),
      .i_rob_head_tag(head),
      .i_sc_clear_reservation(1'b0),
      .i_reservation_snoop_invalidate(1'b0),
      .i_trap_misaligned_accesses(1'b0),
      .i_amo_mem_write_done(1'b0),
      .i_flush_en(kill),
      .i_flush_tag(head),
      .i_flush_all(1'b0),
      .i_full_flush(1'b0),
      .i_early_recovery_flush(kill),
      .i_cache_invalidate_valid(push),
      .i_cache_invalidate_addr(addr),
      .i_cache_drain(push),
      .i_cache_drain_addr(addr),
      .i_cache_invalidate_index_lo(index_lo),
      .i_cache_store_data(warm ? first_data : second_data),
      .i_cache_store_strb(warm ? 8'hff : mask),
      .i_l0_hit_allowed(1'b1),
      .i_coh_inval_valid(1'b0),
      .i_coh_inval_addr('0),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse(1'b0),
      .i_coh_query_addr('0)
  );

  // A push with no checked byte poisons the whole group. No memory
  // response is needed or permitted for this program.
  wire blocked = mask == 0 || (sq_match && !sq_complete);
  logic observed_q, hit_q, waited_q, early_probe_q;
  always_ff @(posedge i_clk) begin
    waited_q <= !rst && (waited_q || (writing_q && held && capture && !observe));
    early_probe_q <= !rst && (early_probe_q || (capture && !drained_q && !drain));
    observed_q <= !rst && (observed_q || observe);
    hit_q <= !rst && (hit_q || (hit && held && observe));
    if (!rst) begin
      p_no_read : assert (!read_en);
      if (hit) p_hit : assert (observe && !sq_match && drained_q && !writing_q);
      if (observe) begin
        p_observation :
        assert (held && !observed_q && observed_tag == load_tag &&
            observed_addr == addr && !blocked && (hit != sq_match));
      end
      p_no_killed : assert (!(kill || killed_q) || !result.valid);
      if (result.valid) begin
        p_owner :
        assert (observed_q && !accepted_q && !blocked &&
            !result.exception && result.tag == load_tag);
        p_value : assert (result.value == (sq_match ? forward_data : merged));
      end
      if (cycle == 11 && !killed_q && !kill && !blocked)
        p_progress : assert (accepted_q || result.valid);

      c_merge :
      cover (delay_cycles != 0 && waited_q && accept && hit_q && result.value == merged &&
          merged != first_data && merged != second_data);
      c_unrelated :
      cover (delay_cycles != 0 && hit && held && !sq_empty && known && !forward.match);
      c_forward :
      cover (delay_cycles != 0 && accept && sq_match && !hit_q && result.value == forward_data &&
          result.value != merged);
      c_kill : cover (delay_cycles != 0 && kill && staged && hit_q && !result.valid);
      c_partial :
      cover (delay_cycles != 0 && cycle == 11 && !killed_q && !kill && |mask &&
          sq_match && !sq_complete && !observed_q && probed_q);
      c_unqualified :
      cover (early_probe_q && delay_cycles != 0 && cycle == 11 && !killed_q && !kill && mask == 0 &&
          sq_match && sq_complete && !observed_q);
    end
  end
endmodule
