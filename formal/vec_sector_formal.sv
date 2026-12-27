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

// Composed head and memory unit, with a single checked page crossing.
// The walker and line client answer only accepted requests. Service stalls,
// faults, restart zero/one and masks (except elements 0, 1, 2 and 16) are symbolic.
// Cancellation is permitted only before completion while a walker or accepted
// line-client response is pending. Queued, handoff and writeback cancellation
// are checked by the directed memory-unit and composed-unit benches.
module vec_sector_formal #(
    parameter bit Stride2 = 1'b0
) (
    input logic i_clk
);
  localparam int VLEN = 128;
  localparam int PW   = riscv_pkg::VmtPpnBits;
  localparam int IW   = $clog2(riscv_pkg::VmtDepth);
  localparam int SW   = 1 + PW + 14;
  logic past_valid = 1'b0;
  wire  rst = !past_valid;
  wire  stride2 = Stride2;
  (* anyconst *)logic restart;
  (* anyconst *) logic [1:0] bad_page, bad_sector;
  (* anyconst *) logic [31:0] mask;
  localparam int WatchBits = Stride2 ? 4 : 5;
  (* anyconst *) logic [WatchBits-1:0] watch_in_group;
  wire [6:0] watched_byte = 7'(watch_in_group);
  (* anyseq *) logic walk_ready, walk_reply, mem_ready, mem_reply, abort;
  logic cancelled = 1'b0;
  logic cdb_seen = 1'b0, cdb_d1 = 1'b0, cdb_d2 = 1'b0, cdb_fault = 1'b0;
  logic retired = 1'b0, freed = 1'b0;
  logic pending = 1'b0, walk_pending = 1'b0;
  wire flush = abort && !cancelled && !cdb_seen && (pending || walk_pending);
  wire commit = cdb_d2 && !retired && !cdb_fault && !cancelled;
  wire [15:0] vl = stride2 ? 16'd4 : 16'd32;
  wire [15:0] split_elem = stride2 ? 16'd2 : 16'd16;
  wire [1:0] eew = stride2 ? 2'd2 : 2'd0;
  wire [31:0] insn = stride2 ? 32'h08b56407 : 32'h01050407;
  wire fail0 = (bad_page == 2'd0) || (bad_sector == 2'd0);
  wire fail1 = (bad_page == 2'd1) || (bad_sector == 2'd1);
  wire failing = fail0 || fail1;
  wire [15:0] stop_elem = fail0 ? 16'(restart) : fail1 ? split_elem : vl;
  wire [15:0] watched_elem = 16'(watched_byte) >> eew;
  wire byte_wanted = (watched_elem >= 16'(restart)) && (watched_elem < stop_elem) &&
                     mask[watched_elem[4:0]] && (watched_elem < vl);
  wire [7:0] expected_data = (8'hf0 + (stride2 ?
      (8'(watched_elem) << 3) + {6'd0, watched_byte[1:0]} : 8'(watched_byte))) ^ 8'h73;
  logic wrote = 1'b0;
  logic [26:0] pending_vpn;
  logic [1:0] checked = '0;
  logic wr_valid;
  logic [26:0] wr_vpn;
  riscv_pkg::ptw_resp_t wr_resp;
  wire wr_answer = walk_pending && walk_reply;
  always_comb begin
    wr_resp = '0;
    wr_resp.vpn = pending_vpn;
    wr_resp.ppn = pending_vpn == 27'h400 ? 44'h83000 : 44'h83100;
    wr_resp.perm_r = 1'b1;
    wr_resp.fault_kind = ((pending_vpn == 27'h400 && bad_page == 0) ||
                         (pending_vpn == 27'h401 && bad_page == 1)) ?
                         riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE;
  end
  logic desc, sector, gather, store, release_vmt;
  logic [PW-1:0] ppn0, ppn1;
  logic [11:0] offset;
  logic [15:0] first_elem, last_elem;
  // Every field substituted below is checked against the published descriptor.
  // The two sectors start at the restart element and the next page, respectively.
  logic [  1:0] descriptor_count = '0;
  logic [ 15:0] active_last;
  logic [127:0] expected_active;
  always_comb begin
    active_last = '0;
    expected_active = '0;
    for (int b = 0; b < 32; b++) begin
      if (b < vl && mask[b]) active_last = 16'(b);
      if (b >= 32'(restart) && b < vl) expected_active[b] = mask[b];
    end
  end
  wire [15:0] expected_first = descriptor_count == 0 ? 16'(restart) : split_elem;
  wire [15:0] expected_last = descriptor_count == 0 ? split_elem - 16'd1 : active_last;
  wire [PW-1:0] expected_ppn = descriptor_count == 0 ? PW'(20'h83000) : PW'(20'h83100);
  wire [63:0] expected_address = 64'h400ff0 + (64'(expected_first) << (stride2 ? 3 : 0));
  logic [1:0] desc_eew;
  logic [127:0] active;
  logic [4:0] vd;
  logic [IW-1:0] vmt;
  logic [SW-1:0] seg0, seg1;
  logic ready, idle, done, error, fatal, zero_done, trim_valid, fault_start_valid;
  logic [15:0] trim, fault_start;
  logic [4:0] rf_addr;
  riscv_pkg::fu_complete_t complete;
  logic req, req_write;
  logic [riscv_pkg::PhysAddrBits-1:0] req_addr;
  logic [3:0] req_id;
  logic [31:0] req_mask;
  logic [3:0] response_id;
  logic [riscv_pkg::PhysAddrBits-1:0] response_addr;
  logic responded = 1'b0;
  wire response = pending && mem_reply;
  wire response_error = (response_addr[12+:PW] == PW'(20'h83000)) ?
                         bad_sector == 0 : bad_sector == 1;
  logic [255:0] response_data;
  always_comb begin
    for (int b = 0; b < 32; b++) response_data[8*b+:8] = (response_addr[7:0] + 8'(b)) ^ 8'h73;
  end
  logic xw;
  logic [4:0] xw_addr;
  logic [127:0] xw_data;
  logic [15:0] xw_be;
  wire watched_write = xw && (xw_addr == (5'd8 + {2'd0, watched_byte[6:4]})) &&
                        xw_be[watched_byte[3:0]];
  logic unc_req, unc_write;
  logic [riscv_pkg::PhysAddrBits-1:0] unc_addr;
  logic [IW-1:0] done_idx;
  logic vmt_done;
  wire [12:0] desc_last_offset = {1'b0, offset} + (gather ?
      (13'(last_elem - first_elem) << 3) + 13'd3 :
      ((13'(last_elem - first_elem) + 13'd1) << desc_eew) - 13'd1);

  vec_head_mmu #(
      .VLEN(VLEN),
      .STRIDE_SPAN(1'b1)
  ) head (
      .f_sec_environment_walk_pending(walk_pending),
      .i_clk(i_clk),
      .i_rst(rst),
      .i_head_tag(5'd3),
      .i_rob_empty(1'b0),
      .i_head_safe(1'b1),
      .i_head_is_vmem(!cdb_seen && !cancelled),
      .i_head_insn(insn),
      .i_head_vmt_idx(IW'(2)),
      .i_flush_all(flush),
      .i_fatal_stop(1'b0),
      .i_commit_valid(commit),
      .i_commit_tag(5'd3),
      .i_commit_exception(1'b0),
      .i_vec_idle(idle),
      .i_prepare_enable(1'b0),
      .i_span_admit(1'b0),
      .i_older_vec_store_busy(1'b0),
      .i_vcfg_commit_valid(1'b0),
      .i_vl_trim_pending(1'b0),
      .i_flush_en(1'b0),
      .i_csr_wb_pending(1'b0),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed(1'b0),
      .i_vl(vl),
      .i_vtype(stride2 ? 9'h10 : 9'h1),
      .i_vstart(16'(restart)),
      .o_rf_read_addr(rf_addr),
      .i_rf_read_data(rf_addr == 5'd11 ? 64'd8 : 64'h400ff0),
      .i_vrf_read_grant(1'b1),
      .i_vrf_read_data({96'd0, mask}),
      .i_translate(1'b1),
      .i_eff_priv_u(1'b0),
      .i_sum(1'b0),
      .i_mxr(1'b0),
      .i_pm_mode(riscv_pkg::EnvcfgPmmOff),
      .i_tlb_invalidate(1'b0),
      .o_walk_req_valid(wr_valid),
      .i_walk_req_ready(walk_ready),
      .o_walk_vpn(wr_vpn),
      .i_walk_resp_valid(wr_answer),
      .i_walk_resp(wr_resp),
      .o_zero_vmt_done_valid(zero_done),
      .o_zero_vmt_done_idx(done_idx),
      .i_grant(1'b1),
      .o_vhead_complete(complete),
      .o_vmem_fault_vstart_valid(fault_start_valid),
      .o_vmem_fault_vstart(fault_start),
      .o_vl_trim_valid(trim_valid),
      .o_vl_trim(trim),
      .o_desc_valid(desc),
      .o_desc_ppn0(ppn0),
      .o_desc_ppn1(ppn1),
      .o_desc_page_offset(offset),
      .o_desc_first_elem(first_elem),
      .o_desc_last_elem(last_elem),
      .o_desc_eew_log2(desc_eew),
      .o_desc_run_sector(sector),
      .o_desc_stride2(gather),
      .o_desc_active_mask(active),
      .o_desc_is_store(store),
      .o_desc_vd_vs3(vd),
      .o_desc_vmt_idx(vmt),
      .o_desc_free_vmt_on_done(release_vmt),
      .o_desc_seg0(seg0),
      .o_desc_seg1(seg1),
      .i_vmu_done(done),
      .i_vmu_fatal(fatal),
      .i_vmu_run_error(error),
      .i_unc_port_ready(1'b1),
      .i_unc_resp_valid(1'b0),
      .i_unc_resp_data('0),
      .i_unc_resp_error(1'b0),
      .o_unc_req_valid(unc_req),
      .o_unc_req_write(unc_write),
      .o_unc_req_addr(unc_addr)
  );

  // The descriptor assertion checks these fixed command fields at every
  // handoff. Constant VMU inputs remove unreachable store logic from the check.
  vec_vmu #(
      .EARLY_LOAD(1'b1),
      .FAST_TURN(1'b1),
      .STRIDE_SPAN(1'b1),
      .VLEN(VLEN)
  ) mem (
      .f_mem_environment_pending(pending),
      .f_flow_response_addr(response_addr),
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_cmd_valid(desc),
      .i_ppn0(expected_ppn),
      .i_ppn1(ppn1),
      .i_page_offset(expected_address[11:0]),
      .i_first_elem(expected_first),
      .i_last_elem(expected_last),
      .i_eew_log2(eew),
      .i_run_sector(1'b1),
      .i_stride2(Stride2),
      .i_cancel_run(flush),
      .i_row_stride(64'd0),
      .i_row_count(16'd1),
      .i_active_mask(expected_active),
      .i_is_store(1'b0),
      .i_vd_vs3(5'd8),
      .i_vmt_idx(IW'(2)),
      .i_free_vmt_on_done(1'b0),
      .i_seg0(seg0),
      .i_seg1(seg1),
      .o_ready(ready),
      .o_idle(idle),
      .o_done(done),
      .o_run_error(error),
      .o_vmt_done_valid(vmt_done),
      .i_xr_grant(1'b1),
      .i_xr_data('0),
      .o_xw_en(xw),
      .o_xw_addr(xw_addr),
      .o_xw_data(xw_data),
      .o_xw_be(xw_be),
      .o_lc_req_valid(req),
      .i_lc_req_ready(mem_ready),
      .o_lc_req_write(req_write),
      .o_lc_req_addr(req_addr),
      .o_lc_req_mask(req_mask),
      .o_lc_req_id(req_id),
      .i_lc_resp_valid(response),
      .i_lc_resp_id(response_id),
      .i_lc_resp_data(response_data),
      .i_lc_resp_error(response_error),
      .o_fatal(fatal)
  );

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    a_active_boundaries : assume (mask[0] && mask[1] && mask[2] && mask[16]);
    assume (bad_page != 2'd2 && bad_sector != 2'd2);
`ifdef VEC_SECTOR_COVER
    assume (walk_ready && walk_reply && mem_ready && mem_reply && !abort);
    // Witnesses use all active bytes and start at zero; the safety task
    // retains arbitrary masks, restart and service delays.
    assume (mask == 32'hffffffff && !restart && watched_byte == 0);
    assume (bad_page == 3 || bad_sector == 3);
`endif
    if (!rst) begin
      if (flush) cancelled <= 1'b1;
      if (desc) descriptor_count <= descriptor_count + 2'd1;
      cdb_d1 <= complete.valid;
      cdb_d2 <= cdb_d1;
      if (complete.valid) begin
        cdb_seen  <= 1'b1;
        cdb_fault <= complete.exception;
      end
      if (commit) retired <= 1'b1;
      if (wr_valid && walk_ready) begin
        walk_pending <= 1'b1;
        pending_vpn  <= wr_vpn;
      end
      if (wr_answer) begin
        walk_pending <= 1'b0;
        if (wr_resp.fault_kind == riscv_pkg::DFAULT_NONE) checked[pending_vpn==27'h401] <= 1'b1;
      end
      if (req && mem_ready) begin
        pending <= 1'b1;
        response_id <= req_id;
        response_addr <= req_addr;
      end
      if (response) begin
        pending   <= 1'b0;
        responded <= 1'b1;
      end
      if (watched_write) wrote <= 1'b1;
      if (zero_done) freed <= 1'b1;
      p_no_uncached_widening :
      assert (!unc_req && !(desc && store) && !(req && req_write) && !fatal && !vmt_done);
      if (desc) begin
        p_isolated_sector :
        assert (descriptor_count < 2 && ready && sector && !release_vmt && gather == stride2 &&
                                      !store && desc_eew == eew && vd == 5'd8 && vmt == IW'(2));
        p_sector_bound : assert (desc_last_offset[12:5] == {1'b0, offset[11:5]});
        p_page_verdict : assert (checked[ppn0==PW'(20'h83100)]);
        p_address : assert (ppn0 == expected_ppn && offset == expected_address[11:0]);
        p_element_range :
        assert (first_elem == expected_first && last_elem == expected_last &&
                active == expected_active &&
                first_elem >= 16'(restart) && first_elem <= last_elem &&
                                 last_elem < vl && mask[first_elem[4:0]]);
        p_before_fault :
        assert (first_elem < stop_elem ||
            ((bad_sector != 3) && (first_elem == stop_elem) && (bad_page != 0) &&
             !((bad_page == 1) && (first_elem >= split_elem))));
      end
      if (req) begin
        p_request_checked :
        assert ((req_addr[12+:PW] == PW'(20'h83000) ||
                                   req_addr[12+:PW] == PW'(20'h83100)) &&
                                   checked[req_addr[12+:PW] == PW'(20'h83100)]);
      end
      p_single_pending :
      assert (!(req && mem_ready && pending) && !(wr_valid && walk_ready && walk_pending));
      p_cancel_requests : assert (!(cancelled || flush) || !(desc || req || xw));
      // Every write must lie in the register group covered by the watched byte.
      p_write_bounds :
      assert ((!xw || (xw_addr >= 5'd8 && xw_addr < (Stride2 ? 5'd9 : 5'd10))) &&
              (!watched_write || (byte_wanted && !wrote && responded)));
      if (watched_write) begin
        p_write_value : assert (xw_data[8*watched_byte[3:0]+:8] == expected_data);
      end
      if (complete.valid && !cdb_seen) begin
        p_oldest_fault : assert (complete.exception == (failing && (stride2 || stop_elem == 0)));
        p_fault_restart :
        assert (!complete.exception || (fault_start_valid && fault_start == stop_elem));
        p_complete_bytes : assert (wrote == byte_wanted);
      end
      if (commit) begin
        p_trim :
        assert (trim_valid == (failing && !stride2 && stop_elem != 0) &&
                       (!trim_valid || trim == stop_elem));
      end
      if (zero_done) begin
        p_release_once : assert (retired && !freed && done_idx == IW'(2));
      end
      p_release_after_commit : assert (!retired || freed || zero_done);
      cover (zero_done && !failing);
      cover ((stride2 ? complete.valid && complete.exception && fault_start == split_elem :
               trim_valid) && bad_page == 1 && bad_sector == 3);
      cover ((stride2 ? complete.valid && complete.exception && fault_start == split_elem :
               trim_valid) && bad_sector == 1 && bad_page == 3);
      cover (complete.valid && complete.exception && bad_page == 0 && !restart);
      cover (complete.valid && complete.exception && bad_sector == 0 && bad_page == 3 && !restart);
    end
  end
endmodule
