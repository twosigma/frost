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

// A station with back-to-back wakeup, configured as tomasulo_wrapper
// configures it, with DEPTH entries. STATION 0 is the integer station, with a
// port-1 window of half the entries, four issue-tag banks, two exported lane
// copies, and the two ALU shims that compute its forwarded results. STATION 1
// is the memory station and STATION 2 the multiply station; each reads the
// integer station's lanes and their words from free inputs. The guard
// is free. The registered variants mask lane validity with that guard.
// The standalone assumptions and RS_B2B_WAKEUP_PROOF environment apply.
// The station holds the capture checks. The registered MEM and MUL tasks
// also check the row matches through four observation ports after flattening.
module rs_b2b_wakeup_formal #(
    parameter int unsigned DEPTH = 8,
    parameter int unsigned STATION = 0,
    parameter bit ONEHOT_INDEX_ISSUE = 1'b0,
    parameter bit REGISTER_ADMISSION = 1'b0,
    parameter bit AGE_BRANCH_SCHED = 1'b0,
    parameter bit B2B_PORT1 = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_b2b_allow,
    input riscv_pkg::rs_dispatch_t i_dispatch,
    input riscv_pkg::rs_dispatch_t i_dispatch_2,
    input logic i_intent_1,
    input riscv_pkg::cdb_broadcast_t i_cdb,
    input riscv_pkg::cdb_broadcast_t i_cdb_2,
    input logic [6:1] i_repair_valid,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_1,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_2,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_3,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_4,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_5,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_6,
    input logic i_fu_ready,
    input logic i_fu_ready_2,
    input logic i_divider_busy,
    input logic [1:0] i_lane_valid,
    input logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_lane_tag,
    input logic [riscv_pkg::ValW-1:0] i_word_0,
    input logic [riscv_pkg::ValW-1:0] i_word_1,
    input logic [2:0] i_pre_issue_raw_valid,
    input logic [3*riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_raw_tags,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    input logic [DEPTH-1:0] match1_0,
    input logic [DEPTH-1:0] match1_1,
    input logic [DEPTH-1:0] match2_0,
    input logic [DEPTH-1:0] match2_1,
    input logic i_flush_all
);
  localparam int unsigned Banks = 4;

  riscv_pkg::rs_issue_t issue, issue_2;
  logic hint, hint_2;
