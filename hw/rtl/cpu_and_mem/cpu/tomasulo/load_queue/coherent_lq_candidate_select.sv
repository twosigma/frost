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

// Select within each half before capture and between the captured halves
// afterward. Candidates and select are sampled together; reset and full
// flush zero both halves, so the selected mask remains zero as well.
module coherent_lq_candidate_select #(
    parameter int unsigned WIDTH = 8,
    parameter int unsigned SELECT_WIDTH = 3,
    localparam int unsigned CANDIDATES = 1 << SELECT_WIDTH
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all,
    input logic [SELECT_WIDTH-1:0] i_select,
    input logic [CANDIDATES*WIDTH-1:0] i_candidates,
    output logic [WIDTH-1:0] o_selected
);
  localparam int unsigned HalfCandidates = CANDIDATES / 2;
  logic [WIDTH-1:0] low_q, high_q;
  logic half_q;
  wire [SELECT_WIDTH-1:0] within_half = i_select & SELECT_WIDTH'(HalfCandidates - 1);
  always_ff @(posedge i_clk) begin
    half_q <= i_select[SELECT_WIDTH-1];
    if (!i_rst_n || i_flush_all) begin
      low_q <= '0;
      high_q <= '0;
    end else begin
      low_q <= i_candidates[within_half*WIDTH+:WIDTH];
      high_q <= i_candidates[(HalfCandidates+int'(within_half))*WIDTH+:WIDTH];
    end
  end
  assign o_selected = half_q ? high_q : low_q;
`ifndef SYNTHESIS
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) sim_reset_seen_q <= 1'b1;
`endif
  // Reference selection from candidates and selector sampled together.
  logic [CANDIDATES*WIDTH-1:0] reference_candidates_q;
  logic [SELECT_WIDTH-1:0] reference_select_q;
  logic initialized = 1'b0;
  always_ff @(posedge i_clk) begin
    reference_candidates_q <= (!i_rst_n || i_flush_all) ? '0 : i_candidates;
    reference_select_q <= i_select;
    initialized <= 1'b1;
  end
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  begin
    if (sim_reset_seen_q && initialized)
      p_candidate_select_exact : assert (
          o_selected == reference_candidates_q[reference_select_q*WIDTH+:WIDTH]);
  end
`endif
endmodule
