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
 * Data-side Sv39 translation between MEM_RS issue and LQ/SQ.
 * The wrapper bypasses this module without delay when translation is off.
 * i_active, i_sum, i_mxr, and i_eff_priv_u are registered CSR state; changes
 * are accompanied by a full flush.
 *
 * Translation uses two registered stages. S1 holds the operation
 * until its DTLB lookup, S1 4 KiB cache lookup, checks, and any walk complete.
 * S2 registers the result candidates and drives every consumer pulse. Its PPN
 * selects from those registered candidates in the same cycle. Hits sustain one
 * operation per cycle. Clean hits on uniform DTLB leaves enter S2 directly
 * from issue unless capability width or pending bounds require S1.
 * Clean 4 KiB leaves that age out of the 16-entry DTLB remain in
 * a 2-way, 128-set (256-entry) distributed-RAM S1 cache that resolves in S1
 * without a walk and writes the leaf back into the DTLB on the next cycle.
 * Faults carry the VA for xtval instead of a PA; the wrapper routes
 * them to the LQ for loads/LR/AMOs or the store fault strobe for stores/SC.
 *
 * Svpbmt. An NC or IO leaf over DDR carries the uncached alias's PPN from the
 * walker; with its PBMT field that makes it a device page, so every op on it
 * takes the MMIO path (o_iss_out_is_mmio) with the alias PA, and AMOs, LR and
 * SC on it are access faults. A PMA leaf over the alias window is an access
 * fault (the window is outside the PMA map). An NC or IO leaf over low BRAM
 * keeps its PA and is MMIO by its field. The DTLB's per-entry checks apply
 * this on a hit, the walk-response checks here on a walk. The load queue
 * also receives the IO attribute separately so NC memory remains replayable.
 *
 * RVY (riscv-cheri, pte.rvy). The leaf's capability field, PTE bits 58:55,
 * arrives with a walk response (i_walk_resp_rvy) and from the DTLB entry. For
 * an op the memory part marks as a capability access it adds, in the order of
 * the translation algorithm: the CHERI Store/AMO Page Fault of a store whose
 * stored tag is set (after the U test, before the R/W/X test, and again for
 * capability dirty tracking before the A and D tests), an access fault for a
 * capability access outside tag memory or an atomic outside cached memory,
 * then the CHERI Load Capability Fault of a stale read generation (after
 * every other test), and the request to clear the loaded tag. Both CHERI
 * faults leave as DFAULT_PAGE with o_iss_out_y_fault naming the cause. A
 * walk response marked leaf_a0 is the A=0 page fault of a valid leaf and
 * carries its payload, so the store tests above come first.
 * A capability-width op never takes the issue
 * bypass. Without RVY, and for every op not marked, nothing changes.
 */
module dmmu (
    input logic i_clk,
    input logic i_rst_n,

    // Registered translation state from csr_file.
    input logic i_active,
    input logic i_sum,
    input logic i_mxr,
    input logic i_eff_priv_u,   // effective data privilege == U
    // RVY: mstatus.YRGE, UYRG and SYRG (Svyrg), registered like SUM and MXR. A
    // YRGE change empties the TLBs; the generations apply live at each lookup.
    input logic i_yrge = 1'b0,
    input logic i_uyrg = 1'b0,
    input logic i_syrg = 1'b0,

    // Enable VA alignment checks before translation. The LQ and wrapper use
    // the same setting. AXI and TestRIG keep the checks enabled regardless of
    // mtvec. The legacy standalone path can disable them with a zero mtvec base.
    input logic i_trap_misaligned,

    // Translation changed: an SFENCE.VMA window, or the CSR file's
    // translation-change pulse (satp access, MPRV change). It holds back
    // issue bypass, walk requests and installs. The walker
    // discards its walk in flight on the same signal. It does not empty the
    // DTLB: entries are ASID-tagged, and i_tlb_flush names what to remove.
    input logic i_tlb_invalidate,
    input riscv_pkg::tlb_flush_t i_tlb_flush,
    // satp.ASID, registered with the other translation state.
    input logic [riscv_pkg::AsidBits-1:0] i_asid,

    // Pipeline kills.
    input logic i_flush_all,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_head_tag,

    // Issue port in (fires with the wrapper's MEM_RS issue while active).
    input logic i_iss_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_iss_rob_tag,
    input logic [riscv_pkg::XLEN-1:0] i_iss_base,
    input logic [riscv_pkg::XLEN-1:0] i_iss_offset,
    input riscv_pkg::mem_size_e i_iss_size,
    input logic i_iss_needs_sq,  // routing: SQ-resident (stores + SC)
    input logic i_iss_store_perms,  // permission class: stores + SC + AMOs
    input logic i_iss_is_sc,
    // Zicbom cbo.clean/flush/inval: an SQ-resident op with load permissions
    // (store perms clear), whose faults the wrapper reports as store faults.
    input logic i_iss_is_cmo,
    // AMO, LR, SC and CBO.ZERO exclude device pages. For capability
    // operations this bit also excludes local memory. Set it for LY/SY
    // on platforms whose local memory cannot hold a capability.
    input logic i_iss_atomic,
    input logic [riscv_pkg::XLEN-1:0] i_iss_store_data,
    input logic [riscv_pkg::XLEN-1:0] i_iss_amo_rs2,
    // RVY: the op's authorising capability refused the access. The op
    // resolves with a fault and its virtual address and never walks;
    // o_iss_out_cheri says the fault is that refusal, whatever its kind.
    input logic i_iss_cheri = 1'b0,
`ifdef FROST_RVY
    // A pending bounds check answers one cycle after issue. Its refusal
    // takes priority even over an earlier capability alignment fault.
    input logic i_iss_range_pending = 1'b0,
    input logic i_range_denied = 1'b0,
    output logic o_iss_out_range_denied,
`endif
    // RVY, from the memory part: the access is capability-width; it is a
    // store-class access whose stored capability tag is set; it is a
    // capability load (or the load half of an AMO) whose authority grants C.
    // The last two are used only with the first, and the second only with
    // i_iss_store_perms.
    input logic i_iss_y_cap = 1'b0,
    input logic i_iss_y_store_tag = 1'b0,
    input logic i_iss_y_load_c = 1'b0,

    // Issue port out: one pulse per resolved op, from the S2 registers.
    output logic o_iss_out_valid,
    // The S2 pulse split into LQ and SQ ops, without the flush kills. The SQ
    // uses its pulse only to write payload. The LQ uses its pulse as the
    // address-update valid, which is safe because a flush clears the target
    // LQ entry on the same edge. Everything else uses o_iss_out_valid.
    output logic o_iss_out_lq_capture_valid,
    output logic o_iss_out_sq_capture_valid,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_iss_out_rob_tag,
    output logic [riscv_pkg::XLEN-1:0] o_iss_out_addr,  // PA, or VA on fault
    output logic o_iss_out_is_mmio,
    output logic o_iss_out_pbmt_io,  // Leaf attribute for a successful translation
    output riscv_pkg::data_fault_kind_e o_iss_out_fault,
    output logic o_iss_out_needs_sq,
    output logic o_iss_out_is_sc,
    output logic o_iss_out_is_cmo,
    output logic [riscv_pkg::XLEN-1:0] o_iss_out_store_data,
    output logic [riscv_pkg::XLEN-1:0] o_iss_out_amo_rs2,
    output logic o_iss_out_cheri,
    // RVY: which CHERI cause a DFAULT_PAGE result is (36, 35 or neither), and
    // on a clean result whether a capability loaded through the page loses
    // its tag. Zero without RVY and for an op not marked i_iss_y_cap.
    output riscv_pkg::ypte_fault_e o_iss_out_y_fault,
    output logic o_iss_out_y_load_clear,

    // LQ look-ahead: the surviving S1 tag, or the live issue tag.
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_pre_rob_tag,
    output logic o_pre_needs_lq,

    // Skid occupied: the wrapper holds MEM_RS issue (registered term only).
    output logic o_stall,

    // Early opportunistic ports (VA in; {ok, PA} two cycles later).
    input logic i_early_valid,
    input logic [riscv_pkg::XLEN-1:0] i_early_va,
    input logic i_early2_valid,
    input logic [riscv_pkg::XLEN-1:0] i_early2_va,
    output logic o_early_ok,
    output logic [riscv_pkg::XLEN-1:0] o_early_pa,
    output logic o_early_is_mmio,
    output logic o_early2_ok,
    output logic [riscv_pkg::XLEN-1:0] o_early2_pa,
    output logic o_early2_is_mmio,

    // Page-table walker port.
    output logic o_walk_req_valid,
    input logic i_walk_req_ready,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    // Registered: S1 holds an op without an accepted walk. o_walk_req_valid
    // implies it, so the walk port may select o_walk_vpn from it alone.
    output logic o_walk_hold,
    input logic i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t i_walk_resp,
    // RVY: the leaf's capability field and the A=0 mark of i_walk_resp.
    input riscv_pkg::ptw_rvy_t i_walk_resp_rvy = '0
);

  localparam int unsigned Entries = 16;
  localparam int unsigned PpnBits = riscv_pkg::PhysAddrBits - 12;
  localparam int unsigned S1cSets = 128;
  localparam int unsigned S1cIdxBits = $clog2(S1cSets);
  localparam int unsigned S1cTagBits = riscv_pkg::Sv39VpnBits - S1cIdxBits;
  localparam int unsigned S1cWays = 2;

  typedef struct packed {
    logic g;
    logic [riscv_pkg::AsidBits-1:0] asid;
    logic [S1cTagBits-1:0] tag;
    logic [PpnBits-1:0] ppn;
    logic hi_nonzero;
    logic [1:0] pbmt;
    logic r;
    logic w;
    logic x;
    logic u;
    logic d;
  } s1c_entry_t;
  localparam int unsigned S1cEntryBits = 1 + riscv_pkg::AsidBits + S1cTagBits + PpnBits + 1 + 2 + 5;

  // Compare tags on each side of the head in parallel. Crossing the head
  // reverses the unsigned tag order, exactly as the widened age subtraction.
  function automatic logic is_younger(input logic [riscv_pkg::ReorderBufferTagWidth-1:0] entry_tag,
                                      input logic [riscv_pkg::ReorderBufferTagWidth-1:0] flush_tag,
                                      input logic [riscv_pkg::ReorderBufferTagWidth-1:0] head);
    is_younger = (entry_tag > flush_tag) ^ ((entry_tag < head) ^ (flush_tag < head));
  endfunction

  // ---------------------------------------------------------------------------
  // Issue payload bundle (S0 skid and S1 stage carry the same shape)
  // ---------------------------------------------------------------------------
  typedef struct packed {
    logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag;
    logic [riscv_pkg::XLEN-1:0] va;
    riscv_pkg::mem_size_e size;
    logic needs_sq;
    logic store_perms;
    logic is_sc;
    logic is_cmo;
    logic atomic;
    logic [riscv_pkg::XLEN-1:0] store_data;
    logic [riscv_pkg::XLEN-1:0] amo_rs2;
  } iss_payload_t;

  iss_payload_t iss_in;
  always_comb begin
    iss_in.tag = i_iss_rob_tag;
    iss_in.va = i_iss_base + i_iss_offset;
    iss_in.size = i_iss_size;
    iss_in.needs_sq = i_iss_needs_sq;
    iss_in.store_perms = i_iss_store_perms;
    iss_in.is_sc = i_iss_is_sc;
    iss_in.is_cmo = i_iss_is_cmo;
    iss_in.atomic = i_iss_atomic;
    iss_in.store_data = i_iss_store_data;
    iss_in.amo_rs2 = i_iss_amo_rs2;
  end

  logic s0_valid_q, s1_valid_q;
  iss_payload_t s0_q, s1_q;
  logic s1_walk_asked_q;

  // RVY: the three capability bits of an op, carried beside the payload
  // through the skid and S1 (the registers are below, with the payload's).
  typedef struct packed {
    logic cap;
    logic store_tag;
    logic load_c;
  } iss_y_t;
  iss_y_t iss_y, s1_y;
  if (riscv_pkg::RVY) begin : gen_rvy_iss
    assign iss_y.cap = i_iss_y_cap;
    assign iss_y.store_tag = i_iss_y_cap && i_iss_y_store_tag && i_iss_store_perms;
    assign iss_y.load_c = i_iss_y_cap && i_iss_y_load_c;
  end else begin : gen_no_rvy_iss
    assign iss_y = '0;
  end
  // A capability-width access is refused on a device page, as an atomic is.
  // Uses go through DMMU_NO_DEVICE, which the preprocessor makes the atomic
  // bit alone without RVY, so that build keeps its expressions as they were.
  logic s1_no_device;
  assign s1_no_device = s1_q.atomic || s1_y.cap;
`ifdef FROST_RVY
  `define DMMU_NO_DEVICE s1_no_device
`else
  `define DMMU_NO_DEVICE s1_q.atomic
`endif
  // The S1 op stores a set capability tag; it is a capability load with C.
  // The issue already qualifies both; S1 repeats it so that each holds for
  // every register state.
  logic s1_y_store_tag, s1_y_load_c;
  assign s1_y_store_tag = s1_y.cap && s1_y.store_tag && s1_q.store_perms;
  assign s1_y_load_c = s1_y.cap && s1_y.load_c;

  // Full flush empties the pipe; partial flush kills younger operations in
  // S0, S1, S2, and at issue. MEM_RS does not gate issue on same-cycle flush
  // (reservation_station/README.md, "Flushes"). Without an issue kill, this
  // pipe could deliver an address or fault after the flushed ROB tag is reused.
  logic iss_killed;
  assign iss_killed = i_flush_en && is_younger(iss_in.tag, i_flush_tag, i_head_tag);

  logic s0_killed, s1_killed;
  assign s0_killed = i_flush_all || (i_flush_en && s0_valid_q && is_younger(
      s0_q.tag, i_flush_tag, i_head_tag
  ));
  assign s1_killed = i_flush_all || (i_flush_en && s1_valid_q && is_younger(
      s1_q.tag, i_flush_tag, i_head_tag
  ));

  // ---------------------------------------------------------------------------
  // Resolution of the S1 op (combinational on the S1 registers)
  // ---------------------------------------------------------------------------
  logic s1_misaligned;
  always_comb begin
    unique case (s1_q.size)
      riscv_pkg::MEM_SIZE_HALF:   s1_misaligned = s1_q.va[0];
      riscv_pkg::MEM_SIZE_WORD:   s1_misaligned = |s1_q.va[1:0];
      riscv_pkg::MEM_SIZE_DOUBLE: s1_misaligned = |s1_q.va[2:0];
      default:                    s1_misaligned = 1'b0;  // byte
    endcase
  end

  // RVY: an op whose authorising capability refused it (i_iss_cheri) is
  // resolved exactly as an op at a non-canonical address is: a fault that
  // keeps the virtual address, without a walk, a DTLB verdict or the
  // issue bypass. The refusal rides beside the S0, S1 and S2 payloads
  // (gen_rvy_auth_pipe below).
  logic s1_noncanonical;
  if (riscv_pkg::RVY) begin : gen_rvy_auth
    logic s0_cheri_q, s1_cheri_q, s2_cheri_q;
    assign s1_noncanonical = !riscv_pkg::sv39_va_canonical(s1_q.va) || s1_cheri_q;
  end else begin : gen_no_rvy_auth
    assign s1_noncanonical = !riscv_pkg::sv39_va_canonical(s1_q.va);
  end

  // A fresh packet owns the next bounds answer, whether it enters S1
  // directly or slips into S0 behind a miss. A held packet remembers
  // that answer. A flush kills the owner through the usual valid bits.
  logic s1_invalid, s1_known_fault, s1_refused_now;
`ifdef FROST_RVY
  logic s0_range_pending_q, s1_range_pending_q;
  logic s0_range_denied_q, s1_range_denied_q;
  logic s0_range_denied, s1_range_denied;
  assign s0_range_denied = s0_range_denied_q || (s0_range_pending_q && i_range_denied);
  assign s1_refused_now = s1_range_pending_q && i_range_denied;
  assign s1_range_denied = s1_range_denied_q || s1_refused_now;
  assign s1_invalid = s1_noncanonical || s1_range_denied;
  // Keep the live range result out of skid and payload enables. On a
  // hit it wins over the leaf at S2 capture. On a miss it vetoes the
  // walk immediately and the registered refusal resolves on the next edge.
  assign s1_known_fault = s1_noncanonical || s1_range_denied_q;
