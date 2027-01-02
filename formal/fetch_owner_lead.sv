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

// Prove that every non-faulting F1 or collapsed IF accept takes word 0 from a
// provider that leads its held request (owns_line0). Together with
// fetch_sideband_delivery, this closes the single-owner split-request case for
// both direct-port and strict-uncached-slot hart configurations.
//
// Bound into if_stage of the production frost_hart with real IMMU, both fetch
// providers, fetch owner, and IF stage. Lookup results, direct-row storage,
// queue stop, predictors, PD, and back-end outputs are free subject to six
// core-level facts checked against the RTL and asserted in simulation.
module fetch_owner_lead (
    input logic i_clk,
    input logic i_rst
);
  // Index 0 is the uncached provider, 1 the cached provider.
  wire [1:0] ask_load = {frost_hart.cached_fetch.ask_load, frost_hart.uncached_fetch.ask_load};
  wire [1:0] ask_valid = {
    frost_hart.cached_fetch.ask_pa_valid_q, frost_hart.uncached_fetch.ask_pa_valid_q
  };
  wire [1:0] ask_split = {
    frost_hart.cached_fetch.ask_split_q, frost_hart.uncached_fetch.ask_split_q
  };
  wire [1:0] ask_lead = {frost_hart.cached_fetch.owns_line0, frost_hart.uncached_fetch.owns_line0};
  wire [1:0] ask_fault0 = {
    frost_hart.cached_fetch.ask_fault0_q, frost_hart.uncached_fetch.ask_fault0_q
  };
  wire [1:0] win_ready = {
    frost_hart.cached_fetch.window_ready_q, frost_hart.uncached_fetch.window_ready_q
  };
  wire [1:0] drop = {frost_hart.cached_fetch.invalidate, frost_hart.uncached_fetch.invalidate};
  wire [1:0] acc_prev = {
    frost_hart.cached_fetch.accepted_prev_q, frost_hart.uncached_fetch.accepted_prev_q
  };
  wire [1:0] pc_moved = {
    frost_hart.cached_fetch.pc_prev_q != if_stage.pc,
    frost_hart.uncached_fetch.pc_prev_q != if_stage.pc
  };
  wire [63:0] pc = if_stage.pc;
  wire [63:0] f1_pc = if_stage.f1_req_q.pc;
  wire [63:0] ask1 = frost_hart.cached_fetch.ask_q;
  wire [63:0] ask0 = frost_hart.uncached_fetch.ask_q;
  wire [1:0] owner = frost_hart.provider_q;
  wire [1:0] sel = frost_hart.provider_sel;
  wire reload = frost_hart.split_retarget_q;
  wire retarget = if_stage.o_fetch_cached_retarget;
  wire hold = frost_hart.u_fetch_owner.owner_hold;
  wire owed = if_stage.f1_req_valid_q;
  wire armed = if_stage.collapsed_armed_q;
  wire launch = if_stage.f0_launch;
  wire f1_accept = if_stage.f1_accept;
  wire collapsed = if_stage.f1_collapsed_accept;
  wire redirect = if_stage.any_redirect;
  wire pa_valid = frost_hart.fetch_pa_valid;
  wire hint = frost_hart.fetch_split_hint;
  wire fatal = |frost_hart.fetch_fatal_q;
  wire ctx = if_stage.u_immu.invalidate_ctx || if_stage.u_immu.i_full_flush;
  wire active = if_stage.u_immu.i_active;
  wire priv_u = if_stage.u_immu.i_priv_u;
  wire pc_redirect = if_stage.pc_update_en && (|if_stage.npc_sel[4:1]);
  wire single = !(^owner);
  wire o = owner[0];
  wire any_rst = i_rst || (|frost_hart.rst_leaf) || if_stage.u_immu.i_rst;
  wire all_rst = i_rst && (&frost_hart.rst_leaf) && if_stage.u_immu.i_rst;
  wire fault0 = if_stage.f1_fault0_eff;
  logic started = 1'b0;

  // Auxiliary history:
  //   in_hold     the provider captured its request while owner_hold was set
  //   owed_single the owed F1 window was launched under a single owner
  //   owed_lead   word-0 provider at the launch of the owed F1 window
  //   owed_lost   an invalidate or fatal stop dropped the owed single-owner ask
  logic [1:0] in_hold;
  logic owed_single, owed_lead, owed_lost;
  logic ctx_prev, redirect_prev, pc_redirect_prev, active_prev, priv_prev, live_prev;

  always_ff @(posedge i_clk) begin
    if (all_rst) started <= 1'b1;
    for (int p = 0; p < 2; p++) begin
      if (ask_load[p]) in_hold[p] <= hold;
    end
    if (launch) begin
      owed_single <= single;
      owed_lead   <= o;
      owed_lost   <= 1'b0;
    end else if (owed) begin
      if ((owed_single && drop[o]) || fatal) owed_lost <= 1'b1;
    end
    ctx_prev <= ctx;
    redirect_prev <= redirect;
    pc_redirect_prev <= pc_redirect;
    active_prev <= active;
    priv_prev <= priv_u;
    live_prev <= started && !any_rst;
    if (any_rst) begin
      in_hold <= '0;
      owed_single <= 1'b0;
      owed_lead <= 1'b0;
      owed_lost <= 1'b0;
      ctx_prev <= 1'b0;
      redirect_prev <= 1'b0;
      pc_redirect_prev <= 1'b0;
      live_prev <= 1'b0;
    end
  end

  // Reset coherence and six core-level assumptions.
  always @(posedge i_clk) begin
    if (!started) a_reset_first : assume (all_rst);
    if (started) a_reset_together : assume (any_rst == all_rst);
    // 1. Split hint matches the XOR of the two word tiers (frost_hart p_split_hint_exact).
    a_hint_exact : assume (!pa_valid || hint == (^sel));
    if (live_prev && !any_rst) begin
      // 2. SFENCE.VMA holds invalidate_ctx until commit and redirects next cycle;
      //    satp and ASID writes invalidate in their redirect cycle.
      a_context_ends_with_redirect :
      assume (!(ctx_prev && !ctx) || pc_redirect || pc_redirect_prev);
      // 3. Privilege and translation mode change only on a PC redirect cycle.
      a_mode_moves_with_redirect :
      assume ((priv_prev == priv_u && active_prev == active) || pc_redirect);
      // 4. Every flush drives a PC redirect arm; a stalled PD redirect holds until it does.
      a_redirect_reaches_pc : assume (!(redirect_prev && !pc_redirect_prev) || redirect);
    end
    // 5. Debug fetch invalidation runs with translation off, or on or right
    //    after a PC redirect if a late GO coincides with dret.
    a_debug_fetch_is_bare :
    assume (!frost_hart.debug_fetch_invalidate || !active || pc_redirect || pc_redirect_prev);
    // 6. Tile fatal error stays asserted until reset.
    a_fatal_sticky : assume (!fatal || any_rst || frost_hart.i_fatal_error);
  end

  // A stalled fetch can hold the two PCs indefinitely. Prove agreement
  // at the translation input from the first reset edge onward.
  always_comb begin
    if (started) p_translation_pc : assert (if_stage.u_immu.i_pc == if_stage.pc);
  end

  // Main delivery property and covers.
  always @(posedge i_clk) begin
    if (started && !any_rst) begin
      l_fatal_copies : assert (frost_hart.fetch_fatal_q == {3{frost_hart.fetch_fatal_q[0]}});
      if (f1_accept || collapsed) begin
        p_lead_source : assert (fault0 || ask_lead[o]);
        c_lead_f1 : cover (f1_accept && !fault0);
        c_lead_collapsed : cover (collapsed && !fault0);
        c_lead_split_launch : cover (f1_accept && !owed_single && !fault0);
      end
    end
  end

  // Per-provider request-ownership invariants.
  for (genvar p = 0; p < 2; p++) begin : gen_provider
    wire [63:0] ask_va = p ? ask1 : ask0;
    wire [63:0] served = p ? frost_hart.cached_fetch.served_addr_q :
                             frost_hart.uncached_fetch.served_addr_q;
    always @(posedge i_clk) begin
      if (started && !any_rst && !fatal) begin
        l_ready_is_ask :
        assert (!win_ready[p] || (ask_valid[p] && served == ask_va &&
                                  (ask_split[p] || ask_lead[p])));
        l_foreign_split_only_in_hold :
        assert (!(ask_valid[p] && ask_split[p] && !ask_lead[p] && single && !reload) || in_hold[p]);
        l_split_owner_shape :
        assert (!(ask_valid[p] && !reload && !single) ||
                (ask_split[p] && ask_lead[p] == (o == (p == 1))));
        if (owed && !owed_single) begin
          l_split_pc_still : assert (acc_prev[p] || !pc_moved[p]);
          l_split_launch_ask :
          assert (!ask_valid[p] || ask_va == pc ||
                  (ask_split[p] && ask_va == f1_pc && ask_lead[p] == (owed_lead == (p == 1))));
        end
        if (in_hold[p] && ask_valid[p] && ask_split[p] && !ask_lead[p] && !reload && !retarget &&
            !redirect && (acc_prev[p] || !pc_moved[p]))
          l_foreign_split_is_live :
          assert (ask_va == pc && sel[0] != (p == 1) && (ctx || ctx_prev || (pa_valid && ^sel)));
      end
    end
  end

  // IF, IMMU, and fetch-owner inductive invariants.
  always @(posedge i_clk) begin
    if (started && !any_rst && !fatal) begin
      l_owed_no_retarget : assert (!(owed || armed) || !retarget);
      l_owed_not_armed : assert (!(owed && armed));
      if (owed && owed_single && !owed_lost) begin
        l_owed_request_kept :
        assert (single && !reload && ask_valid[o] && ask_lead[o] && !ask_split[o] &&
                (o ? ask1 : ask0) == f1_pc);
        l_owed_pc_still : assert (acc_prev[o] || !pc_moved[o]);
        l_owed_fault_ready : assert (!ask_fault0[o] || win_ready[o]);
        if (f1_accept) l_single_launch_leads : assert (ask_lead[o]);
      end
      if (armed) l_armed_pc_still : assert (!(|pc_moved));
      l_pa0_tier :
      assert (if_stage.u_immu.pa0_cached_q == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({if_stage.u_immu.pa0_q[riscv_pkg::PhysAddrBits-1:12], 12'b0})
      ));
      l_saved_tier :
      assert (!if_stage.u_immu.saved_valid_q || (!if_stage.u_immu.saved_q.split &&
          if_stage.u_immu.saved_q.cached == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({if_stage.u_immu.saved_q.ppn0, 12'b0})
      )));
      l_split_has_no_fault :
      assert (!(if_stage.u_immu.resolved_q && if_stage.u_immu.split_tier_q) ||
              !(if_stage.u_immu.f0_q || if_stage.u_immu.f1_q));
      if (owed && !owed_single) begin
        l_split_launch_flag : assert (!single || frost_hart.u_fetch_owner.split_owed_q);
        l_split_launch_no_hold : assert (!hold && !(|in_hold));
      end
      if (owed && owed_single && !owed_lost)
        l_single_no_flag : assert (!frost_hart.u_fetch_owner.split_owed_q);
      if (f1_accept && !owed_lost) p_f1_word0_led : assert (fault0 || ask_lead[o]);
      l_retarget_follows : assert (!pc_redirect_prev || retarget);
      if (owed && !owed_single) l_split_is_active : assert (active || redirect);
      l_split_owner_is_live : assert (single || redirect || !active || sel[0] == o);
      if (owed && owed_lost) begin
        l_lost_is_bare : assert (!active || redirect);
        l_lost_not_split : assert (!ask_valid[o] || !ask_split[o]);
      end
      if (collapsed) p_collapsed_word0_led : assert (fault0 || ask_lead[o]);
    end
  end
endmodule

bind if_stage fetch_owner_lead owner_lead (
    .i_clk,
    .i_rst(i_pipeline_ctrl.reset)
);
