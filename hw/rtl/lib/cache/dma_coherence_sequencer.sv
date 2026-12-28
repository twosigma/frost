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
 * dma_coherence_sequencer: makes a DMA agent's line traffic coherent with the
 * L1D and the load queue before it reaches the L2, the ordering point for all
 * traffic below the L1s (hw/rtl/lib/cache/README.md, "The DMA port and
 * coherence").
 *
 * The DMA port is an ordinary tagged line port. Each accepted request holds
 * one lock entry and goes through these phases:
 *
 *   write:  ADMIT      the load queue admits the line: no AMO or SC on it is
 *                      between its read and its write, and until the release
 *                      at ISSUE the queue starts no AMO, LR, or SC on it;
 *           PROBE      PROBE_INVAL to the L1D: a dirty copy is written back
 *                      (and acknowledged by the L2 before the probe is) and
 *                      every copy is invalidated. From the probe's decision
 *                      until this entry's release the L1D issues no fill of
 *                      the line: it holds no copy, so a miss that fetched
 *                      before the write is ordered would bring the pre-write
 *                      line back;
 *           INVAL      the load queue drops its dword (L0) copies of the
 *                      line, flags executed-but-unretired loads of it for
 *                      replay, marks in-flight loads of it as not-to-fill and
 *                      in-flight LRs as reservation-suppressed, and clears a
 *                      matching reservation;
 *           ISSUE      the write is presented downstream from a request
 *                      register; its acceptance by the L2 orders it,
 *                      releases the L1D probe slot (the withheld fills then
 *                      fetch the new line), and pulses o_coh_release_valid
 *                      to the load queue;
 *           RESP       the L2's completion becomes the DMA port's response.
 *   read:   PROBE      PROBE_CLEAN to the L1D: a dirty copy is written back
 *                      (and acknowledged by the L2 before the probe is) and
 *                      stays valid and clean;
 *           ISSUE/RESP as above, with the read data forwarded; the probe slot
 *                      is released at the L2's acceptance as well.
 *
 * Contract toward the DMA agent. A write's response means the write is
 * ordered at the L2: every CPU load that observes memory after it sees the
 * new bytes. A load that observed memory before the write may still return
 * the old value afterwards; that is legal in coherence order, and the load
 * queue's replay of executed-but-unretired loads keeps program-order
 * consequences correct. A read's response carries the line as ordered at the
 * L2 behind any dirty L1D data. Requests to different lines are not ordered
 * with respect to each other (an agent orders dependent writes by waiting for
 * responses); requests to the same line serialize in acceptance order,
 * because the second waits for the first's entry to free.
 *
 * Progress. A probe waits only on L1D transients that resolve through the L2
 * and DDR, because a fill of the probed line allocated before the probe's
 * decision is never withheld. A write's fill withholding ends at its entry's
 * release, which depends on the load queue and the L2 alone, and nothing
 * below waits on the DMA port. Each phase serves its waiting entries oldest
 * first: a new choice takes the oldest, and only a choice already made (a
 * latched admit or inval, or the issue register) goes ahead of an older
 * entry, so requests that arrive later cannot keep an entry waiting. Ready
 * for a new request depends on the presented address (a free entry and no
 * active entry on the same line), which the line protocol permits.
 *
 * Admit and inval hold a latched entry until the core answers. Probe capture,
 * downstream requests, downstream responses, and release pulses are registered.
 */
module dma_coherence_sequencer #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 32,
    // DMA-port ids, forwarded downstream unchanged. They stay unique there:
    // the master keeps them unique among its in-flight requests, and each
    // admitted request holds its entry until its response.
    parameter int unsigned ID_BITS = 3,
    // Lock entries: DMA requests in flight between acceptance and response.
    parameter int unsigned NUM_LOCK = 3,
    // L1D upstream id width and the ids the probes carry: entry k probes with
    // id PROBE_ID_BASE + k, above the ids the CPU adapter uses.
    parameter int unsigned PROBE_ID_BITS = 3,
    parameter int unsigned PROBE_ID_BASE = 5,
    localparam int unsigned LockBits = (NUM_LOCK > 1) ? $clog2(NUM_LOCK) : 1
) (
    input logic i_clk,
    input logic i_rst,

    // DMA port (slave side of the line protocol).
    input  logic                    i_dma_req_valid,
    output logic                    o_dma_req_ready,
    input  logic                    i_dma_req_write,
    input  logic [  ADDR_WIDTH-1:0] i_dma_req_addr,
    input  logic [LINE_BYTES*8-1:0] i_dma_req_wdata,
    input  logic [  LINE_BYTES-1:0] i_dma_req_wstrb,
    input  logic [     ID_BITS-1:0] i_dma_req_id,
    output logic                    o_dma_resp_valid,
    output logic                    o_dma_resp_error,
    output logic [     ID_BITS-1:0] o_dma_resp_id,
    output logic [LINE_BYTES*8-1:0] o_dma_resp_rdata,

    // Probes into the L1D (master): a request fires on valid && ready; the
    // acknowledgement is the L1D response pulse carrying the probe's id; the
    // release pulse frees the L1D's probe slot (ends the fill withholding).
    output logic                     o_probe_req_valid,
    input  logic                     i_probe_req_ready,
    output logic [   ADDR_WIDTH-1:0] o_probe_req_addr,
    output logic                     o_probe_req_inval,
    output logic [PROBE_ID_BITS-1:0] o_probe_req_id,
    input  logic                     i_probe_ack_valid,
    input  logic [PROBE_ID_BITS-1:0] i_probe_ack_id,
    output logic                     o_probe_release_valid,
    output logic [PROBE_ID_BITS-1:0] o_probe_release_id,

    // Load-queue handshake. Admit: level with a latched entry, fires on
    // ready. Inval: level with a latched entry, fires on done. Release:
    // one-cycle pulse after the write is ordered.
    output logic                  o_coh_admit_valid,
    output logic [  LockBits-1:0] o_coh_admit_slot,
    output logic [ADDR_WIDTH-1:0] o_coh_admit_addr,
    input  logic                  i_coh_admit_ready,
    output logic                  o_coh_inval_valid,
    output logic [  LockBits-1:0] o_coh_inval_slot,
    input  logic                  i_coh_inval_done,
    output logic                  o_coh_release_valid,
    output logic [  LockBits-1:0] o_coh_release_slot,

    // Downstream line port (master) into the arbiter above the L2.
    output logic                    o_down_req_valid,
    input  logic                    i_down_req_ready,
    output logic                    o_down_req_write,
    output logic [  ADDR_WIDTH-1:0] o_down_req_addr,
    output logic [LINE_BYTES*8-1:0] o_down_req_wdata,
    output logic [  LINE_BYTES-1:0] o_down_req_wstrb,
    output logic [     ID_BITS-1:0] o_down_req_id,
    input  logic                    i_down_resp_valid,
    input  logic                    i_down_resp_error = 1'b0,
    input  logic [     ID_BITS-1:0] i_down_resp_id,
    input  logic [LINE_BYTES*8-1:0] i_down_resp_rdata
);
  localparam int unsigned LineBits = LINE_BYTES * 8;
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);
  localparam int unsigned LineAddrBits = ADDR_WIDTH - OffsetBits;

  initial begin
    if (NUM_LOCK < 1) $fatal(1, "dma_coherence_sequencer: NUM_LOCK must be >= 1");
    if (PROBE_ID_BASE + NUM_LOCK > (1 << PROBE_ID_BITS))
      $fatal(1, "dma_coherence_sequencer: probe ids exceed the L1D id space");
  end

  typedef enum logic [2:0] {
    E_FREE,
    E_ADMIT,       // waiting for the load queue to admit the line (writes)
    E_PROBE,       // presenting the probe to the L1D
    E_PROBE_WAIT,  // probe in flight, waiting for its acknowledgement
    E_INVAL,       // load-queue invalidation (writes)
    E_ISSUE,       // presenting the request downstream
    E_RESP         // waiting for the downstream response
  } entry_state_e;

  entry_state_e state_q[NUM_LOCK];
  logic [LineAddrBits-1:0] line_q[NUM_LOCK];
  logic [NUM_LOCK-1:0] write_q;
  logic [LineBits-1:0] wdata_q[NUM_LOCK];
  logic [LINE_BYTES-1:0] wstrb_q[NUM_LOCK];
  logic [ID_BITS-1:0] id_q[NUM_LOCK];

  logic [NUM_LOCK-1:0] entry_valid;
  always_comb begin
    for (int k = 0; k < int'(NUM_LOCK); k++) entry_valid[k] = (state_q[k] != E_FREE);
  end

  // Acceptance order: while entries k and j are both active, older_q[k][j] is
  // set if j was accepted before k (bits naming an inactive entry are stale).
  // An accepted entry is younger than every active one, so the bits order the
  // active entries.
  logic [NUM_LOCK-1:0][NUM_LOCK-1:0] older_q;

  function automatic logic [PROBE_ID_BITS-1:0] probe_id_of(input logic [LockBits-1:0] k);
    probe_id_of = PROBE_ID_BITS'(PROBE_ID_BASE) + PROBE_ID_BITS'(k);
  endfunction

  // ---------------------------------------------------------------------------
  // Acceptance: a free entry and no active entry on the same line.
  // ---------------------------------------------------------------------------
  logic [LineAddrBits-1:0] in_line;
  assign in_line = i_dma_req_addr[ADDR_WIDTH-1:OffsetBits];

  logic free_any, same_line_active;
  logic [LockBits-1:0] free_idx;
  always_comb begin
    free_any = 1'b0;
    free_idx = '0;
    same_line_active = 1'b0;
    for (int k = int'(NUM_LOCK) - 1; k >= 0; k--) begin
      if (!entry_valid[k]) begin
        free_any = 1'b1;
        free_idx = LockBits'(k);
      end
      if (entry_valid[k] && (line_q[k] == in_line)) same_line_active = 1'b1;
    end
  end
  assign o_dma_req_ready = free_any && !same_line_active;
  logic dma_req_fire;
  assign dma_req_fire = i_dma_req_valid && o_dma_req_ready;

  // ---------------------------------------------------------------------------
  // Per-phase selection: each phase takes its oldest waiting entry, the one
  // with no older entry in the same phase. Probe presents it each cycle, and
  // the choice may change before it fires (an older entry reaching E_PROBE),
  // as the line protocol allows; issue copies it into the request register
  // below. Admit and inval latch their entry until it fires, so the core's
  // pipelined answer names the entry it was computed for.
  // ---------------------------------------------------------------------------
  logic [NUM_LOCK-1:0] in_admit, in_probe, in_inval, in_issue;
  logic admit_any, probe_any, inval_any, issue_any;
  logic [LockBits-1:0] admit_sel, probe_sel, inval_sel, issue_sel;
  always_comb begin
    for (int k = 0; k < int'(NUM_LOCK); k++) begin
      in_admit[k] = (state_q[k] == E_ADMIT);
      in_probe[k] = (state_q[k] == E_PROBE);
      in_inval[k] = (state_q[k] == E_INVAL);
      in_issue[k] = (state_q[k] == E_ISSUE);
    end
    admit_any = |in_admit;
    probe_any = |in_probe;
    inval_any = |in_inval;
    issue_any = |in_issue;
    admit_sel = '0;
    probe_sel = '0;
    inval_sel = '0;
    issue_sel = '0;
    for (int k = 0; k < int'(NUM_LOCK); k++) begin
      if (in_admit[k] && !(|(older_q[k] & in_admit))) admit_sel = LockBits'(k);
      if (in_probe[k] && !(|(older_q[k] & in_probe))) probe_sel = LockBits'(k);
      if (in_inval[k] && !(|(older_q[k] & in_inval))) inval_sel = LockBits'(k);
      if (in_issue[k] && !(|(older_q[k] & in_issue))) issue_sel = LockBits'(k);
    end
  end

  logic admit_active_q, inval_active_q;
  logic [LockBits-1:0] admit_slot_q, inval_slot_q;
  assign o_coh_admit_valid = admit_active_q;
  assign o_coh_admit_slot  = admit_slot_q;
  assign o_coh_admit_addr  = {line_q[admit_slot_q], {OffsetBits{1'b0}}};
  logic admit_fire;
  assign admit_fire = admit_active_q && i_coh_admit_ready;

  assign o_coh_inval_valid = inval_active_q;
  assign o_coh_inval_slot = inval_slot_q;
  logic inval_fire;
  assign inval_fire = inval_active_q && i_coh_inval_done;

  assign o_probe_req_valid = probe_any;
  assign o_probe_req_addr  = {line_q[probe_sel], {OffsetBits{1'b0}}};
  assign o_probe_req_inval = write_q[probe_sel];
  assign o_probe_req_id    = probe_id_of(probe_sel);
  logic probe_fire;
  assign probe_fire = probe_any && i_probe_req_ready;

  // Probe IDs uniquely name entries, so at most one acknowledgement matches.
  (* keep = "true" *) logic [NUM_LOCK-1:0] ack_match;
  logic ack_hit;
  always_comb begin
    for (int k = 0; k < int'(NUM_LOCK); k++) begin
      ack_match[k] = i_probe_ack_valid && (state_q[k] == E_PROBE_WAIT) &&
          (i_probe_ack_id == probe_id_of(LockBits'(k)));
    end
  end
  assign ack_hit = |ack_match;

  // Copy the oldest E_ISSUE entry into the held request register and move it
  // to E_RESP. Release follows downstream acceptance: L2 preserves same-line
  // acceptance order, so withheld fills reach it after the write.
  // Connecting to a level that lets reads overtake writes (such as the AXI
  // bridge) would require release to wait for the write response.
  logic out_valid_q, out_write_q;
  logic [LockBits-1:0] out_slot_q;
  logic [LineAddrBits-1:0] out_line_q;
  logic [LineBits-1:0] out_wdata_q;
  logic [LINE_BYTES-1:0] out_wstrb_q;
  logic [ID_BITS-1:0] out_id_q;
  logic issue_load, out_fire;
  assign issue_load = issue_any && !out_valid_q;
  assign out_fire = out_valid_q && i_down_req_ready;
  assign o_down_req_valid = out_valid_q;
  assign o_down_req_write = out_write_q;
  assign o_down_req_addr  = {out_line_q, {OffsetBits{1'b0}}};
  assign o_down_req_wdata = out_wdata_q;
  assign o_down_req_wstrb = out_wstrb_q;
  assign o_down_req_id    = out_id_q;

  // Register the one-cycle response pulse for timing. No backpressure is
  // needed; the entry remains in E_RESP for this extra response cycle.
  logic                    down_resp_valid_q;
  logic [     ID_BITS-1:0] down_resp_id_q;
  logic [LINE_BYTES*8-1:0] down_resp_rdata_q;
  logic                    down_resp_error_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) down_resp_valid_q <= 1'b0;
    else down_resp_valid_q <= i_down_resp_valid;
    down_resp_id_q    <= i_down_resp_id;
    down_resp_rdata_q <= i_down_resp_rdata;
    down_resp_error_q <= i_down_resp_error;
  end

  // Downstream response decode: the DMA id names the entry in E_RESP.
  logic resp_hit;
  logic [LockBits-1:0] resp_sel;
  always_comb begin
    resp_hit = 1'b0;
    resp_sel = '0;
    for (int k = 0; k < int'(NUM_LOCK); k++) begin
      if (down_resp_valid_q && (state_q[k] == E_RESP) && (id_q[k] == down_resp_id_q)) begin
        resp_hit = 1'b1;
        resp_sel = LockBits'(k);
      end
    end
  end

  // ---------------------------------------------------------------------------
  // Entry state: each event identifies one entry. An entry's state permits
  // at most one event per cycle.
  // ---------------------------------------------------------------------------
  logic [NUM_LOCK-1:0] take_admit, take_inval, take_probe, take_issue, take_resp, take_req;
  (* keep = "true" *) logic [NUM_LOCK-1:0] state_early_en, req_free;
  logic [NUM_LOCK-1:0] state_en;
  entry_state_e state_low_d[NUM_LOCK], state_rest_d[NUM_LOCK], state_d[NUM_LOCK];
  always_comb begin
    for (int k = 0; k < int'(NUM_LOCK); k++) begin
      take_admit[k] = admit_fire && (admit_slot_q == LockBits'(k));
      take_inval[k] = inval_fire && (inval_slot_q == LockBits'(k));
      take_probe[k] = probe_fire && (probe_sel == LockBits'(k));
      take_issue[k] = issue_load && (issue_sel == LockBits'(k));
      take_resp[k] = resp_hit && (resp_sel == LockBits'(k));
      req_free[k] = i_dma_req_valid && free_any && (free_idx == LockBits'(k));
      take_req[k] = req_free[k] && !same_line_active;
      state_early_en[k] = take_admit[k] || take_inval[k] || take_probe[k] ||
          take_issue[k] || take_resp[k];
      state_en[k] = state_early_en[k] || ack_match[k] || take_req[k];
      state_low_d[k] = take_probe[k] ? E_PROBE_WAIT : take_inval[k] ? E_ISSUE : E_PROBE;
      state_rest_d[k] = take_resp[k] ? E_FREE : take_issue[k] ? E_RESP :
          ack_match[k] ? (write_q[k] ? E_INVAL : E_ISSUE) : state_low_d[k];
      state_d[k] = take_req[k] ? (i_dma_req_write ? E_ADMIT : E_PROBE) : state_rest_d[k];
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      for (int k = 0; k < int'(NUM_LOCK); k++) state_q[k] <= E_FREE;
      older_q               <= '0;
      admit_active_q        <= 1'b0;
      inval_active_q        <= 1'b0;
      o_dma_resp_valid      <= 1'b0;
      o_dma_resp_error      <= 1'b0;
      o_coh_release_valid   <= 1'b0;
      o_probe_release_valid <= 1'b0;
      out_valid_q           <= 1'b0;
    end else begin
      o_dma_resp_valid      <= 1'b0;
      o_coh_release_valid   <= 1'b0;
      o_probe_release_valid <= 1'b0;

      for (int k = 0; k < int'(NUM_LOCK); k++) begin
        if (state_en[k]) state_q[k] <= state_d[k];
      end

      // Latch the admit and inval presentations until they fire.
      if (admit_fire) begin
        admit_active_q <= 1'b0;
      end else if (!admit_active_q && admit_any) begin
        admit_active_q <= 1'b1;
        admit_slot_q   <= admit_sel;
      end
      if (inval_fire) begin
        inval_active_q <= 1'b0;
      end else if (!inval_active_q && inval_any) begin
        inval_active_q <= 1'b1;
        inval_slot_q   <= inval_sel;
      end

      if (out_fire) begin
        out_valid_q           <= 1'b0;
        o_probe_release_valid <= 1'b1;
        o_probe_release_id    <= probe_id_of(out_slot_q);
        if (out_write_q) begin
          o_coh_release_valid <= 1'b1;
          o_coh_release_slot  <= out_slot_q;
        end
      end
      if (issue_load) begin
        out_valid_q <= 1'b1;
        out_slot_q  <= issue_sel;
        out_write_q <= write_q[issue_sel];
        out_line_q  <= line_q[issue_sel];
        out_wdata_q <= wdata_q[issue_sel];
        out_wstrb_q <= write_q[issue_sel] ? wstrb_q[issue_sel] : '0;
        out_id_q    <= id_q[issue_sel];
      end
      if (resp_hit) begin
        o_dma_resp_valid <= 1'b1;
        o_dma_resp_id    <= id_q[resp_sel];
        o_dma_resp_rdata <= down_resp_rdata_q;
        o_dma_resp_error <= down_resp_error_q;
      end
      if (dma_req_fire) begin
        // The new entry is younger than every active entry.
        for (int k = 0; k < int'(NUM_LOCK); k++) older_q[k][free_idx] <= 1'b0;
        older_q[free_idx] <= entry_valid;
        line_q[free_idx]  <= in_line;
        write_q[free_idx] <= i_dma_req_write;
        wdata_q[free_idx] <= i_dma_req_wdata;
        wstrb_q[free_idx] <= i_dma_req_wstrb;
        id_q[free_idx]    <= i_dma_req_id;
      end
    end
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;

  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (i_probe_ack_valid && !ack_hit)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "dma_coherence_sequencer: probe acknowledgement %0d for no pending probe",
            i_probe_ack_id
        );
      if (down_resp_valid_q && !resp_hit)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "dma_coherence_sequencer: downstream response id %0d for no waiting entry",
            down_resp_id_q
        );
      if (dma_req_fire && i_dma_req_write && (i_dma_req_wstrb == '0))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("dma_coherence_sequencer: DMA write with empty strobes");
      if (admit_active_q && (state_q[admit_slot_q] != E_ADMIT))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("dma_coherence_sequencer: admit presented for an entry not in E_ADMIT");
      if (inval_active_q && (state_q[inval_slot_q] != E_INVAL))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("dma_coherence_sequencer: inval presented for an entry not in E_INVAL");
      for (int k = 0; k < int'(NUM_LOCK); k++) begin
        if (dma_req_fire && entry_valid[k] && (id_q[k] == i_dma_req_id))
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error("dma_coherence_sequencer: DMA id %0d reused while in flight", i_dma_req_id);
        for (int j = 0; j < int'(NUM_LOCK); j++) begin
          if ((j != k) && entry_valid[k] && entry_valid[j] && (older_q[k][j] == older_q[j][k]))
`ifdef FROST_SIM_ASSERTIONS
            assert (1'b0) else
`endif
            $error("dma_coherence_sequencer: entries %0d and %0d have no acceptance order", k, j);
        end
      end
    end
  end
`endif

endmodule : dma_coherence_sequencer
