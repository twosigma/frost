#    Copyright 2026 John Goodacre
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.
#
# Physical pin and timing constraints for FROST on AMD/Xilinx VCU118 Evaluation Board
# Target Part: xcvu9p-flga2104-2L-e

# -----------------------------------------------------------------------------
# 1. System Clocks & Reset
# -----------------------------------------------------------------------------
# SYSCLK1_300 differential clock on G31/F31 in Bank 47 (SLR1)
set_property PACKAGE_PIN G31 [get_ports sysclk1_300_p]
set_property PACKAGE_PIN F31 [get_ports sysclk1_300_n]
set_property IOSTANDARD DIFF_HSTL_I_12 [get_ports sysclk1_300_p]
set_property IOSTANDARD DIFF_HSTL_I_12 [get_ports sysclk1_300_n]

# The build rereads this XDC at opt and place. Keep clocks restored from
# the checkpoint. Plain read_xdc supports expr but skips Tcl if/foreach.
set sysclk_pin [get_ports sysclk1_300_p]
expr {[get_clocks -quiet -of_objects $sysclk_pin] eq "" ?
      [create_clock -period 3.333 -name sysclk1_300 $sysclk_pin] : ""}

# Keep the CPU clock distribution roots in SLR2.
set_property USER_CLOCK_ROOT X2Y12 [get_nets -quiet {main_clock divided_clock_by_4}]

# CPU Reset Pushbutton (SW5, active-high, Bank 73 in SLR2)
set_property PACKAGE_PIN L19 [get_ports cpu_reset]
set_property IOSTANDARD LVCMOS12 [get_ports cpu_reset]

# -----------------------------------------------------------------------------
# 2. USB-UART Console (Silicon Labs CP2105 on Bank 64 in SLR1)
# -----------------------------------------------------------------------------
# FPGA TX connects to CP2105 RXD (BB21)
# FPGA RX connects to CP2105 TXD (AW25)
set_property PACKAGE_PIN BB21 [get_ports o_uart_tx]
set_property IOSTANDARD LVCMOS18 [get_ports o_uart_tx]

set_property PACKAGE_PIN AW25 [get_ports i_uart_rx]
set_property IOSTANDARD LVCMOS18 [get_ports i_uart_rx]

# -----------------------------------------------------------------------------
# 3. Status LEDs (GPIO_LED_0 .. GPIO_LED_3 on Bank 40 in SLR0)
# -----------------------------------------------------------------------------
set_property PACKAGE_PIN AT32 [get_ports {gpio_led[0]}]
set_property PACKAGE_PIN AV34 [get_ports {gpio_led[1]}]
set_property PACKAGE_PIN AY30 [get_ports {gpio_led[2]}]
set_property PACKAGE_PIN BB32 [get_ports {gpio_led[3]}]
set_property IOSTANDARD LVCMOS12 [get_ports {gpio_led[*]}]

# -----------------------------------------------------------------------------
# 4. DDR4 Channel 0 Component Memory (Banks 71-73 in SLR2, 72-bit native ECC)
# -----------------------------------------------------------------------------
# Differential Reference Clock (Bank 71 in SLR2)
set_property PACKAGE_PIN E12 [get_ports default_250mhz_clk_clk_p]
set_property PACKAGE_PIN D12 [get_ports default_250mhz_clk_clk_n]
set_property IOSTANDARD DIFF_SSTL12 [get_ports default_250mhz_clk_clk_p]
set_property IOSTANDARD DIFF_SSTL12 [get_ports default_250mhz_clk_clk_n]

# Control & Address
set_property PACKAGE_PIN E13 [get_ports ddr4_sdram_c0_act_n]
set_property PACKAGE_PIN D14 [get_ports {ddr4_sdram_c0_adr[0]}]
set_property PACKAGE_PIN B15 [get_ports {ddr4_sdram_c0_adr[1]}]
set_property PACKAGE_PIN B16 [get_ports {ddr4_sdram_c0_adr[2]}]
set_property PACKAGE_PIN C14 [get_ports {ddr4_sdram_c0_adr[3]}]
set_property PACKAGE_PIN C15 [get_ports {ddr4_sdram_c0_adr[4]}]
set_property PACKAGE_PIN A13 [get_ports {ddr4_sdram_c0_adr[5]}]
set_property PACKAGE_PIN A14 [get_ports {ddr4_sdram_c0_adr[6]}]
set_property PACKAGE_PIN A15 [get_ports {ddr4_sdram_c0_adr[7]}]
set_property PACKAGE_PIN A16 [get_ports {ddr4_sdram_c0_adr[8]}]
set_property PACKAGE_PIN B12 [get_ports {ddr4_sdram_c0_adr[9]}]
set_property PACKAGE_PIN C12 [get_ports {ddr4_sdram_c0_adr[10]}]
set_property PACKAGE_PIN B13 [get_ports {ddr4_sdram_c0_adr[11]}]
set_property PACKAGE_PIN C13 [get_ports {ddr4_sdram_c0_adr[12]}]
set_property PACKAGE_PIN D15 [get_ports {ddr4_sdram_c0_adr[13]}]
set_property PACKAGE_PIN H14 [get_ports {ddr4_sdram_c0_adr[14]}]
set_property PACKAGE_PIN H15 [get_ports {ddr4_sdram_c0_adr[15]}]
set_property PACKAGE_PIN F15 [get_ports {ddr4_sdram_c0_adr[16]}]
set_property PACKAGE_PIN G15 [get_ports {ddr4_sdram_c0_ba[0]}]
set_property PACKAGE_PIN G13 [get_ports {ddr4_sdram_c0_ba[1]}]
set_property PACKAGE_PIN H13 [get_ports {ddr4_sdram_c0_bg[0]}]
set_property PACKAGE_PIN F14 [get_ports {ddr4_sdram_c0_ck_t}]
set_property PACKAGE_PIN E14 [get_ports {ddr4_sdram_c0_ck_c}]
set_property PACKAGE_PIN A10 [get_ports {ddr4_sdram_c0_cke}]
set_property PACKAGE_PIN F13 [get_ports {ddr4_sdram_c0_cs_n}]
set_property PACKAGE_PIN C8  [get_ports {ddr4_sdram_c0_odt}]
set_property PACKAGE_PIN N20 [get_ports ddr4_sdram_c0_reset_n]

