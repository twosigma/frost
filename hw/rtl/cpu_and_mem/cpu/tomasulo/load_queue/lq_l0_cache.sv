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
 * LQ L0 Data Cache
 *
 * Direct-mapped L0 data cache for the load queue: dword-granule (aligned
 * 8-byte) lines, valid bits in flip-flops, tag and data arrays in LUTRAM
 * (hw/rtl/README.md, "Data-tier bus contract").
 *
 * Lookup is combinational, so a hit lands in the same cycle as the address.
 * A line holds the whole aligned dword and consumers extract by addr[2:0].
 * Each fill writes one full memory-response beat; a lookup sees it from the
 * next cycle.
 *
 * MMIO addresses in the zero-extended 01 quadrant always miss; DDR is
 * cacheable even when its upper addresses share those low quadrant bits.
 *
 * Reset clears all L0 entries. With a second Normal writer, a qualifying read
 * fence, `LR.aq`, `LR.aqrl` or `SC.aqrl` at the ROB head also clears them.
 * i_flush_all clears every valid bit. Lines stay hot across ordinary pipeline
 * flushes.
 * A precise SC can install data before its response. A failed response
 * invalidates that dword before the handler can load it.
 *
 * SQ launches and head-serialized operations have separate dword ports.
 * DMA writes use a tag-blind line port. A cached cbo.zero widens the SQ
 * port to its 64-byte block, tag-blind. A store with zero strobes
 * invalidates its dword. Otherwise a hit updates the
 * enabled bytes and a full dword may allocate. A store update owns the RAM
 * write port over a coincident read fill. Port 2 and DMA invalidations win
 * over both kinds of write.
 *
 * The index is hashed: a dword sits at index bits [2:0] = addr[5:3] ^
 * addr[T+2:T], where T = 3 + log2(DEPTH) is the lowest tag bit; the upper
 * index bits stay addr[T-1:6]. Each 64-byte block keeps its eight entries (a
 * permutation within them), so block and line groups, bank selects and
 * contiguous data map as with addr[T-1:3]. At DEPTH 512, the same offset in
 * pages with distinct addr[14:12] values uses different entries. Index and tag
 * still name one address. Depending on the starting address, a stride of one
 * page plus one dword can map consecutive nodes to one entry, where addr[T-1:3]
 * would keep them apart. With PRE_INDEX the caller supplies those three index
 * bits on i_*_index_lo for each port.
 *
 * STORE_DEFER moves a store's RAM and valid-bit write one cycle after its
 * launch, so every store term at a LUTRAM write port or valid flop comes
 * from a register. The launch cycle reads the store's tag, compares it and
 * registers a verdict: update (a full dword, or a partial store that hits),
 * clear (the entry may hold the dword, but a same-cycle fill, port 2
 * invalidation or earlier store left its state unknown), or nothing (the
 * entry holds another dword or none). The next cycle applies that verdict
 * as the store port of the non-deferred design, and its lookup misses on the
 * store's dword, as the launch cycle's does. A tag-blind block clear stays in
 * the launch cycle. A pending update also answers the coherence line query.
 */

module lq_l0_cache #(
    parameter int unsigned DEPTH = riscv_pkg::LqL0Depth,
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter bit PRE_INDEX = 1'b0,
    parameter bit STORE_DEFER = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    // Lookup (combinational read)
    input  logic [                  XLEN-1:0] i_lookup_addr,
    output logic                              o_lookup_hit,
    // Complete the valid-bit read in parallel with the tag and all vetoes.
    // A hit is the conjunction. Completion can use the two parts directly.
    output logic                              o_lookup_valid,
    output logic                              o_lookup_match,
    output logic [riscv_pkg::MemDataBits-1:0] o_lookup_data,  // aligned dword line

    // Fill (write on memory response)
    input logic                              i_fill_valid,
    // The fill's write without its late kill, and the kill (a store to the
    // response's dword, or a coherent cut or DMA invalidation of its line),
    // for the RAM write enables, the valid bits and the deferred store's
    // verdict, which apply the kill late. i_fill_write && !i_fill_kill
    // equals i_fill_valid.
    input logic                              i_fill_write,
    input logic                              i_fill_kill,
    input logic [                  XLEN-1:0] i_fill_addr,
    input logic [riscv_pkg::MemDataBits-1:0] i_fill_data,

    // Invalidate valid bits on the clock edge.
    input logic            i_invalidate_valid,
    input logic [XLEN-1:0] i_invalidate_addr,
    input logic [    63:0] i_store_data = '0,
    input logic [     7:0] i_store_strb = '0,
    // With i_invalidate_valid: clear the eight dword entries of the 64-byte
    // block at i_invalidate_addr, tag-blind, instead of its dword.
    input logic            i_invalidate_block = 1'b0,
`ifdef FROST_RVY
    // AMOSWAP.Y uses the block invalidation on completion. Its address
    // is independent of the SQ dword port. The two never launch together.
    input logic            i_swap_block = 1'b0,
    input logic [XLEN-1:0] i_swap_addr = '0,
`endif

    // Head-serialized AMO writes, vector stores and rejected Normal SCs
    // share a separate dword invalidation port.
    input logic            i_invalidate2_valid,
    input logic [XLEN-1:0] i_invalidate2_addr,

    // Suppress same-cycle SQ store hits. Port 2 only clears on the edge.
    input logic            i_lookup_invalidate_valid,
    input logic [XLEN-1:0] i_lookup_invalidate_addr,
    // Suppress a same-cycle hit anywhere in that address's 64-byte block.
    input logic            i_lookup_invalidate_block = 1'b0,
    // RVY: the lookup is for a capability load, which reads a 16-byte granule
    // and its tag. The cache holds single dwords and never answers it.
    input logic            i_lookup_cap = 1'b0,
    // Line invalidate (DMA coherence): clear the four dword entries of a
    // 32-byte line, tag-blind, and suppress a same-cycle hit on any of them.
    input logic            i_invalidate_line_valid,
    input logic [XLEN-1:0] i_invalidate_line_addr,

    // Coherence query: whether any entry at the four dword indices of a
    // 32-byte line is valid, whatever its tag.
    input  logic [XLEN-1:0] i_query_line_addr = '0,
    output logic            o_query_line_valid,

    // Clear all valid bits.
    input logic i_flush_all,

