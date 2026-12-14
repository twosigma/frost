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

# Builds one riscv-tests ISA test for FROST.
#
# Usage: make TEST_SRC=riscv-tests/isa/rv64ui/add.S
#
# RVTEST_CODE_BEGIN supplies _start for ENV=p; env_v/entry.S supplies it for
# ENV=v. No crt0 is needed.

TEST_SRC ?=

# Architecture - matches common.mk RISCV_FLAGS -march value (see arch.mk).
# tests/test_riscv_vector_tests.py overrides ARCH with a vector -march, sets
# EXTRA_INCLUDES to put the suite's test macros ahead of the scalar ones, and
# passes the suite's compiler options in TEST_CFLAGS (ENV=p only).
include ../../common/arch.mk
ARCH = $(FROST_XLEN_PREFIX)imafdc_zicsr_zicntr_zihpm_zifencei_zicbop_zicboz_zfa_zfhmin_zimop_zcb_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause_zawrs
ABI  = $(FROST_INT_ABI)
# RV64 medlow sign-extends lui, so it cannot address the DDR image at
# 0x8xxx_xxxx. Use medany to avoid truncated relocations.
CMODEL = -mcmodel=medany

# Tools - use same prefix as common.mk
RISCV_PREFIX ?= riscv64-linux-
CC      = $(RISCV_PREFIX)gcc
OBJCOPY = $(RISCV_PREFIX)objcopy
OBJDUMP = $(RISCV_PREFIX)objdump

# Test environment (tests/test_riscv_tests.py passes this via ENV):
#   p (default): physical environment. The test runs without a kernel, in the
#                mode its RVTEST_RV64* macro selects (U for rv64u*), using
#                FROST's riscv_test.h override for UART pass/fail.
#   v:           virtual environment (the upstream -v variants). The test
#                runs as demand-paged Sv39 user code under the env_v/
#                supervisor kernel. DDR only: the kernel's page tables and
#                the user frames live in cached DDR.
ENV ?= p

# env_v takes precedence for ENV=v. Otherwise, -I. selects FROST's
# riscv_test.h over the upstream env/p header.
ifeq ($(ENV),v)
INCLUDES = -Ienv_v -I. -Iriscv-tests/isa/macros/scalar -Iriscv-tests/env/p -Iriscv-tests/env
# ENTROPY seeds the demand pager's frame order per test.
ENV_SRC = env_v/entry.S env_v/vm.c env_v/string.c
ENV_CFLAGS = -std=gnu99 -O2 -DENTROPY=$(ENTROPY) -Wno-implicit-function-declaration
ENTROPY ?= 0x$(shell printf '%s' '$(TEST_SRC)' | cksum | cut -d' ' -f1 | xargs printf '%x')
else ifeq ($(ENV),p)
INCLUDES = $(EXTRA_INCLUDES) -I. -Iriscv-tests/isa/macros/scalar -Iriscv-tests/env/p -Iriscv-tests/env
ENV_SRC =
ENV_CFLAGS = $(TEST_CFLAGS)
else
$(error ENV must be one of: p, v (got '$(ENV)'))
endif

# tests/test_riscv_tests.py selects MEM_CONFIG:
#   bram (default): code and data in low BRAM.
#   ddr: a ROM stub jumps to code and data in cached DDR.
MEM_CONFIG ?= bram

ifeq ($(ENV),v)
ifneq ($(MEM_CONFIG),ddr)
$(error ENV=v requires MEM_CONFIG=ddr (page tables and user frames live in cached DDR))
endif
LINKER_SCRIPT = link_riscv_tests_v.ld
BOOT_STUB     = crt0_riscv_tests_ddr.S
DDR_SECTIONS  = .text .rodata .data .sdata .tohost
else ifeq ($(MEM_CONFIG),bram)
LINKER_SCRIPT = link_riscv_tests.ld
BOOT_STUB     =
DDR_SECTIONS  =
else ifeq ($(MEM_CONFIG),ddr)
LINKER_SCRIPT = link_riscv_tests_ddr.ld
BOOT_STUB     = crt0_riscv_tests_ddr.S
DDR_SECTIONS  = .text.init .text .rodata .data .sdata .tohost
# Require the pinned dirty.S trap sequence before accepting its pass ECALL.
ifeq ($(abspath $(TEST_SRC)),$(abspath riscv-tests/isa/rv64si/dirty.S))
ENV_CFLAGS   += -DFROST_CHECK_RV64SI_DIRTY
endif
else
$(error MEM_CONFIG must be one of: bram, ddr (got '$(MEM_CONFIG)'))
endif

