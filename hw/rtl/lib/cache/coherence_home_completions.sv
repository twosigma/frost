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
`include "coherence_l2_index.svh"

// Request identities and way pins survive result delivery through Release.
module coherence_home_completions #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned WAYS = 4,
    parameter int unsigned SLOTS = coherence_pkg::completion_count(1),
    parameter int unsigned RESULT_SLOTS = 8,
    // When nonzero, the last PREFETCH_SLOTS slots admit only prefetch
    // requests (source 3) and the others only the rest, so each kind has
    // capacity of its own. The table then takes every G from a prefetch slot
    // as accepted when presented: the consumer must keep i_g_ready set while
    // a source-3 G is valid.
    parameter int unsigned PREFETCH_SLOTS = coherence_pkg::PrefetchIds,
    // Select an unblocked non-prefetch demand into an idle work register on
    // its admission edge, and register the selected work's address, error,
    // prefetch, management and no-parallel-read flags beside the slot index.
    parameter bit FAST_TAG_LAUNCH = 1'b0,
    // i_d's wdata and mask fields arrive on the cycle after acceptance (see
    // coherence_home_endpoint). A DMA write, the one request whose service
    // reads them, then never selects directly on its admission edge, so its
    // dispatch reads the loaded data.
    parameter bit D_DATA_LATE = 1'b0,
    // The fast D port (i_fast_valid, o_fast_ready, i_fast_d) admits a demand
    // on the cycle its requester presents it. o_fast_ready reads registers
    // only: the home is running, a main slot is free, and no work is selected
    // or waiting (with FAST_TAG_LAUNCH, also an engine buffer is free), so the
    // admission needs no decision on the presented request. The requester's
    // contract replaces the i_d checks: its requests are legal non-prefetch
    // demands (no DMAWrite) whose identity no live slot holds, presented only
    // while i_d_valid is clear. The request's order behind live requests of
    // its sector, and the CMO order, are captured on the next cycle from the
    // registered request. With FAST_TAG_LAUNCH the request is selected for
    // dispatch on its admission edge; a registered partial block comparison
    // made on that edge cancels the selection on the next cycle when an
    // earlier request might order it, and the request then waits in the
    // table.
    parameter bit FAST_D = 1'b0,
    // The engines' results arrive one by one beside the presented result:
    // i_engine_offer, i_result_select and i_engine_result. Buffer e belongs
    // to engine e, and the result engine e offers names the slot it serves,
    // whose buffer is e (the home's invariant). Every offering engine's result
    // is taken on its offer cycle, so each buffer loads its own engine's offer
    // and each slot's result state reads the offers, with the engines'
    // registered matches, rather than a decode of the presented result's tid
    // or the choice among the offers. The presented result (i_result,
    // i_result_select) is one of the taken results, the one an idle grant
    // register loads directly.
    parameter bit RESULT_BY_ENGINE = 1'b0,
    // RVY: whether a data grant to a DMA requester or a hart's line client
    // carries the line's tags (coherence_home's DMA_READ_TAGS).
    parameter bit DMA_READ_TAGS = 1'b0,
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned SlotBits = SLOTS > 1 ? $clog2(SLOTS) : 1,
    localparam int unsigned ResultBits = RESULT_SLOTS > 1 ? $clog2(RESULT_SLOTS) : 1,
    // Result buffers: one per engine, then the forward buffer.
    localparam int unsigned BufferBits = $clog2(RESULT_SLOTS + 1)
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_d_valid,
    output logic o_d_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_d,
    // The fast D port (FAST_D). Its write data and mask arrive on i_d's data
    // fields on the cycle after admission, as for i_d (D_DATA_LATE).
    input logic i_fast_valid,
    output logic o_fast_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_fast_d,
    output logic o_work_valid,
    input logic i_work_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] o_work,
    output logic [5:0] o_work_tid,
    output logic [ResultBits-1:0] o_work_buffer,
    output logic o_work_error,
    output logic o_work_counted,
    // A hit has pinned way zero in this set since this slot's first
    // lookup. A retry may now drop the streaming placement hint.
    output logic o_work_repinned,
    // The work is a prefetch whose block a non-prefetch request held live
    // before the prefetch's dispatch: it must not allocate a fill.
    output logic o_work_nofill,
    output logic [ADDR_WIDTH-1:0] o_work_addr,
    output logic o_work_prefetch,
    output logic o_work_cmo,
    output logic o_work_no_spec,
    // A registered copy of D acceptance: the strobe on the cycle after it,
    // with the accepted request's opcode, identity and address.
    output logic o_accepted,
    output logic [3:0] o_accepted_opcode,
    output logic [8:0] o_accepted_q,
    output logic [ADDR_WIDTH-1:0] o_accepted_addr,
    input logic i_count_valid,
    input logic [5:0] i_count_tid,
    output logic [SLOTS-1:0] o_waiting,
    output logic [SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] o_waiting_request,
    input logic [SLOTS-1:0] i_park,
    input logic [SLOTS-1:0] i_wake,
    input logic [SLOTS-1:0] i_wake_error,
    input logic i_retry_park,
    // The buffer whose grant data i_image_data supplies: an engine's image,
    // or the forwarded sector for index RESULT_SLOTS.
    output logic [BufferBits-1:0] o_image_index,
    // One-hot form of o_image_index, all zero when no result awaits G.
    output logic [RESULT_SLOTS:0] o_image_select,
    input logic [255:0] i_image_data,
    // RVY: the tags of i_image_data's sector.
    input logic [1:0] i_image_ctag = '0,
    // The primary named by one-hot i_forward_slots takes the forward buffer,
    // a completion pin on i_forward_way, and i_forward together. i_forward
    // supplies G metadata with the slot's q, tid and address. Demand grants
    // use GrantS, GrantM or GrantMZero. Zicbom uses a data-free GrantAck.
    // o_forward_ready reads registers only. i_image_data supplies the sector
    // for grants that carry data.
    input logic i_forward_valid,
    output logic o_forward_ready,
    input logic [SLOTS-1:0] i_forward_slots,
    input logic [WayBits-1:0] i_forward_way,
    input logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_forward,
    input logic i_retry_valid,
    input logic [5:0] i_retry_tid,
    input logic i_pin_valid,
    input logic [5:0] i_pin_tid,
    input logic [WayBits-1:0] i_pin_way,
    input logic [ADDR_WIDTH-1:0] i_query_addr,
    output logic [WAYS-1:0] o_exclude,
    // o_put_busy reports any live non-prefetch in the same 32-byte sector.
    // Only the issued subset, o_put_issued, holds W. Both answer for the
    // previous cycle's i_next_put_addr.
    input logic [ADDR_WIDTH-1:0] i_next_put_addr,
    output logic o_put_busy,
    output logic o_put_issued,
    input logic i_result_valid,
    output logic o_result_ready,
    // Per engine, registered: the slot the engine serves is issued, owns its
    // buffer and holds no result, so a result the engine offers matches its
    // slot (o_result_ready's value for that result). The home accepts a
    // result as i_result_take, the offering engine's match, rather than
    // from the offered result's slot comparison.
    output logic [RESULT_SLOTS-1:0] o_result_match,
    input logic i_result_take,
    input logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_result,
    // Per engine (RESULT_BY_ENGINE): its result offer, the one-hot choice of
    // the presented result among the offers, and its result.
    input logic [RESULT_SLOTS-1:0] i_engine_offer,
    input logic [RESULT_SLOTS-1:0] i_result_select,
    input logic [RESULT_SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_engine_result,
    output logic o_g_valid,
    input logic i_g_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] o_g,
    input logic i_c_valid,
    output logic o_c_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] i_c,
    output logic o_u_valid,
    input logic i_u_ready,
`ifdef COHERENCE_HOME_CONTROL
    input logic [SLOTS-1:0] i_fill_waiting,
    input logic [SLOTS-1:0] i_fill_seated,
    input logic [SLOTS-1:0] i_fill_primary,
    input logic [RESULT_SLOTS-1:0] i_engine_busy,
    input logic [RESULT_SLOTS-1:0] i_engine_unpinned,
    input logic [RESULT_SLOTS-1:0] i_engine_pinned,
    input logic [RESULT_SLOTS-1:0] i_engine_initial_error,
    input logic [RESULT_SLOTS-1:0][5:0] i_engine_tid,
    input logic [RESULT_SLOTS-1:0][ADDR_WIDTH-1:0] i_engine_addr,
    input logic i_query_held,
    // Each engine's result offer and payload, for the match invariant.
    input logic [RESULT_SLOTS-1:0] i_f_engine_offer,
    input logic [RESULT_SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_f_engine_result,
`endif
    output logic [ADDR_WIDTH+coherence_pkg::ChUBits-1:0] o_u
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
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);
  localparam int unsigned Sets = CACHE_BYTES / (LINE_BYTES * WAYS);
  localparam int unsigned SetBits = $clog2(Sets);
  `FROST_COHERENCE_L2_INDEX(ADDR_WIDTH, OffsetBits, SetBits, $clog2(WAYS))
  logic [SLOTS-1:0] live, request_ready, work_valid, grant_valid;
  (* keep = "true" *) logic [SLOTS-1:0] completion_ready;
  logic [SLOTS-1:0] release_valid, release_ready, release_fire;
  logic [SLOTS-1:0] issued_q, buffer_owned_q, result_valid_q, pin_valid_q, error_q;
  logic [SLOTS-1:0] order_row_q[SLOTS], predecessors_q[SLOTS];
  logic [SLOTS-1:0] pred_clear_q, matching_cmo, follows_cmo_q;
  // A DMA request's result completes its effect on the sector: its bytes and
  // probe results are in the array, and it keeps no private copy. From the
  // cycle after that result until its release, handed_q no longer orders
  // younger requests behind it. Hart requests keep their order through U,
  // since their grant installs after the result. A prefetch changes nothing
  // a client sees, so it neither waits for nor orders other requests.
  logic [SLOTS-1:0] handed_q;
  logic [SLOTS-1:0] parked_q, parked_next, ready_q, wake_error_q, counted_q;
  (* keep = "true" *) logic [SLOTS-1:0] park_enable, park_prior;
  // nofill_q[slot], while the slot is live: it holds a prefetch, and a
  // non-prefetch request for its block was live at the prefetch's admission
  // or was admitted after it. The work carries the flag, and the engine takes
  // it at dispatch: a prefetch whose flag is set by its dispatch allocates no
  // fill. Admission sets the flag afresh.
  logic [SLOTS-1:0] nofill_q;
  localparam int unsigned MainSlots = SLOTS - PREFETCH_SLOTS;
  // The prefetch partition, and the slots that may hold a prefetch.
  localparam logic [SLOTS-1:0] PrefetchSlot = ~((SLOTS'(1) << MainSlots) - SLOTS'(1));
  logic [SLOTS-1:0] slot_prefetch;
  logic [ResultBits-1:0] work_buffer_q;
  logic [SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] work;
  logic [SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChUBits-1:0] releases;
  logic [SLOTS-1:0][8:0] work_identity;
  logic [SLOTS-1:0][ADDR_WIDTH-1:0] work_address;
  // Buffers 0 to RESULT_SLOTS - 1 belong to the engines and hold their
  // results; buffer RESULT_SLOTS, the forward buffer, holds a forwarded
  // result. Only dispatch allocates an engine's buffer and only a forward
  // allocates the forward buffer.
  localparam int unsigned Buffers = RESULT_SLOTS + 1;
  localparam int unsigned ForwardBuffer = RESULT_SLOTS;
  logic [BufferBits-1:0] buffer_index_q[SLOTS];
  logic [WayBits-1:0] way_q[SLOTS];
  logic [Buffers-1:0] buffer_live_q, buffer_live_next;
  // Registers, not a memory: Yosys's wide-port merge fails at this depth.
  (* mem2reg *) logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] buffer_q[Buffers];
  logic free_slot, duplicate, free_buffer, incoming_prefetch;
  logic [  SlotBits-1:0] free_slot_index;
  logic [ResultBits-1:0] free_buffer_index;
  logic work_selected_q, work_found;
  // The selected slot's one-hot form is captured on the selection edge.
  // Waiter eligibility, the prefetch offer and a held selection's parking
  // capture read it without decoding the slot index.
  logic [SLOTS-1:0] work_selected_slots_q;
  // Each pair captures the selected slot's parked state, including a park
  // on the selecting edge. Dispatch reduces these registered groups.
  localparam int unsigned ParkGroups = (SLOTS + 1) / 2;
  logic [ParkGroups-1:0] work_parked_q;
  localparam int unsigned DispatchGroups = (ParkGroups + 3) / 4;
  (* keep = "true" *) logic [DispatchGroups-1:0] work_group_unparked;
  (* keep = "true" *) logic [SLOTS-1:0] work_park_enable;
  logic [SLOTS-1:0] work_park_prior;
  logic [SLOTS-1:0] work_eligible;
  logic [SlotBits-1:0] work_slot_q, work_pick, work_slot_in;
  logic work_slot_load;
  // Work rotates over positions: one per main slot, then one for all the
  // prefetch slots. The prefetch position offers prefetch_work_slot_q, an
  // eligible prefetch slot registered from the previous cycle, so every
  // selector input is a register. That choice leaves out the slot being
  // dispatched, and a pick needs an idle selection, which follows a
  // dispatch by a cycle, so the registered choice is eligible whenever it
  // can be picked. work_later_q[position] holds position >= work_next_q.
  localparam int unsigned WorkPositions = PREFETCH_SLOTS != 0 ? MainSlots + 1 : SLOTS;
  logic [WorkPositions-1:0] work_position_eligible, work_position_ready, work_later_q;
  logic [WorkPositions-1:0] work_position_selected;
  logic [SLOTS-1:0] work_pick_slots;
  logic [SlotBits-1:0] work_next_q, work_position;
  logic prefetch_work_found_q;
  logic [SlotBits-1:0] prefetch_work_slot_q;
  // Grants rotate among the result buffers, so the G path does not grow with
  // the slot count. buffer_ready_q marks a buffer whose result awaits its G
  // (its owner's result_valid_q); buffer_zero_q marks one whose grant carries
  // zero data, an error or a GrantAck; buffer_later_q[index] holds index >=
  // grant_next_q, and grant_buffer_q is the selected grant's buffer.
  logic grant_selected_q, grant_found, grant_after, grant_zero;
  logic [SlotBits-1:0] grant_slot_q, grant_pick;
  logic [BufferBits-1:0] grant_next_q, grant_buffer_q;
  logic [Buffers-1:0] buffer_ready_q, buffer_zero_q, buffer_later_q;
  logic [Buffers-1:0] buffer_later_first, buffer_ready_first;
  (* keep = "true" *) logic [Buffers-1:0] buffer_later;
  // G readiness depends on the clients' own comparisons with the presented
  // grant, so every register it changes takes it as the last term: the
  // grant's slot and buffer decodes, and each register's next state without
  // the grant, are kept nodes.
  (* keep = "true" *) logic [SLOTS-1:0] grant_slot_held, result_valid_hold, buffer_owned_hold;
  (* keep = "true" *) logic [Buffers-1:0] grant_buffer_held, buffer_live_hold;
  (* keep = "true" *) logic [Buffers-1:0] buffer_ready_hold;
  // U readiness also depends on the clients' comparisons, so the registers a
  // release clears take it last the same way: kept next states without a
  // release on the edge.
  logic [SLOTS-1:0][SLOTS-1:0] predecessors_hold;
  (* keep = "true" *) logic [SLOTS-1:0] pred_clear_if_release, pred_clear_if_hold;
  (* keep = "true" *) logic [SLOTS-1:0] handed_hold, ready_hold, issued_hold, error_hold;
  coh_g_t grant_q, result, grant_payload;
  coh_d_t incoming;
  // The fast D port (FAST_D). fast_admit is the slot a fast request takes on
  // its admission edge; fast_check_slots marks it on the next cycle, when its
  // order is captured from the registered request (the late_* comparisons).
  // A free slot's order state (predecessors, CMO order, no-fill mark) is
  // cleared on every cycle, so a fast admission sets none of it: the slot
  // holds none on the admission edge, and the fast request is selected
  // directly or kept unsettled on the next cycle, when its order loads.
  // presented is the header the endpoints and the admission registers load:
  // i_d's while it presents, else the fast port's.
  logic fast_ok, accept_fast, fast_blocked, fast_cancel;
  logic [SLOTS-1:0] fast_admit, fast_check_slots, fast_unsettled;
  logic [SLOTS-1:0] late_orders, late_blocks, late_cmo;
  logic late_clear_if_hold, late_clear_if_release;
  coh_d_t fast_in, presented;
  logic result_matches;
  logic [SLOTS-1:0] result_hit;
  logic [SlotBits-1:0] result_slot;
  logic accept_request, accept_work, accept_result, accept_grant, accept_forward;
  // The slot a forward names on its accepting edge, else zero.
  logic [SLOTS-1:0] forwarded;

  function automatic logic [2:0] grant_opcode(input coh_g_t packet);
    grant_opcode = packet.opcode;
  endfunction
  function automatic logic grant_error(input coh_g_t packet);
    grant_error = packet.error;
  endfunction
  // RVY: whether a grant may carry the tags of its data. Only a data grant
  // without an error does, and only to a hart's data class, or with
  // DMA_READ_TAGS to a DMA requester or a hart's line client. A fetch or
  // page-table walk grant never does, nor GrantAck or GrantFail.
  function automatic logic grant_takes_tags(input coh_g_t packet);
    grant_takes_tags = !packet.error && (packet.opcode == coherence_pkg::GrantS ||
        packet.opcode == coherence_pkg::GrantE || packet.opcode == coherence_pkg::GrantM ||
        packet.opcode == coherence_pkg::GrantData ||
        packet.opcode == coherence_pkg::GrantMZero) &&
        ((packet.q.src < 2 && packet.q.port_class == 0) ||
         (DMA_READ_TAGS && (packet.q.src == 2 || packet.q.port_class == 3)));
  endfunction
  function automatic logic [ADDR_WIDTH+15:0] result_identity(input coh_g_t packet);
    result_identity = {packet.q, packet.tid, packet.addr, packet.error};
  endfunction
  function automatic logic [8:0] request_q(input coh_d_t packet);
    request_q = packet.q;
  endfunction
  function automatic logic [ADDR_WIDTH-1:0] request_addr(input coh_d_t packet);
    request_addr = packet.addr;
  endfunction
  function automatic logic [3:0] request_opcode(input coh_d_t packet);
    request_opcode = packet.opcode;
  endfunction
  // A result as its buffer keeps it (no data), and whether its grant
  // carries zero data.
  function automatic logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] buffered(input coh_g_t packet);
    buffered = {
      packet.opcode, packet.q, packet.tid, packet.addr, 256'b0, packet.error
`ifdef FROST_RVY
      , 2'b00
`endif
    };
  endfunction
  function automatic logic zero_grant(input coh_g_t packet);
    zero_grant = packet.error || packet.opcode == coherence_pkg::GrantAck;
  endfunction
  function automatic logic no_spec_opcode(input logic [3:0] opcode);
    no_spec_opcode = opcode == coherence_pkg::Prefetch || opcode == coherence_pkg::DMAWrite ||
        coherence_pkg::is_cmo(opcode);
  endfunction

  assign incoming = i_d;
  assign result = i_result;
  assign accept_request = i_d_valid && o_d_ready;
  assign accept_work = o_work_valid && i_work_ready;
  assign accept_result = i_result_valid && i_result_take;
  assign accept_grant = o_g_valid && i_g_ready;
  // The forward buffer is free from its G until the next forward.
  assign o_forward_ready = !i_fatal_stop && !buffer_live_q[ForwardBuffer];
  assign accept_forward = i_forward_valid && o_forward_ready;
  assign forwarded = {SLOTS{accept_forward}} & i_forward_slots;
  // The slot whose G is accepted. A prefetch slot's G is taken whenever it
  // is presented (see PREFETCH_SLOTS), so only the other slots wait on G
  // readiness.
  logic [SLOTS-1:0] grant_taken;
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_grant_taken
    assign grant_slot_held[slot] = grant_selected_q && grant_slot_q == SlotBits'(slot);
    assign grant_taken[slot] = grant_slot_held[slot] && (PrefetchSlot[slot] || i_g_ready);
  end

  // Sector comparisons with the next put address are registered. A slot
  // live across the edge keeps its address unless its release was accepted
  // on the edge; a slot admitted on the edge takes the accepted request's
  // address. o_put_busy therefore reads registers only.
  // A prefetch holds no copy and no permission, so prefetch slots never make
  // a put wait.
  logic [SLOTS-1:0] put_sector_live_q, released_q;
  logic put_incoming_sector_q, request_accepted_q;
  logic [3:0] accepted_opcode_q;
  logic [8:0] accepted_q_q;
  logic [ADDR_WIDTH-1:0] accepted_addr_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      request_accepted_q <= 1'b0;
      released_q <= '0;
    end else begin
      request_accepted_q <= accept_request || accept_fast;
      released_q <= release_fire;
    end
    // A fast request is never a prefetch; its comparison stays apart from
    // i_d's until the last term.
    put_incoming_sector_q <= FAST_D && !i_d_valid ?
        (fast_in.addr >> 5) == (i_next_put_addr >> 5) :
        (incoming.addr >> 5) == (i_next_put_addr >> 5) && !incoming_prefetch;
    accepted_opcode_q <= presented.opcode;
    accepted_q_q <= presented.q;
    accepted_addr_q <= presented.addr;
    for (int slot = 0; slot < SLOTS; slot++)
    put_sector_live_q[slot] <= live[slot] && !slot_prefetch[slot] &&
        (work_address[slot] >> 5) == (i_next_put_addr >> 5);
  end
  assign o_put_busy = |(put_sector_live_q & ~released_q) ||
      (request_accepted_q && put_incoming_sector_q);
  // A queued request can depend on the very put that it matches. Dispatch
  // and forwarding set issued_q, retry and U clear it. A new admission
  // cannot issue on its admission edge, so the registered sector matches
  // already cover every issued slot and exclude every released slot.
  assign o_put_issued = |(put_sector_live_q & issued_q);
  assign o_accepted = request_accepted_q;
  assign o_accepted_opcode = accepted_opcode_q;
  assign o_accepted_q = accepted_q_q;
  assign o_accepted_addr = accepted_addr_q;
  // Each slot's set comparison with the query is registered. A pinned slot
  // keeps its address across the edge, so o_exclude is exact whenever the
  // query's set is unchanged, as it is from tag selection through response.
  logic [SLOTS-1:0] query_set_q;
  always_ff @(posedge i_clk) begin
    for (int slot = 0; slot < SLOTS; slot++)
    query_set_q[slot] <= l2_set(work_address[slot]) == l2_set(i_query_addr);
  end
  // Alternating hits can renew the way-zero pin on every retry. Remember
  // a new hit after the first lookup, even if it lands while another
  // attempt is in flight. A single held pin does not relax placement.
  logic [SLOTS-1:0] repinned_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) repinned_q <= '0;
    else
      repinned_q <= (repinned_q |
          (counted_q & query_set_q & {SLOTS{i_pin_valid && i_pin_way == '0}})) & ~release_fire;
  end
  // The lowest idle slot of the presented request's partition.
  logic main_free, prefetch_free;
  logic [SlotBits-1:0] main_free_index, prefetch_free_index;
  always_comb begin
    main_free = 1'b0;
    main_free_index = '0;
    prefetch_free = 1'b0;
    prefetch_free_index = '0;
    free_buffer = 1'b0;
    free_buffer_index = '0;
    o_exclude = '0;
    for (int slot = SLOTS - 1; slot >= 0; slot--) begin
      if (!live[slot] && !PrefetchSlot[slot]) begin
        main_free = 1'b1;
        main_free_index = SlotBits'(slot);
      end
      if (!live[slot] && PrefetchSlot[slot]) begin
        prefetch_free = 1'b1;
        prefetch_free_index = SlotBits'(slot);
      end
      for (int way = 0; way < WAYS; way++) begin
        if (pin_valid_q[slot] && way_q[slot] == WayBits'(way) && query_set_q[slot])
          o_exclude[way] = 1'b1;
      end
    end
    for (int index = RESULT_SLOTS - 1; index >= 0; index--) begin
      if (!buffer_live_q[index]) begin
        free_buffer = 1'b1;
        free_buffer_index = ResultBits'(index);
      end
    end
  end
  assign incoming_prefetch = incoming.q.src == 2'd3;
  // A request whose data arrives late and is read by its service.
  wire incoming_late_data = D_DATA_LATE && incoming.opcode == coherence_pkg::DMAWrite;
  assign free_slot = PREFETCH_SLOTS != 0 && incoming_prefetch ? prefetch_free : main_free;
  assign free_slot_index = PREFETCH_SLOTS != 0 && incoming_prefetch ? prefetch_free_index :
      main_free_index;
  assign fast_in = i_fast_d;
  always_comb begin
    presented = incoming;
    if (FAST_D && !i_d_valid) begin
      presented = fast_in;
      presented.mask = incoming.mask;
      presented.wdata = incoming.wdata;
    end
  end
  if (FAST_D) begin : gen_fast_d
    // Eligibility reads registers only, so a presented fast request is
    // admitted without any decision on it. With no work selected or waiting,
    // nothing is dispatched on the next cycle but the fast request itself
    // (FAST_TAG_LAUNCH) or nothing (without it), so a prefetch never
    // dispatches before the fast request's nofill marks below.
    assign fast_ok = !i_fatal_stop && main_free && !work_selected_q && !work_found &&
        (!FAST_TAG_LAUNCH || free_buffer);
    assign accept_fast = i_fast_valid && fast_ok;
    for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_fast_admit
      assign fast_admit[slot] = accept_fast && main_free_index == SlotBits'(slot);
    end
    logic [SLOTS-1:0] fast_check_slots_q;
    always_ff @(posedge i_clk)
      if (i_rst) fast_check_slots_q <= '0;
      else fast_check_slots_q <= fast_admit;
    assign fast_check_slots = fast_check_slots_q;
    // The registered fast request (accepted_addr_q and accepted_opcode_q,
    // loaded from it on its admission edge) against every slot, as
    // incoming_orders and matching_cmo compare i_d: its live, unhanded
    // predecessors of the same sector (or line, for a line-holding request)
    // and the live CMOs of its block, leaving out its own slot.
    wire late_line_zero = OffsetBits != 5 && coherence_pkg::holds_line(accepted_opcode_q);
    for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_late
      assign late_blocks[slot] = (work_address[slot] >> OffsetBits) ==
          (accepted_addr_q >> OffsetBits);
      assign late_orders[slot] = late_blocks[slot] && !slot_prefetch[slot] &&
          !fast_check_slots_q[slot] &&
          (OffsetBits == 5 || work_address[slot][5] == accepted_addr_q[5] || late_line_zero ||
           coherence_pkg::holds_line(request_opcode(work[slot])));
      assign late_cmo[slot] = live[slot] && late_blocks[slot] && !fast_check_slots_q[slot] &&
          coherence_pkg::is_cmo(request_opcode(work[slot]));
    end
    // A comparison of FastCompareBits block address bits with each live,
    // unhanded main slot, in groups of five registered on the admission
    // edge, is true for every request that orders the fast request (and
    // rarely for one that does not). While no group is set, the provisional
    // order taken on that edge (no predecessor, no CMO) is exact. With
    // FAST_TAG_LAUNCH the fast request is selected on its admission edge, and
    // a set group cancels the dispatch and the selection on the next cycle
    // (fast_cancel); without it the slot leaves the table's eligibility and
    // the waiting set for that cycle (fast_unsettled). Either way the request
    // then waits in the table with its exact order.
    localparam int unsigned FastCompareBits = ADDR_WIDTH - OffsetBits < 15 ?
        ADDR_WIDTH - OffsetBits : 15;
    localparam int unsigned FastGroupSize = 5;
    localparam int unsigned FastGroups = (MainSlots + FastGroupSize - 1) / FastGroupSize;
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    logic [MainSlots-1:0] fast_may_order;
    logic [FastGroups-1:0] fast_order_q;
    // The demand arbiter supplies the fast address late. Compare up to
    // three pairs per group. At most five results and the independent
    // slot qualification feed each potential order match.
    localparam int unsigned CompareGroups = (FastCompareBits + 2) / 3;
    for (genvar slot = 0; slot < MainSlots; slot++) begin : gen_may_order
`ifdef FROST_XILINX_PRIMS
      (* keep = "true" *)
`endif
      wire [CompareGroups-1:0] same;
`ifdef FROST_XILINX_PRIMS
      (* keep = "true" *)
`endif
      wire eligible;
      assign eligible = live[slot] && !handed_q[slot] && !slot_prefetch[slot];
      for (genvar part = 0; part < CompareGroups; part++) begin : gen_part
        localparam int unsigned Low = OffsetBits + 3 * part;
        localparam int unsigned Left = FastCompareBits - 3 * part;
        localparam int unsigned Width = Left < 3 ? Left : 3;
        assign same[part] = work_address[slot][Low+:Width] == fast_in.addr[Low+:Width];
      end
      assign fast_may_order[slot] = eligible && (&same);
    end
    for (genvar group_index = 0; group_index < FastGroups; group_index++) begin : gen_order
      localparam int unsigned Base = FastGroupSize * group_index;
      localparam int unsigned Width = MainSlots - Base < FastGroupSize ? MainSlots - Base :
          FastGroupSize;
      always_ff @(posedge i_clk) begin
        if (i_rst) fast_order_q[group_index] <= 1'b0;
        else fast_order_q[group_index] <= accept_fast && |fast_may_order[Base+:Width];
      end
    end
    assign fast_blocked = |fast_order_q;
    assign fast_cancel = FAST_TAG_LAUNCH && fast_blocked;
    assign fast_unsettled = FAST_TAG_LAUNCH ? '0 : fast_check_slots_q & {SLOTS{fast_blocked}};
`ifndef SYNTHESIS
    // The partial comparison covers the exact order. On the cycle after a
    // fast admission no work but the fast request dispatches, so its order
    // and no-fill marks, set on that cycle, precede every other dispatch.
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst && |fast_check_slots_q) begin
        if (!fast_blocked) assert (late_clear_if_hold && !(|late_cmo));
        if (accept_work) assert (fast_check_slots_q[work_slot_q]);
      end
    if (FAST_TAG_LAUNCH) begin : gen_cancel_check
      always_ff @(posedge i_clk)
        if (sim_reset_seen_q && !i_rst && fast_blocked)
          assert (work_selected_q && work_selected_slots_q == fast_check_slots_q);
    end
`endif
`ifndef SYNTHESIS
    // The fast port's contract: a legal non-prefetch demand (no DMAWrite)
    // that no live slot's identity matches, never beside an i_d request.
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst && i_fast_valid) begin
        assert (!i_d_valid);
        if (accept_fast) begin
          assert (coherence_pkg::legal_q(fast_in.q) &&
              coherence_pkg::legal_opcode(fast_in.q, fast_in.opcode) && fast_in.q.epoch == 1'b0 &&
              fast_in.q.src == 2'd0 && fast_in.addr[4:0] == 0 &&
              fast_in.opcode != coherence_pkg::DMAWrite);
          for (int slot = 0; slot < SLOTS; slot++)
          if (live[slot]) assert (work_identity[slot] != fast_in.q);
        end
      end
`endif
  end else begin : gen_no_fast_d
    assign fast_ok = 1'b0;
    assign accept_fast = 1'b0;
    assign fast_admit = '0;
    assign fast_check_slots = '0;
    assign late_blocks = '0;
    assign late_orders = '0;
    assign late_cmo = '0;
    assign fast_blocked = 1'b0;
    assign fast_cancel = 1'b0;
    assign fast_unsettled = '0;
  end
  assign o_fast_ready = fast_ok;

  // A request whose identity matches a live slot waits. Each slot compares
  // the nine identity bits in three-bit chunks, and the slot terms reduce
  // through kept nodes of at most six inputs, so the check is a fixed tree:
  // chunk compares, slot terms, nodes, then the duplicate.
  (* keep = "true" *) logic [SLOTS-1:0] duplicates;
  (* keep = "true" *) logic [SLOTS-1:0][2:0] identity_chunk_match;
  localparam int unsigned DuplicateNodes = (SLOTS + 5) / 6;
  (* keep = "true" *) logic [DuplicateNodes-1:0] duplicate_nodes;
  wire [8:0] incoming_identity = incoming.q;
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_duplicate
    for (genvar chunk = 0; chunk < 3; chunk++) begin : gen_chunk
      assign identity_chunk_match[slot][chunk] =
          work_identity[slot][3*chunk+:3] == incoming_identity[3*chunk+:3];
    end
    assign duplicates[slot] = live[slot] && &identity_chunk_match[slot];
  end
  for (genvar node = 0; node < DuplicateNodes; node++) begin : gen_duplicate_node
    localparam int unsigned Bits = SLOTS - 6 * node < 6 ? SLOTS - 6 * node : 6;
    assign duplicate_nodes[node] = |duplicates[6*node+:Bits];
  end
  assign duplicate = |duplicate_nodes;
  // An idle endpoint of the request's partition admits exactly the requests
  // that pass these checks, so D readiness takes them once from the request,
  // beside the free-slot summaries and the duplicate check, rather than
  // from each endpoint's readiness.
  wire request_q_legal = coherence_pkg::legal_q(incoming.q);
  wire request_opcode_legal = coherence_pkg::legal_opcode(incoming.q, incoming.opcode);
  wire request_legal = request_q_legal && request_opcode_legal && incoming.q.epoch == 1'b0 &&
      (incoming.q.src == 2'd0 || incoming.q.src >= 2'd2) && incoming.addr[4:0] == 0;
  assign o_d_ready = !i_fatal_stop && !duplicate && request_legal && free_slot;
  // Four parking groups per term leave room for selection and stop in
  // the final dispatch gate at the full completion-table geometry.
  for (genvar group_index = 0; group_index < DispatchGroups; group_index++) begin : gen_dispatch
    localparam int unsigned Base  = 4 * group_index;
    localparam int unsigned Width = ParkGroups - Base < 4 ? ParkGroups - Base : 4;
    assign work_group_unparked[group_index] = !(|work_parked_q[Base+:Width]);
  end
  assign o_work_valid = !i_fatal_stop && work_selected_q && (&work_group_unparked) &&
      !fast_cancel;
  if (D_DATA_LATE) begin : gen_work_data
    // A single header can be admitted per edge. Its data follows on i_d
    // one cycle later, even when the fast port supplies the next header.
    // The table reads one payload in four parts for dispatch. The parallel waiter
    // outputs still show the full endpoint records for standalone users.
    logic [SlotBits-1:0] accepted_slot_q;
    logic [SLOTS-1:0] idle_q, shared_q;
    logic [287:0] shared_data_q;
    coh_d_t selected;
    // Each doubleword and its byte mask choose between the same stored
    // row and early sample. Give each group a copy of the dispatch index
    // so its sample select drives only those 72 bits.
    localparam int unsigned Groups = (SLOTS + 3) / 4;
    wire [287:0] outgoing;
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *)
`endif
    logic [4*SlotBits-1:0] sample_slot_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) sample_slot_q <= '0;
      else if (work_slot_load) sample_slot_q <= {4{work_slot_in}};
    end
    for (genvar word = 0; word < 4; word++) begin : gen_sample_word
      wire [SlotBits-1:0] index = sample_slot_q[word*SlotBits+:SlotBits];
      // One logical row, partitioned so the read address and sample
      // selection both stay with the same 64 data and eight mask bits.
      (* ram_style = "distributed" *) logic [71:0] payload_q[1<<SlotBits];
      always_ff @(posedge i_clk) begin
        if (request_accepted_q)
          payload_q[accepted_slot_q] <= {incoming.mask[word*8+:8], incoming.wdata[word*64+:64]};
      end
      wire [71:0] stored = payload_q[index];
      logic use_sample;
      if (SLOTS <= 4) begin : gen_one_group
        assign use_sample = shared_q[index];
      end else begin : gen_groups
        (* keep = "true" *) logic [Groups-1:0] candidates;
        for (genvar g = 0; g < Groups; g++) begin : gen_group
          wire [3:0] flags = 4'(shared_q >> (4 * g));
          assign candidates[g] = flags[index[1:0]];
        end
        assign use_sample = candidates[index[SlotBits-1:2]];
      end
      assign outgoing[word*64+:64] = use_sample ? shared_data_q[word*64+:64] : stored[63:0];
      assign outgoing[256+word*8+:8] = use_sample ?
          shared_data_q[256+word*8+:8] : stored[71:64];
    end
`ifndef SYNTHESIS
    always @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst)
        p_sample_slot : assert (sample_slot_q == {4{work_slot_q}});
`endif
    always_ff @(posedge i_clk) begin
      accepted_slot_q <= FAST_D && !i_d_valid ? main_free_index : free_slot_index;
      // Endpoints sample data one edge after each idle cycle. For a slot
      // still idle on the sampling edge this is a common bus sample. For
      // a slot that took a header it is the indexed writes above. Preserve
      // even the early sample seen on a direct non-write dispatch.
      idle_q <= ~live;
      shared_q <= idle_q & ~live;
      shared_data_q <= {incoming.mask, incoming.wdata};
    end
    always_comb begin
      selected = work[work_slot_q];
      {selected.mask, selected.wdata} = outgoing;
    end
    assign o_work = selected;
  end else begin : gen_work_with_data
    assign o_work = work[work_slot_q];
  end
  assign o_work_tid = 6'(work_slot_q);
  assign o_work_buffer = work_buffer_q;
  assign o_work_counted = counted_q[work_slot_q];
  assign o_work_repinned = WAYS > 1 && repinned_q[work_slot_q];
  assign o_work_nofill = nofill_q[work_slot_q];
  if (FAST_TAG_LAUNCH) begin : gen_work_meta
    logic [ADDR_WIDTH-1:0] work_addr_q;
    logic work_error_q, work_prefetch_q, work_cmo_q, work_no_spec_q;
    // Decode each work position's flags beside the selector and select them
    // with one-hot work_position_selected rather than decoding work_pick.
    (* keep = "true" *) logic [WorkPositions-1:0] pos_cmo, pos_no_spec;
    logic [WorkPositions-1:0] pos_error, pos_prefetch;
    logic [ADDR_WIDTH-1:0] prefetch_pos_addr;
    logic [ADDR_WIDTH-1:0] pick_work_addr;
    logic pick_work_error, pick_work_prefetch, pick_work_cmo, pick_work_no_spec;
    if (PREFETCH_SLOTS != 0) begin : gen_prefetch_pos_addr
      assign prefetch_pos_addr = work_address[prefetch_work_slot_q];
    end else begin : gen_no_prefetch_pos_addr
      assign prefetch_pos_addr = '0;
    end
    for (genvar pos = 0; pos < WorkPositions; pos++) begin : gen_work_pos_meta
      if (PREFETCH_SLOTS != 0 && pos == MainSlots) begin : gen_prefetch_pos
        assign pos_error[pos] = wake_error_q[prefetch_work_slot_q];
        assign pos_prefetch[pos] = slot_prefetch[prefetch_work_slot_q];
        assign pos_cmo[pos] = coherence_pkg::is_cmo(request_opcode(work[prefetch_work_slot_q]));
        assign pos_no_spec[pos] = no_spec_opcode(request_opcode(work[prefetch_work_slot_q]));
      end else begin : gen_main_pos
        assign pos_error[pos] = wake_error_q[pos];
        assign pos_prefetch[pos] = slot_prefetch[pos];
        assign pos_cmo[pos] = coherence_pkg::is_cmo(request_opcode(work[pos]));
        assign pos_no_spec[pos] = no_spec_opcode(request_opcode(work[pos]));
      end
    end
    // Decode each source before selecting its header. A selected
    // table position excludes both incoming headers. Otherwise the
    // regular port takes precedence, as it does for presented.
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    wire take_fast_header;
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    wire other_cmo, other_no_spec;
    wire take_normal_header = !work_found && (!FAST_D || i_d_valid);
    assign take_fast_header = !work_found && FAST_D && !i_d_valid;
    assign other_cmo = |(work_position_selected & pos_cmo) ||
        (take_normal_header && coherence_pkg::is_cmo(incoming.opcode));
    assign other_no_spec = |(work_position_selected & pos_no_spec) ||
        (take_normal_header && no_spec_opcode(incoming.opcode));
    always_comb begin
      pick_work_addr = work_found ? '0 : presented.addr;
      for (int pos = 0; pos < WorkPositions; pos++)
      pick_work_addr |= {ADDR_WIDTH{work_position_selected[pos]}} &
          ((PREFETCH_SLOTS != 0 && pos == int'(MainSlots)) ? prefetch_pos_addr :
           work_address[pos < int'(MainSlots) ? pos : 0]);
      pick_work_error = |(work_position_selected & pos_error);
      pick_work_prefetch = |(work_position_selected & pos_prefetch);
      pick_work_cmo = other_cmo || (take_fast_header && coherence_pkg::is_cmo(fast_in.opcode));
      pick_work_no_spec = other_no_spec || (take_fast_header && no_spec_opcode(fast_in.opcode));
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        work_addr_q <= '0;
        work_error_q <= 1'b0;
        work_prefetch_q <= 1'b0;
        work_cmo_q <= 1'b0;
        work_no_spec_q <= 1'b0;
      end else if (!work_selected_q) begin
        work_addr_q <= pick_work_addr;
        work_error_q <= pick_work_error;
        work_prefetch_q <= pick_work_prefetch;
        work_cmo_q <= pick_work_cmo;
        work_no_spec_q <= pick_work_no_spec;
      end
    end
    assign o_work_error = work_error_q;
    assign o_work_addr = work_addr_q;
    assign o_work_prefetch = work_prefetch_q;
    assign o_work_cmo = work_cmo_q;
    assign o_work_no_spec = work_no_spec_q;
  end else begin : gen_no_work_meta
    assign o_work_error = wake_error_q[work_slot_q];
    assign o_work_addr = '0;
    assign o_work_prefetch = 1'b0;
    assign o_work_cmo = 1'b0;
    assign o_work_no_spec = 1'b0;
  end
  assign o_waiting_request = work;
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_waiting
    // A CMO needs its own way even on a hit. A younger reader parked on an
    // earlier fill would hold its seat while waiting for the CMO to finish.
    // Admit the reader to a seat once its predecessors clear.
    assign o_waiting[slot] = work_valid[slot] && !issued_q[slot] &&
        (!follows_cmo_q[slot] || pred_clear_q[slot]) && !parked_q[slot] && !ready_q[slot] &&
        !work_selected_slots_q[slot] && !fast_unsettled[slot];
  end
  // A presented result matches at most one slot, the one its tid names.
  // Each slot compares the result with its own tid, state, identity and
  // address, so acceptance does not wait for the tid to select a slot's
  // address; the slot matches reduce through kept nodes of at most six.
  assign result_slot = SlotBits'(result.tid);
  wire result_opcode_ok = result.opcode <= coherence_pkg::GrantMZero;
  localparam int unsigned ResultNodes = (SLOTS + 5) / 6;
  (* keep = "true" *) logic [SLOTS-1:0] result_addr_match, result_key_match, result_slot_match;
  (* keep = "true" *) logic [ResultNodes-1:0] result_nodes;
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_result_hit
    // The address comparison and the tid, state and identity comparison
    // form side by side and meet in one node.
    assign result_addr_match[slot] = result.addr == work_address[slot];
    assign result_key_match[slot] = result.tid == 6'(slot) && issued_q[slot] &&
        buffer_owned_q[slot] && !result_valid_q[slot] && result.q == work_identity[slot];
    assign result_slot_match[slot] = result_addr_match[slot] && result_key_match[slot];
    assign result_hit[slot] = result_slot_match[slot] && result_opcode_ok;
  end
  for (genvar node = 0; node < ResultNodes; node++) begin : gen_result_node
    localparam int unsigned Bits = SLOTS - 6 * node < 6 ? SLOTS - 6 * node : 6;
    assign result_nodes[node] = |result_slot_match[6*node+:Bits];
  end
  assign result_matches = result_opcode_ok && |result_nodes;
  assign o_result_ready = result_matches;
  // An engine's match, registered from the slot state and the dispatch: the
  // engine is dispatched this cycle, or some slot names the engine's buffer,
  // is issued, owns it and holds no result. An engine serves one slot from
  // its dispatch until its result is taken (an engine dispatched with a
  // known error offers on the next cycle, hence the dispatch term), and
  // offers nothing on the cycle after its result is taken (result_taken_q),
  // so the one-cycle lag of the clear never meets an offer; the result
  // carries that slot's identity, tid and address. The checks below hold
  // acceptance equal to the comparison.
  logic [RESULT_SLOTS-1:0] result_match_q, result_match_next;
  always_comb begin
    result_match_next = '0;
    for (int engine = 0; engine < int'(RESULT_SLOTS); engine++)
    if (accept_work && work_buffer_q == ResultBits'(engine)) result_match_next[engine] = 1'b1;
    for (int engine = 0; engine < int'(RESULT_SLOTS); engine++)
    for (int slot = 0; slot < int'(SLOTS); slot++)
    if (buffer_index_q[slot] == BufferBits'(engine) && issued_q[slot] && buffer_owned_q[slot] &&
        !result_valid_q[slot])
      result_match_next[engine] = 1'b1;
  end
  always_ff @(posedge i_clk) result_match_q <= i_rst ? '0 : result_match_next;
  assign o_result_match = result_match_q;
  // The slot an accepted result names (its tid, which acceptance makes a
  // live slot's) and the result's error; the engine buffers a presented or
  // offered result loads and an accepted one writes; and the accepted
  // result's buffer.
  logic [SLOTS-1:0] result_take_slot, result_take_error;
  logic [RESULT_SLOTS-1:0] buffer_load, buffer_written;
  logic [RESULT_SLOTS-1:0][ADDR_WIDTH+coherence_pkg::ChGBits-1:0] buffer_source;
  logic [BufferBits-1:0] result_buffer;
  // A result is accepted this cycle. With RESULT_BY_ENGINE, any engine's
  // offer: every offering engine's match is set (checked below), so the
  // presented result is taken whenever an engine offers.
  logic result_accepted;
  if (RESULT_BY_ENGINE) begin : gen_result_by_engine
    // Every offering engine's result is taken on its offer cycle (its offer,
    // its registered match and run), into its own buffer, so each slot's take
    // reads the offers and registers only, never a choice among the offers.
    // The choice (i_result_select) names only the presented result, which an
    // idle grant register loads directly; the other taken results wait ready
    // in their buffers.
    logic [RESULT_SLOTS-1:0] engine_error, engine_taken, engine_take_ok;
    assign engine_take_ok = result_match_q & {RESULT_SLOTS{!i_fatal_stop}};
    assign engine_taken = i_engine_offer & engine_take_ok;
    for (genvar engine = 0; engine < RESULT_SLOTS; engine++) begin : gen_engine_result
      coh_g_t offered;
      assign offered = i_engine_result[engine];
      assign engine_error[engine] = offered.error;
      assign buffer_source[engine] = i_engine_result[engine];
      assign buffer_load[engine] = i_engine_offer[engine] && !buffer_ready_q[engine];
      assign buffer_written[engine] = engine_taken[engine];
    end
    for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_result_take
      logic [RESULT_SLOTS-1:0] names_slot;
      for (genvar engine = 0; engine < RESULT_SLOTS; engine++) begin : gen_names
        coh_g_t offered;
        assign offered = i_engine_result[engine];
        assign names_slot[engine] = offered.tid == 6'(slot) && engine_take_ok[engine];
      end
      assign result_take_slot[slot] = |(i_engine_offer & names_slot);
      assign result_take_error[slot] = |(i_engine_offer & names_slot & engine_error);
    end
    // The presented result's buffer: its engine's (read only once a result
    // is accepted).
    always_comb begin
      result_buffer = '0;
      for (int engine = 0; engine < int'(RESULT_SLOTS); engine++)
      if (i_result_select[engine]) result_buffer |= BufferBits'(engine);
    end
    assign result_accepted = |i_engine_offer;
`ifndef SYNTHESIS
    // The per-engine view agrees with the presented result: some offer is
    // taken exactly when the presented result is, the presented result is a
    // taken engine's whose buffer its slot names, and every offering engine
    // is taken while running.
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst) begin
        assert (result_accepted == accept_result);
        if (!i_fatal_stop) assert (engine_taken == i_engine_offer);
        if (accept_result)
          assert ((engine_taken & (RESULT_SLOTS'(1) << buffer_index_q[result_slot])) != '0 &&
              i_engine_result[buffer_index_q[result_slot]] == i_result);
      end
`endif
  end else begin : gen_result_presented
    for (genvar engine = 0; engine < RESULT_SLOTS; engine++) begin : gen_engine_buffer
      assign buffer_source[engine] = i_result;
      assign buffer_load[engine] = i_result_valid && !buffer_ready_q[engine] &&
          buffer_index_q[result_slot] == BufferBits'(engine);
      assign buffer_written[engine] = accept_result &&
          buffer_index_q[result_slot] == BufferBits'(engine);
    end
    for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_result_take
      assign result_take_slot[slot] = accept_result && result_slot == SlotBits'(slot);
      assign result_take_error[slot] = result.error;
    end
    assign result_buffer = buffer_index_q[result_slot];
    assign result_accepted = accept_result;
  end
  // The selected grant's endpoint is in Work with a matching result, so the
  // grant register alone presents G. Every G consumer applies the same reset.
  assign o_g_valid = grant_selected_q;
  assign o_g = grant_q;
  // Each endpoint's C readiness is kept, and the readiness reduces through
  // kept nodes of at most six slots, so C acceptance has a fixed depth.
  localparam int unsigned CompletionNodes = (SLOTS + 5) / 6;
  (* keep = "true" *) logic [CompletionNodes-1:0] completion_nodes;
  (* keep = "true" *) logic c_ready_final;
  for (genvar node = 0; node < CompletionNodes; node++) begin : gen_completion_node
    localparam int unsigned Bits = SLOTS - 6 * node < 6 ? SLOTS - 6 * node : 6;
    assign completion_nodes[node] = |completion_ready[6*node+:Bits];
  end
  assign c_ready_final = |completion_nodes;
  assign o_c_ready = c_ready_final;

  // pred_clear_q[slot] holds predecessors_q[slot] == 0, registered from the
  // predecessors' next state, so eligibility reads one flag per slot.
  logic [SLOTS-1:0] incoming_sectors, incoming_blocks, incoming_orders;
  // A release fires for the arbiter's selected offering slot when the U
  // channel is ready. The clear flags are prepared for both outcomes, with
  // and without an accepted request, and the U ready selects last. The
  // candidate is kept, so U readiness meets each candidate directly.
  logic [SLOTS-1:0] release_selected;
  (* keep = "true" *)logic [SLOTS-1:0] release_candidate;
  (* keep = "true" *) logic [SLOTS-1:0] clear_if_hold, clear_if_release;
  (* keep = "true" *) logic accepted_clear_if_hold, accepted_clear_if_release;
  assign release_candidate = release_valid & release_selected;
  assign release_fire = release_candidate & {SLOTS{i_u_ready}};
  assign accepted_clear_if_hold = !(|(live & ~handed_q & incoming_orders));
  assign accepted_clear_if_release = !(|(live & ~handed_q & ~release_candidate & incoming_orders));
  // The same for the fast request admitted on the previous edge (FAST_D).
  assign late_clear_if_hold = !(|(live & ~handed_q & late_orders));
  assign late_clear_if_release = !(|(live & ~handed_q & ~release_candidate & late_orders));
  // Store the row before U acceptance and its released columns on the same
  // edge. Decode the effective predecessors from these registers. This
  // keeps U ready off every row's write path. The clear flags still take
  // U ready last on that edge, so eligibility sees the release immediately.
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_clear_choice
    assign predecessors_q[slot] = order_row_q[slot] & ~released_q;
    assign clear_if_hold[slot] = (predecessors_q[slot] & ~handed_q) == 0;
    assign clear_if_release[slot] = (predecessors_q[slot] & ~handed_q & ~release_candidate) == 0;
  end
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk)
    if (sim_reset_seen_q) begin
`endif
      assert (release_fire == (release_valid & release_ready));
    end
`endif
  // A GetMZero or a Zicbom request holds both sectors of its 64-byte line
  // (see the cache README, Line-scope cbo.zero and Zicbom write-back): it
  // orders behind, and ahead of, every request to either sector.
  wire incoming_line_zero = OffsetBits != 5 && coherence_pkg::holds_line(incoming.opcode);
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_work_eligible
    // A slot's L2 block matches the presented request's; the sector match
    // adds the sector bit of a 64-byte line, which a line-holding request
    // (GetMZero, Zicbom) leaves out.
    assign incoming_blocks[slot] = (work_address[slot] >> OffsetBits) ==
        (incoming.addr >> OffsetBits);
    assign matching_cmo[slot] = live[slot] && incoming_blocks[slot] && coherence_pkg::is_cmo(
        request_opcode(work[slot])
    );
    assign incoming_sectors[slot] = incoming_blocks[slot] &&
        (OffsetBits == 5 || work_address[slot][5] == incoming.addr[5] || incoming_line_zero ||
         coherence_pkg::holds_line(
        request_opcode(work[slot])
    ));
    // The slot orders the presented request: same sector, neither a prefetch.
    assign incoming_orders[slot] = incoming_sectors[slot] && !slot_prefetch[slot] &&
        !incoming_prefetch;
    assign work_eligible[slot] = work_valid[slot] && !issued_q[slot] && !parked_q[slot] &&
        pred_clear_q[slot] && !fast_unsettled[slot];
  end
  for (genvar position = 0; position < WorkPositions; position++) begin : gen_work_position
    if (PREFETCH_SLOTS != 0 && position == MainSlots) begin : gen_prefetch_position
      assign work_position_eligible[position] = prefetch_work_found_q;
      assign work_position_ready[position] = 1'b0;
    end else begin : gen_slot_position
      assign work_position_eligible[position] = work_eligible[position];
      assign work_position_ready[position] = ready_q[position];
    end
  end
  coherence_work_select #(
      .SLOTS(WorkPositions),
      .LAST_CODED(PREFETCH_SLOTS != 0),
      .CODE_BITS(SlotBits)
  ) work_selector (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
      .i_eligible(work_position_eligible),
      .i_ready(work_position_ready),
      .i_later(work_later_q),
      .i_last_code(prefetch_work_slot_q),
      .o_found(work_found),
      .o_pick(work_pick),
      .o_selected(work_position_selected)
  );
  // The ordinary positions are slot bits directly. Only the prefetch
  // position expands a code, which is registered before work selection.
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_work_pick_slots
    if (slot < MainSlots) begin : gen_main
      assign work_pick_slots[slot] = work_position_selected[slot];
    end else begin : gen_prefetch
      assign work_pick_slots[slot] = work_position_selected[MainSlots] &&
          prefetch_work_slot_q == SlotBits'(slot);
    end
  end
  // The selected slot's position in the rotation.
  assign work_position = PREFETCH_SLOTS != 0 && int'(work_slot_q) >= MainSlots ?
      SlotBits'(MainSlots) : work_slot_q;
  if (PREFETCH_SLOTS != 0) begin : gen_prefetch_work
    // The prefetch slots rotate among themselves: the first offered slot at
    // or after the one after the last prefetch dispatched. The home parks no
    // prefetch, so the offer reads registers only.
    logic [PREFETCH_SLOTS-1:0] offered, later_q, later, later_first, offered_first;
    logic [SlotBits-1:0] pick;
    for (genvar index = 0; index < PREFETCH_SLOTS; index++) begin : gen_offered
      assign offered[index] = work_eligible[MainSlots+index] &&
          !work_selected_slots_q[MainSlots+index];
    end
    assign later = offered & later_q;
    always_comb begin
      pick = '0;
      for (int index = 0; index < PREFETCH_SLOTS; index++) begin
        later_first[index]   = later[index];
        offered_first[index] = offered[index];
        for (int lower = 0; lower < index; lower++) begin
          if (later[lower]) later_first[index] = 1'b0;
          if (offered[lower]) offered_first[index] = 1'b0;
        end
      end
      for (int index = 0; index < PREFETCH_SLOTS; index++)
      if (|later ? later_first[index] : offered_first[index]) pick = SlotBits'(MainSlots + index);
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        prefetch_work_found_q <= 1'b0;
        prefetch_work_slot_q <= SlotBits'(MainSlots);
        later_q <= '1;
      end else begin
        prefetch_work_found_q <= |offered;
        prefetch_work_slot_q  <= pick;
        if (accept_work && int'(work_slot_q) >= MainSlots)
          for (int index = 0; index < PREFETCH_SLOTS; index++)
          later_q[index] <= int'(work_slot_q) == SLOTS - 1 || MainSlots + index > int'(work_slot_q);
      end
    end
`ifndef SYNTHESIS
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst && prefetch_work_found_q)
        assert (int'(prefetch_work_slot_q) >= MainSlots && int'(prefetch_work_slot_q) < SLOTS &&
            (work_eligible[prefetch_work_slot_q] ||
             (work_selected_q && work_slot_q == prefetch_work_slot_q)));
`endif
`ifdef FORMAL
    // Two prefetch slots offered, and the rotation prefers the second.
    if (PREFETCH_SLOTS > 1) begin : gen_rotation_cover
      always_ff @(posedge i_clk) if (!i_rst) cover (&offered[1:0] && !later_q[0] && later_q[1]);
    end
`endif
  end else begin : gen_no_prefetch_work
    assign prefetch_work_found_q = 1'b0;
    assign prefetch_work_slot_q  = '0;
  end
  // Grants rotate among the buffers holding ready results, the forward
  // buffer included: the lowest ready buffer at or after grant_next_q, else
  // the lowest ready buffer. The pick is one-hot and selects the buffer's
  // payload directly; the payload's tid is the slot.
  assign buffer_later = buffer_ready_q & buffer_later_q;
  always_comb begin
    for (int index = 0; index < Buffers; index++) begin
      buffer_later_first[index] = buffer_later[index];
      buffer_ready_first[index] = buffer_ready_q[index];
      for (int lower = 0; lower < index; lower++) begin
        if (buffer_later[lower]) buffer_later_first[index] = 1'b0;
        if (buffer_ready_q[lower]) buffer_ready_first[index] = 1'b0;
      end
    end
  end
  assign grant_after = |buffer_later;
  assign grant_found = |buffer_ready_q;
  assign o_image_select = grant_after ? buffer_later_first : buffer_ready_first;
  always_comb begin
    grant_zero = |(o_image_select & buffer_zero_q);
    grant_payload = '0;
    o_image_index = '0;
    for (int index = 0; index < Buffers; index++) begin
      grant_payload |= {(ADDR_WIDTH + coherence_pkg::ChGBits) {o_image_select[index]}} &
          buffer_q[index];
      if (o_image_select[index]) o_image_index |= BufferBits'(index);
    end
    grant_pick = SlotBits'(grant_payload.tid);
  end
  // The forwarded result. Like every buffered result it stores no data.
  coh_g_t forward_result;
  always_comb begin
    forward_result = i_forward;
    forward_result.data = '0;
    `FROST_COH_RVY_ONLY(forward_result.ctag = '0;)
  end

  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_endpoint
    assign work_identity[slot] = request_q(work[slot]);
    assign work_address[slot] = request_addr(work[slot]);
    assign slot_prefetch[slot] = PREFETCH_SLOTS != 0 ? PrefetchSlot[slot] :
        work_identity[slot][8:7] == 2'd3;
    coherence_home_endpoint #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .NUM_HARTS(1),
        .L2_NUM_MSHR(4),
        .TID(slot),
        .CLASS(PREFETCH_SLOTS == 0 ? 0 : PrefetchSlot[slot] ? 2 : 1),
        .D_DATA_LATE(D_DATA_LATE),
        // With the fast port, the table decides each admission (from i_d's
        // checks, or from the fast port's registered eligibility), so an
        // endpoint's own decode of the presented header stays off it.
        .EXTERNAL_ADMIT(FAST_D)
    ) endpoint (
        .i_clk,
        .i_rst,
        .i_epoch(1'b0),
        .i_d_valid(FAST_D ? (accept_request && free_slot_index == SlotBits'(slot)) ||
            fast_admit[slot] : i_d_valid && !i_fatal_stop && free_slot && !duplicate &&
            free_slot_index == SlotBits'(slot)),
        .o_d_ready(request_ready[slot]),
        .i_d(presented),
        .o_work_valid(work_valid[slot]),
        .o_work(work[slot]),
        .i_result_valid(grant_selected_q && grant_slot_q == SlotBits'(slot)),
        .o_result_ready(),
        .i_result(grant_q),
        .o_g_valid(grant_valid[slot]),
        // Only the selected endpoint sees a valid result; G readiness needs
        // no further qualification. The prefetcher takes every G addressed
        // to source 3 when it is presented, so a prefetch slot's grant
        // capture leaves G readiness out.
        .i_g_ready(PrefetchSlot[slot] ? 1'b1 : i_g_ready),
        .o_g(),
        .i_c_valid,
        .i_error_disposed(error_q[slot]),
        .o_c_ready(completion_ready[slot]),
        .i_c,
        .i_absorb_valid(1'b0),
        .o_absorb_ready(),
        .i_absorb('0),
        .i_cancel_valid(1'b0),
        .i_cancel('0),
        .o_u_valid(release_valid[slot]),
        .i_u_ready(release_ready[slot]),
        .o_u(releases[slot]),
        .o_live(live[slot]),
        .o_pending()
    );
  end

  coherence_d_arbiter #(
      .WIDTH(ADDR_WIDTH + coherence_pkg::ChUBits),
      .PORTS(SLOTS),
      // A selected endpoint holds SendU until this arbiter accepts U.
      .HOLD_VALID(1)
  ) release_arbiter (
      .i_clk,
      .i_rst,
      .i_valid(release_valid),
      .o_ready(release_ready),
      .i_payload(releases),
      .o_valid(o_u_valid),
      .o_selected(release_selected),
      .i_ready(i_u_ready),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(1'b0),
`endif
      .o_payload(o_u)
  );

  for (genvar buffer_idx = 0; buffer_idx < Buffers; buffer_idx++) begin : gen_buffer_lifetime
    logic allocated, retried, written;
    if (buffer_idx == ForwardBuffer) begin : gen_forward_buffer
      // A forward allocates the buffer and writes its result on one edge. A
      // forwarded slot holds a pin and a result, so it never retries.
      assign allocated = accept_forward;
      assign retried   = 1'b0;
      assign written   = accept_forward;
    end else begin : gen_engine_buffer
      assign allocated = accept_work && work_buffer_q == ResultBits'(buffer_idx);
      assign retried = i_retry_valid && int'(i_retry_tid) < SLOTS &&
          buffer_index_q[SlotBits'(i_retry_tid)] == BufferBits'(buffer_idx);
      assign written = buffer_written[buffer_idx];
    end
    // The selected grant's buffer is its slot's (buffer_index_q[grant_slot_q]).
    assign grant_buffer_held[buffer_idx] = grant_selected_q &&
        grant_buffer_q == BufferBits'(buffer_idx);
    assign buffer_live_hold[buffer_idx] = (buffer_live_q[buffer_idx] || allocated) && !retried;
    assign buffer_live_next[buffer_idx] = buffer_live_hold[buffer_idx] &&
        !(grant_buffer_held[buffer_idx] && i_g_ready);
    assign buffer_ready_hold[buffer_idx] = buffer_ready_q[buffer_idx] || written;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        buffer_live_q[buffer_idx]  <= 1'b0;
        buffer_ready_q[buffer_idx] <= 1'b0;
      end else begin
        buffer_live_q[buffer_idx] <= buffer_live_next[buffer_idx];
        buffer_ready_q[buffer_idx] <= buffer_ready_hold[buffer_idx] &&
            !(grant_buffer_held[buffer_idx] && i_g_ready);
      end
    end
  end
  // A slot's predecessors: an admitted request takes the live, unhanded
  // requests it orders behind; a handed or released predecessor leaves.
  // With FAST_D a free slot holds none.
  // READY lasts from a wake until the slot's dispatch or release. A DMA
  // request is handed at its result until its release. The issue, error,
  // wake error, count and pin flags also clear at the slot's release. A
  // forward issues and pins its slot as a dispatch and a hit decision do.
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_release_hold
    // pred_clear_q's next value for either outcome of this cycle's U
    // handshake, so i_u_ready, which arrives last, selects last.
    assign pred_clear_if_release[slot] = accept_request && free_slot_index == SlotBits'(slot) ?
        accepted_clear_if_release : FAST_D && !live[slot] ? 1'b1 :
        fast_check_slots[slot] ? late_clear_if_release : clear_if_release[slot];
    assign pred_clear_if_hold[slot] = accept_request && free_slot_index == SlotBits'(slot) ?
        accepted_clear_if_hold : FAST_D && !live[slot] ? 1'b1 :
        fast_check_slots[slot] ? late_clear_if_hold : clear_if_hold[slot];
    assign handed_hold[slot] = handed_q[slot] ||
        (result_take_slot[slot] && work_identity[slot][8:7] == 2'd2);
    for (genvar older = 0; older < SLOTS; older++) begin : gen_older
      assign predecessors_hold[slot][older] = accept_request &&
          free_slot_index == SlotBits'(slot) ?
          live[older] && !handed_q[older] && incoming_orders[older] :
          FAST_D && !live[slot] ? 1'b0 :
          fast_check_slots[slot] ? live[older] && !handed_q[older] && late_orders[older] :
          predecessors_q[slot][older] && !handed_q[older];
    end
    wire dispatched = accept_work && work_slot_q == SlotBits'(slot);
    wire retried = i_retry_valid && i_retry_tid == 6'(slot);
    wire counted = i_count_valid && i_count_tid == 6'(slot);
    wire pinned = i_pin_valid && i_pin_tid == 6'(slot);
    assign ready_hold[slot] = ready_q[slot] && !dispatched;
    assign issued_hold[slot] = (issued_q[slot] || dispatched || forwarded[slot]) && !retried;
    // A forwarded result carries no error.
    assign error_hold[slot] = forwarded[slot] ? 1'b0 :
        result_take_slot[slot] ? result_take_error[slot] : error_q[slot];
    // Wake, count and pin events take priority over release clearing.
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        ready_q[slot] <= 1'b0;
        issued_q[slot] <= 1'b0;
        error_q[slot] <= 1'b0;
        wake_error_q[slot] <= 1'b0;
        counted_q[slot] <= 1'b0;
        pin_valid_q[slot] <= 1'b0;
        follows_cmo_q[slot] <= 1'b0;
      end else begin
        if (accept_request && free_slot_index == SlotBits'(slot))
          follows_cmo_q[slot] <= |matching_cmo;
        else if (FAST_D && !live[slot]) follows_cmo_q[slot] <= 1'b0;
        else if (fast_check_slots[slot]) follows_cmo_q[slot] <= |late_cmo;
        ready_q[slot] <= i_wake[slot] || (ready_hold[slot] && !release_fire[slot]);
        issued_q[slot] <= issued_hold[slot] && !release_fire[slot];
        error_q[slot] <= error_hold[slot] && !release_fire[slot];
        wake_error_q[slot] <= i_wake[slot] ? i_wake_error[slot] :
            wake_error_q[slot] && !release_fire[slot];
        counted_q[slot] <= counted || (counted_q[slot] && !release_fire[slot]);
        pin_valid_q[slot] <= pinned || forwarded[slot] ||
            (pin_valid_q[slot] && !release_fire[slot]);
      end
    end
  end
  // A slot's result waits from its result until its G is taken; its buffer
  // is owned from its issue until that G or a retry. A forward brings the
  // result and the buffer together.
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_result_state
    assign result_valid_hold[slot] = result_valid_q[slot] ||
        result_take_slot[slot] || forwarded[slot];
    assign buffer_owned_hold[slot] = (buffer_owned_q[slot] ||
        (accept_work && work_slot_q == SlotBits'(slot)) || forwarded[slot]) &&
        !(i_retry_valid && i_retry_tid == 6'(slot));
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        result_valid_q[slot] <= 1'b0;
        buffer_owned_q[slot] <= 1'b0;
      end else begin
        result_valid_q[slot] <= result_valid_hold[slot] && !grant_taken[slot];
        buffer_owned_q[slot] <= buffer_owned_hold[slot] && !grant_taken[slot];
      end
    end
  end

  if (FAST_TAG_LAUNCH) begin : gen_fast_work_selected_slots
    (* keep = "true" *)logic direct_d_slots_pre;
    logic direct_d_select;
    assign direct_d_slots_pre = !work_selected_q && !work_found && free_buffer && i_d_valid &&
        !incoming_prefetch && !incoming_late_data;
    assign direct_d_select = direct_d_slots_pre && o_d_ready && accepted_clear_if_hold;
    wire [SLOTS-1:0] direct_d_slots = direct_d_select ? (SLOTS'(1) << free_slot_index) : '0;
    always_ff @(posedge i_clk) begin
      if (i_rst) work_selected_slots_q <= '0;
      else if (work_selected_q) begin
        if ((|work_parked_q) || (!i_fatal_stop && i_work_ready) || fast_cancel)
          work_selected_slots_q <= '0;
      end else
        work_selected_slots_q <= free_buffer ? (work_pick_slots | direct_d_slots | fast_admit) : '0;
    end
  end else begin : gen_base_work_selected_slots
    always_ff @(posedge i_clk) begin
      if (i_rst) work_selected_slots_q <= '0;
      else if (work_selected_q) begin
        if ((|work_parked_q) || (!i_fatal_stop && i_work_ready)) work_selected_slots_q <= '0;
      end else work_selected_slots_q <= free_buffer ? work_pick_slots : '0;
    end
  end

  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_parked_next
    wire retry = i_retry_valid && i_retry_tid == 6'(slot);
    wire selected = work_selected_q ? work_selected_slots_q[slot] : work_pick_slots[slot];
    // The table's arriving park event follows its priority qualifiers.
    assign park_enable[slot] = !forwarded[slot] && !retry && !i_wake[slot];
    assign park_prior[slot] = !forwarded[slot] &&
        (retry ? i_retry_park : (!i_wake[slot] && parked_q[slot]));
    assign parked_next[slot] = park_prior[slot] || (i_park[slot] && park_enable[slot]);
    // These qualifiers do not depend on the arriving park event.
    assign work_park_enable[slot] = selected && !forwarded[slot] && !retry && !i_wake[slot];
    assign work_park_prior[slot] = selected && !forwarded[slot] &&
        (retry ? i_retry_park : (!i_wake[slot] && parked_q[slot]));
  end
  for (genvar group_index = 0; group_index < ParkGroups; group_index++) begin : gen_work_park
    localparam int unsigned Base  = 2 * group_index;
    localparam int unsigned Width = SLOTS - Base < 2 ? SLOTS - Base : 2;
    (* keep = "true" *) wire prior;
    assign prior = |work_park_prior[Base+:Width];
    // Two qualified park inputs and the prior-state term fit together;
    // the slot-selection mux is outside the park event's capture path.
    always_ff @(posedge i_clk) begin
      if (i_rst) work_parked_q[group_index] <= 1'b0;
      else
        work_parked_q[group_index] <= prior ||
          |(i_park[Base+:Width] & work_park_enable[Base+:Width]);
    end
  end

  if (FAST_TAG_LAUNCH) begin : gen_fast_state
    // Factor the non-incoming terms of work_selected_q so o_d_ready and
    // accepted_clear_if_hold enter in one LUT.
    (* keep = "true" *) logic work_selected_stay, work_selected_from_table, direct_d_ready_pre;
    logic direct_d_select;
    assign work_selected_stay = work_selected_q && !parked_q[work_slot_q] && !accept_work &&
        !fast_cancel;
    assign work_selected_from_table = !work_selected_q && work_found && free_buffer;
    assign direct_d_ready_pre = !work_selected_q && !work_found && free_buffer && i_d_valid &&
        !incoming_prefetch && !incoming_late_data;
    assign direct_d_select = direct_d_ready_pre && o_d_ready && accepted_clear_if_hold;
    assign work_slot_load = work_selected_from_table || direct_d_select || accept_fast;
    assign work_slot_in = work_found ? work_pick : FAST_D && !i_d_valid ? main_free_index :
        free_slot_index;

    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        parked_q <= '0;
        nofill_q <= '0;
        work_buffer_q <= '0;
        work_selected_q <= 1'b0;
        work_slot_q <= '0;
        work_next_q <= '0;
        work_later_q <= '1;
        grant_selected_q <= 1'b0;
        grant_slot_q <= '0;
        grant_next_q <= '0;
        grant_buffer_q <= '0;
        buffer_later_q <= '1;
        buffer_zero_q <= '0;
        grant_q <= '0;
        pred_clear_q <= '1;
        handed_q <= '0;
        for (int slot = 0; slot < SLOTS; slot++) begin
          order_row_q[slot] <= '0;
          buffer_index_q[slot] <= '0;
          way_q[slot] <= '0;
        end
        for (int index = 0; index < Buffers; index++) buffer_q[index] <= '0;
      end else begin
        parked_q <= parked_next;
        work_selected_q <= work_selected_stay || work_selected_from_table ||
            (direct_d_ready_pre && o_d_ready && accepted_clear_if_hold) || accept_fast;
        // A fast request is admitted only while i_d presents nothing, into the
        // lowest free main slot.
        if (work_slot_load) begin
          work_slot_q   <= work_slot_in;
          work_buffer_q <= free_buffer_index;
        end
        if (accept_work) begin
          work_next_q <= work_position == SlotBits'(WorkPositions - 1) ? '0 : work_position + 1'b1;
          for (int position = 0; position < WorkPositions; position++)
          work_later_q[position] <= work_position == SlotBits'(WorkPositions - 1) ||
              position > int'(work_position);
          buffer_index_q[work_slot_q] <= BufferBits'(work_buffer_q);
        end
        // An engine's result goes to its slot's buffer, always an engine's.
        // The buffer loads a presented result (with RESULT_BY_ENGINE, its
        // engine's offer) whatever its slot match while it holds no ready
        // result: every reader waits for buffer_ready_q (a slot's
        // result_valid_q), so the last such load, the accepting edge's, is
        // the one read, and the enable leaves out the match.
        for (int index = 0; index < RESULT_SLOTS; index++) begin
          if (buffer_load[index]) begin
            buffer_q[index] <= buffered(buffer_source[index]);
            buffer_zero_q[index] <= zero_grant(buffer_source[index]);
          end
        end
        if (accept_forward) begin
          buffer_q[ForwardBuffer] <= forward_result;
          // A Zicbom request's forwarded GrantAck carries no data.
          buffer_zero_q[ForwardBuffer] <= forward_result.opcode == coherence_pkg::GrantAck;
        end
        // An idle grant register takes a ready buffer's grant, else an
        // accepted result. With RESULT_BY_ENGINE it loads on every idle cycle
        // (a ready buffer's grant, else the presented result) and the
        // acceptance only selects it, so the acceptance drives one register
        // rather than the grant's enables; the register is read only while
        // selected.
        if (!grant_selected_q && (RESULT_BY_ENGINE || grant_found || result_accepted)) begin
          grant_selected_q <= grant_found || result_accepted;
          grant_slot_q <= grant_found ? grant_pick : result_slot;
          grant_buffer_q <= grant_found ? o_image_index : result_buffer;
          grant_q <= grant_found ? grant_payload : result;
          grant_q.data <= grant_found ? (grant_zero ? 256'b0 : i_image_data) :
              (zero_grant(result) ? 256'b0 : result.data);
          `FROST_COH_RVY_ONLY(grant_q.ctag <= grant_found ?
              (!grant_zero && grant_takes_tags(grant_payload) ? i_image_ctag : 2'b00) :
              (grant_takes_tags(result) ? result.ctag : 2'b00);)
        end
        if (accept_grant) begin
          grant_selected_q <= 1'b0;
          grant_next_q <= grant_buffer_q == BufferBits'(Buffers - 1) ? '0 : grant_buffer_q + 1'b1;
          for (int index = 0; index < Buffers; index++)
          buffer_later_q[index] <= grant_buffer_q == BufferBits'(Buffers - 1) ||
              index > int'(grant_buffer_q);
        end
        handed_q <= handed_hold & ~release_fire;
        for (int slot = 0; slot < SLOTS; slot++) begin
          order_row_q[slot] <= predecessors_hold[slot];
          if (accept_request && free_slot_index == SlotBits'(slot))
            nofill_q[slot] <= incoming_prefetch && |(live & ~slot_prefetch & incoming_blocks);
          else if (accept_request && !incoming_prefetch && incoming_blocks[slot] && live[slot] &&
                   slot_prefetch[slot])
            nofill_q[slot] <= 1'b1;
          else if (FAST_D && !live[slot]) nofill_q[slot] <= 1'b0;
          // A live prefetch of the block of the fast request admitted on the
          // previous edge allocates no fill. No work is dispatched on the
          // cycle after a fast admission but the fast request itself.
          else if (|fast_check_slots && late_blocks[slot] && live[slot] && slot_prefetch[slot])
            nofill_q[slot] <= 1'b1;
          pred_clear_q[slot] <= i_u_ready ? pred_clear_if_release[slot] : pred_clear_if_hold[slot];
          if (i_pin_valid && i_pin_tid == 6'(slot)) way_q[slot] <= i_pin_way;
          if (forwarded[slot]) begin
            buffer_index_q[slot] <= BufferBits'(ForwardBuffer);
            way_q[slot] <= i_forward_way;
          end
        end
      end
    end
  end else begin : gen_base_state
    assign work_slot_load = !work_selected_q && work_found && free_buffer;
    assign work_slot_in   = work_pick;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        parked_q <= '0;
        nofill_q <= '0;
        work_buffer_q <= '0;
        work_selected_q <= 1'b0;
        work_slot_q <= '0;
        work_next_q <= '0;
        work_later_q <= '1;
        grant_selected_q <= 1'b0;
        grant_slot_q <= '0;
        grant_next_q <= '0;
        grant_buffer_q <= '0;
        buffer_later_q <= '1;
        buffer_zero_q <= '0;
        grant_q <= '0;
        pred_clear_q <= '1;
        handed_q <= '0;
        for (int slot = 0; slot < SLOTS; slot++) begin
          order_row_q[slot] <= '0;
          buffer_index_q[slot] <= '0;
          way_q[slot] <= '0;
        end
        for (int index = 0; index < Buffers; index++) buffer_q[index] <= '0;
      end else begin
        parked_q <= parked_next;
        if (work_slot_load) begin
          work_selected_q <= 1'b1;
          work_slot_q <= work_slot_in;
          work_buffer_q <= free_buffer_index;
        end
        if (work_selected_q && parked_q[work_slot_q]) work_selected_q <= 1'b0;
        if (accept_work) begin
          work_selected_q <= 1'b0;
          work_next_q <= work_position == SlotBits'(WorkPositions - 1) ? '0 : work_position + 1'b1;
          for (int position = 0; position < WorkPositions; position++)
          work_later_q[position] <= work_position == SlotBits'(WorkPositions - 1) ||
              position > int'(work_position);
          buffer_index_q[work_slot_q] <= BufferBits'(work_buffer_q);
        end
        // An engine's result goes to its slot's buffer, always an engine's.
        // The buffer loads a presented result (with RESULT_BY_ENGINE, its
        // engine's offer) whatever its slot match while it holds no ready
        // result: every reader waits for buffer_ready_q (a slot's
        // result_valid_q), so the last such load, the accepting edge's, is
        // the one read, and the enable leaves out the match.
        for (int index = 0; index < RESULT_SLOTS; index++) begin
          if (buffer_load[index]) begin
            buffer_q[index] <= buffered(buffer_source[index]);
            buffer_zero_q[index] <= zero_grant(buffer_source[index]);
          end
        end
        if (accept_forward) begin
          buffer_q[ForwardBuffer] <= forward_result;
          // A Zicbom request's forwarded GrantAck carries no data.
          buffer_zero_q[ForwardBuffer] <= forward_result.opcode == coherence_pkg::GrantAck;
        end
        // An idle grant register takes a ready buffer's grant, else an
        // accepted result. With RESULT_BY_ENGINE it loads on every idle cycle
        // (a ready buffer's grant, else the presented result) and the
        // acceptance only selects it, so the acceptance drives one register
        // rather than the grant's enables; the register is read only while
        // selected.
        if (!grant_selected_q && (RESULT_BY_ENGINE || grant_found || result_accepted)) begin
          grant_selected_q <= grant_found || result_accepted;
          grant_slot_q <= grant_found ? grant_pick : result_slot;
          grant_buffer_q <= grant_found ? o_image_index : result_buffer;
          grant_q <= grant_found ? grant_payload : result;
          grant_q.data <= grant_found ? (grant_zero ? 256'b0 : i_image_data) :
              (zero_grant(result) ? 256'b0 : result.data);
          `FROST_COH_RVY_ONLY(grant_q.ctag <= grant_found ?
              (!grant_zero && grant_takes_tags(grant_payload) ? i_image_ctag : 2'b00) :
              (grant_takes_tags(result) ? result.ctag : 2'b00);)
        end
        if (accept_grant) begin
          grant_selected_q <= 1'b0;
          grant_next_q <= grant_buffer_q == BufferBits'(Buffers - 1) ? '0 : grant_buffer_q + 1'b1;
          for (int index = 0; index < Buffers; index++)
          buffer_later_q[index] <= grant_buffer_q == BufferBits'(Buffers - 1) ||
              index > int'(grant_buffer_q);
        end
        handed_q <= handed_hold & ~release_fire;
        for (int slot = 0; slot < SLOTS; slot++) begin
          order_row_q[slot] <= predecessors_hold[slot];
          if (accept_request && free_slot_index == SlotBits'(slot))
            nofill_q[slot] <= incoming_prefetch && |(live & ~slot_prefetch & incoming_blocks);
          else if (accept_request && !incoming_prefetch && incoming_blocks[slot] && live[slot] &&
                   slot_prefetch[slot])
            nofill_q[slot] <= 1'b1;
          else if (FAST_D && !live[slot]) nofill_q[slot] <= 1'b0;
          // A live prefetch of the block of the fast request admitted on the
          // previous edge allocates no fill. No work is dispatched on the
          // cycle after a fast admission but the fast request itself.
          else if (|fast_check_slots && late_blocks[slot] && live[slot] && slot_prefetch[slot])
            nofill_q[slot] <= 1'b1;
          pred_clear_q[slot] <= i_u_ready ? pred_clear_if_release[slot] : pred_clear_if_hold[slot];
          if (i_pin_valid && i_pin_tid == 6'(slot)) way_q[slot] <= i_pin_way;
          if (forwarded[slot]) begin
            buffer_index_q[slot] <= BufferBits'(ForwardBuffer);
            way_q[slot] <= i_forward_way;
          end
        end
      end
    end
  end

  if (SLOTS < 1 || SLOTS > coherence_pkg::completion_count(
          1
      ) || RESULT_SLOTS < 1 || RESULT_SLOTS > SLOTS || Sets < 2 || PREFETCH_SLOTS >
          coherence_pkg::PrefetchIds || PREFETCH_SLOTS >= SLOTS ||
          (FAST_D && !D_DATA_LATE)) begin : gen_invalid
    initial $fatal(1, "coherence_home_completions: invalid capacity");
  end
`ifndef SYNTHESIS
  logic [Buffers-1:0] reference_buffer_live;
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    reference_buffer_live = buffer_live_q;
    if (accept_work) reference_buffer_live[BufferBits'(work_buffer_q)] = 1'b1;
    if (accept_forward) reference_buffer_live[ForwardBuffer] = 1'b1;
    if (accept_grant) reference_buffer_live[buffer_index_q[grant_slot_q]] = 1'b0;
    for (int slot = 0; slot < SLOTS; slot++)
    if (i_retry_valid && i_retry_tid == 6'(slot))
      reference_buffer_live[buffer_index_q[slot]] = 1'b0;
    if (sim_reset_seen_q && !i_rst) assert (buffer_live_next == reference_buffer_live);
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && (!FAST_D || i_d_valid))
      assert (o_d_ready == (!i_fatal_stop && free_slot && !duplicate &&
          request_ready[free_slot_index]));
  end
  // Prefetch slots: the partition holds, a prefetch's flag is set whenever a
  // non-prefetch request for its block is live, and the slot's G is taken
  // exactly when the table accepts it.
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      assert (|grant_taken == accept_grant);
      for (int slot = 0; slot < SLOTS; slot++) begin
        // A live slot holds the legal request it admitted.
        if (live[slot]) begin
          assert (coherence_pkg::legal_opcode(
              work_identity[slot], work[slot][ADDR_WIDTH+coherence_pkg::ChDBits-1-:4]
          ));
          assert (work_address[slot][4:0] == 0);
        end
        if (PREFETCH_SLOTS != 0 && live[slot])
          assert (PrefetchSlot[slot] == (work_identity[slot][8:7] == 2'd3));
        if (nofill_q[slot] && live[slot]) assert (slot_prefetch[slot]);
        // The pairwise check compares every two slots' blocks; the proof runs
        // it in a task of its own with the addresses in a small window.
`ifndef FORMAL
        `define COMPLETIONS_PAIR_CHECK
`elsif COHERENCE_COMPLETIONS_PAIRS
        `define COMPLETIONS_PAIR_CHECK
`endif
`ifdef COMPLETIONS_PAIR_CHECK
        // A fast request admitted on the previous edge sets its no-fill marks
        // on this edge (FAST_D).
        for (int other = 0; other < SLOTS; other++)
        if (live[slot] && slot_prefetch[slot] && live[other] && !slot_prefetch[other] &&
            !fast_check_slots[other] &&
            (work_address[slot] >> OffsetBits) == (work_address[other] >> OffsetBits))
          assert (nofill_q[slot]);
        `undef COMPLETIONS_PAIR_CHECK
`endif
      end
    end
  end
`ifdef FORMAL
  // The consumer's side of PREFETCH_SLOTS: a prefetch slot's G is accepted
  // when presented.
  always_comb
    if (!i_rst && PREFETCH_SLOTS != 0 && o_g_valid && PrefetchSlot[grant_slot_q])
      assume (i_g_ready);
`else
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && PREFETCH_SLOTS != 0 && o_g_valid &&
        PrefetchSlot[grant_slot_q])
      assert (i_g_ready);
`endif
`ifndef FORMAL
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      assert ((repinned_q & ~live) == '0);
      assert ((repinned_q & ~counted_q) == '0);
    end

  // Simulation checks both put masks against direct comparisons. The proof
  // leaves this check out: its engine does not close the address relation.
  logic [ADDR_WIDTH-1:0] reference_put_addr_q;
  logic reference_put_valid_q;
  logic [SLOTS-1:0] reference_put_conflicts;
  always_ff @(posedge i_clk) begin
    reference_put_addr_q  <= i_next_put_addr;
    reference_put_valid_q <= !i_rst;
    if (sim_reset_seen_q && !i_rst && reference_put_valid_q) begin
      assert (o_put_busy == (|reference_put_conflicts));
      assert (o_put_issued == (|(reference_put_conflicts & issued_q)));
    end
  end
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_reference_put_conflict
    assign reference_put_conflicts[slot] = live[slot] && !slot_prefetch[slot] &&
        (work_address[slot] >> 5) == (reference_put_addr_q >> 5);
  end
`endif
  logic [SetBits-1:0] reference_query_set_q;
  logic [WAYS-1:0] reference_exclude;
  always_comb begin
    reference_exclude = '0;
    for (int slot = 0; slot < SLOTS; slot++)
    if (pin_valid_q[slot] && l2_set(work_address[slot]) == l2_set(i_query_addr))
      reference_exclude[way_q[slot]] = 1'b1;
  end
  always_ff @(posedge i_clk) begin
    reference_query_set_q <= l2_set(i_query_addr);
    if (sim_reset_seen_q && !i_rst && reference_query_set_q == l2_set(i_query_addr))
      assert (o_exclude == reference_exclude);
`ifdef COHERENCE_HOME_CONTROL
    if (!i_rst && i_query_held) assert (o_exclude == reference_exclude);
`endif
  end
  // The buffers holding ready results, and the first of them at or after
  // grant_next_q in circular order.
  logic [Buffers-1:0] reference_buffer_ready;
  logic [BufferBits-1:0] reference_grant_buffer;
  always_comb begin
    reference_buffer_ready = '0;
    for (int slot = 0; slot < SLOTS; slot++)
    if (result_valid_q[slot] && buffer_owned_q[slot])
      reference_buffer_ready[buffer_index_q[slot]] = 1'b1;
    reference_grant_buffer = '0;
    for (int offset = Buffers - 1; offset >= 0; offset--)
    if (buffer_ready_q[(int'(grant_next_q)+offset)%Buffers])
      reference_grant_buffer = BufferBits'((int'(grant_next_q) + offset) % Buffers);
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      for (int slot = 0; slot < SLOTS; slot++) begin
        assert (pred_clear_q[slot] == (predecessors_q[slot] == 0));
        // Only a live DMA request hands its sector to younger requests early,
        // and a prefetch has no predecessor and is no one's.
        if (handed_q[slot]) assert (live[slot] && work_identity[slot][8:7] == 2'd2);
        if (slot_prefetch[slot] && live[slot]) assert (predecessors_q[slot] == 0);
        for (int other = 0; other < SLOTS; other++)
        if (slot_prefetch[other] && live[other]) assert (!predecessors_q[slot][other]);
      end
      if (accept_result) assert (result_hit == SLOTS'(1) << result_slot);
      // The registered match of the offering engine equals the offered
      // result's comparison with the slot table.
      if (i_result_valid) p_result_take_match : assert (i_result_take == result_matches);
      for (int slot = 0; slot < SLOTS; slot++)
      assert (result_hit[slot] == (result.tid == 6'(slot) && issued_q[slot] &&
          buffer_owned_q[slot] && !result_valid_q[slot] &&
          result.opcode <= coherence_pkg::GrantMZero && result.q == work_identity[slot] &&
          result.addr == work_address[slot]));
      assert (int'(grant_next_q) < Buffers && int'(work_next_q) < WorkPositions);
      for (int position = 0; position < WorkPositions; position++)
      assert (work_later_q[position] == (position >= int'(work_next_q)));
      // The selector picks an eligible slot.
      if (!work_selected_q && work_found && free_buffer)
        assert (int'(work_pick) < SLOTS && work_eligible[work_pick]);
      // A ready buffer holds the result of the slot that owns it.
      for (int index = 0; index < Buffers; index++) begin
        assert (buffer_later_q[index] == (index >= int'(grant_next_q)));
        assert (buffer_ready_q[index] == reference_buffer_ready[index]);
        // Without FROST_RVY the error flag is the buffered result's bit 0, read
        // as before RVY so that build is unchanged; with it the tags follow.
        if (buffer_ready_q[index])
`ifdef FROST_RVY
          assert (buffer_zero_q[index] == (grant_error(buffer_q[index]) || grant_opcode(
              buffer_q[index]
          ) == coherence_pkg::GrantAck));
`else
          assert (buffer_zero_q[index] == (buffer_q[index][0] || grant_opcode(
              buffer_q[index]
          ) == coherence_pkg::GrantAck));
`endif
      end
      assert (grant_found == (|result_valid_q));
      if (grant_found) begin
        assert (o_image_select == Buffers'(1) << reference_grant_buffer);
        assert (o_image_index == reference_grant_buffer);
        assert (grant_payload == buffer_q[reference_grant_buffer]);
        assert (int'(grant_pick) < SLOTS && result_valid_q[grant_pick] &&
            buffer_index_q[grant_pick] == reference_grant_buffer);
        assert (grant_zero == (error_q[grant_pick] || grant_opcode(
            buffer_q[reference_grant_buffer]
        ) == coherence_pkg::GrantAck));
      end else begin
        assert (o_image_select == '0);
      end
      if (grant_selected_q) assert (buffer_index_q[grant_slot_q] == grant_buffer_q);
      assert ($onehot0(grant_valid));
      assert (o_g_valid == (|grant_valid));
      assert (grant_valid == grant_slot_held);
      if (grant_selected_q) begin
        assert (grant_q.opcode <= coherence_pkg::GrantMZero);
        assert (grant_q.q == work_identity[grant_slot_q]);
        assert (grant_q.tid == 6'(grant_slot_q));
        assert (grant_q.addr == work_address[grant_slot_q]);
        assert (grant_q.error == error_q[grant_slot_q]);
      end
      assert ($onehot0(completion_ready));
      assert ($countones(buffer_live_q) == $countones(buffer_owned_q));
      if (accept_work) begin
        assert (predecessors_q[work_slot_q] == 0);
        assert (!buffer_live_q[BufferBits'(work_buffer_q)] && !parked_q[work_slot_q]);
        assert (int'(work_buffer_q) < RESULT_SLOTS);
      end
      assert (work_selected_slots_q == (work_selected_q ? SLOTS'(1) << work_slot_q : '0));
      if (work_selected_q) begin
        assert (work_parked_q == (ParkGroups'(parked_q[work_slot_q]) << (work_slot_q >> 1)));
        if (FAST_TAG_LAUNCH) begin
          assert (predecessors_q[work_slot_q] == 0);
          assert (o_work_addr == work_address[work_slot_q]);
          assert (o_work_error == wake_error_q[work_slot_q]);
          assert (o_work_prefetch == slot_prefetch[work_slot_q]);
          assert (o_work_cmo == coherence_pkg::is_cmo(request_opcode(work[work_slot_q])));
          assert (o_work_no_spec == no_spec_opcode(request_opcode(work[work_slot_q])));
        end
      end
      // A forward names one parked GetS, LoadReserved, GetM or Zicbom
      // request that holds no buffer, pin or result and has no other event
      // on the edge; the slot
      // that owns the forward buffer holds its pin and has no engine.
      if (i_forward_valid) begin
        assert ($onehot(i_forward_slots) && int'(i_forward_way) < WAYS);
        for (int slot = 0; slot < SLOTS; slot++)
        if (i_forward_slots[slot]) begin
          assert (work_valid[slot] && parked_q[slot] && !issued_q[slot] && !ready_q[slot]);
          assert (!buffer_owned_q[slot] && !result_valid_q[slot] && !pin_valid_q[slot]);
          assert (!slot_prefetch[slot] && !wake_error_q[slot] && predecessors_q[slot] == 0);
          assert (request_opcode(
              work[slot]
          ) == coherence_pkg::GetS || request_opcode(
              work[slot]
          ) == coherence_pkg::LoadReserved || coherence_pkg::is_getm(
              request_opcode(work[slot])
          ) || coherence_pkg::is_cmo(
              request_opcode(work[slot])
          ));
          assert (!i_wake[slot] && !i_park[slot]);
          assert (!(work_selected_q && work_slot_q == SlotBits'(slot)));
          assert (forward_result.q == work_identity[slot] && forward_result.tid == 6'(slot) &&
              forward_result.addr == work_address[slot] && !forward_result.error);
          assert (forward_result.opcode == (coherence_pkg::is_cmo(
              request_opcode(work[slot])
          ) ? coherence_pkg::GrantAck : request_opcode(
              work[slot]
          ) == coherence_pkg::GetMZero ? (LINE_BYTES == 64 ? coherence_pkg::GrantMZero :
                                          coherence_pkg::GrantM) : request_opcode(
              work[slot]
          ) == coherence_pkg::GetM ? coherence_pkg::GrantM : coherence_pkg::GrantS));
        end
      end
      // An engine's result never targets the forward buffer.
      if (accept_result) assert (int'(buffer_index_q[result_slot]) < RESULT_SLOTS);
      for (int slot = 0; slot < SLOTS; slot++)
      if (buffer_owned_q[slot] && buffer_index_q[slot] == BufferBits'(ForwardBuffer))
        assert (pin_valid_q[slot]);
      for (int slot = 0; slot < SLOTS; slot++) begin
        assert (!predecessors_q[slot][slot]);
        for (int older = 0; older < SLOTS; older++)
        if (predecessors_q[slot][older] && coherence_pkg::is_cmo(request_opcode(work[older])))
          assert (!o_waiting[slot]);
        if (i_park[slot]) assert (o_waiting[slot]);
        if (i_wake[slot]) assert (parked_q[slot]);
        if (parked_q[slot]) assert (work_valid[slot] && !issued_q[slot]);
        assert ((predecessors_q[slot] & ~live) == 0);
        if (buffer_owned_q[slot]) begin
          assert (issued_q[slot] && work_valid[slot]);
          assert (buffer_live_q[buffer_index_q[slot]]);
          for (int other = slot + 1; other < SLOTS; other++)
          if (buffer_owned_q[other]) assert (buffer_index_q[slot] != buffer_index_q[other]);
        end
        if (result_valid_q[slot]) begin
          assert (grant_opcode(buffer_q[buffer_index_q[slot]]) <= coherence_pkg::GrantMZero);
          assert (buffer_owned_q[slot] && work_valid[slot]);
          assert (result_identity(
              buffer_q[buffer_index_q[slot]]
          ) == {work_identity[slot], 6'(slot), work_address[slot], error_q[slot]});
        end
        if (pin_valid_q[slot]) assert (issued_q[slot] && live[slot]);
        if (release_fire[slot]) assert (!buffer_owned_q[slot]);
        if (i_retry_valid && i_retry_tid == 6'(slot))
          assert (issued_q[slot] && buffer_owned_q[slot] && !pin_valid_q[slot] &&
              !result_valid_q[slot] && int'(buffer_index_q[slot]) < RESULT_SLOTS);
        if (i_pin_valid && i_pin_tid == 6'(slot))
          assert (issued_q[slot] && buffer_owned_q[slot] && !result_valid_q[slot] &&
              !pin_valid_q[slot] && int'(i_pin_way) < WAYS);
      end
    end
  end
`endif
`ifdef COHERENCE_HOME_CONTROL
  // Whenever an engine offers a result, its registered match equals the
  // offered result's comparison with the slot table (what the slot match
  // would accept), so the handshake on the match takes exactly the results
  // the comparison takes.
  for (genvar engine = 0; engine < RESULT_SLOTS; engine++) begin : gen_f_engine_match
    coh_g_t f_offer;
    assign f_offer = i_f_engine_result[engine];
    wire [SlotBits-1:0] f_offer_slot = SlotBits'(f_offer.tid);
    wire f_offer_matches = f_offer.opcode <= coherence_pkg::GrantMZero &&
        int'(f_offer.tid) < SLOTS && issued_q[f_offer_slot] && buffer_owned_q[f_offer_slot] &&
        !result_valid_q[f_offer_slot] && f_offer.q == work_identity[f_offer_slot] &&
        f_offer.addr == work_address[f_offer_slot];
    always_ff @(posedge i_clk)
      if (!i_rst && i_f_engine_offer[engine])
        assert (result_match_q[engine] == f_offer_matches);
    // A busy engine's result names its slot: the slot's identity, tid and
    // address, loaded from the slot's demand at dispatch.
    always_ff @(posedge i_clk)
      if (!i_rst && i_engine_busy[engine]) begin
        assert (f_offer.tid == i_engine_tid[engine]);
        assert (f_offer.addr == i_engine_addr[engine]);
        assert (f_offer.q == work_identity[SlotBits'(i_engine_tid[engine])]);
      end
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      assert ((ready_q & ~live) == 0 && (wake_error_q & ~live) == 0);
      // The home never parks or wakes a prefetch.
      for (int slot = 0; slot < SLOTS; slot++)
      if (live[slot] && work_identity[slot][8:7] == 2'd3) begin
        assert (!parked_q[slot] && !wake_error_q[slot] && !ready_q[slot]);
        assert (!i_park[slot]);
      end
      assert (int'(work_slot_q) < SLOTS && int'(work_buffer_q) < RESULT_SLOTS);
      assert ((i_fill_waiting & ~parked_q) == 0);
      assert ((i_fill_seated & (~work_valid | pin_valid_q | result_valid_q)) == 0);
      assert ((i_fill_seated & wake_error_q) == 0);
      assert ((wake_error_q & ~(ready_q | issued_q)) == 0);
      // A fill's pending primary is a parked GetS, LoadReserved, GetM or
      // Zicbom request that holds no buffer, pin or result, and only a
      // pending primary forwards.
      assert ((i_fill_primary & (~work_valid | ~parked_q | issued_q | ready_q | buffer_owned_q |
          result_valid_q | pin_valid_q | wake_error_q | slot_prefetch)) == 0);
      // A primary was dispatched before it parked, so no earlier request of
      // its sector remains.
      assert ((issued_q & ~live) == 0 && (issued_q & ready_q) == 0);
      for (int slot = 0; slot < SLOTS; slot++)
      if (issued_q[slot]) assert (predecessors_q[slot] == 0);
      for (int slot = 0; slot < SLOTS; slot++)
      if (i_fill_primary[slot]) begin
        assert (request_opcode(
            work[slot]
        ) == coherence_pkg::GetS || request_opcode(
            work[slot]
        ) == coherence_pkg::LoadReserved || coherence_pkg::is_getm(
            request_opcode(work[slot])
        ) || coherence_pkg::is_cmo(
            request_opcode(work[slot])
        ));
        assert (predecessors_q[slot] == 0);
      end
      if (i_forward_valid) assert ((i_forward_slots & ~i_fill_primary) == 0);
      if (grant_selected_q) assert (result_valid_q[grant_slot_q] && buffer_owned_q[grant_slot_q]);
      if (work_selected_q) begin
        assert (work_valid[work_slot_q] && !issued_q[work_slot_q]);
        assert (!buffer_owned_q[work_slot_q]);
        assert (!buffer_live_q[BufferBits'(work_buffer_q)]);
      end
      for (int engine = 0; engine < RESULT_SLOTS; engine++) begin
        if (i_engine_busy[engine]) begin
          assert (int'(i_engine_tid[engine]) < SLOTS);
          assert (issued_q[SlotBits'(i_engine_tid[engine])]);
          assert (buffer_owned_q[SlotBits'(i_engine_tid[engine])]);
          assert (!result_valid_q[SlotBits'(i_engine_tid[engine])]);
          if (i_engine_unpinned[engine]) assert (!pin_valid_q[SlotBits'(i_engine_tid[engine])]);
          if (i_engine_pinned[engine]) assert (pin_valid_q[SlotBits'(i_engine_tid[engine])]);
          assert (i_engine_initial_error[engine] == wake_error_q[SlotBits'(i_engine_tid[engine])]);
          assert (buffer_index_q[SlotBits'(i_engine_tid[engine])] == BufferBits'(engine));
          assert (work_address[SlotBits'(i_engine_tid[engine])] == i_engine_addr[engine]);
          // A busy engine was dispatched on the previous cycle or served the
          // same slot then, so its registered match is set.
          assert (result_match_q[engine]);
        end
      end
    end
  end

`ifdef COHERENCE_HOME_MIXED_COVER
logic mixed69;
logic [SlotBits-1:0] fslot69, eslot69;
logic [WayBits-1:0] fway69;
logic [BufferBits-1:0] ebuf69;
always @(posedge i_clk) begin
  if (i_rst) mixed69 <= 0;
  else begin
    mixed69 <= RESULT_BY_ENGINE && !i_fatal_stop && accept_forward && accept_result &&
        int'(forward_result.tid) < SLOTS && int'(result.tid) < SLOTS &&
        forward_result.tid != result.tid && forward_result.q != result.q &&
        i_forward_slots == (SLOTS'(1) << forward_result.tid) &&
        (|(i_forward_slots & i_fill_primary)) && !i_forward_slots[result_slot] &&
        (|(i_result_select & i_engine_offer & result_match_q)) &&
        result_take_slot[result_slot] && (|(buffer_written & i_result_select));
    fslot69 <= SlotBits'(forward_result.tid);
    eslot69 <= result_slot;
    fway69 <= i_forward_way;
    ebuf69 <= result_buffer;
    c_mixed69: cover (mixed69 && !i_fatal_stop &&
        live[fslot69] && live[eslot69] && !parked_q[fslot69] &&
        pin_valid_q[fslot69] && way_q[fslot69] == fway69 &&
        result_valid_q[fslot69] && result_valid_q[eslot69] &&
        buffer_owned_q[fslot69] && buffer_owned_q[eslot69] &&
        buffer_index_q[fslot69] == BufferBits'(ForwardBuffer) &&
        buffer_index_q[eslot69] == ebuf69 && int'(ebuf69) < RESULT_SLOTS &&
        buffer_ready_q[ForwardBuffer] && buffer_ready_q[ebuf69]);
  end
end
`endif
`else
`ifdef FORMAL
  logic f_past_valid = 1'b0;
  logic [SLOTS-1:0] f_granted_q;
  coh_d_t f_work_out;
  assign f_work_out = o_work;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    // The home's contract: it takes a presented result exactly when the
    // offering engine's registered match is set, which equals the result's
    // comparison with the slot table (proved in the home control tasks).
    if (!i_rst && i_result_valid) assume (i_result_take == result_matches);
    if (i_rst) f_granted_q <= '0;
    else begin
      for (int slot = 0; slot < SLOTS; slot++) begin
        if (accept_request && free_slot_index == SlotBits'(slot)) f_granted_q[slot] <= 0;
        if (accept_grant && grant_slot_q == SlotBits'(slot)) f_granted_q[slot] <= 1;
        if (release_fire[slot]) f_granted_q[slot] <= 0;
      end
    end
    if (!i_rst) begin
`ifdef COHERENCE_COMPLETIONS_PAIRS
      // Four blocks in two sets cover every block relation of the slots.
      if (i_d_valid) assume (incoming.addr[ADDR_WIDTH-1:8] == '0);
`endif
      if (i_count_valid) begin
        assume (int'(i_count_tid) < SLOTS);
        assume (issued_q[SlotBits'(i_count_tid)]);
      end
      assume ((i_park & ~o_waiting) == 0);
      assume ((i_wake & ~parked_q) == 0);
      assume ((i_park & i_wake) == 0);
      // The home parks no prefetch (its composed proof asserts this), so a
      // prefetch is never READY.
      assume ((i_park & slot_prefetch & live) == 0);
      if (i_pin_valid) begin
        assume (int'(i_pin_tid) < SLOTS && int'(i_pin_way) < WAYS);
        assume (issued_q[SlotBits'(i_pin_tid)] && buffer_owned_q[SlotBits'(i_pin_tid)]);
        assume (!pin_valid_q[SlotBits'(i_pin_tid)] && !result_valid_q[SlotBits'(i_pin_tid)]);
      end
      if (i_retry_valid) begin
        assume (int'(i_retry_tid) < SLOTS);
        assume (issued_q[SlotBits'(i_retry_tid)] && buffer_owned_q[SlotBits'(i_retry_tid)]);
        assume (!pin_valid_q[SlotBits'(i_retry_tid)] && !result_valid_q[SlotBits'(i_retry_tid)]);
        assume (!i_pin_valid || i_pin_tid != i_retry_tid);
        assume (!accept_result || result.tid != i_retry_tid);
      end
      // The home's side of the forward contract (its composed proof asserts
      // it): one pending primary, parked with no buffer, pin, result or
      // other event on the edge.
      if (i_forward_valid) begin
        assume ($onehot(i_forward_slots) && int'(i_forward_way) < WAYS);
        for (int slot = 0; slot < SLOTS; slot++)
        if (i_forward_slots[slot]) begin
          assume (work_valid[slot] && parked_q[slot] && !issued_q[slot] && !ready_q[slot]);
          assume (!buffer_owned_q[slot] && !result_valid_q[slot] && !pin_valid_q[slot]);
          assume (!slot_prefetch[slot] && !wake_error_q[slot] && predecessors_q[slot] == 0);
          assume (request_opcode(
              work[slot]
          ) == coherence_pkg::GetS || request_opcode(
              work[slot]
          ) == coherence_pkg::LoadReserved || coherence_pkg::is_getm(
              request_opcode(work[slot])
          ) || coherence_pkg::is_cmo(
              request_opcode(work[slot])
          ));
          assume (!i_wake[slot] && !i_park[slot]);
          assume (!(work_selected_q && work_slot_q == SlotBits'(slot)));
          assume (forward_result.q == work_identity[slot] && forward_result.tid == 6'(slot) &&
              forward_result.addr == work_address[slot] && !forward_result.error);
          assume (forward_result.opcode == (coherence_pkg::is_cmo(
              request_opcode(work[slot])
          ) ? coherence_pkg::GrantAck : request_opcode(
              work[slot]
          ) == coherence_pkg::GetMZero ? (LINE_BYTES == 64 ? coherence_pkg::GrantMZero :
                                          coherence_pkg::GrantM) : request_opcode(
              work[slot]
          ) == coherence_pkg::GetM ? coherence_pkg::GrantM : coherence_pkg::GrantS));
        end
      end
    end
    if (f_past_valid)
      p_release_held_offer : assert (o_u_valid == (|(release_selected & release_valid)));
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      for (int slot = 0; slot < SLOTS; slot++) begin
        if ($past(live[slot]) && !live[slot]) assert ($past(release_fire[slot]));
        if ($past(pin_valid_q[slot]) && !$past(release_fire[slot])) begin
          assert (pin_valid_q[slot]);
          assert (way_q[slot] == $past(way_q[slot]));
        end
        if (release_fire[slot]) assert (f_granted_q[slot]);
        if (live[slot]) begin
          for (int other = slot + 1; other < SLOTS; other++)
          if (live[other]) assert (work_identity[slot] != work_identity[other]);
        end
        if (issued_q[slot]) assert (predecessors_q[slot] == 0);
      end
      if ($past(o_g_valid && !i_g_ready)) begin
        assert (o_g_valid && o_g == $past(o_g));
      end
      if ($past(o_u_valid && !i_u_ready)) begin
        assert (o_u_valid && o_u == $past(o_u));
      end
      if ($past(o_work_valid && !i_work_ready) && !i_fatal_stop) begin
        if (D_DATA_LATE) begin
          assert (o_work_valid && f_work_out.opcode == $past(f_work_out.opcode) &&
              f_work_out.q == $past(f_work_out.q) && f_work_out.addr == $past(f_work_out.addr) &&
              f_work_out.offset == $past(f_work_out.offset) &&
              f_work_out.size == $past(f_work_out.size) && f_work_out.aq == $past(f_work_out.aq) &&
              f_work_out.non_alloc == $past(f_work_out.non_alloc) &&
              f_work_out.maintenance == $past(f_work_out.maintenance));
          if (f_work_out.opcode == coherence_pkg::DMAWrite)
            assert (f_work_out.mask == $past(f_work_out.mask) &&
                f_work_out.wdata == $past(f_work_out.wdata));
        end else assert (o_work_valid && o_work == $past(o_work));
        assert (o_work_tid == $past(o_work_tid));
        assert (o_work_buffer == $past(o_work_buffer));
        assert (o_work_error == $past(o_work_error));
        if (FAST_TAG_LAUNCH) assert (o_work_no_spec == $past(o_work_no_spec));
      end
      cover ($countones(live) == SLOTS && $countones(buffer_owned_q) == RESULT_SLOTS);
      cover (accept_work && |f_granted_q);
      cover (|(follows_cmo_q & live & ~pred_clear_q & ~o_waiting));
      cover (o_u_valid && |result_valid_q && i_u_ready);
      // A prefetch dispatched with no fill, and a handed DMA request beside a
      // live prefetch.
      cover (accept_work && o_work_nofill);
      cover (|(handed_q & live) && |(slot_prefetch & live));
      // A forwarded grant taken, and a forward beside an engine result.
      cover (accept_grant && grant_buffer_q == BufferBits'(ForwardBuffer));
      cover (accept_forward && accept_result);
    end
  end

`ifdef COMPLETION_HISTORY
wire retry0_69 = i_retry_valid && i_retry_tid == 0;
wire pending69 = live[0] && work_valid[0] && issued_q[0] && pin_valid_q[0] &&
    buffer_owned_q[0] && !result_valid_q[0] && !retry0_69 &&
    int'(buffer_index_q[0]) < RESULT_SLOTS &&
    !buffer_ready_q[buffer_index_q[0]] && request_opcode(work[0]) == coherence_pkg::GetS;
wire offered69 = !i_rst && !i_fatal_stop && pending69 && i_result_valid &&
    result.tid == 0 && result.q == work_identity[0] &&
    result.opcode == coherence_pkg::GrantS && !result.error;
wire bad69 = offered69 && result.addr == (work_address[0] ^ ADDR_WIDTH'(32)) &&
    !o_result_ready && !i_result_take && !accept_result && !result_take_slot[0];
wire good69 = offered69 && result.addr == work_address[0] &&
    o_result_ready && accept_result && result_take_slot[0] &&
    !grant_selected_q && !grant_found && (|result.data);
logic corrected69;
always @(posedge i_clk) begin
  if (i_rst) corrected69 <= 0;
  else begin
    corrected69 <= f_past_valid && $past(bad69) && good69 &&
        work_identity[0] == $past(work_identity[0]) &&
        work_address[0] == $past(work_address[0]) &&
        buffer_index_q[0] == $past(buffer_index_q[0]) &&
        result.data != $past(result.data);
    c_fixed69: cover (corrected69 && !i_fatal_stop && result_valid_q[0] &&
        buffer_ready_q[buffer_index_q[0]] && accept_grant &&
        grant_slot_q == 0 && o_g == $past(i_result));
  end
end

always @(posedge i_clk)
  if (f_past_valid && !i_rst && !$past(i_rst) &&
      !i_fatal_stop && !$past(i_fatal_stop)) begin
    c_g_hold69: cover ($past(o_g_valid && !i_g_ready) && accept_grant &&
        !slot_prefetch[grant_slot_q] && (|grant_q.data) && o_g == $past(o_g));
    c_u_hold69: cover ($past(o_u_valid && !i_u_ready) && o_u_valid &&
        i_u_ready && (|release_fire) && (|o_u) && o_u == $past(o_u));
    c_work_hold69: cover ($past(o_work_valid && !i_work_ready) && accept_work &&
        f_work_out.opcode == coherence_pkg::DMAWrite &&
        (|f_work_out.mask) && (|f_work_out.wdata) &&
        o_work == $past(o_work) && o_work_tid == $past(o_work_tid) &&
        o_work_buffer == $past(o_work_buffer) && o_work_error == $past(o_work_error) &&
        (!FAST_TAG_LAUNCH || o_work_no_spec == $past(o_work_no_spec)));
  end

logic [2:0] phase69;
logic parked69;
logic [8:0] id69;
logic [ADDR_WIDTH-1:0] addr69;
logic [BufferBits-1:0] oldbuf69;
logic [WayBits-1:0] way69;
wire same69 = work_identity[0] == id69 && work_address[0] == addr69;
always @(posedge i_clk) begin
  if (i_rst || i_fatal_stop || !live[0] || release_fire[0] ||
      (accept_request && free_slot_index == 0) || forwarded[0])
    phase69 <= 0;
  else if (retry0_69) begin
    id69 <= work_identity[0];
    addr69 <= work_address[0];
    oldbuf69 <= buffer_index_q[0];
    parked69 <= i_retry_park;
    phase69 <= (issued_q[0] && buffer_owned_q[0] && !pin_valid_q[0] &&
        !result_valid_q[0] && !slot_prefetch[0] && !wake_error_q[0] &&
        request_opcode(work[0]) == coherence_pkg::GetS) ? 1 : 0;
  end else if (!same69) phase69 <= 0;
  else case (phase69)
    1: if (!issued_q[0] && !buffer_owned_q[0] && !buffer_live_q[oldbuf69] &&
           !result_valid_q[0] && !pin_valid_q[0] && parked_q[0] == parked69 &&
           !i_wake[0]) phase69 <= parked69 ? 2 : 3;
       else phase69 <= 0;
    2: if (i_wake[0]) phase69 <= i_wake_error[0] ? 0 : 3;
    3: if (accept_work && work_slot_q == 0 && !o_work_error &&
           !parked_q[0] && (!parked69 || ready_q[0])) phase69 <= 4;
    4: if (i_pin_valid && i_pin_tid == 0 && issued_q[0] && buffer_owned_q[0] &&
           !pin_valid_q[0] && !result_valid_q[0] && i_query_addr == addr69) begin
         way69 <= i_pin_way;
         phase69 <= 5;
       end
    5: begin
         if (pin_valid_q[0] && way_q[0] == way69 && i_query_addr == addr69 &&
             o_exclude[way69]) begin
           c_retry_pin69: cover (!parked69);
           c_wake_pin69: cover (parked69);
         end
         phase69 <= 0;
       end
    default: phase69 <= 0;
  endcase
end

`ifdef COHERENCE_COMPLETIONS_PAIRS
// pairs plain only, module scope
always @(posedge i_clk) if (f_past_valid && !i_rst)
  c_pair69: cover (live[0] && !slot_prefetch[0] && live[1] && slot_prefetch[1] &&
      work_address[0][ADDR_WIDTH-1:6] == work_address[1][ADDR_WIDTH-1:6] &&
      work_address[0][5] != work_address[1][5] &&
      accept_work && work_slot_q == 1 && o_work_nofill);
`endif
`endif
  if (D_DATA_LATE) begin : gen_late_data_check
    // A DMAWrite's write data and mask load on the cycle after its admission
    // edge (coherence_home_endpoint D_DATA_LATE), so it never selects on its
    // admission edge and never offers work until those fields have loaded.
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst && !$past(i_rst) && o_work_valid &&
          f_work_out.opcode == coherence_pkg::DMAWrite)
        p_dma_write_waits_for_late_data :
        assert (!($past(accept_request) && $past(free_slot_index) == work_slot_q));
  end
  if (PREFETCH_SLOTS == 0 && SLOTS >= 2) begin : gen_cmo_reader_cover
    // Slot 1 is suppressed while the older CMO in slot 0 takes its grant.
    // Follow the read through the CMO's release to its own grant and release.
    // Reusing the reader's slot ends the history.
    typedef enum logic [2:0] {
      AwaitSuppression,
      AwaitCmoRelease,
      AwaitEligibility,
      AwaitGrant,
      AwaitRelease
    } reader_phase_t;
    reader_phase_t phase_q;
    wire [3:0] older_opcode = request_opcode(work[0]);
    wire [3:0] reader_opcode = request_opcode(work[1]);
    wire blocked_reader = live[0] && coherence_pkg::is_cmo(
        older_opcode
    ) && predecessors_q[1][0] && work_valid[1] && reader_opcode == coherence_pkg::DMARead &&
        !issued_q[1] && !parked_q[1] && !ready_q[1] && !work_selected_slots_q[1] && !o_waiting[1];
    always_ff @(posedge i_clk) begin
      if (i_rst) phase_q <= AwaitSuppression;
      else begin
        if (release_fire[1] || (accept_request && free_slot_index == 1))
          phase_q <= AwaitSuppression;
        else begin
          case (phase_q)
            AwaitSuppression:
            if (blocked_reader && accept_grant && grant_slot_q == 0 &&
                grant_q.opcode == coherence_pkg::GrantAck && !grant_q.error)
              phase_q <= AwaitCmoRelease;
            AwaitCmoRelease: if (release_fire[0]) phase_q <= AwaitEligibility;
            AwaitEligibility: if (predecessors_q[1] == '0 && o_waiting[1]) phase_q <= AwaitGrant;
            AwaitGrant:
            if (accept_grant && grant_slot_q == 1 && !grant_q.error &&
                grant_q.opcode == coherence_pkg::GrantData)
              phase_q <= AwaitRelease;
            default: ;
          endcase
        end
        c_suppressed_reader_completes : cover (phase_q == AwaitRelease && release_fire[1]);
      end
    end
  end
  if (PREFETCH_SLOTS != 0) begin : gen_prefetch_slot_cover
    // A prefetch slot's G taken.
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst && !$past(i_rst))
        cover (accept_grant && PrefetchSlot[grant_slot_q]);
  end
  if (FAST_TAG_LAUNCH) begin : gen_fast_tag_cover
    wire f_direct_d_select = accept_request && !work_selected_q && !work_found && free_buffer &&
        !incoming_prefetch && !incoming_late_data && accepted_clear_if_hold;
    // An unblocked demand selects directly on its admission edge, and a

`ifdef COMPLETION_FAST_PARTITION
always @(posedge i_clk) if (f_past_valid && !i_rst && !$past(i_rst))
  c_fast_part69: cover ($past(f_direct_d_select && live[SLOTS-1]) &&
      live[SLOTS-1] && accept_work && work_slot_q == $past(free_slot_index) &&
      !o_work_prefetch && o_work_addr == $past(incoming.addr));
`endif
    // blocked or prefetch admission leaves direct selection clear.
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst && !$past(i_rst)) begin
        cover (f_direct_d_select);
        cover (accept_request && !f_direct_d_select);
      end
  end
`endif
`endif
`ifdef HOME_CAPTURE_LOCAL_PROOF
  // Reference parking and selection use the slot table on the dispatch
  // cycle. All event inputs remain free, including simultaneous events.
  // A slot admitted behind a live clean, flush or invalidate of its home
  // block must leave the fill seat free until all its predecessors clear.
  // At that point, or if no such request was live at admission, the usual
  // valid, issued, parked, ready and selected bits decide waiter eligibility.
  // Prefetches impose no order. A DMA predecessor hands off at its result.
  // Other predecessors leave the set on release.
  logic f_capture_reset_seen_q = 1'b0;
  logic [SLOTS-1:0] f_capture_parked_q;
  logic f_capture_selected_q;
  logic [SlotBits-1:0] f_capture_slot_q;
  logic [SLOTS-1:0] f_capture_cmo_match, f_capture_ordered;
  logic [SLOTS-1:0] f_capture_after_cmo_q, f_capture_dma_done_q;
  logic [SLOTS-1:0] f_capture_pending_q[SLOTS];
  logic [SLOTS-1:0] f_capture_order_matches;
  wire [SLOTS-1:0] f_capture_remaining = ~(release_fire | f_capture_dma_done_q);
  logic [SLOTS-1:0] f_capture_waiting;
  logic [SLOTS-1:0] f_capture_parked_next;
  wire f_capture_valid = !i_fatal_stop && f_capture_selected_q &&
      !f_capture_parked_q[f_capture_slot_q];
  for (genvar slot = 0; slot < SLOTS; slot++) begin : gen_capture_waiting
    coh_d_t resident;
    assign resident = work[slot];
    wire same_block = (resident.addr >> OffsetBits) == (incoming.addr >> OffsetBits);
    wire same_sector = resident.addr[ADDR_WIDTH-1:5] == incoming.addr[ADDR_WIDTH-1:5];
    wire block_order = coherence_pkg::holds_line(
        resident.opcode
    ) || coherence_pkg::holds_line(
        incoming.opcode
    );
    wire prefetch = PREFETCH_SLOTS == 0 ? resident.q.src == 2'd3 : slot >= SLOTS - PREFETCH_SLOTS;
    assign f_capture_cmo_match[slot] = live[slot] && same_block && coherence_pkg::is_cmo(
        resident.opcode
    );
    assign f_capture_ordered[slot] = live[slot] && !prefetch && incoming.q.src != 2'd3 &&
        (same_sector || (same_block && block_order));

    // Record the ordering obligations at admission. Each predecessor leaves
    // on its release or after handing off an accepted DMA result.
    wire admitted = accept_request && free_slot_index == SlotBits'(slot);
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        f_capture_after_cmo_q[slot] <= 1'b0;
        f_capture_pending_q[slot]   <= '0;
        f_capture_dma_done_q[slot]  <= 1'b0;
      end else begin
        if (admitted) begin
          f_capture_after_cmo_q[slot] <= |f_capture_cmo_match;
          f_capture_pending_q[slot]   <= f_capture_ordered & f_capture_remaining;
        end else f_capture_pending_q[slot] <= f_capture_pending_q[slot] & f_capture_remaining;
        if (release_fire[slot]) f_capture_dma_done_q[slot] <= 1'b0;
        // A taken result names its slot (with RESULT_BY_ENGINE, every
        // offering engine's), and the hand-off follows that slot's own
        // identity.
        else if (result_take_slot[slot] && work_identity[slot][8:7] == 2'd2)
          f_capture_dma_done_q[slot] <= 1'b1;
      end
    end
    assign f_capture_order_matches[slot] =
        f_capture_pending_q[slot] == predecessors_q[slot] &&
        pred_clear_q[slot] == (f_capture_pending_q[slot] == '0);
    wire suppressed = f_capture_after_cmo_q[slot] && (|f_capture_pending_q[slot]);
    assign f_capture_waiting[slot] = !suppressed && work_valid[slot] && !issued_q[slot] &&
        !f_capture_parked_q[slot] && !ready_q[slot] &&
        !(f_capture_selected_q && f_capture_slot_q == SlotBits'(slot));
    assign f_capture_parked_next[slot] = forwarded[slot] ? 1'b0 :
        i_retry_valid && i_retry_tid == 6'(slot) ? i_retry_park :
        i_wake[slot] ? 1'b0 : i_park[slot] ? 1'b1 : parked_q[slot];
  end
  // This comparison has no reset or selection qualifier: every possible
  // table state and combination of arriving events has the same next state.
  always_comb p_capture_parked_next : assert (parked_next == f_capture_parked_next);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_capture_reset_seen_q <= 1'b1;
      f_capture_parked_q <= '0;
      f_capture_selected_q <= 1'b0;
      f_capture_slot_q <= '0;
    end else begin
      if (!f_capture_selected_q && work_found && free_buffer) begin
        f_capture_selected_q <= 1'b1;
        f_capture_slot_q <= work_pick;
      end
      if (f_capture_selected_q && f_capture_parked_q[f_capture_slot_q])
        f_capture_selected_q <= 1'b0;
      if (f_capture_valid && i_work_ready) f_capture_selected_q <= 1'b0;
      for (int slot = 0; slot < SLOTS; slot++) begin
        if (i_park[slot]) f_capture_parked_q[slot] <= 1'b1;
        if (i_wake[slot]) f_capture_parked_q[slot] <= 1'b0;
        if (i_retry_valid && i_retry_tid == 6'(slot)) f_capture_parked_q[slot] <= i_retry_park;
        if (forwarded[slot]) f_capture_parked_q[slot] <= 1'b0;
      end
    end
    if (f_capture_reset_seen_q && !i_rst) begin
      p_capture_parked : assert (parked_q == f_capture_parked_q);
      p_capture_selection : assert (work_selected_q == f_capture_selected_q);
      p_capture_slot : assert (work_slot_q == f_capture_slot_q);
      p_capture_dispatch : assert (o_work_valid == f_capture_valid);
      p_capture_waiting : assert (o_waiting == f_capture_waiting);
      // Keep the histories aligned for induction even when no slot offers work.
      p_capture_order_history :
      assert (f_capture_after_cmo_q == follows_cmo_q && f_capture_dma_done_q == handed_q &&
          (&f_capture_order_matches));
      p_capture_selected_slots :
      assert (work_selected_slots_q == (f_capture_selected_q ? SLOTS'(1) << f_capture_slot_q : '0));
      if (work_selected_q)
        p_capture_selected_park :
        assert (work_parked_q ==
            (ParkGroups'(f_capture_parked_q[f_capture_slot_q]) << (f_capture_slot_q >> 1)));
    end
  end
`endif
`ifndef SYNTHESIS
  // M2 and M3: a grant to instruction fetch or the page-table walker never
  // carries a tag; nor, without DMA_READ_TAGS, one to a DMA requester or a
  // hart's line client; nor an errored grant, GrantAck or GrantFail.
  if (coherence_pkg::Rvy) begin : gen_f_grant_ctag
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && !i_rst && o_g_valid) begin
        p_grant_ctag_gated : assert (`FROST_COH_CTAG_OF(grant_q) == 2'b00 ||
            grant_takes_tags(grant_q));
        p_grant_ctag_fetch_walk : assert (`FROST_COH_CTAG_OF(grant_q) == 2'b00 ||
            !(grant_q.q.port_class == 1 || grant_q.q.port_class == 2));
      end
    end
  end
`endif
endmodule
