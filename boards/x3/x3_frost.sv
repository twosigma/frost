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

// X3 board wrapper: CPU clocks, DDR4, NIC transceiver, and FROST subsystem.
module x3_frost #(
    // CPU clock divider for functional-testing builds (build.py
    // --cpu-clock-div exports it as FROST_CPU_CLK_DIV and synthesis passes
    // it as a generic). It divides the 322.265625 MHz CPU clock and its /4
    // clock; the DDR4 and NIC transceiver clocks are unaffected.
    parameter int unsigned CPU_CLK_DIV = 1,

    // Profiling counters (build.py --perf-counters exports FROST_PERF_COUNTERS
    // and synthesis passes it as a generic): 1 includes them; build.py's
    // default is 0 at every clock divider.
    parameter int unsigned PERF_COUNTERS = 0,
    // Number of 32-byte Normal-memory instruction-cache lines.
    parameter int unsigned NORMAL_FETCH_LINES = 256,
    parameter int unsigned L2_NUM_WB = 4,
    // The vector unit and its misa.V advertisement. build.py --no-vector
    // synthesizes both as 0.
    parameter bit VECTOR = 1'b1,
    // Vector register length in bits with VECTOR.
    parameter int unsigned VLEN = 256,
    parameter bit VECTOR_ADVERTISE = VECTOR,
    parameter int unsigned VECTOR_FP_LANES = (VLEN >= 256) ? 4 : 2
) (
    input logic i_sysclk_n,  // Differential system clock negative
    input logic i_sysclk_p,  // Differential system clock positive (300 MHz)

    output logic o_uart_tx,  // UART transmit for debug console
    input  logic i_uart_rx,  // UART receive for debug console input

    // Dedicated DDR4 system clock (300 MHz differential, AN27/AN28)
    input logic default_300mhz_clk0_clk_p,
    input logic default_300mhz_clk0_clk_n,

    // DDR4 SDRAM (pins constrained in constr/x3.xdc)
    output logic [16:0] ddr4_sdram_c0_adr,
    output logic        ddr4_sdram_c0_act_n,
    output logic [ 1:0] ddr4_sdram_c0_ba,
    output logic [ 0:0] ddr4_sdram_c0_bg,
    output logic        ddr4_sdram_c0_ck_c,
    output logic        ddr4_sdram_c0_ck_t,
    output logic        ddr4_sdram_c0_cke,
    output logic        ddr4_sdram_c0_cs_n,
    inout  wire  [ 8:0] ddr4_sdram_c0_dm_n,
    inout  wire  [71:0] ddr4_sdram_c0_dq,
    inout  wire  [ 8:0] ddr4_sdram_c0_dqs_c,
    inout  wire  [ 8:0] ddr4_sdram_c0_dqs_t,
    output logic        ddr4_sdram_c0_odt,
    output logic        ddr4_sdram_c0_reset_n,

    // NIC transceiver, quad 231 (pins constrained in constr/x3.xdc): the
    // 161.1328125 MHz Ethernet reference clock (MGTREFCLK0, P9/P8) and GTY
    // channel X0Y28 (TX J7/J6, RX K4/K3), lane 1 of the DSFP28 cage
    // labelled 2.
    input  logic i_nic_refclk_p,
    input  logic i_nic_refclk_n,
    input  logic i_nic_rxp,
    input  logic i_nic_rxn,
    output logic o_nic_txp,
    output logic o_nic_txn,

    // CPU clock transceiver, GTY channel X0Y29 of quad 231 (TX H5/H4, RX
    // J2/J1). It carries no data: TX is held in electrical idle.
    input  logic i_cpu_clock_rxp,
    input  logic i_cpu_clock_rxn,
    output logic o_cpu_clock_txp,
    output logic o_cpu_clock_txn
);

  // CPU_CLK_DIV 1 and 2 use the GTY's 322.265625 MHz TXOUTCLK through BUFG_GT.
  // Dividers 3 and 4 use the MMCM: 300 MHz / 8 * 34.375 / (4 * CPU_CLK_DIV).
  // Their CPU/4 clocks need divisors 12 and 16, beyond BUFG_GT's maximum of 8.
  // The CPU GTY channel runs in all builds because its pins are board ports.
  localparam bit CpuClockFromGty = CPU_CLK_DIV <= 2;
  localparam int unsigned CpuClkHz = 322_265_625 / CPU_CLK_DIV;
  logic main_clock, divided_clock_by_4;
  // The CPU clock is running and stable: from the transceiver's supervisor
  // (falls without a clock edge, rises on main_clock), or the MMCM lock.
  logic cpu_clock_locked;
  logic differential_clock_300mhz_buffered;

  IBUFDS differential_input_buffer_300mhz (
      .I (i_sysclk_p),
      .IB(i_sysclk_n),
      .O (differential_clock_300mhz_buffered)
  );

  // Share quad 231's reference buffer between NIC QPLL0 and CPU CPLL.
  // Both reset controllers use the 300 MHz input divided by two; this clock
  // runs from configuration independently of either transceiver or the MMCM.
  logic gty_refclk, freerun_clk;
  IBUFDS_GTE4 #(
      .REFCLK_EN_TX_PATH (1'b0),
      .REFCLK_HROW_CK_SEL(2'b00),
      .REFCLK_ICNTL_RX   (2'b00)
  ) gty_refclk_buffer (
      .I    (i_nic_refclk_p),
      .IB   (i_nic_refclk_n),
      .CEB  (1'b0),
      .O    (gty_refclk),
      .ODIV2()
  );

  BUFGCE_DIV #(
      .BUFGCE_DIVIDE  (2),
      .IS_CE_INVERTED (1'b0),
      .IS_CLR_INVERTED(1'b0),
      .IS_I_INVERTED  (1'b0)
  ) freerun_clock_buffer (
      .O  (freerun_clk),
      .CE (1'b1),
      .CLR(1'b0),
      .I  (differential_clock_300mhz_buffered)
  );

  if (CpuClockFromGty) begin : gen_gty_cpu_clock
    x3_cpu_clock_gty #(
        .CPU_CLK_DIV(CPU_CLK_DIV)
    ) cpu_clock_source (
        .i_refclk     (gty_refclk),
        .i_freerun_clk(freerun_clk),
        .i_rxp        (i_cpu_clock_rxp),
        .i_rxn        (i_cpu_clock_rxn),
        .o_txp        (o_cpu_clock_txp),
        .o_txn        (o_cpu_clock_txn),
        .o_clk        (main_clock),
        .o_clk_div4   (divided_clock_by_4),
        .o_locked     (cpu_clock_locked)
    );
  end else begin : gen_mmcm_cpu_clock
    logic gty_clock_unused, gty_clock_div4_unused, gty_clock_locked_unused;
    x3_cpu_clock_gty #(
        .CPU_CLK_DIV(CPU_CLK_DIV)
    ) cpu_clock_source (
        .i_refclk     (gty_refclk),
        .i_freerun_clk(freerun_clk),
        .i_rxp        (i_cpu_clock_rxp),
        .i_rxn        (i_cpu_clock_rxn),
        .o_txp        (o_cpu_clock_txp),
        .o_txn        (o_cpu_clock_txn),
        .o_clk        (gty_clock_unused),
        .o_clk_div4   (gty_clock_div4_unused),
        .o_locked     (gty_clock_locked_unused)
    );

    // VCO: 300 MHz / 8 * 34.375 = 1289.0625 MHz.
    // CPU: 1289.0625 MHz / (4 * CPU_CLK_DIV).
    localparam real CpuClkOutDivide = 4.0 * CPU_CLK_DIV;
    logic clock_feedback, clock_from_mmcm, mmcm_locked;
    MMCME2_ADV #(
        .CLKIN1_PERIOD   (3.333),           // Input period: 1/300MHz = 3.333ns
        .DIVCLK_DIVIDE   (8),
        .CLKFBOUT_MULT_F (34.375),
        .CLKOUT0_DIVIDE_F(CpuClkOutDivide)
    ) mixed_mode_clock_manager (
        .CLKIN1  (differential_clock_300mhz_buffered),
        .CLKFBIN (clock_feedback),
        .CLKFBOUT(clock_feedback),
        .CLKOUT0 (clock_from_mmcm),
        .RST     (1'b0),                                // Don't reset MMCM
        .PWRDWN  (1'b0),                                // Don't power down
        .CLKIN2  (1'b0),
        .CLKINSEL(1'b1),                                // Select CLKIN1
        .LOCKED  (mmcm_locked)
    );
    assign cpu_clock_locked = mmcm_locked;

    // Global clock buffer for the undivided main clock.
    BUFGCE_DIV #(
        .BUFGCE_DIVIDE  (1),
        .IS_CE_INVERTED (1'b0),
        .IS_CLR_INVERTED(1'b0),
        .IS_I_INVERTED  (1'b0)
    ) main_clock_buffer (
        .O(main_clock),
        .CE(1'b1),  // Clock enable always active
        .CLR(1'b0),  // Clear never active
        .I(clock_from_mmcm)
    );

    // Global clock buffer for the divide-by-4 JTAG/UART clock.
    BUFGCE_DIV #(
        .BUFGCE_DIVIDE  (4),
        .IS_CE_INVERTED (1'b0),
        .IS_CLR_INVERTED(1'b0),
        .IS_I_INVERTED  (1'b0)
    ) divided_clock_buffer (
        .O(divided_clock_by_4),
        .CE(1'b1),  // Clock enable always active
        .CLR(1'b0),  // Clear never active
        .I(clock_from_mmcm)
    );
  end

  // The GTY supplies independent 161.13 MHz TX and recovered RX MAC clocks,
  // received raw words, clock and signal status, and PHY status; the NIC
  // supplies PHY control.
  logic nic_tx_clk, nic_rx_clk, nic_tx_clk_ok, nic_rx_clk_ok, nic_rx_signal_ok, nic_rx_raw_valid;
  logic nic_tx_raw_valid, nic_rx_block_lock;
  logic [63:0] nic_tx_raw_data, nic_rx_raw_data;
  logic [3:1] nic_phy_ctrl;
  logic [4:0] nic_phy_status;
  x3_nic_gty nic_transceiver (
      .i_freerun_clk  (freerun_clk),
      .i_refclk       (gty_refclk),
      .i_rxp          (i_nic_rxp),
      .i_rxn          (i_nic_rxn),
      .o_txp          (o_nic_txp),
      .o_txn          (o_nic_txn),
      .o_tx_clk       (nic_tx_clk),
      .o_rx_clk       (nic_rx_clk),
      .o_tx_clk_ok    (nic_tx_clk_ok),
      .o_rx_clk_ok    (nic_rx_clk_ok),
      .i_tx_raw_data  (nic_tx_raw_data),
      .i_tx_raw_valid (nic_tx_raw_valid),
      .o_rx_raw_data  (nic_rx_raw_data),
      .o_rx_raw_valid (nic_rx_raw_valid),
      .o_rx_signal_ok (nic_rx_signal_ok),
      .i_phy_ctrl     (nic_phy_ctrl),
      .o_phy_status   (nic_phy_status),
      .i_rx_block_lock(nic_rx_block_lock)
  );

  // DDR AXI between the FROST cache-hierarchy bridge and the DDR4 subsystem.
  // Each transfer is one L2 line in a single beat; the block design's CPU port
  // (x3_ddr_bd.tcl) is one 64-byte line wide, the DDR4 controller's word.
  localparam int unsigned L2LineBytes = 64;
  localparam int unsigned X3DdrAxiAddrBits = 30;
  initial begin
    if (riscv_pkg::DdrAxiAddrBits != X3DdrAxiAddrBits)
      $fatal(1, "x3_frost: CPU DDR aperture must match the 1 GiB X3 AXI map");
  end
`ifdef FROST_RVY
  logic ddr_load_enable, ddr_load_busy;
`endif
  logic ddr_axi_awvalid, ddr_axi_awready, ddr_axi_wvalid, ddr_axi_wready;
  logic ddr_axi_bvalid, ddr_axi_bready, ddr_axi_arvalid, ddr_axi_arready;
  logic ddr_axi_rvalid, ddr_axi_rready, ddr_axi_wlast, ddr_axi_rlast;
  logic [riscv_pkg::DdrAxiAddrBits-1:0] ddr_axi_awaddr, ddr_axi_araddr;
  logic [7:0] ddr_axi_awlen, ddr_axi_arlen;
  logic [2:0] ddr_axi_awsize, ddr_axi_arsize;
  logic [1:0] ddr_axi_awburst, ddr_axi_arburst, ddr_axi_bresp, ddr_axi_rresp;
  logic [L2LineBytes*8-1:0] ddr_axi_wdata, ddr_axi_rdata;
  logic [L2LineBytes-1:0] ddr_axi_wstrb;
  logic [4:0] ddr_axi_awid, ddr_axi_arid, ddr_axi_bid, ddr_axi_rid;

  // Release the controller independently of its UI reset. Feeding the UI
  // reset back to sys_reset would keep the controller in reset at startup.
  (* ASYNC_REG = "TRUE" *) logic [15:0] controller_hold_q = '0;
  always_ff @(posedge divided_clock_by_4 or negedge cpu_clock_locked) begin
    if (!cpu_clock_locked) controller_hold_q <= '0;
    else controller_hold_q <= {controller_hold_q[14:0], 1'b1};
  end

  // A UI reset can discard a pending write or ECC read even with CPU lock
  // high. These two sources drive only the asynchronous clear pins of the
  // hold register. Overlap the masters and SmartConnect for 16 returning
  // edges of their slowest clock (CPU/4) after both sources clear.
  logic ddr_ui_reset;
  wire fabric_reset_request = !controller_hold_q[15] || ddr_ui_reset;
  (* ASYNC_REG = "TRUE" *) logic [15:0] ddr_hold_q = '0;
  always_ff @(posedge divided_clock_by_4 or posedge fabric_reset_request) begin
    if (fabric_reset_request) ddr_hold_q <= '0;
    else ddr_hold_q <= {ddr_hold_q[14:0], 1'b1};
  end

  // Synchronize release on the CPU clock before distributing reset to
  // SmartConnect, the transport, the initializer and the ECC reader.
  (* ASYNC_REG = "TRUE" *) logic [1:0] fabric_sync_q = '0;
  (* MAX_FANOUT = 256 *) logic cpu_side_aresetn = 1'b0;
  always_ff @(posedge main_clock or negedge ddr_hold_q[15]) begin
    if (!ddr_hold_q[15]) begin
      fabric_sync_q <= '0;
      cpu_side_aresetn <= 1'b0;
    end else begin
      fabric_sync_q <= {fabric_sync_q[0], 1'b1};
      cpu_side_aresetn <= fabric_sync_q[1];
    end
  end

  // Flush both calibration samples on reset. A stale high must not start
  // the next sweep. x3.xdc cuts the crossing from ui_clk to the first stage.
  logic mem_ok, mem_ok_synced;
  (* ASYNC_REG = "TRUE" *) logic [1:0] mem_ok_synchronizer = '0;
  always_ff @(posedge main_clock or negedge cpu_side_aresetn) begin
    if (!cpu_side_aresetn) mem_ok_synchronizer <= '0;
    else mem_ok_synchronizer <= {mem_ok_synchronizer[0], mem_ok};
  end
  assign mem_ok_synced = mem_ok_synchronizer[1];

  // Initialize ECC before any read. Hold FROST and the JTAG DDR loader in
  // reset until x3_ddr_init finishes; keep SmartConnect running for its writes.
  logic ddr_init_busy, ddr_init_done;
  logic init_awvalid, init_wvalid, init_wlast, init_bready;
  logic [4:0] init_awid;
  logic [29:0] init_awaddr;
  logic [7:0] init_awlen;
  logic [2:0] init_awsize;
  logic [1:0] init_awburst;
  logic [L2LineBytes*8-1:0] init_wdata;
  logic [L2LineBytes-1:0] init_wstrb;

  // S00 is as wide as the controller's 512-bit word, so every write is one
  // whole word in a single beat.
  x3_ddr_init #(
      .ADDR_BITS(30),
      .DATA_BITS(L2LineBytes * 8),
      .ID_BITS(5),
      .BEATS_PER_BURST(1)
  ) ddr_initializer (
      .i_clk    (main_clock),
      .i_rst_n  (cpu_side_aresetn),
      .i_start  (mem_ok_synced),
      .o_busy   (ddr_init_busy),
      .o_done   (ddr_init_done),
      .o_awvalid(init_awvalid),
      .i_awready(ddr_axi_awready),
      .o_awid   (init_awid),
      .o_awaddr (init_awaddr),
      .o_awlen  (init_awlen),
      .o_awsize (init_awsize),
      .o_awburst(init_awburst),
      .o_wvalid (init_wvalid),
      .i_wready (ddr_axi_wready),
      .o_wdata  (init_wdata),
      .o_wstrb  (init_wstrb),
      .o_wlast  (init_wlast),
      .i_bvalid (ddr_axi_bvalid),
      .o_bready (init_bready),
      .i_bresp  (ddr_axi_bresp)
  );

  // The initializer drives writes until done. FROST stays in reset during
  // initialization, so ready and response signals can feed both masters.
  logic s00_awvalid, s00_wvalid, s00_wlast, s00_bready;
  logic [4:0] s00_awid;
  logic [29:0] s00_awaddr;
  logic [7:0] s00_awlen;
  logic [2:0] s00_awsize;
  logic [1:0] s00_awburst;
  logic [L2LineBytes*8-1:0] s00_wdata;
  logic [L2LineBytes-1:0] s00_wstrb;
  assign s00_awvalid = ddr_init_busy ? init_awvalid : ddr_axi_awvalid;
  assign s00_awid = ddr_init_busy ? init_awid : ddr_axi_awid;
  assign s00_awaddr = ddr_init_busy ? init_awaddr : ddr_axi_awaddr;
  assign s00_awlen = ddr_init_busy ? init_awlen : ddr_axi_awlen;
  assign s00_awsize = ddr_init_busy ? init_awsize : ddr_axi_awsize;
  assign s00_awburst = ddr_init_busy ? init_awburst : ddr_axi_awburst;
  assign s00_wvalid = ddr_init_busy ? init_wvalid : ddr_axi_wvalid;
  assign s00_wdata = ddr_init_busy ? init_wdata : ddr_axi_wdata;
  assign s00_wstrb = ddr_init_busy ? init_wstrb : ddr_axi_wstrb;
  assign s00_wlast = ddr_init_busy ? init_wlast : ddr_axi_wlast;
  assign s00_bready = ddr_init_busy ? init_bready : ddr_axi_bready;

  // A drop of either qualifier restarts the whole FROST reset interval,
  // even if it lasts only one CPU clock. Twenty consecutive good samples
  // guarantee at least five CPU/4 edges before the registered release.
  logic [19:0] release_q = '0;
  always_ff @(posedge main_clock or negedge cpu_side_aresetn) begin
    if (!cpu_side_aresetn) release_q <= '0;
    else if (!ddr_init_done || !mem_ok_synced) release_q <= '0;
    else release_q <= {release_q[18:0], 1'b1};
  end
  logic frost_rst_n;
  assign frost_rst_n = release_q[19];

  // Calibration alone leaves the initialized loader and transport running.
  (* ASYNC_REG = "TRUE" *) logic [1:0] jtag_aresetn_synchronizer = '0;
  always_ff @(posedge divided_clock_by_4 or negedge cpu_side_aresetn) begin
    if (!cpu_side_aresetn) jtag_aresetn_synchronizer <= '0;
    else jtag_aresetn_synchronizer <= {jtag_aresetn_synchronizer[0], ddr_init_done};
  end

  // The ECC reader polls the controller's ECC registers through the block
  // design's ECC_AXI port and reports to FROST's memory error unit. It starts
  // once the initializer is done, as reads before then could find ECC errors
  // in unwritten DDR.
  logic ecc_awvalid, ecc_awready, ecc_wvalid, ecc_wready, ecc_bvalid, ecc_bready;
  logic ecc_arvalid, ecc_arready, ecc_rvalid, ecc_rready;
  logic [31:0] ecc_awaddr, ecc_wdata, ecc_araddr, ecc_rdata;
  logic [3:0] ecc_wstrb;
  logic [1:0] ecc_bresp, ecc_rresp;
  logic ecc_active, ecc_poll, ecc_ce_valid, ecc_ce_addr_valid, ecc_ue_valid, ecc_ue_addr_valid;
  logic [7:0] ecc_ce_count;
  logic [63:0] ecc_ce_addr, ecc_ue_addr;
  logic ecc_consumer_rst;
  x3_ecc_reader ecc_reader (
      .i_clk(main_clock),
      .i_rst(!cpu_side_aresetn),
      .i_enable(ddr_init_done),
      .i_consumer_rst(ecc_consumer_rst),
      .o_awvalid(ecc_awvalid),
      .i_awready(ecc_awready),
      .o_awaddr(ecc_awaddr),
      .o_wvalid(ecc_wvalid),
      .i_wready(ecc_wready),
      .o_wdata(ecc_wdata),
      .o_wstrb(ecc_wstrb),
      .i_bvalid(ecc_bvalid),
      .o_bready(ecc_bready),
      .i_bresp(ecc_bresp),
      .o_arvalid(ecc_arvalid),
      .i_arready(ecc_arready),
      .o_araddr(ecc_araddr),
      .i_rvalid(ecc_rvalid),
      .o_rready(ecc_rready),
      .i_rdata(ecc_rdata),
      .i_rresp(ecc_rresp),
      .o_active(ecc_active),
      .o_poll(ecc_poll),
      .o_ce_valid(ecc_ce_valid),
      .o_ce_count(ecc_ce_count),
      .o_ce_addr_valid(ecc_ce_addr_valid),
      .o_ce_addr(ecc_ce_addr),
      .o_ue_valid(ecc_ue_valid),
      .o_ue_addr_valid(ecc_ue_addr_valid),
      .o_ue_addr(ecc_ue_addr)
  );

  // DDR4 subsystem block design (fpga/build/x3_ddr_bd.tcl): the controller and
  // a SmartConnect whose S00 is the FROST bridge below (its write channels
  // through the mux above), whose S01 is the JTAG DDR-image loader and whose
  // S02 (ECC_AXI) is the ECC reader.
  // Its AXI reset returns on ui_reset independently of calibration.
  ddr_subsys_wrapper ddr_subsystem (
      .cpu_clk(main_clock),
      .jtag_clk(divided_clock_by_4),
      .default_300mhz_clk0_clk_p(default_300mhz_clk0_clk_p),
      .default_300mhz_clk0_clk_n(default_300mhz_clk0_clk_n),
      .sys_reset(!controller_hold_q[15]),
      .ui_reset(ddr_ui_reset),
      .cpu_aresetn(cpu_side_aresetn),
`ifdef FROST_RVY
      .load_enable(ddr_load_enable),
      .load_busy(ddr_load_busy),
`endif
      .jtag_aresetn(jtag_aresetn_synchronizer[1]),
      .mem_ok(mem_ok),
      .S00_AXI_awvalid(s00_awvalid),
      .S00_AXI_awready(ddr_axi_awready),
      .S00_AXI_awid(s00_awid),
      .S00_AXI_awaddr(s00_awaddr),
      .S00_AXI_awlen(s00_awlen),
      .S00_AXI_awsize(s00_awsize),
      .S00_AXI_awburst(s00_awburst),
      .S00_AXI_wvalid(s00_wvalid),
      .S00_AXI_wready(ddr_axi_wready),
      .S00_AXI_wdata(s00_wdata),
      .S00_AXI_wstrb(s00_wstrb),
      .S00_AXI_wlast(s00_wlast),
      .S00_AXI_bvalid(ddr_axi_bvalid),
      .S00_AXI_bready(s00_bready),
      .S00_AXI_bid(ddr_axi_bid),
      .S00_AXI_bresp(ddr_axi_bresp),
      .S00_AXI_arvalid(ddr_axi_arvalid),
      .S00_AXI_arready(ddr_axi_arready),
      .S00_AXI_arid(ddr_axi_arid),
      .S00_AXI_araddr(ddr_axi_araddr),
      .S00_AXI_arlen(ddr_axi_arlen),
      .S00_AXI_arsize(ddr_axi_arsize),
      .S00_AXI_arburst(ddr_axi_arburst),
      .S00_AXI_rvalid(ddr_axi_rvalid),
      .S00_AXI_rready(ddr_axi_rready),
      .S00_AXI_rid(ddr_axi_rid),
      .S00_AXI_rdata(ddr_axi_rdata),
      .S00_AXI_rresp(ddr_axi_rresp),
      .S00_AXI_rlast(ddr_axi_rlast),
      .ECC_AXI_awvalid(ecc_awvalid),
      .ECC_AXI_awready(ecc_awready),
      .ECC_AXI_awaddr(ecc_awaddr),
      .ECC_AXI_awprot(3'b000),
      .ECC_AXI_wvalid(ecc_wvalid),
      .ECC_AXI_wready(ecc_wready),
      .ECC_AXI_wdata(ecc_wdata),
      .ECC_AXI_wstrb(ecc_wstrb),
      .ECC_AXI_bvalid(ecc_bvalid),
      .ECC_AXI_bready(ecc_bready),
      .ECC_AXI_bresp(ecc_bresp),
      .ECC_AXI_arvalid(ecc_arvalid),
      .ECC_AXI_arready(ecc_arready),
      .ECC_AXI_araddr(ecc_araddr),
      .ECC_AXI_arprot(3'b000),
      .ECC_AXI_rvalid(ecc_rvalid),
      .ECC_AXI_rready(ecc_rready),
      .ECC_AXI_rdata(ecc_rdata),
      .ECC_AXI_rresp(ecc_rresp),
      .ddr4_sdram_c0_adr(ddr4_sdram_c0_adr),
      .ddr4_sdram_c0_act_n(ddr4_sdram_c0_act_n),
      .ddr4_sdram_c0_ba(ddr4_sdram_c0_ba),
      .ddr4_sdram_c0_bg(ddr4_sdram_c0_bg),
      .ddr4_sdram_c0_ck_c(ddr4_sdram_c0_ck_c),
      .ddr4_sdram_c0_ck_t(ddr4_sdram_c0_ck_t),
      .ddr4_sdram_c0_cke(ddr4_sdram_c0_cke),
      .ddr4_sdram_c0_cs_n(ddr4_sdram_c0_cs_n),
      .ddr4_sdram_c0_dm_n(ddr4_sdram_c0_dm_n),
      .ddr4_sdram_c0_dq(ddr4_sdram_c0_dq),
      .ddr4_sdram_c0_dqs_c(ddr4_sdram_c0_dqs_c),
      .ddr4_sdram_c0_dqs_t(ddr4_sdram_c0_dqs_t),
      .ddr4_sdram_c0_odt(ddr4_sdram_c0_odt),
      .ddr4_sdram_c0_reset_n(ddr4_sdram_c0_reset_n)
  );

  // FROST runs at 322.265625 MHz / CPU_CLK_DIV. With no board reset button,
  // release reset after CPU clock lock, DDR calibration, and ECC initialization.
  xilinx_frost_subsystem #(
      .CLK_FREQ_HZ(CpuClkHz),
      // X3's L1 BRAM + L2 URAM hierarchy is backed by the DDR4 controller
      // through the AXI port below.
      .ENABLE_CACHED_TIER(1),
      .USE_BEHAVIORAL_DDR(0),
      .L1I_CACHE_BYTES(64 * 1024),
      .L2_LINE_BYTES(L2LineBytes),
      .L2_NUM_MSHR(8),
      .L2_NUM_WB(L2_NUM_WB),
      .L2_PREFETCH_INFLIGHT(3),
      .PERF_COUNTERS(PERF_COUNTERS),
      .NORMAL_FETCH_LINES(NORMAL_FETCH_LINES),
      // Misaligned loads and stores to cached DDR in hardware.
      .MISALIGNED_HW(1'b1),
      // The vector unit, its vector length in bits and its misa.V bit.
      .VECTOR(VECTOR),
      .VLEN(VLEN),
      .VECTOR_FP_LANES(VECTOR_FP_LANES),
      .VECTOR_ADVERTISE(VECTOR_ADVERTISE),
      // The transceiver's TX and RX clocks are independent, so the NIC has no
      // raw loopback; its self-test loopback is the transceiver's PMA
      // loopback (PHY_CTRL PMA_LOOPBACK).
      .RAW_LOOPBACK(0)
  ) subsystem (
      .i_clk(main_clock),
      .i_clk_div4(divided_clock_by_4),
      .i_rst_n(frost_rst_n),
      // The SmartConnect's CPU-side reset.
`ifdef FROST_RVY
      .o_ddr_load_enable(ddr_load_enable),
      .i_ddr_load_busy(ddr_load_busy),
`endif
      .i_ddr_axi_rst_n(cpu_side_aresetn),
      .o_uart_tx,
      .i_uart_rx,
      .o_ddr_axi_awvalid(ddr_axi_awvalid),
      .i_ddr_axi_awready(ddr_axi_awready),
      .o_ddr_axi_awid(ddr_axi_awid),
      .o_ddr_axi_awaddr(ddr_axi_awaddr),
      .o_ddr_axi_awlen(ddr_axi_awlen),
      .o_ddr_axi_awsize(ddr_axi_awsize),
      .o_ddr_axi_awburst(ddr_axi_awburst),
      .o_ddr_axi_wvalid(ddr_axi_wvalid),
      .i_ddr_axi_wready(ddr_axi_wready),
      .o_ddr_axi_wdata(ddr_axi_wdata),
      .o_ddr_axi_wstrb(ddr_axi_wstrb),
      .o_ddr_axi_wlast(ddr_axi_wlast),
      .i_ddr_axi_bvalid(ddr_axi_bvalid),
      .o_ddr_axi_bready(ddr_axi_bready),
      .i_ddr_axi_bid(ddr_axi_bid),
      .i_ddr_axi_bresp(ddr_axi_bresp),
      .o_ddr_axi_arvalid(ddr_axi_arvalid),
      .i_ddr_axi_arready(ddr_axi_arready),
      .o_ddr_axi_arid(ddr_axi_arid),
      .o_ddr_axi_araddr(ddr_axi_araddr),
      .o_ddr_axi_arlen(ddr_axi_arlen),
      .o_ddr_axi_arsize(ddr_axi_arsize),
      .o_ddr_axi_arburst(ddr_axi_arburst),
      .i_ddr_axi_rvalid(ddr_axi_rvalid),
      .o_ddr_axi_rready(ddr_axi_rready),
      .i_ddr_axi_rid(ddr_axi_rid),
      .i_ddr_axi_rdata(ddr_axi_rdata),
      .i_ddr_axi_rresp(ddr_axi_rresp),
      .i_ddr_axi_rlast(ddr_axi_rlast),
      .o_ecc_consumer_rst(ecc_consumer_rst),
      .i_ecc_present(ecc_active),
      .i_ecc_poll(ecc_poll),
      .i_ecc_ce_valid(ecc_ce_valid),
      .i_ecc_ce_count(ecc_ce_count),
      .i_ecc_ce_addr_valid(ecc_ce_addr_valid),
      .i_ecc_ce_addr(ecc_ce_addr),
      .i_ecc_ue_valid(ecc_ue_valid),
      .i_ecc_ue_addr_valid(ecc_ue_addr_valid),
      .i_ecc_ue_addr(ecc_ue_addr),
      // NIC: the MAC clocks, raw words and PHY lines of the transceiver above;
      // the PCS block lock goes back to its supervisor.
      .i_nic_tx_clk(nic_tx_clk),
      .i_nic_rx_clk(nic_rx_clk),
      .i_nic_tx_clk_ok(nic_tx_clk_ok),
      .i_nic_rx_clk_ok(nic_rx_clk_ok),
      .o_nic_tx_raw_data(nic_tx_raw_data),
      .o_nic_tx_raw_valid(nic_tx_raw_valid),
      .i_nic_rx_raw_data(nic_rx_raw_data),
      .i_nic_rx_raw_valid(nic_rx_raw_valid),
      .i_nic_rx_signal_ok(nic_rx_signal_ok),
      .i_nic_phy_status(nic_phy_status),
      .o_nic_phy_ctrl(nic_phy_ctrl),
      .o_nic_rx_block_lock(nic_rx_block_lock),
      .i_nic_1g_phy_diag('0),
      .o_nic_1g_phy_diag_ack()
  );

endmodule : x3_frost
