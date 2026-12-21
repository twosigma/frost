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

// The exclusive iterative owner reserves only its own projected ready bit.
// A different width may be probed while this owner is in flight.
module vec_fdivsqrt_multi (
    input logic i_clk,
    i_rst,
    i_valid,
    i_sqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b,
    output logic [3:0] o_ready,
    o_ready_next,
    output logic o_valid,
    output logic [1:0] o_fmt,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [1:0] fmt_q;
  assign o_fmt = fmt_q;
  // P sizes the storage. Native precision controls the recurrence and rounding.
  localparam int P = 53;
  localparam int W = 64;
  localparam int XW = 15;
  localparam int CW = 6;
  localparam int WN = 55;
  localparam int RW = 6;
  localparam int RemW = 57;
  wire vec_fp_format_pkg::exp_t max_exp = vec_fp_format_pkg::bias(fmt_q);
  wire vec_fp_format_pkg::exp_t min_exp = 15'sd1 - max_exp;
  wire [5:0] native_p = vec_fp_format_pkg::precision_bits(fmt_q);
  wire [5:0] window = native_p + 6'd2;
  typedef enum logic [3:0] {
    IDLE,
    LZ1,
    LZ2,
    NORM,
    SETUP,
    ITER,
    R1,
    R2,
    R3,
    R4,
    R5
  } state_e;
  state_e state;

  logic op_sqrt;
  logic [2:0] rm;
  logic [W-1:0] a_q, b_q;
  logic [CW-1:0] cnt;

  assign o_ready[0] = 1'b0;
  assign o_ready_next[0] = 1'b0;
  for (genvar f = 1; f <= 3; f++) begin : g_ready
    assign o_ready[f] = state == IDLE || fmt_q != f[1:0];
    // Each idle format sees its own valid, even when reset cancels a
    // different owner. Only the busy format predicts the last state.
    assign o_ready_next[f] = o_ready[f] ? !(i_valid && i_fmt == f[1:0]) : state == R5;
  end
  vec_fp_format_pkg::operand_t a, b;
  assign a = vec_fp_format_pkg::decode_fp(fmt_q, a_q);
  assign b = vec_fp_format_pkg::decode_fp(fmt_q, b_q);
  wire res_sign = op_sqrt ? a.sign : a.sign ^ b.sign;
  logic spec_hit;
  logic [4:0] spec_flags;
  logic [63:0] spec_val;
  always_comb begin
    spec_hit   = 1'b1;
    spec_flags = '0;
    spec_val   = vec_fp_format_pkg::canonical(fmt_q);
    if (op_sqrt) begin
      if (a.nan) spec_flags[4] = a.snan;
      else if (a.zero) spec_val = vec_fp_format_pkg::encode_fp(fmt_q, a.sign, '0, '0);
      else if (a.sign) spec_flags[4] = 1'b1;
      else if (a.infinite) spec_val = vec_fp_format_pkg::encode_fp(fmt_q, 1'b0, '1, '0);
      else spec_hit = 1'b0;
    end else begin
      if (a.nan || b.nan) spec_flags[4] = a.snan || b.snan;
      else if ((a.infinite && b.infinite) || (a.zero && b.zero)) spec_flags[4] = 1'b1;
      else if (a.infinite || b.zero) begin
        spec_val = vec_fp_format_pkg::encode_fp(fmt_q, res_sign, '1, '0);
        spec_flags[3] = b.zero && !a.infinite;
      end else if (a.zero || b.infinite)
        spec_val = vec_fp_format_pkg::encode_fp(fmt_q, res_sign, '0, '0);
      else spec_hit = 1'b0;
    end
  end
  logic sign_q, spec_q;
  logic [ 4:0] spec_flags_q;
  logic [63:0] spec_val_q;
  logic [52:0] sig_a, sig_b;
  vec_fp_format_pkg::exp_t exp_a, exp_b;
  logic [19:0] blz_a, blz_b;
  logic [5:0] lz_a, lz_b;

  // Recurrence
  // --------------------------------------------------------------------------
  logic [RemW-1:0] rem;
  logic [P:0] q;  // quotient or root, P + 1 bits
  logic [P-1:0] divisor;
  logic [2*P+1:0] rad;  // radicand bits still to bring in, two per step
  logic signed [XW-1:0] exp_r;
  logic signed [XW-1:0] exp_even;  // the square root's exponent made even
  assign exp_even = exp_a[0] ? exp_a - XW'(1) : exp_a;
  logic [RemW-1:0] step_a, step_b, step_diff;
  logic step_ge;
  always_comb begin
    if (op_sqrt) begin
      step_a = {rem[RemW-3:0], rad[2*P+1-:2]};
      step_b = RemW'({q, 2'b01});
    end else begin
      step_a = rem;
      step_b = RemW'(divisor);
    end
    step_ge   = step_a >= step_b;
    step_diff = step_a - step_b;
  end

  // --------------------------------------------------------------------------
  // Rounding
  // --------------------------------------------------------------------------
  logic [P:0] sig_r;
  logic carry, hidden, all_ones;
  always_comb begin
    case (fmt_q)
      1: {carry, hidden, all_ones} = {sig_r[11:10], &q[11:1]};
      2: {carry, hidden, all_ones} = {sig_r[24:23], &q[24:1]};
      default: {carry, hidden, all_ones} = {sig_r[53:52], &q[53:1]};
    endcase
  end
  logic [WN-1:0] win, rmask;
  logic xsticky, carry_full, tiny, inexact, up, ovf_gt, ovf_eq;
  logic [RW-1:0] rsh;
  logic signed [XW-1:0] exp_n;
  logic [10:0] ef0, ef1;
  always_comb for (int j = 0; j < WN; j++) rmask[j] = (32'(rsh) > $unsigned(j));

  always_ff @(posedge i_clk) begin
    o_valid <= 1'b0;
    if (i_rst) begin
      state <= IDLE;
    end else begin
      unique case (state)
        IDLE:
        if (i_valid) begin
          fmt_q <= i_fmt;
          op_sqrt <= i_sqrt;
          rm <= i_rm;
          a_q <= i_a;
          b_q <= i_b;
          state <= LZ1;
        end
        LZ1: begin
          sign_q <= res_sign;
          spec_q <= spec_hit;
          spec_flags_q <= spec_flags;
          spec_val_q <= spec_val;
          sig_a <= a.sig;
          sig_b <= b.sig;
          exp_a <= vec_fp_format_pkg::exponent(a, fmt_q);
          exp_b <= vec_fp_format_pkg::exponent(b, fmt_q);
          blz_a <= vec_fp_format_pkg::lz_blocks({a.sig, 11'b0});
          blz_b <= vec_fp_format_pkg::lz_blocks({b.sig, 11'b0});
          state <= LZ2;
        end
        LZ2: begin
          lz_a  <= vec_fp_format_pkg::lz_total(blz_a);
          lz_b  <= vec_fp_format_pkg::lz_total(blz_b);
          state <= NORM;
        end
        NORM: begin
          sig_a <= sig_a << lz_a;
          sig_b <= sig_b << lz_b;
          exp_a <= exp_a - XW'(lz_a);
          exp_b <= exp_b - XW'(lz_b);
          state <= SETUP;
        end
        SETUP: begin
          // Division: a quotient in [1, 2) from a dividend at least the
          // divisor. Square root: an even exponent and a radicand in [1, 4),
          // scaled so the root has P + 1 bits.
          q <= '0;
          cnt <= '0;
          divisor <= sig_b;
          if (op_sqrt) begin
            rem   <= '0;
            rad   <= {(exp_a[0] ? {sig_a, 1'b0} : {1'b0, sig_a}), 54'b0};
            exp_r <= exp_even >>> 1;
          end else if (sig_a < sig_b) begin
            rem   <= RemW'({sig_a, 1'b0});
            exp_r <= exp_a - exp_b - 1;
          end else begin
            rem   <= RemW'(sig_a);
            exp_r <= exp_a - exp_b;
          end
          state <= ITER;
        end
        ITER: begin
          q <= {q[P-1:0], step_ge};
          if (op_sqrt) begin
            rem <= step_ge ? step_diff : step_a;
            rad <= rad << 2;
          end else begin
            rem <= (step_ge ? step_diff : step_a) << 1;
          end
          cnt <= cnt + 1'b1;
          if (cnt == native_p) state <= R1;
        end
        R1: begin
          // Right shift into the subnormal range, and whether the value
          // rounded with the exponent unbounded reaches 2^Emin.
          win <= {q, 1'b0};
          xsticky <= rem != '0;
          if (exp_r >= min_exp) rsh <= '0;
          else if (min_exp - exp_r > vec_fp_format_pkg::exp_t'(window)) rsh <= window;
          else rsh <= RW'(min_exp - exp_r);
          carry_full <= all_ones && vec_fp_format_pkg::increment(rm, sign_q, q[1], q[0], rem != '0);
          state <= R2;
        end
        R2: begin
          win <= win >> rsh;
          xsticky <= xsticky || |(win & rmask);
          exp_n <= (rsh != '0) ? min_exp : exp_r;
          tiny <= (exp_r < min_exp) && !((exp_r == (min_exp - 15'sd1)) && carry_full);
          state <= R3;
        end
        R3: begin
          up <= vec_fp_format_pkg::increment(
              rm, sign_q, win[WN-P], win[WN-1-P], (|win[WN-2-P:0]) || xsticky
          );
          inexact <= win[WN-1-P] || (|win[WN-2-P:0]) || xsticky;
          ovf_gt <= exp_n > max_exp;
          ovf_eq <= exp_n == max_exp;
          ef0 <= 11'(exp_n + max_exp);
          ef1 <= 11'(exp_n + (max_exp + 15'sd1));
          state <= R4;
        end
        R4: begin
          sig_r <= {1'b0, win[WN-1-:P]} + (P + 1)'(up);
          state <= R5;
        end
        R5: begin
          o_valid <= 1'b1;
          o_flags <= '0;
          if (spec_q) begin
            o_result <= spec_val_q;
            o_flags  <= spec_flags_q;
          end else if (ovf_gt || (ovf_eq && carry)) begin
            o_flags  <= 5'b00101;
            o_result <= vec_fp_format_pkg::overflow_fp(fmt_q, sign_q, rm);
          end else begin
            o_result <= vec_fp_format_pkg::encode_fp(
                fmt_q, sign_q, carry ? ef1 : (hidden ? ef0 : '0), sig_r[51:0]
            );
            o_flags <= {3'b000, inexact && tiny, inexact};
          end
          state <= IDLE;
        end
        default: state <= IDLE;
      endcase
    end
  end
endmodule
