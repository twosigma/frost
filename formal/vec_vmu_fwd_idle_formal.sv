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

// Vector-idle inertness of load-to-store forwarding. Two memory units, one
// built with forwarding and the posted-store record (FORWARD = 1) and one
// without (FORWARD = 0), share every input: no command is ever presented,
// so no request leaves and no response arrives, while fatal stops, read
// grants and data, request readiness and the idle command fields stay
// arbitrary. On every cycle after reset the two units show the same status,
// completion, ownership, read, write, request and fatal outputs, and the
// same addresses, data, identities and indices on each of those whose valid
// is set; while a valid is clear its fields hold registers that neither unit
// has loaded since power-on.
module vec_vmu_fwd_idle_formal #(
    localparam int unsigned VLEN = 128,
    localparam int unsigned VlenBytes = VLEN / 8,
    localparam int unsigned PaW = riscv_pkg::PhysAddrBits,
    localparam int unsigned VmtIdxW = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14
) (
    input logic                             i_clk,
    input logic                             i_fatal_stop,
    input logic [riscv_pkg::VmtPpnBits-1:0] i_ppn0,
    input logic [riscv_pkg::VmtPpnBits-1:0] i_ppn1,
    input logic [                     11:0] i_page_offset,
    input logic [                     15:0] i_first_elem,
    input logic [                     15:0] i_last_elem,
    input logic [                      1:0] i_eew_log2,
    input logic [                 VLEN-1:0] i_active_mask,
    input logic                             i_is_store,
    input logic [                      4:0] i_vd_vs3,
    input logic [              VmtIdxW-1:0] i_vmt_idx,
    input logic                             i_free_vmt_on_done,
    input logic [                 SegW-1:0] i_seg0,
    input logic [                 SegW-1:0] i_seg1,
    input logic                             i_xr_grant,
    input logic [                 VLEN-1:0] i_xr_data,
    input logic                             i_lc_req_ready,
    input logic [                      3:0] i_lc_resp_id,
    input logic [                    255:0] i_lc_resp_data,
    input logic                             i_lc_resp_error
);
  logic f_past_valid = 1'b0;
  logic i_rst;
  assign i_rst = !f_past_valid;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;

  // Outputs of one unit
  typedef struct packed {
    logic ready, idle, idle_next, done, vmt_done_valid;
    logic [VmtIdxW-1:0] vmt_done_idx;
    logic [31:0] load_mask, store_mask;
    logic store_busy;
    logic [31:0] load_mask_kept, store_mask_kept;
    logic [63:0] ctx_mask;
    logic [1:0] ctx_load_kept, ctx_store_kept;
    logic xr_req, xr_en;
    logic [4:0] xr_addr;
    logic xw_en;
    logic [4:0] xw_addr;
    logic [VLEN-1:0] xw_data;
    logic [VlenBytes-1:0] xw_be;
    logic lc_req_valid, lc_req_write;
    logic [PaW-1:0] lc_req_addr;
    logic [255:0] lc_req_data;
    logic [31:0] lc_req_mask;
    logic [3:0] lc_req_id;
    logic fatal;
    logic [PaW-1:0] fatal_addr;
  } vmu_out_t;

  vmu_out_t fwd, base;

  vec_vmu #(
      .EARLY_LOAD(1'b1),
      .FAST_TURN(1'b1),
      .STRIDE_SPAN(1'b1),
      .VLEN(VLEN),
      .FORWARD(1'b1)
  ) u_fwd (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_fatal_stop),
      .i_cmd_valid(1'b0),
      .i_ppn0(i_ppn0),
      .i_ppn1(i_ppn1),
      .i_page_offset(i_page_offset),
      .i_first_elem(i_first_elem),
      .i_last_elem(i_last_elem),
      .i_eew_log2(i_eew_log2),
      .i_row_stride(64'd0),
      .i_row_count(16'd1),
      .i_active_mask(i_active_mask),
      .i_is_store(i_is_store),
      .i_vd_vs3(i_vd_vs3),
      .i_reg_mask(32'd0),
      .i_vmt_idx(i_vmt_idx),
      .i_free_vmt_on_done(i_free_vmt_on_done),
      .i_seg0(i_seg0),
      .i_seg1(i_seg1),
      .o_ready(fwd.ready),
      .o_idle(fwd.idle),
      .o_idle_next(fwd.idle_next),
      .o_done(fwd.done),
      .o_vmt_done_valid(fwd.vmt_done_valid),
      .o_vmt_done_idx(fwd.vmt_done_idx),
      .o_load_mask(fwd.load_mask),
      .o_store_mask(fwd.store_mask),
      .o_store_busy(fwd.store_busy),
      .o_load_mask_kept(fwd.load_mask_kept),
      .o_store_mask_kept(fwd.store_mask_kept),
      .o_ctx_mask(fwd.ctx_mask),
      .o_ctx_load_kept(fwd.ctx_load_kept),
      .o_ctx_store_kept(fwd.ctx_store_kept),
      .o_xr_req(fwd.xr_req),
      .i_xr_grant(i_xr_grant),
      .o_xr_en(fwd.xr_en),
      .o_xr_addr(fwd.xr_addr),
      .i_xr_data(i_xr_data),
      .o_xw_en(fwd.xw_en),
      .o_xw_addr(fwd.xw_addr),
      .o_xw_data(fwd.xw_data),
      .o_xw_be(fwd.xw_be),
      .o_lc_req_valid(fwd.lc_req_valid),
      .i_lc_req_ready(i_lc_req_ready),
      .o_lc_req_write(fwd.lc_req_write),
      .o_lc_req_addr(fwd.lc_req_addr),
      .o_lc_req_data(fwd.lc_req_data),
      .o_lc_req_mask(fwd.lc_req_mask),
      .o_lc_req_id(fwd.lc_req_id),
      // No request leaves an idle unit, so no response can arrive.
      .i_lc_resp_valid(1'b0),
      .i_lc_resp_id(i_lc_resp_id),
      .i_lc_resp_data(i_lc_resp_data),
      .i_lc_resp_error(i_lc_resp_error),
      .o_fatal(fwd.fatal),
      .o_fatal_addr(fwd.fatal_addr)
  );

  vec_vmu #(
      .EARLY_LOAD(1'b1),
      .FAST_TURN(1'b1),
      .STRIDE_SPAN(1'b1),
      .VLEN(VLEN),
      .FORWARD(1'b0)
  ) u_base (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_fatal_stop),
      .i_cmd_valid(1'b0),
      .i_ppn0(i_ppn0),
      .i_ppn1(i_ppn1),
      .i_page_offset(i_page_offset),
      .i_first_elem(i_first_elem),
      .i_last_elem(i_last_elem),
      .i_eew_log2(i_eew_log2),
      .i_row_stride(64'd0),
      .i_row_count(16'd1),
      .i_active_mask(i_active_mask),
      .i_is_store(i_is_store),
      .i_vd_vs3(i_vd_vs3),
      .i_reg_mask(32'd0),
      .i_vmt_idx(i_vmt_idx),
      .i_free_vmt_on_done(i_free_vmt_on_done),
      .i_seg0(i_seg0),
      .i_seg1(i_seg1),
      .o_ready(base.ready),
      .o_idle(base.idle),
      .o_idle_next(base.idle_next),
      .o_done(base.done),
      .o_vmt_done_valid(base.vmt_done_valid),
      .o_vmt_done_idx(base.vmt_done_idx),
      .o_load_mask(base.load_mask),
      .o_store_mask(base.store_mask),
      .o_store_busy(base.store_busy),
      .o_load_mask_kept(base.load_mask_kept),
      .o_store_mask_kept(base.store_mask_kept),
      .o_ctx_mask(base.ctx_mask),
      .o_ctx_load_kept(base.ctx_load_kept),
      .o_ctx_store_kept(base.ctx_store_kept),
      .o_xr_req(base.xr_req),
      .i_xr_grant(i_xr_grant),
      .o_xr_en(base.xr_en),
      .o_xr_addr(base.xr_addr),
      .i_xr_data(i_xr_data),
      .o_xw_en(base.xw_en),
      .o_xw_addr(base.xw_addr),
      .o_xw_data(base.xw_data),
      .o_xw_be(base.xw_be),
      .o_lc_req_valid(base.lc_req_valid),
      .i_lc_req_ready(i_lc_req_ready),
      .o_lc_req_write(base.lc_req_write),
      .o_lc_req_addr(base.lc_req_addr),
      .o_lc_req_data(base.lc_req_data),
      .o_lc_req_mask(base.lc_req_mask),
      .o_lc_req_id(base.lc_req_id),
      // No request leaves an idle unit, so no response can arrive.
      .i_lc_resp_valid(1'b0),
      .i_lc_resp_id(i_lc_resp_id),
      .i_lc_resp_data(i_lc_resp_data),
      .i_lc_resp_error(i_lc_resp_error),
      .o_fatal(base.fatal),
      .o_fatal_addr(base.fatal_addr)
  );

  logic same_control, same_data;
  always_comb begin
    same_control = (fwd.ready == base.ready) && (fwd.idle == base.idle) &&
        (fwd.idle_next == base.idle_next) && (fwd.done == base.done) &&
        (fwd.vmt_done_valid == base.vmt_done_valid) && (fwd.load_mask == base.load_mask) &&
        (fwd.store_mask == base.store_mask) && (fwd.store_busy == base.store_busy) &&
        (fwd.load_mask_kept == base.load_mask_kept) &&
        (fwd.store_mask_kept == base.store_mask_kept) &&
        (fwd.ctx_load_kept == base.ctx_load_kept) &&
        (fwd.ctx_store_kept == base.ctx_store_kept) && (fwd.xr_req == base.xr_req) &&
        (fwd.xr_en == base.xr_en) && (fwd.xw_en == base.xw_en) &&
        (fwd.lc_req_valid == base.lc_req_valid) && (fwd.fatal == base.fatal) &&
        (fwd.fatal_addr == base.fatal_addr);
    same_data = (!fwd.vmt_done_valid || (fwd.vmt_done_idx == base.vmt_done_idx)) &&
        (!fwd.xr_en || (fwd.xr_addr == base.xr_addr)) &&
        (!fwd.xw_en ||
         ((fwd.xw_addr == base.xw_addr) && (fwd.xw_data == base.xw_data) &&
          (fwd.xw_be == base.xw_be))) &&
        (!fwd.lc_req_valid ||
         ((fwd.lc_req_write == base.lc_req_write) && (fwd.lc_req_addr == base.lc_req_addr) &&
          (fwd.lc_req_data == base.lc_req_data) && (fwd.lc_req_mask == base.lc_req_mask) &&
          (fwd.lc_req_id == base.lc_req_id)));
    for (int c = 0; c < 2; c++) begin
      if ((fwd.ctx_load_kept[c] || fwd.ctx_store_kept[c]) &&
          (fwd.ctx_mask[32*c+:32] != base.ctx_mask[32*c+:32]))
        same_data = 1'b0;
    end
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      p_idle_outputs : assert (same_control && same_data);
      // The comparison runs while the units stay idle and after a fatal
      // stop.
      c_idle : cover (fwd.idle && fwd.ready);
      c_idle_fatal : cover (f_past_valid && $past(i_fatal_stop) && !fwd.ready);
    end
  end
endmodule
