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

// The included region is the off-head path from vec_unit, checked against
// that source by the fast gate. Its boundary controls are equal and arbitrary;
// port-4 read data are independent in every cycle, including capture cycles.
module zvkt_vtox_formal #(
    parameter int unsigned VLEN = 256
) (
    input logic i_clk
);
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned RobDepth = riscv_pkg::ReorderBufferDepth;
  localparam bit ZvvmComputeEnabled = riscv_pkg::zvvm_compute_enabled(1'b1, VLEN);
  typedef enum logic [2:0] {X_IDLE} head_state_e;
  (* anyseq *) logic i_rst, i_rob_empty, flush_spec_d1_q, i_flush_en, i_grant;
  (* anyseq *) logic [TagW-1:0] head_tag_q, i_flush_tag;
  (* anyseq *)logic [RobDepth-1:0] ov_pend_q;
  (* anyseq *)logic [RobDepth-1:0] rob_half_q;
  (* anyseq *) logic [RobDepth-1:0] rob_vload_q, rob_vwrite_q, rob_wr_v0_q, rob_vl_chg_q;
  (* anyseq *) logic [RobDepth-1:0][4:0] rob_vd_q;
  (* anyseq *) logic [RobDepth-1:0][1:0] rob_wlog2_q, meta_sew;
  (* anyseq *) logic [RobDepth-1:0][4:0] meta_vs2;
  logic [10:0] vtox_meta_q[RobDepth];
  // VMV.X.S has funct3=010, vs1=0 and vm=1: the four metadata flags are zero.
  for (genvar t = 0; t < RobDepth; t++) begin : gen_meta
    assign vtox_meta_q[t] = {meta_sew[t], meta_vs2[t], 4'b0};
  end
  // The arithmetic mask includes products and reductions awaiting writeback.
  (* anyseq *) logic [31:0] viq_all_wr_mask, arith_res_wr, vmu_load_mask;
  (* anyseq *) logic desc_launch_valid, desc_launch_is_store;
  (* anyseq *) logic vmem_desc_valid_q, vmem_desc_is_store_q, push, varith_commit_only;
  // The second retired descriptor entry; the projection reads only its kind.
  typedef struct packed {logic is_store;} vmem_tail_t;
  (* anyseq *) logic vmem_tail_valid_q;
  (* anyseq *) vmem_tail_t vmem_tail_q;
  (* anyseq *) logic cpush_valid_q, i_vcfg_commit_valid, o_vl_trim_valid, i_csr_wb_pending;
  (* anyseq *) logic vmu_busy_q, vhead_port_claim_q, vec_backend_idle, o_vmem_head_shield;
  (* anyseq *) logic vmu_xr_req, vhead_vrf_read_req, vmu_xr_en, vhead_vrf_read_en;
  (* anyseq *) logic [4:0] vmu_xr_addr, vhead_vrf_read_addr;
  (* anyseq *)logic [ 2:0] xs;
  (* anyseq *)logic [15:0] i_vl;
  (* anyseq *) riscv_pkg::fu_complete_t vhead_complete, vtox_only_complete;
  (* anyseq *) logic [1:0][VLEN-1:0] read_data;
  logic started = 1'b0;
  always_comb if (!started) assume (i_rst);
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    logic [TagW-1:0] ov_tag_q, ov_pick_tag;
    logic ov_accept, ov_done, o_idle, ov_port4_req;
    logic [2:0] port4_grant;
    logic [4:0] xr_addr;
    wire [VLEN-1:0] xr_data = read_data[c];
    riscv_pkg::fu_complete_t ov_complete;
    `include "zvkt_vtox_body.svh"
    wire in_idle = ov_state_q == OV_IDLE;
    wire in_check = ov_state_q == OV_CHK;
    wire in_capture = ov_state_q == OV_CAP_MV;
    wire in_out = ov_state_q == OV_OUT;
  end
  logic accepted, captured, different, hazard_seen, port_seen, grant_wait_seen;
  logic flush_wait_seen, handoff_seen;
  logic [1:0] captured_sew;
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (i_rst || flush_spec_d1_q || gen_copy[0].ov_partial_killed) begin
      accepted <= 1'b0;
      captured <= 1'b0;
      different <= 1'b0;
      hazard_seen <= 1'b0;
      port_seen <= 1'b0;
      grant_wait_seen <= 1'b0;
      flush_wait_seen <= 1'b0;
      handoff_seen <= 1'b0;
      captured_sew <= '0;
    end else begin
      if (gen_copy[0].ov_accept && gen_copy[0].ov_done) handoff_seen <= 1'b1;
      if (gen_copy[0].ov_accept) begin
        accepted <= 1'b1;
        captured <= 1'b0;
        different <= 1'b0;
        hazard_seen <= 1'b0;
        port_seen <= 1'b0;
        grant_wait_seen <= 1'b0;
        flush_wait_seen <= 1'b0;
      end
      if (accepted && gen_copy[0].in_check) begin
        if (gen_copy[0].ov_hazard) hazard_seen <= 1'b1;
        if (gen_copy[0].ov_port4_busy) port_seen <= 1'b1;
      end
      if (accepted && gen_copy[0].in_capture) begin
        captured <= 1'b1;
        captured_sew <= gen_copy[0].ov_sew_q;
        different <= gen_copy[0].ov_mv_res != gen_copy[1].ov_mv_res;
      end
      if (captured && gen_copy[0].ov_complete.valid && !gen_copy[0].ov_done)
        grant_wait_seen <= 1'b1;
      if (captured && gen_copy[0].in_out && i_flush_en && i_grant) flush_wait_seen <= 1'b1;
    end
    if (started && !i_rst) begin
      if ($past(
              !i_rst && !flush_spec_d1_q && !gen_copy[0].ov_partial_killed &&
          gen_copy[0].ov_done && gen_copy[0].ov_accept
          )) begin
        p_result_handoff :
        assert (gen_copy[0].in_check && gen_copy[0].ov_tag_q == $past(gen_copy[0].ov_pick_tag));
      end
      if ($past(
              !i_rst && !flush_spec_d1_q && !gen_copy[0].ov_partial_killed &&
          gen_copy[0].in_out && !gen_copy[0].ov_done
          )) begin
        p_result_retained :
        assert (gen_copy[0].in_out && $stable(
            gen_copy[0].ov_tag_q
        ) && $stable(
            gen_copy[0].ov_res_q
        ));
      end
      c_result_handoff : cover (gen_copy[0].ov_accept && gen_copy[0].ov_done);
      c_result_handoff_done : cover (handoff_seen && gen_copy[0].ov_done);
      if (i_flush_en) begin
        p_flush_pause : assert (!gen_copy[0].ov_complete.valid && !gen_copy[0].ov_done);
      end
      if ($past(
              !i_rst && !flush_spec_d1_q && !gen_copy[0].ov_partial_killed &&
                i_flush_en && gen_copy[0].in_out
          )) begin
        p_flush_survivor : assert (gen_copy[0].in_out);
        p_flush_payload : assert ($stable(gen_copy[0].ov_tag_q) && $stable(gen_copy[0].ov_res_q));
      end
      assert (gen_copy[0].ov_state_q == gen_copy[1].ov_state_q);
      assert (gen_copy[0].backend_wr_mask_q == gen_copy[1].backend_wr_mask_q);
      assert (gen_copy[0].backend_push_d1_q == gen_copy[1].backend_push_d1_q);
      assert (gen_copy[0].backend_vload_d1_q == gen_copy[1].backend_vload_d1_q);
      assert (gen_copy[0].ov_accept == gen_copy[1].ov_accept);
      assert (gen_copy[0].ov_xr_en == gen_copy[1].ov_xr_en);
      assert (gen_copy[0].ov_port4_req == gen_copy[1].ov_port4_req);
      assert (gen_copy[0].port4_grant == gen_copy[1].port4_grant);
      // Ownership selects the shared address. With neither an external
      // owner nor an off-head read, payload metadata may be uninitialized.
      if (gen_copy[0].ov_xr_en || (|gen_copy[0].port4_grant[2:1]))
        assert (gen_copy[0].xr_addr == gen_copy[1].xr_addr);
      assert (gen_copy[0].ov_done == gen_copy[1].ov_done);
      assert (gen_copy[0].o_idle == gen_copy[1].o_idle);
      assert (gen_copy[0].ov_complete.valid == gen_copy[1].ov_complete.valid);
      if (!gen_copy[0].in_idle) begin
        assert (gen_copy[0].ov_tag_q == gen_copy[1].ov_tag_q);
        assert (gen_copy[0].ov_sew_q == gen_copy[1].ov_sew_q);
        assert (gen_copy[0].ov_vs2_q == gen_copy[1].ov_vs2_q);
        assert (!gen_copy[0].ov_is_mask_red && !gen_copy[1].ov_is_mask_red);
        assert (!gen_copy[0].ov_masked && !gen_copy[1].ov_masked);
        assert (!gen_copy[0].ov_is_fp_mv && !gen_copy[1].ov_is_fp_mv);
        assert (!gen_copy[0].ov_is_first && !gen_copy[1].ov_is_first);
      end
      if (accepted && captured && different && gen_copy[0].ov_done &&
          gen_copy[0].ov_complete.value != gen_copy[1].ov_complete.value) begin
        for (int s = 0; s < 4; s++) cover (captured_sew == 2'(s));
        cover (hazard_seen);
        cover (port_seen);
        cover (grant_wait_seen);
        cover (flush_wait_seen);
      end
    end
  end
endmodule
