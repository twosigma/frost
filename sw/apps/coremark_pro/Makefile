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

# ============================================================================
# FROST bare-metal build of the EEMBC CoreMark-PRO workloads.
#
#   make WORKLOAD=<name>
#
# builds the standard images for the selected workload.
#
# Simulation uses small verified datasets, selected through pgo_training_run
# for most workloads.
# cjpeg and zip instead use FROST wrappers with small generated inputs, and
# linear_alg's preset 5 comes from frost_linpack_tiny_f32.c. See the
# per-workload notes below and frost_mith_main.c.
#
# Hardware builds pass COREMARK_PRO_OFFICIAL=1 and COREMARK_PRO_RUN_ARGS:
# "-v0 -iN" for performance or "-v1" for verification. Both leave
# pgo_training_run off. The submission sweep sets COREMARK_PRO_SUBMISSION
# to use the full upstream link lists and a direct call into MITH.
#
# COREMARK_PRO_CACHE_COUNTERS=1 takes a profiling-counter snapshot at each
# end of MITH's timed region and prints the cache counters' deltas before
# the result marker, as one FROST_CACHE_COUNTERS line (al_frost.c). The
# loader passes it through from the environment. It needs a core built with
# the profiling counters, and adds code to the image.
#
# verify_output forces one outer iteration (mith_main_loop in mith_lib.c).
# Size simulation runs through the preset, not the iteration count.
#
# ----------------------------------------------------------------------------
# Header shadowing. Read this before editing the include paths.
#
# MITH and workloads need full system-header declarations. Compile them
# without sw/lib/include, which would shadow string.h, stdlib.h, and others.
# FROST libc and al_frost.c compile separately with -I../../lib/include.
# Link their definitions with the MITH objects and the toolchain's math code.
# ============================================================================

# --- Workload / run selection ----------------------------------------------
WORKLOAD ?= core
COREMARK_PRO_RUN_ARGS ?=
COREMARK_PRO_OFFICIAL ?= 0
COREMARK_PRO_SUBMISSION ?= 0
COREMARK_PRO_TRACE ?= 0
COREMARK_PRO_CACHE_COUNTERS ?= 0
FROST_MALLOC_DISABLE_FREE ?= 0
FROST_MALLOC_GUARD_FREE ?= 0
FROST_MALLOC_EVICT_FREE ?= 0
FROST_MALLOC_EVICT_L0_DEPTH ?= 512
FROST_MEMORY_FENCE_WRITES ?= 0

# --- Toolchain -------------------------------------------------------------
RISCV_PREFIX ?= riscv64-linux-
CC      := $(RISCV_PREFIX)gcc
OBJCOPY := $(RISCV_PREFIX)objcopy
OBJDUMP := $(RISCV_PREFIX)objdump
SIZE    := $(RISCV_PREFIX)size
NM      := $(RISCV_PREFIX)nm

# --- CoreMark-PRO source (git submodule) -----------------------------------
# Pinned submodule, relative to this Makefile. Override with
# make CMP_DIR=/abs/path/to/coremark-pro.
CMP_DIR ?= coremark-pro

# --- FROST target architecture / ABI (see arch.mk) --------------------------
include ../../common/arch.mk
ARCH := $(FROST_XLEN_PREFIX)imafdc_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause
ABI  := $(FROST_FP_ABI)
# medlow cannot form the positive 0x8xxx_xxxx DDR addresses at lp64, so use
# medany, as common.mk's FROST_CMODEL does.
FROST_CMODEL := -mcmodel=medany

# clock_gettime() converts cycles with this frequency; board flows override it.
# A lower simulation clock lets short runs exceed MITH's 1 ms timer granularity.
FPGA_CPU_CLK_FREQ ?= 30000000

# Share optimization flags across translation units and the link. CoreMark-PRO's
# README "Run Rules" allows build options if applied uniformly and disclosed
# with published scores. Override with make OPT_LEVEL=-O2 for comparisons.
OPT_LEVEL ?= -O3

# Source-debug profile for every workload, libc shim, startup and final link.
# Debug runs are diagnostic; their timings are not the normal score profile.
FROST_DEBUG ?= 0
override FROST_DEBUG_FLAGS :=
ifeq ($(FROST_DEBUG),1)
override OPT_LEVEL := -Og
override FROST_DEBUG_FLAGS := -Og -g3 -fno-unroll-loops -fno-unroll-all-loops -fno-omit-frame-pointer
else ifneq ($(FROST_DEBUG),0)
$(error FROST_DEBUG must be 0 or 1)
endif

# Base flags shared by every translation unit and the final link.
# -falign-loops=4: FROST's fetch is sensitive to a loop's 2-byte phase; this
# restores the loop starts GCC 15.3 produced for radix2, linear_alg and loops.
BASE_FLAGS := -march=$(ARCH) -mabi=$(ABI) $(FROST_CMODEL) $(OPT_LEVEL) \
              -nostdlib -nostartfiles -ffreestanding \
              -static -fno-pie -no-pie -fno-stack-protector \
              -ffunction-sections -fdata-sections -fno-strict-aliasing \
              -falign-loops=4 \
              -DCOREMARK_PRO_TRACE=$(COREMARK_PRO_TRACE)

