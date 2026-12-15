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

// A reply consumes a previously issued slot. Dropped slots still own
// responses. A staged router request can be cancelled on a full flush and
// cannot reply while still awaiting acceptance. Other slots may reply.
logic f_may_be_staged_q, f_check_seen_q;
logic f_boundary_past_q = 0;
always_ff @(posedge i_clk) begin
  f_boundary_past_q <= 1;
  if (!i_rst_n) begin
    f_may_be_staged_q <= 0;
    f_check_seen_q <= 0;
  end else begin
    f_may_be_staged_q <= !i_flush_all && (mem_read_en || i_mem_request_pending);
    if (sq_check_payload_en) f_check_seen_q <= 1;
    if (i_mem_request_pending) begin
      assume (f_may_be_staged_q);
      assume (last_launch_cached_q ? cs_valid[last_launch_slot_q] : mem_outstanding);
    end
    if (i_mem_read_valid) begin
      if (resp_from_slot) begin
        assume (cs_valid[resp_slot]);
        assume (!(i_mem_request_pending && last_launch_cached_q &&
                  last_launch_slot_q == resp_slot));
      end else begin
        assume (mem_outstanding || drop_mem_response_pending);
        assume (!(i_mem_request_pending && !last_launch_cached_q));
      end
    end
    if (i_mem_read_valid && (i_flush_all || issued_entry_flushed || resp_drop))
      p_recovery_no_wakeup : assert (!accept_mem_response && !resp_bypass_fire);
    if (f_boundary_past_q && $past(i_rst_n && resp_from_slot && (i_flush_en || i_flush_all)))
      p_recovery_credit : assert (!cs_valid[$past(resp_slot)]);
    if (f_boundary_past_q && $past(
            i_rst_n && i_flush_all && i_mem_request_pending && last_launch_cached_q
        ))
      p_recovery_cancel : assert (!cs_valid[$past(last_launch_slot_q)]);
    c_recovery_younger :
    cover (i_flush_en && !i_flush_all && resp_from_slot &&
        !cs_drop[resp_slot] && !cs_spec[resp_slot] && lq_valid[cs_idx[resp_slot]] &&
        is_younger(
        cs_rob_tag[resp_slot], i_flush_tag, i_rob_head_tag
    ));
    c_recovery_pending :
    cover (i_flush_all && i_mem_request_pending &&
        last_launch_cached_q && cs_valid[last_launch_slot_q]);

    // Compare the actual registered index even on lookup, which has no
    // valid port at the cache boundary. Check the independent fill policy.
    if (f_check_seen_q)
      p_boundary_lookup :
      assert (sq_check_l0_lo_q == (sq_check_addr_q[5:3] ^ sq_check_addr_q[(3+L0IndexWidth)+:3]));
    p_boundary_fill : assert (cache_fill_write == cache_fill_valid);
    c_l0_cut :
    cover (cache_fill_pre && cache_fill_cut && !cache_fill_write && resp_from_slot && cut_first &&
        i_coherent_cut_capture_addr[XLEN-1:CohLineLsb] == resp_cs_addr[XLEN-1:CohLineLsb] &&
        !resp_inval_now && !i_coh_inval_valid);
    c_l0_fill : cover (cache_fill_write && |cache_fill_addr[(3+L0IndexWidth)+:3]);
    c_l0_amo : cover (amo_cache_inv && |l0_inval2_addr[(3+L0IndexWidth)+:3]);
  end
end
