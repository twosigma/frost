# Floating-point unit (FPU) file list for the F, D and Zfh extensions,
# plus the optional Zfbfmin converter.
# The core uses the iterative engine for conversions and rounding.
# The fast scalar pipeline handles register moves. Loads and stores use memory.
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/bf16_convert.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_engine.sv
# Pipelined multiply-add (FADD/FSUB/FMUL/FMA, half, single and double) and its
# leading-zero counter
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_fma_pipe.sv
# Radix-16 divider and radix-8 square root (FDIV/FSQRT, half, single and double)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_div_unit.sv
