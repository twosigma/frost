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
 * IMMU bench with a clocked fetch-PC register like fetch_pc_decoupled's,
 * including its registered page-end bit. i_pc_update_en permits PC changes
 * only at clock edges, preserving retag bubbles and simultaneous PC/walk
 * transitions. IMMU detects changes by comparing the PC with its result tag.
 *
 * Expose validity copies for comparison across translation and fault changes.
 * Separate walker-response fields let cocotb drive them portably.
 */
module immu_test_harness #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned NUM_ENTRIES = 16,
    parameter int unsigned PA_VALID_COPIES = riscv_pkg::FetchPaHoldCopies,
    parameter int unsigned FETCH_PAGE_KEYS = 2
) (
    input logic i_clk,
    input logic i_rst,

    input logic i_active,
    input logic i_priv_u,
    input logic i_tlb_invalidate,
    input logic i_full_flush,
    // TLB flush filter. i_tlb_invalidate also flushes every entry, so a test
    // that sets only it sees a flush-all. i_keep_entries turns the pulse into
    // a pure "translation changed" event (a satp ASID switch).
    input logic i_keep_entries,
    input logic i_flush_use_va,
    input logic [riscv_pkg::Sv39VpnBits-1:0] i_flush_vpn,
    input logic i_flush_use_asid,
    input logic [riscv_pkg::AsidBits-1:0] i_flush_asid,
    input logic [riscv_pkg::AsidBits-1:0] i_asid,

    input logic i_pc_update_en,
    input logic [XLEN-1:0] i_pc_d,
    output logic [XLEN-1:0] o_pc,

    output logic [riscv_pkg::PhysAddrBits-1:0] o_pa0,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_pa1,
    output logic o_pa_valid,
    output logic [PA_VALID_COPIES-1:0] o_pa_valid_copy,
    output logic o_fault0,
    output logic o_fault0_page,
    output logic o_fault1,
    output logic o_fault1_page,
    output logic o_line_after_ok,

    output logic o_walk_req_valid,
    input logic i_walk_req_ready,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,

    input logic i_walk_resp_valid,
    input logic [1:0] i_walk_resp_fault_kind,
    input logic [riscv_pkg::Sv39VpnBits-1:0] i_walk_resp_vpn,
    input logic [riscv_pkg::PtePpnBits-1:0] i_walk_resp_ppn,
    input logic [1:0] i_walk_resp_level,
    input logic i_walk_resp_perm_r,
    input logic i_walk_resp_perm_w,
    input logic i_walk_resp_perm_x,
    input logic i_walk_resp_perm_u,
    input logic i_walk_resp_perm_d,
    input logic i_walk_resp_perm_g,
    input logic [1:0] i_walk_resp_pbmt
);

  logic [XLEN-1:0] pc_q;
  logic pc_page_cross_q;
  riscv_pkg::ptw_resp_t walk_resp;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pc_q <= '0;
      pc_page_cross_q <= 1'b0;
    end else if (i_pc_update_en) begin
      pc_q <= i_pc_d;
      pc_page_cross_q <= &i_pc_d[11:2];
    end
  end

  assign o_pc = pc_q;

  always_comb begin
    walk_resp = '0;
    walk_resp.fault_kind = riscv_pkg::data_fault_kind_e'(i_walk_resp_fault_kind);
    walk_resp.vpn = i_walk_resp_vpn;
    walk_resp.ppn = i_walk_resp_ppn;
    walk_resp.level = i_walk_resp_level;
    walk_resp.perm_r = i_walk_resp_perm_r;
    walk_resp.perm_w = i_walk_resp_perm_w;
    walk_resp.perm_x = i_walk_resp_perm_x;
    walk_resp.perm_u = i_walk_resp_perm_u;
    walk_resp.perm_d = i_walk_resp_perm_d;
    walk_resp.perm_g = i_walk_resp_perm_g;
    walk_resp.pbmt = i_walk_resp_pbmt;
  end

  riscv_pkg::tlb_flush_t tlb_flush;
  always_comb begin
    tlb_flush.en       = i_tlb_invalidate && !i_keep_entries;
    tlb_flush.use_va   = i_flush_use_va;
    tlb_flush.vpn      = i_flush_vpn;
    tlb_flush.use_asid = i_flush_use_asid;
    tlb_flush.asid     = i_flush_asid;
  end

  immu #(
      .XLEN(XLEN),
      .NUM_ENTRIES(NUM_ENTRIES),
      .PA_VALID_COPIES(PA_VALID_COPIES),
      .FETCH_PAGE_KEYS(FETCH_PAGE_KEYS)
  ) u_immu (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_active(i_active),
      .i_priv_u(i_priv_u),
      .i_tlb_invalidate(i_tlb_invalidate),
      .i_tlb_flush(tlb_flush),
      .i_asid(i_asid),
      .i_full_flush(i_full_flush),
      .i_pc(pc_q),
      .i_pc_page_cross(pc_page_cross_q),
      .o_pa0(o_pa0),
`ifdef FROST_RVY
      .o_pa0_cached(),
`endif
      .o_pa1(o_pa1),
      .o_split_hint(),
      .o_pa_valid(o_pa_valid),
      .o_pa_valid_copy(o_pa_valid_copy),
      .o_fault0(o_fault0),
      .o_fault0_page(o_fault0_page),
      .o_fault1(o_fault1),
      .o_fault1_page(o_fault1_page),
      .o_split_tier(),
      .o_fault0_early(),
      .o_split_tier_early(),
      .o_line_after_ok(o_line_after_ok),
      .o_walk_req_valid(o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(o_walk_vpn),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_walk_resp(walk_resp)
  );

endmodule : immu_test_harness
