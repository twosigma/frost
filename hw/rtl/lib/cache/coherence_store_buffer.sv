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
// Ordered sector records. Only the youngest unsealed record combines.
// Readiness reserves a record for the following cycle's registered write.
// A zero write (cbo.zero) allocates its block's lower sector as a sealed zero
// record, then, on the next cycle with a free record, the upper sector as the
// lower record's twin, and only then sends its done. Readiness stays low
// while the twin waits, so no write falls between them.
// A full pair is a fully masked lower-sector record followed by the fully
// masked upper sector of the same 64-byte block. When the lower record
// acquires with i_acquire_pair, the upper record seals and becomes its twin:
// a data twin, which installs its own bytes as a zero twin installs zeros.
// The head reads data, mask and tag. The selected acquisition reads only a
// mask. A staged data write supplies its bytes to the head until they reach
// RAM. The youngest mask, sector and contributor count serve the next merge.
module coherence_store_buffer #(
    // 0 removes the cbo.zero records: a build that issues no zero writes.
    parameter bit ZERO_LINE = 1'b1,
    // 0 removes the data twins: a build whose full pairs acquire with GetM.
    parameter bit FULL_LINE = 1'b1,
    parameter int unsigned RECORDS = 8,
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned TAG_BITS = 7,
    parameter int unsigned EP_BITS = 3,
    // RVY: records hold a capability tag for each 16-byte granule, and a
    // write can be a capability store. 0 builds neither.
    parameter bit RVY = 1'b0,
    localparam int unsigned IndexBits = $clog2(RECORDS),
    localparam int unsigned CountBits = $clog2(RECORDS + 1)
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_push,
    input logic [ADDR_WIDTH-1:0] i_addr,
    input logic [63:0] i_data,
    input logic [7:0] i_mask,
    // With i_push: a cbo.zero of the 64-byte block at i_addr.
    input logic i_zero = 1'b0,
    input logic [TAG_BITS-1:0] i_tag,
    // RVY, with i_push: a capability store, one write of the 16-byte granule
    // at i_addr (aligned to 16). i_data is its low dword, i_data_hi its high
    // dword and i_ctag its tag. The write covers the whole granule whatever
    // i_mask and the low address bits are, and i_zero takes precedence.
    input logic i_cap = 1'b0,
    input logic [63:0] i_data_hi = '0,
    input logic i_ctag = 1'b0,
    input logic i_pop,
    input logic i_seal,
    input logic [IndexBits-1:0] i_seal_index,
    input logic i_acquire,
    input logic [IndexBits-1:0] i_acquire_index,
    input logic [EP_BITS-1:0] i_acquire_ep,
    // With i_acquire: the record is a full pair's lower record, and the next
    // record, its upper sector, seals and becomes its data twin.
    input logic i_acquire_pair = 1'b0,
    // The next write combines into the youngest record's sector (the store
    // queue's claim, registered with the last write or presented with this
    // cycle's write), so a full buffer still grants credit for it.
    input logic i_merge_claim = 1'b0,
    // The head record's lookup found no Modified line (registered).
    input logic i_head_miss = 1'b0,
    // Selected-record index for reading its stored byte mask (GetM payload).
    input logic [IndexBits-1:0] i_read_index = '0,
    output logic o_ready,
    output logic o_done,
    output logic o_combined,
    (* max_fanout = 24 *) output logic [CountBits-1:0] o_count,
    output logic [IndexBits-1:0] o_head,
    output logic [IndexBits-1:0] o_next,
    output logic [RECORDS-1:0] o_valid,
    output logic [RECORDS-1:0] o_sealed,
    // Allocation clears ownership before a later acquire can replace it.
    // Keep this priority on the data input instead of a combined enable.
    (* extract_reset = "no", extract_enable = "no" *) output logic [RECORDS-1:0] o_acquired,
    output logic [RECORDS-1:0][ADDR_WIDTH-1:0] o_addr,
    // Valid with o_valid. Each bit covers one word in the sector.
    output logic [RECORDS-1:0][7:0] o_block_word_mask,
    output logic [255:0] o_head_data,
    output logic [31:0] o_head_mask,
    output logic [31:0] o_read_mask,
    output logic [TAG_BITS-1:0] o_head_tag,
    // RVY: a record's tag for each granule of its sector. A granule's tag is
    // that of the last write to any of its bytes: set only by a capability
    // store with its tag set, and then every byte of the granule is masked.
    // Zero records and zero twins hold no tag.
    output logic [RECORDS-1:0][1:0] o_ctag,
    output logic [RECORDS-1:0][5:0] o_contributors,
    (* extract_reset = "no", extract_enable = "no" *) output logic [RECORDS-1:0][EP_BITS-1:0] o_ep,
    // A record of a cbo.zero block: every byte zero and masked, sealed.
    output logic [RECORDS-1:0] o_zero,
    // The upper record of a cbo.zero block, the twin of the record before it.
    // It counts no contributor: the lower record carries the write's. A data
    // twin (o_twin without o_zero) is a full pair's upper record.
    output logic [RECORDS-1:0] o_twin,
    // Every byte of the record's sector is masked.
    output logic [RECORDS-1:0] o_full,
    // The record holds the upper sector of the 64-byte block whose lower
    // sector the record before it holds; cleared when that record pops.
    output logic [RECORDS-1:0] o_upper,
    // The twin waits for a record, and allocates on this cycle.
    output logic o_twin_pending,
    output logic o_twin_alloc,
    output logic [IndexBits-1:0] o_twin_index,
`ifdef SNAPSHOT_OWNER_PROOF
    output logic [IndexBits-1:0] o_f_next,
`endif
`ifdef COH_MAINT_OWNED
    output logic [RECORDS-1:0][255:0] o_f_data,
    output logic [RECORDS-1:0][31:0] o_f_mask,
`elsif GRANT_LINE_PROOF
    output logic [RECORDS-1:0][31:0] o_f_mask,
`endif
`ifdef GRANT_LINE_PROOF
    output logic o_f_youngest_match,
