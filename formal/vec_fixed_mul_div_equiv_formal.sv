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

// Drive real decoder, registered pre-write reads and byte retirement. All
// operands, mask bits and the old accumulator are independent.
module vec_fixed_mul_div_equiv_formal #(
    parameter int W = 32,
    parameter bit COVER_MODE = 0
) (
    input logic clk,
    input logic [5:0] source_f,
    input logic source_vx,
    source_active,
    source_integer_form,
    input logic [1:0] source_rm,
    input logic [127:0] source_a,
    source_b,
    source_c
);
  // In cover mode a four-bit selector chooses a concrete transaction.
  // The four rounding modes use the saturating signed minimum product.
  // Other choices exercise a masked product, signed overflow, both zero
  // divisor remainders, the four dot products and both widening forms.
  // BMC retains the entire symbolic input space.
  localparam logic [127:0] SignBit = 128'd1 << (W - 1);
  logic [7:0] cycle = 0;
  logic [3:0] sample;
  always @(posedge clk) if (cycle == 0) sample <= source_f[3:0];
  wire [3:0] choice = cycle == 0 ? source_f[3:0] : sample;
  wire [5:0] operation = choice == 5 ? 33 : choice == 6 ? 34 : choice == 7 ? 35 :
                         choice == 8 ? 40 : choice == 9 ? 42 : choice == 10 ? 44 :
                         choice == 11 ? 46 : choice == 12 ? 58 : choice == 13 ? 63 : 39;
  wire [5:0] f = COVER_MODE ? operation : source_f;
  wire vx = COVER_MODE ? choice == 11 || choice == 13 : source_vx;
  wire active = COVER_MODE ? choice != 4 : source_active;
  wire integer_form = COVER_MODE ? choice < 5 : source_integer_form;
  wire [1:0] rm = COVER_MODE ? choice[1:0] : source_rm;
  wire [127:0] a = COVER_MODE ? SignBit : source_a;
  wire [127:0] b = COVER_MODE ? (choice == 5 ? '1 : choice < 5 ? SignBit : '0) : source_b;
  wire [127:0] c = COVER_MODE ? '0 : source_c;
  localparam int S = $clog2(W / 8);
  wire [2:0] form = {vx, !integer_form, 1'b0};
  wire [31:0] word = {f, 1'b0, 5'd8, 5'd24, form, 5'd16, 7'h57};
  wire dot = f >= 40 && f <= 46 && !integer_form;
  wire wide = f >= 56;
  wire divop = !integer_form && f >= 32 && f < 36;
  wire clip = integer_form && (f == 46 || f == 47);
  wire [15:0] vl = wide ? 128 / W : 1;
  logic [3:0][4:0] addr;
  logic [3:0][127:0] pipe, rd;
  logic [127:0] data;
  logic [ 15:0] be;
  logic [  4:0] wa;
  logic we, idle, sat, sticky, done;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk)
    if (cycle != 0)
      assume ($stable({f, vx, active, integer_form, rm, a, b, c}));

  logic [31:0] written;
  wire rst = cycle == 0;
  vec_int_exec #(
      .VLEN(128)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(cycle == 1),
      .i_insn(word),
      .i_sew(S),
      .i_lmul(0),
      .i_vl(vl),
      .i_vstart(0),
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
  function automatic logic signed [128:0] ext(input logic [127:0] v, input int w, input logic sg);
    ext = 129'(v) & ((129'd1 << w) - 1);
    if (sg && v[w-1]) ext = ext - (129'd1 << w);
  endfunction
  function automatic logic [128:0] arithmetic(input int n);
    logic signed [128:0] x, y, z, lo, hi;
    logic [127:0] aa, bb;
    logic saturate, guard_bit, below;
    integer shift;
    aa = a >> (n * W);
    bb = b >> (vx ? 0 : n * W);
    x = ext(aa, clip ? 2 * W : W, f[0]);
    y = ext(bb, W, f[0]);
    lo = f[0] ? -(129'sd1 <<< (W - 1)) : 0;
    hi = (129'sd1 <<< (W - f[0])) - 1;
    saturate = 0;
    if (dot) begin
      z = ext(c, 32, 0);
      for (int j = 0; j < 4; j++)
      z += ext(a >> (8 * j), 8, f == 42 || f == 44) * ext(b >> (8 * j), 8, f == 44 || f == 46);
    end else if (wide) begin
      z = ext(aa, W, f == 58 || f == 59 || f == 61 || f == 62) *
          ext(bb, W, f == 59 || f == 61 || f == 63);
      if (f >= 60) z += ext(c >> ((n * 2 * W) % 128), 2 * W, 0);
    end else if (divop) begin
      if (!y) z = f[1] ? x : -1;
      else if (f[1]) z = x % y;
      else z = x / y;
    end else begin
      shift = clip ? int'(y) & (2 * W - 1) : 0;
      if (f == 39) begin
        z = x * y;
        shift = W - 1;
      end else if (f == 42 || f == 43) begin
        z = x;
        shift = int'(y) & (W - 1);
      end else if (clip) z = x;
      else z = f[1] ? x - y : x + y;
      guard_bit = shift != 0 && z[shift-1];
      below = shift > 1 && |(z & ((129'd1 << (shift - 1)) - 1));
      z = z >>> shift;
      case (rm)
        0: z += guard_bit;
        1: z += guard_bit && (below || z[0]);
        3: z[0] |= guard_bit || below;
        default: ;
      endcase
      if (z > hi) begin
        z = hi;
        saturate = 1;
      end
      if (z < lo) begin
        z = lo;
        saturate = 1;
      end
    end
    arithmetic = {saturate, z[127:0]};
  endfunction
  logic [256:0] expected;
  logic [128:0] first;
  logic [ 31:0] enables;
  always_comb begin
    first = arithmetic(0);
    expected = 0;
    expected[127:0] = first[127:0];
    if (wide) for (int k = 0; k < 128 / W; k++) expected[2*W*k+:2*W] = (2 * W)'(arithmetic(k));
    enables = active ? (wide ? '1 : (32'd1 << (W / 8)) - 1) : 0;
  end
  always @(posedge clk) begin
    if (integer_form)
      assume ((f >= 32 && f <= 35) || f == 39 || f == 42 || f == 43 || (clip && W < 64));
      else
        assume (divop || (wide && W<64 && f!=57 && (f!=63 || vx)) ||
                 (dot && W==32 && !f[0] && (f!=46 || vx)));
    assert (!riscv_pkg::vector_dot4({6'h2e, 1'b1, 5'd8, 5'd24, 3'd2, 5'd16, 7'h57}));
    if (dot) assert (riscv_pkg::vector_dot4(word));
    if (cycle < 140) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      case (addr[p])
        8: pipe[p] <= a;
        24: pipe[p] <= b;
        0: pipe[p] <= {128{active}};
        default: pipe[p] <= c;
      endcase
      rd[p] <= pipe[p];
    end
    if (rst) begin
      written <= 0;
      sticky <= 0;
      done <= 0;
    end else begin
      if (sat) begin
        assert (active && first[128]);
        sticky <= 1;
      end
      if (we && |be) begin
        assert (wa == 16 || (wide && wa == 17));
        for (int i = 0; i < 16; i++)
        if (be[i]) begin
          assert (enables[16*wa[0]+i] && !written[16*wa[0]+i]);
          assert (data[8*i+:8] == expected[128*wa[0]+8*i+:8]);
          written[16*wa[0]+i] <= 1;
        end
      end
      if (dut.mul_ovalid && dot) begin
        assert (dut.mul_result[31:0] == first[31:0]);
        if (f == 42 && !vx) begin
          // Swapping SU operands implements the otherwise reserved US.vv.
          logic signed [128:0] swapped_us;
          swapped_us = ext(c, 32, 0);
          for (int j = 0; j < 4; j++)
          swapped_us += ext(b >> (8 * j), 8, 0) * ext(a >> (8 * j), 8, 1);
          assert (dut.mul_result[31:0] == swapped_us[31:0]);
        end
      end
      if (dut.mul_ovalid && wide)
        assert (dut.wide_res_128 == (dut.wb.vd == 16 ? expected[127:0] : expected[255:128]));
      if (dut.div_valid) assert (dut.div_result[W-1:0] == first[W-1:0]);
      if (dut.fixed_valid) assert (dut.fixed_result[W-1:0] == first[W-1:0]);
      if (cycle > 1 && idle) begin
        assert (written == enables && sticky == (active && first[128]));
        done <= 1;
      end
      if (cycle == 138) assert (done);
      cover (done && active && divop && !b[W-1:0]);
      cover (done && active && f == 33 && divop && a[W-1:0] == (W'(1) << (W - 1)) && &b[W-1:0]);
      cover (done && !active && first[128]);
      cover (done && sticky);
      cover (done && active && divop && f == 35 && a[W-1] && first[W-1]);
      cover (done && active && divop && f == 34 && b[W-1:0] == 0);
      if (W == 32) cover (done && active && dot && f == 42 && !vx);
      if (W < 64) cover (done && active && wide && !vx && f == 58 && written[31]);
    end
  end
  if (W == 32)
    for (genvar k = 0; k < 4; k++)
    always @(posedge clk) cover (cycle != 0 && done && active && dot && f == 40 + 2 * k);
  if (W < 64) always @(posedge clk) cover (cycle != 0 && done && active && wide && f == 63);
  for (genvar m = 0; m < 4; m++)
  always @(posedge clk) cover (cycle != 0 && done && active && f == 39 && rm == m);
endmodule
