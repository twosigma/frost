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

// Starts depend only on reference idle. A kill in DONE does not suppress
// that cycle's sampled completion. Both machines must be idle on the next.
module fp_div_unit_opt_equiv_formal (
    input logic i_clk,
    i_rst_n,
    i_start,
    i_kill,
    dbl,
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
      if (!gi)
        assert ({gold.a_q, gold.b_q, gold.is_d, gold.rm_q} ==
                       {dut.a_q, dut.b_q, dut.is_d, dut.rm_q});
      if (gold.state == 4 || gold.state == 5) begin
        assert ({gold.steps, gold.rem, gold.quo} == {dut.steps, dut.rem, dut.quo});
        if (gold.steps != (gold.is_d ? 14 : 7)) assert (gold.eq == dut.eq);
      end
      if (gold.state == 4) begin
        assert (gold.digit == dut.digit && gold.trial[0] == dut.trial[0]);
        cover (gold.digit == 0 && gold.rem != 0);
        cover (gold.digit == 15);
      end
      cover (i_start && killed && i_rst_n && !i_kill);
      cover (gold.state == 2);
      cover (gold.state == 1 && gold.special);
    end
  end
endmodule
