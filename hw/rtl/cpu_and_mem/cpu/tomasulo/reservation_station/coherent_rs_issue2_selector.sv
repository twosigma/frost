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

module coherent_rs_issue2_selector #(
    parameter int unsigned DEPTH = 16,
    // Exclude the lowest entry of i_lower_ready, a superset of i_ready,
    // instead of the lowest entry of i_ready.
    parameter bit LOWER_READY = 1'b0
) (
    input logic [DEPTH-1:0] i_ready,
    input logic [DEPTH-1:0] i_lower_ready = '0,
    input logic [DEPTH-1:0] i_branch_class,
    output logic o_issue_2_valid,
    output logic [$clog2(DEPTH)-1:0] o_issue_2_idx,
    output logic [DEPTH-1:0] o_issue_2_onehot
);
  localparam int unsigned IdxWidth = $clog2(DEPTH);
  logic [DEPTH-1:0] lower;
  assign lower = LOWER_READY ? i_lower_ready : i_ready;
  (* keep = "true" *) logic [DEPTH-1:0] eligible;
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_eligibility
    if (entry == 0) begin : gen_first
      assign eligible[entry] = 1'b0;
    end else begin : gen_later
      assign eligible[entry] = i_ready[entry] && !i_branch_class[entry] && (|lower[entry-1:0]);
    end
  end
  assign o_issue_2_onehot = eligible & (~eligible + DEPTH'(1));
  localparam int unsigned Leaves = 1 << $clog2((DEPTH + 1) / 2);
  localparam int unsigned Nodes  = 2 * Leaves - 1;
  (* keep = "true" *) logic [Nodes-1:0] ready_present, nonbranch_present, pair_present;
  for (genvar leaf = 0; leaf < Leaves; leaf++) begin : gen_presence_leaf
    localparam int unsigned Node   = Leaves - 1 + leaf;
    localparam int unsigned First  = 2 * leaf;
    localparam int unsigned Second = First + 1;
    if (Second < DEPTH) begin : gen_pair
      assign ready_present[Node] = lower[First] || lower[Second];
      assign nonbranch_present[Node] =
          (i_ready[First] && !i_branch_class[First]) ||
          (i_ready[Second] && !i_branch_class[Second]);
      assign pair_present[Node] = lower[First] && i_ready[Second] && !i_branch_class[Second];
    end else if (First < DEPTH) begin : gen_single
      assign ready_present[Node] = lower[First];
      assign nonbranch_present[Node] = i_ready[First] && !i_branch_class[First];
      assign pair_present[Node] = 1'b0;
    end else begin : gen_padding
      assign ready_present[Node] = 1'b0;
      assign nonbranch_present[Node] = 1'b0;
      assign pair_present[Node] = 1'b0;
    end
  end
  for (genvar node = 0; node < Leaves - 1; node++) begin : gen_presence_node
    localparam int unsigned Left  = 2 * node + 1;
    localparam int unsigned Right = 2 * node + 2;
    assign ready_present[node] = ready_present[Left] || ready_present[Right];
    assign nonbranch_present[node] = nonbranch_present[Left] || nonbranch_present[Right];
    assign pair_present[node] = pair_present[Left] || pair_present[Right] ||
        (ready_present[Left] && nonbranch_present[Right]);
  end
  assign o_issue_2_valid = pair_present[0];
  always_comb begin
    o_issue_2_idx = '0;
    for (int entry = 0; entry < DEPTH; entry++) begin
      o_issue_2_idx |= IdxWidth'(entry) & {IdxWidth{o_issue_2_onehot[entry]}};
    end
  end
`ifdef FORMAL
  logic reference_valid;
  logic [IdxWidth-1:0] reference_index;
  logic [DEPTH-1:0] reference_onehot;
  rs_issue2_selector #(
      .DEPTH(DEPTH),
      .LOWER_READY(LOWER_READY)
  ) reference_selector (
      .i_ready,
      .i_lower_ready,
      .i_branch_class,
      .o_issue_2_valid(reference_valid),
      .o_issue_2_idx(reference_index),
      .o_issue_2_onehot(reference_onehot)
  );
  always_comb begin
    p_issue_valid_exact : assert (o_issue_2_valid == reference_valid);
    p_issue_index_exact : assert (o_issue_2_idx == reference_index);
    p_issue_onehot_exact : assert (o_issue_2_onehot == reference_onehot);
  end
`endif
endmodule

// Oldest-first, branch-first dual-issue selector driven by a strict
// lower-triangular age matrix (i_age_tri[i*(i-1)/2 + j] == 1 iff entry j is
// strictly older than entry i, for 0 <= j < i < DEPTH).
//
// Port 0 selects the oldest ready branch if any branch is ready, else the
// oldest ready non-branch entry. Port 1 selects the oldest ready non-branch
// entry in i_ready_p1 other than port 0's pick (including entry 0 when port 0
// picks a branch or an older higher-index entry).
//
// With PRE_SPLIT=0 each row compares only against rows that outrank it.
// Class and age determine that relation independently of readiness. A split
// caller supplies the two ready sets separately, so both sets rank by age.
//
// With USE_POP1=1 and transitive age ordering on live entries, port 1's
// second-oldest non-branch candidate (popcount(older & ready) == 1) is
// computed in parallel with the oldest candidate by sharing 6-input triple
// reductions (any3 / two3). Folded group-pick and group-index outputs feed
// reservation_station's 4-entry grouped operand/payload selection directly.
/* verilator lint_off DECLFILENAME */
module rs_age_branch_selector #(
    parameter int unsigned DEPTH = 16,
    parameter bit B2B_PORT1 = 1'b0,
    parameter bit USE_POP1 = 1'b1,
    parameter bit FAST_VALID = 1'b1,
    parameter bit PRE_SPLIT = 1'b0,
    localparam int unsigned AgeTriBits = (DEPTH > 1) ? ((DEPTH * (DEPTH - 1)) / 2) : 1,
    localparam int unsigned NumGroups = (DEPTH + 3) / 4,
    localparam int unsigned GroupIdxWidth = (NumGroups > 1) ? $clog2(NumGroups) : 1,
    localparam int unsigned IdxWidth = (DEPTH > 1) ? $clog2(DEPTH) : 1
) (
    input  logic [        DEPTH-1:0] i_ready_p0,
    input  logic [        DEPTH-1:0] i_ready_p1,
    input  logic [        DEPTH-1:0] i_r_br_pre = '0,
    input  logic [        DEPTH-1:0] i_r_alu0_pre = '0,
    input  logic [        DEPTH-1:0] i_branch_class,
    input  logic [   AgeTriBits-1:0] i_age_tri,
    output logic [        DEPTH-1:0] o_p0_oh,
    output logic                     o_p0_valid,
    output logic [  NumGroups*2-1:0] o_p0_group_pick,
    output logic [GroupIdxWidth-1:0] o_p0_group_idx,
    output logic                     o_p1_valid,
    output logic [     IdxWidth-1:0] o_p1_idx,
    output logic [        DEPTH-1:0] o_p1_oh
);
  localparam int unsigned NumOther   = (DEPTH > 1) ? (DEPTH - 1) : 1;
  localparam int unsigned NumTriples = (NumOther + 2) / 3;
  localparam int unsigned NumNibbles = (DEPTH + 3) / 4;

  logic [DEPTH-1:0] older[DEPTH];
  for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_older_row
    for (genvar j = 0; j < int'(DEPTH); j++) begin : gen_older_col
      if (i == j) begin : gen_diag
        assign older[i][j] = 1'b0;
      end else if (i > j) begin : gen_lower
        assign older[i][j] = i_age_tri[(i*(i-1))/2+j];
      end else begin : gen_upper
        assign older[i][j] = ~i_age_tri[(j*(j-1))/2+i];
      end
    end
  end

  // For a unified ready mask, build the blocking relation independently
  // of readiness. A branch beats every non-branch, and age breaks ties
  // within a class. Split inputs instead supply independent class masks.
  logic [DEPTH-1:0] ahead[DEPTH];
  logic [DEPTH-1:0] older_alu[DEPTH];
  for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_priority
    for (genvar j = 0; j < int'(DEPTH); j++) begin : gen_competitor
      assign ahead[i][j] = PRE_SPLIT || (i_branch_class[i] == i_branch_class[j]) ?
          older[i][j] : i_branch_class[j];
      assign older_alu[i][j] = older[i][j] && (PRE_SPLIT || !i_branch_class[j]);
    end
  end

  logic [DEPTH-1:0] r_br;
  logic [DEPTH-1:0] r_alu0;
  logic [DEPTH-1:0] r_alu1;
  assign r_br   = PRE_SPLIT ? i_r_br_pre : (i_ready_p0 & i_branch_class);
  assign r_alu0 = PRE_SPLIT ? i_r_alu0_pre : (i_ready_p0 & ~i_branch_class);
  assign r_alu1 = B2B_PORT1 ? r_alu0 : (i_ready_p1 & ~i_branch_class);

  wire [DEPTH-1:0] primary_ready = PRE_SPLIT ? r_br : i_ready_p0;
  wire [DEPTH-1:0] alu_ready = PRE_SPLIT ? r_alu0 : i_ready_p0;
  logic any_br;
  assign any_br = |r_br;

  wire use_alu = PRE_SPLIT && !any_br;
  (* keep = "true" *) logic [DEPTH-1:0] oh_primary;
  (* keep = "true" *) logic [DEPTH-1:0] oh_alu0;
  (* keep = "true" *) logic [DEPTH-1:0] r_no_two;
  (* keep = "true" *) logic [DEPTH-1:0] one_any;

  // Silence unused-input lint warnings across PRE_SPLIT / B2B_PORT1 / USE_POP1 modes.
  logic unused_inputs;
  assign unused_inputs = ^{
    i_ready_p0, i_ready_p1, i_r_br_pre, i_r_alu0_pre, i_branch_class, i_age_tri, r_no_two, one_any
  };

  for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_p0_rank
    (* keep = "true" *)logic [NumTriples-1:0] primary_any3;
    (* keep = "true" *)logic [NumTriples-1:0] alu0_any3;
    for (genvar t = 0; t < int'(NumTriples); t++) begin : gen_triple
      localparam int unsigned K0 = 3 * t;
      localparam int unsigned K1 = 3 * t + 1;
      localparam int unsigned K2 = 3 * t + 2;
      localparam int unsigned J0 = (K0 < i) ? K0 : (K0 + 1);
      localparam int unsigned J1 = (K1 < i) ? K1 : (K1 + 1);
      localparam int unsigned J2 = (K2 < i) ? K2 : (K2 + 1);
      wire b0 = (K0 + 1 < int'(DEPTH)) ? (primary_ready[J0] & ahead[i][J0]) : 1'b0;
      wire b1 = (K1 + 1 < int'(DEPTH)) ? (primary_ready[J1] & ahead[i][J1]) : 1'b0;
      wire b2 = (K2 + 1 < int'(DEPTH)) ? (primary_ready[J2] & ahead[i][J2]) : 1'b0;
      wire a0 = (K0 + 1 < int'(DEPTH)) ? (alu_ready[J0] & older_alu[i][J0]) : 1'b0;
      wire a1 = (K1 + 1 < int'(DEPTH)) ? (alu_ready[J1] & older_alu[i][J1]) : 1'b0;
      wire a2 = (K2 + 1 < int'(DEPTH)) ? (alu_ready[J2] & older_alu[i][J2]) : 1'b0;
      assign primary_any3[t] = b0 | b1 | b2;
      assign alu0_any3[t] = a0 | a1 | a2;
    end
    assign oh_primary[i] = primary_ready[i] & ~(|primary_any3);
    assign oh_alu0[i] = r_alu0[i] & ~(|alu0_any3);

    if (B2B_PORT1 && USE_POP1) begin : gen_b2b_pop1
      (* keep = "true" *) logic [NumTriples-1:0] alu0_two3;
      for (genvar t = 0; t < int'(NumTriples); t++) begin : gen_two3
        localparam int unsigned K0 = 3 * t;
        localparam int unsigned K1 = 3 * t + 1;
        localparam int unsigned K2 = 3 * t + 2;
        localparam int unsigned J0 = (K0 < i) ? K0 : (K0 + 1);
        localparam int unsigned J1 = (K1 < i) ? K1 : (K1 + 1);
        localparam int unsigned J2 = (K2 < i) ? K2 : (K2 + 1);
        wire a0 = (K0 + 1 < int'(DEPTH)) ? (alu_ready[J0] & older_alu[i][J0]) : 1'b0;
        wire a1 = (K1 + 1 < int'(DEPTH)) ? (alu_ready[J1] & older_alu[i][J1]) : 1'b0;
        wire a2 = (K2 + 1 < int'(DEPTH)) ? (alu_ready[J2] & older_alu[i][J2]) : 1'b0;
        assign alu0_two3[t] = (a0 & a1) | (a0 & a2) | (a1 & a2);
      end
      assign r_no_two[i] = r_alu0[i] & ~(|alu0_two3);
      logic one_any_i;
      always_comb begin
        one_any_i = 1'b0;
        for (int t = 0; t < int'(NumTriples); t++) begin
          one_any_i |= (alu0_any3 == (NumTriples'(1) << t));
        end
      end
      assign one_any[i] = one_any_i;
    end else begin : gen_no_b2b_pop1
      assign r_no_two[i] = 1'b0;
      assign one_any[i]  = 1'b0;
    end
  end

  assign o_p0_oh = use_alu ? oh_alu0 : oh_primary;

  (* keep = "true" *)logic [NumGroups-1:0] g_any_p0;
  (* keep = "true" *)logic [NumGroups-1:0] g_any_alu;
  for (genvar g = 0; g < int'(NumGroups); g++) begin : gen_p0_group
    wire [3:0] p0_g = {
      (4 * g + 3 < int'(DEPTH)) ? oh_primary[4*g+3] : 1'b0,
      (4 * g + 2 < int'(DEPTH)) ? oh_primary[4*g+2] : 1'b0,
      (4 * g + 1 < int'(DEPTH)) ? oh_primary[4*g+1] : 1'b0,
      (4 * g + 0 < int'(DEPTH)) ? oh_primary[4*g+0] : 1'b0
    };
    wire [3:0] alu_g = {
      (4 * g + 3 < int'(DEPTH)) ? oh_alu0[4*g+3] : 1'b0,
      (4 * g + 2 < int'(DEPTH)) ? oh_alu0[4*g+2] : 1'b0,
      (4 * g + 1 < int'(DEPTH)) ? oh_alu0[4*g+1] : 1'b0,
      (4 * g + 0 < int'(DEPTH)) ? oh_alu0[4*g+0] : 1'b0
    };
    assign o_p0_group_pick[2*g+1] = use_alu ? (alu_g[3] | alu_g[2]) : (p0_g[3] | p0_g[2]);
    assign o_p0_group_pick[2*g+0] = use_alu ? (alu_g[3] | alu_g[1]) : (p0_g[3] | p0_g[1]);
    assign g_any_p0[g] = |p0_g;
    assign g_any_alu[g] = |alu_g;
  end

  always_comb begin
    o_p0_group_idx = '0;
    for (int g = 0; g < int'(NumGroups); g++) begin
      o_p0_group_idx |= GroupIdxWidth'(g) & {GroupIdxWidth{use_alu ? g_any_alu[g] : g_any_p0[g]}};
    end
  end

  logic use_first;
  assign use_first = B2B_PORT1 ? any_br : (any_br || !(|(oh_alu0 & r_alu1)));

  if (B2B_PORT1 && USE_POP1) begin : gen_p1_b2b_pop1
    for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_bit
      assign o_p1_oh[i] = any_br ? oh_alu0[i] : (r_no_two[i] & one_any[i]);
    end
  end else if (!B2B_PORT1 && USE_POP1) begin : gen_p1_nob2b_pop1
    (* keep = "true" *)logic [DEPTH-1:0] oh_alu1;
    (* keep = "true" *)logic [DEPTH-1:0] oh_alu1_pop1;
    for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_p1_rank
      (* keep = "true" *)logic [NumTriples-1:0] alu1_any3;
      (* keep = "true" *)logic [NumTriples-1:0] alu1_two3;
      for (genvar t = 0; t < int'(NumTriples); t++) begin : gen_triple
        localparam int unsigned K0 = 3 * t;
        localparam int unsigned K1 = 3 * t + 1;
        localparam int unsigned K2 = 3 * t + 2;
        localparam int unsigned J0 = (K0 < i) ? K0 : (K0 + 1);
        localparam int unsigned J1 = (K1 < i) ? K1 : (K1 + 1);
        localparam int unsigned J2 = (K2 < i) ? K2 : (K2 + 1);
        wire a0 = (K0 + 1 < int'(DEPTH)) ? (r_alu1[J0] & older[i][J0]) : 1'b0;
        wire a1 = (K1 + 1 < int'(DEPTH)) ? (r_alu1[J1] & older[i][J1]) : 1'b0;
        wire a2 = (K2 + 1 < int'(DEPTH)) ? (r_alu1[J2] & older[i][J2]) : 1'b0;
        assign alu1_any3[t] = a0 | a1 | a2;
        assign alu1_two3[t] = (a0 & a1) | (a0 & a2) | (a1 & a2);
      end
      assign oh_alu1[i] = r_alu1[i] & ~(|alu1_any3);
      (* keep = "true" *)logic r1_no_two_i;
      (* keep = "true" *)logic one1_any_i;
      assign r1_no_two_i = r_alu1[i] & ~(|alu1_two3);
      logic one1_any_comb;
      always_comb begin
        one1_any_comb = 1'b0;
        for (int t = 0; t < int'(NumTriples); t++) begin
          one1_any_comb |= (alu1_any3 == (NumTriples'(1) << t));
        end
      end
      assign one1_any_i      = one1_any_comb;
      assign oh_alu1_pop1[i] = r1_no_two_i & one1_any_i;
      assign o_p1_oh[i]      = use_first ? oh_alu1[i] : oh_alu1_pop1[i];
    end
  end else begin : gen_p1_serial_mask
    logic [DEPTH-1:0] r_alu1_2nd;
    assign r_alu1_2nd = r_alu1 & ~o_p0_oh;
    for (genvar i = 0; i < int'(DEPTH); i++) begin : gen_p1_rank
      (* keep = "true" *) logic [NumTriples-1:0] alu1_any3;
      for (genvar t = 0; t < int'(NumTriples); t++) begin : gen_triple
        localparam int unsigned K0 = 3 * t;
        localparam int unsigned K1 = 3 * t + 1;
        localparam int unsigned K2 = 3 * t + 2;
        localparam int unsigned J0 = (K0 < i) ? K0 : (K0 + 1);
        localparam int unsigned J1 = (K1 < i) ? K1 : (K1 + 1);
        localparam int unsigned J2 = (K2 < i) ? K2 : (K2 + 1);
        wire a0 = (K0 + 1 < int'(DEPTH)) ? (r_alu1_2nd[J0] & older[i][J0]) : 1'b0;
        wire a1 = (K1 + 1 < int'(DEPTH)) ? (r_alu1_2nd[J1] & older[i][J1]) : 1'b0;
        wire a2 = (K2 + 1 < int'(DEPTH)) ? (r_alu1_2nd[J2] & older[i][J2]) : 1'b0;
        assign alu1_any3[t] = a0 | a1 | a2;
      end
      assign o_p1_oh[i] = r_alu1_2nd[i] & ~(|alu1_any3);
    end
  end

  (* keep = "true" *)logic [NumNibbles-1:0] n_any;
  (* keep = "true" *)logic [NumNibbles-1:0] n_two;
  for (genvar n = 0; n < int'(NumNibbles); n++) begin : gen_nibble
    wire [3:0] nib = {
      (4 * n + 3 < int'(DEPTH)) ? r_alu1[4*n+3] : 1'b0,
      (4 * n + 2 < int'(DEPTH)) ? r_alu1[4*n+2] : 1'b0,
      (4 * n + 1 < int'(DEPTH)) ? r_alu1[4*n+1] : 1'b0,
      (4 * n + 0 < int'(DEPTH)) ? r_alu1[4*n+0] : 1'b0
    };
    assign n_any[n] = |nib;
    assign n_two[n] = (nib[0] & nib[1]) | (nib[0] & nib[2]) | (nib[0] & nib[3]) |
                      (nib[1] & nib[2]) | (nib[1] & nib[3]) | (nib[2] & nib[3]);
  end

  logic any_two_nibbles;
  always_comb begin
    any_two_nibbles = 1'b0;
    for (int a = 0; a < int'(NumNibbles); a++) begin
      for (int b = a + 1; b < int'(NumNibbles); b++) begin
        any_two_nibbles |= n_any[a] & n_any[b];
      end
    end
  end

  logic any_alu1;
  logic two_alu1;
  assign any_alu1   = |n_any;
  assign two_alu1   = (|n_two) | any_two_nibbles;
  assign o_p0_valid = PRE_SPLIT ? (any_br || (|r_alu0)) : (|i_ready_p0);
  assign o_p1_valid = FAST_VALID ? (use_first ? any_alu1 : two_alu1) : (|o_p1_oh);

  always_comb begin
    o_p1_idx = '0;
    for (int i = 0; i < int'(DEPTH); i++) begin
      o_p1_idx |= IdxWidth'(i) & {IdxWidth{o_p1_oh[i]}};
    end
  end
endmodule
/* verilator lint_on DECLFILENAME */
