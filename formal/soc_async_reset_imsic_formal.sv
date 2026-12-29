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

// Exercise the split-clock profile's write-side reset guard with both FIFO
// clocks tied together. The extra reset extension is a synthetic stress case.
module soc_async_reset_imsic_formal (
    input logic        i_clk,
    input logic        i_rst_core,
    input logic        i_soc_axi_rst,
    input logic        i_soc_cpu_rst,
    input logic        i_cpu_rst,
    input logic        i_local_fire,
    input logic [ 2:0] i_local_state,
    input logic        i_local_write,
    input logic        i_local_pbmt_alias,
    input logic [31:0] i_local_addr,
    input logic [ 7:0] i_data_we,
    input logic [63:0] i_data_wdata,
    input logic        i_aplic_msi_valid,
    input logic [55:0] i_aplic_msi_addr,
    input logic [31:0] i_aplic_msi_data
);
  // Must match soc_top.sv's ImsicWindowSel (0x4800_0000..0x481F_FFFF).
  localparam logic [10:0] ImsicWindowSel = 11'h240;
  localparam bit AsyncCpuClock = 1'b1;
  if (({ImsicWindowSel, 21'b0} != {riscv_pkg::ImsicFirstPage, 12'b0}) ||
      ({ImsicWindowSel, 21'h1F_FFFF} != {riscv_pkg::ImsicLastPage, 12'hFFF})) begin : g_chk_win
    $error("soc_async_reset_imsic_formal: ImsicWindowSel differs from riscv_pkg");
  end

  logic f_init_done = 1'b0;
  logic prev_soc_cpu_rst = 1'b1;
  logic prev_cpu_rst = 1'b1;
  logic prev_local_fire = 1'b0;
  always_ff @(posedge i_clk) begin
    f_init_done      <= 1'b1;
    prev_soc_cpu_rst <= i_soc_cpu_rst;
    prev_cpu_rst     <= i_cpu_rst;
    prev_local_fire  <= i_local_fire;
  end

  // The SoC registers both sources of AXI reset into rst_core on the
  // same edge. Its FIFO write reset is the OR of those two registers.
  // Classify complete histories without restricting the safety checks.
  wire resets_match = (!i_soc_axi_rst || i_rst_core) &&
      i_soc_cpu_rst == (i_rst_core || i_soc_axi_rst);
  logic matched_q = 1'b1;
  always_ff @(posedge i_clk) matched_q <= matched_q && resets_match;

  // Model independent soc_cpu_rst that may remain asserted even after rst_core drops.
  // Keep both sides of async_fifo paired on every reset assertion (never resetting
  // only one side), while allowing i_cpu_rst to stay asserted after release so the
  // FIFO can fill completely to msi_ready == 0.
  always_comb begin
    if (!f_init_done) begin
      assume (i_rst_core && i_soc_axi_rst && i_soc_cpu_rst && i_cpu_rst);
    end else begin
      assume (i_soc_cpu_rst >= (i_rst_core || i_soc_axi_rst));
      if (i_cpu_rst && !prev_cpu_rst) assume (i_soc_cpu_rst);
      if (i_soc_cpu_rst && !prev_soc_cpu_rst) assume (i_cpu_rst);
      if (i_soc_cpu_rst) assume (i_cpu_rst);
    end
  end

  wire local_imsic_pending = (i_local_state == 3'd4) && i_local_write && !i_local_pbmt_alias &&
      riscv_pkg::pma_device_quadrant(
      riscv_pkg::XLEN'(i_local_addr)
  ) && (i_local_addr[31:21] == ImsicWindowSel);

  logic msi_ready;
  // Mirror soc_top.sv's local_fire FSM and acceptance guard for pending IMSIC stores.
  always_comb begin
    if (f_init_done) begin
      // After local_fire completes in state 4, soc_top leaves state 4.
      if (prev_local_fire) assume (i_local_state != 3'd4);
      // Byte write enables only assert on an accepted local write in state 4.
      if (i_data_we != 8'h00) begin
        assume (i_local_fire && i_local_write && !i_local_pbmt_alias);
      end
      if (i_local_fire && (i_local_state != 3'd4 || i_soc_axi_rst ||
          (local_imsic_pending && !i_soc_cpu_rst && !msi_ready))) begin
        assume (1'b0);
      end
    end
  end

  logic imsic_sel_q = 1'b0;
  logic [31:0] data_addr_q = '0;
  logic [7:0] data_we_q = '0;
  logic [63:0] data_wdata_q = '0;

  always_ff @(posedge i_clk) begin
    if (AsyncCpuClock && i_soc_cpu_rst) begin
      imsic_sel_q <= 1'b0;
    end else begin
      imsic_sel_q <= riscv_pkg::pma_device_quadrant(riscv_pkg::XLEN'(i_local_addr)) &&
          (i_local_addr[31:21] == ImsicWindowSel);
    end
    data_addr_q  <= i_local_addr;
    data_we_q    <= i_rst_core ? 8'h00 : i_data_we;
    data_wdata_q <= i_data_wdata;
  end

  wire imsic_cpu_write = imsic_sel_q && ((data_we_q == 8'h0F) || (data_we_q == 8'hF0));
  wire aplic_msi_ready = !imsic_cpu_write &&
      (!AsyncCpuClock || (!local_imsic_pending && msi_ready));
  wire imsic_write = (!AsyncCpuClock || !i_soc_cpu_rst) &&
      (imsic_cpu_write ||
       (i_aplic_msi_valid && aplic_msi_ready && (i_aplic_msi_addr[55:32] == '0)));
  wire [31:0] imsic_write_addr = imsic_cpu_write ?
      {data_addr_q[31:3], data_we_q[4] ? 3'b100 : 3'b000} : i_aplic_msi_addr[31:0];
  wire [31:0] imsic_write_data = imsic_cpu_write ?
      (data_we_q[4] ? data_wdata_q[63:32] : data_wdata_q[31:0]) : i_aplic_msi_data;

  logic fifo_out_valid;
  logic [63:0] fifo_out_data;
  async_fifo #(
      .DATA_WIDTH(64),
      .DEPTH(8),
      .READY_MARGIN(0)
  ) messages (
      .i_limit('0),
      .o_occupancy(),
      .i_clk(i_clk),
      .i_rst(i_soc_cpu_rst),
      .i_data({imsic_write_addr, imsic_write_data}),
      .i_valid(imsic_write),
      .o_ready(msi_ready),
      .o_clk(i_clk),
      .o_rst(i_cpu_rst),
      .o_data(fifo_out_data),
      .o_valid(fifo_out_valid),
      .i_ready(1'b1)
  );

  logic saw_ext_fire_full = 1'b0;
  always_ff @(posedge i_clk) begin
    if (!f_init_done) begin
      saw_ext_fire_full <= 1'b0;
    end else if (i_soc_cpu_rst && !i_rst_core && i_local_fire && local_imsic_pending &&
                 !msi_ready && ((i_data_we == 8'h0F) || (i_data_we == 8'hF0)) &&
                 riscv_pkg::pma_device_quadrant(
            riscv_pkg::XLEN'(i_local_addr)
        ) && (i_local_addr[31:21] == ImsicWindowSel)) begin
      saw_ext_fire_full <= 1'b1;
    end
  end

  always_comb begin
    if (f_init_done) begin
      p_no_post_reset_imsic_drop : assert (!(!i_soc_cpu_rst && imsic_write) || msi_ready);
      p_reset_clears_imsic_sel : assert (!prev_soc_cpu_rst || !imsic_sel_q);
      p_no_stale_imsic_cpu_write_after_reset : assert (!prev_soc_cpu_rst || !imsic_cpu_write);
      c_ext_reset_fire_then_release :
      cover (saw_ext_fire_full && !i_soc_cpu_rst && !imsic_cpu_write);
    end
  end

  always @(posedge i_clk) begin
    if (f_init_done) begin
      // A core-only reset can allow local fire. The select and write
      // strobes must clear before the FIFO comes out of reset.
      c_core_reset_release :
      cover (matched_q && resets_match && !i_soc_cpu_rst && !imsic_sel_q && !imsic_cpu_write &&
             $past(
          i_rst_core && !i_soc_axi_rst && i_local_fire && local_imsic_pending && i_data_we == 8'h0F
      ));
      c_post_reset_imsic_write :
      cover (matched_q && resets_match && !i_soc_cpu_rst && !i_cpu_rst && $past(
          !i_soc_cpu_rst && !i_cpu_rst && i_local_fire && local_imsic_pending
      ) && imsic_cpu_write && imsic_write && msi_ready);
    end
  end
endmodule : soc_async_reset_imsic_formal
