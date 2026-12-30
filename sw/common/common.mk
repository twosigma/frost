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

# Shared FROST bare-metal toolchain and build rules.

# Overridable RISC-V toolchain prefix.
RISCV_PREFIX ?= riscv64-linux-

# Toolchain executables
CC      := $(RISCV_PREFIX)gcc      # C compiler
OBJCOPY := $(RISCV_PREFIX)objcopy  # Binary format converter
OBJDUMP := $(RISCV_PREFIX)objdump  # Disassembler
SIZE    := $(RISCV_PREFIX)size     # Size analyzer

# CPU clock used by software timing calculations; board flows override it.
FPGA_CPU_CLK_FREQ ?= 322265625  # X3 CPU clock

# Compiler identification for build reports. Keep a nonempty default: the -D
# overrides core_portme.h's __VERSION__ fallback even when the value is empty.
COMPILER_VERSION ?= $(shell $(CC) --version 2>/dev/null | head -1)

# Apps may override optimization before including common.mk (isa_test uses -O2).
OPT_LEVEL ?= -O3

# Apps may clear this; isa_test does.
UNROLL_LOOPS ?= -funroll-loops

# Source-debug profile. Final flags also follow APP_TUNE_FLAGS so app or caller
# tuning cannot silently remove DWARF or re-enable optimized/unrolled code.
FROST_DEBUG ?= 0
# Instruction tests that explicitly clobber s0 may opt out of frame pointers.
FROST_DEBUG_FRAME_POINTER ?= 1
override FROST_DEBUG_FLAGS :=
ifeq ($(FROST_DEBUG),1)
override OPT_LEVEL := -Og
override UNROLL_LOOPS :=
override FROST_DEBUG_FLAGS := -Og -g3 -fno-unroll-loops -fno-unroll-all-loops
ifeq ($(FROST_DEBUG_FRAME_POINTER),1)
override FROST_DEBUG_FLAGS += -fno-omit-frame-pointer
else ifeq ($(FROST_DEBUG_FRAME_POINTER),0)
override FROST_DEBUG_FLAGS += -fomit-frame-pointer
else
$(error FROST_DEBUG_FRAME_POINTER must be 0 or 1)
endif
else ifneq ($(FROST_DEBUG),0)
$(error FROST_DEBUG must be 0 or 1)
endif

# Architecture strings come from arch.mk
include $(dir $(lastword $(MAKEFILE_LIST)))arch.mk

# Apps may override the default LP64D ABI.
MABI ?= $(FROST_FP_ABI)

# Compilation flags

# Extensions appended to $(FROST_XLEN_PREFIX) for -march. Explicit B subsets
# support older toolchains. Apps may narrow this before including common.mk.
FROST_MARCH_EXTENSIONS ?= imafdc_zicsr_zicntr_zihpm_zifencei_zicbop_zicboz_zfa_zfh_zimop_zcb_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause_zawrs

# Bare-metal builds omit libc/start files and runtime unwind metadata (the debug
# profile still emits DWARF for GDB). Explicit static/non-PIE linking and
# disabled stack protection also permit Linux-targeted GCC: FROST's startup
# supplies neither a dynamic loader nor a stack-check runtime. Per-function and
# per-data sections allow --gc-sections. -fno-strict-aliasing guards
# type-punned pointer casts in app code; mmio.h's accessors carry may_alias and
# do not need it.
# LP64 defaults to medany because medlow cannot form positive 0x8xxx_xxxx DDR
# addresses. Apps at the rounded +2 GiB relocation boundary may override this
# with the large model (ddr_smc_test's debug profile). riscv_tests, arch_test,
# and Spike references otherwise use the same default model.
FROST_CMODEL = -mcmodel=medany

# Per-app overrides follow ordinary defaults; use EXTRA_CFLAGS for additive
# flags. FROST_DEBUG's final flags take precedence over these overrides.
APP_TUNE_FLAGS ?=

RISCV_FLAGS  = -march=$(FROST_XLEN_PREFIX)$(FROST_MARCH_EXTENSIONS) -mabi=$(MABI) $(FROST_CMODEL) -Wall -Wextra \
               -nostdlib -nostartfiles -ffreestanding \
               -static -fno-pie -no-pie -fno-stack-protector \
               -fno-unwind-tables -fno-asynchronous-unwind-tables \
               -ffunction-sections -fdata-sections \
               $(OPT_LEVEL) $(UNROLL_LOOPS) -fno-strict-aliasing

