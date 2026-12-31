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
 * Radix-16 divider for RISC-V DIV, DIVU, REM, REMU and their W forms.
 * Operand capture, dividend/divisor leading-zero counts, quotient
 * iteration sizing, and alignment precede the recurrence. Each recurrence
 * evaluates fifteen parallel subtractions against precomputed divisor multiples
 * and produces four quotient bits, running only for the quotient's bit length
 * rather than the dividend's. Divide by zero, full-width and word signed
 * overflow, dividend magnitude below the divisor, |divisor| == 1, equal
 * magnitudes and a single-entry magnitude-keyed memo hit finish in two cycles.
 * Power-of-two divisors reuse the alignment shifter and finish in three cycles.
 * The result stays valid until accept or kill; kill returns the unit to idle.
 */
module divider #(
    parameter int unsigned WIDTH = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,

    input logic             i_start,      // Begin a division (only while o_idle)
    input logic             i_kill,       // Abandon the operation
    input logic             i_accept,     // The held result is taken
    input logic             i_is_signed,  // DIV, REM and their W forms
    input logic             i_is_word,    // W form: low-half operands, sign-extended result
    input logic             i_is_rem,     // Remainder instead of quotient
    input logic [WIDTH-1:0] i_dividend,
    input logic [WIDTH-1:0] i_divisor,

    output logic             o_idle,
    output logic             o_done,   // o_result is valid, held until i_accept or i_kill
    output logic [WIDTH-1:0] o_result
);

  localparam int unsigned HalfWidth   = WIDTH / 2;
  localparam int unsigned CountWidth  = $clog2(WIDTH);
  localparam int unsigned MaxRunSteps = WIDTH / 4;
  localparam int unsigned StepWidth   = MaxRunSteps > 1 ? $clog2(MaxRunSteps) : 1;

  // Align shift and CLZ indexing assume power-of-two WIDTH >= 4 (e.g. 8, 64).
`ifndef SYNTHESIS
`ifndef FORMAL
  initial begin
    if (WIDTH < 4 || (WIDTH & (WIDTH - 1)) != 0)
      $fatal(1, "divider: WIDTH must be a power of two >= 4");
  end