# ============================================================================
# Per-workload configuration.
#
# Each workload sets:
#   WL_DIR      : workload subdir under $(CMP_DIR)/workloads
#   WL_BENCH    : list of $(CMP_DIR)-relative benchmark source files (kernel +
#                 dataset + any libraries) to compile into the image
#   WL_INC      : extra include dirs (benchmark dirs, dataset dir, lib dirs)
#   WL_DEFINES  : extra -D defines required by the benchmark/library
#   WL_PGO      : 1 -> FROST main() sets pgo_training_run=1 to select the
#                 benchmark's smallest verified preset; 0 -> leave it off
#                 (official builds, and the cjpeg and zip simulation wrappers,
#                 which supply their own input).
#
# The workload's main() (WORKLOAD_SRC, normally
# $(CMP_DIR)/workloads/$(WL_DIR)/$(WORKLOAD).c) is renamed to cmp_workload_main
# with -Dmain (see the rules below).
# ============================================================================

# Shorthands for the benchmark subtrees.
B := benchmarks
F := benchmarks/fp

ifeq ($(WORKLOAD),core)
  WL_DIR   := core
  WL_BENCH := \
      $(B)/core/core_list_join.c \
      $(B)/core/core_matrix.c \
      $(B)/core/core_mith.c \
      $(B)/core/core_state.c \
      $(B)/core/core_util.c \
      $(B)/core/core_portme.c
  WL_INC     := -I$(CMP_DIR)/$(B)/core
  WL_DEFINES :=
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),cjpeg-rose7-preset)
  # consumer_v2/cjpeg = libjpeg compressor driven by the MITH "lite" harness.
  # Official builds use the Rose256 preset, whose image requires DDR.
  # Simulation builds use frost_cjpeg_tiny.c, which feeds the upstream cjpeg
  # compressor a tiny generated BMP and CRC-checks the result.
  WL_DIR   := cjpeg-rose7-preset
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    MEM_CONFIG ?= ddr
    ifeq ($(MEM_CONFIG),bram)
      $(error Official cjpeg requires DDR (MEM_CONFIG=ddr))
    endif
    WL_BENCH := \
        $(B)/consumer_v2/cjpeg/bmark_lite.c \
        $(B)/consumer_v2/cjpeg/bm_lib.c \
        $(B)/consumer_v2/cjpeg/cdjpeg.c \
        $(B)/consumer_v2/cjpeg/cjpeg.c \
        $(B)/consumer_v2/cjpeg/filedata.c \
        $(B)/consumer_v2/cjpeg/jcapimin.c \
        $(B)/consumer_v2/cjpeg/jcapistd.c \
        $(B)/consumer_v2/cjpeg/jccoefct.c \
        $(B)/consumer_v2/cjpeg/jccolor.c \
        $(B)/consumer_v2/cjpeg/jcdctmgr.c \
        $(B)/consumer_v2/cjpeg/jchuff.c \
        $(B)/consumer_v2/cjpeg/jcinit.c \
        $(B)/consumer_v2/cjpeg/jcmainct.c \
        $(B)/consumer_v2/cjpeg/jcmarker.c \
        $(B)/consumer_v2/cjpeg/jcmaster.c \
        $(B)/consumer_v2/cjpeg/jcomapi.c \
        $(B)/consumer_v2/cjpeg/jcparam.c \
        $(B)/consumer_v2/cjpeg/jcprepct.c \
        $(B)/consumer_v2/cjpeg/jcsample.c \
        $(B)/consumer_v2/cjpeg/jdatadst.c \
        $(B)/consumer_v2/cjpeg/jerror.c \
        $(B)/consumer_v2/cjpeg/jfdctint.c \
        $(B)/consumer_v2/cjpeg/jmemansi.c \
        $(B)/consumer_v2/cjpeg/jmemmgr.c \
        $(B)/consumer_v2/cjpeg/jutils.c \
        $(B)/consumer_v2/cjpeg/rdbmp.c \
        $(B)/consumer_v2/cjpeg/data/Rose256_bmp.c
    WL_DEFINES := -DUSE_PRESET=1 -DSELECT_PRESET_ID=1
  else
    WORKLOAD_SRC := frost_cjpeg_tiny.c
    WL_BENCH := \
        $(B)/consumer_v2/cjpeg/bm_lib.c \
        $(B)/consumer_v2/cjpeg/cdjpeg.c \
        $(B)/consumer_v2/cjpeg/cjpeg.c \
        $(B)/consumer_v2/cjpeg/jcapimin.c \
        $(B)/consumer_v2/cjpeg/jcapistd.c \
        $(B)/consumer_v2/cjpeg/jccoefct.c \
        $(B)/consumer_v2/cjpeg/jccolor.c \
        $(B)/consumer_v2/cjpeg/jcdctmgr.c \
        $(B)/consumer_v2/cjpeg/jchuff.c \
        $(B)/consumer_v2/cjpeg/jcinit.c \
        $(B)/consumer_v2/cjpeg/jcmainct.c \
        $(B)/consumer_v2/cjpeg/jcmarker.c \
        $(B)/consumer_v2/cjpeg/jcmaster.c \
        $(B)/consumer_v2/cjpeg/jcomapi.c \
        $(B)/consumer_v2/cjpeg/jcparam.c \
        $(B)/consumer_v2/cjpeg/jcprepct.c \
        $(B)/consumer_v2/cjpeg/jcsample.c \
        $(B)/consumer_v2/cjpeg/jdatadst.c \
        $(B)/consumer_v2/cjpeg/jerror.c \
        $(B)/consumer_v2/cjpeg/jfdctint.c \
        $(B)/consumer_v2/cjpeg/jmemansi.c \
        $(B)/consumer_v2/cjpeg/jmemmgr.c \
        $(B)/consumer_v2/cjpeg/jutils.c \
        $(B)/consumer_v2/cjpeg/rdbmp.c
    WL_DEFINES :=
  endif
  WL_INC := -I$(CMP_DIR)/$(B)/consumer_v2/cjpeg \
            -I$(CMP_DIR)/$(B)/consumer_v2/cjpeg/data
  WL_PGO     := 0

