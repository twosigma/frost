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

// Unbounded proof wrapper for coherence_d_fast_path: checks port mutual
// exclusion, transaction conservation (no loss or duplication across the fast
// and registered D ports), D-port header stability under backpressure, exact
// one-cycle-late write data and byte masks (D_DATA_LATE), and bounded wait
// across all sources with unconstrained i_hart_fast, alongside the DUT's own
// internal structural invariants.
module coherence_d_fast_path_formal #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned OTHERS = 3,
    localparam int unsigned Width = ADDR_WIDTH + 312
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_hart_valid,
    input logic [Width-1:0] i_hart,
    input logic i_hart_fast,
    input logic [OTHERS-1:0] i_valid,
    input logic [OTHERS-1:0][Width-1:0] i_payload,
    input logic i_d_ready,
    input logic i_fast_ready
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)

  logic o_hart_ready;
  logic [OTHERS-1:0] o_ready;
  logic o_d_valid, o_fast_valid;
  logic [Width-1:0] o_d, o_fast_d;

  coherence_d_fast_path #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .OTHERS(OTHERS)
  ) dut (
      .i_clk,
      .i_rst,
      .i_hart_valid,
      .o_hart_ready,
      .i_hart,
      .i_hart_fast,
      .i_valid,
      .o_ready,
      .i_payload,
      .o_d_valid,
      .i_d_ready,
      .o_d,
      .o_fast_valid,
      .i_fast_ready,
      .o_fast_d
  );

  coh_d_t hart_in, d_out, fast_out;
  coh_d_t other_in[OTHERS];
  assign hart_in  = i_hart;
  assign d_out    = o_d;
  assign fast_out = o_fast_d;
  for (genvar k = 0; k < OTHERS; k++) begin : gen_other
    assign other_in[k] = i_payload[k];
  end

  function automatic logic [ADDR_WIDTH+23:0] hdr(input coh_d_t p);
    hdr = {p.opcode, p.q, p.addr, p.offset, p.size, p.aq, p.non_alloc, p.maintenance};
  endfunction

  localparam int unsigned Ports = OTHERS + 1;

  // Shadow model tracking exact transaction conservation, late data, and fairness.
  logic f_past_valid = 1'b0;
  logic f_hart_fast_pending_q;
  coh_d_t f_hart_fast_pkt_q;
  logic f_last_admit_q;
  logic [31:0] f_last_mask_q;
  logic [255:0] f_last_wdata_q;
  logic [OTHERS:0][2:0] f_wait_accepts_q;

  wire fast_fire = o_fast_valid && i_fast_ready;
  wire d_fire = o_d_valid && i_d_ready;

  coh_d_t accepted_pkt;
  always_comb begin
    accepted_pkt = '0;
    if (fast_fire) accepted_pkt = hart_in;
    else if (d_fire) begin
      if (dut.held_ports_q[0]) accepted_pkt = hart_in;
      for (int k = 0; k < OTHERS; k++) if (dut.held_ports_q[k+1]) accepted_pkt = other_in[k];
    end
  end

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);

    // Input hold contract: each source holds valid + payload until its ready.
    // i_hart_fast stays unconstrained to cover dynamic fast-contract changes.
    if (f_past_valid && !$past(i_rst) && !i_rst) begin
      if ($past(i_hart_valid && !o_hart_ready)) begin
        assume (i_hart_valid);
        assume (i_hart == $past(i_hart));
      end
      for (int k = 0; k < OTHERS; k++) begin
        if ($past(i_valid[k] && !o_ready[k])) begin
          assume (i_valid[k]);
          assume (i_payload[k] == $past(i_payload[k]));
        end
      end
    end

    if (i_rst) begin
      f_hart_fast_pending_q <= 1'b0;
      f_hart_fast_pkt_q <= '0;
      f_last_admit_q <= 1'b0;
      f_last_mask_q <= '0;
      f_last_wdata_q <= '0;
      f_wait_accepts_q <= '0;
    end else begin
      f_hart_fast_pending_q <= fast_fire;
      if (fast_fire) f_hart_fast_pkt_q <= hart_in;

      f_last_admit_q <= fast_fire || d_fire;
      if (fast_fire || d_fire) begin
        f_last_mask_q  <= accepted_pkt.mask;
        f_last_wdata_q <= accepted_pkt.wdata;
      end

      // Bounded-wait counter: count D-port admissions while a source offers
      // continuously without being accepted.
      if (!i_hart_valid || o_hart_ready || fast_fire) f_wait_accepts_q[0] <= '0;
      else if (d_fire && !dut.held_ports_q[0]) f_wait_accepts_q[0] <= f_wait_accepts_q[0] + 1'b1;
      for (int k = 0; k < OTHERS; k++) begin
        if (!i_valid[k] || o_ready[k]) f_wait_accepts_q[k+1] <= '0;
        else if (d_fire) f_wait_accepts_q[k+1] <= f_wait_accepts_q[k+1] + 1'b1;
      end
    end

    if (f_past_valid && !i_rst) begin
      // 1. Mutual exclusion of fast port and D port.
      p_ports_mutex : assert (!(o_fast_valid && o_d_valid));

      // 2. Conservation (no loss or duplication) for the hart source.
      p_fast_pending_match : assert (dut.fast_taken_q == f_hart_fast_pending_q);
      if (f_hart_fast_pending_q) begin
        p_fast_must_pop : assert (o_hart_ready && i_hart_valid && i_hart == f_hart_fast_pkt_q);
        p_fast_no_dup_fast : assert (!o_fast_valid);
        p_fast_no_dup_d : assert (!dut.held_ports_q[0]);
      end else begin
        p_d_hart_pop : assert (o_hart_ready == (d_fire && dut.held_ports_q[0]));
      end
      if (fast_fire) begin
        p_fast_hdr_exact : assert (o_fast_d == i_hart && i_hart_valid && i_hart_fast);
        p_fast_not_in_d : assert (!dut.held_ports_q[0]);
      end
      if (d_fire && dut.held_ports_q[0])
        p_d_hart_hdr_exact : assert (hdr(d_out) == hdr(hart_in) && i_hart_valid);

      // 3. Exact conservation for all registered other sources.
      p_others_ready_onehot0 : assert ($onehot0(o_ready));
      for (int k = 0; k < OTHERS; k++) begin
        assert (o_ready[k] == (d_fire && dut.held_ports_q[k+1]));
        if (o_ready[k]) assert (hdr(d_out) == hdr(other_in[k]) && i_valid[k]);
      end

      // 4. D-port header hold contract while stalled.
      if (!$past(i_rst) && $past(o_d_valid && !i_d_ready)) begin
        p_d_valid_hold : assert (o_d_valid);
        p_d_hdr_hold : assert (hdr(d_out) == $past(hdr(d_out)));
      end

      // 5. D_DATA_LATE exactness on the cycle after any fast or D admission.
      if (f_last_admit_q) begin
        p_late_mask_exact : assert (d_out.mask == f_last_mask_q);
        p_late_wdata_exact : assert (d_out.wdata == f_last_wdata_q);
      end

      // 6. Bounded wait (at most OTHERS+1 D-port accepts while offering).
      for (int p = 0; p <= OTHERS; p++) assert (f_wait_accepts_q[p] <= 3'(OTHERS + 1));

      // 7. Corner reachability covers.
      c_fast_and_latch_other : cover (fast_fire && |dut.next_held[Ports-1:1]);
      c_fast_then_d_same_next : cover (f_hart_fast_pending_q && d_fire);
      c_d_then_fast_next : cover (!$past(i_rst) && $past(d_fire) && fast_fire);
      c_hart_fallback_to_d : cover (d_fire && dut.held_ports_q[0]);
      c_hart_fast_toggled :
      cover (!$past(
          i_rst
      ) && $past(
          i_hart_valid && !o_hart_ready && !i_hart_fast
      ) && i_hart_fast && fast_fire);
    end
  end
endmodule
