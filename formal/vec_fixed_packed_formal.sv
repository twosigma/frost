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

// Arbitrary context, one beat. Re-drive only the configuration held
// while this instruction owns the pipe. Inputs on all surrounding clocks
// are fresh, including clock 3 when vsmul samples the multiplier return.
// The stream proof checks these exact interfaces on the live instances.
module vec_fixed_packed_formal #(
    parameter int W = 8
) (
    input logic clk,
    input logic [31:0] instruction,
    input logic [1:0] rounding,
    input logic [63:0] incoming,
    input logic [3:0] portion,
    input logic [1535:0] registers,
    input logic [511:0] left,
    right,
    input logic [1023:0] source,
    product_in
);
  localparam int N = 512 / W;
  typedef logic signed [2*W:0] value_t;
  logic [ 2:0] age = 0;
  logic [31:0] saved;
  logic [ 1:0] saved_rm;
  (* keep *)wire  [31:0] word;
  (* keep *) wire [1:0] rm, size, src_size;
  assign size = 2'($clog2(W / 8));
  assign word = age == 0 ? instruction : saved;
  assign rm   = age == 0 ? rounding : saved_rm;
  wire [5:0] op = word[31:26];
  wire [2:0] form = word[14:12];
  wire average = op >= 8 && op <= 11;
  wire frac = op == 39;
  wire scale = op == 42 || op == 43;
  wire clip = op == 46 || op == 47;
  assign src_size = size + 2'(clip);
  wire supported = average ? form == 2 || form == 6 :
      (op inside {32,33,34,35} || frac || scale || (clip && W < 64)) &&
      (form == 0 || form == 4 || (form == 3 && (op == 32 || op == 33 || scale || clip)));

  // The stream proof supplies each carry from the original v0 or
  // zero, and selects the scalar, sign-extended immediate or vs1.
  // Allow every bit of both operands and every carry to vary here.
  wire carry = op >= 16 && op <= 19 && (form == 0 || form == 4 || (form == 3 && op < 18));
  wire extend_op = op == 18 && form == 2;
  (* keep *) wire [63:0] carry_in = carry ? incoming : 0;
  logic [63:0] cin;
  logic [3:0] chunk;
  logic [511:0] a, rhs;
  (* keep *) wire [1023:0] products;
  logic [1023:0] src, captured;
  logic [511:0] narrow_in;
  always @(posedge clk) begin
    age <= age + 1;
    if (age == 0) {saved, saved_rm, a, rhs, src} <= {instruction, rounding, left, right, source};
    if (age == 0) {cin, chunk, narrow_in} <= {incoming, portion, registers[511:0]};
    if (age == 3) captured <= products;
  end

  // A signed W by W product fits [-2**(2W-2), 2**(2W-2)].
  // Keep every bit pattern in that interval, including min times min.
  logic [511:0] expected;
  logic [ 63:0] overflow;
  for (genvar k = 0; k < N; k++) begin : g_element
    localparam int B = W / 8;
    localparam int P = k * W;
    wire [2*W-1:0] raw = product_in[2*P+:2*W];
    assign products[2*P+:2*W] = raw[2*W-1] ? (2*W)'(1) << (2*W-2) :
        {raw[2*W-2], raw[2*W-2:0]};
    wire [  W-1:0] x = scale ? src[P+:W] : a[P+:W];
    wire [  W-1:0] y = rhs[P+:W];
    wire [2*W-1:0] wide_x = src[2*P+:2*W];
    value_t lhs_ext, rhs_ext, value, hi, lo, rounded;
    int shift;
    logic guard_bit, sticky, clamp;
    always_comb begin
      lhs_ext = op[0] ? value_t'($signed(x)) : value_t'(x);
      rhs_ext = op[0] ? value_t'($signed(y)) : value_t'(y);
      hi = (value_t'(1) <<< (W - op[0])) - 1;
      lo = op[0] ? -(value_t'(1) <<< (W - 1)) : 0;
      value = op[1] ? lhs_ext - rhs_ext : lhs_ext + rhs_ext;
      shift = average ? 1 : 0;
      if (frac) begin
        value = value_t'($signed(captured[2*P+:2*W]));
        shift = W - 1;
      end else if (clip) begin
        value = op[0] ? value_t'($signed(wide_x)) : value_t'(wide_x);
        shift = int'(y) & (2 * W - 1);
      end else if (scale) begin
        value = lhs_ext;
        shift = int'(y) & (W - 1);
      end
      guard_bit = shift != 0 && value[shift-1];
      sticky = shift > 1 && |(value & ((value_t'(1) <<< (shift - 1)) - 1));
      rounded = value >>> shift;
      case (rm)
        0: rounded += guard_bit;
        1: rounded += guard_bit && (sticky || rounded[0]);
        3: rounded[0] |= guard_bit || sticky;
        default: ;
      endcase
      clamp = !average && (rounded > hi || rounded < lo);
      expected[P+:W] = clamp ? (rounded > hi ? hi[W-1:0] : lo[W-1:0]) : rounded[W-1:0];
      overflow[k*B+:B] = {B{clamp}};
    end
  end

  // Check in the return frame itself. A clocked assertion would add
  // another observation edge after this five-frame window.
  // Compare every result and every byte flag, even outside the active mask.
  // Check both lane counts at VLEN 512. The eight-lane product stream
  // handles fractional multiply separately in vec_mul512.
  for (genvar v = 0; v < 4; v++) begin : g_vlen
    localparam int Bits = v == 3 ? 256 : 128 << v;
    vec_int_exec #(
        .VLEN(v == 3 ? 512 : Bits),
        .MUL_LANES(Bits / 64),
        .STREAM_ISSUE(1)
    ) dut (
        .i_clk(clk),
        .i_rst(1'b0),
        .i_valid(1'b0),
        .i_insn('0),
        .i_sew('0),
        .i_lmul('0),
        .i_vl('0),
        .i_vstart('0),
        .i_scalar('0),
        .i_vxrm('0),
        .i_rdata('0)
    );
    // One extra unsigned bit gives the carry out of addition or the
    // borrow out of subtraction. Check every boundary before the mask
    // accumulator and every data element in the actual return frame.
    for (genvar e = 0; e < Bits / W; e++) begin : g_carry
      wire [W:0] x = {1'b0, a[e*W+:W]};
      wire [W:0] y = {1'b0, rhs[e*W+:W]};
      wire [W:0] value = op >= 18 ? x - y - cin[e] : x + y + cin[e];
      always_comb begin
        if (age == 2 && carry) assert (dut.fx_hi_mid_q[(e+1)*(W/8)-1] == value[W]);
        if (age == 4 && carry) assert (dut.fx_result[e*W+:W] == value[W-1:0]);
      end
    end
    // Map the destination position to a source element number modulo
    // the register length. This includes every odd half at VLEN 512.
    for (genvar d = 1; d <= 3; d++) begin : g_ratio
      localparam int S = W >> d;
      if (S >= 8) begin : g_legal
        for (genvar e = 0; e < Bits / W; e++) begin : g_extend
          wire [ 31:0] index = (int'(chunk) * (Bits / W) + e) % ((v == 3 ? 512 : Bits) / S);
          wire [S-1:0] x = narrow_in[S*index+:S];
          wire [W-1:0] value = word[15] ? W'($signed(x)) : W'(x);
          always_comb
            if (age == 4 && extend_op && word[19:16] == 4 - d)
              assert (dut.fx_result[e*W+:W] == value);
        end
      end
    end
    always_comb if (age == 4 && (carry || extend_op)) assert (dut.fx_sat == 0);
    // Separate queries keep the solver local to one element without
    // assuming that a carry cannot cross an element boundary.
    for (genvar e = 0; e < Bits / W; e++) begin : g_fixed
      localparam int B = W / 8;
      always_comb
        if (age == 4 && supported && (!frac || Bits < 512)) begin
          assert (dut.fx_result[e*W+:W] == expected[e*W+:W]);
          assert (dut.fx_sat[e*B+:B] == overflow[e*B+:B]);
        end
    end
  end
endmodule
