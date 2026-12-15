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

// Exercise the triggers in the original CPU contract, including the two
// arms of p_atomic_store_exclusive separately. The last goal deliberately
// tests whether a producer violation can ever reach that assertion.
logic [7:0] f_retired_ids_q;
logic f_local_grant_wait_q;
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    f_retired_ids_q <= 0;
    f_local_grant_wait_q <= 0;
  end else if (f_past_valid && active) begin
    if (o_read_valid && i_read_ready) f_retired_ids_q[o_read_id] <= 1;
    if (i_read_valid) f_retired_ids_q[i_read_id] <= 0;
    f_local_grant_wait_q <= atomic_q && atomic_local_q && atomic_sc_q &&
        atomic_granted_q && !atomic_written_q && !(|i_write_mask);
    c_boundary_id_reused : cover (i_read_valid && f_retired_ids_q[i_read_id]);
    c_boundary_sc_accept : cover (i_sc_valid && o_sc_ready);
    c_boundary_local_check : cover (phase_q == LocalCheck);
    c_boundary_delayed_sc :
    cover (f_local_grant_wait_q && |i_write_mask && i_write_atomic && i_write_sc && atomic_local_q);
    c_boundary_probe_checked :
    cover (i_p_valid && o_p_ready &&
        probe_in.opcode == coherence_pkg::ProbeRead && atomic_q && !atomic_local_q &&
        atomic_sc_q && sc_checked_q && probe_in.addr == acquisition_q.addr);
    c_boundary_sc_store_pressure : cover (i_sc_valid && o_sc_ready && store_push);
  end
end
