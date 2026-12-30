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
// Long-lived state of the executor during a BF16 command, stated from the
// harness's own copy of the command. bf16_walk includes this file with WATCH.
// It makes the walk's checks inductive: without it, an induction step may start
// with captured operands that no accepted command could have produced.

// Groups of N elements share one set of source registers. Port 0 reads A,
// port 1 reads B of a vector-vector multiply-add, and port 2 its addend.
function automatic logic [4:0] row(input int p, input logic [15:0] group);
  case (p)
    0: return va + 5'(is_n ? group : group >> 1);
    1: return vb + 5'(group >> 1);
    default: return vd + 5'(is_n ? group >> 1 : group);
  endcase
endfunction
function automatic logic wellformed(input command_t c);
  logic n, v;
  logic [4:0] d5, a5, b5;
  logic [31:0] to, a_regs, b_regs;
  n = c.insn[31:26] == 18 && c.insn[19:15] == 29;
  v = c.insn[31:26] == 59 && c.insn[14:12] == 1;
  d5 = c.insn[11:7];
  a5 = c.insn[24:20];
  b5 = c.insn[19:15];
  to = (n ? 32'hf : 32'hff) << d5;
  a_regs = (n ? 32'hff : 32'hf) << a5;
  b_regs = v ? 32'hf << b5 : '0;
  return c.vl <= MaxVl && c.first < MaxVl && c.rm < 5 && c.insn[6:0] == 7'h57 &&
        ((c.insn[31:26] == 18 && c.insn[14:12] == 1 && (b5 == 13 || b5 == 29)) ||
         (c.insn[31:26] == 59 && (v || c.insn[14:12] == 5))) &&
        !(|d5[1:0]) && !(|a5[1:0]) && (n ? !a5[2] : !d5[2]) &&
        (!v || (!(|b5[1:0]) && !(|(b_regs & to)))) &&
        (c.insn[25] || !(to[0] || a_regs[0] || b_regs[0])) &&
        (!(|(a_regs & to)) || (c.insn[31:26] == 18 && (n ? d5 == a5 : a5 == d5 + 4))) &&
        c.wr == to && c.rw == (to | a_regs | b_regs | 32'(!c.insn[25]));
endfunction

wire busy = dut.state != 0;
wire decoded = busy && dut.state != 1;  // PRE has loaded the decode
wire configured = decoded && dut.state != 2 && dut.state != 3;  // SNAP too
wire masked = !active.insn[25];
wire [2:0] used = {is_mac, is_mac && !is_vf, 1'b1};
wire [15:0] origin = active.first & 16'hfffe;
wire [15:0] group = index >> Bits;
wire snapshot = dut.state == 8 || walking;
wire ahead = walking && index[Bits-1:0] == N - 2 && dut.bf_roll_installed_q;

// This command writes a watched word only with a beat it has launched.
wire [4:0] from_vd = watch_row - vd;
wire [15:0] target = is_n ? 16'({from_vd, watch_word, 1'b0}) : 16'({from_vd, watch_word});
wire overwritten = active.wr[watch_row] && target >= origin && target < index;

typedef struct packed {
  logic [15:0] element;
  logic [4:0] base;
  logic narrow;
} source_t;
source_t from[10];
always_ff @(posedge clk) begin
  from[0] <= '{element: index, base: vd, narrow: is_n};
  for (int t = 1; t < 10; t++) from[t] <= from[t-1];
