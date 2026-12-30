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

`include "coherence_l2_index.svh"

// Tag decisions, row reads and masked updates have independent service ports.
// The data array is banked by way. With ULTRA, a lookup that asks for it
// (i_req_spec) reads every way of its set on the cycle of its acceptance,
// beside the tag read, and the response keeps (i_resp_keep) the hit way's row
// for the requester's token: the row arrives a fixed few cycles after the
// response, without a row read through the read port's arbiter.
module coherence_home_array #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned WAYS = 4,
    parameter int unsigned TOKEN_BITS = 4,
    parameter bit ULTRA = 1'b1,
    parameter int unsigned TAG_READ_LATENCY = ULTRA ? 3 : 1,
    parameter int unsigned DATA_READ_LATENCY = ULTRA ? 6 : 2,
    parameter int unsigned DATA_WRITE_LATENCY = ULTRA ? 2 : 1,
    parameter int unsigned SIM_FAST_MAINT = 0,
    // RVY: each row holds a capability tag for each 16-byte granule beside
    // its data. 0 builds no tag storage and leaves the tag ports unused.
    parameter bit RVY = 1'b0,
    localparam int unsigned Granules = LINE_BYTES / 16,
    localparam int unsigned OffsetBits = $clog2(LINE_BYTES),
    localparam int unsigned Sets = CACHE_BYTES / (LINE_BYTES * WAYS),
    localparam int unsigned SetBits = $clog2(Sets),
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned WaySelBits = $clog2(WAYS),
    localparam int unsigned RowBits = SetBits + WaySelBits
) (
    input logic i_clk,
    input logic i_rst,
    output logic o_init_done,
    input logic i_req_valid,
    output logic o_req_ready,
    input logic [ADDR_WIDTH-1:0] i_req_addr,
    input logic [TOKEN_BITS-1:0] i_req_token,
    // The request may read its set's ways in parallel with its tag read.
    input logic i_req_spec,
    output logic [ADDR_WIDTH-1:0] o_query_addr,
    output logic [TOKEN_BITS-1:0] o_query_token,
    input logic [WAYS-1:0] i_exclude,
    output logic o_resp_valid,
    input logic i_resp_ready,
    input logic i_resp_claim,
    output logic [TOKEN_BITS-1:0] o_resp_token,
    // The response token decoded one-hot, registered with o_resp_token.
    output logic [(1 << TOKEN_BITS)-1:0] o_resp_token_onehot,
    output logic o_resp_hit,
    output logic o_resp_available,
    // At least two ways of the set were not excluded at selection.
    output logic o_resp_two_available,
    output logic [WayBits-1:0] o_resp_way,
    output logic [ADDR_WIDTH-1:0] o_resp_addr,
    output logic [1:0] o_resp_state,
    // The selection's tag fields for every way, held from selection through
    // the response; o_resp_addr's tag is o_resp_tags[o_resp_way].
    output logic [WAYS-1:0][ADDR_WIDTH-SetBits-OffsetBits-1:0] o_resp_tags,
    // The response's parallel read is open before the output stage. Kept, its
    // row (the response's way) arrives on the read output with the response's
    // token.
    output logic o_resp_spec,
    // The response handshake keeps an open stage before the output stage for
    // o_resp_way. An open stage at the output has no successor and drops.
    input logic i_resp_keep,
    input logic i_read_valid,
    // i_read_valid before the consumer's stop qualification. It decides the
    // update side of row contention, which matters only while an update is
    // valid, and then equals i_read_valid.
    input logic i_read_offer,
    output logic o_read_ready,
    input logic [ADDR_WIDTH-1:0] i_read_addr,
    input logic [WayBits-1:0] i_read_way,
    input logic [TOKEN_BITS-1:0] i_read_token,
    output logic o_read_valid,
    output logic [TOKEN_BITS-1:0] o_read_token,
    // o_read_valid for each token, registered: one-hot with o_read_token
    // while o_read_valid is set, else zero.
    output logic [(1 << TOKEN_BITS)-1:0] o_read_valid_onehot,
    output logic [8*LINE_BYTES-1:0] o_read_data,
    // RVY: the tags of the row in o_read_data.
    output logic [Granules-1:0] o_read_ctag,
    input logic i_update_valid,
    output logic o_update_ready,
    input logic [ADDR_WIDTH-1:0] i_update_addr,
    input logic [WayBits-1:0] i_update_way,
    input logic i_update_tag,
    input logic [1:0] i_update_state,
    // Equals |i_update_mask whenever i_update_valid; the caller forms it ahead
    // of its own registers, so readiness does not reduce the mask.
    input logic i_update_has_data,
    input logic [LINE_BYTES-1:0] i_update_mask,
    input logic [8*LINE_BYTES-1:0] i_update_data,
    // RVY. A granule's tag is written with i_update_ctag exactly when the
    // update writes any of the granule's sixteen bytes, so a masked update
    // applies the clearing rule without reading the row and leaves the tags
    // of a sibling sector. An update that writes no byte leaves every tag.
    input logic [Granules-1:0] i_update_ctag = '0,
    input logic [TOKEN_BITS-1:0] i_update_token,
    output logic o_updated,
`ifdef COHERENCE_HOME_CONTROL
    input logic [(1<<TOKEN_BITS)-1:0] i_tag_owner,
    input logic [(1<<TOKEN_BITS)-1:0][ADDR_WIDTH-1:0] i_tag_address,
    input logic [(1<<TOKEN_BITS)-1:0] i_read_owner,
    input logic [(1<<TOKEN_BITS)-1:0] i_update_owner,
    // Selection and response cycles, when the query has held since the edge
    // before.
    output logic o_query_held,