`ifdef FROST_RVY
  logic [5:0] shift_1;
`endif
  logic [5:0] shift_2;
  riscv_pkg::fu_complete_t alu_out, alu2_out;

  if (STATION == 0) begin : gen_int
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
        .ISSUE2_WINDOW(AGE_BRANCH_SCHED ? DEPTH : (DEPTH / 2)),
        .AGE_BRANCH_SCHED(AGE_BRANCH_SCHED),
        .ISSUE_CDB_TAG_SHADOW(1'b1),
        .ISSUE_CDB_META_ANCHORS(1'b1),
        .ISSUE_CDB_TAG_BANKS(Banks),
        .CAPTURE_PRIMARY_EFFECTIVE_OPERANDS(1'b1),
        .BRANCH_PREDICATE_TAG_ANCHOR(1'b1),
        .TRUST_DISPATCH_VALID(1'b1),
        .DUAL_ISSUE(1'b1),
        .B2B_WAKEUP(1'b1),
        .B2B_PORT1(B2B_PORT1),
        .B2B_REGISTER_ADMISSION(REGISTER_ADMISSION),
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
        .o_issue(issue),
        .i_fu_ready(i_fu_ready),
        .i_divider_busy(1'b0),
        .i_fwd_wake_valid(1'b0),
        .i_fwd_wake_tag('0),
        .i_fwd_value('0),
        .i_b2b_value(alu_out.value),
        .i_b2b_value_2(alu2_out.value),
        .o_b2b_lane_valid(),
        .o_b2b_lane_admitted(),
        .o_b2b_lane_tag(),
        .o_issue_writes_cdb_hint(hint),
        .o_branch_predicate_tag(),
        .o_issue_is_jalr(),
        .o_issue_staged(),
        .o_issue_2(issue_2),
        .i_fu_ready_2(i_fu_ready_2),
        .o_issue_2_staged(),
        .o_issue_writes_cdb_hint_2(hint_2),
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
        .i_head_query_tag(i_rob_head_tag),
        .o_head_query_in_rs(),
        .o_head_query_in_stage2(),
        .o_head_query_rs_ready(),
        .o_perf_two_ready_one_issued()
    );

    int_alu_shim #(
        .USE_SHIFT_AMOUNT_HINT(riscv_pkg::RVY)
    ) u_alu (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_rs_issue(issue),
        .i_issue_writes_cdb_hint(hint),
`ifdef FROST_RVY
        .i_shift_amount_hint(shift_1),
`else
        .i_shift_amount_hint('0),
`endif
        .o_fu_complete(alu_out),
        .o_fu_busy()
    );

    int_alu_shim #(
        .USE_SHIFT_AMOUNT_HINT(1'b1)
    ) u_alu2 (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_rs_issue(issue_2),
        .i_issue_writes_cdb_hint(hint_2),
        .i_shift_amount_hint(shift_2),
        .o_fu_complete(alu2_out),
        .o_fu_busy()
    );
  end else begin : gen_external
    // The memory station's pre-issue look-ahead and the multiply station's
    // divide gate, as in tomasulo_wrapper.
    localparam bit Mem = STATION == 1;
    reservation_station #(
        .ONEHOT_INDEX_ISSUE(ONEHOT_INDEX_ISSUE),
        .PREPARE_ISSUE_CONTROLS(!Mem),
        .CAPTURE_PRIMARY_EFFECTIVE_OPERANDS(!Mem && riscv_pkg::RVY),
        .DEPTH(DEPTH),
        .PREISSUE_VALID_COFACTOR(Mem),
        .PREISSUE_RAW_WAKEUP(Mem),
        .PREISSUE_READY_EXPORT(Mem),
        .HAS_SRC3(1'b0),
        .DISPATCH_REPAIR_BYPASS(1'b0),
        .ISSUE_REPAIR_BYPASS(1'b0),
        .ALLOC_INDEXED_REPAIR(1'b1),
        .SPECULATIVE_DATA_WRITES(1'b1),
        .BROADCAST_FREE_SOURCE_VALUES(Mem),
        .TRUST_DISPATCH_VALID(1'b1),
        .DIVIDE_ISSUE_GATE(!Mem),
        .B2B_WAKEUP(1'b1),
        .B2B_EXTERNAL_LANES(1'b1),
        .B2B_REGISTER_ADMISSION(REGISTER_ADMISSION),
        .FORMAL_STANDALONE_ENV(1'b1)
    ) u_rs (
        .i_clk(i_clk),
        .i_rst_n(i_rst_n),
        .i_b2b_allow(i_b2b_allow),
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
        .i_issue_cdb_tag_bank(i_cdb.tag),
        .i_issue_cdb_2_tag_bank(i_cdb_2.tag),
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
        .o_issue(issue),
        .i_fu_ready(i_fu_ready),
        .i_divider_busy(!Mem && i_divider_busy),
        .i_fwd_wake_valid(1'b0),
        .i_fwd_wake_tag('0),
        .i_fwd_value('0),
        .i_b2b_value(i_word_0),
        .i_b2b_value_2(i_word_1),
        .i_b2b_lane_valid(i_lane_valid),
        // rs_b2b_admission16 checks this equality on the producer.
        // The exported bits already include the current guard.
        .i_b2b_lane_admitted(i_lane_valid & {2{i_b2b_allow}}),
        .i_b2b_lane_tag(i_lane_tag),
        .o_b2b_lane_valid(),
        .o_b2b_lane_admitted(),
        .o_b2b_lane_tag(),
        .o_issue_writes_cdb_hint(),
        .o_branch_predicate_tag(),
        .o_issue_is_jalr(),
        .o_issue_staged(),
        .o_issue_2(),
        .i_fu_ready_2(1'b0),
        .o_issue_2_staged(),
        .o_issue_writes_cdb_hint_2(),
`ifdef FROST_RVY
        .o_mem_bounds_pending(),
        .o_issue_shift_amount(),
`endif
        .o_issue_shift_amount_2(),
        .o_next_issue_valid(),
        .o_next_issue_is_sc(),
        .o_next_issue_needs_lq(),
        .o_pre_issue_rob_tag(),
        .o_pre_issue_rob_tags(),
        .o_pre_issue_sel(),
        .o_pre_issue_ready(),
        .o_pre_issue_entry_tags(),
        .i_pre_issue_raw_valid(i_pre_issue_raw_valid),
        .i_pre_issue_raw_tags(i_pre_issue_raw_tags),
        .o_pre_issue_needs_lq(),
        .i_flush_en(i_flush_en),
        .i_flush_tag(i_flush_tag),
        .i_rob_head_tag(i_rob_head_tag),
        .i_flush_all(i_flush_all),
        .o_empty(),
        .o_count(),
        .o_has_fp_store(),
        .i_head_query_tag(i_rob_head_tag),
        .o_head_query_in_rs(),
        .o_head_query_in_stage2(),
        .o_head_query_rs_ready(),
        .o_perf_two_ready_one_issued()
    );

    if (REGISTER_ADMISSION) begin : gen_admitted
      // Check the actual row matches, including rows that lose selection.
      // Word capture alone would miss a consumer woken by a blocked lane.
      always @(posedge i_clk) begin
        if (i_rst_n) begin
          p_b2b_ext_admitted_0 :
          assert (!(|(match1_0 | match2_0)) || (i_lane_valid[0] && i_b2b_allow));
          p_b2b_ext_admitted_1 :
          assert (!(|(match1_1 | match2_1)) || (i_lane_valid[1] && i_b2b_allow));
          c_b2b_ext_blocked : cover ((|i_lane_valid) && !i_b2b_allow);
        end
      end
    end
  end
endmodule
