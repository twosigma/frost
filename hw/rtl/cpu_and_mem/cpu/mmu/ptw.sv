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
 * ptw: Sv39 page-table walker.
 *
 * One walk at a time. A request latches its VPN, and the FSM descends the
 * three levels with dependent full-line reads. The production walk bridge
 * issues ReadOncePTW to the home, which probes L1D and merges dirty data.
 * A walk can observe ordered page-table stores without an sfence.vma
 * (see hw/rtl/lib/cache/README.md "The page-table walker port").
 * The PTE is extracted from the line response by the address's dword offset,
 * the way cached_tier_adapter extracts a beat.
 *
 * The walker only reads (Svade). A leaf with A=0 is a page fault instead of a
 * PTE update, and so is a store to a leaf with D=0, which the data MMU checks
 * at lookup. Nothing in the fabric writes PTEs.
 *
 * RVY (riscv-cheri, pte.rvy). PTE bits 58:55 are the capability field. It is
 * reserved in a non-leaf PTE, and bits 57:55 are reserved in a leaf while
 * mstatus.YRGE, sampled when the walk starts, is clear. A leaf payload goes
 * out with its field on o_resp_rvy. The translation algorithm tests pte.u and
 * the capability store rules before the A bit, so the A=0 refusal of an
 * otherwise valid, aligned leaf goes out as DFAULT_PAGE marked leaf_a0, with
 * that leaf's payload, and the data MMU applies those tests first. Without
 * RVY bits 58:55 are reserved, o_resp_rvy is zero and an A=0 refusal carries
 * no payload.
 *
 * Walk faults, in the order they are found:
 *   - a PTE address outside the cached-DDR window => DFAULT_ACCESS, which
 *     the requester turns into the access fault of the original access type.
 *     Page tables must be in cached DDR because the walk path cannot reach
 *     uncached memory or devices. With ENABLE_RESPONSE_ERRORS, a failed
 *     PTE read also returns DFAULT_ACCESS without interpreting its data.
 *   - reserved bits, V=0, W&!R, a non-leaf with D, A, or U set, a non-leaf
 *     at level 0, a misaligned superpage, or A=0 => DFAULT_PAGE. Reserved
 *     bits are bit 63 (N, Svnapot) outside a level-0 leaf with PPN[3:0] =
 *     1000, bits 60:54 (with RVY: see below), PBMT (62:61) in a non-leaf,
 *     PBMT = 3 in a leaf, and a nonzero PBMT in a leaf while menvcfg.PBMTE,
 *     sampled when the walk starts, is clear (Svpbmt).
 *   - an NC or IO leaf overlapping any cached DDR with no uncached alias, the
 *     alias window itself or, at 2 GiB, the addresses between DDR and the
 *     window (riscv_pkg "Svpbmt") => DFAULT_ACCESS with the leaf payload, so
 *     the requester checks page permissions before applying this PMA refusal.
 * A NAPOT leaf (Svnapot, 64 KiB) answers the 4 KiB page walked: its PPN[3:0]
 * is VPN[3:0], and it computes the alias below from that PPN.
 * A clean leaf answers DFAULT_NONE with {pbmt, ppn, level, RWXUDG} and echoes
 * the VPN. For NC or IO over cached DDR the PPN is the alias's, which the TLBs
 * store with the field; the MMUs make such a page MMIO. The requesting MMU checks
 * permissions at lookup, because SUM, MXR, and the effective privilege are
 * live CSR state, not walk state. The walk cache holds only pointers, whose
 * PBMT field is zero (a nonzero one faults), so it carries no PBMT.
 *
 * i_discard (SFENCE.VMA, a satp access, or an mstatus write that changes MPRV,
 * or MPP under MPRV) poisons the walk in flight: every outstanding line read
 * is still consumed, but no response fires. That keeps a translation read from
 * the old page tables from installing after the invalidate. The requester's
 * own pipeline flushes do not discard: a walk for a killed instruction still
 * returns a correct translation, and the VPN echo keeps a late fault from
 * landing on the wrong instruction.
 *
 * satp.PPN may name any 44-bit root. The same address check refuses a bad root
 * pointer before the walk's first read and a bad interior pointer before the
 * next level's read.
 *
 * Walk cache. Two small fully associative arrays hold upper-level pointers:
 * PWC_L1_ENTRIES level-1 pointers tagged by VPN[26:9] (the level-0 table for
 * a 2 MiB region) and PWC_ROOT_ENTRIES root pointers tagged by VPN[26:18]
 * (the level-1 table for a 1 GiB region). A walk spends one registered cycle
 * (PTW_PWC) looking both up, then starts at level 0 on a level-1 hit, at
 * level 1 on a root hit, and at the root otherwise, so a hit saves two or one
 * dependent line reads. Only a pointer that the walk descended through fills
 * an entry: a valid non-leaf PTE with no reserved bits, at an address the
 * cached-DDR check accepts, read by a walk that was not poisoned. Invalid and
 * faulting PTEs never fill, so a PTE changed from invalid to valid is seen by
 * the next walk without sfence.vma (Svvptc). Leaves are never cached here.
 * i_discard clears both arrays, as SFENCE.VMA and satp accesses require; a
 * valid pointer changed in memory is seen after the next SFENCE.VMA, which
 * the privileged spec requires software to execute. Fills happen only on a
 * miss of the same tag, so each tag occupies at most one entry; replacement
 * is round robin. The cache sits entirely on the miss path: the TLB lookups
 * and the request handshake are unchanged. Zero entries disable an array;
 * with both zero the walker issues its first read straight from idle.
 */
