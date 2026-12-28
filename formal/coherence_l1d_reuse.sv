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

// Two lines in the same set hold different Modified ways. Alternate A, B,
// A and combine a fourth write into A when retiring B seals its successor.
// A probe offered during reuse sees the merged image. Read both lines back.
module coherence_l1d_reuse (
    input logic i_clk,
    input logic i_invalidate,
    input logic [1:0] i_probe_delay,
    input logic [2:0] i_slot,
    input logic [63:0] i_data,
    input logic [7:0] i_mask
);
  `FROST_COHERENCE_TYPES(32)
  localparam logic [31:0] AddrA = 32'h8000_0000;
  localparam logic [31:0] AddrB = 32'h8000_0040;
  logic [6:0] cycle = '0;
  wire rst = cycle == 0;
  logic invalidate;
  logic [1:0] delay_q;
  logic [2:0] slot_q;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    if (rst) begin
      invalidate <= i_invalidate;
      delay_q <= i_probe_delay;
      slot_q <= i_slot;
    end
  end

  // Warm the sectors individually. Store credit precedes each launch by
  // one cycle. The next three writes are consecutive, with free masks.
  logic ready, ready_q, pending, ack, fatal;
  logic [3:0] sent, retired, acks;
  logic [63:0] value_a, value_b;
  logic [7:0] old_mask;
  logic mixed;
  logic [2:0] d_valid, d_ready, c_valid;
  logic g_valid, u_valid, g_ready, u_ready;
  logic p_valid, p_ready, r_valid;
  logic read_valid, read_error;
  logic [2:0] read_id;
  logic [63:0] read_data;
  coh_d_t [2:0] d;
  coh_c_t [2:0] c;
  coh_g_t g;
  coh_u_t u;
  coh_p_t probe;
  coh_r_t reply;
  wire quiet = !pending && !(|dut.live) && !g_valid && !u_valid && !(|d_valid);
  wire promoting = sent == 5 && retired == 3 && dut.store_pop;
  wire issue = !rst && ready_q && ((cycle >= 5 && sent <= 2 && quiet) ||
      sent == 3 || sent == 4 || promoting);
  wire to_b = sent == 1 || sent == 3;
  wire [7:0] mask = sent < 2 ? 8'hff : (|i_mask ? i_mask : 8'h01);
  always_ff @(posedge i_clk) begin
    ready_q <= !rst && ready;
    if (rst) begin
      sent <= 0;
      retired <= 0;
      acks <= 0;
    end else begin
      if (issue) begin
        sent <= sent + 1'b1;
        if (sent == 4) old_mask <= mask;
        if (sent == 5)
          mixed <= (|(old_mask & ~mask)) &&
              (|(~old_mask & ~mask)) && mask[0] && old_mask[0] && i_data[7:0] != value_a[7:0];
        for (int b = 0; b < 8; b++)
        if (mask[b]) begin
          if (to_b) value_b[8*b+:8] <= i_data[8*b+:8];
          else value_a[8*b+:8] <= i_data[8*b+:8];
        end
      end
      if (dut.store_pop) retired <= retired + 1'b1;
      if (ack) acks <= acks + 1'b1;
    end
  end

  // Offer the probe at selection, write acceptance or retirement. Keep
  // it valid until the controller takes it, independently of the cut.
  logic [2:0] reuse_history;
  logic requested, answered, p_wait_q;
  wire [3:0] window = {reuse_history, dut.store_reuse_q};
  assign p_valid = !requested && (window[delay_q] || p_wait_q);
  always_comb begin
    probe = '0;
    probe.opcode = invalidate ? coherence_pkg::ProbeInvalidate : coherence_pkg::ProbeSnapshot;
    probe.addr = AddrA;
    probe.reason = invalidate ? coherence_pkg::Write : coherence_pkg::Read;
    probe.size = 3'd3;
    probe.tid = 6'd4;
  end
  always_ff @(posedge i_clk) begin
    if (rst) begin
      reuse_history <= 0;
      requested <= 0;
      answered <= 0;
      p_wait_q <= 0;
    end else begin
      reuse_history <= window[2:0];
      p_wait_q <= p_valid && !p_ready;
      if (p_valid && p_ready) requested <= 1;
      if (r_valid) answered <= 1;
    end
  end

  // B must hit. Give the probe and B's read time to retire before issuing
  // A in isolation. The snapshot leaves A resident, an invalidation does not.
  logic sent_b, got_b, sent_a, got_a;
  logic [3:0] gap;
  wire read_b = answered && !sent_b;
  wire read_a = got_b && !sent_a && gap == 6;
  wire [31:0] address = read_b || (issue && to_b) ? AddrB : AddrA;
  logic [4:0] load_age;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      sent_b <= 0;
      got_b <= 0;
      sent_a <= 0;
      got_a <= 0;
      gap <= 0;
      load_age <= 0;
    end else begin
      if (read_b) sent_b <= 1;
      if (read_a) sent_a <= 1;
      if (got_b && !sent_a) gap <= gap + 1'b1;
      if ((read_a || sent_a) && !(&load_age)) load_age <= load_age + 1'b1;
      if (read_valid) begin
        if (sent_a) got_a <= 1;
        else got_b <= 1;
      end
    end
  end

  // The home answers the two warm-up GetM requests and, only after
  // invalidation, one GetS. Stall each D offer for one cycle. Return G
  // after D and U after C, holding each packet until acceptance.
  logic [2:0] reqs, commits;
  coh_d_t offer, held_d;
  coh_c_t completion;
  logic [2:0] held_valid;
  always_comb begin
    offer = d_valid[0] ? d[0] : d_valid[1] ? d[1] : d[2];
    completion = c_valid[0] ? c[0] : c_valid[1] ? c[1] : c[2];
  end
  assign d_ready = held_valid;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      reqs <= 0;
      commits <= 0;
      held_valid <= '0;
      g_valid <= 0;
      u_valid <= 0;
    end else begin
      held_valid <= d_valid & ~d_ready;
      held_d <= offer;
      if (g_valid && g_ready) g_valid <= 0;
      if (u_valid && u_ready) u_valid <= 0;
      if (|(d_valid & d_ready)) begin
        reqs <= reqs + 1'b1;
        g_valid <= 1;
        g.opcode <= reqs < 2 ? coherence_pkg::GrantM : coherence_pkg::GrantS;
        g.addr <= offer.addr;
        g.q <= offer.q;
        g.tid <= 6'(reqs);
        g.error <= 0;
        g.data <= reqs < 2 ? '0 : 256'(value_a);
      end
      if (|c_valid) begin
        commits <= commits + 1'b1;
        u_valid <= 1;
        u.q <= completion.q;
        u.addr <= completion.addr;
        u.tid <= completion.tid;
      end
    end
  end

  coherence_l1d #(
      .CACHE_BYTES(256),
      .WAYS(4),
      .TAG_BITS(2),
      .MISSES(3),
      .STORE_RECORDS(8),
      .WRITE_OVERLAP(1'b1)
  ) dut (
      .i_clk,
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_read_valid(read_a || read_b),
      .i_read_id(slot_q),
      .i_read_kind(2'd0),
      .i_read_size(3'd3),
      .i_read_tag('0),
      .i_address(address),
      .o_read_valid(read_valid),
      .i_read_ready(1'b1),
      .o_read_id(read_id),
      .o_read_data(read_data),
      .o_read_error(read_error),
      .o_store_ready(ready),
      .i_write_mask(issue ? mask : '0),
      .i_write_data(i_data),
      .i_write_atomic(1'b0),
      .i_write_sc(1'b0),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag('0),
      .o_write_done(ack),
      .o_pending_store(pending),
      .i_atomic_protected(1'b0),
      .i_sc_valid(1'b0),
      .i_sc_address('0),
      .i_sc_size('0),
      .i_sc_tag('0),
      .i_sc_commit(1'b0),
      .i_sc_result_ready(1'b1),
      .i_reservation_valid(1'b0),
      .i_reservation_addr('0),
      .i_reservation_size('0),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address('0),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b1),
      .i_cut_inval_done(1'b1),
      .o_d_valid(d_valid),
      .i_d_ready(d_ready),
      .o_d(d),
      .i_p_valid(p_valid),
      .o_p_ready(p_ready),
      .i_p(probe),
      .o_r_valid(r_valid),
      .i_r_ready(1'b1),
      .o_r(reply),
      .i_w_ready(1'b1),
      .i_wa_valid(1'b0),
      .i_wa('0),
      .i_g_valid(g_valid),
      .o_g_ready(g_ready),
      .i_g(g),
      .o_c_valid(c_valid),
      .i_c_ready('1),
      .o_c(c),
      .i_u_valid(u_valid),
      .o_u_ready(u_ready),
      .i_u(u),
      .o_fatal(fatal)
  );

  // Record the actual way of each warm-up write, independently of the
  // controller's two-entry history. The later stores must update those
  // same ways without a new GetM. Check all bytes in the external replies.
  logic [1:0] way_a, way_b;
  logic reused, early;
  wire demand = reqs == 2 && !d_valid[0] && invalidate && sent_a &&
      offer.opcode == coherence_pkg::GetS && offer.addr == AddrA;
  wire warming = d_valid[0] && offer.opcode == coherence_pkg::GetM &&
      offer.addr == (reqs == 0 ? AddrA : AddrB);
  wire selected = $onehot(dut.ep_accept) && dut.ep_accept[dut.acq_ep_q];
  always_ff @(posedge i_clk) begin
    if (rst) begin
      reused <= 0;
      early  <= 0;
    end else begin
      p_counts :
      assert (!fatal && acks <= sent && retired <= sent &&
          (retired <= 5) && (acks <= 6) && commits <= reqs);
      if (dut.arr_tag_update && retired < 2) begin
        if (retired == 0) way_a <= dut.way_q;
        else way_b <= dut.way_q;
      end
      if (promoting) p_merge : assert (issue && dut.store_combined && dut.store_continue);
      if (dut.store_reuse_q) begin
        p_permission :
        assert (!reused && retired == 4 && pending &&
            way_a != way_b && dut.store_reuse_way_q == way_a &&
            dut.pending_addr_q == AddrA && dut.store_sealed[dut.store_head_index] &&
            !dut.store_acquired[dut.store_head_index] && !dut.array_req_valid &&
            !dut.probe_capture && !dut.store_pop && dut.store_read_turn_q &&
            dut.store_selected_q == dut.store_head_index && !dut.probe_valid_q &&
            !dut.next_lookup && dut.pending_addr_q == dut.lookup_addr_q &&
            !dut.store_zero[dut.store_head_index] && !dut.store_twin[dut.store_head_index]);
        reused <= 1;
      end
      if (dut.store_pop && retired >= 2)
        p_install :
        assert (dut.update_addr_q == (retired == 3 ? AddrB : AddrA) &&
            dut.way_q == (retired == 3 ? way_b : way_a));
      if (p_ready && p_valid) p_cut : assert (retired == 5 && reused);
      if (r_valid)
        p_probe :
        assert (requested && !answered && reply.addr == AddrA &&
            !reply.error && reply.tid == probe.tid && reply.opcode == coherence_pkg::ProbeData &&
            reply.data_valid && reply.data == 256'(value_a) &&
            reply.state == (invalidate ? coherence_pkg::Invalid : coherence_pkg::Modified));
      if (read_valid)
        p_read :
        assert (sent_b && !read_error && read_id == slot_q &&
            (sent_a ? (!got_a && read_data == value_a) : (!got_b && read_data == value_b)));

      if (|d_valid)
        p_request : assert (!g_valid && $onehot(d_valid) && (reqs < 2 ? warming : demand));
      if (|held_valid) p_stall : assert (d_valid == held_valid && offer == held_d);
      if (|c_valid)
        p_commit :
        assert (!u_valid && commits < reqs && completion.status == coherence_pkg::Consumed &&
            completion.addr == (commits == 1 ? AddrB : AddrA) &&
            completion.q == g.q && completion.tid == g.tid && $onehot(
            c_valid
        ));

      // Both probe outcomes reuse B's slot. Only an invalidation should
      // cause a miss on A. Its shadow reply may not acquire A again.
      if (sent_a && load_age == 3)
        p_decision :
        assert (dut.direct_shadow_q && dut.s3_valid_q &&
            dut.s3_slot_q == slot_q && dut.path_hit == !invalidate &&
            dut.direct_get == invalidate);
      if (sent_a && load_age < 4) p_not_early : assert (!(|d_valid));
      if (dut.direct_get) begin
        p_admit :
        assert (!early && sent_a && invalidate && load_age == 3 &&
            dut.s3_valid_q && !dut.path_hit && !dut.same_line && !dut.ep_accept[0] &&
            !dut.store_push && !p_valid && selected);
        early <= 1;
      end
      if (dut.direct_sent_q)
        p_shadow : assert (dut.array_valid && !dut.array_hit && dut.same_line && !(|dut.ep_accept));
      if (sent_a && load_age == 4)
        p_offer :
        assert (dut.direct_sent_q == invalidate &&
            (invalidate ? (early && |d_valid) : (!early && !(|d_valid))));

      if (cycle == 101)
        p_drain :
        assert (reused && answered && got_a && got_b && quiet &&
            sent == 6 && retired == 5 && acks == 6 && early == invalidate &&
            commits == reqs && reqs == (invalidate ? 3 : 2));
      c_snapshot :
      cover (got_a && got_b && !invalidate && quiet && reused && mixed && delay_q == 0);
      c_invalidate :
      cover (got_a && got_b && invalidate && quiet && reused && early && mixed && delay_q == 2);
    end
  end
endmodule
