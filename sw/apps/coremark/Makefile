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

# EEMBC CoreMark: the unmodified sources in coremark/ plus FROST's port layer.
# README.md describes the benchmark configuration.

# COREMARK_SOURCE_ORDER sets benchmark link order for placement sweeps.
COREMARK_SOURCES := core_list_join core_main core_matrix core_state core_util
COREMARK_SOURCE_ORDER ?= $(COREMARK_SOURCES)
ifneq ($(sort $(COREMARK_SOURCE_ORDER)),$(sort $(COREMARK_SOURCES)))
$(error COREMARK_SOURCE_ORDER must contain each benchmark source exactly once)
endif
ifneq ($(words $(COREMARK_SOURCE_ORDER)),5)
$(error COREMARK_SOURCE_ORDER must contain five sources)
endif
SRC_C := ../../lib/src/uart.c $(addprefix coremark/,$(addsuffix .c,$(COREMARK_SOURCE_ORDER))) core_portme.c
INCLUDE_DIR = ./coremark

# Use the RV64 hard-float ABI.
MABI := lp64d

# Compressed instructions are off by default: with the 64-bit fetch window,
# their throughput is not stable across link orders. scripts/coremark_sweep.py
# measures both settings.
COREMARK_COMPRESSED ?= 0
ifeq ($(filter $(COREMARK_COMPRESSED),0 1),)
$(error COREMARK_COMPRESSED must be 0 or 1)
endif
FROST_MARCH_EXTENSIONS := imafd$(if $(filter 1,$(COREMARK_COMPRESSED)),c)_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause

COREMARK_SEED_SET ?= performance
ifeq ($(COREMARK_SEED_SET),performance)
COREMARK_SEED_FLAGS := -DPERFORMANCE_RUN=1
else ifeq ($(COREMARK_SEED_SET),validation)
COREMARK_SEED_FLAGS := -DVALIDATION_RUN=1
else
$(error COREMARK_SEED_SET must be performance or validation)
endif

# Compiler tuning for the pinned Bootlin toolchain. Inlining reduces hot calls;
# CB allocation and selective scheduling control spills and instruction order.
# Keep LTO paired with both peel caps to preserve GCC's CRC idiom recognition.
# The CPU tune is a compiler cost model, not a change to FROST's ISA.
# Validate both official seed sets and compare matched simulation/board runs
# when changing these flags; Spike instruction counts alone do not measure speed.
COREMARK_CPU_TUNE := -mtune=sifive-7-series

# Overridable for A/B runs.
COREMARK_BASE_TUNE := --param max-inline-insns-auto=200 -fira-algorithm=CB \
                      -fstrict-aliasing -fselective-scheduling
# Static-layout tuning is omitted when measured branch profiles are available.
COREMARK_STATIC_LAYOUT_TUNE := -fno-crossjumping -freorder-blocks-and-partition
# Keep LTO and peel caps together; PGO has a separate flag set below.
COREMARK_LTO_TUNE := -flto --param max-completely-peeled-insns=0 \
                     --param max-completely-peel-times=0

# The default build uses branch profiles trained on the official profile data
# set (1200 bytes, seeds 8/8/8). Keeping the profile flags in APP_TUNE_FLAGS
# puts them in the reported compiler flags. -fbranch-probabilities reads edge
# counts without the extra transformations that -fprofile-use enables. The
# PGO build uses the out-of-order cost model. COREMARK_PGO=0 builds without
# the profiles, with the static-layout and LTO flags instead. README.md lists
# the scores of both.
#
# iss/generate_profile.py writes profiles for the benchmark sources; the
# port layer and libraries build without one. The existence check stops a
# missing profile from silently changing the build. See iss/README.md.
COREMARK_PGO_TUNE := -fbranch-probabilities -fprofile-correction \
                     -Wno-missing-profile
COREMARK_PGO_CPU_TUNE := -mtune=generic-ooo
# GCC enables strict aliasing at -O3. Restore it after the common flags.
COREMARK_PLAIN ?= 0
ifeq ($(COREMARK_PLAIN),1)
COREMARK_PGO ?= 0
ifneq ($(COREMARK_PGO),0)
$(error COREMARK_PLAIN=1 requires COREMARK_PGO=0)
endif
override OPT_LEVEL := -O3
override UNROLL_LOOPS :=
override APP_TUNE_FLAGS := -fstrict-aliasing
else ifneq ($(COREMARK_PLAIN),0)
$(error COREMARK_PLAIN must be 0 or 1)
endif

COREMARK_PGO ?= 1
COREMARK_PGO_PROFILES :=
ifeq ($(COREMARK_PGO),1)
COREMARK_PGO_PROFILES := $(addsuffix .gcda,$(addprefix sw.elf-,\
    core_list_join core_main core_matrix core_state core_util))
$(foreach profile,$(COREMARK_PGO_PROFILES),\
    $(if $(wildcard $(profile)),,$(error COREMARK_PGO=1 needs $(profile); run \
    ./scripts/frost.py run sw/apps/coremark/iss/generate_profile.py)))
APP_TUNE_FLAGS ?= $(COREMARK_BASE_TUNE) $(COREMARK_PGO_TUNE) $(COREMARK_PGO_CPU_TUNE)
else ifeq ($(COREMARK_PGO),0)
APP_TUNE_FLAGS ?= $(COREMARK_BASE_TUNE) $(COREMARK_STATIC_LAYOUT_TUNE) \
                  $(COREMARK_LTO_TUNE) $(COREMARK_CPU_TUNE)
