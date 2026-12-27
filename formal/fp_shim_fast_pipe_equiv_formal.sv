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

// Prove bit-exact equivalence between fp_shim's inlined 2-stage fast scalar FP
// pipeline (PIPELINE=1) and fp_engine across all 36 fast opcodes, half/single/
// double precision, arbitrary 64-bit operands (including NaN-boxing, sNaN/qNaN,
// and signed zeros), all 32 FLI indices, and all rounding modes.
module fp_shim_fast_pipe_equiv_formal (
    input logic i_clk,
    input logic [5:0] i_op_sel,
    input logic i_half,
    input logic [2:0] i_rm,
    input logic [riscv_pkg::FLEN-1:0] i_src1,
    input logic [riscv_pkg::FLEN-1:0] i_src2,
    input logic [4:0] i_fli_index,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_tag
);
  import riscv_pkg::*;

  logic [2:0] step = '0;
  always_ff @(posedge i_clk) if (!(&step)) step <= step + 3'd1;

  wire rst_n = (step != 3'd0);
  wire launch = (step == 3'd1);

  instr_op_e op;
  always_comb begin
    case (i_op_sel)
      6'd0:    op = FSGNJ_S;
      6'd1:    op = FSGNJN_S;
      6'd2:    op = FSGNJX_S;
      6'd3:    op = FSGNJ_D;
      6'd4:    op = FSGNJN_D;
      6'd5:    op = FSGNJX_D;
      6'd6:    op = FMIN_S;
      6'd7:    op = FMAX_S;
      6'd8:    op = FMIN_D;
      6'd9:    op = FMAX_D;
      6'd10:   op = FMINM_S;
      6'd11:   op = FMAXM_S;
      6'd12:   op = FMINM_D;
      6'd13:   op = FMAXM_D;
      6'd14:   op = FEQ_S;
      6'd15:   op = FLT_S;
      6'd16:   op = FLE_S;
      6'd17:   op = FEQ_D;
      6'd18:   op = FLT_D;
      6'd19:   op = FLE_D;
      6'd20:   op = FLTQ_S;
      6'd21:   op = FLEQ_S;
      6'd22:   op = FLTQ_D;
      6'd23:   op = FLEQ_D;
      6'd24:   op = FCLASS_S;
      6'd25:   op = FCLASS_D;
      6'd26:   op = FMV_X_W;
      6'd27:   op = FMV_X_D;
      6'd28:   op = FMV_X_H;
      6'd29:   op = VARITH_F;
      6'd30:   op = FMV_W_X;
      6'd31:   op = FMV_D_X;
      6'd32:   op = FMV_H_X;
      6'd33:   op = FLI_S;
      6'd34:   op = FLI_D;
      6'd35:   op = FLI_H;
      default: op = VARITH_F;
    endcase
  end

  rs_issue_t issue;
  always_comb begin
    issue = '0;
    issue.valid = launch;
    issue.rob_tag = i_rob_tag;
    issue.op = op;
    issue.rm = i_rm;
    issue.src1_value = i_src1;
    issue.src2_value = i_src2;
    issue.imm = XLEN'(i_fli_index);
    issue.jalr_imm[FpHalfFmtBit] = i_half;
  end

  fu_complete_t shim_fu_complete, shim_pipe_complete;
  logic shim_fu_busy;
  logic shim_fwd_wake_valid;
  logic [ReorderBufferTagWidth-1:0] shim_fwd_wake_tag;
  logic [FLEN-1:0] shim_fwd_value;

  fp_shim #(
      .LAUNCH_SQUASH(1'b1),
      .PIPELINE(1'b1)
  ) u_shim (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_rs_issue(issue),
      .o_fu_complete(shim_fu_complete),
      .o_fu_busy(shim_fu_busy),
      .o_pipe_complete(shim_pipe_complete),
      .i_pipe_accepted(1'b1),
      .o_pipe_busy(),
      .o_pipe_active(),
      .o_fwd_wake_valid(shim_fwd_wake_valid),
      .o_fwd_wake_tag(shim_fwd_wake_tag),
      .o_fwd_value(shim_fwd_value),
      .i_flush(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_rob_head_tag('0)
  );

  logic ref_idle, ref_done;
  logic [FLEN-1:0] ref_result;
  fp_flags_t ref_flags;

  fp_engine #(
      .ENABLE_FMA_DIV(1'b0)
  ) u_ref (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_start(launch),
      .i_op(op),
      .i_rm(i_rm),
      .i_src1(i_src1),
      .i_src2(i_src2),
      .i_src3('0),
      .i_fli_index(i_fli_index),
      .i_half(i_half),
      .i_kill(1'b0),
      .o_idle(ref_idle),
      .o_done(ref_done),
      .o_result(ref_result),
      .o_flags(ref_flags)
  );

  instr_op_e launch_op_q;
  logic launch_half_q;
  logic [FLEN-1:0] launch_src1_q;
  logic [ReorderBufferTagWidth-1:0] launch_tag_q;
  logic [FLEN-1:0] ref_res_q;
  fp_flags_t ref_flags_q;

  always_ff @(posedge i_clk) begin
    if (launch) begin
      launch_op_q   <= op;
      launch_half_q <= i_half;
      launch_src1_q <= i_src1;
      launch_tag_q  <= i_rob_tag;
    end
    if (step == 3'd3) begin
      ref_res_q   <= ref_result;
      ref_flags_q <= ref_flags;
    end
  end

  always @(posedge i_clk) begin
    if (rst_n) begin
      p_engine_never_busy : assert (!shim_fu_busy && !shim_fu_complete.valid);
      if (launch) begin
        p_fast_classified :
        assert (u_shim.is_fast_op && u_shim.is_pipe_op && !u_shim.is_fma_op && !u_shim.eng_issue);
      end
      if (step == 3'd2) begin
        p_fast_fwd_wake : assert (shim_fwd_wake_valid && shim_fwd_wake_tag == launch_tag_q);
      end
      if (step == 3'd3) begin
        p_ref_done : assert (ref_done);
        p_fast_tail_direct :
        assert (u_shim.g_pipe.fast_tail_live && u_shim.g_pipe.fast_direct_push);
        p_fast_result_equiv : assert (u_shim.g_pipe.fast_result == ref_result);
        p_fast_fwd_value_equiv : assert (shim_fwd_value == ref_result);
        p_fast_flags_equiv : assert (u_shim.g_pipe.fast_flags == ref_flags);
      end
      if (step == 3'd4) begin
        p_pipe_complete_valid : assert (shim_pipe_complete.valid);
        p_pipe_complete_tag : assert (shim_pipe_complete.tag == launch_tag_q);
        p_pipe_complete_value : assert (shim_pipe_complete.value == ref_res_q);
        p_pipe_complete_flags : assert (shim_pipe_complete.fp_flags == ref_flags_q);

        c_sgnj_h : cover (launch_op_q == FSGNJN_S && launch_half_q);
        c_minmax_nv : cover (launch_op_q == FMIN_D && shim_pipe_complete.fp_flags.nv);
        c_minmaxm_h_nan :
        cover (launch_op_q == FMINM_S && launch_half_q &&
               shim_pipe_complete.value == 64'hFFFF_FFFF_FFFF_7E00);
        c_cmp_quiet_nan :
        cover (launch_op_q == FLTQ_S && !launch_half_q &&
               launch_src1_q == 64'hFFFF_FFFF_7FC0_0000 && !shim_pipe_complete.fp_flags.nv &&
               shim_pipe_complete.value == 64'd0);
        c_fclass_subnormal :
        cover (launch_op_q == FCLASS_D && shim_pipe_complete.value == 64'h0000_0000_0000_0020);
        c_fmv_x_h_neg :
        cover (launch_op_q == FMV_X_H && shim_pipe_complete.value[63:16] == 48'hFFFF_FFFF_FFFF);
        c_fmv_h_x :
        cover (launch_op_q == FMV_H_X && shim_pipe_complete.value[63:16] == 48'hFFFF_FFFF_FFFF);
        c_fli_h :
        cover (launch_op_q == FLI_H && shim_pipe_complete.value == 64'hFFFF_FFFF_FFFF_0100);
        c_varith_f : cover (launch_op_q == VARITH_F && shim_pipe_complete.value == launch_src1_q);
        c_unboxed_single_qnan :
        cover (launch_op_q == FCLASS_S && !launch_half_q &&
               !(&launch_src1_q[63:32]) && shim_pipe_complete.value == 64'h0000_0000_0000_0200);
      end
    end
  end
endmodule : fp_shim_fast_pipe_equiv_formal
