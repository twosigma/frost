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
 * immu: instruction-side Sv39 translation of the fetch PC.
 *
 * Translate fetch_pc_decoupled's registered fetch PC (i_pc), for timing. The
 * PC's page-end bit (i_pc_page_cross) is registered beside it, so word 1's
 * page, its faults and the split hint do not wait for a test of the PC's
 * offset bits.
 *
 * With translation off (Bare mode or M-mode), the outputs are a combinational,
 * cycle-exact function of i_pc and never bubble:
 *   pa0    = i_pc[riscv_pkg::PhysAddrBits-1:0]
 *   pa1    = the next aligned word address, wrapping at PhysAddrBits
 *   faults = Bare PMA checks of the full-XLEN PC and, for a crossing window,
 *            the next page
 *
 * Under Sv39 the registered windows share the live privilege and ASID.
 * The primary key also tracks misses. With FETCH_PAGE_KEYS=2 a second key
 * holds a completed translation. A hit uses the live page offset without
 * a bubble.
 * A window that crosses a 4 KiB page boundary also requires an exact PC tag.
 * A miss hides validity and faults until the result is captured. A
 * crossing can need another cycle for its registered next-page key. A miss
 * keeps its tag and stalls IF until the shared walker answers.
 *
 * An accepted walk records its key. A late leaf can fill the ITLB after a
 * retarget. A response bypasses into the live result only for a matching
 * primary key and context. An invalidate clears the window keys, memo and
 * outstanding walk and ignores any response on that edge. The ITLB removes
 * entries through i_tlb_flush. A full pipeline flush clears the memo and
 * registered verdicts. A walk accepted before that flush can install a leaf.
 * A refusal from that walk cannot update the memo or resolve the live key.
 * Refusals also expire periodically, including on wrong paths that never trap
 * (Svvptc).
 */
module immu #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned NUM_ENTRIES = 16,
    parameter int unsigned PA_VALID_COPIES = 1,
    // o_pa_valid_copy carries !o_pa_valid (the fetch hold), formed in the
    // copy's own LUT, so a consumer of the hold needs no inverter after it.
    parameter bit PA_COPY_HOLD = 1'b0,
    // One retains just the primary capture register. Two also keep the
    // most recently used translation from a different page.
    parameter int unsigned FETCH_PAGE_KEYS = 2
) (
    input logic i_clk,
    input logic i_rst,

    // satp.MODE == Sv39 && priv != M, and the live fetch privilege.
    input logic i_active,
    input logic i_priv_u,

    // SFENCE.VMA, SINVAL.VMA, any satp access, or an mstatus write
    // that changes MPRV (or MPP under MPRV). It clears the registered
    // windows, the fault memo and the outstanding walk. ITLB entries are
    // ASID-tagged and leave only through i_tlb_flush.
    input logic i_tlb_invalidate,
    input riscv_pkg::tlb_flush_t i_tlb_flush,
    // satp.ASID with no delay: the refetch after a satp write runs under it.
    input logic [riscv_pkg::AsidBits-1:0] i_asid,

    // Registered full pipeline flush (trap, xRET, or FENCE-class). It clears
    // the fault memo, so a fault from an invalid PTE never outlives the trap
    // it raises (Svvptc).
    input logic i_full_flush = 1'b0,

    // fetch_pc_decoupled's registered fetch PC. The page and privilege tag hides
    // unrelated translations; crossing windows require the exact PC tag.
    // The Bare outputs are formed directly from this input.
    input logic [XLEN-1:0] i_pc,
    // &i_pc[11:2], registered beside the fetch PC: i_pc is the last word of
    // its 4 KiB page, so word 1 of its window lies on the next page.
    input logic i_pc_page_cross,

    output logic [riscv_pkg::PhysAddrBits-1:0] o_pa0,
`ifdef FROST_RVY
    // Same cached-range decision as a decode of o_pa0, even on a miss.
    output logic o_pa0_cached,
`endif
    output logic [riscv_pkg::PhysAddrBits-1:0] o_pa1,
    output logic o_pa_valid,
    // Early split indication for fetch steering. Exact when o_pa_valid,
    // otherwise it may describe a stale pair and cannot authorize a read.
    output logic o_split_hint,
    // Copies of o_pa_valid (of !o_pa_valid with PA_COPY_HOLD) for fanout to
    // decoded-queue shadow selects.
    output logic [PA_VALID_COPIES-1:0] o_pa_valid_copy,
    output logic o_fault0,
    output logic o_fault0_page,
    output logic o_fault1,
    output logic o_fault1_page,
    output logic o_split_tier,
    // F0 steering candidates. Consume only with o_pa_valid.
    output logic o_fault0_early,
    output logic o_split_tier_early,
    output logic o_line_after_ok,

    // Shared page-table walker port; cpu_ooo arbitrates it with the data side.
    output logic o_walk_req_valid,
    input logic i_walk_req_ready,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input logic i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t i_walk_resp
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif

  localparam int unsigned VpnBits = riscv_pkg::Sv39VpnBits;
  localparam int unsigned PpnBits = riscv_pkg::PhysAddrBits - 12;
  localparam int unsigned NpBits = XLEN - riscv_pkg::Sv39PageOffsetBits;
  localparam int unsigned FaultCacheEpochBits = 6;

  // A free-running epoch bounds negative caching independently of traps,
  // branch recovery, new fills, or the software's instruction stream. The
  // memo and completed registered refusals expire within 64 clocks. A refusal
  // copied from the memo on its expiry edge can remain for one further
  // epoch, so negative caching adds at most 128 clocks to visibility.
  logic [FaultCacheEpochBits-1:0] fault_cache_epoch_q;
  logic fault_cache_expire;
  assign fault_cache_expire = &fault_cache_epoch_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) fault_cache_epoch_q <= '0;
    else fault_cache_epoch_q <= fault_cache_epoch_q + 1'b1;
  end

  // ---------------------------------------------------------------------------
  // Bare bypass (translation off).
  // ---------------------------------------------------------------------------
  riscv_pkg::fetch_verdict_t bare_verdict;
  logic [riscv_pkg::PhysAddrBits-1:0] bare_pc;
  // Word 1's page for a crossing window. A PC narrower than PhysAddrBits is
  // zero-extended first, so the page number carries past XLEN.
  logic [PpnBits-1:0] bare_np_ppn;
  assign bare_verdict = riscv_pkg::fetch_verdict(i_pc);
  assign bare_pc = riscv_pkg::PhysAddrBits'(i_pc);
  assign bare_np_ppn = bare_pc[riscv_pkg::PhysAddrBits-1:12] + 1'b1;

`ifndef SYNTHESIS
  // Sample the settled bypass at its consuming edge; continuous struct-field
  // assignments may pass through intermediate values during a PC update.
  always_ff @(posedge i_clk) begin
    if (!$isunknown(i_pc)) begin
      p_bare_verdict_matches_package : assert (bare_verdict == riscv_pkg::fetch_verdict(i_pc));
    end
  end
`endif

  // ---------------------------------------------------------------------------
  // The primary key owns the walk and next-page sample. Both keys share
  // one context. A satp access or any fence filter discards both windows,
  // leaving selective invalidation to the ITLB. Also reject a changed ASID
  // without a pulse, including a walk response on that edge.
  // ---------------------------------------------------------------------------
  localparam bit TwoKeys = FETCH_PAGE_KEYS == 2;
  if (FETCH_PAGE_KEYS != 1 && !TwoKeys) begin : gen_bad_key_count
    initial $error("FETCH_PAGE_KEYS must be 1 or 2");
  end
  // The registered tier bits classify whole pages. The cached range must be
  // 4 KiB aligned, so a page's tier is that of every address in it.
  if ((riscv_pkg::DdrBase % 4096) != 0 || riscv_pkg::DdrCapacityLog2Bytes < 12)
  begin : gen_bad_tier_page
    initial $error("immu: the cached PMA range must be page aligned");
  end

  // Keep the instruction-side copy separate from the data MMU's ASID.
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *)
`endif
  logic [riscv_pkg::AsidBits-1:0] asid_q;
  logic invalidate_ctx;
  if (TwoKeys) begin : gen_asid
    always_ff @(posedge i_clk) begin
      if (i_rst) asid_q <= '0;
      else asid_q <= i_asid;
    end
  end else begin : gen_single_asid
    assign asid_q = '0;
  end
  assign invalidate_ctx = i_tlb_invalidate || (TwoKeys && (i_tlb_flush.en || asid_q != i_asid));

  logic key_valid_q;
  logic [XLEN-1:0] key_va_q;
  // The key's page crossing, &key_va_q[11:2], loaded with the key.
  logic key_cross_q;
  logic key_priv_u_q;
  logic resolved_q;
  logic tag_match;
  logic primary_visible, saved_visible, translated_visible;
  logic capture_en;

  // Compare the full page in parallel with the crossing check below.
  // A crossing PC's bits 11:2 are all ones, so the key matches them
  // exactly when the key itself crosses (key_cross_q), leaving bits 1:0 to
  // compare. A full match implies the same page,
  // so this equals same_page && (!pc_page_cross || key_va_q == i_pc).
  logic pc_page_cross;
  (* keep = "true" *) logic same_page;
  (* keep = "true" *) logic pc_cross_key_ok;
  logic pc_low_ok, pc_match;

  assign pc_cross_key_ok = key_cross_q && (key_va_q[1:0] == i_pc[1:0]);
  assign pc_low_ok = !pc_page_cross || pc_cross_key_ok;
  assign pc_match = same_page && pc_low_ok;

  assign tag_match = key_valid_q && (key_priv_u_q == i_priv_u) && pc_match;
  assign primary_visible = i_active && !invalidate_ctx && tag_match && resolved_q;
  assign translated_visible = primary_visible || saved_visible;
  assign capture_en = i_active && !invalidate_ctx && !translated_visible;

  logic [VpnBits-1:0] pc_vpn;
  logic pc_noncanon;
  logic [NpBits-1:0] pc_np_va;
  logic [9:0] pc_plus4_lo;
  // Preserve unknown Sv39 bits above XLEN in the narrow Bare-only proof,
  // while selecting the same VPN bits for ordinary Sv39 configurations.
  assign pc_vpn = VpnBits'({{VpnBits{1'bx}}, i_pc} >> 12);
  assign pc_noncanon = !riscv_pkg::sv39_va_canonical(i_pc);
  assign pc_page_cross = i_pc_page_cross;
  assign pc_np_va = i_pc[XLEN-1:12] + 1'b1;
  assign pc_plus4_lo = i_pc[11:2] + 1'b1;

  // Register the next-page VA for timing. np_sample_matches must confirm it
  // belongs to the live PC before use.
  logic [NpBits-1:0] np_va_q;
  logic np_sample_matches;
  logic np_noncanon;
  assign np_sample_matches = key_valid_q && (key_va_q == i_pc) && (np_va_q == pc_np_va);
  assign np_noncanon = !riscv_pkg::sv39_va_canonical({np_va_q, 12'h000});

  // ---------------------------------------------------------------------------
  // Outstanding walk. Install and memo updates require walk_resp_matches.
  // ---------------------------------------------------------------------------
  logic walk_outstanding_q;
  logic [VpnBits-1:0] walk_vpn_q;
  logic [XLEN-1:0] walk_key_va_q;
  logic walk_key_priv_u_q;
  logic walk_recheck_q;
  logic walk_resp_arrived;
  logic walk_resp_matches;
  logic resp_for_live_key;
  // Declared here for resp_for_live_key; assigned with the ITLB and the memo.
  logic walk_resp_leaf;
  logic walk_memo_ok_q;  // the walk in flight was accepted after the last full flush

  assign walk_resp_arrived = i_walk_resp_valid && walk_outstanding_q;
  assign walk_resp_matches = walk_resp_arrived && (i_walk_resp.vpn == walk_vpn_q);
  // Svvptc: a refusal from a walk accepted before the most recent full flush
  // may predate the PTE stores that flush ordered. It never resolves the
  // live key; the window walks again after the recheck cycle. A leaf still
  // bypasses, since a stale valid PTE is permitted.
  assign resp_for_live_key = walk_resp_matches && (walk_resp_leaf || walk_memo_ok_q) &&
      i_active && !invalidate_ctx && tag_match &&
      (walk_key_va_q == key_va_q) && (walk_key_priv_u_q == key_priv_u_q);

  // ---------------------------------------------------------------------------
  // Two-port ITLB: current PC and the registered next-page sample.
  // ---------------------------------------------------------------------------
  logic [1:0][VpnBits-1:0] tlb_vpn;
  logic [1:0] tlb_hit;
  logic [1:0][PpnBits-1:0] tlb_ppn;
  logic [1:0] tlb_hi_nonzero;
  logic [1:0] tlb_r, tlb_w, tlb_x, tlb_u, tlb_d;
  logic [1:0][1:0] tlb_level;
  // ITLB permission and PMA checks are computed per entry, for timing.
  logic [1:0] tlb_fetch_perm_fault, tlb_fetch_pma_bad, tlb_fetch_next_pma_bad;
  logic [1:0] tlb_fetch_next_ok;
  logic [1:0][PpnBits-1:0] tlb_fetch_next_ppn;
  // The hit's stored PPN bits and superpage size, for the word-1 page that
  // joins its VA bits after the capture.
  logic [1:0][PpnBits-1:0] tlb_ppn_own;
  logic [1:0] tlb_giga, tlb_mega;
  logic tlb_install;

  // The hit's Svpbmt field: a nonzero one makes the page unfetchable (the
  // ITLB's per-entry fetch checks apply it; the walk response is checked
  // below).
  logic [1:0][1:0] tlb_pbmt;
  assign tlb_vpn[0] = pc_vpn;
  assign tlb_vpn[1] = VpnBits'({{VpnBits{1'bx}}, np_va_q});
  // An NC/IO no-alias refusal carries leaf permissions. Keep that leaf in
  // the ITLB: PBMT refuses fetch after the live privilege and execute checks.
  assign walk_resp_leaf = ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) ||
        ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) &&
         (i_walk_resp.pbmt != riscv_pkg::PbmtPma)));
  assign tlb_install = walk_resp_matches && walk_resp_leaf && !invalidate_ctx;

  // With two windows the local ASID catches up on the invalidation
  // edge. A mismatch prevents both capture and installation, so the
  // first usable lookup already has the new ASID. A single window has
  // no such mismatch check and reads the live ASID directly.
  wire [riscv_pkg::AsidBits-1:0] lookup_asid = TwoKeys ? asid_q : i_asid;
  dtlb #(
      .NUM_ENTRIES    (NUM_ENTRIES),
      .NUM_PORTS      (2),
      .FETCH_VERDICTS (1'b1),
      .DATA_VERDICTS  (1'b0),
      .PPN_SELECT_TREE(1'b1)
  ) u_itlb (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_flush(i_tlb_flush),
      .i_asid(lookup_asid),
      .i_install_valid(tlb_install),
      .i_install(i_walk_resp),
      .i_lookup_vpn(tlb_vpn),
      .o_hit(tlb_hit),
      .o_ppn(tlb_ppn),
      .o_ppn_hi_nonzero(tlb_hi_nonzero),
      .o_perm_r(tlb_r),
      .o_perm_w(tlb_w),
      .o_perm_x(tlb_x),
      .o_perm_u(tlb_u),
      .o_perm_d(tlb_d),
      .o_level(tlb_level),
      .o_pbmt(tlb_pbmt),
      .o_rvy(),  // RVY: fetch does not read the capability field
`ifdef FROST_RVY
      .o_y_store_refused(),
      .o_y_load_stale(),
      .o_y_load_clear(),
