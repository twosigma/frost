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

// One physical-address AXI4 master for cache lines and narrow accesses.
// Requests supply their size and attributes independently of the ID. Payload
// bytes already occupy their AXI byte lanes; this block never widens, merges,
// retries, or splits an access. Every request is a single-beat INCR burst.
//
// i_rst resets the CPU's transaction owners, not the fabric. Presented AXI
// beats remain valid through i_rst; their responses drain without reaching
// the new CPU epoch. New requests wait until all old responses have drained,
// except for work the fabric marks as needed to service an old request.
// i_axi_rst resets both sides of the AXI connection and may withdraw VALID.
// Both resets are synchronous to i_clk; i_axi_rst also gates VALID/READY low
// combinationally, and i_rst gates request readiness. The integrating wrapper
// must synchronize their release.
module cpu_axi_master #(
    parameter int unsigned ADDR_WIDTH = 40,
    parameter int unsigned DATA_BYTES = 64,
    parameter int unsigned ID_BITS = 6,
    // USER has no CPU semantics. All outgoing USER bits are zero; incoming
    // USER bits are ignored. A wrapper may omit these sidebands entirely.
    // With RVY the low DATA_BYTES/16 bits of WUSER and RUSER carry capability
    // tags instead (see RVY below); AWUSER, ARUSER and BUSER are as above.
    parameter int unsigned USER_BITS = 1,
    // o_resp_valid_id and o_resp_ok_id report a visible response carrying
    // this ID, and one with an OKAY status.
    parameter int unsigned FLAG_RESP_ID = 0,
    // RVY: memory holds one capability tag for each 16-byte granule, and a
    // line's tags travel beside its data, bit g for the granule at byte 16g
    // of the data bus. A write request with an ID below CTAG_IDS drives its
    // tags on WUSER; every other write drives zero, so it clears the tags of
    // the granules it writes. RUSER reaches the response only for an OKAY
    // read with an ID below CTAG_IDS. 0 builds none of this: WUSER is zero
    // and RUSER is ignored.
    parameter bit RVY = 1'b0,
    parameter int unsigned CTAG_IDS = 0,
    // RVY: a memory behind this port keeps capability tags that a CPU reset
    // must clear (FROST's low block RAM). After each i_rst, once every
    // response owed from before it has returned, the master asks for the
    // clear on o_tag_clear_req and accepts no request until
    // i_tag_clear_done answers: a four-phase handshake, the request held
    // until done and done falling after it. So no transaction of the epoch
    // before the reset can follow the clear and none of the new epoch can
    // precede it, but for the drain requests (i_req_drain) that an owed
    // response can wait for. They must not reach the memory that is cleared:
    // FROST's are the home's lines of main memory. 0 builds none of this.
    parameter bit TAG_CLEAR = 1'b0,
    localparam int unsigned Granules = DATA_BYTES >= 16 ? DATA_BYTES / 16 : 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_axi_rst,

    input logic i_req_valid,
    output logic o_req_ready,
    input logic i_req_drain,
    output logic [(1<<ID_BITS)-1:0] o_stale_ids,
    input logic i_req_write,
    input logic [ADDR_WIDTH-1:0] i_req_addr,
    input logic [2:0] i_req_size,
    input logic [3:0] i_req_cache,
    input logic [2:0] i_req_prot,
    input logic [DATA_BYTES*8-1:0] i_req_wdata,
    input logic [DATA_BYTES-1:0] i_req_wstrb,
    input logic [ID_BITS-1:0] i_req_id,
    // RVY: the tags of a write request's line (ignored unless its ID is
    // below CTAG_IDS).
    input logic [Granules-1:0] i_req_wctag = '0,

    output logic o_resp_valid,
    input logic i_resp_ready,
    output logic o_resp_write,
    output logic [ID_BITS-1:0] o_resp_id,
    output logic [DATA_BYTES*8-1:0] o_resp_rdata,
    output logic [1:0] o_resp_status,
    // RVY, with o_resp_rdata: the tags of an OKAY read of a tag-carrying ID,
    // and zero for every other response.
    output logic [Granules-1:0] o_resp_ctag,
    output logic o_tag_clear_req,
    input logic i_tag_clear_done = 1'b0,
    output logic o_resp_valid_id,
    output logic o_resp_ok_id,
    // Read payload taps are consumed only when the selected response is a read.
    output logic o_read_resp_valid,
    output logic [ID_BITS-1:0] o_read_resp_id,
    output logic [DATA_BYTES*8-1:0] o_read_resp_rdata,
    output logic [1:0] o_read_resp_status,
    // Capture edge for payload metadata parallel to the R response buffer,
    // outside reset.
    output logic o_read_resp_capture,
    // Includes queued requests, fabric transactions, buffered responses, and
    // pre-reset traffic. It is not merely an AXI channel-idle indication.
    output logic o_idle,

    output logic o_axi_awvalid,
    input logic i_axi_awready,
    output logic [ID_BITS-1:0] o_axi_awid,
    output logic [ADDR_WIDTH-1:0] o_axi_awaddr,
    output logic [7:0] o_axi_awlen,
    output logic [2:0] o_axi_awsize,
    output logic [1:0] o_axi_awburst,
    output logic o_axi_awlock,
    output logic [3:0] o_axi_awcache,
    output logic [2:0] o_axi_awprot,
    output logic [3:0] o_axi_awqos,
    output logic [3:0] o_axi_awregion,
    output logic [USER_BITS-1:0] o_axi_awuser,
    output logic o_axi_wvalid,
    input logic i_axi_wready,
    output logic [DATA_BYTES*8-1:0] o_axi_wdata,
    output logic [DATA_BYTES-1:0] o_axi_wstrb,
    output logic o_axi_wlast,
    output logic [USER_BITS-1:0] o_axi_wuser,
    input logic i_axi_bvalid,
    output logic o_axi_bready,
    input logic [ID_BITS-1:0] i_axi_bid,
    input logic [1:0] i_axi_bresp,
    input logic [USER_BITS-1:0] i_axi_buser,
    output logic o_axi_arvalid,
    input logic i_axi_arready,
    output logic [ID_BITS-1:0] o_axi_arid,
    output logic [ADDR_WIDTH-1:0] o_axi_araddr,
    output logic [7:0] o_axi_arlen,
    output logic [2:0] o_axi_arsize,
    output logic [1:0] o_axi_arburst,
    output logic o_axi_arlock,
    output logic [3:0] o_axi_arcache,
    output logic [2:0] o_axi_arprot,
    output logic [3:0] o_axi_arqos,
    output logic [3:0] o_axi_arregion,
    output logic [USER_BITS-1:0] o_axi_aruser,
    input logic i_axi_rvalid,
    output logic o_axi_rready,
    input logic [ID_BITS-1:0] i_axi_rid,
    input logic [DATA_BYTES*8-1:0] i_axi_rdata,
    input logic [1:0] i_axi_rresp,
    input logic i_axi_rlast,
    input logic [USER_BITS-1:0] i_axi_ruser
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
  logic axi_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_axi_rst) axi_reset_seen_q <= 1'b1;
