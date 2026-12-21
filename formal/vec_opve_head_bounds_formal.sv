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

// A legal group reaches the head with either an older retiring arithmetic
// instruction or pending CSR updates. Record the generation across retries.
module vec_opve_head_bounds_formal (
    input logic clk,
    input logic [15:0] vl,
    start,
    input logic fast,
    retry,
    abandon,
    prior_fault
);
  localparam int T = riscv_pkg::ReorderBufferTagWidth;
  (* anyseq *) logic grant;
  logic [5:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk)
    if (cycle != 0)
      assume ($stable({vl, start, fast, retry, abandon, prior_fault}));

  wire rst = cycle == 0;
  wire flush = retry && cycle == 6;
  wire [T-1:0] head = T'(retry && cycle > 6 ? 4 : 2);
  wire allocate = cycle == 2 || (retry && cycle == 7);
  wire older = cycle == 5 && fast;
  wire present = cycle >= 5 && (!retry || cycle < 6 || cycle >= 10);
  wire safe = present && !(abandon && cycle == 7);
  wire [31:0] word = 32'ha6812877;
  wire [15:0] live = fast && !prior_fault && cycle > 5 ? 0 : start;
  logic legal_ready, illegal;
  vec_dispatch_legality u_legality (
      .i_clk(clk),
      .i_rst(rst),
      .i_head_valid(allocate),
      .i_head_insn(word),
      .i_vtype(9'h10),
      .i_vstart(live),
      .i_vtype_valid(1'b1),
      .i_pop(legal_ready),
      .i_flush(flush),
      .o_ready(legal_ready),
      .o_illegal(illegal)
  );
  vec_unit #(
      .VLEN(256)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_fatal_stop('0),
      .i_alloc(cycle == 1 || legal_ready),
      .i_alloc_tag(cycle == 1 ? 1 : head),
      .i_alloc_is_varith(1'b1),
      .i_alloc_fault(legal_ready && illegal),
      .i_alloc_is_vtox('0),
      .i_alloc_is_vmem('0),
      .i_alloc_is_vload('0),
      .i_alloc_is_vcfg('0),
      .i_alloc_vtype(9'h10),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(cycle == 1 ? 32'h028c0857 : word),
      .i_alloc_2('0),
      .i_alloc_tag_2('0),
      .i_commit_valid(older),
      .i_commit_tag(1),
      .i_commit_exception(prior_fault),
      .i_commit_value('0),
      .i_vcfg_commit_valid('0),
      .i_vl(vl),
      .i_vtype(9'h10),
      .i_vstart(live),
      .i_vxrm('0),
      .i_frm('0),
      .i_alloc_is_vfscalar('0),
      .i_fp_read_data('0),
      .i_head_tag(head),
      .i_rob_empty(!present),
      .i_head_safe(safe),
      .i_flush_all(flush),
      .i_flush_spec('0),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_csr_wb_pending('0),
      .i_sq_committed_empty('0),
      .i_int_take_armed('0),
      .i_rf_read_data('0),
      .i_translate('0),
      .i_eff_priv_u('0),
      .i_sum('0),
      .i_mxr('0),
      .i_pm_mode(riscv_pkg::pm_mode_t'(0)),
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
      .i_grant(grant && (!retry || cycle > 6))
  );
  logic owned, sampled, was_fast, generation, finished;
  logic [T-1:0] saved_tag;
  logic [ 31:0] saved_word;
  logic [15:0] length, index;
  wire older_arith = dut.i_commit_valid && dut.is_varith_q[dut.i_commit_tag] &&
                     !dut.i_commit_exception;
  wire fault = |length[1:0] || |index[1:0];
  always @(posedge clk) begin
    if (cycle < 32) cycle <= cycle + 1;
    assume (vl <= 8);
    if (!rst && legal_ready) assert (!illegal);
    if (rst || flush) begin
      owned <= 0;
      sampled <= 0;
      finished <= 0;
    end else begin
      if (dut.xs == 0 && dut.xs_start) begin
        assert (dut.group_fast == (dut.group_head && older_arith));
        assert (dut.group_head && dut.insn_q[head] == word);
        owned <= 1;
        generation <= cycle > 6;
        saved_tag <= head;
        saved_word <= dut.insn_q[head];
        sampled <= older_arith;
        was_fast <= older_arith;
        if (older_arith) begin
          length <= vl;
          index  <= 0;
        end
      end
      if (dut.xs == 1 && dut.xwait_q == 1) begin
        if (dut.vtox_backend_ready && safe && saved_tag == head) begin
          sampled <= 1;
          length  <= vl;
          index   <= live;
        end else begin
          owned   <= 0;
          sampled <= 0;
        end
      end
      if (dut.xs == 3) begin
        assert (owned && sampled && saved_tag == head && dut.vtox_tag_q == saved_tag);
        assert (dut.xi == saved_word && dut.vtox_only_complete.value == saved_word);
        assert (dut.vtox_only_complete.valid && dut.vtox_only_complete.exception == fault);
        if (fault) assert (dut.vtox_only_complete.exc_cause == 2);
        if (dut.vtox_done) begin
          finished <= 1;
          owned <= 0;
          sampled <= 0;
        end
        cover (was_fast && fault);
        cover (was_fast && start != 0 && !fault);
        cover (!was_fast && !length[1:0] && |index[1:0] && fault);
        cover (!was_fast && !fault && prior_fault);
        cover (!grant);
        cover (generation && retry && dut.vtox_done);
      end
      if (finished && fault) assert (!dut.push);
      cover (dut.xs == 1 && dut.xwait_q == 1 && !safe);
    end
  end
endmodule
