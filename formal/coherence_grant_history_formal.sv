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

`include "coherence_types.svh"

// Public-input histories through the actual private cache, home and links:
// 0: a borrowed full pair replaces a dirty victim after filling the upper set;
// 1: an upper-sector demand predates a zero store and forces sector requests;
// 2: a zero arrives on the edge selecting a checked upper-sector prefetch.
// 3: a demand attaches to a prefetch before its grant arrives.
// 4: a snapshot retains Modified data, followed by clean, flush and regrant.
// 5: a held writeback blocks its sector while a different-sector load completes.
// 6: a pending upper zero record blocks a trained prefetch before allocation.
// 7: an SC absorbs a dirty writeback, including withdrawal across delayed links.
// 8: a cold LR or AMO grant is checked before a subsequent local read.
// With 32-byte home lines the two full sectors complete separately.
module coherence_grant_history_formal #(
    parameter int unsigned READ_KIND = 1,
    parameter int unsigned WAYS = 1,
    parameter int unsigned HISTORY = 0,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned LINK_STAGES = 0,
    parameter int unsigned CHECK_CYCLE = 380,
    parameter bit COVER_MODE = 0
) (

`ifdef GRANT_TIMING
    input logic [5:0] i_delay,
    input logic [1:0] i_skew38,
`endif
    input logic i_clk,
    input logic [7:0] i_warm_choice,
    input logic [7:0] i_pair_choice,
    input logic [1:0] i_word_choice
);
  localparam int unsigned AddrWidth = 32;
  localparam bit FourWaySC = HISTORY == 7 && WAYS == 4;
  localparam int unsigned LineWords = LINE_BYTES / 8;
  localparam int unsigned ReadCount = HISTORY == 0 ? WAYS + 2 :
      HISTORY == 1 ? 3 : HISTORY == 2 ? 5 : HISTORY == 3 ? 4 :
      HISTORY == 6 ? 5 : HISTORY == 7 ? 1 : 2;
  localparam int unsigned LineCount = WAYS + 12;
  localparam int unsigned LineBits = $clog2(LineCount);
  `FROST_COHERENCE_TYPES(AddrWidth)
  // Controller observation values follow phase_t and operation_t in the L1D.
  localparam logic [3:0] PhaseLookupWait = 2, PhaseFreeze = 4;
  localparam logic [3:0] OpGrant = 2, OpLookahead = 8, OpTwin = 9;
  // Check installations where the L1D's array takes its update (the array's
  // update_fire): in Update, or on the Freeze edge when a full store's grant
  // or twin replaces a dirty victim while no read is live.
  wire array_write = cluster.hart.array.i_update_valid && cluster.hart.array.o_update_ready;
  // Under the one-way, 512-byte home's L2 set hash (bits 9, 10, 11 XOR into
  // 8, 7, 6; bits 9-12 into 8-5 for 32-byte lines), keep Warm's sets apart
  // from Head, Spacer and Pair, keep Pair at Head + 128 in one 4 KiB page, and
  // fold Spacer onto Head's set with XOR 0x480 (0x840 for the alternate sets).
  localparam logic [31:0] Warm   = 32'h80000000;

`ifdef GRANT_ALTERNATE_SETS
  localparam logic [31:0] Head = 32'h80002140;
  localparam logic [31:0] Spacer = Head ^ 32'h840;
  localparam logic [31:0] Pair = Head + 128;
`else
  localparam logic [31:0] Head   = 32'h80002040;
  localparam logic [31:0] Spacer = 32'h800024c0;
  localparam logic [31:0] Pair   = 32'h800020c0;
