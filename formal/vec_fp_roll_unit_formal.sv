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

// Allocate two widening instructions, then a speculative third. Retire the
// first two and redirect tag 2 at an arbitrary edge during execution. Keep
// both the real vector memory path and the real arithmetic lanes connected.
// No memory traffic is requested by this program.
module vec_fp_roll_unit_formal #(
    parameter int unsigned VLEN = 256,
    parameter int unsigned LANES = 4,
    parameter bit LOCAL_CHECK = 0
) (
    input logic clk,
    reset,
    redirect,
    partial
);
  localparam int unsigned RowBeats = VLEN / (32 * LANES);
  localparam int unsigned FirstBeats = 6 * RowBeats;
  localparam int unsigned TotalBeats = 11 * RowBeats;
  localparam int TagW = riscv_pkg::ReorderBufferTagWidth;
  logic past = 0;
  logic [7:0] t;
  logic flushed;
  wire rst = !past || (LOCAL_CHECK && reset);
  wire alloc = !rst && t <= 2;
  wire commit = !rst && (t == 3 || t == 4);
  wire flush = !rst && !flushed && t >= 5 && redirect;
  wire [TagW-1:0] tag = t == 2 ? 3 : TagW'(t);
  wire [31:0] insn = {6'h3c, 1'b1, 5'd8, 5'd4, 3'd1, t == 1 ? 5'd24 : 5'd16, 7'h57};
  wire [8:0] vt = 9'h00a;
  logic [1:0] pending;
  logic idle, flags;
  vec_unit #(
      .VLEN(VLEN),
      .VECTOR_FP_LANES(LANES),
      .CACHED_TIER_EN(1),
      .VMU_CONCURRENT(1),
      .FP_ROLLING(vec_pkg::FpRolling)
  ) u (
      .i_clk(clk),
      .i_rst(rst),
      .i_fatal_stop(0),
      .i_alloc(alloc),
      .i_alloc_tag(tag),
      .i_alloc_is_varith(1),
      .i_alloc_fault(0),
      .i_alloc_is_vtox(0),
      .i_alloc_is_vmem(0),
      .i_alloc_is_vload(0),
      .i_alloc_is_vcfg(0),
      .i_alloc_vtype(vt),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(insn),
      .i_alloc_2(0),
      .i_alloc_tag_2('0),
      .i_commit_valid(commit),
      .i_commit_tag(TagW'(t == 4)),
      .i_commit_exception(0),
      .i_commit_value('0),
      .i_vcfg_commit_valid(0),
      .i_vl(t == 3 ? 16'(6 * VLEN / 32) : 16'(5 * VLEN / 32)),
      .i_vtype(vt),
      .i_vstart(0),
      .i_vxrm(0),
      .i_frm(t == 3 ? 0 : 3),
      .i_alloc_is_vfscalar(0),
      .i_fp_read_data('0),
      .i_head_tag(t < 3 ? 0 : t == 3 ? 1 : 2),
      .i_rob_empty(flushed || (flush && !partial)),
      .i_head_safe(1),
      .i_flush_all(flush && !partial),
      .i_flush_spec(flush && !partial),
      .i_flush_en(flush && partial),
      .i_flush_tag(2),
      .i_csr_wb_pending(0),
      .i_sq_committed_empty(1),
      .i_int_take_armed(0),
      .i_rf_read_data('0),
      .i_translate(0),
      .i_eff_priv_u(0),
      .i_sum(0),
      .i_mxr(0),
      .i_pm_mode('0),
      .i_tlb_invalidate(0),
      .i_walk_req_ready(1),
      .i_walk_resp_valid(0),
      .i_walk_resp('0),
      .i_lc_req_ready(1),
      .i_lc_resp_valid(0),
      .i_lc_resp_id('0),
      .i_lc_resp_data('0),
      .i_lc_resp_error(0),
      .i_grant(1),
      .o_csr_pending(pending),
      .o_idle(idle),
      .o_fp_flags_valid(flags)
  );
  wire pop = u.pop_fp_exec;
  wire write = u.u_engine.fp_we;
  wire done = u.u_engine.u_fp_exec.context_done;
  wire live = u.u_engine.u_fp_exec.context_busy;
  wire [1:0] owners = u.u_engine.u_fp_exec.u_contexts.valid_q;
  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      t <= 0;
      flushed <= 0;
    end else begin
      if (t < 200) t <= t + 1;
      if (flush) flushed <= 1;
    end
    if (past) begin
      p_push : assert (u.push == $past(!rst && u.varith_commit_only));
      p_queue : assert (u.count_q == ($past(rst) ? '0 : $past(u.count_q + 4'(u.push) - 4'(u.pop))));
      p_pop : assert (pop == u.u_engine.u_fp_exec.i_valid);
      // Preserve !vmem_desc_valid_q in ordered mode and on the reset-reachable
      // no-memory trace, while allowing arbitrary-state induction under
      // EARLY_LOAD=1 where an older FP op may pass a younger descriptor.
      p_hold :
      assert (!pop || (!u.vmu_hazard_q &&
          (vec_pkg::EarlyLoad ? u.arith_may_issue : !u.vmem_desc_valid_q) &&
          (LOCAL_CHECK || !u.vmem_desc_valid_q) && u.eng_fp_ready));
      if ($past(rst)) assert (!live && !write && !u.push && !done);
      if ($past(!rst && pop)) assert (u.non_grp_busy_q);
      if ($past(!rst && pop && u.viq_csr_q[u.head_q][1])) assert (pending[1]);
    end
  end

  // Only two commits can reach the queue between resets. A widening
  // accumulate cannot share the ports with a packed dot. Prove this for
  // each populated slot, including a push concurrent with the first pop.
  if (LOCAL_CHECK) begin : g_queue
    always @(posedge clk) begin
      if (past) begin
        p_push_time : assert (!u.push || t == 4 || t == 5);
        p_push_kind : assert (!u.push || u.push_pair == '0);
        p_tail : assert (u.tail_q <= (t <= 4 ? 0 : t == 5 ? 1 : 2));
        p_fill : assert (u.head_q <= u.tail_q && u.count_q == 4'(u.tail_q - u.head_q));
        p_slot0 : assert (u.tail_q < 1 || u.gen_pair.viq_pair_q[0] == '0);
        p_slot1 : assert (u.tail_q < 2 || u.gen_pair.viq_pair_q[1] == '0);
      end
    end
  end

  if (!LOCAL_CHECK) begin : g_trace
    logic [1:0] pops, completions;
    logic [6:0] beats;
    // Two widening instructions write six and five FP32 rows. Each
    // beat selects a contiguous group of lanes in one destination row.
    localparam int unsigned BeatBytes = 4 * LANES;
    localparam logic [VLEN/8-1:0] ByteMask = (VLEN / 8)'({BeatBytes{1'b1}});
    // Issue at 5, then PRE, PRE2, SNAP. With two beats per row the
    // rolling reader needs one extra EXTRACT before the first launch.
    // Without read-ahead each of five crossings uses ADDRESS, READ,
    // READ2 and CAPTURE. The next instruction starts after the last beat.
    localparam int unsigned Refill = vec_pkg::FpRolling ? (RowBeats == 2 ? 1 : 0) :
        4 * (FirstBeats / RowBeats - 1);
    localparam int unsigned Second = 5 + 4 + FirstBeats + Refill;
    wire first = beats < FirstBeats;
    wire [6:0] offset = first ? beats : beats - 7'(FirstBeats);
    wire [31:0] destinations = pops == 0 ? 32'h00ff0000 : 32'hff000000;
    always @(posedge clk) begin
      if (rst) begin
        pops <= 0;
        completions <= 0;
        beats <= 0;
      end else begin
        if (pop) pops <= pops + 1;
        if (done) completions <= completions + 1;
        if (write) beats <= beats + 1;
        p_committed : assert (pop == (t == 5 || t == Second));
        // Allocation class stays until tag reuse. The speculative write
        // reservation must clear, and no third command may be staged.
        p_redirect : assert (!flushed || (!u.rob_vwrite_q[3] && !u.push));
        if (pop) begin
          p_write_set : assert (u.e_wr_mask == destinations);
          p_read_set : assert (u.e_rw_mask == (destinations | 32'hff0));
        end
        p_pending : assert (!(live || flags) || pending[1]);
        p_route :
        assert (!live || (u.u_engine.fp_read_selected &&
            u.u_engine.rf_raddr[3:0] == u.u_engine.fp_raddr));
        p_turn : assert (!u.u_engine.u_fp_exec.roll_due || u.u_engine.u_fp_exec.current_match);
        p_we : assert (u.u_engine.rf_we == {1'b0, write});
        if (write) begin
          p_write_row :
          assert (beats < TotalBeats && u.u_engine.rf_waddr[0] ==
                  (first ? 16 : 24) + (offset / RowBeats));
          p_write_bytes :
          assert (u.u_engine.rf_wbe[0] == (ByteMask << (BeatBytes * (offset % RowBeats))));
        end
        if (done)
          assert (completions < 2 && u.u_engine.u_fp_exec.context_done_id == completions[0]);
        if (t >= 140)
          assert (pops == 2 && completions == 2 && beats == TotalBeats && idle && pending == 0);
        c_full : cover (flush && !partial && owners == 3);
        c_partial : cover (flush && partial && owners == 3);
        c_drain : cover (flushed && idle && completions == 2 && beats == TotalBeats);
        c_replace : cover (pop && u.push);
        if (vec_pkg::FpRolling) begin
          c_due : cover (flush && u.u_engine.u_fp_exec.roll_swap);
          c_cross : cover (flush && u.u_engine.u_fp_exec.roll_cross);
        end
      end
    end
  end
endmodule
