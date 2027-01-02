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

// One hart contains the pipeline, MMUs, walker, private caches and IMSICs.
// Coherent channels connect its caches to frost_cluster_memory. Uncached
// data and instruction fetch use separate ports. cpu_top composes the hart
// and the shared memory boundary.
module frost_hart #(
    // Build this module's reset leaves (the reset-leaf block below); 0 keeps one reset net.
    parameter bit RESET_LEAVES = 1'b0,
    // With RESET_LEAVES: the leaves also set asynchronously while i_rst is high.
    parameter bit RESET_ASYNC_SET = 1'b0,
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
    parameter int unsigned L1D_WAYS = 4,
    parameter int unsigned L1I_WAYS = 4,
    parameter int unsigned L1D_NUM_MSHR = 8,
    parameter int unsigned L2_CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned L2_WAYS = 4,
    parameter int unsigned SIM_FAST_MAINT = 0,
    parameter bit WITHDRAW_ABSORBED_W = 1'b0,
    parameter int unsigned PERF_COUNTERS = 0,
    // Vector unit: VECTOR=1 adds the vector state, VLEN is the vector
    // register width (128, 256 or 512), and VECTOR_ADVERTISE sets misa.V.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    parameter bit VECTOR_ADVERTISE = 1'b0,
    // Misaligned plain loads and stores to cached DDR run on the hart's
    // misaligned-access engine instead of trapping (cpu_ooo MISALIGNED_HW).
    parameter bit MISALIGNED_HW = 1'b0,
    // The uncached data port: one beat of the outgoing AXI data bus (cpu_top
    // L2_LINE_BYTES), and the tile's AXI protection domain.
    parameter int unsigned DATA_BYTES = 64,
    parameter logic [2:0] DATA_PROT = 3'b011,
    // Request identities of the hart's line client: a power of two from 2 to
    // coherence_pkg::HartLineIds. VECTOR=1 requires at least 8 to cover IDs
    // 0 and 1 for misaligned accesses and IDs 2 through 7 for the VMU.
    parameter int unsigned LINE_CLIENT_IDS = VECTOR ? coherence_pkg::HartLineIds : 2,
    // A second port can update Normal RAM while the hart is running.
    parameter bit NORMAL_MEMORY_WRITER = 1'b0,
    parameter int unsigned VECTOR_FP_LANES = (VLEN >= 256) ? 4 : 2,
    // Instruction, walker and line-client requests use 32-byte lines.
    localparam int unsigned L1LineBytes = 32,
    localparam int unsigned LineIdBits = 4,
    // Bytes per uncached instruction fetch: a 32-byte line with the Normal
    // read cache, else an aligned 8-byte block.
    localparam int unsigned NormalFetchBytes = CACHE_NORMAL_MEMORY ? 32 : 8
) (
    input logic i_clk,
    input logic i_rst,
    input logic [riscv_pkg::XLEN-1:0] i_boot_addr,
    input riscv_pkg::interrupt_t i_interrupts,
    input logic i_seip,
    // One MSI per cycle; level 0 is machine, level 1 supervisor.
    input logic i_msi_valid,
    input logic i_msi_level,
    input logic [10:0] i_msi_id,
    input logic [63:0] i_mtime,
    input logic i_disable_branch_prediction,
    // Fetch visibility of instruction-copy writes outside coherent memory.
    input logic i_imem_sync_done = 1'b1,
    input logic i_dbg_haltreq,
    input logic i_dbg_go,
    input logic [31:0] i_dbg_go_addr,
    input logic [riscv_pkg::DbgDataW-1:0] i_dbg_data,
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

    // Fatal stop. i_fatal_error is the tile's sticky fatal indication, and
    // i_fatal_stop is a copy of it for the CPU and the L1D. The hart reports
    // its caches' and its uncached adapter's failures separately.
    input logic i_fatal_error,
    input logic i_fatal_stop,
    output logic o_cache_fatal,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_cache_fatal_addr,
    output logic o_uncached_fatal,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_uncached_fatal_addr,

    // Source-registered performance observers of the L1s and the cached fetch
    // provider, and the assembled cache events for the hart's counters.
    output cache_perf_pkg::cache_instance_perf_events_t o_l1d_perf_events,
    output cache_perf_pkg::cache_instance_perf_events_t o_l1i_perf_events,
    output logic o_l1i_fetch_miss_stall,
    input cache_perf_pkg::cache_perf_events_t i_cache_perf_events,

    output logic o_coherent_d_valid,
    input logic i_coherent_d_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] o_coherent_d,
    input logic i_coherent_p_valid,
    output logic o_coherent_p_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChPBits-1:0] i_coherent_p,
    output logic o_coherent_r_valid,
    input logic i_coherent_r_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChRBits-1:0] o_coherent_r,
    output logic [coherence_pkg::HomeResults-1:0][riscv_pkg::PhysAddrBits:0] o_coherent_r_key,
    output logic o_coherent_w_valid,
    input logic i_coherent_w_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWBits-1:0] o_coherent_w,
    input logic i_coherent_wa_valid,
    output logic o_coherent_wa_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWaBits-1:0] i_coherent_wa,
    input logic i_coherent_g_valid,
    output logic o_coherent_g_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] i_coherent_g,
    output logic o_coherent_c_valid,
    input logic i_coherent_c_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] o_coherent_c,
    input logic i_coherent_u_valid,
    output logic o_coherent_u_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] i_coherent_u,

    // The line client's channels: D and C hold until accepted; G and U are
    // always taken.
    output logic o_line_d_valid,
    input logic i_line_d_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] o_line_d,
    input logic i_line_g_valid,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] i_line_g,
    output logic o_line_c_valid,
    input logic i_line_c_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] o_line_c,
    input logic i_line_u_valid,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] i_line_u,

    // Uncached and Device data, from the uncached adapter.
    output logic o_data_req_valid,
    input logic i_data_req_ready,
    output logic o_data_req_write,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_data_req_addr,
    output logic [2:0] o_data_req_size,
    output logic [3:0] o_data_req_cache,
    output logic [2:0] o_data_req_prot,
    output logic [DATA_BYTES*8-1:0] o_data_req_wdata,
    output logic [DATA_BYTES-1:0] o_data_req_wstrb,
    input logic i_data_resp_valid,
    input logic [DATA_BYTES*8-1:0] i_data_resp_data,
    input logic [1:0] i_data_resp_status,
    input logic i_data_resp_ok,
    // RVY: the tag lanes of a capability-width uncached access.
    output logic [DATA_BYTES/16-1:0] o_data_req_wctag,
    input logic [DATA_BYTES/16-1:0] i_data_resp_ctag = '0,

    // Uncached instruction fetch, from the uncached fetch provider.
    output logic o_fetch_req_valid,
    input logic i_fetch_req_ready,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_fetch_req_addr,
    output logic o_fetch_req_id,
    input logic i_fetch_resp_valid,
    input logic i_fetch_resp_id,
    input logic [NormalFetchBytes*8-1:0] i_fetch_resp_data,
    input logic i_fetch_resp_error
);
  // Reset leaves (RESET_LEAVES). With RESET_LEAVES each child below and this module's own registers take a
  // register of their own from i_rst, so every replica Vivado makes of a leaf drives loads of one child; a single
  // copy with max_fanout lets synthesis group its loads by netlist order across children placed far apart. With
  // cpu_top's RESET_NEXT, i_rst here runs one edge ahead of cpu_top's i_rst and every leaf equals cpu_top's i_rst;
  // without it, i_rst is cpu_top's registered copy and every consumer of the CPU reset sees the same depth, two
  // registers after cpu_top's i_rst. A child that builds its own leaves takes i_rst itself.
  localparam int unsigned RstLeafSelf = 0;
  localparam int unsigned RstLeafBarrier = 1;
  localparam int unsigned RstLeafUncachedFetch = RstLeafBarrier + 1;
  localparam int unsigned RstLeafCachedFetch = RstLeafUncachedFetch + 1;
  localparam int unsigned RstLeafHartCache = RstLeafCachedFetch + 1;
  localparam int unsigned RstLeafLineClient = RstLeafHartCache + 1;
  localparam int unsigned RstLeafUncachedAdapter = RstLeafLineClient + 1;
  localparam int unsigned RstLeafCount = RstLeafUncachedAdapter + 1;
  logic [RstLeafCount-1:0] rst_leaf;
  if (RESET_LEAVES) begin : g_rst_leaves
    /* verilator lint_off PROCASSINIT */
    (* equivalent_register_removal = "no", shreg_extract = "no" *)
    logic [RstLeafCount-1:0] rst_leaf_q = '1;
    /* verilator lint_on PROCASSINIT */
    if (RESET_ASYNC_SET) begin : g_set
      // i_rst asserts without a clock edge (cpu_top RESET_ASYNC); the leaves follow it at once.
      /* verilator lint_off SYNCASYNCNET */
      always_ff @(posedge i_clk or posedge i_rst)
        if (i_rst) rst_leaf_q <= '1;
        else rst_leaf_q <= '0;
      /* verilator lint_on SYNCASYNCNET */
    end else begin : g_load
      always_ff @(posedge i_clk) rst_leaf_q <= {RstLeafCount{i_rst}};
    end
    assign rst_leaf = rst_leaf_q;
  end else begin : g_rst_direct
    // RESET_LEAVES off: every leaf is the reset itself, as before.
    assign rst_leaf = {RstLeafCount{i_rst}};
  end
  wire rst_self = rst_leaf[RstLeafSelf];
  // The line client's request port (driven by cpu_ooo's misaligned-access
  // engine) and the fatal reports joined into o_cache_fatal.
  logic line_req_valid, line_req_ready, line_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] line_req_addr;
  logic [L1LineBytes*8-1:0] line_req_wdata, line_resp_rdata;
  logic [L1LineBytes-1:0] line_req_wstrb;
  logic [LineIdBits-1:0] line_req_id, line_resp_id;
  logic line_resp_valid, line_resp_error, line_g_ready, line_u_ready;
  logic hart_cache_fatal, ma_fatal;
  logic [riscv_pkg::PhysAddrBits-1:0] hart_cache_fatal_addr, ma_fatal_addr;
  logic [riscv_pkg::XLEN-1:0] program_counter;
  logic [63:0] instruction, bram_fetch_instr_by_parity, instruction_high;
  logic instruction_window_high;
  logic [riscv_pkg::ImemFetchSidebandWidth-1:0] instruction_sideband;
  logic [7:0] instruction_pc_metadata;
  logic instruction_bank_sel_r, instruction_valid;
  logic instruction_f1_bypass, f1_owner_wait;
  logic [riscv_pkg::XLEN-3:0] instruction_served_word_low, instruction_served_last_word_low;
  logic [riscv_pkg::XLEN-3:0] instruction_served_prev_word_low;
  logic instruction_served_prev_word_valid_low;
  logic [riscv_pkg::XLEN-3:0] instruction_served_word_high, instruction_served_last_word_high;
  logic [riscv_pkg::XLEN-3:0] instruction_served_prev_word_high;
  logic instruction_served_prev_word_valid_high;
  logic [riscv_pkg::PhysAddrBits-1:0] fetch_pa0, fetch_pa1;
  logic fetch_pa0_is_cached;