`endif
    output logic [ADDR_WIDTH-1:0] o_twin_addr
);
  localparam int unsigned SectorBits = ADDR_WIDTH - 5;
  logic [IndexBits-1:0] next_q, youngest;
  logic same_sector, merge, allocate;
  logic twin_pending_q;
  logic [RECORDS-1:0] zero_q, twin_q, full_q, upper_q;
  logic [RECORDS-1:0][SectorBits-1:0] sector_q;
  logic [SectorBits-1:0] youngest_addr_q;
  logic [31:0] youngest_mask_q;
  logic [5:0] youngest_contributors_q;
  localparam bit TwinLine = ZERO_LINE || FULL_LINE;
  wire twin_pending = ZERO_LINE && twin_pending_q;
  wire zero_in = ZERO_LINE && i_zero;
  // A capability store writes the two dwords of its granule, whatever
  // i_mask and i_addr[3:0] hold. Without RVY the record logic below reads the
  // scalar mask expression itself, as before RVY, so that build is unchanged.
  wire cap_in = RVY && i_cap && !zero_in;
  wire [31:0] in_mask = cap_in ? 32'h0000_FFFF << {i_addr[4], 4'b0000} :
      32'(i_mask) << {i_addr[4:3], 3'b000};
  wire pair_in = FULL_LINE && i_acquire && i_acquire_pair;
  assign o_zero  = ZERO_LINE ? zero_q : '0;
  assign o_twin  = TwinLine ? twin_q : '0;
  assign o_full  = full_q;
  assign o_upper = upper_q;
  assign o_next  = next_q;
  // An allocated record follows the youngest record in the same block's
  // other sector: the new upper sector of a lower record.
  wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !youngest_addr_q[0] &&
      youngest_addr_q[SectorBits-1:1] == i_addr[ADDR_WIDTH-1:6];
  // Compare 64-byte lines within one 4 KiB page. The step wraps within
  // that page, so its last line followed by its first also counts as a run.
  localparam int unsigned LineBits = ADDR_WIDTH - 6;
  localparam int unsigned StepBits = LineBits < 6 ? LineBits : 6;
  wire [StepBits-1:0] line_step = i_addr[6+:StepBits] - youngest_addr_q[1+:StepBits];
  wire continues = line_step <= StepBits'(1) &&
      (i_addr[ADDR_WIDTH-1:6] >> StepBits) == (youngest_addr_q[SectorBits-1:1] >> StepBits);
  logic [ADDR_WIDTH-1:0] twin_addr_q;
  logic [TAG_BITS-1:0] twin_tag_q;
  assign youngest = next_q - IndexBits'(1);
  // Compare the sector address in 3-bit chunks (6 inputs per LUT6) reduced in
  // a balanced two-level tree instead of a multi-CARRY8 chain.
  localparam int unsigned SectorChunkBits = 3;
  localparam int unsigned SectorChunks = (SectorBits + SectorChunkBits - 1) / SectorChunkBits;
  localparam int unsigned SectorLoChunks = (SectorChunks > 1) ? (SectorChunks / 2) : 1;
  (* keep = "true" *) logic [SectorChunks-1:0] sector_eq_l1;
  for (genvar c = 0; c < SectorChunks; c++) begin : gen_sector_eq
    localparam int unsigned FirstBit = c * SectorChunkBits;
    localparam int unsigned ChunkWidth =
        (SectorBits - FirstBit < SectorChunkBits) ? (SectorBits - FirstBit) : SectorChunkBits;
    assign sector_eq_l1[c] =
        youngest_addr_q[FirstBit+:ChunkWidth] == i_addr[5+FirstBit+:ChunkWidth];
  end
  (* keep = "true" *) logic sector_can_combine;
  assign sector_can_combine = o_count != 0 && !o_sealed[youngest];
  (* keep = "true" *) logic sector_eq_lo;
  assign sector_eq_lo = (&sector_eq_l1[SectorLoChunks-1:0]) && sector_can_combine;
  (* keep = "true" *) logic sector_eq_hi;
  if (SectorChunks > 1) begin : gen_sector_hi
    assign sector_eq_hi = &sector_eq_l1[SectorChunks-1:SectorLoChunks];
  end else begin : gen_sector_hi_one
    assign sector_eq_hi = 1'b1;
  end
  assign same_sector = sector_eq_lo && sector_eq_hi;
  assign merge = !zero_in && same_sector;
  assign allocate = i_push && !merge;
  assign o_combined = i_push && merge;
  // The twin takes the next record once one is free. No write arrives while
  // it waits; a pop on the same cycle supplies no record.
  assign o_twin_pending = twin_pending;
  assign o_twin_alloc = twin_pending && o_count < CountBits'(RECORDS);
  assign o_twin_index = next_q;
  assign o_twin_addr = twin_addr_q;
`ifdef SNAPSHOT_OWNER_PROOF
  assign o_f_next = next_q;
