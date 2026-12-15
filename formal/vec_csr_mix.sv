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

// A single program drives the production queue and both execution engines.
// Only the order of the final divide and saturating add is symbolic.
module vec_csr_mix (
    input logic i_clk,
    input logic reverse_order
);
  logic [7:0] n = 0;
  logic rev;
  wire i_rst = n == 0;
  always_ff @(posedge i_clk) begin
    n <= n + 1'b1;
    if (i_rst) rev <= reverse_order;
  end
  function automatic logic [31:0] op(input logic [5:0] funct, input logic [4:0] a,
                                     input logic [4:0] b, input logic [2:0] kind,
                                     input logic [4:0] dest);
    return {funct, 1'b1, a, b, kind, dest, 7'h57};
  endfunction
  localparam logic [31:0] Divide   = op(6'h20, 10, 11, 1, 8);
  localparam logic [31:0] Saturate = op(6'h20, 13, 13, 0, 12);
  logic [31:0] insn;
  always_comb begin
    case (n)
      1: insn = op(6'h17, 0, 1, 4, 10);
      2: insn = op(6'h17, 0, 1, 4, 11);
      3: insn = op(6'h17, 0, 1, 4, 13);
      4: insn = rev ? Saturate : Divide;
      5: insn = rev ? Divide : Saturate;
      default: insn = '0;
    endcase
  end
  wire [4:0] head = n < 7 ? 0 : n < 8 ? 1 : n < 9 ? 2 : n < 32 ? 3 : n < 33 ? 4 : 5;
  wire commit_valid = (n >= 7 && n <= 9) || n == 32 || n == 33;
  vec_unit #(
      .VLEN(256)
  ) dut (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop('0),
      .i_alloc(n >= 1 && n <= 5),
      .i_alloc_tag(5'(n - 1)),
      .i_alloc_is_varith(1'b1),
      .i_alloc_fault('0),
      .i_alloc_is_vtox('0),
      .i_alloc_is_vmem('0),
      .i_alloc_is_vload('0),
      .i_alloc_is_vcfg('0),
      .i_alloc_vtype(9'h10),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(insn),
      .i_alloc_2('0),
      .i_alloc_tag_2('0),
      .i_commit_valid(commit_valid),
      .i_commit_tag(head - 5'd1),
      .i_commit_exception('0),
      .i_commit_value(n == 7 ? 64'h3f800000 : n == 9 ? 64'hffffffff : 0),
      .i_vcfg_commit_valid('0),
      .i_vl(16'd1),
      .i_vtype(9'h10),
      .i_vstart('0),
      .i_vxrm('0),
      .i_frm('0),
      .i_alloc_is_vfscalar('0),
      .i_fp_read_data('0),
      .i_head_tag(head),
      .i_rob_empty(n <= 1 || n >= 33),
      .i_head_safe(1'b1),
      .i_flush_all('0),
      .i_flush_spec('0),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_csr_wb_pending('0),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed('0),
      .i_rf_read_data('0),
      .i_translate('0),
      .i_eff_priv_u('0),
      .i_sum('0),
      .i_mxr('0),
      .i_pm_mode(riscv_pkg::EnvcfgPmmOff),
      .i_tlb_invalidate('0),
      .i_walk_req_ready('0),
      .i_walk_resp_valid('0),
      .i_walk_resp('0),
      .i_lc_req_ready('0),
      .i_lc_resp_valid('0),
      .i_lc_resp_id('0),
      .i_lc_resp_data('0),
      .i_lc_resp_error('0),
      .i_unc_port_ready('0),
      .i_unc_resp_valid('0),
      .i_unc_resp_data('0),
      .i_unc_resp_error('0),
      .i_grant(1'b1)
  );
  wire [1:0] add = n == 32 ? (rev ? 2'b01 : 2'b10) : n == 33 ? (rev ? 2'b10 : 2'b01) : 2'b00;
  wire [1:0] pulse = {dut.o_fp_flags_valid, dut.o_vxsat_set};
  logic [1:0] due, seen;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      due  <= 0;
      seen <= 0;
    end else begin
      due  <= (due | add) & ~(seen &{2{dut.eng_idle}});
      seen <= seen | pulse;
      p_effects : assert (dut.o_csr_pending == (due | add));
      p_once : assert ((pulse & (~due | seen)) == 0);
      if (dut.o_fp_flags_valid) p_dz : assert (dut.o_fp_flags == 5'd8);
      if (n == 6 || n == 7 || n == 8 || n == 31 || n == 32) p_room : assert (!dut.o_commit_hold);
      if (dut.count_q != 0 && dut.e_insn == Saturate && !rev && !seen[1])
        p_wait_fp : assert (!dut.pop_int_exec);
      c_int_wait :
      cover (!rev && dut.count_q != 0 && dut.e_insn == Saturate &&
                       dut.u_engine.u_fp_exec.context_busy && !seen[1]);
      c_both : cover (due == 3 && dut.o_fp_flags_valid && !rev);
      c_only_sat : cover (!rev && seen == 2 && due == 1);
      c_only_fp : cover (rev && seen == 1 && due == 2);
      c_end_fs : cover (!rev && seen == 3 && due == 0);
      c_end_sf : cover (rev && seen == 3 && due == 0);
      if (n == 155) p_program_drained : assert (seen == 3 && due == 0);
    end
  end
endmodule