`else
  assign s1_refused_now = 1'b0;
  assign s1_invalid = s1_noncanonical;
  assign s1_known_fault = s1_noncanonical;
`endif

  // DTLB port 0 = issue, ports 1/2 = early slots.
  logic [2:0][riscv_pkg::Sv39VpnBits-1:0] tlb_vpn;
  logic [2:0] tlb_hit;
  logic [2:0][PpnBits-1:0] tlb_ppn;
  logic [2:0] tlb_hi_nonzero;
  logic [2:0] tlb_r, tlb_w, tlb_x, tlb_u, tlb_d;
  logic [2:0] tlb_device_page;
  logic [2:0][1:0] tlb_pbmt;
  logic [2:0][riscv_pkg::PteRvyBits-1:0] tlb_rvy;
  // Per-entry permission and atomic PMA checks. Port 0 uses S1's access type;
  // the early ports request store permissions.
  logic [2:0] tlb_perm_ok, tlb_atomic_page, tlb_clean_hit;

  assign tlb_vpn[0] = s1_q.va[38:12];

  // Walk-response bypass: resolve the held op straight from a matching
  // response (the install lands the same edge for future ops). A clean leaf
  // resolves any op on its page. A refusal counts only once this op's own
  // request was accepted: one read for a flushed op may predate a store that
  // made the PTE valid (Svvptc). The walker serves one request at a time, so
  // the next refusal after an accept answers that request.
  logic walk_resp_for_s1;
  assign walk_resp_for_s1 = i_walk_resp_valid && s1_valid_q && (i_walk_resp.vpn == s1_q.va[38:12])
      && (s1_walk_asked_q || (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE));

  // ---------------------------------------------------------------------------
  // 2-way, 128-set S1 4 KiB translation cache (distributed RAM)
  // ---------------------------------------------------------------------------
  // Holds clean level-0 leaves indexed by VPN[6:0], tagged with VPN[26:7] and
  // ASID/global. Consulted in S1 in parallel with DTLB port 0 (the DTLB has
  // priority). Hits resolve in S1 without requesting the L2 TLB or walker.
  logic [S1cWays-1:0][S1cSets-1:0] s1c_valid_q;
  logic [S1cSets-1:0] s1c_repl_q;
  (* ram_style = "distributed" *) logic [S1cEntryBits-1:0] s1c_ram0[S1cSets];
  (* ram_style = "distributed" *) logic [S1cEntryBits-1:0] s1c_ram1[S1cSets];
`ifndef SYNTHESIS
`ifdef FROST_RANDOM_START
  initial begin
    for (int row = 0; row < S1cSets; row++) begin
      s1c_ram0[row] = '0;
      s1c_ram1[row] = '0;
      for (int chunk = 0; chunk < (S1cEntryBits + 31) / 32; chunk++) begin
        s1c_ram0[row] = (s1c_ram0[row] << 32) | S1cEntryBits'($urandom);
        s1c_ram1[row] = (s1c_ram1[row] << 32) | S1cEntryBits'($urandom);
      end
    end
  end
`else
  initial begin
    for (int i = 0; i < S1cSets; i++) begin
      s1c_ram0[i] = '0;
      s1c_ram1[i] = '0;
    end
  end
`endif
`endif

  logic [S1cIdxBits-1:0] s1c_ridx;
  logic [S1cTagBits-1:0] s1c_rtag;
  assign s1c_ridx = s1_q.va[12+S1cIdxBits-1:12];
  assign s1c_rtag = s1_q.va[38:12+S1cIdxBits];

  logic [S1cEntryBits-1:0] s1c_raw0, s1c_raw1;
  assign s1c_raw0 = s1c_ram0[s1c_ridx];
  assign s1c_raw1 = s1c_ram1[s1c_ridx];

  s1c_entry_t s1c_rd0, s1c_rd1;
  // RVY: the hitting way's capability field and the one a refill installs
  // (gen_rvy_s1c, below).
  logic [riscv_pkg::PteRvyBits-1:0] s1c_rvy, dtlb_install_rvy;
  assign s1c_rd0 = s1c_raw0;
  assign s1c_rd1 = s1c_raw1;

  // Compare each way's 20-bit tag and 9-bit ASID in parallel with per-way PMA
  // and permission checks, so neither way lookup nor walk-request generation
  // serializes through a way payload mux. Synthesis builds each 128-row way
  // from two 64-row LUTRAM banks, so every read bit is a bank pair selected
  // by the index MSB. One kept LUT selects and compares each bit; a 3-bit
  // chunk took a chain of three. Six terms of up to six bits then feed one
  // LUT per way hit. The global bit joins both ASID terms, since
  // g || (a && b) == (g || a) && (g || b).
  // The terms below cover exactly 20 tag and 9 ASID bits. Simulation-only
  // elaboration check, so the synthesized logic is unchanged.
`ifndef SYNTHESIS
  if (riscv_pkg::AsidBits != 9 || S1cTagBits != 20) begin : gen_s1c_cmp_width_check
    initial $fatal(1, "dmmu: the S1 cache compare is split for 20-bit tags and 9-bit ASIDs");
  end
`endif
  (* keep = "true" *) logic [S1cWays-1:0][S1cTagBits-1:0] s1c_tag_bit_eq;
  (* keep = "true" *) logic [S1cWays-1:0][riscv_pkg::AsidBits-1:0] s1c_asid_bit_eq;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_g;
  (* keep = "true" *) logic [S1cWays-1:0][1:0] s1c_valid_half;
  (* keep = "true" *) logic [S1cWays-1:0][5:0] s1c_hit_term;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_hit;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_hit_ctl;
  logic s1c_hit;
  for (genvar w = 0; w < S1cWays; w++) begin : gen_s1c_cmp
    s1c_entry_t w_rd;
    assign w_rd = (w == 0) ? s1c_rd0 : s1c_rd1;
    assign s1c_tag_bit_eq[w] = ~(w_rd.tag ^ s1c_rtag);
    assign s1c_asid_bit_eq[w] = ~(w_rd.asid ^ i_asid);
    assign s1c_way_g[w] = w_rd.g;
    assign s1c_hit_term[w][0] = &s1c_tag_bit_eq[w][5:0];
    assign s1c_hit_term[w][1] = &s1c_tag_bit_eq[w][11:6];
    assign s1c_hit_term[w][2] = &s1c_tag_bit_eq[w][17:12];
    assign s1c_valid_half[w][0] = s1c_valid_q[w][{1'b0, s1c_ridx[S1cIdxBits-2:0]}];
    assign s1c_valid_half[w][1] = s1c_valid_q[w][{1'b1, s1c_ridx[S1cIdxBits-2:0]}];
    assign s1c_hit_term[w][3] = s1c_valid_half[w][s1c_ridx[S1cIdxBits-1]] &&
        (&s1c_tag_bit_eq[w][19:18]);
    assign s1c_hit_term[w][4] = s1c_way_g[w] || (&s1c_asid_bit_eq[w][4:0]);
    assign s1c_hit_term[w][5] = s1c_way_g[w] || (&s1c_asid_bit_eq[w][8:5]);
    assign s1c_way_hit[w] = &s1c_hit_term[w];
    assign s1c_way_hit_ctl[w] = &s1c_hit_term[w];
  end
  assign s1c_hit = |s1c_way_hit;

  (* keep = "true" *) logic [PpnBits-1:0] s1c_ppn;
  assign s1c_ppn = s1c_way_hit[0] ? s1c_rd0.ppn : s1c_rd1.ppn;

  // Resolve TLB, S1 cache, and walk leaves in parallel, for timing. A DTLB
  // hit wins over the S1 cache, which wins over a simultaneous walk response.
  logic [PpnBits-1:0] walk_ppn;
  always_comb begin
    unique case (i_walk_resp.level)
      2'd2: walk_ppn = {i_walk_resp.ppn[PpnBits-1:18], s1_q.va[29:12]};
      2'd1: walk_ppn = {i_walk_resp.ppn[PpnBits-1:9], s1_q.va[20:12]};
      default: walk_ppn = i_walk_resp.ppn[PpnBits-1:0];
    endcase
  end

  function automatic logic leaf_perm_ok(input logic r, input logic w, input logic x, input logic u,
                                        input logic d);
    // Privilege dimension: U pages need U-mode or SUM; S pages refuse U.
    logic priv_ok;
    priv_ok = u ? (i_eff_priv_u || i_sum) : !i_eff_priv_u;
    if (s1_q.store_perms) leaf_perm_ok = priv_ok && w && d;
    else leaf_perm_ok = priv_ok && (r || (i_mxr && x));
  endfunction

  logic [riscv_pkg::XLEN-1:0] tlb_pa, s1c_pa, walk_pa;
  assign tlb_pa  = riscv_pkg::XLEN'({tlb_ppn[0], s1_q.va[11:0]});
  assign s1c_pa  = riscv_pkg::XLEN'({s1c_ppn, s1_q.va[11:0]});
  assign walk_pa = riscv_pkg::XLEN'({walk_ppn, s1_q.va[11:0]});

  // PMA permits BRAM and cached DDR for all access types, plus device windows
  // for non-atomic loads and stores. DTLB hits use per-entry checks; S1 cache
  // hits check both ways in parallel with tag comparison; walk responses are
  // checked here.
  function automatic logic leaf_pma_ok(input logic atomic_page, input logic device_page);
    leaf_pma_ok = atomic_page || (device_page && !`DMMU_NO_DEVICE);
  endfunction

  // S2's MMIO bit reads each way's device, permission and high-PPN verdicts
  // directly (s2_mmio_way); s1c_way_mmio serves the resolution reference.
  logic [S1cWays-1:0] s1c_way_unc;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_device;
  logic [S1cWays-1:0] s1c_way_atomic;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_perm_ok;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_hi;
  (* keep = "true" *) logic [S1cWays-1:0] s1c_way_clean;
  logic [S1cWays-1:0] s1c_way_mmio;
  (* keep = "true" *) logic [S1cWays-1:0][1:0] s1c_way_fault;
  for (genvar w = 0; w < S1cWays; w++) begin : gen_s1c_verdict
    s1c_entry_t w_rd;
    assign w_rd = (w == 0) ? s1c_rd0 : s1c_rd1;
    logic [riscv_pkg::XLEN-1:0] w_pa;
    assign w_pa = riscv_pkg::XLEN'({w_rd.ppn, 12'h000});
    assign s1c_way_unc[w] = w_rd.pbmt != riscv_pkg::PbmtPma;
    assign s1c_way_device[w] = riscv_pkg::pma_device_ok(
        w_pa
    ) || (s1c_way_unc[w] && (riscv_pkg::pma_atomic_ok(
        w_pa
    ) || riscv_pkg::pma_pbmt_alias_ok(
        w_pa
    )));
    assign s1c_way_atomic[w] = !s1c_way_unc[w] && riscv_pkg::pma_atomic_ok(w_pa);
    assign s1c_way_perm_ok[w] = leaf_perm_ok(w_rd.r, w_rd.w, w_rd.x, w_rd.u, w_rd.d);
    assign s1c_way_hi[w] = w_rd.hi_nonzero;
    assign s1c_way_clean[w] = s1c_way_perm_ok[w] && !w_rd.hi_nonzero && leaf_pma_ok(
        s1c_way_atomic[w], s1c_way_device[w]
    );
    assign s1c_way_mmio[w] = s1c_way_perm_ok[w] && !w_rd.hi_nonzero && !`DMMU_NO_DEVICE &&
        s1c_way_device[w];
    assign s1c_way_fault[w] = !s1c_way_perm_ok[w] ? riscv_pkg::DFAULT_PAGE :
        ((w_rd.hi_nonzero || !leaf_pma_ok(
        s1c_way_atomic[w], s1c_way_device[w]
    )) ? riscv_pkg::DFAULT_ACCESS : riscv_pkg::DFAULT_NONE);
  end

  logic s1c_unc, s1c_clean;
  assign s1c_unc   = s1c_way_hit[0] ? s1c_way_unc[0] : s1c_way_unc[1];
  assign s1c_clean = s1c_way_hit[0] ? s1c_way_clean[0] : s1c_way_clean[1];

  logic walk_unc, walk_device_page, walk_atomic_page, walk_hi_nonzero;
  assign walk_hi_nonzero = |(riscv_pkg::XLEN'(i_walk_resp.ppn) >> PpnBits);
  assign walk_unc = i_walk_resp.pbmt != riscv_pkg::PbmtPma;
  assign walk_device_page = riscv_pkg::pma_device_ok(
      walk_pa
  ) || (walk_unc && (riscv_pkg::pma_atomic_ok(
      walk_pa
  ) || riscv_pkg::pma_pbmt_alias_ok(
      walk_pa
  )));
  assign walk_atomic_page = !walk_unc && riscv_pkg::pma_atomic_ok(walk_pa);

  // RVY: the capability rules of the leaf that resolves S1, for the DTLB hit,
  // the S1 cache hit and the walk response (a leaf payload, including a
  // leaf_a0 refusal).
  // "y_store": the page refuses the store of a set tag, at step 7, or at
  // step 10 once the W test has passed; it comes after the U test and before
  // every other leaf test. "y_load": the page has a stale read generation;
  // it applies only when nothing else faults. "tag_mem": the page maps memory
  // that holds tags. Only dirty tracking and the read rules require tag
  // storage. The YW permission applies to all leaf mappings. A clean leaf
  // from a walk resolves any op on its page, as for D = 0. A read for a
  // flushed op can fault a later one. SFENCE.VMA orders a change that
  // makes the page allow the access.
  function automatic logic leaf_priv_ok(input logic u);
    leaf_priv_ok = u ? (i_eff_priv_u || i_sum) : !i_eff_priv_u;
  endfunction
  logic tlb_tag_mem, s1c_tag_mem, walk_tag_mem, walk_leaf, walk_a0;
  logic tlb_store_refused, tlb_load_stale, tlb_load_clear;
`ifndef FROST_RVY
  assign tlb_store_refused = 1'b0;
  assign tlb_load_stale = 1'b0;
  assign tlb_load_clear = 1'b0;
`endif
  logic tlb_y_store, tlb_y_load, s1c_y_store, s1c_y_load, walk_y_store, walk_y_load;
  assign walk_leaf = (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) ||
      ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) &&
       (i_walk_resp.pbmt != riscv_pkg::PbmtPma));
  if (riscv_pkg::RVY) begin : gen_rvy_leaf
    assign tlb_tag_mem = tlb_atomic_page[0] && !tlb_hi_nonzero[0];
    assign walk_tag_mem = walk_atomic_page && !walk_hi_nonzero;
    assign walk_a0 = i_walk_resp_rvy.leaf_a0 && (i_walk_resp.fault_kind == riscv_pkg::DFAULT_PAGE);
    // The DTLB checks each candidate leaf before the lowest match
    // selects it. Apply the access's own tag and C qualifiers here.
    assign tlb_y_store = s1_y_store_tag && tlb_store_refused;
    assign tlb_y_load = s1_y_load_c && tlb_load_stale;
    assign walk_y_store = s1_y_store_tag && (walk_leaf || walk_a0) && leaf_priv_ok(
        i_walk_resp.perm_u
    ) && (riscv_pkg::ypte_store_refused(
        i_walk_resp_rvy.rvy, i_yrge
    ) || (i_walk_resp.perm_w && riscv_pkg::ypte_store_not_dirty(
        i_walk_resp_rvy.rvy, i_yrge, walk_tag_mem
    )));
    assign walk_y_load = s1_y_load_c && riscv_pkg::ypte_load_stale(
        i_walk_resp_rvy.rvy, i_walk_resp.perm_u, i_yrge, walk_tag_mem, i_uyrg, i_syrg
    );
    // The S1 cache's hitting way, with its capability field (s1c_rvy).
    s1c_entry_t s1c_rd;
    assign s1c_rd = s1c_way_hit[0] ? s1c_rd0 : s1c_rd1;
    assign s1c_tag_mem = (s1c_way_hit[0] ? s1c_way_atomic[0] : s1c_way_atomic[1]) &&
        !s1c_rd.hi_nonzero;
    assign s1c_y_store = s1_y_store_tag && leaf_priv_ok(
        s1c_rd.u
    ) && (riscv_pkg::ypte_store_refused(
        s1c_rvy, i_yrge
    ) || (s1c_rd.w && riscv_pkg::ypte_store_not_dirty(
        s1c_rvy, i_yrge, s1c_tag_mem
    )));
    assign s1c_y_load = s1_y_load_c && riscv_pkg::ypte_load_stale(
        s1c_rvy, s1c_rd.u, i_yrge, s1c_tag_mem, i_uyrg, i_syrg
    );
  end else begin : gen_no_rvy_leaf
    assign tlb_tag_mem = 1'b0;
    assign s1c_tag_mem = 1'b0;
    assign s1c_y_store = 1'b0;
    assign s1c_y_load = 1'b0;
    assign walk_tag_mem = 1'b0;
    assign walk_a0 = 1'b0;
    assign tlb_y_store = 1'b0;
    assign tlb_y_load = 1'b0;
    assign walk_y_store = 1'b0;
    assign walk_y_load = 1'b0;
  end

  riscv_pkg::data_fault_kind_e tlb_fault, s1c_fault, walk_fault;
  // A capability may use only memory. An atomic or a platform without
  // local capability storage additionally requires cached memory. Check
  // this on each leaf before applying the stale read generation rule.
  // On ordered maps the ordinary memory check already supplies the upper
  // bound of DDR. Only the lower bound distinguishes it from local RAM.
  // When the map ends at or below 8 GiB, bits 32:31 distinguish every
  // legal DDR address from local RAM on the standard map.
  logic tlb_y_local, s1c_y_local, walk_y_local;
`ifdef FROST_RVY
  function automatic logic cap_region_denied(input logic [riscv_pkg::XLEN-1:0] addr,
                                             input logic cached_only);
    if (riscv_pkg::PmaUsesFrostMap && riscv_pkg::DdrLimit <= 64'h2_0000_0000)
      cap_region_denied = cached_only && !(|addr[32:31]);
    else if (riscv_pkg::PmaUncachedBase <= riscv_pkg::PmaUncachedLimit &&
        riscv_pkg::PmaUncachedLimit <= riscv_pkg::DdrBase)
      cap_region_denied = cached_only && (addr < riscv_pkg::DdrBase);
    else cap_region_denied = cached_only && !riscv_pkg::pma_cap_atomic_ok(addr);
  endfunction
  wire cap_cached_only = s1_q.atomic && s1_y.cap;
  assign tlb_y_local  = cap_region_denied(tlb_pa, cap_cached_only);
  assign s1c_y_local  = cap_region_denied(s1c_pa, cap_cached_only);
  assign walk_y_local = cap_region_denied(walk_pa, cap_cached_only);
`else
  assign tlb_y_local  = 1'b0;
  assign s1c_y_local  = 1'b0;
  assign walk_y_local = 1'b0;
`endif
  // RVY: the CHERI cause of a DFAULT_PAGE leaf result.
  riscv_pkg::ypte_fault_e tlb_y_fault, s1c_y_fault, walk_y_fault;
`ifdef FROST_RVY
  // The S1 cache's verdict without the capability rules.
  riscv_pkg::data_fault_kind_e s1c_base_fault;
  assign s1c_base_fault = riscv_pkg::data_fault_kind_e'(
      s1c_way_hit[0] ? s1c_way_fault[0] : s1c_way_fault[1]
  );
  always_comb begin
    tlb_fault   = riscv_pkg::DFAULT_NONE;
    tlb_y_fault = riscv_pkg::YPTE_FAULT_NONE;
    if (tlb_y_store) begin
      tlb_fault   = riscv_pkg::DFAULT_PAGE;
      tlb_y_fault = riscv_pkg::YPTE_FAULT_STORE;
    end else if (!tlb_perm_ok[0]) begin
      tlb_fault = riscv_pkg::DFAULT_PAGE;
    end else if (tlb_hi_nonzero[0] || tlb_y_local ||
                 !(tlb_atomic_page[0] || (tlb_device_page[0] && !`DMMU_NO_DEVICE))) begin
      tlb_fault = riscv_pkg::DFAULT_ACCESS;
    end else if (tlb_y_load) begin
      tlb_fault   = riscv_pkg::DFAULT_PAGE;
      tlb_y_fault = riscv_pkg::YPTE_FAULT_LOAD;
    end

    s1c_fault   = s1c_base_fault;
    s1c_y_fault = riscv_pkg::YPTE_FAULT_NONE;
    if (s1c_y_store) begin
      s1c_fault   = riscv_pkg::DFAULT_PAGE;
      s1c_y_fault = riscv_pkg::YPTE_FAULT_STORE;
    end else if ((s1c_base_fault == riscv_pkg::DFAULT_NONE) && s1c_y_local) begin
      s1c_fault = riscv_pkg::DFAULT_ACCESS;
    end else if ((s1c_base_fault == riscv_pkg::DFAULT_NONE) && s1c_y_load) begin
      s1c_fault   = riscv_pkg::DFAULT_PAGE;
      s1c_y_fault = riscv_pkg::YPTE_FAULT_LOAD;
    end

    walk_fault   = i_walk_resp.fault_kind;
    walk_y_fault = riscv_pkg::YPTE_FAULT_NONE;
    if (walk_y_store) begin
      walk_fault   = riscv_pkg::DFAULT_PAGE;
      walk_y_fault = riscv_pkg::YPTE_FAULT_STORE;
    end else if (walk_leaf) begin
      if (!leaf_perm_ok(
              i_walk_resp.perm_r,
              i_walk_resp.perm_w,
              i_walk_resp.perm_x,
              i_walk_resp.perm_u,
              i_walk_resp.perm_d
          )) begin
        walk_fault = riscv_pkg::DFAULT_PAGE;
      end else if (walk_hi_nonzero || walk_y_local || !leaf_pma_ok(
              walk_atomic_page, walk_device_page
          )) begin
        walk_fault = riscv_pkg::DFAULT_ACCESS;
      end else if (walk_y_load && (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE)) begin
        walk_fault   = riscv_pkg::DFAULT_PAGE;
        walk_y_fault = riscv_pkg::YPTE_FAULT_LOAD;
      end
    end
  end