`endif
      .o_device_page(),  // fetch never reaches a device window
      // The data MMU's leaf checks; fetch uses its own.
      .i_perm_store('0),
      .i_perm_priv_u(1'b0),
      .i_perm_sum(1'b0),
      .i_perm_mxr(1'b0),
      .i_perm_atomic('0),
      .o_perm_ok(),
      .o_atomic_page(),
      .o_clean_hit(),
      .i_verdict_invalidate(1'b0),
      .o_entry_valid(),
      .o_entry_vpn(),
      .o_entry_level(),
      .o_entry_ppn(),
      .o_entry_ppn_hi_nonzero(),
      .o_entry_load_ok(),
      .o_entry_store_ok(),
      .o_entry_device(),
      .o_entry_pbmt_io(),
      .o_entry_atomic_ok(),
      .o_entry_whole_leaf(),
      .i_fetch_priv_u(i_priv_u),
      .o_fetch_perm_fault(tlb_fetch_perm_fault),
      .o_fetch_pma_bad(tlb_fetch_pma_bad),
      .o_fetch_next_pma_bad(tlb_fetch_next_pma_bad),
      .o_fetch_next_ok(tlb_fetch_next_ok),
      .o_fetch_next_ppn(tlb_fetch_next_ppn),
      .o_ppn_own(tlb_ppn_own),
      .o_giga(tlb_giga),
      .o_mega(tlb_mega)
  );

  // ---------------------------------------------------------------------------
  // One-entry memo of the last faulting walk without a leaf (resp_refused).
  // Its fault depends on the page tables, not on privilege, so the memo carries no
  // privilege tag. It holds a fault only until the next epoch expiry,
  // invalidate or full pipeline flush (Svvptc). Expiry also bounds the
  // lifetime of a wrong-path refusal that never causes a trap. A fetch that
  // uses the memo on the correct path traps, and that trap clears it, so a
  // memo entry raises at most one fault,
  // and the refetch after the handler walks again. A walk accepted before a
  // flush may read a PTE older than the stores the flush ordered, so its
  // fault does not fill the memo either. The xRET that returns from a
  // handler waits for committed stores to drain, so a walk accepted after
  // it observes the handler's PTE stores.
  // ---------------------------------------------------------------------------
  logic memo_valid_q;
  logic [VpnBits-1:0] memo_vpn_q;
  logic memo_page_q;
  logic resp_refused;
  assign resp_refused = walk_resp_matches && walk_memo_ok_q && !walk_resp_leaf && !invalidate_ctx;

  always_ff @(posedge i_clk) begin
    if (i_rst || i_full_flush) walk_memo_ok_q <= 1'b0;
    else if (o_walk_req_valid && i_walk_req_ready) walk_memo_ok_q <= 1'b1;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate_ctx || i_full_flush || fault_cache_expire) begin
      memo_valid_q <= 1'b0;
    end else if (resp_refused) begin
      memo_valid_q <= 1'b1;
      memo_vpn_q   <= i_walk_resp.vpn;
      memo_page_q  <= (i_walk_resp.fault_kind == riscv_pkg::DFAULT_PAGE);
    end
  end

  // ---------------------------------------------------------------------------
  // Resolve one translated page. The walk response bypasses into the result
  // only when the walk's saved key matches the live tag (resp_for_live_key). A
  // stale response still fills the ITLB or memo for the recheck cycle to pick
  // up, but it cannot make another key's payload visible.
  // ---------------------------------------------------------------------------
  function automatic logic [PpnBits-1:0] ppn_from_resp(input riscv_pkg::ptw_resp_t resp,
                                                       input logic [VpnBits-1:0] vpn);
    unique case (resp.level)
      2'd2: ppn_from_resp = {resp.ppn[PpnBits-1:18], vpn[17:0]};
      2'd1: ppn_from_resp = {resp.ppn[PpnBits-1:9], vpn[8:0]};
      default: ppn_from_resp = resp.ppn[PpnBits-1:0];
    endcase
  endfunction
  // A response's stored PPN bits, zero where a superpage takes VA bits.
  function automatic logic [PpnBits-1:0] own_from_resp(input riscv_pkg::ptw_resp_t resp);
    unique case (resp.level)
      2'd2: own_from_resp = {resp.ppn[PpnBits-1:18], 18'd0};
      2'd1: own_from_resp = {resp.ppn[PpnBits-1:9], 9'd0};
      default: own_from_resp = resp.ppn[PpnBits-1:0];
    endcase
  endfunction

  typedef struct packed {
    logic resolved;
    logic fault;
    logic page;
    logic [PpnBits-1:0] ppn;
    // ppn in parts: the stored bits and the superpage size whose VA bits it
    // joins (the dtlb's o_ppn_own, o_giga and o_mega, or the response's).
    logic [PpnBits-1:0] own;
    logic giga;
    logic mega;
    logic hi_nonzero;
    logic [1:0] level;
    logic clean_hit;
  } port_res_t;

  // Hits use ITLB permission and PMA checks; walk responses are checked here.
  function automatic port_res_t resolve_port(
      input logic noncanon, input logic [VpnBits-1:0] vpn, input logic hit,
      input logic [PpnBits-1:0] ppn, input logic [PpnBits-1:0] ppn_own, input logic giga,
      input logic mega, input logic hi_nonzero, input logic tlb_perm_fault, input logic tlb_pma_bad,
      input logic [1:0] level, input logic priv_u, input logic invalidate, input logic resp_valid,
      input riscv_pkg::ptw_resp_t resp, input logic memo_valid, input logic [VpnBits-1:0] memo_vpn,
      input logic memo_page);
    port_res_t r;
    logic resp_match, use_resp_leaf, hit_valid, memo_match;
    logic resp_hi_nonzero, resp_perm_ok, resp_pma_bad;
    logic [PpnBits-1:0] resp_page_ppn;
    (* keep = "true" *) logic non_hit_fault, non_hit_page;
    logic non_hit_clean;
    logic e_hi_nonzero;
    logic [PpnBits-1:0] e_ppn;
    logic [1:0] e_level;
    begin
      r = '0;
      resp_match = resp_valid && !invalidate && (resp.vpn == vpn);
      use_resp_leaf = resp_match && ((resp.fault_kind == riscv_pkg::DFAULT_NONE) ||
          ((resp.fault_kind == riscv_pkg::DFAULT_ACCESS) && (resp.pbmt != riscv_pkg::PbmtPma)));
      hit_valid = hit && !invalidate;
      memo_match = memo_valid && !invalidate && (memo_vpn == vpn);
      resp_hi_nonzero = |(riscv_pkg::XLEN'(resp.ppn) >> PpnBits);
      resp_page_ppn = ppn_from_resp(resp, vpn);
      resp_perm_ok = resp.perm_x && (resp.perm_u == priv_u);
      // Instruction fetch from an NC or IO page (Svpbmt) is an access fault.
      resp_pma_bad = resp_hi_nonzero || (resp.pbmt != riscv_pkg::PbmtPma) ||
          !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({resp_page_ppn, 12'h000}));

      // Form the response/memo candidate independently of the ITLB hit.
      // Apply the selected entry's permission/PMA verdict in the final mux.
      non_hit_fault = resp_match ? (!use_resp_leaf || !resp_perm_ok || resp_pma_bad) : memo_match;
      non_hit_page = resp_match ?
          (use_resp_leaf ? !resp_perm_ok : (resp.fault_kind == riscv_pkg::DFAULT_PAGE)) :
          (memo_match && memo_page);
      non_hit_clean = use_resp_leaf && resp_perm_ok && !resp_pma_bad;

      if (use_resp_leaf && !hit_valid) begin
        e_hi_nonzero = resp_hi_nonzero;
        e_ppn = resp_page_ppn;
        e_level = resp.level;
        r.own = own_from_resp(resp);
        r.giga = resp.level == 2'd2;
        r.mega = resp.level == 2'd1;
      end else begin
        e_hi_nonzero = hi_nonzero;
        e_ppn = ppn;
        e_level = level;
        r.own = ppn_own;
        r.giga = giga;
        r.mega = mega;
      end
      r.ppn = e_ppn;
      r.hi_nonzero = e_hi_nonzero;
      r.level = e_level;
      r.resolved = noncanon || hit_valid || resp_match || memo_match;
      r.fault = noncanon || (hit_valid ? (tlb_perm_fault || tlb_pma_bad) : non_hit_fault);
      r.page = noncanon || (hit_valid ? tlb_perm_fault : non_hit_page);
      r.clean_hit = !noncanon && (hit_valid ? !(tlb_perm_fault || tlb_pma_bad) : non_hit_clean);
      resolve_port = r;
    end
  endfunction

  port_res_t res0, res1;
  assign res0 = resolve_port(
      pc_noncanon,
      pc_vpn,
      tlb_hit[0],
      tlb_ppn[0],
      tlb_ppn_own[0],
      tlb_giga[0],
      tlb_mega[0],
      tlb_hi_nonzero[0],
      tlb_fetch_perm_fault[0],
      tlb_fetch_pma_bad[0],
      tlb_level[0],
      i_priv_u,
      invalidate_ctx,
      resp_for_live_key,
      i_walk_resp,
      memo_valid_q,
      memo_vpn_q,
      memo_page_q
  );
  assign res1 = resolve_port(
      np_noncanon,
      VpnBits'({
        {VpnBits{1'bx}}, np_va_q
      }),
      tlb_hit[1],
      tlb_ppn[1],
      tlb_ppn_own[1],
      tlb_giga[1],
      tlb_mega[1],
      tlb_hi_nonzero[1],
      tlb_fetch_perm_fault[1],
      tlb_fetch_pma_bad[1],
      tlb_level[1],
      i_priv_u,
      invalidate_ctx,
      resp_for_live_key,
      i_walk_resp,
      memo_valid_q,
      memo_vpn_q,
      memo_page_q
  );

`ifndef SYNTHESIS
  // Per-entry checks must equal checks of the selected hit's fields.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    for (int p = 0; p < 2; p++) begin
      if (tlb_hit[p] && !$isunknown(
              {tlb_x[p], tlb_u[p], tlb_hi_nonzero[p], tlb_ppn[p], i_priv_u,
               tlb_fetch_perm_fault[p], tlb_fetch_pma_bad[p], tlb_pbmt[p]}
          )) begin
        p_itlb_fetch_verdicts_exact :
        assert (tlb_fetch_perm_fault[p] == !(tlb_x[p] && (tlb_u[p] == i_priv_u)) &&
                tlb_fetch_pma_bad[p] ==
                (tlb_hi_nonzero[p] || (tlb_pbmt[p] != 2'd0) || !riscv_pkg::pma_fetch_ok(
            riscv_pkg::XLEN'({tlb_ppn[p], 12'h000})
        )));
      end
    end
  end
