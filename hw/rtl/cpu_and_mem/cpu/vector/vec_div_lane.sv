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

/*
 * Radix-4 vector integer divider with quotient-length skipping and fast paths.
 * The sequencer extends SEW operands to 64 bits and truncates the result.
 * Divide by zero, |a| < |b|, |b| == 1 (including signed overflow), and
 * |a| == |b| finish in two cycles. Power-of-two divisors reuse the alignment
 * shifter and finish in three cycles. General divisions run
 * floor((clz(|b|) - clz(|a|)) / 2) + 1 radix-4 iterations (1..32) using three
 * parallel 67-bit trial subtractions, followed by a registered sign stage.
 */
module vec_div_lane (
    input logic i_clk,
    i_rst,
    i_valid,
    i_signed,
    i_rem,
    input logic [63:0] i_a,
    i_b,
    output logic o_valid,
    output logic [63:0] o_result
);

  // ---------------------------------------------------------------------------
  // State and captured operand / recurrence registers
  // ---------------------------------------------------------------------------
  typedef enum logic [2:0] {
    ST_IDLE  = 3'd0,
    ST_PREP  = 3'd1,
    ST_ALIGN = 3'd2,
    ST_RUN   = 3'd3,
    ST_SIGN  = 3'd4
  } state_e;

  state_e        state_q;
  logic          busy_q;
  logic          rem_q;
  logic          neg_q;
  logic          pow2_q;
  logic   [63:0] dividend_mag_q;
  logic   [63:0] d1_q;
  logic   [64:0] d2_q;
  logic   [65:0] d3_q;
  logic   [63:0] remainder_q;
  logic   [63:0] quotient_q;
  logic   [ 4:0] steps_left_q;
  logic   [ 5:0] align_shift_q;

  assign busy_q = (state_q != ST_IDLE);

  // ---------------------------------------------------------------------------
  // Operand magnitude and result sign at acceptance
  // ---------------------------------------------------------------------------
  logic        dividend_negative;
  logic        divisor_negative;
  logic [63:0] dividend_magnitude;
  logic [63:0] divisor_magnitude;

  assign dividend_negative  = i_signed && i_a[63];
  assign divisor_negative   = i_signed && i_b[63];
  assign dividend_magnitude = dividend_negative ? (~i_a + 64'd1) : i_a;
  assign divisor_magnitude  = divisor_negative ? (~i_b + 64'd1) : i_b;

  // ---------------------------------------------------------------------------
  // Leading-zero counts on captured dividend and divisor magnitudes
  // ---------------------------------------------------------------------------
  function automatic logic [5:0] clz64(input logic [63:0] val);
    logic [63:0] remaining;
    logic [ 5:0] count;
    begin
      remaining = val;
      count     = 6'd0;
      for (int stage = 5; stage >= 0; stage--) begin
        if ((remaining >> (64 - (1 << stage))) == 64'd0) begin
          count[stage] = 1'b1;
          remaining    = remaining << (1 << stage);
        end
      end
      clz64 = count;
    end
  endfunction

  logic [5:0] lz_dividend;
  logic [5:0] lz_divisor;
  logic [5:0] lz_diff;

  assign lz_dividend = clz64(dividend_mag_q);
  assign lz_divisor  = clz64(d1_q);
  assign lz_diff     = lz_divisor - lz_dividend;

  // ---------------------------------------------------------------------------
  // Fast-path and power-of-two detection (ST_PREP)
  // ---------------------------------------------------------------------------
  logic        is_div_by_zero;
  logic        is_smaller;
  logic        is_div_by_one;
  logic        is_equal;
  logic        is_prep_done;
  // In ST_PREP the first two trial adders form the mask for power-of-two
  // remainders and the triple divisor. In ST_RUN they subtract the first
  // two multiples using ~(multiple + ~shifted) modulo 2^67.
  logic [65:0] shifted;
  logic [66:0] trial1_sum, trial2_sum;
  logic [63:0] d1_minus_one;
  logic        is_pow2;

  assign is_div_by_zero = (d1_q == 64'd0);
  assign is_smaller     = (dividend_mag_q < d1_q) && !is_div_by_zero;
  assign is_div_by_one  = (d1_q == 64'd1) && !is_smaller;
  assign is_equal       = (dividend_mag_q == d1_q) && !is_div_by_zero && !is_div_by_one;
  assign is_prep_done   = is_div_by_zero || is_smaller || is_div_by_one || is_equal;
  assign shifted        = {remainder_q, quotient_q[63:62]};
  assign d2_q           = {d1_q, 1'b0};
  assign trial1_sum     = {3'b0, d1_q} + ((state_q == ST_PREP) ? '1 : ~{1'b0, shifted});
  assign trial2_sum     = {2'b0, d2_q} + ((state_q == ST_PREP) ? {3'b0, d1_q} : ~{1'b0, shifted});
  assign d1_minus_one   = trial1_sum[63:0];
  assign is_pow2        = !is_div_by_zero && ((d1_q & d1_minus_one) == 64'd0);

  // ---------------------------------------------------------------------------
  // Unified 128-bit alignment and power-of-two shift (ST_ALIGN)
  // ---------------------------------------------------------------------------
  logic [127:0] align_shifted;
  assign align_shifted = {64'd0, dividend_mag_q} << align_shift_q;

  // ---------------------------------------------------------------------------
  // Radix-4 recurrence: three parallel 67-bit trial subtractions (ST_RUN)
  // ---------------------------------------------------------------------------
  logic [66:0] diff1, diff2, diff3;
  logic [ 1:0] q_digit;
  logic [63:0] next_remainder;

  assign diff1 = ~trial1_sum;
  assign diff2 = ~trial2_sum;
  assign diff3 = {1'b0, shifted} - {1'b0, d3_q};

  always_comb begin
    if (!diff3[66]) begin
      next_remainder = diff3[63:0];
      q_digit        = 2'b11;
    end else if (!diff2[66]) begin
      next_remainder = diff2[63:0];
      q_digit        = 2'b10;
    end else if (!diff1[66]) begin
      next_remainder = diff1[63:0];
      q_digit        = 2'b01;
    end else begin
      next_remainder = shifted[63:0];
      q_digit        = 2'b00;
    end
  end

  // ---------------------------------------------------------------------------
  // Shared sign-restoration datapath (ST_PREP fast paths, ST_ALIGN pow2, ST_SIGN)
  // ---------------------------------------------------------------------------
  logic [63:0] final_mag;
  logic [63:0] signed_mag;

  always_comb begin
    case (state_q)
      ST_PREP:  final_mag = dividend_mag_q;
      ST_ALIGN: final_mag = rem_q ? (dividend_mag_q & remainder_q) : align_shifted[127:64];
      default:  final_mag = rem_q ? remainder_q : quotient_q;
    endcase
  end

  assign signed_mag = neg_q ? (~final_mag + 64'd1) : final_mag;

  // ---------------------------------------------------------------------------
  // Sequential control (reset-bearing flops only)
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state_q <= ST_IDLE;
      o_valid <= 1'b0;
    end else begin
      o_valid <= 1'b0;
      case (state_q)
        ST_IDLE: begin
          if (i_valid) state_q <= ST_PREP;
        end
        ST_PREP: begin
          if (is_prep_done) begin
            state_q <= ST_IDLE;
            o_valid <= 1'b1;
          end else begin
            state_q <= ST_ALIGN;
          end
        end
        ST_ALIGN: begin
          if (pow2_q) begin
            state_q <= ST_IDLE;
            o_valid <= 1'b1;
          end else begin
            state_q <= ST_RUN;
          end
        end
        ST_RUN: begin
          if (steps_left_q == 5'd0) state_q <= ST_SIGN;
        end
        ST_SIGN: begin
          state_q <= ST_IDLE;
          o_valid <= 1'b1;
        end
        default: state_q <= ST_IDLE;
      endcase
    end
  end

  // ---------------------------------------------------------------------------
  // Sequential datapath (reset-free wide registers)
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    case (state_q)
      ST_IDLE: begin
        if (i_valid) begin
          dividend_mag_q <= dividend_magnitude;
          d1_q           <= divisor_magnitude;
          rem_q          <= i_rem;
          neg_q          <= i_signed && (i_rem ? i_a[63] : (i_a[63] ^ i_b[63]));
        end
      end
      ST_PREP: begin
        d3_q          <= trial2_sum[65:0];
        pow2_q        <= is_pow2;
        steps_left_q  <= lz_diff[5:1];
        align_shift_q <= is_pow2 ? (lz_divisor + 6'd1) : {~lz_diff[5:1], 1'b0};
        remainder_q   <= is_pow2 ? d1_minus_one : 64'd0;
        // For remainders neg_q is the dividend sign, even for a zero
        // divisor. Restoring that sign returns the input bit pattern
        // for every magnitude, including the most negative value.
        // A smaller dividend returns itself only for remainder.
        // A unit divisor returns the signed magnitude only for quotient.
        if (is_div_by_zero) o_result <= rem_q ? signed_mag : '1;
        else if (is_smaller || is_div_by_one) begin
          o_result <= (rem_q == is_smaller) ? signed_mag : 64'd0;
        end else if (is_equal)
          o_result <= rem_q ? 64'd0 : (neg_q ? 64'hFFFF_FFFF_FFFF_FFFF : 64'd1);
      end
      ST_ALIGN: begin
        if (pow2_q) begin
          o_result <= signed_mag;
        end else begin
          remainder_q <= align_shifted[127:64];
          quotient_q  <= align_shifted[63:0];
        end
      end
      ST_RUN: begin
        remainder_q  <= next_remainder;
        quotient_q   <= {quotient_q[61:0], q_digit};
        steps_left_q <= steps_left_q - 5'd1;
      end
      ST_SIGN: begin
        o_result <= signed_mag;
      end
      default: ;
    endcase
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  logic range_reset_seen_q;
  initial range_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) range_reset_seen_q <= 1'b1;
    else if (range_reset_seen_q && state_q == ST_RUN) begin
      // The shifted partial remainder is bounded by the dividend prefix.
      p_prefix : assert (shifted[65:64] == '0);
      p_reduced_in : assert (remainder_q < d1_q);
      p_reduced_out : assert (next_remainder < d1_q);
      p_trial_fit :
      assert ((q_digit != 3 || diff3[66:64] == '0) && (q_digit != 2 || diff2[66:64] == '0) &&
              (q_digit != 1 || diff1[66:64] == '0));
    end
  end
`endif
`endif

  logic _unused;
  assign _unused = &{1'b0, busy_q, lz_diff[0], diff1[65:64], diff2[65:64], diff3[65:64]};

endmodule
