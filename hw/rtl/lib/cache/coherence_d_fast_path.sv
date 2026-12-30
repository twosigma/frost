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
//   - A fast admission sets fast_taken_q. On the next cycle the hart's side
//     pops from that register while the accepted packet is masked from both
//     ports. A registered hart admission pops immediately, so the next hart
//     packet can take the fast port on the following cycle.
//   - The home loads write data and byte masks one cycle after a header
//     (D_DATA_LATE), from mask_late_q and wdata_late_q, the presented
//     request's: the held selection's while one is held, else the hart's.
//   - With OTHER_COMPLETIONS nonzero, an offer whose request would take one
//     of the home's demand completions (a line client's, DMA's, or a
//     prefetch's without a prefetch partition) reaches the arbiter only
//     while fewer than OTHER_COMPLETIONS such requests are live: from their
//     admission to the home's U handshake, the edge on which their
//     completions free. The composition sets it to the demand completions
//     less one for each identity of the hart's demand link. The home's
//     duplicate check keeps each identity in one completion at most, so a
//     hart demand presented to the home finds a free completion, and so
//     does a held selection of the other sources: it was made below the
//     limit, and no admission can raise the count while it is held. Neither
//     waits at the home's D port, so requests ordered behind a younger store
//     cannot keep the head store out of the home. While the count is full,
//     one source whose offer would be counted claims the next room, in
//     rotation among such sources, and until it is admitted no other counted
//     offer reaches the arbiter. A waiting source therefore claims after at
//     most OTHERS - 1 claims of the others, one admission each, and in each
//     stretch while its offer is shown, before and between them, the
//     rotation passes each other source once at most: at most
//     OTHERS * OTHERS - 1 of their counted admissions pass it, however the
//     hart's admissions move the rotation.
module coherence_d_fast_path #(
    parameter int unsigned ADDR_WIDTH = 32,
    // The registered sources besides the hart.
    parameter int unsigned OTHERS = 1,
    // The most demand completions that the other sources' requests may hold
    // at once (see above); zero leaves their offers ungated.
    parameter int unsigned OTHER_COMPLETIONS = 0,
    // Prefetch requests (source 3) take completions of the home's own
    // prefetch partition (coherence_home PREFETCH_SLOTS nonzero), so
    // OTHER_COMPLETIONS neither counts nor gates them.
    parameter bit PREFETCH_PARTITION = 1'b1,
    localparam int unsigned Width = ADDR_WIDTH + coherence_pkg::ChDBits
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
    output logic [Width-1:0] o_fast_d,
    // The home's U handshake and its identity: the completion holding that
    // identity frees on this edge (read for OTHER_COMPLETIONS).
    input logic i_u_taken,
    input logic [coherence_pkg::QBits-1:0] i_u_q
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
  logic [OTHERS-1:0] others_valid, others_later_first, others_first, others_pick;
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
      others_later_first[other] = others_valid[other] && later_q[other+1] && !later_seen;
      others_first[other] = others_valid[other] && !seen;
      later_seen |= others_valid[other] && later_q[other+1];
      seen |= others_valid[other];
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
  // A request that takes one of the home's demand completions outside the
  // hart's demand link: a hart line client's (class 3 below CmoId), DMA's,
  // or a prefetch's without a prefetch partition.
  function automatic logic takes_demand(input coherence_pkg::q_t q);
    takes_demand = q.src == 2'd2 || (q.src == 2'd3 && !PREFETCH_PARTITION) ||
        (q.src <= 2'd1 && q.port_class == 2'd3 && int'(q.id) < coherence_pkg::HartLineIds);
  endfunction
  if (OTHER_COMPLETIONS != 0) begin : gen_reserve
    localparam int unsigned CountBits = $clog2(OTHER_COMPLETIONS + 1);
    // The other sources' live requests that hold demand completions, and
    // whether another may be admitted.
    logic [CountBits-1:0] others_live_q;
    logic room_q;
    // While the count is full, one source whose offer would be counted
    // claims the next room, in rotation among such sources (claim_later_q
    // as later_q): until it is admitted, no other counted offer reaches the
    // arbiter. Otherwise a source the rotation favours could take every
    // completion freed and keep another counted offer waiting indefinitely.
    // open_q registers which counted offers may reach the arbiter.
    logic claimed_q;
    logic [OTHERS-1:0] counted, claim_pick, claim_q, claim_later_q, open_q;
    wire other_admit = |o_ready && takes_demand(held_d.q);
    wire other_free = i_u_taken && takes_demand(coherence_pkg::q_t'(i_u_q));
    wire [CountBits-1:0] others_live_next =
        others_live_q + CountBits'(other_admit) - CountBits'(other_free);
    wire room_next = others_live_next < CountBits'(OTHER_COMPLETIONS);
    wire take_claim = !claimed_q && !room_q && |counted;
    wire claimed_next = claimed_q ? !(|(o_ready & claim_q)) : take_claim;
    always_comb begin : claim_first
      logic later_seen, seen;
      logic [OTHERS-1:0] later_first, first;
      later_seen = 1'b0;
      seen = 1'b0;
      for (int other = 0; other < int'(OTHERS); other++) begin
        later_first[other] = counted[other] && claim_later_q[other] && !later_seen;
        first[other] = counted[other] && !seen;
        later_seen |= counted[other] && claim_later_q[other];
        seen |= counted[other];
      end
      claim_pick = later_seen ? later_first : first;
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        others_live_q <= '0;
        room_q <= 1'b1;
        claimed_q <= 1'b0;
        claim_q <= '0;
        claim_later_q <= '1;
        open_q <= '1;
      end else begin
        others_live_q <= others_live_next;
        room_q <= room_next;
        claimed_q <= claimed_next;
        if (take_claim) begin
          claim_q <= claim_pick;
          for (int other = 0; other < int'(OTHERS); other++)
          claim_later_q[other] <= claim_pick[OTHERS-1] ||
              (|(claim_pick & ((OTHERS'(1) << other) - OTHERS'(1))));
        end
        open_q <= {OTHERS{room_next}} & (take_claim ? claim_pick : claimed_next ? claim_q : '1);
      end
    end
    // A prefetch offer with a partition of its own passes; every other offer
    // waits for room, and while a claim is held, for its turn. The gate
    // closes only on an admission edge, which ends the held selection, so a
    // held source's offer stays visible.
    for (genvar other = 0; other < int'(OTHERS); other++) begin : gen_offer
      coh_d_t offer;
      assign offer = coh_d_t'(i_payload[other]);
      assign counted[other] = i_valid[other] && takes_demand(offer.q);
      assign others_valid[other] = i_valid[other] &&
          (open_q[other] || (PREFETCH_PARTITION && offer.q.src == 2'd3));
    end
`ifndef SYNTHESIS
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst) begin
        assert (int'(others_live_q) <= int'(OTHER_COMPLETIONS));
        assert (room_q == (others_live_q < CountBits'(OTHER_COMPLETIONS)));
        // The gate opens with room, to every counted offer, or while a claim
        // is held, to the claimant's alone.
        if (claimed_q) begin
          assert ($onehot(claim_q));
          assert (open_q == ({OTHERS{room_q}} & claim_q));
`ifdef FORMAL
          // The claimant still offers: each source holds its offer until its
          // ready. A stopped link may drop an offer after a fatal error, so
          // simulation leaves this to the proof's sources.
          assert (|(claim_q & counted));
`endif
        end else assert (open_q == {OTHERS{room_q}});
        // A held selection that takes a demand completion was made below
        // the limit, so one is free for it.
        if (held_q[0] && !held_ports_q[0] && takes_demand(held_d.q)) assert (room_q);
        // Every admitted request of the other sources is counted or a
        // partitioned prefetch, and no hart demand is counted.
        if (|o_ready)
          assert (takes_demand(held_d.q) || (PREFETCH_PARTITION && held_d.q.src == 2'd3));
        if ((o_fast_valid && i_fast_ready) || (held_ports_q[0] && i_d_ready))
          assert (!takes_demand(hart_d.q));
        // The home frees only completions it holds.
        if (other_free) assert (others_live_q != 0);
      end
`endif
  end else begin : gen_no_reserve
    assign others_valid = i_valid;
  end
  if (OTHERS < 1) begin : gen_invalid
    initial $fatal(1, "coherence_d_fast_path: invalid parameters");
  end
`ifndef SYNTHESIS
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
    f_offers = {others_valid, hart_offers};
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
endmodule
