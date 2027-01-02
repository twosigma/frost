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
 * nic_dma_front: puts the RX and TX engines (index 0 and 1) on the cache
 * hierarchy's coherent DMA port.
 *
 * The engines present tagged line requests. The front-end tracks NUM_ENTRIES
 * outstanding entries, and the port id is the entry index, so every request
 * the port accepts has a place for its response; each response goes back to
 * its engine with the kind and tag that engine gave the request. Each engine
 * has one request register. Its ready requires that register free and the
 * engine holding fewer than SIDE_CAP entries, so the other engine always
 * finds an entry once responses return. Every request accepted here gets
 * exactly one response. A failed coherent response preserves its owner, kind
 * and tag and raises o_resp_error for the engine; its data is not usable.
 *
 * The registered requests are muxed onto the port every cycle, RX first. TX
 * goes first once it has watched STARVATION_LIMIT grants go to RX while it
 * was presenting. A refusal normally gives the other eligible engine a
 * turn. Repeated grants on those turns earn the priority engine a run of
 * retries. Each failed run lengthens the next, up to HOLD_LIMIT handoffs
 * suppressed at the default settings. A locked line lets the peer try
 * again after each run, but the peer has no service bound in that case.
 * The sequencer acts only on the fire, so presenting a different request
 * after a refusal is legal.
 *
 * Responses carry no backpressure: an engine issues a read only with its
 * destination reserved (the descriptor cache line, the reorder slot), and a
 * write holds nothing but its entry.
 *
 * Same-line order. A request is presented only while no entry of the other
 * direction (a read against a write, or a write against a read) holds its
 * 32-byte line. The port's AXI master carries reads and writes on separate
 * channels, which AXI does not order against each other, so a request that
 * shares a line with one in flight in the other direction waits for that
 * response, and is presented the cycle after it. It then observes what it
 * would have observed queued behind it at the coherent ingress, so the
 * engines see the outcomes they saw when the port's fire ordered requests.
 * Same-direction requests stay in order on their channel. The check is
 * registered like the eligibility: a request already registered is compared
 * by its whole line with the entries the next cycle holds, and one loaded
 * this cycle, whose address comes late from its engine, by the low HashBits
 * bits of its line, so it may wait a cycle it does not need, never fewer than
 * it must. Once the check has held a request for HOLD_LIMIT cycles in all,
 * the other engine loads no new requests until that request has gone, so a
 * stream of the other direction's requests to its line cannot hold it
 * forever: their entries drain and the check clears.
 *
 * An address outside the cached-DDR aperture is refused locally: the request
 * is not loaded, and the engine gets a response with o_resp_error set and
 * the request's kind and tag. That response waits behind a real response to
 * the same engine in the same cycle, and the engine's ready stays low until
 * it is sent. While the registered i_stop level (the RESET drain) is set,
 * nothing is accepted or presented to the port; each registered request is
 * withdrawn with an error response, and the fired ones drain. o_idle then
 * reports every entry free.
 */