else
$(error COREMARK_PGO must be 0 or 1)
endif

# Set enough iterations to exceed the ten-second minimum on the target board.
ITERATIONS ?= 20000

# CoreMark allocates its workspace on the stack. Both settings stay
# overridable so a targeted reproducer run can place it elsewhere.
COREMARK_MEM_METHOD ?= MEM_STACK

COREMARK_EXTRA_CFLAGS ?=
COREMARK_EXTRA_LDFLAGS ?=

# common.mk folds EXTRA_CFLAGS/EXTRA_LDFLAGS into its own flags, so set them
# before the include.
EXTRA_CFLAGS = '-DITERATIONS=$(ITERATIONS)' -DUART_PRINTF_ENABLE_FLOAT=1 -DTOMASULO_PROFILE_UNBOUND \
               -DMEM_METHOD=$(COREMARK_MEM_METHOD) \
               '-DMEM_LOCATION=$(COREMARK_MEM_LOCATION)' \
               $(COREMARK_SEED_FLAGS) $(COREMARK_EXTRA_CFLAGS)
EXTRA_LDFLAGS = -lgcc $(COREMARK_EXTRA_LDFLAGS)

# In the DDR tier the default scalar stack is in low BRAM. For a fully
# cached workload, reserve the stack between the program and the DDR heap.
COREMARK_SV39 ?= 0
ifeq ($(COREMARK_SV39),1)
COREMARK_DDR_STACK ?= 1
ifneq ($(COREMARK_DDR_STACK),1)
$(error COREMARK_SV39=1 requires the DDR stack)
endif
COREMARK_MEM_LOCATION ?= "Sv39 DDR (stack)"
SRC_C += sv39.c
EXTRA_CFLAGS += -DCOREMARK_SV39
EXTRA_LDFLAGS += -Wl,--wrap=main
else ifeq ($(COREMARK_SV39),0)
SRC_C += ../../lib/src/tomasulo_profile_cache.c
else
$(error COREMARK_SV39 must be 0 or 1)
endif

COREMARK_DDR_STACK ?= 0
ifeq ($(COREMARK_DDR_STACK),1)
ifneq ($(MAKECMDGOALS),clean)
ifneq ($(MEM_CONFIG),ddr)
$(error COREMARK_DDR_STACK=1 requires MEM_CONFIG=ddr)
endif
endif
COREMARK_MEM_LOCATION ?= "DDR (stack)"
EXTRA_LDFLAGS += -Wl,--defsym=__frost_ddr_stack_bytes=$(FROST_DDR_STACK_BYTES)
else ifneq ($(COREMARK_DDR_STACK),0)
$(error COREMARK_DDR_STACK must be 0 or 1)
endif

COREMARK_MEM_LOCATION ?= "STACK"

include ../../common/common.mk

# A regenerated profile must relink: common.mk's build-config stamp records the
# flags, not the profile bytes.
$(EXECUTABLE_ELF_FILE): $(COREMARK_PGO_PROFILES)

# GCC can refuse a profile with only a warning. Check diagnostics without
# changing the program's command line or the common build configuration.
ifneq ($(COREMARK_PGO_PROFILES),)
.DELETE_ON_ERROR:
$(EXECUTABLE_ELF_FILE): check_profile.sh
$(EXECUTABLE_ELF_FILE): private override CC := sh check_profile.sh $(CC)
endif

# The POSIX port reads the seeds and iteration count from argv. Build in a
# separate directory with the same source and output names GCC uses to look
# up branch profiles. The POSIX main takes arguments, unlike the target port.
COREMARK_LINUX_OUTPUT ?= coremark-linux.elf
LINUX_FLAGS := $(strip -march=$(FROST_XLEN_PREFIX)$(FROST_MARCH_EXTENSIONS) \
               -mabi=$(MABI) $(FROST_CMODEL) -static $(OPT_LEVEL) $(UNROLL_LOOPS) \
               $(APP_TUNE_FLAGS) $(if $(COREMARK_PGO_PROFILES),-Wno-error=coverage-mismatch))
LINUX_SOURCES := $(addprefix coremark/,$(addsuffix .c,$(COREMARK_SOURCE_ORDER))) coremark/posix/core_portme.c

.PHONY: linux
linux: $(COREMARK_PGO_PROFILES) $(LINUX_SOURCES)
	@set -eu; \
	work=$$(mktemp -d); \
	trap 'rm -rf -- "$$work"' 0 1 2 15; \
	ln -s "$(CURDIR)/coremark" "$$work/coremark"; \
	$(if $(COREMARK_PGO_PROFILES),cp $(COREMARK_PGO_PROFILES) "$$work";) \
	cd "$$work"; \
	$(if $(COREMARK_PGO_PROFILES),sh "$(CURDIR)/check_profile.sh" --posix) $(CC) $(LINUX_FLAGS) '-DCOMPILER_FLAGS="$(LINUX_FLAGS)"' \
	    '-DMEM_LOCATION="DDR (stack)"' -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 \
	    -I./coremark/posix -I./coremark $(LINUX_SOURCES) -o sw.elf; \
	mv sw.elf $(call shell_quote,$(abspath $(COREMARK_LINUX_OUTPUT))); \
	printf '%s\n' $(call shell_quote,$(LINUX_FLAGS))

clean: clean-linux
.PHONY: clean-linux
clean-linux:
	$(RM) coremark-linux.elf