`endif

  // ITLB entries resolve superpage successors before winner selection.
  // Walk responses form a separate candidate; an ITLB hit has priority.
  // At the superpage end, port 1 resolves the successor VPN.
  logic resp_super_end;
  logic resp_super_ok;
  logic [PpnBits-1:0] resp_ppn, resp_super_ppn;
  logic super_next_ok;
  logic [PpnBits-1:0] super_next_ppn;
  logic super_next_pma_bad;
  logic resp_super_pma_bad;
  logic res0_from_tlb;
  assign res0_from_tlb = tlb_hit[0] && !invalidate_ctx;
  assign resp_ppn = ppn_from_resp(i_walk_resp, pc_vpn);
  always_comb begin
    unique case (i_walk_resp.level)
      2'd2: begin
        resp_super_end = &pc_vpn[17:0];
        resp_super_ppn = {resp_ppn[PpnBits-1:18], pc_vpn[17:0] + 18'd1};
      end
      2'd1: begin
        resp_super_end = &pc_vpn[8:0];
        resp_super_ppn = {resp_ppn[PpnBits-1:9], pc_vpn[8:0] + 9'd1};
      end
      default: begin
        resp_super_end = 1'b1;
        resp_super_ppn = resp_ppn;
      end
    endcase
  end
  assign resp_super_ok = resp_for_live_key && (i_walk_resp.vpn == pc_vpn) &&
      (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) && i_walk_resp.perm_x &&
      (i_walk_resp.perm_u == i_priv_u) && !(|(riscv_pkg::XLEN'(i_walk_resp.ppn) >> PpnBits)) &&
      (i_walk_resp.pbmt == riscv_pkg::PbmtPma) && riscv_pkg::pma_fetch_ok(
      riscv_pkg::XLEN'({resp_ppn, 12'h000})
  ) && !resp_super_end;
  assign super_next_ok = !pc_noncanon && !invalidate_ctx &&
      (tlb_fetch_next_ok[0] || (!tlb_hit[0] && resp_super_ok));
  assign super_next_ppn = res0_from_tlb ? tlb_fetch_next_ppn[0] : resp_super_ppn;
  // super_next_ppn in parts for word 1's capture: the stored bits and the
  // superpage size whose low VA bits the next VPN supplies.
  logic [PpnBits-1:0] super_next_own;
  logic super_next_giga, super_next_mega;
  assign super_next_own = res0_from_tlb ? tlb_ppn_own[0] : own_from_resp(i_walk_resp);
  assign super_next_giga = res0_from_tlb ? tlb_giga[0] : (i_walk_resp.level == 2'd2);
  assign super_next_mega = res0_from_tlb ? tlb_mega[0] : (i_walk_resp.level == 2'd1);
  assign resp_super_pma_bad = !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({resp_super_ppn, 12'h000}));
  assign super_next_pma_bad = res0_from_tlb ? tlb_fetch_next_pma_bad[0] : resp_super_pma_bad;
`ifndef SYNTHESIS
  `define IMMU_CHECK_SUCCESSOR
`elsif IMMU_SUCCESSOR_LOCAL_PROOF
  `define IMMU_CHECK_SUCCESSOR
`endif
`ifdef IMMU_CHECK_SUCCESSOR
  logic ref_super_end;
  logic [PpnBits-1:0] ref_super_ppn;
  always_comb begin
    case (res0.level)
      2'd2: begin
        ref_super_end = &pc_vpn[17:0];
        ref_super_ppn = {res0.ppn[PpnBits-1:18], pc_vpn[17:0] + 18'd1};
      end
      2'd1: begin
        ref_super_end = &pc_vpn[8:0];
        ref_super_ppn = {res0.ppn[PpnBits-1:9], pc_vpn[8:0] + 9'd1};
      end
      default: begin
        ref_super_end = 1'b1;
        ref_super_ppn = res0.ppn;
      end
    endcase
  end
`ifdef FORMAL
  always_comb begin
`elsif SYNTHESIS
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    // Proofs have no unknown bits, so they check these in every state.
`ifndef FORMAL
    if (!$isunknown({super_next_ok, res0.clean_hit, ref_super_end}))
`endif
    begin
      p_super_next_eligibility_exact : assert (super_next_ok == (res0.clean_hit && !ref_super_end));
    end
`ifdef FORMAL
    if (super_next_ok) begin
`else
    if (super_next_ok && !$isunknown({super_next_pma_bad, super_next_ppn})) begin
`endif
      p_super_next_ppn_exact : assert (super_next_ppn == ref_super_ppn);
      p_super_next_pma_exact :
      assert (super_next_pma_bad == !riscv_pkg::pma_fetch_ok(
          riscv_pkg::XLEN'({super_next_ppn, 12'h000})
      ));
    end
  end
