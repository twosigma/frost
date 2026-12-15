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
// Four ordered sector records. Only the youngest unsealed record combines.
// Readiness reserves a record for the following cycle's registered write.
// A zero write (cbo.zero) allocates its block's lower sector as a sealed zero
// record, then, on the next cycle with a free record, the upper sector as the
// lower record's twin, and only then sends its done. Readiness stays low
// while the twin waits, so no write falls between them.
// A full pair is a fully masked lower-sector record followed by the fully
// masked upper sector of the same 64-byte block. When the lower record
// acquires with i_acquire_pair, the upper record seals and becomes its twin:
// a data twin, which installs its own bytes as a zero twin installs zeros.
module coherence_store_buffer #(
    // 0 removes the cbo.zero records: a build that issues no zero writes.
    parameter bit ZERO_LINE = 1'b1,
    // 0 removes the data twins: a build whose full pairs acquire with GetM.
    parameter bit FULL_LINE = 1'b1,
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned TAG_BITS = 7,
    parameter int unsigned EP_BITS = 3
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
    input logic i_pop,
    input logic i_seal,
    input logic [1:0] i_seal_index,
    input logic i_acquire,
    input logic [1:0] i_acquire_index,
    input logic [EP_BITS-1:0] i_acquire_ep,
    // With i_acquire: the record is a full pair's lower record, and the next
    // record, its upper sector, seals and becomes its data twin.
    input logic i_acquire_pair = 1'b0,
    // The next write combines into the youngest record's sector (the store
    // queue's claim, registered with the last write or presented with this
    // cycle's write), so four records still grant credit for it.
    input logic i_merge_claim = 1'b0,
    output logic o_ready,
    output logic o_done,
    output logic o_combined,
    (* max_fanout = 24 *) output logic [2:0] o_count,
    output logic [1:0] o_head,
    output logic [3:0] o_valid,
    output logic [3:0] o_sealed,
    // Allocation clears ownership before a later acquire can replace it.
    // Keep this priority on the data input instead of a combined enable.
    (* extract_reset = "no", extract_enable = "no" *) output logic [3:0] o_acquired,
    output logic [3:0][ADDR_WIDTH-1:0] o_addr,
    output logic [3:0][255:0] o_data,
    output logic [3:0][31:0] o_mask,
    output logic [3:0][TAG_BITS-1:0] o_tag,
    output logic [3:0][5:0] o_contributors,
    (* extract_reset = "no", extract_enable = "no" *) output logic [3:0][EP_BITS-1:0] o_ep,
    // A record of a cbo.zero block: every byte zero and masked, sealed.
    output logic [3:0] o_zero,
    // The upper record of a cbo.zero block, the twin of the record before it.
    // It counts no contributor: the lower record carries the write's. A data
    // twin (o_twin without o_zero) is a full pair's upper record.
    output logic [3:0] o_twin,
    // Every byte of the record's sector is masked.
    output logic [3:0] o_full,
    // The record holds the upper sector of the 64-byte block whose lower
    // sector the record before it holds; cleared when that record pops.
    output logic [3:0] o_upper,
    // The twin waits for a record, and allocates on this cycle.
    output logic o_twin_pending,
    output logic o_twin_alloc,
    output logic [1:0] o_twin_index,
`ifdef SNAPSHOT_OWNER_PROOF
    output logic [1:0] o_f_next,
`endif
    output logic [ADDR_WIDTH-1:0] o_twin_addr
);
  logic [1:0] next_q, youngest;
  logic same_sector, merge, allocate;
  logic twin_pending_q;
  logic [3:0] zero_q, twin_q, full_q, upper_q;
  localparam bit TwinLine = ZERO_LINE || FULL_LINE;
  wire twin_pending = ZERO_LINE && twin_pending_q;
  wire zero_in = ZERO_LINE && i_zero;
  wire pair_in = FULL_LINE && i_acquire && i_acquire_pair;
  assign o_zero  = ZERO_LINE ? zero_q : '0;
  assign o_twin  = TwinLine ? twin_q : '0;
  assign o_full  = full_q;
  assign o_upper = upper_q;
  // An allocated record follows the youngest record in the same block's
  // other sector: the new upper sector of a lower record.
  wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !o_addr[youngest][5] &&
      o_addr[youngest][ADDR_WIDTH-1:6] == i_addr[ADDR_WIDTH-1:6];
  logic [ADDR_WIDTH-1:0] twin_addr_q;
  logic [TAG_BITS-1:0] twin_tag_q;
  assign youngest = next_q - 2'd1;
  assign same_sector = o_count != 0 && !o_sealed[youngest] &&
      o_addr[youngest][ADDR_WIDTH-1:5] == i_addr[ADDR_WIDTH-1:5];
  assign merge = !zero_in && same_sector;
  assign allocate = i_push && !merge;
  assign o_combined = i_push && merge;
  // The twin takes the next record once one is free. No write arrives while
  // it waits; a pop on the same cycle supplies no record.
  assign o_twin_pending = twin_pending;
  assign o_twin_alloc = twin_pending && o_count < 4;
  assign o_twin_index = next_q;
  assign o_twin_addr = twin_addr_q;
