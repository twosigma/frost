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

// A second, cold cluster takes an errored read without disturbing the
// successful snapshot sequence in the first cluster.
coh_d_t fault_request;
coh_g_t fault_grant;
coh_c_t fault_completion;
coh_u_t fault_release;
logic fault_ready, fault_g_valid, fault_c_ready, fault_u_valid;
logic fault_d, fault_read, fault_return, fault_stall, fault_g, fault_c, fault_u;
logic fault_mem, fault_write, fault_response, fault_fatal;
logic [4:0] fault_id, fault_response_id;
logic [5:0] fault_tid;
always_comb begin
  fault_request = '0;
  fault_request.addr = Address;
  fault_request.q = AgentKey;
  fault_request.size = 5;
  fault_request.opcode = coherence_pkg::DMARead;
  fault_completion = '0;
  fault_completion.q = AgentKey;
  fault_completion.addr = Address;
  fault_completion.tid = fault_tid;
  fault_completion.status = coherence_pkg::Error;
end
always_ff @(posedge i_clk) begin
  if (rst) begin
    fault_d <= 0;
    fault_read <= 0;
    fault_return <= 0;
    fault_response <= 0;
    fault_stall <= 0;
    fault_g <= 0;
    fault_c <= 0;
    fault_u <= 0;
  end else begin
    if (cycle_q >= 8 && fault_ready) fault_d <= 1;
    fault_response <= fault_mem;
    if (fault_mem) begin
      assert (!fault_write && !fault_read && fault_d);
      fault_response_id <= fault_id;
      fault_read <= 1;
    end
    if (fault_response) fault_return <= 1;
    if (fault_g_valid) begin
      assert (fault_return && !fault_g && fault_grant.error &&
          fault_grant.opcode == coherence_pkg::GrantData &&
          fault_grant.addr == Address && fault_grant.q == AgentKey);
      fault_stall <= 1;
      if (fault_stall) begin
        fault_g   <= 1;
        fault_tid <= fault_grant.tid;
      end
    end
    if (fault_stall && !fault_g) assert (fault_g_valid && fault_grant == $past(fault_grant));
    if (fault_g && !fault_c && fault_c_ready) fault_c <= 1;
    if (fault_u_valid) begin
      assert (fault_c && !fault_u && fault_release == {AgentKey, fault_tid, Address});
      fault_u <= 1;
    end
    assert (!fault_fatal && (cycle_q < 340 || fault_u));
    c_dma_fault :
    cover (fault_u && fault_c && fault_g && fault_stall && fault_return && fault_read);
  end
end
coherence_cluster_test_harness #(
    .L1D_MISSES(1),
    .L1D_CACHE_BYTES(FREE_SCHEDULE ? 64 : 256),
    .L1D_WAYS(FREE_SCHEDULE ? 1 : 4),
    .HOME_CACHE_BYTES(128),
    .HOME_WAYS(1),
    .HOME_COMPLETIONS(4),
    .HOME_RESULTS(2),
    .HOME_FILLS(1),
    .HOME_NUM_WB(2),
    .HOME_PREFETCH_SLOTS(0)
) fault_cluster (
    .i_clk(i_clk),
    .i_rst(rst),
    .i_cmo_valid(1'b0),
    .i_cmo_kind(2'd1),
    .i_cmo_addr('0),
    .o_cmo_ready(),
    .o_cmo_done(),
    .i_fatal_stop('0),
    .i_read_valid(1'b0),
    .i_read_id('0),
    .i_read_kind('0),
    .i_read_size(3'd3),
    .i_read_tag('0),
    .i_address('0),
    .o_read_valid(),
    .i_read_ready(1'b1),
    .o_read_id(),
    .o_read_data(),
    .o_read_error(),
    .i_write_mask('0),
    .i_write_data('0),
    .i_write_atomic('0),
    .i_write_sc('0),
    .i_write_zero(1'b0),
    .i_write_more(1'b0),
    .i_next_same(1'b0),
    .i_write_tag('0),
    .o_write_done(),
    .o_write_inflight(),
    .o_store_ready(),
    .o_pending_store(),
    .o_sc_write_pending(),
    .o_atomic_live(),
    .o_block_valid(),
    .o_block_addr(),
    .i_atomic_protected('0),
    .i_sc_valid('0),
    .o_sc_ready(),
    .i_sc_address('0),
    .i_sc_size('0),
    .i_sc_tag('0),
    .i_sc_commit('0),
    .o_sc_result_valid(),
    .i_sc_result_ready(1'b1),
    .o_sc_success(),
    .o_sc_error(),
    .o_sc_write_done(),
    .o_sc_write_tag(),
    .i_reservation_valid('0),
    .i_reservation_addr('0),
    .i_reservation_size('0),
    .i_maint_valid('0),
    .i_maint_line('0),
    .i_maint_address('0),
    .o_maint_done(),
    .o_cut_hold(),
    .o_cut_admit_valid(),
    .i_cut_admit_ready(1'b1),
    .o_cut_address(),
    .o_cut_inval_valid(),
    .i_cut_inval_done(1'b1),
    .o_cut_release(),
    .i_hold_grant('0),
    .i_hold_wa(1'b0),
    .i_hold_release(1'b0),
    .i_agent_valid(cycle_q >= 8 && !fault_d),
    .o_agent_ready(fault_ready),
    .i_agent_d(fault_request),
    .o_agent_g_valid(fault_g_valid),
    .i_agent_g_ready(fault_stall),
    .o_agent_g(fault_grant),
    .i_agent_c_valid(fault_g && !fault_c),
    .o_agent_c_ready(fault_c_ready),
    .i_agent_c(fault_completion),
    .o_agent_u_valid(fault_u_valid),
    .i_agent_u_ready(1'b1),
    .o_agent_u(fault_release),
    .o_mem_req_valid(fault_mem),
    .i_mem_req_ready(1'b1),
    .o_mem_req_write(fault_write),
    .o_mem_req_addr(),
    .o_mem_req_data(),
    .o_mem_req_mask(),
    .o_mem_req_id(fault_id),
    .i_mem_resp_valid(fault_response),
    .i_mem_resp_id(fault_response_id),
    .i_mem_resp_data('0),
    .i_mem_resp_error(1'b1),
    .o_probe_taken(),
    .o_probe_opcode(),
    .o_reply_taken(),
    .o_reply_state(),
    .o_reply_data_valid(),
    .o_reply_data(),
    .o_getm_taken(),
    .o_l1d_perf(),
    .o_l2_perf(),
    .o_l2_write_perf(),
    .o_live_stores(),
    .o_held_puts(),
    .o_load_grant(),
    .o_fatal(fault_fatal),
    .o_fatal_addr(),
    // The line client stays idle in these proofs.
    .i_line_req_valid(1'b0),
    .o_line_req_ready(),
    .i_line_req_write(1'b0),
    .i_line_req_addr('0),
    .i_line_req_data('0),
    .i_line_req_mask('0),
    .i_line_req_id('0),
    .o_line_resp_valid(),
    .o_line_resp_id(),
    .o_line_resp_data(),
    .o_line_resp_error()
);
