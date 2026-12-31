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

// The shared memory side contains the S/M home, its L2 data array and the
// DMA ingress. cpu_memory_fabric combines L2 traffic with uncached data
// and instruction requests on the AXI master. See cpu_top/README.md.
`include "coherence_types.svh"

module frost_cluster_memory #(
    // Build this module's reset leaves (the reset-leaf block below); 0 keeps one reset net.
    parameter bit RESET_LEAVES = 1'b0,
    // With RESET_LEAVES: the leaves also set asynchronously while i_rst is high.
    parameter bit RESET_ASYNC_SET = 1'b0,
    parameter int unsigned ENABLE_CACHED_TIER = 1,
    parameter bit PERF_COUNTERS = 1'b0,
    parameter bit ENABLE_COHERENCE = 1'b0,
    parameter int unsigned L2_CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned L2_WAYS = 4,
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
    // The hart's uncached instruction fetch block (cpu_memory_fabric
    // FETCH_BYTES).
    parameter int unsigned FETCH_BYTES = 8,
    parameter int unsigned AXI_ID_BITS = 6,
    // RVY needs a user bit for each 16 bytes of a beat.
    parameter int unsigned AXI_USER_BITS = riscv_pkg::RVY ? L2_LINE_BYTES / 16 : 1,
    parameter logic [2:0] AXI_MEMORY_PROT = 3'b011,
    // Register stages between the home and cpu_memory_fabric, which carries
    // the hart's uncached traffic and stays beside the hart (cpu_top
    // MEMORY_LINK_STAGES). 0 connects them directly.
    parameter int unsigned MEMORY_LINK_STAGES = 0,
    // RVY tag setup (cpu_top EXTERNAL_TAGS): 0 places the tag controller at
    // the home's memory port and the links below it carry data only; 1
    // builds no controller and carries the home's tags through the links and
    // the fabric to the AXI user bits. Without RVY it has no effect.
    parameter bit EXTERNAL_TAGS = 1'b0,
    // RVY: the tag-clear handshake with the SoC after a CPU reset (cpu_top).
    parameter bit TAG_CLEAR_HANDSHAKE = 1'b0,
    // DMA ingress uses 32-byte lines and 4-bit ids.
    localparam int unsigned L1LineBytes = 32,
    localparam int unsigned LineIdBits = 4

) (
    input logic i_clk,
    input logic i_rst,
    input logic i_axi_rst,
    // The tile's sticky fatal indication blocks new DMA requests and new
    // D offers. A stalled D stays valid until acceptance or reset. The
    // ingress still returns granted reads and released writes.
    input logic i_fatal_error,

    // Coherent ingress (cpu_top's i_coherent_req_* / o_coherent_resp_*).
    input logic i_coherent_req_valid,
    output logic o_coherent_req_ready,
    input logic i_coherent_req_write,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_coherent_req_addr,
    input logic [L1LineBytes*8-1:0] i_coherent_req_wdata,
    input logic [L1LineBytes-1:0] i_coherent_req_wstrb,
    input logic [LineIdBits-1:0] i_coherent_req_id,
    input logic i_coherent_req_non_alloc = 1'b0,
    output logic o_coherent_resp_valid,
    output logic [LineIdBits-1:0] o_coherent_resp_id,
    output logic [L1LineBytes*8-1:0] o_coherent_resp_rdata,
    output logic o_coherent_resp_error,

    input logic i_coherent_d_valid,
    output logic o_coherent_d_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] i_coherent_d,
    output logic o_coherent_p_valid,
    input logic i_coherent_p_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChPBits-1:0] o_coherent_p,
    input logic i_coherent_r_valid,
    output logic o_coherent_r_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChRBits-1:0] i_coherent_r,
    input logic [coherence_pkg::HomeResults-1:0][riscv_pkg::PhysAddrBits:0] i_coherent_r_key,
    input logic i_coherent_w_valid,
    output logic o_coherent_w_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWBits-1:0] i_coherent_w,
    output logic o_coherent_wa_valid,
    input logic i_coherent_wa_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChWaBits-1:0] o_coherent_wa,
    output logic o_coherent_g_valid,
    input logic i_coherent_g_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] o_coherent_g,
    input logic i_coherent_c_valid,
    output logic o_coherent_c_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] i_coherent_c,
    output logic o_coherent_u_valid,
    input logic i_coherent_u_ready,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] o_coherent_u,

    // The hart's line client (source 0, class 3): D and C wait for
    // acceptance; its G and U are always taken.
    input logic i_line_d_valid,
    output logic o_line_d_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChDBits-1:0] i_line_d,
    output logic o_line_g_valid,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChGBits-1:0] o_line_g,
    input logic i_line_c_valid,
    output logic o_line_c_ready,
    input logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChCBits-1:0] i_line_c,
    output logic o_line_u_valid,
    output logic [riscv_pkg::PhysAddrBits+coherence_pkg::ChUBits-1:0] o_line_u,

    // The hart's uncached and Device data requests.
    input logic i_data_req_valid,
    output logic o_data_req_ready,
    input logic i_data_req_write,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_data_req_addr,
    input logic [2:0] i_data_req_size,
    input logic [3:0] i_data_req_cache,
    input logic [2:0] i_data_req_prot,
    input logic [L2_LINE_BYTES*8-1:0] i_data_req_wdata,
    input logic [L2_LINE_BYTES-1:0] i_data_req_wstrb,
    output logic o_data_resp_valid,
    output logic [L2_LINE_BYTES*8-1:0] o_data_resp_data,
    output logic [1:0] o_data_resp_status,
    output logic o_data_resp_ok,
    // RVY: the tag lanes of the hart's capability-width uncached access.
    input logic [L2_LINE_BYTES/16-1:0] i_data_req_wctag = '0,
    output logic [L2_LINE_BYTES/16-1:0] o_data_resp_ctag,
    output logic o_tag_clear_req,
    input logic i_tag_clear_done = 1'b0,

    // The hart's uncached instruction fetch requests.
    input logic i_fetch_req_valid,
    output logic o_fetch_req_ready,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_fetch_req_addr,
    input logic i_fetch_req_id,
    output logic o_fetch_resp_valid,
    output logic o_fetch_resp_id,
    output logic [FETCH_BYTES*8-1:0] o_fetch_resp_data,
    output logic o_fetch_resp_error,

    // Fatal buffered-store failures in the L2, and its source-registered
    // performance observers.
    output logic o_cache_fatal,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_cache_fatal_addr,
    output cache_perf_pkg::cache_instance_perf_events_t o_l2_perf_events,
    output cache_perf_pkg::cache_write_perf_events_t o_l2_write_perf_events,

    // Outgoing AXI4 master (cpu_top's o_axi_* / i_axi_*).
    output logic o_axi_idle,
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
    input logic [AXI_USER_BITS-1:0] i_axi_ruser
);
  // Reset leaves (RESET_LEAVES). With RESET_LEAVES each child below and this module's own registers take a
  // register of their own from i_rst, so every replica Vivado makes of a leaf drives loads of one child; a single
  // copy with max_fanout lets synthesis group its loads by netlist order across children placed far apart. With
  // cpu_top's RESET_NEXT, i_rst here runs one edge ahead of cpu_top's i_rst and every leaf equals cpu_top's i_rst;
  // without it, i_rst is cpu_top's registered copy and every consumer of the CPU reset sees the same depth, two
  // registers after cpu_top's i_rst. A child that builds its own leaves takes i_rst itself.
  localparam int unsigned RstLeafSelf = 0;
  localparam int unsigned RstLeafIngress = 1;
  localparam int unsigned RstLeafDmaPause = RstLeafIngress + 1;
  localparam int unsigned RstLeafPrefetch = RstLeafDmaPause + 1;
  localparam int unsigned RstLeafDemands = RstLeafPrefetch + 1;
  localparam int unsigned RstLeafCompletions = RstLeafDemands + 1;
  localparam int unsigned RstLeafLinkDownReq = RstLeafCompletions + 1;
  localparam int unsigned RstLeafLinkDownResp = RstLeafLinkDownReq + 1;
  localparam int unsigned RstLeafFabric = RstLeafLinkDownResp + 1;
  localparam bit HasTagController = riscv_pkg::RVY && !EXTERNAL_TAGS && ENABLE_CACHED_TIER != 0;
  localparam int unsigned RstLeafTags = RstLeafFabric + 1;
  localparam int unsigned RstLeafCount = RstLeafTags + (HasTagController ? 1 : 0);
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
  localparam int unsigned DdrAxiIdBits = 5;

  logic alias_drain;
  logic dma_req_ready, dma_resp_valid, dma_resp_error;
  logic [LineIdBits-1:0] dma_resp_id;
  logic [L1LineBytes*8-1:0] dma_resp_rdata;
  wire coherent_address_ok = riscv_pkg::pma_cached_ok(
      riscv_pkg::XLEN'(i_coherent_req_addr)
  ) && i_coherent_req_addr[4:0] == 0;
  wire dma_req_valid = ENABLE_COHERENCE && coherent_address_ok && i_coherent_req_valid;
  assign o_coherent_req_ready = ENABLE_COHERENCE && (ENABLE_CACHED_TIER != 0) &&
      coherent_address_ok && dma_req_ready;
  assign o_coherent_resp_valid = ENABLE_COHERENCE && dma_resp_valid;
  assign o_coherent_resp_id = ENABLE_COHERENCE ? dma_resp_id : '0;
  assign o_coherent_resp_rdata = ENABLE_COHERENCE ? dma_resp_rdata : '0;
  assign o_coherent_resp_error = ENABLE_COHERENCE && dma_resp_error;
  logic down_req_valid, down_req_ready, down_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] down_req_addr;
  logic [L2_LINE_BYTES*8-1:0] down_req_wdata;
  logic [L2_LINE_BYTES-1:0] down_req_wstrb;
  logic [DdrAxiIdBits-1:0] down_req_id;
  logic down_resp_valid, down_resp_error;
  logic [DdrAxiIdBits-1:0] down_resp_id;
  logic [L2_LINE_BYTES*8-1:0] down_resp_rdata;
  // The same port below the RVY tag controller, where an RVY build has one.
  logic link_req_valid, link_req_ready, link_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] link_req_addr;
  logic [L2_LINE_BYTES*8-1:0] link_req_wdata;
  logic [L2_LINE_BYTES-1:0] link_req_wstrb;
  logic [DdrAxiIdBits-1:0] link_req_id;
  logic link_resp_valid, link_resp_error;
  logic [DdrAxiIdBits-1:0] link_resp_id;
  logic [L2_LINE_BYTES*8-1:0] link_resp_rdata;
  logic home_fatal;
  logic [riscv_pkg::PhysAddrBits-1:0] home_fatal_addr;
  // RVY: a line's tags at the home's port (down_*), below the tag
  // controller (link_*) and at the fabric (f_*), bit g for the granule at
  // byte 16g. Unused without RVY.
  logic [L2_LINE_BYTES/16-1:0] down_req_ctag, down_resp_ctag, link_req_ctag, link_resp_ctag;
  logic [L2_LINE_BYTES/16-1:0] f_req_ctag, f_resp_ctag;

  if (ENABLE_CACHED_TIER != 0) begin : gen_coherent_tier
    `FROST_COHERENCE_TYPES(riscv_pkg::PhysAddrBits)
    coh_d_t dma_d, home_d, pf_d;
    coh_g_t grant;
    coh_c_t dma_c, home_c, pf_c;
    coh_u_t release_message;
    logic dma_d_valid, dma_d_ready, home_d_valid, home_d_ready;
    logic g_valid, g_ready, dma_g_ready, dma_c_valid, dma_c_ready;
    logic home_c_valid, home_c_ready, u_valid, u_ready, dma_u_ready;
    logic pf_d_valid, pf_d_ready, pf_g_ready, pf_c_valid, pf_c_ready, pf_u_ready;
    logic home_accepted, home_prefetch_room;
    logic [3:0] home_accepted_opcode;
    logic [8:0] home_accepted_q;
    logic [riscv_pkg::PhysAddrBits-1:0] home_accepted_addr;
    if (ENABLE_COHERENCE) begin : gen_dma_ingress
      // Eight credits: the DMA bridge has eight read and eight write line IDs.
      coherence_dma_ingress #(
          .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
          .SLOTS(8)
      ) ingress (
          .i_clk(i_clk),
          .i_rst(rst_leaf[RstLeafIngress]),
          .i_fatal_stop(i_fatal_error),
          .i_req_valid(dma_req_valid),
          .o_req_ready(dma_req_ready),
          .i_req_write(i_coherent_req_write),
          .i_req_addr(i_coherent_req_addr),
          .i_req_data(i_coherent_req_wdata),
          .i_req_mask(i_coherent_req_wstrb),
          .i_req_id(i_coherent_req_id),
          .i_req_non_alloc(i_coherent_req_non_alloc),
          // RVY: the SoC DMA port moves data only, so its writes supply no
          // capability tag and every written granule's tag is cleared.
          .i_req_wctag(2'b00),
          .o_resp_valid(dma_resp_valid),
          .o_resp_id(dma_resp_id),
          .o_resp_data(dma_resp_rdata),
          .o_resp_error(dma_resp_error),
          .o_d_valid(dma_d_valid),
          .i_d_ready(dma_d_ready),
          .o_d(dma_d),
          .i_g_valid(g_valid && grant.q.src == 2),
          .o_g_ready(dma_g_ready),
          .i_g(grant),
          .o_c_valid(dma_c_valid),
          .i_c_ready(dma_c_ready),
          .o_c(dma_c),
          .i_u_valid(u_valid && release_message.q.src == 2),
          .o_u_ready(dma_u_ready),
          .i_u(release_message),
          // RVY: the SoC DMA port moves data only, so its read tags have no reader.
          .o_resp_ctag()
      );
    end else begin : gen_no_dma_ingress
      assign dma_req_ready = 1'b0;
      assign dma_resp_valid = 1'b0;
      assign dma_resp_id = '0;
      assign dma_resp_rdata = '0;
      assign dma_resp_error = 1'b0;
      assign dma_d_valid = 1'b0;
      assign dma_d = '0;
      assign dma_g_ready = 1'b0;
      assign dma_c_valid = 1'b0;
      assign dma_c = '0;
      assign dma_u_ready = 1'b0;
    end
    // Prefetch requests use source 3. The agent trains on the hart requests
    // the home accepts, from the home's registered copy of its D acceptance,
    // and loads new requests while the home reports room for a prefetch fill.
    logic pf_pause;
    coherence_prefetch_pause dma_pause (
        .i_clk,
        .i_rst(rst_leaf[RstLeafDmaPause]),
        .i_dma_valid(dma_req_valid),
        .i_dma_accept(dma_req_valid && dma_req_ready),
        .i_dma_response(dma_resp_valid),
        .o_pause(pf_pause)
    );
    if (L2_PREFETCH != 0) begin : gen_prefetch
      coherence_prefetch_agent #(
          .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
          .L2_LINE_BYTES(L2_LINE_BYTES),
          .DISTANCE(L2_PREFETCH_DISTANCE),
          .MAX_INFLIGHT(L2_PREFETCH_INFLIGHT),
          .VECTOR_INFLIGHT(L2_VECTOR_PREFETCH_INFLIGHT),
          .VECTOR_CROSS_PAGE(L2_VECTOR_CROSS_PAGE),
          .DDR_BASE(riscv_pkg::DdrBase),
          .DDR_LIMIT(riscv_pkg::PmaCachedLimit)
      ) agent (
          .i_clk(i_clk),
          .i_rst(rst_leaf[RstLeafPrefetch]),
          .i_fatal_stop(i_fatal_error),
          .i_pause(pf_pause),
          .i_room(home_prefetch_room),
          .i_refill(o_l2_perf_events.fill || o_l2_perf_events.fill_prefetch),
          .i_read_return(down_resp_valid && !down_resp_id[4]),
          .i_demand_fill(o_l2_perf_events.fill),
          .i_occupied(o_l2_perf_events.miss_outstanding),
          .i_train_valid(home_accepted),
          .i_train_opcode(home_accepted_opcode),
          .i_train_q(home_accepted_q),
          .i_train_addr(home_accepted_addr),
          .o_d_valid(pf_d_valid),
          .i_d_ready(pf_d_ready),
          .o_d(pf_d),
          .i_g_valid(g_valid && grant.q.src == 3),
          .o_g_ready(pf_g_ready),
          .i_g(grant),
          .o_c_valid(pf_c_valid),
          .i_c_ready(pf_c_ready),
          .o_c(pf_c),
          .i_u_valid(u_valid && release_message.q.src == 3),
          .o_u_ready(pf_u_ready),
          .i_u(release_message)
      );
    end else begin : gen_no_prefetch
      assign pf_d_valid = 1'b0;
      assign pf_d = '0;
      assign pf_g_ready = 1'b1;
      assign pf_c_valid = 1'b0;
      assign pf_c = '0;
      assign pf_u_ready = 1'b0;
    end
    // The hart's demands reach the home's fast port (coherence_home FAST_D)
    // on the cycle they are presented while the registered arbiter of the D
    // sources holds no selection and the home reports room from its
    // registers, so an idle cluster's L2 demand spends no arbitration cycle
    // (coherence_d_fast_path). Otherwise they take the arbiter with the other
    // sources (DMA ingress, prefetch agent, the hart's line client), as
    // before the fast port. The hart's line client takes the arbiter's last
    // port, so while it is idle the rotation among the other three is
    // unchanged. The home's write data and byte masks follow each header by
    // one cycle (D_DATA_LATE).
    //   The home's demand partition keeps one completion for each identity
    // of the hart's demand link: the identities legal_q allows a hart's
    // classes 0 to 2 (eight L1D, two fetch, two walker) and its Zicbom
    // requester. The line client and DMA share the other seven, and their
    // offers wait while they hold them all (OTHER_COMPLETIONS), so a hart
    // demand always finds a completion and requests ordered behind a younger
    // store cannot keep the head store out of the home. Prefetches have a
    // partition of one completion for each prefetch identity.
    localparam int unsigned HomeCompletions = coherence_pkg::completion_count(1);
    localparam int unsigned HomePrefetchSlots = coherence_pkg::PrefetchIds;
    localparam int unsigned HartLinkIds = 8 + 2 + 2 + 1;
    localparam int unsigned OtherCompletions = HomeCompletions - HomePrefetchSlots - HartLinkIds;
    if (HomeCompletions <= HomePrefetchSlots + HartLinkIds) begin : gen_invalid_completions
      initial
        $fatal(
            1,
            "frost_cluster_memory: home demand completions must exceed the hart link's identities"
        );
    end
    logic home_fast_valid, home_fast_ready;
    coh_d_t home_fast_d;
    // During alias drain only the coherent ingress can start new demand
    // traffic. Hold both cached hart sources as well as the uncached ports
    // held by the fabric, so a DDR boot cannot enter through the home.
    logic hart_ready, line_ready;
    assign o_coherent_d_ready = hart_ready && !alias_drain;
    assign o_line_d_ready = line_ready && !alias_drain;
    coherence_d_fast_path #(
        .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
        .OTHERS(3),
        .OTHER_COMPLETIONS(OtherCompletions),
        .PREFETCH_PARTITION(1'b1)
    ) demands (
        .i_clk(i_clk),
        .i_rst(rst_leaf[RstLeafDemands]),
        .i_hart_valid(i_coherent_d_valid && !alias_drain),
        .o_hart_ready(hart_ready),
        .i_hart(i_coherent_d),
        .i_hart_fast(1'b1),
        .i_valid({i_line_d_valid && !alias_drain, pf_d_valid, dma_d_valid}),
        .o_ready({line_ready, pf_d_ready, dma_d_ready}),
        .i_payload({i_line_d, pf_d, dma_d}),
        .o_d_valid(home_d_valid),
        .i_d_ready(home_d_ready),
        .o_d(home_d),
        .o_fast_valid(home_fast_valid),
        .i_fast_ready(home_fast_ready),
        .o_fast_d(home_fast_d),
        .i_u_taken(u_valid && u_ready),
        .i_u_q(release_message.q)
    );
    // Source 0 class 3 with an ID below HartLineIds names the hart's line
    // client, whose G and U are always taken; class 3 ID CmoId is the hart's
    // Zicbom requester, inside the hart cache's port.
    wire grant_line = grant.q.port_class == 3 && int'(grant.q.id) < coherence_pkg::HartLineIds;
    wire release_line = release_message.q.port_class == 3 &&
        int'(release_message.q.id) < coherence_pkg::HartLineIds;
    assign o_coherent_g_valid = g_valid && grant.q.src == 0 && !grant_line;
    assign o_coherent_g = grant;
    assign o_line_g_valid = g_valid && grant.q.src == 0 && grant_line;
    assign o_line_g = grant;
    // The home takes a G from one of its prefetch completion slots as
    // accepted when it is presented, so source 3 must always be ready.
    assign g_ready = grant.q.src == 2 ? dma_g_ready : grant.q.src == 3 ? pf_g_ready :
        (grant_line || i_coherent_g_ready);
    assign o_coherent_u_valid = u_valid && release_message.q.src == 0 && !release_line;
    assign o_coherent_u = release_message;
    assign o_line_u_valid = u_valid && release_message.q.src == 0 && release_line;
    assign o_line_u = release_message;
    assign u_ready = release_message.q.src == 2 ? dma_u_ready :
        release_message.q.src == 3 ? pf_u_ready : (release_line || i_coherent_u_ready);
    // Every C source holds its offer until acceptance; the line client takes
    // the last port, as for D.
    coherence_d_arbiter #(
        .WIDTH(riscv_pkg::PhysAddrBits + coherence_pkg::ChCBits),
        .PORTS(4),
        .HOLD_VALID(1)
    ) completions (
        .i_clk,
        .i_rst(rst_leaf[RstLeafCompletions]),
        .i_valid({i_line_c_valid, pf_c_valid, dma_c_valid, i_coherent_c_valid}),
        .o_ready({o_line_c_ready, pf_c_ready, dma_c_ready, o_coherent_c_ready}),
        .i_payload({i_line_c, pf_c, dma_c, i_coherent_c}),
        .o_valid(home_c_valid),
        .o_selected(),
        .i_ready(home_c_ready),
        .o_payload(home_c)
    );
