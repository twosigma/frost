/*
 *    Copyright (c) 2026 John Goodacre.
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
 * l2tlb: second-level translation cache between the L1 TLBs and the walker.
 *
 * It sits on the walker's request path and speaks the walker's protocol: the
 * request handshake, a one-cycle response pulse with the requested VPN echoed,
 * and a discard input. A request looks up a 4-way, 512-set array (2,048
 * entries, 8 MiB of 4 KiB pages) held in block RAM. A hit answers two cycles
 * after the request fires with the stored {PBMT, PPN, RWXUD, G}, while the
 * request port is already ready for the next lookup; a miss goes to the
 * walker, and the clean 4 KiB translation it returns is stored on its way back.
 * While idle with no real request, an optional speculative pre-read
 * (i_spec_valid, i_spec_vpn) reads the target set one cycle ahead so a matching
 * request on the next cycle resolves immediately (one-cycle hit response, or
 * same-cycle walker launch on miss). Both arrays keep the leaf's Svpbmt field
 * beside its permissions, and the PPN the walker returned (the uncached
 * alias's for NC or IO over DDR), so a hit answers exactly the walk it stored.
 *
 * Superpage leaves (2 MiB and 1 GiB) go to a separate fully associative side
 * array of SP_ENTRIES entries. Its tags, ASIDs, global bits, levels and valid
 * bits are flops, compared level-masked in the same cycle as the block RAM
 * ways; its PPNs and permissions sit in distributed RAM, read in that same
 * compare cycle at the matching index, so a superpage hit also answers two
 * cycles after the request fires. A fill takes the first free
 * entry, else a round-robin victim, captured when the miss starts. When an
 * entry of each array matches (the mapping changed without SFENCE.VMA), the
 * side array answers.
 *
 * RVY. Both arrays also keep the leaf's capability field (PTE bits 58:55)
 * beside its permissions and answer a hit with it on o_resp_rvy; a walker
 * response passes through with the walker's own o_resp_rvy. A response the
 * walker marks leaf_a0 is a fault and is never stored. Without RVY no entry is
 * wider and o_resp_rvy is zero.
 *
 * Faulting and discarded walks are never stored, and neither array holds
 * negative entries, so a PTE that changes from invalid to valid is seen by the
 * next walk without SFENCE.VMA (Svvptc).
 *
 * Entries carry the ASID they were filled under and the leaf's global bit
 * (the walker ORs the bit over the levels it descended). A lookup matches an
 * entry of its own ASID or a global entry of any ASID, as in the L1 TLBs. The
 * stored permissions are the PTE's own bits; SUM, MXR and the privilege level
 * are applied by the requesting MMU on every use, so changing them needs no
 * flush here.
 *
 * Flushes arrive as riscv_pkg::tlb_flush_t (see its comment for the forms).
 * Flush-all clears every valid bit in one cycle. A page flush, with or without
 * an ASID, reads the page's set and clears the matching ways. An ASID flush
 * without a page scans the sets, two cycles for the first and one for each
 * next, and clears ways of that ASID that are not global. The side array applies the same
 * filter to every entry in the flush's first cycle; a page flush removes a
 * superpage entry whose 2 MiB or 1 GiB region holds the page. While a flush runs the array accepts
 * no request, so no stale entry can answer. A flush that arrives during
 * another flush becomes a flush-all. A flush or discard aborts a lookup in
 * flight; the requester's own invalidate already drops that response.
 *
 * SETS and WAYS must be powers of two, each at least 2: the set index and tag
 * are fixed bit fields of the VPN, and the way replacement pointer wraps by
 * overflow. SP_ENTRIES may be any count of at least 2. cpu_ooo leaves the
 * module out when L2TLB_SETS is 0.
 */