`endif
`endif

  // ---------------------------------------------------------------------------
  // Operand magnitudes and result sign
  // ---------------------------------------------------------------------------
  logic [WIDTH-1:0] dividend, divisor;
  logic dividend_negative, divisor_negative;
  logic [WIDTH-1:0] dividend_magnitude, divisor_magnitude;

  always_comb begin
    dividend = i_dividend;
    divisor  = i_divisor;
    if (i_is_word) begin
      dividend = {{HalfWidth{i_is_signed & i_dividend[HalfWidth-1]}}, i_dividend[HalfWidth-1:0]};
      divisor  = {{HalfWidth{i_is_signed & i_divisor[HalfWidth-1]}}, i_divisor[HalfWidth-1:0]};
    end
    dividend_negative  = i_is_signed & dividend[WIDTH-1];
    divisor_negative   = i_is_signed & divisor[WIDTH-1];
    dividend_magnitude = dividend_negative ? (~dividend + 1'b1) : dividend;
    divisor_magnitude  = divisor_negative ? (~divisor + 1'b1) : divisor;
  end

  // ---------------------------------------------------------------------------
  // State and captured operands
  // ---------------------------------------------------------------------------
  typedef enum logic [2:0] {
    ST_IDLE,
    ST_PREP,
    ST_ALIGN,
    ST_RUN,
    ST_DONE
  } state_e;
  state_e state_q;
  logic running_q, done_q;
  logic [WIDTH-1:0] dividend_q, dividend_magnitude_q;
  logic overflow_q;
  logic [WIDTH-1:0] remainder_q;
  logic [WIDTH-1:0] quotient_q;
  logic [WIDTH-1:0] d1_q;
  logic [WIDTH+1:0] d3_q;
  logic [WIDTH+2:0] d5_q;
  logic [WIDTH+2:0] d7_q;
  logic [WIDTH+3:0] d9_q, d11_q, d13_q, d15_q;
  logic [StepWidth-1:0] steps_left_q;
  logic [CountWidth-1:0] align_shift_q;
  logic pow2_q;
  logic word_q, rem_q, negate_q;
  logic [WIDTH-1:0] fast_result_q;
  logic fast_exit_q;

  // Single-entry magnitude-keyed memo cache for consecutive DIV/REM pairs.
  logic memo_valid_q, memo_capture_q;
  logic [WIDTH-1:0] memo_a_q, memo_b_q, memo_q_q, memo_r_q;

  assign o_idle = state_q == ST_IDLE;
  assign running_q = state_q == ST_RUN;
  assign done_q = state_q == ST_DONE;
  assign o_done = done_q;

  // ---------------------------------------------------------------------------
  // Leading-zero counts on captured dividend and divisor magnitudes
  // ---------------------------------------------------------------------------
  function automatic logic [CountWidth:0] clz(input logic [WIDTH-1:0] val);
    logic [WIDTH-1:0] remaining;
    logic [CountWidth-1:0] count;
    begin
      remaining = val;
      count = '0;
      for (int stage = CountWidth - 1; stage >= 0; stage--) begin
        if ((remaining >> (WIDTH - (1 << stage))) == '0) begin
          count[stage] = 1'b1;
          remaining = remaining << (1 << stage);
        end
      end
      clz = val == '0 ? (CountWidth + 1)'(WIDTH) : {1'b0, count};
    end
  endfunction

  logic [CountWidth:0] lz_dividend, lz_divisor;
  logic [CountWidth-1:0] lz_diff;
  assign lz_dividend = clz(dividend_magnitude_q);
  assign lz_divisor  = clz(d1_q);
  assign lz_diff     = lz_divisor[CountWidth-1:0] - lz_dividend[CountWidth-1:0];

  // The quotient needs at most lz_diff + 1 bits. Round up to a whole
  // digit and preload the bits above it into the remainder register.
  logic [ StepWidth-1:0] run_steps_minus_one;
  logic [CountWidth-1:0] run_align;
  assign run_steps_minus_one = StepWidth'(lz_diff >> 2);
  assign run_align = ~lz_diff & CountWidth'(WIDTH - 4);

  // ---------------------------------------------------------------------------
  // Radix-16 recurrence
  // ---------------------------------------------------------------------------
  logic [WIDTH+3:0] shifted;
  logic [WIDTH+3:0] multiple[1:15];
  logic [WIDTH+4:0] diff[16];
  logic [16:0] fits;
  logic [15:0] select_digit;
  logic [3:0] q_digit;
  logic [WIDTH-1:0] next_remainder;

  assign shifted = {remainder_q, quotient_q[WIDTH-1-:4]};
  assign multiple[1] = {4'b0, d1_q};
  assign multiple[2] = {3'b0, d1_q, 1'b0};
  assign multiple[3] = {2'b0, d3_q};
  assign multiple[4] = {2'b0, d1_q, 2'b0};
  assign multiple[5] = {1'b0, d5_q};
  assign multiple[6] = {1'b0, d3_q, 1'b0};
  assign multiple[7] = {1'b0, d7_q};
  assign multiple[8] = {1'b0, d1_q, 3'b0};
  assign multiple[9] = d9_q;
  assign multiple[10] = {d5_q, 1'b0};
  assign multiple[11] = d11_q;
  assign multiple[12] = {d3_q, 2'b0};
  assign multiple[13] = d13_q;
  assign multiple[14] = {d7_q, 1'b0};
  assign multiple[15] = d15_q;

  // Adjacent borrow bits select the largest multiple that fits. The
  // reduced remainder is less than D, so the shifted value is below 16D.
  assign diff[0] = {1'b0, shifted};
  assign fits[0] = 1'b1;
  assign fits[16] = 1'b0;
  for (genvar i = 1; i <= 15; i++) begin : g_trial
    assign diff[i] = {1'b0, shifted} - {1'b0, multiple[i]};
    assign fits[i] = !diff[i][WIDTH+4];
  end
  assign select_digit = fits[15:0] & ~fits[16:1];

  always_comb begin
    q_digit = '0;
    next_remainder = '0;
    for (int i = 0; i < 16; i++) begin
      q_digit |= {4{select_digit[i]}} & 4'(i);
      next_remainder |= {WIDTH{select_digit[i]}} & diff[i][WIDTH-1:0];
    end
  end

  // ---------------------------------------------------------------------------
  // Fast Path, Power-of-Two, and Memo Hit Detection
  // ---------------------------------------------------------------------------
  logic is_div_by_zero;
  logic is_overflow;
  logic is_smaller;
  logic is_fast_path;
  logic is_div_by_one;
  logic is_equal;
  logic is_memo_hit;
  logic is_prep_done;
  logic [WIDTH-1:0] d1_minus_one;
  logic is_pow2;

  assign is_div_by_zero = (d1_q == '0);
  assign is_overflow = overflow_q;
  assign is_smaller = (dividend_magnitude_q < d1_q) && !is_div_by_zero;
  assign is_fast_path = is_div_by_zero || is_overflow || is_smaller;
  assign is_div_by_one = (d1_q == WIDTH'(1)) && !is_overflow && !is_smaller;
  assign is_equal = (dividend_magnitude_q == d1_q) && !is_div_by_zero && !is_overflow &&
      !is_div_by_one;
  assign is_memo_hit = memo_valid_q && (dividend_magnitude_q == memo_a_q) && (d1_q == memo_b_q) &&
      !is_fast_path && !is_div_by_one && !is_equal;
  assign is_prep_done = is_fast_path || is_div_by_one || is_equal || is_memo_hit;
  assign d1_minus_one = d1_q - WIDTH'(1);
  assign is_pow2 = !is_div_by_zero && ((d1_q & d1_minus_one) == '0);

  // ---------------------------------------------------------------------------
  // Sequential control and datapath
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state_q        <= ST_IDLE;
      memo_valid_q   <= 1'b0;
      memo_capture_q <= 1'b0;
    end else if (i_kill) begin
      state_q        <= ST_IDLE;
      memo_capture_q <= 1'b0;
    end else begin
      case (state_q)
        ST_IDLE: begin
          if (i_start) begin
            state_q        <= ST_PREP;
            memo_capture_q <= 1'b0;
          end
        end
        ST_PREP: state_q <= is_prep_done ? ST_DONE : ST_ALIGN;
        ST_ALIGN: begin
          state_q        <= pow2_q ? ST_DONE : ST_RUN;
          memo_capture_q <= pow2_q;
        end
        ST_RUN: begin
          if (steps_left_q == '0) begin
            state_q        <= ST_DONE;
            memo_capture_q <= 1'b1;
          end
        end
        ST_DONE: begin
          if (memo_capture_q) begin
            memo_valid_q   <= 1'b1;
            memo_capture_q <= 1'b0;
          end
          if (i_accept) state_q <= ST_IDLE;
        end
        default: begin
          state_q        <= ST_IDLE;
          memo_capture_q <= 1'b0;
        end
      endcase
    end
  end

  logic [2*WIDTH-1:0] align_shifted;
  assign align_shifted = {{WIDTH{1'b0}}, dividend_magnitude_q} << align_shift_q;

  always_ff @(posedge i_clk) begin
    if (o_idle && i_start) begin
      dividend_q <= dividend;
      dividend_magnitude_q <= dividend_magnitude;
      d1_q <= divisor_magnitude;
      overflow_q <= i_is_signed && (divisor == '1) && (i_is_word ?
          (dividend[HalfWidth-1:0] == {1'b1, {(HalfWidth - 1) {1'b0}}}) :
          (dividend == {1'b1, {(WIDTH - 1) {1'b0}}}));
      word_q <= i_is_word;
      rem_q <= i_is_rem;
      negate_q <= i_is_rem ? dividend_negative : dividend_negative ^ divisor_negative;
    end
    if (state_q == ST_PREP) begin
      fast_exit_q <= is_fast_path;
      pow2_q <= is_pow2;
      steps_left_q <= run_steps_minus_one;
      align_shift_q <= is_pow2 ? lz_divisor[CountWidth-1:0] + 1'b1 : run_align;
      if (is_div_by_zero) begin
        fast_result_q <= rem_q ? dividend_q : '1;
      end else if (is_overflow) begin
        fast_result_q <= rem_q ? '0 : dividend_q;
      end else begin
        fast_result_q <= rem_q ? dividend_q : '0;
      end
      if (is_div_by_one) begin
        quotient_q  <= dividend_magnitude_q;
        remainder_q <= '0;
      end else if (is_equal) begin
        quotient_q  <= WIDTH'(1);
        remainder_q <= '0;
      end else if (is_memo_hit) begin
        quotient_q  <= memo_q_q;
        remainder_q <= memo_r_q;
      end else begin
        remainder_q <= is_pow2 ? d1_minus_one : '0;
      end
    end
    if (state_q == ST_ALIGN) begin
      d3_q  <= {1'b0, d1_q, 1'b0} + {2'b0, d1_q};
      d5_q  <= {1'b0, d1_q, 2'b0} + {3'b0, d1_q};
      d7_q  <= {d1_q, 3'b0} - {3'b0, d1_q};
      d9_q  <= {1'b0, d1_q, 3'b0} + {4'b0, d1_q};
      d11_q <= {1'b0, d1_q, 3'b0} + {3'b0, d1_q, 1'b0} + {4'b0, d1_q};
      d13_q <= {1'b0, d1_q, 3'b0} + {2'b0, d1_q, 2'b0} + {4'b0, d1_q};
      d15_q <= {d1_q, 4'b0} - {4'b0, d1_q};
      if (pow2_q) begin
        quotient_q  <= align_shifted[2*WIDTH-1:WIDTH];
        remainder_q <= dividend_magnitude_q & remainder_q;
      end else begin
        remainder_q <= align_shifted[2*WIDTH-1:WIDTH];
        quotient_q  <= align_shifted[WIDTH-1:0];
      end
    end
    if (running_q) begin
      remainder_q  <= next_remainder;
      quotient_q   <= (quotient_q << 4) | WIDTH'(q_digit);
      steps_left_q <= steps_left_q - 1'b1;
    end
    if (done_q && memo_capture_q && !i_kill) begin
      memo_a_q <= dividend_magnitude_q;
      memo_b_q <= d1_q;
      memo_q_q <= quotient_q;
      memo_r_q <= remainder_q;
    end
  end

  // ---------------------------------------------------------------------------
  // Result
  // ---------------------------------------------------------------------------
  logic [WIDTH-1:0] magnitude, signed_result;
  assign magnitude = rem_q ? remainder_q : quotient_q;
  assign signed_result = negate_q ? (~magnitude + 1'b1) : magnitude;

  logic [WIDTH-1:0] computed_result;
  assign computed_result = word_q ?
      {{HalfWidth{signed_result[HalfWidth-1]}}, signed_result[HalfWidth-1:0]} : signed_result;

  assign o_result = fast_exit_q ?
      (word_q ?
          {{HalfWidth{fast_result_q[HalfWidth-1]}}, fast_result_q[HalfWidth-1:0]} : fast_result_q) :
      computed_result;

`ifndef SYNTHESIS
`ifndef FORMAL
  logic reset_seen_q;
  initial reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    else if (reset_seen_q && !i_kill && running_q) begin
      // The shifted remainder cannot exceed the dividend prefix.
      p_prefix : assert (shifted[WIDTH+3:WIDTH] == '0);
      p_reduced_in : assert (remainder_q < d1_q);
      p_one_digit : assert ($onehot(select_digit));
      p_trial_fit : assert (diff[q_digit][WIDTH+4:WIDTH] == '0);
      p_reduced_out : assert (next_remainder < d1_q);
    end
  end
`endif
`endif

  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL
  initial assume (i_rst);

  logic f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;
`ifndef DIVIDER_RESTART_PROOF
  always @(posedge i_clk) begin
    if (f_past_valid) assume (!i_rst);
  end
`endif

  logic f_word;
  logic [CountWidth:0] f_cycles;
  always @(posedge i_clk) begin
    if (o_idle && i_start) begin
      f_word   <= i_is_word;
      f_cycles <= '0;
    end else if (running_q) begin
      f_cycles <= f_cycles + 1'b1;
    end
  end

`ifdef DIVIDER_RESTART_PROOF
  // Check the arithmetic at every real-width radix-16 step, alignment preload,
  // and power-of-two shift. An independent multiply/add and the remainder bound
  // uniquely determine the digit.
  localparam logic [CountWidth:0] WidthVal = (CountWidth + 1)'(WIDTH);
  logic [CountWidth-1:0] f_pow2_shift;
  assign f_pow2_shift = CountWidth'(WidthVal - {1'b0, align_shift_q});

  logic f_reset_run, f_restarted, f_memo_hit_q, f_pow2_align_q;
  always @(posedge i_clk) begin
    if (i_rst) begin
      f_reset_run    <= f_past_valid && running_q && !i_kill;
      f_restarted    <= 0;
      f_memo_hit_q   <= 1'b0;
      f_pow2_align_q <= 1'b0;
    end else if (i_kill) begin
      f_reset_run    <= 0;
      f_restarted    <= 0;
      f_memo_hit_q   <= 1'b0;
      f_pow2_align_q <= 1'b0;
    end else begin
      if (o_idle && i_start) begin
        f_restarted    <= f_reset_run;
        f_reset_run    <= 0;
        f_memo_hit_q   <= 1'b0;
        f_pow2_align_q <= 1'b0;
      end else if (state_q == ST_PREP) begin
        f_memo_hit_q <= is_memo_hit;
      end else if (state_q == ST_ALIGN && pow2_q) begin
        f_pow2_align_q <= 1'b1;
      end
    end
    if (f_past_valid && !i_rst) begin
      // Check the registers on both sides of the digit lemmas. A partial
      // leading digit is included in the initial step count.
      if (state_q == ST_ALIGN && !pow2_q) begin
        p_aligned_steps : assert ({1'b0, align_shift_q} + {1'b0, steps_left_q, 2'b00} + 4 == WIDTH);
        p_initial_steps : assert (steps_left_q == $past(lz_diff[CountWidth-1:2]));
      end
      if ($past(running_q && !i_rst && !i_kill)) begin
        p_digit_latched :
        assert (remainder_q == $past(
            next_remainder
        ) && quotient_q == (($past(
            quotient_q
        ) << 4) | WIDTH'($past(
            q_digit
        ))));
        p_decrement : assert (steps_left_q == $past(steps_left_q) - 1'b1);
      end

      // A surviving completion writes both magnitudes and both answers
      // together, even when the result has to wait for acceptance.
      if ($past(!i_rst)) begin
        p_capture_event :
        assert (memo_capture_q == $past(
            !i_kill && ((state_q == ST_ALIGN && pow2_q) || (running_q && steps_left_q == '0))
        ));
        if ($past(done_q && memo_capture_q && !i_kill)) begin
          p_memo_write :
          assert (memo_valid_q && {memo_a_q, memo_b_q, memo_q_q, memo_r_q} == $past(
              {dividend_magnitude_q, d1_q, quotient_q, remainder_q}
          ));
        end else begin
          p_memo_hold : assert ($stable({memo_valid_q, memo_a_q, memo_b_q, memo_q_q, memo_r_q}));
        end
      end
      if (state_q == ST_PREP && is_memo_hit) begin
        p_memo_key : assert (memo_valid_q && {dividend_magnitude_q, d1_q} == {memo_a_q, memo_b_q});
      end
      if ($past(state_q == ST_PREP && is_memo_hit && !i_rst && !i_kill)) begin
        p_memo_read : assert (done_q && {quotient_q, remainder_q} == $past({memo_q_q, memo_r_q}));
      end
      if (state_q == ST_ALIGN || running_q) begin
        p_reduced : assert (remainder_q < d1_q);
      end
      if (state_q == ST_ALIGN && !pow2_q) begin
        p_align_reduced : assert (align_shifted[2*WIDTH-1:WIDTH] < d1_q);
      end
      if (state_q == ST_ALIGN && pow2_q) begin
        p_pow2_divisor : assert (d1_q == (WIDTH'(1) << f_pow2_shift));
        p_pow2_exact :
        assert (
            ((align_shifted[2*WIDTH-1:WIDTH] << f_pow2_shift) |
             (dividend_magnitude_q & remainder_q)) == dividend_magnitude_q &&
            (dividend_magnitude_q & remainder_q) < d1_q);
      end
      if (running_q) begin
        p_multiples :
        assert (
            d3_q == ({1'b0, d1_q, 1'b0} + {2'b0, d1_q}) &&
            d5_q == ({1'b0, d1_q, 2'b0} + {3'b0, d1_q}) &&
            d7_q == ({d1_q, 3'b0} - {3'b0, d1_q}) &&
            d9_q == ({1'b0, d1_q, 3'b0} + {4'b0, d1_q}) &&
            d11_q == ({1'b0, d1_q, 3'b0} + {3'b0, d1_q, 1'b0} + {4'b0, d1_q}) &&
            d13_q == ({1'b0, d1_q, 3'b0} + {2'b0, d1_q, 2'b0} + {4'b0, d1_q}) &&
            d15_q == ({d1_q, 4'b0} - {4'b0, d1_q}));
        p_division_step :
        assert (
            shifted ==
            ((WIDTH + 4)'(q_digit) * (WIDTH + 4)'(d1_q) + (WIDTH + 4)'(next_remainder)));
        p_next_reduced : assert (next_remainder < d1_q);
      end
      if ($past(i_rst)) begin
        p_reset_idle : assert (o_idle);
        p_reset_memo : assert (!memo_valid_q);
      end
      c_kill_prep : cover (state_q == ST_PREP && i_kill);
      c_kill_align : cover (state_q == ST_ALIGN && i_kill);
      c_kill_run : cover (running_q && i_kill);
      if (done_q && !i_kill && i_accept) begin
        c_long : cover (!word_q && !fast_exit_q && f_cycles == (CountWidth + 1)'(MaxRunSteps));
        c_short_quotient :
        cover (!word_q && !fast_exit_q && dividend_magnitude_q[WIDTH-1] && f_cycles == 1);
        c_overflow : cover (fast_exit_q && !word_q && overflow_q && !rem_q);
        c_word_overflow : cover (fast_exit_q && word_q && overflow_q && !rem_q);
        c_zero : cover (fast_exit_q && d1_q == 0 && !rem_q);
        c_div_by_one : cover (!fast_exit_q && d1_q == WIDTH'(1) && f_cycles == 0);
        c_equal :
        cover (!fast_exit_q && dividend_magnitude_q == d1_q && d1_q > WIDTH'(1) && f_cycles == 0);
        c_pow2_done : cover (f_pow2_align_q && !fast_exit_q && f_cycles == 0);
        c_memo_done : cover (f_memo_hit_q && !fast_exit_q && f_cycles == 0);
        c_remainder : cover (!fast_exit_q && rem_q && remainder_q != 0);
        c_negative_word : cover (!fast_exit_q && word_q && negate_q && o_result[WIDTH-1]);
        c_held_accept : cover ($past(!i_rst && done_q && !i_accept && !i_kill));
        c_reset_restart : cover (f_restarted && !fast_exit_q && f_cycles != '0);
      end
    end
  end
`endif

`ifndef DIVIDER_FORMAL_NO_REFERENCE
  function automatic logic [WIDTH-1:0] reference(
      input logic [WIDTH-1:0] a_in, input logic [WIDTH-1:0] b_in, input logic is_signed,
      input logic is_word, input logic is_rem);
    logic [WIDTH-1:0] a, b, q, r, result;
    begin
      a = a_in;
      b = b_in;
      if (is_word) begin
        a = {{HalfWidth{is_signed & a_in[HalfWidth-1]}}, a_in[HalfWidth-1:0]};
        b = {{HalfWidth{is_signed & b_in[HalfWidth-1]}}, b_in[HalfWidth-1:0]};
      end
      if (b == '0) begin
        q = '1;
        r = a;
      end else if (is_signed && a == {1'b1, {(WIDTH - 1) {1'b0}}} && b == '1) begin
        q = a;
        r = '0;
      end else if (is_signed) begin
        q = $signed(a) / $signed(b);
        r = $signed(a) % $signed(b);
      end else begin
        q = a / b;
        r = a % b;
      end
      result = is_rem ? r : q;
      if (is_word) result = {{HalfWidth{result[HalfWidth-1]}}, result[HalfWidth-1:0]};
      reference = result;
    end
  endfunction

  logic [WIDTH-1:0] f_expected;
  always @(posedge i_clk) begin
    if (o_idle && i_start)
      f_expected <= reference(i_dividend, i_divisor, i_is_signed, i_is_word, i_is_rem);
  end

  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst && done_q) assert (o_result == f_expected);
  end
`endif

  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      assert (!(running_q && done_q));
      if ($past(!i_rst)) begin
        // Only start may leave idle. Steps progress to done unless killed;
        // kill returns idle next cycle. Done and result must remain stable
        // until accept or kill.
        if ($past(o_idle && i_start && !i_kill)) assert (state_q == ST_PREP);
        if ($past(state_q == ST_PREP && !i_kill && is_prep_done)) assert (done_q);
        if ($past(state_q == ST_PREP && !i_kill && !is_prep_done)) assert (state_q == ST_ALIGN);
        if ($past(state_q == ST_ALIGN && !i_kill && pow2_q)) assert (done_q);
        if ($past(state_q == ST_ALIGN && !i_kill && !pow2_q)) assert (running_q);
        if ($past(running_q && steps_left_q != '0 && !i_kill)) assert (running_q);
        if ($past(running_q && steps_left_q == '0 && !i_kill)) assert (done_q);
        if ($past(o_idle && !i_start)) assert (o_idle);
        if ($past(i_kill)) assert (o_idle);
        if ($past(done_q && !i_accept && !i_kill)) assert (done_q && $stable(o_result));
        if ($past(done_q && i_accept && !i_kill)) assert (o_idle);
      end
      cover (done_q && f_word && o_result[WIDTH-1]);
      cover (done_q && !f_word && o_result == {1'b1, {(WIDTH - 1) {1'b0}}});
      cover (done_q && f_word && overflow_q && !rem_q);
      cover (state_q == ST_ALIGN && !i_kill && pow2_q);
      cover (state_q == ST_PREP && !i_kill && is_memo_hit);
    end
  end
`endif

endmodule : divider