`endif
  `undef IMMU_CHECK_SUCCESSOR

  // ---------------------------------------------------------------------------
  // Tag and result capture. The key and its result always load together.
  // ---------------------------------------------------------------------------
  logic [riscv_pkg::PhysAddrBits-1:0] pa0_d, pa0_q;
  logic [PpnBits-1:0] pa1_own_d;
  logic pa1_giga_d, pa1_mega_d;
  logic resolved_d, f0_d, f0p_d, after_ok_d;
  logic miss0_d;
  logic resolved1;
  // The registered next-page verdict is known: the sample matches the live PC
  // and port 1 resolved it.
  logic nb_known;
  assign nb_known = np_sample_matches && res1.resolved;

  // Word 1's fault and its cause (f1_q, f1p_q), its VA placeholder select
  // (pa1_use_va_q) and the neighbor miss (miss1_q) are formed below, beside
  // their registers.
  always_comb begin
    // A miss (no hit, response or memo) carries no page: keep the previous
    // primary page, so a walk never changes the presented PA tier. A fault
    // implies res0.resolved.
    pa0_d = res0.fault ? bare_pc :
        {res0.resolved ? res0.ppn : pa0_q[riscv_pkg::PhysAddrBits-1:12], i_pc[11:0]};
    // Word 1's page for a crossing window, in parts: the read side joins
    // np_va_q's low bits for a superpage, after the capture. A key that stays
    // in its page reads pa0_q instead, so these need no page-cross select.
    pa1_own_d = super_next_ok ? super_next_own : (np_sample_matches ? res1.own : '0);
    pa1_giga_d = super_next_ok ? super_next_giga : (np_sample_matches && res1.giga);
    pa1_mega_d = super_next_ok ? super_next_mega : (np_sample_matches && res1.mega);
    f0_d = res0.fault;
    f0p_d = res0.page;
    after_ok_d = 1'b1;
    miss0_d = !res0.resolved;
    resolved1 = 1'b1;

    // A first-word fault determines the architectural outcome even while the
    // neighbor is missing; word 1 then takes a fault-marked VA placeholder
    // (below), so no unvalidated physical read is authorized.
    if (pc_page_cross && !super_next_ok && !nb_known) resolved1 = res0.fault;
    resolved_d = res0.resolved && resolved1;
    after_ok_d = (pa0_d[11:5] != 7'h7F) || (pa0_d[4:2] == 3'b111);
  end

  // Capture the port change alongside the translation. Keep both fault
  // outputs and both physical address decoders off the live PC select.
  // A resolved crossing uses the successor of the first leaf or a known
  // neighbour. Unresolved captures cannot issue a fetch.
  logic split_tier_q;
  logic cached0_d;
  assign cached0_d = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({res0.ppn, 12'b0}));
  // The primary retains its previous tier on a miss. A fault
  // presents a VA placeholder instead. Resolve those alternatives
  // independently of the physical page decoder.
  logic pa0_cached_q, use_tier_q, fallback_cached_q;
  logic placeholder_cached;
  assign placeholder_cached = riscv_pkg::pma_cached_ok(
      riscv_pkg::XLEN'({bare_pc[riscv_pkg::PhysAddrBits-1:12], 12'b0})
  );
  // Capture each page tier beside the conditions for using it. Even
  // a missing first page uses the resolver's tier here, while pa0_cached_q
  // holds its old value. Only a fault-free crossing can change providers.
  logic split_first_q, super_cached_q, neighbor_cached_q;
  logic super_cached_d, neighbor_cached_d;
  logic check_super_q, check_neighbor_q;
  assign super_cached_d = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({super_next_ppn, 12'b0}));
  assign neighbor_cached_d = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({res1.ppn, 12'b0}));
  assign pa0_cached_q = use_tier_q ? split_first_q : fallback_cached_q;
  assign split_tier_q = (check_super_q && (split_first_q != super_cached_q)) ||
      (check_neighbor_q && (split_first_q != neighbor_cached_q));

  logic [PpnBits-1:0] pa1_own_q;
  logic pa1_giga_q, pa1_mega_q;
  logic f0_q, f0p_q, f1_q, f1p_q, after_ok_q;
  logic miss0_q, miss1_q;
  // A next-page lookup fault uses its sampled VA. The address selector
  // captures with word 1's page and holds with it when visibility is
  // invalidated.
  logic pa1_use_va_q;
  // Word 1's page. A crossing key's page joins np_va_q's low 18 bits for a
  // gigapage and its low 9 for a megapage (np_va_q loads with the key, and
  // np_sample_matches leaves it unchanged); any other key's word 1 lies in
  // pa0_q's page, chosen by key_cross_q. o_pa1 selects the same pages with
  // the live page-end bit; pa1_ppn is the reference for its checks.
  logic [PpnBits-1:0] pa1_join, pa1_ppn;
  always_comb begin
    pa1_join = pa1_own_q;
    if (pa1_giga_q) pa1_join[17:0] = pa1_join[17:0] | np_va_q[17:0];
    if (pa1_mega_q) pa1_join[8:0] = pa1_join[8:0] | np_va_q[8:0];
  end
  assign pa1_ppn = !key_cross_q ? pa0_q[riscv_pkg::PhysAddrBits-1:12] :
      pa1_use_va_q ? np_va_q[PpnBits-1:0] : pa1_join;

  // ---------------------------------------------------------------------------
  // Next state of f1_q, f1p_q, pa1_use_va_q and miss1_q. Each takes the
  // first-word fault (res0.fault, or its cause res0.page for f1p_q), the last
  // verdict the ITLB settles, and the superpage successor (super_next_ok, and
  // for f1_q its PMA verdict). Everything else
  // (the capture or hold choice, the flush clear, the crossing, the
  // next-page verdict and the held value) is formed first, so these three
  // late terms meet the rest in one final LUT per register. The registers
  // load the next state on every clock and reset at the flop.
  //
  // f1_q, f1p_q and miss1_q clear on a deactivation, an invalidate, a full flush,
  // or the epoch expiry of a completed refusal. pa1_use_va_q holds on a
  // deactivation or an invalidate, and the flush and expiry leave its capture
  // or hold unchanged.
  // On a capture, a crossing window takes word 1's verdict from the
  // superpage successor first, then from the known next-page result, and
  // otherwise from the first word, whose fault and cause stand in for the
  // missing neighbor; the successor's cause is never a page fault. A neighbor still missing behind a clean first word is miss1.
  // ---------------------------------------------------------------------------
  logic capture_clear;
  logic capture_take, capture_hold;
  assign capture_clear = i_full_flush || (fault_cache_expire && resolved_q && (f0_q || f1_q));
  assign capture_take  = capture_en && !capture_clear;
  assign capture_hold  = i_active && !invalidate_ctx && !capture_en && !capture_clear;

  // f1: with the successor, its PMA verdict; otherwise res0.fault when
  // f1_take_fault, else f1_fixed.
  (* keep = "true" *)logic f1_take_succ;
  (* keep = "true" *)logic f1_take_fault;
  (* keep = "true" *)logic f1_fixed;
  assign f1_take_succ = capture_take && pc_page_cross;
  assign f1_take_fault = capture_take && !(pc_page_cross && nb_known);
  assign f1_fixed = (capture_hold && f1_q) || (f1_take_succ && nb_known && res1.fault);

  // f1p: zero with the successor; otherwise res0.page when f1_take_fault,
  // else f1p_fixed.
  (* keep = "true" *) logic f1p_fixed;
  assign f1p_fixed = (capture_hold && f1p_q) || (f1_take_succ && nb_known && res1.page);

  // pa1_use_va: zero with the successor; otherwise res0.fault when
  // pa1_take_fault, else pa1_fixed.
  (* keep = "true" *)logic pa1_take_succ;
  (* keep = "true" *)logic pa1_take_fault;
  (* keep = "true" *)logic pa1_fixed;
  assign pa1_take_succ = capture_en && pc_page_cross;
  assign pa1_take_fault = pa1_take_succ && !nb_known;
  assign pa1_fixed = capture_en ? (pa1_take_succ && nb_known && res1.fault) : pa1_use_va_q;

  // miss1: held, or a capture of a crossing whose neighbor is unknown behind
  // a resolved first word, when that word is clean and has no successor.
  (* keep = "true" *)logic miss1_hold;
  (* keep = "true" *)logic miss1_take;
  assign miss1_hold = capture_hold && miss1_q;
  assign miss1_take = capture_take && pc_page_cross && np_sample_matches && !res1.resolved &&
      res0.resolved;

  logic f1_next, f1p_next, pa1_use_va_next, miss1_next;
`ifdef FROST_XILINX_PRIMS
  // I0 res0.fault, I1 super_next_ok, I2 super_next_pma_bad, I3 f1_take_succ,
  // I4 f1_take_fault, I5 f1_fixed: (I3 && I1) ? I2 : (I4 ? I0 : I5).
  (* dont_touch = "true" *)
  LUT6 #(
      .INIT(64'hE2AAF3FFE2AAC000)
  ) u_f1_next (
      .I0(res0.fault),
      .I1(super_next_ok),
      .I2(super_next_pma_bad),
      .I3(f1_take_succ),
      .I4(f1_take_fault),
      .I5(f1_fixed),
      .O (f1_next)
  );
  // I0 res0.page, I1 super_next_ok, I2 f1_take_succ, I3 f1_take_fault,
  // I4 f1p_fixed: (I2 && I1) ? 0 : (I3 ? I0 : I4).
  (* dont_touch = "true" *)
  LUT5 #(
      .INIT(32'h2A3F2A00)
  ) u_f1p_next (
      .I0(res0.page),
      .I1(super_next_ok),
      .I2(f1_take_succ),
      .I3(f1_take_fault),
      .I4(f1p_fixed),
      .O (f1p_next)
  );
  // I0 res0.fault, I1 super_next_ok, I2 pa1_take_succ, I3 pa1_take_fault,
  // I4 pa1_fixed: (I2 && I1) ? 0 : (I3 ? I0 : I4).
  (* dont_touch = "true" *)
  LUT5 #(
      .INIT(32'h2A3F2A00)
  ) u_pa1_use_va_next (
      .I0(res0.fault),
      .I1(super_next_ok),
      .I2(pa1_take_succ),
      .I3(pa1_take_fault),
      .I4(pa1_fixed),
      .O (pa1_use_va_next)
  );
  // I0 res0.fault, I1 super_next_ok, I2 miss1_hold, I3 miss1_take:
  // I2 || (I3 && !I0 && !I1).
  (* dont_touch = "true" *)
  LUT4 #(
      .INIT(16'hF1F0)
  ) u_miss1_next (
      .I0(res0.fault),
      .I1(super_next_ok),
      .I2(miss1_hold),
      .I3(miss1_take),
      .O (miss1_next)
  );
`else
  assign f1_next = (f1_take_succ && super_next_ok) ? super_next_pma_bad :
      (f1_take_fault ? res0.fault : f1_fixed);
  assign f1p_next = (f1_take_succ && super_next_ok) ? 1'b0 :
      (f1_take_fault ? res0.page : f1p_fixed);
  assign pa1_use_va_next = (pa1_take_succ && super_next_ok) ? 1'b0 :
      (pa1_take_fault ? res0.fault : pa1_fixed);
  assign miss1_next = miss1_hold || (miss1_take && !res0.fault && !super_next_ok);
`endif

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f1_q <= 1'b0;
      f1p_q <= 1'b0;
      pa1_use_va_q <= 1'b0;
      miss1_q <= 1'b0;
    end else begin
      f1_q <= f1_next;
      f1p_q <= f1p_next;
      pa1_use_va_q <= pa1_use_va_next;
      miss1_q <= miss1_next;
    end
  end

`ifdef IMMU_CAPTURE_NEXT_LOCAL_PROOF
  // The capture's reference form: word 1's verdicts selected in priority
  // order, then the register's clear, capture or hold. The next states above
  // must equal it for every register state and input.
  logic f_f1_d, f_f1p_d, f_pa1_use_va_d, f_miss1_d;
  logic f_f1_next, f_f1p_next, f_pa1_use_va_next, f_miss1_next;
  logic f_resolved1;
  always_comb begin
    f_resolved1 = 1'b1;
    f_f1_d = res0.fault;
    f_f1p_d = res0.page;
    f_pa1_use_va_d = 1'b0;
    f_miss1_d = 1'b0;
    if (pc_page_cross) begin
      if (super_next_ok) begin
        f_f1_d  = super_next_pma_bad;
        f_f1p_d = 1'b0;
      end else if (np_sample_matches && res1.resolved) begin
        f_pa1_use_va_d = res1.fault;
        f_f1_d = res1.fault;
        f_f1p_d = res1.page;
      end else begin
        f_f1_d = res0.fault;
        f_f1p_d = res0.page;
        f_resolved1 = res0.fault;
        f_pa1_use_va_d = res0.fault;
        f_miss1_d = np_sample_matches && res0.resolved && !res0.fault;
      end
    end
    f_pa1_use_va_next = pa1_use_va_q;
    f_f1_next = f1_q;
    f_f1p_next = f1p_q;
    f_miss1_next = miss1_q;
    if (!i_active || invalidate_ctx) begin
      f_f1_next = 1'b0;
      f_f1p_next = 1'b0;
      f_miss1_next = 1'b0;
    end else if (capture_en) begin
      f_pa1_use_va_next = f_pa1_use_va_d;
      f_f1_next = f_f1_d;
      f_f1p_next = f_f1p_d;
      f_miss1_next = f_miss1_d;
    end
    if (i_full_flush || (fault_cache_expire && resolved_q && (f0_q || f1_q))) begin
      f_f1_next = 1'b0;
      f_f1p_next = 1'b0;
      f_miss1_next = 1'b0;
    end
    p_f1_next_exact : assert (f1_next == f_f1_next);
    p_f1p_next_exact : assert (f1p_next == f_f1p_next);
    p_resolved_d_exact : assert (resolved_d == (res0.resolved && f_resolved1));
    p_pa1_use_va_next_exact : assert (pa1_use_va_next == f_pa1_use_va_next);
    p_miss1_next_exact : assert (miss1_next == f_miss1_next);
  end
`endif

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      key_valid_q <= 1'b0;
      key_va_q <= '0;
      key_cross_q <= 1'b0;
      key_priv_u_q <= 1'b0;
      np_va_q <= '0;
      resolved_q <= 1'b0;
      miss0_q <= 1'b0;
      pa0_q <= '0;
      use_tier_q <= 1'b0;
      fallback_cached_q <= riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(0));
      split_first_q <= 1'b0;
      super_cached_q <= 1'b0;
      neighbor_cached_q <= 1'b0;
      check_super_q <= 1'b0;
      check_neighbor_q <= 1'b0;
      pa1_own_q <= '0;
      pa1_giga_q <= 1'b0;
      pa1_mega_q <= 1'b0;
      f0_q <= 1'b0;
      f0p_q <= 1'b0;
      after_ok_q <= 1'b0;
    end else if (!i_active || invalidate_ctx) begin
      key_valid_q <= 1'b0;
      resolved_q <= 1'b0;
      miss0_q <= 1'b0;
      f0_q <= 1'b0;
      f0p_q <= 1'b0;
      after_ok_q <= 1'b0;
    end else if (capture_en) begin
      key_valid_q <= 1'b1;
      key_va_q <= i_pc;
      key_cross_q <= pc_page_cross;
      key_priv_u_q <= i_priv_u;
      np_va_q <= pc_np_va;
      resolved_q <= resolved_d;
      miss0_q <= miss0_d;
      pa0_q <= pa0_d;
      use_tier_q <= res0.resolved && !res0.fault;
      fallback_cached_q <= res0.fault ? placeholder_cached : pa0_cached_q;
      split_first_q <= cached0_d;
      super_cached_q <= super_cached_d;
      neighbor_cached_q <= neighbor_cached_d;
      check_super_q <= pc_page_cross && !res0.fault && super_next_ok && !super_next_pma_bad;
      check_neighbor_q <= pc_page_cross && !res0.fault && !super_next_ok && !res1.fault;
      pa1_own_q <= pa1_own_d;
      pa1_giga_q <= pa1_giga_d;
      pa1_mega_q <= pa1_mega_d;
      f0_q <= f0_d;
      f0p_q <= f0p_d;
      after_ok_q <= after_ok_d;
    end
    // A full flush drops verdicts even when a refusal arrives on this edge.
    // Epoch expiry drops a completed refusal without disturbing held clean hits.
    // Partial fault bits do not expire: they are not visible, and clearing
    // them could discard each first-page response aligned with an expiry.
    // If a clean retarget is captured as an old refusal expires, clear wins
    // and that capture retries on the next clock.
    // Only validity and fault bits change, keeping both terms off the
    // address-capture path. Bare fetches continue to use the direct bypass.
    if (!i_rst && (i_full_flush || (fault_cache_expire && resolved_q && (f0_q || f1_q)))) begin
      resolved_q <= 1'b0;
      miss0_q <= 1'b0;
      f0_q <= 1'b0;
      f0p_q <= 1'b0;
    end
  end

  // ---------------------------------------------------------------------------
  // Keep a second resolved window. Save the joined pages, so neither an
  // ITLB search nor a superpage join lies between the live PC and a hit.
  // A miss always uses the original capture path. If the saved key was
  // used last it stays put, otherwise the old primary moves into its slot.
  // A capture in a resident bank replaces that bank regardless of recency.
  // This includes changing the starting parcel of a crossing.
  // ---------------------------------------------------------------------------
  typedef struct packed {
    logic [NpBits-1:0] vpn;
    logic cross_page;
    logic [1:0] low;
    logic [PpnBits-1:0] ppn0, ppn1;
    logic f0, f0p, f1, f1p;
    logic split;
    logic cached;  // pma_cached_ok of ppn0's page
  } window_t;

  window_t saved_q;
  logic saved_valid_q, saved_mru_q, save_primary;
  (* keep = "true" *) logic saved_same_page;
  logic saved_cross_ok, saved_ready, saved_select;
  logic steer_saved, different_bank;

  // F0 needs the first fault and port change before the page comparison
  // finishes. Use the low page bit to steer them. When the bits coincide
  // the primary supplies both, so reuse requires identical early verdicts.
  // The second window never holds a split pair (save_primary), so the split
  // hint is the primary's alone and two split pairs are never adjacent.
  assign different_bank = key_va_q[12] != saved_q.vpn[0];
  assign steer_saved = TwoKeys && saved_valid_q && (key_va_q[12] != i_pc[12]);
  // The second window may supply the payload only when it is populated and
  // stored in the primary's tier. The live PA then has the primary's tier on
  // every cycle, hit or miss. Three flops, no later than primary_bank_match
  // into the final page select.
  logic saved_sel_ok;
  assign saved_sel_ok = saved_valid_q && (saved_q.cached == pa0_cached_q);
  // The low three page bits select a payload in parallel with the two
  // full comparisons. Retain two windows only in distinct banks. A bank
  // match alone never authorizes a fetch, even for noncanonical addresses.
  (* keep = "true" *) logic primary_bank_match;
  logic saved_bank_match;
  assign primary_bank_match = key_va_q[14:12] == i_pc[14:12];
  assign saved_bank_match = saved_q.vpn[2:0] == i_pc[14:12];
  assign same_page = key_va_q[XLEN-1:12] == i_pc[XLEN-1:12];
  assign saved_same_page = TwoKeys && (saved_q.vpn == i_pc[XLEN-1:12]);
  assign saved_cross_ok = saved_q.cross_page && (saved_q.low == i_pc[1:0]) &&
      !split_tier_q && (different_bank || !saved_q.split);
  // Both windows share the primary's privilege and address space.
  logic context_ok;
  assign context_ok = !invalidate_ctx && (key_priv_u_q == i_priv_u);
  assign saved_ready = TwoKeys && saved_sel_ok &&
      (different_bank || (f0_q == saved_q.f0)) &&
      (!pc_page_cross || saved_cross_ok);
  assign saved_visible = i_active && context_ok && saved_ready && saved_same_page;
  // An empty or other-tier second window never steers the payload, so a
  // miss keeps the primary's tier at the port decoders and the hart's owner.
  assign saved_select = TwoKeys && saved_sel_ok && !primary_bank_match;

  if (TwoKeys) begin : gen_saved_window
    logic reusable_q;
    // Do not extend the lifetime of a refused walk by saving its result.
    // A refusal from a pre-flush walk never resolves the live key
    // (resp_for_live_key); a post-flush refusal cannot populate it either.
    always_ff @(posedge i_clk) begin
      if (i_rst) reusable_q <= 1'b0;
      else if (capture_en)
        reusable_q <= !(resp_for_live_key && !walk_resp_leaf) &&
            !(memo_valid_q && ((memo_vpn_q == pc_vpn) ||
              (pc_page_cross && memo_vpn_q == tlb_vpn[1])));
    end
    assign save_primary = capture_en && resolved_q && reusable_q && !capture_clear &&
        !split_tier_q && !primary_bank_match &&
        (!saved_valid_q || !saved_mru_q || saved_bank_match);

    always_ff @(posedge i_clk) begin
      if (i_rst || !i_active || invalidate_ctx || i_full_flush || key_priv_u_q != i_priv_u) begin
        saved_valid_q <= 1'b0;
        saved_mru_q <= 1'b0;
        if (i_rst) saved_q <= '0;
      end else begin
        saved_mru_q <= saved_visible;
        if (save_primary) begin
          saved_valid_q <= 1'b1;
          saved_q.vpn <= key_va_q[XLEN-1:12];
          saved_q.cross_page <= key_cross_q;
          saved_q.low <= key_va_q[1:0];
          saved_q.ppn0 <= pa0_q[riscv_pkg::PhysAddrBits-1:12];
          saved_q.ppn1 <= pa1_ppn;
          saved_q.f0 <= f0_q;
          saved_q.f0p <= f0p_q;
          saved_q.f1 <= f1_q;
          saved_q.f1p <= f1p_q;
          saved_q.split <= split_tier_q;
          saved_q.cached <= pa0_cached_q;
        end else if ((capture_en && saved_bank_match) ||
                     (fault_cache_expire && (saved_q.f0 || saved_q.f1))) begin
          saved_valid_q <= 1'b0;
        end
      end
    end
  end else begin : gen_single_window
    assign save_primary = 1'b0;
    assign saved_q = '0;
    assign saved_valid_q = 1'b0;
    assign saved_mru_q = 1'b0;
  end

  // ---------------------------------------------------------------------------
  // Walk request and outstanding-walk tracking.
  // ---------------------------------------------------------------------------
  logic walk_needed;
  assign walk_needed = tag_match && !resolved_q && (miss0_q || miss1_q);
  assign o_walk_req_valid = i_active && !invalidate_ctx && walk_needed &&
                            !walk_outstanding_q && !walk_recheck_q;
  assign o_walk_vpn = miss0_q ?
      VpnBits'({{VpnBits{1'bx}}, key_va_q} >> 12) :
      VpnBits'({{VpnBits{1'bx}}, np_va_q});

  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate_ctx) begin
      walk_outstanding_q <= 1'b0;
      walk_vpn_q <= '0;
      walk_key_va_q <= '0;
      walk_key_priv_u_q <= 1'b0;
      walk_recheck_q <= 1'b0;
    end else begin
      // Wait one cycle after a walk response before requesting again. A stale
      // response needs its ITLB or fault-memo write visible to the resolver;
      // a live-key response can bypass directly.
      walk_recheck_q <= walk_resp_arrived;
      if (walk_resp_arrived) begin
        walk_outstanding_q <= 1'b0;
      end else if (o_walk_req_valid && i_walk_req_ready) begin
        walk_outstanding_q <= 1'b1;
        walk_vpn_q <= o_walk_vpn;
        walk_key_va_q <= key_va_q;
        walk_key_priv_u_q <= key_priv_u_q;
      end
    end
  end

  // ---------------------------------------------------------------------------
  // Outputs. While a translated result is invisible, the PA bits may be stale
  // and o_pa_valid and the reported faults are low. The early steering bits
  // travel with the PA payload and can also be stale until o_pa_valid.
  // ---------------------------------------------------------------------------
  // Translation preserves the page offset and visible tags match i_pc, so
  // both modes can use the live PC's offset.
  logic [PpnBits-1:0] selected_ppn0, selected_ppn1;
  assign selected_ppn0 = saved_select ? saved_q.ppn0 : pa0_q[riscv_pkg::PhysAddrBits-1:12];
  // Reference for the word-1 selection below.
  assign selected_ppn1 = saved_select ? saved_q.ppn1 : pa1_ppn;
  assign o_pa0 = {
    i_active ? selected_ppn0 : bare_pc[riscv_pkg::PhysAddrBits-1:12], i_pc[11:0]
  };
`ifdef FROST_RVY
  // A saved window may drive word 0 only in the primary's tier.
  // The fetch owner can use that tier while the physical page is
  // selected. Bare fetches use the physical address width as on o_pa0.
  // A tag table smaller than one page can split the final DDR page.
  if ((riscv_pkg::PmaCachedLimit % 4096) == 0) begin : gen_cached_page
    assign o_pa0_cached = i_active ? pa0_cached_q :
        riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(bare_pc));
  end else begin : gen_cached_subpage
    assign o_pa0_cached = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa0));
  end
`endif
  // Pick the second word's page independently in each window. An
  // interior address takes word 0's page even for a captured crossing.
  // The final selection uses the same low page bits as word 0.
  (* keep = "true" *) logic [PpnBits-1:0] primary_word1, saved_word1, bare_word1;
  logic [PpnBits-1:0] pa1_page;
  assign primary_word1 = pc_page_cross ? pa1_ppn : pa0_q[riscv_pkg::PhysAddrBits-1:12];
  assign saved_word1 = pc_page_cross ? saved_q.ppn1 : saved_q.ppn0;
  assign bare_word1 = pc_page_cross ? bare_np_ppn : bare_pc[riscv_pkg::PhysAddrBits-1:12];
  assign pa1_page = !i_active ? bare_word1 : (saved_select ? saved_word1 : primary_word1);
  assign o_pa1 = {pa1_page, pc_plus4_lo, 2'b00};
  // Bare can change ports only between adjacent executable regions.
  // These comparisons fold away on the standard map. Compare the current
  // page with a constant so word 1 needs no live address increment.
  logic bare_split_tier;
  assign bare_split_tier = (riscv_pkg::PmaUncachedExecBytes != 0) &&
      (((riscv_pkg::PmaUncachedExecLimit == riscv_pkg::DdrBase) &&
        (riscv_pkg::XLEN'({i_pc[XLEN-1:12], 12'b0}) == riscv_pkg::DdrBase - 4096)) ||
       ((riscv_pkg::DdrLimit == riscv_pkg::PmaUncachedBase) &&
        (riscv_pkg::XLEN'({i_pc[XLEN-1:12], 12'b0}) == riscv_pkg::DdrLimit - 4096)));
  // Calculate the F0 candidates in parallel with the tag match. A live
  // offset can reuse a captured crossing for an intra-page fetch, so the
  // split bit still needs the live low bits. A stall can update entry
  // protection without launching F0 and must use the qualified result.
  wire early_split = steer_saved ? saved_q.split : split_tier_q;
  wire early_fault = steer_saved ? saved_q.f0 : f0_q;
  assign o_split_tier_early = pc_page_cross && (i_active ? early_split : bare_split_tier);
  assign o_fault0_early = i_active ? early_fault : bare_verdict.bare_fault0;
  assign o_split_tier = o_pa_valid && o_split_tier_early;

  // A resolved crossing can also serve a PC inside the first page.
  // The live page-end bit lets F1 see entry and exit without a full page
  // comparison. Only the primary is ever split (save_primary), so the hint
  // is the primary's; a saved hit that crosses requires !split_tier_q.
  wire translated_split = resolved_q && split_tier_q;
  assign o_split_hint = pc_page_cross && (i_active ? translated_split : bare_split_tier);

  // Check the context once at the last gate, in parallel with both
  // page comparisons. Bare fetches need neither the windows nor the
  // ASID comparison.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic primary_ready;
  assign primary_ready = key_valid_q && resolved_q && pc_low_ok;
  assign o_pa_valid = !i_active || (context_ok &&
      ((primary_ready && same_page) || (saved_ready && saved_same_page)));
  for (genvar copy = 0; copy < PA_VALID_COPIES; copy++) begin : gen_pa_valid_copy
    (* keep = "true", dont_touch = "true" *) logic pa_valid_copy;
`ifdef FROST_XILINX_PRIMS
    // One LUT after the page and context compares. Complement for PA_COPY_HOLD.
    // !I0 || (I5 && ((I1 && I2) || (I3 && I4))).
    (* dont_touch = "true" *)
    LUT6 #(
        .INIT(PA_COPY_HOLD ? 64'h002A_2A2A_AAAA_AAAA : 64'hFFD5_D5D5_5555_5555)
    ) u_pa_valid (
        .I0(i_active),
        .I1(primary_ready),
        .I2(same_page),
        .I3(saved_ready),
        .I4(saved_same_page),
        .I5(context_ok),
        .O (pa_valid_copy)
    );
`else
    assign pa_valid_copy = PA_COPY_HOLD ^ o_pa_valid;
`endif
    assign o_pa_valid_copy[copy] = pa_valid_copy;
  end
  wire  live_after_ok = (i_pc[11:5] != 7'h7F) || (i_pc[4:2] == 3'b111);
  // Apply the live-PC compare last to the reported word-0 fault. This
  // verdict also guards speculative RAS updates on a collapsed response.
  (* keep = "true" *)logic fault0_before_pc_compare;
  assign fault0_before_pc_compare = context_ok && primary_ready && f0_q;
  always_comb begin
    if (!i_active) begin
      o_fault0 = bare_verdict.bare_fault0;
      o_fault0_page = 1'b0;
      o_fault1 = bare_verdict.bare_fault1;
      o_fault1_page = 1'b0;
      o_line_after_ok = 1'b1;
    end else begin
      o_fault0 = (fault0_before_pc_compare && same_page) || (saved_visible && saved_q.f0);
      o_fault0_page = (primary_visible && f0p_q) || (saved_visible && saved_q.f0p);
      o_fault1 = (primary_visible && (pc_page_cross ? f1_q : f0_q)) ||
          (saved_visible && (pc_page_cross ? saved_q.f1 : saved_q.f0));
      o_fault1_page = (primary_visible && (pc_page_cross ? f1p_q : f0p_q)) ||
          (saved_visible && (pc_page_cross ? saved_q.f1p : saved_q.f0p));
      o_line_after_ok = translated_visible && live_after_ok;
    end
  end

`ifndef SYNTHESIS
  // The registered page-end bit equals the live test, and the outputs that
  // select on it equal their earlier forms, which tested the live PC. Before
  // the first reset the bit need not match i_pc, so these wait for it. Each
  // check also waits for its operands and reference to be known.
  logic [riscv_pkg::PhysAddrBits-1:0] bare_pa1;
  logic [riscv_pkg::PhysAddrBits-1:0] pa1_live_ref;
  logic translated_split_ref;
  assign bare_pa1 = {bare_pc[riscv_pkg::PhysAddrBits-1:2], 2'b00} + riscv_pkg::PhysAddrBits'(4);
  assign pa1_live_ref = {
    i_active ? ((&i_pc[11:2]) ? selected_ppn1 : selected_ppn0) :
               bare_pa1[riscv_pkg::PhysAddrBits-1:12],
    pc_plus4_lo,
    2'b00
  };
  assign translated_split_ref = resolved_q && !f0_q && !f1_q &&
      (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pa0_q)) !=
       riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({pa1_ppn, 12'b0})));
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (!$isunknown({i_pc, i_pc_page_cross})) begin
        p_pc_page_cross_input : assert (i_pc_page_cross == (&i_pc[11:2]));
      end
      if (!$isunknown({i_active, i_pc, i_pc_page_cross, o_pa1}) && !i_active) begin
        p_bare_pa1_exact : assert (o_pa1 == bare_pa1);
      end
`ifdef FROST_RVY
      p_cached_word_zero :
      assert (o_pa0_cached == riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa0)));
