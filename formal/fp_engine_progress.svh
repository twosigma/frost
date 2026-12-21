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

// Upper bound on age plus remaining work in each loop. Normalization
// advances at least one column, shifts consume eight bits or one, and
// divide and root count down. A carry costs one extra normalization step.
function automatic logic [7:0] columns(input logic [112:0] v);
  columns = 0;
  for (int k = 0; k < 112; k++) if (v[k]) columns = 8'(111 - k);
  if (v[112]) columns = 1;
endfunction
wire [7:0] shifts = gold.sh_collapse_q ? 1 : 8'(gold.sh_cnt_q[6:3]) + gold.sh_cnt_q[2:0];
always @(posedge i_clk)
  if (seen) begin
    case (st)
      0: assert (age == 0);
      1, 2: assert (age == st);
      3, 4, 6: assert (age == 3);
      5: assert (age + gold.cnt_q == 5);
      7: begin
        assert (gold.zr_q || |gold.r_q[111:0]);
        assert (gold.zx_q || |gold.x_q[111:0]);
        assert (!gold.r_q[112] && !gold.x_q[112]);
        assert (age <= 118);
        if (!gold.zr_q) assert (age + columns(gold.r_q) <= 118);
        if (!gold.zx_q) assert (age + columns(gold.x_q) <= 118);
      end
      8, 36: begin
        assert (shifts > 0);
        assert (age + shifts <= ((st == 8 && gold.ret_q == 3) ? 410 : 150));
      end
      9: assert (age <= 150);
      10: assert (age <= 151);
      11, 14: assert (age <= 119);
      12, 15: assert (gold.cnt_q != 0 && age + gold.cnt_q <= 210);
      16: assert (age <= 210);
      17: assert (age <= 211);
      18: assert (age <= 212);
      20, 21, 22, 23, 24: assert (age <= 130 + st);
      28: assert (age + columns(gold.r_q) <= 340);
      29, 30, 31, 32: assert (age <= 390 + st);
      34, 35: assert (age == st - 32);
      33: assert (age <= 424);
      default: assert (0);
    endcase
    if (st == 2 && (cls == 4 || cls == 3) && gold.sp_kind == 0) assert (gold.ld_word != 0);
    if (st == 2 && cls == 0) assert (gold.ca_q.zero == (gold.ld_word == 0));
    if (st == 4) begin
      if (cls == 0) assert (gold.zx_q == (gold.x_q == 0));
      if (cls == 3) assert (!gold.cb_q.zero);

      assert (!gold.r_q && !gold.x_q[112]);
      if (cls == 4 || cls == 3) assert (gold.x_q != 0);
    end
    if (st == 8 && gold.ret_q == 1) assert (gold.cnt_q > 0 && gold.cnt_q <= 56);
  end

// A live FMA cannot enter operand normalization with a zero product
// unless DEC2 took the explicit zero bypass. Bound each contribution by
// the product of the two all-ones tiles, so summation cannot wrap.
if (!PIPE) begin : g_nonzero
  localparam logic [127:0] LowA   = (128'd1 << 27) - 1;
  localparam logic [127:0] LowB   = (128'd1 << 35) - 1;
  localparam logic [127:0] MaxSig = (128'd1 << 53) - 1;
  localparam logic [127:0] HighA  = MaxSig - LowA;
  localparam logic [127:0] HighB  = MaxSig - LowB;
  always @(posedge i_clk)
    if (seen && cls == 2) begin
      if (st == 2 && gold.sp_kind == 0 && !gold.ca_q.zero && !gold.cb_q.zero)
        assert (gold.mul_a_q != 0 && gold.mul_b_q != 0);
      if (st == 3) begin
        assert (gold.u_sig_mul.pipe_terms[0][0] <= LowA * LowB);
        assert (gold.u_sig_mul.pipe_terms[0][1] <= LowA * HighB);
        assert (gold.u_sig_mul.pipe_terms[0][2] <= HighA * LowB);
        assert (gold.u_sig_mul.pipe_terms[0][3] <= HighA * HighB);
        assert (|{gold.u_sig_mul.pipe_terms[0][0], gold.u_sig_mul.pipe_terms[0][1],
                  gold.u_sig_mul.pipe_terms[0][2], gold.u_sig_mul.pipe_terms[0][3]});
      end
      if (st == 5 && gold.cnt_q == 1) begin
        assert (gold.u_sig_mul.pipe_terms[1][0] <= LowA * MaxSig);
        assert (gold.u_sig_mul.pipe_terms[1][1] <= HighA * MaxSig);
        assert (|{gold.u_sig_mul.pipe_terms[1][0], gold.u_sig_mul.pipe_terms[1][1]});
      end
      if (st == 5 && gold.cnt_q == 0) assert (gold.mul_prod != 0);
    end
end