# Select the linker and image split:
#   bram (default): whole program in low BRAM; only opt-in .ddr_* sections in DDR.
#   ddr:            whole program relocated to the cached DDR region behind a ROM
#                   boot stub (exercises the L1I fetch path + D-side cached tier);
#                   a program built with the vector extension also has its stack
#                   there (see below).
ifeq ($(BRAM_ONLY),1)
ifeq ($(origin MEM_CONFIG),command line)
ifneq ($(MEM_CONFIG),bram)
$(error $(notdir $(CURDIR)) requires MEM_CONFIG=bram)
endif
endif
MEM_CONFIG := bram
endif
MEM_CONFIG ?= bram

ifneq ($(MEM_CONFIG),bram)
ifneq ($(MEM_CONFIG),ddr)
$(error MEM_CONFIG must be one of: bram, ddr (got '$(MEM_CONFIG)'))
endif
endif

ifeq ($(MEM_CONFIG),ddr)
# FreeRTOS and other apps may override the linker before this include.
LINKER_SCRIPT ?= ../../common/link_ddr.ld
DDR_BOOT_STUB := ../../common/crt0_ddr_boot.S
# Split all loadable sections into DDR; low BRAM contains only the boot stub.
DDR_SPLIT_SECTIONS := .text .rodata .data .sdata .ddr_text .ddr_rodata .ddr_data \
                      .cache_profile_text .cache_profile_rodata
else
# Apps may override the linker script before including this file.
LINKER_SCRIPT ?= ../../common/link.ld
DDR_BOOT_STUB :=
# Only opt-in cached sections go to the DDR image.
DDR_SPLIT_SECTIONS := .ddr_text .ddr_rodata .ddr_data
endif

# Linker flags: $(RISCV_FLAGS) plus the linker script and --gc-sections.
EXTRA_LDFLAGS ?=
FROST_DDR_USABLE_LOG2_BYTES ?= 30
ifneq ($(words $(FROST_DDR_USABLE_LOG2_BYTES)),1)
$(error select one FROST_DDR_USABLE_LOG2_BYTES value)
endif
ifeq ($(filter 30 31 32 33 34 35 36 37,$(FROST_DDR_USABLE_LOG2_BYTES)),)
$(error FROST_DDR_USABLE_LOG2_BYTES must be 30..37)
endif
FROST_DDR_USABLE_BYTES := $(shell printf '0x%x' $$((1 << $(FROST_DDR_USABLE_LOG2_BYTES))))
# A link window of the whole DDR bank of an RVY design ends below the design's
# capability tag table (ddr_layout.mk). A smaller window, such as the default
# one on a 2 GiB bank, lies below it already.
ifeq ($(FROST_TAG_TABLE)-$(or $(strip $(FROST_DDR_CAPACITY_LOG2_BYTES)),$(FROST_DDR_USABLE_LOG2_BYTES)),1-$(FROST_DDR_USABLE_LOG2_BYTES))
FROST_DDR_USABLE_BYTES := $(shell printf '0x%x' $$(( $(call frost_ddr_data_bytes,$(FROST_DDR_USABLE_BYTES)) )))
endif
ifneq ($(strip $(FROST_SIM_DDR_BYTES)),)
# compile_app.py supplies a validated model size independent of the PMA aperture.
FROST_DDR_USABLE_BYTES := $(shell printf '0x%x' $$(( $(FROST_SIM_DDR_BYTES) < $(FROST_DDR_USABLE_BYTES) ? $(FROST_SIM_DDR_BYTES) : $(FROST_DDR_USABLE_BYTES) )))
endif
LDFLAGS  += $(RISCV_FLAGS) -T $(LINKER_SCRIPT) -Wl,--gc-sections \
            -Wl,--defsym=__frost_ddr_usable_bytes=$(FROST_DDR_USABLE_BYTES) $(EXTRA_LDFLAGS)

# In the DDR tier, a program built with the vector extension keeps its stack in
# cached DDR so compiler-generated vector accesses to stack objects use the
# cached vector memory unit and hardware misaligned support:
# __frost_ddr_stack_bytes (a multiple of 16) makes link_ddr.ld reserve that
# much between the program and the heap. The extension shows as a v among the
# single-letter extensions before the first underscore, or as a Zve subset.
# Programs built without it keep the stack in low BRAM.
FROST_MARCH_PARTS := $(subst _, ,$(FROST_MARCH_EXTENSIONS))
FROST_MARCH_VECTOR := $(if $(or $(findstring v,$(firstword $(FROST_MARCH_PARTS))),$(filter zve%,$(FROST_MARCH_PARTS))),1,0)
FROST_DDR_STACK_BYTES ?= 0x100000
ifeq ($(MEM_CONFIG)$(FROST_MARCH_VECTOR),ddr1)
LDFLAGS  += -Wl,--defsym=__frost_ddr_stack_bytes=$(FROST_DDR_STACK_BYTES)
endif

