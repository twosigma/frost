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

// In 12 frames we vary aligned load width and offset, extension and L0
// permission, allow cut, atomic, invalidation and admission after warm-up,
// permit block invalidation only on the second push and force busy on pushes,
// with zero explicit formal assumptions.
module lq_local_store_ext (
    input logic i_clk,
    input logic i_recover,
    input logic i_accept,
    input logic i_cut_hold,
    input logic i_atomic_live,
    input logic i_coh_inval,
    input logic i_zero_block,
    input logic i_coh_admit,
    input logic i_l0_allowed,
    input logic i_extra_bus_busy
);
  localparam int unsigned TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned HashLsb  = 3 + $clog2(riscv_pkg::NormalLqL0Depth);
  (* anyconst *) logic [TagWidth-1:0] head;
  (* anyconst *) logic [1:0] dword;
  (* anyconst *) logic [2:0] byte_off;
  (* anyconst *) logic [1:0] load_size_raw;
  (* anyconst *) logic load_unsigned;
  (* anyconst *) logic [63:0] first_data, second_data, forward_data;
  (* anyconst *)logic [7:0] mask;
  (* anyconst *)logic [1:0] delay_cycles;
  (* anyconst *) logic sq_match, sq_complete, unrelated;

  wire riscv_pkg::mem_size_e load_size = riscv_pkg::mem_size_e'(load_size_raw);

  // Mask low address bits for natural alignment with zero explicit formal assumptions.
  wire [2:0] aligned_off =
      (load_size == riscv_pkg::MEM_SIZE_DOUBLE) ? 3'b000 :
      (load_size == riscv_pkg::MEM_SIZE_WORD)   ? {byte_off[2], 2'b00} :
      (load_size == riscv_pkg::MEM_SIZE_HALF)   ? {byte_off[2:1], 1'b0} :
      byte_off;

  wire [TagWidth-1:0] load_tag = head + TagWidth'(2);
  wire [63:0] dword_addr = riscv_pkg::DdrBase + 64'h1a40 + 64'({dword, 3'b000});
  wire [63:0] load_addr = dword_addr + 64'(aligned_off);
  wire [2:0] index_lo = dword_addr[5:3] ^ dword_addr[HashLsb+:3];
  wire [1:0] words = {|mask[7:4], |mask[3:0]};
  wire [7:0] word_mask = 8'(words) << {dword, 1'b0};

  logic [63:0] merged;
  for (genvar b = 0; b < 8; b++) begin : gen_bytes
    assign merged[8*b+:8] = mask[b] ? second_data[8*b+:8] : first_data[8*b+:8];
  end

  function automatic logic [63:0] extract_val(input logic [63:0] raw_dword, input logic [2:0] off,
                                              input riscv_pkg::mem_size_e sz, input logic is_uns);
    logic [63:0] shifted;
    shifted = raw_dword >> {off, 3'b000};
    unique case (sz)
      riscv_pkg::MEM_SIZE_BYTE:
      extract_val = is_uns ? {56'b0, shifted[7:0]} : {{56{shifted[7]}}, shifted[7:0]};
      riscv_pkg::MEM_SIZE_HALF:
      extract_val = is_uns ? {48'b0, shifted[15:0]} : {{48{shifted[15]}}, shifted[15:0]};
      riscv_pkg::MEM_SIZE_WORD:
      extract_val = is_uns ? {32'b0, shifted[31:0]} : {{32{shifted[31]}}, shifted[31:0]};
      default: extract_val = shifted;
    endcase
  endfunction

  logic [3:0] cycle = '0;
  wire rst = cycle == 0;
  wire warm = cycle == 1;
  wire drain = cycle == 3 + 4'(delay_cycles);
  wire push = warm || drain;
  wire block_inval = drain && i_zero_block;
  wire cut_active = !rst && !warm && i_cut_hold;
  wire atomic_active = !rst && !warm && i_atomic_live;
  wire coh_inval_active = !rst && !warm && i_coh_inval;
  wire coh_admit_active = !rst && !warm && i_coh_admit;

  logic drained_q, drained_prev_q;
  logic [7:0] holder_mask_q;
  logic inval_not_refilled_q, zero_seen_q, cut_on_push_q, atomic_seen_q;
  logic any_cut_q, any_atomic_q, any_inval_q, any_admit_q;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    drained_q <= !rst && (drained_q || drain);
    drained_prev_q <= !rst && drained_q;
    if (rst) begin
      holder_mask_q <= '0;
      inval_not_refilled_q <= 1'b0;
      zero_seen_q <= 1'b0;
      cut_on_push_q <= 1'b0;
      atomic_seen_q <= 1'b0;
      any_cut_q <= 1'b0;
      any_atomic_q <= 1'b0;
      any_inval_q <= 1'b0;
      any_admit_q <= 1'b0;
    end else begin
      if (warm) holder_mask_q <= 8'h03 << {dword, 1'b0};
      else if (drain) holder_mask_q <= block_inval ? 8'hFF : (holder_mask_q | word_mask);
      if (coh_inval_active) begin
        inval_not_refilled_q <= 1'b1;
      end else if (drain && !block_inval && !cut_active && (&mask)) begin
        inval_not_refilled_q <= 1'b0;
      end
      if (block_inval) zero_seen_q <= 1'b1;
      if (drain && cut_active) cut_on_push_q <= 1'b1;
      if (atomic_active) atomic_seen_q <= 1'b1;
      if (cut_active) any_cut_q <= 1'b1;
      if (atomic_active) any_atomic_q <= 1'b1;
      if (coh_inval_active) any_inval_q <= 1'b1;
      if (coh_admit_active) any_admit_q <= 1'b1;
    end
  end

  riscv_pkg::lq_alloc_req_t   alloc;
  riscv_pkg::lq_addr_update_t update;
  always_comb begin
    alloc = '0;
    alloc.valid = cycle == 2;
    alloc.rob_tag = load_tag;
    alloc.size = load_size;
    alloc.sign_ext = !load_unsigned;
    update = '0;
    update.valid = cycle == 4;
    update.rob_tag = load_tag;
    update.address = load_addr;
  end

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

  riscv_pkg::fu_complete_t result;
  logic accepted_q, killed_q;
  wire kill = cycle >= 4 && !accepted_q && !killed_q && i_recover;
  wire accept = result.valid && i_accept;
  always_ff @(posedge i_clk) begin
    accepted_q <= !rst && (accepted_q || accept);
    killed_q   <= !rst && (killed_q || kill);
  end

  logic held, read_en, hit, observe, staged;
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
      .i_coherent_cut_hold(cut_active),
      .i_coherent_cut_addr(dword_addr),
      .i_coherent_cut_capture_addr(dword_addr),
      .i_coherent_atomic_live(atomic_active),
      .i_coherent_block_valid({7'b0, |holder_mask_q}),
      .i_coherent_block_addr({8{dword_addr}}),
      .i_coherent_block_word_mask({56'b0, holder_mask_q}),
      .i_coherent_store_push(push),
      .i_coherent_store_push_addr(dword_addr),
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
      .i_sq_exclude_key((6 * riscv_pkg::SqDepth)'(dword_addr[8:3])),
      .i_wbuf_block(!drained_q),
      .i_mem_read_data('0),
      .i_mem_read_valid(1'b0),
      .i_mem_read_is_cached(1'b1),
      .i_mem_read_id('0),
      .i_mem_bus_busy(push || i_extra_bus_busy),
      .i_mem_request_pending(1'b0),
      .i_cached_resp_held(1'b0),
      .o_mem_addr_valid(staged),
      .o_mem_read_en(read_en),
      .o_l0_hit(hit),
      .o_coh_observe_valid(observe),
      .o_fu_complete(result),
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
      .i_cache_invalidate_block(block_inval),
      .i_cache_invalidate_addr(dword_addr),
      .i_cache_drain(push),
      .i_cache_drain_addr(dword_addr),
      .i_cache_invalidate_index_lo(index_lo),
      .i_cache_store_data(warm ? first_data : second_data),
      .i_cache_store_strb(warm ? 8'hff : mask),
      .i_l0_hit_allowed(i_l0_allowed),
      .i_coh_inval_valid(coh_inval_active),
      .i_coh_inval_addr(dword_addr),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse(coh_admit_active),
      .i_coh_query_addr(dword_addr)
  );

  logic [63:0] expected_value;
  assign expected_value = extract_val(
      sq_match ? forward_data : merged, aligned_off, load_size, load_unsigned
  );

  // Staged, phase-2-ready, otherwise eligible local-hit attempt used to isolate each single veto.
  wire cut_ever = any_cut_q || cut_active;
  wire atomic_ever = any_atomic_q || atomic_active;
  wire inval_ever = any_inval_q || coh_inval_active;
  wire zero_ever = zero_seen_q || block_inval;
  wire admit_ever = any_admit_q || coh_admit_active;
  wire eligible_base = staged && held && drained_q && drained_prev_q && !sq_match && !unrelated &&
      (mask != 8'h00) && i_l0_allowed && !kill && !killed_q && !i_extra_bus_busy && !push;

  always_ff @(posedge i_clk) begin
    if (!rst) begin
      p_no_read_when_held : assert (!(read_en && held));
      if (hit) begin
        p_hit_safe_gates :
        assert (!cut_active && !atomic_active && !coh_inval_active &&
                !block_inval && !coh_admit_active);
        if (held) begin
          p_held_hit_not_poisoned :
          assert (!zero_seen_q && !cut_on_push_q && !atomic_seen_q &&
                  !inval_not_refilled_q && (mask != 8'h00));
        end
      end
      if (result.valid) begin
        p_result_value_exact : assert (result.value == expected_value);
        p_result_not_killed : assert (!kill && !killed_q);
      end

      c_result_byte_signed :
      cover (result.valid && (load_size == riscv_pkg::MEM_SIZE_BYTE) && !load_unsigned &&
             (aligned_off == 3'd5) && result.value[63] && held && !sq_match && drained_q);
      c_result_half_unsigned :
      cover (result.valid && (load_size == riscv_pkg::MEM_SIZE_HALF) && load_unsigned &&
             (aligned_off == 3'd6) && result.value[15] && !result.value[63] && held &&
             !sq_match && drained_q);
      c_result_word_signed :
      cover (result.valid && (load_size == riscv_pkg::MEM_SIZE_WORD) && !load_unsigned &&
             (aligned_off == 3'd4) && result.value[63] && held && !sq_match && drained_q);
      c_result_sq_forward : cover (result.valid && sq_match && sq_complete && held && drained_q);

      c_veto_cut_live :
      cover (eligible_base && cut_active && !any_cut_q && !atomic_ever && !inval_ever &&
             !zero_ever && !admit_ever && !hit && !observe);
      c_veto_cut_at_push :
      cover (eligible_base && cut_on_push_q && !cut_active && !atomic_ever && !inval_ever &&
             !zero_ever && !admit_ever && !hit && !observe);
      c_veto_atomic :
      cover (eligible_base && atomic_active && !any_atomic_q && !cut_ever && !inval_ever &&
             !zero_ever && !admit_ever && !hit && !observe);
      c_veto_inval :
      cover (eligible_base && coh_inval_active && !any_inval_q && !cut_ever && !atomic_ever &&
             !zero_ever && !admit_ever && !hit && !observe);
      c_veto_zero_block :
      cover (eligible_base && zero_seen_q && !block_inval && !cut_ever && !atomic_ever &&
             !inval_ever && !admit_ever && !hit && !observe);
      c_veto_admit :
      cover (eligible_base && coh_admit_active && !any_admit_q && !cut_ever && !atomic_ever &&
             !inval_ever && !zero_ever && !hit && !observe);
    end
  end
endmodule
