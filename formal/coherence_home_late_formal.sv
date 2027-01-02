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

`include "coherence_types.svh"


// The D packet accepted beside the fast port owns the value appearing on
// the ordinary D port one cycle later, even when a fast header is waiting.
// Check both the parallel endpoint record and the actual dispatch read.
module coherence_home_late_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_d_valid,
    input logic o_d_ready,
    input logic o_fast_ready,
    input logic other,
    input logic [343:0] i_d,
    input logic i_fast_valid,
    input logic [343:0] i_fast_d,
    input logic [1:0] chosen,
    input logic [1:0] work_slot,
    input logic [7:0] sample_slot,
    input logic [3:0][343:0] work,
    input logic [3:0] live,
    input logic dispatch_valid,
    input logic [5:0] dispatch_tid,
    input logic [343:0] dispatch
);
  `FROST_COHERENCE_TYPES(32)
  coh_d_t ordinary, fast, captured, selected;
  logic [1:0] past = '0;
  logic [1:0] slot_q, loading_q;
  logic accept_q, loading, overlap, cold, fresh, first;
  // Cover a clean start without unrelated responses. Only the witnesses
  // depend on these flags. The assertions leave the fast port unrestricted.
  assign ordinary = i_d;
  assign fast = i_fast_d;
  assign captured = work[slot_q];
  assign selected = dispatch;
  always_ff @(posedge i_clk) begin
    past <= {past[0], 1'b1};
    if (!past[0]) assume (i_rst);
    loading <= !i_rst && i_d_valid && o_d_ready && ordinary.opcode == coherence_pkg::DMAWrite;
    loading_q <= chosen;
    slot_q <= loading_q;
    accept_q <= !i_rst && loading;
    cold <= i_rst || (cold && !i_d_valid && !i_fast_valid && !other);
    fresh <= cold && !i_fast_valid && !other && coherence_pkg::legal_q(
        ordinary.q
    ) && coherence_pkg::legal_opcode(
        ordinary.q, ordinary.opcode
    ) && ordinary.q.src == 2 && ordinary.q.epoch == 0 && ordinary.addr[4:0] == 0;
    first <= fresh && !other;
    overlap <= i_fast_valid && !o_fast_ready && !i_d_valid && coherence_pkg::legal_q(
        fast.q
    ) && coherence_pkg::legal_opcode(
        fast.q, fast.opcode
    ) && fast.q.src == 0 && fast.q.epoch == 0 && fast.addr[4:0] == 0 &&
        fast.opcode == coherence_pkg::GetS && fast.wdata != ordinary.wdata;
    if (past[0] && !i_rst) p_sample_slot : assert (sample_slot == {4{work_slot}});
    if (&past && accept_q && !i_rst) begin
      p_payload :
      assert ({captured.mask, captured.wdata} == $past({ordinary.mask, ordinary.wdata}));
      if (dispatch_tid == 6'(slot_q)) begin
        p_dispatch_payload :
        assert ({selected.mask, selected.wdata} == $past({ordinary.mask, ordinary.wdata}));
      end
      p_header :
      assert (live[slot_q] && captured.q == $past(
          ordinary.q, 2
      ) && captured.addr == $past(
          ordinary.addr, 2
      ) && captured.opcode == coherence_pkg::DMAWrite);
      c_dispatch :
      cover (first && dispatch_valid && dispatch_tid == 6'(slot_q) &&
             selected.mask[31] && selected.wdata[255] != $past(
          ordinary.wdata[255], 2
      ));
      c_change :
      cover (first && !$past(
          i_d_valid || i_fast_valid
      ) && captured.mask[31] && captured.wdata[255] != $past(
          ordinary.wdata[255], 2
      ));
      c_overlap :
      cover (first && overlap && captured.mask != $past(
          fast.mask
      ) && captured.mask[31] && captured.wdata[255] != $past(
          fast.wdata[255]
      ));
    end
  end
endmodule

bind coherence_home coherence_home_late_formal late (
    .i_clk,
    .i_rst,
    .i_d_valid,
    .o_d_ready,
    .i_d,
    .i_fast_valid,
    .o_fast_ready,
    .i_fast_d,
    .other(i_fatal_stop || i_w_valid || i_r_valid || i_c_valid || i_mem_resp_valid),
    .chosen(completions.free_slot_index),
    .work_slot(completions.work_slot_q),
    .sample_slot(completions.gen_work_data.sample_slot_q),
    .work(completions.work),
    .live(completions.live),
    .dispatch_valid(completions.o_work_valid),
    .dispatch_tid(completions.o_work_tid),
    .dispatch(completions.o_work)
);
