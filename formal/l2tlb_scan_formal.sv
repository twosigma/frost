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

// Observe the production scan controller without constraining translation
// traffic. The scan flag is meaningful only during a flush.
module l2tlb_scan_formal #(
    parameter int unsigned Bits = 9
) (
    input logic i_clk,
    input logic i_rst,
    input logic flush_en,
    input logic use_va,
    input logic use_asid,
    input logic first_read,
    input logic comparing,
    input logic idle,
    input logic scan,
    input logic ready,
    input logic clear_all,
    input logic [Bits-1:0] index,
    input logic [Bits-1:0] rd_addr
);
  logic started = 1'b0;
  logic prev_en;
  wire  start = flush_en && !prev_en;
  wire  busy = first_read || comparing;
  wire  begin_scan = start && !busy && use_asid && !use_va;
  wire  advance = comparing && scan && !start;
  wire  last = &index;

  always @(posedge i_clk) begin
    started <= 1'b1;
    prev_en <= !i_rst && flush_en;
    if (!started) assume (i_rst);
    if (started) begin
      if (busy) p_block : assert (!ready);
      if (first_read && scan) p_read_zero : assert (rd_addr == '0);
      if (advance && !last) p_prefetch : assert (rd_addr == index + 1'b1);
      if (start && busy) p_overlap : assert (clear_all);
      if ($past(i_rst))
        p_reset :
        assert (idle);
        else begin
          if ($past(begin_scan)) p_begin : assert (first_read && scan && index == '0);
          if ($past(first_read && scan && !start))
            p_first : assert (comparing && scan && index == '0);
          if ($past(advance && !last))
            p_next : assert (comparing && scan && index == $past(index) + 1'b1);
          if ($past(advance && last)) p_finish : assert (idle);
          if ($past(start && busy)) p_abort : assert (idle);
          c_complete : cover ($past(advance && last) && idle);
          c_interrupt : cover ($past(start && comparing && scan && !last) && idle);
        end
    end
  end
endmodule

bind l2tlb l2tlb_scan_formal #(
    .Bits(SetBits)
) scan_checks (
    .i_clk,
    .i_rst,
    .flush_en(i_flush.en),
    .use_va(i_flush.use_va),
    .use_asid(i_flush.use_asid),
    .first_read(state_q == S_FL_RD),
    .comparing(state_q == S_FL_CMP),
    .idle(state_q == S_IDLE),
    .scan(fl_scan_q),
    .ready(o_req_ready),
    .clear_all(flush_all_now),
    .index(set_q),
    .rd_addr
);
