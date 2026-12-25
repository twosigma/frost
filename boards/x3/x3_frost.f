# X3 board sources

# FROST RISC-V processor core and all submodules
-f $(ROOT)/hw/rtl/frost.f

# Common Xilinx low-BRAM JTAG loader
$(ROOT)/boards/xilinx_bram_loader.sv

# Common Xilinx FROST subsystem (BRAM loader, CPU, BSCAN debug)
$(ROOT)/boards/xilinx_frost_subsystem.sv

# X3 power-up DDR4 region writer (ECC needs the array written before a read)
$(ROOT)/boards/x3/x3_ddr_init.sv

# X3 DDR4 ECC register poller for the memory error unit
$(ROOT)/boards/x3/x3_ecc_reader.sv

# X3 NIC transceiver (GTY wizard core from fpga/build/x3_gty_ip.tcl)
$(ROOT)/boards/x3/x3_nic_gty.sv

# X3 CPU clock transceiver (GTY wizard core from fpga/build/x3_gty_ip.tcl)
$(ROOT)/boards/x3/x3_cpu_clock_gty.sv

# X3 board wrapper with UltraScale+ FPGA primitives
$(ROOT)/boards/x3/x3_frost.sv
