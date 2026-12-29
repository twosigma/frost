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

// Two retired loads with one register each. The reference schedules
// only bus transactions and register writes. It never reads the DUT's
// writeback state. The two masks may hold independently. A later load
// of the same register must wait for the earlier write.
module vec_vmu_writeback_formal #(
    localparam int unsigned VmtBits = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned VLEN = 128
) (
    input logic clk,
    input logic same_reg,
    input logic allow_reply,
    input logic choose_second,
    input logic [2:0] release0,
    input logic [2:0] release1,
    input logic [255:0] data,
    input logic return_one_first,
    input logic alias_other,
    input logic [1:0] reuse_delay,
    input logic [255:0] reuse_data
);
  // Check context reuse independently of the two-load arbitration model.
  vec_vmu_peer_formal reuse (
      .clk(clk),
      .return_one_first(return_one_first),
      .alias_other(alias_other),
      .delay(reuse_delay),
      .data(reuse_data)
  );

  logic [4:0] cycle = 0;
  wire reset = cycle == 0;
  logic [1:0] accepts, sends;
  logic shared;
  logic [3:0] until0, until1;
  logic [1:0] sent, returned, selected, written, released;
  logic [1:0][3:0] ids;
  logic [1:0][127:0] expected;
  wire offer = !reset && accepts < 2;
  wire high = accepts[0];
  wire [6:0] sector = high ? 7'd8 : 7'd4;
  wire [4:0] vd = high && !shared ? 5'd5 : 5'd4;
  wire [riscv_pkg::VmtPpnBits-1:0] ppn = '0;
  wire [1:0] held = {accepts == 2 && cycle < until1, accepts != 0 && cycle < until0};
  wire [1:0] pending = sent & ~returned;
  wire resp = cycle >= 7 && (|pending) && (allow_reply || cycle >= 10);
  wire second = pending[1] && (choose_second || !pending[0]);
  wire [1:0] arriving = resp ? 2'b01 << second : 2'd0;
  wire [3:0] id_q = ids[second];
  logic wait_memory, ready, idle, done, release_vmt, store, fatal, read_reg, write_reg, req, slot;
  logic [4:0] wa;
  logic [VLEN-1:0] wd;
  logic [VLEN/8-1:0] be;
  logic [3:0] req_id;
  logic [31:0] req_mask;
  logic [riscv_pkg::PhysAddrBits-1:0] req_addr;
  logic [VmtBits-1:0] free_entry;

  vec_vmu #(
      .VLEN(VLEN),
      .PREDECODED_MASK(1),
      .FAST_TURN(1),
      .EARLY_LOAD(1),
      .STRIDE_SPAN(1)
  ) dut (
      .i_clk(clk),
      .i_rst(reset),
      .i_fatal_stop(1'b0),
      .i_cmd_valid(offer),
      .i_ppn0(ppn),
      .i_ppn1('0),
      .i_page_offset({sector, high, 4'b0}),
      .i_first_elem('0),
      .i_last_elem(16'd15),
      .i_eew_log2(2'd0),
      .i_run_sector(1'b0),
      .i_stride2(1'b0),
      .i_cancel_run(1'b0),
      .i_row_stride('0),
      .i_row_count(16'd1),
      .i_active_mask('1),
      .i_is_store(1'b0),
      .i_vd_vs3(vd),
      .i_reg_mask(32'd1 << vd),
      .i_vmt_idx(VmtBits'(high)),
      .i_free_vmt_on_done(1'b1),
      .i_wb_hold(held),
      .o_accept_ctx(slot),
      .i_seg0({1'b1, ppn, sector, sector}),
      .i_seg1('0),
      .o_ready(ready),
      .o_idle(idle),
      .o_pmu_wait(wait_memory),
      .o_done(done),
      .o_vmt_done_valid(release_vmt),
      .o_vmt_done_idx(free_entry),
      .o_xr_en(read_reg),
      .i_xr_grant(1'b1),
      .i_xr_data('0),
      .o_xw_en(write_reg),
      .o_xw_addr(wa),
      .o_xw_data(wd),
      .o_xw_be(be),
      .o_lc_req_valid(req),
      .i_lc_req_ready(1'b1),
      .o_lc_req_write(store),
      .o_lc_req_addr(req_addr),
      .o_lc_req_id(req_id),
      .o_lc_req_mask(req_mask),
      .i_lc_resp_valid(resp),
      .i_lc_resp_id(id_q),
      .i_lc_resp_data(data),
      .i_lc_resp_error(1'b0),
      .o_fatal(fatal)
  );

  // A buffered result goes first. Break a tie by lower request ID.
  // A result consumes one slot in the aligner. The write is registered
  // once more before the byte enables reach the register file.
  logic [1:0] aligning, writing, report;
  wire [1:0] eligible = ~held & ~selected & {(!shared || written[0]), 1'b1};
  wire [1:0] queued = returned & eligible;
  wire [1:0] older = queued == 2'b11 ? (ids[0] < ids[1] ? 2'b01 : 2'b10) : queued;
  wire [1:0] take = |aligning ? 2'd0 : (|older ? older : (arriving & eligible));
  // At frame 7 both requests have been sent. An outstanding load
  // is a stall only if there is no candidate for writeback, including
  // the slot that is already presenting its alignment beat.
  wire waiting = (|pending) && !(|aligning) && !(|queued) && !(|(arriving & eligible));

  always @(posedge clk) begin
    if (cycle != 31) cycle <= cycle + 1'b1;
    if (reset) begin
      shared <= same_reg;
      until0 <= 4'd5 + 4'(release0);
      until1 <= 4'd5 + 4'(release1);
      {accepts, sends, sent, returned, selected, written, released} <= 0;
      {aligning, writing, report} <= 0;
    end else begin
      p_status : assert (!fatal && !read_reg && (done == release_vmt));
      if (offer && ready) begin
        p_context : assert (slot == accepts[0]);
        accepts <= accepts + 1'b1;
      end
      if (req) begin
        p_request :
        assert (!store && req_mask == 0 && req_id >= 2 && req_id < 8 && sends < accepts);
        p_order : assert (req_addr == (sends[0] ? 256 : 128));
        if (sends[0]) p_distinct : assert (ids[0] != req_id);
        ids[sends[0]] <= req_id;
        sent[sends[0]] <= 1;
        sends <= sends + 1'b1;
      end
      if (cycle == 7) p_both : assert (&sent);
      if (resp) begin
        returned[second] <= 1;
        expected[second] <= second ? data[255:128] : data[127:0];
      end
      selected <= selected | take;
      aligning <= take;
      writing  <= aligning;
      written  <= written | writing;
      // A retired load enters done on the last write edge. Report
      // the VMT index one cycle after the final enabled byte is written.
      report   <= writing;
      if (cycle >= 7) p_wait : assert (wait_memory == waiting);
      released <= released | report;
      p_date : assert (write_reg == (|writing));
      if (write_reg) begin
        p_register : assert (wa == (writing[1] && !shared ? 5 : 4));
        p_data : assert (&be && wd == expected[writing[1]]);
        p_held : assert ((writing & held) == 0);
      end
      p_release : assert (done == (|report));
      if (done) p_entry : assert (free_entry == VmtBits'(report[1]));
      if (cycle == 21) p_end : assert (idle && &released && &written);
      c_reply : cover (resp && (|(arriving & take)));
      c_queued : cover (resp && (|(queued & take)) && (|(arriving & eligible)));
      c_reverse : cover (shared && returned == 2'b10 && !written[0]);
      c_delayed : cover (returned == 2'b11 && held == 2'b11);
    end
  end
endmodule

// Three aligned one-sector reads use both contexts. A third load
// takes the context freed by the first reply. Its reply precedes
// the last outstanding one. It may write immediately when its old
// register was released, but must wait for a live older writer.
module vec_vmu_peer_formal #(
    localparam int unsigned VmtBits = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned VLEN = 128
) (
    input logic clk,
    input logic return_one_first,
    input logic alias_other,
    input logic [1:0] delay,
    input logic [255:0] data
);
  logic [4:0] cycle = 0;
  wire reset = cycle == 0;
  logic winner, shared;
  logic [1:0] skew, accepts;
  logic [2:0][3:0] ids;
  logic [2:0][127:0] expected;
  wire [4:0] age = cycle - 5'(skew);
  wire offer = !reset && accepts < 3;
  wire [6:0] sector = accepts == 0 ? 7'd4 : accepts == 1 ? 7'd8 : 7'd12;
  wire [4:0] new_reg = (winner ^ shared) ? 5'd5 : 5'd4;
  wire [4:0] vd = accepts == 0 ? 5'd4 : accepts == 1 ? 5'd5 : new_reg;
  wire [riscv_pkg::VmtPpnBits-1:0] ppn = '0;
  wire resp = age == 6 || age == 12 || age == 16;
  wire [1:0] first = {1'b0, winner};
  wire [1:0] other = {1'b0, !winner};
  wire [1:0] arriving = age == 6 ? first : age == 12 ? 2'd2 : other;
  wire [3:0] id_q = ids[arriving];
  logic wait_memory, ready, idle, done, release_vmt, store, fatal, read_reg, write_reg, req, slot;
  logic [4:0] wa;
  logic [VLEN-1:0] wd;
  logic [VLEN/8-1:0] be;
  logic [3:0] req_id;
  logic [31:0] req_mask;
  logic [riscv_pkg::PhysAddrBits-1:0] req_addr;
  logic [VmtBits-1:0] free_entry;

  vec_vmu #(
      .VLEN(VLEN),
      .PREDECODED_MASK(1),
      .FAST_TURN(1),
      .EARLY_LOAD(1),
      .STRIDE_SPAN(1)
  ) dut (
      .i_clk(clk),
      .i_rst(reset),
      .i_fatal_stop(1'b0),
      .i_cmd_valid(offer),
      .i_ppn0(ppn),
      .i_ppn1('0),
      .i_page_offset({sector, 5'b0}),
      .i_first_elem('0),
      .i_last_elem(16'd15),
      .i_eew_log2(2'd0),
      .i_run_sector(1'b0),
      .i_stride2(1'b0),
      .i_cancel_run(1'b0),
      .i_row_stride('0),
      .i_row_count(16'd1),
      .i_active_mask('1),
      .i_is_store(1'b0),
      .i_vd_vs3(vd),
      .i_reg_mask(32'd1 << vd),
      .i_vmt_idx(VmtBits'(accepts)),
      .i_free_vmt_on_done(1'b1),
      .i_wb_hold('0),
      .o_accept_ctx(slot),
      .i_seg0({1'b1, ppn, sector, sector}),
      .i_seg1('0),
      .o_ready(ready),
      .o_idle(idle),
      .o_pmu_wait(wait_memory),
      .o_done(done),
      .o_vmt_done_valid(release_vmt),
      .o_vmt_done_idx(free_entry),
      .o_xr_en(read_reg),
      .i_xr_grant(1'b1),
      .i_xr_data('0),
      .o_xw_en(write_reg),
      .o_xw_addr(wa),
      .o_xw_data(wd),
      .o_xw_be(be),
      .o_lc_req_valid(req),
      .i_lc_req_ready(1'b1),
      .o_lc_req_write(store),
      .o_lc_req_addr(req_addr),
      .o_lc_req_id(req_id),
      .o_lc_req_mask(req_mask),
      .i_lc_resp_valid(resp),
      .i_lc_resp_id(id_q),
      .i_lc_resp_data(data),
      .i_lc_resp_error(1'b0),
      .o_fatal(fatal)
  );

  wire admit = cycle == 1 || cycle == 3 || age == 9;
  wire request = cycle == 3 || cycle == 5 || age == 11;
  wire [1:0] sender = cycle == 3 ? 2'd0 : cycle == 5 ? 2'd1 : 2'd2;
  wire [4:0] last_write = shared ? 5'd21 : 5'd14;
  wire writing = age == 8 || age == 18 || age == last_write;
  wire [1:0] writer = age == 8 ? first : age == 18 ? other : 2'd2;
  wire releasing = age == 9 || age == 19 || age == last_write + 5'd1;
  wire [1:0] freed = age == 9 ? first : age == 19 ? other : 2'd2;

  always @(posedge clk) begin
    if (cycle != 31) cycle <= cycle + 1'b1;
    if (reset) begin
      winner <= return_one_first;
      shared <= alias_other;
      skew <= delay;
      accepts <= 0;
    end else begin
      p_status : assert (!fatal && !read_reg && release_vmt == done);
      p_accept : assert ((offer && ready) == admit);
      if (admit) begin
        p_slot : assert (slot == (accepts == 2 ? winner : accepts[0]));
        accepts <= accepts + 1'b1;
      end
      p_req : assert (req == request);
      if (req) begin
        p_addr :
        assert (!store && req_mask == 0 &&
            req_addr == (sender == 0 ? 128 : sender == 1 ? 256 : 384));
        p_id : assert (req_id >= 2 && req_id < 8);
        if (sender == 1) p_second : assert (req_id != ids[0]);
        if (sender == 2) p_third : assert (req_id != ids[other]);
        ids[sender] <= req_id;
      end
      if (resp) expected[arriving] <= data[127:0];
      p_write : assert (write_reg == writing);
      if (write_reg) begin
        p_register : assert (wa == (writer == 2 ? new_reg : writer == 1 ? 5 : 4));
        p_value : assert (&be && wd == expected[writer]);
      end
      p_done : assert (done == releasing);
      if (done) p_index : assert (free_entry == VmtBits'(freed));
      if (age == 23) begin
        p_end : assert (idle && accepts == 3);
        cover (!winner && !shared);
        cover (winner && !shared);
        cover (!winner && shared);
        cover (winner && shared);
      end
    end
  end
endmodule
