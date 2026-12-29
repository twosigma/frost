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

// A stride-eight word load fits in one page. Its translated NC or IO leaf
// forces a span candidate back to the element path. Observe the first beat.
module vec_head_pbmt_formal (
    input logic i_clk
);
  (* anyconst *)logic io;
  logic rst = 1'b1;
  logic walk_req, walk_valid, walked;
  logic [riscv_pkg::Sv39VpnBits-1:0] vpn, vpn_q;
  riscv_pkg::ptw_resp_t resp;
  logic [4:0] rf_addr;
  logic hold, ready, valid, pbmt, write;
  logic [riscv_pkg::PhysAddrBits-1:0] addr;

  // Answer each accepted request one cycle later. Model the registered
  // grant of the shared uncached port with no other traffic.
  always_ff @(posedge i_clk) begin
    rst   <= 1'b0;
    vpn_q <= vpn;
    if (rst) begin
      walk_valid <= 1'b0;
      walked <= 1'b0;
      ready <= 1'b0;
    end else begin
      walk_valid <= walk_req;
      if (walk_valid && vpn_q == 27'h400) walked <= 1'b1;
      ready <= hold && !valid;
    end
  end
  always_comb begin
    resp = '0;
    resp.vpn = vpn_q;
    resp.ppn = 44'h1;
    resp.perm_r = 1'b1;
    resp.perm_w = 1'b1;
    resp.perm_d = 1'b1;
    resp.pbmt = io ? riscv_pkg::PbmtIo : riscv_pkg::PbmtNc;
    resp.fault_kind = riscv_pkg::DFAULT_NONE;
  end

  vec_head_mmu #(
      .VLEN(256),
      .STRIDE_SPAN(1'b1)
  ) dut (
      .i_clk,
      .i_rst(rst),
      .i_head_tag('0),
      .i_rob_empty(1'b0),
      .i_head_safe(1'b1),
      .i_head_is_vmem(1'b1),
      .i_head_insn(32'h0ab5_6407),  // vlse32.v v8, (x10), x11
      .i_head_vmt_idx('0),
      .i_flush_all(1'b0),
      .i_fatal_stop(1'b0),
      .i_commit_valid(1'b0),
      .i_commit_tag('0),
      .i_commit_exception(1'b0),
      .i_vec_idle(1'b1),
      .i_csr_wb_pending(1'b0),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed(1'b0),
      .i_vl(16'd4),
      .i_vtype(9'h10),
      .i_vstart('0),
      .o_rf_read_addr(rf_addr),
      .i_rf_read_data(rf_addr == 5'd11 ? 64'd8 : 64'h400100),
      .i_vrf_read_grant(1'b1),
      .i_vrf_read_data('1),
      .i_translate(1'b1),
      .i_eff_priv_u(1'b0),
      .i_sum(1'b0),
      .i_mxr(1'b0),
      .i_pm_mode(riscv_pkg::EnvcfgPmmOff),
      .i_tlb_invalidate(1'b0),
      .o_walk_req_valid(walk_req),
      .i_walk_req_ready(1'b1),
      .o_walk_vpn(vpn),
      .i_walk_resp_valid(walk_valid),
      .i_walk_resp(resp),
      .i_grant(1'b1),
      .i_vmu_done(1'b0),
      .i_vmu_fatal(1'b0),
      .o_unc_bus_hold(hold),
      .i_unc_port_ready(ready),
      .o_unc_req_valid(valid),
      .o_unc_req_pbmt(pbmt),
      .o_unc_req_write(write),
      .o_unc_req_addr(addr)
  );

  always_ff @(posedge i_clk) begin
    if (!rst && walked && valid && !write && addr == 'h1100) begin
      c_nc : cover (!io && pbmt);
      c_io : cover (io && pbmt);
    end
  end
endmodule