`endif
      if (!$isunknown({i_active, i_pc, i_pc_page_cross, key_cross_q, o_pa1, pa1_live_ref})) begin
        p_pa1_live_select_exact : assert (o_pa1 == pa1_live_ref);
      end
      if (!$isunknown({translated_split, translated_split_ref})) begin
        p_translated_split_exact : assert (translated_split == translated_split_ref);
      end
    end
  end

  // Check result visibility, timing, and tag matching.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (!$isunknown(
            {
              i_active,
              i_pc,
              o_pa_valid,
              o_fault0,
              o_fault0_page,
              o_fault1,
              o_fault1_page,
              o_line_after_ok
            }
        )) begin
      if (!i_active) begin
        p_bare_pa0_exact : assert (o_pa0 == bare_pc);
        p_bare_valid : assert (o_pa_valid);
        p_bare_faults_exact :
        assert (o_fault0 == bare_verdict.bare_fault0 &&
                o_fault1 == bare_verdict.bare_fault1 &&
                !o_fault0_page && !o_fault1_page && o_line_after_ok);
      end else if (!translated_visible) begin
        p_invisible_invalid : assert (!o_pa_valid);
        p_invisible_faults_zero :
        assert (!o_fault0 && !o_fault0_page && !o_fault1 && !o_fault1_page);
      end else begin
        p_visible_valid : assert (o_pa_valid);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst && !$isunknown(
            {i_pc, i_priv_u, np_va_q, o_walk_req_valid, o_walk_vpn}
        )) begin
      p_fault0_compare_last_exact :
      assert (!i_active || o_fault0 == (translated_visible && (saved_select ? saved_q.f0 : f0_q)));
      if (saved_visible) begin
        p_saved_tag_exact :
        assert (!primary_visible && saved_valid_q && saved_select && key_priv_u_q == i_priv_u &&
                saved_q.vpn == i_pc[XLEN-1:12] && asid_q == i_asid && (!pc_page_cross ||
                (saved_q.cross_page && saved_q.low == i_pc[1:0])));
        p_saved_pa0_ppn_exact : assert (o_pa0[riscv_pkg::PhysAddrBits-1:12] == saved_q.ppn0);
      end
      if (primary_visible) begin
        p_visible_pa0_ppn_exact :
        assert (o_pa0[riscv_pkg::PhysAddrBits-1:12] == pa0_q[riscv_pkg::PhysAddrBits-1:12]);
        p_visible_tag_exact :
        assert (key_valid_q && (key_va_q[XLEN-1:12] == i_pc[XLEN-1:12]) &&
                (key_priv_u_q == i_priv_u) && resolved_q);
      end
      if (np_sample_matches) begin
        p_next_page_identity : assert (np_va_q == (key_va_q[XLEN-1:12] + 1'b1));
      end
      if (o_walk_req_valid) begin
        p_walk_from_live_tag : assert (tag_match && !resolved_q);
        p_walk_vpn_exact :
        assert (o_walk_vpn ==
            (miss0_q ? VpnBits'({{VpnBits{1'bx}}, key_va_q} >> 12) :
             VpnBits'({{VpnBits{1'bx}}, np_va_q})));
      end
      if (walk_resp_arrived) begin
        p_walk_response_echo : assert (i_walk_resp.vpn == walk_vpn_q);
      end
    end
  end
`endif

