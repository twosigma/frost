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
 * Fully associative Sv39 TLB with superpages: 16 entries on each of the data
 * and instruction sides. Level-masked VPN compares cover 1 GiB, 2 MiB, and 4 KiB
 * pages. The lowest matching index wins; replacement uses a rotating pointer.
 *
 * Each entry carries the ASID it was installed under and the leaf's global bit.
 * A lookup hits an entry of its own ASID, or a global entry under any ASID.
 * A flush (riscv_pkg::tlb_flush_t) clears everything, one ASID's non-global
 * entries, the entries covering one page, or both filters together; a flush
 * wins over a simultaneous install from the old address space. See
 * cpu/README.md, "CSR writes".
 *
 * Store the configured physical PPN and a flag for nonzero PPN bits above
 * it. Return PA[PhysAddrBits-1:12], permissions, and per-entry permission/PMA
 * checks to the MMU. The MMU uses the high-PPN flag to reject leaves outside
 * the configured physical width.
 *
 * Svpbmt. Each entry keeps the leaf's PBMT field and returns it on a hit
 * (o_pbmt). NC and IO leaves over DDR covered by an alias use that alias's PPN;
 * the alias window is outside the PMA map, so the entry's field and stored
 * PPN mark it an NC or IO alias page, and the per-entry checks make it a
 * device page (the MMIO path, no L0 or L1D) without AMOs; fetch fails the PMA
 * check of the alias. A PMA leaf over the window stays an access fault. Over
 * low BRAM (memory without an alias) the checks apply the field the same way:
 * a device page, no AMOs, LR or SC, no instruction fetch. Over a device
 * window it changes nothing. The instruction side can also keep a no-alias
 * NC/IO leaf with its original PPN; PBMT refuses fetch after permission checks.
 *
 * RVY. A data-side entry (DATA_VERDICTS) also keeps the leaf's capability
 * field, PTE bits 58:55, and returns it raw on a hit (o_rvy). Each entry
 * checks its field against the live status bits alongside the primary VPN
 * match. Only the winning verdicts reach the data MMU. The instruction
 * side keeps no capability field.
 *
 * Lookups are combinational. Walks install on misses using the echoed VPN;
 * installs do not remove overlapping entries. Software that changes mappings
 * without SFENCE.VMA can observe prior translations, as the privileged spec
 * permits.
 */
module dtlb #(
    parameter int unsigned NUM_ENTRIES     = 16,
    parameter int unsigned NUM_PORTS       = 3,
    // Enable per-entry fetch checks (o_fetch_*); unused by the data MMU.
    parameter bit          FETCH_VERDICTS  = 1'b0,
    // Enable per-entry data permission and PMA checks; unused by the IMMU.
    parameter bit          DATA_VERDICTS   = 1'b1,
    // Select o_ppn and o_fetch_next_ppn through kept groups of a fixed depth
    // (the ITLB's PPN reaches the IMMU's registered PA through its resolver).
    parameter bit          PPN_SELECT_TREE = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    // Flush entries (see riscv_pkg::tlb_flush_t): everything, one ASID's
    // non-global entries, the entries covering a page, or both together.
    // Flush wins over a simultaneous install.
    input riscv_pkg::tlb_flush_t i_flush,

    // The ASID that lookups and installs use (satp.ASID).
    input logic [riscv_pkg::AsidBits-1:0] i_asid,

    // Install a walked leaf, tagged with i_asid unless it is global.
    // Data callers require DFAULT_NONE. An instruction caller may also supply
    // an ACCESS NC/IO leaf, whose permissions take priority over its PMA fault.
    input logic                 i_install_valid,
    input riscv_pkg::ptw_resp_t i_install,
    // RVY: the installed leaf's capability field (PTE bits 58:55).
    input logic [riscv_pkg::PteRvyBits-1:0] i_install_rvy = '0,

    // Combinational lookup ports.
    input logic [NUM_PORTS-1:0][riscv_pkg::Sv39VpnBits-1:0] i_lookup_vpn,
    output logic [NUM_PORTS-1:0] o_hit,
    output logic [NUM_PORTS-1:0][riscv_pkg::PhysAddrBits-13:0] o_ppn,  // PA[PhysAddrBits-1:12]
    output logic [NUM_PORTS-1:0] o_ppn_hi_nonzero,
    output logic [NUM_PORTS-1:0] o_perm_r,
    output logic [NUM_PORTS-1:0] o_perm_w,
    output logic [NUM_PORTS-1:0] o_perm_x,
    output logic [NUM_PORTS-1:0] o_perm_u,
    output logic [NUM_PORTS-1:0] o_perm_d,
    // Level of the hit entry (0 = 4 KiB, 1 = 2 MiB, 2 = 1 GiB): lets the
    // ITLB derive the next page's PA inside a superpage without a second
    // lookup.
    output logic [NUM_PORTS-1:0][1:0] o_level,
    // The hit entry's PBMT field (zero on a miss).
    output logic [NUM_PORTS-1:0][1:0] o_pbmt,
    // RVY: the hit entry's capability field. Zero on a miss, without RVY, and
    // with DATA_VERDICTS disabled (the instruction side keeps no field).
    output logic [NUM_PORTS-1:0][riscv_pkg::PteRvyBits-1:0] o_rvy,
