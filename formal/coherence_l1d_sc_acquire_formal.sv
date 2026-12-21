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

// EP0 carries both an SC and the retry of a disjoint read. The AMO that
// acquires for itself already owns the atomic state at LocalCheck's exit.
module coherence_l1d_sc_acquire_formal (
    input logic i_clk,
    input logic i_rst,
    input logic active,
    input logic i_fatal_stop,
    input logic acquire,
    input logic ep_zero,
    input logic read_op,
    input logic amo,
    input logic local_check,
    input logic read_miss,
    input logic request_live,
    input logic wb_free,
    input logic atomic_q,
    input logic stall
);
  logic past_valid = 1'b0;
  wire  miss = read_miss && !amo;

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    // The hart holds a fatal stop until reset. Request and response
    // inputs stay free, including writes and simultaneous probes.
    if (!past_valid) assume (i_rst);
    if (past_valid && !i_rst && $past(!i_rst && i_fatal_stop)) assume (i_fatal_stop);
    if (past_valid && !i_rst && active) begin
      if (acquire && ep_zero && read_op && !amo) p_acquire_zero_read : assert (!atomic_q);
      // Only the owning AMO can enter Acquire from a local read check.
      if (local_check && read_op) p_local_read_amo : assert (amo);
      // read_miss excludes shadow hits. With no atomic owner, the
      // phase transition must agree with both credits at the lookup.
      if (miss) p_read_stall : assert (stall == (atomic_q || request_live || !wb_free));
      if ($past(!i_rst && miss && !atomic_q))
        p_read_credit : assert (acquire == $past(!request_live && wb_free));
    end
  end
endmodule

bind coherence_l1d coherence_l1d_sc_acquire_formal sc_guard (
    .i_clk,
    .i_rst,
    .active,
    .i_fatal_stop,
    .acquire(phase_q == Acquire),
    .ep_zero(acq_ep_q == '0),
    .read_op(operation_q == ReadOp),
    .amo(selected_kind_q == ReadAMO),
    .local_check(phase_q == LocalCheck),
    .read_miss,
    .request_live,
    .wb_free,
    .atomic_q,
    .stall(perf_raw.slot_full_stall)
);
