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

module bf16_mac_equiv #(
    parameter bit INDUCTION = 0
) (
    input logic clk,
    rst,
    request,
    wide,
    vf,
    input logic [15:0] a,
    input logic [63:0] b,
    input logic [31:0] c,
    input logic [2:0] rm
);
  import bf16_spec::*;
  logic past_valid = 0;
  logic [8:0] direct;
  logic [17:0] legacy;
  logic [15:0] rhs;
  logic valid, ready, predicted, done, ref_valid, ref_done;
  logic [4:0] latency, flags;
  logic [63:0] result, ref_result;
  riscv_pkg::fp_flags_t ref_flags;
  logic copy_valid;
  logic [63:0] copy_result;
  riscv_pkg::fp_flags_t copy_flags;
  answer_t expected[9], delayed;
  logic [31:0] x, y, z;
  logic [2:0] mode;

  assign rhs   = !vf || (&b[63:16]) ? b[15:0] : 16'h7fc0;
  // A direct result cannot precede an older wide result. At distance
  // nine present a real request and check the lane blocks the collision.
  assign valid = request && (wide || !(|legacy[7:0]));
  vec_fp_lane #(
      .EXECUTOR_ONLY(1'b1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_kind(0),
      .i_op(0),
      .i_aw(wide ? 1 : 2),
      .i_bw(wide ? 1 : 2),
      .i_dw(2),
      .i_rm(rm),
      .i_signed(0),
      .i_neg_prod(0),
      .i_neg_add(0),
      .i_a(wide ? 64'h3c00 : {32'd0, a, 16'd0}),
      .i_b(wide ? 64'h4000 : {32'd0, rhs, 16'd0}),
      .i_c(wide ? 64'h3f800000 : {32'd0, c}),
      .o_ready(ready),
      .o_ready_next(predicted),
      .o_valid(done),
      .o_latency(latency),
      .o_result(result),
      .o_flags(flags)
  );
  fp_fma_pipe #(
      .BOXED_SOURCES(1)
  ) reference (
      .i_clk(clk),
      .i_rst_n(!rst),
      .i_valid(direct[0]),
      .i_op(riscv_pkg::FMADD_S),
      .i_rm(mode),
      .i_src1({32'hffffffff, x}),
      .i_src2({32'hffffffff, y}),
      .i_src3({32'hffffffff, z}),
      .o_valid(copy_valid),
      .o_result(copy_result),
      .o_flags(copy_flags)
  );
  // With INDUCTION the reference is the lane's own pipeline instead of a second
  // one. Assertions below check that every direct operation enters it with its
  // operands unchanged. bf16_mac_pipe proves that the answer depends on nothing
  // else, and bf16_mac_arith compares the answer with bf16_spec::mac.
  assign ref_valid  = INDUCTION ? dut.u_fd_fma.u_pipe.o_valid && !legacy[16] : copy_valid;
  assign ref_result = INDUCTION ? dut.u_fd_fma.u_pipe.o_result : copy_result;
  assign ref_flags  = INDUCTION ? dut.u_fd_fma.u_pipe.o_flags : copy_flags;

  always_comb begin
    if (!past_valid) assume (rst);
    assume (rm <= 4);
    assert (latency == (wide ? 18 : 9));
    assert (exponent(a[14:7]) + exponent(rhs[14:7]) + 252 inside {[0 : 508]});
  end
  always_ff @(posedge clk) begin
    past_valid <= 1;
    direct <= rst ? 0 : {direct[7:0], valid && ready && !wide};
    legacy <= rst ? 0 : {legacy[16:0], valid && ready && wide};
    x <= {a, 16'd0};
    y <= {rhs, 16'd0};
    z <= c;
    mode <= rm;
    ref_done <= !rst && ref_valid;
    delayed <= {ref_result[31:0], ref_flags};
    expected[0] <= mac(a, rhs, c, rm);
    for (int i = 1; i < 9; i++) expected[i] <= expected[i-1];
    if (past_valid) begin
      assert (ready == (wide || !legacy[8]));
      assert (predicted == (wide || !legacy[7]));
      assert (ref_valid == direct[7] && ref_done == direct[8]);
      assert (!(direct[8] && legacy[17]));
      assert (done == (direct[8] || legacy[17]));
      if (direct[8]) begin
        assert ({result, flags} == {32'b0, delayed});
        if (!INDUCTION) assert (delayed == expected[8]);
      end
      if (legacy[17]) assert ({result, flags} == {64'h40400000, 5'd0});
      cover (valid && !wide && !ready && predicted);
      cover (legacy[17] && direct[7]);
      cover (direct[8] && legacy[7]);
      cover (&direct);
      cover (rst && direct[5] && legacy[16]);
      cover (done && result == 64'h80000000 && flags == 0);
      cover (done && result == 64'h3f7fffff && flags == 1);
      cover (done && result == 64'h00800000 && flags == 3);
      cover (done && result == 64'h00800000 && flags == 1);
      cover (done && result == 64'h73800000 && flags == 0);
      cover (done && flags == 5);
      cover (done && flags == 16);
    end
  end

  // The induction window is shorter than a widening transaction. Relate
  // the lane's outstanding work to the scoreboard even before it returns.
  // Check these assertions in the base case as well as the induction step.
  if (INDUCTION) begin : g_induction
    logic [15:0] booked, wide_slot;
    logic selectors_match;
    always_comb begin
      // The selector counts down while transaction ages count up.
      // Entry is age zero. A direct return is nine cycles earlier.
      selectors_match = 1;
      for (int k = 0; k < 16; k++) begin
        wide_slot[k] = legacy[16-k];
        booked[k] = wide_slot[k];
        if (k < 7) booked[k] |= direct[7-k];
        if (booked[k])
          selectors_match &= dut.select_q[k] == {3'd0, wide_slot[k] ? 2'd1 : 2'd2, 2'd2};
      end
      if (past_valid) begin
        assert (dut.entry_valid_q == (legacy[0] || direct[0]));
        assert (!(legacy[0] && direct[0]) && !(|(direct & legacy[17:9])));
        if (dut.entry_valid_q)
          assert (dut.entry_kind_q == 0 && dut.entry_dw_q == 2 &&
              dut.entry_aw_q == (legacy[0] ? 1 : 2) && dut.entry_bw_q == dut.entry_aw_q);
        // This interface offers no FP16 operation to share the pipeline.
        assert (dut.wide_valid_q == legacy[9:1] && dut.half_valid_q == 0);
        assert (dut.select_valid_q == booked && selectors_match);
        // A widening conversion can already be in flight at the start
        // of induction. Check the exact operands where the paths join.
        if (legacy[9])
          assert (dut.fma_start && dut.fma_dw == 2 && dut.fma_op == 0 &&
              !dut.fma_neg_prod && !dut.fma_neg_add && !dut.wide_a_nv_q &&
              !dut.wide_b_nv_q && dut.wide_nv_q == 0 &&
              dut.fma_a == 64'h3f800000 && dut.fma_b == 64'h40000000 && dut.fma_c == 64'h3f800000);
        // The iterative divider FSM is idle and the four-stage estimate valid
        // pipeline is empty, with neither unit returning a result. Divider
        // ready bits do not show idleness on their own: the divider stays ready
        // for formats it is not running, including an unused format code.
        assert (dut.u_div.state == 0 && dut.u_estimate.valid_q == 0 &&
                !dut.div_v && !dut.estimate_v);
        // The lane's pipeline gets the operands of a direct operation unchanged.
        if (direct[0])
          assert (dut.u_fd_fma.u_pipe.i_valid && dut.u_fd_fma.u_pipe.i_rm == mode &&
                  dut.u_fd_fma.u_pipe.i_op == riscv_pkg::FMADD_S &&
                  dut.u_fd_fma.u_pipe.i_src1 == {32'hffffffff, x} &&
                  dut.u_fd_fma.u_pipe.i_src2 == {32'hffffffff, y} &&
                  dut.u_fd_fma.u_pipe.i_src3 == {32'hffffffff, z});
      end
    end
  end
endmodule