# Data Mask (DM/DBI)
set_property PACKAGE_PIN G11 [get_ports {ddr4_sdram_c0_dm_n[0]}]
set_property PACKAGE_PIN R18 [get_ports {ddr4_sdram_c0_dm_n[1]}]
set_property PACKAGE_PIN K17 [get_ports {ddr4_sdram_c0_dm_n[2]}]
set_property PACKAGE_PIN G18 [get_ports {ddr4_sdram_c0_dm_n[3]}]
set_property PACKAGE_PIN B18 [get_ports {ddr4_sdram_c0_dm_n[4]}]
set_property PACKAGE_PIN P20 [get_ports {ddr4_sdram_c0_dm_n[5]}]
set_property PACKAGE_PIN L23 [get_ports {ddr4_sdram_c0_dm_n[6]}]
set_property PACKAGE_PIN G22 [get_ports {ddr4_sdram_c0_dm_n[7]}]
set_property PACKAGE_PIN E24 [get_ports {ddr4_sdram_c0_dm_n[8]}]

# Differential Strobes (DQS)
set_property PACKAGE_PIN D11 [get_ports {ddr4_sdram_c0_dqs_t[0]}]
set_property PACKAGE_PIN D10 [get_ports {ddr4_sdram_c0_dqs_c[0]}]
set_property PACKAGE_PIN P17 [get_ports {ddr4_sdram_c0_dqs_t[1]}]
set_property PACKAGE_PIN P16 [get_ports {ddr4_sdram_c0_dqs_c[1]}]
set_property PACKAGE_PIN K19 [get_ports {ddr4_sdram_c0_dqs_t[2]}]
set_property PACKAGE_PIN J19 [get_ports {ddr4_sdram_c0_dqs_c[2]}]
set_property PACKAGE_PIN F16 [get_ports {ddr4_sdram_c0_dqs_t[3]}]
set_property PACKAGE_PIN E16 [get_ports {ddr4_sdram_c0_dqs_c[3]}]
set_property PACKAGE_PIN A19 [get_ports {ddr4_sdram_c0_dqs_t[4]}]
set_property PACKAGE_PIN A18 [get_ports {ddr4_sdram_c0_dqs_c[4]}]
set_property PACKAGE_PIN N22 [get_ports {ddr4_sdram_c0_dqs_t[5]}]
set_property PACKAGE_PIN M22 [get_ports {ddr4_sdram_c0_dqs_c[5]}]
set_property PACKAGE_PIN M20 [get_ports {ddr4_sdram_c0_dqs_t[6]}]
set_property PACKAGE_PIN L20 [get_ports {ddr4_sdram_c0_dqs_c[6]}]
set_property PACKAGE_PIN H24 [get_ports {ddr4_sdram_c0_dqs_t[7]}]
set_property PACKAGE_PIN G23 [get_ports {ddr4_sdram_c0_dqs_c[7]}]
set_property PACKAGE_PIN D22 [get_ports {ddr4_sdram_c0_dqs_t[8]}]
set_property PACKAGE_PIN C22 [get_ports {ddr4_sdram_c0_dqs_c[8]}]

