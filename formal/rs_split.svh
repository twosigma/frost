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

// Reference admission and occupancy using only the prior live bitmap.
wire a = dispatch_fire;
wire b = dispatch_fire_2;
logic [15:0] next_rows, expected_rows;
logic [3:0] first, second;
logic [15:0] available;
always_comb begin
  available = ~rs_valid;
  first = 0;
  second = 0;
  for (int j = 15; j >= 0; j--) if (available[j]) first = 4'(j);
  if (a) available[first] = 0;
  for (int j = 15; j >= 0; j--) if (available[j]) second = 4'(j);
  next_rows = rs_valid;
  if (issue_fire) next_rows[issue_idx] = 0;
  if (issue_fire_2) next_rows[issue_idx_2] = 0;
  if (a) next_rows[first] = 1;
  if (b) next_rows[second] = 1;
  for (int j = 0; j < 16; j++)
  if (i_flush_en && should_flush_entry(rs_rob_tag[j], i_flush_tag, i_rob_head_tag))
    next_rows[j] = 0;
  if (i_flush_all) next_rows = 0;
end
logic [4:0] tags[16];
logic [3*XLEN-1:0] payload[32];
wire [3*XLEN-1:0] triple = {o_issue.pc, o_issue.link_addr, o_issue.predicted_target};
wire recovering = i_flush_en || i_flush_all;
logic [2:0] wrap;
logic [3*XLEN-1:0] prior_payload;
logic [15:0] watching_sum;
logic [FLEN-1:0] sum_x[16], sum_y[16];
logic [4:0] sum_tag[16];
wire sum_issue = issue_fire && watching_sum[issue_idx];
logic blocked_intent;
always_ff @(posedge i_clk) begin
  if (!i_rst_n) begin
    expected_rows <= 0;
    blocked_intent <= 0;
    wrap <= 0;
    watching_sum <= 0;
  end else begin
    assert (rs_valid == expected_rows && count == $countones(expected_rows));
    expected_rows <= next_rows;
    if (i_flush_en) assert (!a && !b);
    if (!recovering) begin
      if (a) assert (i_intent_1 && count < 16 && free_idx == first);
      if (b) assert (i_intent_1 == a && count < 16 && alloc_idx_2 == second);
      if (a && b) assert (count <= 14 && dispatch_rob_tag != dispatch_rob_tag_2);
      for (int j = 0; j < 16; j++) begin
        if (rs_valid[j]) begin
          assert (tags[j] == rs_rob_tag[j]);
          if (a) assert (dispatch_rob_tag != tags[j]);
          if (b) assert (dispatch_rob_tag_2 != tags[j]);
        end
      end
      if (a) begin
        tags[first] <= dispatch_rob_tag;
        payload[dispatch_rob_tag] <= {
          i_dispatch.pc, i_dispatch.link_addr, i_dispatch.predicted_target
        };
      end
      if (b) begin
        tags[second] <= dispatch_rob_tag_2;
        payload[dispatch_rob_tag_2] <= {
          i_dispatch_2.pc, i_dispatch_2.link_addr, i_dispatch_2.predicted_target
        };
      end
    end
    if (stage2_valid && o_issue.is_branch_class) assert (triple == payload[stage2_rob_tag]);
    blocked_intent <= i_intent_1 && !a && !b;
    c_split_cancel : cover (blocked_intent && (recovering || !i_intent_1));
    c_split_dual : cover (a && b && count == 14 && i_intent_1 && !recovering);
    if (i_flush_all) wrap <= 0;
    else
      case (wrap)
        0:
        if ((a && dispatch_rob_tag == 31 && dispatch_is_branch_class) ||
          (b && dispatch_rob_tag_2 == 31 && dispatch_is_branch_class_2))
          wrap <= 1;
        1:
        if (stage2_valid && stage2_rob_tag == 0 && o_issue.op == riscv_pkg::JALR &&
          !i_fu_ready) begin
          prior_payload <= triple;
          wrap <= i_flush_en && i_flush_tag == 31 && stage2_should_flush ? 3 : 2;
        end else if (i_flush_en) wrap <= 0;
        2:
        if (i_flush_en || stage2_accept)
          wrap <= i_flush_en && i_flush_tag == 31 && stage2_should_flush ? 3 : 0;
        3: begin
          if ($past(stage2_should_flush)) assert (!stage2_valid);
          if (a && dispatch_rob_tag == 0)
            wrap <= dispatch_is_branch_class &&
            {i_dispatch.pc, i_dispatch.link_addr, i_dispatch.predicted_target} !=
                prior_payload ? 4 : 0;
        end
        default: begin
          c_split_wrap : cover (stage2_accept && stage2_rob_tag == 0 && triple != prior_payload);
          if (i_flush_en || (stage2_accept && stage2_rob_tag == 0)) wrap <= 0;
        end
      endcase
    for (int j = 0; j < 16; j++) begin
      if (!next_rows[j]) watching_sum[j] <= 0;
      else if (match && alloc_idx_2 == j) begin
        watching_sum[j] <= i_dispatch_2.op == riscv_pkg::ADD;
        sum_x[j] <= straight ? i_cdb.value : i_cdb_2.value;
        sum_y[j] <= straight ? i_cdb_2.value : i_cdb.value;
        sum_tag[j] <= dispatch_rob_tag_2;
      end
    end
    c_split_sum : cover (sum_issue);
    if ($past(i_rst_n && sum_issue))
      assert (stage2_valid && stage2_rob_tag == $past(
          sum_tag[issue_idx]
      ) && o_issue.src1_value == $past(
          sum_x[issue_idx]
      ) && o_issue.src2_value == $past(
          sum_y[issue_idx]
      ));
  end
end
