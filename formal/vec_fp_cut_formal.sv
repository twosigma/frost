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

// Compare the phase outputs against the original predicates at the same
// edge. The arithmetic contracts in vec_fp_stream_formal supply arbitrary
// inputs here. No assumption about their progress is needed for this cut.
module vec_fp_cut_formal #(
    parameter int unsigned VLEN = 256,
    parameter int unsigned LANES = 4,
    parameter bit REPLAY = 0
) (
    input logic clk,
    reset,
    request,
    prepare,
    input logic [31:0] insn,
    rw,
    wr,
    input logic [1:0] sew,
    input logic [$clog2(VLEN)-1:0] length,
    start,
    input logic [2:0] frm,
    input logic [63:0] scalar,
    input logic [3:0][VLEN-1:0] data
);
  localparam int unsigned Slices = 3 * (VLEN / 32);
  logic past = 0;
  // Induction and cover use arbitrary instructions and arbitrary service.
  // Replay follows an unmasked FMA across eight registers with symbolic data.
  logic sent;
  wire  rst = !past || (!REPLAY && reset);
  always @(posedge clk) sent <= !rst;
  logic ready, idle, we;
  wire accept = (REPLAY ? !sent : request) && !rst && ready;
  logic [VLEN/8-1:0] wbe;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(LANES),
      .VRF_REG_DATA(1),
      .REGISTERED_HAZARD(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(accept),
      .i_prepare(REPLAY ? 0 : prepare),
      .i_insn(REPLAY ? {6'h2c, 1'b1, 5'd8, 5'd24, 3'd1, 5'd16, 7'h57} : insn),
      .i_sew(REPLAY ? 2'd2 : sew),
      .i_vl(REPLAY ? 16'(VLEN / 4) : 16'(length)),
      .i_vstart(REPLAY ? 0 : 16'(start)),
      .i_scalar(scalar),
      .i_frm(frm),
      .i_rw_mask(REPLAY ? 32'hffffff00 : rw),
      .i_wr_mask(REPLAY ? 32'h00ff0000 : wr),
      .i_rdata(data),
      .o_ready(ready),
      .o_we(we),
      .o_idle(idle),
      .o_waddr(waddr),
      .o_wbe(wbe),
      .o_wdata(wdata),
      .o_raddr(),
      .o_rw_mask(),
      .o_wr_mask(),
      .o_flags_valid(),
      .o_flags()
  );
  wire  grant = dut.broadcast_pending_q && !dut.stream_we_q;
  wire  enqueue = dut.state == 17 && dut.broadcast_live_q && (!dut.broadcast_pending_q || grant);
  wire  available = dut.state == 0 || (enqueue && dut.broadcast_last_q);
  wire  serial = dut.state == 13 && dut.write_q;
  // Reference FIFO for the two disjoint lane reservations. Advance
  // the front before appending a new beat on the same clock.
  logic slot;
  logic [1:0] oldest, newer;
  wire pop = !(oldest & ~dut.real_ready_next[1:0]);
  wire [1:0] survivor = pop ? newer : oldest;
  wire [1:0] push = dut.stream_launch && dut.lane_kind_q == 2 ? dut.stream_active_q[1:0] : 0;
  always @(posedge clk) begin
    if (rst) slot <= 1;
    else if (dut.stream_launch) slot <= dut.lane_kind_q == 2;
    else if (!dut.tag_count_q || (dut.tag_count_q == 1 && dut.stream_result)) slot <= 1;
    else
      slot <= dut.iter_flight_q && {dut.context_q, dut.dw} == {dut.head_context_q, dut.head_dw_q};
    if (rst || dut.state == 0) begin
      oldest <= 0;
      newer  <= 0;
    end else begin
      oldest <= |survivor ? survivor : push;
      newer  <= pop ? (|newer ? push : 0) : newer | push;
    end
  end
  wire launch = dut.state == 15 && !dut.redminmax_q && (|dut.stream_active_q) &&
      (&(dut.lane_ready_q | ~dut.stream_active_q)) && dut.tag_count_q < 32 && dut.order_ok_q &&
      (dut.lane_kind_q == 2 ? slot && !((oldest | newer) & dut.stream_active_q[1:0]) :
                             !dut.iter_flight_q);
  // Recompute the BF16 load from the saved owner, group and age.
  // A group spans one FP32 row. Install it two lane pairs before the boundary.
  logic bf_take;
  if (LANES == 2 && riscv_pkg::VectorBf16Rolling && riscv_pkg::VectorZvfbfmin) begin : g_bf
    localparam int unsigned Elements = VLEN / 32;
    localparam int unsigned Shift = $clog2(Elements);
    wire [15:0] next_base = 16'(((dut.beat_idx / Elements) + 1) * Elements);
    assign bf_take = dut.bf_roll_q && dut.stream_step &&
        dut.beat_idx % Elements == Elements - 4 &&
        next_base < dut.limit_q && !dut.drop_token && dut.g_bf_roll.age_q[2] &&
        dut.g_bf_roll.bf_owner_q == dut.context_q &&
        dut.g_bf_roll.bf_group_q == next_base[Shift+:3];
    always @(posedge clk) c_bf_capture : cover (past && !rst && bf_take);
  end else begin : g_no_bf
    assign bf_take = 1'b0;
  end
  wire capture = bf_take || (dut.state == 3 && dut.first_snapshot_q) ||
      dut.state == 7 || (dut.state == 0 && dut.prepare_forward_q);
  // The two-lane replay needs 32 (64 at VLEN 512) launches, seven
  // three-cycle row crossings and the FMA drain. Count actual writes
  // so that a missing issue cannot satisfy the final idle check.
  if (REPLAY && !vec_pkg::FpRolling) begin : g_original_replay
    localparam int unsigned BeatsPerRow = VLEN / (32 * LANES);
    localparam int unsigned Writes = 8 * BeatsPerRow;
    localparam int unsigned BytesPerBeat = 4 * LANES;
    localparam int unsigned Bytes = VLEN / 8;
    localparam logic [Bytes-1:0] FirstMask = Bytes'({BytesPerBeat{1'b1}});
    // The final frame is 71 or 103, including the reset frame.
    localparam int unsigned Deadline = VLEN / 8 + 38;
    logic [6:0] age, writes;
    always @(posedge clk) begin
      if (rst) begin
        age <= 0;
        writes <= 0;
      end else begin
        age <= age + 1;
        if (we) begin
          p_replay_beat :
          assert (writes < 7'(Writes) && waddr == 5'(16 + int'(writes) / BeatsPerRow) &&
                  wbe == (FirstMask << (BytesPerBeat * (int'(writes) % BeatsPerRow))));
          writes <= writes + 1;
        end
      end
    end
    // A clocked check observes the sample on the next solver frame.
    // Check the final state directly, including the last possible write.
    always_comb begin
      if (!rst && age == 7'(Deadline)) p_drain : assert (writes == 7'(Writes) && idle && !we);
    end
  end
  // Independent recurrence for the original registered reader. In the
  // disabled configuration no new predicate can move its boundary date.
  if (!vec_pkg::FpRolling) begin : g_original
    logic [4:0] reference_state;
    wire increment = dut.aw == dut.dw && dut.bw == dut.dw && !dut.forwardable_q[dut.context_q];
    always @(posedge clk) begin
      if (past) begin
        p_schedule : assert (reference_state == dut.state);
        p_increment : assert (dut.step_registers == increment);
      end
      if (rst) reference_state <= 0;
      else if (accept) reference_state <= dut.prefetch_ready ? 8 : 1;
      else
        case (reference_state)
          0: ;
          1:
          if (dut.insn_q[31:26] == 6'h10)
            reference_state <= dut.idx_q == 0 && dut.vl_q != 0 ? 12 : 4;
          else reference_state <= 2;
          2, 5, 6, 12: reference_state <= reference_state + 1;
          3:
          reference_state <= dut.broadcast_q ? 17 :
              (dut.stream_q && dut.first_snapshot_q && dut.operands_ready &&
               (!dut.mask_skip || dut.snap_b0_active)) ? 15 :
              (dut.first_snapshot_q && (!dut.mask_skip || dut.snap_group_active[0])) ? 8 : 4;
          4: reference_state <= dut.idx_done_q ? 0 : 5;
          7: reference_state <= (dut.stream_q && dut.operands_ready) ? 15 : 8;
          8: begin
            if (!dut.stream_q) reference_state <= 9;
            else if (dut.operands_ready) reference_state <= 15;
          end
          9: reference_state <= dut.stream_q ? 15 : 10;
          10: reference_state <= dut.merge_op || dut.slide_op ? 12 : 11;
          11:
          if (dut.lane_valid && !dut.ordered_continue)
            reference_state <= dut.reduction_more ? (dut.group_end ? 4 : 8) : 12;
          // Use the live decode, as for reductions. Fast admission can
          // bypass PRE and use an already prepared decode.
          13: reference_state <= dut.reduce_op || dut.scalar_move ? 0 : 14;
          14: reference_state <= 4;
          15:
          if (dut.redminmax_q ? (!(|dut.stream_active_q) || dut.mm_can_launch) :
              (!(|dut.stream_active_q) || launch)) begin
            if (dut.mask_skip ? dut.skip_next_final_q : (dut.following_idx >= dut.limit_q))
              reference_state <= 0;
            else if (dut.mask_skip ? dut.skip_next_group_end_q : dut.group_end)
              reference_state <= (increment &&
                  (!dut.mask_skip || (4'(dut.skip_next_grp_q) == (4'(dut.cur_grp_q) + 4'd1)))) ?
                  5 : 4;
            else if (!dut.operands_ready) reference_state <= 8;
          end
          17: if (!dut.broadcast_live_q || (enqueue && dut.broadcast_last_q)) reference_state <= 0;
          default: reference_state <= 0;
        endcase
    end
  end
  always @(posedge clk) begin
    past <= 1;
    if (past) begin
      p_due :
      assert (dut.due_q == {3{dut.roll_due}} && dut.slice_due_q == {Slices {dut.roll_due}} &&
              (!dut.roll_q || dut.slice_word_q == {Slices {dut.expected_word_q}}) &&
              dut.slice_load == {Slices {capture || dut.roll_swap}});
      // A two-lane group has at least two beats, even for FP64.
      // Four lanes can finish a group in one beat.
      if (LANES == 2 && vec_pkg::FpRolling)
        p_two_lane_pairs : assert (!(dut.roll_q || dut.roll_retry_q) || dut.last_pair_q != '0);
      p_idle_phase : assert (dut.idle_port_q == (dut.state == 0));
      p_broadcast_phase : assert (dut.bc_port_q == (dut.state == 17));
      p_serial_phase : assert (dut.serial_we_q == serial);
      p_pre : assert (dut.pre_q == (dut.state == 1) && dut.pre2_q == (dut.state == 2));
      p_snap : assert (dut.snap_q == (dut.state == 3));
      p_extract : assert (dut.extract_q == (dut.state == 8));
      p_issue : assert (dut.issue_q == (dut.state == 15));
      p_ready : assert (ready == (available && dut.context_ready));
      p_idle : assert (idle == (dut.state == 0 && !dut.context_busy && !dut.o_flags_valid));
      p_write : assert (we == (dut.stream_we_q || grant || serial));
      p_reserve :
      assert (dut.reserve_write == ((launch && (!dut.cmp_q || !dut.cmp_reserved_q)) || enqueue ||
          (dut.state == 12 && dut.write_q) || dut.mm_open));
      p_launch :
      assert (dut.iter_ready_q == slot && dut.stream_launch == launch &&
              dut.iter_front_q == oldest && dut.iter_owned_q == (oldest | newer) &&
              !(oldest & newer) && (!newer || (|oldest)));
      p_step :
      assert (dut.stream_step == (dut.state == 15 &&
          (dut.redminmax_q ? (!(|dut.stream_active_q) || dut.mm_can_launch) :
           (!(|dut.stream_active_q) || launch))));
      p_beat :
      assert (!we || {waddr,wbe,wdata} == (dut.stream_we_q ?
          {dut.stream_waddr_q,dut.stream_wbe_q,dut.stream_wdata_q} :
          {dut.serial_waddr_q,dut.serial_wbe_q,dut.serial_wdata_q}));
      p_id :
      assert (!we || dut.u_contexts.i_write_id == (dut.stream_we_q ?
          dut.stream_context_q : grant ? dut.broadcast_context_q : dut.context_q));
      if ($past(rst)) begin
        p_reset : assert (dut.state == 0 && !we && idle && !dut.roll_q && !dut.force_addr_q);
      end else begin
        p_accept : assert (!$past(accept) || dut.state == ($past(dut.prefetch_ready) ? 8 : 1));
        p_snapshot : assert (!$past(capture) || dut.regs_q == $past(data[2:0]));
        p_hold : assert ($past(capture || dut.roll_swap) || $stable(dut.regs_q));
      end
      if (!vec_pkg::FpRolling) begin
        p_original :
        assert (!(dut.roll_q || dut.request_next || dut.roll_swap ||
            dut.roll_cross || dut.force_addr_q || dut.addr_tag_q.valid));
      end
      c_accept : cover (!rst && accept && idle);
      c_reuse : cover (!rst && accept && we && dut.context_busy);
      c_serial : cover (!rst && serial);
      c_suppress : cover (!rst && dut.state == 13 && !dut.write_q);
      c_blocked : cover (!rst && dut.stream_we_q && dut.broadcast_pending_q);
      c_refill : cover (!rst && grant && enqueue);
      c_reset : cover (rst && dut.issue_q);
    end
  end
endmodule