# Data Bits (DQ[71:0])
set_property PACKAGE_PIN F11  [get_ports {ddr4_sdram_c0_dq[0]}]
set_property PACKAGE_PIN E11  [get_ports {ddr4_sdram_c0_dq[1]}]
set_property PACKAGE_PIN F10  [get_ports {ddr4_sdram_c0_dq[2]}]
set_property PACKAGE_PIN F9   [get_ports {ddr4_sdram_c0_dq[3]}]
set_property PACKAGE_PIN H12  [get_ports {ddr4_sdram_c0_dq[4]}]
set_property PACKAGE_PIN G12  [get_ports {ddr4_sdram_c0_dq[5]}]
set_property PACKAGE_PIN E9   [get_ports {ddr4_sdram_c0_dq[6]}]
set_property PACKAGE_PIN D9   [get_ports {ddr4_sdram_c0_dq[7]}]
set_property PACKAGE_PIN R19  [get_ports {ddr4_sdram_c0_dq[8]}]
set_property PACKAGE_PIN P19  [get_ports {ddr4_sdram_c0_dq[9]}]
set_property PACKAGE_PIN M18  [get_ports {ddr4_sdram_c0_dq[10]}]
set_property PACKAGE_PIN M17  [get_ports {ddr4_sdram_c0_dq[11]}]
set_property PACKAGE_PIN N19  [get_ports {ddr4_sdram_c0_dq[12]}]
set_property PACKAGE_PIN N18  [get_ports {ddr4_sdram_c0_dq[13]}]
set_property PACKAGE_PIN N17  [get_ports {ddr4_sdram_c0_dq[14]}]
set_property PACKAGE_PIN M16  [get_ports {ddr4_sdram_c0_dq[15]}]
set_property PACKAGE_PIN L16  [get_ports {ddr4_sdram_c0_dq[16]}]
set_property PACKAGE_PIN K16  [get_ports {ddr4_sdram_c0_dq[17]}]
set_property PACKAGE_PIN L18  [get_ports {ddr4_sdram_c0_dq[18]}]
set_property PACKAGE_PIN K18  [get_ports {ddr4_sdram_c0_dq[19]}]
set_property PACKAGE_PIN J17  [get_ports {ddr4_sdram_c0_dq[20]}]
set_property PACKAGE_PIN H17  [get_ports {ddr4_sdram_c0_dq[21]}]
set_property PACKAGE_PIN H19  [get_ports {ddr4_sdram_c0_dq[22]}]
set_property PACKAGE_PIN H18  [get_ports {ddr4_sdram_c0_dq[23]}]
set_property PACKAGE_PIN F19  [get_ports {ddr4_sdram_c0_dq[24]}]
set_property PACKAGE_PIN F18  [get_ports {ddr4_sdram_c0_dq[25]}]
set_property PACKAGE_PIN E19  [get_ports {ddr4_sdram_c0_dq[26]}]
set_property PACKAGE_PIN E18  [get_ports {ddr4_sdram_c0_dq[27]}]
set_property PACKAGE_PIN G20  [get_ports {ddr4_sdram_c0_dq[28]}]
set_property PACKAGE_PIN F20  [get_ports {ddr4_sdram_c0_dq[29]}]
set_property PACKAGE_PIN E17  [get_ports {ddr4_sdram_c0_dq[30]}]
set_property PACKAGE_PIN D16  [get_ports {ddr4_sdram_c0_dq[31]}]
set_property PACKAGE_PIN D17  [get_ports {ddr4_sdram_c0_dq[32]}]
set_property PACKAGE_PIN C17  [get_ports {ddr4_sdram_c0_dq[33]}]
set_property PACKAGE_PIN C19  [get_ports {ddr4_sdram_c0_dq[34]}]
set_property PACKAGE_PIN C18  [get_ports {ddr4_sdram_c0_dq[35]}]
set_property PACKAGE_PIN D20  [get_ports {ddr4_sdram_c0_dq[36]}]
set_property PACKAGE_PIN D19  [get_ports {ddr4_sdram_c0_dq[37]}]
set_property PACKAGE_PIN C20  [get_ports {ddr4_sdram_c0_dq[38]}]
set_property PACKAGE_PIN B20  [get_ports {ddr4_sdram_c0_dq[39]}]
set_property PACKAGE_PIN N23  [get_ports {ddr4_sdram_c0_dq[40]}]
set_property PACKAGE_PIN M23  [get_ports {ddr4_sdram_c0_dq[41]}]
set_property PACKAGE_PIN R21  [get_ports {ddr4_sdram_c0_dq[42]}]
set_property PACKAGE_PIN P21  [get_ports {ddr4_sdram_c0_dq[43]}]
set_property PACKAGE_PIN R22  [get_ports {ddr4_sdram_c0_dq[44]}]
set_property PACKAGE_PIN P22  [get_ports {ddr4_sdram_c0_dq[45]}]
set_property PACKAGE_PIN T23  [get_ports {ddr4_sdram_c0_dq[46]}]
set_property PACKAGE_PIN R23  [get_ports {ddr4_sdram_c0_dq[47]}]
set_property PACKAGE_PIN K24  [get_ports {ddr4_sdram_c0_dq[48]}]
set_property PACKAGE_PIN J24  [get_ports {ddr4_sdram_c0_dq[49]}]
set_property PACKAGE_PIN M21  [get_ports {ddr4_sdram_c0_dq[50]}]
set_property PACKAGE_PIN L21  [get_ports {ddr4_sdram_c0_dq[51]}]
set_property PACKAGE_PIN K21  [get_ports {ddr4_sdram_c0_dq[52]}]
set_property PACKAGE_PIN J21  [get_ports {ddr4_sdram_c0_dq[53]}]
set_property PACKAGE_PIN K22  [get_ports {ddr4_sdram_c0_dq[54]}]
set_property PACKAGE_PIN J22  [get_ports {ddr4_sdram_c0_dq[55]}]
set_property PACKAGE_PIN H23  [get_ports {ddr4_sdram_c0_dq[56]}]
set_property PACKAGE_PIN H22  [get_ports {ddr4_sdram_c0_dq[57]}]
set_property PACKAGE_PIN E23  [get_ports {ddr4_sdram_c0_dq[58]}]
set_property PACKAGE_PIN E22  [get_ports {ddr4_sdram_c0_dq[59]}]
set_property PACKAGE_PIN F21  [get_ports {ddr4_sdram_c0_dq[60]}]
set_property PACKAGE_PIN E21  [get_ports {ddr4_sdram_c0_dq[61]}]
set_property PACKAGE_PIN F24  [get_ports {ddr4_sdram_c0_dq[62]}]
set_property PACKAGE_PIN F23  [get_ports {ddr4_sdram_c0_dq[63]}]
set_property PACKAGE_PIN A24  [get_ports {ddr4_sdram_c0_dq[64]}]
set_property PACKAGE_PIN A23  [get_ports {ddr4_sdram_c0_dq[65]}]
set_property PACKAGE_PIN C24  [get_ports {ddr4_sdram_c0_dq[66]}]
set_property PACKAGE_PIN C23  [get_ports {ddr4_sdram_c0_dq[67]}]
set_property PACKAGE_PIN B23  [get_ports {ddr4_sdram_c0_dq[68]}]
set_property PACKAGE_PIN B22  [get_ports {ddr4_sdram_c0_dq[69]}]
set_property PACKAGE_PIN B21  [get_ports {ddr4_sdram_c0_dq[70]}]
set_property PACKAGE_PIN A21  [get_ports {ddr4_sdram_c0_dq[71]}]

# -----------------------------------------------------------------------------
# 5. 10G QSFP1 Lane 0 GTY Transceiver (Quad 231, X1Y48) & Cage Control (Bank 64)
# -----------------------------------------------------------------------------
# Si570 (U38) MGTREFCLK0 of Quad 231
set_property PACKAGE_PIN W9  [get_ports i_qsfp1_refclk_p]
set_property PACKAGE_PIN W8  [get_ports i_qsfp1_refclk_n]
set qsfp_ref_pin [get_ports i_qsfp1_refclk_p]
expr {[get_clocks -quiet -of_objects $qsfp_ref_pin] eq "" ?
      [create_clock -period 6.400 -name qsfp1_gty_refclk $qsfp_ref_pin] : ""}

# QSFP1 Channel 0 (GTYE4_CHANNEL_X1Y48)
set_property PACKAGE_PIN V7  [get_ports o_qsfp1_tx_p]
set_property PACKAGE_PIN V6  [get_ports o_qsfp1_tx_n]
set_property PACKAGE_PIN Y2  [get_ports i_qsfp1_rx_p]
set_property PACKAGE_PIN Y1  [get_ports i_qsfp1_rx_n]

# QSFP1 Sideband Control Signals (Bank 64, 1.8V LVCMOS18)
set_property PACKAGE_PIN AM21 [get_ports o_qsfp1_modsell]
set_property PACKAGE_PIN BA22 [get_ports o_qsfp1_resetl]
set_property PACKAGE_PIN AN21 [get_ports o_qsfp1_lpmode]
set_property PACKAGE_PIN AL21 [get_ports i_qsfp1_modprsl]
set_property IOSTANDARD LVCMOS18 [get_ports {o_qsfp1_modsell o_qsfp1_resetl o_qsfp1_lpmode i_qsfp1_modprsl}]
set_property PULLUP true [get_ports i_qsfp1_modprsl]

# -----------------------------------------------------------------------------
# 6. 1G RJ-45 SGMII-over-LVDS & TI DP83867ISRGZ PHY Management (Bank 64)
# -----------------------------------------------------------------------------
# Differential SGMII Clock from TI DP83867 (U7)
set_property PACKAGE_PIN AT22 [get_ports i_sgmii_clk_p]
set_property PACKAGE_PIN AU22 [get_ports i_sgmii_clk_n]
set_property IOSTANDARD LVDS [get_ports {i_sgmii_clk_p i_sgmii_clk_n}]
set_property DIFF_TERM_ADV TERM_100 [get_ports {i_sgmii_clk_p i_sgmii_clk_n}]
# The 625 MHz clock is created by the PCS/PMA IP's own constraints (vcu118_pcs_pma_1g_clocks.xdc:
# create_clock -period 1.600 on refclk625_p, which becomes the clock named i_sgmii_clk_p on this port).