# C flags and include paths.
CFLAGS = $(RISCV_FLAGS)
# addprefix emits no bare -I when INCLUDE_DIR is empty; a bare -I would consume
# the following -D.
CFLAGS += -I../../lib/include -I. $(addprefix -I,$(strip $(INCLUDE_DIR)))
CFLAGS += '-DCOMPILER_VERSION="$(COMPILER_VERSION)"' \
          '-DCOMPILER_FLAGS="$(strip $(RISCV_FLAGS) $(APP_TUNE_FLAGS) $(FROST_DEBUG_FLAGS))"' \
          '-DFPGA_CPU_CLK_FREQ=$(FPGA_CPU_CLK_FREQ)' \
          $(EXTRA_CFLAGS)

# Board builds set the physical aperture independently of app-specific flags.
ifneq ($(strip $(FROST_DDR_CAPACITY_LOG2_BYTES)),)
ifneq ($(words $(FROST_DDR_CAPACITY_LOG2_BYTES)),1)
$(error select one FROST_DDR_CAPACITY_LOG2_BYTES value)
endif
ifeq ($(filter 30 31 32 33 34 35 36 37,$(FROST_DDR_CAPACITY_LOG2_BYTES)),)
$(error FROST_DDR_CAPACITY_LOG2_BYTES must be 30..37)
endif
ifneq ($(shell test $(FROST_DDR_USABLE_LOG2_BYTES) -le $(FROST_DDR_CAPACITY_LOG2_BYTES) || echo overflow),)
$(error usable DDR exceeds FROST_DDR_CAPACITY_LOG2_BYTES)
endif
DDR_CAPACITY_CFLAG := -DFROST_DDR_CAPACITY_LOG2_BYTES=$(FROST_DDR_CAPACITY_LOG2_BYTES)
DDR_CAPACITY_EXTRA_CFLAGS := $(filter -DFROST_DDR_CAPACITY_LOG2_BYTES=%,$(EXTRA_CFLAGS))
ifneq ($(filter-out $(DDR_CAPACITY_CFLAG),$(DDR_CAPACITY_EXTRA_CFLAGS)),)
$(error EXTRA_CFLAGS conflicts with FROST_DDR_CAPACITY_LOG2_BYTES)
endif
ifeq ($(DDR_CAPACITY_EXTRA_CFLAGS),)
CFLAGS += $(DDR_CAPACITY_CFLAG)
endif
endif

# L2 capacity of the build under test, for programs that alias L2 sets
# (cache_evict.h). Unset keeps the 2 MiB default.
ifneq ($(strip $(FROST_L2_CACHE_BYTES)),)
CFLAGS += -DFROST_L2_CACHE_BYTES=$(FROST_L2_CACHE_BYTES)u
endif

# Assembly startup code (initializes stack, zeroes BSS, calls main)
ASSEMBLY_STARTUP_FILE := ../../common/crt0.S

# App Makefiles may add assembly sources here before including common.mk.
EXTRA_ASM_SRC ?=

# Optional RVY purecap build with the RVY LLVM; the default is the integer
# build above.
FROST_PURECAP ?= 0
ifeq ($(FROST_PURECAP),1)
include $(dir $(lastword $(MAKEFILE_LIST)))purecap.mk
else ifneq ($(FROST_PURECAP),0)
$(error FROST_PURECAP must be 0 or 1)
endif

