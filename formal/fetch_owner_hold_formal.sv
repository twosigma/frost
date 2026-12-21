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

// Late F1 ownership: an owed single-provider F1 window keeps its registered
// owner and retires on that owner's reply whatever the live translation
// selects; F0 launch keeps the live-owner form; a split owner never
// bypasses. The abstract IF owes at most one window; launch needs the
// live-owner valid and retires the previous window on the same edge.
// Bounded non-deadlock: when the held owner's provider replies within
// FairWait cycles of the window becoming owed, the window retires within
// FairWait cycles, so the held owner can never stall fetch by itself.
module fetch_owner_hold_formal (
    input logic i_clk
);
  localparam logic [2:0] FairWait = 3'd3;
  (* anyseq *) logic rst, redirect, launch_req, pa_valid, split_hint, fatal;
  (* anyseq *) logic [1:0] provider_sel, fetch_valid;
  logic [1:0] provider_q, provider_ctl_q, provider_btb_q;
  logic split_retarget_q, instruction_valid, f1_bypass;
  logic f_past_valid = 1'b0;
  logic f_owe_q;
  logic [1:0] f_owner_q;
  logic [2:0] f_wait_q;

  wire f_retire = f_owe_q && (instruction_valid || f1_bypass);
  wire f_launch = !rst && !redirect && pa_valid && launch_req && instruction_valid;
  wire f1_owner_wait = f_owe_q && !redirect;
  wire f_response_live = fetch_valid[provider_q[0]] && fetch_valid[provider_q[1]] &&
      !split_retarget_q && !fatal;
  wire f_hold = f1_owner_wait && !(^provider_q) && !f_response_live;
  wire f_single_owed = f_owe_q && !(^f_owner_q);

  frost_fetch_owner dut (
      .i_clk,
      .i_rst(rst),
      .i_provider_sel(provider_sel),
      .i_split_hint(split_hint),
      .i_fetch_valid(fetch_valid),
      .i_fatal(fatal),
      .i_f1_owner_wait(f1_owner_wait),
      .o_provider_q(provider_q),
      .o_provider_ctl_q(provider_ctl_q),
      .o_provider_btb_q(provider_btb_q),
      .o_split_retarget_q(split_retarget_q),
      .o_instruction_valid(instruction_valid),
      .o_f1_bypass(f1_bypass)
  );

  always @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (rst || redirect) f_owe_q <= 1'b0;
    else if (f_launch) begin
      f_owe_q   <= 1'b1;
      f_owner_q <= provider_q;
    end else if (f_retire) f_owe_q <= 1'b0;
    // Cycles the current window has been owed without retiring.
    if (rst || redirect || f_launch || !f_owe_q || f_retire) f_wait_q <= '0;
    else if (f_wait_q != 3'd7) f_wait_q <= f_wait_q + 3'd1;
  end

  always_comb begin
    if (!f_past_valid) assume (rst);
    // frost_hart p_split_hint_exact: a visible translation's hint is the XOR
    // of its two word owners.
    if (pa_valid) assume (split_hint == (^provider_sel));
    // Fairness of the abstract provider: the owner of an owed single-provider
    // window replies, and no fatal error is pending, by FairWait.
    if (f_single_owed && f_wait_q >= FairWait) assume (fetch_valid[f_owner_q[0]] && !fatal);
  end

  always @(posedge i_clk) begin
    if (f_past_valid && !$past(rst)) begin
      p_launch_form_exact :
      assert (instruction_valid == ((provider_q[0] == provider_sel[0]) &&
          ((^provider_q) == split_hint) && f_response_live));
      p_bypass_single_owner :
      assert (!f1_bypass || (!(^provider_q) && !instruction_valid && f_response_live));
      if (f_launch) p_launch_owner_is_live : assert (provider_q == provider_sel);
      if (f_single_owed)
        p_owner_held_for_f1 :
        assert ({provider_q, provider_ctl_q, provider_btb_q} == {3{f_owner_q}} &&
                !split_retarget_q);
      if (f_single_owed && fetch_valid[f_owner_q[0]] && !fatal)
        p_single_owner_reply_retires : assert (instruction_valid || f1_bypass);
      if ($past(f_hold)) p_retarget_deferred : assert (!split_retarget_q);
      if ($past(!f_hold))
        p_follow_when_free :
        assert ({provider_q, provider_ctl_q, provider_btb_q} == {3{$past(
            provider_sel
        )}} && split_retarget_q == $past(
            (provider_q != provider_sel) && ((^provider_q) || (^provider_sel))
        ));
      if (f_single_owed) p_held_owner_wait_bounded : assert (f_wait_q <= FairWait);
      c_late_reply_owner_changed : cover (f_retire && f1_bypass && provider_sel[0] != f_owner_q[0]);
      c_late_reply_after_wait :
      cover (f_retire && f1_bypass && $past(f_owe_q && !f_retire && !redirect));
      c_split_owner_live_check :
      cover (f_owe_q && (^f_owner_q) && f_response_live && !instruction_valid);
      c_release_split_reload :
      cover ($past(f_retire && f1_bypass && (^provider_sel)) && split_retarget_q);
      c_held_owner_fair_wait :
      cover (f_single_owed && f_wait_q == FairWait && f_retire && f1_bypass);
    end
  end
endmodule
