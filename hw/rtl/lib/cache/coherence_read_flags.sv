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

// Allocation and completion masks update per-slot read status.
module coherence_read_flags (
`ifndef SYNTHESIS
`ifndef FORMAL
    // Sample consistency checks at the consuming edge; formal checks every valuation.
    input logic i_clk,
`endif
`endif
    input logic [7:0] i_valid,
    input logic [7:0] i_miss,
    input logic [7:0] i_ready,
    input logic [7:0] i_error,
    input logic i_allocate_valid,
    input logic [2:0] i_allocate_id,
    input logic i_response_valid,
    input logic [2:0] i_response_id,
    input logic i_failure_valid,
    input logic [2:0] i_failure_id,
    input logic i_failure_error,
    input logic i_hit_valid,
    input logic [2:0] i_hit_id,
    input logic i_fill_valid,
    input logic [2:0] i_fill_id,
    // Further slots a grant or lookup answers beside its own read. They hold
    // valid, unready reads, so no allocation or response meets them.
    input logic [7:0] i_answer_mask,
    input logic i_miss_valid,
    // A hit-path answer completes its slot as a hit does.
    input logic i_path_valid,
    input logic [2:0] i_path_id,
    // Slots a failure, hit, fill, hit-path answer or further answer completes
    // this cycle.
    output logic [7:0] o_complete,
    output logic [7:0] o_valid,
    output logic [7:0] o_miss,
    output logic [7:0] o_ready,
    output logic [7:0] o_error
);
  logic [7:0] response_mask, failure_mask, hit_mask, fill_mask, path_mask;
  (* keep = "true" *) logic [7:0] complete_mask, ready_preserved, error_preserved, error_set;
  (* keep = "true" *) logic [7:0] miss_mask, valid_preserved;
  assign response_mask = i_response_valid ? 8'h01 << i_response_id : '0;
  assign failure_mask = i_failure_valid ? 8'h01 << i_failure_id : '0;
  assign hit_mask = i_hit_valid ? 8'h01 << i_hit_id : '0;
  assign fill_mask = i_fill_valid ? 8'h01 << i_fill_id : '0;
  assign path_mask = i_path_valid ? 8'h01 << i_path_id : '0;
  assign complete_mask = failure_mask | hit_mask | fill_mask | path_mask | i_answer_mask;
  assign o_complete = complete_mask;
  // A response normally takes a ready slot, which no completion meets; a
  // completion that leaves on the response register in its own cycle ends
  // the slot.
  wire [7:0] ready_set = complete_mask & ~response_mask;
  assign ready_preserved = i_ready & ~response_mask;
  assign error_preserved = i_error & ~failure_mask;
  assign error_set = failure_mask & {8{i_failure_error}};
  assign valid_preserved = i_valid & ~response_mask;
  assign miss_mask = i_miss_valid ? 8'h01 << i_hit_id : '0;
  (* keep = "true" *) logic [7:0] selected_slot;
  assign selected_slot = 8'h01 << i_allocate_id;
  // The response mask can arrive late from grant service. Allocation
  // always sets its slot, so decode it independently of valid_preserved.
  logic [7:0] allocation_mask;
  assign allocation_mask = i_allocate_valid ? selected_slot : '0;
  assign o_valid = valid_preserved | allocation_mask;
  (* keep = "true" *) logic [7:0] miss_choices[2];
  (* keep = "true" *) logic [7:0] ready_choices[2], error_choices[2];
  for (genvar allocated = 0; allocated < 2; allocated++) begin : gen_allocation_choice
    wire [7:0] mask = allocated != 0 ? selected_slot : '0;
    assign miss_choices[allocated]  = miss_mask | (i_miss & ~mask);
    assign ready_choices[allocated] = ready_set | (ready_preserved & ~mask);
    assign error_choices[allocated] = error_set | (error_preserved & ~mask);
  end
  assign o_miss  = miss_choices[i_allocate_valid];
  assign o_ready = ready_choices[i_allocate_valid];
  assign o_error = error_choices[i_allocate_valid];

`ifndef SYNTHESIS
  logic [7:0] reference_ready, reference_error, reference_valid, reference_miss;
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    reference_valid = i_valid;
    reference_miss  = i_miss;
    reference_ready = i_ready;
    reference_error = i_error;
    if (i_response_valid) begin
      reference_ready[i_response_id] = 1'b0;
      reference_valid[i_response_id] = 1'b0;
    end
    if (i_allocate_valid) begin
      reference_valid[i_allocate_id] = 1'b1;
      reference_miss[i_allocate_id]  = 1'b0;
      reference_ready[i_allocate_id] = 1'b0;
      reference_error[i_allocate_id] = 1'b0;
    end
    if (i_failure_valid) begin
      reference_ready[i_failure_id] = 1'b1;
      reference_error[i_failure_id] = i_failure_error;
    end
    if (i_hit_valid) reference_ready[i_hit_id] = 1'b1;
    if (i_fill_valid) reference_ready[i_fill_id] = 1'b1;
    if (i_path_valid) reference_ready[i_path_id] = 1'b1;
    for (int slot = 0; slot < 8; slot++) if (i_answer_mask[slot]) reference_ready[slot] = 1'b1;
    if (i_miss_valid) reference_miss[i_hit_id] = 1'b1;
    if (i_response_valid) reference_ready[i_response_id] = 1'b0;
    p_read_flags_exact :
    assert ({o_valid, o_miss, o_ready, o_error} ==
        {reference_valid, reference_miss, reference_ready, reference_error});
  end
`endif

`ifdef COHERENCE_HELPER_COVER
always_comb begin
  c_miss: cover (i_miss_valid && i_valid[i_hit_id] && !i_ready[i_hit_id] &&
      !i_miss[i_hit_id] && o_valid[i_hit_id] && o_miss[i_hit_id] && !o_ready[i_hit_id]);
  c_fill_other: cover (i_fill_valid && i_valid[i_fill_id] && !i_ready[i_fill_id] &&
      (|i_answer_mask) && !i_answer_mask[i_fill_id] &&
      (i_answer_mask & i_valid & ~i_ready) == i_answer_mask &&
      o_complete[i_fill_id] && o_ready[i_fill_id] &&
      (o_complete & o_ready & i_answer_mask) == i_answer_mask);
end
`endif

endmodule
