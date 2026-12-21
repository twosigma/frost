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

// Only the divide-by-one and even divisions used by the CPU source.
// Start each divider on the first TXOUTCLK rising edge after clear.
module BUFG_GT (
    input logic I,
    CE,
    CEMASK,
    CLR,
    CLRMASK,
    input logic [2:0] DIV,
    output logic O
);
  wire clear = CLR && !CLRMASK;
  logic [2:0] phase = 0;
  always @(posedge I or negedge I or posedge clear) begin
    if (clear) begin
      O <= 0;
      phase <= 0;
    end else if (CE || CEMASK) begin
      if (DIV == 0) O <= I;
      else if (I) begin
        assert (DIV inside {1, 3, 7});
        O <= (phase <= (DIV >> 1));
        phase <= phase == DIV ? 0 : phase + 1'b1;
      end
    end
  end
endmodule

// The reference drives TXOUTCLK at twice its frequency. Cocotb controls
// power, both calibration results and completion independently so a late
// or stale helper response can cross a reset request.
module x3_cpu_clock_gty_wiz (
    input logic gtwiz_userclk_tx_reset_in,
    gtwiz_userclk_tx_active_in,
    gtwiz_userclk_rx_active_in,
    gtwiz_reset_clk_freerun_in,
    gtwiz_reset_all_in,
    gtwiz_reset_tx_pll_and_datapath_in,
    gtwiz_reset_tx_datapath_in,
    gtwiz_reset_rx_pll_and_datapath_in,
    gtwiz_reset_rx_datapath_in,
    output logic gtwiz_reset_rx_cdr_stable_out,
    gtwiz_reset_tx_done_out,
    gtwiz_reset_rx_done_out,
    input logic [19:0] gtwiz_userdata_tx_in,
    output logic [19:0] gtwiz_userdata_rx_out,
    input logic drpclk_in,
    gtrefclk0_in,
    gtyrxn_in,
    gtyrxp_in,
    rxusrclk_in,
    rxusrclk2_in,
    txelecidle_in,
    txusrclk_in,
    txusrclk2_in,
    output logic cplllock_out,
    gtpowergood_out,
    gtytxn_out,
    gtytxp_out,
    rxoutclk_out,
    rxpmaresetdone_out,
    txoutclk_out,
    txpmaresetdone_out,
    txprgdivresetdone_out
);
  // The bench spaces reference transitions by 3104 ps.
  initial txoutclk_out = 1'b0;
  always @(gtrefclk0_in) begin
    txoutclk_out = 1;
    #1552ps;
    txoutclk_out = 0;
  end

  logic prgdiv_done, calibrated, complete;
  always_ff @(posedge drpclk_in) begin
    txprgdivresetdone_out <= prgdiv_done;
    cplllock_out <= calibrated;
  end
  always_ff @(posedge txusrclk_in or negedge complete) begin
    if (!complete) gtwiz_reset_tx_done_out <= 0;
    else if (gtwiz_userclk_tx_active_in) gtwiz_reset_tx_done_out <= 1;
  end
endmodule
