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
  FROST system top level: the CPU/SoC integration (platform_top), reset
  synchronization, the UART with its clock-crossing FIFOs, and the two MMIO
  FIFOs. The debug transport arrives on i_jtag_* (generic TAP) or, with
  DEBUG_JTAG_TAP=0, as the board's BSCAN bundle. i_clk runs the SoC. The CPU
  uses i_clk unless ASYNC_CPU_CLOCK=1 selects i_cpu_clk. i_clk_div4 runs the
  UART and the BRAM programming port that the JTAG loader uses. i_clk and
  i_clk_div4 are related, so their dual-clock FIFOs use binary pointers.
  FROST_XILINX_PRIMS selects primitive implementations for supported cells;
  other builds use portable RTL.
*/
module frost #(
    parameter bit ASYNC_CPU_CLOCK = 1'b0,
    parameter bit CACHE_NORMAL_MEMORY = 1'b1,
    // Number of 32-byte Normal-memory instruction-cache lines.
    parameter int unsigned NORMAL_FETCH_LINES = 256,
    parameter int unsigned CLK_FREQ_HZ = 322265625,
    // Low-memory size; override in simulation with Verilator -G.
    parameter int unsigned MEM_SIZE_BYTES = 2 ** 18,
    // Simulation mtime multiplier; use 1 for synthesis.
    parameter int unsigned SIM_TIMER_SPEEDUP = 1,
    // Cached region [CACHED_BASE, CACHED_BASE + CACHED_SIZE_BYTES), backed by
    // write-back caches and DDR. Supports several tagged loads and eight ordered
    // combining store records, with variable-latency handshakes.
    parameter int unsigned CACHED_BASE = 32'h8000_0000,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes,
    // 0 omits the DDR cache hierarchy. DDR loads, AMOs and vector stores fault.
    // Plain scalar DDR stores have no effect.
    parameter int unsigned ENABLE_CACHED_TIER = 0,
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
    // Set to 1 only by the cocotb sim build, never for boards.
    parameter int unsigned SIM_FAST_MAINT = 0,
    // Behavioral main-memory model knobs (simulation only).
    parameter int unsigned DDR_MODEL_BYTES = 64 * 1024 * 1024,
    parameter int unsigned DDR_MODEL_LATENCY = 80,
    // Per-transaction model latency jitter; 0 disables it (DDR_MODEL_REORDER
    // can still vary the latency).
    parameter int unsigned DDR_MODEL_LATENCY_JITTER = 0,
    // Out-of-order completion across ids in the model (0 = in order).
    parameter int unsigned DDR_MODEL_REORDER = 0,
    // 1 = the cached tier ends in the simulation-only behavioral DDR model;
    // 0 = it ends at the o_ddr_axi_*/i_ddr_axi_* ports (hardware boards wire
    // them to their DDR controller subsystem).
    parameter int unsigned USE_BEHAVIORAL_DDR = 1,
    // Simulation-only fetch-latency fuzz (see soc_top). Hardware keeps 0.
    parameter int unsigned FETCH_VALID_FUZZ = 0,
    // Low 16 bits seed the fuzz LFSR; use a nonzero value.
    parameter int unsigned FETCH_VALID_FUZZ_SEED = 32'h0000_ACE1,
    // Optional on-silicon boot-hang classifier that can emit over UART.
    parameter int unsigned ENABLE_HANG_TRIAGE = 0,
    // Triage pacing (see soc_top): silicon-scale defaults; sim runs
    // override these to fit the cycle budget.
    parameter int unsigned HANG_TRIAGE_QUIET_CYCLES = 32'd900_000_000,
    parameter int unsigned HANG_TRIAGE_REEMIT_CYCLES = 32'd322_265_625,
    // mperf* CSRs; disabled in production (build.py --perf-counters enables them).
    parameter int unsigned PERF_COUNTERS = 0,
    // Vector unit: VECTOR=1 adds the vector state, VLEN is the vector
    // register width (128, 256 or 512), and VECTOR_ADVERTISE sets misa.V.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    parameter bit VECTOR_ADVERTISE = 1'b0,
    // Misaligned plain loads and stores to cached DDR run on the hart's
    // misaligned-access engine instead of trapping (cpu_ooo MISALIGNED_HW).
    parameter bit MISALIGNED_HW = 1'b0,
    // RISC-V debug transport: 1 = generic JTAG TAP on the
    // i_jtag_* pins (simulation, portable synthesis); 0 = the DTM's BSCAN
    // bundle comes from the board's BSCANE2 primitives (i_dtm_bscan_*).
    parameter int unsigned DEBUG_JTAG_TAP = 1,
    // Build PHY_CTRL MAC_LOOPBACK (nic_mac_10g). Requires one shared MAC
    // clock; use 0 with independent transceiver TX and RX clocks.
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
    input logic i_clk_div4,
    input logic i_rst_n,