`endif
  // Credit reserves for an arriving write without comparing its address.
  // A pop supplies no speculative credit. A zero write's twin holds the
  // credit until it allocates.
  // At capacity, a claimed combining write takes credit when the youngest
  // record will still accept it: unsealed, not full, below the contributor
  // limit with this cycle's write, and not a zero record. Nothing seals the
  // youngest record before that write: head selection and continuation seal
  // older records, a pair seals only a full upper record, and the contributor
  // limit is excluded.
  wire merge_ready = FULL_LINE && i_merge_claim && o_count == CountBits'(RECORDS) &&
      !twin_pending && !o_sealed[youngest] && !full_q[youngest] &&
      youngest_contributors_q < 6'd30 && !zero_q[youngest] && !twin_q[youngest];
  // One below capacity, a write that claims its successor's sector leaves that
  // successor a record to combine into: its own, the new youngest, unsealed
  // and holding one write.
  // The arriving strobe selects between the two precomputed space decisions.
  (* keep = "true" *) wire space_idle, space_after_push;
  // Keep scattered stores where they can forward while older misses delay
  // installation. A claim or the last allocation's run bit permits deeper
  // credit. Only the idle case can use the youngest record's full flag, as
  // an arriving write may change it. Keep the address compare off o_ready.
  // Each head miss restarts the interval of 1,024 quiet cycles.
  localparam int unsigned ShallowRecords = RECORDS < 4 ? RECORDS : 4;
  localparam int unsigned QuietBits = 10;
  logic run_q, quiet_q;
  logic [QuietBits-1:0] quiet_count_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      run_q <= 1'b0;
      quiet_q <= 1'b1;
      quiet_count_q <= '0;
    end else begin
      if (allocate) run_q <= continues;
      quiet_q <= !i_head_miss && (quiet_q || &quiet_count_q);
      quiet_count_q <= i_head_miss ? '0 : quiet_count_q + QuietBits'(1);
    end
  end
  wire claim = FULL_LINE && i_merge_claim;
  wire deep = run_q || quiet_q;
  assign space_idle = !twin_pending && o_count < CountBits'(RECORDS) &&
      (o_count < CountBits'(ShallowRecords) || deep || full_q[youngest] || claim);
  assign space_after_push = !twin_pending && !zero_in && o_count < CountBits'(RECORDS) &&
      (claim || o_count < CountBits'(ShallowRecords - 1) ||
       (deep && o_count != CountBits'(RECORDS - 1)));
  assign o_ready = merge_ready || (i_push ? space_after_push : space_idle);

  // Payload write path shared across distributed RAMs and youngest trackers.
  (* keep = "true" *) logic [IndexBits-1:0] write_idx;
  assign write_idx = (i_push && merge) ? youngest : next_q;
  wire zero_write_any = i_push && zero_in;
  wire payload_we = i_push || o_twin_alloc;
  wire [31:0] shifted_mask = RVY ? in_mask : 32'(i_mask) << {i_addr[4:3], 3'b000};
  wire [31:0] next_mask = (zero_write_any || o_twin_alloc) ? 32'hffff_ffff :
      (i_push && merge) ? (youngest_mask_q | shifted_mask) : shifted_mask;
  wire [SectorBits-1:0] alloc_sector = o_twin_alloc ? twin_addr_q[ADDR_WIDTH-1:5] :
      {i_addr[ADDR_WIDTH-1:6], i_addr[5] && !zero_in};
  // Decouple sector address write-enable from same_sector: when o_count < RECORDS,
  // next_q is invalid so overwriting it on a combine changes no valid record.
  wire addr_alloc_en = (i_push && o_count < CountBits'(RECORDS)) || o_twin_alloc;

  // The mask, word interlocks and granule tags update on acceptance.
  // Stage the bytes with their destination and enables. A capability
  // supplies both dwords. A scalar repeats its dword in both positions.
  localparam int unsigned DataWriteBytes = RVY ? 16 : 8;
  (* max_fanout = 64 *) logic [IndexBits-1:0] data_write_idx_q;
  logic [8*DataWriteBytes-1:0] data_write_q;
  logic [31:0] data_we_q;
  always_ff @(posedge i_clk) begin
    data_write_idx_q <= write_idx;
    if (RVY)
      data_write_q <= (zero_write_any || o_twin_alloc) ? '0 :
          (8 * DataWriteBytes)'({cap_in ? i_data_hi : i_data, i_data});
    else data_write_q <= (zero_write_any || o_twin_alloc) ? '0 : (8 * DataWriteBytes)'(i_data);
    if (i_rst) data_we_q <= '0;
    else if (zero_write_any || o_twin_alloc) data_we_q <= '1;
    else data_we_q <= i_push ? shifted_mask : '0;
  end

  // A pop can promote a record on the edge that merges its last bytes.
  // A repeated Modified hit uses them immediately. Compare the registered
  // destination with the live head, including after promotion and wrap.
  wire write_at_head = data_write_idx_q == o_head;
  // Distributed RAM for sector data (32 byte-enabled lanes, read at head).
`ifdef FORMAL
  (* anyconst *) logic [IndexBits-1:0] f_slot;
  logic [255:0] f_slot_data, f_slot_ram;
`endif
  for (genvar b = 0; b < 32; b++) begin : gen_data_byte
    (* ram_style = "distributed" *) logic [7:0] data_ram[RECORDS];
`ifdef FROST_RANDOM_START
    initial for (int row = 0; row < RECORDS; row++) data_ram[row] = 8'($urandom);
`endif
    wire [7:0] byte_wdata = data_write_q[8*(b%DataWriteBytes)+:8];
    always_ff @(posedge i_clk) if (data_we_q[b]) data_ram[data_write_idx_q] <= byte_wdata;
    assign o_head_data[8*b+:8] = (write_at_head && data_we_q[b]) ? byte_wdata : data_ram[o_head];
`ifdef FORMAL
    assign f_slot_ram[8*b+:8] = data_ram[f_slot];
    assign f_slot_data[8*b+:8] = (data_write_idx_q == f_slot && data_we_q[b]) ?
        byte_wdata : data_ram[f_slot];