module nic_dma_front #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned NUM_ENTRIES = 4,
    parameter int unsigned SIDE_CAP = 3,
    parameter int unsigned STARVATION_LIMIT = 8,
    parameter int unsigned HOLD_LIMIT = 64,
    parameter int unsigned TAG_BITS = 4,
    parameter logic [63:0] APERTURE_BASE = 64'h8000_0000,
    parameter logic [63:0] APERTURE_BYTES = 64'h4000_0000,
    localparam int unsigned IdBits = (NUM_ENTRIES > 1) ? $clog2(NUM_ENTRIES) : 1
) (
    input  logic i_clk,
    input  logic i_rst,
`ifndef SYNTHESIS
`ifndef FORMAL
    input  logic i_sim_hold = 1'b0,
`endif
`endif
    input  logic i_stop,
    output logic o_idle,

    // Engine request ports (0 = RX, 1 = TX).
    input  logic [             1:0]                   i_req_valid,
    output logic [             1:0]                   o_req_ready,
    input  logic [             1:0]                   i_req_write,
    input  logic [             1:0][  ADDR_WIDTH-1:0] i_req_addr,
    input  logic [             1:0][LINE_BYTES*8-1:0] i_req_wdata,
    input  logic [             1:0][  LINE_BYTES-1:0] i_req_wstrb,
    input  logic [             1:0][             1:0] i_req_kind,
    input  logic [             1:0][    TAG_BITS-1:0] i_req_tag,
    // Engine response ports; rdata is broadcast, qualified by valid.
    output logic [             1:0]                   o_resp_valid,
    output logic [             1:0][             1:0] o_resp_kind,
    output logic [             1:0][    TAG_BITS-1:0] o_resp_tag,
    output logic [             1:0]                   o_resp_error,
    output logic [LINE_BYTES*8-1:0]                   o_resp_rdata,

    // DMA line port (master).
    output logic                    o_dma_req_valid,
    input  logic                    i_dma_req_ready,
    output logic                    o_dma_req_write,
    output logic [  ADDR_WIDTH-1:0] o_dma_req_addr,
    output logic [LINE_BYTES*8-1:0] o_dma_req_wdata,
    output logic [  LINE_BYTES-1:0] o_dma_req_wstrb,
    output logic [      IdBits-1:0] o_dma_req_id,
    output logic [             1:0] o_dma_req_kind,
    input  logic                    i_dma_resp_valid,
    input  logic                    i_dma_resp_error = 1'b0,
    input  logic [      IdBits-1:0] i_dma_resp_id,
    input  logic [LINE_BYTES*8-1:0] i_dma_resp_rdata
);
  localparam int unsigned CountBits = $clog2(NUM_ENTRIES + 2);
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);
  localparam int unsigned LineBits = ADDR_WIDTH - OffsetBits;
  localparam int unsigned WaitBits = $clog2(STARVATION_LIMIT + 1);
  localparam int unsigned HoldBits = $clog2(HOLD_LIMIT + 1);
  localparam int unsigned HashBits = 3;  // line bits a newly loaded request is compared by
`ifdef FORMAL
  // The bounded proof scales both limits to reach retry growth and the same-line hold.
  localparam bit ScaledFormal = STARVATION_LIMIT == 2 && HOLD_LIMIT == 3;
`else
  localparam bit ScaledFormal = 1'b0;
