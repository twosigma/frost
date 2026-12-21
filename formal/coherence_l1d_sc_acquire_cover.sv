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

// Three stores to one set evict two dirty sectors. Hold both put
// acknowledgements until the controller has selected the disjoint read.
module coherence_l1d_sc_acquire_cover (
    input logic i_clk,
    input logic [2:0] i_scenario
);
  `FROST_COHERENCE_TYPES(32)
  localparam logic [31:0] Base = 32'h8000_0000;
  localparam logic [31:0] X = Base + 32'h120, Y = Base + 32'h168;
  localparam logic [2:0] ScLoad = 0, ScLr = 1, AheadAmo = 2, AheadMaint = 3, Full = 4, Live = 5;
  logic rst = 1'b1;
  logic [2:0] scenario;
  logic [1:0] stores;
  logic store_ready, store_sent, read_sent, selected, acked, sc_sent;
  logic grant_valid, release_valid;
  coh_d_t demand;
  coh_c_t completion;
  coh_g_t grant;
  coh_u_t release_msg;
  coh_w_t put;
  coh_wa_t ack;
  wire sc_case = scenario == ScLoad || scenario == ScLr;
  wire setup_done = stores == 3;
  wire write_store = !rst && !setup_done && !store_sent && store_ready;
  wire offer_sc = setup_done && sc_case && !sc_sent;
  wire offer_read, select_read;
  wire queue_amo = select_read && scenario == AheadAmo;
  wire send_ack = select_read && setup_done && scenario != Full;
  wire [31:0] address = write_store ? Base + {24'd0, stores, 6'd0} : queue_amo ? X : Y;

  coherence_l1d #(
      .CACHE_BYTES(64),
      .WAYS(1),
      .TAG_BITS(2),
      .MISSES(1),
      .STORE_RECORDS(4),
      .STREAM_COUNT(1)
  ) dut (
      .i_clk,
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_read_valid(offer_read || queue_amo),
      .i_read_id(queue_amo ? 3'd2 : 3'd1),
      .i_read_kind(queue_amo ? 2'd2 : scenario == ScLr ? 2'd1 : 2'd0),
      .i_read_size(queue_amo ? 3'd3 : 3'd2),
      .i_read_tag('0),
      .i_address(address),
      .i_read_ready(1'b1),
      .i_write_mask(write_store ? 8'hff : 8'h00),
      .i_write_data('0),
      .i_write_atomic(1'b0),
      .i_write_sc(1'b0),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag('0),
      .i_atomic_protected(1'b1),
      .i_sc_valid(offer_sc),
      .i_sc_address(X),
      .i_sc_size(3'd3),
      .i_sc_tag('0),
      .i_sc_commit(1'b0),
      .i_sc_result_ready(1'b1),
      .i_reservation_valid(1'b0),
      .i_reservation_addr('0),
      .i_reservation_size('0),
      .i_maint_valid(scenario == AheadMaint && (select_read || selected)),
      .i_maint_line(1'b1),
      .i_maint_address(X),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b0),
      .i_cut_inval_done(1'b1),
      .i_d_ready(1'b1),
      .i_p_valid(1'b0),
      .i_p('0),
      .i_r_ready(1'b1),
      .i_w_ready(1'b1),
      .i_wa_valid(send_ack),
      .i_wa(ack),
      .i_g_valid(grant_valid),
      .i_g(grant),
      .i_c_ready(1'b1),
      .i_u_valid(release_valid),
      .i_u(release_msg)
  );

  // In Live the first store occupies EP0. In Full neither put is
  // acknowledged. Otherwise WA returns credit on the read selection edge.
  assign offer_read = !read_sent && (scenario == Live ? dut.o_d_valid[0] :
      setup_done && (!sc_case || (sc_sent && dut.sc_home_q)));
  assign select_read = read_sent && !selected && dut.idle_read_found && dut.rd_pick == 1;

  // The home declines the SC without a reservation. Use the accepted
  // request and completion keys for the following G and U handshakes.
  assign demand = dut.o_d[0];
  assign completion = dut.o_c[0];
  assign put = dut.o_w;
  wire released = release_valid && dut.o_u_ready;
  always_ff @(posedge i_clk) begin
    rst <= 1'b0;
    if (rst) begin
      scenario <= i_scenario;
      store_ready <= 0;
      stores <= 0;
      store_sent <= 0;
      sc_sent <= 0;
      read_sent <= 0;
      selected <= 0;
      acked <= 0;
      grant_valid <= 0;
      release_valid <= 0;
    end else begin
      store_ready <= dut.o_store_ready;
      if (write_store) store_sent <= 1;
      if (!setup_done && released) begin
        stores <= stores + 1'b1;
        store_sent <= 0;
      end
      if (offer_sc && dut.o_sc_ready) sc_sent <= 1;
      if (offer_read) read_sent <= 1;
      if (select_read) selected <= 1;
      if (dut.o_w_valid && put.addr == Base)
        ack <= {put.hart, put.put_id, put.epoch, put.addr, 8'b0};
      if (send_ack && dut.o_wa_ready && &dut.wb_live) acked <= 1;
      grant_valid <= dut.o_d_valid[0] && scenario != Live;
      grant <= {
        (demand.opcode == coherence_pkg::GetM || demand.opcode == coherence_pkg::Atomic) ?
          coherence_pkg::GrantM :
          demand.opcode == coherence_pkg::StoreConditional ? coherence_pkg::GrantFail :
          coherence_pkg::GrantS,
        demand.q,
        6'd1,
        demand.addr,
        {4{64'h1234}},
        1'b0
      };
      release_valid <= dut.o_c_valid[0];
      release_msg <= {completion.q, completion.tid, completion.addr};
    end
  end

  // Track the original slot through the failed SC, its matching U,
  // the second miss, one request to Y and one error-free response.
  wire miss = dut.read_miss && dut.selected_read_q == 1 && dut.lookup_addr_q == Y;
  wire credited = miss && acked && dut.wb_free && !dut.request_live;
  wire owner = dut.atomic_q && dut.atomic_sc_q && dut.sc_home_q && !dut.atomic_local_q;
  wire retained = dut.rd_valid_q[1] && dut.rd_miss_q[1] && !dut.rd_ready_q[1];
  wire sc_request = demand.opcode == coherence_pkg::StoreConditional &&
      {demand.addr[31:5], demand.offset} == X && demand.size == 3;
  wire read_request = demand.opcode == (scenario == ScLr ? coherence_pkg::LoadReserved :
      coherence_pkg::GetS) && {demand.addr[31:5], demand.offset} == Y &&
      demand.size == 2 && dut.acquisition_read_q == 1;
  wire won_credit = credited && !dut.atomic_q && (dut.amo_waiting || dut.maint_q);
  wire accepted = dut.ep_accept[0] && dut.selected_read_q == 1 && !dut.atomic_q;
  wire read_sent_to_home = dut.o_d_valid[0] && read_request && !dut.atomic_q;
  logic collision, sc_first, sc_released, recovered, retried, issued, answered, bad;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      collision <= 0;
      sc_first <= 0;
      sc_released <= 0;
      recovered <= 0;
      retried <= 0;
      issued <= 0;
      answered <= 0;
      bad <= 0;
    end else begin
      if (credited && owner && dut.perf_raw.slot_full_stall) collision <= 1;
      if (collision && !issued && !retained) bad <= 1;
      if (collision && !sc_released && !owner) bad <= 1;
      if (sc_first && !sc_released && (!dut.request_live || dut.rd_miss_retry[1])) bad <= 1;
      if (sc_case && read_sent && dut.o_d_valid[0]) begin
        if (collision && !sc_first && owner && sc_request) sc_first <= 1;
        else if (retried && !issued && read_request) issued <= 1;
        else bad <= 1;
      end
      if (sc_first && released && owner && release_msg.addr == X) sc_released <= 1;
      if (sc_released && dut.atomic_q) bad <= 1;
      if (sc_released && !dut.atomic_q && !dut.request_live && dut.wb_free &&
          dut.rd_miss_retry[1] && retained)
        recovered <= 1;
      if (recovered && credited) retried <= 1;
      if (dut.o_read_valid) begin
        if (issued && !answered && dut.o_read_id == 1 && !dut.o_read_error &&
            dut.o_read_data == 64'h1234)
          answered <= 1;
        else bad <= 1;
      end
      if (!bad && !dut.o_fatal && answered && released && release_msg.addr == {Y[31:5], 5'b0} &&
          !dut.rd_valid_q[1] && !dut.o_read_valid && !dut.o_d_valid[0]) begin
        c_sc_load : cover (scenario == ScLoad);
        c_sc_lr : cover (scenario == ScLr);
      end
      if (read_sent_to_home && $past(accepted) && $past(won_credit, 2)) begin
        c_ahead_amo : cover (scenario == AheadAmo && dut.amo_waiting);
        c_ahead_maint : cover (scenario == AheadMaint && dut.maint_q);
      end
      if (miss && !dut.atomic_q && dut.perf_raw.slot_full_stall) begin
        c_wb_full : cover (scenario == Full && !dut.request_live && !dut.wb_free);
        c_request_live : cover (scenario == Live && dut.request_live && dut.wb_free);
      end
    end
  end
endmodule
