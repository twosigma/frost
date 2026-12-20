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

// The boards use the same wizard interface. Cocotb supplies the two clocks,
// the independent helper responses and the bit stream at these ports.
`ifdef FROST_X3_NIC_GTY
module x3_nic_gty_wiz (
`else
module vcu118_nic_gty_wiz (
`endif
    input logic gtwiz_userclk_tx_reset_in,
    output logic gtwiz_userclk_tx_srcclk_out,
    gtwiz_userclk_tx_usrclk_out,
    gtwiz_userclk_tx_usrclk2_out,
    gtwiz_userclk_tx_active_out,
    input logic gtwiz_userclk_rx_reset_in,
    output logic gtwiz_userclk_rx_srcclk_out,
    gtwiz_userclk_rx_usrclk_out,
    gtwiz_userclk_rx_usrclk2_out,
    gtwiz_userclk_rx_active_out,
    input logic gtwiz_reset_clk_freerun_in,
    gtwiz_reset_all_in,
    gtwiz_reset_tx_pll_and_datapath_in,
    gtwiz_reset_tx_datapath_in,
    gtwiz_reset_rx_pll_and_datapath_in,
    gtwiz_reset_rx_datapath_in,
    output logic gtwiz_reset_rx_cdr_stable_out,
    gtwiz_reset_tx_done_out,
    gtwiz_reset_rx_done_out,
    input logic [63:0] gtwiz_userdata_tx_in,
    output logic [63:0] gtwiz_userdata_rx_out,
    input logic gtrefclk00_in,
    output logic qpll0lock_out,
    qpll0outclk_out,
    qpll0outrefclk_out,
    input logic gtyrxn_in,
    gtyrxp_in,
    input logic [2:0] loopback_in,
    input logic rxpcsreset_in,
    rxpolarity_in,
    txpolarity_in,
    output logic gtpowergood_out,
    gtytxn_out,
    gtytxp_out,
    rxpmaresetdone_out,
    rxresetdone_out,
    txpmaresetdone_out,
    txprgdivresetdone_out
);
endmodule