`endif
    output logic [TOKEN_BITS-1:0] o_updated_token
);
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
`endif
  localparam int unsigned TagBits = ADDR_WIDTH - SetBits - OffsetBits;
  `FROST_COHERENCE_L2_INDEX(ADDR_WIDTH, OffsetBits, SetBits, $clog2(WAYS))
  // A victim's stored tag and hashed row recover its physical line address.
  function automatic logic [ADDR_WIDTH-1:0] line_address(
      input logic [TagBits-1:0] tag, input logic [SetBits-1:0] hashed_set);
    logic [ADDR_WIDTH-1:0] encoded;
    encoded = {tag, hashed_set, {OffsetBits{1'b0}}};
    line_address = {tag, l2_set(encoded), {OffsetBits{1'b0}}};
  endfunction
  localparam int unsigned TagEntryBits = TagBits + 2;
  localparam int unsigned PlruBits = WAYS > 1 ? WAYS - 1 : 1;
  localparam int unsigned CountBits = $clog2(TAG_READ_LATENCY + 2);
  localparam int unsigned TagSlots = TagEntryBits <= 9 ? 8 :
      TagEntryBits <= 18 ? 4 : TagEntryBits <= 36 ? 2 : 1;
  localparam int unsigned TagGroupBits = ULTRA && TagSlots > WAYS ? $clog2(TagSlots / WAYS) : 0;
  typedef enum logic [2:0] {
    Init,
    InitDrain,
    Idle,
    Tags,
    Select,
    Reply
  } phase_t;
  phase_t phase_q;
  logic [CountBits-1:0] count_q;
  logic [SetBits-1:0] init_set_q, set_q;
  logic [TagBits-1:0] tag_q;
  logic [TOKEN_BITS-1:0] token_q;
  logic [(1 << TOKEN_BITS)-1:0] token_onehot_q;
  logic [PlruBits-1:0] plru_read, plru_q;
  logic plru_we;
  logic [WAYS-1:0] tag_we;
  logic [SetBits-1:0] tag_raddr, tag_waddr;
  logic [TagEntryBits-1:0] tag_wdata;
  logic [TagEntryBits-1:0] tag_rdata[WAYS], tags_q[WAYS];
  // With ULTRA the tag RAM's output is a fabric register that holds a read
  // until the next lookup's data, so the selection reads it on the last
  // tag-read cycle and the response follows on the next: no Select cycle.
  // A block-RAM tag read follows its address and is copied to tags_q.
  // SRAM macros (FROST_SRAM_MACROS) keep the Select cycle.
`ifdef FROST_SRAM_MACROS
  localparam bit FoldSelect = 1'b0;
`else
  localparam bit FoldSelect = ULTRA;
`endif
  logic [TagEntryBits-1:0] select_tags[WAYS];
  // The selection cycle: the response's fields register on its edge.
  logic selecting;
`ifdef SYNTHESIS
  localparam int unsigned SimFastInit = 0;
  wire init_bulk_clear = 1'b0;
`else
  localparam int unsigned SimFastInit = SIM_FAST_MAINT;
  // Only an observed reset permits the simulation bulk clear.
  wire init_bulk_clear = SimFastInit != 0 && sim_reset_seen_q && !i_rst && phase_q == Init;
  // The data RAM's write pipeline survives reset. Its last write must drain
  // before cleared hazard tracking can admit another row access.
  wire sim_init_drained;
  if (SimFastInit != 0 && DATA_WRITE_LATENCY > 2) begin : gen_sim_init_drain
    localparam int unsigned DrainBits = $clog2(DATA_WRITE_LATENCY);
    logic [DrainBits-1:0] drain_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) drain_q <= DrainBits'(DATA_WRITE_LATENCY - 1);
      else if (phase_q == InitDrain && drain_q > 1) drain_q <= drain_q - 1'b1;
    end
    assign sim_init_drained = drain_q <= 1;
  end else begin : gen_sim_init_no_drain
    assign sim_init_drained = 1'b1;
  end
`endif
  logic hit;
  logic [WayBits-1:0] selected;
  logic request_fire, read_fire, update_fire;
  logic tag_set_match, tag_hazard, read_hazard, write_hazard;
  logic read_turn_q, row_contended;
`ifdef HOME_CAPTURE_LOCAL_PROOF
  logic [8*LINE_BYTES-1:0] f_capture_read_source;
`endif
  logic [RowBits-1:0] read_row, write_row;
  logic [SetBits-1:0] read_set, write_set;
  // The read pipeline. A stage holds its row as a set and a way; an open
  // stage is a parallel read of every way of its set, not yet resolved to
  // one way by its lookup's response.
  logic [DATA_READ_LATENCY:0] read_valid_q, read_open_q;
  logic [TOKEN_BITS-1:0] read_token_q[DATA_READ_LATENCY+1];
  // The token of the stage before the output as a one-hot register, and
  // o_read_valid per token registered beside o_read_valid from it, so a
  // reader of one token's data valid reads one flop rather than a token
  // comparison.
  logic [(1 << TOKEN_BITS)-1:0] read_token_onehot_q, read_valid_onehot_q;
  logic [SetBits-1:0] read_set_q[DATA_READ_LATENCY+1];
  logic [WayBits-1:0] read_way_q[DATA_READ_LATENCY+1];
  // Parallel reads, with UltraRAM on the FPGA. The first response cycle meets
  // the open stage at index TAG_READ_LATENCY, which must leave a cycle to
  // register the bank selection before the stage loads o_read_data. With
  // SRAM macros (FROST_SRAM_MACROS) the array keeps one bank and reads only
  // the hit way, a quarter of the read energy.
`ifdef FROST_SRAM_MACROS
  localparam bit SramMacros = 1'b1;
