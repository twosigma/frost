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
 * frost_tag_controller: capability tags for main memory, at the home's
 * memory line port.
 *
 * RVY keeps one tag per 16 bytes. The home moves whole lines to and from
 * memory: a write-back carries the LINE_BYTES / 16 tags of its line on
 * i_home_req_ctag, and a fill takes them from o_home_resp_ctag. This module
 * sits between the home and the memory path and stores those tags.
 *
 * Storage. The top 1/128 of main memory is the tag table and is taken from
 * the home: tag line t, a memory line at TableBase + t * LINE_BYTES, holds
 * the tags of memory lines 128 * t to 128 * t + 127. Two block RAMs stand in
 * front of it. The root bitmap has one bit per tag line. A clear bit guarantees zero read tags.
 * The tag-line cache is direct mapped and holds whole tag lines. A tag line is read from memory
 * only when its root bit is set and the cache does not hold it, and that is only ever a line this
 * module wrote since reset; the table needs no initialization and whatever a reset leaves in it
 * is never read.
 *
 * Requests. In-range home requests have priority unless a stalled tag-line offer is held.
 * The tag operations of accepted requests are served one at a time, in the order of
 * acceptance, by the rules of frost_tag_decide. The module's own traffic is a read (FETCH_ID) or a
 * write (EVICT_ID) of one tag line, at most one of each outstanding, and
 * never a read of a tag line whose write is outstanding.
 *
 * Responses. A settled reply enters the output register unless a buffered reply wins.
 * Otherwise its slot waits for both results and a release turn. Each reply takes one pulse.
 * Writes and failed reads carry zero tags.
 *
 * Reset. Every reset clears every tag: a sweep clears the root bitmap and the
 * cache's valid bits, o_ready is low and no home request is accepted until it
 * ends. Requests the module had outstanding at a reset are abandoned; the
 * memory path below returns no response to them.
 *
 * Errors. A home request outside [DDR_BASE, TableBase) is not passed on: it
 * is answered with an error and is fatal. A failed read of a tag line fails
 * the fill that needed it and is fatal for a write-back; a failed write of a
 * tag line is fatal. Fatal is sticky. A stop blocks fresh tag-line requests and fails StDecide
 * operations. Held requests and installs can finish.
 */
module frost_tag_controller #(
    parameter int unsigned ADDR_WIDTH = 32,
    // Main memory is [DDR_BASE, DDR_BASE + 2**DDR_LOG2_BYTES).
    parameter logic [63:0] DDR_BASE = 64'h8000_0000,
    parameter int unsigned DDR_LOG2_BYTES = 30,
    parameter int unsigned LINE_BYTES = 64,
    // Memory lines per tag line, as a power of two. 7 in every build: a tag
    // line then fills a memory line and the table is the top 1/128 of memory.
    // A smaller value is for proofs: a tag line then uses the low bits of its
    // memory line and the table is the top 1/2**n of memory.
    parameter int unsigned LINES_PER_TAG_LINE_LOG2 = 7,
    // Tag lines in the direct-mapped cache; a power of two.
    parameter int unsigned CACHE_SETS = 512,
    // Root bits per root RAM word; a power of two.
    parameter int unsigned ROOT_WORD_BITS = 64,
    // The home's ids: reads 0 to HOME_READ_IDS-1, and writes, with the top id
    // bit set, 2**(ID_BITS-1) to 2**(ID_BITS-1) + HOME_WRITE_IDS-1.
    parameter int unsigned ID_BITS = 5,
    parameter int unsigned HOME_READ_IDS = 16,
    parameter int unsigned HOME_WRITE_IDS = 2,
    parameter int unsigned FETCH_ID = 24,
    parameter int unsigned EVICT_ID = 25,
    localparam int unsigned Granules = LINE_BYTES / 16,
    localparam int unsigned LineBits = 8 * LINE_BYTES
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,

    // The home's memory port.
    input logic i_home_req_valid,
    output logic o_home_req_ready,
    input logic i_home_req_write,
    input logic [ADDR_WIDTH-1:0] i_home_req_addr,
    input logic [LineBits-1:0] i_home_req_data,
    input logic [LINE_BYTES-1:0] i_home_req_mask,
    input logic [ID_BITS-1:0] i_home_req_id,
    input logic [Granules-1:0] i_home_req_ctag,
    output logic o_home_resp_valid,
    output logic [ID_BITS-1:0] o_home_resp_id,
    output logic [LineBits-1:0] o_home_resp_data,
    output logic o_home_resp_error,
    output logic [Granules-1:0] o_home_resp_ctag,

    // The memory path: the home's port without tags.
    output logic o_mem_req_valid,
    input logic i_mem_req_ready,
    output logic o_mem_req_write,
    output logic [ADDR_WIDTH-1:0] o_mem_req_addr,
    output logic [LineBits-1:0] o_mem_req_data,
    output logic [LINE_BYTES-1:0] o_mem_req_mask,
    output logic [ID_BITS-1:0] o_mem_req_id,
    input logic i_mem_resp_valid,
    input logic [ID_BITS-1:0] i_mem_resp_id,
    input logic [LineBits-1:0] i_mem_resp_data,
    input logic i_mem_resp_error,

    // High once the reset sweep has cleared every tag.
    output logic o_ready,
    output logic o_fatal,
    output logic [ADDR_WIDTH-1:0] o_fatal_addr,
    // Pulses: [0] resolved by a clear root bit, [1] resolved by the cache,
    // [2] tag line read from memory, [3] new tag line started all clear,
    // [4] tag line written to memory, [5] all-clear tag line folded into
    // its root bit.
    output logic [5:0] o_perf_events
);

  localparam int unsigned OffBits = $clog2(LINE_BYTES);
  localparam int unsigned LineIdxBits = DDR_LOG2_BYTES - OffBits;
  localparam int unsigned PosBits = LINES_PER_TAG_LINE_LOG2;
  localparam int unsigned TagBits = Granules << PosBits;
  // Tag lines, counting those that would cover the table itself.
  localparam int unsigned TlBits = LineIdxBits - PosBits;
  localparam int unsigned RootSel = $clog2(ROOT_WORD_BITS);
  localparam int unsigned RootAw = (TlBits > RootSel) ? TlBits - RootSel : 1;
  localparam int unsigned SetBits = $clog2(CACHE_SETS);
  localparam int unsigned CtagBits = TlBits - SetBits;
  localparam int unsigned EntryBits = 2 + CtagBits + TagBits;
  // The RAM row is padded to a multiple of 68 bits, the width of the SRAM
  // macro columns the ASIC flow builds this depth from.
  localparam int unsigned CacheRamBits = ((EntryBits + 67) / 68) * 68;
  localparam int unsigned SweepBits = (RootAw > SetBits) ? RootAw : SetBits;
  localparam int unsigned NSlots = HOME_READ_IDS + HOME_WRITE_IDS;
  localparam int unsigned SlotBits = (NSlots > 1) ? $clog2(NSlots) : 1;
  // Vectors indexed by a slot have a bit for every value of the index.
  localparam int unsigned SlotCount = 2 ** SlotBits;
  localparam int unsigned HoldAw = (HOME_READ_IDS > 1) ? $clog2(HOME_READ_IDS) : 1;
  localparam int unsigned OpBits = SlotBits + 1 + LineIdxBits + Granules;
  localparam int unsigned HomeWriteBase = 1 << (ID_BITS - 1);

  if ((LINE_BYTES != 16 && LINE_BYTES != 32 && LINE_BYTES != 64) || PosBits < 1 ||
      TagBits > LineBits) begin : gen_bad_line
    initial $fatal(1, "frost_tag_controller: LINE_BYTES must be 16, 32 or 64");
  end
  if (CACHE_SETS < 2 || (CACHE_SETS & (CACHE_SETS - 1)) != 0 ||
      ROOT_WORD_BITS < 2 || (ROOT_WORD_BITS & (ROOT_WORD_BITS - 1)) != 0) begin : gen_bad_ram
    initial $fatal(1, "frost_tag_controller: CACHE_SETS and ROOT_WORD_BITS must be powers of two");
  end
  // Sized and checked for 1 GiB and 2 GiB of main memory. A larger memory
  // needs a coarser root bitmap, which this version does not have.
  if (DDR_LOG2_BYTES > 31 || DDR_LOG2_BYTES > ADDR_WIDTH || TlBits <= SetBits) begin : gen_bad_ddr
    initial $fatal(1, "frost_tag_controller: unsupported main memory size");
  end
  if (HOME_READ_IDS < 1 || HOME_WRITE_IDS < 1 || HOME_READ_IDS > HomeWriteBase ||
      HOME_WRITE_IDS > HomeWriteBase || FETCH_ID == EVICT_ID ||
      FETCH_ID >= 2 * HomeWriteBase || EVICT_ID >= 2 * HomeWriteBase ||
      FETCH_ID < HOME_READ_IDS || EVICT_ID < HOME_READ_IDS ||
      (FETCH_ID >= HomeWriteBase && FETCH_ID < HomeWriteBase + HOME_WRITE_IDS) ||
      (EVICT_ID >= HomeWriteBase && EVICT_ID < HomeWriteBase + HOME_WRITE_IDS)) begin : gen_bad_ids
    initial $fatal(1, "frost_tag_controller: tag-line ids collide with the home's");
  end