`ifndef FROST_RVY
  assign fetch_pa0_is_cached = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(fetch_pa0));
`endif
  logic fetch_pa_valid, fetch_split_hint;
  logic fetch_fault0, fetch_fault0_page, fetch_fault1, fetch_fault1_page;
  logic fetch_line_after_ok, fetch_redirect, fetch_cached_retarget, fetch_xret_retarget;
  logic instruction_fault0, instruction_fault0_page, instruction_fault1, instruction_fault1_page;
  logic instruction_served_high, instruction_pc_metadata_served_high;
  logic fetch_replay_consume, fetch_live_claim, pipeline_stall;
  logic [1:0] provider_sel, provider_q;
  assign provider_sel[0] = fetch_pa0_is_cached;
  assign provider_sel[1] = riscv_pkg::fetch_word1_cached(
      fetch_pa0_is_cached, fetch_pa1, fetch_pa_valid, fetch_fault0, fetch_fault1
  );
  logic [1:0] fetch_word1_ready;
  logic fetch_need_word1;
  logic fence_i_sync_req, fence_i_sync_done, fence_i_flush;
  logic [7:0] high_fetch_pc_metadata_by_parity, bram_fetch_pc_metadata_by_parity;
  logic [3:0] high_fetch_pc_pairability_by_parity, bram_fetch_pc_pairability_by_parity;
  logic [1:0] high_fetch_slot2_start_valid_lo_by_parity, bram_fetch_slot2_start_valid_lo_by_parity;
  logic [15:0] fetch_pc_metadata_by_provider_parity;
  logic [ 7:0] fetch_pc_pairability_by_provider_parity;
  logic [ 3:0] fetch_slot2_start_valid_lo_by_provider_parity;
  assign fetch_pc_metadata_by_provider_parity = {
    high_fetch_pc_metadata_by_parity, bram_fetch_pc_metadata_by_parity
  };
  assign fetch_pc_pairability_by_provider_parity = {
    high_fetch_pc_pairability_by_parity, bram_fetch_pc_pairability_by_parity
  };
  assign fetch_slot2_start_valid_lo_by_provider_parity = {
    high_fetch_slot2_start_valid_lo_by_parity, bram_fetch_slot2_start_valid_lo_by_parity
  };
  logic iup_req_valid, iup_req_ready, iup_req_write, iup_resp_valid;
  logic [riscv_pkg::PhysAddrBits-1:0] iup_req_addr;
  logic [L1LineBytes*8-1:0] iup_req_wdata, iup_resp_rdata;
  logic [L1LineBytes-1:0] iup_req_wstrb;
  logic [LineIdBits-1:0] iup_req_id, iup_resp_id;
  logic walk_line_req_valid, walk_line_req_ready, walk_line_resp_valid;
  logic [riscv_pkg::PhysAddrBits-1:0] walk_line_req_addr;
  logic [LineIdBits-2:0] walk_line_req_id, walk_line_resp_id;
  logic [1:0] ptw_line_req_id;
  assign walk_line_req_id = (LineIdBits - 1)'(ptw_line_req_id);
  logic [L1LineBytes*8-1:0] walk_line_resp_rdata;
  logic [riscv_pkg::PhysAddrBits-1:0] data_memory_address;
  logic [riscv_pkg::MemDataBits-1:0] data_memory_write_data;
  logic [riscv_pkg::MemStrbBits-1:0] data_memory_cached_byte_write_enable;
  logic data_memory_cached_read_enable, data_memory_cached_read_sel;
  logic data_memory_cached_read_if_sel, data_memory_cached_read_if_clear;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] data_memory_cached_read_id, data_memory_cached_resp_id;
  logic data_memory_cached_read_no_merge;
  logic [riscv_pkg::MemDataBits-1:0] data_memory_cached_read_data, data_memory_cached_write_data;
  logic data_memory_cached_read_valid, data_memory_cached_read_ready;
  // RVY: the capability store's mark, high dword and tag to the L1D, and
  // the L1D's other dword and tag with a read.
  logic data_memory_cached_write_cap, data_memory_cached_write_ctag, data_memory_cached_read_ctag;
  logic [63:0] data_memory_cached_write_hi, data_memory_cached_read_hi;
  logic data_memory_cached_write_done, data_memory_cached_write_inflight;

  logic [riscv_pkg::XLEN-1:0] cpu_pc_xlen, cpu_data_mem_addr_xlen, cpu_uncached_addr_xlen;
  assign program_counter = cpu_pc_xlen;
  assign data_memory_address = cpu_data_mem_addr_xlen[riscv_pkg::PhysAddrBits-1:0];
  logic [riscv_pkg::PhysAddrBits-1:0] uncached_memory_address;
  assign uncached_memory_address = cpu_uncached_addr_xlen[riscv_pkg::PhysAddrBits-1:0];
  logic data_memory_cached_read_error, walk_line_resp_error, iup_resp_error;
  logic uncached_read_request_ready, uncached_read_enable, uncached_read_ready;
  logic uncached_read_valid, uncached_write_done, uncached_write_inflight;
  riscv_pkg::mem_size_e uncached_read_size, uncached_write_size;
  logic uncached_read_device;
  logic [63:0] uncached_read_data;
  logic [1:0] uncached_read_status, uncached_write_status;
  logic [7:0] uncached_write_strb;
  logic uncached_write_buffered, uncached_write_pbmt;
  logic coherent_store_pending;
  logic coherent_store_ready;
  logic coherent_twin_push;
  logic [riscv_pkg::PhysAddrBits-1:0] coherent_twin_push_addr;
  logic coherent_sc_pending;
  logic coherent_atomic_live;
  logic [7:0] coherent_block_valid;
  logic [7:0][7:0] coherent_block_word_mask;
  logic [7:0][riscv_pkg::XLEN-1:0] coherent_block_addr;
  logic coherent_cut_hold;
  logic coherent_sc_valid;
  logic coherent_sc_ready;
  logic [riscv_pkg::XLEN-1:0] coherent_sc_addr;
  logic [2:0] coherent_sc_size;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coherent_sc_tag;
  logic coherent_sc_result_valid;
  logic coherent_sc_result_ready;
  logic coherent_sc_success;
  logic coherent_sc_error;
  logic coherent_sc_write_done;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coherent_sc_write_tag;
  logic coherent_reservation_valid;
  logic [riscv_pkg::XLEN-1:0] coherent_reservation_addr;
  logic [2:0] coherent_reservation_size;
  logic [1:0] coherent_read_kind;
  logic [2:0] coherent_read_size;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coherent_read_tag;
  logic coherent_write_atomic;
  logic coherent_write_sc;
  logic coherent_write_zero, coherent_write_more, coherent_next_same;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] coherent_write_tag;
  logic coherent_atomic_protected;
  logic coherent_sc_commit;
  logic cut_admit, cut_admit_ready, cut_admit_clean, cut_inval, cut_inval_done, cut_release;
  logic [riscv_pkg::PhysAddrBits-1:0] cut_addr;
  logic [riscv_pkg::PhysAddrBits-1:0] cut_capture_addr;
  logic [7:0][riscv_pkg::PhysAddrBits-1:0] block_addr;
  for (genvar holder = 0; holder < 8; holder++)
    assign coherent_block_addr[holder] = riscv_pkg::XLEN'(block_addr[holder]);
  localparam longint unsigned CachedBase = riscv_pkg::DdrBase;
  localparam longint unsigned CachedSizeBytes = riscv_pkg::DdrCapacityBytes;
  // The cached window is the Normal DDR PMA region. L1D look-ahead stays in
  // the 4 KiB page of a demand access, so it needs page-aligned window ends.
  localparam bit StreamPrefetch = (CachedBase & 4095) == 0 &&
      ((CachedBase + CachedSizeBytes) & 4095) == 0;
  logic debug_go, debug_fetch_invalidate;
  logic [31:0] debug_go_addr;
  if (CACHE_NORMAL_MEMORY) begin : gen_debug_fetch_barrier
    debug_fetch_barrier barrier (
        .i_clk,
        .i_rst(rst_leaf[RstLeafBarrier]),
        .i_req_valid(i_dbg_go),
        .i_req_addr(i_dbg_go_addr),
        .i_go_taken(o_dbg_go_taken),
        .o_invalidate(debug_fetch_invalidate),
        .o_go_valid(debug_go),
        .o_go_addr(debug_go_addr)
    );
  end else begin : gen_debug_fetch_bypass
    assign debug_go = i_dbg_go;
    assign debug_go_addr = i_dbg_go_addr;
    assign debug_fetch_invalidate = 1'b0;
  end

