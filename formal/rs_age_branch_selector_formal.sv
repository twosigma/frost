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

// Compositional formal harness for rs_age_branch_selector and the strict
// lower-triangular age_tri update in reservation_station.
//
// MODE 0 (age_order_prove): Reset-rooted k-induction proving that 0/1/2-wide
//   allocations, arbitrary issue clears, partial flushes, and full flushes
//   (without clearing age_tri on flush) preserve strict transitivity on all
//   live entries rs_valid.
// MODE 1 (selector_equiv_prove): Unbounded equivalence of the production
//   rs_age_branch_selector (USE_POP1=1, FAST_VALID=1, B2B_PORT1=0/1,
//   PRE_SPLIT=0/1) against a textbook golden reference under exhaustive
//   all-triples transitivity on i_ready_p0. Uses 1-step well-founded prefix
//   induction on f_k = 0..DEPTH+1 over fixed (* anyconst *) inputs to discharge
//   minimal-element existence (GT_DEPTH) for Port 0 without extra assumptions,
//   proving all Port-0/Port-1 one-hot equivalences, p0_valid exactness, and
//   dut_p1_valid == |ref_r_p1_cand|.
// MODE 2 (cover): Reachability covers on the integrated 16-entry age_tri +
//   rs_age_branch_selector state machine from reset.
// MODE 3 (selector_p1_valid_prove): Companion well-founded prefix induction on
//   ref_r_p1_cand under the same exhaustive all-triples transitivity, proving
//   |ref_r_p1_cand| == |dut_p1_oh| and exact dut_p1_idx encoding. Combined with
//   MODE 1's dut_p1_valid == |ref_r_p1_cand|, this closes dut_p1_valid ==
//   |dut_p1_oh| and full dut_p1_idx exactness at DEPTH=16.
module rs_age_branch_selector_formal #(
    parameter int unsigned MODE = 0,
    parameter int unsigned DEPTH = 16,
    parameter bit B2B_PORT1 = 1'b1,
    parameter bit PRE_SPLIT = 1'b0,
    localparam int unsigned AgeTriBits = (DEPTH > 1) ? ((DEPTH * (DEPTH - 1)) / 2) : 1,
    localparam int unsigned NumGroups = (DEPTH + 3) / 4,
    localparam int unsigned GroupIdxWidth = (NumGroups > 1) ? $clog2(NumGroups) : 1,
    localparam int unsigned IdxWidth = (DEPTH > 1) ? $clog2(DEPTH) : 1,
    localparam int unsigned StepWidth = $clog2(DEPTH + 2)
) (
    input logic                i_clk,
    input logic                i_rst_n,
    // MODE 0 & MODE 2 state-machine inputs
    input logic                i_flush_all,
    input logic                i_flush_en,
    input logic [   DEPTH-1:0] i_flush_mask,
    input logic [   DEPTH-1:0] i_issue1_clr,
    input logic [   DEPTH-1:0] i_issue2_clr,
    input logic                i_alloc1_en,
    input logic                i_alloc2_en,
    input logic [IdxWidth-1:0] i_alloc1_idx,
    input logic [IdxWidth-1:0] i_alloc2_idx,
    input logic                i_alloc1_is_branch,
    input logic                i_alloc2_is_branch,
    input logic [   DEPTH-1:0] i_ready_mask
);
  if (MODE == 0) begin : gen_age_order_prove
    initial assume (!i_rst_n);
    reg f_past_valid = 1'b0;
    always @(posedge i_clk) f_past_valid <= 1'b1;

    logic [DEPTH-1:0] rs_valid;
    logic [AgeTriBits-1:0] age_tri;

    wire [DEPTH-1:0] age_d1_oh =
        (i_alloc1_en && !i_flush_all && !i_flush_en) ? (DEPTH'(1) << i_alloc1_idx) : '0;
    wire [DEPTH-1:0] age_d2_oh =
        (i_alloc2_en && !i_flush_all && !i_flush_en) ? (DEPTH'(1) << i_alloc2_idx) : '0;

    always_comb begin
      if (i_alloc1_en && !i_flush_all && !i_flush_en) begin
        assume (int'(i_alloc1_idx) < int'(DEPTH));
        assume (!rs_valid[i_alloc1_idx]);
      end
      if (i_alloc2_en && !i_flush_all && !i_flush_en) begin
        assume (int'(i_alloc2_idx) < int'(DEPTH));
        assume (!rs_valid[i_alloc2_idx]);
      end
      if (i_alloc1_en && i_alloc2_en && !i_flush_all && !i_flush_en) begin
        assume (i_alloc1_idx != i_alloc2_idx);
      end
    end

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        rs_valid <= '0;
        age_tri  <= '0;
      end else begin
        if (i_flush_all) begin
          rs_valid <= '0;
        end else if (i_flush_en) begin
          rs_valid <= rs_valid & ~i_flush_mask;
        end else begin
          rs_valid <= (rs_valid & ~i_issue1_clr & ~i_issue2_clr) | age_d1_oh | age_d2_oh;
        end

        for (int i = 1; i < int'(DEPTH); i++) begin
          for (int j = 0; j < i; j++) begin
            if (age_d2_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d2_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
            else if (age_d1_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d1_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
          end
        end
      end
    end

    // Universally quantified over all distinct ordered triples f_a < f_b < f_c.
    (* anyconst *)logic [IdxWidth-1:0] f_a;
    (* anyconst *)logic [IdxWidth-1:0] f_b;
    (* anyconst *)logic [IdxWidth-1:0] f_c;

    logic f_older_ba, f_older_cb, f_older_ca;
    always_comb begin
      assume (int'(f_a) < int'(f_b) && int'(f_b) < int'(f_c) && int'(f_c) < int'(DEPTH));
      f_older_ba = 1'b0;
      f_older_cb = 1'b0;
      f_older_ca = 1'b0;
      for (int i = 1; i < int'(DEPTH); i++) begin
        for (int j = 0; j < i; j++) begin
          if (int'(f_b) == i && int'(f_a) == j) f_older_ba = age_tri[(i*(i-1))/2+j];
          if (int'(f_c) == i && int'(f_b) == j) f_older_cb = age_tri[(i*(i-1))/2+j];
          if (int'(f_c) == i && int'(f_a) == j) f_older_ca = age_tri[(i*(i-1))/2+j];
        end
      end
      if (f_past_valid && i_rst_n) begin
        p_age_tri_transitive :
        assert (!(rs_valid[f_a] && rs_valid[f_b] && rs_valid[f_c]) ||
                !((f_older_ba && f_older_cb && !f_older_ca) ||
                  (!f_older_ba && !f_older_cb && f_older_ca)));
      end
    end
  end else if (MODE == 1 || MODE == 3) begin : gen_selector_equiv_prove
    // Universally quantified arbitrary inputs held constant across the
    // well-founded prefix induction f_k = 0 .. DEPTH+1.
    (* anyconst *)logic [        DEPTH-1:0] f_ready_p0;
    (* anyconst *)logic [        DEPTH-1:0] f_ready_p1;
    (* anyconst *)logic [        DEPTH-1:0] f_branch_class;
    (* anyconst *)logic [   AgeTriBits-1:0] f_age_tri;

    logic [        DEPTH-1:0] dut_p0_oh;
    logic                     dut_p0_valid;
    logic [  NumGroups*2-1:0] dut_p0_group_pick;
    logic [GroupIdxWidth-1:0] dut_p0_group_idx;
    logic                     dut_p1_valid;
    logic [     IdxWidth-1:0] dut_p1_idx;
    logic [        DEPTH-1:0] dut_p1_oh;

    wire  [        DEPTH-1:0] r_br_pre = f_ready_p0 & f_branch_class;
    wire  [        DEPTH-1:0] r_alu0_pre = f_ready_p0 & ~f_branch_class;

    rs_age_branch_selector #(
        .DEPTH(DEPTH),
        .B2B_PORT1(B2B_PORT1),
        .USE_POP1(1'b1),
        .FAST_VALID(1'b1),
        .PRE_SPLIT(PRE_SPLIT)
    ) u_dut (
        .i_ready_p0(f_ready_p0),
        .i_ready_p1(f_ready_p1),
        .i_r_br_pre(PRE_SPLIT ? r_br_pre : '0),
        .i_r_alu0_pre(r_alu0_pre),
        .i_branch_class(f_branch_class),
        .i_age_tri(f_age_tri),
        .o_p0_oh(dut_p0_oh),
        .o_p0_valid(dut_p0_valid),
        .o_p0_group_pick(dut_p0_group_pick),
        .o_p0_group_idx(dut_p0_group_idx),
        .o_p1_valid(dut_p1_valid),
        .o_p1_idx(dut_p1_idx),
        .o_p1_oh(dut_p1_oh)
    );

    // Textbook anti-symmetric older matrix: ref_older[i][j] = "j is older than i".
    logic [DEPTH-1:0] ref_older[DEPTH];
    for (genvar gi = 0; gi < int'(DEPTH); gi++) begin : gen_ref_older_row
      for (genvar gj = 0; gj < int'(DEPTH); gj++) begin : gen_ref_older_col
        if (gi == gj) assign ref_older[gi][gj] = 1'b0;
        else if (gi > gj) assign ref_older[gi][gj] = f_age_tri[(gi*(gi-1))/2+gj];
        else assign ref_older[gi][gj] = ~f_age_tri[(gj*(gj-1))/2+gi];
      end
    end

    // Exhaustive transitivity assumption over all unordered triples
    // 0 <= i < j < k < DEPTH on f_ready_p0 (560 triples at DEPTH=16),
    // vectorized per pair (i, j) with k > j (discharged by MODE 0).
    logic [AgeTriBits-1:0] f_pair_trans_ok;
    for (genvar gj = 1; gj < int'(DEPTH); gj++) begin : gen_trans_j
      localparam logic [DEPTH-1:0] HiMaskK =
          (gj + 1 < int'(DEPTH)) ? ~((DEPTH'(1) << (gj + 1)) - DEPTH'(1)) : '0;
      for (genvar gi = 0; gi < gj; gi++) begin : gen_trans_i
        wire [DEPTH-1:0] hi_k = f_ready_p0 & HiMaskK;
        wire ij_older = f_age_tri[(gj*(gj-1))/2+gi];
        wire cyc_fwd = ij_older && |(hi_k & ref_older[gi] & ~ref_older[gj]);
        wire cyc_rev = !ij_older && |(hi_k & ref_older[gj] & ~ref_older[gi]);
        assign f_pair_trans_ok[(gj*(gj-1))/2+gi] =
            !(f_ready_p0[gi] && f_ready_p0[gj]) || !(cyc_fwd || cyc_rev);
      end
    end
    wire f_age_tri_transitive = &f_pair_trans_ok;

    always_comb begin
      a_age_tri_transitive : assume (f_age_tri_transitive);
      if (!B2B_PORT1) begin
        a_ready_p1_subset : assume ((f_ready_p1 & ~f_ready_p0) == '0);
      end
    end

    // Well-founded prefix counter f_k = 0 .. DEPTH+1.
    // Cycles 0..DEPTH prove existence of a minimal element on prefix {0..f_k-1}
    // by 1-step induction; cycle DEPTH+1 consumes the full-width existence
    // invariant from t=0 to discharge all full-width selector properties.
    reg [StepWidth-1:0] f_k = '0;
    always @(posedge i_clk) begin
      if (f_k <= StepWidth'(DEPTH)) f_k <= f_k + StepWidth'(1);
    end

    wire [DEPTH-1:0] pfx_mask =
        (f_k >= StepWidth'(DEPTH)) ? {DEPTH{1'b1}} : ((DEPTH'(1) << f_k) - DEPTH'(1));

    wire [DEPTH-1:0] ref_r_br = f_ready_p0 & f_branch_class;
    wire [DEPTH-1:0] ref_r_alu0 = f_ready_p0 & ~f_branch_class;
    wire [DEPTH-1:0] ref_r_alu1 = (B2B_PORT1 ? f_ready_p0 : f_ready_p1) & ~f_branch_class;

    logic [DEPTH-1:0] ref_oh_br, ref_oh_alu0, ref_p0_oh, ref_r_p1_cand, ref_p1_oh;
    logic [  NumGroups*2-1:0] ref_p0_group_pick;
    logic [GroupIdxWidth-1:0] ref_p0_group_idx;

    if (MODE == 1) begin : gen_mode1_p0_and_equiv
      wire  [DEPTH-1:0] ref_r_p0_set = (|ref_r_br) ? ref_r_br : ref_r_alu0;
      wire  [DEPTH-1:0] pfx_p0 = ref_r_p0_set & pfx_mask;
      logic [DEPTH-1:0] pfx_oh_p0;

      always_comb begin
        for (int i = 0; i < int'(DEPTH); i++) begin
          pfx_oh_p0[i]   = pfx_p0[i] && !(|(pfx_p0 & ref_older[i]));
          ref_oh_br[i]   = ref_r_br[i] && !(|(ref_r_br & ref_older[i]));
          ref_oh_alu0[i] = ref_r_alu0[i] && !(|(ref_r_alu0 & ref_older[i]));
        end
        ref_p0_oh = (|ref_r_br) ? ref_oh_br : ref_oh_alu0;
        ref_r_p1_cand = ref_r_alu1 & ~ref_p0_oh;
        for (int i = 0; i < int'(DEPTH); i++) begin
          ref_p1_oh[i] = ref_r_p1_cand[i] && !(|(ref_r_p1_cand & ref_older[i]));
        end
        ref_p0_group_pick = '0;
        ref_p0_group_idx  = '0;
        for (int g = 0; g < int'(NumGroups); g++) begin
          for (int j = 0; j < 4; j++) begin
            if ((4 * g + j < int'(DEPTH)) && ref_p0_oh[4*g+j]) begin
              ref_p0_group_pick[2*g+:2] = 2'(j);
              ref_p0_group_idx = GroupIdxWidth'(g);
            end
          end
        end

        p_pfx_bound : assert (f_k <= StepWidth'(DEPTH + 1));
        p_pfx_p0_exists : assert ((|pfx_p0) == (|pfx_oh_p0));
        if (f_k == StepWidth'(DEPTH + 1)) begin
          p_p0_onehot0 : assert ($onehot0(dut_p0_oh));
          p_p1_onehot0 : assert ($onehot0(dut_p1_oh));
          p_ports_disjoint : assert ((dut_p0_oh & dut_p1_oh) == '0);
          p_p1_no_branch : assert ((dut_p1_oh & f_branch_class) == '0);
          p_p0_valid_exact : assert (dut_p0_valid == (|dut_p0_oh) && dut_p0_valid == (|f_ready_p0));
          p_p1_valid_eq_cand : assert (dut_p1_valid == (|ref_r_p1_cand));
          p_p0_oh_equiv : assert (dut_p0_oh == ref_p0_oh);
          p_p1_oh_equiv : assert (dut_p1_oh == ref_p1_oh);
          p_p0_group_equiv :
          assert (dut_p0_group_pick == ref_p0_group_pick && dut_p0_group_idx == ref_p0_group_idx);
        end
      end
    end else begin : gen_mode3_p1_valid_and_idx
      logic [DEPTH-1:0] pfx_r_p1_cand, pfx_p1_oh;
      always_comb begin
        for (int i = 0; i < int'(DEPTH); i++) begin
          ref_oh_br[i]   = ref_r_br[i] && !(|(ref_r_br & ref_older[i]));
          ref_oh_alu0[i] = ref_r_alu0[i] && !(|(ref_r_alu0 & ref_older[i]));
        end
        ref_p0_oh = (|ref_r_br) ? ref_oh_br : ref_oh_alu0;
        ref_r_p1_cand = ref_r_alu1 & ~ref_p0_oh;
        pfx_r_p1_cand = ref_r_p1_cand & pfx_mask;
        for (int i = 0; i < int'(DEPTH); i++) begin
          pfx_p1_oh[i] = pfx_r_p1_cand[i] && !(|(pfx_r_p1_cand & ref_older[i]));
          ref_p1_oh[i] = ref_r_p1_cand[i] && !(|(ref_r_p1_cand & ref_older[i]));
        end
        ref_p0_group_pick = '0;
        ref_p0_group_idx  = '0;

        p_pfx_bound : assert (f_k <= StepWidth'(DEPTH + 1));
        p_pfx_p1_exists : assert ((|pfx_r_p1_cand) == (|pfx_p1_oh));
        if (f_k == StepWidth'(DEPTH + 1)) begin
          p_p1_cand_exact : assert ((|ref_r_p1_cand) == (|dut_p1_oh));
          p_p1_idx_on_oh :
          assert (dut_p1_oh == ((|dut_p1_oh) ? (DEPTH'(1) << dut_p1_idx) : '0) &&
                  ((|dut_p1_oh) || dut_p1_idx == '0));
        end
      end
    end
  end else begin : gen_cover
    initial assume (!i_rst_n);
    reg f_past_valid = 1'b0;
    always @(posedge i_clk) begin
      f_past_valid <= 1'b1;
      if (f_past_valid) assume (i_rst_n);
    end

    logic [DEPTH-1:0] rs_valid;
    logic [DEPTH-1:0] rs_branch;
    logic [AgeTriBits-1:0] age_tri;

    wire [DEPTH-1:0] age_d1_oh =
        (i_alloc1_en && !i_flush_all && !i_flush_en) ? (DEPTH'(1) << i_alloc1_idx) : '0;
    wire [DEPTH-1:0] age_d2_oh =
        (i_alloc2_en && !i_flush_all && !i_flush_en) ? (DEPTH'(1) << i_alloc2_idx) : '0;

    always_comb begin
      if (i_alloc1_en && !i_flush_all && !i_flush_en) begin
        assume (!rs_valid[i_alloc1_idx]);
      end
      if (i_alloc2_en && !i_flush_all && !i_flush_en) begin
        assume (!rs_valid[i_alloc2_idx]);
      end
      if (i_alloc1_en && i_alloc2_en && !i_flush_all && !i_flush_en) begin
        assume (i_alloc1_idx != i_alloc2_idx);
      end
    end

    logic [DEPTH-1:0] dut_p0_oh;
    logic dut_p0_valid;
    logic [NumGroups*2-1:0] dut_p0_group_pick;
    logic [GroupIdxWidth-1:0] dut_p0_group_idx;
    logic dut_p1_valid;
    logic [IdxWidth-1:0] dut_p1_idx;
    logic [DEPTH-1:0] dut_p1_oh;

    wire [DEPTH-1:0] live_ready = rs_valid & i_ready_mask;

    rs_age_branch_selector #(
        .DEPTH(DEPTH),
        .B2B_PORT1(B2B_PORT1),
        .USE_POP1(1'b1),
        .FAST_VALID(1'b1),
        .PRE_SPLIT(1'b0)
    ) u_dut (
        .i_ready_p0(live_ready),
        .i_ready_p1(live_ready),
        .i_r_br_pre('0),
        .i_r_alu0_pre(live_ready & ~rs_branch),
        .i_branch_class(rs_branch),
        .i_age_tri(age_tri),
        .o_p0_oh(dut_p0_oh),
        .o_p0_valid(dut_p0_valid),
        .o_p0_group_pick(dut_p0_group_pick),
        .o_p0_group_idx(dut_p0_group_idx),
        .o_p1_valid(dut_p1_valid),
        .o_p1_idx(dut_p1_idx),
        .o_p1_oh(dut_p1_oh)
    );

    // Witness trackers for 2-wide alloc order and partial-flush order preservation.
    logic f_two_wide_q;
    logic [IdxWidth-1:0] f_tw_s1_q, f_tw_s2_q;
    logic f_pflush_q;
    logic [IdxWidth-1:0] f_pf_old_q, f_pf_young_q;

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        rs_valid     <= '0;
        rs_branch    <= '0;
        age_tri      <= '0;
        f_two_wide_q <= 1'b0;
        f_tw_s1_q    <= '0;
        f_tw_s2_q    <= '0;
        f_pflush_q   <= 1'b0;
        f_pf_old_q   <= '0;
        f_pf_young_q <= '0;
      end else begin
        if (i_flush_all) begin
          rs_valid <= '0;
        end else if (i_flush_en) begin
          rs_valid <= rs_valid & ~i_flush_mask;
        end else begin
          rs_valid <= (rs_valid & ~dut_p0_oh & ~dut_p1_oh) | age_d1_oh | age_d2_oh;
        end

        if (!i_flush_all && !i_flush_en) begin
          if (i_alloc1_en) rs_branch[i_alloc1_idx] <= i_alloc1_is_branch;
          if (i_alloc2_en) rs_branch[i_alloc2_idx] <= i_alloc2_is_branch;
        end

        for (int i = 1; i < int'(DEPTH); i++) begin
          for (int j = 0; j < i; j++) begin
            if (age_d2_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d2_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
            else if (age_d1_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d1_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
          end
        end

        if (i_alloc1_en && i_alloc2_en && !i_flush_all && !i_flush_en &&
            !i_alloc1_is_branch && !i_alloc2_is_branch && (rs_valid == '0) &&
            (i_alloc1_idx > i_alloc2_idx)) begin
          f_two_wide_q <= 1'b1;
          f_tw_s1_q    <= i_alloc1_idx;
          f_tw_s2_q    <= i_alloc2_idx;
        end else begin
          f_two_wide_q <= 1'b0;
        end

        if (i_flush_en && !i_flush_all && rs_valid[12] && rs_valid[3] &&
            !rs_branch[12] && !rs_branch[3] &&
            !i_flush_mask[12] && !i_flush_mask[3] && |(rs_valid & i_flush_mask) &&
            !age_tri[(12*11)/2+3]) begin
          // Entry 12 is strictly older than entry 3 (age_tri[12,3]==0 => older[3][12]==1)
          // and both survive a partial flush that kills at least one other entry.
          f_pflush_q   <= 1'b1;
          f_pf_old_q   <= IdxWidth'(12);
          f_pf_young_q <= IdxWidth'(3);
        end else begin
          f_pflush_q <= 1'b0;
        end
      end
    end

    always @(posedge i_clk) begin
      if (f_past_valid && i_rst_n) begin
        // Branch at entry 15 issues on P0 while non-branch at entry 0 issues on P1.
        c_entry0_on_p1_behind_branch :
        cover (dut_p0_valid && dut_p1_valid && dut_p0_oh[15] && rs_branch[15] &&
               dut_p1_oh[0] && !rs_branch[0]);
        // Older non-branch entry 12 beats younger ready non-branch entry 3 on P0.
        c_oldest_beats_lowest_index :
        cover (dut_p0_valid && dut_p0_oh[12] && !rs_branch[12] &&
               live_ready[3] && !rs_branch[3] && dut_p1_oh[3]);
        // Simultaneous 2-wide alloc (slot 1 at higher index than slot 2) issues slot 1 on P0
        // and slot 2 on P1.
        c_two_wide_alloc_order :
        cover (f_two_wide_q && !i_flush_all && !i_flush_en && dut_p0_valid && dut_p1_valid &&
               dut_p0_oh[f_tw_s1_q] && dut_p1_oh[f_tw_s2_q]);
        // Partial flush kills younger entries without clearing age_tri; surviving older entry 12
        // still issues on P0 ahead of surviving younger entry 3 on P1.
        c_partial_flush_order_kept :
        cover (f_pflush_q && !i_flush_all && !i_flush_en && dut_p0_valid && dut_p1_valid &&
               dut_p0_oh[f_pf_old_q] && dut_p1_oh[f_pf_young_q]);
      end
    end
  end
endmodule
