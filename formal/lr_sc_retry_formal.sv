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

// Dispatch and retirement of a constrained LR, SC, BNEZ loop. Only an
// actual nonzero MEM result starts the next iteration. The first two
// attempts can each lose their reservation. The third has a quiet line.
module lr_sc_retry_formal #(
    parameter bit COVER_MODE = 0
) (
    input logic i_clk
);
  localparam int TagBits = riscv_pkg::ReorderBufferTagWidth;
  localparam int RsDepth = riscv_pkg::MemRsDepth;
  (* anyconst *) logic cached, dword, upper;
  (* anyconst *) logic [TagBits-1:0] start_tag;
  (* anyconst *) logic [4:0] row;
  wire [63:0] addr = {32'b0, cached, 18'b0, 1'b1, 4'b0, row, !dword && upper, 2'b0};
  riscv_pkg::mem_size_e size;
  assign size = dword ? riscv_pkg::MEM_SIZE_DOUBLE : riscv_pkg::MEM_SIZE_WORD;
  logic [6:0] cycle = 0;
  wire reset = cycle == 0;
  typedef enum logic [3:0] {
    Allocate,
    Select,
    Address,
    WaitLoad,
    Invalidate,
    IssueSC,
    WaitSC,
    Retire,
    Notify,
    Install,
    Done
  } phase_e;
  phase_e phase;
  logic [1:0] attempt;
  logic failed;
  // Include the retry branch when advancing the circular tags.
  wire [TagBits-1:0] lr_tag = start_tag + TagBits'(attempt) * TagBits'(3);
  wire [TagBits-1:0] sc_tag = lr_tag + 1'b1;
  wire [TagBits-1:0] head = phase < IssueSC ? lr_tag : sc_tag;
  riscv_pkg::lq_alloc_req_t alloc;
  riscv_pkg::lq_addr_update_t update;
  riscv_pkg::rs_issue_t issue;
  always_comb begin
    alloc = '0;
    alloc.valid = !reset && phase == Allocate;
    alloc.is_lr = 1;
    alloc.sign_ext = 1;
    alloc.size = size;
    alloc.rob_tag = lr_tag;
    update = '0;
    update.valid = !reset && phase == Address;
    update.address = addr;
    update.rob_tag = lr_tag;
    issue = '0;
    issue.valid = !reset && phase == IssueSC;
    issue.rob_tag = sc_tag;
    issue.op = riscv_pkg::SC;
    issue.mem_size = size;
    issue.src1_value = addr;
  end
  wire select_lr = !reset && phase == Select;
  wire [RsDepth-1:0] ready = RsDepth'(select_lr);
  wire [RsDepth*TagBits-1:0] tags = (RsDepth * TagBits)'(lr_tag);
  // Choose no conflict, interference after LR, invalidation on a cached
  // return, or a lost reservation at the protected SC selection edge.
  // For local RAM the conflict always comes from a reservation snoop.
  (* anyconst *) logic [1:0] first_conflict, second_conflict;
  wire [1:0] conflict = attempt == 0 ? first_conflict : attempt == 1 ? second_conflict : 0;
  wire [1:0] failures = first_conflict == 0 ? 0 : second_conflict == 0 ? 1 : 2;
  wire success = conflict == 0;
  wire early = !success && cached && conflict == 2;
  wire late = !success && cached && conflict == 3;
  wire snoop = !reset && !success && !early && !late && phase == Invalidate;
  wire commit = !reset && phase == Retire;
  // The reservation logic sees the registered commit one cycle later.
  wire notify_commit = !reset && phase == Notify;

  // Independent stalls at LR launch, return, SC arbitration, coherent
  // acceptance, completion and installation. The two arbitration inputs
  // must clear together. Fairness in isolation would let them alternate.
  (* anyseq *) logic [6:0] stalls;
  wire [5:0] blocked_in = {stalls[6:4], |stalls[3:2], stalls[1:0]};
  wire [5:0] block_service;
  for (genvar i = 0; i < 6; i++) begin : gen_service
    logic [1:0] wait_q;
    assign block_service[i] = !COVER_MODE && wait_q < 2 && blocked_in[i];
    always_ff @(posedge i_clk) begin
      if (reset || !block_service[i]) wait_q <= 0;
      else wait_q <= wait_q + 1'b1;
    end
  end
  wire [6:0] stall = {block_service[5:3], stalls[3:2] & {2{block_service[2]}}, block_service[1:0]};
  logic load_req, load_full, load_empty, reserve;
  logic [63:0] load_addr, reservation;
  logic [2:0] reservation_size;
  riscv_pkg::mem_size_e load_size;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] request_id, return_id;
  logic pending_read, pending_sc;
  wire read_done = pending_read && !stall[1];
  logic arm, active, retired, sc_req, sc_ready, sc_success, sc_pending;
  logic [TagBits-1:0] arm_tag, owner, request_tag;
  logic [63:0] request_addr;
  logic [2:0] request_size;
  wire take = sc_req && !stall[4];
  wire write_done = pending_sc && !stall[5];
  wire invalidate = (early && read_done) || (late && arm && active);
  // Abstract the local L1D ownership decision and service time. An
  // unanswered request stays pending until service. An unissued request
  // never produces a response. Compare physical address and size again at
  // the responder, as in coherence_l1d.local_sc_match.
  wire resv_match = reserve && reservation == request_addr && reservation_size == request_size;
  // A successful cached SC keeps the home busy across retirement. The
  // responder can finish the write only after seeing the registered commit.
  logic install_pending;
  wire install = !reset && phase == Install && install_pending && !stall[6];
  wire live = pending_sc || install_pending;
  wire protected_head = active && owner == head;
  always_ff @(posedge i_clk) begin
    if (reset) begin
      install_pending <= 0;
      pending_read <= 0;
      pending_sc <= 0;
    end else begin
      if (write_done && sc_ready && resv_match) install_pending <= 1;
      if (install) install_pending <= 0;
      if (load_req) return_id <= request_id;
      pending_read <= load_req || (pending_read && !read_done);
      pending_sc   <= take || (pending_sc && !(write_done && sc_ready));
    end
  end

  riscv_pkg::reorder_buffer_commit_t bus;
  always_comb begin
    bus = '0;
    bus.tag = sc_tag;
  end
  logic clear_reservation, invalidate_reservation, discard;
  coherent_local_reservation_formal reservation_control (
      .commit_bus_q_valid(notify_commit),
      .commit_q_is_sc(1'b1),
      .commit_q_sc_failed(failed),
      .commit_bus_q(bus),
      .i_coherent_atomic_live(live),
      .o_coherent_sc_tag(request_tag),
      .i_coherent_sc_write_done(install),
      .l0_inv_valid(snoop || install),
      .l0_inv_block(1'b0),
      .lq_reservation_valid(reserve),
      .o_coherent_write_sc(install),
      .o_sq_mem_write_is_cached(cached),
      .l0_inv_addr(addr),
      .lq_reservation_addr(reservation),
      .sc_clear_reservation(clear_reservation),
      .reservation_snoop_invalidate(invalidate_reservation),
      .sc_discard(discard)
  );
  riscv_pkg::fu_complete_t load_result, sc_result, result;
  wire load_accepted, mem_busy, sc_held;
  coherent_local_completion_formal completion (
      .i_clk,
      .i_rst_n(!reset),
      .lq_fu_complete(load_result),
      .sc_fu_complete(sc_result),
      .store_misalign_fu_complete_reg('0),
      .uncached_store_complete('0),
      .lq_result_accepted(load_accepted),
      .mem_adapter_result_pending(mem_busy),
      .sc_pending(sc_held),
      .result(result)
  );

  load_queue #(
      .DEPTH(2),
      .L0_CACHE_DEPTH(8),
      .CACHE_NORMAL_MEMORY(1'b1),
      .PREISSUE_CANDIDATES(1'b1),
      .PREISSUE_READY_PICK(1'b1),
      .PREISSUE_SEL_WIDTH(3),
      .PREISSUE_RS_DEPTH(RsDepth),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1),
      .REGISTERED_SECTOR_MATCH(1'b1)
  ) loads (
      .i_clk,
      .i_rst_n(!reset),
      .i_alloc(alloc),
      .i_alloc_2('0),
      .i_addr_update(update),
      .o_full(load_full),
      .o_empty(load_empty),
      .i_pre_issue_rob_tag(lr_tag),
      .i_pre_issue_rob_tags({8{lr_tag}}),
      .i_pre_issue_sel('0),
      .i_pre_issue_needs_lq(select_lr),
      .i_pre_issue_ready({8{ready}}),
      .i_pre_issue_entry_tags(tags),
      .i_pre_issue_direct('0),
      .i_pre_issue_direct_tag('0),
      .i_sq_all_older_addrs_known(1'b1),
      .i_sq_forward('0),
      .o_mem_read_en(load_req),
      .o_mem_read_addr(load_addr),
      .o_mem_read_size(load_size),
      .o_mem_read_id(request_id),
      .i_mem_read_data('0),
      .i_mem_read_valid(read_done),
      .i_mem_read_is_cached(cached),
      .i_mem_read_id(return_id),
      .i_mem_bus_busy(stall[0] || pending_read),
      .i_mem_request_pending(pending_read),
      .i_cached_resp_held(1'b0),
      .o_fu_complete(load_result),
      .i_adapter_result_pending(mem_busy || sc_held),
      .i_result_accepted(load_accepted),
      .i_rob_head_tag(head),
      .o_reservation_valid(reserve),
      .o_reservation_addr(reservation),
      .o_reservation_size(reservation_size),
      .i_sc_clear_reservation(clear_reservation),
      .i_reservation_snoop_invalidate(invalidate_reservation),
      .i_coherent_atomic_live(live),
      .i_coherent_atomic_protected(protected_head),
      .i_sq_empty(1'b1),
      .i_sq_committed_empty(1'b1),
      .i_trap_misaligned_accesses(1'b0),
      .i_amo_mem_write_done(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_flush_all(1'b0),
      .i_full_flush(1'b0),
      .i_early_recovery_flush(1'b0),
      .i_cache_invalidate_valid(snoop),
      .i_cache_invalidate_addr(addr),
      .i_coh_inval_valid(invalidate),
      .i_coh_inval_addr(addr),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse(1'b0),
      .i_coh_query_addr('0)
  );

  coherent_atomic_guard #(
      .TAG_BITS(TagBits)
  ) guard (
      .i_clk,
      .i_rst(reset),
      .i_arm_valid(arm),
      .i_arm_tag(arm_tag),
      .i_head_valid(1'b1),
      .i_head_tag(head),
      .i_entry_wins(1'b0),
      .i_commit_valid(commit),
      .i_commit_tag(sc_tag),
      .i_home_live(live),
      .i_own_fault(1'b0),
      .o_active(active),
      .o_retired(retired),
      .o_tag(owner)
  );

  sc_pending_unit stores (
      .i_clk,
      .i_rst_n(!reset),
      .i_atomic_protected(protected_head),
      .i_reservation_size(reservation_size),
      .o_coherent_arm_valid(arm),
      .o_coherent_arm_tag(arm_tag),
      .o_coherent_valid(sc_req),
      .i_coherent_ready(!stall[4]),
      .o_coherent_addr(request_addr),
      .o_coherent_size(request_size),
      .o_coherent_tag(request_tag),
      .i_coherent_result_valid(write_done),
      .o_coherent_result_ready(sc_ready),
      .i_coherent_success(resv_match),
      .i_coherent_error(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_head_tag(head),
      .i_sq_committed_empty(!stall[2]),
      .i_lq_reservation_valid(reserve),
      .i_lq_reservation_addr(reservation),
      .i_mem_adapter_result_pending(mem_busy),
      .i_lq_fu_complete(load_result),
      .i_sc_completion_pending(sc_held),
      .i_store_misalign_fu_complete_reg('0),
      .i_mem_rs_issue(issue),
      .i_sct_payload_alloc_valid(issue.valid),
      .i_sq_effective_addr(addr),
      .i_sct_alloc_addr_valid(1'b1),
      .i_sct_addr_fill_valid(1'b0),
      .i_sct_addr_fill_capture_valid(1'b0),
      .i_sct_addr_fill_tag('0),
      .i_sct_addr_fill_addr('0),
      .i_speculative_flush_all(1'b0),
      .i_speculative_flush_en(1'b0),
      .i_coh_sc_hold(stall[3]),
      .i_coh_query_addr('0),
      .o_sc_fire_success(sc_success),
      .o_sc_pending(sc_pending),
      .o_sc_fu_complete(sc_result)
  );

  logic read_seen, write_seen, fired;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    if (reset) begin
      phase <= Allocate;
      attempt <= 0;
      failed <= 0;
      read_seen <= 0;
      write_seen <= 0;
      fired <= 0;
    end else begin
      if (load_req) begin
        p_one_read : assert (phase == WaitLoad && !read_seen && !pending_read);
        p_address : assert (load_addr == addr && load_size == size);
        read_seen <= 1;
      end
      if (arm)
        p_eligible : assert (phase == WaitSC && (success || late) && cached && arm_tag == head);
      if (sc_req) begin
        p_protected :
        assert ((success || late) && cached && active && owner == sc_tag && !write_seen);
        p_owner :
        assert (request_tag == sc_tag && request_addr == addr && request_size == 3'(size));
        if (take) write_seen <= 1;
      end
      if (pending_sc) p_consumer : assert (sc_ready && write_seen && active);
      if (sc_result.valid) begin
        p_single_fire : assert (phase == WaitSC && !fired && sc_pending);
        p_fire :
        assert (sc_success == success && (!cached || !(success || late) ||
            (write_seen && write_done && sc_ready)));
        fired <= 1;
      end
      if (result.valid) begin
        p_result :
        assert (!result.exception && result.tag == head && (phase == WaitLoad || phase == WaitSC));
      end
      case (phase)
        Allocate: begin
          p_fresh : assert (!reserve && load_empty && !load_full && !sc_pending);
          phase <= Select;
        end
        Select: phase <= Address;
        Address: phase <= WaitLoad;
        WaitLoad:
        if (result.valid) begin
          p_lr :
          assert (read_seen && reserve == !early && reservation == addr &&
                         reservation_size == 3'(size));
          phase <= Invalidate;
        end
        Invalidate: phase <= IssueSC;
        IssueSC: begin
          p_reservation : assert (reserve == (success || late));
          phase <= WaitSC;
        end
        WaitSC:
        if (result.valid) begin
          p_sc :
          assert (fired && result.value == riscv_pkg::FLEN'(!success) &&
                          write_seen == ((success || late) && cached));
          failed <= |result.value;
          phase  <= Retire;
        end
        Retire: phase <= Notify;
        Notify: begin
          p_disposition : assert (discard == failed && clear_reservation == (failed || !cached));
          if (failed) begin
            p_at_most_two_retries : assert (attempt < 2);
            attempt <= attempt + 1'b1;
            phase <= Allocate;
            read_seen <= 0;
            write_seen <= 0;
            fired <= 0;
          end else phase <= cached ? Install : Done;
        end
        Install: begin
          p_hold : assert (protected_head && retired && install_pending && reserve);
          if (install) phase <= Done;
        end
        default: begin
          p_drained :
          assert (attempt == failures && !reserve && !live && !pending_read &&
                              !sc_pending && load_empty);
        end
      endcase
      // Reset is cycle 0. A cached attempt takes at most 16 cycles
      // plus two stalls at each of six opportunities (including both
      // guard edges), then one cycle for the registered commit bus.
      if (cycle == 87)
        p_bound : assert ((phase == Notify && !failed) || phase == Install || phase == Done);
      if (cycle == 91) p_installed : assert (phase == Done);
      if (cycle == 92) p_released : assert (!active);
      c_clean : cover (phase == Done && attempt == 0);
      c_snoop : cover (phase == Done && attempt == 1 && first_conflict == 1);
      c_response : cover (phase == Done && attempt == 1 && cached && first_conflict == 2);
      c_late : cover (phase == Done && attempt == 1 && cached && first_conflict == 3 && dword);
      c_local : cover (phase == Done && attempt == 2 && !cached && !dword && upper);
      c_wrap :
      cover (phase == Done && attempt == 2 && start_tag == '1 && cached &&
                      first_conflict == 3 && second_conflict == 3);
    end
  end
endmodule
