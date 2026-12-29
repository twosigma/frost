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

# Native C++ Verilator build and runner for the frost SoC toplevel.
# Uses selective signal exposure (frost_native.vlt) and keeps its build and
# staged program images under hw/sim/native/sim_build, separate from cocotb.

SHELL := /bin/bash
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../../..)
export ROOT

APP ?= hello_world
MEM_CONFIG ?= bram
THREADS ?= 1
ASSERTIONS ?= 1
SAVABLE ?= 0
RANDOM_START ?= 0
RUNTIME_DDR ?= 0
PORTABLE ?= 0
STATIC_RUNTIME ?= 0
MAX_CYCLES ?=
EXTRA_RUN_ARGS ?=

NUMBER_OF_CPU_CORES ?= $(shell \
	cpus=$$(nproc 2>/dev/null || echo 1); \
	case "$$cpus" in (''|*[!0-9]*|0) cpus=1 ;; esac; \
	if [ -r /sys/fs/cgroup/cpu.max ]; then \
		read -r quota period _rest < /sys/fs/cgroup/cpu.max || true; \
		case "$${quota:-}:$${period:-}" in \
			(''|:*|*:|*[!0-9]*:*|*:*[!0-9]*) ;; \
			(*) if [ "$$quota" -gt 0 ] && [ "$$period" -gt 0 ]; then \
				cg=$$(( quota / period )); \
				[ "$$cg" -lt 1 ] && cg=1; \
				[ "$$cg" -lt "$$cpus" ] && cpus="$$cg"; \
			fi ;; \
		esac; \
	elif [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ] && [ -r /sys/fs/cgroup/cpu/cpu.cfs_period_us ]; then \
		read -r quota _rest < /sys/fs/cgroup/cpu/cpu.cfs_quota_us || true; \
		read -r period _rest < /sys/fs/cgroup/cpu/cpu.cfs_period_us || true; \
		case "$${quota:-}:$${period:-}" in \
			(''|:*|*:|*[!0-9]*:*|*:*[!0-9]*) ;; \
			(*) if [ "$$quota" -gt 0 ] && [ "$$period" -gt 0 ]; then \
				cg=$$(( quota / period )); \
				[ "$$cg" -lt 1 ] && cg=1; \
				[ "$$cg" -lt "$$cpus" ] && cpus="$$cg"; \
			fi ;; \
		esac; \
	fi; \
	echo "$$cpus")

# Keep toplevel parameters aligned with tests/Makefile (TOPLEVEL=frost).
SIM_MEM_SIZE_BYTES ?= 262144
ENABLE_CACHED_TIER ?= 1
DDR_MODEL_BYTES ?= 67108864
DDR_MODEL_LATENCY ?= 80
DDR_MODEL_LATENCY_JITTER ?=
DDR_MODEL_REORDER ?=
DDR_MODEL_STRESS ?=
DDR_MODEL_MAX_STALL ?=
DDR_MODEL_WATCHDOG ?=
DDR_MODEL_SEED_RD ?=
DDR_MODEL_SEED_WR ?=
DDR_MODEL_SEED_AR ?=
DDR_MODEL_SEED_AW ?=
DDR_MODEL_SEED_W ?=
FROST_DDR_PROFILE_ARGS ?=
FROST_DDR_TIMING_ARGS ?=
FROST_RANDOM_START_SEED ?=
FROST_RANDOM_START_VERILATOR_SEED ?=
SIM_FAST_MAINT ?= 1
MEMORY_LINK_STAGES ?= 0
MISALIGNED_HW ?= $(if $(filter 0,$(ENABLE_CACHED_TIER)),0,1)
FROST_VERILATOR_EXTRA_ARGS ?=
include $(ROOT)/hw/sim/rvy_options.mk

ifneq ($(MEM_CONFIG),bram)
ifneq ($(MEM_CONFIG),ddr)
$(error MEM_CONFIG must be bram or ddr (got '$(MEM_CONFIG)'))
endif
endif

ifneq ($(STATIC_RUNTIME),0)
ifneq ($(STATIC_RUNTIME),1)
$(error STATIC_RUNTIME must be 0 or 1 (got '$(STATIC_RUNTIME)'))
endif
endif

ifneq ($(value RANDOM_START),0)
ifneq ($(value RANDOM_START),1)
$(error RANDOM_START must be 0 or 1 (got '$(value RANDOM_START)'))
endif
endif

ifneq ($(value RUNTIME_DDR),0)
ifneq ($(value RUNTIME_DDR),1)
$(error RUNTIME_DDR must be 0 or 1 (got '$(value RUNTIME_DDR)'))
endif
endif