# SGMII Differential RX (DIFF_PAIR_0 in Bank 64 Lower Nibble)
set_property PACKAGE_PIN AU24 [get_ports i_sgmii_rx_p]
set_property PACKAGE_PIN AV24 [get_ports i_sgmii_rx_n]
set_property IOSTANDARD LVDS [get_ports {i_sgmii_rx_p i_sgmii_rx_n}]
set_property DIFF_TERM_ADV TERM_100 [get_ports {i_sgmii_rx_p i_sgmii_rx_n}]

# SGMII Differential TX (DIFF_PAIR_2 in Bank 64 Lower Nibble)
set_property PACKAGE_PIN AU21 [get_ports o_sgmii_tx_p]
set_property PACKAGE_PIN AV21 [get_ports o_sgmii_tx_n]
set_property IOSTANDARD LVDS [get_ports {o_sgmii_tx_p o_sgmii_tx_n}]

# TI DP83867 Hardware Reset & Clause-22 MDIO (Bank 64, 1.8V LVCMOS18)
set_property PACKAGE_PIN BA21 [get_ports o_phy_rst_n]
set_property PACKAGE_PIN AV23 [get_ports o_phy_mdc]
set_property PACKAGE_PIN AR23 [get_ports io_phy_mdio]
set_property IOSTANDARD LVCMOS18 [get_ports {o_phy_rst_n o_phy_mdc io_phy_mdio}]
set_property PULLUP true [get_ports io_phy_mdio]

# -----------------------------------------------------------------------------
# 7. FPGA Configuration Properties
# -----------------------------------------------------------------------------
set_property CONFIG_VOLTAGE 1.8 [current_design]
set_property CFGBVS GND [current_design]
# The bitstream exceeds 16 MiB, so the configuration engine needs 4-byte
# addresses to read it from the 128 MiB flash.
set_property CONFIG_MODE SPIx4 [current_design]
set_property BITSTREAM.CONFIG.SPI_32BIT_ADDR Yes [current_design]
set_property BITSTREAM.CONFIG.SPI_BUSWIDTH 4 [current_design]
set_property BITSTREAM.CONFIG.CONFIGRATE 51.0 [current_design]
set_property BITSTREAM.GENERAL.COMPRESS TRUE [current_design]

# -----------------------------------------------------------------------------
# 8. Asynchronous Clock Domain Crossings
# -----------------------------------------------------------------------------
# Preserve SmartConnect's data and pointer limits, including CPU/4 <-> DDR.
# A clock group would override the IP constraints. Calibration uses a separate
# two-stage synchronizer. Only its first D and the asynchronous preset inputs
# of the two MACs' receive reset synchronizers need false paths here. The
# transmit ones are bounded below with the other NIC paths.
set_false_path -to [get_pins -hierarchical -filter {NAME =~ "*mem_ok_synchronizer_reg[0]/D"}]
set_false_path -to [get_pins -hierarchical -filter {NAME =~ "*/chain_q_reg*/PRE" &&
    (NAME =~ "*nic_mac/u_cdc/u_rx_reset/*" || NAME =~ "*nic_1g_mac/u_cdc/u_rx_reset/*")}]

set core_clk [get_clocks -of_objects [get_pins u_clock_gen/u_mmcm/CLKOUT0]]
set div4_clk [get_clocks -of_objects [get_pins u_clock_gen/u_mmcm/CLKOUT1]]
set freerun_clk [get_clocks -of_objects [get_pins u_clock_gen/u_bufg_freerun_150/O]]
set gty_channel [get_cells -quiet -hierarchical -filter {REF_NAME == GTYE4_CHANNEL && NAME =~ "u_nic_gty/*"}]
set nic_tx_clk [get_clocks -quiet -of_objects [get_pins -quiet -of_objects $gty_channel -filter {REF_PIN_NAME == TXUSRCLK2}]]
set nic_rx_clk [get_clocks -quiet -of_objects [get_pins -quiet -of_objects $gty_channel -filter {REF_PIN_NAME == RXUSRCLK2}]]
set pcs_clk [get_clocks -quiet -of_objects [get_pins -quiet {u_eth1g/u_loop_125_sync/stage_q_reg[0][0]/C}]]

# USER3 and USER4 share a TAP with the USER1 hub. Time both falling-edge
# TDO paths at the VU9P limit of 20 MHz (DS923). Bound the request,
# acknowledgment, cancel and cancel-echo paths to the first synchronizer
# stages at 0.8 times the shorter clock period. Held data cannot be
# sampled until at least two destination periods after launch, so allow 1.5.
set dtmcs_tck [get_pins u_frost_subsystem/bscan_dtmcs/INTERNAL_TCK]
set dmi_tck [get_pins u_frost_subsystem/bscan_dmi/INTERNAL_TCK]
set tck_pins [list $dtmcs_tck $dmi_tck]
expr {[get_clocks -quiet -of_objects $dtmcs_tck] ne "cpu_dtm_tck" ||
      [get_clocks -quiet -of_objects $dmi_tck] ne "cpu_dtm_tck" ||
      [get_property PERIOD [get_clocks cpu_dtm_tck]] > 50.0 ?
      [create_clock -period 50.0 -name cpu_dtm_tck $tck_pins] : ""}
set tck [get_clocks -of_objects $tck_pins]
set fast_period [expr {min([get_property PERIOD $core_clk], [get_property PERIOD $tck])}]
set_max_delay -datapath_only [expr {0.8 * $fast_period}] \
    -from [get_cells -hierarchical -filter {NAME =~ "*/u_dtm/req_toggle_q_reg"}] \
    -to [get_pins -hierarchical -filter {NAME =~ "*/u_dtm/req_sync1_reg/D"}]
set_max_delay -datapath_only [expr {0.8 * $fast_period}] \
    -from [get_cells -hierarchical -filter {NAME =~ "*/u_dtm/ack_toggle_q_reg"}] \
    -to [get_pins -hierarchical -filter {NAME =~ "*/u_dtm/ack_sync1_reg/D"}]
# The launch registers can be replicated during implementation.
set_max_delay -datapath_only [expr {0.8 * $fast_period}] \
    -from [get_cells -hierarchical -filter {
        NAME =~ "*/u_dtm/cancel_q_reg" || NAME =~ "*/u_dtm/cancel_q_reg_rep*"}] \
    -to [get_pins -hierarchical -filter {NAME =~ "*/u_dtm/cancel_sync1_reg/D"}]