`ifndef SYNTHESIS
`ifdef FORMAL
  wire check_reset_seen_q = 1'b1;
`else
  // Random-start initial clock edges can evaluate before reset is driven.
  logic check_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (rst_self) check_reset_seen_q <= 1'b1;
`endif
  always_ff @(posedge i_clk) begin
    if (check_reset_seen_q && !rst_self && o_dbg_go_taken) begin
      p_debug_go_uses_normal_memory :
      assert (riscv_pkg::pma_fetch_ok(
          riscv_pkg::XLEN'(debug_go_addr)
      ) && !riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'(debug_go_addr)
      ))
      else $error("frost_hart: debug GO target must be executable uncached Normal memory");
    end
  end
`endif

  // RVY: the capability-width uncached access, between the core and the
  // uncached adapter. With the read or write handoff
  // of the access: that it is capability-width, a store's upper dword and
  // the tag to store; with the read response: the upper dword and the tag.
  // The address is 16-byte aligned and inside the low block RAM: the core
  // faults every other uncached capability-width access before it reaches
  // here (the device windows refuse it).
  logic uncached_read_cap, uncached_write_cap, uncached_write_tag;
  logic [63:0] uncached_write_hi, uncached_read_hi;
  logic uncached_read_tag;

  // Zicbom requests from the store queue to the hart cache's requester.
  logic cmo_valid, cmo_ready, cmo_done;
  riscv_pkg::cmo_kind_e cmo_kind;
  logic [riscv_pkg::XLEN-1:0] cmo_addr;
  cpu_ooo #(
      .RESET_LEAVES(RESET_LEAVES),
      .RESET_ASYNC_SET(RESET_ASYNC_SET),
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .NORMAL_MEMORY_WRITER(NORMAL_MEMORY_WRITER),
      .CMO_HOME(ENABLE_CACHED_TIER != 0),
      .VARIABLE_UNCACHED(1'b1),
      .MMIO_ADDR(riscv_pkg::MmioWindowAddr),
      .CACHED_BASE(CachedBase),
      .CACHED_SIZE_BYTES(CachedSizeBytes),
      .CACHED_TIER_EN((ENABLE_CACHED_TIER != 0) && (CachedSizeBytes != 64'd0)),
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
      .F1_OWNER_BYPASS(1'b1)
  ) cpu_inst (
      .i_coherent_store_pending(coherent_store_pending),
      .i_coherent_store_ready(coherent_store_ready),
      .i_coherent_twin_push(coherent_twin_push),
      .i_coherent_twin_push_addr(riscv_pkg::XLEN'(coherent_twin_push_addr)),
      .i_coherent_sc_pending(coherent_sc_pending),
      .i_coherent_atomic_live(coherent_atomic_live),
      .i_coherent_block_valid(coherent_block_valid),
      .i_coherent_block_word_mask(coherent_block_word_mask),
      .i_coherent_block_addr(coherent_block_addr),
      .i_coherent_cut_hold(coherent_cut_hold),
      .o_coherent_sc_valid(coherent_sc_valid),
      .i_coherent_sc_ready(coherent_sc_ready),
      .o_coherent_sc_addr(coherent_sc_addr),
      .o_coherent_sc_size(coherent_sc_size),
      .o_coherent_sc_tag(coherent_sc_tag),
      .i_coherent_sc_result_valid(coherent_sc_result_valid),
      .o_coherent_sc_result_ready(coherent_sc_result_ready),
      .i_coherent_sc_success(coherent_sc_success),
      .i_coherent_sc_error(coherent_sc_error),
      .i_coherent_sc_write_done(coherent_sc_write_done),
      .i_coherent_sc_write_tag(coherent_sc_write_tag),
      .o_coherent_reservation_valid(coherent_reservation_valid),
      .o_coherent_reservation_addr(coherent_reservation_addr),
      .o_coherent_reservation_size(coherent_reservation_size),
      .o_coherent_read_kind(coherent_read_kind),
      .o_coherent_read_size(coherent_read_size),
      .o_coherent_read_tag(coherent_read_tag),
      .o_coherent_write_atomic(coherent_write_atomic),
      .o_coherent_write_sc(coherent_write_sc),
      .o_coherent_write_zero(coherent_write_zero),
      .o_cmo_valid(cmo_valid),
      .o_cmo_kind(cmo_kind),
      .o_cmo_addr(cmo_addr),
      .i_cmo_ready(cmo_ready),
      .i_cmo_done(cmo_done),
      .o_coherent_write_more(coherent_write_more),
      .o_coherent_next_same(coherent_next_same),
      .o_coherent_write_tag(coherent_write_tag),
      .o_coherent_atomic_protected(coherent_atomic_protected),
      .o_coherent_sc_commit(coherent_sc_commit),
      .i_clk,
      .i_boot_addr,
      .i_fatal_stop(i_fatal_stop),
      .i_rst(i_rst),
      .o_pc(cpu_pc_xlen),
      .i_instr(instruction),
      .i_instr_low_by_parity(bram_fetch_instr_by_parity),
      .i_instr_high(instruction_high),
      .i_instr_window_high(instruction_window_high),
      .i_instr_sideband(instruction_sideband),
      .i_instr_pc_metadata(instruction_pc_metadata),
      .i_instr_pc_metadata_by_provider_parity(fetch_pc_metadata_by_provider_parity),
      .i_pc_pairability_by_provider_parity(fetch_pc_pairability_by_provider_parity),
      .i_slot2_start_valid_lo_by_provider_parity(fetch_slot2_start_valid_lo_by_provider_parity),
      .i_instr_pc_metadata_served_high(instruction_pc_metadata_served_high),
      .i_instr_bank_sel_r(instruction_bank_sel_r),
      .i_served_word_low(instruction_served_word_low),
      .i_served_last_word_low(instruction_served_last_word_low),
      .i_served_prev_word_low(instruction_served_prev_word_low),
      .i_served_prev_word_valid_low(instruction_served_prev_word_valid_low),
      .i_served_word_high(instruction_served_word_high),
      .i_served_last_word_high(instruction_served_last_word_high),
      .i_served_prev_word_high(instruction_served_prev_word_high),
      .i_served_prev_word_valid_high(instruction_served_prev_word_valid_high),
      .i_instr_valid(instruction_valid),
      .i_instr_f1_bypass(instruction_f1_bypass),
      .i_instr_word1_ready(fetch_word1_ready[provider_q[1]]),
      .i_instr_fault0(instruction_fault0),
      .i_instr_fault0_page(instruction_fault0_page),
      .i_instr_fault1(instruction_fault1),
      .i_instr_fault1_page(instruction_fault1_page),
      .i_served_high(instruction_served_high),
      .o_fetch_replay_consume(fetch_replay_consume),
      .o_fetch_live_claim(fetch_live_claim),
      .o_f1_owner_wait(f1_owner_wait),
      .o_fetch_need_word1(fetch_need_word1),
      .o_fetch_pa0(fetch_pa0),
`ifdef FROST_RVY
      .o_fetch_pa0_cached(fetch_pa0_is_cached),