`ifndef SYNTHESIS
    logic [3:0] c_stalled_q;
    always_ff @(posedge i_clk) begin
      c_stalled_q <= rst_self ? 4'b0000 :
          {i_line_c_valid, pf_c_valid, dma_c_valid, i_coherent_c_valid} &
          ~{o_line_c_ready, pf_c_ready, dma_c_ready, o_coherent_c_ready};
      if (sim_reset_seen_q && !rst_self)
        assert ((c_stalled_q & ~{i_line_c_valid, pf_c_valid, dma_c_valid, i_coherent_c_valid}) ==
                0);
    end
`endif
    cache_perf_pkg::cache_write_perf_events_t home_write_perf_events;
    logic pf_pause_q;
    always_comb begin
      o_l2_write_perf_events = home_write_perf_events;
      o_l2_write_perf_events.prefetch_pause = 1'b0;
      if (PERF_COUNTERS) o_l2_write_perf_events.prefetch_pause = pf_pause_q;
    end
    if (PERF_COUNTERS) begin : gen_pause_perf
      always_ff @(posedge i_clk) pf_pause_q <= !rst_self && pf_pause;
    end else begin : gen_no_pause_perf
      assign pf_pause_q = 1'b0;
    end
    // Direct R uses the L1D's copies. A pipelined R takes every key from
    // the arriving packet, so no key bypasses a link stage.
    coh_r_t linked_reply;
    assign linked_reply = i_coherent_r;
    wire [coherence_pkg::HomeResults*(riscv_pkg::PhysAddrBits+1)-1:0] reply_key =
        MEMORY_LINK_STAGES == 0 ? i_coherent_r_key :
        {coherence_pkg::HomeResults{linked_reply.tid,
            linked_reply.addr[riscv_pkg::PhysAddrBits-1:5]}};
    coherence_home #(
        .PERF_COUNTERS(PERF_COUNTERS),
        .RESET_LEAVES(RESET_LEAVES),
        .RESET_ASYNC_SET(RESET_ASYNC_SET),
        .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
        .LINE_BYTES(L2_LINE_BYTES),
        .CACHE_BYTES(L2_CACHE_BYTES),
        .WAYS(L2_WAYS),
        .NUM_WB(L2_NUM_WB),
        .FAST_TAG_LAUNCH(HOME_FAST_TAG_LAUNCH),
        .SIM_FAST_MAINT(SIM_FAST_MAINT),
        .D_DATA_LATE(1'b1),
        .FAST_D(1'b1),
        .COMPLETIONS(HomeCompletions),
        .PREFETCH_SLOTS(HomePrefetchSlots),
        .FILLS(L2_NUM_MSHR),
        .PREFETCH_RESERVE(L2_NUM_MSHR / 4)
    ) home (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_fatal_stop(i_fatal_error),
        .i_d_valid(home_d_valid),
        .o_d_ready(home_d_ready),
        .i_d(home_d),
        .i_fast_valid(home_fast_valid),
        .o_fast_ready(home_fast_ready),
        .i_fast_d(home_fast_d),
        .o_p_valid(o_coherent_p_valid),
        .i_p_ready(i_coherent_p_ready),
        .o_p(o_coherent_p),
        .i_r_valid(i_coherent_r_valid),
        .o_r_ready(o_coherent_r_ready),
        .i_r(i_coherent_r),
        .i_r_key(reply_key),
        .i_w_valid(i_coherent_w_valid),
        .o_w_ready(o_coherent_w_ready),
        .i_w(i_coherent_w),
        .o_wa_valid(o_coherent_wa_valid),
        .i_wa_ready(i_coherent_wa_ready),
        .o_wa(o_coherent_wa),
        .o_g_valid(g_valid),
        .i_g_ready(g_ready),
        .o_g(grant),
        .i_c_valid(home_c_valid),
        .o_c_ready(home_c_ready),
        .i_c(home_c),
        .o_u_valid(u_valid),
        .i_u_ready(u_ready),
        .o_u(release_message),
        .o_prefetch_room(home_prefetch_room),
        .o_accepted(home_accepted),
        .o_accepted_opcode(home_accepted_opcode),
        .o_accepted_q(home_accepted_q),
        .o_accepted_addr(home_accepted_addr),
        .o_mem_req_valid(down_req_valid),
        .i_mem_req_ready(down_req_ready),
        .o_mem_req_write(down_req_write),
        .o_mem_req_addr(down_req_addr),
        .o_mem_req_data(down_req_wdata),
        .o_mem_req_mask(down_req_wstrb),
        .o_mem_req_id(down_req_id),
        .o_mem_req_ctag(down_req_ctag),
        .i_mem_resp_ctag(down_resp_ctag),
        .i_mem_resp_valid(down_resp_valid),
        .i_mem_resp_id(down_resp_id),
        .i_mem_resp_data(down_resp_rdata),
        .i_mem_resp_error(down_resp_error),
        .o_perf_events(o_l2_perf_events),
        .o_write_perf_events(home_write_perf_events),
        .o_fatal(home_fatal),
        .o_fatal_addr(home_fatal_addr)
    );
`ifndef SYNTHESIS
    // A request presented on the home's D port finds a free completion of
    // its partition (see OTHER_COMPLETIONS above).
    logic reserve_reset_seen_q = 1'b0;
    always_ff @(posedge i_clk) begin
      if (i_rst) reserve_reset_seen_q <= 1'b1;
      if (reserve_reset_seen_q && !i_rst && !i_fatal_error && !o_cache_fatal && home_d_valid)
        p_home_d_room : assert (home.completions.free_slot);
    end
`endif
  end else begin : gen_no_cached_tier
    assign home_fatal = 1'b0;
    assign home_fatal_addr = '0;
    assign o_l2_perf_events = '0;
    assign o_l2_write_perf_events = '0;
    assign dma_req_ready = 1'b0;
    assign dma_resp_valid = 1'b0;
    assign dma_resp_id = '0;
    assign dma_resp_rdata = '0;
    assign dma_resp_error = 1'b0;
    assign down_req_valid = 1'b0;
    assign down_req_ctag = '0;
    assign down_req_write = 1'b0;
    assign down_req_addr = '0;
    assign down_req_wdata = '0;
    assign down_req_wstrb = '0;
    assign down_req_id = '0;
  end

  if (ENABLE_CACHED_TIER == 0) begin : gen_no_coherent_channels
    assign o_coherent_d_ready = '0;
    assign o_coherent_p_valid = '0;
    assign o_coherent_p = '0;
    assign o_coherent_r_ready = '0;
    assign o_coherent_w_ready = '0;
    assign o_coherent_wa_valid = '0;
    assign o_coherent_wa = '0;
    assign o_coherent_g_valid = '0;
    assign o_coherent_g = '0;
    assign o_coherent_c_ready = '0;
    assign o_coherent_u_valid = '0;
    assign o_coherent_u = '0;
    assign o_line_d_ready = '0;
    assign o_line_g_valid = '0;
    assign o_line_g = '0;
    assign o_line_c_ready = '0;
    assign o_line_u_valid = '0;
    assign o_line_u = '0;
  end

  // RVY keeps the capability tags of main memory in a tag controller at the
  // home's memory port. Without RVY the port is wired straight through.
  // In the external setup (EXTERNAL_TAGS) there is no controller and the
  // tags pass with the data.
  if (HasTagController) begin : gen_tag_controller
    // Below the controller the links carry data only.
    assign link_req_ctag = '0;
    logic tag_fatal;
    logic [riscv_pkg::PhysAddrBits-1:0] tag_fatal_addr;
    frost_tag_controller #(
        .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
        .DDR_BASE(64'(riscv_pkg::DdrBase)),
        .DDR_LOG2_BYTES(riscv_pkg::DdrCapacityLog2Bytes),
        .LINE_BYTES(L2_LINE_BYTES),
        .ID_BITS(DdrAxiIdBits),
        .HOME_READ_IDS(L2_NUM_MSHR),
        .HOME_WRITE_IDS(L2_NUM_WB)
    ) tag_controller (
        .i_clk,
        .i_rst(rst_leaf[RstLeafTags]),
        .i_fatal_stop(i_fatal_error),
        .i_home_req_valid(down_req_valid),
        .o_home_req_ready(down_req_ready),
        .i_home_req_write(down_req_write),
        .i_home_req_addr(down_req_addr),
        .i_home_req_data(down_req_wdata),
        .i_home_req_mask(down_req_wstrb),
        .i_home_req_id(down_req_id),
        .i_home_req_ctag(down_req_ctag),
        .o_home_resp_valid(down_resp_valid),
        .o_home_resp_id(down_resp_id),
        .o_home_resp_data(down_resp_rdata),
        .o_home_resp_error(down_resp_error),
        .o_home_resp_ctag(down_resp_ctag),
        .o_mem_req_valid(link_req_valid),
        .i_mem_req_ready(link_req_ready),
        .o_mem_req_write(link_req_write),
        .o_mem_req_addr(link_req_addr),
        .o_mem_req_data(link_req_wdata),
        .o_mem_req_mask(link_req_wstrb),
        .o_mem_req_id(link_req_id),
        .i_mem_resp_valid(link_resp_valid),
        .i_mem_resp_id(link_resp_id),
        .i_mem_resp_data(link_resp_rdata),
        .i_mem_resp_error(link_resp_error),
        .o_ready(),
        .o_fatal(tag_fatal),
        .o_fatal_addr(tag_fatal_addr),
        .o_perf_events()
    );
`ifndef SYNTHESIS
    // One request outstanding per line at the controller's home port. The
    // controller records a write-back's tags before memory answers it, so a
    // read of the line that passed a write-back whose answer is an error
    // would return the new tags with the old bytes, ahead of that error; and
    // memory may reorder a read and a write of one line. The controller has no
    // check of its own: the home never sends a second request for a line
    // (proved in formal/coherence_home.sby, p_line_one_request). Every
    // simulation of an RVY build with these tags checks it here.
    localparam int unsigned LineLow = $clog2(L2_LINE_BYTES);
    logic [2**DdrAxiIdBits-1:0] line_busy_q;
    logic [riscv_pkg::PhysAddrBits-1:LineLow] line_addr_q[2**DdrAxiIdBits];
    logic line_taken;
    always_comb begin
      line_taken = 1'b0;
      for (int id = 0; id < 2 ** DdrAxiIdBits; id++)
      if (line_busy_q[id] && line_addr_q[id] == down_req_addr[riscv_pkg::PhysAddrBits-1:LineLow])
        line_taken = 1'b1;
    end
    always_ff @(posedge i_clk) begin
      if (rst_leaf[RstLeafTags]) line_busy_q <= '0;
      else begin
        if (down_req_valid && down_req_ready) begin
          line_busy_q[down_req_id] <= 1'b1;
          line_addr_q[down_req_id] <= down_req_addr[riscv_pkg::PhysAddrBits-1:LineLow];
          if (sim_reset_seen_q)
            p_one_request_per_line : assert (!line_taken && !line_busy_q[down_req_id]);
        end
        // A write that memory refused holds its line until a reset: the
        // controller keeps its tags and memory its old bytes.
        if (down_resp_valid)
          line_busy_q[down_resp_id] <= down_resp_error && down_resp_id[DdrAxiIdBits-1];
      end
    end
`endif
    assign o_cache_fatal = home_fatal || tag_fatal;
    assign o_cache_fatal_addr = home_fatal ? home_fatal_addr : tag_fatal_addr;
  end else begin : gen_no_tag_controller
    assign link_req_valid = down_req_valid;
    assign down_req_ready = link_req_ready;
    assign link_req_write = down_req_write;
    assign link_req_addr = down_req_addr;
    assign link_req_wdata = down_req_wdata;
    assign link_req_wstrb = down_req_wstrb;
    assign link_req_id = down_req_id;
    assign down_resp_valid = link_resp_valid;
    assign down_resp_id = link_resp_id;
    assign down_resp_rdata = link_resp_rdata;
    assign down_resp_error = link_resp_error;
    assign link_req_ctag = down_req_ctag;
    assign down_resp_ctag = link_resp_ctag;
    assign o_cache_fatal = home_fatal;
    assign o_cache_fatal_addr = home_fatal_addr;
  end
  // Without RVY no link carries tags.
  if (!coherence_pkg::Rvy) begin : gen_no_link_ctag
    assign f_req_ctag = '0;
    assign link_resp_ctag = '0;
  end

  // The home's memory requests take credits and its memory responses are
  // always taken; f_* name the fabric's side.
  logic f_req_valid, f_req_ready, f_req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] f_req_addr;
  logic [L2_LINE_BYTES*8-1:0] f_req_wdata, f_resp_rdata;
  logic [L2_LINE_BYTES-1:0] f_req_wstrb;
  logic [DdrAxiIdBits-1:0] f_req_id, f_resp_id;
  logic f_resp_valid, f_resp_error;
  coherence_link #(
      .WIDTH (1 + riscv_pkg::PhysAddrBits + L2_LINE_BYTES * 9 + DdrAxiIdBits +
          (coherence_pkg::Rvy ? L2_LINE_BYTES / 16 : 0)),
      .STAGES(MEMORY_LINK_STAGES),
      .KIND  (1)
  ) link_down_req (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLinkDownReq]),
      .i_stopped(1'b0),
      .i_valid(link_req_valid),
      .o_ready(link_req_ready),
      .i_payload({link_req_write, link_req_addr, link_req_wdata, link_req_wstrb, link_req_id
`ifdef FROST_RVY
          , link_req_ctag
`endif
          }),
      .o_valid(f_req_valid),
      .i_ready(f_req_ready),
      .o_payload({f_req_write, f_req_addr, f_req_wdata, f_req_wstrb, f_req_id
`ifdef FROST_RVY
          , f_req_ctag
`endif
          })
  );
  coherence_link #(
      .WIDTH (DdrAxiIdBits + L2_LINE_BYTES * 8 + 1 + (coherence_pkg::Rvy ? L2_LINE_BYTES / 16 : 0)),
      .STAGES(MEMORY_LINK_STAGES),
      .KIND  (0)
  ) link_down_resp (
      .i_clk,
      .i_rst(rst_leaf[RstLeafLinkDownResp]),
      .i_stopped(1'b0),
      .i_valid(f_resp_valid),
      .o_ready(),
      .i_payload({f_resp_id, f_resp_rdata, f_resp_error
`ifdef FROST_RVY
          , f_resp_ctag
`endif
          }),
      .o_valid(link_resp_valid),
      .i_ready(1'b1),
      .o_payload({link_resp_id, link_resp_rdata, link_resp_error
`ifdef FROST_RVY
          , link_resp_ctag
`endif
          })
  );

  cpu_memory_fabric #(
      .FETCH_BYTES(FETCH_BYTES),
      .ADDR_WIDTH(riscv_pkg::PhysAddrBits),
      .DATA_BYTES(L2_LINE_BYTES),
      .ID_BITS(AXI_ID_BITS),
      .USER_BITS(AXI_USER_BITS),
      .MEMORY_PROT(AXI_MEMORY_PROT),
      .RVY(riscv_pkg::RVY && EXTERNAL_TAGS),
      .DATA_CTAG(riscv_pkg::RVY),
      .TAG_CLEAR(riscv_pkg::RVY && TAG_CLEAR_HANDSHAKE)
  ) memory_fabric (
      .i_clk,
      .i_rst(rst_leaf[RstLeafFabric]),
      .i_axi_rst,
      .o_alias_drain(alias_drain),
      .i_cache_valid(f_req_valid),
      .o_cache_ready(f_req_ready),
      .i_cache_write(f_req_write),
      .i_cache_addr(f_req_addr),
      .i_cache_wdata(f_req_wdata),
      .i_cache_wstrb(f_req_wstrb),
      .i_cache_id(f_req_id),
      .i_cache_wctag(f_req_ctag),
      .o_cache_resp_valid(f_resp_valid),
      .o_cache_resp_id(f_resp_id),
      .o_cache_resp_data(f_resp_rdata),
      .o_cache_resp_error(f_resp_error),
      .o_cache_resp_ctag(f_resp_ctag),
      .i_data_valid(i_data_req_valid),
      .o_data_ready(o_data_req_ready),
      .i_data_write(i_data_req_write),
      .i_data_addr(i_data_req_addr),
      .i_data_size(i_data_req_size),
      .i_data_cache(i_data_req_cache),
      .i_data_prot(i_data_req_prot),
      .i_data_wdata(i_data_req_wdata),
      .i_data_wstrb(i_data_req_wstrb),
      .o_data_resp_valid(o_data_resp_valid),
      .o_data_resp_data(o_data_resp_data),
      .o_data_resp_status(o_data_resp_status),
      .o_data_resp_ok(o_data_resp_ok),
      .i_data_wctag(i_data_req_wctag),
      .o_data_resp_ctag(o_data_resp_ctag),
      .o_tag_clear_req,
      .i_tag_clear_done,
      .i_fetch_valid(i_fetch_req_valid),
      .o_fetch_ready(o_fetch_req_ready),
      .i_fetch_addr(i_fetch_req_addr),
      .i_fetch_id(i_fetch_req_id),
      .o_fetch_resp_valid(o_fetch_resp_valid),
      .o_fetch_resp_id(o_fetch_resp_id),
      .o_fetch_resp_data(o_fetch_resp_data),
      .o_fetch_resp_error(o_fetch_resp_error),
      .o_idle(o_axi_idle),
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
`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (rst_self) reset_seen_q <= 1'b1;
    if (reset_seen_q && !rst_self && ENABLE_COHERENCE && i_coherent_req_valid)
      assert (coherent_address_ok)
      else $error("frost_cluster_memory: coherent request misaligned or outside cached memory");
  end
`endif
endmodule
