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

# Builds one riscv-arch-test test case and emits its memory images.
#
# Usage: make TEST_SRC=riscv-arch-test/riscv-test-suite/rv64i_m/I/src/addw-01.S
#
# Uses gcc (not as) because .S test files use #include preprocessor directives.
# Uses the integer (soft-float) ABI since tests manage FP registers directly.

TEST_SRC ?=

# arch.mk supplies the RV64 architecture and ABI settings.
include ../../common/arch.mk
# This base ISA fixes the code layout used by the signature references.
# Tests append their required extensions below; NO_COMPRESS_TESTS removes C.
# XLEN_DEFINE feeds the framework's arch_test.h/model_test.h register-width
# macros and must track the march.
ARCH        = $(FROST_XLEN_PREFIX)imafdc_zicsr_zicntr_zihpm_zifencei_zicbop_zicboz_zfa_zfh_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zbkx_zihintpause_zawrs
XLEN_DEFINE = -DXLEN=64
# lp64 needs PC-relative addressing for the DDR-resident test body: medlow's
# absolute lui cannot form 0x8xxx_xxxx addresses at XLEN=64 (sign-extension), so
# the ddr/icache links fail with relocation truncation. Matches the Spike
# reference build in generate_references.py.
CMODEL      = -mcmodel=medany
ABI  = $(FROST_INT_ABI)

# arch_test.h resumes at (mepc & ~3) + 8, requiring a 4-byte test op
# plus two c.nops. Compressing the op makes it resume mid-instruction and
# makes signatures depend on the link map. Keep NO_COMPRESS_TESTS equal to
# generate_references.py.
NO_COMPRESS_TESTS = misalign-ld-01 misalign-lw-01 misalign-sw-01 misalign-sd-01
TEST_NAME = $(basename $(notdir $(TEST_SRC)))
ifneq ($(filter $(TEST_NAME),$(NO_COMPRESS_TESTS)),)
ARCH := $(subst imafdc,imafd,$(ARCH))
endif
# Zcb, Zimop and Zcmop tests add those extensions; the other tests keep their
# code layout. Keep equal to ZC_MOP_TEST_PREFIXES in generate_references.py.
ZC_MOP_TESTS = clbu% clh% cmul% cnot% csb% csext% csh% czext% mop.% c.mop.%
ifneq ($(filter $(ZC_MOP_TESTS),$(TEST_NAME)),)
ARCH := $(ARCH)_zcb_zimop_zcmop
endif

# Same toolchain prefix as common.mk.
RISCV_PREFIX ?= riscv64-linux-
CC      = $(RISCV_PREFIX)gcc
OBJCOPY = $(RISCV_PREFIX)objcopy
OBJDUMP = $(RISCV_PREFIX)objdump

# Include paths: model_test.h is in this directory, arch_test.h is in env/
INCLUDES = -I. -Iriscv-arch-test/riscv-test-suite/env

# tests/test_arch_compliance.py selects this with --mem-config
# (FROST_ARCH_MEM_CONFIG under pytest).
#   ddr:    code, data, and signature in cached DDR (default).
#   icache: code in DDR; data and signature in low BRAM.
#   bram:   code, data, and signature in low BRAM. The platform's Normal
#           read caches and narrow write-through stores serve this region.
MEM_CONFIG ?= ddr

# Each config picks a linker script, a boot stub, and the set of sections
# split out of the low BRAM image into the DDR image (sw_ddr.mem). The bram
# config keeps everything in BRAM, so its DDR section list is empty.
ifeq ($(MEM_CONFIG),bram)
LINKER_SCRIPT = link_arch_test_bram.ld
CRT0          = crt0_arch_test_bram.S
DDR_SECTIONS  =
else ifeq ($(MEM_CONFIG),icache)
LINKER_SCRIPT = link_arch_test_icache.ld
CRT0          = crt0_arch_test.S
DDR_SECTIONS  = .text .rodata
else ifeq ($(MEM_CONFIG),ddr)
LINKER_SCRIPT = link_arch_test.ld
CRT0          = crt0_arch_test.S
DDR_SECTIONS  = .text .rodata .data .sdata
else
$(error MEM_CONFIG must be one of: bram, icache, ddr (got '$(MEM_CONFIG)'))
endif

