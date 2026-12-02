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
 * Decoupled front-end parcel queue with zero-cycle empty and partial bypass.
 *
 * Stores up to DEPTH (16) halfword parcels in four parity-interleaved FF banks
 * (four entries per bank) so up to four parcels push and four head parcels
 * read concurrently without multi-port RAMs. Per-bank read and write row
 * indices are registered so read addresses have no adder on the lookup path.
 *
 * Window-level metadata (META_DEPTH = 8 entries) is stored in two even/odd
 * distributed RAM banks (four entries per bank), exposing both the head
 * window's metadata (o_meta0) and the following window's metadata (o_meta1)
 * simultaneously with zero-cycle bypass when queued windows are empty or one
 * deep. Each parcel carries a last-of-window marker; popping a marked parcel
 * frees its metadata entry.
 *
 * Registered backpressure o_stop_fetch asserts when next occupancy reaches
 * STOP_PARCEL_THRESH (8) or STOP_META_THRESH (6), leaving headroom for both
 * the arriving window and one in-flight fetch. Flush clears all pointers,
 * counts, and o_stop_fetch synchronously.
 */
module fetch_parcel_queue #(
    parameter int unsigned PARCEL_WIDTH = 96,
    parameter int unsigned META_WIDTH = 64,
    parameter int unsigned DEPTH = 16,
    parameter int unsigned META_DEPTH = 8,
    parameter int unsigned STOP_PARCEL_THRESH = 8,
    parameter int unsigned STOP_META_THRESH = 6,
    parameter bit PRECOMPUTED_POP_COUNT = 1'b0,
    parameter bit PRECOMPUTED_PUSH_COUNT = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_flush,

    // Push interface (up to 4 packed halfword parcels + 1 window metadata entry)
    input logic                                    i_push_valid,
    input logic [           2:0]                   i_push_count,         // 1..4 when i_push_valid
    input logic [           3:0][PARCEL_WIDTH-1:0] i_push_parcels,
    input logic                                    i_push_shift = 1'b0,
    input logic [META_WIDTH-1:0]                   i_push_meta,

    // Optional arrival counts prepared before the branch truncation decision.
    input logic [2:0] i_push_count_notaken = 3'd0,
    input logic [2:0] i_push_count_taken = 3'd0,
    input logic i_push_taken = 1'b0,

    // Pop interface (0..4 parcels consumed by drain this cycle)
    input logic [2:0] i_pop_count,
    // Optional independent drain counts for the absent and present arrival cases.
    input logic [2:0] i_pop_without_push = 3'd0,
    input logic [2:0] i_pop_with_push = 3'd0,

    // Head view (0..3) with zero-cycle empty and partial bypass
    output logic [4:0]                   o_avail,
    output logic [3:0]                   o_avail_ge,      // [k]: o_avail >= k + 1
    output logic [3:0]                   o_count_ge,      // [k]: count_q >= k + 1 (registered)
    output logic [3:0][PARCEL_WIDTH-1:0] o_view_parcels,
    output logic [3:0]                   o_view_last,
    // Ring-only last-of-window flags and occupancy qualifiers for metadata select
    output logic [1:0]                   o_ring_last,
    output logic                         o_count_eq1,
    output logic                         o_count_ge2,

    // Head window metadata and next-window metadata (with bypass)
    output logic [META_WIDTH-1:0] o_meta0,
    output logic [META_WIDTH-1:0] o_meta1,

    // Registered fetch backpressure (cleared synchronously on flush/reset)
    output logic o_stop_fetch
);

  logic [2:0] push_count;
  assign push_count = PRECOMPUTED_PUSH_COUNT ?
      (i_push_taken ? i_push_count_taken : i_push_count_notaken) : i_push_count;

  logic [2:0] pop_count;
  logic [2:0] pop_without_push;
  logic [2:0] pop_with_push;
  assign pop_without_push = PRECOMPUTED_POP_COUNT ? i_pop_without_push : i_pop_count;
  assign pop_with_push = PRECOMPUTED_POP_COUNT ? i_pop_with_push : i_pop_count;
  assign pop_count = i_push_valid ? pop_with_push : pop_without_push;

  localparam int unsigned PtrBits = $clog2(DEPTH);  // 4
  localparam int unsigned CountBits = PtrBits + 1;  // 5
  localparam int unsigned BankRows = DEPTH / 4;  // 4
  localparam int unsigned RowBits = $clog2(BankRows);  // 2
  localparam int unsigned EntryBits = PARCEL_WIDTH + 1;  // {last_of_window, parcel}

  localparam int unsigned MetaPtrBits = $clog2(META_DEPTH);  // 3
  localparam int unsigned MetaCountBits = MetaPtrBits + 1;  // 4
  localparam int unsigned MetaBankBits = MetaPtrBits - 1;  // 2

  // ===========================================================================
  // Parcel Ring State (4 banks x BankRows entries in FFs, no reset on data)
  // ===========================================================================
  (* ram_style = "registers" *) logic [EntryBits-1:0] ring_q[4][BankRows];
  (* max_fanout = 24 *) logic [PtrBits-1:0] head_q;
  (* max_fanout = 24 *) logic [PtrBits-1:0] tail_q;
  logic [CountBits-1:0] count_q;
  (* max_fanout = 24 *) logic [3:0] count_ge_q;
  logic count_eq1_q;
  (* max_fanout = 24 *) logic [3:0][RowBits-1:0] rd_row_q;
  (* max_fanout = 64 *) logic [3:0][RowBits-1:0] wr_row_q;
  (* max_fanout = 64 *) logic [3:0] bank_free_q;

  // ===========================================================================
  // Window Metadata Ring State (2 banks x META_DEPTH/2 entries in dist RAM)
  // ===========================================================================
  (* max_fanout = 64 *) logic [MetaPtrBits-1:0] meta_head_q;
  (* max_fanout = 64 *) logic [MetaPtrBits-1:0] meta_tail_q;
  logic [MetaCountBits-1:0] meta_count_q;
  logic [MetaBankBits-1:0] meta_head_even_idx_q;
  // Pre-decoded per-bank metadata write enables for the unoccupied tail slot,
  // keeping i_push_valid off all distributed-RAM WE pins.
  (* max_fanout = 64 *) logic [1:0] meta_we_q;
  logic stop_fetch_q;

  logic [META_WIDTH-1:0] meta_bank_rd[2];
  logic [MetaBankBits-1:0] meta_bank_raddr[2];
  assign meta_bank_raddr[0] = meta_head_even_idx_q;
  assign meta_bank_raddr[1] = meta_head_q[MetaPtrBits-1:1];

  for (genvar mb = 0; mb < 2; mb++) begin : gen_meta_bank
    logic mb_we;
    assign mb_we = meta_we_q[mb];

    sdp_dist_ram #(
        .ADDR_WIDTH(MetaBankBits),
        .DATA_WIDTH(META_WIDTH)
    ) u_meta_ram (
        .i_clk,
        .i_write_enable(mb_we),
        .i_write_address(meta_tail_q[MetaPtrBits-1:1]),
        .i_write_data(i_push_meta),
        .i_read_address(meta_bank_raddr[mb]),
        .o_read_data(meta_bank_rd[mb])
    );
  end

  // ===========================================================================
  // Combinational Head View with Zero-Cycle Empty and Partial Bypass
  // ===========================================================================
  // Keep i_flush off the combinational count/view/next-state paths: flush
  // synchronously clears all pointers, counts, and stop_fetch_q at the flop.
  logic [2:0] push_cnt_eff;
  assign push_cnt_eff = i_push_valid ? push_count : 3'd0;

  logic [CountBits-1:0] avail_sum;
  assign avail_sum = count_q + CountBits'(push_cnt_eff);
  assign o_avail   = avail_sum;

  // Form o_avail_ge[3:0] from pre-registered count_ge_q and a 3-bit low-count
  // sum rather than through the 5-bit avail_sum adder so i_push_valid and
  // push_count reach drain validity in two shallow LUT levels.
  logic [2:0] low_avail_sum;
  assign low_avail_sum = {1'b0, count_q[1:0]} + push_count;
  assign o_avail_ge[0] = count_ge_q[0] || i_push_valid;
  assign o_avail_ge[1] = count_ge_q[1] || (i_push_valid && (count_q[0] || (push_count >= 3'd2)));
  assign o_avail_ge[2] = count_ge_q[2] || (i_push_valid && (low_avail_sum >= 3'd3));
  assign o_avail_ge[3] = count_ge_q[3] || (i_push_valid && (low_avail_sum >= 3'd4));
  assign o_count_ge    = count_ge_q;

  // Read one entry per bank using precomputed row pointers from the FF ring,
  // then rotate by head_q[1:0].
  logic [EntryBits-1:0] bank_rd[4];
  for (genvar b = 0; b < 4; b++) begin : gen_bank_rd
    assign bank_rd[b] = ring_q[b][rd_row_q[b]];
  end

  logic [EntryBits-1:0] ring_view[4];
  logic [3:0] push_is_last;
  for (genvar k = 0; k < 4; k++) begin : gen_view
    logic [1:0] src_bank;
    logic [1:0] push_idx;
    logic [1:0] push_parcel_idx;
    logic from_ring;

    assign src_bank = head_q[1:0] + 2'(k);
    assign ring_view[k] = bank_rd[src_bank];

    assign push_is_last[k] = (3'(k) == (push_count - 3'd1));

    assign from_ring = count_ge_q[k];
    // When !from_ring, count_q is in 0..k <= 3, so k - count_q[1:0] selects the bypassed parcel.
    // Folding i_push_shift into the 2-bit index avoids a separate 2:1 shifter ahead of the queue.
    assign push_idx = 2'(k) - count_q[1:0];
    assign push_parcel_idx = push_idx + {1'b0, i_push_shift};

    assign o_view_parcels[k] = from_ring ?
        ring_view[k][PARCEL_WIDTH-1:0] : i_push_parcels[push_parcel_idx];
    assign o_view_last[k] = from_ring ? ring_view[k][PARCEL_WIDTH] : push_is_last[push_idx];
  end

  assign o_ring_last = {ring_view[1][PARCEL_WIDTH], ring_view[0][PARCEL_WIDTH]};
  assign o_count_eq1 = count_eq1_q;
  assign o_count_ge2 = count_ge_q[1];

  // Head and next-window metadata with zero-cycle bypass when queued windows <= 1.
  logic [META_WIDTH-1:0] meta_ring0;
  logic [META_WIDTH-1:0] meta_ring1;
  assign meta_ring0 = meta_head_q[0] ? meta_bank_rd[1] : meta_bank_rd[0];
  assign meta_ring1 = meta_head_q[0] ? meta_bank_rd[0] : meta_bank_rd[1];

  assign o_meta0 = (meta_count_q == '0) ? i_push_meta : meta_ring0;
  assign o_meta1 = (meta_count_q <= MetaCountBits'(1)) ? i_push_meta : meta_ring1;

  assign o_stop_fetch = stop_fetch_q;

  // ===========================================================================
  // Next-State Pointers, Counts, and Backpressure
  // ===========================================================================
  // Compute the no-push and push next-occupancy paths in parallel so late
  // i_push_valid selects directly at the final LUT before the control flops.
  // Clamping the pop amount to available parcels when avail < 4 keeps parcel
  // occupancy non-negative under unbounded formal induction without feeding
  // push_count back to drain or into metadata retirement.
  logic [2:0] pop_nopush;
  logic [CountBits-1:0] count_next_nopush;
  logic [PtrBits-1:0] head_next_nopush;
  logic avail_ge4_push;
  logic [2:0] pop_push;
  logic [CountBits-1:0] count_next_push;
  logic [PtrBits-1:0] head_next_push;
  logic [PtrBits-1:0] tail_next_push;

  // Prepare every arrival and drain combination from registered queue state.
  // s indexes arrival count and p indexes drain count, including all 0..7
  // encodings and the existing clamp. Suffixes _np and _p denote absent and
  // present arrivals. Independent drain counts select completed updates.
  // Select arrival count before drain count; select arrival validity last.
  // Scoped keep aliases below preserve these boundaries without adding state.
  logic [CountBits-1:0] count_np_cand[8];
  logic [CountBits-1:0] count_p_cand[8][8];
  logic [PtrBits-1:0] head_np_cand[8];
  logic [PtrBits-1:0] head_p_cand[8][8];
  logic [PtrBits-1:0] tail_p_cand[8];
  logic [3:0][RowBits-1:0] wr_row_p_cand[8];
  logic [3:0] count_ge_np_cand[8];
  logic [3:0] count_ge_p_cand[8][8];
  logic [7:0] count_eq1_np_cand;
  logic [7:0] count_eq1_p_cand[8];
  logic [7:0] stop_parcel_np_cand;
  logic [7:0] stop_parcel_p_cand[8];
  logic [3:0][RowBits-1:0] rd_row_np_cand[8];
  logic [3:0][RowBits-1:0] rd_row_p_cand[8][8];

  // Resolve the arrival count before the drain count selects an update.
  // Retain this boundary so the two variable selects do not become one mux.
  logic [CountBits-1:0] count_p_by_pop[8];
  logic [PtrBits-1:0] head_p_by_pop[8];
  logic [3:0] count_ge_p_by_pop[8];
  logic [7:0] count_eq1_p_by_pop;
  logic [3:0][RowBits-1:0] rd_row_p_by_pop[8];
  for (genvar p = 0; p < 8; p++) begin : gen_arrival_select
    assign count_p_by_pop[p] = count_p_cand[push_count][p];
    assign head_p_by_pop[p] = head_p_cand[push_count][p];
    assign count_ge_p_by_pop[p] = count_ge_p_cand[push_count][p];
    assign count_eq1_p_by_pop[p] = count_eq1_p_cand[push_count][p];
    assign rd_row_p_by_pop[p] = rd_row_p_cand[push_count][p];
  end

  assign pop_nopush = (!count_ge_q[3] && (pop_without_push > {1'b0, count_q[1:0]})) ?
      {1'b0, count_q[1:0]} : pop_without_push;
  assign count_next_nopush = count_np_cand[pop_without_push];
  assign head_next_nopush = head_np_cand[pop_without_push];

  assign avail_ge4_push = count_ge_q[3] || low_avail_sum[2];
  assign pop_push = (!avail_ge4_push && (pop_with_push > {1'b0, low_avail_sum[1:0]})) ?
      {1'b0, low_avail_sum[1:0]} : pop_with_push;

  logic [          2:0] pop_cnt_eff;
  logic [  PtrBits-1:0] head_next;
  logic [  PtrBits-1:0] tail_next;
  logic [CountBits-1:0] count_next;
  logic [          3:0] count_ge_next;
  logic                 count_eq1_next;
  assign pop_cnt_eff = i_push_valid ? pop_push : pop_nopush;
  assign head_next   = i_push_valid ? head_next_push : head_next_nopush;
  assign tail_next   = i_push_valid ? tail_next_push : tail_q;
  assign count_next  = i_push_valid ? count_next_push : count_next_nopush;
  logic [3:0] count_ge_push;
  logic count_eq1_push;
  assign count_ge_next  = i_push_valid ? count_ge_push : count_ge_np_cand[pop_without_push];
  assign count_eq1_next = i_push_valid ? count_eq1_push : count_eq1_np_cand[pop_without_push];

  // Prepare metadata release choices from registered ring state before
  // either arrival or drain count selects a completed update.
  logic meta_push_eff;
  logic [3:0] ring_last_valid;
  logic [2:0] ring_meta_freed_cand[5];
  (* keep = "true" *) logic [MetaPtrBits-1:0] meta_head_np_cand[5];
  logic [MetaPtrBits-1:0] meta_head_p_cand[8][5];
  (* keep = "true" *) logic [MetaBankBits-1:0] meta_head_even_np_cand[5];
  logic [MetaBankBits-1:0] meta_head_even_p_cand[8][5];
  (* keep = "true" *) logic [MetaCountBits-1:0] meta_count_np_cand[5];
  logic [MetaCountBits-1:0] meta_count_p_cand[8][5];
  (* keep = "true" *) logic [1:0] meta_we_np_cand[5];
  logic [1:0] meta_we_p_cand[8][5];
  (* keep = "true" *) logic [MetaPtrBits-1:0] meta_head_p_by_pop[5];
  (* keep = "true" *) logic [MetaBankBits-1:0] meta_head_even_p_by_pop[5];
  (* keep = "true" *) logic [MetaCountBits-1:0] meta_count_p_by_pop[5];
  (* keep = "true" *) logic [1:0] meta_we_p_by_pop[5];
  (* keep = "true" *) logic [MetaPtrBits-1:0] meta_tail_p;
  logic [2:0] ring_meta_freed;
  logic push_meta_freed;
  logic [2:0] meta_freed;
  logic [MetaPtrBits-1:0] meta_head_np;
  logic [MetaPtrBits-1:0] meta_head_p;
  logic [MetaPtrBits-1:0] meta_head_next;
  logic [MetaBankBits-1:0] meta_head_even_np;
  logic [MetaBankBits-1:0] meta_head_even_p;
  logic [MetaBankBits-1:0] meta_head_even_idx_next;
  logic [MetaPtrBits-1:0] meta_tail_next;
  logic [MetaCountBits-1:0] meta_count_np;
  logic [MetaCountBits-1:0] meta_count_p;
  logic [MetaCountBits-1:0] meta_count_next;
  logic [1:0] meta_we_np;
  logic [1:0] meta_we_p;
  logic [1:0] meta_we_next;

  assign meta_push_eff = i_push_valid;
  for (genvar k = 0; k < 4; k++) begin : gen_ring_last_valid
    assign ring_last_valid[k] = count_ge_q[k] && ring_view[k][PARCEL_WIDTH];
  end

  assign ring_meta_freed_cand[0] = 3'd0;
  assign ring_meta_freed_cand[1] = 3'(ring_last_valid[0]);
  assign ring_meta_freed_cand[2] = 3'(ring_last_valid[0]) + 3'(ring_last_valid[1]);
  assign ring_meta_freed_cand[3] = 3'(ring_last_valid[0]) + 3'(ring_last_valid[1]) +
                                   3'(ring_last_valid[2]);
  assign ring_meta_freed_cand[4] = 3'(ring_last_valid[0]) + 3'(ring_last_valid[1]) +
                                   3'(ring_last_valid[2]) + 3'(ring_last_valid[3]);

  for (genvar p = 0; p < 5; p++) begin : gen_meta_cand
    logic [MetaPtrBits-1:0] mh_np_p1;
    assign meta_head_p_by_pop[p] = meta_head_p_cand[push_count][p];
    assign meta_head_even_p_by_pop[p] = meta_head_even_p_cand[push_count][p];
    assign meta_count_p_by_pop[p] = meta_count_p_cand[push_count][p];
    assign meta_we_p_by_pop[p] = meta_we_p_cand[push_count][p];
    assign meta_head_np_cand[p] = meta_head_q + MetaPtrBits'(ring_meta_freed_cand[p]);
    assign mh_np_p1 = meta_head_np_cand[p] + MetaPtrBits'(1);
    assign meta_head_even_np_cand[p] = mh_np_p1[MetaPtrBits-1:1];
    assign meta_count_np_cand[p] = meta_count_q - MetaCountBits'(ring_meta_freed_cand[p]);
    assign meta_we_np_cand[p][0] =
        (meta_count_np_cand[p] < MetaCountBits'(META_DEPTH)) && !meta_tail_q[0];
    assign meta_we_np_cand[p][1] =
        (meta_count_np_cand[p] < MetaCountBits'(META_DEPTH)) && meta_tail_q[0];
    for (genvar s = 0; s < 8; s++) begin : gen_arrival
      logic [2:0] low_avail_cand;
      logic pushed_meta_freed;
      logic [MetaPtrBits-1:0] mh_p_p1;
      assign low_avail_cand = {1'b0, count_q[1:0]} + 3'(s);
      assign pushed_meta_freed = !count_ge_q[3] && (low_avail_cand == 3'(p));
      assign meta_head_p_cand[s][p] = meta_head_np_cand[p] + MetaPtrBits'(pushed_meta_freed);
      assign mh_p_p1 = meta_head_p_cand[s][p] + MetaPtrBits'(1);
      assign meta_head_even_p_cand[s][p] = mh_p_p1[MetaPtrBits-1:1];
      assign meta_count_p_cand[s][p] = meta_count_q + MetaCountBits'(!pushed_meta_freed) -
                                       MetaCountBits'(ring_meta_freed_cand[p]);
      assign meta_we_p_cand[s][p][0] =
          (meta_count_p_cand[s][p] < MetaCountBits'(META_DEPTH)) && meta_tail_q[0];
      assign meta_we_p_cand[s][p][1] =
          (meta_count_p_cand[s][p] < MetaCountBits'(META_DEPTH)) && !meta_tail_q[0];
    end
  end

  always_comb begin
    unique case (pop_without_push)
      3'd0: begin
        meta_head_np = meta_head_np_cand[0];
        meta_head_even_np = meta_head_even_np_cand[0];
        meta_count_np = meta_count_np_cand[0];
        meta_we_np = meta_we_np_cand[0];
      end
      3'd1: begin
        meta_head_np = meta_head_np_cand[1];
        meta_head_even_np = meta_head_even_np_cand[1];
        meta_count_np = meta_count_np_cand[1];
        meta_we_np = meta_we_np_cand[1];
      end
      3'd2: begin
        meta_head_np = meta_head_np_cand[2];
        meta_head_even_np = meta_head_even_np_cand[2];
        meta_count_np = meta_count_np_cand[2];
        meta_we_np = meta_we_np_cand[2];
      end
      3'd3: begin
        meta_head_np = meta_head_np_cand[3];
        meta_head_even_np = meta_head_even_np_cand[3];
        meta_count_np = meta_count_np_cand[3];
        meta_we_np = meta_we_np_cand[3];
      end
      default: begin
        meta_head_np = meta_head_np_cand[4];
        meta_head_even_np = meta_head_even_np_cand[4];
        meta_count_np = meta_count_np_cand[4];
        meta_we_np = meta_we_np_cand[4];
      end
    endcase
  end

  always_comb begin
    unique case (pop_with_push)
      3'd0: begin
        meta_head_p = meta_head_p_by_pop[0];
        meta_head_even_p = meta_head_even_p_by_pop[0];
        meta_count_p = meta_count_p_by_pop[0];
        meta_we_p = meta_we_p_by_pop[0];
      end
      3'd1: begin
        meta_head_p = meta_head_p_by_pop[1];
        meta_head_even_p = meta_head_even_p_by_pop[1];
        meta_count_p = meta_count_p_by_pop[1];
        meta_we_p = meta_we_p_by_pop[1];
      end
      3'd2: begin
        meta_head_p = meta_head_p_by_pop[2];
        meta_head_even_p = meta_head_even_p_by_pop[2];
        meta_count_p = meta_count_p_by_pop[2];
        meta_we_p = meta_we_p_by_pop[2];
      end
      3'd3: begin
        meta_head_p = meta_head_p_by_pop[3];
        meta_head_even_p = meta_head_even_p_by_pop[3];
        meta_count_p = meta_count_p_by_pop[3];
        meta_we_p = meta_we_p_by_pop[3];
      end
      default: begin
        meta_head_p = meta_head_p_by_pop[4];
        meta_head_even_p = meta_head_even_p_by_pop[4];
        meta_count_p = meta_count_p_by_pop[4];
        meta_we_p = meta_we_p_by_pop[4];
      end
    endcase
  end

  always_comb begin
    unique case (pop_count)
      3'd0: ring_meta_freed = ring_meta_freed_cand[0];
      3'd1: ring_meta_freed = ring_meta_freed_cand[1];
      3'd2: ring_meta_freed = ring_meta_freed_cand[2];
      3'd3: ring_meta_freed = ring_meta_freed_cand[3];
      default: ring_meta_freed = ring_meta_freed_cand[4];
    endcase
  end

  assign push_meta_freed = i_push_valid && !count_ge_q[3] && (low_avail_sum == pop_count);
  assign meta_freed = ring_meta_freed + 3'(push_meta_freed);
  assign meta_head_next = i_push_valid ? meta_head_p : meta_head_np;
  assign meta_head_even_idx_next = i_push_valid ? meta_head_even_p : meta_head_even_np;
  assign meta_tail_p = meta_tail_q + MetaPtrBits'(1);
  assign meta_tail_next = meta_push_eff ? meta_tail_p : meta_tail_q;
  assign meta_count_next = i_push_valid ? meta_count_p : meta_count_np;
  assign meta_we_next = i_push_valid ? meta_we_p : meta_we_np;

  // Prepare the complete backpressure decision for each arrival and drain.
  // Metadata uses pre-pop occupancy, while parcels use exact post-pop occupancy.
  // Keep the metadata OR before every count and branch selection.
  logic stop_meta_np;
  logic stop_meta_p;
  (* keep = "true" *) logic [7:0] stop_fetch_np_cand;
  logic [7:0] stop_fetch_p_cand[8];
  (* keep = "true" *) logic [7:0] stop_fetch_choices[2];
  (* keep = "true" *) logic [7:0] stop_fetch_terms_np;
  (* keep = "true" *) logic [7:0] stop_fetch_terms_p[2];
  logic stop_fetch_next;
  assign stop_meta_np = meta_count_q >= MetaCountBits'(STOP_META_THRESH);
  assign stop_meta_p  = (meta_count_q + MetaCountBits'(1)) >= MetaCountBits'(STOP_META_THRESH);
  for (genvar p = 0; p < 8; p++) begin : gen_stop_drain
    assign stop_fetch_np_cand[p] = stop_parcel_np_cand[p] || stop_meta_np;
    for (genvar s = 0; s < 8; s++) begin : gen_arrival
      assign stop_fetch_p_cand[s][p] = stop_parcel_p_cand[s][p] || stop_meta_p;
    end
    // Each product fits one LUT before the final balanced reduction. Keep the
    // drain count, branch decision and arrival validity out of the comparisons.
    assign stop_fetch_terms_np[p] = !i_push_valid &&
        (pop_without_push == 3'(p)) && stop_fetch_np_cand[p];
    for (genvar a = 0; a < 2; a++) begin : gen_choice
      logic [2:0] arrival_count;
      logic arrival_case;
      assign arrival_count = PRECOMPUTED_PUSH_COUNT ?
          (a == 0 ? i_push_count_notaken : i_push_count_taken) : i_push_count;
      assign arrival_case = !PRECOMPUTED_PUSH_COUNT ? (a == 0) : (i_push_taken == 1'(a));
      assign stop_fetch_choices[a][p] = stop_fetch_p_cand[arrival_count][p];
      assign stop_fetch_terms_p[a][p] = i_push_valid && arrival_case &&
          (pop_with_push == 3'(p)) && stop_fetch_choices[a][p];
    end
  end
  assign stop_fetch_next = (|stop_fetch_terms_np) ||
      (|stop_fetch_terms_p[0]) || (|stop_fetch_terms_p[1]);

  // Per-bank write controls (at most one write per bank per cycle since push_count <= 4).
  // Write every bank whose tail slot is currently unoccupied (bank_free_q[b]):
  // since push_count <= DEPTH - count_q, every pushed parcel lands in an
  // unoccupied slot and writes on !i_push_valid or past tail_next only touch
  // unoccupied slots, keeping both i_push_valid and push_count off ring_q CEs.
  logic [3:0] bank_we;
  logic [EntryBits-1:0] bank_wdata[4];
  for (genvar b = 0; b < 4; b++) begin : gen_bank_wr
    logic [1:0] wr_off;
    logic [1:0] wr_parcel_idx;
    assign wr_off = 2'(b) - tail_q[1:0];
    assign wr_parcel_idx = wr_off + {1'b0, i_push_shift};
    assign bank_we[b] = bank_free_q[b];
    assign bank_wdata[b] = {push_is_last[wr_off], i_push_parcels[wr_parcel_idx]};
  end

  always_ff @(posedge i_clk) begin
    for (int b = 0; b < 4; b++) begin
      if (bank_we[b]) begin
        ring_q[b][wr_row_q[b]] <= bank_wdata[b];
      end
    end
  end

  logic [3:0][RowBits-1:0] rd_row_np;
  logic [3:0][RowBits-1:0] rd_row_p;
  logic [3:0][RowBits-1:0] wr_row_np;
  logic [3:0][RowBits-1:0] wr_row_p;
  logic [3:0] bank_free_np;
  logic [3:0] bank_free_p;
  logic [3:0][RowBits-1:0] rd_row_next;
  logic [3:0][RowBits-1:0] wr_row_next;
  logic [3:0] bank_free_next;

  // Include all eight encodings to retain the original clamping behavior.
  // Derive each flag and bank index before either count selects an update.
  logic [3:0] bank_free_np_cand[8];
  logic [3:0] bank_free_p_cand[8][8];
  logic [3:0] bank_free_p_by_pop[8];
  for (genvar p = 0; p < 8; p++) begin : gen_parcel_nopush
    logic [2:0] pop_np;
    assign bank_free_p_by_pop[p] = bank_free_p_cand[push_count][p];
    if (p == 0) begin : gen_no_pop
      assign pop_np = '0;
    end else begin : gen_pop
      assign pop_np = (!count_ge_q[3] && (3'(p) > {1'b0, count_q[1:0]})) ?
          {1'b0, count_q[1:0]} : 3'(p);
    end
    assign count_np_cand[p] = count_q - CountBits'(pop_np);
    assign head_np_cand[p] = head_q + PtrBits'(pop_np);
    assign count_eq1_np_cand[p] = count_np_cand[p] == CountBits'(1);
    assign stop_parcel_np_cand[p] = count_np_cand[p] >= CountBits'(STOP_PARCEL_THRESH);
    for (genvar b = 0; b < 4; b++) begin : gen_bank
      logic [1:0] off_np;
      assign off_np = 2'(b) - tail_q[1:0];
      assign bank_free_np_cand[p][b] = CountBits'(off_np) < (CountBits'(DEPTH) - count_np_cand[p]);
      assign count_ge_np_cand[p][b] = count_np_cand[p] >= CountBits'(b + 1);
      if (b == 3) begin : gen_last_bank
        assign rd_row_np_cand[p][b] = head_np_cand[p][PtrBits-1:2];
      end else begin : gen_earlier_bank
        assign rd_row_np_cand[p][b] = head_np_cand[p][PtrBits-1:2] +
            ((2'(b) < head_np_cand[p][1:0]) ? RowBits'(1) : '0);
      end
    end
  end
  for (genvar s = 0; s < 8; s++) begin : gen_parcel_push
    logic [CountBits-1:0] avail;
    logic [2:0] low_avail;
    logic avail_ge4;
    assign avail = count_q + CountBits'(s);
    assign low_avail = {1'b0, count_q[1:0]} + 3'(s);
    assign avail_ge4 = count_ge_q[3] || low_avail[2];
    assign tail_p_cand[s] = tail_q + PtrBits'(s);
    for (genvar b = 0; b < 4; b++) begin : gen_write_bank
      if (b == 3) begin : gen_last_bank
        assign wr_row_p_cand[s][b] = tail_p_cand[s][PtrBits-1:2];
      end else begin : gen_earlier_bank
        assign wr_row_p_cand[s][b] = tail_p_cand[s][PtrBits-1:2] +
            ((2'(b) < tail_p_cand[s][1:0]) ? RowBits'(1) : '0);
      end
    end
    for (genvar p = 0; p < 8; p++) begin : gen_pop_choice
      logic [2:0] pop_p;
      if (p == 0) begin : gen_no_pop
        assign pop_p = '0;
      end else begin : gen_pop
        assign pop_p = (!avail_ge4 && (3'(p) > {1'b0, low_avail[1:0]})) ?
            {1'b0, low_avail[1:0]} : 3'(p);
      end
      assign count_p_cand[s][p] = avail - CountBits'(pop_p);
      assign head_p_cand[s][p] = head_q + PtrBits'(pop_p);
      assign count_eq1_p_cand[s][p] = count_p_cand[s][p] == CountBits'(1);
      assign stop_parcel_p_cand[s][p] = count_p_cand[s][p] >= CountBits'(STOP_PARCEL_THRESH);
      for (genvar b = 0; b < 4; b++) begin : gen_bank
        logic [1:0] off_p;
        assign off_p = 2'(b) - tail_p_cand[s][1:0];
        assign bank_free_p_cand[s][p][b] =
            CountBits'(off_p) < (CountBits'(DEPTH) - count_p_cand[s][p]);
        assign count_ge_p_cand[s][p][b] = count_p_cand[s][p] >= CountBits'(b + 1);
        if (b == 3) begin : gen_last_bank
          assign rd_row_p_cand[s][p][b] = head_p_cand[s][p][PtrBits-1:2];
        end else begin : gen_earlier_bank
          assign rd_row_p_cand[s][p][b] = head_p_cand[s][p][PtrBits-1:2] +
              ((2'(b) < head_p_cand[s][p][1:0]) ? RowBits'(1) : '0);
        end
      end
    end
  end
  // Preserve only the completed choices used by fetch: drains 0..4 and
  // arrivals 1..4. Other encodings keep their full behavior without barriers.
  // Preserve both the constant-count and arrival-selected update boundaries.
  for (genvar k = 0; k < 5; k++) begin : gen_keep_drain
    (* keep = "true" *) logic [CountBits-1:0] count_np_cand_value;
    assign count_np_cand_value = count_np_cand[k];
    (* keep = "true" *) logic [PtrBits-1:0] head_np_cand_value;
    assign head_np_cand_value = head_np_cand[k];
    (* keep = "true" *) logic [3:0] count_ge_np_cand_value;
    assign count_ge_np_cand_value = count_ge_np_cand[k];
    (* keep = "true" *) logic count_eq1_np_cand_value;
    assign count_eq1_np_cand_value = count_eq1_np_cand[k];
    (* keep = "true" *) logic stop_parcel_np_cand_value;
    assign stop_parcel_np_cand_value = stop_parcel_np_cand[k];
    (* keep = "true" *) logic [4*RowBits-1:0] rd_row_np_cand_value;
    assign rd_row_np_cand_value = rd_row_np_cand[k];
    (* keep = "true" *) logic [3:0] bank_free_np_cand_value;
    assign bank_free_np_cand_value = bank_free_np_cand[k];
    if (!PRECOMPUTED_PUSH_COUNT) begin : gen_selected_arrival
      (* keep = "true" *) logic [CountBits-1:0] count_p_by_pop_value;
      assign count_p_by_pop_value = count_p_by_pop[k];
      (* keep = "true" *) logic [PtrBits-1:0] head_p_by_pop_value;
      assign head_p_by_pop_value = head_p_by_pop[k];
      (* keep = "true" *) logic [3:0] count_ge_p_by_pop_value;
      assign count_ge_p_by_pop_value = count_ge_p_by_pop[k];
      (* keep = "true" *) logic count_eq1_p_by_pop_value;
      assign count_eq1_p_by_pop_value = count_eq1_p_by_pop[k];
      (* keep = "true" *) logic [4*RowBits-1:0] rd_row_p_by_pop_value;
      assign rd_row_p_by_pop_value = rd_row_p_by_pop[k];
      (* keep = "true" *) logic [3:0] bank_free_p_by_pop_value;
      assign bank_free_p_by_pop_value = bank_free_p_by_pop[k];
    end
  end

  for (genvar k = 1; k < 5; k++) begin : gen_keep_arrival
    (* keep = "true" *) logic [PtrBits-1:0] tail_p_cand_value;
    assign tail_p_cand_value = tail_p_cand[k];
    (* keep = "true" *) logic [4*RowBits-1:0] wr_row_p_cand_value;
    assign wr_row_p_cand_value = wr_row_p_cand[k];
    for (genvar p = 0; p < 5; p++) begin : gen_keep_drain
      (* keep = "true" *) logic [CountBits-1:0] count_p_cand_value;
      assign count_p_cand_value = count_p_cand[k][p];
      (* keep = "true" *) logic [PtrBits-1:0] head_p_cand_value;
      assign head_p_cand_value = head_p_cand[k][p];
      (* keep = "true" *) logic [3:0] count_ge_p_cand_value;
      assign count_ge_p_cand_value = count_ge_p_cand[k][p];
      (* keep = "true" *) logic count_eq1_p_cand_value;
      assign count_eq1_p_cand_value = count_eq1_p_cand[k][p];
      (* keep = "true" *) logic stop_parcel_p_cand_value;
      assign stop_parcel_p_cand_value = stop_parcel_p_cand[k][p];
      (* keep = "true" *) logic [4*RowBits-1:0] rd_row_p_cand_value;
      assign rd_row_p_cand_value = rd_row_p_cand[k][p];
      (* keep = "true" *) logic [3:0] bank_free_p_cand_value;
      assign bank_free_p_cand_value = bank_free_p_cand[k][p];
    end
  end

  // Each arrival count chooses complete parcel updates before the drain count.
  // Keep both choices through the late branch decision, then select validity.
  // The default interface resolves the single arrival count in the usual way.
  typedef struct packed {
    logic [CountBits-1:0] count;
    logic [PtrBits-1:0] head;
    logic [PtrBits-1:0] tail;
    logic [3:0] count_ge;
    logic count_eq1;
    logic [3:0][RowBits-1:0] rd_row;
    logic [3:0][RowBits-1:0] wr_row;
    logic [3:0] bank_free;
  } parcel_update_t;

  if (PRECOMPUTED_PUSH_COUNT) begin : gen_arrival_choices
    parcel_update_t completed[2];
    for (genvar a = 0; a < 2; a++) begin : gen_choice
      logic [2:0] arrival_count;
      parcel_update_t by_pop[8];
      assign arrival_count = a == 0 ? i_push_count_notaken : i_push_count_taken;
      for (genvar p = 0; p < 8; p++) begin : gen_drain
        assign by_pop[p] = {
          count_p_cand[arrival_count][p],
          head_p_cand[arrival_count][p],
          tail_p_cand[arrival_count],
          count_ge_p_cand[arrival_count][p],
          count_eq1_p_cand[arrival_count][p],
          rd_row_p_cand[arrival_count][p],
          wr_row_p_cand[arrival_count],
          bank_free_p_cand[arrival_count][p]
        };
        if (p <= 4) begin : gen_keep
          (* keep = "true" *) parcel_update_t value;
          assign value = by_pop[p];
        end
      end
      (* keep = "true" *) parcel_update_t drained;
      assign drained = by_pop[pop_with_push];
      assign completed[a] = drained;
    end
    parcel_update_t selected;
    assign selected = i_push_taken ? completed[1] : completed[0];
    assign count_next_push = selected.count;
    assign head_next_push = selected.head;
    assign tail_next_push = selected.tail;
    assign count_ge_push = selected.count_ge;
    assign count_eq1_push = selected.count_eq1;
    assign rd_row_p = selected.rd_row;
    assign wr_row_p = selected.wr_row;
    assign bank_free_p = selected.bank_free;
  end else begin : gen_single_arrival
    assign count_next_push = count_p_by_pop[pop_with_push];
    assign head_next_push = head_p_by_pop[pop_with_push];
    assign tail_next_push = tail_p_cand[push_count];
    assign count_ge_push = count_ge_p_by_pop[pop_with_push];
    assign count_eq1_push = count_eq1_p_by_pop[pop_with_push];
    assign rd_row_p = rd_row_p_by_pop[pop_with_push];
    assign wr_row_p = wr_row_p_cand[push_count];
    assign bank_free_p = bank_free_p_by_pop[pop_with_push];
  end

  assign bank_free_np = bank_free_np_cand[pop_without_push];
  assign rd_row_np = rd_row_np_cand[pop_without_push];

  always_comb begin
    for (int b = 0; b < 4; b++) begin
      wr_row_np[b] = tail_q[PtrBits-1:2] + ((2'(b) < tail_q[1:0]) ? RowBits'(1) : '0);
      rd_row_next[b] = i_push_valid ? rd_row_p[b] : rd_row_np[b];
      wr_row_next[b] = i_push_valid ? wr_row_p[b] : wr_row_np[b];
      bank_free_next[b] = i_push_valid ? bank_free_p[b] : bank_free_np[b];
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_flush) begin
      head_q               <= '0;
      tail_q               <= '0;
      count_q              <= '0;
      count_ge_q           <= '0;
      count_eq1_q          <= 1'b0;
      rd_row_q             <= '0;
      wr_row_q             <= '0;
      bank_free_q          <= 4'b1111;
      meta_head_q          <= '0;
      meta_tail_q          <= '0;
      meta_count_q         <= '0;
      meta_head_even_idx_q <= '0;
      meta_we_q            <= 2'b01;
      stop_fetch_q         <= 1'b0;
    end else begin
      head_q               <= head_next;
      tail_q               <= tail_next;
      count_q              <= count_next;
      count_ge_q           <= count_ge_next;
      count_eq1_q          <= count_eq1_next;
      meta_head_q          <= meta_head_next;
      meta_tail_q          <= meta_tail_next;
      meta_count_q         <= meta_count_next;
      meta_head_even_idx_q <= meta_head_even_idx_next;
      meta_we_q            <= meta_we_next;
      stop_fetch_q         <= stop_fetch_next;
      for (int b = 0; b < 4; b++) begin
        rd_row_q[b]    <= rd_row_next[b];
        wr_row_q[b]    <= wr_row_next[b];
        bank_free_q[b] <= bank_free_next[b];
      end
    end
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst && !i_flush) begin
      if (!$isunknown({i_push_valid, push_count, count_q, pop_count, meta_count_q})) begin
        p_push_count_range : assert (!i_push_valid || (push_count >= 3'd1 && push_count <= 3'd4));
        p_pop_within_avail : assert (CountBits'(pop_count) <= avail_sum);
        p_no_parcel_overflow : assert (avail_sum <= CountBits'(DEPTH));
        p_no_meta_overflow :
        assert ((meta_count_q + MetaCountBits'(i_push_valid)) <= MetaCountBits'(META_DEPTH));
        p_no_meta_underflow :
        assert (MetaCountBits'(meta_freed) <= (meta_count_q + MetaCountBits'(i_push_valid)));
      end
    end
  end
`endif

`ifdef FORMAL
  // ===========================================================================
  // Formal Model (formal/fetch_parcel_queue.sby)
  // ===========================================================================
  // Track an arbitrary watched parcel slot and an arbitrary watched window
  // metadata slot with (* anyconst *) indices against the banked FF/dist-RAM
  // implementation across arbitrary pushes, pops, bypasses, and flushes.
  logic f_past_valid = 1'b0;
  logic [PtrBits-1:0] f_watch_idx;
  logic [MetaPtrBits-1:0] f_watch_midx;
  always_ff @(posedge i_clk) begin
    f_watch_idx  <= f_watch_idx;
    f_watch_midx <= f_watch_midx;
  end

  logic f_watch_valid_q;
  logic [PARCEL_WIDTH-1:0] f_watch_parcel_q;
  logic f_watch_last_q;
  logic [PtrBits-1:0] f_head_q;
  logic [PtrBits-1:0] f_tail_q;
  logic [CountBits-1:0] f_count_q;

  logic f_mwatch_valid_q;
  logic [META_WIDTH-1:0] f_mwatch_meta_q;
  logic [MetaPtrBits-1:0] f_mhead_q;
  logic [MetaPtrBits-1:0] f_mtail_q;
  logic [MetaCountBits-1:0] f_mcount_q;

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
  end

  // Legal environment protocol
  always_comb begin
    if (!i_rst) begin
      if (i_push_valid) begin
        assume (push_count >= 3'd1 && push_count <= (i_push_shift ? 3'd3 : 3'd4));
      end
      assume (pop_count <= 3'd4);
      if (!i_flush) begin
        assume (CountBits'(pop_count) <= avail_sum);
        // Backpressure contract: caller respects headroom so ring never overflows.
        assume (avail_sum <= CountBits'(DEPTH));
        assume ((f_mcount_q + MetaCountBits'(i_push_valid)) <= MetaCountBits'(META_DEPTH));
      end
    end
  end

  logic f_watch_popped;
  logic f_mwatch_popped;
  assign f_watch_popped = f_watch_valid_q &&
      (CountBits'(PtrBits'(f_watch_idx - f_head_q)) < CountBits'(pop_cnt_eff));
  assign f_mwatch_popped = f_mwatch_valid_q &&
      (MetaCountBits'(MetaPtrBits'(f_watch_midx - f_mhead_q)) < MetaCountBits'(meta_freed));

  always_ff @(posedge i_clk) begin
    if (i_rst || i_flush) begin
      f_head_q         <= '0;
      f_tail_q         <= '0;
      f_count_q        <= '0;
      f_watch_valid_q  <= 1'b0;
      f_watch_parcel_q <= '0;
      f_watch_last_q   <= 1'b0;
      f_mhead_q        <= '0;
      f_mtail_q        <= '0;
      f_mcount_q       <= '0;
      f_mwatch_valid_q <= 1'b0;
      f_mwatch_meta_q  <= '0;
    end else begin
      if (f_watch_popped) f_watch_valid_q <= 1'b0;
      if (f_mwatch_popped) f_mwatch_valid_q <= 1'b0;
      if (i_push_valid) begin
        for (int k = 0; k < 4; k++) begin
          if ((3'(k) < push_count) && (PtrBits'(f_tail_q + PtrBits'(k)) == f_watch_idx)) begin
            // If this pushed parcel is bypassed and popped in the same cycle,
            // it does not remain resident in the ring.
            if ((f_count_q + CountBits'(k)) >= CountBits'(pop_cnt_eff)) begin
              f_watch_valid_q  <= 1'b1;
              f_watch_parcel_q <= i_push_parcels[2'(k)+{1'b0, i_push_shift}];
              f_watch_last_q   <= (3'(k) == (push_count - 3'd1));
            end
          end
        end
        if (f_mtail_q == f_watch_midx) begin
          if ((f_mcount_q + MetaCountBits'(1)) > MetaCountBits'(meta_freed)) begin
            f_mwatch_valid_q <= 1'b1;
            f_mwatch_meta_q  <= i_push_meta;
          end
        end
      end
      f_head_q   <= f_head_q + PtrBits'(pop_cnt_eff);
      f_tail_q   <= f_tail_q + PtrBits'(push_cnt_eff);
      f_count_q  <= f_count_q + CountBits'(push_cnt_eff) - CountBits'(pop_cnt_eff);
      f_mhead_q  <= f_mhead_q + MetaPtrBits'(meta_freed);
      f_mtail_q  <= f_mtail_q + MetaPtrBits'(meta_push_eff);
      f_mcount_q <= f_mcount_q + MetaCountBits'(meta_push_eff) - MetaCountBits'(meta_freed);
    end
  end

  always_comb begin
    if (f_past_valid && !i_rst) begin
      p_f_counts_match : assert (count_q == f_count_q && meta_count_q == f_mcount_q);
      p_f_ptrs_match :
      assert (head_q == f_head_q && tail_q == f_tail_q &&
              meta_head_q == f_mhead_q && meta_tail_q == f_mtail_q);
      p_f_avail_exact : assert (o_avail == (f_count_q + CountBits'(push_cnt_eff)));
      p_f_count_ge_exact :
      assert ((count_ge_q == {
                 (f_count_q >= CountBits'(4)),
                 (f_count_q >= CountBits'(3)),
                 (f_count_q >= CountBits'(2)),
                 (f_count_q >= CountBits'(1))
               }) &&
              (count_eq1_q == (f_count_q == CountBits'(1))) &&
              (o_avail_ge == {
                 (o_avail >= CountBits'(4)),
                 (o_avail >= CountBits'(3)),
                 (o_avail >= CountBits'(2)),
                 (o_avail >= CountBits'(1))
               }));
      p_f_meta_even_idx :
      assert (meta_head_even_idx_q ==
              (meta_head_q[MetaPtrBits-1:1] + MetaBankBits'(meta_head_q[0])));
      p_f_meta_we :
      assert (meta_we_q == {
                (f_mcount_q < MetaCountBits'(META_DEPTH)) && f_mtail_q[0],
                (f_mcount_q < MetaCountBits'(META_DEPTH)) && !f_mtail_q[0]
              });
      if (f_mcount_q >= MetaCountBits'(1)) begin
        if (f_mhead_q == f_watch_midx) begin
          p_f_meta0_ring : assert (f_mwatch_valid_q && (o_meta0 == f_mwatch_meta_q));
        end
      end else if (meta_push_eff) begin
        p_f_meta0_bypass : assert (o_meta0 == i_push_meta);
      end
      if (f_mcount_q >= MetaCountBits'(2)) begin
        if (MetaPtrBits'(f_mhead_q + MetaPtrBits'(1)) == f_watch_midx) begin
          p_f_meta1_ring : assert (f_mwatch_valid_q && (o_meta1 == f_mwatch_meta_q));
        end
      end else if (meta_push_eff) begin
        p_f_meta1_bypass : assert (o_meta1 == i_push_meta);
      end
    end
  end

  for (genvar b = 0; b < 4; b++) begin : gen_f_row_check
    logic [1:0] f_wr_off;
    assign f_wr_off = 2'(b) - tail_q[1:0];
    always_comb begin
      if (f_past_valid && !i_rst) begin
        p_f_rd_row :
        assert (rd_row_q[b] == (head_q[PtrBits-1:2] + ((2'(b) < head_q[1:0]) ? RowBits'(1) : '0)));
        p_f_wr_row :
        assert (wr_row_q[b] == (tail_q[PtrBits-1:2] + ((2'(b) < tail_q[1:0]) ? RowBits'(1) : '0)));
        p_f_bank_free :
        assert (bank_free_q[b] == (CountBits'(f_wr_off) < (CountBits'(DEPTH) - f_count_q)));
      end
    end
  end

  for (genvar k = 0; k < 4; k++) begin : gen_f_view_check
    always_comb begin
      if (f_past_valid && !i_rst && o_avail_ge[k]) begin
        if (CountBits'(k) < f_count_q) begin
          if (PtrBits'(f_head_q + PtrBits'(k)) == f_watch_idx) begin
            p_f_view_ring_exact :
            assert (f_watch_valid_q &&
                    o_view_parcels[k] == f_watch_parcel_q &&
                    o_view_last[k] == f_watch_last_q);
          end
        end else begin
          p_f_view_bypass_exact :
          assert (o_view_parcels[k] ==
                  i_push_parcels[2'(k)-f_count_q[1:0]+{1'b0, i_push_shift}] &&
                  o_view_last[k] == (3'(2'(k) - f_count_q[1:0]) == (push_count - 3'd1)));
        end
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && $past(i_flush || i_rst)) begin
      p_f_flush_clears_stop_fetch : assert (!o_stop_fetch && count_q == '0 && meta_count_q == '0);
    end
    if (f_past_valid && !i_rst && !i_flush) begin
      // Cover zero-cycle empty bypass, partial bypass, shifted push, wraparound, and backpressure.
      cover (count_q == '0 && i_push_valid && pop_count == 3'd2);
      cover (count_q == 5'd1 && i_push_valid && pop_count == 3'd3);
      cover (i_push_valid && i_push_shift && push_count == 3'd3);
      cover (meta_freed == 3'd2);
      cover (o_stop_fetch);
      cover (head_q == 4'd15 && o_avail_ge[3]);
    end
  end
`endif

endmodule : fetch_parcel_queue
