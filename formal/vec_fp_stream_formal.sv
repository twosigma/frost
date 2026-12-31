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

// Arithmetic contracts. Each lane and the ordered-sum adder return accepted
// elements in order with arbitrary latency, data and flags; the harness below
// allows split returns for divide and simultaneous returns for fixed-latency
// beats. A sum result returns no earlier than the second clock
// after its launch (the adder has four to fourteen registers, and the
// executor registers its next-step decision in between). Readiness, its
// prediction and latency are arbitrary for fixed operations. For divide
// each lane can finish independently after an unbounded delay. The caller
// proof checks the one-clock separation of unit ready and lane return.
// Reset cancels pipeline contents. Numerical results are checked against the
// differential reference separately.
`ifndef VEC_FP_REAL
module vec_fp_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  (* anyseq *) logic ready, ready_next, respond;
  (* anyseq *)logic [ 4:0] latency;
  (* anyseq *)logic [63:0] value;
  (* anyseq *)logic [ 4:0] flags;
  assign o_pmu_normalize = 1'b0;
  assign o_ready = ready;
  assign o_ready_next = ready_next;
  assign o_valid = respond;
  assign o_latency = latency;
  assign o_result = value;
  assign o_flags = flags;
endmodule

// verilog_lint: waive module-filename
module vec_fp_fma_lite_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  vec_fp_lane #(
      .EXECUTOR_ONLY(EXECUTOR_ONLY)
  ) u_impl (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_kind,
      .i_op,
      .i_aw,
      .i_bw,
      .i_dw,
      .i_rm,
      .i_signed(1'b0),
      .i_neg_prod,
      .i_neg_add,
      .i_a,
      .i_b,
      .i_c,
      .o_pmu_normalize(),
      .o_ready,
      .o_ready_next,
      .o_valid,
      .o_latency,
      .o_result,
      .o_flags
  );
endmodule

module vec_ordered_sum (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_acc,
    output logic o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  (* anyseq *) logic respond;
  (* anyseq *) logic [63:0] value;
  (* anyseq *) logic [4:0] flags;
  assign o_valid  = respond;
  assign o_result = value;
  assign o_flags  = flags;
endmodule

`endif
module vec_fp_stream_formal #(
    parameter bit VRF_REG_DATA = 1'b0,
    // The full 32-entry ring is first visible to a cover at step 77 (86 with
    // registered read data); its own cover tasks search from just below.
    parameter bit FULL_RING_COVER = 1'b0
) (
    input logic clk
);
  logic past_valid = 1'b0;
  (* anyseq *) logic reset, request, choose;
  (* anyseq *) logic [3:0] family;
  (* anyseq *) logic masked;
  (* anyseq *) logic [6:0] length, restart;
  (* anyseq *) logic [1:0] input_width;
  (* anyseq *) logic [3:0][127:0] rdata;
  (* anyseq *) logic [63:0] scalar;
  (* anyseq *) logic [31:0] rw_mask, wr_mask;
  logic rst, valid, idle, flags_valid, we;
  logic [4:0] flags, waddr;
  logic [127:0] wdata;
  logic [15:0] wbe;
  logic [31:0] insn;
  logic [1:0] sew;
  logic wide_operand;
  assign rst   = !past_valid || reset;
  assign valid = request && idle && !rst;
  always @(posedge clk) past_valid <= 1'b1;
  always_comb begin
    assume (input_width >= 1 && input_width <= 3);
    assume (family <= 12);
    insn = {6'h24, !masked, 5'd8, 5'd24, 3'd1, 5'd16, 7'h57};
    sew = input_width;
    wide_operand = family == 1 || family == 2 || family == 8;
    case (family)
      1: begin
        insn[31:26] = 6'h3c;
        sew = input_width == 3 ? 2 : input_width;
      end
      2: begin
        insn[31:26] = 6'h12;
        insn[19:15] = 12;
        sew = input_width == 3 ? 2 : input_width;
      end
      3: insn[31:26] = 4;
      4: begin
        insn[31:26] = 6'h17;
        insn[25] = 1;
        insn[24:20] = 0;
        insn[14:12] = 5;
      end
      5: insn[31:26] = 3;
      6: insn[31:26] = 6'h20;
      7: insn[31:26] = 6'h18;
      8: begin
        insn[31:26] = 6'h12;
        insn[19:15] = 20;
        sew = input_width == 3 ? 2 : input_width;
      end
      9: begin
        insn[31:26] = 6'h17;
        insn[25] = 0;
        insn[14:12] = 5;
      end
      10, 11: begin
        insn[31:26] = family == 10 ? 6'h0e : 6'h0f;
        insn[14:12] = 5;
      end
      12: begin
        // Widening unordered sum: exact conversion, then the dedicated adder.
        insn[31:26] = 6'h31;
        sew = input_width == 3 ? 2 : input_width;
      end
      default: ;
    endcase
    assume (length <= (128 >> (wide_operand ? sew + 1 : sew)));
  end
  vec_fp_exec #(
      .VLEN(128),
      .VRF_REG_DATA(VRF_REG_DATA)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_sew(sew),
      .i_vl({9'b0, length}),
      .i_vstart((family == 5 || family == 12) ? 16'b0 : {9'b0, restart}),
      .i_scalar(scalar),
      .i_frm(3'b0),
      .i_rw_mask(rw_mask),
      .i_wr_mask(wr_mask),
      .o_ready(),
      .o_wr_mask(),
      .o_rw_mask(),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_raddr(),
      .i_rdata(rdata),
      .o_we(we),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_wbe(wbe)
  );

  // Streaming work counts beats (one tag each); serial work counts lane 0 or
  // ordered-adder elements. Variable-latency divide/sqrt beats complete once
  // all active lanes have returned (joined via iter_done_q).
  wire serial_launch = dut.serial_start || dut.ordered_launch;
  wire launch = dut.stream_launch || serial_launch;
  wire ordered_active_return = dut.ordered_valid && dut.active_q;
  logic [6:0] pending_q;
  logic [1:0] ordered_pending_q;
  logic [1:0] g_iter_done_q;
  logic [1:0][63:0] g_iter_res_q;
  logic [1:0][4:0] g_iter_flags_q;
  logic [4:0] flags_q, beat_flags;
  logic instruction_q, sent_q;
  logic tracked_q, expect_write_q;
  logic [ 6:0] ahead_q;
  logic [15:0] index_q;
  logic [ 1:0] active_lanes_q;
  logic [ 4:0] selected_slot_q;
  logic [ 4:0] expected_addr_q;
  logic [127:0] expected_data_q, beat_data;
  logic [15:0] expected_be_q, beat_be;
  logic acc_seen_q, ordered_launch_q;
  logic [63:0] acc_ref_q;
  // Count an in-order beat only when the shadow mask and live pulses cover
  // its FIFO tag. A premature pop must fail even if no later lane responds.
  wire [1:0] head_mask = dut.tag_active_q[dut.tag_head_q];
  wire [1:0] answers = g_iter_done_q | dut.lane_returns;
  wire beat_complete = pending_q != 0 && ((answers & head_mask) == head_mask);
  // A lane can run for arbitrarily long. When the unit finishes, ready
  // rises one cycle before the output pulse. Data and flags stay free.
  (* anyseq *) logic [1:0] finish;
  logic [1:0] working, finishing, output_due;
  wire [1:0] start = dut.stream_launch && dut.lane_kind_q == 2 ? dut.stream_active_q : '0;
  wire [1:0] work_next = (working & ~finish) | start;
  always @(posedge clk) begin
    if (rst) begin
      working <= 0;
      finishing <= 0;
      output_due <= 0;
    end else begin
      working <= work_next;
      finishing <= working & finish;
      output_due <= finishing;
    end
  end
  // Derive the masks from the physical FIFO, independently of the
  // reservation flops. Strip a completed head before checking conflicts.
  wire [1:0] tag1 = pending_q >= 2 ? dut.tag_active_q[dut.tag_head_next] : '0;
  wire [1:0] tag2 = pending_q >= 3 ? dut.tag_active_q[dut.tag_head_next+5'd1] : '0;
  wire [1:0] retiring = beat_complete ? head_mask : 2'b00;
  wire [1:0] first = beat_complete ? tag1 : head_mask;
  wire [1:0] second = beat_complete ? tag2 : tag1;
  wire [1:0] held = (|(first & working)) ? first : 2'b00;
  wire returned = dut.stream_q ? beat_complete : dut.lane_valid;
  wire pick = choose && dut.stream_launch && !dut.cmp_q && !tracked_q && !expect_write_q;
  wire selected_return = tracked_q && returned && ahead_q == 0;
  wire [15:0] selected_byte = index_q << dut.dw;

  // Divide results can arrive in either order, once per active element.
  // Fixed-latency lanes return together. Serial results use lane 0 or the adder.
  always_comb begin
    if (!rst) begin
`ifdef VEC_FP_REAL
      if (pending_q == 0) assert (dut.lane_returns == 0);
      if (ordered_pending_q == 0 || ordered_launch_q) assert (!dut.ordered_valid);
      if (pending_q != 0 && dut.stream_q) begin
        if (dut.lane_kind_q == 2) begin
          assert ((dut.lane_returns & ~(head_mask | tag1)) == 2'b00);
          assert ((dut.lane_returns & g_iter_done_q) == 2'b00);
        end else begin
          assert (!(|dut.lane_returns) || dut.lane_returns == head_mask);
        end
        assert (!dut.ordered_valid);
      end
      if (pending_q != 0 && !dut.stream_q) begin
        assert (!dut.lane_returns[1]);
        assert (!dut.lane_returns[0] || !dut.ordered_sum_q);
        assert (!dut.ordered_valid || dut.ordered_sum_q);
      end
`else
      if (pending_q == 0) assume (dut.lane_returns == 0);
      if (dut.stream_q && dut.lane_kind_q == 2) assume (dut.real_ready_next == ~work_next);
      if (ordered_pending_q == 0 || ordered_launch_q) assume (!dut.ordered_valid);
      if (pending_q != 0 && dut.stream_q) begin
        if (dut.lane_kind_q == 2) begin
          assume (dut.lane_returns == output_due);
        end else begin
          assume (!(|dut.lane_returns) || dut.lane_returns == head_mask);
        end
        assume (!dut.ordered_valid);
      end
      if (pending_q != 0 && !dut.stream_q) begin
        assume (!dut.lane_returns[1]);
        assume (!dut.lane_returns[0] || !dut.ordered_sum_q);
        assume (!dut.ordered_valid || dut.ordered_sum_q);
      end
`endif
    end
  end

  // Every queued beat belongs to the current instruction: its context,
  // destination and element width.
  logic fifo_current;
  always_comb begin
    fifo_current = 1'b1;
    for (int i = 0; i < 32; i++) begin
      if (5'(i - int'(dut.tag_head_q)) < dut.tag_count_q) begin
        fifo_current &= (|dut.tag_active_q[i]) && dut.tag_context_q[i] == dut.context_q &&
            dut.tag_vd_q[i] == dut.vd && dut.tag_dw_q[i] == dut.dw;
      end
    end
  end

  wire stream_encoding = !(dut.insn_q[14:12] != 5 &&
      (dut.f6 == 1 || dut.f6 == 3 || dut.f6 == 6'h31 || dut.f6 == 6'h33)) && dut.f6 != 6'h10 &&
      dut.f6 != 6'h17 && dut.f6 != 6'h0e && dut.f6 != 6'h0f;
  logic single_instruction;
  always_comb begin
    single_instruction = dut.u_contexts.valid_q == 2'b00 ||
        dut.u_contexts.valid_q == (2'b01 << dut.context_q);
    // The parallel phase bits qualify admission, launch and serial writes.
    single_instruction &= dut.idle_port_q == (dut.state == 0) &&
        dut.bc_port_q == (dut.state == 17) &&
        dut.serial_we_q == (dut.state == 13 && dut.write_q) &&
        dut.issue_q == (dut.state == 15) && dut.pre_q == (dut.state == 1) &&
        dut.pre2_q == (dut.state == 2) && dut.snap_q == (dut.state == 3) &&
        dut.extract_q == (dut.state == 8);
    // None of the families in this harness are vfredmin/vfredmax.
    single_instruction &= !dut.redminmax_q && !dut.mm_active_q && !dut.mm_prod_done_q &&
        dut.mm_flt_q == 0 && dut.iter_done_q == g_iter_done_q &&
        dut.iter_flight_q == (dut.u_contexts.valid_q != 0 && dut.stream_q &&
                              dut.tag_count_q != 0 && dut.lane_kind_q == 3'd2);
    if (!dut.iter_flight_q) begin
      single_instruction &= !(g_iter_done_q | working | finishing | output_due |
          dut.iter_owned_q | dut.iter_front_q);
    end else begin
      single_instruction &= pending_q >= 1 && pending_q <= 3 &&
          (pending_q != 3 || beat_complete) && !(first & second) &&
          !(working & finishing) && !(finishing & answers) &&
          !(g_iter_done_q & dut.lane_returns) && !(working & answers & ~retiring) &&
          (working | finishing | (answers & ~retiring)) == (first | second);
      if (dut.state != 0)
        single_instruction &= dut.iter_owned_q == (held | second) &&
            dut.iter_front_q == (|held ? held : second);
      if (dut.stream_launch)
        single_instruction &= !(start & (held | second)) && !(start & working) &&
            dut.head_context_q == dut.context_q && dut.head_dw_q == dut.dw;
      single_instruction &= dut.context_flags_valid == beat_complete &&
          (!beat_complete || dut.context_flags == beat_flags);
      for (int l = 0; l < 2; l++) begin
        if (g_iter_done_q[l]) begin
          single_instruction &= dut.iter_res_q[l] == g_iter_res_q[l] &&
              dut.iter_flags_q[l] == g_iter_flags_q[l];
        end
      end
    end
    if (!instruction_q) single_instruction &= dut.u_contexts.valid_q == 0 && !flags_valid;
    if (dut.u_contexts.valid_q == 0) begin
      single_instruction &= dut.state == 0 && dut.tag_count_q == 0 &&
          !dut.stream_we_q && !dut.broadcast_pending_q &&
          !dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
          dut.u_contexts.head_q == dut.u_contexts.tail_q;
    end else begin
      single_instruction &= instruction_q && !sent_q &&
          dut.u_contexts.head_q == dut.context_q && dut.u_contexts.tail_q != dut.context_q &&
          dut.u_contexts.finished_q[dut.context_q] == (dut.state == 0);
    end
    if (dut.u_contexts.valid_q != 0 && dut.stream_q) begin
      single_instruction &= !dut.broadcast_pending_q &&
          (dut.cmp_q ?
               (dut.u_contexts.pending_q[dut.context_q] == 6'(dut.cmp_reserved_q) &&
                !dut.stream_we_q && dut.f6 == 6'h18 &&
                (!dut.cmp_prod_done_q || (dut.cmp_reserved_q && dut.state == 0)) &&
                (dut.state != 0 || dut.cmp_prod_done_q) &&
                (dut.tag_count_q == 0 || dut.cmp_reserved_q) &&
                ((!(dut.state inside {5'd1, 5'd2, 5'd3}) &&
                  !(dut.state == 5'd4 && dut.idx_done_q)) ||
                 (!dut.cmp_reserved_q && dut.tag_count_q == 0))) :
               (dut.u_contexts.pending_q[dut.context_q] ==
                6'(dut.tag_count_q) + 6'(dut.stream_we_q) &&
                !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
                (dut.f6 != 6'h18 || (dut.state == 0 && dut.tag_count_q == 0 &&
                                     dut.stream_we_q)))) &&
          flags_q == dut.u_contexts.flags_q[dut.context_q];
    end
    if (dut.u_contexts.valid_q != 0 && !dut.stream_q) begin
      single_instruction &= dut.u_contexts.pending_q[dut.context_q] ==
          (dut.broadcast_q ? 6'(dut.broadcast_pending_q) : 6'(dut.state == 13 && dut.write_q)) &&
          dut.tag_count_q == 0 && !dut.stream_we_q &&
          !dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
          (dut.broadcast_q || !dut.broadcast_pending_q) &&
          (dut.broadcast_q ?
               flags_q == 0 && dut.acc_flags_q == 0 &&
               dut.u_contexts.flags_q[dut.context_q] == 0 :
               flags_q == (dut.u_contexts.flags_q[dut.context_q] | dut.acc_flags_q |
                           (dut.state == 12 ? dut.flags_q : 5'd0)));
    end
    if (instruction_q && dut.u_contexts.valid_q == 0) begin
      single_instruction &= sent_q ? !flags_valid :
          (flags_valid == (flags_q != 0) && flags == flags_q);
    end
    single_instruction &= fifo_current &&
        (dut.tag_count_q == 0 ||
         (dut.head_idx_q == dut.tags_q[dut.tag_head_q][6:0] &&
          dut.head_byte_q == 7'(dut.tags_q[dut.tag_head_q] << dut.tag_dw_q[dut.tag_head_q]) &&
          dut.head_waddr_q == dut.tag_vd_q[dut.tag_head_q] +
              5'((dut.tags_q[dut.tag_head_q] << dut.tag_dw_q[dut.tag_head_q]) >> 4) &&
          dut.head_active_q == dut.tag_active_q[dut.tag_head_q] &&
          dut.head_context_q == dut.tag_context_q[dut.tag_head_q] &&
          dut.head_dw_q == dut.tag_dw_q[dut.tag_head_q])) &&
        (!dut.stream_we_q || dut.stream_context_q == dut.context_q) &&
        (!dut.broadcast_pending_q || dut.broadcast_context_q == dut.context_q);
    if (!dut.stream_q) single_instruction &= pending_q == {6'd0, dut.state == 11};
    single_instruction &= ordered_pending_q ==
        {1'b0, !dut.stream_q && dut.ordered_sum_q && dut.state == 11};
    // The adder's registered operand choices follow the continuation state.
    single_instruction &= dut.feedback_q == dut.ordered_feedback &&
        dut.feedback_active_q == (dut.ordered_feedback && dut.active_q);
    // Only an ordered sum's returns set the accumulator reference, and after
    // the first return element 0 is past its seed load at EXTRACT. A completed
    // sum retains that accumulator in IDLE while its owner and flags drain.
    single_instruction &= !acc_seen_q ||
        (dut.ordered_sum_q && dut.reduce_op && !dut.stream_q &&
         (dut.idx_q != 0 || dut.state inside {5'd0, 5'd12, 5'd13, 5'd14}));
    // The beat FIFO's pointers bracket exactly its count.
    single_instruction &= dut.tag_count_q <= 32 &&
        5'(dut.tag_tail_q - dut.tag_head_q) == dut.tag_count_q[4:0];
    if (dut.u_contexts.valid_q != 0) begin
      // Elements between the read and the advance (states 5-15) are below vl,
      // and the registered end-of-instruction verdict follows idx_q and limit_q.
      single_instruction &= dut.limit_q <= 127 && dut.idx_q <= 128 &&
          (dut.idx_q < dut.limit_q || dut.state < 5 || dut.state > 15) &&
          dut.idx_done_q == (dut.idx_q >= dut.limit_q);
      // A live instruction writes v16, its kind follows its encoding, and
      // after PRE (state 1) so does its registered decode. Broadcasts stay in
      // IDLE, PRE, PRE2, SNAP and BCAST_FORMAT (17); streams in IDLE through
      // OPERANDS (9) and STREAM (15); serial work in IDLE through ADVANCE (14).
      single_instruction &= dut.vd == 16 && dut.stream_q == stream_encoding &&
          dut.broadcast_q == (dut.f6 == 6'h17 && dut.insn_q[25]) &&
          (!dut.first_snapshot_q ||
           (dut.stream_q && (dut.state == 0 || dut.state > 3 || dut.idx_q < dut.limit_q)));
      if (dut.broadcast_q) begin
        single_instruction &= dut.state inside {5'd0, 5'd1, 5'd2, 5'd3, 5'd17};
        if (dut.state == 17) begin
          single_instruction &= dut.broadcast_live_q ==
              (dut.broadcast_byte_q < dut.broadcast_limit_q) &&
              dut.broadcast_last_q == (dut.broadcast_next >= dut.broadcast_limit_q);
        end
      end else if (dut.stream_q) begin
        single_instruction &= dut.state <= 9 || dut.state == 15;
      end else begin
        single_instruction &= dut.state <= 14;
      end
      if (dut.state == 1) begin
        single_instruction &= !dut.mask_skip_q;
      end else begin
        single_instruction &= dut.scalar_form == dut.scalar_form_d &&
            dut.reduce_op == dut.reduce_op_d && dut.conversion == dut.conversion_d &&
            dut.mask_dest == dut.mask_dest_d && dut.scalar_move == dut.scalar_move_d &&
            dut.merge_op == dut.merge_op_d && dut.slide_op == dut.slide_op_d &&
            dut.aw == dut.aw_d && dut.bw == dut.bw_d && dut.dw == dut.dw_d &&
            dut.lane_kind_q == dut.lane_kind &&
            (dut.lane_kind_q != 3'd2 || dut.tag_count_q <= 6'd3) &&
            dut.group_width == (dut.aw_d > dut.dw_d ? dut.aw_d : dut.dw_d) &&
            (dut.state == 0 || dut.mask_skip_q == dut.mask_skip_d) &&
            dut.ordered_sum_q == (dut.reduce_op_d && dut.dw_d >= 1 &&
                                  (dut.f6 == 1 || dut.f6 == 3 || dut.f6 == 6'h31 ||
                                   dut.f6 == 6'h33));
        if (dut.mask_skip_q && (dut.state inside {5'd4, 5'd5, 5'd6, 5'd7, 5'd8, 5'd15})) begin
          for (int g = 0; g < 8; g++) begin
            if (dut.group_active_q[g])
              single_instruction &= dut.beat_to_elem(3'(g), '0) < dut.limit_q;
          end
          if (!dut.idx_done_q && (dut.state inside {5'd4, 5'd5, 5'd6, 5'd7}))
            single_instruction &= dut.group_active_q[dut.cur_grp_q];
          if (dut.state == 5'd6) begin
            for (int b = 0; b < 4; b++) begin
              if (dut.read_grp_beats_q[b])
                single_instruction &= dut.beat_to_elem(dut.cur_grp_q, 2'(b)) < dut.limit_q;
            end
          end
          if (dut.state inside {5'd7, 5'd8, 5'd15}) begin
            for (int b = 0; b < 4; b++) begin
              if (dut.cur_grp_beats_q[b])
                single_instruction &= dut.beat_to_elem(dut.cur_grp_q, 2'(b)) < dut.limit_q;
            end
          end
          if (dut.state == 15) begin
            single_instruction &= dut.skip_next_final_q ||
                (16'(dut.skip_next_idx_q) < dut.limit_q &&
                 (!dut.skip_next_group_end_q || dut.group_active_q[dut.skip_next_grp_q]));
          end
        end
      end
    end
  end

  // Ownership conjuncts. The FIFO relations (0-4), the single-instruction
  // supplement (17) and the selected beat's tag-head cache and write
  // register (18-19) support the output properties: owned returns (5),
  // drained idle (6), one flag notification with the exact accumulated flags
  // (7-9), the selected beat's exact write (10-13), and a sum with one
  // addition in flight whose accumulator register and operand hold the
  // previous active element's rounded result (14-16).
  logic [19:0] ownership;
  always_comb begin
    ownership[0] = !dut.stream_q || (pending_q == {1'b0, dut.tag_count_q} &&
                                     dut.stream_result == beat_complete);
    ownership[1] = !tracked_q || (dut.stream_q && !dut.cmp_q && instruction_q);
    ownership[2] = !tracked_q || ahead_q < pending_q;
    ownership[3] = !tracked_q || ahead_q == {2'b0, 5'(selected_slot_q - dut.tag_head_q)};
    ownership[4] = !tracked_q || (dut.tags_q[selected_slot_q] == index_q &&
                                  dut.tag_active_q[selected_slot_q] == active_lanes_q);
    ownership[5] = !returned || (instruction_q && pending_q != 0);
    ownership[6] = !idle || (pending_q == 0 && !we);
    ownership[7] = !flags_valid || (pending_q == 0 && !we && !sent_q);
    ownership[8] = !flags_valid || (flags == flags_q && flags != 0);
    ownership[9] = !(idle && instruction_q) || sent_q == (flags_q != 0);
    ownership[10] = !expect_write_q || we;
    ownership[11] = !expect_write_q || waddr == expected_addr_q;
    ownership[12] = !expect_write_q || wdata == expected_data_q;
    ownership[13] = !expect_write_q || wbe == expected_be_q;
    ownership[14] = ordered_pending_q <= 1;
    ownership[15] = !acc_seen_q || dut.acc_q == acc_ref_q;
    ownership[16] = !(dut.ordered_launch && (ordered_active_return || acc_seen_q)) ||
        dut.u_ordered_sum.i_acc == (ordered_active_return ? dut.ordered_result : acc_ref_q);
    ownership[17] = single_instruction;
    // The selected beat at the head of the tag FIFO, then in the write register.
    ownership[18] = !(tracked_q && ahead_q == 0) ||
        (!dut.cmp_q && dut.tag_count_q != 0 &&
         dut.head_byte_q == selected_byte[6:0] && dut.head_dw_q == dut.dw &&
         dut.head_active_q == active_lanes_q &&
         dut.head_waddr_q == dut.vd + 5'(selected_byte >> 4));
    ownership[19] = !expect_write_q ||
        (dut.stream_we_q && dut.stream_waddr_q == expected_addr_q &&
         dut.stream_wdata_q == expected_data_q && dut.stream_wbe_q == expected_be_q);
  end

  // Expected packed write of a returning beat: each lane's element in its
  // slot, enabled only for the lanes that launched.
  always_comb begin
    beat_flags = '0;
    beat_data  = '0;
    beat_be    = '0;
    for (int l = 0; l < 2; l++) begin
      logic [63:0] lane_res;
      logic [ 4:0] lane_fl;
      lane_res = g_iter_done_q[l] ? g_iter_res_q[l] : dut.lane_results[l];
      lane_fl  = g_iter_done_q[l] ? g_iter_flags_q[l] : dut.lane_exceptions[l];
      if (head_mask[l] && answers[l]) beat_flags |= lane_fl;
      case (dut.dw)
        0: begin
          beat_data |= 128'(lane_res[7:0]) << (8 * l);
          if (active_lanes_q[l]) beat_be |= 16'h1 << l;
        end
        1: begin
          beat_data |= 128'(lane_res[15:0]) << (16 * l);
          if (active_lanes_q[l]) beat_be |= 16'h3 << (2 * l);
        end
        2: begin
          beat_data |= 128'(lane_res[31:0]) << (32 * l);
          if (active_lanes_q[l]) beat_be |= 16'hf << (4 * l);
        end
        default: begin
          beat_data |= 128'(lane_res) << (64 * l);
          if (active_lanes_q[l]) beat_be |= 16'hff << (8 * l);
        end
      endcase
    end
  end

  always @(posedge clk) begin
    if (rst) begin
      pending_q <= 0;
      ordered_pending_q <= 0;
      g_iter_done_q <= 2'b00;
      flags_q <= 0;
      instruction_q <= 0;
      sent_q <= 0;
      tracked_q <= 0;
      expect_write_q <= 0;
      acc_seen_q <= 0;
      ordered_launch_q <= 0;
    end else begin
      if (dut.stream_q && dut.lane_kind_q == 2) begin
        g_iter_done_q <= answers & ~retiring;
        for (int l = 0; l < 2; l++) begin
          if (dut.lane_returns[l]) begin
            g_iter_res_q[l]   <= dut.lane_results[l];
            g_iter_flags_q[l] <= dut.lane_exceptions[l];
          end
        end
      end
      case ({
        launch, returned
      })
        2'b10:   pending_q <= pending_q + 1'b1;
        2'b01:   pending_q <= pending_q - 1'b1;
        default: ;
      endcase
      ordered_launch_q <= dut.ordered_launch;
      case ({
        dut.ordered_launch, dut.ordered_valid
      })
        2'b10:   ordered_pending_q <= ordered_pending_q + 1'b1;
        2'b01:   ordered_pending_q <= ordered_pending_q - 1'b1;
        default: ;
      endcase
      if (valid) begin
        instruction_q <= 1;
        flags_q <= 0;
        sent_q <= 0;
        acc_seen_q <= 0;
      end else if (idle) instruction_q <= 0;
      if (dut.stream_q && returned) flags_q <= flags_q | beat_flags;
      if (!dut.stream_q && returned && dut.active_q) flags_q <= flags_q | dut.lane_flags;
      if (ordered_active_return) begin
        acc_seen_q <= 1;
        acc_ref_q  <= dut.ordered_result;
      end
      if (flags_valid) sent_q <= 1;
      if (pick) begin
        tracked_q <= 1;
        index_q <= dut.beat_idx;
        active_lanes_q <= dut.stream_active_q;
        selected_slot_q <= dut.tag_tail_q;
        ahead_q <= pending_q - 7'(returned);
      end else if (tracked_q && returned) begin
        if (ahead_q == 0) tracked_q <= 0;
        else ahead_q <= ahead_q - 1'b1;
      end
      expect_write_q <= selected_return;
      if (selected_return) begin
        expected_addr_q <= 16 + 5'(selected_byte >> 4);
        expected_data_q <= beat_data << (8 * int'(selected_byte[3:0]));
        expected_be_q   <= beat_be << selected_byte[3:0];
      end
      // Each property is one conjunct of the ownership check below, so the
      // proof can use every conjunct as an inductive supplement to the others.
      p_stream_ownership : assert (&ownership);
    end
  end

`ifdef VEC_FP_REAL
`ifdef F16_DUE
  // Direct FP16 arithmetic passes through the entry flop, FMA and output flop.
  localparam int F16Latency = riscv_pkg::FpPipeDepth + 2;
  logic [1:0] due[F16Latency];
  logic wrapped;
  always @(posedge clk) begin
    if (rst) begin
      for (int k = 0; k < F16Latency; k++) due[k] <= 0;
      wrapped <= 0;
    end else begin
      if (valid) begin
        assume (family == 0 && input_width == 1 && !masked && restart == 0);
        assume (length == 63 || length == 64);
        assume (wr_mask == 32'h00ff0000 && rw_mask == 32'hffffff00);
      end
      due[0] <= dut.stream_launch ? dut.stream_active_q : 2'b00;
      for (int k = 1; k < F16Latency; k++) due[k] <= due[k-1];
      p_lane_due : assert (dut.lane_returns == due[F16Latency-1]);
      p_lane_accept : assert (!(|(dut.lane_launch & ~dut.lane_readies)));
      p_f16_bound : assert (pending_q <= F16Latency);
      if (dut.stream_launch && dut.tag_tail_q == 31) wrapped <= 1;
      c_wrap : cover (dut.stream_launch && dut.tag_tail_q == 31 && pending_q != 0);
      c_pop_push : cover (dut.stream_launch && (|due[F16Latency-1]) && pending_q != 0);
      c_pair : cover (wrapped && dut.tag_head_q == 31 && due[F16Latency-1] == 2'b11);
      c_one : cover (wrapped && dut.tag_head_q == 31 && due[F16Latency-1] == 2'b01);
      c_drain : cover (wrapped && idle && instruction_q && we == 0);
    end
  end
`else
  always @(posedge clk)
    if (!rst) begin
      if (valid) assume (family == 5 && input_width == 2 && !masked && length == 3);
      c_chain : cover (dut.ordered_launch && ordered_active_return);
      c_final : cover (acc_seen_q && we && dut.ordered_sum_q);
    end
`endif
`else
  if (FULL_RING_COVER) begin : g_ring_cover
    // One witness suffices: an unmasked FP16 multiply over eight registers
    // whose lanes stay ready, report zero latency and hold every result.
    always_comb begin
      if (past_valid) begin
        assume (!reset && family == 0 && input_width == 1 && length == 64 && !masked &&
                restart == 0);
        assume (dut.lane_readies == '1 && dut.lane_ready_q == '1 && dut.lane_latency == 0);
        assume (dut.lane_returns == 0 && !dut.ordered_valid);
      end
    end
    always @(posedge clk) begin
      if (!rst) begin
        c_full_ring : cover (pending_q == 32 && dut.tag_tail_q == 0);
      end
    end
  end else begin : g_covers
    always @(posedge clk) begin
      if (!rst) begin
        c_multiple : cover (pending_q >= 4);
        c_tagged_write : cover (expect_write_q);
        c_paired_write : cover (expect_write_q && active_lanes_q == 2'b11);
        c_flags : cover (flags_valid);
        c_zero_flags : cover (idle && instruction_q && !sent_q);
        c_reuse : cover (valid && instruction_q);
        c_narrow_write : cover (we && dut.f6 == 6'h12 && dut.vs1 == 20);
        c_merge_write : cover (we && dut.f6 == 6'h17 && !dut.insn_q[25]);
        c_slide_up_write : cover (we && dut.f6 == 6'h0e);
        c_slide_down_write : cover (we && dut.f6 == 6'h0f);
        c_ordered_feedback : cover (dut.ordered_continue && dut.active_q);
        c_split_reuse :
        cover (dut.iter_flight_q && (|g_iter_done_q) &&
            dut.stream_launch && beat_complete && beat_flags != 0);
        c_two_tags :
        cover (dut.iter_flight_q && pending_q == 2 && beat_complete &&
            (|g_iter_done_q) && beat_flags != 0);
        c_disjoint : cover (dut.iter_flight_q && (|working) && (|start) && !(working & start));
        c_overtake : cover (dut.iter_flight_q && !beat_complete && (|(second & g_iter_done_q)));
        c_saved_flags :
        cover (dut.iter_flight_q && beat_complete && !dut.lane_returns && beat_flags != 0);
        c_three : cover (dut.iter_flight_q && pending_q == 3 && dut.stream_launch);
        c_mask_wait :
        cover (dut.iter_flight_q && dut.issue_q && dut.lane_ready &&
            (|dut.stream_active_q) && !(&dut.lane_ready_q) && !dut.stream_launch);
      end
      if (past_valid) begin
        c_reset_live : cover (rst && pending_q >= 4);
        c_reset_iter : cover (rst && dut.iter_flight_q && pending_q == 2);
      end
    end
  end
`endif
endmodule