`ifdef WBUF_FILL_VETO_PROOF
    // A response fill writes the tag and data RAMs or sets a valid bit.
    output logic o_f_fill_write,
`endif

    // With PRE_INDEX: index bits [2:0] of the lookup, fill, store
    // (i_invalidate_addr) and port 2 (i_invalidate2_addr) addresses, as
    // l0_index() forms them.
    input logic [2:0] i_lookup_index_lo = '0,
    input logic [2:0] i_fill_index_lo = '0,
    input logic [2:0] i_invalidate_index_lo = '0,
    input logic [2:0] i_invalidate2_index_lo = '0
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  wire sim_reset_seen_q = reset_seen_q;
`endif
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
`endif

  // ===========================================================================
  // Local Parameters
  // ===========================================================================
  localparam int unsigned IndexWidth = $clog2(DEPTH);
  // Include every configured physical address bit in the tag; otherwise
  // upper DDR lines can falsely hit a low-address L0 entry.
  localparam int unsigned TagWidth   = riscv_pkg::PhysAddrBits - 3 - IndexWidth;

  // Four adjacent dwords form one DMA line. The index needs at least one
  // bit above that line, and at least one physical tag bit must remain.
  initial begin
    if (DEPTH < 8 || DEPTH > 2 ** 28 || (DEPTH & (DEPTH - 1)) != 0)
      $fatal(1, "L0 DEPTH must be a power of two in [8, 2**28]");
    if (XLEN < riscv_pkg::PhysAddrBits)
      $fatal(1, "L0 XLEN must cover the configured physical address width");
    if (TagWidth < 3) $fatal(1, "L0 index hash needs three tag bits");
  end

  // Index of an address: addr[3 +: IndexWidth] with the three lowest tag bits
  // folded into the three lowest index bits.
  function automatic logic [IndexWidth-1:0] l0_index(input logic [XLEN-1:0] addr);
    l0_index = addr[3+:IndexWidth];
    l0_index[2:0] = addr[5:3] ^ addr[(3+IndexWidth)+:3];
  endfunction

  // ===========================================================================
  // Storage
  // ===========================================================================
  logic [DEPTH-1:0] valid;
  logic [TagWidth-1:0] tag_lookup_rd;
  logic [TagWidth-1:0] tag_inv_rd;
  logic [TagWidth-1:0] tag_inv2_rd;
  logic [riscv_pkg::MemDataBits-1:0] data_lookup_rd;

  // ===========================================================================
  // Address decomposition
  // ===========================================================================
  // Dword-granule: addr[2:0] ignored, index = l0_index(addr), tag =
  // addr[(3+IndexWidth) +: TagWidth]

  // An index from the address, or with PRE_INDEX its upper bits from the
  // address and bits [2:0] from the caller's register.
  function automatic logic [IndexWidth-1:0] port_index(input logic [XLEN-1:0] addr,
                                                       input logic [2:0] pre_lo);
    port_index = l0_index(addr);
    if (PRE_INDEX) port_index[2:0] = pre_lo;
  endfunction

  wire [IndexWidth-1:0] lookup_index = port_index(i_lookup_addr, i_lookup_index_lo);
  // Line groups (index >> 2) of the coherence query and DMA invalidation.
  wire [IndexWidth-1:0] query_line_full = l0_index(i_query_line_addr);
  wire [IndexWidth-1:0] line_full = l0_index(i_invalidate_line_addr);
  wire [IndexWidth-3:0] query_line_index = query_line_full[IndexWidth-1:2];
  wire [IndexWidth-3:0] line_index = line_full[IndexWidth-1:2];
  wire [TagWidth-1:0] lookup_tag = i_lookup_addr[(3+IndexWidth)+:TagWidth];
  // Decode the full zero-extended MMIO quadrant. Upper DDR addresses can
  // share bits [31:30] and must remain cacheable.
  // BRAM and DDR are cacheable; a store updates or clears its dword.
  wire lookup_mmio = riscv_pkg::pma_device_quadrant(i_lookup_addr);

  wire [IndexWidth-1:0] fill_index = port_index(i_fill_addr, i_fill_index_lo);
  wire [TagWidth-1:0] fill_tag = i_fill_addr[(3+IndexWidth)+:TagWidth];

  wire [IndexWidth-1:0] inv_index = port_index(i_invalidate_addr, i_invalidate_index_lo);
  wire [TagWidth-1:0] inv_tag = i_invalidate_addr[(3+IndexWidth)+:TagWidth];

  wire [IndexWidth-1:0] inv2_index = port_index(i_invalidate2_addr, i_invalidate2_index_lo);
  wire [TagWidth-1:0] inv2_tag = i_invalidate2_addr[(3+IndexWidth)+:TagWidth];

  // A block invalidation ignores the three hashed bits. The swap
  // completion can therefore select its block without selecting a tag
  // RAM read address or affecting the deferred store's hit check.
`ifdef FROST_RVY
  wire block_clear = (i_invalidate_valid && i_invalidate_block) || i_swap_block;
  wire [IndexWidth-1:0] block_index = i_swap_block ? i_swap_addr[3+:IndexWidth] : inv_index;
`elsif FORMAL
  wire block_clear = i_invalidate_valid && i_invalidate_block;
  wire [IndexWidth-1:0] block_index = inv_index;