# Output file names
EXECUTABLE_ELF_FILE     := sw.elf  # ELF executable; DWARF with FROST_DEBUG=1
VERILOG_HEX_FILE        := sw.mem  # Verilog hex format for $readmemh
DWORD_HEX_FILE          := sw64.mem  # Dword-paired copy for the 64-bit data BRAM
RAW_BINARY_FILE         := sw.bin  # Raw binary (no ELF headers)
VIVADO_BRAM_FILE        := sw.txt  # BRAM initialization format for Vivado
DDR_HEX_FILE            := sw_ddr.mem  # Cached-region (DDR) image, region-relative
DDR_TXT_FILE            := sw_ddr.txt  # DDR image for the JTAG loader (dense words)
DDR_BINARY_FILE         := sw_ddr.bin
DISASSEMBLY_FILE        := sw.S    # Human-readable disassembly
IMEM_EVEN_COLD_INIT_FILE := sw_imem_even_cold.mem
IMEM_ODD_COLD_INIT_FILE  := sw_imem_odd_cold.mem
IMEM_EVEN_FRONTEND_HOT_INIT_FILE := sw_imem_even_frontend_hot.mem
IMEM_ODD_FRONTEND_HOT_INIT_FILE  := sw_imem_odd_frontend_hot.mem
IMEM_EVEN_SIDEBAND_FILE := sw_imem_even_sideband.mem
IMEM_ODD_SIDEBAND_FILE  := sw_imem_odd_sideband.mem
IMEM_EVEN_COMPRESSED_FILE := sw_imem_even_compressed.mem
IMEM_ODD_COMPRESSED_FILE  := sw_imem_odd_compressed.mem
# One scalar LUTRAM overlay image per sideband predicate and parity bank
# (generate_imem_predecode_init.py SCALAR_REPLICA_BITS).
IMEM_EVEN_IS_COMPRESSED_LO_FILE := sw_imem_even_is_compressed_lo.mem
IMEM_ODD_IS_COMPRESSED_LO_FILE := sw_imem_odd_is_compressed_lo.mem
IMEM_EVEN_IS_COMPRESSED_HI_FILE := sw_imem_even_is_compressed_hi.mem
IMEM_ODD_IS_COMPRESSED_HI_FILE := sw_imem_odd_is_compressed_hi.mem
IMEM_EVEN_EVEN_LOCAL_PAIR_VALID_FILE := sw_imem_even_even_local_pair_valid.mem
IMEM_ODD_EVEN_LOCAL_PAIR_VALID_FILE := sw_imem_odd_even_local_pair_valid.mem
IMEM_EVEN_PAIRABLE_NATIVE_LO_FILE := sw_imem_even_pairable_native_lo.mem
IMEM_ODD_PAIRABLE_NATIVE_LO_FILE := sw_imem_odd_pairable_native_lo.mem
IMEM_EVEN_PAIRABLE_COMPRESSED_HI_FILE := sw_imem_even_pairable_compressed_hi.mem
IMEM_ODD_PAIRABLE_COMPRESSED_HI_FILE := sw_imem_odd_pairable_compressed_hi.mem
IMEM_EVEN_PAIRABLE_NATIVE_HI_FILE := sw_imem_even_pairable_native_hi.mem
IMEM_ODD_PAIRABLE_NATIVE_HI_FILE := sw_imem_odd_pairable_native_hi.mem
IMEM_EVEN_SLOT2_START_VALID_LO_FILE := sw_imem_even_slot2_start_valid_lo.mem
IMEM_ODD_SLOT2_START_VALID_LO_FILE := sw_imem_odd_slot2_start_valid_lo.mem
IMEM_SCALAR_INIT_FILES := \
	$(IMEM_EVEN_IS_COMPRESSED_LO_FILE) $(IMEM_ODD_IS_COMPRESSED_LO_FILE) \
	$(IMEM_EVEN_IS_COMPRESSED_HI_FILE) $(IMEM_ODD_IS_COMPRESSED_HI_FILE) \
	$(IMEM_EVEN_EVEN_LOCAL_PAIR_VALID_FILE) $(IMEM_ODD_EVEN_LOCAL_PAIR_VALID_FILE) \
	$(IMEM_EVEN_PAIRABLE_NATIVE_LO_FILE) $(IMEM_ODD_PAIRABLE_NATIVE_LO_FILE) \
	$(IMEM_EVEN_PAIRABLE_COMPRESSED_HI_FILE) $(IMEM_ODD_PAIRABLE_COMPRESSED_HI_FILE) \
	$(IMEM_EVEN_PAIRABLE_NATIVE_HI_FILE) $(IMEM_ODD_PAIRABLE_NATIVE_HI_FILE) \
	$(IMEM_EVEN_SLOT2_START_VALID_LO_FILE) $(IMEM_ODD_SLOT2_START_VALID_LO_FILE)
