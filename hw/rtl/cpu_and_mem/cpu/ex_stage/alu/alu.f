# ALU (Arithmetic Logic Unit) file list
# Integer ALU with base integer, B, Zicond, Zbkb, and Zbkx operations, where
# B = Zba + Zbb + Zbs (the full bit manipulation extension).
# int_muldiv_shim includes the multiplier and divider through fu_shims.f.
# M-extension operations do not execute in alu.sv.

# Fully pipelined multiplier (sign correction around the shared DSP-tiled
# unsigned core, latency riscv_pkg::MulPipeDepth)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/dsp_tiled_multiplier_unsigned.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/alu/multiplier.sv

# Iterative radix-16 divider (four quotient bits per cycle, quotient-length
# skipping, power-of-two and trivial fast paths, single-entry DIV/REM memo)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/alu/divider.sv

# ALU: single-cycle combinational integer, logic, and bit-manipulation
# datapath
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/alu/alu.sv