`endif
  localparam int unsigned NumIds = 1 << ID_BITS;

  initial begin
    if (ADDR_WIDTH < $clog2(
            DATA_BYTES
        ) || DATA_BYTES < 8 || DATA_BYTES > 128 || (DATA_BYTES & (DATA_BYTES - 1)) != 0)
      $fatal(1, "cpu_axi_master: data bus must be a power of two, 8..128 bytes");
    if (ID_BITS < 1 || ID_BITS > 8 || USER_BITS < 1)
      $fatal(1, "cpu_axi_master: ID_BITS must be 1..8 and USER_BITS positive");
    if (RVY && (DATA_BYTES < 16 || USER_BITS < Granules || CTAG_IDS > (1 << ID_BITS)))
      $fatal(1, "cpu_axi_master: RVY needs a tag bit per 16 bytes in USER_BITS");
  end

`ifdef FROST_RANDOM_START
  localparam bit RandomStart = 1'b1;
`else
  localparam bit RandomStart = 1'b0;
`endif

  logic ar_valid_q = RandomStart ? 'x : 1'b0;
  logic aw_valid_q = RandomStart ? 'x : 1'b0;
  logic w_valid_q = RandomStart ? 'x : 1'b0;
  logic [ADDR_WIDTH-1:0] ar_addr_q, aw_addr_q;
  logic [ID_BITS-1:0] ar_id_q, aw_id_q;
  logic [2:0] ar_size_q, aw_size_q, ar_prot_q, aw_prot_q;
  logic [3:0] ar_cache_q, aw_cache_q;
  logic [DATA_BYTES*8-1:0] w_data_q;
  logic [DATA_BYTES-1:0] w_strb_q;

  // Busy IDs include responses buffered for the CPU. Fabric-pending IDs
  // exclude those responses, so a CPU reset never waits twice for one reply.
  logic [NumIds-1:0] busy_q = RandomStart ? 'x : '0;
  logic [NumIds-1:0] pending_q = RandomStart ? 'x : '0;
  // pending_q qualifies this payload and each accepted request sets its bit.
  logic [NumIds-1:0] write_q = RandomStart ? 'x : '0;
  logic [NumIds-1:0] stale_q = RandomStart ? 'x : '0;
  logic [NumIds-1:0] stale_d;
  logic stale_any_q = RandomStart ? 'x : 1'b0;
  logic req_fire, r_fire, b_fire, resp_fire;
  logic r_known, b_known;

  // An accepted request reaches AXI registers that i_rst does not clear.
  // Even a drain request cannot reuse an ID still awaiting its old response.
  assign o_stale_ids = stale_q;
  // While an old response is owed only drain requests pass, and they pass
  // before the tag clear: that response can wait for one of them, and the
  // clear waits for that response.
  logic tags_cleared_q, drain_before_clear;