module l2tlb #(
    parameter int unsigned SETS = 512,
    parameter int unsigned WAYS = 4,
    // Superpage side array entries (fully associative, at least 2).
    parameter int unsigned SP_ENTRIES = 32,
    localparam int unsigned SetBits = $clog2(SETS),
    localparam int unsigned WayBits = $clog2(WAYS),
    localparam int unsigned VpnBits = riscv_pkg::Sv39VpnBits,
    localparam int unsigned TagBits = VpnBits - SetBits,
    localparam int unsigned AsidW = riscv_pkg::AsidBits,
    localparam int unsigned PpnBits = riscv_pkg::PtePpnBits,
    // Per-entry attributes: PBMT (2), R W X U D; with RVY the capability field
    // (4) above them
    localparam int unsigned RvyBits = riscv_pkg::RVY ? riscv_pkg::PteRvyBits : 0,
    localparam int unsigned PermBits = 7 + RvyBits,
    // g, ASID, VPN tag, PPN, PBMT, R W X U D
    localparam int unsigned EntryBits = 1 + AsidW + TagBits + PpnBits + PermBits,
    localparam int unsigned SpIdxBits = $clog2(SP_ENTRIES),
    localparam int unsigned FieldBits = riscv_pkg::Sv39VpnFieldBits,
    // Superpage tag: VPN[2] and VPN[1]; a 1 GiB entry compares VPN[2] only.
    localparam int unsigned SpTagBits = 2 * FieldBits,
    // Side array payload in distributed RAM: 1 GiB flag, PPN, PBMT, R W X U D
    localparam int unsigned SpDataBits = 1 + PpnBits + PermBits
) (
    input logic i_clk,
    input logic i_rst,

    // The ASID that lookups and fills use (satp.ASID), and the flush command.
    input logic [AsidW-1:0] i_asid,
    input riscv_pkg::tlb_flush_t i_flush,
    // The translation changed (SFENCE.VMA, satp, MPRV): drop any lookup.
    input logic i_discard,

    // Requester side: the walker's protocol.
    input  logic                               i_req_valid,
    output logic                               o_req_ready,
    input  logic                 [VpnBits-1:0] i_req_vpn,
    // Speculative pre-read while idle: read the block RAM set one cycle ahead
    // so a matching request on the next cycle resolves immediately. Asserted
    // only while i_req_valid is low.
    input  logic                               i_spec_valid = 1'b0,
    input  logic                 [VpnBits-1:0] i_spec_vpn = '0,
    output logic                               o_resp_valid,
    output riscv_pkg::ptw_resp_t               o_resp,
    // RVY: the capability field and A=0 mark that belong to o_resp.
    output riscv_pkg::ptw_rvy_t                o_resp_rvy,

    // Walker side.
    output logic                               o_ptw_req_valid,
    input  logic                               i_ptw_req_ready,
    output logic                 [VpnBits-1:0] o_ptw_req_vpn,
    input  logic                               i_ptw_resp_valid,
    input  riscv_pkg::ptw_resp_t               i_ptw_resp,
    input  riscv_pkg::ptw_rvy_t                i_ptw_resp_rvy = '0
);

  typedef enum logic [2:0] {
    S_IDLE,
    S_CMP,    // the set was read at the request; compare the four ways and side array
    S_FWD,    // ask the walker
    S_WAIT,   // the walker is working; its response fills the array
    S_FL_RD,  // flush: first set read
    S_FL_CMP  // flush: compare, clear, and read the next set
  } state_e;

  (* fsm_encoding = "one_hot" *) state_e state_q;

  initial begin
    if (SETS < 2 || (SETS & (SETS - 1)) != 0) $fatal(1, "l2tlb: SETS must be a power of two >= 2");
    if (WAYS < 2 || (WAYS & (WAYS - 1)) != 0) $fatal(1, "l2tlb: WAYS must be a power of two >= 2");
    if (SP_ENTRIES < 2) $fatal(1, "l2tlb: SP_ENTRIES must be at least 2");
  end

  logic [VpnBits-1:0] vpn_q;
  logic [AsidW-1:0] asid_q;
  logic [SetBits-1:0] set_q;
  // Previous idle cycle pre-read the set for (vpn_q, asid_q) into rd_q.
  logic spec_valid_q;
  logic spec_hit_req;

  // Valid bits live in flops so a flush-all is one cycle and the fill can look
  // for a free way; the entries themselves are in block RAM.
  logic [WAYS-1:0][SETS-1:0] valid_q;
  logic [EntryBits-1:0] rd_q[WAYS];
  logic [SetBits-1:0] rd_addr;
  logic [EntryBits-1:0] fill_entry;
  logic fill_en;
  logic [WayBits-1:0] victim, victim_q;

  // ---------------------------------------------------------------------------
  // Entry packing
  // ---------------------------------------------------------------------------
  // The stored attributes of a leaf: PBMT and R W X U D in the low seven
  // bits, and with RVY its capability field above them: the fields as a list
  // for a concatenation. A macro chosen by
  // the preprocessor, so that the build without RVY is unchanged.
`ifdef FROST_RVY
  `define L2TLB_PERM(r, rvy) rvy, r.pbmt, r.perm_r, r.perm_w, r.perm_x, r.perm_u, r.perm_d
`else
  `define L2TLB_PERM(r, rvy) r.pbmt, r.perm_r, r.perm_w, r.perm_x, r.perm_u, r.perm_d
`endif

  function automatic logic [EntryBits-1:0] pack_entry(input riscv_pkg::ptw_resp_t r,
                                                      `ifdef FROST_RVY
                                                      input logic [riscv_pkg::PteRvyBits-1:0] rvy,
                                                      `endif
                                                      input logic [AsidW-1:0] asid);
    pack_entry = {r.perm_g, asid, r.vpn[VpnBits-1:SetBits], r.ppn, `L2TLB_PERM(r, rvy)};
  endfunction

  function automatic logic ent_g(input logic [EntryBits-1:0] e);
    ent_g = e[EntryBits-1];
  endfunction
  function automatic logic [AsidW-1:0] ent_asid(input logic [EntryBits-1:0] e);
    ent_asid = e[EntryBits-2-:AsidW];
  endfunction
  function automatic logic [TagBits-1:0] ent_tag(input logic [EntryBits-1:0] e);
    ent_tag = e[EntryBits-2-AsidW-:TagBits];
  endfunction

  // ---------------------------------------------------------------------------
  // Flush command capture
  // ---------------------------------------------------------------------------
  logic flush_en_q;
  logic flush_start;
  always_ff @(posedge i_clk) begin
    if (i_rst) flush_en_q <= 1'b0;
    else flush_en_q <= i_flush.en;
  end
  assign flush_start = i_flush.en && !flush_en_q;

  riscv_pkg::tlb_flush_t fl_q;  // the flush operation being run
  logic fl_scan_q;  // the operation visits every set
  logic flush_busy;
  assign flush_busy = (state_q == S_FL_RD) || (state_q == S_FL_CMP);
  logic flush_all_now;  // clear everything: no filter, or a flush that overlaps another
  assign flush_all_now = flush_start && (!(i_flush.use_va || i_flush.use_asid) || flush_busy);

  // ---------------------------------------------------------------------------
  // Array read: while idle, either a speculative pre-read or the offered
  // request's set index feeds the block RAMs, so the set is read in that cycle
  // and answers in the next. A flush scan reads the following set while
  // comparing this one.
  // ---------------------------------------------------------------------------
  assign rd_addr = (state_q == S_IDLE) ?
      (i_spec_valid ? i_spec_vpn[SetBits-1:0] : i_req_vpn[SetBits-1:0]) :
      (state_q == S_FL_CMP && fl_scan_q) ? set_q + 1'b1 : set_q;
  for (genvar w = 0; w < WAYS; w++) begin : g_way
    (* ram_style = "block" *) logic [EntryBits-1:0] mem[SETS];
    always_ff @(posedge i_clk) begin
      if (fill_en && victim_q == WayBits'(w)) mem[set_q] <= fill_entry;
      rd_q[w] <= mem[rd_addr];
    end
  end

  // ---------------------------------------------------------------------------
  // Lookup compare (state S_CMP)
  // ---------------------------------------------------------------------------
  // Keep the per-set valid mux separate from the BRAM tag/ASID compare so both
  // run in parallel and combine in one final gate.
  (* keep = "true" *)logic [WAYS-1:0] way_valid;
  (* keep = "true" *)logic [WAYS-1:0] way_tag_asid_ok;
  (* keep = "true" *)logic [WAYS-1:0] way_hit;
  always_comb begin
    for (int w = 0; w < WAYS; w++) begin
      way_valid[w] = valid_q[w][set_q];
      way_tag_asid_ok[w] = (ent_tag(rd_q[w]) == vpn_q[VpnBits-1:SetBits]) &&
          (ent_g(rd_q[w]) || (ent_asid(rd_q[w]) == asid_q));
      way_hit[w] = way_valid[w] && way_tag_asid_ok[w];
    end
  end
  logic any_hit;
  assign any_hit = |way_hit;

  // Two entries can match one lookup only when a page's global bit changed
  // between fills; the lowest way answers.
  logic [EntryBits-1:0] hit_entry;
  always_comb begin
    hit_entry = '0;
    for (int w = WAYS - 1; w >= 0; w--) if (way_hit[w]) hit_entry = rd_q[w];
  end

  riscv_pkg::ptw_resp_t hit_resp_q;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *)