`else
  assign s1c_fault = riscv_pkg::data_fault_kind_e'(
      s1c_way_hit[0] ? s1c_way_fault[0] : s1c_way_fault[1]
  );
  always_comb begin
    tlb_fault = riscv_pkg::DFAULT_NONE;
    if (!tlb_perm_ok[0]) begin
      tlb_fault = riscv_pkg::DFAULT_PAGE;
    end else if (tlb_hi_nonzero[0] ||
                 !(tlb_atomic_page[0] || (tlb_device_page[0] && !s1_q.atomic))) begin
      tlb_fault = riscv_pkg::DFAULT_ACCESS;
    end

    walk_fault = i_walk_resp.fault_kind;
    if (((i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) ||
        ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) &&
         (i_walk_resp.pbmt != riscv_pkg::PbmtPma)))) begin
      if (!leaf_perm_ok(
              i_walk_resp.perm_r,
              i_walk_resp.perm_w,
              i_walk_resp.perm_x,
              i_walk_resp.perm_u,
              i_walk_resp.perm_d
          )) begin
        walk_fault = riscv_pkg::DFAULT_PAGE;
      end else if (walk_hi_nonzero || !leaf_pma_ok(walk_atomic_page, walk_device_page)) begin
        walk_fault = riscv_pkg::DFAULT_ACCESS;
      end
    end
  end
  assign tlb_y_fault  = riscv_pkg::YPTE_FAULT_NONE;
  assign s1c_y_fault  = riscv_pkg::YPTE_FAULT_NONE;
  assign walk_y_fault = riscv_pkg::YPTE_FAULT_NONE;
`endif

  // RVY: a clean capability access through a page that clears loaded tags.
  logic tlb_y_clear, s1c_y_clear, walk_y_clear;
  if (riscv_pkg::RVY) begin : gen_rvy_clear
    assign tlb_y_clear = s1_y.cap && tlb_clean_hit[0] && !tlb_y_store && !tlb_y_local &&
        !tlb_y_load && tlb_load_clear;
    assign s1c_y_clear = s1_y.cap && (s1c_fault == riscv_pkg::DFAULT_NONE) &&
        riscv_pkg::ypte_load_clear(
        s1c_rvy, i_yrge, s1c_tag_mem
    );
    assign walk_y_clear = s1_y.cap && (walk_fault == riscv_pkg::DFAULT_NONE) &&
        riscv_pkg::ypte_load_clear(
        i_walk_resp_rvy.rvy, i_yrge, walk_tag_mem
    );
  end else begin : gen_no_rvy_clear
    assign tlb_y_clear  = 1'b0;
    assign s1c_y_clear  = 1'b0;
    assign walk_y_clear = 1'b0;
  end

  logic [riscv_pkg::XLEN-1:0] tlb_resolve_addr, s1c_resolve_addr, walk_resolve_addr;
  assign tlb_resolve_addr  = (tlb_fault == riscv_pkg::DFAULT_NONE) ? tlb_pa : s1_q.va;
  assign s1c_resolve_addr  = (s1c_fault == riscv_pkg::DFAULT_NONE) ? s1c_pa : s1_q.va;
  assign walk_resolve_addr = (walk_fault == riscv_pkg::DFAULT_NONE) ? walk_pa : s1_q.va;

  // MMIO requires a fault-free device-page leaf and a non-atomic operation.
  // Compute each candidate before selecting TLB, S1 cache, or walk response.
  (* keep = "true" *) logic tlb_is_mmio, walk_is_mmio;
  logic s1c_is_mmio;
  assign tlb_is_mmio = tlb_perm_ok[0] && !tlb_hi_nonzero[0] && !`DMMU_NO_DEVICE &&
                       tlb_device_page[0];
  assign s1c_is_mmio = s1c_way_hit[0] ? s1c_way_mmio[0] : s1c_way_mmio[1];
  assign walk_is_mmio = (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) && leaf_perm_ok(
      i_walk_resp.perm_r,
      i_walk_resp.perm_w,
      i_walk_resp.perm_x,
      i_walk_resp.perm_u,
      i_walk_resp.perm_d
  ) && !walk_hi_nonzero && !`DMMU_NO_DEVICE && walk_device_page;
  logic resolve_is_mmio;

  // Resolution select, in architectural priority order:
  //   1. A non-canonical VA: page fault, no walk.
  //   2. A DTLB hit (or an S1 4 KiB cache hit on a DTLB miss): the permission
  //      check with the current SUM, MXR, and effective privilege, then the
  //      PMA check on the PA, where a leaf outside the map is an access fault,
  //      and so is an AMO, LR, or SC onto the device quadrant. Loads need R,
  //      or X with MXR. Stores, SC, and AMOs need W and D (Svade: a store to
  //      a D=0 page is a page fault). A U page accessed from S needs SUM, and
  //      an S page accessed from U faults.
  //   3. A walk response for S1's VPN, matched by the VPN echo because the op
  //      that asked may have been flushed and replaced. A leaf goes
  //      through the same checks; a fault-free walk installs in the DTLB (and
  //      level-0 leaves also install in the S1 cache). A no-alias NC/IO leaf
  //      checks permissions before its PMA refusal. Other refused walks
  //      resolve as their faults. Every refusal needs S1's own accepted
  //      request (walk_resp_for_s1).
  //   4. Only an otherwise permitted access can trap for misalignment.
  //      Keep the VA for the trap or the head's misaligned-access assist.
  // Otherwise the op waits in S1 and asks for a walk (o_walk_req_valid).
  // RVY: the DTLB's and the S1 cache's clean verdicts know a capability-width
  // access by its device refusal; the two capability faults of the entry's
  // field refuse it here. Macros, not signals or functions, so that without
  // RVY the design reads the verdicts themselves (the RVY-off build is
  // unchanged).
`ifdef FROST_RVY
  `define DMMU_TLB_CLEAN0 (tlb_clean_hit[0] && !tlb_y_store && !tlb_y_local && !tlb_y_load)
  `define DMMU_S1C_CLEAN (s1c_clean && !s1c_y_store && !s1c_y_local && !s1c_y_load)
`else
  `define DMMU_TLB_CLEAN0 tlb_clean_hit[0]
  `define DMMU_S1C_CLEAN s1c_clean
`endif
  logic clean_without_tlb, clean_translation;
  // With RVY an S1-cache leaf with a CHERI fault is not clean, so that, as
  // every translation fault does, it takes priority over misalignment.
  assign clean_without_tlb = s1c_hit ? `DMMU_S1C_CLEAN :
      (walk_resp_for_s1 && walk_fault == riscv_pkg::DFAULT_NONE);
  assign clean_translation = !s1_invalid &&
      (tlb_hit[0] ? tlb_fault == riscv_pkg::DFAULT_NONE : clean_without_tlb);

  logic resolve_now;
  riscv_pkg::data_fault_kind_e resolve_fault;
  logic [riscv_pkg::XLEN-1:0] resolve_addr;
  // RVY: the leaf's CHERI cause and tag-clear request, selected with the leaf.
  // The complete decisions are references for the S2 split below.
  riscv_pkg::ypte_fault_e resolve_y_fault;
  logic resolve_y_clear;
  if (riscv_pkg::RVY) begin : gen_rvy_resolve
    always_comb begin
      resolve_y_fault = riscv_pkg::YPTE_FAULT_NONE;
      resolve_y_clear = 1'b0;
      // A capability cause already implies a translation fault, so
      // misalignment cannot mask it. A tag clear requires a clean leaf
      // and is suppressed on misalignment.
      if (s1_valid_q && !s1_invalid) begin
        if (tlb_hit[0]) begin
          resolve_y_fault = tlb_y_fault;
          resolve_y_clear = tlb_y_clear && !(i_trap_misaligned && s1_misaligned);
        end else if (s1c_hit) begin
          resolve_y_fault = s1c_y_fault;
          resolve_y_clear = s1c_y_clear && !(i_trap_misaligned && s1_misaligned);
        end else if (walk_resp_for_s1) begin
          resolve_y_fault = walk_y_fault;
          resolve_y_clear = walk_y_clear && !(i_trap_misaligned && s1_misaligned);
        end
      end
    end
  end else begin : gen_no_rvy_resolve
    assign resolve_y_fault = riscv_pkg::YPTE_FAULT_NONE;
    assign resolve_y_clear = 1'b0;
  end
  always_comb begin
    resolve_now = 1'b0;
    resolve_fault = riscv_pkg::DFAULT_NONE;
    resolve_addr = s1_q.va;
    resolve_is_mmio = riscv_pkg::pma_device_quadrant(s1_q.va);
    if (s1_valid_q) begin
      if (clean_translation && i_trap_misaligned && s1_misaligned) begin
        resolve_now = 1'b1;
        resolve_fault = riscv_pkg::DFAULT_MISALIGN;
        resolve_is_mmio = 1'b0;
      end else if (s1_invalid) begin
        resolve_now = 1'b1;
        resolve_fault = riscv_pkg::DFAULT_PAGE;
        resolve_is_mmio = 1'b0;
      end else if (tlb_hit[0]) begin
        resolve_now = 1'b1;
        resolve_fault = tlb_fault;
        resolve_addr = tlb_resolve_addr;
        resolve_is_mmio = tlb_is_mmio;
      end else if (s1c_hit) begin
        resolve_now = 1'b1;
        resolve_fault = s1c_fault;
        resolve_addr = s1c_resolve_addr;
        resolve_is_mmio = s1c_is_mmio;
      end else if (walk_resp_for_s1) begin
        resolve_now = 1'b1;
        resolve_fault = walk_fault;
        resolve_addr = walk_resolve_addr;
        resolve_is_mmio = walk_is_mmio;
      end
    end
  end

  // Return PA only for a fault-free TLB, S1 cache, or walk result; otherwise
  // retain VA for xtval. Store VA, PPN, and the select separately in S2, for
  // timing.
  logic resolve_pa;
  logic [PpnBits-1:0] resolve_ppn;
  assign resolve_pa  = s1_valid_q && clean_translation && !(i_trap_misaligned && s1_misaligned);
  assign resolve_ppn = tlb_hit[0] ? tlb_ppn[0] : (s1c_hit ? s1c_ppn : walk_ppn);

  // ---------------------------------------------------------------------------
  // Pipe advance
  // ---------------------------------------------------------------------------
  // While S1 holds an unresolved op, one more op may issue into the S0 skid
  // behind it. On a run of hits S1 hands its op to S2 every cycle and new ops
  // load S1 directly, with the skid empty. The two S1 cache way hits join
  // s1_move and s1_can_load directly in their final gates.
  (* keep = "true" *)logic s1_live;
  (* keep = "true" *)logic s1_move_no_s1c;
  (* keep = "true" *)logic s1_can_load_early;
  assign s1_live = s1_valid_q && !s1_killed;
  assign s1_move_no_s1c = s1_live && (s1_known_fault || tlb_hit[0] || walk_resp_for_s1);
  assign s1_can_load_early = !s1_live || s1_known_fault || walk_resp_for_s1;

  logic s1_resolved, s1_move;
  assign s1_resolved = s1_valid_q && resolve_now;
  assign s1_move = s1_move_no_s1c || (s1_live && (s1c_way_hit_ctl[0] || s1c_way_hit_ctl[1]));

  logic s1_can_load;
  assign s1_can_load = s1_can_load_early || tlb_hit[0] || s1c_way_hit_ctl[0] || s1c_way_hit_ctl[1];

  // ---------------------------------------------------------------------------
  // Match the issue operands against the resident DTLB entries.
  // ---------------------------------------------------------------------------
  logic [Entries-1:0] entry_valid, entry_high, entry_load_ok, entry_store_ok;
  logic [Entries-1:0] entry_device, entry_pbmt_io, entry_atomic, entry_whole;
  logic [Entries-1:0][riscv_pkg::Sv39VpnBits-1:0] entry_vpn;
  logic [Entries-1:0][1:0] entry_level;
  logic [Entries-1:0][PpnBits-1:0] entry_ppn;
  logic tlb_install;
  // An S1 cache hit queued to refill the DTLB this cycle (see the refill
  // below the S1 cache fill).
  logic s1c_refill_valid_q;

  // Live incoming op qualification for bypass
  logic iss_misaligned;
  always_comb begin
    unique case (iss_in.size)
      riscv_pkg::MEM_SIZE_HALF:   iss_misaligned = iss_in.va[0];
      riscv_pkg::MEM_SIZE_WORD:   iss_misaligned = |iss_in.va[1:0];
      riscv_pkg::MEM_SIZE_DOUBLE: iss_misaligned = |iss_in.va[2:0];
      default:                    iss_misaligned = 1'b0;  // byte
    endcase
  end

  // An all-zero high sum requires the incoming carry at every bit
  // to match the operand XOR. Its outgoing carry is the operand OR.
  // For all ones the incoming carry is the opposite of the XOR and
  // the outgoing carry is the AND. Bit 38 selects the required sign.
  wire [24:0] high_xor = i_iss_base[63:39] ^ i_iss_offset[63:39];
  wire high_zero = high_xor == (i_iss_base[62:38] | i_iss_offset[62:38]);
  wire high_one = ~high_xor == (i_iss_base[62:38] & i_iss_offset[62:38]);
  wire issue_canonical = iss_in.va[38] ? high_one : high_zero;

  // For an expected sum bit T, its carry-in must be A ^ B ^ T and its
  // carry-out is (A & B) | ((A ^ B) & ~T). Compare adjacent carries in
  // parallel for bits 8:1 of each nine-bit VPN field, and check bit 0 directly
  // against the base-plus-offset sum bit iss_in.va[Bit].
  logic [38:0] issue_propagate, issue_generate;
  assign issue_propagate = i_iss_base[38:0] ^ i_iss_offset[38:0];
  assign issue_generate  = i_iss_base[38:0] & i_iss_offset[38:0];

  logic [Entries-1:0] issue_match, entry_clean, mega_or_giga, giga;
  logic [Entries-1:0][PpnBits-1:0] entry_eff_ppn;
  for (genvar e = 0; e < Entries; e++) begin : gen_issue_match
    logic [2:0] field_eq;
    for (genvar f = 0; f < 3; f++) begin : gen_field
      localparam int unsigned Bit = 12 + 9 * f;
      wire [8:0] tag = entry_vpn[e][9*f+:9];
      wire [7:0] carry_in_hi = issue_propagate[Bit+1+:8] ^ tag[8:1];
      wire [7:0] carry_out_lo = issue_generate[Bit+:8] | (issue_propagate[Bit+:8] & ~tag[7:0]);
      assign field_eq[f] = (carry_in_hi == carry_out_lo) && (iss_in.va[Bit] == tag[0]);
    end
    assign giga[e] = entry_level[e] == 2'd2;
    assign mega_or_giga[e] = giga[e] || entry_level[e] == 2'd1;
    assign issue_match[e] = entry_valid[e] && field_eq[2] &&
        (giga[e] || field_eq[1]) && (mega_or_giga[e] || field_eq[0]);
    assign entry_clean[e] = entry_whole[e] && !entry_high[e] &&
        (iss_in.store_perms ? entry_store_ok[e] : entry_load_ok[e]) &&
        (entry_atomic[e] || (entry_device[e] && !iss_in.atomic));
    assign entry_eff_ppn[e] = {
      entry_ppn[e][PpnBits-1:18],
      giga[e] ? iss_in.va[29:21] : entry_ppn[e][17:9],
      mega_or_giga[e] ? iss_in.va[20:12] : entry_ppn[e][8:0]
    };
  end
  // Select the lowest-index matching entry through pairs, three-pair groups,
  // and the final group choice. Clean and device verdicts use the whole tree;
  // S2 captures the PPN groups before their final choice.
  (* keep = "true" *) logic iss_bypass_clean_hit;
  (* keep = "true" *) logic iss_bypass_device_hit;
  logic [PpnBits-1:0] bypass_ppn;
  logic [3*PpnBits-1:0] bypass_ppn_group;
  logic [2:0] bypass_ppn_select;
  logic [2:0] bypass_pbmt_io_group;
  if (Entries == 16) begin : gen_bypass_tree_16
    (* keep = "true" *) logic [7:0] p_any;
    (* keep = "true" *) logic [7:0] p_clean;
    (* keep = "true" *) logic [7:0] p_dev;
    (* keep = "true" *) logic [7:0] p_io;
    (* keep = "true" *) logic [8*PpnBits-1:0] p_ppn;
    for (genvar p = 0; p < 8; p++) begin : gen_pair
      assign p_any[p] = issue_match[2*p] || issue_match[2*p+1];
