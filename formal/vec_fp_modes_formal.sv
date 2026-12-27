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

// One executor with the shared-port form and both read-aheads enabled. Three
// flags can redirect the source addresses: dot_pair_q for an instruction that
// shares its ports with a packed dot, roll_q for the FP read-ahead and
// bf_roll_q for the BF16 one. Every input is free in every clock, including the
// lane results, the read grants and the instruction, so the checks hold for any
// program. Two facts are assumed about the caller: it presents an instruction
// only when the executor is ready, and it shares the ports only of vfcvt.f.x.v,
// vfmacc.vv and vfwmul.vf with complete unmasked groups. vec_pair_bf16 checks both
// on vec_unit for its programs.
module vec_fp_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  (* anyseq *) logic [77:0] any;
  assign {o_pmu_normalize, o_ready, o_ready_next, o_valid, o_latency, o_result, o_flags} = any;
endmodule

// verilog_lint: waive module-filename
module vec_fp_fma_lite_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  vec_fp_lane #(
      .EXECUTOR_ONLY(EXECUTOR_ONLY)
  ) u_impl (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_kind,
      .i_op,
      .i_aw,
      .i_bw,
      .i_dw,
      .i_rm,
      .i_signed(1'b0),
      .i_neg_prod,
      .i_neg_add,
      .i_a,
      .i_b,
      .i_c,
      .o_pmu_normalize(),
      .o_ready,
      .o_ready_next,
      .o_valid,
      .o_latency,
      .o_result,
      .o_flags
  );
endmodule

// verilog_lint: waive module-filename
module vec_ordered_sum (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_acc,
    output logic o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  (* anyseq *) logic [69:0] any;
  assign {o_valid, o_result, o_flags} = any;
endmodule

module vec_fp_modes_formal #(
    parameter int unsigned VLEN  = 256,
    parameter int unsigned LANES = 4
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_prepare,
    i_overlap,
    i_pair,
    i_rd_grant,
    i_wr_grant,
    i_next_a,
    i_next_b,
    i_selected_fp,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    i_next_a_rw_mask,
    i_next_a_wr_mask,
    i_next_b_rw_mask,
    i_next_b_wr_mask,
    input logic [3:0][VLEN-1:0] i_rdata,
    input logic [3:0][4:0] i_selected_addr
);
  logic past_valid = 1'b0;
  logic ready, req_next, rd_done;
  logic [3:0][4:0] raddr;
  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(LANES),
      .VRF_REG_DATA(1),
      .REGISTERED_HAZARD(1),
      .EXTERNAL_READ_MUX(1),
      .DOT_PAIR(1)
  ) x (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(i_valid),
      .i_prepare(i_prepare),
      .i_overlap(i_overlap),
      .i_insn(i_insn),
      .i_sew(i_sew),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .i_scalar(i_scalar),
      .i_frm(i_frm),
      .i_rw_mask(i_rw_mask),
      .i_wr_mask(i_wr_mask),
      .i_next_a(i_next_a),
      .i_next_a_rw_mask(i_next_a_rw_mask),
      .i_next_a_wr_mask(i_next_a_wr_mask),
      .i_next_b(i_next_b),
      .i_next_b_rw_mask(i_next_b_rw_mask),
      .i_next_b_wr_mask(i_next_b_wr_mask),
      .i_pair(i_pair),
      .i_rd_grant(i_rd_grant),
      .i_wr_grant(i_wr_grant),
      .o_ready(ready),
      .o_raddr(raddr),
      .i_rdata(i_rdata),
      .i_selected_addr(i_selected_addr),
      .i_selected_fp(i_selected_fp),
      .o_rd_req_next(req_next),
      .o_rd_done(rd_done)
  );
  // Every write of raddr_q other than the load at acceptance.
  localparam int Address = 4, Stream = 15;
  wire bf16 = riscv_pkg::vector_bf16(x.insn_q);
  // While rebuilding a stalled read, keep the same instruction eligible
  // and exclude every other owner of the address ports.
  wire read_ahead = x.roll_q || x.roll_retry_q;
  wire step = x.state == Stream && x.stream_step && x.eff_group_end && x.step_registers &&
      !x.eff_final_stream && (!x.mask_skip || (4'(x.skip_next_grp_q) == (4'(x.cur_grp_q) + 4'd1)));
  wire [4:0] sources = {
    x.bf_roll_request, x.request_next, x.prefetch_candidate, x.state == Address, step
  };
  initial assert (x.LANES == LANES && x.Pair && x.Rolling && (x.Bf16Rolling == (LANES == 2)));
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) assume (i_rst);
    if (i_valid) assume (ready);
    if (i_valid && i_pair)
      assume (i_insn[6:0] == 7'h57 && i_insn[25] && (i_vl == 32 || (VLEN == 512 && i_vl == 64)) &&
              i_vstart == 0 &&
              ((i_sew == 2 && i_insn[14:12] == 1 && i_insn[31:26] == 6'h2c) ||
               (i_sew == 2 && i_insn[14:12] == 1 && i_insn[31:26] == 6'h12 && i_insn[19:15] == 3) ||
               (i_sew == 1 && i_insn[14:12] == 5 && i_insn[31:26] == 6'h38)));
    if (past_valid && !i_rst) begin
      p_one_mode : assert ($onehot0({x.dot_pair_q, read_ahead, x.bf_roll_q, x.sum_q}));
      p_pair_form : assert (!x.dot_pair_q || !bf16);
      p_roll_form : assert (!read_ahead || (x.roll_shape && (!x.Bf16Rolling || !bf16)));
      p_bf_roll_form : assert (!x.bf_roll_q || bf16);
      // Only same-width arithmetic lets a successor read ahead of it.
      p_forwardable :
      assert (!x.forwardable_q[x.context_q] || !(read_ahead || x.dot_pair_q ||
                                                                 (bf16 && x.state != 0)));
      p_one_source : assert ($onehot0(sources));
      p_accept_alone : assert (!x.accept_instruction || !(x.bf_roll_request || x.request_next));
      p_pair_source : assert (!x.dot_pair_q || !(|sources[4:2]));
      p_installed : assert (!x.bf_roll_installed_q || (bf16 && !read_ahead && !x.dot_pair_q));
      p_phase :
      assert (x.pre_q == (x.state == 1) && x.pre2_q == (x.state == 2) &&
                        x.snap_q == (x.state == 3) && x.extract_q == (x.state == 8) &&
                        x.issue_q == (x.state == Stream && !x.sum_q));
      c_pair : cover (x.dot_pair_q && x.state == Stream);
      c_roll : cover (x.roll_q && x.request_next);
      // No single-beat rows at 512. Witness narrow BF16 on the general reader.
      c_mode_extra :
      cover (LANES == 2 ? (x.bf_roll_q && x.bf_roll_request) :
             (x.roll_q && (VLEN == 512 ? bf16 && x.narrowing_d : x.roll_single) && x.request_next));
    end
  end
endmodule
