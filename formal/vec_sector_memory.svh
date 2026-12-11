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

`ifdef VEC_SECTOR_STRIDE
localparam bit FMemStride = 1'b1;
`else
localparam bit FMemStride = 1'b0;
`endif
localparam int FMemHalf = FMemStride ? 8 : 16;
localparam logic signed [14:0] FMemLower = FMemStride ? -15'sd8 : -15'sd16;
localparam logic signed [14:0] FMemUpper = FMemStride ? 15'sd8 : 15'sd16;
logic f_mem_sampled = 1'b0;
wire f_mem_first_page = ppn0_q == VmtPpnBits'(20'h83000);
wire f_mem_second_page = ppn0_q == VmtPpnBits'(20'h83100);
wire f_mem_prepared = m_valid_q || l_valid_q;
wire signed [14:0] f_mem_base = f_mem_first_page ? FMemLower : FMemUpper;
wire [PhysAddrBits-1:0] f_mem_address = f_mem_first_page ?
    PhysAddrBits'(64'h83000fe0) : PhysAddrBits'(64'h83100000);
logic f_mem_contexts, f_mem_buffers, f_mem_payloads;
always_comb begin
  f_mem_contexts = 1'b1;
  for (int c = 0; c < NumCtx; c++) begin
    f_mem_contexts &= !(ctx_live_q[c] || ctx_done_q[c]) ||
          (ctx_sector_q[c] && !ctx_store_q[c] && !ctx_free_vmt_q[c] && ctx_vd_q[c] == 5'd8);
  end
  f_mem_buffers = 1'b1;
  for (int s = 0; s < NumSlots; s++) begin
    f_mem_buffers &= !buf_valid_q[s] ||
          (!buf_store_q[s] && buf_sector_q[s] && buf_stride2_q[s] == FMemStride &&
           !buf_odd_word_q[s] && buf_vd_q[s] == 5'd8 &&
           (buf_vrf_base_q[s] == FMemLower || buf_vrf_base_q[s] == FMemUpper) &&
           buf_reg_lo_q[s] == buf_reg_hi_q[s] &&
           buf_reg_hi_q[s] <= (FMemStride ? 3'd0 : 3'd1));
  end
  f_mem_payloads = 1'b1;
  for (int q = 0; q < 2; q++) begin
    f_mem_payloads &= !pay_valid_q[q] || (!pay_write_q[q] && pay_mask_q[q] == '0 &&
          (pay_addr_q[q] == PhysAddrBits'(64'h83000fe0) ||
           pay_addr_q[q] == PhysAddrBits'(64'h83100000)));
  end
end
always_ff @(posedge i_clk) begin
  if (i_rst) f_mem_sampled <= 1'b0;
  else begin
    if (cmd_accept) f_mem_sampled <= 1'b1;
    p_memory_capture :
    assert (f_mem_sampled ?
          (!is_store_q && stride2_q == FMemStride && !odd_word_q &&
           eew_log2_q == (FMemStride ? 2'd2 : 2'd0) && vd_vs3_q == 5'd8 &&
           active_mask_q == i_active_mask && response_sector_q) :
          (issue_state_q == VMU_IDLE && !fatal_q && wb_state_q == WB_IDLE && !xw_en_q &&
           !(|ctx_live_q) && !(|ctx_done_q) && !(|buf_valid_q) && !(|pay_valid_q) &&
           !f_mem_environment_pending));
    p_memory_coordinates :
    assert (!f_mem_sampled ||
          (f_mem_first_page &&
           (first_vrf_byte_q == 0 || first_vrf_byte_q == (FMemStride ? 13'd4 : 13'd1)) &&
           last_vrf_byte_q == 13'(FMemHalf - 1) &&
           page_offset_q == (FMemStride ? 12'hfe8 : 12'hff0) + 12'(first_vrf_byte_q)) ||
          (f_mem_second_page && first_vrf_byte_q == 13'(FMemHalf) &&
           last_vrf_byte_q >= first_vrf_byte_q && last_vrf_byte_q < 13'(2 * FMemHalf) &&
           page_offset_q == 0));
    p_memory_issue_states :
    assert (!g_valid_q && !g_rd_valid_q && !g_cap_valid_q && !g_last_cap_q &&
          ((issue_state_q == VMU_IDLE && !a_valid_q && !m_valid_q && !l_valid_q) ||
           issue_state_q == VMU_FATAL ||
           (f_mem_sampled && ctx_live_q[iss_ctx_q] && ctx_issuing_q[iss_ctx_q] &&
            issue_state_q == VMU_ACTIVE && $onehot(
        {a_valid_q, m_valid_q, l_valid_q}
    ))));
    p_memory_one_sector :
    assert (!f_mem_sampled ||
          (end_sec_q == (f_mem_first_page ? 9'd127 : 9'd0) &&
           (!a_valid_q || cur_sec_q == end_sec_q)));
    p_memory_preparation :
    assert ((!m_valid_q ||
          (m_vrf_base_q == f_mem_base && m_vrf_base_rep_q == {4{f_mem_base}} &&
           m_reg_lo_q == m_reg_hi_q && m_reg_hi_q <= (FMemStride ? 3'd0 : 3'd1) &&
           m_pa_q == f_mem_address && m_last_q)) &&
          (!l_valid_q || (l_vrf_base_q == f_mem_base && l_reg_lo_q == l_reg_hi_q &&
           l_reg_hi_q <= (FMemStride ? 3'd0 : 3'd1) && l_pa_q == f_mem_address && l_last_q)));
    p_memory_contexts :
    assert (f_mem_contexts && !rec_valid_q && !rec_done_q && !rec_busy_q &&
            !(|buf_rec_q) && !(|pay_rec_q));
    p_memory_buffers : assert (f_mem_buffers);
    p_memory_payloads : assert (f_mem_payloads);
    p_memory_writeback :
    assert (wb_state_q != WB_BEAT ||
          (wb_vd_q == 5'd8 && wb_reg_cur_q == wb_reg_hi_q &&
           wb_reg_hi_q <= (FMemStride ? 3'd0 : 3'd1) &&
           (wb_vrf_base_q == FMemLower || wb_vrf_base_q == FMemUpper)));
    p_memory_write_address :
    assert (!xw_en_q || (xw_addr_q >= 5'd8 && xw_addr_q < (FMemStride ? 5'd9 : 5'd10)));
  end
end

logic f_flow_buffers, f_flow_payloads, f_flow_pairs, f_flow_data;
function automatic logic [255:0] f_flow_pattern(input logic second_page);
  logic [255:0] value;
  value = '0;
  for (int b = 0; b < 32; b++) begin
    if (!FMemStride || b < 16)
      value[8*b+:8] = ((second_page ? 8'h00 : 8'he0) +
            (FMemStride ? (8'(b / 4) << 3) + 8'(b % 4) : 8'(b))) ^ 8'h73;
  end
  f_flow_pattern = value;
endfunction
always_comb begin
  f_flow_buffers = 1'b1;
  f_flow_pairs = 1'b1;
  f_flow_data = 1'b1;
  for (int s = 0; s < NumSlots; s++) begin
    f_flow_buffers &= !buf_valid_q[s] ||
          (ctx_live_q[0] && !buf_ctx_q[s] && !ctx_issuing_q[0] &&
           (!FMemStride || buf_mask_q[s][31:16] == 0) &&
           buf_pa_q[s] == (buf_vrf_base_q[s] == FMemLower ?
                           PhysAddrBits'(64'h83000fe0) : PhysAddrBits'(64'h83100000)));
    f_flow_data &= !(buf_valid_q[s] && buf_ready_q[s]) || buf_data_q[s] == f_flow_pattern(
        buf_vrf_base_q[s] == FMemUpper
    );
    for (int t = s + 1; t < NumSlots; t++) f_flow_pairs &= !(buf_valid_q[s] && buf_valid_q[t]);
  end
  f_flow_payloads = 1'b1;
  for (int q = 0; q < 2; q++) begin
    f_flow_payloads &= !pay_valid_q[q] ||
          (q[0] == pay_rd_q && pay_slot_q[q] < SlotBits'(NumSlots) &&
           !pay_ctx_q[q] && buf_valid_q[pay_slot_q[q]] && !buf_ready_q[pay_slot_q[q]] &&
           pay_addr_q[q] == buf_pa_q[pay_slot_q[q]] && !f_mem_environment_pending &&
           wb_state_q == WB_IDLE && !xw_en_q);
  end
end
logic f_flow_output_data;
always_comb begin
  f_flow_output_data = 1'b1;
  for (int b = 0; b < 16; b++) begin
    logic [7:0] expected_byte;
    expected_byte = (8'hf0 + (FMemStride ?
              (8'(b / 4) << 3) + 8'(b % 4) :
              (8'(xw_addr_q - 5'd8) << 4) + 8'(b))) ^ 8'h73;
    f_flow_output_data &= !xw_be_q[b] || xw_data_q[8*b+:8] == expected_byte;
  end
end
always_ff @(posedge i_clk) begin
  if (!i_rst) begin
    p_flow_context :
    assert (!ctx_live_q[1] && !ctx_done_q[1] && !ctx_issuing_q[1] &&
          !(ctx_done_q[0] && ctx_live_q[0]) &&
          (!ctx_issuing_q[0] || (ctx_live_q[0] && issue_state_q != VMU_IDLE)));
    p_flow_empty :
    assert (ctx_live_q[0] ||
          (!(|buf_valid_q) && !(|pay_valid_q) && !f_mem_environment_pending &&
           wb_state_q == WB_IDLE && !xw_en_q && issue_state_q == VMU_IDLE));
    p_flow_issue :
    assert (issue_state_q == VMU_IDLE ||
          (!iss_ctx_q && !(|buf_valid_q) && !(|pay_valid_q) && !f_mem_environment_pending &&
           wb_state_q == WB_IDLE && !xw_en_q));
    p_flow_buffers : assert (f_flow_buffers && f_flow_pairs && !(|(buf_ready_q & ~buf_valid_q)));
    p_flow_payloads : assert (f_flow_payloads);
    p_flow_pending :
    assert (!f_mem_environment_pending ||
          (resp_slot < SlotBits'(NumSlots) && buf_valid_q[resp_slot] && !buf_ready_q[resp_slot] &&
           f_flow_response_addr == buf_pa_q[resp_slot] && !(|pay_valid_q) &&
           wb_state_q == WB_IDLE && !xw_en_q));
    p_flow_write_owner :
    assert (wb_state_q == WB_IDLE ||
          (wb_slot_q < SlotBits'(NumSlots) && buf_valid_q[wb_slot_q] && buf_ready_q[wb_slot_q] &&
           !wb_ctx_q && ctx_live_q[0] && wb_vrf_base_q == buf_vrf_base_q[wb_slot_q] &&
           (!FMemStride || wb_mask_q[31:16] == 0) &&
           !(|pay_valid_q) && !f_mem_environment_pending && !xw_en_q));
    p_flow_write_output :
    assert (!xw_en_q ||
          (!xw_ctx_q && ctx_live_q[0] && !(|buf_valid_q) && !(|pay_valid_q) &&
           !f_mem_environment_pending && wb_state_q == WB_IDLE));
    p_flow_buffer_data : assert (f_flow_data);
    p_flow_write_data :
    assert (wb_state_q == WB_IDLE || wb_data_q == f_flow_pattern(wb_vrf_base_q == FMemUpper));
    p_flow_output_data : assert (!xw_en_q || f_flow_output_data);
    p_flow_stride_mask : assert (!FMemStride || !l_valid_q || l_byte_mask_q[31:16] == 0);
    p_flow_slot_bound :
    assert (alloc_ptr_q < SlotBits'(NumSlots) &&
          alloc_ptr_next_q == ((alloc_ptr_q == SlotBits'(NumSlots - 1)) ?
                               SlotBits'(0) : alloc_ptr_q + SlotBits'(1)));
    p_flow_queue_pointers : assert ((pay_wr_q == pay_rd_q) == !(|pay_valid_q));
  end
end
