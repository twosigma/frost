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

// Arbitrary engine, head and VMU responses. Check the production observer
// before the edge, including two consecutive samples around a reset.
module vec_pmu_formal (
    input logic i_clk,
    input logic i_rst,
    input logic [15:0] pulses,
    input logic active,
    input logic [4:0] beats,
    input logic load_fire,
    input logic store_fire,
    input logic issue_wait,
    input logic mem_wait,
    input logic iter,
    input logic concurrent,
    input logic queued,
    input logic dequeue,
    input logic denied,
    input logic descriptor_q,
    input logic port_q,
    input logic dependency_q
);
  logic [1:0] valid = '0;
  always_ff @(posedge i_clk) begin
    valid <= {valid[0], 1'b1};
    if (valid[1]) begin
      if ($past(i_rst) || $past(i_rst, 2)) begin
        p_clear : assert (pulses == 0);
      end else begin
        p_work : assert (pulses[5:0] == $past({beats, active}, 2));
        p_memory : assert (pulses[7:6] == $past({store_fire, load_fire}, 2));
        p_front : assert (pulses[8] == $past(issue_wait, 2));
        p_other : assert (pulses[15:12] == {1'b0, $past({concurrent, iter, mem_wait}, 2)});
        // Reconstruct priority using the actual queue handshakes. A
        // denied read can occur even with no queued arithmetic.
        if ($past(queued && !dequeue, 2) && $past(descriptor_q)) begin
          p_descriptor : assert (pulses[11:9] == 3'b100);
        end else if ($past(denied, 2) || ($past(queued && !dequeue, 2) && $past(port_q))) begin
          p_port : assert (pulses[11:9] == 3'b010);
        end else begin
          p_dependency :
          assert (pulses[11:9] == {2'b00, $past(queued && !dequeue, 2) && $past(dependency_q)});
        end
      end
    end
  end
endmodule

bind vec_unit vec_pmu_formal observer_properties (
    .i_clk,
    .i_rst,
    .pulses(o_vec_pmu_pulse_q),
    .active(!vec_backend_idle || pmu_head_active || xs != X_IDLE || ov_state_q != OV_IDLE),
    .beats(pmu_beats),
    .load_fire(vmu_xw_en && (|vmu_xw_be)),
    .store_fire(o_lc_req_write && o_lc_req_valid && i_lc_req_ready),
    .issue_wait(o_commit_hold || xs == X_WAIT ||
        (count_q == 0 && pmu_rob_live_q && head_uses_viq_q[head_tag_q] && !cpush_valid_q)),
    .mem_wait(pmu_head_wait || pmu_vmu_wait),
    .iter(pmu_iter || pmu_head_run),
    .concurrent(pmu_concurrent),
    .queued(count_q != 0),
    .dequeue(pop),
    .denied(|({vmu_xr_req, vhead_vrf_read_req, ov_port4_req} & ~port4_grant)),
    .descriptor_q(pmu_memory_q),
    .port_q(pmu_port_q),
    .dependency_q(pmu_raw_q || pmu_group_raw_q)
);
