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

// Check the local transport equations with arbitrary stalls. Separately,
// follow an independent position through eight words of each geometry.
// Distinct per-row values cross two actual read registers. A single
// operation never rereads a written destination word.
module vec_fp_roll_formal #(
    parameter int unsigned VLEN = 256,
    parameter bit LOCAL_CHECK = 0,
    parameter int SHAPE = -1,
    parameter int unsigned LANES = 2
) (
    input logic clk,
    reset,
    input logic [LANES-1:0] block,
    input logic [3:0] geometry,
    input logic [1:0] delay_choice,
    input logic [$clog2(VLEN)-1:0] length,
    input logic [VLEN-1:0] mask
);
  localparam int unsigned ByteBits = $clog2(VLEN / 8);
  localparam int unsigned RollBits = $clog2(VLEN / 32);
  localparam int unsigned ElemBits = $clog2(VLEN);
  localparam int unsigned Drain = 140 + (VLEN - 256) / 4;
  logic [3:0] shape;
  logic [1:0] delay;
  logic [1:0] sew, aw_w, bw_w, dest;
  logic [5:0] f6_s;
  logic [2:0] f3_s;
  logic [4:0] vs1_s;
  logic dest_a_s, uses_b_s, is_scalar_s;
  always_comb begin
    sew = 2'd1;
    aw_w = 2'd1;
    bw_w = 2'd1;
    dest = 2'd1;
    f6_s = 6'h2c;
    f3_s = 3'd1;
    vs1_s = 5'd24;
    dest_a_s = 1'b0;
    uses_b_s = 1'b1;
    is_scalar_s = 1'b0;
    case (shape)
      4'd0: ;
      4'd1: begin
        sew  = 2'd2;
        aw_w = 2'd2;
        bw_w = 2'd2;
        dest = 2'd2;
      end
      4'd2: begin
        sew  = 2'd1;
        aw_w = 2'd1;
        bw_w = 2'd1;
        dest = 2'd2;
        f6_s = 6'h3c;
      end
      4'd3: begin
        sew  = 2'd2;
        aw_w = 2'd2;
        bw_w = 2'd2;
        dest = 2'd3;
        f6_s = 6'h3c;
      end
      4'd4: begin
        sew  = 2'd3;
        aw_w = 2'd3;
        bw_w = 2'd3;
        dest = 2'd3;
      end
      4'd5: begin
        sew = 2'd2;
        aw_w = 2'd2;
        bw_w = 2'd2;
        dest = 2'd2;
        f6_s = 6'h28;
        dest_a_s = 1'b1;
      end
      4'd6: begin
        sew = 2'd2;
        aw_w = 2'd2;
        bw_w = 2'd2;
        dest = 2'd2;
        f6_s = 6'h12;
        vs1_s = 5'd1;
        uses_b_s = 1'b0;
      end
      4'd7: begin
        sew = 2'd2;
        aw_w = 2'd3;
        bw_w = 2'd2;
        dest = 2'd3;
        f6_s = 6'h34;
        f3_s = 3'd5;
        uses_b_s = 1'b0;
        is_scalar_s = 1'b1;
      end
      default: begin
        sew  = 2'd2;
        aw_w = 2'd3;
        bw_w = 2'd2;
        dest = 2'd3;
        f6_s = 6'h34;
      end
    endcase
  end
  wire [ElemBits-1:0] epw = ElemBits'(VLEN / 8) >> dest;
  wire [ElemBits-1:0] maximum = epw << 3;
  wire [ElemBits-1:0] vl = LOCAL_CHECK ? (length <= maximum ? length : maximum) : maximum - 1;
  wire [VLEN-1:0] v0 = LOCAL_CHECK ? mask : {VLEN / 8{8'hf3}};
  logic past = 0;
  wire rst = !past || (LOCAL_CHECK && reset);
  logic [7:0] t;
  wire valid = !rst && t == 0;
  // The two-lane 512-bit crossings fall between the fixed stall
  // patterns. Let the geometry cover also block individual beats of
  // the first double-precision row. Keep all four fixed BMC schedules.
  wire cross_stall = VLEN == 512 && LANES == 2 && SHAPE < 0 && vec_pkg::FpRolling &&
      delay == 0 && t >= 5 && t <= 9 && block[0];
  wire [LANES-1:0] stalls = LOCAL_CHECK ? block :
      (cross_stall || (delay == 1 && t >= 4 && t <= 5) || (delay == 2 && t == 5) ||
       (delay == 3 && (t == 7 || (t >= 10 && t < 13)))) ? {LANES{1'b1}} : '0;
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] rf, fabric;
  logic ready, we, idle;
  wire [31:0] insn = {f6_s, 1'b0, 5'd8, vs1_s, f3_s, 5'd16, 7'h57};
  function automatic logic [VLEN-1:0] row(input logic [4:0] r);
    return {VLEN / 16{11'd0, r}};
  endfunction
  always_ff @(posedge clk) begin
    for (int n = 0; n < 3; n++) rf[n] <= row(addr[n]);
    rf[3]  <= v0;
    fabric <= rf;
  end
  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(LANES),
      .VRF_REG_DATA(1),
      .PREDECODED_OVERLAP(1),
      .REGISTERED_HAZARD(1),
      .EXTERNAL_READ_MUX(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_overlap(1),
      .i_sew(sew),
      .i_vl(16'(vl)),
      .i_vstart('0),
      .i_scalar(64'hffffffff_00000000),
      .i_frm(0),
      .i_rw_mask(32'hffffff01),
      .i_wr_mask(32'hff0000),
      .i_selected_addr(addr),
      .i_selected_fp(!idle),
      .i_rdata(fabric),
      .o_raddr(addr),
      .i_block_next(stalls),
      .o_we(we),
      .o_wbe(),
      .o_waddr(),
      .o_wdata(),
      .o_ready(ready),
      .o_idle(idle),
      .o_flags_valid(),
      .o_flags(),
      .o_rw_mask(),
      .o_wr_mask()
  );

  wire step = dut.issue_q && (dut.stream_active_q == 0 || dut.stream_launch);
  wire [RollBits-1:0] due_pair = dut.last_pair_q == '0 ? '0 : (dut.last_pair_q - 1'b1);
  wire at_due = dut.roll_q && dut.issue_q && dut.group_q < dut.last_group_q &&
      dut.pair_q == due_pair;
  wire cancel = at_due && (dut.last_pair_q <= 1) && !step;
  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      shape <= SHAPE < 0 ? (geometry <= 4'd8 ? geometry : 4'd0) : 4'(SHAPE);
      delay <= delay_choice;
    end
    if (rst) t <= 0;
    else if (t < (VLEN == 512 ? 216 : 200)) t <= t + 1;
    if (past) begin
      p_step : assert (dut.stream_step == step);
      p_issue : assert (dut.issue_q == (dut.state == 15));
      // In an arbitrary induction state a local word or position copy
      // could disagree with the shared decision. Prove the relation on
      // every edge so that a missed take also holds every data slice.
      p_due :
      assert (dut.due_q == {3{at_due}} && dut.slice_due_q == {3 * (VLEN / 32) {at_due}} &&
              (!dut.roll_q || dut.slice_word_q == {3 * (VLEN / 32) {dut.expected_word_q}}) &&
              dut.slice_load == {3 * (VLEN / 32) {dut.capture || dut.roll_swap}});
      p_cancel : assert (dut.roll_cancel == cancel);
      p_take : assert (dut.roll_swap == (at_due && step && dut.current_match));
      p_force : assert (!dut.force_addr_q || (!dut.step_registers && !dut.roll_q));
      if ($past(rst)) begin
        p_reset : assert (!dut.roll_q && !dut.roll_retry_q && !dut.force_addr_q && !we && idle);
      end else begin
        if ($past(cancel || dut.roll_miss)) begin
          p_abort : assert (!dut.roll_q && dut.force_addr_q && !dut.swapped_q);
          p_invalidate :
          assert (!dut.addr_tag_q.valid && !dut.rf_tag_q.valid && !dut.data_tag_q.valid);
          p_keep : assert ($stable(dut.regs_q));
        end
        if ($past(dut.issue_q && !step)) begin
          p_operands :
          assert ($stable(
              {
                dut.idx_q,
                dut.stream_active_q,
                dut.stream_a_q,
                dut.stream_b_q,
                dut.stream_c_q,
                dut.mask_q,
                dut.regs_q,
                dut.stream_offsets_q
              }
          ));
          if ($past(dut.roll_q))
            p_position : assert ($stable({dut.group_q, dut.pair_q, dut.pairs_left_q}));
        end
        if ($past(dut.roll_swap)) begin
          p_saved : assert (dut.regs_q == $past(fabric[2:0]));
        end
        if ($past(dut.force_addr_q && step && dut.group_end && !dut.final_stream))
          p_rebuild : assert (dut.state == 4);
      end
    end
  end
  if (LOCAL_CHECK) begin : g_local
    always @(posedge clk) begin
      if (past) begin
        p_accept : assert (!valid || dut.state == 0);
        p_phase : assert (dut.pre_q == (dut.state == 1) && dut.snap_q == (dut.state == 3));
        p_size :
        assert (!(dut.roll_q || dut.roll_retry_q) ||
            (VLEN == 512 ?
             (LANES == 4 ? (dut.last_pair_q inside {1, 3, 7, 15}) :
                           (dut.last_pair_q inside {3, 7, 15})) :
             (LANES == 4 ? (dut.last_pair_q inside {0, 1, 3, 7}) :
                           (dut.last_pair_q inside {1, 3, 7}))));
        // None of these shapes is BF16. In the two-lane model a stale
        // installed BF16 row could otherwise bypass the address rebuild
        // indefinitely in an arbitrary induction state.
        p_retry :
        assert ((!dut.pre_q || !dut.force_addr_q) && !dut.redminmax_q &&
            (LANES != 2 || ((!dut.pre_q || !dut.bf_d) && !dut.bf_roll_q &&
                            !dut.bf_roll_installed_q)) &&
            dut.roll_more_next_q ==
                (vec_pkg::FpRolling &&
                 (({1'b0, dut.group_q} + 4'd1) < {1'b0, dut.last_group_q})) &&
            dut.stream_src_rdata_q ==
                {LANES{(dut.state == 3) || (dut.state == 7) ||
                       (vec_pkg::FpRolling && (dut.state == 15) &&
                        dut.roll_q && dut.roll_single)}} &&
            dut.stream_nonstream_en_q ==
                {LANES{dut.stream_q && ((dut.state == 3 && dut.first_snapshot_q) ||
                                        dut.state == 7 || dut.state == 8)}} &&
            dut.stream_in_stream_q == {LANES{dut.stream_q && (dut.state == 15)}});
      end
    end
  end
  if (!LOCAL_CHECK) begin : g_walk
    logic [ElemBits-1:0] idx, launches;
    logic canceled;
    wire op_4 = (LANES == 4) && (shape != 4'd6);
    wire [ElemBits-1:0] step_w = op_4 ? 8'd4 : 8'd2;
    // Ordinary masked reads skip empty pairs. In the repeated f3 mask
    // each hole is exactly one pair, followed by two active elements.
    // Rolling reads visit every position even after a canceled request.
    wire [ElemBits-1:0] next_idx = idx + step_w;
    wire skip_pair = !vec_pkg::FpRolling && !op_4 && next_idx < vl && !(|v0[next_idx+:2]);
    // The final partial pair keeps its low element, so every mask byte
    // contributes three launches in the ordinary two-lane walks.
    wire count_ok = vec_pkg::FpRolling || launches == (maximum >> 3) * 8'd3;
    wire [ElemBits-1:0] word_index = idx >> (ByteBits - dest);
    wire [ElemBits-1:0] a_index = idx >> (ByteBits - aw_w);
    wire [ElemBits-1:0] b_index = idx >> (ByteBits - bw_w);
    wire [ElemBits-1:0] pair_index = (idx & (epw - 1)) >> (op_4 ? 2 : 1);
    logic [LANES-1:0] live;
    always_comb begin
      for (int k = 0; k < int'(LANES); k++) begin
        live[k] = (k < 2 || op_4) && (idx + ElemBits'(k) < vl) && v0[idx+ElemBits'(k)];
      end
    end
    wire [63:0] a_mask = aw_w == 1 ? 64'hffff : aw_w == 2 ? 64'hffffffff : '1;
    wire [63:0] b_mask = bw_w == 1 ? 64'hffff : bw_w == 2 ? 64'hffffffff : '1;
    wire [63:0] dest_mask = dest == 1 ? 64'hffff : dest == 2 ? 64'hffffffff : '1;
    wire [63:0] exp_a = 64'(row(5'd8 + 5'(a_index))) & a_mask;
    wire [63:0] exp_b = is_scalar_s ? 64'd0 : (64'(row(5'd24 + 5'(b_index))) & b_mask);
    wire [63:0] exp_c = 64'(row(5'd16 + 5'(word_index))) & dest_mask;
    always @(posedge clk) begin
      if (rst) begin
        idx <= 0;
        launches <= 0;
        canceled <= 0;
      end else begin
        if (step) idx <= next_idx + (skip_pair ? 8'd2 : 8'd0);
        if (dut.stream_launch) launches <= launches + 1'b1;
        if (cancel) canceled <= 1;
        if (dut.state == 7) canceled <= 0;
        if (valid) assert (ready);
        if (dut.issue_q) begin
          p_index : assert (dut.idx_q == idx && idx < vl);
          p_active : assert (dut.stream_active_q == live);
          p_empty : assert (live != 0 || (vec_pkg::FpRolling && step && !dut.stream_launch));
          p_mode : assert (dut.roll_q == (vec_pkg::FpRolling && !canceled));
          for (int k = 0; k < int'(LANES); k++) begin
            assert (!(k < 2 || op_4) || dut.stream_a_q[k] == (dest_a_s ? exp_c : exp_a));
            assert (!(k < 2 || op_4) || !(uses_b_s || is_scalar_s) || dut.stream_b_q[k] == exp_b);
            assert (!(k < 2 || op_4) || dut.stream_c_q[k] == (dest_a_s ? exp_a : exp_c));
          end
          if (dut.roll_q) begin
            p_coordinates : assert (dut.group_q == word_index && dut.pair_q == pair_index);
            p_remaining :
            assert (dut.pairs_left_q == (op_4 ? ((vl - idx + 3) / 4) : ((vl - idx + 1) / 2)));
            p_cross :
            assert (dut.roll_cross == (step && (idx + step_w) % epw == 0 && idx + step_w < vl));
            p_service : assert (!at_due || !step || dut.current_match);
          end
        end
        if (dut.roll_q) begin
          p_bound :
          assert (dut.addr_tag_q.valid && (!dut.request_next || dut.addr_tag_q.word_idx < 7));
          p_a : assert (addr[0] == 8 + (dut.addr_tag_q.word_idx >> (dest - aw_w)));
          p_b : assert (!uses_b_s || addr[1] == 24 + (dut.addr_tag_q.word_idx >> (dest - bw_w)));
          p_d : assert (addr[2] == 16 + dut.addr_tag_q.word_idx);
        end
        p_drain : assert (t < Drain || (idx == maximum && count_ok && idle && !we));
        c_q2 : cover (dest == 3 && dut.issue_q && word_index == 7);
        c_q4 : cover (dest == 2 && dut.issue_q && word_index == 7);
        c_q8 : cover (dest == 1 && dut.issue_q && word_index == 7);
        if (vec_pkg::FpRolling) begin
          c_empty : cover (step && live == 0);
        end else begin
          c_skip : cover (step && dut.idx_q == 4 && idx == 4 && launches == 1 && live == 3);
        end
        c_tail :
        cover (LANES == 4 ? (step && idx + step_w > vl && (|live)) :
               (step && live == 1 && idx + 1 == vl));
        if (vec_pkg::FpRolling) begin
          // A two-lane 512-bit row always has at least four beats.
          // Its due request survives a stall. Four lanes still test cancellation.
          if (VLEN == 512 && LANES == 2) begin
            c_hold_long : cover (at_due && !step && !cancel);
            c_resume : cover ($past(at_due && !step) && dut.roll_swap);
          end else begin
            c_cancel : cover (cancel);
            c_recovery : cover (canceled && dut.state == 7);
          end
          c_cross_wait : cover (dut.roll_q && dut.swapped_q && !step);
          if (SHAPE < 0) begin
            c_double :
            cover (shape == 4 && dut.roll_q &&
                   (VLEN == 512 ? (LANES == 4 ? dut.roll_short : !dut.roll_short) :
                    (LANES == 4 ? dut.roll_single : dut.roll_short)) &&
                   dut.issue_q && word_index == 7);
            c_vfmadd :
            cover (shape == 5 && dut.roll_q &&
                   (dut.roll_short == (VLEN == 256 && LANES == 4)) &&
                   dut.issue_q && word_index == 7);
            c_vfcvt : cover (shape == 6 && dut.roll_q && dut.issue_q && word_index == 7);
            c_vfwadd_wf :
            cover (shape == 7 && dut.roll_q &&
                   (VLEN == 512 ? (LANES == 4 ? dut.roll_short : !dut.roll_short) :
                    (LANES == 4 ? dut.roll_single : dut.roll_short)) &&
                   dut.issue_q && word_index == 7);
            c_vfwadd_wv :
            cover (shape == 8 && dut.roll_q &&
                   (VLEN == 512 ? (LANES == 4 ? dut.roll_short : !dut.roll_short) :
                    (LANES == 4 ? dut.roll_single : dut.roll_short)) &&
                   dut.issue_q && word_index == 7);
          end
        end
      end
    end
  end
endmodule

// Split the two-bit delay choice on the reset edge. Each BMC trace
// samples it exactly once, so these four walks exhaust the same inputs.
// Keep arbitrary backpressure in the local proof and free cover choices.
module vec_fp_roll_walk_formal #(
    parameter int unsigned VLEN = 256,
    parameter int SHAPE = 0,
    parameter int unsigned LANES = 2
) (
    input logic clk,
    reset,
    input logic [LANES-1:0] block,
    input logic [3:0] geometry,
    input logic [$clog2(VLEN)-1:0] length,
    input logic [VLEN-1:0] mask
);
  for (genvar k = 0; k < 4; k++) begin : g_delay
    vec_fp_roll_formal #(
        .VLEN (VLEN),
        .SHAPE(SHAPE),
        .LANES(LANES)
    ) walk (
        .clk(clk),
        .reset(reset),
        .block(block),
        .geometry(geometry),
        .delay_choice(2'(k)),
        .length(length),
        .mask(mask)
    );
  end
endmodule