`ifdef FROST_RVY
    // Data port zero resolves the issuing instruction. The other ports
    // probe scalar stores. The caller supplies the operation qualifiers.
    input logic i_yrge = 1'b0,
    input logic i_uyrg = 1'b0,
    input logic i_syrg = 1'b0,
    output logic o_y_store_refused,
    output logic o_y_load_stale,
    output logic o_y_load_clear,
`endif
    // Effective device page, including NC/IO mappings of memory and the uncached alias.
    output logic [NUM_PORTS-1:0] o_device_page,
    // Data permissions: stores require W and D; loads require R or X with
    // MXR. U pages require U mode or SUM; S pages reject U mode.
    // o_atomic_page checks PBMT and pma_atomic_ok on the zero-extended PA. Both
    // PMA outputs and o_perm_ok are clear on a miss or with DATA_VERDICTS
    // disabled. The ITLB disables these unused data checks.
    input logic [NUM_PORTS-1:0] i_perm_store,
    input logic i_perm_priv_u,
    input logic i_perm_sum,
    input logic i_perm_mxr,
    output logic [NUM_PORTS-1:0] o_perm_ok,
    output logic [NUM_PORTS-1:0] o_atomic_page,
    // A hit that passes the data checks for the port's access: o_perm_ok,
    // no PPN bits above the physical width, and the PMA check, which admits
    // a device window only when i_perm_atomic is clear. Each entry forms the
    // verdict before the winner selects it, so it is ready when o_hit is.
    input logic [NUM_PORTS-1:0] i_perm_atomic = '0,
    output logic [NUM_PORTS-1:0] o_clean_hit,
    // Data entry exports. Valid qualifies a live ASID/global tag and the
    // sampled permission context. Select the lowest level-masked match before
    // testing whole_leaf. Its registered PMA flags apply to every address in
    // that leaf only when whole_leaf is set. PPN is the stored leaf PPN.
    input logic i_verdict_invalidate,
    output logic [NUM_ENTRIES-1:0] o_entry_valid,
    output logic [NUM_ENTRIES-1:0][riscv_pkg::Sv39VpnBits-1:0] o_entry_vpn,
    output logic [NUM_ENTRIES-1:0][1:0] o_entry_level,
    output logic [NUM_ENTRIES-1:0][riscv_pkg::PhysAddrBits-13:0] o_entry_ppn,
    output logic [NUM_ENTRIES-1:0] o_entry_ppn_hi_nonzero,
    output logic [NUM_ENTRIES-1:0] o_entry_load_ok,
    output logic [NUM_ENTRIES-1:0] o_entry_store_ok,
    output logic [NUM_ENTRIES-1:0] o_entry_device,
    // Replay policy for the issue bypass is independent of the PMA verdict.
    output logic [NUM_ENTRIES-1:0] o_entry_pbmt_io,
    output logic [NUM_ENTRIES-1:0] o_entry_atomic_ok,
    output logic [NUM_ENTRIES-1:0] o_entry_whole_leaf,
    // With FETCH_VERDICTS, check each hit before selection:
    //   o_fetch_perm_fault: X is clear or U differs from i_fetch_priv_u.
    //   o_fetch_pma_bad: high PPN bits are nonzero or pma_fetch_ok fails.
    //   o_fetch_next_pma_bad: pma_fetch_ok fails for the zero-extended next
    //     page inside the superpage (levels 1 and 2). High PPN bits are
    //     checked separately by o_fetch_pma_bad.
    //   o_fetch_next_ok: the hit permits fetch, passes PMA, and contains
    //     the next 4 KiB page inside its superpage.
    //   o_fetch_next_ppn: the successor PPN, usable when o_fetch_next_ok is set.
    // These outputs are zero on a miss or when FETCH_VERDICTS is disabled.
    input logic i_fetch_priv_u,
    output logic [NUM_PORTS-1:0] o_fetch_perm_fault,
    output logic [NUM_PORTS-1:0] o_fetch_pma_bad,
    output logic [NUM_PORTS-1:0] o_fetch_next_pma_bad,
    output logic [NUM_PORTS-1:0] o_fetch_next_ok,
    output logic [NUM_PORTS-1:0][riscv_pkg::PhysAddrBits-13:0] o_fetch_next_ppn,
    // With PPN_SELECT_TREE, o_ppn in parts: the hit's stored PPN bits, zero
    // where a superpage takes VA bits, and whether the hit is a gigapage or a
    // megapage. o_ppn joins i_lookup_vpn's low 18 bits for a gigapage and its
    // low 9 bits for a megapage; o_fetch_next_ppn joins those of the next VPN.
    // Zero on a miss or without PPN_SELECT_TREE.
    output logic [NUM_PORTS-1:0][riscv_pkg::PhysAddrBits-13:0] o_ppn_own,
    output logic [NUM_PORTS-1:0] o_giga,
    output logic [NUM_PORTS-1:0] o_mega
);

  localparam int unsigned EntryIdxBits = (NUM_ENTRIES > 1) ? $clog2(NUM_ENTRIES) : 1;
  localparam int unsigned PpnBits = riscv_pkg::PhysAddrBits - 12;

  logic [NUM_ENTRIES-1:0] e_valid;
  logic [riscv_pkg::Sv39VpnBits-1:0] e_vpn[NUM_ENTRIES];
  logic [1:0] e_level[NUM_ENTRIES];
  logic [PpnBits-1:0] e_ppn[NUM_ENTRIES];
  logic [NUM_ENTRIES-1:0] e_ppn_hi_nonzero;
  logic [NUM_ENTRIES-1:0] e_r, e_w, e_x, e_u, e_d;
  // Svpbmt field. e_unc (NC or IO) and e_alias (NC or IO over the uncached
  // alias of DDR) are functions of the stored field and PPN only, so they
  // settle with the entry, before any lookup.
  logic [1:0] e_pbmt[NUM_ENTRIES];
  logic [NUM_ENTRIES-1:0] e_unc;
  logic [NUM_ENTRIES-1:0] e_alias;
  always_comb begin
    for (int e = 0; e < NUM_ENTRIES; e++) begin
      e_unc[e] = e_pbmt[e] != riscv_pkg::PbmtPma;
      e_alias[e] = e_unc[e] && riscv_pkg::pma_pbmt_alias_ok(riscv_pkg::XLEN'({e_ppn[e], 12'h000}));
    end
  end
  // Address-space tag: an entry hits for lookups under its ASID, or for every
  // ASID when it is global.
  logic [riscv_pkg::AsidBits-1:0] e_asid[NUM_ENTRIES];
  logic [NUM_ENTRIES-1:0] e_g;

  // The ASID test is the same for every port, so it sits beside the VPN
  // compares and joins the match as one more AND input.
  logic [NUM_ENTRIES-1:0] asid_ok;
  always_comb begin
    for (int e = 0; e < NUM_ENTRIES; e++) asid_ok[e] = e_g[e] || (e_asid[e] == i_asid);
  end

  // ---------------------------------------------------------------------------
  // Lookup: level-masked compare, lowest matching index wins.
  // ---------------------------------------------------------------------------
  // Keep VPN chunk compares separate, then select the lowest match one-hot
  // for the AND-OR result mux.
  (* keep = "true" *)logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] vpn2_eq;
  (* keep = "true" *)logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] vpn1_eq;
  (* keep = "true" *)logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] vpn0_eq;
  (* keep = "true" *)logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] match;
  (* keep = "true" *)logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] lowest_match;
  // Isolate the hit/miss reduction from priority-selected PPN and PMA
  // outputs. A miss starts a page walk in this cycle, so it must not inherit
  // the selected-entry mux depth through shared synthesis terms.
  localparam int unsigned HitGroups = (NUM_ENTRIES + 5) / 6;
  localparam int unsigned VerdictGroups = (NUM_ENTRIES + 2) / 3;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0][8:0] vpn_chunk_eq;
  (* keep = "true" *) logic [NUM_PORTS-1:0][HitGroups-1:0] hit_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_device_page;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_atomic_page;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_permissions;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_fetch_next_ok;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_fetch_perm_fault;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_fetch_pma_bad;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_fetch_next_pma_bad;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] device_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] atomic_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] permission_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] high_ppn_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0] leaf_clean;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] clean_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] fetch_perm_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] fetch_pma_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] fetch_next_pma_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][VerdictGroups-1:0] fetch_next_ok_groups;
  for (genvar p = 0; p < NUM_PORTS; p++) begin : gen_hit_port
    for (genvar e = 0; e < NUM_ENTRIES; e++) begin : gen_entry
      for (genvar c = 0; c < 9; c++) begin : gen_vpn_chunk
        assign vpn_chunk_eq[p][e][c] = i_lookup_vpn[p][3*c+:3] == e_vpn[e][3*c+:3];
      end
    end
    for (genvar g = 0; g < HitGroups; g++) begin : gen_hit_group
      localparam int unsigned Entries = (NUM_ENTRIES - 6 * g < 6) ? NUM_ENTRIES - 6 * g : 6;
      assign hit_groups[p][g] = |match[p][6*g+:Entries];
    end
    // Resolve each entry's permissions/PMA before the VPN winner arrives.
    // Three masked verdicts fit one LUT6; the final OR stays separate from
    // the priority decoder and the MMU's fault-selection logic.
    for (genvar g = 0; g < VerdictGroups; g++) begin : gen_verdict_group
      localparam int unsigned Entries = (NUM_ENTRIES - 3 * g < 3) ? NUM_ENTRIES - 3 * g : 3;
      assign device_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_device_page[p][3*g+:Entries]);
      assign atomic_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_atomic_page[p][3*g+:Entries]);
      assign permission_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_permissions[p][3*g+:Entries]);
      assign high_ppn_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          e_ppn_hi_nonzero[3*g+:Entries]);
      assign clean_groups[p][g] = |(lowest_match[p][3*g+:Entries] & leaf_clean[p][3*g+:Entries]);
      assign fetch_perm_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_fetch_perm_fault[p][3*g+:Entries]);
      assign fetch_pma_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_fetch_pma_bad[p][3*g+:Entries]);
      assign fetch_next_pma_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_fetch_next_pma_bad[p][3*g+:Entries]);
      assign fetch_next_ok_groups[p][g] = |(lowest_match[p][3*g+:Entries] &
          leaf_fetch_next_ok[p][3*g+:Entries]);
    end
  end
  always_comb begin
    for (int p = 0; p < NUM_PORTS; p++) begin
      for (int e = 0; e < NUM_ENTRIES; e++) begin
        vpn2_eq[p][e] = &vpn_chunk_eq[p][e][8:6];
        vpn1_eq[p][e] = &vpn_chunk_eq[p][e][5:3];
        vpn0_eq[p][e] = &vpn_chunk_eq[p][e][2:0];
        unique case (e_level[e])
          2'd2: match[p][e] = e_valid[e] && asid_ok[e] && vpn2_eq[p][e];
          2'd1: match[p][e] = e_valid[e] && asid_ok[e] && vpn2_eq[p][e] && vpn1_eq[p][e];
          default:
          match[p][e] = e_valid[e] && asid_ok[e] && vpn2_eq[p][e] && vpn1_eq[p][e] && vpn0_eq[p][e];
        endcase
      end
      for (int e = 0; e < NUM_ENTRIES; e++) begin
        lowest_match[p][e] = match[p][e] && !(|(match[p] & ((NUM_ENTRIES'(1) << e) - 1'b1)));
      end
    end
  end

  function automatic logic leaf_perm_ok(input logic store, input logic r, input logic w,
                                        input logic x, input logic u, input logic d);
    logic priv_ok;
    priv_ok = u ? (i_perm_priv_u || i_perm_sum) : !i_perm_priv_u;
    leaf_perm_ok = priv_ok && (store ? (w && d) : (r || (i_perm_mxr && x)));
  endfunction

  // The aligned next page inside a superpage: the lookup VPN's low field
  // plus one, shared by every entry of a port (o_fetch_next_pma_bad).
  logic [NUM_PORTS-1:0][17:0] next_vpn_low18;
  logic [NUM_PORTS-1:0][ 8:0] next_vpn_low9;
  always_comb begin
    for (int p = 0; p < NUM_PORTS; p++) begin
      next_vpn_low18[p] = FETCH_VERDICTS ? i_lookup_vpn[p][17:0] + 18'd1 : '0;
      next_vpn_low9[p]  = FETCH_VERDICTS ? i_lookup_vpn[p][8:0] + 9'd1 : '0;
    end
  end

  logic [NUM_PORTS-1:0][NUM_ENTRIES-1:0][PpnBits-1:0] leaf_ppn, leaf_next_ppn;
  always_comb begin
    for (int p = 0; p < NUM_PORTS; p++) begin
      for (int e = 0; e < NUM_ENTRIES; e++) begin
        logic [PpnBits-1:0] ppn, next_ppn;
        // For a superpage the low PPN bits come from the VA, as Sv39
        // specifies. The walker faults a misaligned superpage, so the
        // entry's own low PPN bits are zero.
        unique case (e_level[e])
          2'd2: begin
            ppn = {e_ppn[e][PpnBits-1:18], i_lookup_vpn[p][17:0]};
            next_ppn = {e_ppn[e][PpnBits-1:18], next_vpn_low18[p]};
          end
          2'd1: begin
            ppn = {e_ppn[e][PpnBits-1:9], i_lookup_vpn[p][8:0]};
            next_ppn = {e_ppn[e][PpnBits-1:9], next_vpn_low9[p]};
          end
          default: begin
            ppn = e_ppn[e];
            next_ppn = e_ppn[e];
          end
        endcase
        leaf_ppn[p][e] = ppn;
        leaf_next_ppn[p][e] = next_ppn;
        // NC or IO over low BRAM (memory without an alias): a device page
        // without AMOs. Over DDR the alias PPN already decodes as a device.
        // With an RVY tag table the looked-up page decides; the walk refuses
        // an NC or IO leaf that reaches the table, so it agrees with e_alias.
        leaf_device_page[p][e] = DATA_VERDICTS && ((riscv_pkg::RvyTagTable ?
            (e_unc[e] && riscv_pkg::pma_pbmt_alias_ok(riscv_pkg::XLEN'({ppn, 12'h000}))) :
            e_alias[e]) ||
            riscv_pkg::pma_device_ok(riscv_pkg::XLEN'({ppn, 12'h000})) ||
            (e_unc[e] && riscv_pkg::pma_atomic_ok(riscv_pkg::XLEN'({ppn, 12'h000}))));
        leaf_permissions[p][e] = DATA_VERDICTS &&
            leaf_perm_ok(i_perm_store[p], e_r[e], e_w[e], e_x[e], e_u[e], e_d[e]);
        leaf_atomic_page[p][e] = DATA_VERDICTS && !e_unc[e] &&
            riscv_pkg::pma_atomic_ok(riscv_pkg::XLEN'({ppn, 12'h000}));
        leaf_clean[p][e] = leaf_permissions[p][e] && !e_ppn_hi_nonzero[e] &&
            (leaf_atomic_page[p][e] || (leaf_device_page[p][e] && !i_perm_atomic[p]));
        // Instruction fetch from an NC or IO page is an access fault.
        leaf_fetch_next_ok[p][e] = FETCH_VERDICTS && e_x[e] && !e_unc[e] &&
            (e_u[e] == i_fetch_priv_u) && !e_ppn_hi_nonzero[e] &&
            riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({ppn, 12'h000})) &&
            (((e_level[e] == 2'd2) && !(&i_lookup_vpn[p][17:0])) ||
             ((e_level[e] == 2'd1) && !(&i_lookup_vpn[p][8:0])));
        leaf_fetch_perm_fault[p][e] = FETCH_VERDICTS && !(e_x[e] && (e_u[e] == i_fetch_priv_u));
        leaf_fetch_pma_bad[p][e] = FETCH_VERDICTS && (e_ppn_hi_nonzero[e] || e_unc[e] ||
            !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({ppn, 12'h000})));
        leaf_fetch_next_pma_bad[p][e] = FETCH_VERDICTS && (e_unc[e] ||
            !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({next_ppn, 12'h000})));
      end
    end
  end

  // The tree select's terms and outputs (PPN_SELECT_TREE), formed below.
  localparam int unsigned PpnGroups = (NUM_ENTRIES + 2) / 3;
  logic [NUM_PORTS-1:0][PpnBits-1:0] tree_ppn, tree_next_ppn;
  (* keep = "true" *) logic [NUM_ENTRIES-1:0] e_giga, e_mega;
  (* keep = "true" *) logic [NUM_ENTRIES-1:0][PpnBits-1:0] e_ppn_own;
  (* keep = "true" *) logic [NUM_PORTS-1:0][PpnBits-1:0][PpnGroups-1:0] ppn_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][PpnGroups-1:0] giga_groups, mega_groups;
  (* keep = "true" *) logic [NUM_PORTS-1:0][PpnBits-1:0] ppn_own;
  (* keep = "true" *) logic [NUM_PORTS-1:0] giga_sel, mega_sel;
  always_comb begin
    for (int p = 0; p < NUM_PORTS; p++) begin
      o_hit[p] = |hit_groups[p];
      o_ppn[p] = '0;
      o_device_page[p] = |device_groups[p];
      o_perm_ok[p] = |permission_groups[p];
      o_atomic_page[p] = |atomic_groups[p];
      o_ppn_hi_nonzero[p] = |high_ppn_groups[p];
      o_clean_hit[p] = |clean_groups[p];
      o_perm_r[p] = 1'b0;
      o_perm_w[p] = 1'b0;
      o_perm_x[p] = 1'b0;
      o_perm_u[p] = 1'b0;
      o_perm_d[p] = 1'b0;
      o_level[p] = 2'd0;
      o_pbmt[p] = 2'd0;
      o_fetch_perm_fault[p] = |fetch_perm_groups[p];
      o_fetch_pma_bad[p] = |fetch_pma_groups[p];
      o_fetch_next_pma_bad[p] = |fetch_next_pma_groups[p];
      o_fetch_next_ok[p] = |fetch_next_ok_groups[p];
      o_fetch_next_ppn[p] = '0;
      for (int e = 0; e < NUM_ENTRIES; e++) begin
        if (!PPN_SELECT_TREE) o_ppn[p] |= {PpnBits{lowest_match[p][e]}} & leaf_ppn[p][e];
        o_perm_r[p] |= lowest_match[p][e] && e_r[e];
        o_perm_w[p] |= lowest_match[p][e] && e_w[e];
        o_perm_x[p] |= lowest_match[p][e] && e_x[e];
        o_perm_u[p] |= lowest_match[p][e] && e_u[e];
        o_perm_d[p] |= lowest_match[p][e] && e_d[e];
        o_level[p] |= {2{lowest_match[p][e]}} & e_level[e];
        o_pbmt[p] |= {2{lowest_match[p][e]}} & e_pbmt[e];
        if (FETCH_VERDICTS && !PPN_SELECT_TREE) begin
          o_fetch_next_ppn[p] |= {PpnBits{lowest_match[p][e]}} & leaf_next_ppn[p][e];
        end
      end
      if (PPN_SELECT_TREE) begin
        o_ppn[p] = tree_ppn[p];
        if (FETCH_VERDICTS) o_fetch_next_ppn[p] = tree_next_ppn[p];
      end
    end
  end

  // The tree select. A superpage takes its low PPN bits from the VA (from
  // the VA's successor for o_fetch_next_ppn), so each PPN bit ORs the stored
  // bits of the entries that supply it, three entries to a kept group, and
  // the VA bits join last through one select for each superpage size. The
  // result equals the plain select for every input.
  if (PPN_SELECT_TREE) begin : gen_ppn_tree
    // Stored bits that reach the select: an entry's own PPN bits, without
    // the low bits a superpage takes from the VA.
    for (genvar e = 0; e < NUM_ENTRIES; e++) begin : gen_entry
      assign e_giga[e] = e_level[e] == 2'd2;
      assign e_mega[e] = e_level[e] == 2'd1;
      for (genvar b = 0; b < PpnBits; b++) begin : gen_bit
        assign e_ppn_own[e][b] = e_ppn[e][b] && !(b < 18 && e_giga[e]) && !(b < 9 && e_mega[e]);
      end
    end
    for (genvar p = 0; p < NUM_PORTS; p++) begin : gen_port
      for (genvar g = 0; g < PpnGroups; g++) begin : gen_group
        // A short last group repeats its first entry.
        localparam int unsigned E0 = 3 * g;
        localparam int unsigned E1 = (3 * g + 1 < NUM_ENTRIES) ? 3 * g + 1 : 3 * g;
        localparam int unsigned E2 = (3 * g + 2 < NUM_ENTRIES) ? 3 * g + 2 : 3 * g;
        for (genvar b = 0; b < PpnBits; b++) begin : gen_bit
          assign ppn_groups[p][b][g] = (lowest_match[p][E0] && e_ppn_own[E0][b]) ||
              (lowest_match[p][E1] && e_ppn_own[E1][b]) ||
              (lowest_match[p][E2] && e_ppn_own[E2][b]);
        end
        assign giga_groups[p][g] = (lowest_match[p][E0] && e_giga[E0]) ||
            (lowest_match[p][E1] && e_giga[E1]) || (lowest_match[p][E2] && e_giga[E2]);
        assign mega_groups[p][g] = (lowest_match[p][E0] && e_mega[E0]) ||
            (lowest_match[p][E1] && e_mega[E1]) || (lowest_match[p][E2] && e_mega[E2]);
      end
      assign giga_sel[p] = |giga_groups[p];
      assign mega_sel[p] = |mega_groups[p];
      for (genvar b = 0; b < PpnBits; b++) begin : gen_bit
        assign ppn_own[p][b] = |ppn_groups[p][b];
        if (b < 9) begin : gen_low
          assign tree_ppn[p][b] = ppn_own[p][b] ||
              ((giga_sel[p] || mega_sel[p]) && i_lookup_vpn[p][b]);
          assign tree_next_ppn[p][b] = ppn_own[p][b] || (giga_sel[p] && next_vpn_low18[p][b]) ||
              (mega_sel[p] && next_vpn_low9[p][b]);
        end else if (b < 18) begin : gen_mid
          assign tree_ppn[p][b] = ppn_own[p][b] || (giga_sel[p] && i_lookup_vpn[p][b]);
          assign tree_next_ppn[p][b] = ppn_own[p][b] || (giga_sel[p] && next_vpn_low18[p][b]);
        end else begin : gen_high
          assign tree_ppn[p][b] = ppn_own[p][b];
          assign tree_next_ppn[p][b] = ppn_own[p][b];
        end
      end
    end
  end else begin : gen_no_ppn_tree
    assign tree_ppn = '0;
    assign tree_next_ppn = '0;
    assign e_giga = '0;
    assign e_mega = '0;
    assign e_ppn_own = '0;
    assign ppn_groups = '0;
    assign giga_groups = '0;
    assign mega_groups = '0;
    assign ppn_own = '0;
    assign giga_sel = '0;
    assign mega_sel = '0;
  end
  assign o_ppn_own = ppn_own;
  assign o_giga = giga_sel;
  assign o_mega = mega_sel;

  // ---------------------------------------------------------------------------
  // Install / invalidate. Rotating replacement pointer.
  // ---------------------------------------------------------------------------
  logic [EntryIdxBits-1:0] repl_ptr_q;

  // Entries a flush removes. The flush command comes from registers that
  // hold still for the cycles of the flush window, so this compare is not on
  // a lookup path. Page match is level-masked: a flush for a page also removes
  // a 2 MiB or 1 GiB entry that covers it. An ASID flush spares global entries.
  logic [ NUM_ENTRIES-1:0] flush_kill;
  always_comb begin
    for (int e = 0; e < NUM_ENTRIES; e++) begin
      logic covers, asid_hit;
      unique case (e_level[e])
        2'd2:    covers = (e_vpn[e][26:18] == i_flush.vpn[26:18]);
        2'd1:    covers = (e_vpn[e][26:9] == i_flush.vpn[26:9]);
        default: covers = (e_vpn[e] == i_flush.vpn);
      endcase
      asid_hit = !e_g[e] && (e_asid[e] == i_flush.asid);
      flush_kill[e] = i_flush.en && e_valid[e] && (!i_flush.use_va || covers) &&
          (!i_flush.use_asid || asid_hit);
    end
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      e_valid <= '0;
      repl_ptr_q <= '0;
    end else if (i_flush.en) begin
      e_valid <= e_valid & ~flush_kill;
    end else if (i_install_valid) begin
      e_valid[repl_ptr_q] <= 1'b1;
      e_asid[repl_ptr_q] <= i_asid;
      e_g[repl_ptr_q] <= i_install.perm_g;
      e_vpn[repl_ptr_q] <= i_install.vpn;
      e_level[repl_ptr_q] <= i_install.level;
      e_ppn[repl_ptr_q] <= i_install.ppn[PpnBits-1:0];
      e_ppn_hi_nonzero[repl_ptr_q] <= |(riscv_pkg::XLEN'(i_install.ppn) >> PpnBits);
      e_r[repl_ptr_q] <= i_install.perm_r;
      e_w[repl_ptr_q] <= i_install.perm_w;
      e_x[repl_ptr_q] <= i_install.perm_x;
      e_u[repl_ptr_q] <= i_install.perm_u;
      e_d[repl_ptr_q] <= i_install.perm_d;
      e_pbmt[repl_ptr_q] <= i_install.pbmt;
      repl_ptr_q <= repl_ptr_q + 1'b1;
    end
  end

  // A superpage can contain a PMA window even when both of its ends are
  // unmapped. Check both boundaries of every populated data region at refill.
  typedef logic [riscv_pkg::XLEN-1:0] pma_addr_t;
  function automatic logic splits_region(input pma_addr_t first_pa, input pma_addr_t last_pa,
                                         input pma_addr_t base, input pma_addr_t limit);
    splits_region = base < limit && ((first_pa < base && base <= last_pa) ||
                                     (first_pa < limit && limit <= last_pa));
  endfunction

  if (DATA_VERDICTS) begin : gen_entry_verdicts
    pma_addr_t install_pa, offset_mask, first_pa, last_pa;
    logic install_device, install_atomic, install_whole_leaf;
    logic [2:0] perm_context, perm_context_q;
    assign perm_context = {i_perm_priv_u, i_perm_sum, i_perm_mxr};
    always_ff @(posedge i_clk) perm_context_q <= perm_context;
    assign o_entry_valid = e_valid & asid_ok &
        {NUM_ENTRIES{perm_context_q == perm_context && !i_verdict_invalidate && !i_flush.en}};
    assign o_entry_ppn_hi_nonzero = e_ppn_hi_nonzero;

    assign install_pa = riscv_pkg::XLEN'({i_install.ppn[PpnBits-1:0], 12'b0});
    always_comb begin
      case (i_install.level)
        2'd2: offset_mask = 64'h3fff_ffff;
        2'd1: offset_mask = 64'h001f_ffff;
        default: offset_mask = '0;  // S1 checks one page base for a 4 KiB entry.
      endcase
    end
    assign first_pa = install_pa & ~offset_mask;
    assign last_pa = install_pa | offset_mask;
    assign install_whole_leaf =
        !(splits_region(first_pa, last_pa, riscv_pkg::DdrBase, riscv_pkg::PmaCachedLimit) ||
          splits_region(first_pa, last_pa, riscv_pkg::PmaUncachedBase,
                        riscv_pkg::PmaUncachedLimit) ||
          splits_region(first_pa, last_pa, riscv_pkg::PmaDevice0Base, riscv_pkg::PmaDevice0Limit) ||
          splits_region(first_pa, last_pa, riscv_pkg::PmaDevice1Base, riscv_pkg::PmaDevice1Limit) ||
          splits_region(first_pa, last_pa, riscv_pkg::PmaDevice2Base, riscv_pkg::PmaDevice2Limit) ||
          splits_region(first_pa, last_pa, riscv_pkg::DdrBase + riscv_pkg::PbmtAliasOffset,
                        riscv_pkg::PbmtAliasCoverLimit + riscv_pkg::PbmtAliasOffset));
    assign install_atomic = i_install.pbmt == riscv_pkg::PbmtPma &&
        riscv_pkg::pma_atomic_ok(install_pa);
    assign install_device = riscv_pkg::pma_device_ok(install_pa) ||
        (i_install.pbmt != riscv_pkg::PbmtPma &&
         (riscv_pkg::pma_atomic_ok(install_pa) || riscv_pkg::pma_pbmt_alias_ok(install_pa)));

    for (genvar e = 0; e < NUM_ENTRIES; e++) begin : gen_entry
      assign o_entry_vpn[e]   = e_vpn[e];
      assign o_entry_level[e] = e_level[e];
      assign o_entry_ppn[e]   = e_ppn[e];
      assign o_entry_pbmt_io[e] = e_pbmt[e] == riscv_pkg::PbmtIo;
      always_ff @(posedge i_clk) begin
        if (!i_flush.en && i_install_valid && repl_ptr_q == EntryIdxBits'(e)) begin
          o_entry_load_ok[e] <= leaf_perm_ok(1'b0, i_install.perm_r, i_install.perm_w,
              i_install.perm_x, i_install.perm_u, i_install.perm_d);
          o_entry_store_ok[e] <= leaf_perm_ok(1'b1, i_install.perm_r, i_install.perm_w,
              i_install.perm_x, i_install.perm_u, i_install.perm_d);
          o_entry_device[e] <= install_device;
          o_entry_atomic_ok[e] <= install_atomic;
          o_entry_whole_leaf[e] <= install_whole_leaf;
        end else if (perm_context != perm_context_q) begin
          o_entry_load_ok[e]  <= leaf_perm_ok(1'b0, e_r[e], e_w[e], e_x[e], e_u[e], e_d[e]);
          o_entry_store_ok[e] <= leaf_perm_ok(1'b1, e_r[e], e_w[e], e_x[e], e_u[e], e_d[e]);
        end
      end
    end
  end else begin : gen_no_entry_verdicts
    assign o_entry_valid = '0;
    assign o_entry_vpn = '0;
    assign o_entry_level = '0;
    assign o_entry_ppn = '0;
    assign o_entry_ppn_hi_nonzero = '0;
    assign o_entry_load_ok = '0;
    assign o_entry_store_ok = '0;
    assign o_entry_device = '0;
    assign o_entry_pbmt_io = '0;
    assign o_entry_atomic_ok = '0;
    assign o_entry_whole_leaf = '0;
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // Lookup references read entry state, which is arbitrary before reset.
  logic lookup_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) lookup_reset_seen_q <= 1'b1;
`endif
  // Reference lookup: the priority chain in which the lowest matching index
  // wins. The select tree above must give the same result for every lookup.
  for (genvar gp = 0; gp < NUM_PORTS; gp++) begin : gen_lookup_reference
    logic [NUM_ENTRIES-1:0] ref_match;
    logic [PpnBits-1:0] ref_ppn, ref_next_ppn;
    logic ref_device_page, ref_ppn_hi_nonzero, ref_r, ref_w, ref_x, ref_u, ref_d;
    logic ref_perm_ok, ref_atomic_page;
    logic ref_fetch_perm_fault, ref_fetch_pma_bad, ref_fetch_next_pma_bad, ref_fetch_next_ok;
    logic [1:0] ref_level, ref_pbmt;
    logic [PpnBits-1:0] ref_own;
    logic ref_giga, ref_mega;
    always_comb begin
      ref_ppn = '0;
      ref_own = '0;
      ref_giga = 1'b0;
      ref_mega = 1'b0;
      ref_next_ppn = '0;
      ref_device_page = 1'b0;
      ref_ppn_hi_nonzero = 1'b0;
      {ref_r, ref_w, ref_x, ref_u, ref_d} = '0;
      ref_perm_ok = 1'b0;
      ref_atomic_page = 1'b0;
      ref_level = 2'd0;
      ref_pbmt = 2'd0;
      ref_fetch_perm_fault = 1'b0;
      ref_fetch_pma_bad = 1'b0;
      ref_fetch_next_pma_bad = 1'b0;
      ref_fetch_next_ok = 1'b0;
      for (int e = NUM_ENTRIES - 1; e >= 0; e--) begin
        case (e_level[e])
          2'd2:
          ref_match[e] = e_valid[e] && (e_g[e] || e_asid[e] == i_asid) &&
              i_lookup_vpn[gp][26:18] == e_vpn[e][26:18];
          2'd1:
          ref_match[e] = e_valid[e] && (e_g[e] || e_asid[e] == i_asid) &&
              i_lookup_vpn[gp][26:9] == e_vpn[e][26:9];
          default:
          ref_match[e] = e_valid[e] && (e_g[e] || e_asid[e] == i_asid) &&
              i_lookup_vpn[gp] == e_vpn[e];
        endcase
        if (ref_match[e]) begin
          unique case (e_level[e])
            2'd2: begin
              ref_ppn = {e_ppn[e][PpnBits-1:18], i_lookup_vpn[gp][17:0]};
              ref_next_ppn = {e_ppn[e][PpnBits-1:18], 18'(i_lookup_vpn[gp][17:0] + 18'd1)};
            end
            2'd1: begin
              ref_ppn = {e_ppn[e][PpnBits-1:9], i_lookup_vpn[gp][8:0]};
              ref_next_ppn = {e_ppn[e][PpnBits-1:9], 9'(i_lookup_vpn[gp][8:0] + 9'd1)};
            end
            default: begin
              ref_ppn = e_ppn[e];
              ref_next_ppn = e_ppn[e];
            end
          endcase
          ref_pbmt = e_pbmt[e];
          // Svpbmt: NC or IO over the alias or over memory without an alias
          // (low BRAM) is a device page without AMOs, and never fetchable.
          ref_device_page = DATA_VERDICTS &&
              (riscv_pkg::pma_device_ok(riscv_pkg::XLEN'({ref_ppn, 12'h000})) ||
               (riscv_pkg::RvyTagTable ?
                (e_unc[e] && riscv_pkg::pma_pbmt_alias_ok(riscv_pkg::XLEN'({ref_ppn, 12'h000}))) :
                e_alias[e]) ||
               (e_unc[e] && riscv_pkg::pma_memory_ok(riscv_pkg::XLEN'({ref_ppn, 12'h000}))));
          ref_ppn_hi_nonzero = e_ppn_hi_nonzero[e];
          {ref_r, ref_w, ref_x, ref_u, ref_d} = {e_r[e], e_w[e], e_x[e], e_u[e], e_d[e]};
          ref_perm_ok = DATA_VERDICTS &&
              (e_u[e] ? (i_perm_priv_u || i_perm_sum) : !i_perm_priv_u) &&
              (i_perm_store[gp] ? (e_w[e] && e_d[e]) : (e_r[e] || (i_perm_mxr && e_x[e])));
          ref_atomic_page = DATA_VERDICTS && !e_unc[e] &&
              riscv_pkg::pma_atomic_ok(riscv_pkg::XLEN'({ref_ppn, 12'h000}));
          ref_level = e_level[e];
          ref_giga = e_level[e] == 2'd2;
          ref_mega = e_level[e] == 2'd1;
          ref_own = e_ppn[e];
          if (ref_giga) ref_own[17:0] = '0;
          if (ref_mega) ref_own[8:0] = '0;
          // Reference fetch checks use the selected entry's fields.
          ref_fetch_perm_fault = !(e_x[e] && (e_u[e] == i_fetch_priv_u));
          ref_fetch_pma_bad = e_ppn_hi_nonzero[e] || e_unc[e] ||
              !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({ref_ppn, 12'h000}));
          ref_fetch_next_pma_bad = e_unc[e] ||
              !riscv_pkg::pma_fetch_ok(riscv_pkg::XLEN'({ref_next_ppn, 12'h000}));
          ref_fetch_next_ok = !ref_fetch_perm_fault && !ref_fetch_pma_bad &&
              (((ref_level == 2'd2) && !(&i_lookup_vpn[gp][17:0])) ||
               ((ref_level == 2'd1) && !(&i_lookup_vpn[gp][8:0])));
        end
      end
    end
    always_ff @(posedge i_clk) begin
`ifdef FORMAL
      if (1'b1) begin
`else
      if (lookup_reset_seen_q) begin
`endif
      // Leave this generated assertion unnamed for Yosys's frontend.
      assert (match[gp] == ref_match && o_hit[gp] == (|ref_match));
      assert ({o_ppn[gp], o_device_page[gp], o_ppn_hi_nonzero[gp], o_perm_r[gp], o_perm_w[gp],
               o_perm_x[gp], o_perm_u[gp], o_perm_d[gp], o_level[gp], o_perm_ok[gp],
               o_atomic_page[gp], o_pbmt[gp]} ==
              {ref_ppn, ref_device_page, ref_ppn_hi_nonzero, ref_r, ref_w, ref_x, ref_u, ref_d,
               ref_level, ref_perm_ok, ref_atomic_page, ref_pbmt});
      // The clean-hit verdict is the hit's data checks.
      assert (o_clean_hit[gp] == (o_hit[gp] && o_perm_ok[gp] && !o_ppn_hi_nonzero[gp] &&
          (o_atomic_page[gp] || (o_device_page[gp] && !i_perm_atomic[gp]))));
      // The parts of the selected PPN, for a user that joins the VA bits.
      assert ({o_ppn_own[gp], o_giga[gp], o_mega[gp]} ==
              (PPN_SELECT_TREE ? {ref_own, ref_giga, ref_mega} : '0));
      if (FETCH_VERDICTS) begin
        assert ({o_fetch_perm_fault[gp], o_fetch_pma_bad[gp], o_fetch_next_pma_bad[gp],
                 o_fetch_next_ok[gp], o_fetch_next_ppn[gp]} ==
                {ref_fetch_perm_fault, ref_fetch_pma_bad, ref_fetch_next_pma_bad,
                 ref_fetch_next_ok, ref_next_ppn});
      end
      end
    end
  end
`endif

`ifdef DTLB_ENTRY_VERDICT_PROOF
  // One arbitrary slot, lookup and access class. The first edge requires reset.
  (* anyconst *) logic [EntryIdxBits-1:0] f_slot;
  logic f_started = 1'b0;
  logic f_priv_u_q, f_sum_q, f_mxr_q;
  logic [riscv_pkg::AsidBits-1:0] f_asid_q;
  initial assume (!i_rst_n);
  always_ff @(posedge i_clk) begin
    f_started <= 1'b1;
    {f_priv_u_q, f_sum_q, f_mxr_q, f_asid_q} <= {i_perm_priv_u, i_perm_sum, i_perm_mxr, i_asid};
  end

  pma_addr_t f_base_pa;
  logic [1:0] f_level;
  assign f_level = e_level[f_slot];
  assign f_base_pa = riscv_pkg::XLEN'({e_ppn[f_slot], 12'b0});
  // A boundary cuts a leaf if it shares its upper PPN bits and has a
  // nonzero offset. A limit exactly at the next leaf is outside this one.
  function automatic logic f_boundary_inside(input logic [1:0] level,
                                             input pma_addr_t pa, input pma_addr_t addr);
    case (level)
      2'd2: f_boundary_inside = addr[63:30] == pa[63:30] && (|addr[29:0]);
      2'd1: f_boundary_inside = addr[63:21] == pa[63:21] && (|addr[20:0]);
      default: f_boundary_inside = 1'b0;
    endcase
  endfunction

  function automatic logic f_region_cut(input logic [1:0] level,
                                        input pma_addr_t pa, input pma_addr_t base,
                                        input pma_addr_t limit);
    f_region_cut = limit > base &&
        (f_boundary_inside(level, pa, base) || f_boundary_inside(level, pa, limit));
  endfunction

  logic f_whole_leaf, f_priv_ok, f_valid, f_hit, f_perm_ok, f_clean;
  logic f_uniform_pma;
  assign f_uniform_pma =
      !(f_region_cut(f_level, f_base_pa, riscv_pkg::DdrBase, riscv_pkg::PmaCachedLimit) ||
      f_region_cut(f_level, f_base_pa, riscv_pkg::PmaUncachedBase, riscv_pkg::PmaUncachedLimit) ||
      f_region_cut(f_level, f_base_pa, riscv_pkg::PmaDevice0Base, riscv_pkg::PmaDevice0Limit) ||
      f_region_cut(f_level, f_base_pa, riscv_pkg::PmaDevice1Base, riscv_pkg::PmaDevice1Limit) ||
      f_region_cut(f_level, f_base_pa, riscv_pkg::PmaDevice2Base, riscv_pkg::PmaDevice2Limit));
  assign f_whole_leaf = f_uniform_pma &&
      !f_region_cut(f_level, f_base_pa, riscv_pkg::DdrBase + riscv_pkg::PbmtAliasOffset,
                    riscv_pkg::PbmtAliasCoverLimit + riscv_pkg::PbmtAliasOffset);
  assign f_priv_ok = e_u[f_slot] ? (f_priv_u_q || f_sum_q) : !f_priv_u_q;
  assign f_valid = e_valid[f_slot] && (e_g[f_slot] || e_asid[f_slot] == i_asid) &&
      !i_verdict_invalidate && !i_flush.en &&
      {i_perm_priv_u, i_perm_sum, i_perm_mxr} == {f_priv_u_q, f_sum_q, f_mxr_q};
  assign f_hit = o_entry_valid[f_slot] && o_entry_whole_leaf[f_slot] && lowest_match[0][f_slot];

  assign f_perm_ok = i_perm_store[0] ? o_entry_store_ok[f_slot] : o_entry_load_ok[f_slot];
  assign f_clean = f_perm_ok && !o_entry_ppn_hi_nonzero[f_slot] &&
      (o_entry_atomic_ok[f_slot] || (o_entry_device[f_slot] && !i_perm_atomic[0]));

  logic [PpnBits-1:0] f_access_ppn;
  pma_addr_t f_access_pa;
  assign f_access_pa = riscv_pkg::XLEN'({f_access_ppn, 12'b0});
  always_comb begin
    f_access_ppn = o_entry_ppn[f_slot];
    case (o_entry_level[f_slot])
      2'd2: f_access_ppn[17:0] = i_lookup_vpn[0][17:0];
      2'd1: f_access_ppn[8:0] = i_lookup_vpn[0][8:0];
      default: ;
    endcase
  end

  always_ff @(posedge i_clk) begin
    if (f_started) begin
      p_export_valid : assert (o_entry_valid[f_slot] == f_valid);
      if ($past(!i_rst_n || flush_kill[f_slot])) begin
        p_export_removed : assert (!o_entry_valid[f_slot]);
      end
      if (e_valid[f_slot]) begin
        p_export_tag : assert ({o_entry_vpn[f_slot], o_entry_ppn[f_slot], o_entry_level[f_slot],
            o_entry_ppn_hi_nonzero[f_slot]} == {e_vpn[f_slot], e_ppn[f_slot], e_level[f_slot],
            e_ppn_hi_nonzero[f_slot]});
        p_export_load : assert (o_entry_load_ok[f_slot] ==
            (f_priv_ok && (e_r[f_slot] || (f_mxr_q && e_x[f_slot]))));
        p_export_store : assert (o_entry_store_ok[f_slot] ==
            (f_priv_ok && e_w[f_slot] && e_d[f_slot]));
        p_export_region : assert (o_entry_whole_leaf[f_slot] == f_whole_leaf);
        p_export_device : assert (o_entry_device[f_slot] == (riscv_pkg::pma_device_ok(f_base_pa) ||
            (e_pbmt[f_slot] != riscv_pkg::PbmtPma && (riscv_pkg::pma_memory_ok(f_base_pa) ||
            riscv_pkg::pma_pbmt_alias_ok(f_base_pa)))));
        p_export_atomic : assert (o_entry_atomic_ok[f_slot] ==
            (e_pbmt[f_slot] == riscv_pkg::PbmtPma && riscv_pkg::pma_atomic_ok(f_base_pa)));
      end
      // The alias can end inside a gigapage at the tag table. Even on
      // mixed leaves, check S1 against the physical page at this offset.
      if (o_entry_valid[f_slot]) begin
        p_lookup_pma : assert ({leaf_device_page[0][f_slot], leaf_atomic_page[0][f_slot]} == {
            riscv_pkg::pma_device_ok(f_access_pa) || (e_pbmt[f_slot] != riscv_pkg::PbmtPma &&
            (riscv_pkg::pma_memory_ok(f_access_pa) || riscv_pkg::pma_pbmt_alias_ok(f_access_pa))),
            e_pbmt[f_slot] == riscv_pkg::PbmtPma && riscv_pkg::pma_atomic_ok(f_access_pa)});
      end
      if (o_entry_valid[f_slot] && o_entry_whole_leaf[f_slot]) begin
        p_export_leaf : assert ({f_perm_ok, o_entry_device[f_slot],
            o_entry_atomic_ok[f_slot], f_access_ppn} ==
            {leaf_permissions[0][f_slot], leaf_device_page[0][f_slot], leaf_atomic_page[0][f_slot],
            leaf_ppn[0][f_slot]});
      end
      if (f_hit) begin
        p_export_winner : assert ({o_hit[0], o_ppn[0], o_ppn_hi_nonzero[0], o_perm_ok[0],
            o_device_page[0], o_atomic_page[0], o_clean_hit[0]} ==
            {1'b1, f_access_ppn, o_entry_ppn_hi_nonzero[f_slot], f_perm_ok,
            o_entry_device[f_slot], o_entry_atomic_ok[f_slot], f_clean});
      end
      c_export_sum : cover (f_hit && o_entry_load_ok[f_slot] && e_u[f_slot] && !i_perm_priv_u &&
          i_perm_sum && e_r[f_slot] && $past(i_rst_n && !i_perm_priv_u && !f_priv_u_q &&
          i_perm_sum && !f_sum_q && e_valid[f_slot] && !i_install_valid &&
          !o_entry_load_ok[f_slot]));
      c_export_sfence : cover (f_hit && $past(i_rst_n && i_flush.en && i_flush.use_va &&
          i_verdict_invalidate && e_valid[f_slot] && !flush_kill[f_slot]));
      c_export_asid : cover (f_hit && !e_g[f_slot] && $past(i_rst_n && i_verdict_invalidate &&
          i_asid != f_asid_q && i_asid == e_asid[f_slot] && e_valid[f_slot] && !i_install_valid));
      c_export_mixed : cover (o_entry_valid[f_slot] && lowest_match[0][f_slot] &&
          e_level[f_slot] == 2'd1 && !o_entry_whole_leaf[f_slot] && f_base_pa[63:21] == '0);
      c_export_user : cover (f_hit && i_perm_priv_u && e_u[f_slot] &&
          o_entry_load_ok[f_slot] && o_clean_hit[0] && !i_perm_store[0]);
      c_export_mega : cover (f_hit && f_level == 2'd1 && o_clean_hit[0] &&
          i_lookup_vpn[0][8:0] != o_entry_vpn[f_slot][8:0]);
`ifdef DTLB_256M_NO_ALIAS_PROOF
      p_export_small_map : assert (riscv_pkg::DdrCapacityLog2Bytes == 28 &&
          !riscv_pkg::PbmtAliasEnabled);
      c_export_ddr_boundary : cover (o_entry_valid[f_slot] && lowest_match[0][f_slot] &&
          f_level == 2'd2 && f_base_pa == riscv_pkg::DdrBase && !o_entry_whole_leaf[f_slot] &&
          o_entry_atomic_ok[f_slot] && !leaf_atomic_page[0][f_slot]);
      c_export_no_alias : cover (f_hit && f_level == 2'd2 && f_base_pa == 64'hc000_0000 &&
          e_pbmt[f_slot] == riscv_pkg::PbmtNc && !i_perm_store[0] && !i_perm_atomic[0] &&
          o_entry_load_ok[f_slot] && !o_entry_ppn_hi_nonzero[f_slot] && !o_clean_hit[0]);
`else
      c_export_superpage : cover (f_hit && o_entry_level[f_slot] == 2'd2 &&
          o_entry_atomic_ok[f_slot] && i_lookup_vpn[0][17:0] != o_entry_vpn[f_slot][17:0]);
`endif
    end
  end
`elsif FORMAL
  // A watched slot must retain its last install until overwritten or flushed.
  // A level-masked lookup under the entry's ASID (or any ASID, when global)
  // must hit it while live; no lookup under another ASID may hit a non-global
  // entry; and a flush must remove exactly the entries it names (everything,
  // an ASID's non-global entries, the pages covering an address, or both).
  logic f_past_valid;
  initial f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;

  initial assume (!i_rst_n);

  (* anyconst *) logic [EntryIdxBits-1:0] f_slot;
  logic f_watch_live;  // f_slot holds a tracked install
  riscv_pkg::ptw_resp_t f_watch;
  logic [riscv_pkg::AsidBits-1:0] f_watch_asid;

  // Reference: the flush names the watched entry.
  logic f_watch_killed;
  always_comb begin
    logic covers;
    unique case (f_watch.level)
      2'd2: covers = (f_watch.vpn[26:18] == i_flush.vpn[26:18]);
      2'd1: covers = (f_watch.vpn[26:9] == i_flush.vpn[26:9]);
      default: covers = (f_watch.vpn == i_flush.vpn);
    endcase
    f_watch_killed = i_flush.en && (!i_flush.use_va || covers) &&
        (!i_flush.use_asid || (!f_watch.perm_g && f_watch_asid == i_flush.asid));
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_watch_live <= 1'b0;
    end else if (i_flush.en) begin
      if (f_watch_killed) f_watch_live <= 1'b0;
    end else if (i_install_valid && (repl_ptr_q == f_slot)) begin
      f_watch_live <= 1'b1;
      f_watch <= i_install;
      f_watch_asid <= i_asid;
    end
  end

  // Level-masked match of a lookup vpn against the watched payload, under
  // the current ASID.
  function automatic logic f_masked_match(input logic [riscv_pkg::Sv39VpnBits-1:0] vpn);
    logic page;
    unique case (f_watch.level)
      2'd2: page = (vpn[26:18] == f_watch.vpn[26:18]);
      2'd1: page = (vpn[26:9] == f_watch.vpn[26:9]);
      default: page = (vpn == f_watch.vpn);
    endcase
    f_masked_match = page && (f_watch.perm_g || f_watch_asid == i_asid);
  endfunction

  always_ff @(posedge i_clk) begin
    if (f_past_valid && i_rst_n) begin
      // Conservation: the watched slot stores exactly the tracked install.
      if (f_watch_live) begin
        p_watch_valid : assert (e_valid[f_slot]);
        p_watch_vpn : assert (e_vpn[f_slot] == f_watch.vpn);
        p_watch_level : assert (e_level[f_slot] == f_watch.level);
        p_watch_ppn : assert (e_ppn[f_slot] == f_watch.ppn[PpnBits-1:0]);
        p_watch_perms :
        assert (e_r[f_slot] == f_watch.perm_r && e_w[f_slot] == f_watch.perm_w &&
                e_x[f_slot] == f_watch.perm_x && e_u[f_slot] == f_watch.perm_u &&
                e_d[f_slot] == f_watch.perm_d);
        p_watch_tag : assert (e_g[f_slot] == f_watch.perm_g && e_asid[f_slot] == f_watch_asid);
        // Svpbmt: the entry keeps the installed field.
        p_watch_pbmt :
        assert (e_pbmt[f_slot] == f_watch.pbmt);
      end
      // Flush everything leaves nothing valid (and therefore nothing can hit).
      if ($past(i_flush.en && !i_flush.use_va && !i_flush.use_asid) && $past(i_rst_n)) begin
        p_flush_all_clears : assert (e_valid == '0);
      end
      // A flush removes the watched entry exactly when it names it.
      if ($past(f_watch_live && i_flush.en && f_watch_killed) && $past(i_rst_n)) begin
        p_flush_kills_named : assert (!e_valid[f_slot]);
      end
      if ($past(f_watch_live && i_flush.en && !f_watch_killed) && $past(i_rst_n)) begin
        p_flush_spares_others : assert (e_valid[f_slot]);
      end
    end
  end

  // Per-port checks aggregated into single named properties (yosys refuses
  // repeated procedural assertion labels, loops and generates included).
  logic f_watch_match_missed;  // some port masked-matches the live watch but misses
  logic f_hit_without_valid;  // some port hits with no valid entry anywhere
  logic f_foreign_asid_hit;  // some port matches the watched non-global entry of another ASID
  always_comb begin
    f_watch_match_missed = 1'b0;
    f_hit_without_valid  = 1'b0;
    f_foreign_asid_hit   = 1'b0;
    for (int p = 0; p < NUM_PORTS; p++) begin
      if (f_watch_live && f_masked_match(i_lookup_vpn[p]) && !o_hit[p]) f_watch_match_missed = 1'b1;
      if (o_hit[p] && !(|e_valid)) f_hit_without_valid = 1'b1;
      if (f_watch_live && !f_watch.perm_g && (f_watch_asid != i_asid) && match[p][f_slot])
        f_foreign_asid_hit = 1'b1;
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && i_rst_n) begin
      // Hit completeness: a masked match on the live watched entry hits.
      p_watch_hits : assert (!f_watch_match_missed);
      // Soundness: a hit implies some valid entry exists.
      p_hit_sound : assert (!f_hit_without_valid);
      // Isolation: a non-global entry never matches under another ASID.
      p_asid_isolation : assert (!f_foreign_asid_hit);
    end
  end

  // Reachability: an install that later hits, a global hit under another
  // ASID, and each flush form.
  always_ff @(posedge i_clk) begin
    if (f_past_valid && i_rst_n) begin
      // Overlapping translations can match together. Require the watched
      // entry to supply port zero's selected translation.
      c_watch_hit :
      cover (f_watch_live && o_hit[0] && lowest_match[0][f_slot] &&
             f_masked_match(i_lookup_vpn[0]));
      c_super_1g :
      cover (f_watch_live && f_watch.level == 2'd2 && o_hit[0] && lowest_match[0][f_slot] &&
             f_masked_match(i_lookup_vpn[0]));
      // A hit on an NC or IO superpage returns its field.
      c_pbmt_super_hit :
      cover (f_watch_live && (f_watch.level != 2'd0) && (f_watch.pbmt != 2'd0) && o_hit[0] &&
             lowest_match[0][f_slot] && f_masked_match(i_lookup_vpn[0]) &&
             (o_pbmt[0] == f_watch.pbmt));
      c_global_other_asid :
      cover (f_watch_live && f_watch.perm_g && (f_watch_asid != i_asid) && o_hit[0] &&
             lowest_match[0][f_slot] && f_masked_match(i_lookup_vpn[0]));
      c_flush_all : cover (i_flush.en && !i_flush.use_va && !i_flush.use_asid);
      c_flush_asid : cover (f_watch_live && f_watch_killed && i_flush.use_asid && !i_flush.use_va);
      c_flush_va : cover (f_watch_live && f_watch_killed && i_flush.use_va && !i_flush.use_asid);
      c_flush_va_asid :
      cover (f_watch_live && f_watch_killed && i_flush.use_va && i_flush.use_asid);
      c_flush_spares_global :
      cover (f_watch_live && f_watch.perm_g && i_flush.en && i_flush.use_asid && !f_watch_killed);
      c_wrap_replace_watch :
      cover (f_watch_live && (&e_valid) && i_install_valid && !i_flush.en &&
             (repl_ptr_q == f_slot));
    end
  end
`endif

  // ---------------------------------------------------------------------------
  // RVY: the capability field of each data-side entry
  // ---------------------------------------------------------------------------
  // Written with the entry and selected with the hit, like the permissions.
  if (riscv_pkg::RVY && DATA_VERDICTS) begin : gen_rvy
    logic [riscv_pkg::PteRvyBits-1:0] e_rvy[NUM_ENTRIES];
    always_ff @(posedge i_clk) begin
      if (i_rst_n && !i_flush.en && i_install_valid) e_rvy[repl_ptr_q] <= i_install_rvy;
    end
    always_comb begin
      for (int p = 0; p < NUM_PORTS; p++) begin
        o_rvy[p] = '0;
        for (int e = 0; e < NUM_ENTRIES; e++) begin
          o_rvy[p] |= {riscv_pkg::PteRvyBits{lowest_match[p][e]}} & e_rvy[e];
        end
      end
    end
`ifdef FROST_RVY
    // Keep each page's U/W, PMA class and capability field together. In
    // particular a write of a set tag can fail after the U check but
    // before W, and dirty tracking can refuse it only if W was set.
    (* keep = "true" *) logic [NUM_ENTRIES-1:0] refused, stale, clear_tag;
    for (genvar e = 0; e < NUM_ENTRIES; e++) begin : gen_verdict
      wire tag_mem = leaf_atomic_page[0][e] && !e_ppn_hi_nonzero[e];
      wire priv_ok = e_u[e] ? (i_perm_priv_u || i_perm_sum) : !i_perm_priv_u;
      assign refused[e] = priv_ok && (riscv_pkg::ypte_store_refused(e_rvy[e], i_yrge) ||
          (e_w[e] && riscv_pkg::ypte_store_not_dirty(e_rvy[e], i_yrge, tag_mem)));
      assign stale[e] = riscv_pkg::ypte_load_stale(
          e_rvy[e], e_u[e], i_yrge, tag_mem, i_uyrg, i_syrg
      );
      assign clear_tag[e] = riscv_pkg::ypte_load_clear(e_rvy[e], i_yrge, tag_mem);
    end
    assign o_y_store_refused = |(lowest_match[0] & refused);
    assign o_y_load_stale = |(lowest_match[0] & stale);
    assign o_y_load_clear = |(lowest_match[0] & clear_tag);
`endif
`ifndef SYNTHESIS
    // Reference: the field of the lowest matching entry.
    for (genvar gp = 0; gp < NUM_PORTS; gp++) begin : gen_reference
      logic [riscv_pkg::PteRvyBits-1:0] ref_rvy;
      always_comb begin
        ref_rvy = '0;
        for (int e = NUM_ENTRIES - 1; e >= 0; e--) if (match[gp][e]) ref_rvy = e_rvy[e];
      end
      always_ff @(posedge i_clk) begin
`ifdef FORMAL
        if (1'b1) begin
`else
        if (lookup_reset_seen_q) begin
`endif
          // Leave this generated assertion unnamed for Yosys's frontend.
          assert (o_rvy[gp] == ref_rvy);
        end
      end
    end
`endif
`ifdef FORMAL
`ifndef DTLB_ENTRY_VERDICT_PROOF
    // The slot and its reference match belong to the watched-entry proof.
    logic [riscv_pkg::PteRvyBits-1:0] f_watch_rvy;
    always_ff @(posedge i_clk) begin
      if (i_rst_n && !i_flush.en && i_install_valid && (repl_ptr_q == f_slot))
        f_watch_rvy <= i_install_rvy;
      if (f_past_valid && i_rst_n) begin
        if (f_watch_live) p_watch_rvy : assert (e_rvy[f_slot] == f_watch_rvy);
        c_rvy_hit :
        cover (f_watch_live && o_hit[0] && lowest_match[0][f_slot] &&
               f_masked_match(i_lookup_vpn[0]) && (o_rvy[0] == 4'b1000) &&
               (f_watch_rvy == 4'b1000));
      end
    end
`endif
`endif
  end else begin : gen_no_rvy
    assign o_rvy = '0;
`ifdef FROST_RVY
    assign o_y_store_refused = 1'b0;
    assign o_y_load_stale = 1'b0;
    assign o_y_load_clear = 1'b0;
`endif
  end

endmodule : dtlb
