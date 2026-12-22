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

// First work after reset, interrupted work and immediate reuse. The second
// reduction crosses v16/v17 and skips element one.
module vec_fp_ordered_more_xprop_formal #(
    parameter bit COVER_MODE = 0
) (
    input logic clk,
    input logic interrupt
);
  logic [7:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk) if (cycle != 0) assume ($stable(interrupt));

  logic [1:0] accepted, retired;
  logic fresh, first_wait, wrote, replay;
  logic [3:0][4:0] addr;
  logic [3:0][127:0] rd, pipe;
  logic idle, ready, we, flags;
  // The reset-and-replay witness also exercises the initial and masked
  // feedback paths. BMC keeps both choices of the interrupt input.
  wire rst = cycle == 0 || ((COVER_MODE || interrupt) && cycle == 13);
  wire issue = !rst && idle && accepted < 2;
  wire second = accepted != 0;
  vec_fp_exec #(
      .VLEN(128),
      .VRF_REG_DATA(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(issue),
      .i_prepare(1'b0),
      .i_insn(second ? 32'h0d0c1457 : 32'h0f0c1457),
      .i_sew(2),
      .i_vstart(0),
      .i_vl(second ? 5 : 2),
      .i_scalar(0),
      .i_frm(0),
      .i_rw_mask(32'h01030101),
      .i_wr_mask(32'h100),
      .o_ready(ready),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_idle(idle),
      .o_flags_valid(flags),
      .o_we(we)
  );
  // Record every original event after reset, so the cover queries can
  // share the complete reset-and-replay history at the final frame.
  logic [5:0] reached = 0;
  always @(posedge clk) begin
    if (cycle != 127) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      pipe[p] <= addr[p] == 0 ? 128'h1d : {4{32'h3f800000}};
      rd[p]   <= pipe[p];
    end
    if (rst) begin
      replay <= cycle != 0;
      {accepted, retired, fresh, first_wait, wrote} <= 0;
    end else begin
      assert (!flags);
      if (issue) begin
        assert (ready);
        accepted <= accepted + 1;
        fresh <= 1;
        wrote <= 0;
      end
      first_wait <= fresh && dut.state == 10 && dut.ordered_launch;
      if (fresh && dut.ordered_launch) fresh <= 0;
      if (first_wait) begin
        assert (dut.state == 11 && !dut.ordered_valid);
        assert (!dut.feedback_q && !dut.feedback_active_q);
      end
      if (!first_wait && dut.state == 11) begin
        assert (dut.feedback_q == dut.ordered_feedback);
        assert (dut.feedback_active_q == (dut.ordered_feedback && dut.active_q));
      end
      if (we) begin
        assert (accepted > retired && !wrote && dut.o_waddr == 8 && dut.o_wbe == 15);
        assert (dut.o_wdata[31:0] == (accepted == 1 ? 32'h40400000 : 32'h40a00000));
        wrote   <= 1;
        retired <= retired + 1;
      end
      if (accepted == 0) assert (!we && !dut.ordered_launch && !dut.ordered_valid);
      if (cycle == 120) assert (retired == 2 && idle);
      if (first_wait && accepted == 1) reached[0] <= 1;
      if (dut.ordered_continue && dut.feedback_active_q) reached[1] <= 1;
      if (dut.ordered_continue && !dut.ordered_next_active_q) reached[2] <= 1;
      if (dut.ordered_valid && dut.reduction_more && dut.group_end) reached[3] <= 1;
      if (issue && second && retired == 1) reached[4] <= 1;
      if (retired == 2 && idle && replay) reached[5] <= 1;
    end
  end
  for (genvar event_id = 0; event_id < 6; event_id++)
  always @(posedge clk) cover (reached[event_id]);
endmodule
