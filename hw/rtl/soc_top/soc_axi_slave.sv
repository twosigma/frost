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

// FROST's private AXI decode: physical DDR addresses pass to the board's
// 5-bit-ID line interface; low memory and devices use one local request port.
// The decode depends on addresses, never on cacheability encoded in AXI IDs.
// Both AXI and local interfaces retain ownership through backpressure. Only
// fabric reset cancels transactions; core-only reset does not reset this block.
module soc_axi_slave #(
    parameter int unsigned ADDR_WIDTH = riscv_pkg::PhysAddrBits,
    parameter int unsigned DATA_BYTES = 64,
    parameter int unsigned ID_BITS = 6,
    parameter int unsigned USER_BITS = 1,
    parameter longint unsigned DDR_BASE = riscv_pkg::DdrBase,
    parameter longint unsigned DDR_BYTES = riscv_pkg::DdrCapacityBytes,
    parameter bit LOCAL_USER_ENABLE = 1'b0,
    parameter int unsigned MEM_SIZE_BYTES = 2 ** riscv_pkg::LowBramAddrBits,
    // RVY: the low DATA_BYTES/16 bits of WUSER and RUSER are the capability
    // tags of a DDR line (bit g for the granule at byte 16g) and pass between
    // the CPU port and the DDR port. Local transactions carry none. 0 builds
    // none of this; USER_BITS must cover the tag bits when it is set.
    parameter bit RVY = 1'b0,
    // RVY: the local port serves a capability-width access, one aligned
    // 16-byte beat (AxSIZE 4), to the first LOCAL_CAP_BYTES bytes of the
    // address space (FROST's low block RAM) and to nowhere else. Its tag is
    // the WUSER or RUSER bit of the granule's lane. Every other 16-byte local
    // request stays an error, as all are with 0, which builds none of this;
    // USER_BITS must cover the tag bits when it is not 0.
    parameter longint unsigned LOCAL_CAP_BYTES = 0,
    localparam int unsigned Granules = DATA_BYTES >= 16 ? DATA_BYTES / 16 : 1
) (
    input  logic                                 i_clk,
    input  logic                                 i_axi_rst,
    output logic                                 o_local_valid,
    input  logic                                 i_local_ready,
    output logic                                 o_local_write,
    output logic [               ADDR_WIDTH-1:0] o_local_addr,
    output logic [                          2:0] o_local_size,
    output logic [                          2:0] o_local_prot,
    output logic [                         63:0] o_local_wdata,
    output logic [                          7:0] o_local_wstrb,
    output logic                                 o_local_error,
    output logic                                 o_local_fast_bram,
    input  logic                                 i_local_resp_valid,
    output logic                                 o_local_resp_ready,
    input  logic [             DATA_BYTES*8-1:0] i_local_resp_rdata,
    input  logic [                          1:0] i_local_resp_status,
    input  logic                                 i_axi_awvalid,
    output logic                                 o_axi_awready,
    input  logic [                  ID_BITS-1:0] i_axi_awid,
    input  logic [               ADDR_WIDTH-1:0] i_axi_awaddr,
    input  logic [                          7:0] i_axi_awlen,
    input  logic [                          2:0] i_axi_awsize,
    input  logic [                          1:0] i_axi_awburst,
    input  logic                                 i_axi_awlock,
    input  logic [                          3:0] i_axi_awcache,
    input  logic [                          2:0] i_axi_awprot,
    input  logic [                          3:0] i_axi_awqos,
    input  logic [                          3:0] i_axi_awregion,
    input  logic [                USER_BITS-1:0] i_axi_awuser,
    input  logic                                 i_axi_wvalid,
    output logic                                 o_axi_wready,
    input  logic [             DATA_BYTES*8-1:0] i_axi_wdata,
    input  logic [               DATA_BYTES-1:0] i_axi_wstrb,
    input  logic                                 i_axi_wlast,
    input  logic [                USER_BITS-1:0] i_axi_wuser,
    output logic                                 o_axi_bvalid,
    input  logic                                 i_axi_bready,
    output logic [                  ID_BITS-1:0] o_axi_bid,
    output logic [                          1:0] o_axi_bresp,
    output logic [                USER_BITS-1:0] o_axi_buser,
    input  logic                                 i_axi_arvalid,
    output logic                                 o_axi_arready,
    input  logic [                  ID_BITS-1:0] i_axi_arid,
    input  logic [               ADDR_WIDTH-1:0] i_axi_araddr,
    input  logic [                          7:0] i_axi_arlen,
    input  logic [                          2:0] i_axi_arsize,
    input  logic [                          1:0] i_axi_arburst,
    input  logic                                 i_axi_arlock,
    input  logic [                          3:0] i_axi_arcache,
    input  logic [                          2:0] i_axi_arprot,
    input  logic [                          3:0] i_axi_arqos,
    input  logic [                          3:0] i_axi_arregion,
    input  logic [                USER_BITS-1:0] i_axi_aruser,
    output logic                                 o_axi_rvalid,
    input  logic                                 i_axi_rready,
    output logic [                  ID_BITS-1:0] o_axi_rid,
    output logic [             DATA_BYTES*8-1:0] o_axi_rdata,
    output logic [                          1:0] o_axi_rresp,
    output logic                                 o_axi_rlast,
    output logic [                USER_BITS-1:0] o_axi_ruser,
    output logic                                 o_ddr_axi_awvalid,
    input  logic                                 i_ddr_axi_awready,
    output logic [                          4:0] o_ddr_axi_awid,
    output logic [riscv_pkg::DdrAxiAddrBits-1:0] o_ddr_axi_awaddr,
    output logic [                          7:0] o_ddr_axi_awlen,
    output logic [                          2:0] o_ddr_axi_awsize,
    output logic [                          1:0] o_ddr_axi_awburst,
    output logic                                 o_ddr_axi_wvalid,
    input  logic                                 i_ddr_axi_wready,
    output logic [             DATA_BYTES*8-1:0] o_ddr_axi_wdata,
    output logic [               DATA_BYTES-1:0] o_ddr_axi_wstrb,
    output logic                                 o_ddr_axi_wlast,
    input  logic                                 i_ddr_axi_bvalid,
    output logic                                 o_ddr_axi_bready,
    input  logic [                          4:0] i_ddr_axi_bid,
    input  logic [                          1:0] i_ddr_axi_bresp,
    output logic                                 o_ddr_axi_arvalid,
    input  logic                                 i_ddr_axi_arready,
    output logic [                          4:0] o_ddr_axi_arid,
    output logic [riscv_pkg::DdrAxiAddrBits-1:0] o_ddr_axi_araddr,
    output logic [                          7:0] o_ddr_axi_arlen,
    output logic [                          2:0] o_ddr_axi_arsize,
    output logic [                          1:0] o_ddr_axi_arburst,
    input  logic                                 i_ddr_axi_rvalid,
    output logic                                 o_ddr_axi_rready,
    input  logic [                          4:0] i_ddr_axi_rid,
    input  logic [             DATA_BYTES*8-1:0] i_ddr_axi_rdata,
    input  logic [                          1:0] i_ddr_axi_rresp,
    input  logic                                 i_ddr_axi_rlast,
    output logic [                USER_BITS-1:0] o_local_user,
    // RVY: a DDR write's tags and a DDR read's tags.
    output logic [                 Granules-1:0] o_ddr_axi_wuser,
    input  logic [                 Granules-1:0] i_ddr_axi_ruser = '0,
    // RVY (LOCAL_CAP_BYTES): the upper dword, its strobes and the tag of a
    // 16-byte capability write beside o_local_wdata and o_local_wstrb, and
    // the tag of a 16-byte read beside i_local_resp_rdata, whose low 128
    // bits are then the granule.
    output logic [                         63:0] o_local_wdata_hi,
    output logic [                          7:0] o_local_wstrb_hi,
    output logic                                 o_local_wtag,
    input  logic                                 i_local_resp_rtag = 1'b0
);
  localparam int unsigned OffsetBits = $clog2(DATA_BYTES);
  // CPU and local peers cancel on the shared reset edge and resume after
  // the first active edge. The external DDR receiver has a separate reset.
  // Mask its VALID and READY pins immediately, even if i_clk has stopped.
  logic active_q;
  always_ff @(posedge i_clk) begin
    if (i_axi_rst) active_q <= 1'b0;
    else active_q <= 1'b1;
  end

  // W may arrive before AW, or stall on either destination. Hold the full
  // beat until the address selects its byte lanes and the destination takes
  // it. In particular, an unsent DDR AW must not consume the next W.
  logic w_valid, w_ready, w_last;
  logic [DATA_BYTES*8-1:0] w_data;
  logic [  DATA_BYTES-1:0] w_strb;
  axi_channel_skid #(
      .WIDTH(DATA_BYTES * 9 + 1)
  ) w_skid (
      .i_clk,
      .i_rst(i_axi_rst),
      .i_valid(i_axi_wvalid),
      .o_ready(o_axi_wready),
      .i_payload({i_axi_wdata, i_axi_wstrb, i_axi_wlast}),
      .o_valid(w_valid),
      .i_ready(w_ready),
      .o_payload({w_data, w_strb, w_last})
  );
  // RVY: WUSER, a beat's capability tags, is held with the beat, in a skid
  // that takes and gives up beats on the same handshakes. Every use of a
  // beat reads the skids' outputs: the raw W channel may show a later beat.
  logic [USER_BITS-1:0] w_user;
  if (RVY || LOCAL_CAP_BYTES != 0) begin : gen_w_user
    logic w_user_ready, w_user_valid;
    axi_channel_skid #(
        .WIDTH(USER_BITS)
    ) w_user_skid (
        .i_clk,
        .i_rst(i_axi_rst),
        .i_valid(i_axi_wvalid),
        .o_ready(w_user_ready),
        .i_payload(i_axi_wuser),
        .o_valid(w_user_valid),
        .i_ready(w_ready),
        .o_payload(w_user)
    );