else ifeq ($(WORKLOAD),linear_alg-mid-100x100-sp)
  # fp/linpack, single precision. pgo_training_run picks preset 5 (n=50),
  # smaller than the workload default preset 4 (n=100). SNR-verified per pass.
  WL_DIR   := linear_alg-mid-100x100-sp
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_BENCH := \
        $(F)/linpack/linpack.c \
        $(F)/linpack/ref/inputs_f32.c
  else
    # Simulation builds take preset 5 from frost_linpack_tiny_f32.c instead:
    # n=10, ntimes=1.
    WL_BENCH := \
        $(F)/linpack/linpack.c \
        ../frost_linpack_tiny_f32.c
  endif
  WL_INC     := -I$(CMP_DIR)/$(F)/linpack
  WL_DEFINES := -DUSE_FP32 -DSP=1
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),loops-all-mid-10k-sp)
  # fp/loops, single precision. pgo_training_run picks preset 4 (32-element
  # dataset), far smaller than the workload default preset 1 (10k). All 25 loop
  # kernels still run and are SNR-verified per pass. Every dataset file is
  # linked (init_preset_0..7 are all called), but the 32-element set is tiny.
  WL_DIR   := loops-all-mid-10k-sp
  WL_BENCH := \
      $(F)/loops/loops.c \
      $(F)/loops/ref-sp/32.c \
      $(F)/loops/ref-sp/100.c \
      $(F)/loops/ref-sp/1k.c \
      $(F)/loops/ref-sp/10k.c \
      $(F)/loops/ref-sp/100k.c \
      $(F)/loops/ref-sp/1kdot.c \
      $(F)/loops/ref-sp/10kdot.c \
      $(F)/loops/ref-sp/100kdot.c
  WL_INC     := -I$(CMP_DIR)/$(F)/loops
  WL_DEFINES := -DUSE_FP32 -DSP=1
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),nnet_test)
  # fp/nnet. Official CoreMark-PRO uses double precision with fp/nnet/ref/*.c.
  # The default simulation path uses single precision ref-sp data so cocotb
  # stays small and fast.
  WL_DIR   := nnet_test
  WL_INC     := -I$(CMP_DIR)/$(F)/nnet
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_BENCH := \
        $(F)/nnet/nnet.c \
        $(F)/nnet/ref/letters.c \
        $(F)/nnet/ref/1letter.c
    WL_DEFINES := -DUSE_FP64=1
    WL_PGO     := 0
  else
    WL_BENCH := \
        $(F)/nnet/nnet.c \
        $(F)/nnet/ref-sp/letters.c \
        $(F)/nnet/ref-sp/1letter.c
    WL_DEFINES := -DUSE_FP32=1 -DSP=1
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),parser-125k)
  # darkmark/parser (ezxml). pgo_training_run picks preset 2 (~414-byte XML),
  # vs the workload default preset 0 (~125k). The XML is generated on the fly,
  # so no large data tables land in ROM. CRC-verified per pass.
  WL_DIR   := parser-125k
  WL_BENCH := \
      $(B)/darkmark/parser/parser.c \
      $(B)/darkmark/parser/ezxml.c
  WL_INC     := -I$(CMP_DIR)/$(B)/darkmark/parser
  WL_DEFINES := -DEZXML_NOMMAP=1
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),radix2-big-64k)
  # fp/fft_radix2 (double precision). The official build links the 65536-point
  # reference (data3_big.c, ~786 KB) and runs preset 3. pgo_training_run forces
  # preset index 0, so the simulation build links preset 0's reference (2K.c,
  # N=2048) plus fake_0.c (empty init_preset_1..9): a real 2048-point FFT,
  # SNR-verified against the matching reference, at a fraction of the ROM and
  # cycle cost.
  WL_DIR   := radix2-big-64k
  WL_INC     := -I$(CMP_DIR)/$(F)/fft_radix2
  WL_DEFINES := -DUSE_FP64
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_BENCH := \
        $(F)/fft_radix2/fft_radix2.c \
        $(F)/fft_radix2/ref/data3_big.c \
        $(F)/preset/fake_3.c
    WL_PGO     := 0
  else
    WL_BENCH := \
        $(F)/fft_radix2/fft_radix2.c \
        $(F)/fft_radix2/ref/2K.c \
        $(F)/preset/fake_0.c
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),sha-test)
  # darkmark/sha = SHA-256. pgo_training_run picks preset 2 (128-byte input,
  # known digest), vs the workload default preset 0 (1 MiB). The presets are
  # inline tables in shabench.c. Digest compared per pass.
  WL_DIR   := sha-test
  WL_BENCH := \
      $(B)/darkmark/sha/sha256.c \
      $(B)/darkmark/sha/shabench.c
  WL_INC     := -I$(CMP_DIR)/$(B)/darkmark/sha
  WL_DEFINES :=
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_PGO     := 1
  endif

