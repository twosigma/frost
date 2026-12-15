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
// The enclosing cover harness raises start_line_stop at the end of its
// normal traffic. Send reads on the real hart line client until accepting
// a successor on a stalled D edge. Hold stop from the next edge to reset.
// ID zero remains reserved for the grant history's original line read.
logic line_d_valid, line_d_ready, line_stop, stop_req_valid;
logic [3:0] stop_req_id;
if (CoverLineStop) begin : gen_line_stop
  logic stalled_q, transferred_q;
  assign stop_req_valid = start_line_stop && !line_stop &&
      int'(stop_req_id) < coherence_pkg::HartLineIds;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      stop_req_id <= 1;
      line_stop <= 0;
      stalled_q <= 0;
      transferred_q <= 0;
    end else begin
      if (stop_req_valid && line_ready) begin
        stop_req_id <= stop_req_id + 1'b1;
        if (line_d_valid && !line_d_ready) line_stop <= 1;
      end
      stalled_q <= line_d_valid && !line_d_ready;
      transferred_q <= stalled_q && line_stop && line_d_valid && line_d_ready;
      c_d_stop_hold : cover (stalled_q && line_stop && line_d_valid);
      c_d_stop_transfer : cover (stalled_q && line_stop && line_d_valid && line_d_ready);
      c_d_stop_successor : cover (transferred_q && line_stop && !line_d_valid);
    end
  end
end else begin : gen_no_line_stop
  assign line_stop = 1'b0;
  assign stop_req_valid = 1'b0;
  assign stop_req_id = '0;
end
