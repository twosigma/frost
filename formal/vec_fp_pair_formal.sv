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

// One FP instruction that shares its register file ports, from issue to idle.
// A read request can be refused, but not twice in a row. Writes can be withheld
// for WriteStalls clocks in total. A row is valid two clocks after its own grant
// and only until this instruction overwrites it. Every other clock returns one
// fixed value that no row holds, so a wrong capture reaches a result.
// Each lane returns its operands after its real latency. An independent model
// supplies the word, address, enable, flag and completion of every write.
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
  `include "vec_fp_service_latency.svh"

  logic [MaxLatency-1:0] valid_q;
  logic [MaxLatency-1:0][31:0] value_q;
  (* anyseq *) logic [4:0] flags;
  wire conversion = i_kind >= 3'd3 && i_kind <= 3'd5;
  wire [31:0] b = conversion ? '0 : i_b[31:0];
  wire [31:0] c = conversion || i_op == 4'd1 ? '0 : i_c[31:0];
  assign o_latency = service_latency(i_kind, i_aw, i_bw, i_dw);
  assign o_pmu_normalize = 1'b0;
  assign o_ready = 1'b1;
  assign o_ready_next = 1'b1;
  assign o_valid = valid_q[0];
  assign o_result = {32'd0, value_q[0]};
  assign o_flags = flags;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= (valid_q >> 1) | (MaxLatency'(i_valid) << (o_latency - 5'd1));
    for (int k = 0; k < MaxLatency; k++) begin
      if (i_valid && 5'(k) == o_latency - 5'd1)
        value_q[k] <= i_a[31:0] ^ {b[26:0], b[31:27]} ^ {c[20:0], c[31:21]};
      else if (k < MaxLatency - 1) value_q[k] <= value_q[k+1];
    end
  end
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

// The sharing forms never start a reduction.
// verilog_lint: waive module-filename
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
  assign o_valid  = 1'b0;
  assign o_result = '0;
  assign o_flags  = '0;
endmodule

module vec_fp_pair_formal #(
    parameter int unsigned VLEN = 256,
    parameter bit TWO_ROWS = 0,
    parameter int unsigned LANES = 4,
    // 0: vfcvt.f.x.v, 1: vfmacc.vv, 2: vfwmul.vf
    parameter int SHAPE = 0,
    // Clocks for which writes may be withheld in total.
    parameter int WriteStalls = 8
) (
    input logic i_clk,
    input logic i_rd_ok,
    input logic i_wr_ok,
    input logic [2+TWO_ROWS:0] i_vd,
    input logic [2+TWO_ROWS:0] i_vs1,
    input logic [3+TWO_ROWS:0] i_vs2
);
  localparam int Rows = TWO_ROWS ? 2 : 4;
  localparam int Words = VLEN / 32;
  localparam int Bits = $clog2(Words);
  localparam int LaunchBits = $clog2(2 * Words) + 1;
  // Predict the lane returns from the instruction, independently of
  // the executor's decoded widths, tag queue and service model.
  localparam int Latency = SHAPE == 0 ? 10 : riscv_pkg::FpPipeDepth + (SHAPE == 1 ? 2 : 4);
  // Conversion uses the two general lanes even in a four-lane executor.
  // The other shapes can also use the extra multiply-add lanes.
  localparam int unsigned ActiveLanes = SHAPE == 0 ? 2 : LANES;
  localparam int unsigned LaunchesPerWord = Words / ActiveLanes;
  logic [Latency-1:0][LANES-1:0] due_q;
  localparam logic [15:0] Scalar = 16'h3c51, Poison = 16'hdead;
  logic [7:0] t = 8'd0;
  wire rst = t == 8'd0;
  wire valid = t == 8'd1;
  logic [4:0] vd, vs1, vs2;
  logic req_next, rd_done, we, idle, ready, flags_valid;
  logic [4:0] flags, waddr;
  logic [  VLEN-1:0] wdata;
  logic [VLEN/8-1:0] wbe;
  logic [31:0] out_rw, out_wr;
  logic [3:0][4:0] raddr;
  logic [3:0][VLEN-1:0] rf_q, data_q;
  wire [31:0] insn = SHAPE == 0 ? {6'h12, 1'b1, vs2, 5'd3, 3'd1, vd, 7'h57} :
      SHAPE == 1 ? {6'h2c, 1'b1, vs2, vs1, 3'd1, vd, 7'h57} :
      {6'h38, 1'b1, vs2, 5'd10, 3'd5, vd, 7'h57};
  localparam logic [31:0] Group = TWO_ROWS ? 32'h3 : 32'hf;
  wire [31:0] wr_mask = Group << vd;
  wire [31:0] rw_mask = wr_mask | ((SHAPE == 2 ? (Group >> (Rows/2)) : Group) << vs2) |
      (SHAPE == 1 ? Group << vs1 : 32'h0);

  function automatic logic [15:0] half(input logic [4:0] r, input logic [Bits:0] h);
    return {(5 - Bits)'(1), r, h, ~r};
  endfunction
  function automatic logic [VLEN-1:0] row(input logic [4:0] r);
    for (int h = 0; h < 2 * Words; h++) row[16*h+:16] = half(r, (Bits + 1)'(h));
  endfunction
  function automatic logic [31:0] word(input logic [4:0] r, input logic [Bits-1:0] w);
    return {half(r, {w, 1'b1}), half(r, {w, 1'b0})};
  endfunction
  function automatic logic [31:0] mix(input logic [31:0] a, input logic [31:0] b,
                                      input logic [31:0] c);
    return a ^ {b[26:0], b[31:27]} ^ {c[20:0], c[31:21]};
  endfunction

  // The engine registers each read grant and grants only a requested clock.
  // Port 0 can be busy in any clock.
  logic grant_q, deny_q, legit_q, legit_d1_q, shared_q;
  logic [7:0] stalls_q;
  wire wr_grant = i_wr_ok;
  logic [31:0] written_q;
  wire pop = we && wr_grant;
  wire [31:0] written = written_q | (pop ? 32'h1 << waddr : 32'h0);
  always_ff @(posedge i_clk) begin
    if (t != 8'hff) t <= t + 8'd1;
    if (rst) begin
      vd  <= 5'(i_vd) << $clog2(Rows);
      vs1 <= 5'(i_vs1) << $clog2(Rows);
      vs2 <= SHAPE == 2 ? 5'(i_vs2) << $clog2(Rows / 2) : 5'(i_vs2 >> 1) << $clog2(Rows);
    end
    grant_q <= !rst && req_next && i_rd_ok;
    deny_q <= !rst && req_next && !i_rd_ok;
    legit_q <= !rst && grant_q;
    legit_d1_q <= legit_q;
    shared_q <= !rst && (valid || (shared_q && !idle));
    written_q <= rst ? '0 : written;
    stalls_q <= rst ? '0 : stalls_q + 8'(we && !wr_grant);
    for (int p = 0; p < 4; p++) begin
      // Ports without an operand of this form never return a row.
      if (grant_q && !written[raddr[p]] && (p == 0 || (SHAPE == 1 && p < 3)))
        rf_q[p] <= row(raddr[p]);
      else rf_q[p] <= {2 * Words{Poison}};
    end
    data_q <= rf_q;
  end

  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(LANES),
      .VRF_REG_DATA(1),
      .PREDECODED_OVERLAP(1),
      .REGISTERED_HAZARD(1),
      .EXTERNAL_READ_MUX(1),
      .DOT_PAIR(1)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_overlap(1'b1),
      .i_sew(SHAPE == 2 ? 2'd1 : 2'd2),
      .i_vl(16'(Rows * Words)),
      .i_vstart(16'd0),
      .i_scalar({48'hffffffffffff, Scalar}),
      .i_frm(3'd0),
      .i_rw_mask(rw_mask),
      .i_wr_mask(wr_mask),
      .i_pair(valid),
      .i_rd_grant(grant_q),
      .i_wr_grant(wr_grant),
      .o_rd_req_next(req_next),
      .o_rd_done(rd_done),
      .i_selected_addr(grant_q ? raddr : {4{5'h1f}} ^ raddr),
      .i_selected_fp(grant_q),
      .i_rdata(data_q),
      .o_raddr(raddr),
      .o_we(we),
      .o_wbe(wbe),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_ready(ready),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_rw_mask(out_rw),
      .o_wr_mask(out_wr)
  );

  // Beats launched and returned, registers written, and collected flags.
  logic [2:0] grants_q, pops_q;
  logic [LaunchBits-1:0] launches_q;
  logic [4:0] want_flags_q;
  logic [7:0] denied_q;
  logic done_q, flagged_q;
  wire returned = dut.lane_returns[0];
  logic [4:0] beat_flags;
  always_comb begin
    beat_flags = '0;
    for (int lane = 0; lane < ActiveLanes; lane++) beat_flags |= dut.lane_exceptions[lane];
  end
  always_ff @(posedge i_clk) begin
    if (rst) begin
      grants_q <= '0;
      pops_q <= '0;
      launches_q <= '0;
      due_q <= '0;
      want_flags_q <= '0;
      denied_q <= '0;
      done_q <= 1'b0;
      flagged_q <= 1'b0;
    end else begin
      grants_q <= grants_q + 3'(grant_q);
      pops_q <= pops_q + 3'(pop);
      due_q <= {due_q[Latency-2:0], dut.lane_launch};
      launches_q <= launches_q + LaunchBits'(dut.stream_launch);
      if (returned) want_flags_q <= want_flags_q | beat_flags;
      denied_q <= denied_q + 8'(deny_q) + 8'(we && !wr_grant);
      done_q <= done_q || (shared_q && idle);
      flagged_q <= flagged_q || flags_valid;
    end
  end
  logic [VLEN-1:0] want;
  wire [4:0] k = {3'd0, pops_q[1:0]};
  always_comb begin
    for (int e = 0; e < Words; e++) begin
      case (SHAPE)
        0: want[32*e+:32] = word(vs2 + k, Bits'(e));
        1:
        want[32*e+:32] =
            mix(word(vs2 + k, Bits'(e)), word(vs1 + k, Bits'(e)), word(vd + k, Bits'(e)));
        default:
        want[32*e+:32] =
            mix({16'd0, half(vs2 + (k >> 1), {k[0], Bits'(e)})}, {16'd0, Scalar}, 32'd0);
      endcase
    end
  end
  wire capture = dut.state == 5'd7 || dut.state == 5'd3;
  wire [2:0] reserved = 3'(launches_q >> $clog2(LaunchesPerWord));
  always_ff @(posedge i_clk) begin
    // A narrow source may only overlap the upper half of the destination.
    if (!rst && SHAPE == 2)
      a_overlap : assume (vs2[4:$clog2(Rows)] != vd[4:$clog2(Rows)] || vs2[$clog2(Rows)-1]);
    // In the engine a waiting FP read requests a yield, keeping the
    // next integer sample slot clear.
    if (deny_q) a_spacing : assume (i_rd_ok);
    a_stalls : assume (stalls_q <= 8'(WriteStalls));
    if (!rst) begin
      if (valid) p_ready : assert (ready && idle);
      // Read side.
      if (capture) p_capture : assert (legit_d1_q);
      if ($past(!rst && capture)) begin
        p_stream_after_capture : assert (dut.state == 5'd15);
        p_snapshot_a :
        assert (dut.regs_q[0] == row(
            vs2 + (SHAPE == 2 ? 5'(grants_q - 3'd1) >> 1 : 5'(grants_q - 3'd1))
        ));
        if (SHAPE == 1)
          p_snapshot_bc :
          assert (dut.regs_q[1] == row(
              vs1 + 5'(grants_q - 3'd1)
          ) && dut.regs_q[2] == row(
              vd + 5'(grants_q - 3'd1)
          ));
      end
      if (shared_q)
        p_modes :
        assert (!dut.roll_q && !dut.bf_roll_q && !dut.fast_accept && dut.dot_pair_q &&
                          !dut.prefetch_candidate);
      p_grants : assert (grants_q <= 3'(Rows) && (!grant_q || grants_q < 3'(Rows)));
      if (shared_q) p_rd_done : assert (rd_done == (grants_q == 3'(Rows)));
      p_return : assert (dut.lane_returns == due_q[Latency-1]);
      // Write side.
      if (we) begin
        p_enable : assert (wbe == '1);
        p_address : assert (waddr == vd + 5'(pops_q));
        p_data : assert (wdata == want);
        p_complete_word : assert (pops_q < reserved);
      end
      p_strobes : assert (!dut.stream_we_q && !dut.serial_we_q && !dut.broadcast_pending_q);
      if (shared_q && !idle && !flags_valid && dut.context_busy)
        p_pending : assert (dut.u_contexts.pending_q[0] == 6'(reserved - pops_q));
      if (shared_q && pops_q != 3'(Rows)) p_busy : assert (!idle && dut.context_busy);
      if (shared_q && !idle && dut.context_busy) p_reserved : assert (out_wr == wr_mask);
      if (idle) p_empty : assert (!we);
      if (flags_valid) p_flags : assert (flags == want_flags_q && flags != 0 && pops_q == 3'(Rows));
      if (done_q) p_flags_sent : assert (flagged_q == (want_flags_q != 0));
      // Fixed latency plus the withheld clocks bounds the whole instruction.
      if (t > 8'(43 + Latency + (VLEN - 256) / 16) + denied_q) p_drain : assert (idle);
    end
    if (!rst) begin
      c_deferred : cover (we && !wr_grant);
      c_hold_pre : cover (dut.state == 5'd1 && deny_q);
      c_hold_word2 : cover (dut.state == 5'd5 && deny_q && grants_q == 3'(Rows / 2));
      c_no_hold : cover (grants_q == 3'(Rows) && denied_q == 0);
      c_four :
      cover (dut.g_dot_pair.u_pair_queue.done_q - dut.g_dot_pair.u_pair_queue.head_q == 3'(Rows));
      c_done_flags : cover (done_q && want_flags_q != 0 && denied_q > 8'd4);
      c_done_quiet : cover (done_q && want_flags_q == 0 && denied_q == 0);
      c_in_place : cover (done_q && vd[4:$clog2(Rows)] == vs2[4:$clog2(Rows)]);
    end
  end
  if (TWO_ROWS) begin : g_short_write_cover
    // Hold writes until the read phase finishes.
    // Cover the first pop draining while multiple completed registers are
    // queued in vec_fp_pair_queue under write backpressure.
    always_ff @(posedge i_clk) begin
      if (!rst)
        c_early_write :
        cover (pop && pops_q == 3'd0 && rd_done &&
               (dut.g_dot_pair.u_pair_queue.done_q - dut.g_dot_pair.u_pair_queue.head_q) >= 3'd2);
    end
  end else begin : g_early_write_cover
    always_ff @(posedge i_clk) begin
      if (!rst) c_early_write : cover (pop && !rd_done);
    end
  end
endmodule