`ifndef SYNTHESIS
    // FPGA configuration supplies the power-up values; benches pulse this.
    input logic i_power_on_rst,
`endif

    // Low-BRAM programming interface (div4 clock domain). Whole-word writes
    // update both copies in the code region. Drive all four byte enables or
    // none. Any enable writes the whole instruction word. The data copy
    // updates only the enabled bytes.
    input logic        i_instr_mem_en,
    input logic [ 3:0] i_instr_mem_we,
    input logic [31:0] i_instr_mem_addr,
    input logic [31:0] i_instr_mem_wrdata,

    output logic o_uart_tx,
    input  logic i_uart_rx,

    // External interrupt input: APLIC source 2, level-triggered.
    // Optional: tie to 0 if not used
    input logic        i_external_interrupt = 1'b0,
    // DDR ECC reports from the board's reader (boards/x3/x3_ecc_reader.sv);
    // without one they stay low and the memory error unit reports no reader.
    input logic        i_ecc_present = 1'b0,
    input logic        i_ecc_poll = 1'b0,
    input logic        i_ecc_ce_valid = 1'b0,
    input logic [ 7:0] i_ecc_ce_count = '0,
    input logic        i_ecc_ce_addr_valid = 1'b0,
    input logic [63:0] i_ecc_ce_addr = '0,
    input logic        i_ecc_ue_valid = 1'b0,
    input logic        i_ecc_ue_addr_valid = 1'b0,
    input logic [63:0] i_ecc_ue_addr = '0,

    // RISC-V debug transport pins (see DEBUG_JTAG_TAP). Boards
    // leave the i_jtag_* pins idle and feed the BSCAN bundle instead.
    input  logic i_jtag_tck = 1'b0,
    input  logic i_jtag_tms = 1'b0,
    input  logic i_jtag_tdi = 1'b0,
    input  logic i_jtag_trst_n = 1'b1,
    output logic o_jtag_tdo,
    input  logic i_dtm_bscan_tck = 1'b0,
    input  logic i_dtm_bscan_tdi = 1'b0,
    input  logic i_dtm_bscan_tlr = 1'b0,
    input  logic i_dtm_bscan_capture = 1'b0,
    input  logic i_dtm_bscan_shift = 1'b0,
    input  logic i_dtm_bscan_update = 1'b0,
    input  logic i_dtm_bscan_sel_dtmcs = 1'b0,
    input  logic i_dtm_bscan_sel_dmi = 1'b0,
    output logic o_dtm_bscan_tdo_dtmcs,
    output logic o_dtm_bscan_tdo_dmi,

    // DDR AXI master for the cache hierarchy: single-beat bursts of one L2
    // line each, 512 bits wide with 64-byte lines, with region-relative
    // addresses. Quiescent when USE_BEHAVIORAL_DDR=1 or the cached tier is
    // disabled; hardware boards wire it to the DDR controller.
    // i_ddr_axi_rst_n (active low, asynchronous) is the reset of the
    // interconnect behind these ports. It immediately masks all three
    // VALIDs and both READYs. The interconnect must discard outstanding
    // transfers and replies before reopening. Unused with behavioral DDR.
    input  logic                                 i_ddr_axi_rst_n = 1'b1,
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

    // MAC clocks have asynchronous clock-present levels. RAW_LOOPBACK requires
    // the same clock on both ports. PCS block lock is synchronized to i_clk
    // for the board's transceiver supervisor.
    input  logic        i_nic_tx_clk = 1'b0,
    input  logic        i_nic_rx_clk = 1'b0,
    input  logic        i_nic_tx_clk_ok = 1'b1,
    input  logic        i_nic_rx_clk_ok = 1'b1,
    output logic [63:0] o_nic_tx_raw_data,
    output logic        o_nic_tx_raw_valid,
    input  logic [63:0] i_nic_rx_raw_data = '0,
    input  logic        i_nic_rx_raw_valid = 1'b0,
    input  logic        i_nic_rx_signal_ok = 1'b0,
    input  logic [ 4:0] i_nic_phy_status = 5'b01111,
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

  /*
    Synchronize the active-low reset into an active-high i_clk reset.
    Hold i_rst_n low for at least 20 i_clk cycles (five i_clk_div4 cycles):
    each dc_fifo needs reset applied on its divided-clock side while its
    main-clock side remains held.
  */
  localparam int unsigned NumResetSyncStages = 3;
  (* ASYNC_REG = "TRUE" *)
  logic [NumResetSyncStages-1:0] reset_synchronizer_shift_register;
  (* MAX_FANOUT = 1000 *) logic reset_synchronized;
  // Both synchronizers shift as whole vectors. Verilator 5.054 can apply
  // a nonblocking assignment in a for loop in place, so that each stage
  // reads the stage just written and the chain collapses to one flop.
  // The stages carry the active-high reset.
  always_ff @(posedge i_clk)
    reset_synchronizer_shift_register <= {
      reset_synchronizer_shift_register[NumResetSyncStages-2:0], ~i_rst_n
    };
  always_ff @(posedge i_clk)
    reset_synchronized <= reset_synchronizer_shift_register[NumResetSyncStages-1];

  // Only the terminal AXI controls see asynchronous isolation. Keep
  // payload, incoming handshakes and local ownership on the platform side.
  logic [4:0] ddr_controls;
  logic ddr_transport_reset;
  /* verilator lint_off UNUSEDSIGNAL */
  logic ddr_axi_reset;  // raw mask, also observed by reset regressions
  /* verilator lint_on UNUSEDSIGNAL */