else ifeq ($(WORKLOAD),zip-test)
  # darkmark/zip = zlib 1.2.8 deflate. The official build runs the workload
  # default preset 0 (~1 MiB). Even upstream's 1000-byte PGO preset 4 is slow
  # under zlib's default settings, so simulation builds use
  # frost_zip_darkmark_sim.c: a 100-byte input with zlib built FASTEST. The
  # input is generated on the fly. CRC-verified per pass.
  ZLIB := $(B)/darkmark/zip/zlib-1.2.8
  WL_DIR   := zip-test
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_BENCH := \
        $(B)/darkmark/zip/zip_darkmark.c \
        $(ZLIB)/adler32.c \
        $(ZLIB)/crc32.c \
        $(ZLIB)/deflate.c \
        $(ZLIB)/infback.c \
        $(ZLIB)/inffast.c \
        $(ZLIB)/inflate.c \
        $(ZLIB)/inftrees.c \
        $(ZLIB)/trees.c \
        $(ZLIB)/zutil.c \
        $(ZLIB)/compress.c \
        $(ZLIB)/uncompr.c \
        $(ZLIB)/gzclose.c \
        $(ZLIB)/gzlib.c
  else
    # frost_zip_darkmark_sim.c wraps zip_darkmark.c; FASTEST is set below.
    WL_BENCH := \
        ../frost_zip_darkmark_sim.c \
        $(ZLIB)/adler32.c \
        $(ZLIB)/crc32.c \
        $(ZLIB)/deflate.c \
        $(ZLIB)/infback.c \
        $(ZLIB)/inffast.c \
        $(ZLIB)/inflate.c \
        $(ZLIB)/inftrees.c \
        $(ZLIB)/trees.c \
        $(ZLIB)/zutil.c \
        $(ZLIB)/compress.c \
        $(ZLIB)/uncompr.c \
        $(ZLIB)/gzclose.c \
        $(ZLIB)/gzlib.c
  endif
  WL_INC     := -I$(CMP_DIR)/$(B)/darkmark/zip -I$(CMP_DIR)/$(ZLIB)
  WL_DEFINES := -DMITH_MEMORY_ONLY_VERSION=1 -DZLIB_COMPAT_ALL -DZLIB_ANSI
  ifeq ($(COREMARK_PRO_OFFICIAL),1)
    WL_PGO     := 0
  else
    WL_DEFINES += -DFASTEST
    WL_PGO     := 0
  endif

else
  $(error Unknown WORKLOAD '$(WORKLOAD)'. Valid: core cjpeg-rose7-preset \
    linear_alg-mid-100x100-sp loops-all-mid-10k-sp nnet_test parser-125k \
    radix2-big-64k sha-test zip-test)
endif

# --- MITH / workload configuration defines ---------------------------------
# HOST_EXAMPLE_CODE=1 : the !HOST_EXAMPLE_CODE paths in th_al.c are #error
#                       stubs, so the host path is the one to compile.
#                       al_frost.c routes its host functions to FROST hardware.
# FAKE_FILEIO=1       : these workloads use no real files (parser and zip
#                       generate their input in memory). This collapses
#                       al_file.c to trivial stubs and removes the stdio
#                       dependency. It is upstream's bare-metal option
#                       (util/make/fakeio.mak).
# NO_ALIGNED_ALLOC    : maps the malloc_aligned() macro behind
#                       th_aligned_malloc() to plain malloc() (16-byte aligned,
#                       whatever alignment was requested), avoiding a
#                       posix_memalign() dependency in th_lib.c.
# USE_SINGLE_CONTEXT=1: no pthreads, single context, so al_smp.c is skipped.
# USE_TH_PRINTF=0     : route th_printf -> al_printf -> vprintf (the FROST
#                       shim).
# EE_SIZEOF_* / EE_PTR_ALIGN describe the target ABI to the mith harness
# (buffer sizing); they must match lp64d.
MITH_ABI_DEFINES := -DEE_SIZEOF_INT=4 -DEE_SIZEOF_LONG=8 \
                    -DEE_SIZEOF_PTR=8 -DEE_PTR_ALIGN=8
MITH_DEFINES := -DHOST_EXAMPLE_CODE=1 \
                -DFAKE_FILEIO=1 \
                -DNO_ALIGNED_ALLOC \
                -DUSE_SINGLE_CONTEXT=1 \
                -DUSE_TH_PRINTF=0 \
                -DNDEBUG \
                $(MITH_ABI_DEFINES) \
                -DFPGA_CPU_CLK_FREQ=$(FPGA_CPU_CLK_FREQ) \
                -DUART_PRINTF_ENABLE_FLOAT=1

# GCC 15 defaults to C23, where implicit declarations and int<->ptr conversions
# are hard errors. The MITH AL and several benchmark kernels use POSIX
# prototypes and K&R idioms they expect the system to supply, so build them as
# gnu11, downgrade those diagnostics to warnings and silence them with -w.
# EEMBC's own gcc*.mak files build this era of code as gnu99, and the user
# guide's errata appendix lists the surviving warnings as expected and safe to
# ignore. GCC 14 and later also promote -Wincompatible-pointer-types and
# -Wint-conversion to errors that -w does not downgrade, so those get their own
# -Wno-error= flags.
MITH_COMPAT := -std=gnu11 -w -fsigned-char \
               -Wno-implicit-function-declaration \
               -Wno-int-conversion -Wno-implicit-int \
               -Wno-error=incompatible-pointer-types \
               -Wno-error=int-conversion \
               -Wno-error=implicit-function-declaration

# Keep -ffreestanding for the bare-metal port, but still let FP benchmark code
# use hardware sqrt instructions instead of tail-calling libc's software sqrt.
MITH_MATH_BUILTINS := -fno-math-errno \
                      -Dsqrtf=__builtin_sqrtf -Dsqrt=__builtin_sqrt

