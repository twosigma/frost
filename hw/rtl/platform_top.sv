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
  FROST platform composition: cpu_top + soc_top. The reusable CPU connects
  through one AXI4 master, explicit core controls, and the optional FROST
  coherent-agent port. The SoC owns board memory, peripheral and debug CDC.
*/
module platform_top #(
    parameter bit ASYNC_CPU_CLOCK = 1'b0,
    parameter bit CACHE_NORMAL_MEMORY = 1'b1,
    // Number of 32-byte Normal-memory instruction-cache lines.
    parameter int unsigned NORMAL_FETCH_LINES = 256,
    parameter logic [63:0] BOOT_ADDR = 64'd0,
    parameter int unsigned MEM_SIZE_BYTES = 2 ** riscv_pkg::LowBramAddrBits,
    // Simulation mtime multiplier; use 1 for synthesis.
    parameter int unsigned SIM_TIMER_SPEEDUP = 1,
    // Cached address range; requests complete with variable latency.
    parameter int unsigned CACHED_BASE = 32'h8000_0000,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes,
    parameter int unsigned ENABLE_CACHED_TIER = 1,
    parameter int unsigned L0_CACHE_DEPTH = CACHE_NORMAL_MEMORY ?
        riscv_pkg::NormalLqL0Depth : riscv_pkg::LqL0Depth,
    parameter bit EARLY_LOAD_WAKEUP = riscv_pkg::EarlyLoadWakeup,
    parameter bit PREPARE_LOAD_WHILE_BUSY = riscv_pkg::PrepareLoadWhileBusy,
    // Cached loads read memory during the store-queue probe (load_queue
    // PROBE_LAUNCH); gated by CACHED_TIER_EN inside cpu_ooo.
    parameter bit LQ_PROBE_LAUNCH = 1'b1,
    parameter int unsigned INT_RS_DEPTH = riscv_pkg::IntRsDepth,
    parameter int unsigned DECODED_QUEUE_DEPTH = riscv_pkg::DecodedQueueDepth,
    parameter int unsigned L1_CACHE_BYTES = 128 * 1024,
    parameter int unsigned L1I_CACHE_BYTES = 16 * 1024,
    parameter int unsigned L2_CACHE_BYTES = 2 * 1024 * 1024,
    // Ways per set in the private caches and shared array.
    parameter int unsigned L1D_WAYS = 4,
    parameter int unsigned L1I_WAYS = 4,
    parameter int unsigned L2_WAYS = 4,
    // L1D_NUM_MSHR sets the L1D's request endpoints, 1 to 8: one for stores,
    // LR and atomics, and the rest for load misses in flight. L2_NUM_MSHR
    // sets the home's fills, 1 to 16; a prefetch leaves a quarter of them
    // for demand misses.
    parameter int unsigned L1D_NUM_MSHR = 8,
    parameter int unsigned L2_NUM_MSHR = 8,
    parameter int unsigned L2_NUM_WB = 4,
    // L2_PREFETCH builds the coherent home's prefetch agent, which reads up to
    // L2_PREFETCH_DISTANCE lines ahead of the hart's data and instruction
    // streams, with L2_PREFETCH_INFLIGHT data requests (1 to 3) and one
    // instruction request in flight.
    parameter int unsigned L2_PREFETCH = 1,
    parameter int unsigned L2_PREFETCH_DISTANCE = 8,
    parameter int unsigned L2_PREFETCH_INFLIGHT = 3,
    // Vector streams can cover six fills using the same data identities.
    parameter int unsigned L2_VECTOR_PREFETCH_INFLIGHT = 6,
    parameter bit L2_VECTOR_CROSS_PAGE = 1'b1,
    // L2 line size is 32 or 64 bytes. Each AXI beat carries one L2 line.
    parameter int unsigned L2_LINE_BYTES = 64,
    // Direct tag launch in the coherent home (coherence_home FAST_TAG_LAUNCH).
    parameter bit HOME_FAST_TAG_LAUNCH = 1'b1,
    // Register stages on every channel between the hart and the cluster
    // memory (cpu_top MEMORY_LINK_STAGES); 0 connects them directly.
    parameter int unsigned MEMORY_LINK_STAGES = 0,
    // Simulation-only coherent-array reset and L1I maintenance acceleration.
    parameter int unsigned SIM_FAST_MAINT = 0,
    // Behavioral main-memory model (simulation only; hardware integration
    // replaces it with the DDR controller behind the same AXI port).
    parameter int unsigned DDR_MODEL_BYTES = 64 * 1024 * 1024,
    parameter int unsigned DDR_MODEL_LATENCY = 80,
    // Per-transaction latency jitter; 0 disables it (DDR_MODEL_REORDER can
    // still vary the latency).
    // See axi_behavioral_memory.LATENCY_JITTER.
    parameter int unsigned DDR_MODEL_LATENCY_JITTER = 0,
    // 1 = the model completes transactions of different ids out of order
    // (see axi_behavioral_memory.REORDER); 0 = in issue order per channel.
    parameter int unsigned DDR_MODEL_REORDER = 0,
    // 1 = cached tier ends in the behavioral DDR model; 0 = it ends at the
    // o_ddr_axi_*/i_ddr_axi_* ports (hardware DDR controller).
    parameter int unsigned USE_BEHAVIORAL_DDR = 1,
    // Simulation only: delay local instruction AXI completions with an LFSR.
    parameter int unsigned FETCH_VALID_FUZZ = 0,
    // Low 16 bits seed the fuzz LFSR; use a nonzero value.
    parameter int unsigned FETCH_VALID_FUZZ_SEED = 32'h0000_ACE1,
    // On-silicon boot-hang classifier that can take over the console UART.
    // Keep it default-off for normal interactive software and Linux bring-up.
    parameter int unsigned ENABLE_HANG_TRIAGE = 0,
    // Triage intervals in SoC clock cycles.
    parameter int unsigned HANG_TRIAGE_QUIET_CYCLES = 32'd900_000_000,
    parameter int unsigned HANG_TRIAGE_REEMIT_CYCLES = 32'd322_265_625,
    // RISC-V debug transport: 1 = the generic 5-bit-IR JTAG TAP
    // inside this module drives the DTM from the i_jtag_* pins (simulation,
    // portable synthesis); 0 = the DTM's BSCAN-style bundle comes from the
    // board's BSCANE2 primitives on the FPGA's own TAP (boards/) and the
    // i_jtag_* pins are ignored.
    parameter int unsigned DEBUG_JTAG_TAP = 1,
    parameter int unsigned POWER_ON_RESET_ENABLE = 1,
    // CPU profiling counters (see cpu_ooo); disabled in production.
    parameter int unsigned PERF_COUNTERS = 0,
    // Vector unit: VECTOR=1 adds the vector state, VLEN is the vector
    // register width (128, 256 or 512), and VECTOR_ADVERTISE sets misa.V.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    parameter bit VECTOR_ADVERTISE = 1'b0,
    // Misaligned plain loads and stores to cached DDR run on the hart's
    // misaligned-access engine instead of trapping (cpu_ooo MISALIGNED_HW).
    parameter bit MISALIGNED_HW = 1'b0,
    // SoC clock frequency; sets the NIC's default TICK (cycles per
    // microsecond).
    parameter int unsigned CLK_FREQ_HZ = 322265625,
    // Raw TX-to-RX loopback requires one clock on both 10G MAC ports.
    parameter bit MAC_CLOCKS_SHARED = 1'b1,
    parameter int unsigned RAW_LOOPBACK = 1,
    // Enable the VCU118 secondary 1G SGMII NIC at 0x4002_2000 and
    // the boot SPI controller at 0x4002_3000. Zero omits both.
    parameter int unsigned ENABLE_1G_ETH = 0,
    // External AXI4 DMA slave ports into the coherent DMA interconnect, each
    // behind an axi_register_slice; 0 omits them.
    parameter int unsigned EXT_DMA_PORTS = 0,
    parameter int unsigned EXT_DMA_ID_BITS = 3,
    // 1 exports the primary NIC engine's core-clock AXI4-Stream and MAC
    // sideband ports and omits the internal nic_mac_10g; 0 keeps it.
    parameter int unsigned EXTERNAL_MAC = 0,
    // 1 exposes a 16 KiB external AXI4-Lite master window at
    // 0x4002_4000-0x4002_7FFF behind an axil_register_slice; 0 omits it.
    parameter int unsigned EXT_AXIL_WINDOW = 0,
    parameter int unsigned VECTOR_FP_LANES = (VLEN >= 256) ? 4 : 2,
    localparam int unsigned ExtDmaPortCount = (EXT_DMA_PORTS > 0) ? EXT_DMA_PORTS : 1
) (
    input logic i_clk,
    input logic i_cpu_clk = 1'b0,
    input logic i_clk_div4,  // Divided clock for the low-BRAM programming port
    // Hold i_rst high for at least 20 i_clk cycles (five i_clk_div4 cycles)
    // so the synchronized reset reaches the divided-clock side of each
    // dc_fifo while the main-clock side is held in reset.
    input logic i_rst,
    input logic i_power_on_rst,

    // Low-BRAM programming interface (div4 clock domain). Whole-word writes
    // update both copies in the code region. Drive all four byte enables or
    // none. Any enable writes the whole instruction word. The data copy
    // updates only the enabled bytes.
    input logic        i_instr_mem_en,
    input logic [ 3:0] i_instr_mem_we,
    input logic [31:0] i_instr_mem_addr,
    input logic [31:0] i_instr_mem_wrdata,

    output logic       o_uart_wr_en,
    output logic [7:0] o_uart_wr_data,
    output logic       o_uart_tx_clear,
    // TX status from frost.sv: room for a burst (the transmit FIFO is not
    // almost full), and transmitter empty (nothing queued or being sent).
    input  logic       i_uart_tx_ready,
    input  logic       i_uart_tx_empty,

    // UART RX interface - received data from UART
    input  logic [7:0] i_uart_rx_data,
    input  logic       i_uart_rx_break,
    input  logic       i_uart_rx_valid,
    output logic       o_uart_rx_ready,
    output logic       o_uart_rx_clear,

    // FIFO interfaces
    output logic        o_fifo0_wr_en,
    output logic [31:0] o_fifo0_wr_data,
    input  logic [31:0] i_fifo0_rd_data,
    input  logic        i_fifo0_empty,
    output logic        o_fifo0_rd_en,

    output logic        o_fifo1_wr_en,
    output logic [31:0] o_fifo1_wr_data,
    input  logic [31:0] i_fifo1_rd_data,
    input  logic        i_fifo1_empty,
    output logic        o_fifo1_rd_en,

    // External interrupt input: APLIC source 2 (the ns16550 IRQ is source 1).
    // The APLIC's machine-domain line is registered one cycle before driving MEIP.
    input logic        i_external_interrupt,
    // DDR ECC reports from the board's reader (boards/x3/x3_ecc_reader.sv on
    // the X3) for the memory error unit; a board without one ties them low.
    input logic        i_ecc_present,
    input logic        i_ecc_poll,
    input logic        i_ecc_ce_valid,
    input logic [ 7:0] i_ecc_ce_count,
    input logic        i_ecc_ce_addr_valid,
    input logic [63:0] i_ecc_ce_addr,
    input logic        i_ecc_ue_valid,
    input logic        i_ecc_ue_addr_valid,
    input logic [63:0] i_ecc_ue_addr,

    // RISC-V debug transport pins (see DEBUG_JTAG_TAP).
    input  logic i_jtag_tck,
    input  logic i_jtag_tms,
    input  logic i_jtag_tdi,
    input  logic i_jtag_trst_n,
    output logic o_jtag_tdo,
    input  logic i_dtm_bscan_tck,
    input  logic i_dtm_bscan_tdi,
    input  logic i_dtm_bscan_tlr,
    input  logic i_dtm_bscan_capture,
    input  logic i_dtm_bscan_shift,
    input  logic i_dtm_bscan_update,
    input  logic i_dtm_bscan_sel_dtmcs,
    input  logic i_dtm_bscan_sel_dmi,
    output logic o_dtm_bscan_tdo_dtmcs,
    output logic o_dtm_bscan_tdo_dmi,

    // DDR AXI master (cache-hierarchy bridge): single-beat transfers of one
    // L2 line each, 512 bits wide with 64-byte lines. Quiescent when
    // USE_BEHAVIORAL_DDR=1 or the cached tier is disabled. Transaction ids
    // are the L2's downstream ids (DdrAxiIdBits wide, board-fixed).
    // i_ddr_axi_rst (i_clk domain) is the reset of the interconnect behind
    // these ports; the behavioral memory uses the fabric reset.
    input  logic                                 i_ddr_axi_rst,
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

    // NIC (hw/rtl/peripherals/nic): the MAC clocks and their
    // presence levels, the raw PMA interface, the board's PHY lines and the
    // PCS block lock (synchronized to i_clk). The NIC lives with the cached
    // tier (its DMA port); without the tier its window reads zero.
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
    input  logic [1:0] i_ddr_status = 2'b11,

    // Core-domain synchronous active-high reset for external board blocks
    // sharing i_clk.
    output logic o_soc_rst,
`ifdef FROST_RVY
    // The board image loader waits for pre-reset AXI responses to drain.
    output logic o_cpu_axi_idle,
`endif

    // Optional external AXI4 DMA slave ports (EXT_DMA_PORTS > 0). Flat
    // per-port vectors: port p occupies [p*W +: W].
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_awvalid = '0,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_awready,
    input  logic [ExtDmaPortCount*EXT_DMA_ID_BITS-1:0] i_ext_dma_awid = '0,
    input  logic [             ExtDmaPortCount*64-1:0] i_ext_dma_awaddr = '0,
    input  logic [              ExtDmaPortCount*8-1:0] i_ext_dma_awlen = '0,
    input  logic [              ExtDmaPortCount*3-1:0] i_ext_dma_awsize = '0,
    input  logic [              ExtDmaPortCount*2-1:0] i_ext_dma_awburst = '0,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_awlock = '0,
    input  logic [              ExtDmaPortCount*4-1:0] i_ext_dma_awcache = '0,
    input  logic [              ExtDmaPortCount*3-1:0] i_ext_dma_awprot = '0,
    input  logic [              ExtDmaPortCount*4-1:0] i_ext_dma_awqos = '0,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_wvalid = '0,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_wready,
    input  logic [            ExtDmaPortCount*256-1:0] i_ext_dma_wdata = '0,
    input  logic [             ExtDmaPortCount*32-1:0] i_ext_dma_wstrb = '0,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_wlast = '0,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_bvalid,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_bready = '0,
    output logic [ExtDmaPortCount*EXT_DMA_ID_BITS-1:0] o_ext_dma_bid,
    output logic [              ExtDmaPortCount*2-1:0] o_ext_dma_bresp,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_arvalid = '0,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_arready,
    input  logic [ExtDmaPortCount*EXT_DMA_ID_BITS-1:0] i_ext_dma_arid = '0,
    input  logic [             ExtDmaPortCount*64-1:0] i_ext_dma_araddr = '0,
    input  logic [              ExtDmaPortCount*8-1:0] i_ext_dma_arlen = '0,
    input  logic [              ExtDmaPortCount*3-1:0] i_ext_dma_arsize = '0,
    input  logic [              ExtDmaPortCount*2-1:0] i_ext_dma_arburst = '0,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_arlock = '0,
    input  logic [              ExtDmaPortCount*4-1:0] i_ext_dma_arcache = '0,
    input  logic [              ExtDmaPortCount*3-1:0] i_ext_dma_arprot = '0,
    input  logic [              ExtDmaPortCount*4-1:0] i_ext_dma_arqos = '0,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_rvalid,
    input  logic [                ExtDmaPortCount-1:0] i_ext_dma_rready = '0,
    output logic [ExtDmaPortCount*EXT_DMA_ID_BITS-1:0] o_ext_dma_rid,
    output logic [            ExtDmaPortCount*256-1:0] o_ext_dma_rdata,
    output logic [              ExtDmaPortCount*2-1:0] o_ext_dma_rresp,
    output logic [                ExtDmaPortCount-1:0] o_ext_dma_rlast,

    // Optional external MAC boundary (EXTERNAL_MAC != 0).
    output logic             o_ext_mac_tx_tvalid,
    input  logic             i_ext_mac_tx_tready = 1'b0,
    output logic [     63:0] o_ext_mac_tx_tdata,
    output logic [      7:0] o_ext_mac_tx_tkeep,
    output logic             o_ext_mac_tx_tlast,
    output logic             o_ext_mac_tx_tuser,
    output logic [     14:0] o_ext_mac_tx_csum,
    input  logic             i_ext_mac_rx_tvalid = 1'b0,
    output logic             o_ext_mac_rx_tready,
    input  logic [     63:0] i_ext_mac_rx_tdata = '0,
    input  logic [      7:0] i_ext_mac_rx_tkeep = '0,
    input  logic             i_ext_mac_rx_tlast = 1'b0,
    output logic             o_ext_mac_rst,
    output logic             o_ext_mac_soft_rst,
    output logic             o_ext_mac_restart,
    input  logic [      1:0] i_ext_mac_ready = '0,
    input  logic [      7:0] i_ext_mac_link = '0,
    input  logic             i_ext_mac_raw_loopback_en = 1'b0,
    output logic             o_ext_mac_loopback,
    output logic [     47:0] o_ext_mac_station_addr,
    output logic [      1:0] o_ext_mac_pause_ctrl,
    output logic [     13:0] o_ext_mac_pause_high_water,
    output logic [     13:0] o_ext_mac_pause_low_water,
    output logic [     15:0] o_ext_mac_pause_interval,
    output logic [     13:0] o_ext_mac_rx_fifo_limit,
    output logic             o_ext_mac_rx_fifo_limit_wr,
    input  logic             i_ext_mac_rx_fifo_limit_busy = 1'b0,
    output logic             o_ext_mac_rx_desc_starved,
    input  logic [21*64-1:0] i_ext_mac_totals = '0,

    // Optional external AXI4-Lite master window at 0x4002_4000-0x4002_7FFF
    // (16 KiB, EXT_AXIL_WINDOW != 0).
    output logic        o_ext_axil_awvalid,
    input  logic        i_ext_axil_awready = 1'b0,
    output logic [13:0] o_ext_axil_awaddr,
    output logic [ 2:0] o_ext_axil_awprot,
    output logic        o_ext_axil_wvalid,
    input  logic        i_ext_axil_wready = 1'b0,
    output logic [63:0] o_ext_axil_wdata,
    output logic [ 7:0] o_ext_axil_wstrb,
    input  logic        i_ext_axil_bvalid = 1'b0,
    output logic        o_ext_axil_bready,
    input  logic [ 1:0] i_ext_axil_bresp = '0,
    output logic        o_ext_axil_arvalid,
    input  logic        i_ext_axil_arready = 1'b0,
    output logic [13:0] o_ext_axil_araddr,
    output logic [ 2:0] o_ext_axil_arprot,
    input  logic        i_ext_axil_rvalid = 1'b0,
    output logic        o_ext_axil_rready,
    input  logic [63:0] i_ext_axil_rdata = '0,
    input  logic [ 1:0] i_ext_axil_rresp = '0
);

  wire cpu_clk = ASYNC_CPU_CLOCK ? i_cpu_clk : i_clk;
  logic cpu_rst;
  logic cpu_rst_next;
  logic cpu_axi_rst;
  riscv_pkg::interrupt_t cpu_interrupts;
  logic cpu_msi_valid, cpu_msi_level;
  logic [10:0] cpu_msi_id;
  logic cpu_seip;
  logic [63:0] cpu_mtime;
  logic imem_sync_done;
  logic dbg_haltreq;
  logic dbg_go;
  logic [31:0] dbg_go_addr;
  logic [riscv_pkg::DbgDataW-1:0] dbg_data;
  logic dbg_data_we;
  logic [riscv_pkg::DbgDataW-1:0] dbg_data_wdata;
  logic debug_mode;
  logic dbg_parked;
  logic dbg_cmd_err;
  logic dbg_go_taken;
  logic commit_valid;
  logic [5:0] debug_irq_status;
  logic [riscv_pkg::XLEN-1:0] debug_commit_pc;
  logic [riscv_pkg::XLEN-1:0] debug_commit_2_pc;
  logic [1:0] debug_commit_valid;
  logic fatal_error;
  logic [riscv_pkg::PhysAddrBits-1:0] fatal_addr;
  logic coherent_req_valid;
  logic coherent_req_non_alloc;
  logic coherent_req_ready;
  logic coherent_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] coherent_req_addr;
  logic [255:0] coherent_req_wdata;
  logic [31:0] coherent_req_wstrb;
  logic [3:0] coherent_req_id;
  logic coherent_resp_valid;
  logic [3:0] coherent_resp_id;
  logic [255:0] coherent_resp_rdata;
  logic coherent_resp_error;
  logic axi_awvalid;
  logic axi_awready;
  logic [6-1:0] axi_awid;
  logic [riscv_pkg::PhysAddrBits-1:0] axi_awaddr;
  logic [7:0] axi_awlen;
  logic [2:0] axi_awsize;
  logic [1:0] axi_awburst;
  logic axi_awlock;
  logic [3:0] axi_awcache;
  logic [2:0] axi_awprot;
  logic [3:0] axi_awqos;
  logic [3:0] axi_awregion;
  // RVY tag setup of FROST's own SoC (cpu_top EXTERNAL_TAGS): the define
  // FROST_RVY_EXTERNAL_TAGS=1 selects the external setup, in which the
  // behavioral DDR stores the tags that leave cpu_top on WUSER. The AXI
  // user width then holds one tag per 16 bytes of a line. Either setup needs
  // that width: the hart's capability-width access of the low block RAM
  // carries its tag on the user bit of its granule's lane.