`ifdef FROST_XILINX_PRIMS
  (* KEEP_HIERARCHY = "yes" *)
`endif
  ddr_axi_isolation #(
      .BEHAVIORAL(USE_BEHAVIORAL_DDR != 0),
      .SPLIT(ASYNC_CPU_CLOCK)
  ) ddr_boundary (
      .i_clk,
      .i_reset_n(i_ddr_axi_rst_n),
      .i_controls(ddr_controls),
      .o_mask(ddr_axi_reset),
      .o_transport_reset(ddr_transport_reset),
      .o_controls({
        o_ddr_axi_awvalid, o_ddr_axi_wvalid, o_ddr_axi_arvalid, o_ddr_axi_bready, o_ddr_axi_rready
      })
  );

  // Reset synchronization for divided clock domain (JTAG/UART clock)
  (* ASYNC_REG = "TRUE" *)
  logic [NumResetSyncStages-1:0] reset_div4_synchronizer_shift_register;
  logic reset_div4_synchronized;
  always_ff @(posedge i_clk_div4)
    reset_div4_synchronizer_shift_register <= {
      reset_div4_synchronizer_shift_register[NumResetSyncStages-2:0], ~i_rst_n
    };
  assign reset_div4_synchronized = reset_div4_synchronizer_shift_register[NumResetSyncStages-1];
  logic async_soc_reset, async_div4_reset;
  if (ASYNC_CPU_CLOCK) begin : gen_external_reset_pair
    cdc_reset_pair external_reset (
        .i_arst(!i_rst_n),
        .i_a_clk(i_clk),
        .i_b_clk(i_clk_div4),
        .o_a_rst(async_soc_reset),
        .o_b_rst(async_div4_reset),
        .o_a_rst_next(),
        .o_b_rst_next()
    );
  end else begin : gen_external_reset_unused
    assign async_soc_reset  = 1'b0;
    assign async_div4_reset = 1'b0;
  end

  // UART TX: soc_top's registered UART write feeds the transmit FIFO
  // directly, and the transmit status it reads comes back from that FIFO and
  // the transmitter (see the FIFO below).
  logic        uart_write_enable_from_cpu;
  logic [ 7:0] uart_write_data_from_cpu;
  logic        uart_tx_clear;
  logic [ 7:0] uart_fifo_data;
  logic        uart_fifo_valid;
  logic        uart_fifo_ready;
  logic        uart_fifo_input_ready;
  logic        uart_fifo_almost_full;
  logic        uart_fifo_empty;
  logic        uart_tx_empty;

  // UART RX interface signals - received data from UART to CPU
  logic        uart_rx_data_valid_to_cpu;
  logic [ 7:0] uart_rx_data_to_cpu;
  logic        uart_rx_break_to_cpu;
  logic        uart_rx_data_ready_from_cpu;
  logic        uart_rx_clear;

  // Memory-mapped I/O FIFO interface signals for CPU peripheral communication
  logic        mmio_fifo0_write_enable;
  logic [31:0] mmio_fifo0_write_data;
  logic [31:0] mmio_fifo0_read_data;
  logic        mmio_fifo0_is_empty;
  logic        mmio_fifo0_is_full;
  logic        mmio_fifo0_read_enable;

  logic        mmio_fifo1_write_enable;
  logic [31:0] mmio_fifo1_write_data;
  logic [31:0] mmio_fifo1_read_data;
  logic        mmio_fifo1_is_empty;
  logic        mmio_fifo1_is_full;
  logic        mmio_fifo1_read_enable;

  // The programming port stays in the div4 domain through this connection.