`ifdef FROST_XILINX_PRIMS
      // The late VPN matches also select PPN and IO payloads. Keep the
      // permissions independent of those matches until a single LUT per
      // verdict. The even entry wins even when its permission is false.
      // I0 ? I1 : (I2 && I3).
      (* dont_touch = "true" *)
      LUT4 #(
          .INIT(16'hD888)
      ) u_pair_clean (
          .I0(issue_match[2*p]),
          .I1(entry_clean[2*p]),
          .I2(issue_match[2*p+1]),
          .I3(entry_clean[2*p+1]),
          .O (p_clean[p])
      );
      (* dont_touch = "true" *)
      LUT4 #(
          .INIT(16'hD888)
      ) u_pair_device (
          .I0(issue_match[2*p]),
          .I1(entry_device[2*p]),
          .I2(issue_match[2*p+1]),
          .I3(entry_device[2*p+1]),
          .O (p_dev[p])
      );
`else
      assign p_clean[p] = issue_match[2*p] ? entry_clean[2*p] :
          (issue_match[2*p+1] && entry_clean[2*p+1]);
      assign p_dev[p] = issue_match[2*p] ? entry_device[2*p] :
          (issue_match[2*p+1] && entry_device[2*p+1]);
`endif
      assign p_io[p] = issue_match[2*p] ? entry_pbmt_io[2*p] : entry_pbmt_io[2*p+1];
      assign p_ppn[p*PpnBits+:PpnBits] =
          issue_match[2*p] ? entry_eff_ppn[2*p] : entry_eff_ppn[2*p+1];
    end
    (* keep = "true" *) logic [1:0] grp_any;
    (* keep = "true" *) logic [2:0] grp_clean;
    (* keep = "true" *) logic [2:0] grp_dev;
    (* keep = "true" *) logic [3*PpnBits-1:0] grp_ppn;
    assign grp_any[0] = |issue_match[5:0];
    assign grp_any[1] = |issue_match[11:6];
    assign grp_clean[0] = p_any[0] ? p_clean[0] : (p_any[1] ? p_clean[1] : p_clean[2]);
    assign grp_clean[1] = p_any[3] ? p_clean[3] : (p_any[4] ? p_clean[4] : p_clean[5]);
    assign grp_clean[2] = p_any[6] ? p_clean[6] : p_clean[7];
    assign grp_dev[0] = p_any[0] ? p_dev[0] : (p_any[1] ? p_dev[1] : p_dev[2]);
    assign grp_dev[1] = p_any[3] ? p_dev[3] : (p_any[4] ? p_dev[4] : p_dev[5]);
    assign grp_dev[2] = p_any[6] ? p_dev[6] : p_dev[7];
    assign grp_ppn[0*PpnBits+:PpnBits] = p_any[0] ? p_ppn[0*PpnBits+:PpnBits] :
        (p_any[1] ? p_ppn[1*PpnBits+:PpnBits] : p_ppn[2*PpnBits+:PpnBits]);
    assign grp_ppn[1*PpnBits+:PpnBits] = p_any[3] ? p_ppn[3*PpnBits+:PpnBits] :
        (p_any[4] ? p_ppn[4*PpnBits+:PpnBits] : p_ppn[5*PpnBits+:PpnBits]);
    assign grp_ppn[2*PpnBits+:PpnBits] =
        p_any[6] ? p_ppn[6*PpnBits+:PpnBits] : p_ppn[7*PpnBits+:PpnBits];
    assign iss_bypass_clean_hit = grp_any[0] ? grp_clean[0] :
        (grp_any[1] ? grp_clean[1] : grp_clean[2]);
    assign iss_bypass_device_hit = grp_any[0] ? grp_dev[0] : (grp_any[1] ? grp_dev[1] : grp_dev[2]);
    assign bypass_ppn = grp_any[0] ? grp_ppn[0*PpnBits+:PpnBits] :
        (grp_any[1] ? grp_ppn[1*PpnBits+:PpnBits] : grp_ppn[2*PpnBits+:PpnBits]);
    assign bypass_ppn_group = grp_ppn;
    assign bypass_pbmt_io_group[0] = p_any[0] ? p_io[0] : (p_any[1] ? p_io[1] : p_io[2]);
    assign bypass_pbmt_io_group[1] = p_any[3] ? p_io[3] : (p_any[4] ? p_io[4] : p_io[5]);
    assign bypass_pbmt_io_group[2] = p_any[6] ? p_io[6] : p_io[7];
    // The final group owns the default PPN even when no entry matches.
    assign bypass_ppn_select = {!(grp_any[0] || grp_any[1]), !grp_any[0] && grp_any[1], grp_any[0]};
  end else begin : gen_bypass_tree_generic
    logic [Entries-1:0] issue_winner;
    logic [PpnBits-1:0] selected_ppn;
    for (genvar e = 0; e < Entries; e++) begin : gen_winner
      // A lower-index mixed or faulting leaf still owns an overlapping hit.
      assign issue_winner[e] = issue_match[e] && !(|(issue_match & ((Entries'(1) << e) - 1'b1)));
    end
    always_comb begin
      selected_ppn = '0;
      for (int e = 0; e < Entries; e++)
      selected_ppn |= {PpnBits{issue_winner[e]}} & entry_eff_ppn[e];
    end
    assign bypass_ppn = selected_ppn;
    assign bypass_ppn_group = {{(2 * PpnBits) {1'b0}}, selected_ppn};
    assign bypass_ppn_select = 3'b001;
    assign bypass_pbmt_io_group = {2'b0, |(issue_winner & entry_pbmt_io)};
    assign iss_bypass_clean_hit = |(issue_winner & entry_clean);
    assign iss_bypass_device_hit = |(issue_winner & entry_device);
  end
  (* keep = "true" *) logic iss_bypass_qual;
  // A fill, from a walk or an S1 cache refill, may evict the winner or
  // install a higher-priority overlapping leaf. Issue goes through S1 on that
  // edge and sees the installed state.
  assign iss_bypass_qual = i_iss_valid && i_active && !i_flush_all && !iss_killed &&
      !i_tlb_invalidate && !i_tlb_flush.en && !tlb_install && !s1c_refill_valid_q &&
      !s0_valid_q && (!s1_valid_q || s1_killed) &&
      !(i_trap_misaligned && iss_misaligned) && issue_canonical;
  logic bypass_mmio, iss_can_bypass;
  assign bypass_mmio = !iss_in.atomic && iss_bypass_device_hit;
  // S1 applies the leaf's capability field and takes any pending bounds
  // answer. A refused access must also go through S1 to report its
  // fault. Check these three restrictions independently of the address.
`ifdef FROST_RVY
  logic iss_bypass_allowed;
  assign iss_bypass_allowed = !i_iss_cheri && !iss_y.cap && !i_iss_range_pending;
  assign iss_can_bypass = iss_bypass_qual && iss_bypass_clean_hit && iss_bypass_allowed;
