/*
 *    Copyright (c) 2026 John Goodacre.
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
  The bus port of an RVY build starts again after every CPU reset. A CPU reset
  clears neither the AXI side nor the SoC, so a request that the CPU sent
  before it can still be owed an answer. The port then asks for the clear of
  the low RAM's tags only when every such answer has returned, and takes no
  request of the new epoch until the clear is done. An access to main memory's
  uncached alias needs one exception: the SoC serves it through the coherent
  home, which the reset emptied, so its answer can wait for a line fill that
  goes through this port. p_restarts requires the new boot fetch's reply
  (o_fetch_resp_valid) within a bounded time after every reset, with that
  dependency modeled:

  - The alias access waits in the SoC for a free, bounded time (after both AW
    and W have landed for a store), during which the CPU may leave its reset.
    Once started it needs a fill by the home, and is answered after the fill.
  - A CPU reset while the access is in progress aborts it, and the SoC answers
    it without the home. A fill that had left becomes an old request itself.
  - Within 72 frames, after 56 reset-free cycles the model requires a fetch
    response on ID 0. It uses independent two-cycle stall limits and selects
    any eligible read ID.

  The assertions of cpu_axi_master and cpu_memory_fabric are checked with it:
  before the clear nothing leaves but a drain request, and that one goes to
  main memory. mutant_cover holds the drain back until the clear, and reaches
  the port's hang.
*/
module rvy_fabric_drain (
    input logic i_clk
);
  // Cycles from the end of a CPU reset to the boot fetch's reply.
  localparam int unsigned Bound = 56;

  (* anyseq *) logic any_rst, any_wait, any_data_valid, any_data_write, any_alias;
  (* anyseq *) logic any_ar_stall, any_aw_stall, any_w_stall, any_r_stall, any_b_stall;
  (* anyseq *) logic any_cache_valid, any_cache_write, any_id;
  (* anyseq *) logic [2:0] any_pick;
  (* anyseq *) logic [31:0] any_addr;

  logic init_q = 1'b1;
  always_ff @(posedge i_clk) init_q <= 1'b0;
  wire rst = init_q || any_rst;

  // At most two stalled cycles in a row on each AXI channel independently.
  logic [1:0] ar_stall_q = '0, aw_stall_q = '0, w_stall_q = '0, r_stall_q = '0, b_stall_q = '0;
  always_ff @(posedge i_clk) begin
    ar_stall_q <= any_ar_stall ? ar_stall_q + 2'd1 : 2'd0;
    aw_stall_q <= any_aw_stall ? aw_stall_q + 2'd1 : 2'd0;
    w_stall_q  <= any_w_stall ? w_stall_q + 2'd1 : 2'd0;
    r_stall_q  <= any_r_stall ? r_stall_q + 2'd1 : 2'd0;
    b_stall_q  <= any_b_stall ? b_stall_q + 2'd1 : 2'd0;
  end
  always_comb begin
    if (ar_stall_q == 2'd2) assume (!any_ar_stall);
    if (aw_stall_q == 2'd2) assume (!any_aw_stall);
    if (w_stall_q == 2'd2) assume (!any_w_stall);
    if (r_stall_q == 2'd2) assume (!any_r_stall);
    if (b_stall_q == 2'd2) assume (!any_b_stall);
  end
  wire  arready = !any_ar_stall;
  wire  awready = !any_aw_stall;
  wire  wready = !any_w_stall;
  wire  r_go = !any_r_stall;
  wire  b_go = !any_b_stall;

  // The boot fetch since the last reset: accepted into the fabric
  // (fetch_sent_q) and answered by o_fetch_resp_valid (booted_q). Only after
  // its reply does the CPU send data requests.
  logic fetch_sent_q = 1'b0;
  logic booted_q = 1'b0;
  logic fetch_ready, fetch_resp_valid, fetch_resp_id, alias_drain;
  always_ff @(posedge i_clk) begin
    fetch_sent_q <= !rst && (fetch_sent_q || fetch_ready);
    booted_q <= !rst && (booted_q || (fetch_resp_valid && !fetch_resp_id));
  end

  // The uncached alias access: none, waiting in the SoC, needing its fill,
  // waiting for it, or answered.
  typedef enum logic [2:0] {
    None,
    Wait,
    Need,
    Fill,
    Answer
  } alias_e;
  alias_e alias_q = None;
  logic alias_write_q, aw_seen_q = 1'b0, w_seen_q = 1'b0;
  logic [1:0] wait_q;

  logic cache_ready, cache_resp_valid;
  logic [4:0] cache_resp_id;
  // The home names two IDs, and each once until its answer or a reset.
  logic [1:0] home_busy_q = '0;
  wire need_fill = alias_q == Need;
  wire cache_valid = !rst && !home_busy_q[any_id] &&
      (need_fill || (any_cache_valid && !alias_drain && booted_q));
  logic fill_id_q;

  logic arvalid, awvalid, wvalid, rready, bready;
  logic [5:0] arid, awid;
  logic [31:0] araddr, awaddr;
  wire ar_fire = arvalid && arready, aw_fire = awvalid && awready, w_fire = wvalid && wready;
  wire alias_ar = ar_fire && arid == 6'd32 && riscv_pkg::pma_pbmt_alias_ok(64'(araddr));

  // Reads owed: the home's two IDs, the data client's and the two fetches.
  // One write is owed at a time, which its AW and W beats name.
  logic [4:0] owed_q = '0;
  logic write_owed_q = 1'b0;
  logic [5:0] write_id_q;
  wire write_alias = write_id_q == 6'd32 && alias_write_q && alias_q != None;
  function automatic logic [2:0] slot(input logic [5:0] id);
    slot = id[5] ? (id[1] ? 3'd3 + 3'(id[0]) : 3'd2) : 3'(id[0]);
  endfunction
  // An alias read is answered only in its last state.
  wire [4:0] ready_r = {
    owed_q[4:3], owed_q[2] && (alias_write_q || alias_q == None || alias_q == Answer), owed_q[1:0]
  };
  logic [2:0] pick;
  always_comb begin
    if (any_pick < 3'd5 && ready_r[any_pick]) pick = any_pick;
    else
      pick = ready_r[0] ? 3'd0 : ready_r[1] ? 3'd1 : ready_r[2] ? 3'd2 : ready_r[3] ? 3'd3 : 3'd4;
  end
  wire rvalid = r_go && ready_r != '0;
  wire [5:0] rid = pick < 3'd2 ? 6'(pick) : pick == 3'd2 ? 6'd32 : 6'd34 + 6'(pick == 3'd4);
  wire bvalid = b_go && write_owed_q && aw_seen_q && w_seen_q &&
      (!write_alias || alias_q == Answer);
  wire r_fire = rvalid && rready, b_fire = bvalid && bready;
  wire alias_done = (alias_write_q && b_fire && write_alias) ||
      (!alias_write_q && r_fire && pick == 3'd2);

  always_ff @(posedge i_clk) begin
    if (ar_fire) owed_q[slot(arid)] <= 1'b1;
    if (r_fire) owed_q[pick] <= 1'b0;
    if (aw_fire) begin
      aw_seen_q <= 1'b1;
      write_owed_q <= 1'b1;
      write_id_q <= awid;
    end
    if (w_fire) w_seen_q <= 1'b1;
    if (b_fire) begin
      aw_seen_q <= 1'b0;
      w_seen_q <= 1'b0;
      write_owed_q <= 1'b0;
    end

    case (alias_q)
      None:
      if (alias_ar || (aw_fire && awid == 6'd32 && riscv_pkg::pma_pbmt_alias_ok(64'(awaddr)))) begin
        alias_q <= Wait;
        alias_write_q <= !alias_ar;
        wait_q <= '0;
      end
      Wait: begin
        // A write's fill waits until its W beat has landed as well as its AW.
        if (!alias_write_q || w_seen_q) begin
          wait_q <= wait_q + 1'b1;
          // It starts only outside a reset, as the SoC's core side does.
          if (!rst && (!any_wait || wait_q == 2'd3)) alias_q <= Need;
        end
      end
      Need: if (cache_valid && cache_ready) alias_q <= Fill;
      Fill: if (cache_resp_valid && cache_resp_id == 5'(fill_id_q)) alias_q <= Answer;
      default: if (alias_done) alias_q <= None;
    endcase
    if (rst && (alias_q == Need || alias_q == Fill)) alias_q <= Answer;

    if (cache_valid && cache_ready) begin
      home_busy_q[any_id] <= 1'b1;
      if (need_fill) fill_id_q <= any_id;
    end
    if (cache_resp_valid) home_busy_q[cache_resp_id[0]] <= 1'b0;
    if (rst) home_busy_q <= '0;
    if (init_q) begin
      owed_q <= '0;
      write_owed_q <= 1'b0;
      aw_seen_q <= 1'b0;
      w_seen_q <= 1'b0;
      alias_q <= None;
    end
  end
  // The home never writes back a drained line here. One write is on its way
  // or owed at a time, from the fabric's request register to its answer.
  wire cache_write = !need_fill && any_cache_write;
  wire writes_idle = !write_owed_q && !awvalid && !wvalid && !aw_seen_q && !w_seen_q &&
      !(fabric.pending_q && fabric.queued_write);
  always_comb if (any_cache_valid && any_cache_write) assume (writes_idle && !any_data_valid);
  always_comb if (any_data_valid && any_data_write) assume (writes_idle);

  // The data client: one access at a time, uncached memory or device.
  logic data_busy_q = 1'b0;
  logic data_ready, data_resp_valid;
  wire data_valid = booted_q && any_data_valid && !data_busy_q;
  always_ff @(posedge i_clk)
    data_busy_q <= !rst && ((data_valid && data_ready) || (data_busy_q && !data_resp_valid));
  wire [31:0] data_addr = any_alias ? 32'hC000_0000 : 32'h1000_0000;

  // The SoC's side of the tag clear.
  logic tag_clear_req, tag_clear_done_q = 1'b0;
  logic [1:0] clear_q = '0;
  always_ff @(posedge i_clk) begin
    clear_q <= tag_clear_req ? clear_q + 2'(clear_q != 2'd3) : 2'd0;
    tag_clear_done_q <= tag_clear_req && clear_q >= 2'd2;
  end

  cpu_memory_fabric #(
      .ADDR_WIDTH(32),
      .DATA_BYTES(16),
      .RVY(1'b1),
      .DATA_CTAG(1'b1),
      .TAG_CLEAR(1'b1)
  ) fabric (
      .i_clk,
      .i_rst(rst),
      .i_axi_rst(init_q),
      .o_alias_drain(alias_drain),
      .i_cache_valid(cache_valid),
      .o_cache_ready(cache_ready),
      .i_cache_write(cache_write),
      .i_cache_addr({4'h8, any_addr[27:4], 4'h0}),
      .i_cache_wdata('0),
      .i_cache_wstrb('1),
      .i_cache_id(5'(any_id)),
      .i_cache_wctag('0),
      .o_cache_resp_valid(cache_resp_valid),
      .o_cache_resp_id(cache_resp_id),
      .o_cache_resp_data(),
      .o_cache_resp_error(),
      .o_cache_resp_ctag(),
      .i_data_valid(data_valid),
      .o_data_ready(data_ready),
      .i_data_write(any_data_write),
      .i_data_addr(data_addr),
      .i_data_size(3'd3),
      .i_data_cache('0),
      .i_data_prot(3'b011),
      .i_data_wdata('0),
      .i_data_wstrb(16'h00FF),
      .o_data_resp_valid(data_resp_valid),
      .o_data_resp_data(),
      .o_data_resp_status(),
      .o_data_resp_ok(),
      .i_data_wctag('0),
      .o_data_resp_ctag(),
      .o_tag_clear_req(tag_clear_req),
      .i_tag_clear_done(tag_clear_done_q),
      .i_fetch_valid(!rst && !fetch_sent_q),
      .o_fetch_ready(fetch_ready),
      .i_fetch_addr('0),
      .i_fetch_id(1'b0),
      .o_fetch_resp_valid(fetch_resp_valid),
      .o_fetch_resp_id(fetch_resp_id),
      .o_fetch_resp_data(),
      .o_fetch_resp_error(),
      .o_idle(),
      .o_axi_awvalid(awvalid),
      .i_axi_awready(awready),
      .o_axi_awid(awid),
      .o_axi_awaddr(awaddr),
      .o_axi_awlen(),
      .o_axi_awsize(),
      .o_axi_awburst(),
      .o_axi_awlock(),
      .o_axi_awcache(),
      .o_axi_awprot(),
      .o_axi_awqos(),
      .o_axi_awregion(),
      .o_axi_awuser(),
      .o_axi_wvalid(wvalid),
      .i_axi_wready(wready),
      .o_axi_wdata(),
      .o_axi_wstrb(),
      .o_axi_wlast(),
      .o_axi_wuser(),
      .i_axi_bvalid(bvalid),
      .o_axi_bready(bready),
      .i_axi_bid(write_id_q),
      .i_axi_bresp('0),
      .i_axi_buser('0),
      .o_axi_arvalid(arvalid),
      .i_axi_arready(arready),
      .o_axi_arid(arid),
      .o_axi_araddr(araddr),
      .o_axi_arlen(),
      .o_axi_arsize(),
      .o_axi_arburst(),
      .o_axi_arlock(),
      .o_axi_arcache(),
      .o_axi_arprot(),
      .o_axi_arqos(),
      .o_axi_arregion(),
      .o_axi_aruser(),
      .i_axi_rvalid(rvalid),
      .o_axi_rready(rready),
      .i_axi_rid(rid),
      .i_axi_rdata('0),
      .i_axi_rresp('0),
      .i_axi_rlast(1'b1),
      .i_axi_ruser('0)
  );

  logic rst_q = 1'b1;
  logic [6:0] age_q = '0;
  // Track any stalled pre-reset AR34 separately so this epoch records only
  // its own fetch AR34, fetch R34 and single delivered boot-fetch reply.
  logic old_ar34_q = 1'b0;
  logic fetch_ar_q = 1'b0, fetch_r_q = 1'b0, fetch_delivered_q = 1'b0;
  // Per-access history cleared whenever a new alias access begins so split
  // beats, reset rising after AW (or after both split beats), fill drain and
  // tag clear all belong to the same store.
  logic hist_active_q = 1'b0, hist_write_q = 1'b0, hist_pre_rst_q = 1'b0;
  logic hist_split_aw_q = 1'b0, hist_both_pre_rst_q = 1'b0;
  logic hist_rst_after_aw_q = 1'b0, hist_rst_after_both_q = 1'b0;
  logic hist_old_q = 1'b0, hist_drained_q = 1'b0, hist_done_q = 1'b0;
  logic hist_cleared_q = 1'b0, hist_again_q = 1'b0, hist_reset_in_fill_q = 1'b0;
  wire alias_aw = aw_fire && awid == 6'd32 && riscv_pkg::pma_pbmt_alias_ok(64'(awaddr));
  wire rst_rise = rst && !rst_q;
  always_ff @(posedge i_clk) begin
    rst_q <= rst;
    age_q <= (rst || booted_q) ? '0 : age_q + 7'(age_q != '1);
    if (init_q) old_ar34_q <= 1'b0;
    else if (rst) old_ar34_q <= arvalid && arid == 6'd34 && !arready;
    else if (ar_fire && arid == 6'd34) old_ar34_q <= 1'b0;
    fetch_ar_q <= !rst && (fetch_ar_q || (!old_ar34_q && ar_fire && arid == 6'd34));
    fetch_r_q <= !rst && (fetch_r_q || (fetch_ar_q && r_fire && rid == 6'd34));
    fetch_delivered_q <= !rst && (fetch_delivered_q || fetch_resp_valid);
    if (init_q) begin
      hist_active_q <= 1'b0;
      hist_write_q <= 1'b0;
      hist_pre_rst_q <= 1'b0;
      hist_split_aw_q <= 1'b0;
      hist_both_pre_rst_q <= 1'b0;
      hist_rst_after_aw_q <= 1'b0;
      hist_rst_after_both_q <= 1'b0;
      hist_old_q <= 1'b0;
      hist_drained_q <= 1'b0;
      hist_done_q <= 1'b0;
      hist_cleared_q <= 1'b0;
      hist_again_q <= 1'b0;
      hist_reset_in_fill_q <= 1'b0;
    end else if (alias_q == None && (alias_ar || alias_aw)) begin
      hist_active_q <= 1'b1;
      hist_write_q <= !alias_ar;
      hist_pre_rst_q <= !rst;
      hist_split_aw_q <= !alias_ar && !rst && !w_fire;
      hist_both_pre_rst_q <= 1'b0;
      hist_rst_after_aw_q <= 1'b0;
      hist_rst_after_both_q <= 1'b0;
      hist_old_q <= 1'b0;
      hist_drained_q <= 1'b0;
      hist_done_q <= 1'b0;
      hist_cleared_q <= 1'b0;
      hist_again_q <= 1'b0;
      hist_reset_in_fill_q <= 1'b0;
    end else if (hist_active_q) begin
      if (!rst && alias_q == Wait && hist_write_q && hist_split_aw_q && !w_seen_q && w_fire)
        hist_both_pre_rst_q <= 1'b1;
      if (alias_q != None) begin
        if (rst_rise) begin
          if (!hist_old_q) begin
            hist_old_q <= 1'b1;
            if (alias_q == Wait && hist_write_q && hist_split_aw_q && !w_seen_q && !w_fire)
              hist_rst_after_aw_q <= 1'b1;
            if (alias_q == Wait && hist_write_q && hist_both_pre_rst_q)
              hist_rst_after_both_q <= 1'b1;
          end else begin
            hist_again_q <= 1'b1;
          end
        end
        if (hist_drained_q && rst) hist_again_q <= 1'b1;
        if (hist_old_q && alias_q == Fill && !rst) hist_drained_q <= 1'b1;
        if (hist_old_q && alias_q == Fill && rst) hist_reset_in_fill_q <= 1'b1;
        if (alias_done) hist_done_q <= 1'b1;
      end else begin
        if (rst) begin
          hist_again_q   <= 1'b1;
          hist_cleared_q <= 1'b0;
        end else if (hist_done_q && (hist_drained_q || hist_reset_in_fill_q) &&
                     tag_clear_req && tag_clear_done_q) begin
          hist_cleared_q <= 1'b1;
        end
      end
    end
    if (!init_q) begin
`ifdef F_DRAIN_OWNERSHIP
      p_inv_rst :
      assert (!rst_q || (!fetch_sent_q && !fetch_ar_q && !fetch_r_q && !fetch_delivered_q &&
          !booted_q && !fabric.master.busy_q[34] && !fabric.master.pending_q[34] &&
          !fabric.master.r_valid_q && !fabric.master.tags_cleared_q &&
          !fabric.pending_q && !fabric.master.b_valid_q));
      p_inv_nosent :
      assert (fetch_sent_q ||
          (!fetch_ar_q && !fetch_r_q && !fetch_delivered_q && !fabric.master.busy_q[34]));
      p_inv_pend34 :
      assert (!fabric.master.pending_q[34] ||
          (fetch_sent_q && !fetch_r_q && !fetch_delivered_q && !fabric.master.write_q[34] &&
           ((fabric.master.ar_valid_q && fabric.master.ar_id_q == 6'd34) ?
            !fetch_ar_q : fetch_ar_q)));
      p_inv_rval34 :
      assert (!(fabric.master.r_valid_q && fabric.master.r_id_q == 6'd34) ||
          (fetch_sent_q && fetch_ar_q && fetch_r_q && !fetch_delivered_q));
      p_inv_q34 :
      assert (!(fabric.pending_q && fabric.queued_id == 6'd34) ||
          (fetch_sent_q && !fetch_ar_q && !fetch_r_q && !fetch_delivered_q &&
           !fabric.master.busy_q[34] && !fabric.queued_write));
      p_inv_ar34 :
      assert (!(fabric.master.ar_valid_q && fabric.master.ar_id_q == 6'd34) ||
          (old_ar34_q ? (fabric.master.stale_q[34] && !fabric.master.pending_q[34]) :
           (fabric.master.pending_q[34] && !fetch_ar_q && !fabric.master.stale_q[34])));
      p_inv_oldar :
      assert (!old_ar34_q || (fabric.master.ar_valid_q &&
          fabric.master.ar_id_q == 6'd34 && fabric.master.stale_q[34]));
      p_inv_nostale : assert (!(fabric.master.pending_q[34] && fabric.master.stale_q[34]));
      p_inv_ar_nostale : assert (!fetch_ar_q || (!fabric.master.stale_q[34] && fetch_sent_q));
      p_inv_stale_any : assert (fabric.master.stale_any_q == (|fabric.master.stale_q));
      p_inv_tcreq_nostale :
      assert (!fabric.master.gen_tag_clear.tag_clear_req_q || !fabric.master.stale_any_q);
      p_inv_clear_nostale : assert (!fabric.master.tags_cleared_q || !fabric.master.stale_any_q);
      p_inv_busy_src :
      assert (!fabric.master.busy_q[34] || fabric.master.pending_q[34] ||
          (fabric.master.r_valid_q && fabric.master.r_id_q == 6'd34));
      p_inv_rval_busy :
      assert (!(fabric.master.r_valid_q && fabric.master.r_id_q == 6'd34) ||
          fabric.master.busy_q[34]);
      p_inv_pend_busy : assert (!fabric.master.pending_q[34] || fabric.master.busy_q[34]);
      p_inv_b34 :
      assert (!(fabric.master.b_valid_q &&
          (fabric.master.b_id_q == 6'd34 || fabric.master.b_id_q == 6'd35)));
      p_inv_w34 :
      assert ((!write_owed_q || (write_id_q != 6'd34 && write_id_q != 6'd35)) &&
          !(fabric.master.aw_valid_q &&
            (fabric.master.aw_id_q == 6'd34 || fabric.master.aw_id_q == 6'd35)));
      p_inv_legal_ids :
      assert ((!fabric.pending_q || fabric.queued_id == 6'd0 || fabric.queued_id == 6'd1 ||
          fabric.queued_id == 6'd32 || fabric.queued_id == 6'd34) &&
          (!fabric.master.ar_valid_q || fabric.master.ar_id_q == 6'd0 ||
           fabric.master.ar_id_q == 6'd1 || fabric.master.ar_id_q == 6'd32 ||
           fabric.master.ar_id_q == 6'd34));
      p_inv_no35 :
      assert (!fabric.master.busy_q[35] && !fabric.master.pending_q[35] &&
          !(fabric.master.r_valid_q && fabric.master.r_id_q == 6'd35) &&
          !fabric.master.stale_q[35]);
      p_inv_fid :
      assert (!(fabric.master.r_valid_q && fabric.master.r_id_q == 6'd34) ||
          !fabric.fetch_resp_id_q);
      p_inv_owed3_src :
      assert (!owed_q[3] || (fabric.master.stale_q[34] && !old_ar34_q) ||
          (fabric.master.pending_q[34] && fetch_ar_q));
      p_inv_choice :
      assert (fabric.master.select_b == (fabric.master.b_valid_q &&
          (!fabric.master.r_valid_q || fabric.master.prefer_b_q)));
      if (!rst && !old_ar34_q && ar_fire && arid == 6'd34)
        p_fetch_ar_once : assert (fetch_sent_q && !fetch_ar_q);
      if (!rst && fetch_resp_valid)
        p_fetch_reply_owned :
        assert (fetch_sent_q && fetch_ar_q && fetch_r_q && !fetch_delivered_q && !fetch_resp_id);
`else
      if (!rst && fetch_resp_valid)
        p_fetch_reply_owned : assert (fetch_sent_q && !fetch_delivered_q && !fetch_resp_id);
`ifdef F_DRAIN_MUTANT
      c_hangs : cover (age_q == 7'(Bound));
`else
      p_restarts : assert (age_q != 7'(Bound));
      c_read_drained :
      cover (booted_q && hist_active_q && !hist_write_q && hist_pre_rst_q && hist_old_q &&
             hist_drained_q && hist_done_q && hist_cleared_q && !hist_again_q);
      c_write_drained :
      cover (booted_q && hist_active_q && hist_write_q && hist_rst_after_both_q &&
             hist_drained_q && hist_done_q && hist_cleared_q && !hist_again_q);
      c_split_write_drained :
      cover (booted_q && hist_active_q && hist_write_q && hist_rst_after_aw_q &&
             hist_drained_q && hist_done_q && hist_cleared_q && !hist_again_q);
      c_reset_in_drain :
      cover (booted_q && hist_active_q && hist_reset_in_fill_q && hist_done_q &&
             hist_cleared_q && owed_q[1:0] == 2'b00);
`endif
`endif
    end
  end
endmodule
