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

// Reusable CPU tile. See cpu_top/README.md for reset, AXI, PMA, and coherence.
// Board memory, debug transport, the APLIC, and DMA agents belong to the SoC.
// The hart owns its machine and supervisor IMSIC files. The tile composes one
// frost_hart with frost_cluster_memory, which holds the shared L2 and the AXI
// master; it latches the fatal indication and assembles the cache performance
// events for the hart's counters.
module cpu_top #(
    // Build local reset leaves for the tile and its children. With 0, loads use the hart and memory reset copies.
    parameter bit RESET_LEAVES = 1'b1,
    // i_rst_next carries i_rst one clock edge ahead (soc_top's o_cpu_rst_next): the reset copies and leaves load
    // it and follow i_rst on every edge, so the hart and the cluster memory enter and leave reset with the SoC side
    // of their transactions (the DMA bridge). 0: the copies load i_rst and follow it one or two edges later.
    parameter bit RESET_NEXT = 1'b0,
    // With RESET_NEXT && RESET_ASYNC, i_rst_next and i_rst assert together without a CPU clock edge
    // (independent CPU clock, cdc_reset_pair). The copies or leaves assert asynchronously too.
    parameter bit RESET_ASYNC = 1'b0,
    // Optional private Normal-memory read caches and buffered write-through
    // stores. Device accesses retain precise, narrow AXI completion.
    parameter bit CACHE_NORMAL_MEMORY = 1'b0,
    parameter int unsigned NORMAL_FETCH_LINES = 256,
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
    parameter int unsigned L1D_WAYS = 4,
    parameter int unsigned L1I_WAYS = 4,
    parameter int unsigned L2_WAYS = 4,
    parameter int unsigned L1D_NUM_MSHR = 8,
    parameter int unsigned L2_NUM_MSHR = 8,
    parameter int unsigned L2_NUM_WB = 4,
    parameter int unsigned L2_PREFETCH = 1,
    parameter int unsigned L2_PREFETCH_DISTANCE = 8,
    parameter int unsigned L2_PREFETCH_INFLIGHT = 3,
    // Vector streams can cover six fills using the same data identities.
    parameter int unsigned L2_VECTOR_PREFETCH_INFLIGHT = 6,
    parameter bit L2_VECTOR_CROSS_PAGE = 1'b1,
    parameter int unsigned L2_LINE_BYTES = 64,
    // Direct tag launch in the coherent home (coherence_home FAST_TAG_LAUNCH).
    parameter bit HOME_FAST_TAG_LAUNCH = 1'b1,
    parameter int unsigned SIM_FAST_MAINT = 0,
    parameter int unsigned PERF_COUNTERS = 0,
    // Vector unit: VECTOR=1 adds the vector state, VLEN is the vector
    // register width (128, 256 or 512), and VECTOR_ADVERTISE sets misa.V.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    parameter bit VECTOR_ADVERTISE = 1'b0,
    // Misaligned plain loads and stores to cached DDR run on the hart's
    // misaligned-access engine instead of trapping (cpu_ooo MISALIGNED_HW).
    parameter bit MISALIGNED_HW = 1'b0,
    parameter bit ENABLE_COHERENCE = 1'b0,
    parameter int unsigned AXI_ID_BITS = 6,
    // RVY needs a user bit for each 16 bytes of a beat (see EXTERNAL_TAGS).
    parameter int unsigned AXI_USER_BITS = riscv_pkg::RVY ? L2_LINE_BYTES / 16 : 1,
    parameter logic [2:0] AXI_MEMORY_PROT = 3'b011,
    // Register stages on every channel between the hart and the cluster
    // memory (see cpu_top/README.md). 0 connects them directly.
    parameter int unsigned MEMORY_LINK_STAGES = 0,
    // A second port can update Normal RAM while the hart is running.
    parameter bit NORMAL_MEMORY_WRITER = 1'b0,
    // RVY: where the capability tags of main memory are kept. 0 (internal,
    // the default): a tag controller at the home's memory port keeps
    // them in a table at the top of main memory, and the AXI port carries
    // data only. 1 (external): no tag controller; a line's tags leave on the
    // AXI port as the low L2_LINE_BYTES/16 bits of WUSER, with the write's
    // data, and return on RUSER with an OKAY read's data, for the SoC's
    // memory side to store (bit g for the granule at byte 16g of the beat).
    // AXI_USER_BITS must then hold them. Nothing in this design clears those
    // stored tags at a reset, so the memory side must clear them before the
    // CPU leaves reset: a tag it keeps is a valid capability to the software
    // that runs next. Without RVY it has no effect.
    parameter bit EXTERNAL_TAGS = 1'b0,
    // RVY: the SoC behind the AXI port keeps capability tags that a CPU reset
    // must clear (FROST's low block RAM). 1 builds the handshake that orders
    // the clear between the bus transactions of the reset epochs: after each
    // reset, when every response owed from before it has returned,
    // o_tag_clear_req rises, and no request leaves the port until
    // i_tag_clear_done answers (four-phase; cpu_axi_master TAG_CLEAR). 0, for
    // a memory side with nothing to clear, builds none of it.
    parameter bit TAG_CLEAR_HANDSHAKE = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    // i_rst one edge ahead; read only with RESET_NEXT.
    input logic i_rst_next = 1'b0,
    input logic i_axi_rst,
    input logic [riscv_pkg::XLEN-1:0] i_boot_addr,
    input riscv_pkg::interrupt_t i_interrupts,
    input logic i_seip,
    // One MSI per cycle; level 0 is machine, level 1 supervisor.
    input logic i_msi_valid = 1'b0,
    input logic i_msi_level = 1'b0,
    input logic [10:0] i_msi_id = '0,
    input logic [63:0] i_mtime,
    input logic i_disable_branch_prediction = 1'b0,
    // Fetch visibility of instruction-copy writes outside coherent memory.
    input logic i_imem_sync_done = 1'b1,
    input logic i_dbg_haltreq = 1'b0,
    input logic i_dbg_go = 1'b0,
    input logic [31:0] i_dbg_go_addr = '0,
    input logic [riscv_pkg::DbgDataW-1:0] i_dbg_data = '0,
    output logic o_dbg_data_we,
    output logic [riscv_pkg::DbgDataW-1:0] o_dbg_data_wdata,
    output logic o_debug_mode,
    output logic o_dbg_parked,
    output logic o_dbg_cmd_err,
    output logic o_dbg_go_taken,
    output logic o_rst_done,
    output logic o_commit_valid,
    output logic [5:0] o_debug_irq_status,
    output logic [riscv_pkg::XLEN-1:0] o_debug_commit_pc,
    output logic [riscv_pkg::XLEN-1:0] o_debug_commit_2_pc,
    output logic [1:0] o_debug_commit_valid,
    output logic o_fatal_error,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_fatal_addr,
    output logic o_axi_idle,
    // Optional FROST line-coherence port. All inputs may be zero when disabled.
    input logic i_coherent_req_valid = 1'b0,
    output logic o_coherent_req_ready,
    input logic i_coherent_req_write = 1'b0,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_coherent_req_addr = '0,
    input logic [255:0] i_coherent_req_wdata = '0,
    input logic [31:0] i_coherent_req_wstrb = '0,
    input logic [3:0] i_coherent_req_id = '0,
    input logic i_coherent_req_non_alloc = 1'b0,
    output logic o_coherent_resp_valid,
    output logic [3:0] o_coherent_resp_id,
    output logic [255:0] o_coherent_resp_rdata,
    output logic o_coherent_resp_error,
    output logic o_axi_awvalid,
    input logic i_axi_awready,
    output logic [AXI_ID_BITS-1:0] o_axi_awid,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_axi_awaddr,
    output logic [7:0] o_axi_awlen,
    output logic [2:0] o_axi_awsize,
    output logic [1:0] o_axi_awburst,
    output logic o_axi_awlock,
    output logic [3:0] o_axi_awcache,
    output logic [2:0] o_axi_awprot,
    output logic [3:0] o_axi_awqos,
    output logic [3:0] o_axi_awregion,
    output logic [AXI_USER_BITS-1:0] o_axi_awuser,
    output logic o_axi_wvalid,
    input logic i_axi_wready,
    output logic [L2_LINE_BYTES*8-1:0] o_axi_wdata,
    output logic [L2_LINE_BYTES-1:0] o_axi_wstrb,
    output logic o_axi_wlast,
    output logic [AXI_USER_BITS-1:0] o_axi_wuser,
    input logic i_axi_bvalid,
    output logic o_axi_bready,
    input logic [AXI_ID_BITS-1:0] i_axi_bid,
    input logic [1:0] i_axi_bresp,
    input logic [AXI_USER_BITS-1:0] i_axi_buser,
    output logic o_axi_arvalid,
    input logic i_axi_arready,
    output logic [AXI_ID_BITS-1:0] o_axi_arid,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_axi_araddr,
    output logic [7:0] o_axi_arlen,
    output logic [2:0] o_axi_arsize,
    output logic [1:0] o_axi_arburst,
    output logic o_axi_arlock,
    output logic [3:0] o_axi_arcache,
    output logic [2:0] o_axi_arprot,
    output logic [3:0] o_axi_arqos,
    output logic [3:0] o_axi_arregion,
    output logic [AXI_USER_BITS-1:0] o_axi_aruser,
    input logic i_axi_rvalid,
    output logic o_axi_rready,
    input logic [AXI_ID_BITS-1:0] i_axi_rid,
    input logic [L2_LINE_BYTES*8-1:0] i_axi_rdata,
    input logic [1:0] i_axi_rresp,
    input logic i_axi_rlast,
    input logic [AXI_USER_BITS-1:0] i_axi_ruser,
    // RVY (TAG_CLEAR_HANDSHAKE), in the clock domain of the AXI port.
    output logic o_tag_clear_req,
    input logic i_tag_clear_done = 1'b0
);
  // With RESET_NEXT, local reset registers load i_rst_next and track i_rst so the CPU and the SoC DMA bridge
  // discard outstanding transactions together. The children load their own leaves directly in this mode when
  // RESET_LEAVES is enabled. Standalone, the copies load i_rst and add one cycle at assertion and release.
  // The optional leaf stage adds a second cycle for both children and this module's own registers.
  // i_axi_rst stays unregistered so the AXI transport can block handshakes immediately.
  wire _unused_rst = i_rst;  // RESET_NEXT uses the look-ahead input for all local resets.
  logic rst_hart, rst_mem;
  if (RESET_NEXT && RESET_LEAVES) begin : g_rst_children_next
    assign rst_hart = i_rst_next;
    assign rst_mem  = i_rst_next;
  end else begin : g_rst_children_copy
    // Separate initialized copies let Vivado replicate reset beside the hart and cluster memory loads.
    /* verilator lint_off PROCASSINIT */
    (* equivalent_register_removal = "no", max_fanout = 64 *)
    logic rst_hart_q = 1'b1;
    (* equivalent_register_removal = "no", max_fanout = 64 *)
    logic rst_mem_q = 1'b1;
    /* verilator lint_on PROCASSINIT */
    if (RESET_NEXT && RESET_ASYNC) begin : g_set
      /* verilator lint_off SYNCASYNCNET */
      always_ff @(posedge i_clk or posedge i_rst_next) begin
        if (i_rst_next) begin
          rst_hart_q <= 1'b1;
          rst_mem_q  <= 1'b1;
        end else begin
          rst_hart_q <= 1'b0;
          rst_mem_q  <= 1'b0;
        end
      end
      /* verilator lint_on SYNCASYNCNET */
    end else begin : g_load
      always_ff @(posedge i_clk) begin
        rst_hart_q <= RESET_NEXT ? i_rst_next : i_rst;
        rst_mem_q  <= RESET_NEXT ? i_rst_next : i_rst;
      end
    end
    assign rst_hart = rst_hart_q;
    assign rst_mem  = rst_mem_q;
  end
  // Each link and this module's own registers get a leaf with RESET_LEAVES enabled. The leaves use the same
  // source as the hart leaves and start asserted, so the tile and its children enter and leave reset together.
  localparam int unsigned RstLeafSelf   = 0;
  localparam int unsigned RstLeafLink0  = 1;
  localparam int unsigned RstLeafLink1  = RstLeafLink0 + 1;
  localparam int unsigned RstLeafLink2  = RstLeafLink1 + 1;
  localparam int unsigned RstLeafLink3  = RstLeafLink2 + 1;
  localparam int unsigned RstLeafLink4  = RstLeafLink3 + 1;
  localparam int unsigned RstLeafLink5  = RstLeafLink4 + 1;
  localparam int unsigned RstLeafLink6  = RstLeafLink5 + 1;
  localparam int unsigned RstLeafLink7  = RstLeafLink6 + 1;
  localparam int unsigned RstLeafLink8  = RstLeafLink7 + 1;
  localparam int unsigned RstLeafLink9  = RstLeafLink8 + 1;
  localparam int unsigned RstLeafLink10 = RstLeafLink9 + 1;
  localparam int unsigned RstLeafLink11 = RstLeafLink10 + 1;
  localparam int unsigned RstLeafLink12 = RstLeafLink11 + 1;
  localparam int unsigned RstLeafLink13 = RstLeafLink12 + 1;
  localparam int unsigned RstLeafLink14 = RstLeafLink13 + 1;
  localparam int unsigned RstLeafLink15 = RstLeafLink14 + 1;
  localparam int unsigned RstLeafLink16 = RstLeafLink15 + 1;
  localparam int unsigned RstLeafCount  = RstLeafLink16 + 1;
  logic [RstLeafCount-1:0] rst_leaf;
  if (RESET_LEAVES) begin : g_rst_leaves
    /* verilator lint_off PROCASSINIT */
    (* equivalent_register_removal = "no", shreg_extract = "no" *)
    logic [RstLeafCount-1:0] rst_leaf_q = '1;
    /* verilator lint_on PROCASSINIT */
    if (RESET_NEXT && RESET_ASYNC) begin : g_set
      /* verilator lint_off SYNCASYNCNET */
      always_ff @(posedge i_clk or posedge i_rst_next)
        if (i_rst_next) rst_leaf_q <= '1;
        else rst_leaf_q <= '0;
      /* verilator lint_on SYNCASYNCNET */
    end else begin : g_load
      always_ff @(posedge i_clk) rst_leaf_q <= {RstLeafCount{rst_hart}};
    end
    assign rst_leaf = rst_leaf_q;
  end else begin : g_rst_direct
    assign rst_leaf = {RstLeafCount{rst_hart}};
  end
  wire rst_self = rst_leaf[RstLeafSelf];
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (rst_self) sim_reset_seen_q <= 1'b1;
`endif
`endif
  function automatic logic regions_overlap(
      input longint unsigned base_a, input longint unsigned size_a, input longint unsigned base_b,
      input longint unsigned size_b);
    regions_overlap = size_a != 0 && size_b != 0 &&
        base_a < base_b + size_b && base_b < base_a + size_a;
  endfunction

  // The vector unit has no capability rules yet: its memory accesses would go
  // unchecked, so an RVY build must leave it out. An elaboration-time check (a
  // generate-scope $fatal), so every elaborator and synthesis tool refuses the
  // configuration, not only a simulation at time zero.
  if (riscv_pkg::RVY && VECTOR) begin : gen_rvy_vector_refused
    $fatal(1, "cpu_top: FROST_RVY=1 cannot be built with the vector unit (VECTOR=1)");
  end

  // Zyhybrid is an option of the RVY build, and is on when defined as 1.
  if (riscv_pkg::RvyHybridDefined && !riscv_pkg::RVY) begin : gen_rvy_hybrid_needs_rvy
    $fatal(1, "cpu_top: FROST_RVY_HYBRID=1 needs FROST_RVY=1");
  end
  if (riscv_pkg::RvyHybridDefine != 1) begin : gen_rvy_hybrid_define_refused
    $fatal(1, "cpu_top: define FROST_RVY_HYBRID as 1 for Zyhybrid, or leave it undefined");
  end

  initial begin
    if (riscv_pkg::PhysAddrBits > 56)
      $fatal(1, "cpu_top: configured physical address width exceeds the Sv39 PTE format");
    if (L2_LINE_BYTES != 32 && L2_LINE_BYTES != 64)
      $fatal(1, "cpu_top: supported L2/AXI beat sizes are 32 and 64 bytes");
    // The channel types read FROST_RVY where coherence_types.svh is first
    // read; a configuration header read later by riscv_pkg must not differ.
    if (coherence_pkg::Rvy != riscv_pkg::RVY)
      $fatal(1, "cpu_top: FROST_RVY differs between the coherence channels and riscv_pkg");
    // RVY is on when FROST_RVY is defined, so a defined 0 would build RVY.
    if (riscv_pkg::RvyDefine != 1)
      $fatal(1, "cpu_top: define FROST_RVY as 1 for RVY, or leave it undefined");
    // The user bits carry a tag per 16 bytes of a beat: a line's tags in the
    // external setup, and in both setups the tag of the hart's
    // capability-width uncached access.
    if (riscv_pkg::RVY && AXI_USER_BITS < L2_LINE_BYTES / 16)
      $fatal(1, "cpu_top: RVY tags need AXI_USER_BITS >= L2_LINE_BYTES/16");
    // riscv_pkg ends cached memory at the tag table from the define
    // FROST_RVY_EXTERNAL_TAGS, and EXTERNAL_TAGS places the tag controller
    // that owns the table: the two must name the same setup.
    if (riscv_pkg::RVY && EXTERNAL_TAGS != riscv_pkg::RvyExternalTags)
      $fatal(1, "cpu_top: EXTERNAL_TAGS must equal FROST_RVY_EXTERNAL_TAGS (0 when undefined)");
    // The tag table is the top 1/128 of main memory. Cached memory ends at
    // its base, which the page decodes need on a page boundary, and the tag
    // controller serves at most 2 GiB.
    if (riscv_pkg::RvyTagTable &&
        (riscv_pkg::DdrCapacityLog2Bytes < 19 || riscv_pkg::DdrCapacityLog2Bytes > 31))
      $fatal(1, "cpu_top: RVY with internal tags needs 512 KiB to 2 GiB of main memory");
    // Each borrowed lookahead store can have a reader seated in its home fill
    // until the head store completes, so the home needs one fill per borrowed
    // store plus one for the head store.
    if (L2_NUM_MSHR < 1 + coherence_pkg::borrowed_store_limit(L1D_NUM_MSHR))
      $fatal(1, "cpu_top: L2 fills must exceed the L1D borrowed store limit");
    if ((riscv_pkg::DdrBase & 4095) != 0 ||
        (riscv_pkg::PmaUncachedBase & 4095) != 0 ||
        (riscv_pkg::PmaUncachedBytes & 4095) != 0 ||
        (riscv_pkg::PmaUncachedExecBytes & 4095) != 0 ||
        (riscv_pkg::PmaDevice0Base & 4095) != 0 ||
        (riscv_pkg::PmaDevice0Bytes & 4095) != 0 ||
        (riscv_pkg::PmaDevice1Base & 4095) != 0 ||
        (riscv_pkg::PmaDevice1Bytes & 4095) != 0 ||
        (riscv_pkg::PmaDevice2Base & 4095) != 0 ||
        (riscv_pkg::PmaDevice2Bytes & 4095) != 0 ||
        riscv_pkg::DdrCapacityLog2Bytes < 12 || riscv_pkg::DdrCapacityLog2Bytes > 55)
      $fatal(1, "cpu_top: PMA regions must use whole pages");
    if (riscv_pkg::DdrLimit <= riscv_pkg::DdrBase ||
        (riscv_pkg::PmaUncachedBytes != 0 &&
         riscv_pkg::PmaUncachedLimit <= riscv_pkg::PmaUncachedBase) ||
        (riscv_pkg::PmaDevice0Bytes != 0 &&
         riscv_pkg::PmaDevice0Limit <= riscv_pkg::PmaDevice0Base) ||
        (riscv_pkg::PmaDevice1Bytes != 0 &&
         riscv_pkg::PmaDevice1Limit <= riscv_pkg::PmaDevice1Base) ||
        (riscv_pkg::PmaDevice2Bytes != 0 &&
         riscv_pkg::PmaDevice2Limit <= riscv_pkg::PmaDevice2Base))
      $fatal(1, "cpu_top: PMA region overflows the address space");
    if (regions_overlap(
            riscv_pkg::DdrBase,
            riscv_pkg::DdrCapacityBytes,
            riscv_pkg::PmaUncachedBase,
            riscv_pkg::PmaUncachedBytes
        ) || regions_overlap(
            riscv_pkg::DdrBase,
            riscv_pkg::DdrCapacityBytes,
            riscv_pkg::PmaDevice0Base,
            riscv_pkg::PmaDevice0Bytes
        ) || regions_overlap(
            riscv_pkg::DdrBase,
            riscv_pkg::DdrCapacityBytes,
            riscv_pkg::PmaDevice1Base,
            riscv_pkg::PmaDevice1Bytes
        ) || regions_overlap(
            riscv_pkg::PmaUncachedBase,
            riscv_pkg::PmaUncachedBytes,
            riscv_pkg::PmaDevice0Base,
            riscv_pkg::PmaDevice0Bytes
        ) || regions_overlap(
            riscv_pkg::PmaUncachedBase,
            riscv_pkg::PmaUncachedBytes,
            riscv_pkg::PmaDevice1Base,
            riscv_pkg::PmaDevice1Bytes
        ) || regions_overlap(
            riscv_pkg::PmaDevice0Base,
            riscv_pkg::PmaDevice0Bytes,
            riscv_pkg::PmaDevice1Base,
            riscv_pkg::PmaDevice1Bytes
        ))
      $fatal(1, "cpu_top: PMA regions overlap");
    if (regions_overlap(
            riscv_pkg::PmaDevice2Base,
            riscv_pkg::PmaDevice2Bytes,
            riscv_pkg::DdrBase,
            riscv_pkg::DdrCapacityBytes
        ) || regions_overlap(
            riscv_pkg::PmaDevice2Base,
            riscv_pkg::PmaDevice2Bytes,
            riscv_pkg::PmaUncachedBase,
            riscv_pkg::PmaUncachedBytes
        ) || regions_overlap(
            riscv_pkg::PmaDevice2Base,
            riscv_pkg::PmaDevice2Bytes,
            riscv_pkg::PmaDevice0Base,
            riscv_pkg::PmaDevice0Bytes
        ) || regions_overlap(
            riscv_pkg::PmaDevice2Base,
            riscv_pkg::PmaDevice2Bytes,
            riscv_pkg::PmaDevice1Base,
            riscv_pkg::PmaDevice1Bytes
        ))
      $fatal(1, "cpu_top: third device region overlaps another PMA region");
    if (riscv_pkg::PmaUncachedExecBytes > riscv_pkg::PmaUncachedBytes)
      $fatal(1, "cpu_top: executable uncached prefix exceeds the memory region");
    // Debug writes invalidate the Normal provider only. The entire slice
    // must avoid cached memory, including a slice crossing a region boundary.
    if (64'(riscv_pkg::DebugSliceBase) + 64'(riscv_pkg::DebugSliceBytes) > 64'h1_0000_0000)
      $fatal(1, "cpu_top: debug execution slice wraps the 32-bit address space");
    if (regions_overlap(
            64'(riscv_pkg::DebugSliceBase),
            64'(riscv_pkg::DebugSliceBytes),
            riscv_pkg::DdrBase,
            riscv_pkg::DdrCapacityBytes
        ))
      $fatal(1, "cpu_top: debug execution slice overlaps cached memory");
  end

  localparam int unsigned NormalFetchBytes = CACHE_NORMAL_MEMORY ? 32 : 8;

  // The hart's uncached data and instruction requests.
  logic data_req_valid, data_req_ready, data_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] data_req_addr;
  logic [2:0] data_req_size, data_req_prot;
  logic [3:0] data_req_cache;
  logic [L2_LINE_BYTES*8-1:0] data_req_wdata, data_resp_data;
  logic [L2_LINE_BYTES-1:0] data_req_wstrb;
  logic data_resp_valid;
  logic [1:0] data_resp_status;
  logic data_resp_ok;
  // RVY: the tag lanes of a capability-width uncached access.
  logic [L2_LINE_BYTES/16-1:0] data_req_wctag, data_resp_ctag;
  logic low_req_valid, low_req_ready, low_req_id;
  logic [riscv_pkg::PhysAddrBits-1:0] low_req_addr;
  logic low_resp_valid, low_resp_id, low_resp_error;
  logic [NormalFetchBytes*8-1:0] low_resp_data;

  // A failure in the hart's caches, the L2, or the uncached adapter latches
  // the fatal indication with its address: the uncached adapter's first, then
  // the L2's, the L1D's, and the L1I's. Each of those stops itself on its own
  // failure. The hart and the fetch, uncached and coherent paths stop on the
  // latched flag; the hart reads its own copy, which places beside the
  // reorder buffer. The flag stays set until the core reset; the debug
  // module reads it to report the hart as unavailable, and the hart refuses
  // a halt or step request while it is set.
  logic hart_cache_fatal, cluster_cache_fatal, cache_fatal, uncached_fatal;
  (* keep = "true", equivalent_register_removal = "no" *) logic hart_fatal_stop_q;
  logic [riscv_pkg::PhysAddrBits-1:0] hart_cache_fatal_addr, cluster_cache_fatal_addr;
  logic [riscv_pkg::PhysAddrBits-1:0] cache_fatal_addr, uncached_fatal_addr;
  assign cache_fatal = hart_cache_fatal || cluster_cache_fatal;
  assign cache_fatal_addr = cluster_cache_fatal ? cluster_cache_fatal_addr : hart_cache_fatal_addr;
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      o_fatal_error <= 1'b0;
      hart_fatal_stop_q <= 1'b0;
      o_fatal_addr <= '0;
    end else if ((cache_fatal || uncached_fatal) && !o_fatal_error) begin
      o_fatal_error <= 1'b1;
      hart_fatal_stop_q <= 1'b1;
      o_fatal_addr <= uncached_fatal ? uncached_fatal_addr : cache_fatal_addr;
    end
  end