`ifdef F_DRAIN_MUTANT
  // Mutation for the proof's mutant task only: the drain waits for the clear.
  assign drain_before_clear = 1'b0;
`else
  assign drain_before_clear = stale_any_q;
`endif
  assign o_req_ready = !i_rst && !i_axi_rst &&
      (!stale_any_q || (i_req_drain && !stale_q[i_req_id])) && !busy_q[i_req_id] &&
      (!TAG_CLEAR || tags_cleared_q || drain_before_clear) &&
      (i_req_write ? (!aw_valid_q && !w_valid_q) : !ar_valid_q);
  assign req_fire = i_req_valid && o_req_ready;

  // The AXI side takes its reset from the fabric's own signal.
  assign o_axi_awvalid = aw_valid_q && !i_axi_rst;
  assign o_axi_awid = aw_id_q;
  assign o_axi_awaddr = aw_addr_q;
  assign o_axi_awlen = 0;
  assign o_axi_awsize = aw_size_q;
  assign o_axi_awburst = 2'b01;
  assign o_axi_awlock = 1'b0;
  assign o_axi_awcache = aw_cache_q;
  assign o_axi_awprot = aw_prot_q;
  assign o_axi_awqos = '0;
  assign o_axi_awregion = '0;
  assign o_axi_awuser = '0;
  assign o_axi_wvalid = w_valid_q && !i_axi_rst;
  assign o_axi_wdata = w_data_q;
  assign o_axi_wstrb = w_strb_q;
  assign o_axi_wlast = 1'b1;
  assign o_axi_arvalid = ar_valid_q && !i_axi_rst;
  assign o_axi_arid = ar_id_q;
  assign o_axi_araddr = ar_addr_q;
  assign o_axi_arlen = 0;
  assign o_axi_arsize = ar_size_q;
  assign o_axi_arburst = 2'b01;
  assign o_axi_arlock = 1'b0;
  assign o_axi_arcache = ar_cache_q;
  assign o_axi_arprot = ar_prot_q;
  assign o_axi_arqos = '0;
  assign o_axi_arregion = '0;
  assign o_axi_aruser = '0;

  always_ff @(posedge i_clk) begin
    if (ar_valid_q && i_axi_arready) ar_valid_q <= 1'b0;
    if (aw_valid_q && i_axi_awready) aw_valid_q <= 1'b0;
    if (w_valid_q && i_axi_wready) w_valid_q <= 1'b0;
    if (i_axi_rst) begin
      ar_valid_q <= 1'b0;
      aw_valid_q <= 1'b0;
      w_valid_q  <= 1'b0;
    end
    if (req_fire) begin
      if (i_req_write) begin
        aw_valid_q <= 1'b1;
        w_valid_q <= 1'b1;
        aw_addr_q <= i_req_addr;
        aw_id_q <= i_req_id;
        aw_size_q <= i_req_size;
        aw_cache_q <= i_req_cache;
        aw_prot_q <= i_req_prot;
        w_data_q <= i_req_wdata;
        w_strb_q <= i_req_wstrb;
      end else begin
        ar_valid_q <= 1'b1;
        ar_addr_q <= i_req_addr;
        ar_id_q <= i_req_id;
        ar_size_q <= i_req_size;
        ar_cache_q <= i_req_cache;
        ar_prot_q <= i_req_prot;
      end
    end
  end

  logic r_valid_q = RandomStart ? 'x : 1'b0;
  logic b_valid_q = RandomStart ? 'x : 1'b0;
  logic [ID_BITS-1:0] r_id_q, b_id_q;
  logic [DATA_BYTES*8-1:0] r_data_q;
  logic [1:0] r_status_q, b_status_q;
  logic prefer_b_q = RandomStart ? 'x : 1'b0;
  // Choose the next visible response on the edge that fills the buffers.
  // A stall locks the choice even if the other buffer fills. When advancing,
  // the unselected channel survives and either vacant channel can refill.
  // The uncached turnover flags use a local one-hot copy of the choice.
  logic select_b = RandomStart ? 'x : 1'b0;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *)
`endif
  logic turnover_b_q = RandomStart ? 'x : 1'b0;
  logic turnover_r_q = RandomStart ? 'x : 1'b0;
  wire next_r = (r_valid_q && select_b) || (i_axi_rvalid && r_known);
  wire next_b = (b_valid_q && !select_b) || (i_axi_bvalid && b_known);
  wire next_prefer_b = o_resp_valid ? !select_b : prefer_b_q;
  wire choose_b = next_b && (!next_r || next_prefer_b);
  always_ff @(posedge i_clk) begin
    if (i_rst || i_axi_rst) begin
      select_b <= 1'b0;
      turnover_b_q <= 1'b0;
      turnover_r_q <= 1'b0;
    end else if (!o_resp_valid || i_resp_ready) begin
      select_b <= choose_b;
      turnover_b_q <= choose_b;
      turnover_r_q <= next_r && !choose_b;
    end
  end
  assign o_resp_valid = r_valid_q || b_valid_q;
  assign o_resp_write = select_b;
  assign o_resp_id = select_b ? b_id_q : r_id_q;
  assign o_resp_rdata = select_b ? '0 : r_data_q;
  assign o_resp_status = select_b ? b_status_q : r_status_q;
  assign o_read_resp_valid = o_resp_valid && !select_b;
  assign o_read_resp_id = r_id_q;
  assign o_read_resp_rdata = r_data_q;
  assign o_read_resp_status = r_status_q;
  assign o_read_resp_capture = r_fire && r_known;
  // Decode each buffer's ID and status independently. Neither turnover
  // signal needs the shared response valid or the wide data select.
  wire flag_b = turnover_b_q && b_id_q == ID_BITS'(FLAG_RESP_ID);
  wire flag_r = turnover_r_q && r_id_q == ID_BITS'(FLAG_RESP_ID);
  assign o_resp_valid_id = flag_b || flag_r;
  assign o_resp_ok_id = (flag_b && b_status_q == 2'b00) || (flag_r && r_status_q == 2'b00);
  assign resp_fire = o_resp_valid && i_resp_ready;
  // The fabric outlives i_rst, so a response drains through it.
  assign o_axi_rready = !i_axi_rst && (i_rst || !r_valid_q || (resp_fire && !select_b));
  assign o_axi_bready = !i_axi_rst && (i_rst || !b_valid_q || (resp_fire && select_b));
  assign r_fire = i_axi_rvalid && o_axi_rready;
  assign b_fire = i_axi_bvalid && o_axi_bready;
  assign r_known = pending_q[i_axi_rid] && !write_q[i_axi_rid];
  assign b_known = pending_q[i_axi_bid] && write_q[i_axi_bid];
  assign o_idle = !(|busy_q) && !stale_any_q && !ar_valid_q && !aw_valid_q &&
      !w_valid_q && !r_valid_q && !b_valid_q;

  always_ff @(posedge i_clk) begin
    if (i_rst || i_axi_rst) begin
      busy_q <= '0;
      pending_q <= '0;
      r_valid_q <= 1'b0;
      b_valid_q <= 1'b0;
      prefer_b_q <= 1'b0;
    end else begin
      if (resp_fire) begin
        busy_q[o_resp_id] <= 1'b0;
        prefer_b_q <= !select_b;
        if (select_b) b_valid_q <= 1'b0;
        else r_valid_q <= 1'b0;
      end
      if (req_fire) begin
        busy_q[i_req_id] <= 1'b1;
        pending_q[i_req_id] <= 1'b1;
        write_q[i_req_id] <= i_req_write;
      end
      if (r_fire && r_known) begin
        pending_q[i_axi_rid] <= 1'b0;
        r_valid_q <= 1'b1;
        r_id_q <= i_axi_rid;
        r_status_q <= i_axi_rresp;
      end
      if (b_fire && b_known) begin
        pending_q[i_axi_bid] <= 1'b0;
        b_valid_q <= 1'b1;
        b_id_q <= i_axi_bid;
        b_status_q <= i_axi_bresp;
      end
    end
  end

  // Payload writes use buffer vacancy or selected-read readiness. Ownership
  // qualifies the valid flag and response publication, and the reset edge
  // clears the flag.
  logic r_payload_write;
  assign r_payload_write = i_axi_rvalid && (!r_valid_q || (i_resp_ready && !select_b));
  always_ff @(posedge i_clk) begin
    if (r_payload_write) r_data_q <= i_axi_rdata;
  end

  // i_rst does not clear these flags: they record the responses it abandons.
  always_comb begin
    stale_d = stale_q;
    if (i_rst) stale_d |= pending_q;
    if (r_fire) stale_d[i_axi_rid] = 1'b0;
    if (b_fire) stale_d[i_axi_bid] = 1'b0;
    if (i_axi_rst) stale_d = '0;
  end
  always_ff @(posedge i_clk) begin
    stale_q <= stale_d;
    stale_any_q <= |stale_d;
  end

  if (TAG_CLEAR) begin : gen_tag_clear
    // The request rises only with the previous handshake's done low, so a
    // done left from before a short reset cannot answer the new request.
    logic tag_clear_req_q;
    always_ff @(posedge i_clk) begin
      if (i_rst || i_axi_rst) begin
        tags_cleared_q  <= 1'b0;
        tag_clear_req_q <= 1'b0;
      end else if (!tags_cleared_q) begin
        if (!tag_clear_req_q) begin
          if (!stale_any_q && !i_tag_clear_done) tag_clear_req_q <= 1'b1;
        end else if (i_tag_clear_done) begin
          tags_cleared_q  <= 1'b1;
          tag_clear_req_q <= 1'b0;
        end
      end
    end
    assign o_tag_clear_req = tag_clear_req_q;
