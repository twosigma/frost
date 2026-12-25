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

/*
  Memory event log for verif/smp/order_check.py (simulation only). One instance
  is bound to each L1D, one to the coherence home and one to each store write
  buffer. Together they write one JSON object per line to the file that
  +frost_smp_trace=<path> names, and nothing without that argument.
  EVENT_FIELDS in order_check.py lists the events and their fields. An instance
  connects the ports of its own site; the others stay idle.

  Versions. The stores to each 32-byte sector are numbered from 1 in the order
  in which they become visible to other agents: an L1D store when its array
  write commits, and a write through the home when the home takes the write's
  result from its engine. The home holds the sector until then or longer, so no
  other agent's access comes between the engine's write and its version. A write
  with no byte has no event.

  Windows. A read logs the first and the last version that it may have seen. The
  first is the version when the read was accepted. The last is the version one
  cycle after its answer was accepted. Instances run in an unspecified order
  within a clock edge, so both use the version that the sector had before the
  current edge.

  An L1D logs loads, LRs, stores, cbo.zero halves, AMOs and SCs. The home logs
  page walks, instruction line reads, DMA, and the line accesses of the vector
  memory unit and the misaligned-access engine. It also logs each cache-block
  operation, once for each home line of the block, when its answer is accepted.
  No store to the line becomes visible between the operation's probes and that
  answer.
  A load that takes its value from the store queue or the load queue's L0 cache
  makes no L1D access and has no event. Reads and SCs that end in an access
  fault have no event either.

  The home's open event gives the bytes of its lines. A store write buffer's
  instance logs only its open event, which marks the log: the buffer merges and
  drops stores, so the core's stores cannot be matched to its instructions.

  Each instance logs an open event when it leaves reset and nothing before that.
  The checker takes one run from reset per log. The clock period must be at
  least one time unit, because the log and the windows use $time.
*/
`ifndef SYNTHESIS
`include "coherence_types.svh"

// State that all instances share: the log file (0 when there is none), its
// number of events, and for each sector with a store its version, the time of
// its last store and its version before that time.
int smp_trace_file;
int unsigned smp_trace_events;
int unsigned smp_trace_version[longint unsigned];
int unsigned smp_trace_earlier[longint unsigned];
longint unsigned smp_trace_changed[longint unsigned];

// The version that a sector had before the current time step.
function automatic int unsigned smp_trace_settled(input longint unsigned sector);
  if (!smp_trace_version.exists(sector)) return 0;
  if (smp_trace_changed[sector] == $time) return smp_trace_earlier[sector];
  return smp_trace_version[sector];
endfunction

// Number one more visible store to a sector.
function automatic int unsigned smp_trace_advance(input longint unsigned sector);
  smp_trace_earlier[sector] = smp_trace_settled(sector);
  smp_trace_changed[sector] = $time;
  smp_trace_version[sector] = smp_trace_version.exists(sector) ? smp_trace_version[sector] + 1 : 1;
  return smp_trace_version[sector];
endfunction