`ifdef FROST_RVY_EXTERNAL_TAGS
  localparam bit ExternalTags = riscv_pkg::RVY && (`FROST_RVY_EXTERNAL_TAGS != 0);
`else
  localparam bit ExternalTags = 1'b0;
`endif
  localparam int unsigned AxiUserBits = riscv_pkg::RVY ? L2_LINE_BYTES / 16 : 1;
  // RVY: the handshake that clears the low block RAM's capability tags
  // after a CPU reset, between the CPU's AXI master and the SoC.
  logic tag_clear_req, tag_clear_done;
  logic [AxiUserBits-1:0] axi_awuser;
  logic axi_wvalid;
  logic axi_wready;
  logic [L2_LINE_BYTES*8-1:0] axi_wdata;
  logic [L2_LINE_BYTES-1:0] axi_wstrb;
  logic axi_wlast;
  logic [AxiUserBits-1:0] axi_wuser;
  logic axi_bvalid;
  logic axi_bready;
  logic [6-1:0] axi_bid;
  logic [1:0] axi_bresp;
  logic [AxiUserBits-1:0] axi_buser;
  logic axi_arvalid;
  logic axi_arready;
  logic [6-1:0] axi_arid;
  logic [riscv_pkg::PhysAddrBits-1:0] axi_araddr;
  logic [7:0] axi_arlen;
  logic [2:0] axi_arsize;
  logic [1:0] axi_arburst;
  logic axi_arlock;
  logic [3:0] axi_arcache;
  logic [2:0] axi_arprot;
  logic [3:0] axi_arqos;
  logic [3:0] axi_arregion;
  logic [AxiUserBits-1:0] axi_aruser;
  logic axi_rvalid;
  logic axi_rready;
  logic [6-1:0] axi_rid;
  logic [L2_LINE_BYTES*8-1:0] axi_rdata;
  logic [1:0] axi_rresp;
  logic axi_rlast;
  logic [AxiUserBits-1:0] axi_ruser;

  initial begin
    if (!riscv_pkg::PmaUsesFrostMap || 64'(CACHED_BASE) != riscv_pkg::DdrBase ||
        CACHED_SIZE_BYTES != riscv_pkg::DdrCapacityBytes)
      $fatal(
          1,
          "platform_top: FROST SoC requires its default map; integrate cpu_top directly for another map"
      );
  end

  cpu_top #(
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .NORMAL_MEMORY_WRITER(ENABLE_1G_ETH != 0),
      .NORMAL_FETCH_LINES(NORMAL_FETCH_LINES),
      .ENABLE_CACHED_TIER(ENABLE_CACHED_TIER),
      .L0_CACHE_DEPTH(L0_CACHE_DEPTH),
      .EARLY_LOAD_WAKEUP(EARLY_LOAD_WAKEUP),
      .PREPARE_LOAD_WHILE_BUSY(PREPARE_LOAD_WHILE_BUSY),
      .LQ_PROBE_LAUNCH(LQ_PROBE_LAUNCH),
      .INT_RS_DEPTH(INT_RS_DEPTH),
      .DECODED_QUEUE_DEPTH(DECODED_QUEUE_DEPTH),
      .L1_CACHE_BYTES(L1_CACHE_BYTES),
      .L1I_CACHE_BYTES(L1I_CACHE_BYTES),
      .L2_CACHE_BYTES(L2_CACHE_BYTES),
      .L1D_WAYS(L1D_WAYS),
      .L1I_WAYS(L1I_WAYS),
      .L2_WAYS(L2_WAYS),
      .L1D_NUM_MSHR(L1D_NUM_MSHR),
      .L2_NUM_MSHR(L2_NUM_MSHR),
      .L2_NUM_WB(L2_NUM_WB),
      .L2_PREFETCH(L2_PREFETCH),
      .L2_PREFETCH_DISTANCE(L2_PREFETCH_DISTANCE),
      .L2_PREFETCH_INFLIGHT(L2_PREFETCH_INFLIGHT),
      .L2_VECTOR_PREFETCH_INFLIGHT(L2_VECTOR_PREFETCH_INFLIGHT),
      .L2_VECTOR_CROSS_PAGE(L2_VECTOR_CROSS_PAGE),
      .L2_LINE_BYTES(L2_LINE_BYTES),
      .HOME_FAST_TAG_LAUNCH(HOME_FAST_TAG_LAUNCH),
      .SIM_FAST_MAINT(SIM_FAST_MAINT),
      .PERF_COUNTERS(PERF_COUNTERS),
      .VECTOR(VECTOR),
      .VLEN(VLEN),
      .VECTOR_FP_LANES(VECTOR_FP_LANES),
      .VECTOR_ADVERTISE(VECTOR_ADVERTISE),
      .MISALIGNED_HW(MISALIGNED_HW),
      .MEMORY_LINK_STAGES(MEMORY_LINK_STAGES),
      .ENABLE_COHERENCE(ENABLE_CACHED_TIER != 0),
      .RESET_NEXT(1'b1),
      .RESET_ASYNC(1'b0),
      .AXI_USER_BITS(AxiUserBits),
      .EXTERNAL_TAGS(ExternalTags),
      .TAG_CLEAR_HANDSHAKE(riscv_pkg::RVY)
  ) cpu (
      .i_clk(cpu_clk),
      .i_rst(cpu_rst),
      .i_rst_next(cpu_rst_next),
      .i_axi_rst(cpu_axi_rst),
      .i_boot_addr(BOOT_ADDR),
      .i_interrupts(cpu_interrupts),
      .i_seip(cpu_seip),
      .i_msi_valid(cpu_msi_valid),
      .i_msi_level(cpu_msi_level),
      .i_msi_id(cpu_msi_id),
      .i_mtime(cpu_mtime),
      .i_disable_branch_prediction(1'b0),
      .i_imem_sync_done(imem_sync_done),
      .i_dbg_haltreq(dbg_haltreq),
      .i_dbg_go(dbg_go),
      .i_dbg_go_addr(dbg_go_addr),
      .i_dbg_data(dbg_data),
      .o_dbg_data_we(dbg_data_we),
      .o_dbg_data_wdata(dbg_data_wdata),
      .o_debug_mode(debug_mode),
      .o_dbg_parked(dbg_parked),
      .o_dbg_cmd_err(dbg_cmd_err),
      .o_dbg_go_taken(dbg_go_taken),
      .o_rst_done(),
      .o_commit_valid(commit_valid),
      .o_debug_irq_status(debug_irq_status),
      .o_debug_commit_pc(debug_commit_pc),
      .o_debug_commit_2_pc(debug_commit_2_pc),
      .o_debug_commit_valid(debug_commit_valid),
      .o_fatal_error(fatal_error),
      .o_fatal_addr(fatal_addr),
`ifdef FROST_RVY
      .o_axi_idle(o_cpu_axi_idle),
`else
      .o_axi_idle(),
`endif
      .i_coherent_req_valid(coherent_req_valid),
      .o_coherent_req_ready(coherent_req_ready),
      .i_coherent_req_write(coherent_req_write),
      .i_coherent_req_addr(coherent_req_addr),
      .i_coherent_req_wdata(coherent_req_wdata),
      .i_coherent_req_wstrb(coherent_req_wstrb),
      .i_coherent_req_id(coherent_req_id),
      .i_coherent_req_non_alloc(coherent_req_non_alloc),
      .o_coherent_resp_valid(coherent_resp_valid),
      .o_coherent_resp_id(coherent_resp_id),
      .o_coherent_resp_rdata(coherent_resp_rdata),
      .o_coherent_resp_error(coherent_resp_error),
      .o_axi_awvalid(axi_awvalid),
      .i_axi_awready(axi_awready),
      .o_axi_awid(axi_awid),
      .o_axi_awaddr(axi_awaddr),
      .o_axi_awlen(axi_awlen),
      .o_axi_awsize(axi_awsize),
      .o_axi_awburst(axi_awburst),
      .o_axi_awlock(axi_awlock),
      .o_axi_awcache(axi_awcache),
      .o_axi_awprot(axi_awprot),
      .o_axi_awqos(axi_awqos),
      .o_axi_awregion(axi_awregion),
      .o_axi_awuser(axi_awuser),
      .o_axi_wvalid(axi_wvalid),
      .i_axi_wready(axi_wready),
      .o_axi_wdata(axi_wdata),
      .o_axi_wstrb(axi_wstrb),
      .o_axi_wlast(axi_wlast),
      .o_axi_wuser(axi_wuser),
      .i_axi_bvalid(axi_bvalid),
      .o_axi_bready(axi_bready),
      .i_axi_bid(axi_bid),
      .i_axi_bresp(axi_bresp),
      .i_axi_buser(axi_buser),
      .o_axi_arvalid(axi_arvalid),
      .i_axi_arready(axi_arready),
      .o_axi_arid(axi_arid),
      .o_axi_araddr(axi_araddr),
      .o_axi_arlen(axi_arlen),
      .o_axi_arsize(axi_arsize),
      .o_axi_arburst(axi_arburst),
      .o_axi_arlock(axi_arlock),
      .o_axi_arcache(axi_arcache),
      .o_axi_arprot(axi_arprot),
      .o_axi_arqos(axi_arqos),
      .o_axi_arregion(axi_arregion),
      .o_axi_aruser(axi_aruser),
      .i_axi_rvalid(axi_rvalid),
      .o_axi_rready(axi_rready),
      .i_axi_rid(axi_rid),
      .i_axi_rdata(axi_rdata),
      .i_axi_rresp(axi_rresp),
      .i_axi_rlast(axi_rlast),
      .i_axi_ruser(axi_ruser),
      .o_tag_clear_req(tag_clear_req),
      .i_tag_clear_done(tag_clear_done)
  );

  soc_top #(
      .ASYNC_CPU_CLOCK(ASYNC_CPU_CLOCK),
      .AXI_USER_BITS(AxiUserBits),
      .EXTERNAL_TAGS(ExternalTags),
      .MEM_SIZE_BYTES(MEM_SIZE_BYTES),
      .SIM_TIMER_SPEEDUP(SIM_TIMER_SPEEDUP),
      .CACHED_BASE(64'(CACHED_BASE)),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES),
      .ENABLE_CACHED_TIER(ENABLE_CACHED_TIER),
      .L2_LINE_BYTES(L2_LINE_BYTES),
      .L2_NUM_MSHR(L2_NUM_MSHR),
      .L2_NUM_WB(L2_NUM_WB),
      .DDR_MODEL_BYTES(DDR_MODEL_BYTES),
      .DDR_MODEL_LATENCY(DDR_MODEL_LATENCY),
      .DDR_MODEL_LATENCY_JITTER(DDR_MODEL_LATENCY_JITTER),
      .DDR_MODEL_REORDER(DDR_MODEL_REORDER),
      .USE_BEHAVIORAL_DDR(USE_BEHAVIORAL_DDR),
      .FETCH_VALID_FUZZ(FETCH_VALID_FUZZ),
      .FETCH_VALID_FUZZ_SEED(FETCH_VALID_FUZZ_SEED),
      .ENABLE_HANG_TRIAGE(ENABLE_HANG_TRIAGE),
      .HANG_TRIAGE_QUIET_CYCLES(HANG_TRIAGE_QUIET_CYCLES),
      .HANG_TRIAGE_REEMIT_CYCLES(HANG_TRIAGE_REEMIT_CYCLES),
      .DEBUG_JTAG_TAP(DEBUG_JTAG_TAP),
      .POWER_ON_RESET_ENABLE(POWER_ON_RESET_ENABLE),
      .CLK_FREQ_HZ(CLK_FREQ_HZ),
      .MAC_CLOCKS_SHARED(MAC_CLOCKS_SHARED),
      .RAW_LOOPBACK(RAW_LOOPBACK),
      .ENABLE_1G_ETH(ENABLE_1G_ETH),
      .EXT_DMA_PORTS(EXT_DMA_PORTS),
      .EXT_DMA_ID_BITS(EXT_DMA_ID_BITS),
      .EXTERNAL_MAC(EXTERNAL_MAC),
      .EXT_AXIL_WINDOW(EXT_AXIL_WINDOW)
  ) soc (
      .i_power_on_rst(i_power_on_rst),
      .i_clk(i_clk),
      .i_cpu_clk(cpu_clk),
      .i_clk_div4(i_clk_div4),
      .i_rst(i_rst),
      .i_instr_mem_en(i_instr_mem_en),
      .i_instr_mem_we(i_instr_mem_we),
      .i_instr_mem_addr(i_instr_mem_addr),
      .i_instr_mem_wrdata(i_instr_mem_wrdata),
      .o_uart_wr_en(o_uart_wr_en),
      .o_uart_wr_data(o_uart_wr_data),
      .o_uart_tx_clear(o_uart_tx_clear),
      .i_uart_tx_ready(i_uart_tx_ready),
      .i_uart_tx_empty(i_uart_tx_empty),
      .i_uart_rx_data(i_uart_rx_data),
      .i_uart_rx_break(i_uart_rx_break),
      .i_uart_rx_valid(i_uart_rx_valid),
      .o_uart_rx_ready(o_uart_rx_ready),
      .o_uart_rx_clear(o_uart_rx_clear),
      .o_fifo0_wr_en(o_fifo0_wr_en),
      .o_fifo0_wr_data(o_fifo0_wr_data),
      .i_fifo0_rd_data(i_fifo0_rd_data),
      .i_fifo0_empty(i_fifo0_empty),
      .o_fifo0_rd_en(o_fifo0_rd_en),
      .o_fifo1_wr_en(o_fifo1_wr_en),
      .o_fifo1_wr_data(o_fifo1_wr_data),
      .i_fifo1_rd_data(i_fifo1_rd_data),
      .i_fifo1_empty(i_fifo1_empty),
      .o_fifo1_rd_en(o_fifo1_rd_en),
      .i_external_interrupt(i_external_interrupt),
      .i_ecc_present(i_ecc_present),
      .i_ecc_poll(i_ecc_poll),
      .i_ecc_ce_valid(i_ecc_ce_valid),
      .i_ecc_ce_count(i_ecc_ce_count),
      .i_ecc_ce_addr_valid(i_ecc_ce_addr_valid),
      .i_ecc_ce_addr(i_ecc_ce_addr),
      .i_ecc_ue_valid(i_ecc_ue_valid),
      .i_ecc_ue_addr_valid(i_ecc_ue_addr_valid),
      .i_ecc_ue_addr(i_ecc_ue_addr),
      .i_jtag_tck(i_jtag_tck),
      .i_jtag_tms(i_jtag_tms),
      .i_jtag_tdi(i_jtag_tdi),
      .i_jtag_trst_n(i_jtag_trst_n),
      .o_jtag_tdo(o_jtag_tdo),
      .i_dtm_bscan_tck(i_dtm_bscan_tck),
      .i_dtm_bscan_tdi(i_dtm_bscan_tdi),
      .i_dtm_bscan_tlr(i_dtm_bscan_tlr),
      .i_dtm_bscan_capture(i_dtm_bscan_capture),
      .i_dtm_bscan_shift(i_dtm_bscan_shift),
      .i_dtm_bscan_update(i_dtm_bscan_update),
      .i_dtm_bscan_sel_dtmcs(i_dtm_bscan_sel_dtmcs),
      .i_dtm_bscan_sel_dmi(i_dtm_bscan_sel_dmi),
      .o_dtm_bscan_tdo_dtmcs(o_dtm_bscan_tdo_dtmcs),
      .o_dtm_bscan_tdo_dmi(o_dtm_bscan_tdo_dmi),
      .i_ddr_axi_rst(i_ddr_axi_rst),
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
      .o_soc_rst(o_soc_rst),
      .i_ext_dma_awvalid(i_ext_dma_awvalid),
      .o_ext_dma_awready(o_ext_dma_awready),
      .i_ext_dma_awid(i_ext_dma_awid),
      .i_ext_dma_awaddr(i_ext_dma_awaddr),
      .i_ext_dma_awlen(i_ext_dma_awlen),
      .i_ext_dma_awsize(i_ext_dma_awsize),
      .i_ext_dma_awburst(i_ext_dma_awburst),
      .i_ext_dma_awlock(i_ext_dma_awlock),
      .i_ext_dma_awcache(i_ext_dma_awcache),
      .i_ext_dma_awprot(i_ext_dma_awprot),
      .i_ext_dma_awqos(i_ext_dma_awqos),
      .i_ext_dma_wvalid(i_ext_dma_wvalid),
      .o_ext_dma_wready(o_ext_dma_wready),
      .i_ext_dma_wdata(i_ext_dma_wdata),
      .i_ext_dma_wstrb(i_ext_dma_wstrb),
      .i_ext_dma_wlast(i_ext_dma_wlast),
      .o_ext_dma_bvalid(o_ext_dma_bvalid),
      .i_ext_dma_bready(i_ext_dma_bready),
      .o_ext_dma_bid(o_ext_dma_bid),
      .o_ext_dma_bresp(o_ext_dma_bresp),
      .i_ext_dma_arvalid(i_ext_dma_arvalid),
      .o_ext_dma_arready(o_ext_dma_arready),
      .i_ext_dma_arid(i_ext_dma_arid),
      .i_ext_dma_araddr(i_ext_dma_araddr),
      .i_ext_dma_arlen(i_ext_dma_arlen),
      .i_ext_dma_arsize(i_ext_dma_arsize),
      .i_ext_dma_arburst(i_ext_dma_arburst),
      .i_ext_dma_arlock(i_ext_dma_arlock),
      .i_ext_dma_arcache(i_ext_dma_arcache),
      .i_ext_dma_arprot(i_ext_dma_arprot),
      .i_ext_dma_arqos(i_ext_dma_arqos),
      .o_ext_dma_rvalid(o_ext_dma_rvalid),
      .i_ext_dma_rready(i_ext_dma_rready),
      .o_ext_dma_rid(o_ext_dma_rid),
      .o_ext_dma_rdata(o_ext_dma_rdata),
      .o_ext_dma_rresp(o_ext_dma_rresp),
      .o_ext_dma_rlast(o_ext_dma_rlast),
      .o_ext_mac_tx_tvalid(o_ext_mac_tx_tvalid),
      .i_ext_mac_tx_tready(i_ext_mac_tx_tready),
      .o_ext_mac_tx_tdata(o_ext_mac_tx_tdata),
      .o_ext_mac_tx_tkeep(o_ext_mac_tx_tkeep),
      .o_ext_mac_tx_tlast(o_ext_mac_tx_tlast),
      .o_ext_mac_tx_tuser(o_ext_mac_tx_tuser),
      .o_ext_mac_tx_csum(o_ext_mac_tx_csum),
      .i_ext_mac_rx_tvalid(i_ext_mac_rx_tvalid),
      .o_ext_mac_rx_tready(o_ext_mac_rx_tready),
      .i_ext_mac_rx_tdata(i_ext_mac_rx_tdata),
      .i_ext_mac_rx_tkeep(i_ext_mac_rx_tkeep),
      .i_ext_mac_rx_tlast(i_ext_mac_rx_tlast),
      .o_ext_mac_rst(o_ext_mac_rst),
      .o_ext_mac_soft_rst(o_ext_mac_soft_rst),
      .o_ext_mac_restart(o_ext_mac_restart),
      .i_ext_mac_ready(i_ext_mac_ready),
      .i_ext_mac_link(i_ext_mac_link),
      .i_ext_mac_raw_loopback_en(i_ext_mac_raw_loopback_en),
      .o_ext_mac_loopback(o_ext_mac_loopback),
      .o_ext_mac_station_addr(o_ext_mac_station_addr),
      .o_ext_mac_pause_ctrl(o_ext_mac_pause_ctrl),
      .o_ext_mac_pause_high_water(o_ext_mac_pause_high_water),
      .o_ext_mac_pause_low_water(o_ext_mac_pause_low_water),
      .o_ext_mac_pause_interval(o_ext_mac_pause_interval),
      .o_ext_mac_rx_fifo_limit(o_ext_mac_rx_fifo_limit),
      .o_ext_mac_rx_fifo_limit_wr(o_ext_mac_rx_fifo_limit_wr),
      .i_ext_mac_rx_fifo_limit_busy(i_ext_mac_rx_fifo_limit_busy),
      .o_ext_mac_rx_desc_starved(o_ext_mac_rx_desc_starved),
      .i_ext_mac_totals(i_ext_mac_totals),
      .o_ext_axil_awvalid(o_ext_axil_awvalid),
      .i_ext_axil_awready(i_ext_axil_awready),
      .o_ext_axil_awaddr(o_ext_axil_awaddr),
      .o_ext_axil_awprot(o_ext_axil_awprot),
      .o_ext_axil_wvalid(o_ext_axil_wvalid),
      .i_ext_axil_wready(i_ext_axil_wready),
      .o_ext_axil_wdata(o_ext_axil_wdata),
      .o_ext_axil_wstrb(o_ext_axil_wstrb),
      .i_ext_axil_bvalid(i_ext_axil_bvalid),
      .o_ext_axil_bready(o_ext_axil_bready),
      .i_ext_axil_bresp(i_ext_axil_bresp),
      .o_ext_axil_arvalid(o_ext_axil_arvalid),
      .i_ext_axil_arready(i_ext_axil_arready),
      .o_ext_axil_araddr(o_ext_axil_araddr),
      .o_ext_axil_arprot(o_ext_axil_arprot),
      .i_ext_axil_rvalid(i_ext_axil_rvalid),
      .o_ext_axil_rready(o_ext_axil_rready),
      .i_ext_axil_rdata(i_ext_axil_rdata),
      .i_ext_axil_rresp(i_ext_axil_rresp),
      .o_cpu_rst(cpu_rst),
      .o_cpu_rst_next(cpu_rst_next),
      .o_cpu_axi_rst(cpu_axi_rst),
      .o_cpu_interrupts(cpu_interrupts),
      .o_cpu_seip(cpu_seip),
      .o_cpu_msi_valid(cpu_msi_valid),
      .o_cpu_msi_level(cpu_msi_level),
      .o_cpu_msi_id(cpu_msi_id),
      .o_cpu_mtime(cpu_mtime),
      .o_imem_sync_done(imem_sync_done),
      .o_dbg_haltreq(dbg_haltreq),
      .o_dbg_go(dbg_go),
      .o_dbg_go_addr(dbg_go_addr),
      .o_dbg_data(dbg_data),
      .i_dbg_data_we(dbg_data_we),
      .i_dbg_data_wdata(dbg_data_wdata),
      .i_debug_mode(debug_mode),
      .i_dbg_parked(dbg_parked),
      .i_dbg_cmd_err(dbg_cmd_err),
      .i_dbg_go_taken(dbg_go_taken),
      .i_dbg_fatal_stop(fatal_error),
      .i_commit_valid(commit_valid),
      .i_debug_irq_status(debug_irq_status),
      .i_debug_commit_pc(debug_commit_pc),
      .i_debug_commit_2_pc(debug_commit_2_pc),
      .i_debug_commit_valid(debug_commit_valid),
      .o_coherent_req_valid(coherent_req_valid),
      .i_coherent_req_ready(coherent_req_ready),
      .o_coherent_req_write(coherent_req_write),
      .o_coherent_req_addr(coherent_req_addr),
      .o_coherent_req_wdata(coherent_req_wdata),
      .o_coherent_req_wstrb(coherent_req_wstrb),
      .o_coherent_req_id(coherent_req_id),
      .o_coherent_req_non_alloc(coherent_req_non_alloc),
      .i_coherent_resp_valid(coherent_resp_valid),
      .i_coherent_resp_id(coherent_resp_id),
      .i_coherent_resp_rdata(coherent_resp_rdata),
      .i_coherent_resp_error(coherent_resp_error),
      .i_axi_awvalid(axi_awvalid),
      .o_axi_awready(axi_awready),
      .i_axi_awid(axi_awid),
      .i_axi_awaddr(axi_awaddr),
      .i_axi_awlen(axi_awlen),
      .i_axi_awsize(axi_awsize),
      .i_axi_awburst(axi_awburst),
      .i_axi_awlock(axi_awlock),
      .i_axi_awcache(axi_awcache),
      .i_axi_awprot(axi_awprot),
      .i_axi_awqos(axi_awqos),
      .i_axi_awregion(axi_awregion),
      .i_axi_awuser(axi_awuser),
      .i_axi_wvalid(axi_wvalid),
      .o_axi_wready(axi_wready),
      .i_axi_wdata(axi_wdata),
      .i_axi_wstrb(axi_wstrb),
      .i_axi_wlast(axi_wlast),
      .i_axi_wuser(axi_wuser),
      .o_axi_bvalid(axi_bvalid),
      .i_axi_bready(axi_bready),
      .o_axi_bid(axi_bid),
      .o_axi_bresp(axi_bresp),
      .o_axi_buser(axi_buser),
      .i_axi_arvalid(axi_arvalid),
      .o_axi_arready(axi_arready),
      .i_axi_arid(axi_arid),
      .i_axi_araddr(axi_araddr),
      .i_axi_arlen(axi_arlen),
      .i_axi_arsize(axi_arsize),
      .i_axi_arburst(axi_arburst),
      .i_axi_arlock(axi_arlock),
      .i_axi_arcache(axi_arcache),
      .i_axi_arprot(axi_arprot),
      .i_axi_arqos(axi_arqos),
      .i_axi_arregion(axi_arregion),
      .i_axi_aruser(axi_aruser),
      .o_axi_rvalid(axi_rvalid),
      .i_axi_rready(axi_rready),
      .o_axi_rid(axi_rid),
      .o_axi_rdata(axi_rdata),
      .o_axi_rresp(axi_rresp),
      .o_axi_rlast(axi_rlast),
      .o_axi_ruser(axi_ruser),
      .i_tag_clear_req(tag_clear_req),
      .o_tag_clear_done(tag_clear_done)
  );
endmodule : platform_top
