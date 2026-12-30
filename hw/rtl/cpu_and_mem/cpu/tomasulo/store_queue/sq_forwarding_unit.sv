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

// =============================================================================
// sq_forwarding_unit
// =============================================================================
// Store-to-load forwarding CAM. Qualify entries, select the newest conflicting
// store, and register the result for the next cycle.
//
// Overlap is per aligned dword, as on the data bus (hw/rtl/README.md,
// "Data-tier bus contract"): every access is one dword beat with an 8-lane byte
// mask. Two accesses conflict when they share a dword and their masks
// intersect, and a store can forward when its mask covers the load's. The
// forwarded payload is the store data shifted to its byte lanes in the aligned
// dword. The LQ extracts from it by the load's own addr[2:0], or takes it whole
// for FLD/LD. The masks and payload shift require natural alignment.
// With alignment checking enabled, misaligned loads raise an exception before
// probing. A faulting store's data stays invalid even if an early address
// reaches the CAM. AXI and TestRIG enable the checks regardless of mtvec.
// With checks disabled in the legacy standalone path, a misaligned store can
// forward incorrect byte lanes. Eligible cached DDR accesses use the
// misaligned-access engine at the ROB head.
//
// Register the winning index and byte offset, then read the payload from
// store_queue's forwarding data RAM during the LQ consume cycle.
// =============================================================================
module sq_forwarding_unit #(
    parameter int unsigned DEPTH = riscv_pkg::SqDepth
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all,

    // Load probe (from MEM_RS via LQ) + ROB head + commit snoop
    // Capture omits the flush gates for timing. The LQ qualifies consumption
    // instead
    // (hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/README.md, "Forwarding
    // results captured on a flush cycle").
    input logic i_sq_check_capture_valid,
    input logic [riscv_pkg::XLEN-1:0] i_sq_check_addr,
    input logic [riscv_pkg::XLEN-1:0] i_sq_check_addr_b,
    input logic [riscv_pkg::XLEN-1:0] i_sq_check_addr_c,
    input logic [riscv_pkg::XLEN-1:0] i_sq_check_addr_d,
    input riscv_pkg::mem_size_e i_sq_check_size,
    // RVY: the probing load is a capability load: it reads the 16-byte
    // granule at its address, tag included.
    input logic i_sq_check_cap = 1'b0,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_sq_check_rob_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    // Commit pulses for the same-cycle committed-store guard in Block 1.
    // store_queue supplies i_commit_valid_scan* without the full-flush mask.
    // A full-flush-cycle capture is never consumed (see Block 3).
    input logic i_commit_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_commit_rob_tag,
    input logic i_commit_valid_2,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_commit_rob_tag_2,

    // SQ ring head (oldest entry not yet freed). Block 2 ranks conflicting
    // stores by ring distance from it.
    input logic [$clog2(DEPTH)-1:0] i_sq_head_idx,

    // SQ entry-array state, named as in store_queue (no i_ prefix)
    input logic [DEPTH-1:0] sq_valid,
    input logic [DEPTH-1:0] sq_addr_valid,
    input logic [DEPTH-1:0] sq_data_valid,
    input logic [DEPTH-1:0] sq_is_mmio,
    input logic [DEPTH-1:0] sq_is_sc,
    // RVY: capability stores. The entry writes the 16-byte granule at its
    // address and its data word is that granule with the tag to store.
    input logic [DEPTH-1:0] sq_is_cap = '0,
    // cbo.zero entries: their address names a 64-byte block (see Block 1).
    input logic [DEPTH-1:0] sq_is_zero,
    // Zicbom entries, a subset of sq_is_zero here: a younger load of the
    // block waits for an older one even where a newer store covers it.
    input logic [DEPTH-1:0] sq_is_cmo = '0,
    input logic [DEPTH-1:0] sq_committed,
    input logic [(DEPTH*riscv_pkg::ReorderBufferTagWidth)-1:0] sq_rob_tag_flat,
    // A Zicbom entry supplies the physical DDR address underlying its mapping.
    input logic [(DEPTH*riscv_pkg::XLEN)-1:0] sq_address_flat,
    input logic [(DEPTH*2)-1:0] sq_size_flat,

    // Forwarding data RAM read port: store_queue reads at o_sq_data_fwd_idx
    // (registered winning slot) and returns the raw store payload during the
    // LQ consume cycle.
    output logic [  $clog2(DEPTH)-1:0] o_sq_data_fwd_idx,
    input  logic [riscv_pkg::ValW-1:0] i_sq_data_fwd_data,

    output logic o_sq_all_older_addrs_known,
    output riscv_pkg::sq_forward_result_t o_sq_forward
);

  localparam int unsigned ReorderBufferTagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned ValW = riscv_pkg::ValW;
  localparam int unsigned MemSizeWidth = 2;
  localparam int unsigned DwordAddrWidth = XLEN - 3;
  localparam int unsigned IdxWidth = $clog2(DEPTH);

  (* equivalent_register_removal = "no", max_fanout = 16 *)
  logic [ReorderBufferTagWidth-1:0] rob_head_tag_q;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      rob_head_tag_q <= '0;
    end else begin
      rob_head_tag_q <= i_rob_head_tag;
    end
  end

  // Group the address comparison for timing; the last group holds the high bits.
  // The dword index's low three bits select the dword within a 64-byte block,
  // so the block comparison is the same tree without the first group's low bits.
  function automatic logic dword_addr_eq(input logic [DwordAddrWidth-1:0] lhs,
                                         input logic [DwordAddrWidth-1:0] rhs);
    logic [DwordAddrWidth-1:0] diff;
    logic [5:0] group_has_diff;
    begin
      diff = lhs ^ rhs;
      group_has_diff[0] = |diff[4:0];
      group_has_diff[1] = |diff[9:5];
      group_has_diff[2] = |diff[14:10];
      group_has_diff[3] = |diff[19:15];
      group_has_diff[4] = |diff[24:20];
      group_has_diff[5] = |diff[DwordAddrWidth-1:25];
      dword_addr_eq = ~(|group_has_diff);
    end
  endfunction

  function automatic logic block_addr_eq(input logic [DwordAddrWidth-1:0] lhs,
                                         input logic [DwordAddrWidth-1:0] rhs);
    logic [DwordAddrWidth-1:0] diff;
    logic [5:0] group_has_diff;
    begin
      diff = lhs ^ rhs;
      group_has_diff[0] = |diff[4:3];
      group_has_diff[1] = |diff[9:5];
      group_has_diff[2] = |diff[14:10];
      group_has_diff[3] = |diff[19:15];
      group_has_diff[4] = |diff[24:20];
      group_has_diff[5] = |diff[DwordAddrWidth-1:25];
      block_addr_eq = ~(|group_has_diff);
    end
  endfunction

  // Generate byte-enable mask from address offset and size (8-lane strobes
  // on the aligned-dword beat; DOUBLE covers the whole beat).
  function automatic logic [riscv_pkg::MemStrbBits-1:0] gen_byte_en(
      input logic [2:0] addr_offset, input riscv_pkg::mem_size_e size);
    begin
      gen_byte_en = riscv_pkg::mem_strobe_for(2'(size), addr_offset);
    end
  endfunction

  // Separate qualification and selection blocks to avoid UNOPTFLAT warnings.
  logic fwd_all_older_known;
  logic fwd_found_match;
  logic fwd_can_fwd;
  logic [IdxWidth-1:0] fwd_match_idx;
  logic [2:0] fwd_winner_store_off;
  logic [riscv_pkg::MemStrbBits-1:0] fwd_load_byte_mask;
  logic [DEPTH-1:0] fwd_addr_unknown_mask;
  logic [DEPTH-1:0] fwd_conflict_mask;
  logic [DEPTH-1:0] fwd_can_forward_mask;
  logic [ReorderBufferTagWidth:0] fwd_load_age;
  logic [ReorderBufferTagWidth:0] fwd_entry_age[DEPTH];
`ifdef FORMAL
  // Ring distance from the SQ head, the linear selector's rank.
  logic [IdxWidth-1:0] fwd_entry_slot_age[DEPTH];
`endif
`ifndef FORMAL
  // Fixed-priority newest selection (Block 2). SQ ring pointers require a
  // power-of-two DEPTH.
  logic [DEPTH-1:0] fwd_below_head;
  logic [DEPTH-1:0] fwd_wrapped_oh, fwd_unwrapped_oh;
  logic fwd_any_wrapped;
  logic fwd_wrapped_can_fwd, fwd_unwrapped_can_fwd;
  logic [IdxWidth-1:0] fwd_wrapped_idx, fwd_unwrapped_idx;
  logic [2:0] fwd_wrapped_store_off, fwd_unwrapped_store_off;
`endif

  assign fwd_load_byte_mask = gen_byte_en(i_sq_check_addr[2:0], i_sq_check_size);
  assign fwd_load_age       = {1'b0, i_sq_check_rob_tag} - {1'b0, rob_head_tag_q};

`ifdef FROST_RVY
  // Scalar, capability and block accesses share one block comparison.
  // Compare three address bits per group. A cache-management probe can
  // translate a PBMT alias to its physical block. Only the alias bit can
  // change, so check it beside the other groups.
  localparam int unsigned BlockGroups = (XLEN - 6 + 2) / 3;
  localparam int unsigned AliasBit = riscv_pkg::PbmtAliasBit;
  logic [DEPTH-1:0] block_match;
  for (genvar e = 0; e < DEPTH; e++) begin : gen_block_match
    wire [XLEN-1:0] probe = e < DEPTH / 4 ? i_sq_check_addr :
        e < DEPTH / 2 ? i_sq_check_addr_b : e < (3 * DEPTH) / 4 ? i_sq_check_addr_c :
        i_sq_check_addr_d;
    wire [XLEN-1:0] entry = sq_address_flat[e*XLEN+:XLEN];
    wire [XLEN-1:0] different = (entry ^ probe) & ~riscv_pkg::PbmtAliasOffset;
    wire clear_alias = sq_is_zero[e] && sq_is_cmo[e] && riscv_pkg::pma_pbmt_alias_ok(probe);
    wire alias_match = entry[AliasBit] == (probe[AliasBit] && !clear_alias);
    (* keep = "true" *) logic [BlockGroups-1:0] equal_group;
    for (genvar c = 0; c < BlockGroups; c++) begin : gen_group
      localparam int unsigned Lo   = 6 + 3 * c;
      localparam int unsigned Bits = (XLEN - Lo < 3) ? XLEN - Lo : 3;
      assign equal_group[c] = ~|different[Lo+:Bits];
    end
    assign block_match[e] = (&equal_group) && alias_match;
  end
`endif

  // Block 1: qualify entries by ROB-tag age. Committed stores always count
  // as older than the probing load.
  //
  // RVY, capability width. A capability store writes its whole 16-byte
  // granule and a capability load reads its whole granule and tag, so when
  // either side is capability-width the overlap test is "same granule"
  // instead of "same dword and intersecting lanes":
  //   * a capability store conflicts with every load of either dword of its
  //     granule, and a capability load with every store into its granule;
  //   * a capability load forwards only from a capability store (then of the
  //     same granule, so of all of it: the forwarded word is the granule and
  //     the tag that store writes). It never forwards from a scalar store,
  //     which covers part of the granule and writes no tag: it waits for
  //     that store to reach memory, where the granule's tag is cleared;
  //   * a scalar load never forwards from a capability store: it waits.
  // The newest conflicting store is still the only candidate (Block 2), so a
  // scalar store between a capability store and a capability load blocks
  // the forward.
  always_comb begin
`ifdef FROST_RVY
    logic overlap;
`else
    logic same_dword;
`endif
    logic older_store;
    logic store_committed;
    logic [riscv_pkg::MemStrbBits-1:0] store_byte_mask;
    logic [riscv_pkg::MemStrbBits-1:0] load_byte_mask;
    logic [ReorderBufferTagWidth-1:0] entry_rob_tag;
    logic [XLEN-1:0] entry_address;
    riscv_pkg::mem_size_e entry_size;
    // Each quarter uses an identical registered address copy for fanout.
    logic [XLEN-1:0] sq_check_addr_for_entry;
`ifdef FROST_RVY
    logic same_granule, wide;
`else
    logic [DwordAddrWidth-1:0] sq_check_dword_for_entry;
    logic [XLEN-1:0] block_probe_addr;
`endif

    for (int unsigned i = 0; i < DEPTH; i++) begin
`ifdef FROST_RVY
      overlap = 1'b0;
`else
      same_dword = 1'b0;
`endif
      older_store = 1'b0;
      store_committed = 1'b0;
      store_byte_mask = '0;
      load_byte_mask = fwd_load_byte_mask;
      entry_rob_tag = sq_rob_tag_flat[i*ReorderBufferTagWidth+:ReorderBufferTagWidth];
      entry_address = sq_address_flat[i*XLEN+:XLEN];
      entry_size = riscv_pkg::mem_size_e'(sq_size_flat[i*MemSizeWidth+:MemSizeWidth]);
      if (i < (DEPTH / 4)) begin
        sq_check_addr_for_entry = i_sq_check_addr;
      end else if (i < (DEPTH / 2)) begin
        sq_check_addr_for_entry = i_sq_check_addr_b;
      end else if (i < ((3 * DEPTH) / 4)) begin
        sq_check_addr_for_entry = i_sq_check_addr_c;
      end else begin
        sq_check_addr_for_entry = i_sq_check_addr_d;
      end
`ifdef FROST_RVY
      same_granule = entry_address[5:4] == sq_check_addr_for_entry[5:4];
      wide = sq_is_cap[i] || i_sq_check_cap;
`else
      sq_check_dword_for_entry = sq_check_addr_for_entry[XLEN-1:3];
      // A CMO entry carries the real DDR address. A younger load via the
      // translated NC or IO window refers to the same physical block.
      block_probe_addr = sq_is_cmo[i] && riscv_pkg::pma_pbmt_alias_ok(sq_check_addr_for_entry) ?
          riscv_pkg::pbmt_alias_real(sq_check_addr_for_entry) : sq_check_addr_for_entry;
`endif
      fwd_entry_age[i] = {1'b0, entry_rob_tag} - {1'b0, rob_head_tag_q};
`ifdef FORMAL
      // Program-order rank for winner selection: ring distance from the SQ
      // head.  DEPTH is a power of two, so the subtraction wraps modulo DEPTH.
      fwd_entry_slot_age[i] = IdxWidth'(i) - i_sq_head_idx;
`endif
      fwd_addr_unknown_mask[i] = 1'b0;
      fwd_conflict_mask[i] = 1'b0;
      fwd_can_forward_mask[i] = 1'b0;

      // Count both commit pulses before sq_committed updates, so a younger
      // load cannot pass a committing store regardless of ROB-head timing.
      store_committed = sq_committed[i] ||
                        (i_commit_valid && (entry_rob_tag == i_commit_rob_tag)) ||
                        (i_commit_valid_2 && (entry_rob_tag == i_commit_rob_tag_2));
      older_store = sq_valid[i] && (store_committed || (fwd_entry_age[i] < fwd_load_age));

      if (older_store) begin
        if (!sq_addr_valid[i]) begin
          fwd_addr_unknown_mask[i] = 1'b1;
        end

        // Overlap: same dword and intersecting 8-lane masks (a DOUBLE's mask
        // is 8'hFF, the whole beat). A cbo.zero or Zicbom entry conflicts
        // with every load in its 64-byte block and never forwards. The load
        // waits for zero's sector allocations or uncached writes, or for
        // the Zicbom request to complete. Cached loads also wait for a
        // matching L1D record to install.
        if (sq_addr_valid[i]) begin
`ifdef FROST_RVY
          store_byte_mask = sq_is_zero[i] ? '1 : gen_byte_en(entry_address[2:0], entry_size);
          // The low bits decide how much of the matching block overlaps.
          // A capability on either side covers both dwords of its granule.
          overlap = block_match[i] && (sq_is_zero[i] ? (|load_byte_mask) :
              same_granule && (wide || ((entry_address[3] == sq_check_addr_for_entry[3]) &&
                                        (|(store_byte_mask & load_byte_mask)))));
          if (overlap) begin
            fwd_conflict_mask[i] = 1'b1;

            // Forward only from non-MMIO, non-SC stores with valid data whose
            // lanes cover every lane the load reads. A store-conditional can
            // fail and write nothing, so its data must never reach a younger
            // load.
            if (sq_data_valid[i] && !sq_is_mmio[i] && !sq_is_sc[i] && !sq_is_zero[i] &&
                (wide ?
                 (sq_is_cap[i] && i_sq_check_cap) :
                 ((store_byte_mask & load_byte_mask) == load_byte_mask))) begin
              fwd_can_forward_mask[i] = 1'b1;
            end
          end
`else
          same_dword = sq_is_zero[i] ?
              block_addr_eq(entry_address[XLEN-1:3], block_probe_addr[XLEN-1:3]) :
              dword_addr_eq(entry_address[XLEN-1:3], sq_check_dword_for_entry);
          store_byte_mask = sq_is_zero[i] ? '1 : gen_byte_en(entry_address[2:0], entry_size);

          if (same_dword && (|(store_byte_mask & load_byte_mask))) begin
            fwd_conflict_mask[i] = 1'b1;

            // Forward only from non-MMIO, non-SC stores with valid data whose
            // lanes cover every lane the load reads. A store-conditional can
            // fail and write nothing, so its data must never reach a younger
            // load.
            if (sq_data_valid[i] && !sq_is_mmio[i] && !sq_is_sc[i] && !sq_is_zero[i] &&
                ((store_byte_mask & load_byte_mask) == load_byte_mask)) begin
              fwd_can_forward_mask[i] = 1'b1;
            end
          end
`endif
        end
      end
    end
  end

  assign fwd_all_older_known = ~(|fwd_addr_unknown_mask);
  assign fwd_found_match     = |fwd_conflict_mask;
  // An older conflicting Zicbom entry vetoes forwarding from any store, so
  // the load follows the operation (cmo.adoc, norm:ppo_overlap_2).
  logic fwd_cmo_conflict, fwd_can_fwd_ordered;
  assign fwd_cmo_conflict = |(fwd_conflict_mask & sq_is_cmo);
  assign fwd_can_fwd_ordered = fwd_can_fwd && !fwd_cmo_conflict;

  // Block 2: the newest conflicting store wins, ranked by ring distance from
  // i_sq_head_idx. Ring order is allocation order, which is program order.
  // ROB-tag age cannot rank here: a committed store can wait to drain after
  // its ROB tag has been reused, and tag age would then rank it newest and
  // forward stale data.
`ifdef FORMAL
  // Linear reference selector for formal builds; tree_equiv proves the
  // synthesis selector below equivalent to it.
  logic fwd_formal_winner_valid;
  logic [IdxWidth-1:0] fwd_formal_winner_age;
  logic [2:0] fwd_formal_winner_store_off;

  always_comb begin
    fwd_formal_winner_valid     = 1'b0;
    fwd_formal_winner_age       = '0;
    fwd_formal_winner_store_off = '0;
    fwd_can_fwd                 = 1'b0;
    fwd_match_idx               = '0;

    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (fwd_conflict_mask[i] &&
          (!fwd_formal_winner_valid || (fwd_entry_slot_age[i] >= fwd_formal_winner_age))) begin
        fwd_formal_winner_valid     = 1'b1;
        fwd_formal_winner_age       = fwd_entry_slot_age[i];
        fwd_formal_winner_store_off = sq_address_flat[i*XLEN+:3];
        fwd_can_fwd                 = fwd_can_forward_mask[i];
        fwd_match_idx               = IdxWidth'(i);
      end
    end
  end
  assign fwd_winner_store_off = fwd_formal_winner_store_off;
`else
  // Ring distance from the head is i - head for an entry at or above the head
  // and i - head + DEPTH for one below it (wrapped), so every wrapped entry is
  // newer than every unwrapped one, and within each half a higher index is
  // newer. The newest conflict is therefore the highest-index wrapped conflict
  // if any, else the highest-index unwrapped one: two fixed-priority picks with
  // no age comparison, formed in parallel from the conflict mask and the
  // registered head, and a final select by whether any wrapped entry conflicts.
  // With no conflict, index and offset are zero, as for the linear selector.
  always_comb begin
    logic [DEPTH-1:0] wrapped_mask, unwrapped_mask, above_mask;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      fwd_below_head[i] = IdxWidth'(i) < i_sq_head_idx;
    end
    wrapped_mask = fwd_conflict_mask & fwd_below_head;
    unwrapped_mask = fwd_conflict_mask & ~fwd_below_head;
    fwd_any_wrapped = |wrapped_mask;
    fwd_wrapped_can_fwd = 1'b0;
    fwd_unwrapped_can_fwd = 1'b0;
    fwd_wrapped_idx = '0;
    fwd_unwrapped_idx = '0;
    fwd_wrapped_store_off = '0;
    fwd_unwrapped_store_off = '0;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      // Entries above i; empty for the last entry.
      above_mask = ~((DEPTH'(2) << i) - DEPTH'(1));
      fwd_wrapped_oh[i] = wrapped_mask[i] && !(|(wrapped_mask & above_mask));
      fwd_unwrapped_oh[i] = unwrapped_mask[i] && !(|(unwrapped_mask & above_mask));
      fwd_wrapped_can_fwd |= fwd_wrapped_oh[i] && fwd_can_forward_mask[i];
      fwd_unwrapped_can_fwd |= fwd_unwrapped_oh[i] && fwd_can_forward_mask[i];
      fwd_wrapped_idx |= fwd_wrapped_oh[i] ? IdxWidth'(i) : '0;
      fwd_unwrapped_idx |= fwd_unwrapped_oh[i] ? IdxWidth'(i) : '0;
      fwd_wrapped_store_off |= fwd_wrapped_oh[i] ? sq_address_flat[i*XLEN+:3] : 3'b000;
      fwd_unwrapped_store_off |= fwd_unwrapped_oh[i] ? sq_address_flat[i*XLEN+:3] : 3'b000;
    end
    fwd_can_fwd   = fwd_any_wrapped ? fwd_wrapped_can_fwd : fwd_unwrapped_can_fwd;
    fwd_match_idx = fwd_any_wrapped ? fwd_wrapped_idx : fwd_unwrapped_idx;
  end
  assign fwd_winner_store_off = fwd_any_wrapped ? fwd_wrapped_store_off : fwd_unwrapped_store_off;
`endif

  // Block 3: register forwarding results for the following LQ cycle.
  //
  // No flush clear, for timing. Both readers in load_queue.sv (sq_can_issue
  // and sq_do_forward) require sq_check_phase2 and sq_check_entry_issueable,
  // which a full flush clears on the capture edge. The unused result clears
  // on the next edge because the flushed LQ presents no probe.
  //
  // Capture and scan-only commit pulses omit flush qualification. A captured
  // result may therefore include a squashed store's commit, but the same
  // consumer gates prevent its use.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      o_sq_all_older_addrs_known <= 1'b0;
      o_sq_forward.match         <= 1'b0;
      o_sq_forward.can_forward   <= 1'b0;
    end else begin
      o_sq_all_older_addrs_known <= i_sq_check_capture_valid ? fwd_all_older_known : 1'b0;
      o_sq_forward.match         <= i_sq_check_capture_valid ? fwd_found_match : 1'b0;
      o_sq_forward.can_forward   <= i_sq_check_capture_valid ? fwd_can_fwd_ordered : 1'b0;
    end
  end

  // The winner metadata uses the same capture enable as match/can_forward.
  // Data is read from store_queue's write-once forwarding RAM after this edge,
  // during the LQ consume cycle. A forwardable entry's row cannot be
  // overwritten before the consumer edge: sq_data_we requires the entry's
  // sq_data_valid to be clear, while can_forward requires it to be set.
  // Capturing store_off here also keeps a same-edge free, flush, or slot reuse
  // from changing how the selected payload is interpreted.
  logic [IdxWidth-1:0] fwd_match_idx_q;
  logic [2:0] fwd_winner_store_off_q;

  // No reset: this metadata matters only when the registered can_forward is
  // set.
  always_ff @(posedge i_clk) begin
    if (i_sq_check_capture_valid) begin
      fwd_match_idx_q        <= fwd_match_idx;
      fwd_winner_store_off_q <= fwd_winner_store_off;
    end
  end

  assign o_sq_data_fwd_idx = fwd_match_idx_q;

  // Consumers require can_forward. Shift into the store's byte lanes;
  // coverage qualification lets the load read only lanes the store wrote.
`ifdef FROST_RVY
  // Only the low dword has byte lanes. The high dword and tag are
  // consumed only for a capability store forwarding to a capability
  // load, both aligned to the same granule.
  assign o_sq_forward.data[ValW-1:XLEN] = i_sq_data_fwd_data[ValW-1:XLEN];
  assign o_sq_forward.data[XLEN-1:0] = i_sq_data_fwd_data[XLEN-1:0] <<
      {fwd_winner_store_off_q, 3'b000};
`else
  assign o_sq_forward.data = i_sq_data_fwd_data << {fwd_winner_store_off_q, 3'b000};
`endif

`ifdef FORMAL
  // Capture-time forwarding-RAM stability and shifted data equality are
  // checked around the real u_sq_data_fwd instance in store_queue.sv, and
  // against the ring-order reference in formal/sq_forwarding_unit_formal.sv.
  always_ff @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_forward_aligned : cover (o_sq_forward.can_forward && fwd_winner_store_off_q == 3'b000);
      cover_forward_shifted : cover (o_sq_forward.can_forward && fwd_winner_store_off_q != 3'b000);
      cover_wrapped_winner :
      cover (i_sq_check_capture_valid && fwd_can_fwd && fwd_match_idx < i_sq_head_idx);
      cover_flush_cycle_capture : cover (i_flush_all && i_sq_check_capture_valid);
    end
  end
`endif

`ifndef SYNTHESIS
  // RVY: a forward pairs a capability load with a capability store and a
  // scalar load with a scalar store, never one with the other: no tag
  // reaches a load from a scalar store, and no scalar load takes a granule.
  if (riscv_pkg::RVY) begin : gen_rvy_cap_check
    logic load_cap_q, winner_cap_q;
`ifdef FORMAL
    wire check_reset_seen = 1'b1;
`else
    // The registered forwarding decision is arbitrary before reset.
    logic check_reset_seen = 1'b0;
    always_ff @(posedge i_clk) if (!i_rst_n) check_reset_seen <= 1'b1;
`endif
    always_ff @(posedge i_clk) begin
      if (i_sq_check_capture_valid) begin
        load_cap_q   <= i_sq_check_cap;
        winner_cap_q <= sq_is_cap[fwd_match_idx];
      end
      if (check_reset_seen && i_rst_n && o_sq_forward.can_forward) begin
        p_cap_forward_pairs_like_widths : assert (load_cap_q == winner_cap_q);
      end
    end
  end
`endif

endmodule