`endif
  logic hit_resp_valid_q;
  // Keep the response pulse near its consumers. Separate copies select
  // the page numbers and attributes, including the capability field.
  // Every assignment updates all copies on the same edge.
  typedef struct packed {
    logic vpn;
    logic ppn;
    logic attrs;
  } hit_select_t;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *)
`endif
  hit_select_t hit_select_q;

  // ---------------------------------------------------------------------------
  // Superpage side array
  // ---------------------------------------------------------------------------
  logic [SP_ENTRIES-1:0] sp_valid_q;
  logic [SP_ENTRIES-1:0] sp_g_q;
  logic [SP_ENTRIES-1:0] sp_giga_q;  // 1 GiB (level 2); else 2 MiB (level 1)
  logic [AsidW-1:0] sp_asid_q[SP_ENTRIES];
  logic [SpTagBits-1:0] sp_tag_q[SP_ENTRIES];
  (* ram_style = "distributed" *) logic [SpDataBits-1:0] sp_data[SP_ENTRIES];
  logic [SpIdxBits-1:0] sp_rr_q;
  logic [SpIdxBits-1:0] sp_victim, sp_victim_q;
  logic sp_fill_en, sp_fill_candidate;
  // A flush prevents an install throughout its window, including its
  // first cycle. Treat a discard or flush as a final veto on both a new
  // lookup and the walker's returning entry.
  wire allow_lookup = !i_discard && !i_flush.en;

  // Level-masked region compare of VPN[2:1]: VPN[2] always, VPN[1] for a
  // 2 MiB entry.
  function automatic logic sp_covers(input logic [SpTagBits-1:0] tag, input logic giga,
                                     input logic [SpTagBits-1:0] vpn_hi);
    sp_covers = (tag[SpTagBits-1:FieldBits] == vpn_hi[SpTagBits-1:FieldBits]) &&
        (giga || (tag[FieldBits-1:0] == vpn_hi[FieldBits-1:0]));
  endfunction

  logic [SP_ENTRIES-1:0] sp_hit;
  always_comb begin
    for (int e = 0; e < SP_ENTRIES; e++) begin
      sp_hit[e] = sp_valid_q[e] && sp_covers(sp_tag_q[e], sp_giga_q[e], vpn_q[VpnBits-1:FieldBits])
          && (sp_g_q[e] || (sp_asid_q[e] == asid_q));
    end
  end
  logic sp_any_hit;
  assign sp_any_hit = |sp_hit;
  // Two entries match only when a mapping changed without SFENCE.VMA; the
  // lowest index answers.
  logic [SpIdxBits-1:0] sp_hit_idx;
  always_comb begin
    sp_hit_idx = '0;
    for (int e = SP_ENTRIES - 1; e >= 0; e--) if (sp_hit[e]) sp_hit_idx = SpIdxBits'(e);
  end

  always_comb begin
    sp_victim = sp_rr_q;
    for (int e = SP_ENTRIES - 1; e >= 0; e--) if (!sp_valid_q[e]) sp_victim = SpIdxBits'(e);
  end

  always_ff @(posedge i_clk) begin
    if (sp_fill_en) begin
      sp_data[sp_victim_q] <= {
        i_ptw_resp.level == 2'd2, i_ptw_resp.ppn, `L2TLB_PERM(i_ptw_resp, i_ptw_resp_rvy.rvy)
      };
    end
  end
  // Decode the destination alongside the veto. The tag and ASID have
  // one write enable per superpage entry. The data RAM keeps a single
  // indexed write port.
  for (genvar e = 0; e < SP_ENTRIES; e++) begin : gen_sp_tag_write
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    logic select_entry;
    assign select_entry = sp_fill_candidate && (sp_victim_q == SpIdxBits'(e));
    always_ff @(posedge i_clk) begin
      if (select_entry && allow_lookup) begin
        sp_tag_q[e] <= i_ptw_resp.vpn[VpnBits-1:FieldBits];
        sp_asid_q[e] <= asid_q;
        sp_g_q[e] <= i_ptw_resp.perm_g;
        sp_giga_q[e] <= (i_ptw_resp.level == 2'd2);
      end
    end
  end
  logic [SpDataBits-1:0] sp_rd;
  assign sp_rd = sp_data[sp_hit_idx];

  // ---------------------------------------------------------------------------
  // Flush compare (state S_FL_CMP)
  // ---------------------------------------------------------------------------
  // Clearing an already-invalid bit is a no-op, so fl_kill does not read
  // valid_q back through the set mux.
  logic [WAYS-1:0] fl_kill;
  always_comb begin
    for (int w = 0; w < WAYS; w++) begin
      fl_kill[w] = (!fl_q.use_va || ent_tag(rd_q[w]) == fl_q.vpn[VpnBits-1:SetBits]) &&
          (!fl_q.use_asid || (ent_asid(rd_q[w]) == fl_q.asid && !ent_g(rd_q[w])));
    end
  end

  // The side array applies the filter to every entry in state S_FL_RD.
  logic [SP_ENTRIES-1:0] sp_kill;
  always_comb begin
    for (int e = 0; e < SP_ENTRIES; e++) begin
      sp_kill[e] = sp_valid_q[e] &&
          (!fl_q.use_va || sp_covers(sp_tag_q[e], sp_giga_q[e], fl_q.vpn[VpnBits-1:FieldBits])) &&
          (!fl_q.use_asid || (sp_asid_q[e] == fl_q.asid && !sp_g_q[e]));
    end
  end

  // ---------------------------------------------------------------------------
  // Fill (state S_WAIT, clean response, no discard or flush this cycle): a
  // 4 KiB leaf to the set-associative array, a superpage to the side array.
  // ---------------------------------------------------------------------------
  logic clean_reply;
  assign clean_reply = (state_q == S_WAIT) && i_ptw_resp_valid &&
      (i_ptw_resp.fault_kind == riscv_pkg::DFAULT_NONE);
  assign sp_fill_candidate = clean_reply && (i_ptw_resp.level == 2'd1 || i_ptw_resp.level == 2'd2);
  assign fill_en = clean_reply && (i_ptw_resp.level == 2'd0) && allow_lookup;
  assign sp_fill_en = sp_fill_candidate && allow_lookup;
  // The entry takes the ASID the walk was requested under.
`ifdef FROST_RVY
  assign fill_entry = pack_entry(i_ptw_resp, i_ptw_resp_rvy.rvy, asid_q);
`else
  assign fill_entry = pack_entry(i_ptw_resp, asid_q);
`endif

  logic [WayBits-1:0] rr_q;
  always_comb begin
    victim = rr_q;
    for (int w = WAYS - 1; w >= 0; w--) if (!way_valid[w]) victim = WayBits'(w);
  end

  // ---------------------------------------------------------------------------
  // Response register: it loads on every edge from the matching side-array
  // entry when one hits, else from the lowest hitting 4 KiB way. The
  // response pulse and its copies select the result. The compare
  // does not reach the data registers' enable.
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    hit_resp_q.fault_kind <= riscv_pkg::DFAULT_NONE;
    hit_resp_q.vpn <= vpn_q;
    if (sp_any_hit) begin
      hit_resp_q.ppn <= sp_rd[PpnBits+PermBits-1:PermBits];
      hit_resp_q.pbmt <= sp_rd[6:5];
      hit_resp_q.level <= sp_rd[SpDataBits-1] ? 2'd2 : 2'd1;
      hit_resp_q.perm_r <= sp_rd[4];
      hit_resp_q.perm_w <= sp_rd[3];
      hit_resp_q.perm_x <= sp_rd[2];
      hit_resp_q.perm_u <= sp_rd[1];
      hit_resp_q.perm_d <= sp_rd[0];
      hit_resp_q.perm_g <= sp_g_q[sp_hit_idx];
    end else begin
      hit_resp_q.ppn <= hit_entry[PpnBits+PermBits-1:PermBits];
      hit_resp_q.pbmt <= hit_entry[6:5];
      hit_resp_q.level <= 2'd0;
      hit_resp_q.perm_r <= hit_entry[4];
      hit_resp_q.perm_w <= hit_entry[3];
      hit_resp_q.perm_x <= hit_entry[2];
      hit_resp_q.perm_u <= hit_entry[1];
      hit_resp_q.perm_d <= hit_entry[0];
      hit_resp_q.perm_g <= ent_g(hit_entry);
    end
  end

  // ---------------------------------------------------------------------------
  // Control
  // ---------------------------------------------------------------------------
  (* keep = "true" *) logic spec_match;
  assign spec_match = spec_valid_q && (i_req_vpn == vpn_q) && (i_asid == asid_q);
  (* keep = "true" *) logic any_hit_all;
  assign any_hit_all  = sp_any_hit || any_hit;
  assign spec_hit_req = (state_q == S_IDLE) && i_req_valid && o_req_ready && spec_match;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state_q <= S_IDLE;
      valid_q <= '0;
      rr_q <= '0;
      victim_q <= '0;
      sp_valid_q <= '0;
      sp_rr_q <= '0;
      sp_victim_q <= '0;
      {hit_select_q, hit_resp_valid_q} <= '0;
      spec_valid_q <= 1'b0;
      fl_scan_q <= 1'b0;
    end else begin
      {hit_select_q, hit_resp_valid_q} <= '0;
      spec_valid_q <= 1'b0;

      if (fill_en) begin
        valid_q[victim_q][set_q] <= 1'b1;
        rr_q <= rr_q + 1'b1;
      end
      if (sp_fill_en) begin
        sp_valid_q[sp_victim_q] <= 1'b1;
        sp_rr_q <= (sp_rr_q == SpIdxBits'(SP_ENTRIES - 1)) ? '0 : sp_rr_q + 1'b1;
      end

      case (state_q)
        S_IDLE: begin
          // Capture the idle lookup metadata unconditionally so the request
          // valid path does not gate these registers' clock enables. On a
          // matching speculative request i_spec_valid is clear and i_req_vpn
          // and i_asid already match vpn_q, set_q, and asid_q.
          vpn_q <= i_spec_valid ? i_spec_vpn : i_req_vpn;
          asid_q <= i_asid;
          set_q <= i_spec_valid ? i_spec_vpn[SetBits-1:0] : i_req_vpn[SetBits-1:0];
          victim_q <= victim;
          sp_victim_q <= sp_victim;
          if (i_req_valid && o_req_ready) begin
            if (spec_match) begin
              if (any_hit_all) begin
                {hit_select_q, hit_resp_valid_q} <= '1;
                state_q <= S_IDLE;
              end else begin
                state_q <= i_ptw_req_ready ? S_WAIT : S_FWD;
              end
            end else begin
              state_q <= S_CMP;
            end
          end else if (i_spec_valid && o_req_ready) begin
            spec_valid_q <= 1'b1;
          end
        end
        S_CMP: begin
          // Latch replacement slots unconditionally in S_CMP; they are
          // consumed only when a miss enters S_WAIT.
          victim_q <= victim;
          sp_victim_q <= sp_victim;
          if (any_hit_all) begin
            {hit_select_q, hit_resp_valid_q} <= '1;
            state_q <= S_IDLE;
          end else begin
            state_q <= i_ptw_req_ready ? S_WAIT : S_FWD;
          end
        end
        S_FWD:   if (i_ptw_req_ready) state_q <= S_WAIT;
        S_WAIT:  if (i_ptw_resp_valid) state_q <= S_IDLE;
        S_FL_RD: begin
          for (int e = 0; e < SP_ENTRIES; e++) if (sp_kill[e]) sp_valid_q[e] <= 1'b0;
          state_q <= S_FL_CMP;
        end
        S_FL_CMP: begin
          for (int w = 0; w < WAYS; w++) if (fl_kill[w]) valid_q[w][set_q] <= 1'b0;
          if (fl_scan_q && set_q != SetBits'(SETS - 1)) begin
            set_q   <= set_q + 1'b1;
            state_q <= S_FL_CMP;
          end else begin
            state_q <= S_IDLE;
          end
        end
        default: state_q <= S_IDLE;
      endcase

      // A discard drops the lookup. The walker is discarded alongside, so a
      // walk already running ends silently.
      if (i_discard && !flush_busy) begin
        state_q <= S_IDLE;
        {hit_select_q, hit_resp_valid_q} <= '0;
        spec_valid_q <= 1'b0;
      end

      // Flushes win over everything above.
      if (flush_all_now) begin
        valid_q <= '0;
        sp_valid_q <= '0;
        state_q <= S_IDLE;
        {hit_select_q, hit_resp_valid_q} <= '0;
        spec_valid_q <= 1'b0;
      end else if (flush_start) begin
        fl_q <= i_flush;
        fl_scan_q <= !i_flush.use_va;
        set_q <= i_flush.use_va ? i_flush.vpn[SetBits-1:0] : '0;
        state_q <= S_FL_RD;
        {hit_select_q, hit_resp_valid_q} <= '0;
        spec_valid_q <= 1'b0;
      end
    end
  end

  assign o_req_ready = (state_q == S_IDLE) && allow_lookup;

  // The MMU's request and the VPN match settle last. Resolve the state and
  // the arrays first, so both enter the walker's request in its last gate.
  (* keep = "true" *) logic walk_req_settled, walk_spec_miss;
  assign walk_req_settled = (state_q == S_FWD) || ((state_q == S_CMP) && !any_hit_all);
  assign walk_spec_miss = o_req_ready && !any_hit_all;
  assign o_ptw_req_valid = walk_req_settled || (walk_spec_miss && i_req_valid && spec_match);
  assign o_ptw_req_vpn = vpn_q;

  // The walker's response passes straight through; a hit answers from its register.
  // A discard in the response's own cycle suppresses it, as at the walker.
  assign o_resp_valid = (hit_resp_valid_q || ((state_q == S_WAIT) && i_ptw_resp_valid)) &&
                        !i_discard;
  always_comb begin
    o_resp = hit_select_q.attrs ? hit_resp_q : i_ptw_resp;
    o_resp.vpn = hit_select_q.vpn ? hit_resp_q.vpn : i_ptw_resp.vpn;
    o_resp.ppn = hit_select_q.ppn ? hit_resp_q.ppn : i_ptw_resp.ppn;
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst) begin
      p_hit_select_copies : assert (hit_select_q == {3{hit_resp_valid_q}});
      p_spec_req_disjoint : assert (!(i_req_valid && i_spec_valid));
    end
  end
`endif
`endif

  // RVY: the hit entry's capability field, loaded with hit_resp_q from the
  // same entry. A hit is a stored clean leaf, so it never carries the A=0 mark.
  logic [riscv_pkg::PteRvyBits-1:0] hit_rvy_q;
  if (riscv_pkg::RVY) begin : gen_rvy_resp
    always_ff @(posedge i_clk) begin
      hit_rvy_q <= sp_any_hit ? sp_rd[7+:riscv_pkg::PteRvyBits] :
          hit_entry[7+:riscv_pkg::PteRvyBits];
    end
    assign o_resp_rvy = hit_select_q.attrs ? {1'b0, hit_rvy_q} : i_ptw_resp_rvy;
  end else begin : gen_no_rvy_resp
    assign hit_rvy_q  = '0;
    assign o_resp_rvy = '0;
  end

`ifdef FORMAL
  // Reference: for one watched page and lookup ASID, shadow the entries the
  // arrays may legitimately contain (one non-global entry filled under the lookup
  // ASID and one global entry for the 4 KiB page, and the same pair for each
  // superpage level whose region holds the page), kill them with the same
  // rules the privileged spec gives each flush form, and check every hit
  // against them. The array's
  // multi-cycle flush engine must finish before the next lookup, so a shadow
  // that dies at the flush's first cycle bounds every later hit.
  logic f_past_valid;
  initial f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;

  initial assume (i_rst);

  (* anyconst *)logic [VpnBits-1:0] f_vpn;
  (* anyconst *)logic [  AsidW-1:0] f_la;

  // The translation-changed discard accompanies every flush, the command holds
  // steady while it is raised, and a walker response echoes the request.
  always_comb begin
    if (i_flush.en) assume (i_discard);
    if ((state_q == S_WAIT) && i_ptw_resp_valid) assume (i_ptw_resp.vpn == vpn_q);
    assume (!(i_req_valid && i_spec_valid));
  end
  always_ff @(posedge i_clk) begin
    if (f_past_valid && $past(i_flush.en) && i_flush.en) assume ($stable(i_flush));
  end

  logic f_live_ng, f_live_g;
  logic [PpnBits-1:0] f_ng_ppn, f_g_ppn;
  logic [PermBits-1:0] f_ng_perm, f_g_perm;

  logic f_kills_ng, f_kills_g;
  assign f_kills_ng = i_flush.en && (!i_flush.use_va || i_flush.vpn == f_vpn) &&
                      (!i_flush.use_asid || i_flush.asid == f_la);
  // An ASID filter, with or without a page, never removes a global entry.
  assign f_kills_g = i_flush.en && !i_flush.use_asid && (!i_flush.use_va || i_flush.vpn == f_vpn);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_live_ng <= 1'b0;
      f_live_g  <= 1'b0;
    end else begin
      if (f_kills_ng) f_live_ng <= 1'b0;
      if (f_kills_g) f_live_g <= 1'b0;
      if (fill_en && i_ptw_resp.vpn == f_vpn) begin
        if (i_ptw_resp.perm_g) begin
          f_live_g <= 1'b1;
          f_g_ppn  <= i_ptw_resp.ppn;
          f_g_perm <= {`L2TLB_PERM(i_ptw_resp, i_ptw_resp_rvy.rvy)};
        end else if (asid_q == f_la) begin
          f_live_ng <= 1'b1;
          f_ng_ppn  <= i_ptw_resp.ppn;
          f_ng_perm <= {`L2TLB_PERM(i_ptw_resp, i_ptw_resp_rvy.rvy)};
        end
      end
    end
  end

  // Superpage shadows, one per level (1 = 2 MiB, 2 = 1 GiB) and class: the
  // latest non-global fill under the lookup ASID, and the latest global fill,
  // whose region holds the watched page. Two live entries of one level and
  // class cannot both cover the page: the lookup that led to the second fill
  // lay in the same region and would have hit the first.
  function automatic logic f_in_region(input logic giga, input logic [VpnBits-1:0] v);
    f_in_region = (v[VpnBits-1:2*FieldBits] == f_vpn[VpnBits-1:2*FieldBits]) &&
        (giga || (v[2*FieldBits-1:FieldBits] == f_vpn[2*FieldBits-1:FieldBits]));
  endfunction

  logic [1:0] f_sp_live_ng, f_sp_live_g;  // index 0: 2 MiB, 1: 1 GiB
  logic [PpnBits-1:0] f_sp_ng_ppn[2], f_sp_g_ppn[2];
  logic [PermBits-1:0] f_sp_ng_perm[2], f_sp_g_perm[2];
  logic [1:0] f_sp_kills_ng, f_sp_kills_g;
  for (genvar l = 0; l < 2; l++) begin : g_f_sp
    assign f_sp_kills_ng[l] = i_flush.en && (!i_flush.use_va || f_in_region(
        l == 1, i_flush.vpn
    )) && (!i_flush.use_asid || i_flush.asid == f_la);
    assign f_sp_kills_g[l] = i_flush.en && !i_flush.use_asid && (!i_flush.use_va || f_in_region(
        l == 1, i_flush.vpn
    ));
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        f_sp_live_ng[l] <= 1'b0;
        f_sp_live_g[l]  <= 1'b0;
      end else begin
        if (f_sp_kills_ng[l]) f_sp_live_ng[l] <= 1'b0;
        if (f_sp_kills_g[l]) f_sp_live_g[l] <= 1'b0;
        if (sp_fill_en && (i_ptw_resp.level == 2'(l + 1)) && f_in_region(
                l == 1, i_ptw_resp.vpn
            )) begin
          if (i_ptw_resp.perm_g) begin
            f_sp_live_g[l] <= 1'b1;
            f_sp_g_ppn[l]  <= i_ptw_resp.ppn;
            f_sp_g_perm[l] <= {`L2TLB_PERM(i_ptw_resp, i_ptw_resp_rvy.rvy)};
          end else if (asid_q == f_la) begin
            f_sp_live_ng[l] <= 1'b1;
            f_sp_ng_ppn[l]  <= i_ptw_resp.ppn;
            f_sp_ng_perm[l] <= {`L2TLB_PERM(i_ptw_resp, i_ptw_resp_rvy.rvy)};
          end
        end
      end
    end
  end

  logic f_target;  // the lookup being compared is the watched one
  assign f_target = ((state_q == S_CMP) || spec_hit_req) && (vpn_q == f_vpn) && (asid_q == f_la);

  logic f_hit_ng_data, f_hit_g_data;
  assign f_hit_ng_data = f_live_ng && (hit_entry[PpnBits+PermBits-1:PermBits] == f_ng_ppn) &&
                         (hit_entry[PermBits-1:0] == f_ng_perm) && !ent_g(
      hit_entry
  );
  assign f_hit_g_data = f_live_g && (hit_entry[PpnBits+PermBits-1:PermBits] == f_g_ppn) &&
                        (hit_entry[PermBits-1:0] == f_g_perm) && ent_g(
      hit_entry
  );

  // The registered hit response, one cycle after the compare: nothing fills or
  // flushes between the two, so it carries the shadow's PPN, permissions and
  // global bit, and echoes the requested VPN.
  logic f_resp_target;
  assign f_resp_target = hit_resp_valid_q && (vpn_q == f_vpn) && (asid_q == f_la) && !i_discard;
  // The PBMT field is compared with the permissions: a hit keeps it.
  logic [PermBits-1:0] f_resp_perm;
  assign f_resp_perm = {`L2TLB_PERM(hit_resp_q, hit_rvy_q)};
  logic f_resp_ng_ok, f_resp_g_ok;
  assign f_resp_ng_ok = f_live_ng && (hit_resp_q.level == 2'd0) && (hit_resp_q.ppn == f_ng_ppn) &&
                        (f_resp_perm == f_ng_perm) && !hit_resp_q.perm_g;
  assign f_resp_g_ok = f_live_g && (hit_resp_q.level == 2'd0) && (hit_resp_q.ppn == f_g_ppn) &&
                       (f_resp_perm == f_g_perm) && hit_resp_q.perm_g;
  logic [1:0] f_resp_sp_ng_ok, f_resp_sp_g_ok;
  for (genvar l = 0; l < 2; l++) begin : g_f_sp_resp
    assign f_resp_sp_ng_ok[l] = f_sp_live_ng[l] && (hit_resp_q.level == 2'(l + 1)) &&
        (hit_resp_q.ppn == f_sp_ng_ppn[l]) && (f_resp_perm == f_sp_ng_perm[l]) &&
        !hit_resp_q.perm_g;
    assign f_resp_sp_g_ok[l] = f_sp_live_g[l] && (hit_resp_q.level == 2'(l + 1)) &&
        (hit_resp_q.ppn == f_sp_g_ppn[l]) && (f_resp_perm == f_sp_g_perm[l]) &&
        hit_resp_q.perm_g;
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      p_hit_select_copies : assert (hit_select_q == {3{hit_resp_valid_q}});
      p_resp_mux : assert (o_resp == (hit_resp_valid_q ? hit_resp_q : i_ptw_resp));
      // A hit response, from either array, returns one of the entries the
      // shadows hold, bit for bit and at its level.
      p_resp_data :
      assert (!f_resp_target || f_resp_ng_ok || f_resp_g_ok || (|f_resp_sp_ng_ok) ||
              (|f_resp_sp_g_ok));
      p_resp_vpn : assert (!hit_resp_valid_q || hit_resp_q.vpn == vpn_q);
      p_resp_level : assert (!hit_resp_valid_q || hit_resp_q.level != 2'd3);
      // Soundness: a hit on the watched page and ASID is backed by a live
      // shadow, so no flushed or never-filled entry answers.
      p_hit_sound : assert (!(f_target && any_hit) || f_live_ng || f_live_g);
      p_sp_hit_sound : assert (!(f_target && sp_any_hit) || (|f_sp_live_ng) || (|f_sp_live_g));
      // A superpage hit never reaches the walker.
      p_sp_hit_no_walk :
      assert (!(((state_q == S_CMP) || spec_hit_req) && sp_any_hit) || !o_ptw_req_valid);
      // The answer is one of the entries the shadow holds, bit for bit.
      p_hit_data : assert (!(f_target && any_hit) || f_hit_ng_data || f_hit_g_data);
      // No lookup runs, and none is accepted, while a flush runs.
      p_no_lookup_in_flush :
      assert (!flush_busy || (!o_req_ready && state_q != S_CMP && !spec_valid_q));
      p_no_ready_with_flush : assert (!i_flush.en || !o_req_ready);
      // Only clean translations fill: 4 KiB leaves the set-associative
      // array, superpages (level 1 or 2: the level's bits differ) the side
      // array.
      p_fill_clean :
      assert (!fill_en || (i_ptw_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
                                          i_ptw_resp.level == 2'd0));
      p_sp_fill_clean :
      assert (!sp_fill_en || (i_ptw_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
                                             (^i_ptw_resp.level)));
`ifdef FROST_RVY
      // RVY: a hit answers with the stored field and never with the A=0 mark
      // (its field is in f_resp_perm above); a pass-through answers with the
      // walker's.
      p_rvy_resp : assert (o_resp_rvy == (hit_resp_valid_q ? {1'b0, hit_rvy_q} : i_ptw_resp_rvy));
`endif
      // No response leaves with a discard raised.
      p_no_resp_on_discard : assert (!i_discard || !o_resp_valid);
      // A flush that names no page or ASID empties both arrays.
      if ($past(flush_all_now) && !$past(i_rst))
        p_flush_all_empties : assert (valid_q == '0 && sp_valid_q == '0);
    end
  end

`ifdef L2TLB_RETRY_PROOF
  // Follow one 4 KiB fill through an actual hit response, an ASID-qualified
  // invalidation and the first accepted retry. Any other fill breaks the
  // chain, so replacement cannot explain the miss. A speculative compare
  // takes place on acceptance, a normal one on the next edge.
  logic f_filled, f_seen_hit, f_global, f_pending_retry, f_compare_retry;
  logic f_pending_global, f_first_hit, f_scan;
  wire f_key_req = i_req_valid && o_req_ready && i_req_vpn == f_vpn && i_asid == f_la;
  wire f_retry = (f_pending_retry && f_key_req && spec_hit_req) ||
      (f_compare_retry && state_q == S_CMP);
  wire f_answer = f_resp_target && o_resp_valid && hit_resp_q.level == 0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_filled <= 0;
      f_seen_hit <= 0;
      f_pending_retry <= 0;
      f_compare_retry <= 0;
      f_pending_global <= 0;
      f_first_hit <= 0;
    end else begin
      f_first_hit <= f_answer && f_key_req;
      f_compare_retry <= f_pending_retry && f_key_req && !spec_hit_req;
      f_pending_global <= f_retry && f_global && !i_discard;
      if (f_key_req) f_pending_retry <= 0;
      if (f_filled && f_answer && hit_resp_q.perm_g == f_global) f_seen_hit <= 1;
      if (fill_en || sp_fill_en) begin
        f_filled <= fill_en && i_ptw_resp.vpn == f_vpn && asid_q == f_la;
        f_global <= i_ptw_resp.perm_g;
        f_seen_hit <= 0;
        f_pending_retry <= 0;
      end
      if (flush_start) begin
        f_pending_retry <= f_seen_hit && !flush_busy && i_flush.use_asid && f_kills_ng;
        f_scan <= !i_flush.use_va;
        f_filled <= 0;
        f_seen_hit <= 0;
      end
      if (f_past_valid) begin
        c_retry_walk :
        cover (f_retry && !f_global && !f_scan && !i_discard && f_target &&
               !any_hit_all && o_ptw_req_valid && i_ptw_req_ready);
        c_global_retry : cover (f_pending_global && f_answer && f_resp_g_ok);
        // An ASID-only scan at 512 sets exceeds this safety horizon. The
        // page + ASID form exercises the same global exception at either size.
        if (SETS == 2)
          c_global_scan : cover (f_pending_global && f_scan && f_answer && f_resp_g_ok);
        c_two_answers : cover ($past(f_first_hit && !i_rst && !i_discard) && f_answer);
        c_discard_wait : cover (state_q == S_WAIT && i_discard && i_ptw_resp_valid);
      end
    end
  end
`endif

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      c_fill_ng :
      cover (fill_en && i_ptw_resp.vpn == f_vpn && !i_ptw_resp.perm_g && asid_q == f_la);
      c_fill_g : cover (fill_en && i_ptw_resp.vpn == f_vpn && i_ptw_resp.perm_g);
      c_hit_ng : cover (f_target && any_hit && f_live_ng);
      c_hit_g : cover (f_target && any_hit && f_live_g && !f_live_ng);
      c_flush_all : cover (flush_all_now && f_live_ng);
      c_flush_asid : cover (f_kills_ng && i_flush.use_asid && !i_flush.use_va && f_live_ng);
      c_flush_page : cover (f_kills_ng && i_flush.use_va && !i_flush.use_asid && f_live_ng);
      c_flush_page_asid : cover (f_kills_ng && i_flush.use_va && i_flush.use_asid && f_live_ng);
      c_asid_flush_spares_g : cover (i_flush.en && i_flush.use_asid && f_live_g && !f_kills_g);
      c_miss_after_flush : cover (f_target && !any_hit && !f_live_ng && !f_live_g);
      c_sp_hit_2m : cover (f_resp_target && f_resp_sp_ng_ok[0]);
      c_sp_hit_1g_g : cover (f_resp_target && f_resp_sp_g_ok[1]);
      // Svpbmt: a 4 KiB hit and a superpage hit return a stored NC or IO field.
      c_hit_pbmt : cover (f_resp_target && f_resp_ng_ok && hit_resp_q.pbmt != 2'd0);
      // RVY: a 4 KiB hit and a superpage hit return a stored capability field.
      if (riscv_pkg::RVY) begin
        c_hit_rvy : cover (f_resp_target && f_resp_ng_ok && o_resp_rvy.rvy == 4'b1000);
        c_sp_hit_rvy : cover (f_resp_target && (|f_resp_sp_ng_ok) && o_resp_rvy.rvy == 4'b0111);
      end
      c_sp_hit_pbmt :
      cover (f_resp_target && (|f_resp_sp_ng_ok) && hit_resp_q.pbmt == riscv_pkg::PbmtIo);
      // A page flush naming another page of the region removes the superpage.
      c_sp_flush_other_page :
      cover (f_sp_kills_ng[0] && f_sp_live_ng[0] && i_flush.use_va && i_flush.vpn != f_vpn);
      c_sp_asid_flush_spares_g :
      cover (i_flush.en && i_flush.use_asid && f_sp_live_g[1] && !f_sp_kills_g[1]);
      // A new lookup fires in the same cycle a registered hit answers.
      c_back_to_back_hit : cover (hit_resp_valid_q && !i_discard && i_req_valid && o_req_ready);
      // Speculative pre-read hit, miss, mismatch, and overlap with response.
      c_spec_hit_4k : cover (spec_hit_req && any_hit && !sp_any_hit);
      c_spec_hit_sp : cover (spec_hit_req && sp_any_hit);
      c_spec_miss_walk : cover (spec_hit_req && !any_hit && !sp_any_hit && o_ptw_req_valid);
      c_spec_mismatch :
      cover ((state_q == S_IDLE) && i_req_valid && o_req_ready && spec_valid_q && !spec_hit_req);
      c_spec_during_resp : cover (hit_resp_valid_q && !i_discard && i_spec_valid && o_req_ready);
    end
  end
`endif

  `undef L2TLB_PERM

endmodule : l2tlb