shell_quote = '$(subst ','"'"',$(1))'

# The same arguments reach the model cache key, Verilator and stage-app.
# Explicit environment selections must also reach the HDL compiler.
export FROST_VERILATOR_EXTRA_ARGS
zvvm_settings := $(filter FROST_VECTOR_ZVVM_%,$(.VARIABLES))
ifneq ($(zvvm_settings),)
export $(zvvm_settings)
override zvvm_defines := $(shell python3 "$(ROOT)/fpga/common/zvvm.py" --native-defines)
ifneq ($(.SHELLSTATUS),0)
$(error Invalid matrix configuration)
endif
override export FROST_VERILATOR_EXTRA_ARGS := $(strip $(FROST_VERILATOR_EXTRA_ARGS) $(zvvm_defines))
endif

# Validate a Make variable's raw value as an unsigned ASCII decimal integer in
# [lo, hi] (normalizing leading zeros). Exporting via the environment preserves
# embedded newlines that $(shell ...) command interpolation would strip.
define validate_var_uint_range
$(eval override export _FROST_MAKE_VAL = $$(value $(1)))$(shell python3 -c 'import os, sys; v = os.environ.get("_FROST_MAKE_VAL", ""); lo, hi = int(sys.argv[1]), int(sys.argv[2]); n = v.lstrip("0") or "0"; print(n if v and all("0" <= c <= "9" for c in v) and len(n) <= 10 and lo <= int(n) <= hi else "", end="")' $(2) $(3))$(eval unexport _FROST_MAKE_VAL)$(eval override undefine _FROST_MAKE_VAL)
endef

ifeq ($(value DDR_MODEL_LATENCY),80)
override DDR_MODEL_LATENCY_CHECK := 80
else
override DDR_MODEL_LATENCY_CHECK := $(call validate_var_uint_range,DDR_MODEL_LATENCY,0,65535)
ifeq ($(DDR_MODEL_LATENCY_CHECK),)
$(error DDR_MODEL_LATENCY must be an integer in 0..65535 (got '$(value DDR_MODEL_LATENCY)'))
endif
endif

DDR_MODEL_LATENCY_JITTER_CHECK :=
ifneq ($(value DDR_MODEL_LATENCY_JITTER),)
override DDR_MODEL_LATENCY_JITTER_CHECK := $(call validate_var_uint_range,DDR_MODEL_LATENCY_JITTER,0,65535)
ifeq ($(DDR_MODEL_LATENCY_JITTER_CHECK),)
$(error DDR_MODEL_LATENCY_JITTER must be an integer in 0..65535 (got '$(value DDR_MODEL_LATENCY_JITTER)'))
endif
endif

DDR_MODEL_REORDER_CHECK :=
ifneq ($(value DDR_MODEL_REORDER),)
override DDR_MODEL_REORDER_CHECK := $(call validate_var_uint_range,DDR_MODEL_REORDER,0,1)
ifeq ($(DDR_MODEL_REORDER_CHECK),)
$(error DDR_MODEL_REORDER must be 0 or 1 (got '$(value DDR_MODEL_REORDER)'))
endif
endif

ifneq ($(strip $(DDR_MODEL_LATENCY_JITTER_CHECK)$(DDR_MODEL_REORDER_CHECK)),)
override DDR_MAX_DELAY_CHECK := $(shell sh -c 't=$$(( $$1 + $$2 + 7 * $$3 )); [ "$$t" -le 65535 ] && printf ok' \
	_ $(DDR_MODEL_LATENCY_CHECK) $(or $(DDR_MODEL_LATENCY_JITTER_CHECK),0) $(or $(DDR_MODEL_REORDER_CHECK),0))
ifneq ($(DDR_MAX_DELAY_CHECK),ok)
$(error Maximum DDR delay (DDR_MODEL_LATENCY + DDR_MODEL_LATENCY_JITTER + 7*DDR_MODEL_REORDER) exceeds 65535 cycles)
endif
endif

DDR_MODEL_STRESS_CHECK :=
ifneq ($(value DDR_MODEL_STRESS),)
override DDR_MODEL_STRESS_CHECK := $(call validate_var_uint_range,DDR_MODEL_STRESS,0,1)
ifeq ($(DDR_MODEL_STRESS_CHECK),)
$(error DDR_MODEL_STRESS must be 0 or 1 (got '$(value DDR_MODEL_STRESS)'))
endif
endif

