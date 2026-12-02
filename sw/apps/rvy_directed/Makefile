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

# Builds one RVY directed program for FROST.
#
# Usage: make TEST=tests/purecap/yhi.S PROFILE=purecap FROST_RVY_LLVM=<prefix>
#
# A cocotb lane (tests/test_run_cocotb.py, rvy_directed_<program>) names its
# program and profile in the environment as RVY_DIRECTED_TEST and
# RVY_DIRECTED_PROFILE, which stand for TEST and PROFILE. FROST_RVY_LLVM
# names the RVY LLVM's install prefix.
#
#   PROFILE = rvy0     no RVY: plain RV64 (tests/csr only)
#             purecap  RVY, capability pointer mode only
#             hybrid   RVY with Zyhybrid (reset in integer pointer mode)
#             hybridcap  a tests/purecap program on the hybrid build, entered
#                      through a switch to capability pointer mode
#
# Each program is one assembly source with its own _start (rvy_test.h); no C
# runtime. All three profiles are assembled by the RVY LLVM, which is also an
# ordinary RV64 assembler; the images are made by GNU objcopy as in
# purecap.mk. Outputs go to build/<profile>/<program>/ under the names every
# FROST application has (sw.elf, sw.mem, sw64.mem, sw_ddr.mem, sw.bin,
# sw.txt, sw.S), and the last program built is also copied to this directory,
# where a lane looks for an application's images.
# tests/MANIFEST lists every program with the profiles it runs on;
# expected/<profile>/ holds the console of the reference run of each.

TEST    ?=
PROFILE ?= purecap
ifneq ($(strip $(RVY_DIRECTED_TEST)),)
TEST := $(RVY_DIRECTED_TEST)
endif
ifneq ($(strip $(RVY_DIRECTED_PROFILE)),)
PROFILE := $(RVY_DIRECTED_PROFILE)
endif

# The programs have one layout, in the low block RAM; a lane passes
# MEM_CONFIG, and only bram is a build of them.
ifneq ($(filter-out bram,$(MEM_CONFIG)),)
$(error the RVY directed programs have a fixed low-BRAM layout (MEM_CONFIG=$(MEM_CONFIG)))
endif

ifeq ($(strip $(FROST_RVY_LLVM)),)
ifneq ($(MAKECMDGOALS),clean)
$(error set FROST_RVY_LLVM to the RVY LLVM install prefix)
endif
endif
ifeq ($(strip $(TEST)),)
ifneq ($(MAKECMDGOALS),clean)
$(error set TEST to a source under tests/)
endif
endif

ifeq ($(PROFILE),purecap)
ARCH := rv64ymac_zicsr_zifencei_zylg
ABI  := l64pc128
PDEF := -DRVY_PROFILE_PURECAP
else ifeq ($(PROFILE),hybrid)
ARCH := rv64ymafdc_zicsr_zifencei_zylg_zyhybrid
ABI  := lp64
PDEF := -DRVY_PROFILE_HYBRID
else ifeq ($(PROFILE),hybridcap)
# A purecap program on the hybrid build: the harness switches to capability
# pointer mode and sets the Y enable bits first, then runs the purecap code.
ARCH := rv64ymac_zicsr_zifencei_zylg_zyhybrid
ABI  := l64pc128
PDEF := -DRVY_PROFILE_PURECAP -DRVY_HYBRID_ENTRY
else ifeq ($(PROFILE),rvy0)
ARCH := rv64imac_zicsr_zifencei
ABI  := lp64
PDEF := -DRVY_PROFILE_RVY0
else
$(error PROFILE must be one of: rvy0, purecap, hybrid, hybridcap (got '$(PROFILE)'))
endif

# Any GNU objcopy that reads 64-bit RISC-V ELF files: the integer toolchain's
# when RISCV_PREFIX names one, as it does in a lane.
FROST_PURECAP_OBJCOPY ?= $(if $(strip $(RISCV_PREFIX)),$(RISCV_PREFIX)objcopy,riscv64-unknown-elf-objcopy)
CC      := $(FROST_RVY_LLVM)/bin/clang --target=riscv64-unknown-elf
OBJCOPY := $(FROST_PURECAP_OBJCOPY)
OBJDUMP := $(FROST_RVY_LLVM)/bin/llvm-objdump

NAME := $(basename $(notdir $(TEST)))
OUT  := build/$(PROFILE)/$(NAME)

# No compressed instruction is emitted unless a program writes one: the
# 16-bit forms under test are given by encoding.
ASFLAGS := -march=$(ARCH) -mabi=$(ABI) -mno-relax $(PDEF) -I. -nostdlib -static \
           -ffreestanding -fno-pie
# RVY_DIRECTED_ASFLAGS adds assembler options, such as the sizes a program
# takes as assembler symbols (-Wa,-defsym,NAME=value; tests/purecap/tagrt.S
# and tagsoak.S). The options are kept in $(OUT)/asflags, so that a change
# rebuilds the program.
RVY_DIRECTED_ASFLAGS ?=
ASFLAGS += $(RVY_DIRECTED_ASFLAGS)
LDFLAGS := -nostdlib -static -fuse-ld=lld -Wl,--build-id=none -T link_rvy_directed.ld

IMAGES := sw.elf sw.mem sw64.mem sw_ddr.mem sw.bin sw.txt sw.S

all: $(addprefix $(OUT)/,$(IMAGES))
	cp $(addprefix $(OUT)/,$(IMAGES)) .

$(OUT)/asflags: FORCE
	@mkdir -p $(OUT)
	@echo '$(ASFLAGS)' | cmp -s - $@ || echo '$(ASFLAGS)' > $@

# Programs may include shared code from tests/*/*.inc.
$(OUT)/sw.elf: $(TEST) rvy_test.h $(wildcard tests/*/*.inc) link_rvy_directed.ld Makefile $(OUT)/asflags
	@mkdir -p $(OUT)
	$(CC) $(ASFLAGS) -c -o $(OUT)/test.o $(TEST)
	$(CC) $(ASFLAGS) $(LDFLAGS) -o $@ $(OUT)/test.o

$(OUT)/sw.mem: $(OUT)/sw.elf
	$(OBJCOPY) -O verilog --verilog-data-width 4 '$<' '$@'

$(OUT)/sw64.mem: $(OUT)/sw.mem ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py '$<' '$@'

# No program has an initialised DDR section: the DDR image is one zero word,
# as common.mk writes for an application without DDR data. The programs use
# DDR as zero-initialised scratch memory.
$(OUT)/sw_ddr.mem: $(OUT)/sw.elf
	printf '00000000\n' > '$@'

$(OUT)/sw.bin: $(OUT)/sw.elf
	$(OBJCOPY) -O binary '$<' '$@'

$(OUT)/sw.txt: $(OUT)/sw.bin
	xxd -e -g4 -c4 '$<' | awk '{printf "%08x\n", strtonum("0x" $$2)}' > '$@'

$(OUT)/sw.S: $(OUT)/sw.elf
	$(OBJDUMP) -d '$<' > '$@'

clean:
	$(RM) -r build $(IMAGES)

.PHONY: all clean FORCE
