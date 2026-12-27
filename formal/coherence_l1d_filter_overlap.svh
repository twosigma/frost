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

// The watched set, byte and bucket are independent of all traffic. In particular
// never constrain the watched row to be the controller's current selection.
// Slang lowers undriven anyconst nets to per-cycle choices. Sample a
// free value on the mandatory first reset and hold it through later resets.
(* anyseq *)logic [22:0] j_choice;
logic [ 9:0] j_set;
logic [ 4:0] j_lane;
logic [ 7:0] j_bucket;
always_ff @(posedge i_clk) if (!f_past_valid) {j_set, j_lane, j_bucket} <= j_choice;
function automatic logic [7:0] j_hash(input logic [19:0] page);
  return page[7:0] ^ page[15:8] ^ {4'd0, page[19:16]};
endfunction

wire j_offer = active && array_update_phase;
wire j_fire = j_offer && update_ready;
wire j_masked = j_fire && |update_mask_q;
wire j_running = f_past_valid && !i_rst && active && array.o_init_done;
wire j_w1 = j_running && phase_q == UpdateWait && array.write_pipe_q == 2'b10 &&
    !update_done && !update_ready && !write_commit && !store_pop && !grant_install &&
        !twin_install;
wire j_w2 = j_running && phase_q == UpdateWait && array.write_pipe_q == 2'b01 &&
    update_done && !update_ready && write_commit;
wire j_read = probe_in.opcode == coherence_pkg::ProbeRead;
wire j_snap = probe_in.opcode == coherence_pkg::ProbeSnapshot;
wire j_eligible = ProbeFilter && active && (j_snap ||
    (j_read && probe_in.reason == coherence_pkg::Replace)) && !atomic_q && !atomic_write_q &&
    !maint_q && !i_maint_valid && !i_reservation_valid && !twin_owed &&
    !store_twin_pending && cut_phase_q == CutIdle;
wire j_veto = j_running && probe_capture && j_eligible &&
    (PROBE_FILTER != 2 || pf_defer_q) && !pf_take;
wire [19:0] j_page = probe_in.addr[31:12];
wire [7:0] j_key = j_hash(j_page);
wire j_allocate = i_read_valid && !rd_valid_q[i_read_id];
wire [41:0] j_payload = {i_address, i_read_kind, i_read_size, i_read_tag};
logic [FilterEntries-1:0] j_live;
logic [FilterEntries-1:0][19:0] j_pages;
logic [7:0] j_amo;
logic [2:0] j_history;
logic [2:0] j_stall;
coh_r_t j_reply;
always_comb begin
  j_reply = '0;
  j_reply.addr = probe_in.addr;
  j_reply.tid = probe_in.tid;
  j_reply.epoch = probe_in.epoch;
  j_reply.put_epoch = probe_in.epoch;
end

wire [MISSES-1:0] j_before_install;
wire [MISSES-1:0] j_zero_request;
// The grant and installation both precede release. Even an answered load
// still owns its page until its endpoint accepts the matching U.
for (genvar e = 0; e < MISSES; e++) begin : gen_joint_request
  coh_d_t held;
  assign held = o_d[e];
  coh_g_t offered;
  assign offered = ep_grant[e];
  assign j_before_install[e] = o_d_valid[e] || gen_request[e].request.wait_g_phase ||
      ep_grant_valid[e];
  assign j_zero_request[e] = e == 0 ? acquisition_q.opcode == coherence_pkg::GetMZero :
      f_ep_zero_q[e];
  always_ff @(posedge i_clk) begin
    if (i_rst) j_live[e] <= 1'b0;
    else if (ep_request_valid[e] && ep_request_ready[e]) begin
      j_live[e]  <= 1'b1;
      j_pages[e] <= acquisition.addr[31:12];
    end else if (i_u_valid && ep_u_ready[e]) j_live[e] <= 1'b0;
    if (f_past_valid && !i_rst) begin
      if (ep_grant_valid[e] && !offered.error && offered.opcode == coherence_pkg::GrantMZero)
        p_joint_feed_zero : assert (HOME_LINE_BYTES == 64 && j_zero_request[e]);
      p_joint_phase :
      assert ($onehot(
          {
            gen_request[e].request.idle_phase,
            gen_request[e].request.send_d_phase,
            gen_request[e].request.wait_g_phase,
            gen_request[e].request.grant_phase,
            gen_request[e].request.done_phase,
            gen_request[e].request.send_c_phase,
            gen_request[e].request.wait_u_phase
          }
      ));
      p_joint_endpoint :
      assert (j_live[e] == live[e] && (!j_live[e] || held.addr[31:12] == j_pages[e]));
      if (ProbeFilter)
        c_joint_uninstalled :
        cover (j_veto && j_live[e] && !ep_store[e] && ep_grant_valid[e] && j_pages[e] == j_page);
      if (ProbeFilter && e != 0 && e <= STORE_BORROW_LIMIT)
        c_joint_borrow : cover (j_veto && j_live[e] && ep_store[e] && j_pages[e] == j_page);
    end
  end
end

// Prove the feeding contract on the connected queue. A combined scalar
// changes no pointer. A zero's upper sector consumes a separate allocation,
// and a pop cannot supply credit for an allocation on the same edge.
wire j_push = store_push && !store_combined;
wire j_alloc = j_push || store_twin_alloc;
wire [2:0] j_youngest = store_next_alloc - 3'd1;
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst) begin
    p_joint_capacity : assert (store_count <= 4'd8);
    p_joint_tail : assert (store_next_alloc == store_head_index + store_count[2:0]);
    if (pending_q) begin
      p_joint_youngest :
      assert (store_buffer.youngest_addr_q == store_addr[j_youngest][31:5] &&
          (!f_last_scalar_q || store_buffer.youngest_addr_q == f_claim_sector_q));
    end
    if (store_launch_ready_q && store_count == 4'd8)
      p_joint_merge_credit :
      assert (HOME_LINE_BYTES == 64 && f_last_scalar_q && f_merge_claim_q &&
          !store_sealed[j_youngest] && !store_zero[j_youngest] && !store_twin[j_youngest]);
    p_joint_credit : assert (!store_push || (store_launch_ready_q && !store_twin_pending));
    p_joint_space : assert (!j_alloc || (store_count < 4'd8 && !store_valid[store_next_alloc]));
    p_joint_twin_alloc : assert (store_twin_alloc == (store_twin_pending && store_count < 4'd8));
    if (store_twin_pending)
      p_joint_twin_credit : assert (!store_launch_ready_q && store_twin_addr[5:0] == 6'b100000);
    if (store_twin_pending)
      p_joint_twin_owner :
      assert (!f_last_scalar_q && store_valid[j_youngest] && store_zero[j_youngest] &&
          !store_twin[j_youngest] && !store_addr[j_youngest][5] &&
          store_twin_addr[31:6] == store_addr[j_youngest][31:6]);
    if (store_pop)
      p_joint_pop :
      assert (store_valid[store_head_index] && store_sealed[store_head_index] &&
          !(store_twin_pending && store_head_index == j_youngest));
    if (!$past(i_rst)) begin
      p_joint_advance :
      assert (store_count == $past(
          store_count + 4'(j_alloc) - 4'(store_pop)
      ) && store_head_index == $past(
          store_head_index + 3'(store_pop)
      ) && store_next_alloc == $past(
          store_next_alloc + 3'(j_alloc)
      ));
      if ($past(store_twin_alloc))
        p_joint_twin_written :
        assert (store_valid[j_youngest] && store_twin[j_youngest] && store_zero[j_youngest] &&
            store_addr[j_youngest] == $past(
            store_twin_addr
        ));
    end
  end
end
// Retirement follows the controller's selected record. A grant may use
// a borrowed endpoint, but only the acquired head is eligible. A store
// continuation seals the successor on the same edge that moves the head.
wire j_wait_twin = store_twin_pending && store_count == 1;
wire j_sealed = pending_q && store_sealed[store_head_index] && !j_wait_twin;
wire j_service = phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire ||
    phase_q == Freeze || phase_q == Update || phase_q == UpdateWait;
wire [2:0] j_upper = store_selected_q + 3'd1;
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst) begin
    p_joint_feed_stop : assert (active || i_fatal_stop || o_fatal);
    p_joint_feed_head :
    assert (!store_upper[store_head_index] &&
        store_grant_head_q == ((pending_q && store_acquired[store_head_index]) ?
        (EpSlots'(1) << store_ep[store_head_index]) : '0));
    if (store_twin_pending)
      p_joint_feed_pending :
      assert (pending_q && store_sealed[j_youngest] && (tail_q || !store_acquired[j_youngest]));
    if (store_count == 8 && store_launch_ready_q)
      p_joint_feed_limit : assert (store_buffer.youngest_contributors_q < 31);
    if (active) begin
      p_joint_feed_way :
      assert (!(&array.exclude_q) && (!(array_valid || array.phase_q == 3) || array_available));
      p_joint_feed_wait :
      assert (store_grant_head_waiting == (|(ep_grant_valid & ep_store & store_grant_head_q)));
      if (overlap_grant) p_joint_feed_successor : assert (grant_valid && !grant_is_store);
      p_joint_feed_credit : assert (load_ep_free == !(&live[MISSES-1:1]));
      if (phase_q == Update && operation_q == ProbeOp)
        p_joint_feed_probe : assert (update_mask_q == 0);
      p_joint_feed_pipe :
      assert ($onehot0(
          array.write_pipe_q
      ) && $onehot0(
          {next_grant_q, next_store_q, next_read_q}
      ) && (!next_lookup ||
            ((operation_q == StoreOp || operation_q == GrantOp) && !retiring.twin && !twin_owed)) &&
          (!Overlap || phase_q != UpdateWait || operation_q == MaintOp || |array.write_pipe_q));
      if (phase_q == Acquire)
        p_joint_feed_source :
        assert (operation_q == ReadOp || operation_q == SCOp ||
            operation_q == StoreOp || operation_q == LookaheadOp || operation_q == PrefetchOp);
      if (j_service && (operation_q == StoreOp || operation_q == LookaheadOp ||
          operation_q == GrantOp))
        p_joint_feed_retry : assert (!grant_retry_q);
      p_joint_feed_phase :
      assert (phase_q <= LocalFail && operation_q <= TwinOp &&
          (phase_q != LocalCheck || operation_q == ReadOp || operation_q == SCOp) &&
          (phase_q != Freeze || operation_q == GrantOp || operation_q == TwinOp ||
              operation_q == MaintOp) &&
          (!store_reuse_q || (phase_q == Lookup && operation_q == StoreOp && !arr_tag_init &&
              !next_lookup && !store_zero[store_head_index] && !store_twin[store_head_index])) &&
          (!next_lookup || (phase_q == UpdateWait && update_done)) &&
          (array.write_pipe_q != 2'b10 || phase_q == UpdateWait));
      if (j_service && operation_q == LookaheadOp)
        p_joint_feed_borrow : assert (int'(acq_ep_q) < MISSES && acq_ep_q != 0);
      if (pending_q)
        p_joint_feed_full : assert (store_full[j_youngest] == (&store_buffer.youngest_mask_q));
      if (phase_q == Acquire)
        p_joint_feed_acquire :
        assert (int'(acq_ep_q) < MISSES &&
            (operation_q != PrefetchOp || (StreamEnabled &&
                int'(acq_ep_q) >= MISSES - PrefetchCount)));
      if (j_service && operation_q == StoreOp)
        p_joint_feed_store :
        assert (j_sealed && store_selected_q == store_head_index &&
            !store_acquired[store_head_index]);
      if (j_service && operation_q == LookaheadOp)
        p_joint_feed_look :
        assert (store_valid[store_selected_q] &&
            store_selected_q != store_head_index && !store_acquired[store_selected_q]);
      if (j_service && operation_q == GrantOp && selected_grant_store)
        p_joint_feed_grant :
        assert (j_sealed && store_acquired[store_head_index] &&
            store_ep[store_head_index] == grant_ep_q);
      if (j_service && operation_q == TwinOp) p_joint_feed_install : assert (twin_owed);
      if (twin_owed)
        p_joint_feed_twin :
        assert (HOME_LINE_BYTES == 64 && j_sealed &&
            store_twin[store_head_index] &&
            (phase_q == Idle || (operation_q == ProbeOp &&
             (phase_q == Lookup || phase_q == LookupWait || phase_q == Update ||
              phase_q == ProbeAbsorb || phase_q == ProbeReply)) ||
             (operation_q == TwinOp && j_service)));
      if (j_service && operation_q == GrantOp && selected_grant_store &&
          grant_q.opcode == coherence_pkg::GrantMZero)
        p_joint_feed_two : assert (HOME_LINE_BYTES == 64 && tail_q && store_twin[store_next_index]);
      if (phase_q == Acquire && (operation_q == StoreOp || operation_q == LookaheadOp) &&
          HOME_LINE_BYTES == 64 && zero_acquire_q)
        p_joint_feed_sibling :
        assert (store_valid[j_upper] && store_upper[j_upper] &&
            (store_twin[j_upper] || pair_acquire_q));
      if (phase_q == Acquire && (operation_q == StoreOp || operation_q == LookaheadOp) &&
          pair_acquire_q)
        p_joint_feed_pair :
        assert (store_valid[j_upper] && store_upper[j_upper] &&
            store_full[j_upper] && !store_zero[j_upper]);
      if (phase_q == UpdateWait && (operation_q != MaintOp || |array.write_pipe_q))
        p_joint_feed_retire :
        assert (retiring.op == operation_q &&
            retiring.pop == (operation_q == StoreOp || operation_q == TwinOp ||
            (operation_q == GrantOp && selected_grant_store)) &&
            retiring.twin == grant_twin && (operation_q != GrantOp ||
                retiring.store == selected_grant_store));
      if (next_store_q)
        p_joint_feed_next :
        assert (phase_q == UpdateWait && !retiring.pop &&
            store_selected_q == store_head_index && j_sealed && !store_acquired[store_head_index]);
    end
  end
end
for (genvar age = 0; age < 8; age++) begin : gen_joint_age
  always_ff @(posedge i_clk)
    if (f_past_valid && !i_rst)
      p_joint_contiguous :
      assert (store_valid[store_head_index+3'(age)] == (4'(age) < store_count));
end
for (genvar r = 0; r < 8; r++) begin : gen_joint_record
  localparam int Id = MISSES + r;
  wire installing = j_service && operation_q == GrantOp && selected_grant_store &&
      store_head_index == 3'(r);
  if (HOME_LINE_BYTES == 64) begin : gen_line
    localparam int Upper = (r + 1) % 8;
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst && active && !o_fatal && store_valid[r] && store_acquired[r]) begin
        if (!installing)
          p_joint_feed_owner :
          assert (int'(store_ep[r]) < MISSES &&
              j_before_install[store_ep[r]] && ep_store[store_ep[r]]);
        if (!installing && j_zero_request[store_ep[r]])
          p_joint_feed_line :
          assert (store_valid[Upper] && store_upper[Upper] && store_twin[Upper]);
      end
    for (genvar k = 0; k < r; k++) begin : gen_older
      always_ff @(posedge i_clk)
        if (f_past_valid && !i_rst && active && !o_fatal && store_valid[r] &&
            store_acquired[r] && store_valid[k] && store_acquired[k])
          p_joint_feed_unique : assert (store_ep[k] != store_ep[r]);
    end
  end
  assign j_amo[r] = rd_valid_q[r] && !rd_ready_q[r] && rd_kind_q[r] == ReadAMO;
  always_ff @(posedge i_clk) begin
    if (i_rst) j_live[Id] <= 1'b0;
    else begin
      if (store_pop && store_head_index == 3'(r)) j_live[Id] <= 1'b0;
      if (((store_push && !store_combined) || store_twin_alloc) && store_next_alloc == 3'(r)) begin
        j_live[Id]  <= 1'b1;
        j_pages[Id] <= store_twin_alloc ? store_twin_addr[31:12] : i_address[31:12];
      end
    end
    if (f_past_valid && !i_rst) begin
      if (rd_valid_q[r]) p_joint_slot_class : assert (rd_kind_q[r] <= ReadAMO);
      if (store_upper[r]) p_joint_feed_upper : assert (store_valid[r]);
      if (store_valid[r] && (store_zero[r] || store_twin[r]))
        p_joint_feed_sealed : assert (store_sealed[r]);
      p_joint_record :
      assert (j_live[Id] == store_valid[r] && (!j_live[Id] || j_pages[Id] == store_addr[r][31:12]));
      if ($past(!i_rst && j_allocate && i_read_id == 3'(r)))
        p_joint_forward :
        assert (rd_write_mask[r] && rd_payload_flat[42*r+:42] == $past(j_payload));
      if ($past(!i_rst && rd_write_mask[r]))
        p_joint_store : assert (rd_stored_payload_flat[42*r+:42] == $past(rd_write_payload));
      if (ProbeFilter)
        c_joint_twin : cover (j_veto && store_twin[r] && j_live[Id] && j_pages[Id] == j_page);
    end
  end
end
for (genvar s = 0; s < 2; s++) begin : gen_joint_put
  localparam int Id = MISSES + 8 + s;
  always_ff @(posedge i_clk) begin
    // The home cannot accept the withdrawn packet of an absorbed write.
    if (!i_rst && wb_valid[s] && wb_absorbed[s]) assume (!wb_ready[s]);
    if (i_rst) j_live[Id] <= 1'b0;
    else if (active && phase_q == Freeze && freeze_slot_q == 1'(s) && wb_freeze_ready[s]) begin
      j_live[Id]  <= 1'b1;
      j_pages[Id] <= freeze.addr[31:12];
    end else if (i_wa_valid && wb_wa_ready[s] && !ack.error) j_live[Id] <= 1'b0;
    if (f_past_valid && !i_rst) begin
      p_joint_put :
      assert (j_live[Id] == wb_live[s] && (!j_live[Id] || j_pages[Id] == wb_addr[s][31:12]));
      c_joint_absorbed :
      cover (j_running && wb_absorbed[s] && j_live[Id] &&
          wb_wa_ready[s] && i_wa_valid && !ack.error);
    end
  end
end
for (genvar i = 0; i < FilterEntries; i++) begin : gen_joint_owner
  always_ff @(posedge i_clk)
    if (f_past_valid && !i_rst) begin
      p_joint_entry :
      assert (j_live[i] == pf_live[i] && (!j_live[i] || pf_live_page[i] == j_pages[i]));
      if (probe_capture && j_live[i] && j_hash(j_pages[i]) == j_key)
        p_joint_live : assert (!pf_take && !pf_clear);
      if (ProbeFilter) begin
        c_joint_owner : cover (j_veto && j_live[i] && j_page == j_pages[i]);
        c_joint_alias :
        cover (j_veto && j_live[i] && j_page != j_pages[i] && j_key == j_hash(j_pages[i]));
      end
    end
end

for (genvar w = 0; w < 4; w++) begin : gen_joint_tags
  logic [19:0] row;
  logic [7:0] data;
  logic known;
  wire [19:0] page = {row[16:0], j_set[9:7]};
  wire we = !i_rst && (arr_tag_init || (j_fire && way_q == 2'(w)));
  wire [9:0] wa = arr_tag_init ? arr_tag_init_set : update_addr_q[14:5];
  wire [31:0] strobes = j_fire && way_q == 2'(w) ? update_mask_q : 32'b0;
  always_ff @(posedge i_clk) begin
    if (we && wa == j_set) row <= arr_tag_init ? '0 : array.tag_wdata;
    if (i_rst) known <= 1'b0;
    else if (strobes[j_lane] && wa == j_set) begin
      known <= 1'b1;
      data  <= image_q[8*j_lane+:8];
    end
    if (f_past_valid && !i_rst) begin
      if (arr_tag_init && j_set < arr_tag_init_set)
        p_joint_tag_prefix :
        assert (row == '0 && array.gen_tag_block.gen_way[w].tags.ram[j_set] == '0 &&
            array.gen_hit_port.gen_copy[w].tags.ram[j_set] == '0);
      p_joint_writes :
      assert (array.gen_tag_block.gen_way[w].tags.i_write_enable == we &&
          array.gen_hit_port.gen_copy[w].tags.i_write_enable == we &&
          array.gen_data_bank[w].data_array.i_wbyte_en == strobes &&
          array.gen_data_bank[w].data_array.i_raddr == array.bank_raddr);
      if (known)
        p_joint_bytes :
        assert (array.gen_data_bank[w].data_array.gen_block_storage.memory[
            j_set][8*j_lane+:8] == data);
      if (array.o_init_done) begin
        p_joint_tags :
        assert (array.gen_tag_block.gen_way[w].tags.ram[j_set] == row &&
            array.gen_hit_port.gen_copy[w].tags.ram[j_set] == row);
        if (probe_capture && row[18:17] != coherence_pkg::Invalid && page == j_page)
          p_joint_resident : assert (!pf_take && !pf_clear);
        if (ProbeFilter)
          c_joint_resident :
          cover (j_veto && row[18:17] != coherence_pkg::Invalid && page == j_page);
      end
    end
  end
end

if (ProbeFilter) begin : gen_joint_filter
  logic [7:0] inc, dec;
  wire valid = gen_page_filter.filter.ev_valid_q;
  wire [7:0] bucket = gen_page_filter.filter.ev_bucket_q;
  wire [7:0] old_bucket = gen_page_filter.filter.old_bucket;
  wire positive = valid && gen_page_filter.filter.ev_new_valid_q;
  wire negative = valid && gen_page_filter.filter.old_valid;
  wire ready = gen_page_filter.filter.ready_q;
  wire pending = positive && bucket == j_key;
  wire zero = gen_page_filter.filter.query_count_zero;
  wire [255:0] sat = gen_page_filter.filter.sat_q;
  logic saturated;
  logic [12:0] total;
  // A stalled fast reply may outlive Lookup while other operations run.
  // It cannot overlap service of a second probe.
  always_ff @(posedge i_clk)
    if (f_past_valid && !i_rst && active && pf_reply_q && operation_q == ProbeOp)
      p_joint_reply_phase : assert (pf_fast_q || phase_q == Idle);
  // Count a symbolic bucket at the tag write port. Read the displaced tag
  // before the write, independently of the filter's shadow and forwarding.
  // The full-width population leads the hardware counters by one event.
  logic [3:0][19:0] replaced;
  logic [3:0][ 8:0] shadow;
  logic [3:0] tag_members, shadow_members;
  for (genvar w = 0; w < 4; w++) begin : gen_histogram
    assign replaced[w] = array.gen_tag_block.gen_way[w].tags.ram[update_addr_q[14:5]];
    assign shadow[w]   = gen_page_filter.filter.gen_shadow[w].mem[gen_page_filter.filter.ev_set_q];
    wire [8:0] entry = gen_page_filter.filter.gen_shadow[w].mem[j_set];
    wire [19:0] tag = gen_joint_tags[w].row;
    wire [7:0] key = j_hash({tag[16:0], j_set[9:7]});
    wire in_flight = valid && gen_page_filter.filter.ev_set_q == j_set &&
        gen_page_filter.filter.ev_way_q == 2'(w);
    wire [8:0] current_entry = in_flight ? {positive, bucket} : entry;
    assign tag_members[w] = tag[18:17] != coherence_pkg::Invalid && key == j_bucket;
    assign shadow_members[w] = entry[8] && entry[7:0] == j_bucket;
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst) begin
        if (arr_tag_init && j_set < arr_tag_init_set) p_joint_shadow_prefix : assert (entry == '0);
        if (array.o_init_done)
          p_joint_shadow :
          assert (current_entry[8] == (tag[18:17] != coherence_pkg::Invalid) &&
              (!current_entry[8] || current_entry[7:0] == key));
      end
  end
  wire [19:0] old_tag = replaced[way_q];
  wire [7:0] old_key = j_hash({old_tag[16:0], update_addr_q[14:12]});
  wire removed = old_tag[18:17] != coherence_pkg::Invalid;
  wire inserted = state_q != coherence_pkg::Invalid;
  wire add_member = inserted && j_hash(update_addr_q[31:12]) == j_bucket;
  wire drop_member = removed && old_key == j_bucket;
  logic [12:0] resident, population;

  // The tag port sees the replacement one cycle before the counters do.
  // Undo that one event to compare the counters with the preceding image.
  wire adds = positive && bucket == j_bucket;
  wire drops = negative && old_bucket == j_bucket;
  wire watched = valid && gen_page_filter.filter.ev_set_q == j_set;
  wire [2:0] row_count = 3'($countones(tag_members));
  wire [2:0] shadow_count = 3'($countones(shadow_members));
  wire [12:0] before_count = population - 13'(adds) + 13'(drops);
  wire [12:0] before_total = resident - 13'(positive) + 13'(negative);
  wire aligned = total == before_total && 8'(inc - dec) == before_count[7:0] &&
      (saturated || before_count < 13'd256);

  // The row invariant is universal. Its induction instances use the tag
  // write, the pending shadow write and a resident matching the query.
  // Save these addresses even across reset for the sampled checks.
  logic [3:0] query_members;
  for (genvar w = 0; w < 4; w++) begin : gen_query
    wire [19:0] tag = gen_joint_tags[w].row;
    assign query_members[w] = tag[18:17] != coherence_pkg::Invalid && j_hash(
        {tag[16:0], j_set[9:7]}
    ) == j_key;
  end
  wire [1:0] query_way = query_members[0] ? 0 : query_members[1] ? 1 : query_members[2] ? 2 : 3;
  logic [11:0] write_index, prior_index, query_index;
  always_ff @(posedge i_clk) begin
    write_index <= {update_addr_q[14:5], way_q};
    prior_index <= {gen_page_filter.filter.ev_set_q, gen_page_filter.filter.ev_way_q};
    query_index <= {j_set, query_way};
    if (f_past_valid && !i_rst && valid)
      p_joint_write_index :
      assert ({gen_page_filter.filter.ev_set_q, gen_page_filter.filter.ev_way_q} == write_index);
    if (f_past_valid && !i_rst && $past(!i_rst && valid))
      p_joint_prior_index : assert (prior_index == $past(write_index));
    if (f_past_valid && $past(!i_rst && |query_members))
      p_joint_query_index :
      assert (query_index[11:2] == $past(
          j_set
      ) && |($past(
          query_members
      ) & (4'b0001 << query_index[1:0])));
  end

  // Partition the 4096 slots into invalid, other resident and watched resident.
  // Each slot owns a distinct position below its class size. Since the sizes
  // sum to 4096 this injection is also onto, including the two empty classes
  // immediately after the walk. Removing a slot moves the last slot to its
  // position. A replacement appends to the destination class.
  function automatic logic [12:0] span(input logic [1:0] group_id);
    case (group_id)
      0: return 13'd4096 - resident;
      1: return resident - population;
      default: return population;
    endcase
  endfunction
  logic [13:0] position[4096];
  logic [11:0] owner[16384];
  wire [11:0] slot = {update_addr_q[14:5], way_q};
  wire [1:0] source_group = !removed ? 0 : drop_member ? 2 : 1;
  wire [1:0] target_group = !inserted ? 0 : add_member ? 2 : 1;
  wire [13:0] last = {source_group, 12'(span(source_group) - 1'b1)};
  wire [13:0] next_pos = {target_group, 12'(span(target_group))};
  wire [11:0] moved = owner[last];
  always_ff @(posedge i_clk) begin
    if (!i_rst && arr_tag_init) begin
      for (int w = 0; w < 4; w++) begin
        position[{arr_tag_init_set, 2'(w)}] <= {2'd0, arr_tag_init_set, 2'(w)};
        owner[{2'd0, arr_tag_init_set, 2'(w)}] <= {arr_tag_init_set, 2'(w)};
      end
    end else if (!i_rst && j_fire && source_group != target_group) begin
      if (position[moved] == last) position[moved] <= position[slot];
      owner[position[slot]] <= moved;
      position[slot] <= next_pos;
      owner[next_pos] <= slot;
    end
  end

  // Each unsaturated bucket also gives its shadow members distinct positions
  // below the hardware count. The saved position of a saturated bucket is
  // immaterial until the entire shadow is empty.
  logic [15:0] ticket[4096];
  logic [11:0] holder[65536];
  wire [11:0] event_slot = {gen_page_filter.filter.ev_set_q, gen_page_filter.filter.ev_way_q};
  wire [7:0] old_size = gen_page_filter.filter.inc_mem[old_bucket] -
      gen_page_filter.filter.dec_mem[old_bucket];
  wire [7:0] new_size = gen_page_filter.filter.inc_mem[bucket] -
      gen_page_filter.filter.dec_mem[bucket];
  wire [15:0] final_ticket = {old_bucket, 8'(old_size - 1'b1)};
  wire [11:0] final_slot = holder[final_ticket];
  always_ff @(posedge i_clk) begin
    if (negative && !(positive && old_bucket == bucket) && !sat[old_bucket]) begin
      if (ticket[final_slot] == final_ticket) ticket[final_slot] <= ticket[event_slot];
      holder[ticket[event_slot]] <= final_slot;
    end
    if (positive && !(negative && old_bucket == bucket) && !sat[bucket]) begin
      ticket[event_slot] <= {bucket, new_size};
      holder[{bucket, new_size}] <= event_slot;
    end
    if (f_past_valid && !i_rst && !arr_tag_init) begin
      p_joint_alignment : assert (aligned && before_count <= before_total && before_total <= 4096);
      if (j_fire) begin
        p_joint_position :
        assert (position[slot][13:12] == source_group && 13'(position[slot][11:0]) < span(
            source_group
        ));
      end
      if (negative && !sat[old_bucket])
        p_joint_ticket :
        assert (ticket[event_slot][15:8] == old_bucket && ticket[event_slot][7:0] < old_size);
    end
  end
  always_ff @(posedge i_clk)
    if (f_past_valid && !i_rst && array.o_init_done) begin
      p_joint_row_pending :
      assert (row_count == shadow_count + 3'(watched && adds) - 3'(watched && drops));
      if (j_fire && update_addr_q[14:5] == j_set && drop_member)
        p_joint_row_nonempty : assert (tag_members[way_q] && row_count != 0);
      if (!$past(i_rst || arr_tag_init)) begin
        // Use the actual old tag at every write, including consecutive
        // replacements of the same way. Unrelated sets leave this row alone.
        p_joint_replace_delta :
        assert (resident == $past(
            resident
        ) + 13'(positive) - 13'(valid && $past(
            removed
        )) && population == $past(
            population
        ) + 13'(adds) - 13'(valid && $past(
            drop_member
        )));
        if (watched) begin
          p_joint_row_delta :
          assert (population - 13'(row_count) == $past(
              population - 13'(row_count)
          ) && before_count == $past(
              population
          ) && before_total == $past(
              resident
          ));
        end else p_joint_row_hold : assert ($stable(tag_members));
        // Check application of a matching event through wrap and saturation.
        // The unrestricted histogram assertion below also requires alignment.
        if ($past(ready && aligned && population <= resident && resident <= 13'd4096))
          p_joint_count_step :
          assert (total == $past(
              resident
          ) && 8'(inc - dec) == $past(
              population[7:0]
          ) && (saturated || $past(
              population
          ) < 13'd256));
      end
    end
  always_ff @(posedge i_clk) begin
    if (i_rst || arr_tag_init) begin
      resident   <= '0;
      population <= '0;
    end else if (j_fire) begin
      resident   <= resident + 13'(inserted) - 13'(removed);
      population <= population + 13'(add_member) - 13'(drop_member);
    end
    if (f_past_valid && !i_rst) begin
      if (arr_tag_init) begin
        p_joint_walk :
        assert (!ready && !valid && sat == '0 && gen_page_filter.filter.total_q == 0 &&
            inc == 0 && dec == 0 && !saturated && total == 0 && resident == 0 && population == 0);
        if (10'(j_bucket) < arr_tag_init_set)
          p_joint_count_prefix :
          assert (gen_page_filter.filter.inc_mem[j_bucket] == 0 &&
              gen_page_filter.filter.dec_mem[j_bucket] == 0);
      end else begin
        if (!ready)
          p_joint_post_walk :
          assert (!valid && total == 0 && inc == 0 && dec == 0 && !saturated &&
              resident == 0 && population == 0);
        p_joint_population : assert (population <= resident && resident <= 13'd4096);
        if (j_fire && drop_member) p_joint_nonempty : assert (population != 0);
        // The synchronous read sees the old shadow. A coincident event
        // to that location wins through forwarding. The watched set
        // independently ties that same observation to the tag RAM.
        if (valid) begin
          p_joint_history_ram :
          assert (gen_page_filter.filter.old_entry == shadow[gen_page_filter.filter.ev_way_q]);
          if (gen_page_filter.filter.ev_set_q == j_set)
            p_joint_history_tag :
            assert (negative == $past(removed) && (!negative || old_bucket == $past(old_key)));
          p_joint_displaced :
          assert (gen_page_filter.filter.old_entry == shadow[gen_page_filter.filter.ev_way_q] &&
              negative == $past(
              removed
          ) && (!negative || old_bucket == $past(
              old_key
          )));
        end
        if (ready) begin
          p_joint_histogram :
          assert (gen_page_filter.filter.total_q == $past(
              resident
          ) && 8'(inc - dec) == $past(
              population[7:0]
          ) && (sat[j_bucket] || $past(
              population
          ) < 13'd256));
          if (j_key == j_bucket && pf_clear) p_joint_empty : assert (population == 0);
        end
      end
    end
  end
  // Follow a fresh offer for the exact sector being installed. The input
  // contract does not promise a held probe, so check the entire packet on
  // every stalled cycle and on acceptance. Retirement may coincide with
  // the first stalled cycle.
  coh_p_t held_probe;
  logic waiting, retired;
  always_ff @(posedge i_clk) begin
    if (!j_running || !i_p_valid || o_p_ready) begin
      waiting <= 1'b0;
      retired <= 1'b0;
    end else if (!$past(i_p_valid)) begin
      waiting <= pending && zero && j_eligible && phase_q == UpdateWait && $past(
          j_running && j_masked
      ) && probe_in.addr[31:5] == $past(
          update_addr_q[31:5]
      );
      held_probe <= probe_in;
      retired <= write_commit;
    end else if (waiting) begin
      waiting <= probe_in == held_probe && !j_fire;
      retired <= retired || write_commit;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || arr_tag_init) begin
      inc <= '0;
      dec <= '0;
      total <= '0;
      saturated <= 1'b0;
    end else begin
      total <= total + 13'(positive) - 13'(negative);
      if (positive && bucket == j_bucket) inc <= inc + 1'b1;
      if (negative && old_bucket == j_bucket) dec <= dec + 1'b1;
      if (ready && total == 0 && !valid && !(|j_live)) saturated <= 1'b0;
      else if (positive && bucket == j_bucket && !(negative && old_bucket == j_bucket) &&
               8'(inc - dec) == 8'hff)
        saturated <= 1'b1;
    end
    if (f_past_valid && !i_rst) begin
      p_joint_event : assert (valid == $past(!i_rst && j_fire && !arr_tag_init));
      if (valid)
        p_joint_key :
        assert ({gen_page_filter.filter.ev_way_q, gen_page_filter.filter.ev_set_q,
            bucket, gen_page_filter.filter.ev_new_valid_q} ==
            $past(
            {way_q, update_addr_q[14:5], j_hash(
                update_addr_q[31:12]
            ), state_q != coherence_pkg::Invalid}
        ));
      if (array.o_init_done) begin
        p_joint_history_clear :
        assert (gen_page_filter.filter.sat_clear == (ready && total == 0 && !valid && !(|j_live)));
        if (ready && !$past(i_rst || arr_tag_init))
          p_joint_history_delta :
          assert (8'(inc - dec) == $past(
              8'(inc - dec) +
              8'(positive && bucket == j_bucket) - 8'(negative && old_bucket == j_bucket)
          ));
        p_joint_counts :
        assert (inc == gen_page_filter.filter.inc_mem[j_bucket] &&
            dec == gen_page_filter.filter.dec_mem[j_bucket] && sat[j_bucket] == saturated &&
            total == gen_page_filter.filter.total_q);
        if (j_key == j_bucket && probe_capture && pf_clear)
          p_joint_clear : assert (ready && inc == dec && !saturated && !pending && !j_fire);
      end
      if (valid && gen_page_filter.filter.fw_valid_q &&
          gen_page_filter.filter.fw_way_q == gen_page_filter.filter.ev_way_q &&
          gen_page_filter.filter.fw_set_q == gen_page_filter.filter.ev_set_q)
        p_joint_forward_event :
        assert (gen_page_filter.filter.old_entry == gen_page_filter.filter.fw_entry_q);
      c_joint_same : cover (j_running && positive && negative && bucket == old_bucket);
      c_joint_move : cover (j_running && positive && negative && bucket != old_bucket);
      c_joint_wrap : cover (j_running && positive && bucket == j_bucket && &inc);
      c_joint_last : cover (j_running && negative && !positive && total == 1);
      c_joint_saturation : cover (j_running && saturated);
      c_joint_clear_sat : cover (j_running && !saturated && $past(saturated && !i_rst));
      p_joint_pending_excl : assert (!(valid && probe_capture));
      c_joint_pending_backpressure :
      cover (j_running && waiting && retired && probe_capture && probe_in == held_probe &&
          j_eligible && !valid && !zero && !pf_clear && !pf_take && !j_fire);
      c_joint_zero_owner :
      cover (j_veto && zero && |(ep_grant_valid & ~ep_store) &&
          |gen_page_filter.filter.live_hit[MISSES-1:0]);
    end
  end
end

// The read-slot checks follow the endpoint phases directly. Endpoint zero
// owns a read through release. A load endpoint owns it until installation
// or failure. Stores and speculative requests own no read slot.
wire [6:0] j_ep_phase[MISSES];
wire [MISSES-1:0] j_owner;
for (genvar e = 0; e < MISSES; e++) begin : gen_joint_reader
  assign j_ep_phase[e] = {
    gen_request[e].request.wait_u_phase,
    gen_request[e].request.send_c_phase,
    gen_request[e].request.done_phase,
    gen_request[e].request.grant_phase,
    gen_request[e].request.wait_g_phase,
    gen_request[e].request.send_d_phase,
    gen_request[e].request.idle_phase
  };
  assign j_owner[e] = live[e] && !ep_store[e] &&
      (e == 0 ? !acquisition_sc_q : !ld_prefetch_q[e] && !installed_q[e]);
  wire [2:0] slot = read_owner_slots[3*e+:3];
  always_ff @(posedge i_clk)
    if (f_past_valid && !i_rst) begin
      if (e != 0 && j_owner[e] && j_before_install[e])
        p_joint_reader_kind : assert (rd_kind_q[slot] == ReadLoad);
      if (j_owner[e])
        p_joint_reader_slot :
        assert (rd_owned_q[slot] && !(fail_owner_q && slot == fail_clear_slot_q));
      if (e != 0)
        p_joint_reader_pending :
        assert ((!j_before_install[e] || !installed_q[e]) && (!ld_done_q[e] || installed_q[e]));
    end
  for (genvar k = 0; k < e; k++) begin : gen_prior
    always_ff @(posedge i_clk)
      if (f_past_valid && !i_rst && j_owner[e] && j_owner[k])
        p_joint_reader_distinct : assert (slot != read_owner_slots[3*k+:3]);
  end
end

logic [7:0] j_path_stages;
logic j_path_valid;
assign j_path_stages = (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0) |
      (s3_valid_q ? 8'd1 << s3_slot_q : 8'd0) |
      (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0);
always_comb begin
  j_path_valid = 1'b1;
  if (j_owner[0] && !done_q && !atomic_granted_q && (|j_ep_phase[0][4:1]) &&
        !(rd_valid_q[acquisition_read_q] && !rd_ready_q[acquisition_read_q]))
    j_path_valid = 1'b0;
  for (int ep = 1; ep < MISSES; ep++) begin
    if (j_owner[ep] && (|j_ep_phase[ep][3:1]) &&
          !(rd_valid_q[ld_read_q[ep]] && !rd_ready_q[ld_read_q[ep]]))
      j_path_valid = 1'b0;
  end
end
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst) begin
    if (atomic_local_q) p_joint_path_local_excl : assert (!request_live && !ep_request_valid[0]);
    p_joint_path_ep_valid : assert (j_path_valid);
    if (fail_clear_q)
      p_joint_path_fail_owned :
      assert (rd_owned_q[fail_clear_slot_q] &&
            rd_valid_q[fail_clear_slot_q] && !rd_ready_q[fail_clear_slot_q]);
    if (path_req_q && !rd_owned_q[path_id_q]) begin
      p_joint_path_req_valid :
      assert (rd_valid_q[path_id_q] && !rd_ready_q[path_id_q] &&
            rd_kind_q[path_id_q] == ReadLoad && !rd_wait_q[path_id_q]);
      p_joint_path_req_distinct : assert (!j_path_stages[path_id_q]);
      // A non-read lookup can retain a refused offer and sample its sector.
      // Only reads use the match, and Lookup refreshes it before LookupWait.
      if (operation_q == ReadOp) p_joint_path_req_merge : assert (!merge_sector_q[path_id_q]);
    end
    p_joint_path_not_owned : assert ((j_path_stages & rd_owned_q) == '0);
    p_joint_path_not_wait : assert ((j_path_stages & rd_wait_q) == '0);
    p_joint_path_not_merge : assert ((j_path_stages & merge_sector_q) == '0);
    if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait)) begin
      if (!(shadow_q && path_hit_q))
        p_joint_path_lu_not_req : assert (!(path_req_q && path_id_q == selected_read_q));
      if (phase_q == LookupWait && !(shadow_q && path_hit_q))
        p_joint_path_lw_not_s2 : assert (!(s2_valid_q && s2_slot_q == selected_read_q));
      if ((s2_valid_q && s2_slot_q == selected_read_q) || path_owned[selected_read_q])
        p_joint_path_shadow : assert (first_lookup ? shadow_now : shadow_q);
      if (s4_valid_q && s4_slot_q == selected_read_q)
        p_joint_path_s4_hit : assert (first_lookup ? shadow_now : (shadow_q && path_hit_q));
    end
    if (active && operation_q == ReadOp && (phase_q == LocalCheck || phase_q == Acquire)) begin
      p_joint_path_not_acq :
      assert (!j_path_stages[selected_read_q] && !(path_req_q && path_id_q == selected_read_q));
    end
    if (active && phase_q == LocalCheck && operation_q == ReadOp) begin
      p_joint_path_lcheck_kind :
      assert (selected_kind_q == ReadAMO &&
            !rd_owned_q[selected_read_q] && rd_kind_q[selected_read_q] == ReadAMO &&
            rd_valid_q[selected_read_q] && !rd_ready_q[selected_read_q]);
    end
    if (active && phase_q == LocalReadReady) begin
      p_joint_path_local_kind :
      assert (atomic_q && atomic_local_q && !atomic_sc_q &&
            !rd_owned_q[atomic_read_q] && rd_kind_q[atomic_read_q] == ReadAMO &&
            rd_valid_q[atomic_read_q] && !rd_ready_q[atomic_read_q]);
    end
    if (active && phase_q == LookupWait && operation_q == ReadOp && !(shadow_q && path_hit_q)) begin
      p_joint_path_sel_kind : assert (selected_kind_q == rd_kind_q[selected_read_q]);
    end
  end
end
wire j_read_service = operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait ||
    phase_q == LocalCheck || phase_q == Acquire);
wire j_grant_service = operation_q == GrantOp && (phase_q == Lookup || phase_q == LookupWait ||
    phase_q == Freeze || phase_q == Update || phase_q == UpdateWait);
wire j_looking = phase_q == Lookup || phase_q == LookupWait;
wire j_probe_service = (operation_q == ProbeOp && (j_looking || phase_q == Update)) ||
    phase_q == ProbeReply || phase_q == ProbeAbsorb;
always_ff @(posedge i_clk)
  if (f_past_valid && !i_rst) begin
    if (fail_clear_q && !fail_owner_q)
      p_joint_reader_failed_zero :
      assert (j_owner[0] && done_q && j_ep_phase[0][4] && fail_clear_slot_q == acquisition_read_q);
    if (fail_owner_q) p_joint_reader_failed : assert (fail_clear_q);
    if (phase_q == LocalRelease && atomic_granted_q)
      p_joint_atomic_release : assert (atomic_written_q);
    if (phase_q == LocalMerge) p_joint_atomic_merge : assert (atomic_write_q);
    if (prev_idle_q) p_joint_reader_start : assert (!shadow_q && !path_hit_q);
    if (twin_owed)
      p_joint_reader_twin :
      assert (int'(twin_ep_q) < MISSES && j_ep_phase[twin_ep_q][4] && ep_store[twin_ep_q] &&
          (twin_ep_q == 0 ? !done_q : installed_q[twin_ep_q] && !ld_done_q[twin_ep_q]));
    p_joint_reply_valid : assert (!(rd_ready_q & ~rd_valid_q));
    if (grant_answer)
      p_joint_answer_slot :
      assert (rd_valid_q[fill_read_slot] && !rd_ready_q[fill_read_slot] &&
          rd_kind_q[fill_read_slot] == ReadLoad);
    if (next_lookup)
      p_joint_saved_phase :
      assert (phase_q == UpdateWait && update_done && !install_read_q && $onehot(
          {next_read_q, next_store_q, next_grant_q}
      ) && (!next_grant_q || next_grant_ep_q != 0));
    p_joint_reader_wait : assert (!(rd_owned_q & rd_wait_q));
    p_joint_reader_install :
    assert (install_read_q == (phase_q == UpdateWait && operation_q == GrantOp &&
        grant_ep_q == '0 && !selected_grant_store && !acquisition_sc_q));
    if (j_before_install[0]) p_joint_reader_zero : assert (!done_q);
    if (atomic_granted_q && !atomic_local_q) begin
      p_joint_reader_atomic : assert (|j_ep_phase[0][6:4] && !ep_store[0]);
      if (!atomic_written_q) p_joint_reader_write : assert (j_ep_phase[0][4] && !done_q);
    end
    if (active && j_grant_service) begin
      p_joint_reader_grant :
      assert (int'(grant_ep_q) < MISSES && j_ep_phase[grant_ep_q][4] &&
          grant_store_q == ep_store[grant_ep_q] &&
          (grant_ep_q == '0 ? !done_q && !atomic_granted_q :
          !installed_q[grant_ep_q] && grant_prefetch_q == ld_prefetch_q[grant_ep_q]));
    end
    // A direct GetS takes ownership while the shadow reply is outstanding.
    p_joint_direct_phase :
    assert ((!(direct_shadow_q || direct_sent_q) ||
        (phase_q == LookupWait && operation_q == ReadOp &&
         shadow_q && !path_hit_q && selected_kind_q == ReadLoad &&
         acq_ep_q != '0 && int'(acq_ep_q) < MISSES)) &&
        (!direct_shadow_q || (s3_valid_q && s3_slot_q == selected_read_q &&
         s3_line_q == lookup_addr_q[ADDR_WIDTH-1:5] && !live[acq_ep_q] &&
         !pending_q && !grant_retry_q)) &&
        (!direct_sent_q || (live[acq_ep_q] && j_owner[acq_ep_q] && |j_ep_phase[acq_ep_q][3:1] &&
         ld_line_q[acq_ep_q] == lookup_addr_q[ADDR_WIDTH-1:5] &&
         ld_read_q[acq_ep_q] == selected_read_q && rd_owned_q[selected_read_q])));
    if (j_read_service)
      p_joint_reader_selected :
      assert (rd_owned_q[selected_read_q] == direct_sent_q && !rd_wait_q[selected_read_q] &&
          (!direct_sent_q || (phase_q == LookupWait && shadow_q && acq_ep_q != '0 &&
           int'(acq_ep_q) < MISSES && j_owner[acq_ep_q] && |j_ep_phase[acq_ep_q][3:1] &&
           ld_read_q[acq_ep_q] == selected_read_q)));
    if (active) begin
      if (direct_get || (phase_q == Acquire && operation_q == ReadOp && acq_ep_q != 0))
        p_joint_reader_load : assert (rd_kind_q[selected_read_q] == ReadLoad);
      if (phase_q == Acquire && operation_q == SCOp)
        p_joint_reader_sc : assert (atomic_q && atomic_sc_q && acq_ep_q == '0 && !request_live);
      if (j_read_service && !(j_looking && shadow_q && path_hit_q))
        p_joint_reader_live : assert (rd_valid_q[selected_read_q] && !rd_ready_q[selected_read_q]);
      if (j_read_service && j_looking && shadow_q && !path_hit_q)
        p_joint_reader_shadow : assert (rd_kind_q[selected_read_q] == ReadLoad);
      if (j_probe_service)
        p_joint_probe_owner : assert (pf_fast_q || (probe_valid_q && !o_r_valid));
      if (probe_valid_q) p_joint_probe_phase : assert (phase_q == Idle || j_probe_service);
      if (cut_phase_q != CutIdle)
        p_joint_probe_cut :
        assert (probe_valid_q && probe_q.opcode == coherence_pkg::ProbeInvalidate &&
            (!o_r_valid || cut_phase_q == CutDone));
      if (phase_q == UpdateWait && (operation_q != MaintOp || |array.write_pipe_q))
        p_joint_retiring : assert (retiring == write_actions);
      if (overlap_read)
        p_joint_prepared_read :
        assert (rd_valid_q[prepared_slot_q] && !rd_ready_q[prepared_slot_q] &&
            !rd_owned_q[prepared_slot_q]);
      if (overlap_grant)
        p_joint_prepared_grant :
        assert (grant_valid && !grant_failure && !grant_is_store && grant_pick != 0 &&
            prepared_grant_addr_q == grant.addr);
      if (next_lookup)
        p_joint_successor : assert (lookup_addr_q[14:5] != update_addr_q[14:5] && !install_read_q);
      if (next_grant_q && !ld_prefetch_q[next_grant_ep_q])
        p_joint_successor_slot :
        assert (rd_valid_q[ld_read_q[next_grant_ep_q]] &&
            !rd_ready_q[ld_read_q[next_grant_ep_q]] &&
            rd_kind_q[ld_read_q[next_grant_ep_q]] == ReadLoad);
      if (next_grant_q)
        p_joint_successor_grant :
        assert (int'(next_grant_ep_q) < MISSES && next_grant_ep_q != 0 &&
            j_ep_phase[next_grant_ep_q][4] && !ep_store[next_grant_ep_q] &&
            !installed_q[next_grant_ep_q] &&
            (retiring.op != GrantOp || retiring.ep != next_grant_ep_q));
      if (next_read_q)
        p_joint_successor_read :
        assert (rd_valid_q[selected_read_q] && !rd_ready_q[selected_read_q] &&
            !rd_owned_q[selected_read_q] && !rd_wait_q[selected_read_q] &&
            rd_kind_q[selected_read_q] == ReadLoad && !path_owned[selected_read_q] &&
            !(s2_valid_q && s2_slot_q == selected_read_q) &&
            !(path_req_q && path_id_q == selected_read_q));
    end
  end

// The write lock spans both retirement cycles. A grant can be in Tags
// during the last cycle. A registered CPU request takes the port then.
always_ff @(posedge i_clk)
  if (f_past_valid && !i_rst) begin
    if (arr_tag_init)
      p_joint_walk_phase :
      assert (phase_q != Update && phase_q != Freeze && phase_q != LocalMerge &&
          phase_q != LocalWaitWrite && phase_q != LocalReadReady && phase_q != LocalCheck);
    if (active && phase_q == Lookup)
      p_joint_array_prefetch : assert (!PrefetchPort || operation_q != PrefetchOp);
    p_joint_array_reply :
    assert (array_valid == (array.phase_q == 4 || (array.phase_q == 3 && array.early_reply)));
    if (array.phase_q == 2) p_joint_array_tag_count : assert (array.count_q == 1);
    if (array.phase_q == 3 || array.phase_q == 5)
      p_joint_array_delay : assert (array.count_q == 1 || array.count_q == 2);
    if (active && !(o_fatal && operation_q == AtomicWriteOp)) begin
      if (phase_q == LookupWait && !prefetch_fast)
        p_joint_array_wait :
        assert (array.phase_q == 2 || array.phase_q == 3 || array.phase_q == 4);
        else
          p_joint_array_idle :
          assert (next_grant_q ? array.phase_q == 2 :
            array.phase_q == 0 || array.phase_q == 1 || array.phase_q == 5);
    end
    if (Overlap && |array.write_pipe_q) begin
      p_joint_locked :
      assert (array.phase_q == 1 || (array.phase_q == 2 && update_done &&
          array.set_q != array.write_set_q));
      if (active && phase_q == UpdateWait)
        p_joint_locked_addr : assert (array.write_set_q == update_addr_q[14:5]);
    end
  end
// An accepted update owns its complete payload until the retirement edge.
// Check the head from the pre-credit owner and the G handshakes on that edge.
wire [2:0] j_head = store_head_index + 3'(store_pop);
wire [EpSlots-1:0] j_kept = store_valid[j_head] && store_acquired[j_head] ?
    EpSlots'(1) << store_ep[j_head] : '0;
wire [EpSlots-1:0] j_new = store_acquire && store_selected_q == j_head ?
    EpSlots'(1) << acq_ep_q : j_kept;
wire [EpSlots-1:0] j_pending = (ep_grant_valid & ~ep_grant_ready) |
    (ep_g_ready & {EpSlots{i_g_valid}});
wire j_wait = |(j_pending & ep_store & j_new);
wire j_owned_write = j_fire && operation_q != MaintOp;
wire j_refuse = j_offer && !update_ready;
wire j_blocked = j_refuse && array.phase_q == 1 && array.write_pipe_q == 0;
wire j_grant = j_w1 && overlap_grant && array.request_fire && grant_valid && grant_pick != 0 &&
    !array.locked_set && !grant_bypass && grant_bypass_clear == 0;
wire j_next_g = j_w2 && next_grant_q && !array.i_req_valid && !array.request_fire &&
    live[next_grant_ep_q] && !ep_install[next_grant_ep_q];
wire j_next_r = j_w2 && next_read_q && array_ready && array.request_fire && !array.locked_set;
wire j_next_s = j_w2 && next_store_q && array_ready && array.request_fire && !array.locked_set;
wire j_started = j_running && phase_q == LookupWait && !next_lookup;
wire j_fast_lookup = j_running && phase_q == Lookup && pf_fast_q && pf_reply_q && o_r_valid &&
    !array.i_req_valid && !array.request_fire;
wire j_ack = o_r_valid && i_r_ready;
wire j_turn = active && local_ready && (!pf_reply_q || pf_fast_q ||
    (phase_q == Idle && probe_priority));
logic j_drain2, j_drain3, j_fuse, j_trained, j_pair;
logic j_stopped, j_stop_token, j_stop_reply;
logic j_preserved;
logic [3:0] j_overwritten;
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    j_stopped <= 1'b0;
    j_stop_token <= 1'b0;
    j_stop_reply <= 1'b0;
    j_preserved <= 1'b0;
    j_overwritten <= '0;
  end else begin
    if (active && i_fatal_stop) begin
      j_stop_token <= |array.write_pipe_q;
      j_stop_reply <= pf_reply_q && o_r_valid && !i_r_ready;
    end
    if (f_past_valid && !active && i_fatal_stop && $past(!i_rst && active && i_fatal_stop))
      j_stopped <= 1'b1;
    if (j_masked && update_addr_q[14:5] == j_set) begin
      if (update_mask_q[j_lane]) j_overwritten[way_q] <= 1'b1;
      else if (j_overwritten[way_q]) j_preserved <= 1'b1;
    end
  end
end
logic [5:0] j_tid;
logic [31:0] j_sector;
// Separate an already acquired head from a same-cycle acquisition.
wire [EpSlots-1:0] j_kept_head;
for (genvar ep = 0; ep < EpSlots; ep++) begin : gen_joint_head
  assign j_kept_head[ep] = store_valid[store_grant_index] &&
        store_acquired[store_grant_index] && store_ep[store_grant_index] == EpBits'(ep);
end
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    j_history <= '0;
    j_stall <= '0;
    j_drain2 <= 1'b0;
    j_drain3 <= 1'b0;
    j_fuse <= 1'b0;
    j_trained <= 1'b0;
    j_pair <= 1'b0;
  end else begin
    j_history <= {j_history[1:0], j_running};
    j_stall   <= {j_stall[1:0], pf_reply_q && o_r_valid && !i_r_ready};
    if (j_offer && !update_ready) begin
      if (j_blocked && array.hp2_valid_q && array.hp2_set_q == update_addr_q[14:5])
        j_drain2 <= 1'b1;
      if (j_blocked && array.hp3_valid_q && array.hp3_set_q == update_addr_q[14:5])
        j_drain3 <= 1'b1;
      if (eviction_update) j_fuse <= 1'b1;
    end
    if (j_fire) begin
      j_drain2 <= 1'b0;
      j_drain3 <= 1'b0;
      j_fuse   <= 1'b0;
    end
    if (probe_capture && (j_snap || j_read)) j_trained <= pf_verdict;
    if (probe_capture && j_read && probe_in.reason == coherence_pkg::Replace) begin
      j_tid <= probe_in.tid;
      j_sector <= probe_in.addr;
      j_pair <= !probe_in.addr[5];
    end
  end
  if (f_past_valid && !i_rst) begin
    // A reserved array phase would restart the walk at an arbitrary set.
    p_joint_array_phase : assert (array.phase_q <= 4'd5);
`ifdef JOINT_OVERLAP
    p_joint_write_pipe :
    assert (array.write_pipe_q == {array.f_first_q, array.f_commit_q} && $onehot0(
        array.write_pipe_q
    ));
    if (|array.write_pipe_q) p_joint_write_lock : assert (array.write_set_q == array.f_locked_q);
`endif
    p_joint_shape :
    assert (Overlap == WRITE_OVERLAP && array.Overlap == Overlap &&
        ProbeFilterActive == (PROBE_FILTER == 2) && FilterEntries == MISSES + 10);
    p_joint_amo : assert (amo_waiting == (|j_amo));
    p_joint_atomic_id : assert (atomic_read_onehot_q == (8'd1 << atomic_read_q));
    // Only ordinary loads use the hit path. A ready reply gives local work
    // an Idle selection before another probe can take that turn.
    p_joint_path : assert (f_path_slots_ok);
    if (path_req_q) p_joint_path_kind : assert (rd_kind_q[path_id_q] == ReadLoad);
    if (local_turn_q) p_joint_idle_turn : assert (phase_q == Idle && !probe_valid_q);
    if (active && f_pf_passed_q) p_joint_open : assert (f_pf_open);
    if (o_r_valid && !pf_reply_q) p_joint_full_reply : assert (probe_valid_q && phase_q == Idle);
    if (pf_reply_q)
      p_joint_filter_reply :
      assert (o_r_valid && !probe_valid_q && probe_q.opcode != coherence_pkg::ProbeInvalidate);
    // A stopped controller may retain the canceled lookup after R drains.
    if (pf_skip_q)
      p_joint_fast :
      assert ((!active || pf_reply_q) && phase_q == Lookup && operation_q == ProbeOp);
    p_joint_array :
    assert (arr_tag_update == j_fire && array.update_fire == j_fire &&
        array.request_fire == (array_ready && array_req_valid) && !(probe_capture && j_fire));
    p_joint_class :
    assert (pf_eligible == j_eligible && pf_verdict == (j_eligible && pf_clear) &&
        pf_take == (PROBE_FILTER == 2 && probe_capture && j_trained && j_eligible && pf_clear) &&
        pf_defer_q == (PROBE_FILTER == 2 && j_trained));
    p_joint_exclusive : assert ($onehot0({overlap_grant, overlap_read, overlap_store}));
    if (!Overlap)
      p_joint_serial :
      assert (!overlap_window && !next_lookup && !overlap_grant && !overlap_read && !overlap_store);
    if ($past(i_rst)) begin
      c_joint_restart : cover ($past(f_past_valid && j_stopped) && active && !next_lookup);
      c_joint_restart_token :
      cover ($past(
          f_past_valid && j_stopped && j_stop_token
      ) && active && !next_lookup && !update_done && !arr_tag_update);
      if (ProbeFilterActive)
        c_joint_restart_reply :
        cover ($past(
            f_past_valid && j_stopped && j_stop_reply
        ) && active && !pf_reply_q && !o_r_valid && !probe_valid_q);
      p_joint_reset :
      assert (active && arr_tag_init && !update_done && !write_commit &&
          !next_lookup && !pf_skip_q && !pf_reply_q);
    end else begin
      p_joint_head :
      assert (store_grant_head_q == $past(j_new) && store_grant_head_waiting == $past(j_wait));
      if ($past(j_owned_write) && Overlap && active) begin
        p_joint_snapshot :
        assert (retiring == $past(
            write_actions
        ) && $stable(
            {update_addr_q, way_q, state_q, image_q, update_mask_q, grant_q}
        ));
      end
      if (j_w1 && operation_q != MaintOp) p_joint_first : assert ($past(j_masked) && !next_lookup);
      if (j_w2 && $past(j_w1) && operation_q != MaintOp)
        p_joint_second :
        assert ($stable(
            {retiring, update_addr_q, way_q, state_q, image_q, update_mask_q, grant_q}
        ));
      if ($past(j_grant) && active)
        p_joint_grant_packet :
        assert (j_next_g && next_grant_ep_q == $past(
            grant_pick
        ) && ep_grant[next_grant_ep_q] == $past(
            grant
        ));
      if ($past(overlap_read) && active)
        p_joint_saved_read : assert (j_next_r && array.request_addr == $past(prepared_read_addr_q));
      if ($past(overlap_store) && active)
        p_joint_saved_store : assert (j_next_s && array.request_addr == $past(pending_addr_q));
      if (j_refuse) p_joint_no_event : assert (!arr_tag_update && array.tag_we == '0);
      if (Overlap && j_offer && array.phase_q == 1 && array.hp_set == update_addr_q[14:5])
        p_joint_park : assert (!array.hp_take && array.bank_raddr != array.hp_set);
      if ($past(pf_take))
        p_joint_packet : assert (o_r_valid && o_r == $past(j_reply) && pf_reply_q && pf_fast_q);
      if ($past(pf_reply_q && !i_r_ready))
        p_joint_stall : assert (pf_reply_q && o_r_valid && $stable(o_r));
      if (pf_reply_q)
        p_joint_exclusion : assert (!probe_capture && !overlap_window && !store_continue);
      if ($past(j_ack)) p_joint_turn : assert (local_turn_q == $past(j_turn));
      if ($past(j_offer && !update_ready) && active)
        p_joint_retry :
        assert (j_offer && $stable({update_addr_q, way_q, state_q, image_q, update_mask_q}));
      if (j_w1 || j_w2)
        p_joint_retire :
        assert (!j_fire && store_pop == (write_commit && retiring.pop) &&
            grant_install == (write_commit && retiring.op == GrantOp) &&
            twin_install == (write_commit && retiring.op == TwinOp));
    end
    if (probe_capture)
      p_joint_cut :
      assert (o_cut_admit_valid == (probe_in.opcode == coherence_pkg::ProbeInvalidate));
    c_joint_payload :
    cover (j_running && &j_history && $past(
        j_allocate, 2
    ) && $past(
        j_allocate
    ) && $past(
        i_read_id
    ) != $past(
        i_read_id, 2
    ) && $past(
        i_address[4:3]
    ) != $past(
        i_address[4:3], 2
    ) && rd_write_mask[$past(
        i_read_id
    )] && rd_write_payload == $past(
        j_payload
    ) && rd_stored_payload_flat[42*$past(
        i_read_id, 2
    )+:42] == $past(
        j_payload, 2
    ));
    c_joint_bytes : cover (j_running && |j_overwritten && j_preserved);
    c_joint_reuse :
    cover (j_running && &j_history && $past(
        o_read_valid && i_read_ready
    ) && j_allocate && i_read_id == $past(
        o_read_id
    ));
    c_joint_head : cover (j_running && store_pop && |(grant_arriving & j_kept_head));
    c_joint_survive :
    cover (j_running && store_pop && |(ep_grant_valid & ~ep_grant_ready & j_kept_head));
    c_joint_acquire : cover (j_running && store_acquire && store_selected_q == store_grant_index);
    c_joint_tag :
    cover (j_running && &j_history && $past(
        j_fire && !(|update_mask_q), 2
    ) && $past(
        update_done && array.write_pipe_q == 1
    ) && !update_done);
    c_joint_fuse : cover (j_running && j_fire && eviction_update);
    c_joint_check :
    cover (j_running && probe_capture && probe_in.opcode == coherence_pkg::CheckSC &&
        !pf_take && !o_cut_admit_valid);
    c_joint_invalidate : cover (j_running && probe_capture && o_cut_admit_valid && !pf_take);
    c_joint_push : cover (j_running && probe_capture && store_push && j_page == i_address[31:12]);
    if (HOME_LINE_BYTES == 64)
      c_joint_sector :
      cover (j_running && probe_capture && j_read && j_pair &&
          probe_in.reason == coherence_pkg::Replace && probe_in.tid == j_tid &&
          probe_in.addr == j_sector + 32);
    else c_joint_sector32 : cover (j_running && probe_capture && j_read);
    if (Overlap) begin
      c_joint_grant :
      cover (j_started && operation_q == GrantOp && !grant_answered_q && &j_history && $past(
          j_next_g
      ) && $past(
          j_grant, 2
      ) && $past(
          j_masked, 3
      ) && grant_ep_q == $past(
          grant_pick, 2
      ) && grant_q == $past(
          grant, 2
      ));
      c_joint_store :
      cover (j_started && operation_q == StoreOp && &j_history && $past(
          j_next_s
      ) && $past(
          j_w1 && overlap_store && !array.request_fire, 2
      ) && $past(
          j_masked, 3
      ));
      c_joint_read :
      cover (j_started && operation_q == ReadOp && &j_history && $past(
          j_next_r
      ) && $past(
          j_w1 && overlap_read && !array.request_fire, 2
      ) && $past(
          j_masked, 3
      ));
      c_joint_lock :
      cover (j_w2 && !next_grant_q && $past(
          j_w1 && overlap_window &&
          prepared_grant_q && grant_valid && array.locked_set && !array_ready &&
          !overlap_grant && !grant_accept
      ) && $past(
          j_masked, 2
      ));
      c_joint_park :
      cover (j_running && j_blocked && array.hp_set == update_addr_q[14:5] &&
          array.bank_raddr != array.hp_set && !array.hp_take);
      c_joint_different :
      cover (j_running && j_fire && array.hp_take && array.hp_set != update_addr_q[14:5]);
      c_joint_hint :
      cover (j_running && j_blocked && array.hp2_valid_q &&
          array.hp2_no_touch_q && array.hp2_set_q == update_addr_q[14:5]);
      c_joint_drain2 : cover (j_running && j_fire && j_drain2);
      c_joint_drain3 : cover (j_running && j_fire && j_drain3);
      c_joint_retry : cover (j_running && j_fire && j_fuse && phase_q == Update);
      // The first reset has no preceding write. Require a sampled cycle
      // before the reset so the two-cycle lookback has real history.
      c_joint_abort :
      cover ($past(
          f_past_valid && i_rst && array.write_pipe_q == 2'b10
      ) && $past(
          j_masked && j_running, 2
      ) && !update_done && !next_lookup && !write_commit && arr_tag_init);
      c_joint_stop : cover (j_running && i_fatal_stop && |array.write_pipe_q);
    end else begin
      c_joint_serial :
      cover (j_running && update_ready && write_commit && !next_lookup && $past(
          array.phase_q == 5 && !update_ready && !write_commit
      ) && $past(
          j_masked && operation_q != ProbeOp, 2
      ));
    end
    if (PROBE_FILTER == 2) begin
      c_joint_train : cover (j_running && probe_capture && !j_trained && pf_verdict && !pf_take);
      c_joint_recheck : cover (j_running && pf_take && j_trained && !probe_launch);
      c_joint_fast_snapshot :
      cover (j_running && phase_q == Idle && !pf_fast_q && $past(
          j_fast_lookup
      ) && $past(
          pf_take && j_snap && !probe_launch, 2
      ));
      c_joint_fast_read :
      cover (j_running && phase_q == Idle && !pf_fast_q && $past(
          j_fast_lookup
      ) && $past(
          pf_take && j_read && !probe_launch, 2
      ));
      c_joint_veto :
      cover (j_running && phase_q == Lookup && !pf_fast_q && array.request_fire && $past(
          j_veto && !pf_verdict && !probe_launch
      ));
      c_joint_stall : cover (j_running && &j_stall && pf_reply_q && phase_q != Idle && j_ack);
      c_joint_early : cover (j_running && pf_fast_q && j_ack && local_ready);
      c_joint_priority :
      cover (j_running && pf_reply_q && !pf_fast_q && j_ack && local_ready &&
          phase_q == Idle && probe_priority);
      c_joint_late :
      cover (j_running && pf_reply_q && !pf_fast_q && j_ack && local_ready &&
          phase_q == Idle && !probe_priority);
      c_joint_stop_reply : cover (j_running && i_fatal_stop && pf_reply_q && !i_r_ready);
    end else begin
      p_joint_off : assert (!pf_skip_q && !pf_reply_q && !pf_take);
      c_joint_full : cover (j_running && probe_valid_q && o_r_valid && i_r_ready);
    end
  end
end
