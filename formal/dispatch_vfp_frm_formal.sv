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

// One known head. Use the real registered geometry, dispatch allocation
// and ROB. A single CDB completion services the allocated tag.
module dispatch_vfp_frm_formal #(
    parameter bit Rounding = 1,
    parameter bit Vector = 1,
    parameter bit Queued = 1,
    parameter bit Registered = 1
) (
    input logic clk,
    input logic [31:0] bits,
    input logic [2:0] frm,
    input logic [1:0] width,
    input logic [3:0] test_id,
    input logic [7:0] restart,
    input logic scalar_mode,
    dyn
);
  import riscv_pkg::*;
  logic [3:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk)
    if (cycle != 0)
      assume ($stable({bits, frm, width, test_id, restart, scalar_mode, dyn}));

  wire rst = cycle == 0;
  wire issue = cycle == 2;
  wire scalar = Rounding && scalar_mode;
  wire [15:0] start = Rounding ? 0 : 16'(restart);
  logic [31:0] word;
  logic [8:0] vt;
  logic forbid;
  from_id_to_ex_t d;
  wire [5:0] f = word[31:26];
  wire [2:0] form = word[14:12];
  wire [4:0] sub = word[19:15];
  // Operations for which dispatch checks frm. BF16 widening (subcode 13)
  // is exact, but dispatch traps on a reserved frm for this encoding.
  logic dynamic_mode;
  always_comb begin
    case (f)
      0, 1, 2, 3, 32, 33, 36, 39, 40, 41, 42, 43, 44, 45, 46, 47,
      48, 49, 50, 51, 52, 54, 56, 59, 60, 61, 62, 63:
      dynamic_mode = 1;
      18:
      dynamic_mode = sub <= 3 || sub == 8 || sub == 9 || sub == 13 ||
          (sub >= 16 && sub <= 20) || sub == 29;
      19: dynamic_mode = sub == 0 || sub == 5;
      default: dynamic_mode = 0;
    endcase
    if (scalar) dynamic_mode = dyn;
    else if (form != 1 && form != 5) dynamic_mode = 0;
  end
  always_comb begin
    vt = 9'h10;
    forbid = 1;
    case (test_id)
      0: begin
        word = 32'h42056857;
        vt   = 9'h18;
      end
      1: word = 32'h42055457;
      2: begin
        word   = 32'h42801557;
        forbid = 0;
      end
      3: begin
        word   = 32'h42802557;
        forbid = 0;
      end
      4: word = 32'h42882557;
      5: word = 32'h4288a557;
      6: word = 32'h028c0857;
      7: begin
        word   = 32'h9e803857;
        forbid = 0;
      end
      8: begin
        word   = 32'ha28c2857;
        forbid = 0;
      end
      9: begin
        word = 32'h328c2857;
        forbid = 0;
        vt = 9'h18;
      end
      10: begin
        word   = 32'ha6812877;
        forbid = 0;
      end
      default: word = 32'h028c1857;
    endcase
    if (Rounding) begin
      word = scalar ? (dyn ? 32'h0020f1d3 : 32'h002081d3) : bits;
      vt = {4'b0, width, 3'b0};
      forbid = 0;
    end
    d = '0;
    d.is_real = 1;
    d.insn_bits = word;
    d.instruction = instr_t'(word);
    d.is_fp_instruction = scalar || form == 1 || form == 5;
    if (scalar) d.instruction_operation = FADD_S;
    else if (word[6:0] == 7'h77) d.instruction_operation = VARITH_C;
    else if (form == 1 && f == 16) d.instruction_operation = VTOF;
    else if (form == 2 && f == 16) d.instruction_operation = VTOX;
    else if (form == 5) d.instruction_operation = VARITH_F;
    else if (form == 6) d.instruction_operation = VARITH_X;
    else d.instruction_operation = VARITH;
    case (d.instruction_operation)
      FADD_S, VARITH_F: d.rs_type = RS_FP;
      VTOX, VTOF, VARITH_C: d.rs_type = RS_NONE;
      default: d.rs_type = RS_INT;
    endcase
  end
  logic ready, geometry;
  logic [1:0] ok;
  vec_dispatch_legality legality (
      .i_clk(clk),
      .i_rst(rst),
      .i_head_valid(cycle == 1),
      .i_head_insn(word),
      .i_vtype(vt),
      .i_vstart(start),
      .i_vtype_valid(1'b1),
      .i_pop(issue),
      .i_flush(1'b0),
      .o_ready(ready),
      .o_illegal(geometry),
      .o_restart_ok(ok)
  );
  reorder_buffer_alloc_req_t req;
  reorder_buffer_alloc_resp_t response;
  reorder_buffer_cdb_write_t cdb;
  logic [ReorderBufferTagWidth-1:0] tag;
  always_comb begin
    cdb = '0;
    cdb.valid = cycle == 4;
    cdb.tag = tag;
  end
  dispatch #(
      .VECTOR(Vector),
      .REGISTERED_QUEUE_CLASSES(Registered),
      .QUEUED_RESTART_CHECK(Queued)
  ) dispatch_dut (
      .i_clk(clk),
      .i_rst_n(!rst),
      .i_from_id_to_ex(d),
      .i_vtype_spec(vt),
      .i_vec_arith_illegal(geometry),
      .i_vec_restart_ok(ok),
      .i_slot1_rs_select(4'b0001 << d.rs_type),
      .i_vec_lmul_illegal('0),
      .i_vec_restart_forbidden(vector_restart_forbidden(d, Vector, 256)),
      .i_vec_vstart_nonzero(start != 0),
      .i_slot2_is_vector('0),
      .i_copy_ld('0),
      .i_valid(issue),
      .i_from_id_to_ex_2('0),
      .i_valid_2('0),
      .i_rs1_addr('0),
      .i_rs2_addr('0),
      .i_fp_rs3_addr('0),
      .i_rs1_addr_2('0),
      .i_rs2_addr_2('0),
      .i_fp_rs3_addr_2('0),
      .i_frm_csr(frm),
      .i_rob_alloc_resp(response),
      .i_rob_alloc_resp_2('0),
      .i_int_src1('0),
      .i_int_src2('0),
      .i_fp_src1('0),
      .i_fp_src2('0),
      .i_fp_src3('0),
      .i_int_src1_2('0),
      .i_int_src2_2('0),
      .i_fp_src1_2('0),
      .i_fp_src2_2('0),
      .i_fp_src3_2('0),
      .i_int_rf_rs1_data('0),
      .i_int_rf_rs2_data('0),
      .i_int_rf_rs1_data_2('0),
      .i_int_rf_rs2_data_2('0),
      .i_checkpoint_available('0),
      .i_checkpoint_alloc_id('0),
      .i_ras_tos('0),
      .i_ras_valid_count('0),
      .i_rob_full('0),
      .i_int_rs_full('0),
      .i_mul_rs_full('0),
      .i_mem_rs_full('0),
      .i_fp_rs_full('0),
      .i_lq_full('0),
      .i_sq_full('0),
      .i_rob_full_for_2('0),
      .i_int_rs_full_for_2('0),
      .i_mul_rs_full_for_2('0),
      .i_mem_rs_full_for_2('0),
      .i_fp_rs_full_for_2('0),
      .i_lq_full_for_2('0),
      .i_sq_full_for_2('0),
      .i_flush('0),
      .i_hold('0),
      .o_rob_alloc_req(req)
  );
  reorder_buffer #(
      .VECTOR(Vector)
  ) rob (
      .i_clk(clk),
      .i_rst_n(!rst),
      .i_alloc_req(req),
      .i_alloc_req_2('0),
      .i_cdb_write(cdb),
      .i_cdb_write_2('0),
      .i_cdb_match_tag(tag),
      .i_cdb_match_tag_2('0),
      .i_store_complete_valid('0),
      .i_store_complete_tag('0),
      .i_branch_update('0),
      .i_checkpoint_valid('0),
      .i_checkpoint_id('0),
      .i_widen_commit_ok('0),
      .i_commit_hold('0),
      .i_result_held('0),
      .i_sq_committed_empty('0),
      .i_fence_i_sync_done('0),
      .i_csr_done('0),
      .i_trap_taken(cycle >= 6),
      .i_mret_done('0),
      .i_mepc('0),
      .i_sepc('0),
      .i_dpc('0),
      .i_interrupt_pending('0),
      .i_priv(2'b11),
      .i_counter_blocked('0),
      .i_stimecmp_blocked('0),
      .i_mireg_illegal('0),
      .i_stateen_blocked('0),
      .i_sireg_illegal('0),
      .i_stopei_illegal('0),
      .i_sret_illegal('0),
      .i_sfence_illegal('0),
      .i_wfi_illegal('0),
      .i_priv_is_u('0),
      .i_debug_mode('0),
      .i_mcounteren('0),
      .i_mstatus_fs_off('0),
      .i_mstatus_vs_off(1'b0),
      .i_frm(frm),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_flush_all('0),
      .i_flush_after_head_commit('0),
      .i_replay_set_mask('0),
      .i_sfence_cap_valid('0),
      .i_sfence_cap_tag('0),
      .i_sfence_cap_data('0),
      .i_early_recovery_en('0),
      .i_early_recovery_tag('0),
      .i_bypass_tag_1('0),
      .i_bypass_tag_2('0),
      .i_bypass_tag_3('0),
      .i_bypass_tag_4('0),
      .i_bypass_tag_5('0),
      .i_bypass_tag_6('0),
      .o_alloc_resp(response)
  );
  wire  committed = cycle >= 4 && (rob.o_commit_comb.valid || (rob.o_trap_pending && cycle == 6));
  wire  fault = (forbid && start != 0) || (frm > 4 && dynamic_mode);
  logic seen;
  always @(posedge clk) begin
    if (cycle < 14) cycle <= cycle + 1;
    if (!Rounding) begin
      assume (frm == 0 && test_id <= 11);
      if (!Vector) assume (test_id == 0 || (test_id >= 3 && test_id <= 7));
      if (test_id == 8) assume (restart < 8);
    end else if (!scalar) begin
      assume (bits[6:0] == 7'h57 && vector_fp_ok(bits));
      assume (!vector_fp_illegal(vt, bits));
    end
    if (rst) seen <= 0;
    if (issue) begin
      assert (ready && req.alloc_valid && rob.alloc_en);
      assert (req.insn_bits == word);
      assert (req.fp_dyn_rm == dynamic_mode);
      assert (req.vec_illegal == (forbid && start != 0));
      assert (rob.alloc_legality_fault_data == fault);
      if (fault) assert (rob.alloc_exc_cause_data == 2);
      tag <= response.alloc_tag;
    end
    if (cycle == 3) begin
      assert (rob.head_idx == tag && rob.head_valid);
      assert (rob.head_exception == fault);
      if (fault) assert (rob.head_exc_cause == 2);
    end
    if (!rst && fault) assert (!rob.o_commit_comb.valid);
    if (committed) begin
      assert (!seen);
      if (fault)
        assert (rob.head_idx == tag && rob.o_trap_cause == 2 && rob.o_trap_insn == word);
        else
          assert (rob.o_commit_comb.valid && rob.o_commit_comb.tag == tag &&
                   !rob.o_commit_comb.exception);
      seen <= 1;
    end
    if (cycle == 13) assert (seen);
    cover (issue && req.alloc_valid);
    cover (committed && fault);
    cover (committed && !fault);
  end
  if (Rounding) begin : g_rounding
    for (genvar m = 0; m < 8; m++)
    always @(posedge clk) cover (committed && !scalar && dynamic_mode && frm == m);
    always @(posedge clk) begin
      cover (committed && scalar && dyn);
      cover (committed && scalar && !dyn);
      cover (committed && word == 32'h428011d7 && frm == 5 && vt == 16);
      cover (committed && f == 6'h00 && form == 1 && !scalar);
      cover (committed && f == 6'h00 && form == 5 && !scalar);
      cover (committed && f == 6'h01 && form == 1 && !scalar);
      cover (committed && f == 6'h02 && form == 1 && !scalar);
      cover (committed && f == 6'h02 && form == 5 && !scalar);
      cover (committed && f == 6'h03 && form == 1 && !scalar);
      cover (committed && f == 6'h04 && form == 1 && !scalar);
      cover (committed && f == 6'h04 && form == 5 && !scalar);
      cover (committed && f == 6'h05 && form == 1 && !scalar);
      cover (committed && f == 6'h06 && form == 1 && !scalar);
      cover (committed && f == 6'h06 && form == 5 && !scalar);
      cover (committed && f == 6'h07 && form == 1 && !scalar);
      cover (committed && f == 6'h08 && form == 1 && !scalar);
      cover (committed && f == 6'h08 && form == 5 && !scalar);
      cover (committed && f == 6'h09 && form == 1 && !scalar);
      cover (committed && f == 6'h09 && form == 5 && !scalar);
      cover (committed && f == 6'h0a && form == 1 && !scalar);
      cover (committed && f == 6'h0a && form == 5 && !scalar);
      cover (committed && f == 6'h0e && form == 5 && !scalar);
      cover (committed && f == 6'h0f && form == 5 && !scalar);
      cover (committed && f == 6'h10 && form == 1 && !scalar);
      cover (committed && f == 6'h10 && form == 5 && !scalar);
      cover (committed && f == 6'h17 && form == 5 && !scalar);
      cover (committed && f == 6'h18 && form == 1 && !scalar);
      cover (committed && f == 6'h18 && form == 5 && !scalar);
      cover (committed && f == 6'h19 && form == 1 && !scalar);
      cover (committed && f == 6'h19 && form == 5 && !scalar);
      cover (committed && f == 6'h1b && form == 1 && !scalar);
      cover (committed && f == 6'h1b && form == 5 && !scalar);
      cover (committed && f == 6'h1c && form == 1 && !scalar);
      cover (committed && f == 6'h1c && form == 5 && !scalar);
      cover (committed && f == 6'h1d && form == 5 && !scalar);
      cover (committed && f == 6'h1f && form == 5 && !scalar);
      cover (committed && f == 6'h20 && form == 1 && !scalar);
      cover (committed && f == 6'h20 && form == 5 && !scalar);
      cover (committed && f == 6'h21 && form == 5 && !scalar);
      cover (committed && f == 6'h24 && form == 1 && !scalar);
      cover (committed && f == 6'h24 && form == 5 && !scalar);
      cover (committed && f == 6'h27 && form == 5 && !scalar);
      cover (committed && f == 6'h28 && form == 1 && !scalar);
      cover (committed && f == 6'h28 && form == 5 && !scalar);
      cover (committed && f == 6'h29 && form == 1 && !scalar);
      cover (committed && f == 6'h29 && form == 5 && !scalar);
      cover (committed && f == 6'h2a && form == 1 && !scalar);
      cover (committed && f == 6'h2a && form == 5 && !scalar);
      cover (committed && f == 6'h2b && form == 1 && !scalar);
      cover (committed && f == 6'h2b && form == 5 && !scalar);
      cover (committed && f == 6'h2c && form == 1 && !scalar);
      cover (committed && f == 6'h2c && form == 5 && !scalar);
      cover (committed && f == 6'h2d && form == 1 && !scalar);
      cover (committed && f == 6'h2d && form == 5 && !scalar);
      cover (committed && f == 6'h2e && form == 1 && !scalar);
      cover (committed && f == 6'h2e && form == 5 && !scalar);
      cover (committed && f == 6'h2f && form == 1 && !scalar);
      cover (committed && f == 6'h2f && form == 5 && !scalar);
      cover (committed && f == 6'h30 && form == 1 && !scalar);
      cover (committed && f == 6'h30 && form == 5 && !scalar);
      cover (committed && f == 6'h31 && form == 1 && !scalar);
      cover (committed && f == 6'h32 && form == 1 && !scalar);
      cover (committed && f == 6'h32 && form == 5 && !scalar);
      cover (committed && f == 6'h33 && form == 1 && !scalar);
      cover (committed && f == 6'h34 && form == 1 && !scalar);
      cover (committed && f == 6'h34 && form == 5 && !scalar);
      cover (committed && f == 6'h36 && form == 1 && !scalar);
      cover (committed && f == 6'h36 && form == 5 && !scalar);
      cover (committed && f == 6'h38 && form == 1 && !scalar);
      cover (committed && f == 6'h38 && form == 5 && !scalar);
      cover (committed && f == 6'h3c && form == 1 && !scalar);
      cover (committed && f == 6'h3c && form == 5 && !scalar);
      cover (committed && f == 6'h3d && form == 1 && !scalar);
      cover (committed && f == 6'h3d && form == 5 && !scalar);
      cover (committed && f == 6'h3e && form == 1 && !scalar);
      cover (committed && f == 6'h3e && form == 5 && !scalar);
      cover (committed && f == 6'h3f && form == 1 && !scalar);
      cover (committed && f == 6'h3f && form == 5 && !scalar);
      cover (committed && !scalar && f == 6'h12 && sub == 0);
      cover (committed && !scalar && f == 6'h12 && sub == 1);
      cover (committed && !scalar && f == 6'h12 && sub == 2);
      cover (committed && !scalar && f == 6'h12 && sub == 3);
      cover (committed && !scalar && f == 6'h12 && sub == 6);
      cover (committed && !scalar && f == 6'h12 && sub == 7);
      cover (committed && !scalar && f == 6'h12 && sub == 8);
      cover (committed && !scalar && f == 6'h12 && sub == 9);
      cover (committed && !scalar && f == 6'h12 && sub == 10);
      cover (committed && !scalar && f == 6'h12 && sub == 11);
      cover (committed && !scalar && f == 6'h12 && sub == 12);
      cover (committed && !scalar && f == 6'h12 && sub == 14);
      cover (committed && !scalar && f == 6'h12 && sub == 15);
      cover (committed && !scalar && f == 6'h12 && sub == 16);
      cover (committed && !scalar && f == 6'h12 && sub == 17);
      cover (committed && !scalar && f == 6'h12 && sub == 18);
      cover (committed && !scalar && f == 6'h12 && sub == 19);
      cover (committed && !scalar && f == 6'h12 && sub == 20);
      cover (committed && !scalar && f == 6'h12 && sub == 21);
      cover (committed && !scalar && f == 6'h12 && sub == 22);
      cover (committed && !scalar && f == 6'h12 && sub == 23);
      cover (committed && !scalar && f == 6'h13 && sub == 0);
      cover (committed && !scalar && f == 6'h13 && sub == 4);
      cover (committed && !scalar && f == 6'h13 && sub == 5);
      cover (committed && !scalar && f == 6'h13 && sub == 16);
    end
    if (Bf16Mac) begin : g_bf16_mac_cover
      always @(posedge clk) begin
        cover (committed && f == 6'h3b && form == 1 && !scalar);
        cover (committed && f == 6'h3b && form == 5 && !scalar);
      end
    end
    if (VectorZvfbfmin) begin : g_bf16_cvt_cover
      always @(posedge clk) begin
        cover (committed && !scalar && f == 6'h12 && sub == 13);
        cover (committed && !scalar && f == 6'h12 && sub == 29);
      end
    end
  end else begin : g_restart
    for (genvar k = 0; k < 12; k++)
    if (Vector || k == 0 || (k >= 3 && k <= 7))
      always @(posedge clk) cover (committed && test_id == k && start == 1);
  end
endmodule
