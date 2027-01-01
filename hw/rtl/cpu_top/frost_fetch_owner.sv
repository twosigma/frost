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

/*
 * frost_fetch_owner: registered owner of the hart's fetch response.
 *
 * The hart presents a response only from the providers registered as its
 * owner (provider_q). The owner normally follows the live selection one
 * cycle late, and instruction validity needs the live owner. F0 launch and
 * collapsed acceptance keep exactly that form (o_instruction_valid). An F1
 * window launched under a single owner keeps its registered owner until it
 * retires. Its reply retires on that provider's readiness (o_f1_bypass), even
 * when a later translation selects another tier or split state. The split
 * reload pulse is deferred while that window is owed, so it cannot discard
 * the owed reply.
 *
 * A split owner keeps the live check: its word-1 provider can hand off to a
 * live page, and a mixed pair must never be delivered. A window launched under
 * a split owner is never held, even after the owner becomes single
 * (split_owed_q). Both providers can replace that window's request when the PC
 * moves on, and a held single owner that does not lead the replacement would
 * never reply. The owner follows the live selection instead, and the next
 * reply retires or resteers F1.
 */
module frost_fetch_owner (
    input  logic       i_clk,
    input  logic       i_rst,
    input  logic [1:0] i_provider_sel,       // live per-word owner (1 = cached)
    input  logic       i_split_hint,         // IMMU early split indication
    input  logic [1:0] i_fetch_valid,        // per-provider o_instr_valid
    input  logic       i_fatal,
    input  logic       i_f1_owner_wait,      // IF owes an F1 window, no redirect
    output logic [1:0] o_provider_q,
    output logic [1:0] o_provider_ctl_q,
    output logic [1:0] o_provider_btb_q,
    output logic       o_split_retarget_q,
    output logic       o_instruction_valid,  // live-owner form
    output logic       o_f1_bypass           // single-owner F1 retirement only
);
  (* max_fanout = 48 *) logic [1:0] provider_q;
  // Independent select copies keep drain and BTB validation input muxes local.
  (* dont_touch = "true" *) logic [1:0] provider_ctl_q;
  (* dont_touch = "true" *) logic [1:0] provider_btb_q;
  logic split_retarget_q;
  // The owed F1 window has waited under a split owner.
  logic split_owed_q;
  logic response_live, owner_live_ok, owner_hold;

  assign response_live = i_fetch_valid[provider_q[0]] && i_fetch_valid[provider_q[1]] &&
      !split_retarget_q && !i_fatal;
  assign owner_live_ok = (provider_q[0] == i_provider_sel[0]) && ((^provider_q) == i_split_hint);

  // Provider readiness includes the current invalidation. Determine which
  // deliveries the owner allows in parallel with the two provider checks.
  // A split needs both responses and is never eligible for the F1 bypass.
  logic [2:0] live_ok;
  logic [1:0] owed_ok;
  assign live_ok[0] = !split_retarget_q && !i_fatal && owner_live_ok && (provider_q == 2'b00);
  assign live_ok[1] = !split_retarget_q && !i_fatal && owner_live_ok && (provider_q == 2'b11);
  assign live_ok[2] = !split_retarget_q && !i_fatal && owner_live_ok && (^provider_q);
  assign owed_ok[0] = !split_retarget_q && !i_fatal && !owner_live_ok && (provider_q == 2'b00);
  assign owed_ok[1] = !split_retarget_q && !i_fatal && !owner_live_ok && (provider_q == 2'b11);
  assign o_instruction_valid = |(live_ok[1:0] & i_fetch_valid) || (live_ok[2] && &i_fetch_valid);
  assign o_f1_bypass = |(owed_ok & i_fetch_valid);
  // The same window, launched under a single owner, remains owed after this edge.
  assign owner_hold = i_f1_owner_wait && !(^provider_q) && !split_owed_q && !response_live;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      split_retarget_q <= 1'b0;
      split_owed_q <= 1'b0;
      provider_q <= '0;
      provider_ctl_q <= '0;
      provider_btb_q <= '0;
    end else begin
      split_owed_q <= i_f1_owner_wait && ((^provider_q) || (split_owed_q && !response_live));
      split_retarget_q <= !owner_hold && (provider_q != i_provider_sel) &&
          ((^provider_q) || (^i_provider_sel));
      if (!owner_hold) begin
        provider_q <= i_provider_sel;
        provider_ctl_q <= i_provider_sel;
        provider_btb_q <= i_provider_sel;
      end
    end
  end

  assign o_provider_q = provider_q;
  assign o_provider_ctl_q = provider_ctl_q;
  assign o_provider_btb_q = provider_btb_q;
  assign o_split_retarget_q = split_retarget_q;
endmodule : frost_fetch_owner