end
function automatic logic [VLEN/8-1:0] enabled(input logic [15:0] element, input logic narrow,
                                              input logic [1:0] lanes);
  logic [VLEN/8-1:0] one;
  one = (lanes[0] ? (narrow ? 32'h3 : 32'hf) : 32'h0) |
        (lanes[1] ? (narrow ? 32'hc : 32'hf0) : 32'h0);
  return narrow ? one << {element[Bits:0], 1'b0} : one << {element[Bits-1:0], 2'b00};
endfunction
function automatic logic holds(input logic [3:0][VLEN-1:0] data, input int p);
  return watch_row != addresses[p] || data[p][32*watch_word+:32] == old_word;
endfunction
wire [3:0][VLEN-1:0] arriving = REG_DATA ? read2 : read1;
// The tag that each beat still in a lane took at its launch.
logic [8:0][4:0] tag;
always_comb begin
  logic [4:0] following;
  following = front;
  for (int t = 8; t >= 0; t--) begin
    tag[t] = following;
    if (|pipe[t].lanes) following = following + 1'b1;
  end
end

always_ff @(posedge clk)
  if (past_valid) begin
    assert (dut.state <= 8 || walking);
    // With general FP read-ahead the phase decodes have their own
    // registers. Prove that they stay aligned with the local state.
    assert (dut.idle_port_q == !busy && !dut.bc_port_q);
    assert (dut.pre_q == (dut.state == 1) && dut.pre2_q == (dut.state == 2));
    assert (dut.snap_q == (dut.state == 3) && dut.extract_q == (dut.state == 8));
    assert (dut.issue_q == walking);
    assert (!pending || wellformed(head));
    assert (!dut.prepare_forward_q && !dut.broadcast_pending_q && !dut.serial_we_q &&
              dut.prepare_match_q == 0 && !dut.dot_pair_q && dut.return_remaining_q <= 9);
    // No general FP roll can be cancelled in this BF16-only walk.
    // A pending retry would arm it at the next ADDRESS state.
    p_no_roll_retry : assert (!dut.roll_retry_q);
    // General FP cannot request a capture here. Prove this for
    // each slice, including arbitrary induction starting states.
    assert (dut.slice_due_q == '0);
    assert (dut.slice_load == {3 * (VLEN / 32) {dut.capture}});
    assert (!dut.roll_q && !dut.force_addr_q && !dut.swapped_q &&
              !dut.mask_skip_q && !dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
              !dut.redminmax_q && !dut.mm_active_q && !dut.mm_prod_done_q &&
              !dut.iter_flight_q && dut.iter_done_q == '0 &&
              dut.stream_src_rdata_q == {2{dut.state == 3 || dut.state == 7}} &&
              dut.stream_nonstream_en_q ==
                  {2{busy && ((dut.state == 3 && dut.first_snapshot_q) ||
                              dut.state == 7 || dut.state == 8)}} &&
              dut.stream_in_stream_q == {2{walking}});
    if (watch_row == 0 && watch_word < MaxVl / 32)
      assert (word_q == mask_q[32*watch_word[Bits-3:0]+:32]);
    // Owners.
    assert ((&occupied ? oldest == tail : !(|occupied) ? oldest == tail :
                         occupied[oldest] && tail == !oldest));
    assert (dut.u_contexts.head_q == oldest);
    for (int k = 0; k < 2; k++)
    if (occupied[k]) begin
      assert (dut.u_contexts.finished_q[k] == finished[k] &&
                          dut.u_contexts.overlap_q[k] && dut.u_contexts.rw_q[k] == reads[k] &&
                          dut.u_contexts.wr_q[k] == writes[k]);
      assert (finished[k] == !(busy && dut.context_q == 1'(k)));
      if (OWNERS && pending)
        assert (dut.u_contexts.conflict_q[k] ==
            (|(head.rw & writes[k]) || (!vec_pkg::FpSumUnit && |(head.wr & reads[k]))));
    end
    if (&occupied)
      assert (!(|(writes[oldest] & reads[!oldest])) &&
              (vec_pkg::FpSumUnit || !(|(writes[!oldest] & reads[oldest]))));
    if (|occupied) assert (dut.context_q == !tail && !dut.forwardable_q[dut.context_q]);
    // The accepted command.
    if (busy) begin
      assert (wellformed(
          active
      ) && occupied[dut.context_q] && reads[dut.context_q] == active.rw &&
          writes[dut.context_q] == active.wr);
      assert (dut.insn_q == active.insn && dut.sew_q == 1 && dut.rm_q == active.rm &&
                            dut.vl_q == active.vl && dut.limit_q == active.vl &&
                            dut.scalar_q == active.fs);
      assert (dut.stream_q && !dut.broadcast_q && dut.forward_sources_q == 0 &&
                          dut.first_snapshot_q == (active.first == 0 && active.vl != 0));
      assert (dut.beat_idx == index && index >= origin && !index[0] &&
                dut.idx_q == (index == origin ? active.first : index));
      assert (dut.idx_done_q == (dut.idx_q >= active.vl));
      if (dut.state < 4) assert (index == origin);
      if (!walking) assert (index == origin || index[Bits-1:0] == 0);
      if (dut.state > 4) assert (dut.idx_q < active.vl);
      if (dut.state == 4 && index != origin) assert (dut.idx_q < active.vl);
      assert (addresses[3] == 0);
      // No write reaches a source before its last read.
      if (active.rw[watch_row] && !overwritten) assert (word_q == old_word);
      if (masked) assert (mask_q == old_mask);
    end
    if (decoded) begin
      assert (dut.scalar_form == is_vf && dut.conversion == !is_mac && dut.bf_q &&
                           dut.bf_mac_q == is_mac && dut.aw == (is_n ? 2 : 1) && dut.bw == 1 &&
                           dut.dw == (is_n ? 1 : 2) && dut.group_width == 2);
      assert (!(dut.reduce_op || dut.ordered_sum_q || dut.mask_dest ||
                            dut.scalar_move || dut.merge_op || dut.slide_op));
      assert (dut.expand_q == is_mac && dut.lane_kind_q == (is_mac ? 0 : 7) &&
                         dut.lane_op_q == 4'(is_n) && dut.lane_rm_q == active.rm &&
                         !(dut.lane_neg_prod_q || dut.lane_neg_add_q || dut.swap_ab_q ||
                           dut.dest_a_q));
      if (is_vf)
        assert (dut.scalar_element_q == ((&active.fs[63:16]) ? 64'(active.fs[15:0]) : 64'h7fc0));
    end
    if (configured) begin
      if (masked) assert (dut.mask_q[MaxVl-1:0] == old_mask);
    end
    // The read pipeline, from the address to the snapshot.
    if (busy && dut.state <= 3 || (dut.state >= 5 && dut.state <= 7))
      for (int p = 0; p < 3; p++) begin
        assert (addresses[p] == row(p, dut.state <= 3 ? 16'd0 : group));
        if (used[p] && (dut.state == 2 || dut.state == 6)) assert (holds(read1, p));
        if (used[p] && (dut.state == 7 || (dut.state == 3 && dut.first_snapshot_q)))
          assert (holds(arriving, p));
      end
    if (masked && dut.state == 2) assert (read1[3][MaxVl-1:0] == old_mask);
    if (masked && dut.state == 3) assert (arriving[3][MaxVl-1:0] == old_mask);
    if (snapshot)
      for (int p = 0; p < 3; p++)
      if (used[p] && watch_row == row(p, group + 16'(ahead)))
        assert (dut.regs_q[p][32*watch_word+:32] == old_word);
    if (snapshot || (busy && dut.state inside {2, 3, 7}))
      for (int l = 0; l < 2; l++)
      assert (dut.stream_offsets_q[l] == dut.element_offsets(
          index + (walking ? 16'd2 : 16'd0) + 16'(l)
      ));
    // Beats in flight.
    assert (back == front + 5'(inflight));
    assert (dut.u_lane.launched_q[8:0] == {pipe[8].lanes[0], pipe[7].lanes[0],
          pipe[6].lanes[0], pipe[5].lanes[0], pipe[4].lanes[0], pipe[3].lanes[0],
          pipe[2].lanes[0], pipe[1].lanes[0], pipe[0].lanes[0]});
    assert (dut.g_lane[1].u_lane.launched_q[8:0] == {pipe[8].lanes[1],
          pipe[7].lanes[1], pipe[6].lanes[1], pipe[5].lanes[1], pipe[4].lanes[1],
          pipe[3].lanes[1], pipe[2].lanes[1], pipe[1].lanes[1], pipe[0].lanes[1]});
    for (int t = 0; t < 9; t++) assert (pipe[t].raised == 0);  // Set at the return.
    for (int t = 9; t >= 0; t--)
    if (|pipe[t].lanes) begin
      assert (occupied[pipe[t].slot] && writes[pipe[t].slot][pipe[t].regno] &&
                         !from[t].element[0] &&
                         pipe[t].regno == from[t].base +
                             5'(from[t].element >> (from[t].narrow ? Bits + 1 : Bits)) &&
                         pipe[t].enables == enabled(
          from[t].element, from[t].narrow, pipe[t].lanes
      ));
      if (busy && pipe[t].slot == dut.context_q)
        assert (from[t].base == vd && from[t].narrow == is_n &&
                               from[t].element >= origin && from[t].element < index);
      if (t < 9) begin
        assert (dut.tags_q[tag[t]] == from[t].element &&
                  dut.tag_active_q[tag[t]] == pipe[t].lanes &&
                  dut.tag_context_q[tag[t]] == pipe[t].slot &&
                  dut.tag_vd_q[tag[t]] == from[t].base &&
                  dut.tag_dw_q[tag[t]] == (from[t].narrow ? 1 : 2));
      end
    end
    // With DOT_PAIR off the head carries seven byte bits at both widths.
    if (inflight != 0) begin
      assert (dut.head_idx_q == dut.tags_q[front][$clog2(VLEN)-1:0] &&
              dut.head_byte_q == 7'(dut.tags_q[front] << dut.tag_dw_q[front]) && dut.head_waddr_q ==
              dut.tag_vd_q[front] + 5'((dut.tags_q[front] << dut.tag_dw_q[front]) >> (Bits + 2)) &&
              dut.head_active_q == dut.tag_active_q[front] && dut.head_context_q ==
              dut.tag_context_q[front] && dut.head_dw_q == dut.tag_dw_q[front]);
    end
  end

if (vec_pkg::FpSumUnit) begin : g_no_sum
  // sum_q is instruction payload, loaded on acceptance and unreset.
  // The open request and the accumulator must be idle even between commands.
  always_ff @(posedge clk)
    if (past_valid) begin
      if (busy) assert (!dut.sum_q);
      assert (!dut.sum_new_q && !dut.sum_open && !dut.sum_issue_q &&
              !dut.sum_take && !dut.g_sum.u_sum.busy_q);
    end
end

// Read-ahead. The request, its age and the installed snapshot name the group
// after the one being consumed.
if (riscv_pkg::VectorBf16Rolling && REG_DATA) begin : g_ahead
  wire [15:0] requested = group + (ahead ? 16'd2 : 16'd1);
  wire [ 2:0] age = dut.g_bf_roll.age_q;
  always_ff @(posedge clk)
    if (past_valid) begin
      assert ($onehot0(age));
      assert (!dut.bf_roll_installed_q || (ahead && dut.bf_roll_q));
      if (dut.bf_roll_q)
        assert (busy && active.first == 0 && active.vl > N &&
                  (dut.state == 2 || dut.state == 3 || snapshot));
      if (dut.bf_roll_q && snapshot) begin
        // One request is outstanding for as long as there is a later group.
        assert ((age != 0) == ((requested << Bits) < active.vl));
        if (dut.state == 8) assert (index == 0);
      end
      if (dut.bf_roll_q && snapshot && age != 0) begin
        assert (dut.g_bf_roll.bf_owner_q == dut.context_q &&
                  dut.g_bf_roll.bf_group_q == requested[2:0]);
        // Both read registers have it before the penultimate beat asks for it.
        if (walking)
          case (index[Bits-1:0])
            0: if (index != 0) assert (!age[0]);
            2: assert (index == 2 ? !age[0] : age[2]);
            N - 2: assert (ahead);
            default: assert (age[2]);
          endcase
        for (int p = 0; p < 3; p++) begin
          assert (addresses[p] == row(p, requested));
          if (used[p] && !age[0]) assert (holds(read1, p));
          if (used[p] && age[2]) assert (holds(read2, p));
        end
      end
    end
end else begin : g_no_ahead
  always_ff @(posedge clk) if (past_valid) assert (!dut.bf_roll_q && !dut.bf_roll_installed_q);
end
