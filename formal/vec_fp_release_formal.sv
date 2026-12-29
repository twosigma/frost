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

// With SUM_UNIT, vec_fp_contexts stops reserving the source registers of a
// finished instruction, so a younger one or a load may replace them. That is
// safe if the executor reads no register for an instruction after it has
// finished, and holds all of its registers until then. Instructions, register
// masks, read routing, port grants, data, lanes and timing are free.

// Arithmetic units with free results and timing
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

module vec_fp_release_formal #(
    parameter int unsigned VLEN = 128,
    parameter int unsigned LANES = (VLEN >= 256) ? 4 : 2,
    parameter bit VRF_REG_DATA = 1'b1,
    // The two options that change when the executor reads registers. Each
    // needs a supported row width.
    parameter bit ROLLING = 1'b0,
    parameter bit PAIR = 1'b0
) (
    input logic clk
);
  logic past_valid = 1'b0;
  always_ff @(posedge clk) past_valid <= 1'b1;

  (* anyseq *) logic reset, valid, prepare, overlap, next_a, next_b;
  (* anyseq *) logic [31:0] insn, rw_mask, wr_mask, a_rw, a_wr, b_rw, b_wr;
  (* anyseq *) logic [1:0] sew;
  (* anyseq *) logic [15:0] vl, vstart;
  (* anyseq *) logic [63:0] scalar;
  (* anyseq *) logic [2:0] frm;
  (* anyseq *) logic [3:0][VLEN-1:0] rdata;
  (* anyseq *) logic [3:0][4:0] selected_addr;
  (* anyseq *) logic selected_fp, pair, rd_grant, wr_grant;
  logic rst, ready;
  logic [31:0] held_rw, held_wr;
  assign rst = !past_valid || reset;

  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(LANES),
      .VRF_REG_DATA(VRF_REG_DATA),
      .PREDECODED_OVERLAP(1'b1),
      .REGISTERED_HAZARD(1'b1),
      .FP_ROLLING(ROLLING),
      .EXTERNAL_READ_MUX(1'b1),
      .DOT_PAIR(PAIR),
      .SUM_UNIT(1'b1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_prepare(prepare),
      .i_overlap(overlap),
      .i_insn(insn),
      .i_sew(sew),
      .i_vl(vl),
      .i_vstart(vstart),
      .i_scalar(scalar),
      .i_frm(frm),
      .i_rw_mask(rw_mask),
      .i_wr_mask(wr_mask),
      .i_next_a(next_a),
      .i_next_a_rw_mask(a_rw),
      .i_next_a_wr_mask(a_wr),
      .i_next_b(next_b),
      .i_next_b_rw_mask(b_rw),
      .i_next_b_wr_mask(b_wr),
      .o_pmu_fp(),
      .o_pmu_refill(),
      .o_pmu_conflict(),
      .o_ready(ready),
      .o_wr_mask(held_wr),
      .o_rw_mask(held_rw),
      .o_idle(),
      .o_flags_valid(),
      .o_flags(),
      .o_raddr(),
      .i_rdata(rdata),
      .i_selected_addr(selected_addr),
      .i_selected_fp(selected_fp),
      .i_pair(pair),
      .i_rd_grant(rd_grant),
      .i_wr_grant(wr_grant),
      .o_rd_req_next(),
      .o_rd_done(),
      .o_we(),
      .o_waddr(),
      .o_wdata(),
      .o_wbe()
  );

  // Check the elaborated executor in both induction and cover mode.
  initial assert (dut.LANES == LANES);

  logic [1:0] live, finished;
  logic running, reads, owner;
  assign live = dut.u_contexts.valid_q;
  assign finished = dut.u_contexts.finished_q;
  assign owner = dut.context_q;
  assign running = dut.state != 0;  // not IDLE
  // Registers enter the operand registers, or v0 the mask register.
  assign reads = (|dut.slice_load) || dut.snap_q;

  // The adder response is arbitrary. Check the data, flags and valid
  // that reach the sum unit from the mode captured by that unit. A
  // younger producer can have different width and order by this point.
  wire old_tree = dut.g_sum.u_sum.unordered_q && dut.g_sum.u_sum.o_double;
  wire [69:0] raw_answer = {dut.add_valid, dut.add_result, dut.add_flags};
  wire [69:0] sum_answer = {
    dut.g_sum.u_sum.i_add_valid, dut.g_sum.u_sum.i_add_result, dut.g_sum.u_sum.i_add_flags
  };
  always_ff @(posedge clk) begin
    if (past_valid && !rst) begin
      p_order : assert (dut.g_tree_delay.align_q == old_tree);
      p_direct : assert (old_tree || sum_answer == raw_answer);
      p_tree : assert (!old_tree || sum_answer == $past(raw_answer));
      c_tree :
      cover (old_tree && dut.g_sum.u_sum.busy_q && dut.g_sum.u_sum.o_add &&
             sum_answer[69] && !raw_answer[69] && sum_answer[68:0] != raw_answer[68:0]);
    end
  end

  // The issuer may request work only when the executor is ready.
  always_comb if (!rst) a_ready : assume (!valid || ready);

  always_ff @(posedge clk) begin
    if (past_valid && !rst) begin
      // The executor works for one unfinished owner. Every other is finished.
      p_running : assert (!running || (live[owner] && !finished[owner]));
      p_others0 : assert (!live[0] || finished[0] || (running && owner == 1'b0));
      p_others1 : assert (!live[1] || finished[1] || (running && owner == 1'b1));
      // While it runs, all its registers stay reserved, and it reads them only
      // while it runs. An idle executor reads only for the waiting request.
      p_reserved : assert (!running || (dut.u_contexts.rw_q[owner] & ~held_rw) == 0);
      p_reads : assert (!reads || running || dut.prepare_forward_q);
      // A new instruction enters only when each earlier one is finished or
      // finishes on this edge.
      p_accept0 :
      assert (!valid || !live[0] || finished[0] || (dut.producer_finish && owner == 1'b0));
      p_accept1 :
      assert (!valid || !live[1] || finished[1] || (dut.producer_finish && owner == 1'b1));
      // Writes stay reserved, and those of a finished owner in both masks.
      p_writes :
      assert (((live[0] ? dut.u_contexts.wr_q[0] : 32'd0) |
          (live[1] ? dut.u_contexts.wr_q[1] : 32'd0)) == held_wr);
      p_finished_writes0 :
      assert (!live[0] || !finished[0] || (dut.u_contexts.wr_q[0] & ~held_rw) == 0);
      p_finished_writes1 :
      assert (!live[1] || !finished[1] || (dut.u_contexts.wr_q[1] & ~held_rw) == 0);
      // A younger instruction reads its registers while a finished sum, whose
      // sources are released, is still adding.
      c_beside_sum :
      cover (dut.g_sum.u_sum.busy_q && live == 2'b11 && running && reads && finished[!owner] &&
             (dut.u_contexts.rw_q[!owner] & ~held_rw) != 0);
      c_accept_beside_sum :
      cover (dut.LANES == LANES && valid && dut.g_sum.u_sum.busy_q && !dut.g_sum.u_sum.o_done);
    end
  end
  if (ROLLING) begin : g_rolling
    // The same with a register that was requested ahead of its use.
    always_ff @(posedge clk) begin
      if (past_valid && !rst)
        c_read_ahead_beside_sum :
        cover (dut.roll_swap && dut.g_sum.u_sum.busy_q && finished[!owner]);
    end
  end
  if (PAIR) begin : g_pair
    // An instruction that shares its ports has released its sources, and its
    // last register waits for a write grant.
    always_ff @(posedge clk) begin
      if (past_valid && !rst)
        c_shared_ports_released :
        cover (dut.dot_pair_q && !running && live[owner] && dut.pair_q_valid && !wr_grant &&
               (dut.u_contexts.rw_q[owner] & ~held_rw) != 0);
    end
  end
endmodule