`endif

  // Only the block compare (index >> 3, which the hash leaves alone) reads
  // the same-cycle invalidation's index.
  wire [IndexWidth-1:0] lookup_inv_index = i_lookup_invalidate_addr[3+:IndexWidth];
  logic invalidate_fill_entry;
  logic invalidate_existing_entry;
  logic invalidate2_fill_entry;
  logic invalidate2_existing_entry;
  logic lookup_hit_array;
  logic lookup_fill_bypass;
  logic lookup_invalidated;
  localparam int unsigned TagChunks = (TagWidth + 2) / 3;
  localparam int unsigned TagGroups = (TagChunks + 5) / 6;
  (* keep = "true" *)logic [TagChunks-1:0] lookup_tag_chunks;
  (* keep = "true" *)logic [TagGroups-1:0] lookup_tag_groups;
  (* keep = "true" *) logic [TagChunks-1:0] inv_tag_chunks, inv2_tag_chunks;
  (* keep = "true" *) logic [TagGroups-1:0] inv_tag_groups, inv2_tag_groups;
  wire inv_tag_match = &inv_tag_groups;
  wire inv2_tag_match = &inv2_tag_groups;

  // Write-through stores update matching L0 bytes. Full dwords may allocate.
  // A coincident response fill can be dropped safely.
  // The store port that writes this cycle: the launch itself, or with
  // STORE_DEFER the registered verdict of the previous cycle's launch.
  // s_update writes the RAM and sets the valid bit (update or allocation);
  // s_clear invalidates the entry at s_index when s_clear_match holds.
  logic s_update, s_clear, s_clear_match;
  logic [IndexWidth-1:0] s_index;
  logic [TagWidth-1:0] s_tag;
  logic [63:0] s_data;
  logic [7:0] s_strb;
  // The store's dword address (index and tag bits) beside s_index, and with
  // STORE_DEFER whether a pending update or clear makes a lookup of it miss.
  logic [IndexWidth+TagWidth-1:0] s_dword;
  logic s_pending;
  if (STORE_DEFER) begin : gen_store_defer
    // Launch-cycle verdict. Events on this clock edge at the store's index
    // decide it before the RAM read does: a DMA line clear leaves the entry
    // empty; a port 2 invalidation, or a fill of the store's own dword, leaves
    // it unknown (clear); another dword's fill replaces it; the previous
    // store's update leaves its own dword and a clear leaves none.
    // Precompute both verdicts before the LQ's late fill permission and kill.
    // Only a fill that takes the RAM port at this index replaces the entry.
    // In that case only a full store can update it, even if the old tag hit.
    wire st_launch = i_invalidate_valid && !i_invalidate_block && !i_flush_all;
    wire st_full = &i_store_strb;
    wire st_any = |i_store_strb;
    wire line_same = i_invalidate_line_valid && (line_index == inv_index[IndexWidth-1:2]);
    wire inv2_same = i_invalidate2_valid && (inv2_index == inv_index);
    (* keep = "true" *) logic fill_candidate;
    assign fill_candidate = !s_update && (fill_index == inv_index);
    wire update_same = s_update && (s_index == inv_index);
    wire clear_same = s_clear && (s_index == inv_index);
    wire hit_nofill = !line_same && !inv2_same &&
        (update_same ? (s_tag == inv_tag) : (!clear_same && valid[inv_index] && inv_tag_match));
    (* keep = "true" *) logic update_nofill, update_fill, clear_nofill, clear_fill;
    assign update_fill = st_launch && !line_same && !inv2_same && st_full;
    assign update_nofill = update_fill || (st_launch && st_any && hit_nofill);
    assign clear_nofill = st_launch && (inv2_same || (!st_any && hit_nofill));
    assign clear_fill = st_launch && !update_fill && (inv2_same || (fill_tag == inv_tag));
    wire replace_entry = fill_candidate && i_fill_write && !i_fill_kill;
    wire update_d = replace_entry ? update_fill : update_nofill;
    wire clear_d = replace_entry ? clear_fill : clear_nofill;
    logic update_q, clear_q;
    logic [IndexWidth-1:0] index_q;
    logic [TagWidth-1:0] tag_q;
    logic [63:0] data_q;
    logic [7:0] strb_q;
    logic [IndexWidth+TagWidth-1:0] dword_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        update_q <= 1'b0;
        clear_q  <= 1'b0;
      end else begin
        update_q <= update_d;
        clear_q  <= clear_d;
      end
      index_q <= inv_index;
      tag_q   <= inv_tag;
      data_q  <= i_store_data;
      strb_q  <= i_store_strb;
      dword_q <= i_invalidate_addr[3+:(IndexWidth+TagWidth)];
    end
    assign s_update = update_q;
    assign s_clear = clear_q;
    // The verdict already holds the tag compare: the clear is tag-blind.
    assign s_clear_match = 1'b1;
    assign s_index = index_q;
    assign s_tag = tag_q;
    assign s_data = data_q;
    assign s_strb = strb_q;
    assign s_dword = dword_q;
    assign s_pending = update_q || clear_q;
`ifdef FORMAL
    // Each verdict names the entry state the launch edge left, read back
    // through the free lookup port: nothing means the dword is absent, a
    // partial update means it is present; after a clear's edge it is absent.
    logic f_launch_q = 1'b0;
    logic f_clear_q = 1'b0;
    logic [IndexWidth+TagWidth-1:0] f_clear_dword_q;
    wire f_lookup_names_store = i_lookup_addr[3+:(IndexWidth+TagWidth)] == dword_q;
    always @(posedge i_clk) begin
      f_launch_q <= i_rst_n && st_launch;
      f_clear_q <= i_rst_n && clear_q;
      f_clear_dword_q <= dword_q;
      if (i_rst_n && f_launch_q && f_lookup_names_store) begin
        if (!update_q && !clear_q) p_defer_nothing_absent : assert (!lookup_hit_array);
        if (update_q && !(&strb_q)) p_defer_update_present : assert (lookup_hit_array);
      end
      if (i_rst_n && f_clear_q && i_lookup_addr[3+:(IndexWidth+TagWidth)] == f_clear_dword_q)
        p_defer_clear_absent : assert (!lookup_hit_array);
      if (i_rst_n) begin
        c_defer_partial_update : cover (update_q && !(&strb_q));
        c_defer_unknown_clear : cover (clear_q && f_launch_q);
        c_defer_back_to_back : cover (update_q && st_launch && (inv_index == index_q));
      end
    end
`endif
  end else begin : gen_store_now
    assign s_update = i_invalidate_valid && !i_invalidate_block && (|i_store_strb) &&
        ((&i_store_strb) || (valid[inv_index] && inv_tag_match));
    assign s_clear = i_invalidate_valid;
    assign s_clear_match = inv_tag_match;
    assign s_index = inv_index;
    assign s_tag = inv_tag;
    assign s_data = i_store_data;
    assign s_strb = i_store_strb;
    assign s_dword = i_invalidate_addr[3+:(IndexWidth+TagWidth)];
    assign s_pending = 1'b0;
  end
  wire store_update = s_update;
  // A deferred update sets its valid bit on this edge, so the query also
  // names it, as the launch-cycle write's next valid bit would.
  assign o_query_line_valid = (|valid[{query_line_index, 2'b00}+:4]) ||
      (STORE_DEFER && s_update && (s_index[IndexWidth-1:2] == query_line_index));
  wire ram_write = store_update || i_fill_valid;
  // The data and tag RAMs take the write through i_fill_write and the kill,
  // which enters each write enable's last gate; the valid bits take them per
  // 8-entry group (coherent_l0_flags); the invalidation checks keep
  // i_fill_valid.
  wire fill_ram_write = i_fill_write && !i_fill_kill;
`ifdef WBUF_FILL_VETO_PROOF
  assign o_f_fill_write = fill_ram_write || i_fill_valid;
