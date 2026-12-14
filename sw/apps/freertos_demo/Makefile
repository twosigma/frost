#    Copyright 2026 Two Sigma Open Source, LLC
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

# FreeRTOS demo on FROST. The kernel is the sw/FreeRTOS-Kernel submodule, built
# unmodified. The port layer (port_frost.c, port_frost_asm.S) is FROST-specific.

# MEM_CONFIG selects the linker script; common.mk supplies the DDR boot stub
# and image split. BRAM holds the whole program in bram mode; ddr mode places
# it, including the FreeRTOS heap and task stacks, in cached DDR.
# Set LINKER_SCRIPT before common.mk assigns its ?= default.
MEM_CONFIG ?= bram

ifeq ($(MEM_CONFIG),ddr)
LINKER_SCRIPT := link_freertos_ddr.ld
else
LINKER_SCRIPT := link_freertos.ld
endif

FREERTOS_DIR := ../../FreeRTOS-Kernel

FREERTOS_SRC := $(FREERTOS_DIR)/tasks.c \
                $(FREERTOS_DIR)/list.c \
                $(FREERTOS_DIR)/queue.c

# heap_4 keeps its pool in a ucHeap array in .bss. FreeRTOS carves task stacks
# and kernel objects out of it, so the linker scripts define no .heap section.
FREERTOS_HEAP := $(FREERTOS_DIR)/portable/MemMang/heap_4.c

APP_SRC := main.c ../../lib/src/uart.c ../../lib/src/string.c

# FROST port layer, in place of the upstream generic RISC-V port: tick and
# critical sections in C, trap entry and context switch in assembly.
FROST_PORT_C := port_frost.c

EXTRA_ASM_SRC := port_frost_asm.S

SRC_C := $(APP_SRC) $(FROST_PORT_C) $(FREERTOS_SRC) $(FREERTOS_HEAP)

# -I. finds this app's FreeRTOSConfig.h and portmacro.h.
FREERTOS_INCLUDES := -I$(FREERTOS_DIR)/include \
                     -I.

# The port saves integer state only and starts each task with FS=Off.
MABI := lp64
FROST_MARCH_EXTENSIONS := imac_zicsr_zicntr_zifencei_zba_zbb_zbs_zicond_zihintpause
# Effective mtime counts per second, including any timer speedup.
FROST_MTIME_HZ ?= $(FPGA_CPU_CLK_FREQ)
EXTRA_CFLAGS = $(FREERTOS_INCLUDES) -DFROST_MTIME_HZ=$(FROST_MTIME_HZ)

include ../../common/common.mk