`ifndef SYNTHESIS
    logic w_reset_seen_q = 1'b0;
    always @(posedge i_clk) begin
      if (i_axi_rst) w_reset_seen_q <= 1'b1;
      if (w_reset_seen_q && !i_axi_rst)
        p_w_user_with_beat : assert (w_user_valid == w_valid && w_user_ready == o_axi_wready);
    end
`endif
  end else begin : gen_no_w_user
    assign w_user = '0;
  end

  // Decode the head offer. Keep the local read queue behind this skid so
  // a DDR read can still pass a waiting local read. Unused attributes are
  // ignored on both destinations, and the board issues single-beat INCR.
  logic ar_valid, ar_ready, ar_lock;
  logic [ID_BITS-1:0] ar_id;
  logic [ADDR_WIDTH-1:0] ar_addr;
  logic [7:0] ar_len;
  logic [2:0] ar_size, ar_prot;
  axi_channel_skid #(
      .WIDTH(ID_BITS + ADDR_WIDTH + 8 + 3 + 1 + 3)
  ) ar_skid (
      .i_clk,
      .i_rst(i_axi_rst),
      .i_valid(i_axi_arvalid),
      .o_ready(o_axi_arready),
      .i_payload({i_axi_arid, i_axi_araddr, i_axi_arlen, i_axi_arsize, i_axi_arlock, i_axi_arprot}),
      .o_valid(ar_valid),
      .i_ready(ar_ready),
      .o_payload({ar_id, ar_addr, ar_len, ar_size, ar_lock, ar_prot})
  );

  logic aw_valid_q, aw_sent_q, w_sent_q, aw_ddr_q, aw_bad_q;
  logic [ID_BITS-1:0] aw_id_q;
  logic [ADDR_WIDTH-1:0] aw_addr_q;
  logic [2:0] aw_size_q, aw_prot_q;
  // While a DDR alias owns the local port, both fetch IDs can request BRAM.
  // Queue both in order so neither can hold AR ahead of the alias's DDR fill.
  typedef struct packed {
    logic [ID_BITS-1:0] id;
    logic [ADDR_WIDTH-1:0] addr;
    logic [2:0] size, prot;
    logic bad;
  } local_ar_t;
  local_ar_t ar_in, ar_head_q, ar_tail_q, local_ar;
  logic ar_valid_q, ar_tail_valid_q;
  logic ar_ddr, ar_ddr_ok, aw_ddr, aw_ddr_ok;
  wire normal_instruction_line = ar_prot[2] && ar_size == 5 && ar_addr[4:0] == 0;
  assign ar_ddr = ar_addr >= ADDR_WIDTH'(DDR_BASE) && 64'(ar_addr) < DDR_BASE + DDR_BYTES;
  assign aw_ddr = i_axi_awaddr >= ADDR_WIDTH'(DDR_BASE) && 64'(i_axi_awaddr) < DDR_BASE + DDR_BYTES;
  // FROST's board DDR port has five ID bits and whole-line transactions.
  // The reusable CPU interface keeps all six bits; this private narrowing is
  // valid only for cache writebacks/fills. Reject an unsupported transaction
  // without aliasing an ID or physical address.
  assign ar_ddr_ok = ar_ddr && ar_id < ID_BITS'(32) &&
      ar_len == 0 && ar_size == 3'(OffsetBits) && !ar_lock;
  assign aw_ddr_ok = aw_ddr && i_axi_awid < ID_BITS'(32) &&
      i_axi_awlen == 0 && i_axi_awsize == 3'(OffsetBits) && !i_axi_awlock;

  logic local_busy_q, local_write_q;
  logic [ID_BITS-1:0] local_id_q;
  logic [OffsetBits-4:0] local_dword_q;
  logic local_r_valid_q, local_b_valid_q;
  logic [ID_BITS-1:0] local_r_id_q, local_b_id_q;
  logic [DATA_BYTES*8-1:0] local_r_data_q;
  logic [1:0] local_r_status_q, local_b_status_q;
  logic choose_read, can_read, can_write, prefer_write_q;
  logic local_hold_q, local_hold_read_q;
  logic local_fire, local_resp_fire;
  // An idle local address slot may pass an accepted address directly to
  // the local port. Backpressure still captures it in the existing slot.
  wire fresh_local_ar = ar_valid && !ar_valid_q && !ar_ddr_ok;
  wire fresh_local_aw = i_axi_awvalid && o_axi_awready && !aw_ddr_ok;
  wire local_aw_valid = (aw_valid_q && !aw_ddr_q) || fresh_local_aw;
  assign ar_in.id   = ar_id;
  assign ar_in.addr = ar_addr;
  assign ar_in.size = ar_size;
  assign ar_in.prot = ar_prot;
  // RVY: an aligned 16-byte data access inside the capability window. Each
  // use is written with CapWindow so that it folds away without one.
  localparam bit CapWindow = LOCAL_CAP_BYTES != 0;
  logic cap_ar, cap_aw;
  if (LOCAL_CAP_BYTES != 0) begin : gen_local_cap_decode
    assign cap_ar = ar_size == 4 && ar_addr[3:0] == 0 && !ar_prot[2] &&
        64'(ar_addr) < LOCAL_CAP_BYTES;
    assign cap_aw = i_axi_awsize == 4 && i_axi_awaddr[3:0] == 0 && !i_axi_awprot[2] &&
        64'(i_axi_awaddr) < LOCAL_CAP_BYTES;
  end else begin : gen_no_local_cap_decode
    assign cap_ar = 1'b0;
    assign cap_aw = 1'b0;
  end
  assign ar_in.bad  = ar_ddr || ar_len != 0 || ar_lock ||
      (ar_size > 3 && !normal_instruction_line && !(CapWindow && cap_ar));
  assign local_ar = ar_valid_q ? ar_head_q : ar_in;
  wire [ID_BITS-1:0] local_aw_id = aw_valid_q ? aw_id_q : i_axi_awid;
  wire [ADDR_WIDTH-1:0] local_aw_addr = aw_valid_q ? aw_addr_q : i_axi_awaddr;
  wire [2:0] local_aw_size = aw_valid_q ? aw_size_q : i_axi_awsize;
  wire [2:0] local_aw_prot = aw_valid_q ? aw_prot_q : i_axi_awprot;

  wire local_aw_bad = aw_valid_q ? aw_bad_q : (aw_ddr && !aw_ddr_ok) ||
      i_axi_awlen != 0 || (!aw_ddr && i_axi_awsize > 3 && !(CapWindow && cap_aw)) || i_axi_awlock;
  assign can_read = (ar_valid_q || fresh_local_ar) && !local_r_valid_q;
  assign can_write = local_aw_valid && w_valid && !local_b_valid_q;
  // Once presented, a local request keeps its owner through backpressure,
  // including when the other address channel arrives in a later cycle.
  assign choose_read = local_hold_q ? local_hold_read_q :
      can_read && (!can_write || !prefer_write_q);
  assign o_local_valid = !local_busy_q && (can_read || can_write);
  assign o_local_write = !choose_read;
  assign o_local_addr = choose_read ? local_ar.addr : local_aw_addr;
  assign o_local_size = choose_read ? local_ar.size : local_aw_size;
  assign o_local_prot = choose_read ? local_ar.prot : local_aw_prot;
  assign o_local_wdata = 64'(w_data >> {local_aw_addr[OffsetBits-1:3], 6'b0});
  assign o_local_wstrb = 8'(w_strb >> {local_aw_addr[OffsetBits-1:3], 3'b0});
  assign o_local_error = choose_read ? local_ar.bad : local_aw_bad || !w_last;
  // Classify both local candidates before arbitration. The winner selects
  // one bit for the data BRAM and debug mirror on the acceptance edge.
  wire read_bram = !local_ar.bad && !local_ar.prot[2] && local_ar.size <= 3 &&
      64'(local_ar.addr) < 64'(MEM_SIZE_BYTES);
  wire write_bram = !local_aw_bad && w_last && !local_aw_prot[2] && local_aw_size <= 3 &&
      64'(local_aw_addr) < 64'(MEM_SIZE_BYTES);
  assign o_local_fast_bram = choose_read ? read_bram : write_bram;
  assign local_fire = o_local_valid && i_local_ready;
  assign o_local_resp_ready = local_busy_q && (local_write_q ? !local_b_valid_q : !local_r_valid_q);
  assign local_resp_fire = i_local_resp_valid && o_local_resp_ready;

  assign o_axi_awready = active_q && !aw_valid_q;
  assign w_ready = (aw_valid_q && aw_ddr_q) ? !w_sent_q && i_ddr_axi_wready :
      local_fire && !choose_read;
  assign o_ddr_axi_awvalid = aw_valid_q && aw_ddr_q && !aw_sent_q && !i_axi_rst;
  assign o_ddr_axi_awid = aw_id_q[4:0];
  assign o_ddr_axi_awaddr = riscv_pkg::DdrAxiAddrBits'(aw_addr_q - ADDR_WIDTH'(DDR_BASE));
  assign o_ddr_axi_awlen = 0;
  assign o_ddr_axi_awsize = aw_size_q;
  assign o_ddr_axi_awburst = 2'b01;
  assign o_ddr_axi_wvalid = aw_valid_q && aw_ddr_q && !w_sent_q && w_valid && !i_axi_rst;
  assign o_ddr_axi_wdata = w_data;
  assign o_ddr_axi_wstrb = w_strb;
  assign o_ddr_axi_wlast = w_last;

  assign ar_ready = ar_ddr_ok ? i_ddr_axi_arready : !ar_tail_valid_q;
  wire local_ar_push = ar_valid && ar_ready && !ar_ddr_ok;
  assign o_ddr_axi_arvalid = ar_valid && ar_ddr_ok && !i_axi_rst;
  assign o_ddr_axi_arid = ar_id[4:0];
  assign o_ddr_axi_araddr = riscv_pkg::DdrAxiAddrBits'(ar_addr - ADDR_WIDTH'(DDR_BASE));
  assign o_ddr_axi_arlen = 0;
  assign o_ddr_axi_arsize = ar_size;
  assign o_ddr_axi_arburst = 2'b01;

  logic r_hold_q, r_hold_local_q, r_local;
  logic b_hold_q, b_hold_local_q, b_local;
  // Forward a completed local response when its output slot is empty.
  // If AXI or DDR arbitration blocks it, the slot captures the exact beat.
  wire local_read_reply = local_resp_fire && !local_write_q;
  wire local_write_reply = local_resp_fire && local_write_q;
  wire local_r_available = local_r_valid_q || local_read_reply;
  wire local_b_available = local_b_valid_q || local_write_reply;
  wire [DATA_BYTES*8-1:0] local_reply_data = i_local_resp_rdata << {local_dword_q, 6'b0};
  assign r_local = r_hold_q ? r_hold_local_q : local_r_available;
  assign b_local = b_hold_q ? b_hold_local_q : local_b_available;
  assign o_axi_rvalid = active_q && (r_local ? local_r_available : i_ddr_axi_rvalid);
  assign o_axi_rid =
      r_local ? (local_r_valid_q ? local_r_id_q : local_id_q) : ID_BITS'(i_ddr_axi_rid);
  assign o_axi_rdata =
      r_local ? (local_r_valid_q ? local_r_data_q : local_reply_data) : i_ddr_axi_rdata;
  assign o_axi_rresp =
      r_local ? (local_r_valid_q ? local_r_status_q : i_local_resp_status) : i_ddr_axi_rresp;
  assign o_axi_rlast = r_local ? 1'b1 : i_ddr_axi_rlast;
  // RVY: the tag of a local 16-byte read, on the lane of its granule.
  logic [USER_BITS-1:0] local_r_user;
  if (RVY) begin : gen_ctag
    // The W beat's tags come from the skid with its data (w_user). The R
    // beat passes through combinationally with its data, so its tags do
    // too. A local read returns no tag but that of a capability-width read
    // of the capability window.
    assign o_ddr_axi_wuser = w_user[Granules-1:0];
    assign o_axi_ruser = r_local ? local_r_user : USER_BITS'(i_ddr_axi_ruser);
  end else begin : gen_no_ctag
    assign o_ddr_axi_wuser = '0;
    if (LOCAL_CAP_BYTES != 0) begin : gen_local_ruser
      assign o_axi_ruser = r_local ? local_r_user : '0;
    end else begin : gen_no_ruser
      assign o_axi_ruser = '0;
    end
  end
  if (LOCAL_CAP_BYTES != 0) begin : gen_local_cap
    // The write's upper dword and tag are those of the granule that holds
    // the addressed dword; the local side uses them only for a request it
    // accepts as a capability access. The read's tag is taken with its
    // data, only from an OKAY response, and buffered with it.
    logic [USER_BITS-1:0] local_r_user_q;
    wire [OffsetBits-5:0] aw_granule = local_aw_addr[OffsetBits-1:4];
    wire [OffsetBits-5:0] r_granule = local_dword_q[OffsetBits-4:1];
    wire [USER_BITS-1:0] local_reply_user =
        USER_BITS'(i_local_resp_rtag && i_local_resp_status == 2'b00) << r_granule;
    assign o_local_wdata_hi = 64'(w_data >> {aw_granule, 7'b1000000});
    assign o_local_wstrb_hi = 8'(w_strb >> {aw_granule, 4'b1000});
    assign o_local_wtag = w_user[aw_granule];
    always_ff @(posedge i_clk)
      if (!i_axi_rst && local_resp_fire && !local_write_q)
        local_r_user_q <= local_reply_user;
    assign local_r_user = local_r_valid_q ? local_r_user_q : local_reply_user;
  end else begin : gen_no_local_cap
    assign o_local_wdata_hi = '0;
    assign o_local_wstrb_hi = '0;
    assign o_local_wtag = 1'b0;
    assign local_r_user = '0;
  end
  initial begin
    if (LOCAL_CAP_BYTES != 0 && (DATA_BYTES < 16 || USER_BITS < Granules))
      $fatal(1, "soc_axi_slave: a capability window needs a tag bit per 16 bytes in USER_BITS");
  end
  assign o_ddr_axi_rready = !i_axi_rst && active_q && !r_local && i_axi_rready;
  assign o_axi_bvalid = active_q && (b_local ? local_b_available : i_ddr_axi_bvalid);
  assign o_axi_bid =
      b_local ? (local_b_valid_q ? local_b_id_q : local_id_q) : ID_BITS'(i_ddr_axi_bid);
  assign o_axi_bresp =
      b_local ? (local_b_valid_q ? local_b_status_q : i_local_resp_status) : i_ddr_axi_bresp;
  assign o_axi_buser = '0;
  assign o_ddr_axi_bready = !i_axi_rst && active_q && !b_local && i_axi_bready;

  always_ff @(posedge i_clk) begin
    if (i_axi_rst) begin
      aw_valid_q <= 1'b0;
      aw_sent_q <= 1'b0;
      w_sent_q <= 1'b0;
      ar_valid_q <= 1'b0;
      ar_tail_valid_q <= 1'b0;
      local_busy_q <= 1'b0;
      local_r_valid_q <= 1'b0;
      local_b_valid_q <= 1'b0;
      r_hold_q <= 1'b0;
      b_hold_q <= 1'b0;
      prefer_write_q <= 1'b0;
      local_hold_q <= 1'b0;
    end else begin
      local_hold_q <= o_local_valid && !i_local_ready;
      if (o_local_valid) local_hold_read_q <= choose_read;
      r_hold_q <= o_axi_rvalid && !i_axi_rready;
      if (o_axi_rvalid) r_hold_local_q <= r_local;
      b_hold_q <= o_axi_bvalid && !i_axi_bready;
      if (o_axi_bvalid) b_hold_local_q <= b_local;
      if (o_axi_rvalid && i_axi_rready && r_local) local_r_valid_q <= 1'b0;
      if (o_axi_bvalid && i_axi_bready && b_local) local_b_valid_q <= 1'b0;
      if (i_axi_awvalid && o_axi_awready) begin
        aw_valid_q <= 1'b1;
        aw_sent_q <= 1'b0;
        w_sent_q <= 1'b0;
        aw_id_q <= i_axi_awid;
        aw_addr_q <= i_axi_awaddr;
        aw_size_q <= i_axi_awsize;
        aw_prot_q <= i_axi_awprot;
        aw_ddr_q <= aw_ddr_ok;
        aw_bad_q <= (aw_ddr && !aw_ddr_ok) || i_axi_awlen != 0 ||
            (!aw_ddr && i_axi_awsize > 3 && !(CapWindow && cap_aw)) || i_axi_awlock;
      end
      if (o_ddr_axi_awvalid && i_ddr_axi_awready) aw_sent_q <= 1'b1;
      if (o_ddr_axi_wvalid && i_ddr_axi_wready) w_sent_q <= 1'b1;
      if (aw_valid_q && aw_ddr_q && (aw_sent_q || i_ddr_axi_awready) &&
          (w_sent_q || (w_valid && i_ddr_axi_wready)))
        aw_valid_q <= 1'b0;
      if (local_fire && choose_read) begin
        // Promote the tail or replace a departing head. A direct transfer
        // from an empty queue consumes the incoming address on this edge.
        ar_head_q <= ar_tail_valid_q ? ar_tail_q : ar_in;
        ar_valid_q <= ar_tail_valid_q || (ar_valid_q && local_ar_push);
        ar_tail_valid_q <= 1'b0;
      end else if (local_ar_push) begin
        if (ar_valid_q) begin
          ar_tail_q <= ar_in;
          ar_tail_valid_q <= 1'b1;
        end else begin
          ar_head_q  <= ar_in;
          ar_valid_q <= 1'b1;
        end
      end
      if (local_fire) begin
        local_busy_q <= 1'b1;
        local_write_q <= !choose_read;
        local_id_q <= choose_read ? local_ar.id : local_aw_id;
        local_dword_q <= o_local_addr[OffsetBits-1:3];
        prefer_write_q <= choose_read;
        if (!choose_read) aw_valid_q <= 1'b0;
      end
      if (local_resp_fire) begin
        local_busy_q <= 1'b0;
        if (local_write_q) begin
          local_b_valid_q <= !(b_local && i_axi_bready);
          local_b_id_q <= local_id_q;
          local_b_status_q <= i_local_resp_status;
        end else begin
          local_r_valid_q <= !(r_local && i_axi_rready);
          local_r_id_q <= local_id_q;
          local_r_data_q <= i_local_resp_rdata << {local_dword_q, 6'b0};
          local_r_status_q <= i_local_resp_status;
        end
      end
    end
  end
  if (LOCAL_USER_ENABLE) begin : gen_local_user
    // Match the address bypass and slot exactly. AW can complete while a
    // read owns the local port, long before the matching W is accepted.
    logic [USER_BITS-1:0] aw_user_q;
    always_ff @(posedge i_clk) if (i_axi_awvalid && o_axi_awready) aw_user_q <= i_axi_awuser;
    assign o_local_user = choose_read ? '0 : aw_valid_q ? aw_user_q : i_axi_awuser;
  end else begin : gen_local_user_unused
    assign o_local_user = '0;
  end
endmodule