# Match the default upstream kernel makefiles, including the CRC table,
# the extra JPEG training object (unused) and every FFT reference table.
# The full tables require DDR execution. Use microsecond ticks so even a
# single verification iteration can span a thousand timer ticks.
ifeq ($(COREMARK_PRO_SUBMISSION),1)
  ifneq ($(COREMARK_PRO_OFFICIAL):$(MEM_CONFIG):$(COREMARK_PRO_CACHE_COUNTERS),1:ddr:0)
    $(error Submission requires hardware datasets, DDR and no cache counters)
  endif
  ifeq ($(WORKLOAD),core)
    WL_DEFINES += -DUSE_CRC_TABLE=1
  else ifeq ($(WORKLOAD),cjpeg-rose7-preset)
    WL_BENCH += $(B)/consumer_v2/cjpeg/data/goose_bmp.c
  else ifeq ($(WORKLOAD),radix2-big-64k)
    WL_BENCH := $(F)/fft_radix2/fft_radix2.c \
                $(addprefix $(F)/fft_radix2/ref/,2K.c 4K.c 32K.c data3_big.c data4_mid.c data5_small.c)
  endif
  BASE_FLAGS += -Wall
  MITH_COMPAT := $(filter-out -w,$(MITH_COMPAT))
  MITH_MATH_BUILTINS :=
  MITH_DEFINES += -DTIMER_RES_DIVIDER=1000
endif

# MITH and workload include paths only. No FROST lib headers here. See the
# header-shadowing note at the top.
MITH_INC := -I$(CMP_DIR)/mith/include \
            -I$(CMP_DIR)/mith/al/include \
            -I$(CMP_DIR)/workloads/$(WL_DIR) \
            $(WL_INC)

MITH_CFLAGS := $(BASE_FLAGS) $(MITH_COMPAT) $(MITH_MATH_BUILTINS) \
               $(MITH_DEFINES) $(WL_DEFINES) $(MITH_INC)

# --- FROST libc / shim compile flags (isolated, FROST headers) -------------
LIB_DIR  := ../../lib
FROST_CFLAGS := $(BASE_FLAGS) -I$(LIB_DIR)/include \
                -DFPGA_CPU_CLK_FREQ=$(FPGA_CPU_CLK_FREQ) \
                -DUART_PRINTF_ENABLE_FLOAT=1 \
                -DFROST_MALLOC_DISABLE_FREE=$(FROST_MALLOC_DISABLE_FREE) \
                -DFROST_MALLOC_EVICT_L0_DEPTH=$(FROST_MALLOC_EVICT_L0_DEPTH) \
                -DFROST_MALLOC_GUARD_FREE=$(FROST_MALLOC_GUARD_FREE) \
                -DFROST_MALLOC_EVICT_FREE=$(FROST_MALLOC_EVICT_FREE) \
                -DFROST_MEMORY_FENCE_WRITES=$(FROST_MEMORY_FENCE_WRITES) \
                -DCOREMARK_PRO_CACHE_COUNTERS=$(COREMARK_PRO_CACHE_COUNTERS)

# The counter snapshots wrap MITH's timer start and stop: mith_lib.c alone
# calls al_frost.c's wrappers in their place (see the mith_lib.o rule).
ifeq ($(COREMARK_PRO_CACHE_COUNTERS),1)
MITH_TIMER_RENAMES := -Dal_signal_start=frost_coremark_pro_signal_start \
                      -Dal_signal_finished=frost_coremark_pro_signal_finished
else ifeq ($(COREMARK_PRO_CACHE_COUNTERS),0)
MITH_TIMER_RENAMES :=
else
$(error COREMARK_PRO_CACHE_COUNTERS must be 0 or 1)
endif

# FROST interpose: passes the chosen pgo flag and argv string (see
# frost_mith_main.c). Hardware builds set the argv string through
# COREMARK_PRO_RUN_ARGS.
INTERPOSE_CFLAGS := $(MITH_CFLAGS) -DCMP_PGO_TRAINING=$(WL_PGO) \
                    '-DCOREMARK_PRO_RUN_ARGS="$(COREMARK_PRO_RUN_ARGS)"'
ifeq ($(COREMARK_PRO_SUBMISSION),1)
  INTERPOSE_CFLAGS += -DCOREMARK_PRO_SUBMISSION=1
endif

# --- Linker / memory configuration -----------------------------------------
# MEM_CONFIG selects the linker and image split:
#   bram: link.ld puts the program in low BRAM, with heap and opt-in sections
#         in DDR. sw.mem holds BRAM; sw_ddr.mem holds the DDR sections.
#   ddr:  link_ddr.ld puts the program in DDR, with the stack in low BRAM.
#         sw.mem holds the ROM boot stub; sw_ddr.mem holds the program.
# DDR images use addresses relative to 0x8000_0000.
MEM_CONFIG ?= bram

ifeq ($(MEM_CONFIG),bram)
LINKER_SCRIPT      := ../../common/link.ld
DDR_BOOT_STUB      :=
# Only the opt-in cached-region sections go to the DDR image.
DDR_SPLIT_SECTIONS := .ddr_text .ddr_rodata .ddr_data
else ifeq ($(MEM_CONFIG),ddr)
LINKER_SCRIPT      := ../../common/link_ddr.ld
DDR_BOOT_STUB      := ../../common/crt0_ddr_boot.S
# Whole program is in DDR: split all loadable sections into the DDR image, so
# the low-BRAM sw.mem holds only the ROM boot stub and not a huge sparse image.
DDR_SPLIT_SECTIONS := .text .rodata .data .sdata .ddr_text .ddr_rodata .ddr_data
else
$(error MEM_CONFIG must be one of: bram, ddr (got '$(MEM_CONFIG)'))
endif

