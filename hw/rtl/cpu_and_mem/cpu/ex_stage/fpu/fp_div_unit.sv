// Copyright (c) 2026 John Goodacre.

/*
  FDIV.H/S/D and FSQRT.H/S/D, one operation at a time.
  Division uses radix 16 (four quotient bits per cycle); square root uses
  radix 8 (three root bits per cycle), reusing mult[2] for the remaining
  radicand bits.

  The interface follows fp_engine: i_start is sampled while o_idle is high,
  i_half beside FDIV_S/FSQRT_S selects half precision, o_done pulses for one
  cycle with the result (single and half NaN-boxed) and flags, and i_kill
  returns the unit to idle on the next cycle.

  States (cycles after the start sample):
    UNPACK  classify; special results (NaN, infinity, zero, division by zero,
            negative square root) go straight to ROUND. Capture exponent
            difference (with bias) and leading zeros. Normal square roots
            initialize here and go to DIV or directly to POST for powers of 4.
    NORM    normalize subnormal significands (only with a subnormal operand)
    SETUP   for division: D = 2 * Mb and its multiples 2D..15D, remainder
            R = Ma, and power-of-2 divisor early-out straight to POST;
            for subnormal square root: leading root bit 1, initial remainder,
            radicand shift register, and exact power-of-4 early-out
            straight to POST.
    DIV     n steps of radix-16 division (n = 4 half, 7 single, 14 double) or
            radix-8 square root (n = 4 half, 8 single, 18 double), with
            registered zero-remainder early-out straight to POST.
    POST    normalize the quotient by one column, round and sticky bits,
            tininess, and the right shift of a subnormal result
    ROUND   round, pack, overflow, tininess after rounding, flags
    DONE    o_done
  Latency for normal operands (start sample to DONE):
    FDIV:  9 half, 12 single, 19 double (5 for power-of-2 divisor, 7+ for exact)
    FSQRT:  8 half, 12 single, 22 double (4 for exact power-of-4, 6+ for exact)
*/
module fp_div_unit (
    input logic i_clk,
    input logic i_rst_n,

    input logic                        i_start,
    input riscv_pkg::instr_op_e        i_op,
    input logic                        i_half = 1'b0,
    input logic                 [ 2:0] i_rm,
    input logic                 [63:0] i_src1,
    input logic                 [63:0] i_src2,
    input logic                        i_kill,

    output logic                        o_idle,
    output logic                        o_done,
    output logic                 [63:0] o_result,
    output riscv_pkg::fp_flags_t        o_flags
);

  typedef enum logic [2:0] {
    S_IDLE,
    S_UNPACK,
    S_NORM,
    S_SETUP,
    S_DIV,
    S_POST,
    S_ROUND,
    S_DONE
  } state_e;
  state_e state;

  localparam int unsigned RW = 59;  // remainder and multiple width (16R < 16D or 64R < 2^59)
  localparam int unsigned EW = 14;  // signed biased exponent

  // ===========================================================================
  // Operands sampled at start
  // ===========================================================================
  logic [63:0] a_q, b_q;
  logic is_d, is_h, is_sqrt, sign_q;
  logic [2:0] rm_q;

  // ===========================================================================
  // UNPACK
  // ===========================================================================
  logic box_a, box_b, sign_a, sign_b;
  logic [10:0] ea_f, eb_f;
  logic [51:0] fa, fb;
  always_comb begin
    box_a = &a_q[63:32] && (!is_h || &a_q[31:16]);
    box_b = &b_q[63:32] && (!is_h || &b_q[31:16]);
    if (is_d) begin
      sign_a = a_q[63];
      sign_b = b_q[63];
      ea_f   = a_q[62:52];
      eb_f   = b_q[62:52];
      fa     = a_q[51:0];
      fb     = b_q[51:0];
    end else if (is_h) begin
      sign_a = box_a && a_q[15];
      sign_b = box_b && b_q[15];
      ea_f   = box_a ? {6'b0, a_q[14:10]} : 11'h01F;
      eb_f   = box_b ? {6'b0, b_q[14:10]} : 11'h01F;
      fa     = box_a ? {a_q[9:0], 42'b0} : {1'b1, 51'b0};
      fb     = box_b ? {b_q[9:0], 42'b0} : {1'b1, 51'b0};
    end else begin
      sign_a = box_a && a_q[31];
      sign_b = box_b && b_q[31];
      ea_f   = box_a ? {3'b0, a_q[30:23]} : 11'h0FF;
      eb_f   = box_b ? {3'b0, b_q[30:23]} : 11'h0FF;
      fa     = box_a ? {a_q[22:0], 29'b0} : {1'b1, 51'b0};
      fb     = box_b ? {b_q[22:0], 29'b0} : {1'b1, 51'b0};
    end
  end

  logic [10:0] emax_f;
  assign emax_f = is_d ? 11'h7FF : (is_h ? 11'h01F : 11'h0FF);
  logic a_zero, b_zero, a_inf, b_inf, a_nan, b_nan, a_snan, b_snan, a_sub, b_sub;
  assign a_zero = (ea_f == '0) && (fa == '0);
  assign b_zero = (eb_f == '0) && (fb == '0);
  assign a_sub  = (ea_f == '0) && (fa != '0);
  assign b_sub  = (eb_f == '0) && (fb != '0);
  assign a_inf  = (ea_f == emax_f) && (fa == '0);
  assign b_inf  = (eb_f == emax_f) && (fb == '0);
  assign a_nan  = (ea_f == emax_f) && (fa != '0);
  assign b_nan  = (eb_f == emax_f) && (fb != '0);
  assign a_snan = a_nan && !fa[51];
  assign b_snan = b_nan && !fb[51];

  logic [52:0] ma_raw, mb_raw;
  assign ma_raw = {ea_f != '0, fa};
  assign mb_raw = {eb_f != '0, fb};

  // Encode the leading one within each byte in parallel with byte priority.
  function automatic logic [5:0] leading_zeros(input logic [52:0] m);
    logic [55:0] padded;
    logic [ 2:0] offset;
    padded = {m, 3'b0};
    leading_zeros = '0;
    for (int i = 0; i < 7; i++) begin
      offset = '0;
      for (int j = 0; j < 8; j++) if (padded[8*i+j]) offset = 3'(7 - j);
      if (|padded[8*i+:8]) leading_zeros = {3'(6 - i), offset};
    end
  endfunction

  logic [5:0] lz_a, lz_b;
  assign lz_a = leading_zeros(ma_raw);
  assign lz_b = leading_zeros(mb_raw);

  // Normal and subnormal operands use max(exponent field, 1). Special
  // results bypass the quotient exponent.
  logic [10:0] ea_base, eb_base;
  assign ea_base = (ea_f == '0) ? 11'd1 : ea_f;
  assign eb_base = (eb_f == '0) ? 11'd1 : eb_f;

  logic [EW-1:0] bias_ew;
  assign bias_ew = is_d ? EW'(1023) : (is_h ? EW'(15) : EW'(127));

  // Special results (square root ignores b).
  logic sp_nan, sp_nv, sp_dz, sp_inf, sp_zero, special, need_norm;
  assign sp_nan = is_sqrt ? (a_nan || (sign_a && !a_zero)) :
      (a_nan || b_nan || (a_zero && b_zero) || (a_inf && b_inf));
  assign sp_nv = is_sqrt ? (a_snan || (!a_nan && sign_a && !a_zero)) :
      (a_snan || b_snan || (a_zero && b_zero) || (a_inf && b_inf));
  assign sp_dz = !is_sqrt && !sp_nan && b_zero && !a_inf;
  assign sp_inf = is_sqrt ? (!a_nan && !sign_a && a_inf) : (!sp_nan && (a_inf || b_zero));
  assign sp_zero = is_sqrt ? (!a_nan && a_zero) : (!sp_nan && !sp_inf && (a_zero || b_inf));
  // Route special operands independently of the result and flag priority.
  assign special = a_zero || (ea_f == emax_f) || (is_sqrt ? sign_a : (b_zero || (eb_f == emax_f)));
  assign need_norm = is_sqrt ? a_sub : (a_sub || b_sub);

  // ===========================================================================
  // Datapath registers
  // ===========================================================================
  logic [52:0] ma, mb;
  logic [5:0] lza_q, lzb_q;
  logic signed [EW-1:0] exp_diff_q;
  logic signed [EW-1:0] eq;
  logic [RW-1:0] rem;
  logic [RW-1:0] mult[1:15];  // FDIV: m * D (D = 2*Mb); FSQRT: [2]=rad_shift
  logic [55:0] quo;
  logic [4:0] steps;
  logic sp_nan_q, sp_nv_q, sp_dz_q, sp_inf_q, sp_zero_q;

  // ===========================================================================
  // SETUP helpers: exponent sum, early-out predicates, initial radicand
  // ===========================================================================
  logic signed [EW-1:0] sqrt_base, sqrt_esum, div_eq;
  logic [52:0] sqrt_ma;
  logic sqrt_odd;
  logic [53:0] sqrt_rad_init;
  logic pow2_div_hit, pow4_sqrt_hit, setup_fast_exit;

  // sqrt_esum = ea_unbiased + 2*bias, so LSB matches ea_unbiased[0] and
  // (sqrt_esum >>> 1) == (ea_unbiased >>> 1) + bias.
  assign sqrt_base       = $signed(EW'(ea_base)) + $signed(bias_ew);
  assign sqrt_esum       = state == S_UNPACK ? sqrt_base : exp_diff_q - $signed(EW'(lza_q));
  assign sqrt_ma         = state == S_UNPACK ? ma_raw : ma;
  assign sqrt_odd        = sqrt_esum[0];
  assign sqrt_rad_init   = sqrt_odd ? {sqrt_ma, 1'b0} : {1'b0, sqrt_ma};
  assign div_eq          = exp_diff_q + $signed(EW'(lzb_q)) - $signed(EW'(lza_q));
  assign pow2_div_hit    = !is_sqrt && (mb[51:0] == 52'b0);
  assign pow4_sqrt_hit   = is_sqrt && !sqrt_odd && (sqrt_ma[51:0] == 52'b0);
  assign setup_fast_exit = pow2_div_hit || pow4_sqrt_hit;

  // ===========================================================================
  // DIV / SQRT step: parallel radix-16 divide and radix-8 square-root paths
  // ===========================================================================
  // Radix-16 divide trials: all fifteen multiples in parallel.
  logic [RW-1:0] rem16;
  logic [  RW:0] trial        [16];
  logic [  15:1] nonneg;
  logic [   3:0] digit;
  logic [RW-1:0] div_rem_next;

  assign rem16    = {rem[RW-5:0], 4'b0};
  // A zero quotient digit keeps the entire shifted remainder.
  assign trial[0] = {1'b0, rem16};
  for (genvar m = 1; m < 16; m++) begin : gen_trial
    assign trial[m]  = {1'b0, rem16} - {1'b0, mult[m]};
    assign nonneg[m] = !trial[m][RW];
  end

  always_comb begin
    digit = '0;
    for (int m = 1; m < 16; m++) digit = digit + 4'(nonneg[m]);
  end
  assign div_rem_next = trial[digit][RW-1:0];

  // Append six radicand bits and choose the largest d for which
  // (8Q + d)^2 - (8Q)^2 = 16Q*d + d^2 fits. Before the last step Q has
  // at most 52 bits and R <= 2Q, so 64R plus six bits fits in RW.
  // Keep these trials separate from the divisor multiples and subtractors.
  logic [51:0] sqrt_rad;
  logic [RW:0] sqrt_rem64, q16;
  logic [RW:0] sqrt_trial[8];
  logic [7:1] sqrt_nonneg;
  logic [2:0] d_sqrt;
  logic [RW-1:0] sqrt_rem_next;

  assign sqrt_rad = mult[2][51:0];
  assign sqrt_rem64 = {1'b0, rem[52:0], sqrt_rad[51:46]};
  assign q16 = {4'b0, quo[51:0], 4'b0};
  assign sqrt_trial[0] = sqrt_rem64;
  assign sqrt_trial[1] = sqrt_rem64 - (q16 | 60'd1);
  assign sqrt_trial[2] = sqrt_rem64 - ((q16 << 1) | 60'd4);
  assign sqrt_trial[3] = sqrt_rem64 - ((q16 << 1) | 60'd9) - q16;
  assign sqrt_trial[4] = sqrt_rem64 - ((q16 << 2) | 60'd16);
  assign sqrt_trial[5] = sqrt_rem64 - ((q16 << 2) | 60'd25) - q16;
  assign sqrt_trial[6] = sqrt_rem64 - ((q16 << 2) | 60'd36) - (q16 << 1);
  assign sqrt_trial[7] = sqrt_rem64 - ((q16 << 3) | 60'd49) + q16;
  for (genvar k = 1; k < 8; k++) begin : gen_sqrt_trial
    assign sqrt_nonneg[k] = !sqrt_trial[k][RW];
  end
  // The nonnegative trials form a thermometer code.
  assign d_sqrt[2] = sqrt_nonneg[4];
  assign d_sqrt[1] = sqrt_nonneg[2] ^ sqrt_nonneg[4] ^ sqrt_nonneg[6];
  assign d_sqrt[0] = ^sqrt_nonneg;
  assign sqrt_rem_next = sqrt_trial[d_sqrt][RW-1:0];

  // Registered zero-remainder early-out and single-cycle alignment shift.
  logic rem_zero_exit;
  assign rem_zero_exit = (rem == '0) && (!is_sqrt || (sqrt_rad == 52'b0));

  logic [5:0] shift_rem;
  assign shift_rem = is_sqrt ?
      ({steps, 1'b0} + 6'(steps) + (is_d ? 6'd1 : (is_h ? 6'd15 : 6'd3))) :
      (is_h ? ({steps[3:0], 2'b0} + 6'd12) : {steps[3:0], 2'b0});

  // ===========================================================================
  // POST: normalize the quotient, round bits, tininess, subnormal shift
  // ===========================================================================
  // Q = floor(Ma * 16^n / (2 Mb)): quo[55:0] (double) or quo[27:0] (single).
  // Q / 16^n lies in (1/4, 1), so its top bit or the next one is set.
  logic rem_nz;
  assign rem_nz = (rem != '0);

  logic top;
  logic [52:0] m_full;  // significand at full precision (single in [52:29])
  logic rnd_full, stk_full;
  logic signed [EW-1:0] e_full;
  always_comb begin
    if (is_d) begin
      top      = quo[55];
      m_full   = top ? quo[55:3] : quo[54:2];
      rnd_full = top ? quo[2] : quo[1];
      stk_full = (top ? |quo[1:0] : quo[0]) || rem_nz;
    end else begin
      top      = quo[27];
      m_full   = {(top ? quo[27:4] : quo[26:3]), 29'b0};
      rnd_full = top ? quo[3] : quo[2];
      stk_full = (top ? |quo[2:0] : |quo[1:0]) || rem_nz;
    end
    e_full = top ? eq : eq - EW'(1);
  end

  function automatic logic round_up(input logic [2:0] rm, input logic sign, input logic lsb,
                                    input logic rnd, input logic stk);
    case (rm)
      riscv_pkg::FRM_RNE: round_up = rnd && (stk || lsb);
      riscv_pkg::FRM_RTZ: round_up = 1'b0;
      riscv_pkg::FRM_RDN: round_up = sign && (rnd || stk);
      riscv_pkg::FRM_RUP: round_up = !sign && (rnd || stk);
      riscv_pkg::FRM_RMM: round_up = rnd;
      default: round_up = 1'b0;
    endcase
  endfunction

  // Tininess after rounding: below emin unless the quotient sits one binade
  // below and rounds up to 2^emin at full precision.
  logic full_ones, full_lsb, tiny;
  assign full_ones = is_d ? (&m_full[52:0]) : (&m_full[52:29]);
  assign full_lsb = is_d ? m_full[0] : m_full[29];
  assign tiny = (e_full < EW'(1)) && !((e_full == EW'(0)) && full_ones && round_up(
      rm_q, sign_q, full_lsb, rnd_full, stk_full
  ));

  // Subnormal result: shift {significand, round} right by 1 - e_full and
  // fold the bits shifted out into sticky.
  logic [6:0] dn_shift;
  logic [54:0] dn_in, dn_out;
  logic dn_lost;
  always_comb begin
    if (e_full >= EW'(1)) dn_shift = '0;
    else if (e_full < $signed(-(EW'(60)))) dn_shift = 7'd61;
    else dn_shift = 7'(EW'(1) - e_full);
    dn_in   = is_d ? {m_full, rnd_full, 1'b0} : {m_full[52:29], rnd_full, 30'b0};
    dn_out  = (dn_shift >= 7'd55) ? '0 : (dn_in >> dn_shift);
    dn_lost = 1'b0;
    for (int i = 0; i < 55; i++) if ((7'(i) < dn_shift) && dn_in[i]) dn_lost = 1'b1;
  end

  // ===========================================================================
  // ROUND (from the POST registers)
  // ===========================================================================
  logic [52:0] r_m;  // significand after the subnormal shift (single in [52:29])
  logic r_rnd, r_stk, r_tiny;
  logic signed [EW-1:0] r_e;  // biased exponent, 1 for a subnormal result

  logic inc;
  assign inc = round_up(rm_q, sign_q, is_d ? r_m[0] : r_m[29], r_rnd, r_stk);

  // {exponent field before the hidden bit, fraction} + hidden + increment.
  logic [EW-1:0] ebase;
  logic [EW+52-1:0] pack_d;
  logic [EW+23-1:0] pack_s;
  assign ebase  = r_e - EW'(1);
  assign pack_d = {ebase, r_m[51:0]} + ((EW + 52)'(r_m[52]) << 52) + (EW + 52)'(inc);
  assign pack_s = {ebase, r_m[51:29]} + ((EW + 23)'(r_m[52]) << 23) + (EW + 23)'(inc);

  logic of, nx;
  assign of = is_d ? (pack_d[EW+52-1:52] >= EW'(2047)) : (pack_s[EW+23-1:23] >= EW'(255));
  assign nx = r_rnd || r_stk;

  // Half precision: significand in r_m[52:42], round bit r_m[41].
  logic h_rnd, h_stk, h_inc, h_of, h_nx, h_tiny;
  logic [EW+10-1:0] pack_h;
  assign h_rnd = r_m[41];
  assign h_stk = (|r_m[40:29]) || r_rnd || r_stk;
  assign h_inc = round_up(rm_q, sign_q, r_m[42], h_rnd, h_stk);
  assign pack_h = {ebase, r_m[51:42]} + ((EW + 10)'(r_m[52]) << 10) + (EW + 10)'(h_inc);
  assign h_of = pack_h[EW+10-1:10] >= EW'(31);
  assign h_nx = h_rnd || h_stk;
  // A quotient one binade below 2^emin was shifted by one place, so its leading
  // one is r_m[51] and its full-precision round bit r_m[40].
  assign h_tiny = !r_m[52] && !((&r_m[51:41]) && round_up(
      rm_q, sign_q, 1'b1, r_m[40], (|r_m[39:29]) || r_rnd || r_stk
  ));

  logic of_to_max;
  always_comb begin
    case (rm_q)
      riscv_pkg::FRM_RTZ: of_to_max = 1'b1;
      riscv_pkg::FRM_RDN: of_to_max = !sign_q;
      riscv_pkg::FRM_RUP: of_to_max = sign_q;
      default: of_to_max = 1'b0;
    endcase
  end

  logic [63:0] round_result;
  riscv_pkg::fp_flags_t round_flags;
  always_comb begin
    round_flags = '0;
    if (sp_nan_q) begin
      round_result = is_d ? riscv_pkg::FpCanonicalNan64 :
          {32'hFFFF_FFFF, riscv_pkg::FpCanonicalNan};
      round_flags.nv = sp_nv_q;
    end else if (sp_inf_q) begin
      round_result   = is_d ? {sign_q, 11'h7FF, 52'b0} : {32'hFFFF_FFFF, sign_q, 8'hFF, 23'b0};
      round_flags.dz = sp_dz_q;
    end else if (sp_zero_q) begin
      round_result = is_d ? {sign_q, 63'b0} : {32'hFFFF_FFFF, sign_q, 31'b0};
    end else if (of) begin
      round_flags.of = 1'b1;
      round_flags.nx = 1'b1;
      if (is_d) round_result = of_to_max ? {sign_q, 11'h7FE, {52{1'b1}}} : {sign_q, 11'h7FF, 52'b0};
      else
        round_result = of_to_max ? {32'hFFFF_FFFF, sign_q, 8'hFE, {23{1'b1}}} :
            {32'hFFFF_FFFF, sign_q, 8'hFF, 23'b0};
    end else begin
      round_flags.nx = nx;
      round_flags.uf = r_tiny && nx;
      round_result   = is_d ? {sign_q, pack_d[62:0]} : {32'hFFFF_FFFF, sign_q, pack_s[30:0]};
    end
    if (is_h) begin
      round_result[63:16] = '1;
      if (sp_nan_q) round_result[15:0] = 16'h7E00;
      else if (sp_inf_q) round_result[15:0] = {sign_q, 15'h7C00};
      else if (sp_zero_q) round_result[15:0] = {sign_q, 15'h0000};
      else if (h_of) round_result[15:0] = {sign_q, of_to_max ? 15'h7BFF : 15'h7C00};
      else round_result[15:0] = {sign_q, pack_h[14:0]};
      if (!(sp_nan_q || sp_inf_q || sp_zero_q)) begin
        round_flags.of = h_of;
        round_flags.nx = h_of || h_nx;
        round_flags.uf = h_tiny && h_nx;
      end
    end
  end

  logic [RW-1:0] d1, d2, d4, d8;
  assign d1 = RW'({mb, 1'b0});
  assign d2 = d1 << 1;
  assign d4 = d1 << 2;
  assign d8 = d1 << 3;

  // ===========================================================================
  // Sequencer
  // ===========================================================================
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      state <= S_IDLE;
    end else if (i_kill) begin
      state <= S_IDLE;
    end else begin
      case (state)
        S_IDLE:  if (i_start) state <= S_UNPACK;
        S_UNPACK: begin
          if (special) state <= S_ROUND;
          else if (need_norm) state <= S_NORM;
          else if (is_sqrt) state <= pow4_sqrt_hit ? S_POST : S_DIV;
          else state <= S_SETUP;
        end
        S_NORM:  state <= S_SETUP;
        S_SETUP: state <= setup_fast_exit ? S_POST : S_DIV;
        S_DIV:   if (rem_zero_exit || (steps == 5'd1)) state <= S_POST;
        S_POST:  state <= S_ROUND;
        S_ROUND: state <= S_DONE;
        default: state <= S_IDLE;  // S_DONE
      endcase
    end
  end

  always_ff @(posedge i_clk) begin
    case (state)
      S_IDLE: begin
        a_q     <= i_src1;
        b_q     <= i_src2;
        is_d    <= (i_op == riscv_pkg::FDIV_D) || (i_op == riscv_pkg::FSQRT_D);
        is_h    <= i_half && (i_op != riscv_pkg::FDIV_D) && (i_op != riscv_pkg::FSQRT_D);
        is_sqrt <= (i_op == riscv_pkg::FSQRT_S) || (i_op == riscv_pkg::FSQRT_D);
        rm_q    <= i_rm;
      end
      S_UNPACK: begin
        ma <= ma_raw;
        mb <= mb_raw;
        lza_q <= lz_a;
        lzb_q <= lz_b;
        exp_diff_q <= is_sqrt ? sqrt_base : ($signed(
            EW'(ea_base)
        ) - $signed(
            EW'(eb_base)
        ) + $signed(
            bias_ew
        ));
        sp_nan_q <= sp_nan;
        sp_nv_q <= sp_nv;
        sp_dz_q <= sp_dz;
        sp_inf_q <= sp_inf;
        sp_zero_q <= sp_zero;
        sign_q <= is_sqrt ? sign_a : (sign_a ^ sign_b);
      end
      S_NORM: begin
        ma <= ma << lza_q;
        mb <= mb << lzb_q;
      end
      S_SETUP: begin
        // D = 2 Mb; one level of three-input adds forms every multiple.
        mult[1] <= d1;
        if (!is_sqrt) mult[2] <= d2;
        mult[3]  <= d2 + d1;
        mult[4]  <= d4;
        mult[5]  <= d4 + d1;
        mult[6]  <= d4 + d2;
        mult[7]  <= d4 + d2 + d1;
        mult[8]  <= d8;
        mult[9]  <= d8 + d1;
        mult[10] <= d8 + d2;
        mult[11] <= d8 + d2 + d1;
        mult[12] <= d8 + d4;
        mult[13] <= d8 + d4 + d1;
        mult[14] <= d8 + d4 + d2;
        mult[15] <= (d8 << 1) - d1;
        if (pow2_div_hit) begin
          eq  <= div_eq;
          rem <= '0;
          quo <= is_d ? {ma, 3'b0} : {28'b0, ma[52:29], 4'b0};
        end else if (!is_sqrt) begin
          eq    <= div_eq;
          rem   <= RW'(ma);
          quo   <= '0;
          steps <= is_d ? 5'd14 : (is_h ? 5'd4 : 5'd7);
        end
      end
      S_DIV: begin
        if (rem_zero_exit) begin
          quo <= quo << shift_rem;
        end else begin
          rem   <= is_sqrt ? sqrt_rem_next : div_rem_next;
          steps <= steps - 5'd1;
          if (is_sqrt) begin
            mult[2] <= {7'b0, sqrt_rad[45:0], 6'b0};
            // Align the leading one to bit 55 (D) or bit 27 (H/S).
            if (steps == 5'd1) begin
              if (is_d) quo <= {quo[51:0], d_sqrt, 1'b0};
              else if (is_h) quo <= {28'b0, quo[9:0], d_sqrt, 15'b0};
              else quo <= {28'b0, quo[21:0], d_sqrt, 3'b0};
            end else begin
              quo <= {quo[52:0], d_sqrt};
            end
          end else begin
            if ((steps == 5'd1) && is_h) quo <= {28'b0, quo[11:0], digit, 12'b0};
            else quo <= {quo[51:0], digit};
          end
        end
      end
      default: ;
    endcase

    // Subnormal roots replace the provisional seed after normalization.
    if (is_sqrt && (state == S_UNPACK || state == S_SETUP)) begin
      eq <= sqrt_esum >>> 1;
      mult[2] <= {7'b0, sqrt_rad_init[51:0]};
      steps <= is_d ? 5'd18 : (is_h ? 5'd4 : 5'd8);
      if (pow4_sqrt_hit) begin
        rem <= '0;
        quo <= is_d ? 56'h8000_0000_0000_00 : 56'h0000_0008_0000_00;
      end else begin
        rem <= {57'b0, sqrt_rad_init[53:52] - 2'd1};
        quo <= 56'd1;
      end
    end
  end

  // POST registers and the result register.
  always_ff @(posedge i_clk) begin
    if (state == S_POST) begin
      r_m    <= is_d ? dn_out[54:2] : {dn_out[54:31], 29'b0};
      r_rnd  <= is_d ? dn_out[1] : dn_out[30];
      r_stk  <= dn_lost || stk_full || (is_d ? dn_out[0] : (|dn_out[29:0]));
      r_tiny <= tiny;
      r_e    <= (e_full >= EW'(1)) ? e_full : EW'(1);
    end
    if (state == S_ROUND) begin
      o_result <= round_result;
      o_flags  <= round_flags;
    end
  end

  assign o_idle = (state == S_IDLE);
  assign o_done = (state == S_DONE);

`ifndef SYNTHESIS
`ifndef FORMAL
  // Check the incoming digit before the trial paths slice Q and R.
  // For a root prefix Q, the next square is 2Q + 1 above Q squared.
  logic reset_seen_q;
  initial reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) reset_seen_q <= 1'b1;
    else if (reset_seen_q && !i_kill && state == S_DIV) begin
      if (is_sqrt) begin
        p_root_prefix : assert (quo[55:52] == '0);
        p_root_residual : assert (rem <= {6'b0, quo[51:0], 1'b0});
        p_root_digit : assert (sqrt_rem_next <= {3'b0, quo[51:0], d_sqrt, 1'b0});
      end else begin
        p_div_residual : assert (rem < mult[1] && rem[58:54] == '0);
        p_div_digit : assert (div_rem_next < mult[1]);
      end
    end
  end
`endif
`endif

endmodule : fp_div_unit
