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
 * Registered backpressure o_stop_fetch uses post-drain parcel occupancy at
 * STOP_PARCEL_THRESH (8) and pre-drain metadata occupancy, including arrival,
 * at STOP_META_THRESH (6). This leaves headroom for the arriving window and
 * one in-flight fetch. Flush clears all pointers,
 * counts, and o_stop_fetch synchronously.
 */
module fetch_parcel_queue #(
    parameter int unsigned PARCEL_WIDTH = 96,
    parameter int unsigned META_WIDTH = 64,
    parameter int unsigned DEPTH = 16,
    parameter int unsigned META_DEPTH = 8,
    parameter int unsigned STOP_PARCEL_THRESH = 8,
    parameter int unsigned STOP_META_THRESH = 6,
    parameter bit PREPARED_DRAIN = 1'b0,
    parameter int unsigned CTL_RAW_LOW = 0,
    parameter int unsigned CTL_FAULT = 2,
    parameter int unsigned CTL_ALLOWS_SLOT2 = 3,
    parameter int unsigned CTL_SLOT2_START = 3,
    parameter int unsigned CTL_CONTROL = 3
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_flush,
    input logic i_push_valid,
    input logic [2:0] i_push_count,
    input logic [3:0][PARCEL_WIDTH-1:0] i_push_parcels,
    input logic i_push_shift = 1'b0,
    input logic [META_WIDTH-1:0] i_push_meta,
    input logic [2:0] i_pop_count,
    input logic [2:0] i_push_count_notaken = 3'd0,
    input logic [2:0] i_push_count_taken = 3'd0,
    input logic i_push_taken = 1'b0,
    input logic [4:0] i_drain_hot_np = 5'b00001,
    input logic [4:0] i_drain_hot_p = 5'b00001,
    output logic [4:0] o_avail,
    output logic [3:0] o_avail_ge,
    output logic [3:0] o_count_ge,
    output logic [3:0][PARCEL_WIDTH-1:0] o_view_parcels,
    output logic [3:0] o_view_last,
    // {control flow, compressed from raw bits, fault, allows slot 2, non-control slot-2 start}.
    output logic [3:0][4:0] o_view_ctl,
    output logic [3:0][4:0] o_head_ctl,
    output logic [1:0] o_ring_last,
    output logic o_count_eq1,
    output logic o_count_ge2,
    output logic [META_WIDTH-1:0] o_meta0,
    output logic [META_WIDTH-1:0] o_meta1,
    output logic o_stop_fetch
);
  localparam int unsigned PtrBits = $clog2(DEPTH);
  localparam int unsigned CountBits = PtrBits + 1;
  localparam int unsigned BankRows = DEPTH / 4;
  localparam int unsigned RowBits = $clog2(BankRows);
  localparam int unsigned EntryBits = PARCEL_WIDTH + 1;
  localparam int unsigned MetaPtrBits = $clog2(META_DEPTH);
  localparam int unsigned MetaCountBits = MetaPtrBits + 1;
  localparam int unsigned MetaBankBits = MetaPtrBits - 1;

  // Physical payload layout is unchanged. Only the four leading control
  // projections are duplicated; the next four come from each bank's next row.
  (* ram_style = "registers" *) logic [EntryBits-1:0] ring_q[4][BankRows];
  logic [PtrBits-1:0] head_q, tail_q;
  (* max_fanout = 24 *) logic [3:0][RowBits-1:0] rd_row_q;
  (* max_fanout = 64 *) logic [3:0][RowBits-1:0] wr_row_q;
  (* max_fanout = 24 *) logic [DEPTH-1:0] q_thermo_q;
  (* max_fanout = 24 *) logic [3:0] q_low_oh_q;
  logic [3:0][BankRows:0] bank_cnt_q;
  (* max_fanout = 64 *) logic [3:0] bank_free_q;
  logic [3:0][5:0] head_ctl_q;
  logic [META_DEPTH:0] meta_count_hot_q;
  logic [MetaPtrBits-1:0] meta_head_q, meta_tail_q;
  logic [MetaBankBits-1:0] meta_head_even_idx_q;
  (* max_fanout = 64 *) logic [1:0] meta_we_q;
  logic stop_fetch_q;

  // Numeric mirrors serve observation and the raw generic interface. They
  // never feed production drain, occupancy transitions, or bank permissions.
  logic [CountBits-1:0] count_q;
  logic [MetaCountBits-1:0] meta_count_q;
  logic [3:0] count_ge_q;
  logic count_eq1_q;
  assign count_ge_q  = q_thermo_q[3:0];
  assign count_eq1_q = q_low_oh_q[1];
  always_comb begin
    count_q = '0;
    for (int n = 1; n <= DEPTH; n++)
    count_q |= CountBits'(n) & {CountBits{q_thermo_q[n-1] && (n == DEPTH || !q_thermo_q[n%DEPTH])}};
    meta_count_q = '0;
    for (int n = 0; n <= META_DEPTH; n++)
    meta_count_q |= MetaCountBits'(n) & {MetaCountBits{meta_count_hot_q[n]}};
  end

  function automatic logic [5:0] project_ctl(input logic [EntryBits-1:0] entry);
    project_ctl = {
      entry[CTL_CONTROL],
      entry[CTL_RAW_LOW+:2] != 2'b11,
      entry[CTL_FAULT],
      entry[CTL_ALLOWS_SLOT2],
      entry[CTL_SLOT2_START],
      entry[PARCEL_WIDTH]
    };
  endfunction
  function automatic logic [DEPTH-1:0] shift_thermo(input logic [DEPTH-1:0] value, input int delta);
    if (delta >= 0) shift_thermo = (value << delta) | ((DEPTH'(1) << delta) - 1'b1);
    else shift_thermo = value >> (-delta);
  endfunction
  // Constant offsets are truth tables over the address bits. Keep every
  // increment independent, including the even-bank metadata read mirror.
  function automatic logic [MetaPtrBits-1:0] meta_offset(input logic [MetaPtrBits-1:0] value,
                                                         input int amount);
    logic [MetaPtrBits:0] carry;
    carry = '0;
    for (int bit_idx = 0; bit_idx < MetaPtrBits; bit_idx++) begin
      meta_offset[bit_idx] = value[bit_idx] ^ amount[bit_idx] ^ carry[bit_idx];
      carry[bit_idx+1] = (value[bit_idx] && amount[bit_idx]) ||
          (carry[bit_idx] && (value[bit_idx] || amount[bit_idx]));
    end
  endfunction
  function automatic logic [RowBits-1:0] row_increment(input logic [RowBits-1:0] row,
                                                       input logic step);
    row_increment = row + RowBits'(step);
  endfunction

  logic [2:0] push_count;
  logic [2:0] push_cnt_eff, pop_cnt_eff;
  (* max_fanout = 40 *) logic [4:0] drain_hot_np, drain_hot_p;
  logic [2:0] arrival_count[2];
  logic [2:0] raw_arrival_count[2];
  // Zero is a complete table entry. In IF it is only an unselected taken
  // shape; keeping it defined avoids an out-of-range table access.
  assign raw_arrival_count[0] = PREPARED_DRAIN ? i_push_count_notaken : i_push_count;
  assign raw_arrival_count[1] = PREPARED_DRAIN ? i_push_count_taken : i_push_count;
  for (genvar a = 0; a < 2; a++) begin : gen_shape_guard
    assign arrival_count[a] = (raw_arrival_count[a] <= 3'd4) ? raw_arrival_count[a] : 3'd0;
  end
  assign push_count   = PREPARED_DRAIN && i_push_taken ? arrival_count[1] : arrival_count[0];
  assign push_cnt_eff = i_push_valid ? push_count : 3'd0;
  assign drain_hot_np = PREPARED_DRAIN ? i_drain_hot_np : (5'b00001 << i_pop_count);
  assign drain_hot_p  = PREPARED_DRAIN ? i_drain_hot_p : (5'b00001 << i_pop_count);
  logic [CountBits-1:0] avail_sum;
  assign avail_sum = count_q + CountBits'(push_cnt_eff);
  assign o_avail = avail_sum;
  assign o_count_ge = count_ge_q;
  assign o_count_eq1 = count_eq1_q;
  assign o_count_ge2 = count_ge_q[1];
  for (genvar k = 0; k < 4; k++) begin : gen_availability
    logic [4:0] have_by_size;
    for (genvar s = 0; s <= 4; s++) begin : gen_size
      if (s > k) assign have_by_size[s] = 1'b1;
      else assign have_by_size[s] = q_thermo_q[k-s];
    end
    if (k == 0) assign o_avail_ge[k] = count_ge_q[k] || i_push_valid;
    else if (k == 1)
      assign o_avail_ge[k] = count_ge_q[k] ||
        (i_push_valid && (q_low_oh_q[1] || push_count >= 3'd2));
    else assign o_avail_ge[k] = count_ge_q[k] || (i_push_valid && have_by_size[push_count]);
  end

  logic [EntryBits-1:0] bank_rd[4];
  logic [5:0] bank_ctl_next_row[4];
  logic [EntryBits-1:0] ring_view[4];
  logic [5:0] old_ctl[8];
  logic [5:0] incoming_ctl[4];
  logic [3:0][4:0] unshifted_ctl;
  logic [3:0] push_is_last;
  logic [3:0] bank_we;
  logic [EntryBits-1:0] bank_wdata[4];
  for (genvar b = 0; b < 4; b++) begin : gen_bank
    logic [1:0] offset, push_idx;
    assign bank_rd[b] = ring_q[b][rd_row_q[b]];
    assign bank_ctl_next_row[b] = project_ctl(ring_q[b][RowBits'(rd_row_q[b]+RowBits'(1))]);
    assign offset = 2'(b) - tail_q[1:0];
    assign push_idx = offset + {1'b0, i_push_shift};
    assign bank_we[b] = bank_free_q[b];
    assign bank_wdata[b] = {push_is_last[offset], i_push_parcels[push_idx]};
    always_ff @(posedge i_clk) begin
      if (bank_we[b]) ring_q[b][wr_row_q[b]] <= bank_wdata[b];
    end
  end
  for (genvar k = 0; k < 4; k++) begin : gen_view
    logic [1:0] src_bank, push_idx, push_parcel_idx;
    // The low word carries the target-move check. Select its two
    // starts alongside the already qualified head or high word.
    (* keep = "true" *)logic [4:0] head_or_high;
    logic [3:0] bypass_sel;
    logic [5:0] raw_ctl;
    assign raw_ctl = project_ctl({1'b0, i_push_parcels[k]});
    assign unshifted_ctl[k] = raw_ctl[5:1];
    assign src_bank = head_q[1:0] + 2'(k);
    assign ring_view[k] = bank_rd[src_bank];
    assign old_ctl[k] = head_ctl_q[k] & {6{q_thermo_q[k]}};
    assign old_ctl[k+4] = bank_ctl_next_row[src_bank] & {6{q_thermo_q[k+4]}};
    assign push_is_last[k] = push_count == 3'(k + 1);
    assign incoming_ctl[k] = project_ctl(
        {push_is_last[k], i_push_parcels[2'(2'(k)+{1'b0, i_push_shift})]}
    );
    // The first bypass never needs a count subtract. The second only needs
    // the one-parcel flag. Wide views 2 and 3 retain binary four-way muxes.
    if (k == 0) assign push_idx = 2'd0;
    else if (k == 1) assign push_idx = {1'b0, !q_low_oh_q[1]};
    else assign push_idx = 2'(k) - {q_low_oh_q[2] || q_low_oh_q[3], q_low_oh_q[1] || q_low_oh_q[3]};
    assign push_parcel_idx = push_idx + {1'b0, i_push_shift};
    assign o_view_parcels[k] = count_ge_q[k] ?
        ring_view[k][PARCEL_WIDTH-1:0] : i_push_parcels[push_parcel_idx];
    assign o_view_last[k] = count_ge_q[k] ? head_ctl_q[k][0] : push_is_last[push_idx];
    for (genvar h = 0; h < 4; h++) begin : gen_bypass_sel
      assign bypass_sel[h] = !q_thermo_q[k] && push_parcel_idx == 2'(h);
    end
    assign o_head_ctl[k] = head_ctl_q[k][5:1] & {5{q_thermo_q[k]}};
    assign head_or_high = o_head_ctl[k] | (unshifted_ctl[2] & {5{bypass_sel[2]}}) |
        (unshifted_ctl[3] & {5{bypass_sel[3]}});
    assign o_view_ctl[k] = head_or_high | (unshifted_ctl[0] & {5{bypass_sel[0]}}) |
        (unshifted_ctl[1] & {5{bypass_sel[1]}});
  end
  assign o_ring_last = {head_ctl_q[1][0] && q_thermo_q[1], head_ctl_q[0][0] && q_thermo_q[0]};

  logic [META_WIDTH-1:0] meta_bank_rd[2];
  logic [MetaBankBits-1:0] meta_bank_raddr[2];
  assign meta_bank_raddr[0] = meta_head_even_idx_q;
  assign meta_bank_raddr[1] = meta_head_q[MetaPtrBits-1:1];
  for (genvar mb = 0; mb < 2; mb++) begin : gen_meta_bank
    sdp_dist_ram #(
        .ADDR_WIDTH(MetaBankBits),
        .DATA_WIDTH(META_WIDTH)
    ) u_meta_ram (
        .i_clk,
        .i_write_enable(meta_we_q[mb]),
        .i_write_address(meta_tail_q[MetaPtrBits-1:1]),
        .i_write_data(i_push_meta),
        .i_read_address(meta_bank_raddr[mb]),
        .o_read_data(meta_bank_rd[mb])
    );
  end
  logic [META_WIDTH-1:0] meta_ring0, meta_ring1;
  assign meta_ring0 = meta_bank_rd[meta_head_q[0]];
  assign meta_ring1 = meta_bank_rd[!meta_head_q[0]];
  assign o_meta0 = meta_count_hot_q[0] ? i_push_meta : meta_ring0;
  assign o_meta1 = (meta_count_hot_q[0] || meta_count_hot_q[1]) ? i_push_meta : meta_ring1;
  assign o_stop_fetch = stop_fetch_q;

  typedef struct packed {
    logic [DEPTH-1:0] thermo;
    logic [3:0] low_oh;
    logic [3:0][BankRows:0] bank_count;
    logic [3:0] bank_free;
    logic stop_fetch;
    logic [3:0] head_last;
  } update_t;
  localparam int UpdateBits = DEPTH + 4 + 4 * (BankRows + 1) + 4 + 1 + 4;
  typedef struct packed {
    logic [META_DEPTH:0] meta_count;
    logic [MetaPtrBits-1:0] meta_head;
    logic [MetaBankBits-1:0] meta_even;
    logic [1:0] meta_we;
  } metadata_update_t;
  localparam int MetadataUpdateBits = META_DEPTH + 1 + MetaPtrBits + MetaBankBits + 2;
  // Prepare metadata once for each drain. The arrival shape only selects
  // whether its own window retires, before the final drain and arrival selects.
  (* keep = "true" *) logic [MetadataUpdateBits-1:0] metadata_np[5];
  (* keep = "true" *) logic [MetadataUpdateBits-1:0] metadata_p[5];
  (* keep = "true" *) logic [MetadataUpdateBits-1:0] metadata_retired[5];
  logic [UpdateBits-1:0] candidates[6][5];
  logic [5:0] ctl_suffix[5][4];
  logic [3:0][RowBits-1:0] rd_by_pop[5], wr_by_push[5];
  logic [PtrBits-1:0] head_by_pop[5], tail_by_push[5];
  logic [3:0] old_last_valid;
  assign old_last_valid = {old_ctl[3][0], old_ctl[2][0], old_ctl[1][0], old_ctl[0][0]};

  // Head payload and read addressing depend only on drain, not arrival shape.
  for (genvar p = 0; p <= 4; p++) begin : gen_head_case
    assign head_by_pop[p]  = head_q + PtrBits'(p);
    assign tail_by_push[p] = tail_q + PtrBits'(p);
    for (genvar b = 0; b < 4; b++) begin : gen_bank
      logic removed, added;
      if (p == 0) assign removed = 1'b0;
      else if (p == 4) assign removed = 1'b1;
      else assign removed = {1'b0, 2'(2'(b) - head_q[1:0])} < 3'(p);
      if (p == 0) assign added = 1'b0;
      else if (p == 4) assign added = 1'b1;
      else assign added = {1'b0, 2'(2'(b) - tail_q[1:0])} < 3'(p);
      assign rd_by_pop[p][b]  = row_increment(rd_row_q[b], removed);
      assign wr_by_push[p][b] = row_increment(wr_row_q[b], added);
    end
    for (genvar k = 0; k < 4; k++) begin : gen_suffix
      localparam int Index = p + k;
      logic [5:0] appended;
      always_comb begin
        appended = '0;
        for (int a = 0; a < 4; a++) begin
          if (Index >= a) begin
            if (Index - a == 0) appended |= incoming_ctl[a] & {6{!q_thermo_q[0]}};
            else appended |= incoming_ctl[a] & {6{q_thermo_q[Index-a-1] && !q_thermo_q[Index-a]}};
          end
        end
      end
      assign ctl_suffix[p][k] = old_ctl[Index] | appended;
    end
  end

  // A constant drain consumes a prefix of at most four end markers. Decode
  // its population count directly; every output is a four-input truth table.
  for (genvar p = 0; p <= 4; p++) begin : gen_update_pop
    logic [4:0] freed_hot;
    always_comb begin
      freed_hot = '0;
      for (int pattern = 0; pattern < 16; pattern++) begin
        if (old_last_valid == 4'(pattern))
          freed_hot[$countones(4'(pattern)&4'((5'b00001<<p)-1'b1))] = 1'b1;
      end
    end
    metadata_update_t no_arrival, arrival, retired;
    assign metadata_np[p] = no_arrival;
    assign metadata_p[p] = arrival;
    assign metadata_retired[p] = retired;
    logic [META_DEPTH:0] counts_np[5], counts_p[5], counts_retired[5];
    logic [MetaPtrBits-1:0] heads_np[5], heads_retired[5];
    logic [MetaBankBits-1:0] even_np[5], even_retired[5];
    logic [1:0] writes_np[5], writes_p[5], writes_retired[5];
    for (genvar f = 0; f <= 4; f++) begin : gen_metadata_prefix
      logic [MetaPtrBits-1:0] next_even, retired_even;
      logic [META_DEPTH:0] with_arrival;
      assign with_arrival = meta_count_hot_q << 1;
      assign counts_np[f] = meta_count_hot_q >> f;
      assign counts_p[f] = with_arrival >> f;
      assign counts_retired[f] = with_arrival >> (f + 1);
      assign heads_np[f] = meta_offset(meta_head_q, f);
      assign heads_retired[f] = meta_offset(meta_head_q, f + 1);
      assign next_even = meta_offset(meta_head_q, f + 1);
      assign retired_even = meta_offset(meta_head_q, f + 2);
      assign even_np[f] = next_even[MetaPtrBits-1:1];
      assign even_retired[f] = retired_even[MetaPtrBits-1:1];
      assign writes_np[f] = {meta_tail_q[0], !meta_tail_q[0]} & {2{!counts_np[f][META_DEPTH]}};
      assign writes_p[f] = {!meta_tail_q[0], meta_tail_q[0]} & {2{!counts_p[f][META_DEPTH]}};
      assign writes_retired[f] = {!meta_tail_q[0], meta_tail_q[0]} &
          {2{!counts_retired[f][META_DEPTH]}};
    end
    always_comb begin
      no_arrival = '0;
      arrival = '0;
      retired = '0;
      for (int f = 0; f <= 4; f++) begin
        no_arrival |= {counts_np[f], heads_np[f], even_np[f], writes_np[f]} &
            {MetadataUpdateBits{freed_hot[f]}};
        arrival |= {counts_p[f], heads_np[f], even_np[f], writes_p[f]} &
            {MetadataUpdateBits{freed_hot[f]}};
        retired |= {counts_retired[f], heads_retired[f], even_retired[f], writes_retired[f]} &
            {MetadataUpdateBits{freed_hot[f]}};
      end
    end
    for (genvar shape_id = 0; shape_id <= 5; shape_id++) begin : gen_update_push
      update_t prepared_value;
      assign candidates[shape_id][p] = prepared_value;
      localparam int Size = (shape_id == 5) ? 0 : shape_id;
      localparam bit Arrives = shape_id != 0;
      localparam int Delta = Size - p;
      logic stop_meta;
      for (genvar k = 0; k < 4; k++) begin : gen_head_ctl
        localparam int Index = p + k;
        logic arriving_last;
        if (Size > 0 && Index >= Size - 1) begin : gen_last
          localparam int Source = Index - (Size - 1);
          if (Source == 0) assign arriving_last = !q_thermo_q[0];
          else assign arriving_last = q_thermo_q[Source-1] && !q_thermo_q[Source];
        end else assign arriving_last = 1'b0;
        assign prepared_value.head_last[k] = old_ctl[Index][0] || arriving_last;
      end
      assign prepared_value.thermo = shift_thermo(q_thermo_q, Delta);
      for (genvar n = 0; n < 4; n++) begin : gen_low
        localparam int Source = n - Delta;
        if (n == 0) assign prepared_value.low_oh[n] = !prepared_value.thermo[0];
        else if (Source == 0) assign prepared_value.low_oh[n] = !q_thermo_q[0];
        else if (Source > 0 && Source < DEPTH)
          assign prepared_value.low_oh[n] = q_thermo_q[Source-1] && !q_thermo_q[Source];
        else if (Source == DEPTH) assign prepared_value.low_oh[n] = q_thermo_q[DEPTH-1];
        else assign prepared_value.low_oh[n] = 1'b0;
      end
      for (genvar b = 0; b < 4; b++) begin : gen_bank
        logic added, removed;
        if (Size == 0) assign added = 1'b0;
        else if (Size == 4) assign added = 1'b1;
        else assign added = {1'b0, 2'(2'(b) - tail_q[1:0])} < 3'(Size);
        if (p == 0) assign removed = 1'b0;
        else if (p == 4) assign removed = 1'b1;
        else assign removed = {1'b0, 2'(2'(b) - head_q[1:0])} < 3'(p);
        // Prepare this bank's data before drain and arrival select it.
        // Simultaneous append and removal leave its occupancy unchanged.
        always_comb begin
          if (added && !removed) prepared_value.bank_count[b] = bank_cnt_q[b] << 1;
          else if (removed && !added)
            prepared_value.bank_count[b] = (bank_cnt_q[b] >> 1) |
                {{BankRows{1'b0}}, bank_cnt_q[b][0]};
          else prepared_value.bank_count[b] = bank_cnt_q[b];
          prepared_value.bank_free[b] = !prepared_value.bank_count[b][BankRows];
        end
      end
      // Metadata stop uses PRE-drain occupancy, including this arrival.
      assign stop_meta = |(meta_count_hot_q >> (STOP_META_THRESH - Arrives));
      assign prepared_value.stop_fetch = prepared_value.thermo[STOP_PARCEL_THRESH-1] || stop_meta;

    end
  end

  // Thermometer shifts saturate at zero. Empty local banks retain their zero
  // occupancy bit on an over-drain. Only the binary head/row mirrors need a
  // prepared tail-address fallback. Head control is unobservable when empty.
  // Metadata still uses the requested drain, including exact arrival retirement.
  (* keep = "true" *) logic [UpdateBits-1:0] selected_np, selected_p[2];
  update_t update_d;
  logic [UpdateBits-1:0] shape[2][5];
  logic [UpdateBits-1:0] shape_np[5];
  logic [2:0] arrival_index[2];
  for (genvar a = 0; a < 2; a++) begin : gen_shape
    // A selected prepared shape is 1..4. Zero may occur in the unused
    // taken shape; it aliases the no-arrival table without extra selection.
    if (PREPARED_DRAIN) assign arrival_index[a] = arrival_count[a];
    else assign arrival_index[a] = arrival_count[a] == 0 ? 3'd5 : arrival_count[a];
    for (genvar p = 0; p <= 4; p++) begin : gen_pop
      // F1's registered counts index this table before the late drain mask.
      assign shape[a][p] = candidates[arrival_index[a]][p];
    end
  end
  for (genvar p = 0; p <= 4; p++) begin : gen_shape_np
    assign shape_np[p] = candidates[0][p];
  end
  always_comb begin
    selected_np = '0;
    for (int p = 0; p <= 4; p++) selected_np |= shape_np[p] & {UpdateBits{drain_hot_np[p]}};
    update_d = !i_push_valid ? selected_np :
        ((PREPARED_DRAIN && i_push_taken) ? selected_p[1] : selected_p[0]);
  end

  (* keep = "true" *) logic [MetadataUpdateBits-1:0] metadata_selected_np;
  (* keep = "true" *) logic [MetadataUpdateBits-1:0] metadata_selected_p[2];
  logic [MetadataUpdateBits-1:0] metadata_shape[2][5];
  metadata_update_t metadata_d;
  for (genvar a = 0; a < 2; a++) begin : gen_metadata_shape
    for (genvar p = 0; p <= 4; p++) begin : gen_pop
      logic [4:0] finishes;
      logic arrival_retired;
      for (genvar size = 0; size <= 4; size++) begin : gen_size
        if (p >= size && p - size < 4) assign finishes[size] = q_low_oh_q[p-size];
        else assign finishes[size] = 1'b0;
      end
      assign arrival_retired = finishes[arrival_count[a]];
      assign metadata_shape[a][p] = (PREPARED_DRAIN && arrival_count[a] == 0) ?
          metadata_np[p] : (arrival_retired ? metadata_retired[p] : metadata_p[p]);
    end
  end
  always_comb begin
    metadata_selected_np = '0;
    for (int p = 0; p <= 4; p++)
    metadata_selected_np |= metadata_np[p] & {MetadataUpdateBits{drain_hot_np[p]}};
    metadata_d = !i_push_valid ? metadata_selected_np :
        ((PREPARED_DRAIN && i_push_taken) ? metadata_selected_p[1] : metadata_selected_p[0]);
  end

  // Non-marker controls depend only on the drain. Share them between the
  // two arrival shapes instead of routing them through both kept records.
  localparam int HeadDataBits = 4 * 5;
  logic [HeadDataBits-1:0] head_data_by_pop[5];
  (* keep = "true" *) logic [HeadDataBits-1:0] head_data_np, head_data_p;
  logic [HeadDataBits-1:0] head_data_next;
  for (genvar p = 0; p <= 4; p++) begin : gen_head_data
    for (genvar k = 0; k < 4; k++) begin : gen_slot
      assign head_data_by_pop[p][5*k+:5] = ctl_suffix[p][k][5:1];
    end
  end
  always_comb begin
    head_data_np = '0;
    for (int p = 0; p <= 4; p++) begin
      head_data_np |= head_data_by_pop[p] & {HeadDataBits{drain_hot_np[p]}};
    end
    head_data_next = i_push_valid ? head_data_p : head_data_np;
  end

  // The normal head and rows are independent of arrival size. A separate
  // tail fallback preserves clamped over-drains on arbitrary standalone
  // inputs without duplicating normal addressing in the arrival records.
  localparam int PositionBits = PtrBits + 4 * RowBits;
  logic [PositionBits-1:0] position_by_pop[5], position_by_push[5];
  logic [PositionBits-1:0] position_np_by_pop[5];
  (* keep = "true" *) logic [PositionBits-1:0] position_np, position_p;
  logic [PositionBits-1:0] position_arrival[2], position_next;
  logic [4:0] overdrain_by_size[5];
  logic [1:0] overdrain_p;
  for (genvar p = 0; p <= 4; p++) begin : gen_position
    assign position_by_pop[p]  = {head_by_pop[p], rd_by_pop[p]};
    assign position_by_push[p] = {tail_by_push[p], wr_by_push[p]};
    if (p == 0) assign position_np_by_pop[p] = position_by_pop[p];
    else assign position_np_by_pop[p] = q_thermo_q[p-1] ? position_by_pop[p] : position_by_push[0];
    for (genvar size = 0; size <= 4; size++) begin : gen_size
      if (p > size) assign overdrain_by_size[size][p] = !q_thermo_q[p-size-1];
      else assign overdrain_by_size[size][p] = 1'b0;
    end
  end
  always_comb begin
    position_np = '0;
    for (int p = 0; p <= 4; p++) begin
      position_np |= position_np_by_pop[p] & {PositionBits{drain_hot_np[p]}};
    end
  end

  // Select both arrival shapes, the common head and the clamp flags
  // with the same two-level masked OR. Drains one and two enter at the
  // final level. The OR also defines zero and multi-bit masks exactly.
  localparam int DrainBits =
      2 * (UpdateBits + MetadataUpdateBits) + HeadDataBits + PositionBits + 2;
  (* keep = "true" *) logic [DrainBits-1:0] by_drain[5], drained;
  for (genvar p = 0; p <= 4; p++) begin : gen_drain_record
    assign by_drain[p] = {
      shape[0][p],
      shape[1][p],
      metadata_shape[0][p],
      metadata_shape[1][p],
      head_data_by_pop[p],
      position_by_pop[p],
      overdrain_by_size[arrival_count[1]][p],
      overdrain_by_size[arrival_count[0]][p]
    };
  end
  (* dont_touch = "true", keep = "true" *) logic [DrainBits-1:0] outer_drain;
  assign outer_drain = (by_drain[0] & {DrainBits{drain_hot_p[0]}}) |
      (by_drain[3] & {DrainBits{drain_hot_p[3]}}) | (by_drain[4] & {DrainBits{drain_hot_p[4]}});
  assign drained = outer_drain | (by_drain[1] & {DrainBits{drain_hot_p[1]}}) |
      (by_drain[2] & {DrainBits{drain_hot_p[2]}});
  assign {selected_p[0], selected_p[1], metadata_selected_p[0], metadata_selected_p[1],
          head_data_p, position_p, overdrain_p} = drained;

  for (genvar a = 0; a < 2; a++) begin : gen_position_arrival
    assign position_arrival[a] = overdrain_p[a] ? position_by_push[arrival_count[a]] : position_p;
  end
  assign position_next = !i_push_valid ? position_np :
      ((PREPARED_DRAIN && i_push_taken) ? position_arrival[1] : position_arrival[0]);

  logic [3:0][BankRows:0] bank_cnt_next;
  logic [3:0] bank_free_next;
  assign bank_cnt_next  = update_d.bank_count;
  assign bank_free_next = update_d.bank_free;
  logic [PtrBits-1:0] head_next, tail_next;
  logic [3:0][RowBits-1:0] rd_row_next, wr_row_next;
  logic [3:0][5:0] head_ctl_next;
  assign {head_next, rd_row_next} = position_next;
  for (genvar k = 0; k < 4; k++) begin : gen_head_next
    assign head_ctl_next[k] = {head_data_next[5*k+:5], update_d.head_last[k]};
  end
  assign tail_next = !i_push_valid ? tail_q :
      (i_push_taken && PREPARED_DRAIN ? tail_by_push[arrival_count[1]] :
                                      tail_by_push[arrival_count[0]]);
  assign wr_row_next = !i_push_valid ? wr_row_q :
      (i_push_taken && PREPARED_DRAIN ? wr_by_push[arrival_count[1]] :
                                      wr_by_push[arrival_count[0]]);
  logic [2:0] requested_pop;
  always_comb begin
    requested_pop = '0;
    for (int p = 0; p <= 4; p++)
    requested_pop |= 3'(p) & {3{i_push_valid ? drain_hot_p[p] : drain_hot_np[p]}};
  end
  assign pop_cnt_eff = (avail_sum < 4 && CountBits'(requested_pop) > avail_sum) ?
      3'(avail_sum) : requested_pop;

  // These aliases are observations for the existing watched-slot model.
  logic [2:0] meta_freed;
  logic meta_push_eff;
  assign meta_push_eff = i_push_valid && (!PREPARED_DRAIN || push_count != 0);
  always_comb begin
    meta_freed = '0;
    for (int k = 0; k < 4; k++) if (k < pop_cnt_eff) meta_freed += 3'(old_last_valid[k]);
    if (meta_push_eff && count_q < 4 &&
        count_q + CountBits'(push_count) == CountBits'(requested_pop))
      meta_freed += 3'd1;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_flush) begin
      q_thermo_q <= '0;
      q_low_oh_q <= 4'b0001;
      head_q <= '0;
      tail_q <= '0;
      rd_row_q <= '0;
      wr_row_q <= '0;
      for (int b = 0; b < 4; b++) bank_cnt_q[b] <= {{BankRows{1'b0}}, 1'b1};
      bank_free_q <= 4'b1111;
      meta_count_hot_q <= {{META_DEPTH{1'b0}}, 1'b1};
      meta_head_q <= '0;
      meta_tail_q <= '0;
      meta_head_even_idx_q <= '0;
      meta_we_q <= 2'b01;
      stop_fetch_q <= 1'b0;
    end else begin
      q_thermo_q <= update_d.thermo;
      q_low_oh_q <= update_d.low_oh;
      bank_cnt_q <= bank_cnt_next;
      bank_free_q <= bank_free_next;
      head_q <= head_next;
      tail_q <= tail_next;
      rd_row_q <= rd_row_next;
      wr_row_q <= wr_row_next;
      meta_count_hot_q <= metadata_d.meta_count;
      meta_head_q <= metadata_d.meta_head;
      meta_head_even_idx_q <= metadata_d.meta_even;
      meta_tail_q <= meta_tail_q + MetaPtrBits'(meta_push_eff);
      meta_we_q <= metadata_d.meta_we;
      stop_fetch_q <= update_d.stop_fetch;
    end
    // Unreset payload is masked at every read until occupancy makes it live.
    head_ctl_q <= head_ctl_next;
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst && !i_flush) begin
      if (PREPARED_DRAIN) begin
        p_drain_np_onehot : assert ($onehot(drain_hot_np));
        p_drain_p_onehot : assert ($onehot(drain_hot_p));
      end
      if (!$isunknown({i_push_valid, push_count, count_q, requested_pop, meta_count_q})) begin
        p_push_count_range : assert (!i_push_valid || (push_count >= 3'd1 && push_count <= 3'd4));
        p_pop_count_range : assert (PREPARED_DRAIN || i_pop_count <= 3'd4);
        p_pop_within_avail : assert (CountBits'(requested_pop) <= avail_sum);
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

  // Both prepared masks are independent, complete choices. The selected
  // choice is the same drain observed by the watched-slot model.
  if (PREPARED_DRAIN) begin : gen_f_prepared
    always_comb begin
      assume ($onehot(i_drain_hot_np));
      assume ($onehot(i_drain_hot_p));
    end
  end

  // Legal environment protocol
  always_comb begin
    if (!i_rst) begin
      if (i_push_valid) begin
        assume (push_count >= 3'd1 && push_count <= (i_push_shift ? 3'd3 : 3'd4));
      end
      assume (PREPARED_DRAIN ? requested_pop <= 3'd4 : i_pop_count <= 3'd4);
      if (!i_flush) begin
        assume (CountBits'(requested_pop) <= avail_sum);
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

  logic f_representation_ok;
  always_comb begin
    f_representation_ok = q_thermo_q == ((DEPTH'(1) << f_count_q) - 1'b1);
    f_representation_ok &= q_low_oh_q == (4'b0001 << f_count_q);
    for (int bank = 0; bank < 4; bank++) begin
      int occupied;
      occupied = 0;
      for (int k = 0; k < DEPTH; k++) begin
        if (CountBits'(k) < f_count_q && 2'(f_head_q + PtrBits'(k)) == 2'(bank)) occupied++;
      end
      f_representation_ok &= bank_cnt_q[bank] == ((BankRows + 1)'(1) << occupied);
    end
    for (int k = 0; k < 4; k++) begin
      logic [PtrBits-1:0] idx;
      idx = f_head_q + PtrBits'(k);
      if (CountBits'(k) < f_count_q)
        f_representation_ok &= head_ctl_q[k] == project_ctl(ring_q[idx[1:0]][idx[PtrBits-1:2]]);
    end
    f_representation_ok &= meta_count_hot_q == ((META_DEPTH + 1)'(1) << f_mcount_q);
    if (f_past_valid && !i_rst) begin
      p_f_representation : assert (f_representation_ok);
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
      cover (count_q == '0 && i_push_valid && pop_cnt_eff == 3'd2);
      cover (count_q == 5'd1 && i_push_valid && pop_cnt_eff == 3'd3);
      cover (i_push_valid && i_push_shift && push_count == 3'd3);
      cover (meta_freed == 3'd2);
      cover (o_stop_fetch);
      cover (head_q == 4'd15 && o_avail_ge[3]);
    end
  end
`endif

endmodule : fetch_parcel_queue
