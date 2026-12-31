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
// Selection and payload stay fixed throughout a stalled presentation.
module coherence_d_arbiter #(
    parameter int unsigned WIDTH = 344,
    parameter int unsigned PORTS = 2,
    parameter bit HOLD_VALID = 0,
    // Pass the picked offer through directly while no selection is held,
    // advancing fairness immediately if accepted on that cycle and latching
    // it only if stalled.
    parameter bit BYPASS_IDLE = 0,
    // The payload register loads on every cycle without a held selection,
    // so its enable is the selection flop alone rather than the offers'
    // reduction. For consumers that read o_payload only while o_valid (or
    // o_selected) is set: the value then equals the default's.
    parameter bit IDLE_PAYLOAD_LOAD = 0,
    localparam int unsigned PortBits = PORTS > 1 ? $clog2(PORTS) : 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic [PORTS-1:0] i_valid,
    output logic [PORTS-1:0] o_ready,
    input logic [PORTS-1:0][WIDTH-1:0] i_payload,
    output logic o_valid,
    // The held one-hot selection, which o_ready qualifies with i_ready, for a
    // consumer that applies i_ready itself.
    output logic [PORTS-1:0] o_selected,
    input logic i_ready,
`ifdef COHERENCE_HOME_CONTROL
    input logic i_service_stop,
`endif
    output logic [WIDTH-1:0] o_payload
);
  localparam int unsigned GroupBits = BYPASS_IDLE ? 3 : 4;
  localparam int unsigned Groups = (PORTS + GroupBits - 1) / GroupBits;
  logic selected_q, found, after_next;
  logic [PortBits-1:0] next_q, pick;
  // The selected port is a register of the selection, not a state machine.
  (* fsm_encoding = "none" *) logic [PortBits-1:0] selected_port_q;
  // One-hot copy of the held selection, zero while none is held, so each
  // port's ready is one term of the downstream ready.
  logic [PORTS-1:0] selected_ports_q;
  // later_q[port] holds port >= next_q.
  logic [PORTS-1:0] later_q, later, pick_ports;
  logic [Groups-1:0] later_groups, valid_groups;
  (* keep = "true" *) logic [Groups-1:0] offer_groups;
  logic [WIDTH-1:0] payload_q, pick_payload;
  // The pick is the first valid port at or after next_q, else the first
  // valid port. Each port checks the preceding groups and the lower
  // members of its own group. In bypass mode each group has three ports,
  // so its three offers and three priority bits fit in one lookup table.
  assign later = i_valid & later_q;
  for (genvar group_index = 0; group_index < Groups; group_index++) begin : gen_group
    localparam int unsigned Base  = group_index * GroupBits;
    localparam int unsigned Width = PORTS - Base < GroupBits ? PORTS - Base : GroupBits;
    assign later_groups[group_index] = |later[Base+:Width];
    assign valid_groups[group_index] = |i_valid[Base+:Width];
    assign offer_groups[group_index] = HOLD_VALID ? 1'b0 :
        |(i_valid[Base+:Width] & selected_ports_q[Base+:Width]);
  end
  for (genvar port_idx = 0; port_idx < PORTS; port_idx++) begin : gen_first
    localparam int unsigned Group  = port_idx / GroupBits;
    localparam int unsigned Offset = port_idx % GroupBits;
    logic later_below, valid_below;
    always_comb begin
      later_below = 1'b0;
      valid_below = 1'b0;
      for (int group_index = 0; group_index < int'(Group); group_index++) begin
        later_below |= later_groups[group_index];
        valid_below |= valid_groups[group_index];
      end
      for (int lower = 0; lower < int'(Offset); lower++) begin
        later_below |= later[Group*GroupBits+lower];
        valid_below |= i_valid[Group*GroupBits+lower];
      end
    end
    if (BYPASS_IDLE) begin : gen_bypass
      // A winner at or after next_q implies after_next. Only the wrap
      // case needs that reduction. Decide both cases with the local offer.
      assign pick_ports[port_idx] = i_valid[port_idx] &&
          ((later_q[port_idx] && !later_below) || (!after_next && !valid_below));
    end else begin : gen_held
      assign pick_ports[port_idx] = after_next ? later[port_idx] && !later_below :
          i_valid[port_idx] && !valid_below;
    end
  end
  assign after_next = |later_groups;
  assign found = |valid_groups;
  always_comb begin
    pick = '0;
    pick_payload = '0;
    for (int port_idx = 0; port_idx < PORTS; port_idx++) begin
      if (pick_ports[port_idx]) pick |= PortBits'(port_idx);
      pick_payload |= {WIDTH{pick_ports[port_idx]}} & i_payload[port_idx];
    end
  end
  wire bypass_active = BYPASS_IDLE && !selected_q;
  assign o_ready = {PORTS{i_ready}} & (bypass_active ? pick_ports : selected_ports_q);
  assign o_selected = bypass_active ? pick_ports : selected_ports_q;
  // Live offers pass through the held mask in groups before the final reduction.
  assign o_valid = bypass_active ? found : (HOLD_VALID ? selected_q : |offer_groups);
  assign o_payload = bypass_active ? pick_payload : payload_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      selected_q <= 1'b0;
      selected_port_q <= '0;
      selected_ports_q <= '0;
      next_q <= '0;
      later_q <= '1;
    end else if (!selected_q) begin
      if (found) begin
        if (BYPASS_IDLE && i_ready) begin
          next_q <= pick == PortBits'(PORTS - 1) ? '0 : pick + 1'b1;
          for (int port_idx = 0; port_idx < PORTS; port_idx++)
          later_q[port_idx] <= pick == PortBits'(PORTS - 1) || port_idx > int'(pick);
        end else begin
          selected_q <= 1'b1;
          selected_port_q <= pick;
          selected_ports_q <= pick_ports;
        end
      end
    end else if (o_valid && i_ready) begin
      selected_q <= 1'b0;
      selected_ports_q <= '0;
      next_q <= selected_port_q == PortBits'(PORTS - 1) ? '0 : selected_port_q + 1'b1;
      for (int port_idx = 0; port_idx < PORTS; port_idx++)
      later_q[port_idx] <= selected_port_q == PortBits'(PORTS - 1) ||
          port_idx > int'(selected_port_q);
    end
  end
  // The payload follows the selection: it loads with it, or, with
  // IDLE_PAYLOAD_LOAD, on every cycle without a held selection, and the last
  // such load is the one on the selecting edge.
  always_ff @(posedge i_clk) begin
    if (IDLE_PAYLOAD_LOAD ? !selected_q : (!i_rst && !selected_q && found))
      payload_q <= pick_payload;
  end
  if (PORTS < 1 || WIDTH < 1) begin : gen_invalid
    initial $fatal(1, "coherence_d_arbiter: invalid parameters");
  end
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && selected_q && i_valid[selected_port_q])
      p_control_payload : assert (o_payload == i_payload[selected_port_q]);
    if (sim_reset_seen_q && !i_rst) begin
      p_control_mask :
      assert (selected_ports_q == (selected_q ? PORTS'(1) << selected_port_q : PORTS'(0)));
      p_valid_select :
      assert (o_valid == (bypass_active ? found :
          (selected_q && (HOLD_VALID || i_valid[selected_port_q]))));
      p_control_later : assert (later_q == ({PORTS{1'b1}} << next_q));
      if (found)
        p_control_pick :
        assert (pick_ports == PORTS'(1) << pick && pick_payload == i_payload[pick]);
        else p_control_empty : assert (pick_ports == '0);
    end
  end
`endif
`ifdef COHERENCE_HOME_CONTROL
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      p_control_indices : assert (int'(selected_port_q) < PORTS && int'(next_q) < PORTS);
      if (!i_service_stop && selected_q) p_control_live : assert (i_valid[selected_port_q]);
    end
  end
`endif
`ifdef FORMAL
`ifndef COHERENCE_HOME_CONTROL
  logic f_past_valid = 1'b0;
  logic [PortBits-1:0] f_pick;
  always_comb begin
    f_pick = '0;
    for (int offset = PORTS - 1; offset >= 0; offset--)
    if (i_valid[(int'(next_q)+offset)%PORTS]) f_pick = PortBits'((int'(next_q) + offset) % PORTS);
    if (!i_rst && next_q < PORTS) assert (pick == f_pick);
  end
`ifdef COHERENCE_ARBITER_PROOF
  // Score every presentation, including a transfer directly from an
  // idle arbiter. Use the circular scan, independent of the group logic.
  wire [PortBits-1:0] f_source = selected_q ? selected_port_q : f_pick;
  wire f_valid = selected_q || (BYPASS_IDLE && |i_valid);
  wire [PORTS-1:0] f_selection = f_valid ? PORTS'(1) << f_source : '0;
  wire f_capture = !selected_q && (|i_valid) && (!BYPASS_IDLE || !i_ready);
  wire [PortBits-1:0] f_next = f_valid && i_ready ?
      PortBits'((int'(f_source) + 1) % PORTS) : next_q;
  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      p_selected_source :
      assert (o_selected == f_selection && o_valid == f_valid &&
              o_ready == (i_ready ? f_selection : '0));
      if (f_valid)
        p_offered_packet : assert (i_valid[f_source] && o_payload == i_payload[f_source]);
      p_next_winner : assert (next_q == ($past(i_rst) ? '0 : $past(f_next)));
      if ($past(!i_rst && f_capture))
        p_stalled_owner :
        assert (selected_q && selected_port_q == $past(f_pick));
        else p_owner_lifetime : assert (selected_q == $past(!i_rst && selected_q && !i_ready));
    end
  end
`endif
  for (genvar port_idx = 0; port_idx < PORTS; port_idx++) begin : gen_hold_contract
    wire [WIDTH-1:0] payload = i_payload[port_idx];
    wire stalled = i_valid[port_idx] && !o_ready[port_idx];
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && !$past(i_rst) && $past(stalled)) begin
`ifdef COHERENCE_ARBITER_COMPOSED
        assert (i_valid[port_idx]);
        assert (payload == $past(payload));
`else
        assume (i_valid[port_idx]);
        assume (payload == $past(payload));
`endif
      end
    end
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(o_valid && !i_ready)) begin
        assert (o_valid);
        assert (o_payload == $past(o_payload));
      end
      if (selected_q) begin
        assert (i_valid[selected_port_q]);
        assert (o_payload == i_payload[selected_port_q]);
      end
      assert (selected_port_q < PORTS);
      assert (next_q < PORTS);
      if ($past(selected_q) && selected_q) assert (selected_port_q == $past(selected_port_q));
      assert ($onehot0(o_ready));
      assert ((|(i_valid & o_ready)) == (o_valid && i_ready));
`ifndef COHERENCE_ARBITER_COMPOSED
      c_arbiter_stall_and_wrap :
      cover ($past(o_valid && !i_ready) && o_valid && i_ready && !after_next && next_q != '0);
      c_arbiter_grant_selected : cover (selected_q && o_valid && i_ready);
      c_arbiter_multi_port_contention : cover (($countones(i_valid) >= 2) && o_valid && i_ready);
`endif
    end
  end
`ifndef COHERENCE_ARBITER_COMPOSED
  if (BYPASS_IDLE) begin : gen_bypass_idle_covers
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && !$past(i_rst)) begin
        c_arbiter_bypass_direct : cover (bypass_active && found && i_ready);
        c_arbiter_bypass_stall_to_hold :
        cover ($past(bypass_active && found && !i_ready) && selected_q && o_valid);
      end
    end
  end
`endif
`endif
`endif
`ifdef COH_MAINT_OWNED
  logic f_maint_later;
  always_comb begin
    f_maint_later = 1;
    for (int n = 0; n < PORTS; n++) if (later_q[n] != (n >= int'(next_q))) f_maint_later = 0;
  end
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_maint_owned_arb_indices : assert (selected_port_q < PORTS && next_q < PORTS);
      p_maint_owned_arb_later : assert (f_maint_later);
      p_maint_owned_arb_mask :
      assert (selected_ports_q == (selected_q ? PORTS'(1) << selected_port_q : PORTS'(0)));
      if (selected_q) begin
        p_maint_owned_arb_live : assert (i_valid[selected_port_q]);
        p_maint_owned_arb_payload : assert (payload_q == i_payload[selected_port_q]);
      end
      if (found)
        p_maint_owned_arb_pick :
        assert (pick_ports == PORTS'(1) << pick && pick_payload == i_payload[pick]);
        else p_maint_owned_arb_empty : assert (pick_ports == '0);
    end
`endif
`ifdef HOME_CAPTURE_LOCAL_PROOF
  // Compare the held packet with a register loaded only on selection.
  logic f_capture_reset_seen_q = 1'b0;
  logic [WIDTH-1:0] f_capture_payload_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_capture_reset_seen_q <= 1'b1;
    if (!i_rst && !selected_q && found) f_capture_payload_q <= pick_payload;
    if (f_capture_reset_seen_q && !i_rst && selected_q)
      p_capture_payload : assert (payload_q == f_capture_payload_q);
  end
`endif
endmodule