set_max_delay -datapath_only [expr {0.8 * $fast_period}] \
    -from [get_cells -hierarchical -filter {
        NAME =~ "*/u_dtm/cancel_sync2_reg" || NAME =~ "*/u_dtm/cancel_sync2_reg_rep*"}] \
    -to [get_pins -hierarchical -filter {NAME =~ "*/u_dtm/cancel_ack_sync1_reg/D"}]
set_max_delay -datapath_only [expr {1.5 * $fast_period}] -from [get_cells -hierarchical -filter {
    IS_SEQUENTIAL && (NAME =~ "*/u_dtm/req_op_q_reg*" || NAME =~ "*/u_dtm/req_addr_q_reg*" ||
                      NAME =~ "*/u_dtm/req_data_q_reg*")}] -to $core_clk
set_max_delay -datapath_only [expr {1.5 * $fast_period}] -from [get_cells -hierarchical -filter {
    IS_SEQUENTIAL && (NAME =~ "*/u_dtm/resp_data_q_reg*" || NAME =~ "*/u_dtm/resp_op_q_reg*")}] -to $tck

# The hub appears at opt. XPM sees the AXI clock at synthesis but falls
# back to 1000 ns for hub launches. Bound those launches from DDR CLKOUT5,
# and constrain skew separately on each pointer in both directions. Use
# C and first-stage D pins to take precedence over the XPM cell defaults.
set hub_clk [get_clocks -of_objects [get_pins -hierarchical -filter {
    NAME =~ "*u_ddr4_infrastructure/gen_mmcme4.u_mmcme_adv_inst/CLKOUT5"}]]
set hub_period [get_property PERIOD $hub_clk]
set jtag_skew [expr {min($hub_period, [get_property PERIOD $div4_clk])}]
set jtag_gray [get_pins -hierarchical -filter {
    NAME =~ "*/jtag_axi_engine_u/*_pntr_cdc_inst/src_gray_ff_reg*/C" ||
    NAME =~ "*/jtag_axi_engine_u/*_pntr_cdc_inst/dest_graysync_ff_reg[0]*/D"}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/rx_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/rx_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/tx_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/tx_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/rd_cmd_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/rd_cmd_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/wr_cmd_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/wr_cmd_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/rx_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/rx_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/tx_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/tx_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/rd_cmd_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/rd_cmd_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/wr_cmd_fifo_i/*/rd_pntr_cdc_inst/*"}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set bus [filter $jtag_gray {NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/wr_cmd_fifo_i/*/wr_pntr_cdc_inst/*"}]
set_max_delay -datapath_only $hub_period -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]
set_bus_skew $jtag_skew -from [filter $bus {REF_PIN_NAME == C}] -to [filter $bus {REF_PIN_NAME == D}]

# The TX FIFO's distributed RAM is written on the hub and read on AXI.
# The synchronized write pointer qualifies the read. Budget one faster
# cycle for RAM contents to settle. Keep the AXI read address timed.
set_max_delay -datapath_only $jtag_skew -from $hub_clk -to [get_pins -hierarchical -filter {
    NAME =~ "*/jtag_to_axi_bridge/inst/jtag_axi_engine_u/tx_fifo_i/*/gpr1.dout_i_reg[*]/D" ||
    NAME =~ "*/jtag_axi_ddr/inst/jtag_axi_engine_u/tx_fifo_i/*/gpr1.dout_i_reg[*]/D"}]

# cdc_sync has an unpacked stage and a packed bit index. Limit exceptions
# to the named asynchronous inputs. This leaves the debug writer, the
# CPU/4 diagnostic, PHY control and 125 MHz PAUSE paths fully timed.
set nic_levels [get_pins -hierarchical -filter {NAME =~ "*/stage_q_reg[0][*]/D" &&
    (NAME =~ "*nic_mac/u_cdc/*" || NAME =~ "*nic_mac/u_mac/u_recovery/fault_sync/*" ||
     NAME =~ "*nic_mac/u_mac/u_recovery/startup_request/*" || NAME =~ "*nic_mac/u_mac/u_recovery/startup_reply/*" ||
     NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][1]/D" ||
     NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][2]/D" ||
     NAME =~ "u_nic_gty/u_supervisor/*")}]
# CPU reset restarts the MMCM while the SYSCLK1 divide-by-two keeps
# running. Only bound the first sample in each direction across these
# two trees. The CPU and CPU/4 outputs of the MMCM stay timed together.
set_max_delay -datapath_only 3.0 -from $core_clk -to [filter $nic_levels {
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_core/u_request/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_watch_tx_core/u_request/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx/u_phase/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx/u_phase/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx/u_grant/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx/u_grant/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_receipt/*" ||
    NAME =~ "*/u_core_sync/*" || NAME =~ "*/sync_gen/*" || NAME =~ "*/u_desc_starved_sync/*" ||
    NAME =~ "*/u_rx_limit/sync_request/*" || NAME =~ "*/u_mac_rx_mbx/sync_request/*" ||
    NAME =~ "*/u_tx_cfg_mbx/sync_request/*"}]
set_max_delay -datapath_only 3.0 -from $nic_tx_clk -to [filter $nic_levels {
    NAME =~ "*/u_cdc/u_recovery/u_watch_tx_core/u_echo/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_tx/u_request/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx_ack/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_trip/*" ||
    NAME =~ "*/u_tx_sync/*" || NAME =~ "*/u_tx_status_sync/*" || NAME =~ "*/gen_domain[0].sync_far/*" ||
    NAME =~ "*/startup_request/*" || NAME =~ "*/u_tx_cfg_mbx/sync_acknowledge/*" ||
    NAME =~ "*/u_pause_ev_mbx/sync_acknowledge/*"}]
set_max_delay -datapath_only 3.0 -from $nic_rx_clk -to [filter $nic_levels {
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_core/u_echo/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_tx/u_echo/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx_ack/*" ||
    NAME =~ "*/u_rx_sync/*" || NAME =~ "*/u_gt_sync/stage_q_reg[0][0]/D" ||
    NAME =~ "*/u_rx_status_sync/*" || NAME =~ "*/gen_domain[1].sync_far/*" ||
    NAME =~ "*/startup_reply/*" || NAME =~ "*/fault_sync/*" || NAME =~ "*/u_pause_lvl_sync/*" ||
    NAME =~ "*/u_pause_ev_mbx/sync_request/*" || NAME =~ "*/u_rx_limit/sync_acknowledge/*" ||
    NAME =~ "*/u_mac_rx_mbx/sync_acknowledge/*"}]