`else
  assign iss_can_bypass = iss_bypass_qual && iss_bypass_clean_hit;
`endif

  // Compute S1's next valid bit without bypass separately so the late
  // bypass-clean verdict clears s1_valid_q in one final gate.
  (* keep = "true" *) logic s1_valid_no_bypass;
  assign s1_valid_no_bypass = s1_can_load ?
      ((s0_valid_q && !s0_killed) ? 1'b1 : (i_iss_valid && i_active && !iss_killed)) :
      (s1_valid_q && !s1_killed);

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      s0_valid_q <= 1'b0;
      s1_valid_q <= 1'b0;
      s1_walk_asked_q <= 1'b0;
    end else begin
`ifdef FROST_RVY
      // An op refused the bypass stays in S1.
      s1_valid_q <= s1_valid_no_bypass &&
          !(iss_bypass_qual && iss_bypass_clean_hit && iss_bypass_allowed);
`else
      s1_valid_q <= s1_valid_no_bypass && !(iss_bypass_qual && iss_bypass_clean_hit);
`endif
      // S1 loads from the skid first, else from a live issue fire.
      if (s1_can_load) begin
        s0_valid_q <= 1'b0;
        s1_walk_asked_q <= 1'b0;
      end else begin
        // S1 held (unresolved): one op may slip in behind it. s0_q already
        // holds it (see below).
        if (i_iss_valid && i_active && !s0_valid_q && !iss_killed) begin
          s0_valid_q <= 1'b1;
        end else if (s0_killed) begin
          s0_valid_q <= 1'b0;
        end
        if (s1_killed) begin
          s1_walk_asked_q <= 1'b0;
        end else if (o_walk_req_valid && i_walk_req_ready) begin
          s1_walk_asked_q <= 1'b1;
        end
      end
    end
  end

  // S1's payload loads on every edge where S1 can load: the skid's op, else
  // the issue's, including one that bypasses to S2 and leaves S1 empty.
  // Every use of the payload is qualified by s1_valid_q, or for the walk VPN
  // by the walk request, so only s1_valid_q waits on the bypass verdict.
  // The issue VA is the base-plus-offset sum. The
  // skid choice selects in one LUT per bit after the full sum, and the
  // primitive keeps the choice and the load enable out of the adder's
  // operands, where they would run the whole carry chain.
  logic s1_take_s0;
  assign s1_take_s0 = s0_valid_q && !s0_killed;
  logic [riscv_pkg::XLEN-1:0] s1_load_va;
  for (genvar b = 0; b < riscv_pkg::XLEN; b++) begin : gen_s1_load_va
`ifdef FROST_XILINX_PRIMS
    // I0 ? I2 : I1.
    (* dont_touch = "true" *)
    LUT3 #(
        .INIT(8'hE4)
    ) u_s1_load_va (
        .I0(s1_take_s0),
        .I1(iss_in.va[b]),
        .I2(s0_q.va[b]),
        .O (s1_load_va[b])
    );
`else
    assign s1_load_va[b] = s1_take_s0 ? s0_q.va[b] : iss_in.va[b];
`endif
  end
  iss_payload_t s1_load;
  always_comb begin
    s1_load = s1_take_s0 ? s0_q : iss_in;
    s1_load.va = s1_load_va;
  end
  always_ff @(posedge i_clk) begin
    if (s1_can_load) s1_q <= s1_load;
  end

  // Sample issue while the skid is empty, then hold it while s0_valid_q is
  // set. Only valid skid data is consumed.
  always_ff @(posedge i_clk) begin
    if (!s0_valid_q) s0_q <= iss_in;
  end

  // RVY: the op's capability bits take the same two registers on the same
  // enables.
  if (riscv_pkg::RVY) begin : gen_rvy_payload
    iss_y_t s0_y_q, s1_y_q;
    always_ff @(posedge i_clk) begin
      if (s1_can_load) s1_y_q <= s1_take_s0 ? s0_y_q : iss_y;
      if (!s0_valid_q) s0_y_q <= iss_y;
    end
    assign s1_y = s1_y_q;
  end else begin : gen_no_rvy_payload
    assign s1_y = '0;
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
  // Reference payload loaded only when an op slips in behind a held S1. Both
  // hold the same op whenever the skid is valid.
  iss_payload_t s0_ref_q;
  always_ff @(posedge i_clk) begin
    if (i_rst_n && !i_flush_all && !s1_can_load && i_iss_valid && i_active && !s0_valid_q &&
        !iss_killed)
      s0_ref_q <= iss_in;
    if (reset_seen_q && i_rst_n && s0_valid_q) begin
      p_s0_payload_matches_slip_in : assert (s0_q == s0_ref_q);
    end
  end
`endif

  // The registered skid-valid bit stalls MEM_RS issue.
  assign o_stall = s0_valid_q;

  // ---------------------------------------------------------------------------
  // S2 registers the resolution. Every consumer pulse fires from here.
  // ---------------------------------------------------------------------------
  logic s2_valid_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] s2_tag_q;
  logic [riscv_pkg::XLEN-1:0] s2_va_q;
  logic [PpnBits-1:0] s2_ppn_q;
  logic [3*PpnBits-1:0] s2_ppn_group_q;
  logic [PpnBits-1:0] s2_resolve_ppn_q;
  logic [3:0] s2_ppn_select_q;
  logic s2_pa_q;
  logic s2_is_mmio_q;
  riscv_pkg::data_fault_kind_e s2_fault_q;
  logic s2_needs_sq_q, s2_is_sc_q, s2_is_cmo_q;
  logic [riscv_pkg::XLEN-1:0] s2_store_data_q, s2_amo_rs2_q;

  // Compute S2's next MMIO bit with the late lookups selected last, for
  // timing. The bit without a DTLB or S1 cache hit and each way's verdict
  // are prepared first, the S1 cache way hits choose among them, and a DTLB
  // hit overrides. A noncanonical or misaligned op resolves non-MMIO, a
  // matching walk response with its verdict, and S2 holds the bit when no
  // operation resolves. The bounds answer arrives after all of them: select
  // as if it granted the access, then let a refusal clear the bit.
  logic s2_mmio_live, s2_mmio_ok, s2_mmio_ok_nonatomic;
  assign s2_mmio_live = s1_valid_q && !s1_known_fault;
  assign s2_mmio_ok = s2_mmio_live && !(i_trap_misaligned && s1_misaligned);
  assign s2_mmio_ok_nonatomic = s2_mmio_ok && !`DMMU_NO_DEVICE;
  (* keep = "true" *) logic s2_mmio_miss;
  (* keep = "true" *) logic [S1cWays-1:0] s2_mmio_way;
  (* keep = "true" *) logic s2_mmio_s1c;
  (* keep = "true" *) logic s2_mmio_granted;
  logic s2_mmio_next;
  assign s2_mmio_miss = (s1_valid_q && s1_known_fault) ? 1'b0 :
      (s2_mmio_live && walk_resp_for_s1) ? (s2_mmio_ok && walk_is_mmio) : s2_is_mmio_q;
  for (genvar w = 0; w < S1cWays; w++) begin : gen_s2_mmio_way
    // Keep the walk and hold decision out of both way verdicts.
    assign s2_mmio_way[w] = s2_mmio_ok_nonatomic && s1c_way_perm_ok[w] &&
        !s1c_way_hi[w] && s1c_way_device[w];
  end
  // A stale hit with no live lookup still takes the miss result.
  assign s2_mmio_s1c = !s2_mmio_live ? s2_mmio_miss :
      (s1c_way_hit_ctl[0] ? s2_mmio_way[0] :
      (s1c_way_hit_ctl[1] ? s2_mmio_way[1] : s2_mmio_miss));
  assign s2_mmio_granted = (s2_mmio_live && tlb_hit[0]) ? (s2_mmio_ok && tlb_is_mmio) : s2_mmio_s1c;
  assign s2_mmio_next = s2_mmio_granted && !(s1_valid_q && s1_refused_now);

  // The TLB verdicts (hit, permission, high PPN, atomic and device page)
  // arrive together after VPN matching and winner selection. The fault
  // without the TLB leaf and the condition that applies the leaf are
  // prepared first, and the leaf, a function of those verdicts alone, is
  // applied last.
  (* keep = "true" *) logic s2_leaf_applies;
  (* keep = "true" *) riscv_pkg::data_fault_kind_e s2_fault_without_leaf;
  riscv_pkg::data_fault_kind_e s2_leaf_fault;
  logic [1:0] s2_fault_next;
`ifdef FROST_RVY
  // Decide the fault of each possible S1 cache hit alongside the walk
  // result. The capability tests describe the selected way. Only that
  // way's answer is used. A store refusal wins over a physical refusal,
  // a stale generation loses to it, and misalignment applies last.
  wire trap_misalign = i_trap_misaligned && s1_misaligned;
  (* keep = "true" *) logic [S1cWays-1:0][1:0] s2_fault_way;
  for (genvar w = 0; w < S1cWays; w++) begin : gen_s2_fault_way
    assign s2_fault_way[w] =
        (s1c_y_store || !s1c_way_perm_ok[w]) ? riscv_pkg::DFAULT_PAGE :
        (!s1c_way_clean[w] || s1c_y_local) ? riscv_pkg::DFAULT_ACCESS :
        s1c_y_load ? riscv_pkg::DFAULT_PAGE :
        trap_misalign ? riscv_pkg::DFAULT_MISALIGN : riscv_pkg::DFAULT_NONE;
  end
  (* keep = "true" *) riscv_pkg::data_fault_kind_e s2_fault_miss;
`endif
  always_comb begin
`ifdef FROST_RVY
    s2_fault_miss = riscv_pkg::DFAULT_NONE;
    if (s1_valid_q && s1_invalid) s2_fault_miss = riscv_pkg::DFAULT_PAGE;
    else if (s1_valid_q && walk_resp_for_s1)
      s2_fault_miss = (trap_misalign && walk_fault == riscv_pkg::DFAULT_NONE) ?
          riscv_pkg::DFAULT_MISALIGN : walk_fault;
    s2_fault_without_leaf = s2_fault_miss;
    if (s1_valid_q && !s1_invalid) begin
      if (s1c_way_hit[0]) s2_fault_without_leaf = riscv_pkg::data_fault_kind_e'(s2_fault_way[0]);
      else if (s1c_way_hit[1])
        s2_fault_without_leaf = riscv_pkg::data_fault_kind_e'(s2_fault_way[1]);
    end
`else
    s2_fault_without_leaf = riscv_pkg::DFAULT_NONE;
    if (s1_valid_q) begin
      if (!s1_invalid && clean_without_tlb && i_trap_misaligned && s1_misaligned)
        s2_fault_without_leaf = riscv_pkg::DFAULT_MISALIGN;
      else if (s1_invalid) s2_fault_without_leaf = riscv_pkg::DFAULT_PAGE;
      else if (s1c_hit) s2_fault_without_leaf = s1c_fault;
      else if (walk_resp_for_s1) s2_fault_without_leaf = walk_fault;
    end
`endif
    s2_leaf_fault = (i_trap_misaligned && s1_misaligned) ?
        riscv_pkg::DFAULT_MISALIGN : riscv_pkg::DFAULT_NONE;
`ifdef FROST_RVY
    if (tlb_y_store) s2_leaf_fault = riscv_pkg::DFAULT_PAGE;
    else if (!tlb_perm_ok[0]) s2_leaf_fault = riscv_pkg::DFAULT_PAGE;
    else if (tlb_hi_nonzero[0] || tlb_y_local ||
             !(tlb_atomic_page[0] || (tlb_device_page[0] && !s1_no_device)))
      s2_leaf_fault = riscv_pkg::DFAULT_ACCESS;
    else if (tlb_y_load) s2_leaf_fault = riscv_pkg::DFAULT_PAGE;
`else
    if (!tlb_perm_ok[0]) s2_leaf_fault = riscv_pkg::DFAULT_PAGE;
    else if (tlb_hi_nonzero[0] || !(tlb_atomic_page[0] || (tlb_device_page[0] && !s1_q.atomic)))
      s2_leaf_fault = riscv_pkg::DFAULT_ACCESS;
`endif
  end
  // A misaligned hit participates in fault selection but cannot replace
  // the faulting VA with a PA or start a speculative DTLB refill.
  assign s2_leaf_applies = s1_valid_q && !(i_trap_misaligned && s1_misaligned) && !s1_invalid;
  assign s2_fault_next = s1_valid_q && !s1_invalid && tlb_hit[0] ?
      s2_leaf_fault : s2_fault_without_leaf;

  // The DTLB and S1 cache each compute clean data-access verdicts in parallel
  // with VPN matching. Select the pre-evaluated verdict directly instead of
  // rebuilding permission and PMA checks after selection.
  (* keep = "true" *) logic s2_pa_leaf_selected;
  assign s2_pa_leaf_selected = s2_leaf_applies && !s1_killed && tlb_hit[0];
  (* keep = "true" *) logic s2_pa_walk_ok;
  assign s2_pa_walk_ok = s1_killed || !s1_valid_q ||
      (!(i_trap_misaligned && s1_misaligned) && !s1_invalid &&
       (!walk_resp_for_s1 || (walk_fault == riscv_pkg::DFAULT_NONE)));
  (* keep = "true" *) logic s2_pa_without_leaf;
  assign s2_pa_without_leaf =
      (s2_leaf_applies && !s1_killed && s1c_hit) ? `DMMU_S1C_CLEAN : s2_pa_walk_ok;
  logic s2_pa_next;
  assign s2_pa_next = s2_pa_leaf_selected ? `DMMU_TLB_CLEAN0 : s2_pa_without_leaf;

  // S2's VA takes S1's VA when S1 advances, else the issue address, which is
  // the base-plus-offset sum. s1_move settles after
  // the DTLB hit, so it selects in one LUT per bit after the full sum. The
  // primitive keeps the select out of the adder's operands, where it would
  // run the whole carry chain.
  logic [riscv_pkg::XLEN-1:0] s2_va_next;
  for (genvar b = 0; b < riscv_pkg::XLEN; b++) begin : gen_s2_va_next
`ifdef FROST_XILINX_PRIMS
    // I0 ? I2 : I1.
    (* dont_touch = "true" *)
    LUT3 #(
        .INIT(8'hE4)
    ) u_s2_va_next (
        .I0(s1_move),
        .I1(iss_in.va[b]),
        .I2(s1_q.va[b]),
        .O (s2_va_next[b])
    );
`else
    assign s2_va_next[b] = s1_move ? s1_q.va[b] : iss_in.va[b];
`endif
  end

`ifdef DMMU_VA_NEXT_LOCAL_PROOF
  // S1's and S2's next payloads equal the whole-payload selects, for every
  // register state and input.
  always_comb begin
    p_s1_next_exact :
    assert ((s1_can_load ? s1_load : s1_q) ==
            (s1_can_load ? (s0_valid_q && !s0_killed ? s0_q : iss_in) : s1_q));
    p_s2_va_next_exact : assert (s2_va_next == (s1_move ? s1_q.va : iss_in.va));
  end
`endif

  // Capture each PPN group and its one-hot choice on the same edge. The final
  // selection follows the registers, so the issue lookup need only select
  // within a group before capture. S1 resolution is a fourth candidate.
  // All candidates load even for an empty S2, preserving the output payload
  // on those cycles as well as the valid load and store packets.
  assign s2_ppn_q = (s2_resolve_ppn_q & {PpnBits{s2_ppn_select_q[3]}}) |
      (s2_ppn_group_q[0*PpnBits+:PpnBits] & {PpnBits{s2_ppn_select_q[0]}}) |
      (s2_ppn_group_q[1*PpnBits+:PpnBits] & {PpnBits{s2_ppn_select_q[1]}}) |
      (s2_ppn_group_q[2*PpnBits+:PpnBits] & {PpnBits{s2_ppn_select_q[2]}});
  always_ff @(posedge i_clk) begin
    s2_ppn_group_q   <= bypass_ppn_group;
    s2_resolve_ppn_q <= resolve_ppn;
    s2_ppn_select_q  <= {s1_move, bypass_ppn_select & {3{!s1_move}}};
  end

  // Select IO in parallel with the PPN. The registered group select gives
  // overlapping DTLB hits the same priority as the address, without adding
  // logic to the bypass decision. S1 uses the winning TLB, cache or walk leaf.
  logic [3:0] s2_pbmt_io_q;
  logic s1_pbmt_io;
  assign s1_pbmt_io = tlb_hit[0] ? tlb_pbmt[0] == riscv_pkg::PbmtIo :
      s1c_way_hit[0] ? s1c_rd0.pbmt == riscv_pkg::PbmtIo :
      s1c_way_hit[1] ? s1c_rd1.pbmt == riscv_pkg::PbmtIo :
      i_walk_resp.pbmt == riscv_pkg::PbmtIo;
  always_ff @(posedge i_clk) s2_pbmt_io_q <= {s1_pbmt_io, bypass_pbmt_io_group};

  // S2 holds an operation for one cycle and clocks the payload every cycle. A clean bypass supplies
  // its own device flag. Reset and global flush clear validity.
  always_ff @(posedge i_clk) begin
    s2_is_mmio_q <= iss_can_bypass ? bypass_mmio : s2_mmio_next;
    if (!i_rst_n || i_flush_all) s2_valid_q <= 1'b0;
    else s2_valid_q <= s1_move || iss_can_bypass;
    s2_tag_q <= s1_move ? s1_q.tag : iss_in.tag;
    s2_va_q <= s2_va_next;
    s2_pa_q <= s2_pa_next;
    s2_fault_q <= s1_move ? riscv_pkg::data_fault_kind_e'(s2_fault_next) : riscv_pkg::DFAULT_NONE;
    s2_needs_sq_q <= s1_move ? s1_q.needs_sq : iss_in.needs_sq;
    s2_is_sc_q <= s1_move ? s1_q.is_sc : iss_in.is_sc;
    s2_is_cmo_q <= s1_move ? s1_q.is_cmo : iss_in.is_cmo;
    s2_store_data_q <= s1_move ? s1_q.store_data : iss_in.store_data;
    s2_amo_rs2_q <= s1_move ? s1_q.amo_rs2 : iss_in.amo_rs2;
  end

  // RVY: S2's CHERI cause and tag-clear request. A bypassed op is not
  // capability-width and has neither.
  if (riscv_pkg::RVY) begin : gen_rvy_s2
    // A DTLB store refusal has priority over all other leaf checks.
    // A stale load requires permission here so a permission fault
    // keeps its ordinary page cause. A physical fault has priority
    // over a stale read and produces an access fault. Use the S2
    // page verdict below to apply that rule without decoding the
    // physical page again.
    wire miss_store = s1c_hit ? (s1c_y_fault == riscv_pkg::YPTE_FAULT_STORE) :
        (walk_resp_for_s1 && walk_y_fault == riscv_pkg::YPTE_FAULT_STORE);
    wire miss_load = s1c_hit ? (s1c_y_fault == riscv_pkg::YPTE_FAULT_LOAD) :
        (walk_resp_for_s1 && walk_y_fault == riscv_pkg::YPTE_FAULT_LOAD);
    wire leaf_store = tlb_hit[0] ? tlb_y_store : miss_store;
    wire leaf_load = tlb_hit[0] ? (tlb_perm_ok[0] && tlb_y_load) : miss_load;
    logic s2_y_store_q, s2_y_load_q;
    // Select the page's rule alongside its fault, independent of which
    // fault wins. S2 qualifies it with the registered verdict. A killed
    // packet or a bypass leaves the clear bit low.
    wire clear_rule = tlb_hit[0] ? tlb_load_clear : (s1c_hit ? riscv_pkg::ypte_load_clear(
        s1c_rvy, i_yrge, s1c_tag_mem
    ) : riscv_pkg::ypte_load_clear(
        i_walk_resp_rvy.rvy, i_yrge, walk_tag_mem
    ));
    logic s2_y_clear_q;
    always_ff @(posedge i_clk) begin
      // A noncanonical or refused VA faults before the leaf check.
      // Kills and bypasses already clear s2_fault_q through s1_move.
      s2_y_store_q <= !s1_invalid && leaf_store;
      s2_y_load_q  <= !s1_invalid && leaf_load;
      s2_y_clear_q <= s1_move && s1_y.cap && clear_rule;
    end
    assign o_iss_out_y_fault = s2_fault_q != riscv_pkg::DFAULT_PAGE ?
        riscv_pkg::YPTE_FAULT_NONE : s2_y_store_q ? riscv_pkg::YPTE_FAULT_STORE :
        s2_y_load_q ? riscv_pkg::YPTE_FAULT_LOAD : riscv_pkg::YPTE_FAULT_NONE;
    assign o_iss_out_y_load_clear = s2_y_clear_q && s2_fault_q == riscv_pkg::DFAULT_NONE;
`ifndef SYNTHESIS
`ifndef FORMAL
    // A refused op is not a device access, whichever verdict refused it.
    always_ff @(posedge i_clk) begin
      if (i_rst_n && s2_valid_q && s2_fault_q != riscv_pkg::DFAULT_NONE) begin
        p_rvy_refused_not_mmio : assert (!s2_is_mmio_q);
      end
    end
`endif
`endif
  end else begin : gen_no_rvy_s2
    assign o_iss_out_y_fault = riscv_pkg::YPTE_FAULT_NONE;
    assign o_iss_out_y_load_clear = 1'b0;
  end

`ifndef SYNTHESIS
  // Reference the operation that advances into S2, with its resolved address.
  // A killed S1 operation cannot replace a live bypass's reference payload.
  // Every field a consumer reads matches it while S2 is valid.
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] ref_s2_tag_q;
  logic [riscv_pkg::XLEN-1:0] ref_s2_addr_q, ref_s2_store_data_q, ref_s2_amo_rs2_q;
  riscv_pkg::data_fault_kind_e ref_s2_fault_q;
  logic ref_s2_needs_sq_q, ref_s2_is_sc_q, ref_s2_is_cmo_q;
  always_ff @(posedge i_clk) begin
    if (s1_move) begin
      ref_s2_tag_q <= s1_q.tag;
      ref_s2_addr_q <= resolve_addr;
      ref_s2_fault_q <= resolve_fault;
      ref_s2_needs_sq_q <= s1_q.needs_sq;
      ref_s2_is_sc_q <= s1_q.is_sc;
      ref_s2_is_cmo_q <= s1_q.is_cmo;
      ref_s2_store_data_q <= s1_q.store_data;
      ref_s2_amo_rs2_q <= s1_q.amo_rs2;
    end else if (iss_can_bypass) begin
      ref_s2_tag_q <= iss_in.tag;
      ref_s2_addr_q <= riscv_pkg::XLEN'({bypass_ppn, iss_in.va[11:0]});
      ref_s2_fault_q <= riscv_pkg::DFAULT_NONE;
      ref_s2_needs_sq_q <= iss_in.needs_sq;
      ref_s2_is_sc_q <= iss_in.is_sc;
      ref_s2_is_cmo_q <= iss_in.is_cmo;
      ref_s2_store_data_q <= iss_in.store_data;
      ref_s2_amo_rs2_q <= iss_in.amo_rs2;
    end
    if (reset_seen_q && i_rst_n && s2_valid_q) begin
      p_s2_payload_exact :
      assert ({s2_tag_q, o_iss_out_addr, s2_fault_q, s2_needs_sq_q, s2_is_sc_q, s2_is_cmo_q,
               s2_store_data_q, s2_amo_rs2_q} ==
              {ref_s2_tag_q, ref_s2_addr_q, ref_s2_fault_q, ref_s2_needs_sq_q, ref_s2_is_sc_q,
               ref_s2_is_cmo_q, ref_s2_store_data_q, ref_s2_amo_rs2_q});
    end
  end
