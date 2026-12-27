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

// Follow both registered transfers across the actual DTLB interface.
// Check the entire issue packet and the installed translation, including
// permissions that are absent from the PPN-only simulation comparison.
module dmmu_transfer_formal #(
    parameter  int unsigned Width = 1,
    localparam int unsigned Leaf  = riscv_pkg::PtePpnBits + 2 + 6
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_active,
    input logic i_flush_all,
    input logic i_iss_valid,
    input logic i_tlb_invalidate,
    input riscv_pkg::tlb_flush_t i_tlb_flush,
    input logic [riscv_pkg::AsidBits-1:0] i_asid,
    input logic iss_killed,
    input logic [Width-1:0] issue,
    input logic [Width-1:0] skid,
    input logic [Width-1:0] s1,
    input logic s0_valid_q,
    input logic s0_killed,
    input logic s1_valid_q,
    input logic s1_can_load,
    input logic s1_walk_asked_q,
    input logic s1c_refill_cap,
    input logic s1c_refill_valid_q,
    input logic [1:0] s1c_way_hit,
    input logic [riscv_pkg::Sv39VpnBits-1:0] vpn,
    input logic [Leaf-1:0] way0,
    input logic [Leaf-1:0] way1,
    input logic dtlb_install_valid,
    input riscv_pkg::ptw_resp_t dtlb_install
);
  logic started = 1'b0;
  wire slip = !s1_can_load && i_active && i_iss_valid && !iss_killed && !s0_valid_q;
  wire keep = !s1_can_load && s0_valid_q && !s0_killed;
  wire transfer = s1_can_load && s0_valid_q && !s0_killed;
  wire [Leaf-1:0] selected = s1c_way_hit[0] ? way0 : way1;
  wire [Leaf-1:0] installed = {
    dtlb_install.ppn,
    dtlb_install.pbmt,
    dtlb_install.perm_r,
    dtlb_install.perm_w,
    dtlb_install.perm_x,
    dtlb_install.perm_u,
    dtlb_install.perm_d,
    dtlb_install.perm_g
  };
  wire invalidate = i_tlb_invalidate || i_tlb_flush.en;
  always @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (!i_rst_n);
    if (started) begin
      if ($past(!i_rst_n || i_flush_all))
        p_empty :
        assert (!s0_valid_q);
        else begin
          p_skid : assert (s0_valid_q == $past(slip || keep));
          if ($past(slip)) p_capture : assert (skid == $past(issue));
          if ($past(keep)) p_hold : assert ($stable(skid));
          if ($past(transfer)) p_send : assert (s1_valid_q && s1 == $past(skid));
          c_slip : cover ($past(slip) && s0_valid_q);
          c_hold : cover ($past(keep) && s0_valid_q);
          c_send : cover ($past(transfer) && s1_valid_q);
        end
      p_refill : assert (s1c_refill_valid_q == $past(i_rst_n && !invalidate && s1c_refill_cap));
      if (s1c_refill_valid_q) begin
        p_no_walk : assert (!s1_walk_asked_q);
        p_fire : assert (dtlb_install_valid == (i_active && !invalidate && $stable(i_asid)));
        p_identity :
        assert (dtlb_install.vpn == $past(
            vpn
        ) && dtlb_install.level == 0 && dtlb_install.fault_kind == riscv_pkg::DFAULT_NONE);
        p_translation : assert (installed == $past(selected));
        c_install : cover (dtlb_install_valid && |dtlb_install.ppn);
        c_cancel : cover (invalidate && !dtlb_install_valid);
      end
    end
  end
endmodule

bind dmmu dmmu_transfer_formal #(
    .Width($bits(iss_in))
) transfers (
    .issue(iss_in),
    .skid(s0_q),
    .s1(s1_q),
    .vpn(s1_q.va[38:12]),
    .way0({
      riscv_pkg::PtePpnBits'({s1c_rd0.hi_nonzero, s1c_rd0.ppn}),
      s1c_rd0.pbmt,
      s1c_rd0.r,
      s1c_rd0.w,
      s1c_rd0.x,
      s1c_rd0.u,
      s1c_rd0.d,
      s1c_rd0.g
    }),
    .way1({
      riscv_pkg::PtePpnBits'({s1c_rd1.hi_nonzero, s1c_rd1.ppn}),
      s1c_rd1.pbmt,
      s1c_rd1.r,
      s1c_rd1.w,
      s1c_rd1.x,
      s1c_rd1.u,
      s1c_rd1.d,
      s1c_rd1.g
    }),
    .*
);
