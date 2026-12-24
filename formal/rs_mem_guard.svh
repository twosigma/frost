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

// The back-to-back guard of tomasulo_wrapper, restated from its rule. FP work
// that overlaps two resident memory operations closes it. With
// MEM_RS_FP_STORE_SCOPE, one of them must also be an FP store. It reopens
// after sixteen consecutive cycles without the overlap, or after four with
// MEM_RS_FP_COOLDOWN_SHORT.
localparam logic [4:0] GuardQuiet = MEM_RS_FP_COOLDOWN_SHORT ? 5'd4 : 5'd16;
wire guard_fp_work = !o_fp_rs_empty || fp_rs_issue_staged || fp_busy || fp_pipe_active ||
    fp_adapter_result_pending || fp_pipe_adapter_result_pending;
wire guard_overlap = guard_fp_work && o_mem_rs_count > 1;
wire guard_close = MEM_RS_FP_STORE_SCOPE ? (guard_overlap && mem_rs_has_fp_store) : guard_overlap;

// Consecutive edges without the overlap, up to GuardQuiet.
logic guard_sampled = 1'b0;
logic [4:0] guard_quiet_run;
always_ff @(posedge i_clk) begin
  guard_sampled <= 1'b1;
  if (!i_rst_n) begin
    guard_quiet_run <= GuardQuiet;
  end else begin
    if (guard_close) guard_quiet_run <= '0;
    else if (guard_quiet_run != GuardQuiet) guard_quiet_run <= guard_quiet_run + 1'b1;
  end
end

always_comb begin
  if (!guard_sampled) a_guard_reset : assume (!i_rst_n);
  p_guard_contention : assert (fp_mem_contention == guard_close);
  p_guard_allow_next :
  assert (int_b2b_allow_next == (!guard_close && b2b_quiet_count_q == GuardQuiet - 5'd1));
  if (guard_sampled) begin
    p_guard_quiet_range : assert (guard_quiet_run <= GuardQuiet);
    p_guard_quiet_count :
    assert (b2b_quiet_count_q ==
            (guard_quiet_run == GuardQuiet ? GuardQuiet - 5'd1 : guard_quiet_run));
    p_guard_allow : assert (int_b2b_allow_q == (guard_quiet_run == GuardQuiet));
    p_guard_admission :
    assert (int_b2b_lane_admitted ==
            (int_b2b_lane_valid & {(2 * IntB2bExportsWidth) {int_b2b_allow_q}}));
  end
  if (guard_sampled && i_rst_n) begin
    c_guard_closes : cover (guard_close && int_b2b_allow_q);
  end
end

if (MEM_RS_FP_STORE_SCOPE) begin : gen_guard_scoped
  // Two memory operations without an FP store leave the guard open.
  always_comb begin
    if (guard_sampled && i_rst_n)
      c_guard_scope_open : cover (guard_overlap && !guard_close && int_b2b_allow_q);
  end
end else begin : gen_guard_broad
  // MEM_RS does not track FP stores and reports none.
  always_comb p_guard_flag_off : assert (!mem_rs_has_fp_store);
end

if (MEM_RS_FP_COOLDOWN_SHORT) begin : gen_guard_short
  // Four quiet cycles are few enough to reach reopening from reset, and an
  // overlap on the edge that would have reopened the guard.
  logic guard_was_closed;
  always_ff @(posedge i_clk) guard_was_closed <= i_rst_n && (guard_was_closed || !int_b2b_allow_q);
  always_comb begin
    if (guard_sampled && i_rst_n) begin
      c_guard_reopens : cover (guard_was_closed && int_b2b_allow_q);
      c_guard_restarts : cover (guard_close && guard_quiet_run == GuardQuiet - 5'd1);
    end
  end
end