module ptw #(
    parameter bit ENABLE_RESPONSE_ERRORS = 1'b0,
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned WALK_ID_BITS = 2,
    parameter int unsigned PWC_L1_ENTRIES = 16,
    parameter int unsigned PWC_ROOT_ENTRIES = 4,
    localparam int unsigned LineAddrLow = $clog2(LINE_BYTES)
) (
`ifdef COH_MAINT_OWNED
    output logic [                       2:0] o_maint_state,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_maint_vpn,
    output logic                              o_maint_error,
    output logic                              o_maint_poison,
`endif
    input  logic                              i_clk,
    input  logic                              i_rst,
    // Root PPN, sampled at walk start. Committed satp access also raises
    // i_discard, preventing an older walk from answering across the change.
    input  logic [ riscv_pkg::PtePpnBits-1:0] i_root_ppn,
    // menvcfg.PBMTE, sampled with the root at walk start. Software executes
    // sfence.vma after changing it, which discards the walk in flight.
    input  logic                              i_pbmte = 1'b0,
    // RVY: mstatus.YRGE (Svyrg), sampled with the root at walk start. A change
    // of it discards the walk in flight.
    input  logic                              i_yrge = 1'b0,
    // Walk request. Ready is a level: the FSM is idle and no discard is
    // arriving. The walker loads the request payload on every idle edge, so a
    // requester may change or withdraw a request that has not fired.
    input  logic                              i_req_valid,
    output logic                              o_req_ready,
    input  logic [riscv_pkg::Sv39VpnBits-1:0] i_req_vpn,
    // Poison the walk in flight (and any response about to fire).
    input  logic                              i_discard,

    // A walk is in progress (the FSM is not idle), for the HPM walk-busy
    // event. Registered state only.
    output logic o_busy,

    // One-cycle response pulse.
    output logic                                               o_resp_valid,
    output riscv_pkg::ptw_resp_t                               o_resp,
    // RVY: the leaf's capability field and the A=0 mark, valid with o_resp.
    output riscv_pkg::ptw_rvy_t                                o_resp_rvy,
    // Line port (master, read-only): to the hierarchy's wup port.
    output logic                                               o_line_req_valid,
    input  logic                                               i_line_req_ready,
    output logic                 [riscv_pkg::PhysAddrBits-1:0] o_line_req_addr,
    output logic                 [           WALK_ID_BITS-1:0] o_line_req_id,
    input  logic                                               i_line_resp_valid,
    input  logic                                               i_line_resp_error = 1'b0,
    input  logic                 [           WALK_ID_BITS-1:0] i_line_resp_id,
    input  logic                 [           LINE_BYTES*8-1:0] i_line_resp_rdata
);
`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif
  // ---------------------------------------------------------------------------
  // Walk state
  // ---------------------------------------------------------------------------
  typedef enum logic [2:0] {
    PTW_IDLE,    // no walk; accept a request
    PTW_ISSUE,   // present the current level's line read until it fires
    PTW_WAIT,    // wait for the line response; capture this level's PTE
    PTW_DECODE,  // classify the captured PTE: answer, or descend a level
    PTW_RESP,    // fire the response pulse (one cycle)
    PTW_PWC      // look up the walk cache and choose the starting level
  } ptw_state_e;
  // Loaded on every edge: a clock enable would have to wait for the request.
  (* fsm_encoding = "none", extract_enable = "no" *) ptw_state_e state_q;
  logic [riscv_pkg::Sv39VpnBits-1:0] vpn_q;
  logic [1:0] level_q;  // 2 -> 1 -> 0
  logic [riscv_pkg::PtePpnBits-1:0] ptr_ppn_q;  // current table's PPN
  logic discard_q;  // walk poisoned; consume the read, answer nothing
  logic pbmte_q;  // menvcfg.PBMTE for this walk
  riscv_pkg::ptw_resp_t resp_q;
  // ---------------------------------------------------------------------------
  // Current PTE address and its PMA check
  // ---------------------------------------------------------------------------
  // pte_pa = {ptr_ppn, 12'h000} + (vpn[level] << 3), a 56-bit quantity.
  // Retain the full PPN until the configured cached-DDR range accepts it.
  logic [8:0] vpn_field;
  always_comb begin
    unique case (level_q)
      2'd2:    vpn_field = vpn_q[26:18];
      2'd1:    vpn_field = vpn_q[17:9];
      default: vpn_field = vpn_q[8:0];
    endcase
  end
  logic [riscv_pkg::PtePpnBits+11:0] pte_pa;
  assign pte_pa = {ptr_ppn_q, 12'h000} | {{riscv_pkg::PtePpnBits{1'b0}}, vpn_field, 3'b000};
  logic pte_addr_ok;
  assign pte_addr_ok = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pte_pa));
  // Register the address check with ptr_ppn_q, for timing. VPN changes only
  // PA[11:3], so the range check depends solely on the table PPN.
  logic ptr_addr_ok_q;
  function automatic logic ppn_addr_ok(input logic [riscv_pkg::PtePpnBits-1:0] ppn);
    // Assign-to-name form: Yosys (read -formal) rejects return expressions.
    begin
      ppn_addr_ok = riscv_pkg::pma_cached_ok({8'b0, ppn, 12'h000});
    end
  endfunction
  // ---------------------------------------------------------------------------
  // Line request (read-only, single id, one walk in flight)
  // ---------------------------------------------------------------------------
  // A poisoned walk issues no further reads. Unaccepted requests may be
  // withdrawn because the walk path changes state only on acceptance.
  // An outstanding read is still consumed in PTW_WAIT.
  //
  // Registered valid equals PTW_ISSUE && ptr_addr_ok_q && !discard_q. It is not
  // gated by live i_discard, for timing. A read accepted in the discard cycle
  // is poisoned at that edge; consume its response without answering.
  (* keep = "true" *) logic line_req_valid_q;
  assign o_line_req_valid = line_req_valid_q;
  assign o_line_req_addr = {pte_pa[riscv_pkg::PhysAddrBits-1:LineAddrLow], {LineAddrLow{1'b0}}};
  assign o_line_req_id = '0;
  // PTE extraction: dword index inside the line, captured at issue.
  localparam int unsigned PteSelBits = LineAddrLow - 3;
  logic [PteSelBits-1:0] pte_dword_sel_q;
  // Register the selected PTE before classification, for timing. This adds
  // one cycle per walk level.
  logic [63:0] pte_live, pte_q, pte;
  assign pte_live = i_line_resp_rdata[pte_dword_sel_q*64+:64];
  assign pte = pte_q;
  // ---------------------------------------------------------------------------
  // PTE checks
  // ---------------------------------------------------------------------------
  logic pte_v, pte_r, pte_w, pte_x, pte_u, pte_a, pte_d;
  logic [riscv_pkg::PtePpnBits-1:0] pte_ppn;
  assign pte_v   = pte[riscv_pkg::PteFlagV];
  assign pte_r   = pte[riscv_pkg::PteFlagR];
  assign pte_w   = pte[riscv_pkg::PteFlagW];
  assign pte_x   = pte[riscv_pkg::PteFlagX];
  assign pte_u   = pte[riscv_pkg::PteFlagU];
  assign pte_a   = pte[riscv_pkg::PteFlagA];
  assign pte_d   = pte[riscv_pkg::PteFlagD];
  assign pte_ppn = pte[53:10];
  logic pte_is_leaf;
  assign pte_is_leaf = pte_r || pte_x;
  // Svnapot: N (bit 63) is legal only in a level-0 leaf whose PPN[3:0] is
  // 1000, a 64 KiB NAPOT range; every other encoding with N set (a non-leaf,
  // a superpage, another PPN[3:0]) is reserved. A NAPOT leaf translates the
  // page walked with PPN[3:0] replaced by VPN[3:0] (VA[15:12]), and that 4 KiB
  // page is what the TLBs install, so their format is unchanged. SFENCE.VMA
  // covering every 4 KiB page of the range (or rs1 = x0), which the spec asks
  // software for when it changes a NAPOT range, removes each such entry.
  logic pte_napot_ok;
  assign pte_napot_ok = pte_is_leaf && (level_q == 2'd0) && (pte_ppn[3:0] == 4'b1000);
  logic [riscv_pkg::PtePpnBits-1:0] leaf_ppn;
  assign leaf_ppn = pte[riscv_pkg::PteNapotBit] ? {pte_ppn[riscv_pkg::PtePpnBits-1:4], vpn_q[3:0]} :
      pte_ppn;
  // Reserved bits: N outside a NAPOT leaf, and 60:54 always; PBMT (62:61) in
  // a non-leaf, the reserved PBMT 3 in a leaf, and any PBMT while PBMTE is
  // clear (Svpbmt then behaves as if absent, its bits reserved).
  logic [1:0] pte_pbmt;
  assign pte_pbmt = pte[riscv_pkg::PtePbmtLsb+:2];
  // RVY: of bits 58:55, the whole field is reserved in a non-leaf, and bits
  // 57:55 in a leaf unless this walk started with YRGE set.
  logic yrge_q;  // mstatus.YRGE for this walk; zero without RVY
  logic [riscv_pkg::PteRvyBits-1:0] pte_rvy;
  assign pte_rvy = pte[riscv_pkg::PteRvyLsb+:riscv_pkg::PteRvyBits];
  // The preprocessor keeps the RVY-off expression as it was.
  logic pte_reserved_bad;
`ifdef FROST_RVY
  assign pte_reserved_bad = (pte[riscv_pkg::PteNapotBit] && !pte_napot_ok) ||
      (|pte[60:59]) || pte[54] ||
      (!pte_is_leaf ? (|pte_rvy) : (!yrge_q && (|pte_rvy[riscv_pkg::YPteYw:riscv_pkg::YPteYr]))) ||
      ((pte_pbmt != riscv_pkg::PbmtPma) &&
       (!pte_is_leaf || !pbmte_q || (pte_pbmt == riscv_pkg::PbmtReserved)));
