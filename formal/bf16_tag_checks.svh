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

// Both callers exclude iterative instructions before offering them. Prove
// the exclusion through PRE, including a prepared instruction that goes
// straight to EXTRACT. The tag at the registered head is meaningful only
// while the FIFO holds at least one beat.
always_comb begin
  if (past_valid) begin
    if (dut.state != 0) begin
      p_input :
      assert (!(dut.insn_q[31:26] inside {6'h20, 6'h21}) &&
                       !(dut.insn_q[31:26] == 6'h13 && dut.insn_q[19:15] == 0));
    end
    // The lane kind is reset-free. An old value is harmless in PRE and
    // before the first allocation. A prepared issue that skips PRE needs
    // a live context, even if the producer has already returned to IDLE.
    p_decode :
    assert (dut.lane_kind_q != 3'd2 ||
        (!dut.issue_q && (dut.state == 1 || (dut.state == 0 && !dut.context_busy))));
    p_no_split : assert (!dut.iter_flight_q && dut.iter_done_q == '0);
    p_queue :
    assert (dut.tag_count_q <= 6'd32 && dut.tag_tail_q == 5'(dut.tag_head_q + dut.tag_count_q));
    p_present : assert (dut.tag_present_q == (dut.tag_count_q != 0));
    p_room : assert (dut.tag_room_q == (dut.tag_count_q < 6'd32));
    p_forward : assert (dut.tag_forward_q == ({2{dut.tag_present_q}} & dut.forwardable_q));
    if (dut.tag_count_q != 0) begin
      p_metadata :
      assert ({dut.head_active_q, dut.head_context_q, dut.head_dw_q} ==
                           {dut.tag_active_q[dut.tag_head_q], dut.tag_context_q[dut.tag_head_q],
                            dut.tag_dw_q[dut.tag_head_q]});
      p_index : assert (dut.head_idx_q == dut.tags_q[dut.tag_head_q][7:0]);
      p_offset : assert (dut.head_byte_q == 7'(dut.tags_q[dut.tag_head_q] << dut.head_dw_q));
      p_write_row :
      assert (dut.head_waddr_q == dut.tag_vd_q[dut.tag_head_q] +
          5'((dut.tags_q[dut.tag_head_q] << dut.head_dw_q) >> 5));
    end
  end
end