`endif

  initial begin
    if (SIDE_CAP >= NUM_ENTRIES)
      $fatal(1, "nic_dma_front: SIDE_CAP must leave an entry to the other side");
    if (SIDE_CAP < 1) $fatal(1, "nic_dma_front: SIDE_CAP must be >= 1");
  end

  // A cap of seven leaves the default retry run unable to grow after a miss.
  if (HOLD_LIMIT < 8 && !ScaledFormal) $fatal(1, "nic_dma_front: HOLD_LIMIT must be >= 8");

  function automatic logic in_aperture(input logic [ADDR_WIDTH-1:0] a);
    in_aperture = (65'(a) >= 65'(APERTURE_BASE)) &&
        (65'(a) < (65'(APERTURE_BASE) + 65'(APERTURE_BYTES)));
  endfunction

  // ---- entries -----------------------------------------------------------------
  logic [NUM_ENTRIES-1:0] ent_valid_q, ent_valid_n;
  logic [NUM_ENTRIES-1:0] ent_owner_q;  // 0 RX, 1 TX
  logic [1:0] ent_kind_q[NUM_ENTRIES];
  // Each entry's line and direction, for the same-line order check.
  logic [LineBits-1:0] ent_line_q[NUM_ENTRIES];
  logic [NUM_ENTRIES-1:0] ent_write_q;
  logic [TAG_BITS-1:0] ent_tag_q[NUM_ENTRIES];
  logic [IdBits-1:0] free_idx;
  always_comb begin
    free_idx = '0;
    for (int k = int'(NUM_ENTRIES) - 1; k >= 0; k--) begin
      if (!ent_valid_q[k]) begin
        free_idx = IdBits'(k);
      end
    end
  end
  logic [1:0][CountBits-1:0] held;  // entries held per engine
  always_comb begin
    held = '0;
    for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
      if (ent_valid_q[k]) held[ent_owner_q[k]] = held[ent_owner_q[k]] + 1'b1;
    end
  end

  // Register the drain for timing. Engines stop presenting new requests on the
  // raw level, so none is accepted from an engine during the one-cycle delay;
  // a request already buffered here may still hand off downstream then.
  logic stop_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) stop_q <= 1'b0;
    else stop_q <= i_stop;
  end

  // ---- per-engine request registers and aperture refusals ---------------------
  logic [1:0] rq_valid_q, rq_valid_n, rq_write_q;
  logic [1:0][ADDR_WIDTH-1:0] rq_addr_q;
  logic [1:0][LINE_BYTES*8-1:0] rq_wdata_q;
  logic [1:0][LINE_BYTES-1:0] rq_wstrb_q;
  logic [1:0][1:0] rq_kind_q;
  logic [1:0][TAG_BITS-1:0] rq_tag_q;
  logic [1:0] err_pending_q;
  logic [1:0][1:0] err_kind_q;
  logic [1:0][TAG_BITS-1:0] err_tag_q;

  // Cycles each engine's registered request has been held by the same-line
  // check; from HOLD_LIMIT until the request leaves, the other engine loads
  // nothing.
  logic [1:0][HoldBits-1:0] held_for_q;
  logic [1:0] long_hold;
  always_comb begin
    for (int e = 0; e < 2; e++) long_hold[e] = held_for_q[e] == HoldBits'(HOLD_LIMIT);
  end

  logic [1:0] load, refuse;
  always_comb begin
    for (int e = 0; e < 2; e++) begin
      o_req_ready[e] = !rq_valid_q[e] && !err_pending_q[e] && !stop_q && !long_hold[1-e] &&
          ((held[e] + CountBits'(rq_valid_q[e])) < CountBits'(SIDE_CAP));
      load[e] = i_req_valid[e] && o_req_ready[e] && in_aperture(i_req_addr[e]);
      refuse[e] = i_req_valid[e] && o_req_ready[e] && !in_aperture(i_req_addr[e]);
    end
  end

  // ---- arbitration toward the port ----------------------------------------------
  // present_q matches rq_valid_q & free_any_now & !stop_q, computed from next
  // state. Only eligibility is registered, so arbitration can switch sides
  // after a refusal. avail drops the requests the same-line check holds
  // (veto_q, computed below, also from next state).
  logic [1:0] present_q, veto_q, avail;
  assign avail = present_q & ~veto_q;
  logic [WaitBits-1:0] tx_wait_q;
  logic tx_starved, prefer_tx_q, prefer_rx_q;
  assign tx_starved = avail[1] && (tx_wait_q == WaitBits'(STARVATION_LIMIT));
  // A bypass is a grant to the peer of the priority engine after a stall.
  // Count such grants, then reuse the counter to limit consecutive retries.
  localparam int unsigned RetryLimit = (STARVATION_LIMIT < 2) ? 2 : STARVATION_LIMIT;
  localparam int unsigned RetryCap = (HOLD_LIMIT > RetryLimit - 1) ? HOLD_LIMIT : RetryLimit - 1;
  localparam int unsigned RetryBits = $clog2(RetryCap + 1);
  localparam logic [RetryBits-1:0] FirstRetry = RetryBits'(RetryLimit - 1);
  logic [RetryBits-1:0] bypass_count_q, retry_len_q;
  logic [RetryBits:0] longer_retry;
  // Grow by half, rounded up. Keep the carry until after saturation.
  assign longer_retry = {1'b0, retry_len_q} + (({1'b0, retry_len_q} + 1'b1) >> 1);
  logic retry_q;
  logic sel;  // 0 RX, 1 TX
  always_comb begin
    if (avail[1] && (!avail[0] || ((tx_starved || prefer_tx_q) && !prefer_rx_q))) sel = 1'b1;
    else sel = 1'b0;
  end
  logic fire;
  assign o_dma_req_valid = |avail;
  assign o_dma_req_write = rq_write_q[sel];
  assign o_dma_req_addr  = rq_addr_q[sel];
  assign o_dma_req_wdata = rq_wdata_q[sel];
  assign o_dma_req_wstrb = rq_wstrb_q[sel];
  assign o_dma_req_id    = free_idx;
  assign o_dma_req_kind  = rq_kind_q[sel];
  assign fire = o_dma_req_valid && i_dma_req_ready;

  always_comb begin
    ent_valid_n = ent_valid_q;
    if (i_dma_resp_valid) ent_valid_n[i_dma_resp_id] = 1'b0;
    if (fire) ent_valid_n[free_idx] = 1'b1;
    rq_valid_n = rq_valid_q | load;
    if (fire) rq_valid_n[sel] = 1'b0;
    if (stop_q) rq_valid_n = '0;
  end

  // Precompute eligibility with and without a fire. After a fire, space
  // remains if two entries were free or a response frees a different entry.
  // Check response ID range because writes to out-of-range ent_valid_n
  // indices are ignored and NUM_ENTRIES need not be a power of two.
  logic free_any_now, free_two_now, resp_frees_entry;
  logic free_if_fire0, free_if_fire1;
  logic [1:0] pending_if_fire0, pending_if_fire1;
  (* keep = "true" *) logic [1:0] present_if_fire0, present_if_fire1;
  assign free_any_now = !(&ent_valid_q);
  always_comb begin
    free_two_now = 1'b0;
    for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
      for (int j = 0; j < k; j++) begin
        free_two_now |= !ent_valid_q[k] && !ent_valid_q[j];
      end
    end
  end
  assign resp_frees_entry = i_dma_resp_valid && (32'(i_dma_resp_id) < NUM_ENTRIES);
  assign free_if_fire0 = free_any_now || resp_frees_entry;
  assign free_if_fire1 = free_two_now || (resp_frees_entry && (i_dma_resp_id != free_idx));
  assign pending_if_fire0 = (rq_valid_q | load) & {2{!stop_q && !i_stop}};
  assign pending_if_fire1 = pending_if_fire0 & ~(2'b01 << sel);
  assign present_if_fire0 = pending_if_fire0 & {2{free_if_fire0}};
  assign present_if_fire1 = pending_if_fire1 & {2{free_if_fire1}};

  // Same-line order: next cycle's veto of each engine's request. The
  // entries valid next cycle are those live now and not answered now, plus
  // the one this cycle's fire allocates (the other engine's request). A
  // request registered now is compared exactly; one loaded now, whose
  // address arrives late from its engine, by the low HashBits bits of its
  // line only, so it can wait a cycle it does not need, never too few.
  logic [1:0] veto_n;
  logic [NUM_ENTRIES-1:0] ent_live_n;
  always_comb begin
    for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
      ent_live_n[k] = ent_valid_q[k] && !(i_dma_resp_valid && (i_dma_resp_id == IdBits'(k)));
    end
    for (int e = 0; e < 2; e++) begin
      logic w;
      logic [LineBits-1:0] line;
      w = rq_write_q[e];
      line = rq_addr_q[e][ADDR_WIDTH-1:OffsetBits];
      veto_n[e] = fire && (sel != 1'(e)) && (rq_write_q[sel] != w) &&
          (rq_addr_q[sel][ADDR_WIDTH-1:OffsetBits] == line);
      for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
        veto_n[e] |= ent_live_n[k] && (ent_write_q[k] != w) && (ent_line_q[k] == line);
      end
      if (load[e]) begin
        w = i_req_write[e];
        veto_n[e] = fire && (rq_write_q[sel] != w) &&
            (rq_addr_q[sel][OffsetBits+:HashBits] == i_req_addr[e][OffsetBits+:HashBits]);
        for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
          veto_n[e] |= ent_live_n[k] && (ent_write_q[k] != w) &&
              (ent_line_q[k][HashBits-1:0] == i_req_addr[e][OffsetBits+:HashBits]);
        end
      end
    end
  end

  // ---- responses ---------------------------------------------------------------
  logic resp_owner;
  assign resp_owner = ent_owner_q[i_dma_resp_id];
  always_comb begin
    o_resp_valid = '0;
    o_resp_error = '0;
    for (int e = 0; e < 2; e++) begin
      o_resp_kind[e] = ent_kind_q[i_dma_resp_id];
      o_resp_tag[e]  = ent_tag_q[i_dma_resp_id];
    end
    if (i_dma_resp_valid) begin
      o_resp_valid[resp_owner] = 1'b1;
      o_resp_error[resp_owner] = i_dma_resp_error;
    end
    // A refusal answers on a cycle with no real response for that engine.
    for (int e = 0; e < 2; e++) begin
      if (err_pending_q[e] && !(i_dma_resp_valid && (resp_owner == 1'(e)))) begin
        o_resp_valid[e] = 1'b1;
        o_resp_error[e] = 1'b1;
        o_resp_kind[e]  = err_kind_q[e];
        o_resp_tag[e]   = err_tag_q[e];
      end
    end
  end
  assign o_resp_rdata = i_dma_resp_rdata;

  assign o_idle = !(|ent_valid_q) && !(|rq_valid_q) && !(|err_pending_q);

  // ---- state -------------------------------------------------------------------
  // A request can load only into an empty slot. Sample the input while
  // empty and hold it while occupied, even if the port changes its choice.
  // Admission, aperture checks and stop still control the valid bits.
  always_ff @(posedge i_clk) begin
    for (int e = 0; e < 2; e++) begin
      if (!rq_valid_q[e]) begin
        rq_write_q[e] <= i_req_write[e];
        rq_addr_q[e]  <= i_req_addr[e];
        rq_wdata_q[e] <= i_req_wdata[e];
        rq_wstrb_q[e] <= i_req_wstrb[e];
        rq_kind_q[e]  <= i_req_kind[e];
        rq_tag_q[e]   <= i_req_tag[e];
      end
    end
    // The line check uses only live entries. A fire chooses an entry
    // already free before this edge, never one just freed by a response.
    for (int k = 0; k < int'(NUM_ENTRIES); k++) begin
      if (!ent_valid_q[k]) begin
        ent_write_q[k] <= rq_write_q[sel];
        ent_line_q[k]  <= rq_addr_q[sel][ADDR_WIDTH-1:OffsetBits];
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ent_valid_q    <= '0;
      ent_owner_q    <= '0;
      rq_valid_q     <= '0;
      present_q      <= '0;
      err_pending_q  <= '0;
      tx_wait_q      <= '0;
      prefer_tx_q    <= 1'b0;
      prefer_rx_q    <= 1'b0;
      bypass_count_q <= '0;
      retry_len_q    <= FirstRetry;
      retry_q        <= 1'b0;
      held_for_q     <= '0;
      veto_q         <= '0;
    end else begin
      veto_q <= veto_n;
      for (int e = 0; e < 2; e++) begin
        if (!rq_valid_q[e]) held_for_q[e] <= '0;
        else if (veto_q[e] && !long_hold[e]) held_for_q[e] <= held_for_q[e] + 1'b1;
      end
      ent_valid_q <= ent_valid_n;
      rq_valid_q  <= rq_valid_n;
      present_q   <= fire ? present_if_fire1 : present_if_fire0;
      for (int e = 0; e < 2; e++) begin
        if (err_pending_q[e] && !(i_dma_resp_valid && (resp_owner == 1'(e))))
          err_pending_q[e] <= 1'b0;
      end
      for (int e = 0; e < 2; e++) begin
        if (refuse[e]) begin
          err_pending_q[e] <= 1'b1;
          err_kind_q[e]    <= i_req_kind[e];
          err_tag_q[e]     <= i_req_tag[e];
        end
      end
      if (fire) begin
        ent_owner_q[free_idx] <= sel;
        ent_kind_q[free_idx]  <= rq_kind_q[sel];
        ent_tag_q[free_idx]   <= rq_tag_q[sel];
      end
      // TX counts RX grants it watched.
      if (fire && (sel == 1'b0) && avail[1]) begin
        if (tx_wait_q != WaitBits'(STARVATION_LIMIT)) tx_wait_q <= tx_wait_q + 1'b1;
      end else if (fire && (sel == 1'b1)) begin
        tx_wait_q <= '0;
      end
      // A one-cycle handoff can give every ready cycle to the peer.
      // After RetryLimit bypass grants, keep offering the priority request.
      // Count only contested stalls. A peer reloading its request cannot
      // consume a retry or clear the history of earlier failed runs.
      prefer_tx_q <= &avail && !i_dma_req_ready && !sel && !retry_q;
      prefer_rx_q <= &avail && !i_dma_req_ready && sel && !retry_q;
      // When both engines are eligible, tx_starved selects the priority
      // engine. Any grant to that engine ends the run of bypasses.
      if (stop_q || (fire && (!(&avail) || sel == tx_starved))) begin
        bypass_count_q <= '0;
        retry_len_q    <= FirstRetry;
        retry_q        <= 1'b0;
      end else if (fire) begin
        if (bypass_count_q == FirstRetry) begin
          bypass_count_q <= retry_len_q;
          retry_q        <= 1'b1;
        end else bypass_count_q <= bypass_count_q + 1'b1;
      end else if (retry_q && &avail) begin
        bypass_count_q <= bypass_count_q - 1'b1;
        if (bypass_count_q == RetryBits'(1)) begin
          retry_q <= 1'b0;
          retry_len_q <= longer_retry > (RetryBits+1)'(RetryCap) ?
              RetryBits'(RetryCap) : longer_retry[RetryBits-1:0];
        end
      end
      // The drain withdraws every registered request (none fired: valid
      // toward the port is cleared with stop_q) and answers it with an error,
      // so every request an engine had accepted gets exactly one response.
      for (int e = 0; e < 2; e++) begin
        if (stop_q && rq_valid_q[e]) begin
          err_pending_q[e] <= 1'b1;
          err_kind_q[e]    <= rq_kind_q[e];
          err_tag_q[e]     <= rq_tag_q[e];
        end
      end
    end
  end

`ifdef FORMAL
  // Sample the causes at the edge and check the resulting offer directly.
  // At RetryLimit=2 the last suppressed handoff can first affect cycle 9.
  logic f_valid_q = 1'b0;
  logic f_start_q, f_suppressed_q, f_last_q;
  logic [RetryBits-1:0] f_len_q;
  always_ff @(posedge i_clk) begin
    f_valid_q      <= !i_rst;
    f_start_q      <= fire && &avail && sel != tx_starved && bypass_count_q == FirstRetry;
    f_suppressed_q <= retry_q && &avail && !i_dma_req_ready;
    f_last_q       <= bypass_count_q == RetryBits'(1);
    f_len_q        <= retry_len_q;
  end
  always_comb begin
    if (f_valid_q && !i_rst) begin
      if (f_start_q) p_start_retry : assert (retry_q && bypass_count_q == f_len_q);
      if (retry_q && &avail) p_retry_priority : assert (sel == tx_starved);
      if (f_suppressed_q) begin
        if (&avail) p_suppress_handoff : assert (sel == tx_starved);
        if (f_last_q && f_len_q < RetryBits'(RetryCap))
          p_grow_retry : assert (retry_len_q > f_len_q);
        c_retry_grant : cover (f_last_q && &avail && fire && sel == tx_starved);
      end
    end
  end
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  // Responses must name a live, in-range entry. A stray response is still
  // routed using ent_owner_q and can corrupt the engine's bookkeeping even
  // when clearing ent_valid_q changes nothing.
  // Check range separately: an out-of-range array read can yield X and let
  // the live-entry check pass. NUM_ENTRIES need not be a power of two.
  bit reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (!i_sim_hold) begin
      if (reset_seen_q && !i_rst && i_dma_resp_valid && (32'(i_dma_resp_id) >= NUM_ENTRIES))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "nic_dma_front: response for id %0d, outside the %0d entries",
            i_dma_resp_id,
            NUM_ENTRIES
        );
      else if (reset_seen_q && !i_rst && i_dma_resp_valid && !ent_valid_q[i_dma_resp_id])
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("nic_dma_front: response for a free entry %0d", i_dma_resp_id);
    end
  end
`endif
`endif
endmodule : nic_dma_front
