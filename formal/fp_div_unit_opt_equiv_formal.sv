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

// Single and double precision non-early-out division. The reference predates
// half precision, square root, and power-of-2 / exact-quotient early-out,
// which fp_leaf_ieee_equiv checks unconditionally against an integer oracle.
// i_half is free beside FDIV.D, where it has no effect.
// Starts depend only on reference idle. A kill in DONE does not suppress
// that cycle's sampled completion. Both machines must be idle on the next.
module fp_div_unit_opt_equiv_formal (
    input logic i_clk,
    i_rst_n,
    i_start,
    i_kill,
    dbl,
    half,
    input logic [2:0] i_rm,
    input logic [63:0] i_src1,
    i_src2
);
  riscv_pkg::instr_op_e i_op;
  assign i_op = dbl ? riscv_pkg::FDIV_D : riscv_pkg::FDIV_S;
  logic seen = 0, killed, active, done_once, last_double;
  logic [5:0] age;
  logic gi, gd, di, dd;
  logic [63:0] gr, dr;
  riscv_pkg::fp_flags_t gf, df;
  gold_fp_div_unit gold (
      .i_clk,
      .i_rst_n,
      .i_start,
      .i_kill,
      .i_op,
      .i_rm,
      .i_src1,
      .i_src2,
      .o_idle  (gi),
      .o_done  (gd),
      .o_result(gr),
      .o_flags (gf)
  );
  fp_div_unit dut (
      .i_clk,
      .i_rst_n,
      .i_start,
      .i_kill,
      .i_op,
      .i_half  (half && dbl),
      .i_rm,
      .i_src1,
      .i_src2,
      .o_idle  (di),
      .o_done  (dd),
      .o_result(dr),
      .o_flags (df)
  );
  logic [7:0] kill_phase;
  always @(posedge i_clk) begin
    if (!seen) assume (!i_rst_n);
    seen   <= 1;
    killed <= !i_rst_n || i_kill;
    if (!i_rst_n) begin
      done_once  <= 0;
      kill_phase <= 0;
    end else begin
      if (i_start) assume (gi);
      assume (!(dut.state == 3 && dut.pow2_div_hit));
      assume (!(dut.state == 4 && dut.rem_zero_exit));
      if (i_kill) kill_phase[gold.state] <= 1;
      if (gd) begin
        done_once   <= 1;
        last_double <= gold.is_d;
      end
    end
    if (!i_rst_n || i_kill || gd) begin
      active <= 0;
      age <= 0;
    end else if (i_start) begin
      active <= 1;
      age <= 1;
    end else if (active) age <= age + 1'b1;
    if (seen) begin
      assert ({gi, gd} == {di, dd} && gi == !active && age <= 21);
      assert (gold.state == dut.state);
      if (killed) assert (gi && di);
      if (gd) begin
        assert ({gr, gf} == {dr, df});
        cover (i_kill);
        cover (done_once && last_double && gold.is_d);
        cover (gf.nx && gf.uf);
        cover (gf.of);
        cover (!gf.nx && !gf.nv && gr[62:52] == 0);
        for (int k = 1; k <= 7; k++) cover (kill_phase[k]);
      end
      if (!gi) begin
        assert (!dut.is_h && !dut.is_sqrt);
        assert ({gold.a_q, gold.b_q, gold.is_d, gold.rm_q} ==
                       {dut.a_q, dut.b_q, dut.is_d, dut.rm_q});
      end
      // Bound time to completion at each phase, including optional NORM.
      unique case (gold.state)
        0: assert (age == 0);
        1: assert (age == 1);
        2: assert (age == 2);
        3: assert (age <= 3);
        4: begin
          assert (gold.steps > 0 && gold.steps <= (gold.is_d ? 14 : 7));
          assert (age + 6'(gold.steps) <= 18);
          assert (gold.mult[0] == 0);
          for (int m = 1; m < 16; m++) assert (gold.mult[m] == dut.mult[m]);
        end
        5: assert (age <= 18 && gold.steps == 0);
        6: assert (age <= 19);
        7: assert (age <= 20);
      endcase
      // The unit registers the sign one cycle later, from its operand registers.
      if (!gi) assert (gold.sign_q == (gold.state == 1 ? dut.sign_a ^ dut.sign_b : dut.sign_q));
      if (gold.state >= 2) begin
        assert ({gold.ma, gold.mb, gold.lza_q, gold.lzb_q} ==
                {dut.ma, dut.mb, dut.lza_q, dut.lzb_q});
        assert (dut.exp_diff_q == gold.exp_diff_q + $signed(gold.is_d ? 14'd1023 : 14'd127));
        assert ({gold.sp_nan_q, gold.sp_nv_q, gold.sp_dz_q, gold.sp_inf_q, gold.sp_zero_q} ==
                {dut.sp_nan_q, dut.sp_nv_q, dut.sp_dz_q, dut.sp_inf_q, dut.sp_zero_q});
      end
      if (gold.state == 4 || gold.state == 5) begin
        assert (dut.eq == gold.exp_diff_q + gold.exp_adjust_q);
        if (gold.steps != (gold.is_d ? 14 : 7))
          assert (gold.eq == gold.exp_diff_q + gold.exp_adjust_q);
        assert ({{1'b0, gold.steps}, gold.rem, gold.quo} == {dut.steps, dut.rem, dut.quo});
        if (gold.steps != (gold.is_d ? 14 : 7)) assert (gold.eq == dut.eq);
      end
      if (gold.state == 4) begin
        assert (gold.digit == dut.digit && gold.trial[0] == dut.trial[0]);
        cover (gold.digit == 0 && gold.rem != 0);
        cover (gold.digit == 15);
      end
      if (gold.state == 6 && !(gold.sp_nan_q || gold.sp_inf_q || gold.sp_zero_q))
        assert ({gold.r_m, gold.r_rnd, gold.r_stk, gold.r_tiny, gold.r_e} ==
                {dut.r_m, dut.r_rnd, dut.r_stk, dut.r_tiny, dut.r_e});
      cover (i_start && killed && i_rst_n && !i_kill);
      cover (gold.state == 2);
      cover (gold.state == 1 && gold.special);
    end
  end
endmodule
