#    Copyright (c) 2026 John Goodacre.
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

# RVY purecap variant of the bare-metal build, included by common.mk when
# FROST_PURECAP=1. The integer GCC build is the default and does not read this
# file.
#
# The purecap build needs the RVY LLVM (clang, lld). The Docker image has it
# and sets FROST_RVY_LLVM to its install prefix; outside the image, set the
# variable yourself. There is no GNU compiler for RVY. The ELF is still
# converted by GNU objcopy: llvm-objcopy has neither Verilog output nor
# --change-addresses, and objcopy does not decode instructions.

ifeq ($(strip $(FROST_RVY_LLVM)),)
ifneq ($(MAKECMDGOALS),clean)
$(error FROST_PURECAP=1 needs FROST_RVY_LLVM set to the RVY LLVM install prefix, as the Docker image does)
endif
endif

# Any GNU objcopy that reads 64-bit RISC-V ELF files.
FROST_PURECAP_OBJCOPY ?= $(if $(strip $(RISCV_PREFIX)),$(RISCV_PREFIX)objcopy,riscv64-unknown-elf-objcopy)

CC      := $(FROST_RVY_LLVM)/bin/clang --target=riscv64-unknown-elf
OBJCOPY := $(FROST_PURECAP_OBJCOPY)
OBJDUMP := $(FROST_RVY_LLVM)/bin/llvm-objdump
SIZE    := $(FROST_RVY_LLVM)/bin/llvm-size

# Purecap only: no hybrid mode. Without F and D the compiler's soft-float
# routines come from the compiler-rt builtins built for the same ABI.
#
# FROST_PURECAP_FP=1, set by a program that uses the floating-point registers,
# adds F and D with the double-float purecap ABI. The builtins are those built
# for the same base architecture and ABI.
FROST_PURECAP_FP ?= 0
ifeq ($(FROST_PURECAP_FP),1)
FROST_PURECAP_MARCH ?= $(FROST_PURECAP_FP_ARCH)
FROST_PURECAP_MABI  ?= $(FROST_PURECAP_FP_ABI)
else ifneq ($(FROST_PURECAP_FP),0)
$(error FROST_PURECAP_FP must be 0 or 1)
endif
FROST_PURECAP_MARCH ?= $(FROST_PURECAP_ARCH)
FROST_PURECAP_MABI  ?= $(FROST_PURECAP_ABI)
FROST_PURECAP_BUILTINS ?= $(FROST_RVY_LLVM)/lib/rvy-builtins/$(firstword $(subst _, ,$(FROST_PURECAP_MARCH)))-$(FROST_PURECAP_MABI)/lib/baremetal/libclang_rt.builtins-riscv64.a

# lld does not relax capability code sequences; the loop unrolling option is a
# GCC spelling clang also accepts.
RISCV_FLAGS  = -march=$(FROST_PURECAP_MARCH) -mabi=$(FROST_PURECAP_MABI) $(FROST_CMODEL) -mno-relax \
               -Wall -Wextra \
               -nostdlib -ffreestanding \
               -static -fno-pie -fno-stack-protector \
               -fno-unwind-tables -fno-asynchronous-unwind-tables \
               -ffunction-sections -fdata-sections \
               $(OPT_LEVEL) $(UNROLL_LOOPS) -fno-strict-aliasing

# link.ld -> link_purecap.ld, beside the integer script of the same app.
LINKER_SCRIPT := $(basename $(LINKER_SCRIPT))_purecap.ld

# FROST_PURECAP_HYBRID=1 builds the program for the Zyhybrid design
# (FROST_RVY_HYBRID=1), which resets in integer pointer mode: the start-up
# code enters capability pointer mode first (crt0_purecap.S). Bare-metal
# programs only.
FROST_PURECAP_HYBRID ?= 0
ifeq ($(FROST_PURECAP_HYBRID),1)
FROST_PURECAP_MARCH := $(FROST_PURECAP_MARCH)_zyhybrid
RISCV_FLAGS += -DFROST_PURECAP_HYBRID
else ifneq ($(FROST_PURECAP_HYBRID),0)
$(error FROST_PURECAP_HYBRID must be 0 or 1)
endif

# FROST_PURECAP_APP=1 builds the program as an application for U-Boot's "go"
# instead: linked for DDR at U-Boot's load address, entered in S-mode, and
# returning to U-Boot. sw.bin is the image to load at 0x84000000.
FROST_PURECAP_APP ?= 0
ifeq ($(FROST_PURECAP_APP),1)
LINKER_SCRIPT := ../../common/link_app_purecap.ld
RISCV_FLAGS += -DFROST_PURECAP_APP
# Not a low-BRAM image: no instruction-memory initialisation files.
GENERATE_IMEM_INIT := 0
else ifneq ($(FROST_PURECAP_APP),0)
$(error FROST_PURECAP_APP must be 0 or 1)
endif
ifeq ($(FROST_PURECAP_APP)$(FROST_PURECAP_HYBRID),11)
$(error FROST_PURECAP_HYBRID=1 supports bare-metal programs only, not FROST_PURECAP_APP=1)
endif
# Every purecap script includes the shared sections, so the ELF (sw.elf,
# named by common.mk after this file is read) depends on them too. The first
# rule of a makefile would otherwise become the default goal.
.DEFAULT_GOAL := all
sw.elf: ../../common/link_purecap_sections.ld
ifneq ($(MEM_CONFIG),bram)
$(error FROST_PURECAP=1 supports MEM_CONFIG=bram only)
endif

ASSEMBLY_STARTUP_FILE := ../../common/crt0_purecap.S
# Capability relocation and the root capability the device accessors use.
EXTRA_ASM_SRC += ../../lib/src/purecap.c
# The builtins take the place of the GNU compiler's support library.
EXTRA_LDFLAGS := $(filter-out -lgcc,$(EXTRA_LDFLAGS))
# The relro segment is kept: lld makes the capabilities to objects in it
# read-only. It covers .data.rel.ro and the capability table only, which
# link_purecap_sections.ld keeps out of .data. Nothing here protects memory by
# page.
LDFLAGS += -fuse-ld=lld -Wl,--build-id=none $(FROST_PURECAP_BUILTINS)