`ifdef SNAPSHOT_OWNER_PROOF
  assign o_f_next = next_q;
`endif
  // Credit reserves for an arriving write without comparing its address.
  // A pop supplies no speculative credit. A zero write's twin holds the
  // credit until it allocates.
  // With four records, a claimed combining write takes credit when the
  // youngest record will still accept it: unsealed, not full, below the
  // contributor limit with this cycle's write, and not a zero record. Nothing
  // seals the youngest of four records before that write: head selection and
  // continuation seal older records, a pair seals only a full upper record,
  // and the contributor limit is excluded.
  wire merge_ready = FULL_LINE && i_merge_claim && o_count == 4 && !twin_pending &&
      !o_sealed[youngest] && !full_q[youngest] && o_contributors[youngest] < 6'd30 &&
      !zero_q[youngest] && !twin_q[youngest];
  // At three records, a write that claims its successor's sector leaves that
  // successor a record to combine into: its own, the new youngest, unsealed
  // and holding one write.
  wire claim_ready = FULL_LINE && i_merge_claim && i_push && !zero_in && o_count == 3 &&
      !twin_pending;
  assign o_ready = (o_count < 4 && !(o_count == 3 && i_push) && !twin_pending &&
      !(i_push && zero_in)) || merge_ready || claim_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      o_count <= '0;
      o_head <= '0;
      next_q <= '0;
      o_done <= 1'b0;
      twin_pending_q <= 1'b0;
      twin_addr_q <= '0;
      twin_tag_q <= '0;
    end else begin
      o_done  <= (i_push && !zero_in) || o_twin_alloc;
      o_count <= o_count + 3'(allocate || o_twin_alloc) - 3'(i_pop);
      if (i_pop) o_head <= o_head + 2'd1;
      if (allocate || o_twin_alloc) next_q <= next_q + 2'd1;
      if (o_twin_alloc) twin_pending_q <= 1'b0;
      if (i_push && zero_in) begin
        twin_pending_q <= 1'b1;
        twin_addr_q <= {i_addr[ADDR_WIDTH-1:6], 6'b100000};
        twin_tag_q <= i_tag;
      end
    end
  end
  for (genvar slot = 0; slot < 4; slot++) begin : gen_record
    // Decode the address and pointers in parallel with the write strobe.
    // A zero or its twin always writes the next record.
    (* keep = "true" *) logic scalar_slot;
    logic next_slot, combine_slot, scalar_write, zero_write, twin_write;
    assign next_slot = next_q == 2'(slot);
    assign combine_slot = same_sector && youngest == 2'(slot);
    assign scalar_slot = combine_slot || (!same_sector && next_slot);
    assign scalar_write = i_push && !zero_in && scalar_slot;
    assign zero_write = i_push && zero_in && next_slot;
    assign twin_write = o_twin_alloc && next_slot;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        o_valid[slot] <= 1'b0;
        o_sealed[slot] <= 1'b0;
        o_acquired[slot] <= 1'b0;
        o_addr[slot] <= '0;
        o_data[slot] <= '0;
        o_mask[slot] <= '0;
        o_tag[slot] <= '0;
        o_contributors[slot] <= '0;
        o_ep[slot] <= '0;
        zero_q[slot] <= 1'b0;
        twin_q[slot] <= 1'b0;
        full_q[slot] <= 1'b0;
        upper_q[slot] <= 1'b0;
      end else begin
        if (i_pop && o_head == 2'(slot)) o_valid[slot] <= 1'b0;
        // The record before this one pops: it no longer has a predecessor.
        if (i_pop && o_head == 2'(slot - 1)) upper_q[slot] <= 1'b0;
        // Allocation always targets next_q. Decode it directly, independently
        // of the combining record's address and the zero-write choice.
        if (i_push && next_slot && (zero_in || !same_sector)) begin
          o_valid[slot] <= 1'b1;
          o_sealed[slot] <= zero_in;
          o_acquired[slot] <= 1'b0;
          o_ep[slot] <= '0;
          o_addr[slot] <= {i_addr[ADDR_WIDTH-1:6], i_addr[5] && !zero_in, 5'b0};
          o_tag[slot] <= i_tag;
          o_mask[slot] <= zero_in ? '1 : 32'(i_mask) << {i_addr[4:3], 3'b000};
          o_contributors[slot] <= 6'd1;
          zero_q[slot] <= zero_in;
          twin_q[slot] <= 1'b0;
          full_q[slot] <= zero_in;
          // A pop of the youngest on this edge leaves no predecessor.
          upper_q[slot] <= alloc_upper && !(i_pop && o_head == youngest);
        end
        if (i_push && !zero_in && combine_slot) begin
          o_mask[slot] <= o_mask[slot] | (32'(i_mask) << {i_addr[4:3], 3'b000});
          full_q[slot] <= &(o_mask[slot] | (32'(i_mask) << {i_addr[4:3], 3'b000}));
          o_contributors[slot] <= o_contributors[slot] + 6'd1;
          if (o_contributors[slot] == 31) o_sealed[slot] <= 1'b1;
        end
        if (zero_write || twin_write) o_data[slot] <= '0;
        else if (scalar_write) begin
          for (int byte_index = 0; byte_index < 32; byte_index++)
          if (i_addr[4:3] == 2'(byte_index / 8) && i_mask[byte_index%8])
            o_data[slot][8*byte_index+:8] <= i_data[8*(byte_index%8)+:8];
        end
        if (twin_write) begin
          o_valid[slot] <= 1'b1;
          o_sealed[slot] <= 1'b1;
          o_acquired[slot] <= 1'b0;
          o_ep[slot] <= '0;
          o_addr[slot] <= twin_addr_q;
          o_tag[slot] <= twin_tag_q;
          o_mask[slot] <= '1;
          o_contributors[slot] <= 6'd0;
          zero_q[slot] <= 1'b1;
          twin_q[slot] <= 1'b1;
          full_q[slot] <= 1'b1;
          upper_q[slot] <= !(i_pop && o_head == youngest);
        end
        // A simultaneous contributor is included before sealing.
        if (i_seal && i_seal_index == 2'(slot)) o_sealed[slot] <= 1'b1;
        if (i_acquire && i_acquire_index == 2'(slot)) begin
          o_acquired[slot] <= 1'b1;
          o_ep[slot] <= i_acquire_ep;
        end
        // A full pair's upper record seals as its lower record acquires; a
        // simultaneous contributor is included first.
        if (pair_in && i_acquire_index == 2'(slot - 1)) begin
          o_sealed[slot] <= 1'b1;
          twin_q[slot]   <= 1'b1;
        end
      end
    end
  end
`ifdef FORMAL
  wire [1:0] write_index = merge ? youngest : next_q;
`ifdef ZERO_INDEX_PROOF
  // The L1D samples older upper-sector conflicts and invalidates its look
  // snapshot on a pop or on a push that allocates; with full-line stores a
  // write that combines into the youngest record keeps it. Endpoint and
  // write-back conflicts can only add blockers to this store-record
  // contribution.
  logic [3:0] f_index_older_conflict, f_index_conflict_q, f_index_head_ok;
  logic f_index_snapshot_q;
  always_comb begin
    f_index_older_conflict = '0;
    for (int slot = 0; slot < 4; slot++)
    for (int older = 0; older < 4; older++)
    if (o_valid[older] && 2'(2'(older) - o_head) < 2'(2'(slot) - o_head) &&
          o_addr[older][ADDR_WIDTH-1:5] == {o_addr[slot][ADDR_WIDTH-1:6], 1'b1})
      f_index_older_conflict[slot] = 1'b1;
    for (int slot = 0; slot < 4; slot++)
    f_index_head_ok[slot] = !(f_index_snapshot_q && o_valid[slot] && o_zero[slot] &&
          !o_twin[slot] && 2'(2'(slot) + 2'd1) == o_head && o_valid[o_head] &&
          o_twin[o_head] && o_addr[o_head][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]) ||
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
  logic [7:0] f_outstanding_q;
  logic [7:0] f_total;
  (* anyconst *) logic [4:0] f_byte;
  logic [3:0][7:0] f_byte_value_q;
  logic [3:0] f_byte_valid_q;
  logic [3:0] f_lower_ok, f_twin_ok;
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
    f_total = '0;
    for (int slot = 0; slot < 4; slot++) if (o_valid[slot]) f_total += 8'(o_contributors[slot]);
  end
  for (genvar slot = 0; slot < 4; slot++) begin : gen_f_lower
    localparam int Next = (slot + 1) % 4;
    assign f_lower_ok[slot] = !(o_valid[slot] && o_zero[slot] && !o_twin[slot]) ||
        (youngest == slot[1:0] ? twin_pending_q : o_valid[Next] && o_twin[Next] &&
         o_addr[Next][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]);
  end
  // A zero twin follows its lower zero record, and a data twin its full
  // pair's acquired lower record, unless that record has popped.
  for (genvar slot = 0; slot < 4; slot++) begin : gen_f_twin
    localparam int Prev = (slot + 3) % 4;
    assign f_twin_ok[slot] = !(o_valid[slot] && o_twin[slot]) ||
        (o_head == slot[1:0] ? 1'b1 :
         o_valid[Prev] && !o_twin[Prev] && o_upper[slot] &&
         o_addr[Prev][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6] &&
         (o_zero[slot] ? o_zero[Prev] : !o_zero[Prev] && o_full[Prev] && o_acquired[Prev]));
  end
  // An upper record's predecessor is valid, older, and holds the same block's
  // lower sector.
  logic [3:0] f_upper_ok;
  for (genvar slot = 0; slot < 4; slot++) begin : gen_f_upper
    localparam int Prev = (slot + 3) % 4;
    assign f_upper_ok[slot] = !o_upper[slot] ||
        (o_valid[slot] && o_head != slot[1:0] && o_valid[Prev] && !o_addr[Prev][5] &&
         o_addr[slot][5] &&
         o_addr[Prev][ADDR_WIDTH-1:6] == o_addr[slot][ADDR_WIDTH-1:6]);
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_rst) begin
      f_outstanding_q <= '0;
      f_byte_value_q  <= '0;
      f_byte_valid_q  <= '0;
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
        assume (o_valid[i_seal_index] && i_seal_index == (i_pop ? 2'(o_head + 2'd1) : o_head));
      if (i_acquire) assume (o_valid[i_acquire_index] && !o_acquired[i_acquire_index]);
      // A pair acquisition names a full lower record followed by its full,
      // unacquired upper record. i_acquire_pair qualifies an acquisition and
      // means nothing without one (the controller holds it after the edge).
      if (i_acquire && i_acquire_pair) begin
        assume (i_acquire_index != youngest && !o_zero[i_acquire_index] &&
            !o_twin[i_acquire_index] && o_full[i_acquire_index]);
        assume (o_upper[2'(i_acquire_index + 2'd1)] && o_full[2'(i_acquire_index + 2'd1)] &&
            !o_acquired[2'(i_acquire_index + 2'd1)] && !o_zero[2'(i_acquire_index + 2'd1)]);
      end
      assume (!(i_pop && i_acquire && i_acquire_index == o_head));
      assume (!(i_pop && i_seal && i_seal_index == o_head));
      f_outstanding_q <= f_outstanding_q + 8'(i_push) - (i_pop ? 8'(o_contributors[o_head]) : 8'd0);
      if (i_push) begin
        if (!merge) f_byte_valid_q[write_index] <= 1'b0;
        if (i_zero) begin
          f_byte_value_q[write_index] <= '0;
          f_byte_valid_q[write_index] <= 1'b1;
        end else if (i_addr[4:3] == f_byte[4:3] && i_mask[f_byte[2:0]]) begin
          f_byte_value_q[write_index] <= i_data[8*f_byte[2:0]+:8];
          f_byte_valid_q[write_index] <= 1'b1;
        end
      end
      if (o_twin_alloc) begin
        f_byte_value_q[next_q] <= '0;
        f_byte_valid_q[next_q] <= 1'b1;
      end
      assert (o_count <= 4);
      assert (next_q == 2'(o_head + 2'(o_count)));
      assert (f_total == f_outstanding_q && f_total <= 128);
      // The youngest record holds the last scalar write's sector.
      if (f_last_scalar_q && o_count != 0)
        assert (o_addr[youngest][ADDR_WIDTH-1:5] == f_claim_sector_q);
      // A write at four records combines into the youngest one.
      assert (!i_push || o_count < 4 || merge);
      // No write arrives while a twin waits, and the waiting twin belongs to
      // the youngest record, its block's lower zero record.
      assert (!(i_push && twin_pending_q));
      if (twin_pending_q) begin
        assert (o_count != 0 && o_zero[youngest] && !o_twin[youngest] && !o_ready);
        assert (twin_addr_q == {o_addr[youngest][ADDR_WIDTH-1:6], 6'b100000});
        assert (twin_tag_q == o_tag[youngest]);
      end
      for (int age = 0; age < 4; age++) begin
        assert (o_valid[2'(o_head+2'(age))] == (age < o_count));
        if (o_valid[age]) begin
          if (!(o_twin[age] && o_zero[age]))
            assert (o_contributors[age] >= 1 && o_contributors[age] <= 32);
          if (o_contributors[age] == 32) assert (o_sealed[age]);
          assert (o_mask[age][f_byte] == f_byte_valid_q[age]);
          if (o_mask[age][f_byte]) assert (o_data[age][8*f_byte+:8] == f_byte_value_q[age]);
          // A zero record is sealed, fully masked and zero, and holds one
          // block sector: the lower one, or the upper one of a twin.
          if (o_zero[age]) begin
            assert (o_sealed[age] && o_mask[age] == '1 && o_data[age] == '0);
            assert (o_addr[age][5] == o_twin[age] && o_addr[age][4:0] == 0);
            assert (o_contributors[age] == (o_twin[age] ? 6'd0 : 6'd1));
          end
          // A record is full exactly when its whole sector is masked. A data
          // twin is a sealed, full upper record; it keeps the upper sector's
          // address after its lower record pops and its upper flag clears.
          assert (o_full[age] == &o_mask[age]);
          if (o_twin[age])
            assert (o_addr[age][5] && (o_zero[age] || (FULL_LINE && o_sealed[age] && o_full[age])));
        end
      end
      // A lower zero record is the youngest with its twin waiting, or its
      // twin follows it. A twin follows its lower record unless that record
      // has popped.
      assert (f_lower_ok == '1);
      assert (f_twin_ok == '1);
      assert (f_upper_ok == '1);
      if (f_past_valid && !$past(i_rst)) begin
        assert (o_done == $past((i_push && !i_zero) || o_twin_alloc));
        for (int slot = 0; slot < 4; slot++)
        if ($past(o_valid[slot] && o_sealed[slot] && !(i_pop && o_head == 2'(slot)))) begin
          assert (o_valid[slot] && o_sealed[slot]);
          assert (o_data[slot] == $past(256'(o_data[slot])));
          assert (o_mask[slot] == $past(32'(o_mask[slot])));
          assert (o_tag[slot] == $past(TAG_BITS'(o_tag[slot])));
        end
      end
      cover (o_count == 4);
      cover (i_pop && i_push && merge);
      cover (i_seal && i_push && merge && i_seal_index == write_index);
      cover (o_acquired[o_head] && !o_sealed[o_head] && i_push && merge);
      // A twin allocates beside a pop, waits for a full buffer to drain, and
      // reaches the head.
      cover (o_twin_alloc && i_pop);
      cover (twin_pending_q && o_count == 4);
      cover (o_valid[o_head] && o_twin[o_head]);
      // A full pair acquires, beside a contributor to its upper record, and its
      // data twin reaches the head.
      cover (pair_in && i_push && merge && write_index == 2'(i_acquire_index + 2'd1));
      cover (o_valid[o_head] && o_twin[o_head] && !o_zero[o_head]);
      // A claimed write combines into the youngest of four records.
      cover (i_push && $past(o_count == 4) && o_count == 4 && merge);
    end
  end

  // Follow one merged byte through sealing, a different write and pop.
`ifdef FV115_BYTE
  logic [2:0] fv_step;
  wire fv_partial = i_push && merge && write_index == o_head &&
      i_addr[4:3] == f_byte[4:3] && i_mask != 8'hff && i_mask[f_byte[2:0]] &&
      i_data[8*f_byte[2:0]+:8] != 0 && o_tag[o_head] != 0;
  always_ff @(posedge i_clk) begin
    if (i_rst) fv_step <= 0;
    else begin
      c_sealed_byte :
      cover (fv_step == 4 && i_pop && o_valid[o_head] &&
          o_sealed[o_head] && o_mask[o_head][f_byte] &&
          o_data[o_head][8*f_byte+:8] != 0 && o_tag[o_head] != 0);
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
        assert (o_valid[i_seal_index] && i_seal_index == (i_pop ? 2'(o_head + 2'd1) : o_head));
      if (i_acquire)
        p_buffer_contract_acquire :
        assert (o_valid[i_acquire_index] && !o_acquired[i_acquire_index]);
      if (i_acquire && i_acquire_pair) begin
        p_buffer_contract_pair_lower :
        assert (i_acquire_index != youngest && !o_zero[i_acquire_index] &&
            !o_twin[i_acquire_index] && o_full[i_acquire_index]);
        p_buffer_contract_pair_upper :
        assert (o_upper[2'(i_acquire_index + 2'd1)] && o_full[2'(i_acquire_index + 2'd1)] &&
            !o_acquired[2'(i_acquire_index + 2'd1)] && !o_zero[2'(i_acquire_index + 2'd1)]);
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
    for (int age = 0; age < 4; age++) begin
      if (o_valid[2'(o_head+2'(age))] != (age < o_count)) f_maint_records = 0;
      if (o_valid[age] &&
          (o_contributors[age] == 0 ||
          o_contributors[age] > 32 ||
          (o_contributors[age] == 32 &&
          !o_sealed[age])))
        f_maint_records = 0;
    end
  end
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_maint_owned_store_count : assert (o_count <= 4 && next_q == 2'(o_head + 2'(o_count)));
      p_maint_owned_store_records : assert (f_maint_records);
      if (i_push) p_maint_owned_store_credit : assert (!$past(i_rst) && $past(o_ready));
      if (i_pop) p_maint_owned_store_pop : assert (o_valid[o_head] && o_sealed[o_head]);
      if (i_seal) p_maint_owned_store_seal : assert (o_valid[i_seal_index]);
      p_maint_owned_store_no_acquire :
      assert (!i_acquire && !(i_pop && i_seal && i_seal_index == o_head));
    end
`endif
`ifdef STORE_BUFFER_STATE_LEMMAS
  // Observe invalid occupancy changes without restricting any input.
  logic f_state_seen_q = 1'b0;
  logic f_state_bad_q = 1'b0;
  logic f_state_valid;
  always_comb begin
    f_state_valid = 1'b1;
    for (int age = 0; age < 4; age++)
    if (o_valid[2'(o_head+2'(age))] != (age < o_count)) f_state_valid = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_state_seen_q <= 1'b1;
      f_state_bad_q  <= 1'b0;
    end else begin
      if ((i_pop && o_count == 0) || ((allocate || o_twin_alloc) && o_count == 4 && !i_pop))
        f_state_bad_q <= 1'b1;
    end
    if (f_state_seen_q && !i_rst) begin
      p_buffer_state_next : assert (next_q == 2'(o_head + 2'(o_count)));
      if (!f_state_bad_q) begin
        p_buffer_state_count : assert (o_count <= 4);
        p_buffer_state_valid : assert (f_state_valid);
      end
`ifdef STORE_BUFFER_STATE_COVER
      cover (!f_state_bad_q && o_count == 4);
`endif
    end
  end
`endif
endmodule
