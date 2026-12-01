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

// The real mem_wakeup_merge drives the station's CDB inputs and so its normal
// issue select, while the raw early-load and registered-lane valids and tags
// drive the pre-issue look-ahead, as in the MEM station. RS_PRETAG_LOCAL_PROOF
// asserts that both pick the same ROB tag, for arbitrary station state, tags,
// back-to-back lanes, occupancy, and eligibility. With PREISSUE_READY_EXPORT it also asserts that
// every exported ready vector's lowest entry carries that candidate's tag and
// that the selected vector's lowest entry is the issue select's entry.
module rs_raw_pretag_equiv #(
    parameter bit PREISSUE_READY_EXPORT = 1'b0,
    parameter bit AGE_ISSUE = 1'b0
) (
    input logic i_clk
);
  (* anyseq *) riscv_pkg::fu_complete_t early_load;
  (* anyseq *) riscv_pkg::cdb_broadcast_t registered_0, registered_1;
  (* anyseq *) logic enable;
  (* anyseq *) logic oldest_ready;
  (* anyseq *) logic b2b_allow;
  (* anyseq *) logic [1:0] b2b_lane_valid;
  (* anyseq *) logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] b2b_lane_tag;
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
  reservation_station #(
      .AGE_ISSUE(AGE_ISSUE),
      .PREISSUE_VALID_COFACTOR(1'b1),
      .PREISSUE_RAW_WAKEUP(1'b1),
      .PREISSUE_READY_EXPORT(PREISSUE_READY_EXPORT),
      .HAS_SRC3(1'b0),
      .ISSUE_REPAIR_BYPASS(1'b0),
      .ALLOC_INDEXED_REPAIR(1'b1),
      .DISPATCH_REPAIR_BYPASS(1'b0),
      .B2B_WAKEUP(1'b1),
      .B2B_EXTERNAL_LANES(1'b1)
  ) station (
      .i_clk(i_clk),
      .i_oldest_ready(oldest_ready),
      .i_b2b_allow(b2b_allow),
      .i_cdb(merged_0),
      .i_cdb_2(merged_1),
      .i_b2b_lane_valid(b2b_lane_valid),
      .i_b2b_lane_tag(b2b_lane_tag),
      .i_pre_issue_raw_valid({
        enable && early_load.valid && !early_load.exception, registered_1.valid, registered_0.valid
      }),
      .i_pre_issue_raw_tags({early_load.tag, registered_1.tag, registered_0.tag})
  );
endmodule