module frost_smp_trace #(
    // The L1D's hart, or -1 on the home, where each request names its hart.
    parameter int HART = 0,
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned TAG_BITS = 7,
    // The home's D_DATA_LATE: write data and mask follow their header by one
    // cycle, on i_d.
    parameter bit D_DATA_LATE = 1'b0,
    // The home's line bytes, which its open event gives, and its engine count.
    // Other instances leave the bytes at zero.
    parameter int unsigned LINE_BYTES = 0,
    parameter int unsigned RESULTS = 1,
    // Set on the instance of a store write buffer.
    parameter bit STORE_WBUF = 1'b0
) (
    input logic i_clk,
    input logic i_rst,

    // L1D: an accepted read (kind 0 load, 1 LR, 2 AMO; the size is a power of
    // two) and its accepted answer, an aligned doubleword.
    input logic i_read_valid = 1'b0,
    input logic [2:0] i_read_id = '0,
    input logic [1:0] i_read_kind = '0,
    input logic [2:0] i_read_size = '0,
    input logic [TAG_BITS-1:0] i_read_tag = '0,
    input logic [ADDR_WIDTH-1:0] i_read_addr = '0,
    input logic i_answer_valid = 1'b0,
    input logic [2:0] i_answer_id = '0,
    input logic [63:0] i_answer_data = '0,
    input logic i_answer_error = 1'b0,

    // L1D: a store that enters the store buffer, and a store record whose array
    // write commits. The record holds the next i_record_stores accepted stores,
    // or the upper half of the last cbo.zero.
    input logic i_store_valid = 1'b0,
    input logic [ADDR_WIDTH-1:0] i_store_addr = '0,
    input logic [7:0] i_store_mask = '0,
    input logic [63:0] i_store_data = '0,
    input logic i_store_zero = 1'b0,
    input logic [TAG_BITS-1:0] i_store_tag = '0,
    input logic i_record_valid = 1'b0,
    input logic [ADDR_WIDTH-1:0] i_record_addr = '0,
    input logic [5:0] i_record_stores = '0,
    input logic i_record_upper_zero = 1'b0,

    // L1D: an accepted SC, its failure, and the array write of an AMO or a
    // successful SC.
    input logic i_sc_valid = 1'b0,
    input logic [ADDR_WIDTH-1:0] i_sc_addr = '0,
    input logic [2:0] i_sc_size = '0,
    input logic [TAG_BITS-1:0] i_sc_tag = '0,
    input logic i_sc_failed = 1'b0,
    input logic i_atomic_valid = 1'b0,
    input logic i_atomic_sc = 1'b0,
    input logic [ADDR_WIDTH-1:0] i_atomic_addr = '0,
    input logic [7:0] i_atomic_mask = '0,
    input logic [63:0] i_atomic_data = '0,
    input logic [TAG_BITS-1:0] i_atomic_tag = '0,

    // Home: the requests accepted at its two D ports, the results that it takes
    // from its engines, and an accepted answer.
    input logic i_d_valid = 1'b0,
    input logic [ADDR_WIDTH+311:0] i_d = '0,
    input logic i_fast_valid = 1'b0,
    input logic [ADDR_WIDTH+311:0] i_fast_d = '0,
    input logic [RESULTS-1:0] i_result_take = '0,
    input logic [RESULTS-1:0][ADDR_WIDTH+274:0] i_result = '0,
    input logic i_g_valid = 1'b0,
    input logic [ADDR_WIDTH+274:0] i_g = '0
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  typedef logic [ADDR_WIDTH-1:0] address_t;

  localparam logic [1:0] ReadLR = 1, ReadAMO = 2;

  // An L1D access, within one aligned doubleword.
  typedef struct packed {
    address_t addr;
    logic [7:0] mask;
    logic [63:0] data;
    logic [TAG_BITS-1:0] tag;
    logic [63:0] accepted;
  } access_t;

  // A home request, a whole sector.
  typedef struct packed {
    logic [3:0] opcode;
    address_t addr;
    logic [31:0] mask;
    logic [255:0] data;
    logic [63:0] accepted;
    logic [31:0] version;
  } request_t;

  // The functions below run once per clock edge and update this state in
  // statement order.
  //
  // This instance's path.
  string site;
  // An answered read, which waits one cycle for the last version of its window.
  string closing;
  longint unsigned closing_time, closing_sector;
  // L1D reads by id, with their kind and first version.
  access_t reads[8];
  logic [1:0] read_kind[8];
  int unsigned read_version[8];
  // The accepted L1D stores that are not visible yet, oldest first, and the
  // last cbo.zero to become visible.
  access_t stores[$];
  logic store_is_zero[$];
  logic [ADDR_WIDTH-1:6] zero_block;
  logic [TAG_BITS-1:0] zero_tag;
  longint unsigned zero_accepted;
  // The value that the AMO in progress read, and the SC in progress.
  logic [63:0] amo_old;
  longint unsigned amo_accepted;
  access_t sc;
  // Home requests by source, class and id, and the one whose data is due.
  request_t requests[256];
  logic data_due;
  logic [7:0] data_slot;

  // The home's messages. The log does not use every field.
  /* verilator lint_off UNUSEDSIGNAL */
  coh_d_t d, fast_d;
  coh_g_t g;
  coh_g_t [RESULTS-1:0] taken;
  /* verilator lint_on UNUSEDSIGNAL */
  assign d = i_d;
  assign fast_d = i_fast_d;
  assign g = i_g;
  assign taken = i_result;

  // ===========================================================================
  // The log
  // ===========================================================================
  function automatic longint unsigned sector_of(input address_t address);
    sector_of = 64'(address >> 5);
  endfunction

  function automatic void log_event(input longint unsigned at, input string fields);
    $fwrite(smp_trace_file, "{\"n\":%0d,\"t\":%0d,%s}\n", smp_trace_events, at, fields);
    smp_trace_events++;
  endfunction

  // The fields of an event that carries data.
  function automatic string data_fields(input string kind, input int hart,
                                        input longint unsigned accepted, input address_t address,
                                        input logic [31:0] mask, input logic [255:0] data);
    string who, what;
    who = $sformatf("%s,\"hart\":%0d,\"t0\":%0d", kind, hart, accepted);
    what = $sformatf("\"addr\":\"0x%0h\",\"mask\":\"0x%0h\"", address, mask);
    data_fields = $sformatf("%s,%s,\"data\":\"0x%0h\"", who, what, data);
  endfunction

  function automatic string access_fields(input string kind, input access_t what);
    access_fields =
        data_fields(kind, HART, what.accepted, what.addr, 32'(what.mask), 256'(what.data));
    access_fields = $sformatf("%s,\"tag\":%0d", access_fields, what.tag);
  endfunction

  // Log a store as it becomes visible.
  function automatic void log_store(input address_t address, input string fields);
    int unsigned version;
    version = smp_trace_advance(sector_of(address));
    log_event($time, $sformatf("%s,\"ver\":%0d", fields, version));
  endfunction

  // Log a read once its window has closed.
  function automatic void open_window(input address_t address, input int unsigned version,
                                      input string fields);
    closing = $sformatf("%s,\"v0\":%0d", fields, version);
    closing_time = $time;
    closing_sector = sector_of(address);
  endfunction

  function automatic void close_window();
    int unsigned version;
    version = smp_trace_settled(closing_sector);
    if (closing != "") log_event(closing_time, $sformatf("%s,\"v1\":%0d", closing, version));
    closing = "";
  endfunction

  // ===========================================================================
  // One hart's L1D
  // ===========================================================================
  function automatic access_t make_access(input address_t address, input logic [7:0] mask,
                                          input logic [63:0] data, input logic [TAG_BITS-1:0] tag);
    make_access.addr = address & ~address_t'(7);
    make_access.mask = mask;
    make_access.data = data & byte_enables(mask);
    make_access.tag = tag;
    make_access.accepted = $time;
  endfunction

  function automatic logic [63:0] byte_enables(input logic [7:0] mask);
    for (int i = 0; i < 8; i++) byte_enables[8*i+:8] = {8{mask[i]}};
  endfunction

  function automatic logic [7:0] size_mask(input logic [2:0] offset, input logic [2:0] size);
    size_mask = 8'((9'd1 << (4'd1 << size)) - 9'd1) << offset;
  endfunction

  function automatic void follow_reads();
    access_t answered;
    string   kind;
    if (i_answer_valid && !i_answer_error) begin
      answered = reads[i_answer_id];
      answered.data = i_answer_data & byte_enables(answered.mask);
      if (read_kind[i_answer_id] == ReadAMO) begin
        // An AMO's read appears with its write.
        amo_old = answered.data;
        amo_accepted = answered.accepted;
      end else begin
        kind = "\"ev\":\"load\",\"op\":\"load\"";
        if (read_kind[i_answer_id] == ReadLR) kind = "\"ev\":\"load\",\"op\":\"lr\"";
        open_window(answered.addr, read_version[i_answer_id], access_fields(kind, answered));
      end
    end
    if (i_read_valid) begin
      reads[i_read_id] =
          make_access(i_read_addr, size_mask(i_read_addr[2:0], i_read_size), '0, i_read_tag);
      read_kind[i_read_id] = i_read_kind;
      read_version[i_read_id] = smp_trace_settled(sector_of(i_read_addr));
    end
  endfunction

  // Log one half of a cbo.zero, a whole sector.
  function automatic void log_zero(input logic upper);
    address_t half;
    string fields;
    half   = {zero_block, upper, 5'd0};
    fields = data_fields("\"ev\":\"store\",\"op\":\"zero\"", HART, zero_accepted, half, '1, '0);
    log_store(half, $sformatf("%s,\"tag\":%0d", fields, zero_tag));
  endfunction

  function automatic void follow_stores();
    access_t store;
    if (i_record_valid) begin
      for (int i = 0; i < int'(i_record_stores); i++) begin
        p_record_store :
        assert (stores.size() != 0 && sector_of(stores[0].addr) == sector_of(i_record_addr))
        else $error("frost_smp_trace: a store record holds a store that was not accepted");
        store = stores.pop_front();
        if (store_is_zero.pop_front()) begin
          zero_block = store.addr[ADDR_WIDTH-1:6];
          zero_tag = store.tag;
          zero_accepted = store.accepted;
          log_zero(1'b0);
        end else if (store.mask != 0) begin
          log_store(store.addr, access_fields("\"ev\":\"store\",\"op\":\"store\"", store));
        end
      end
      if (i_record_upper_zero) log_zero(1'b1);
    end
    if (i_store_valid) begin
      stores.push_back(make_access(i_store_addr, i_store_mask, i_store_data, i_store_tag));
      store_is_zero.push_back(i_store_zero);
    end
  endfunction

  function automatic void follow_atomics();
    access_t written;
    string   kind;
    if (i_atomic_valid) begin
      written = make_access(i_atomic_addr, i_atomic_mask, i_atomic_data, i_atomic_tag);
      written.accepted = i_atomic_sc ? sc.accepted : amo_accepted;
      kind = $sformatf("\"ev\":\"amo\",\"old\":\"0x%0h\"", amo_old);
      if (i_atomic_sc) kind = "\"ev\":\"sc\",\"ok\":1";
      log_store(written.addr, access_fields(kind, written));
    end
    if (i_sc_failed) log_event($time, {access_fields("\"ev\":\"sc\",\"ok\":0", sc), ",\"ver\":0"});
    if (i_sc_valid) sc = make_access(i_sc_addr, size_mask(i_sc_addr[2:0], i_sc_size), '0, i_sc_tag);
  endfunction

  // ===========================================================================
  // The coherence home
  // ===========================================================================
  // The line clients' ids are the misaligned-access engine's two, then the
  // vector memory unit's.
  function automatic string source_of(input logic [3:0] opcode, input logic [1:0] src,
                                      input logic [3:0] id);
    if (opcode == coherence_pkg::ReadOnceIF) return "if";
    if (opcode == coherence_pkg::ReadOncePTW) return "ptw";
    if (src > 2'd1) return "dma";
    return id < 4'd2 ? "ma" : "vmu";
  endfunction

  function automatic void accept(input logic [7:0] slot, input logic [3:0] opcode,
                                 input address_t addr, input logic [31:0] mask,
                                 input logic [255:0] data);
    requests[slot].opcode = opcode;
    requests[slot].addr = addr;
    requests[slot].mask = mask;
    requests[slot].data = data;
    requests[slot].accepted = $time;
    requests[slot].version = smp_trace_settled(sector_of(addr));
  endfunction

  function automatic void log_cache_block(input string op, input int hart, input address_t block,
                                          input longint unsigned accepted);
    string who;
    who = $sformatf("\"ev\":\"cmo\",\"op\":\"%s\",\"hart\":%0d", op, hart);
    log_event($time, $sformatf("%s,\"addr\":\"0x%0h\",\"t0\":%0d", who, block, accepted));
  endfunction

  function automatic void answer(input logic [7:0] slot, input logic [255:0] data);
    // A read or a cache-block operation needs no write data.
    /* verilator lint_off UNUSEDSIGNAL */
    request_t request;
    /* verilator lint_on UNUSEDSIGNAL */
    address_t sector;
    int hart;
    string src, kind;
    request = requests[slot];
    sector = request.addr & ~address_t'(31);
    hart = slot[7] ? -1 : int'(slot[7:6]);
    src = $sformatf("\"src\":\"%s\"", source_of(request.opcode, slot[7:6], slot[3:0]));
    case (request.opcode)
      coherence_pkg::ReadOnceIF, coherence_pkg::ReadOncePTW, coherence_pkg::DMARead: begin
        kind = {"\"ev\":\"read\",", src};
        open_window(sector, request.version, data_fields(
                    kind, hart, request.accepted, sector, '1, data));
      end
      coherence_pkg::CleanBlock: log_cache_block("clean", hart, request.addr, request.accepted);
      coherence_pkg::FlushBlock: log_cache_block("flush", hart, request.addr, request.accepted);
      coherence_pkg::InvalBlock: log_cache_block("inval", hart, request.addr, request.accepted);
      default: ;
    endcase
  endfunction

  // A write is visible once the home takes its engine's result.
  function automatic void take_result(input logic [7:0] slot);
    address_t sector;
    string kind;
    if (requests[slot].opcode != coherence_pkg::DMAWrite || requests[slot].mask == 0) return;
    sector = requests[slot].addr & ~address_t'(31);
    kind = $sformatf("\"ev\":\"write\",\"src\":\"%s\"",
                     source_of(requests[slot].opcode, slot[7:6], slot[3:0]));
    log_store(sector, data_fields(
              kind,
              slot[7] ? -1 : int'(slot[7:6]),
              requests[slot].accepted,
              sector,
              requests[slot].mask,
              requests[slot].data
              ));
  endfunction

  // The slot of a message is its q field without the epoch.
  function automatic void follow_requests();
    if (data_due) begin
      requests[data_slot].mask = d.mask;
      requests[data_slot].data = d.wdata;
    end
    data_due = 1'b0;
    for (int i = 0; i < int'(RESULTS); i++)
    if (i_result_take[i] && !taken[i].error) take_result(taken[i].q[8:1]);
    if (i_g_valid && !g.error) answer(g.q[8:1], g.data);
    if (i_d_valid) begin
      accept(d.q[8:1], d.opcode, d.addr, d.mask, d.wdata);
      // The fast port carries no write.
      data_due  = D_DATA_LATE && d.opcode == coherence_pkg::DMAWrite;
      data_slot = d.q[8:1];
    end
    if (i_fast_valid) accept(fast_d.q[8:1], fast_d.opcode, fast_d.addr, fast_d.mask, fast_d.wdata);
  endfunction

  // ===========================================================================
  // Every clock edge
  // ===========================================================================
  // Registers power up arbitrary, so the log starts at the end of a reset.
  bit in_reset_q, running_q;

  function automatic void start();
    string fields;
    stores.delete();
    store_is_zero.delete();
    data_due = 1'b0;
    fields   = $sformatf("\"ev\":\"open\",\"schema\":1,\"site\":\"%s\",\"hart\":%0d", site, HART);
    if (LINE_BYTES != 0) fields = $sformatf("%s,\"line_bytes\":%0d", fields, LINE_BYTES);
    if (STORE_WBUF) fields = {fields, ",\"store_wbuf\":1"};
    log_event($time, fields);
  endfunction

  always_ff @(posedge i_clk)
    if (smp_trace_file != 0) begin
      close_window();
      in_reset_q <= i_rst;
      running_q  <= !i_rst && (in_reset_q || running_q);
      if (!i_rst && in_reset_q) start();
      if (!i_rst && (in_reset_q || running_q)) begin
        follow_reads();
        follow_stores();
        follow_atomics();
        follow_requests();
      end
    end

  initial site = $sformatf("%m");
  initial begin
    string path;
    if ($value$plusargs("frost_smp_trace=%s", path)) begin
      if (smp_trace_file == 0) smp_trace_file = $fopen(path, "w");
      if (smp_trace_file == 0) $fatal(1, "frost_smp_trace: cannot write %s", path);
    end
  end

  final
    if (smp_trace_file != 0) begin
      close_window();
      $fflush(smp_trace_file);
    end
endmodule : frost_smp_trace

`ifdef FROST_SMP_TRACE_BIND
// The hart number of an L1D, as an expression in the scope of coherence_l1d.
`ifndef FROST_SMP_TRACE_HART
`define FROST_SMP_TRACE_HART 0
`endif

bind coherence_l1d frost_smp_trace #(
    .HART(`FROST_SMP_TRACE_HART),
    .ADDR_WIDTH(ADDR_WIDTH),
    .TAG_BITS(TAG_BITS)
) smp_trace (
    .i_clk(i_clk),
    .i_rst(i_rst),
    .i_read_valid(i_read_valid),
    .i_read_id(i_read_id),
    .i_read_kind(i_read_kind),
    .i_read_size(i_read_size),
    .i_read_tag(i_read_tag),
    .i_read_addr(i_address),
    .i_answer_valid(o_read_valid && i_read_ready),
    .i_answer_id(o_read_id),
    .i_answer_data(o_read_data),
    .i_answer_error(o_read_error),
    .i_store_valid(store_push),
    .i_store_addr(i_address),
    .i_store_mask(i_write_mask),
    .i_store_data(i_write_data),
    .i_store_zero(i_write_zero),
    .i_store_tag(i_write_tag),
    .i_record_valid(store_pop),
    .i_record_addr(store_addr[store_head_index]),
    .i_record_stores(store_contributors[store_head_index]),
    .i_record_upper_zero(store_zero[store_head_index] && store_twin[store_head_index]),
    .i_sc_valid(i_sc_valid && o_sc_ready),
    .i_sc_addr(i_sc_address),
    .i_sc_size(i_sc_size),
    .i_sc_tag(i_sc_tag),
    .i_sc_failed(o_sc_result_valid && i_sc_result_ready && !o_sc_success && !o_sc_error),
    .i_atomic_valid(write_commit && retiring.op == AtomicWriteOp),
    .i_atomic_sc(atomic_sc_q),
    .i_atomic_addr(atomic_addr_q),
    .i_atomic_mask(atomic_mask_q[8*atomic_addr_q[4:3]+:8]),
    .i_atomic_data(atomic_data_q[64*atomic_addr_q[4:3]+:64]),
    .i_atomic_tag(atomic_tag_q)
);

bind coherence_home frost_smp_trace #(
    .HART(-1),
    .ADDR_WIDTH(ADDR_WIDTH),
    .D_DATA_LATE(D_DATA_LATE),
    .LINE_BYTES(LINE_BYTES),
    .RESULTS(RESULTS)
) smp_trace (
    .i_clk(i_clk),
    .i_rst(i_rst),
    .i_d_valid(i_d_valid && o_d_ready),
    .i_d(i_d),
    .i_fast_valid(i_fast_valid && o_fast_ready),
    .i_fast_d(i_fast_d),
    .i_result_take(engine_result_ready),
    .i_result(engine_result_payload),
    .i_g_valid(o_g_valid && i_g_ready),
    .i_g(o_g)
);

bind store_wbuf frost_smp_trace #(
    .HART(-1),
    .STORE_WBUF(1'b1)
) smp_trace (
    .i_clk(i_clk),
    .i_rst(!i_rst_n)
);
`endif
`endif
