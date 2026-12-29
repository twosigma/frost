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

// No next-word lookahead on ordered reductions. Check the per-term seed,
// feedback of the active return, inactive preservation and the group gap.
// Fixed-service arithmetic supplies an arbitrary rounded result per term.
module vec_fp_roll_sum_formal #(
    parameter int unsigned VLEN = 256,
    parameter bit LOCAL_CHECK = 0,
    parameter bit LONG = 0
) (
    input logic clk,
    reset,
    mask_one,
    longer,
    input logic [31:0] seed
);
  logic past = 0;
  wire  rst = !past || (LOCAL_CHECK && reset);
  localparam int unsigned N = VLEN / 32;
  localparam int unsigned LongTerms = VLEN / 2;
  // The first half add launches at 10. Allow three clocks per term,
  // seven per register crossing and two after the final response.
  localparam int unsigned LongLast = 10 + 3 * LongTerms + 7 * 7 + 2;
  localparam int unsigned TimeBits = VLEN == 512 ? 13 : 12;
  logic [TimeBits-1:0] t;
  logic hole, sixteen;
  logic [31:0] seed_q;
  wire [15:0] length = 16'(LONG ? LongTerms : sixteen ? 2 * N : N + 1);
  wire [TimeBits-1:0] last = TimeBits'(LONG ? LongLast : 10 + 4 * length + 7 + 2);
  logic ready, idle, we;
  logic [VLEN/8-1:0] be;
  logic [4:0] dest;
  logic [VLEN-1:0] value;
  logic [3:0][4:0] rows;
  logic [3:0][VLEN-1:0] rf, fabric;
  wire valid = !rst && (t == 0 || (LONG && t == LongLast + 1));
  wire [31:0] insn = {6'd3, !hole, 5'd8, 5'd3, 3'd1, 5'd5, 7'h57};
  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      t <= 0;
      hole <= mask_one && !LONG;
      sixteen <= longer;
      seed_q <= seed;
    end else if (t < (VLEN == 512 ? 6000 : 3000)) t <= t + 1;
    for (int k = 0; k < N; k++) rf[0][32*k+:32] <= 32'(rows[0]) * N + k;
    rf[1]  <= VLEN'(seed_q);
    rf[2]  <= 0;
    rf[3]  <= ~(VLEN'(1) << 3);
    fabric <= rf;
  end
  vec_fp_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(1),
      .REGISTERED_HAZARD(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_sew(LONG ? 1 : 2),
      .i_vl(length),
      .i_vstart(0),
      .i_scalar(0),
      .i_frm(0),
      .i_rw_mask((LONG ? 32'hff28 : 32'h328) | 32'(hole)),
      .i_wr_mask(32'h20),
      .i_rdata(fabric),
      .o_raddr(rows),
      .o_we(we),
      .o_wbe(be),
      .o_waddr(dest),
      .o_wdata(value),
      .o_ready(ready),
      .o_idle(idle),
      .o_flags_valid(),
      .o_flags(),
      .o_rw_mask(),
      .o_wr_mask()
  );
  wire response = dut.state == 11 && dut.lane_valid;
  wire fire = dut.ordered_launch;
  always @(posedge clk) begin
    if (past) begin
      p_reset : assert (!$past(rst) || (idle && !we && !fire));
      if (dut.ordered_sum_q && dut.state == 11) begin
        p_feedback : assert (!dut.ordered_continue || dut.ordered_valid);
        p_active :
        assert (!dut.ordered_continue || !dut.active_q ||
            dut.u_ordered_sum.i_acc == dut.ordered_result);
      end
      if ($past(!rst && response && dut.reduce_op && dut.active_q))
        p_rounded : assert (dut.acc_q == $past(dut.lane_result));
      if ($past(!rst && response && dut.reduce_op && !dut.active_q))
        p_masked : assert ($stable(dut.acc_q));
      if ($past(!rst && response && dut.reduction_more && dut.group_end))
        p_boundary : assert (dut.state == 4);
      if ($past(!rst && response && dut.reduce_op && !dut.reduction_more))
        p_format : assert (dut.state == 12);
    end
  end
  // With S inputs there is exactly one pending term in WAIT_RESULT.
  // A continuation changes idx on the response edge, so ordered_more_q
  // is valid again only after at least one edge at the new index.
  if (LOCAL_CHECK) begin : g_service
    wire [13:0] due = dut.u_ordered_sum.due;
    always @(posedge clk) begin
      if (past) begin
        p_accept : assert (!valid || dut.state == 0);
        p_issue :
        assert (dut.state == 0 || dut.state == 1 ||
            (dut.ordered_sum_q && dut.reduce_op && dut.aw == 2 && dut.dw == 2 &&
             !dut.stream_q && !(dut.scalar_move || dut.merge_op || dut.slide_op)));
        p_decode : assert (dut.state != 1 || (dut.insn_q == insn && dut.sew_q == 2));
        p_wait : assert ((due != 0) == (dut.state == 11));
        p_term : assert ($onehot0(due) && !(|due[13:4]));
        if (dut.state == 11 && !due[3]) begin
          p_more : assert (dut.ordered_more_q == dut.ordered_more_d);
          p_acc : assert (dut.feedback_active_q == (dut.ordered_more_d && dut.active_q));
        end
      end
    end
  end
  if (!LOCAL_CHECK) begin : g_terms
    logic [$clog2(VLEN)-1:0] launched, returned;
    logic [31:0] acc;
    wire [31:0] feedback = response && (!hole || returned != 3) ? dut.lane_result[31:0] : acc;
    wire [TimeBits-1:0] launch_date = TimeBits'(LONG ?
        10 + launched * 3 + (launched / (2 * N)) * 7 :
        10 + launched * 4 + (launched / N) * 7);
    always @(posedge clk) begin
      if (rst) begin
        launched <= 0;
        returned <= 0;
      end else if (t <= last + 1) begin
        if (t == 0) acc <= seed_q;
        if (fire) launched <= launched + 1;
        if (response) begin
          returned <= returned + 1;
          acc <= feedback;
        end
        assert (!valid || ready);
        assert (!dut.roll_q && !dut.roll_swap && !dut.request_next);
        assert (returned <= launched && launched - returned <= 1);
        assert (fire == (launched < length && t == launch_date));
        if (fire && !LONG) begin
          assert (dut.u_ordered_sum.i_a[31:0] == 8 * N + launched);
          assert (dut.u_ordered_sum.i_acc[31:0] == feedback);
        end
        if (response) assert (dut.active_q == (!hole || returned != 3));
        assert (we == (t == last));
        if (we) begin
          assert (dest == 5 && be == (LONG ? 3 : 15));
          assert (returned == length && launched == length);
          if (!LONG) assert (value[31:0] == acc);
        end
        if (LONG) begin
          c_long : cover (t == LongLast + 1 && valid && ready && $past(we));
        end else begin
          c_vl9 : cover (t == 10 + (N + 1) * 4 + 9 && we && !hole);
          c_vl16 : cover (t == 10 + 8 * N + 9 && we && hole);
          c_boundary : cover (t == 11 + 4 * N && dut.state == 4 && returned == N);
        end
      end
    end
  end
endmodule