`endif
  wire ram_write_en = store_update || fill_ram_write;
  wire [IndexWidth-1:0] ram_index = store_update ? s_index : fill_index;
  wire [TagWidth-1:0] ram_tag = store_update ? s_tag : fill_tag;
  wire [63:0] ram_data = store_update ? s_data : i_fill_data;
  wire [7:0] ram_strobe = store_update ? s_strb : {8{fill_ram_write}};

  // Duplicate the tag LUTRAM for independent lookup and invalidate reads.
  // Byte enables of their own avoid a read/modify/write mux on the store
  // path. Deeper than one LUTRAM, each RAM is split into banks of 64 entries,
  // so a bank's write enable is one gate: the store hit and the fill write
  // select last, between bank selects decoded from the early indices. A read
  // selects its bank's output by the index's high bits, as an inferred
  // deeper RAM does.
  localparam int unsigned BankBits = IndexWidth > 6 ? 6 : IndexWidth;
  localparam int unsigned Banks = 2 ** (IndexWidth - BankBits);
  (* keep = "true" *) logic [Banks-1:0] fill_bank_sel, store_bank_sel;
  (* keep = "true" *) logic [Banks-1:0][7:0] store_bank_strb;
  logic [Banks-1:0] bank_tag_write;
  logic [Banks-1:0][7:0] bank_data_write;
  logic [Banks-1:0][TagWidth-1:0] bank_tag_lookup_rd, bank_tag_inv_rd, bank_tag_inv2_rd;
  logic [Banks-1:0][riscv_pkg::MemDataBits-1:0] bank_data_rd;
  if (Banks > 1) begin : gen_banked
    localparam int unsigned SelBits = IndexWidth - BankBits;
    wire [ SelBits-1:0] fill_bank = fill_index[IndexWidth-1:BankBits];
    wire [ SelBits-1:0] inv_bank = inv_index[IndexWidth-1:BankBits];
    wire [ SelBits-1:0] inv2_bank = inv2_index[IndexWidth-1:BankBits];
    wire [ SelBits-1:0] lookup_bank = lookup_index[IndexWidth-1:BankBits];
    wire [ SelBits-1:0] store_bank = s_index[IndexWidth-1:BankBits];
    wire [BankBits-1:0] bank_index = ram_index[BankBits-1:0];
    for (genvar bank = 0; bank < Banks; bank++) begin : gen_bank
      assign fill_bank_sel[bank] = fill_bank == SelBits'(bank);
      assign store_bank_sel[bank] = store_bank == SelBits'(bank);
      assign store_bank_strb[bank] = s_strb & {8{store_bank_sel[bank]}};
      assign bank_tag_write[bank] = store_update ? store_bank_sel[bank] :
          i_fill_write && fill_bank_sel[bank] && !i_fill_kill;
      assign bank_data_write[bank] = store_update ? store_bank_strb[bank] :
          {8{i_fill_write && fill_bank_sel[bank] && !i_fill_kill}};
      sdp_dist_ram #(
          .ADDR_WIDTH(BankBits),
          .DATA_WIDTH(TagWidth)
      ) u_tag_lookup_ram (
          .i_clk,
          .i_write_enable (bank_tag_write[bank]),
          .i_write_address(bank_index),
          .i_read_address (lookup_index[BankBits-1:0]),
          .i_write_data   (ram_tag),
          .o_read_data    (bank_tag_lookup_rd[bank])
      );
      sdp_dist_ram #(
          .ADDR_WIDTH(BankBits),
          .DATA_WIDTH(TagWidth)
      ) u_tag_inv_ram (
          .i_clk,
          .i_write_enable (bank_tag_write[bank]),
          .i_write_address(bank_index),
          .i_read_address (inv_index[BankBits-1:0]),
          .i_write_data   (ram_tag),
          .o_read_data    (bank_tag_inv_rd[bank])
      );
      sdp_dist_ram #(
          .ADDR_WIDTH(BankBits),
          .DATA_WIDTH(TagWidth)
      ) u_tag_inv2_ram (
          .i_clk,
          .i_write_enable (bank_tag_write[bank]),
          .i_write_address(bank_index),
          .i_read_address (inv2_index[BankBits-1:0]),
          .i_write_data   (ram_tag),
          .o_read_data    (bank_tag_inv2_rd[bank])
      );
      for (genvar byte_idx = 0; byte_idx < 8; byte_idx++) begin : gen_data_bytes
        sdp_dist_ram #(
            .ADDR_WIDTH(BankBits),
            .DATA_WIDTH(8)
        ) u_data_ram (
            .i_clk,
            .i_write_enable(bank_data_write[bank][byte_idx]),
            .i_write_address(bank_index),
            .i_read_address(lookup_index[BankBits-1:0]),
            .i_write_data(ram_data[8*byte_idx+:8]),
            .o_read_data(bank_data_rd[bank][8*byte_idx+:8])
        );
      end
    end
    assign tag_lookup_rd = bank_tag_lookup_rd[lookup_bank];
    assign tag_inv_rd = bank_tag_inv_rd[inv_bank];
    assign tag_inv2_rd = bank_tag_inv2_rd[inv2_bank];
    assign data_lookup_rd = bank_data_rd[lookup_bank];
  end else begin : gen_single
    assign fill_bank_sel = '0;
    assign store_bank_sel = '0;
    assign store_bank_strb = '0;
    assign bank_tag_write = '0;
    assign bank_data_write = '0;
    assign bank_tag_lookup_rd = '0;
    assign bank_tag_inv_rd = '0;
    assign bank_tag_inv2_rd = '0;
    assign bank_data_rd = '0;
    sdp_dist_ram #(
        .ADDR_WIDTH(IndexWidth),
        .DATA_WIDTH(TagWidth)
    ) u_tag_lookup_ram (
        .i_clk,
        .i_write_enable (ram_write_en),
        .i_write_address(ram_index),
        .i_read_address (lookup_index),
        .i_write_data   (ram_tag),
        .o_read_data    (tag_lookup_rd)
    );
    sdp_dist_ram #(
        .ADDR_WIDTH(IndexWidth),
        .DATA_WIDTH(TagWidth)
    ) u_tag_inv_ram (
        .i_clk,
        .i_write_enable (ram_write_en),
        .i_write_address(ram_index),
        .i_read_address (inv_index),
        .i_write_data   (ram_tag),
        .o_read_data    (tag_inv_rd)
    );
    sdp_dist_ram #(
        .ADDR_WIDTH(IndexWidth),
        .DATA_WIDTH(TagWidth)
    ) u_tag_inv2_ram (
        .i_clk,
        .i_write_enable (ram_write_en),
        .i_write_address(ram_index),
        .i_read_address (inv2_index),
        .i_write_data   (ram_tag),
        .o_read_data    (tag_inv2_rd)
    );
    for (genvar byte_idx = 0; byte_idx < 8; byte_idx++) begin : gen_data_bytes
      sdp_dist_ram #(
          .ADDR_WIDTH(IndexWidth),
          .DATA_WIDTH(8)
      ) u_data_ram (
          .i_clk,
          .i_write_enable(ram_strobe[byte_idx]),
          .i_write_address(ram_index),
          .i_read_address(lookup_index),
          .i_write_data(ram_data[8*byte_idx+:8]),
          .o_read_data(data_lookup_rd[8*byte_idx+:8])
      );
    end
  end

  // ===========================================================================
  // Combinational Lookup
  // ===========================================================================
  // Compare the fill and store candidates independently of the late store
  // tag hit. Selecting the RAM's address/tag before comparing them again
  // puts two tag comparisons in series on the valid-bit path.
  // The writing store port (s_*) is the launch, or with STORE_DEFER the
  // registered verdict.
  wire fill_at_inv = i_fill_valid && fill_index == s_index;
  wire fill_at_inv2 = i_fill_valid && fill_index == inv2_index;
  wire store_at_inv2 = s_index == inv2_index;
  wire inv2_store_fill = store_at_inv2 && s_tag == inv2_tag;
  wire inv2_read_fill = fill_at_inv2 && fill_tag == inv2_tag;
  wire inv2_store_replaces = store_at_inv2 && s_tag != inv2_tag;
  wire inv2_read_replaces = fill_at_inv2 && fill_tag != inv2_tag;
  assign invalidate_fill_entry = s_clear && !store_update && fill_at_inv && fill_tag == s_tag;
  assign invalidate_existing_entry = s_clear && !store_update &&
      valid[s_index] && s_clear_match && !(fill_at_inv && fill_tag != s_tag);
  assign invalidate2_fill_entry = i_invalidate2_valid &&
      (store_update ? inv2_store_fill : inv2_read_fill);
  assign invalidate2_existing_entry = i_invalidate2_valid &&
      valid[inv2_index] && inv2_tag_match &&
      !(store_update ? inv2_store_replaces : inv2_read_replaces);
  // Three-bit comparisons fit one LUT6. Keep two balanced reduction levels
  // instead of allowing the wide tag equality to become a carry chain after
  // the asynchronous tag RAM, on the same-cycle load-launch path.
  for (genvar c = 0; c < TagChunks; c++) begin : gen_lookup_tag_chunk
    localparam int unsigned Bits = (TagWidth - 3 * c < 3) ? TagWidth - 3 * c : 3;
    assign lookup_tag_chunks[c] = tag_lookup_rd[3*c+:Bits] == lookup_tag[3*c+:Bits];
    assign inv_tag_chunks[c] = tag_inv_rd[3*c+:Bits] == inv_tag[3*c+:Bits];
    assign inv2_tag_chunks[c] = tag_inv2_rd[3*c+:Bits] == inv2_tag[3*c+:Bits];
  end
  for (genvar g = 0; g < TagGroups; g++) begin : gen_lookup_tag_group
    localparam int unsigned Chunks = (TagChunks - 6 * g < 6) ? TagChunks - 6 * g : 6;
    assign lookup_tag_groups[g] = &lookup_tag_chunks[6*g+:Chunks];
    assign inv_tag_groups[g] = &inv_tag_chunks[6*g+:Chunks];
    assign inv2_tag_groups[g] = &inv2_tag_chunks[6*g+:Chunks];
  end
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (reset_seen_q && i_rst_n) begin
      p_fill_write_matches_fill_valid : assert ((i_fill_write && !i_fill_kill) == i_fill_valid);
    end
  end
`endif
  assign lookup_hit_array   = valid[lookup_index] && (&lookup_tag_groups);
  // No same-cycle fill forwarding, for timing. A filled line is visible
  // on the next cycle.
  assign lookup_fill_bypass = 1'b0;
  // Index and tag equal is address equal, so the same-cycle invalidation
  // compares the dword addresses themselves (as many bits) and needs no
  // hashed index.
  assign lookup_invalidated =
      i_lookup_invalidate_valid &&
      (i_lookup_invalidate_addr[3+:(IndexWidth+TagWidth)] ==
       i_lookup_addr[3+:(IndexWidth+TagWidth)]);
  // STORE_DEFER: a pending store write or clear of the looked-up dword. It
  // compares two registered addresses, beside lookup_invalidated.
  logic lookup_pending;
  assign lookup_pending = s_pending && (s_dword == i_lookup_addr[3+:(IndexWidth+TagWidth)]);
  logic lookup_line_invalidated;
  assign lookup_line_invalidated = (i_invalidate_line_valid &&
      (line_index == lookup_index[IndexWidth-1:2])) ||
      (i_lookup_invalidate_valid && i_lookup_invalidate_block &&
       (lookup_inv_index >> 3) == (lookup_index >> 3));
  if (1'b1) begin : gen_coherent_lookup_permission
    wire unblocked;
    lq_l0_lookup_permission #(
        .DEPTH(DEPTH)
    ) u_permission (
        .i_valid(valid),
        .i_index(lookup_index),
        .i_mmio(lookup_mmio),
        .i_invalidated(lookup_invalidated),
        .i_line_invalidated(lookup_line_invalidated),
        .i_pending(lookup_pending),
        .o_selected_valid(o_lookup_valid),
        .o_unblocked(unblocked)
    );
    assign o_lookup_match = unblocked && (&lookup_tag_groups) &&
        !(riscv_pkg::RVY && i_lookup_cap);
    assign o_lookup_hit = o_lookup_valid && o_lookup_match;
