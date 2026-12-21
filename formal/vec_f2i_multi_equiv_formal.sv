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

// One-hot due tags are independent of both implementations. High bits of
// each raw input and all controls can change even while returns are pending.
module vec_f2i_multi_equiv_formal (
    input logic i_clk,
    i_rst,
    i_valid,
    i_signed,
    input logic [1:0] i_fmt,
    i_iw,
    input logic [3:0] i_op,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b
);
  localparam int D = 6;
  localparam int N = 8;
  logic seen = 0, killed = 0, previous;
  logic [N-1:0] request, rv, last;
  logic [N-1:0] due[D];
  logic [D-1:0] signs;
  logic [2:0] modes[D];
  logic [3:0] ops[D];
  logic [63:0] raw[D];
  logic [63:0] result, last_result;
  logic [4:0] flags, last_flags;
  logic [1:0] fmt, iw;
  logic valid;
  vec_f2i_multi dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_fmt,
      .i_a,
      .i_signed,
      .i_iw,
      .i_rm,
      .o_iw(iw),
      .o_valid(valid),
      .o_fmt(fmt),
      .o_result(result),
      .o_flags(flags)
  );
  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
    if (i_valid) assume ($onehot(request));
    due[0] <= i_rst ? '0 : request;
    signs <= {signs[D-2:0], i_signed};
    modes[0] <= i_rm;
    ops[0] <= i_op;
    raw[0] <= i_a;
    for (int k = 1; k < D; k++) begin
      due[k]   <= i_rst ? '0 : due[k-1];
      modes[k] <= modes[k-1];
      ops[k]   <= ops[k-1];
      raw[k]   <= raw[k-1];
    end
    if (seen && i_rst && |due[0]) killed <= 1;
    previous <= !i_rst && valid;
    last <= rv;
    last_flags <= flags;
    last_result <= result;
    if (seen) begin
      assert (rv == due[D-1] && $onehot0(rv));
      assert (valid == (|rv));
      cover (killed && valid);
      cover (!i_rst && !valid && previous);
      cover (previous && valid && last != rv && result != last_result && flags != last_flags);
    end
  end

  if (1) begin : g_16_8
    logic [7:0] r;
    logic [4:0] fl;
    assign request[0] = i_valid && i_fmt == 1 && i_iw == 0;
    vec_f2i #(
        .EXP (5),
        .FRAC(10),
        .IW  (8)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[0]),
        .i_signed,
        .i_rm,
        .i_a(i_a[15:0]),
        .o_valid(rv[0]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[0]) begin
          assert (fmt == 1 && iw == 0);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][0]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 42));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][0] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 42));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][0] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[0] && valid && signs[D-1]);
        cover (rv[0] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_16_16
    logic [15:0] r;
    logic [ 4:0] fl;
    assign request[1] = i_valid && i_fmt == 1 && i_iw == 1;
    vec_f2i #(
        .EXP (5),
        .FRAC(10),
        .IW  (16)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[1]),
        .i_signed,
        .i_rm,
        .i_a(i_a[15:0]),
        .o_valid(rv[1]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[1]) begin
          assert (fmt == 1 && iw == 1);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][1]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 42));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][1] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 42));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][1] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[1] && valid && signs[D-1]);
        cover (rv[1] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_16_32
    logic [31:0] r;
    logic [ 4:0] fl;
    assign request[2] = i_valid && i_fmt == 1 && i_iw == 2;
    vec_f2i #(
        .EXP (5),
        .FRAC(10),
        .IW  (32)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[2]),
        .i_signed,
        .i_rm,
        .i_a(i_a[15:0]),
        .o_valid(rv[2]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[2]) begin
          assert (fmt == 1 && iw == 2);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][2]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 42));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][2] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 42));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][2] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[2] && valid && signs[D-1]);
        cover (rv[2] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_32_16
    logic [15:0] r;
    logic [ 4:0] fl;
    assign request[3] = i_valid && i_fmt == 2 && i_iw == 1;
    vec_f2i #(
        .EXP (8),
        .FRAC(23),
        .IW  (16)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[3]),
        .i_signed,
        .i_rm,
        .i_a(i_a[31:0]),
        .o_valid(rv[3]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[3]) begin
          assert (fmt == 2 && iw == 1);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][3]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 29));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][3] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 29));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][3] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[3] && valid && signs[D-1]);
        cover (rv[3] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_32_32
    logic [31:0] r;
    logic [ 4:0] fl;
    assign request[4] = i_valid && i_fmt == 2 && i_iw == 2;
    vec_f2i #(
        .EXP (8),
        .FRAC(23),
        .IW  (32)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[4]),
        .i_signed,
        .i_rm,
        .i_a(i_a[31:0]),
        .o_valid(rv[4]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[4]) begin
          assert (fmt == 2 && iw == 2);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][4]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 29));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][4] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 29));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][4] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[4] && valid && signs[D-1]);
        cover (rv[4] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_32_64
    logic [63:0] r;
    logic [ 4:0] fl;
    assign request[5] = i_valid && i_fmt == 2 && i_iw == 3;
    vec_f2i #(
        .EXP (8),
        .FRAC(23),
        .IW  (64)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[5]),
        .i_signed,
        .i_rm,
        .i_a(i_a[31:0]),
        .o_valid(rv[5]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[5]) begin
          assert (fmt == 2 && iw == 3);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][5]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 29));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][5] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 29));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][5] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[5] && valid && signs[D-1]);
        cover (rv[5] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_64_32
    logic [31:0] r;
    logic [ 4:0] fl;
    assign request[6] = i_valid && i_fmt == 3 && i_iw == 2;
    vec_f2i #(
        .EXP (11),
        .FRAC(52),
        .IW  (32)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[6]),
        .i_signed,
        .i_rm,
        .i_a(i_a[63:0]),
        .o_valid(rv[6]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[6]) begin
          assert (fmt == 3 && iw == 2);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][6]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 0));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][6] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 0));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][6] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));

        if (rv[6] && raw[D-1] == 64'h37f0000000000000) begin
          assert (flags == 1 && result == 64'(modes[D-1] == 3));
          cover (modes[D-1] == 0 && signs[D-1]);
          cover (modes[D-1] == 3 && signs[D-1]);
        end
        cover (rv[6] && valid && signs[D-1]);
        cover (rv[6] && valid && !signs[D-1]);
      end
  end

  if (1) begin : g_64_64
    logic [63:0] r;
    logic [ 4:0] fl;
    assign request[7] = i_valid && i_fmt == 3 && i_iw == 3;
    vec_f2i #(
        .EXP (11),
        .FRAC(52),
        .IW  (64)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid(request[7]),
        .i_signed,
        .i_rm,
        .i_a(i_a[63:0]),
        .o_valid(rv[7]),
        .o_result(r),
        .o_flags(fl)
    );
    always @(posedge i_clk)
      if (seen) begin
        if (rv[7]) begin
          assert (fmt == 3 && iw == 3);
          assert (result == 64'(r) && flags == fl);
        end
        if (due[1][7]) begin
          assert (dut.sig == (53'(gold.s1_sig) << 0));
          assert (dut.discard == (gold.s1_tiny || gold.s1_big || gold.s1_nan || gold.s1_inf));
        end
        if (due[2][7] && !dut.invalid_q[2]) begin
          assert (dut.fixed_q == (117'(gold.s2_fixed) << 0));
          assert (dut.sticky_q == gold.s2_xsticky);
        end
        if (due[4][7] && !dut.invalid_q[4]) assert (dut.rounded == 65'(gold.s4_mag));
        cover (rv[7] && valid && signs[D-1]);
        cover (rv[7] && valid && !signs[D-1]);
      end
  end
  always @(posedge i_clk)
    if (seen) begin
      for (int rm = 0; rm < 8; rm++) cover (valid && modes[D-1] == 3'(rm));
      cover (due[2][0] && due[1][7] && due[0][0]);
    end
endmodule
