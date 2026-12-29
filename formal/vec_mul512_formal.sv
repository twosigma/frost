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

// One instruction on a full source register, with two destination
// registers for widening. Independent partial products replace the
// multipliers after their signed operands have been checked. The intact
// lane proves the missing multiplication identities on arbitrary inputs.
module vec_mul512_formal #(
    parameter int W = 32,
    parameter int GROUP = 0
) (
    input logic clk,
    input logic [7:0][263:0] digq,
    input logic [7:0][127:0] digb,
    input logic [2:0] source_choice,
    input logic unmasked,
    input logic [511:0] unused_read,
    input logic [511:0] source_mask,
    input logic [1:0] source_rm,
    input logic [511:0] source_a,
    input logic [511:0] source_b,
    input logic [511:0] source_c0,
    input logic [511:0] source_c1
);
  localparam int S = $clog2(W / 8);
  localparam int Elems = 512 / W;
  localparam bit IsFrac = GROUP == 2;
  localparam bit IsWide = GROUP == 3 || GROUP == 4;
  localparam bit IsWMac = GROUP == 4;
  localparam bit IsDot = GROUP == 5;

  `include "vec_mul512_ops.svh"
  logic [4:0] cycle = '0;
  logic [2:0] choice;
  logic vm;
  logic [5:0] op;
  logic [2:0] form;
  assign {op, form} = mul_encoding(GROUP, choice);
  wire vx = form[2];
  wire swap_ac = op == 6'h29 || op == 6'h2b;
  wire sign_x = op == 6'h26 || op == 6'h27 || op == 6'h3a || op == 6'h3b ||
      op == 6'h3d || op == 6'h3e;
  wire sign_y = op == 6'h27 || op == 6'h3b || op == 6'h3d || op == 6'h3f;
  wire [31:0] word = {op, vm, 5'd8, 5'd24, form, 5'd16, 7'h57};

  // Flat per-lane cut wires for Yosys connect -nomap -set.
  (* keep *) wire [263:0] dq0 = digq[0], dq1 = digq[1], dq2 = digq[2], dq3 = digq[3];
  (* keep *) wire [263:0] dq4 = digq[4], dq5 = digq[5], dq6 = digq[6], dq7 = digq[7];
  (* keep *) wire [127:0] db0 = digb[0], db1 = digb[1], db2 = digb[2], db3 = digb[3];
  (* keep *) wire [127:0] db4 = digb[4], db5 = digb[5], db6 = digb[6], db7 = digb[7];

  logic [1:0] rm;
  logic [511:0] mask, a, b, c0, c1;
  wire [511:0] vmask = mask | {512{vm}};
  always @(posedge clk) begin
    if (cycle == 0) begin
      choice <= source_choice;
      vm <= unmasked;
      rm <= source_rm;
      mask <= source_mask;
      a <= source_a;
      b <= source_b;
      c0 <= source_c0;
      c1 <= source_c1;
    end
  end

  logic [3:0][4:0] addr;
  logic [3:0][511:0] pipe, rd;
  logic [511:0] data;
  logic [ 63:0] be;
  logic [  4:0] wa;
  logic we, idle, sat;
  wire rst = (cycle == 0);

  vec_int_exec #(
      .VLEN(512),
      .MUL_LANES(8)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(cycle == 1),
      .i_insn(word),
      .i_sew(2'(S)),
      .i_lmul(3'd0),
      .i_vl(16'(Elems)),
      .i_vstart(16'd0),
      .i_scalar(b[63:0]),
      .i_vxrm(rm),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_we(we),
      .o_wbe(be),
      .o_wdata(data),
      .o_waddr(wa),
      .o_sat(sat),
      .o_idle(idle)
  );

  // Before the first edge the operand registers have no initial values.
  // Check even that frame, so this lemma covers every input bit pattern.
  vec_mul_lane #(
      .FRAC_ROUND(1'b1)
  ) certificate (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(1'b1),
      .i_op(dut.mul_op),
      .i_sew(vec_pkg::sew_e'(S)),
      .i_x(a[63:0]),
      .i_y(b[63:0]),
      .i_z(c0[63:0]),
      .i_vxrm(rm),
      .o_scaled(),
      .o_overflow(),
      .o_valid(),
      .o_result(),
      .o_wide()
  );
  always @(posedge clk) begin
    for (int k = 0; k < 4; k++)
    assert (certificate.m_comb[k] == $signed(certificate.sa_ax[k]) * $signed(certificate.sa_ay[k]));
    for (int k = 0; k < 8; k++)
    assert (certificate.p8_comb[16*k+:16] == 16'($signed(
        certificate.sa_a8x[k]
    ) * $signed(
        certificate.sa_a8y[k]
    )));
  end

  function automatic logic signed [128:0] ext(input logic [127:0] v, input int w, input logic sg);
    ext = 129'(v) & ((129'd1 << w) - 1);
    if (sg && v[w-1]) ext = ext - (129'd1 << w);
  endfunction

  // Capture sampled products from all 8 lanes (2 beats for widening on lanes 0..3).
  logic [1023:0] products;

  // The first operand pair reaches the digit multipliers on cycle 6.
  // Widening reuses lanes 0..3 for the upper half one cycle later.
  for (genvar l = 0; l < 8; l++) begin : g_cap
    logic sa_v;
    vec_pkg::sew_e sa_s;
    logic signed [32:0] sax[4], say[4];
    logic signed [8:0] sa8x[8], sa8y[8];
    logic signed [65:0] quad[4];
    // Use the independent inputs directly in the reference, so a
    // missing or crossed cut cannot silently make both sides agree.
    // m_comb[4] has ascending unpacked indices. The flattened cut
    // has digit 0 in the high 66 bits and digit 3 in the low 66.
    for (genvar k = 0; k < 4; k++) begin : gen_digit
      assign quad[k] = digq[l][66*(3-k)+:66];
    end
    if (l == 0) begin : g_l0
      assign sa_v = dut.u_mul.sa_valid;
      assign sa_s = dut.u_mul.sa_sew;
      for (genvar k = 0; k < 4; k++) begin : g_q
        assign sax[k] = dut.u_mul.sa_ax[k];
        assign say[k] = dut.u_mul.sa_ay[k];
      end
      for (genvar k = 0; k < 8; k++) begin : g_b
        assign sa8x[k] = dut.u_mul.sa_a8x[k];
        assign sa8y[k] = dut.u_mul.sa_a8y[k];
      end
    end else begin : g_ln
      assign sa_v = dut.gen_mul[l].u_mul.sa_valid;
      assign sa_s = dut.gen_mul[l].u_mul.sa_sew;
      for (genvar k = 0; k < 4; k++) begin : g_q
        assign sax[k] = dut.gen_mul[l].u_mul.sa_ax[k];
        assign say[k] = dut.gen_mul[l].u_mul.sa_ay[k];
      end
      for (genvar k = 0; k < 8; k++) begin : g_b
        assign sa8x[k] = dut.gen_mul[l].u_mul.sa_a8x[k];
        assign sa8y[k] = dut.gen_mul[l].u_mul.sa_a8y[k];
      end
    end

    wire [63:0] aa = swap_ac ? c0[l*64 +: 64] :
        ((IsWide && (l < 4) && (cycle == 7)) ? a[256 + (l % 4)*64 +: 64] : a[l*64 +: 64]);
    wire [63:0] bb = vx ? {64/W{b[W-1:0]}} :
        ((IsWide && (l < 4) && (cycle == 7)) ? b[256 + (l % 4)*64 +: 64] : b[l*64 +: 64]);
    logic [127:0] beat_prod;
    always_comb begin
      beat_prod = '0;
      if (IsDot || W == 8) beat_prod = digb[l];
      else if (W == 64) begin
        // (x0 + 2^32*x1)*(y0 + 2^32*y1) modulo 2^128. Both
        // cross terms are signed. Truncating them to 96 bits loses
        // only multiples of 2^128 after the shift. No quadrant cut
        // is bounded, even for the signed fractional operation.
        logic [95:0] mid;
        mid = 96'($signed(quad[2])) + 96'($signed(quad[3]));
        beat_prod = {64'd0, quad[0][63:0]} + {mid, 32'd0} + {quad[1][63:0], 64'd0};
      end else for (int k = 0; k < 64 / W; k++) beat_prod[2*W*k+:2*W] = (2 * W)'(quad[k]);
    end

    always @(posedge clk) begin
      if (!rst) assert (sa_v == (IsWide ? l < 4 && (cycle == 6 || cycle == 7) : cycle == 6));
      if (!rst && sa_v) begin
        assert (sa_s == vec_pkg::sew_e'(S));
        if (IsWide) begin
          if (l < 4) begin
            if (cycle == 7) products[512+(l%4)*128+:128] <= beat_prod;
            else products[(l%4)*128+:128] <= beat_prod;
          end
        end else begin
          products[l*128+:128] <= beat_prod;
        end
        if (IsDot) begin
          for (int j = 0; j < 8; j++) begin
            assert ($signed(sa8x[j]) == ext(128'(aa) >> (8 * j), 8, op == 6'h2a || op == 6'h2c));
            assert ($signed(sa8y[j]) == ext(128'(bb) >> (8 * j), 8, op == 6'h2c || op == 6'h2e));
          end
        end else if (W == 64) begin
          assert (sax[0] == {1'b0, aa[31:0]} && sax[2] == sax[0]);
          assert (say[0] == {1'b0, bb[31:0]} && say[3] == say[0]);
          assert (sax[1] == {sign_x & aa[63], aa[63:32]} && sax[3] == sax[1]);
          assert (say[1] == {sign_y & bb[63], bb[63:32]} && say[2] == say[1]);
        end else begin
          for (int k = 0; k < 64 / W; k++) begin
            logic signed [128:0] x, y;
            x = ext(128'(aa) >> (k * W), W, sign_x);
            y = ext(128'(bb) >> (k * W), W, sign_y);
            if (W == 8) begin
              assert ($signed(sa8x[k]) == (op == 6'h3f ? y : x));
              assert ($signed(sa8y[k]) == (op == 6'h3f ? x : y));
            end else begin
              assert ($signed(sax[k]) == (op == 6'h3f ? y : x));
              assert ($signed(say[k]) == (op == 6'h3f ? x : y));
            end
          end
        end
      end
    end
  end

  // Architectural reference across all Elems (full 512b or 1024b for widening).
  wire [1023:0] old_dest = {c1, c0};
  logic [1023:0] expected;
  logic [127:0] enables;
  logic exp_sat;
  always_comb begin
    expected = '0;
    enables  = '0;
    exp_sat  = 1'b0;
    for (int e = 0; e < Elems; e++) begin
      if (IsWide) begin
        logic [2*W-1:0] wval;
        wval = products[2*W*e+:2*W];
        if (IsWMac) begin
          logic [2*W-1:0] oldv;
          oldv = old_dest[2*W*e+:2*W];
          wval = wval + oldv;
        end
        expected[2*W*e+:2*W] = wval;
        for (int b_i = 0; b_i < (2 * W) / 8; b_i++) enables[(2*W/8)*e+b_i] = vmask[e];
      end else if (IsDot) begin
        logic signed [32:0] p01, p23, dot4, sum;
        p01 = ext(128'(products[(64*e+0)+:16]), 16, op != 6'h28) +
            ext(128'(products[(64*e+16)+:16]), 16, op != 6'h28);
        p23 = ext(128'(products[(64*e+32)+:16]), 16, op != 6'h28) +
            ext(128'(products[(64*e+48)+:16]), 16, op != 6'h28);
        dot4 = p01 + p23;
        sum = {1'b0, c0[32*e+:32]} + dot4;
        expected[32*e+:32] = sum[31:0];
        for (int b_i = 0; b_i < 4; b_i++) enables[4*e+b_i] = vmask[e];
      end else if (IsFrac) begin
        logic signed [128:0] z, lo, hi;
        logic gb, bl;
        logic sat_e;
        z  = ext(128'(products[2*W*e+:2*W]), 2 * W, 1'b1);
        lo = -(129'sd1 <<< (W - 1));
        hi = (129'sd1 <<< (W - 1)) - 1;
        gb = z[W-2];
        bl = |z[W-3:0];
        z  = z >>> (W - 1);
        case (rm)
          2'd0: z += gb;
          2'd1: z += gb && (bl || z[0]);
          2'd3: z[0] |= gb || bl;
          default: ;
        endcase
        sat_e = 1'b0;
        if (z > hi) begin
          z = hi;
          sat_e = 1'b1;
        end
        if (z < lo) begin
          z = lo;
          sat_e = 1'b1;
        end
        expected[W*e+:W] = z[W-1:0];
        if (vmask[e] && sat_e) exp_sat = 1'b1;
        for (int b_i = 0; b_i < W / 8; b_i++) enables[(W/8)*e+b_i] = vmask[e];
      end else begin
        logic [W-1:0] lo_p, hi_p, acc_base, nres;
        lo_p = products[2*W*e+:W];
        hi_p = products[2*W*e+W+:W];
        acc_base = swap_ac ? a[W*e+:W] : c0[W*e+:W];
        if (op == 6'h25) nres = lo_p;
        else if (op == 6'h24 || op == 6'h26 || op == 6'h27) nres = hi_p;
        else if (op == 6'h2b || op == 6'h2f) nres = acc_base - lo_p;
        else nres = acc_base + lo_p;
        expected[W*e+:W] = nres;
        for (int b_i = 0; b_i < W / 8; b_i++) enables[(W/8)*e+b_i] = vmask[e];
      end
    end
  end

  // At the last checked frame both the return and the idle cycle
  // following it must already have occurred.
  logic done;
  always @(posedge clk) begin
    if (cycle < 5'd16) cycle <= cycle + 5'd1;
    for (int p = 0; p < 4; p++) begin
      case (addr[p])
        5'd8: pipe[p] <= a;
        5'd24: pipe[p] <= b;
        5'd0: pipe[p] <= mask;
        5'd16: pipe[p] <= c0;
        5'd17: pipe[p] <= c1;
        default: pipe[p] <= unused_read;
      endcase
      rd[p] <= pipe[p];
    end
    if (rst) begin
      done <= 1'b0;
    end else begin
      // Each destination has a unique cycle. Equality of the whole
      // enable vector includes empty masks and rules out extra writes.
      assert (we == (cycle == 12 || (IsWide && cycle == 13)));
      assert (sat == (cycle == 12 && exp_sat));
      if (cycle > 1) begin
        assert (idle == (cycle >= (IsWide ? 14 : 13)));
        if (idle) done <= 1'b1;
      end
    end
  end
  for (genvar r = 0; r < (IsWide ? 2 : 1); r++) begin : gen_write
    always @(posedge clk) begin
      if (cycle == 12 + r) begin
        assert (wa == 16 + r);
        assert (be == enables[64*r+:64]);
        for (int i = 0; i < 64; i++) begin
          if (be[i]) assert (data[8*i+:8] == expected[512*r+8*i+:8]);
        end
      end
    end
  end
  always_comb if (cycle == 15) assert (done);
endmodule
