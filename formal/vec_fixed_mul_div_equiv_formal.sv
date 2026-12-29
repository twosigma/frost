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
// source registers, the common activity bit and rounding mode are free.
module vec_fixed_64_cases #(
    parameter int W = 32
) (
    input logic clk,
    input logic [3:0] select_op,
    input logic [263:0] arbitrary_quad,
    input logic [127:0] arbitrary_bytes,
    input logic source_vx,
    source_active,
    input logic [1:0] source_rm,
    input logic [127:0] source_a,
    source_b,
    source_c
);

  // In the 64-bit fractional case quadrant 1 multiplies two signed
  // high halves. Their magnitudes are each <= 2^31. Encode the entire
  // product interval [-2^62, 2^62], including (-2^31)^2. The other
  // three quadrants stay arbitrary. Without this bound an impossible
  // partial product could overflow even the 65-bit rounding accumulator.
  (* keep *) wire signed [65:0] signed_quad[4];
  for (genvar k = 0; k < 4; k++) begin : g_quad
    if (k == 1) begin : g_high
      assign signed_quad[k] = arbitrary_quad[66*k+63] ? 66'd1 << 62 : 66'($signed(
          arbitrary_quad[66*k+:63]
      ));
    end else begin : g_rest
      assign signed_quad[k] = arbitrary_quad[66*k+:66];
    end
  end
  // Select saturating add or subtract, rounding shifts or fractional multiply.
  wire [5:0] fixed_op = !select_op[3] ? {4'b1000, select_op[1:0]} :
                        !select_op[2] ? {5'b10101, select_op[0]} :
                        6'd39;
  vec_fixed_mul_div_equiv_formal #(
      .W(W),
      .FIXED64(1)
  ) fixed_case (
      .clk,
      .source_integer_form(1'b1),
      .source_f(fixed_op),
      .source_vx,
      .source_active,
      .source_rm,
      .source_a,
      .source_b,
      .source_c
  );
endmodule

// Drive the real decoder, registered pre-write reads and byte retirement.
// One active bit fills the mask. Both old rows use the same 128-bit value.
// The mixed MAC checks exercise distinct old rows and per-element masks.
module vec_fixed_mul_div_equiv_formal #(
    parameter int W = 32,
    parameter bit PRODUCTS = 0,
    parameter bit FIXED64 = 0,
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
  // divisor remainders, four dot products and mixed-sign widening products.
  // BMC retains the entire symbolic input space.
  localparam logic [127:0] SignBit = 128'd1 << (W - 1);
  logic [7:0] cycle = 0;
  logic [3:0] sample;
  always @(posedge clk) if (cycle == 0) sample <= source_f[3:0];
  wire [3:0] choice = cycle == 0 ? source_f[3:0] : sample;
  wire [5:0] operation = choice == 5 ? 33 : choice == 6 ? 34 : choice == 7 ? 35 :
                         choice == 8 ? 40 : choice == 9 ? 42 : choice == 10 ? 44 :
                         choice == 11 ? 46 : choice == 12 ? 58 : choice == 15 ? 62 :
                         choice == 13 || choice == 14 ? 63 : 39;
  // Symbolic selector partitions widening and byte-dot products without
  // duplicating the executor. Function 57 is reserved. Function 63 takes
  // both operand forms. Function 62.VV is an extra nonarchitectural probe.
  wire [5:0] widen_op = source_f[2:0] == 1 ? 6'd56 : {3'b111, source_f[2:0]};
  wire [5:0] product_op = W == 32 && source_f[3] ? {3'b101, source_f[1:0], 1'b0} : widen_op;
  wire [5:0] issue_op = PRODUCTS ? product_op : source_f;
  wire issue_vx = source_vx || (PRODUCTS && product_op == 46);
  // Sample the unrestricted transaction once. The reference and all
  // subsequent reads use the same bits, even on the last writeback.
  logic [5:0] saved_f;
  logic saved_vx, saved_active, saved_integer;
  logic [1:0] saved_rm;
  logic [127:0] saved_a, saved_b, saved_c;
  always @(posedge clk)
    if (cycle == 0) begin
      saved_f <= issue_op;
      saved_vx <= issue_vx;
      saved_active <= source_active;
      saved_integer <= source_integer_form;
      saved_rm <= source_rm;
      saved_a <= source_a;
      saved_b <= source_b;
      saved_c <= source_c;
    end
  wire [5:0] f = COVER_MODE ? operation : cycle == 0 ? issue_op : saved_f;
  wire scalar_sample = choice == 11 || choice == 13 || choice == 15;
  wire vx = COVER_MODE ? scalar_sample : cycle == 0 ? issue_vx : saved_vx;
  wire active = COVER_MODE ? choice != 4 : cycle == 0 ? source_active : saved_active;
  wire integer_form = PRODUCTS ? 1'b0 :
      COVER_MODE ? choice < 5 : cycle == 0 ? source_integer_form : saved_integer;
  wire [1:0] rm = COVER_MODE ? choice[1:0] : cycle == 0 ? source_rm : saved_rm;
  // With vs2 = [2, 2] and vs1 = [1, -1], repeating the low
  // element of vs1 would make both results positive.
  localparam logic [127:0] TwoTwice = (128'd2 << W) | 128'd2;
  localparam logic [127:0] OneMinusOne = (128'({W{1'b1}}) << W) | 128'd1;
  wire [127:0] sample_a = choice == 14 ? TwoTwice : SignBit;
  wire [127:0] a = COVER_MODE ? sample_a : cycle == 0 ? source_a : saved_a;
  wire [127:0] sample_b = choice == 14 ? OneMinusOne : choice == 5 ? '1 : choice < 5 ? SignBit : '0;
  wire [127:0] b = COVER_MODE ? sample_b : cycle == 0 ? source_b : saved_b;
  wire [127:0] c = COVER_MODE ? '0 : cycle == 0 ? source_c : saved_c;
  localparam int S = $clog2(W / 8);
  wire [2:0] form = {vx, !integer_form, 1'b0};
  wire [31:0] word = {f, 1'b0, 5'd8, 5'd24, form, 5'd16, 7'h57};
  wire dot = f >= 40 && f <= 46 && !integer_form;
  wire wide = f >= 56;
  wire divop = !integer_form && f >= 32 && f < 36;
  wire average = !integer_form && f >= 8 && f <= 11;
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
      assert ($stable({f, vx, active, integer_form, rm, a, b, c}));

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
  function automatic logic signed [17:0] byte_product(input logic signed [8:0] x,
                                                      input logic signed [8:0] y);
    return x * y;
  endfunction
  `include "vec_fixed_digits.svh"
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
      if (PRODUCTS) z += ext(128'(products >> (16 * j)), 16, f != 40);
      else
        z += byte_product(
            9'(ext(
                a >> (8 * j), 8, f == 42 || f == 44
            )),
            9'(ext(
                b >> (8 * j), 8, f == 44 || f == 46))
        );
    end else if (wide) begin
      z = ext(128'(products >> (2 * W * n)), 2 * W, 0);
      if (f >= 60) z += ext(c >> ((n * 2 * W) % 128), 2 * W, 0);
    end else if (divop) begin
      if (!y) z = f[1] ? x : -1;
      else if (f[1]) z = x < 0 ? -129'(rem_mag) : 129'(rem_mag);
      else z = (x < 0) != (y < 0) ? -129'(quo_mag) : 129'(quo_mag);
    end else begin
      shift = average ? 1 : clip ? int'(y) & (2 * W - 1) : 0;
      if (f == 39) begin
        z = ext(products[127:0], 2 * W, 1);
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
      if (!average && z > hi) begin
        z = hi;
        saturate = 1;
      end
      if (!average && z < lo) begin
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
    if (wide) begin
      for (int k = 0; k < 128 / W; k++) begin
        expected[2*W*k+:2*W] = products[2*W*k+:2*W];
        if (f >= 60) expected[2*W*k+:2*W] += (2 * W)'(c >> ((k * 2 * W) % 128));
      end
    end
    enables = active ? (wide ? '1 : (32'd1 << (W / 8)) - 1) : 0;
  end
  wire [ 15:0] eligible = wa[0] ? enables[31:16] : enables[15:0];
  wire [ 15:0] already = wa[0] ? written[31:16] : written[15:0];
  wire [127:0] reference_data = wa[0] ? expected[255:128] : expected[127:0];
  wire [ 15:0] byte_matches;
  for (genvar k = 0; k < 16; k++) begin : g_checked_byte
    assign byte_matches[k] = data[8*k+:8] == reference_data[8*k+:8];
  end
  always @(posedge clk) begin
    // Check the selector itself. Only concrete diagnostic replays
    // use opcode restrictions as premises.
    if (PRODUCTS) begin
      assert ((wide && W < 64 && f != 57) || (dot && W == 32 && !f[0] && (f != 46 || vx)));
      // Check the free selector bits before sampling the transaction.
      // A forced scalar operand would otherwise remove vwmaccsu.vv from
      // the safety check while its separate concrete cover could pass.
      if (rst && (W != 32 || !source_f[3]) && source_f[2:0] == 3'b111) begin
        p_vwmaccsu_form : assert (word[31:26] == 6'h3f && word[14:12] == {source_vx, 2'b10});
      end
      if (!rst) assert (!dut.div_valid && !dut.fx_valid_q && !sat);
    end else if (FIXED64) begin
      assert (integer_form && (f inside {32, 33, 34, 35, 39, 42, 43}));
      if (!rst) assert (!dut.div_valid);
    end else begin
      if (integer_form)
        assume ((f >= 32 && f <= 35) || f == 39 || f == 42 || f == 43 || (clip && W < 64));
        else
          assume (average || divop || (wide && W<64 && f!=57 && (f!=62 || vx)) ||
                 (dot && W==32 && !f[0] && (f!=46 || vx)));
    end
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
        assert ((be & (~eligible | already)) == 0);
        assert ((be & ~byte_matches) == 0);
        if (wa[0]) written[31:16] <= written[31:16] | be;
        else written[15:0] <= written[15:0] | be;
      end
      if (dut.mul_ovalid && dot) begin
        assert (dut.mul_result[31:0] == first[31:0]);
        if (f == 42 && !vx) begin
          // Swapping SU operands implements the otherwise reserved US.vv.
          logic signed [128:0] swapped_us;
          swapped_us = ext(c, 32, 0);
          for (int j = 0; j < 4; j++)
          // The digit lemma checks the reversed product and signed extension.
          if (PRODUCTS)
            swapped_us += ext(128'(products >> (16 * j)), 16, 1);
          else swapped_us += byte_product(9'(ext(b >> (8 * j), 8, 0)), 9'(ext(a >> (8 * j), 8, 1)));
          assert (dut.mul_result[31:0] == swapped_us[31:0]);
        end
      end
      if (dut.mul_ovalid && wide)
        assert (dut.wide_res[127:0] == (dut.wb.vd == 16 ? expected[127:0] : expected[255:128]));
      if (dut.div_valid) assert (dut.div_result[W-1:0] == first[W-1:0]);
      if (!PRODUCTS && dut.fx_valid_q) begin
        assert (dut.fx_result[W-1:0] == first[W-1:0]);
        assert (dut.fx_sat[0] == first[128]);
        assert (dut.fx_be_q[0] == active);
      end
      if ((integer_form || average) && cycle == 17) assert (done);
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
  if (W < 64) begin : g_mixed
    logic opposite_q;
    always @(posedge clk) begin
      if (rst) opposite_q <= 0;
      else if (we && wa == 16 && &be)
        opposite_q <= data[2*W-1:0] == (2 * W)'(2) && data[2*W+:2*W] == (2 * W)'(-2);
      if (cycle != 0 && done && active && wide) begin
        c_vwmaccus_vx : cover (f == 62 && vx);
        c_vwmaccsu_vx : cover (f == 63 && vx);
        c_vwmaccsu_vv : cover (f == 63 && !vx && b[W+:W] != b[W-1:0] && &written && opposite_q);
      end
    end
  end
  for (genvar m = 0; m < 4; m++)
  always @(posedge clk) cover (cycle != 0 && done && active && f == 39 && rm == m);
endmodule