IMEM_INIT_SCRIPT        := ../../common/generate_imem_predecode_init.py
# The predecode images follow the design they initialise: an RVY design
# expands 16-bit instructions in RV64Y capability mode, any other in RV64C.
# FROST_RVY=1, which fpga/build/build.py exports for an RVY bitstream, selects
# the RV64Y images; this is the one place the generator is told. Such images
# are of purecap code only, but for a Zyhybrid design (FROST_RVY_HYBRID=1 as
# well, build.py --rvy-hybrid): its instruction memory also holds RV64Y
# fields, which it expands again in Integer Pointer Mode, the mode it leaves
# reset in, so it takes integer code with these images. They also mark its
# mode switch as an instruction that does not pair (--rvy-hybrid).
IMEM_INIT_RVY_FLAG :=
ifeq ($(FROST_RVY),1)
ifneq ($(FROST_PURECAP),1)
ifneq ($(FROST_RVY_HYBRID),1)
$(error FROST_RVY=1 writes the memory images of an RVY design, which runs purecap code only: set FROST_PURECAP=1)
endif
endif
IMEM_INIT_RVY_FLAG := --rvy
endif
ifeq ($(FROST_RVY)-$(FROST_RVY_HYBRID),1-1)
IMEM_INIT_RVY_FLAG += --rvy-hybrid
endif
# FROST_RVY_DESIGN tells an integer program that it runs on an RVY design, where
# some CSR fields differ and cbo.inval always executes as cbo.flush.
ifeq ($(FROST_RVY),1)
CFLAGS += -DFROST_RVY_DESIGN=1
endif
# An RVY design's capability tag table takes the top of DDR, where an access
# faults (ddr_layout.mk). A program that reaches for the end of memory, past its
# link window too, finds the table's size through these.
ifeq ($(FROST_TAG_TABLE),1)
CFLAGS += -DFROST_RVY_TAG_TABLE=1 -DFROST_TAG_GRANULE_BYTES=$(FROST_TAG_GRANULE_BYTES)
endif
# Build bookkeeping. The .bin and .o suffixes match .gitignore patterns, so
# these files stay out of git status.
BUILD_CONFIG_FILE       := .frost-build-config.bin
DEPENDENCY_FILE         := .frost-deps.o
GENERATE_IMEM_INIT ?= 0
IMEM_INIT_TARGETS :=
ifeq ($(GENERATE_IMEM_INIT),1)
IMEM_INIT_TARGETS := $(IMEM_EVEN_COLD_INIT_FILE) $(IMEM_ODD_COLD_INIT_FILE) \
                     $(IMEM_EVEN_FRONTEND_HOT_INIT_FILE) \
                     $(IMEM_ODD_FRONTEND_HOT_INIT_FILE) \
                     $(IMEM_EVEN_SIDEBAND_FILE) $(IMEM_ODD_SIDEBAND_FILE) \
                     $(IMEM_EVEN_COMPRESSED_FILE) $(IMEM_ODD_COMPRESSED_FILE) \
                     $(IMEM_SCALAR_INIT_FILES)
endif

# Rewrite the build-config stamp only when this string changes. Its mtime
# triggers a rebuild, including when returning to a previous configuration.
EFFECTIVE_BUILD_CONFIG = MEM_CONFIG=$(MEM_CONFIG)|FROST_DEBUG=$(FROST_DEBUG)|FPGA_CPU_CLK_FREQ=$(strip $(FPGA_CPU_CLK_FREQ))|FROST_DEBUG_FLAGS=$(FROST_DEBUG_FLAGS)|CC=$(CC)|OBJCOPY=$(OBJCOPY)|OBJDUMP=$(OBJDUMP)|CFLAGS=$(CFLAGS)|LDFLAGS=$(LDFLAGS)|APP_TUNE_FLAGS=$(APP_TUNE_FLAGS)|LINKER_SCRIPT=$(LINKER_SCRIPT)|DDR_BOOT_STUB=$(DDR_BOOT_STUB)|ASSEMBLY_STARTUP_FILE=$(ASSEMBLY_STARTUP_FILE)|EXTRA_ASM_SRC=$(EXTRA_ASM_SRC)|SRC_C=$(SRC_C)|DDR_SPLIT_SECTIONS=$(DDR_SPLIT_SECTIONS)|IMEM_INIT_RVY_FLAG=$(IMEM_INIT_RVY_FLAG)

# Quote a single-line make value; CFLAGS contains literal single quotes.
shell_quote = '$(subst ','"'"',$(1))'

# Keep temporary files writable by their owner until they are published.
# Reject a directory at the output path. Only the temporary file gets the
# optional second argument, used to distinguish the intermediate xxd output.
private_temp = $$(test ! -d $(call shell_quote,$(1)) && umask 077 && mktemp -- $(call shell_quote,$(1)$(2)).XXXXXX)

# Build targets
all: $(EXECUTABLE_ELF_FILE) $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(RAW_BINARY_FILE) $(VIVADO_BRAM_FILE) $(DDR_HEX_FILE) \
     $(DDR_TXT_FILE) $(DISASSEMBLY_FILE) $(IMEM_INIT_TARGETS)

# Included after the all rule, so all stays the default goal once the generated
# fragment exists.
-include $(DEPENDENCY_FILE)

.PHONY: FORCE
FORCE:

$(BUILD_CONFIG_FILE): FORCE
	@set -e; \
	tmp=''; \
	trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"' EXIT; \
	for sig in HUP INT QUIT TERM; do \
	    trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"; trap - '"$$sig"'; kill -'"$$sig"' $$$$' "$$sig"; \
	done; \
	tmp=$(call private_temp,$@); \
	printf '%s\n' $(call shell_quote,$(EFFECTIVE_BUILD_CONFIG)) > "$$tmp"; \
	if cmp -s -- "$$tmp" $(call shell_quote,$@); then \
	    rm -f -- "$$tmp"; \
	else \
	    chmod "$$(printf '%03o' $$((0666 & ~0$$(umask))))" -- "$$tmp"; \
	    mv -f -- "$$tmp" $(call shell_quote,$@); \
	fi; \
	tmp=''