`ifndef SYNTHESIS
  // The caches read the stop with a register of delay in places, which
  // relies on the stop staying set until reset once it is set.
  logic fatal_stop_q = 1'b0;
  always_ff @(posedge i_clk) begin
    fatal_stop_q <= !rst_self && hart_fatal_stop_q;
    if (sim_reset_seen_q && !rst_self) begin
      if (fatal_stop_q) assert (hart_fatal_stop_q);
      assert (hart_fatal_stop_q == o_fatal_error);
    end
  end
`endif

  // The caches' source-registered events and the fetch-provider stall event
  // for the hart's performance counters.
  cache_perf_pkg::cache_instance_perf_events_t l1d_perf_events, l1i_perf_events, l2_perf_events;
  cache_perf_pkg::cache_write_perf_events_t l2_write_perf_events;
  cache_perf_pkg::cache_hierarchy_perf_events_t cache_hierarchy_perf_events;
  cache_perf_pkg::cache_perf_events_t cache_perf_events;
  logic l1i_fetch_miss_stall, l2_perf_valid;
  assign cache_hierarchy_perf_events.l1d = l1d_perf_events;
  assign cache_hierarchy_perf_events.l1i = l1i_perf_events;
  // The link clears valid on reset while its payload keeps shifting. Ignore
  // both L2 bundles until a new sample arrives. A zero-stage link is always valid.
  assign cache_hierarchy_perf_events.l2 = l2_perf_valid ? l2_perf_events : '0;
  assign cache_hierarchy_perf_events.l2_write = l2_perf_valid ? l2_write_perf_events : '0;
  assign cache_perf_events.hierarchy = cache_hierarchy_perf_events;
  assign cache_perf_events.l1i_fetch_miss_stall = l1i_fetch_miss_stall;

  logic coherent_d_valid;
  logic coherent_d_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] coherent_d;
  logic coherent_p_valid;
  logic coherent_p_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChPBits-1:0] coherent_p;
  logic coherent_r_valid;
  logic coherent_r_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChRBits-1:0] coherent_r;
  logic coherent_w_valid;
  logic coherent_w_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWBits-1:0] coherent_w;
  logic coherent_wa_valid;
  logic coherent_wa_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWaBits-1:0] coherent_wa;
  logic coherent_g_valid;
  logic coherent_g_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] coherent_g;
  logic coherent_c_valid;
  logic coherent_c_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] coherent_c;
  logic coherent_u_valid;
  logic coherent_u_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] coherent_u;



  // The links between the hart and the cluster memory (cpu_top/README.md,
  // "Hart and cluster-memory links"). coherent_* name the hart's side of each
  // channel and cm_* the cluster memory's side; with MEMORY_LINK_STAGES = 0
  // every link is wires.
  localparam int unsigned LinkStages = MEMORY_LINK_STAGES;
  logic cm_d_valid, cm_d_ready, cm_p_valid, cm_p_ready, cm_r_valid, cm_r_ready;
  logic cm_w_valid, cm_w_ready, cm_wa_valid, cm_wa_ready, cm_g_valid, cm_g_ready;
  logic cm_c_valid, cm_c_ready, cm_u_valid, cm_u_ready;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] cm_d;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChPBits-1:0] cm_p;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChRBits-1:0] cm_r;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] cm_g;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChWBits-1:0] cm_w;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWaBits-1:0] cm_wa;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] cm_c;
  logic [ riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] cm_u;
  logic cm_fatal_error, cm_cluster_fatal;
  // The hart's line client: line_* on the hart's side, cm_line_* on the
  // cluster memory's.
  logic line_d_valid, line_d_ready, line_g_valid, line_c_valid, line_c_ready, line_u_valid;
  logic cm_line_d_valid, cm_line_d_ready, cm_line_g_valid, cm_line_g_ready;
  logic cm_line_c_valid, cm_line_c_ready, cm_line_u_valid, cm_line_u_ready;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] line_d, cm_line_d;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] line_g, cm_line_g;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] line_c, cm_line_c;
  logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] line_u, cm_line_u;
  logic [riscv_pkg::PhysAddrBits-1:0] cm_cluster_fatal_addr;
  cache_perf_pkg::cache_instance_perf_events_t cm_l2_perf_events;
  cache_perf_pkg::cache_write_perf_events_t cm_l2_write_perf_events;
  logic cm_dma_req_valid, cm_dma_req_ready, cm_dma_req_write, cm_dma_req_non_alloc;
  logic [riscv_pkg::PhysAddrBits-1:0] cm_dma_req_addr;
  logic [255:0] cm_dma_req_wdata, cm_dma_resp_rdata;
  logic [31:0] cm_dma_req_wstrb;
  logic [3:0] cm_dma_req_id, cm_dma_resp_id;
  logic cm_dma_resp_valid, cm_dma_resp_error;
  // After any failure a stopped receiver may drop what an always-kind link
  // presents; the stop holds until reset.
  logic link_stop_hart, link_stop_cluster;
  assign link_stop_hart = o_fatal_error || cache_fatal || uncached_fatal || cm_cluster_fatal;
  assign link_stop_cluster = link_stop_hart || cm_fatal_error;
  // Hart to home: demands and completions take credits, probe replies are
  // always taken, puts complete only when the home has consumed them.
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChDBits),
      .STAGES(LinkStages),
      .KIND  (1)
  ) link_d (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink0]),
      .i_stopped(link_stop_cluster),
      .i_valid(coherent_d_valid),
      .o_ready(coherent_d_ready),
      .i_payload(coherent_d),
      .o_valid(cm_d_valid),
      .i_ready(cm_d_ready),
      .o_payload(cm_d)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChCBits),
      .STAGES(LinkStages),
      .KIND  (1)
  ) link_c (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink1]),
      .i_stopped(link_stop_cluster),
      .i_valid(coherent_c_valid),
      .o_ready(coherent_c_ready),
      .i_payload(coherent_c),
      .o_valid(cm_c_valid),
      .i_ready(cm_c_ready),
      .o_payload(cm_c)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChRBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_r (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink2]),
      .i_stopped(link_stop_cluster),
      .i_valid(coherent_r_valid),
      .o_ready(coherent_r_ready),
      .i_payload(coherent_r),
      .o_valid(cm_r_valid),
      .i_ready(cm_r_ready),
      .o_payload(cm_r)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChWBits),
      .STAGES(LinkStages),
      .KIND  (2)
  ) link_w (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink3]),
      .i_stopped(link_stop_cluster),
      .i_valid(coherent_w_valid),
      .o_ready(coherent_w_ready),
      .i_payload(coherent_w),
      .o_valid(cm_w_valid),
      .i_ready(cm_w_ready),
      .o_payload(cm_w)
  );
  // Home to hart: probes take one credit (the L1D serves one probe at a
  // time), grants, releases and put acknowledgements are always taken.
  coherence_link #(
      .WIDTH(riscv_pkg::PhysAddrBits + coherence_pkg::ChPBits),
      .STAGES(LinkStages),
      .KIND(1),
      .CREDITS(1)
  ) link_p (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink4]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_p_valid),
      .o_ready(cm_p_ready),
      .i_payload(cm_p),
      .o_valid(coherent_p_valid),
      .i_ready(coherent_p_ready),
      .o_payload(coherent_p)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChGBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_g (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink5]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_g_valid),
      .o_ready(cm_g_ready),
      .i_payload(cm_g),
      .o_valid(coherent_g_valid),
      .i_ready(coherent_g_ready),
      .o_payload(coherent_g)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChUBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_u (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink6]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_u_valid),
      .o_ready(cm_u_ready),
      .i_payload(cm_u),
      .o_valid(coherent_u_valid),
      .i_ready(coherent_u_ready),
      .o_payload(coherent_u)
  );
  // The line client's demands and completions take credits; its grants and
  // releases are always taken.
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChDBits),
      .STAGES(LinkStages),
      .KIND  (1)
  ) link_line_d (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink7]),
      .i_stopped(link_stop_cluster),
      .i_valid(line_d_valid),
      .o_ready(line_d_ready),
      .i_payload(line_d),
      .o_valid(cm_line_d_valid),
      .i_ready(cm_line_d_ready),
      .o_payload(cm_line_d)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChCBits),
      .STAGES(LinkStages),
      .KIND  (1)
  ) link_line_c (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink8]),
      .i_stopped(link_stop_cluster),
      .i_valid(line_c_valid),
      .o_ready(line_c_ready),
      .i_payload(line_c),
      .o_valid(cm_line_c_valid),
      .i_ready(cm_line_c_ready),
      .o_payload(cm_line_c)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChGBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_line_g (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink9]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_line_g_valid),
      .o_ready(cm_line_g_ready),
      .i_payload(cm_line_g),
      .o_valid(line_g_valid),
      .i_ready(1'b1),
      .o_payload(line_g)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChUBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_line_u (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink10]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_line_u_valid),
      .o_ready(cm_line_u_ready),
      .i_payload(cm_line_u),
      .o_valid(line_u_valid),
      .i_ready(1'b1),
      .o_payload(line_u)
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits + coherence_pkg::ChWaBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_wa (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink11]),
      .i_stopped(link_stop_hart),
      .i_valid(cm_wa_valid),
      .o_ready(cm_wa_ready),
      .i_payload(cm_wa),
      .o_valid(coherent_wa_valid),
      .i_ready(coherent_wa_ready),
      .o_payload(coherent_wa)
  );
  // The fatal stop holds until reset in both directions. The L2 sends one
  // event sample per cycle, with the same link delay as the stop.
  coherence_link #(
      .WIDTH (1),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_fatal_in (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink12]),
      .i_stopped(1'b1),
      .i_valid(o_fatal_error),
      .o_ready(),
      .i_payload(1'b0),
      .o_valid(cm_fatal_error),
      .i_ready(1'b1),
      .o_payload()
  );
  coherence_link #(
      .WIDTH (riscv_pkg::PhysAddrBits),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_fatal_out (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink13]),
      .i_stopped(1'b1),
      .i_valid(cm_cluster_fatal),
      .o_ready(),
      .i_payload(cm_cluster_fatal_addr),
      .o_valid(cluster_cache_fatal),
      .i_ready(1'b1),
      .o_payload(cluster_cache_fatal_addr)
  );
  coherence_link #(
      .WIDTH ($bits(cm_l2_perf_events) + $bits(cm_l2_write_perf_events)),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_events (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink14]),
      .i_stopped(1'b1),
      .i_valid(1'b1),
      .o_ready(),
      .i_payload({cm_l2_perf_events, cm_l2_write_perf_events}),
      .o_valid(l2_perf_valid),
      .i_ready(1'b1),
      .o_payload({l2_perf_events, l2_write_perf_events})
  );
  // The SoC's coherent DMA port enters the cluster memory through the same
  // kind of link: requests take credits, responses are always taken.
  // With stages, admission requires coherence, a cached tier, and a cached,
  // 32-byte-aligned address. Reset clears the link's credits. After a fatal
  // stop the link can still take requests on any remaining credits. They
  // wait until CPU reset discards them.
  logic dma_link_valid, dma_link_ready;
  if (LinkStages == 0) begin : gen_dma_direct
    assign dma_link_valid = i_coherent_req_valid;
    assign o_coherent_req_ready = dma_link_ready;
  end else begin : gen_dma_admission
    wire dma_admissible = ENABLE_COHERENCE && (ENABLE_CACHED_TIER != 0) && riscv_pkg::pma_cached_ok(
        riscv_pkg::XLEN'(i_coherent_req_addr)
    ) && i_coherent_req_addr[4:0] == 0;
    // The link has no credit in reset, so, as the ingress, the port is not
    // ready then: the DMA requester can leave its own reset first.
    assign dma_link_valid = i_coherent_req_valid && dma_admissible;
    assign o_coherent_req_ready = dma_link_ready && dma_admissible;
  end
  coherence_link #(
      .WIDTH (1 + riscv_pkg::PhysAddrBits + 256 + 32 + 4 + 1),
      .STAGES(LinkStages),
      .KIND  (1)
  ) link_dma_req (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink15]),
      .i_stopped(link_stop_cluster),
      .i_valid(dma_link_valid),
      .o_ready(dma_link_ready),
      .i_payload({
        i_coherent_req_write,
        i_coherent_req_addr,
        i_coherent_req_wdata,
        i_coherent_req_wstrb,
        i_coherent_req_id,
        i_coherent_req_non_alloc
      }),
      .o_valid(cm_dma_req_valid),
      .i_ready(cm_dma_req_ready),
      .o_payload({
        cm_dma_req_write,
        cm_dma_req_addr,
        cm_dma_req_wdata,
        cm_dma_req_wstrb,
        cm_dma_req_id,
        cm_dma_req_non_alloc
      })
  );
  coherence_link #(
      .WIDTH (4 + 256 + 1),
      .STAGES(LinkStages),
      .KIND  (0)
  ) link_dma_resp (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLink16]),
      .i_stopped(1'b1),
      .i_valid(cm_dma_resp_valid),
      .o_ready(),
      .i_payload({cm_dma_resp_id, cm_dma_resp_rdata, cm_dma_resp_error}),
      .o_valid(o_coherent_resp_valid),
      .i_ready(1'b1),
      .o_payload({o_coherent_resp_id, o_coherent_resp_rdata, o_coherent_resp_error})
  );

  frost_hart #(
      .RESET_LEAVES(RESET_LEAVES),
      .RESET_ASYNC_SET(RESET_NEXT && RESET_ASYNC),
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .NORMAL_MEMORY_WRITER(NORMAL_MEMORY_WRITER),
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
      .L1D_WAYS(L1D_WAYS),
      .L1I_WAYS(L1I_WAYS),
      .L1D_NUM_MSHR(L1D_NUM_MSHR),
      .L2_CACHE_BYTES(L2_CACHE_BYTES),
      .L2_WAYS(L2_WAYS),
      .SIM_FAST_MAINT(SIM_FAST_MAINT),
      .WITHDRAW_ABSORBED_W(MEMORY_LINK_STAGES != 0),
      .PERF_COUNTERS(PERF_COUNTERS),
      .VECTOR(VECTOR),
      .VLEN(VLEN),
      .VECTOR_ADVERTISE(VECTOR_ADVERTISE),
      .MISALIGNED_HW(MISALIGNED_HW),
      .DATA_BYTES(L2_LINE_BYTES),
      .DATA_PROT(AXI_MEMORY_PROT)
  ) hart (
      .o_coherent_d_valid(coherent_d_valid),
      .i_coherent_d_ready(coherent_d_ready),
      .o_coherent_d(coherent_d),
      .i_coherent_p_valid(coherent_p_valid),
      .o_coherent_p_ready(coherent_p_ready),
      .i_coherent_p(coherent_p),
      .o_coherent_r_valid(coherent_r_valid),
      .i_coherent_r_ready(coherent_r_ready),
      .o_coherent_r(coherent_r),
      .o_coherent_w_valid(coherent_w_valid),
      .i_coherent_w_ready(coherent_w_ready),
      .o_coherent_w(coherent_w),
      .i_coherent_wa_valid(coherent_wa_valid),
      .o_coherent_wa_ready(coherent_wa_ready),
      .i_coherent_wa(coherent_wa),
      .i_coherent_g_valid(coherent_g_valid),
      .o_coherent_g_ready(coherent_g_ready),
      .i_coherent_g(coherent_g),
      .o_coherent_c_valid(coherent_c_valid),
      .i_coherent_c_ready(coherent_c_ready),
      .o_coherent_c(coherent_c),
      .i_coherent_u_valid(coherent_u_valid),
      .o_coherent_u_ready(coherent_u_ready),
      .i_coherent_u(coherent_u),
      .o_line_d_valid(line_d_valid),
      .i_line_d_ready(line_d_ready),
      .o_line_d(line_d),
      .i_line_g_valid(line_g_valid),
      .i_line_g(line_g),
      .o_line_c_valid(line_c_valid),
      .i_line_c_ready(line_c_ready),
      .o_line_c(line_c),
      .i_line_u_valid(line_u_valid),
      .i_line_u(line_u),
      .i_clk,
      .i_rst(rst_hart),
      .i_boot_addr,
      .i_interrupts,
      .i_seip,
      .i_msi_valid,
      .i_msi_level,
      .i_msi_id,
      .i_mtime,
      .i_disable_branch_prediction,
      .i_imem_sync_done,
      .i_dbg_haltreq,
      .i_dbg_go,
      .i_dbg_go_addr,
      .i_dbg_data,
      .o_dbg_data_we,
      .o_dbg_data_wdata,
      .o_debug_mode,
      .o_dbg_parked,
      .o_dbg_cmd_err,
      .o_dbg_go_taken,
      .o_rst_done,
      .o_commit_valid,
      .o_debug_irq_status,
      .o_debug_commit_pc,
      .o_debug_commit_2_pc,
      .o_debug_commit_valid,
      .i_fatal_error(o_fatal_error),
      .i_fatal_stop(hart_fatal_stop_q),
      .o_cache_fatal(hart_cache_fatal),
      .o_cache_fatal_addr(hart_cache_fatal_addr),
      .o_uncached_fatal(uncached_fatal),
      .o_uncached_fatal_addr(uncached_fatal_addr),
      .o_l1d_perf_events(l1d_perf_events),
      .o_l1i_perf_events(l1i_perf_events),
      .o_l1i_fetch_miss_stall(l1i_fetch_miss_stall),
      .i_cache_perf_events(cache_perf_events),
      .o_data_req_valid(data_req_valid),
      .i_data_req_ready(data_req_ready),
      .o_data_req_write(data_req_write),
      .o_data_req_addr(data_req_addr),
      .o_data_req_size(data_req_size),
      .o_data_req_cache(data_req_cache),
      .o_data_req_prot(data_req_prot),
      .o_data_req_wdata(data_req_wdata),
      .o_data_req_wstrb(data_req_wstrb),
      .i_data_resp_valid(data_resp_valid),
      .i_data_resp_data(data_resp_data),
      .i_data_resp_status(data_resp_status),
      .i_data_resp_ok(data_resp_ok),
      .o_data_req_wctag(data_req_wctag),
      .i_data_resp_ctag(data_resp_ctag),
      .o_fetch_req_valid(low_req_valid),
      .i_fetch_req_ready(low_req_ready),
      .o_fetch_req_addr(low_req_addr),
      .o_fetch_req_id(low_req_id),
      .i_fetch_resp_valid(low_resp_valid),
      .i_fetch_resp_id(low_resp_id),
      .i_fetch_resp_data(low_resp_data),
      .i_fetch_resp_error(low_resp_error)
  );

  frost_cluster_memory #(
      .PERF_COUNTERS(PERF_COUNTERS),
      .RESET_LEAVES(RESET_LEAVES),
      .RESET_ASYNC_SET(RESET_NEXT && RESET_ASYNC),
      .ENABLE_CACHED_TIER(ENABLE_CACHED_TIER),
      .ENABLE_COHERENCE(ENABLE_COHERENCE),
      .L2_CACHE_BYTES(L2_CACHE_BYTES),
      .L2_WAYS(L2_WAYS),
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
      .FETCH_BYTES(NormalFetchBytes),
      .AXI_ID_BITS(AXI_ID_BITS),
      .AXI_USER_BITS(AXI_USER_BITS),
      .AXI_MEMORY_PROT(AXI_MEMORY_PROT),
      .MEMORY_LINK_STAGES(MEMORY_LINK_STAGES),
      .EXTERNAL_TAGS(EXTERNAL_TAGS),
      .TAG_CLEAR_HANDSHAKE(TAG_CLEAR_HANDSHAKE)
  ) cluster_memory (
      .i_coherent_d_valid(cm_d_valid),
      .o_coherent_d_ready(cm_d_ready),
      .i_coherent_d(cm_d),
      .o_coherent_p_valid(cm_p_valid),
      .i_coherent_p_ready(cm_p_ready),
      .o_coherent_p(cm_p),
      .i_coherent_r_valid(cm_r_valid),
      .o_coherent_r_ready(cm_r_ready),
      .i_coherent_r(cm_r),
      .i_coherent_w_valid(cm_w_valid),
      .o_coherent_w_ready(cm_w_ready),
      .i_coherent_w(cm_w),
      .o_coherent_wa_valid(cm_wa_valid),
      .i_coherent_wa_ready(cm_wa_ready),
      .o_coherent_wa(cm_wa),
      .o_coherent_g_valid(cm_g_valid),
      .i_coherent_g_ready(cm_g_ready),
      .o_coherent_g(cm_g),
      .i_coherent_c_valid(cm_c_valid),
      .o_coherent_c_ready(cm_c_ready),
      .i_coherent_c(cm_c),
      .o_coherent_u_valid(cm_u_valid),
      .i_coherent_u_ready(cm_u_ready),
      .o_coherent_u(cm_u),
      .i_line_d_valid(cm_line_d_valid),
      .o_line_d_ready(cm_line_d_ready),
      .i_line_d(cm_line_d),
      .o_line_g_valid(cm_line_g_valid),
      .o_line_g(cm_line_g),
      .i_line_c_valid(cm_line_c_valid),
      .o_line_c_ready(cm_line_c_ready),
      .i_line_c(cm_line_c),
      .o_line_u_valid(cm_line_u_valid),
      .o_line_u(cm_line_u),
      .i_clk,
      .i_rst(rst_mem),
      .i_axi_rst,
      .i_fatal_error(cm_fatal_error),
      .i_coherent_req_valid(cm_dma_req_valid),
      .o_coherent_req_ready(cm_dma_req_ready),
      .i_coherent_req_write(cm_dma_req_write),
      .i_coherent_req_addr(cm_dma_req_addr),
      .i_coherent_req_wdata(cm_dma_req_wdata),
      .i_coherent_req_wstrb(cm_dma_req_wstrb),
      .i_coherent_req_id(cm_dma_req_id),
      .i_coherent_req_non_alloc(cm_dma_req_non_alloc),
      .o_coherent_resp_valid(cm_dma_resp_valid),
      .o_coherent_resp_id(cm_dma_resp_id),
      .o_coherent_resp_rdata(cm_dma_resp_rdata),
      .o_coherent_resp_error(cm_dma_resp_error),
      .i_data_req_valid(data_req_valid),
      .o_data_req_ready(data_req_ready),
      .i_data_req_write(data_req_write),
      .i_data_req_addr(data_req_addr),
      .i_data_req_size(data_req_size),
      .i_data_req_cache(data_req_cache),
      .i_data_req_prot(data_req_prot),
      .i_data_req_wdata(data_req_wdata),
      .i_data_req_wstrb(data_req_wstrb),
      .o_data_resp_valid(data_resp_valid),
      .o_data_resp_data(data_resp_data),
      .o_data_resp_status(data_resp_status),
      .o_data_resp_ok(data_resp_ok),
      .i_data_req_wctag(data_req_wctag),
      .o_data_resp_ctag(data_resp_ctag),
      .o_tag_clear_req,
      .i_tag_clear_done,
      .i_fetch_req_valid(low_req_valid),
      .o_fetch_req_ready(low_req_ready),
      .i_fetch_req_addr(low_req_addr),
      .i_fetch_req_id(low_req_id),
      .o_fetch_resp_valid(low_resp_valid),
      .o_fetch_resp_id(low_resp_id),
      .o_fetch_resp_data(low_resp_data),
      .o_fetch_resp_error(low_resp_error),
      .o_cache_fatal(cm_cluster_fatal),
      .o_cache_fatal_addr(cm_cluster_fatal_addr),
      .o_l2_perf_events(cm_l2_perf_events),
      .o_l2_write_perf_events(cm_l2_write_perf_events),
      .o_axi_idle,
      .o_axi_awvalid,
      .i_axi_awready,
      .o_axi_awid,
      .o_axi_awaddr,
      .o_axi_awlen,
      .o_axi_awsize,
      .o_axi_awburst,
      .o_axi_awlock,
      .o_axi_awcache,
      .o_axi_awprot,
      .o_axi_awqos,
      .o_axi_awregion,
      .o_axi_awuser,
      .o_axi_wvalid,
      .i_axi_wready,
      .o_axi_wdata,
      .o_axi_wstrb,
      .o_axi_wlast,
      .o_axi_wuser,
      .i_axi_bvalid,
      .o_axi_bready,
      .i_axi_bid,
      .i_axi_bresp,
      .i_axi_buser,
      .o_axi_arvalid,
      .i_axi_arready,
      .o_axi_arid,
      .o_axi_araddr,
      .o_axi_arlen,
      .o_axi_arsize,
      .o_axi_arburst,
      .o_axi_arlock,
      .o_axi_arcache,
      .o_axi_arprot,
      .o_axi_arqos,
      .o_axi_arregion,
      .o_axi_aruser,
      .i_axi_rvalid,
      .o_axi_rready,
      .i_axi_rid,
      .i_axi_rdata,
      .i_axi_rresp,
      .i_axi_rlast,
      .i_axi_ruser
  );
endmodule