# The FP workloads (linpack, loops, nnet, radix2) call libm functions such as
# cos, sin, pow, and log10. Bootlin's musl keeps math in libc.a (its libm.a is
# an empty archive), so the group searches -lm and -lc after the FROST runtime
# objects. -lgcc supplies compiler runtime helpers. al_frost.c supplies the
# stdio, errno, and stack-check symbols, so Linux startup and TLS stay absent.
FROST_BAREMETAL_LIBS ?= -Wl,--start-group -lm -lc -lgcc -Wl,--end-group
LDFLAGS := $(BASE_FLAGS) -T $(LINKER_SCRIPT) -Wl,--gc-sections $(FROST_BAREMETAL_LIBS)
# The simulation's DDR backing, and below the capability tag table of an RVY
# design (common/ddr_layout.mk); unset keeps the script's 1 GiB window. The
# build configuration below records LDFLAGS, so a change of design relinks.
FROST_PRO_DDR_BYTES := $(call frost_default_window_bytes,$(FROST_SIM_DDR_BYTES))
ifneq ($(FROST_PRO_DDR_BYTES),)
LDFLAGS += -Wl,--defsym=__frost_ddr_usable_bytes=$(FROST_PRO_DDR_BYTES)
endif

# --- Source sets -----------------------------------------------------------
CRT0 := crt0_coremark_pro.S

# Workload wrapper (contains the per-workload main()).
WORKLOAD_SRC ?= $(CMP_DIR)/workloads/$(WL_DIR)/$(WORKLOAD).c

# Benchmark sources (kernel + dataset + libs), prefixed with $(CMP_DIR).
KERNEL_SRC := $(addprefix $(CMP_DIR)/,$(WL_BENCH))

# MITH harness sources.
MITH_SRC := \
    $(CMP_DIR)/mith/src/mith_lib.c \
    $(CMP_DIR)/mith/src/mith_workload.c \
    $(CMP_DIR)/mith/src/th_lib.c \
    $(CMP_DIR)/mith/src/th_getopt.c \
    $(CMP_DIR)/mith/src/th_rand.c \
    $(CMP_DIR)/mith/src/th_encode.c \
    $(CMP_DIR)/mith/src/th_math.c \
    $(CMP_DIR)/mith/src/th_bignum.c \
    $(CMP_DIR)/mith/src/md5.c

# MITH adaptation layer (single context: al_single + al_file, not al_smp).
MITH_AL_SRC := \
    $(CMP_DIR)/mith/al/src/th_al.c \
    $(CMP_DIR)/mith/al/src/al_single.c \
    $(CMP_DIR)/mith/al/src/al_file.c

# Every MITH/workload/benchmark source compiles to a flat <name>.o in this dir.
# vpath lets a single pattern rule find each source in its own subdir.
NON_WORKLOAD_MITH_SRC := $(KERNEL_SRC) $(MITH_SRC) $(MITH_AL_SRC)
ALL_MITH_SRC := $(WORKLOAD_SRC) $(NON_WORKLOAD_MITH_SRC)
MITH_OBJS    := $(WORKLOAD).o $(notdir $(NON_WORKLOAD_MITH_SRC:.c=.o))

# Search path for the pattern rule below: every directory holding a source built
# with the MITH flags. $(sort) also drops the duplicates.
vpath %.c $(sort $(dir $(ALL_MITH_SRC)))

# FROST libc objects, compiled in isolation with the FROST include path.
FROST_LIB_OBJS := \
    frostlib_uart.o \
    frostlib_string.o \
    frostlib_memory.o \
    frostlib_stdlib.o \
    frostlib_ctype.o \
    frostlib_sprintf.o

# FROST shims (also compiled with the FROST include path).
SHIM_OBJS := al_frost.o

# FROST-specific MITH interpose that emits the <<PASS>>/<<FAIL>> UART marker
# and selects the minimal preset (see frost_mith_main.c). Compiled with the
# MITH headers and types, not the FROST lib headers.
INTERPOSE_OBJS := frost_mith_main.o

COMPILED_OBJS := $(MITH_OBJS) $(INTERPOSE_OBJS) $(FROST_LIB_OBJS) $(SHIM_OBJS)
ALL_OBJS := $(CRT0) $(MITH_OBJS) $(INTERPOSE_OBJS) $(FROST_LIB_OBJS) $(SHIM_OBJS)
# The dependency fragments carry the repository's *.o build-artifact suffix so
# .gitignore already covers them, even though they hold Make rules rather than
# objects.
DEPENDENCY_FILES := $(addprefix .frost-deps-,$(COMPILED_OBJS))
BUILD_CONFIG_FILE := .frost-build-config.bin
# Capture the real Makefiles before the generated dependency fragments are
# included below; the fragments must not become cross-object prerequisites.
BUILD_MAKEFILES := $(MAKEFILE_LIST)

# --- Output files ----------------------------------------------------------
EXECUTABLE_ELF_FILE := sw.elf
VERILOG_HEX_FILE    := sw.mem
DWORD_HEX_FILE      := sw64.mem
RAW_BINARY_FILE     := sw.bin
VIVADO_BRAM_FILE    := sw.txt
DDR_HEX_FILE        := sw_ddr.mem
DDR_TXT_FILE        := sw_ddr.txt
DISASSEMBLY_FILE    := sw.S

