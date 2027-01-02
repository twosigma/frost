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

// Cached-tier store updates of the LQ L0 against the L1D's installation of
// the store and against coherent cuts and external writes
// (formal/lq_l0_store_update.sby).
//
// The production lq_l0_cache (STORE_DEFER, PRE_INDEX) takes each router
// write beat on its store port with the wrapper's strobe permission: the
// write-through PMA, or riscv_pkg::l0_cached_store_update_ok for a plain
// cached store outside a cut hold. One byte of one symbolic cached dword is
// tracked (byte lane LANE; the L0 treats its eight lanes alike, each under
// its own strobe). f_mem_q is its value as the L1D has installed it and
// external writers have left it. The records are the router writes of it that the L1D accepted and
// has not installed, oldest first. The local value is f_mem_q with those
// records applied in order: the value every later load of the dword must
// return once the records install, which the L1D installs over any external
// write that lands first.
//
// The environment is the contract of the parts around the L0:
//   - The L1D installs the dword's records in order, and not while a cut or
//     an external write of its line is in progress (the probe takes the
//     line, and the home orders the external write first).
//   - A cut (the L1D's o_cut_hold) runs from an invalidating probe's capture
//     until after the CPU side is invalidated. Its admission queries the L0
//     line valid bits, with any other CPU state on the line as a free input,
//     in one or more cycles, and registers the last answer. The L1D acts on
//     it the cycle after: a clean answer skips the line invalidation. The
//     external write lands after the cut, before the next cut starts.
//   - A read of the dword issues only with no record pending and no cut of
//     its line in progress. Its response fills the L0 with the installed
//     value unless a store of the dword (or of its zero block), a cut of its
//     line or a port 2 write intervened, including on the response's own
//     cycle (the LQ's sticky response invalidation and late fill kill). A
//     read issued while the external write is outstanding is ordered after
//     it and responds after it lands. Other fills carry other dwords and any
//     data, but a fill of the cut line during the hold is killed (the cut
//     marks matching responses from its capture).
//   - Port 2 (an AMO) writes the dword only with no record pending and no
//     cut or external write of its line in progress, and invalidates it.
//   - A read fence may flush the L0 at any time.
// The checks: every L0 lookup hit of the dword returns the byte's local
// value, and after a clean admission answer no dword of the cut line hits
// until the hold ends. Lookup hits are checked in every cycle, so the
// first check does not rely on the LQ's holds behind pending store records.
module lq_l0_store_update_formal #(
    // 0 drops the cut-hold term from the store permission (an ablation run by
    // hand, not a CI task).
    parameter bit CUT_GATE = 1'b1,
    parameter int unsigned DEPTH = 8,
    // Outstanding router writes of the tracked dword.
    parameter int unsigned RECORDS = 3,
    // The tracked byte lane of the dword.
    parameter int unsigned LANE = 0,
    // Every other address shares the tracked dword's bits above its L0 index
    // and lowest WINDOW tag bits: same dword, line and block, and the same
    // index with another tag, all stay possible.
    parameter int unsigned WINDOW = 2
) (
    input logic i_clk
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned PA = riscv_pkg::PhysAddrBits;
  localparam int unsigned IndexWidth = $clog2(DEPTH);
  localparam int unsigned TagLsb = 3 + IndexWidth;
  localparam int unsigned CountW = $clog2(RECORDS + 1);

  logic past_q = 1'b0;
  always_ff @(posedge i_clk) past_q <= 1'b1;
  wire rst_n = past_q;

  function automatic logic [XLEN-1:0] dword_addr(input logic [PA-1:3] dword);
    dword_addr = XLEN'({dword, 3'b000});
  endfunction
  // lq_l0_cache l0_index() bits [2:0], as the LQ registers them.
  function automatic logic [2:0] index_lo(input logic [XLEN-1:0] addr);
    index_lo = addr[5:3] ^ addr[TagLsb+:3];
  endfunction
  function automatic logic [7:0] lane(input logic [63:0] data);
    lane = data[LANE*8+:8];
  endfunction

  // ---------------------------------------------------------------------------
  // The tracked dword and its line
  // ---------------------------------------------------------------------------
  (* anyconst *) logic [PA-1:3] f_dword;
  (* anyconst *) logic [7:0] f_init;
  wire [XLEN-1:0] f_addr = dword_addr(f_dword);
  always_comb assume (riscv_pkg::pma_cached_ok(f_addr));
  localparam int unsigned WindowLsb = TagLsb + WINDOW;
  // Only the index and low tag bits vary independently in the address window.
  wire [PA-1:WindowLsb] prefix = f_dword[PA-1:WindowLsb];

  // ---------------------------------------------------------------------------
  // Coherent cut and external write
  // ---------------------------------------------------------------------------
  typedef enum logic [2:0] {
    CutIdle,
    CutAdmit,
    CutDecide,
    CutInval,
    CutEnd,
    CutExternal
  } cut_e;
  cut_e cut_q;
  (* anyseq *) logic probe_go, admit_go, inval_go, end_go, external_go, held_other;
  (* anyseq *) logic [WindowLsb-1:5] probe_line_lo;
  wire [PA-1:5] probe_line = {prefix, probe_line_lo};
  (* anyseq *) logic [63:0] external_data;
  (* anyseq *) logic [7:0] external_mask;
  logic [PA-1:5] cut_line_q;
  logic clean_q, l0_held_q;
  logic l0_query_valid;
  wire capture = cut_q == CutIdle && probe_go;
  wire cut_hold = capture || cut_q == CutAdmit || cut_q == CutDecide || cut_q == CutInval ||
      cut_q == CutEnd;
  wire [PA-1:5] cut_line = capture ? probe_line : cut_line_q;
  wire [XLEN-1:0] cut_addr = XLEN'({cut_line_q, 5'b0});
  wire line_inval = cut_q == CutInval && inval_go;
  wire query_held = l0_query_valid || held_other;
  wire f_cut = cut_hold && cut_line == f_dword[PA-1:5];
  wire f_external = cut_q == CutExternal && cut_line_q == f_dword[PA-1:5];
  wire f_line_busy = f_cut || f_external;
  wire external_lands = f_external && external_go;
  always_ff @(posedge i_clk) begin
    if (!rst_n) cut_q <= CutIdle;
    else
      case (cut_q)
        CutIdle:
        if (probe_go) begin
          cut_q <= CutAdmit;
          cut_line_q <= probe_line;
        end
        CutAdmit:
        if (admit_go) begin
          cut_q <= CutDecide;
          clean_q <= !query_held;
          l0_held_q <= l0_query_valid;
        end
        CutDecide: cut_q <= clean_q ? CutEnd : CutInval;
        CutInval: if (inval_go) cut_q <= CutEnd;
        CutEnd: if (end_go) cut_q <= CutExternal;
        CutExternal: if (external_go) cut_q <= CutIdle;
        default: cut_q <= CutIdle;
      endcase
  end

  // ---------------------------------------------------------------------------
  // Router write beats on the L0 store port, with the wrapper's permission
  // ---------------------------------------------------------------------------
  (* anyseq *) logic st_go, st_zero, st_sc;
  (* anyseq *) logic [WindowLsb-1:3] st_dword_lo;
  wire [PA-1:3] st_dword = {prefix, st_dword_lo};
  (* anyseq *) logic [63:0] st_data;
  (* anyseq *) logic [7:0] st_be;
  wire [XLEN-1:0] st_addr = dword_addr(st_dword);
  wire st_cached = riscv_pkg::pma_cached_ok(st_addr);
  wire st_writethrough = riscv_pkg::pma_writethrough_ok(st_addr);
  wire st_mmio = !st_cached && !st_writethrough;
  wire st_permitted = st_writethrough || riscv_pkg::l0_cached_store_update_ok(
      st_cached, st_mmio, st_sc, st_zero, CUT_GATE && cut_hold
  );
  wire [7:0] st_strb = st_permitted ? st_be : 8'h00;
  // A cbo.zero beat clears its 64-byte block; every other beat writes bytes.
  wire f_store = st_go && (st_zero ? st_dword[PA-1:6] == f_dword[PA-1:6] : st_dword == f_dword);
  always_comb
    if (st_go) begin
      assume (st_zero || st_be != 8'h00);
      assume (!(st_zero && st_sc));
    end

  // ---------------------------------------------------------------------------
  // Port 2 (AMO) writes and invalidations
  // ---------------------------------------------------------------------------
  (* anyseq *) logic amo_go;
  (* anyseq *) logic [WindowLsb-1:3] amo_dword_lo;
  wire [PA-1:3] amo_dword = {prefix, amo_dword_lo};
  (* anyseq *) logic [63:0] amo_data;
  (* anyseq *) logic [7:0] amo_mask;
  wire [XLEN-1:0] amo_addr = dword_addr(amo_dword);
  wire f_amo = amo_go && amo_dword == f_dword;
  // The LQ never fires the SQ and AMO invalidations together.
  always_comb assume (!(amo_go && st_go));

  // ---------------------------------------------------------------------------
  // Records and the installed value
  // ---------------------------------------------------------------------------
  (* anyseq *) logic install_go;
  logic [CountW-1:0] rec_count_q;
  // Each record keeps the tracked byte and whether the write enables it.
  logic [RECORDS-1:0][7:0] rec_data_q;
  logic [RECORDS-1:0] rec_mask_q;
  logic [7:0] f_mem_q;
  wire install = install_go && rec_count_q != '0 && !f_line_busy;
  wire [7:0] push_data = st_zero ? 8'd0 : lane(st_data);
  wire push_mask = st_zero || st_be[LANE];
  always_comb begin
    if (f_store && !install) assume (rec_count_q != CountW'(RECORDS));
    if (f_amo) assume (rec_count_q == '0 && !f_line_busy);
  end
  logic [7:0] f_local;
  always_comb begin
    f_local = f_mem_q;
    for (int r = 0; r < int'(RECORDS); r++)
    if (CountW'(r) < rec_count_q && rec_mask_q[r]) f_local = rec_data_q[r];
  end
  always_ff @(posedge i_clk) begin
    if (!rst_n) begin
      rec_count_q <= '0;
      f_mem_q <= f_init;
    end else begin
      // At most one of these changes the installed value in a cycle.
      if (install) begin
        if (rec_mask_q[0]) f_mem_q <= rec_data_q[0];
      end else if (external_lands) begin
        if (external_mask[LANE]) f_mem_q <= lane(external_data);
      end else if (f_amo) begin
        if (amo_mask[LANE]) f_mem_q <= lane(amo_data);
      end
      if (install) begin
        for (int r = 0; r + 1 < int'(RECORDS); r++) begin
          rec_data_q[r] <= rec_data_q[r+1];
          rec_mask_q[r] <= rec_mask_q[r+1];
        end
      end
      if (f_store) begin
        rec_data_q[rec_count_q-CountW'(install)] <= push_data;
        rec_mask_q[rec_count_q-CountW'(install)] <= push_mask;
      end
      rec_count_q <= rec_count_q + CountW'(f_store) - CountW'(install);
    end
  end

  // ---------------------------------------------------------------------------
  // Reads and fills
  // ---------------------------------------------------------------------------
  (* anyseq *) logic read_go, fill_go, other_fill_go, other_fill_kill;
  (* anyseq *) logic [WindowLsb-1:3] other_fill_dword_lo;
  wire [PA-1:3] other_fill_dword = {prefix, other_fill_dword_lo};
  (* anyseq *) logic [63:0] other_fill_data;
  // A live read; one issued before the outstanding external write lands;
  // one issued during the external write.
  logic read_live_q, read_wait_q, read_ext_q;
  // This cycle's events that kill the tracked dword's response.
  wire f_kill = f_store || f_cut || f_amo || (line_inval && cut_line_q == f_dword[PA-1:5]);
  wire read_ok = rec_count_q == '0 && !f_cut;
  wire f_fill = fill_go && read_live_q && !read_wait_q;
  always_ff @(posedge i_clk) begin
    if (!rst_n) begin
      read_live_q <= 1'b0;
      read_wait_q <= 1'b0;
      read_ext_q  <= 1'b0;
    end else if (read_go && read_ok && !f_kill) begin
      read_live_q <= 1'b1;
      read_wait_q <= f_external && !external_lands;
      read_ext_q  <= f_external;
    end else begin
      if (f_kill || f_fill) read_live_q <= 1'b0;
      if (external_lands) read_wait_q <= 1'b0;
    end
  end
  always_comb
    if (other_fill_go) begin
      assume (other_fill_dword != f_dword && !f_fill);
      if (cut_hold && other_fill_dword[PA-1:5] == cut_line) assume (other_fill_kill);
    end
  wire fill_write = f_fill || other_fill_go;
  wire fill_kill = f_fill ? f_kill : other_fill_kill;
  wire [XLEN-1:0] fill_addr = f_fill ? f_addr : dword_addr(other_fill_dword);
  // The tracked response carries the installed byte in its lane: nothing
  // that changes it after the read issues leaves the response alive, except
  // the external write that the read is ordered after.
  wire [63:0] fill_data = f_fill ? (other_fill_data & ~(64'hff << (LANE * 8))) |
      (64'(f_mem_q) << (LANE * 8)) : other_fill_data;

  // ---------------------------------------------------------------------------
  // The L0 under test
  // ---------------------------------------------------------------------------
  (* anyseq *) logic flush, lookup_go, lookup_cap;
  (* anyseq *) logic [WindowLsb-1:3] lookup_dword_lo;
  wire [PA-1:3] lookup_dword = {prefix, lookup_dword_lo};
  wire [XLEN-1:0] lookup_addr = lookup_go ? f_addr : dword_addr(lookup_dword);
  logic lookup_hit;
  logic [63:0] lookup_data;
  lq_l0_cache #(
      .DEPTH(DEPTH),
      .XLEN(XLEN),
      .PRE_INDEX(1'b1),
      .STORE_DEFER(1'b1)
  ) u_l0 (
      .i_clk,
      .i_rst_n(rst_n),
      .i_lookup_addr(lookup_addr),
      .i_lookup_cap(lookup_cap),
      .o_lookup_hit(lookup_hit),
      .o_lookup_valid(),
      .o_lookup_match(),
      .o_lookup_data(lookup_data),
      .i_fill_valid(fill_write && !fill_kill),
      .i_fill_write(fill_write),
      .i_fill_kill(fill_kill),
      .i_fill_addr(fill_addr),
      .i_fill_data(fill_data),
      .i_invalidate_valid(st_go),
      .i_invalidate_addr(st_addr),
      .i_store_data(st_data),
      .i_store_strb(st_strb),
      .i_invalidate_block(st_zero),
      .i_invalidate2_valid(amo_go),
      .i_invalidate2_addr(amo_addr),
      .i_lookup_invalidate_valid(st_go),
      .i_lookup_invalidate_addr(st_addr),
      .i_lookup_invalidate_block(st_zero),
      .i_invalidate_line_valid(line_inval),
      .i_invalidate_line_addr(cut_addr),
      .i_query_line_addr(cut_addr),
      .o_query_line_valid(l0_query_valid),
      .i_flush_all(flush),
      .i_lookup_index_lo(index_lo(lookup_addr)),
      .i_fill_index_lo(index_lo(fill_addr)),
      .i_invalidate_index_lo(index_lo(st_addr)),
      .i_invalidate2_index_lo(index_lo(amo_addr))
  );

  // ---------------------------------------------------------------------------
  // Check and non-vacuity
  // ---------------------------------------------------------------------------
  wire f_hit = lookup_addr == f_addr && lookup_hit;
  always_comb
    if (rst_n && f_hit)
      p_l0_hit_local : assert (!(riscv_pkg::RVY && lookup_cap) && lane(lookup_data) == f_local);
  // Vary only the lookup type between two hits on the same aligned
  // dword. A granule request must miss even when its low half is live.
  wire quiet = !flush && !st_go && !amo_go && !line_inval && !fill_write;
  logic hit_q, probe_q;
  always_ff @(posedge i_clk) begin
    hit_q <= rst_n && quiet && f_hit && !lookup_cap && !f_addr[3];
    probe_q <= rst_n && hit_q && quiet && lookup_cap && lookup_addr == f_addr &&
        lookup_hit == !riscv_pkg::RVY;
  end
  always_comb if (rst_n) c_granule_probe : cover (probe_q && f_hit && !lookup_cap);

  // A clean answer stays true through the hold: no dword of the cut line
  // hits after the query. (The query itself is tag-blind, so a fill of
  // another line at the same indices may still raise it.)
  always_comb
    if (rst_n && (cut_q == CutDecide || cut_q == CutEnd) && clean_q &&
        lookup_addr[PA-1:5] == cut_line_q)
      p_clean_answer_holds : assert (!lookup_hit);

  // An external write after a clean answer changed the byte while a record
  // of it was pending.
  logic crossed_q;
  always_ff @(posedge i_clk)
    if (!rst_n || rec_count_q == '0) crossed_q <= 1'b0;
    else if (external_lands && clean_q && external_mask[LANE] && lane(external_data) != f_mem_q)
      crossed_q <= 1'b1;
  // The dword's entry was last written by a surviving read fill.
  logic filled_q;
  always_ff @(posedge i_clk)
    if (!rst_n || f_store || f_amo || flush || (line_inval && cut_line_q == f_dword[PA-1:5]))
      filled_q <= 1'b0;
    else if (f_fill && !f_kill) filled_q <= 1'b1;
  logic [RECORDS-1:0] rec_full_q;
  always_ff @(posedge i_clk)
    if (rst_n) begin
      if (install) for (int r = 0; r + 1 < int'(RECORDS); r++) rec_full_q[r] <= rec_full_q[r+1];
      if (f_store) rec_full_q[rec_count_q-CountW'(install)] <= st_zero || st_be == 8'hff;
    end
  wire youngest_partial = rec_count_q != '0 && !rec_full_q[rec_count_q-1'b1];
  always_comb
    if (rst_n) begin
      // A hit on bytes the L1D has not installed yet, from a full or a
      // partial store.
      c_hit_pending_full : cover (f_hit && rec_count_q != '0 && !youngest_partial);
      c_hit_pending_partial : cover (f_hit && youngest_partial && rec_mask_q[rec_count_q-1'b1]);
      // A store allocated after a clean cut answer, and hit across the
      // external write that lands before its installation.
      c_hit_across_external : cover (f_hit && crossed_q);
      // A plain cached store of the line after a clean answer, inside the
      // hold, its strobes withheld.
      c_store_after_clean :
      cover (f_store && !st_zero && !st_sc && st_be == 8'hff && clean_q &&
             (cut_q == CutDecide || cut_q == CutEnd) && cut_line_q == f_dword[PA-1:5]);
      // A read ordered after the external write fills its value.
      c_fill_after_external : cover (f_fill && !f_kill && read_ext_q);
      // A plain cached store of the cut line during the hold, its strobes
      // withheld.
      c_store_in_cut : cover (f_store && f_cut && !st_zero && !st_sc && st_be == 8'hff);
      // Both admission answers on the tracked line.
      c_clean_answer : cover (cut_q == CutDecide && clean_q && cut_line_q == f_dword[PA-1:5]);
      c_l0_held_answer : cover (cut_q == CutDecide && l0_held_q && cut_line_q == f_dword[PA-1:5]);
      // A hit on a filled value after an installation.
      c_hit_filled : cover (f_hit && filled_q && rec_count_q == '0 && f_mem_q != f_init);
    end

  // Track one changing byte through a deferred masked write. Its installation
  // coincides with a different-set fill offer. A cut of the written line
  // starts on the next cycle and the held answer forces invalidation.
  wire partial_launch = f_store && !st_zero && st_strb[LANE] && !(&st_be) &&
      rec_count_q == '0 && lane(
      st_data
  ) != f_mem_q && !flush;
  wire other_set = other_fill_go && !other_fill_kill && other_fill_dword[5] != f_dword[5];
  logic partial_q, installed_q, cutting_q;
  // This miss must still exercise an ordinary lookup, so capability
  // bypass cannot witness the effect of the external invalidation.
  wire external_miss = !lookup_cap && cutting_q && external_lands && l0_held_q &&
      external_mask[LANE] && lane(
      external_data
  ) != f_mem_q && lookup_addr == f_addr && !lookup_hit && !st_go && !amo_go && !flush;
  logic partial_from_fill_q, refill_read_q, refilled_q;
  always_ff @(posedge i_clk) begin
    if (!rst_n) begin
      partial_q <= 1'b0;
      installed_q <= 1'b0;
      cutting_q <= 1'b0;
      partial_from_fill_q <= 1'b0;
      refill_read_q <= 1'b0;
      refilled_q <= 1'b0;
    end else begin
      partial_q   <= partial_launch;
      installed_q <= partial_q && install && other_set && !st_go && !amo_go && !flush;
      if (f_store || f_amo || flush || capture) begin
        cutting_q <= installed_q && capture && f_cut && f_hit && lane(lookup_data) == f_mem_q &&
            !f_store && !f_amo && !flush;
      end else if (external_lands) cutting_q <= 1'b0;
      c_install_cut : cover (cutting_q && cut_q == CutDecide && l0_held_q);
      c_external_miss : cover (external_miss);

      // Start with a filled entry. Read on the miss, refill the external
      // byte on the next cycle and hit it one cycle later, after the fill.
      if (partial_launch) partial_from_fill_q <= filled_q;
      refill_read_q <= partial_from_fill_q && external_miss && lane(
          external_data
      ) != f_init && read_go && read_ok && !f_kill;
      refilled_q <= refill_read_q && f_fill && read_ext_q && !f_kill && !flush;
    end
  end
  // Sample the lookup in the same frame as p_l0_hit_local.
  always_comb
    if (rst_n && refilled_q && !fill_write)
      c_post_refill_hit : cover (f_hit && lane(lookup_data) == f_mem_q);
endmodule