`endif
`ifdef COH_MAINT_OWNED
    for (genvar row = 0; row < RECORDS; row++) begin : gen_maint_data
      assign o_f_data[row][8*b+:8] = (data_write_idx_q == IndexBits'(row) && data_we_q[b]) ?
          byte_wdata : data_ram[row];
    end
`endif
  end

  // Distributed RAM for sector byte masks (read at head and at i_read_index).
  (* ram_style = "distributed" *) logic [31:0] mask_ram[RECORDS];
`ifdef FROST_RANDOM_START
  initial for (int row = 0; row < RECORDS; row++) mask_ram[row] = 32'($urandom);
`endif
  always_ff @(posedge i_clk) if (payload_we) mask_ram[write_idx] <= next_mask;
  // Mirror the byte enables at word granularity without adding read ports
  // to the mask RAM. A combine writes the union, a new record replaces it,
  // and either half of a zero block writes all ones.
  for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_block_mask
    for (genvar lane = 0; lane < 8; lane++) begin : gen_lane
      always_ff @(posedge i_clk)
        if (payload_we && write_idx == IndexBits'(slot))
          o_block_word_mask[slot][lane] <= |next_mask[4*lane+:4];
    end
  end
  assign o_head_mask = mask_ram[o_head];
  assign o_read_mask = mask_ram[i_read_index];
`ifdef COH_MAINT_OWNED
  for (genvar row = 0; row < RECORDS; row++) begin : gen_maint_mask
    assign o_f_mask[row] = mask_ram[row];
  end
`elsif GRANT_LINE_PROOF
  for (genvar row = 0; row < RECORDS; row++) begin : gen_grant_mask
    assign o_f_mask[row] = mask_ram[row];
  end
`endif
`ifdef GRANT_LINE_PROOF
  // The controller proves this identity with the record ownership facts.
  assign o_f_youngest_match = o_count == '0 ||
      (youngest_addr_q == sector_q[youngest] &&
       youngest_mask_q == mask_ram[youngest] &&
       youngest_contributors_q == o_contributors[youngest]);
`endif

  // Distributed RAM for store tags (read at head).
  (* ram_style = "distributed" *) logic [TAG_BITS-1:0] tag_ram[RECORDS];
`ifdef FROST_RANDOM_START
  initial for (int row = 0; row < RECORDS; row++) tag_ram[row] = TAG_BITS'($urandom);
`endif
  wire [TAG_BITS-1:0] alloc_tag = o_twin_alloc ? twin_tag_q : i_tag;
  always_ff @(posedge i_clk) if (addr_alloc_en) tag_ram[next_q] <= alloc_tag;
  assign o_head_tag = tag_ram[o_head];

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      o_count <= '0;
      o_head <= '0;
      next_q <= '0;
      o_done <= 1'b0;
      twin_pending_q <= 1'b0;
      twin_addr_q <= '0;
      twin_tag_q <= '0;
      youngest_addr_q <= '0;
      youngest_mask_q <= '0;
      youngest_contributors_q <= '0;
    end else begin
      o_done  <= (i_push && !zero_in) || o_twin_alloc;
      o_count <= o_count + CountBits'(allocate || o_twin_alloc) - CountBits'(i_pop);
      if (i_pop) o_head <= o_head + IndexBits'(1);
      if (allocate || o_twin_alloc) next_q <= next_q + IndexBits'(1);
      if (payload_we) begin
        youngest_addr_q <= alloc_sector;
        youngest_mask_q <= next_mask;
        if (o_twin_alloc) youngest_contributors_q <= 6'd0;
        else if (i_push && merge) youngest_contributors_q <= youngest_contributors_q + 6'd1;
        else youngest_contributors_q <= 6'd1;
      end
      if (o_twin_alloc) twin_pending_q <= 1'b0;
      if (i_push && zero_in) begin
        twin_pending_q <= 1'b1;
        twin_addr_q <= {i_addr[ADDR_WIDTH-1:6], 6'b100000};
        twin_tag_q <= i_tag;
      end
    end
  end

  for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_record
    logic next_slot, combine_slot, twin_write;
    assign next_slot = next_q == IndexBits'(slot);
    assign combine_slot = same_sector && youngest == IndexBits'(slot);
    assign twin_write = o_twin_alloc && next_slot;
    assign o_addr[slot] = {sector_q[slot], 5'b0};
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        o_valid[slot] <= 1'b0;
        o_sealed[slot] <= 1'b0;
        o_acquired[slot] <= 1'b0;
        sector_q[slot] <= '0;
        o_contributors[slot] <= '0;
        o_ep[slot] <= '0;
        zero_q[slot] <= 1'b0;
        twin_q[slot] <= 1'b0;
        full_q[slot] <= 1'b0;
        upper_q[slot] <= 1'b0;
      end else begin
        if (i_pop && o_head == IndexBits'(slot)) o_valid[slot] <= 1'b0;
        // The record before this one pops: it no longer has a predecessor.
        if (i_pop && o_head == IndexBits'((slot + RECORDS - 1) % RECORDS)) upper_q[slot] <= 1'b0;
        if (addr_alloc_en && next_slot) sector_q[slot] <= alloc_sector;
        // Allocation always targets next_q. Decode it directly, independently
        // of the combining record's address and the zero-write choice.
        if (i_push && next_slot && (zero_in || !same_sector)) begin
          o_valid[slot] <= 1'b1;
          o_sealed[slot] <= zero_in;
          o_acquired[slot] <= 1'b0;
          o_ep[slot] <= '0;
          o_contributors[slot] <= 6'd1;
          zero_q[slot] <= zero_in;
          twin_q[slot] <= 1'b0;
          full_q[slot] <= zero_in;
          // A pop of the youngest on this edge leaves no predecessor.
          upper_q[slot] <= alloc_upper && !(i_pop && o_head == youngest);
        end
        if (i_push && !zero_in && combine_slot) begin
          full_q[slot] <= &(youngest_mask_q | shifted_mask);
          o_contributors[slot] <= youngest_contributors_q + 6'd1;
          if (youngest_contributors_q == 6'd31) o_sealed[slot] <= 1'b1;
        end
        if (twin_write) begin
          o_valid[slot] <= 1'b1;
          o_sealed[slot] <= 1'b1;
          o_acquired[slot] <= 1'b0;
          o_ep[slot] <= '0;
          o_contributors[slot] <= 6'd0;
          zero_q[slot] <= 1'b1;
          twin_q[slot] <= 1'b1;
          full_q[slot] <= 1'b1;
          upper_q[slot] <= !(i_pop && o_head == youngest);
        end
        // A simultaneous contributor is included before sealing.
        if (i_seal && i_seal_index == IndexBits'(slot)) o_sealed[slot] <= 1'b1;
        if (i_acquire && i_acquire_index == IndexBits'(slot)) begin
          o_acquired[slot] <= 1'b1;
          o_ep[slot] <= i_acquire_ep;
        end
        // A full pair's upper record seals as its lower record acquires; a
        // simultaneous contributor is included first.
        if (pair_in && i_acquire_index == IndexBits'((slot + RECORDS - 1) % RECORDS)) begin
          o_sealed[slot] <= 1'b1;
          twin_q[slot]   <= 1'b1;
        end
      end
    end
  end
  if (RVY) begin : gen_ctag
    // The clearing rule at allocation and at combining: the write's tag for
    // each granule it touches, the record's tag for the others. A scalar
    // write presents no tag, so it clears the granules it reaches.
    wire [1:0] in_ctag = cap_in && i_ctag ? 2'b01 << i_addr[4] : 2'b00;
    for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_record
      logic [1:0] ctag_q, merged, unused_touched;
      cache_tag_merge #(
          .LINE_BYTES(32)
      ) ctag_merge (
          .i_old(merge ? ctag_q : 2'b00),
          .i_wtag(in_ctag),
          .i_wstrb(in_mask),
          .o_touched(unused_touched),
          .o_merged(merged)
      );
      always_ff @(posedge i_clk) begin
        if (i_rst) ctag_q <= '0;
        else begin
          if (i_push && write_idx == IndexBits'(slot)) ctag_q <= zero_in ? 2'b00 : merged;
          if (o_twin_alloc && next_q == IndexBits'(slot)) ctag_q <= 2'b00;
        end
      end
      assign o_ctag[slot] = ctag_q;
    end
  end else begin : gen_no_ctag
    assign o_ctag = '0;
  end
`ifdef FORMAL
  localparam int unsigned MaxOutstanding = RECORDS * 32;
  localparam int unsigned OutBits = $clog2(MaxOutstanding + 1);
  wire [IndexBits-1:0] write_index = merge ? youngest : next_q;
`ifdef ZERO_INDEX_PROOF
  // The L1D samples older upper-sector conflicts and invalidates its look
  // snapshot on a pop or on a push that allocates; with full-line stores a
  // write that combines into the youngest record keeps it. Endpoint and
  // write-back conflicts can only add blockers to this store-record
  // contribution.
  logic [RECORDS-1:0] f_index_older_conflict, f_index_conflict_q, f_index_head_ok;
  logic f_index_snapshot_q;
  always_comb begin
    f_index_older_conflict = '0;
    for (int slot = 0; slot < RECORDS; slot++)
    for (int older = 0; older < RECORDS; older++)
    if (o_valid[older] && IndexBits'(IndexBits'(older) - o_head) <
          IndexBits'(IndexBits'(slot) - o_head) &&
          o_addr[older][ADDR_WIDTH-1:5] == {o_addr[slot][ADDR_WIDTH-1:6], 1'b1})
      f_index_older_conflict[slot] = 1'b1;
    for (int slot = 0; slot < RECORDS; slot++)
    f_index_head_ok[slot] = !(f_index_snapshot_q && o_valid[slot] && o_zero[slot] &&
          !o_twin[slot] && IndexBits'((slot + 1) % RECORDS) == o_head &&
          o_valid[o_head] && o_twin[o_head] &&
          o_addr[o_head][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]) ||
          f_index_conflict_q[slot];
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_index_snapshot_q <= 1'b0;
      f_index_conflict_q <= '1;
    end else begin
      f_index_snapshot_q <= !i_pop && !(i_push && !(FULL_LINE && o_combined));
      f_index_conflict_q <= f_index_older_conflict;
      p_index_head_conflict : assert (&f_index_head_ok);
    end
  end
`endif
  logic f_past_valid = 1'b0;
  logic [OutBits-1:0] f_outstanding_q;
  logic [RECORDS-1:0][5:0] f_slot_c, f_slot_c_q;
  logic [RECORDS/2-1:0][6:0] f_pair_c_q;
  logic [1:0][7:0] f_half_c_q;
  (* anyconst *) logic [4:0] f_byte;
  logic [7:0] f_byte_value_q;
  logic f_byte_valid_q;
  logic [RECORDS-1:0] f_lower_ok, f_twin_ok;
  logic [ADDR_WIDTH-6:0] f_claim_sector_q;
  // The last write was scalar, and no twin has allocated since.
  logic f_last_scalar_q;
  always_ff @(posedge i_clk) begin
    if (i_push) f_claim_sector_q <= i_addr[ADDR_WIDTH-1:5];
    if (i_rst) f_last_scalar_q <= 1'b0;
    else if (i_push) f_last_scalar_q <= !i_zero;
    else if (o_twin_alloc) f_last_scalar_q <= 1'b0;
  end
  always_comb begin
    for (int slot = 0; slot < RECORDS; slot++)
    f_slot_c[slot] = o_valid[slot] ? o_contributors[slot] : 6'd0;
  end
  for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_f_lower
    localparam int Next = (slot + 1) % RECORDS;
    assign f_lower_ok[slot] = !(o_valid[slot] && o_zero[slot] && !o_twin[slot]) ||
        (youngest == IndexBits'(slot) ? twin_pending_q : o_valid[Next] && o_twin[Next] &&
         o_addr[Next][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]);
  end
  // A zero twin follows its lower zero record, and a data twin its full
  // pair's acquired lower record, unless that record has popped.
  for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_f_twin
    localparam int Prev = (slot + RECORDS - 1) % RECORDS;
    assign f_twin_ok[slot] = !(o_valid[slot] && o_twin[slot]) ||
        (o_head == IndexBits'(slot) ? 1'b1 :
         o_valid[Prev] && !o_twin[Prev] && o_upper[slot] &&
         o_addr[Prev][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6] &&
         (o_zero[slot] ? o_zero[Prev] : !o_zero[Prev] && o_full[Prev] && o_acquired[Prev]));
  end
  // An upper record's predecessor is valid, older, and holds the same block's
  // lower sector.
  logic [RECORDS-1:0] f_upper_ok;
  for (genvar slot = 0; slot < RECORDS; slot++) begin : gen_f_upper
    localparam int Prev = (slot + RECORDS - 1) % RECORDS;
    assign f_upper_ok[slot] = !o_upper[slot] ||
        (o_valid[slot] && o_head != IndexBits'(slot) && o_valid[Prev] && !o_addr[Prev][5] &&
         o_addr[slot][5] &&
         o_addr[Prev][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]);
  end
  // RVY. The watched byte's granule of each record holds the tag of the last
  // write that reached any byte of the granule, stated here from the write's
  // address and kind without the merge primitive. A set tag has its whole
  // granule masked, and a zero record has none. F_CTAG_MUTANT turns the rule
  // into a cover of its violation, for a task that replaces the primitive.
  if (RVY) begin : gen_f_ctag
    wire f_granule = f_byte[4];
    logic [RECORDS-1:0] f_ctag_q;
    wire f_touch = cap_in ? i_addr[4] == f_granule : i_addr[4] == f_granule && |i_mask;
    always_ff @(posedge i_clk) begin
      if (i_rst) f_ctag_q <= '0;
      else begin
        if (i_push) begin
          if (!merge) f_ctag_q[write_index] <= 1'b0;
          if (i_zero) f_ctag_q[write_index] <= 1'b0;
          else if (f_touch) f_ctag_q[write_index] <= cap_in && i_ctag;
        end
        if (o_twin_alloc) f_ctag_q[next_q] <= 1'b0;
        for (int age = 0; age < RECORDS; age++) begin
          if (o_valid[age]) begin
`ifdef F_CTAG_MUTANT
            cover (o_ctag[age][f_granule] != f_ctag_q[age]);
`else
            assert (o_ctag[age][f_granule] == f_ctag_q[age]);
            assert (!o_ctag[age][f_granule] || &mask_ram[age][16*f_granule+:16]);
`endif
            if (o_zero[age]) assert (o_ctag[age] == '0);
          end
        end
        c_record_ctag_set : cover (o_valid[o_head] && o_sealed[o_head] && |o_ctag[o_head]);
        c_record_ctag_cleared :
        cover (i_push && merge && !cap_in && f_touch && o_ctag[write_index][f_granule]);
        c_record_ctag_kept : cover (i_push && merge && !f_touch && o_ctag[write_index][f_granule]);
      end
    end
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_rst) begin
      f_outstanding_q <= '0;
      f_slot_c_q      <= '0;
      f_pair_c_q      <= '0;
      f_half_c_q      <= '0;
      f_byte_value_q  <= '0;
      f_byte_valid_q  <= 1'b0;
    end else begin
      if (i_push) assume (f_past_valid && !$past(i_rst) && $past(o_ready));
      // Only a scalar write claims its successor's sector.
      if (i_merge_claim) assume (i_push ? !i_zero : f_last_scalar_q);
      // The store queue's claim names the sector of the next write.
      if (i_push && $past(i_merge_claim))
        assume (i_addr[ADDR_WIDTH-1:5] == f_claim_sector_q && !i_zero);
      if (i_zero) assume (i_push);
      if (i_pop) assume (o_valid[o_head] && o_sealed[o_head]);
      // A lower zero record installs only after its twin allocates.
      if (i_pop && twin_pending_q) assume (o_head != youngest);
      // The L1D seals the head, or at a pop the record after it.
      if (i_seal)
        assume (o_valid[i_seal_index] &&
            i_seal_index == (i_pop ? IndexBits'(o_head + IndexBits'(1)) : o_head));
      if (i_acquire) assume (o_valid[i_acquire_index] && !o_acquired[i_acquire_index]);
      // A pair acquisition names a full lower record followed by its full,
      // unacquired upper record. i_acquire_pair qualifies an acquisition and
      // means nothing without one (the controller holds it after the edge).
      if (i_acquire && i_acquire_pair) begin
        assume (i_acquire_index != youngest && !o_zero[i_acquire_index] &&
            !o_twin[i_acquire_index] && o_full[i_acquire_index]);
        assume (o_upper[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            o_full[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            !o_acquired[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            !o_zero[IndexBits'(i_acquire_index + IndexBits'(1))]);
      end
      assume (!(i_pop && i_acquire && i_acquire_index == o_head));
      assume (!(i_pop && i_seal && i_seal_index == o_head));
      f_outstanding_q <= f_outstanding_q + OutBits'(i_push) -
          (i_pop ? OutBits'(o_contributors[o_head]) : '0);
      for (int sl = 0; sl < RECORDS; sl++)
      f_slot_c_q[sl] <= f_slot_c_q[sl] +
            6'(i_push && write_index == IndexBits'(sl)) -
            (i_pop && o_head == IndexBits'(sl) ? f_slot_c_q[sl] : 6'd0);
      for (int p = 0; p < RECORDS / 2; p++)
      f_pair_c_q[p] <= f_pair_c_q[p] +
            7'(i_push && write_index[IndexBits-1:1] == (IndexBits - 1)'(p)) -
            (i_pop && o_head[IndexBits-1:1] == (IndexBits - 1)'(p) ?
             (o_head[0] ? 7'(f_slot_c_q[2*p+1]) : 7'(f_slot_c_q[2*p])) : 7'd0);
      for (int h = 0; h < 2; h++)
      f_half_c_q[h] <= f_half_c_q[h] +
            8'(i_push && write_index[IndexBits-1] == 1'(h)) -
            (i_pop && o_head[IndexBits-1] == 1'(h) ? 8'(o_contributors[o_head]) : 8'd0);
      if (i_push && write_index == f_slot) begin
        if (!merge) f_byte_valid_q <= 1'b0;
        if (i_zero) begin
          f_byte_value_q <= '0;
          f_byte_valid_q <= 1'b1;
        end else if (cap_in ? {i_addr[4], 1'b0} == f_byte[4:3] :
                     i_addr[4:3] == f_byte[4:3] && i_mask[f_byte[2:0]]) begin
          f_byte_value_q <= i_data[8*f_byte[2:0]+:8];
          f_byte_valid_q <= 1'b1;
        end else if (cap_in && {i_addr[4], 1'b1} == f_byte[4:3]) begin
          f_byte_value_q <= i_data_hi[8*f_byte[2:0]+:8];
          f_byte_valid_q <= 1'b1;
        end
      end
      if (o_twin_alloc && next_q == f_slot) begin
        f_byte_value_q <= '0;
        f_byte_valid_q <= 1'b1;
      end
      assert (o_count <= CountBits'(RECORDS));
      assert (next_q == IndexBits'(o_head + IndexBits'(o_count)));
      if (o_count != 0) begin
        assert (youngest_addr_q == sector_q[youngest]);
        assert (youngest_mask_q == mask_ram[youngest]);
        assert (youngest_contributors_q == o_contributors[youngest]);
      end
      // Decompose the total-contributor sum through slot, pair and half
      // trackers so k-induction closes across all eight records.
      for (int sl = 0; sl < RECORDS; sl++)
      assert (f_slot_c[sl] == f_slot_c_q[sl] && f_slot_c_q[sl] <= 6'd32);
      for (int p = 0; p < RECORDS / 2; p++)
      assert (f_pair_c_q[p] == 7'(f_slot_c_q[2*p]) + 7'(f_slot_c_q[2*p+1]) &&
            f_pair_c_q[p] <= 7'd64);
      for (int h = 0; h < 2; h++)
      assert (f_half_c_q[h] == (RECORDS >= 8 ?
            8'(f_pair_c_q[2*h]) + 8'(f_pair_c_q[2*h+1]) : 8'(f_pair_c_q[h])) &&
            f_half_c_q[h] <= 8'd128);
      assert (f_outstanding_q == OutBits'(f_half_c_q[0]) + OutBits'(f_half_c_q[1]) &&
          f_outstanding_q <= OutBits'(MaxOutstanding));
      // The youngest record holds the last scalar write's sector.
      if (f_last_scalar_q && o_count != 0)
        assert (o_addr[youngest][ADDR_WIDTH-1:5] == f_claim_sector_q);
      // A write at full capacity combines into the youngest record.
      assert (!i_push || o_count < CountBits'(RECORDS) || merge);
      // No write arrives while a twin waits, and the waiting twin belongs to
      // the youngest record, its block's lower zero record.
      assert (!(i_push && twin_pending_q));
      if (twin_pending_q) begin
        assert (o_count != 0 && o_zero[youngest] && !o_twin[youngest] && !o_ready);
        assert (twin_addr_q == {o_addr[youngest][ADDR_WIDTH-1:6], 6'b100000});
        assert (twin_tag_q == tag_ram[youngest]);
      end
      for (int age = 0; age < RECORDS; age++) begin
        assert (o_valid[IndexBits'(o_head+IndexBits'(age))] == (CountBits'(age) < o_count));
        if (o_valid[age]) begin
          if (!(o_twin[age] && o_zero[age]))
            assert (o_contributors[age] >= 1 && o_contributors[age] <= 32);
          if (o_contributors[age] == 32) assert (o_sealed[age]);
          if (IndexBits'(age) == f_slot) begin
            assert (mask_ram[f_slot][f_byte] == f_byte_valid_q);
            if (mask_ram[f_slot][f_byte]) assert (f_slot_data[8*f_byte+:8] == f_byte_value_q);
            if (o_head == f_slot) begin
              assert (o_head_mask[f_byte] == f_byte_valid_q);
              if (o_head_mask[f_byte]) assert (o_head_data[8*f_byte+:8] == f_byte_value_q);
            end
          end
          // Check the exported summary against the actual byte RAM, including
          // combines, reuse and both halves of a zero or full-line store.
          assert (o_full[age] == (&mask_ram[age]) &&
              o_block_word_mask[age][f_byte[4:2]] ==
              (|mask_ram[age][{f_byte[4:2], 2'b00}+:4]));
          if (o_twin[age])
            assert (o_addr[age][5] && (o_zero[age] || (FULL_LINE && o_sealed[age] && o_full[age])));
          if (o_zero[age]) begin
            assert (o_sealed[age] && o_full[age] && o_addr[age][5] == o_twin[age]);
            assert (o_contributors[age] == (o_twin[age] ? 6'd0 : 6'd1));
            if (IndexBits'(age) == f_slot) assert (f_slot_data[8*f_byte+:8] == 8'd0);
          end
        end
      end
      assert (&f_lower_ok);
      assert (&f_twin_ok);
      assert (&f_upper_ok);
      if (f_past_valid && !$past(i_rst)) begin
        // RAM catches up with the previous logical byte even during
        // consecutive writes. The head always shows the current byte.
        p_data_write_through :
        assert (f_slot_ram[8*f_byte+:8] == $past(
            f_slot_data[8*f_byte+:8]
        ) && (o_head != f_slot || o_head_data[8*f_byte+:8] == f_slot_data[8*f_byte+:8]));
        assert (o_done == $past((i_push && !zero_in) || o_twin_alloc));
        assert (o_combined == (i_push && merge));
        if ($past(i_push && !zero_in && merge)) assert (o_count <= $past(o_count));
        if ($past(i_push && !zero_in && !merge))
          assert (o_valid[$past(
              next_q
          )] && !o_sealed[$past(
              next_q
          )] || $past(
              i_pop && o_head == next_q
          ) || $past(
              i_seal && i_seal_index == next_q
          ));
      end
      cover (o_count == CountBits'(RECORDS) && o_head != 0);
      cover (o_valid[f_slot] && o_contributors[f_slot] == 4);
      cover (o_valid[f_slot] && o_sealed[f_slot] && i_pop);
      cover (o_twin_alloc);
      // A full pair's lower record acquires while its upper record receives
      // its final write and seals as a data twin, and a data twin reaches head.
      cover (pair_in && i_push && merge &&
          write_index == IndexBits'(i_acquire_index + IndexBits'(1)));
      cover (o_valid[o_head] && o_twin[o_head] && !o_zero[o_head]);
      // A claimed write combines into the youngest record at full capacity.
      cover (i_push && $past(
          o_count == CountBits'(RECORDS)
      ) && o_count == CountBits'(RECORDS) && merge);
    end
  end

  // Follow one merged byte through sealing, a different write and pop.
`ifdef FV115_BYTE
  logic [2:0] fv_step;
  wire fv_partial = i_push && merge && write_index == o_head &&
      i_addr[4:3] == f_byte[4:3] && i_mask != 8'hff && i_mask[f_byte[2:0]] &&
      i_data[8*f_byte[2:0]+:8] != 0 && o_head_tag != 0;
  always_ff @(posedge i_clk) begin
    if (i_rst) fv_step <= 0;
    else begin
      c_sealed_byte :
      cover (fv_step == 4 && i_pop && o_valid[o_head] &&
          o_sealed[o_head] && o_head_mask[f_byte] &&
          o_head_data[8*f_byte+:8] != 0 && o_head_tag != 0);
      if (i_pop) fv_step <= 0;
      else
        case (fv_step)
          0: if (fv_partial && !i_seal) fv_step <= 1;
          1: fv_step <= (i_seal && i_seal_index == o_head && !i_push) ? 2 : 0;
          2:
          fv_step <= (i_push && write_index != o_head &&
               i_addr[ADDR_WIDTH-1:5] != o_addr[o_head][ADDR_WIDTH-1:5] &&
               |i_mask && !i_zero) ? 3 : 0;
          3: fv_step <= !i_push ? 4 : 0;
          default: fv_step <= 0;
        endcase
    end
  end
`endif
`endif
`ifdef BUFFER_CONTRACT
  // The controller's side of the interface contract that the proofs above
  // assume: one assertion for each assumption on the inputs, in the same
  // order. A composed proof reads this block (not FORMAL, whose assumptions
  // would constrain its controller) to check that its controller drives the
  // buffer within the contract.
  logic c_past_valid = 1'b0;
  logic c_last_scalar_q;
  logic [ADDR_WIDTH-6:0] c_claim_sector_q;
  always_ff @(posedge i_clk) begin
    c_past_valid <= 1'b1;
    if (i_push) c_claim_sector_q <= i_addr[ADDR_WIDTH-1:5];
    if (i_rst) c_last_scalar_q <= 1'b0;
    else if (i_push) c_last_scalar_q <= !i_zero;
    else if (o_twin_alloc) c_last_scalar_q <= 1'b0;
    if (c_past_valid && !i_rst) begin
      if (i_push) p_buffer_contract_push : assert (!$past(i_rst) && $past(o_ready));
      if (i_merge_claim) p_buffer_contract_claim : assert (i_push ? !i_zero : c_last_scalar_q);
      if (i_push && $past(i_merge_claim))
        p_buffer_contract_claim_sector :
        assert (i_addr[ADDR_WIDTH-1:5] == c_claim_sector_q && !i_zero);
      if (i_zero) p_buffer_contract_zero : assert (i_push);
      if (i_pop) p_buffer_contract_pop : assert (o_valid[o_head] && o_sealed[o_head]);
      if (i_pop && twin_pending_q) p_buffer_contract_pop_lower : assert (o_head != youngest);
      if (i_seal)
        p_buffer_contract_seal :
        assert (o_valid[i_seal_index] &&
            i_seal_index == (i_pop ? IndexBits'(o_head + IndexBits'(1)) : o_head));
      if (i_acquire)
        p_buffer_contract_acquire :
        assert (o_valid[i_acquire_index] && !o_acquired[i_acquire_index]);
      if (i_acquire && i_acquire_pair) begin
        p_buffer_contract_pair_lower :
        assert (i_acquire_index != youngest && !o_zero[i_acquire_index] &&
            !o_twin[i_acquire_index] && o_full[i_acquire_index]);
        p_buffer_contract_pair_upper :
        assert (o_upper[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            o_full[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            !o_acquired[IndexBits'(i_acquire_index + IndexBits'(1))] &&
            !o_zero[IndexBits'(i_acquire_index + IndexBits'(1))]);
      end
      p_buffer_contract_pop_acquire : assert (!(i_pop && i_acquire && i_acquire_index == o_head));
      p_buffer_contract_pop_seal : assert (!(i_pop && i_seal && i_seal_index == o_head));
    end
  end
`endif
`ifdef COH_MAINT_OWNED
  logic f_maint_records;
  always_comb begin
    f_maint_records = 1;
    for (int age = 0; age < RECORDS; age++) begin
      if (o_valid[IndexBits'(o_head+IndexBits'(age))] != (CountBits'(age) < o_count))
        f_maint_records = 0;
      if (o_valid[age] &&
          (o_contributors[age] == 0 ||
          o_contributors[age] > 32 ||
          (o_contributors[age] == 32 &&
          !o_sealed[age])))
        f_maint_records = 0;
    end
    if (o_count != 0 &&
        (youngest_addr_q != sector_q[youngest] ||
         youngest_mask_q != mask_ram[youngest] ||
         youngest_contributors_q != o_contributors[youngest]))
      f_maint_records = 0;
  end
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_maint_owned_store_count :
      assert (o_count <= CountBits'(RECORDS) && next_q == IndexBits'(o_head + IndexBits'(o_count)));
      p_maint_owned_store_records : assert (f_maint_records);
      if (i_push) p_maint_owned_store_credit : assert (!$past(i_rst) && $past(o_ready));
      if (i_pop) p_maint_owned_store_pop : assert (o_valid[o_head] && o_sealed[o_head]);
      if (i_seal) p_maint_owned_store_seal : assert (o_valid[i_seal_index]);
      p_maint_owned_store_no_acquire :
      assert (!i_acquire && !(i_pop && i_seal && i_seal_index == o_head));
    end
`endif
`ifdef STORE_BUFFER_LEMMAS
  // Helper lemmas for the bounded proofs of a controller that drives this
  // buffer. Occupancy is kept three ways (the count, the head and next
  // pointers, and the valid flags), and the youngest record's sector and
  // contributor count are also copied in youngest_addr_q and
  // youngest_contributors_q for the combining compare. A bounded check that
  // reads them rebuilds their agreement from the whole write history at
  // every frame; these lemmas state it. The pointer and contributor lemmas
  // hold for every input sequence. The others hold while, since the last
  // reset, no write has allocated a record in a full buffer and no pop has
  // found it empty: the parts of the interface contract they need, which the
  // controller's own checks assert. With STORE_BUFFER_LEMMA_PROVE they are
  // assertions, which the lemma tasks of coherence_l1d.sby prove by induction
  // on the L1D's models with no assumption; a task that defines only
  // STORE_BUFFER_LEMMAS assumes them.
  // The formatter joins macro arguments onto one line; keep these as written.
  // verilog_format: off
`ifdef STORE_BUFFER_LEMMA_PROVE
`define SB_LEMMA(name, prop) name : assert (prop);
`else
`define SB_LEMMA(name, prop) name : assume (prop);
`endif
  logic f_lemma_reset_q = 1'b0;
  logic f_lemma_contract_q = 1'b0;
  logic f_lemma_valid_ok;
  always_comb begin
    f_lemma_valid_ok = 1'b1;
    for (int age = 0; age < RECORDS; age++)
      if (o_valid[IndexBits'(o_head + IndexBits'(age))] != (CountBits'(age) < o_count))
        f_lemma_valid_ok = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_lemma_reset_q <= 1'b1;
      f_lemma_contract_q <= 1'b1;
    end else if ((allocate && o_count >= CountBits'(RECORDS)) || (i_pop && o_count == '0)) begin
      f_lemma_contract_q <= 1'b0;
    end
    if (f_lemma_reset_q && !i_rst) begin
      `SB_LEMMA(p_sb_lemma_next, next_q == IndexBits'(o_head + IndexBits'(o_count)))
      `SB_LEMMA(p_sb_lemma_contributors, youngest_contributors_q == o_contributors[youngest])
      if (f_lemma_contract_q) begin
        `SB_LEMMA(p_sb_lemma_count, o_count <= CountBits'(RECORDS))
        `SB_LEMMA(p_sb_lemma_valid, f_lemma_valid_ok)
        `SB_LEMMA(p_sb_lemma_sector, youngest_addr_q == sector_q[youngest])
      end
    end
  end
`undef SB_LEMMA
  // verilog_format: on
`endif
`ifdef STORE_BUFFER_STATE_LEMMAS
  // Observe invalid occupancy changes without restricting any input.
  logic f_state_seen_q = 1'b0;
  logic f_state_bad_q = 1'b0;
  logic f_state_valid;
  always_comb begin
    f_state_valid = 1'b1;
    for (int age = 0; age < RECORDS; age++)
    if (o_valid[IndexBits'(o_head+IndexBits'(age))] != (CountBits'(age) < o_count))
      f_state_valid = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_state_seen_q <= 1'b1;
      f_state_bad_q  <= 1'b0;
    end else begin
      if ((i_pop && o_count == 0) ||
          ((allocate || o_twin_alloc) && o_count == CountBits'(RECORDS) && !i_pop))
        f_state_bad_q <= 1'b1;
    end
    if (f_state_seen_q && !i_rst) begin
      p_buffer_state_next : assert (next_q == IndexBits'(o_head + IndexBits'(o_count)));
      if (!f_state_bad_q) begin
        p_buffer_state_count : assert (o_count <= CountBits'(RECORDS));
        p_buffer_state_valid : assert (f_state_valid);
      end
`ifdef STORE_BUFFER_STATE_COVER
      cover (!f_state_bad_q && o_count == CountBits'(RECORDS));
`endif
    end
  end
`endif
endmodule
