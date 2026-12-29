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

// Two live instructions share a source. The third reuses the first
// destination. A short second producer can finish while the first drains.
// Check the credited write date and owner from launch, independent of the
// return ring. Arbitrary lane exception bits travel with the active lanes.
module vec_fp_handoff_formal #(
    parameter int unsigned VLEN = 256,
    parameter bit LOCAL_CHECK = 0
) (
    input logic clk,
    reset,
    short_second,
    choose_a
);
  logic past = 0;
  wire  rst = !past || (LOCAL_CHECK && reset);
  logic short_q, a_q;
  logic [7:0] t;
  logic [1:0] n;
  logic ready, we, idle, flags_valid;
  logic [4:0] waddr, flags;
  wire valid = !rst && ready && n != 3;
  wire [31:0] insn = {6'h3c, 1'b0, 5'd8, 5'd0, 3'd5, n[0] ? 5'd24 : 5'd16, 7'h57};
  wire [31:0] wr = n[0] ? 32'hff000000 : 32'h00ff0000;
  wire [31:0] next_wr = n[0] ? 32'h00ff0000 : 32'hff000000;
  localparam int unsigned N = VLEN / 32;
  wire [15:0] vl = n == 0 ? 16'(6 * N) : n == 1 && !short_q ? 16'(5 * N) : 16'd2;
  wire [31:0] sources = 32'hf01;
  wire [VLEN-1:0] v0 = {N{32'ha51a5d5f}};
  wire [3:0][VLEN-1:0] data = {v0, {3 * VLEN{1'b0}}};
  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(2),
      .VRF_REG_DATA(1),
      .PREDECODED_OVERLAP(1),
      .REGISTERED_HAZARD(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_overlap(1),
      .i_sew(1),
      .i_vl(vl),
      .i_vstart(0),
      .i_scalar(64'hffffffffffff4000),
      .i_frm(n[0] ? 3 : 0),
      .i_rw_mask(wr | sources),
      .i_wr_mask(wr),
      .i_next_a(valid && a_q),
      .i_next_a_rw_mask(next_wr | sources),
      .i_next_a_wr_mask(next_wr),
      .i_next_b(valid),
      .i_next_b_rw_mask(next_wr | sources),
      .i_next_b_wr_mask(next_wr),
      .i_rdata(data),
      .o_raddr(),
      .o_we(we),
      .o_wbe(),
      .o_waddr(waddr),
      .o_wdata(),
      .o_ready(ready),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_rw_mask(),
      .o_wr_mask()
  );
  wire alloc_id = dut.context_id;
  wire write_id = dut.u_contexts.i_write_id;
  wire notify = dut.context_flags_valid;
  wire note_id = dut.u_contexts.i_flags_id;
  wire [4:0] note = dut.context_flags;
  wire head = dut.u_contexts.head_q;
  wire complete = dut.u_contexts.complete;
  wire [4:0] previous_flags = dut.u_contexts.flags_q[head];
  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      t <= 0;
      n <= 0;
      a_q <= choose_a;
      short_q <= short_second;
    end else begin
      if (t < (VLEN == 512 ? 230 : 200)) t <= t + 1;
      if (valid) n <= n + 1;
    end
    if (past) begin
      p_done : assert (dut.context_done == $past(!rst && complete));
      if (dut.context_done) begin
        p_old_id : assert (dut.context_done_id == $past(head));
        p_old_flags :
        assert (flags == $past(previous_flags | (notify && note_id == head ? note : 0)));
        p_nonzero : assert (flags_valid == (|flags));
      end else assert (!flags_valid);
      if ($past(rst)) assert (!we && idle && !dut.context_busy);
    end
  end
  for (genvar k = 0; k < 2; k++) begin : g_reuse
    always @(posedge clk) begin
      if (past && $past(!rst && valid && alloc_id == k)) begin
        p_fresh :
        assert (dut.u_contexts.valid_q[k] && !dut.u_contexts.finished_q[k] &&
            !dut.u_contexts.pending_q[k] && !dut.u_contexts.flags_q[k]);
        p_masks :
        assert (dut.u_contexts.rw_q[k] == $past(
            wr | sources
        ) && dut.u_contexts.wr_q[k] == $past(
            wr
        ));
      end
    end
  end
  if (!LOCAL_CHECK) begin : g_train
    // A widening FMA uses two conversion and two lane stages. The
    // registered write follows the lane return by one clock.
    localparam int Latency = riscv_pkg::FpPipeDepth + 4;
    logic [Latency:0][1:0] due;
    logic [Latency:0] slot;
    logic [6:0] debt[2];
    logic [4:0] reports[2];
    logic [1:0] issued;
    logic [1:0] finished;
    logic report_due;
    logic [4:0] report;
    logic report_slot;
    wire [4:0] exceptions = (due[Latency-1][0] ? dut.lane_exceptions[0] : 0) |
        (due[Latency-1][1] ? dut.lane_exceptions[1] : 0);
    // Six rows, two lanes. With no read-ahead, five refills cost four
    // clocks each, but empty pairs consume no issue slot.
    localparam int unsigned ActivePairs = VLEN == 512 ? 45 : 23;
    wire [7:0] second = 8'(4 + (vec_pkg::FpRolling ? 3 * N : ActivePairs + 20));
    wire [7:0] last = second + 8'(Latency);
    always @(posedge clk) begin
      if (rst) begin
        due <= 0;
        slot <= 0;
        issued <= 0;
        finished <= 0;
        report_due <= 0;
        for (int k = 0; k < 2; k++) begin
          debt[k] <= 0;
          reports[k] <= 0;
        end
      end else begin
        due  <= {due[Latency-1:0], dut.lane_launch};
        slot <= {slot[Latency-1:0], issued[0]};
        if (valid) begin
          issued <= n;
          assert (alloc_id == n[0]);
        end
        assert ((valid && n == 0) == (t == 0));
        assert ((valid && n == 1) == (t == second));
        if (short_q) assert ((valid && n == 2) == (t == last));
        assert (dut.lane_returns == due[Latency-1]);
        assert (we == (|due[Latency]));
        if (we) assert (write_id == slot[Latency] && waddr[3] == slot[Latency]);
        assert (notify == (|due[Latency-1]));
        if (notify) assert (note_id == slot[Latency-1] && note == exceptions);
        report_due <= complete;
        if (complete) begin
          assert (head == finished[0]);
          finished <= finished + 1;
          report <= reports[head] | (notify && slot[Latency-1] == head ? exceptions : 0);
          report_slot <= head;
        end
        assert (dut.context_done == report_due);
        if (report_due) assert (dut.context_done_id == report_slot && flags == report);
        for (int k = 0; k < 2; k++) begin
          if (dut.u_contexts.valid_q[k]) begin
            assert (debt[k] == dut.u_contexts.pending_q[k]);
            assert (reports[k] == dut.u_contexts.flags_q[k]);
          end
          if (valid && n[0] == k) begin
            debt[k] <= 0;
            reports[k] <= 0;
          end else begin
            debt[k] <= debt[k] + 7'((|dut.lane_launch) && issued[0] == k)
                - 7'((|due[Latency]) && slot[Latency] == k);
            if ((|due[Latency-1]) && slot[Latency-1] == k) reports[k] <= reports[k] | exceptions;
          end
        end
        if (t >= (VLEN == 512 ? 206 : 150))
          assert (idle && n == 3 && finished == 3 && !we && !flags_valid);
        c_two : cover (dut.u_contexts.valid_q == 3 && !short_q);
        c_younger :
        cover (dut.u_contexts.valid_q == 3 && dut.u_contexts.finished_q[1] && head == 0);
        c_new : cover (valid && we && write_id == alloc_id && n == 2);
        c_old : cover (report_due && report != 0 && n == 3 && finished == 1);
        c_a : cover (a_q && finished == 3 && idle);
        c_b : cover (!a_q && finished == 3 && idle);
      end
    end
  end
endmodule
