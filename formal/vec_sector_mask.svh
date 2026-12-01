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

// Mask and write ownership facts for the two sector proof configurations.
localparam int FMaskShift = FMemStride ? 2 : 0;
function automatic logic [31:0] f_mask_reference(input logic second_page);
  logic [31:0] value;
  value = '0;
  for (int b = 0; b < 32; b++) begin
    if (second_page) begin
      if (13'(b + FMemHalf) >= first_vrf_byte_q && 13'(b + FMemHalf) <= last_vrf_byte_q)
        value[b] = active_mask_q[(b+FMemHalf)>>FMaskShift];
    end else if (b >= FMemHalf) begin
      if (13'(b - FMemHalf) >= first_vrf_byte_q && 13'(b - FMemHalf) <= last_vrf_byte_q)
        value[b] = active_mask_q[(b-FMemHalf)>>FMaskShift];
    end
  end
  f_mask_reference = value;
endfunction
logic f_mask_coordinates, f_mask_buffers;
logic [15:0] f_mask_output;
wire [2:0] f_mask_register = (FMemStride || f_mem_first_page) ? 3'd0 : 3'd1;
logic f_mask_written = 1'b0;
always_comb begin
  f_mask_coordinates = 1'b1;
  f_mask_buffers = 1'b1;
  for (int s = 0; s < NumSlots; s++) begin
    f_mask_coordinates &= !buf_valid_q[s] ||
        (buf_vrf_base_q[s] == f_mem_base && buf_reg_lo_q[s] == f_mask_register);
    f_mask_buffers &= !buf_valid_q[s] || buf_mask_q[s] == f_mask_reference(!f_mem_first_page);
  end
  f_mask_output = '0;
  for (int b = 0; b < 16; b++) begin
    if (FMemStride || f_mem_first_page) begin
      if (13'(b) >= first_vrf_byte_q && 13'(b) <= last_vrf_byte_q)
        f_mask_output[b] = active_mask_q[b>>FMaskShift];
    end else begin
      if (13'(16 + b) >= first_vrf_byte_q && 13'(16 + b) <= last_vrf_byte_q)
        f_mask_output[b] = active_mask_q[(16+b)>>FMaskShift];
    end
  end
end
always_ff @(posedge i_clk) begin
  if (i_rst) f_mask_written <= 1'b0;
  else begin
    if (cmd_accept) f_mask_written <= 1'b0;
    else if (o_xw_en) f_mask_written <= 1'b1;
    p_mask_coordinates : assert (f_mask_coordinates);
    p_mask_prepared :
    assert (issue_state_q != VMU_SEC_ALLOC || (prep_byte_mask_q == f_mask_reference(
        !f_mem_first_page
    ) && prep_reg_lo_q == f_mask_register));
    p_mask_issue_nonzero :
    assert (issue_state_q != VMU_SEC_ALLOC || ((|prep_byte_mask_q) && (|prep_byte_any_grp_q)));
    p_mask_buffers : assert (f_mask_buffers);
    p_mask_writeback :
    assert (wb_state_q == WB_IDLE ||
        (wb_vrf_base_q == f_mem_base && wb_reg_cur_q == f_mask_register &&
         wb_mask_q == f_mask_reference(
        !f_mem_first_page
    )));
    p_mask_output :
    assert (!xw_en_q || (xw_addr_q == 5'd8 + 5'(f_mask_register) && xw_be_q == f_mask_output));
    p_mask_no_fatal : assert (!fatal_q && issue_state_q != VMU_FATAL);
    p_mask_written_owner :
    assert (!f_mask_written ||
        (!(|buf_valid_q) && !(|pay_valid_q) && !ctx_issuing_q[0] &&
         wb_state_q == WB_IDLE && !xw_en_q && issue_state_q == VMU_IDLE));
    p_mask_not_lost :
    assert (!ctx_live_q[0] || ctx_issuing_q[0] ||
        (|buf_valid_q) || xw_en_q || f_mask_written || ctx_error_q[0] || ctx_cancel_now[0]);
    p_mask_done : assert (!o_done || ctx_error_q[0] || ctx_cancel_now[0] || f_mask_written);
  end
end