set_max_delay -datapath_only 3.0 -from $freerun_clk -to [filter $nic_levels {
    NAME =~ "*/u_clk_ok_sync/*" || NAME =~ "*nic/u_phy_status_sync/*"}]
# Loss of receive permission presets a chain on the RX clock. Bound that
# launch only. The helper launches RX reset done on the RX clock, so the
# u_rx_done_inhibit presets and all releases stay timed.
set_max_delay -datapath_only 3.0 -from $freerun_clk -to [get_pins -hierarchical -filter {
    NAME =~ "u_nic_gty/u_supervisor/u_rx_permit_inhibit/chain_q_reg*/PRE"}]
# A loss of RX reset done must reach the core's RX clock-OK sampler within two
# core clocks of the first word the RX clock writes after it. The loss presets
# u_rx_lost, which clears rx_clk_ok_q, which the core samples. Vivado does not
# time through a preset or a clear, so bound the three segments one by one:
# 2.0, 1.0 and 1.5 ns. The middle one stays on the free-running clock, so it
# is not datapath-only and keeps its removal check.
set_max_delay -datapath_only 2.0 -from $nic_rx_clk -to [get_pins -hierarchical -filter {
    NAME =~ "u_nic_gty/u_supervisor/u_rx_lost/chain_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "u_nic_gty/u_supervisor/u_rx_lost/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "u_nic_gty/u_supervisor/rx_clk_ok_q_reg/CLR"}]
set_max_delay -datapath_only 1.5 -from [get_cells -hierarchical -filter {
    NAME =~ "u_nic_gty/u_supervisor/rx_clk_ok_q_reg"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg[0][1]/D"}]
# A core reset or a reset request must reach each MAC's TX domain samplers
# before the TX FIFO, whose write pointer it clears, can deliver a stale word,
# which takes four TX clocks. Bound both assertion paths so that each stays
# below one TX clock: the two presets from the core clock, then the TX clock
# logic behind them. The TX clock segments keep their hold and removal checks.
set_max_delay -datapath_only 3.0 -from $core_clk -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_*/chain_q_reg*/PRE" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/sync_*/chain_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/req_sample_q_reg[0]/D" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/req_sample_q_reg[0]/D"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[1]" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg*/PRE" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/core_hold_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg[2]" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/core_hold_q_reg[2]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_sample_q_reg[0]/D" ||
    NAME =~ "*nic_1g_mac/u_cdc/u_tx_reset/core_sample_q_reg[0]/D"}]
# Only QPLL0LOCK and GTPOWERGOOD lack a launch clock. RXRESETDONE is bit 0.
set_false_path -to [filter $nic_levels {
    NAME =~ "*/u_gt_sync/stage_q_reg[0][1]/D" || NAME =~ "*/u_gt_sync/stage_q_reg[0][2]/D"}]

# clk125_out drives both 1G directions. In particular, only PCS launches
# into the mixed clk_ok and PHY status logic are asynchronous to the CPU.
# soc_top enables raw loopback on the 1G MAC independently of the 10G
# RAW_LOOPBACK parameter. Its CPU control crosses into the 125 MHz domain.
set gmii_levels [get_pins -hierarchical -filter {NAME =~ "*/stage_q_reg[0][*]/D" &&
    (NAME =~ "*nic_1g_mac/*" || NAME =~ "*nic_1g/u_phy_status_sync/*")}]
set_max_delay -datapath_only 3.0 -from $core_clk -to [filter $gmii_levels {
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_core/u_request/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_watch_tx_core/u_request/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx/u_phase/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx/u_phase/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx/u_grant/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx/u_grant/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_receipt/*" ||
    NAME =~ "*/sync_gen/*" || NAME =~ "*/u_desc_starved_sync/*" ||
    NAME =~ "*nic_1g_mac/gen_raw_loopback.u_loop_sync/stage_q_reg[0][0]/D" ||
    NAME =~ "*/u_rx_limit/sync_request/*" || NAME =~ "*/u_mac_rx_mbx/sync_request/*" ||
    NAME =~ "*/u_tx_cfg_mbx/sync_request/*"}]
# The 1G MAC ties high BER (bit 1) and remote fault (bit 3) low.
set_max_delay -datapath_only 3.0 -from $pcs_clk -to [filter $gmii_levels {
    NAME =~ "*/u_cdc/u_recovery/u_watch_tx_core/u_echo/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_tx_ack/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_trip/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_watch_rx_core/u_echo/*" ||
    NAME =~ "*/u_cdc/u_recovery/u_rx_ack/*" ||
    NAME =~ "*sync_far/*" || NAME =~ "*/u_clk_ok_sync/*" ||
    NAME =~ "*/u_phy_status_sync/stage_q_reg[0][1]/D" || NAME =~ "*/u_phy_status_sync/stage_q_reg[0][4]/D" ||
    NAME =~ "*/u_tx_status_sync/*" || NAME =~ "*/u_rx_status_sync/stage_q_reg[0][0]/D" ||
    NAME =~ "*/u_rx_status_sync/stage_q_reg[0][2]/D" || NAME =~ "*/u_rx_status_sync/stage_q_reg[0][4]/D" ||
    NAME =~ "*/u_rx_limit/sync_acknowledge/*" || NAME =~ "*/u_mac_rx_mbx/sync_acknowledge/*" ||
    NAME =~ "*/u_tx_cfg_mbx/sync_acknowledge/*"}]
# PHY status bit 2 is raw RX PLL LOCKED. The PLLs have no timed launch
# arc into the mixed clk_ok signals. Leave those D pins timed from both
# the PCS reset register and the related CPU/4 phy_init_done register.
set_false_path -to [filter $gmii_levels {NAME =~ "*/u_phy_status_sync/stage_q_reg[0][2]/D"}]
set_max_delay -datapath_only 3.0 -from $div4_clk -to [get_pins -hierarchical -filter {
    NAME =~ "u_eth1g/u_loop_125_sync/stage_q_reg[0][*]/D"}]
# The PCS samples its static loopback control from the CPU/4 domain.
set_max_delay -datapath_only 3.0 -from [get_cells {u_eth1g/u_ctrl_div4_sync/stage_q_reg[1][*]}] -to $pcs_clk

