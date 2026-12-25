# X3 pins, I/O standards, and timing constraints

# ================================================================
# BITSTREAM GENERATION CONFIGURATION
# ================================================================
set_property CONFIG_VOLTAGE 1.8                        [current_design]
# Load the default bitstream if a configuration attempt fails
set_property BITSTREAM.CONFIG.CONFIGFALLBACK Enable    [current_design]
# Compress bitstream for faster loading
set_property BITSTREAM.GENERAL.COMPRESS TRUE           [current_design]
set_property CONFIG_MODE SPIx4                         [current_design]
set_property BITSTREAM.CONFIG.SPI_BUSWIDTH 4           [current_design]
# Use internal clock for configuration
set_property BITSTREAM.CONFIG.EXTMASTERCCLK_EN disable [current_design]
# Configuration clock rate (MHz)
set_property BITSTREAM.CONFIG.CONFIGRATE 85.0          [current_design]
set_property BITSTREAM.CONFIG.SPI_FALL_EDGE YES        [current_design]
set_property BITSTREAM.CONFIG.UNUSEDPIN Pullup         [current_design]
set_property BITSTREAM.CONFIG.SPI_32BIT_ADDR Yes       [current_design]

# ================================================================
# CLOCK - 300MHz differential system clock
# ================================================================
set_property -dict {PACKAGE_PIN AL23 IOSTANDARD LVDS} [get_ports i_sysclk_n]
set_property -dict {PACKAGE_PIN AK23 IOSTANDARD LVDS} [get_ports i_sysclk_p]
create_clock -period 3.333 -name sysclk [get_ports i_sysclk_p]

# ================================================================
# NIC transceiver - quad 231
# ================================================================
# The card's 161.1328125 MHz Ethernet reference clock (CLK1_LVDS_161) on
# MGTREFCLK0 of quad 231, and GTY channel X0Y28, lane 1 of the DSFP28 cage
# labelled 2. The transceiver wizard core's own XDC places the channel
# (GTYE4_CHANNEL_X0Y28); these pins are that channel's. Vivado derives the
# transceiver's TX, RX and user clocks from the reference clock period below.
set_property PACKAGE_PIN P9 [get_ports i_nic_refclk_p]
set_property PACKAGE_PIN P8 [get_ports i_nic_refclk_n]
set_property PACKAGE_PIN J7 [get_ports o_nic_txp]
set_property PACKAGE_PIN J6 [get_ports o_nic_txn]
set_property PACKAGE_PIN K4 [get_ports i_nic_rxp]
set_property PACKAGE_PIN K3 [get_ports i_nic_rxn]
create_clock -period 6.206 -name nic_gty_refclk [get_ports i_nic_refclk_p]

# ================================================================
# CPU clock transceiver - quad 231
# ================================================================
# GTY channel X0Y29 on its own CPLL from the same reference clock
# (boards/x3/x3_cpu_clock_gty.sv); its wizard core's XDC places the channel.
# It carries no data and holds TX in electrical idle.
set_property PACKAGE_PIN H5 [get_ports o_cpu_clock_txp]
set_property PACKAGE_PIN H4 [get_ports o_cpu_clock_txn]
set_property PACKAGE_PIN J2 [get_ports i_cpu_clock_rxp]
set_property PACKAGE_PIN J1 [get_ports i_cpu_clock_rxn]

# Build and timing tools require the CPU clock name clock_from_mmcm for both
# GTY (CPU_CLK_DIV 1/2) and MMCM (3/4) sources. At CPU_CLK_DIV 1, synthesis
# times the CPU domain against the CPU clock wizard's in-context TXOUTCLK
# clock, which carries the wizard pin's name. The rename below applies only
# to an automatically derived clock, so it takes effect once the transceiver
# netlists are linked.
create_generated_clock -quiet -name clock_from_mmcm [get_pins -quiet [get_property -quiet SOURCE_PINS [get_clocks -quiet -of_objects [get_nets -quiet main_clock]]]]

# Place CPU clock roots near the core for skew. X2Y7 is the synthesis and
# optimization default; the full-rate flow selects X1Y9 before place_design.
set_property USER_CLOCK_ROOT X2Y7 [get_nets {main_clock divided_clock_by_4}]

# The transceiver's supervisor synchronizes TX reset done, a level that rises
# on the transceiver's user clock, into the free-running domain. Its
# asynchronous clears (cdc_reset_sync) are covered by the chain_q PRE false
# path in the NIC section.
set_false_path -to [get_pins -hierarchical -filter {NAME =~ "*cpu_clock_source/u_status_sync/stage_q_reg[0]*/D"}]

# ================================================================
# UART - Serial communication for debug console
# ================================================================
set_property -dict {PACKAGE_PIN AP24 IOSTANDARD LVCMOS18} [get_ports o_uart_tx]
set_property -dict {PACKAGE_PIN AR24 IOSTANDARD LVCMOS18} [get_ports i_uart_rx]
# UART has no forwarded clock. Only the first RX sample and the external
# TX pad are asynchronous. The second RX stage and TX register stay timed.
set_false_path -from [get_ports i_uart_rx] -to [get_pins -hierarchical -filter {NAME =~ "*/uart_input_sync_reg[0]/D"}]
set_false_path -to [get_ports o_uart_tx]

