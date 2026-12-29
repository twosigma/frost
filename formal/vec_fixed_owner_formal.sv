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

// Check the issue premise of vec_int_idle and vec_fixed_stream_formal.
// Observe every queue history from reset up to a queue overflow (itself
// an assertion failure in vec_unit, including the full pop/push case
// as a legal transition). Do not restrict classes, pairing, readiness,
// or the timing and contents of surrounding commands.
module vec_fixed_owner_formal (
    input logic i_clk,
    i_rst,
    push,
    pop,
    input logic [2:0] head_q,
    tail_q,
    input logic [3:0] count_q,
    input logic [141:0] viq_q[8],
    input logic [10:0] viq_stream_q[8],
    input logic stream_clear_q,
    pop_int_exec,
    aux_idle,
    eng_int_finishing,
    eng_int_stream_ready,
    input logic issue,
    input logic [31:0] insn,
    input logic [15:0] vl,
    start
);
  `include "vec_stream_form.svh"
  logic synced = 0;
  always @(posedge i_clk) begin
    if (i_rst) synced <= 1;
    else if (push && count_q == 8 && !pop) synced <= 0;
  end

  always_comb
    if (synced) begin
      assert (count_q <= 8 && tail_q == head_q + count_q[2:0]);
      for (int k = 0; k < 8; k++)
      if ({1'b0, 3'(k) - head_q} < count_q && viq_stream_q[k][10])
        assert (stream_form(viq_q[k][141:110], viq_q[k][45:30], viq_q[k][20:5]));
      if (stream_clear_q) assert (count_q != 0 && viq_stream_q[head_q][10]);
      assert (issue == pop_int_exec);
      if (issue) begin
        assert (count_q != 0);
        p_fixed_owner_legal_handoff :
        assert (aux_idle || eng_int_finishing || (eng_int_stream_ready && stream_form(
            insn, vl, start
        )));
      end
    end
endmodule

bind vec_unit vec_fixed_owner_formal owner (
    .i_clk,
    .i_rst,
    .push,
    .pop,
    .head_q,
    .tail_q,
    .count_q,
    .viq_q,
    .viq_stream_q,
    .stream_clear_q,
    .pop_int_exec,
    .aux_idle(u_engine.u_int_exec.o_idle),
    .eng_int_finishing(u_engine.u_int_exec.o_finishing),
    .eng_int_stream_ready(u_engine.u_int_exec.o_stream_ready),
    .issue(u_engine.u_int_exec.i_valid),
    .insn(u_engine.u_int_exec.i_insn),
    .vl(u_engine.u_int_exec.i_vl),
    .start(u_engine.u_int_exec.i_vstart)
);
