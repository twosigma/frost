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

// Only one iterative request may be outstanding. Admission uses the
// reference bank alone. Probe every width on busy, last and idle edges.
module vec_fp_estimate_multi_equiv_formal #(
    parameter int FMT = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_rsqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b
);
  logic seen = 0, killed = 0, restarted = 0;
  logic [3:0] ready, prediction, rv, idle, next_idle;
  logic [63:0] result;
  logic [ 4:0] flags;
  logic valid, operation, pending;
  logic [1:0] fmt, owner;
  logic [6:0] remaining;
  wire [6:0] depth = i_fmt == 1 ? 14 : i_fmt == 2 ? 27 : 56;
  wire due = pending && remaining == 0;
  vec_fp_estimate_multi dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_fmt,
      .i_rsqrt,
      .i_rm,
      .i_a,
      .o_valid(valid),
      .o_fmt(fmt),
      .o_result(result),
      .o_flags(flags),
      .o_ready(ready),
      .o_ready_next(prediction)
  );
  assign rv[0] = 0;
  assign idle[0] = 0;
  assign next_idle[0] = 0;
  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    if (i_rst) begin
      if (seen && pending && !due) killed <= 1;
      pending   <= 0;
      remaining <= 0;
    end else if (i_valid) begin
      assume (&idle[3:1] && i_fmt != 0 && (FMT == 0 || i_fmt == FMT));
      remaining <= depth - 1'b1;
      pending <= 1;
      owner <= i_fmt;
      operation <= i_rsqrt;
      restarted <= due && (FMT != 0 || owner != i_fmt);
    end else if (pending) begin
      if (due) pending <= 0;
      else remaining <= remaining - 1'b1;
    end
    if (seen) begin
      assert (ready == idle && prediction == next_idle);
      assert (rv == (due ? 4'b0001 << owner : 4'b0));
      assert (valid == due && (!valid || fmt == owner));
      assert ((&idle[3:1]) == (!pending || due));
      assert ((dut.state == 0) == (!pending || due));
      if (pending) assert (owner != 0 && (FMT == 0 || owner == FMT));
      if (pending && !due) begin
        assert (remaining <= 63 && owner == dut.fmt_q);
        assert (prediction[owner] == (remaining == 1));
        cover (remaining == 1 && i_rst);
        cover (dut.state == 1 && i_rst);
      end
      cover (valid && restarted);
      cover (killed && valid);
      cover (!pending && !i_valid && !valid);
    end
  end

  for (genvar f = 1; f <= 3; f++) begin : g_native
    localparam int W = 8 << f;
    localparam int E = f == 1 ? 5 : f == 2 ? 8 : 11;
    localparam int P = W - E;
    logic [W-1:0] data;
    logic [  4:0] fl;
    vec_fp_estimate #(
        .EXP (E),
        .FRAC(P - 1)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(i_valid && i_fmt == 2'(f)),
        .i_rsqrt,
        .i_rm,
        .i_a(i_a[W-1:0]),
        .o_ready(idle[f]),
        .o_ready_next(next_idle[f]),
        .o_valid(rv[f]),
        .o_result(data),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[f]) assert (result == 64'(data) && flags == fl);
        if (!idle[f]) begin
          assert (pending && owner == 2'(f) && dut.state == gold.state);
          assert (dut.state <= 4);
          // Tie the independent latency counter to every reachable phase.
          // Normalization takes P-1 steps, followed by lookup, pack and output.
          if (dut.state == 1) begin
            assert (dut.count_q <= P - 2);
            assert (remaining == P + 2 - dut.count_q);
          end else begin
            assert (dut.count_q == P - 1);
            assert (remaining == 5 - dut.state);
          end
          assert (dut.count_q == 6'(gold.count_q));
          assert (int'(dut.exp_q) >= 1 - int'(dut.count_q) && int'(dut.exp_q) < (1 << E));
          assert ({dut.sign_q, dut.rm_q, dut.nan_q, dut.snan_q, dut.inf_q, dut.zero_q} ==
                  {gold.sign_q, gold.rm_q, gold.nan_q, gold.snan_q, gold.inf_q, gold.zero_q});
          if (dut.state == 4) assert (result == 64'(data) && flags == fl);
          assert (dut.sig_q == (53'(gold.sig_q) << (53 - P)));
          assert (dut.exp_q == gold.exp_q && dut.sqrt_q == gold.sqrt_q);
          if (dut.state >= 3)
            assert (dut.estimate_q == gold.estimate_q && dut.out_exp_q == gold.out_exp_q);
        end
      end
    if (FMT == 0 || FMT == f) begin : g_goals
      always @(posedge i_clk)
        if (seen && rv[f] && valid) begin
          cover (operation);
          cover (!operation);
          cover (fl[4]);
          cover (fl[3]);
          cover (fl[2]);
          cover (operation && gold.exp_q[0] && fl == 0);
          cover (operation && !gold.exp_q[0] && fl == 0);
          cover (!operation && gold.sign_q && gold.out_exp_q <= 0 && fl == 0);
        end
    end
  end
endmodule
