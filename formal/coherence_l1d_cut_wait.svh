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

// One invalidation and a competing CPU read. Only the partner controls
// admission and invalidation latency. Keep p_bounded_probe_age active even
// when the partner declines service forever.
logic f_sent_q, f_admit_stalled_q, f_inval_stalled_q;
coh_p_t f_wait_probe;
always_comb begin
  f_wait_probe = '0;
  f_wait_probe.opcode = coherence_pkg::ProbeInvalidate;
  f_wait_probe.addr = ADDR_WIDTH'(32'h80000000);
  assume (i_rst == !f_past_valid);
  assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
  assume (i_write_mask == 0 && !i_next_same && !i_write_more);
  assume (i_p_valid == (!i_rst && !f_sent_q) && i_p == f_wait_probe);
  assume (i_read_valid == probe_capture && i_read_kind == ReadLoad && i_read_id == 0);
  assume (i_address == ADDR_WIDTH'(32'h80000040) && i_read_ready);
  assume (!i_g_valid && !i_u_valid && !i_wa_valid && i_r_ready);
end

always_ff @(posedge i_clk) begin
  if (i_rst) begin
    f_sent_q <= 0;
    f_admit_stalled_q <= 0;
    f_inval_stalled_q <= 0;
  end else begin
    if (probe_capture) f_sent_q <= 1;
    if (cut_phase_q == CutAdmit && f_admit_age >= 3 && !i_cut_admit_ready) f_admit_stalled_q <= 1;
    if (cut_phase_q == CutInvalidate && f_inval_age >= 4 && !i_cut_inval_done)
      f_inval_stalled_q <= 1;
    if (f_past_valid && $past(
            !i_rst && ((cut_phase_q == CutAdmit && !i_cut_admit_ready) ||
        (cut_phase_q == CutInvalidate && !i_cut_inval_done))
        )) begin
      p_wait_owner : assert (probe_valid_q && o_cut_hold && !o_p_ready);
      p_wait_payload : assert ($stable(probe_q) && $stable(cut_phase_q) && $stable(o_cut_address));
    end
    c_boundary_cut_release : cover (f_admit_stalled_q && f_inval_stalled_q && o_cut_release);
  end
end
