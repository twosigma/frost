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

module coherence_l1d_put_formal #(
    parameter bit OVERLAP  = 1'b1,
    parameter bit WITHDRAW = 1'b0,
    parameter bit WITNESS  = 1'b0
) (
    input logic i_clk,
    input logic [255:0] reset_freeze,
    input logic [255:0] reset_put0,
    input logic [255:0] reset_put1,
    input logic i_reset_present,
    input logic i_rst,
    input logic i_ready,
    input logic i_stop,
    input logic i_read,
    input logic [2:0] i_id,
    input logic [1:0] i_kind,
    input logic [2:0] i_size,
    input logic [1:0] i_tag,
    input logic [31:0] i_addr,
    input logic [7:0] i_mask,
    input logic [63:0] i_data,
    input logic i_atomic,
    input logic i_sc,
    input logic i_zero,
    input logic i_more,
    input logic i_next,
    input logic [1:0] i_write_tag,
    input logic i_protected,
    input logic i_sc_valid,
    input logic [31:0] i_sc_addr,
    input logic [2:0] i_sc_size,
    input logic [1:0] i_sc_tag,
    input logic i_commit,
    input logic i_sc_ready,
    input logic i_reserved,
    input logic [31:0] i_reserved_addr,
    input logic [2:0] i_reserved_size,
    input logic i_maint,
    input logic i_line,
    input logic [31:0] i_maint_addr,
    input logic i_admit,
    input logic i_clean,
    input logic i_inval,
    input logic [2:0] i_d_ready,
    input logic i_p_valid,
    input logic [61:0] i_p,
    input logic i_r_ready,
    input logic i_w_ready,
    input logic i_wa_valid,
    input logic [42:0] i_wa,
    input logic i_g_valid,
    input logic [306:0] i_g,
    input logic [2:0] i_c_ready,
    input logic i_u_valid,
    input logic [46:0] i_u
);
  `FROST_COHERENCE_TYPES(32)
  logic seen = 1'b0;
  logic rst, zero, maint, line_req, store_ready;
  logic p_valid, p_ready, r_valid, r_ready, w_valid, w_ready, wa_valid, wa_ready;
  logic g_valid, g_ready, u_valid, u_ready;
  logic [2:0] d_valid, c_valid;
  logic [31:0] addr;
  logic [7:0] mask;
  logic [63:0] data;
  coh_p_t p;
  coh_r_t r;
  coh_w_t w;
  coh_wa_t wa;
  coh_g_t g;
  coh_u_t u;
  coh_d_t [2:0] d;
  coh_c_t [2:0] c;

  coherence_l1d #(
      .CACHE_BYTES(64),
      .WAYS(1),
      .TAG_BITS(2),
      .MISSES(3),
      .STORE_RECORDS(4),
      .WITHDRAW_ABSORBED_W(WITHDRAW),
      .WRITE_OVERLAP(OVERLAP)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(!WITNESS && i_stop),
      .i_read_valid(!WITNESS && i_read),
      .i_read_id(i_id),
      .i_read_kind(i_kind),
      .i_read_size(i_size),
      .i_read_tag(i_tag),
      .i_address(addr),
      .i_read_ready(WITNESS || i_ready),
      .o_store_ready(store_ready),
      .i_write_mask(mask),
      .i_write_data(data),
      .i_write_atomic(!WITNESS && i_atomic),
      .i_write_sc(!WITNESS && i_sc),
      .i_write_zero(zero),
      .i_write_more(!WITNESS && i_more),
      .i_next_same(!WITNESS && i_next),
      .i_write_tag(WITNESS ? '0 : i_write_tag),
      .i_atomic_protected(WITNESS || i_protected),
      .i_sc_valid(!WITNESS && i_sc_valid),
      .i_sc_address(i_sc_addr),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(!WITNESS && i_commit),
      .i_sc_result_ready(WITNESS ? seen : i_sc_ready),
      .i_reservation_valid(!WITNESS && i_reserved),
      .i_reservation_addr(i_reserved_addr),
      .i_reservation_size(i_reserved_size),
      .i_maint_valid(maint),
      .i_maint_line(line_req),
      .i_maint_address(WITNESS ? 32'h80000040 : i_maint_addr),
      .i_cut_admit_ready(WITNESS ? seen : i_admit),
      .i_cut_admit_clean(WITNESS || i_clean),
      .i_cut_inval_done(WITNESS || i_inval),
      .o_d_valid(d_valid),
      .i_d_ready(WITNESS ? {3{seen}} : i_d_ready),
      .o_d(d),
      .i_p_valid(p_valid),
      .o_p_ready(p_ready),
      .i_p(p),
      .o_r_valid(r_valid),
      .i_r_ready(r_ready),
      .o_r(r),
      .o_w_valid(w_valid),
      .i_w_ready(w_ready),
      .o_w(w),
      .i_wa_valid(wa_valid),
      .o_wa_ready(wa_ready),
      .i_wa(wa),
      .i_g_valid(g_valid),
      .o_g_ready(g_ready),
      .i_g(g),
      .o_c_valid(c_valid),
      .i_c_ready(WITNESS ? {3{seen}} : i_c_ready),
      .o_c(c),
      .i_u_valid(u_valid),
      .o_u_ready(u_ready),
      .i_u(u)
  );

  // The endpoint resets a packed packet. Only bits [256:1] are data.
  (* keep *) wire [291:0] reset_packet0, reset_packet1;
  assign reset_packet0 = {35'b0, reset_put0, 1'b0};
  assign reset_packet1 = {35'b0, reset_put1, 1'b0};
  always_ff @(posedge i_clk) if (rst) seen <= 1'b1;

  localparam logic [3:0] Idle = 0, Lookup = 1, LookupWait = 2, Freeze = 4,
      Update = 5, UpdateWait = 6, ProbeAbsorb = 7, ProbeReply = 8;
  localparam logic [3:0] StoreOp = 1, GrantOp = 2, ProbeOp = 3, MaintOp = 4, TwinOp = 9;
  wire lookup = dut.active && dut.phase_q == LookupWait && dut.array_valid;
  wire dirty = !dut.array_hit && dut.array_state == coherence_pkg::Modified &&
      !dut.array_home_current;
  wire grant = lookup && dut.operation_q == GrantOp && dut.array_available && dirty;
  wire twin = lookup && dut.operation_q == TwinOp && dirty;
  wire maintenance = lookup && dut.operation_q == MaintOp &&
      dut.array_state == coherence_pkg::Modified && (!dut.maint_line_q || dut.array_hit);
  wire capture = grant || twin || maintenance;

  // Reconstruct entry from the response, independently of the Freeze state
  // and packet. The obligation lasts until the destination takes the row.
  coh_w_t row;
  logic owed;
  logic [1:0] can_take, take, present, live, absorbed, ack_ready;
  coh_w_t [1:0] packet;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      owed <= 0;
      row  <= '0;
    end else if (capture) begin
      owed <= 1;
      row.hart <= 0;
      row.epoch <= 0;
      row.put_id <= twin ? dut.twin_wb_slot :
          grant && dut.grant_ep_q == 0 ? dut.reserved_wb_q : dut.wb_free_slot;
      row.addr <= dut.array_addr;
      row.data <= dut.array_data;
      row.maintenance <= maintenance;
    end else if (|take) owed <= 0;
  end

  // A resetful endpoint per slot and a separate round-robin selector.
  // Neither payload input comes from a DUT freeze or Put register.
  logic selected, choice, turn;
  wire offer = dut.active && selected && present[choice] && !(WITHDRAW && absorbed[choice]);
  always_ff @(posedge i_clk) begin
    if (rst) begin
      selected <= 0;
      choice <= 0;
      turn <= 0;
    end else if (!selected && |present) begin
      selected <= 1;
      choice   <= present[turn] ? turn : !turn;
    end else if (selected && (!present[choice] || (offer && w_ready) ||
        (wa_valid && (|ack_ready) && wa.absorbed && wa.put_id == choice))) begin
      selected <= 0;
      turn <= !choice;
    end
  end

  // Match from the resetful live addresses, with slot zero winning a tie.
  // Remember that generation even if WA retires its slot during the lookup.
  wire [31:0] probe_addr = dut.probe_capture ? p.addr : dut.probe_q.addr;
  wire match0 = live[0] && packet[0].addr == probe_addr;
  wire match1 = live[1] && packet[1].addr == probe_addr;
  wire hit = match0 || match1;
  wire slot = !match0 && match1;
  wire start = dut.active && dut.phase_q == Idle &&
      ((dut.probe_capture && p.opcode != coherence_pkg::CheckSC) ||
       (dut.probe_valid_q && !r_valid));
  wire respond = lookup && dut.operation_q == ProbeOp;
  // Follow the canceled Lookup separately from its response. A stopped
  // controller can hold the phase after R accepts the filter answer.
  logic matched, owner, copied, reply_valid, filtered, canceled;
  logic [255:0] snapshot, reply;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      matched <= 0;
      owner <= 0;
      snapshot <= 0;
      copied <= 0;
      reply <= 0;
      reply_valid <= 0;
      filtered <= 0;
      canceled <= 0;
    end else begin
      if (start) begin
        matched <= hit;
        owner <= slot;
        snapshot <= packet[slot].data;
        copied <= 0;
        reply <= 0;
      end else if (respond) begin
        copied <= matched;
        reply  <= matched ? snapshot : dut.array_data;
      end
      if (dut.active) canceled <= dut.pf_take;
      if (dut.pf_take) filtered <= 1;
      else if (r_ready) filtered <= 0;
      if (dut.probe_reply_start || dut.pf_take) reply_valid <= 1;
      else if (r_ready) reply_valid <= 0;
    end
  end

  for (genvar s = 0; s < 2; s++) begin : gen_slot
    wire send = dut.active && owed && row.put_id == 1'(s);
    assign take[s] = send && can_take[s];
    wire accept = selected && choice == 1'(s) && w_ready;
    wire absorb = dut.active && dut.phase_q == ProbeAbsorb && owner == 1'(s);
    logic cancel, fatal, absorb_ready;
    coherence_put_endpoint #(
        .SLOT(s)
    ) reference (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_epoch(1'b0),
        .i_freeze_valid(send),
        .o_freeze_ready(can_take[s]),
        .i_freeze(row),
        .o_w_valid(present[s]),
        .i_w_ready(accept),
        .o_w(packet[s]),
        .i_absorb_valid(absorb),
        .o_absorb_ready(absorb_ready),
        .i_absorb_tid(dut.probe_q.tid),
        .i_absorb_addr(dut.probe_q.addr),
        .i_absorb_epoch(dut.probe_q.epoch),
        .o_absorbed(absorbed[s]),
        .i_wa_valid(wa_valid),
        .o_wa_ready(ack_ready[s]),
        .i_wa(wa),
        .o_cancel_valid(cancel),
        .o_live(live[s]),
        .o_fatal(fatal)
    );
    coh_w_t frozen;
    assign frozen = dut.gen_put[s].put.frozen_q;
    wire  actual_take = dut.gen_put[s].put.i_freeze_valid && dut.gen_put[s].put.o_freeze_ready;
    logic written;
    always_ff @(posedge i_clk) begin
      if (rst) written <= 0;
      else if (take[s]) written <= 1;
      if (seen) begin
        p_take : assert (actual_take == take[s]);
        if (actual_take) p_input : assert (owed && dut.gen_put[s].put.i_freeze == row);
        p_key :
        assert ({dut.gen_put[s].put.phase_q, dut.gen_put[s].put.absorb_tid_q} ==
            {reference.phase_q, reference.absorb_tid_q});
        p_control :
        assert ({dut.wb_live[s], dut.wb_valid[s], dut.wb_absorbed[s], dut.wb_wa_ready[s],
                 dut.wb_fatal[s], dut.gen_put[s].put.o_cancel_valid, dut.wb_absorb_ready[s]} ==
            {live[s], present[s], absorbed[s], ack_ready[s], fatal, cancel, absorb_ready});
        p_header :
        assert (dut.gen_put[s].put.ack_addr_q == frozen.addr &&
            reference.ack_addr_q == reference.frozen_q.addr &&
            {frozen.hart, frozen.put_id, frozen.epoch, frozen.addr, frozen.maintenance} ==
            {packet[s].hart, packet[s].put_id, packet[s].epoch, packet[s].addr,
             packet[s].maintenance});
        if (live[s]) p_owned : assert (written && dut.wb[s] == packet[s]);
        if (written) p_since_capture : assert (frozen == packet[s]);
        if ($past(!rst && actual_take))
          p_capture : assert (present[s] && frozen == $past(dut.gen_put[s].put.i_freeze));
        if ($past(!rst && live[s])) p_hold : assert ($stable(frozen));
        if (absorb && present[s] && accept && !absorbed[s])
          p_w_wins : assert (!dut.absorb_go && !absorb_ready);
      end
    end
  end

  if (!WITNESS) begin : gen_proof
    // The first sample resets arbitrary state. Subsequent resets, including
    // consecutive pulses and collisions with a live offer, are unrestricted.
    assign rst = !seen || i_rst;
    assign zero = i_zero;
    assign mask = i_mask;
    assign addr = i_addr;
    assign data = i_data;
    assign maint = i_maint;
    assign line_req = i_line;
    assign p_valid = i_p_valid;
    assign p = i_p;
    assign r_ready = i_r_ready;
    assign w_ready = i_w_ready;
    assign wa_valid = i_wa_valid;
    assign wa = i_wa;
    assign g_valid = i_g_valid;
    assign g = i_g;
    assign u_valid = i_u_valid;
    assign u = i_u;

  end else begin : gen_witness
    `include "coherence_l1d_put_cover.svh"
  end

  // Data-bearing responses have completed a bank read. Track the request
  // class through Tags and Data, including a grant launched one cycle
  // before UpdateWait retires its predecessor.
  localparam logic [3:0] Tags = 2, Data = 3, Reply = 4;
  wire victim_lookup = dut.phase_q == LookupWait &&
      (dut.operation_q == GrantOp || dut.operation_q == TwinOp || dut.operation_q == MaintOp);
  wire in_array = dut.array.phase_q == Tags || dut.array.phase_q == Data ||
      dut.array.phase_q == Reply;
  wire needs_bank = victim_lookup || (dut.next_grant_q && dut.update_done);
  always_ff @(posedge i_clk)
    if (seen) begin
      p_way : assert (!dut.maint_way_q && (!dut.array.visit_q || !dut.array.visit_way_q));
      p_response_phase :
      assert (!dut.array_valid || dut.array.phase_q == Reply ||
          (dut.array.phase_q == Data && dut.array.early_reply));
      p_successor : assert (!dut.next_lookup || dut.phase_q == UpdateWait);
      p_launch : assert (!dut.next_grant_q || dut.array.phase_q == Tags);
      if (dut.array.write_pipe_q[1])
        p_write_pipe : assert (!dut.next_lookup && dut.operation_q != 0);
      // A reused way can enter Update directly from Lookup. Carry the
      // writer invariant back through that edge for the induction step.
      if (dut.phase_q == Freeze || dut.phase_q == Update || dut.store_reuse_q)
        p_writer : assert (dut.store_reuse_q ? dut.operation_q == StoreOp : dut.operation_q != 0);
      if (needs_bank && in_array) begin
        p_bank :
        assert (dut.array.bank_owner_q && !dut.array.tags_only_q &&
            !dut.array.skip_data_q && !dut.array.hit_data_q && !dut.array.modified_data_q);
        if (dut.operation_q == MaintOp) p_visit : assert (!dut.array.victim_data_q);
        if (dut.array.phase_q != Tags) p_data_read : assert (dut.array.data_valid_q);
        if (dut.array.phase_q == Reply && !dut.array.early_reply)
          p_clean : assert (!dut.f_row_tainted);
      end
      if (capture) p_row : assert (dut.array_data_valid && !dut.f_row_tainted);
      p_phase : assert ((dut.phase_q == Freeze) == owed);
      if (owed) p_row_packet : assert (dut.freeze == row);
      if ($past(!rst && grant))
        p_grant : assert (owed && dut.freeze_data_q == $past(dut.array_data));
      if ($past(!rst && twin)) p_twin : assert (owed && dut.freeze_data_q == $past(dut.array_data));
      if ($past(!rst && maintenance))
        p_maintenance : assert (owed && dut.freeze_data_q == $past(dut.array_data));
      if ($past(!rst && owed && !(|take))) p_wait : assert (owed && $stable(dut.freeze));
      if ($past(!rst && |take))
        p_handoff : assert (dut.phase_q == Update || dut.phase_q == UpdateWait);

      p_selector :
      assert ({dut.wb_selected_q, dut.wb_select_q, dut.wb_next_q} == {selected, choice, turn});
      if ($past(!rst && selected && !present[choice])) p_stale : assert (!dut.wb_selected_q);
      p_offer : assert (w_valid == offer);
      if (offer || w_valid) p_w : assert (live[choice] && w == packet[choice]);
      p_ack : assert (wa_ready == (|ack_ready));
      p_absorb : assert (dut.absorb_go == dut.wb_absorb_ready[dut.probe_put_q]);
      p_match : assert ({dut.wb_match, dut.wb_match_slot} == {hit, slot});
      p_probe : assert ({dut.probe_absorbed_q, dut.probe_put_q} == {matched, owner});
      if (matched && dut.operation_q == ProbeOp &&
          (dut.phase_q == Lookup || dut.phase_q == LookupWait))
        p_generation : assert (dut.probe_put.data == snapshot);
      if ($past(!rst && respond && matched))
        p_copy : assert (dut.reply_q.data_valid && dut.reply_q.data == $past(snapshot));
      p_reply : assert ({dut.reply_q.absorbed, dut.reply_q.data} == {copied, reply});
      if (copied) p_snapshot : assert (matched && dut.reply_q.put_id == owner && reply == snapshot);
      if (dut.operation_q == ProbeOp)
        p_probe_phase :
        assert (dut.phase_q == Idle || dut.phase_q == Lookup || dut.phase_q == LookupWait ||
            dut.phase_q == Update || dut.phase_q == ProbeAbsorb || dut.phase_q == ProbeReply);
      if ((dut.operation_q == ProbeOp &&
           (dut.phase_q == Lookup || dut.phase_q == LookupWait || dut.phase_q == Update)) ||
          dut.phase_q == ProbeAbsorb || dut.phase_q == ProbeReply)
        p_busy : assert (canceled ? !dut.probe_valid_q : dut.probe_valid_q);
      p_filter_phase :
      assert (dut.pf_skip_q == canceled && (!canceled || (dut.phase_q == Lookup &&
          dut.operation_q == ProbeOp && !dut.array_req_valid && !matched)));
      p_filter_reply :
      assert (dut.pf_reply_q == filtered && (!filtered || (r_valid && !dut.probe_valid_q &&
          r.opcode == coherence_pkg::ProbeAck && r.state == coherence_pkg::Invalid &&
          !r.data_valid && !r.absorbed && r.data == 0)));
      p_r_valid : assert (r_valid == reply_valid);
      if (r_valid || reply_valid) begin
        p_r : assert (r.data == reply && r.absorbed == copied);
        p_owner :
        assert (filtered ? !dut.probe_valid_q : (dut.phase_q == Idle && dut.probe_valid_q));
      end
      if ($past(!rst && r_valid && !r_ready)) p_r_hold : assert (r_valid && $stable(r));
      if ($past(rst)) begin
        p_free_reset :
        assert ({dut.freeze_data_q, dut.gen_put[0].put.frozen_q, dut.gen_put[1].put.frozen_q} ==
            $past(
            {reset_freeze, reset_packet0, reset_packet1}
        ));
        p_empty :
        assert (dut.phase_q == Idle && !dut.freeze_slot_q && !dut.freeze_maintenance_q &&
            dut.freeze_addr_q == 0 && !dut.wb_selected_q && !dut.wb_select_q &&
            !dut.wb_live && !dut.probe_valid_q && !dut.probe_absorbed_q &&
            !dut.probe_put_q && !r_valid && r == 0);
      end
    end
endmodule
