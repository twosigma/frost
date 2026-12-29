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

// Carry the live CSR index across retirement, queue staging, stalls and
// issue. Track the last writer of every physical slot independently.
module vec_restart_queue_formal #(
    localparam int unsigned Width = 32 + 64 + 16 + 9 + 16 + 2 + 3
) (
    input logic i_clk,
    input logic i_rst,
    input logic retire,
    input logic [31:0] commit_insn,
    input logic [15:0] i_vstart,
    input logic [15:0] i_vl,
    input logic push,
    input logic pop,
    input logic issue,
    input logic [2:0] head,
    input logic [2:0] tail,
    input logic [7:0] valid,
    input logic [Width-1:0] packet[8],
    input logic [15:0] restart,
    input logic [2:0] sew,
    lmul,
    input logic [31:0] insn,
    input logic [15:0] vl
);
  localparam int unsigned Bits = 32 + 16 + 16;
  logic [Bits-1:0] expected[8];
  logic [Bits-1:0] staged;
  logic started = 0;
  logic [7:0] full;
  logic stalled;
  wire dot = riscv_pkg::vector_dot4(insn);
  always_ff @(posedge i_clk) begin
    if (!started) assume (i_rst);
    started <= 1;
    staged  <= {commit_insn, i_vl, i_vstart};
    stalled <= !i_rst && valid[head] && !pop;
    if (i_rst) full <= '0;
    else begin
      if (pop) full[head] <= 0;
      if (push) begin
        full[tail] <= 1;
        expected[tail] <= staged;
      end
    end
    if (started) begin
      p_stage : assert (push == $past(!i_rst && retire));
      p_positions :
      assert ($past(
          i_rst
      ) ? {head, tail} == 0 : head == ($past(
          head
      ) + 3'($past(
          pop
      ))) && tail == ($past(
          tail
      ) + 3'($past(
          push
      ))));
      p_slots : assert (valid == full);
      if (valid[head]) p_engine : assert ({insn, vl, restart} == expected[head]);
      if (!i_rst && issue && valid[head] && dot) begin
        c_restart :
        cover (restart == 9 && vl == 15 && i_vstart == 0 && stalled &&
              sew == 2 && lmul == 1 && insn == {6'b101000,1'b1,5'd8,5'd10,3'b010,5'd12,7'h57});
        c_next : cover (push && restart == 0 && staged[15:0] != 0 && head != tail);
      end
      c_wrap : cover (!i_rst && push && tail == 7 && staged[15:0] == 9);
    end
  end
  for (genvar k = 0; k < 8; k++) begin : gen_entry
    wire [Width-1:0] word = packet[k];
    always_ff @(posedge i_clk) begin
      if (started && valid[k])
        p_saved : assert ({word[Width-1-:32], word[Width-97-:16], word[20:5]} == expected[k]);
    end
  end
endmodule

bind vec_unit vec_restart_queue_formal restart_queue (
    .i_clk,
    .i_rst,
    .retire(varith_commit_only),
    .commit_insn(insn_q[i_commit_tag]),
    .i_vstart,
    .i_vl,
    .push,
    .pop,
    .issue(pop_int_exec),
    .head(head_q),
    .tail(tail_q),
    .valid(viq_valid_q),
    .packet(viq_q),
    .restart(u_engine.i_vstart),
    .sew(u_engine.i_vsew),
    .lmul(u_engine.i_vlmul),
    .insn(u_engine.i_insn),
    .vl(u_engine.i_vl)
);