`ifndef SYNTHESIS
    always @(posedge i_clk) begin
      if (reset_seen_q && axi_reset_seen_q && !i_rst && !i_axi_rst) begin
        // No request leaves before the clear but one that drains the old
        // epoch, and the clear is asked for only with nothing owed from
        // before the reset.
        if (req_fire)
          p_tag_clear_before_request : assert (tags_cleared_q || (stale_any_q && i_req_drain));
        if (tag_clear_req_q) p_tag_clear_after_drain : assert (!stale_any_q && !tags_cleared_q);
      end
    end
`endif
  end else begin : gen_no_tag_clear
    assign tags_cleared_q  = 1'b1;
    assign o_tag_clear_req = 1'b0;
  end

  // USER inputs are deliberately not interpreted. Transaction status is
  // RRESP/BRESP; incoming USER bits cannot change the CPU's memory semantics.
  // (With RVY the tag bits of RUSER are data, gated below by that status.)
  logic unused_user;
  assign unused_user = ^{i_axi_ruser, i_axi_buser};

  if (RVY) begin : gen_ctag
    // The write tags register with the W payload and the read tags with the
    // R payload, on the same enables. A request of an ID that carries no
    // tags writes zero tags; a response shows tags only for the read of a
    // tag-carrying ID that the slave completed with OKAY, so an error, a
    // write response or another owner's read can never present a tag.
    logic [Granules-1:0] w_ctag_q, r_ctag_q;
    logic write_tagged, read_tagged;