`else
  assign pte_reserved_bad = (pte[riscv_pkg::PteNapotBit] && !pte_napot_ok) || (|pte[60:54]) ||
      ((pte_pbmt != riscv_pkg::PbmtPma) &&
       (!pte_is_leaf || !pbmte_q || (pte_pbmt == riscv_pkg::PbmtReserved)));
`endif
  // V=0, the reserved W&!R encoding, or a non-leaf with D, A, or U set. The
  // privileged spec reserves those three bits in a non-leaf PTE, and a walk
  // that finds a reserved bit set raises a page fault.
  logic pte_invalid;
  assign pte_invalid = !pte_v || (!pte_r && pte_w) || (!pte_is_leaf && (pte_d || pte_a || pte_u));
  logic superpage_misaligned;
  always_comb begin
    unique case (level_q)
      2'd2:    superpage_misaligned = |pte_ppn[17:0];
      2'd1:    superpage_misaligned = |pte_ppn[8:0];
      default: superpage_misaligned = 1'b0;
    endcase
  end
  // ---------------------------------------------------------------------------
  // Walk cache (upper-level pointers)
  // ---------------------------------------------------------------------------
  // Entries keep the configured physical PPN width. A pointer with nonzero
  // bits above it is never cached; the cached-DDR window lies below it.
  localparam bit PwcEnabled = (PWC_L1_ENTRIES != 0) || (PWC_ROOT_ENTRIES != 0);
  localparam int unsigned PwcL1N = (PWC_L1_ENTRIES != 0) ? PWC_L1_ENTRIES : 1;
  localparam int unsigned PwcRootN = (PWC_ROOT_ENTRIES != 0) ? PWC_ROOT_ENTRIES : 1;
  localparam int unsigned PwcL1IdxBits = (PwcL1N > 1) ? $clog2(PwcL1N) : 1;
  localparam int unsigned PwcRootIdxBits = (PwcRootN > 1) ? $clog2(PwcRootN) : 1;
  localparam int unsigned PwcPpnBits = riscv_pkg::PhysAddrBits - 12;

  logic [PwcL1N-1:0] pwc_l1_valid_q;
  logic [17:0] pwc_l1_tag_q[PwcL1N];  // VPN[26:9]
  logic [PwcPpnBits-1:0] pwc_l1_ppn_q[PwcL1N];  // the level-0 table
  logic [PwcL1IdxBits-1:0] pwc_l1_repl_q;
  logic [PwcRootN-1:0] pwc_root_valid_q;
  logic [8:0] pwc_root_tag_q[PwcRootN];  // VPN[26:18]
  logic [PwcPpnBits-1:0] pwc_root_ppn_q[PwcRootN];  // the level-1 table
  logic [PwcRootIdxBits-1:0] pwc_root_repl_q;
  // G accumulated from the pointers above (a G on a non-leaf PTE makes every
  // mapping below it global); a hit resumes the walk with it.
  logic [PwcL1N-1:0] pwc_l1_g_q;
  logic [PwcRootN-1:0] pwc_root_g_q;
  logic g_acc_q;

  // Single-cycle walk-cache lookup: PTW_PWC compares the tags with the
  // registered VPN, selects the matching pointer through an AND-OR mux, and
  // registers the starting level and table pointer into PTW_ISSUE.
  logic [PwcL1N-1:0] pwc_l1_match_c;
  logic [PwcRootN-1:0] pwc_root_match_c;
  logic pwc_l1_hit, pwc_root_hit;
  logic [PwcPpnBits-1:0] pwc_l1_ppn, pwc_root_ppn;
  logic pwc_l1_g, pwc_root_g;
  always_comb begin
    for (int e = 0; e < PwcL1N; e++) begin
      pwc_l1_match_c[e] = (PWC_L1_ENTRIES != 0) && pwc_l1_valid_q[e] &&
          (pwc_l1_tag_q[e] == vpn_q[26:9]);
    end
    for (int e = 0; e < PwcRootN; e++) begin
      pwc_root_match_c[e] = (PWC_ROOT_ENTRIES != 0) && pwc_root_valid_q[e] &&
          (pwc_root_tag_q[e] == vpn_q[26:18]);
    end
    pwc_l1_ppn   = '0;
    pwc_root_ppn = '0;
    pwc_l1_g     = 1'b0;
    pwc_root_g   = 1'b0;
    for (int e = 0; e < PwcL1N; e++) begin
      pwc_l1_ppn |= {PwcPpnBits{pwc_l1_match_c[e]}} & pwc_l1_ppn_q[e];
      pwc_l1_g |= pwc_l1_match_c[e] & pwc_l1_g_q[e];
    end
    for (int e = 0; e < PwcRootN; e++) begin
      pwc_root_ppn |= {PwcPpnBits{pwc_root_match_c[e]}} & pwc_root_ppn_q[e];
      pwc_root_g |= pwc_root_match_c[e] & pwc_root_g_q[e];
    end
  end
  assign pwc_l1_hit   = |pwc_l1_match_c;
  assign pwc_root_hit = |pwc_root_match_c;

  // Fill when a walk that is not poisoned descends through a pointer: the
  // pointer read at level 2 into the root array, at level 1 into the level-1
  // array. PTW_DECODE records the descent (pwc_*_sel_q); the fill lands
  // on the next edge, from the registered pointer and its registered address
  // check, for timing. The pointer passed the reference classification and
  // the address check, which is why PTW_PWC may set ptr_addr_ok_q for a
  // hit. A discard on either cycle cancels the fill: it clears the valid
  // bits with priority. PTW_DECODE registers the target entry one-hot
  // (pwc_*_sel_q) with the pointer's address and high-bit checks, so each
  // entry's write enable is a register, for timing. A select is set only
  // when no discard is pending, and a discard in the fill cycle clears the
  // valid bits with priority, so a cancelled write leaves an invalid entry.
  logic [  PwcL1N-1:0] pwc_l1_sel_q;
  logic [PwcRootN-1:0] pwc_root_sel_q;
  logic pwc_fill_root, pwc_fill_l1;
  assign pwc_fill_l1   = |pwc_l1_sel_q;
  assign pwc_fill_root = |pwc_root_sel_q;

  always_ff @(posedge i_clk) begin
    if (i_rst || i_discard) begin
      pwc_l1_valid_q   <= '0;
      pwc_root_valid_q <= '0;
    end else begin
      pwc_l1_valid_q   <= pwc_l1_valid_q | pwc_l1_sel_q;
      pwc_root_valid_q <= pwc_root_valid_q | pwc_root_sel_q;
    end
  end

  always_ff @(posedge i_clk) begin
    for (int e = 0; e < PwcL1N; e++) begin
      if (pwc_l1_sel_q[e]) begin
        pwc_l1_tag_q[e] <= vpn_q[26:9];
        pwc_l1_ppn_q[e] <= ptr_ppn_q[PwcPpnBits-1:0];
        pwc_l1_g_q[e]   <= g_acc_q;
      end
    end
    for (int e = 0; e < PwcRootN; e++) begin
      if (pwc_root_sel_q[e]) begin
        pwc_root_tag_q[e] <= vpn_q[26:18];
        pwc_root_ppn_q[e] <= ptr_ppn_q[PwcPpnBits-1:0];
        pwc_root_g_q[e]   <= g_acc_q;
      end
    end
    if (i_rst) begin
      pwc_l1_repl_q   <= '0;
      pwc_root_repl_q <= '0;
    end else begin
      if (pwc_fill_l1)
        pwc_l1_repl_q <= (32'(pwc_l1_repl_q) == PwcL1N - 1) ? '0 : pwc_l1_repl_q + 1'b1;
      if (pwc_fill_root)
        pwc_root_repl_q <= (32'(pwc_root_repl_q) == PwcRootN - 1) ? '0 : pwc_root_repl_q + 1'b1;
    end
  end

  // ---------------------------------------------------------------------------
  // FSM
  // ---------------------------------------------------------------------------
  assign o_req_ready = (state_q == PTW_IDLE) && !i_discard;
  assign o_resp_valid = (state_q == PTW_RESP) && !discard_q && !i_discard;
  assign o_resp = resp_q;
  assign o_busy = (state_q != PTW_IDLE);

  // Capture the selected PTE on every cycle in PTW_WAIT: the response cycle
  // is the last one, so PTW_DECODE sees the response's PTE. The enable is a
  // state decode only, for timing.
  always_ff @(posedge i_clk) begin
    if (state_q == PTW_WAIT) pte_q <= pte_live;
  end

  // PTW_DECODE descends through a pointer: select the entry that the fill
  // writes on the next edge (PTW_ISSUE always follows a descent).
  logic pwc_descend;
  assign pwc_descend = (state_q == PTW_DECODE) && !discard_q && !i_discard &&
      !pte_reserved_bad && !pte_invalid && !pte_is_leaf && (level_q != 2'd0) &&
      ppn_addr_ok(
      pte_ppn
  ) && !(|(riscv_pkg::XLEN'(pte_ppn) >> PwcPpnBits));
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pwc_l1_sel_q   <= '0;
      pwc_root_sel_q <= '0;
    end else begin
      for (int e = 0; e < PwcL1N; e++) begin
        pwc_l1_sel_q[e] <= pwc_descend && (level_q == 2'd1) && (PWC_L1_ENTRIES != 0) &&
            (32'(pwc_l1_repl_q) == e);
      end
      for (int e = 0; e < PwcRootN; e++) begin
        pwc_root_sel_q[e] <= pwc_descend && (level_q == 2'd2) && (PWC_ROOT_ENTRIES != 0) &&
            (32'(pwc_root_repl_q) == e);
      end
    end
  end

  // A miss can reach the walker in the lookup cycle. Prepare other transitions
  // first so the request only decides whether an idle walker starts.
  localparam ptw_state_e WalkStart = PwcEnabled ? PTW_PWC : PTW_ISSUE;
  (* keep = "true" *) logic can_start;
  assign can_start = (state_q == PTW_IDLE) && !i_discard;
  (* keep = "true" *) ptw_state_e state_settled;
  always_comb begin
    unique case (state_q)
      // A discard ends the walk before any read.
      PTW_PWC: state_settled = (discard_q || i_discard) ? PTW_IDLE : PTW_ISSUE;
      PTW_ISSUE: begin
        // A walk poisoned on an earlier cycle has nothing in flight and
        // ends here. A discard arriving this cycle cannot stop a read that
        // fires now, because the presented valid is registered: the walk
        // continues into PTW_WAIT poisoned, consumes its response, and
        // answers nothing.
        if (discard_q) state_settled = PTW_IDLE;
        else if (!ptr_addr_ok_q) state_settled = PTW_RESP;
        else state_settled = i_line_req_ready ? PTW_WAIT : PTW_ISSUE;
      end
      PTW_WAIT: begin
        if (!i_line_resp_valid) state_settled = PTW_WAIT;
        else if (ENABLE_RESPONSE_ERRORS && i_line_resp_error) state_settled = PTW_RESP;
        else state_settled = PTW_DECODE;
      end
      // Only a valid pointer above the last level descends.
      PTW_DECODE:
      state_settled = (pte_reserved_bad || pte_invalid || pte_is_leaf || (level_q == 2'd0)) ?
          PTW_RESP : PTW_ISSUE;
      // An idle walker waits for a request; the response lasts one cycle.
      default: state_settled = PTW_IDLE;
    endcase
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state_q <= PTW_IDLE;
      discard_q <= 1'b0;
      line_req_valid_q <= 1'b0;
    end else begin
      state_q <= (can_start && i_req_valid) ? WalkStart : state_settled;
      if (i_discard) discard_q <= 1'b1;
      // Only entry into ISSUE or a held ISSUE can present a read next cycle.
      line_req_valid_q <= 1'b0;
      unique case (state_q)
        PTW_IDLE: begin
          discard_q     <= 1'b0;
          // Sample payload on every idle edge. It is unused until a request fires,
          // whose accepting edge captures the requested VPN and root.
          vpn_q         <= i_req_vpn;
          level_q       <= 2'd2;
          g_acc_q       <= 1'b0;
          pbmte_q       <= i_pbmte;
          ptr_ppn_q     <= i_root_ppn;
          ptr_addr_ok_q <= ppn_addr_ok(i_root_ppn);
          if (!PwcEnabled && i_req_valid && !i_discard)
            line_req_valid_q <= ppn_addr_ok(i_root_ppn);
        end

        PTW_PWC: begin
          // vpn_q, the root and its address check were captured on accept.
          // The arrays clear on a discard's edge.
          if (!(discard_q || i_discard)) begin
            if (pwc_l1_hit) begin
              ptr_ppn_q        <= riscv_pkg::PtePpnBits'(pwc_l1_ppn);
              ptr_addr_ok_q    <= 1'b1;
              level_q          <= 2'd0;
              g_acc_q          <= pwc_l1_g;
              line_req_valid_q <= 1'b1;
            end else if (pwc_root_hit) begin
              ptr_ppn_q        <= riscv_pkg::PtePpnBits'(pwc_root_ppn);
              ptr_addr_ok_q    <= 1'b1;
              level_q          <= 2'd1;
              g_acc_q          <= pwc_root_g;
              line_req_valid_q <= 1'b1;
            end else begin
              line_req_valid_q <= ptr_addr_ok_q;
            end
          end
        end
        PTW_ISSUE: begin
          line_req_valid_q <= ptr_addr_ok_q && !discard_q && !i_discard && !i_line_req_ready;
          if (!discard_q) begin
            if (!ptr_addr_ok_q) begin
              // A bad PTE address never issues a read: answer DFAULT_ACCESS here.
              resp_q            <= '0;
              resp_q.fault_kind <= riscv_pkg::DFAULT_ACCESS;
              resp_q.vpn        <= vpn_q;
            end else if (i_line_req_ready) begin
              pte_dword_sel_q <= pte_pa[LineAddrLow-1:3];
            end
          end
        end
        PTW_WAIT: begin
          if (i_line_resp_valid) begin
            // Single-id master with one read in flight, so any response
            // belongs to this walk. Capture this level's PTE; PTW_DECODE
            // classifies it.
            if (ENABLE_RESPONSE_ERRORS && i_line_resp_error) begin
              resp_q <= '0;
              resp_q.fault_kind <= riscv_pkg::DFAULT_ACCESS;
              resp_q.vpn <= vpn_q;
            end
          end
        end
        PTW_DECODE: begin
          begin
            resp_q     <= '0;
            resp_q.vpn <= vpn_q;
            if (pte_reserved_bad || pte_invalid) begin
              resp_q.fault_kind <= riscv_pkg::DFAULT_PAGE;
            end else if (pte_is_leaf) begin
              if (superpage_misaligned || !pte_a) begin
                resp_q.fault_kind <= riscv_pkg::DFAULT_PAGE;
`ifdef FROST_RVY
                // RVY: an A=0 leaf (leaf_a0, below) keeps its payload for the
                // tests that come before the A test. Preprocessed out without
                // RVY, so that build is unchanged.
                if (!superpage_misaligned) begin
                  resp_q.pbmt <= pte_pbmt;
                  resp_q.ppn <= riscv_pkg::pbmt_leaf_ppn(leaf_ppn, pte_pbmt);
                  resp_q.level <= level_q;
                  resp_q.perm_r <= pte_r;
                  resp_q.perm_w <= pte_w;
                  resp_q.perm_x <= pte_x;
                  resp_q.perm_u <= pte_u;
                  resp_q.perm_d <= pte_d;
                  resp_q.perm_g <= g_acc_q || pte[riscv_pkg::PteFlagG];
                end
`endif
              end else begin
                // Keep permissions on a refused NC or IO leaf: a page-permission
                // fault has priority over its physical-access refusal.
                resp_q.fault_kind <= riscv_pkg::pbmt_leaf_access_fault(
                    leaf_ppn, pte_pbmt, level_q
                ) ? riscv_pkg::DFAULT_ACCESS : riscv_pkg::DFAULT_NONE;
                resp_q.pbmt <= pte_pbmt;
                resp_q.ppn <= riscv_pkg::pbmt_leaf_ppn(leaf_ppn, pte_pbmt);
                resp_q.level <= level_q;
                resp_q.perm_r <= pte_r;
                resp_q.perm_w <= pte_w;
                resp_q.perm_x <= pte_x;
                resp_q.perm_u <= pte_u;
                resp_q.perm_d <= pte_d;
                resp_q.perm_g <= g_acc_q || pte[riscv_pkg::PteFlagG];
              end
            end else if (level_q == 2'd0) begin
              // Non-leaf at the last level: no level below it.
              resp_q.fault_kind <= riscv_pkg::DFAULT_PAGE;
            end else begin
              ptr_ppn_q <= pte_ppn;
              ptr_addr_ok_q <= ppn_addr_ok(pte_ppn);
              g_acc_q <= g_acc_q || pte[riscv_pkg::PteFlagG];
              level_q <= level_q - 2'd1;
              line_req_valid_q <= ppn_addr_ok(pte_ppn) && !discard_q && !i_discard;
            end
          end
        end
        // PTW_RESP is a one-cycle pulse, suppressed when poisoned.
        default: ;
      endcase
    end
  end
  // RVY: the response's capability field, registered beside resp_q. A leaf
  // payload carries the leaf's field; leaf_a0 marks the A=0 refusal that
  // carries one. Every other response has neither.
  if (riscv_pkg::RVY) begin : gen_rvy_resp
    riscv_pkg::ptw_rvy_t resp_rvy_q;
    always_ff @(posedge i_clk) begin
      if (state_q == PTW_IDLE) yrge_q <= i_yrge;
      if ((state_q == PTW_ISSUE) || (state_q == PTW_WAIT)) resp_rvy_q <= '0;
      if (state_q == PTW_DECODE) begin
        resp_rvy_q <= '0;
        if (!pte_reserved_bad && !pte_invalid && pte_is_leaf && !superpage_misaligned) begin
          resp_rvy_q.rvy <= pte_rvy;
          resp_rvy_q.leaf_a0 <= !pte_a;
        end
      end
    end
    assign o_resp_rvy = resp_rvy_q;
  end else begin : gen_no_rvy_resp
    assign yrge_q = 1'b0;
    assign o_resp_rvy = '0;
  end

`ifndef SYNTHESIS
  // Check the registered valid against its state-derived reference, including
  // a cycle in which a live discard coincides with a legal final request fire.
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      p_line_req_valid_twin_exact :
      assert (o_line_req_valid == ((state_q == PTW_ISSUE) && ptr_addr_ok_q && !discard_q));
    end
  end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
  // ptr_addr_ok_q equals the live address check in every cycle the FSM uses it
  // (PTW_ISSUE).
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst && (state_q == PTW_ISSUE)) begin
      p_ptr_addr_ok_twin_exact : assert (ptr_addr_ok_q == pte_addr_ok);
    end
  end
`endif
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
  // A response while idle, or a second response mid-walk, means the port
  // delivered something this walker never asked for.
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst && i_line_resp_valid && (state_q != PTW_WAIT))
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("ptw: line response in state %0d (id=%0d)", state_q, i_line_resp_id);
  end
`endif
`endif
`ifdef FORMAL
  // Compare PTE classification with a reference. The line port may respond
  // only while a read is outstanding.
  logic f_past_valid;
  initial f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;
  initial assume (i_rst);
  logic f_outstanding;  // a line read has fired and not yet answered
  always_ff @(posedge i_clk) begin
    if (i_rst) f_outstanding <= 1'b0;
    else if (o_line_req_valid && i_line_req_ready) f_outstanding <= 1'b1;
    else if (i_line_resp_valid) f_outstanding <= 1'b0;
  end
  always_comb if (i_line_resp_valid) assume (f_outstanding);
  // Request bookkeeping: the accepted VPN, and the last PTE read and its level.
  logic [riscv_pkg::Sv39VpnBits-1:0] f_req_vpn;
  logic f_pbmte;  // menvcfg.PBMTE when the walk was accepted
  logic f_yrge;  // mstatus.YRGE when the walk was accepted (RVY)
  always_ff @(posedge i_clk) begin
    if (i_req_valid && o_req_ready) begin
      f_req_vpn <= i_req_vpn;
      f_pbmte   <= i_pbmte;
      f_yrge    <= i_yrge;
    end
  end
  logic [63:0] f_pte;
  logic [1:0] f_level;
  logic f_pte_seen;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_pte_seen <= 1'b0;
    else if ((state_q == PTW_WAIT) && i_line_resp_valid) begin
      f_pte <= pte_live;
      f_level <= level_q;
      f_pte_seen <= 1'b1;
    end else if (state_q == PTW_IDLE) f_pte_seen <= 1'b0;
  end
  // Reference classification of the last PTE read.
  logic f_g_reserved, f_g_invalid, f_g_leaf, f_g_misaligned, f_g_a0;
  // Svpbmt: the leaf's PBMT field, whether the reserved encodings or a
  // disabled extension fault it, whether NC or IO overlaps DDR without an
  // alias or the window region [PbmtAliasCoverLimit, PbmtFaultLimit), and
  // whether the leaf's own PPN is in the window.
  logic [1:0] f_g_pbmt;
  logic f_g_pbmt_reserved, f_g_pbmt_ddr, f_g_pbmt_refused, f_g_pbmt_window;
  logic [63:0] f_g_base, f_g_bytes;
  // Svnapot: a valid NAPOT leaf, and the PPN the walk answers for a leaf.
  logic f_g_napot;
  logic f_g_rvy_reserved;
  logic [riscv_pkg::PtePpnBits-1:0] f_g_ppn;
  always_comb begin
    f_g_leaf = f_pte[1] || f_pte[3];
    f_g_pbmt = f_pte[62:61];
    // Svpbmt chapter: a non-leaf PBMT must be zero, a leaf PBMT of 3 is
    // reserved, and with menvcfg.PBMTE clear the bits are reserved.
    f_g_pbmt_reserved = (f_g_pbmt != 2'd0) && (!f_g_leaf || !f_pbmte || (f_g_pbmt == 2'd3));
    // Svnapot table: N = 1 names a 64 KiB range only in a level-0 leaf with
    // ppn[0][3:0] = 1000; every other N = 1 encoding is reserved. The
    // translation of such a leaf takes ppn[0][3:0] from vpn[0][3:0].
    f_g_napot = f_pte[63] && f_g_leaf && (f_level == 2'd0) && (f_pte[13:10] == 4'b1000);
    // RVY: bits 58:55 are the capability field: reserved in a non-leaf, and
    // bits 57:55 reserved in a leaf unless the walk started with YRGE set.
    f_g_rvy_reserved = !riscv_pkg::RVY ? (|f_pte[58:55]) :
        (!f_g_leaf ? (|f_pte[58:55]) : (!f_yrge && (|f_pte[57:55])));
    f_g_reserved = (f_pte[63] && !f_g_napot) || (|f_pte[60:59]) || f_pte[54] ||
        f_g_rvy_reserved || f_g_pbmt_reserved;
    f_g_ppn = f_g_napot ? {f_pte[53:14], f_req_vpn[3:0]} : f_pte[53:10];
    // Check interval overlap independently using the exclusive leaf end.
    f_g_base = {8'b0, f_g_ppn, 12'h000};
    f_g_bytes = (f_level == 2) ? 64'h4000_0000 : (f_level == 1) ? 64'h20_0000 : 64'h1000;
    f_g_pbmt_ddr = riscv_pkg::pma_cached_ok(f_g_base);
    f_g_pbmt_refused = (f_g_pbmt != 2'd0) && (f_g_base < riscv_pkg::PbmtFaultLimit) &&
        (f_g_base + f_g_bytes > riscv_pkg::PbmtAliasCoverLimit);
    // The window decode does not depend on PbmtFaultLimit. It leaves out the
    // addresses that an alias of an RVY build's tag table would have.
    f_g_pbmt_window = (f_g_pbmt != 2'd0) && (riscv_pkg::pma_pbmt_alias_ok(f_g_base) ||
        (riscv_pkg::RvyTagTable && riscv_pkg::PbmtAliasEnabled &&
         riscv_pkg::DdrCapacityLog2Bytes <= 30 &&
         f_g_base >= riscv_pkg::PmaCachedLimit + riscv_pkg::PbmtAliasOffset &&
         f_g_base < riscv_pkg::DdrLimit + riscv_pkg::PbmtAliasOffset));
    // D (7), A (6), and U (4) are reserved in a non-leaf PTE.
    f_g_invalid = !f_pte[0] || (!f_pte[1] && f_pte[2]) ||
                  (!f_g_leaf && (f_pte[7] || f_pte[6] || f_pte[4]));
    unique case (f_level)
      2'd2: f_g_misaligned = |f_pte[27:10];
      2'd1: f_g_misaligned = |f_pte[18:10];
      default: f_g_misaligned = 1'b0;
    endcase
    f_g_a0 = !f_pte[6];
  end
  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      // Ready rises only in idle, no read is presented while one is
      // outstanding, and every presented read targets cached DDR.
      p_ready_idle : assert (!o_req_ready || (state_q == PTW_IDLE));
      p_single_read : assert (!(o_line_req_valid && f_outstanding));
      if (o_line_req_valid)
        p_read_in_ddr : assert (riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(o_line_req_addr)));
      // A poisoned walk never answers.
      if (discard_q || i_discard) p_discard_silent : assert (!o_resp_valid);
      // With response errors enabled, an errored PTE read terminates the walk
      // directly in PTW_RESP with DFAULT_ACCESS and zero PBMT (never filling PWC).
      if (ENABLE_RESPONSE_ERRORS && !$past(i_rst) &&
          $past(state_q == PTW_WAIT && i_line_resp_valid && i_line_resp_error)) begin
        p_line_resp_error_access :
        assert (state_q == PTW_RESP && resp_q.fault_kind == riscv_pkg::DFAULT_ACCESS &&
                resp_q.pbmt == 2'd0 && resp_q.vpn == f_req_vpn);
      end
      // A walk descends only through a pointer the reference classification
      // accepts. DECODE moves to ISSUE only to descend, and f_pte still holds
      // the PTE that DECODE classified.
      if (!$past(i_rst) && ($past(state_q) == PTW_DECODE) && (state_q == PTW_ISSUE)) begin
        p_descend_valid_pointer :
        assert (f_pte_seen && !f_g_reserved && !f_g_invalid && !f_g_leaf && (f_level != 2'd0));
      end
      // Response contents against the reference classification.
      if (o_resp_valid) begin
        p_resp_vpn_echo : assert (o_resp.vpn == f_req_vpn);
        if (o_resp.fault_kind == riscv_pkg::DFAULT_NONE) begin
          p_ok_is_clean_leaf :
          assert (f_pte_seen && !f_g_reserved && !f_g_invalid && f_g_leaf &&
                  !f_g_misaligned && !f_g_a0 && !f_g_pbmt_refused);
          p_ok_payload :
          assert (o_resp.level == f_level &&
                  o_resp.perm_r == f_pte[1] && o_resp.perm_w == f_pte[2] &&
                  o_resp.perm_x == f_pte[3] && o_resp.perm_u == f_pte[4] &&
                  o_resp.perm_d == f_pte[7]);
          // The PBMT field reaches the fill unchanged; it is never the
          // reserved 3 and is zero while PBMTE was clear.
          p_ok_pbmt :
          assert (o_resp.pbmt == f_g_pbmt && o_resp.pbmt != 2'd3 && (f_pbmte || o_resp.pbmt == 0));
          // The reference PPN includes NAPOT substitution. NC or IO over DDR
          // answers its alias: uncached, in the alias window, naming the same bytes.
          if ((f_g_pbmt != 2'd0) && f_g_pbmt_ddr) begin
            p_ok_alias_ppn :
            assert (o_resp.ppn ==
                    (f_g_ppn | riscv_pkg::PtePpnBits'(riscv_pkg::PbmtAliasOffset >> 12)));
            p_ok_alias_moved : assert (o_resp.ppn != f_g_ppn);
            p_ok_alias_uncached : assert (!riscv_pkg::pma_cached_ok({8'b0, o_resp.ppn, 12'h000}));
            p_ok_alias_window : assert (riscv_pkg::pma_pbmt_alias_ok({8'b0, o_resp.ppn, 12'h000}));
            p_ok_alias_real :
            assert (riscv_pkg::pbmt_alias_real(
                {8'b0, o_resp.ppn, 12'h000}
            ) == {8'b0, f_g_ppn, 12'h000});
          end else begin
            p_ok_ppn : assert (o_resp.ppn == f_g_ppn);
            // Only the relocation above answers a PPN in the alias window.
            p_ok_not_window : assert (!f_g_pbmt_window);
          end
          // Svnapot: a NAPOT answer is a level-0 translation of the walked
          // page inside the PTE's 64 KiB range.
          if (f_g_napot) begin
            p_ok_napot_level : assert (o_resp.level == 2'd0);
            p_ok_napot_page : assert (o_resp.ppn[3:0] == f_req_vpn[3:0]);
          end
        end
        if (o_resp.fault_kind == riscv_pkg::DFAULT_PAGE) begin
          p_page_has_reason :
          assert (f_pte_seen && (f_g_reserved || f_g_invalid ||
                                 (f_g_leaf && (f_g_misaligned || f_g_a0)) ||
                                 (!f_g_leaf && (f_level == 2'd0))));
          // RVY: only the A=0 refusal of a valid, aligned leaf carries a payload.
          if (!o_resp_rvy.leaf_a0) p_page_pbmt_zero : assert (o_resp.pbmt == 2'd0);
        end
        if (riscv_pkg::RVY) begin
          // A leaf payload carries the leaf's capability field, which has no
          // reserved bit set; every other response carries none.
          if ((o_resp.fault_kind == riscv_pkg::DFAULT_NONE) || o_resp_rvy.leaf_a0 ||
              ((o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) && f_pte_seen &&
               ($past(state_q) == PTW_DECODE))) begin
            p_rvy_field : assert (o_resp_rvy.rvy == f_pte[58:55]);
            p_rvy_field_legal : assert (f_yrge || (o_resp_rvy.rvy[2:0] == 3'd0));
          end else begin
            p_rvy_field_zero : assert (o_resp_rvy.rvy == '0);
          end
          // leaf_a0 exactly on the A=0 refusal of an otherwise valid, aligned
          // leaf, with that leaf's payload.
          p_rvy_leaf_a0_exact :
          assert (o_resp_rvy.leaf_a0 ==
                  ((o_resp.fault_kind == riscv_pkg::DFAULT_PAGE) && f_pte_seen &&
                   ($past(state_q) == PTW_DECODE) && !f_g_reserved && !f_g_invalid && f_g_leaf &&
                   !f_g_misaligned && f_g_a0));
          if (o_resp_rvy.leaf_a0) begin
            p_rvy_leaf_a0_payload :
            assert (o_resp.pbmt == f_g_pbmt && o_resp.level == f_level &&
                    o_resp.ppn == riscv_pkg::pbmt_leaf_ppn(f_g_ppn, f_g_pbmt) &&
                    o_resp.perm_r == f_pte[1] && o_resp.perm_w == f_pte[2] &&
                    o_resp.perm_x == f_pte[3] && o_resp.perm_u == f_pte[4] &&
                    o_resp.perm_d == f_pte[7]);
          end
          // A set Y bit alone never refuses a leaf.
          c_rvy_leaf_y :
          cover (o_resp.fault_kind == riscv_pkg::DFAULT_NONE && o_resp_rvy.rvy == 4'b1000);
          c_rvy_leaf_svyrg :
          cover (o_resp.fault_kind == riscv_pkg::DFAULT_NONE && o_resp_rvy.rvy == 4'b0111);
          c_rvy_leaf_a0 : cover (o_resp_rvy.leaf_a0 && !o_resp_rvy.rvy[3]);
        end
        // An access fault comes from a refused PTE address (no PTE was read
        // for it) or from NC or IO over DDR without an alias or over the window
        // region [PbmtAliasCoverLimit, PbmtFaultLimit).
        if (o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS && f_pte_seen && ($past(
                state_q
            ) == PTW_DECODE)) begin
          p_access_pbmt_reason :
          assert (!f_g_reserved && !f_g_invalid && f_g_leaf && !f_g_misaligned && !f_g_a0 &&
                  f_g_pbmt_refused);
          // The leaf payload, with the PPN after any NAPOT substitution. RVY:
          // a superpage that starts in DDR with an alias and reaches the tag
          // table, which has none, is refused with its first page's alias.
          p_access_pbmt_payload :
          assert (o_resp.pbmt == f_g_pbmt &&
                  o_resp.ppn == (riscv_pkg::RVY ? riscv_pkg::pbmt_leaf_ppn(f_g_ppn, f_g_pbmt) :
                                 f_g_ppn) &&
                  o_resp.level == f_level && o_resp.perm_r == f_pte[1] &&
                  o_resp.perm_w == f_pte[2] && o_resp.perm_x == f_pte[3] &&
                  o_resp.perm_u == f_pte[4] && o_resp.perm_d == f_pte[7]);
        end
        if (o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS && o_resp.pbmt != 0)
          p_access_leaf_marker :
          assert (f_pte_seen && f_g_pbmt_refused && ($past(state_q) == PTW_DECODE));
        // A reserved PBMT, or any PBMT while PBMTE was clear, never answers
        // a translation.
        if (f_pte_seen && f_g_pbmt_reserved && ($past(state_q) == PTW_DECODE))
          p_pbmt_reserved_faults : assert (o_resp.fault_kind == riscv_pkg::DFAULT_PAGE);
        // ACCESS needs no PTE: the pointer address was refused.
        p_no_misalign_kind : assert (o_resp.fault_kind != riscv_pkg::DFAULT_MISALIGN);
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      c_ok_1g :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE && o_resp.level == 2'd2);
      c_ok_4k :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE && o_resp.level == 2'd0);
      // The supervisor RWXAD leaf in svnapot_leaf.S maps VPN 0x13 to PPN
      // 0x80013, replacing the encoded low nibble 8 with 3.
      c_ok_napot :
      cover (f_pte_seen && f_g_napot && f_pte == 64'h8000_0000_2000_60cf && f_req_vpn == 27'h13 &&
             o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE && o_resp.level == 2'd0 &&
             o_resp.vpn == f_req_vpn && o_resp.ppn == 44'h80013 &&
             o_resp.pbmt == riscv_pkg::PbmtPma && o_resp.perm_r && o_resp.perm_w &&
             o_resp.perm_x && !o_resp.perm_u && o_resp.perm_d);
      c_page : cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_PAGE);
      c_access : cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS);
      // Only maps with an alias can answer an alias PPN or refuse a leaf that
      // names the window.
      if (riscv_pkg::PbmtAliasEnabled) begin
        c_pbmt_nc_alias :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
               o_resp.pbmt == riscv_pkg::PbmtNc && f_g_pbmt_ddr);
        c_pbmt_io_alias :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
               o_resp.pbmt == riscv_pkg::PbmtIo && f_g_pbmt_ddr && o_resp.level == 2'd1);
        c_pbmt_nc_window_fault :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS &&
               o_resp.pbmt == riscv_pkg::PbmtNc && f_g_pbmt_window);
        c_pbmt_io_window_fault :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS &&
               o_resp.pbmt == riscv_pkg::PbmtIo && f_g_pbmt_window);
      end
      c_pbmt_nc_device :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
             o_resp.pbmt == riscv_pkg::PbmtNc &&
             riscv_pkg::pma_device_ok({8'b0, o_resp.ppn, 12'h000}));
      c_pbmt_io_device :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
             o_resp.pbmt == riscv_pkg::PbmtIo &&
             riscv_pkg::pma_device_ok({8'b0, o_resp.ppn, 12'h000}));
      c_pbmt_reserved_fault :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_PAGE && f_g_leaf &&
             f_g_pbmt == 2'd3 && f_pbmte);
      c_pbmte_off_fault :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_PAGE && f_g_leaf &&
             f_g_pbmt == riscv_pkg::PbmtNc && !f_pbmte && !f_g_invalid && !f_g_a0);
      // Disabled-alias maps refuse every NC/IO DDR leaf; wide maps also
      // refuse the uncovered tail. Reach both types with their leaf payload.
      if (!riscv_pkg::PbmtAliasEnabled || riscv_pkg::DdrCapacityLog2Bytes >= 32) begin
        c_pbmt_nc_no_alias_fault :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS &&
               o_resp.pbmt == riscv_pkg::PbmtNc && f_g_pbmt_refused && !f_g_pbmt_window);
        c_pbmt_io_no_alias_fault :
        cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS &&
               o_resp.pbmt == riscv_pkg::PbmtIo && f_g_pbmt_refused && !f_g_pbmt_window);
      end
      c_pbmt_nonleaf_fault :
      cover (o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_PAGE && !f_g_leaf &&
             f_g_pbmt != 2'd0 && !f_g_invalid);
      c_discarded_walk : cover ($past(discard_q) && (state_q == PTW_IDLE));
      if (ENABLE_RESPONSE_ERRORS) begin
        c_line_resp_error_access :
        cover ($past(
            state_q == PTW_WAIT && i_line_resp_valid && i_line_resp_error && !discard_q &&
            !i_discard
        ) && o_resp_valid && (o_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) &&
            (o_resp.pbmt == 2'd0));
        c_line_resp_error_discarded :
        cover ($past(
            state_q == PTW_WAIT && i_line_resp_valid && i_line_resp_error &&
            (discard_q || i_discard)
        ) && (state_q == PTW_RESP) && !o_resp_valid);
      end
    end
  end

  // Walk cache. The watched line stays fixed throughout the base proof and
  // between discards in PTW_EPOCH_PROOF. Every cached pointer read
  // from that line must equal the pointer the line holds and be a valid
  // non-leaf PTE: the cache never returns an invalid PTE or a value memory
  // does not hold. The other properties: a discard empties the cache, only a
  // walk accepted after the last discard fills it, a fill is a pointer the
  // reference classification accepts at the walk's level, each tag occupies
  // at most one entry, and a hit starts the walk at the level below with the
  // cached table.
  (* anyconst *) logic [riscv_pkg::PhysAddrBits-1:0] f_watch_line;
`ifdef PTW_EPOCH_PROOF
  // A discard invalidates both pointer arrays at this edge. A read already
  // issued (including one accepted on this edge) belongs to the old image.
  (* anyseq *) logic [LINE_BYTES*8-1:0] f_new_image;
  logic [LINE_BYTES*8-1:0] f_watch_data, f_read_image;
  always_ff @(posedge i_clk) begin
    if (i_rst || i_discard) f_watch_data <= f_new_image;
    if (o_line_req_valid && i_line_req_ready) f_read_image <= f_watch_data;
  end
`else
  (* anyconst *) logic [LINE_BYTES*8-1:0] f_watch_data;
`endif
  logic [riscv_pkg::PhysAddrBits-1:0] f_read_addr;
  always_ff @(posedge i_clk) begin
    if (o_line_req_valid && i_line_req_ready) f_read_addr <= o_line_req_addr;
  end
  always_comb begin
    if (i_line_resp_valid && (f_read_addr == f_watch_line))
`ifdef PTW_EPOCH_PROOF
      assume (i_line_resp_rdata == f_read_image);
`else
      assume (i_line_resp_rdata == f_watch_data);
`endif
    assume (f_watch_line[LineAddrLow-1:0] == '0);
  end

  logic f_discard_since_accept;
  always_ff @(posedge i_clk) begin
    if (i_rst || i_discard) f_discard_since_accept <= 1'b1;
    else if (i_req_valid && o_req_ready) f_discard_since_accept <= 1'b0;
  end

  // The PTE address each entry was filled from: the address PTW_DECODE
  // classified, one cycle before the fill.
  logic [riscv_pkg::PhysAddrBits-1:0] f_decode_src_q;
  logic [riscv_pkg::PhysAddrBits-1:0] f_l1_src[PwcL1N];
  logic [riscv_pkg::PhysAddrBits-1:0] f_root_src[PwcRootN];
  always_ff @(posedge i_clk) begin
    if (state_q == PTW_DECODE) f_decode_src_q <= pte_pa[riscv_pkg::PhysAddrBits-1:0];
    if (pwc_fill_l1 && !i_rst) f_l1_src[pwc_l1_repl_q] <= f_decode_src_q;
    if (pwc_fill_root && !i_rst) f_root_src[pwc_root_repl_q] <= f_decode_src_q;
  end

  function automatic logic [63:0] f_watched_pte(input logic [riscv_pkg::PhysAddrBits-1:0] pa);
    begin
      f_watched_pte = f_watch_data[pa[LineAddrLow-1:3]*64+:64];
    end
  endfunction
  function automatic logic f_valid_pointer(input logic [63:0] p);
    begin
      f_valid_pointer = p[0] && !p[1] && !p[2] && !p[3] && !p[4] && !p[6] && !p[7] && !(|p[63:54]);
    end
  endfunction

  // Independent walk-address reference. Shadow entries are populated from
  // the accepted request and the response line's independently selected PTE,
  // rather than the DUT's VPN, pointer mux, level, or selected PTE register.
  // Every issued read must follow this root-to-leaf path. This also checks
  // the tag association and mux selection of a cached pointer.
  logic [17:0] f_l1_tag  [  PwcL1N];
  logic [ 8:0] f_root_tag[PwcRootN];
  logic [riscv_pkg::PtePpnBits-1:0] f_l1_pointer[PwcL1N], f_root_pointer[PwcRootN];
  logic [riscv_pkg::PtePpnBits-1:0] f_start_table, f_table_q;
  logic [1:0] f_start_level, f_ref_level_q;
  logic [riscv_pkg::PtePpnBits+11:0] f_ref_pa, f_last_pa_q;
  logic [8:0] f_ref_index;
  logic [63:0] f_ref_pte, f_last_pte_q;
  logic f_context_valid_q;
  logic [riscv_pkg::PtePpnBits-1:0] f_context_root_q;
  logic f_replaced_l1_q, f_replaced_root_q;

  always_comb begin
    f_start_table = i_root_ppn;
    f_start_level = 2'd2;
    for (int e = 0; e < PwcRootN; e++) begin
      if ((PWC_ROOT_ENTRIES != 0) && pwc_root_valid_q[e] &&
          (f_root_tag[e] == i_req_vpn[26:18])) begin
        f_start_table = f_root_pointer[e];
        f_start_level = 2'd1;
      end
    end
    for (int e = 0; e < PwcL1N; e++) begin
      if ((PWC_L1_ENTRIES != 0) && pwc_l1_valid_q[e] && (f_l1_tag[e] == i_req_vpn[26:9])) begin
        f_start_table = f_l1_pointer[e];
        f_start_level = 2'd0;
      end
    end
    case (f_ref_level_q)
      2'd2: f_ref_index = f_req_vpn[26:18];
      2'd1: f_ref_index = f_req_vpn[17:9];
      default: f_ref_index = f_req_vpn[8:0];
    endcase
    f_ref_pa  = {f_table_q, 12'b0} + {{riscv_pkg::PtePpnBits{1'b0}}, f_ref_index, 3'b0};
    f_ref_pte = i_line_resp_rdata[f_ref_pa[LineAddrLow-1:3]*64+:64];
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_discard) f_context_valid_q <= 1'b0;
    else if (i_req_valid && o_req_ready) begin
      // The port contract requires a satp/root change to discard cached
      // translations. Root values may otherwise vary between idle cycles.
      if (f_context_valid_q) assume (i_root_ppn == f_context_root_q);
      f_context_valid_q <= 1'b1;
      f_context_root_q  <= i_root_ppn;
    end
    if (i_req_valid && o_req_ready) begin
      f_table_q <= f_start_table;
      f_ref_level_q <= f_start_level;
    end else if (i_line_resp_valid && f_outstanding) begin
      f_last_pa_q <= f_ref_pa;
      f_last_pte_q <= f_ref_pte;
      f_table_q <= f_ref_pte[53:10];
      if (f_ref_level_q != 0) f_ref_level_q <= f_ref_level_q - 1'b1;
    end
    for (int e = 0; e < PwcL1N; e++) begin
      if (pwc_l1_sel_q[e]) begin
        f_l1_tag[e] <= f_req_vpn[26:9];
        f_l1_pointer[e] <= f_last_pte_q[53:10];
      end
    end
    for (int e = 0; e < PwcRootN; e++) begin
      if (pwc_root_sel_q[e]) begin
        f_root_tag[e] <= f_req_vpn[26:18];
        f_root_pointer[e] <= f_last_pte_q[53:10];
      end
    end
    if (i_rst) begin
      f_replaced_l1_q   <= 1'b0;
      f_replaced_root_q <= 1'b0;
    end else begin
      if (!i_discard && |(pwc_l1_sel_q & pwc_l1_valid_q)) f_replaced_l1_q <= 1'b1;
      if (!i_discard && |(pwc_root_sel_q & pwc_root_valid_q)) f_replaced_root_q <= 1'b1;
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      if (o_line_req_valid) begin
        p_cached_read_level : assert (level_q == f_ref_level_q);
        p_cached_read_address :
        assert (o_line_req_addr ==
                {f_ref_pa[riscv_pkg::PhysAddrBits-1:LineAddrLow], {LineAddrLow{1'b0}}});
      end
      if (state_q == PTW_DECODE) begin
        p_reference_pte : assert (pte_q == f_last_pte_q);
        p_reference_pte_address : assert (pte_pa == f_last_pa_q);
      end
      c_pwc_l1_replacement : cover (f_replaced_l1_q && o_resp_valid && o_resp.fault_kind == 0);
      c_pwc_root_replacement : cover (f_replaced_root_q && o_resp_valid && o_resp.fault_kind == 0);
      c_pwc_l1_hit_after_replacement :
      cover (f_replaced_l1_q && (state_q == PTW_PWC) && pwc_l1_hit && !i_discard);
    end
  end
  // Name the per-entry scopes, leaving assertion names to the frontend.
  // The builtin formal frontend duplicates explicit assertion labels even
  // inside a generate loop.
  for (genvar e = 0; e < PwcL1N; e++) begin : gen_ref_l1_provenance
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && pwc_l1_valid_q[e])
        assert (pwc_l1_tag_q[e] == f_l1_tag[e] &&
                riscv_pkg::PtePpnBits'(pwc_l1_ppn_q[e]) == f_l1_pointer[e]);
    end
  end
  for (genvar e = 0; e < PwcRootN; e++) begin : gen_ref_root_provenance
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && pwc_root_valid_q[e])
        assert (pwc_root_tag_q[e] == f_root_tag[e] &&
                riscv_pkg::PtePpnBits'(pwc_root_ppn_q[e]) == f_root_pointer[e]);
    end
  end

`ifdef PTW_EPOCH_PROOF
  // Observe the exact PTE, including its word offset. Require the cached
  // pointer to have been used before invalidation when a PWC is present.
  logic [riscv_pkg::PtePpnBits+11:0] f_old_pa;
  logic [riscv_pkg::PtePpnBits-1:0] f_old_pointer;
  logic f_saved, f_used, f_invalidated, f_changed, f_late;
  wire f_root_reply = i_line_resp_valid && f_outstanding && !discard_q && !i_discard &&
      f_read_addr == f_watch_line && f_ref_level_q == 2 && f_valid_pointer(f_ref_pte);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_saved <= 0;
      f_used <= 0;
      f_invalidated <= 0;
      f_changed <= 0;
      f_late <= 0;
    end else begin
      if (f_root_reply) begin
        f_old_pa <= f_ref_pa;
        f_old_pointer <= f_ref_pte[53:10];
        f_saved <= 1;
        f_used <= PWC_ROOT_ENTRIES == 0;
        f_invalidated <= 0;
      end
      if (f_saved && state_q == PTW_PWC && !i_discard && !discard_q &&
          !pwc_l1_hit && pwc_root_hit && f_req_vpn[26:18] == f_old_pa[11:3] &&
          f_context_root_q == f_old_pa[riscv_pkg::PtePpnBits+11:12] &&
          riscv_pkg::PtePpnBits'(pwc_root_ppn) == f_old_pointer)
        f_used <= 1;
      if (i_discard) begin
        f_invalidated <= f_used;
        f_saved <= 0;
        f_used <= 0;
      end
      if (i_discard || (i_req_valid && o_req_ready)) f_changed <= 0;
      else if (f_root_reply && f_invalidated && f_ref_pa == f_old_pa &&
               f_ref_pte[53:10] != f_old_pointer)
        f_changed <= 1;
      c_epoch_fresh_walk :
      cover (f_changed && o_resp_valid && o_resp.fault_kind == riscv_pkg::DFAULT_NONE);

      // An old response drains silently even if the watched bytes have
      // changed. The next request may select another root.
      if (i_req_valid && o_req_ready) f_late <= 0;
      if (i_line_resp_valid && f_outstanding && discard_q && !i_discard &&
          f_read_addr == f_watch_line && f_read_image != f_watch_data)
        f_late <= 1;
      c_epoch_late_root :
      cover (f_late && i_req_valid && o_req_ready && i_root_ppn != f_context_root_q);
    end
  end
`endif

  // Every valid entry read from the watched line holds that line's pointer;
  // no two valid entries of an array share a tag.
  logic f_pwc_memory_ok, f_pwc_unique;
  always_comb begin
    logic [63:0] p;
    f_pwc_memory_ok = 1'b1;
    f_pwc_unique = 1'b1;
    for (int e = 0; e < PwcL1N; e++) begin
      p = f_watched_pte(f_l1_src[e]);
      if ((PWC_L1_ENTRIES != 0) && pwc_l1_valid_q[e] &&
          (f_l1_src[e][riscv_pkg::PhysAddrBits-1:LineAddrLow] ==
           f_watch_line[riscv_pkg::PhysAddrBits-1:LineAddrLow]) &&
          !(f_valid_pointer(
              p
          ) && (p[53:10] == 44'(pwc_l1_ppn_q[e]))))
        f_pwc_memory_ok = 1'b0;
      for (int o = 0; o < PwcL1N; o++) begin
        if ((o > e) && pwc_l1_valid_q[e] && pwc_l1_valid_q[o] &&
            (pwc_l1_tag_q[e] == pwc_l1_tag_q[o]))
          f_pwc_unique = 1'b0;
      end
    end
    for (int e = 0; e < PwcRootN; e++) begin
      p = f_watched_pte(f_root_src[e]);
      if ((PWC_ROOT_ENTRIES != 0) && pwc_root_valid_q[e] &&
          (f_root_src[e][riscv_pkg::PhysAddrBits-1:LineAddrLow] ==
           f_watch_line[riscv_pkg::PhysAddrBits-1:LineAddrLow]) &&
          !(f_valid_pointer(
              p
          ) && (p[53:10] == 44'(pwc_root_ppn_q[e]))))
        f_pwc_memory_ok = 1'b0;
      for (int o = 0; o < PwcRootN; o++) begin
        if ((o > e) && pwc_root_valid_q[e] && pwc_root_valid_q[o] &&
            (pwc_root_tag_q[e] == pwc_root_tag_q[o]))
          f_pwc_unique = 1'b0;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      if ($past(i_discard) && !$past(i_rst)) begin
        p_pwc_discard_clears : assert (!(|pwc_l1_valid_q) && !(|pwc_root_valid_q));
      end
      if (pwc_fill_l1 || pwc_fill_root) begin
        p_pwc_fill_after_discard : assert (!f_discard_since_accept);
        p_pwc_fill_valid_pointer :
        assert (f_pte_seen && !f_g_reserved && !f_g_invalid && !f_g_leaf &&
                (f_level == level_q + 2'd1) && (f_level != 2'd0) && (f_pte[53:10] == ptr_ppn_q));
      end
      p_pwc_matches_memory : assert (f_pwc_memory_ok);
      p_pwc_unique : assert (f_pwc_unique);
      if (!$past(i_rst) && ($past(state_q) == PTW_PWC) && (state_q == PTW_ISSUE)) begin
        if ($past(pwc_l1_hit)) begin
          p_pwc_l1_hit_start :
          assert (level_q == 2'd0 && ptr_ppn_q == riscv_pkg::PtePpnBits'($past(pwc_l1_ppn)));
        end else if ($past(pwc_root_hit)) begin
          p_pwc_root_hit_start :
          assert (level_q == 2'd1 && ptr_ppn_q == riscv_pkg::PtePpnBits'($past(pwc_root_ppn)));
        end else begin
          p_pwc_miss_start : assert (level_q == 2'd2);
        end
      end
      c_pwc_l1_hit : cover ((state_q == PTW_PWC) && pwc_l1_hit && !i_discard);
      c_pwc_root_hit : cover ((state_q == PTW_PWC) && !pwc_l1_hit && pwc_root_hit && !i_discard);
      c_pwc_hit_leaf :
      cover (o_resp_valid && (o_resp.fault_kind == riscv_pkg::DFAULT_NONE) &&
             (o_resp.level == 2'd0) && (f_level == 2'd0) && !f_discard_since_accept &&
             (|pwc_l1_valid_q));
    end
  end
`endif
`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  // Discard cannot withdraw a registered read accepted on this edge.
  cover_discard_on_read_accept :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      i_discard && o_line_req_valid && i_line_req_ready);
  // A response on the discard edge must drain without installing a leaf.
  cover_discard_on_read_response :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      i_discard && (state_q == PTW_WAIT) && i_line_resp_valid);
  // A valid parent PTE can lead to a bus error at an interior table.
  cover_interior_pte_read_error :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      ENABLE_RESPONSE_ERRORS && (state_q == PTW_WAIT) && (level_q != 2) &&
      i_line_resp_valid && i_line_resp_error && !discard_q && !i_discard);
`endif
`endif
`ifdef COH_MAINT_OWNED
  // The maintenance composition supplies a fixed root and valid leaf images.
  // Its tasks prove these context facts; standalone walker tasks omit them.
  logic f_maint_error = 0;
  assign o_maint_state = state_q;
  assign o_maint_vpn = vpn_q;
  assign o_maint_error = f_maint_error;
  assign o_maint_poison = discard_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_maint_error <= 0;
    else begin
      if (i_req_valid && o_req_ready) f_maint_error <= 0;
      if (i_line_resp_valid) f_maint_error <= i_line_resp_error;
      p_maint_ptw_state : assert (state_q <= PTW_RESP);
      if (state_q == PTW_ISSUE)
        p_maint_ptw_issue_valid : assert (line_req_valid_q == (ptr_addr_ok_q && !discard_q));
      if (line_req_valid_q) p_maint_ptw_valid_issue : assert (state_q == PTW_ISSUE);
      if (state_q != PTW_IDLE)
        p_maint_ptw_root :
        assert (level_q == 2 && ptr_ppn_q == i_root_ppn && ptr_addr_ok_q && vpn_q[26:18] == 0);
      if (state_q == PTW_DECODE)
        p_maint_ptw_pte : assert ((pte_q & 64'hfffffffffffffcdf) == 64'h200000cf);
      if (state_q == PTW_RESP) begin
        p_maint_ptw_vpn : assert (resp_q.vpn == vpn_q);
        p_maint_ptw_fault :
        assert (resp_q.fault_kind == (f_maint_error ?
            riscv_pkg::DFAULT_ACCESS : riscv_pkg::DFAULT_NONE));
      end
    end
  end
`endif
endmodule : ptw