# cdc_mailbox holds the payload until acknowledgment. Bound the complete
# bundle within one fast period, before sync_request permits capture.
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_limit/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_limit/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_mac_rx_mbx/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_mac_rx_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_cfg_mbx/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_cfg_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_pause_ev_mbx/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_pause_ev_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_rx_limit/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_rx_limit/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_mac_rx_mbx/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_mac_rx_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 \
    -from [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_cfg_mbx/payload_q_reg*" && IS_SEQUENTIAL}] \
    -to [get_cells -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_cfg_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]

# Each direction of each asynchronous FIFO is a separate Gray bus. Follow
# the D nets back to include MSBs shared with binary pointer registers.
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_csum_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_csum_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_csum_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_tx_csum_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_rx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set ptr_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/u_rx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set ptr_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $ptr_d]]]
set_max_delay -datapath_only 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]
set_bus_skew 3.0 -from $ptr_s -to [get_cells -of_objects $ptr_d]

# Gray event counters need an absolute limit as well as skew. Together
# with the sync_far bound this lets old samples drain during reset hold.
# The 10G event sources are MAC/PCS errors, PAUSE and descriptor-starved overflow.
set nic_event0_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[0].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event0_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event0_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event0_s -to [get_cells -of_objects $nic_event0_d]
set_bus_skew 3.0 -from $nic_event0_s -to [get_cells -of_objects $nic_event0_d]
set nic_event1_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[1].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event1_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event1_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event1_s -to [get_cells -of_objects $nic_event1_d]
set_bus_skew 3.0 -from $nic_event1_s -to [get_cells -of_objects $nic_event1_d]
set nic_event2_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[2].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event2_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event2_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event2_s -to [get_cells -of_objects $nic_event2_d]
set_bus_skew 3.0 -from $nic_event2_s -to [get_cells -of_objects $nic_event2_d]
set nic_event3_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[3].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event3_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event3_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event3_s -to [get_cells -of_objects $nic_event3_d]
set_bus_skew 3.0 -from $nic_event3_s -to [get_cells -of_objects $nic_event3_d]
set nic_event4_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[4].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event4_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event4_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event4_s -to [get_cells -of_objects $nic_event4_d]
set_bus_skew 3.0 -from $nic_event4_s -to [get_cells -of_objects $nic_event4_d]
set nic_event5_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[5].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event5_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event5_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event5_s -to [get_cells -of_objects $nic_event5_d]
set_bus_skew 3.0 -from $nic_event5_s -to [get_cells -of_objects $nic_event5_d]
set nic_event8_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[8].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event8_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event8_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event8_s -to [get_cells -of_objects $nic_event8_d]
set_bus_skew 3.0 -from $nic_event8_s -to [get_cells -of_objects $nic_event8_d]
set nic_event9_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[9].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event9_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event9_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event9_s -to [get_cells -of_objects $nic_event9_d]
set_bus_skew 3.0 -from $nic_event9_s -to [get_cells -of_objects $nic_event9_d]
set nic_event10_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[10].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event10_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event10_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event10_s -to [get_cells -of_objects $nic_event10_d]
set_bus_skew 3.0 -from $nic_event10_s -to [get_cells -of_objects $nic_event10_d]
set nic_event15_d [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[15].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_event15_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_event15_d]]]
set_max_delay -datapath_only 3.0 -from $nic_event15_s -to [get_cells -of_objects $nic_event15_d]
set_bus_skew 3.0 -from $nic_event15_s -to [get_cells -of_objects $nic_event15_d]

