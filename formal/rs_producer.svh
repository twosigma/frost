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

// verilog_syntax: parse-as-module-body

if (INT_B2B_WAKEUP) begin : gen_connected
  localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
  // Issues that take each lane's result, on any station.
  wire lane_take_0 = (u_int_rs.issue_fire &&
                        (u_int_rs.issue_src1_b2b_0 || u_int_rs.issue_src2_b2b_0)) ||
                       (u_int_rs.issue_fire_2 &&
                        (u_int_rs.issue2_b2b_sel[0] || u_int_rs.issue2_b2b_sel[2])) ||
                       (u_mem_rs.issue_fire &&
                        (u_mem_rs.issue_src1_b2b_0 || u_mem_rs.issue_src2_b2b_0)) ||
                       (u_mul_rs.issue_fire &&
                        (u_mul_rs.issue_src1_b2b_0 || u_mul_rs.issue_src2_b2b_0));
  wire lane_take_1 = (u_int_rs.issue_fire &&
                        (u_int_rs.issue_src1_b2b_1 || u_int_rs.issue_src2_b2b_1)) ||
                       (u_int_rs.issue_fire_2 &&
                        (u_int_rs.issue2_b2b_sel[1] || u_int_rs.issue2_b2b_sel[3])) ||
                       (u_mem_rs.issue_fire &&
                        (u_mem_rs.issue_src1_b2b_1 || u_mem_rs.issue_src2_b2b_1)) ||
                       (u_mul_rs.issue_fire &&
                        (u_mul_rs.issue_src1_b2b_1 || u_mul_rs.issue_src2_b2b_1));
  function automatic logic staged_tag(input riscv_pkg::cdb_broadcast_t lane);
    staged_tag = lane.valid &&
          ((int_rs_issue_staged && lane.tag == int_rs_issue_raw.rob_tag) ||
           (int_rs_issue_2_staged && lane.tag == int_rs_issue_2_raw.rob_tag));
  endfunction

  wire a = u_int_rs.dispatch_fire;
  wire b = u_int_rs.dispatch_fire_2;
  wire active = !speculative_flush_en && !speculative_flush_all;
  wire [1:0] staged = {int_rs_issue_2_staged, int_rs_issue_staged};
  wire [1:0][TagWidth-1:0] tag = {int_rs_issue_2_raw.rob_tag, int_rs_issue_raw.rob_tag};
  wire [1:0] hint = {int_rs_issue_writes_cdb_hint_2, int_rs_issue_writes_cdb_hint};
  wire held = staged[0] && !int_rs_fu_ready && !u_int_rs.stage2_should_flush;
  wire capture = lane_take_0 || lane_take_1;
  logic [4:0] quiet;
  logic closed, replay;
  logic hole, refill;
  logic [4:0] refill_tag;
  wire mixed = u_mem_rs.issue_fire && (u_mem_rs.issue_src1_b2b_0 ||
        u_mem_rs.issue_src1_b2b_1) && u_mem_rs.issue_src2_bypass;
  wire dual = u_mul_rs.issue_fire && u_mul_rs.issue_src1_b2b_0 && u_mul_rs.issue_src2_b2b_1;
  wire crossed = u_mul_rs.issue_fire && u_mul_rs.issue_src1_b2b_1 && u_mul_rs.issue_src2_b2b_0;
  wire four = &int_b2b_lane_admitted[MulB2bCopy] && cdb_bus_mul_qualified.valid &&
        cdb_bus_2_mul_qualified.valid && cdb_bus_mul_qualified.tag != cdb_bus_2_mul_qualified.tag &&
        alu_shim_out.value != alu2_shim_out.value;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      quiet  <= 16;
      closed <= 0;
      hole   <= 0;
      refill <= 0;
      replay <= 0;
    end else begin
      if (active && a)
        assert (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready &&
            int_rs_dispatch.rob_tag == o_alloc_resp.alloc_tag);
      if (active && b)
        assert (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready &&
            int_rs_dispatch_2.rob_tag == o_alloc_resp_2.alloc_tag);
      if (&staged) assert (tag[0] != tag[1]);
      assert (!(staged_tag(
          int_rs_cdb_0
      ) || staged_tag(
          int_rs_cdb_1
      ) || staged_tag(
          mem_rs_cdb_0
      ) || staged_tag(
          mem_rs_cdb_1
      ) || staged_tag(
          cdb_bus_mul_qualified
      ) || staged_tag(
          cdb_bus_2_mul_qualified
      )));
      for (int k = 0; k < 2; k++) begin
        if (active && staged[k]) begin
          if (a) assert (int_rs_dispatch.rob_tag != tag[k]);
          if (b) assert (int_rs_dispatch_2.rob_tag != tag[k]);
        end
        for (int c = 0; c < IntB2bExports; c++) begin
          assert (int_b2b_lane_valid[c][k] == (staged[k] && hint[k]));
          if (int_b2b_lane_valid[c][k]) assert (int_b2b_lane_tag[c][k] == tag[k]);
          assert (int_b2b_lane_admitted[c][k] == (int_b2b_lane_valid[c][k] && int_b2b_allow_q));
        end
      end
      if (fp_mem_contention) quiet <= 0;
      else if (quiet < 16) quiet <= quiet + 1;
      assert (int_b2b_allow_q == (quiet == 16));
      if (!int_b2b_allow_q && |int_b2b_lane_valid[0]) closed <= 1;
      c_wake_reopen : cover (closed && int_b2b_allow_q && capture);
      c_wake_secondary : cover ($past(u_int_rs.issue_fire_2) && int_b2b_lane_admitted[0][1]);
      c_wake_early :
      cover ($past(
          mem_rs_early_load_injected
      ) && ((cdb_bus_valid && cdb_bus.tag == $past(
          lq_fu_complete.tag
      )) || (cdb_bus_2_valid && cdb_bus_2.tag == $past(
          lq_fu_complete.tag
      ))));
      replay <= u_int_rs.i_intent_1 && !a && !b && active;
      c_wake_replay : cover (replay && a && capture);
      c_split_cancel_partial :
      cover (speculative_flush_en && i_alloc_req_2.alloc_valid && !a && !b);
      if (!active) begin
        hole   <= 0;
        refill <= 0;
      end else begin
        if (a || b || u_int_rs.issue_fire || u_int_rs.issue_fire_2)
          hole <= u_int_rs.count == 16 && u_int_rs.issue_fire &&
                u_int_rs.issue_idx == 15 && !u_int_rs.issue_fire_2;
        if (hole && u_int_rs.rs_valid == 16'h7fff && i_mul_rs_dispatch.valid && b &&
              !a && !u_int_rs.issue_fire && !u_int_rs.issue_fire_2) begin
          refill <= 1;
          refill_tag <= o_alloc_resp_2.alloc_tag;
        end
        c_split_refill :
        cover (refill && u_int_rs.issue_fire && u_int_rs.issue_idx == 15 &&
              u_int_rs.primary_issue_tag == refill_tag);
      end
    end
  end
  (* anyconst *) logic [TagWidth-1:0] watched;
  wire killed = speculative_flush_all || (speculative_flush_en && is_younger(
      watched, i_flush_tag, head_tag
  ));
  wire allocated = (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready &&
                      o_alloc_resp.alloc_tag == watched) ||
                     (i_alloc_req_2.alloc_valid && o_alloc_resp_2.alloc_ready &&
                      o_alloc_resp_2.alloc_tag == watched);
  wire take0 = lane_take_0 && tag[0] == watched;
  wire take1 = lane_take_1 && tag[1] == watched;
  wire [riscv_pkg::FLEN-1:0] word = take0 ? alu_shim_out.value : alu2_shim_out.value;
  wire bus0 = cdb_bus_valid && cdb_bus.tag == watched;
  wire bus1 = cdb_bus_2_valid && cdb_bus_2.tag == watched;
  logic live, reused, removed, prior_hold, released;
  logic [2:0] scenario;
  logic [riscv_pkg::FLEN-1:0] original, removed_word;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      live <= 0;
      scenario <= 0;
      removed <= 0;
      reused <= 0;
      released <= 0;
      prior_hold <= 0;
    end else begin
      if (live && !killed) begin
        assert (!allocated && rob_entry_valid[watched]);
        if (take0 || take1) assert (word == original);
        if (bus0) assert (cdb_bus.value == original);
        if (bus1) assert (cdb_bus_2.value == original);
      end
      prior_hold <= held && tag[0] == watched;
      if (killed || bus0 || bus1) begin
        live <= 0;
        released <= 0;
        scenario <= 0;
      end else begin
        if (take0 || take1) begin
          live <= 1;
          original <= word;
        end
        if (four && held && take0) scenario <= {mixed, crossed, dual};
        if (u_int_rs.stage2_accept && tag[0] == watched) released <= 1;
      end
      if (killed && prior_hold) begin
        removed <= 1;
        removed_word <= alu_shim_out.value;
        reused <= 0;
      end else if (allocated) reused <= removed;
      c_wake_new : cover (reused && (take0 || take1) && word != removed_word);
      if ((bus0 || bus1) && live && released && !killed) begin
        c_wake_dual : cover (scenario[0]);
        c_wake_crossed : cover (scenario[1]);
        c_wake_mixed : cover (scenario[2]);
      end
    end
  end
end
