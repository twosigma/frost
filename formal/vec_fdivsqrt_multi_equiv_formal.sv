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

// The unit can accept a request on the edge that samples its valid result.
// Prove exact IEEE-754 + fflags
// equivalence, variable-latency early-out schedules (3-cycle special, 7-cycle
// power-of-2/power-of-4, exact-remainder ITER exit, 13/20/34 max), per-format
// ready prediction, and reset handling via a multiplier-free radix-4 algebraic
// digit-certificate invariant plus an independent 65-bit IEEE-754 rounding oracle.
module vec_fdivsqrt_multi_equiv_formal #(
    parameter int FMT = 0,
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_sqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b
);
  logic seen = 0, killed = 0, restarted = 0;
  logic [3:0] ready, prediction, idle, next_idle;
  logic [63:0] result;
  logic [ 4:0] flags;
  logic valid, operation;
  logic [1:0] fmt, owner;
  logic [2:0] rm_q;
  logic [63:0] a_in, b_in;
  logic [2:0] g_state;
  logic [4:0] g_cnt;
  logic g_early, g_valid_q;

  wire pending = (g_state != 3'd0) || g_valid_q;

  vec_fdivsqrt_multi dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_fmt,
      .i_sqrt,
      .i_rm,
      .i_a,
      .i_b,
      .o_valid(valid),
      .o_fmt(fmt),
      .o_result(result),
      .o_flags(flags),
      .o_ready(ready),
      .o_ready_next(prediction)
  );

  assign idle[0] = 1'b0;
  assign next_idle[0] = 1'b0;
  for (genvar f = 1; f <= 3; f++) begin : g_idle
    assign idle[f] = (g_state == 3'd0) || (owner != f[1:0]);
    assign next_idle[f] = idle[f] ? !(i_valid && (i_fmt == f[1:0])) : (g_state == 3'd7);
  end

  // Independent 65-bit IEEE-754 rounding helper (binary point at bit 64).
  function automatic logic [64:0] oracle_round(input logic [64:0] v, input integer shift,
                                               input logic tail, input logic neg,
                                               input logic [2:0] mode);
    logic [64:0] m;
    logic guard_bit, below;
    m = (shift >= 65) ? 65'd0 : (v >> shift);
    guard_bit = (shift <= 65) && (shift > 0) && v[shift-1];
    below = tail || ((shift > 1) && ((shift >= 66) ? (|v) : |(v & ((65'd1 << (shift - 1)) - 1))));
    case (mode)
      3'd0:    oracle_round = m + 65'(guard_bit && (below || m[0]));
      3'd2:    oracle_round = m + 65'(neg && (guard_bit || below));
      3'd3:    oracle_round = m + 65'(!neg && (guard_bit || below));
      3'd4:    oracle_round = m + 65'(guard_bit);
      default: oracle_round = m;
    endcase
  endfunction

  // Ghost radix-4 recurrence registers shared across formats.
  logic [53:0] g_q;
  logic [56:0] g_rem;
  logic [53:0] g_rad;

  // Per-format independent oracle wires muxed by owner.
  logic [3:1] sp_hit_f;
  logic [3:1][4:0] sp_flags_f;
  logic [3:1][63:0] sp_val_f;
  logic [3:1] res_sign_f;
  logic [3:1][52:0] raw_sig_a_f, raw_sig_b_f, ma_f, mb_f;
  logic signed [14:0] raw_exp_a_f[1:3], raw_exp_b_f[1:3], ea_f[1:3], eb_f[1:3];
  logic signed [14:0] exp_res_f[1:3], ec_f[1:3];
  logic [3:1][5:0] lz_a_f, lz_b_f;
  logic [3:1][53:0] rad_init_f;
  logic [3:1][56:0] div_rem_init_f, div_d1_f;
  logic [3:1][63:0] oracle_res_f;
  logic [3:1][ 4:0] oracle_flags_f;
  logic [3:1] oracle_tiny_f, oracle_nx_f;
  logic [3:1][53:0] oracle_mant_f;
  logic [3:1][53:0] exp_win_top_f;
  logic [3:1] exp_below_guard_f;

  for (genvar f = 1; f <= 3; f++) begin : g_fmt
    localparam int W = 8 << f;
    localparam int E = (f == 1) ? 5 : (f == 2) ? 8 : 11;
    localparam int F = W - 1 - E;
    localparam int P = F + 1;
    localparam int Bias = (1 << (E - 1)) - 1;
    localparam int Emin = 1 - Bias;
    localparam int Steps = (f == 1) ? 6 : (f == 2) ? 13 : 27;
    localparam int TopBit = (f == 1) ? 11 : (f == 2) ? 25 : 53;
    localparam logic [W-1:0] Inf = {1'b0, {E{1'b1}}, {F{1'b0}}};
    localparam logic [W-1:0] Qnan = Inf | (W'(1) << (F - 1));

    if (COVER_MODE) begin : g_examples
      localparam logic [W-1:0] One = W'(Bias) << F;
      localparam logic [W-1:0] Two = W'(Bias + 1) << F;
      localparam logic [W-1:0] Four = W'(Bias + 2) << F;
      localparam logic [W-1:0] HalfUnit = W'(1) << (F - 1);
      localparam logic [W-1:0] MaxFinite = (W'(2 * Bias + 1) << F) - 1;
      localparam logic [W-1:0] MinNormal = W'(1) << F;
      wire [W-1:0] x = i_a[W-1:0];
      wire [W-1:0] y = i_b[W-1:0];
      always @(posedge i_clk)
        if (!i_rst && i_valid && (i_fmt == f[1:0])) begin
          assume (i_rm == 3'd0);
          assume ((x == 0 && y == 0) || (x == One && y == 0) ||
                  (x == MaxFinite && y == 1) || (x == 1 && y == MaxFinite) ||
                  (x == One && y == One) || (x == One && y == One + HalfUnit) ||
                  (x == One + HalfUnit && y == One) ||
                  (x == One + HalfUnit && y == One + HalfUnit) ||
                  (x == Four && y == One) ||
                  (x == Two + (W'(1) << (F - 3)) && y == One) ||
                  (x == 2 * MinNormal - 1 && y == Two));
        end
    end

    wire [W-1:0] ax = a_in[W-1:0];
    wire [W-1:0] bx = b_in[W-1:0];
    wire sa = ax[W-1];
    wire sb = bx[W-1];
    wire [E-1:0] aef = ax[F+:E];
    wire [E-1:0] bef = bx[F+:E];
    wire [F-1:0] afr = ax[F-1:0];
    wire [F-1:0] bfr = bx[F-1:0];
    wire az = (aef == '0) && (afr == '0);
    wire bz = (bef == '0) && (bfr == '0);
    wire ai = (aef == '1) && (afr == '0);
    wire bi = (bef == '1) && (bfr == '0);
    wire an = (aef == '1) && (afr != '0);
    wire bn = (bef == '1) && (bfr != '0);
    wire asn = an && !afr[F-1];
    wire bsn = bn && !bfr[F-1];

    assign res_sign_f[f] = operation ? sa : (sa ^ sb);

    logic sp_h;
    logic [4:0] sp_fl;
    logic [W-1:0] sp_v;
    always_comb begin
      sp_h  = 1'b1;
      sp_fl = 5'd0;
      sp_v  = Qnan;
      if (operation) begin
        if (an) sp_fl[4] = asn;
        else if (az) sp_v = {sa, {(W - 1) {1'b0}}};
        else if (sa) sp_fl[4] = 1'b1;
        else if (ai) sp_v = Inf;
        else sp_h = 1'b0;
      end else begin
        if (an || bn) sp_fl[4] = asn || bsn;
        else if ((ai && bi) || (az && bz)) sp_fl[4] = 1'b1;
        else if (ai || bz) begin
          sp_v = {res_sign_f[f], {E{1'b1}}, {F{1'b0}}};
          sp_fl[3] = bz && !ai;
        end else if (az || bi) sp_v = {res_sign_f[f], {(W - 1) {1'b0}}};
        else sp_h = 1'b0;
      end
    end
    assign sp_hit_f[f]   = sp_h;
    assign sp_flags_f[f] = sp_fl;
    assign sp_val_f[f]   = 64'(sp_v);

    localparam logic signed [14:0] BiasS = 15'(Bias);
    localparam logic signed [14:0] EminS = 15'sd1 - BiasS;
    localparam logic signed [14:0] TwoBiasS = 15'(2 * Bias);
    localparam logic signed [14:0] PadMaxS = 15'(P + 2);
    // Independent bit-scan normalizer (does not share RTL lz_blocks/lz_total).
    wire [52:0] raw_a = {|aef, afr, {(52 - F) {1'b0}}};
    wire [52:0] raw_b = {|bef, bfr, {(52 - F) {1'b0}}};
    assign raw_sig_a_f[f] = raw_a;
    assign raw_sig_b_f[f] = raw_b;
    assign raw_exp_a_f[f] = ((aef == '0) ? 15'sd1 : $signed({{(15 - E) {1'b0}}, aef})) - BiasS;
    assign raw_exp_b_f[f] = ((bef == '0) ? 15'sd1 : $signed({{(15 - E) {1'b0}}, bef})) - BiasS;

    logic [5:0] lza, lzb;
    always_comb begin
      lza = 6'd0;
      lzb = 6'd0;
      for (int i = 0; i <= 52; i++) begin
        if (raw_a[i]) lza = 6'(52 - i);
        if (raw_b[i]) lzb = 6'(52 - i);
      end
    end
    assign lz_a_f[f] = lza;
    assign lz_b_f[f] = lzb;
    assign ma_f[f]   = raw_a << lza;
    assign mb_f[f]   = raw_b << lzb;
    assign ea_f[f]   = raw_exp_a_f[f] - $signed({9'b0, lza});
    assign eb_f[f]   = raw_exp_b_f[f] - $signed({9'b0, lzb});

    wire signed [14:0] e_even = ea_f[f][0] ? (ea_f[f] - 15'sd1) : ea_f[f];
    wire signed [14:0] sqrt_e = e_even >>> 1;
    wire signed [14:0] div_e = (ma_f[f] < mb_f[f]) ?
        (ea_f[f] - eb_f[f] - 15'sd1) : (ea_f[f] - eb_f[f]);
    assign exp_res_f[f] = operation ? sqrt_e : div_e;
    assign rad_init_f[f] = ea_f[f][0] ? {ma_f[f], 1'b0} : {1'b0, ma_f[f]};
    assign div_rem_init_f[f] = (ma_f[f] < mb_f[f]) ? {3'b0, ma_f[f], 1'b0} : {4'b0, ma_f[f]};
    assign div_d1_f[f] = {3'b0, mb_f[f], 1'b0};

    // Independent 65-bit IEEE-754 rounding oracle on (g_q, g_rem).
    // For FP32, feed ALL 26 bits g_q[25:0] << 39 directly so the proof
    // independently verifies folding q[0] into xsticky in POST!
    wire [64:0] digits = (f == 1) ? {g_q[11:0], 53'b0} :
                         (f == 2) ? {g_q[25:0], 39'b0} : {g_q[53:0], 11'b0};
    wire residue = (g_rem != 57'd0);
    wire signed [14:0] ec = (exp_res_f[f] < EminS) ? EminS : exp_res_f[f];
    assign ec_f[f] = ec;
    wire signed [14:0] pad_raw = ec - exp_res_f[f];
    wire [5:0] pad_c = (pad_raw > PadMaxS) ? 6'(P + 2) : pad_raw[5:0];
    wire [6:0] s_full = 7'(64 - F);
    wire [6:0] s_sub = s_full + {1'b0, pad_c};
    wire [64:0] prec_m = oracle_round(digits, int'(s_full), residue, res_sign_f[f], rm_q);
    wire [64:0] sub_m = oracle_round(digits, int'(s_sub), residue, res_sign_f[f], rm_q);
    wire tiny_o = (exp_res_f[f] + (prec_m[P] ? 15'sd1 : 15'sd0)) < EminS;
    wire nx_o = residue || ((s_sub >= 7'd65) ? (|digits) : |(digits & ((65'd1 << s_sub) - 65'd1)));
    assign oracle_tiny_f[f] = tiny_o;
    assign oracle_nx_f[f]   = nx_o;
    assign oracle_mant_f[f] = sub_m[53:0];

    // Expected shifted {sig[P-1:0], guard} and sticky-below-guard at ROUND.
    wire [64:0] shifted_d = (s_sub >= 7'd65) ? 65'd0 : (digits >> s_sub);
    wire g_bit = (s_sub <= 7'd65) && (s_sub > 7'd0) && digits[s_sub-7'd1];
    wire below_g = residue ||
        ((s_sub > 7'd1) && ((s_sub >= 7'd66) ? (|digits) :
                            |(digits & ((65'd1 << (s_sub - 7'd1)) - 65'd1))));
    assign exp_win_top_f[f] = {shifted_d[52:0], g_bit};
    assign exp_below_guard_f[f] = below_g;

    wire signed [14:0] biased_o = sub_m[P] ? (ec + BiasS + 15'sd1) :
                                  sub_m[F] ? (ec + BiasS) : 15'sd0;
    wire ovf_o = biased_o > TwoBiasS;
    wire finite_ovf = (rm_q == 3'd1) || (rm_q == 3'd2 && !res_sign_f[f]) ||
                      (rm_q == 3'd3 && res_sign_f[f]);
    wire [W-1:0] norm_res = ovf_o ?
        ((Inf - W'(finite_ovf)) | (W'(res_sign_f[f]) << (W - 1))) :
        {res_sign_f[f], biased_o[E-1:0], sub_m[F-1:0]};
    wire [4:0] norm_fl = ovf_o ? 5'b00101 : {3'b000, nx_o && tiny_o, nx_o};

    assign oracle_res_f[f]   = sp_hit_f[f] ? sp_val_f[f] : 64'(norm_res);
    assign oracle_flags_f[f] = sp_hit_f[f] ? sp_flags_f[f] : norm_fl;
  end

  // Mux active owner's oracle signals.
  wire sp_hit = sp_hit_f[owner];
  wire [4:0] sp_flags = sp_flags_f[owner];
  wire [63:0] sp_val = sp_val_f[owner];
  wire res_sign = res_sign_f[owner];
  wire [52:0] raw_sig_a = raw_sig_a_f[owner];
  wire [52:0] raw_sig_b = raw_sig_b_f[owner];
  wire [52:0] ma = ma_f[owner];
  wire [52:0] mb = mb_f[owner];
  wire signed [14:0] raw_exp_a = raw_exp_a_f[owner];
  wire signed [14:0] raw_exp_b = raw_exp_b_f[owner];
  wire signed [14:0] ea = ea_f[owner];
  wire signed [14:0] eb = eb_f[owner];
  wire signed [14:0] exp_res = exp_res_f[owner];
  wire signed [14:0] ec = ec_f[owner];
  wire [5:0] exp_lz_a = lz_a_f[owner];
  wire [5:0] exp_lz_b = lz_b_f[owner];
  wire [53:0] rad_init = rad_init_f[owner];
  wire [56:0] div_rem_init = div_rem_init_f[owner];
  wire [56:0] div_d1 = div_d1_f[owner];
  wire [63:0] oracle_res = oracle_res_f[owner];
  wire [4:0] oracle_flags = oracle_flags_f[owner];
  wire oracle_tiny = oracle_tiny_f[owner];
  wire oracle_nx = oracle_nx_f[owner];
  wire [53:0] oracle_mant = oracle_mant_f[owner];
  wire [53:0] exp_win_top = exp_win_top_f[owner];
  wire exp_below_guard = exp_below_guard_f[owner];
  wire [4:0] owner_steps = (owner == 2'd1) ? 5'd6 : (owner == 2'd2) ? 5'd13 : 5'd27;
  wire [5:0] owner_top = (owner == 2'd1) ? 6'd11 : (owner == 2'd2) ? 6'd25 : 6'd53;
  wire signed [14:0] owner_bias = (owner == 2'd1) ? 15'sd15 :
                                  (owner == 2'd2) ? 15'sd127 : 15'sd1023;

  // Independent fast-path oracle predicates (pow2 FDIV, pow4 FSQRT, ITER exact).
  wire fast_pow2 = !operation && (mb[51:0] == 52'd0);
  wire fast_pow4 = operation && (ma[51:0] == 52'd0) && !ea[0];
  wire fast_hit = fast_pow2 || fast_pow4;
  wire [53:0] fast_q = operation ?
      ((owner == 2'd1) ? {42'd0, 1'b1, 10'd0, 1'b0} :
       (owner == 2'd2) ? {28'd0, 1'b1, 23'd0, 2'b0} : {1'b1, 52'd0, 1'b0}) :
      ((owner == 2'd1) ? {42'd0, ma[52:42], 1'b0} :
       (owner == 2'd2) ? {28'd0, ma[52:29], 2'b0} : {ma, 1'b0});
  wire g_early_hit = (g_rem == 57'd0) && (!operation || (g_rad == 54'd0));
  wire [5:0] g_early_shift = {g_cnt + 5'd1, 1'b0};

  // Algebraic radix-4 digit certificate check (dut.digit is untrusted).
  wire [1:0] d_cert = dut.digit;
  wire [56:0] g_trial = operation ? {g_rem[52:0], g_rad[53:50]} : {g_rem[54:0], 2'b00};
  logic [56:0] g_sub;
  always_comb begin
    if (operation) begin
      unique case (d_cert)
        2'd0:    g_sub = 57'd0;
        2'd1:    g_sub = {2'b0, g_q[51:0], 3'b001};
        2'd2:    g_sub = {1'b0, g_q[51:0], 4'b0100};
        default: g_sub = {1'b0, g_q[51:0], 4'b0} + {2'b0, g_q[51:0], 3'b0} + 57'd9;
      endcase
    end else begin
      unique case (d_cert)
        2'd0:    g_sub = 57'd0;
        2'd1:    g_sub = {3'b0, mb, 1'b0};
        2'd2:    g_sub = {2'b0, mb, 2'b00};
        default: g_sub = {2'b0, mb, 2'b00} + {3'b0, mb, 1'b0};
      endcase
    end
  end
  wire [57:0] g_diff = {1'b0, g_trial} - {1'b0, g_sub};
  wire [56:0] g_rem_next = g_diff[56:0];
  wire [53:0] g_q_next = {g_q[51:0], d_cert};
  wire [4:0] step_idx = (owner_steps - 5'd1) - g_cnt;
  logic g_was_early_q;

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1'b1;
    if (i_rst) begin
      if (seen && (g_state != 3'd0)) killed <= 1'b1;
      g_state <= 3'd0;
      g_valid_q <= 1'b0;
      g_early <= 1'b0;
      g_was_early_q <= 1'b0;
      g_cnt <= 5'd0;
    end else begin
      g_valid_q <= 1'b0;
      if (i_valid) begin
        assume (&idle[3:1] && (i_fmt != 2'd0) && (FMT == 0 || i_fmt == FMT[1:0]));
      end
      unique case (g_state)
        3'd0: begin  // IDLE
          if (i_valid) begin
            g_state       <= 3'd1;
            g_early       <= 1'b0;
            g_was_early_q <= 1'b0;
            owner         <= i_fmt;
            operation     <= i_sqrt;
            rm_q          <= i_rm;
            a_in          <= i_a;
            b_in          <= i_b;
            restarted     <= g_valid_q && (FMT != 0 || owner != i_fmt);
          end
        end
        3'd1:    g_state <= sp_hit ? 3'd7 : 3'd2;  // UNPACK
        3'd2:    g_state <= 3'd3;  // NORM
        3'd3: begin  // SETUP
          g_early <= 1'b0;
          if (fast_hit) begin
            g_q     <= fast_q;
            g_rem   <= 57'd0;
            g_rad   <= 54'd0;
            g_cnt   <= 5'd0;
            g_state <= 3'd5;
          end else begin
            g_q     <= 54'd0;
            g_rem   <= operation ? 57'd0 : div_rem_init;
            g_rad   <= operation ? rad_init : 54'd0;
            g_cnt   <= (owner == 2'd1) ? 5'd5 : (owner == 2'd2) ? 5'd12 : 5'd26;
            g_state <= 3'd4;
          end
        end
        3'd4: begin  // ITER
          if (g_early_hit) begin
            g_q           <= g_q << g_early_shift;
            g_early       <= 1'b1;
            g_was_early_q <= 1'b1;
            g_state       <= 3'd5;
          end else begin
            g_q   <= g_q_next;
            g_rem <= g_rem_next;
            if (operation) g_rad <= {g_rad[49:0], 4'b0};
            if (g_cnt == 5'd0) g_state <= 3'd5;
            else g_cnt <= g_cnt - 5'd1;
          end
        end
        3'd5:    g_state <= 3'd6;  // POST
        3'd6:    g_state <= 3'd7;  // ROUND
        3'd7: begin  // OUT
          g_valid_q <= 1'b1;
          g_early   <= 1'b0;
          g_state   <= 3'd0;
        end
        default: g_state <= 3'd0;
      endcase
    end

    if (seen) begin
      // Protocol, variable-latency schedule, ready and ready-prediction contracts.
      assert (ready == idle && prediction == next_idle);
      assert (valid == g_valid_q && (!valid || fmt == owner));
      assert ((&idle[3:1]) == (g_state == 3'd0));
      // The executor may have another beat in the lane entry register
      // while the older result leaves. Even the shortest path goes through
      // UNPACK and OUT before asserting valid.
      if (valid) assert (&ready[3:1]);
      if ($past(seen && !i_rst && i_valid))
        assert (!valid && dut.state == 1 && fmt == $past(i_fmt));
      if ($past(seen && !i_rst && dut.state == 1)) assert (!valid && dut.state inside {2, 7});
      assert (dut.state == g_state);
      assert (dut.early_exact_q == g_early);
      if (g_state == 3'd0) assert (!g_early);
      if (pending) assert ((owner != 2'd0) && (FMT == 0 || owner == FMT[1:0]));
      if (valid) assert (result == oracle_res && flags == oracle_flags);

      if (g_state != 3'd0) begin
        assert (!g_valid_q);
        assert (dut.fmt_q == owner);
        assert (prediction[owner] == (g_state == 3'd7));
        assert (dut.op_sqrt == operation && dut.rm == rm_q);
        assert (dut.a_q == a_in && dut.b_q == b_in);
        if (g_state < 3'd5) assert (!g_early && !g_was_early_q);
        if (g_state >= 3'd2 && g_state <= 3'd6) assert (!sp_hit);
        if (g_state >= 3'd2) begin
          assert (dut.sign_q == res_sign && dut.spec_q == sp_hit);
          if (sp_hit) assert (dut.spec_val_q == sp_val && dut.spec_flags_q == sp_flags);
        end
        if (g_state == 3'd2) begin  // NORM
          assert (dut.sig_a == raw_sig_a && dut.sig_b == raw_sig_b);
          assert (dut.exp_a == raw_exp_a && dut.exp_b == raw_exp_b);
          assert (dut.lz_a == exp_lz_a && dut.lz_b == exp_lz_b);
        end
        if (g_state == 3'd3) begin  // SETUP
          assert (dut.sig_a == ma && dut.sig_b == mb);
          assert (dut.exp_a == ea && dut.exp_b == eb);
          assert (ma[52] == 1'b1 && (operation || mb[52] == 1'b1));
          if (fast_hit) assert (exp_res == (operation ? (ea >>> 1) : (ea - eb)));
        end
        if (g_state == 3'd4) begin  // ITER
          assert (dut.cnt == g_cnt && g_cnt < owner_steps);
          assert (!fast_hit);
          assert (dut.q == g_q && dut.rem == g_rem && dut.exp_r == exp_res);
          assert (g_q < (55'd1 << (2 * step_idx)));
          if (step_idx != 5'd0)
            assert (g_q[2*step_idx-1] == 1'b1);
            else assert (!g_early_hit);
          if (operation) begin
            assert (dut.rad == g_rad);
            assert (dut.q3p1 == ({3'b0, g_q[51:0]} + {2'b0, g_q[51:0], 1'b0} + 55'd1));
            assert (g_rem <= {2'b0, g_q, 1'b0});
            assert (g_rad == (rad_init << (4 * step_idx)));
            if (!g_early_hit) begin
              // Algebraic radix-4 FSQRT digit uniqueness: (4Q+d)^2 <= R < (4Q+d+1)^2.
              assert (!g_diff[57]);
              assert (g_rem_next <= {2'b0, g_q_next, 1'b0});
            end
          end else begin
            assert (dut.divisor == mb);
            assert (dut.q3p1 == ({2'b0, mb} + {1'b0, mb, 1'b0}));
            assert (g_rem < div_d1);
            if (step_idx == 5'd0) assert (g_rem == div_rem_init);
            if (!g_early_hit) begin
              // Algebraic radix-4 FDIV digit uniqueness: 0 <= 4*rem - d*D1 < D1.
              assert (!g_diff[57]);
              assert (g_rem_next < div_d1);
            end
          end
        end
        if (g_state == 3'd5) begin  // POST
          assert (dut.q_shifted == g_q);
          assert (dut.exp_r == exp_res && dut.rem == g_rem);
          assert (g_q[owner_top] == 1'b1 && (g_q >> (owner_top + 6'd1)) == 54'd0);
          assert (g_was_early_q == g_early);
          if (g_early) begin
            assert (dut.cnt == g_cnt && g_cnt < (owner_steps - 5'd1));
            assert (g_rem == 57'd0 && (!operation || g_rad == 54'd0));
          end
          if (operation)
            assert (g_rad == 54'd0 && g_rem <= {2'b0, g_q, 1'b0});
            else assert (g_rem < div_d1);
        end
        if (g_state == 3'd6) begin  // ROUND
          assert (g_q[owner_top] == 1'b1 && (g_q >> (owner_top + 6'd1)) == 54'd0);
          assert (dut.win[54:1] == exp_win_top);
          assert ((dut.win[0] || dut.xsticky) == exp_below_guard);
          assert (dut.exp_n == ec && dut.tiny == oracle_tiny);
          assert (g_was_early_q == g_early);
        end
        if (g_state == 3'd7) begin  // OUT
          assert (g_was_early_q == g_early);
          if (sp_hit) assert (!g_early);
          if (!sp_hit) begin
            assert (g_q[owner_top] == 1'b1 && (g_q >> (owner_top + 6'd1)) == 54'd0);
            assert (dut.sig_r == oracle_mant);
            assert (dut.inexact == oracle_nx && dut.tiny == oracle_tiny);
            assert (dut.ovf_gt == (ec > owner_bias) && dut.ovf_eq == (ec == owner_bias));
            assert (dut.ef0 == 11'(ec + owner_bias));
            assert (dut.ef1 == 11'(ec + owner_bias + 15'sd1));
          end
        end
        cover (g_state == 3'd7 && i_rst);
        cover (g_state == 3'd4 && i_rst);
      end
      cover (valid && restarted);
      c_same_width : cover (!i_rst && valid && i_valid && i_fmt == fmt);
      cover (killed && valid);
      cover (!pending && !i_valid && !valid);
    end
  end

  for (genvar f = 1; f <= 3; f++) begin : g_goals
    if (FMT == 0 || FMT == f) begin : g_en
      always @(posedge i_clk)
        if (seen && valid && (owner == f[1:0])) begin
          cover (operation);
          cover (!operation);
          cover (flags[4]);
          cover (flags[3]);
          cover (flags[2]);
          cover (sp_hit);
          cover (!sp_hit && fast_pow2);
          cover (!sp_hit && fast_pow4);
          cover (!sp_hit && !operation && g_was_early_q);
          cover (!sp_hit && operation && g_was_early_q);
          cover (operation && !sp_hit && ea[0] && !flags[0]);
          cover (operation && !sp_hit && !ea[0] && (g_rem != 57'd0));
          cover (!operation && !sp_hit && (ma < mb));
          cover (!operation && !sp_hit && (ma == mb));
          cover (!sp_hit && (exp_res < (15'sd1 - owner_bias)) && flags[1]);
          cover (!sp_hit && (exp_res == (15'sd0 - owner_bias)) &&
                 (result == (64'd1 << ((f == 1) ? 10 : (f == 2) ? 23 : 52))) && flags[0]);
        end
    end
  end
endmodule