`ifdef F_CTAG_MUTANT
    // Mutation for the proof's mutant task only: neither gate is applied.
    assign write_tagged = 1'b1;
    assign read_tagged  = !select_b;
`else
    assign write_tagged = int'(i_req_id) < CTAG_IDS;
    assign read_tagged  = !select_b && r_status_q == 2'b00 && int'(r_id_q) < CTAG_IDS;
`endif
    always_ff @(posedge i_clk) begin
      if (req_fire && i_req_write) w_ctag_q <= write_tagged ? i_req_wctag : '0;
      if (r_payload_write) r_ctag_q <= i_axi_ruser[Granules-1:0];
    end
    assign o_axi_wuser = USER_BITS'(w_ctag_q);
    assign o_resp_ctag = read_tagged ? r_ctag_q : '0;
`ifdef FORMAL
    // The external tag boundary. A W beat carries exactly the data, strobes
    // and tags of the write request that loaded it (zero tags for an ID
    // without tags), and a read response exactly the data and RUSER tags of
    // the R beat that loaded it, shown only for an OKAY read of a
    // tag-carrying ID. Each shadow pair loads on the enable of the register
    // pair it describes, so every invariant is inductive at depth one; the
    // load flags have no reset, as the registers have none. F_CTAG_MUTANT
    // removes both gates above and turns the gate checks into covers of
    // their violation.