`ifdef FROST_RVFI_DII
  `define FROST_RVFI_PLATFORM
`elsif FROST_RVFI_MEMORY
  `define FROST_RVFI_PLATFORM
`endif
`ifdef FROST_RVFI_PLATFORM
  initial begin
    if (ASYNC_CPU_CLOCK) $fatal(1, "RVFI fixture requires ASYNC_CPU_CLOCK=0");
  end
  `define FROST_PLATFORM_MODULE frost_rvfi_platform
`ifdef FROST_RVY
  // TestRIG has no board handover.
  assign o_cpu_axi_idle = 1'b0;
`endif
`else
  `define FROST_PLATFORM_MODULE platform_top
`endif
  `FROST_PLATFORM_MODULE #(
`ifndef FROST_RVFI_PLATFORM
      .ASYNC_CPU_CLOCK(ASYNC_CPU_CLOCK),
`endif
      .MEM_SIZE_BYTES(MEM_SIZE_BYTES),
      .SIM_TIMER_SPEEDUP(SIM_TIMER_SPEEDUP),
      .CACHED_BASE(CACHED_BASE),
      .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES),
`ifndef FROST_RVFI_PLATFORM
      // The RVFI fixture has its own uncached adapter and BRAM presenter.
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .NORMAL_FETCH_LINES(NORMAL_FETCH_LINES),
`endif
      .ENABLE_CACHED_TIER(ENABLE_CACHED_TIER),
      .L1_CACHE_BYTES(L1_CACHE_BYTES),
      .L1I_CACHE_BYTES(L1I_CACHE_BYTES),
      .L2_CACHE_BYTES(L2_CACHE_BYTES),
      .L1D_WAYS(L1D_WAYS),
      .L1I_WAYS(L1I_WAYS),
      .L2_WAYS(L2_WAYS),
      .L1D_NUM_MSHR(L1D_NUM_MSHR),
      .L2_NUM_MSHR(L2_NUM_MSHR),
      .L2_PREFETCH(L2_PREFETCH),
      .L2_PREFETCH_DISTANCE(L2_PREFETCH_DISTANCE),
      .L2_PREFETCH_INFLIGHT(L2_PREFETCH_INFLIGHT),
      .L2_VECTOR_PREFETCH_INFLIGHT(L2_VECTOR_PREFETCH_INFLIGHT),
      .L2_VECTOR_CROSS_PAGE(L2_VECTOR_CROSS_PAGE),
      .MEMORY_LINK_STAGES(MEMORY_LINK_STAGES),
      .L2_NUM_WB(L2_NUM_WB),
      .L2_LINE_BYTES(L2_LINE_BYTES),
      .HOME_FAST_TAG_LAUNCH(HOME_FAST_TAG_LAUNCH),
      .SIM_FAST_MAINT(SIM_FAST_MAINT),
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
`ifdef SYNTHESIS
      .POWER_ON_RESET_ENABLE(0),
