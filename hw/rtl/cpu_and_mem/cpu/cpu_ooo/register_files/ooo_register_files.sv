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
 * Integer and FP architectural register files, read for dispatch and written
 * at ROB commit, plus the same-cycle bypass that forwards a register being
 * committed on the edge it is read.
 *
 * Both files have two write ports for two-wide commit: port 0 is slot 1
 * (rob_commit), port 1 is slot 2 (rob_commit_2). When both ports write the
 * same address the mwp_dist_ram LVT steers reads to the higher-numbered port.
 * That matches program order, because slot 2 carries tag T+1 and slot 1 tag T.
 * The bypass applies the same priority, port 1 over port 0, on the read
 * ports. Its hit compares start at registered qualifiers rather than at the
 * write ports.
 */

module ooo_register_files #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    // Use same-edge copies of packet source fields for bypass compares, for
    // fanout. i_bypass_src_addr must equal the read addresses.
    parameter bit SEPARATE_BYPASS_ADDR = 1'b0,
    // One more read port on each file, for a reader outside dispatch (the
    // misaligned-access engine). It has no write bypass: the reader reads only
    // after every write it depends on has landed.
    parameter bit EXTRA_READ_PORT = 1'b0,
    // Integer register width: XLEN, or a capability value with RVY.
    localparam int unsigned IntW = riscv_pkg::RVY ? riscv_pkg::ValW : XLEN
) (
    input logic i_clk,
    // CPU reset, read with RVY only: it returns every integer register to
    // the NULL capability (see int_rf_read_null).
    input logic i_rst,

    // ROB-commit write ports (port 0 = slot 1, port 1 = slot 2).
    input logic                          i_port0_int_we,
    input logic [                   4:0] i_port0_int_addr,
    input logic [              IntW-1:0] i_port0_int_data,
    input logic                          i_port1_int_we,
    input logic [                   4:0] i_port1_int_addr,
    input logic [              IntW-1:0] i_port1_int_data,
    input logic                          i_port0_fp_we,
    input logic [                   4:0] i_port0_fp_addr,
    input logic [riscv_pkg::FpWidth-1:0] i_port0_fp_data,
    input logic                          i_port1_fp_we,
    input logic [                   4:0] i_port1_fp_addr,
    input logic [riscv_pkg::FpWidth-1:0] i_port1_fp_data,

    // Registered bypass qualifiers, including delayed CSR writeback on port 0:
    //   i_bypass_pN_int_we == i_portN_int_we && |i_portN_int_addr
    //   i_bypass_pN_fp_we  == i_portN_fp_we
    //   i_bypass_pN_addr   == the active portN write address
    // During full flush, a qualifier may remain set for a masked write. Any
    // resulting bypass hit is harmless because that flush also kills dispatch.
    input logic       i_bypass_p0_int_we,
    input logic       i_bypass_p1_int_we,
    input logic       i_bypass_p0_fp_we,
    input logic       i_bypass_p1_fp_we,
    input logic [4:0] i_bypass_p0_addr,
    input logic [4:0] i_bypass_p1_addr,

    // Read source addresses (slot 1 / slot 2 at dispatch). Only the source
    // fields are read. Slot 2's rs1 field is cpu_ooo's dispatch_base2, which
    // for a steered move and LD pair is not the LD's own rs1 (MOV_LOAD_STEER).
    input riscv_pkg::from_id_to_ex_t i_from_id_to_ex,
    input riscv_pkg::from_id_to_ex_t i_from_id_to_ex_2,
    // SEPARATE_BYPASS_ADDR only: {slot-2 rs3, rs2, rs1, slot-1 rs3, rs2, rs1},
    // equal on every cycle to the packets' funct7[6:2], source_reg_2 and
    // source_reg_1 fields.
    input logic [29:0] i_bypass_src_addr,

    // Resolved (post-bypass) read results.
    output logic [              IntW-1:0] o_int_rf_dispatch_rs1_data,
    output logic [              IntW-1:0] o_int_rf_dispatch_rs2_data,
    output logic [              IntW-1:0] o_int_rf_dispatch_rs1_data_2,
    output logic [              IntW-1:0] o_int_rf_dispatch_rs2_data_2,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs1_data,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs2_data,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs3_data,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs1_data_2,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs2_data_2,
    output logic [riscv_pkg::FpWidth-1:0] o_fp_rf_dispatch_rs3_data_2,

    // Extra read port (EXTRA_READ_PORT): both files at one address.
    input  logic [                   4:0] i_extra_read_addr,
    output logic [              IntW-1:0] o_extra_int_read_data,
    // RVY only: the register the extra port reads has not been written since
    // reset, so the reader takes NULL in place of o_extra_int_read_data.
    // Without RVY it has no driver and no reader.
    output logic                          o_extra_int_read_null,
    output logic [riscv_pkg::FpWidth-1:0] o_extra_fp_read_data
);

  localparam int unsigned FpW = riscv_pkg::FpWidth;

  // --- Port aliases.
  logic            port0_int_we;
  logic [     4:0] port0_int_addr;
  logic [IntW-1:0] port0_int_data;
  logic            port1_int_we;
  logic [     4:0] port1_int_addr;
  logic [IntW-1:0] port1_int_data;
  logic            port0_fp_we;
  logic [     4:0] port0_fp_addr;
  logic [ FpW-1:0] port0_fp_data;
  logic            port1_fp_we;
  logic [     4:0] port1_fp_addr;
  logic [ FpW-1:0] port1_fp_data;
  logic            bypass_p0_int_we;
  logic            bypass_p1_int_we;
  logic            bypass_p0_fp_we;
  logic            bypass_p1_fp_we;
  logic [     4:0] bypass_p0_addr;
  logic [     4:0] bypass_p1_addr;
  assign bypass_p0_int_we = i_bypass_p0_int_we;
  assign bypass_p1_int_we = i_bypass_p1_int_we;
  assign bypass_p0_fp_we  = i_bypass_p0_fp_we;
  assign bypass_p1_fp_we  = i_bypass_p1_fp_we;
  assign bypass_p0_addr   = i_bypass_p0_addr;
  assign bypass_p1_addr   = i_bypass_p1_addr;
  assign port0_int_we   = i_port0_int_we;
  assign port0_int_addr = i_port0_int_addr;
  assign port0_int_data = i_port0_int_data;
  assign port1_int_we   = i_port1_int_we;
  assign port1_int_addr = i_port1_int_addr;
  assign port1_int_data = i_port1_int_data;
  assign port0_fp_we    = i_port0_fp_we;
  assign port0_fp_addr  = i_port0_fp_addr;
  assign port0_fp_data  = i_port0_fp_data;
  assign port1_fp_we    = i_port1_fp_we;
  assign port1_fp_addr  = i_port1_fp_addr;
  assign port1_fp_data  = i_port1_fp_data;

  riscv_pkg::from_id_to_ex_t from_id_to_ex, from_id_to_ex_2;
  assign from_id_to_ex   = i_from_id_to_ex;
  assign from_id_to_ex_2 = i_from_id_to_ex_2;

  // Separate source-address copies reduce bypass-compare fanout.
  logic [4:0] byp_rs1, byp_rs2, byp_rs3, byp_rs1_2, byp_rs2_2, byp_rs3_2;
  assign {byp_rs3_2, byp_rs2_2, byp_rs1_2, byp_rs3, byp_rs2, byp_rs1} =
      SEPARATE_BYPASS_ADDR ? i_bypass_src_addr :
      {from_id_to_ex_2.instruction.funct7[6:2], from_id_to_ex_2.instruction.source_reg_2,
       from_id_to_ex_2.instruction.source_reg_1, from_id_to_ex.instruction.funct7[6:2],
       from_id_to_ex.instruction.source_reg_2, from_id_to_ex.instruction.source_reg_1};

  // ===========================================================================
  // Register Files (read for dispatch, written at ROB commit)
  // ===========================================================================

  // Integer register file.
  localparam int unsigned IntRfWrPorts = 2;
  // Each dispatch slot reads rs1 and rs2 for the RAT.
  logic [           4*IntW-1:0] int_rf_read_data;
  logic [     IntRfWrPorts-1:0] int_rf_write_enable;
  logic [   IntRfWrPorts*5-1:0] int_rf_write_addr;
  logic [IntRfWrPorts*IntW-1:0] int_rf_write_data;
  logic                         int_rf_wb_bypass_dispatch_rs1;
  logic                         int_rf_wb_bypass_dispatch_rs2;
  logic                         int_rf_wb_bypass_dispatch_rs1_2;
  logic                         int_rf_wb_bypass_dispatch_rs2_2;
  logic [             IntW-1:0] int_rf_dispatch_rs1_data;
  logic [             IntW-1:0] int_rf_dispatch_rs2_data;
  logic [             IntW-1:0] int_rf_dispatch_rs1_data_2;
  logic [             IntW-1:0] int_rf_dispatch_rs2_data_2;

  assign int_rf_write_enable = {port1_int_we, port0_int_we};
  assign int_rf_write_addr   = {port1_int_addr, port0_int_addr};
  assign int_rf_write_data   = {port1_int_data, port0_int_data};

  generic_regfile #(
      .DATA_WIDTH(IntW),
      .NUM_READ_PORTS(4),
      .NUM_WRITE_PORTS(IntRfWrPorts),
      .HARDWIRE_ZERO(1)
  ) regfile_inst (
      .i_clk,
      .i_write_enable(int_rf_write_enable),
      .i_write_addr(int_rf_write_addr),
      .i_write_data(int_rf_write_data),
      .i_stall(1'b0),  // OOO: commit writes must not be blocked by front-end stall
      .i_read_addr({
        from_id_to_ex_2.instruction.source_reg_2,
        from_id_to_ex_2.instruction.source_reg_1,
        from_id_to_ex.instruction.source_reg_2,
        from_id_to_ex.instruction.source_reg_1
      }),
      .o_read_data(int_rf_read_data)
  );

  // RVY: every CPU reset clears every capability tag, and the integer
  // registers reset to the NULL capability (zero address, zero metadata, no
  // tag), which is the all-zero value. The register file is a RAM without a
  // reset, and a warm reset or a randomized start leaves it holding old or
  // arbitrary values, possibly tagged. One bit per register records a write
  // since reset; a register not yet written reads as NULL. int_rf_read_null
  // marks each dispatch read port's register as not yet written. Without RVY
  // it has no driver and each use is under a constant riscv_pkg::RVY test,
  // so the reads are the file's.
  logic [3:0] int_rf_read_null;
  if (riscv_pkg::RVY) begin : gen_rvy_reset_null
    logic [31:0] written_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) written_q <= '0;
      else begin
        if (port0_int_we && (|port0_int_addr)) written_q[port0_int_addr] <= 1'b1;
        if (port1_int_we && (|port1_int_addr)) written_q[port1_int_addr] <= 1'b1;
      end
    end
    // A flat vector, five bits a port: Yosys's Verilog frontend mis-reads a
    // multidimensional packed array declared in a generate block.
    logic [4*5-1:0] read_addr;
    assign read_addr = {
      from_id_to_ex_2.instruction.source_reg_2,
      from_id_to_ex_2.instruction.source_reg_1,
      from_id_to_ex.instruction.source_reg_2,
      from_id_to_ex.instruction.source_reg_1
    };
    for (genvar rp = 0; rp < 4; rp++) begin : gen_read
      assign int_rf_read_null[rp] = !written_q[read_addr[5*rp+:5]];
    end
    assign o_extra_int_read_null = !written_q[i_extra_read_addr];
  end

  // Slot-1 commit bypass uses same-cycle writes; port 1 wins a same-address hit.
  logic int_hit_dp_rs1_p1, int_hit_dp_rs1_p0;
  logic int_hit_dp_rs2_p1, int_hit_dp_rs2_p0;

  assign int_hit_dp_rs1_p1 = bypass_p1_int_we && (bypass_p1_addr == byp_rs1);
  assign int_hit_dp_rs1_p0 = bypass_p0_int_we && (bypass_p0_addr == byp_rs1);

  assign int_hit_dp_rs2_p1 = bypass_p1_int_we && (bypass_p1_addr == byp_rs2);
  assign int_hit_dp_rs2_p0 = bypass_p0_int_we && (bypass_p0_addr == byp_rs2);

  assign int_rf_wb_bypass_dispatch_rs1 = int_hit_dp_rs1_p1 || int_hit_dp_rs1_p0;
  assign int_rf_wb_bypass_dispatch_rs2 = int_hit_dp_rs2_p1 || int_hit_dp_rs2_p0;

  logic [IntW-1:0] int_bypass_data_dp_rs1;
  logic [IntW-1:0] int_bypass_data_dp_rs2;

  assign int_bypass_data_dp_rs1 = int_hit_dp_rs1_p1 ? port1_int_data : port0_int_data;
  assign int_bypass_data_dp_rs2 = int_hit_dp_rs2_p1 ? port1_int_data : port0_int_data;

  assign int_rf_dispatch_rs1_data = int_rf_wb_bypass_dispatch_rs1 ? int_bypass_data_dp_rs1 :
                                    ((riscv_pkg::RVY && int_rf_read_null[0]) ? '0 :
                                     int_rf_read_data[IntW-1:0]);
  assign int_rf_dispatch_rs2_data = int_rf_wb_bypass_dispatch_rs2 ? int_bypass_data_dp_rs2 :
                                    ((riscv_pkg::RVY && int_rf_read_null[1]) ? '0 :
                                     int_rf_read_data[2*IntW-1:IntW]);

  // Commit bypass for the slot-2 reads: same as slot 1.
  logic int_hit_dp_rs1_2_p1, int_hit_dp_rs1_2_p0;
  logic int_hit_dp_rs2_2_p1, int_hit_dp_rs2_2_p0;

  assign int_hit_dp_rs1_2_p1 = bypass_p1_int_we && (bypass_p1_addr == byp_rs1_2);
  assign int_hit_dp_rs1_2_p0 = bypass_p0_int_we && (bypass_p0_addr == byp_rs1_2);
  assign int_hit_dp_rs2_2_p1 = bypass_p1_int_we && (bypass_p1_addr == byp_rs2_2);
  assign int_hit_dp_rs2_2_p0 = bypass_p0_int_we && (bypass_p0_addr == byp_rs2_2);

  assign int_rf_wb_bypass_dispatch_rs1_2 = int_hit_dp_rs1_2_p1 || int_hit_dp_rs1_2_p0;
  assign int_rf_wb_bypass_dispatch_rs2_2 = int_hit_dp_rs2_2_p1 || int_hit_dp_rs2_2_p0;

  logic [IntW-1:0] int_bypass_data_dp_rs1_2;
  logic [IntW-1:0] int_bypass_data_dp_rs2_2;
  assign int_bypass_data_dp_rs1_2 = int_hit_dp_rs1_2_p1 ? port1_int_data : port0_int_data;
  assign int_bypass_data_dp_rs2_2 = int_hit_dp_rs2_2_p1 ? port1_int_data : port0_int_data;

  assign int_rf_dispatch_rs1_data_2 = int_rf_wb_bypass_dispatch_rs1_2 ? int_bypass_data_dp_rs1_2 :
                                      ((riscv_pkg::RVY && int_rf_read_null[2]) ? '0 :
                                       int_rf_read_data[3*IntW-1:2*IntW]);
  assign int_rf_dispatch_rs2_data_2 = int_rf_wb_bypass_dispatch_rs2_2 ? int_bypass_data_dp_rs2_2 :
                                      ((riscv_pkg::RVY && int_rf_read_null[3]) ? '0 :
                                       int_rf_read_data[4*IntW-1:3*IntW]);

  // FP register file, with the same two write ports as the integer file.
  localparam int unsigned FpRfWrPorts = 2;
  // Each dispatch slot reads FP rs1, rs2, and rs3 for the RAT.
  logic [          6*FpW-1:0] fp_rf_read_data;
  logic [    FpRfWrPorts-1:0] fp_rf_write_enable;
  logic [  FpRfWrPorts*5-1:0] fp_rf_write_addr;
  logic [FpRfWrPorts*FpW-1:0] fp_rf_write_data;
  logic                       fp_rf_wb_bypass_dispatch_rs1;
  logic                       fp_rf_wb_bypass_dispatch_rs2;
  logic                       fp_rf_wb_bypass_dispatch_rs3;
  logic                       fp_rf_wb_bypass_dispatch_rs1_2;
  logic                       fp_rf_wb_bypass_dispatch_rs2_2;
  logic                       fp_rf_wb_bypass_dispatch_rs3_2;
  logic [            FpW-1:0] fp_rf_dispatch_rs1_data;
  logic [            FpW-1:0] fp_rf_dispatch_rs2_data;
  logic [            FpW-1:0] fp_rf_dispatch_rs3_data;
  logic [            FpW-1:0] fp_rf_dispatch_rs1_data_2;
  logic [            FpW-1:0] fp_rf_dispatch_rs2_data_2;
  logic [            FpW-1:0] fp_rf_dispatch_rs3_data_2;

  assign fp_rf_write_enable = {port1_fp_we, port0_fp_we};
  assign fp_rf_write_addr   = {port1_fp_addr, port0_fp_addr};
  assign fp_rf_write_data   = {port1_fp_data, port0_fp_data};

  generic_regfile #(
      .DATA_WIDTH(FpW),
      .NUM_READ_PORTS(6),
      .NUM_WRITE_PORTS(FpRfWrPorts),
      .HARDWIRE_ZERO(0)
  ) fp_regfile_inst (
      .i_clk,
      .i_write_enable(fp_rf_write_enable),
      .i_write_addr(fp_rf_write_addr),
      .i_write_data(fp_rf_write_data),
      .i_stall(1'b0),  // OOO: commit writes must not be blocked by front-end stall
      .i_read_addr({
        from_id_to_ex_2.instruction.funct7[6:2],
        from_id_to_ex_2.instruction.source_reg_2,
        from_id_to_ex_2.instruction.source_reg_1,
        from_id_to_ex.instruction.funct7[6:2],
        from_id_to_ex.instruction.source_reg_2,
        from_id_to_ex.instruction.source_reg_1
      }),
      .o_read_data(fp_rf_read_data)
  );

  // FP commit bypass for the slot-1 reads: same structure as the integer one.
  logic fp_hit_dp_rs1_p1, fp_hit_dp_rs1_p0;
  logic fp_hit_dp_rs2_p1, fp_hit_dp_rs2_p0;
  logic fp_hit_dp_rs3_p1, fp_hit_dp_rs3_p0;

  assign fp_hit_dp_rs1_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs1);
  assign fp_hit_dp_rs1_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs1);
  assign fp_hit_dp_rs2_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs2);
  assign fp_hit_dp_rs2_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs2);
  assign fp_hit_dp_rs3_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs3);
  assign fp_hit_dp_rs3_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs3);

  assign fp_rf_wb_bypass_dispatch_rs1 = fp_hit_dp_rs1_p1 || fp_hit_dp_rs1_p0;
  assign fp_rf_wb_bypass_dispatch_rs2 = fp_hit_dp_rs2_p1 || fp_hit_dp_rs2_p0;
  assign fp_rf_wb_bypass_dispatch_rs3 = fp_hit_dp_rs3_p1 || fp_hit_dp_rs3_p0;

  logic [FpW-1:0] fp_bypass_data_dp_rs1, fp_bypass_data_dp_rs2, fp_bypass_data_dp_rs3;

  assign fp_bypass_data_dp_rs1 = fp_hit_dp_rs1_p1 ? port1_fp_data : port0_fp_data;
  assign fp_bypass_data_dp_rs2 = fp_hit_dp_rs2_p1 ? port1_fp_data : port0_fp_data;
  assign fp_bypass_data_dp_rs3 = fp_hit_dp_rs3_p1 ? port1_fp_data : port0_fp_data;

  assign fp_rf_dispatch_rs1_data = fp_rf_wb_bypass_dispatch_rs1 ? fp_bypass_data_dp_rs1 :
                                   fp_rf_read_data[FpW-1:0];
  assign fp_rf_dispatch_rs2_data = fp_rf_wb_bypass_dispatch_rs2 ? fp_bypass_data_dp_rs2 :
                                   fp_rf_read_data[2*FpW-1:FpW];
  assign fp_rf_dispatch_rs3_data = fp_rf_wb_bypass_dispatch_rs3 ? fp_bypass_data_dp_rs3 :
                                   fp_rf_read_data[3*FpW-1:2*FpW];

  // FP commit bypass for the slot-2 reads: same as slot 1.
  logic fp_hit_dp_rs1_2_p1, fp_hit_dp_rs1_2_p0;
  logic fp_hit_dp_rs2_2_p1, fp_hit_dp_rs2_2_p0;
  logic fp_hit_dp_rs3_2_p1, fp_hit_dp_rs3_2_p0;

  assign fp_hit_dp_rs1_2_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs1_2);
  assign fp_hit_dp_rs1_2_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs1_2);
  assign fp_hit_dp_rs2_2_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs2_2);
  assign fp_hit_dp_rs2_2_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs2_2);
  assign fp_hit_dp_rs3_2_p1 = bypass_p1_fp_we && (bypass_p1_addr == byp_rs3_2);
  assign fp_hit_dp_rs3_2_p0 = bypass_p0_fp_we && (bypass_p0_addr == byp_rs3_2);

  assign fp_rf_wb_bypass_dispatch_rs1_2 = fp_hit_dp_rs1_2_p1 || fp_hit_dp_rs1_2_p0;
  assign fp_rf_wb_bypass_dispatch_rs2_2 = fp_hit_dp_rs2_2_p1 || fp_hit_dp_rs2_2_p0;
  assign fp_rf_wb_bypass_dispatch_rs3_2 = fp_hit_dp_rs3_2_p1 || fp_hit_dp_rs3_2_p0;

  logic [FpW-1:0] fp_bypass_data_dp_rs1_2, fp_bypass_data_dp_rs2_2, fp_bypass_data_dp_rs3_2;
  assign fp_bypass_data_dp_rs1_2 = fp_hit_dp_rs1_2_p1 ? port1_fp_data : port0_fp_data;
  assign fp_bypass_data_dp_rs2_2 = fp_hit_dp_rs2_2_p1 ? port1_fp_data : port0_fp_data;
  assign fp_bypass_data_dp_rs3_2 = fp_hit_dp_rs3_2_p1 ? port1_fp_data : port0_fp_data;

  assign fp_rf_dispatch_rs1_data_2 = fp_rf_wb_bypass_dispatch_rs1_2 ? fp_bypass_data_dp_rs1_2 :
                                     fp_rf_read_data[4*FpW-1:3*FpW];
  assign fp_rf_dispatch_rs2_data_2 = fp_rf_wb_bypass_dispatch_rs2_2 ? fp_bypass_data_dp_rs2_2 :
                                     fp_rf_read_data[5*FpW-1:4*FpW];
  assign fp_rf_dispatch_rs3_data_2 = fp_rf_wb_bypass_dispatch_rs3_2 ? fp_bypass_data_dp_rs3_2 :
                                     fp_rf_read_data[6*FpW-1:5*FpW];

  // --- Output wiring.
  assign o_int_rf_dispatch_rs1_data = int_rf_dispatch_rs1_data;
  assign o_int_rf_dispatch_rs2_data = int_rf_dispatch_rs2_data;
  assign o_int_rf_dispatch_rs1_data_2 = int_rf_dispatch_rs1_data_2;
  assign o_int_rf_dispatch_rs2_data_2 = int_rf_dispatch_rs2_data_2;
  assign o_fp_rf_dispatch_rs1_data = fp_rf_dispatch_rs1_data;
  assign o_fp_rf_dispatch_rs2_data = fp_rf_dispatch_rs2_data;
  assign o_fp_rf_dispatch_rs3_data = fp_rf_dispatch_rs3_data;
  assign o_fp_rf_dispatch_rs1_data_2 = fp_rf_dispatch_rs1_data_2;
  assign o_fp_rf_dispatch_rs2_data_2 = fp_rf_dispatch_rs2_data_2;
  assign o_fp_rf_dispatch_rs3_data_2 = fp_rf_dispatch_rs3_data_2;

  // Copies of both files for the extra read port, written like the files
  // above.
  if (EXTRA_READ_PORT) begin : gen_extra_read
    generic_regfile #(
        .DATA_WIDTH(IntW),
        .NUM_READ_PORTS(1),
        .NUM_WRITE_PORTS(IntRfWrPorts),
        .HARDWIRE_ZERO(1)
    ) extra_int_regfile_inst (
        .i_clk,
        .i_write_enable(int_rf_write_enable),
        .i_write_addr(int_rf_write_addr),
        .i_write_data(int_rf_write_data),
        .i_stall(1'b0),
        .i_read_addr(i_extra_read_addr),
        .o_read_data(o_extra_int_read_data)
    );
    generic_regfile #(
        .DATA_WIDTH(FpW),
        .NUM_READ_PORTS(1),
        .NUM_WRITE_PORTS(FpRfWrPorts),
        .HARDWIRE_ZERO(0)
    ) extra_fp_regfile_inst (
        .i_clk,
        .i_write_enable(fp_rf_write_enable),
        .i_write_addr(fp_rf_write_addr),
        .i_write_data(fp_rf_write_data),
        .i_stall(1'b0),
        .i_read_addr(i_extra_read_addr),
        .o_read_data(o_extra_fp_read_data)
    );
  end else begin : gen_no_extra_read
    assign o_extra_int_read_data = '0;
    assign o_extra_fp_read_data  = '0;
  end

endmodule : ooo_register_files