# GMII has no 64b/66b bad-block events (3, 5). Strict preamble mode also
# makes the tolerated-preamble event (14) constant. Constrain the live sources.
set nic_1g_event0_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[0].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event0_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event0_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event0_s -to [get_cells -of_objects $nic_1g_event0_d]
set_bus_skew 3.0 -from $nic_1g_event0_s -to [get_cells -of_objects $nic_1g_event0_d]
set nic_1g_event1_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[1].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event1_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event1_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event1_s -to [get_cells -of_objects $nic_1g_event1_d]
set_bus_skew 3.0 -from $nic_1g_event1_s -to [get_cells -of_objects $nic_1g_event1_d]
set nic_1g_event2_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[2].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event2_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event2_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event2_s -to [get_cells -of_objects $nic_1g_event2_d]
set_bus_skew 3.0 -from $nic_1g_event2_s -to [get_cells -of_objects $nic_1g_event2_d]
set nic_1g_event4_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[4].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event4_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event4_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event4_s -to [get_cells -of_objects $nic_1g_event4_d]
set_bus_skew 3.0 -from $nic_1g_event4_s -to [get_cells -of_objects $nic_1g_event4_d]
set nic_1g_event6_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[6].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event6_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event6_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event6_s -to [get_cells -of_objects $nic_1g_event6_d]
set_bus_skew 3.0 -from $nic_1g_event6_s -to [get_cells -of_objects $nic_1g_event6_d]
set nic_1g_event7_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[7].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event7_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event7_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event7_s -to [get_cells -of_objects $nic_1g_event7_d]
set_bus_skew 3.0 -from $nic_1g_event7_s -to [get_cells -of_objects $nic_1g_event7_d]
set nic_1g_event8_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[8].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event8_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event8_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event8_s -to [get_cells -of_objects $nic_1g_event8_d]
set_bus_skew 3.0 -from $nic_1g_event8_s -to [get_cells -of_objects $nic_1g_event8_d]
set nic_1g_event9_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[9].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event9_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event9_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event9_s -to [get_cells -of_objects $nic_1g_event9_d]
set_bus_skew 3.0 -from $nic_1g_event9_s -to [get_cells -of_objects $nic_1g_event9_d]
set nic_1g_event10_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[10].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event10_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event10_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event10_s -to [get_cells -of_objects $nic_1g_event10_d]
set_bus_skew 3.0 -from $nic_1g_event10_s -to [get_cells -of_objects $nic_1g_event10_d]
set nic_1g_event11_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[11].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event11_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event11_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event11_s -to [get_cells -of_objects $nic_1g_event11_d]
set_bus_skew 3.0 -from $nic_1g_event11_s -to [get_cells -of_objects $nic_1g_event11_d]
set nic_1g_event12_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[12].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event12_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event12_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event12_s -to [get_cells -of_objects $nic_1g_event12_d]
set_bus_skew 3.0 -from $nic_1g_event12_s -to [get_cells -of_objects $nic_1g_event12_d]
set nic_1g_event13_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[13].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event13_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event13_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event13_s -to [get_cells -of_objects $nic_1g_event13_d]
set_bus_skew 3.0 -from $nic_1g_event13_s -to [get_cells -of_objects $nic_1g_event13_d]
set nic_1g_event15_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[15].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event15_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event15_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event15_s -to [get_cells -of_objects $nic_1g_event15_d]
set_bus_skew 3.0 -from $nic_1g_event15_s -to [get_cells -of_objects $nic_1g_event15_d]
set nic_1g_event16_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[16].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event16_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event16_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event16_s -to [get_cells -of_objects $nic_1g_event16_d]
set_bus_skew 3.0 -from $nic_1g_event16_s -to [get_cells -of_objects $nic_1g_event16_d]
set nic_1g_event17_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[17].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event17_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event17_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event17_s -to [get_cells -of_objects $nic_1g_event17_d]
set_bus_skew 3.0 -from $nic_1g_event17_s -to [get_cells -of_objects $nic_1g_event17_d]
set nic_1g_event18_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[18].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event18_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event18_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event18_s -to [get_cells -of_objects $nic_1g_event18_d]
set_bus_skew 3.0 -from $nic_1g_event18_s -to [get_cells -of_objects $nic_1g_event18_d]
set nic_1g_event19_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[19].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event19_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event19_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event19_s -to [get_cells -of_objects $nic_1g_event19_d]
set_bus_skew 3.0 -from $nic_1g_event19_s -to [get_cells -of_objects $nic_1g_event19_d]
set nic_1g_event20_d [get_pins -hierarchical -filter {NAME =~ "*nic_1g_mac/u_cdc/g_events[20].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_1g_event20_s [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_1g_event20_d]]]
set_max_delay -datapath_only 3.0 -from $nic_1g_event20_s -to [get_cells -of_objects $nic_1g_event20_d]
set_bus_skew 3.0 -from $nic_1g_event20_s -to [get_cells -of_objects $nic_1g_event20_d]

# Clause 22 writes, read turnaround and RECR reads. MDC toggles every
# 16 CPU/4 cycles (>=319 ns). The PHY needs 10 ns setup/hold and specifies
# 10 ns clock-to-data (DP83867IS section 6.8). Budget 80 ns each way and
# 20 ns for board delay and uncertainty. Even a falling-edge response
# reaches stage 1 within 190 ns, before the 14-cycle (>=279 ns) deadline.
# The same bounds leave >219 ns for output setup, hold and bus release.
set_max_delay -datapath_only 80.0 -from [get_cells u_eth1g/u_mdio/mdc_q_reg] -to [get_ports o_phy_mdc]
set_max_delay -datapath_only 80.0 -from [get_cells {u_eth1g/u_mdio/mdio_o_q_reg u_eth1g/u_mdio/mdio_t_q_reg}] -to [get_ports io_phy_mdio]
set_max_delay -datapath_only 80.0 -from [get_ports io_phy_mdio] -to [get_pins u_eth1g/u_mdio/mdio_i_s1_q_reg/D]

# Runtime mode-0 SPI through STARTUPE3 (XAPP1280). Keep SCK with its
# synchronous feedback logic in SLR2. SCK and MISO each cross to or from
# the fixed configuration site in SLR1. The shifter consumes the old
# second stage, so MISO must reach stage 0 within D-2 CPU cycles of the
# falling SCK launch. The ROM, FSBL and U-Boot enforce D >= 8 at 200 MHz
# and D >= 6 at 100 MHz. At 0.85 V (DS923 -2, MT25QU01G STR, <=30 pF)
# with <=1 ns per board trace, the round trip in ns is
#   5.5 fabric + 6.5 USRCCLKO + 2 board + 6 tCLQV + 3.1 DI + 5.5 fabric
#   = 28.6 < 6 x 4.999 (scalar) and 4 x 9.999 (vector).
# CS and MOSI have a half cycle (>=39.99 ns) on each side of SCK rising.
# 8 fabric + 7.7 max DO/FCSBO + 1 board + 3.375 setup fits. Even with
# zero data delay, 5.5 + 6.5 + 1 ns clock delay leaves >26 ns hold.
# These pins deliberately end/start timing at the fabric boundary
# (Vivado 18-514/515). STARTUPE3 has no internal STA arcs for these paths.
set_max_delay -datapath_only 5.5 -from $core_clk -to [get_pins u_startup/USRCCLKO]
set_max_delay -datapath_only 5.5 -from [get_pins {u_startup/DI[1]}] \
    -to [get_pins -hierarchical -filter {NAME =~ "*gen_boot_spi.spi_miso_sync_q_reg[0]/D"}]
set_max_delay -datapath_only 8.0 -from $core_clk -to [get_pins {u_startup/DO[0] u_startup/FCSBO}]

# -----------------------------------------------------------------------------
# 9. Floorplanning
# -----------------------------------------------------------------------------
# Keep the subsystem, DDR controller and initializer in SLR2 by default.
# Opt and place restore existing regions from the prior checkpoint.
expr {[get_pblocks -quiet pblock_slr2] eq "" ? [create_pblock pblock_slr2] : ""}
resize_pblock pblock_slr2 -add {SLR2}
add_cells_to_pblock [get_pblocks pblock_slr2] [get_cells -quiet {u_frost_subsystem gen_real_ddr.ddr_subsystem gen_real_ddr.u_ddr_init}]
# Configuration primitives use their fixed device sites.
remove_cells_from_pblock [get_pblocks pblock_slr2] [get_cells -quiet -hierarchical -filter {
    NAME =~ "u_frost_subsystem/*" && PRIMITIVE_GROUP == CONFIGURATION && PRIMITIVE_LEVEL != INTERNAL
}]

# Only the two management reset catcher presets see these asynchronous
# sources. The release chain and all sequencer loads stay timed on CPU/4.
set boot_pins [get_pins -hierarchical -filter {NAME =~ "u_eth1g/u_boot_reset/chain_q_reg[*]/PRE"}]
set_false_path -from [get_ports cpu_reset] -to $boot_pins
set_false_path -through [get_pins u_clock_gen/u_mmcm/LOCKED] -to $boot_pins

# Without RVY the button directly clears these two chains. With RVY the
# DDR hold registers isolate them and ddr_isolation.tcl selects the hold
# clears after linking. Keep all synchronous reset consumers visible.
set_false_path -from [get_ports cpu_reset] -to [get_pins -hierarchical -filter {
    NAME =~ "ddr_init_rst_sync_q_reg*/CLR" || NAME =~ "jtag_aresetn_synchronizer_reg*/CLR"}]
# Asynchronous UART peer and static indicators / PHY reset.
set_false_path -from [get_ports i_uart_rx] -to [get_pins -hierarchical -filter {NAME =~ "*/uart_input_sync_reg[0]/D"}]
set_false_path -to [get_ports {gpio_led[*] o_uart_tx o_phy_rst_n}]