# Output file names match common.mk.
EXECUTABLE_ELF_FILE  = sw.elf
VERILOG_HEX_FILE     = sw.mem
DWORD_HEX_FILE       = sw64.mem
DDR_VERILOG_HEX_FILE = sw_ddr.mem
RAW_BINARY_FILE      = sw.bin
DISASSEMBLY_FILE     = sw.S

all: $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(DDR_VERILOG_HEX_FILE) $(DISASSEMBLY_FILE)

# Compile defines the test declares in its RVTEST_CASE strings (riscof's
# `def NAME=True` clauses): TEST_CASE_1 gates the body, and tests that need
# the framework trap handler add rvtest_mtrap_routine. The SoC checks
# alignment even with mtvec at zero. The memory region and hardware
# misalignment support determine whether an access completes or traps.
# Lazily expanded so clean works without TEST_SRC.
TEST_DEFINES = $(shell grep -ohE 'def +[A-Za-z_0-9]+ *= *True' $(TEST_SRC) \
	| sed -E 's/def +([A-Za-z_0-9]+) *= *True/-D\1=True/' | sort -u)

# Only the counted DDR shards request the vector startup and a width-specific
# ISA. The runner supplies the base vector ARCH for both local and CI tests.
ifneq ($(ZVK_VLEN),)
override ARCH := $(ARCH)_zvl$(ZVK_VLEN)b
TEST_DEFINES += -DFROST_COUNT_ZVK
endif

# Use the same local copy as Spike for malformed F/D constants and for
# register conflicts in the counted Zvk inputs. Keep the pinned suite intact.
REPAIRED_SRC = test_src_repaired.S

$(REPAIRED_SRC): $(TEST_SRC) repair_constants.py
ifndef TEST_SRC
	$(error TEST_SRC is not set. Usage: make TEST_SRC=riscv-arch-test/riscv-test-suite/rv64i_m/I/src/addw-01.S)
endif
	python3 repair_constants.py $(TEST_SRC) $@ $(if $(ZVK_VLEN),--zvk)

# Compile and link .S test file + startup stub via gcc (handles #include)
$(EXECUTABLE_ELF_FILE): $(REPAIRED_SRC) $(CRT0) model_test.h $(LINKER_SCRIPT)
	$(CC) -march=$(ARCH) -mabi=$(ABI) $(CMODEL) -nostdlib -nostartfiles -static -fno-pie -no-pie -fno-stack-protector \
		$(XLEN_DEFINE) -DFLEN=64 $(TEST_DEFINES) \
		$(INCLUDES) -T $(LINKER_SCRIPT) -o $@ $(CRT0) $(REPAIRED_SRC)

# Low BRAM image: everything that is not split out to DDR. With an empty
# DDR_SECTIONS (bram config) this keeps the full image in BRAM.
$(VERILOG_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O verilog --verilog-data-width 4 -R .comment -R .note.gnu.build-id \
		$(foreach s,$(DDR_SECTIONS),-R $(s)) $< $@


# Dword-paired image for the 64-bit data BRAM ($readmemh rows are dwords;
# hw/rtl/README.md "Data-tier bus contract"). Every other image stays in
# 32-bit words.
$(DWORD_HEX_FILE): $(VERILOG_HEX_FILE) ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py '$<' '$@'

# DDR image with region-relative addresses (file offset 0 is the cached
# region base, 0x8000_0000), which the behavioral DDR model loads directly.
# With no DDR sections (bram config) emit an empty image so the harness
# symlink and the probed $readmemh both still work.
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
		$(RAW_BINARY_FILE) $(DISASSEMBLY_FILE) $(REPAIRED_SRC)

.PHONY: all clean