# The assembly sources are assembled to named objects before the link. An
# assembly source has no .file directive, so the linker names its local symbols
# after its object file; left to the link command, that is the compiler's
# temporary file, whose name differs in every build, and sw.elf with it. The
# compiler writes the directive for C itself. The objects go beside the ELF, so
# a build with another output directory leaves this one alone.
ASM_SRC = $(DDR_BOOT_STUB) $(ASSEMBLY_STARTUP_FILE) $(EXTRA_ASM_SRC)
ASM_OBJ_DIR = $(dir $(EXECUTABLE_ELF_FILE))
ASM_OBJ = $(patsubst %,$(ASM_OBJ_DIR).frost-%.o,$(basename $(notdir $(ASM_SRC))))

# Link sources into the ELF; MAKEFILE_LIST makes build-logic changes relink it.
# Linking straight from source leaves no per-object .d files, so the recipe
# first writes an equivalent dependency fragment: -MM skips system headers, and
# -MP tolerates headers that were removed.
$(EXECUTABLE_ELF_FILE): $(SRC_C) $(DDR_BOOT_STUB) $(ASSEMBLY_STARTUP_FILE) $(EXTRA_ASM_SRC) $(LINKER_SCRIPT) \
                        $(MAKEFILE_LIST) $(BUILD_CONFIG_FILE)
	@set -e; \
	tmp=''; \
	trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"' EXIT; \
	for sig in HUP INT QUIT TERM; do \
	    trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"; trap - '"$$sig"'; kill -'"$$sig"' $$$$' "$$sig"; \
	done; \
	tmp=$(call private_temp,$(DEPENDENCY_FILE)); \
	$(CC) $(CFLAGS) -MM -MP -MT $(call shell_quote,$@) \
	        $(DDR_BOOT_STUB) $(ASSEMBLY_STARTUP_FILE) $(EXTRA_ASM_SRC) $(SRC_C) > "$$tmp"; \
	if cmp -s -- "$$tmp" $(call shell_quote,$(DEPENDENCY_FILE)); then \
	    rm -f -- "$$tmp"; \
	else \
	    chmod "$$(printf '%03o' $$((0666 & ~0$$(umask))))" -- "$$tmp"; \
	    mv -f -- "$$tmp" $(call shell_quote,$(DEPENDENCY_FILE)); \
	fi; \
	tmp=''
	set -e; for source in $(ASM_SRC); do \
	    object="$(ASM_OBJ_DIR).frost-$$(basename "$${source%.*}").o"; \
	    $(CC) $(CFLAGS) $(APP_TUNE_FLAGS) $(FROST_DEBUG_FLAGS) -c "$$source" -o "$$object"; \
	done
	$(CC) $(CFLAGS) $(ASM_OBJ) $(SRC_C) $(LDFLAGS) $(APP_TUNE_FLAGS) $(FROST_DEBUG_FLAGS) -o $@

$(DISASSEMBLY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJDUMP) -d $< > $@