`else
      .POWER_ON_RESET_ENABLE(1),
`endif
      .PERF_COUNTERS(PERF_COUNTERS),
      .VECTOR(VECTOR),
      .VLEN(VLEN),
      .VECTOR_FP_LANES(VECTOR_FP_LANES),
      .VECTOR_ADVERTISE(VECTOR_ADVERTISE),
      .MISALIGNED_HW(MISALIGNED_HW),
      .L0_CACHE_DEPTH(L0_CACHE_DEPTH),
      .EARLY_LOAD_WAKEUP(EARLY_LOAD_WAKEUP),
      .PREPARE_LOAD_WHILE_BUSY(PREPARE_LOAD_WHILE_BUSY),
      .LQ_PROBE_LAUNCH(LQ_PROBE_LAUNCH),
      .INT_RS_DEPTH(INT_RS_DEPTH),
      .DECODED_QUEUE_DEPTH(DECODED_QUEUE_DEPTH),
      .CLK_FREQ_HZ(CLK_FREQ_HZ),
      .RAW_LOOPBACK(RAW_LOOPBACK),
      .ENABLE_1G_ETH(ENABLE_1G_ETH),
      .EXT_DMA_PORTS(EXT_DMA_PORTS),
      .EXT_DMA_ID_BITS(EXT_DMA_ID_BITS),
      .EXTERNAL_MAC(EXTERNAL_MAC),
      .EXT_AXIL_WINDOW(EXT_AXIL_WINDOW)
  ) cpu_and_memory_subsystem (
`ifdef SYNTHESIS
      .i_power_on_rst(1'b0),
`else
      .i_power_on_rst(i_power_on_rst),
`endif
      .i_clk,
`ifndef FROST_RVFI_PLATFORM
      .i_cpu_clk,
`endif
      .i_clk_div4,
      .i_rst((ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)),
      .i_ddr_axi_rst(ddr_transport_reset),
      .o_ddr_axi_awvalid(ddr_controls[4]),
      .i_ddr_axi_awready,
      .o_ddr_axi_awid,
      .o_ddr_axi_awaddr,
      .o_ddr_axi_awlen,
      .o_ddr_axi_awsize,
      .o_ddr_axi_awburst,
      .o_ddr_axi_wvalid(ddr_controls[3]),
      .i_ddr_axi_wready,
      .o_ddr_axi_wdata,
      .o_ddr_axi_wstrb,
      .o_ddr_axi_wlast,
      .i_ddr_axi_bvalid,
      .o_ddr_axi_bready(ddr_controls[1]),
      .i_ddr_axi_bid,
      .i_ddr_axi_bresp,
      .o_ddr_axi_arvalid(ddr_controls[2]),
      .i_ddr_axi_arready,
      .o_ddr_axi_arid,
      .o_ddr_axi_araddr,
      .o_ddr_axi_arlen,
      .o_ddr_axi_arsize,
      .o_ddr_axi_arburst,
      .i_ddr_axi_rvalid,
      .o_ddr_axi_rready(ddr_controls[0]),
      .i_ddr_axi_rid,
      .i_ddr_axi_rdata,
      .i_ddr_axi_rresp,
      .i_ddr_axi_rlast,
      .i_instr_mem_en(i_instr_mem_en),
      .i_instr_mem_we(i_instr_mem_we),
      .i_instr_mem_addr(i_instr_mem_addr),
      .i_instr_mem_wrdata(i_instr_mem_wrdata),
      .o_uart_wr_en(uart_write_enable_from_cpu),
      .o_uart_wr_data(uart_write_data_from_cpu),
      .o_uart_tx_clear(uart_tx_clear),
      .i_uart_tx_ready(!uart_fifo_almost_full),
      .i_uart_tx_empty(uart_tx_empty),
      // UART RX interface
      .i_uart_rx_data(uart_rx_data_to_cpu),
      .i_uart_rx_break(uart_rx_break_to_cpu),
      .i_uart_rx_valid(uart_rx_data_valid_to_cpu),
      .o_uart_rx_ready(uart_rx_data_ready_from_cpu),
      .o_uart_rx_clear(uart_rx_clear),
      // MMIO FIFO 0 interface
      .o_fifo0_wr_en(mmio_fifo0_write_enable),
      .o_fifo0_wr_data(mmio_fifo0_write_data),
      .i_fifo0_rd_data(mmio_fifo0_read_data),
      .i_fifo0_empty(mmio_fifo0_is_empty),
      .o_fifo0_rd_en(mmio_fifo0_read_enable),
      // MMIO FIFO 1 interface
      .o_fifo1_wr_en(mmio_fifo1_write_enable),
      .o_fifo1_wr_data(mmio_fifo1_write_data),
      .i_fifo1_rd_data(mmio_fifo1_read_data),
      .i_fifo1_empty(mmio_fifo1_is_empty),
      .o_fifo1_rd_en(mmio_fifo1_read_enable),
      // External interrupt (APLIC source 2)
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
      // Debug transport
      .i_jtag_tck,
      .i_jtag_tms,
      .i_jtag_tdi,
      .i_jtag_trst_n,
      .o_jtag_tdo,
      .i_dtm_bscan_tck,
      .i_dtm_bscan_tdi,
      .i_dtm_bscan_tlr,
      .i_dtm_bscan_capture,
      .i_dtm_bscan_shift,
      .i_dtm_bscan_update,
      .i_dtm_bscan_sel_dtmcs,
      .i_dtm_bscan_sel_dmi,
      .o_dtm_bscan_tdo_dtmcs,
      .o_dtm_bscan_tdo_dmi,
      // NIC
      .i_nic_tx_clk,
      .i_nic_rx_clk,
      .i_nic_tx_clk_ok,
      .i_nic_rx_clk_ok,
      .o_nic_tx_raw_data,
      .o_nic_tx_raw_valid,
      .i_nic_rx_raw_data,
      .i_nic_rx_raw_valid,
      .i_nic_rx_signal_ok,
      .i_nic_phy_status,
      .o_nic_phy_ctrl,
      .o_nic_rx_block_lock,
      // Secondary 1G SGMII NIC
      .i_nic_1g_tx_clk,
      .i_nic_1g_rx_clk,
      .i_nic_1g_tx_clk_ok,
      .i_nic_1g_rx_clk_ok,
      .o_nic_1g_tx_raw_data,
      .o_nic_1g_tx_raw_valid,
      .i_nic_1g_rx_raw_data,
      .i_nic_1g_rx_raw_valid,
      .i_nic_1g_rx_signal_ok,
      .i_nic_1g_phy_status,
      .i_nic_1g_phy_diag,
      .o_nic_1g_phy_diag_ack,
      .o_nic_1g_phy_ctrl,
      .o_nic_1g_rx_block_lock,
      // VCU118 SPI flash & boot status
      .o_spi_cs_n,
      .o_spi_sck,
      .o_spi_mosi,
      .i_spi_miso,
      .i_ddr_status,
      // Core-domain reset and optional external plug-in ports
      .o_soc_rst,
`ifdef FROST_RVY
`ifndef FROST_RVFI_PLATFORM
      .o_cpu_axi_idle,
`endif
`endif
      .i_ext_dma_awvalid,
      .o_ext_dma_awready,
      .i_ext_dma_awid,
      .i_ext_dma_awaddr,
      .i_ext_dma_awlen,
      .i_ext_dma_awsize,
      .i_ext_dma_awburst,
      .i_ext_dma_awlock,
      .i_ext_dma_awcache,
      .i_ext_dma_awprot,
      .i_ext_dma_awqos,
      .i_ext_dma_wvalid,
      .o_ext_dma_wready,
      .i_ext_dma_wdata,
      .i_ext_dma_wstrb,
      .i_ext_dma_wlast,
      .o_ext_dma_bvalid,
      .i_ext_dma_bready,
      .o_ext_dma_bid,
      .o_ext_dma_bresp,
      .i_ext_dma_arvalid,
      .o_ext_dma_arready,
      .i_ext_dma_arid,
      .i_ext_dma_araddr,
      .i_ext_dma_arlen,
      .i_ext_dma_arsize,
      .i_ext_dma_arburst,
      .i_ext_dma_arlock,
      .i_ext_dma_arcache,
      .i_ext_dma_arprot,
      .i_ext_dma_arqos,
      .o_ext_dma_rvalid,
      .i_ext_dma_rready,
      .o_ext_dma_rid,
      .o_ext_dma_rdata,
      .o_ext_dma_rresp,
      .o_ext_dma_rlast,
      .o_ext_mac_tx_tvalid,
      .i_ext_mac_tx_tready,
      .o_ext_mac_tx_tdata,
      .o_ext_mac_tx_tkeep,
      .o_ext_mac_tx_tlast,
      .o_ext_mac_tx_tuser,
      .o_ext_mac_tx_csum,
      .i_ext_mac_rx_tvalid,
      .o_ext_mac_rx_tready,
      .i_ext_mac_rx_tdata,
      .i_ext_mac_rx_tkeep,
      .i_ext_mac_rx_tlast,
      .o_ext_mac_rst,
      .o_ext_mac_soft_rst,
      .o_ext_mac_restart,
      .i_ext_mac_ready,
      .i_ext_mac_link,
      .i_ext_mac_raw_loopback_en,
      .o_ext_mac_loopback,
      .o_ext_mac_station_addr,
      .o_ext_mac_pause_ctrl,
      .o_ext_mac_pause_high_water,
      .o_ext_mac_pause_low_water,
      .o_ext_mac_pause_interval,
      .o_ext_mac_rx_fifo_limit,
      .o_ext_mac_rx_fifo_limit_wr,
      .i_ext_mac_rx_fifo_limit_busy,
      .o_ext_mac_rx_desc_starved,
      .i_ext_mac_totals,
      .o_ext_axil_awvalid,
      .i_ext_axil_awready,
      .o_ext_axil_awaddr,
      .o_ext_axil_awprot,
      .o_ext_axil_wvalid,
      .i_ext_axil_wready,
      .o_ext_axil_wdata,
      .o_ext_axil_wstrb,
      .i_ext_axil_bvalid,
      .o_ext_axil_bready,
      .i_ext_axil_bresp,
      .o_ext_axil_arvalid,
      .i_ext_axil_arready,
      .o_ext_axil_araddr,
      .o_ext_axil_arprot,
      .i_ext_axil_rvalid,
      .o_ext_axil_rready,
      .i_ext_axil_rdata,
      .i_ext_axil_rresp
  );

  // Memory-mapped I/O FIFO 0 - used for general-purpose data buffering
  sync_dist_ram_fifo #(
      .DATA_WIDTH(32),
      .ADDR_WIDTH(9)    // 512 entries deep
  ) memory_mapped_io_fifo_0 (
      .i_clk,
      .i_rst((ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)),
      // Software must avoid overflow; the full flag is not exposed.
      .i_write_enable(mmio_fifo0_write_enable),
      .i_read_enable(mmio_fifo0_read_enable),
      .i_write_data(mmio_fifo0_write_data),
      .o_read_data(mmio_fifo0_read_data),
      .o_empty(mmio_fifo0_is_empty),
      .o_full(mmio_fifo0_is_full)
  );

  // Memory-mapped I/O FIFO 1 - used for general-purpose data buffering
  sync_dist_ram_fifo #(
      .DATA_WIDTH(32),
      .ADDR_WIDTH(9)    // 512 entries deep
  ) memory_mapped_io_fifo_1 (
      .i_clk,
      .i_rst((ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)),
      // Software must avoid overflow; the full flag is not exposed.
      .i_write_enable(mmio_fifo1_write_enable),
      .i_read_enable(mmio_fifo1_read_enable),
      .i_write_data(mmio_fifo1_write_data),
      .o_read_data(mmio_fifo1_read_data),
      .o_empty(mmio_fifo1_is_empty),
      .o_full(mmio_fifo1_is_full)
  );

  // Cover the first divided-clock edge at or after each FCR clear. The live
  // pulse covers a coincident edge and three flops cover the other phases.
  // These are timed paths between the same related clocks as the pointers.
  logic [2:0] uart_tx_clear_history, uart_rx_clear_history;
  logic uart_tx_clear_div4, uart_rx_clear_div4;
  always_ff @(posedge i_clk) begin
    if (ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized) begin
      uart_tx_clear_history <= '0;
      uart_rx_clear_history <= '0;
    end else begin
      uart_tx_clear_history <= {uart_tx_clear_history[1:0], uart_tx_clear};
      uart_rx_clear_history <= {uart_rx_clear_history[1:0], uart_rx_clear};
    end
  end
  assign uart_tx_clear_div4 = uart_tx_clear || (|uart_tx_clear_history);
  assign uart_rx_clear_div4 = uart_rx_clear || (|uart_rx_clear_history);

  /*
    Dual-clock FIFO carrying UART data from the SoC domain to the clk_div4 UART
    domain. It buffers console output so the CPU runs ahead while the
    transmitter drains the FIFO at the baud rate. A write is refused only when
    the FIFO has no room. Software paces itself with the TX status
    (UART_TX_STATUS, the ns16550 LSR THRE bit and THRE interrupt), which is
    the FIFO's almost-full level: it drops while fewer than 64 more bytes
    fit, so a 16550 driver's 16-byte burst per THRE, plus the writes still on
    their way, always fits.
  */
  dc_fifo #(
      .DATA_WIDTH(8),  // 8 bits per UART character
      .DEPTH(16384),
      .ALMOST_FULL_MARGIN(64),
      .CLEAR_FROM_WRITE(1'b1)
  ) uart_transmit_clock_domain_crossing_fifo (
      .o_clk(i_clk_div4),  // Output: UART clock domain (slow)
      .i_clk(i_clk),  // Input: SoC clock domain
      .o_rst((ASYNC_CPU_CLOCK ? async_div4_reset : reset_div4_synchronized)),
      .i_rst((ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)),
      .i_write_clear(uart_tx_clear),
      .i_read_clear(uart_tx_clear_div4),
      .i_data(uart_write_data_from_cpu),
      .i_valid(uart_write_enable_from_cpu),
      .o_ready(uart_fifo_input_ready),
      .o_almost_full(uart_fifo_almost_full),
      .o_empty(uart_fifo_empty),
      .o_data(uart_fifo_data),
      .o_valid(uart_fifo_valid),
      .i_ready(uart_fifo_ready)
  );

`ifndef SYNTHESIS
  // Report lost TX bytes. +uart_tx_drop_check=0 disables this for unpaced
  // output that a bench captures before the FIFO.
  int unsigned uart_tx_drop_check;
  bit uart_reset_seen_q = 1'b0;
  initial if (!$value$plusargs("uart_tx_drop_check=%d", uart_tx_drop_check)) uart_tx_drop_check = 1;
  always_ff @(posedge i_clk)
    if (ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)
      uart_reset_seen_q <= 1'b1;
  always_ff @(posedge i_clk) begin
    if (uart_reset_seen_q && uart_tx_drop_check != 0 &&
        !(ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized) &&
        uart_write_enable_from_cpu && !uart_fifo_input_ready) begin
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0)
      else $error("frost: UART TX byte dropped: the transmit FIFO was full");
