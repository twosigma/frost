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

// One naturally aligned half or full sector, checked from command acceptance
// through VMT release. Only the values sampled on the accepting edges matter.
// Exercise the registered mask, arbitrary disabled elements, a stalled request,
// a delayed reply and a load that must hold its write for an older reader.
module vec_vmu_short_formal #(
    parameter int unsigned VLEN = 256,
    localparam int unsigned VmtBits = $clog2(riscv_pkg::VmtDepth)
) (
    input logic clk,
    input logic [11:0] probe_offset,
    input logic [15:0] probe_first,
    input logic [15:0] probe_last,
    input logic probe_store,
    input logic probe_retired,
    input logic probe_sector,
    input logic probe_stride,
    input logic full,
    input logic upper_half,
    input logic [1:0] eew,
    input logic [VLEN-1:0] active,
    input logic [4:0] dest,
    input logic [riscv_pkg::VmtPpnBits-1:0] ppn,
    input logic [6:0] sector,
    input logic [VmtBits-1:0] entry,
    input logic grant,
    input logic reply,
    input logic delay_write,
    input logic [255:0] data
);
  logic [4:0] cycle = 0;
  wire reset = cycle == 0;
  wire offer = cycle == 1;
  wire high = !full && upper_half;
  wire [15:0] count = (full ? 16'd32 : 16'd16) >> eew;
  wire pair = VLEN == 128 && full;
  wire [4:0] vd = {dest[4:1], dest[0] && !pair};

  logic sent, returned, finished, high_q, full_q, delay_q, stalled;
  logic [3:0] id_q;
  logic [4:0] vd_q;
  logic [VmtBits-1:0] entry_q, free_entry;
  logic [riscv_pkg::PhysAddrBits-1:0] pa_q, req_addr;
  logic [31:0] expect_be, seen;
  logic [255:0] expected;
  wire req_ready = grant || cycle >= 5;
  wire resp = sent && !returned && (reply || cycle >= 8);
  wire hold = delay_q && cycle < 9;
  logic ready, idle, done, release_vmt, store, fatal, read_reg, write_reg, req;
  logic [4:0] wa;
  logic [VLEN-1:0] wd;
  logic [VLEN/8-1:0] be;
  logic [3:0] req_id;
  logic [31:0] req_mask;

  // The integrated caller passes a register set and enables all three
  // memory scheduling options. The set never wraps across v31 here.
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
      .i_page_offset(reset ? probe_offset : {sector, high, 4'b0}),
      .i_first_elem(reset ? probe_first : '0),
      .i_last_elem(reset ? probe_last : count - 16'd1),
      .i_eew_log2(eew),
      .i_run_sector(reset && probe_sector),
      .i_stride2(reset && probe_stride),
      .i_cancel_run(1'b0),
      .i_row_stride('0),
      .i_row_count(16'd1),
      .i_active_mask(active),
      .i_is_store(reset && probe_store),
      .i_vd_vs3(vd),
      .i_reg_mask((pair ? 32'd3 : 32'd1) << vd),
      .i_vmt_idx(entry),
      .i_free_vmt_on_done(!reset || probe_retired),
      .i_wb_hold({2{hold}}),
      .i_seg0({1'b1, ppn, sector, sector}),
      .i_seg1('0),
      .o_ready(ready),
      .o_idle(idle),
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
      .i_lc_req_ready(req_ready),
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

  // No command is issued during reset. Use that frame to check the
  // combinational selector for every descriptor, including invalid
  // geometry. Count bytes in 20 bits so the largest index cannot wrap.
  wire [19:0] probe_bytes = (20'(probe_last) + 1'b1) << eew;
  wire fits = (probe_bytes == 16 && probe_offset[3:0] == 0) ||
      (probe_bytes == 32 && probe_offset[4:0] == 0);
  wire eligible = !probe_store && probe_retired && !probe_sector && !probe_stride &&
      probe_first == 0 && fits;
  logic [31:0] prior_active;
  for (genvar b = 0; b < 32; b++) begin : gen_reference
    assign prior_active[b] = active[$clog2(VLEN)'(b)>>eew];
  end
  always_comb begin
    if (reset) p_decode : assert (dut.short_load == eligible);
    p_expand : assert (dut.short_active == prior_active);
  end

  wire second = VLEN == 128 && wa != vd_q;
  wire [31:0] placed = second ? 32'(be) << 16 : 32'(be);
  wire [255:0] value = second ? 256'(wd) << 128 : 256'(wd);
  always @(posedge clk) begin
    if (cycle != 31) cycle <= cycle + 1'b1;
    if (reset) begin
      {sent, returned, finished, stalled, delay_q} <= 0;
      seen <= 0;
    end else begin
      if (offer) begin
        p_start : assert (ready && idle);
        high_q <= high;
        full_q <= full;
        vd_q <= vd;
        delay_q <= delay_write;
        entry_q <= entry;
        pa_q <= {ppn, sector, 5'b0};
        // Register coordinates start at zero in either half of a sector.
        for (int b = 0; b < 32; b++) expect_be[b] <= (full || b < 16) && active[b>>eew];
      end
      if (cycle == 2) begin
        p_stage : assert (dut.l_valid_q && dut.l_last_q && !dut.a_valid_q && !dut.m_valid_q);
        p_empty : assert (dut.l_empty_q == (expect_be == 0));
        p_mask : assert (dut.l_byte_mask_q == (high_q ? expect_be << 16 : expect_be));
        p_address : assert (dut.l_pa_q == pa_q);
        p_window :
        assert (dut.l_vrf_base_q == dut.prep_vrf_base_d &&
                dut.l_abs_base_q == dut.prep_abs_base_d && dut.l_reg_lo_q == dut.prep_reg_lo_d &&
                dut.l_reg_hi_q == dut.prep_reg_hi_d && dut.l_abs_lo_q == vd_q &&
                dut.l_abs_hi_q == vd_q + 5'(VLEN == 128 && full_q));
      end
      p_launch : assert (req == (cycle >= 3 && |expect_be && !sent));
      if (req) begin
        p_request :
        assert (!store && req_mask == 0 && req_addr == pa_q && req_id >= 2 && req_id < 8);
        if (stalled) p_held : assert (req_id == id_q);
        id_q <= req_id;
        if (req_ready) sent <= 1;
        else stalled <= 1;
      end
      if (resp) begin
        expected <= high_q ? data >> 128 : data;
        returned <= 1;
      end
      p_status : assert (!fatal && !read_reg && done == release_vmt && idle == (offer || finished));
      if (write_reg) begin
        p_write :
        assert (returned && !hold && !finished && !done && |be && wa == vd_q + 5'(second));
        p_strobes :
        assert ((64'(be) >> 32) == 0 && (placed & ~expect_be) == 0 && (placed & seen) == 0);
        for (int b = 0; b < 32; b++) if (placed[b]) assert (value[8*b+:8] == expected[8*b+:8]);
        seen <= seen | placed;
      end
      if (done) begin
        p_complete :
        assert (!offer && !finished && seen == expect_be && returned == (|expect_be) &&
                free_entry == entry_q);
        finished <= 1;
      end
      if (cycle >= 16) p_drain : assert (finished && idle);
      c_empty : cover (done && !sent);
      c_second_half : cover (done && high_q && !seen[0] && seen[15] && vd_q == 0);
      c_full : cover (done && &seen && stalled && delay_q);
    end
  end
endmodule
