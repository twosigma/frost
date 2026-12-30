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

// Formal harness for decoupled INT stage-2 admission and CDB-adapter handoff.
//
// MODE 0 (prove): Unbounded combinational proof with zero assumptions over
//   the decoupled INT admission, staged-ready, ALU2 spill, and adapter-input
//   equations:
//   - pending0=0 && full1=0 equivalence against adapter-coupled readiness
//   - port-0 valid identity (int_rs_issue_w.valid == o_issue.valid & !hold)
//   - JALR exclusion from bypass and spill while the ALU adapter is pending
//   - pure conditional bypass without adapter writes
//   - adapter no-overwrite and spill packet coherence
//
// MODE 1 (bmc / cover): Integrated INT_RS (DEPTH=4, AGE_BRANCH_SCHED=1,
//   B2B_WAKEUP=1, B2B_PORT1=1), both int_alu_shim instances, and both
//   fu_cdb_adapter instances wired with the decoupled INT ready/spill logic.
//   Checks two-stage conservation over a symbolic watched ROB tag, mutual
//   exclusion across RS/stage2/stage2b/adapters, no adapter overwrite, empty
//   stage admission emitting no issue valid, JALR hold, pure conditional
//   issue under dual pending, B2B lane consistency, and flush-age coherence.
module rs_int_stage_admission_formal #(
    parameter int unsigned MODE  = 0,
    parameter int unsigned DEPTH = 4
) (
    input logic i_clk,
    input logic i_rst_n,
    // MODE 0 combinational inputs
    input logic i_rs_fu_ready,
    input logic i_backend_recovery_hold,
    input logic i_v0,
    input logic i_v1,
    input logic i_wr0,
    input logic i_wr1,
    input logic i_is_jalr0,
    input logic i_pending0,
    input logic i_full1,
    input riscv_pkg::fu_complete_t i_alu_shim_payload,
    input riscv_pkg::fu_complete_t i_alu2_shim_payload,
    // MODE 1 sequential inputs
    input logic i_b2b_allow,
    input riscv_pkg::rs_dispatch_t i_dispatch,
    input riscv_pkg::rs_dispatch_t i_dispatch_2,
    input logic i_intent_1,
    input riscv_pkg::cdb_broadcast_t i_cdb,
    input riscv_pkg::cdb_broadcast_t i_cdb_2,
    input logic [6:1] i_repair_valid,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_1,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_2,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_3,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_4,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_5,
    input logic [riscv_pkg::FLEN-1:0] i_repair_value_6,
    input logic i_grant_alu,
    input logic i_grant_alu2,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    input logic i_flush_all
);
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned RobDepth = riscv_pkg::ReorderBufferDepth;

  function automatic logic is_younger(input logic [TagW-1:0] tag, input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head_tag);
    logic [TagW-1:0] tag_age;
    logic [TagW-1:0] flush_age;
    begin
      tag_age    = tag - head_tag;
      flush_age  = flush_tag - head_tag;
      is_younger = (tag_age > flush_age);
    end
  endfunction

  function automatic logic is_cond_branch_op(input riscv_pkg::instr_op_e op);
    begin
      case (op)
        riscv_pkg::BEQ,
        riscv_pkg::BNE,
        riscv_pkg::BLT,
        riscv_pkg::BGE,
        riscv_pkg::BLTU,
        riscv_pkg::BGEU:
        is_cond_branch_op = 1'b1;
        default: is_cond_branch_op = 1'b0;
      endcase
    end
  endfunction

  if (MODE == 0) begin : gen_comb_equiv
    wire base = i_rs_fu_ready && !i_backend_recovery_hold;

    // Decoupled INT admission equations (matching tomasulo_wrapper.sv).
    wire alu_result_via_alu2 = i_pending0 && !i_full1 && i_v0 && i_wr0 && !i_is_jalr0 && !i_v1;
    wire port0_admit_ready = !i_v0 || !i_pending0 ||
        (!i_is_jalr0 && (!i_wr0 || (!i_full1 && !i_v1)));
    wire ready0 = base && port0_admit_ready;
    wire ready1 = base && (!i_v1 || !i_full1);
    wire staged_ready0 = i_v0 && (!i_pending0 || (!i_is_jalr0 && (!i_wr0 || (!i_full1 && !i_v1))));
    wire issue0_raw_valid = i_v0 && ready0;
    wire issue0_w_valid = base && staged_ready0;
    wire issue1_raw_valid = i_v1 && ready1;
    wire issue1_w_valid = i_backend_recovery_hold ? 1'b0 : issue1_raw_valid;

    wire alu_writes = i_v0 && i_wr0;
    wire alu2_writes = i_v1 && i_wr1;
    wire alu2_from_p0 = i_pending0 && alu_writes && !i_is_jalr0 && !i_v1;

    riscv_pkg::fu_complete_t alu_shim, alu2_shim;
    riscv_pkg::fu_complete_t alu_in, alu2_in;
    always_comb begin
      alu_shim = i_alu_shim_payload;
      alu_shim.valid = issue0_w_valid && i_wr0;
      alu2_shim = i_alu2_shim_payload;
      alu2_shim.valid = issue1_w_valid && i_wr1;

      alu_in = alu_shim;
      alu_in.valid = !i_pending0 && base && alu_writes;
      alu2_in = alu_result_via_alu2 ? alu_shim : alu2_shim;
      alu2_in.valid = !i_full1 && base && (alu2_from_p0 ? alu_writes : alu2_writes);
    end

    // Reference adapter-coupled equations (pending0 == 0 && full1 == 0).
    wire ref_via_alu2 = !i_full1 && i_pending0 && !i_is_jalr0 && !(i_v1 && base);
    wire ref_ready0 = base && (!i_pending0 || ref_via_alu2);
    wire ref_ready1 = base && !i_full1;
    wire ref_staged_ready0 = i_v0 && (!i_pending0 || (!i_full1 && !i_is_jalr0 && !i_v1));
    wire ref_issue0_w_valid = base && ref_staged_ready0;
    wire ref_issue1_w_valid = i_backend_recovery_hold ? 1'b0 : (i_v1 && ref_ready1);
    wire ref_alu_in_valid = !i_pending0 && base && alu_writes;
    wire ref_alu2_in_valid = !i_full1 && base &&
        ((i_pending0 && !i_is_jalr0 && !i_v1) ? alu_writes : alu2_writes);

    always_comb begin
      // 1. Exact equivalence whenever both adapters have space (pending0 == 0 && full1 == 0).
      if (!i_pending0 && !i_full1) begin
        p_pending0_ready_equiv : assert (ready0 == ref_ready0 && ready1 == ref_ready1);
        p_pending0_issue_equiv :
        assert (issue0_w_valid == ref_issue0_w_valid && issue1_w_valid == ref_issue1_w_valid);
        p_pending0_adapter_equiv :
        assert (alu_in.valid == ref_alu_in_valid && alu2_in.valid == ref_alu2_in_valid &&
                alu_result_via_alu2 == ref_via_alu2);
      end

      // 2. Port-0 and port-1 valid identities and empty-stage quietness.
      p_p0_valid_identity :
      assert (issue0_w_valid == (issue0_raw_valid && !i_backend_recovery_hold));
      p_p1_valid_identity : assert (issue1_w_valid == (i_v1 && base && !i_full1));
      p_empty_stage_emits_nothing : assert ((i_v0 || !issue0_w_valid) && (i_v1 || !issue1_w_valid));
      p_empty_stage_admits_on_base :
      assert ((!(base && !i_v0) || ready0) && (!(base && !i_v1) || ready1));

      // 3. Recovery hold blocks both admission and issue completely.
      p_recovery_hold_blocks_all :
      assert (!i_backend_recovery_hold ||
              (!ready0 && !ready1 && !issue0_w_valid && !issue1_w_valid &&
               !alu_in.valid && !alu2_in.valid));

      // 4. Adapter no-overwrite and spill packet coherence.
      p_no_alu_overwrite : assert (!(i_pending0 && alu_in.valid));
      p_no_alu2_overwrite : assert (!(i_full1 && alu2_in.valid));
      p_spill_complete_cover : assert (!(i_pending0 && alu_shim.valid) || alu_result_via_alu2);
      p_spill_port1_idle_and_exact :
      assert (!alu_result_via_alu2 || (!alu2_shim.valid && alu2_in == alu_shim));

      // 5. JALR never bypasses pending0 and never spills; pure conditional issues freely.
      p_jalr_blocked_on_pending0 :
      assert (!(i_v0 && i_is_jalr0 && i_pending0) ||
              (!ready0 && !issue0_w_valid && !alu_result_via_alu2));
      p_cond_issues_without_adapter_write :
      assert (!(base && i_v0 && !i_wr0 && !i_is_jalr0) ||
              (ready0 && issue0_w_valid && !alu_in.valid && !alu_result_via_alu2));
      p_writer_emitted_reaches_one_adapter :
      assert (alu_shim.valid == (alu_in.valid || (alu_result_via_alu2 && alu2_in.valid)));
      p_p1_writer_emitted_reaches_alu2 :
      assert (alu2_shim.valid == (!alu_result_via_alu2 && alu2_in.valid));
    end
  end else begin : gen_seq_conservation
    localparam int unsigned Banks = 4;

    wire base = i_rs_fu_ready && !i_backend_recovery_hold;

    riscv_pkg::rs_issue_t issue_raw, issue_w;
    riscv_pkg::rs_issue_t issue_2_raw, issue_2_w;
    logic wr0, wr1;
    logic is_jalr0;
    logic v0, v1;