DDR_MODEL_MAX_STALL_CHECK :=
ifneq ($(value DDR_MODEL_MAX_STALL),)
override DDR_MODEL_MAX_STALL_CHECK := $(call validate_var_uint_range,DDR_MODEL_MAX_STALL,0,65535)
ifeq ($(DDR_MODEL_MAX_STALL_CHECK),)
$(error DDR_MODEL_MAX_STALL must be an integer in 0..65535 (got '$(value DDR_MODEL_MAX_STALL)'))
endif
endif

DDR_MODEL_WATCHDOG_CHECK :=
ifneq ($(value DDR_MODEL_WATCHDOG),)
override DDR_MODEL_WATCHDOG_CHECK := $(call validate_var_uint_range,DDR_MODEL_WATCHDOG,0,4294967295)
ifeq ($(DDR_MODEL_WATCHDOG_CHECK),)
$(error DDR_MODEL_WATCHDOG must be an integer in 0..4294967295 (got '$(value DDR_MODEL_WATCHDOG)'))
endif
endif

DDR_MODEL_SEED_RD_CHECK :=
ifneq ($(value DDR_MODEL_SEED_RD),)
override DDR_MODEL_SEED_RD_CHECK := $(call validate_var_uint_range,DDR_MODEL_SEED_RD,1,65535)
ifeq ($(DDR_MODEL_SEED_RD_CHECK),)
$(error DDR_MODEL_SEED_RD must be an integer in 1..65535 (got '$(value DDR_MODEL_SEED_RD)'))
endif
endif

DDR_MODEL_SEED_WR_CHECK :=
ifneq ($(value DDR_MODEL_SEED_WR),)
override DDR_MODEL_SEED_WR_CHECK := $(call validate_var_uint_range,DDR_MODEL_SEED_WR,1,65535)
ifeq ($(DDR_MODEL_SEED_WR_CHECK),)
$(error DDR_MODEL_SEED_WR must be an integer in 1..65535 (got '$(value DDR_MODEL_SEED_WR)'))
endif
endif

DDR_MODEL_SEED_AR_CHECK :=
ifneq ($(value DDR_MODEL_SEED_AR),)
override DDR_MODEL_SEED_AR_CHECK := $(call validate_var_uint_range,DDR_MODEL_SEED_AR,1,65535)
ifeq ($(DDR_MODEL_SEED_AR_CHECK),)
$(error DDR_MODEL_SEED_AR must be an integer in 1..65535 (got '$(value DDR_MODEL_SEED_AR)'))
endif
endif

DDR_MODEL_SEED_AW_CHECK :=
ifneq ($(value DDR_MODEL_SEED_AW),)
override DDR_MODEL_SEED_AW_CHECK := $(call validate_var_uint_range,DDR_MODEL_SEED_AW,1,65535)
ifeq ($(DDR_MODEL_SEED_AW_CHECK),)
$(error DDR_MODEL_SEED_AW must be an integer in 1..65535 (got '$(value DDR_MODEL_SEED_AW)'))
endif
endif

DDR_MODEL_SEED_W_CHECK :=
ifneq ($(value DDR_MODEL_SEED_W),)
override DDR_MODEL_SEED_W_CHECK := $(call validate_var_uint_range,DDR_MODEL_SEED_W,1,65535)
ifeq ($(DDR_MODEL_SEED_W_CHECK),)
$(error DDR_MODEL_SEED_W must be an integer in 1..65535 (got '$(value DDR_MODEL_SEED_W)'))
endif
endif

# Explicit DDR stress/stall/watchdog/seed knobs require +define+FROST_RUNTIME_DDR.
# Ambient FROST_DDR_PROFILE_ARGS / FROST_DDR_TIMING_ARGS from cocotb wrappers are
# consumed only when RUNTIME_DDR=1 so default native and RVV builds stay unchanged.
DDR_EXPLICIT_RUNTIME_KNOBS := $(strip $(DDR_MODEL_STRESS_CHECK)$(DDR_MODEL_MAX_STALL_CHECK)$(DDR_MODEL_WATCHDOG_CHECK)$(DDR_MODEL_SEED_RD_CHECK)$(DDR_MODEL_SEED_WR_CHECK)$(DDR_MODEL_SEED_AR_CHECK)$(DDR_MODEL_SEED_AW_CHECK)$(DDR_MODEL_SEED_W_CHECK))
ifneq ($(DDR_EXPLICIT_RUNTIME_KNOBS),)
ifeq ($(RUNTIME_DDR),0)
ifneq ($(filter command line environment environment override,$(origin RUNTIME_DDR)),)
$(error DDR_MODEL_STRESS/MAX_STALL/WATCHDOG/SEED_* require RUNTIME_DDR=1 (got RUNTIME_DDR=0))
endif
endif
EFFECTIVE_RUNTIME_DDR := 1
else
EFFECTIVE_RUNTIME_DDR := $(RUNTIME_DDR)
endif