# The pinned source treats a store page fault as an optional skip. Build
# through the adapter even for a direct TEST_SRC invocation.
ISA_SOURCE = $(TEST_SRC)
ifeq ($(abspath $(TEST_SRC)),$(abspath riscv-tests/isa/rv64ssvnapot/napot.S))
ifneq ($(MAKECMDGOALS),clean)
ifneq ($(MEM_CONFIG)/$(ENV),ddr/p)
$(error rv64ssvnapot/napot requires MEM_CONFIG=ddr ENV=p)
endif
endif
ISA_SOURCE = napot_ddr.S
endif

# OUTPUT_DIR lets independent tests share the recipes and source headers.
OUTPUT_DIR ?= .
EXECUTABLE_ELF_FILE  = $(OUTPUT_DIR)/sw.elf
VERILOG_HEX_FILE     = $(OUTPUT_DIR)/sw.mem
DWORD_HEX_FILE       = $(OUTPUT_DIR)/sw64.mem
DDR_VERILOG_HEX_FILE = $(OUTPUT_DIR)/sw_ddr.mem
RAW_BINARY_FILE      = $(OUTPUT_DIR)/sw.bin
DISASSEMBLY_FILE     = $(OUTPUT_DIR)/sw.S

# Build targets
all: images $(DISASSEMBLY_FILE)

images: $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(DDR_VERILOG_HEX_FILE)

# GCC preprocesses the .S test. DDR builds also link a ROM stub that jumps
# to _start.
$(EXECUTABLE_ELF_FILE): $(TEST_SRC) $(ISA_SOURCE) riscv_test.h $(BOOT_STUB) $(LINKER_SCRIPT) $(ENV_SRC)
ifndef TEST_SRC
	$(error TEST_SRC is not set. Usage: make TEST_SRC=riscv-tests/isa/rv64ui/add.S)
endif
	$(CC) -march=$(ARCH) -mabi=$(ABI) $(CMODEL) -nostdlib -nostartfiles -static -fno-pie -no-pie -fno-stack-protector $(ENV_CFLAGS) \
		$(INCLUDES) -T $(LINKER_SCRIPT) -o $@ $(BOOT_STUB) $(ENV_SRC) $(ISA_SOURCE)

# Low BRAM image: everything not split out to DDR (the bram config keeps the
# whole image; the ddr config keeps only the ROM boot stub).
$(VERILOG_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O verilog --verilog-data-width 4 -R .comment -R .note.gnu.build-id \
		$(foreach s,$(DDR_SECTIONS),-R $(s)) $< $@


# Dword-paired image for the 64-bit data BRAM ($readmemh rows are dwords;
# hw/rtl/README.md "Data-tier bus contract"). Every other image stays in 32-bit words.
$(DWORD_HEX_FILE): $(VERILOG_HEX_FILE) ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py '$<' '$@'

# DDR image, region-relative addresses (the behavioral DDR rebases at
# 0x8000_0000). With no DDR sections (bram config) emit an empty image so the
# harness symlink and the sim's $readmemh both still find a file.
$(DDR_VERILOG_HEX_FILE): $(EXECUTABLE_ELF_FILE)
ifeq ($(strip $(DDR_SECTIONS)),)
	: > $@
else
	$(OBJCOPY) -O verilog --verilog-data-width 4 \
		$(foreach s,$(DDR_SECTIONS),-j $(s)) \
		--change-addresses -0x80000000 $< $@
endif

$(RAW_BINARY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O binary -R .comment -R .note.gnu.build-id $< $@

$(DISASSEMBLY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJDUMP) -d $< > $@

clean:
	rm -f $(EXECUTABLE_ELF_FILE) $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(DDR_VERILOG_HEX_FILE) \
		$(RAW_BINARY_FILE) $(DISASSEMBLY_FILE)

.PHONY: all images clean