`ifdef F_CTAG_MUTANT
    `define F_CTAG_CHECK(label, condition) label : cover (!(condition))
`else
    `define F_CTAG_CHECK(label, condition) label : assert (condition)
`endif
    logic f_w_loaded_q = 1'b0, f_r_loaded_q = 1'b0;
    logic [DATA_BYTES*8-1:0] f_w_data_q, f_r_data_q;
    logic [DATA_BYTES-1:0] f_w_strb_q;
    logic [Granules-1:0] f_w_ctag_q, f_r_ctag_q;
    always_ff @(posedge i_clk) begin
      if (req_fire && i_req_write) begin
        f_w_loaded_q <= 1'b1;
        f_w_data_q <= i_req_wdata;
        f_w_strb_q <= i_req_wstrb;
        f_w_ctag_q <= int'(i_req_id) < CTAG_IDS ? i_req_wctag : '0;
      end
      if (r_payload_write) begin
        f_r_loaded_q <= 1'b1;
        f_r_data_q <= i_axi_rdata;
        f_r_ctag_q <= i_axi_ruser[Granules-1:0];
      end
      if (f_w_loaded_q) begin
        p_w_data_with_request : assert (o_axi_wdata == f_w_data_q && o_axi_wstrb == f_w_strb_q);
        `F_CTAG_CHECK(p_w_tags_with_request, o_axi_wuser == USER_BITS'(f_w_ctag_q));
      end
      if (f_r_loaded_q)
        p_r_tags_with_data : assert (r_data_q == f_r_data_q && r_ctag_q == f_r_ctag_q);
      if (o_resp_valid) begin
        if (o_resp_write || o_resp_status != 2'b00 || int'(o_resp_id) >= CTAG_IDS) begin
          `F_CTAG_CHECK(p_resp_ctag_gated, o_resp_ctag == '0);
        end else begin
          p_resp_ctag_with_data : assert (o_resp_ctag == r_ctag_q && o_resp_rdata == r_data_q);
        end
      end
      c_wuser_tagged : cover (o_axi_wvalid && |o_axi_wuser);
      c_wuser_cleared : cover (o_axi_wvalid && f_w_loaded_q && f_w_ctag_q == '0 && |i_req_wctag);
      c_resp_tagged : cover (o_resp_valid && |o_resp_ctag);
      c_error_read_untagged :
      cover (o_resp_valid && !o_resp_write && o_resp_status != 2'b00 && |r_ctag_q);
    end
    `undef F_CTAG_CHECK
`endif
  end else begin : gen_no_ctag
    assign o_axi_wuser = '0;
    assign o_resp_ctag = '0;
  end

`ifdef CPU_AXI_PAYLOAD_PROOF
  // Independent reference using the resident channels and last winner.
  logic f_stalled_q, f_winner_q;
  wire f_select_b = f_stalled_q ? f_winner_q : (b_valid_q && (!r_valid_q || prefer_b_q));
  always_ff @(posedge i_clk) begin
    if (i_rst || i_axi_rst) f_stalled_q <= 1'b0;
    else f_stalled_q <= o_resp_valid && !i_resp_ready;
    f_winner_q <= f_select_b;
  end
  logic f_payload_reset_seen_q = 1'b0;
  logic [DATA_BYTES*8-1:0] f_owned_payload_q;
  always_ff @(posedge i_clk) begin
    if (i_rst || i_axi_rst) f_payload_reset_seen_q <= 1'b1;
    if (!i_rst && !i_axi_rst && r_fire && r_known) f_owned_payload_q <= i_axi_rdata;
    if (f_payload_reset_seen_q) begin
      p_response_choice :
      assert (select_b == f_select_b && turnover_b_q == f_select_b &&
              turnover_r_q == (o_resp_valid && !f_select_b));
      if (r_valid_q) begin
        p_owned_read_payload : assert (r_data_q == f_owned_payload_q);
      end
      cover_stalled_read :
      cover (!i_rst && !i_axi_rst && r_valid_q && o_resp_valid && !select_b && !i_resp_ready);
      cover_owned_replacement :
      cover (!i_rst && !i_axi_rst && r_valid_q && resp_fire && !select_b && r_fire && r_known);
      cover_b_before_read :
      cover (!i_rst && !i_axi_rst && r_valid_q && b_valid_q && select_b && resp_fire &&
             i_axi_rvalid);
      cover_unowned_read : cover (!i_rst && !i_axi_rst && !r_valid_q && r_fire && !r_known);
      cover_reset_with_read : cover (i_rst && r_valid_q);
    end
  end
`endif

`ifndef SYNTHESIS
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  wire sim_reset_seen_q = reset_seen_q && axi_reset_seen_q;
`endif
`ifdef FORMAL
  always_comb
    if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk)
    if (sim_reset_seen_q) begin
`endif
      p_resp_valid_id_exact :
      assert (o_resp_valid_id == (o_resp_valid && (o_resp_id == ID_BITS'(FLAG_RESP_ID))));
      p_resp_ok_id_exact :
      assert (o_resp_ok_id ==
            (o_resp_valid && (o_resp_id == ID_BITS'(FLAG_RESP_ID)) && (o_resp_status == 2'b00)));
    end
  always @(posedge i_clk) begin
    if (reset_seen_q && axi_reset_seen_q && req_fire) begin
      assert (i_req_size <= 3'($clog2(DATA_BYTES)))
      else $error("cpu_axi_master: transfer exceeds bus width");
      assert ((i_req_addr & ((ADDR_WIDTH'(1) << i_req_size) - 1)) == 0)
      else
        $error(
            "cpu_axi_master: unaligned request id=%0d write=%b addr=%h size=%0d",
            i_req_id,
            i_req_write,
            i_req_addr,
            i_req_size
        );
    end
    if (reset_seen_q && axi_reset_seen_q && !i_rst && !i_axi_rst && r_fire && r_known) begin
      assert (i_axi_rlast)
      else $error("cpu_axi_master: expected single-beat RLAST");
    end
  end
`endif
endmodule