`endif

  logic s2_killed;
  assign s2_killed = i_flush_en && s2_valid_q && is_younger(s2_tag_q, i_flush_tag, i_head_tag);

  assign o_iss_out_valid = s2_valid_q && !s2_killed && !i_flush_all;
  assign o_iss_out_lq_capture_valid = s2_valid_q && !s2_needs_sq_q;
  assign o_iss_out_sq_capture_valid = s2_valid_q && s2_needs_sq_q;
  assign o_iss_out_rob_tag = s2_tag_q;
  assign o_iss_out_addr = s2_pa_q ? riscv_pkg::XLEN'({s2_ppn_q, s2_va_q[11:0]}) : s2_va_q;
  assign o_iss_out_is_mmio = s2_is_mmio_q;
  assign o_iss_out_pbmt_io = |(s2_ppn_select_q & s2_pbmt_io_q);
  assign o_iss_out_fault = s2_fault_q;
  assign o_iss_out_needs_sq = s2_needs_sq_q;
  assign o_iss_out_is_sc = s2_is_sc_q;
  assign o_iss_out_is_cmo = s2_is_cmo_q;
  assign o_iss_out_store_data = s2_store_data_q;
  assign o_iss_out_amo_rs2 = s2_amo_rs2_q;

  // RVY: the refusal bit of each payload, loaded with it. A refused op never
  // bypasses to S2 (iss_bypass_allowed), so S2's bit comes from S1 alone.
  if (riscv_pkg::RVY) begin : gen_rvy_auth_pipe
    always_ff @(posedge i_clk) begin
      if (!s0_valid_q) gen_rvy_auth.s0_cheri_q <= i_iss_cheri;
      if (s1_can_load)
        gen_rvy_auth.s1_cheri_q <= s1_take_s0 ? gen_rvy_auth.s0_cheri_q : i_iss_cheri;
      gen_rvy_auth.s2_cheri_q <= s1_move && gen_rvy_auth.s1_cheri_q;
    end
`ifdef FROST_RVY
    always_ff @(posedge i_clk) begin
      s0_range_pending_q <= !s0_valid_q && i_iss_range_pending;
      s0_range_denied_q <= s0_valid_q && s0_range_denied;
      s1_range_pending_q <= s1_can_load && !s1_take_s0 && i_iss_range_pending;
      s1_range_denied_q <= s1_can_load ? (s1_take_s0 && s0_range_denied) : s1_range_denied;
      o_iss_out_range_denied <= s1_move && s1_range_denied;
    end
    assign o_iss_out_cheri = gen_rvy_auth.s2_cheri_q || o_iss_out_range_denied;
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
    // A refused op leaves S2 with a fault and its virtual address.
    always_ff @(posedge i_clk) begin
      if (i_rst_n && s2_valid_q && o_iss_out_cheri) begin
        p_rvy_cheri_faults : assert (s2_fault_q != riscv_pkg::DFAULT_NONE);
        p_rvy_cheri_keeps_va : assert (!s2_pa_q);
      end
    end
`endif
`endif
  end else begin : gen_no_rvy_auth_pipe
    assign o_iss_out_cheri = 1'b0;
  end

  // A surviving S1 operation owns the next S2 packet. Otherwise the LQ
  // may prepare a match for the incoming load before its translation is
  // known. Only a valid S2 address-update packet can consume that match.
  logic pre_from_s1;
  assign pre_from_s1 = s1_valid_q && !s1_killed;
  assign o_pre_rob_tag = pre_from_s1 ? s1_q.tag : iss_in.tag;
  assign o_pre_needs_lq = pre_from_s1 ? !s1_q.needs_sq : (i_iss_valid && !iss_in.needs_sq);

  // Request a walk once for a live, canonical S1 miss with no matching
  // response, even for a misaligned VA. Hold valid until accepted, through a
  // refusal left by a flushed op's walk. Suppress requests during invalidate;
  // responses are matched by VPN.
  (* keep = "true" *) logic s1_walk_eligible;
  assign s1_walk_eligible = s1_valid_q &&
      !s1_known_fault && !walk_resp_for_s1 && !s1_walk_asked_q &&
      !s1_killed && !i_tlb_invalidate;
`ifdef FROST_RVY
  // The held faults already veto the request. Combine the live
  // bounds answer and the three hit signals in the final gate.
  (* keep = "true" *) wire walk_allowed;
  assign walk_allowed = s1_walk_eligible && !tlb_hit[0] && !s1c_way_hit_ctl[0] &&
      !s1c_way_hit_ctl[1] && !(s1_range_pending_q && i_range_denied);
  assign o_walk_req_valid = walk_allowed;
`else
  assign o_walk_req_valid = s1_walk_eligible && !tlb_hit[0] &&
      !(s1c_way_hit_ctl[0] || s1c_way_hit_ctl[1]);
`endif
  assign o_walk_vpn  = s1_q.va[38:12];
  assign o_walk_hold = s1_valid_q && !s1_walk_asked_q;

  // ---------------------------------------------------------------------------
  // Early opportunistic ports: VA registered, lookup, result registered.
  // ---------------------------------------------------------------------------
  // Early store ports return a PA two cycles after the request when the VA is
  // canonical and the TLB hit grants store permission with an in-map PA;
  // otherwise they drop the update without stalling or faulting. Issue
  // translates again and reports faults. SQ ignores later writes once an
  // address is valid, so translation changes must flush prefilled stores.
  // The wrapper drops delayed early packets on any flush to prevent updates
  // to correct-path stores that reuse a killed tag.
  logic e1_valid_q, e2_valid_q;
  logic [riscv_pkg::XLEN-1:0] e1_va_q, e2_va_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      e1_valid_q <= 1'b0;
      e2_valid_q <= 1'b0;
    end else begin
      e1_valid_q <= i_early_valid && i_active;
      e2_valid_q <= i_early2_valid && i_active;
      e1_va_q <= i_early_va;
      e2_va_q <= i_early2_va;
    end
  end

  assign tlb_vpn[1] = e1_va_q[38:12];
  assign tlb_vpn[2] = e2_va_q[38:12];

  logic [1:0] early_ok_c;
  logic [riscv_pkg::XLEN-1:0] early_pa_c[2];
  always_comb begin
    for (int s = 0; s < 2; s++) begin
      logic v;
      logic [riscv_pkg::XLEN-1:0] va;
      v = (s == 0) ? e1_valid_q : e2_valid_q;
      va = (s == 0) ? e1_va_q : e2_va_q;
      early_pa_c[s] = riscv_pkg::XLEN'({tlb_ppn[s+1], va[11:0]});
      // The store permission check and pma_data_ok(early_pa_c[s]), both from
      // the DTLB's per-entry bits.
      early_ok_c[s] = v && riscv_pkg::sv39_va_canonical(va) && tlb_hit[s+1] && tlb_perm_ok[s+1] &&
          !tlb_hi_nonzero[s+1] && (tlb_atomic_page[s+1] || tlb_device_page[s+1]);
    end
  end

  logic [1:0] early_ok_q;
  logic [riscv_pkg::XLEN-1:0] early_pa_q[2];
  // The MMIO class of an early store is the hit's device-page verdict, which
  // covers Svpbmt NC and IO pages; without them it equals the device-quadrant
  // decode of an in-map PA.
  logic [1:0] early_mmio_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      early_ok_q <= '0;
    end else begin
      early_ok_q <= early_ok_c;
    end
    early_pa_q[0] <= early_pa_c[0];
    early_pa_q[1] <= early_pa_c[1];
    early_mmio_q  <= tlb_device_page[2:1];
  end

  assign o_early_ok = early_ok_q[0];
  assign o_early_pa = early_pa_q[0];
  assign o_early_is_mmio = early_mmio_q[0];
  assign o_early2_ok = early_ok_q[1];
  assign o_early2_pa = early_pa_q[1];
  assign o_early2_is_mmio = early_mmio_q[1];

  // ---------------------------------------------------------------------------
  // DTLB and S1 4 KiB cache updates
  // ---------------------------------------------------------------------------
  assign tlb_install = i_walk_resp_valid &&
      (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) && !i_tlb_invalidate;

  // Pipeline S1 cache fills by one cycle so walk-response valid drives only a
  // local capture register instead of the distributed RAM write enables and
  // valid array. Invalidation blocks a new capture. A captured fill writes
  // with its saved ASID on the next edge unless i_tlb_flush.en cancels it.
  logic s1c_fill_cap;
  assign s1c_fill_cap = i_active && i_walk_resp_valid &&
      (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) && !i_tlb_invalidate &&
      !i_tlb_flush.en && (i_walk_resp.level == 2'd0);
  s1c_entry_t s1c_cap_data;
  always_comb begin
    s1c_cap_data.g = i_walk_resp.perm_g;
    s1c_cap_data.asid = i_asid;
    s1c_cap_data.tag = i_walk_resp.vpn[riscv_pkg::Sv39VpnBits-1:S1cIdxBits];
    s1c_cap_data.ppn = i_walk_resp.ppn[PpnBits-1:0];
    s1c_cap_data.hi_nonzero = walk_hi_nonzero;
    s1c_cap_data.pbmt = i_walk_resp.pbmt;
    s1c_cap_data.r = i_walk_resp.perm_r;
    s1c_cap_data.w = i_walk_resp.perm_w;
    s1c_cap_data.x = i_walk_resp.perm_x;
    s1c_cap_data.u = i_walk_resp.perm_u;
    s1c_cap_data.d = i_walk_resp.perm_d;
  end

  logic s1c_fill_valid_q;
  logic [S1cIdxBits-1:0] s1c_fill_widx_q;
  logic s1c_fill_way_q;
  s1c_entry_t s1c_fill_wdata_q;
  logic s1c_fill_fire;
  assign s1c_fill_fire = s1c_fill_valid_q && !i_tlb_flush.en;

  // Choose the replacement way on the capture cycle (forwarding a same-set
  // write retiring this edge) so the write cycle drives the distributed RAM
  // write enables directly from registers rather than three 128:1 muxes.
  logic [S1cIdxBits-1:0] s1c_cap_idx;
  logic s1c_cap_same_set, s1c_cap_v0, s1c_cap_v1, s1c_cap_repl, s1c_cap_way;
  assign s1c_cap_idx = i_walk_resp.vpn[S1cIdxBits-1:0];
  assign s1c_cap_same_set = s1c_fill_fire && (s1c_fill_widx_q == s1c_cap_idx);
  assign s1c_cap_v0 = s1c_valid_q[0][s1c_cap_idx] || (s1c_cap_same_set && !s1c_fill_way_q);
  assign s1c_cap_v1 = s1c_valid_q[1][s1c_cap_idx] || (s1c_cap_same_set && s1c_fill_way_q);
  assign s1c_cap_repl = s1c_cap_same_set ? !s1c_fill_way_q : s1c_repl_q[s1c_cap_idx];
  assign s1c_cap_way = !s1c_cap_v0 ? 1'b0 : (!s1c_cap_v1 ? 1'b1 : s1c_cap_repl);

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_tlb_flush.en) begin
      s1c_fill_valid_q <= 1'b0;
    end else begin
      s1c_fill_valid_q <= s1c_fill_cap;
    end
    s1c_fill_widx_q  <= s1c_cap_idx;
    s1c_fill_way_q   <= s1c_cap_way;
    s1c_fill_wdata_q <= s1c_cap_data;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      s1c_valid_q <= '0;
      s1c_repl_q  <= '0;
    end else if (i_tlb_flush.en) begin
      if (i_tlb_flush.use_va) begin
        s1c_valid_q[0][i_tlb_flush.vpn[S1cIdxBits-1:0]] <= 1'b0;
        s1c_valid_q[1][i_tlb_flush.vpn[S1cIdxBits-1:0]] <= 1'b0;
      end else begin
        s1c_valid_q <= '0;
      end
    end else if (s1c_fill_fire) begin
      if (s1c_fill_way_q) s1c_valid_q[1][s1c_fill_widx_q] <= 1'b1;
      else s1c_valid_q[0][s1c_fill_widx_q] <= 1'b1;
      s1c_repl_q[s1c_fill_widx_q] <= !s1c_fill_way_q;
    end
  end

  always_ff @(posedge i_clk) begin
    if (s1c_fill_fire && !s1c_fill_way_q) s1c_ram0[s1c_fill_widx_q] <= s1c_fill_wdata_q;
    if (s1c_fill_fire && s1c_fill_way_q) s1c_ram1[s1c_fill_widx_q] <= s1c_fill_wdata_q;
  end

`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && s1c_fill_fire) begin
      p_s1c_fill_way_exact :
      assert (s1c_fill_way_q ==
              (!s1c_valid_q[0][s1c_fill_widx_q] ? 1'b0 :
               (!s1c_valid_q[1][s1c_fill_widx_q] ? 1'b1 : s1c_repl_q[s1c_fill_widx_q])));
    end
  end
`endif

  // A DTLB miss that resolves from the S1 cache writes its leaf back into the
  // DTLB on the next cycle, so a 4 KiB page that other installs pushed out of
  // the 16-entry DTLB returns after one access. Left out, such a page would
  // resolve in S1 on every access, a cycle after the issue bypass, and its
  // stores would miss the early address lookups, which read only the DTLB, so
  // younger loads would wait for those stores to issue. The capture registers
  // both ways' leaves and the hitting way, so no tag compare reaches the
  // payload registers; an S1 hit on the page already queued is not queued
  // again. In the refill cycle the refill owns the install port, under the
  // ASID of its lookup. A walk response in that cycle belongs to an operation
  // already killed, since an operation waiting for its walk holds S1, and
  // only loses its install. An invalidation, a flush or an ASID change drops
  // the refill.
  logic s1c_refill_cap, s1c_refill_fire, s1c_refill_way_q;
  logic [riscv_pkg::Sv39VpnBits-1:0] s1c_refill_vpn_q;
  logic [riscv_pkg::AsidBits-1:0] s1c_refill_asid_q;
  s1c_entry_t s1c_refill_rd0_q, s1c_refill_rd1_q, s1c_refill_rd;
  assign s1c_refill_cap = i_active && s2_leaf_applies && !s1_killed && !tlb_hit[0] && s1c_hit &&
      !i_tlb_invalidate && !i_tlb_flush.en &&
      !(s1c_refill_valid_q && (s1c_refill_vpn_q == s1_q.va[38:12]));
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_tlb_invalidate || i_tlb_flush.en) begin
      s1c_refill_valid_q <= 1'b0;
    end else begin
      s1c_refill_valid_q <= s1c_refill_cap;
    end
    s1c_refill_vpn_q  <= s1_q.va[38:12];
    s1c_refill_asid_q <= i_asid;
    s1c_refill_way_q  <= !s1c_way_hit[0];
    s1c_refill_rd0_q  <= s1c_rd0;
    s1c_refill_rd1_q  <= s1c_rd1;
  end
  assign s1c_refill_rd = s1c_refill_way_q ? s1c_refill_rd1_q : s1c_refill_rd0_q;
  assign s1c_refill_fire = s1c_refill_valid_q && i_active && !i_tlb_invalidate &&
      !i_tlb_flush.en && (s1c_refill_asid_q == i_asid);

  riscv_pkg::ptw_resp_t s1c_refill_leaf;
  always_comb begin
    s1c_refill_leaf = '0;
    s1c_refill_leaf.fault_kind = riscv_pkg::DFAULT_NONE;
    s1c_refill_leaf.vpn = s1c_refill_vpn_q;
    // At full width hi_nonzero is always zero and the cast drops it.
    s1c_refill_leaf.ppn = riscv_pkg::PtePpnBits'({s1c_refill_rd.hi_nonzero, s1c_refill_rd.ppn});
    s1c_refill_leaf.level = 2'd0;
    s1c_refill_leaf.pbmt = s1c_refill_rd.pbmt;
    s1c_refill_leaf.perm_r = s1c_refill_rd.r;
    s1c_refill_leaf.perm_w = s1c_refill_rd.w;
    s1c_refill_leaf.perm_x = s1c_refill_rd.x;
    s1c_refill_leaf.perm_u = s1c_refill_rd.u;
    s1c_refill_leaf.perm_d = s1c_refill_rd.d;
    s1c_refill_leaf.perm_g = s1c_refill_rd.g;
  end
  logic dtlb_install_valid;
  riscv_pkg::ptw_resp_t dtlb_install;
  assign dtlb_install_valid = s1c_refill_valid_q ? s1c_refill_fire : tlb_install;
  assign dtlb_install = s1c_refill_valid_q ? s1c_refill_leaf : i_walk_resp;

  // RVY: the S1 cache keeps each leaf's capability field (PTE bits 58:55)
  // beside its entry, in RAMs of its own written and read with the entry's,
  // so the entry layout is the same with and without RVY. An S1 hit resolves
  // with the hitting way's field (s1c_rvy), and a refill installs it into the
  // DTLB with the leaf (dtlb_install_rvy).
  if (riscv_pkg::RVY) begin : gen_rvy_s1c
    (* ram_style = "distributed" *)logic [riscv_pkg::PteRvyBits-1:0] rvy_ram0[S1cSets];
    (* ram_style = "distributed" *)logic [riscv_pkg::PteRvyBits-1:0] rvy_ram1[S1cSets];
`ifndef SYNTHESIS
    initial begin
      for (int i = 0; i < S1cSets; i++) begin
        rvy_ram0[i] = '0;
        rvy_ram1[i] = '0;
      end
    end
`endif
    logic [riscv_pkg::PteRvyBits-1:0] fill_rvy_q, rd0, rd1, refill_rd0_q, refill_rd1_q;
    always_ff @(posedge i_clk) begin
      fill_rvy_q <= i_walk_resp_rvy.rvy;
      if (s1c_fill_fire && !s1c_fill_way_q) rvy_ram0[s1c_fill_widx_q] <= fill_rvy_q;
      if (s1c_fill_fire && s1c_fill_way_q) rvy_ram1[s1c_fill_widx_q] <= fill_rvy_q;
      refill_rd0_q <= rd0;
      refill_rd1_q <= rd1;
    end
    assign rd0 = rvy_ram0[s1c_ridx];
    assign rd1 = rvy_ram1[s1c_ridx];
    assign s1c_rvy = s1c_way_hit[0] ? rd0 : rd1;
    assign dtlb_install_rvy = s1c_refill_valid_q ?
        (s1c_refill_way_q ? refill_rd1_q : refill_rd0_q) : i_walk_resp_rvy.rvy;
  end else begin : gen_no_rvy_s1c
    assign s1c_rvy = '0;
    assign dtlb_install_rvy = '0;
  end

`ifndef SYNTHESIS
  // The refill copies the leaf the S1 op resolved with: its VPN, and the PPN,
  // high-PPN flag and PBMT field the S1 cache answered.
  logic [PpnBits-1:0] ref_refill_ppn_q;
  always_ff @(posedge i_clk) begin
    ref_refill_ppn_q <= s1c_ppn;
    if (reset_seen_q && i_rst_n && s1c_refill_valid_q) begin
      p_s1c_refill_leaf_exact : assert (s1c_refill_rd.ppn == ref_refill_ppn_q && !s1_walk_asked_q);
    end
  end
`endif

  dtlb #(
      .NUM_ENTRIES(Entries),
      .NUM_PORTS  (3)
  ) u_dtlb (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_flush(i_tlb_flush),
      .i_asid(i_asid),
      .i_install_valid(dtlb_install_valid),
      .i_install(dtlb_install),
      .i_install_rvy(dtlb_install_rvy),
      .i_lookup_vpn(tlb_vpn),
      .o_hit(tlb_hit),
      .o_ppn(tlb_ppn),
      .o_ppn_hi_nonzero(tlb_hi_nonzero),
      .o_perm_r(tlb_r),
      .o_perm_w(tlb_w),
      .o_perm_x(tlb_x),
      .o_perm_u(tlb_u),
      .o_perm_d(tlb_d),
      .o_level(),
      .o_pbmt(tlb_pbmt),
      .o_rvy(tlb_rvy),
`ifdef FROST_RVY
      .i_yrge(i_yrge),
      .i_uyrg(i_uyrg),
      .i_syrg(i_syrg),
      .o_y_store_refused(tlb_store_refused),
      .o_y_load_stale(tlb_load_stale),
      .o_y_load_clear(tlb_load_clear),
`endif
      .o_device_page(tlb_device_page),
      .i_perm_store({2'b11, s1_q.store_perms}),
      .i_perm_priv_u(i_eff_priv_u),
      .i_perm_sum(i_sum),
      .i_perm_mxr(i_mxr),
      .o_perm_ok(tlb_perm_ok),
      .o_atomic_page(tlb_atomic_page),
      .i_perm_atomic({2'b00, `DMMU_NO_DEVICE}),
      .o_clean_hit(tlb_clean_hit),
      .i_verdict_invalidate(i_tlb_invalidate),
      .o_entry_valid(entry_valid),
      .o_entry_vpn(entry_vpn),
      .o_entry_level(entry_level),
      .o_entry_ppn(entry_ppn),
      .o_entry_ppn_hi_nonzero(entry_high),
      .o_entry_load_ok(entry_load_ok),
      .o_entry_store_ok(entry_store_ok),
      .o_entry_device(entry_device),
      .o_entry_pbmt_io(entry_pbmt_io),
      .o_entry_atomic_ok(entry_atomic),
      .o_entry_whole_leaf(entry_whole),
      // The instruction MMU's leaf checks; the data side uses its own.
      .i_fetch_priv_u(1'b0),
      .o_fetch_perm_fault(),
      .o_fetch_pma_bad(),
      .o_fetch_next_pma_bad(),
      .o_fetch_next_ok(),
      .o_fetch_next_ppn(),
      .o_ppn_own(),
      .o_giga(),
      .o_mega()
  );

  // The capture proof deletes the DTLB. Its clean-hit verdict is its hit with
  // no fault, as the DTLB's own checks prove. The MMIO proof reads the DTLB.
  // The DTLB reports its capability decisions separately from clean_hit.
  // DMMU_TLB_CLEAN0 applies them after the operation qualifiers.
`ifdef DMMU_CAPTURE_LOCAL_PROOF
  if (riscv_pkg::RVY) begin : gen_rvy_capture_tlb
    always_comb
      assume (tlb_clean_hit[0] == (tlb_hit[0] && tlb_perm_ok[0] && !tlb_hi_nonzero[0] &&
                                   (tlb_atomic_page[0] ||
                                    (tlb_device_page[0] && !`DMMU_NO_DEVICE))));
  end else begin : gen_no_rvy_capture_tlb
    always_comb assume (tlb_clean_hit[0] == (tlb_hit[0] && (tlb_fault == riscv_pkg::DFAULT_NONE)));
  end