# Shared objects depend on this stamp, rewritten only when configuration
# changes, so incremental builds cannot reuse another workload's defines.
EFFECTIVE_BUILD_CONFIG = WORKLOAD=$(WORKLOAD)|WORKLOAD_SRC=$(WORKLOAD_SRC)|COREMARK_PRO_RUN_ARGS=$(COREMARK_PRO_RUN_ARGS)|COREMARK_PRO_OFFICIAL=$(COREMARK_PRO_OFFICIAL)|COREMARK_PRO_TRACE=$(COREMARK_PRO_TRACE)|COREMARK_PRO_CACHE_COUNTERS=$(COREMARK_PRO_CACHE_COUNTERS)|FROST_MALLOC_DISABLE_FREE=$(FROST_MALLOC_DISABLE_FREE)|FROST_MALLOC_GUARD_FREE=$(FROST_MALLOC_GUARD_FREE)|FROST_MALLOC_EVICT_FREE=$(FROST_MALLOC_EVICT_FREE)|FROST_MEMORY_FENCE_WRITES=$(FROST_MEMORY_FENCE_WRITES)|CMP_DIR=$(CMP_DIR)|MEM_CONFIG=$(MEM_CONFIG)|FROST_DEBUG=$(FROST_DEBUG)|FPGA_CPU_CLK_FREQ=$(strip $(FPGA_CPU_CLK_FREQ))|FROST_DEBUG_FLAGS=$(FROST_DEBUG_FLAGS)|CC=$(CC)|OBJCOPY=$(OBJCOPY)|OBJDUMP=$(OBJDUMP)|ARCH=$(ARCH)|ABI=$(ABI)|BASE_FLAGS=$(BASE_FLAGS)|MITH_CFLAGS=$(MITH_CFLAGS)|FROST_CFLAGS=$(FROST_CFLAGS)|INTERPOSE_CFLAGS=$(INTERPOSE_CFLAGS)|LDFLAGS=$(LDFLAGS)|LINKER_SCRIPT=$(LINKER_SCRIPT)|DDR_BOOT_STUB=$(DDR_BOOT_STUB)|DDR_SPLIT_SECTIONS=$(DDR_SPLIT_SECTIONS)|ALL_MITH_SRC=$(ALL_MITH_SRC)|COMPILED_OBJS=$(COMPILED_OBJS)
shell_quote = '$(subst ','"'"',$(1))'

# --- Build targets ---------------------------------------------------------
.DEFAULT_GOAL := all
all: $(EXECUTABLE_ELF_FILE) $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) $(RAW_BINARY_FILE) \
     $(VIVADO_BRAM_FILE) $(DDR_HEX_FILE) $(DDR_TXT_FILE) $(DISASSEMBLY_FILE)

-include $(DEPENDENCY_FILES)

.PHONY: FORCE
FORCE:

$(BUILD_CONFIG_FILE): FORCE
	@tmp="$@.$$$$.tmp"; \
	printf '%s\n' $(call shell_quote,$(EFFECTIVE_BUILD_CONFIG)) > "$$tmp"; \
	if cmp -s "$$tmp" '$@'; then \
	    rm -f "$$tmp"; \
	else \
	    mv "$$tmp" '$@'; \
	fi

$(COMPILED_OBJS): $(BUILD_CONFIG_FILE) $(BUILD_MAKEFILES)

# FROST libc objects: compiled with the lib's own include path in isolation so
# the MITH sources never see the FROST headers (no header shadowing).
frostlib_%.o: $(LIB_DIR)/src/%.c
	$(CC) $(FROST_CFLAGS) $(FROST_DEBUG_FLAGS) -MMD -MP -MF '.frost-deps-$@' -c $< -o $@

# FROST shims (need csr.h / uart.h / sprintf.h from sw/lib).
al_frost.o: al_frost.c
	$(CC) $(FROST_CFLAGS) $(FROST_DEBUG_FLAGS) -MMD -MP -MF '.frost-deps-$@' -c $< -o $@

# Generic rule for every MITH / workload / benchmark / dataset / library
# source. vpath (above) resolves each <name>.c to its source directory.
%.o: %.c
	$(CC) $(MITH_CFLAGS) $(FROST_DEBUG_FLAGS) -MMD -MP -MF '.frost-deps-$@' -c $< -o $@

# Outside the submission sweep, rename mith_main() -> mith_main_real() so the
# FROST interpose (frost_mith_main.c) can wrap it. This explicit rule overrides
# the generic pattern for this translation unit alone, so the workload's
# mith_main() call site still resolves to the wrapper. MITH_TIMER_RENAMES
# likewise routes its timer start and stop through al_frost.c's counter
# snapshots when COREMARK_PRO_CACHE_COUNTERS=1.
ifneq ($(COREMARK_PRO_SUBMISSION),1)
mith_lib.o: $(CMP_DIR)/mith/src/mith_lib.c
	$(CC) $(MITH_CFLAGS) $(FROST_DEBUG_FLAGS) -Dmith_main=mith_main_real $(MITH_TIMER_RENAMES) -MMD -MP -MF '.frost-deps-$@' -c $< -o $@
endif

# The workload wrapper (WORKLOAD_SRC): rename its main() -> cmp_workload_main()
# so the FROST main() in frost_mith_main.c can select a simulation-friendly
# preset before running it. Explicit rule (overrides the generic pattern) so
# only the wrapper is renamed.
$(WORKLOAD).o: $(WORKLOAD_SRC)
	$(CC) $(MITH_CFLAGS) $(FROST_DEBUG_FLAGS) -Dmain=cmp_workload_main -MMD -MP -MF '.frost-deps-$@' -c $< -o $@

