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

// Bind to the CPU so that the raw registered commit, vector unit, CSR
// address, scalar reports and trap/step controls share the same history.
module vec_fp_roll_csr_formal (
    input logic clk,
    rst,
    raw_valid,
    raw_exception,
    unit_valid,
    unit_exception,
    input logic commit_arith,
    staged,
    pending,
    csr_commit,
    fp_report,
    scalar_report,
    input logic suppressed,
    forwarded,
    step,
    trap,
    redirect,
    issuing,
    rolling,
    input logic [11:0] address,
    input logic [2:0] op,
    frm,
    unit_frm,
    input logic [4:0] fp_flags,
    scalar_flags,
    accrued,
    input logic [7:0] data
);
  logic past = 0;
  logic [7:0] previous, merged;
  logic [4:0] next_flags;
  logic [2:0] next_frm;
  wire access_flags = csr_commit &&
      (address == riscv_pkg::CsrFflags || address == riscv_pkg::CsrFcsr);
  always_comb begin
    case (address)
      riscv_pkg::CsrFflags: previous = {3'b0, accrued};
      riscv_pkg::CsrFrm: previous = {5'b0, frm};
      default: previous = {frm, accrued};
    endcase
    case (op[1:0])
      1: merged = data;
      2: merged = previous | data;
      3: merged = previous & ~data;
      default: merged = previous;
    endcase
    next_flags = accrued | (fp_report ? fp_flags : 5'd0);
    if (scalar_report && !suppressed && !(csr_commit && address == riscv_pkg::CsrFrm && !fp_report))
      next_flags |= scalar_flags;
    if (access_flags) next_flags = merged[4:0];
    next_frm = frm;
    if (csr_commit && address == riscv_pkg::CsrFrm) next_frm = merged[2:0];
    if (csr_commit && address == riscv_pkg::CsrFcsr) next_frm = merged[7:5];
  end
  always @(posedge clk) begin
    past <= 1;
    if (!past) assume (rst);
    if (past) begin
      p_raw : assert (unit_valid == raw_valid && unit_exception == raw_exception);
      p_staged : assert (staged == $past(!rst && commit_arith));
      p_exception : assert (!raw_exception || !commit_arith);
      p_mode : assert (vec_pkg::FpRolling || !rolling);
      p_frm_path : assert (frm == unit_frm);
      p_fflags : assert (accrued == ($past(rst) ? 0 : $past(next_flags)));
      p_frm : assert (frm == ($past(rst) ? 0 : $past(next_frm)));
      p_suppress : assert (suppressed == $past(!rst && access_flags && forwarded));
      if (!rst) begin
        p_wait : assert (!access_flags || !pending);
        p_pending : assert (!fp_report || pending);
        p_nonzero : assert (!fp_report || fp_flags != 0);
        c_issue : cover (issuing);
        c_report : cover (fp_report && scalar_report);
        c_clear : cover (access_flags && accrued != 0 && next_flags == 0);
        c_frm : cover (csr_commit && address == riscv_pkg::CsrFrm && pending);
        c_redirect : cover (redirect && pending);
        c_trap : cover (trap && pending);
        c_step : cover (step && pending);
        if (vec_pkg::FpRolling) c_rolling : cover (rolling);
      end
    end
  end
endmodule

bind cpu_ooo vec_fp_roll_csr_formal fp_status (
    .clk(i_clk),
    .rst(rst_self),
    .raw_valid(rob_commit.valid),
    .raw_exception(rob_commit.exception),
    .unit_valid(gen_vector_unit.u_vec_unit.i_commit_valid),
    .unit_exception(gen_vector_unit.u_vec_unit.i_commit_exception),
    .commit_arith(gen_vector_unit.u_vec_unit.varith_commit_only),
    .staged(gen_vector_unit.u_vec_unit.cpush_valid_q),
    .pending(vec_csr_pending[1]),
    .csr_commit(csr_commit_fire),
    .fp_report(vec_fp_flags_valid),
    .scalar_report(csr_file_inst.i_fp_flags_valid),
    .suppressed(csr_file_inst.fflags_suppress_forwarded_wb),
    .forwarded(csr_file_inst.i_fp_flags_ma_valid || csr_file_inst.i_fp_flags_wb_valid),
    .step(step_done_q),
    .trap(trap_taken),
    .redirect(flush_all),
    .issuing(gen_vector_unit.u_vec_unit.pop_fp_exec),
    .rolling(gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.roll_q),
    .address(rob_commit.csr_addr),
    .op(rob_commit.csr_op),
    .frm(csr_file_inst.frm),
    .unit_frm(gen_vector_unit.u_vec_unit.i_frm),
    .fp_flags(vec_fp_flags),
    .scalar_flags(csr_file_inst.i_fp_flags),
    .accrued(csr_file_inst.fflags),
    .data(csr_write_data_from_commit[7:0])
);