# Low-BRAM $readmemh image: little-endian 32-bit words. Exclude the DDR
# sections (byte addresses from 0x8000_0000), whose @-records would land far
# beyond the low BRAM; they go in $(DDR_HEX_FILE).
$(VERILOG_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O verilog --verilog-data-width 4 -R .comment -R .note.gnu.build-id \
	      $(addprefix -R ,$(DDR_SPLIT_SECTIONS)) $< $@

# Dword-paired image for the 64-bit data BRAM ($readmemh rows are dwords;
# hw/rtl/README.md "Data-tier bus contract"). sw.mem, sw.txt, and both DDR
# images stay in 32-bit words.
$(DWORD_HEX_FILE): $(VERILOG_HEX_FILE) ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py $< $@

# Raw binary, stripped of ELF headers and metadata. Cached-region sections are
# excluded so the binary spans only the low BRAM image.
$(RAW_BINARY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O binary -R .comment -R .note.gnu.build-id \
	      $(addprefix -R ,$(DDR_SPLIT_SECTIONS)) $< $@

# DDR $readmemh image: subtract 0x8000_0000 from selected section addresses.
# With no loaded sections, emit one zero word. Treat objcopy errors as failures;
# write through a temporary file to preserve the previous image on failure.
$(DDR_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	@set -e; \
	tmp=''; \
	trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"' EXIT; \
	for sig in HUP INT QUIT TERM; do \
	    trap '[ -z "$$tmp" ] || rm -f -- "$$tmp"; trap - '"$$sig"'; kill -'"$$sig"' $$$$' "$$sig"; \
	done; \
	tmp=$(call private_temp,$@); \
	$(OBJCOPY) -O verilog --verilog-data-width 4 $(addprefix -j ,$(DDR_SPLIT_SECTIONS)) \
	      --change-addresses -0x80000000 $(call shell_quote,$<) "$$tmp"; \
	if [ ! -s "$$tmp" ]; then printf '00000000\n' > "$$tmp"; fi; \
	chmod "$$(printf '%03o' $$((0666 & ~0$$(umask))))" -- "$$tmp"; \
	mv -f -- "$$tmp" $(call shell_quote,$@); \
	tmp=''

# JTAG DDR image: dense 32-bit words starting at 0x8000_0000. With no DDR
# sections, emit an empty file, which the loader skips. Temporary files
# preserve the previous image on failure.
$(DDR_TXT_FILE): $(EXECUTABLE_ELF_FILE)
	@set -e; \
	bin_tmp=''; txt_tmp=''; xxd_tmp=''; \
	cleanup() { \
	    [ -z "$$bin_tmp" ] || rm -f -- "$$bin_tmp"; \
	    [ -z "$$txt_tmp" ] || rm -f -- "$$txt_tmp"; \
	    [ -z "$$xxd_tmp" ] || rm -f -- "$$xxd_tmp"; \
	}; \
	trap 'cleanup' EXIT; \
	for sig in HUP INT QUIT TERM; do \
	    trap 'cleanup; trap - '"$$sig"'; kill -'"$$sig"' $$$$' "$$sig"; \
	done; \
	bin_tmp=$(call private_temp,$(DDR_BINARY_FILE)); \
	txt_tmp=$(call private_temp,$@); \
	$(OBJCOPY) -O binary $(addprefix -j ,$(DDR_SPLIT_SECTIONS)) $(call shell_quote,$<) "$$bin_tmp"; \
	if [ -s "$$bin_tmp" ]; then \
	    xxd_tmp=$(call private_temp,$@,.xxd); \
	    xxd -e -g4 -c4 "$$bin_tmp" > "$$xxd_tmp"; \
	    awk '{printf "%08x\n", strtonum("0x" $$2)}' "$$xxd_tmp" > "$$txt_tmp"; \
	    rm -f -- "$$xxd_tmp"; xxd_tmp=''; \
	else \
	    : > "$$txt_tmp"; \
	fi; \
	mode=$$(printf '%03o' $$((0666 & ~0$$(umask)))); \
	chmod "$$mode" -- "$$bin_tmp" "$$txt_tmp"; \
	mv -f -- "$$bin_tmp" $(call shell_quote,$(DDR_BINARY_FILE)); bin_tmp=''; \
	mv -f -- "$$txt_tmp" $(call shell_quote,$@); txt_tmp=''

# Vivado BRAM initialization file: 8 hex digits per line, zero-padded.
# Publish the converted image only after both xxd and awk succeed.
$(VIVADO_BRAM_FILE): $(RAW_BINARY_FILE)
	@set -e; \
	xxd_tmp=''; txt_tmp=''; \
	cleanup() { \
	    [ -z "$$xxd_tmp" ] || rm -f -- "$$xxd_tmp"; \
	    [ -z "$$txt_tmp" ] || rm -f -- "$$txt_tmp"; \
	}; \
	trap 'cleanup' EXIT; \
	for sig in HUP INT QUIT TERM; do \
	    trap 'cleanup; trap - '"$$sig"'; kill -'"$$sig"' $$$$' "$$sig"; \
	done; \
	xxd_tmp=$(call private_temp,$@,.xxd); \
	txt_tmp=$(call private_temp,$@); \
	xxd -e -g4 -c4 $(call shell_quote,$<) > "$$xxd_tmp"; \
	awk '{printf "%08x\n", strtonum("0x" $$2)}' "$$xxd_tmp" > "$$txt_tmp"; \
	chmod "$$(printf '%03o' $$((0666 & ~0$$(umask))))" -- "$$txt_tmp"; \
	mv -f -- "$$txt_tmp" $(call shell_quote,$@); \
	txt_tmp=''

# Generate direct Vivado init files for the split instruction memory banks.
# The instruction memory holds the first 128 KiB (32768 words) of the 256 KiB
# low-BRAM image; words above that reach only the data memory.
ifeq ($(GENERATE_IMEM_INIT),1)
$(IMEM_EVEN_COLD_INIT_FILE) $(IMEM_ODD_COLD_INIT_FILE) \
$(IMEM_EVEN_FRONTEND_HOT_INIT_FILE) $(IMEM_ODD_FRONTEND_HOT_INIT_FILE) \
$(IMEM_EVEN_SIDEBAND_FILE) $(IMEM_ODD_SIDEBAND_FILE) \
$(IMEM_EVEN_COMPRESSED_FILE) $(IMEM_ODD_COMPRESSED_FILE) \
$(IMEM_SCALAR_INIT_FILES): $(VERILOG_HEX_FILE) $(IMEM_INIT_SCRIPT)
	python3 $(IMEM_INIT_SCRIPT) $(VERILOG_HEX_FILE) $(IMEM_INIT_RVY_FLAG) \
		--depth-words 32768 \
		--image-words 65536 \
		--even-cold $(IMEM_EVEN_COLD_INIT_FILE) \
		--odd-cold $(IMEM_ODD_COLD_INIT_FILE) \
		--even-frontend-hot $(IMEM_EVEN_FRONTEND_HOT_INIT_FILE) \
		--odd-frontend-hot $(IMEM_ODD_FRONTEND_HOT_INIT_FILE) \
		--even-sideband $(IMEM_EVEN_SIDEBAND_FILE) \
		--odd-sideband $(IMEM_ODD_SIDEBAND_FILE) \
		--even-compressed $(IMEM_EVEN_COMPRESSED_FILE) \
		--odd-compressed $(IMEM_ODD_COMPRESSED_FILE) \
		--even-is-compressed-lo $(IMEM_EVEN_IS_COMPRESSED_LO_FILE) \
		--odd-is-compressed-lo $(IMEM_ODD_IS_COMPRESSED_LO_FILE) \
		--even-is-compressed-hi $(IMEM_EVEN_IS_COMPRESSED_HI_FILE) \
		--odd-is-compressed-hi $(IMEM_ODD_IS_COMPRESSED_HI_FILE) \
		--even-even-local-pair-valid $(IMEM_EVEN_EVEN_LOCAL_PAIR_VALID_FILE) \
		--odd-even-local-pair-valid $(IMEM_ODD_EVEN_LOCAL_PAIR_VALID_FILE) \
		--even-pairable-native-lo $(IMEM_EVEN_PAIRABLE_NATIVE_LO_FILE) \
		--odd-pairable-native-lo $(IMEM_ODD_PAIRABLE_NATIVE_LO_FILE) \
		--even-pairable-compressed-hi $(IMEM_EVEN_PAIRABLE_COMPRESSED_HI_FILE) \
		--odd-pairable-compressed-hi $(IMEM_ODD_PAIRABLE_COMPRESSED_HI_FILE) \
		--even-pairable-native-hi $(IMEM_EVEN_PAIRABLE_NATIVE_HI_FILE) \
		--odd-pairable-native-hi $(IMEM_ODD_PAIRABLE_NATIVE_HI_FILE) \
		--even-slot2-start-valid-lo $(IMEM_EVEN_SLOT2_START_VALID_LO_FILE) \
		--odd-slot2-start-valid-lo $(IMEM_ODD_SLOT2_START_VALID_LO_FILE)
endif

size: $(EXECUTABLE_ELF_FILE)
	$(SIZE) $<

# Also remove obsolete sw_imem_* images from reused app directories; see
# IMEM_OBSOLETE_INIT_IMAGE_NAMES in fpga/build/build.py.
clean:
	$(RM) $(EXECUTABLE_ELF_FILE) $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(RAW_BINARY_FILE) $(VIVADO_BRAM_FILE) $(DDR_HEX_FILE) \
	      $(DDR_TXT_FILE) $(DDR_BINARY_FILE) $(DISASSEMBLY_FILE) $(BUILD_CONFIG_FILE) $(DEPENDENCY_FILE) $(wildcard $(ASM_OBJ_DIR).frost-*.o) \
	      $(IMEM_EVEN_COLD_INIT_FILE) $(IMEM_ODD_COLD_INIT_FILE) \
	      $(IMEM_EVEN_FRONTEND_HOT_INIT_FILE) $(IMEM_ODD_FRONTEND_HOT_INIT_FILE) \
	      $(IMEM_EVEN_SIDEBAND_FILE) $(IMEM_ODD_SIDEBAND_FILE) \
	      $(IMEM_EVEN_COMPRESSED_FILE) $(IMEM_ODD_COMPRESSED_FILE) \
	      $(IMEM_SCALAR_INIT_FILES) \
	      sw_imem_even_pc_compressed.mem sw_imem_odd_pc_compressed.mem \
	      sw_imem_even_compressed_hi.mem sw_imem_odd_compressed_hi.mem \
	      sw_imem_even_pc_metadata.mem sw_imem_odd_pc_metadata.mem \
	      sw_imem_even_pc_metadata_bit2.mem sw_imem_odd_pc_metadata_bit2.mem \
	      sw_imem_even_pc_metadata_bit3.mem sw_imem_odd_pc_metadata_bit3.mem

.PHONY: all size clean