#####################################################################
# DDR4 SDRAM + dedicated 300 MHz system clock
# The ddr_subsys block design exposes interfaces with matching port names.
#####################################################################
set_property PACKAGE_PIN AN27              [get_ports "default_300mhz_clk0_clk_p"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_66_AN27
set_property IOSTANDARD LVDS               [get_ports "default_300mhz_clk0_clk_p"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_66_AN27
set_property PACKAGE_PIN AN28              [get_ports "default_300mhz_clk0_clk_n"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L13N_T2L_N1_GC_QBC_66_AN28
set_property IOSTANDARD LVDS               [get_ports "default_300mhz_clk0_clk_n"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L13N_T2L_N1_GC_QBC_66_AN28
set_property PACKAGE_PIN AM30              [get_ports "ddr4_sdram_c0_adr[0]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_66_AM30
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[0]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_66_AM30
set_property PACKAGE_PIN AR31              [get_ports "ddr4_sdram_c0_adr[1]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_66_AR31
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[1]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_66_AR31
set_property PACKAGE_PIN AN29              [get_ports "ddr4_sdram_c0_adr[10]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_66_AN29
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[10]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_66_AN29
set_property PACKAGE_PIN AR28              [get_ports "ddr4_sdram_c0_adr[11]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_66_AR28
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[11]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_66_AR28
set_property PACKAGE_PIN AP30              [get_ports "ddr4_sdram_c0_adr[12]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_66_AP30
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[12]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_66_AP30
set_property PACKAGE_PIN AU25              [get_ports "ddr4_sdram_c0_adr[13]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_T1U_N12_66_AU25
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[13]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_T1U_N12_66_AU25
set_property PACKAGE_PIN AP29              [get_ports "ddr4_sdram_c0_adr[2]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_66_AP29
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[2]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_66_AP29
set_property PACKAGE_PIN AT30              [get_ports "ddr4_sdram_c0_adr[3]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_66_AT30
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[3]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_66_AT30
set_property PACKAGE_PIN AL30              [get_ports "ddr4_sdram_c0_adr[4]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_66_AL30
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[4]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_66_AL30
set_property PACKAGE_PIN AT26              [get_ports "ddr4_sdram_c0_adr[5]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_66_AT26
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[5]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_66_AT26
set_property PACKAGE_PIN AL31              [get_ports "ddr4_sdram_c0_adr[6]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L1N_T0L_N1_DBC_66_AL31
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[6]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L1N_T0L_N1_DBC_66_AL31
set_property PACKAGE_PIN AU26              [get_ports "ddr4_sdram_c0_adr[7]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_66_AU26
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[7]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_66_AU26
set_property PACKAGE_PIN AT28              [get_ports "ddr4_sdram_c0_adr[8]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_66_AT28
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[8]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_66_AT28
set_property PACKAGE_PIN AR29              [get_ports "ddr4_sdram_c0_adr[9]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_66_AR29
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[9]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_66_AR29
set_property PACKAGE_PIN AM27              [get_ports "ddr4_sdram_c0_act_n"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_66_AM27
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_act_n"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_66_AM27
set_property PACKAGE_PIN AN30              [get_ports "ddr4_sdram_c0_ba[0]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_66_AN30
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_ba[0]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_66_AN30
set_property PACKAGE_PIN AU27              [get_ports "ddr4_sdram_c0_ba[1]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_66_AU27
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_ba[1]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_66_AU27
set_property PACKAGE_PIN AK26              [get_ports "ddr4_sdram_c0_bg[0]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_66_AK26
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_bg[0]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_66_AK26
set_property PACKAGE_PIN AR27              [get_ports "ddr4_sdram_c0_adr[15]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_66_AR27
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[15]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_66_AR27
set_property PACKAGE_PIN AU30              [get_ports "ddr4_sdram_c0_ck_c"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L7N_T1L_N1_QBC_AD13N_66_AU30
set_property IOSTANDARD DIFF_SSTL12_DCI    [get_ports "ddr4_sdram_c0_ck_c"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L7N_T1L_N1_QBC_AD13N_66_AU30
set_property PACKAGE_PIN AT29              [get_ports "ddr4_sdram_c0_ck_t"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_66_AT29
set_property IOSTANDARD DIFF_SSTL12_DCI    [get_ports "ddr4_sdram_c0_ck_t"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_66_AT29
set_property PACKAGE_PIN AL26              [get_ports "ddr4_sdram_c0_cke"]           ;#  Bank  66 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_66_AL26
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_cke"]           ;#  Bank  66 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_66_AL26
set_property PACKAGE_PIN AM31              [get_ports "ddr4_sdram_c0_cs_n"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_66_AM31
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_cs_n"]          ;#  Bank  66 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_66_AM31
set_property PACKAGE_PIN AN37              [get_ports "ddr4_sdram_c0_dm_n[0]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_67_AN37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[0]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_67_AN37
set_property PACKAGE_PIN AK29              [get_ports "ddr4_sdram_c0_dm_n[1]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_66_AK29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[1]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_66_AK29
set_property PACKAGE_PIN Y33               [get_ports "ddr4_sdram_c0_dm_n[2]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_68_Y33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[2]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_68_Y33
set_property PACKAGE_PIN AB36              [get_ports "ddr4_sdram_c0_dm_n[3]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_68_AB36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[3]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_68_AB36
set_property PACKAGE_PIN AM36              [get_ports "ddr4_sdram_c0_dm_n[4]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_67_AM36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[4]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_67_AM36
set_property PACKAGE_PIN AH37              [get_ports "ddr4_sdram_c0_dm_n[5]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_67_AH37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[5]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L19P_T3L_N0_DBC_AD9P_67_AH37
set_property PACKAGE_PIN AC37              [get_ports "ddr4_sdram_c0_dm_n[6]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_68_AC37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[6]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L7P_T1L_N0_QBC_AD13P_68_AC37
set_property PACKAGE_PIN AE32              [get_ports "ddr4_sdram_c0_dm_n[7]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_68_AE32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[7]"]       ;#  Bank  68 VCCO - 1V2_VCCO - IO_L13P_T2L_N0_GC_QBC_68_AE32
set_property PACKAGE_PIN AU31              [get_ports "ddr4_sdram_c0_dm_n[8]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_67_AU31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dm_n[8]"]       ;#  Bank  67 VCCO - 1V2_VCCO - IO_L1P_T0L_N0_DBC_67_AU31
set_property PACKAGE_PIN AM35              [get_ports "ddr4_sdram_c0_dq[0]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L12P_T1U_N10_GC_67_AM35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[0]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L12P_T1U_N10_GC_67_AM35
set_property PACKAGE_PIN AP34              [get_ports "ddr4_sdram_c0_dq[1]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_67_AP34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[1]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_67_AP34
set_property PACKAGE_PIN AJ31              [get_ports "ddr4_sdram_c0_dq[10]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_66_AJ31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[10]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_66_AJ31
set_property PACKAGE_PIN AG31              [get_ports "ddr4_sdram_c0_dq[11]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_66_AG31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[11]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_66_AG31
set_property PACKAGE_PIN AH29              [get_ports "ddr4_sdram_c0_dq[12]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_66_AH29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[12]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_66_AH29
set_property PACKAGE_PIN AF30              [get_ports "ddr4_sdram_c0_dq[13]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_66_AF30
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[13]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_66_AF30
set_property PACKAGE_PIN AJ30              [get_ports "ddr4_sdram_c0_dq[14]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_66_AJ30
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[14]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_66_AJ30
set_property PACKAGE_PIN AF29              [get_ports "ddr4_sdram_c0_dq[15]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_66_AF29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[15]"]        ;#  Bank  66 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_66_AF29
set_property PACKAGE_PIN AB32              [get_ports "ddr4_sdram_c0_dq[16]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_68_AB32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[16]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_68_AB32
set_property PACKAGE_PIN Y32               [get_ports "ddr4_sdram_c0_dq[17]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_68_Y32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[17]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_68_Y32
set_property PACKAGE_PIN W32               [get_ports "ddr4_sdram_c0_dq[18]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_68_W32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[18]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_68_W32
set_property PACKAGE_PIN W31               [get_ports "ddr4_sdram_c0_dq[19]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_68_W31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[19]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_68_W31
set_property PACKAGE_PIN AN33              [get_ports "ddr4_sdram_c0_dq[2]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_67_AN33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[2]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_67_AN33
set_property PACKAGE_PIN AB31              [get_ports "ddr4_sdram_c0_dq[20]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_68_AB31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[20]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_68_AB31
set_property PACKAGE_PIN W30               [get_ports "ddr4_sdram_c0_dq[21]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_68_W30
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[21]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_68_W30
set_property PACKAGE_PIN AA29              [get_ports "ddr4_sdram_c0_dq[22]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_68_AA29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[22]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_68_AA29
set_property PACKAGE_PIN Y29               [get_ports "ddr4_sdram_c0_dq[23]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_68_Y29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[23]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_68_Y29
set_property PACKAGE_PIN Y34               [get_ports "ddr4_sdram_c0_dq[24]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_68_Y34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[24]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_68_Y34
set_property PACKAGE_PIN AA35              [get_ports "ddr4_sdram_c0_dq[25]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L5N_T0U_N9_AD14N_68_AA35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[25]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L5N_T0U_N9_AD14N_68_AA35
set_property PACKAGE_PIN W36               [get_ports "ddr4_sdram_c0_dq[26]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_68_W36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[26]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_68_W36
set_property PACKAGE_PIN AA34              [get_ports "ddr4_sdram_c0_dq[27]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_68_AA34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[27]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_68_AA34
set_property PACKAGE_PIN AA36              [get_ports "ddr4_sdram_c0_dq[28]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_68_AA36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[28]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_68_AA36
set_property PACKAGE_PIN W37               [get_ports "ddr4_sdram_c0_dq[29]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_68_W37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[29]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_68_W37
set_property PACKAGE_PIN AN34              [get_ports "ddr4_sdram_c0_dq[3]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_67_AN34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[3]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_67_AN34
set_property PACKAGE_PIN Y36               [get_ports "ddr4_sdram_c0_dq[30]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_68_Y36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[30]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_68_Y36
set_property PACKAGE_PIN AB35              [get_ports "ddr4_sdram_c0_dq[31]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_68_AB35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[31]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_68_AB35
set_property PACKAGE_PIN AL34              [get_ports "ddr4_sdram_c0_dq[32]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_67_AL34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[32]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_67_AL34
set_property PACKAGE_PIN AL36              [get_ports "ddr4_sdram_c0_dq[33]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L14N_T2L_N3_GC_67_AL36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[33]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L14N_T2L_N3_GC_67_AL36
set_property PACKAGE_PIN AL35              [get_ports "ddr4_sdram_c0_dq[34]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L14P_T2L_N2_GC_67_AL35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[34]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L14P_T2L_N2_GC_67_AL35
set_property PACKAGE_PIN AK36              [get_ports "ddr4_sdram_c0_dq[35]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L17P_T2U_N8_AD10P_67_AK36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[35]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L17P_T2U_N8_AD10P_67_AK36
set_property PACKAGE_PIN AL33              [get_ports "ddr4_sdram_c0_dq[36]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L15P_T2L_N4_AD11P_67_AL33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[36]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L15P_T2L_N4_AD11P_67_AL33
set_property PACKAGE_PIN AK37              [get_ports "ddr4_sdram_c0_dq[37]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L17N_T2U_N9_AD10N_67_AK37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[37]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L17N_T2U_N9_AD10N_67_AK37
set_property PACKAGE_PIN AJ36              [get_ports "ddr4_sdram_c0_dq[38]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L18N_T2U_N11_AD2N_67_AJ36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[38]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L18N_T2U_N11_AD2N_67_AJ36
set_property PACKAGE_PIN AJ35              [get_ports "ddr4_sdram_c0_dq[39]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L18P_T2U_N10_AD2P_67_AJ35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[39]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L18P_T2U_N10_AD2P_67_AJ35
set_property PACKAGE_PIN AM33              [get_ports "ddr4_sdram_c0_dq[4]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_67_AM33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[4]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_67_AM33
set_property PACKAGE_PIN AG35              [get_ports "ddr4_sdram_c0_dq[40]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_67_AG35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[40]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L23P_T3U_N8_67_AG35
set_property PACKAGE_PIN AH32              [get_ports "ddr4_sdram_c0_dq[41]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_67_AH32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[41]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L21P_T3L_N4_AD8P_67_AH32
set_property PACKAGE_PIN AH35              [get_ports "ddr4_sdram_c0_dq[42]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_67_AH35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[42]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L23N_T3U_N9_67_AH35
set_property PACKAGE_PIN AG37              [get_ports "ddr4_sdram_c0_dq[43]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_67_AG37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[43]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L24N_T3U_N11_67_AG37
set_property PACKAGE_PIN AH34              [get_ports "ddr4_sdram_c0_dq[44]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_67_AH34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[44]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L20P_T3L_N2_AD1P_67_AH34
set_property PACKAGE_PIN AJ32              [get_ports "ddr4_sdram_c0_dq[45]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_67_AJ32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[45]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_67_AJ32
set_property PACKAGE_PIN AJ34              [get_ports "ddr4_sdram_c0_dq[46]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_67_AJ34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[46]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L20N_T3L_N3_AD1N_67_AJ34
set_property PACKAGE_PIN AG36              [get_ports "ddr4_sdram_c0_dq[47]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_67_AG36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[47]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_67_AG36
set_property PACKAGE_PIN AE36              [get_ports "ddr4_sdram_c0_dq[48]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_68_AE36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[48]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L9P_T1L_N4_AD12P_68_AE36
set_property PACKAGE_PIN AC34              [get_ports "ddr4_sdram_c0_dq[49]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_68_AC34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[49]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_68_AC34
set_property PACKAGE_PIN AR37              [get_ports "ddr4_sdram_c0_dq[5]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_67_AR37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[5]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_67_AR37
set_property PACKAGE_PIN AD36              [get_ports "ddr4_sdram_c0_dq[50]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_68_AD36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[50]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_68_AD36
set_property PACKAGE_PIN AD34              [get_ports "ddr4_sdram_c0_dq[51]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_68_AD34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[51]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L11N_T1U_N9_GC_68_AD34
set_property PACKAGE_PIN AE37              [get_ports "ddr4_sdram_c0_dq[52]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_68_AE37
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[52]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L8N_T1L_N3_AD5N_68_AE37
set_property PACKAGE_PIN AE34              [get_ports "ddr4_sdram_c0_dq[53]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L12P_T1U_N10_GC_68_AE34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[53]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L12P_T1U_N10_GC_68_AE34
set_property PACKAGE_PIN AF36              [get_ports "ddr4_sdram_c0_dq[54]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_68_AF36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[54]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_68_AF36
set_property PACKAGE_PIN AF34              [get_ports "ddr4_sdram_c0_dq[55]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_68_AF34
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[55]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_68_AF34
set_property PACKAGE_PIN AB33              [get_ports "ddr4_sdram_c0_dq[56]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L18P_T2U_N10_AD2P_68_AB33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[56]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L18P_T2U_N10_AD2P_68_AB33
set_property PACKAGE_PIN AD30              [get_ports "ddr4_sdram_c0_dq[57]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L14P_T2L_N2_GC_68_AD30
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[57]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L14P_T2L_N2_GC_68_AD30
set_property PACKAGE_PIN AC33              [get_ports "ddr4_sdram_c0_dq[58]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L18N_T2U_N11_AD2N_68_AC33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[58]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L18N_T2U_N11_AD2N_68_AC33
set_property PACKAGE_PIN AC32              [get_ports "ddr4_sdram_c0_dq[59]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L17P_T2U_N8_AD10P_68_AC32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[59]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L17P_T2U_N8_AD10P_68_AC32
set_property PACKAGE_PIN AN35              [get_ports "ddr4_sdram_c0_dq[6]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_67_AN35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[6]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_67_AN35
set_property PACKAGE_PIN AD32              [get_ports "ddr4_sdram_c0_dq[60]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L17N_T2U_N9_AD10N_68_AD32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[60]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L17N_T2U_N9_AD10N_68_AD32
set_property PACKAGE_PIN AC29              [get_ports "ddr4_sdram_c0_dq[61]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L15P_T2L_N4_AD11P_68_AC29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[61]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L15P_T2L_N4_AD11P_68_AC29
set_property PACKAGE_PIN AE31              [get_ports "ddr4_sdram_c0_dq[62]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L14N_T2L_N3_GC_68_AE31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[62]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L14N_T2L_N3_GC_68_AE31
set_property PACKAGE_PIN AD29              [get_ports "ddr4_sdram_c0_dq[63]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_68_AD29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[63]"]        ;#  Bank  68 VCCO - 1V2_VCCO - IO_L15N_T2L_N5_AD11N_68_AD29
set_property PACKAGE_PIN AU33              [get_ports "ddr4_sdram_c0_dq[64]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_67_AU33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[64]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L2N_T0L_N3_67_AU33
set_property PACKAGE_PIN AT36              [get_ports "ddr4_sdram_c0_dq[65]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L5N_T0U_N9_AD14N_67_AT36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[65]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L5N_T0U_N9_AD14N_67_AT36
set_property PACKAGE_PIN AT33              [get_ports "ddr4_sdram_c0_dq[66]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_67_AT33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[66]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L2P_T0L_N2_67_AT33
set_property PACKAGE_PIN AR36              [get_ports "ddr4_sdram_c0_dq[67]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_67_AR36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[67]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L6N_T0U_N11_AD6N_67_AR36
set_property PACKAGE_PIN AR32              [get_ports "ddr4_sdram_c0_dq[68]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_67_AR32
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[68]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L3P_T0L_N4_AD15P_67_AR32
set_property PACKAGE_PIN AP35              [get_ports "ddr4_sdram_c0_dq[69]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_67_AP35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[69]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L6P_T0U_N10_AD6P_67_AP35
set_property PACKAGE_PIN AP36              [get_ports "ddr4_sdram_c0_dq[7]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_67_AP36
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[7]"]         ;#  Bank  67 VCCO - 1V2_VCCO - IO_L8P_T1L_N2_AD5P_67_AP36
set_property PACKAGE_PIN AT35              [get_ports "ddr4_sdram_c0_dq[70]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_67_AT35
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[70]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L5P_T0U_N8_AD14P_67_AT35
set_property PACKAGE_PIN AR33              [get_ports "ddr4_sdram_c0_dq[71]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_67_AR33
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[71]"]        ;#  Bank  67 VCCO - 1V2_VCCO - IO_L3N_T0L_N5_AD15N_67_AR33
set_property PACKAGE_PIN AJ29              [get_ports "ddr4_sdram_c0_dq[8]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_66_AJ29
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[8]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L21N_T3L_N5_AD8N_66_AJ29
set_property PACKAGE_PIN AF31              [get_ports "ddr4_sdram_c0_dq[9]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_66_AF31
set_property IOSTANDARD POD12_DCI          [get_ports "ddr4_sdram_c0_dq[9]"]         ;#  Bank  66 VCCO - 1V2_VCCO - IO_L24P_T3U_N10_66_AF31
set_property PACKAGE_PIN AN32              [get_ports "ddr4_sdram_c0_dqs_c[0]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_67_AN32
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[0]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_67_AN32
set_property PACKAGE_PIN AH30              [get_ports "ddr4_sdram_c0_dqs_c[1]"]      ;#  Bank  66 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_66_AH30
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[1]"]      ;#  Bank  66 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_66_AH30
set_property PACKAGE_PIN AA31              [get_ports "ddr4_sdram_c0_dqs_c[2]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_68_AA31
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[2]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_68_AA31
set_property PACKAGE_PIN W35               [get_ports "ddr4_sdram_c0_dqs_c[3]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_68_W35
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[3]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_68_W35
set_property PACKAGE_PIN AK34              [get_ports "ddr4_sdram_c0_dqs_c[4]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_67_AK34
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[4]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_67_AK34
set_property PACKAGE_PIN AG33              [get_ports "ddr4_sdram_c0_dqs_c[5]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_67_AG33
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[5]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L22N_T3U_N7_DBC_AD0N_67_AG33
set_property PACKAGE_PIN AD35              [get_ports "ddr4_sdram_c0_dqs_c[6]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_68_AD35
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[6]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L10N_T1U_N7_QBC_AD4N_68_AD35
set_property PACKAGE_PIN AD31              [get_ports "ddr4_sdram_c0_dqs_c[7]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_68_AD31
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[7]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L16N_T2U_N7_QBC_AD3N_68_AD31
set_property PACKAGE_PIN AU35              [get_ports "ddr4_sdram_c0_dqs_c[8]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_67_AU35
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_c[8]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L4N_T0U_N7_DBC_AD7N_67_AU35
set_property PACKAGE_PIN AM32              [get_ports "ddr4_sdram_c0_dqs_t[0]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_67_AM32
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[0]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_67_AM32
set_property PACKAGE_PIN AG30              [get_ports "ddr4_sdram_c0_dqs_t[1]"]      ;#  Bank  66 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_66_AG30
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[1]"]      ;#  Bank  66 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_66_AG30
set_property PACKAGE_PIN Y31               [get_ports "ddr4_sdram_c0_dqs_t[2]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_68_Y31
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[2]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_68_Y31
set_property PACKAGE_PIN W34               [get_ports "ddr4_sdram_c0_dqs_t[3]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_68_W34
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[3]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_68_W34
set_property PACKAGE_PIN AK33              [get_ports "ddr4_sdram_c0_dqs_t[4]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_67_AK33
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[4]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_67_AK33
set_property PACKAGE_PIN AF33              [get_ports "ddr4_sdram_c0_dqs_t[5]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_67_AF33
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[5]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L22P_T3U_N6_DBC_AD0P_67_AF33
set_property PACKAGE_PIN AC35              [get_ports "ddr4_sdram_c0_dqs_t[6]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_68_AC35
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[6]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L10P_T1U_N6_QBC_AD4P_68_AC35
set_property PACKAGE_PIN AC30              [get_ports "ddr4_sdram_c0_dqs_t[7]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_68_AC30
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[7]"]      ;#  Bank  68 VCCO - 1V2_VCCO - IO_L16P_T2U_N6_QBC_AD3P_68_AC30
set_property PACKAGE_PIN AT34              [get_ports "ddr4_sdram_c0_dqs_t[8]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_67_AT34
set_property IOSTANDARD DIFF_POD12_DCI     [get_ports "ddr4_sdram_c0_dqs_t[8]"]      ;#  Bank  67 VCCO - 1V2_VCCO - IO_L4P_T0U_N6_DBC_AD7P_67_AT34
set_property PACKAGE_PIN AP27              [get_ports "ddr4_sdram_c0_odt"]           ;#  Bank  66 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_66_AP27
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_odt"]           ;#  Bank  66 VCCO - 1V2_VCCO - IO_L12N_T1U_N11_GC_66_AP27
set_property PACKAGE_PIN AU28              [get_ports "ddr4_sdram_c0_adr[16]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_66_AU28
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[16]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L9N_T1L_N5_AD12N_66_AU28
set_property PACKAGE_PIN AR26              [get_ports "ddr4_sdram_c0_adr[14]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_66_AR26
set_property IOSTANDARD SSTL12_DCI         [get_ports "ddr4_sdram_c0_adr[14]"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_L11P_T1U_N8_GC_66_AR26
set_property PACKAGE_PIN AK31              [get_ports "ddr4_sdram_c0_reset_n"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_T3U_N12_66_AK31
set_property IOSTANDARD LVCMOS12           [get_ports "ddr4_sdram_c0_reset_n"]       ;#  Bank  66 VCCO - 1V2_VCCO - IO_T3U_N12_66_AK31

# SmartConnect and the two JTAG-AXI bridges cross independent clock trees.
# A DDR clock group would override their IP datapath bounds. Preserve the
# IP exceptions. After linking, x3_cdc.tcl bounds the debug hub crossings
# and cuts only the UI reset through the DDR hold chain's async clears.
# Calibration alone enters the board through this first synchronizer D.
# Do not backslash-escape the brackets: they are literal in a
# `-filter {NAME =~ ...}` glob. "reg\[0\]" matches a literal backslash and
# silently selects nothing.
set_false_path -to [get_pins -hierarchical -filter {NAME =~ "*mem_ok_synchronizer_reg[0]/D"}]

# NIC crossings: core, TX/RX USRCLK2 (161.13 MHz, RX recovered), and the
# 150 MHz free-running supervisor clock. Use explicit exceptions so uncovered
# crossings still fail timing. Gray buses select their actual source cells,
# including pointer bits merged with binary-pointer registers.
# GTY user-clock queries resolve after the IP netlist is linked. Select only
# the NIC channel; the CPU clock has a separate GTYE4_CHANNEL.
set nic_core_clk    [get_clocks -quiet clock_from_mmcm]
set nic_gty_channel [get_cells -quiet -hierarchical -filter {REF_NAME == GTYE4_CHANNEL && NAME =~ nic_transceiver/*}]
set nic_tx_clk      [get_clocks -quiet -of_objects [get_pins -quiet -of_objects $nic_gty_channel -filter {REF_PIN_NAME == TXUSRCLK2}]]
set nic_rx_clk      [get_clocks -quiet -of_objects [get_pins -quiet -of_objects $nic_gty_channel -filter {REF_PIN_NAME == RXUSRCLK2}]]
set nic_freerun_clk [get_clocks -of_objects [get_pins freerun_clock_buffer/O]]

# Gray-coded buses: the FIFO pointers (one bus per FIFO and direction) and the
# nonconstant event counters listed below. Each listed bus gets a datapath-only
# delay bound and a bus-skew bound below the fastest source period, so a receiver
# sees at most one bit of the bus changing at a time.
set nic_d0 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set nic_s0 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d0]]]
set_max_delay -datapath_only 3.0 -from $nic_s0 -to [get_cells -of_objects $nic_d0]
set_bus_skew 3.0 -from $nic_s0 -to [get_cells -of_objects $nic_d0]
set nic_d1 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set nic_s1 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d1]]]
set_max_delay -datapath_only 3.0 -from $nic_s1 -to [get_cells -of_objects $nic_d1]
set_bus_skew 3.0 -from $nic_s1 -to [get_cells -of_objects $nic_d1]
set nic_d2 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set nic_s2 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d2]]]
set_max_delay -datapath_only 3.0 -from $nic_s2 -to [get_cells -of_objects $nic_d2]
set_bus_skew 3.0 -from $nic_s2 -to [get_cells -of_objects $nic_d2]
set nic_d3 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set nic_s3 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d3]]]
set_max_delay -datapath_only 3.0 -from $nic_s3 -to [get_cells -of_objects $nic_d3]
set_bus_skew 3.0 -from $nic_s3 -to [get_cells -of_objects $nic_d3]
# Nonconstant event sources: MAC/PCS errors (0-5), PAUSE (8-10), and
# descriptor-starved overflow (15). GMII-only sources are constant here.
set nic_d4 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[0].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s4 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d4]]]
set_max_delay -datapath_only 3.0 -from $nic_s4 -to [get_cells -of_objects $nic_d4]
set_bus_skew 3.0 -from $nic_s4 -to [get_cells -of_objects $nic_d4]
set nic_d5 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[1].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s5 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d5]]]
set_max_delay -datapath_only 3.0 -from $nic_s5 -to [get_cells -of_objects $nic_d5]
set_bus_skew 3.0 -from $nic_s5 -to [get_cells -of_objects $nic_d5]
set nic_d6 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[2].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s6 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d6]]]
set_max_delay -datapath_only 3.0 -from $nic_s6 -to [get_cells -of_objects $nic_d6]
set_bus_skew 3.0 -from $nic_s6 -to [get_cells -of_objects $nic_d6]
set nic_d7 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[3].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s7 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d7]]]
set_max_delay -datapath_only 3.0 -from $nic_s7 -to [get_cells -of_objects $nic_d7]
set_bus_skew 3.0 -from $nic_s7 -to [get_cells -of_objects $nic_d7]
set nic_d8 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[4].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s8 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d8]]]
set_max_delay -datapath_only 3.0 -from $nic_s8 -to [get_cells -of_objects $nic_d8]
set_bus_skew 3.0 -from $nic_s8 -to [get_cells -of_objects $nic_d8]
set nic_d9 [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/g_events[5].u_count/sync_gray/stage_q_reg[0]*/D"}]
set nic_s9 [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_d9]]]
set_max_delay -datapath_only 3.0 -from $nic_s9 -to [get_cells -of_objects $nic_d9]
set_bus_skew 3.0 -from $nic_s9 -to [get_cells -of_objects $nic_d9]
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

# The checksum side FIFO has a separate Gray pointer in each direction.
set nic_csum_rd [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_csum_fifo/sync_rptr/stage_q_reg[0]*/D"}]
set nic_csum_rs [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_csum_rd]]]
set_max_delay -datapath_only 3.0 -from $nic_csum_rs -to [get_cells -of_objects $nic_csum_rd]
set_bus_skew 3.0 -from $nic_csum_rs -to [get_cells -of_objects $nic_csum_rd]
set nic_csum_wd [get_pins -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_csum_fifo/sync_wptr/stage_q_reg[0]*/D"}]
set nic_csum_ws [get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -of_objects $nic_csum_wd]]]
set_max_delay -datapath_only 3.0 -from $nic_csum_ws -to [get_cells -of_objects $nic_csum_wd]
set_bus_skew 3.0 -from $nic_csum_ws -to [get_cells -of_objects $nic_csum_wd]

# A mailbox holds its payload until acknowledgement. Bound that payload
# before the synchronized request can cause the destination to sample it.
set nic_limit_payload [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_limit/payload_q_reg*" && IS_SEQUENTIAL}]
set nic_limit_capture [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_rx_limit/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 -from $nic_limit_payload -to $nic_limit_capture
set nic_mac_payload [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_mac_rx_mbx/payload_q_reg*" && IS_SEQUENTIAL}]
set nic_mac_capture [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_mac_rx_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 -from $nic_mac_payload -to $nic_mac_capture
set nic_txc_payload [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_cfg_mbx/payload_q_reg*" && IS_SEQUENTIAL}]
set nic_txc_capture [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_tx_cfg_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 -from $nic_txc_payload -to $nic_txc_capture
set nic_pause_payload [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_pause_ev_mbx/payload_q_reg*" && IS_SEQUENTIAL}]
set nic_pause_capture [get_cells -hierarchical -filter {NAME =~ "*nic_mac/u_cdc/u_pause_ev_mbx/o_dst_data_reg*" && IS_SEQUENTIAL}]
set_max_delay -datapath_only 3.0 -from $nic_pause_payload -to $nic_pause_capture

# Select the two indices of cdc_sync.stage_q and only the instances fed
# by each launch clock. The debug slice writer has a packed stage_q on the
# CPU clock. It and every synchronizer's second stage need setup and hold.
# GT reset done and CDR lock are the only live PHY status inputs.
set nic_levels [get_pins -hierarchical -filter {NAME =~ "*/stage_q_reg[0][*]/D" &&
    (NAME =~ "*nic_mac/u_cdc/*" || NAME =~ "*nic_mac/u_mac/u_recovery/fault_sync/*" ||
     NAME =~ "*nic_mac/u_mac/u_recovery/startup_request/*" || NAME =~ "*nic_mac/u_mac/u_recovery/startup_reply/*" ||
     NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][1]/D" ||
     NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][2]/D" || NAME =~ "nic_transceiver/u_supervisor/*")}]
set_max_delay -datapath_only 3.0 -from $nic_core_clk -to [filter $nic_levels {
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
set_max_delay -datapath_only 3.0 -from $nic_freerun_clk -to [filter $nic_levels {
    NAME =~ "*/u_clk_ok_sync/*" || NAME =~ "*/u_phy_status_sync/*"}]
# Loss of receive permission presets a chain on the RX clock. Bound that
# launch only. The helper launches RX reset done on the RX clock, so the
# u_rx_done_inhibit presets and all releases stay timed.
set_max_delay -datapath_only 3.0 -from $nic_freerun_clk -to [get_pins -hierarchical -filter {
    NAME =~ "nic_transceiver/u_supervisor/u_rx_permit_inhibit/chain_q_reg*/PRE"}]
# A loss of RX reset done must reach the core's RX clock-OK sampler within two
# core clocks of the first word the RX clock writes after it. The loss presets
# u_rx_lost, which clears rx_clk_ok_q, which the core samples. Vivado does not
# time through a preset or a clear, so bound the three segments one by one:
# 2.0, 1.0 and 1.5 ns. The middle one stays on the free-running clock, so it
# is not datapath-only and keeps its removal check.
set_max_delay -datapath_only 2.0 -from $nic_rx_clk -to [get_pins -hierarchical -filter {
    NAME =~ "nic_transceiver/u_supervisor/u_rx_lost/chain_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "nic_transceiver/u_supervisor/u_rx_lost/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "nic_transceiver/u_supervisor/rx_clk_ok_q_reg/CLR"}]
set_max_delay -datapath_only 1.5 -from [get_cells -hierarchical -filter {
    NAME =~ "nic_transceiver/u_supervisor/rx_clk_ok_q_reg"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg[0][1]/D"}]
# A core reset or a reset request must reach the TX domain's samplers before the
# TX FIFO, whose write pointer it clears, can deliver a stale word, which takes
# four TX clocks. Bound both assertion paths so that each stays below one TX
# clock: the two presets from the core clock, then the TX clock logic behind
# them. The TX clock segments keep their hold and removal checks.
set_max_delay -datapath_only 3.0 -from $nic_core_clk -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_*/chain_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/req_sample_q_reg[0]/D"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[1]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg*/PRE"}]
set_max_delay 1.0 -from [get_cells -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg[2]"}] -to [get_pins -hierarchical -filter {
    NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_sample_q_reg[0]/D"}]
# QPLL0LOCK and GTPOWERGOOD have no fabric launch clock. RXRESETDONE
# (bit 0) is clocked and remains under the RX bound above.
set_false_path -to [filter $nic_levels {
    NAME =~ "*/u_gt_sync/stage_q_reg[0][1]/D" || NAME =~ "*/u_gt_sync/stage_q_reg[0][2]/D"}]
# Cut asynchronous assertion only, including the CPU GT helper chains. The TX
# domain reset's presets are bounded above.
set_false_path -to [get_pins -hierarchical -filter {NAME =~ "*/chain_q_reg*/PRE" &&
    (NAME =~ "*nic_mac/u_cdc/u_rx_reset/*" || NAME =~ "*cpu_clock_source/*")}]