# FROST interpose (local source, needs the MITH headers and types). Provides the
# FROST main() and, outside submission mode, the mith_main() wrapper.
# CMP_PGO_TRAINING selects
# whether main() enables pgo_training_run (the minimal-preset selector).
frost_mith_main.o: frost_mith_main.c
	$(CC) $(INTERPOSE_CFLAGS) $(FROST_DEBUG_FLAGS) -MMD -MP -MF '.frost-deps-$@' -c $< -o $@

# Link everything. The libc definitions resolve from the FROST objects; the
# MITH code saw correct system-header declarations at compile time. The ddr
# config also links the ROM boot stub ($(DDR_BOOT_STUB), a .boot section that
# far-jumps to the DDR-resident _start); the bram config leaves it empty
# (crt0's _start already sits at 0x0).
$(EXECUTABLE_ELF_FILE): $(ALL_OBJS) $(DDR_BOOT_STUB) $(LINKER_SCRIPT) \
                        $(BUILD_CONFIG_FILE) $(BUILD_MAKEFILES)
	@set -e; \
	tmp='$@.tmp'; \
	trap 'rm -f "$$tmp"' 0 1 2 3 15; \
	$(CC) $(BASE_FLAGS) $(DDR_BOOT_STUB) $(CRT0) $(MITH_OBJS) $(INTERPOSE_OBJS) \
	      $(FROST_LIB_OBJS) $(SHIM_OBJS) $(LDFLAGS) $(FROST_DEBUG_FLAGS) -o "$$tmp"; \
	mv "$$tmp" '$@'

# Low BRAM image: everything not split out to the DDR image. The bram config
# excludes only the opt-in .ddr_* sections; the ddr config excludes the whole
# program, leaving just the ROM boot stub.
$(VERILOG_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O verilog --verilog-data-width 4 -R .comment -R .note.gnu.build-id \
	      $(addprefix -R ,$(DDR_SPLIT_SECTIONS)) $< $@

# Dword-paired image for the 64-bit data BRAM ($readmemh rows are dwords;
# hw/rtl/README.md "Data-tier bus contract"). Every loader keeps the 32-bit-word formats.
$(DWORD_HEX_FILE): $(VERILOG_HEX_FILE) ../../common/make_dword_mem.py
	python3 ../../common/make_dword_mem.py '$<' '$@'

$(RAW_BINARY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJCOPY) -O binary -R .comment -R .note.gnu.build-id \
	      $(addprefix -R ,$(DDR_SPLIT_SECTIONS)) $< $@

# Cached-region (DDR) image: the split-out sections, rebased so file offset 0 =
# CACHED_BASE (0x8000_0000). bram = only the opt-in .ddr_* sections; ddr = the
# whole program. Always exists (zero word fallback) so the behavioral DDR model
# / loader can unconditionally consume it.
$(DDR_HEX_FILE): $(EXECUTABLE_ELF_FILE)
	@set -e; \
	tmp="$@.$$$$.tmp"; \
	trap 'rm -f "$$tmp"' 0 1 2 3 15; \
	$(OBJCOPY) -O verilog --verilog-data-width 4 $(addprefix -j ,$(DDR_SPLIT_SECTIONS)) \
	      --change-addresses -0x80000000 '$<' "$$tmp"; \
	if [ ! -s "$$tmp" ]; then printf '00000000\n' > "$$tmp"; fi; \
	mv "$$tmp" '$@'

# DDR image for the JTAG loader: dense words from the region base, empty when
# nothing lives in the cached region. The loader skips empty files.
$(DDR_TXT_FILE): $(EXECUTABLE_ELF_FILE)
	@set -e; \
	bin_tmp="sw_ddr.bin.$$$$.tmp"; \
	txt_tmp="$@.$$$$.tmp"; \
	trap 'rm -f "$$bin_tmp" "$$txt_tmp"' 0 1 2 3 15; \
	$(OBJCOPY) -O binary $(addprefix -j ,$(DDR_SPLIT_SECTIONS)) '$<' "$$bin_tmp"; \
	if [ -s "$$bin_tmp" ]; then \
	    xxd -e -g4 -c4 "$$bin_tmp" | awk '{printf "%08x\n", strtonum("0x" $$2)}' > "$$txt_tmp"; \
	else \
	    : > "$$txt_tmp"; \
	fi; \
	mv "$$bin_tmp" sw_ddr.bin; \
	mv "$$txt_tmp" '$@'

$(VIVADO_BRAM_FILE): $(RAW_BINARY_FILE)
	xxd -e -g4 -c4 $< | awk '{printf "%08x\n", strtonum("0x" $$2)}' > $@

$(DISASSEMBLY_FILE): $(EXECUTABLE_ELF_FILE)
	$(OBJDUMP) -d $< > $@

size: $(EXECUTABLE_ELF_FILE)
	$(SIZE) $<

clean:
	$(RM) *.o $(EXECUTABLE_ELF_FILE) $(VERILOG_HEX_FILE) $(DWORD_HEX_FILE) \
	      $(RAW_BINARY_FILE) $(VIVADO_BRAM_FILE) \
	      $(DDR_HEX_FILE) $(DDR_TXT_FILE) sw_ddr.bin $(DISASSEMBLY_FILE) \
	      .frost-deps-*.o $(BUILD_CONFIG_FILE)

.PHONY: all size clean
