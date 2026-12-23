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

// Common subsystem for Xilinx FPGA boards: the FROST CPU, the JTAG image
// programming path, the BSCAN debug transport, and the reset sequencing around
// them. Board-specific top modules supply clock generation and board I/O.
module xilinx_frost_subsystem #(
    // CPU clock frequency in Hz. Must match the clock the board wrapper drives
    // on i_clk. The UART sits on i_clk_div4, so its baud divisor is derived
    // from CLK_FREQ_HZ / 4.
    parameter int unsigned CLK_FREQ_HZ = 322265625,
    // Enable the cached tier, including UltraRAM L2. Real DDR boards also
    // set USE_BEHAVIORAL_DDR=0; the default is BRAM only.
    parameter int unsigned ENABLE_CACHED_TIER = 0,
    // 1 = the cached tier ends in the simulation-only behavioral DDR model;
    // 0 = it ends at the o_ddr_axi_*/i_ddr_axi_* ports below, wired to the
    // board's DDR controller subsystem (hardware board tops drive 0).
    parameter int unsigned USE_BEHAVIORAL_DDR = 1,
    // L1 instruction-cache bytes; defaults to the X3 configuration.
    parameter int unsigned L1I_CACHE_BYTES = 16 * 1024,
    // Number of 32-byte Normal-memory instruction-cache lines.
    parameter int unsigned NORMAL_FETCH_LINES = 256,
    // L2 capacity in bytes (see frost.sv); board tops may override it.
    parameter int unsigned L2_CACHE_BYTES = 2 * 1024 * 1024,
    // L2 line size (see frost.sv); the DDR AXI data width follows it.
    parameter int unsigned L2_LINE_BYTES = 64,
    parameter int unsigned L2_NUM_MSHR = 8,
    parameter int unsigned L2_NUM_WB = 4,
    parameter int unsigned L2_PREFETCH_INFLIGHT = 3,
    // Register stages on every channel between the hart and the cluster
    // memory (cpu_top MEMORY_LINK_STAGES); 0 connects them directly.
    parameter int unsigned MEMORY_LINK_STAGES = 0,
    // The vector unit and its vector length in bits (frost VECTOR, VLEN)
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    // Advertise the vector unit through misa.V.
    parameter bit VECTOR_ADVERTISE = 1'b0,
    // Optional boot-hang UART classifier. Leave off for interactive testing.
    parameter int unsigned ENABLE_HANG_TRIAGE = 0,
    // Profiling counters (see frost.sv); the board top passes its generic.
    parameter int unsigned PERF_COUNTERS = 0,
    // Misaligned loads and stores in hardware (frost MISALIGNED_HW); needs
    // ENABLE_CACHED_TIER.
    parameter bit MISALIGNED_HW = 1'b0,
    parameter bit EARLY_LOAD_WAKEUP = riscv_pkg::EarlyLoadWakeup,
    parameter bit PREPARE_LOAD_WHILE_BUSY = riscv_pkg::PrepareLoadWhileBusy,
    parameter int unsigned DECODED_QUEUE_DEPTH = riscv_pkg::DecodedQueueDepth,
    parameter int unsigned INT_RS_DEPTH = riscv_pkg::IntRsDepth,
    // The NIC's raw TX-to-RX loopback (see frost.sv): 1 when the board drives
    // one clock on both MAC clock ports, 0 with independent TX and RX clocks.
    parameter int unsigned RAW_LOOPBACK = 1,
    // Enable the VCU118 secondary 1G SGMII NIC at 0x4002_2000 and
    // the boot SPI controller at 0x4002_3000. Zero omits both.
    parameter int unsigned ENABLE_1G_ETH = 0
) (
    input logic i_clk,       // Main CPU clock
    input logic i_clk_div4,  // Divided clock for JTAG/UART (1/4 of main clock)
    input logic i_rst_n,     // Active-low reset from board

    output logic o_uart_tx,  // UART transmit for debug console
    input  logic i_uart_rx,  // UART receive for debug console input

    // DDR AXI master driven by the cache-hierarchy bridge: single-beat bursts
    // of one L2 line each, 512 bits wide with 64-byte lines, 5-bit
    // transaction ids, addresses relative to the cached region base.
    // Quiescent when USE_BEHAVIORAL_DDR=1 or the cached tier is off.
    // i_ddr_axi_rst_n is the reset of the interconnect behind these ports.
    input  logic                                 i_ddr_axi_rst_n,
    output logic                                 o_ddr_axi_awvalid,
    input  logic                                 i_ddr_axi_awready,
    output logic [                          4:0] o_ddr_axi_awid,
    output logic [riscv_pkg::DdrAxiAddrBits-1:0] o_ddr_axi_awaddr,
    output logic [                          7:0] o_ddr_axi_awlen,
    output logic [                          2:0] o_ddr_axi_awsize,
    output logic [                          1:0] o_ddr_axi_awburst,
    output logic                                 o_ddr_axi_wvalid,
    input  logic                                 i_ddr_axi_wready,
    output logic [          L2_LINE_BYTES*8-1:0] o_ddr_axi_wdata,
    output logic [            L2_LINE_BYTES-1:0] o_ddr_axi_wstrb,
    output logic                                 o_ddr_axi_wlast,
    input  logic                                 i_ddr_axi_bvalid,
    output logic                                 o_ddr_axi_bready,
    input  logic [                          4:0] i_ddr_axi_bid,
    input  logic [                          1:0] i_ddr_axi_bresp,
    output logic                                 o_ddr_axi_arvalid,
    input  logic                                 i_ddr_axi_arready,
    output logic [                          4:0] o_ddr_axi_arid,
    output logic [riscv_pkg::DdrAxiAddrBits-1:0] o_ddr_axi_araddr,
    output logic [                          7:0] o_ddr_axi_arlen,
    output logic [                          2:0] o_ddr_axi_arsize,
    output logic [                          1:0] o_ddr_axi_arburst,
    input  logic                                 i_ddr_axi_rvalid,
    output logic                                 o_ddr_axi_rready,
    input  logic [                          4:0] i_ddr_axi_rid,
    input  logic [          L2_LINE_BYTES*8-1:0] i_ddr_axi_rdata,
    input  logic [                          1:0] i_ddr_axi_rresp,
    input  logic                                 i_ddr_axi_rlast,

    // DDR ECC reports for the memory error unit (frost.sv), from the board's
    // reader (x3/x3_ecc_reader.sv), in the i_clk domain.
    output logic        o_ecc_consumer_rst,
    input  logic        i_ecc_present,
    input  logic        i_ecc_poll,
    input  logic        i_ecc_ce_valid,
    input  logic [ 7:0] i_ecc_ce_count,
    input  logic        i_ecc_ce_addr_valid,
    input  logic [63:0] i_ecc_ce_addr,
    input  logic        i_ecc_ue_valid,
    input  logic        i_ecc_ue_addr_valid,
    input  logic [63:0] i_ecc_ue_addr,

    // NIC: the TX and RX MAC clocks and their presence levels, the
    // raw PMA interface, the PHY lines and the PCS block lock (frost.sv).
    input  logic        i_nic_tx_clk,
    input  logic        i_nic_rx_clk,
    input  logic        i_nic_tx_clk_ok,
    input  logic        i_nic_rx_clk_ok,
    output logic [63:0] o_nic_tx_raw_data,
    output logic        o_nic_tx_raw_valid,
    input  logic [63:0] i_nic_rx_raw_data,
    input  logic        i_nic_rx_raw_valid,
    input  logic        i_nic_rx_signal_ok,
    input  logic [ 4:0] i_nic_phy_status,
    output logic [ 3:1] o_nic_phy_ctrl,
    output logic        o_nic_rx_block_lock,

    // Secondary 1G SGMII NIC (active when ENABLE_1G_ETH != 0)
    input  logic        i_nic_1g_tx_clk = 1'b0,
    input  logic        i_nic_1g_rx_clk = 1'b0,
    input  logic        i_nic_1g_tx_clk_ok = 1'b0,
    input  logic        i_nic_1g_rx_clk_ok = 1'b0,
    output logic [63:0] o_nic_1g_tx_raw_data,
    output logic        o_nic_1g_tx_raw_valid,
    input  logic [63:0] i_nic_1g_rx_raw_data = '0,
    input  logic        i_nic_1g_rx_raw_valid = 1'b0,
    input  logic        i_nic_1g_rx_signal_ok = 1'b0,
    input  logic [ 4:0] i_nic_1g_phy_status = '0,
    input  logic [32:0] i_nic_1g_phy_diag = '0,
    output logic        o_nic_1g_phy_diag_ack,
    output logic [ 3:1] o_nic_1g_phy_ctrl,
    output logic        o_nic_1g_rx_block_lock,

    // Optional VCU118 SPI flash & boot status (ENABLE_1G_ETH != 0)
    output logic       o_spi_cs_n,
    output logic       o_spi_sck,
    output logic       o_spi_mosi,
    input  logic       i_spi_miso = 1'b0,
    input  logic [1:0] i_ddr_status = 2'b11
);

  // AXI4-Lite interface signals between JTAG-to-AXI bridge and AXI-to-BRAM controller.
  // Used for programming the low-BRAM image via JTAG without reprogramming the FPGA;
  // cached-region DDR images are loaded through the board's separate DDR JTAG master.
  logic [31:0] axi_write_address;
  logic [ 2:0] axi_write_protection;
  logic        axi_write_address_valid;
  logic        axi_write_address_ready;
  logic [31:0] axi_write_data;
  logic [ 3:0] axi_write_strobe;  // Byte-level write enables
  logic        axi_write_data_valid;
  logic        axi_write_data_ready;
  logic [ 1:0] axi_write_response;
  logic        axi_write_response_valid;
  logic        axi_write_response_ready;
  logic [31:0] axi_read_address;
  logic [ 2:0] axi_read_protection;
  logic        axi_read_address_valid;
  logic        axi_read_address_ready;
  logic [31:0] axi_read_data;
  logic [ 1:0] axi_read_response;
  logic        axi_read_data_valid;
  logic        axi_read_data_ready;

  // BRAM interface signals for low-BRAM image programming. The 512 KiB window
  // is twice the memory: the lower half is the image, and the upper half takes
  // the loader's commands and never reaches the memory.
  logic        instruction_memory_enable;
  logic [ 3:0] instruction_memory_write_enable;
  logic [18:0] instruction_memory_address;
  logic [31:0] instruction_memory_write_data;

  // Synchronize the board reset into the programming clock domain. On X3 it
  // combines CPU clock lock (GTY or MMCM) with DDR readiness.
  (* ASYNC_REG = "TRUE" *)logic [ 1:0] rst_n_div4_sync = '0;
  always_ff @(posedge i_clk_div4) rst_n_div4_sync <= {rst_n_div4_sync[0], i_rst_n};
  logic rst_n_div4;
  assign rst_n_div4 = rst_n_div4_sync[1];

  // Hold the programming IP and CPU in reset briefly after the board-level reset
  // releases so clocks are stable before any BRAM write or instruction fetch.
  logic [15:0] programming_reset_counter = '0;
  logic        programming_reset_n = 1'b0;
  always_ff @(posedge i_clk_div4) begin
    if (!rst_n_div4) begin
      programming_reset_counter <= '0;
      programming_reset_n <= 1'b0;
    end else if (!programming_reset_n) begin
      programming_reset_counter <= programming_reset_counter + 1'b1;
      if (&programming_reset_counter) begin
        programming_reset_n <= 1'b1;
      end
    end
  end

  logic       programming_port_write;
  logic       instruction_memory_program_enable;
  logic [3:0] instruction_memory_program_write_enable;
  assign programming_port_write = rst_n_div4 & programming_reset_n &
                                  instruction_memory_enable &
                                  (|instruction_memory_write_enable);
  assign instruction_memory_program_enable = rst_n_div4 & programming_reset_n &
                                             instruction_memory_enable &
                                             !instruction_memory_address[18];
  assign instruction_memory_program_write_enable =
      instruction_memory_write_enable &
      {4{rst_n_div4 & programming_reset_n & !instruction_memory_address[18]}};

  // JTAG-to-AXI bridge IP: turns JTAG commands into AXI transactions.
  // Runs on the divided clock, like the BRAM controller and programming port
  // it drives. PG174 rates the core for clocks up to 200 MHz; the CPU clock
  // is faster.
  jtag_axi_0 jtag_to_axi_bridge (
      .aclk(i_clk_div4),
      .aresetn(rst_n_div4 & programming_reset_n),
      // AXI master write address channel
      .m_axi_awaddr(axi_write_address),
      .m_axi_awprot(axi_write_protection),
      .m_axi_awvalid(axi_write_address_valid),
      .m_axi_awready(axi_write_address_ready),
      // AXI master write data channel
      .m_axi_wdata(axi_write_data),
      .m_axi_wstrb(axi_write_strobe),
      .m_axi_wvalid(axi_write_data_valid),
      .m_axi_wready(axi_write_data_ready),
      // AXI master write response channel
      .m_axi_bresp(axi_write_response),
      .m_axi_bvalid(axi_write_response_valid),
      .m_axi_bready(axi_write_response_ready),
      // AXI master read address channel
      .m_axi_araddr(axi_read_address),
      .m_axi_arprot(axi_read_protection),
      .m_axi_arvalid(axi_read_address_valid),
      .m_axi_arready(axi_read_address_ready),
      // AXI master read data channel
      .m_axi_rdata(axi_read_data),
      .m_axi_rresp(axi_read_response),
      .m_axi_rvalid(axi_read_data_valid),
      .m_axi_rready(axi_read_data_ready)
  );

  // The BRAM controller's slave addresses have the width of its BRAM address.
  localparam int unsigned BramCtrlAddrMsb = $bits(instruction_memory_address) - 1;

  // AXI-to-BRAM controller IP: turns AXI transactions into BRAM port accesses,
  // giving JTAG memory-mapped write access to instruction memory.
  axi_bram_ctrl_0 axi_to_bram_controller (
      .s_axi_aclk   (i_clk_div4),
      .s_axi_aresetn(rst_n_div4 & programming_reset_n),
      // AXI slave write address channel
      .s_axi_awaddr (axi_write_address[BramCtrlAddrMsb:0]),
      .s_axi_awprot (axi_write_protection),
      .s_axi_awvalid(axi_write_address_valid),
      .s_axi_awready(axi_write_address_ready),
      // AXI slave write data channel
      .s_axi_wdata  (axi_write_data),
      .s_axi_wstrb  (axi_write_strobe),
      .s_axi_wvalid (axi_write_data_valid),
      .s_axi_wready (axi_write_data_ready),
      // AXI slave write response channel
      .s_axi_bresp  (axi_write_response),
      .s_axi_bvalid (axi_write_response_valid),
      .s_axi_bready (axi_write_response_ready),
      // AXI slave read address channel
      .s_axi_araddr (axi_read_address[BramCtrlAddrMsb:0]),
      .s_axi_arprot (axi_read_protection),
      .s_axi_arvalid(axi_read_address_valid),
      .s_axi_arready(axi_read_address_ready),
      // AXI slave read data channel
      .s_axi_rdata  (axi_read_data),
      .s_axi_rresp  (axi_read_response),
      .s_axi_rvalid (axi_read_data_valid),
      .s_axi_rready (axi_read_data_ready),
      // BRAM port for instruction memory access
      .bram_clk_a   (  /*not connected*/),
      .bram_en_a    (instruction_memory_enable),
      .bram_we_a    (instruction_memory_write_enable),
      .bram_addr_a  (instruction_memory_address),
      .bram_wrdata_a(instruction_memory_write_data),
      // The JTAG AXI master, BRAM controller and programming port A share
      // i_clk_div4, so the programming path stays in one clock domain.
      // TODO: support JTAG reads of instruction memory as well as writes.
      .bram_rddata_a('0)                                     // Reads return zero
  );

  // Hold the CPU in reset while JTAG writes the image. Any write in the
  // programming window starts the hold. Only a write of LoadCompleteKey to
  // LoadCommandAddress, the window's last word, ends it, and the loader sends
  // that after the last image word. There is no timeout and a board reset does
  // not end the hold, so a load that stalls or fails leaves the CPU in reset
  // until this or a later load sends the release key, or the FPGA is
  // configured again. FPGA configuration starts without a hold, so the
  // built-in image runs without a loader. The address and key must match
  // fpga/load_software/file_to_bram.tcl.
  localparam logic [18:0] LoadCommandAddress = 19'h7_FFFC;
  localparam logic [31:0] LoadCompleteKey = 32'h444F_4E45;  // "DONE"
  logic image_load_complete;
  assign image_load_complete = (&instruction_memory_write_enable) &&
                               (instruction_memory_address == LoadCommandAddress) &&
                               (instruction_memory_write_data == LoadCompleteKey);
  logic image_load_reset_n = 1'b1;
  always_ff @(posedge i_clk_div4)
    if (programming_port_write)
      image_load_reset_n <= image_load_complete;

  // RISC-V debug transport: the DTM's dtmcs and dmi registers
  // hang off the FPGA's own TAP through two BSCANE2 USER chains, USER3 for
  // dtmcs and USER4 for dmi. The Vivado debug hub behind jtag_axi keeps USER1.
  // OpenOCD retargets the three DTM registers with
  //   riscv set_ir idcode 0x09 ; riscv set_ir dtmcs 0x22 ; riscv set_ir dmi 0x23
  // (see fpga/debug/). The TAP-state outputs are ORed across the two
  // instances, and dtm_core qualifies every action with the register select.
  logic bscan_dtmcs_capture, bscan_dtmcs_shift, bscan_dtmcs_update, bscan_dtmcs_reset;
  logic bscan_dtmcs_sel, bscan_dtmcs_tck, bscan_dtmcs_tdi, bscan_dtmcs_tdo;
  logic bscan_dmi_capture, bscan_dmi_shift, bscan_dmi_update, bscan_dmi_reset;
  logic bscan_dmi_sel, bscan_dmi_tck, bscan_dmi_tdi, bscan_dmi_tdo;
  BSCANE2 #(
      .JTAG_CHAIN(3)
  ) bscan_dtmcs (
      .CAPTURE(bscan_dtmcs_capture),
      .DRCK(),
      .RESET(bscan_dtmcs_reset),
      .RUNTEST(),
      .SEL(bscan_dtmcs_sel),
      .SHIFT(bscan_dtmcs_shift),
      .TCK(bscan_dtmcs_tck),
      .TDI(bscan_dtmcs_tdi),
      .TMS(),
      .UPDATE(bscan_dtmcs_update),
      .TDO(bscan_dtmcs_tdo)
  );
  BSCANE2 #(
      .JTAG_CHAIN(4)
  ) bscan_dmi (
      .CAPTURE(bscan_dmi_capture),
      .DRCK(),
      .RESET(bscan_dmi_reset),
      .RUNTEST(),
      .SEL(bscan_dmi_sel),
      .SHIFT(bscan_dmi_shift),
      .TCK(bscan_dmi_tck),
      .TDI(bscan_dmi_tdi),
      .TMS(),
      .UPDATE(bscan_dmi_update),
      .TDO(bscan_dmi_tdo)
  );

  // The CPU and SoC share i_clk here, so the DMA bridge resets with
  // soc_top's registered rst_core. With separate CPU and SoC clocks,
  // dma_cdc uses rst_core on the SoC side and o_cpu_rst from the core
  // pair's synchronized CPU peer chain on the CPU side. The fabric's
  // o_cpu_axi_rst holds the core pair asserted, and the preceding peer
  // tap sets the CPU reset leaves asynchronously.
  frost #(
      .CLK_FREQ_HZ(CLK_FREQ_HZ),
      .ENABLE_CACHED_TIER(ENABLE_CACHED_TIER),
      .USE_BEHAVIORAL_DDR(USE_BEHAVIORAL_DDR),
      .L1I_CACHE_BYTES(L1I_CACHE_BYTES),
      .NORMAL_FETCH_LINES(NORMAL_FETCH_LINES),
      .L2_CACHE_BYTES(L2_CACHE_BYTES),
      .L2_LINE_BYTES(L2_LINE_BYTES),
      .L2_NUM_MSHR(L2_NUM_MSHR),
      .L2_NUM_WB(L2_NUM_WB),
      .L2_PREFETCH_INFLIGHT(L2_PREFETCH_INFLIGHT),
      .MEMORY_LINK_STAGES(MEMORY_LINK_STAGES),
      .VECTOR(VECTOR),
      .VLEN(VLEN),
      .VECTOR_ADVERTISE(VECTOR_ADVERTISE),
      .ENABLE_HANG_TRIAGE(ENABLE_HANG_TRIAGE),
      .PERF_COUNTERS(PERF_COUNTERS),
      .MISALIGNED_HW(MISALIGNED_HW),
      .EARLY_LOAD_WAKEUP(EARLY_LOAD_WAKEUP),
      .PREPARE_LOAD_WHILE_BUSY(PREPARE_LOAD_WHILE_BUSY),
      .DECODED_QUEUE_DEPTH(DECODED_QUEUE_DEPTH),
      .INT_RS_DEPTH(INT_RS_DEPTH),
      .DEBUG_JTAG_TAP(0),
      .RAW_LOOPBACK(RAW_LOOPBACK),
      .ENABLE_1G_ETH(ENABLE_1G_ETH)
  ) frost_processor (
`ifndef SYNTHESIS
      .i_power_on_rst(1'b0),
`endif
      .i_clk(i_clk),
      .i_clk_div4(i_clk_div4),
      .i_rst_n(i_rst_n & image_load_reset_n & programming_reset_n),  // Combined reset
      .i_ddr_axi_rst_n,
      .i_instr_mem_en(instruction_memory_program_enable),
      .i_instr_mem_we(instruction_memory_program_write_enable),
      .i_instr_mem_addr({14'd0, instruction_memory_address[17:0]}),  // Zero-extend to 32 bits
      .i_instr_mem_wrdata(instruction_memory_write_data),
      .o_uart_tx,
      .i_uart_rx,
      // Debug transport: BSCAN bundle (the generic TAP pins stay idle)
      .i_jtag_tck(1'b0),
      .i_jtag_tms(1'b0),
      .i_jtag_tdi(1'b0),
      .i_jtag_trst_n(1'b1),
      .o_jtag_tdo(),
      .i_dtm_bscan_tck(bscan_dtmcs_tck),
      .i_dtm_bscan_tdi(bscan_dtmcs_tdi),
      .i_dtm_bscan_tlr(bscan_dtmcs_reset | bscan_dmi_reset),
      .i_dtm_bscan_capture(bscan_dtmcs_capture | bscan_dmi_capture),
      .i_dtm_bscan_shift(bscan_dtmcs_shift | bscan_dmi_shift),
      .i_dtm_bscan_update(bscan_dtmcs_update | bscan_dmi_update),
      .i_dtm_bscan_sel_dtmcs(bscan_dtmcs_sel),
      .i_dtm_bscan_sel_dmi(bscan_dmi_sel),
      .o_dtm_bscan_tdo_dtmcs(bscan_dtmcs_tdo),
      .o_dtm_bscan_tdo_dmi(bscan_dmi_tdo),
      .o_ddr_axi_awvalid(o_ddr_axi_awvalid),
      .i_ddr_axi_awready(i_ddr_axi_awready),
      .o_ddr_axi_awid(o_ddr_axi_awid),
      .o_ddr_axi_awaddr(o_ddr_axi_awaddr),
      .o_ddr_axi_awlen(o_ddr_axi_awlen),
      .o_ddr_axi_awsize(o_ddr_axi_awsize),
      .o_ddr_axi_awburst(o_ddr_axi_awburst),
      .o_ddr_axi_wvalid(o_ddr_axi_wvalid),
      .i_ddr_axi_wready(i_ddr_axi_wready),
      .o_ddr_axi_wdata(o_ddr_axi_wdata),
      .o_ddr_axi_wstrb(o_ddr_axi_wstrb),
      .o_ddr_axi_wlast(o_ddr_axi_wlast),
      .i_ddr_axi_bvalid(i_ddr_axi_bvalid),
      .o_ddr_axi_bready(o_ddr_axi_bready),
      .i_ddr_axi_bid(i_ddr_axi_bid),
      .i_ddr_axi_bresp(i_ddr_axi_bresp),
      .o_ddr_axi_arvalid(o_ddr_axi_arvalid),
      .i_ddr_axi_arready(i_ddr_axi_arready),
      .o_ddr_axi_arid(o_ddr_axi_arid),
      .o_ddr_axi_araddr(o_ddr_axi_araddr),
      .o_ddr_axi_arlen(o_ddr_axi_arlen),
      .o_ddr_axi_arsize(o_ddr_axi_arsize),
      .o_ddr_axi_arburst(o_ddr_axi_arburst),
      .i_ddr_axi_rvalid(i_ddr_axi_rvalid),
      .o_ddr_axi_rready(o_ddr_axi_rready),
      .i_ddr_axi_rid(i_ddr_axi_rid),
      .i_ddr_axi_rdata(i_ddr_axi_rdata),
      .i_ddr_axi_rresp(i_ddr_axi_rresp),
      .i_ddr_axi_rlast(i_ddr_axi_rlast),
      .i_ecc_present(i_ecc_present),
      .i_ecc_poll(i_ecc_poll),
      .i_ecc_ce_valid(i_ecc_ce_valid),
      .i_ecc_ce_count(i_ecc_ce_count),
      .i_ecc_ce_addr_valid(i_ecc_ce_addr_valid),
      .i_ecc_ce_addr(i_ecc_ce_addr),
      .i_ecc_ue_valid(i_ecc_ue_valid),
      .i_ecc_ue_addr_valid(i_ecc_ue_addr_valid),
      .i_ecc_ue_addr(i_ecc_ue_addr),
      .i_nic_tx_clk(i_nic_tx_clk),
      .i_nic_rx_clk(i_nic_rx_clk),
      .i_nic_tx_clk_ok(i_nic_tx_clk_ok),
      .i_nic_rx_clk_ok(i_nic_rx_clk_ok),
      .o_nic_tx_raw_data(o_nic_tx_raw_data),
      .o_nic_tx_raw_valid(o_nic_tx_raw_valid),
      .i_nic_rx_raw_data(i_nic_rx_raw_data),
      .i_nic_rx_raw_valid(i_nic_rx_raw_valid),
      .i_nic_rx_signal_ok(i_nic_rx_signal_ok),
      .i_nic_phy_status(i_nic_phy_status),
      .o_nic_phy_ctrl(o_nic_phy_ctrl),
      .o_nic_rx_block_lock(o_nic_rx_block_lock),
      .i_nic_1g_tx_clk(i_nic_1g_tx_clk),
      .i_nic_1g_rx_clk(i_nic_1g_rx_clk),
      .i_nic_1g_tx_clk_ok(i_nic_1g_tx_clk_ok),
      .i_nic_1g_rx_clk_ok(i_nic_1g_rx_clk_ok),
      .o_nic_1g_tx_raw_data(o_nic_1g_tx_raw_data),
      .o_nic_1g_tx_raw_valid(o_nic_1g_tx_raw_valid),
      .i_nic_1g_rx_raw_data(i_nic_1g_rx_raw_data),
      .i_nic_1g_rx_raw_valid(i_nic_1g_rx_raw_valid),
      .i_nic_1g_rx_signal_ok(i_nic_1g_rx_signal_ok),
      .i_nic_1g_phy_status(i_nic_1g_phy_status),
      .i_nic_1g_phy_diag(i_nic_1g_phy_diag),
      .o_nic_1g_phy_diag_ack(o_nic_1g_phy_diag_ack),
      .o_nic_1g_phy_ctrl(o_nic_1g_phy_ctrl),
      .o_nic_1g_rx_block_lock(o_nic_1g_rx_block_lock),
      .o_spi_cs_n(o_spi_cs_n),
      .o_spi_sck(o_spi_sck),
      .o_spi_mosi(o_spi_mosi),
      .i_spi_miso(i_spi_miso),
      .i_ddr_status(i_ddr_status),
      .o_soc_rst(o_ecc_consumer_rst),
      .o_ext_dma_awready(),
      .o_ext_dma_wready(),
      .o_ext_dma_bvalid(),
      .o_ext_dma_bid(),
      .o_ext_dma_bresp(),
      .o_ext_dma_arready(),
      .o_ext_dma_rvalid(),
      .o_ext_dma_rid(),
      .o_ext_dma_rdata(),
      .o_ext_dma_rresp(),
      .o_ext_dma_rlast(),
      .o_ext_mac_tx_tvalid(),
      .o_ext_mac_tx_tdata(),
      .o_ext_mac_tx_tkeep(),
      .o_ext_mac_tx_tlast(),
      .o_ext_mac_tx_tuser(),
      .o_ext_mac_tx_csum(),
      .o_ext_mac_rx_tready(),
      .o_ext_mac_rst(),
      .o_ext_mac_soft_rst(),
      .o_ext_mac_restart(),
      .o_ext_mac_loopback(),
      .o_ext_mac_station_addr(),
      .o_ext_mac_pause_ctrl(),
      .o_ext_mac_pause_high_water(),
      .o_ext_mac_pause_low_water(),
      .o_ext_mac_pause_interval(),
      .o_ext_mac_rx_fifo_limit(),
      .o_ext_mac_rx_fifo_limit_wr(),
      .o_ext_mac_rx_desc_starved(),
      .o_ext_axil_awvalid(),
      .o_ext_axil_awaddr(),
      .o_ext_axil_awprot(),
      .o_ext_axil_wvalid(),
      .o_ext_axil_wdata(),
      .o_ext_axil_wstrb(),
      .o_ext_axil_bready(),
      .o_ext_axil_arvalid(),
      .o_ext_axil_araddr(),
      .o_ext_axil_arprot(),
      .o_ext_axil_rready()
  );

`ifndef SYNTHESIS
  // Check the complete wrapper path on every consumer edge, including
  // programming, image loading and software or debug resets.
  always @(posedge i_clk) begin
    assert (o_ecc_consumer_rst ===
            frost_processor.cpu_and_memory_subsystem.soc.memory_errors.i_rst);
  end
`endif
endmodule : xilinx_frost_subsystem