`endif

  // RVY: the S1 leaf result, in the shape the fault select uses, equals the
  // reference order of riscv_pkg::ypte_leaf_verdict, for the DTLB hit, the S1
  // cache hit and a walk response that carries a leaf. Checked in simulation and by the
  // combinational proof formal/mmu_rvy.sby (task dmmu_leaf_bmc).
`ifdef SYNTHESIS
`ifdef DMMU_MMIO_LOCAL_PROOF
  `define DMMU_RVY_LEAF_REFERENCE
`endif
`else
  `define DMMU_RVY_LEAF_REFERENCE
`endif
`ifdef DMMU_RVY_LEAF_REFERENCE
  if (riscv_pkg::RVY) begin : gen_rvy_leaf_reference
    logic armed;
`ifdef SYNTHESIS
    assign armed = 1'b1;
`else
    assign armed = reset_seen_q && i_rst_n && !$isunknown(
        {s1_valid_q, tlb_hit[0], walk_resp_for_s1}
    );
`endif
    riscv_pkg::ypte_verdict_t tlb_ref, s1c_ref, walk_ref;
    s1c_entry_t s1c_hit_rd;
    logic s1c_hit_atomic, s1c_hit_device;
    assign s1c_hit_rd = s1c_way_hit[0] ? s1c_rd0 : s1c_rd1;
    assign s1c_hit_atomic = s1c_way_hit[0] ? s1c_way_atomic[0] : s1c_way_atomic[1];
    assign s1c_hit_device = s1c_way_hit[0] ? s1c_way_device[0] : s1c_way_device[1];
    always_comb begin
      tlb_ref = riscv_pkg::ypte_leaf_verdict(
        tlb_rvy[0],
        tlb_r[0],
        tlb_w[0],
        tlb_x[0],
        tlb_u[0],
        tlb_d[0],
        1'b0,
        tlb_tag_mem,
        !tlb_hi_nonzero[0] && (tlb_atomic_page[0] || (tlb_device_page[0] && !`DMMU_NO_DEVICE)) &&
        (!s1_y.cap || !s1_q.atomic || riscv_pkg::pma_cap_atomic_ok(
          tlb_pa
        )),
        s1_q.store_perms,
        s1_y.cap,
        s1_y_store_tag,
        s1_y_load_c,
        i_eff_priv_u,
        i_sum,
        i_mxr,
        i_yrge,
        i_uyrg,
        i_syrg
      );
      s1c_ref = riscv_pkg::ypte_leaf_verdict(
        s1c_rvy,
        s1c_hit_rd.r,
        s1c_hit_rd.w,
        s1c_hit_rd.x,
        s1c_hit_rd.u,
        s1c_hit_rd.d,
        1'b0,
        s1c_tag_mem,
        !s1c_hit_rd.hi_nonzero && leaf_pma_ok(
          s1c_hit_atomic, s1c_hit_device
        ) && (!s1_y.cap || !s1_q.atomic || riscv_pkg::pma_cap_atomic_ok(
          s1c_pa
        )),
        s1_q.store_perms,
        s1_y.cap,
        s1_y_store_tag,
        s1_y_load_c,
        i_eff_priv_u,
        i_sum,
        i_mxr,
        i_yrge,
        i_uyrg,
        i_syrg
      );
      walk_ref = riscv_pkg::ypte_leaf_verdict(
        i_walk_resp_rvy.rvy,
        i_walk_resp.perm_r,
        i_walk_resp.perm_w,
        i_walk_resp.perm_x,
        i_walk_resp.perm_u,
        i_walk_resp.perm_d,
        walk_a0,
        walk_tag_mem,
        (i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) && !walk_hi_nonzero && leaf_pma_ok(
          walk_atomic_page, walk_device_page
        ) && (!s1_y.cap || !s1_q.atomic || riscv_pkg::pma_cap_atomic_ok(
          walk_pa
        )),
        s1_q.store_perms,
        s1_y.cap,
        s1_y_store_tag,
        s1_y_load_c,
        i_eff_priv_u,
        i_sum,
        i_mxr,
        i_yrge,
        i_uyrg,
        i_syrg
      );
    end
    always_comb begin
      if (armed && s1_valid_q && tlb_hit[0]) begin
        p_rvy_tlb_leaf_order :
        assert ({tlb_fault, tlb_y_fault, tlb_y_clear} ==
                {tlb_ref.fault, tlb_ref.y_fault, tlb_ref.load_clear});
        // The select applied to S2's PA bit agrees with the leaf result.
        p_rvy_tlb_clean : assert (`DMMU_TLB_CLEAN0 == (tlb_fault == riscv_pkg::DFAULT_NONE));
      end
      if (armed && s1_valid_q && !tlb_hit[0] && s1c_hit) begin
        p_rvy_s1c_leaf_order :
        assert ({s1c_fault, s1c_y_fault, s1c_y_clear} ==
                {s1c_ref.fault, s1c_ref.y_fault, s1c_ref.load_clear});
        p_rvy_s1c_clean : assert (`DMMU_S1C_CLEAN == (s1c_fault == riscv_pkg::DFAULT_NONE));
      end
      if (armed && s1_valid_q && walk_resp_for_s1 && (walk_leaf || walk_a0)) begin
        p_rvy_walk_leaf_order :
        assert ({walk_fault, walk_y_fault, walk_y_clear} ==
                {walk_ref.fault, walk_ref.y_fault, walk_ref.load_clear});
      end
      // Check the cause and tag-clear priority after the hit select,
      // including any coincidence with the misalignment trap.
      if (armed && s1_valid_q && !s1_invalid && (tlb_hit[0] || s1c_hit || walk_resp_for_s1)) begin
        if (clean_translation && i_trap_misaligned && s1_misaligned) begin
          p_rvy_misalign_clean :
          assert (resolve_y_fault == riscv_pkg::YPTE_FAULT_NONE && !resolve_y_clear);
        end else begin
          p_rvy_selected_leaf :
          assert ({resolve_y_fault, resolve_y_clear} ==
                  (tlb_hit[0] ? {tlb_y_fault, tlb_y_clear} :
                   s1c_hit ? {s1c_y_fault, s1c_y_clear} : {walk_y_fault, walk_y_clear}));
        end
      end
      if (armed && s1_y.cap && resolve_pa) begin
        p_rvy_clean_memory :
        assert (s1_q.atomic ? riscv_pkg::pma_cap_atomic_ok(
            resolve_addr
        ) : riscv_pkg::pma_cap_ok(
            resolve_addr, 1'b1
        ));
      end
      // A refused walk that carries no leaf keeps its own fault.
      if (armed && s1_valid_q && walk_resp_for_s1 && !(walk_leaf || walk_a0)) begin
        p_rvy_walk_refusal_kept :
        assert (walk_fault == i_walk_resp.fault_kind &&
                walk_y_fault == riscv_pkg::YPTE_FAULT_NONE && !walk_y_clear);
      end
      // An op the memory part did not mark meets no capability rule, and a
      // CHERI cause is a page fault with the VA and never MMIO.
      if (armed && s1_valid_q && !s1_y.cap) begin
        p_rvy_unmarked_op :
        assert (resolve_y_fault == riscv_pkg::YPTE_FAULT_NONE && !resolve_y_clear &&
                !tlb_y_store && !tlb_y_load && !s1c_y_store && !s1c_y_load &&
                !walk_y_store && !walk_y_load);
      end
      if (armed && s1_valid_q && (resolve_y_fault != riscv_pkg::YPTE_FAULT_NONE)) begin
        p_rvy_cause_is_page_fault :
        assert (resolve_now && resolve_fault == riscv_pkg::DFAULT_PAGE && !resolve_pa &&
                !resolve_is_mmio && resolve_addr == s1_q.va);
      end
      if (armed && s1_valid_q && resolve_y_clear) begin
        p_rvy_clear_is_clean : assert (resolve_now && resolve_fault == riscv_pkg::DFAULT_NONE);
      end
      if (armed && s1_valid_q && (resolve_y_fault == riscv_pkg::YPTE_FAULT_STORE)) begin
        p_rvy_store_cause_marked : assert (s1_y_store_tag);
      end
      if (armed && s1_valid_q && (resolve_y_fault == riscv_pkg::YPTE_FAULT_LOAD)) begin
        p_rvy_load_cause_marked : assert (s1_y_load_c);
      end
    end
  end
`endif
  `undef DMMU_RVY_LEAF_REFERENCE
`ifdef DMMU_MMIO_LOCAL_PROOF
  // The DTLB's per-entry device-window bit is the window decode of the PPN
  // it selects, on every port.
  logic [2:0] f_tlb_device_page_ref, f_tlb_perm_ok_ref, f_tlb_atomic_page_ref;
  always_comb begin
    for (int p = 0; p < 3; p++) begin
      f_tlb_device_page_ref[p] = riscv_pkg::pma_device_ok(riscv_pkg::XLEN'({tlb_ppn[p], 12'h000}))
          || (tlb_hit[p] && (tlb_pbmt[p] != 2'd0) &&
              (riscv_pkg::pma_memory_ok(riscv_pkg::XLEN'({tlb_ppn[p], 12'h000})) ||
               riscv_pkg::pma_pbmt_alias_ok(riscv_pkg::XLEN'({tlb_ppn[p], 12'h000}))));
      // The hit's permission check (port 0 with the S1 op's access type, the
      // early slots as stores) and atomic PMA; both are clear on a miss.
      f_tlb_perm_ok_ref[p] = tlb_hit[p] &&
          (tlb_u[p] ? (i_eff_priv_u || i_sum) : !i_eff_priv_u) &&
          (((p != 0) || s1_q.store_perms) ? (tlb_w[p] && tlb_d[p]) :
                                            (tlb_r[p] || (i_mxr && tlb_x[p])));
      f_tlb_atomic_page_ref[p] = tlb_hit[p] && (tlb_pbmt[p] == 2'd0) &&
          riscv_pkg::pma_atomic_ok(riscv_pkg::XLEN'({tlb_ppn[p], 12'h000}));
    end
  end
  // The PBMT field of the leaf that resolves S1: the DTLB hit's, else the S1
  // cache's, else the walk's.
  logic f_resolve_unc;
  assign f_resolve_unc = s1_valid_q && !(i_trap_misaligned && s1_misaligned) && !s1_invalid &&
      (tlb_hit[0] ? (tlb_pbmt[0] != 2'd0) :
       s1c_hit    ? s1c_unc :
                    (walk_resp_for_s1 && (i_walk_resp.pbmt != 2'd0)));
  always_comb begin
    logic [riscv_pkg::XLEN-1:0] f_resolve_addr_ref;
    f_resolve_addr_ref = s1_q.va;
    if (resolve_pa) f_resolve_addr_ref = riscv_pkg::XLEN'({resolve_ppn, s1_q.va[11:0]});
    p_tlb_device_page_exact : assert (tlb_device_page == f_tlb_device_page_ref);
    p_tlb_leaf_checks_exact :
    assert (tlb_perm_ok == f_tlb_perm_ok_ref && tlb_atomic_page == f_tlb_atomic_page_ref);
    p_mmio_capture_exact : assert (s2_mmio_next == (s1_resolved ? resolve_is_mmio : s2_is_mmio_q));
    p_fault_capture_exact : assert (s2_fault_next == resolve_fault);
    // A clean op is MMIO on the device quadrant, or with an NC or IO field
    // over low BRAM or over the uncached alias of DDR.
    p_resolve_mmio_exact :
    assert (resolve_is_mmio ==
        ((resolve_fault == riscv_pkg::DFAULT_NONE) &&
         (riscv_pkg::pma_device_quadrant(
        resolve_addr
    ) || (f_resolve_unc && (riscv_pkg::pma_memory_ok(
        resolve_addr
    ) || riscv_pkg::pma_pbmt_alias_ok(
        resolve_addr
    ))))));
    // NC and IO pages: an AMO, LR or SC never resolves clean, and a clean op
    // on one is MMIO, so nothing on them reaches L0 or the L1D. (The walker
    // proof shows such a leaf never names cached DDR: p_ok_alias_ppn.)
    if ((resolve_fault == riscv_pkg::DFAULT_NONE) && s1_valid_q && resolve_now &&
        !(i_trap_misaligned && s1_misaligned) && !s1_invalid && f_resolve_unc) begin
      p_pbmt_no_atomic : assert (!s1_q.atomic);
      p_pbmt_is_mmio : assert (resolve_is_mmio);
    end
    // S2's split address rebuilds the resolution's address.
    p_resolve_addr_exact : assert (f_resolve_addr_ref == resolve_addr);
  end
  // A walk leaf payload is checked with the live SUM, MXR and effective
  // privilege, never with state from the walk: SUM and MXR changes keep the
  // TLBs and the walk in flight, so no other check may cache them.
  always_comb begin
    logic f_walk_perm_ref;
    f_walk_perm_ref = (i_walk_resp.perm_u ? (i_eff_priv_u || i_sum) : !i_eff_priv_u) &&
        (s1_q.store_perms ? (i_walk_resp.perm_w && i_walk_resp.perm_d) :
                            (i_walk_resp.perm_r || (i_mxr && i_walk_resp.perm_x)));
    if ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE) ||
        ((i_walk_resp.fault_kind == riscv_pkg::DFAULT_ACCESS) && (i_walk_resp.pbmt != 0)))
      // With RVY a CHERI cause is also a DFAULT_PAGE (a capability store's
      // comes before this test); the rule holds for every other result.
      p_walk_leaf_perm_live :
      assert ((walk_y_fault != riscv_pkg::YPTE_FAULT_NONE) ||
              ((walk_fault == riscv_pkg::DFAULT_PAGE) == !f_walk_perm_ref));
  end
`endif

`ifdef DMMU_BYPASS_LOCAL_PROOF
  // Independent S1-style lookup of arbitrary exported entries. The entry
  // verdict proof relates each qualified export to the real DTLB.
  logic [Entries-1:0] f_match;
  logic [riscv_pkg::XLEN-1:0] f_va, f_pa;
  logic [PpnBits-1:0] f_ppn;
  logic f_leaf_ok, f_mmio, f_pbmt_io, f_take;
  assign f_va = i_iss_base + i_iss_offset;
  always_comb begin
    f_ppn = '0;
    f_leaf_ok = 1'b0;
    f_mmio = 1'b0;
    f_pbmt_io = 1'b0;
    // Later assignments give the lowest matching index S1's priority.
    for (int e = Entries - 1; e >= 0; e--) begin
      case (entry_level[e])
        2'd2: f_match[e] = entry_valid[e] && entry_vpn[e][26:18] == f_va[38:30];
        2'd1: f_match[e] = entry_valid[e] && entry_vpn[e][26:9] == f_va[38:21];
        default: f_match[e] = entry_valid[e] && entry_vpn[e] == f_va[38:12];
      endcase
      if (f_match[e]) begin
        f_ppn = entry_ppn[e];
        case (entry_level[e])
          2'd2: f_ppn[17:0] = f_va[29:12];
          2'd1: f_ppn[8:0] = f_va[20:12];
          default: ;
        endcase
        f_mmio = !i_iss_atomic && entry_device[e];
        f_pbmt_io = entry_pbmt_io[e];
        f_leaf_ok = entry_whole[e] && (i_iss_store_perms ? entry_store_ok[e] : entry_load_ok[e]) &&
            !entry_high[e] && (entry_atomic[e] || f_mmio);
      end
    end
  end
  assign f_pa = riscv_pkg::XLEN'({f_ppn, f_va[11:0]});
  assign f_take = i_iss_valid && i_active && !iss_killed && !i_flush_all &&
      !i_tlb_invalidate && !i_tlb_flush.en && !tlb_install && !s1c_refill_valid_q &&
      !s0_valid_q && (!s1_valid_q || s1_killed) &&
      riscv_pkg::sv39_va_canonical(
          f_va
      ) && !(i_trap_misaligned && (|(f_va[2:0] & ((3'b001 << i_iss_size) - 1'b1)))) && f_leaf_ok &&
      // RVY: a refused op and a capability-width op never bypass.
      (!riscv_pkg::RVY || (!i_iss_cheri && !iss_y.cap));
  logic f_bypass_past = 1'b0;
  always_ff @(posedge i_clk) begin
    f_bypass_past <= 1'b1;
    p_sum_addressed_match : assert (issue_match == f_match);
    p_bypass_decision : assert (iss_can_bypass == f_take);
    if (f_bypass_past && $past(i_rst_n && f_take)) begin
      p_bypass_result :
      assert (s2_valid_q && !s1_valid_q && o_iss_out_addr == $past(
          f_pa
      ) && o_iss_out_fault == riscv_pkg::DFAULT_NONE && o_iss_out_is_mmio == $past(
          f_mmio
      ) && o_iss_out_pbmt_io == $past(
          f_pbmt_io
      ));
    end
  end
`endif

`ifdef DMMU_BYPASS_REPLAY_PROOF
  // S1 samples the issued payload even when its valid bit stays clear on
  // a bypass. Its real lookup port can replay that exact access alongside
  // the registered S2 packet when the ASID and permission controls persist.
  logic f_replay_started = 1'b0;
  logic f_prev_sum;
  logic [riscv_pkg::AsidBits-1:0] f_prev_asid;
  initial assume (!i_rst_n);
  always_ff @(posedge i_clk) begin
    f_replay_started <= 1'b1;
    f_prev_asid <= i_asid;
    f_prev_sum <= i_sum;
    if (f_replay_started && $past(
            i_rst_n && iss_can_bypass
        ) && {i_asid, i_eff_priv_u, i_mxr, i_sum} == $past(
            {i_asid, i_eff_priv_u, i_mxr, i_sum}
        )) begin
      p_replay_s1_result :
      assert (s2_valid_q && !s1_valid_q && tlb_hit[0] &&
          o_iss_out_fault == tlb_fault && o_iss_out_addr == tlb_resolve_addr &&
          o_iss_out_is_mmio == tlb_is_mmio &&
          o_iss_out_pbmt_io == (tlb_pbmt[0] == riscv_pkg::PbmtIo));
      // Without winner priority the second PPN would set an extra PA bit.
      c_replay_overlapping_leaves :
      cover (s2_valid_q && tlb_hit[0] && $past(
          issue_match[0] && issue_match[1] && entry_level[0] == 0 && entry_level[1] == 0 &&
          (|(entry_ppn[1] & ~entry_ppn[0]))
      ));
    end
    if (f_replay_started && i_rst_n && iss_can_bypass) begin
      c_bypass_after_sum :
      cover (!i_eff_priv_u && i_sum && $past(i_rst_n && i_sum && !f_prev_sum && !tlb_install));
      c_bypass_after_sfence :
      cover ($past(i_rst_n && i_tlb_invalidate && i_tlb_flush.en && i_tlb_flush.use_va));
      c_bypass_after_asid :
      cover (i_asid == f_prev_asid && $past(i_rst_n && i_tlb_invalidate && i_asid != f_prev_asid));
      c_bypass_alternating :
      cover ($past(
          i_rst_n && iss_can_bypass && i_iss_store_perms
      ) && !i_iss_store_perms && iss_in.va[38:12] != $past(
          iss_in.va[38:12]
      ));
    end
  end
`endif

`ifdef DMMU_CAPTURE_LOCAL_PROOF
  // Relate the issued packet and the consumer's preceding look-ahead without
  // assumptions on issue order, flushes or permission controls, and on TLB
  // answers beyond the clean-hit relation above.
  logic f_capture_past_valid = 1'b0;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_pre_tag_q;
  logic f_pre_needs_lq_q;
  logic f_capture_expected_q, f_bypass_expected_q;
  iss_payload_t f_capture_op_q;
  logic [riscv_pkg::XLEN-1:0] f_capture_addr_q;
  logic f_capture_mmio_q;
  riscv_pkg::data_fault_kind_e f_capture_fault_q;
  always_ff @(posedge i_clk) begin
    f_capture_past_valid <= 1'b1;
    if (!f_capture_past_valid) assume (!i_rst_n);
    f_pre_tag_q <= o_pre_rob_tag;
    f_pre_needs_lq_q <= o_pre_needs_lq;
    f_capture_expected_q <= i_rst_n && !i_flush_all && (s1_move || iss_can_bypass);
    f_bypass_expected_q <= i_rst_n && !i_flush_all && iss_can_bypass;
    f_capture_op_q <= s1_move ? s1_q : iss_in;
    f_capture_addr_q <= s1_move ? resolve_addr : riscv_pkg::XLEN'({bypass_ppn, iss_in.va[11:0]});
    f_capture_fault_q <= s1_move ? resolve_fault : riscv_pkg::DFAULT_NONE;
    f_capture_mmio_q <= s1_move ? resolve_is_mmio : bypass_mmio;
    if (f_capture_past_valid) begin
      p_capture_pulse : assert (s2_valid_q == f_capture_expected_q);
      p_bypass_one_cycle : assert (!f_bypass_expected_q || s2_valid_q);
      if (s2_valid_q) begin
        p_capture_payload :
        assert ({o_iss_out_rob_tag, o_iss_out_addr, o_iss_out_fault, o_iss_out_is_mmio,
                 o_iss_out_needs_sq, o_iss_out_is_sc, o_iss_out_is_cmo, o_iss_out_store_data,
                 o_iss_out_amo_rs2} ==
                {f_capture_op_q.tag, f_capture_addr_q, f_capture_fault_q, f_capture_mmio_q,
                 f_capture_op_q.needs_sq, f_capture_op_q.is_sc, f_capture_op_q.is_cmo,
                 f_capture_op_q.store_data, f_capture_op_q.amo_rs2});
      end
      if (o_iss_out_lq_capture_valid) begin
        p_lq_lookahead_valid : assert (f_pre_needs_lq_q);
        p_lq_lookahead_tag : assert (o_iss_out_rob_tag == f_pre_tag_q);
      end
      if (i_tlb_invalidate || i_tlb_flush.en || tlb_install || s1c_refill_valid_q || i_flush_all)
        p_no_bypass_on_update : assert (!iss_can_bypass);
      // A refusal resolves S1 only when S1's own request was accepted. One read
      // for a flushed op may predate a store that made the PTE valid.
      p_refusal_needs_own_walk :
      assert (!(walk_resp_for_s1 && (i_walk_resp.fault_kind != riscv_pkg::DFAULT_NONE)) ||
              s1_walk_asked_q);
      // walk_request_select takes the data VPN from o_walk_hold alone.
      p_walk_request_holds : assert (!o_walk_req_valid || o_walk_hold);
      // Such a refusal leaves the op in S1, still asking for its own walk.
      c_stale_refusal_dropped :
      cover (i_walk_resp_valid && (i_walk_resp.fault_kind != riscv_pkg::DFAULT_NONE) &&
             o_walk_req_valid && (i_walk_resp.vpn == o_walk_vpn));
      c_lq_lookahead_without_capture :
      cover (f_pre_needs_lq_q && !s2_valid_q && s1_valid_q && $past(
          i_rst_n && i_active && i_iss_valid && !s1_valid_q && !s0_valid_q && !iss_can_bypass
      ));
      cover (f_bypass_expected_q && o_iss_out_lq_capture_valid);
      cover (f_bypass_expected_q && o_iss_out_sq_capture_valid);
      cover (i_rst_n && !i_flush_all && s1_resolved && s1_killed && iss_can_bypass);
    end
  end
`endif

`ifdef DMMU_CAPTURE_LOCAL_PROOF
  // RVY: what S2 reports of the capability rules belongs to the op in S2: a
  // CHERI cause only for a capability op marked for it, as a page fault with
  // the VA and never MMIO; a tag clear only on a clean capability op; and no
  // capability op through the bypass.
`ifdef FROST_RVY
  if (riscv_pkg::RVY) begin : gen_rvy_capture
    iss_y_t f_capture_y_q;
    logic   f_capture_cheri_q;
    always_ff @(posedge i_clk) begin
      f_capture_y_q <= s1_move ? s1_y : iss_y;
      f_capture_cheri_q <= s1_move ? (gen_rvy_auth.s1_cheri_q || s1_range_denied) : i_iss_cheri;
      // An op its authority refused (i_iss_cheri) reaches no memory through
      // the MMU: it takes no bypass, asks for no walk while in S1, and leaves
      // S2 marked refused, as a fault, with its virtual address.
      if (f_capture_past_valid) begin
        p_rvy_cause_capture :
        assert (o_iss_out_y_fault == $past(s1_move ? resolve_y_fault : riscv_pkg::YPTE_FAULT_NONE));
        if (i_iss_cheri) p_rvy_refused_no_bypass : assert (!iss_can_bypass);
        if (i_iss_range_pending) p_rvy_wait_no_bypass : assert (!iss_can_bypass);
        p_rvy_walk_exact :
        assert (o_walk_req_valid == (s1_live && !s1_invalid && !walk_resp_for_s1 &&
                !s1_walk_asked_q && !i_tlb_invalidate && !tlb_hit[0] && !s1c_hit));
        // A newly occupied skid or S1 slot uses the live answer. Otherwise
        // it has the preceding cycle's result for the same operation.
        if (s0_valid_q) begin
          p_rvy_skid_owner :
          assert (s0_range_denied == ($past(
              s0_valid_q
          ) ? $past(
              s0_range_denied
          ) : ($past(
              i_iss_range_pending
          ) && i_range_denied)));
        end
        if (s1_valid_q) begin
          p_rvy_stage_owner :
          assert (s1_range_denied == (!$past(
              s1_can_load
          ) ? $past(
              s1_range_denied
          ) : $past(
              s1_take_s0
          ) ? $past(
              s0_range_denied
          ) : ($past(
              i_iss_range_pending
          ) && i_range_denied)));
          if (s1_range_denied) begin
            p_rvy_range_no_walk : assert (!o_walk_req_valid && !s1c_refill_cap);
            p_rvy_range_progress : assert (!s1_range_denied_q || s1_killed || s1_move);
          end
        end
        if (s2_valid_q) begin
          p_rvy_range_cause : assert (o_iss_out_range_denied == $past(s1_move && s1_range_denied));
          if (o_iss_out_range_denied)
            p_rvy_range_priority :
            assert (o_iss_out_cheri && !o_iss_out_is_mmio &&
                    o_iss_out_y_fault == riscv_pkg::YPTE_FAULT_NONE && !o_iss_out_y_load_clear);
        end
        c_rvy_skid_refused : cover (s1_move && s1_range_denied && $past(s1_take_s0));
        c_rvy_wait_killed : cover (s1_valid_q && s1_killed && s1_range_pending_q && i_range_denied);
        if (s1_valid_q && gen_rvy_auth.s1_cheri_q)
          p_rvy_refused_no_walk : assert (!o_walk_req_valid);
        if (s2_valid_q) p_rvy_refusal_follows_op : assert (o_iss_out_cheri == f_capture_cheri_q);
        if (s2_valid_q && o_iss_out_cheri)
          p_rvy_refused_leaves_as_fault :
          assert (o_iss_out_fault != riscv_pkg::DFAULT_NONE && o_iss_out_addr == f_capture_op_q.va);
      end
      if (f_capture_past_valid && s2_valid_q) begin
        p_rvy_bypass_not_cap : assert (!f_bypass_expected_q || !f_capture_y_q.cap);
        if (f_capture_y_q.cap) begin
          p_rvy_region_va : assert (s2_va_q == f_capture_op_q.va);
          if (o_iss_out_fault == riscv_pkg::DFAULT_NONE)
            p_rvy_region_pa :
            assert (riscv_pkg::XLEN'({s2_resolve_ppn_q, s2_va_q[11:0]}) == o_iss_out_addr);
          c_rvy_different_page :
          cover (o_iss_out_fault == riscv_pkg::DFAULT_NONE && o_iss_out_addr != s2_va_q);
        end
        if (o_iss_out_y_fault != riscv_pkg::YPTE_FAULT_NONE) begin
          p_rvy_cause_packet :
          assert (f_capture_y_q.cap && o_iss_out_fault == riscv_pkg::DFAULT_PAGE &&
                  o_iss_out_addr == f_capture_op_q.va && !o_iss_out_is_mmio);
        end
        if (o_iss_out_y_fault == riscv_pkg::YPTE_FAULT_STORE) begin
          p_rvy_store_cause_op : assert (f_capture_y_q.store_tag && f_capture_op_q.store_perms);
        end
        if (o_iss_out_y_fault == riscv_pkg::YPTE_FAULT_LOAD) begin
          p_rvy_load_cause_op : assert (f_capture_y_q.load_c);
        end
        p_rvy_clear_capture : assert (o_iss_out_y_load_clear == $past(s1_move && resolve_y_clear));
        if (o_iss_out_y_load_clear) begin
          p_rvy_clear_packet :
          assert (f_capture_y_q.cap && o_iss_out_fault == riscv_pkg::DFAULT_NONE);
        end
        p_rvy_cause_encoding : assert (o_iss_out_y_fault != 2'd3);
      end
      if (f_capture_past_valid) begin
        cover (s2_valid_q && o_iss_out_y_fault == riscv_pkg::YPTE_FAULT_STORE);
        cover (s2_valid_q && o_iss_out_y_fault == riscv_pkg::YPTE_FAULT_LOAD &&
               f_capture_op_q.store_perms);
        cover (s2_valid_q && o_iss_out_y_load_clear && f_capture_op_q.atomic);
      end
    end
  end
`endif
`endif

`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  // A cached translation takes priority over a matching walker response.
  cover_tlb_hit_with_walk_response :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      s1_move && tlb_hit[0] && walk_resp_for_s1 &&
      !s1_invalid && !(i_trap_misaligned && s1_misaligned));
  // A late fault from a discarded operation cannot fault the live one, on
  // another page or on the same page.
  cover_stale_walk_fault_with_live_op :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      s1_valid_q && !s1_killed && i_walk_resp_valid && !walk_resp_for_s1 &&
      (i_walk_resp.fault_kind != riscv_pkg::DFAULT_NONE));
  // Recovery discards an operation on its matching walk-response edge.
  cover_flush_on_walk_response :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      s1_killed && walk_resp_for_s1);
`endif
`endif

  `undef DMMU_TLB_CLEAN0
  `undef DMMU_S1C_CLEAN
  `undef DMMU_NO_DEVICE

endmodule : dmmu
