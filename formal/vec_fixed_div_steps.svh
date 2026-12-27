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

// verilog_syntax: parse-as-module-body

// Euclidean radix-4 division of the two magnitudes. Fast paths and
// power-of-two divisors verify their algebraic identities directly;
// general divisions verify the alignment preload and match every radix-4
// step against two independent radix-2 restoring division steps. The
// signed quotient, signed remainder and division by zero are checked at
// retirement.
localparam logic [2:0] DivIdle  = 3'd0;
localparam logic [2:0] DivPrep  = 3'd1;
localparam logic [2:0] DivAlign = 3'd2;
localparam logic [2:0] DivRun   = 3'd3;
localparam logic [2:0] DivSign  = 3'd4;
logic [ 6:0] left;
wire  [63:0] clz_a_msb = 64'd1 << (6'd63 - `DIV.lz_dividend);
wire  [63:0] clz_b_msb = 64'd1 << (6'd63 - `DIV.lz_divisor);
wire  [ 6:0] pow2_k = 7'd64 - {1'b0, `DIV.align_shift_q};
wire  [63:0] pow2_q = `DIV.align_shifted[127:64];
wire  [63:0] pow2_r = num & `DIV.remainder_q;
wire  [64:0] r2_num0 = {rem_mag, quo_mag[63]};
wire  [64:0] r2_diff0 = r2_num0 - {1'b0, den};
wire         r2_bit0 = !r2_diff0[64];
wire  [63:0] r2_rem0 = r2_bit0 ? r2_diff0[63:0] : r2_num0[63:0];
wire  [64:0] r2_num1 = {r2_rem0, quo_mag[62]};
wire  [64:0] r2_diff1 = r2_num1 - {1'b0, den};
wire         r2_bit1 = !r2_diff1[64];
wire  [63:0] r2_rem1 = r2_bit1 ? r2_diff1[63:0] : r2_num1[63:0];
always @(posedge clk) begin
  if (rst) left <= 0;
  else begin
    assert (`DIV.state_q <= DivSign);
    assert (`DIV.busy_q == (`DIV.state_q != DivIdle));
    if (`DIV.state_q == DivIdle) begin
      assert (left == 0);
    end else if (`DIV.state_q == DivPrep) begin
      // A remainder that finishes here can return the input unchanged.
      if (`DIV.rem_q) assert (`DIV.signed_mag == dividend[63:0]);
      assert (`DIV.dividend_mag_q == num && `DIV.d1_q == den);
      if (den == 64'd0) begin
        assert (`DIV.is_prep_done);
        quo_mag <= '1;
        rem_mag <= num;
      end else if (num < den) begin
        assert (`DIV.is_prep_done);
        quo_mag <= 64'd0;
        rem_mag <= num;
      end else if (den == 64'd1) begin
        assert (`DIV.is_prep_done);
        quo_mag <= num;
        rem_mag <= 64'd0;
      end else if (num == den) begin
        assert (`DIV.is_prep_done);
        quo_mag <= 64'd1;
        rem_mag <= 64'd0;
      end else begin
        assert (!`DIV.is_prep_done);
        assert ((num & ~(clz_a_msb - 64'd1)) == clz_a_msb);
        assert ((den & ~(clz_b_msb - 64'd1)) == clz_b_msb);
      end
    end else if (`DIV.state_q == DivAlign) begin
      assert (`DIV.dividend_mag_q == num && `DIV.d1_q == den);
      if (`DIV.pow2_q) begin
        assert (pow2_k >= 7'd1 && pow2_k <= 7'd63);
        assert (den == (64'd1 << pow2_k[5:0]));
        assert (`DIV.remainder_q == (den - 64'd1));
        // Also rule out extra quotient bits that a left shift would discard.
        assert (pow2_q == num >> pow2_k[5:0]);
        assert (((pow2_q << pow2_k[5:0]) | pow2_r) == num && pow2_r < den);
        quo_mag <= pow2_q;
        rem_mag <= pow2_r;
      end else begin
        assert (`DIV.d2_q == {den, 1'b0});
        assert (`DIV.d3_q == ({1'b0, den, 1'b0} + {2'b0, den}));
        assert (`DIV.align_shift_q[0] == 1'b0);
        assert ({1'b0, `DIV.align_shift_q} + ({2'b0, `DIV.steps_left_q} + 7'd1) * 7'd2 == 7'd64);
        assert (`DIV.align_shifted[127:64] < den);
        assert ((`DIV.align_shifted >> `DIV.align_shift_q) == {64'd0, num});
        quo_mag <= `DIV.align_shifted[63:0];
        rem_mag <= `DIV.align_shifted[127:64];
        left    <= {2'b0, `DIV.steps_left_q} + 7'd1;
      end
    end else if (`DIV.state_q == DivRun) begin
      assert (left != 0 && {2'b0, `DIV.steps_left_q} + 7'd1 == left);
      assert (`DIV.d1_q == den && `DIV.quotient_q == quo_mag && `DIV.remainder_q == rem_mag);
      assert (rem_mag < den);
      assert (`DIV.d2_q == {den, 1'b0});
      assert (`DIV.d3_q == ({1'b0, den, 1'b0} + {2'b0, den}));
      assert (`DIV.q_digit == {r2_bit0, r2_bit1} && `DIV.next_remainder == r2_rem1);
      assert (r2_rem1 < den);
      quo_mag <= {quo_mag[61:0], r2_bit0, r2_bit1};
      rem_mag <= r2_rem1;
      left    <= left - 7'd1;
    end else if (`DIV.state_q == DivSign) begin
      assert (left == 0);
      assert (`DIV.quotient_q == quo_mag && `DIV.remainder_q == rem_mag && rem_mag < den);
    end
  end
end