`endif
      .o_fetch_pa1(fetch_pa1),
      .o_fetch_pa_valid(fetch_pa_valid),
      .o_fetch_split_hint(fetch_split_hint),
      .o_fetch_fault0(fetch_fault0),
      .o_fetch_fault0_page(fetch_fault0_page),
      .o_fetch_fault1(fetch_fault1),
      .o_fetch_fault1_page(fetch_fault1_page),
      .o_fetch_line_after_ok(fetch_line_after_ok),
      .o_fetch_redirect(fetch_redirect),
      .o_fetch_cached_retarget(fetch_cached_retarget),
      .o_fetch_xret_retarget(fetch_xret_retarget),
      .o_pipeline_stall(pipeline_stall),
      .o_fence_i_sync_req(fence_i_sync_req),
      .i_fence_i_sync_done(fence_i_sync_done),
      .o_walk_line_req_valid(walk_line_req_valid),
      .i_walk_line_req_ready(walk_line_req_ready),
      .o_walk_line_req_addr(walk_line_req_addr),
      .o_walk_line_req_id(ptw_line_req_id),
      .i_walk_line_resp_valid(walk_line_resp_valid),
      .i_walk_line_resp_error(walk_line_resp_error),
      .i_walk_line_resp_id(walk_line_resp_id[1:0]),
      .i_walk_line_resp_rdata(walk_line_resp_rdata),
      .o_ma_line_req_valid(line_req_valid),
      .i_ma_line_req_ready(line_req_ready),
      .o_ma_line_req_write(line_req_write),
      .o_ma_line_req_addr(line_req_addr),
      .o_ma_line_req_data(line_req_wdata),
      .o_ma_line_req_mask(line_req_wstrb),
      .o_ma_line_req_id(line_req_id),
      .i_ma_line_resp_valid(line_resp_valid),
      .i_ma_line_resp_id(line_resp_id),
      .i_ma_line_resp_data(line_resp_rdata),
      .i_ma_line_resp_error(line_resp_error),
      .o_ma_fatal(ma_fatal),
      .o_ma_fatal_addr(ma_fatal_addr),
      .o_fence_i_flush(fence_i_flush),
      .o_data_mem_addr(cpu_data_mem_addr_xlen),
      .o_data_mem_wr_data(data_memory_write_data),
      .o_data_mem_per_byte_wr_en(),
      .o_data_mem_bram_byte_wr_en(),
      .o_data_mem_read_enable(),
      // Cached tier ports (high-address region).
      .o_data_mem_cached_byte_wr_en(data_memory_cached_byte_write_enable),
      .o_data_mem_cached_wr_data(data_memory_cached_write_data),
      .o_data_mem_cached_wr_cap(data_memory_cached_write_cap),
      .o_data_mem_cached_wr_hi(data_memory_cached_write_hi),
      .o_data_mem_cached_wr_ctag(data_memory_cached_write_ctag),
      .o_data_mem_cached_read_enable(data_memory_cached_read_enable),
      .o_data_mem_cached_read_sel(data_memory_cached_read_sel),
      .o_data_mem_cached_read_if_sel(data_memory_cached_read_if_sel),
      .o_data_mem_cached_read_if_clear(data_memory_cached_read_if_clear),
      .o_data_mem_cached_read_id(data_memory_cached_read_id),
      .o_data_mem_cached_read_no_merge(data_memory_cached_read_no_merge),
      .i_cached_read_data(data_memory_cached_read_data),
      .i_cached_read_hi(data_memory_cached_read_hi),
      .i_cached_read_ctag(data_memory_cached_read_ctag),
      .i_cached_read_id(data_memory_cached_resp_id),
      .i_cached_read_valid(data_memory_cached_read_valid),
      .i_cached_read_error(data_memory_cached_read_error),
      .o_cached_read_ready(data_memory_cached_read_ready),
      .i_cached_write_done(data_memory_cached_write_done),
      .i_cached_write_inflight(data_memory_cached_write_inflight),
      .i_uncached_read_request_ready(uncached_read_request_ready),
      .o_uncached_addr(cpu_uncached_addr_xlen),
      .o_uncached_read_enable(uncached_read_enable),
      .o_uncached_read_size(uncached_read_size),
      .o_uncached_read_device(uncached_read_device),
      .i_uncached_read_valid(uncached_read_valid),
      .o_uncached_read_ready(uncached_read_ready),
      .i_uncached_read_data(uncached_read_data),
      .i_uncached_read_status(uncached_read_status),
      .i_uncached_read_hi(uncached_read_hi),
      .i_uncached_read_ctag(uncached_read_tag),
      .o_uncached_read_cap(uncached_read_cap),
      .o_uncached_write_cap(uncached_write_cap),
      .o_uncached_write_hi(uncached_write_hi),
      .o_uncached_write_ctag(uncached_write_tag),
      .o_uncached_write_byte_en(uncached_write_strb),
      .o_uncached_write_size(uncached_write_size),
      .o_uncached_write_buffered(uncached_write_buffered),
      .o_uncached_write_pbmt(uncached_write_pbmt),
      .i_uncached_write_done(uncached_write_done),
      .i_uncached_write_status(uncached_write_status),
      .i_uncached_write_inflight(uncached_write_inflight),
      // DMA coherence handshake
      .i_coh_admit_valid(cut_admit),
      .i_coh_admit_slot('0),
      .i_coh_admit_addr(riscv_pkg::XLEN'(cut_addr)),
      .i_coh_cut_capture_addr(riscv_pkg::XLEN'(cut_capture_addr)),
      .o_coh_admit_ready(cut_admit_ready),
      .o_coh_admit_clean(cut_admit_clean),
      .i_coh_inval_valid(cut_inval),
      .i_coh_inval_slot('0),
      .o_coh_inval_done(cut_inval_done),
      .i_coh_release_valid(cut_release),
      .i_coh_release_slot('0),
      .i_cache_perf_events(i_cache_perf_events),
      .o_mmio_read_pulse(),
      .o_mmio_load_addr(),
      .o_mmio_load_valid(),
      .o_mmio_fifo0_read_pulse(),
      .o_mmio_fifo1_read_pulse(),
      .o_mmio_uart_rx_ready_pulse(),
      .i_data_mem_rd_data('0),
      .o_rst_done(o_rst_done),
      .o_vld(o_commit_valid),
      .o_pc_vld(),
      // Interrupt and timer interface
      .i_interrupts(i_interrupts),
      .i_seip_line(i_seip),
      .i_msi_valid,
      .i_msi_level,
      .i_msi_id,

      .i_mtime(i_mtime),
      .o_debug_irq_status(o_debug_irq_status),
      .o_debug_commit_pc(o_debug_commit_pc),
      .o_debug_commit_2_pc(o_debug_commit_2_pc),
      .o_debug_commit_valid(o_debug_commit_valid),
      // Branch prediction enabled by default in production. TestRIG
      // instruction injection requires fetch to stay on the sequential path
      // between redirects (hw/sim/frost_rvfi_dii.sv).
      .i_disable_branch_prediction(i_disable_branch_prediction),

      // Debug module interface
      .i_dbg_haltreq(i_dbg_haltreq),
      .i_dbg_go(debug_go),
      .i_dbg_go_addr(debug_go_addr),
      .i_dbg_data(i_dbg_data),
      .o_dbg_data_we(o_dbg_data_we),
      .o_dbg_data_wdata(o_dbg_data_wdata),
      .o_debug_mode(o_debug_mode),
      .o_dbg_parked(o_dbg_parked),
      .o_dbg_cmd_err(o_dbg_cmd_err),
      .o_dbg_go_taken(o_dbg_go_taken),
      .o_dbg_bram_store(),
      .o_dbg_bram_store_addr(),
      .o_dbg_bram_store_strb()
  );
  logic [1:0][63:0] fetch_instr;
  logic [1:0][riscv_pkg::ImemFetchSidebandWidth-1:0] fetch_sideband;
  logic [1:0][7:0] fetch_metadata;
  logic [1:0][3:0] fetch_pairability;
  logic [1:0][1:0] fetch_slot2_valid;
  logic [1:0] fetch_bank, fetch_valid;
  // Fetch stops one edge after the tile's sticky fatal indication. Keep
  // separate local copies for delivery and the two providers; retirement
  // and data-side requests still use the original fatal controls.
  (* dont_touch = "true" *) logic [2:0] fetch_fatal_q;
  always_ff @(posedge i_clk) begin
    if (rst_self) fetch_fatal_q <= '0;
    else fetch_fatal_q <= {3{i_fatal_error}};
  end
  logic [1:0][riscv_pkg::XLEN-3:0] served_word, served_last, served_prev;
  logic [1:0] served_prev_valid, served_fault0, served_fault1, served_page0, served_page1;
  // Register the exact owner change for the reload. Distinct split words
  // with the same owners are on different pages. Only the IMMU primary is
  // ever split, so changing windows passes through a single owner. Bare has
  // at most one boundary per direction. Stop F0 on the transition itself
  // (instruction_valid needs the live owner); otherwise the registered
  // reload would sample the following PC and discard the request F0 just
  // launched. During the reload, suppress any held response from the
  // previous ask. An F1 window launched under a single owner keeps that
  // owner and retires on its reply (instruction_f1_bypass); see
  // frost_fetch_owner.
  logic [1:0] provider_ctl_q, provider_btb_q;
  logic split_retarget_q;
  frost_fetch_owner u_fetch_owner (
      .i_clk,
      .i_rst(rst_self),
      .i_provider_sel(provider_sel),
      .i_split_hint(fetch_split_hint),
      .i_fetch_valid(fetch_valid),
      .i_fatal(fetch_fatal_q[0]),
      .i_f1_owner_wait(f1_owner_wait),
      .o_provider_q(provider_q),
      .o_provider_ctl_q(provider_ctl_q),
      .o_provider_btb_q(provider_btb_q),
      .o_split_retarget_q(split_retarget_q),
      .o_instruction_valid(instruction_valid),
      .o_f1_bypass(instruction_f1_bypass)
  );
  for (genvar bit_index = 0; bit_index < 64; bit_index++) begin : gen_instruction_select
    localparam int Word = bit_index / 32;
    if ((bit_index % 16) < 2) begin : gen_length
      assign instruction[bit_index] = fetch_instr[provider_ctl_q[Word]][bit_index];
    end else if ((bit_index % 16) <= 6 || (bit_index % 16) >= 13) begin : gen_opcode
      assign instruction[bit_index] = fetch_instr[provider_btb_q[Word]][bit_index];
    end else begin : gen_payload
      assign instruction[bit_index] = fetch_instr[provider_q[Word]][bit_index];
    end
  end
  assign instruction_high = fetch_instr[1];
  assign instruction_window_high = provider_q[0];
  for (
      genvar bit_index = 0; bit_index < riscv_pkg::ImemFetchSidebandWidth; bit_index++
  ) begin : gen_sideband_select
    localparam int Word = bit_index / riscv_pkg::ImemSidebandWidth;
    localparam int WordBit = bit_index % riscv_pkg::ImemSidebandWidth;
    if (WordBit == riscv_pkg::ImemSbAllowsSlot2AfterLo ||
        WordBit == riscv_pkg::ImemSbAllowsSlot2AfterHi ||
        WordBit == riscv_pkg::ImemSbSlot2StartValidLo ||
        WordBit == riscv_pkg::ImemSbSlot2StartValidHi ||
        WordBit == riscv_pkg::ImemSbIsControlLo ||
        WordBit == riscv_pkg::ImemSbIsControlHi ||
        WordBit == riscv_pkg::ImemSbCondBranchLo ||
        WordBit == riscv_pkg::ImemSbCondBranchHi ||
        WordBit == riscv_pkg::ImemSbSlot2StartNonctrlLo ||
        WordBit == riscv_pkg::ImemSbSlot2StartNonctrlHi) begin : gen_drain
      assign instruction_sideband[bit_index] = fetch_sideband[provider_ctl_q[Word]][bit_index];
    end else if (WordBit == riscv_pkg::ImemSbIsCompressedLo ||
                 WordBit == riscv_pkg::ImemSbIsCompressedHi ||
                 WordBit == riscv_pkg::ImemSbIsIndirectLo ||
                 WordBit == riscv_pkg::ImemSbIsIndirectHi) begin : gen_validation
      assign instruction_sideband[bit_index] = fetch_sideband[provider_btb_q[Word]][bit_index];
    end else begin : gen_payload
      assign instruction_sideband[bit_index] = fetch_sideband[provider_q[Word]][bit_index];
    end
  end
  assign instruction_pc_metadata = {
    instruction_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableNativeHi],
    instruction_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableCompressedHi],
    instruction_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedHi],
    instruction_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedLo],
    instruction_sideband[riscv_pkg::ImemSbPairableNativeHi],
    instruction_sideband[riscv_pkg::ImemSbPairableCompressedHi],
    instruction_sideband[riscv_pkg::ImemSbIsCompressedHi],
    instruction_sideband[riscv_pkg::ImemSbIsCompressedLo]
  };
  assign bram_fetch_instr_by_parity = fetch_bank[0] ?
      {fetch_instr[0][31:0], fetch_instr[0][63:32]} : fetch_instr[0];
  assign {high_fetch_pc_metadata_by_parity, bram_fetch_pc_metadata_by_parity} = fetch_metadata;
  assign {high_fetch_pc_pairability_by_parity, bram_fetch_pc_pairability_by_parity} =
      fetch_pairability;
  assign {high_fetch_slot2_start_valid_lo_by_parity, bram_fetch_slot2_start_valid_lo_by_parity} =
      fetch_slot2_valid;
  assign instruction_bank_sel_r = fetch_bank[provider_q[0]];
  assign instruction_pc_metadata_served_high = provider_q[0];
  assign instruction_served_high = provider_q[0];
  assign {instruction_served_word_high, instruction_served_word_low} = served_word;
  assign {instruction_served_last_word_high, instruction_served_last_word_low} = served_last;
  assign {instruction_served_prev_word_high, instruction_served_prev_word_low} = served_prev;
  assign {instruction_served_prev_word_valid_high, instruction_served_prev_word_valid_low} =
      served_prev_valid;
  assign instruction_fault0 = served_fault0[provider_ctl_q[0]];
  assign instruction_fault1 = served_fault1[provider_ctl_q[1]];
  assign instruction_fault0_page = served_page0[provider_q[0]];
  assign instruction_fault1_page = served_page1[provider_q[1]];
  // The strict uncached provider handles registered retargets locally.
  wire normal_fetch_invalidate = fence_i_flush || debug_fetch_invalidate;
  fetch_provider #(
      .LINE_BYTES(NormalFetchBytes),
      .LINE_ID_BITS(1),
      .VICTIM_LINES(CACHE_NORMAL_MEMORY ? NORMAL_FETCH_LINES : 0),
      .DIRECT_LOOKUP(CACHE_NORMAL_MEMORY),
      .ENABLE_RESPONSE_ERRORS(1'b1),
      .PAIRED_PROVIDER(1'b1),
      .CACHED_PROVIDER(1'b0)
  ) uncached_fetch (
      .i_clk,
      .i_rst(rst_leaf[RstLeafUncachedFetch]),
      .i_pc(program_counter),
      .i_pa0(fetch_pa0),
      .i_pa1(fetch_pa1),
      .i_pa_valid(fetch_pa_valid),
      .i_need_word1(fetch_need_word1),
      .i_fault0(fetch_fault0),
      .i_fault0_page(fetch_fault0_page),
      .i_fault1(fetch_fault1),
      .i_fault1_page(fetch_fault1_page),
      .i_line_after_ok(CACHE_NORMAL_MEMORY && fetch_line_after_ok),
      .i_retarget(fetch_cached_retarget || split_retarget_q),
      .i_xret_retarget(1'b0),
      .i_fetch_replay_consume(fetch_replay_consume),
      .i_pipeline_stall(pipeline_stall || fetch_fatal_q[1]),
      .o_instr(fetch_instr[0]),
      .o_instr_sideband(fetch_sideband[0]),
      .o_pc_metadata_by_parity(fetch_metadata[0]),
      .o_pc_pairability_by_parity(fetch_pairability[0]),
      .o_slot2_start_valid_lo_by_parity(fetch_slot2_valid[0]),
      .o_instr_bank_sel_r(fetch_bank[0]),
      .o_served_word(served_word[0]),
      .o_served_last_word(served_last[0]),
      .o_served_prev_word(served_prev[0]),
      .o_served_prev_word_valid(served_prev_valid[0]),
      .o_served_fault0(served_fault0[0]),
      .o_served_fault0_page(served_page0[0]),
      .o_served_fault1(served_fault1[0]),
      .o_served_fault1_page(served_page1[0]),
      .o_instr_word1_ready(fetch_word1_ready[0]),
      .o_instr_valid(fetch_valid[0]),
      .o_instr_valid_next(),
      .i_invalidate(normal_fetch_invalidate),
      .i_l1i_miss_outstanding(1'b0),
      .o_perf_miss_stall(),
      .o_line_req_valid(o_fetch_req_valid),
      .i_line_req_ready(i_fetch_req_ready),
      .o_line_req_write(),
      .o_line_req_addr(o_fetch_req_addr),
      .o_line_req_wdata(),
      .o_line_req_wstrb(),
      .o_line_req_id(o_fetch_req_id),
      .i_line_resp_valid(i_fetch_resp_valid),
      .i_line_resp_error(i_fetch_resp_error),
      .i_line_resp_id(i_fetch_resp_id),
      .i_line_resp_rdata(i_fetch_resp_data)
  );
  fetch_provider #(
      .LINE_BYTES(32),
      .LINE_ID_BITS(4),
      .VICTIM_LINES(64),
      .DIRECT_LOOKUP(1'b1),
      .ENABLE_RESPONSE_ERRORS(1'b1),
      .PAIRED_PROVIDER(1'b1),
      .CACHED_PROVIDER(1'b1)
  ) cached_fetch (
      .i_clk,
      .i_rst(rst_leaf[RstLeafCachedFetch]),
      .i_pc(program_counter),
      .i_pa0(fetch_pa0),
      .i_pa1(fetch_pa1),
      .i_pa_valid(fetch_pa_valid),
      .i_need_word1(fetch_need_word1),
      .i_fault0(fetch_fault0),
      .i_fault0_page(fetch_fault0_page),
      .i_fault1(fetch_fault1),
      .i_fault1_page(fetch_fault1_page),
      .i_line_after_ok(fetch_line_after_ok),
      .i_retarget(fetch_cached_retarget || split_retarget_q),
      .i_xret_retarget(fetch_xret_retarget),
      .i_fetch_replay_consume(fetch_replay_consume),
      .i_pipeline_stall(pipeline_stall || fetch_fatal_q[2]),
      .o_instr(fetch_instr[1]),
      .o_instr_sideband(fetch_sideband[1]),
      .o_pc_metadata_by_parity(fetch_metadata[1]),
      .o_pc_pairability_by_parity(fetch_pairability[1]),
      .o_slot2_start_valid_lo_by_parity(fetch_slot2_valid[1]),
      .o_instr_bank_sel_r(fetch_bank[1]),
      .o_served_word(served_word[1]),
      .o_served_last_word(served_last[1]),
      .o_served_prev_word(served_prev[1]),
      .o_served_prev_word_valid(served_prev_valid[1]),
      .o_served_fault0(served_fault0[1]),
      .o_served_fault0_page(served_page0[1]),
      .o_served_fault1(served_fault1[1]),
      .o_served_fault1_page(served_page1[1]),
      .o_instr_word1_ready(fetch_word1_ready[1]),
      .o_instr_valid(fetch_valid[1]),
      .o_instr_valid_next(),
      .i_invalidate(fence_i_flush),
      .i_l1i_miss_outstanding(|o_l1i_perf_events.miss_outstanding),
      .o_perf_miss_stall(o_l1i_fetch_miss_stall),
      .o_line_req_valid(iup_req_valid),
      .i_line_req_ready(iup_req_ready),
      .o_line_req_write(iup_req_write),
      .o_line_req_addr(iup_req_addr),
      .o_line_req_wdata(iup_req_wdata),
      .o_line_req_wstrb(iup_req_wstrb),
      .o_line_req_id(iup_req_id),
      .i_line_resp_valid(iup_resp_valid),
      .i_line_resp_error(iup_resp_error),
      .i_line_resp_id(iup_resp_id),
      .i_line_resp_rdata(iup_resp_rdata)
  );

  if (ENABLE_CACHED_TIER != 0) begin : gen_coherent_tier
    coherent_hart_cache #(
        .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
        .CACHE_BYTES(L1_CACHE_BYTES),
        .WAYS(L1D_WAYS),
        .TAG_BITS(riscv_pkg::ReorderBufferTagWidth),
        .L1I_CACHE_BYTES(L1I_CACHE_BYTES),
        .L1I_WAYS(L1I_WAYS),
        .L1D_MISSES(L1D_NUM_MSHR),
        .HOME_CACHE_BYTES(L2_CACHE_BYTES),
        .HOME_WAYS(L2_WAYS),
        .HOME_LINE_BYTES(DATA_BYTES),
        .L1D_STREAM_PREFETCH(StreamPrefetch),
        .SIM_FAST_MAINT(SIM_FAST_MAINT),
        .WITHDRAW_ABSORBED_W(WITHDRAW_ABSORBED_W)
    ) hart_cache (
        .i_clk(i_clk),
        .i_rst(rst_leaf[RstLeafHartCache]),
        .i_fatal_stop(i_fatal_stop),
        .i_read_valid(data_memory_cached_read_enable),
        .i_read_id(data_memory_cached_read_id),
        .i_read_kind(coherent_read_kind),
        .i_read_size(coherent_read_size),
        .i_read_tag(coherent_read_tag),
        .i_address(data_memory_address),
        .o_read_valid(data_memory_cached_read_valid),
        .i_read_ready(data_memory_cached_read_ready),
        .o_read_id(data_memory_cached_resp_id),
        .o_read_data(data_memory_cached_read_data),
        // RVY: a read returns its granule's other dword and tag, and a
        // capability store (SY) writes its granule with its tag; every
        // other cached store is a data store and clears the tags it covers.
        .o_read_hi(data_memory_cached_read_hi),
        .o_read_ctag(data_memory_cached_read_ctag),
        .o_read_error(data_memory_cached_read_error),
        .i_write_mask(data_memory_cached_byte_write_enable),
        .i_write_data(data_memory_cached_write_data),
        .i_write_cap(data_memory_cached_write_cap),
        .i_write_hi(data_memory_cached_write_hi),
        .i_write_ctag(data_memory_cached_write_ctag),
        .i_write_atomic(coherent_write_atomic),
        .i_write_sc(coherent_write_sc),
        .i_write_zero(coherent_write_zero),
        .i_cmo_valid(cmo_valid),
        .o_cmo_ready(cmo_ready),
        .i_cmo_kind(cmo_kind),
        .i_cmo_addr(cmo_addr[riscv_pkg::PhysAddrBits-1:0]),
        .o_cmo_done(cmo_done),
        .i_write_more(coherent_write_more),
        .i_next_same(coherent_next_same),
        .i_write_tag(coherent_write_tag),
        .o_write_done(data_memory_cached_write_done),
        .o_write_inflight(data_memory_cached_write_inflight),
        .o_store_ready(coherent_store_ready),
        .o_twin_push(coherent_twin_push),
        .o_twin_push_addr(coherent_twin_push_addr),
        .o_pending_store(coherent_store_pending),
        .o_sc_write_pending(coherent_sc_pending),
        .o_atomic_live(coherent_atomic_live),
        .o_block_valid(coherent_block_valid),
        .o_block_addr(block_addr),
        .o_block_word_mask(coherent_block_word_mask),
        .i_atomic_protected(coherent_atomic_protected),
        .i_sc_valid(coherent_sc_valid),
        .o_sc_ready(coherent_sc_ready),
        .i_sc_address(coherent_sc_addr[riscv_pkg::PhysAddrBits-1:0]),
        .i_sc_size(coherent_sc_size),
        .i_sc_tag(coherent_sc_tag),
        .i_sc_commit(coherent_sc_commit),
        .o_sc_result_valid(coherent_sc_result_valid),
        .i_sc_result_ready(coherent_sc_result_ready),
        .o_sc_success(coherent_sc_success),
        .o_sc_error(coherent_sc_error),
        .o_sc_write_done(coherent_sc_write_done),
        .o_sc_write_tag(coherent_sc_write_tag),
        .i_reservation_valid(coherent_reservation_valid),
        .i_reservation_addr(coherent_reservation_addr[riscv_pkg::PhysAddrBits-1:0]),
        .i_reservation_size(coherent_reservation_size),
        .o_cut_hold(coherent_cut_hold),
        .o_cut_admit_valid(cut_admit),
        .i_cut_admit_ready(cut_admit_ready),
        .i_cut_admit_clean(cut_admit_clean),
        .o_cut_address(cut_addr),
        .o_cut_capture_address(cut_capture_addr),
        .o_cut_inval_valid(cut_inval),
        .i_cut_inval_done(cut_inval_done),
        .o_cut_release(cut_release),
        .o_d_valid(o_coherent_d_valid),
        .i_d_ready(i_coherent_d_ready),
        .o_d(o_coherent_d),
        .i_p_valid(i_coherent_p_valid),
        .o_p_ready(o_coherent_p_ready),
        .i_p(i_coherent_p),
        .o_r_valid(o_coherent_r_valid),
        .i_r_ready(i_coherent_r_ready),
        .o_r(o_coherent_r),
        .o_r_key(o_coherent_r_key),
        .o_w_valid(o_coherent_w_valid),
        .i_w_ready(i_coherent_w_ready),
        .o_w(o_coherent_w),
        .i_wa_valid(i_coherent_wa_valid),
        .o_wa_ready(o_coherent_wa_ready),
        .i_wa(i_coherent_wa),
        .i_g_valid(i_coherent_g_valid),
        .o_g_ready(o_coherent_g_ready),
        .i_g(i_coherent_g),
        .o_c_valid(o_coherent_c_valid),
        .i_c_ready(i_coherent_c_ready),
        .o_c(o_coherent_c),
        .i_u_valid(i_coherent_u_valid),
        .o_u_ready(o_coherent_u_ready),
        .i_u(i_coherent_u),
        .i_iup_req_valid(iup_req_valid),
        .o_iup_req_ready(iup_req_ready),
        .i_iup_req_addr(iup_req_addr),
        .i_iup_req_id(iup_req_id),
        .o_iup_resp_valid(iup_resp_valid),
        .o_iup_resp_id(iup_resp_id),
        .o_iup_resp_data(iup_resp_rdata),
        .o_iup_resp_error(iup_resp_error),
        .i_walk_req_valid(walk_line_req_valid),
        .o_walk_req_ready(walk_line_req_ready),
        .i_walk_req_addr(walk_line_req_addr),
        .i_walk_req_id(walk_line_req_id),
        .o_walk_resp_valid(walk_line_resp_valid),
        .o_walk_resp_id(walk_line_resp_id),
        .o_walk_resp_data(walk_line_resp_rdata),
        .o_walk_resp_error(walk_line_resp_error),
        .i_fence_sync(fence_i_sync_req),
        .i_imem_sync_done,
        .o_fence_done(fence_i_sync_done),
        .o_l1i_perf_events(o_l1i_perf_events),
        .o_l1d_perf_events(o_l1d_perf_events),
        .o_l1d_probe_filter_events(),
        .o_fatal(hart_cache_fatal),
        .o_fatal_addr(hart_cache_fatal_addr)
    );
  end else begin : gen_no_cached_tier
    // Without the hierarchy the store queue completes every CMO itself.
    assign cmo_ready = 1'b0;
    assign cmo_done = 1'b0;
    assign hart_cache_fatal = 1'b0;
    assign hart_cache_fatal_addr = '0;
    assign o_l1d_perf_events = '0;
    assign o_l1i_perf_events = '0;
    assign iup_req_ready = 1'b0;
    assign iup_resp_valid = 1'b0;
    assign iup_resp_error = 1'b0;
    assign iup_resp_id = '0;
    assign iup_resp_rdata = '0;
    assign walk_line_req_ready = 1'b0;
    assign walk_line_resp_valid = 1'b0;
    assign walk_line_resp_error = 1'b0;
    assign walk_line_resp_id = '0;
    assign walk_line_resp_rdata = '0;
    assign fence_i_sync_done = fence_i_sync_req && i_imem_sync_done;
    // The LQ faults a scalar DDR read before launch. Cached writes
    // still complete locally without storing data.
    assign data_memory_cached_resp_id = '0;
    assign data_memory_cached_read_valid = 1'b0;
    assign data_memory_cached_read_error = 1'b0;
    assign data_memory_cached_read_data = '0;
    assign data_memory_cached_read_hi = '0;
    assign data_memory_cached_read_ctag = 1'b0;
    assign data_memory_cached_write_inflight = 1'b0;
    logic unused_cached_read;
    assign unused_cached_read = ^{
      data_memory_cached_read_sel, data_memory_cached_read_if_sel, data_memory_cached_read_if_clear,
      data_memory_cached_read_id, data_memory_cached_read_no_merge, data_memory_cached_read_ready
    };
    always_ff @(posedge i_clk) begin
      if (rst_self) data_memory_cached_write_done <= 1'b0;
      else begin
        data_memory_cached_write_done <= |data_memory_cached_byte_write_enable;
`ifndef SYNTHESIS
        if (check_reset_seen_q) begin
          p_no_cached_read : assert (!data_memory_cached_read_enable);
        end
