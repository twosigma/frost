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

// verilog_syntax: parse-as-module-body

// Hit-path request read slots, shared by the link and home compositions. A
// load offered to the hit path but not taken stays requested while a non-read
// lookup waits, so p_route_path_request needs the facts below: no other route
// answers or frees the requested slot first. Each composition proves them in a
// path_prove stage from its joint stage's premises (the link's controller
// stage, the home's prove stage), and the joint stage then assumes them.
// Without them the link's four-step and the home's three-step inductions
// failed from unreachable states in which another route answers or frees the
// requested slot; a deeper induction was not tried. None has an active term,
// since a fatal stop can freeze the controller while the slot flags and the
// hit path's later stages keep running.
localparam int L1dReadLoad = 0, L1dReadAMO = 2;
logic [7:0] route_path_stages;
assign route_path_stages = (hart.s2_valid_q ? 8'd1 << hart.s2_slot_q : 8'd0) |
    (hart.s3_valid_q ? 8'd1 << hart.s3_slot_q : 8'd0) |
    (hart.s4_valid_q ? 8'd1 << hart.s4_slot_q : 8'd0);
logic path_shadow;
assign path_shadow = hart.first_lookup ? hart.shadow_now : hart.shadow_q;
// A requested slot without an owner is neither answered nor waiting.
always_ff @(posedge i_clk)
  if (!rst && hart.path_req_q && !hart.rd_owned[hart.path_id_q])
    p_path_unanswered :
    assert (!hart.rd_ready_q[hart.path_id_q] && !hart.rd_wait_q[hart.path_id_q]);
// The requested slot is in no hit-path stage, and staged slots have no owner
// and wait on no endpoint.
always_ff @(posedge i_clk)
  if (!rst && hart.path_req_q)
    p_path_unstaged : assert (!route_path_stages[hart.path_id_q]);
always_ff @(posedge i_clk)
  if (!rst)
    p_path_stage_free : assert ((route_path_stages & (hart.rd_owned_q | hart.rd_wait_q)) == 0);
// The requested slot is not the read under lookup, local check or
// acquisition. Only a shadow lookup whose read the hit path has answered can
// see its slot taken by a new read before the lookup ends.
always_ff @(posedge i_clk)
  if (!rst && hart.path_req_q && hart.operation_q == L1dReadOp &&
      (((hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait) &&
        !(path_shadow && hart.path_hit_q)) ||
       hart.phase_q == L1dAcquire || hart.phase_q == L1dLocalCheck))
    p_path_selected : assert (hart.selected_read_q != hart.path_id_q);
// A read under a non-shadow lookup, local check, acquisition or local atomic
// read is in no hit-path stage.
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dReadOp &&
      (((hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait) &&
        !hart.first_lookup && !hart.shadow_q) ||
       hart.phase_q == L1dAcquire || hart.phase_q == L1dLocalCheck))
    p_path_lookup_unstaged : assert (!route_path_stages[hart.selected_read_q]);
always_ff @(posedge i_clk)
  if (!rst && hart.phase_q == L1dLocalReadReady)
    p_path_local_unstaged : assert (!route_path_stages[hart.atomic_read_q]);
// As hart.p_owned_read_live, without its active term: the read under lookup,
// local check or acquisition stays valid and unanswered, unless the hit path
// holds or has answered a shadow lookup's read.
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dReadOp &&
      (hart.phase_q == L1dLocalCheck || hart.phase_q == L1dAcquire ||
       ((hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait) &&
        (!path_shadow || (hart.shadow_q && !hart.path_hit_q)))))
    p_slot_selected_live :
    assert (hart.rd_valid_q[hart.selected_read_q] && !hart.rd_ready_q[hart.selected_read_q]);
// A load endpoint that owns a read holds a valid, unanswered load slot from
// its request until its grant, and a failed owned read clears a valid,
// unanswered slot.
for (genvar ep = 1; ep < 8; ep++) begin : gen_slot_owner
  always_ff @(posedge i_clk)
    if (!rst && hart.f_owner[ep] && |hart.f_ep_phase[ep][3:1])
      p_slot_owner_live :
      assert (hart.rd_valid_q[hart.ld_read_q[ep]] && !hart.rd_ready_q[hart.ld_read_q[ep]] &&
          hart.rd_kind_q[hart.ld_read_q[ep]] == L1dReadLoad);
end
always_ff @(posedge i_clk)
  if (!rst && hart.fail_clear_q && hart.fail_owner_q)
    p_slot_failure_live :
    assert (hart.rd_valid_q[hart.fail_clear_slot_q] && !hart.rd_ready_q[hart.fail_clear_slot_q]);
// A bypassed grant answers the endpoint that the grant selector picked.
always_ff @(posedge i_clk)
  if (!rst && hart.grant_bypass)
    p_slot_bypass_pick : assert (hart.bypass_ep_win == hart.pick_onehot);
// Local atomics serve AMO reads, and other endpoints acquire only for loads.
always_ff @(posedge i_clk)
  if (!rst && hart.phase_q == L1dLocalReadReady)
    p_slot_local_kind : assert (hart.rd_kind_q[hart.atomic_read_q] == L1dReadAMO);
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dReadOp && hart.phase_q == L1dLocalCheck)
    p_slot_check_kind : assert (hart.rd_kind_q[hart.selected_read_q] == L1dReadAMO);
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dReadOp && hart.phase_q == L1dAcquire && hart.acq_ep_q != 0)
    p_slot_acquire_kind : assert (hart.rd_kind_q[hart.selected_read_q] == L1dReadLoad);