ARCH_TAG := $(if $(filter 1,$(PORTABLE)),x86_64,host)
STATIC_TAG := $(if $(filter 1,$(STATIC_RUNTIME)),_static,)
RANDOM_TAG := $(if $(filter 1,$(RANDOM_START)),_r1,)
DDR_TAG := $(if $(filter 1,$(EFFECTIVE_RUNTIME_DDR)),_d1,)
MODEL_TAG := t$(THREADS)_a$(ASSERTIONS)_s$(SAVABLE)$(RANDOM_TAG)$(DDR_TAG)_$(ARCH_TAG)$(STATIC_TAG)

SIM_BUILD ?= $(ROOT)/hw/sim/native/sim_build
MODEL_DIR := $(SIM_BUILD)/model_$(MODEL_TAG)
MODEL_BIN := $(MODEL_DIR)/frost-native
CONFIG_STAMP := $(MODEL_DIR)/.build-config
APP_STAGE_DIR := $(SIM_BUILD)/apps/$(APP)_$(MEM_CONFIG)

CXX_ARCH_FLAG := $(if $(filter 1,$(PORTABLE)),-march=x86-64,-march=native)
CXX_OPT_FAST ?= -O3
CXX_OPT_SLOW ?= -O0
CXX_OPT_GLOBAL ?= -O2
VERILATOR_VERSION := $(shell verilator --version 2>/dev/null || echo unknown)