`endif
  logic past_q = 0;
  wire  rst = !past_q;
  // Capture arbitrary primary inputs on reset so choices stay fixed in every frontend.
  logic [7:0] warm_choice, pair_choice;
  logic [1:0] word_choice;
  wire [7:0] warm_value = COVER_MODE ? 8'h35 : rst ? i_warm_choice : warm_choice;
  wire [7:0] pair_value = COVER_MODE ? 8'ha6 : rst ? i_pair_choice : pair_choice;
  wire  [  1:0] watch_word = COVER_MODE ? (FourWaySC ? 2'd2 : 2'd0) :
      rst ? i_word_choice : word_choice;
  logic [511:0] pair_reference_q;
  logic [9:0] cycle_q;
  logic [2:0] stage_q, warm_sent_q;
  logic [3:0] stores_sent_q;
  wire write_more = HISTORY == 0 && stage_q == 1 && stores_sent_q < 10;
  wire next_same = HISTORY == 0 && stage_q == 1 && stores_sent_q >= 3 && stores_sent_q < 10 &&
      stores_sent_q != 6;
  logic [3:0] reads_sent_q, reads_received_q;
  logic [7:0] write_mask;
  logic write_zero;
  logic [63:0] write_data;
  logic [31:0] address;
  logic read_valid;
  logic [2:0] read_id;
  logic ready, ready_q, pending, done, fatal;
  logic sc_ready, sc_result, sc_success, sc_error, sc_done;
  logic [2:0] dma_phase_q;
  logic sc_seen_q, absorbed_q, withdrawn_q, dma_returned_q, sc_written_q;
  logic held_offer_seen_q, checked_sc_q, peer_read_q;
  wire sc_history_complete = dma_returned_q && dma_phase_q == 6 && sc_seen_q && sc_written_q &&
      absorbed_q && held_offer_seen_q && (LINK_STAGES == 0 || withdrawn_q) &&
      (!FourWaySC || (checked_sc_q && peer_read_q));
  logic [1:0] held_offer_pending_q;
  coh_w_t outgoing_write;
  assign outgoing_write = cluster.hart.o_w;
  coh_d_t dma_request;
  coh_g_t dma_grant;
  coh_c_t dma_completion_q;
  logic dma_ready, dma_g_valid, dma_c_ready, dma_u_valid;
  wire sc_offer = HISTORY == 7 && stage_q == 5 && !sc_seen_q && sc_ready;
  wire atomic_commit = HISTORY == 7 && cluster.hart.atomic_q &&
      cluster.hart.atomic_sc_q && cluster.hart.atomic_granted_q;
  wire sc_write = atomic_commit && cluster.hart.sc_committed_q &&
      !cluster.hart.atomic_written_q && !cluster.hart.atomic_write_q;
  always_comb begin
    dma_request = '0;
    dma_request.q = {2'd2, 2'd3, 4'd0, 1'b0};
    dma_request.opcode = coherence_pkg::DMARead;
    dma_request.addr = Pair;
    dma_request.size = 5;
  end
  logic atomic_written_seen_q;
  wire amo_write = HISTORY == 8 && READ_KIND == 2 && reads_received_q == 1 &&
      cluster.hart.atomic_q && cluster.hart.atomic_granted_q &&
      !cluster.hart.atomic_written_q && !cluster.hart.atomic_write_q;
  wire [31:0] watched_address = Pair + 32'(watch_word * 8);
  wire [31:0] sc_address = FourWaySC ? watched_address : Pair;
  wire atomic_write = sc_write || amo_write;
  logic read_response, read_error;
  logic [2:0] response_read_id;
  logic [63:0] read_data;
  logic [7:0] live_stores;
  logic [1:0] held_puts;
  logic load_grant;
  logic pair_borrowed_q, dirty_upper_q, upper_completed_q;
  logic upper_requested_q, zero_fallback_q;
  logic zero_arrived_q, prefetch_refused_q;
  logic prefetch_requested_q, demand_attached_q;
  logic [2:0] prefetch_ep_q;
  logic cmo_valid, cmo_ready, cmo_done, line_valid, line_ready, line_response, line_error;
  logic [  1:0] cmo_kind;
  logic [255:0] line_data;
  logic snapshot_q, downgraded_q, invalidated_q;
  logic wb_seen_q, wb_overlap_q, wb_released_q;
  logic same_wb;
  logic pending_seen_q, pending_hint_q;
  always_comb begin
    same_wb = 0;
    for (int slot = 0; slot < 2; slot++)
    same_wb |= cluster.hart.wb_live[slot] && cluster.hart.wb_addr[slot] == Pair + 32;
  end
  logic [1:0] installed_q;
  logic claim_q, scalar_seen_q;
  logic [26:0] last_write_sector_q;
  wire hold_grant = HISTORY == 0 ? stage_q == 1 && !pair_borrowed_q :
      HISTORY == 1 ? !zero_fallback_q :
      HISTORY == 3 && prefetch_requested_q && !demand_attached_q;
  // Use the prior store credit to present the zero on the hint-selection edge.
  // Current readiness includes this write's buffer push and cannot feed the driver.
  wire arrival_offer = HISTORY == 2 && !zero_arrived_q && ready_q &&
      cluster.hart.phase_q == 0 && cluster.hart.idle_phase_rest == 2 &&
      cluster.hart.operation_next == 7 && cluster.hart.hint_addr_q == Pair + 32 &&
      cluster.hart.hint_known_q && cluster.hart.hint_absent_q;
  wire [7:0] cpu_write_mask = atomic_write || arrival_offer ? 8'hff : write_mask;
  wire cpu_write_zero = arrival_offer || write_zero;
  wire [63:0] cpu_write_data = atomic_write ? data_word(
      HISTORY == 7 ? warm_value ^ 8'ha5 : warm_value
  ) : arrival_offer ? 64'd0 : write_data;
  wire [31:0] cpu_address = atomic_write ? (HISTORY == 7 ? sc_address : watched_address) :
      arrival_offer ? Pair : address;
  wire [31:0] training_response_address =
      (reads_received_q < 3 ? Head + 32'(reads_received_q * 32) : Pair + 32) +
      32'(watch_word * 8);
  logic [63:0] expected_response;
  always_comb begin
    expected_response = 0;
    case (HISTORY)
      0: begin
        if (reads_received_q < 2)
          expected_response = pair_reference_q[64*(int'(reads_received_q)*4+int'(watch_word))+:64];
        else if (watch_word == 0)
          expected_response = data_word(warm_value ^ 8'((reads_received_q - 2) * 29));
      end
      1: if (reads_received_q == 0) expected_response = data_word(pair_word(4 + int'(watch_word)));
      2, 3, 6:
      if (reads_received_q < 3 || HISTORY == 3)
        expected_response = data_word(
          pair_value ^ 8'((line_index(
            training_response_address) * 8 + int'(training_response_address[5:3])) * 17)
        );
      7: if (FourWaySC || watch_word == 0) expected_response = data_word(warm_value ^ 8'ha5);
      8:
      expected_response = READ_KIND == 2 && reads_received_q == 1 ? data_word(warm_value) :
          data_word(pair_word(int'(watch_word)));
      4: if (watch_word == 0) expected_response = data_word(warm_value);
      5: if (reads_received_q == 1 && watch_word == 0) expected_response = data_word(warm_value);
      default: begin
      end
    endcase
  end
  function automatic logic [7:0] pair_word(input integer word_index);
    return pair_value ^ 8'(word_index * 17);
  endfunction
  function automatic logic [63:0] data_word(input logic [7:0] base);
    logic [63:0] result;
    for (int lane = 0; lane < 8; lane++) result[8*lane+:8] = base ^ 8'(lane * 17);
    return result;
  endfunction
  function automatic logic [255:0] atomic_image(input logic after_write);
    logic [255:0] result;
    for (int word_i = 0; word_i < 4; word_i++)
    result[64*word_i+:64] =
        data_word(after_write && word_i == int'(watch_word) ? warm_value : pair_word(word_i));
    return result;
  endfunction
  // Dirty word zero changes after the DMA snapshot. Give the other three
  // words distinct backing data so a misplaced SC or lost recall is visible.
  wire  [255:0] sc_recalled = FourWaySC ? atomic_image(1'b0) : {192'd0, data_word(pair_value)};
  wire  [255:0] sc_snapshot = {sc_recalled[255:64], data_word(warm_value)};
  logic [255:0] sc_installed;
  always_comb begin
    sc_installed = sc_recalled;
    sc_installed[64*sc_address[4:3]+:64] = data_word(warm_value ^ 8'ha5);
  end
  function automatic integer line_index(input logic [31:0] addr);
    integer result;
    result = -1;
    for (int n = 0; n < WAYS; n++) if (addr[31:6] == (Warm + 32'(n * 128)) >> 6) result = n;
    if (addr[31:6] == Head[31:6]) result = WAYS;
    if (addr[31:6] == Spacer[31:6]) result = WAYS + 1;
    for (int n = 0; n <= 8; n++) if (addr[31:6] == (Pair + 32'(n * 64)) >> 6) result = WAYS + 2 + n;
    if (addr[31:6] == (Head + 64) >> 6) result = WAYS + 11;
    return result;
  endfunction

`ifdef GRANT_TIMING
`include "grant_timing.svh"
`endif
  always_ff @(posedge i_clk) begin
    past_q  <= 1;
    ready_q <= ready && !rst;
    if (rst) begin
      warm_choice <= i_warm_choice;
      pair_choice <= i_pair_choice;
      word_choice <= i_word_choice;
      pair_reference_q <= 0;
      dma_phase_q <= 0;
      dma_completion_q <= '0;
      sc_seen_q <= 0;
      absorbed_q <= 0;
      withdrawn_q <= 0;
      dma_returned_q <= 0;
      sc_written_q <= 0;
      held_offer_seen_q <= 0;
      checked_sc_q <= 0;
      peer_read_q <= 0;
      held_offer_pending_q <= 0;
      atomic_written_seen_q <= 0;
      cycle_q <= 0;
      stage_q <= 0;
      warm_sent_q <= 0;
      stores_sent_q <= 0;
      reads_sent_q <= 0;
      reads_received_q <= 0;
      write_mask <= 0;
      write_zero <= 0;
      write_data <= 0;
      address <= 0;
      read_valid <= 0;
      read_id <= 0;
      pair_borrowed_q <= 0;
      upper_requested_q <= 0;
      zero_fallback_q <= 0;
      zero_arrived_q <= 0;
      prefetch_refused_q <= 0;
      prefetch_requested_q <= 0;
      demand_attached_q <= 0;
      prefetch_ep_q <= 0;
      cmo_valid <= 0;
      cmo_kind <= 0;
      line_valid <= 0;
      snapshot_q <= 0;
      downgraded_q <= 0;
      invalidated_q <= 0;
      pending_seen_q <= 0;
      pending_hint_q <= 0;
      wb_seen_q <= 0;
      wb_overlap_q <= 0;
      wb_released_q <= 0;
      dirty_upper_q <= 0;
      upper_completed_q <= 0;
      installed_q <= 0;
      claim_q <= 0;
      scalar_seen_q <= 0;
      last_write_sector_q <= 0;
    end else begin
      if (!(&cycle_q)) cycle_q <= cycle_q + 1'b1;
      write_mask <= 0;
      write_zero <= 0;
      read_valid <= 0;
      cmo_valid  <= 0;
      line_valid <= 0;
      if (!$past(rst))
        p_history_choices_stable : assert ($stable({warm_choice, pair_choice, word_choice}));
      if (HISTORY == 0 && |cpu_write_mask && cpu_address[31:6] == Pair[31:6])
        for (int lane = 0; lane < 8; lane++)
        if (cpu_write_mask[lane])
          pair_reference_q[8*(int'(cpu_address[5:0])+lane)+:8] <= cpu_write_data[8*lane+:8];
      if (|cpu_write_mask && !atomic_write)
        p_history_store_credit :
        assert (cluster.hart.active && $past(
            ready
        ) && !cluster.hart.atomic_q && !cluster.hart.amo_waiting);
      if (read_valid)
        p_history_read_credit :
        assert (!cluster.hart.rd_valid_q[read_id] &&
            (
`ifdef GRANT_TIMING
             !raw_response ||
`else
             !read_response ||
`endif
             response_read_id != read_id));
      claim_q <= next_same;
      if (next_same) p_history_claim_scalar : assert (|write_mask || scalar_seen_q);
      if (|write_mask) begin
        scalar_seen_q <= 1;
        if (claim_q) p_history_claim_sector : assert (address[31:5] == last_write_sector_q);
        last_write_sector_q <= address[31:5];
      end
      if (HISTORY == 7) begin
        if (cluster.hart.o_w_valid && outgoing_write.addr == Pair) begin
          held_offer_pending_q[outgoing_write.put_id] <= !cluster.hart.i_w_ready;
          if (!cluster.hart.i_w_ready) held_offer_seen_q <= 1;
        end
        if (atomic_write)
          p_history_sc_write_credit :
          assert (cluster.hart.atomic_q && cluster.hart.atomic_sc_q &&
              cluster.hart.atomic_granted_q && cluster.hart.sc_committed_q);
        case (dma_phase_q)
          1: if (dma_ready) dma_phase_q <= 2;
          2:
          if (dma_g_valid) begin
            p_history_dma_snapshot_bytes :
            assert (!dma_grant.error && dma_grant.data == sc_snapshot);
            dma_returned_q <= 1;
            dma_completion_q <= '0;
            dma_completion_q.q <= dma_grant.q;
            dma_completion_q.tid <= dma_grant.tid;
            dma_completion_q.addr <= dma_grant.addr;
            dma_completion_q.status <= coherence_pkg::Consumed;
            dma_phase_q <= 3;
          end
          // The snapshot hands off sector order at its result but still blocks
          // W until Release. Hold Done until the SC probe reaches the hart so
          // a queued SC cannot lose the dirty offer to an ordinary writeback.
          3: if (sc_seen_q && cluster.hart.i_p_valid && cluster.hart.o_p_ready) dma_phase_q <= 4;
          4: if (dma_c_ready) dma_phase_q <= 5;
          5: if (dma_u_valid) dma_phase_q <= 6;
          default: begin
          end
        endcase
        case (stage_q)
          0:
          if (ready && cycle_q >= 8) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Pair;
            stage_q <= 1;
          end
          1:
          if (installed_q[0] && ready && !pending && !(|live_stores)) begin
            dma_phase_q <= 1;
            stage_q <= 2;
          end
          2:
          if (dma_returned_q && ready) begin
            write_mask <= '1;
            write_data <= data_word(pair_value);
            address <= Pair;
            stage_q <= 3;
          end
          3:
          if (write_mask == 0 && ready && !pending && !(|live_stores)) begin
            write_mask <= '1;
            // Fill the three other ways, then hit each one. All four NRU
            // bits are set, so Spacer must evict the first way (Pair).
            if (FourWaySC && warm_sent_q < 6) begin
              address <= Warm + 32'((warm_sent_q % 3) * 128);
              write_data <= data_word(warm_value ^ 8'(warm_sent_q * 29));
              warm_sent_q <= warm_sent_q + 1'b1;
            end else begin
              write_data <= data_word(warm_value ^ 8'h55);
              address <= Spacer;
              stage_q <= 4;
            end
          end
          4: if (write_mask == 0 && !pending && !(|live_stores)) stage_q <= 5;
          5: if (sc_offer) sc_seen_q <= 1;
          6:
          if (FourWaySC && reads_received_q == 1 && line_ready) begin
            line_valid <= 1;
            stage_q <= 7;
          end
          default: begin
          end
        endcase
        if (sc_result) p_history_sc_success : assert (sc_success && !sc_error);
        if (FourWaySC && sc_result) begin
          p_history_sc_checked :
          assert (!checked_sc_q && cluster.hart.sc_checked_q && cluster.hart.sc_home_q &&
              cluster.hart.atomic_addr_q == sc_address && withdrawn_q);
          checked_sc_q <= 1;
        end
        if (FourWaySC && line_response) begin
          p_history_sc_peer_bytes :
          assert (stage_q == 7 && !peer_read_q && !line_error && line_data == sc_installed);
          peer_read_q <= 1;
        end
        if (cluster.hart.active && cluster.hart.phase_q == 7 && cluster.hart.absorb_go) begin
          if (FourWaySC)
            p_history_sc_absorbed_bytes :
            assert (cluster.hart.o_w_valid && !cluster.hart.i_w_ready && held_offer_seen_q &&
                outgoing_write.put_id == cluster.hart.probe_put_q && outgoing_write.addr == Pair &&
                outgoing_write.data == sc_recalled);
          absorbed_q <= 1;
        end
        if (LINK_STAGES != 0 && cluster.hart.active && cluster.hart.wb_selected_q &&
            cluster.hart.wb_valid[cluster.hart.wb_select_q] &&
            held_offer_pending_q[cluster.hart.wb_select_q] &&
            cluster.hart.wb_absorbed[cluster.hart.wb_select_q] && !cluster.hart.o_w_valid)
          withdrawn_q <= 1;
        if (array_write && cluster.hart.update_addr_q == Pair) begin
          if (cluster.hart.operation_q == OpGrant) begin
            p_history_sc_grant_bytes :
            assert (cluster.hart.update_mask_q == '1 &&
                cluster.hart.state_q == coherence_pkg::Modified &&
                cluster.hart.image_q == (sc_seen_q ? sc_recalled : sc_snapshot));
            installed_q[sc_seen_q ? 1 : 0] <= 1;
          end
          if (cluster.hart.operation_q == 5) begin
            p_history_sc_install_bytes :
            assert (cluster.hart.state_q == coherence_pkg::Modified &&
                cluster.hart.image_q == sc_installed);
            sc_written_q <= 1;
          end
        end
        if (sc_done) begin
          read_valid <= 1;
          read_id <= 0;
          address <= Pair + 32'(watch_word * 8);
          reads_sent_q <= 1;
          stage_q <= 6;
        end
      end else if (HISTORY == 8) begin
        if (atomic_write)
          p_history_amo_write_credit :
          assert (cluster.hart.atomic_q && !cluster.hart.atomic_sc_q &&
              cluster.hart.atomic_granted_q && cluster.hart.atomic_addr_q == watched_address);
        if (stage_q == 0 && cycle_q >= 8) begin
          read_valid <= 1;
          read_id <= 0;
          address <= watched_address;
          reads_sent_q <= 1;
          stage_q <= 1;
        end
        if (stage_q == 1 && reads_received_q == 1 && installed_q[0] &&
            (READ_KIND == 1 || (atomic_written_seen_q && !cluster.hart.atomic_q))) begin
          read_valid <= 1;
          read_id <= 1;
          address <= watched_address;
          reads_sent_q <= 2;
          stage_q <= 2;
        end
        if (array_write && cluster.hart.update_addr_q == Pair) begin
          if (cluster.hart.operation_q == OpGrant) begin
            p_history_atomic_grant_state :
            assert (cluster.hart.state_q ==
                (READ_KIND == 2 ? coherence_pkg::Modified : coherence_pkg::Shared));
            p_history_atomic_grant_mask : assert (cluster.hart.update_mask_q == '1);
            p_history_atomic_grant_bytes : assert (cluster.hart.image_q == atomic_image(1'b0));
            installed_q[0] <= 1;
            if (READ_KIND == 1) installed_q[1] <= 1;
          end
          if (cluster.hart.operation_q == 5) begin
            p_history_atomic_write_state : assert (cluster.hart.state_q == coherence_pkg::Modified);
            p_history_atomic_write_bytes : assert (cluster.hart.image_q == atomic_image(1'b1));
            atomic_written_seen_q <= 1;
            installed_q[1] <= 1;
          end
        end
        if (stage_q == 2) p_history_atomic_readback_local : assert (!(|cluster.hart.ep_accept));
      end else if (HISTORY == 0) begin
        if (stage_q == 0 && ready && !pending && !(|live_stores) &&
          write_mask == 0 && cycle_q >= 8) begin
          if (warm_sent_q < WAYS) begin
            write_mask <= '1;
            write_data <= data_word(warm_value ^ 8'(warm_sent_q * 29));
            address <= Warm + 32'(warm_sent_q * 128) + 32;
            warm_sent_q <= warm_sent_q + 1'b1;
          end else stage_q <= 1;
        end
        if (stage_q == 1 && ready && write_mask == 0 && stores_sent_q < 10) begin
          write_mask <= '1;
          address <= stores_sent_q == 0 ? Head : stores_sent_q == 1 ? Spacer :
            Pair + 32'((stores_sent_q - 2) * 8);
          write_data <= data_word(
              stores_sent_q < 2 ? warm_value : pair_word(int'(stores_sent_q) - 2)
          );
          stores_sent_q <= stores_sent_q + 1'b1;
        end
        if (stage_q == 1 && stores_sent_q == 10 && write_mask == 0 && !pending && !(|live_stores))
          stage_q <= 2;
        if (stage_q == 2 && reads_sent_q < ReadCount &&
            reads_received_q == reads_sent_q && !read_valid) begin
          read_valid <= 1;
          read_id <= 3'(reads_sent_q);
          address <= (reads_sent_q < 2 ? Pair + 32'(reads_sent_q * 32) :
            Warm + 32'((reads_sent_q - 2) * 128) + 32) + 32'(watch_word * 8);
          reads_sent_q <= reads_sent_q + 1'b1;
        end
      end else if (HISTORY == 1) begin
        // The upper-sector load owns an endpoint before the zero arrives.
        // Hold its grant until the lower record chooses a sector request.
        if (stage_q == 0 && ready && cycle_q >= 8) begin
          read_valid <= 1;
          read_id <= 0;
          address <= Pair + 32 + 32'(watch_word * 8);
          reads_sent_q <= 1;
          stage_q <= 1;
        end
        if (stage_q == 1 && upper_requested_q && ready) begin
          write_mask <= '1;
          write_zero <= 1;
          write_data <= 0;
          address <= Pair;
          stores_sent_q <= 1;
          stage_q <= 2;
        end
        if (stage_q == 2 && zero_fallback_q && !pending && !(|live_stores) && reads_received_q == 1)
          stage_q <= 3;
        if (stage_q == 3 && reads_sent_q < ReadCount &&
            reads_received_q == reads_sent_q && !read_valid) begin
          read_valid <= 1;
          read_id <= 3'(reads_sent_q);
          address <= Pair + 32'((reads_sent_q - 1) * 32) + 32'(watch_word * 8);
          reads_sent_q <= reads_sent_q + 1'b1;
        end
        // An isolated load miss sends its request from LookupWait.
        if (cluster.hart.active && (cluster.hart.phase_q == 3 || cluster.hart.direct_get) &&
            cluster.hart.operation_q == 0 && |cluster.hart.ep_accept &&
            cluster.hart.acquisition.addr[31:5] == (Pair + 32) >> 5)
          upper_requested_q <= 1;
        if (cluster.hart.store_acquire && cluster.hart.acquisition.addr == Pair) begin
          p_history_zero_waits_for_upper : assert (upper_requested_q);
          p_history_zero_fallback :
          assert (cluster.hart.acquisition.opcode ==
              (LINE_BYTES == 64 ? coherence_pkg::GetM : coherence_pkg::GetMZero));
          zero_fallback_q <= 1;
        end
      end else if (HISTORY == 6) begin
        case (stage_q)
          0:
          if (ready && cycle_q >= 8) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Warm;
            stage_q <= 1;
          end
          1:
          if (ready && write_mask == 0) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Pair + 128;
            stage_q <= 2;
          end
          2:
          if (ready && write_mask == 0) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Pair + 192;
            stage_q <= 3;
          end
          3:
          if (ready && write_mask == 0) begin
            write_mask <= '1;
            write_zero <= 1;
            write_data <= 0;
            address <= Pair;
            stage_q <= 4;
          end
          4: begin
            if (cluster.hart.store_twin_pending && cluster.hart.store_twin_addr == Pair + 32)
              pending_seen_q <= 1;
            if (pending_seen_q && reads_sent_q < 3 && reads_received_q == reads_sent_q &&
                !read_valid) begin
              read_valid <= 1;
              read_id <= 3'(reads_sent_q);
              address <= Head + 32'(reads_sent_q * 32) + 32'(watch_word * 8);
              reads_sent_q <= reads_sent_q + 1'b1;
            end
            if (cluster.hart.store_twin_pending && cluster.hart.hint_valid_q &&
                cluster.hart.hint_addr_q == Pair + 32) begin
              p_history_pending_conflict : assert (cluster.hart.hint_conflict);
              pending_hint_q <= 1;
            end
            if (pending_hint_q && !pending && !(|live_stores) && reads_received_q == 3)
              stage_q <= 5;
          end
          5:
          if (reads_sent_q < ReadCount && reads_received_q == reads_sent_q && !read_valid) begin
            read_valid <= 1;
            read_id <= 3'(reads_sent_q);
            address <= Pair + 32'((reads_sent_q - 3) * 32) + 32'(watch_word * 8);
            reads_sent_q <= reads_sent_q + 1'b1;
          end
          default: begin
          end
        endcase
        if (cluster.hart.store_twin_pending && |cluster.hart.ep_accept)
          p_history_pending_exclusion : assert (cluster.hart.acquisition.addr[31:6] != Pair[31:6]);
      end else if (HISTORY == 5) begin
        case (stage_q)
          0:
          if (ready && cycle_q >= 8) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Pair + 32;
            stage_q <= 1;
          end
          1:
          if (installed_q[0] && ready && !pending && !(|live_stores)) begin
            write_mask <= '1;
            write_data <= data_word(warm_value ^ 8'h55);
            address <= Spacer + 32;
            stage_q <= 2;
          end
          2:
          if (same_wb && write_mask == 0 && !pending && !(|live_stores)) begin
            wb_seen_q <= 1;
            read_valid <= 1;
            read_id <= 1;
            address <= Pair + 32 + 32'(watch_word * 8);
            reads_sent_q <= 1;
            stage_q <= 3;
          end
          3:
          if (!read_valid) begin
            read_valid <= 1;
            read_id <= 0;
            address <= Head + 32'(watch_word * 8);
            reads_sent_q <= 2;
            stage_q <= 4;
          end
          default: begin
          end
        endcase
        if (same_wb && |cluster.hart.ep_accept) begin
          p_history_writeback_exclusion :
          assert (cluster.hart.acquisition.addr[31:5] != (Pair + 32) >> 5);
          if (cluster.hart.acquisition.addr == Head) wb_overlap_q <= 1;
        end
        if (read_response && response_read_id == 0) begin
          p_history_writeback_overlap : assert (same_wb && wb_overlap_q);
          wb_released_q <= 1;
        end
      end else if (HISTORY == 4) begin
        case (stage_q)
          0:
          if (ready && cycle_q >= 8) begin
            write_mask <= '1;
            write_data <= data_word(warm_value);
            address <= Pair;
            stores_sent_q <= 1;
            stage_q <= 1;
          end
          1:
          if (installed_q[0] && write_mask == 0 && !pending && !(|live_stores) && line_ready) begin
            line_valid <= 1;
            stage_q <= 2;
          end
          2:
          if (line_response) begin
            p_history_snapshot_bytes :
            assert (!line_error && line_data == {192'd0, data_word(warm_value)});
            snapshot_q <= 1;
            read_valid <= 1;
            read_id <= 0;
            address <= Pair + 32'(watch_word * 8);
            reads_sent_q <= 1;
            stage_q <= 3;
          end
          3:
          if (reads_received_q == 1 && cmo_ready) begin
            cmo_valid <= 1;
            cmo_kind  <= 1;
            stage_q   <= 4;
          end
          4:
          if (cmo_done && cmo_ready) begin
            cmo_valid <= 1;
            cmo_kind  <= 2;
            stage_q   <= 5;
          end
          5:
          if (cmo_done) begin
            read_valid <= 1;
            read_id <= 1;
            address <= Pair + 32'(watch_word * 8);
            reads_sent_q <= 2;
            stage_q <= 6;
          end
          default: begin
          end
        endcase
        if (snapshot_q && stage_q <= 3)
          p_history_snapshot_exclusion : assert (!(|cluster.hart.ep_accept));
        if (cluster.hart.active && cluster.hart.phase_q == PhaseLookupWait &&
            cluster.hart.array_valid && cluster.hart.operation_q == 3 &&
            cluster.hart.lookup_addr_q == Pair && cluster.hart.array_hit) begin
          case (cluster.hart.probe_q.opcode)
            coherence_pkg::ProbeSnapshot:
            p_history_snapshot_retains_modified :
            assert (cluster.hart.array_state == coherence_pkg::Modified &&
                  cluster.hart.probe_state == coherence_pkg::Modified);
            coherence_pkg::ProbeRead: begin
`ifdef GRANT_TIMING
              c38_down: cover (last38 && cluster.hart.array_state == coherence_pkg::Modified);
              if (ProbeRace && CleanRace == 1'b1)
                for (int skew = 0; skew < 3; skew++)
                  cover (last38 && order38[skew]);
`endif
              p_history_downgrade : assert (cluster.hart.probe_state == coherence_pkg::Shared);
              downgraded_q <= 1;
            end
            coherence_pkg::ProbeInvalidate: begin
`ifdef GRANT_TIMING
              c38_inv:  cover (last38 && cluster.hart.array_state == coherence_pkg::Shared);
              if (ProbeRace && CleanRace == 1'b0)
                for (int skew = 0; skew < 3; skew++)
                  cover (last38 && order38[skew]);
`endif
              p_history_invalidate : assert (cluster.hart.probe_state == coherence_pkg::Invalid);
              invalidated_q <= 1;
            end
            default: begin
            end
          endcase
        end
      end else begin
        if (stage_q == 0 && cycle_q >= 8 && reads_sent_q < 3 &&
            reads_received_q == reads_sent_q && !read_valid) begin
          read_valid <= 1;
          read_id <= 3'(reads_sent_q);
          address <= Head + 32'(reads_sent_q * 32) + 32'(watch_word * 8);
          reads_sent_q <= reads_sent_q + 1'b1;
        end
        if (HISTORY == 2 && arrival_offer) begin
          p_history_arrival_idle : assert (!read_valid && write_mask == 0);
          zero_arrived_q <= 1;
          stage_q <= 1;
        end
        if (HISTORY == 2 && zero_arrived_q && !prefetch_refused_q && cluster.hart.phase_q == 3 &&
            cluster.hart.operation_q == 7 && cluster.hart.lookup_addr_q == Pair + 32) begin
          p_history_arrival_refusal :
          assert (!cluster.hart.prefetch_acquire_ok && cluster.hart.ep_request_valid == 0);
          prefetch_refused_q <= 1;
        end
        if (HISTORY == 2 && stage_q == 1 && prefetch_refused_q && !pending && !(|live_stores) &&
            reads_received_q == 3)
          stage_q <= 2;
        if (HISTORY == 2 && stage_q == 2 && reads_sent_q < ReadCount &&
            reads_received_q == reads_sent_q && !read_valid) begin
          read_valid <= 1;
          read_id <= 3'(reads_sent_q);
          address <= Pair + 32'((reads_sent_q - 3) * 32) + 32'(watch_word * 8);
          reads_sent_q <= reads_sent_q + 1'b1;
        end
        if (HISTORY == 3) begin
          if (cluster.hart.active && cluster.hart.phase_q == 3 &&
              cluster.hart.operation_q == 7 && |cluster.hart.ep_accept &&
              cluster.hart.acquisition.addr == Pair + 32) begin
            prefetch_requested_q <= 1;
            for (int ep = 1; ep < 8; ep++) if (cluster.hart.ep_accept[ep]) prefetch_ep_q <= 3'(ep);
          end
          if (stage_q == 0 && prefetch_requested_q && reads_received_q == 3 && !read_valid) begin
            read_valid <= 1;
            read_id <= 3;
            address <= Pair + 32 + 32'(watch_word * 8);
            reads_sent_q <= 4;
            stage_q <= 1;
          end
          if (cluster.hart.rd_valid_q[3] && cluster.hart.rd_wait_q[3] &&
              cluster.hart.rd_wait_ep_q[3] == prefetch_ep_q)
            demand_attached_q <= 1;
        end
      end
      if (read_response) begin
`ifdef GRANT_TIMING
        if (HISTORY == 0 || HISTORY == 1 || HISTORY == 4)
          c38_id0: cover (last38 && response_read_id == 0);
        if (HISTORY == 0 || HISTORY == 1 || HISTORY == 4)
          c38_id1: cover (last38 && response_read_id == 1);
        if (HISTORY == 1) c38_id2: cover (last38 && response_read_id == 2);
        if (HISTORY == 2 || HISTORY == 3 || HISTORY == 6)
          c38_id3: cover (last38 && response_read_id == 3);
        if (HISTORY == 2 || HISTORY == 6)
          c38_id4: cover (last38 && response_read_id == 4);
`endif
        p_history_response_owner :
        assert ((HISTORY == 0 ? stage_q == 2 :
            HISTORY == 1 ? (stage_q == 2 || stage_q == 3) :
            HISTORY == 4 ? (stage_q == 3 || stage_q == 6) :
            HISTORY == 5 ? stage_q == 4 : HISTORY == 7 ? stage_q == 6 :
            HISTORY == 6 ? (stage_q == 4 || stage_q == 5) : stage_q <= 2) &&
            reads_received_q < reads_sent_q &&
            response_read_id == 3'(reads_received_q));
        p_history_response_bytes : assert (!read_error && read_data == expected_response);
        reads_received_q <= reads_received_q + 1'b1;
      end
      if (cluster.hart.store_acquire && cluster.hart.operation_q == OpLookahead &&
          cluster.hart.acquisition.opcode == coherence_pkg::GetMZero &&
          cluster.hart.acquisition.addr == Pair)
        pair_borrowed_q <= 1;
      if (cluster.hart.active && cluster.hart.phase_q == PhaseFreeze &&
          cluster.hart.update_addr_q == Pair + 32 &&
          (LINE_BYTES == 64 ?
           (cluster.hart.operation_q == OpTwin && cluster.hart.twin_ep_q != 0) :
           cluster.hart.operation_q == OpGrant))
        dirty_upper_q <= 1;
      if (cluster.hart.store_pop && cluster.hart.pending_addr_q == Pair + 32 &&
          (LINE_BYTES == 64 ?
           (cluster.hart.operation_q == OpTwin && cluster.hart.twin_ep_q != 0) :
           cluster.hart.operation_q == OpGrant))
        upper_completed_q <= 1;
      if (array_write && cluster.hart.update_addr_q[31:6] == Pair[31:6]) begin
        if (HISTORY == 5 && cluster.hart.operation_q == OpGrant &&
            cluster.hart.update_addr_q == Pair + 32) begin
          p_history_writeback_install_state :
          assert (cluster.hart.state_q == (cluster.hart.selected_grant_store ?
              coherence_pkg::Modified : coherence_pkg::Shared));
          p_history_writeback_install_bytes :
          assert (cluster.hart.update_mask_q == '1 && cluster.hart.image_q == {192'd0, data_word(
              warm_value
          )});
          installed_q[cluster.hart.selected_grant_store ? 0 : 1] <= 1;
        end
        if (HISTORY == 4 && cluster.hart.operation_q == OpGrant &&
            cluster.hart.update_addr_q == Pair) begin
          p_history_probe_install_state :
          assert (cluster.hart.state_q == (stage_q < 5 ?
              coherence_pkg::Modified : coherence_pkg::Shared));
          p_history_probe_install_bytes :
          assert (cluster.hart.update_mask_q == '1 && cluster.hart.image_q == {192'd0, data_word(
              warm_value
          )});
          installed_q[stage_q < 5 ? 0 : 1] <= 1;
        end
        if ((HISTORY == 1 || HISTORY == 2 || HISTORY == 6) && (cluster.hart.operation_q == OpTwin ||
            (cluster.hart.operation_q == OpGrant && cluster.hart.selected_grant_store))) begin
`ifdef GRANT_TIMING
`ifdef GRANT_PENDING_FREEZE
          // A full lower-sector replacement can write on the victim freeze
          // edge. The original history still asks for the later Update edge.
          c38_zero_lo_freeze: cover (last38 && !upper38 && freeze38 &&
              cluster.hart.operation_q == OpGrant);
`else
          c38_zero_lo: cover (last38 && upper38 == 0 && normal38 &&
              cluster.hart.operation_q == OpGrant);
`endif
          if (ProbeRace)
            for (int skew = 0; skew < 3; skew++)
              cover (last38 && upper38 == 0 && normal38 && cluster.hart.operation_q == OpGrant &&
                  order38[skew] && written_ep == ep38);
          if (HISTORY == 1) begin
            c38_zero_upper: cover (last38 && upper38 == 1 && normal38 &&
                cluster.hart.operation_q == OpGrant);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 1 && normal38 && cluster.hart.operation_q == OpGrant &&
                    order38[skew] && written_ep == ep38);
          end
          if (HISTORY != 1) begin
            c38_zero_twin: cover (last38 && upper38 == 1 && normal38 &&
                cluster.hart.operation_q == OpTwin);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 1 && normal38 && cluster.hart.operation_q == OpTwin &&
                    order38[skew] && written_ep == ep38);
          end
`endif
          p_history_zero_state : assert (cluster.hart.state_q == coherence_pkg::Modified);
          p_history_zero_bytes :
          assert (cluster.hart.image_q == 0 && cluster.hart.update_mask_q == '1);
          installed_q[cluster.hart.update_addr_q[5]] <= 1;
        end
        if (HISTORY == 3 && cluster.hart.operation_q == OpGrant &&
            cluster.hart.grant_ep_q == prefetch_ep_q &&
            cluster.hart.update_addr_q == Pair + 32) begin
`ifdef GRANT_TIMING
          c38_attach: cover (last38 && normal38 && cluster.hart.grant_prefetch_q &&
              demand_attached_q);
          if (ProbeRace)
            for (int skew = 0; skew < 3; skew++)
              cover (last38 && order38[skew] && cluster.hart.grant_ep_q == ep38);
`endif
          p_history_attached_state :
          assert (demand_attached_q && cluster.hart.state_q == coherence_pkg::Shared);
          p_history_attached_mask : assert (cluster.hart.update_mask_q == '1);
          for (int word_i = 0; word_i < 4; word_i++)
          assert (cluster.hart.image_q[64*word_i+:64] == data_word(
              pair_value ^ 8'(((WAYS + 2) * 8 + 4 + word_i) * 17)
          ));
          installed_q[1] <= 1;
        end
        if (HISTORY == 0 && pair_borrowed_q && (cluster.hart.operation_q == OpTwin ||
            (cluster.hart.operation_q == OpGrant &&
             (LINE_BYTES == 64 ? cluster.hart.grant_q.opcode == coherence_pkg::GrantMZero :
              cluster.hart.selected_grant_store &&
              cluster.hart.store_full[cluster.hart.store_head_index])))) begin
`ifdef GRANT_TIMING
          if (WAYS == 4) begin
            c38_pair_lo: cover (last38 && upper38 == 0 && normal38 &&
                cluster.hart.operation_q == OpGrant);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 0 && normal38 && cluster.hart.operation_q == OpGrant &&
                    order38[skew] && written_ep == ep38);
          end
          if (WAYS == 1) begin
            c38_pair_lo_dirty: cover (last38 && upper38 == 0 && freeze38 &&
                cluster.hart.operation_q ==
                OpGrant);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 0 && freeze38 && cluster.hart.operation_q == OpGrant &&
                    order38[skew] && written_ep == ep38);
          end
          if (LINE_BYTES == 64 && !BusyRead) begin
            c38_pair_twin_dirty: cover (last38 && upper38 == 1 && freeze38 &&
                cluster.hart.operation_q == OpTwin);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 1 && freeze38 && cluster.hart.operation_q == OpTwin &&
                    order38[skew] && written_ep == ep38);
          end
          if (LINE_BYTES == 32) begin
            c38_pair_upper_dirty: cover (last38 && upper38 == 1 && freeze38 &&
                cluster.hart.operation_q == OpGrant);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 1 && freeze38 && cluster.hart.operation_q == OpGrant &&
                    order38[skew] && written_ep == ep38);
          end
          if (BusyRead) begin
            c38_pair_delayed: cover (last38 && upper38 == 1 && normal38 &&
                cluster.hart.operation_q ==
                OpTwin);
            if (ProbeRace)
              for (int skew = 0; skew < 3; skew++)
                cover (last38 && upper38 == 1 && normal38 && cluster.hart.operation_q == OpTwin &&
                    order38[skew] && written_ep == ep38);
          end
`endif
          p_history_install_state : assert (cluster.hart.state_q == coherence_pkg::Modified);
          p_history_pair_mask : assert (cluster.hart.update_mask_q == '1);
          for (int word_i = 0; word_i < 4; word_i++)
          assert (cluster.hart.image_q[64*word_i+:64] ==
              pair_reference_q[64*(int'(cluster.hart.update_addr_q[5])*4+word_i)+:64]);
          installed_q[cluster.hart.update_addr_q[5]] <= 1;
        end
      end
      if (cluster.hart.active && cluster.hart.phase_q == PhaseLookupWait &&
          cluster.hart.array_valid && cluster.hart.operation_q == OpGrant &&
          !cluster.hart.selected_grant_store && cluster.hart.array_hit)
        p_history_grant_keeps_modified :
        assert (cluster.hart.array_state != coherence_pkg::Modified);
      p_history_no_fatal : assert (!fatal);
      // Require the byte checks to complete for every symbolic data choice.
      if (cycle_q == 10'(CHECK_CYCLE))
        p_history_complete :
        assert (reads_received_q == ReadCount &&
            (HISTORY == 3 ? installed_q[1] : &installed_q) &&
            (HISTORY == 0 ? pair_borrowed_q && dirty_upper_q && upper_completed_q :
             HISTORY == 1 ? upper_requested_q && zero_fallback_q :
             HISTORY == 2 ? zero_arrived_q && prefetch_refused_q :
             HISTORY == 3 ? prefetch_requested_q && demand_attached_q :
             HISTORY == 4 ? snapshot_q && downgraded_q && invalidated_q :
             HISTORY == 6 ? pending_seen_q && pending_hint_q :
             HISTORY == 7 ? sc_history_complete :
             HISTORY == 8 ? (READ_KIND == 1 || atomic_written_seen_q) :
             wb_seen_q && wb_overlap_q && wb_released_q));
      if (HISTORY == 0) begin
        c_history_pair_victim :
        cover (reads_received_q == ReadCount && &installed_q &&
            pair_borrowed_q && dirty_upper_q && upper_completed_q);
      end else if (HISTORY == 1) begin
        c_history_upper_then_zero :
        cover (reads_received_q == ReadCount && &installed_q &&
            upper_requested_q && zero_fallback_q);
      end else if (HISTORY == 2) begin
        c_history_zero_before_decision :
        cover (reads_received_q == ReadCount && &installed_q &&
            zero_arrived_q && prefetch_refused_q);
      end else if (HISTORY == 3) begin
        c_history_attached_demand :
        cover (reads_received_q == ReadCount && installed_q[1] &&
            prefetch_requested_q && demand_attached_q);
      end else if (HISTORY == 4) begin
        c_history_snapshot_regrant :
        cover (reads_received_q == ReadCount && &installed_q &&
            snapshot_q && downgraded_q && invalidated_q);
      end else if (HISTORY == 6) begin
        c_history_pending_twin :
        cover (reads_received_q == ReadCount && &installed_q && pending_seen_q && pending_hint_q);
      end else if (HISTORY == 7) begin
        c_history_absorbed_sc :
        cover (reads_received_q == ReadCount && &installed_q && sc_history_complete);
      end else if (HISTORY == 8) begin
        c_history_atomic_home :
        cover (reads_received_q == ReadCount && &installed_q &&
            (READ_KIND == 1 || atomic_written_seen_q));
      end else begin
        c_history_writeback_overlap :
        cover (reads_received_q == ReadCount && &installed_q &&
            wb_seen_q && wb_overlap_q && wb_released_q);
      end
    end
  end

  // Written dwords have distinct byte lanes derived from an arbitrary base.
  // Keep the base and a written flag, and check this exact representation
  // on every writeback. Unwritten memory reads as zero.
  logic mem_valid, mem_write;
  logic [31:0] mem_addr;
  logic [LINE_BYTES*8-1:0] mem_data;
  logic [LINE_BYTES-1:0] mem_mask;
  logic [4:0] mem_id;
  logic [31:0] memory_pending_q, memory_held_q;
  logic [LineWords*9-1:0] memory_reply_q[32];
  logic [8:0] memory_word_q[(1 << LineBits)*8];
  wire [LineBits-1:0] memory_line = LineBits'(line_index(mem_addr));
  wire [2:0] memory_word_offset = LINE_BYTES == 32 && mem_addr[5] ? 3'd4 : 3'd0;
  logic response_valid;
  logic [4:0] response_id;
  logic [LINE_BYTES*8-1:0] response_data;
`ifdef GRANT_PENDING_SKEW
  logic [1:0] skew38;
  logic [5:0] prior38;
  always_ff @(posedge i_clk)
    if (rst) begin
      skew38 <= i_skew38;
      prior38 <= 0;
    end else prior38 <= {prior38[4:0], cluster.hart.stream_consume &&
                                           cluster.hart.stream_addr == Pair};
  wire due38 = prior38[3'd2 + {1'b0,skew38}] || cycle_q >= 10'd200;

`endif
  always_comb begin
`ifdef GRANT_PENDING_SKEW
    response_id = 0;
    response_valid = 0;
    for (int id = 0; id < 32; id++)
      if (memory_pending_q[id] && !(id < 16 && memory_held_q[id])) begin
        response_id = 5'(id);
        response_valid = cycle_q[1:0] == 3;
      end
    for (int id = 0; id < 16; id++)
      if (memory_pending_q[id] && memory_held_q[id] && due38) begin
        response_id = 5'(id);
        response_valid = 1;
      end

`else
    response_id = 0;
    response_valid = 0;
    for (int id = 0; id < 32; id++)
    if (memory_pending_q[id] && !(HISTORY == 6 && memory_held_q[id] && !pending_hint_q)) begin
      response_id = 5'(id);
      response_valid = cycle_q[1:0] == 3;
    end
`endif

    response_data = '0;
    for (int word_i = 0; word_i < LineWords; word_i++)
    response_data[64*word_i+:64] = memory_reply_q[response_id][9*word_i+8] ?
        data_word(memory_reply_q[response_id][9*word_i+:8]) : 64'b0;
  end

`ifdef GRANT_PENDING_SKEW
  // Relate the returned warm ID to the actual twin-hint decision.
  wire warm38 = response_valid && !response_id[4] && memory_held_q[response_id];
  wire hint38 = stage_q == 4 && cluster.hart.store_twin_pending &&
      cluster.hart.store_twin_addr == Pair + 32 && cluster.hart.hint_valid_q &&
      !cluster.hart.hint_checked_q && !cluster.hart.prefetch_busy &&
      cluster.hart.hint_addr_q == Pair + 32;
  always_ff @(posedge i_clk) if (!rst && !$past(rst) && last38) begin
    c38_early: cover ($past(warm38) && hint38);
    c38_same:  cover (warm38 && hint38);
    c38_late:  cover ($past(hint38) && warm38);
  end
`endif
  always_ff @(posedge i_clk) begin
    if (rst) begin
      memory_pending_q <= 0;
      memory_held_q <= 0;
      for (int word_i = 0; word_i < (1 << LineBits) * 8; word_i++)
      memory_word_q[word_i] <= HISTORY == 2 || HISTORY == 3 || HISTORY == 6 ?
          {1'b1, pair_value ^ 8'(word_i * 17)} :
          (HISTORY == 1 || HISTORY == 8 || (FourWaySC && word_i % 8 != 0)) &&
          word_i / 8 == WAYS + 2 ? {1'b1, pair_word(
          word_i % 8
      )} : 9'd0;

`ifdef GRANT_TIMING
      if (ExtraRead)
        memory_word_q[(BusyRead ? WAYS + 11 : WAYS)*8 + 4 + int'(watch_word)] <= {1'b1,pair_value};
`endif
      for (int id = 0; id < 32; id++) memory_reply_q[id] <= 0;
    end else begin
      if (response_valid) memory_pending_q[response_id] <= 0;
      if (mem_valid) begin
        p_history_memory_owner : assert (!memory_pending_q[mem_id] && line_index(mem_addr) >= 0);
        memory_pending_q[mem_id] <= 1;
        memory_held_q[mem_id] <= mem_addr[31:6] == Warm[31:6];
        for (int word_i = 0; word_i < LineWords; word_i++) begin
          memory_reply_q[mem_id][9*word_i+:9] <=
              memory_word_q[int'(memory_line)*8+int'(memory_word_offset)+word_i];
        end
        if (mem_write)
          for (int word_i = 0; word_i < LineWords; word_i++) begin
            assert (mem_mask[8*word_i+:8] == 0 || mem_mask[8*word_i+:8] == '1);
            if (mem_mask[8*word_i]) begin
              assert (mem_data[64*word_i+:64] == 0 || mem_data[64*word_i+:64] == data_word(
                  mem_data[64*word_i+:8]
              ));
              memory_word_q[int'(memory_line)*8+int'(memory_word_offset)+word_i] <=
                  mem_data[64*word_i+:64] == 0 ? 9'b0 : {1'b1, mem_data[64*word_i+:8]};
            end
          end
      end
    end
  end

  localparam bit CoverLineStop = COVER_MODE;
  // Let the four-way peer read finish before starting the stop traffic.
  wire start_line_stop = reads_received_q == ReadCount &&
      (HISTORY == 3 ? installed_q[1] : &installed_q) && (!FourWaySC || peer_read_q);
  `include "coherence_line_stop_cover.svh"

coherence_cluster_test_harness #(
      .LINE_BYTES(LINE_BYTES),
      .TAG_BITS(2),
      .L1D_MISSES(8),
      // The pending history needs a cbo.zero twin that waits for a free
      // record behind a held head store. Eight records leave room for it
      // at once, so this history fills four, as the original model did.
      .L1D_STORE_RECORDS(HISTORY == 6 ? 4 : 8),
      .L1D_CACHE_BYTES(64 * WAYS),
      .L1D_WAYS(WAYS),
      .HOME_CACHE_BYTES(512),
      .HOME_WAYS(1),
      // Four completions (six for the pending history) keep the model small,
      // below the ten that the hart's completion reserve needs with eight
      // endpoints, so the reserve is off.
`ifdef GRANT_PROBE_RACE
      .HOME_COMPLETIONS(6),
      .HOME_RESULTS(3),
`else
      .HOME_COMPLETIONS(HISTORY == 6 ? 6 : 4),
      .HOME_RESULTS(HISTORY == 6 ? 3 : HISTORY == 7 ? 2 : 1),
`endif
      // Eight endpoints lend up to three lookahead stores, each of which can
      // hold a home fill until the head store completes, so the home needs
      // 1 + coherence_pkg::borrowed_store_limit(8) = 4 fills.
      .HOME_FILLS(4),
      .HOME_NUM_WB(2),
      .HOME_PREFETCH_SLOTS(0),
      .HART_COMPLETION_RESERVE(1'b0),
      .L1D_STREAM_PREFETCH(1),
      .L1D_FULL_LINE(1),
      .LINK_STAGES(LINK_STAGES)
  ) cluster (
      .i_clk(i_clk),
      .i_rst(rst),

`ifdef GRANT_TIMING
      .i_cmo_valid(send_cmo),
`else
      .i_cmo_valid(cmo_valid),
`endif
      .i_cmo_kind(cmo_kind),
      .i_cmo_addr(Pair),
      .o_cmo_ready(cmo_ready),
      .o_cmo_done(cmo_done),
      .i_fatal_stop(line_stop),

`ifdef GRANT_TIMING
      .i_read_valid(read_valid || issue_aux),
      .i_read_id(issue_aux ? 3'd7 : read_id),
`else
      .i_read_valid(read_valid),
      .i_read_id(read_id),
`endif
      .i_read_kind(HISTORY == 8 && stage_q == 1 ? 2'(READ_KIND) : 2'd0),
      .i_read_size(3'd3),
      .i_read_tag('0),

`ifdef GRANT_TIMING
      .i_address(issue_aux ? aux_address : cpu_address),
      .o_read_valid(raw_response),
`else
      .i_address(cpu_address),
      .o_read_valid(read_response),
`endif
      .i_read_ready(1'b1),
      .o_read_id(response_read_id),
      .o_read_data(read_data),
      .o_read_error(read_error),
      .i_write_mask(cpu_write_mask),
      .i_write_data(cpu_write_data),
      .i_write_atomic(atomic_write),
      .i_write_sc(HISTORY == 7 && atomic_write),
      .i_write_zero(cpu_write_zero),
      .i_write_more(write_more),
      .i_next_same(next_same),
      .i_write_tag('0),
      .o_write_done(done),
      .o_write_inflight(),
      .o_store_ready(ready),
      .o_pending_store(pending),
      .o_sc_write_pending(),
      .o_atomic_live(),
      .o_block_valid(),
      .o_block_addr(),
      .i_atomic_protected(HISTORY == 7 || HISTORY == 8),
      .i_sc_valid(sc_offer),
      .o_sc_ready(sc_ready),
      .i_sc_address(sc_address),
      .i_sc_size(3'd3),
      .i_sc_tag('0),
      .i_sc_commit(atomic_commit),
      .o_sc_result_valid(sc_result),
      .i_sc_result_ready(1'b1),
      .o_sc_success(sc_success),
      .o_sc_error(sc_error),
      .o_sc_write_done(sc_done),
      .o_sc_write_tag(),
      .i_reservation_valid(HISTORY == 7),
      .i_reservation_addr(sc_address),
      .i_reservation_size(3'd3),
      .i_maint_valid('0),
      .i_maint_line('0),
      .i_maint_address('0),
      .o_maint_done(),
      .o_cut_hold(),
      .o_cut_admit_valid(),
      .i_cut_admit_ready(1'b1),
      .o_cut_address(),
      .o_cut_inval_valid(),
      .i_cut_inval_done(1'b1),
      .o_cut_release(),
      // Preserve the offer at the L1D boundary until the probe absorbs it.
      // Otherwise an empty credit link accepts it before withdrawal is possible.
      .i_hold_write(HISTORY == 7 && LINK_STAGES != 0 && !absorbed_q),

`ifdef GRANT_TIMING
      .i_hold_grant(hold_grant || side_hold),
`else
      .i_hold_grant(hold_grant),
`endif
      .i_hold_wa(HISTORY == 5 && !wb_released_q),
      .i_hold_release(1'b0),
      .i_agent_valid(dma_phase_q == 1),
      .o_agent_ready(dma_ready),
      .i_agent_d(dma_request),
      .o_agent_g_valid(dma_g_valid),
      .i_agent_g_ready(1'b1),
      .o_agent_g(dma_grant),
      .i_agent_c_valid(dma_phase_q == 4),
      .o_agent_c_ready(dma_c_ready),
      .i_agent_c(dma_completion_q),
      .o_agent_u_valid(dma_u_valid),
      .i_agent_u_ready(1'b1),
      .o_agent_u(),
      .o_mem_req_valid(mem_valid),
      .i_mem_req_ready(1'b1),
      .o_mem_req_write(mem_write),
      .o_mem_req_addr(mem_addr),
      .o_mem_req_data(mem_data),
      .o_mem_req_mask(mem_mask),
      .o_mem_req_id(mem_id),
      .i_mem_resp_valid(response_valid),
      .i_mem_resp_id(response_id),
      .i_mem_resp_data(response_data),
      .i_mem_resp_error('0),
      .o_l1d_perf(),
      .o_l2_perf(),
      .o_l2_write_perf(),
      .o_live_stores(live_stores),
      .o_held_puts(held_puts),
      .o_load_grant(load_grant),
      .o_fatal(fatal),
      .o_fatal_addr(),

`ifdef GRANT_TIMING
      .i_line_req_valid(line_valid || send_line),
      .o_line_req_ready(line_ready),
      .i_line_req_write(LineRace),
      .i_line_req_addr(LineRace ? Other38 : Pair),
      .i_line_req_data(LineRace ? {4{data_word(warm_value)}} : '0),
      .i_line_req_mask(LineRace ? '1 : '0),

`else
      .i_line_req_valid(line_valid || stop_req_valid),
      .o_line_req_ready(line_ready),
      .i_line_req_write(1'b0),
      .i_line_req_addr(Pair),
      .i_line_req_data('0),
      .i_line_req_mask('0),
`endif
      .i_line_req_id(stop_req_valid ? stop_req_id : 4'd0),
      .o_line_d_valid(line_d_valid),
      .o_line_d_ready(line_d_ready),
      .o_line_resp_valid(line_response),
      .o_line_resp_id(),
      .o_line_resp_data(line_data),
      .o_line_resp_error(line_error)
  );
endmodule
