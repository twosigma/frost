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
module vec_fdivsqrt_multi_equiv_formal #(
    parameter int FMT = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_sqrt,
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
  wire [6:0] depth = i_fmt == 1 ? 22 : i_fmt == 2 ? 35 : 64;
  wire due = pending && remaining == 0;
  vec_fdivsqrt_multi dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_fmt,
      .i_sqrt,
      .i_rm,
      .i_a,
      .i_b,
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
      operation <= i_sqrt;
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
      if (pending && !due) begin
        assert (remaining <= 63 && owner == dut.fmt_q);
        assert (prediction[owner] == (remaining == 1));
        cover (remaining == 1 && i_rst);
        cover (dut.state == 5 && i_rst);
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
    vec_fdivsqrt #(
        .EXP (E),
        .FRAC(P - 1)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(i_valid && i_fmt == 2'(f)),
        .i_sqrt,
        .i_rm,
        .i_a(i_a[W-1:0]),
        .i_b(i_b[W-1:0]),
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
          assert (dut.state <= 10);
          assert (dut.op_sqrt == gold.op_sqrt && dut.rm == gold.rm);
          if (dut.state >= 2) begin
            assert (dut.spec_q == gold.spec_q && dut.sign_q == gold.sign_q);
            if (dut.spec_q)
              assert (dut.spec_val_q == 64'(gold.spec_val_q) &&
                                  dut.spec_flags_q == gold.spec_flags_q);
            assert (dut.sig_a == (53'(gold.sig_a) << (53 - P)));
            assert (dut.sig_b == (53'(gold.sig_b) << (53 - P)));
            assert (dut.exp_a == gold.exp_a && dut.exp_b == gold.exp_b);
          end
          if (dut.state >= 5) begin
            assert (dut.cnt == 6'(gold.cnt) && dut.q == 54'(gold.q));
            assert (dut.exp_r == gold.exp_r);
            if (operation) begin
              assert (dut.rad == (108'(gold.rad) << (106 - 2 * P)));
              assert (dut.rem == 57'(gold.rem));
              if (dut.state == 5) assert (dut.rem[56:55] == 0);
            end else begin
              assert (dut.rem == (57'(gold.rem) << (53 - P)));
              assert (dut.divisor == (53'(gold.divisor) << (53 - P)));
              if (dut.state == 5) assert (!dut.rem[56]);
            end
          end
          if (dut.state >= 7) begin
            assert (dut.win == 55'(gold.win) && dut.xsticky == gold.xsticky);
            assert (dut.rsh == 6'(gold.rsh) && dut.carry_full == gold.carry_full);
          end
          if (dut.state >= 8) assert (dut.tiny == gold.tiny);
          if (dut.state >= 9) assert (dut.up == gold.up && dut.inexact == gold.inexact);
          if (dut.state == 10) assert (dut.sig_r == 54'(gold.sig_r));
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
          cover (operation && !gold.spec_q && gold.exp_a[0] && !gold.inexact);
          cover (operation && !gold.spec_q && !gold.exp_a[0] && gold.rem != 0);
          cover (!operation && !gold.spec_q && gold.sig_a < gold.sig_b);
          cover (!operation && !gold.spec_q && gold.sig_a == gold.sig_b);
          cover (!gold.spec_q && gold.rsh == P + 2);
          cover (!gold.spec_q && gold.rsh == 1 && gold.sig_r[P-1]);
        end
    end
  end
endmodule
