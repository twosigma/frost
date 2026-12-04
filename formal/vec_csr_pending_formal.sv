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

// The staged retired-instruction interface is the input boundary. This check
// composes the production VIQ and CSR tracking with the real two-owner FP
// context store. Arithmetic supplies arbitrary legal reservations, writes,
// finishes and flags. The engine is ready exactly when that context store is
// ready, and stays non-idle through its registered flag pulse. Other engine
// and memory outputs are free. Numerical arithmetic is checked separately.
module vec_csr_pending_formal (
    input logic i_clk,
    i_rst,
    input logic cpush_valid_q,
    input logic [31:0] staged_insn,
    input logic [2:0] push_class,
    input logic varith_commit_only,
    input logic push,
    pop,
    pop_fp_exec,
    pop_non_grp,
    input logic [3:0] count_q,
    input logic [2:0] head_q,
    tail_q,
    input logic [7:0] viq_valid_q,
    input logic [1:0] viq_csr_q[8],
    input logic [141:0] viq_q[8],
    input logic viq_fp_overlap_q[8],
    input logic [2:0] viq_class_q[8],
    input logic [31:0] e_rw_mask,
    e_wr_mask,
    input logic eng_idle,
    eng_fp_ready,
    input logic non_grp_busy_q,
    issued_non_grp_q,
    input logic [1:0] active_csr_q,
    o_csr_pending,
    input logic o_fp_flags_valid,
    input logic [4:0] o_fp_flags
);
  logic past_valid = 1'b0;
  (* anyseq *) logic reserve, reserve_id, writeback, write_id;
  (* anyseq *) logic finish, finish_id, flags_valid, flags_id;
  (* anyseq *) logic [4:0] flags;
  logic ready, busy, flags_out_valid, done, done_id;
  logic [4:0] flags_out;
  logic overlap_seen_q;
  (* anyconst *) logic [31:0] decode_insn;
  logic reference_stream, reference_overlap;
  assign reference_stream = !(decode_insn[14:12] != 5 &&
      (decode_insn[31:26] == 1 || decode_insn[31:26] == 3 || decode_insn[31:26] == 5 ||
       decode_insn[31:26] == 7 || decode_insn[31:26] == 6'h31 || decode_insn[31:26] == 6'h33)) &&
      !(decode_insn[31:26] >= 6'h18 && decode_insn[31:26] <= 6'h1f) &&
      decode_insn[31:26] != 6'h10 && decode_insn[31:26] != 6'h17 &&
      decode_insn[31:26] != 6'h0e && decode_insn[31:26] != 6'h0f;
  assign reference_overlap = (decode_insn[31:26] == 6'h17 && decode_insn[25]) ||
      (reference_stream && decode_insn[31:26] != 6'h20 && decode_insn[31:26] != 6'h21 &&
       !(decode_insn[31:26] == 6'h13 && decode_insn[19:15] != 16));
  always_comb
    p_overlap_decode : assert (riscv_pkg::vector_fp_overlap(decode_insn) == reference_overlap);
  vec_fp_contexts contexts (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(pop_fp_exec),
      .i_overlap(viq_fp_overlap_q[head_q]),
      .i_rw_mask(e_rw_mask),
      .i_wr_mask(e_wr_mask),
      .o_ready(ready),
      .o_allocate_id(),
      .o_busy(busy),
      .o_wr_mask(),
      .i_reserve(reserve),
      .i_reserve_id(reserve_id),
      .i_write(writeback),
      .i_write_id(write_id),
      .i_finish(finish),
      .i_finish_id(finish_id),
      .i_flags_valid(flags_valid),
      .i_flags_id(flags_id),
      .i_flags(flags),
      .o_done(done),
      .o_done_id(done_id),
      .o_flags_valid(flags_out_valid),
      .o_flags(flags_out)
  );
  always_comb begin
    a_input_boundary : assume (!varith_commit_only);
    if (cpush_valid_q) begin
      a_fp_class : assume (push_class == 3'b010);
      a_fp_opcode : assume (staged_insn[6:0] == 7'h57);
      a_fp_form : assume (staged_insn[14:12] == 1 || staged_insn[14:12] == 5);
    end
    a_queue_capacity : assume (!(push && count_q == 8 && !pop));
    a_engine_ready : assume (eng_fp_ready == ready);
    a_engine_idle : assume (eng_idle == (!busy && !flags_out_valid));
    a_engine_flags : assume (o_fp_flags_valid == flags_out_valid && o_fp_flags == flags_out);
    if (!i_rst) begin
      if (reserve)
        a_reserve : assume (contexts.valid_q[reserve_id] && contexts.pending_q[reserve_id] < 63);
      if (writeback)
        a_write : assume (contexts.valid_q[write_id] && contexts.pending_q[write_id] != 0);
      if (finish)
        a_finish : assume (contexts.valid_q[finish_id] && !contexts.finished_q[finish_id]);
      if (flags_valid) a_flags : assume (contexts.valid_q[flags_id]);
    end
  end
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) a_reset : assume (i_rst);
    if (i_rst) overlap_seen_q <= 1'b0;
    else if (&contexts.valid_q) overlap_seen_q <= 1'b1;
    if (past_valid && !i_rst) begin
      p_fp_pop : assert (pop_non_grp == pop_fp_exec && pop == pop_fp_exec);
      p_queue_count : assert (count_q <= 8);
      p_queue_ring : assert (tail_q == head_q + 3'(count_q));
      p_admitted : assert (!pop_fp_exec || ready);
      p_active_class : assert (!non_grp_busy_q || active_csr_q == 2'b10);
      p_owner_pending : assert (!(busy || flags_out_valid) || (non_grp_busy_q && o_csr_pending[1]));
      p_flags_pending : assert (!o_fp_flags_valid || o_csr_pending[1]);
      p_no_integer_effect : assert (!o_csr_pending[0]);
      p_pending_exact :
      assert (o_csr_pending[1] == (cpush_valid_q || (|viq_valid_q) || non_grp_busy_q));
      if ($past(!i_rst && eng_idle && !issued_non_grp_q && !pop_non_grp))
        p_release : assert (!non_grp_busy_q);
      c_overlap : cover (&contexts.valid_q && o_csr_pending == 2'b10);
      c_younger_finish :
      cover (&contexts.valid_q && contexts.finished_q == (2'b10 >> contexts.head_q));
      c_flags_and_admission : cover (o_fp_flags_valid && pop_fp_exec);
      c_last_flags : cover (!busy && o_fp_flags_valid && o_csr_pending[1]);
      c_drained : cover (overlap_seen_q && o_csr_pending == 0);
    end
    if (past_valid) c_reset_overlap : cover (i_rst && &contexts.valid_q);
  end
  for (genvar q = 0; q < 8; q++) begin : g_queue
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst)
        p_queue_shape : assert (viq_valid_q[q] == ({1'b0, (3'(q) - head_q)} < count_q));
      if (past_valid && !i_rst && viq_valid_q[q]) begin
        p_queued_class : assert (viq_csr_q[q] == 2'b10 && viq_class_q[q] == 3'b010);
        p_queued_overlap :
        assert (viq_fp_overlap_q[q] == riscv_pkg::vector_fp_overlap(viq_q[q][141-:32]));
      end
    end
  end
endmodule

bind vec_unit vec_csr_pending_formal csr_properties (
    .staged_insn(cpush_entry_q[EntryW-1-:32]),
    .*
);