`endif
      end
    end
  end

  // The hart's line client: sector reads and masked sector writes with the
  // home's DMA-style service (probe, dirty merge, masked update), under the
  // hart's own source and port class 3. The misaligned-access engine
  // (MISALIGNED_HW, IDs 0..1) and vector memory unit (VECTOR, IDs 2..7) in
  // cpu_ooo issue its requests; otherwise it stays idle.
  // Its request signals are declared with the cpu_ooo port map above.
  // A failed engine or vector memory sector response joins the cache's fatal report.
  assign o_cache_fatal = hart_cache_fatal || ma_fatal;
  assign o_cache_fatal_addr = hart_cache_fatal ? hart_cache_fatal_addr : ma_fatal_addr;
  // The engine's sector requests need the cached tier's line client.
  if (MISALIGNED_HW && ENABLE_CACHED_TIER == 0) begin : gen_misaligned_needs_cache
    initial $fatal(1, "frost_hart: MISALIGNED_HW needs ENABLE_CACHED_TIER");
  end
  if (ENABLE_CACHED_TIER != 0) begin : gen_line_client
    coherence_dma_ingress #(
        .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
        .SOURCE(2'd0),
        .PORT_CLASS(2'd3),
        .SLOTS(LINE_CLIENT_IDS)
    ) line_client (
        .i_clk,
        .i_rst(rst_leaf[RstLeafLineClient]),
        .i_fatal_stop(i_fatal_stop),
        .i_req_valid(line_req_valid),
        .o_req_ready(line_req_ready),
        .i_req_write(line_req_write),
        .i_req_addr(line_req_addr),
        .i_req_data(line_req_wdata),
        .i_req_mask(line_req_wstrb),
        .i_req_id(line_req_id),
        .i_req_non_alloc(1'b0),
        // RVY: misaligned and vector stores are data stores; every granule
        // they write takes tag 0.
        .i_req_wctag(2'b00),
        .o_resp_valid(line_resp_valid),
        .o_resp_data(line_resp_rdata),
        .o_resp_id(line_resp_id),
        .o_resp_error(line_resp_error),
        .o_d_valid(o_line_d_valid),
        .i_d_ready(i_line_d_ready),
        .o_d(o_line_d),
        .i_g_valid(i_line_g_valid),
        .o_g_ready(line_g_ready),
        .i_g(i_line_g),
        .o_c_valid(o_line_c_valid),
        .i_c_ready(i_line_c_ready),
        .o_c(o_line_c),
        .i_u_valid(i_line_u_valid),
        .o_u_ready(line_u_ready),
        .i_u(i_line_u),
        // RVY: this client carries vector and misaligned accesses, which are data only,
        // so a response tag has no reader.
        .o_resp_ctag()
    );
  end else begin : gen_no_line_client
    assign line_req_ready = 1'b0;
    assign line_resp_valid = 1'b0;
    assign line_resp_rdata = '0;
    assign line_resp_id = '0;
    assign line_resp_error = 1'b0;
    assign line_g_ready = 1'b1;
    assign line_u_ready = 1'b1;
    assign o_line_d_valid = 1'b0;
    assign o_line_d = '0;
    assign o_line_c_valid = 1'b0;
    assign o_line_c = '0;
  end
  // Home transaction capacity is checked against NUM_HARTS and L2_NUM_MSHR
  // in coherence_home_endpoint; this hart checks its line-client identities.
  if (LINE_CLIENT_IDS < 2 || LINE_CLIENT_IDS > coherence_pkg::HartLineIds ||
      coherence_pkg::HartLineIds > (1 << LineIdBits) ||
      (LINE_CLIENT_IDS & (LINE_CLIENT_IDS - 1)) != 0) begin : gen_invalid_line_client
    initial
      $fatal(
          1,
          "frost_hart: LINE_CLIENT_IDS must be a power of two in [2, HartLineIds]; HartLineIds must be <= 2**LineIdBits"
      );
  end else if (VECTOR && LINE_CLIENT_IDS < 8) begin : gen_invalid_vector_line_client
    initial
      $fatal(1, "frost_hart: VECTOR=1 requires LINE_CLIENT_IDS >= 8 to cover IDs 0 through 7");
  end
`ifndef SYNTHESIS
  // G and U cross on always-taken links: the client must match every one.
  logic line_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (rst_self) line_reset_seen_q <= 1'b1;
    if (line_reset_seen_q && !rst_self && !i_fatal_stop) begin
      if (i_line_g_valid) p_line_g_taken : assert (line_g_ready);
      if (i_line_u_valid) p_line_u_taken : assert (line_u_ready);
      if (line_req_valid) p_line_id_legal : assert (int'(line_req_id) < LINE_CLIENT_IDS);
    end
  end
`endif

  if (ENABLE_CACHED_TIER == 0) begin : gen_no_coherent_channels
    assign o_coherent_d_valid = '0;
    assign o_coherent_d = '0;
    assign o_coherent_p_ready = '0;
    assign o_coherent_r_valid = '0;
    assign o_coherent_r = '0;
    assign o_coherent_r_key = '0;
    assign o_coherent_w_valid = '0;
    assign o_coherent_w = '0;
    assign o_coherent_wa_ready = '0;
    assign o_coherent_g_ready = '0;
    assign o_coherent_c_valid = '0;
    assign o_coherent_c = '0;
    assign o_coherent_u_ready = '0;
    assign coherent_store_pending = '0;
    assign coherent_store_ready = 1;
    assign coherent_twin_push = '0;
    assign coherent_twin_push_addr = '0;
    assign coherent_sc_pending = '0;
    assign coherent_atomic_live = '0;
    assign coherent_block_valid = '0;
    assign coherent_block_word_mask = '1;
    assign coherent_cut_hold = '0;
    assign coherent_sc_ready = '0;
    assign coherent_sc_result_valid = '0;
    assign coherent_sc_success = '0;
    assign coherent_sc_error = '0;
    assign coherent_sc_write_done = '0;
    assign coherent_sc_write_tag = '0;
    assign block_addr = '0;
    assign cut_admit = '0;
    assign cut_inval = '0;
    assign cut_release = '0;
    assign cut_addr = '0;
    assign cut_capture_addr = '0;
  end

  cpu_uncached_adapter #(
      .CACHE_NORMAL_MEMORY(CACHE_NORMAL_MEMORY),
      .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
      .DATA_BYTES(DATA_BYTES),
      .DATA_PROT(DATA_PROT)
  ) uncached_adapter (
      .o_fatal_error(o_uncached_fatal),
      .o_fatal_addr(o_uncached_fatal_addr),
      .i_clk,
      .i_rst(rst_leaf[RstLeafUncachedAdapter]),
      .i_read_enable(uncached_read_enable && !i_fatal_error),
      .o_read_ready(uncached_read_request_ready),
      .i_read_addr(uncached_memory_address),
      .i_read_size(uncached_read_size),
      .i_read_device(uncached_read_device),
      .o_read_valid(uncached_read_valid),
      .i_read_resp_ready(uncached_read_ready),
      .o_read_data(uncached_read_data),
      .o_read_status(uncached_read_status),
      // The adapter stops taking writes on its own failure, a cycle ahead of the
      // latched flag.
      .i_write_enable((|uncached_write_strb) && !i_fatal_error && !o_uncached_fatal),
      .o_write_ready(),
      .i_write_addr(uncached_memory_address),
      .i_write_size(uncached_write_size),
      .i_write_buffered(uncached_write_buffered),
      .i_write_device(!riscv_pkg::pma_memory_ok(cpu_uncached_addr_xlen) || uncached_write_pbmt),
      .i_write_data(data_memory_write_data),
      .i_write_strb(uncached_write_strb),
      .o_write_done(uncached_write_done),
      .o_write_status(uncached_write_status),
      .o_write_inflight(uncached_write_inflight),
      .o_idle(),
      .o_req_valid(o_data_req_valid),
      .i_req_ready(i_data_req_ready),
      .o_req_write(o_data_req_write),
      .o_req_addr(o_data_req_addr),
      .o_req_size(o_data_req_size),
      .o_req_cache(o_data_req_cache),
      .o_req_prot(o_data_req_prot),
      .o_req_wdata(o_data_req_wdata),
      .o_req_wstrb(o_data_req_wstrb),
      .i_resp_valid(i_data_resp_valid),
      .i_resp_rdata(i_data_resp_data),
      .i_resp_status(i_data_resp_status),
      .i_resp_ok(i_data_resp_ok),
      .i_read_cap(uncached_read_cap),
      .o_read_hi(uncached_read_hi),
      .o_read_tag(uncached_read_tag),
      .i_write_cap(uncached_write_cap),
      .i_write_hi(uncached_write_hi),
      .i_write_tag(uncached_write_tag),
      .o_req_wctag(o_data_req_wctag),
      .i_resp_ctag(i_data_resp_ctag)
  );
`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (check_reset_seen_q && rst_self)
      assert (!i_boot_addr[0])
      else $error("frost_hart: boot address must be halfword aligned");
`ifdef FROST_RVY
    if (check_reset_seen_q && !i_rst) begin
      p_live_fetch_tier :
      assert (fetch_pa0_is_cached == riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(fetch_pa0)));
    end
`endif
    if (check_reset_seen_q && !i_rst && fetch_pa_valid) begin
      p_split_hint_exact : assert (fetch_split_hint == (^provider_sel));
    end
    if (check_reset_seen_q && !i_rst && instruction_valid && (^provider_q)) begin
      p_split_window_aligned :
      assert (served_word[0] == served_word[1] && fetch_word1_ready[provider_q[1]]);
    end
    if (check_reset_seen_q && !i_rst && instruction_f1_bypass) begin
      p_f1_bypass_single_owner : assert (!(^provider_q) && !instruction_valid);
    end
  end
`ifndef FORMAL
  // The five remaining core-level facts assumed alongside p_split_hint_exact
  // by formal/fetch_owner_lead.sv, checked on the exact signals the proof uses.
  wire sim_lead_any_rst = cpu_inst.if_stage_inst.i_pipeline_ctrl.reset || (|rst_leaf) ||
      cpu_inst.if_stage_inst.u_immu.i_rst;
  wire sim_lead_ctx = cpu_inst.if_stage_inst.u_immu.invalidate_ctx ||
      cpu_inst.if_stage_inst.u_immu.i_full_flush;
  wire sim_lead_active = cpu_inst.if_stage_inst.u_immu.i_active;
  wire sim_lead_priv_u = cpu_inst.if_stage_inst.u_immu.i_priv_u;
  wire sim_lead_redirect = cpu_inst.if_stage_inst.any_redirect;
  wire sim_lead_pc_redirect = cpu_inst.if_stage_inst.pc_update_en &&
      (|cpu_inst.if_stage_inst.npc_sel[4:1]);
  wire sim_lead_fatal = |fetch_fatal_q;
  logic sim_lead_ctx_prev_q, sim_lead_redirect_prev_q, sim_lead_pc_redirect_prev_q;
  logic sim_lead_active_prev_q, sim_lead_priv_prev_q, sim_lead_live_prev_q;
  always_ff @(posedge i_clk) begin
    if (sim_lead_any_rst) begin
      sim_lead_ctx_prev_q <= 1'b0;
      sim_lead_redirect_prev_q <= 1'b0;
      sim_lead_pc_redirect_prev_q <= 1'b0;
      sim_lead_active_prev_q <= 1'b0;
      sim_lead_priv_prev_q <= 1'b0;
      sim_lead_live_prev_q <= 1'b0;
    end else begin
      sim_lead_ctx_prev_q <= sim_lead_ctx;
      sim_lead_redirect_prev_q <= sim_lead_redirect;
      sim_lead_pc_redirect_prev_q <= sim_lead_pc_redirect;
      sim_lead_active_prev_q <= sim_lead_active;
      sim_lead_priv_prev_q <= sim_lead_priv_u;
      sim_lead_live_prev_q <= check_reset_seen_q;
    end
  end
  always @(posedge i_clk) begin
    if (check_reset_seen_q && !sim_lead_any_rst) begin
      if (sim_lead_live_prev_q) begin
        p_lead_context_ends_with_redirect :
        assert (!(sim_lead_ctx_prev_q && !sim_lead_ctx) || sim_lead_pc_redirect ||
                sim_lead_pc_redirect_prev_q)
        else $error("frost_hart: TLB context invalidation ended without a PC redirect");
        p_lead_mode_moves_with_redirect :
        assert ((sim_lead_priv_prev_q == sim_lead_priv_u &&
                 sim_lead_active_prev_q == sim_lead_active) || sim_lead_pc_redirect)
        else $error("frost_hart: privilege or translation mode changed without a PC redirect");
        p_lead_redirect_reaches_pc :
        assert (!(sim_lead_redirect_prev_q && !sim_lead_pc_redirect_prev_q) || sim_lead_redirect)
        else $error("frost_hart: fetch redirect dropped before reaching PC");
      end
      p_lead_debug_fetch_is_bare :
      assert (!debug_fetch_invalidate || !sim_lead_active || sim_lead_pc_redirect ||
              sim_lead_pc_redirect_prev_q)
      else $error("frost_hart: debug fetch invalidation with active translation outside redirect");
    end
    if (check_reset_seen_q) begin
      p_lead_fatal_sticky :
      assert (!sim_lead_fatal || sim_lead_any_rst || i_fatal_error)
      else $error("frost_hart: tile fatal stop cleared without reset");
    end
  end
  // An F1 window launched under a single owner keeps that provider as the
  // owner until it replies or a redirect cancels the window; the provider
  // keeps its owed request meanwhile. A window launched under a split owner
  // follows the live selection until a reply arrives or a redirect cancels
  // it. Either way the wait is bounded by the memory latency; count it so a
  // lost request fails at once instead of stalling.
  localparam int unsigned FetchOwnerWaitLimit = 1 << 16;
  int unsigned sim_owner_wait_q;
  always_ff @(posedge i_clk) begin
    if (rst_self) sim_owner_wait_q <= 0;
    else if (!f1_owner_wait || (^provider_q) || fetch_fatal_q[0] || instruction_valid ||
             instruction_f1_bypass)
      sim_owner_wait_q <= 0;
    else if (sim_owner_wait_q < FetchOwnerWaitLimit) sim_owner_wait_q <= sim_owner_wait_q + 1;
  end
  always @(posedge i_clk) begin
    if (check_reset_seen_q && !rst_self) begin
      p_f1_owner_wait_bounded :
      assert (sim_owner_wait_q < FetchOwnerWaitLimit)
      else $error("frost_hart: an owed single-provider fetch window got no reply");
    end
  end
`endif
`endif
endmodule