`ifdef IMMU_PAGE_OFFSET_LOCAL_PROOF
  // The translation result and its VA key load together. Prove that the page
  // offset is preserved even for arbitrary ITLB answers, faults, and retargets,
  // and that visible PAs combine captured physical pages with live offsets.
  // The reference selects a fault's VA before the capture. The page-end input
  // is the test of i_pc that fetch_pc_decoupled registers beside it; o_pa1 and
  // the split hint must equal their forms with that live test.
  logic f_offset_past_valid = 1'b0;
  logic [PpnBits-1:0] f_pa1_ppn_ref_q;
  logic [riscv_pkg::PhysAddrBits-1:0] f_bare_pa1;
  assign f_bare_pa1 = {bare_pc[riscv_pkg::PhysAddrBits-1:2], 2'b00} + riscv_pkg::PhysAddrBits'(4);
  // The dtlb gives arbitrary answers here, within its output contract (which
  // tlb.sby checks): o_ppn and o_fetch_next_ppn are the stored part with the
  // lookup VPN's or the next VPN's low bits joined for the superpage size,
  // and the stored part is zero where those bits go.
  function automatic logic [PpnBits-1:0] f_join(input logic [PpnBits-1:0] own, input logic giga,
                                                input logic mega, input logic [17:0] va);
    f_join = own;
    if (giga) f_join[17:0] = va;
    if (mega) f_join[8:0] = va[8:0];
  endfunction
  always_comb begin
    assume (i_pc_page_cross == (&i_pc[11:2]));
    for (int p = 0; p < 2; p++) begin
      assume (!(tlb_giga[p] && tlb_mega[p]));
      assume (!tlb_giga[p] || tlb_ppn_own[p][17:0] == '0);
      assume (!tlb_mega[p] || tlb_ppn_own[p][8:0] == '0);
      assume (tlb_ppn[p] == f_join(tlb_ppn_own[p], tlb_giga[p], tlb_mega[p], tlb_vpn[p][17:0]));
    end
    assume (tlb_fetch_next_ppn[0] == f_join(
        tlb_ppn_own[0], tlb_giga[0], tlb_mega[0], tlb_vpn[0][17:0] + 18'd1
    ));
  end
  always @(posedge i_clk) begin
    if (i_rst) f_pa1_ppn_ref_q <= '0;
    else if (i_active && !i_tlb_invalidate && capture_en) begin
      if (!pc_page_cross) f_pa1_ppn_ref_q <= pa0_d[riscv_pkg::PhysAddrBits-1:12];
      else if (super_next_ok) f_pa1_ppn_ref_q <= super_next_ppn;
      else if (res0.fault && (!np_sample_matches || !res1.resolved))
        f_pa1_ppn_ref_q <= pc_np_va[PpnBits-1:0];
      else if (np_sample_matches) f_pa1_ppn_ref_q <= res1.fault ? np_va_q[PpnBits-1:0] : res1.ppn;
      else f_pa1_ppn_ref_q <= '0;
    end
  end
  // Record the resolver's answers before capture, then follow a displaced
  // answer independently of the stored pages and early steering bits.
  // The reference retains full PCs, privilege and ASID for both windows.
  typedef struct packed {
    logic [XLEN-1:0] pc;
    logic [riscv_pkg::AsidBits-1:0] asid;
    logic priv_u;
    logic [PpnBits-1:0] ppn0;
    logic fault0, page0, fault1, page1;
  } f_window_t;
  f_window_t f_primary_q, f_saved_q, f_out;
  logic [PpnBits-1:0] f_saved_ppn1_q, f_out_ppn1;
  logic f_saved_match, f_primary_match;
  logic f_live, f_saved_split;
  logic [2:0] f_alternate_q;
  always @(posedge i_clk) begin
    if (capture_en) begin
      f_primary_q.pc <= i_pc;
      f_primary_q.priv_u <= i_priv_u;
      f_primary_q.asid <= i_asid;
      f_primary_q.ppn0 <= res0.fault ? i_pc[12+:PpnBits] : res0.ppn;
      f_primary_q.fault0 <= res0.fault;
      f_primary_q.page0 <= res0.page;
      if ((&i_pc[11:2]) && super_next_ok) begin
        f_primary_q.fault1 <= super_next_pma_bad;
        f_primary_q.page1 <= 1'b0;
      end else if ((&i_pc[11:2]) && np_sample_matches && res1.resolved) begin
        f_primary_q.fault1 <= res1.fault;
        f_primary_q.page1 <= res1.page;
      end else begin
        f_primary_q.fault1 <= res0.fault;
        f_primary_q.page1 <= res0.page;
      end
    end
    if (save_primary) begin
      f_saved_q <= f_primary_q;
      f_saved_ppn1_q <= f_pa1_ppn_ref_q;
    end
  end
  function automatic logic f_match(input f_window_t w, input logic [XLEN-1:0] pc,
                                    input logic priv_u, input logic [riscv_pkg::AsidBits-1:0] asid);
    f_match = w.priv_u == priv_u && w.asid == asid && w.pc[XLEN-1:12] == pc[XLEN-1:12] &&
        (!(&pc[11:2]) || w.pc == pc);
  endfunction
  assign f_live = i_active && !i_tlb_invalidate && !i_tlb_flush.en;
  assign f_primary_match = f_live && resolved_q && f_match(f_primary_q, i_pc, i_priv_u, i_asid);
  assign f_saved_match = f_live && saved_valid_q && f_match(f_saved_q, i_pc, i_priv_u, i_asid);
  assign f_saved_split = (&f_saved_q.pc[11:2]) && !f_saved_q.fault0 && !f_saved_q.fault1 &&
      (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({f_saved_q.ppn0, 12'b0})) !=
       riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({f_saved_ppn1_q, 12'b0})));
  // Policy: the second window is eligible only in the primary's tier.
  logic f_saved_tier_ok;
  assign f_saved_tier_ok =
      riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({f_saved_q.ppn0, 12'b0})) ==
      riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({pa0_q[riscv_pkg::PhysAddrBits-1:12], 12'b0}));
  assign f_out = f_saved_match ? f_saved_q : f_primary_q;
  assign f_out_ppn1 = f_saved_match ? f_saved_ppn1_q : f_pa1_ppn_ref_q;

  // Four consecutive hits on two different pages, with no reloads or
  // walks. Require a clean crossing at the last halfword on the saved key.
  wire f_clean_hit = translated_visible && !o_fault0 && !o_fault1 &&
      !o_walk_req_valid && !capture_en && !i_full_flush;
  always @(posedge i_clk) begin
    if (i_rst || !f_clean_hit) f_alternate_q <= '0;
    else begin
      f_alternate_q[0] <= primary_visible;
      f_alternate_q[1] <= f_alternate_q[0] && saved_visible && i_pc[11:0] == 12'hffe;
      f_alternate_q[2] <= f_alternate_q[1] && primary_visible;
    end
  end
  always @(posedge i_clk) begin
    f_offset_past_valid <= 1'b1;
    if (!f_offset_past_valid) assume (i_rst);
    if (f_offset_past_valid) begin
      p_primary_history :
      assert (!resolved_q || (key_valid_q && f_primary_q.pc == key_va_q &&
          f_primary_q.priv_u == key_priv_u_q && f_primary_q.asid == asid_q &&
          f_primary_q.ppn0 == pa0_q[riscv_pkg::PhysAddrBits-1:12] &&
          {f_primary_q.fault0, f_primary_q.page0, f_primary_q.fault1, f_primary_q.page1} ==
          {f0_q, f0p_q, f1_q, f1p_q}));
      p_saved_history :
      assert (!saved_valid_q || (key_valid_q && saved_q.vpn != key_va_q[XLEN-1:12] &&
          saved_q.vpn[2:0] != key_va_q[14:12] &&
          f_saved_q.pc[XLEN-1:12] == saved_q.vpn && f_saved_q.pc[1:0] == saved_q.low &&
          (&f_saved_q.pc[11:2]) == saved_q.cross_page &&
          f_saved_q.priv_u == key_priv_u_q && f_saved_q.asid == asid_q &&
          f_saved_q.ppn0 == saved_q.ppn0 && f_saved_ppn1_q == saved_q.ppn1 &&
          f_saved_split == saved_q.split &&
          {f_saved_q.fault0, f_saved_q.page0, f_saved_q.fault1, f_saved_q.page1} ==
          {saved_q.f0, saved_q.f0p, saved_q.f1, saved_q.f1p}));
      p_save_resolved : assert (!save_primary || (resolved_q && !same_page && capture_en));
      p_saved_recency :
      assert (saved_mru_q == $past(!i_rst && !i_full_flush && saved_visible));
      p_primary_hit : assert (primary_visible == f_primary_match);
      p_saved_hit : assert (!saved_visible || (f_saved_match && !f_primary_match));
      p_bank_select_exact : assert (!translated_visible || saved_select == saved_visible);
      p_bank_alias_miss :
      assert (!(i_active && saved_valid_q && (primary_bank_match || saved_bank_match) &&
          f_primary_q.pc[XLEN-1:12] != i_pc[XLEN-1:12] &&
          f_saved_q.pc[XLEN-1:12] != i_pc[XLEN-1:12]) || !o_pa_valid);
      p_saved_eligibility :
      assert (saved_visible == (f_saved_match && f_saved_tier_ok &&
          (!(&i_pc[11:2]) || !split_tier_q) &&
          (key_va_q[12] != i_pc[12] || (f0_q == f_saved_q.fault0 &&
            (!(&i_pc[11:2]) || !f_saved_split)))));
      p_saved_clean_hit :
      assert (!(f_saved_match && f_saved_tier_ok && !f_saved_q.fault0 && !f_saved_split &&
          !f0_q && !split_tier_q) || saved_visible);
      p_hit_valid : assert (o_pa_valid == (!i_active || primary_visible || saved_visible));
      p_no_walk_on_hit : assert (!translated_visible || (!o_walk_req_valid && !capture_en));
      p_faults_from_capture :
      assert (!translated_visible || ({o_fault0, o_fault0_page} == {f_out.fault0, f_out.page0} &&
          {o_fault1, o_fault1_page} == (pc_page_cross ? {f_out.fault1, f_out.page1} :
                                                       {f_out.fault0, f_out.page0})));
      p_no_hidden_fault :
      assert (!i_active || o_pa_valid || !(o_fault0 || o_fault0_page || o_fault1 || o_fault1_page));
      p_hint_exact : assert (!o_pa_valid || o_split_hint == o_split_tier);
      p_drop_both :
      assert (!$past(i_rst || !i_active || i_tlb_invalidate || i_tlb_flush.en ||
                     i_asid != asid_q || i_full_flush) || (!resolved_q && !saved_valid_q));
      p_invalidate_blocks_fill :
      assert (!(i_tlb_invalidate || i_tlb_flush.en || i_asid != asid_q) ||
          !(translated_visible || capture_en || o_walk_req_valid || tlb_install || resp_refused));
      p_invalidate_drops_walk :
      assert (!$past(i_tlb_invalidate || i_tlb_flush.en || i_asid != asid_q) ||
          !(key_valid_q || saved_valid_q || walk_outstanding_q || memo_valid_q));
      p_no_old_privilege :
      assert (!$past(i_priv_u != key_priv_u_q) || (!saved_valid_q &&
          (!resolved_q || key_priv_u_q == $past(i_priv_u))));
      p_no_expired_saved_fault :
      assert (!$past(fault_cache_expire) || !saved_valid_q || !(saved_q.f0 || saved_q.f1));
      p_no_direct_split_change :
      assert (!($past(!i_rst && i_active && o_split_tier) && i_active && o_split_tier) ||
          i_pc[XLEN-1:2] == $past(i_pc[XLEN-1:2]));
      c_alternating_crossing :
      cover (f_alternate_q[2] && f_clean_hit && saved_visible && i_pc[11:0] == 12'hffe);
      c_bank_alias :
      cover (saved_valid_q && resolved_q && saved_bank_match && !saved_same_page &&
          capture_en && saved_mru_q && save_primary && !o_pa_valid);
      c_filtered_fence : cover (saved_valid_q && resolved_q && i_tlb_invalidate &&
          i_tlb_flush.en && i_tlb_flush.use_va && i_tlb_flush.use_asid);
      c_global_fence : cover (saved_valid_q && resolved_q && i_tlb_invalidate &&
          i_tlb_flush.en && !i_tlb_flush.use_va && !i_tlb_flush.use_asid);
      c_saved_cross_fault : cover (saved_visible && pc_page_cross && !o_fault0 && o_fault1);
      c_split_primary_not_saved :
      cover (capture_en && !capture_clear && resolved_q && split_tier_q && !primary_bank_match &&
             !save_primary);
      c_asid_switch : cover (saved_valid_q && resolved_q && i_asid != asid_q && !o_pa_valid);
      p_captured_word1_page_exact : assert (pa1_ppn == f_pa1_ppn_ref_q);
      p_key_cross_exact : assert (key_cross_q == &key_va_q[11:2]);
      p_early_steering_exact :
      assert (!o_pa_valid || {o_fault0_early, o_split_tier_early} == {o_fault0, o_split_tier});
      p_captured_split_exact :
      assert (!resolved_q || !key_cross_q ||
          split_tier_q == (!f0_q && !f1_q &&
            (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pa0_q)) !=
             riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({pa1_ppn, 12'b0})))));
      p_split_exact :
      assert (o_split_tier == (o_pa_valid && pc_page_cross && !o_fault0 && !o_fault1 &&
          (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa0)) !=
           riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa1)))));
      // The live PA has the primary's tier on every cycle, hit or miss; the
      // hart's owner never follows an empty or other-tier second window.
      p_pa0_tier_exact :
      assert (pa0_cached_q == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({pa0_q[riscv_pkg::PhysAddrBits-1:12], 12'b0})));
      p_saved_tier_exact :
      assert (!saved_valid_q || saved_q.cached == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({saved_q.ppn0, 12'b0})));
      p_saved_select_qualified :
      assert (!saved_select ||
              (saved_valid_q && saved_q.cached == pa0_cached_q && !primary_bank_match));
`ifdef FROST_RVY
      p_cached_output_exact :
      assert (o_pa0_cached == riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa0)));