# C++ compiler for the native Verilator model: one bare executable name or
# absolute path without spaces or shell metacharacters. Precedence:
#   1. non-empty command-line FROST_NATIVE_CXX
#   2. non-empty command-line CXX (overrides inherited FROST_NATIVE_CXX)
#   3. non-empty inherited FROST_NATIVE_CXX (forwarded by scripts/frost.py)
#   4. non-empty inherited CXX (not forwarded by scripts/frost.py)
#   5. clang++ when on PATH, else g++.
override NATIVE_CXX_RAW := $(strip $(value FROST_NATIVE_CXX))
override EXPLICIT_CXX := $(if $(filter-out default undefined,$(origin CXX)),$(strip $(value CXX)),)
ifeq ($(origin FROST_NATIVE_CXX),command line)
override NATIVE_CXX := $(if $(NATIVE_CXX_RAW),$(NATIVE_CXX_RAW),$(EXPLICIT_CXX))
else ifeq ($(origin CXX),command line)
override NATIVE_CXX := $(if $(EXPLICIT_CXX),$(EXPLICIT_CXX),$(NATIVE_CXX_RAW))
else ifneq ($(NATIVE_CXX_RAW),)
override NATIVE_CXX := $(NATIVE_CXX_RAW)
else
override NATIVE_CXX := $(EXPLICIT_CXX)
endif
ifeq ($(NATIVE_CXX),)
override NATIVE_CXX := $(if $(shell command -v clang++ 2>/dev/null),clang++,g++)
endif
# Cleaning and staging bare-metal apps need no C++ compiler unless another goal
# is also requested.
ifneq ($(filter-out clean stage-app,$(or $(MAKECMDGOALS),run)),)
override NATIVE_CXX_VALID := $(if $(findstring ',$(NATIVE_CXX)),,$(shell LC_ALL=C sh -c 'case "$$1" in (""|*[!A-Za-z0-9._+/-]*|*/|*//*) exit 1 ;; (/*) ;; (*/*|-*|.*|+*) exit 1 ;; esac' _ '$(NATIVE_CXX)' && printf ok))
ifneq ($(NATIVE_CXX_VALID),ok)
$(error FROST_NATIVE_CXX/CXX must name one compiler executable or absolute path without spaces or shell characters, not "$(NATIVE_CXX)")
endif
# Ask the preprocessor which compiler this is: Clang expands __clang__ to 1.
override NATIVE_CXX_PROBE := $(strip $(shell out=$$(printf '__clang__\n' | '$(NATIVE_CXX)' -E -P -x c++ - 2>/dev/null) && printf 'OK %s\n' "$$out"))
ifeq ($(NATIVE_CXX_PROBE),OK 1)
override NATIVE_CXX_IS_CLANG := 1
else ifeq ($(NATIVE_CXX_PROBE),OK __clang__)
override NATIVE_CXX_IS_CLANG := 0
else
$(error Native C++ compiler $(NATIVE_CXX) did not preprocess C++; name a working compiler)
endif
endif

NATIVE_DEFINES :=
VERILATOR_FLAGS := \
	--cc --exe --MMD \
	--top-module frost \
	--prefix Vtop \
	-o frost-native \
	--Mdir $(MODEL_DIR) \
	$(ROOT)/hw/sim/native/frost_native.vlt \
	-f $(ROOT)/hw/rtl/frost.f \
	--timescale 1ns/1ps \
	-Wno-UNOPTFLAT -Wno-MODDUP \
	-O3 \
	--threads $(THREADS)

# Match the full-chip cocotb bind before the DDR model drops sidebands.
VERILATOR_FLAGS += $(ROOT)/hw/sim/ddr_line_monitor.sv
ifeq ($(filter +define+FROST_RVFI_DII +define+FROST_RVFI_MEMORY,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILATOR_FLAGS += +define+FROST_DDR_SOC
endif

ifneq ($(THREADS),1)
VERILATOR_FLAGS += -Wno-UNOPTTHREADS
endif

ifeq ($(ASSERTIONS),1)
VERILATOR_FLAGS += --assert +define+FROST_SIM_ASSERTIONS
NATIVE_DEFINES += -DFROST_NATIVE_ASSERTIONS
else ifneq ($(ASSERTIONS),0)
$(error ASSERTIONS must be 0 or 1 (got '$(ASSERTIONS)'))
endif

ifeq ($(SAVABLE),1)
CHECKPOINT_SERIALIZERS := $(ROOT)/hw/sim/native/checkpoint_serializers.h
VERILATOR_FLAGS += --savable -FI "$(CHECKPOINT_SERIALIZERS)"
NATIVE_DEFINES += -DFROST_NATIVE_SAVABLE
CHECKPOINT_LDFLAGS := -lcrypto
CHECKPOINT_BUILD := $(MODEL_DIR)/checkpoint_build.h
else ifneq ($(SAVABLE),0)
$(error SAVABLE must be 0 or 1 (got '$(SAVABLE)'))
endif

RANDOM_START_VLT :=
ifeq ($(RANDOM_START),1)
RANDOM_START_VLT := $(ROOT)/hw/sim/native/frost_native_random_start.vlt
VERILATOR_FLAGS += $(RANDOM_START_VLT) --x-assign unique --x-initial unique --x-initial-edge +define+FROST_RANDOM_START
NATIVE_DEFINES += -DFROST_NATIVE_RANDOM_START
endif

# Require the DMA front's reset history whenever the NIC is elaborated.
CACHED_TIER_ARG := $(lastword -GENABLE_CACHED_TIER=$(ENABLE_CACHED_TIER) \
	$(filter -GENABLE_CACHED_TIER=%,$(FROST_VERILATOR_EXTRA_ARGS)))
ifneq ($(CACHED_TIER_ARG),-GENABLE_CACHED_TIER=0)
NATIVE_DEFINES += -DFROST_NATIVE_CACHED_START
endif

ifeq ($(EFFECTIVE_RUNTIME_DDR),1)
ifeq ($(filter +define+FROST_RUNTIME_DDR,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILATOR_FLAGS += +define+FROST_RUNTIME_DDR
endif
endif

VERILATOR_FLAGS += \
	-GMEM_SIZE_BYTES=$(SIM_MEM_SIZE_BYTES) \
	-GENABLE_CACHED_TIER=$(ENABLE_CACHED_TIER) \
	-GDDR_MODEL_BYTES=$(DDR_MODEL_BYTES) \
	-GDDR_MODEL_LATENCY=$(DDR_MODEL_LATENCY) \
	-GSIM_FAST_MAINT=$(SIM_FAST_MAINT) \
	-GMEMORY_LINK_STAGES=$(MEMORY_LINK_STAGES) \
	-GMISALIGNED_HW=$(MISALIGNED_HW)

ifneq ($(DDR_MODEL_LATENCY_JITTER_CHECK),)
VERILATOR_FLAGS += -GDDR_MODEL_LATENCY_JITTER=$(DDR_MODEL_LATENCY_JITTER_CHECK)
endif

ifneq ($(DDR_MODEL_REORDER_CHECK),)
VERILATOR_FLAGS += -GDDR_MODEL_REORDER=$(DDR_MODEL_REORDER_CHECK)
endif

ifneq ($(strip $(FROST_VERILATOR_EXTRA_ARGS)),)
VERILATOR_FLAGS += $(FROST_VERILATOR_EXTRA_ARGS)
endif

NATIVE_LDFLAGS ?=
STATIC_RUNTIME_LDFLAGS :=
ifeq ($(STATIC_RUNTIME),1)
STATIC_RUNTIME_LDFLAGS := -static-libstdc++ -static-libgcc -Wl,-Bstatic -latomic -Wl,-Bdynamic -Wl,--as-needed
endif
EFFECTIVE_LDFLAGS := $(strip $(STATIC_RUNTIME_LDFLAGS) $(NATIVE_LDFLAGS) $(CHECKPOINT_LDFLAGS))
ifneq ($(EFFECTIVE_LDFLAGS),)
VERILATOR_FLAGS += -LDFLAGS "$(EFFECTIVE_LDFLAGS)"
endif

# Keep optimization level flags out of -CFLAGS so Verilator's OPT_SLOW (-O0)
# applies to generated cold/initializer translation units instead of -O3.
# Scope -Wall -Wextra to hand-written runner sources (main.o and
# sim_assertions.o) in Vtop.mk so generated Vtop*.cpp keeps Verilator's warning
# set without noisy compiler warnings under Clang.
NATIVE_CFLAGS := $(CXX_ARCH_FLAG) -std=c++17 -DFROST_COMPILED_THREADS=$(THREADS) $(NATIVE_DEFINES)
# The SoC top has the SPI pins that main.cpp's --spi-flash model serves.
NATIVE_CFLAGS += -DFROST_NATIVE_SPI_FLASH
ifeq ($(NATIVE_CXX_IS_CLANG),1)
# Clang warns about GCC-only warning options in verilated.mk and doubled
# parentheses around comparisons in Verilator's generated C++.
NATIVE_CFLAGS += -Wno-unknown-warning-option -Wno-parentheses-equality
endif
VERILATOR_FLAGS += -CFLAGS "$(NATIVE_CFLAGS)"

EFFECTIVE_MODEL_CONFIG := $(VERILATOR_FLAGS)|VERILATOR=$(VERILATOR_VERSION)|CXX=$(NATIVE_CXX)|CLANG=$(NATIVE_CXX_IS_CLANG)|OPT_FAST=$(CXX_OPT_FAST)|OPT_SLOW=$(CXX_OPT_SLOW)|OPT_GLOBAL=$(CXX_OPT_GLOBAL)

ifeq ($(APP),hello_world)
STOP_MARKER ?= Hello, world!
DRAIN_CYCLES ?= 10000
else
STOP_MARKER ?= <<PASS>>
DRAIN_CYCLES ?= 0
endif

RUN_ARGS := \
	--mem-dir "$(APP_STAGE_DIR)" \
	--threads "$(THREADS)" \
	--stop "$(STOP_MARKER)" \
	--drain "$(DRAIN_CYCLES)"

# A successful app run must match the requested workload, even when a
# different image could print the same stop marker.
ifneq ($(filter hello_world coremark,$(APP)),)
RUN_ARGS += --expect "$(APP)"
endif

ifneq ($(strip $(MAX_CYCLES)),)
RUN_ARGS += --max-cycles "$(MAX_CYCLES)"
endif

ifeq ($(RANDOM_START),1)
EFFECTIVE_RANDOM_START_SEED :=
ifneq ($(value FROST_RANDOM_START_VERILATOR_SEED),)
override EFFECTIVE_RANDOM_START_SEED := $(call validate_var_uint_range,FROST_RANDOM_START_VERILATOR_SEED,1,2147483647)
ifeq ($(EFFECTIVE_RANDOM_START_SEED),)
$(error FROST_RANDOM_START_VERILATOR_SEED must be an integer in 1..2147483647 (got '$(value FROST_RANDOM_START_VERILATOR_SEED)'))
endif
else ifneq ($(value FROST_RANDOM_START_SEED),)
ifneq ($(filter-out clean stage-app,$(or $(MAKECMDGOALS),run)),)
override export _FROST_MAKE_VAL = $(value FROST_RANDOM_START_SEED)
override EFFECTIVE_RANDOM_START_SEED := $(shell python3 -c 'import os, random; s = os.environ.get("_FROST_MAKE_VAL", "").strip(); print(random.Random(s).randint(1, 2**31 - 1) if s else "", end="")')
unexport _FROST_MAKE_VAL
override undefine _FROST_MAKE_VAL
endif
endif
ifneq ($(EFFECTIVE_RANDOM_START_SEED),)
RUN_ARGS += +verilator+rand+reset+2 +verilator+seed+$(EFFECTIVE_RANDOM_START_SEED)
else ifeq ($(findstring +verilator+rand+reset,$(EXTRA_RUN_ARGS)),)
RUN_ARGS += +verilator+rand+reset+2
endif
endif

ifeq ($(EFFECTIVE_RUNTIME_DDR),1)
ifneq ($(strip $(FROST_DDR_PROFILE_ARGS)),)
ifneq ($(DDR_EXPLICIT_RUNTIME_KNOBS),)
$(error Pass either FROST_DDR_PROFILE_ARGS or individual DDR_MODEL_STRESS/MAX_STALL/WATCHDOG/SEED_* variables, not both)
endif
endif
ifneq ($(strip $(FROST_DDR_TIMING_ARGS)),)
RUN_ARGS += $(patsubst -G%,+%,$(FROST_DDR_TIMING_ARGS))
endif
ifneq ($(strip $(FROST_DDR_PROFILE_ARGS)),)
RUN_ARGS += $(FROST_DDR_PROFILE_ARGS)
endif
ifneq ($(DDR_MODEL_STRESS_CHECK),)
RUN_ARGS += +ddr_stress=$(DDR_MODEL_STRESS_CHECK)
endif
ifneq ($(DDR_MODEL_MAX_STALL_CHECK),)
RUN_ARGS += +ddr_max_stall=$(DDR_MODEL_MAX_STALL_CHECK)
endif
ifneq ($(DDR_MODEL_WATCHDOG_CHECK),)
RUN_ARGS += +ddr_watchdog=$(DDR_MODEL_WATCHDOG_CHECK)
endif
ifneq ($(DDR_MODEL_SEED_RD_CHECK),)
RUN_ARGS += +ddr_rd_seed=$(DDR_MODEL_SEED_RD_CHECK)
endif
ifneq ($(DDR_MODEL_SEED_WR_CHECK),)
RUN_ARGS += +ddr_wr_seed=$(DDR_MODEL_SEED_WR_CHECK)
endif
ifneq ($(DDR_MODEL_SEED_AR_CHECK),)
RUN_ARGS += +ddr_ar_seed=$(DDR_MODEL_SEED_AR_CHECK)
endif
ifneq ($(DDR_MODEL_SEED_AW_CHECK),)
RUN_ARGS += +ddr_aw_seed=$(DDR_MODEL_SEED_AW_CHECK)
endif
ifneq ($(DDR_MODEL_SEED_W_CHECK),)
RUN_ARGS += +ddr_w_seed=$(DDR_MODEL_SEED_W_CHECK)
endif
endif

ifneq ($(strip $(EXTRA_RUN_ARGS)),)
RUN_ARGS += $(EXTRA_RUN_ARGS)
endif

.PHONY: run build stage-app clean FORCE

run: build stage-app
	"$(MODEL_BIN)" $(RUN_ARGS)

build: $(MODEL_BIN)

FORCE:

$(CONFIG_STAMP): FORCE
	@mkdir -p "$(MODEL_DIR)"
	@tmp=$(call shell_quote,$@).$$$$.tmp; \
	printf '%s\n' $(call shell_quote,$(EFFECTIVE_MODEL_CONFIG)) > "$$tmp"; \
	if cmp -s "$$tmp" $(call shell_quote,$@); then \
		rm -f "$$tmp"; \
	else \
		mv "$$tmp" $(call shell_quote,$@); \
	fi

-include $(MODEL_DIR)/Vtop__ver.d

MTASK_ID_FIXER := $(ROOT)/hw/sim/fix_verilator_mtask_ids.py

$(MODEL_DIR)/Vtop.mk: $(ROOT)/hw/sim/native/frost_native.vlt $(RANDOM_START_VLT) $(ROOT)/hw/rtl/frost.f $(ROOT)/hw/sim/ddr_line_monitor.sv $(CONFIG_STAMP) $(MTASK_ID_FIXER)
	@mkdir -p "$(MODEL_DIR)"
	@if [ -n "$(filter $(CONFIG_STAMP),$?)" ]; then \
		rm -f "$(MODEL_DIR)"/*.o "$(MODEL_DIR)"/*.a "$(MODEL_DIR)"/*.d "$(MODEL_DIR)"/*.gch "$(MODEL_DIR)/Vtop.mk" "$(MODEL_DIR)/frost-native"; \
	fi
	verilator -j "$(NUMBER_OF_CPU_CORES)" $(VERILATOR_FLAGS) "$(ROOT)/hw/sim/native/main.cpp" "$(ROOT)/hw/sim/sim_assertions.cpp"
ifneq ($(THREADS),1)
	python3 "$(MTASK_ID_FIXER)" "$(MODEL_DIR)"
endif
	@touch "$(MODEL_DIR)/Vtop.mk"

ifeq ($(SAVABLE),1)
# Embed the actual source contents (including local edits) and elaboration
# options. Regenerate after Verilation so the dependency list includes all
# RTL, nested file lists, includes and any extra Verilator inputs.
$(CHECKPOINT_BUILD): $(MODEL_DIR)/Vtop.mk $(CONFIG_STAMP) $(CHECKPOINT_SERIALIZERS) FORCE
	@set -euo pipefail; \
	tmp=$$(mktemp "$@.XXXXXX"); \
	trap 'rm -f "$$tmp"' EXIT; \
	deps=$$(sed 's/^[^:]*: //' "$(MODEL_DIR)/Vtop__ver.d"); \
	test -n "$$deps"; \
	source_hash=$$(sha256sum "$(ROOT)"/hw/sim/native/{Makefile,main.cpp,coremark_report.h,spi_flash_peer.h} \
		"$(CHECKPOINT_SERIALIZERS)" "$(ROOT)/hw/sim/sim_assertions.cpp" \
		"$(MTASK_ID_FIXER)" $$deps | sha256sum | cut -d' ' -f1); \
	model_hash=$$(sha256sum "$(CONFIG_STAMP)" | cut -d' ' -f1); \
	printf '#define FROST_SOURCE_SHA256 "%s"\n#define FROST_MODEL_SHA256 "%s"\n' \
		"$$source_hash" "$$model_hash" > "$$tmp"; \
	if ! cmp -s "$$tmp" "$@"; then mv "$$tmp" "$@"; fi
endif

NATIVE_MAKE_ARGS := \
	CXX="$(NATIVE_CXX)" \
	LINK="$(NATIVE_CXX)" \
	OPT_FAST="$(CXX_OPT_FAST)" \
	OPT_SLOW="$(CXX_OPT_SLOW)" \
	OPT_GLOBAL="$(CXX_OPT_GLOBAL)"
ifeq ($(NATIVE_CXX_IS_CLANG),1)
# Clang reads the precompiled header with -include-pch and a .gch suffix.
NATIVE_MAKE_ARGS += \
	CFG_CXXFLAGS_PCH_I=-include-pch \
	CFG_GCH_IF_CLANG=.gch
endif

$(MODEL_DIR)/native_warnings.mk: $(ROOT)/hw/sim/native/Makefile
	@mkdir -p "$(MODEL_DIR)"
	@printf '%s\n' 'main.o sim_assertions.o: override CPPFLAGS := $$(subst -I$$(VERILATOR_ROOT)/include,-isystem $$(VERILATOR_ROOT)/include,$$(CPPFLAGS)) -Wall -Wextra' > '$@'

$(MODEL_BIN): $(MODEL_DIR)/Vtop.mk $(MODEL_DIR)/native_warnings.mk $(CHECKPOINT_BUILD) $(ROOT)/hw/sim/native/main.cpp $(ROOT)/hw/sim/native/coremark_report.h $(ROOT)/hw/sim/native/spi_flash_peer.h $(ROOT)/hw/sim/sim_assertions.cpp
	$(MAKE) -C "$(MODEL_DIR)" -f Vtop.mk -f native_warnings.mk -j"$(NUMBER_OF_CPU_CORES)" \
		$(NATIVE_MAKE_ARGS)

stage-app:
	@set -euo pipefail; \
	python3 "$(ROOT)/sw/apps/compile_app.py" "$(APP)" --native --mem-config "$(MEM_CONFIG)"; \
	app_dir="$$(python3 -c 'import sys; sys.path.insert(0, "$(ROOT)/sw/apps"); from software_registry import app_build_directory_name; print(app_build_directory_name(sys.argv[1]))' "$(APP)")"; \
	mkdir -p "$(APP_STAGE_DIR)"; \
	cp -f "$(ROOT)/sw/apps/$$app_dir/sw.mem" "$(APP_STAGE_DIR)/sw.mem"; \
	cp -f "$(ROOT)/sw/apps/$$app_dir/sw64.mem" "$(APP_STAGE_DIR)/sw64.mem"; \
	cp -f "$(ROOT)/sw/apps/$$app_dir/sw_ddr.mem" "$(APP_STAGE_DIR)/sw_ddr.mem"

clean:
	rm -rf "$(SIM_BUILD)"