`else
  localparam bit SramMacros = 1'b0;
`endif
  localparam bit SpecRead = ULTRA && !SramMacros && TAG_READ_LATENCY + 2 <= DATA_READ_LATENCY;
  logic spec_cycle, spec_hazard, spec_fire, resolve;
  logic [DATA_WRITE_LATENCY:0] write_valid_q, write_data_q;
  logic [TOKEN_BITS-1:0] write_token_q[DATA_WRITE_LATENCY+1];
  logic [RowBits-1:0] write_row_q[DATA_WRITE_LATENCY+1];

  function automatic logic [WayBits-1:0] victim(input logic [PlruBits-1:0] state,
                                                input logic [WAYS-1:0] eligible);
    int node, base, span;
    logic left_ok, right_ok, right;
    node = 1;
    base = 0;
    span = WAYS;
    for (int level = 0; level < int'(WaySelBits); level++) begin
      span = span / 2;
      left_ok = 1'b0;
      right_ok = 1'b0;
      for (int way = 0; way < WAYS; way++) begin
        if (way >= base && way < base + span) left_ok |= eligible[way];
        if (way >= base + span && way < base + 2 * span) right_ok |= eligible[way];
      end
      right = right_ok && (!left_ok || state[node-1]);
      node  = 2 * node + int'(right);
      if (right) base = base + span;
    end
    victim = WayBits'(base);
  endfunction

  function automatic logic [PlruBits-1:0] touch(input logic [PlruBits-1:0] state,
                                                input logic [WayBits-1:0] way);
    logic [PlruBits-1:0] value;
    int node;
    value = state;
    node  = 1;
    for (int level = WaySelBits - 1; level >= 0; level--) begin
      value[node-1] = !way[level];
      node = 2 * node + int'(way[level]);
    end
    touch = value;
  endfunction


  assign o_init_done = phase_q != Init && phase_q != InitDrain;
  assign o_query_addr = line_address(tag_q, set_q);
  assign o_query_token = token_q;
  assign tag_raddr = l2_set(i_req_addr);
  assign tag_waddr = phase_q == Init ? init_set_q : l2_set(i_update_addr);
  assign tag_wdata = phase_q == Init ? '0 :
      {i_update_state, i_update_addr[ADDR_WIDTH-1:OffsetBits+SetBits]};
  assign tag_set_match = (set_q >> TagGroupBits) == (tag_waddr >> TagGroupBits);
  assign tag_hazard = (phase_q == Tags || phase_q == Select || phase_q == Reply) && tag_set_match;
  assign row_contended = i_read_valid && i_update_valid && i_update_has_data &&
      read_row == write_row;
  wire update_contended = i_read_offer && i_update_has_data && read_row == write_row;
  assign o_update_ready = o_init_done && !write_hazard &&
      !(update_contended && read_turn_q) &&
      !(i_update_tag && tag_hazard);
  assign update_fire = i_update_valid && o_update_ready;
  // A claim reaches readiness through the last term only: the other terms
  // and the same-set comparison form beside the consumer's decision.
  (* keep = "true" *) logic req_ready_unclaimed, req_claim_conflict;
  assign req_ready_unclaimed = (phase_q == Idle || (phase_q == Reply && i_resp_ready)) &&
      !(i_update_valid && i_update_tag &&
        (tag_waddr >> TagGroupBits) == (tag_raddr >> TagGroupBits));
  assign req_claim_conflict = phase_q == Reply && set_q == tag_raddr;
  assign o_req_ready = req_ready_unclaimed && !(i_resp_claim && req_claim_conflict);
  assign request_fire = i_req_valid && o_req_ready;
  assign o_resp_valid = phase_q == Reply;
  for (genvar way = 0; way < WAYS; way++) begin : gen_resp_tags
    assign o_resp_tags[way] = select_tags[way][TagBits-1:0];
  end
  assign o_resp_token = token_q;
  assign o_resp_token_onehot = token_onehot_q;
  assign o_resp_spec = |(read_valid_q[DATA_READ_LATENCY-1:0] & read_open_q[DATA_READ_LATENCY-1:0]);
`ifndef SYNTHESIS
  // Reset and every request capture write both, so they agree after reset.
`ifdef FORMAL
  wire token_reset_seen = !i_rst;
`else
  logic token_reset_seen = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) token_reset_seen <= 1'b1;
`endif
  always_comb if (token_reset_seen) assert (token_onehot_q == (1 << TOKEN_BITS)'(1) << token_q);
  // A valid stage before the output carries its token's one-hot (both load
  // on every edge outside reset), so each token's registered data valid is
  // o_read_valid for that token.
  always_comb
    if (token_reset_seen) begin
      if (read_valid_q[DATA_READ_LATENCY-1])
        assert (read_token_onehot_q ==
            (1 << TOKEN_BITS)'(1) << read_token_q[DATA_READ_LATENCY-1]);
      assert (o_read_valid_onehot ==
          (o_read_valid ? (1 << TOKEN_BITS)'(1) << o_read_token : '0));
    end
`endif
  // The replacement and tag RAMs have no reset.
  assign plru_we = !i_rst && (phase_q == Init || (o_resp_valid && i_resp_ready && i_resp_claim));
  sdp_block_ram #(
      .ADDR_WIDTH(SetBits),
      .DATA_WIDTH(PlruBits),
      .SUPPORT_BULK_CLEAR(SimFastInit)
  ) replacement (
      .i_clk,
      .i_write_enable(plru_we),
      .i_bulk_clear(init_bulk_clear),
      .i_write_address(phase_q == Init ? init_set_q : set_q),
      .i_read_address(tag_raddr),
      .i_write_data(phase_q == Init ? PlruBits'(0) : touch(plru_q, o_resp_way)),
      .o_read_data(plru_read)
  );
  for (genvar way = 0; way < WAYS; way++) begin : gen_tag_en
    // The tag RAM has no reset.
    assign tag_we[way] = !i_rst && (phase_q == Init ||
        (update_fire && i_update_tag && i_update_way == WayBits'(way)));
  end
  if (ULTRA) begin : gen_tag_ultra
    logic [WAYS*TagEntryBits-1:0] row;
    sdp_packed_tag_uram #(
        .ADDR_WIDTH(RowBits),
        .DATA_WIDTH(TagEntryBits),
        .READ_LATENCY(TAG_READ_LATENCY),
        .READ_WORDS(WAYS),
        .SUPPORT_BULK_CLEAR(SimFastInit)
    ) tags (
        .i_clk,
        .i_write_enable(|tag_we),
        .i_bulk_clear(init_bulk_clear),
        .i_write_address(RowBits'(tag_waddr) << WaySelBits),
        .i_write_word_mask(tag_we),
        .i_write_data(tag_wdata),
        .i_read_enable(request_fire),
        .i_read_address(RowBits'(tag_raddr) << WaySelBits),
        .o_read_data(row)
    );
    for (genvar way = 0; way < WAYS; way++) begin : gen_unpack
      assign tag_rdata[way] = row[way*TagEntryBits+:TagEntryBits];
    end
  end else begin : gen_tag_block
    for (genvar way = 0; way < WAYS; way++) begin : gen_way
      sdp_block_ram #(
          .ADDR_WIDTH(SetBits),
          .DATA_WIDTH(TagEntryBits),
          .SUPPORT_BULK_CLEAR(SimFastInit)
      ) tags (
          .i_clk,
          .i_write_enable(tag_we[way]),
          .i_bulk_clear(init_bulk_clear),
          .i_write_address(tag_waddr),
          .i_read_address(tag_raddr),
          .i_write_data(tag_wdata),
          .o_read_data(tag_rdata[way])
      );
    end
  end

  assign read_set = l2_set(i_read_addr);
  assign write_set = l2_set(i_update_addr);
  assign read_row = (RowBits'(i_read_way) << SetBits) | RowBits'(read_set);
  assign write_row = (RowBits'(i_update_way) << SetBits) | RowBits'(write_set);
  // The parallel read takes the acceptance cycle of a lookup that asks for it,
  // when no data write to its set is in the write pipeline or on offer: a
  // waiting write goes first, and no bank row is read and written on one edge.
  assign spec_cycle = SpecRead && request_fire && i_req_spec;
  always_comb begin
    spec_hazard = i_update_valid && i_update_has_data && write_set == tag_raddr;
    for (int stage = 0; stage <= DATA_WRITE_LATENCY; stage++)
    if (write_valid_q[stage] && write_data_q[stage] &&
        write_row_q[stage][SetBits-1:0] == tag_raddr)
      spec_hazard = 1'b1;
  end
  assign spec_fire = spec_cycle && !spec_hazard;
  // The lookup's response resolves its open stage on the response handshake.
  assign resolve = phase_q == Reply && i_resp_ready;
  always_comb begin
    write_hazard = 1'b0;
    read_hazard  = 1'b0;
    // An open read reserves every way until its tag decision. A row
    // read with a registered RAM input samples its bytes in stage zero.
    // After sampling, even a write to its sibling sector cannot change
    // the row in the output pipeline.
    for (int stage = 0; stage <= DATA_READ_LATENCY; stage++)
    if (read_valid_q[stage] && read_set_q[stage] == write_set &&
        (read_open_q[stage] || (ULTRA && stage == 0 && read_way_q[stage] == i_update_way)) &&
        i_update_has_data)
      write_hazard = 1'b1;
    for (int stage = 0; stage <= DATA_WRITE_LATENCY; stage++) begin
      if (write_valid_q[stage] && write_data_q[stage]) begin
        if (write_row_q[stage] == write_row && i_update_has_data) write_hazard = 1'b1;
        if (write_row_q[stage] == read_row) read_hazard = 1'b1;
      end
    end
  end
  // Factor row-read hazards ahead of the parallel-read hold so o_read_ready
  // combines read_ready_no_spec with the request and claim terms in one kept
  // six-input node when SpecRead is active.
  (* keep = "true" *) logic read_ready_no_spec, read_ready_node;
  assign read_ready_no_spec = o_init_done && !read_hazard && !(row_contended && !read_turn_q);
  assign read_ready_node = read_ready_no_spec &&
      !(SpecRead && i_req_valid && i_req_spec && req_ready_unclaimed &&
        !(i_resp_claim && req_claim_conflict));
  assign o_read_ready = read_ready_node;
  assign read_fire = i_read_valid && o_read_ready;
  assign o_read_token = read_token_q[DATA_READ_LATENCY];
  assign o_read_valid_onehot = read_valid_onehot_q;
  assign o_updated = write_valid_q[DATA_WRITE_LATENCY];
  assign o_updated_token = write_token_q[DATA_WRITE_LATENCY];
  // A data row is the line and, with RVY, one byte for each granule above
  // it, whose bit 0 is the granule's tag and whose byte enable is the OR of
  // the granule's data byte enables.
  localparam int unsigned BankBytes = LINE_BYTES + (RVY ? Granules : 0);
  logic [8*BankBytes-1:0] bank_wdata;
  logic [BankBytes-1:0] bank_wmask;
  if (RVY) begin : gen_ctag_write
    logic [Granules-1:0] touched, unused_merged;
    cache_tag_merge #(
        .LINE_BYTES(LINE_BYTES)
    ) ctag_enable (
        .i_old('0),
        .i_wtag(i_update_ctag),
        .i_wstrb(i_update_mask),
        .o_touched(touched),
        .o_merged(unused_merged)
    );
    assign bank_wdata[8*LINE_BYTES-1:0] = i_update_data;
    assign bank_wmask = {touched, i_update_mask};
    for (genvar granule = 0; granule < Granules; granule++) begin : gen_granule
      assign bank_wdata[8*(LINE_BYTES+granule)+:8] = {7'b0, i_update_ctag[granule]};
    end
  end else begin : gen_no_ctag_write
    assign bank_wdata = i_update_data;
    assign bank_wmask = i_update_mask;
    assign o_read_ctag = '0;
  end
  if (SpecRead) begin : gen_banked
    // One bank per way, each a set deep. A row read reads its way's bank; a
    // parallel read reads every bank at its set, and no row read shares its
    // cycle, so the read address selects on a register.
    logic [8*BankBytes-1:0] bank_rdata[WAYS];
    // The bank that the stage loading o_read_data next reads, one-hot.
    logic [WAYS-1:0] load_ways_q;
    logic [WayBits-1:0] load_way_next;
    for (genvar way = 0; way < WAYS; way++) begin : gen_bank
      sdp_ram_byte_en #(
          .DATA_WIDTH(8 * BankBytes),
          .ADDR_WIDTH(SetBits),
          .READ_LATENCY(DATA_READ_LATENCY),
          .WRITE_LATENCY(DATA_WRITE_LATENCY),
          .MEMORY_PRIMITIVE("ultra"),
          .REGISTER_READ_INPUT(1'b1),
          .REGISTER_READ_OUTPUT(1'b1)
      ) data_bank (
`ifndef SYNTHESIS
`ifndef FORMAL
          .i_check_enable(sim_reset_seen_q && !i_rst),
`endif
`endif
          .i_clk,
          .i_waddr(write_set),
          .i_wdata(bank_wdata),
          .i_wbyte_en(bank_wmask & {BankBytes{update_fire && i_update_way == WayBits'(way)}}),
          .i_re(spec_fire || (read_fire && i_read_way == WayBits'(way))),
          .i_raddr(spec_cycle ? tag_raddr : read_set),
          .o_rdata(bank_rdata[way])
      );
    end
    // The bank of the stage that loads o_read_data next. An open stage takes
    // its response's way in the response cycle.
    assign load_way_next = read_open_q[DATA_READ_LATENCY-2] && phase_q == Reply ? o_resp_way :
        read_way_q[DATA_READ_LATENCY-2];
    logic [8*LINE_BYTES-1:0] load_data;
    always_comb begin
      load_data = '0;
      for (int way = 0; way < WAYS; way++)
      load_data |= {8 * LINE_BYTES{load_ways_q[way]}} & bank_rdata[way][8*LINE_BYTES-1:0];
    end
    if (RVY) begin : gen_ctag_read
      // The tags select and register with the row they belong to.
      logic [Granules-1:0] load_ctag;
      // Loop indices in the named block (no unnamed scope): the build without
      // RVY keeps its scope numbering.
      always_comb begin : load_ctag_select
        int way, granule;
        load_ctag = '0;
        for (way = 0; way < WAYS; way++)
        for (granule = 0; granule < Granules; granule++)
        load_ctag[granule] |= load_ways_q[way] & bank_rdata[way][8*(LINE_BYTES+granule)];
      end
      always_ff @(posedge i_clk) if (read_valid_q[DATA_READ_LATENCY-1]) o_read_ctag <= load_ctag;
    end
`ifdef HOME_CAPTURE_LOCAL_PROOF
    // At the capture edge, the stage carries its resolved way or takes the
    // way from Reply on that edge. Index the bank directly.
    wire [WayBits-1:0] f_capture_bank = read_open_q[DATA_READ_LATENCY-1] ? o_resp_way :
        read_way_q[DATA_READ_LATENCY-1];
    assign f_capture_read_source = int'(f_capture_bank) < WAYS ?
        bank_rdata[f_capture_bank][8*LINE_BYTES-1:0] : '0;
`endif
    always_ff @(posedge i_clk) begin
      for (int way = 0; way < WAYS; way++) load_ways_q[way] <= load_way_next == WayBits'(way);
      if (read_valid_q[DATA_READ_LATENCY-1]) o_read_data <= load_data;
    end
  end else begin : gen_single
    // One array of {way, set} rows, read one row at a time.
    logic [8*BankBytes-1:0] data_rdata;
    sdp_ram_byte_en #(
        .DATA_WIDTH(8 * BankBytes),
        .ADDR_WIDTH(RowBits),
        .READ_LATENCY(DATA_READ_LATENCY),
        .WRITE_LATENCY(DATA_WRITE_LATENCY),
        .MEMORY_PRIMITIVE(ULTRA ? "ultra" : "block"),
        .REGISTER_READ_INPUT(ULTRA),
        .REGISTER_READ_OUTPUT(ULTRA)
    ) data_array (
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_check_enable(sim_reset_seen_q && !i_rst),
`endif
`endif
        .i_clk,
        .i_waddr(write_row),
        .i_wdata(bank_wdata),
        .i_wbyte_en(bank_wmask & {BankBytes{update_fire}}),
        .i_re(read_fire),
        .i_raddr(read_row),
        .o_rdata(data_rdata)
    );
    always_ff @(posedge i_clk)
      if (read_valid_q[DATA_READ_LATENCY-1]) o_read_data <= data_rdata[8*LINE_BYTES-1:0];
    if (RVY) begin : gen_ctag_read
      // The loop index is in the named block (no unnamed scope): the build
      // without RVY keeps its scope numbering.
      always_ff @(posedge i_clk) begin : read_ctag_capture
        int granule;
        if (read_valid_q[DATA_READ_LATENCY-1]) begin
          for (granule = 0; granule < Granules; granule++)
          o_read_ctag[granule] <= data_rdata[8*(LINE_BYTES+granule)];
        end
      end
    end
`ifdef HOME_CAPTURE_LOCAL_PROOF
    assign f_capture_read_source = data_rdata[8*LINE_BYTES-1:0];
`endif
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      read_valid_q  <= '0;
      read_open_q   <= '0;
      o_read_valid  <= 1'b0;
      read_valid_onehot_q <= '0;
      write_valid_q <= '0;
      write_data_q  <= '0;
      read_turn_q   <= 1'b0;
    end else begin
      if (read_fire || (update_fire && i_update_has_data)) read_turn_q <= !read_fire;
      read_valid_q[0] <= read_fire || spec_fire;
      read_open_q[0]  <= spec_fire;
      read_token_q[0] <= spec_cycle ? i_req_token : i_read_token;
      read_set_q[0]   <= spec_cycle ? tag_raddr : read_set;
      read_way_q[0]   <= i_read_way;
      // Capture validity with the returned word. An open read returns
      // only if its response keeps the way by this edge.
      o_read_valid <= read_valid_q[DATA_READ_LATENCY-1] &&
          (!read_open_q[DATA_READ_LATENCY-1] || (resolve && i_resp_keep));
      read_valid_onehot_q <= read_token_onehot_q & {(1 << TOKEN_BITS){
          read_valid_q[DATA_READ_LATENCY-1] &&
          (!read_open_q[DATA_READ_LATENCY-1] || (resolve && i_resp_keep))}};
      read_token_onehot_q <= (1 << TOKEN_BITS)'(1) << (DATA_READ_LATENCY >= 2 ?
          read_token_q[DATA_READ_LATENCY >= 2 ? DATA_READ_LATENCY-2 : 0] :
          (spec_cycle ? i_req_token : i_read_token));
      // The response keeps its open stage for its way or drops it.
      for (int stage = 1; stage <= DATA_READ_LATENCY; stage++) begin
        read_valid_q[stage] <= read_valid_q[stage-1] &&
            !(read_open_q[stage-1] && resolve && !i_resp_keep);
        read_open_q[stage] <= read_open_q[stage-1] && !resolve;
        read_token_q[stage] <= read_token_q[stage-1];
        read_set_q[stage] <= read_set_q[stage-1];
        read_way_q[stage] <= read_open_q[stage-1] && resolve ? o_resp_way : read_way_q[stage-1];
      end
      write_valid_q[0] <= update_fire;
      write_data_q[0]  <= i_update_has_data;
      write_token_q[0] <= i_update_token;
      write_row_q[0]   <= write_row;
      for (int stage = 1; stage <= DATA_WRITE_LATENCY; stage++) begin
        write_valid_q[stage] <= write_valid_q[stage-1];
        write_data_q[stage]  <= write_data_q[stage-1];
        write_token_q[stage] <= write_token_q[stage-1];
        write_row_q[stage]   <= write_row_q[stage-1];
      end
    end
  end

  for (genvar way = 0; way < WAYS; way++) begin : gen_select_tags
    assign select_tags[way] = FoldSelect ? tag_rdata[way] : tags_q[way];
  end
  assign selecting = FoldSelect ? phase_q == Tags && count_q == 1 : phase_q == Select;
  always_comb begin
    selected = victim(plru_q, ~i_exclude);
    hit = 1'b0;
    for (int way = WAYS - 1; way >= 0; way--)
    if (select_tags[way][TagBits+:2] == 0 && !i_exclude[way]) selected = WayBits'(way);
    for (int way = 0; way < WAYS; way++) begin
      if (select_tags[way][TagBits+:2] != 0 && select_tags[way][TagBits-1:0] == tag_q) begin
        hit = 1'b1;
        selected = WayBits'(way);
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      phase_q <= Init;
      init_set_q <= '0;
      set_q <= '0;
      tag_q <= '0;
      token_q <= '0;
      token_onehot_q <= (1 << TOKEN_BITS)'(1);
      count_q <= '0;
      plru_q <= '0;
      o_resp_hit <= 1'b0;
      o_resp_available <= 1'b0;
      o_resp_two_available <= 1'b0;
    end else begin
      case (phase_q)
        Init: begin
          init_set_q <= init_set_q + 1'b1;
          if (&init_set_q || init_bulk_clear) phase_q <= InitDrain;
        end
        InitDrain: begin
`ifndef SYNTHESIS
          if (sim_init_drained || !sim_reset_seen_q)
`endif
            phase_q <= Idle;
        end
        Tags: begin
          if (count_q == CountBits'(TAG_READ_LATENCY)) plru_q <= plru_read;
          count_q <= count_q - 1'b1;
          if (count_q == 1) begin
            for (int way = 0; way < WAYS; way++) tags_q[way] <= tag_rdata[way];
            phase_q <= FoldSelect ? Reply : Select;
          end
        end
        Select: phase_q <= Reply;
        Reply: if (i_resp_ready) phase_q <= Idle;
        default: begin
        end
      endcase
      if (selecting) begin
        o_resp_hit <= hit;
        o_resp_available <= hit || !(&i_exclude);
        o_resp_two_available <= $countones(~i_exclude) >= 2;
      end
      if (request_fire) begin
        set_q <= l2_set(i_req_addr);
        tag_q <= i_req_addr[ADDR_WIDTH-1:OffsetBits+SetBits];
        token_q <= i_req_token;
        token_onehot_q <= (1 << TOKEN_BITS)'(1) << i_req_token;
        count_q <= CountBits'(TAG_READ_LATENCY);
        phase_q <= Tags;
      end
    end
  end
  // Response payloads load on the selection edge without reset. Reply
  // qualifies their consumers after either folded or separate selection.
  always_ff @(posedge i_clk) begin
    if (selecting) begin
      o_resp_way <= selected;
      o_resp_addr <= line_address(select_tags[selected][TagBits-1:0], set_q);
      o_resp_state <= select_tags[selected][TagBits+:2];
    end
  end
  if (ADDR_WIDTH < 32 || ADDR_WIDTH > 56 || (LINE_BYTES != 32 && LINE_BYTES != 64) ||
      Sets < 2 || (Sets & (Sets - 1)) != 0 || (WAYS != 1 && WAYS != 4) ||
      CACHE_BYTES != Sets * WAYS * LINE_BYTES || TOKEN_BITS < 1 ||
      DATA_READ_LATENCY < 2 || DATA_WRITE_LATENCY < 1 || TAG_READ_LATENCY < 1 ||
      (!ULTRA && TAG_READ_LATENCY != 1) || (ULTRA && TAG_READ_LATENCY < 2)) begin : gen_invalid
    initial $fatal(1, "coherence_home_array: invalid parameters");
  end
`ifndef SYNTHESIS
  logic resp_stalled_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) resp_stalled_q <= 1'b0;
    else resp_stalled_q <= o_resp_valid && !i_resp_ready;
    if (sim_reset_seen_q && !i_rst) begin
      // The held tag register still holds the selection's tags in the response.
      if (FoldSelect && phase_q == Reply)
        for (int way = 0; way < WAYS; way++) assert (tag_rdata[way] == tags_q[way]);
      if (read_fire) assert (int'(i_read_way) < WAYS);
      if (update_fire) assert (int'(i_update_way) < WAYS);
      if (o_resp_valid && i_resp_ready && i_resp_claim) assert (o_resp_available);
      if (o_resp_valid)
        assert (o_resp_addr == line_address(o_resp_tags[o_resp_way], set_q));
      assert (!(read_fire && update_fire && |i_update_mask && read_row == write_row));
      if (update_fire && i_update_tag) assert (!tag_hazard);
      if (i_update_valid) assert (i_read_offer == i_read_valid);
      // A parallel read shares its cycle with no row read and no data write
      // of its set, and it is the only open stage.
      if (spec_cycle) assert (!read_fire);
      if (spec_fire) assert (!(update_fire && i_update_has_data && write_set == tag_raddr));
      assert ($countones(read_open_q) <= 1);
      assert ((read_open_q & ~read_valid_q) == '0);
      // The first Reply meets the open read before its output stage, and
      // o_resp_spec excludes the output stage.
      p_final_open_after_stall : assert (!read_open_q[DATA_READ_LATENCY] || resp_stalled_q);
      p_resp_spec_excludes_final : assert (!(o_resp_spec && read_open_q[DATA_READ_LATENCY]));
`ifdef COHERENCE_HOME_CONTROL
      // The home drives ready with run. Once Reply stalls, the home stays
      // stopped until reset clears the read pipeline.
      p_keep_before_final : assert (!(resolve && i_resp_keep && read_open_q[DATA_READ_LATENCY]));
`endif
    end
  end
`endif
`ifdef COHERENCE_HOME_CONTROL
  assign o_query_held = !i_rst && (selecting || phase_q == Reply);
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      assert (phase_q <= Reply);
      if (phase_q == Reply && !o_resp_hit && o_resp_available) assert (!i_exclude[o_resp_way]);
      if (FoldSelect) assert (phase_q != Select);
      if (phase_q == Reply && o_resp_two_available) assert (o_resp_available);
      if (phase_q == Tags || phase_q == Select || phase_q == Reply) begin
        assert (i_tag_owner[token_q]);
        assert ((o_query_addr >> OffsetBits) == (i_tag_address[token_q] >> OffsetBits));
      end
      // The lookup in service has the only tag owner.
      for (int token = 0; token < (1 << TOKEN_BITS); token++)
      if (i_tag_owner[token])
        assert ((phase_q == Tags || phase_q == Select || phase_q == Reply) &&
            int'(token_q) == token);
      if (request_fire) assert (!i_tag_owner[i_req_token]);
      if (read_fire) assert (!i_read_owner[i_read_token]);
      if (update_fire) assert (!i_update_owner[i_update_token]);
      // A resolved stage belongs to its token's read owner. An open stage
      // is the lookup in service's parallel read, at the index its tag-read
      // cycles give (later only while the response waits).
      p_control_read_valid : assert (o_read_valid == (read_valid_q[DATA_READ_LATENCY] &&
          !read_open_q[DATA_READ_LATENCY]));
      assert ($countones(read_open_q) <= 1);
      assert ((read_open_q & ~read_valid_q) == '0);
      if (!SpecRead) assert (read_open_q == '0);
      for (int stage = 0; stage <= DATA_READ_LATENCY; stage++) begin
        if (read_valid_q[stage] && !read_open_q[stage]) assert (i_read_owner[read_token_q[stage]]);
        if (read_open_q[stage]) begin
          assert (read_token_q[stage] == token_q && read_set_q[stage] == set_q);
          assert ((phase_q == Tags && count_q != '0 && int'(count_q) <= TAG_READ_LATENCY &&
                   stage == TAG_READ_LATENCY - int'(count_q)) ||
              (phase_q == Select && stage == TAG_READ_LATENCY) ||
              (phase_q == Reply && stage >= TAG_READ_LATENCY));
        end
        if (read_valid_q[stage])
          for (int other = stage + 1; other <= DATA_READ_LATENCY; other++)
          if (read_valid_q[other]) assert (read_token_q[stage] != read_token_q[other]);
      end
      for (int stage = 0; stage <= DATA_WRITE_LATENCY; stage++) begin
        if (write_valid_q[stage]) begin
          assert (i_update_owner[write_token_q[stage]]);
          for (int other = stage + 1; other <= DATA_WRITE_LATENCY; other++)
          if (write_valid_q[other]) assert (write_token_q[stage] != write_token_q[other]);
        end
      end
    end
  end
`else
`ifdef FORMAL
  logic f_past_valid = 1'b0;
  (* anyconst *) logic [RowBits-1:0] f_row;
`ifdef COHERENCE_ARRAY_BYTE
  wire [OffsetBits-1:0] f_byte = OffsetBits'(`COHERENCE_ARRAY_BYTE);
`else
  (* anyconst *) logic [OffsetBits-1:0] f_byte;
`endif
  logic f_known_q = 1'b0;
  logic [7:0] f_value_q;
  logic [DATA_READ_LATENCY:0] f_check_q, f_open_q;
  logic [7:0] f_expected_q[DATA_READ_LATENCY+1];
  // f_row's set and way: a parallel read of the set checks f_row's byte if
  // its response keeps f_row's way.
  wire [SetBits-1:0] f_set = f_row[SetBits-1:0];
  wire [WayBits-1:0] f_way = WayBits'(f_row >> SetBits);
  localparam int unsigned ServiceBound = DATA_READ_LATENCY + DATA_WRITE_LATENCY + 5;
  logic [$clog2(ServiceBound+1)-1:0] f_read_wait_q, f_write_wait_q;
  localparam int unsigned TagServiceBound = TAG_READ_LATENCY + 4;
  logic [$clog2(TagServiceBound+1)-1:0] f_tag_wait_q;
  // RVY. The watched byte's granule of the watched row holds the tag of the
  // last update that wrote any byte of the granule: an update of a sibling
  // sector or of the tag entry alone leaves it. A row read and a kept
  // parallel read return that tag with the row. F_CTAG_MUTANT turns the
  // check into a cover of its violation, for a task that replaces the merge
  // primitive with a broken one.
  if (RVY) begin : gen_f_ctag
    wire [OffsetBits-5:0] f_granule = f_byte[OffsetBits-1:4];
    logic f_ctag_known_q = 1'b0;
    logic f_ctag_value_q, f_sibling_q;
    logic [DATA_READ_LATENCY:0] f_ctag_check_q;
    logic [DATA_READ_LATENCY:0] f_ctag_expected_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        f_ctag_known_q <= 1'b0;
        f_ctag_check_q <= '0;
        f_sibling_q <= 1'b0;
      end else begin
        if (update_fire && write_row == f_row && |i_update_mask[16*f_granule+:16]) begin
          f_ctag_known_q <= 1'b1;
          f_ctag_value_q <= i_update_ctag[f_granule];
          f_sibling_q <= 1'b0;
        end else if (update_fire && write_row == f_row && |i_update_mask && f_ctag_known_q) begin
          f_sibling_q <= 1'b1;
        end
        f_ctag_check_q[0] <= f_ctag_known_q &&
            ((read_fire && read_row == f_row) || (spec_fire && tag_raddr == f_set));
        f_ctag_expected_q[0] <= f_ctag_value_q;
        for (int stage = 1; stage <= DATA_READ_LATENCY; stage++) begin
          f_ctag_check_q[stage] <= f_ctag_check_q[stage-1] && !(f_open_q[stage-1] && resolve &&
              !(i_resp_keep && o_resp_way == f_way));
          f_ctag_expected_q[stage] <= f_ctag_expected_q[stage-1];
        end
        if (f_ctag_check_q[DATA_READ_LATENCY] && !f_open_q[DATA_READ_LATENCY]) begin
`ifdef F_CTAG_MUTANT
          p_ctag_value :
          cover (o_read_ctag[f_granule] != f_ctag_expected_q[DATA_READ_LATENCY]);
`else
          p_ctag_value :
          assert (o_read_ctag[f_granule] == f_ctag_expected_q[DATA_READ_LATENCY]);
`endif
          c_ctag_set : cover (o_read_ctag[f_granule]);
          c_ctag_sibling_stable : cover (f_sibling_q && f_ctag_expected_q[DATA_READ_LATENCY]);
        end
      end
    end
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_read_valid) assume (int'(i_read_way) < WAYS);
    if (i_update_valid) assume (int'(i_update_way) < WAYS);
    if (i_update_valid) assume (i_read_offer == i_read_valid);
    if (i_update_valid) assume (i_update_has_data == |i_update_mask);
    if (o_resp_valid && i_resp_ready && i_resp_claim) assume (o_resp_available);
    if (i_rst) begin
      f_known_q <= 1'b0;
      f_check_q <= '0;
      f_open_q  <= '0;
    end else begin
      if (update_fire && write_row == f_row && i_update_mask[f_byte]) begin
        f_known_q <= 1'b1;
        f_value_q <= i_update_data[8*f_byte+:8];
      end
      f_check_q[0] <= f_known_q &&
          ((read_fire && read_row == f_row) || (spec_fire && tag_raddr == f_set));
      f_open_q[0] <= spec_fire;
      f_expected_q[0] <= f_value_q;
      for (int stage = 1; stage <= DATA_READ_LATENCY; stage++) begin
        f_check_q[stage] <= f_check_q[stage-1] && !(f_open_q[stage-1] && resolve &&
            !(i_resp_keep && o_resp_way == f_way));
        f_open_q[stage] <= f_open_q[stage-1] && !resolve;
        f_expected_q[stage] <= f_expected_q[stage-1];
      end
      if (f_known_q && resolve && o_resp_spec && set_q == f_set)
        assert (|(f_check_q[DATA_READ_LATENCY-1:0] & f_open_q[DATA_READ_LATENCY-1:0]));
      if (f_check_q[DATA_READ_LATENCY] &&
          (!f_open_q[DATA_READ_LATENCY] ||
           (resolve && o_resp_spec && i_resp_keep && o_resp_way == f_way))) begin
        assert (o_read_valid);
        assert (o_read_data[8*f_byte+:8] == f_expected_q[DATA_READ_LATENCY]);
      end
    end
    if (i_rst || !o_init_done || !row_contended || i_update_tag ||
        (f_past_valid && read_row != $past(read_row))) begin
      f_read_wait_q  <= '0;
      f_write_wait_q <= '0;
    end else begin
      f_read_wait_q  <= read_fire ? '0 : f_read_wait_q + 1'b1;
      f_write_wait_q <= update_fire ? '0 : f_write_wait_q + 1'b1;
      assert (int'(f_read_wait_q) < ServiceBound);
      assert (int'(f_write_wait_q) < ServiceBound);
    end
    if (i_rst || !o_init_done || !i_update_valid || !i_update_tag ||
        |i_update_mask || !i_resp_ready ||
        (f_past_valid && i_update_addr != $past(
            i_update_addr
        )))
      f_tag_wait_q <= '0;
    else begin
      f_tag_wait_q <= update_fire ? '0 : f_tag_wait_q + 1'b1;
      assert (int'(f_tag_wait_q) < TagServiceBound);
    end
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(o_resp_valid && !i_resp_ready)) begin
        assert (o_resp_valid);
        assert ({o_resp_token, o_resp_hit, o_resp_available, o_resp_two_available, o_resp_way,
            o_resp_addr, o_resp_state} == $past(
            {o_resp_token, o_resp_hit, o_resp_available, o_resp_two_available, o_resp_way,
             o_resp_addr, o_resp_state}
        ));
      end
      cover (request_fire && read_fire && update_fire);
      cover (o_read_valid && o_updated && o_resp_valid);
      // A response keeps a parallel read of f_row.
      if (SpecRead)
        cover (resolve && o_resp_spec && i_resp_keep && |(f_check_q & f_open_q) &&
               o_resp_way == f_way);
    end
  end
`endif
`endif
`ifdef HOME_CAPTURE_LOCAL_PROOF
  // Compare the response payload throughout Reply. Sample the inputs to
  // the flag and data captures at their specified edges.
  logic f_capture_reset_seen_q = 1'b0;
  logic [WayBits-1:0] f_capture_way_q;
  logic [ADDR_WIDTH-1:0] f_capture_addr_q;
  logic [1:0] f_capture_state_q;
  logic [WAYS-1:0] f_capture_matches;
  logic [2:0] f_capture_flags, f_capture_flags_q;
  logic [8*LINE_BYTES-1:0] f_capture_data_q;
  wire f_capture_select = FoldSelect ? phase_q == Tags && count_q == 1 : phase_q == Select;
  wire f_capture_row = read_valid_q[DATA_READ_LATENCY-1] && !read_open_q[DATA_READ_LATENCY-1];
  wire f_capture_keep = read_valid_q[DATA_READ_LATENCY-1] && read_open_q[DATA_READ_LATENCY-1] &&
      o_resp_valid && i_resp_ready && i_resp_keep;
  for (genvar way = 0; way < WAYS; way++) begin : gen_capture_match
    assign f_capture_matches[way] = select_tags[way][TagBits+:2] != 0 &&
        select_tags[way][TagBits-1:0] == tag_q;
  end
  assign f_capture_flags = {|f_capture_matches, (|f_capture_matches) || i_exclude != '1,
      WAYS - $countones(i_exclude) >= 2};
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_capture_reset_seen_q <= 1'b1;
      f_capture_way_q <= '0;
      f_capture_addr_q <= '0;
      f_capture_state_q <= '0;
      f_capture_flags_q <= '0;
    end else if (f_capture_select) begin
      f_capture_way_q <= selected;
      f_capture_addr_q <= line_address(select_tags[selected][TagBits-1:0], set_q);
      f_capture_state_q <= select_tags[selected][TagBits+:2];
      f_capture_flags_q <= f_capture_flags;
    end
    if (read_valid_q[DATA_READ_LATENCY-1]) f_capture_data_q <= f_capture_read_source;
    if (f_capture_reset_seen_q) begin
      p_capture_read_valid : assert (o_read_valid == (read_valid_q[DATA_READ_LATENCY] &&
          !read_open_q[DATA_READ_LATENCY]));
      // With the parallel-read latency constraint, Reply has started by the
      // edge that registers the bank selection for an open read.
      if (SpecRead)
        p_capture_bank_phase : assert (!read_open_q[DATA_READ_LATENCY-2] || o_resp_valid);
      if (!i_rst && o_resp_valid) begin
        p_capture_way : assert (o_resp_way == f_capture_way_q);
        p_capture_addr : assert (o_resp_addr == f_capture_addr_q);
        p_capture_state : assert (o_resp_state == f_capture_state_q);
        p_capture_held_flags :
        assert ({o_resp_hit, o_resp_available, o_resp_two_available} == f_capture_flags_q);
      end
      if ($past(!i_rst && f_capture_select)) begin
        p_capture_flags : assert (o_resp_valid &&
            {o_resp_hit, o_resp_available, o_resp_two_available} == $past(f_capture_flags));
        p_capture_cover_flags : cover (o_resp_valid && o_resp_hit && o_resp_available);
      end
      if (!i_rst && o_read_valid)
        p_capture_returned_data : assert (o_read_data == f_capture_data_q);
      if ($past(!i_rst && (f_capture_row || f_capture_keep))) begin
        p_capture_data : assert (o_read_valid && o_read_data == $past(f_capture_read_source));
        p_capture_cover_row : cover (o_read_valid && |o_read_data &&
            $past(read_fire, DATA_READ_LATENCY + 1));
        if (SpecRead)
          p_capture_cover_keep : cover (o_read_valid && |o_read_data && $past(f_capture_keep));
      end
    end
  end
`endif
endmodule
