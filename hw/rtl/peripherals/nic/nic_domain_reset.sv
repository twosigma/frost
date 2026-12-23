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
 * nic_domain_reset: the far side of the NIC's reset handshake, one per MAC
 * clock domain (TX, RX).
 *
 * nic_mac_reset_ctrl sends a request and generation bit. cdc_reset_sync
 * captures the core reset and the request without a clock edge, so neither is
 * lost while the clock is absent. Two local flops sample each held level, and
 * o_domain_rst is a register driven from the samples. It is an ordinary
 * synchronous reset: it changes only on i_clk and is timed like any register.
 * It stays high through the request and for HOLD_CYCLES clocks after its
 * synchronized release.
 *
 * o_isolate rises one clock before o_domain_rst and falls with it. It is a
 * function of registers on this clock, so it never changes just before an
 * edge and every flop that samples a handoff sees the same decision. Use it to
 * stop handoffs in the clock before the reset.
 *
 * After HOLD_CYCLES with the request high, report its generation through
 * o_applied_gen and o_applied_valid. Valid stays low from core reset until
 * the first application, so an initial matching generation cannot falsely
 * acknowledge a request. Without a clock, the captured levels wait for its
 * return and no new generation is acknowledged.
 *
 * Core reset invalidates the acknowledgement even with no local clock.
 * The generation and counters clear once the local clock samples the reset.
 */
module nic_domain_reset #(
    parameter int unsigned HOLD_CYCLES = 8
) (
    input  logic i_clk,
    input  logic i_core_rst_async,
    input  logic i_req_async,
    input  logic i_gen_async,
    output logic o_domain_rst,
    output logic o_isolate,
    output logic o_in_reset,
    output logic o_applied_gen,
    output logic o_applied_valid
);
  localparam int unsigned CountBits = $clog2(HOLD_CYCLES + 1);

  logic core_arst, req_arst;
  cdc_reset_sync sync_core (
      .i_clk(i_clk),
      .i_arst(i_core_rst_async),
      .o_rst(core_arst),
      .o_rst_next()
  );
  cdc_reset_sync sync_req (
      .i_clk(i_clk),
      .i_arst(i_req_async),
      .o_rst(req_arst),
      .o_rst_next()
  );

  // A core reset may last a single core clock. Stretch its captured level
  // over the two samples and the reset register below, so the level cannot
  // fall before o_domain_rst rises. The request lasts until it is
  // acknowledged and needs no stretch.
  /* verilator lint_off SYNCASYNCNET */
  logic [2:0] core_hold_q;
  /* verilator lint_on SYNCASYNCNET */
  logic core_hold;
  always_ff @(posedge i_clk or posedge core_arst) begin
    if (core_arst) core_hold_q <= '1;
    else core_hold_q <= {core_hold_q[1:0], 1'b0};
  end
  assign core_hold = core_hold_q[2];

  // Both levels rise without a clock edge. Stage zero drives only stage one.
  (* ASYNC_REG = "TRUE" *) logic [1:0] core_sample_q, req_sample_q;
  always_ff @(posedge i_clk) begin
    core_sample_q <= {core_sample_q[0], core_hold};
    req_sample_q  <= {req_sample_q[0], req_arst};
  end
  logic core_rst, req_rst;
  assign core_rst = core_sample_q[1];
  assign req_rst  = req_sample_q[1];

  logic gen_s;
  cdc_sync sync_gen (
      .i_clk  (i_clk),
      .i_rst  (core_rst),
      .i_async(i_gen_async),
      .o_sync (gen_s)
  );

  // Preload the release hold while req_rst is high. A gap at release could
  // falsely report ready to the core before reset reasserted.
  // These counters reset synchronously and matter only while the clock runs.
  logic [CountBits-1:0] assert_cnt_q, release_cnt_q;
  logic applied_q, applied_valid_q;
  always_ff @(posedge i_clk) begin
    if (core_rst) begin
      assert_cnt_q  <= '0;
      release_cnt_q <= '0;
      applied_q     <= 1'b0;
    end else if (req_rst) begin
      release_cnt_q <= CountBits'(HOLD_CYCLES);
      if (assert_cnt_q != CountBits'(HOLD_CYCLES)) begin
        assert_cnt_q <= assert_cnt_q + 1'b1;
      end else begin
        applied_q <= gen_s;
      end
    end else begin
      assert_cnt_q <= '0;
      if (release_cnt_q != '0) release_cnt_q <= release_cnt_q - 1'b1;
    end
  end

  // A stopped clock can retain a generation that the core will request again.
  // Clear valid asynchronously, and keep it clear until the counters above
  // have sampled the same reset.
  always_ff @(posedge i_clk or posedge core_hold) begin
    if (core_hold) applied_valid_q <= 1'b0;
    else if (req_rst && assert_cnt_q == CountBits'(HOLD_CYCLES)) applied_valid_q <= 1'b1;
  end

  logic domain_rst_q;
  always_ff @(posedge i_clk) begin
    domain_rst_q <= core_rst || req_rst || (release_cnt_q != '0);
  end
  assign o_domain_rst = domain_rst_q;
  assign o_isolate = core_rst || req_rst || domain_rst_q;

  // The level reported back crosses into the core domain from its own flop,
  // apart from the reset's fanout. An absent clock leaves it stale, which the
  // controller's clock-ok input covers.
  logic in_reset_q;
  always_ff @(posedge i_clk) in_reset_q <= domain_rst_q;
  assign o_in_reset    = in_reset_q;
  assign o_applied_gen   = applied_q;
  assign o_applied_valid = applied_valid_q;
endmodule : nic_domain_reset
