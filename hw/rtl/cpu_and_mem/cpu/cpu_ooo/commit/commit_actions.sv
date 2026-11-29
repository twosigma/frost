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

/*
 * Commit-time register writes, CSR handshakes, and retirement accounting.
 *
 * Route two ROB commits to the integer and FP files. Delayed CSR writeback
 * uses port 0 one cycle after commit. A write from outside the ROB
 * (i_aux_wb_*, the misaligned-access engine's load result) also uses port 0,
 * to either file, in a cycle with no commit or CSR writeback. Count
 * instructions whose own flush masks their registered commit through
 * i_retired_without_commit.
 */

module commit_actions #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,

    input riscv_pkg::reorder_buffer_commit_t                          i_rob_commit,
    input riscv_pkg::reorder_buffer_commit_t                          i_rob_commit_2,
    input logic                                                       i_rob_commit_valid,
    // The value a committing CSR instruction read: with RVY a capability
    // CSR's whole capability.
    input logic                              [   riscv_pkg::ValW-1:0] i_csr_read_data,
    // Registered in cpu_ooo: an instruction retired without a ROB commit in
    // the previous cycle.
    input logic                                                       i_retired_without_commit,
    // Registered port-0 write from outside the ROB.
    input logic                                                       i_aux_wb_valid = 1'b0,
    input logic                                                       i_aux_wb_fp = 1'b0,
    input logic                              [                   4:0] i_aux_wb_rd = '0,
    input logic                              [riscv_pkg::FpWidth-1:0] i_aux_wb_data = '0,

    // Regfile write ports (port 0 = slot 1 + delayed CSR, port 1 = slot 2).
    output logic                          o_port0_int_we,
    output logic [                   4:0] o_port0_int_addr,
    output logic [   riscv_pkg::ValW-1:0] o_port0_int_data,
    output logic                          o_port0_fp_we,
    output logic [                   4:0] o_port0_fp_addr,
    output logic [riscv_pkg::FpWidth-1:0] o_port0_fp_data,
    output logic                          o_port1_int_we,
    output logic [                   4:0] o_port1_int_addr,
    output logic [   riscv_pkg::ValW-1:0] o_port1_int_data,
    output logic                          o_port1_fp_we,
    output logic [                   4:0] o_port1_fp_addr,
    output logic [riscv_pkg::FpWidth-1:0] o_port1_fp_data,

    // CSR serialization handshakes + retire status.
    output logic       o_csr_commit_fire,
    output logic       o_csr_wb_pending,
    output logic       o_vld,
    output logic       o_pc_vld,
    output logic [1:0] o_instruction_retired_count
);

  localparam int unsigned FpW  = riscv_pkg::FpWidth;
  localparam int unsigned ValW = riscv_pkg::ValW;

  // Port aliases.
  riscv_pkg::reorder_buffer_commit_t                       rob_commit;
  riscv_pkg::reorder_buffer_commit_t                       rob_commit_2;
  logic                                                    rob_commit_valid;
  logic                              [riscv_pkg::ValW-1:0] csr_read_data;
  assign rob_commit       = i_rob_commit;
  assign rob_commit_2     = i_rob_commit_2;
  assign rob_commit_valid = i_rob_commit_valid;
  assign csr_read_data    = i_csr_read_data;

  logic            csr_commit_fire;
  logic            csr_wb_pending;
  logic [     4:0] csr_wb_dest_reg;

  // Regfile writes from ROB commit.
  // Port 1 (slot 2) wins same-address writes because it is younger than slot 1.
  // CSR writeback waits one cycle for the CSR file's registered read result.
  logic            port0_int_we;
  logic [     4:0] port0_int_addr;
  logic [ValW-1:0] port0_int_data;
  logic            port0_fp_we;
  logic [     4:0] port0_fp_addr;
  logic [ FpW-1:0] port0_fp_data;
  logic            port1_int_we;
  logic [     4:0] port1_int_addr;
  logic [ValW-1:0] port1_int_data;
  logic            port1_fp_we;
  logic [     4:0] port1_fp_addr;
  logic [ FpW-1:0] port1_fp_data;

  assign csr_commit_fire = rob_commit.valid && rob_commit.is_csr && !rob_commit.exception;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      csr_wb_pending  <= 1'b0;
      csr_wb_dest_reg <= '0;
    end else begin
      csr_wb_pending <= csr_commit_fire && rob_commit.dest_valid;
      if (csr_commit_fire && rob_commit.dest_valid) begin
        csr_wb_dest_reg <= rob_commit.dest_reg;
      end
    end
  end

  // Drive addresses and data independently of write enable. RAM ignores
  // them without a write. Bypass qualifiers can differ during full
  // flush, which also squashes the consuming dispatch (ooo_register_files).
  always_comb begin
    port0_int_we = 1'b0;
    port0_int_addr = csr_wb_pending ? csr_wb_dest_reg :
        i_aux_wb_valid ? i_aux_wb_rd : rob_commit.dest_reg;
    port0_int_data = csr_wb_pending ? ValW'(csr_read_data) :
        i_aux_wb_valid ? ValW'(i_aux_wb_data[XLEN-1:0]) : rob_commit.value;
    port0_fp_we = 1'b0;
    port0_fp_addr = i_aux_wb_valid ? i_aux_wb_rd : rob_commit.dest_reg;
    port0_fp_data = i_aux_wb_valid ? i_aux_wb_data : rob_commit.value[FpW-1:0];

    if (csr_wb_pending) begin
      port0_int_we = 1'b1;
    end else if (i_aux_wb_valid) begin
      if (i_aux_wb_fp) begin
        port0_fp_we = 1'b1;
      end else begin
        port0_int_we = 1'b1;
      end
    end else if (rob_commit_valid && rob_commit.dest_valid && !rob_commit.exception &&
                 !rob_commit.is_csr) begin
      if (rob_commit.dest_rf == 1'b0) begin
        port0_int_we = 1'b1;
      end else begin
        port0_fp_we = 1'b1;
      end
    end
  end

  always_comb begin
    port1_int_we   = 1'b0;
    port1_int_addr = rob_commit_2.dest_reg;
    port1_int_data = rob_commit_2.value;  // unconditional, as port 0
    port1_fp_we    = 1'b0;
    port1_fp_addr  = rob_commit_2.dest_reg;
    port1_fp_data  = rob_commit_2.value[FpW-1:0];

    // Slot 2 can never take an exception, be a CSR, or be serial (all
    // excluded by the ROB hazard gate).  Only the INT/FP dest case applies.
    if (rob_commit_2.valid && rob_commit_2.dest_valid) begin
      if (rob_commit_2.dest_rf == 1'b0) begin
        port1_int_we = 1'b1;
      end else begin
        port1_fp_we = 1'b1;
      end
    end
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst && csr_wb_pending) begin
      assert (!rob_commit.valid && !rob_commit_2.valid)
      else $error("CSR delayed writeback overlapped a valid ROB commit");
    end
    if (reset_seen_q && !i_rst && i_aux_wb_valid) begin
      p_aux_wb_alone : assert (!csr_wb_pending && !rob_commit_valid && !rob_commit_2.valid);
    end
    // The full flush for a retirement without a registered commit masks the
    // slot-1 ROB commit-valid signal when i_retired_without_commit arrives.
    if (reset_seen_q && !i_rst && i_retired_without_commit) begin
      assert (!rob_commit_valid)
      else $error("a retirement without commit overlapped a valid slot-1 ROB commit");
    end
  end
`endif

  // --- Instruction retire signal ---
  assign o_vld = rob_commit_valid && !rob_commit.exception;

  // Count both registered commits; slot 2 cannot retire an exception. A trap
  // take masks that cycle's raw commit on the following full-flush cycle, but
  // does not mask an older registered commit visible during the take. xRET,
  // taken-over WFI, FENCE.I, and SFENCE.VMA use i_retired_without_commit.
  logic [1:0] instruction_retired_count;
  always_comb begin
    instruction_retired_count = {1'b0, i_retired_without_commit};
    if (rob_commit_valid && !rob_commit.exception) begin
      instruction_retired_count = instruction_retired_count + 2'd1 + {1'b0, rob_commit_2.valid};
    end
  end

  // --- PC validity ---
  assign o_pc_vld = o_vld;

  // --- Output wiring.
  assign o_port0_int_we = port0_int_we;
  assign o_port0_int_addr = port0_int_addr;
  assign o_port0_int_data = port0_int_data;
  assign o_port0_fp_we = port0_fp_we;
  assign o_port0_fp_addr = port0_fp_addr;
  assign o_port0_fp_data = port0_fp_data;
  assign o_port1_int_we = port1_int_we;
  assign o_port1_int_addr = port1_int_addr;
  assign o_port1_int_data = port1_int_data;
  assign o_port1_fp_we = port1_fp_we;
  assign o_port1_fp_addr = port1_fp_addr;
  assign o_port1_fp_data = port1_fp_data;
  assign o_csr_commit_fire = csr_commit_fire;
  assign o_csr_wb_pending = csr_wb_pending;
  assign o_instruction_retired_count = instruction_retired_count;

endmodule : commit_actions