`endif
      p_live_tier_is_primary :
      assert (!i_active || riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_pa0)) ==
          riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(
              {pa0_q[riscv_pkg::PhysAddrBits-1:12], i_pc[11:0]})));
      // Only a resolved capture changes the primary page, so a walk never
      // changes the presented tier.
      if ($past(!i_rst && !(capture_en && res0.resolved)))
        p_primary_page_held :
        assert (pa0_q[riscv_pkg::PhysAddrBits-1:12] ==
                $past(pa0_q[riscv_pkg::PhysAddrBits-1:12]));
      // The split hint is the primary's alone, and the second window never
      // holds a split pair.
      p_hint_from_primary :
      assert (o_split_hint == (pc_page_cross &&
          (i_active ? (resolved_q && split_tier_q) : bare_split_tier)));
      p_saved_never_split : assert (!saved_valid_q || !saved_q.split);
      p_pc_low_ok_exact : assert (pc_low_ok == (!pc_page_cross || (key_va_q[11:0] == i_pc[11:0])));
      p_key_pa0_offset : assert (!key_valid_q || pa0_q[11:0] == key_va_q[11:0]);
      p_public_pa0_exact :
      assert (!translated_visible || o_pa0 == {f_out.ppn0, i_pc[11:0]});
      p_public_pa1_exact :
      assert (!translated_visible || o_pa1 == {
        pc_page_cross ? f_out_ppn1 : f_out.ppn0,
        pc_plus4_lo, 2'b00
      });
      // Off a page's last word, both words share one page in either mode,
      // valid or not (fetch_provider's pair proof assumes this).
      p_word1_same_page :
      assert (pc_page_cross ||
              o_pa1[riscv_pkg::PhysAddrBits-1:12] == o_pa0[riscv_pkg::PhysAddrBits-1:12]);
      p_same_page_word1_faults :
      assert (!translated_visible || pc_page_cross ||
              {o_fault1, o_fault1_page} == {o_fault0, o_fault0_page});
      p_word1_page_select_exact :
      assert (o_pa1 == {
        i_active ? ((&i_pc[11:2]) ? selected_ppn1 : selected_ppn0) :
                   f_bare_pa1[riscv_pkg::PhysAddrBits-1:12],
        pc_plus4_lo,
        2'b00
      });
      p_translated_split_select_exact :
      assert (translated_split == (resolved_q && !f0_q && !f1_q &&
          (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pa0_q)) !=
           riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'({pa1_ppn, 12'b0})))));
      c_visible_split : cover (primary_visible && o_split_tier);
      c_crossing_pc_same_page_key :
      cover (i_active && key_valid_q && !key_cross_q && pc_page_cross);
      c_visible_same_page : cover (primary_visible && !pc_page_cross);
      c_visible_crossing_superpage :
      cover (primary_visible && pc_page_cross && (pa1_giga_q || pa1_mega_q) && !pa1_use_va_q);
      c_visible_crossing_4k_res1 :
      cover (primary_visible && pc_page_cross && !pa1_giga_q && !pa1_mega_q && !pa1_use_va_q &&
             !o_fault0 && !o_fault1);
      c_visible_crossing_fault0_neighbor :
      cover (primary_visible && pc_page_cross && o_fault0 && pa1_use_va_q);
      c_visible_crossing_fault1 :
      cover (primary_visible && pc_page_cross && !o_fault0 && o_fault1 && pa1_use_va_q);
      // Policy boundaries (non-vacuity of the guarded cases).
      c_cold_miss_other_bank :
      cover (i_active && key_valid_q && resolved_q && !saved_valid_q && !primary_bank_match &&
             !o_pa_valid);
      c_opposite_tier_saved_miss :
      cover (i_active && saved_valid_q && saved_q.cached != pa0_cached_q && resolved_q &&
             !primary_bank_match && !saved_same_page && !o_pa_valid);
      c_opposite_tier_saved_refused :
      cover (f_saved_match && !f_saved_tier_ok && !saved_visible && capture_en);
      c_unresolved_capture_holds_page :
      cover ($past(!i_rst && !i_full_flush && capture_en && !res0.resolved && resolved_q) &&
             key_valid_q && !resolved_q && !o_pa_valid);
    end
  end
`endif

