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
module vec_csr_pending_formal #(
    parameter int unsigned ClassW = 3
) (
    input logic i_clk,
    i_rst,
    input logic cpush_valid_q,
    input logic [31:0] staged_insn,
    input logic [ClassW-1:0] push_class,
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
    input logic [ClassW-1:0] viq_class_q[8],
    input logic [31:0] viq_rw_mask_q[8],
    viq_wr_mask_q[8],
    input logic [31:0] e_rw_mask,
    e_wr_mask,
    input logic dot_owned_q,
    pair_fp_q,
    input logic fp_head_from_push,
    input logic [2:0] following_head,
    input logic [31:0] push_rd_mask,
    push_wr_mask,
    input logic eng_idle,
    eng_fp_ready,
    input logic non_grp_busy_q,
    issued_non_grp_q,
    input logic [1:0] active_csr_q,
    o_csr_pending,
    input logic o_fp_flags_valid,
    input logic [4:0] o_fp_flags,
    input logic younger_probe
);
  logic past_valid = 1'b0;
  (* anyseq *) logic reserve, reserve_id, writeback, write_id;
  (* anyseq *) logic finish, finish_id, flags_valid, flags_id;
  (* anyseq *) logic [4:0] flags;
  logic ready, busy, flags_out_valid, done, done_id;
  logic [4:0] flags_out;
  logic overlap_seen_q;
  // Reference case table for the FP instruction encodings (including BF16 when enabled).
  function automatic logic reference_fp_ok(input logic [31:0] insn);
    logic [5:0] f6;
    logic vf, vv, vm, op_v;
    logic [4:0] sub;
    f6 = insn[31:26];
    vf = insn[14:12] == 5;
    vv = insn[14:12] == 1;
    vm = insn[25];
    op_v = insn[6:0] == riscv_pkg::OPC_OP_V;
    sub = insn[19:15];
    reference_fp_ok = 1'b0;
    if (vf || vv) begin
      case (f6)
        6'h00, 6'h02, 6'h04, 6'h06, 6'h08, 6'h09, 6'h0a, 6'h18, 6'h19, 6'h1b, 6'h1c, 6'h20, 6'h24,
        6'h28, 6'h29, 6'h2a, 6'h2b, 6'h2c, 6'h2d, 6'h2e, 6'h2f, 6'h30, 6'h32, 6'h34, 6'h36,
        6'h38, 6'h3c, 6'h3d, 6'h3e, 6'h3f:
        reference_fp_ok = 1'b1;
        6'h01, 6'h03, 6'h05, 6'h07, 6'h31, 6'h33: reference_fp_ok = vv;
        6'h0e, 6'h0f, 6'h1d, 6'h1f, 6'h21, 6'h27: reference_fp_ok = vf;
        6'h10: reference_fp_ok = vm && (vf ? insn[24:20] == 0 : sub == 0);
        6'h17: reference_fp_ok = vf && (!vm || insn[24:20] == 0);
        6'h12:
        reference_fp_ok = vv && (sub == 0 || sub == 1 || sub == 2 || sub == 3 || sub == 6 ||
            sub == 7 || sub == 8 || sub == 9 || sub == 10 || sub == 11 || sub == 12 ||
            sub == 14 || sub == 15 || sub == 16 || sub == 17 || sub == 18 || sub == 19 ||
            sub == 20 || sub == 21 || sub == 22 || sub == 23 ||
            (op_v && riscv_pkg::VectorZvfbfmin && (sub == 13 || sub == 29)));
        6'h13: reference_fp_ok = vv && (sub == 0 || sub == 4 || sub == 5 || sub == 16);
        6'h3b:
        reference_fp_ok = op_v && riscv_pkg::Zfbfmin && riscv_pkg::VectorZvfbfmin &&
            riscv_pkg::VectorZvfbfwma;
        default: ;
      endcase
    end
  endfunction
  // anyconst-free-input-ok: only combinational checks and probes read decode_insn
  (* anyconst *) logic [31:0] decode_insn;
  localparam int OrderTagW = $clog2(riscv_pkg::ReorderBufferDepth);
  logic [OrderTagW:0] reference_entry_age, reference_flush_age;
  assign reference_entry_age = {1'b0, decode_insn[0+:OrderTagW]} -
      {1'b0, decode_insn[2*OrderTagW+:OrderTagW]};
  assign reference_flush_age = {1'b0, decode_insn[OrderTagW+:OrderTagW]} -
      {1'b0, decode_insn[2*OrderTagW+:OrderTagW]};
  always_comb p_tag_order : assert (younger_probe == (reference_entry_age > reference_flush_age));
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
    p_fp_encoding : assert (riscv_pkg::vector_fp_ok(decode_insn) == reference_fp_ok(decode_insn));
  always_comb
    p_overlap_decode : assert (vec_pkg::vector_fp_overlap(decode_insn) == reference_overlap);
  localparam bit Release = vec_pkg::FpSumUnit;
  vec_fp_contexts #(
      .REGISTERED_HAZARD(1'b1),
      .SOURCE_RELEASE(Release)
  ) contexts (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(pop_fp_exec),
      .i_overlap(viq_fp_overlap_q[head_q]),
      .i_rw_mask(e_rw_mask),
      .i_wr_mask(e_wr_mask),
      .i_next_a(fp_head_from_push),
      .i_next_a_rw_mask(push_rd_mask | push_wr_mask),
      .i_next_a_wr_mask(push_wr_mask),
      .i_next_b(pop_fp_exec),
      .i_next_b_rw_mask(viq_rw_mask_q[following_head]),
      .i_next_b_wr_mask(viq_wr_mask_q[following_head]),
      .o_ready(ready),
      .o_allocate_id(),
      .o_busy(busy),
      .o_wr_mask(),
      .o_rw_mask(),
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
      a_fp_class : assume (push_class == ClassW'(2));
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
`ifdef CSR_RING_COVER
  logic small_history_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) small_history_q <= 1'b1;
    else if (count_q > 4) small_history_q <= 1'b0;
  end
`endif
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) a_reset : assume (i_rst);
    if (i_rst) overlap_seen_q <= 1'b0;
    else if (&contexts.valid_q) overlap_seen_q <= 1'b1;
    if (past_valid && !i_rst) begin

`ifdef CSR_RING_COVER
      // Stress the abstract queue beyond the live caller's contract.
      c_replace_wrap :
      cover (count_q == 8 && head_q == 7 && tail_q == 7 && push && pop_fp_exec && o_fp_flags_valid);
      c_release_trigger :
      cover ($past(!i_rst && non_grp_busy_q && eng_idle && !issued_non_grp_q && !pop_non_grp));
`endif

      // Only FP entries can be pushed, so no dot can own the ports
      // and no FP entry can join one. Prove this even across long stalls.
      p_no_pair : assert (!dot_owned_q && !pair_fp_q);
      p_fp_pop : assert (pop_non_grp == pop_fp_exec && pop == pop_fp_exec);
      p_queue_count : assert (count_q <= 8);
      p_queue_ring : assert (tail_q == head_q + 3'(count_q));
      if (count_q != 0) begin
        p_head_reads : assert (e_rw_mask == viq_rw_mask_q[head_q]);
        p_head_writes : assert (e_wr_mask == viq_wr_mask_q[head_q]);
      end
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
`ifdef CSR_RING_COVER
      // The live caller forbids full pushes, even with a pop.
      c_flags_and_admission :
      cover (head_q == 0 && $past(
          !i_rst && small_history_q && count_q > 0 &&
             count_q <= 4 && head_q == 7 && push && pop_fp_exec && o_fp_flags_valid
      ));
`else
      c_flags_and_admission : cover (o_fp_flags_valid && pop_fp_exec);
`endif
      c_last_flags : cover (!busy && o_fp_flags_valid && o_csr_pending[1]);
      c_drained : cover (overlap_seen_q && o_csr_pending == 0);
    end
    if (past_valid) c_reset_overlap : cover (i_rst && &contexts.valid_q);
  end
  // Only sums with FP32 or FP64 results qualify for queue overlap.
  // Decode the stored SEW independently of the issue-side predicate.
  function automatic logic sum_overlap(input logic [31:0] insn, input logic [1:0] sew);
    if (!vec_pkg::FpSumUnit || insn[14:12] != 3'd1) return 1'b0;
    case (insn[31:26])
      6'h01, 6'h03: return sew inside {2'd2, 2'd3};
      6'h31, 6'h33: return sew inside {2'd1, 2'd2};
      default: return 1'b0;
    endcase
  endfunction
  for (genvar q = 0; q < 8; q++) begin : g_queue
    wire [31:0] insn = viq_q[q][141-:32];
    // vtype sits above vstart, vxrm and frm in the queue entry.
    wire [ 8:0] vtype = viq_q[q][16+2+3+:9];
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst)
        p_queue_shape : assert (viq_valid_q[q] == ({1'b0, (3'(q) - head_q)} < count_q));
      if (past_valid && !i_rst && viq_valid_q[q]) begin
        p_queued_class : assert (viq_csr_q[q] == 2'b10 && viq_class_q[q] == ClassW'(2));
        p_queued_overlap :
        assert (viq_fp_overlap_q[q] == (vec_pkg::vector_fp_overlap(
            insn
        ) || sum_overlap(
            insn, vtype[4:3]
        )));
      end
    end
  end
  for (genvar k = 0; k < 2; k++) begin : g_conflict_equiv
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst && contexts.valid_q[k]) begin
        p_conflict_equiv :
        assert (contexts.conflict_q[k] ==
            |((e_rw_mask & contexts.wr_q[k]) | (Release ? 32'd0 : e_wr_mask & contexts.rw_q[k])));
      end
    end
  end
endmodule

bind vec_unit vec_csr_pending_formal #(
    .ClassW(ClassW)
) csr_properties (
    .staged_insn(cpush_entry_q[EntryW-1-:32]),
    .younger_probe(is_younger(
        csr_properties.decode_insn[0+:TagW],
        csr_properties.decode_insn[TagW+:TagW],
        csr_properties.decode_insn[2*TagW+:TagW]
    )),
    .*
);
