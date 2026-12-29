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

// Overapproximate RS opcodes. Require only the appropriate credit. Flush and
// kill are unrestricted, including launch and DONE. Against the frozen
// pre-change references, exclude half-precision arithmetic, PIPE=1 valid FSQRT
// issues (routed to fp_div_unit), SHIM=1 PIPE=1 fast scalar FP operations
// (routed to fp_shim's inlined 2-stage fast pipeline), and (for SHIM=1,
// PIPE=1) divider early-out edges (pow2_div_hit in S_SETUP and rem_zero_exit
// in S_DIV). Excluded scalar FDIV/FSQRT arithmetic is verified in
// fp_leaf_ieee_equiv; excluded fast scalar FP operations are verified
// bit-for-bit against fp_engine in fp_shim_fast_pipe_equiv.
module fp_engine_area_equiv_formal #(
    parameter bit SHIM = 0,
    parameter bit PIPE = 0,
    parameter bit SQUASH = 0,
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    raw_rst_n,
    raw_kill,
    i_flush,
    i_flush_en,
    i_pipe_accepted,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    i_rob_head_tag,
    input logic [68:0] raw_div,
    other_div,
    input logic [247:0] raw_terms,
    other_terms,
    input riscv_pkg::rs_issue_t raw_issue
);
  import riscv_pkg::*;
  logic seen = 0;
  logic i_rst_n, kill;
  rs_issue_t i_rs_issue;
  if (COVER_MODE && !SHIM) begin : g_witness
    // Issue one operation at a time. Examples 0-14 follow the class
    // encoding. Then issue a subnormal root, cancel in MUL, DIV, SQRT
    // and RSHIFT, and run FCLASS to completion after the last kill.
    logic [4:0] example = 0;
    wire  [5:0] state = g_engine.gold.state_q;
    always @(posedge i_clk) if (seen && (g_engine.gd || kill)) example <= example + 1'b1;
    always_comb begin
      i_rst_n = seen;
      i_rs_issue = '0;
      i_rs_issue.valid = seen && g_engine.gi && example <= 20;
      i_rs_issue.src1_value = 64'h3ff0000000000000;
      i_rs_issue.src2_value = 64'h3ff0000000000000;
      i_rs_issue.src3_value = 64'h3fe0000000000000;
      i_rs_issue.op = FCLASS_D;
      kill = 0;
      case (example)
        0: i_rs_issue.op = PIPE ? FCLASS_D : FADD_D;
        1, 16: begin
          i_rs_issue.op = PIPE ? FCLASS_D : FMUL_D;
          kill = example == 16 && state == 5;
        end
        2: i_rs_issue.op = PIPE ? FCLASS_D : FMADD_D;
        3, 17: begin
          i_rs_issue.op = PIPE ? FCLASS_D : FDIV_D;
          kill = example == 17 && state == 12;
        end
        4, 15, 18: begin
          i_rs_issue.op = PIPE ? FCLASS_D : FSQRT_D;
          if (!PIPE && example == 15) i_rs_issue.src1_value = 64'h0008000000000000;
          kill = !PIPE && example == 18 && state == 15;
        end
        19: begin
          i_rs_issue.op = PIPE ? FCVTMOD_W_D : FSQRT_D;
          if (PIPE) begin
            i_rs_issue.rm = 1;
            i_rs_issue.src1_value = 64'h3ff8000000000000;
          end
          kill = state == 8;
        end
        5: begin
          i_rs_issue.op = FCVT_S_D;
          i_rs_issue.src1_value = 64'h3690000000000000;  // subnormal dst stays on iterative path.
        end
        6: i_rs_issue.op = FCVT_D_L;
        7: begin
          i_rs_issue.op = FCVTMOD_W_D;
          i_rs_issue.rm = 1;
          i_rs_issue.src1_value = 64'h43f0000000000000;  // 2**64 needs a left shift.
        end
        8: i_rs_issue.op = FEQ_D;
        9: i_rs_issue.op = FMIN_D;
        10: kill = g_engine.gd;
        11: i_rs_issue.op = FSGNJ_D;
        12: i_rs_issue.op = FMV_X_D;
        13: i_rs_issue.op = FMV_D_X;
        14: begin
          i_rs_issue.op = FROUND_D;
          i_rs_issue.src1_value = 64'hbfd0000000000000;  // -0.25 rounds to -0.
        end
        default: i_rs_issue.op = FCLASS_D;
      endcase
    end
  end else begin : g_symbolic
    assign i_rst_n = raw_rst_n;
    assign kill = raw_kill;
    assign i_rs_issue = raw_issue;
  end
  instr_op_e op;
  assign op = i_rs_issue.op;
  wire divide = op == FDIV_S || op == FDIV_D;
  wire sqrt_op = op == FSQRT_S || op == FSQRT_D;
  wire arithmetic = op inside {FADD_S, FSUB_S, FMUL_S, FMADD_S, FMSUB_S, FNMADD_S,
      FNMSUB_S, FADD_D, FSUB_D, FMUL_D, FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D};
  wire fast_op = op inside {FSGNJ_S, FSGNJN_S, FSGNJX_S, FSGNJ_D, FSGNJN_D, FSGNJX_D, FMIN_S,
      FMAX_S, FMIN_D, FMAX_D, FMINM_S, FMAXM_S, FMINM_D, FMAXM_D, FEQ_S, FLT_S, FLE_S, FEQ_D,
      FLT_D, FLE_D, FLTQ_S, FLEQ_S, FLTQ_D, FLEQ_D, FCLASS_S, FCLASS_D, FMV_X_W, FMV_X_D, FMV_X_H,
      VARITH_F, FMV_W_X, FMV_D_X, FMV_H_X, FLI_S, FLI_D, FLI_H};
  // The reference has no half-precision arithmetic. The format bit selects it
  // beside the operations listed here. It is free beside all others, where it
  // has no effect.
  wire half = i_rs_issue.jalr_imm[FpHalfFmtBit];
  wire has_half = op inside {FADD_S, FSUB_S, FMUL_S, FDIV_S, FSQRT_S, FMADD_S, FMSUB_S, FNMADD_S,
      FNMSUB_S, FSGNJ_S, FSGNJN_S, FSGNJX_S, FMIN_S, FMAX_S, FMINM_S, FMAXM_S, FEQ_S, FLT_S, FLE_S,
      FLTQ_S, FLEQ_S, FCLASS_S, FROUND_S, FROUNDNX_S, FCVT_W_S, FCVT_WU_S, FCVT_L_S, FCVT_LU_S,
      FCVT_S_W, FCVT_S_WU, FCVT_S_L, FCVT_S_LU};

  // The reference uses the multi-cycle shifter for finite FP-to-integer
  // conversions (other than FCVTMOD.W.D) and normal format conversions.
  // Exclude launches that enter the fast conversion paths while keeping
  // special operands, FCVTMOD.W.D, and subnormal format conversions in lockstep.
  function automatic logic is_fast_fcvt_dec(input logic [3:0] cls_i, input logic src_d,
                                            input logic src_h, input logic dst_d, input logic dst_h,
                                            input logic int_w, input logic int_u, input logic alt,
                                            input logic [63:0] v);
    logic box_ok, sign, exp_zero, e_max, frac_zero, special, widen;
    logic [10:0] e;
    logic signed [13:0] ea, limit, emin;
    begin
      is_fast_fcvt_dec = 1'b0;
      box_ok = src_h ? (&v[63:16]) : (&v[63:32]);
      e = src_d ? v[62:52] : (src_h ? (box_ok ? {6'b0, v[14:10]} : 11'h01F) :
          (box_ok ? {3'b0, v[30:23]} : 11'h0FF));
      e_max = src_d ? (&e) : (src_h ? (&e[4:0]) : (&e[7:0]));
      exp_zero = (e == '0);
      frac_zero = src_d ? (v[51:0] == '0) : (src_h ? (v[9:0] == '0) : (v[22:0] == '0));
      sign = src_d ? v[63] : (box_ok && (src_h ? v[15] : v[31]));
      ea = $signed({3'b0, exp_zero ? 11'd1 : e}) -
          (src_d ? 14'sd1023 : (src_h ? 14'sd15 : 14'sd127));
      if (cls_i == 4'd7 && !alt) begin
        limit = int_w ? 14'sd31 : 14'sd63;
        special = e_max || (exp_zero && frac_zero) || (ea > limit) ||
            ((ea == limit) && !(int_u ^ sign));
        is_fast_fcvt_dec = !special;
      end else if (cls_i == 4'd5) begin
        widen = (dst_d && !src_d) || (!dst_d && !dst_h && src_h);
        emin = dst_d ? -14'sd1022 : (dst_h ? -14'sd14 : -14'sd126);
        is_fast_fcvt_dec = !e_max && !exp_zero && (widen || (ea >= emin));
      end
    end
  endfunction

  function automatic logic is_fast_fcvt_op(input instr_op_e fop, input logic [63:0] v);
    logic [3:0] cls_i;
    logic src_d, src_h, dst_d, dst_h, int_w, int_u;
    begin
      cls_i = 4'd0;
      if (fop inside {FCVT_W_S, FCVT_WU_S, FCVT_L_S, FCVT_LU_S,
                      FCVT_W_D, FCVT_WU_D, FCVT_L_D, FCVT_LU_D})
        cls_i = 4'd7;
      else if (fop inside {FCVT_D_S, FCVT_S_H, FCVT_D_H, FCVT_S_D, FCVT_H_S, FCVT_H_D})
        cls_i = 4'd5;
      src_d = fop inside {FCVT_W_D, FCVT_WU_D, FCVT_L_D, FCVT_LU_D, FCVT_S_D, FCVT_H_D};
      src_h = fop inside {FCVT_S_H, FCVT_D_H};
      dst_d = fop inside {FCVT_D_S, FCVT_D_H};
      dst_h = fop inside {FCVT_H_S, FCVT_H_D};
      int_w = fop inside {FCVT_W_S, FCVT_WU_S, FCVT_W_D, FCVT_WU_D};
      int_u = fop inside {FCVT_WU_S, FCVT_LU_S, FCVT_WU_D, FCVT_LU_D};
      is_fast_fcvt_op = is_fast_fcvt_dec(cls_i, src_d, src_h, dst_d, dst_h, int_w, int_u, 1'b0, v);
    end
  endfunction

  always @(posedge i_clk) begin
    if (!seen) assume (!i_rst_n);
    if (i_rs_issue.valid)
      assume (!(half && has_half) && !is_fast_fcvt_op(op, i_rs_issue.src1_value));
    if (PIPE && i_rs_issue.valid) assume (!sqrt_op && !(SHIM && fast_op));
    seen <= 1;
  end
  if (!SHIM) begin : g_engine
    logic gi, gd, di, dd, outstanding, killed;
    logic [63:0] gr, dr;
    fp_flags_t gf, df;
    logic [9:0] age;
    logic [36:0] visited;
    instr_op_e owner;
    wire start = i_rs_issue.valid;
    // The standalone engine cancels an operation in progress. An idle
    // launch still takes effect when kill and start arrive together.
    wire cancel = kill && !gi;
    gold_fp_engine gold (
        .i_clk,
        .i_rst_n,
        .i_start(start),
        .i_kill(kill),
        .i_op(op),
        .i_rm(i_rs_issue.rm),
        .i_src1(i_rs_issue.src1_value),
        .i_src2(i_rs_issue.src2_value),
        .i_src3(i_rs_issue.src3_value),
        .i_fli_index(i_rs_issue.imm[4:0]),
        .o_idle(gi),
        .o_done(gd),
        .o_result(gr),
        .o_flags(gf)
    );
    fp_engine #(
        .ENABLE_FMA_DIV(!PIPE)
    ) dut (
        .i_clk,
        .i_rst_n,
        .i_start(start),
        .i_kill(kill),
        .i_op(op),
        .i_rm(i_rs_issue.rm),
        .i_src1(i_rs_issue.src1_value),
        .i_src2(i_rs_issue.src2_value),
        .i_src3(i_rs_issue.src3_value),
        .i_fli_index(i_rs_issue.imm[4:0]),
        .i_half(half),
        .o_idle(di),
        .o_done(dd),
        .o_result(dr),
        .o_flags(df)
    );
    if (!COVER_MODE) begin : g_invariants
      `define REF gold
      `define IMP dut
      `include "fp_engine_lockstep.svh"
      `undef REF
      `undef IMP
      `include "fp_engine_progress.svh"
    end
    logic [36:0] kill_states;
    logic reissued;
    always @(posedge i_clk) begin
      if (i_rst_n && start) assume (gi && !(PIPE && (arithmetic || divide || sqrt_op)));
      killed <= !i_rst_n || cancel;
      if (!i_rst_n) begin
        kill_states <= 0;
        reissued <= 0;
      end else if (cancel) kill_states[gold.state_q] <= 1;
      else if (start && killed) reissued <= 1;
      if (!i_rst_n || cancel || gd) begin
        outstanding <= 0;
        visited <= 0;
        age <= 0;
      end else if (start) begin
        owner <= op;
        outstanding <= 1;
        age <= 1;
      end else if (outstanding) begin
        age <= age + 1'b1;
        visited[gold.state_q] <= 1;
      end
      if (seen) begin
        assert (gold.state_q == dut.state_q && {gi, gd} == {di, dd});
        assert (outstanding == !gi && age < 512);
        if (killed) assert (di);
        if (!gi) begin
          assert (gold.dec_q == dut.dec_q && gold.rm_q == dut.rm_q);
          assert (!(gold.state_q inside {13, 19, 25, 26, 27}));
          if (PIPE) begin
            assert (gold.dec_q.cls >= 5);
            assert (!(gold.state_q inside {3, 5, 6, 7, 9, 10, 11, 12, 14, 15, 16, 17, 18}));
            if (gold.state_q == 32) assert (!gold.eff_sub_q && !dut.eff_sub_q);
          end
        end
        if (cancel) begin
          assert (gold.state_d == 0 && dut.state_d == 0);
        end else if (gold.state_q == 1) begin
          if (gold.dec_q.cls inside {8, 9, 10, 11, 12, 13}) assert (gold.state_d == 33);
          if (gold.dec_q.cls == 6) assert (gold.state_d == (gold.fast_i2f_int == 0 ? 33 : 34));
        end
        if (!cancel && gold.state_q == 34) assert (gold.state_d == 35);
        if (!cancel && gold.state_q == 35) assert (gold.state_d == 33);
        if (gold.state_q == 4) assert ({gold.x_q, gold.ex_q} == {dut.x_q, dut.ex_q});
        if (gold.state_q inside {7, 8, 14, 15, 16, 17, 20, 21, 22, 23, 24, 28, 29, 30, 31, 32, 36})
        begin
          assert (gold.r_q == dut.r_q);
          // A zero FMA product bypasses the product exponent load. Alignment
          // uses the addend exponent if nonzero, or packs an exact zero.
          if (gold.dec_q.cls == 2 && gold.zr_q && gold.r_q == 0 &&
              gold.state_q inside {7, 28, 32}) begin
            assert (dut.zr_q);
            if (gold.state_q != 7) assert (gold.zx_q && dut.zx_q);
            if (gold.state_q == 32) assert (gold.zero_res_q && dut.zero_res_q);
          end else assert (gold.e_q == dut.e_q);
        end
        if (gold.state_q == 8 || gold.state_q == 36) assert (gold.sh_cnt_q == dut.sh_cnt_q);
        if (gold.state_q inside {12, 15, 16, 17, 18})
          assert ({gold.q_q, gold.cnt_q} == {dut.q_q, dut.cnt_q});
        if (gold.state_q == 18) assert (gold.rem_nz_q == dut.rem_nz_q);
        if (gold.state_q == 5 && gold.cnt_q == 0) assert (gold.mul_prod == dut.mul_prod);
        if (gd) begin
          assert ({gr, gf} == {dr, df});
          cover (kill);
          cover (visited[8] && visited[28]);
          cover (visited[36]);
          cover (visited[32] && gr == 64'h8000000000000000);
          cover (visited[35]);
          cover (reissued && kill_states[8]);
          for (int c = 5; c <= 14; c++) cover (gold.dec_q.cls == c);
        end
      end
    end
    if (!PIPE) begin : g_full
      always @(posedge i_clk)
        if (seen && gd) begin
          for (int c = 0; c <= 4; c++) cover (gold.dec_q.cls == c);
          cover (owner == FSQRT_D && visited[15] && gold.opa_q[62:52] == 0);
          cover (owner == FSQRT_D && visited[15] && gold.opa_q[62:52] != 0);
          cover (visited[5] && visited[9]);
          cover (reissued && kill_states[5]);
          cover (reissued && kill_states[12]);
          cover (reissued && kill_states[15]);
        end
    end
  end else begin : g_shim
    fu_complete_t gc, dc, gp, dp;
    logic gb, db, gpb, dpb, ga, da, gw, dw, wake;
    logic [ReorderBufferTagWidth-1:0] gt, dt, saved_tag;
    logic [63:0] gv, dv;
    logic flushed, reused;
    gold_fp_shim #(
        .LAUNCH_SQUASH(SQUASH),
        .PIPELINE(PIPE)
    ) gold (
        .i_clk,
        .i_rst_n,
        .i_rs_issue,
        .i_pipe_accepted,
        .i_flush,
        .i_flush_en,
        .i_flush_tag,
        .i_rob_head_tag,
        .o_fu_complete(gc),
        .o_fu_busy(gb),
        .o_pipe_complete(gp),
        .o_pipe_busy(gpb),
        .o_pipe_active(ga),
        .o_fwd_wake_valid(gw),
        .o_fwd_wake_tag(gt),
        .o_fwd_value(gv)
    );
    fp_shim #(
        .LAUNCH_SQUASH(SQUASH),
        .PIPELINE(PIPE)
    ) dut (
        .i_clk,
        .i_rst_n,
        .i_rs_issue,
        .i_pipe_accepted,
        .i_flush,
        .i_flush_en,
        .i_flush_tag,
        .i_rob_head_tag,
        .o_fu_complete(dc),
        .o_fu_busy(db),
        .o_pipe_complete(dp),
        .o_pipe_busy(dpb),
        .o_pipe_active(da),
        .o_fwd_wake_valid(dw),
        .o_fwd_wake_tag(dt),
        .o_fwd_value(dv)
    );
    if (!COVER_MODE) begin : g_invariants
      `define REF gold.u_engine
      `define IMP dut.u_engine
      `include "fp_engine_lockstep.svh"
      `undef REF
      `undef IMP
      always @(posedge i_clk) if (seen && !gold.eng_idle) assert (gold.tag_q == dut.tag_q);
      if (PIPE) begin : g_parallel
        `include "fp_shim_lockstep.svh"
      end
    end
    always @(posedge i_clk) begin
      wake <= i_rst_n && gw;
      if (!i_rst_n) begin
        flushed <= 0;
        reused  <= 0;
      end else begin
        if (i_rs_issue.valid) begin
          assume (PIPE && arithmetic ? !gpb : !gb);
          if (PIPE) assume (!sqrt_op && !fast_op);
        end
        if (gold.kill) begin
          saved_tag <= gold.tag_q;
          flushed   <= 1;
        end
        if (flushed && gold.start && !gold.launch_flushed && i_rs_issue.rob_tag == saved_tag)
          reused <= 1;
      end
      if (seen) begin
        assert ({gb, gpb, ga, gw, gc.valid, gp.valid} == {db, dpb, da, dw, dc.valid, dp.valid});
        assert ({gold.start, gold.kill, gold.squash_q, gold.e_idle, gold.e_done,
                 gold.d_idle, gold.d_done} ==
                {dut.start, dut.kill, dut.squash_q, dut.e_idle, dut.e_done,
                 dut.d_idle, dut.d_done});
        assert (dut.is_pipe_op == (PIPE && (arithmetic || fast_op)) &&
            dut.is_div_op == (PIPE && (divide || sqrt_op)));
        assert (dut.u_engine.i_start == (gold.start && !(PIPE && divide)));
        if (PIPE && dut.u_engine.i_start) assert (!arithmetic && !fast_op && !divide && !sqrt_op);
        if (gc.valid) assert (gc == dc);
        if (gp.valid) assert (gp == dp);
        if (gw) assert (gt == dt);
        if (wake) assert (gv == dv);
        cover (gc.valid && reused);
        cover (gold.kill && i_flush_en);
        cover (gold.kill && i_flush);
        cover (gc.valid && gold.kill);
      end
    end
    if (PIPE) begin : g_real_pipe
      always @(posedge i_clk)
        if (i_rst_n) begin
          assume (!(dut.g_div_unit.u_div.state == 3 && dut.g_div_unit.u_div.pow2_div_hit));
          assume (!(dut.g_div_unit.u_div.state == 4 && dut.g_div_unit.u_div.rem_zero_exit));
        end
      always @(posedge i_clk)
        if (seen) begin
          assert (dut.g_div_unit.u_div.i_start == (gold.start && divide));
          assert (dut.g_pipe.pipe_in == (i_rs_issue.valid && arithmetic));
          assert (dut.g_pipe.fast_trk_valid == '0 && dut.g_pipe.fast_skid_count == '0);
          assert ({dut.g_pipe.trk_valid, dut.g_pipe.fifo_pop, dut.g_pipe.fifo_push,
                 dut.g_pipe.fifo_count, dut.g_pipe.fifo_wr_ptr, dut.g_pipe.fifo_rd_ptr} ==
                {gold.g_pipe.trk_valid, gold.g_pipe.fifo_pop, gold.g_pipe.fifo_push,
                 gold.g_pipe.fifo_count, gold.g_pipe.fifo_wr_ptr, gold.g_pipe.fifo_rd_ptr});
          for (int k = 0; k < FpPipeDepth; k++)
          if (gold.g_pipe.trk_valid[k])
            assert ({gold.g_pipe.trk_tag[k], gold.g_pipe.trk_flushed[k]} ==
                    {dut.g_pipe.trk_tag[k], dut.g_pipe.trk_flushed[k]});
          cover (gp.valid && !i_pipe_accepted);
          cover (gold.g_pipe.fifo_push && gold.g_pipe.fifo_pop);
          cover (gold.g_pipe.pipe_in && gb);
          cover (gold.d_done);
          cover (gold.g_pipe.pipe_in && op == FADD_S);
          cover (gold.g_pipe.pipe_in && op == FSUB_S);
          cover (gold.g_pipe.pipe_in && op == FMUL_S);
          cover (gold.g_pipe.pipe_in && op == FMADD_S);
          cover (gold.g_pipe.pipe_in && op == FMSUB_S);
          cover (gold.g_pipe.pipe_in && op == FNMADD_S);
          cover (gold.g_pipe.pipe_in && op == FNMSUB_S);
          cover (gold.g_pipe.pipe_in && op == FADD_D);
          cover (gold.g_pipe.pipe_in && op == FSUB_D);
          cover (gold.g_pipe.pipe_in && op == FMUL_D);
          cover (gold.g_pipe.pipe_in && op == FMADD_D);
          cover (gold.g_pipe.pipe_in && op == FMSUB_D);
          cover (gold.g_pipe.pipe_in && op == FNMADD_D);
          cover (gold.g_pipe.pipe_in && op == FNMSUB_D);
        end
    end
  end
endmodule