`ifdef IMMU_MEMO_LOCAL_PROOF
  // Svvptc: the fault memo never holds a fault across a full flush, and only
  // a walk accepted after the most recent flush fills it. The references
  // track flushes, walk acceptance and refused responses independently of
  // walk_memo_ok_q, for arbitrary ITLB answers and walker traffic.
  logic f_memo_past_valid = 1'b0;
  logic f_accepted_since_flush_q;  // a walk was accepted after the last flush
  logic f_flush_since_fill_q;  // a flush or invalidate followed the last fill
  logic [FaultCacheEpochBits:0] f_memo_age_q, f_fault_age_q;
  always @(posedge i_clk) begin
    if (i_rst || i_full_flush) f_accepted_since_flush_q <= 1'b0;
    else if (o_walk_req_valid && i_walk_req_ready) f_accepted_since_flush_q <= 1'b1;
    if (i_rst || i_full_flush || i_tlb_invalidate || fault_cache_expire)
      f_flush_since_fill_q <= 1'b1;
    else if (resp_refused) f_flush_since_fill_q <= 1'b0;
    if (i_rst || !memo_valid_q) f_memo_age_q <= '0;
    else f_memo_age_q <= f_memo_age_q + 1'b1;
    if (i_rst || !resolved_q || !(f0_q || f1_q)) f_fault_age_q <= '0;
    else f_fault_age_q <= f_fault_age_q + 1'b1;
  end
  always @(posedge i_clk) begin
    f_memo_past_valid <= 1'b1;
    if (!f_memo_past_valid) assume (i_rst);
    if (f_memo_past_valid && !$past(i_rst)) begin
      if ($past(i_full_flush || fault_cache_expire)) p_flush_clears_memo : assert (!memo_valid_q);
      if ($past(resp_refused && !i_full_flush && !i_tlb_invalidate && !fault_cache_expire))
        p_memo_fill_after_flush : assert ($past(f_accepted_since_flush_q) && memo_valid_q);
      p_memo_needs_fault_since_flush : assert (!memo_valid_q || !f_flush_since_fill_q);
      // A registered fault does not survive a full flush either.
      if ($past(i_full_flush || (fault_cache_expire && resolved_q && (f0_q || f1_q))))
        p_flush_drops_registered_fault : assert (!resolved_q && !f0_q && !f1_q);
      if (!i_rst)
        p_fault_epoch_step :
        assert (fault_cache_epoch_q == FaultCacheEpochBits'($past(fault_cache_epoch_q) + 1'b1));
      if (memo_valid_q) begin
        p_memo_age_bounded : assert (f_memo_age_q <= {1'b0, fault_cache_epoch_q});
        p_memo_expiry_happened : assert (fault_cache_epoch_q != '0);
      end
      if (resolved_q && (f0_q || f1_q))
        p_registered_fault_age_bounded : assert (f_fault_age_q <= {1'b0, fault_cache_epoch_q});
      if ($past(
              i_active && !i_tlb_invalidate && capture_en && res0.fault &&
                !i_full_flush && !(fault_cache_expire && resolved_q && (f0_q || f1_q))
          ))
        p_first_fault_completes_window : assert (resolved_q && f0_q);
      if ($past(
              i_active && !i_tlb_invalidate && capture_en && pc_page_cross && res0.fault &&
                !super_next_ok && (!np_sample_matches || !res1.resolved) && !i_full_flush &&
                !(fault_cache_expire && resolved_q && (f0_q || f1_q))
          ))
        p_unknown_neighbor_stays_faulted :
        assert (f1_q && (f1p_q == $past(res0.page)) && pa1_use_va_q);
      // Only a walk accepted after the most recent full flush can resolve the
      // live key with a refusal (Svvptc).
      p_no_pre_flush_refusal_live :
      assert (!(resp_for_live_key && !walk_resp_leaf) || f_accepted_since_flush_q);
      c_memo_refused_fill :
      cover ($past(
          resp_refused && !i_full_flush && !i_tlb_invalidate && !fault_cache_expire
      ) && memo_valid_q);
      c_memo_flush_clears :
      cover ($past(i_full_flush && memo_valid_q && !fault_cache_expire) && !memo_valid_q);
      c_memo_epoch_expiry :
      cover ($past(
          fault_cache_expire && memo_valid_q && !i_full_flush && !i_tlb_invalidate
      ) && !memo_valid_q);
      c_registered_fault_flush_drops :
      cover ($past(
          i_full_flush && resolved_q && (f0_q || f1_q) && !fault_cache_expire
      ) && !resolved_q);
      c_registered_fault_epoch_drops :
      cover ($past(
          fault_cache_expire && resolved_q && (f0_q || f1_q) && !i_full_flush && !i_tlb_invalidate
      ) && !resolved_q);
      c_first_fault_completes_window :
      cover ($past(
          i_active && !i_tlb_invalidate && capture_en && res0.fault && !i_full_flush &&
          !(fault_cache_expire && resolved_q && (f0_q || f1_q))
      ) && resolved_q && f0_q);
      c_unknown_neighbor_stays_faulted :
      cover ($past(
          i_active && !i_tlb_invalidate && capture_en && pc_page_cross && res0.fault &&
          !super_next_ok && (!np_sample_matches || !res1.resolved) && !i_full_flush &&
          !(fault_cache_expire && resolved_q && (f0_q || f1_q))
      ) && f1_q && pa1_use_va_q);
      c_pre_flush_refusal_dropped :
      cover (walk_resp_matches && !walk_resp_leaf && !f_accepted_since_flush_q && i_active &&
             !invalidate_ctx && tag_match && (walk_key_va_q == key_va_q) &&
             (walk_key_priv_u_q == key_priv_u_q) && !resp_for_live_key);
    end
  end
`endif

`ifdef FROST_DEBUG_FETCH_ILA
  // Fetch ILA probes (build.py --debug-ila): marked copies that the debug core
  // samples. Nothing here feeds the design.
  (* mark_debug = "true" *)logic dbg_ila_immu_active;
  (* mark_debug = "true" *)logic dbg_ila_immu_tag_match;
  (* mark_debug = "true" *)logic dbg_ila_immu_resolved;
  (* mark_debug = "true" *)logic dbg_ila_immu_visible;
  (* mark_debug = "true" *)logic dbg_ila_immu_walk_outstanding;
  (* mark_debug = "true" *)logic dbg_ila_immu_walk_req;
  (* mark_debug = "true" *)logic dbg_ila_immu_walk_resp;
  (* mark_debug = "true" *)logic dbg_ila_immu_invalidate;
  (* mark_debug = "true" *)logic dbg_ila_immu_pa_valid;
  (* mark_debug = "true" *)logic dbg_ila_immu_fault0;
  (* mark_debug = "true" *)logic dbg_ila_immu_fault1;
  assign dbg_ila_immu_active = i_active;
  assign dbg_ila_immu_tag_match = tag_match;
  assign dbg_ila_immu_resolved = resolved_q;
  assign dbg_ila_immu_visible = translated_visible;
  assign dbg_ila_immu_walk_outstanding = walk_outstanding_q;
  assign dbg_ila_immu_walk_req = o_walk_req_valid;
  assign dbg_ila_immu_walk_resp = i_walk_resp_valid;
  assign dbg_ila_immu_invalidate = i_tlb_invalidate;
  assign dbg_ila_immu_pa_valid = o_pa_valid;
  assign dbg_ila_immu_fault0 = o_fault0;
  assign dbg_ila_immu_fault1 = o_fault1;
`endif

endmodule : immu
