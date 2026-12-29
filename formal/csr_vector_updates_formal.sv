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

// No reset or retirement assumptions. The checks start with the first
// sampled edge. Restrict only the covers to histories following reset.
module csr_vector_updates_formal (
    input logic i_clk,
    input logic i_rst,
    input riscv_pkg::vcfg_commit_t i_vcfg_commit,
    input logic i_vl_trim_valid,
    input logic [15:0] o_vec_vl,
    input logic i_csr_read_enable,
    input logic i_csr_write_enable,
    input logic [11:0] i_csr_address,
    input logic [2:0] i_csr_op,
    input logic [63:0] i_csr_write_data,
    input logic i_vec_fp_flags_valid,
    input logic [4:0] i_vec_fp_flags,
    input logic i_fp_flags_valid,
    input logic i_fp_dest_write,
    input logic [2:0] o_frm,
    input logic [4:0] fflags,
    input logic status_csr_write,
    input logic [1:0] mstatus_fs,
    input logic mstatus_mie
);
  logic sampled_q = 0, reset_q = 0, loaded_q = 0, clean_q = 0;
  wire idle = !i_vcfg_commit.valid && !i_vl_trim_valid;
  wire flags_write = i_vec_fp_flags_valid && i_csr_write_enable && i_csr_read_enable &&
                     !i_fp_flags_valid;
  wire frm_write = flags_write && i_csr_address == riscv_pkg::CsrFrm;
  wire status_write = flags_write && status_csr_write && i_csr_address == riscv_pkg::CsrMstatus;

  logic [2:0] next_frm;
  always_comb begin
    case (i_csr_op[1:0])
      2'b01:   next_frm = i_csr_write_data[2:0];
      2'b10:   next_frm = o_frm | i_csr_write_data[2:0];
      2'b11:   next_frm = o_frm & ~i_csr_write_data[2:0];
      default: next_frm = o_frm;
    endcase
  end

  // Install an ordinary nonzero VL, or write FS=Clean with MIE clear.
  // Follow with an unwritten record or an independent flag update.
  wire overlap = clean_q && !i_rst && idle && !i_fp_dest_write && i_vec_fp_flags == 5'd8 &&
                 fflags == 0 && mstatus_fs == 2'b10;
  always_ff @(posedge i_clk) begin
    sampled_q <= 1;
    reset_q <= i_rst;
    loaded_q <= reset_q && !i_rst && !i_csr_write_enable && !i_vl_trim_valid &&
        i_vcfg_commit.valid && !i_vcfg_commit.keep && !i_vcfg_commit.vill &&
        i_vcfg_commit.vtype == 0 && i_vcfg_commit.vlmax == 32 && i_vcfg_commit.vl == 7;
    clean_q <= reset_q && !i_rst && idle && status_csr_write &&
        i_csr_address == riscv_pkg::CsrMstatus && i_csr_op == riscv_pkg::CSR_RW &&
        i_csr_write_data == 64'h4000 && !i_vec_fp_flags_valid && !i_fp_dest_write &&
        !i_fp_flags_valid;

    if (sampled_q && !$past(i_rst)) begin
      // The record RAM can supply any bit pattern when valid is low.
      if ($past(idle)) p_vl_hold : assert ($stable(o_vec_vl));
      if ($past(frm_write)) p_frm_install : assert (o_frm == $past(next_frm));
      if ($past(frm_write || status_write)) begin
        p_flags : assert (fflags == $past(fflags | i_vec_fp_flags));
        p_dirty : assert (mstatus_fs == 2'b11);
      end
      c_unwritten :
      cover ($past(
          loaded_q && idle && i_vcfg_commit.vlmax > 256 &&
                   i_vcfg_commit.vl > i_vcfg_commit.vlmax && o_vec_vl == 7
      ) && o_vec_vl == 7);
      c_frm_and_flags :
      cover ($past(
          overlap && frm_write && o_frm == 0 && i_csr_op == riscv_pkg::CSR_RW &&
                   i_csr_write_data == 2
      ) && o_frm == 2 && fflags == 8 && mstatus_fs == 2'b11);
      c_status_and_flags :
      cover ($past(
          overlap && status_write && !mstatus_mie && i_csr_op == riscv_pkg::CSR_RS &&
                   i_csr_write_data == 8
      ) && mstatus_mie && fflags == 8 && mstatus_fs == 2'b11);
    end
  end
endmodule : csr_vector_updates_formal

bind csr_file csr_vector_updates_formal updates (.*);
