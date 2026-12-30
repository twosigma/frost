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

// Two committed instruction owners. Masks and flags remain live through the
// last actual write, except that SOURCE_RELEASE ends the reservation of an
// owner's sources when it finishes. Completion follows allocation order even
// when a younger broadcast writes before older arithmetic returns.
// With REGISTERED_HAZARD the caller states the next request masks whenever
// an owner is live or being allocated:
// i_next_a_* when i_next_a, else i_next_b_* when i_next_b, else unchanged.
// Each owner's conflict with the request is then registered on the edge that
// changes either mask set, so admission reads two registered verdicts.
module vec_fp_contexts #(
    parameter bit REGISTERED_HAZARD = 1'b0,
    // Release an owner's source registers once it has finished. A caller sets
    // this if an instruction is allocated only after every earlier owner has
    // read its sources.
    parameter bit SOURCE_RELEASE = 1'b0
) (
    input logic i_clk,
    i_rst,
    input logic i_allocate,
    i_overlap,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    // Without REGISTERED_HAZARD, the caller may prepare a hazard query before
    // allocation. An allocation with live owners must match that query; an
    // empty queue needs no lookup.
    input logic i_query_overlap = 1'b0,
    input logic [31:0] i_query_rw_mask = '0,
    i_query_wr_mask = '0,
    input logic [1:0] i_forward = 2'b00,
    input logic [4:0] i_forward_addr = '0,  // Register address to check for forwarding.
    output logic [31:0] o_forward_mask,
    output logic o_forward_hit,  // Forwarding is available for i_forward_addr.
    input logic i_next_a = 1'b0,
    input logic [31:0] i_next_a_rw_mask = '0,
    input logic [31:0] i_next_a_wr_mask = '0,
    input logic i_next_b = 1'b0,
    input logic [31:0] i_next_b_rw_mask = '0,
    input logic [31:0] i_next_b_wr_mask = '0,
    output logic o_pmu_conflict,
    output logic o_ready,
    o_allocate_id,
    o_busy,
    output logic [31:0] o_wr_mask,
    output logic [31:0] o_rw_mask,
    input logic i_reserve,
    i_reserve_id,
    input logic i_write,
    i_write_id,
    input logic i_finish,
    i_finish_id,
    input logic i_flags_valid,
    i_flags_id,
    input logic [4:0] i_flags,
    output logic o_done,
    o_done_id,
    output logic o_flags_valid,
    output logic [4:0] o_flags
);
  logic [1:0] valid_q, finished_q, overlap_q;
  logic head_q, tail_q;
  logic [31:0] rw_q[2], wr_q[2];
  logic [5:0] pending_q[2];
  logic [4:0] flags_q  [2];
  logic complete, retiring;
  logic [1:0] owner_forward;
  (* keep = "true" *)logic [1:0] owner_blocked;
  (* keep = "true" *)logic [1:0] retire_candidate;
  (* keep = "true" *)logic [1:0] owner_retiring;
  (* keep = "true" *)logic [1:0] forward_hit_raw;
  // A request conflicts with an owner when either writes a register the other
  // reads or writes. With SOURCE_RELEASE the owner has read its sources, so
  // only its writes count.
  function automatic logic conflicts(input logic [31:0] rw, input logic [31:0] wr,
                                     input logic [31:0] owner_rw, input logic [31:0] owner_wr);
    conflicts = |((rw & owner_wr) | (SOURCE_RELEASE ? 32'd0 : wr & owner_rw));
  endfunction
  logic [1:0] conflict_q;
  for (genvar k = 0; k < 2; k++) begin : g_owner_admission
    assign owner_forward[k] = i_forward[k] && finished_q[k] && overlap_q[k];
    // A live owner blocks slot reuse, exclusive work and unresolved conflicts.
    // Keep that verdict separate from the owner's final write qualification.
    assign owner_blocked[k] = valid_q[k] &&
        (tail_q == 1'(k) || !(REGISTERED_HAZARD ? i_overlap : i_query_overlap) ||
         !overlap_q[k] || (!owner_forward[k] &&
         (REGISTERED_HAZARD ? conflict_q[k] :
          conflicts(
        i_query_rw_mask, i_query_wr_mask, rw_q[k], wr_q[k]
    ))));
    // Only a finished head with at most one write left can retire.
    // Check the balance in parallel with the write port grant.
    assign retire_candidate[k] = valid_q[k] && finished_q[k] && head_q == 1'(k) &&
        pending_q[k][5:1] == '0;
    assign owner_retiring[k] = retire_candidate[k] &&
        (!pending_q[k][0] || (i_write && i_write_id == 1'(k)));
  end
  // Index each owner's destination mask before gating with late owner_retiring.
  for (genvar k = 0; k < 2; k++) begin : g_forward_hit
    assign forward_hit_raw[k] = valid_q[k] && owner_forward[k] && wr_q[k][i_forward_addr];
  end
  assign o_forward_hit = |(forward_hit_raw & ~owner_retiring);
  always_comb begin
    o_wr_mask = '0;
    o_rw_mask = '0;
    o_forward_mask = '0;
    for (int k = 0; k < 2; k++) begin
      if (valid_q[k]) begin
        o_wr_mask |= wr_q[k];
        o_rw_mask |= SOURCE_RELEASE && finished_q[k] ? wr_q[k] : rw_q[k];
      end
      if (valid_q[k] && !owner_retiring[k]) begin
        // The producer has captured every source before releasing its owner.
        // A qualified consumer receives the older rounded destination beats.
        if (owner_forward[k]) o_forward_mask |= wr_q[k];
      end
    end
  end
  // conflict_q[k] equals conflicts(i_rw_mask, i_wr_mask, rw_q[k], wr_q[k]) for a
  // live owner: the edge that allocates k loads the current request masks as
  // its own, and the edge that changes the request takes its next masks.
  if (REGISTERED_HAZARD) begin : g_registered_hazard
    logic a_new, b_new, keep_new;
    logic [1:0] a_old, b_old;
    assign a_new = conflicts(i_next_a_rw_mask, i_next_a_wr_mask, i_rw_mask, i_wr_mask);
    assign b_new = conflicts(i_next_b_rw_mask, i_next_b_wr_mask, i_rw_mask, i_wr_mask);
    assign keep_new = conflicts(i_rw_mask, i_wr_mask, i_rw_mask, i_wr_mask);
    always_comb begin
      for (int k = 0; k < 2; k++) begin
        a_old[k] = conflicts(i_next_a_rw_mask, i_next_a_wr_mask, rw_q[k], wr_q[k]);
        b_old[k] = conflicts(i_next_b_rw_mask, i_next_b_wr_mask, rw_q[k], wr_q[k]);
      end
    end
    always_ff @(posedge i_clk) begin
      for (int k = 0; k < 2; k++) begin
        if (i_allocate && tail_q == 1'(k))
          conflict_q[k] <= i_next_a ? a_new : i_next_b ? b_new : keep_new;
        else if (i_next_a) conflict_q[k] <= a_old[k];
        else if (i_next_b) conflict_q[k] <= b_old[k];
      end
    end
  end else begin : g_combinational_hazard
    assign conflict_q = '0;
  end
  assign o_busy = |valid_q;
  assign o_allocate_id = tail_q;
  assign o_pmu_conflict = |(valid_q & conflict_q & ~owner_forward);
  assign o_ready = &(~owner_blocked | owner_retiring);
  // A finished producer cannot reserve another beat. Admission therefore
  // uses its registered finish state and the actual final write directly.
  // An empty producer can still complete on its finish edge; its owner is
  // available to admission after that edge.
  assign retiring = |owner_retiring;
  assign complete = retiring || (valid_q[head_q] && i_finish && i_finish_id == head_q &&
      (pending_q[head_q] == 0 ||
       (pending_q[head_q] == 1 && i_write && i_write_id == head_q)) &&
      !(i_reserve && i_reserve_id == head_q));

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      valid_q <= '0;
      head_q <= 1'b0;
      tail_q <= 1'b0;
      o_done <= 1'b0;
      o_flags_valid <= 1'b0;
    end else begin
      o_done <= complete;
      o_flags_valid <= 1'b0;
      if (complete) begin
        valid_q[head_q] <= 1'b0;
        head_q <= !head_q;
        o_done_id <= head_q;
        o_flags <= flags_q[head_q] | ((i_flags_valid && i_flags_id == head_q) ? i_flags : 5'd0);
        o_flags_valid <= |(flags_q[head_q] |
            ((i_flags_valid && i_flags_id == head_q) ? i_flags : 5'd0));
      end
      for (int k = 0; k < 2; k++) begin
        if (i_allocate && tail_q == 1'(k)) begin
          valid_q[k] <= 1'b1;
          finished_q[k] <= 1'b0;
          overlap_q[k] <= i_overlap;
          pending_q[k] <= '0;
          flags_q[k] <= '0;
          rw_q[k] <= i_rw_mask;
          wr_q[k] <= i_wr_mask;
          tail_q <= !tail_q;
        end else begin
          if (i_finish && i_finish_id == 1'(k)) finished_q[k] <= 1'b1;
          if (i_flags_valid && i_flags_id == 1'(k)) flags_q[k] <= flags_q[k] | i_flags;
          case ({
            i_reserve && i_reserve_id == 1'(k), i_write && i_write_id == 1'(k)
          })
            2'b10:   pending_q[k] <= pending_q[k] + 1'b1;
            2'b01:   pending_q[k] <= pending_q[k] - 1'b1;
            default: ;
          endcase
        end
      end
    end
  end
`ifndef SYNTHESIS
  // Checks start at the first reset: the inputs and owner state are arbitrary
  // before it in random-start simulation.
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      if (i_allocate) begin
        assert (o_ready);
        if (!REGISTERED_HAZARD && o_busy)
          assert (i_query_rw_mask == i_rw_mask && i_query_wr_mask == i_wr_mask &&
              i_query_overlap == i_overlap);
      end
      if (i_reserve)
        assert (valid_q[i_reserve_id] && !finished_q[i_reserve_id] &&
            pending_q[i_reserve_id] < 6'd63);
      if (i_write) assert (valid_q[i_write_id] && pending_q[i_write_id] != 0);
      if (i_finish) assert (valid_q[i_finish_id] && !finished_q[i_finish_id]);
      if (i_flags_valid) assert (valid_q[i_flags_id]);
      assert (!(valid_q == 2'b11 && head_q != tail_q));
      if (!$isunknown(i_forward_addr)) assert (o_forward_hit == o_forward_mask[i_forward_addr]);
      for (int k = 0; k < 2; k++) begin
        if (REGISTERED_HAZARD && valid_q[k])
          assert (conflict_q[k] == conflicts(i_rw_mask, i_wr_mask, rw_q[k], wr_q[k]));
      end
    end
  end
`endif
endmodule