`ifndef SYNTHESIS
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
`endif

  // ---------------------------------------------------------------------
  // Ids and addresses
  // ---------------------------------------------------------------------
  function automatic logic home_id_ok(input logic [ID_BITS-1:0] id);
    home_id_ok = id[ID_BITS-1] ? (32'(id[ID_BITS-2:0]) < HOME_WRITE_IDS) :
        (32'(id) < HOME_READ_IDS);
  endfunction
  function automatic logic [SlotBits-1:0] slot_of(input logic [ID_BITS-1:0] id);
    slot_of = id[ID_BITS-1] ? SlotBits'(HOME_READ_IDS + 32'(id[ID_BITS-2:0])) : SlotBits'(id);
  endfunction
  function automatic logic [ID_BITS-1:0] id_of(input logic [SlotBits-1:0] slot);
    id_of = (32'(slot) < HOME_READ_IDS) ? ID_BITS'(slot) :
        ID_BITS'(HomeWriteBase + 32'(slot) - HOME_READ_IDS);
  endfunction
  function automatic logic [ADDR_WIDTH-1:0] tag_line_addr(input logic [TlBits-1:0] t);
    tag_line_addr = ADDR_WIDTH'(DDR_BASE) + ADDR_WIDTH'({{PosBits{1'b1}}, t, {OffBits{1'b0}}});
  endfunction
  function automatic logic [RootAw-1:0] root_word(input logic [TlBits-1:0] t);
    root_word = RootAw'(t >> RootSel);
  endfunction
  function automatic logic [ROOT_WORD_BITS-1:0] root_mask(input logic [TlBits-1:0] t);
    root_mask = ROOT_WORD_BITS'(1) << RootSel'(t);
  endfunction

  logic [ ADDR_WIDTH-1:0] req_rel;
  logic [LineIdxBits-1:0] req_line;
  logic req_in_ddr, req_bad;
  assign req_rel = i_home_req_addr - ADDR_WIDTH'(DDR_BASE);
  assign req_in_ddr = (i_home_req_addr >= ADDR_WIDTH'(DDR_BASE)) &&
      ((req_rel >> DDR_LOG2_BYTES) == '0);
  assign req_line = LineIdxBits'(req_rel >> OffBits);
  // Outside main memory, or in the tag table at its top.
  assign req_bad = !req_in_ddr || (&req_line[LineIdxBits-1-:PosBits]);
  // The slots of the home request and of the memory response.
  logic [SlotBits-1:0] req_slot, resp_slot;
  assign req_slot  = slot_of(i_home_req_id);
  assign resp_slot = slot_of(i_mem_resp_id);

  // ---------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------
  localparam logic [3:0] StSweep = 4'd0;
  localparam logic [3:0] StIdle = 4'd1;
  localparam logic [3:0] StRead = 4'd2;
  localparam logic [3:0] StLook = 4'd3;
  localparam logic [3:0] StDecide = 4'd4;
  localparam logic [3:0] StFoldRead = 4'd5;
  localparam logic [3:0] StFoldWrite = 4'd6;
  localparam logic [3:0] StFetch = 4'd7;
  localparam logic [3:0] StInstall = 4'd8;

  logic [3:0] state_q, state_d;
  logic [SweepBits-1:0] sweep_q;
  logic ready_q;

  // Each home ID holds a slot until output registration. Seen marks a buffered reply or refusal.
  // Done marks a settled tag result.
  logic [SlotCount-1:0] busy_q, seen_q, done_q, rerr_q, terr_q;
  logic [SlotCount-1:0][Granules-1:0] rtag_q;

  // Tag operations in order of acceptance. A slot has at most one, so the
  // queue cannot overflow.
  logic [SlotBits-1:0] fifo_wr_q, fifo_rd_q;
  logic [SlotBits:0] fifo_count_q;
  logic [OpBits-1:0] fifo_head;
  logic fifo_empty, fifo_pop, fifo_push;
  sdp_dist_ram #(
      .ADDR_WIDTH(SlotBits),
      .DATA_WIDTH(OpBits)
  ) fifo_ram (
      .i_clk,
      .i_write_enable(fifo_push),
      .i_write_address(fifo_wr_q),
      .i_read_address(fifo_rd_q),
      .i_write_data({req_slot, i_home_req_write, req_line, i_home_req_ctag}),
      .o_read_data(fifo_head)
  );
  assign fifo_empty = fifo_count_q == '0;

  // The operation being served.
  logic [SlotBits-1:0] cur_slot_q;
  logic cur_write_q;
  logic [LineIdxBits-1:0] cur_line_q;
  logic [Granules-1:0] cur_wtag_q;
  logic [TlBits-1:0] cur_t, head_t;
  logic [ SetBits-1:0] cur_set;
  logic [CtagBits-1:0] cur_ctag;
  assign cur_t = cur_line_q[LineIdxBits-1:PosBits];
  assign cur_set = cur_t[SetBits-1:0];
  assign cur_ctag = cur_t[TlBits-1:SetBits];
  assign head_t = fifo_head[Granules+PosBits+:TlBits];

  // RAM outputs captured for the decision, and the tag line that an install
  // starts from.
  logic ent_valid_q, ent_dirty_q;
  logic [CtagBits-1:0] ent_ctag_q;
  logic [TagBits-1:0] ent_line_q;
  logic [ROOT_WORD_BITS-1:0] rootw_q;
  logic [TagBits-1:0] base_q;
  logic base_err_q, base_zero_q;
  logic [TlBits-1:0] victim_t;
  assign victim_t = {ent_ctag_q, cur_set};

  // The tag line on its way to memory, from the decision to evict it until
  // its write response.
  logic evict_busy_q, evict_sent_q;
  logic [TlBits-1:0] evict_t_q;
  logic [TagBits-1:0] evict_line_q;
  logic fetch_sent_q;
  // A tag-line request was presented and not taken; it stays presented.
  logic hold_own_q;

  logic halt;
  assign halt = i_fatal_stop || o_fatal;
  assign o_ready = ready_q;

  // ---------------------------------------------------------------------
  // RAMs
  // ---------------------------------------------------------------------
  logic root_we;
  logic [RootAw-1:0] root_waddr, root_raddr;
  logic [ROOT_WORD_BITS-1:0] root_wdata, root_rdata;
  sdp_block_ram #(
      .ADDR_WIDTH(RootAw),
      .DATA_WIDTH(ROOT_WORD_BITS)
  ) root_ram (
      .i_clk,
      .i_write_enable(root_we),
      .i_bulk_clear(1'b0),
      .i_write_address(root_waddr),
      .i_read_address(root_raddr),
      .i_write_data(root_wdata),
      .o_read_data(root_rdata)
  );

  logic cache_we;
  logic [SetBits-1:0] cache_waddr, cache_raddr;
  logic [EntryBits-1:0] cache_wentry;
  logic [CacheRamBits-1:0] cache_rdata;
  sdp_block_ram #(
      .ADDR_WIDTH(SetBits),
      .DATA_WIDTH(CacheRamBits)
  ) cache_ram (
      .i_clk,
      .i_write_enable(cache_we),
      .i_bulk_clear(1'b0),
      .i_write_address(cache_waddr),
      .i_read_address(cache_raddr),
      .i_write_data(CacheRamBits'(cache_wentry)),
      .o_read_data(cache_rdata)
  );

  // Read data of the home's fills, by id, until release.
  logic hold_we;
  logic [HoldAw-1:0] hold_raddr;
  logic [LineBits-1:0] hold_rdata;
  sdp_dist_ram #(
      .ADDR_WIDTH(HoldAw),
      .DATA_WIDTH(LineBits)
  ) hold_ram (
      .i_clk,
      .i_write_enable(hold_we),
      .i_write_address(HoldAw'(i_mem_resp_id)),
      .i_read_address(hold_raddr),
      .i_write_data(i_mem_resp_data),
      .o_read_data(hold_rdata)
  );

  // ---------------------------------------------------------------------
  // Decisions
  // ---------------------------------------------------------------------
  logic [Granules-1:0] d_tags, d_rtag, i_tags;
  logic [TagBits-1:0] d_line, i_line;
  logic d_done, d_update, d_fetch, d_install, d_victim_fold, d_victim_write;
  frost_tag_decide #(
      .GRANULES(Granules),
      .POS_BITS(PosBits)
  ) decide (
      .i_write(cur_write_q),
      .i_wtag(cur_wtag_q),
      .i_pos(cur_line_q[PosBits-1:0]),
      .i_root(|(rootw_q & root_mask(cur_t))),
      .i_valid(ent_valid_q),
      .i_dirty(ent_dirty_q),
      .i_match(ent_ctag_q == cur_ctag),
      .i_line(ent_line_q),
      .o_tags(d_tags),
      .o_line(d_line),
      .o_done(d_done),
      .o_rtag(d_rtag),
      .o_update(d_update),
      .o_fetch(d_fetch),
      .o_install(d_install),
      .o_victim_fold(d_victim_fold),
      .o_victim_write(d_victim_write)
  );
  // The same rules on the line an install starts from, as a hit.
  logic unused_install;
  frost_tag_decide #(
      .GRANULES(Granules),
      .POS_BITS(PosBits)
  ) decide_install (
      .i_write(cur_write_q),
      .i_wtag(cur_wtag_q),
      .i_pos(cur_line_q[PosBits-1:0]),
      .i_root(1'b1),
      .i_valid(1'b1),
      .i_dirty(1'b0),
      .i_match(1'b1),
      .i_line(base_q),
      .o_tags(i_tags),
      .o_line(i_line),
      .o_done(unused_install),
      .o_rtag(),
      .o_update(),
      .o_fetch(),
      .o_install(),
      .o_victim_fold(),
      .o_victim_write()
  );

  // ---------------------------------------------------------------------
  // Memory requests: the home's, then the module's own
  // ---------------------------------------------------------------------
  logic evict_want, fetch_want, own_valid, own_fire, own_evict;
  logic home_accept, resp_fetch, resp_evict, resp_home;
  assign evict_want = evict_busy_q && !evict_sent_q;
  assign fetch_want = (state_q == StFetch) && !fetch_sent_q;
  assign own_evict  = evict_want;
  assign own_valid  = hold_own_q || ((evict_want || fetch_want) && !halt);

  logic home_forward, sel_own;
  assign home_forward = i_home_req_valid && ready_q && !req_bad;
  assign sel_own = hold_own_q || !home_forward;
  assign own_fire = sel_own && own_valid && i_mem_req_ready;

  // Reset gates the request here, not only at the flops: the memory side keeps
  // registers that i_rst does not clear, and a home request is forwarded in
  // the cycle it is accepted.
  assign o_mem_req_valid = !i_rst && (sel_own ? own_valid : 1'b1);
  assign o_mem_req_write = sel_own ? own_evict : i_home_req_write;
  assign o_mem_req_addr = !sel_own ? i_home_req_addr : tag_line_addr(own_evict ? evict_t_q : cur_t);
  assign o_mem_req_data = sel_own ? LineBits'(evict_line_q) : i_home_req_data;
  assign o_mem_req_mask = sel_own ? {LINE_BYTES{own_evict}} : i_home_req_mask;
  assign o_mem_req_id = !sel_own ? i_home_req_id :
      own_evict ? ID_BITS'(EVICT_ID) : ID_BITS'(FETCH_ID);

  // Reset gates the accept for the same reason as o_mem_req_valid above.
  assign o_home_req_ready = !i_rst && ready_q && (req_bad || (!hold_own_q && i_mem_req_ready));
  assign home_accept = i_home_req_valid && o_home_req_ready;
  assign fifo_push = home_accept && !req_bad;

  assign resp_fetch = i_mem_resp_valid && i_mem_resp_id == ID_BITS'(FETCH_ID);
  assign resp_evict = i_mem_resp_valid && i_mem_resp_id == ID_BITS'(EVICT_ID);
  assign resp_home = i_mem_resp_valid && !resp_fetch && !resp_evict && home_id_ok(
      i_mem_resp_id
  ) && busy_q[resp_slot] && !seen_q[resp_slot];
  assign hold_we = resp_home && !i_mem_resp_id[ID_BITS-1];

  // ---------------------------------------------------------------------
  // The engine
  // ---------------------------------------------------------------------
  logic fin, fin_err, fatal_set, evict_load, base_load;
  logic [Granules-1:0] fin_rtag;
  logic [TlBits-1:0] fatal_t;
  logic [5:0] perf;

  function automatic logic [EntryBits-1:0] entry(input logic valid, input logic dirty,
                                                 input logic [CtagBits-1:0] ctag,
                                                 input logic [TagBits-1:0] line);
    entry = {valid, dirty, ctag, line};
  endfunction

  assign root_raddr = (state_q == StIdle) ? root_word(
      head_t
  ) : (state_q == StFoldRead) ? root_word(
      victim_t
  ) : root_word(
      cur_t
  );
  assign cache_raddr = (state_q == StIdle) ? head_t[SetBits-1:0] : cur_set;

  always_comb begin
    state_d = state_q;
    root_we = 1'b0;
    root_waddr = root_word(cur_t);
    root_wdata = '0;
    cache_we = 1'b0;
    cache_waddr = cur_set;
    cache_wentry = '0;
    fifo_pop = 1'b0;
    fin = 1'b0;
    fin_err = 1'b0;
    fin_rtag = '0;
    fatal_set = 1'b0;
    fatal_t = cur_t;
    // A write victim implies an unresolved miss with a nonempty line.
    // Only halt or a busy buffer can block that eviction.
    evict_load = state_q == StDecide && !halt && !evict_busy_q && d_victim_write;
    base_load = 1'b0;
    perf = '0;
    case (state_q)
      StSweep: begin
        root_we = 1'b1;
        root_waddr = RootAw'(sweep_q);
        cache_we = 1'b1;
        cache_waddr = SetBits'(sweep_q);
        if (&sweep_q) state_d = StIdle;
      end
      StIdle: begin
        // The RAMs are read at the head operation's addresses.
        if (!fifo_empty) begin
          fifo_pop = 1'b1;
          state_d  = StLook;
        end
      end
      StRead: state_d = StLook;
      StLook: state_d = StDecide;
      StDecide: begin
        // An update is always a hit. An eviction always misses and clears
        // the entry. The comparison with the old tags gates the write,
        // independently of the replacement data.
        cache_we = (!halt && d_update) || evict_load;
        if (ent_valid_q && ent_ctag_q == cur_ctag)
          cache_wentry = entry(1'b1, 1'b1, cur_ctag, d_line);
        if (halt) begin
          fin = 1'b1;
          fin_err = 1'b1;
          state_d = StIdle;
        end else if (d_done) begin
          fin = 1'b1;
          fin_rtag = d_rtag;
          state_d = StIdle;
          perf[0] = !(ent_valid_q && ent_ctag_q == cur_ctag);
          perf[1] = ent_valid_q && ent_ctag_q == cur_ctag;
        end else if (d_victim_fold) begin
          state_d = StFoldRead;
        end else if (d_victim_write && evict_busy_q) begin
          // The one eviction buffer is in use.
        end else if (d_fetch && evict_busy_q && evict_t_q == cur_t) begin
          // The tag line's own write to memory is outstanding.
        end else begin
          if (d_fetch) begin
            state_d = StFetch;
          end else begin
            base_load = 1'b1;
            state_d   = StInstall;
          end
        end
      end
      StFoldRead: state_d = StFoldWrite;
      StFoldWrite: begin
        // The occupant holds no tag: clear its root bit and drop it.
        root_we = 1'b1;
        root_waddr = root_word(victim_t);
        root_wdata = root_rdata & ~root_mask(victim_t);
        cache_we = 1'b1;
        perf[5] = 1'b1;
        state_d = StRead;
      end
      StFetch: begin
        if (resp_fetch) begin
          base_load = 1'b1;
          state_d   = StInstall;
        end else if (halt && !fetch_sent_q && !hold_own_q) begin
          fin = 1'b1;
          fin_err = 1'b1;
          state_d = StIdle;
        end
      end
      StInstall: begin
        fin = 1'b1;
        state_d = StIdle;
        if (base_err_q) begin
          fin_err   = 1'b1;
          fatal_set = cur_write_q;
        end else begin
          fin_rtag = cur_write_q ? '0 : i_tags;
          cache_we = 1'b1;
          cache_wentry = entry(
            1'b1,
            cur_write_q && (base_zero_q || i_tags != cur_wtag_q),
            cur_ctag,
            cur_write_q ? i_line : base_q
          );
          if (base_zero_q) begin
            root_we = 1'b1;
            root_wdata = rootw_q | root_mask(cur_t);
          end
          perf[2] = !base_zero_q;
          perf[3] = base_zero_q;
        end
      end
      default: state_d = StIdle;
    endcase
    if (resp_evict && evict_busy_q && i_mem_resp_error) begin
      fatal_set = 1'b1;
      fatal_t   = evict_t_q;
    end
    perf[4] = own_fire && own_evict;
  end

  // Release: the lowest slot whose response and tags are both in hand.
  logic [SlotCount-1:0] release_ready;
  logic release_any, bypass_resp;
  logic [SlotBits-1:0] release_slot;
  assign release_ready = busy_q & seen_q & done_q;
  always_comb begin
    release_any  = 1'b0;
    release_slot = '0;
    for (int s = int'(SlotCount) - 1; s >= 0; s--) begin
      if (release_ready[s]) begin
        release_any  = 1'b1;
        release_slot = SlotBits'(s);
      end
    end
  end
  // An uncontended settled read skips the hold RAM read but still writes the RAM.
  assign bypass_resp = !release_any && resp_home && done_q[resp_slot];
  assign hold_raddr  = HoldAw'(release_slot);

  always_ff @(posedge i_clk) begin
    if (fifo_pop) {cur_slot_q, cur_write_q, cur_line_q, cur_wtag_q} <= fifo_head;
    if (state_q == StLook) begin
      {ent_valid_q, ent_dirty_q, ent_ctag_q, ent_line_q} <= cache_rdata[EntryBits-1:0];
      rootw_q <= root_rdata;
    end
    // Only StInstall consumes the base. Its preceding edge is either a
    // fetch response or a decision to install a zero line.
    base_q <= (state_q == StFetch) ? i_mem_resp_data[TagBits-1:0] : '0;
    if (base_load) begin
      base_err_q  <= (state_q == StFetch) && i_mem_resp_error;
      base_zero_q <= state_q != StFetch;
    end
    // A free buffer samples the victim in parallel with the decision.
    // Only evict_load sets busy, and the line holds from that edge until
    // its response. No write data is consumed on a tag fetch.
    if (state_q == StDecide && !evict_busy_q) begin
      evict_t_q <= victim_t;
      evict_line_q <= ent_line_q;
    end
    o_home_resp_id <= release_any ? id_of(release_slot) : i_mem_resp_id;
    o_home_resp_data <= release_any ?
        ((32'(release_slot) < HOME_READ_IDS) ? hold_rdata : '0) :
        (!i_mem_resp_id[ID_BITS-1] ? i_mem_resp_data : '0);
    o_home_resp_error <= release_any ?
        (rerr_q[release_slot] || terr_q[release_slot]) :
        (i_mem_resp_error || terr_q[resp_slot]);
    o_home_resp_ctag <= release_any ?
        ((32'(release_slot) >= HOME_READ_IDS || rerr_q[release_slot] || terr_q[release_slot]) ?
         '0 : rtag_q[release_slot]) :
        ((i_mem_resp_id[ID_BITS-1] || i_mem_resp_error || terr_q[resp_slot]) ?
         '0 : rtag_q[resp_slot]);

    if (i_rst) begin
      state_q <= StSweep;
      sweep_q <= '0;
      ready_q <= 1'b0;
      busy_q <= '0;
      seen_q <= '0;
      done_q <= '0;
      fifo_wr_q <= '0;
      fifo_rd_q <= '0;
      fifo_count_q <= '0;
      evict_busy_q <= 1'b0;
      evict_sent_q <= 1'b0;
      fetch_sent_q <= 1'b0;
      hold_own_q <= 1'b0;
      o_home_resp_valid <= 1'b0;
      o_fatal <= 1'b0;
      o_fatal_addr <= '0;
      o_perf_events <= '0;
    end else begin
      state_q <= state_d;
      o_perf_events <= perf;
      if (state_q == StSweep) begin
        sweep_q <= sweep_q + 1'b1;
        if (&sweep_q) ready_q <= 1'b1;
      end

      // Acceptance of a home request.
      if (home_accept) begin
        busy_q[req_slot] <= 1'b1;
        seen_q[req_slot] <= req_bad;
        done_q[req_slot] <= req_bad;
        rerr_q[req_slot] <= req_bad;
        terr_q[req_slot] <= 1'b0;
        rtag_q[req_slot] <= '0;
      end
      if (fifo_push) fifo_wr_q <= fifo_wr_q + 1'b1;
      if (fifo_pop) fifo_rd_q <= fifo_rd_q + 1'b1;
      fifo_count_q <= fifo_count_q + (SlotBits + 1)'(fifo_push) - (SlotBits + 1)'(fifo_pop);

      // The home's memory responses.
      if (resp_home && !bypass_resp) begin
        seen_q[resp_slot] <= 1'b1;
        rerr_q[resp_slot] <= i_mem_resp_error;
      end

      // The end of a tag operation.
      if (fin) begin
        done_q[cur_slot_q] <= 1'b1;
        terr_q[cur_slot_q] <= fin_err;
        rtag_q[cur_slot_q] <= fin_rtag;
      end

      // Release to the home.
      o_home_resp_valid <= release_any || bypass_resp;
      if (release_any) begin
        busy_q[release_slot] <= 1'b0;
        seen_q[release_slot] <= 1'b0;
        done_q[release_slot] <= 1'b0;
      end else if (bypass_resp) begin
        busy_q[resp_slot] <= 1'b0;
        seen_q[resp_slot] <= 1'b0;
        done_q[resp_slot] <= 1'b0;
      end

      // Tag-line requests.
      hold_own_q <= sel_own && own_valid && !i_mem_req_ready;
      if (evict_load) begin
        evict_busy_q <= 1'b1;
        evict_sent_q <= 1'b0;
      end else begin
        if (own_fire && own_evict) evict_sent_q <= 1'b1;
        if (resp_evict) evict_busy_q <= 1'b0;
      end
      if (state_q == StFetch) begin
        if (own_fire && !own_evict) fetch_sent_q <= 1'b1;
        if (state_d != StFetch) fetch_sent_q <= 1'b0;
      end

      if (home_accept && req_bad && !o_fatal) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= i_home_req_addr;
      end else if (fatal_set && !o_fatal) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= tag_line_addr(fatal_t);
      end
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // The home's side of the port, and the memory path's.
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      if (home_accept) begin
        a_home_id : assert (home_id_ok(i_home_req_id) && !busy_q[req_slot]);
        a_home_write_id : assert (i_home_req_write == i_home_req_id[ID_BITS-1]);
        a_home_aligned : assert (i_home_req_addr[OffBits-1:0] == '0);
        a_home_mask : assert (!i_home_req_write || (&i_home_req_mask));
      end
      if (i_mem_resp_valid)
        a_mem_resp_owned :
        assert (resp_home || (resp_fetch && state_q == StFetch) || (resp_evict && evict_busy_q));
      a_fifo_bound : assert (32'(fifo_count_q) <= NSlots);
    end
  end
`endif
`endif

`ifdef FORMAL
  // The proof watches the tags of one arbitrary memory line (f_line), one
  // granule of it (f_g) and one data bit (f_bit), against a model of the
  // home above and of the memory path below. The memory model remembers the
  // watched line's tag line as this module last wrote it and answers every
  // other read with arbitrary data; it returns responses in any order and
  // at any time, with or without an error. A reset may come at any time and
  // abandons what is outstanding. formal/frost_tag_controller.sby runs it
  // at reduced sizes.
  //
  // Mutant tasks cover violations under standard safety assumptions.
  localparam int unsigned FGranBits = (Granules > 1) ? $clog2(Granules) : 1;
  logic f_past_valid = 1'b0;
  (* anyconst *) logic [LineIdxBits-1:0] f_line;
  (* anyconst *) logic [FGranBits-1:0] f_g;
  (* anyconst *) logic [$clog2(LineBits)-1:0] f_bit;
  wire [TlBits-1:0] f_t = f_line[LineIdxBits-1:PosBits];
  wire [SlotBits-1:0] f_req_slot = slot_of(i_home_req_id);
  wire [SlotBits-1:0] f_resp_slot = slot_of(o_home_resp_id);
  wire [SlotBits-1:0] f_mem_resp_slot = slot_of(i_mem_resp_id);

  // The home: requests accepted and not answered; for a read of the watched
  // line, the tag its answer must carry. f_tag_q is the watched granule's
  // tag by the order of acceptance: clear at reset, then the tag of the
  // last write-back of the line.
  logic [SlotCount-1:0] f_home_pending_q, f_bad_q, f_exp_valid_q, f_exp_q;
  logic [SlotCount-1:0] f_resp_bit_q, f_resp_err_q, f_tag_err_q;
  logic f_tag_q;
  // The memory path: ids outstanding; tag lines written since reset; the
  // watched tag line's contents; the tag lines of the outstanding write and
  // read.
  logic [2**ID_BITS-1:0] f_mem_pending_q;
  logic f_written_q;
  logic [TagBits-1:0] f_mem_line_q;
  logic [TlBits-1:0] f_evict_t_q;
  logic f_fetch_watch_q;
  // The engine: the watched granule's tag as last recorded, and the root
  // bit and cache entry of the watched tag line as last written to the RAMs.
  logic f_app_q;
  logic f_root_known_q = 1'b0, f_cache_known_q = 1'b0;
  logic f_root_q, f_cache_valid_q;
  logic [CtagBits-1:0] f_cache_ctag_q;

  wire [ADDR_WIDTH-1:0] f_mem_rel = o_mem_req_addr - ADDR_WIDTH'(DDR_BASE);
  wire [LineIdxBits-1:0] f_mem_line = LineIdxBits'(f_mem_rel >> OffBits);
  wire [TlBits-1:0] f_mem_t = f_mem_line[TlBits-1:0];
  wire f_mem_in_ddr = (o_mem_req_addr >= ADDR_WIDTH'(DDR_BASE)) &&
      ((f_mem_rel >> DDR_LOG2_BYTES) == '0) && (o_mem_req_addr[OffBits-1:0] == '0);
  wire f_mem_in_table = &f_mem_line[LineIdxBits-1-:PosBits];
  wire f_mem_own = o_mem_req_id == ID_BITS'(FETCH_ID) || o_mem_req_id == ID_BITS'(EVICT_ID);
  wire f_mem_fire = o_mem_req_valid && i_mem_req_ready;

  // Where the watched tag is. f_idx is its bit in the tag line. The engine's
  // record of it (f_app_q) is in exactly one place: the cache entry, the
  // eviction buffer, or, with the root bit set, memory; nowhere means clear.
  localparam int unsigned FIdxBits = $clog2(TagBits);
  wire [FIdxBits-1:0] f_idx = (Granules > 1) ? FIdxBits'({f_line[PosBits-1:0], f_g}) :
      FIdxBits'(f_line[PosBits-1:0]);
  logic f_cache_bit_q, f_cache_dirty_q;
  wire f_in_cache = f_cache_valid_q && f_cache_ctag_q == f_t[TlBits-1:SetBits];
  wire f_in_evict = evict_busy_q && evict_t_q == f_t;
  wire f_truth = f_in_cache ? f_cache_bit_q : f_in_evict ? evict_line_q[f_idx] :
      f_root_q ? f_mem_line_q[f_idx] : 1'b0;
  wire f_same_set = cur_set == f_t[SetBits-1:0];
  wire f_same_word = root_word(cur_t) == root_word(f_t);
  // A read of the watched line whose tags the engine has settled, by slot,
  // and the same at the response register.
  logic [SlotCount-1:0] f_fin_valid_q, f_fin_bit_q;
  logic f_out_check_q, f_out_bit_q;
  // One arbitrary queued operation: what was pushed and how many are ahead.
  (* anyseq *) logic f_pick;
  logic f_w_valid_q;
  logic [SlotBits:0] f_w_ahead_q;
  logic [OpBits-1:0] f_w_op_q;
  wire [OpBits-1:0] f_push_op = {req_slot, i_home_req_write, req_line, i_home_req_ctag};

  // Assumptions.
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    assume (!(&f_line[LineIdxBits-1-:PosBits]));
    assume (32'(f_g) < Granules);
    assume (!i_fatal_stop);
    // The home presents a request on an id that has none outstanding, a
    // write on a write id with every byte, and holds it until taken.
    if (i_home_req_valid) begin
      assume (home_id_ok(i_home_req_id));
      assume (i_home_req_write == i_home_req_id[ID_BITS-1]);
      assume (!f_home_pending_q[f_req_slot]);
      assume (i_home_req_addr[OffBits-1:0] == '0);
      assume (!i_home_req_write || (&i_home_req_mask));
    end
    if (f_past_valid && !i_rst && $past(!i_rst && i_home_req_valid && !o_home_req_ready)) begin
      assume (i_home_req_valid);
      assume ({i_home_req_write, i_home_req_addr, i_home_req_id, i_home_req_ctag,
               i_home_req_mask} == $past(
          {i_home_req_write, i_home_req_addr, i_home_req_id, i_home_req_ctag, i_home_req_mask}
      ));
      assume (i_home_req_data == $past(i_home_req_data));
    end
    // The memory path answers outstanding ids only, and a read of the
    // watched tag line with what was last written there.
    if (i_mem_resp_valid) assume (f_mem_pending_q[i_mem_resp_id]);
    if (resp_fetch && f_fetch_watch_q && !i_mem_resp_error)
      assume (i_mem_resp_data == LineBits'(f_mem_line_q));
  end

  // Bookkeeping.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_home_pending_q <= '0;
      f_exp_valid_q <= '0;
      f_resp_err_q <= '0;
      f_tag_err_q <= '0;
      f_tag_q <= 1'b0;
      f_mem_pending_q <= '0;
      f_written_q <= 1'b0;
      f_fetch_watch_q <= 1'b0;
      f_app_q <= 1'b0;
      f_fin_valid_q <= '0;
      f_out_check_q <= 1'b0;
      f_w_valid_q <= 1'b0;
    end else begin
      if (fin && !fin_err && !cur_write_q && cur_line_q == f_line) begin
        f_fin_valid_q[cur_slot_q] <= 1'b1;
        f_fin_bit_q[cur_slot_q]   <= fin_rtag[f_g];
      end
      if (release_any) f_fin_valid_q[release_slot] <= 1'b0;
      else if (bypass_resp) f_fin_valid_q[resp_slot] <= 1'b0;
      f_out_check_q <= (release_any && f_fin_valid_q[release_slot]) ||
                       (bypass_resp && f_fin_valid_q[resp_slot]);
      f_out_bit_q <= release_any ? f_fin_bit_q[release_slot] : f_fin_bit_q[resp_slot];
      if (fifo_push && f_pick && !f_w_valid_q) begin
        f_w_valid_q <= 1'b1;
        f_w_op_q <= f_push_op;
        f_w_ahead_q <= fifo_count_q - (SlotBits + 1)'(fifo_pop);
      end else if (f_w_valid_q && fifo_pop) begin
        if (f_w_ahead_q == '0) f_w_valid_q <= 1'b0;
        else f_w_ahead_q <= f_w_ahead_q - 1'b1;
      end
      if (home_accept) begin
        f_home_pending_q[f_req_slot] <= 1'b1;
        f_bad_q[f_req_slot] <= req_bad;
        f_resp_err_q[f_req_slot] <= 1'b0;
        f_tag_err_q[f_req_slot] <= 1'b0;
        if (!req_bad && req_line == f_line) begin
          if (i_home_req_write) begin
            f_tag_q <= i_home_req_ctag[f_g];
          end else begin
            f_exp_valid_q[f_req_slot] <= 1'b1;
            f_exp_q[f_req_slot] <= f_tag_q;
          end
        end
      end
      if (o_home_resp_valid) begin
        f_home_pending_q[f_resp_slot] <= 1'b0;
        f_exp_valid_q[f_resp_slot] <= 1'b0;
      end
      if (f_mem_fire) begin
        f_mem_pending_q[o_mem_req_id] <= 1'b1;
        if (o_mem_req_id == ID_BITS'(EVICT_ID)) begin
          f_evict_t_q <= f_mem_t;
          if (f_mem_t == f_t) begin
            f_written_q  <= 1'b1;
            f_mem_line_q <= o_mem_req_data[TagBits-1:0];
          end
        end
        if (o_mem_req_id == ID_BITS'(FETCH_ID)) f_fetch_watch_q <= f_mem_t == f_t;
      end
      if (i_mem_resp_valid) begin
        f_mem_pending_q[i_mem_resp_id] <= 1'b0;
        if (home_id_ok(i_mem_resp_id)) begin
          f_resp_bit_q[f_mem_resp_slot] <= i_mem_resp_data[f_bit];
          f_resp_err_q[f_mem_resp_slot] <= i_mem_resp_error;
        end
      end
      if ((state_q == StDecide && (i_fatal_stop || o_fatal)) ||
          (state_q == StFetch &&
           ((resp_fetch && i_mem_resp_error) ||
            (!resp_fetch && (i_fatal_stop || o_fatal) && !fetch_sent_q && !hold_own_q))))
        f_tag_err_q[cur_slot_q] <= 1'b1;
      if (fin && !fin_err && cur_write_q && cur_line_q == f_line) f_app_q <= cur_wtag_q[f_g];
    end
    // The RAMs keep their contents through a reset; so do their mirrors.
    if (root_we && root_waddr == root_word(f_t)) begin
      f_root_known_q <= 1'b1;
      f_root_q <= |(root_wdata & root_mask(f_t));
    end
    if (cache_we && cache_waddr == f_t[SetBits-1:0]) begin
      f_cache_known_q <= 1'b1;
      f_cache_valid_q <= cache_wentry[EntryBits-1];
      f_cache_ctag_q  <= cache_wentry[TagBits+:CtagBits];
      f_cache_dirty_q <= cache_wentry[EntryBits-2];
      f_cache_bit_q   <= cache_wentry[f_idx];
    end
  end

  // Checks.
  logic f_ok_resp, f_ok_read_tag, f_ok_no_tag, f_ok_data, f_ok_root, f_ok_i1, f_ok_mirror;
  logic f_ok_mem, f_ok_fetch, f_ok_fifo, f_ok_accept;
  logic f_ok_loc, f_ok_pipe, f_ok_engine, f_ok_deliver, f_ok_order, f_ok_count;
  logic [31:0] f_unsettled;
  always_comb begin
    f_unsettled = '0;
    for (int s = 0; s < int'(SlotCount); s++) f_unsettled += 32'(busy_q[s] && !done_q[s]);
  end
  always_comb begin
    // The watched tag is where the engine's record says, and in one place.
    f_ok_loc = !ready_q || (f_app_q == f_truth && !(f_in_cache && f_in_evict) &&
        (!(f_root_q && !f_in_cache && !f_in_evict) || f_written_q) &&
        (!(f_in_cache && !f_cache_dirty_q) ||
         (f_root_q && f_written_q && f_mem_line_q[f_idx] == f_cache_bit_q)) &&
        (!(f_in_evict && evict_sent_q) ||
         (f_written_q && f_mem_line_q[f_idx] == evict_line_q[f_idx])));
    // What the engine holds of the watched tag line while it serves an
    // operation agrees with the RAMs and with memory.
    f_ok_pipe = 1'b1;
    if (f_mem_pending_q[EVICT_ID] != (evict_busy_q && evict_sent_q)) f_ok_pipe = 1'b0;
    if (f_mem_pending_q[EVICT_ID] && f_evict_t_q != evict_t_q) f_ok_pipe = 1'b0;
    if (f_mem_pending_q[FETCH_ID] != (state_q == StFetch && fetch_sent_q)) f_ok_pipe = 1'b0;
    if (f_mem_pending_q[FETCH_ID] && f_fetch_watch_q != (cur_t == f_t)) f_ok_pipe = 1'b0;
    if (f_same_set &&
        (state_q == StDecide || state_q == StFoldRead || state_q == StFoldWrite)) begin
      if (ent_valid_q != f_cache_valid_q) f_ok_pipe = 1'b0;
      if (ent_valid_q && (ent_ctag_q != f_cache_ctag_q || ent_dirty_q != f_cache_dirty_q ||
                          ent_line_q[f_idx] != f_cache_bit_q))
        f_ok_pipe = 1'b0;
    end
    if ((state_q == StDecide || state_q == StFetch || state_q == StInstall) && f_same_word &&
        (|(rootw_q & root_mask(
            f_t
        ))) != f_root_q)
      f_ok_pipe = 1'b0;
    if ((state_q == StFetch || (state_q == StInstall && !base_zero_q)) && cur_t == f_t &&
        !(f_root_q && !f_in_cache && !f_in_evict))
      f_ok_pipe = 1'b0;
    if (state_q == StInstall && !base_zero_q && !base_err_q && cur_t == f_t &&
        base_q[f_idx] != f_mem_line_q[f_idx])
      f_ok_pipe = 1'b0;
    if (state_q == StInstall && base_zero_q &&
        !(base_q == '0 && !base_err_q && (cur_t != f_t || (!f_root_q && !f_in_cache))))
      f_ok_pipe = 1'b0;
    // The engine answers a read of the watched line with its record of the
    // tag, which only a write-back of that line changes.
    f_ok_engine = !(fin && !fin_err && !cur_write_q && cur_line_q == f_line) ||
        (fin_rtag[f_g] == f_app_q);
    // A successful watched reply carries the saved tag bit.
    f_ok_deliver = !(f_out_check_q && o_home_resp_valid && !o_home_resp_error) ||
        (o_home_resp_ctag[f_g] == f_out_bit_q);
    for (int s = 0; s < int'(SlotCount); s++)
    if (f_fin_valid_q[s] && !(busy_q[s] && done_q[s] && !terr_q[s] &&
                               rtag_q[s][f_g] == f_fin_bit_q[s]))
      f_ok_deliver = 1'b0;
    // Every request whose tags are not settled has one operation, in the
    // queue or in the engine, and only the home's slots are ever in use.
    f_ok_count = (fifo_count_q == (SlotBits + 1)'(SlotBits'(fifo_wr_q - fifo_rd_q))) &&
        (32'(fifo_count_q) + 32'(state_q != StIdle && state_q != StSweep) == f_unsettled) &&
        (state_q == StIdle || state_q == StSweep || (busy_q[cur_slot_q] && !done_q[cur_slot_q]));
    for (int s = int'(NSlots); s < int'(SlotCount); s++) if (busy_q[s]) f_ok_count = 1'b0;
    // Operations leave the queue in the order they entered it, unchanged.
    f_ok_order = !f_w_valid_q || (f_w_ahead_q < fifo_count_q &&
        (!(fifo_pop && f_w_ahead_q == '0) || fifo_head == f_w_op_q));
    // The home sees a response only to a request of its own.
    f_ok_resp = !o_home_resp_valid || (home_id_ok(o_home_resp_id) && f_home_pending_q[f_resp_slot]);
    // (a) A read returns the last tag written to the granule, and a clear
    // tag when nothing was written since reset.
    f_ok_read_tag = !(o_home_resp_valid && f_exp_valid_q[f_resp_slot] && !o_home_resp_error) ||
        (o_home_resp_ctag[f_g] == f_exp_q[f_resp_slot]);
    // (b) An errored read and a write response carry no tag. With (a), a
    // read carries a set tag only when the home last wrote the granule's
    // tag set.
    f_ok_no_tag = !(o_home_resp_valid && (o_home_resp_error || o_home_resp_id[ID_BITS-1])) ||
        (o_home_resp_ctag == '0);
    // The response passes the memory path's data and reports an error if and
    // only if the request was refused or hit a real memory or tag-engine error.
    f_ok_data = !o_home_resp_valid ||
        ((o_home_resp_error ==
          (f_bad_q[f_resp_slot] || f_resp_err_q[f_resp_slot] || f_tag_err_q[f_resp_slot])) &&
         (f_bad_q[f_resp_slot] || o_home_resp_id[ID_BITS-1] ||
          o_home_resp_data[f_bit] == f_resp_bit_q[f_resp_slot]));
    // (c) The root bitmap never says all clear for a tag line that holds a
    // set tag.
    f_ok_root = !(ready_q && f_app_q) || (f_root_known_q && f_root_q);
    // A tag line with a clear root bit is in neither the cache nor the
    // eviction buffer.
    f_ok_i1 = !(ready_q && !f_root_q) ||
        (!(f_cache_valid_q && f_cache_ctag_q == f_t[TlBits-1:SetBits]) &&
         !(evict_busy_q && evict_t_q == f_t));
    // The RAMs return what was last written, where the engine reads them.
    f_ok_mirror = !(state_q == StLook && cur_t == f_t) ||
        (f_root_known_q && f_cache_known_q && (|(root_rdata & root_mask(f_t))) == f_root_q &&
        cache_rdata[EntryBits-1] == f_cache_valid_q &&
        (!f_cache_valid_q || cache_rdata[TagBits+:CtagBits] == f_cache_ctag_q));
    // A home request passes unchanged and never names the table; the
    // module's own requests name only the table, on ids not outstanding.
    f_ok_mem = !o_mem_req_valid || (!f_mem_pending_q[o_mem_req_id] && f_mem_in_ddr &&
        (f_mem_own ? (f_mem_in_table && o_mem_req_write == (o_mem_req_id == ID_BITS'(EVICT_ID)) &&
                      o_mem_req_mask == {LINE_BYTES{o_mem_req_write}}) :
         (!f_mem_in_table && i_home_req_valid &&
          {o_mem_req_write, o_mem_req_addr, o_mem_req_id, o_mem_req_mask} ==
          {i_home_req_write, i_home_req_addr, i_home_req_id, i_home_req_mask} &&
          o_mem_req_data == i_home_req_data)));
    // The watched tag line, which is any tag line, is read only after this
    // module wrote it since reset, and not while its write is outstanding.
    f_ok_fetch = !(o_mem_req_valid && o_mem_req_id == ID_BITS'(FETCH_ID) && f_mem_t == f_t) ||
        (f_written_q && !(f_mem_pending_q[EVICT_ID] && f_evict_t_q == f_t));
    f_ok_fifo = 32'(fifo_count_q) <= NSlots;
    // No home request is taken before the reset sweep ends.
    f_ok_accept = !home_accept || ready_q;
  end
  // Memory offers persist until accepted. A selected buffered slot responds next cycle.
  // An idle engine starts the queued head. The fair timer bounds response time between resets.
  //
  // F_TAGCTL_NOMINAL narrows the environment: no reset after the first, no
  // error, no refused request, the memory always ready and answering
  // something whenever a request is outstanding, a tag-line request within
  // three cycles, and home requests for two arbitrary memory lines only, the
  // watched one and f_other.
  localparam logic [1:0] FTrFifo = 2'd0;
  localparam logic [1:0] FTrEng  = 2'd1;
  localparam logic [1:0] FTrRel  = 2'd2;
  localparam logic [1:0] FTrOut  = 2'd3;
  logic [7:0] f_fetch_age_q, f_evict_age_q;
`ifdef F_TAGCTL_FAIR
`ifndef F_TAGCTL_JOINT
  (* anyseq *) logic f_tr_pick;
  logic f_tr_valid_q;
  logic [SlotBits-1:0] f_tr_slot_q;
  logic [ID_BITS-1:0] f_tr_id_q;
  logic [1:0] f_tr_phase_q;
  logic [7:0] f_tr_age_q;
  logic [1:0] f_tr_mem_age_q;
  logic [1:0] f_tr_rel_age_q;
  logic [SlotCount-1:0] f_tr_lost_q;
`endif
`endif
`ifdef F_TAGCTL_NOMINAL
  (* anyconst *) logic [LineIdxBits-1:0] f_other;
`endif
  always_ff @(posedge i_clk) begin
    f_fetch_age_q <= (i_rst || !f_mem_pending_q[FETCH_ID]) ? 8'd0 : f_fetch_age_q + 8'd1;
    f_evict_age_q <= (i_rst || !f_mem_pending_q[EVICT_ID]) ? 8'd0 : f_evict_age_q + 8'd1;
`ifdef F_TAGCTL_NOMINAL
    if (f_past_valid) assume (!i_rst);
    assume (i_mem_req_ready && !i_mem_resp_error);
    if (f_mem_pending_q != '0) assume (i_mem_resp_valid);
    assume (f_fetch_age_q < 8'd3 && f_evict_age_q < 8'd3);
    if (i_home_req_valid) assume (!req_bad && (req_line == f_line || req_line == f_other));
`endif
`ifdef F_TAGCTL_FAIR
    // A fair memory: always ready, answering something whenever a request
    // is outstanding, and a tag-line request within three cycles.
    assume (i_mem_req_ready);
    if (f_mem_pending_q != '0) assume (i_mem_resp_valid);
    assume (f_fetch_age_q < 8'd3 && f_evict_age_q < 8'd3);
`ifndef F_TAGCTL_JOINT
    // For the end-to-end request timer, time only external memory replies for
    // the chosen request's ID (never constrain the controller's seen_q).
    if (f_tr_valid_q && f_mem_pending_q[f_tr_id_q]) assume (f_tr_mem_age_q < 2'd3);
`endif
`endif
  end
  // Bounded response under the fair memory, in four steps.
  //
  // The engine leaves a state it waits in within a fixed number of cycles,
  // passes through every other state in one, and removes at most one
  // all-clear occupant for an operation (f_ok_stay).
  //
  // So the age of the operation in the engine, f_age_q, is never more than
  // the latest cycle at which its state can be entered plus the cycles
  // spent there, and an operation ends within FOpBound cycles (f_ok_op).
  //
  // So an arbitrary queued operation, f_w_*, reaches the engine in time:
  // its age, the rest of the operation in the engine and a full turn for
  // each operation ahead of it never add up to more than FPopBound
  // (f_ok_pop).
  //
  // Finally, f_tr_* times an arbitrary accepted home request all the way
  // from home_accept through the queue, the engine, its memory reply and
  // the release arbiter to o_home_resp_valid with its matching id, within
  // FRespBound cycles (f_ok_resp_bound, for NSlots <= 3 where a released
  // lower slot cannot re-enter release_ready within two cycles).
  localparam int unsigned FOpBound = 36;
  localparam int unsigned FTurn = FOpBound + 2;
  localparam int unsigned FPopBound = FOpBound + (NSlots - 1) * FTurn + 2;
  localparam int unsigned FRelBound = NSlots;
  localparam int unsigned FRespBound = FPopBound + FOpBound + FRelBound;
  logic [7:0] f_stay_q, f_age_q, f_w_age_q;
  logic f_folded_q;
`ifdef F_TAGCTL_FAIR
`ifndef F_TAGCTL_JOINT
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_tr_valid_q <= 1'b0;
      f_tr_age_q <= 8'd0;
      f_tr_mem_age_q <= 2'd0;
      f_tr_rel_age_q <= 2'd0;
      f_tr_lost_q <= '0;
    end else if (f_tr_valid_q) begin
      if (o_home_resp_valid && o_home_resp_id == f_tr_id_q) begin
        f_tr_valid_q <= 1'b0;
        f_tr_age_q <= 8'd0;
        f_tr_mem_age_q <= 2'd0;
        f_tr_rel_age_q <= 2'd0;
        f_tr_lost_q <= '0;
      end else begin
        f_tr_age_q <= f_tr_age_q + 8'd1;
        f_tr_mem_age_q <= (!f_mem_pending_q[f_tr_id_q] ||
                           (i_mem_resp_valid && i_mem_resp_id == f_tr_id_q)) ?
            2'd0 : f_tr_mem_age_q + 2'd1;
        unique case (f_tr_phase_q)
          FTrFifo: begin
            if (fifo_pop && f_w_ahead_q == '0) f_tr_phase_q <= FTrEng;
          end
          FTrEng: begin
            if (fin && cur_slot_q == f_tr_slot_q) begin
              f_tr_phase_q <= FTrRel;
              f_tr_rel_age_q <= 2'd0;
              f_tr_lost_q <= '0;
            end
          end
          FTrRel: begin
            if (release_any && release_slot == f_tr_slot_q) begin
              f_tr_phase_q <= FTrOut;
            end else begin
              f_tr_rel_age_q <= f_tr_rel_age_q + 2'd1;
              if (release_any) f_tr_lost_q[release_slot] <= 1'b1;
            end
          end
          default: ;
        endcase
      end
    end else begin
      f_tr_age_q <= 8'd0;
      f_tr_mem_age_q <= 2'd0;
      f_tr_rel_age_q <= 2'd0;
      f_tr_lost_q <= '0;
      if (home_accept && ((req_bad && f_tr_pick) || (!req_bad && !f_w_valid_q && f_pick))) begin
        f_tr_valid_q <= 1'b1;
        f_tr_slot_q <= f_req_slot;
        f_tr_id_q <= i_home_req_id;
        f_tr_phase_q <= req_bad ? FTrRel : FTrFifo;
      end
    end
  end
`endif
`endif
  always_ff @(posedge i_clk) begin
    f_stay_q <= (i_rst || state_d != state_q) ? 8'd0 : f_stay_q + 8'd1;
    if (i_rst || state_q == StIdle) f_folded_q <= 1'b0;
    else if (state_q == StFoldWrite) f_folded_q <= 1'b1;
    f_age_q   <= (i_rst || state_q == StIdle || state_q == StSweep) ? 8'd0 : f_age_q + 8'd1;
    f_w_age_q <= (i_rst || !f_w_valid_q) ? 8'd0 : f_w_age_q + 8'd1;
  end
  wire f_ok_stay = !(state_q == StFoldRead && f_folded_q) &&
      ((state_q == StDecide) ? (f_stay_q <= 8'd8) :
       (state_q == StFetch) ? (f_stay_q <= 8'd10) :
       (state_q == StIdle || state_q == StSweep) ? 1'b1 : (f_stay_q == 8'd0));
  wire f_engine_active = state_q != StIdle && state_q != StSweep;
  logic [7:0] f_entry;
  always_comb begin
    case (state_q)
      StLook: f_entry = f_folded_q ? 8'd13 : 8'd0;
      StDecide: f_entry = f_folded_q ? 8'd14 : 8'd1;
      StFoldRead: f_entry = 8'd10;
      StFoldWrite: f_entry = 8'd11;
      StRead: f_entry = 8'd12;
      StFetch: f_entry = f_folded_q ? 8'd23 : 8'd10;
      StInstall: f_entry = f_folded_q ? 8'd34 : 8'd21;
      default: f_entry = 8'd0;
    endcase
  end
  wire f_ok_op = !f_engine_active || (f_age_q <= f_entry + f_stay_q && f_age_q <= 8'(FOpBound));
  wire [31:0] f_engine_rest = (f_engine_active && f_age_q < 8'(FOpBound)) ?
      32'(FOpBound) - 32'(f_age_q) : 32'd0;
  wire f_ok_pop = !f_w_valid_q ||
      (32'(f_w_age_q) + f_engine_rest + 32'(f_w_ahead_q) * FTurn + 32'd2 <= FPopBound);
`ifdef F_TAGCTL_FAIR
`ifndef F_TAGCTL_JOINT
  logic [7:0] f_tr_rem;
  logic [7:0] f_tr_eng_rest;
  logic f_ok_resp_bound;
  logic [1:0] f_tr_lost_cnt;
  assign f_tr_eng_rest = (f_engine_active && f_age_q < 8'(FOpBound)) ?
      (8'(FOpBound) - f_age_q) : 8'd0;
  always_comb begin
    f_tr_rem = 8'd0;
    unique case (f_tr_phase_q)
      FTrFifo:
      f_tr_rem = f_tr_eng_rest + (f_w_ahead_q[1] ? 8'(2 * FTurn) : 8'd0) +
          (f_w_ahead_q[0] ? 8'(FTurn) : 8'd0) + 8'(2 + FOpBound + FRelBound);
      FTrEng: f_tr_rem = f_tr_eng_rest + 8'(FRelBound);
      FTrRel:
      f_tr_rem = ((f_tr_rel_age_q <= 2'(NSlots - 1)) ?
                  8'(2'(NSlots - 1) - f_tr_rel_age_q) : 8'd0) + 8'd1;
      default: f_tr_rem = 8'd0;
    endcase
    f_tr_lost_cnt = 2'd0;
    for (int s = 0; s < int'(SlotCount); s++) f_tr_lost_cnt += 2'(f_tr_lost_q[s]);
    f_ok_resp_bound = 1'b1;
    // Pending home ids and external memory replies match live slots and seen_q.
    for (int s = 0; s < int'(NSlots); s++) begin
      if (f_home_pending_q[s] != (busy_q[s] || (o_home_resp_valid && f_resp_slot == SlotBits'(s))))
        f_ok_resp_bound = 1'b0;
      if (f_mem_pending_q[id_of(SlotBits'(s))] != (busy_q[s] && !seen_q[s])) f_ok_resp_bound = 1'b0;
    end
    if (f_tr_valid_q) begin
      if (!home_id_ok(f_tr_id_q) || f_tr_id_q != id_of(f_tr_slot_q)) f_ok_resp_bound = 1'b0;
      if ({1'b0, f_tr_age_q} + {1'b0, f_tr_rem} > 9'(FRespBound)) f_ok_resp_bound = 1'b0;
      if (f_tr_phase_q == FTrOut) begin
        if (!(o_home_resp_valid && o_home_resp_id == f_tr_id_q)) f_ok_resp_bound = 1'b0;
      end else begin
        if (!busy_q[f_tr_slot_q] || !f_home_pending_q[f_tr_slot_q]) f_ok_resp_bound = 1'b0;
        if (o_home_resp_valid && o_home_resp_id == f_tr_id_q) f_ok_resp_bound = 1'b0;
        unique case (f_tr_phase_q)
          FTrFifo: begin
            if (done_q[f_tr_slot_q] || !f_w_valid_q || f_tr_age_q != f_w_age_q)
              f_ok_resp_bound = 1'b0;
            if (f_w_op_q[OpBits-1-:SlotBits] != f_tr_slot_q) f_ok_resp_bound = 1'b0;
            if (f_mem_pending_q[f_tr_id_q] &&
                (f_tr_age_q >= 8'd3 || {6'd0, f_tr_mem_age_q} != f_tr_age_q))
              f_ok_resp_bound = 1'b0;
            if (seen_q[f_tr_slot_q] != !f_mem_pending_q[f_tr_id_q]) f_ok_resp_bound = 1'b0;
          end
          FTrEng: begin
            if (done_q[f_tr_slot_q] || !f_engine_active || cur_slot_q != f_tr_slot_q)
              f_ok_resp_bound = 1'b0;
            if ((state_q == StLook && !f_folded_q) ? (f_tr_age_q < 8'd1) : (f_tr_age_q < 8'd2))
              f_ok_resp_bound = 1'b0;
            if (f_mem_pending_q[f_tr_id_q] &&
                (f_tr_age_q >= 8'd3 || {6'd0, f_tr_mem_age_q} != f_tr_age_q))
              f_ok_resp_bound = 1'b0;
            if (seen_q[f_tr_slot_q] != !f_mem_pending_q[f_tr_id_q]) f_ok_resp_bound = 1'b0;
          end
          FTrRel: begin
            if (!done_q[f_tr_slot_q] || f_mem_pending_q[f_tr_id_q] || !seen_q[f_tr_slot_q])
              f_ok_resp_bound = 1'b0;
            if (32'(f_tr_rel_age_q) > NSlots - 1) f_ok_resp_bound = 1'b0;
            if (NSlots <= 3) begin
              if (f_tr_lost_cnt != f_tr_rel_age_q) f_ok_resp_bound = 1'b0;
              for (int s = 0; s < int'(SlotCount); s++) begin
                if (f_tr_lost_q[s]) begin
                  if (32'(s) >= 32'(f_tr_slot_q) || busy_q[s]) f_ok_resp_bound = 1'b0;
                  if (f_tr_rel_age_q == 2'd1 &&
                      !(o_home_resp_valid && f_resp_slot == SlotBits'(s) && f_home_pending_q[s]))
                    f_ok_resp_bound = 1'b0;
                end
              end
            end
          end
          default: ;
        endcase
      end
    end
  end
`endif
`endif

  wire f_all_ok = f_ok_resp && f_ok_read_tag && f_ok_no_tag && f_ok_data && f_ok_root &&
      f_ok_i1 && f_ok_mirror && f_ok_mem && f_ok_fetch && f_ok_fifo && f_ok_accept &&
      f_ok_loc && f_ok_pipe && f_ok_engine && f_ok_deliver && f_ok_order && f_ok_count;
  // The joint proof omits f_ok_read_tag and f_ok_data. Standard tasks check those directly
  // to a bound.
  wire f_joint = f_ok_resp && f_ok_no_tag && f_ok_root && f_ok_i1 && f_ok_mirror && f_ok_mem &&
      f_ok_fetch && f_ok_fifo && f_ok_accept && f_ok_loc && f_ok_pipe && f_ok_engine &&
      f_ok_deliver && f_ok_order && f_ok_count;

  // Cover set tags, set tags after a watched fetch, clear reads after write or reset, write after
  // fetch, eviction, fold, refusal and two ready slots. Also cover a successful bypass.
  logic f_fetched_q, f_set_seen_q, f_reset_since_q;
  wire f_read_checked = o_home_resp_valid && f_exp_valid_q[f_resp_slot] && !o_home_resp_error;
  always_ff @(posedge i_clk) begin
    if (!f_past_valid) begin
      f_set_seen_q <= 1'b0;
      f_reset_since_q <= 1'b0;
    end else begin
      if (!i_rst && f_read_checked && o_home_resp_ctag[f_g]) begin
        f_set_seen_q <= 1'b1;
        f_reset_since_q <= 1'b0;
      end
      if (i_rst && f_set_seen_q) f_reset_since_q <= 1'b1;
    end
    if (i_rst) f_fetched_q <= 1'b0;
    else if (resp_fetch && f_fetch_watch_q && !i_mem_resp_error) f_fetched_q <= 1'b1;

    if (f_past_valid && !i_rst) begin
`ifdef F_TAGCTL_MUTANT
      c_mutant_killed : cover (!f_all_ok);
`else
`ifdef F_TAGCTL_BOUND
      assume (f_joint && f_ok_stay);
      p_bounded_response : assert (f_ok_op && f_ok_pop && f_ok_resp_bound);
`elsif F_TAGCTL_JOINT
`ifdef F_TAGCTL_FAIR
      p_unbounded_set : assert (f_joint && f_ok_stay);
`else
      p_unbounded_set : assert (f_joint);
`endif
`else
      p_resp_owned : assert (f_ok_resp);
      p_read_returns_last_written_tag : assert (f_ok_read_tag);
      p_no_tag_on_error_or_write : assert (f_ok_no_tag);
      p_resp_data_passes : assert (f_ok_data);
      p_root_covers_set_tag : assert (f_ok_root);
      p_root_clear_not_cached : assert (f_ok_i1);
      p_ram_mirror : assert (f_ok_mirror);
      p_mem_request : assert (f_ok_mem);
      p_fetch_written_line_only : assert (f_ok_fetch);
      p_fifo_bound : assert (f_ok_fifo);
      p_tag_in_one_place : assert (f_ok_loc);
      p_engine_view : assert (f_ok_pipe);
      p_engine_answers_record : assert (f_ok_engine);
      p_answer_delivered : assert (f_ok_deliver);
      p_queue_order : assert (f_ok_order);
      p_no_accept_before_ready : assert (f_ok_accept);
      p_queue_count : assert (f_ok_count);
`ifdef F_TAGCTL_FAIR
      p_engine_advances : assert (f_ok_stay);
      p_operation_bounded : assert (f_ok_op);
      p_queue_wait_bounded : assert (f_ok_pop);
      p_request_response_bounded : assert (f_ok_resp_bound);
`endif
`endif
      if (!$past(i_rst)) begin
        if ($past(o_mem_req_valid && !i_mem_req_ready)) begin
          p_mem_request_stays : assert (o_mem_req_valid);
          p_mem_request_stable :
          assert ({o_mem_req_write, o_mem_req_addr, o_mem_req_id, o_mem_req_mask} == $past(
              {o_mem_req_write, o_mem_req_addr, o_mem_req_id, o_mem_req_mask}
          ));
          p_mem_request_data_stable : assert (o_mem_req_data == $past(o_mem_req_data));
        end
        p_release_next_cycle : assert (o_home_resp_valid == $past(release_any || bypass_resp));
        if ($past(state_q == StIdle && !fifo_empty))
          p_operation_starts : assert (state_q == StLook);
`ifndef F_TAGCTL_FAIR
        // The fair model supplies the memory reply before tags settle.
        c_successful_bypass :
        cover ($past(
            bypass_resp
        ) && o_home_resp_valid && !o_home_resp_error && o_home_resp_id == $past(
            i_mem_resp_id
        ));
`endif
      end
      c_read_set : cover (f_read_checked && o_home_resp_ctag[f_g]);
      c_read_set_after_fetch : cover (f_read_checked && o_home_resp_ctag[f_g] && f_fetched_q);
      c_read_clear_after_write :
      cover (f_read_checked && !o_home_resp_ctag[f_g] && f_set_seen_q && !f_reset_since_q);
      c_read_clear_after_reset :
      cover (f_read_checked && !o_home_resp_ctag[f_g] && f_set_seen_q && f_reset_since_q);
      c_write_after_fetch :
      cover (state_q == StInstall && cur_write_q && !base_zero_q && !base_err_q);
      c_evict_write : cover (o_perf_events[4]);
      c_fold : cover (o_perf_events[5]);
      c_refused : cover (o_home_resp_valid && f_bad_q[f_resp_slot] && o_fatal);
      c_two_ready_slots : cover ((release_ready & (release_ready - SlotCount'(1))) != '0);
`ifdef F_TAGCTL_FAIR
`ifndef F_TAGCTL_JOINT
      c_tr_good_read :
      cover (f_tr_valid_q && f_tr_phase_q == FTrOut &&
             f_tr_id_q == ID_BITS'(1) && o_home_resp_valid &&
             o_home_resp_id == f_tr_id_q && !o_home_resp_error);
`endif
`endif
`endif
    end
  end
`endif

endmodule : frost_tag_controller