`ifndef SYNTHESIS
    always @(posedge i_clk)
      if (sim_reset_seen_q) begin
        p_lookup_permission_exact :
        assert (o_lookup_hit ==
          (!lookup_mmio && lookup_hit_array && !lookup_invalidated &&
           !lookup_line_invalidated && !lookup_pending && !(riscv_pkg::RVY && i_lookup_cap)));
      end
`endif
  end
  assign o_lookup_data = data_lookup_rd;

  // ===========================================================================
  // Sequential: Fill, Invalidate, Flush
  // ===========================================================================
  if (1'b1) begin : gen_coherent_valid
    logic [DEPTH-1:0] next_valid;
    coherent_l0_flags #(
        .DEPTH(DEPTH),
        .TAG_WIDTH(TagWidth)
    ) flags (
        .i_clk,
        .i_valid(valid),
        .i_fill_write(i_fill_write),
        .i_fill_kill(i_fill_kill),
        .i_fill_index(fill_index),
        .i_fill_tag(fill_tag),
        .i_store_update(store_update),
        .i_inv(s_clear),
        .i_inv_index(s_index),
        .i_inv_tag(s_tag),
        .i_inv_tag_match(s_clear_match),
        .i_inv2(i_invalidate2_valid),
        .i_inv2_index(inv2_index),
        .i_inv2_tag(inv2_tag),
        .i_inv2_tag_match(inv2_tag_match),
        .i_line(i_invalidate_line_valid),
        .i_line_index(line_index),
`ifdef FROST_RVY
        .i_block(block_clear),
        .i_block_index(block_index),
`else
        .i_block(i_invalidate_valid && i_invalidate_block),
        .i_block_index(inv_index),
`endif
        .o_next(next_valid)
    );
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush_all) valid <= '0;
      else valid <= next_valid;
    end
  end


  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifndef SYNTHESIS
  always @(posedge i_clk)
    if (sim_reset_seen_q) begin
      p_tag_reduction_exact :
      assert (lookup_hit_array == (valid[lookup_index] && (tag_lookup_rd == lookup_tag)));
      p_store_tag_reduction_exact : assert (inv_tag_match == (tag_inv_rd == inv_tag));
      p_amo_tag_reduction_exact : assert (inv2_tag_match == (tag_inv2_rd == inv2_tag));
      p_store_fill_invalidate_exact :
      assert (invalidate_fill_entry ==
        (s_clear && !store_update && ram_write &&
         ram_index == s_index && ram_tag == s_tag));
      p_store_existing_invalidate_exact :
      assert (invalidate_existing_entry ==
        (s_clear && !store_update && valid[s_index] && s_clear_match &&
         !(ram_write && ram_index == s_index && ram_tag != s_tag)));
      p_amo_fill_invalidate_exact :
      assert (invalidate2_fill_entry ==
        (i_invalidate2_valid && ram_write && ram_index == inv2_index && ram_tag == inv2_tag));
      p_amo_existing_invalidate_exact :
      assert (invalidate2_existing_entry ==
        (i_invalidate2_valid && valid[inv2_index] && tag_inv2_rd == inv2_tag &&
         !(ram_write && ram_index == inv2_index && ram_tag != inv2_tag)));
    end
  // The caller's index bits name the address on every port that writes or
  // invalidates (the LQ checks its lookup register itself).
  if (PRE_INDEX) begin : gen_pre_index_checks
    always @(posedge i_clk)
      if (sim_reset_seen_q && i_rst_n) begin
        if (i_fill_valid) p_fill_index_lo_exact : assert (fill_index == l0_index(i_fill_addr));
        if (i_invalidate_valid)
          p_store_index_lo_exact : assert (inv_index == l0_index(i_invalidate_addr));
        if (i_invalidate2_valid)
          p_amo_index_lo_exact : assert (inv2_index == l0_index(i_invalidate2_addr));
      end
  end
`endif
`ifdef FORMAL
`ifdef TOMASULO_WRAPPER_WBUF_PROOF
  // Follow every dword launch at the composed L0 port, including drains
  // with no write-through strobes. Block clears take effect at launch.
  // Predict the action from the entry left by this edge. A previous store
  // owns the RAM over a fill. A same-index AMO or a fill of this dword
  // makes a partial merge unsafe, so discard the entry instead.
  wire f_wb_launch = i_invalidate_valid && !i_invalidate_block && !i_flush_all;
  wire f_wb_line = i_invalidate_line_valid && line_index == (inv_index >> 2);
  wire f_wb_amo = i_invalidate2_valid && inv2_index == inv_index;
  wire f_wb_fill = i_fill_valid && !store_update && fill_index == inv_index;
  wire f_wb_hit = !f_wb_line && !f_wb_amo && !f_wb_fill &&
      (store_update && s_index == inv_index ? s_tag == inv_tag :
       !(s_clear && s_index == inv_index) && valid[inv_index] && tag_inv_rd == inv_tag);
  wire f_wb_update = f_wb_launch && !f_wb_line && !f_wb_amo &&
      ((&i_store_strb) || ((|i_store_strb) && f_wb_hit));
  wire f_wb_clear = f_wb_launch && !f_wb_update &&
      (f_wb_amo || (f_wb_fill && fill_tag == inv_tag) || f_wb_hit);

  logic f_wb_update_q, f_wb_clear_q;
  logic [IndexWidth-1:0] f_wb_index_q;
  logic [riscv_pkg::PhysAddrBits-1:3] f_wb_dword_q;
  logic [63:0] f_wb_data_q;
  logic [7:0] f_wb_strb_q;
  always_ff @(posedge i_clk) begin
    f_wb_update_q <= i_rst_n && f_wb_update;
    f_wb_clear_q <= i_rst_n && f_wb_clear;
    f_wb_index_q <= l0_index(i_invalidate_addr);
    f_wb_dword_q <= i_invalidate_addr[riscv_pkg::PhysAddrBits-1:3];
    f_wb_data_q <= i_store_data;
    f_wb_strb_q <= i_store_strb;
  end

  // On the deferred edge, AMO, line and block invalidations still win.
  // A fill replacing a cleared dword with another tag may remain valid.
  wire [TagWidth-1:0] f_wb_tag = f_wb_dword_q[riscv_pkg::PhysAddrBits-1:3+IndexWidth];
  wire f_wb_kill = (i_invalidate2_valid && inv2_index == f_wb_index_q && inv2_tag == f_wb_tag) ||
      (i_invalidate_line_valid && line_index == (f_wb_index_q >> 2)) ||
      (block_clear && (block_index >> 3) == (f_wb_index_q >> 3));
  wire f_wb_replace = i_fill_valid && fill_index == f_wb_index_q && fill_tag != f_wb_tag;
  wire f_wb_pending = (f_wb_update_q || f_wb_clear_q) &&
      i_lookup_addr[riscv_pkg::PhysAddrBits-1:3] == f_wb_dword_q;
  always_comb
    if (i_rst_n) begin
      p_wbuf_defer_update :
      assert (store_update == f_wb_update_q && (!f_wb_update_q ||
              (ram_write_en && ram_index == f_wb_index_q && ram_tag == f_wb_tag &&
               ram_data == f_wb_data_q && ram_strobe == f_wb_strb_q &&
               gen_coherent_valid.next_valid[f_wb_index_q] == !f_wb_kill)));
      p_wbuf_defer_clear :
      assert (s_clear == f_wb_clear_q && (!f_wb_clear_q ||
              (s_index == f_wb_index_q && s_tag == f_wb_tag &&
               (f_wb_replace || !gen_coherent_valid.next_valid[f_wb_index_q]))));
      p_wbuf_lookup_pending :
      assert (lookup_pending == f_wb_pending && (!f_wb_pending || !o_lookup_hit));
    end
`else

  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  always @(posedge i_clk) begin
    if (f_past_valid) assume (i_rst_n);
  end
`ifdef WRAPPER_MEMORY_BOUNDARY
  // The LQ supplies all three fill signals and the registered indices.
  // The interface assertion above remains active without a fill premise.
  always_ff @(posedge i_clk)
    if (f_past_valid && i_rst_n) begin
      // Use an actual store, since the lookup address alone has no valid qualifier.
      c_l0_tag_alias : cover (i_invalidate_valid && !i_invalidate_block && !i_flush_all &&
          valid[inv_index] && inv_tag != tag_inv_rd && |inv_tag[2:0] && |tag_inv_rd[2:0]);
    end
`else
  // The LQ drives the fill write, less its kill, with the fill's value.
  always_comb assume ((i_fill_write && !i_fill_kill) == i_fill_valid);
`endif

  // -------------------------------------------------------------------------
  // Assertions
  // -------------------------------------------------------------------------

  // MMIO addresses never hit
  always_comb begin
    if (i_rst_n && lookup_mmio) begin
      p_mmio_never_hits : assert (!o_lookup_hit);
    end
  end

  // Hit implies valid and tag match
  always_comb begin
    if (i_rst_n && o_lookup_hit) begin
      p_hit_implies_valid : assert (valid[lookup_index]);
      p_hit_implies_tag_match : assert (tag_lookup_rd == lookup_tag);
    end
  end

  // After a flush, every valid bit is clear
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_flush_all)) begin
      p_flush_clears_all : assert (valid == '0);
    end
  end

  // A cacheable fill leaves a matching entry unless invalidated or replaced.
  // A capability lookup still bypasses the dword array after a fill or store.
  reg [                  XLEN-1:0] f_fill_addr_q;
  reg [riscv_pkg::MemDataBits-1:0] f_fill_data_q;
  reg                              f_fill_valid_q;
  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_fill_valid_q <= 1'b0;
      f_fill_addr_q  <= '0;
    end else begin
      f_fill_valid_q <= i_fill_valid & !store_update & ~i_flush_all & !invalidate_fill_entry &
                        !invalidate2_fill_entry &
                        !(i_invalidate_line_valid && line_index == (fill_index >> 2)) &&
                        !(block_clear && (block_index >> 3) == (fill_index >> 3));
      f_fill_addr_q <= i_fill_addr;
      f_fill_data_q <= i_fill_data;
    end
  end

  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && f_fill_valid_q
        && !i_flush_all
        && i_lookup_addr[XLEN-1:3] == f_fill_addr_q[XLEN-1:3]
        && !lookup_mmio
        && !(i_lookup_invalidate_valid
             && l0_index(
            i_lookup_invalidate_addr
        ) == l0_index(
            f_fill_addr_q
        )) && !(i_invalidate_line_valid && line_index == (l0_index(
            f_fill_addr_q
        ) >> 2)) && !(i_lookup_invalidate_valid && i_lookup_invalidate_block &&
                      (lookup_inv_index >> 3) == (lookup_index >> 3)) &&
            !(i_fill_valid && fill_index == l0_index(
            f_fill_addr_q
        ) && i_fill_addr[(3+IndexWidth)+:TagWidth] != f_fill_addr_q[(3+IndexWidth)+:TagWidth]) &&
            !lookup_pending) begin
      p_fill_then_hit :
      assert (lookup_hit_array && o_lookup_hit == !(riscv_pkg::RVY && i_lookup_cap));
      p_fill_data_preserved : assert (o_lookup_data == f_fill_data_q);
      cover_fill_then_hit : cover (o_lookup_hit && (o_lookup_data == f_fill_data_q));
    end
  end

  // A store updating a known dword changes exactly its selected byte lanes.
  // Observe the pre-store word through the independent lookup port; the
  // antecedent requires that port to name this store's address.
  logic f_store_valid_q;
  logic [XLEN-1:0] f_store_addr_q;
  logic [63:0] f_store_expected_q;
  always_ff @(posedge i_clk) begin
    f_store_valid_q <= i_rst_n && store_update && !i_flush_all &&
        (i_lookup_addr[riscv_pkg::PhysAddrBits-1:3] == s_dword) &&
        !invalidate2_fill_entry &&
        !(i_invalidate_line_valid && line_index == (s_index >> 2)) &&
        !(block_clear && (block_index >> 3) == (s_index >> 3));
    f_store_addr_q <= XLEN'({s_dword, 3'b000});
    for (int byte_idx = 0; byte_idx < 8; byte_idx++) begin
      f_store_expected_q[byte_idx*8+:8] <= s_strb[byte_idx] ?
          s_data[byte_idx*8+:8] : data_lookup_rd[byte_idx*8+:8];
    end
    if (f_past_valid && i_rst_n && f_store_valid_q && !i_flush_all &&
        i_lookup_addr[riscv_pkg::PhysAddrBits-1:3] == f_store_addr_q[riscv_pkg::PhysAddrBits-1:3] &&
        !lookup_mmio && !lookup_invalidated && !lookup_line_invalidated && !lookup_pending) begin
      p_store_then_hit :
      assert (lookup_hit_array && o_lookup_hit == !(riscv_pkg::RVY && i_lookup_cap));
      p_store_bytes_exact : assert (o_lookup_data == f_store_expected_q);
      cover_partial_store_then_hit : cover (o_lookup_hit && $past(!(&i_store_strb)));
    end
  end

  // DMA invalidation is tag-blind and wins even over a simultaneous fill.
  // Check each dword independently at every supported capacity.
  for (genvar k = 0; k < 4; k++) begin : gen_formal_line_invalidate
    always @(posedge i_clk) begin
      if (f_past_valid && $past(i_rst_n && i_invalidate_line_valid)) begin
        assert (!valid[{$past(line_index), 2'(k)}]);
      end
    end
  end

  always_comb begin
    if (i_invalidate_line_valid && (lookup_index[IndexWidth-1:2] == line_index)) begin
      p_dma_suppresses_same_cycle_lookup : assert (!o_lookup_hit);
    end
  end

  // -------------------------------------------------------------------------
  // Cover properties
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_hit : cover (o_lookup_hit);
      cover_miss : cover (!i_lookup_cap && !o_lookup_hit && valid[lookup_index]);
      cover_fill : cover (i_fill_valid);
      cover_invalidate : cover (i_invalidate_valid && valid[inv_index]);
      cover_invalidate2 : cover (i_invalidate2_valid && valid[inv2_index]);
      cover_invalidate_line : cover (i_invalidate_line_valid);
    end
    if (f_past_valid && i_rst_n) begin
      cover_flush_nonempty : cover ($past(i_rst_n && i_flush_all && (|valid)) && (valid == '0));
      cover_dma_suppresses_valid_lookup :
      cover (!i_lookup_cap && i_invalidate_line_valid &&
             (i_lookup_addr[5+:(IndexWidth-2)] == i_invalidate_line_addr[5+:(IndexWidth-2)]) &&
             valid[lookup_index] && (tag_lookup_rd == lookup_tag) && !lookup_mmio && !o_lookup_hit);
      cover_invalidate_block : cover (i_invalidate_valid && i_invalidate_block && valid[inv_index]);
      cover_lookup_invalidate_block :
      cover (!i_lookup_cap && i_lookup_invalidate_valid && i_lookup_invalidate_block &&
             valid[lookup_index] &&
             ((lookup_inv_index >> 3) == (lookup_index >> 3)) && !o_lookup_hit);
    end
  end

`endif  // TOMASULO_WRAPPER_WBUF_PROOF
`endif  // FORMAL

`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  // DMA clears all four indexed dwords even when a response fills one.
  cover_dma_invalidation_overrides_fill :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !i_flush_all && i_fill_valid && i_invalidate_line_valid &&
      (fill_index[IndexWidth-1:2] == line_index));
  // Port 2 invalidates a matching response fill on the same edge.
  cover_amo_invalidation_overrides_fill :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !i_flush_all && i_fill_valid && !store_update && invalidate2_fill_entry);
  // A store takes the RAM write port while an unrelated response fills.
  cover_store_update_displaces_fill :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !i_flush_all && store_update && i_fill_valid && (s_index != fill_index));
`endif
`endif

endmodule

// The indexed valid bit and permission are independent. The caller can
// combine permission with its tag comparison during the valid read.
// In the Xilinx build each level selects among up to 32 valid
// bits within one slice: four-way LUT6 selections feed the slice's MUXF7,
// MUXF8 and MUXF9, so five index bits cost one LUT and three dedicated
// multiplexers instead of three LUT levels.
`ifdef FROST_XILINX_PRIMS (* keep_hierarchy = "yes" *)
`endif
module lq_l0_lookup_permission #(
    parameter int unsigned DEPTH = 256,
    localparam int unsigned IndexWidth = $clog2(DEPTH),
    localparam int unsigned Levels = (IndexWidth + 4) / 5
) (
    input logic [DEPTH-1:0] i_valid,
    input logic [IndexWidth-1:0] i_index,
    input logic i_mmio,
    input logic i_invalidated,
    input logic i_line_invalidated,
    // STORE_DEFER: a pending store write or clear of the looked-up dword.
    input logic i_pending = 1'b0,
    output logic o_selected_valid,
    output logic o_unblocked
);
`ifdef FROST_XILINX_PRIMS
  // Level l selects with index bits [5l+4:5l] among the previous level's
  // outputs, in groups of up to 32.
  localparam int unsigned Padded = 1 << (5 * Levels);
  wire [Levels:0][Padded-1:0] selected;
  wire [5*Levels-1:0] index_bits = (5 * Levels)'(i_index);
  assign selected[0] = Padded'(i_valid);
  for (genvar level = 0; level < Levels; level++) begin : gen_level
    localparam int unsigned Inputs = DEPTH >> (5 * level);
    localparam int unsigned GroupBits = (IndexWidth - 5 * level) < 5 ? IndexWidth - 5 * level : 5;
    localparam int unsigned Groups = Inputs >> GroupBits;
    wire [4:0] group_select = index_bits[5*level+:5];
    for (genvar group = 0; group < Padded / 32; group++) begin : gen_group
      if (group < Groups) begin : gen_select
        localparam int unsigned Base = group << GroupBits;
        localparam int unsigned Luts = GroupBits >= 2 ? 1 << (GroupBits - 2) : 1;
        wire [7:0] lut_out;
        wire [3:0] f7_out;
        wire [1:0] f8_out;
        for (genvar lut = 0; lut < 8; lut++) begin : gen_lut
          if (lut < Luts) begin : gen_used
            localparam int unsigned First = Base + 4 * lut;
            wire [3:0] choices;
            for (genvar bit_index = 0; bit_index < 4; bit_index++) begin : gen_choice
              if (GroupBits >= 2 || bit_index < 2) begin : gen_input
                assign choices[bit_index] = selected[level][First+bit_index];
              end else begin : gen_padding
                assign choices[bit_index] = 1'b0;
              end
            end
            (* dont_touch = "true" *) LUT6 #(
                .INIT(64'hFEDCBA9876543210)
            ) u_select (
                .I0(group_select[0]),
                .I1(GroupBits >= 2 ? group_select[1] : 1'b0),
                .I2(choices[0]),
                .I3(choices[1]),
                .I4(choices[2]),
                .I5(choices[3]),
                .O (lut_out[lut])
            );
          end else begin : gen_unused
            assign lut_out[lut] = 1'b0;
          end
        end
        for (genvar f7 = 0; f7 < 4; f7++) begin : gen_f7
          if (GroupBits >= 3 && f7 < Luts / 2) begin : gen_used
            (* dont_touch = "true" *) MUXF7 u_f7 (
                .I0(lut_out[2*f7]),
                .I1(lut_out[2*f7+1]),
                .S (group_select[2]),
                .O (f7_out[f7])
            );
          end else begin : gen_unused
            assign f7_out[f7] = 1'b0;
          end
        end
        for (genvar f8 = 0; f8 < 2; f8++) begin : gen_f8
          if (GroupBits >= 4 && f8 < Luts / 4) begin : gen_used
            (* dont_touch = "true" *) MUXF8 u_f8 (
                .I0(f7_out[2*f8]),
                .I1(f7_out[2*f8+1]),
                .S (group_select[3]),
                .O (f8_out[f8])
            );
          end else begin : gen_unused
            assign f8_out[f8] = 1'b0;
          end
        end
        if (GroupBits == 5) begin : gen_f9
          (* dont_touch = "true" *) MUXF9 u_f9 (
              .I0(f8_out[0]),
              .I1(f8_out[1]),
              .S (group_select[4]),
              .O (selected[level+1][group])
          );
        end else if (GroupBits == 4) begin : gen_f8_out
          assign selected[level+1][group] = f8_out[0];
        end else if (GroupBits == 3) begin : gen_f7_out
          assign selected[level+1][group] = f7_out[0];
        end else begin : gen_lut_out
          assign selected[level+1][group] = lut_out[0];
        end
      end else begin : gen_unused
        assign selected[level+1][group] = 1'b0;
      end
    end
    for (genvar spare = Padded / 32; spare < Padded; spare++) begin : gen_spare
      assign selected[level+1][spare] = 1'b0;
    end
  end
  assign o_selected_valid = selected[Levels][0];
`else
  assign o_selected_valid = i_valid[i_index];
`endif
  assign o_unblocked = !i_mmio && !i_invalidated && !i_line_invalidated && !i_pending;
endmodule
