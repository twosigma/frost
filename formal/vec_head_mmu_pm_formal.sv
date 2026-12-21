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

// Pointer masking in the head translation unit, observed through its ports.
// A tagged scalar base and a stride address four 32-bit elements. Under PMLEN 7
// or 16, with translation (sign extension) or without (zero extension), every
// walk request, every address a fault reports and every uncached request
// address belongs to the riscv_pkg::pm_tval transform of one of those element
// addresses. The form is a unit-stride load, a strided load or a masked
// fault-only-first load; the pointer, stride, mask, refused page, the leaf's
// target and every service delay are symbolic. Interrupt arming is free in
// every cycle. The walker, the vector unit and the uncached port answer only
// accepted requests.
module vec_head_mmu_pm_formal (
    input logic i_clk
);
  localparam int VLEN = 128;
  localparam int IW   = $clog2(riscv_pkg::VmtDepth);
  localparam int PA   = riscv_pkg::PhysAddrBits;
  localparam int PPNB = riscv_pkg::PtePpnBits;

  logic past_valid = 1'b0;
  wire rst = !past_valid;

  // Fixed for the whole run.
  (* anyconst *) logic [1:0] form;  // 0 unit stride, 1 strided, 2 fault-only-first
  (* anyconst *) logic [1:0] pm_sel;
  (* anyconst *) logic translate;
  (* anyconst *) logic [63:0] base, stride;
  (* anyconst *) logic [3:0] mask;
  (* anyconst *) logic [1:0] bad_elem;  // the element whose page the walker refuses
  (* anyconst *) logic mmio_leaf;  // translated pages map cached DDR or a device
  wire [1:0] i_pm_mode = pm_sel;
  // Free in every cycle.
  (* anyseq *) logic i_int_take_armed;
  (* anyseq *) logic walk_ready, walk_reply, unc_reply, vmu_reply;

  // The four element addresses, and what the unit must publish for each.
  wire [63:0] step = (form == 2'd1) ? stride : 64'd4;
  logic [3:0][63:0] elem_va, masked;
  logic [3:0][PA-1:0] unc_pa;
  logic [3:0][26:0] elem_vpn;
  logic [PPNB-1:0] leaf;
  function automatic logic [PPNB-1:0] leaf_ppn(input logic [26:0] vpn, input logic device);
    leaf_ppn = device ? PPNB'(20'h40000) + PPNB'(vpn[9:0]) : PPNB'(20'h83000) + PPNB'(vpn[9:0]);
  endfunction
  always_comb begin
    leaf = '0;
    for (int k = 0; k < 4; k++) begin
      elem_va[k] = base + step * 64'(k);
      masked[k] = riscv_pkg::pm_tval(elem_va[k], i_pm_mode, translate);
      elem_vpn[k] = masked[k][38:12];
      leaf = leaf_ppn(elem_vpn[k], mmio_leaf);
      unc_pa[k] = translate ? {leaf[PA-13:0], masked[k][11:0]} : masked[k][PA-1:0];
    end
  end
  wire [26:0] bad_vpn = elem_vpn[bad_elem];
  wire has_tag = base != masked[0];

  wire [31:0] insn = (form == 2'd0) ? 32'h02056407 : (form == 2'd1) ? 32'h08b56407 : 32'h01056407;

  // Walker: answers an accepted request with a leaf of the request's page.
  logic walk_pending = 1'b0;
  logic [26:0] pending_vpn;
  logic wr_valid;
  logic [26:0] wr_vpn;
  riscv_pkg::ptw_resp_t wr_resp;
  wire wr_answer = walk_pending && walk_reply;
  always_comb begin
    wr_resp = '0;
    wr_resp.vpn = pending_vpn;
    wr_resp.ppn = leaf_ppn(pending_vpn, mmio_leaf);
    wr_resp.perm_r = 1'b1;
    wr_resp.perm_w = 1'b1;
    wr_resp.perm_u = 1'b1;
    wr_resp.perm_d = 1'b1;
    wr_resp.fault_kind = (pending_vpn == bad_vpn) ? riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE;
  end

  // Vector unit and uncached port: one reply per accepted command.
  logic launched = 1'b0;
  logic desc;
  wire done = launched && vmu_reply;
  logic unc_pending = 1'b0;
  logic unc_req;
  logic [PA-1:0] unc_addr;
  wire unc_resp = unc_pending && unc_reply;

  riscv_pkg::fu_complete_t complete;
  logic cdb_done, cdb_seen = 1'b0, commit = 1'b0;
  logic [4:0] rf_addr;

  vec_head_mmu #(
      .VLEN(VLEN)
  ) head (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_head_tag(5'd3),
      .i_rob_empty(1'b0),
      .i_head_safe(1'b1),
      .i_head_is_vmem(!cdb_seen),
      .i_head_insn(insn),
      .i_head_vmt_idx(IW'(2)),
      .i_flush_all(1'b0),
      .i_fatal_stop(1'b0),
      .i_commit_valid(commit),
      .i_commit_tag(5'd3),
      .i_commit_exception(1'b0),
      .i_vec_idle(1'b1),
      .i_older_vec_store_busy(1'b0),
      .i_vcfg_commit_valid(1'b0),
      .i_vl_trim_pending(1'b0),
      .i_flush_en(1'b0),
      .i_csr_wb_pending(1'b0),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed(i_int_take_armed),
      .i_vl(16'd4),
      .i_vtype(9'h10),
      .i_vstart(16'd0),
      .o_rf_read_addr(rf_addr),
      .i_rf_read_data(rf_addr == 5'd11 ? stride : base),
      .i_vrf_read_grant(1'b1),
      .i_vrf_read_data({{(VLEN - 4) {1'b0}}, mask}),
      .i_translate(translate),
      .i_eff_priv_u(1'b1),
      .i_sum(1'b0),
      .i_mxr(1'b0),
      .i_pm_mode(i_pm_mode),
      .i_tlb_invalidate(1'b0),
      .o_walk_req_valid(wr_valid),
      .i_walk_req_ready(walk_ready),
      .o_walk_vpn(wr_vpn),
      .i_walk_resp_valid(wr_answer),
      .i_walk_resp(wr_resp),
      .i_grant(1'b1),
      .o_vhead_complete(complete),
      .o_cdb_done(cdb_done),
      .o_vl_trim_valid(),
      .o_vl_trim(),
      .o_desc_valid(desc),
      .i_vmu_done(done),
      .i_vmu_fatal(1'b0),
      .i_unc_port_ready(1'b1),
      .o_unc_req_valid(unc_req),
      .o_unc_req_addr(unc_addr),
      .i_unc_resp_valid(unc_resp),
      .i_unc_resp_data('0),
      .i_unc_resp_error(1'b0)
  );

  // Faults that report an address.
  wire [riscv_pkg::ExcCauseWidth-1:0] cause = complete.exc_cause;
  wire address_fault = (cause == riscv_pkg::ExcLoadAddrMisalign[riscv_pkg::ExcCauseWidth-1:0]) ||
                       (cause == riscv_pkg::ExcLoadAccessFault[riscv_pkg::ExcCauseWidth-1:0]) ||
                       (cause == riscv_pkg::ExcLoadPageFault[riscv_pkg::ExcCauseWidth-1:0]);
  wire fault_done = complete.valid && complete.exception;
  logic [3:0] tval_is, vpn_is, unc_is;
  always_comb begin
    for (int k = 0; k < 4; k++) begin
      tval_is[k] = complete.value == masked[k];
      vpn_is[k]  = wr_vpn == elem_vpn[k];
      unc_is[k]  = unc_addr == unc_pa[k];
    end
  end
  // The earliest elements share the first element's page unless a stride or an
  // array of elements reaches the next one.
  wire p1_page = tval_is[1] && elem_vpn[1] != elem_vpn[0];
  wire fault_p1 = fault_done && address_fault && (tval_is[1] || tval_is[2] || tval_is[3]) &&
                  !tval_is[0];

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    a_pm_mode : assume (i_pm_mode == 2'd2 || i_pm_mode == 2'd3);
    a_form : assume (form != 2'd3);
    a_aligned : assume (base[1:0] == 2'd0 && stride[1:0] == 2'd0);
    if (!rst) begin
      if (cdb_done) cdb_seen <= 1'b1;
      commit <= cdb_done;
      if (wr_valid && walk_ready) begin
        walk_pending <= 1'b1;
        pending_vpn  <= wr_vpn;
      end
      if (wr_answer) walk_pending <= 1'b0;
      if (done) launched <= 1'b0;
      if (desc) launched <= 1'b1;
      if (unc_req) unc_pending <= 1'b1;
      if (unc_resp) unc_pending <= 1'b0;

      // The tval of an address fault, the page of a walk request and the
      // address of an uncached beat are each the masked address of an element.
      if (fault_done && address_fault) begin
        p_fault_address : assert (|tval_is);
      end
      if (wr_valid) begin
        p_walk_page : assert (|vpn_is);
      end
      if (unc_req) begin
        p_unc_address : assert (|unc_is);
      end

      cover (fault_done && address_fault && translate && tval_is[0] && has_tag && !tval_is[1]);
      cover (fault_p1 && p1_page && translate && has_tag && form == 2'd0 && i_pm_mode == 2'd2);
      cover (fault_p1 && p1_page && translate && has_tag && form == 2'd0 && i_pm_mode == 2'd3);
      cover (fault_p1 && !translate && has_tag && form == 2'd0);
      cover (wr_valid && translate && form == 2'd0 && vpn_is[1] && wr_vpn != elem_vpn[0] &&
             has_tag);
      cover (unc_req && !translate && has_tag);
      cover (unc_req && translate && has_tag);
      cover (fault_done && address_fault && form != 2'd0 && translate && tval_is[0] && has_tag);
      cover (unc_req && form != 2'd0 && !translate && has_tag);
    end
  end
endmodule
