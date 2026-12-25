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

// Keep the leading P bits and guard. All lower bits of the 65-bit
// normalized ratio or root enter rounded() and NX only through their OR.
// The exact residual below the guard therefore suffices even when a
// subnormal result moves the rounding point farther left.
localparam int P = F + 1;
logic [64:0] digits;
logic residue;
function automatic logic [P-1:0] normalized(input logic [W-1:0] value);
  logic [P-1:0] m;
  m = {|value[F+:E], value[F-1:0]};
  normalized = 0;
  for (int j = 0; j < P; j++) if (m[j]) normalized = m << (F - j);
endfunction
function automatic integer exponent(input logic [W-1:0] value);
  exponent = int'(value[F+:E]) - B;
  if (value[F+:E] == 0) begin
    exponent = 1 - B;
    for (int j = 0; j < F; j++) if (value[j]) exponent = 1 - B - F + j;
  end
endfunction
if (K == 3) begin : g_binary
  wire [P-1:0] ma = normalized(x[W-1:0]);
  wire [P-1:0] mb = normalized(y[W-1:0]);
  wire signed [31:0] ea = exponent(x[W-1:0]);
  wire signed [31:0] eb = exponent(y[W-1:0]);
  wire odd = ea[0];
  wire signed [31:0] result_exp = root ? (ea >>> 1) : ea - eb - int'(ma < mb);
  wire signed [31:0] base_a = x[F+:E] ? int'(x[F+:E]) - B : 1 - B;
  wire signed [31:0] base_b = y[F+:E] ? int'(y[F+:E]) - B : 1 - B;
  wire neg = x[W-1] ^ (!root && y[W-1]);
  wire signed [31:0] ec = result_exp < 1 - B ? 1 - B : result_exp;
  wire signed [31:0] pad = ec - result_exp;
  wire [64:0] precision = rounded(digits, 64 - F, residue, neg, rm);
  wire [64:0] mantissa = rounded(digits, 64 - F + pad, residue, neg, rm);
  wire nx = residue || |(digits & ((65'd1 << (64 - F + pad)) - 1));
  wire tiny = result_exp + int'(precision[P]) < 1 - B;

  logic [2*P+1:0] radicand;
  logic [P:0] prefix;
  logic [P+3:0] remainder, numerator, threshold;
  // For the root, N = prefix^2 + remainder for the consumed bit pairs.
  // The next square (2*prefix+1)^2 costs 4*prefix+1 more than
  // (2*prefix)^2. For division, append one zero to the numerator on
  // each subsequent digit. The first numerator is in [mb,2*mb).
  always_comb begin
    if (root) begin
      numerator = (remainder << 2) | radicand[2*P+1-:2];
      threshold = (P + 4)'(prefix) * 4 + 1;
    end else begin
      numerator = cycle == 6 ? (P + 4)'(ma) << (ma < mb) : remainder << 1;
      threshold = mb;
    end
  end
  always @(posedge clk) begin
    if (cycle == 5) begin
      radicand <= (2 * P + 2)'(ma) << (P + 1 + odd);
      prefix <= 0;
      remainder <= 0;
    end
    if (cycle >= 6 && cycle <= 6 + P) begin
      radicand <= radicand << 2;
      prefix <= (prefix << 1) | (numerator >= threshold);
      remainder <= numerator < threshold ? numerator : numerator - threshold;
    end
    assert (cycle <= 72);
    if (cycle > 0) begin
      assert (valid == (cycle == P + 12));
      assert (seen == (cycle > P + 12));
      if (cycle == 1 || cycle >= P + 12)
        assert (g_divsqrt.u.state == 0);
        else if (cycle < 6)
          assert (g_divsqrt.u.state == cycle - 1);
          else if (cycle <= P + 6) begin
            assert (g_divsqrt.u.state == 5 && g_divsqrt.u.cnt == cycle - 6);
          end else assert (g_divsqrt.u.state == cycle - P - 1);
    end
    if (cycle >= 2 && cycle < P + 12) begin
      assert ({g_divsqrt.u.a_q, g_divsqrt.u.b_q, g_divsqrt.u.rm, g_divsqrt.u.op_sqrt}
          == {x[W-1:0], y[W-1:0], rm, root});
    end
    if (cycle == 3 || cycle == 4) begin
      assert (g_divsqrt.u.sig_a == {|x[F+:E], x[F-1:0]});
      assert (g_divsqrt.u.sig_b == {|y[F+:E], y[F-1:0]});
      assert (int'(g_divsqrt.u.exp_a) == base_a && int'(g_divsqrt.u.exp_b) == base_b);
      if (cycle == 3) begin
        assert (g_divsqrt.u.lz_combine(g_divsqrt.u.blz_a) == base_a - ea);
        assert (g_divsqrt.u.lz_combine(g_divsqrt.u.blz_b) == base_b - eb);
      end else begin
        assert (g_divsqrt.u.lz_a == base_a - ea);
        assert (g_divsqrt.u.lz_b == base_b - eb);
      end
    end
    if (cycle == 5) begin
      assert (g_divsqrt.u.sig_a == ma && g_divsqrt.u.sig_b == mb);
      assert (int'(g_divsqrt.u.exp_a) == ea && int'(g_divsqrt.u.exp_b) == eb);
    end
    if (cycle >= 3 && cycle < P + 12) begin
      assert ({g_divsqrt.u.spec_q, g_divsqrt.u.spec_val_q, g_divsqrt.u.spec_flags_q,
               g_divsqrt.u.sign_q} == {g_divsqrt.u.spec_hit, g_divsqrt.u.spec_val,
               g_divsqrt.u.spec_flags, g_divsqrt.u.res_sign});
      if (cycle >= 6 && !g_divsqrt.u.spec_q) assert (int'(g_divsqrt.u.exp_r) == result_exp);
    end
    if (!g_divsqrt.u.spec_q && cycle >= 7 && cycle < P + 12)
      assert (prefix[cycle >= P + 7 ? P : cycle - 7]);
    if (cycle == 6) begin
      assert (prefix == 0 && remainder == 0);
      assert (radicand == (2 * P + 2)'(ma) << (P + 1 + odd));
    end
    if (cycle >= 6 && cycle <= 7 + P) begin
      assert (prefix < ((P + 2)'(1) << (cycle - 6)));
      if (!root) begin
        assert (g_divsqrt.u.divisor == mb);
        assert (g_divsqrt.u.rem == numerator);
      end
      assert (g_divsqrt.u.q == prefix);
      if (root) begin
        assert (g_divsqrt.u.rad == radicand && g_divsqrt.u.rem == remainder);
        assert (remainder <= 2 * (P + 4)'(prefix));
      end else if (cycle != 6 && mb != 0) begin
        assert (g_divsqrt.u.rem == remainder << 1 && remainder < mb);
      end
    end
    // Induction cuts for the five rounding registers. At the two
    // rounding points compare with independently rounded integers.
    if (!g_divsqrt.u.spec_q && cycle >= P + 8 && cycle < P + 12) begin
      if (cycle == P + 8) begin
        assert (g_divsqrt.u.win == {prefix, 1'b0} && g_divsqrt.u.xsticky == residue);
        assert (g_divsqrt.u.rsh == (pad > P + 2 ? P + 2 : pad));
        assert (g_divsqrt.u.carry_full == precision[P]);
      end
      if (cycle >= P + 9) begin
        assert (int'(g_divsqrt.u.exp_n) == ec && g_divsqrt.u.tiny == tiny);
        if (cycle == P + 9) begin
          assert (g_divsqrt.u.win == ({prefix, 1'b0} >> pad));
          assert (g_divsqrt.u.xsticky ==
              (residue || |({prefix, 1'b0} & (((P+2)'(1) << pad)-1))));
        end
      end
      if (cycle >= P + 10) begin
        assert (g_divsqrt.u.inexact == nx);
        assert (g_divsqrt.u.ovf_gt == (ec > B) && g_divsqrt.u.ovf_eq == (ec == B));
        assert (g_divsqrt.u.ef0 == E'(ec + B) && g_divsqrt.u.ef1 == E'(ec + B + 1));
        if (cycle == P + 10)
          assert (mantissa == g_divsqrt.u.win[P+1:2] + 65'(g_divsqrt.u.up));
          else assert (mantissa == g_divsqrt.u.sig_r);
      end
    end
  end
  assign digits  = 65'(prefix) << (64 - P);
  assign residue = remainder != 0;
end else if (K == 5 && !SCALAR_ROOT) begin : g_hex
  // A digit is an untrusted certificate. The independently computed
  // residual must be in [0,D) at EVERY step. This uniquely determines
  // floor(16*r/D) and proves the accumulated quotient by induction.
  // Power-of-2 divisors (mb[51:0]==0) bypass DIV with exact quotient ma;
  // zero remainder exits DIV early by shifting prefix left to the final column.
  `define DIV g_scalar.u
  localparam int N   = W == 64 ? 14 : W == 16 ? 4 : 7;
  localparam int TOP = W == 64 ? 55 : 27;
  wire [W-1:0] a = boxed(x) ? x[W-1:0] : Nan;
  wire [W-1:0] b = boxed(y) ? y[W-1:0] : Nan;
  wire special = !a[W-2:0] || !b[W-2:0] || &a[F+:E] || &b[F+:E];
  wire norm = !a[F+:E] || !b[F+:E];
  wire [52:0] ma = 53'(normalized(a)) << (53 - P);
  wire [52:0] mb = 53'(normalized(b)) << (53 - P);
  wire pow2 = !special && (mb[51:0] == 52'b0);
  wire [6:0] start = 4 + norm;
  wire [58:0] divisor = {mb, 1'b0};
  wire signed [31:0] ea = exponent(a);
  wire signed [31:0] eb = exponent(b);
  wire signed [31:0] ba = a[F+:E] ? int'(a[F+:E]) - B : 1 - B;
  wire signed [31:0] bb = b[F+:E] ? int'(b[F+:E]) - B : 1 - B;
  wire signed [31:0] e = ea - eb - int'(ma < mb);
  wire signed [31:0] ec = e < 1 - B ? 1 - B : e;
  wire neg = a[W-1] ^ b[W-1];
  wire [64:0] precision = rounded(digits, 64 - F, residue, neg, rm);
  wire [64:0] mantissa = rounded(digits, 64 - F + ec - e, residue, neg, rm);
  wire nx = residue || |(digits & ((65'd1 << (64 - F + ec - e)) - 1));
  logic [55:0] prefix;
  logic [58:0] remainder;
  logic loop_done;
  logic [2:0] post_age;
  wire [3:0] digit = `DIV.digit;
  wire [58:0] multiples[16];
  for (genvar m = 0; m < 16; m++) assign multiples[m] = 59'(m) * divisor;
  wire [58:0] residual = (remainder << 4) - multiples[digit];
  wire in_div = !special && !loop_done && cycle >= start;
  wire [4:0] steps_exp = 5'(start + N - cycle);
  wire rem_zero_now = remainder == 0;
  wire [5:0] shift_exp = W == 16 ? ({steps_exp[3:0], 2'b0} + 6'd12) : {steps_exp[3:0], 2'b0};
  wire [6:0] used = 4 * (cycle - start);
  assign digits  = 65'(prefix) << ((W == 64 ? 9 : 37) + (ma < mb));
  assign residue = remainder != 0;
  always @(posedge clk) begin
    if (cycle == 0) begin
      loop_done <= 0;
      post_age  <= 0;
    end else if (!special) begin
      if (cycle == start - 1) begin
        if (pow2) begin
          prefix    <= W == 64 ? {ma, 3'b0} : {28'b0, ma[52:29], 4'b0};
          remainder <= 0;
          loop_done <= 1;
          post_age  <= 1;
        end else begin
          prefix    <= 0;
          remainder <= ma;
          loop_done <= 0;
          post_age  <= 0;
        end
      end else if (in_div) begin
        if (rem_zero_now) begin
          prefix    <= prefix << shift_exp;
          loop_done <= 1;
          post_age  <= 1;
        end else begin
          remainder <= residual;
          if (steps_exp == 5'd1) begin
            prefix    <= W == 16 ? {28'b0, prefix[11:0], digit, 12'b0} : {prefix[51:0], digit};
            loop_done <= 1;
            post_age  <= 1;
          end else begin
            prefix <= {prefix[51:0], digit};
          end
        end
      end else if (loop_done && post_age < 3'd4) begin
        post_age <= post_age + 3'd1;
      end
    end
    assert (cycle <= 72);
    if (cycle > 0) begin
      assert (post_age <= 3'd4);
      if (special) begin
        assert (!loop_done && post_age == 0);
        assert (seen == (cycle > 4) && valid == (cycle == 4));
        if (cycle == 1 || cycle > 4)
          assert (`DIV.state == 0);
          else if (cycle == 2)
            assert (`DIV.state == 1);
            else if (cycle == 3)
              assert (`DIV.state == 6);
              else assert (`DIV.state == 7);
      end else begin
        assert (loop_done == (post_age != 0));
        assert (seen == (post_age == 3'd4) && valid == (post_age == 3'd3));
        if (cycle < start) assert (!loop_done);
        if (cycle >= start + N) begin
          assert (loop_done);
          assert (post_age >= ((cycle - (start + N) >= 3) ? 3'd4 : 3'(cycle - (start + N) + 1)));
        end
        if (cycle == 1 || post_age == 3'd4)
          assert (`DIV.state == 0);
          else if (cycle == 2)
            assert (`DIV.state == 1);
            else if (norm && cycle == 3)
              assert (`DIV.state == 2);
              else if (cycle == start - 1)
                assert (`DIV.state == 3);
                else if (in_div)
                  assert (`DIV.state == 4);
                  else if (post_age == 3'd1)
                    assert (`DIV.state == 5);
                    else if (post_age == 3'd2)
                      assert (`DIV.state == 6);
                      else assert (`DIV.state == 7);
      end
    end
    if (cycle >= 2 && (special ? cycle < 4 : post_age < 3'd3)) begin
      assert ({`DIV.a_q, `DIV.b_q, `DIV.is_d, `DIV.is_h, `DIV.is_sqrt, `DIV.rm_q} ==
              {x, y, W == 64, W == 16, 1'b0, rm});
      if (cycle >= 3) begin
        assert (`DIV.sign_q == neg);
        assert ({`DIV.sp_nan_q,`DIV.sp_inf_q,`DIV.sp_zero_q,`DIV.sp_dz_q,`DIV.sp_nv_q} ==
                {`DIV.sp_nan,`DIV.sp_inf,`DIV.sp_zero,`DIV.sp_dz,`DIV.sp_nv});
      end
    end
    if (!special && cycle >= 3 && post_age < 3'd3) begin
      assert (int'(`DIV.exp_diff_q) == ba - bb + B);
      assert (`DIV.lza_q == ba - ea && `DIV.lzb_q == bb - eb);
      if (cycle < start - 1) begin
        assert (`DIV.ma << `DIV.lza_q == ma);
        assert (`DIV.mb << `DIV.lzb_q == mb);
      end else assert (`DIV.ma == ma && `DIV.mb == mb);
      if (in_div) begin
        assert (!pow2 && cycle < start + N);
        assert (remainder < divisor);
        assert (`DIV.quo == prefix && `DIV.rem == remainder);
        assert (int'(`DIV.eq) == ea - eb + B);
        assert (`DIV.steps == steps_exp);
        for (int m = 1; m < 16; m++) assert (`DIV.mult[m] == multiples[m]);
        if (cycle == start)
          assert (!prefix && remainder == ma);
          else begin
            assert ((prefix >> used) == 0);
            assert (prefix[used-1] == (ma >= mb));
            if (ma < mb) assert (prefix[used-2]);
          end
        if (!rem_zero_now) assert (residual < divisor);
      end
      if (post_age == 3'd1 || post_age == 3'd2) begin
        assert (remainder < divisor);
        assert (`DIV.quo == prefix && `DIV.rem == remainder);
        assert (int'(`DIV.eq) == ea - eb + B);
        assert (prefix[TOP] == (ma >= mb));
        if (ma < mb) assert (prefix[TOP-1]);
        if (W != 64) assert (prefix[55:28] == 0);
        if (W == 16) assert (prefix[11:0] == 0);
      end
      if (post_age == 3'd2) begin
        assert (int'(`DIV.r_e) == ec + B);
        // Half precision has its own rounding of the shifted significand.
        assert ((W == 16 ? `DIV.h_tiny : `DIV.r_tiny) == (e + int'(precision[P]) < 1 - B));
        assert ((W == 16 ? `DIV.h_nx : `DIV.nx) == nx);
        assert (mantissa == (`DIV.r_m >> (53 - P)) + 65'(W == 16 ? `DIV.h_inc : `DIV.inc));
      end
    end
  end
  `undef DIV
end else if (K == 5 && SCALAR_ROOT) begin : g_sqrt_r4
  // Radix-4 square root: each two-bit root digit d in 0..3 is an untrusted
  // certificate. Checking 0 <= rem_sh - (8*Q*d + d^2) <= 2*(4*Q + d) at every
  // step uniquely determines floor(sqrt(X)) without any multiplier.
  `define DIV g_scalar.u
  localparam int NS = W == 64 ? 27 : W == 16 ? 6 : 13;
  localparam int TOP = W == 64 ? 55 : 27;
  localparam int RadSteps = W == 64 ? 13 : W == 32 ? 6 : 3;
  wire [W-1:0] a = boxed(x) ? x[W-1:0] : Nan;
  wire special = !a[W-2:0] || &a[F+:E] || a[W-1];
  wire norm = !special && !a[F+:E];
  wire [52:0] ma = 53'(normalized(a)) << (53 - P);
  wire signed [31:0] ea = exponent(a);
  wire signed [31:0] ba = a[F+:E] ? int'(a[F+:E]) - B : 1 - B;
  wire odd = ea[0];
  wire pow4 = !special && !odd && (ma[51:0] == 52'b0);
  wire [53:0] rad_init = odd ? {ma, 1'b0} : {1'b0, ma};
  wire [6:0] start = 4 + norm;
  wire signed [31:0] e = ea >>> 1;
  wire neg = a[W-1];
  wire [64:0] mantissa = rounded(digits, 64 - F, residue, neg, rm);
  wire nx = residue || |(digits & ((65'd1 << (64 - F)) - 1));
  logic [55:0] prefix;
  logic [58:0] remainder;
  logic [51:0] rad;
  logic loop_done;
  logic [2:0] post_age;
  wire [1:0] d = `DIV.d_sqrt;
  wire [58:0] rem_sh = {remainder[54:0], rad[51:48]};
  wire [58:0] sub_d = (d == 2'd0) ? 59'd0 :
      (d == 2'd1) ? {3'b0, prefix[52:0], 3'b001} :
      (d == 2'd2) ? {2'b0, prefix[52:0], 4'b0100} :
      ({2'b0, prefix[52:0], 4'b0} + {3'b0, prefix[52:0], 3'b0} + 59'd9);
  wire [58:0] next_rem = rem_sh - sub_d;
  wire in_div = !special && !loop_done && cycle >= start;
  wire [4:0] steps_exp = 5'(start + NS - cycle);
  wire rem_zero_now = (remainder == 0) && (rad == 0);
  wire [5:0] shift_exp = W == 16 ? ({steps_exp, 1'b0} + 6'd15) : ({steps_exp, 1'b0} + 6'd1);
  wire [6:0] used = 7'd1 + 2 * (cycle - start);
  wire [54:0] q3p1_exp = {2'b0, prefix[52:0]} + {1'b0, prefix[52:0], 1'b0} + 55'd1;
  assign digits  = 65'(prefix) << (W == 64 ? 9 : 37);
  assign residue = remainder != 0;
  always @(posedge clk) begin
    if (cycle == 0) begin
      loop_done <= 0;
      post_age  <= 0;
    end else if (!special) begin
      if (cycle == start - 1) begin
        if (pow4) begin
          prefix    <= W == 64 ? 56'h8000_0000_0000_00 : 56'h0000_0008_0000_00;
          remainder <= 0;
          rad       <= 0;
          loop_done <= 1;
          post_age  <= 1;
        end else begin
          prefix    <= 56'd1;
          remainder <= {57'b0, rad_init[53:52] - 2'd1};
          rad       <= rad_init[51:0];
          loop_done <= 0;
          post_age  <= 0;
        end
      end else if (in_div) begin
        if (rem_zero_now) begin
          prefix    <= prefix << shift_exp;
          loop_done <= 1;
          post_age  <= 1;
        end else begin
          remainder <= next_rem;
          rad       <= {rad[47:0], 4'b0};
          if (steps_exp == 5'd1) begin
            prefix <= (W == 64) ? {prefix[52:0], d, 1'b0} :
                (W == 16) ? {28'b0, prefix[10:0], d, 15'b0} : {28'b0, prefix[24:0], d, 1'b0};
            loop_done <= 1;
            post_age <= 1;
          end else begin
            prefix <= {prefix[53:0], d};
          end
        end
      end else if (loop_done && post_age < 3'd4) begin
        post_age <= post_age + 3'd1;
      end
    end
    assert (cycle <= 72);
    if (cycle > 0) begin
      assert (post_age <= 3'd4);
      if (special) begin
        assert (!loop_done && post_age == 0);
        assert (seen == (cycle > 4) && valid == (cycle == 4));
        if (cycle == 1 || cycle > 4)
          assert (`DIV.state == 0);
          else if (cycle == 2)
            assert (`DIV.state == 1);
            else if (cycle == 3)
              assert (`DIV.state == 6);
              else assert (`DIV.state == 7);
      end else begin
        assert (loop_done == (post_age != 0));
        assert (seen == (post_age == 3'd4) && valid == (post_age == 3'd3));
        if (cycle < start) assert (!loop_done);
        if (cycle >= start + NS) begin
          assert (loop_done);
          assert (post_age >= ((cycle - (start + NS) >= 3) ? 3'd4 : 3'(cycle - (start + NS) + 1)));
        end
        if (cycle == 1 || post_age == 3'd4)
          assert (`DIV.state == 0);
          else if (cycle == 2)
            assert (`DIV.state == 1);
            else if (norm && cycle == 3)
              assert (`DIV.state == 2);
              else if (cycle == start - 1)
                assert (`DIV.state == 3);
                else if (in_div)
                  assert (`DIV.state == 4);
                  else if (post_age == 3'd1)
                    assert (`DIV.state == 5);
                    else if (post_age == 3'd2)
                      assert (`DIV.state == 6);
                      else assert (`DIV.state == 7);
      end
    end
    if (cycle >= 2 && (special ? cycle < 4 : post_age < 3'd3)) begin
      assert ({`DIV.a_q, `DIV.b_q, `DIV.is_d, `DIV.is_h, `DIV.is_sqrt, `DIV.rm_q} ==
              {x, y, W == 64, W == 16, 1'b1, rm});
      if (cycle >= 3) begin
        assert (`DIV.sign_q == neg);
        assert ({`DIV.sp_nan_q,`DIV.sp_inf_q,`DIV.sp_zero_q,`DIV.sp_dz_q,`DIV.sp_nv_q} ==
                {`DIV.sp_nan,`DIV.sp_inf,`DIV.sp_zero,`DIV.sp_dz,`DIV.sp_nv});
      end
    end
    if (!special && cycle >= 3 && post_age < 3'd3) begin
      assert (int'(`DIV.exp_diff_q) == ba + 2 * B);
      assert (`DIV.lza_q == ba - ea);
      if (cycle < start - 1)
        assert (`DIV.ma << `DIV.lza_q == ma);
        else assert (`DIV.ma == ma);
      if (in_div) begin
        assert (!pow4 && cycle < start + NS);
        assert (`DIV.quo == prefix && `DIV.rem == remainder);
        assert (`DIV.mult[2] == {7'b0, rad});
        assert (`DIV.mult[3] == {4'b0, q3p1_exp});
        assert (int'(`DIV.eq) == e + B);
        assert (`DIV.steps == steps_exp);
        assert (prefix[used-1] == 1'b1 && (prefix >> used) == 0);
        assert (remainder <= {prefix[55:0], 1'b0});
        if (cycle == start)
          assert (prefix == 56'd1 && remainder == {57'b0, rad_init[53:52] - 2'd1} &&
                  rad == rad_init[51:0]);
        if (cycle >= start + RadSteps)
          assert (rad == 52'b0);
          else assert (rad == (rad_init[51:0] << (4 * (cycle - start))));
        if (!rem_zero_now) begin
          assert (rem_sh >= sub_d);
          assert (next_rem <= ({3'b0, prefix[52:0], 3'b0} + {56'b0, d, 1'b0}));
        end
      end
      if (post_age == 3'd1) begin
        assert (`DIV.quo == prefix && `DIV.rem == remainder);
        assert (int'(`DIV.eq) == e + B);
        assert (prefix[TOP] == 1'b1);
        if (W != 64) assert (prefix[55:28] == 0);
        if (W == 16) assert (prefix[14:0] == 0);
        assert (e >= 1 - B && e <= B);
      end
      if (post_age == 3'd2) begin
        assert (int'(`DIV.r_e) == e + B);
        assert (`DIV.r_m[52] == 1'b1);
        assert (!(W == 16 ? `DIV.h_tiny : `DIV.r_tiny));
        assert ((W == 16 ? `DIV.h_nx : `DIV.nx) == nx);
        assert (mantissa == (`DIV.r_m >> (53 - P)) + 65'(W == 16 ? `DIV.h_inc : `DIV.inc));
      end
    end
  end
  `undef DIV
end else begin : g_no_digits
  assign digits  = 0;
  assign residue = 0;
end
