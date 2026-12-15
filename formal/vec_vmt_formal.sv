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

/*
  The vector memory table (vec_vmt) against a ghost program.

  The environment is a reorder buffer: instructions take consecutive ghost
  sequence numbers (the ROB tag is the low bits), a vector memory instruction
  is the first of its dispatch group and allocates only while the table is not
  full, the head passes instructions in order and passes a vector memory
  instruction alone through the combinational commit bus, nothing allocates
  during a flush, a full flush removes everything behind the head, a partial
  flush everything younger than its tag, the window from the head to the
  newest tag stays inside the tag space, and the memory unit completes an
  entry on or after retirement. Independent head and VMU producers may complete
  two distinct entries on one edge. Range writes are unconstrained, so writes to
  a known or free entry are tried too. The sequence starts anywhere, so tags
  wrap within a few frames.

  The head may also pass instructions on the edge of a flush. The reorder
  buffer never does that (its commit excludes every flush), so the check covers
  more than the core produces: a vector memory instruction passing on a full
  flush retires, its own pending removal is overridden by the retirement, and
  the flush removes every other unretired entry. The covers of the reorder
  buffer's own orderings require that no instruction has passed on a flush
  edge.

  The properties are the lifecycle the range-ordering holds rely on
  (formal/vec_hold_rows_formal.sv assumes them of its table, including an
  entry a flush removes staying live for one more cycle):
    p_alloc_free     an index is allocated only when it was free before the
                     edge, so a freed index has an invalid cycle before reuse;
    p_live           an entry is live from allocation through completion,
                     or through the cycle after its instruction is flushed;
    p_pending_not_retired
                     an entry awaiting that cleanup is not retired;
  and, per entry (gen_entry_props), a live entry, and an entry awaiting
  cleanup, carries its instruction's tag (program order), is retired exactly
  when the head has passed its instruction, and has its range written once
  while live and then fixed;
    p_quiet          the registered "no live retired entry" output is exact
                     on every cycle (V-O4);
    p_full           the dispatch stall term is exact.
*/
module vec_vmt_formal (
    input logic i_clk
);
  localparam int unsigned V  = riscv_pkg::VmtDepth;
  localparam int unsigned TW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned IW = $clog2(riscv_pkg::VmtDepth);
  localparam int unsigned SW = 1 + riscv_pkg::VmtPpnBits + 14;
  localparam int unsigned EW = riscv_pkg::VmtEntryBits;

  logic rst = 1'b1;
  always_ff @(posedge i_clk) rst <= 1'b0;

  (* anyconst *) logic [7:0] seq_start;
  always_comb assume (seq_start < 8'd200);

  // Free choices each cycle
  (* anyseq *) logic alloc_en, flush_all, flush_en, rng_en, head_done, mem_done;
  (* anyseq *) logic [1:0] n_other, head_step;
  (* anyseq *) logic [7:0] flush_seq;
  (* anyseq *) logic [IW-1:0] rng_idx, head_done_idx, mem_done_idx;
  (* anyseq *) logic retire_to_head;
  wire [V-1:0] expected_done = (head_done ? (V'(1) << head_done_idx) : V'(0)) |
                               (mem_done ? (V'(1) << mem_done_idx) : V'(0));
  wire [V-1:0] done_mask;
  vec_vmt_completion completion (
      .i_head_valid(head_done),
      .i_head_idx(head_done_idx),
      .i_mem_valid(mem_done),
      .i_mem_idx(mem_done_idx),
      .o_done_mask(done_mask)
  );
  // Narrow range values, zero-extended (wide free inputs only slow the check)
  (* anyseq *) logic [3:0] rng_a, rng_b;
  wire [SW-1:0] seg0_in = SW'(rng_a);
  wire [SW-1:0] seg1_in = SW'(rng_b);

  // Ghost program state
  logic [7:0] gseq, gh;
  logic [V-1:0] g_live, g_ret, g_known, g_pending;
  logic [V-1:0][7:0] g_seq;
  logic [V-1:0][3:0] g_allocations;
  // Producer tokens are captured at retirement and consumed exactly once.
  // The table must keep their generation live until that consumption, even
  // across flushes and allocation of other entries. Producers may delay
  // completion indefinitely; no fairness or live-at-completion assumption.
  logic [V-1:0] head_token_q, mem_token_q;
  logic [V-1:0][7:0] token_seq_q;
  logic [V-1:0][1:0] token_gen_q;
  logic [V-1:0][SW-1:0] g_seg0, g_seg1;

  // The module
  logic full, quiet;
  logic [IW-1:0] alloc_idx;
  riscv_pkg::vmt_view_t view;
  logic [V-1:0][1:0] gen;
  logic commit_valid;
  vec_vmt dut (
      .i_clk         (i_clk),
      .i_rst         (rst),
      .i_alloc_valid (alloc_en),
      .i_alloc_tag   (gseq[TW-1:0]),
      .o_full        (full),
      .o_alloc_idx   (alloc_idx),
      .i_commit_valid(commit_valid),
      .i_commit_tag  (gh[TW-1:0]),
      .i_flush_all   (flush_all),
      .i_flush_en    (flush_en),
      .i_flush_tag   (flush_seq[TW-1:0]),
      .i_head_tag    (gh[TW-1:0]),
      .i_range_valid (rng_en),
      .i_range_idx   (rng_idx),
      .i_range_seg0  (seg0_in),
      .i_range_seg1  (seg1_in),
      .i_done_mask   (done_mask),
      .o_view        (view),
      .o_gen         (gen),
      .o_quiet_q     (quiet)
  );

  // The head passes a live unretired entry's instruction only by committing
  // it alone.
  logic [V-1:0] passing;
  always_comb
    for (int t = 0; t < V; t++)
      passing[t] = g_live[t] && !g_ret[t] && (g_seq[t] < 8'(gh + 8'(head_step)));
  assign commit_valid = |passing;

  // Environment
  always_comb begin
    if (!rst) begin
      assume (!(flush_all && flush_en));
      if (flush_all || flush_en) assume (!alloc_en && n_other == 2'd0);
      if (flush_en) assume (flush_seq >= gh && flush_seq < gseq);
      // The head passes only instructions at or before the flush tag.
      if (flush_en) assume (8'(gh + 8'(head_step)) <= 8'(flush_seq + 8'd1));
      if (alloc_en) assume (!full);
      assume (8'(gh + 8'(head_step)) <= gseq);
      assume (8'(gseq + 8'(alloc_en) + 8'(n_other) - gh) <= 8'(1 << TW));
      for (int t = 0; t < V; t++) if (passing[t]) assume (head_step == 2'd1 && g_seq[t] == gh);
      // Component contract: each producer returns an owned retirement token,
      // possibly on its capture edge. The token cannot be copied or replayed.
      // Liveness and generation at completion are properties below.
      for (int t = 0; t < V; t++) begin
        if (head_done && head_done_idx == IW'(t))
          assume (head_token_q[t] || (passing[t] && retire_to_head));
        if (mem_done && mem_done_idx == IW'(t))
          assume (mem_token_q[t] || (passing[t] && !retire_to_head));
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (rst) begin
      gseq <= seq_start;
      gh <= seq_start;
      g_live <= '0;
      g_pending <= '0;
      g_ret <= '0;
      g_known <= '0;
      g_allocations <= '0;
      head_token_q <= '0;
      mem_token_q <= '0;
    end else begin
      gh <= gh + 8'(head_step);
      if (flush_all) gseq <= gh + 8'(head_step);
      else if (flush_en) gseq <= flush_seq + 8'd1;
      else gseq <= gseq + 8'(alloc_en) + 8'(n_other);
      for (int t = 0; t < V; t++) begin
        g_pending[t] <= g_live[t] && !g_ret[t] && !passing[t] &&
            (flush_all || (flush_en && g_seq[t] > flush_seq));
        if (passing[t]) begin
          g_ret[t] <= 1'b1;
          head_token_q[t] <= retire_to_head;
          mem_token_q[t] <= !retire_to_head;
          token_seq_q[t] <= g_seq[t];
          token_gen_q[t] <= g_allocations[t][1:0];
        end
        // A removed entry keeps its range state through its cleanup cycle.
        if (g_live[t] && !g_ret[t] && !passing[t] &&
            (flush_all || (flush_en && g_seq[t] > flush_seq)))
          g_live[t] <= 1'b0;
        if (rng_en && rng_idx == IW'(t) && g_live[t] && !g_known[t]) begin
          g_known[t] <= 1'b1;
          g_seg0[t]  <= seg0_in;
          g_seg1[t]  <= seg1_in;
        end
      end
      for (int t = 0; t < V; t++) begin
        if (expected_done[t]) begin
          g_live[t] <= 1'b0;
          g_ret[t] <= 1'b0;
          g_known[t] <= 1'b0;
          head_token_q[t] <= 1'b0;
          mem_token_q[t] <= 1'b0;
        end
      end
      if (alloc_en) begin
        g_live[alloc_idx] <= 1'b1;
        g_ret[alloc_idx] <= 1'b0;
        g_known[alloc_idx] <= 1'b0;
        g_seq[alloc_idx] <= gseq;
        g_allocations[alloc_idx] <= g_allocations[alloc_idx] + 1'b1;
      end
    end
  end

  // The table's fields by offset (riscv_pkg::vmt_entry_t)
  logic [V-1:0] live, retired, known;
  logic [V-1:0][TW-1:0] tag;
  logic [V-1:0][SW-1:0] seg0, seg1;
  for (genvar t = 0; t < V; t++) begin : gen_fields
    assign live[t] = view[EW*t+2*SW+TW+2];
    assign retired[t] = view[EW*t+2*SW+TW+1];
    assign tag[t] = view[EW*t+2*SW+1+:TW];
    assign known[t] = view[EW*t+2*SW];
    assign seg1[t] = view[EW*t+SW+:SW];
    assign seg0[t] = view[EW*t+:SW];
  end

  always_comb begin
    if (!rst) begin
      if (alloc_en) p_alloc_free : assert (!g_live[alloc_idx] && !g_pending[alloc_idx]);
      p_completion_mask : assert (done_mask == expected_done);
      p_distinct_owners : assert (!(head_done && mem_done) || head_done_idx != mem_done_idx);
      p_live : assert (live == (g_live | g_pending));
      p_full : assert (full == &(g_live | g_pending));
      p_quiet : assert (quiet == !(|(g_live & g_ret)));
      p_pending_not_retired : assert ((retired & g_pending) == '0);
    end
  end
  for (genvar t = 0; t < V; t++) begin : gen_entry_props
    always_comb begin
      if (!rst) assert (gen[t] == g_allocations[t][1:0]);
      if (!rst && (head_token_q[t] || mem_token_q[t])) begin
        assert (live[t] && retired[t] && !(head_token_q[t] && mem_token_q[t]) &&
                g_seq[t] == token_seq_q[t] && gen[t] == token_gen_q[t]);
      end
      if (!rst && done_mask[t]) begin
        assert (live[t] && (retired[t] || passing[t]) &&
                (passing[t] || (g_seq[t] == token_seq_q[t] && gen[t] == token_gen_q[t])));
      end
      if (!rst && (g_live[t] || g_pending[t])) begin
        assert (tag[t] == g_seq[t][TW-1:0]);
        assert (retired[t] == (g_seq[t] < gh));
        assert (known[t] == g_known[t]);
        if (g_known[t]) assert (seg0[t] == g_seg0[t] && seg1[t] == g_seg1[t]);
      end
    end
  end

  // Every ordered producer pair is reachable, including generation wrap.
  for (genvar a = 0; a < V; a++) begin : gen_collision_a
    always_comb if (!rst) cover (g_allocations[a] == 4 && live[a]);
    for (genvar b = 0; b < V; b++) begin : gen_collision_b
      if (a != b) begin : gen_distinct
        always_comb
          if (!rst)
            cover (head_done && mem_done && head_done_idx == IW'(a) && mem_done_idx == IW'(b));
      end
    end
  end
  always_comb
    if (!rst)
      c_commit_complete_flush :
      cover (commit_valid && flush_all && head_done && mem_done && |(expected_done & passing));

  // Reachability. rob_order: no instruction has passed on a flush edge, as
  // in the reorder buffer.
  logic quiet_p, full_seen, rob_order_q, rob_order;
  logic [V-1:0] passing_p, pending_p, override_p, override_pp;
  assign rob_order = rob_order_q && !((flush_all || flush_en) && head_step != 2'd0);
  always_ff @(posedge i_clk) begin
    quiet_p     <= rst ? 1'b1 : quiet;
    full_seen   <= !rst && (full_seen || full);
    rob_order_q <= rst || rob_order;
    passing_p   <= rst ? '0 : passing;
    pending_p   <= rst ? '0 : g_pending;
    override_p  <= rst ? '0 : (flush_all ? passing : '0);
    override_pp <= rst ? '0 : override_p;
  end
  always_comb begin
    if (!rst) begin
      // The table fills, and an entry later completes and is reused.
      c_full_then_reuse : cover (rob_order && full_seen && alloc_en && g_live != '0);
      // Multiple retired handoffs retain their generations through a flush.
      c_two_retired_flush : cover (rob_order && flush_all && $countones(g_live & g_ret) >= 2);
      // A partial flush removes one entry and keeps an older one.
      c_partial_keeps_older :
      cover (rob_order && flush_en && |(g_live & ~g_ret & {V{1'b1}}) && g_live[0] &&
             g_live[1] && g_seq[0] <= flush_seq && g_seq[1] > flush_seq);
      // V-O4: quiet falls when an entry retires and rises at its completion.
      c_quiet_cycle : cover (rob_order && !quiet_p && quiet && |gen);
      // An unretired entry whose tag is numerically below the head's (wrapped)
      // survives a partial flush.
      c_tag_wrap :
      cover (rob_order && flush_en && g_live[0] && !g_ret[0] && g_seq[0] <= flush_seq &&
             g_seq[0][TW-1:0] < gh[TW-1:0]);
      // A flush at N, then at N+1, while the removed entry awaits cleanup, an
      // older entry that survived the flush retires.
      c_flush_then_retire : cover (rob_order && |g_pending && commit_valid);
      // A retirement at N, then a flush at N+1 that keeps the retired entry.
      c_retire_then_flush :
      cover (rob_order && (flush_all || flush_en) && |(passing_p & g_live & g_ret));
      // An allocation in the cleanup cycle.
      c_cleanup_alloc : cover (rob_order && |g_pending && alloc_en);
      // An index cleaned at N+1 is allocated again at N+2.
      c_cleaned_reuse : cover (rob_order && alloc_en && pending_p[alloc_idx]);
      // An entry retiring on a full-flush edge stays live and retired after
      // the cycle in which its pending removal is overridden.
      c_retire_overrides_cleanup : cover (|(override_pp & live & retired));
    end
  end


  // Consume a held, matching memory token after the fourth allocation.
`ifdef FV118
  logic wrap_return_q;
  always_ff @(posedge i_clk) begin
    if (rst) wrap_return_q <= 0;
    else begin
      wrap_return_q <= rob_order && g_allocations[0] == 4 && gen[0] == 0 &&
          g_live[0] && live[0] && retired[0] && mem_token_q[0] &&
          token_seq_q[0] == g_seq[0] && token_gen_q[0] == gen[0] &&
          mem_done && mem_done_idx == 0 && done_mask[0];
      c_wrap_return_free :
      cover (rob_order && wrap_return_q && !live[0] && !mem_token_q[0] && !head_token_q[0]);
    end
  end
`endif
endmodule
