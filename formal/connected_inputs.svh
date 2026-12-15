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

// Reset once. Supply a successful fetch window with the same sideband
// copies as the high provider. Bytes, bubbles and load latency are free.
logic started = 0;
localparam int SlotCount = 1 << riscv_pkg::CachedLoadSlotBits;
logic [SlotCount-1:0] outstanding;
wire [riscv_pkg::ImemSidebandWidth-1:0] lo_sb = riscv_pkg::imem_make_sideband(i_instr[31:0]);
wire [riscv_pkg::ImemSidebandWidth-1:0] hi_sb = riscv_pkg::imem_make_sideband(i_instr[63:32]);
wire alloc_a = rob_alloc_req.alloc_valid && rob_alloc_resp.alloc_ready;
wire alloc_b = rob_alloc_req_2.alloc_valid && rob_alloc_resp_2.alloc_ready;
always_ff @(posedge i_clk) begin
  started <= 1;
  assume (i_rst == !started);
  if (i_rst) outstanding <= 0;
  else begin
    assume (!i_fatal_stop && i_interrupts == '0 && !i_coh_admit_valid && !i_coh_inval_valid &&
        !i_cached_read_error && !i_walk_line_resp_error && !i_ma_line_resp_error &&
        !i_uncached_read_status && !i_uncached_write_status && !i_instr_fault0 && !i_instr_fault1);
    if (i_instr_valid) begin
      assume (i_served_high && i_instr_window_high && i_instr_pc_metadata_served_high &&
          i_instr_high == i_instr && i_instr_bank_sel_r == o_pc[2] &&
          i_served_word_high == o_pc[riscv_pkg::XLEN-1:2] &&
          i_served_last_word_high == i_served_word_high + 1 && !i_served_prev_word_valid_high);
      assume (i_instr_sideband == {hi_sb, lo_sb} && i_instr_word1_ready);
    end
    if (i_cached_read_valid) begin
      assume (outstanding[i_cached_read_id]);
      if (o_cached_read_ready) outstanding[i_cached_read_id] <= 0;
    end
    if ($past(!i_rst && i_cached_read_valid && !o_cached_read_ready))
      assume (i_cached_read_valid && i_cached_read_id == $past(
          i_cached_read_id
      ) && i_cached_read_data == $past(
          i_cached_read_data
      ));
    if (o_data_mem_cached_read_enable) outstanding[o_data_mem_cached_read_id] <= 1;
  end
end
for (genvar k = 0; k < 2; k++) begin : gen_predecode
  wire [riscv_pkg::ImemSidebandWidth-1:0] sb = (o_pc[2] == k) ? lo_sb : hi_sb;
  wire [3:0] meta = {
    sb[riscv_pkg::ImemSbPairableNativeHi],
    sb[riscv_pkg::ImemSbPairableCompressedHi],
    sb[riscv_pkg::ImemSbIsCompressedHi],
    sb[riscv_pkg::ImemSbIsCompressedLo]
  };
  always_ff @(posedge i_clk)
    if (!i_rst && i_instr_valid) begin
      assume (i_instr_pc_metadata_by_provider_parity[8+4*k+:4] == meta &&
          i_instr_pc_metadata[4*k+:4] == meta);
      assume (i_pc_pairability_by_provider_parity[4+2*k+:2] ==
          {sb[riscv_pkg::ImemSbPairableNativeLo], sb[riscv_pkg::ImemSbEvenLocalPairValid]});
      assume (i_slot2_start_valid_lo_by_provider_parity[2+k] ==
          sb[riscv_pkg::ImemSbSlot2StartValidLo]);
    end
end
