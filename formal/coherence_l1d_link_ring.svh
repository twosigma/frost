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
localparam int RingIndexBits = $clog2(Credits), RingCountBits = $clog2(Credits + 1);

// Evaluate the small ring's arithmetic as constant choices. The comparison
// below proves equality for every encoding, including unused head values.
function automatic logic ring_position_live(input logic [RingIndexBits-1:0] head,
                                            input logic [RingCountBits-1:0] count,
                                            input int unsigned position);
  ring_position_live = 1'b0;
  for (int unsigned first = 0; first < (1 << RingIndexBits); first++)
  if (head == RingIndexBits'(first))
    ring_position_live = (position + Credits - first) % Credits < 32'(count);
endfunction

function automatic logic [RingIndexBits-1:0] ring_tail(input logic [RingIndexBits-1:0] head,
                                                       input logic [RingCountBits-1:0] count);
  ring_tail = '0;
  for (int unsigned first = 0; first < (1 << RingIndexBits); first++)
  for (int unsigned entries = 0; entries < (1 << RingCountBits); entries++)
  if (head == RingIndexBits'(first) && count == RingCountBits'(entries))
    ring_tail = RingIndexBits'((first + entries) % Credits);
endfunction

// These independent free values are observers only. The equivalence task
// removes every environment assumption and keeps only these comparisons.
(* anyseq *)logic [RingIndexBits-1:0] ring_head;
(* anyseq *)logic [RingCountBits-1:0] ring_count;
for (genvar position = 0; position < Credits; position++) begin : gen_ring_equiv
  wire lookup_live = ring_position_live(ring_head, ring_count, position);
  wire arithmetic_live = (32'(position) + Credits - 32'(ring_head)) % Credits < 32'(ring_count);
  always_ff @(posedge i_clk) begin
    p_ring_position : assert (lookup_live == arithmetic_live);
  end
end
wire [31:0] lookup_tail = 32'(ring_tail(ring_head, ring_count));
wire [31:0] arithmetic_tail = (32'(ring_head) + 32'(ring_count)) % Credits;
always_ff @(posedge i_clk) begin
  p_ring_tail : assert (lookup_tail == arithmetic_tail);
end
