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

// Digital pad with a pull-up. The PHY drives only during read turnaround
// and data. Monitor the shared pad at the board port on each MDC sample.
module IOBUF (
    input  logic I,
    T,
    output logic O,
    inout  wire  IO
);
  logic phy_bit = 1;
  assign IO = T ? phy_bit : I;
  assign O  = IO;
endmodule

// Drive GMII receive symbols, lock status, reset and clock enable
// independently so even the unavailable-clock combinations are testable.
module vcu118_pcs_pma_1g (
    output logic txp_0,
    txn_0,
    input logic rxp_0,
    rxn_0,
    refclk625_p,
    refclk625_n,
    output logic clk125_out,
    clk312_out,
    rst_125_out,
    tx_logic_reset,
    rx_logic_reset,
    rx_locked,
    tx_locked,
    tx_bsc_rst_out,
    rx_bsc_rst_out,
    tx_bs_rst_out,
    rx_bs_rst_out,
    tx_rst_dly_out,
    rx_rst_dly_out,
    tx_bsc_en_vtc_out,
    rx_bsc_en_vtc_out,
    tx_bs_en_vtc_out,
    rx_bs_en_vtc_out,
    riu_clk_out,
    riu_addr_out,
    riu_wr_data_out,
    riu_wr_en_out,
    riu_nibble_sel_out,
    tx_pll_clk_out,
    rx_pll_clk_out,
    tx_rdclk_out,
    input logic tx_dly_rdy_1,
    rx_dly_rdy_1,
    tx_vtc_rdy_1,
    rx_vtc_rdy_1,
    tx_dly_rdy_2,
    rx_dly_rdy_2,
    tx_vtc_rdy_2,
    rx_vtc_rdy_2,
    tx_dly_rdy_3,
    rx_dly_rdy_3,
    tx_vtc_rdy_3,
    rx_vtc_rdy_3,
    input logic [15:0] riu_rddata_1,
    riu_rddata_2,
    riu_rddata_3,
    input logic riu_valid_1,
    riu_prsnt_1,
    riu_valid_2,
    riu_prsnt_2,
    riu_valid_3,
    riu_prsnt_3,
    output logic rx_btval_1,
    rx_btval_2,
    rx_btval_3,
    sgmii_clk_r_0,
    sgmii_clk_f_0,
    sgmii_clk_en_0,
    input logic [7:0] gmii_txd_0,
    input logic gmii_tx_en_0,
    gmii_tx_er_0,
    output logic [7:0] gmii_rxd_0,
    output logic gmii_rx_dv_0,
    gmii_rx_er_0,
    gmii_isolate_0,
    an_interrupt_0,
    input logic [15:0] an_adv_config_vector_0,
    input logic an_restart_config_0,
    speed_is_10_100_0,
    speed_is_100_0,
    output logic [15:0] status_vector_0,
    input logic reset,
    signal_detect_0,
    input logic [4:0] configuration_vector_0
);
endmodule
