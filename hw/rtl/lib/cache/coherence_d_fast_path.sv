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

`include "coherence_types.svh"

// The D sources of a home (coherence_home FAST_D, D_DATA_LATE): the hart's
// demand link and the other sources (DMA ingress, prefetch agent, the hart's
// line client).
//
// A registered arbiter takes every source, the hart on port 0, and presents
// its held selection to the home's D port from its register, as before the
// fast port. While the arbiter holds no selection and the home reports
// o_fast_ready (from its registers), the hart's demand goes instead to the
// home's fast port on the cycle it is presented, so an L2 demand spends no
// arbitration cycle; the arbiter may latch another source's offer beside it
// unless the rotation favours the hart. The home's D valid is the held
// selection's register, and the fast port's ready reads only the home's
// registers, so neither depends on the hart's packet.
//   - The arbiter rotates as coherence_d_arbiter does with HOLD_VALID and
//     IDLE_PAYLOAD_LOAD: every source holds its offer until its ready, and
//     the payload register loads on every cycle without a held selection.
//     Its pick is coherence_d_arbiter's, except that while the hart offers
//     with the rotation's priority and the fast port takes it, the arbiter
//     latches nothing on that edge (the other sources offer again on the
//     next cycle, when the hart's side pops). The payload register therefore
//     loads the hart's packet whenever the hart offers with priority, and
//     the other sources' pick otherwise, which reads none of the hart's
//     signals: the fast port's ready reaches only the held selection.
//   - A fast admission loads fast_taken_q, and the hart's side pops from
//     that register on the next cycle, while the accepted packet is masked
//     from both ports. A hart demand therefore enters at most every other
//     cycle, as through the registered arbiter.
//   - The home loads write data and byte masks one cycle after a header
//     (D_DATA_LATE), from mask_late_q and wdata_late_q, the presented
//     request's: the held selection's while one is held, else the hart's.
module coherence_d_fast_path #(
    parameter int unsigned ADDR_WIDTH = 32,
    // The registered sources besides the hart.
    parameter int unsigned OTHERS = 1,
    localparam int unsigned Width = ADDR_WIDTH + 312
) (
    input logic i_clk,
    input logic i_rst,
    // The hart's demand link. Its offer holds until o_hart_ready.
    input logic i_hart_valid,
    output logic o_hart_ready,
    input logic [Width-1:0] i_hart,
    // The hart's offer meets the fast port's contract (a legal non-prefetch
    // demand, no DMAWrite, whose identity no live slot holds;
    // coherence_home_completions FAST_D). A hart cache's demand link always
    // does; a test driver that may break it takes the arbiter instead.
    input logic i_hart_fast,
    // The other sources. Each holds its offer until its ready.
    input logic [OTHERS-1:0] i_valid,
    output logic [OTHERS-1:0] o_ready,
    input logic [OTHERS-1:0][Width-1:0] i_payload,
    // The home's D port: the held selection's header, with the write data and
    // mask of the request presented on the previous cycle.
    output logic o_d_valid,
    input logic i_d_ready,
    output logic [Width-1:0] o_d,
    // The home's fast port: the hart's header.
    output logic o_fast_valid,
    input logic i_fast_ready,
    output logic [Width-1:0] o_fast_d
);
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
`endif
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  localparam int unsigned Ports = OTHERS + 1;
  coh_d_t hart_d, held_d, d_out;
  logic [ 31:0] mask_late_q;
  logic [255:0] wdata_late_q;
  logic fast_taken_q, hart_live, hart_offers, hart_first, hart_payload, hart_wins, others_later;
  // The held selection, one-hot with the hart on port 0, and the rotation:
  // later_q[port] holds port >= the port after the last accepted selection.
  logic [Ports-1:0] held_ports_q, later_q, next_held;
  logic [OTHERS-1:0] others_later_first, others_first, others_pick;
  logic [Width-1:0] payload_q, others_payload;
  // Registered copies of the held selection's existence: [0] steers the
  // hart's offer, the D valid and the payload enable, [1] the mask and low
  // write data, [2] the high write data.
  localparam int unsigned HeldCopies = 3;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [HeldCopies-1:0] held_q;
  assign hart_d = coh_d_t'(i_hart);
  // The hart's packet accepted on the previous edge is still offered while
  // its side pops; it reaches neither port.
  assign hart_live = i_hart_valid && !fast_taken_q;
  assign o_fast_valid = hart_live && i_hart_fast && !held_q[0];
  assign o_fast_d = i_hart;
  // The hart offers to the arbiter while the home cannot take the fast port
  // (a held selection keeps the fast port's offer off).
  assign hart_offers = hart_live && (!i_fast_ready || !i_hart_fast);
  // The pick is the first offer at or after the rotation's start, else the
  // first offer. Among the other sources it reads only their offers and the
  // rotation. The hart, the lowest port, wins when it offers and either the
  // rotation starts at it or no other source offers at or after the start.
  always_comb begin : others_first_offers
    logic later_seen, seen;
    later_seen = 1'b0;
    seen = 1'b0;
    for (int other = 0; other < int'(OTHERS); other++) begin
      others_later_first[other] = i_valid[other] && later_q[other+1] && !later_seen;
      others_first[other] = i_valid[other] && !seen;
      later_seen |= i_valid[other] && later_q[other+1];
      seen |= i_valid[other];
    end
    others_later = later_seen;
  end
  assign others_pick = others_later ? others_later_first : others_first;
  always_comb begin
    others_payload = '0;
    for (int other = 0; other < int'(OTHERS); other++)
    others_payload |= {Width{others_pick[other]}} & i_payload[other];
  end
  // The hart has the rotation's priority: the rotation starts at it, or no
  // other source offers at or after the start. While it offers with that
  // priority the payload register takes its packet, and the arbiter latches
  // it unless the fast port takes it.
  assign hart_first = later_q[0] || !others_later;
  assign hart_payload = hart_live && hart_first;
  assign hart_wins = hart_payload && hart_offers;
  assign next_held = hart_payload ? (hart_wins ? Ports'(1) : '0) : {others_pick, 1'b0};
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      held_q <= '0;
      held_ports_q <= '0;
      later_q <= '1;
      fast_taken_q <= 1'b0;
    end else begin
      fast_taken_q <= o_fast_valid && i_fast_ready;
      if (!held_q[0]) begin
        held_q <= {HeldCopies{|next_held}};
        held_ports_q <= next_held;
      end else if (i_d_ready) begin
        // The accepted selection's successor starts the rotation.
        held_q <= '0;
        held_ports_q <= '0;
        for (int port = 0; port < int'(Ports); port++)
        later_q[port] <= held_ports_q[Ports-1] ||
            (|(held_ports_q & ((Ports'(1) << port) - Ports'(1))));
      end
    end
  end
  // Every reader of the payload waits for a held selection, so it loads on
  // every unheld cycle; the last such load is the selecting edge's.
  always_ff @(posedge i_clk) if (!held_q[0]) payload_q <= hart_payload ? i_hart : others_payload;
  assign held_d = coh_d_t'(payload_q);
  assign o_d_valid = held_q[0];
  assign o_ready = held_ports_q[Ports-1:1] & {OTHERS{i_d_ready}};
  assign o_hart_ready = fast_taken_q || (held_ports_q[0] && i_d_ready);
  always_ff @(posedge i_clk) begin
    mask_late_q <= held_q[1] ? held_d.mask : hart_d.mask;
    wdata_late_q[127:0] <= held_q[1] ? held_d.wdata[127:0] : hart_d.wdata[127:0];
    wdata_late_q[255:128] <= held_q[2] ? held_d.wdata[255:128] : hart_d.wdata[255:128];
  end
  always_comb begin
    d_out = held_d;
    d_out.mask = mask_late_q;
    d_out.wdata = wdata_late_q;
  end
  assign o_d = d_out;
  if (OTHERS < 1) begin : gen_invalid
    initial $fatal(1, "coherence_d_fast_path: invalid parameters");
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  // The pick is coherence_d_arbiter's (the first offer at or after the
  // rotation's start, else the first offer), or none while the fast port
  // takes the hart's offer with priority. Every copy equals the held
  // selection, the held source still offers and its offer is the payload,
  // and a fast offer never meets a held one.
  logic [Ports-1:0] f_offers, f_later_first, f_first;
  always_comb begin : reference_pick
    logic later_seen, seen;
    later_seen = 1'b0;
    seen = 1'b0;
    f_offers = {i_valid, hart_offers};
    for (int port = 0; port < int'(Ports); port++) begin
      f_later_first[port] = f_offers[port] && later_q[port] && !later_seen;
      f_first[port] = f_offers[port] && !seen;
      later_seen |= f_offers[port] && later_q[port];
      seen |= f_offers[port];
    end
  end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      assert (held_q == {HeldCopies{|held_ports_q}});
      assert ($onehot0(held_ports_q));
      assert (later_q[Ports-1] && ((~later_q + 1'b1) & ~later_q) == '0);
      if (!held_q[0])
        assert (next_held == (hart_payload && !hart_offers ? '0 :
            (|(f_offers & later_q)) ? f_later_first : f_first));
      if (held_q[0]) begin
        assert (|(held_ports_q &{i_valid, hart_live}));
        if (held_ports_q[0]) assert (payload_q == i_hart);
        for (int other = 0; other < int'(OTHERS); other++)
        if (held_ports_q[other+1]) assert (payload_q == i_payload[other]);
      end
      if (o_fast_valid) assert (!o_d_valid);
    end
`endif
`endif
endmodule
