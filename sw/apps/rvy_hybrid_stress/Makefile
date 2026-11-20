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

# Builds the hybrid stress program (stress.S) for FROST.
#
# Usage: make PROFILE=hybrid SEED=<n> ITERS=<n> FROST_RVY_LLVM=<prefix>
#
#   PROFILE = hybrid     RVY with Zyhybrid: the whole program
#             hybridcap  the capability-mode subset on the hybrid build
#             purecap    the capability-mode subset on the purecap build
#   SEED, ITERS          seed (0 picks a fixed one) and iteration count
#   IRQ_MIN, IRQ_MASK    timer delay in ticks of the time CSR: MIN + (random & MASK)
#   STORM_MIN, STORM_MASK  the same during the interrupt-storm op; MIN must exceed
#                        the handler's length after it re-arms the timer
#   BREAK=1              a deliberately wrong expectation (must fail)
#
# The harness (rvy_test.h) and the linker script are the directed suite's.
# Outputs go to build/<profile>-s<seed>-n<iters>[-break]/ under the names every
# FROST application has (sw.elf, sw.mem, sw64.mem, sw_ddr.mem, sw.bin, sw.txt,
# sw.S).

PROFILE    ?= hybrid
SEED       ?= 1
ITERS      ?= 20
IRQ_MIN    ?= 200
IRQ_MASK   ?= 511
STORM_MIN  ?= 40
STORM_MASK ?= 63
BREAK      ?= 0

ifeq ($(strip $(FROST_RVY_LLVM)),)
ifneq ($(MAKECMDGOALS),clean)
$(error set FROST_RVY_LLVM to the RVY LLVM install prefix)
endif
endif

ifeq ($(PROFILE),hybrid)
ARCH := rv64ymafdc_zicsr_zifencei_zylg_zyhybrid
ABI  := lp64
PDEF := -DRVY_PROFILE_HYBRID
else ifeq ($(PROFILE),hybridcap)
ARCH := rv64ymac_zicsr_zifencei_zylg_zyhybrid
ABI  := l64pc128
PDEF := -DRVY_PROFILE_PURECAP -DRVY_HYBRID_ENTRY
else ifeq ($(PROFILE),purecap)
ARCH := rv64ymac_zicsr_zifencei_zylg
ABI  := l64pc128
PDEF := -DRVY_PROFILE_PURECAP
else
$(error PROFILE must be one of: hybrid, hybridcap, purecap (got '$(PROFILE)'))
endif

FROST_PURECAP_OBJCOPY ?= riscv64-unknown-elf-objcopy
CC      := $(FROST_RVY_LLVM)/bin/clang --target=riscv64-unknown-elf
OBJCOPY := $(FROST_PURECAP_OBJCOPY)
OBJDUMP := $(FROST_RVY_LLVM)/bin/llvm-objdump
DIRECTED ?= ../rvy_directed
COMMON   ?= ../../common

SUFFIX := $(if $(filter 1,$(BREAK)),-break,)
OUT    ?= build/$(PROFILE)-s$(SEED)-n$(ITERS)$(SUFFIX)

DEFS := -DSTRESS_SEED=$(SEED) -DSTRESS_ITERS=$(ITERS) -DIRQ_MIN=$(IRQ_MIN) \
        -DIRQ_MASK=$(IRQ_MASK) -DSTORM_MIN=$(STORM_MIN) -DSTORM_MASK=$(STORM_MASK) \
        -DSTRESS_BREAK=$(BREAK)
ASFLAGS := -march=$(ARCH) -mabi=$(ABI) -mno-relax $(PDEF) $(DEFS) -I$(DIRECTED) \
           -nostdlib -static -ffreestanding -fno-pie
LDFLAGS := -nostdlib -static -fuse-ld=lld -Wl,--build-id=none -T $(DIRECTED)/link_rvy_directed.ld

all: $(OUT)/sw.elf $(OUT)/sw.mem $(OUT)/sw64.mem $(OUT)/sw_ddr.mem $(OUT)/sw.bin \
     $(OUT)/sw.txt $(OUT)/sw.S

$(OUT)/sw.elf: stress.S $(DIRECTED)/rvy_test.h $(DIRECTED)/link_rvy_directed.ld Makefile
	@mkdir -p $(OUT)
	$(CC) $(ASFLAGS) -c -o $(OUT)/stress.o stress.S
	$(CC) $(ASFLAGS) $(LDFLAGS) -o $@ $(OUT)/stress.o

$(OUT)/sw.mem: $(OUT)/sw.elf
	$(OBJCOPY) -O verilog --verilog-data-width 4 '$<' '$@'

$(OUT)/sw64.mem: $(OUT)/sw.mem $(COMMON)/make_dword_mem.py
	python3 $(COMMON)/make_dword_mem.py '$<' '$@'

# No initialised DDR section: the DDR image is one zero word.
$(OUT)/sw_ddr.mem: $(OUT)/sw.elf
	printf '00000000\n' > '$@'

$(OUT)/sw.bin: $(OUT)/sw.elf
	$(OBJCOPY) -O binary '$<' '$@'

$(OUT)/sw.txt: $(OUT)/sw.bin
	xxd -e -g4 -c4 '$<' | awk '{printf "%08x\n", strtonum("0x" $$2)}' > '$@'

$(OUT)/sw.S: $(OUT)/sw.elf
	$(OBJDUMP) -d '$<' > '$@'

clean:
	$(RM) -r build

.PHONY: all clean
