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


// fp_div_unit_opt_equiv proves result and flag equality on DONE for
// the actual old and new dividers, given reset on the first edge, starts
// only while idle, and excluding half-precision division, FSQRT, S_SETUP
// power-of-2 divisor early-out (pow2_div_hit), and S_DIV registered
// zero-remainder early-out (rem_zero_exit); those paths are verified
// independently in fp_leaf_ieee_equiv. Discharge that protocol and pin
// correspondence here (with PIPE=1 excluding valid FSQRT issues as well).
// Keep both real FSMs (including the special and subnormal paths). Share
// only a completed payload. Idle values are unrelated.
`define GD gold.g_div_unit.u_div
`define DD dut.g_div_unit.u_div
(* keep *) wire [68:0] div_result = gold.d_done && dut.d_done ? raw_div : other_div;
always @(posedge i_clk) begin
  assert ({`GD.i_rst_n, `DD.i_rst_n} == {2{i_rst_n}});
  if (seen) begin
    assert (gold.d_idle || gold.e_idle);
    assert ({`GD.i_start,`GD.i_kill,`GD.i_op,`GD.i_rm,`GD.i_src1,`GD.i_src2} ==
            {`DD.i_start,`DD.i_kill,`DD.i_op,`DD.i_rm,`DD.i_src1,`DD.i_src2});
    if (i_rst_n && `GD.i_start) assert (gold.d_idle);
    if (i_rst_n && `DD.i_start && `DD.i_half) assert (`DD.i_op == FDIV_D);
    assert (`GD.state == `DD.state);
    if (!gold.d_idle) begin
      assert (!`DD.is_h && !`DD.is_sqrt);
      assert ({`GD.a_q, `GD.b_q, `GD.is_d} == {`DD.a_q, `DD.b_q, `DD.is_d});
    end
    if (`GD.state == 4) assert ({1'b0, `GD.steps} == `DD.steps && `GD.steps > 0);
  end
end
`undef GD
`undef DD

