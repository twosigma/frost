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

// Dedicated formal proof for radix-4 vec_div_lane:
// - MODE=0 (prove_64): induction over the 64-bit controller, per-step arithmetic
//   and register transfers, with free reset.
// - MODE=1 (bmc_sew8): end-to-end SEW-extended reference equivalence and latency
//   bound against direct division/modulo. The local BMC task selects SEW 8.
// - MODE=2 (cover_64): full 64-bit reachability across fast paths, pow2 ctz=63,
//   signed negative pow2, d1 > 0xaaaa_aaaa_aaaa_aaaa counterexample, 32-step
//   alignment shift 0, mid-flight reset in every state, and back-to-back reuse.
module vec_div_lane_radix4_formal #(
    parameter int MODE = 0,
    parameter int SEW  = 64
) (
    input logic        i_clk,
    input logic        i_rst,
    input logic        i_valid,
    input logic        i_signed,
    input logic        i_rem,
    input logic [63:0] i_a,
    input logic [63:0] i_b
);

  localparam logic [2:0] DivIdle  = 3'd0;
  localparam logic [2:0] DivPrep  = 3'd1;
  localparam logic [2:0] DivAlign = 3'd2;
  localparam logic [2:0] DivRun   = 3'd3;
  localparam logic [2:0] DivSign  = 3'd4;

  logic        o_valid;
  logic [63:0] o_result;

  // For MODE=1, sign- or zero-extend the low SEW bits exactly as
  // vec_int_exec does when feeding vec_div_lane.
  logic [63:0] eff_a;
  logic [63:0] eff_b;
  always_comb begin
    if (MODE == 1 && SEW < 64) begin
      eff_a = i_signed ? {{(64 - SEW) {i_a[SEW-1]}}, i_a[SEW-1:0]} :
          {{(64 - SEW) {1'b0}}, i_a[SEW-1:0]};
      eff_b = i_signed ? {{(64 - SEW) {i_b[SEW-1]}}, i_b[SEW-1:0]} :
          {{(64 - SEW) {1'b0}}, i_b[SEW-1:0]};
    end else begin
      eff_a = i_a;
      eff_b = i_b;
    end
  end

  vec_div_lane dut (
      .i_clk   (i_clk),
      .i_rst   (i_rst),
      .i_valid (i_valid),
      .i_signed(i_signed),
      .i_rem   (i_rem),
      .i_a     (eff_a),
      .i_b     (eff_b),
      .o_valid (o_valid),
      .o_result(o_result)
  );

  logic f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  always_comb begin
    if (!f_past_valid) assume (i_rst);
  end

  // ---------------------------------------------------------------------------
  // Independent algebraic helpers for 64-bit induction and cover
  // ---------------------------------------------------------------------------
  wire  [63:0] clz_a_msb = 64'd1 << (6'd63 - dut.lz_dividend);
  wire  [63:0] clz_b_msb = 64'd1 << (6'd63 - dut.lz_divisor);
  wire  [ 6:0] pow2_k = 7'd64 - {1'b0, dut.align_shift_q};
  wire  [63:0] pow2_q = dut.align_shifted[127:64];
  wire  [63:0] pow2_r = dut.dividend_mag_q & dut.remainder_q;

  // Independent two-step radix-2 restoring check for each radix-4 step.
  wire  [64:0] r2_num0 = {dut.remainder_q, dut.quotient_q[63]};
  wire  [64:0] r2_diff0 = r2_num0 - {1'b0, dut.d1_q};
  wire         r2_bit0 = !r2_diff0[64];
  wire  [63:0] r2_rem0 = r2_bit0 ? r2_diff0[63:0] : r2_num0[63:0];
  wire  [64:0] r2_num1 = {r2_rem0, dut.quotient_q[62]};
  wire  [64:0] r2_diff1 = r2_num1 - {1'b0, dut.d1_q};
  wire         r2_bit1 = !r2_diff1[64];
  wire  [63:0] r2_rem1 = r2_bit1 ? r2_diff1[63:0] : r2_num1[63:0];

  // Independent 66-bit q_digit * d1 + next_remainder check (multiplier-free).
  logic [65:0] q_times_d;
  always_comb begin
    case (dut.q_digit)
      2'b00:   q_times_d = 66'd0;
      2'b01:   q_times_d = {2'b0, dut.d1_q};
      2'b10:   q_times_d = {1'b0, dut.d1_q, 1'b0};
      default: q_times_d = {1'b0, dut.d1_q, 1'b0} + {2'b0, dut.d1_q};
    endcase
  end

  // Previous-cycle shadow registers (avoids $past in read_slang).
  logic         p_rst;
  logic         p_valid;
  logic [  2:0] p_state;
  logic         p_prep_done;
  logic         p_pow2;
  logic [  4:0] p_steps;
  logic [127:0] p_dividend_step;
  logic [ 63:0] p_exp_out;
  logic         p_exp_valid;

  // Track accepted operation metadata for induction, BMC, and covers.
  logic         f_active;
  logic         f_signed;
  logic         f_rem;
  logic [ 63:0] f_a;
  logic [ 63:0] f_b;
  logic [  5:0] f_age;
  logic         f_was_pow2;
  logic [  2:0] f_rst_state;
  logic         f_restarted;

  wire  [ 63:0] f_mag_a = (f_signed && f_a[63]) ? (~f_a + 64'd1) : f_a;
  wire  [ 63:0] f_mag_b = (f_signed && f_b[63]) ? (~f_b + 64'd1) : f_b;
  wire          f_neg = f_signed && (f_rem ? f_a[63] : (f_a[63] ^ f_b[63]));

  logic [ 63:0] exp_out_d;
  logic         exp_valid_d;
  always_comb begin
    exp_valid_d = 1'b0;
    exp_out_d   = 64'd0;
    if (!i_rst) begin
      if (dut.state_q == DivPrep && dut.is_prep_done) begin
        exp_valid_d = 1'b1;
        if (dut.d1_q == 64'd0) exp_out_d = dut.rem_q ? f_a : '1;
        else if (dut.dividend_mag_q < dut.d1_q) exp_out_d = dut.rem_q ? f_a : 64'd0;
        else if (dut.d1_q == 64'd1)
          exp_out_d = dut.rem_q ? 64'd0 :
              (dut.neg_q ? (~dut.dividend_mag_q + 64'd1) : dut.dividend_mag_q);
        else exp_out_d = dut.rem_q ? 64'd0 : (dut.neg_q ? 64'hFFFF_FFFF_FFFF_FFFF : 64'd1);
      end else if (dut.state_q == DivAlign && dut.pow2_q) begin
        exp_valid_d = 1'b1;
        exp_out_d = dut.neg_q ? (~(dut.rem_q ? pow2_r : pow2_q) + 64'd1) :
            (dut.rem_q ? pow2_r : pow2_q);
      end else if (dut.state_q == DivSign) begin
        exp_valid_d = 1'b1;
        exp_out_d = dut.neg_q ? (~(dut.rem_q ? dut.remainder_q : dut.quotient_q) + 64'd1) :
            (dut.rem_q ? dut.remainder_q : dut.quotient_q);
      end
    end
  end

  always @(posedge i_clk) begin
    p_rst       <= i_rst;
    p_valid     <= i_valid;
    p_state     <= dut.state_q;
    p_prep_done <= dut.is_prep_done;
    p_pow2      <= dut.pow2_q;
    p_steps     <= dut.steps_left_q;
    p_exp_valid <= exp_valid_d;
    p_exp_out   <= exp_out_d;
    if (dut.state_q == DivAlign) begin
      p_dividend_step <= dut.align_shifted;
    end else if (dut.state_q == DivRun) begin
      p_dividend_step <= {dut.next_remainder, dut.quotient_q[61:0], dut.q_digit};
    end

    if (i_rst) begin
      f_active    <= 1'b0;
      f_age       <= 6'd0;
      f_was_pow2  <= 1'b0;
      f_rst_state <= f_past_valid ? dut.state_q : DivIdle;
      f_restarted <= 1'b0;
    end else if (dut.state_q == DivIdle && i_valid) begin
      f_active    <= 1'b1;
      f_signed    <= i_signed;
      f_rem       <= i_rem;
      f_a         <= eff_a;
      f_b         <= eff_b;
      f_age       <= 6'd1;
      f_was_pow2  <= 1'b0;
      f_restarted <= (f_rst_state != DivIdle);
    end else if (dut.busy_q) begin
      if (dut.state_q == DivPrep && dut.is_prep_done) f_active <= 1'b0;
      else if (dut.state_q == DivAlign && dut.pow2_q) begin
        f_active   <= 1'b0;
        f_was_pow2 <= 1'b1;
      end else if (dut.state_q == DivSign) f_active <= 1'b0;
      f_age <= f_age + 6'd1;
    end
  end

  // ---------------------------------------------------------------------------
  // Inductive safety invariants (active in all modes)
  // ---------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      // Control encoding & busy/valid contract.
      p_legal_state : assert (dut.state_q <= DivSign);
      p_busy_def : assert (dut.busy_q == (dut.state_q != DivIdle));
      p_valid_idle : assert (!(o_valid && dut.busy_q));
      p_active_match : assert (f_active == dut.busy_q);
      p_valid_match : assert (o_valid == p_exp_valid);
      if (o_valid) p_out_exact : assert (o_result == p_exp_out);

      if (p_rst) begin
        p_reset_idle : assert (dut.state_q == DivIdle && !o_valid);
      end else begin
        // Exact FSM transitions and busy-offer rejection.
        if (p_state == DivIdle && p_valid)
          p_accept_prep : assert (dut.state_q == DivPrep && !o_valid);
        if (p_state == DivIdle && !p_valid)
          p_stay_idle : assert (dut.state_q == DivIdle && !o_valid);
        if (p_state == DivPrep && p_prep_done)
          p_prep_fast : assert (dut.state_q == DivIdle && o_valid);
        if (p_state == DivPrep && !p_prep_done)
          p_prep_align : assert (dut.state_q == DivAlign && !o_valid);
        if (p_state == DivAlign && p_pow2)
          p_align_pow2 : assert (dut.state_q == DivIdle && o_valid);
        if (p_state == DivAlign && !p_pow2)
          p_align_run : assert (dut.state_q == DivRun && !o_valid);
        if (p_state == DivRun && p_steps != 5'd0)
          p_run_step :
          assert (dut.state_q == DivRun && !o_valid && dut.steps_left_q == p_steps - 5'd1);
        if (p_state == DivRun && p_steps == 5'd0)
          p_run_sign : assert (dut.state_q == DivSign && !o_valid);
        if (p_state == DivSign) p_sign_done : assert (dut.state_q == DivIdle && o_valid);

        // Carry the checked ALIGN and RUN values through the registers to SIGN.
        if (p_state == DivAlign && !p_pow2)
          p_align_transport : assert ({dut.remainder_q, dut.quotient_q} == p_dividend_step);
        if (p_state == DivRun)
          p_run_transport : assert ({dut.remainder_q, dut.quotient_q} == p_dividend_step);
      end

      // Captured operand invariants throughout active operation.
      if (dut.busy_q) begin
        p_cap_a : assert (dut.dividend_mag_q == f_mag_a);
        if (dut.state_q == DivPrep && f_rem) p_restore_a : assert (dut.signed_mag == f_a);
        p_cap_b : assert (dut.d1_q == f_mag_b);
        p_cap_ctrl : assert (dut.rem_q == f_rem && dut.neg_q == f_neg);
      end

      // ST_PREP: CLZ exactness on non-fast-path operands.
      if (dut.state_q == DivPrep && !dut.is_prep_done) begin
        p_prep_order : assert (dut.dividend_mag_q > dut.d1_q && dut.d1_q >= 64'd2);
        p_clz_a : assert ((dut.dividend_mag_q & ~(clz_a_msb - 64'd1)) == clz_a_msb);
        p_clz_b : assert ((dut.d1_q & ~(clz_b_msb - 64'd1)) == clz_b_msb);
        p_lz_order : assert (dut.lz_divisor >= dut.lz_dividend);
      end

      // ST_ALIGN: power-of-two exactness OR non-pow2 alignment & multiples.
      if (dut.state_q == DivAlign) begin
        p_align_gt : assert (dut.dividend_mag_q > dut.d1_q && dut.d1_q >= 64'd2);
        if (dut.pow2_q) begin
          p_pow2_k_range : assert (pow2_k >= 7'd1 && pow2_k <= 7'd63);
          p_pow2_div : assert (dut.d1_q == (64'd1 << pow2_k[5:0]));
          p_pow2_mask : assert (dut.remainder_q == (dut.d1_q - 64'd1));
          p_pow2_exact :
          assert (((pow2_q << pow2_k[5:0]) | pow2_r) == dut.dividend_mag_q && pow2_r < dut.d1_q);
        end else begin
          p_align_d1_ge3 : assert (dut.d1_q >= 64'd3);
          p_align_d23 :
          assert (dut.d2_q == {dut.d1_q, 1'b0} &&
                  dut.d3_q == ({1'b0, dut.d1_q, 1'b0} + {2'b0, dut.d1_q}));
          p_align_even : assert (dut.align_shift_q[0] == 1'b0);
          p_align_sum :
          assert ({1'b0, dut.align_shift_q} + ({2'b0, dut.steps_left_q} + 7'd1) * 7'd2 == 7'd64);
          p_align_reduced : assert (dut.align_shifted[127:64] < dut.d1_q);
          p_align_lossless :
          assert ((dut.align_shifted >> dut.align_shift_q) == {64'd0, dut.dividend_mag_q});
        end
      end

      // ST_RUN: 67-bit radix-4 recurrence matches independent Euclidean equation
      // and 2-step radix-2 restoring division, maintaining remainder < d1.
      if (dut.state_q == DivRun) begin
        p_run_d1_nz : assert (dut.d1_q >= 64'd3);
        p_run_rem_lt : assert (dut.remainder_q < dut.d1_q);
        p_run_d23 :
        assert (dut.d2_q == {dut.d1_q, 1'b0} &&
                dut.d3_q == ({1'b0, dut.d1_q, 1'b0} + {2'b0, dut.d1_q}));
        p_r4_euclid :
        assert (dut.shifted == (q_times_d + {2'b0, dut.next_remainder}) &&
                dut.next_remainder < dut.d1_q);
        p_r4_eq_r2 : assert (dut.q_digit == {r2_bit0, r2_bit1} && dut.next_remainder == r2_rem1);
      end

      // ST_SIGN: reduced remainder before sign restoration.
      if (dut.state_q == DivSign) begin
        p_sign_rem_lt : assert (dut.remainder_q < dut.d1_q);
      end
    end
  end

  // ---------------------------------------------------------------------------
  // MODE=1: End-to-end reference equivalence and latency bound at the selected SEW
  // ---------------------------------------------------------------------------
  if (MODE == 1) begin : g_sew_ref
    function automatic logic [63:0] sew_reference(input logic [SEW-1:0] a_in,
                                                  input logic [SEW-1:0] b_in, input logic is_signed,
                                                  input logic is_rem);
      logic signed [SEW:0] a_ext, b_ext, q_ext, r_ext, res_ext;
      begin
        a_ext = is_signed ? {a_in[SEW-1], a_in} : {1'b0, a_in};
        b_ext = is_signed ? {b_in[SEW-1], b_in} : {1'b0, b_in};
        if (b_in == '0) begin
          res_ext = is_rem ? a_ext : -((SEW + 1)'(1));
        end else begin
          q_ext   = a_ext / b_ext;
          r_ext   = a_ext % b_ext;
          res_ext = is_rem ? r_ext : q_ext;
        end
        // Match uncut 64-bit lane output (MIN / -1 yields +2^(SEW-1)).
        if (is_signed && b_in == '1 && a_in == {1'b1, {(SEW - 1) {1'b0}}}) begin
          sew_reference = is_rem ? 64'd0 : (64'd1 << (SEW - 1));
        end else if (b_in == '0 && !is_rem) begin
          sew_reference = '1;
        end else if (is_signed) begin
          sew_reference = {{(64 - SEW) {res_ext[SEW-1]}}, res_ext[SEW-1:0]};
        end else begin
          sew_reference = {{(64 - SEW) {1'b0}}, res_ext[SEW-1:0]};
        end
      end
    endfunction

    logic [63:0] f_expected;
    always @(posedge i_clk) begin
      if (f_past_valid) assume (!i_rst);
      if (!i_rst && dut.state_q == DivIdle && i_valid)
        f_expected <= sew_reference(i_a[SEW-1:0], i_b[SEW-1:0], i_signed, i_rem);
      if (f_past_valid && !i_rst && o_valid) begin
        p_sew_exact : assert (o_result == f_expected);
        p_sew_bound : assert (f_age <= 6'(4 + SEW / 2));
      end
      c_sew_done : cover (f_past_valid && !i_rst && o_valid && f_age == 6'(4 + SEW / 2));
    end
  end else begin : g_covers
    // MODE=0 / MODE=2 covers: every path, edge case, counterexample, and mid-flight reset.
    always @(posedge i_clk) begin
      if (f_past_valid && !i_rst) begin
        c_div_by_zero : cover (o_valid && f_b == 64'd0 && !f_rem && o_result == '1);
        c_rem_by_zero : cover (o_valid && f_b == 64'd0 && f_rem && o_result == f_a);
        c_int64_min_ovf :
        cover (o_valid && f_signed && !f_rem && f_a == 64'h8000_0000_0000_0000 &&
               f_b == 64'hFFFF_FFFF_FFFF_FFFF && o_result == 64'h8000_0000_0000_0000);
        c_smaller_neg_rem :
        cover (o_valid && f_signed && f_rem && f_a == 64'hFFFF_FFFF_FFFF_FFFD &&
               f_b == 64'd5 && o_result == 64'hFFFF_FFFF_FFFF_FFFD);
        c_equal_neg :
        cover (o_valid && f_signed && !f_rem && f_a == 64'hFFFF_FFFF_FFFF_FFF9 &&
               f_b == 64'd7 && o_result == 64'hFFFF_FFFF_FFFF_FFFF);
        c_pow2_ctz63 :
        cover (o_valid && f_was_pow2 && !f_signed && !f_rem &&
               f_a == 64'hFFFF_FFFF_FFFF_FFFF && f_b == 64'h8000_0000_0000_0000 &&
               o_result == 64'd1);
        c_pow2_neg_trunc :
        cover (o_valid && f_was_pow2 && f_signed && !f_rem &&
               f_a == 64'hFFFF_FFFF_FFFF_FFFB && f_b == 64'd2 &&
               o_result == 64'hFFFF_FFFF_FFFF_FFFE);
        c_pow2_neg_rem :
        cover (o_valid && f_was_pow2 && f_signed && f_rem &&
               f_a == 64'hFFFF_FFFF_FFFF_FFFB && f_b == 64'd2 &&
               o_result == 64'hFFFF_FFFF_FFFF_FFFF);
        c_67b_counterexample :
        cover (o_valid && !f_signed && !f_rem &&
               f_a == 64'hC000_0000_0000_0002 && f_b == 64'hC000_0000_0000_0001 &&
               o_result == 64'd1);
        c_max_32_steps :
        cover (o_valid && f_age == 6'd36 && f_a == 64'hFFFF_FFFF_FFFF_FFFF && f_b == 64'd3);
        c_min_1_step : cover (o_valid && f_age == 6'd5);
        c_rst_prep : cover (f_restarted && f_rst_state == DivPrep && o_valid);
        c_rst_align : cover (f_restarted && f_rst_state == DivAlign && o_valid);
        c_rst_run : cover (f_restarted && f_rst_state == DivRun && o_valid);
        c_rst_sign : cover (f_restarted && f_rst_state == DivSign && o_valid);
        c_back_to_back : cover (o_valid && i_valid);
      end
    end
  end

endmodule
