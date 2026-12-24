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

// MEM_RS -> LQ pre-issue slice of tomasulo_wrapper with the ready-pick
// ports. The real merger drives MEM_RS's CDB inputs from the raw lanes and
// early-load token; MEM_RS and the LQ are wired as in the wrapper, including
// the look-ahead tag, candidate tags and needs-LQ bit, and the direct port
// shared by the data MMU and a held stage-2 load. Every other input,
// including the back-to-back lanes MEM_RS reads from INT_RS, is
// unconstrained. MEM_RS asserts (RS_PRETAG_LOCAL_PROOF) that its look-ahead
// tag is the issue winner's and that the exported ready vectors pick the
// same entries; the LQ asserts (F_LQ_PREMATCH_PAIR) that every ready-pick
// candidate match equals the CAM of the candidate tag the wrapper's mux
// drives, and that the registered selected match equals the registered CAM
// of the wrapper's look-ahead tag qualified by needs-LQ.
module rs_lq_prematch_equiv #(
    parameter bit ONEHOT_INDEX_ISSUE = 1'b0
) (
    input logic i_clk
);
  localparam int unsigned W = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned RsDepth = riscv_pkg::MemRsDepth;
  (* anyseq *) riscv_pkg::fu_complete_t early_load;
  (* anyseq *) riscv_pkg::cdb_broadcast_t registered_0, registered_1;
  (* anyseq *) logic enable;
  (* anyseq *) logic translation_active;
  (* anyseq *) logic [W-1:0] dmmu_pre_rob_tag;
  (* anyseq *) logic dmmu_pre_needs_lq;
  (* anyseq *) logic [1:0] b2b_lane_valid;
  (* anyseq *) logic [1:0][W-1:0] b2b_lane_tag;
  riscv_pkg::cdb_broadcast_t merged_0, merged_1;
  mem_wakeup_merge #(
      .FORMAL_STANDALONE_ENV(1'b0)
  ) merger (
      .i_enable(enable),
      .i_load(early_load),
      .i_registered_0(registered_0),
      .i_registered_1(registered_1),
      .o_wakeup_0(merged_0),
      .o_wakeup_1(merged_1),
      .o_injected()
  );

  logic [W-1:0] rs_pre_tag;
  logic [8*W-1:0] rs_pre_tags;
  logic [2:0] rs_pre_sel;
  logic rs_pre_needs_lq;
  (* anyseq *) logic fu_ready;
  riscv_pkg::rs_issue_t issue;
  logic staged_load;
  logic [8*RsDepth-1:0] rs_pre_ready;
  logic [RsDepth*W-1:0] rs_pre_entry_tags;
  reservation_station #(
      .DEPTH(RsDepth),
      .ONEHOT_INDEX_ISSUE(ONEHOT_INDEX_ISSUE),
      .PREISSUE_VALID_COFACTOR(1'b1),
      .PREISSUE_RAW_WAKEUP(1'b1),
      .PREISSUE_READY_EXPORT(1'b1),
      .HAS_SRC3(1'b0),
      .DISPATCH_REPAIR_BYPASS(1'b0),
      .ISSUE_REPAIR_BYPASS(1'b0),
      .ALLOC_INDEXED_REPAIR(1'b1),
      .SPECULATIVE_DATA_WRITES(1'b1),
      .BROADCAST_FREE_SOURCE_VALUES(1'b1),
      .FORMAL_STANDALONE_ENV(1'b0),
      .TRUST_DISPATCH_VALID(1'b1),
      .B2B_WAKEUP(1'b1),
      .B2B_EXTERNAL_LANES(1'b1)
  ) station (
      .i_clk(i_clk),
      .i_fu_ready(fu_ready),
      .o_issue(issue),
      .o_next_issue_needs_lq(staged_load),
      .i_cdb(merged_0),
      .i_cdb_2(merged_1),
      .i_b2b_lane_valid(b2b_lane_valid),
      .i_b2b_lane_tag(b2b_lane_tag),
      .i_issue_cdb_valid(merged_0.valid),
      .i_issue_cdb_tag(merged_0.tag),
      .i_issue_cdb_2_valid(merged_1.valid),
      .i_issue_cdb_2_tag(merged_1.tag),
      .o_pre_issue_rob_tag(rs_pre_tag),
      .o_pre_issue_rob_tags(rs_pre_tags),
      .o_pre_issue_sel(rs_pre_sel),
      .o_pre_issue_ready(rs_pre_ready),
      .o_pre_issue_entry_tags(rs_pre_entry_tags),
      .o_has_fp_store(),
      .i_pre_issue_raw_valid({
        enable && early_load.valid && !early_load.exception, registered_1.valid, registered_0.valid
      }),
      .i_pre_issue_raw_tags({early_load.tag, registered_1.tag, registered_0.tag}),
      .o_pre_issue_needs_lq(rs_pre_needs_lq)
  );

  // tomasulo_wrapper's translation and hold muxes.
  wire direct = translation_active || !fu_ready;
  wire [W-1:0] direct_tag = translation_active ? dmmu_pre_rob_tag : issue.rob_tag;
  wire [W-1:0] pre_tag_final = direct ? direct_tag : rs_pre_tag;
  wire [8*W-1:0] pre_tags_final = direct ? {8{direct_tag}} : rs_pre_tags;
  wire pre_needs_lq_final = translation_active ? dmmu_pre_needs_lq :
      (rs_pre_needs_lq || (!fu_ready && staged_load));

  // Every surviving load after a bare hold must have announced its tag on
  // the preceding edge, including the last hold before a transfer.
  logic past_valid = 1'b0;
  always @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (past_valid && $past(!translation_active && !fu_ready) && staged_load)
      assert ($past(pre_needs_lq_final) && $past(pre_tag_final) == issue.rob_tag);
  end

  load_queue #(
      .PREISSUE_CANDIDATES(1'b1),
      .PREISSUE_SEL_WIDTH(3),
      .PREISSUE_READY_PICK(1'b1),
      .PREISSUE_READY_ONEHOT(ONEHOT_INDEX_ISSUE),
      .PREISSUE_RS_DEPTH(RsDepth),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1)
  ) lq (
      .i_clk(i_clk),
      .i_pre_issue_rob_tag(pre_tag_final),
      .i_pre_issue_rob_tags(pre_tags_final),
      .i_pre_issue_sel(rs_pre_sel),
      .i_pre_issue_needs_lq(pre_needs_lq_final),
      .i_pre_issue_ready(rs_pre_ready),
      .i_pre_issue_entry_tags(rs_pre_entry_tags),
      .i_pre_issue_direct(direct),
      .i_pre_issue_direct_tag(direct_tag)
  );
endmodule