// Compare occupied FIFO entries only. The payload RAM is not reset.
// The distance from the read pointer wraps modulo sixteen.
`define GP gold.g_pipe
`define DP dut.g_pipe
wire [5:0] occupancy = `GP.fifo_count + $countones(`GP.trk_valid);
always @(posedge i_clk)
  if (seen) begin
    assert (occupancy <= 16 && gpb == (occupancy == 16));
    assert (`DP.fast_trk_valid == '0 && `DP.fast_skid_count == '0 && !`DP.fwd_from_fast_q);
    assert (`GP.fifo_wr_ptr == 4'(`GP.fifo_rd_ptr + `GP.fifo_count));
    for (int k = 0; k < 16; k++)
    if (4'(k - `GP.fifo_rd_ptr) < `GP.fifo_count) begin
      assert ({`GP.fifo_tag[k], `GP.fifo_flushed[k]} == {`DP.fifo_tag[k], `DP.fifo_flushed[k]});
      assert (`GP.u_fifo_payload.ram[k] == `DP.u_fifo_payload.ram[k]);
    end
  end

// Keep every arithmetic stage, abstracting the identical combinational
// products by congruence at the four partial products of stage two.
`define G gold.g_pipe.u_pipe
`define D dut.g_pipe.u_pipe
wire same = {`G.r1_ma, `G.r1_mb} == {`D.r1_ma, `D.r1_mb};
(* keep *) wire [247:0] pipe_terms = same ? raw_terms : other_terms;
always @(posedge i_clk)
  if (seen) begin
    assert (!(`GP.trk_valid & `D.g_half.half_q));
    if (`GP.trk_valid[0]) begin
      assert (`G.r1_a == `D.r1_a);
      assert (`G.r1_b == `D.r1_b);
      assert (`G.r1_c == `D.r1_c);
      assert (`G.r1_d == `D.r1_d);
      assert (`G.r1_mul == `D.r1_mul);
      assert (`G.r1_neg_prod == `D.r1_neg_prod);
      assert (`G.r1_neg_c == `D.r1_neg_c);
      assert (`G.r1_rm == `D.r1_rm);
      assert (`G.r1_ma == `D.r1_ma);
      assert (`G.r1_mb == `D.r1_mb);
    end
    if (`GP.trk_valid[1]) begin
      assert (`G.r2_t00 == `D.r2_t00);
      assert (`G.r2_t01 == `D.r2_t01);
      assert (`G.r2_t10 == `D.r2_t10);
      assert (`G.r2_t11 == `D.r2_t11);
      assert (`G.r2_mc == `D.r2_mc);
      assert (`G.r2_mc_tz == `D.r2_mc_tz);
      assert (`G.r2_shamt == `D.r2_shamt);
      assert (`G.r2_bt == `D.r2_bt);
      assert (`G.r2_d == `D.r2_d);
      assert (`G.r2_sp == `D.r2_sp);
      assert (`G.r2_sc == `D.r2_sc);
      assert (`G.r2_sub == `D.r2_sub);
      assert (`G.r2_prod_zero == `D.r2_prod_zero);
      assert (`G.r2_c_zero == `D.r2_c_zero);
      assert (`G.r2_res_nan == `D.r2_res_nan);
      assert (`G.r2_res_inf == `D.r2_res_inf);
      assert (`G.r2_res_inf_sign == `D.r2_res_inf_sign);
      assert (`G.r2_nv == `D.r2_nv);
      assert (`G.r2_rm == `D.r2_rm);
    end
    if (`GP.trk_valid[2]) begin
      assert (`G.r3_pa == `D.r3_pa);
      assert (`G.r3_pb == `D.r3_pb);
      assert (`G.r3_cw == `D.r3_cw);
      assert (`G.r3_barrier == `D.r3_barrier);
      assert (`G.r3_bt == `D.r3_bt);
      assert (`G.r3_d == `D.r3_d);
      assert (`G.r3_sp == `D.r3_sp);
      assert (`G.r3_sc == `D.r3_sc);
      assert (`G.r3_sub == `D.r3_sub);
      assert (`G.r3_both_zero == `D.r3_both_zero);
      assert (`G.r3_res_nan == `D.r3_res_nan);
      assert (`G.r3_res_inf == `D.r3_res_inf);
      assert (`G.r3_res_inf_sign == `D.r3_res_inf_sign);
      assert (`G.r3_nv == `D.r3_nv);
      assert (`G.r3_rm == `D.r3_rm);
    end
    if (`GP.trk_valid[3]) begin
      assert (`G.r4_s1 == `D.r4_s1);
      assert (`G.r4_s2 == `D.r4_s2);
      assert (`G.r4_barrier == `D.r4_barrier);
      assert (`G.r4_bt == `D.r4_bt);
      assert (`G.r4_d == `D.r4_d);
      assert (`G.r4_sp == `D.r4_sp);
      assert (`G.r4_sc == `D.r4_sc);
      assert (`G.r4_sub == `D.r4_sub);
      assert (`G.r4_both_zero == `D.r4_both_zero);
      assert (`G.r4_res_nan == `D.r4_res_nan);
      assert (`G.r4_res_inf == `D.r4_res_inf);
      assert (`G.r4_res_inf_sign == `D.r4_res_inf_sign);
      assert (`G.r4_nv == `D.r4_nv);
      assert (`G.r4_rm == `D.r4_rm);
    end
    if (`GP.trk_valid[4]) begin
      assert (`G.r5_mag == `D.r5_mag);
      assert (`G.r5_lz == `D.r5_lz);
      assert (`G.r5_tz == `D.r5_tz);
      assert (`G.r5_zero == `D.r5_zero);
      assert (`G.r5_bt == `D.r5_bt);
      assert (`G.r5_d == `D.r5_d);
      assert (`G.r5_sign == `D.r5_sign);
      assert (`G.r5_zero_sign == `D.r5_zero_sign);
      assert (`G.r5_res_nan == `D.r5_res_nan);
      assert (`G.r5_res_inf == `D.r5_res_inf);
      assert (`G.r5_res_inf_sign == `D.r5_res_inf_sign);
      assert (`G.r5_nv == `D.r5_nv);
      assert (`G.r5_rm == `D.r5_rm);
    end
    if (`GP.trk_valid[5]) begin
      assert (`G.r6_top == `D.r6_top);
      assert (`G.r6_ebase == `D.r6_ebase);
      assert (`G.r6_stk_d == `D.r6_stk_d);
      assert (`G.r6_xstk_d == `D.r6_xstk_d);
      assert (`G.r6_stk_s == `D.r6_stk_s);
      assert (`G.r6_xstk_s == `D.r6_xstk_s);
      assert (`G.r6_zero == `D.r6_zero);
      assert (`G.r6_d == `D.r6_d);
      assert (`G.r6_sign == `D.r6_sign);
      assert (`G.r6_zero_sign == `D.r6_zero_sign);
      assert (`G.r6_res_nan == `D.r6_res_nan);
      assert (`G.r6_res_inf == `D.r6_res_inf);
      assert (`G.r6_res_inf_sign == `D.r6_res_inf_sign);
      assert (`G.r6_nv == `D.r6_nv);
      assert (`G.r6_rm == `D.r6_rm);
    end
    if (`GP.trk_valid[6]) begin
      assert (`G.r7_result == `D.r7_result);
      assert (`G.r7_flags == `D.r7_flags);
    end
  end
`undef G
`undef D
`undef GP
`undef DP