`else
      $error("frost: UART TX byte dropped: the transmit FIFO was full");
`endif
    end
  end
`endif

  // A clear cancels a queued byte's handoff without interrupting the shifter.
  uart_tx #(
      .CLK_FREQ_HZ(CLK_FREQ_HZ / 4),  // UART runs on divided clock
      .BAUD_RATE(115200)  // Standard baud rate for console communication
  ) uart_transmitter (
      .i_clk  (i_clk_div4),
      .i_rst  ((ASYNC_CPU_CLOCK ? async_div4_reset : reset_div4_synchronized)),
      .i_data (uart_fifo_data),
      .i_valid(uart_fifo_valid && !uart_tx_clear_div4),
      .o_ready(uart_fifo_ready),
      .o_uart (o_uart_tx)
  );

  /*
    Transmitter empty (the ns16550 LSR TEMT bit): no byte is in the FIFO, is
    entering it this cycle, waits in its output register, or is being shifted
    out. A THR write is already in soc_top's o_uart_wr_en, or past it,
    when a later LSR read is performed, because a device load waits for every
    committed store to drain plus an arming cycle (data_mem_request_router).
    (While hang_triage owns the console, soc_top drops CPU writes, so
    TEMT never sees them.) The transmitter's idle level crosses into i_clk
    through two stages, like the FIFO's read pointer, so both views come from
    the same clk_div4 edge.
  */
  logic       uart_tx_idle_div4;
  logic [1:0] uart_tx_idle_sync;
  assign uart_tx_idle_div4 = uart_fifo_ready && !uart_fifo_valid;
  always_ff @(posedge i_clk) uart_tx_idle_sync <= {uart_tx_idle_sync[0], uart_tx_idle_div4};
  assign uart_tx_empty = uart_fifo_empty && !uart_write_enable_from_cpu && uart_tx_idle_sync[1];

  /*
    UART RX subsystem. uart_rx runs in the clk_div4 domain like TX, so both
    derive the same baud rate. The dual-clock FIFO carries the break tag
    with its byte so LSR always describes the head of the receive queue.
  */

  logic [7:0] uart_rx_data_from_receiver;
  logic       uart_rx_break_from_receiver;
  logic       uart_rx_valid_from_receiver;
  logic       uart_rx_ready_to_receiver;

  // UART receiver - converts serial UART protocol to valid/ready handshake
  uart_rx #(
      .CLK_FREQ_HZ(CLK_FREQ_HZ / 4),  // UART runs on divided clock
      .BAUD_RATE(115200)  // Standard baud rate for console communication
  ) uart_receiver (
      .i_clk  (i_clk_div4),
      .i_rst  ((ASYNC_CPU_CLOCK ? async_div4_reset : reset_div4_synchronized)),
      .i_clear(uart_rx_clear_div4),
      .i_uart (i_uart_rx),
      .o_data (uart_rx_data_from_receiver),
      .o_break(uart_rx_break_from_receiver),
      .o_valid(uart_rx_valid_from_receiver),
      .i_ready(uart_rx_ready_to_receiver)
  );

  /*
    Buffer received bytes across the UART-to-SoC clock boundary.
  */
  dc_fifo #(
      .DATA_WIDTH(9)  // Break tag and eight data bits
  ) uart_receive_clock_domain_crossing_fifo (
      .i_clk(i_clk_div4),  // Input: UART clock domain (slow)
      .o_clk(i_clk),  // Output: SoC clock domain
      .i_rst((ASYNC_CPU_CLOCK ? async_div4_reset : reset_div4_synchronized)),
      .o_rst((ASYNC_CPU_CLOCK ? async_soc_reset : reset_synchronized)),
      .i_write_clear(1'b0),
      .i_read_clear(uart_rx_clear),
      .i_data({uart_rx_break_from_receiver, uart_rx_data_from_receiver}),
      // Discard the old receiver offer on the same edge that clears it.
      .i_valid(uart_rx_valid_from_receiver && !uart_rx_clear_div4),
      .o_ready(uart_rx_ready_to_receiver),
      .o_almost_full(),
      .o_empty(),
      .o_data({uart_rx_break_to_cpu, uart_rx_data_to_cpu}),
      .o_valid(uart_rx_data_valid_to_cpu),
      .i_ready(uart_rx_data_ready_from_cpu)
  );

  `undef FROST_PLATFORM_MODULE
  `undef FROST_RVFI_PLATFORM
endmodule : frost