`ifdef FROST_RVY
    logic [5:0] shift_1;
`endif
    logic [5:0] shift_2;
    logic [3:0] b2b_exp_valid;
    logic [3:0] b2b_exp_admitted;
    logic [4*TagW-1:0] b2b_exp_tag;
    logic [TagW-1:0] branch_pred_tag;
    logic watched_in_rs;
    logic watched_in_stage2_any;
    riscv_pkg::fu_complete_t alu_shim_out, alu2_shim_out;
    riscv_pkg::fu_complete_t alu_adapter_in, alu2_adapter_in;
    riscv_pkg::fu_complete_t alu_to_arb, alu2_to_arb;
    logic pending0, pending1, full1;

    (* anyconst *) logic [TagW-1:0] f_watched;

    wire alu_result_via_alu2 = pending0 && !full1 && v0 && wr0 && !is_jalr0 && !v1;
    wire port0_admit_ready = !v0 || !pending0 || (!is_jalr0 && (!wr0 || (!full1 && !v1)));
    wire int_rs_fu_ready = base && port0_admit_ready;
    wire int_rs_fu_ready_2 = base && (!v1 || !full1);
    wire int_rs_issue_staged_ready = v0 && (!pending0 || (!is_jalr0 && (!wr0 || (!full1 && !v1))));

    always_comb begin
      issue_w = issue_raw;
      issue_w.valid = base && int_rs_issue_staged_ready;
      issue_2_w = issue_2_raw;
      if (i_backend_recovery_hold) issue_2_w.valid = 1'b0;
    end

    wire alu_issue_staged_writes_cdb = v0 && wr0;
    wire alu2_issue_staged_writes_cdb = v1 && wr1;
    wire alu2_input_from_port0 = pending0 && alu_issue_staged_writes_cdb && !is_jalr0 && !v1;
    wire alu_issue_younger = is_younger(issue_raw.rob_tag, i_flush_tag, i_rob_head_tag);
    wire alu2_issue_younger = is_younger(issue_2_raw.rob_tag, i_flush_tag, i_rob_head_tag);
    wire alu2_input_younger = alu2_input_from_port0 ? alu_issue_younger : alu2_issue_younger;

    always_comb begin
      alu_adapter_in = alu_shim_out;
      alu_adapter_in.valid = !pending0 && base && alu_issue_staged_writes_cdb;
      alu2_adapter_in = alu_result_via_alu2 ? alu_shim_out : alu2_shim_out;
      alu2_adapter_in.valid = !full1 && base &&
          (alu2_input_from_port0 ? alu_issue_staged_writes_cdb : alu2_issue_staged_writes_cdb);
    end

    // Real INT_RS configuration (4 entries for tractable deep BMC).
    reservation_station #(
        .PREPARE_ISSUE_CONTROLS(1'b1),
        .DEPTH(DEPTH),
        .HAS_SRC3(1'b0),
        .DISPATCH_REPAIR_BYPASS(1'b0),
        .ISSUE_REPAIR_BYPASS(1'b0),
        .ALLOC_INDEXED_REPAIR(1'b1),
        .TRACK_INT_WRITEBACK_HINT(1'b1),
        .SPECULATIVE_DATA_WRITES(1'b1),
        .BROADCAST_FREE_SOURCE_VALUES(1'b1),
        .ISSUE2_WINDOW(DEPTH),
        .AGE_BRANCH_SCHED(1'b1),
        .ISSUE_CDB_TAG_SHADOW(1'b1),
        .ISSUE_CDB_META_ANCHORS(1'b1),
        .ISSUE_CDB_TAG_BANKS(Banks),
        .CAPTURE_PRIMARY_EFFECTIVE_OPERANDS(1'b1),
        .BRANCH_PREDICATE_TAG_ANCHOR(1'b1),
        .TRUST_DISPATCH_VALID(1'b1),
        .DUAL_ISSUE(1'b1),
        .B2B_WAKEUP(1'b1),
        .B2B_PORT1(1'b1),
        .B2B_REGISTER_ADMISSION(1'b1),
        .B2B_LANE_EXPORTS(2),
        .TAG_INDEXED_BRANCH_PAYLOAD(1'b1),
        .FORMAL_STANDALONE_ENV(1'b1)
    ) u_rs (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_b2b_allow(i_b2b_allow),
        .i_b2b_allow_next(i_b2b_allow),
        .i_dispatch(i_dispatch),
        .i_dispatch_2(i_dispatch_2),
        .i_intent_1(i_intent_1),
        .o_full(),
        .o_full_for_2(),
        .i_cdb(i_cdb),
        .i_cdb_2(i_cdb_2),
        .i_issue_cdb_valid(i_cdb.valid),
        .i_issue_cdb_tag(i_cdb.tag),
        .i_issue_cdb_2_valid(i_cdb_2.valid),
        .i_issue_cdb_2_tag(i_cdb_2.tag),
        .i_issue_cdb_tag_bank({Banks{i_cdb.tag}}),
        .i_issue_cdb_2_tag_bank({Banks{i_cdb_2.tag}}),
        .i_repair_valid_1(i_repair_valid[1]),
        .i_repair_tag_1('0),
        .i_repair_value_1(i_repair_value_1),
        .i_repair_valid_2(i_repair_valid[2]),
        .i_repair_tag_2('0),
        .i_repair_value_2(i_repair_value_2),
        .i_repair_valid_3(i_repair_valid[3]),
        .i_repair_tag_3('0),
        .i_repair_value_3(i_repair_value_3),
        .i_repair_valid_4(i_repair_valid[4]),
        .i_repair_tag_4('0),
        .i_repair_value_4(i_repair_value_4),
        .i_repair_valid_5(i_repair_valid[5]),
        .i_repair_tag_5('0),
        .i_repair_value_5(i_repair_value_5),
        .i_repair_valid_6(i_repair_valid[6]),
        .i_repair_tag_6('0),
        .i_repair_value_6(i_repair_value_6),
        .o_issue(issue_raw),
        .i_fu_ready(int_rs_fu_ready),
        .i_divider_busy(1'b0),
        .i_fwd_wake_valid(1'b0),
        .i_fwd_wake_tag('0),
        .i_fwd_value('0),
        .i_b2b_value(alu_shim_out.value),
        .i_b2b_value_2(alu2_shim_out.value),
        .o_b2b_lane_valid(b2b_exp_valid),
        .o_b2b_lane_admitted(b2b_exp_admitted),
        .o_b2b_lane_tag(b2b_exp_tag),
        .o_issue_writes_cdb_hint(wr0),
        .o_branch_predicate_tag(branch_pred_tag),
        .o_issue_is_jalr(is_jalr0),
        .o_issue_staged(v0),
        .o_issue_2(issue_2_raw),
        .i_fu_ready_2(int_rs_fu_ready_2),
        .o_issue_2_staged(v1),
        .o_issue_writes_cdb_hint_2(wr1),
`ifdef FROST_RVY
        .o_mem_bounds_pending(),
        .o_issue_shift_amount(shift_1),
`endif
        .o_issue_shift_amount_2(shift_2),
        .o_next_issue_valid(),
        .o_next_issue_is_sc(),
        .o_next_issue_needs_lq(),
        .o_pre_issue_rob_tag(),
        .o_pre_issue_rob_tags(),
        .o_pre_issue_sel(),
        .o_pre_issue_ready(),
        .o_pre_issue_entry_tags(),
        .i_pre_issue_raw_valid('0),
        .i_pre_issue_raw_tags('0),
        .o_pre_issue_needs_lq(),
        .i_flush_en(i_flush_en),
        .i_flush_tag(i_flush_tag),
        .i_rob_head_tag(i_rob_head_tag),
        .i_flush_all(i_flush_all),
        .o_empty(),
        .o_count(),
        .o_has_fp_store(),
        .i_head_query_tag(f_watched),
        .o_head_query_in_rs(watched_in_rs),
        .o_head_query_in_stage2(watched_in_stage2_any),
        .o_head_query_rs_ready(),
        .o_perf_two_ready_one_issued()
    );

    int_alu_shim #(
        .USE_SHIFT_AMOUNT_HINT(riscv_pkg::RVY)
    ) u_alu (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_rs_issue(issue_w),
        .i_issue_writes_cdb_hint(wr0),
`ifdef FROST_RVY
        .i_shift_amount_hint(shift_1),
`else
        .i_shift_amount_hint('0),
`endif
        .o_fu_complete(alu_shim_out),
        .o_fu_busy()
    );

    int_alu_shim #(
        .USE_SHIFT_AMOUNT_HINT(1'b1)
    ) u_alu2 (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_rs_issue(issue_2_w),
        .i_issue_writes_cdb_hint(wr1),
        .i_shift_amount_hint(shift_2),
        .o_fu_complete(alu2_shim_out),
        .o_fu_busy()
    );

    fu_cdb_adapter #(
        .ALLOW_GRANT_REFILL_PAYLOAD_WRITE(1'b0)
    ) u_alu_adapter (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_fu_result(alu_adapter_in),
        .i_fu_result_younger(1'b0),
        .o_fu_complete(alu_to_arb),
        .o_held_value(),
        .i_grant(i_grant_alu),
        .o_result_pending(pending0),
        .o_result_full(),
        .i_flush(i_flush_all),
        .i_flush_en(i_flush_en),
        .i_flush_tag(i_flush_tag),
        .i_rob_head_tag(i_rob_head_tag)
    );

    fu_cdb_adapter #(
        .DEPTH(2),
        .INPUT_YOUNGER_PRECOMPUTED(1'b1)
    ) u_alu2_adapter (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_fu_result(alu2_adapter_in),
        .i_fu_result_younger(alu2_input_younger),
        .o_fu_complete(alu2_to_arb),
        .o_held_value(),
        .i_grant(i_grant_alu2),
        .o_result_pending(pending1),
        .o_result_full(full1),
        .i_flush(i_flush_all),
        .i_flush_en(i_flush_en),
        .i_flush_tag(i_flush_tag),
        .i_rob_head_tag(i_rob_head_tag)
    );

    // Track all tags currently in flight across RS, stage2/stage2b, and adapters.
    logic [RobDepth-1:0] f_live_mask_q;
    wire d1_fire = i_dispatch.valid && !i_flush_all && !i_flush_en;
    wire d2_fire = i_dispatch_2.valid && !i_flush_all && !i_flush_en;

    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush_all) begin
        f_live_mask_q <= '0;
      end else begin
        for (int t = 0; t < int'(RobDepth); t++) begin
          if (i_flush_en && is_younger(TagW'(t), i_flush_tag, i_rob_head_tag)) begin
            f_live_mask_q[t] <= 1'b0;
          end else if ((v0 && issue_w.valid && !wr0 && (issue_raw.rob_tag == TagW'(t))) ||
                       (alu_to_arb.valid && i_grant_alu && (alu_to_arb.tag == TagW'(t))) ||
                       (alu2_to_arb.valid && i_grant_alu2 && (alu2_to_arb.tag == TagW'(t)))) begin
            f_live_mask_q[t] <= 1'b0;
          end else if ((d1_fire && (i_dispatch.rob_tag == TagW'(t))) ||
                       (d2_fire && (i_dispatch_2.rob_tag == TagW'(t)))) begin
            f_live_mask_q[t] <= 1'b1;
          end
        end
      end
    end

    // Architectural dispatch and arbiter contract assumptions:
    // - Dispatched tags are not already live in RS, stage2, stage2b, or adapters.
    // - Grants occur only when the adapter presents a valid, unkilled completion.
    // - CDB lanes do not carry tags still in stage2/stage2b.
    always_comb begin
      if (d1_fire) begin
        a_d1_tag_fresh : assume (!f_live_mask_q[i_dispatch.rob_tag]);
      end
      if (d2_fire) begin
        a_d2_tag_fresh : assume (!f_live_mask_q[i_dispatch_2.rob_tag]);
      end
      if (d1_fire && d2_fire) begin
        a_d1_d2_distinct : assume (i_dispatch.rob_tag != i_dispatch_2.rob_tag);
      end
      a_grant_alu_valid : assume (!i_grant_alu || (alu_to_arb.valid && !i_flush_all));
      a_grant_alu2_valid : assume (!i_grant_alu2 || (alu2_to_arb.valid && !i_flush_all));
      if (i_cdb.valid) begin
        a_cdb0_not_in_stage :
        assume (!(v0 && i_cdb.tag == issue_raw.rob_tag) &&
                !(v1 && i_cdb.tag == issue_2_raw.rob_tag));
      end
      if (i_cdb_2.valid) begin
        a_cdb1_not_in_stage :
        assume (!(v0 && i_cdb_2.tag == issue_raw.rob_tag) &&
                !(v1 && i_cdb_2.tag == issue_2_raw.rob_tag));
      end
    end

    // Symbolic watched ROB tag conservation scoreboard.
    wire in_rs = watched_in_rs;
    wire in_stage2 = v0 && (issue_raw.rob_tag == f_watched);
    wire in_stage2b = v1 && (issue_2_raw.rob_tag == f_watched);
    wire in_alu_adp = pending0 && (alu_to_arb.tag == f_watched);
    // The back slot captures the last accepted tag. Its contents matter
    // only at occupancy two. The adapter proof checks the stored payload.
    logic [TagW-1:0] back_tag_q;
    always_ff @(posedge i_clk) begin
      if (alu2_adapter_in.valid) back_tag_q <= alu2_adapter_in.tag;
    end
    wire in_front = pending1 && (alu2_to_arb.tag == f_watched);
    wire in_back = full1 && (back_tag_q == f_watched);
    wire in_alu2_adp = in_front || in_back;

    wire [5:0] loc_vec = {in_front, in_back, in_alu_adp, in_stage2b, in_stage2, in_rs};
    wire watched_present = |loc_vec;

    wire watched_killed = i_flush_all || (i_flush_en && is_younger(
        f_watched, i_flush_tag, i_rob_head_tag
    ));
    wire watched_dispatched = (d1_fire && i_dispatch.rob_tag == f_watched) ||
        (d2_fire && i_dispatch_2.rob_tag == f_watched);
    wire watched_cond_done = in_stage2 && issue_w.valid && !wr0 && !watched_killed;
    wire watched_alu_granted = alu_to_arb.valid && (alu_to_arb.tag == f_watched) &&
        i_grant_alu && !i_flush_all;
    wire watched_alu2_granted = alu2_to_arb.valid && (alu2_to_arb.tag == f_watched) &&
        i_grant_alu2 && !i_flush_all;

    logic f_live_q;
    logic f_is_cond_q;
    logic f_is_jalr_q;
    logic f_past_valid = 1'b0;
    always_ff @(posedge i_clk) f_past_valid <= 1'b1;

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        f_live_q    <= 1'b0;
        f_is_cond_q <= 1'b0;
        f_is_jalr_q <= 1'b0;
      end else if (watched_killed) begin
        f_live_q <= 1'b0;
      end else if (watched_dispatched) begin
        f_live_q <= 1'b1;
        f_is_cond_q <= (d1_fire && i_dispatch.rob_tag == f_watched) ? is_cond_branch_op(
            i_dispatch.op
        ) : is_cond_branch_op(
            i_dispatch_2.op
        );
        f_is_jalr_q <= (d1_fire && i_dispatch.rob_tag == f_watched) ?
            (i_dispatch.op == riscv_pkg::JALR) : (i_dispatch_2.op == riscv_pkg::JALR);
      end else if (watched_cond_done || watched_alu_granted || watched_alu2_granted) begin
        f_live_q <= 1'b0;
      end
    end

    always_comb begin
      if (f_past_valid && i_rst_n) begin
        // Exact conservation and mutual exclusion across all six storage sites.
        p_adm_watched_onehot0 : assert ($onehot0(loc_vec));
        p_adm_watched_conserved :
        assert (watched_present == f_live_q && f_live_q == f_live_mask_q[f_watched]);
        p_adm_stage2_query_exact : assert (watched_in_stage2_any == (in_stage2 || in_stage2b));
        p_adm_branch_pred_tag_exact : assert (!v0 || (branch_pred_tag == issue_raw.rob_tag));
        // A pure conditional branch never occupies stage2b or either CDB adapter.
        p_adm_cond_never_in_adapters :
        assert (!(f_live_q && f_is_cond_q) || (!in_stage2b && !in_alu_adp && !in_alu2_adp));
        // A JALR never occupies stage2b or the ALU2 adapter.
        p_adm_jalr_never_in_alu2 :
        assert (!(f_live_q && f_is_jalr_q) || (!in_stage2b && !in_alu2_adp));
        // Adapter no-overwrite and spill coherence.
        p_adm_no_alu_overwrite : assert (!(pending0 && alu_adapter_in.valid));
        p_adm_no_alu2_overwrite : assert (!(full1 && alu2_adapter_in.valid));
        p_adm_issue_valid_exact :
        assert (issue_w.valid == (issue_raw.valid && !i_backend_recovery_hold));
        p_adm_spill_cover : assert (!(pending0 && alu_shim_out.valid) || alu_result_via_alu2);
        p_adm_spill_exact :
        assert (!alu_result_via_alu2 || (!alu2_shim_out.valid && alu2_adapter_in == alu_shim_out));
        // Empty stages emit no valid issue packet even when admitting under pending adapters.
        p_adm_empty_quiet : assert ((v0 || !issue_w.valid) && (v1 || !issue_2_w.valid));
        // Precomputed ALU2 partial-flush age matches the selected input packet's tag.
        p_adm_alu2_younger_exact :
        assert (!(alu2_adapter_in.valid && i_flush_en) || (alu2_input_younger == is_younger(
            alu2_adapter_in.tag, i_flush_tag, i_rob_head_tag
        )));
        // JALR waits on pending ALU adapter even when ALU2 is idle.
        p_adm_jalr_waits_pending0 :
        assert (!(v0 && is_jalr0 && pending0) ||
                (!int_rs_fu_ready && !issue_w.valid && !alu_result_via_alu2));
        // Recovery hold suppresses both ports and both adapters.
        p_adm_recovery_hold :
        assert (!i_backend_recovery_hold ||
                (!int_rs_fu_ready && !int_rs_fu_ready_2 && !issue_w.valid && !issue_2_w.valid &&
                 !alu_adapter_in.valid && !alu2_adapter_in.valid));
        // Exported B2B lane valid/tag copies stay exact through decoupled admission and waits.
        p_adm_b2b_lane0_valid :
        assert (b2b_exp_valid[0] == (v0 && wr0) && b2b_exp_valid[2] == (v0 && wr0));
        p_adm_b2b_lane1_valid :
        assert (b2b_exp_valid[1] == (v1 && wr1) && b2b_exp_valid[3] == (v1 && wr1));
        p_adm_b2b_lane0_tag :
        assert (!v0 || (b2b_exp_tag[0*TagW+:TagW] == issue_raw.rob_tag &&
                        b2b_exp_tag[2*TagW+:TagW] == issue_raw.rob_tag));
        p_adm_b2b_lane1_tag :
        assert (!v1 || (b2b_exp_tag[1*TagW+:TagW] == issue_2_raw.rob_tag &&
                        b2b_exp_tag[3*TagW+:TagW] == issue_2_raw.rob_tag));
      end
    end

`ifdef RS_INT_STAGE_ADMISSION_COVER
    // Track watched end-to-end transitions and genuine held-producer B2B wake for cover reachability.
    logic f_seen_held_alu_q;
    logic f_watched_src1_unready_q;
    logic [TagW-1:0] f_watched_src1_tag_q;
    logic [riscv_pkg::XLEN-1:0] f_watched_disp_src1_val_q;
    logic f_watched_waits_on_p0_q;
    logic [riscv_pkg::XLEN-1:0] f_p0_val_q;

    wire watched_d1 = d1_fire && (i_dispatch.rob_tag == f_watched);
    wire disp_src1_ready = watched_d1 ? i_dispatch.src1_ready : i_dispatch_2.src1_ready;
    wire [TagW-1:0] disp_src1_tag = watched_d1 ? i_dispatch.src1_tag : i_dispatch_2.src1_tag;
    wire [riscv_pkg::XLEN-1:0] disp_src1_val =
        watched_d1 ? i_dispatch.src1_value : i_dispatch_2.src1_value;
    wire disp_src1_woken_at_dispatch =
        (i_cdb.valid && i_cdb.tag == disp_src1_tag) ||
        (i_cdb_2.valid && i_cdb_2.tag == disp_src1_tag) ||
        (b2b_exp_admitted[0] && (b2b_exp_tag[0*TagW+:TagW] == disp_src1_tag)) ||
        (b2b_exp_admitted[1] && (b2b_exp_tag[1*TagW+:TagW] == disp_src1_tag));
    wire watched_src1_woken_now =
        (i_cdb.valid && i_cdb.tag == f_watched_src1_tag_q) ||
        (i_cdb_2.valid && i_cdb_2.tag == f_watched_src1_tag_q) ||
        (|i_repair_valid) ||
        (b2b_exp_admitted[0] && (b2b_exp_tag[0*TagW+:TagW] == f_watched_src1_tag_q)) ||
        (b2b_exp_admitted[1] && (b2b_exp_tag[1*TagW+:TagW] == f_watched_src1_tag_q));
    wire held_p0_wakes_watched_now =
        in_rs && f_watched_src1_unready_q &&
        v0 && wr0 && b2b_exp_admitted[0] &&
        (b2b_exp_tag[0*TagW+:TagW] == f_watched_src1_tag_q) &&
        (issue_raw.rob_tag == f_watched_src1_tag_q) &&
        base && pending0 && full1 && !int_rs_fu_ready &&
        !v1 && int_rs_fu_ready_2 &&
        !i_cdb.valid && !i_cdb_2.valid && (i_repair_valid == '0) &&
        (alu_shim_out.value[riscv_pkg::XLEN-1:0] != f_watched_disp_src1_val_q);

    always_ff @(posedge i_clk) begin
      if (!i_rst_n || watched_killed || watched_alu_granted || watched_alu2_granted)
        f_seen_held_alu_q <= 1'b0;
      else if (in_alu_adp) f_seen_held_alu_q <= 1'b1;

      if (!i_rst_n || watched_killed) begin
        f_watched_src1_unready_q <= 1'b0;
        f_watched_src1_tag_q <= '0;
        f_watched_disp_src1_val_q <= '0;
      end else if (watched_dispatched) begin
        f_watched_src1_unready_q  <= !disp_src1_ready && !disp_src1_woken_at_dispatch;
        f_watched_src1_tag_q      <= disp_src1_tag;
        f_watched_disp_src1_val_q <= disp_src1_val;
      end else if (!in_rs || watched_src1_woken_now) begin
        f_watched_src1_unready_q <= 1'b0;
      end

      if (!i_rst_n || i_flush_all || i_flush_en) begin
        f_watched_waits_on_p0_q <= 1'b0;
      end else begin
        f_watched_waits_on_p0_q <= held_p0_wakes_watched_now;
        f_p0_val_q <= alu_shim_out.value[riscv_pkg::XLEN-1:0];
      end
    end
    always @(posedge i_clk) begin
      if (f_past_valid && i_rst_n && $past(i_rst_n)) begin
        c_adm_spill_to_back :
        cover (pending1 && !full1 && alu_result_via_alu2 && alu2_adapter_in.valid &&
               !i_grant_alu2 && !i_flush_all && !i_flush_en);
        c_adm_empty_p0_refill_both_pending :
        cover ($past(
            !v0 && pending0 && pending1 && !issue_w.valid && !i_flush_all && !i_flush_en
        ) && v0);
        c_adm_empty_p1_refill_both_pending :
        cover ($past(
            !v1 && pending0 && pending1 && !issue_2_w.valid && !i_flush_all && !i_flush_en
        ) && v1);
        c_adm_cond_issue_both_pending :
        cover (v0 && !wr0 && !is_jalr0 && pending0 && pending1 && issue_w.valid &&
               !alu_adapter_in.valid && !alu2_adapter_in.valid);
        c_adm_cond_consume_and_refill_both_pending :
        cover ($past(
            v0 && !wr0 && !is_jalr0 && pending0 && pending1 && issue_w.valid &&
                     !i_flush_all && !i_flush_en
        ) && v0 && (issue_raw.rob_tag != $past(
            issue_raw.rob_tag
        )));
        c_adm_cond_p0_and_writer_p1_pending0 :
        cover (v0 && !wr0 && pending0 && !pending1 && v1 && issue_w.valid && issue_2_w.valid &&
               !alu_result_via_alu2 && alu2_adapter_in.valid);
        c_adm_jalr_blocked_by_pending0_alu2_idle :
        cover (base && v0 && is_jalr0 && pending0 && !pending1 && !v1 && !int_rs_fu_ready);
        c_adm_held_p0_wakes_b2b_into_empty_p1_both_pending :
        cover (f_watched_waits_on_p0_q && in_stage2b && (issue_2_raw.src1_value == f_p0_val_q));
        c_adm_partial_flush_wrap :
        cover (i_flush_en && !i_flush_all && (i_rob_head_tag > i_flush_tag) && v0 && is_younger(
            issue_raw.rob_tag, i_flush_tag, i_rob_head_tag
        ) && pending0 && !is_younger(
            alu_to_arb.tag, i_flush_tag, i_rob_head_tag
        ));
        c_adm_watched_writer_held_then_granted : cover (f_seen_held_alu_q && watched_alu_granted);
        c_adm_watched_cond_done_both_pending : cover (watched_cond_done && pending0 && pending1);
      end
    end
`endif
  end
endmodule
