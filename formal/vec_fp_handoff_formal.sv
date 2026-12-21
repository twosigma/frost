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
  wire [15:0] vl = n == 0 ? 48 : n == 1 && !short_q ? 40 : 2;
  wire [31:0] sources = 32'hf01;
  wire [255:0] v0 = {8{32'ha51a5d5f}};
  wire [3:0][255:0] data = {v0, 768'd0};
  vec_fp_exec #(
      .VLEN(256),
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
      if (t < 200) t <= t + 1;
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
    logic [19:0][1:0] due;
    logic [19:0] slot;
    logic [6:0] debt[2];
    logic [4:0] reports[2];
    logic [1:0] issued;
    logic [1:0] finished;
    logic [4:0] element_flags;
    logic report_due;
    logic [4:0] report;
    logic report_slot;
    wire [4:0] exceptions = (due[17][0] ? dut.lane_exceptions[0] : 0) |
        (due[17][1] ? dut.lane_exceptions[1] : 0);
    wire [7:0] second = vec_pkg::FpRolling ? 29 : 54;
    wire [7:0] last = vec_pkg::FpRolling ? 48 : 73;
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
        due  <= {due[18:0], dut.lane_launch};
        slot <= {slot[18:0], issued[0]};
        if (valid) begin
          issued <= n;
          assert (alloc_id == n[0]);
        end
        assert ((valid && n == 0) == (t == 0));
        assert ((valid && n == 1) == (t == second));
        if (short_q) assert ((valid && n == 2) == (t == last));
        assert (dut.lane_returns == due[17]);
        assert (we == (|due[19]));
        if (we) assert (write_id == slot[19] && waddr[3] == slot[19]);
        element_flags <= exceptions;
        assert (notify == (|due[18]));
        if (notify) assert (note_id == slot[18] && note == element_flags);
        report_due <= complete;
        if (complete) begin
          assert (head == finished[0]);
          finished <= finished + 1;
          report <= reports[head] | (notify && slot[18] == head ? element_flags : 0);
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
                - 7'((|due[19]) && slot[19] == k);
            if ((|due[18]) && slot[18] == k) reports[k] <= reports[k] | element_flags;
          end
        end
        if (t >= 150) assert (idle && n == 3 && finished == 3 && !we && !flags_valid);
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
