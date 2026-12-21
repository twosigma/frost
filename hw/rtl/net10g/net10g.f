# net10g MAC/PCS file list (packages first). Build scripts expand $(ROOT).
# Depends on cdc_sync from hw/rtl/lib/cdc/cdc.f and sdp_block_ram_dc_init
# from hw/rtl/lib/ram/ram.f, which an including list supplies.
$(ROOT)/hw/rtl/net10g/eth10g_crc_pkg.sv
$(ROOT)/hw/rtl/net10g/eth10g_pcs_pkg.sv
$(ROOT)/hw/rtl/net10g/eth10g_crc32_64.sv
$(ROOT)/hw/rtl/net10g/eth10g_mac_tx.sv
$(ROOT)/hw/rtl/net10g/eth10g_mac_rx.sv
$(ROOT)/hw/rtl/net10g/eth10g_encode.sv
$(ROOT)/hw/rtl/net10g/eth10g_decode.sv
$(ROOT)/hw/rtl/net10g/eth10g_scrambler.sv
$(ROOT)/hw/rtl/net10g/eth10g_descrambler.sv
$(ROOT)/hw/rtl/net10g/eth10g_tx_gearbox.sv
$(ROOT)/hw/rtl/net10g/eth10g_rx_gearbox.sv
$(ROOT)/hw/rtl/net10g/eth10g_block_lock.sv
$(ROOT)/hw/rtl/net10g/eth10g_ber_monitor.sv
$(ROOT)/hw/rtl/net10g/eth10g_fault_monitor.sv
$(ROOT)/hw/rtl/net10g/eth10g_rx_sequence.sv
$(ROOT)/hw/rtl/net10g/eth10g_tx_reconcile.sv
$(ROOT)/hw/rtl/net10g/eth10g_pcs_tx.sv
$(ROOT)/hw/rtl/net10g/eth10g_pcs_rx.sv
$(ROOT)/hw/rtl/net10g/eth10g_clock_watch.sv
$(ROOT)/hw/rtl/net10g/eth10g_rx_recovery.sv
$(ROOT)/hw/rtl/net10g/eth10g_mac_pcs.sv
